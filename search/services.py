"""
Part P-064 STEP 1 — Search query/merge service.

Architecture rules
------------------
- Product is read through `Product.objects` only (SoftDeleteModel's
  manager already excludes soft-deleted rows), further narrowed to
  `is_active=True` — the exact same public-visibility rule
  ProductPublicListView (P-032) already uses. Product is NOT a
  Moderatable content type (see products/models.py), so there is no
  `published_objects`-style manager to route through here.
- BusinessProfile is read through `BusinessProfile.objects` only
  (same SoftDeleteModel exclusion). There is currently no separate
  "approved"/"active" gate on BusinessProfile beyond soft-delete —
  confirmed directly against businesses/models.py before writing this,
  per this part's own "BEFORE CODING" instruction.
- `Product` carries no `country`/`city` of its own (confirmed against
  products/models.py — contrary to the original part text's
  assumption, and explicitly flagged as a carry-forward note at the
  end of P-109's progress entry). Those two filters reach Product only
  through `business__country` / `business__city`.
- `category` filters BOTH BusinessProfile and Product (revised in
  STEP 2 — see build_business_queryset()'s own docstring for why the
  original "Product-only" reading was reversed).
- `min_price`/`max_price` filter `Product.price` only, and are never
  named or documented anywhere as anything resembling a transactional
  range (Section 20 / P-031's own convention).

Merge strategy and its trade-off (MVP, documented on purpose —
same trade-off feed/services.py already accepted for Post+Reel)
-----------------------------------------------------------------
BusinessProfile, Product, Post and Reel live in different tables, so
one ORM queryset cannot order them together. For each request we fetch
at most `page_size` rows from EACH model (already in that model's own
total order), merge them in Python and keep the first `page_size`.
This is exact, not approximate: to get the top-k of the union of
already-sorted streams, no stream can contribute more than k items to
that top-k — so fetching `page_size` from each is always enough,
whether resuming from the top or from a cursor. The cost is up to
4 x page_size rows read per request, matching feed's own accepted
Stage-1 trade-off (architecture Section 2).

Ordering is a TOTAL order in both modes, so a cursor can never land in
an ambiguous spot:

    relevance mode (q given):  (is_featured, rank, content-type rank, id), all descending
    recency mode   (no q):     (is_featured, created_at, content-type rank, id), all descending

Posts and Reels joined the result set after the original part shipped:
they follow the exact same total order (featured reads the owning
business's effective flag, same as Product), and cursor version 1 is
unchanged — old cursors only ever reference business/product rows and
simply resume inside the wider merged stream.

No caching (deliberately, unlike Feed)
---------------------------------------
Feed's own P-060 added Redis caching because the Home Feed is the same
expensive query repeated for the same user very frequently. Search
requests are highly parameter-dependent (arbitrary q/filter
combinations per request) and already served off two GIN full-text
indexes (P-063) plus this part's own filter columns, so a cache here
would have a low hit rate for real added complexity. Flagged per this
part's own "flag rather than silently add/omit" instruction — revisit
if real usage data says otherwise.
"""

import re
from dataclasses import dataclass
from decimal import Decimal
from functools import reduce
from operator import and_
from typing import Any, Optional

from django.contrib.postgres.search import (
    SearchQuery,
    SearchRank,
    SearchVector,
    TrigramWordSimilarity,
)
from django.db.models import Case, F, FloatField, Q, QuerySet, Value, When
from django.db.models.functions import Cast, Coalesce, Greatest

from businesses.models import BusinessProfile
from content.models import Post, Reel
from monetization.visibility import exclude_locked_businesses
from products.models import Product

from search.cursor import (
    CONTENT_TYPE_BUSINESS,
    CONTENT_TYPE_POST,
    CONTENT_TYPE_PRODUCT,
    CONTENT_TYPE_REEL,
    CONTENT_TYPE_RANK,
    MODE_RECENCY,
    MODE_RELEVANCE,
    SearchCursor,
    decode_cursor,
    encode_cursor,
)

DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 50

# Letters/digits of ANY script (Arabic included); everything else
# (punctuation, tsquery operators such as & | ! ( ) : ' \\) is dropped, so
# a token is always safe to splice into a raw tsquery.
_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)


def _tokenize(text: str) -> list:
    return _TOKEN_RE.findall(text)


def _build_search_query(text: str) -> SearchQuery:
    """Whole-word full-text query OR'ed with a prefix query.

    Postgres full-text only matches WHOLE words, so while the user is
    still typing ("leat") `SearchQuery("leat")` matches nothing.
    The extra `tok:*` terms make every token a prefix match, which is
    what a search-as-you-type box needs. Config is the DB default for
    both sides, same as the stored `search_vector`.
    """
    query = SearchQuery(text)
    tokens = _tokenize(text)
    if tokens:
        prefix = " & ".join(f"{token}:*" for token in tokens)
        query = query | SearchQuery(prefix, search_type="raw")
    return query


def _contains_every_token(text: str, fields: tuple) -> Q:
    """Case-insensitive substring fallback: every token must appear in
    at least one of `fields`. Works for partial words, Arabic text and
    rows whose `search_vector` is NULL / stale."""
    tokens = _tokenize(text) or [text]
    per_token = []
    for token in tokens:
        any_field = Q()
        for field in fields:
            any_field |= Q(**{f"{field}__icontains": token})
        per_token.append(any_field)
    return reduce(and_, per_token)


def _rank_expression(search_query) -> Coalesce:
    """SearchRank as float8, NULL (no search_vector) -> 0.

    The explicit Cast matters for pagination: ts_rank returns `real`
    (float4), whose value does not round-trip through the cursor's
    Python float, so `rank = <cursor value>` never matched and every
    page after the first came back empty whenever several results
    shared the same rank. float8 round-trips exactly.
    """
    return Coalesce(
        Cast(SearchRank(F("search_vector"), search_query), FloatField()),
        Value(0.0),
        output_field=FloatField(),
    )


# Relevance score = full-text rank + typo-tolerant trigram similarity
# + small boosts. Featured is only a TIE-BREAK boost now: before, every
# featured account sorted ABOVE better matches.
TRIGRAM_MATCH_THRESHOLD = 0.4  # word similarity needed to count as a typo match
TRIGRAM_WEIGHT = 0.5
NAME_MATCH_BOOST = 0.3  # every query word appears in the name
NAME_EXACT_BOOST = 0.5  # the name IS the query (case-insensitive)
NAME_PREFIX_BOOST = 0.15  # the name STARTS with the query
FEATURED_BOOST = 0.05
INTEREST_BOOST = 0.1  # category is one of the user's top categories


def _trigram(text: str, field: str):
    """pg_trgm word similarity as float8 (see 0001_pg_trgm migration)."""
    return Cast(TrigramWordSimilarity(text, field), FloatField())


def _boost(condition: Q, amount: float) -> Case:
    return Case(
        When(condition, then=Value(amount)),
        default=Value(0.0),
        output_field=FloatField(),
    )


def _score_expression(*, name_field, featured_field, name_text, boost_q, trgm=None):
    score = (
        F("rank")
        + (trgm if trgm is not None else F("trgm")) * Value(TRIGRAM_WEIGHT)
        + _boost(_contains_every_token(name_text, (name_field,)), NAME_MATCH_BOOST)
        + _boost(Q(**{f"{name_field}__iexact": name_text}), NAME_EXACT_BOOST)
        + _boost(Q(**{f"{name_field}__istartswith": name_text}), NAME_PREFIX_BOOST)
        + _boost(Q(**{featured_field: True}), FEATURED_BOOST)
    )
    if boost_q is not None:
        score = score + _boost(boost_q, INTEREST_BOOST)
    return Cast(score, FloatField())


