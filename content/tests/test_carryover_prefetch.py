"""Part IM3B2: saved-list and feed prefetch of the image galleries.

ASSUMPTIONS (unverified, same as the IM3A/IM3B tests): the `business` fixture
(`create_user` + `BusinessProfile.objects.create(user=...)`); the saved-list
route is /api/v1/saves/me/; `Save(user, content_type, object_id)` is enough
to create a Save; a business with no Subscription row is not "locked" for
`exclude_locked_businesses`. If the first run fails in setup, fix only those.
"""

import pytest
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from businesses.models import BusinessProfile
from content.models import Post, PostImage
from content.serializers import _post_gallery
from feed.services import fetch_backfill_tier
from moderation.models import Moderatable
from social.models import Save

pytestmark = pytest.mark.django_db

SAVES_URL = "/api/v1/saves/me/"


@pytest.fixture
def business():
    User = get_user_model()
    user = User.objects.create_user(
        **{User.USERNAME_FIELD: "im3b2@example.com"}, password="pass12345"
    )
    return BusinessProfile.objects.create(user=user)


def _post(business, caption):
    post = Post.objects.create(
        business=business, caption=caption, image="posts/im3b2-0.png"
    )
    for i in range(2):
        PostImage.objects.create(post=post, file=f"posts/im3b2-{i}.png", position=i)
    return post


def _save(user, post):
    return Save.objects.create(
        user=user,
        content_type=ContentType.objects.get_for_model(Post),
        object_id=post.pk,
    )


def _get_saves(user):
    client = APIClient()
    client.force_authenticate(user=user)
    with CaptureQueriesContext(connection) as ctx:
        response = client.get(SAVES_URL)
    assert response.status_code == 200, response.content
    return response, len(ctx)


def test_saved_list_images_cost_no_query_per_row(business):
    _save(business.user, _post(business, "c0"))
    _get_saves(business.user)  # warm-up: first call fills the ContentType cache (one extra query)
    one, queries_one = _get_saves(business.user)
    for n in (1, 2):
        _save(business.user, _post(business, f"c{n}"))
    three, queries_three = _get_saves(business.user)
    assert one.content.count(b'"images"') == 1
    assert three.content.count(b'"images"') == 3
    assert queries_three == queries_one


def test_saved_list_still_resolves_soft_deleted_target(business):
    # Same behaviour as before the prefetch: GenericForeignKey uses the
    # base manager, so a soft-deleted target still yields a preview.
    post = _post(business, "gone")
    _save(business.user, post)
    post.delete()
    response, _ = _get_saves(business.user)
    assert response.content.count(b'"preview_text"') == 1


def test_backfill_tier_posts_have_prefetched_gallery(
    business, django_assert_num_queries
):
    for n in range(3):
        post = _post(business, f"c{n}")
        Post.objects.filter(pk=post.pk).update(status=Moderatable.Status.PUBLISHED)
    entries = fetch_backfill_tier([], after=None, limit=10)
    posts = [entry.obj for entry in entries if isinstance(entry.obj, Post)]
    assert len(posts) == 3
    with django_assert_num_queries(0):
        for post in posts:
            assert len(_post_gallery(post, {})) == 2
