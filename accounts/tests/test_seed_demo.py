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
from social.models import Follow
from social.services import follow_business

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


def test_reset_deletes_demo_products_before_the_profile(seeded):
    """Product.business is PROTECT: reset must delete demo content first.

    Windows run of part/SD3 hit ProtectedError on BusinessProfile.delete()
    because a demo trader still owned a Product. Reset now clears the
    demo-owned content rows before the profiles.
    """
    business = BusinessProfile.objects.get(user__username="demo_t001")
    product = Product.objects.create(
        business=business,
        category=Category.objects.create(name="Reset Demo Category"),
        name="Demo Product",
        description="d",
        price="10.00",
        currency=Product.CURRENCY_EGP,
    )
    real = User.objects.create_user(
        username="real_owner2", email="real2@example.com", password="x-Pass-12345",
        account_type="business",
    )
    real_profile = BusinessProfile.objects.create(
        user=real, business_name="Real Two", business_type="trader", country="EG", city="Cairo"
    )
    real_product = Product.objects.create(
        business=real_profile,
        category=Category.objects.create(name="Real Category"),
        name="Real Product",
        description="d",
        price="20.00",
        currency=Product.CURRENCY_EGP,
    )

    run(seeded, "--reset", "--traders", "0", "--customers", "0")

    assert not Product._base_manager.filter(pk=product.pk).exists()
    assert not BusinessProfile._base_manager.filter(pk=business.pk).exists()
    assert demo_traders().count() == 0 and demo_customers().count() == 0
    assert Product._base_manager.filter(pk=real_product.pk).exists()
    assert BusinessProfile._base_manager.filter(pk=real_profile.pk).exists()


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


# --------------------------------------------------------------------------
# SD3: follow graph
# --------------------------------------------------------------------------


@pytest.fixture
def notifications(monkeypatch):
    """Record calls to the real enqueue_notification helper (no delivery)."""
    calls = []
    monkeypatch.setattr(
        "notifications.tasks.enqueue_notification",
        lambda **kwargs: calls.append(kwargs),
    )
    return calls


def demo_follows():
    return Follow.objects.filter(follower__username__startswith="demo_")


def follow_pairs():
    return set(
        demo_follows().values_list("follower__username", "business__user__username")
    )


def expected_pairs(traders, customers):
    t = [sd.demo_username("t", i) for i in range(1, traders + 1)]
    c = [sd.demo_username("c", i) for i in range(1, customers + 1)]
    return {(f, x) for f in c + t for x in t if f != x}


def counter_snapshot():
    return (
        sorted(
            BusinessProfile.objects.filter(
                user__username__startswith="demo_t"
            ).values_list("user__username", "follower_count")
        ),
        sorted(
            User.objects.filter(username__startswith="demo_").values_list(
                "username", "following_count"
            )
        ),
    )


def test_seed_demo_creates_complete_follow_graph(free_plan, categories, pwfile):
    out = run(pwfile, "--traders", "3", "--customers", "2", "--verify")
    rows = list(
        demo_follows().values_list("follower__username", "business__user__username")
    )
    assert len(rows) == 12
    assert len(set(rows)) == 12
    assert set(rows) == expected_pairs(3, 2)
    assert all(follower != trader for follower, trader in rows)
    assert "Follows: created 12, already present 0." in out
    assert "demo_t001: 4 followers" in out


def test_seed_demo_follow_graph_is_idempotent(free_plan, categories, pwfile):
    run(pwfile, "--traders", "3", "--customers", "2")
    pairs, counters = follow_pairs(), counter_snapshot()
    second = run(pwfile, "--traders", "3", "--customers", "2", "--verify")
    assert demo_follows().count() == 12
    assert follow_pairs() == pairs
    assert counter_snapshot() == counters
    assert "Follows: created 0, already present 12." in second


def test_seed_demo_follow_counters_match_follow_rows(seeded):
    # 6 traders + 4 customers: each trader has 4 + 5 followers.
    assert demo_follows().count() == 54
    for profile in BusinessProfile.objects.filter(user__username__startswith="demo_t"):
        rows = Follow.objects.filter(business=profile).count()
        assert profile.follower_count == rows == 9
    for user in User.objects.filter(username__startswith="demo_"):
        rows = Follow.objects.filter(follower=user).count()
        assert user.following_count == rows
        assert rows == (5 if user.username.startswith("demo_t") else 6)


def test_seed_demo_follow_graph_repairs_missing_relationships(seeded):
    from django.db.models import F

    follow = Follow.objects.get(
        follower__username="demo_c001", business__user__username="demo_t002"
    )
    business_id, follower_id = follow.business_id, follow.follower_id
    follow.delete()
    # Do what a real unfollow does, so only the relationship is missing.
    BusinessProfile.objects.filter(pk=business_id).update(
        follower_count=F("follower_count") - 1
    )
    User.objects.filter(pk=follower_id).update(following_count=F("following_count") - 1)
    assert demo_follows().count() == 53

    out = run(seeded, "--traders", "6", "--customers", "4", "--verify")
    assert "Follows: created 1, already present 53." in out
    assert demo_follows().count() == 54
    assert follow_pairs() == expected_pairs(6, 4)
    assert (
        Follow.objects.filter(
            follower__username="demo_c001", business__user__username="demo_t002"
        ).count()
        == 1
    )


