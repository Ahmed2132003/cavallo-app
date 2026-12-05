"""
SD4 - deterministic demo engagement for `seed_demo --engagement`.

FORMULAS (SD6 reads these)
Customers i = 1..N (demo_c001..), traders j = 1..M (demo_t001..).
Targets: each trader's demo post, reel and product (accounts/demo_media.py).

    like     customer i -> post j      when (i + j) % 3 == 0
    like     customer i -> reel j      when (i + 2*j) % 3 == 0
    like     trader k   -> post j      when (k + j) % 5 == 0 and k != j
    comment  customer i -> post j      when (i + j) % 7 == 0
             text list: ARABIC when (i + j) % 2 == 0, else ENGLISH;
             index in the list: ((i + j) // 7) % len(list)
    save     customer i -> product j   when (i + j) % 5 == 0
    share    customer i -> reel j      when (i + j) % 11 == 0
    view     customer i -> post j, reel j and product j   when (i + j) % 2 == 0

Products are not likeable, commentable or shareable and have no counter
fields. If N == 0 or M == 0 nothing is created.

TIMESTAMPS (a = actor index i or k, j = trader index)
    offset_days = (a*7 + j*3) % 30, hour = (a + j) % 24 (UTC),
    minute: like 5, comment 15, save 25, share 35, view 45.
    stamp = today 00:00 UTC - offset_days + hour:minute; a stamp that would
    be in the future moves back one more day. Applied only to new rows.

Counters are never written here: likes, comments and shares go through
social.services, views through analytics.tracking.record_view_event. No
interest table is written: feed/interest.py derives interest from the Like,
Save, Share, Comment and view rows created here.
"""

import uuid
from datetime import timedelta
from datetime import timezone as dt_timezone

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.management.base import CommandError
from django.utils import timezone

from analytics import constants as C
from analytics.models import ContentViewEvent, ProductViewEvent
from analytics.tracking import record_view_event, reel_min_watch_ms
from businesses.models import BusinessProfile
from content.models import Post, Reel
from products.models import Product
from social.models import Comment, Like, Save, Share
from social.services import add_comment, like_object, share_object

User = get_user_model()

ACTIONS = ("like", "comment", "save", "share", "view")
TARGET_KINDS = ("post", "reel", "product")
MINUTES = {"like": 5, "comment": 15, "save": 25, "share": 35, "view": 45}
VIEW_TARGETS = {"post": C.TARGET_POST, "reel": C.TARGET_REEL, "product": C.TARGET_PRODUCT}
COUNTERS = (("likes_count", Like), ("comments_count", Comment), ("shares_count", Share))

ARABIC_COMMENTS = ("منتج ممتاز", "السعر كام؟", "شغل جميل جدا", "متاح للشحن؟")
ENGLISH_COMMENTS = ("Great product", "What is the price?", "Nice work", "Do you ship?")


def planned_actions(traders, customers):
    """Yield (action, target_kind, actor_kind, actor_index, trader_index)."""
    if traders <= 0 or customers <= 0:
        return
    for j in range(1, traders + 1):
        for i in range(1, customers + 1):
            total = i + j
            if total % 3 == 0:
                yield "like", "post", "c", i, j
            if (i + 2 * j) % 3 == 0:
                yield "like", "reel", "c", i, j
            if total % 7 == 0:
                yield "comment", "post", "c", i, j
            if total % 5 == 0:
                yield "save", "product", "c", i, j
            if total % 11 == 0:
                yield "share", "reel", "c", i, j
            if total % 2 == 0:
                for kind in TARGET_KINDS:
                    yield "view", kind, "c", i, j
        for k in range(1, traders + 1):
            if (k + j) % 5 == 0 and k != j:
                yield "like", "post", "t", k, j


