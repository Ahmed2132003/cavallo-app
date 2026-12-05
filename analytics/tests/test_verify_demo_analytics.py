"""SD6 - verify_demo_analytics (structure, not results)."""

import re
from datetime import date, datetime, timedelta
from datetime import timezone as dt_timezone
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from accounts import demo_commerce as commerce
from analytics.management.commands import verify_demo_analytics as verify
from analytics.models import BusinessDailyStats, ContentDailyStats, ProductDailyStats
from analytics.utils import ratio
from categories.models import Category
from content.models import Post
from monetization.models import Plan
from orders.models import Order
from products.models import Product

TRADERS, CUSTOMERS = 6, 24


@pytest.fixture
def workdir(db, settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path / "media")
    if not Category.objects.filter(is_active=True).exists():
        Category.objects.create(name="SD6 category", slug="sd6-category")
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


def check(*flags):
    out = StringIO()
    call_command("verify_demo_analytics", *flags, stdout=out)
    return out.getvalue()


def counts():
    models = (
        Order,
        Post,
        Product,
        BusinessDailyStats,
        ProductDailyStats,
        ContentDailyStats,
    )
    return {m.__name__: m.objects.count() for m in models}


@pytest.mark.django_db
def test_command_prints_table_for_five_traders(workdir):
    run(workdir, "--media", "--engagement", "--commerce")
    text = check("--rollup")
    rows = [line.split(" | ") for line in text.splitlines() if line.startswith("demo_t") and " | " in line]
    assert len({r[0] for r in rows}) >= 5
    names = {r[1] for r in rows}
    for metric in (
        "views",
        "likes",
        "comments",
        "saves",
        "shares",
        "interests",
        "interested_customers",
        "pending",
        "confirmed",
        "completed",
        "cancelled",
        "sales",
        "funnel.views",
        "funnel.interests",
        "funnel.orders",
        "funnel.confirmed",
        "funnel.completed",
    ):
        assert metric in names
    summary = re.search(r"^SUMMARY: (\d+) PASS, (\d+) FAIL, (\d+) SKIP$", text, re.M)
    assert summary
    assert sum(int(n) for n in summary.groups()) == len(rows)


def test_compare_reports_wrong_value():
    key = ("likes", verify.OVERVIEW)
    (result,) = verify.compare({key: 7}, {key: 9})
    assert result.result == "FAIL"
    line = verify.format_failure("demo_t001", result)
    assert "seed=7" in line
    assert "metrics=9" in line
    assert "function=build_overview" in line


@pytest.mark.django_db
def test_no_demo_traders_is_a_command_error():
    with pytest.raises(CommandError, match="No demo traders"):
        check()


@pytest.mark.django_db
def test_without_rollup_is_read_only(workdir):
    run(workdir, "--media", "--engagement", "--commerce")
    before = counts()
    text = check()
    assert counts() == before
    assert "rollups missing" in text


NOW = datetime(2026, 12, 5, 12, 0, tzinfo=dt_timezone.utc)
ALL_FROM, ALL_TO = date(2000, 1, 1), date(2100, 1, 1)
INTEREST_COUNT_KEYS = (
    ("interests", verify.OVERVIEW),
    ("interested_customers", verify.OVERVIEW),
    ("interests", verify.PRODUCTS),
    ("funnel.interests", verify.FUNNEL),
)
INTEREST_RATE_KEYS = (
    ("funnel.rate.views->interests", verify.FUNNEL),
    ("funnel.rate.interests->orders", verify.FUNNEL),
)


def test_interests_in_window_counts_planned_customer_chats():
    for j in range(1, TRADERS + 1):
        chats = [
            a
            for kind, a, target in commerce.planned_actions(TRADERS, CUSTOMERS)
            if kind == "customer_chat" and target == j
        ]
        assert len(chats) == sum(
            1 for i in range(1, CUSTOMERS + 1) if (i + j) % 2 == 0
        )
        args = (j, TRADERS, CUSTOMERS)
        assert verify.interests_in_window(*args, ALL_FROM, ALL_TO, NOW) == len(chats)
        assert verify.interests_in_window(*args, ALL_FROM, date(2000, 1, 1), NOW) == 0
        mid = date(2026, 11, 20)
        left = verify.interests_in_window(*args, ALL_FROM, mid, NOW)
        right = verify.interests_in_window(
            *args, mid + timedelta(days=1), ALL_TO, NOW
        )
        assert left + right == len(chats)


def test_expected_interest_keys_are_not_skipped():
    full = verify.expected_for_trader(
        1, TRADERS, CUSTOMERS, ALL_FROM, ALL_TO, NOW, views_complete=True
    )
    for key in INTEREST_COUNT_KEYS:
        assert isinstance(full[key], int)
        assert full[key] == 12
    for key in INTEREST_RATE_KEYS:
        assert not isinstance(full[key], verify.Skip)

    partial = verify.expected_for_trader(
        1, TRADERS, CUSTOMERS, ALL_FROM, ALL_TO, NOW, views_complete=False
    )
    for key in INTEREST_COUNT_KEYS:
        assert partial[key] == 12
    coverage = {"views_complete": False, "rollup_days": 0, "days_in_range": 30}
    skipped = verify.skip_missing_rollups(partial, coverage)
    for key in INTEREST_COUNT_KEYS:
        assert skipped[key] == 12
    skip = skipped[("funnel.rate.views->interests", verify.FUNNEL)]
    assert isinstance(skip, verify.Skip)
    assert "rollups missing" in skip.reason
    assert not isinstance(
        skipped[("funnel.rate.interests->orders", verify.FUNNEL)], verify.Skip
    )


def test_interest_rates():
    for j in range(1, TRADERS + 1):
        exp = verify.expected_for_trader(
            j, TRADERS, CUSTOMERS, ALL_FROM, ALL_TO, NOW, views_complete=True
        )
        interests = verify.interests_in_window(
            j, TRADERS, CUSTOMERS, ALL_FROM, ALL_TO, NOW
        )
        orders = verify.orders_in_window(j, TRADERS, CUSTOMERS, ALL_FROM, ALL_TO, NOW)
        ordering = len({o[0] for o in orders})
        views = exp[("funnel.views", verify.FUNNEL)]
        assert exp[("funnel.interests", verify.FUNNEL)] == interests
        assert exp[("funnel.rate.views->interests", verify.FUNNEL)] == ratio(
            interests, views
        )
        assert exp[("funnel.rate.interests->orders", verify.FUNNEL)] == ratio(
            ordering, interests
        )