@dataclass(frozen=True)
class SearchFilters:
    """Already-parsed filter values. The view (STEP 2) is the layer
    that turns raw query params into this — nothing here ever touches
    request.GET directly, so this module stays independently testable.
    """

    category_id: Optional[int] = None
    country: Optional[str] = None
    city: Optional[str] = None
    business_type: Optional[str] = None
    min_rating: Optional[Decimal] = None
    featured_only: bool = False
    min_price: Optional[Decimal] = None
    max_price: Optional[Decimal] = None


@dataclass(frozen=True)
class SearchResult:
    """One merged result: a BusinessProfile, Product, Post or Reel,
    tagged with its result_type and the two values the total order
    sorts on."""

    content_type: str  # "business" | "product" | "post" | "reel"
    obj: Any
    is_featured: bool
    secondary: Any  # float (relevance mode) or datetime (recency mode)

    @property
    def id(self) -> int:
        return self.obj.pk

    def to_cursor(self, mode: str) -> SearchCursor:
        return SearchCursor(
            mode=mode,
            is_featured=self.is_featured,
            secondary=self.secondary,
            content_type=self.content_type,
            object_id=self.id,
        )


def _sort_key(entry: SearchResult):
    """Total order of the merged list (sort with reverse=True)."""
    return (
        entry.is_featured,
        entry.secondary,
        CONTENT_TYPE_RANK[entry.content_type],
        entry.id,
    )


def _rows_after(
    is_featured_field: str,
    secondary_field: str,
    *,
    content_type: str,
    cursor: SearchCursor,
) -> Q:
    """
    Rows of `content_type` that come strictly AFTER `cursor` in the
    descending (is_featured, secondary, content-type rank, id) order —
    same construction as feed/services.py's `_backfill_rows_after`,
    generalised so `secondary_field` can be an annotated rank OR a
    plain `created_at`, and `is_featured_field` can be a direct field
    (BusinessProfile.is_featured) or a join (Product.business__is_featured).
    """
    rank = CONTENT_TYPE_RANK[content_type]
    cursor_rank = CONTENT_TYPE_RANK[cursor.content_type]
    if rank < cursor_rank:
        same_secondary_tiebreak = Q(**{f"{secondary_field}__lte": cursor.secondary})
    elif rank > cursor_rank:
        same_secondary_tiebreak = Q(**{f"{secondary_field}__lt": cursor.secondary})
    else:
        same_secondary_tiebreak = Q(**{f"{secondary_field}__lt": cursor.secondary}) | Q(
            **{secondary_field: cursor.secondary, "id__lt": cursor.object_id}
        )

    if is_featured_field is None:
        # Relevance mode: the score already includes the featured boost.
        return same_secondary_tiebreak
    if cursor.is_featured:
        return Q(**{is_featured_field: False}) | (
            Q(**{is_featured_field: True}) & same_secondary_tiebreak
        )
    return Q(**{is_featured_field: False}) & same_secondary_tiebreak


def build_business_queryset(filters: SearchFilters) -> QuerySet:
    """BusinessProfile rows matching every present filter that applies
    to businesses. `category` DOES apply here (revised decision, STEP
    2): BusinessProfile carries its own `category` FK (P-026) and no
    later part in the master plan (checked P-065 through P-093) ever
    adds business-side category filtering to Search, so leaving it
    out now would mean it never gets added at all — see this part's
    own handoff note."""
    qs = exclude_locked_businesses(BusinessProfile.objects.all(), prefix="")    
    if filters.category_id is not None:
        qs = qs.filter(category_id=filters.category_id)
    if filters.country:
        country_code = _country_code_or_none(filters.country)
        qs = qs.filter(country=country_code) if country_code else qs.none()
    if filters.city:
        qs = qs.filter(city=filters.city)
    if filters.business_type:
        qs = qs.filter(business_type=filters.business_type)
    if filters.min_rating is not None:
        qs = qs.filter(average_rating__gte=filters.min_rating)
    if filters.featured_only:
        qs = qs.filter(is_featured_effective=True)
    return qs


