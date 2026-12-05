"""
SD1 - seed_demo: deterministic, namespaced demo traders and customers.

    python manage.py seed_demo [--reset] [--traders 100] [--customers 100]
                               [--verify] [--password-file PATH]
                               [--media] [--engagement] [--commerce] [--all]

Scope: users, BusinessProfile / CustomerProfile and the Free plan. With
--media each trader also gets a product, a post and a reel
(accounts/demo_media.py, SD2). SD3 adds the follow graph: every customer
and every trader follows every demo trader (never itself), created through
social.services.follow_business so counters and notifications stay real.
SD4: --engagement (needs --media) adds likes, comments, saves, shares and
views; the formulas are documented in accounts/demo_engagement.py.
SD8: --all runs --media --engagement --commerce --verify, then the
verify_demo_feed and verify_demo_analytics --rollup commands, and fails if
either one reports a FAIL (docs/DEMO_QA.md).

* Namespace: usernames demo_t001.. / demo_c001.., emails
  <username>@demo.cavallo.test. Only rows matching BOTH are ever reset.
* Free plan: the BusinessProfile post_save signal in monetization/signals.py
  creates it via create_free_subscription(). This command never builds a
  Subscription itself; it only calls that same idempotent service again as a
  safety net for a profile that exists without a subscription.
* Refuses to run when the settings module is prod/production/staging.
* Password: one password for every demo user. It is generated once, saved
  to a gitignored file and printed once. Re-runs reuse the file and print
  nothing.
* --reset deletes the demo rows, then seeding continues with the requested
  counts (pass --traders 0 --customers 0 for a pure reset).
* --verify runs after seeding; any problem makes the command fail.
"""

import os
import random
import re
import secrets
from io import StringIO
from pathlib import Path


def parse_summary(text):
    """Return (passed, failed, skipped) from the last SUMMARY line, or None."""
    found = re.findall(
        r"^SUMMARY:[ \t]*(\d+)[ \t]+PASS,[ \t]*(\d+)[ \t]+FAIL,[ \t]*(\d+)[ \t]+SKIP[ \t\r]*$",
        text,
        flags=re.MULTILINE,
    )
    if not found:
        return None
    return tuple(int(value) for value in found[-1])


def run_verifier(name, buffer_out, *args):
    """Run a verifier management command, writing its stdout into buffer_out."""
    from django.core.management import call_command

    call_command(name, *args, stdout=buffer_out)

import phonenumbers
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.core.exceptions import ObjectDoesNotExist
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Count
from django.db.models.functions import Lower

from accounts import demo_engagement, demo_media
from businesses.models import BusinessProfile, CustomerProfile
from categories.models import Category
from core.countries import COUNTRIES_BY_ISO2, normalize_iso2
from monetization.models import Plan, Subscription
from monetization.services import create_free_subscription
from social.models import Follow
from social.services import follow_business

User = get_user_model()

EMAIL_DOMAIN = "demo.cavallo.test"
DEMO_USERNAME_REGEX = r"^demo_[tc][0-9]{3,}$"
BLOCKED_SETTINGS = {"prod", "production", "staging"}
DEFAULT_PASSWORD_FILE = ".demo_seed_password"
# "100 MB" accepted as decimal or binary megabytes.
FREE_QUOTA_RANGE = (100 * 1000 * 1000, 100 * 1024 * 1024)
ACTIVE_STATUSES = (Subscription.STATUS_TRIALING, Subscription.STATUS_ACTIVE)

# iso2 -> (mobile prefixes, digits after the prefix, cities). Candidates are
# always re-validated with phonenumbers; see make_phone().
SEED_COUNTRIES = {
    "EG": (("10", "11", "12", "15"), 8, ("Cairo", "Giza", "Alexandria")),
    "SA": (("50", "53", "55", "56"), 7, ("Riyadh", "Jeddah", "Dammam")),
    "AE": (("50", "52", "55", "56"), 7, ("Dubai", "Abu Dhabi", "Sharjah")),
    "JO": (("77", "78", "79"), 7, ("Amman", "Irbid", "Zarqa")),
    "KW": (("5", "6", "9"), 7, ("Kuwait City", "Hawalli", "Salmiya")),
    "QA": (("33", "55", "66", "77"), 6, ("Doha", "Al Rayyan", "Al Wakrah")),
    "MA": (("6", "7"), 8, ("Casablanca", "Rabat", "Marrakesh")),
    "BH": (("3",), 7, ("Manama", "Riffa", "Muharraq")),
}
SEED_ISO = tuple(SEED_COUNTRIES)


