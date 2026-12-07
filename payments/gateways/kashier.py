"""
Part KASH1: Kashier implementation of PaymentGateway (Egyptian gateway, test
mode until the live paperwork is approved).

Built against Kashier's current documentation:

* Create a payment session: POST {base}/v3/payment/sessions
  Headers ``Authorization: <secret key>`` (raw, no "Bearer") and
  ``api-key: <payment api key>``. Body: expireAt, maxFailureAttempts,
  amount (a string like "99.00"), currency, order (our own unique
  reference), merchantId, merchantRedirect, type "one-time", display,
  customer{email, reference}, plus the optional allowedMethods,
  serverWebhook, description and saveCard.
  Answer (200): {"status": "CREATED", "_id": <session id>, "sessionUrl": ...}
  A duplicate ``order`` reference is rejected (ERR_ORD_02), so every
  attempt uses its own payments.Subscription and therefore its own order.
* Webhook: POST to our route with the ``x-kashier-signature`` header and a
  body {"event": "<operation>", "data": {...}}. ``event`` is the OPERATION
  (pay, refund, void, ...), never a success flag: the outcome is
  ``data.status`` (SUCCESS / FAILURE / PENDING). The signature is
  HMAC-SHA256 (hex) of the sorted ``data.signatureKeys`` rendered as
  "key=value" pairs joined by "&", with only the VALUES RFC-3986
  URL-encoded, keyed with the PAYMENT API KEY (not the secret key).
  Only the fields listed in signatureKeys are trusted.
* Status check: GET {base}/v3/payment/sessions/{sessionId}/payment with
  ``Authorization: <secret key>`` only.

NOT verified against a live Kashier account: the tests mock every HTTP
call and sign with a hand-written vector.
"""

import hashlib
import hmac
import json
import logging
from datetime import timedelta
from urllib.parse import quote, urlsplit

import requests
from django.conf import settings
from django.utils import timezone

from payments.gateways.amounts import NOT_FINAL_STATUSES as _NOT_FINAL_STATUSES
from payments.gateways.amounts import (  # noqa: F401  (re-exported for callers)
    STATUS_FAILURE,
    STATUS_PENDING,
    STATUS_REFUNDED,
    STATUS_SUCCESS,
    STATUS_VOIDED,
    amount_to_cents,
    format_amount,
    normalize_amount_cents,
)
from payments.gateways.base import (
    GatewayTransactionStatus,
    PaymentGateway,
    PaymentGatewayError,
)

logger = logging.getLogger(__name__)

SESSIONS_PATH = "/v3/payment/sessions"
STATUS_PATH = "/v3/payment/sessions/{session_id}/payment"

_REQUIRED_SETTINGS = (
    "KASHIER_MID",
    "KASHIER_PAYMENT_API_KEY",
    "KASHIER_SECRET_KEY",
)

# RFC 3986 unreserved characters; everything else in a signed value is
# percent-encoded, which is what Kashier's signature spec asks for.
_UNRESERVED = "-._~"


def merchant_reference(subscription) -> str:
    """
    The unique ``order`` reference we send when creating a session.

    Same shape as the Paymob special_reference it replaces, so
    payments.webhooks can still find the payments.Subscription from a
    verified webhook (``merchantOrderId``).
    """
    return f"payments-sub-{subscription.pk}"


