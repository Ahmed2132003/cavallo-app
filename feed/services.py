"""
Part P-059 — Home Feed query service.

NOTE (feed ranking update): get_home_feed() now serves 7 tiers (follows,
interested, similar, nearby, suggestions, older follows, own). The text
below describes the original 2-tier design; see get_home_feed()'s own
docstring for the current order. Cursor phases are in feed/cursor.py.

Architecture rules
------------------
- Post and Reel are read ONLY through `published_objects` (P-043), never
  through `.objects`: this is the Feed's own proof of respecting the
  central moderation-bypass mitigation from Phase 7.
- The feed is model-less: nothing here writes to the database.

Merge strategy and its trade-off (MVP, documented on purpose)
-------------------------------------------------------------
Post and Reel live in different tables, so one ORM queryset cannot
order them together. For each tier we fetch at most `limit` rows from
EACH model (already in that model's own order), merge them in Python
and keep the first `limit`. This is exact, not approximate: the first
`limit` items of the merged list can never need more than `limit` rows
from either model. The cost is up to 2 x limit rows read per tier per
request (2 queries), which does not scale forever but is a reasonable
Stage-1 / single-VPS choice (architecture Section 2). A SQL UNION is the
natural later optimisation once real usage data justifies it.

Ordering inside a tier is a TOTAL order, so a cursor can never land in
an ambiguous spot:

    following tier:  (created_at, content-type rank, id), all descending
    backfill tier:   (is_featured, created_at, content-type rank, id),
                      all descending

Home Feed algorithm (get_home_feed)
------------------------------------
A cursor's `phase` is the tier the LAST item of the previous page came
from — not "was I in the middle of backfilling". That is enough to
resume correctly:

  - cursor is None, or phase == following: query the following tier
    first (resuming from the cursor if it is a following cursor, or
    from the top otherwise). If it returns fewer items than the page
    needs, the following tier is exhausted for this user right now, so
    the remainder of THIS SAME page is filled from the top of the
    backfill tier (after=None) — this is the one following -> backfill
    transition, and it can only happen once, on this page.
  - cursor phase == backfill: the following tier was already exhausted
    on an earlier page (that is the only way a backfill cursor exists),
    so it is not queried again; resume the backfill tier from the
    cursor.

The next cursor is taken from the LAST item actually returned: backfill
phase if any backfill items were served this page, following phase
otherwise. A page with fewer items than requested is the end of the
feed (both tiers were exhausted), and gets next_cursor=None.
"""

from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Iterable, Optional

from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from businesses.models import BusinessProfile
from content.models import Post, Reel
from feed.interest import InterestProfile, build_interest_profile
from monetization.visibility import exclude_locked_businesses
from social.models import Follow
from feed.cursor import (
    CONTENT_TYPE_POST,
    CONTENT_TYPE_RANK,
    CONTENT_TYPE_REEL,
    PHASE_BACKFILL,
    PHASE_FOLLOWING,
    PHASE_INTERESTED,
    PHASE_NEARBY,
    PHASE_OLDER_FOLLOWING,
    PHASE_OWN,
    PHASE_SIMILAR,
    TIER_ORDER,
    FeedCursor,
    decode_cursor,
    encode_cursor,
)

MAX_PAGE_SIZE = 50

# (content_type label, model) pairs, in one place so every tier iterates
# the same sources. Each model is only ever used via `.published_objects`.
_CONTENT_SOURCES = (
    (CONTENT_TYPE_POST, Post),
    (CONTENT_TYPE_REEL, Reel),
)


@dataclass(frozen=True)
class FeedEntry:
    """One item of the feed: a published Post or Reel plus its tier data."""

    content_type: str
    obj: Any
    is_featured: bool = False
    tier: str = ""

    @property
    def id(self) -> int:
        return self.obj.pk

    @property
    def created_at(self):
        return self.obj.created_at

    def to_cursor(self, phase: str) -> FeedCursor:
        """The cursor that resumes the feed right AFTER this entry."""
        return FeedCursor(
            phase=phase,
            created_at=self.created_at,
            content_type=self.content_type,
            object_id=self.id,
            is_featured=self.is_featured if phase == PHASE_BACKFILL else None,
        )


def following_sort_key(entry: FeedEntry):
    """Total order of the following tier (sort with reverse=True)."""
    return (entry.created_at, CONTENT_TYPE_RANK[entry.content_type], entry.id)


