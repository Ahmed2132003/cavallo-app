"""
Part KASH1: shared helpers for the Kashier webhook tests.

sign() is an INDEPENDENT implementation of Kashier's documented signature
(sorted data.signatureKeys, only the VALUES RFC-3986-encoded, joined as
key=value with "&", HMAC-SHA256 hex keyed with the PAYMENT API KEY), so the
tests do not just call the production verifier to make their own signatures.

build_payload() keeps the argument names the pre-Kashier tests already used
(success / pending / amount_cents) and maps them onto Kashier's
{"event": ..., "data": {...}} shape, so the processing tests read the same.
"""

import hashlib
import hmac
import json
from decimal import Decimal
from urllib.parse import quote

from payments.models import Subscription, Transaction
from payments.tests.factories import make_subscription

WEBHOOK_URL = "/api/v1/payments/webhook/kashier/"
# KASHIER_PAYMENT_API_KEY in tests: it both signs and authorizes.
SECRET = "test-payment-api-key"
MID = "MID-TEST-0001"
TRANSACTION_ID = "txn-900001"
KASHIER_ORDER_ID = "KASH-ORDER-1"
ORDER_REFERENCE = "KASH-REF-1"
# Kept for the older call sites: build_payload(order_id=ORDER_ID).
ORDER_ID = KASHIER_ORDER_ID

# make_pending_payment() points this at the payment it just created, so the
# default payload resolves to that subscription without every call site
# having to pass its id.
_CURRENT = {"reference": "payments-sub-1"}

SIGNED_KEYS = (
    "merchantOrderId",
    "kashierOrderId",
    "orderReference",
    "transactionId",
    "status",
    "method",
    "amount",
    "currency",
    "transactionResponseCode",
)


def build_payload(
    *,
    transaction_id=TRANSACTION_ID,
    order_id=None,
    merchant_order_id=None,
    success=True,
    pending=False,
    amount_cents=25000,
    currency="EGP",
    status=None,
    event="pay",
    method="card",
    signature_keys=SIGNED_KEYS,
) -> dict:
    if status is None:
        status = "PENDING" if pending else ("SUCCESS" if success else "FAILURE")
    if merchant_order_id is None:
        merchant_order_id = _CURRENT["reference"]
    data = {
        "merchantOrderId": MID,
        "kashierOrderId": KASHIER_ORDER_ID,
        # Our own ``order`` value comes back here.
        "orderReference": merchant_order_id,
        "transactionId": str(transaction_id),
        "status": status,
        "method": method,
        # Kashier's docs are inconsistent about this unit; the helper sends
        # POUNDS ("250.00") and the tests below also cover piasters.
        "amount": f"{Decimal(amount_cents) / 100:.2f}",
        "currency": currency,
        "transactionResponseCode": "00" if status == "SUCCESS" else "05",
        "signatureKeys": list(signature_keys),
    }
    return {"event": event, "data": data}


def _encoded(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return quote(str(value), safe="-._~")


def sign(payload: dict, api_key: str = SECRET) -> str:
    data = payload["data"]
    keys = sorted(data["signatureKeys"])
    text = "&".join(f"{key}={_encoded(data.get(key))}" for key in keys)
    return hmac.new(
        api_key.encode("utf-8"), text.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def post_webhook(client, payload, *, secret=SECRET, hmac_value=None, send_hmac=True):
    """POST ``payload`` as JSON with the signature in the x-kashier-signature header."""
    if hmac_value is None:
        hmac_value = sign(payload, secret)
    headers = {}
    if send_hmac:
        headers["HTTP_X_KASHIER_SIGNATURE"] = hmac_value
    return client.post(
        WEBHOOK_URL,
        data=json.dumps(payload),
        content_type="application/json",
        **headers,
    )


def make_pending_payment(suffix="a", gateway_reference="session-1"):
    """A payments.Subscription + pending Transaction, as checkout leaves them."""
    subscription = make_subscription(suffix)
    _CURRENT["reference"] = f"payments-sub-{subscription.pk}"
    subscription.gateway_reference = gateway_reference
    subscription.save(update_fields=["gateway_reference", "updated_at"])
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
