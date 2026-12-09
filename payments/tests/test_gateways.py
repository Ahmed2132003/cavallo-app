"""
Part XPAY1: the gateway interface and XPayGateway.

Every HTTP call is mocked with ``responses``; nothing ever talks to XPay.
The signature checks sign with an independent implementation of the
documented recipe ("<t>." + raw body, HMAC-SHA256 hex, keyed with the
endpoint's whsec_ secret) so the verifier is not tested against itself.
"""

import hashlib
import hmac
import json
import time
from decimal import Decimal

import pytest
import responses

from payments.gateways import get_gateway
from payments.gateways.base import PaymentGateway, PaymentGatewayError
from payments.gateways.xpay import (
    XPayGateway,
    amount_to_cents,
    compute_signature,
    merchant_reference,
    parse_signature_header,
)
from payments.tests.factories import make_subscription

pytestmark = pytest.mark.django_db

BASE_URL = "https://api.xpay.app"
PRODUCTS_URL = BASE_URL + "/products"
PRICES_URL = BASE_URL + "/prices"
LINKS_URL = BASE_URL + "/payment-links"
SECRET_KEY = "sk_test_abc123"
WEBHOOK_SECRET = "whsec_test_secret"


@pytest.fixture
def xpay_settings(settings):
    settings.XPAY_SECRET_KEY = SECRET_KEY
    settings.XPAY_WEBHOOK_SECRET = WEBHOOK_SECRET
    settings.XPAY_BASE_URL = BASE_URL
    settings.XPAY_REDIRECT_URL = "https://app.example.com/pay/done"
    settings.XPAY_CANCEL_URL = ""
    settings.XPAY_TIMEOUT_SECONDS = 5
    settings.XPAY_LINK_TTL_MINUTES = 30
    settings.XPAY_PRODUCT_NAME = "Cavallo subscription"
    return settings


@pytest.fixture
def xpay(xpay_settings):
    return xpay_settings


def _add_successful_chain():
    responses.add(
        responses.POST, PRODUCTS_URL, json={"id": "prod_1", "object": "product"}
    )
    responses.add(responses.POST, PRICES_URL, json={"id": "price_1", "object": "price"})
    responses.add(
        responses.POST,
        LINKS_URL,
        json={
            "id": "plink_test_1",
            "object": "payment_link",
            "url": "https://checkout.xpay.app/p/plink_test_1",
            "active": True,
        },
    )


class TestGatewaySelection:
    def test_the_configured_gateway_is_xpay(self, xpay_settings):
        from django.conf import settings as django_settings

        assert (
            django_settings.PAYMENT_GATEWAY == "payments.gateways.xpay.XPayGateway"
        )

    def test_get_gateway_builds_it_and_names_it(self, xpay_settings):
        gateway = get_gateway()
        assert isinstance(gateway, XPayGateway)
        assert isinstance(gateway, PaymentGateway)
        assert gateway.name == "xpay"


