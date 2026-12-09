"""
Part XPAY1: XPayGateway.check_transaction_status().

XPay publishes no per-payment status lookup for a Payment Link: its docs say
webhooks report a Checkout Session's status changes and the session must not
be polled, and a link id is not a session id. The gateway therefore answers
None ("the gateway has nothing to report for this payment") without any HTTP
call, and the reconciliation job leaves the payment to the webhook.
"""

import pytest
import responses

from payments.gateways.base import PaymentGatewayError
from payments.gateways.xpay import XPayGateway
from payments.tests.factories import make_subscription

pytestmark = pytest.mark.django_db

SECRET_KEY = "sk_test_abc123"


@pytest.fixture
def xpay_settings(settings):
    settings.XPAY_SECRET_KEY = SECRET_KEY
    settings.XPAY_BASE_URL = "https://api.xpay.app"
    settings.XPAY_TIMEOUT_SECONDS = 5
    return settings


def _subscription(gateway_reference="plink_test_1"):
    subscription = make_subscription("a")
    subscription.gateway_reference = gateway_reference
    subscription.save(update_fields=["gateway_reference", "updated_at"])
    return subscription


class TestXPayHasNoStatusLookup:
    @responses.activate
    def test_a_pending_link_reports_nothing(self, xpay_settings):
        assert XPayGateway().check_transaction_status(_subscription()) is None

    @responses.activate
    def test_it_never_calls_the_api(self, xpay_settings):
        XPayGateway().check_transaction_status(_subscription())
        assert len(responses.calls) == 0

    @responses.activate
    def test_a_payment_without_a_link_reference_also_reports_nothing(
        self, xpay_settings
    ):
        assert (
            XPayGateway().check_transaction_status(
                _subscription(gateway_reference="")
            )
            is None
        )

    def test_an_unconfigured_gateway_raises_instead_of_pretending(
        self, xpay_settings
    ):
        xpay_settings.XPAY_SECRET_KEY = ""
        with pytest.raises(PaymentGatewayError, match="XPAY_SECRET_KEY"):
            XPayGateway().check_transaction_status(_subscription())
