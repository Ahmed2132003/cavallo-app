"""
Part KASH1: the gateway interface and KashierGateway.

Every HTTP call is mocked with ``responses``; nothing ever talks to
Kashier. The signature vector is hand-written from the documented recipe
(sorted signatureKeys, values RFC-3986-encoded, key=value joined by "&",
HMAC-SHA256 hex keyed with the Payment API Key) so the verifier is not
tested against itself.
"""

import hashlib
import hmac
import json

import pytest
import responses
from django.test import override_settings

from payments.gateways import get_gateway
from payments.gateways.base import PaymentGateway, PaymentGatewayError
from payments.gateways.kashier import (
    KashierGateway,
    amount_to_cents,
    format_amount,
    merchant_reference,
    normalize_amount_cents,
    signature_keys,
    signed_payload,
)
from payments.tests.factories import make_subscription

pytestmark = pytest.mark.django_db

SESSIONS_URL = "https://test-api.kashier.io/v3/payment/sessions"
MID = "MID-TEST-0001"
API_KEY = "test-payment-api-key"
SECRET_KEY = "test-secret-key"

# Hand-computed vector: see the docstring. Values are the ones the session
# tests below use.
VECTOR_DATA = {
    "merchantOrderId": "payments-sub-1",
    "kashierOrderId": "KASH-ORDER-1",
    "orderReference": "KASH-REF-1",
    "transactionId": "txn-900001",
    "status": "SUCCESS",
    "method": "card",
    "amount": "250.00",
    "currency": "EGP",
    "transactionResponseCode": "00",
}
VECTOR_SIGNATURE = "00994c95a51c955999bccabaf2d68509eb724e986d6eaf2abb4ca878b778f018"


@pytest.fixture
def kashier_settings(settings):
    settings.KASHIER_MID = MID
    settings.KASHIER_PAYMENT_API_KEY = API_KEY
    settings.KASHIER_SECRET_KEY = SECRET_KEY
    settings.KASHIER_BASE_URL = "https://test-api.kashier.io"
    settings.KASHIER_WEBHOOK_URL = "https://api.example.com/api/v1/payments/webhook/kashier/"
    settings.KASHIER_REDIRECT_URL = "https://app.example.com/pay/done"
    settings.KASHIER_TIMEOUT_SECONDS = 5
    settings.KASHIER_SESSION_TTL_MINUTES = 30
    settings.KASHIER_MAX_FAILURE_ATTEMPTS = 3
    settings.KASHIER_DISPLAY_LANGUAGE = "ar"
    settings.KASHIER_ALLOWED_METHODS = "card,wallet"
    return settings


@pytest.fixture
def kashier(kashier_settings):
    return kashier_settings


def _payload(**overrides):
    data = dict(VECTOR_DATA)
    data["signatureKeys"] = list(data)
    data.update(overrides)
    return json.dumps({"event": "pay", "data": data}).encode()


