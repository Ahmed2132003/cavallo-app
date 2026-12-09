"""
Part XPAY1: XPay implementation of PaymentGateway (Egyptian gateway, test
mode until the account is approved for live payments).

Built against XPay's current documentation (docs.xpay.app, read 2026-12-09):

* Payments are taken through a HOSTED PAYMENT LINK created per checkout:
  POST {base}/payment-links with ``lineItems``, ``afterCompletion`` and our
  own ``metadata``. The answer carries ``id`` ("plink_test_..." /
  "plink_live_...") and ``url`` (https://checkout.xpay.app/p/<id>), which is
  the page the payer opens. XPay creates a Checkout Session for the payer's
  visit and reports it on the webhook with ``paymentLinkId`` set to that link
  id, so the link id is our ``gateway_reference`` and the key the webhook
  matches on.
  A payment link's line items must reference an existing Price, so one
  checkout is three calls: POST /products, POST /prices?productId=...,
  POST /payment-links. Each attempt gets its own product, price and link, so
  no attempt can be confused with another (and nothing is shared between
  merchants).
* Webhook: POST to our route with the ``XPay-Signature`` header shaped
  "t=<unix seconds>,v1=<hex>". The signed payload is "<t>." followed by the
  RAW request body, HMAC-SHA256 with the endpoint's signing secret
  (``whsec_...``, from the dashboard's Developers -> Webhooks page).
  Events: ``checkout.session.completed`` (cards and Valu; ``paymentStatus``
  is "paid"), ``checkout.session.async_payment_succeeded`` (a Fawry
  reference was paid later), ``checkout.session.async_payment_failed`` and
  ``checkout.session.expired``.
* Status: XPay's docs say webhooks report status changes and not to poll a
  session. A payment link has no per-link payment status endpoint, so
  check_transaction_status() cannot answer for this provider; see its
  docstring.

NOT verified against a live XPay account: the tests mock every HTTP call and
sign with an independent implementation of the documented recipe.
"""

import hashlib
import hmac
import logging
import time
from datetime import timedelta

import requests
from django.conf import settings
from django.utils import timezone

from payments.gateways.amounts import amount_to_cents
from payments.gateways.base import (
    GatewayTransactionStatus,
    PaymentGateway,
    PaymentGatewayError,
)

logger = logging.getLogger(__name__)

PRODUCTS_PATH = "/products"
PRICES_PATH = "/prices"
PAYMENT_LINKS_PATH = "/payment-links"

# One secret key authenticates every API call; the webhook secret is only
# for signature verification and is required to accept a webhook at all.
_REQUIRED_SETTINGS = ("XPAY_SECRET_KEY",)

# XPay's docs: reject events whose timestamp is more than 5 minutes off.
SIGNATURE_TOLERANCE_SECONDS = 300


def merchant_reference(subscription) -> str:
    """
    The reference we attach to the link's ``metadata.merchantOrderId``.

    Same shape as the Paymob special_reference / Kashier order it replaces,
    so payments.webhooks can resolve the payments.Subscription from a
    verified webhook (``metadata.merchantOrderId``).
    """
    return f"payments-sub-{subscription.pk}"


def parse_signature_header(header: str):
    """
    "t=1730000000,v1=<hex>" -> ("1730000000", "<hex>"), or (None, None).

    Never raises: a malformed header is simply not a valid signature.
    """
    if not header:
        return None, None
    timestamp = signature = None
    for part in str(header).split(","):
        key, _, value = part.partition("=")
        key = key.strip()
        if key == "t":
            timestamp = value.strip()
        elif key == "v1":
            signature = value.strip().lower()
    if not timestamp or not signature:
        return None, None
    return timestamp, signature


def compute_signature(payload: bytes, timestamp: str, secret: str) -> str:
    """The hex HMAC-SHA256 XPay puts in ``v1`` for this body and timestamp."""
    signed = f"{timestamp}.".encode() + payload
    return hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()


