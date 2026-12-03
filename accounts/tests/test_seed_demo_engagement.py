"""SD4 - seed_demo --engagement."""

from datetime import timedelta
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from accounts import demo_engagement as engagement
from analytics.models import ContentViewEvent, ProductViewEvent
from analytics.tracking import reel_min_watch_ms
from categories.models import Category
from content.models import Post, Reel
from monetization.models import Plan
from social.models import Comment, Like, Save, Share
from social.views import CommentSerializer

# 4 x 8 so that (i + j) reaches 11 and at least one share exists.
TRADERS, CUSTOMERS = 4, 8


@pytest.fixture
def workdir(db, settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path / "media")
    if not Category.objects.filter(is_active=True).exists():
        Category.objects.create(name="SD4 category", slug="sd4-category")
    assert Plan.objects.filter(code="free").exists(), "No 'free' plan in the test DB."
    return tmp_path


def run(workdir, *flags, traders=TRADERS, customers=CUSTOMERS):
    out = StringIO()
    call_command(
        "seed_demo",
        "--traders",
        str(traders),
        "--customers",
        str(customers),
        "--password-file",
        str(workdir / "pw"),
        *flags,
        stdout=out,
    )
    return out.getvalue()


@pytest.fixture
def seeded(workdir):
    run(workdir, "--media", "--engagement", "--verify")
    return workdir


def row_counts():
    models = (Like, Comment, Save, Share, ContentViewEvent, ProductViewEvent)
    return {model.__name__: model.objects.count() for model in models}


def counters():
    return {
        (model.__name__, obj.pk): (obj.likes_count, obj.comments_count, obj.shares_count)
        for model in (Post, Reel)
        for obj in model.objects.all()
    }


@pytest.mark.django_db
def test_engagement_requires_media(tmp_path):
    with pytest.raises(CommandError, match="--media"):
        run(tmp_path, "--engagement")


def test_engagement_counters_equal_rows(seeded):
    for model in (Post, Reel):
        objects = list(model.objects.filter(business__user__username__startswith="demo_t"))
        assert len(objects) == TRADERS
        for obj in objects:
            for field, signal in engagement.COUNTERS:
                rows = signal.objects.filter(
                    content_type__model=model._meta.model_name, object_id=obj.pk
                ).count()
                assert getattr(obj, field) == rows
    assert sum(p.likes_count for p in Post.objects.all()) > 0
    assert sum(p.comments_count for p in Post.objects.all()) > 0
    assert sum(r.shares_count for r in Reel.objects.all()) > 0
    # Products have no counters; their engagement is saves and views.
    assert Save.objects.exists() and ProductViewEvent.objects.exists()


def test_engagement_matches_documented_formulas(seeded):
    pairs = [(i, j) for i in range(1, CUSTOMERS + 1) for j in range(1, TRADERS + 1)]
    trader_pairs = [(k, j) for k in range(1, TRADERS + 1) for j in range(1, TRADERS + 1)]
    likes = sum((i + j) % 3 == 0 for i, j in pairs)
    likes += sum((i + 2 * j) % 3 == 0 for i, j in pairs)
    likes += sum((k + j) % 5 == 0 and k != j for k, j in trader_pairs)
    expected = {
        "like": likes,
        "comment": sum((i + j) % 7 == 0 for i, j in pairs),
        "save": sum((i + j) % 5 == 0 for i, j in pairs),
        "share": sum((i + j) % 11 == 0 for i, j in pairs),
        "view": 3 * sum((i + j) % 2 == 0 for i, j in pairs),
    }
    assert engagement.expected_counts(TRADERS, CUSTOMERS)["totals"] == expected
    rows = row_counts()
    assert rows["Like"] == expected["like"]
    assert rows["Comment"] == expected["comment"]
    assert rows["Save"] == expected["save"]
    assert rows["Share"] == expected["share"]
    assert rows["ContentViewEvent"] + rows["ProductViewEvent"] == expected["view"]


def test_engagement_is_idempotent(seeded):
    before = (row_counts(), counters())
    results = engagement.seed_engagement(TRADERS, CUSTOMERS)
    assert all(created == 0 for created, _existing in results.values())
    assert (row_counts(), counters()) == before


def test_engagement_comments_have_author_names(seeded):
    request = Request(APIRequestFactory().get("/"))
    comments = list(Comment.objects.select_related("user"))
    assert comments
    for comment in comments:
        data = str(CommentSerializer(comment, context={"request": request}).data)
        assert comment.user.display_name.startswith("Demo Customer")
        assert comment.user.display_name in data or comment.user.username in data


def test_engagement_comments_show_author_names_in_the_api(seeded):
    from django.urls import reverse

    from core.tests.sweep_factories import client_for

    comments = list(Comment.objects.select_related("user", "content_type"))
    assert comments
    client = client_for()
    for comment in comments:
        response = client.get(
            reverse("comments:collection"),
            {
                "content_type": comment.content_type.model,
                "object_id": comment.object_id,
            },
        )
        assert response.status_code == 200
        items = {item["id"]: item for item in response.json()["results"]}
        shown = items[comment.pk]["user_public"]["display_name"]
        assert shown == comment.user.display_name
        assert shown.startswith("Demo Customer")


def test_engagement_timestamps_spread_over_30_days(seeded):
    stamps = [
        stamp
        for model in (Like, Comment, Save, Share)
        for stamp in model.objects.values_list("created_at", flat=True)
    ]
    for model in (ContentViewEvent, ProductViewEvent):
        stamps.extend(model.objects.values_list("occurred_at", flat=True))
    now = timezone.now()
    assert max(stamps) <= now
    assert min(stamps) >= now - timedelta(days=31)
    assert max(stamps) - min(stamps) >= timedelta(days=20)


def test_engagement_views_recorded(seeded):
    totals = engagement.expected_counts(TRADERS, CUSTOMERS)["targets"]
    for kind in engagement.TARGET_KINDS:
        want = sum(totals[(kind, j)]["view"] for j in range(1, TRADERS + 1))
        if kind == "product":
            assert ProductViewEvent.objects.count() == want
        else:
            assert ContentViewEvent.objects.filter(content_kind=kind).count() == want
    reels = ContentViewEvent.objects.filter(content_kind="reel")
    assert all(event.watch_ms >= reel_min_watch_ms() for event in reels)


def test_engagement_reset_removes_rows(seeded):
    run(seeded, "--reset", traders=0, customers=0)
    assert not any(row_counts().values())


def test_engagement_with_zero_actors_creates_nothing(db):
    for traders, customers in ((0, 5), (5, 0)):
        results = engagement.seed_engagement(traders, customers)
        assert all(pair == (0, 0) for pair in results.values())
        assert engagement.verify_engagement(traders, customers) == []
    assert not any(row_counts().values())
