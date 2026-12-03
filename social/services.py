"""
Service-layer functions for the social app.

Part P-055 introduces the first function here:
`check_and_hide_if_threshold_exceeded` — the auto-hide seam for
Comment. It is a PURE service function: it does not know how
`reports_count` gets incremented. Part P-057 (Report) is the real
caller — it must increment `Comment.reports_count` (via
`.filter(pk=...).update(reports_count=F("reports_count") + 1)`) and
then call this function, rather than re-implementing the threshold
logic. Same seam pattern as P-038 consuming P-037's services.
"""

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from .models import Comment, Follow, Like, Share

# PLACEHOLDER pending real-world tuning: the number of reports at which
# a Comment is auto-hidden. Deliberately a module-level constant (read
# at call time, so it can be monkeypatched in tests and later moved to
# settings/env without changing the function), matching the P-039
# SLA-threshold precedent. Do not treat 5 as a product-confirmed value.
COMMENT_AUTO_HIDE_THRESHOLD = 5


def check_and_hide_if_threshold_exceeded(comment: Comment) -> bool:
    """
    Auto-hide `comment` if its persisted `reports_count` has reached
    COMMENT_AUTO_HIDE_THRESHOLD.

    Returns True ONLY if THIS call is the one that hid the comment
    (so a caller such as P-057 can tell whether this report was the
    trigger). Returns False if the comment is below the threshold OR
    was already hidden.

    Implementation note (deliberate): this is a single conditional
    UPDATE against the database, not "read comment.reports_count then
    save()". The DB row is the source of truth (P-057 increments it
    with F(), which never touches the caller's in-memory instance),
    and the `is_hidden=False` condition makes concurrent callers safe:
    exactly one of them gets True.

    On success the passed-in instance's `is_hidden` is updated in
    memory too, so the caller sees the new state without a refresh.
    """
    updated = Comment.objects.filter(
        pk=comment.pk,
        is_hidden=False,
        reports_count__gte=COMMENT_AUTO_HIDE_THRESHOLD,
    ).update(is_hidden=True, updated_at=timezone.now())

    if updated:
        comment.is_hidden = True
        return True
    return False


def invalidate_home_feed_cache(user_id):
    """
    Drop the cached first home-feed page of `user_id` (Part P-094, F-5).
    Following or unfollowing changes that user's feed immediately, so the
    90 s page cache must not survive it. Moved here from social/views.py
    so that every caller of `follow_business` gets the same invalidation.
    Imported lazily: feed.views pulls in feed.services -> social.models.
    """
    from django.core.cache import cache

    from feed.views import _feed_home_cache_key

    cache.delete(_feed_home_cache_key(user_id))


def follow_business(user, business) -> bool:
    """
    Make `user` follow `business` (a BusinessProfile). Idempotent.

    This is THE follow logic, moved out of FollowToggleView.post (P-052,
    P-079, P-094) without any behaviour change, so the API view and the
    seed_demo command (SD3) share one code path:

    - Follow row via get_or_create (unique_together makes it race-safe).
    - Only when the row is genuinely new: atomic F() increments of
      BusinessProfile.follower_count and User.following_count, inside one
      transaction.atomic() together with the row creation.
    - After that transaction: a "new_follower" notification to the
      business owner, only for a genuinely new follow and never when the
      user follows their own business.
    - The follower's cached home feed page is always invalidated.

    Returns True ONLY if this call created the Follow row, False if the
    relationship already existed (nothing was changed or notified).

    Self-follow is NOT blocked here (the view never blocked it either);
    callers that must avoid it (seed_demo) skip it themselves.

    Dependencies are imported lazily so that importing social.services
    never pulls in notifications or businesses at import time.
    """
    from businesses.models import BusinessProfile
    from notifications.tasks import enqueue_notification

    User = get_user_model()

    with transaction.atomic():
        _follow, created = Follow.objects.get_or_create(
            follower=user, business=business
        )
        if created:
            BusinessProfile.objects.filter(pk=business.pk).update(
                follower_count=F("follower_count") + 1
            )
            User.objects.filter(pk=user.pk).update(
                following_count=F("following_count") + 1
            )

    if created and business.user_id != user.id:
        enqueue_notification(
            recipient_id=business.user_id,
            notification_type="new_follower",
            title="New follower",
            body="Someone started following your business.",
            deep_link_type="business_profile",
            target_id=business.pk,
            params={},
        )

    invalidate_home_feed_cache(user.id)
    return created


def like_object(user, obj) -> bool:
    """
    Make `user` like `obj` (a Post or Reel). Idempotent.

    The create path of LikeToggleView.post (P-053), moved here unchanged so
    the API and seed_demo (SD4) share it: get_or_create plus an atomic F()
    increment of `likes_count`, only for a genuinely new row.

    The caller validates that `obj` is a likeable type. Returns True ONLY
    if this call created the Like row.
    """
    content_type = ContentType.objects.get_for_model(obj.__class__)
    with transaction.atomic():
        _like, created = Like.objects.get_or_create(
            user=user, content_type=content_type, object_id=obj.pk
        )
        if created:
            obj.__class__.objects.filter(pk=obj.pk).update(
                likes_count=F("likes_count") + 1
            )
    return created


def add_comment(user, obj, text) -> Comment:
    """
    Create a comment by `user` on `obj` (a published Post or Reel).

    The create path of CommentCreateView.post (P-055, P-079), moved here
    unchanged: insert plus atomic `comments_count` increment in one
    transaction, then a "comment_on_content" notification to the content
    owner (never for a comment on your own content).

    The caller validates the target and the text. NOT idempotent.
    """
    from notifications.tasks import enqueue_notification

    model = obj.__class__
    content_type = ContentType.objects.get_for_model(model)
    with transaction.atomic():
        comment = Comment.objects.create(
            user=user,
            content_type=content_type,
            object_id=obj.pk,
            text=text,
        )
        model.objects.filter(pk=obj.pk).update(
            comments_count=F("comments_count") + 1
        )

    try:
        owner_id = obj.business.user_id
    except Exception:
        owner_id = None
    if owner_id is not None and owner_id != user.id:
        enqueue_notification(
            recipient_id=owner_id,
            notification_type="comment_on_content",
            title="New comment",
            body=text[:100],
            deep_link_type={"post": "post_detail", "reel": "reel_detail"}[
                content_type.model
            ],
            target_id=obj.pk,
            params={"text": text[:100]},
        )
    return comment


def share_object(user, obj) -> Share:
    """
    Record one share of `obj` (a published Post or Reel) by `user`.

    The create path of ShareCreateView.post (P-056), moved here unchanged.
    DELIBERATELY NON-IDEMPOTENT: every call creates a new Share row and
    increments `shares_count` by exactly 1, atomically.
    """
    content_type = ContentType.objects.get_for_model(obj.__class__)
    with transaction.atomic():
        share = Share.objects.create(
            user=user, content_type=content_type, object_id=obj.pk
        )
        obj.__class__.objects.filter(pk=obj.pk).update(
            shares_count=F("shares_count") + 1
        )
    return share