class TestInitiatePayment:
    @responses.activate
    def test_success_returns_session_url_and_id(self, kashier):
        responses.add(
            responses.POST,
            SESSIONS_URL,
            json={
                "status": "CREATED",
                "_id": "session-abc123",
                "sessionUrl": "https://test-api.kashier.io/pay/session-abc123",
            },
            status=200,
        )
        sub = make_subscription()

        result = KashierGateway().initiate_payment(sub)

        assert result["payment_url"] == "https://test-api.kashier.io/pay/session-abc123"
        assert result["gateway_reference"] == "session-abc123"
        assert result["session_id"] == "session-abc123"

    @responses.activate
    def test_request_matches_the_documented_contract(self, kashier):
        responses.add(
            responses.POST,
            SESSIONS_URL,
            json={"_id": "s1", "sessionUrl": "https://pay.example/s1"},
            status=200,
        )
        sub = make_subscription()

        KashierGateway().initiate_payment(sub)

        request = responses.calls[0].request
        assert request.headers["Authorization"] == SECRET_KEY  # raw, no Bearer
        assert request.headers["api-key"] == API_KEY
        body = json.loads(request.body)
        assert body["amount"] == "250.00"  # decimal string, not minor units
        assert body["currency"] == "EGP"
        assert body["merchantId"] == MID
        assert body["type"] == "one-time"
        assert body["display"] == "ar"
        assert body["maxFailureAttempts"] == 3
        assert body["allowedMethods"] == "card,wallet"
        assert body["order"] == f"payments-sub-{sub.pk}"
        assert body["customer"]["reference"] == f"payments-sub-{sub.pk}"
        assert body["expireAt"]
        # Both URLs go verbatim: Kashier validates them as URLs and rejects
        # the percent-encoded form ("merchantRedirect" must be a valid URL).
        assert body["merchantRedirect"] == "https://app.example.com/pay/done"
        assert body["serverWebhook"] == (
            "https://api.example.com/api/v1/payments/webhook/kashier/"
        )

    @responses.activate
    def test_each_attempt_uses_its_own_order_reference(self, kashier):
        responses.add(
            responses.POST,
            SESSIONS_URL,
            json={"_id": "s1", "sessionUrl": "https://pay.example/s1"},
            status=200,
        )
        first, second = make_subscription("a"), make_subscription("b")

        KashierGateway().initiate_payment(first)
        KashierGateway().initiate_payment(second)

        orders = [json.loads(call.request.body)["order"] for call in responses.calls]
        assert len(set(orders)) == 2  # a duplicate order is ERR_ORD_02

    @responses.activate
    def test_no_card_data_is_ever_sent(self, kashier):
        responses.add(
            responses.POST,
            SESSIONS_URL,
            json={"_id": "s1", "sessionUrl": "https://pay.example/s1"},
            status=200,
        )

        KashierGateway().initiate_payment(make_subscription())

        body = responses.calls[0].request.body.decode().lower()
        for forbidden in ("pan", "cvv", "card_number", "expiry"):
            assert forbidden not in body

    def test_not_configured_raises_without_http(self, settings):
        settings.KASHIER_MID = ""
        settings.KASHIER_PAYMENT_API_KEY = ""
        settings.KASHIER_SECRET_KEY = ""

        with pytest.raises(PaymentGatewayError) as exc:
            KashierGateway().initiate_payment(make_subscription())
        assert "KASHIER_MID" in str(exc.value)

    @responses.activate
    @pytest.mark.parametrize("status", [400, 401, 422, 500])
    def test_http_errors_raise(self, kashier, status):
        responses.add(responses.POST, SESSIONS_URL, json={"message": "no"}, status=status)

        with pytest.raises(PaymentGatewayError):
            KashierGateway().initiate_payment(make_subscription())

    @responses.activate
    def test_network_error_raises(self, kashier):
        responses.add(
            responses.POST,
            SESSIONS_URL,
            body=__import__("requests").ConnectionError("boom"),
        )

        with pytest.raises(PaymentGatewayError):
            KashierGateway().initiate_payment(make_subscription())

    @responses.activate
    @pytest.mark.parametrize("answer", [{"status": "CREATED"}, {"_id": "s1"}, {}])
    def test_unexpected_response_shape_raises(self, kashier, answer):
        responses.add(responses.POST, SESSIONS_URL, json=answer, status=200)

        with pytest.raises(PaymentGatewayError):
            KashierGateway().initiate_payment(make_subscription())


class TestAmounts:
    def test_amount_to_cents_is_exact(self):
        assert amount_to_cents("250.00") == 25000
        assert amount_to_cents("0.01") == 1
        assert amount_to_cents("199.995") == 20000

    def test_format_amount_is_a_two_decimal_string(self):
        assert format_amount("250") == "250.00"
        assert format_amount("31.5") == "31.50"

    def test_pounds_are_recognised_against_the_expected_cents(self):
        assert normalize_amount_cents("250.00", 25000) == (25000, "pounds")

    def test_piasters_are_recognised_against_the_expected_cents(self):
        assert normalize_amount_cents("25000", 25000) == (25000, "piasters")

    def test_without_an_expectation_a_fraction_can_only_be_pounds(self):
        assert normalize_amount_cents("250.00", None) == (25000, "pounds")
        assert normalize_amount_cents("25000", None) == (25000, "unclear")

    @pytest.mark.parametrize("raw", [None, "", "abc", "-5"])
    def test_unparseable_amounts_are_none(self, raw):
        assert normalize_amount_cents(raw, 25000)[0] is None