def _signed_value(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def signature_keys(data: dict) -> list:
    """``data.signatureKeys`` as a list (Kashier sends a list; accept text)."""
    keys = data.get("signatureKeys")
    if isinstance(keys, str):
        return [key.strip() for key in keys.split(",") if key.strip()]
    if isinstance(keys, (list, tuple)):
        return [str(key).strip() for key in keys if str(key).strip()]
    return []


def signed_payload(data: dict, keys) -> str:
    """
    The exact string Kashier signs: keys sorted, only the VALUES
    RFC-3986-encoded, joined as key=value with "&".
    """
    parts = []
    for key in sorted(keys):
        value = quote(_signed_value(data.get(key)), safe=_UNRESERVED)
        parts.append(f"{key}={value}")
    return "&".join(parts)


def compute_signature(data: dict, keys, api_key: str) -> str:
    return hmac.new(
        api_key.encode("utf-8"),
        signed_payload(data, keys).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


# Kashier allows ONE open session per merchant: a second create while a
# session is still open is refused with 400 and this wording, together with
# the open session's sessionUrl.
_OPEN_SESSION_PHRASES = ("another session is opened", "session cannot be created")


def _json_or_none(response):
    try:
        return response.json()
    except ValueError:
        return None


def _error_text(body: dict) -> str:
    parts = []
    error = body.get("error")
    if isinstance(error, dict):
        parts.append(str(error.get("cause") or ""))
    elif error:
        parts.append(str(error))
    messages = body.get("messages")
    if isinstance(messages, dict):
        parts.extend(str(value) for value in messages.values())
    parts.append(str(body.get("message") or ""))
    return " ".join(parts).lower()


def session_id_from_url(session_url: str) -> str:
    """The session id inside a hosted checkout URL (.../session/<id>?mode=test)."""
    path = urlsplit(str(session_url)).path.rstrip("/")
    return path.rsplit("/", 1)[-1] if path else ""


def open_session_from_error(status_code, body):
    """
    The "one open session per merchant" case, as (payment_url, session_id).

    Kashier answers 400 {"error": {"cause": "Session cannot be created"},
    "messages": {"en": "Sessions cannot be created, another session is opened
    or paid"}, "sessionUrl": "<the open session>"}. The user tapping Retry
    should land on that session, not on a 503, so the caller reuses it.
    Returns None for any other failure (or when there is no sessionUrl).
    """
    if status_code != 400 or not isinstance(body, dict):
        return None
    session_url = body.get("sessionUrl")
    if not isinstance(session_url, str) or not session_url.strip():
        return None
    text = _error_text(body)
    if not any(phrase in text for phrase in _OPEN_SESSION_PHRASES):
        return None
    return session_url.strip(), session_id_from_url(session_url)


class KashierGateway(PaymentGateway):
    """Kashier (كاشير) hosted payment sessions."""

    name = "kashier"

    def _missing_settings(self):
        return [name for name in _REQUIRED_SETTINGS if not getattr(settings, name, "")]

    def _base_url(self) -> str:
        return settings.KASHIER_BASE_URL.rstrip("/")

    def build_session_body(self, subscription) -> dict:
        amount, currency = subscription.charge_amount()
        body = {
            "expireAt": (
                timezone.now() + timedelta(minutes=settings.KASHIER_SESSION_TTL_MINUTES)
            )
            .replace(microsecond=0)
            .isoformat(),
            "maxFailureAttempts": settings.KASHIER_MAX_FAILURE_ATTEMPTS,
            # Kashier wants the amount as a decimal STRING, not minor units.
            "amount": format_amount(amount),
            "currency": currency,
            "order": merchant_reference(subscription),
            "merchantId": settings.KASHIER_MID,
            "type": "one-time",
            "display": settings.KASHIER_DISPLAY_LANGUAGE,
            "customer": {
                "email": self._customer_email(subscription),
                "reference": merchant_reference(subscription),
            },
            "allowedMethods": settings.KASHIER_ALLOWED_METHODS,
            "description": f"Cavallo subscription {merchant_reference(subscription)}",
            "saveCard": "hidden",
        }
        if settings.KASHIER_REDIRECT_URL:
            # Verbatim, never percent-encoded: Kashier validates this field as
            # a URL and rejects the encoded form with
            # '"merchantRedirect" must be a valid URL' (HTTP 400).
            body["merchantRedirect"] = settings.KASHIER_REDIRECT_URL
        if settings.KASHIER_WEBHOOK_URL:
            # Same URL validation applies, so this goes verbatim too.
            body["serverWebhook"] = settings.KASHIER_WEBHOOK_URL
        return body

    def _customer_email(self, subscription) -> str:
        user = getattr(subscription.business, "user", None)
        email = getattr(user, "email", "") if user is not None else ""
        return email or "customer@example.com"

    def initiate_payment(self, subscription) -> dict:
        missing = self._missing_settings()
        if missing:
            raise PaymentGatewayError(
                "Kashier is not configured, missing: " + ", ".join(missing)
            )

        url = self._base_url() + SESSIONS_PATH
        try:
            response = requests.post(
                url,
                json=self.build_session_body(subscription),
                headers={
                    "Authorization": settings.KASHIER_SECRET_KEY,
                    "api-key": settings.KASHIER_PAYMENT_API_KEY,
                    "Content-Type": "application/json",
                },
                timeout=settings.KASHIER_TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            raise PaymentGatewayError(f"Kashier request failed: {exc}") from exc

        if response.status_code not in (200, 201):
            body = _json_or_none(response)
            reused = open_session_from_error(response.status_code, body)
            if reused is not None:
                payment_url, session_id = reused
                logger.info(
                    "Kashier kept an already-open session: status=%s session=%s",
                    response.status_code,
                    session_id or "(unparsed)",
                )
                return {
                    "payment_url": payment_url,
                    # Never empty: services rejects an empty reference.
                    "gateway_reference": session_id or payment_url,
                    "session_id": session_id,
                    "reused_open_session": True,
                }
            logger.warning(
                "Kashier create-session failed: status=%s body=%s",
                response.status_code,
                response.text[:300],
            )
            raise PaymentGatewayError(
                f"Kashier create-session returned HTTP {response.status_code}"
            )

        try:
            data = response.json()
            session_url = data["sessionUrl"]
            session_id = data["_id"]
        except (ValueError, KeyError, TypeError) as exc:
            raise PaymentGatewayError(
                "Kashier create-session response is missing sessionUrl / _id"
            ) from exc

        return {
            "payment_url": str(session_url),
            "gateway_reference": str(session_id),
            "session_id": str(session_id),
        }

    def verify_webhook_signature(self, payload: bytes, signature: str) -> bool:
        # The signature is keyed with the PAYMENT API KEY, not the secret.
        api_key = getattr(settings, "KASHIER_PAYMENT_API_KEY", "")
        if not api_key or not signature:
            return False
        try:
            body = json.loads(payload)
            data = body["data"]
        except (ValueError, KeyError, TypeError):
            return False
        if not isinstance(data, dict):
            return False

        keys = signature_keys(data)
        if not keys:
            return False

        expected = compute_signature(data, keys, api_key)
        return hmac.compare_digest(expected, str(signature).strip().lower())

    def check_transaction_status(self, subscription) -> GatewayTransactionStatus | None:
        if not getattr(settings, "KASHIER_SECRET_KEY", ""):
            raise PaymentGatewayError(
                "Kashier is not configured, missing: KASHIER_SECRET_KEY"
            )

        session_id = (subscription.gateway_reference or "").strip()
        if not session_id:
            # No session was ever created for this payment.
            return None

        url = self._base_url() + STATUS_PATH.format(session_id=session_id)
        try:
            response = requests.get(
                url,
                headers={"Authorization": settings.KASHIER_SECRET_KEY},
                timeout=settings.KASHIER_TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            raise PaymentGatewayError(f"Kashier status request failed: {exc}") from exc

        if response.status_code == 404:
            # Kashier knows no payment for this session (never attempted).
            return None
        if response.status_code != 200:
            logger.warning(
                "Kashier session status failed: status=%s body=%s",
                response.status_code,
                response.text[:300],
            )
            raise PaymentGatewayError(
                f"Kashier session status returned HTTP {response.status_code}"
            )
        try:
            body = response.json()
        except ValueError as exc:
            raise PaymentGatewayError("Kashier status answer is not JSON") from exc

        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, dict):
            data = body if isinstance(body, dict) else {}
        transaction_id = data.get("transactionId") or body.get("transactionId") if isinstance(body, dict) else None
        if transaction_id in (None, ""):
            # A session with no attempt yet answers without a transaction.
            return None

        status = str(data.get("status") or "").upper()
        expected_amount, currency = subscription.charge_amount()
        amount_cents, _unit = normalize_amount_cents(
            data.get("amount"), amount_to_cents(expected_amount)
        )
        return GatewayTransactionStatus(
            transaction_id=str(transaction_id),
            # Deliberately empty: our gateway_reference is the SESSION id,
            # and a Kashier order id must never be matched against it.
            order_id="",
            merchant_order_id=str(data.get("merchantOrderId") or merchant_reference(subscription)),
            success=status == STATUS_SUCCESS,
            pending=status in _NOT_FINAL_STATUSES,
            is_voided=status == STATUS_VOIDED,
            is_refunded=status == STATUS_REFUNDED,
            amount_cents=amount_cents,
            currency=str(data.get("currency") or currency),
        )
