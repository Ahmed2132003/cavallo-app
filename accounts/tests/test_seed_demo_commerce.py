"""SD5 - seed_demo --commerce (chats, messages and orders)."""

from datetime import timedelta
from decimal import Decimal
from io import StringIO

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone
from rest_framework.test import APIClient

from accounts import demo_commerce as commerce
from categories.models import Category
from chat.models import Conversation, Message
from monetization.models import Plan
from orders.models import Order, OrderEvent
from orders.services import compute_total

User = get_user_model()

# 6 x 24 is the smallest size where every trader gets all six order statuses.
TRADERS, CUSTOMERS = 6, 24


@pytest.fixture
def workdir(db, settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path / "media")
    if not Category.objects.filter(is_active=True).exists():
        Category.objects.create(name="SD5 category", slug="sd5-category")
    assert Plan.objects.filter(code="free").exists(), "No 'free' plan in the test DB."
    return tmp_path


def run(workdir, *flags, traders=TRADERS, customers=CUSTOMERS):
    out = StringIO()
    call_command(
        "seed_demo",
        "--traders",
        str(traders),
        "--customers",
        str(customers),
        "--password-file",
        str(workdir / "pw"),
        *flags,
        stdout=out,
    )
    return out.getvalue()


@pytest.fixture
def seeded(workdir):
    run(workdir, "--media", "--commerce", "--verify")
    return workdir


def counts():
    return {
        "conversations": Conversation.objects.count(),
        "messages": Message.objects.count(),
        "orders": Order.objects.count(),
        "events": OrderEvent.objects.count(),
    }


def trader_orders(j):
    return Order.objects.filter(business__user__username=f"demo_t{j:03d}")


@pytest.mark.django_db
def test_commerce_requires_media(workdir):
    with pytest.raises(CommandError, match="--commerce requires --media"):
        run(workdir, "--commerce")


@pytest.mark.django_db
def test_conversations_and_messages_match_the_plan(seeded):
    want = commerce.expected_counts(TRADERS, CUSTOMERS)
    assert Conversation.objects.count() == want["conversations"] == 75
    assert Message.objects.count() == want["messages"] == 222
    assert want["orders"] == 36
    assert Message.objects.filter(conversation__isnull=True).count() == 0


@pytest.mark.django_db
def test_every_trader_has_all_six_statuses(seeded):
    for j in range(1, TRADERS + 1):
        statuses = set(trader_orders(j).values_list("status", flat=True))
        assert statuses == set(commerce.STATUSES), f"trader {j}: {statuses}"


@pytest.mark.django_db
def test_totals_are_quantity_times_price(seeded):
    assert Order.objects.count() > 0
    for order in Order.objects.all():
        assert order.total_amount == order.quantity * order.agreed_unit_price
        assert order.total_amount == compute_total(order.quantity, order.agreed_unit_price)
    totals = {
        j: sum((o.total_amount for o in trader_orders(j)), Decimal("0.00"))
        for j in range(1, TRADERS + 1)
    }
    assert totals == {
        1: Decimal("2540"),
        2: Decimal("2610"),
        3: Decimal("2240"),
        4: Decimal("2340"),
        5: Decimal("2190"),
        6: Decimal("2050"),
    }


@pytest.mark.django_db
def test_event_history_is_valid(seeded):
    for order in Order.objects.all():
        events = list(order.events.order_by("id"))
        assert events[0].event_type == "created"
        assert events[0].to_status == "pending"
        assert len(events) == 1 + len(commerce.STEPS[order.status])
        assert events[-1].to_status == order.status or order.status == "pending"
        previous = "pending"
        for event, step in zip(events[1:], commerce.STEPS[order.status]):
            assert (event.from_status, event.to_status) == (previous, step)
            previous = step


@pytest.mark.django_db
def test_data_matches_the_formulas(seeded):
    want = commerce.expected_counts(TRADERS, CUSTOMERS)
    assert counts() == {
        "conversations": want["conversations"],
        "messages": want["messages"],
        "orders": want["orders"],
        "events": want["order_events"],
    }
    per_trader = commerce.expected_trader_totals(TRADERS, CUSTOMERS)
    for j, info in per_trader.items():
        orders = trader_orders(j)
        assert orders.count() == info["orders"]
        for status, n in info["by_status"].items():
            assert orders.filter(status=status).count() == n
    assert commerce.verify_commerce(TRADERS, CUSTOMERS) == []


@pytest.mark.django_db
def test_running_twice_changes_nothing(seeded):
    before = counts()
    first_ids = set(Order.objects.values_list("pk", flat=True))
    out = run(seeded, "--media", "--commerce", "--verify")
    assert counts() == before
    assert set(Order.objects.values_list("pk", flat=True)) == first_ids
    assert "Verification OK" in out


@pytest.mark.django_db
def test_timestamps_spread_over_thirty_days(seeded):
    now = timezone.now()
    stamps = list(Order.objects.values_list("created_at", flat=True))
    assert max(stamps) <= now
    assert min(stamps) >= now - timedelta(days=31)
    assert len({s.date() for s in stamps}) >= 10
    for event in OrderEvent.objects.all():
        assert event.created_at <= now


@pytest.mark.django_db
def test_reset_removes_the_commerce_rows(seeded):
    assert Order.objects.exists()
    run(seeded, "--reset")
    assert counts() == {"conversations": 0, "messages": 0, "orders": 0, "events": 0}


@pytest.mark.django_db
def test_order_list_api_shows_seeded_orders(seeded):
    client = APIClient()
    customer = Order.objects.select_related("customer").first().customer
    client.force_authenticate(customer)
    response = client.get("/api/v1/orders/my/")
    assert response.status_code == 200
    ids = {row["id"] for row in response.json()["results"]}
    assert ids
    assert ids <= set(Order.objects.filter(customer=customer).values_list("pk", flat=True))

    merchant = Order.objects.select_related("business__user").first().business.user
    client.force_authenticate(merchant)
    response = client.get("/api/v1/orders/")
    assert response.status_code == 200
    assert response.json()["results"]
