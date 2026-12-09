"""
Part XPAY1: shared helpers for the XPay webhook tests.

sign() is an INDEPENDENT implementation of XPay's documented signature
recipe ("<t>." + raw body, HMAC-SHA256 hex, keyed with the endpoint's
``whsec_...`` secret), so the tests do not just call the production verifier
to make their own signatures.

build_payload() keeps the argument names the earlier webhook tests already
used (success / pending / amount_cents) and maps them onto XPay's Checkout
Session event shape, so the processing tests read the same.
"""

import hashlib
import hmac
import json
import time

from payments.models import Subscription, Transaction
from payments.tests.factories import make_subscription

WEBHOOK_URL = "/api/v1/payments/webhook/xpay/"
# XPAY_WEBHOOK_SECRET in tests: the endpoint's signing secret.
SECRET = "whsec_test_secret"
TRANSACTION_ID = "cs_test_900001"
ORDER_ID = "plink_test_1"
MERCHANT_ID = "merchant-test-1"

# make_pending_payment() points these at the payment it just created, so the
# default payload resolves to that subscription without every call site
# having to pass its id.
_CURRENT = {"reference": "payments-sub-1", "link": ORDER_ID}


def build_payload(
    *,
    transaction_id=TRANSACTION_ID,
    order_id=None,
    merchant_order_id=None,
    success=True,
    pending=False,
    amount_cents=25000,
    currency="EGP",
    event_type=None,
    status=None,
    method=None,
    signature_keys=None,
) -> dict:
    """
    A Checkout Session event body.

    ``status``, ``method`` and ``signature_keys`` are accepted and ignored:
    they belonged to the previous provider's payload and some call sites
    still pass them.
    """
    if order_id is None:
        order_id = _CURRENT["link"]
    if merchant_order_id is None:
        merchant_order_id = _CURRENT["reference"]

    if event_type is None:
        event_type = (
            "checkout.session.completed"
            if (success or pending)
            else "checkout.session.async_payment_failed"
        )

    session = {
        "id": str(transaction_id),
        "object": "checkout.session",
        "status": "complete",
        "paymentStatus": "paid" if (success and not pending) else "unpaid",
        # XPay speaks minor units: 25000 piasters = 250.00 EGP.
        "amountTotal": amount_cents,
        "currency": currency,
        "paymentLinkId": order_id,
        "metadata": {"merchantOrderId": merchant_order_id},
        "paymentIntent": None,
        "livemode": False,
    }
    return {
        "id": "evt_test_1",
        "object": "event",
        "type": event_type,
        "data": {"object": session},
    }


def encode(payload: dict) -> bytes:
    """The one serialization both the signer and the POST use."""
    return json.dumps(payload).encode()


def sign_body(body: bytes, secret: str = SECRET, timestamp=None) -> str:
    """The XPay-Signature header value for these exact bytes."""
    if timestamp is None:
        timestamp = int(time.time())
    signed = f"{timestamp}.".encode() + body
    digest = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={digest}"


def sign(payload: dict, secret: str = SECRET, timestamp=None) -> str:
    return sign_body(encode(payload), secret, timestamp)


def post_webhook(client, payload, *, secret=SECRET, hmac_value=None, send_hmac=True):
    """POST ``payload`` as JSON with the signature in the XPay-Signature header."""
    body = encode(payload)
    if hmac_value is None:
        hmac_value = sign_body(body, secret)
    headers = {}
    if send_hmac:
        headers["HTTP_XPAY_SIGNATURE"] = hmac_value
    return client.post(
        WEBHOOK_URL,
        data=body,
        content_type="application/json",
        **headers,
    )


def make_pending_payment(suffix="a", gateway_reference=ORDER_ID):
    """A payments.Subscription + pending Transaction, as checkout leaves them."""
    subscription = make_subscription(suffix)
    _CURRENT["reference"] = f"payments-sub-{subscription.pk}"
    subscription.gateway_reference = gateway_reference
    subscription.save(update_fields=["gateway_reference", "updated_at"])
    _CURRENT["link"] = gateway_reference
    txn = Transaction.objects.create(
        subscription=subscription,
        transaction_id=None,
        amount=subscription.plan.price,
        currency=subscription.plan.currency,
    )
    return subscription, txn


def db_snapshot() -> dict:
    """Everything a webhook could change, read straight from the DB."""
    from businesses.models import BusinessProfile
    from monetization.models import FeaturedSubscription

    return {
        "subscriptions": list(
            Subscription.objects.order_by("pk").values_list(
                "pk", "status", "gateway_reference"
            )
        ),
        "transactions": list(
            Transaction.objects.order_by("pk").values_list(
                "pk", "status", "transaction_id"
            )
        ),
        "featured_rows": FeaturedSubscription.objects.count(),
        "featured_flags": list(
            BusinessProfile.objects.order_by("pk").values_list("pk", "is_featured")
        ),
    }
