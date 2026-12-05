"""
python manage.py verify_demo_analytics [--rollup]

SD6 - compares the numbers implied by the demo seed formulas
(accounts/demo_engagement.py, accounts/demo_commerce.py) with what
analytics/metrics.py returns, for sampled demo traders.

Read-only, except with --rollup, which (re)computes the daily stats of the
seeded period first. Mismatches are findings (exit code 0), not errors.

The seed stamps rows relative to the time it ran. Pass --seeded-at when
verifying later than that; the default is "now".
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from accounts import demo_commerce as commerce
from accounts import demo_engagement as engagement
from accounts.management.commands.seed_demo import demo_username
from analytics import constants as C
from analytics import metrics
from analytics.rollups import run_bi_rollups
from analytics.tasks import compute_daily_stats
from analytics.utils import ratio
from businesses.models import BusinessProfile
from orders.services import compute_total
from products.models import Product

SEED_SPAN_DAYS = 30
MIN_SAMPLE = 5
# Fallback only. The seed gives every trader its own product currency, so
# the expected sales strings come from trader_currency(), not this constant.
CURRENCY = "EGP"

OVERVIEW = "build_overview"
FUNNEL = "build_funnel"
PRODUCTS = "build_product_rows"
CONTENT = "build_content_rows"
ORDERS = "build_orders_summary"


@dataclass(frozen=True)
class Skip:
    reason: str
    view_derived: bool = False


@dataclass(frozen=True)
class Result:
    metric: str
    function: str
    expected: object
    actual: object
    result: str  # PASS / FAIL / SKIP
    reason: str = ""


def _money(value):
    return format(Decimal(str(value)).quantize(Decimal("0.01")), "f")


def _sales_text(per_currency):
    """{currency: (value, sold_orders, units)} -> canonical text."""
    return (
        "; ".join(
            f"{cur} {_money(v)} ({n} orders, {u} units)"
            for cur, (v, n, u) in sorted(per_currency.items())
        )
        or "none"
    )


def _values_text(per_currency):
    return (
        "; ".join(f"{c} {_money(v)}" for c, v in sorted(per_currency.items()))
        or "none"
    )


def _in_window(stamp, date_from, date_to):
    return date_from <= stamp.astimezone(dt_timezone.utc).date() <= date_to


def trader_currency(business):
    """The currency this trader's demo products, and so its orders, carry.

    demo_media._seed_product sets Product.currency from the trader's country
    (EG/SA/AE/JO), orders copy the product currency, and analytics.metrics
    groups sales by the order currency. Read it back from the seeded product
    instead of assuming one market's currency.
    """
    currency = (
        Product.objects.filter(business=business)
        .order_by("pk")
        .values_list("currency", flat=True)
        .first()
    )
    return currency or CURRENCY


def engagement_in_window(j, traders, customers, date_from, date_to, now):
    """{(kind, action): n} for trader j, by seed timestamp."""
    counts = {
        (kind, action): 0
        for kind in engagement.TARGET_KINDS
        for action in engagement.ACTIONS
    }
    for action, kind, _actor, a, target in engagement.planned_actions(
        traders, customers
    ):
        if target != j:
            continue
        stamp = engagement.engagement_timestamp(action, a, j, now)
        if _in_window(stamp, date_from, date_to):
            counts[(kind, action)] += 1
    return counts


def orders_in_window(j, traders, customers, date_from, date_to, now):
    """[(customer_index, quantity, total, status)] for trader j."""
    found = []
    for kind, a, target in commerce.planned_actions(traders, customers):
        if kind != "customer_chat" or target != j:
            continue
        plan = commerce.order_plan(a, j)
        if plan is None:
            continue
        created = commerce.commerce_base(a, j, now) + timedelta(
            minutes=commerce.MIN_ORDER
        )
        if _in_window(created, date_from, date_to):
            quantity, price, status = plan
            found.append((a, quantity, compute_total(quantity, price), status))
    return found


def interests_in_window(j, traders, customers, date_from, date_to, now):
    """Number of ConversationProductInterest rows of trader j, by seed time.

    Only customer chats create interest rows: one row per chat (one demo
    product per trader), stamped first_opened_at = commerce_base(i, j, now).
    """
    return sum(
        1
        for kind, a, target in commerce.planned_actions(traders, customers)
        if kind == "customer_chat"
        and target == j
        and _in_window(commerce.commerce_base(a, j, now), date_from, date_to)
    )


def expected_for_trader(
    j,
    traders,
    customers,
    date_from,
    date_to,
    now,
    views_complete=True,
    currency=CURRENCY,
):
    """{(metric, function): expected value or Skip}."""
    eng = engagement_in_window(j, traders, customers, date_from, date_to, now)
    orders = orders_in_window(j, traders, customers, date_from, date_to, now)
    interests = interests_in_window(j, traders, customers, date_from, date_to, now)

    def total(action, kinds):
        return sum(eng[(kind, action)] for kind in kinds)

    content = C.CONTENT_KINDS
    product = (C.TARGET_PRODUCT,)
    sold = [o for o in orders if o[3] in C.SALES_STATUSES]
    done = [o for o in orders if o[3] == C.STATUS_COMPLETED]
    stages = {
        "orders": len(orders),
        "pending": sum(o[3] == C.STATUS_PENDING for o in orders),
        "confirmed": len(sold),
        "completed": len(done),
        "cancelled": sum(o[3] == C.STATUS_CANCELLED for o in orders),
    }
    units = sum(o[1] for o in sold)
    value = sum((o[2] for o in sold), Decimal("0"))
    sales = {currency: (value, len(sold), units)} if sold else {}

    # One view event per viewer per item, so unique views equal views.
    views = {
        "views": total("view", content),
        "content_unique_views": total("view", content),
        "likes": total("like", content),
        "comments": total("comment", content),
        "saves": total("save", content),
        "shares": total("share", content),
    }
    product_views = total("view", product)

    exp = {}
    for name, number in views.items():
        exp[(name, OVERVIEW)] = number
        exp[(name, CONTENT)] = number
    for fn in (OVERVIEW, PRODUCTS):
        exp[("product_views", fn)] = product_views
        exp[("product_unique_views", fn)] = product_views
    exp[("product_saves", PRODUCTS)] = total("save", product)

    for name, number in stages.items():
        exp[(name, OVERVIEW)] = number
    exp[("units", OVERVIEW)] = units
    exp[("sales", OVERVIEW)] = _sales_text(sales)

    exp[("orders", PRODUCTS)] = len(orders)
    exp[("sold_orders", PRODUCTS)] = len(sold)
    exp[("units", PRODUCTS)] = units
    exp[("sales", PRODUCTS)] = _values_text({currency: value} if sold else {})

    exp[("orders", ORDERS)] = len(orders)
    for status in C.ALL_ORDER_STATUSES:
        exp[(f"status.{status}", ORDERS)] = sum(o[3] == status for o in orders)
    exp[("units", ORDERS)] = units
    exp[("sales", ORDERS)] = _sales_text(sales)

    ordering = len({o[0] for o in orders})
    confirmed = len({o[0] for o in sold})
    completed = len({o[0] for o in done})
    exp[("funnel.views", FUNNEL)] = product_views
    exp[("funnel.orders", FUNNEL)] = ordering
    exp[("funnel.confirmed", FUNNEL)] = confirmed
    exp[("funnel.completed", FUNNEL)] = completed
    exp[("funnel.rate.orders->confirmed", FUNNEL)] = ratio(confirmed, ordering)
    exp[("funnel.rate.confirmed->completed", FUNNEL)] = ratio(completed, confirmed)
    exp[("funnel.overall_rate", FUNNEL)] = (
        ratio(completed, product_views) if views_complete else None
    )

    # One interest row per customer chat and one chat per (customer, trader),
    # so rows and distinct customers are the same number. The views->interests
    # rate is None without full view coverage (like overall_rate);
    # skip_missing_rollups then turns it into SKIP.
    exp[("interests", OVERVIEW)] = interests
    exp[("interested_customers", OVERVIEW)] = interests
    exp[("interests", PRODUCTS)] = interests
    exp[("funnel.interests", FUNNEL)] = interests
    exp[("funnel.rate.views->interests", FUNNEL)] = (
        ratio(interests, product_views) if views_complete else None
    )
    exp[("funnel.rate.interests->orders", FUNNEL)] = ratio(ordering, interests)
    return exp


def is_view_derived(metric, function):
    if function == CONTENT:
        return True
    if metric in (
        "funnel.views",
        "funnel.overall_rate",
        "funnel.rate.views->interests",
    ):
        return True
    if function == OVERVIEW:
        return metric in (
            "views",
            "content_unique_views",
            "product_views",
            "product_unique_views",
            "likes",
            "comments",
            "saves",
            "shares",
        )
    return function == PRODUCTS and metric in (
        "product_views",
        "product_unique_views",
        "product_saves",
    )


def skip_missing_rollups(expected, coverage):
    """Turn view-derived expectations into SKIP when days are not rolled up."""
    if coverage["views_complete"]:
        return expected
    reason = (
        f"rollups missing ({coverage['rollup_days']}/"
        f"{coverage['days_in_range']} days; use --rollup)"
    )
    return {
        key: Skip(reason, True) if is_view_derived(*key) else value
        for key, value in expected.items()
    }


def _sum(rows, key):
    values = [row[key] for row in rows]
    return None if any(v is None for v in values) else sum(values)


def _actual_sales(items):
    return _sales_text(
        {
            s["currency"]: (s["sales_value"], s["sold_orders"], s["units"])
            for s in items
        }
    )


def actual_for_trader(business, date_from, date_to):
    """{(metric, function): value returned by analytics.metrics}."""
    cov = metrics.rollup_coverage(business, date_from, date_to)
    data = metrics.build_overview(business, date_from, date_to)
    overview, funnel = data["overview"], data["funnel"]
    products = metrics.build_product_rows(business, date_from, date_to, cov)
    content = metrics.build_content_rows(
        business, C.CONTENT_KINDS, date_from, date_to, cov
    )
    summary = metrics.build_orders_summary(business, date_from, date_to, 5)

    act = {}
    for name, key in (
        ("views", "content_views"),
        ("content_unique_views", "content_unique_views"),
        ("likes", "likes"),
        ("comments", "comments"),
        ("saves", "saves"),
        ("shares", "in_app_shares"),
        ("product_views", "product_views"),
        ("product_unique_views", "product_unique_views"),
        ("interests", "interests"),
        ("interested_customers", "interested_customers"),
        ("orders", "orders"),
        ("pending", "pending_orders"),
        ("confirmed", "confirmed_orders"),
        ("completed", "completed_orders"),
        ("cancelled", "cancelled_orders"),
        ("units", "units"),
    ):
        act[(name, OVERVIEW)] = overview[key]
    act[("sales", OVERVIEW)] = _actual_sales(overview["sales"])

    for name, key in (
        ("views", "views"),
        ("content_unique_views", "unique_views"),
        ("likes", "likes"),
        ("comments", "comments"),
        ("saves", "saves"),
        ("shares", "in_app_shares"),
    ):
        act[(name, CONTENT)] = _sum(content, key)

    for name, key in (
        ("product_views", "views"),
        ("product_unique_views", "unique_views"),
        ("product_saves", "saves"),
        ("interests", "interests"),
        ("orders", "orders"),
        ("sold_orders", "sold_orders"),
        ("units", "units"),
    ):
        act[(name, PRODUCTS)] = _sum(products, key)
    values = {}
    for row in products:
        for s in row["sales"]:
            values[s["currency"]] = values.get(s["currency"], Decimal("0")) + Decimal(
                str(s["sales_value"])
            )
    act[("sales", PRODUCTS)] = _values_text(values)

    act[("orders", ORDERS)] = summary["orders"]
    for row in summary["by_status"]:
        act[(f"status.{row['status']}", ORDERS)] = row["orders"]
    act[("units", ORDERS)] = summary["units"]
    act[("sales", ORDERS)] = _actual_sales(summary["sales"])

    for stage in funnel["stages"]:
        act[(f"funnel.{stage['key']}", FUNNEL)] = stage["count"]
    for conv in funnel["conversions"]:
        act[(f"funnel.rate.{conv['from']}->{conv['to']}", FUNNEL)] = conv["rate"]
    act[("funnel.overall_rate", FUNNEL)] = funnel["overall_rate"]
    return act


def compare(expected, actual):
    """Return a Result for every expected (metric, function) key."""
    results = []
    for (metric, function), want in expected.items():
        got = actual.get((metric, function), "(missing)")
        if isinstance(want, Skip):
            results.append(
                Result(metric, function, "-", got, "SKIP", want.reason)
            )
        else:
            verdict = "PASS" if got == want else "FAIL"
            results.append(Result(metric, function, want, got, verdict))
    return results


def format_row(trader, r):
    line = (
        f"{trader} | {r.metric} | {r.expected} | {r.actual} | "
        f"{r.function} | {r.result}"
    )
    return f"{line} ({r.reason})" if r.reason else line


def format_failure(trader, r):
    return (
        f"FAIL {trader} {r.metric}: seed={r.expected} "
        f"metrics={r.actual} function={r.function}"
    )


def check_seed_size(traders, customers):
    User = get_user_model()
    if not BusinessProfile.objects.filter(
        user__username=demo_username("t", 1)
    ).exists():
        raise CommandError("No demo traders found. Run seed_demo first.")
    for kind, count, label in (("t", traders, "traders"), ("c", customers, "customers")):
        names = [demo_username(kind, i) for i in range(1, count + 1)]
        if kind == "t":
            found = BusinessProfile.objects.filter(user__username__in=names).count()
        else:
            found = User.objects.filter(username__in=names).count()
        extra = User.objects.filter(username=demo_username(kind, count + 1)).exists()
        if found != count or extra:
            raise CommandError(
                f"Seed size mismatch for {label}: expected exactly {count} "
                f"(found {found}{', and more exist' if extra else ''})."
            )


class Command(BaseCommand):
    help = "Verify analytics metrics against the demo seed formulas."

    def add_arguments(self, parser):
        parser.add_argument("--traders", type=int, default=6)
        parser.add_argument("--customers", type=int, default=24)
        parser.add_argument("--sample", type=int, default=MIN_SAMPLE)
        parser.add_argument("--days", type=int, default=SEED_SPAN_DAYS)
        parser.add_argument("--rollup", action="store_true")
        parser.add_argument("--seeded-at", help="ISO datetime of the seed run (UTC).")

    def handle(self, *args, **options):
        traders, customers = options["traders"], options["customers"]
        days = options["days"]
        if traders < 1 or customers < 1:
            raise CommandError("--traders and --customers must be at least 1.")
        if not 1 <= days <= C.MAX_RANGE_DAYS:
            raise CommandError(f"--days must be between 1 and {C.MAX_RANGE_DAYS}.")
        now = timezone.now()
        if options["seeded_at"]:
            try:
                now = datetime.fromisoformat(options["seeded_at"])
            except ValueError:
                raise CommandError("--seeded-at is not an ISO datetime.") from None
            if now.tzinfo is None:
                now = now.replace(tzinfo=dt_timezone.utc)
        check_seed_size(traders, customers)
        out = self.stdout.write

        if options["rollup"]:
            day = now.astimezone(dt_timezone.utc).date() - timedelta(
                days=max(SEED_SPAN_DAYS, days)
            )
            last = timezone.localdate()
            count = 0
            while day <= last:
                # compute_daily_stats creates the BusinessDailyStats rows that
                # run_bi_rollups only marks.
                compute_daily_stats(day.isoformat())
                run_bi_rollups(day)
                day += timedelta(days=1)
                count += 1
            out(f"Rolled up {count} days.")

        sample = min(max(options["sample"], MIN_SAMPLE), traders)
        if traders < MIN_SAMPLE:
            out(f"Only {traders} demo traders exist: checking all of them.")
        seeded_actions = engagement.expected_counts(traders, customers)["targets"]
        seeded_orders = commerce.expected_trader_totals(traders, customers)

        tally = {"PASS": 0, "FAIL": 0, "SKIP": 0}
        failures, notes = [], []
        out("trader | metric | seed | metrics | function | result")
        for j in range(1, sample + 1):
            name = demo_username("t", j)
            business = BusinessProfile.objects.get(user__username=name)
            date_to = metrics.default_date_to(business)
            date_from = date_to - timedelta(days=days - 1)
            cov = metrics.rollup_coverage(business, date_from, date_to)
            expected = expected_for_trader(
                j,
                traders,
                customers,
                date_from,
                date_to,
                now,
                cov["views_complete"],
                currency=trader_currency(business),
            )
            expected = skip_missing_rollups(expected, cov)
            for r in compare(expected, actual_for_trader(business, date_from, date_to)):
                tally[r.result] += 1
                out(format_row(name, r))
                if r.result == "FAIL":
                    failures.append(format_failure(name, r))

            all_actions = sum(
                sum(seeded_actions[(kind, j)].values())
                for kind in engagement.TARGET_KINDS
            )
            inside_actions = sum(
                engagement_in_window(
                    j, traders, customers, date_from, date_to, now
                ).values()
            )
            inside_orders = len(
                orders_in_window(j, traders, customers, date_from, date_to, now)
            )
            notes.append(
                f"{name}: period {date_from}..{date_to}, rollup days "
                f"{cov['rollup_days']}/{cov['days_in_range']}, seeded outside "
                f"period: {all_actions - inside_actions} actions, "
                f"{seeded_orders[j]['orders'] - inside_orders} orders"
            )

        for line in notes + failures:
            out(line)
        out(
            f"SUMMARY: {tally['PASS']} PASS, {tally['FAIL']} FAIL, "
            f"{tally['SKIP']} SKIP"
        )