def demo_username(kind, index):
    return f"demo_{kind}{index:03d}"


def demo_email(username):
    return f"{username}@{EMAIL_DOMAIN}"


def is_prod_settings():
    module = getattr(settings, "SETTINGS_MODULE", "") or ""
    return module.rsplit(".", 1)[-1].lower() in BLOCKED_SETTINGS


def is_valid_e164(value):
    try:
        parsed = phonenumbers.parse(value, None)
    except phonenumbers.NumberParseException:
        return False
    return phonenumbers.is_valid_number(parsed) and (
        phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
        == value
    )


def make_phone(iso2, rng):
    """Deterministic valid E.164 mobile number for ``iso2``."""
    prefixes, rest, _cities = SEED_COUNTRIES[iso2]
    dial = COUNTRIES_BY_ISO2[iso2].dial_code
    for _ in range(40):
        digits = "".join(rng.choice("0123456789") for _ in range(rest))
        number = dial + rng.choice(prefixes) + digits
        if is_valid_e164(number):
            return number
    example = phonenumbers.example_number_for_type(
        iso2, phonenumbers.PhoneNumberType.MOBILE
    )
    if example is None:
        raise CommandError(f"Cannot build a valid phone number for {iso2}.")
    return phonenumbers.format_number(example, phonenumbers.PhoneNumberFormat.E164)


def _related(obj, attr):
    try:
        return getattr(obj, attr)
    except ObjectDoesNotExist:
        return None


def _delete_demo_owned_content(business_ids, user_ids):
    """Delete demo-owned rows whose FKs PROTECT BusinessProfile or User.

    BusinessProfile is protected by Product, Post, Reel, Story, Order,
    chat.ProductInterest and the analytics event tables, and User by
    Order.customer, so deleting a demo profile (or user) while any of those
    rows exist raises ProtectedError. Rows go through querysets, which bypass
    the per-model delete() overrides (OrderEvent is append-only per instance;
    a queryset delete is the supported escape hatch).

    Empty id lists make every filter a no-op, so callers need no guard.
    """
    from django.db.models import Q

    from analytics.models import (
        ContentViewEvent,
        ExternalContentMetricSnapshot,
        ProductViewEvent,
    )
    from chat.models import ConversationProductInterest
    from content.models import Post, Reel
    from orders.models import Order, OrderEvent
    from products.models import Product
    from stories.models import Story

    demo_orders = Order.objects.filter(
        Q(business_id__in=business_ids) | Q(customer_id__in=user_ids)
    )
    OrderEvent.objects.filter(order__in=demo_orders).delete()
    demo_orders.delete()

    ConversationProductInterest.objects.filter(
        Q(business_id__in=business_ids) | Q(customer_id__in=user_ids)
    ).delete()
    ProductViewEvent.objects.filter(business_id__in=business_ids).delete()
    ContentViewEvent.objects.filter(business_id__in=business_ids).delete()
    ExternalContentMetricSnapshot.objects.filter(
        business_id__in=business_ids
    ).delete()

    # ModerationQueue points at Post/Reel through a generic FK, so deleting the
    # content does not remove its queue rows. Do it before the content goes,
    # while the ids are still known (demo_media.delete_media runs later and
    # would find nothing).
    from django.contrib.contenttypes.models import ContentType
    from moderation.models import ModerationQueue

    for model in (Post, Reel):
        ids = list(
            model._base_manager.filter(business_id__in=business_ids).values_list(
                "pk", flat=True
            )
        )
        ModerationQueue.objects.filter(
            content_type=ContentType.objects.get_for_model(model),
            object_id__in=ids,
        ).delete()

    Product._base_manager.filter(business_id__in=business_ids).delete()
    Post._base_manager.filter(business_id__in=business_ids).delete()
    Reel._base_manager.filter(business_id__in=business_ids).delete()
    Story._base_manager.filter(business_id__in=business_ids).delete()