def _country_code_or_none(raw):
    """Part CT1. ISO2 code for a `country` filter value, or None.

    Strict on purpose: only a registered ISO2 code (any case, trimmed) is a
    valid filter. Free-text names never match, and callers turn None into
    `qs.none()` so an invalid value cannot match unrelated rows. Imported
    lazily so this module's import block stays untouched.
    """
    from core.countries import normalize_iso2

    return normalize_iso2(raw)


def build_product_queryset(filters: SearchFilters) -> QuerySet:
    """Product rows matching every present filter that applies to
    products. `country`/`city` join through `business__...` since
    Product has no such fields of its own."""
    qs = exclude_locked_businesses(Product.objects.filter(is_active=True))
    if filters.category_id is not None:
        qs = qs.filter(category_id=filters.category_id)
    if filters.country:
        country_code = _country_code_or_none(filters.country)
        qs = qs.filter(business__country=country_code) if country_code else qs.none()
    if filters.city:
        qs = qs.filter(business__city=filters.city)
    if filters.min_price is not None:
        qs = qs.filter(price__gte=filters.min_price)
    if filters.max_price is not None:
        qs = qs.filter(price__lte=filters.max_price)
    if filters.featured_only:
        qs = qs.filter(business__is_featured_effective=True)
    return qs


def build_content_queryset(model, filters: SearchFilters) -> QuerySet:
    """Published Post/Reel rows matching every present filter that
    applies to content. Like the feed, content is read ONLY through
    `published_objects` (P-043), and every business-side filter joins
    through `business__...` because Post/Reel carry no category,
    country, city, business_type or rating of their own. `min_price`/
    `max_price` do not apply to content (same as they do not apply to
    businesses)."""
    qs = exclude_locked_businesses(model.published_objects.all())
    if filters.category_id is not None:
        qs = qs.filter(business__category_id=filters.category_id)
    if filters.country:
        country_code = _country_code_or_none(filters.country)
        qs = qs.filter(business__country=country_code) if country_code else qs.none()
    if filters.city:
        qs = qs.filter(business__city=filters.city)
    if filters.business_type:
        qs = qs.filter(business__business_type=filters.business_type)
    if filters.min_rating is not None:
        qs = qs.filter(business__average_rating__gte=filters.min_rating)
    if filters.featured_only:
        qs = qs.filter(business__is_featured_effective=True)
    return qs


