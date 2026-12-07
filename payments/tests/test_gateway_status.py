"""
Part KASH1: the status-check half of the gateway (reconciliation input) for
Kashier, plus the provider-neutral GatewayTransactionStatus it returns.

HTTP is mocked with ``responses``. Shapes follow Kashier's documented
session-status answer. Nothing talks to Kashier.
"""

import pytest
import requests
import responses

from payments.gateways.base import (
    GATEWAY_STATUS_COMPLETED,
    GATEWAY_STATUS_FAILED,
    GATEWAY_STATUS_PENDING,
    GatewayTransactionStatus,
    PaymentGateway,
    PaymentGatewayError,
)
from payments.gateways.kashier import KashierGateway
from payments.tests.factories import make_subscription

pytestmark = pytest.mark.django_db

SECRET_KEY = "test-secret-key"
STATUS_URL = "https://test-api.kashier.io/v3/payment/sessions/session-1/payment"


@pytest.fixture
def kashier_settings(settings):
    settings.KASHIER_SECRET_KEY = SECRET_KEY
    settings.KASHIER_BASE_URL = "https://test-api.kashier.io"
    settings.KASHIER_TIMEOUT_SECONDS = 5
    return settings


@pytest.fixture
def kashier(kashier_settings):
    return kashier_settings


def _subscription(gateway_reference="session-1"):
    sub = make_subscription()
    sub.gateway_reference = gateway_reference
    sub.save(update_fields=["gateway_reference", "updated_at"])
    return sub


def _answer(**overrides):
    data = {
        "transactionId": "txn-1",
        "status": "SUCCESS",
        "amount": "250.00",
        "currency": "EGP",
        "merchantOrderId": "payments-sub-1",
        "method": "card",
    }
    data.update(overrides)
    return {"status": "SUCCESS", "data": data}


class TestGatewayTransactionStatus:
    def test_success_is_completed(self):
        assert (
            GatewayTransactionStatus("t", "o", "m", True, False, False, False, 100, "EGP").status
            == GATEWAY_STATUS_COMPLETED
        )

    def test_final_non_success_is_failed(self):
        assert (
            GatewayTransactionStatus("t", "o", "m", False, False, False, False, 100, "EGP").status
            == GATEWAY_STATUS_FAILED
        )

    @pytest.mark.parametrize("flag", ["pending", "is_voided", "is_refunded"])
    def test_not_final_states_are_pending(self, flag):
        fields = {
            "transaction_id": "t",
            "order_id": "o",
            "merchant_order_id": "m",
            "success": True,
            "pending": False,
            "is_voided": False,
            "is_refunded": False,
            "amount_cents": 100,
            "currency": "EGP",
        }
        fields[flag] = True
        assert GatewayTransactionStatus(**fields).status == GATEWAY_STATUS_PENDING

    def test_is_immutable(self):
        status = GatewayTransactionStatus("t", "o", "m", True, False, False, False, 1, "EGP")
        with pytest.raises(Exception):
            status.success = False


class TestKashierCheckTransactionStatus:
    @responses.activate
    def test_completed(self, kashier):
        responses.add(responses.GET, STATUS_URL, json=_answer(), status=200)

        result = KashierGateway().check_transaction_status(_subscription())

        assert result.transaction_id == "txn-1"
        assert result.success is True
        assert result.status == GATEWAY_STATUS_COMPLETED
        assert result.amount_cents == 25000
        assert result.currency == "EGP"
        assert result.merchant_order_id == "payments-sub-1"

    @responses.activate
    def test_sends_only_the_secret_key(self, kashier):
        responses.add(responses.GET, STATUS_URL, json=_answer(), status=200)

        KashierGateway().check_transaction_status(_subscription())

        request = responses.calls[0].request
        assert request.headers["Authorization"] == SECRET_KEY
        assert "api-key" not in request.headers

    @responses.activate
    def test_failed(self, kashier):
        responses.add(responses.GET, STATUS_URL, json=_answer(status="FAILURE"), status=200)

        result = KashierGateway().check_transaction_status(_subscription())

        assert result.success is False
        assert result.status == GATEWAY_STATUS_FAILED

    @responses.activate
    @pytest.mark.parametrize("status", ["PENDING", "CREATED", "", "IN_PROGRESS"])
    def test_not_final_statuses_stay_pending(self, kashier, status):
        responses.add(responses.GET, STATUS_URL, json=_answer(status=status), status=200)

        result = KashierGateway().check_transaction_status(_subscription())

        assert result.status == GATEWAY_STATUS_PENDING

    @responses.activate
    @pytest.mark.parametrize(
        "status,flag",
        [("VOIDED", "is_voided"), ("REFUNDED", "is_refunded")],
    )
    def test_voided_and_refunded_are_not_final(self, kashier, status, flag):
        responses.add(responses.GET, STATUS_URL, json=_answer(status=status), status=200)

        result = KashierGateway().check_transaction_status(_subscription())

        assert getattr(result, flag) is True
        assert result.status == GATEWAY_STATUS_PENDING

    @responses.activate
    def test_piaster_amounts_are_understood(self, kashier):
        responses.add(responses.GET, STATUS_URL, json=_answer(amount="25000"), status=200)

        result = KashierGateway().check_transaction_status(_subscription())

        assert result.amount_cents == 25000

    @responses.activate
    def test_bad_amount_becomes_none(self, kashier):
        responses.add(responses.GET, STATUS_URL, json=_answer(amount="n/a"), status=200)

        result = KashierGateway().check_transaction_status(_subscription())

        assert result.amount_cents is None

    @responses.activate
    def test_404_means_no_payment_attempted(self, kashier):
        responses.add(responses.GET, STATUS_URL, json={"message": "not found"}, status=404)

        assert KashierGateway().check_transaction_status(_subscription()) is None

    @responses.activate
    def test_answer_without_a_transaction_means_no_payment_attempted(self, kashier):
        responses.add(responses.GET, STATUS_URL, json={"data": {"status": "CREATED"}}, status=200)

        assert KashierGateway().check_transaction_status(_subscription()) is None

    @responses.activate
    def test_no_session_id_means_no_http_call(self, kashier):
        result = KashierGateway().check_transaction_status(_subscription(gateway_reference=""))

        assert result is None
        assert len(responses.calls) == 0

    @responses.activate
    @pytest.mark.parametrize("status", [401, 500, 503])
    def test_server_errors_raise(self, kashier, status):
        responses.add(responses.GET, STATUS_URL, json={"message": "no"}, status=status)

        with pytest.raises(PaymentGatewayError):
            KashierGateway().check_transaction_status(_subscription())

    @responses.activate
    def test_non_json_answer_raises(self, kashier):
        responses.add(responses.GET, STATUS_URL, body="<html>", status=200)

        with pytest.raises(PaymentGatewayError):
            KashierGateway().check_transaction_status(_subscription())

    @responses.activate
    def test_network_error_raises(self, kashier):
        responses.add(responses.GET, STATUS_URL, body=requests.ConnectionError("boom"))

        with pytest.raises(PaymentGatewayError):
            KashierGateway().check_transaction_status(_subscription())

    def test_missing_secret_raises_without_any_http_call(self, kashier):
        kashier.KASHIER_SECRET_KEY = ""

        with pytest.raises(PaymentGatewayError):
            KashierGateway().check_transaction_status(_subscription())


class TestInterface:
    def test_method_is_part_of_the_abstract_interface(self):
        class NoStatus(PaymentGateway):
            def initiate_payment(self, subscription):
                return {}

            def verify_webhook_signature(self, payload, signature):
                return False

        with pytest.raises(TypeError):
            NoStatus()