def reset_demo():
    """Delete ONLY demo rows (username AND email namespace). Returns count."""
    ids = list(
        User.objects.filter(
            username__regex=DEMO_USERNAME_REGEX,
            email__iendswith="@" + EMAIL_DOMAIN,
            is_staff=False,
            is_superuser=False,
        ).values_list("pk", flat=True)
    )
    business_ids = list(
        BusinessProfile._base_manager.filter(user_id__in=ids).values_list(
            "pk", flat=True
        )
    )
    _delete_demo_owned_content(business_ids, ids)
    Subscription.objects.filter(business__user_id__in=ids).delete()
    # Content FKs to BusinessProfile are PROTECT, so it goes first.
    demo_media.delete_media(ids)
    BusinessProfile._base_manager.filter(user_id__in=ids).delete()
    CustomerProfile._base_manager.filter(user_id__in=ids).delete()
    User.objects.filter(pk__in=ids).delete()
    return len(ids)


def verify_demo(traders, customers):
    """Return a list of problem strings (empty list = everything is fine)."""
    problems = []
    t_names = [demo_username("t", i) for i in range(1, traders + 1)]
    c_names = [demo_username("c", i) for i in range(1, customers + 1)]
    users = {
        u.username: u
        for u in User.objects.filter(username__in=t_names + c_names).select_related(
            "business_profile__subscription__plan", "customer_profile"
        )
    }
    for name in t_names:
        user = users.get(name)
        if user is None:
            problems.append(f"{name}: user missing")
            continue
        if user.email != demo_email(name) or user.account_type != "business":
            problems.append(f"{name}: wrong email or account_type")
        profile = _related(user, "business_profile")
        if profile is None or getattr(profile, "is_deleted", False):
            problems.append(f"{name}: BusinessProfile missing")
            continue
        if not profile.business_name or not profile.city:
            problems.append(f"{name}: incomplete BusinessProfile")
        if normalize_iso2(profile.country) != profile.country:
            problems.append(f"{name}: invalid country {profile.country!r}")
        if profile.category_id is None:
            problems.append(f"{name}: no category")
        if not is_valid_e164(profile.phone_number):
            problems.append(f"{name}: invalid phone {profile.phone_number!r}")
        sub = _related(profile, "subscription")
        if sub is None:
            problems.append(f"{name}: no subscription")
        elif sub.plan.code != "free" or sub.status not in ACTIVE_STATUSES:
            problems.append(f"{name}: subscription not an active free plan")
        elif not FREE_QUOTA_RANGE[0] <= sub.quota_bytes <= FREE_QUOTA_RANGE[1]:
            problems.append(f"{name}: free quota is {sub.quota_bytes} bytes")
    for name in c_names:
        user = users.get(name)
        if user is None:
            problems.append(f"{name}: user missing")
            continue
        if user.email != demo_email(name) or user.account_type != "customer":
            problems.append(f"{name}: wrong email or account_type")
        profile = _related(user, "customer_profile")
        if profile is None or getattr(profile, "is_deleted", False):
            problems.append(f"{name}: CustomerProfile missing")
        elif not profile.display_name or not profile.city:
            problems.append(f"{name}: incomplete CustomerProfile")
        elif normalize_iso2(profile.country) != profile.country:
            problems.append(f"{name}: invalid country {profile.country!r}")
    dupes = (
        User.objects.filter(email__iendswith="@" + EMAIL_DOMAIN)
        .annotate(lowered=Lower("email"))
        .values("lowered")
        .annotate(n=Count("pk"))
        .filter(n__gt=1)
    )
    problems.extend(f"duplicate demo email {d['lowered']}" for d in dupes)
    problems.extend(verify_follow_graph(traders, customers))
    return problems


def seed_follows(traders, customers):
    """
    Create every missing follow of the demo graph through the real service
    (social.services.follow_business). Returns (created, already_present).

    Graph: each of the first `customers` demo customers and each of the
    first `traders` demo traders follows every one of those traders, except
    a trader never follows itself. Existing rows are skipped (no duplicate,
    no counter change, no notification). No bulk_create, no direct counter
    updates. Demo users beyond the requested counts are never touched.
    """
    t_names = [demo_username("t", i) for i in range(1, traders + 1)]
    c_names = [demo_username("c", i) for i in range(1, customers + 1)]
    users = {
        u.username: u for u in User.objects.filter(username__in=t_names + c_names)
    }
    profiles = {
        p.user_id: p
        for p in BusinessProfile.objects.filter(user__username__in=t_names)
    }
    targets = [
        (users[n], profiles[users[n].pk])
        for n in t_names
        if n in users and users[n].pk in profiles
    ]
    followers = [users[n] for n in c_names + t_names if n in users]
    existing = set(
        Follow.objects.filter(
            follower_id__in=[u.pk for u in followers],
            business_id__in=[p.pk for _owner, p in targets],
        ).values_list("follower_id", "business_id")
    )
    created = present = 0
    for follower in followers:
        for owner, profile in targets:
            if owner.pk == follower.pk:
                continue
            if (follower.pk, profile.pk) in existing:
                present += 1
            elif follow_business(follower, profile):
                created += 1
            else:
                present += 1
    return created, present


