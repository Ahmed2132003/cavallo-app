"""SD7 - verify_demo_feed."""

import re
from decimal import Decimal
from io import StringIO

import pytest
from django.core.management import call_command

from categories.models import Category
from feed.management.commands.verify_demo_feed import (
    Row,
    check_featured_first,
    check_tier_order,
    format_table,
    summarize,
)
from monetization.models import FeaturedSubscription, Plan

TRADERS, CUSTOMERS = 6, 24
DEMO_T = [f"demo_t{i:03d}" for i in range(1, TRADERS + 1)]


@pytest.fixture
def workdir(db, settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path / "media")
    if not Category.objects.filter(is_active=True).exists():
        Category.objects.create(name="SD7 category", slug="sd7-category")
    assert Plan.objects.filter(code="free").exists(), "No 'free' plan in the test DB."
    if not Plan.objects.filter(code__in=["ultra", "infinity"]).exists():
        Plan.objects.create(
            name="SD7 ultra", code="ultra", duration_days=30,
            price=Decimal("1.00"), currency="EGP",
        )
    return tmp_path


@pytest.fixture
def seeded(workdir):
    call_command(
        "seed_demo", "--traders", str(TRADERS), "--customers", str(CUSTOMERS),
        "--password-file", str(workdir / "pw"), "--media", "--engagement",
        "--commerce", stdout=StringIO(),
    )
    return workdir


def verify(*flags):
    out = StringIO()
    call_command(
        "verify_demo_feed", "--traders", str(TRADERS), "--customers", str(CUSTOMERS),
        "--sample", "2", *flags, stdout=out,
    )
    return out.getvalue()


def demo_active():
    return FeaturedSubscription.objects.filter(
        is_active=True, business__user__username__in=DEMO_T
    )


@pytest.mark.django_db
def test_mark_featured_and_output_structure(seeded):
    out = verify("--mark-featured", "5")
    assert demo_active().count() == 5
    assert set(demo_active().values_list("business__user__username", flat=True)) == set(DEMO_T[:5])
    assert "RESULT" in out and "FIRST 10 ITEMS PER FEED" in out
    assert "MANUAL STEPS ON THE PHONE" in out
    assert re.search(r"^SUMMARY: \d+ PASS, \d+ FAIL, \d+ SKIP$", out, re.M)


@pytest.mark.django_db
def test_mark_featured_is_idempotent(seeded):
    verify("--mark-featured", "5")
    first = set(demo_active().values_list("pk", flat=True))
    out = verify("--mark-featured", "5")
    assert set(demo_active().values_list("pk", flat=True)) == first
    assert FeaturedSubscription.objects.filter(business__user__username__in=DEMO_T).count() == 5
    assert "already featured" in out


def test_pure_checks():
    assert check_tier_order(["f", "f", "i", "s", "b"])[0] == "PASS"
    assert check_tier_order(["i", "f", "s"])[0] == "FAIL"
    assert check_tier_order([])[0] == "SKIP"
    assert check_featured_first([True, True, False])[0] == "PASS"
    assert check_featured_first([False, True])[0] == "FAIL"
    assert check_featured_first([False, False])[0] == "SKIP"
    rows = [Row("u", "c", "e", "a", "PASS"), Row("u", "c", "e", "a", "FAIL")]
    assert summarize(rows) == (1, 1, 0)
    assert "RESULT" in format_table(rows)


@pytest.mark.django_db
def test_without_mark_featured_writes_nothing(seeded):
    before = FeaturedSubscription.objects.count()
    out = verify()
    assert FeaturedSubscription.objects.count() == before
    assert re.search(r"^SUMMARY: \d+ PASS, \d+ FAIL, \d+ SKIP$", out, re.M)