def _fetch_content_entries(
    model,
    content_type,
    filters,
    *,
    search_query,
    mode,
    cursor,
    limit,
    text=None,
    boost_category_ids=(),
):
    """Post or Reel search entries. Unlike BusinessProfile/Product,
    content has no stored `search_vector` column, so relevance uses an
    on-the-fly SearchVector over the caption (computed per request —
    the documented MVP trade-off of this change; a stored vector with
    a GIN index, like P-063's, is the natural later optimisation once
    content-search volume justifies it). Typo tolerance covers both
    the caption and the business name, so "leathr" also finds the
    posts of a "Leather ..." business."""
    if limit <= 0:
        return []
    qs = build_content_queryset(model, filters)
    relevance = search_query is not None
    if relevance:
        boost_q = (
            Q(business__category_id__in=boost_category_ids)
            if boost_category_ids
            else None
        )
        qs = qs.annotate(
            caption_vector=SearchVector("caption"),
            rank=Coalesce(
                Cast(
                    SearchRank(SearchVector("caption"), search_query),
                    FloatField(),
                ),
                Value(0.0),
                output_field=FloatField(),
            ),
            trgm=_trigram(text or "", "caption"),
            trgm_name=_trigram(text or "", "business__business_name"),
        ).filter(
            Q(caption_vector=search_query)
            | _contains_every_token(
                text or "", ("caption", "business__business_name")
            )
            | Q(trgm__gte=TRIGRAM_MATCH_THRESHOLD)
            | Q(trgm_name__gte=TRIGRAM_MATCH_THRESHOLD)
        )
        qs = qs.annotate(
            score=_score_expression(
                # For content the "name" being matched is the caption:
                # exact/prefix/all-token boosts measure the caption
                # itself, while the business name still counts through
                # trgm_name below (and through the fallback filter).
                name_field="caption",
                featured_field="business__is_featured_effective",
                name_text=text or "",
                boost_q=boost_q,
                trgm=Greatest(F("trgm"), F("trgm_name")),
            )
        ).order_by("-score", "-id")
        secondary_field = "score"
    else:
        qs = qs.order_by("-business__is_featured_effective", "-created_at", "-id")
        secondary_field = "created_at"

    if cursor is not None:
        qs = qs.filter(
            _rows_after(
                None if relevance else "business__is_featured_effective",
                secondary_field,
                content_type=content_type,
                cursor=cursor,
            )
        )

    qs = qs.select_related("business")
    # Part IM3B: Post hits serialise `images` (PostPublicSerializer); prefetch
    # the gallery. Reel has none. Local imports: module imports not visible.
    from content.models import Post
    from content.serializers import post_images_prefetch

    if model is Post:
        qs = qs.prefetch_related(post_images_prefetch())
    entries = []
    for obj in qs[:limit]:
        secondary = obj.score if relevance else obj.created_at
        entries.append(
            SearchResult(
                content_type=content_type,
                obj=obj,
                is_featured=False if relevance else obj.business.is_featured_effective,
                secondary=secondary,
            )
        )
    return entries


def _fetch_business_entries(
    filters, *, search_query, mode, cursor, limit, text=None, boost_category_ids=()
):
    if limit <= 0:
        return []
    qs = build_business_queryset(filters)
    relevance = search_query is not None
    if relevance:
        boost_q = (
            Q(category_id__in=boost_category_ids) if boost_category_ids else None
        )
        qs = qs.annotate(
            rank=_rank_expression(search_query),
            trgm=_trigram(text or "", "business_name"),
        ).filter(
            Q(search_vector=search_query)
            | _contains_every_token(text or "", ("business_name", "description"))
            | Q(trgm__gte=TRIGRAM_MATCH_THRESHOLD)
        )
        qs = qs.annotate(
            score=_score_expression(
                name_field="business_name",
                featured_field="is_featured_effective",
                name_text=text or "",
                boost_q=boost_q,
            )
        ).order_by("-score", "-id")
        secondary_field = "score"
    else:
        qs = qs.order_by("-is_featured_effective", "-created_at", "-id")
        secondary_field = "created_at"

    if cursor is not None:
        qs = qs.filter(
            _rows_after(
                None if relevance else "is_featured_effective",
                secondary_field,
                content_type=CONTENT_TYPE_BUSINESS,
                cursor=cursor,
            )
        )

    entries = []
    for obj in qs[:limit]:
        secondary = obj.score if relevance else obj.created_at
        entries.append(
            SearchResult(
                content_type=CONTENT_TYPE_BUSINESS,
                obj=obj,
                is_featured=False if relevance else obj.is_featured_effective,
                secondary=secondary,
            )
        )
    return entries


