"""SD8 - seed_demo --all (full seed plus the feed and analytics verifiers)."""

from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from accounts.management.commands import seed_demo
from categories.models import Category
from monetization.models import Plan
from orders.models import Order

# 6 x 24 is the smallest size where every trader gets all six order statuses.
TRADERS, CUSTOMERS = 6, 24


@pytest.fixture
def workdir(db, settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path / "media")
    if not Category.objects.filter(is_active=True).exists():
        Category.objects.create(name="SD8 category", slug="sd8-category")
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


def test_parse_summary():
    assert seed_demo.parse_summary("x\nSUMMARY: 5 PASS, 1 FAIL, 2 SKIP\n") == (5, 1, 2)
    assert seed_demo.parse_summary("nothing") is None
    two = "SUMMARY: 1 PASS, 1 FAIL, 1 SKIP\nSUMMARY: 7 PASS, 0 FAIL, 3 SKIP\n"
    assert seed_demo.parse_summary(two) == (7, 0, 3)


@pytest.mark.django_db
def test_all_enables_media_engagement_commerce(workdir):
    output = run(workdir, "--all")
    assert "Engagement " in output
    assert "Commerce " in output
    assert "Verification OK." in output
    assert "Demo verification: feed " in output
    assert "Demo seed complete and verified." in output
    assert Order.objects.exists()


@pytest.mark.django_db
def test_all_fails_when_a_verifier_reports_fail(workdir, monkeypatch):
    def fake_run_verifier(name, buffer_out, *args):
        failed = 1 if name == "verify_demo_feed" else 0
        buffer_out.write(f"SUMMARY: 5 PASS, {failed} FAIL, 0 SKIP\n")

    monkeypatch.setattr(seed_demo, "run_verifier", fake_run_verifier)
    with pytest.raises(CommandError, match="verify_demo_feed reported 1 FAIL"):
        run(workdir, "--all")


@pytest.mark.django_db
def test_all_skips_verifiers_without_customers(workdir, monkeypatch):
    def unexpected_run_verifier(name, buffer_out, *args):
        raise AssertionError(f"{name} must not run without customers")

    monkeypatch.setattr(seed_demo, "run_verifier", unexpected_run_verifier)
    output = run(workdir, "--all", customers=0)
    assert "Verifiers skipped" in output
    assert "Demo seed complete and verified." not in output