class TestInitiatePayment:
    @responses.activate
    def test_success_returns_the_link_url_and_id(self, xpay):
        _add_successful_chain()
        subscription = make_subscription("a")

        result = XPayGateway().initiate_payment(subscription)

        assert result["payment_url"] == "https://checkout.xpay.app/p/plink_test_1"
        assert result["gateway_reference"] == "plink_test_1"
        assert result["payment_link_id"] == "plink_test_1"
        assert len(responses.calls) == 3

    @responses.activate
    def test_every_call_is_bearer_authenticated(self, xpay):
        _add_successful_chain()
        XPayGateway().initiate_payment(make_subscription("a"))

        for call in responses.calls:
            assert call.request.headers["Authorization"] == f"Bearer {SECRET_KEY}"
            assert call.request.headers["Content-Type"] == "application/json"

    @responses.activate
    def test_product_body_carries_our_reference(self, xpay):
        _add_successful_chain()
        subscription = make_subscription("a")

        XPayGateway().initiate_payment(subscription)

        body = json.loads(responses.calls[0].request.body)
        reference = f"payments-sub-{subscription.pk}"
        assert body["name"] == f"Cavallo subscription {reference}"
        assert body["metadata"] == {"merchantOrderId": reference}

    @responses.activate
    def test_price_is_in_minor_units_on_the_new_product(self, xpay):
        _add_successful_chain()
        subscription = make_subscription("a")

        XPayGateway().initiate_payment(subscription)

        call = responses.calls[1]
        assert call.request.url == PRICES_URL + "?productId=prod_1"
        body = json.loads(call.request.body)
        assert body == {"currency": "EGP", "unitAmount": 25000, "type": "ONE_TIME"}

    @responses.activate
    def test_a_decimal_amount_becomes_whole_piasters(self, xpay):
        _add_successful_chain()
        subscription = make_subscription("a")
        subscription.plan.price = Decimal("199.99")
        subscription.plan.save(update_fields=["price"])

        XPayGateway().initiate_payment(subscription)

        body = json.loads(responses.calls[1].request.body)
        assert body["unitAmount"] == 19999

    @responses.activate
    def test_link_body_references_the_price_and_our_metadata(self, xpay):
        _add_successful_chain()
        subscription = make_subscription("a")

        XPayGateway().initiate_payment(subscription)

        body = json.loads(responses.calls[2].request.body)
        assert body["lineItems"] == [{"priceId": "price_1", "quantity": 1}]
        assert body["afterCompletion"] == {
            "type": "redirect",
            "redirect": {"url": "https://app.example.com/pay/done"},
        }
        assert body["metadata"] == {
            "merchantOrderId": f"payments-sub-{subscription.pk}",
            "paymentId": str(subscription.pk),
            "businessId": str(subscription.business_id),
        }
        assert "expiresAt" in body
        assert "cancelUrl" not in body

    @responses.activate
    def test_no_return_url_uses_the_hosted_confirmation(self, xpay):
        xpay.XPAY_REDIRECT_URL = ""
        _add_successful_chain()

        XPayGateway().initiate_payment(make_subscription("a"))

        body = json.loads(responses.calls[2].request.body)
        assert body["afterCompletion"] == {"type": "hosted_confirmation"}

    @responses.activate
    def test_a_cancel_url_is_sent_when_configured(self, xpay):
        xpay.XPAY_CANCEL_URL = "https://app.example.com/pay/failed"
        _add_successful_chain()

        XPayGateway().initiate_payment(make_subscription("a"))

        body = json.loads(responses.calls[2].request.body)
        assert body["cancelUrl"] == "https://app.example.com/pay/failed"

    def test_missing_secret_raises_before_any_http_call(self, xpay):
        xpay.XPAY_SECRET_KEY = ""
        with pytest.raises(PaymentGatewayError, match="XPAY_SECRET_KEY"):
            XPayGateway().initiate_payment(make_subscription("a"))

    @responses.activate
    @pytest.mark.parametrize("failing", ["products", "prices", "links"])
    def test_an_error_answer_at_any_step_raises(self, xpay, failing):
        responses.add(responses.POST, PRODUCTS_URL, json={"id": "prod_1"})
        responses.add(responses.POST, PRICES_URL, json={"id": "price_1"})
        responses.add(
            responses.POST,
            LINKS_URL,
            json={"id": "plink_test_1", "url": "https://checkout.xpay.app/p/x"},
        )
        url = {"products": PRODUCTS_URL, "prices": PRICES_URL, "links": LINKS_URL}[
            failing
        ]
        responses.replace(
            responses.POST,
            url,
            status=500,
            json={"error": {"type": "api_error", "code": "internal_error"}},
        )

        with pytest.raises(PaymentGatewayError, match="HTTP 500"):
            XPayGateway().initiate_payment(make_subscription("a"))

    @responses.activate
    def test_a_missing_id_in_the_product_answer_raises(self, xpay):
        responses.add(responses.POST, PRODUCTS_URL, json={"object": "product"})

        with pytest.raises(PaymentGatewayError, match="product answer is missing id"):
            XPayGateway().initiate_payment(make_subscription("a"))

    @responses.activate
    def test_a_link_answer_without_url_raises(self, xpay):
        responses.add(responses.POST, PRODUCTS_URL, json={"id": "prod_1"})
        responses.add(responses.POST, PRICES_URL, json={"id": "price_1"})
        responses.add(responses.POST, LINKS_URL, json={"id": "plink_test_1"})

        with pytest.raises(PaymentGatewayError, match="missing id / url"):
            XPayGateway().initiate_payment(make_subscription("a"))

    @responses.activate
    def test_a_non_json_answer_raises(self, xpay):
        responses.add(responses.POST, PRODUCTS_URL, body="<html>nope</html>")

        with pytest.raises(PaymentGatewayError, match="not JSON"):
            XPayGateway().initiate_payment(make_subscription("a"))

    @responses.activate
    def test_a_network_error_raises(self, xpay):
        import requests

        responses.add(
            responses.POST,
            PRODUCTS_URL,
            body=requests.ConnectionError("boom"),
        )

        with pytest.raises(PaymentGatewayError, match="failed"):
            XPayGateway().initiate_payment(make_subscription("a"))