class TestVerifyWebhookSignature:
    def test_documented_vector(self, kashier):
        assert KashierGateway().verify_webhook_signature(_payload(), VECTOR_SIGNATURE)

    def test_signed_text_is_sorted_and_value_encoded(self):
        data = {"b": "x y/z", "a": "1", "signatureKeys": ["b", "a"]}
        assert signed_payload(data, signature_keys(data)) == "a=1&b=x%20y%2Fz"

    def test_tampered_amount_rejected(self, kashier):
        payload = _payload()
        tampered = json.loads(payload)
        tampered["data"]["amount"] = "1.00"
        assert not KashierGateway().verify_webhook_signature(
            json.dumps(tampered).encode(), VECTOR_SIGNATURE
        )

    def test_tampered_status_rejected(self, kashier):
        payload = json.loads(_payload())
        payload["data"]["status"] = "FAILURE"
        assert not KashierGateway().verify_webhook_signature(
            json.dumps(payload).encode(), VECTOR_SIGNATURE
        )

    def test_signed_with_the_secret_key_instead_of_the_api_key_is_rejected(self, kashier):
        payload = json.loads(_payload())
        keys = signature_keys(payload["data"])
        text = signed_payload(payload["data"], keys)
        wrong = hmac.new(
            SECRET_KEY.encode(), text.encode(), hashlib.sha256
        ).hexdigest()
        assert not KashierGateway().verify_webhook_signature(
            json.dumps(payload).encode(), wrong
        )

    def test_empty_api_key_never_validates(self, settings):
        settings.KASHIER_PAYMENT_API_KEY = ""
        assert not KashierGateway().verify_webhook_signature(_payload(), VECTOR_SIGNATURE)

    def test_payload_without_signature_keys_never_validates(self, kashier):
        payload = json.loads(_payload())
        del payload["data"]["signatureKeys"]
        assert not KashierGateway().verify_webhook_signature(
            json.dumps(payload).encode(), VECTOR_SIGNATURE
        )

    @pytest.mark.parametrize("signature", ["", "deadbeef", None, "  "])
    def test_bad_signatures_rejected(self, kashier, signature):
        assert not KashierGateway().verify_webhook_signature(_payload(), signature)

    @pytest.mark.parametrize("payload", [b"not json", b"[]", b'{"data": []}', b'{"x": 1}', b"{}"])
    def test_malformed_payload_never_raises(self, kashier, payload):
        assert KashierGateway().verify_webhook_signature(payload, "abc") is False


class TestInterface:
    def test_interface_is_abstract(self):
        with pytest.raises(TypeError):
            PaymentGateway()

    def test_subclass_must_implement_all_three_methods(self):
        class Half(PaymentGateway):
            def initiate_payment(self, subscription):
                return {}

        with pytest.raises(TypeError):
            Half()

    def test_get_gateway_default_is_kashier(self):
        assert isinstance(get_gateway(), KashierGateway)
        assert get_gateway().name == "kashier"

    def test_get_gateway_is_driven_by_setting(self, settings):
        settings.PAYMENT_GATEWAY = "payments.tests.fake_gateway.FakeGateway"
        assert get_gateway().__class__.__name__ == "FakeGateway"

    def test_merchant_reference_shape_is_what_the_webhook_parses(self):
        sub = make_subscription()
        assert merchant_reference(sub) == f"payments-sub-{sub.pk}"

OPEN_SESSION_URL = (
    "https://payments.kashier.io/session/6b17353bbbf05fe9f58d561d?mode=test"
)
# The exact body Kashier returned on the live test when a session was open.
OPEN_SESSION_BODY = {
    "error": {"cause": "Session cannot be created"},
    "messages": {
        "en": "Sessions cannot be created, another session is opened or paid",
        "ar": "\u0644\u0627 \u064a\u0645\u0643\u0646 \u0625\u0646\u0634\u0627\u0621 "
        "\u0627\u0644\u062c\u0644\u0633\u0627\u062a",
    },
    "status": "FAILURE",
    "sessionUrl": OPEN_SESSION_URL,
}


class TestOpenSessionReuse:
    """
    Kashier allows ONE open session per merchant: the second create is
    refused with 400 and the open sessionUrl. That must become the payment
    URL (a Retry lands on the open page), never a 503.
    """

    @responses.activate
    def test_reuses_the_open_session(self, kashier):
        responses.add(responses.POST, SESSIONS_URL, json=OPEN_SESSION_BODY, status=400)

        result = KashierGateway().initiate_payment(make_subscription())

        assert result["payment_url"] == OPEN_SESSION_URL
        assert result["gateway_reference"] == "6b17353bbbf05fe9f58d561d"
        assert result["session_id"] == "6b17353bbbf05fe9f58d561d"
        assert result["reused_open_session"] is True

    @responses.activate
    def test_an_unparseable_session_id_still_gives_a_reference(self, kashier):
        body = dict(OPEN_SESSION_BODY, sessionUrl="https://payments.kashier.io/session/")
        responses.add(responses.POST, SESSIONS_URL, json=body, status=400)

        result = KashierGateway().initiate_payment(make_subscription())

        assert result["payment_url"] == "https://payments.kashier.io/session/"
        assert result["gateway_reference"]  # services rejects an empty reference

    @responses.activate
    def test_a_different_400_with_a_session_url_still_raises(self, kashier):
        body = {
            "error": {"cause": "Invalid request"},
            "messages": {"en": "amount is required", "ar": ""},
            "status": "FAILURE",
            "sessionUrl": OPEN_SESSION_URL,
        }
        responses.add(responses.POST, SESSIONS_URL, json=body, status=400)

        with pytest.raises(PaymentGatewayError):
            KashierGateway().initiate_payment(make_subscription())

    @responses.activate
    def test_the_open_session_body_on_another_status_still_raises(self, kashier):
        responses.add(responses.POST, SESSIONS_URL, json=OPEN_SESSION_BODY, status=403)

        with pytest.raises(PaymentGatewayError):
            KashierGateway().initiate_payment(make_subscription())

