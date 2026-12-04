"""
SD7 - verify_demo_feed: checks the demo feeds and sets up featured traders.

READ-ONLY except --mark-featured F, which activates a Featured subscription
through monetization.services.activate_subscription (the real path) for demo
traders t001..tF. Findings (FAIL) never change the exit code (0); only setup
problems raise CommandError.
"""

from dataclasses import dataclass

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from accounts.management.commands.seed_demo import demo_username
from businesses.models import BusinessProfile
from feed.cursor import TIER_ORDER
from feed.services import DISCOVER_TIER_ORDER, get_discover_feed, get_home_feed
from monetization.featured import (
    FEATURED_PLAN_CODES,
    featured_effective_ids,
    plan_grants_featured,
)
from monetization.models import FeaturedSubscription, Plan
from monetization.services import activate_subscription
from search.services import SearchFilters, get_search_results

PASS, FAIL, SKIP = "PASS", "FAIL", "SKIP"
PAGE = 20
MAX_PAGES = 40
SHOW = 10
HEAD = ("USER", "CHECK", "EXPECTED", "ACTUAL", "RESULT")


@dataclass(frozen=True)
class Row:
    user: str
    check: str
    expected: str
    actual: str
    result: str


# ---- pure functions (importable, plain data) -------------------------

def _runs(seq):
    out = []
    for x in seq:
        if not out or out[-1] != x:
            out.append(x)
    return ">".join(out)


def check_tier_order(tiers, order=TIER_ORDER):
    """(result, actual): tiers must never go back in `order`."""
    tiers = list(tiers)
    if not tiers:
        return SKIP, "no items"
    unknown = sorted({t for t in tiers if t not in order})
    if unknown:
        return SKIP, "unknown tier " + ",".join(unknown)
    ranks = [order.index(t) for t in tiers]
    return (PASS if ranks == sorted(ranks) else FAIL), _runs(tiers)


def check_featured_first(flags):
    """(result, actual): no non-featured item may come before a featured one."""
    flags = [bool(f) for f in flags]
    if not flags:
        return SKIP, "no items"
    actual = "".join("F" if f else "." for f in flags)
    if not any(flags):
        return SKIP, "no featured item in the result: " + actual
    plain_seen = False
    for f in flags:
        if not f:
            plain_seen = True
        elif plain_seen:
            return FAIL, actual
    return PASS, actual


def _cell(value, width=52):
    s = str(value).replace("\n", " ")
    return s if len(s) <= width else s[: width - 3] + "..."


def format_table(rows):
    data = [HEAD] + [
        tuple(_cell(c) for c in (r.user, r.check, r.expected, r.actual, r.result))
        for r in rows
    ]
    widths = [max(len(r[i]) for r in data) for i in range(5)]
    lines = []
    for n, r in enumerate(data):
        lines.append(" | ".join(c.ljust(widths[i]) for i, c in enumerate(r)).rstrip())
        if n == 0:
            lines.append("-+-".join("-" * w for w in widths))
    return "\n".join(lines)


def summarize(rows):
    return tuple(sum(1 for r in rows if r.result == k) for k in (PASS, FAIL, SKIP))


def sample_indices(n, k):
    """k indices spread over 1..n."""
    if n <= 0 or k <= 0:
        return []
    if k >= n:
        return list(range(1, n + 1))
    if k == 1:
        return [1]
    return sorted({1 + round(i * (n - 1) / (k - 1)) for i in range(k)})


# ---- helpers on the real services ------------------------------------

def _biz_name(business):
    for attr in ("name", "business_name", "display_name"):
        value = getattr(business, attr, None)
        if value:
            return str(value)
    return str(business)


def _bid(item):
    if item.content_type == "business":
        return item.obj.pk
    return getattr(item.obj, "business_id", None)


def find_featured_plan():
    plans = Plan.objects.filter(
        code__in=sorted(FEATURED_PLAN_CODES), is_active=True
    ).order_by("sort_order", "pk")
    for plan in plans:
        if plan_grants_featured(plan):
            return plan
    return None


def scan(page_fn, max_pages=MAX_PAGES):
    """Walk a cursor feed until it ends or stops giving new items.
    Returns (items, complete)."""
    items, seen, cursor = [], set(), None
    for _ in range(max_pages):
        page = page_fn(cursor)
        new = [i for i in page["items"] if (i.content_type, i.id) not in seen]
        seen.update((i.content_type, i.id) for i in new)
        items.extend(new)
        cursor = page["next_cursor"]
        if cursor is None or not new:
            return items, True
    return items, False