class TestMerchantReference:
    def test_shape_is_unchanged_from_the_previous_provider(self):
        subscription = make_subscription("a")
        assert merchant_reference(subscription) == f"payments-sub-{subscription.pk}"


class TestSignatureHeaderParsing:
    def test_reads_t_and_v1(self):
        assert parse_signature_header("t=1730000000,v1=ABCD") == (
            "1730000000",
            "abcd",
        )

    @pytest.mark.parametrize(
        "header", ["", "deadbeef", "t=1730000000", "v1=abcd", "t=,v1="]
    )
    def test_malformed_headers_are_rejected(self, header):
        assert parse_signature_header(header) == (None, None)


class TestVerifyWebhookSignature:
    def _body(self):
        return json.dumps({"type": "checkout.session.completed"}).encode()

    def _header(self, body, secret=WEBHOOK_SECRET, timestamp=None):
        timestamp = int(time.time()) if timestamp is None else timestamp
        digest = hmac.new(
            secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256
        ).hexdigest()
        return f"t={timestamp},v1={digest}"

    def test_a_correct_signature_is_accepted(self, xpay):
        body = self._body()
        assert XPayGateway().verify_webhook_signature(body, self._header(body)) is True

    def test_a_tampered_body_is_rejected(self, xpay):
        body = self._body()
        header = self._header(body)
        assert (
            XPayGateway().verify_webhook_signature(body + b" ", header) is False
        )

    def test_another_secret_is_rejected(self, xpay):
        body = self._body()
        header = self._header(body, secret="whsec_attacker")
        assert XPayGateway().verify_webhook_signature(body, header) is False

    def test_an_old_timestamp_is_rejected(self, xpay):
        body = self._body()
        header = self._header(body, timestamp=int(time.time()) - 400)
        assert XPayGateway().verify_webhook_signature(body, header) is False

    def test_a_timestamp_just_inside_the_window_is_accepted(self, xpay):
        body = self._body()
        header = self._header(body, timestamp=int(time.time()) - 200)
        assert XPayGateway().verify_webhook_signature(body, header) is True

    def test_an_unconfigured_secret_rejects_everything(self, xpay):
        xpay.XPAY_WEBHOOK_SECRET = ""
        body = self._body()
        header = self._header(body)
        assert XPayGateway().verify_webhook_signature(body, header) is False

    @pytest.mark.parametrize("header", ["", "deadbeef", "t=1,v1=zz"])
    def test_garbage_headers_never_raise(self, xpay, header):
        assert XPayGateway().verify_webhook_signature(self._body(), header) is False

    def test_compute_signature_matches_the_documented_recipe(self, xpay):
        body = b'{"a":1}'
        assert compute_signature(body, "1730000000", WEBHOOK_SECRET) == (
            hmac.new(
                WEBHOOK_SECRET.encode(),
                b'1730000000.{"a":1}',
                hashlib.sha256,
            ).hexdigest()
        )


class TestAmounts:
    def test_amount_to_cents_never_goes_through_float(self):
        assert amount_to_cents(Decimal("99.00")) == 9900
        assert amount_to_cents(Decimal("0.01")) == 1
        assert amount_to_cents(Decimal("1499")) == 149900