def comment_text(i, j):
    texts = ARABIC_COMMENTS if (i + j) % 2 == 0 else ENGLISH_COMMENTS
    return texts[((i + j) // 7) % len(texts)]


def expected_counts(traders, customers):
    """
    Numbers implied by the formulas:
    {"totals": {action: n}, "targets": {(kind, trader_index): {action: n}}}
    """
    totals = dict.fromkeys(ACTIONS, 0)
    targets = {
        (kind, j): dict.fromkeys(ACTIONS, 0)
        for j in range(1, traders + 1)
        for kind in TARGET_KINDS
    }
    for action, kind, _actor_kind, _a, j in planned_actions(traders, customers):
        totals[action] += 1
        targets[(kind, j)][action] += 1
    return {"totals": totals, "targets": targets}


def engagement_timestamp(action, a, j, now):
    today = now.astimezone(dt_timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    stamp = today - timedelta(days=(a * 7 + j * 3) % 30)
    stamp += timedelta(hours=(a + j) % 24, minutes=MINUTES[action])
    return stamp if stamp <= now else stamp - timedelta(days=1)


def view_event_id(kind, i, j):
    return uuid.uuid5(uuid.NAMESPACE_URL, f"seed_demo:view:{kind}:c{i}:t{j}")


def _actors(traders, customers):
    """{("t"|"c", index): User}"""
    from accounts.management.commands.seed_demo import demo_username

    names = {("t", i): demo_username("t", i) for i in range(1, traders + 1)}
    names.update({("c", i): demo_username("c", i) for i in range(1, customers + 1)})
    users = {u.username: u for u in User.objects.filter(username__in=names.values())}
    missing = sorted(set(names.values()) - set(users))
    if missing:
        raise CommandError(f"Demo users missing: {', '.join(missing[:5])}")
    return {key: users[name] for key, name in names.items()}


def _targets(traders, actors):
    """{(kind, trader_index): object}"""
    result = {}
    for j in range(1, traders + 1):
        user = actors[("t", j)]
        profile = BusinessProfile.objects.filter(user=user).first()
        if profile is None:
            raise CommandError(f"{user.username}: no business profile.")
        found = {
            "post": Post.published_objects.filter(business=profile).order_by("pk").first(),
            "reel": Reel.published_objects.filter(business=profile).order_by("pk").first(),
            "product": Product.objects.filter(business=profile, is_active=True)
            .order_by("pk")
            .first(),
        }
        for kind, obj in found.items():
            if obj is None:
                raise CommandError(f"{user.username}: no published demo {kind} (--media).")
            result[(kind, j)] = obj
    return result


def _apply(action, kind, user, obj, a, j, stamp):
    """Create one planned row. Returns False if it already existed."""
    if action == "view":
        data = {
            "target_type": VIEW_TARGETS[kind],
            "target_id": obj.pk,
            "event_id": view_event_id(kind, a, j),
            "occurred_at": stamp,
        }
        if kind == "reel":
            data["watch_ms"] = reel_min_watch_ms() + 1000 * (1 + (a + j) % 5)
        status, body = record_view_event(user=user, data=data)
        if body.get("status") not in ("recorded", "duplicate"):
            raise CommandError(f"View of {kind} {obj.pk} not recorded: {body}")
        return status == 201

    row = {
        "user": user,
        "content_type": ContentType.objects.get_for_model(obj.__class__),
        "object_id": obj.pk,
    }
    if action == "like":
        if not like_object(user, obj):
            return False
        rows = Like.objects.filter(**row)
    elif action == "save":
        _save, created = Save.objects.get_or_create(**row)
        if not created:
            return False
        rows = Save.objects.filter(**row)
    elif action == "comment":
        text = comment_text(a, j)
        if Comment.objects.filter(text=text, **row).exists():
            return False
        rows = Comment.objects.filter(pk=add_comment(user, obj, text).pk)
    else:  # share: the service is non-idempotent, so the seeder checks first.
        if Share.objects.filter(**row).exists():
            return False
        rows = Share.objects.filter(pk=share_object(user, obj).pk)
    rows.update(created_at=stamp, updated_at=stamp)
    return True


def seed_engagement(traders, customers):
    """Idempotent. Returns {action: (created, already_present)}."""
    result = {action: [0, 0] for action in ACTIONS}
    if traders > 0 and customers > 0:
        actors = _actors(traders, customers)
        targets = _targets(traders, actors)
        now = timezone.now()
        for action, kind, actor_kind, a, j in planned_actions(traders, customers):
            created = _apply(
                action,
                kind,
                actors[(actor_kind, a)],
                targets[(kind, j)],
                a,
                j,
                engagement_timestamp(action, a, j, now),
            )
            result[action][0 if created else 1] += 1
    return {action: tuple(pair) for action, pair in result.items()}


def _mentions(value, names):
    """True if any string anywhere in the serialized data is one of `names`."""
    if isinstance(value, dict):
        return any(_mentions(v, names) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_mentions(v, names) for v in value)
    return isinstance(value, str) and value in names


def verify_engagement(traders, customers):
    """Return a list of problem strings (empty list = everything is fine)."""
    if traders <= 0 or customers <= 0:
        return []
    from rest_framework.request import Request
    from rest_framework.test import APIRequestFactory

    from social.views import CommentSerializer

    actors = _actors(traders, customers)
    targets = _targets(traders, actors)
    expected = expected_counts(traders, customers)["targets"]
    customer_users = [actors[("c", i)] for i in range(1, customers + 1)]
    request = Request(APIRequestFactory().get("/", HTTP_HOST="localhost"))
    problems = []

    for (kind, j), obj in targets.items():
        label = f"{actors[('t', j)].username} {kind}"
        on_target = {
            "content_type": ContentType.objects.get_for_model(obj.__class__),
            "object_id": obj.pk,
        }
        if kind != "product":
            fresh = obj.__class__.objects.get(pk=obj.pk)
            for field, model in COUNTERS:
                rows = model.objects.filter(**on_target).count()
                if getattr(fresh, field) != rows:
                    problems.append(f"{label}: {field} {getattr(fresh, field)} != {rows} rows")

        event_ids = [view_event_id(kind, i, j) for i in range(1, customers + 1)]
        if kind == "product":
            views = ProductViewEvent.objects.filter(product=obj, event_id__in=event_ids)
        else:
            views = ContentViewEvent.objects.filter(
                content_kind=VIEW_TARGETS[kind], object_id=obj.pk, event_id__in=event_ids
            )
        comments = Comment.objects.filter(
            user__in=customer_users,
            text__in=ARABIC_COMMENTS + ENGLISH_COMMENTS,
            **on_target,
        )
        actual = {
            "like": Like.objects.filter(user__in=list(actors.values()), **on_target).count(),
            "comment": comments.count(),
            "save": Save.objects.filter(user__in=customer_users, **on_target).count(),
            "share": Share.objects.filter(user__in=customer_users, **on_target).count(),
            "view": views.count(),
        }
        for action in ACTIONS:
            want = expected[(kind, j)][action]
            if actual[action] != want:
                problems.append(f"{label}: {action} rows {actual[action]} != expected {want}")

        for comment in comments.select_related("user"):
            names = {comment.user.display_name, comment.user.username} - {"", None}
            data = CommentSerializer(comment, context={"request": request}).data
            if not _mentions(data, names):
                problems.append(f"{label}: comment {comment.pk} has no author name")
    return problems


def reset_engagement():
    """
    Run BEFORE seed_demo's reset_demo. View events PROTECT the business and
    product rows, and generic-FK rows do not cascade with their target.
    Returns the number of rows deleted.
    """
    from accounts.management.commands.seed_demo import DEMO_USERNAME_REGEX, EMAIL_DOMAIN

    user_ids = list(
        User.objects.filter(
            username__regex=DEMO_USERNAME_REGEX, email__iendswith=f"@{EMAIL_DOMAIN}"
        ).values_list("pk", flat=True)
    )
    business_ids = list(
        BusinessProfile._base_manager.filter(user_id__in=user_ids).values_list(
            "pk", flat=True
        )
    )
    deleted = 0
    for model in (ContentViewEvent, ProductViewEvent):
        deleted += model.objects.filter(business_id__in=business_ids).delete()[0]
    for model in (Post, Reel, Product):
        content_type = ContentType.objects.get_for_model(model)
        object_ids = list(
            model._base_manager.filter(business_id__in=business_ids).values_list(
                "pk", flat=True
            )
        )
        for signal in (Like, Save, Comment, Share):
            deleted += signal._base_manager.filter(
                content_type=content_type, object_id__in=object_ids
            ).delete()[0]
    return deleted
