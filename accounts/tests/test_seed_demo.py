"""SD1 tests for the seed_demo management command."""

from io import StringIO

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError

from accounts.management.commands import seed_demo as sd
from businesses.models import BusinessProfile, CustomerProfile
from categories.models import Category
from core.countries import normalize_iso2
from monetization.models import Plan, Subscription
from products.models import Product

User = get_user_model()
pytestmark = pytest.mark.django_db
FREE_BYTES = 100 * 1024 * 1024


@pytest.fixture
def free_plan():
    plan, _ = Plan.objects.update_or_create(
        code="free",
        defaults={
            "name": "Free",
            "duration_days": 1,
            "price": 0,
            "currency": Product.CURRENCY_CHOICES[0][0],
            "storage_bytes": FREE_BYTES,
            "trial_days": 30,
            "is_active": True,
        },
    )
    return plan


@pytest.fixture
def categories():
    parent, _ = Category.objects.get_or_create(
        slug="sd1-test-parent", defaults={"name": "SD1 Test Parent"}
    )
    return [
        Category.objects.get_or_create(
            slug=f"sd1-test-child-{n}",
            defaults={"name": f"SD1 Test Child {n}", "parent": parent},
        )[0]
        for n in range(3)
    ]


@pytest.fixture
def pwfile(tmp_path):
    return tmp_path / "demo_pw.txt"


def run(pwfile, *args):
    out = StringIO()
    call_command("seed_demo", *args, "--password-file", str(pwfile), stdout=out)
    return out.getvalue()


def demo_traders():
    return User.objects.filter(username__startswith="demo_t")


def demo_customers():
    return User.objects.filter(username__startswith="demo_c")


@pytest.fixture
def seeded(free_plan, categories, pwfile):
    run(pwfile, "--traders", "6", "--customers", "4")
    return pwfile


def test_creates_default_population(free_plan, categories, pwfile):
    run(pwfile, "--verify")
    assert demo_traders().count() == 100
    assert demo_customers().count() == 100
    assert Subscription.objects.filter(business__user__username__startswith="demo_t").count() == 100


def test_respects_custom_counts(free_plan, categories, pwfile):
    run(pwfile, "--traders", "3", "--customers", "2")
    assert demo_traders().count() == 3
    assert demo_customers().count() == 2


def test_profiles_and_namespace(seeded):
    for user in demo_traders():
        assert user.email == f"{user.username}@demo.cavallo.test"
        assert user.account_type == "business"
        assert BusinessProfile.objects.filter(user=user).count() == 1
    for user in demo_customers():
        assert user.email == f"{user.username}@demo.cavallo.test"
        assert user.account_type == "customer"
        assert CustomerProfile.objects.filter(user=user).count() == 1
    assert sorted(demo_traders().values_list("username", flat=True))[0] == "demo_t001"


def test_countries_categories_and_phones(seeded, categories):
    profiles = list(BusinessProfile.objects.filter(user__username__startswith="demo_t"))
    assert len({p.country for p in profiles}) >= 4
    # The test DB already holds the migration-seeded categories; the command picks any active child.
    ids = set(Category.objects.filter(is_active=True, parent__isnull=False).values_list("pk", flat=True))
    assert {c.pk for c in categories} <= ids
    for p in profiles:
        assert normalize_iso2(p.country) == p.country
        assert p.category_id in ids
        assert p.phone_number.startswith("+") and sd.is_valid_e164(p.phone_number)
    for c in CustomerProfile.objects.filter(user__username__startswith="demo_c"):
        assert normalize_iso2(c.country) == c.country


def test_every_trader_has_active_free_subscription(seeded, free_plan):
    subs = Subscription.objects.filter(business__user__username__startswith="demo_t")
    assert subs.count() == 6
    for sub in subs.select_related("plan"):
        assert sub.plan_id == free_plan.pk
        assert sub.status in sd.ACTIVE_STATUSES
        assert sub.quota_bytes == FREE_BYTES


def test_idempotent_and_password_printed_once(free_plan, categories, pwfile):
    first = run(pwfile, "--traders", "5", "--customers", "5")
    snapshot = (User.objects.count(), BusinessProfile.objects.count(),
                CustomerProfile.objects.count(), Subscription.objects.count())
    second = run(pwfile, "--traders", "5", "--customers", "5", "--verify")
    assert snapshot == (User.objects.count(), BusinessProfile.objects.count(),
                        CustomerProfile.objects.count(), Subscription.objects.count())
    password = pwfile.read_text().strip().splitlines()[-1]
    assert password in first and password not in second
    user = User.objects.get(username="demo_t001")
    assert user.check_password(password)


def test_reset_deletes_only_demo_records(seeded):
    real = User.objects.create_user(
        username="real_owner", email="real@example.com", password="x-Pass-12345",
        account_type="business",
    )
    real_profile = BusinessProfile.objects.create(
        user=real, business_name="Real Co", business_type="trader", country="EG", city="Cairo"
    )
    run(seeded, "--reset", "--traders", "0", "--customers", "0")
    assert demo_traders().count() == 0 and demo_customers().count() == 0
    assert not BusinessProfile.objects.filter(user__username__startswith="demo_").exists()
    assert not Subscription.objects.filter(business__user__username__startswith="demo_").exists()
    assert User.objects.filter(pk=real.pk).exists()
    assert Subscription.objects.filter(business_id=real_profile.pk).exists()


def test_reset_then_seed_recreates_population(seeded):
    run(seeded, "--reset", "--traders", "6", "--customers", "4", "--verify")
    assert demo_traders().count() == 6 and demo_customers().count() == 4
    assert Subscription.objects.filter(business__user__username__startswith="demo_t").count() == 6


def test_verify_passes_for_valid_population(seeded):
    assert sd.verify_demo(6, 4) == []


def test_verify_detects_missing_subscription(seeded):
    Subscription.objects.filter(business__user__username="demo_t001").delete()
    assert "demo_t001: no subscription" in sd.verify_demo(6, 4)


def test_seeding_again_restores_missing_subscription(seeded):
    Subscription.objects.filter(business__user__username="demo_t001").delete()
    run(seeded, "--traders", "6", "--customers", "4", "--verify")
    assert Subscription.objects.filter(business__user__username="demo_t001").count() == 1


def test_verify_failure_is_a_command_error(seeded, monkeypatch):
    monkeypatch.setattr(sd, "verify_demo", lambda t, c: ["boom"])
    with pytest.raises(CommandError, match="Verification failed"):
        run(seeded, "--traders", "2", "--customers", "2", "--verify")


@pytest.mark.parametrize("module", ["config.settings.prod", "config.settings.staging"])
def test_refuses_production(free_plan, categories, pwfile, settings, module):
    settings.SETTINGS_MODULE = module
    with pytest.raises(CommandError, match="refuses"):
        run(pwfile, "--reset")
    assert not User.objects.filter(username__startswith="demo_").exists()
    assert not pwfile.exists()


def test_missing_free_plan_fails_clearly(categories, pwfile):
    Plan.objects.filter(code="free").delete()
    with pytest.raises(CommandError, match="free"):
        run(pwfile, "--traders", "2", "--customers", "0")
    assert not demo_traders().exists()


def test_never_overwrites_non_demo_user(free_plan, categories, pwfile):
    User.objects.create_user(username="demo_t001", email="someone@example.com", password="x-Pass-12345")
    with pytest.raises(CommandError, match="not a demo user"):
        run(pwfile, "--traders", "2", "--customers", "0")
    assert User.objects.get(username="demo_t001").email == "someone@example.com"
    assert not demo_traders().exclude(username="demo_t001").exists()
