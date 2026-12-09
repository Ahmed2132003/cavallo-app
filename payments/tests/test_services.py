"""Tests for payments.services.initiate_subscription_payment (P-089 STEP 3)."""

import ast
import json
from decimal import Decimal
from pathlib import Path

import pytest
import responses

import payments.services as services_module
from monetization.models import FeaturedSubscription
from payments.gateways.base import PaymentGatewayError
from payments.models import Subscription, Transaction
from payments.services import initiate_subscription_payment
from payments.tests.factories import make_business, make_plan
from payments.tests.fake_gateway import FakeGateway

pytestmark = pytest.mark.django_db

PRODUCTS_URL = "https://api.xpay.app/products"
PRICES_URL = "https://api.xpay.app/prices"
LINKS_URL = "https://api.xpay.app/payment-links"
LINK_URL = "https://checkout.xpay.app/p/plink_test_0001"


@pytest.fixture
def xpay_settings(settings):
    settings.XPAY_SECRET_KEY = "sk_test_key"
    settings.XPAY_WEBHOOK_SECRET = "whsec_test_secret"
    settings.XPAY_BASE_URL = "https://api.xpay.app"
    settings.XPAY_REDIRECT_URL = ""
    settings.XPAY_CANCEL_URL = ""
    settings.XPAY_TIMEOUT_SECONDS = 5
    settings.XPAY_LINK_TTL_MINUTES = 30
    settings.XPAY_PRODUCT_NAME = "Cavallo subscription"
    return settings


def _add_link_chain(link_id="plink_test_0001"):
    responses.add(responses.POST, PRODUCTS_URL, json={"id": f"prod_{link_id}"})
    responses.add(responses.POST, PRICES_URL, json={"id": f"price_{link_id}"})
    responses.add(
        responses.POST,
        LINKS_URL,
        json={"id": link_id, "url": f"https://checkout.xpay.app/p/{link_id}"},
        status=201,
    )


class TestWithMockedXPay:
    @responses.activate
    def test_creates_pending_rows_and_returns_payment_url(self, xpay_settings):
        _add_link_chain()
        business = make_business()
        plan = make_plan(price="250.00", currency="EGP")

        url = initiate_subscription_payment(business, plan)

        assert url == LINK_URL
        sub = Subscription.objects.get()
        assert sub.status == "pending"
        assert sub.business == business
        assert sub.plan == plan
        # The payment link is the gateway reference the webhook matches on.
        assert sub.gateway_reference == "plink_test_0001"
        txn = Transaction.objects.get()
        assert txn.subscription == sub
        assert txn.status == "pending"
        assert txn.transaction_id is None
        assert txn.amount == Decimal("250.00")
        assert txn.currency == "EGP"

        product_body = json.loads(responses.calls[0].request.body)
        assert product_body["metadata"] == {
            "merchantOrderId": f"payments-sub-{sub.pk}"
        }
        price_body = json.loads(responses.calls[1].request.body)
        assert price_body == {
            "currency": "EGP",
            "unitAmount": 25000,
            "type": "ONE_TIME",
        }
        link_body = json.loads(responses.calls[2].request.body)
        assert link_body["lineItems"] == [
            {"priceId": "price_plink_test_0001", "quantity": 1}
        ]
        assert link_body["metadata"]["merchantOrderId"] == f"payments-sub-{sub.pk}"

    @responses.activate
    def test_a_second_attempt_creates_its_own_link(self, xpay_settings):
        # Part XPAY1: nothing is shared between attempts, so a Retry can never
        # land on an earlier payment's gateway object.
        _add_link_chain("plink_test_first")
        _add_link_chain("plink_test_second")
        business = make_business()
        plan = make_plan(price="250.00", currency="EGP")

        first_url = initiate_subscription_payment(business, plan)
        second_url = initiate_subscription_payment(business, plan)

        assert first_url == "https://checkout.xpay.app/p/plink_test_first"
        assert second_url == "https://checkout.xpay.app/p/plink_test_second"
        assert Subscription.objects.count() == 2
        assert set(
            Subscription.objects.values_list("gateway_reference", flat=True)
        ) == {"plink_test_first", "plink_test_second"}

    @responses.activate
    def test_http_error_marks_rows_failed_and_reraises(self, xpay_settings):
        responses.add(responses.POST, PRODUCTS_URL, json={"error": {}}, status=500)
        with pytest.raises(PaymentGatewayError):
            initiate_subscription_payment(make_business(), make_plan())
        sub = Subscription.objects.get()
        txn = Transaction.objects.get()
        assert sub.status == "failed"
        assert txn.status == "failed"
        assert sub.gateway_reference == ""

    @responses.activate
    def test_default_unconfigured_state_fails_cleanly(self, settings):
        settings.XPAY_SECRET_KEY = ""
        with pytest.raises(PaymentGatewayError, match="not configured"):
            initiate_subscription_payment(make_business(), make_plan())
        assert len(responses.calls) == 0
        assert Subscription.objects.get().status == "failed"


class TestGatewayIsSwappable:
    def test_injected_fake_gateway(self):
        business = make_business()
        plan = make_plan()

        url = initiate_subscription_payment(business, plan, gateway=FakeGateway())

        sub = Subscription.objects.get()
        assert url == f"https://fake-pay.example/checkout/{sub.pk}"
        assert sub.gateway_reference == f"fake-{sub.pk}"
        assert sub.status == "pending"
        assert Transaction.objects.get().status == "pending"

    @responses.activate
    def test_fake_gateway_selected_by_setting_only(self, settings):
        # No injection, no XPay settings: only PAYMENT_GATEWAY changes.
        settings.PAYMENT_GATEWAY = "payments.tests.fake_gateway.FakeGateway"
        url = initiate_subscription_payment(make_business(), make_plan())
        assert url.startswith("https://fake-pay.example/checkout/")
        assert len(responses.calls) == 0  # nothing provider-shaped happened

    def test_bad_gateway_result_is_a_failure(self):
        class BrokenGateway(FakeGateway):
            def initiate_payment(self, subscription):
                return {"payment_url": ""}

        with pytest.raises(PaymentGatewayError):
            initiate_subscription_payment(
                make_business(), make_plan(), gateway=BrokenGateway()
            )
        assert Subscription.objects.get().status == "failed"
        assert Transaction.objects.get().status == "failed"

    def test_calling_code_does_not_import_a_concrete_gateway(self):
        tree = ast.parse(Path(services_module.__file__).read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                imported.add(node.module or "")
            elif isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
        assert "payments.gateways.xpay" not in imported
        assert "payments.gateways.paymob" not in imported
        assert not any(name.startswith("monetization") for name in imported)


class TestBoundaries:
    def test_never_creates_or_activates_featured_state(self):
        business = make_business()
        initiate_subscription_payment(business, make_plan(), gateway=FakeGateway())
        assert FeaturedSubscription.objects.count() == 0
        business.refresh_from_db()
        assert business.is_featured is False

    def test_amount_is_a_snapshot_of_the_plan(self):
        plan = make_plan(price="250.00")
        initiate_subscription_payment(make_business(), plan, gateway=FakeGateway())
        plan.price = Decimal("999.00")
        plan.save()
        assert Transaction.objects.get().amount == Decimal("250.00")

    def test_each_call_creates_a_new_attempt(self):
        business = make_business()
        plan = make_plan()
        initiate_subscription_payment(business, plan, gateway=FakeGateway())
        initiate_subscription_payment(business, plan, gateway=FakeGateway())
        assert Subscription.objects.count() == 2
        assert Transaction.objects.count() == 2
