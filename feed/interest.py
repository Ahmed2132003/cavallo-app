"""
Feed ranking: what the user is interested in, built ONLY from data the
backend already stores (no new tables):

- Like / Save / Share / Comment rows on Posts and Reels
- ContentViewEvent / ProductViewEvent (analytics), matched through the
  same hashed viewer_key analytics/tracking.py builds for logged-in users
- ConversationProductInterest (the user opened a chat about a product)
- the categories of those businesses (and of the viewed products)

The profile is computed per request from bounded, recent rows (see the
SIGNAL_LIMIT / TOP_CATEGORIES constants). Nothing here writes.
"""

from collections import Counter
from dataclasses import dataclass
from typing import Iterable, Optional

from django.contrib.contenttypes.models import ContentType

from analytics.models import ContentViewEvent, ProductViewEvent
from analytics.tracking import build_viewer_key
from businesses.models import BusinessProfile, CustomerProfile
from chat.models import ConversationProductInterest
from content.models import Post, Reel
from social.models import Comment, Like, Save, Share

# How many of the newest rows of each signal are read.
SIGNAL_LIMIT = 300
# How many categories make up "similar to what he likes".
TOP_CATEGORIES = 3


@dataclass(frozen=True)
class InterestProfile:
    interested_business_ids: frozenset
    top_category_ids: tuple
    city: Optional[str]
    country: Optional[str]


def _business_ids_of_content(model, object_ids: Iterable[int]) -> list:
    ids = list(object_ids)
    if not ids:
        return []
    return list(
        model.objects.filter(pk__in=ids).values_list("business_id", flat=True)
    )


def _liked_like_business_ids(user) -> list:
    """Businesses behind the user's Like/Save/Share/Comment rows."""
    result = []
    for model in (Post, Reel):
        content_type = ContentType.objects.get_for_model(model)
        object_ids = []
        for signal in (Like, Save, Share, Comment):
            rows = signal.objects.filter(user=user, content_type=content_type)
            if signal is Comment:
                rows = rows.filter(is_hidden=False)
            object_ids.extend(
                rows.order_by("-created_at").values_list("object_id", flat=True)[
                    :SIGNAL_LIMIT
                ]
            )
        result.extend(_business_ids_of_content(model, set(object_ids)))
    return result


def build_interest_profile(
    user, *, followed_business_ids: Iterable[int], own_business_id: Optional[int]
) -> InterestProfile:
    followed = set(followed_business_ids)
    interested = list(_liked_like_business_ids(user))

    viewer_key = build_viewer_key(user=user, anon_id=None)
    interested.extend(
        ContentViewEvent.objects.filter(viewer_key=viewer_key)
        .order_by("-occurred_at")
        .values_list("business_id", flat=True)[:SIGNAL_LIMIT]
    )
    product_views = list(
        ProductViewEvent.objects.filter(viewer_key=viewer_key)
        .order_by("-occurred_at")
        .values_list("business_id", "product__category_id")[:SIGNAL_LIMIT]
    )
    interested.extend(business_id for business_id, _ in product_views)

    chat_interests = list(
        ConversationProductInterest.objects.filter(customer=user)
        .order_by("-last_opened_at")
        .values_list("business_id", "product__category_id")[:SIGNAL_LIMIT]
    )
    interested.extend(business_id for business_id, _ in chat_interests)

    interested_ids = {b for b in interested if b is not None}
    interested_ids -= followed
    if own_business_id is not None:
        interested_ids.discard(own_business_id)

    # Categories: from the businesses he follows or is interested in, plus
    # the categories of the products he viewed / chatted about.
    category_counter = Counter()
    for category_id in BusinessProfile.objects.filter(
        pk__in=followed | interested_ids, category_id__isnull=False
    ).values_list("category_id", flat=True):
        category_counter[category_id] += 1
    for _, category_id in product_views + chat_interests:
        if category_id is not None:
            category_counter[category_id] += 1
    top_categories = tuple(
        category_id
        for category_id, _ in sorted(
            category_counter.items(), key=lambda item: (-item[1], item[0])
        )[:TOP_CATEGORIES]
    )

    city = country = None
    profile = (
        BusinessProfile.objects.filter(user=user).values("city", "country").first()
        or CustomerProfile.objects.filter(user=user).values("city", "country").first()
    )
    if profile:
        city = profile["city"] or None
        country = profile["country"] or None

    return InterestProfile(
        interested_business_ids=frozenset(interested_ids),
        top_category_ids=top_categories,
        city=city,
        country=country,
    )


def top_category_ids_for_user(user) -> tuple:
    """The user's top categories (empty for anonymous users). Used by
    search to boost results in categories he cares about."""
    if user is None or not getattr(user, "is_authenticated", False):
        return ()
    from social.models import Follow

    followed = list(
        Follow.objects.filter(follower=user).values_list("business_id", flat=True)
    )
    own = (
        BusinessProfile.objects.filter(user=user).values_list("id", flat=True).first()
    )
    return build_interest_profile(
        user, followed_business_ids=followed, own_business_id=own
    ).top_category_ids
