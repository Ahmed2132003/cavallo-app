"""
Part XPAY1: XPay payment webhook.

POST /api/v1/payments/webhook/xpay/

SECURITY MODEL (architecture Section 28 "webhook spoofing", Section 5
rule 11): this endpoint is unauthenticated BY NECESSITY (the gateway
cannot carry a user's JWT), so its whole security rests on verifying the
gateway's signature before trusting anything in the payload.

* The signature (``XPay-Signature`` header, "t=<unix>,v1=<hex>") is verified
  FIRST, on the raw request body, through the configured gateway
  (get_gateway(), never a concrete provider import). Failure -> HTTP 400
  immediately; the payload is not used. The signature covers the timestamp
  plus the raw bytes, so a re-serialized body will not verify.
* Only the four Checkout Session events are acted on. Every other event type
  (payment_intent.*, charge.*, refund.*, customer.*) is acknowledged with
  200 and ignored: they carry nothing this app applies, and a non-2xx would
  make XPay retry a delivery we would never use.
* CSRF: DRF's APIView is csrf_exempt, and with no authentication classes
  there is no session auth that could re-enable the check.

Once verified and parsed, the event is handed to
payments.webhooks.process_webhook_event(): idempotency, atomic updates
and activation through monetization.services.activate_subscription().
That processing logic is shared with the reconciliation job.

Answers: 400 unverifiable/unusable payload, 200 for every handled outcome
INCLUDING a duplicate delivery. XPay retries any non-2xx up to five times
(immediate, 1m, 5m, 30m, 2h), so a duplicate that is already applied is
acknowledged rather than challenged. Unexpected errors propagate as 500 so
the gateway retries.
"""

import json
import logging
from dataclasses import dataclass

from django.http import HttpResponse
from rest_framework.permissions import AllowAny
from rest_framework.views import APIView

from payments.gateways import get_gateway
from payments.webhooks import process_webhook_event

logger = logging.getLogger(__name__)

SIGNATURE_HEADER = "XPay-Signature"

EVENT_COMPLETED = "checkout.session.completed"
EVENT_ASYNC_SUCCEEDED = "checkout.session.async_payment_succeeded"
EVENT_ASYNC_FAILED = "checkout.session.async_payment_failed"
EVENT_EXPIRED = "checkout.session.expired"

HANDLED_EVENT_TYPES = frozenset(
    {EVENT_COMPLETED, EVENT_ASYNC_SUCCEEDED, EVENT_ASYNC_FAILED, EVENT_EXPIRED}
)

PAYMENT_STATUS_PAID = "paid"


@dataclass(frozen=True)
class WebhookEvent:
    """
    What a VERIFIED payment event says, in provider-neutral terms.

    payments.webhooks.process_webhook_event() and the reconciliation job
    consume exactly this shape, so there is one implementation of "apply a
    gateway result" for every provider.
    """

    transaction_id: str
    order_id: str
    merchant_order_id: str
    success: bool
    pending: bool
    is_voided: bool
    is_refunded: bool
    amount_cents: int | None
    currency: str


def event_type_of(raw_body: bytes) -> str:
    """The event's ``type`` without trusting anything else in the body."""
    try:
        body = json.loads(raw_body)
    except (ValueError, TypeError):
        return ""
    if not isinstance(body, dict):
        return ""
    return str(body.get("type") or "")


def _amount_cents(value):
    """``amountTotal`` is already minor units; anything else is unusable."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def build_webhook_event(raw_body: bytes) -> WebhookEvent | None:
    """
    Turn an ALREADY signature-verified XPay body into a WebhookEvent.

    ``data.object`` is a Checkout Session. The session id is our transaction
    id (unique per payment attempt, and XPay's own idempotency key), and
    ``paymentLinkId`` is the link we created for this checkout, which is what
    payments.Subscription.gateway_reference holds.

    Returns None when the shape is unusable (no session / no session id).
    """
    try:
        body = json.loads(raw_body)
        session = body["data"]["object"]
    except (ValueError, KeyError, TypeError):
        return None
    if not isinstance(session, dict):
        return None

    session_id = session.get("id")
    if not session_id:
        return None

    event_type = str(body.get("type") or "")
    payment_status = str(session.get("paymentStatus") or "").lower()
    metadata = session.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}

    success = payment_status == PAYMENT_STATUS_PAID
    if success:
        pending = False
    elif event_type in (EVENT_ASYNC_FAILED, EVENT_EXPIRED):
        # A Fawry reference that expired unpaid, or a session nobody paid
        # before it expired: final, and no money moved.
        pending = False
    else:
        # checkout.session.completed with paymentStatus "unpaid": the payer
        # picked an asynchronous method and has not paid it yet.
        pending = True

    amount_cents = _amount_cents(session.get("amountTotal"))
    currency = str(session.get("currency") or "")
    logger.info(
        "XPay webhook: type=%s paymentStatus=%s session=%s link=%s "
        "amount=%s %s",
        event_type,
        payment_status,
        session_id,
        session.get("paymentLinkId"),
        amount_cents,
        currency,
    )

    return WebhookEvent(
        transaction_id=str(session_id),
        order_id=str(session.get("paymentLinkId") or ""),
        merchant_order_id=str(metadata.get("merchantOrderId") or ""),
        success=success,
        pending=pending,
        is_voided=False,
        is_refunded=False,
        amount_cents=amount_cents,
        currency=currency,
    )


class XPayWebhookView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = []

    def post(self, request):
        # Raw bytes first; request.data is never touched on this path.
        raw_body = request.body
        signature = request.headers.get(SIGNATURE_HEADER, "")

        # 1) Signature gate. Nothing else runs before this.
        if not get_gateway().verify_webhook_signature(raw_body, signature):
            logger.warning("XPay webhook rejected: invalid signature")
            return HttpResponse(status=400)

        # 2) Verified. Only now do we look at the content.
        event_type = event_type_of(raw_body)
        if event_type not in HANDLED_EVENT_TYPES:
            logger.info("XPay webhook ignored: unhandled event type %r", event_type)
            return HttpResponse(status=200)

        event = build_webhook_event(raw_body)
        if event is None:
            logger.warning("XPay webhook rejected: unusable payload shape")
            return HttpResponse(status=400)

        # 3) Process (idempotent, atomic). See payments/webhooks.py.
        outcome = process_webhook_event(event)
        logger.info(
            "XPay webhook processed: transaction=%s outcome=%s",
            event.transaction_id,
            outcome,
        )
        return HttpResponse(status=200)
