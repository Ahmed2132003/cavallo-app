"""Part IM3B: previews keep their old keys and add `images`.

ASSUMPTION (unverified, same as IM3A's tests): `create_user(<USERNAME_FIELD>=...)`
plus `BusinessProfile.objects.create(user=...)` is enough to build a business.
If the first run fails in the `business` fixture, fix only that fixture.
No real files are written: gallery rows use plain stored names.
"""

from types import SimpleNamespace
from urllib.parse import urlparse

import pytest
from django.contrib.auth import get_user_model

from businesses.models import BusinessProfile
from content.models import Post, PostImage, Reel
from content.serializers import _post_gallery
from feed.cursor import CONTENT_TYPE_POST
from feed.serializers import FeedItemSerializer
from feed.services import FeedEntry, _with_post_images
from search.cursor import CONTENT_TYPE_POST as SEARCH_CONTENT_TYPE_POST
from search.serializers import SearchResultSerializer
from search.services import SearchResult
from social.serializers import _preview_for

pytestmark = pytest.mark.django_db


@pytest.fixture
def business():
    User = get_user_model()
    user = User.objects.create_user(
        **{User.USERNAME_FIELD: "im3b@example.com"}, password="pass12345"
    )
    return BusinessProfile.objects.create(user=user)


def _post(business, n_images, caption="cap"):
    post = Post.objects.create(
        business=business,
        caption=caption,
        image="posts/im3b-0.png" if n_images else None,
    )
    for i in range(n_images):
        PostImage.objects.create(post=post, file=f"posts/im3b-{i}.png", position=i)
    return post


def test_preview_for_post_keeps_old_keys_and_adds_images(business):
    post = _post(business, 3)
    preview = _preview_for(post)
    assert preview["preview_text"] == "cap"
    assert urlparse(preview["preview_image_url"]).path.endswith("posts/im3b-0.png")
    assert [i["position"] for i in preview["images"]] == [0, 1, 2]
    assert urlparse(preview["images"][1]["url"]).path.endswith("posts/im3b-1.png")
    assert set(preview["images"][0]) == {"id", "url", "position"}


def test_preview_for_legacy_post_without_gallery(business):
    post = Post.objects.create(
        business=business, caption="old", image="posts/legacy.png"
    )
    preview = _preview_for(post)
    assert urlparse(preview["preview_image_url"]).path.endswith("posts/legacy.png")
    assert preview["images"] == []


def test_preview_for_post_skips_soft_deleted_images(business):
    post = _post(business, 2)
    PostImage.objects.get(post=post, position=0).delete()
    preview = _preview_for(Post.objects.get(pk=post.pk))
    assert [i["position"] for i in preview["images"]] == [1]


def test_preview_for_reel_is_unchanged(business):
    reel = Reel.objects.create(
        business=business, caption="r", video="reels/videos/x.mp4"
    )
    preview = _preview_for(reel)
    assert "images" not in preview
    assert set(preview) == {"preview_text", "preview_image_url"}


def test_preview_for_product_adds_images():
    # Stand-in object: avoids Product's unknown required fields. It checks
    # only the preview shape (needs `file`, `position`, `is_deleted` on rows).
    def row(i, deleted=False):
        return SimpleNamespace(
            id=i,
            file=SimpleNamespace(url=f"/media/p{i}.png"),
            position=i,
            is_deleted=deleted,
        )

    product = SimpleNamespace(
        name="Bag",
        image=SimpleNamespace(url="/media/p0.png"),
        images=SimpleNamespace(all=lambda: [row(2), row(0), row(1, deleted=True)]),
    )
    preview = _preview_for(product)
    assert preview["preview_text"] == "Bag"
    assert preview["preview_image_url"] == "/media/p0.png"
    assert [i["position"] for i in preview["images"]] == [0, 2]


def test_feed_item_serializer_keeps_image_and_adds_images(business):
    post = _post(business, 2)
    data = FeedItemSerializer(
        FeedEntry(content_type=CONTENT_TYPE_POST, obj=post)
    ).data
    assert data["content_type"] == CONTENT_TYPE_POST
    assert urlparse(data["image"]).path.endswith("posts/im3b-0.png")
    assert len(data["images"]) == 2


def test_search_result_serializer_keeps_image_and_adds_images(business):
    post = _post(business, 2)
    result = SearchResult(
        content_type=SEARCH_CONTENT_TYPE_POST,
        obj=post,
        is_featured=False,
        secondary=post.created_at,
    )
    data = SearchResultSerializer(result).data
    assert data["result_type"] == SEARCH_CONTENT_TYPE_POST
    assert urlparse(data["image"]).path.endswith("posts/im3b-0.png")
    assert len(data["images"]) == 2


def test_feed_post_queryset_prefetches_gallery(business, django_assert_num_queries):
    for n in range(3):
        _post(business, 2, caption=f"c{n}")
    posts = list(_with_post_images(Post, Post.objects.select_related("business")))
    assert len(posts) == 3
    with django_assert_num_queries(0):
        for post in posts:
            assert len(_post_gallery(post, {})) == 2


def test_feed_reel_queryset_is_left_unchanged(business):
    Reel.objects.create(business=business, caption="r", video="reels/videos/x.mp4")
    assert len(list(_with_post_images(Reel, Reel.objects.all()))) == 1
