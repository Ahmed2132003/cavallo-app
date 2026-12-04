"""SD6 - verify_demo_analytics (structure, not results)."""

import re
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from analytics.management.commands import verify_demo_analytics as verify
from analytics.models import BusinessDailyStats, ContentDailyStats, ProductDailyStats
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