def test_seed_demo_follows_notify_through_real_service(
    free_plan, categories, pwfile, notifications
):
    run(pwfile, "--traders", "3", "--customers", "2")
    assert len(notifications) == 12
    assert {n["notification_type"] for n in notifications} == {"new_follower"}
    from collections import Counter

    per_owner = Counter(n["recipient_id"] for n in notifications)
    assert per_owner == {u.pk: 4 for u in demo_traders()}
    run(pwfile, "--traders", "3", "--customers", "2")
    assert len(notifications) == 12  # second run notifies nobody


def test_seed_demo_traders_have_199_followers(
    free_plan, categories, pwfile, notifications
):
    from django.db.models import Count

    out = run(pwfile, "--verify")
    assert demo_follows().count() == 19900
    counts = dict(
        Follow.objects.filter(business__user__username__startswith="demo_t")
        .order_by()
        .values_list("business__user__username")
        .annotate(n=Count("pk"))
    )
    assert len(counts) == 100 and set(counts.values()) == {199}
    assert set(
        BusinessProfile.objects.filter(
            user__username__startswith="demo_t"
        ).values_list("follower_count", flat=True)
    ) == {199}
    assert "demo_t001: 199 followers" in out
    assert "demo_t100: 199 followers" in out


def test_seed_demo_zero_customers_still_links_traders(free_plan, categories, pwfile):
    run(pwfile, "--traders", "3", "--customers", "0", "--verify")
    assert follow_pairs() == expected_pairs(3, 0)
    assert demo_follows().count() == 6


def test_seed_demo_zero_traders_creates_no_follows(free_plan, categories, pwfile):
    run(pwfile, "--traders", "0", "--customers", "2", "--verify")
    assert not Follow.objects.exists()


def test_seed_demo_smaller_counts_keep_existing_follows(seeded):
    run(seeded, "--traders", "3", "--customers", "2", "--verify")
    assert demo_follows().count() == 54
    assert demo_traders().count() == 6 and demo_customers().count() == 4


def test_reset_removes_demo_follows(seeded):
    run(seeded, "--reset", "--traders", "0", "--customers", "0")
    assert not Follow.objects.filter(follower__username__startswith="demo_").exists()
    assert not Follow.objects.filter(
        business__user__username__startswith="demo_"
    ).exists()


def test_verify_detects_missing_follow(seeded):
    Follow.objects.filter(
        follower__username="demo_c001", business__user__username="demo_t001"
    ).delete()
    assert "demo_c001: not following demo_t001" in sd.verify_demo(6, 4)


def test_verify_detects_self_follow(seeded):
    trader = User.objects.get(username="demo_t001")
    Follow.objects.create(follower=trader, business=trader.business_profile)
    assert "demo_t001: follows itself" in sd.verify_demo(6, 4)


def test_verify_detects_counter_mismatch(seeded):
    BusinessProfile.objects.filter(user__username="demo_t001").update(follower_count=0)
    User.objects.filter(username="demo_c001").update(following_count=0)
    problems = sd.verify_demo(6, 4)
    assert any(p.startswith("demo_t001: follower_count") for p in problems)
    assert any(p.startswith("demo_c001: following_count") for p in problems)


def test_counter_mismatch_makes_command_fail(seeded):
    BusinessProfile.objects.filter(user__username="demo_t001").update(follower_count=0)
    with pytest.raises(CommandError, match="Verification failed"):
        run(seeded, "--traders", "6", "--customers", "4", "--verify")


def test_follow_graph_verification_passes_after_seed(seeded):
    assert sd.verify_follow_graph(6, 4) == []


def _service_fixture():
    owner = User.objects.create_user(
        username="svc_owner", email="svc_owner@example.com",
        password="x-Pass-12345", account_type="business",
    )
    business = BusinessProfile.objects.create(
        user=owner, business_name="Svc Co", business_type="trader",
        country="EG", city="Cairo",
    )
    fan = User.objects.create_user(
        username="svc_fan", email="svc_fan@example.com", password="x-Pass-12345"
    )
    return owner, business, fan


def test_follow_business_service_is_idempotent(free_plan, notifications):
    owner, business, fan = _service_fixture()
    assert follow_business(fan, business) is True
    assert follow_business(fan, business) is False
    business.refresh_from_db()
    fan.refresh_from_db()
    assert business.follower_count == 1 and fan.following_count == 1
    assert Follow.objects.filter(follower=fan, business=business).count() == 1
    assert len(notifications) == 1
    assert notifications[0]["recipient_id"] == owner.pk
    assert notifications[0]["notification_type"] == "new_follower"
    assert notifications[0]["target_id"] == business.pk


def test_follow_business_service_no_notification_for_own_business(
    free_plan, notifications
):
    owner, business, _fan = _service_fixture()
    assert follow_business(owner, business) is True
    assert notifications == []


def test_follow_endpoint_still_follows_through_service(free_plan, notifications):
    from rest_framework.test import APIClient

    owner, business, fan = _service_fixture()
    client = APIClient()
    client.force_authenticate(fan)
    url = f"/api/v1/businesses/{business.pk}/follow/"
    for _ in range(2):
        response = client.post(url)
        assert response.status_code == 200
        assert response.data == {"following": True}
    business.refresh_from_db()
    fan.refresh_from_db()
    assert business.follower_count == 1 and fan.following_count == 1
    assert len(notifications) == 1