class XPayGateway(PaymentGateway):
    """XPay hosted payment links (Egyptian gateway)."""

    name = "xpay"

    def _missing_settings(self):
        return [name for name in _REQUIRED_SETTINGS if not getattr(settings, name, "")]

    def _base_url(self) -> str:
        return settings.XPAY_BASE_URL.rstrip("/")

    def _customer_email(self, subscription) -> str:
        user = getattr(subscription.business, "user", None)
        email = getattr(user, "email", "") if user is not None else ""
        return email or "customer@example.com"

    # -- request plumbing ------------------------------------------------

    def _request(self, method, path, *, body=None, params=None) -> dict:
        url = self._base_url() + path
        headers = {
            "Authorization": f"Bearer {settings.XPAY_SECRET_KEY}",
            "Content-Type": "application/json",
        }
        try:
            response = requests.request(
                method,
                url,
                json=body,
                params=params,
                headers=headers,
                timeout=settings.XPAY_TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            raise PaymentGatewayError(f"XPay {method} {path} failed: {exc}") from exc

        if response.status_code not in (200, 201):
            logger.warning(
                "XPay %s %s failed: status=%s body=%s",
                method,
                path,
                response.status_code,
                response.text[:300],
            )
            raise PaymentGatewayError(
                f"XPay {method} {path} returned HTTP {response.status_code}"
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise PaymentGatewayError(f"XPay {method} {path} answer is not JSON") from exc
        if not isinstance(data, dict):
            raise PaymentGatewayError(f"XPay {method} {path} answer is not an object")
        return data

    # -- session bodies --------------------------------------------------

    def build_product_body(self, subscription) -> dict:
        reference = merchant_reference(subscription)
        return {
            "name": f"{settings.XPAY_PRODUCT_NAME} {reference}",
            "metadata": {"merchantOrderId": reference},
        }

    def build_price_body(self, subscription) -> dict:
        amount, currency = subscription.charge_amount()
        return {
            "currency": currency,
            # Minor units: 149900 means 1,499.00 EGP.
            "unitAmount": amount_to_cents(amount),
            "type": "ONE_TIME",
        }

    def build_link_body(self, subscription, price_id: str) -> dict:
        reference = merchant_reference(subscription)
        if settings.XPAY_REDIRECT_URL:
            after_completion = {
                "type": "redirect",
                "redirect": {"url": settings.XPAY_REDIRECT_URL},
            }
        else:
            # No return page configured: let XPay show its own confirmation.
            after_completion = {"type": "hosted_confirmation"}
        body = {
            "lineItems": [{"priceId": price_id, "quantity": 1}],
            "afterCompletion": after_completion,
            # The webhook carries this back on the session, so a payment can
            # be matched to its payments.Subscription even without the link.
            "metadata": {
                "merchantOrderId": reference,
                "paymentId": str(subscription.pk),
                "businessId": str(subscription.business_id),
            },
            "expiresAt": (
                timezone.now() + timedelta(minutes=settings.XPAY_LINK_TTL_MINUTES)
            )
            .replace(microsecond=0)
            .isoformat(),
        }
        if settings.XPAY_CANCEL_URL:
            # Where XPay sends the payer when an attempt fails on its page
            # (declined card, rejected 3DS, local-method timeout).
            body["cancelUrl"] = settings.XPAY_CANCEL_URL
        return body

    # -- PaymentGateway --------------------------------------------------

    def initiate_payment(self, subscription) -> dict:
        missing = self._missing_settings()
        if missing:
            raise PaymentGatewayError(
                "XPay is not configured, missing: " + ", ".join(missing)
            )

        product = self._request(
            "POST", PRODUCTS_PATH, body=self.build_product_body(subscription)
        )
        product_id = product.get("id")
        if not product_id:
            raise PaymentGatewayError("XPay product answer is missing id")

        price = self._request(
            "POST",
            PRICES_PATH,
            body=self.build_price_body(subscription),
            params={"productId": product_id},
        )
        price_id = price.get("id")
        if not price_id:
            raise PaymentGatewayError("XPay price answer is missing id")

        link = self._request(
            "POST",
            PAYMENT_LINKS_PATH,
            body=self.build_link_body(subscription, price_id),
        )
        payment_url = link.get("url")
        link_id = link.get("id")
        if not payment_url or not link_id:
            raise PaymentGatewayError("XPay payment-link answer is missing id / url")

        return {
            "payment_url": str(payment_url),
            "gateway_reference": str(link_id),
            "payment_link_id": str(link_id),
            "price_id": str(price_id),
        }

    def verify_webhook_signature(self, payload: bytes, signature: str) -> bool:
        secret = getattr(settings, "XPAY_WEBHOOK_SECRET", "")
        if not secret or not signature:
            return False

        timestamp, provided = parse_signature_header(signature)
        if timestamp is None:
            return False
        try:
            age = abs(time.time() - int(timestamp))
        except (TypeError, ValueError):
            return False
        if age > SIGNATURE_TOLERANCE_SECONDS:
            return False

        expected = compute_signature(payload, timestamp, secret)
        return hmac.compare_digest(expected, provided)

    def check_transaction_status(self, subscription) -> GatewayTransactionStatus | None:
        """
        XPay cannot be asked "was this payment link paid?".

        Its documentation says webhooks report a Checkout Session's status
        changes and the session must not be polled, and a Payment Link has no
        endpoint that reports the payments made through it. Our
        ``gateway_reference`` is the LINK id, not a session id, so there is
        nothing to look up. Returning None (the interface's "the gateway has
        no transaction for this payment") leaves the reconciliation job with
        nothing to apply, which is the honest answer: recovery for a missed
        webhook is XPay's own retries plus a replay from the dashboard.
        """
        if not getattr(settings, "XPAY_SECRET_KEY", ""):
            raise PaymentGatewayError(
                "XPay is not configured, missing: XPAY_SECRET_KEY"
            )
        logger.debug(
            "XPay has no per-link status lookup; payments.Subscription %s "
            "is left to the webhook",
            subscription.pk,
        )
        return None