def follower_counts(traders):
    """[(username, actual Follow rows pointing at that trader)] in order."""
    names = [demo_username("t", i) for i in range(1, traders + 1)]
    rows = (
        Follow.objects.filter(business__user__username__in=names)
        .order_by()
        .values_list("business__user__username")
        .annotate(n=Count("pk"))
    )
    counts = dict(rows)
    return [(name, counts.get(name, 0)) for name in names]


def verify_follow_graph(traders, customers):
    """
    Follow-graph problems (empty list = fine). Checks that every customer
    and trader follows every demo trader, that no trader follows itself,
    and that BusinessProfile.follower_count / User.following_count equal
    the real Follow rows. Users or profiles that are missing are skipped
    here (the account checks in verify_demo already report them).
    """
    problems = []
    t_names = [demo_username("t", i) for i in range(1, traders + 1)]
    c_names = [demo_username("c", i) for i in range(1, customers + 1)]
    users = {
        u.username: u for u in User.objects.filter(username__in=t_names + c_names)
    }
    profiles = {
        p.user_id: p
        for p in BusinessProfile.objects.filter(user__username__in=t_names)
    }
    targets = [
        (n, users[n], profiles[users[n].pk])
        for n in t_names
        if n in users and users[n].pk in profiles
    ]
    followers = [(n, users[n]) for n in c_names + t_names if n in users]
    profile_ids = [p.pk for _n, _u, p in targets]
    follower_ids = [u.pk for _n, u in followers]
    pairs = set(
        Follow.objects.filter(
            follower_id__in=follower_ids, business_id__in=profile_ids
        ).values_list("follower_id", "business_id")
    )
    for fname, fuser in followers:
        for tname, tuser, profile in targets:
            has_row = (fuser.pk, profile.pk) in pairs
            if fuser.pk == tuser.pk:
                if has_row:
                    problems.append(f"{fname}: follows itself")
            elif not has_row:
                problems.append(f"{fname}: not following {tname}")
    incoming = dict(
        Follow.objects.filter(business_id__in=profile_ids)
        .order_by()
        .values_list("business_id")
        .annotate(n=Count("pk"))
    )
    for tname, _tuser, profile in targets:
        actual = incoming.get(profile.pk, 0)
        if profile.follower_count != actual:
            problems.append(
                f"{tname}: follower_count {profile.follower_count} != {actual} Follow rows"
            )
    outgoing = dict(
        Follow.objects.filter(follower_id__in=follower_ids)
        .order_by()
        .values_list("follower_id")
        .annotate(n=Count("pk"))
    )
    for fname, fuser in followers:
        actual = outgoing.get(fuser.pk, 0)
        if fuser.following_count != actual:
            problems.append(
                f"{fname}: following_count {fuser.following_count} != {actual} Follow rows"
            )
    return problems


