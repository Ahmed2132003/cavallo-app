"""Part IM3: Post multi-image API tests.

ASSUMPTIONS (unverified, see MT-REPORT RISKS). If the first run fails on
setup rather than on an assertion, fix only `_make_business`, POSTS_URL or
`_body` below:
- the Post list/create route is /api/v1/posts/ and detail is /api/v1/posts/<id>/
- `create_user(<USERNAME_FIELD>=..., password=...)` and
  `BusinessProfile.objects.create(user=...)` are enough to build a business
- a business with no Subscription row passes HasActiveSubscription (same
  assumption as IM2's tests)
"""

import base64

from urllib.parse import urlparse

import pytest
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APIClient

from businesses.models import BusinessProfile
from content.models import Post, PostImage

POSTS_URL = "/api/v1/posts/"

# 1x1 PNG: passes libmagic sniffing in core.media.validate_upload.
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)


@pytest.fixture(autouse=True)
def _tmp_media(settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)


def _png(name="p.png"):
    return SimpleUploadedFile(name, PNG, content_type="image/png")


def _make_business(suffix):
    User = get_user_model()
    user = User.objects.create_user(
        **{User.USERNAME_FIELD: f"im3-{suffix}@example.com"}, password="pass12345"
    )
    business = BusinessProfile.objects.create(user=user)
    client = APIClient()
    client.force_authenticate(user=user)
    return business, client


def _body(response):
    body = response.json()
    if isinstance(body, dict) and "image" not in body:
        if isinstance(body.get("data"), dict):
            return body["data"]
    return body


def _create(client, n, **extra):
    data = {"caption": "c", "images": [_png(f"{i}.png") for i in range(n)], **extra}
    return client.post(POSTS_URL, data, format="multipart")


def _detail(post_id):
    return f"{POSTS_URL}{post_id}/"


@pytest.mark.django_db
def test_create_post_with_three_images():
    _, client = _make_business("create")
    response = _create(client, 3)
    assert response.status_code == 201, response.content
    body = _body(response)
    assert [i["position"] for i in body["images"]] == [0, 1, 2]
    assert urlparse(body["image"]).path == urlparse(body["images"][0]["url"]).path
    post = Post.objects.get(pk=body["id"])
    rows = list(PostImage.objects.filter(post=post).order_by("position"))
    assert len(rows) == 3
    # Cover is the same stored file as gallery position 0 (not a copy).
    assert post.image.name == rows[0].file.name


@pytest.mark.django_db
def test_update_post_adds_and_removes_images():
    _, client = _make_business("update")
    created = _body(_create(client, 3))
    ids = [i["id"] for i in created["images"]]
    response = client.patch(
        _detail(created["id"]),
        {"images": [_png("new.png")], "remove_image_ids": [ids[0]]},
        format="multipart",
    )
    assert response.status_code == 200, response.content
    body = _body(response)
    # Positions are not renumbered; the new file goes after the highest one.
    assert [i["position"] for i in body["images"]] == [1, 2, 3]
    assert ids[0] not in [i["id"] for i in body["images"]]
    # Removed first image: the next live image becomes the cover.
    assert urlparse(body["image"]).path == urlparse(body["images"][0]["url"]).path
    # An already deleted id is rejected.
    again = client.patch(
        _detail(created["id"]),
        {"remove_image_ids": [ids[0]]},
        format="multipart",
    )
    assert again.status_code == 400


@pytest.mark.django_db
def test_post_image_remove_rejects_foreign_id():
    _, client_a = _make_business("a")
    _, client_b = _make_business("b")
    post_a = _body(_create(client_a, 3))
    post_b = _body(_create(client_b, 3))
    before = [i["id"] for i in post_a["images"]]
    response = client_a.patch(
        _detail(post_a["id"]),
        {"remove_image_ids": [post_b["images"][0]["id"]]},
        format="multipart",
    )
    assert response.status_code == 400
    after = _body(client_a.get(_detail(post_a["id"])))
    assert [i["id"] for i in after["images"]] == before
    assert PostImage.objects.filter(post_id=post_b["id"]).count() == 3


@pytest.mark.django_db
def test_post_image_limit_rejects_more_than_ten():
    _, client = _make_business("limit")
    assert _create(client, 11).status_code == 400
    assert Post.objects.count() == 0
    created = _create(client, 10)
    assert created.status_code == 201, created.content
    post_id = _body(created)["id"]
    over = client.patch(
        _detail(post_id), {"images": [_png("x.png")]}, format="multipart"
    )
    assert over.status_code == 400
    assert PostImage.objects.filter(post_id=post_id).count() == 10


@pytest.mark.django_db
def test_post_legacy_image_without_gallery_remains_compatible():
    business, client = _make_business("legacy")
    post = Post.objects.create(
        business=business, caption="old", image="posts/legacy.png"
    )
    body = _body(client.get(_detail(post.pk)))
    assert urlparse(body["image"]).path.endswith("posts/legacy.png")
    assert body["images"] == []
    # A caption-only PATCH from an old app build leaves the cover alone.
    patched = client.patch(_detail(post.pk), {"caption": "new"}, format="json")
    assert patched.status_code == 200, patched.content
    body = _body(patched)
    assert body["caption"] == "new"
    assert urlparse(body["image"]).path.endswith("posts/legacy.png")
    assert body["images"] == []
    assert PostImage.objects.filter(post=post).count() == 0


@pytest.mark.django_db
def test_post_legacy_cover_adopted_when_images_added():
    business, client = _make_business("adopt")
    post = Post.objects.create(
        business=business, caption="old", image="posts/legacy.png"
    )
    response = client.patch(
        _detail(post.pk), {"images": [_png("n.png")]}, format="multipart"
    )
    assert response.status_code == 200, response.content
    body = _body(response)
    assert [i["position"] for i in body["images"]] == [0, 1]
    first = PostImage.objects.filter(post=post).order_by("position").first()
    assert first.file.name == "posts/legacy.png"
    assert urlparse(body["image"]).path.endswith("posts/legacy.png")


@pytest.mark.django_db
def test_post_remove_all_images_clears_cover():
    _, client = _make_business("clear")
    created = _body(_create(client, 2))
    response = client.patch(
        _detail(created["id"]),
        {"remove_image_ids": [i["id"] for i in created["images"]]},
        format="multipart",
    )
    assert response.status_code == 200, response.content
    body = _body(response)
    assert body["images"] == []
    assert not body["image"]
    assert not Post.objects.get(pk=created["id"]).image