class Command(BaseCommand):
    help = "Verify the demo feeds (tiers, featured first, visibility); optional featured setup."

    def add_arguments(self, parser):
        parser.add_argument("--traders", type=int, default=6)
        parser.add_argument("--customers", type=int, default=24)
        parser.add_argument("--sample", type=int, default=5)
        parser.add_argument("--mark-featured", type=int, default=0, dest="mark_featured")

    # ---- setup -------------------------------------------------------
    def _load(self, n_t, n_c):
        User = get_user_model()
        t_names = [demo_username("t", i) for i in range(1, n_t + 1)]
        c_names = [demo_username("c", i) for i in range(1, n_c + 1)]
        users = {
            u.username: u
            for u in User.objects.filter(username__in=t_names + c_names)
        }
        if not users:
            raise CommandError("No demo users found. Run seed_demo first.")
        extra = [demo_username("t", n_t + 1), demo_username("c", n_c + 1)]
        if len(users) != n_t + n_c or User.objects.filter(username__in=extra).exists():
            raise CommandError(
                f"Seed size mismatch: expected {n_t} traders and {n_c} customers, "
                f"found {len(users)} matching users (or more demo users beyond that). "
                "Pass --traders/--customers equal to the seed."
            )
        biz = {}
        for name in t_names:
            b = BusinessProfile.objects.filter(user=users[name]).first()
            if b is None:
                raise CommandError(f"Demo trader {name} has no BusinessProfile.")
            biz[name] = b
        return users, t_names, c_names, biz

    def _mark(self, count, t_names, biz):
        plan = find_featured_plan()
        if plan is None:
            raise CommandError(
                "No active Plan grants Featured (codes %s). Not creating plans."
                % ", ".join(sorted(FEATURED_PLAN_CODES))
            )
        self.stdout.write(f"FEATURED SETUP (plan {plan.code})")
        for name in t_names[:count]:
            b = biz[name]
            already = FeaturedSubscription.objects.filter(
                business=b, is_active=True, expires_at__gt=timezone.now()
            ).exists()
            if already:
                self.stdout.write(f"  {name}: already featured, skipped")
            else:
                activate_subscription(b, plan)
                self.stdout.write(f"  {name}: featured via activate_subscription")

    # ---- main --------------------------------------------------------
    def handle(self, *args, **opts):
        n_t, n_c, k, f = opts["traders"], opts["customers"], opts["sample"], opts["mark_featured"]
        if n_t < 1 or n_c < 1 or k < 1 or f < 0:
            raise CommandError("--traders, --customers, --sample must be >= 1 and --mark-featured >= 0.")
        if f > n_t:
            raise CommandError("--mark-featured cannot exceed --traders.")
        users, t_names, c_names, biz = self._load(n_t, n_c)
        if f:
            self._mark(f, t_names, biz)

        bid_of = {name: b.pk for name, b in biz.items()}
        trader_ids = set(bid_of.values())
        featured = featured_effective_ids(trader_ids)
        feat_names = [n for n in t_names if bid_of[n] in featured]

        rows, listings = [], []
        sampled_c = [demo_username("c", i) for i in sample_indices(n_c, k)]
        sampled_t = [demo_username("t", i) for i in sample_indices(n_t, k)]

        search_items, search_done = scan(
            lambda cur: get_search_results(SearchFilters(), cursor=cur, page_size=PAGE)
        )
        product_bids = {_bid(i) for i in search_items if i.content_type == "product"}

        for name in sampled_c + sampled_t:
            user = users[name]
            home = get_home_feed(user, None, PAGE)["items"]
            disc = get_discover_feed(user, None, PAGE)["items"]
            listings += [(name, "home", home), (name, "discover", disc)]
            res, act = check_tier_order([e.tier for e in home])
            rows.append(Row(name, "home tier order", "f>i>s>c>b>r>o, never back", act, res))
            res, act = check_tier_order([e.tier for e in disc], DISCOVER_TIER_ORDER)
            rows.append(Row(name, "discover tier order", "i>s>c>b, never back", act, res))
            res, act = check_featured_first([e.is_featured for e in disc if e.tier == "b"])
            rows.append(Row(name, "discover featured first", "featured first inside tier b", act, res))

            if name in c_names:
                th = sum(1 for e in home if _bid(e) in trader_ids)
                td = sum(1 for e in disc if _bid(e) in trader_ids)
                ok = (th + td) > 0
                rows.append(Row(
                    name, "customer sees trader content", "trader items in home or discover",
                    f"home {th}/{len(home)}, discover {td}/{len(disc)}", PASS if ok else FAIL,
                ))
            else:
                h_all, h_done = scan(lambda cur, u=user: get_home_feed(u, cur, PAGE))
                d_all, d_done = scan(lambda cur, u=user: get_discover_feed(u, cur, PAGE))
                done = h_done and d_done
                others = {n: bid_of[n] for n in t_names if n != name}
                for kind in ("product", "post", "reel"):
                    if kind == "product":
                        have, kind_done = product_bids, search_done
                    else:
                        have = {_bid(e) for e in h_all + d_all if e.content_type == kind}
                        kind_done = done
                    missing = [n for n, b in others.items() if b not in have]
                    if not missing:
                        res, act = PASS, "all %d seen" % len(others)
                    elif not kind_done:
                        res, act = SKIP, "scan limit reached, missing " + ",".join(missing)
                    else:
                        res, act = FAIL, "missing " + ",".join(missing)
                    rows.append(Row(
                        name, f"trader sees others' {kind}s", f"{len(others)} other traders",
                        act, res,
                    ))

        # search (service takes no user: checked once)
        recency = get_search_results(SearchFilters(), page_size=PAGE)["items"]
        listings.append(("(search)", "search recency", recency))
        res, act = check_featured_first([i.is_featured for i in recency])
        rows.append(Row("(search)", "search featured first", "featured before others", act, res))
        if feat_names:
            q = _biz_name(biz[feat_names[0]])
            found = get_search_results(SearchFilters(), q=q, page_size=PAGE)["items"]
            listings.append(("(search)", f"search q={q}", found))
            res, act = check_featured_first([i.is_featured for i in found])
            rows.append(Row("(search)", f"search q featured first", "featured before others", act, res))
            hit = any(i.content_type == "business" and i.id == bid_of[feat_names[0]] for i in found)
            rows.append(Row("(search)", "search finds featured trader by name", q,
                            "found" if hit else "not in results", PASS if hit else FAIL))
        else:
            rows.append(Row("(search)", "search by featured trader name", "a featured trader",
                            "no featured demo trader (use --mark-featured 5)", SKIP))

        self.stdout.write("")
        self.stdout.write("CHECKS")
        self.stdout.write(format_table(rows))
        self._print_listings(listings, featured)
        self._print_manual(c_names, t_names, feat_names, biz)
        p, fl, s = summarize(rows)
        self.stdout.write(f"SUMMARY: {p} PASS, {fl} FAIL, {s} SKIP")

    def _print_listings(self, listings, featured):
        ids = {_bid(i) for _, _, items in listings for i in items[:SHOW]}
        ids.discard(None)
        names = {b.pk: _biz_name(b) for b in BusinessProfile.objects.filter(pk__in=ids)}
        feat = featured_effective_ids(ids)
        self.stdout.write("")
        self.stdout.write(f"FIRST {SHOW} ITEMS PER FEED")
        for user, feed, items in listings:
            self.stdout.write(f"-- {user} / {feed} ({len(items)} items)")
            for n, i in enumerate(items[:SHOW], 1):
                b = _bid(i)
                self.stdout.write(
                    "  %2d. %-8s id=%-6s %-30s featured=%-3s tier=%s"
                    % (n, i.content_type, i.id, _cell(names.get(b, "?"), 30),
                       "yes" if b in feat else "no", getattr(i, "tier", "") or "-")
                )

    def _print_manual(self, c_names, t_names, feat_names, biz):
        fn = _biz_name(biz[feat_names[0]]) if feat_names else "<a featured trader>"
        self.stdout.write("")
        self.stdout.write("MANUAL STEPS ON THE PHONE")
        steps = [
            f"Log in as {c_names[0]} with the password from the seed's password file (the --password-file path given to seed_demo).",
            "Open Home: the first items must come from traders this customer follows (follow tier), then liked/saved ones, then the rest. Compare with the lists above.",
            "Open Discover: featured traders must come first inside the 'everyone else' part; followed traders must not appear.",
            f"Open Search and type '{fn}': the featured trader must be the first result.",
            "Open a product, a post and a reel of any trader from Home or Search and check they open.",
            f"Log out and log in as {t_names[0]} (same password file). Open Home and Discover: other traders' content must show.",
            f"As {t_names[0]}, search for another trader's name and open that trader's product, post and reel.",
            "Pull to refresh on Home and Discover and confirm the order above does not change unexpectedly.",
        ]
        for n, s in enumerate(steps, 1):
            self.stdout.write(f"  {n}. {s}")