class Command(BaseCommand):
    help = (
        "Create deterministic demo traders, customers, content, engagement, "
        "chats and orders (dev/test only)."
    )

    def add_arguments(self, parser):
        parser.add_argument("--reset", action="store_true", help="Delete demo rows first.")
        parser.add_argument("--traders", type=int, default=100)
        parser.add_argument("--customers", type=int, default=100)
        parser.add_argument("--verify", action="store_true", help="Verify after seeding.")
        parser.add_argument(
            "--media", action="store_true", help="Also seed trader media and content."
        )
        parser.add_argument(
            "--engagement",
            action="store_true",
            help="Also seed likes, comments, saves, shares and views (needs --media).",
        )
        parser.add_argument(
            "--commerce",
            action="store_true",
            help="Also seed chats and orders between traders and customers (needs --media).",
        )
        parser.add_argument(
            "--all",
            action="store_true",
            help=(
                "Run the full demo seed: --media --engagement --commerce --verify, "
                "then verify_demo_feed and verify_demo_analytics."
            ),
        )
        parser.add_argument(
            "--password-file",
            default="",
            help=f"Where the demo password is saved (default <BASE_DIR>/{DEFAULT_PASSWORD_FILE}).",
        )

    def handle(self, *args, **options):
        if is_prod_settings():
            raise CommandError(
                f"seed_demo refuses to run on {settings.SETTINGS_MODULE}."
            )
        from django.utils import timezone as django_timezone

        from accounts import demo_commerce

        if options["all"]:
            for flag in ("media", "engagement", "commerce", "verify"):
                options[flag] = True
        traders, customers = options["traders"], options["customers"]
        if options["engagement"] and not options["media"]:
            raise CommandError("--engagement requires --media.")
        if options["commerce"] and not options["media"]:
            raise CommandError("--commerce requires --media.")
        if options["media"] and traders > 0:
            demo_media.preflight()
        if traders < 0 or customers < 0:
            raise CommandError("--traders and --customers must be >= 0.")
        if traders and not Plan.objects.filter(code="free").exists():
            raise CommandError("No Plan with code='free'. Seed the plans first.")
        categories = []
        if traders:
            categories = list(
                Category.objects.filter(is_active=True, parent__isnull=False).order_by("slug")
            ) or list(Category.objects.filter(is_active=True).order_by("slug"))
            if not categories:
                raise CommandError("No active categories. Seed the categories first.")

        pw_path = Path(options["password_file"] or Path(getattr(settings, "BASE_DIR", ".")) / DEFAULT_PASSWORD_FILE)
        password, is_new = self._resolve_password(pw_path)
        hashed = make_password(password)

        seeded_at = django_timezone.now()
        with transaction.atomic():
            if options["reset"]:
                # Orders PROTECT demo customers/products/messages: delete first.
                demo_commerce.reset_commerce()
                # View events PROTECT demo businesses/products: delete first.
                demo_engagement.reset_engagement()
                self.stdout.write(f"Reset: removed {reset_demo()} demo users.")
            for i in range(1, traders + 1):
                self._seed_trader(i, hashed, is_new, categories)
            for i in range(1, customers + 1):
                self._seed_customer(i, hashed, is_new)
        self.stdout.write(f"Seeded {traders} traders and {customers} customers.")

        if is_new and (traders or customers):
            pw_path.write_text(
                f"# Cavallo demo seed password (gitignored, never commit)\n{password}\n",
                encoding="utf-8",
            )
            try:
                os.chmod(pw_path, 0o600)
            except OSError:
                pass
            self.stdout.write(f"Demo password (shown once): {password}")
            self.stdout.write(f"Saved to {pw_path}")

        trader_names = [demo_username("t", i) for i in range(1, traders + 1)]
        if options["media"]:
            for username in trader_names:
                used, quota = demo_media.seed_trader_media(username)
                self.stdout.write(f"{username}: storage used {used} bytes of {quota}")

        if traders:
            created, existing = seed_follows(traders, customers)
            self.stdout.write(f"Follows: created {created}, already present {existing}.")
            for name, count in follower_counts(traders):
                self.stdout.write(f"{name}: {count} followers")

        if options["engagement"]:
            results = demo_engagement.seed_engagement(traders, customers)
            for action, (created, existing) in results.items():
                self.stdout.write(
                    f"Engagement {action}: created {created}, already present {existing}."
                )

        if options["commerce"]:
            commerce_results = demo_commerce.seed_commerce(traders, customers)
            for name, (created, existing) in commerce_results.items():
                self.stdout.write(
                    f"Commerce {name}: created {created}, already present {existing}."
                )

        if options["verify"]:
            problems = verify_demo(traders, customers)
            if options["media"]:
                problems += demo_media.verify_media(trader_names)
            if options["engagement"]:
                problems += demo_engagement.verify_engagement(traders, customers)
            if options["commerce"]:
                problems += demo_commerce.verify_commerce(traders, customers)
            if problems:
                shown = "\n".join(problems[:20])
                raise CommandError(f"Verification failed ({len(problems)} problems):\n{shown}")
            self.stdout.write("Verification OK.")

        if options["all"]:
            self._run_verifiers(traders, customers, seeded_at)

    def _run_verifiers(self, traders, customers, seeded_at):
        if traders < 1 or customers < 1:
            self.stdout.write("Verifiers skipped: need at least 1 trader and 1 customer.")
            return
        self.stdout.write(f"Seeded at {seeded_at.isoformat()}")
        size = ("--traders", str(traders), "--customers", str(customers))
        checks = (
            ("feed", "verify_demo_feed", size),
            (
                "analytics",
                "verify_demo_analytics",
                ("--rollup", *size, "--seeded-at", seeded_at.isoformat()),
            ),
        )
        totals = []
        for label, name, args in checks:
            buf = StringIO()
            run_verifier(name, buf, *args)
            output = buf.getvalue()
            self.stdout.write(output)
            summary = parse_summary(output)
            if summary is None:
                raise CommandError(f"{name} printed no SUMMARY line; FAIL count unknown.")
            passed, failed, skipped = summary
            if failed > 0:
                raise CommandError(f"{name} reported {failed} FAIL (see its table above).")
            totals.append(f"{label} {passed} PASS/{failed} FAIL/{skipped} SKIP")
        self.stdout.write(f"Demo verification: {', '.join(totals)}")
        self.stdout.write("Demo seed complete and verified.")

    def _resolve_password(self, path):
        if path.is_file():
            lines = [
                ln.strip()
                for ln in path.read_text(encoding="utf-8").splitlines()
                if ln.strip() and not ln.startswith("#")
            ]
            if lines:
                return lines[-1], False
        parent = path.resolve().parent
        if not parent.is_dir() or not os.access(parent, os.W_OK):
            raise CommandError(f"Cannot write the password file in {parent}.")
        return secrets.token_urlsafe(12), True

    def _upsert_user(self, username, account_type, display_name, hashed, reset_password):
        email = demo_email(username)
        user = User.objects.filter(username=username).first()
        if user is None:
            if User.objects.filter(email__iexact=email).exists():
                raise CommandError(f"Email {email} belongs to another user.")
            return User.objects.create(
                username=username, email=email, account_type=account_type,
                display_name=display_name, password=hashed, is_active=True,
            )
        if user.email.lower() != email:
            raise CommandError(f"{username} exists but is not a demo user; refusing to touch it.")
        wanted = {"account_type": account_type, "display_name": display_name, "is_active": True}
        if reset_password:
            wanted["password"] = hashed
        changed = [k for k, v in wanted.items() if getattr(user, k) != v]
        for key in changed:
            setattr(user, key, wanted[key])
        if changed:
            user.save()
        return user

    def _seed_trader(self, i, hashed, reset_password, categories):
        rng = random.Random(f"seed_demo:t:{i}")
        username = demo_username("t", i)
        iso2 = SEED_ISO[(i - 1) % len(SEED_ISO)]
        fields = {
            "business_name": f"Demo {'Factory' if i % 5 == 0 else 'Trader'} {i:03d}",
            "business_type": (
                BusinessProfile.BUSINESS_TYPE_FACTORY if i % 5 == 0
                else BusinessProfile.BUSINESS_TYPE_TRADER
            ),
            "country": iso2,
            "city": rng.choice(SEED_COUNTRIES[iso2][2]),
            "category": rng.choice(categories),
            "phone_number": make_phone(iso2, rng),
            "description": f"Demo account {username}.",
        }
        user = self._upsert_user(
            username, User.ACCOUNT_TYPE_BUSINESS, fields["business_name"], hashed, reset_password
        )
        profile = BusinessProfile._base_manager.filter(user=user).first()
        if profile is None:
            # post_save signal (monetization/signals.py) creates the Free plan.
            profile = BusinessProfile.objects.create(user=user, **fields)
        else:
            if getattr(profile, "is_deleted", False):
                raise CommandError(f"{username} has a soft-deleted profile; run --reset.")
            changed = [k for k, v in fields.items() if getattr(profile, k) != v]
            for key in changed:
                setattr(profile, key, fields[key])
            if changed:
                profile.save()
        # Idempotent service: returns the signal-created row, never a second one.
        create_free_subscription(profile)

    def _seed_customer(self, i, hashed, reset_password):
        rng = random.Random(f"seed_demo:c:{i}")
        username = demo_username("c", i)
        iso2 = SEED_ISO[(i + 2) % len(SEED_ISO)]
        fields = {
            "display_name": f"Demo Customer {i:03d}",
            "country": iso2,
            "city": rng.choice(SEED_COUNTRIES[iso2][2]),
        }
        user = self._upsert_user(
            username, User.ACCOUNT_TYPE_CUSTOMER, fields["display_name"], hashed, reset_password
        )
        profile = CustomerProfile._base_manager.filter(user=user).first()
        if profile is None:
            CustomerProfile.objects.create(user=user, **fields)
            return
        if getattr(profile, "is_deleted", False):
            raise CommandError(f"{username} has a soft-deleted profile; run --reset.")
        changed = [k for k, v in fields.items() if getattr(profile, k) != v]
        for key in changed:
            setattr(profile, key, fields[key])
        if changed:
            profile.save()