def backfill_sort_key(entry: FeedEntry):
    """Total order of the backfill tier (sort with reverse=True)."""
    return (
        entry.is_featured,
        entry.created_at,
        CONTENT_TYPE_RANK[entry.content_type],
        entry.id,
    )


def _following_rows_after(content_type: str, cursor: FeedCursor) -> Q:
    """
    Rows of `content_type` that come strictly AFTER `cursor` in the
    descending (created_at, rank, id) order, i.e. whose key is smaller.

    Compare the row key (ts, rank, id) with the cursor key (c_ts, c_rank,
    c_id):
      - older created_at                        -> after
      - same created_at and lower rank          -> after (any id)
      - same created_at, same rank, lower id    -> after
      - same created_at and higher rank         -> NOT after (already served)
    """
    rank = CONTENT_TYPE_RANK[content_type]
    cursor_rank = CONTENT_TYPE_RANK[cursor.content_type]
    if rank < cursor_rank:
        return Q(created_at__lte=cursor.created_at)
    if rank > cursor_rank:
        return Q(created_at__lt=cursor.created_at)
    return Q(created_at__lt=cursor.created_at) | Q(
        created_at=cursor.created_at, id__lt=cursor.object_id
    )


def _backfill_rows_after(content_type: str, cursor: FeedCursor) -> Q:
    """
    Rows of `content_type` that come strictly AFTER `cursor` in the
    descending (is_featured, created_at, rank, id) order.

    `is_featured` is resolved per row via `business__is_featured`, unlike
    `rank`, which is fixed for the whole query (each query only ever
    touches one content type). A row is "after" the cursor when either:
      - its is_featured is False and the cursor's is True (any timestamp), or
      - its is_featured matches the cursor's, and it is "after" on the same
        (created_at, rank, id) total order the following tier already
        uses (reused as-is: that comparison never looks at is_featured).
    """
    same_featured_tiebreak = _following_rows_after(content_type, cursor)
    # BE-10: ranking reads the effective flag (manual OR plan).
    if cursor.is_featured:
        return Q(business__is_featured_effective=False) | (
            Q(business__is_featured_effective=True) & same_featured_tiebreak
        )
    return Q(business__is_featured_effective=False) & same_featured_tiebreak


def fetch_following_tier(
    followed_business_ids: Iterable[int],
    *,
    after: Optional[FeedCursor],
    limit: int,
) -> list:
    """
    Published Posts + Reels of the followed businesses, newest first,
    resuming strictly after `after` (a following-phase cursor) or from
    the very top when `after` is None. Returns at most `limit` FeedEntry.
    """
    if after is not None and after.phase != PHASE_FOLLOWING:
        raise ValueError("The following tier can only resume a following cursor")
    business_ids = list(followed_business_ids)
    if limit <= 0 or not business_ids:
        return []

    entries = []
    for content_type, model in _CONTENT_SOURCES:
        queryset = model.published_objects.filter(business_id__in=business_ids)
        queryset = exclude_locked_businesses(queryset)
        queryset = queryset.select_related("business")
        queryset = _with_post_images(model, queryset)
        if after is not None:
            queryset = queryset.filter(_following_rows_after(content_type, after))
        for obj in queryset.order_by("-created_at", "-id")[:limit]:
            entries.append(FeedEntry(content_type=content_type, obj=obj))

    entries.sort(key=following_sort_key, reverse=True)
    return entries[:limit]


def _with_post_images(model, queryset):
    """
    Part IM3B. Prefetch the live gallery for Post querysets so that
    PostPublicSerializer's `images` costs no query per feed item. Reel has
    no gallery and is returned unchanged. (Imports are local on purpose:
    keeps feed.services free of a new module-level dependency.)
    """
    from content.models import Post
    from content.serializers import post_images_prefetch

    if model is Post:
        return queryset.prefetch_related(post_images_prefetch())
    return queryset


