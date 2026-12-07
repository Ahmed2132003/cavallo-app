"""
Part KASH1: Kashier webhook signature gate + payload mapping.

The single most important test here: an invalid signature is rejected with
400 and leaves ZERO side effects, verified by comparing direct DB snapshots
(not just the response code).
"""

import json
from unittest import mock

import pytest
from rest_framework.test import APIClient

from payments import views as views_module
from payments.tests.webhook_helpers import (
    SECRET,
    WEBHOOK_URL,
    build_payload,
    db_snapshot,
    make_pending_payment,
    post_webhook,
    sign,
)
from payments.views import WebhookEvent, build_webhook_event

pytestmark = pytest.mark.django_db


@pytest.fixture
def client():
    # No credentials at all: the endpoint must work unauthenticated.
    return APIClient()


@pytest.fixture
def configured(settings):
    settings.KASHIER_PAYMENT_API_KEY = SECRET
    return settings


def _tampered_after_signing():
    payload = build_payload()
    signature = sign(payload)
    payload["data"]["amount"] = "0.01"  # attacker edits the amount
    return payload, signature


class TestInvalidSignatureIsRejectedWithZeroSideEffects:
    @pytest.mark.parametrize(
        "case",
        ["wrong_secret", "tampered_body", "missing_signature", "garbage", "empty"],
    )
    def test_rejected_and_db_untouched(self, client, configured, case):
        make_pending_payment()
        before = db_snapshot()
        payload = build_payload()

        if case == "wrong_secret":
            response = post_webhook(client, payload, secret="attacker-secret")
        elif case == "tampered_body":
            tampered, signature = _tampered_after_signing()
            response = post_webhook(client, tampered, hmac_value=signature)
        elif case == "missing_signature":
            response = post_webhook(client, payload, send_hmac=False)
        elif case == "garbage":
            response = post_webhook(client, payload, hmac_value="deadbeef")
        else:
            response = post_webhook(client, payload, hmac_value="")

        assert response.status_code == 400
        assert db_snapshot() == before

    def test_unconfigured_key_rejects_even_a_well_formed_signature(
        self, client, settings
    ):
        settings.KASHIER_PAYMENT_API_KEY = ""
        make_pending_payment()
        before = db_snapshot()
        payload = build_payload()

        response = post_webhook(client, payload, hmac_value=sign(payload, ""))

        assert response.status_code == 400
        assert db_snapshot() == before

    def test_non_json_body_is_rejected(self, client, configured):
        make_pending_payment()
        before = db_snapshot()

        response = client.post(
            WEBHOOK_URL,
            data="not json",
            content_type="application/json",
            HTTP_X_KASHIER_SIGNATURE="abc",
        )

        assert response.status_code == 400
        assert db_snapshot() == before

    def test_signature_is_checked_before_the_payload_is_parsed(
        self, client, configured
    ):
        with mock.patch.object(views_module, "build_webhook_event") as parse:
            response = post_webhook(client, build_payload(), hmac_value="deadbeef")

        assert response.status_code == 400
        parse.assert_not_called()


class TestVerifiedPayload:
    def test_no_authentication_is_required(self, client, configured):
        response = post_webhook(client, build_payload())
        assert response.status_code not in (401, 403)

    def test_verified_payload_without_a_transaction_id_is_rejected(
        self, client, configured
    ):
        payload = build_payload()
        del payload["data"]["transactionId"]
        response = post_webhook(client, payload)  # correctly signed
        assert response.status_code == 400

    def test_gateway_comes_from_the_configured_setting(self, client, settings):
        # FakeGateway accepts only the literal signature "valid": proves the
        # view goes through get_gateway(), not a hard-wired Kashier.
        settings.PAYMENT_GATEWAY = "payments.tests.fake_gateway.FakeGateway"
        ok = post_webhook(client, build_payload(), hmac_value="valid")
        bad = post_webhook(client, build_payload(), hmac_value="nope")
        assert ok.status_code == 200
        assert bad.status_code == 400

    def test_only_post_is_allowed(self, client, configured):
        assert client.get(WEBHOOK_URL).status_code == 405


class TestEventMapping:
    def _raw(self, **kwargs):
        kwargs.setdefault("merchant_order_id", "payments-sub-1")
        return json.dumps(build_payload(**kwargs)).encode()

    def test_extracts_the_fields_we_use(self):
        event = build_webhook_event(self._raw())
        assert event == WebhookEvent(
            transaction_id="txn-900001",
            order_id="",
            merchant_order_id="payments-sub-1",
            success=True,
            pending=False,
            is_voided=False,
            is_refunded=False,
            amount_cents=25000,
            currency="EGP",
        )

    def test_pounds_in_the_body_become_piasters(self):
        payload = build_payload()
        assert payload["data"]["amount"] == "250.00"
        assert build_webhook_event(json.dumps(payload).encode()).amount_cents == 25000

    def test_piasters_in_the_body_are_accepted_too(self):
        payload = build_payload()
        payload["data"]["amount"] = "25000"
        assert build_webhook_event(json.dumps(payload).encode()).amount_cents == 25000

    def test_failed_payment_is_not_success(self):
        assert build_webhook_event(self._raw(success=False)).success is False

    def test_pending_is_pending(self):
        assert build_webhook_event(self._raw(pending=True)).pending is True

    @pytest.mark.parametrize(
        "status,flag",
        [("VOIDED", "is_voided"), ("REFUNDED", "is_refunded")],
    )
    def test_voided_and_refunded(self, status, flag):
        event = build_webhook_event(self._raw(status=status))
        assert getattr(event, flag) is True
        assert event.success is False

    def test_the_event_name_is_not_a_success_signal(self):
        # event="pay" with status FAILURE must be a failure.
        event = build_webhook_event(self._raw(event="pay", status="FAILURE"))
        assert event.success is False

    @pytest.mark.parametrize(
        "raw",
        [b"not json", b"[]", b'{"data": []}', b'{"data": {}}', b'{"x": 1}'],
    )
    def test_unusable_shapes_return_none(self, raw):
        assert build_webhook_event(raw) is None
