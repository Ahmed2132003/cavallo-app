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

SESSIONS_URL = "https://test-api.kashier.io/v3/payment/sessions"
SESSION_RESPONSE = {
    "status": "CREATED",
    "_id": "session-0001",
    "sessionUrl": "https://test-api.kashier.io/pay/session-0001",
}


@pytest.fixture
def kashier_settings(settings):
    settings.KASHIER_MID = "MID-TEST-0001"
    settings.KASHIER_PAYMENT_API_KEY = "test-payment-api-key"
    settings.KASHIER_SECRET_KEY = "test-secret-key"
    settings.KASHIER_BASE_URL = "https://test-api.kashier.io"
    settings.KASHIER_WEBHOOK_URL = ""
    settings.KASHIER_REDIRECT_URL = ""
    settings.KASHIER_TIMEOUT_SECONDS = 5
    settings.KASHIER_SESSION_TTL_MINUTES = 30
    settings.KASHIER_MAX_FAILURE_ATTEMPTS = 3
    settings.KASHIER_DISPLAY_LANGUAGE = "ar"
    settings.KASHIER_ALLOWED_METHODS = "card,wallet"
    return settings


class TestWithMockedKashier:
    @responses.activate
    def test_creates_pending_rows_and_returns_payment_url(self, kashier_settings):
        responses.add(
            responses.POST, SESSIONS_URL, json=SESSION_RESPONSE, status=200
        )
        business = make_business()
        plan = make_plan(price="250.00", currency="EGP")

        url = initiate_subscription_payment(business, plan)

        assert url == "https://test-api.kashier.io/pay/session-0001"
        sub = Subscription.objects.get()
        assert sub.status == "pending"
        assert sub.business == business
        assert sub.plan == plan
        assert sub.gateway_reference == "session-0001"  # the session id
        txn = Transaction.objects.get()
        assert txn.subscription == sub
        assert txn.status == "pending"
        assert txn.transaction_id is None
        assert txn.amount == Decimal("250.00")
        assert txn.currency == "EGP"
        # The gateway saw this payments.Subscription's reference.
        body = json.loads(responses.calls[0].request.body)
        assert body["order"] == f"payments-sub-{sub.pk}"
        assert body["amount"] == "250.00"

    @responses.activate
    def test_open_session_is_reused_instead_of_failing(self, kashier_settings):
        # Kashier allows one open session per merchant; a Retry must land on
        # that session instead of a 503 from the checkout route.
        responses.add(
            responses.POST,
            SESSIONS_URL,
            json={
                "error": {"cause": "Session cannot be created"},
                "messages": {
                    "en": "Sessions cannot be created, another session is opened "
                    "or paid",
                },
                "status": "FAILURE",
                "sessionUrl": (
                    "https://payments.kashier.io/session/"
                    "6b17353bbbf05fe9f58d561d?mode=test"
                ),
            },
            status=400,
        )
        business = make_business()
        plan = make_plan(price="250.00", currency="EGP")

        url = initiate_subscription_payment(business, plan)

        assert url == (
            "https://payments.kashier.io/session/6b17353bbbf05fe9f58d561d?mode=test"
        )
        sub = Subscription.objects.get()
        assert sub.status == "pending"
        assert sub.gateway_reference == "6b17353bbbf05fe9f58d561d"
        assert Transaction.objects.get().status == "pending"

    @responses.activate
    def test_http_error_marks_rows_failed_and_reraises(self, kashier_settings):
        responses.add(responses.POST, SESSIONS_URL, json={"detail": "x"}, status=500)
        with pytest.raises(PaymentGatewayError):
            initiate_subscription_payment(make_business(), make_plan())
        sub = Subscription.objects.get()
        txn = Transaction.objects.get()
        assert sub.status == "failed"
        assert txn.status == "failed"
        assert sub.gateway_reference == ""

    @responses.activate
    def test_default_unconfigured_state_fails_cleanly(self, settings):
        settings.KASHIER_MID = ""
        settings.KASHIER_PAYMENT_API_KEY = ""
        settings.KASHIER_SECRET_KEY = ""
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
        # No injection, no Kashier settings: only PAYMENT_GATEWAY changes.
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
        assert "payments.gateways.kashier" not in imported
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