def fetch_backfill_tier(
    excluded_business_ids: Iterable[int],
    *,
    after: Optional[FeedCursor],
    limit: int,
    extra_exclude: Optional[Q] = None,
) -> list:
    """
    Published Posts + Reels NOT from `excluded_business_ids`, ordered
    Featured-first then newest first, resuming strictly after `after`
    (a backfill-phase cursor) or from the very top when `after` is None.
    Returns at most `limit` FeedEntry. Kept independent of
    `get_home_feed()` so P-062 (Discover) can reuse it directly.
    """
    if after is not None and after.phase != PHASE_BACKFILL:
        raise ValueError("The backfill tier can only resume a backfill cursor")
    if limit <= 0:
        return []
    excluded_ids = list(excluded_business_ids)

    entries = []
    for content_type, model in _CONTENT_SOURCES:
        queryset = model.published_objects.exclude(business_id__in=excluded_ids)
        if extra_exclude is not None:
            queryset = queryset.exclude(extra_exclude)
        queryset = exclude_locked_businesses(queryset)
        if after is not None:
            queryset = queryset.filter(_backfill_rows_after(content_type, after))
        queryset = queryset.select_related("business").order_by(
            "-business__is_featured_effective", "-created_at", "-id"
        )
        queryset = _with_post_images(model, queryset)
        for obj in queryset[:limit]:
            entries.append(
                FeedEntry(
                    content_type=content_type,
                    obj=obj,
                    is_featured=obj.business.is_featured_effective,
                )
            )

    entries.sort(key=backfill_sort_key, reverse=True)
    return entries[:limit]


FOLLOWING_FRESH_DAYS_DEFAULT = 7


def _fresh_cutoff():
    """Followed content newer than this is "new" (tier f); older followed
    content is only served at the very end (tier r). None (setting
    FEED_FOLLOWING_FRESH_DAYS = None) means every followed item is "new"."""
    days = getattr(settings, "FEED_FOLLOWING_FRESH_DAYS", FOLLOWING_FRESH_DAYS_DEFAULT)
    if days is None:
        return None
    return timezone.now() - timedelta(days=days)


@dataclass(frozen=True)
class _FeedContext:
    followed_ids: frozenset
    own_business_id: Optional[int]
    profile: InterestProfile
    cutoff: Any

    @property
    def seen_ids(self) -> set:
        """Businesses already covered by tiers f / i / own."""
        ids = set(self.followed_ids) | set(self.profile.interested_business_ids)
        if self.own_business_id is not None:
            ids.add(self.own_business_id)
        return ids

    def similar_q(self) -> Optional[Q]:
        if not self.profile.top_category_ids:
            return None
        return Q(business__category_id__in=self.profile.top_category_ids)

    def nearby_q(self) -> Optional[Q]:
        if not self.profile.city:
            return None
        query = Q(business__city__iexact=self.profile.city)
        if self.profile.country:
            query &= Q(business__country__iexact=self.profile.country)
        return query


def _build_context(user) -> _FeedContext:
    followed_ids = frozenset(
        Follow.objects.filter(follower=user).values_list("business_id", flat=True)
    )
    own_business_id = (
        BusinessProfile.objects.filter(user=user).values_list("id", flat=True).first()
    )
    profile = build_interest_profile(
        user, followed_business_ids=followed_ids, own_business_id=own_business_id
    )
    return _FeedContext(
        followed_ids=followed_ids,
        own_business_id=own_business_id,
        profile=profile,
        cutoff=_fresh_cutoff(),
    )


def _recency_tier_filters(phase: str, ctx: _FeedContext):
    """(include Q, exclude Q) for a recency-ordered tier, or None when the
    tier has nothing to offer this user (it is then skipped).

    The tiers never overlap: f/r = followed, i = interested (not followed),
    s = top categories, c = same city, b = everyone else, o = own content.
    """
    seen = ctx.seen_ids
    exclude_seen = Q(business_id__in=seen) if seen else None

    if phase == PHASE_FOLLOWING:
        if not ctx.followed_ids:
            return None
        include = Q(business_id__in=ctx.followed_ids)
        if ctx.cutoff is not None:
            include &= Q(created_at__gte=ctx.cutoff)
        return include, None
    if phase == PHASE_OLDER_FOLLOWING:
        if not ctx.followed_ids or ctx.cutoff is None:
            return None
        return Q(business_id__in=ctx.followed_ids, created_at__lt=ctx.cutoff), None
    if phase == PHASE_INTERESTED:
        if not ctx.profile.interested_business_ids:
            return None
        return Q(business_id__in=ctx.profile.interested_business_ids), None
    if phase == PHASE_SIMILAR:
        include = ctx.similar_q()
        if include is None:
            return None
        return include, exclude_seen
    if phase == PHASE_NEARBY:
        include = ctx.nearby_q()
        if include is None:
            return None
        exclude = exclude_seen
        similar = ctx.similar_q()
        if similar is not None:
            exclude = similar if exclude is None else exclude | similar
        return include, exclude
    if phase == PHASE_OWN:
        if ctx.own_business_id is None:
            return None
        return Q(business_id=ctx.own_business_id), None
    raise ValueError(f"Not a recency tier: {phase!r}")