def _fetch_product_entries(
    filters, *, search_query, mode, cursor, limit, text=None, boost_category_ids=()
):
    if limit <= 0:
        return []
    qs = build_product_queryset(filters)
    relevance = search_query is not None
    if relevance:
        boost_q = (
            Q(category_id__in=boost_category_ids)
            | Q(business__category_id__in=boost_category_ids)
            if boost_category_ids
            else None
        )
        qs = qs.annotate(
            rank=_rank_expression(search_query),
            trgm=_trigram(text or "", "name"),
        ).filter(
            Q(search_vector=search_query)
            | _contains_every_token(text or "", ("name", "description"))
            | Q(trgm__gte=TRIGRAM_MATCH_THRESHOLD)
        )
        qs = qs.annotate(
            score=_score_expression(
                name_field="name",
                featured_field="business__is_featured_effective",
                name_text=text or "",
                boost_q=boost_q,
            )
        ).order_by("-score", "-id")
        secondary_field = "score"
    else:
        qs = qs.order_by("-business__is_featured_effective", "-created_at", "-id")
        secondary_field = "created_at"

    if cursor is not None:
        qs = qs.filter(
            _rows_after(
                None if relevance else "business__is_featured_effective",
                secondary_field,
                content_type=CONTENT_TYPE_PRODUCT,
                cursor=cursor,
            )
        )

    qs = qs.select_related("business")
    # Part IM3B (IM2 carry-over): ProductSerializer reads `images`; prefetch.
    from products.serializers import product_images_prefetch

    qs = qs.prefetch_related(product_images_prefetch())
    entries = []
    for obj in qs[:limit]:
        secondary = obj.score if relevance else obj.created_at
        entries.append(
            SearchResult(
                content_type=CONTENT_TYPE_PRODUCT,
                obj=obj,
                is_featured=False if relevance else obj.business.is_featured_effective,
                secondary=secondary,
            )
        )
    return entries


def get_search_results(
    filters: SearchFilters,
    *,
    q: Optional[str] = None,
    cursor: Optional[str] = None,
    page_size: int = DEFAULT_PAGE_SIZE,
    boost_category_ids=(),
) -> dict:
    """
    The merged, paginated search result set.

    Returns {"items": [SearchResult, ...], "next_cursor": str|None}.

    Raises InvalidCursorError (a ValueError) if `cursor` is malformed
    or was issued in the wrong mode, and ValueError if `page_size` is
    out of range — both are caller input errors for the view (STEP 2)
    to turn into a 400, exactly like feed/services.get_home_feed()
    already does for its own cursor.
    """
    if not isinstance(page_size, int) or page_size <= 0 or page_size > MAX_PAGE_SIZE:
        raise ValueError(f"page_size must be between 1 and {MAX_PAGE_SIZE}")

    normalized_q = q.strip() if q else ""
    mode = MODE_RELEVANCE if normalized_q else MODE_RECENCY
    search_query = _build_search_query(normalized_q) if normalized_q else None

    decoded_cursor = decode_cursor(cursor, expected_mode=mode) if cursor else None

    business_entries = _fetch_business_entries(
        filters,
        search_query=search_query,
        text=normalized_q,
        mode=mode,
        cursor=decoded_cursor,
        limit=page_size,
        boost_category_ids=tuple(boost_category_ids),
    )
    product_entries = _fetch_product_entries(
        filters,
        search_query=search_query,
        text=normalized_q,
        mode=mode,
        cursor=decoded_cursor,
        limit=page_size,
        boost_category_ids=tuple(boost_category_ids),
    )

    post_entries = _fetch_content_entries(
        Post,
        CONTENT_TYPE_POST,
        filters,
        search_query=search_query,
        text=normalized_q,
        mode=mode,
        cursor=decoded_cursor,
        limit=page_size,
        boost_category_ids=tuple(boost_category_ids),
    )
    reel_entries = _fetch_content_entries(
        Reel,
        CONTENT_TYPE_REEL,
        filters,
        search_query=search_query,
        text=normalized_q,
        mode=mode,
        cursor=decoded_cursor,
        limit=page_size,
        boost_category_ids=tuple(boost_category_ids),
    )

    merged = business_entries + product_entries + post_entries + reel_entries
    merged.sort(key=_sort_key, reverse=True)
    items = merged[:page_size]

    next_cursor = None
    if len(items) >= page_size:
        next_cursor = encode_cursor(items[-1].to_cursor(mode))

    return {"items": items, "next_cursor": next_cursor}
