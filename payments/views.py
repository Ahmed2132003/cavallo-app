"""
Part KASH1: Kashier payment webhook.

POST /api/v1/payments/webhook/kashier/

SECURITY MODEL (architecture Section 28 "webhook spoofing", Section 5
rule 11): this endpoint is unauthenticated BY NECESSITY (the gateway
cannot carry a user's JWT), so its whole security rests on verifying the
gateway's signature before trusting anything in the payload.

* The signature (``x-kashier-signature`` header) is verified FIRST, on the
  raw request body, through the configured gateway (get_gateway(), never a
  concrete provider import). Failure -> HTTP 400 immediately; the payload
  is not used.
* Only the fields listed in ``data.signatureKeys`` are acted on: the
  signature covers exactly those, so anything outside them is ignored.
* ``event`` is the OPERATION (pay, refund, void, ...), not a success flag.
  The outcome is ``data.status`` (SUCCESS / FAILURE / PENDING).
* CSRF: DRF's APIView is csrf_exempt, and with no authentication classes
  there is no session auth that could re-enable the check.

Once verified and parsed, the event is handed to
payments.webhooks.process_webhook_event(): idempotency, atomic updates
and activation through monetization.services.activate_subscription().
That processing logic is shared with the reconciliation job and is
unchanged by this part.

Answers: 400 unverifiable/unusable payload, 409 when the event was
already processed (Kashier's idempotency contract: transactionId+status),
200 for every other handled outcome. Unexpected errors propagate as 500
so the gateway retries.
"""

import json
import logging
from dataclasses import dataclass

from django.http import HttpResponse
from rest_framework.permissions import AllowAny
from rest_framework.views import APIView

from payments.gateways import get_gateway
from payments.gateways.amounts import (
    STATUS_FAILURE,
    STATUS_REFUNDED,
    STATUS_SUCCESS,
    STATUS_VOIDED,
    amount_to_cents,
    normalize_amount_cents,
)
from payments.webhooks import (
    OUTCOME_DUPLICATE,
    process_webhook_event,
    subscription_id_from_merchant_reference,
)

logger = logging.getLogger(__name__)

SIGNATURE_HEADER = "x-kashier-signature"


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


def _expected_cents(merchant_order_id: str) -> int | None:
    """
    The amount we expect for this order, in piasters, from the payment
    record itself (never from the webhook body).
    """
    from payments.models import Subscription

    subscription_id = subscription_id_from_merchant_reference(merchant_order_id)
    if subscription_id is None:
        return None
    subscription = Subscription.objects.filter(pk=subscription_id).first()
    if subscription is None:
        return None
    amount, _currency = subscription.charge_amount()
    return amount_to_cents(amount)


def build_webhook_event(raw_body: bytes) -> WebhookEvent | None:
    """
    Turn an ALREADY signature-verified Kashier body into a WebhookEvent.
    Returns None when the shape is unusable (no data / no transaction id).
    """
    try:
        body = json.loads(raw_body)
        data = body["data"]
    except (ValueError, KeyError, TypeError):
        return None
    if not isinstance(data, dict) or data.get("transactionId") in (None, ""):
        return None

    # Kashier echoes our own ``order`` value in orderReference; merchantOrderId
    # is the dashboard merchant id. Accept either so a payload carrying only
    # one of them still resolves.
    merchant_order_id = str(
        data.get("orderReference") or data.get("merchantOrderId") or ""
    )
    status = str(data.get("status") or "").upper()
    amount_cents, unit = normalize_amount_cents(
        data.get("amount"), _expected_cents(merchant_order_id)
    )
    logger.info(
        "Kashier webhook: event=%s status=%s transaction=%s order=%s "
        "raw_amount=%s interpreted_as=%s cents=%s",
        body.get("event"),
        status,
        data.get("transactionId"),
        merchant_order_id,
        data.get("amount"),
        unit,
        amount_cents,
    )

    return WebhookEvent(
        transaction_id=str(data["transactionId"]),
        # Left empty on purpose: our gateway_reference is the Kashier
        # SESSION id, so a Kashier order id must not be matched against it.
        order_id="",
        merchant_order_id=merchant_order_id,
        success=status == STATUS_SUCCESS,
        pending=status not in (STATUS_SUCCESS, STATUS_FAILURE, STATUS_VOIDED, STATUS_REFUNDED),
        is_voided=status == STATUS_VOIDED,
        is_refunded=status == STATUS_REFUNDED,
        amount_cents=amount_cents,
        currency=str(data.get("currency") or ""),
    )


class KashierWebhookView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = []

    def post(self, request):
        # Raw bytes first; request.data is never touched on this path.
        raw_body = request.body
        signature = request.headers.get(SIGNATURE_HEADER, "")

        # 1) Signature gate. Nothing else runs before this.
        if not get_gateway().verify_webhook_signature(raw_body, signature):
            logger.warning("Kashier webhook rejected: invalid signature")
            return HttpResponse(status=400)

        # 2) Verified. Only now do we look at the content.
        event = build_webhook_event(raw_body)
        if event is None:
            logger.warning("Kashier webhook rejected: unusable payload shape")
            return HttpResponse(status=400)

        # 3) Process (idempotent, atomic). See payments/webhooks.py.
        outcome = process_webhook_event(event)
        logger.info(
            "Kashier webhook processed: transaction=%s outcome=%s",
            event.transaction_id,
            outcome,
        )
        if outcome == OUTCOME_DUPLICATE:
            return HttpResponse(status=409)
        return HttpResponse(status=200)