def fetch_recency_tier(phase: str, ctx: _FeedContext, *, after, limit: int) -> list:
    """Posts + Reels of one recency-ordered tier, newest first, strictly
    after `after` (a cursor of the SAME phase) or from the top."""
    if limit <= 0:
        return []
    filters = _recency_tier_filters(phase, ctx)
    if filters is None:
        return []
    include, exclude = filters

    entries = []
    for content_type, model in _CONTENT_SOURCES:
        queryset = model.published_objects.filter(include)
        if exclude is not None:
            queryset = queryset.exclude(exclude)
        queryset = exclude_locked_businesses(queryset).select_related("business")
        queryset = _with_post_images(model, queryset)
        if after is not None:
            queryset = queryset.filter(_following_rows_after(content_type, after))
        for obj in queryset.order_by("-created_at", "-id")[:limit]:
            entries.append(FeedEntry(content_type=content_type, obj=obj, tier=phase))
    entries.sort(key=following_sort_key, reverse=True)
    return entries[:limit]


def _fetch_suggestions_tier(ctx: _FeedContext, *, after, limit: int) -> list:
    """Tier b: everything not covered by an earlier tier. Featured accounts
    first (existing P-059 order), then newest."""
    extra = None
    for part in (ctx.similar_q(), ctx.nearby_q()):
        if part is not None:
            extra = part if extra is None else extra | part
    entries = fetch_backfill_tier(
        ctx.seen_ids, after=after, limit=limit, extra_exclude=extra
    )
    return [
        FeedEntry(
            content_type=e.content_type,
            obj=e.obj,
            is_featured=e.is_featured,
            tier=PHASE_BACKFILL,
        )
        for e in entries
    ]


def _fetch_tier(phase: str, ctx: _FeedContext, *, after, limit: int) -> list:
    if phase == PHASE_BACKFILL:
        return _fetch_suggestions_tier(ctx, after=after, limit=limit)
    return fetch_recency_tier(phase, ctx, after=after, limit=limit)


def _collect_from(
    start_phase: str,
    start_after,
    ctx: _FeedContext,
    limit: int,
    tier_order=TIER_ORDER,
) -> list:
    """Walk `tier_order` from `start_phase` (resuming `start_after`
    inside it) until `limit` entries are collected or tiers run out."""
    items = []
    after = start_after
    for phase in tier_order[tier_order.index(start_phase):]:
        remaining = limit - len(items)
        if remaining <= 0:
            break
        tier_after = after if after is not None and after.phase == phase else None
        items.extend(_fetch_tier(phase, ctx, after=tier_after, limit=remaining))
        after = None
    return items


def _fill_wrapped(ctx: _FeedContext, tier_order, items: list, limit: int) -> list:
    """Never-dry fill: the caller already walked every tier and still
    has fewer than `limit` items, so top the page up from the very top
    of the tier order. Items already on THIS page are not repeated
    (items from earlier pages can come round again — that is the point
    of wrap-around)."""
    seen_keys = {(e.content_type, e.id) for e in items}
    for entry in _collect_from(tier_order[0], None, ctx, limit, tier_order):
        if len(items) >= limit:
            break
        key = (entry.content_type, entry.id)
        if key not in seen_keys:
            seen_keys.add(key)
            items.append(entry)
    return items


def get_home_feed(user, cursor: Optional[str], page_size: int = 20) -> dict:
    """
    The Home Feed. Order (each tier is newest-first inside, tiers never
    overlap):

      f  new content from accounts he follows (last FEED_FOLLOWING_FRESH_DAYS)
      i  accounts he showed interest in (likes, saves, shares, comments,
         views, product chats), not followed
      s  accounts in his top categories (similar to what he likes)
      c  accounts in his own city/country
      b  everyone else (Featured first, then newest)
      r  older content of accounts he follows
      o  his own business content

    Never dry (setting FEED_WRAP_AROUND, default True): if a user who
    already scrolled through everything asks for more, the feed wraps around to the top and keeps serving (items already
    on the same page are not repeated).

    Returns {"items": [FeedEntry, ...], "next_cursor": str|None}. Raises
    InvalidCursorError / ValueError for caller input errors (-> 400).
    """
    if not isinstance(page_size, int) or page_size <= 0 or page_size > MAX_PAGE_SIZE:
        raise ValueError(f"page_size must be between 1 and {MAX_PAGE_SIZE}")

    decoded_cursor = decode_cursor(cursor) if cursor else None
    ctx = _build_context(user)

    if decoded_cursor is None:
        items = _collect_from(TIER_ORDER[0], None, ctx, page_size)
    else:
        items = _collect_from(decoded_cursor.phase, decoded_cursor, ctx, page_size)
        if len(items) < page_size and getattr(settings, "FEED_WRAP_AROUND", True):
            # Everything was seen: wrap around instead of running dry.
            items = _fill_wrapped(ctx, TIER_ORDER, items, page_size)

    next_cursor = None
    if len(items) >= page_size:
        last = items[-1]
        next_cursor = encode_cursor(last.to_cursor(last.tier))

    return {"items": items, "next_cursor": next_cursor}


# Discover serves the ranking tiers that make sense for "browse
# broadly, find something new": no followed (f/r) or own (o) content —
# it already has a home in the Home Feed — but otherwise the same
# ranked order as Home: interested, then top categories, then nearby,
# then everyone else (Featured first). Old Discover cursors (phase
# "b", the only phase pre-ranking Discover ever issued) stay valid and
# simply resume inside the suggestions tier.
DISCOVER_TIER_ORDER = (
    PHASE_INTERESTED,
    PHASE_SIMILAR,
    PHASE_NEARBY,
    PHASE_BACKFILL,
)


def get_discover_feed(user, cursor: Optional[str], page_size: int = 20) -> dict:
    """
    Part P-062 — Discover feed, brought in line with the Home Feed's
    ranking.

    Serves DISCOVER_TIER_ORDER (i -> s -> c -> b), reusing the exact
    tier machinery of get_home_feed() (_build_context / _collect_from),
    so the tiers never overlap and each one is newest-first inside.
    Followed businesses and the caller's own business never appear:
    none of the four discover tiers covers them (tier f/r/o are not
    served here, and tiers s/c/b exclude every business an earlier
    signal already claimed).

    Never dry: like the Home Feed, a resume that reaches the end wraps
    around to the top (setting FEED_WRAP_AROUND, default True), so
    next_cursor only ever comes back None while the whole discoverable
    catalogue is smaller than one page.

    A cursor this function issues carries the tier of the last item it
    served (one of i/s/c/b). A pre-ranking Discover cursor (always
    phase "b") is still accepted and resumes in the suggestions tier;
    any other phase (f/r/o — Home-Feed-only tiers), or a malformed
    cursor, raises the same ValueError get_home_feed() raises for its
    own bad cursors — the view is the one place that turns it into a
    400.
    """
    if not isinstance(page_size, int) or page_size <= 0 or page_size > MAX_PAGE_SIZE:
        raise ValueError(f"page_size must be between 1 and {MAX_PAGE_SIZE}")

    decoded_cursor = decode_cursor(cursor) if cursor else None
    if decoded_cursor is not None and decoded_cursor.phase not in DISCOVER_TIER_ORDER:
        raise ValueError("Discover feed cursor must be a discover-tier cursor")

    ctx = _build_context(user)

    if decoded_cursor is None:
        items = _collect_from(
            DISCOVER_TIER_ORDER[0], None, ctx, page_size, DISCOVER_TIER_ORDER
        )
    else:
        items = _collect_from(
            decoded_cursor.phase, decoded_cursor, ctx, page_size, DISCOVER_TIER_ORDER
        )
        if len(items) < page_size and getattr(settings, "FEED_WRAP_AROUND", True):
            # Everything was seen: wrap around instead of running dry.
            items = _fill_wrapped(ctx, DISCOVER_TIER_ORDER, items, page_size)

    next_cursor = None
    if len(items) >= page_size:
        last = items[-1]
        next_cursor = encode_cursor(last.to_cursor(last.tier))

    return {"items": items, "next_cursor": next_cursor}
