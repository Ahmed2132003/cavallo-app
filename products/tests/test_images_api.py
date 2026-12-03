"""API tests for Part IM2: product multi-image read/write."""

from io import BytesIO
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test.utils import CaptureQueriesContext
from PIL import Image
from rest_framework.test import APIClient

from products.models import Product, ProductImage
from products.tests.test_api import (
    PRODUCT_LIST_CREATE_URL,
    PRODUCT_PUBLIC_LIST_URL,
    _make_business_profile,
    _make_category,
    _make_product,
    _product_detail_url,
    _valid_product_payload,
)

pytestmark = pytest.mark.django_db


def _png(name="a.png", pad=0):
    buffer = BytesIO()
    Image.new("RGB", (4, 4), "red").save(buffer, format="PNG")
    return SimpleUploadedFile(
        name, buffer.getvalue() + b"\0" * pad, content_type="image/png"
    )


def _pngs(count):
    return [_png(f"img{i}.png") for i in range(count)]


@pytest.fixture
def business():
    return _make_business_profile("im2-owner@example.com")


@pytest.fixture
def client(business):
    api = APIClient()
    api.force_authenticate(user=business.user)
    return api


def _create(client, **files):
    payload = _valid_product_payload(_make_category("IM2").id)
    payload.update(files)
    return client.post(PRODUCT_LIST_CREATE_URL, payload, format="multipart")


def test_create_with_three_images(client):
    response = _create(client, images=_pngs(3))

    assert response.status_code == 201, response.data
    images = response.data["images"]
    assert [item["position"] for item in images] == [0, 1, 2]
    assert urlparse(response.data["image"]).path == urlparse(images[0]["url"]).path
    product = Product.objects.get(pk=response.data["id"])
    assert product.image.name == ProductImage.objects.get(pk=images[0]["id"]).file.name
    assert product.is_active is True


def test_legacy_single_image_request_still_works(client):
    response = _create(client, image=_png())

    assert response.status_code == 201, response.data
    assert len(response.data["images"]) == 1
    assert (
        urlparse(response.data["image"]).path
        == urlparse(response.data["images"][0]["url"]).path
    )


def test_eleven_images_rejected(client):
    response = _create(client, images=_pngs(11))

    assert response.status_code == 400
    assert Product.objects.count() == 0


def test_ten_images_accepted_and_total_limit_enforced(client):
    response = _create(client, images=_pngs(10))
    assert response.status_code == 201, response.data
    assert len(response.data["images"]) == 10

    extra = client.patch(
        _product_detail_url(response.data["id"]),
        {"images": [_png()]},
        format="multipart",
    )
    assert extra.status_code == 400


@pytest.mark.parametrize(
    "bad",
    [
        lambda: _png(pad=5 * 1024 * 1024),
        lambda: SimpleUploadedFile("x.png", b"not an image", content_type="image/png"),
    ],
)
def test_invalid_file_rejected(client, bad):
    response = _create(client, images=[_png(), bad()])

    assert response.status_code == 400
    assert Product.objects.count() == 0


def test_quota_counts_all_files_together(client, monkeypatch):
    one = _png().size
    monkeypatch.setattr(
        "monetization.quota.get_subscription",
        lambda business: SimpleNamespace(quota_bytes=one * 2),
    )

    response = _create(client, images=_pngs(3))

    assert response.status_code == 403
    error = response.data["error"]
    assert error["code"] == "STORAGE_QUOTA_EXCEEDED"
    assert Product.objects.count() == 0
    assert ProductImage.objects.count() == 0


def test_update_removes_and_appends(client):
    created = _create(client, images=_pngs(3)).data
    first, second, third = [item["id"] for item in created["images"]]

    response = client.patch(
        _product_detail_url(created["id"]),
        {"images": [_png("new.png")], "remove_image_ids": [first]},
        format="multipart",
    )

    assert response.status_code == 200, response.data
    images = response.data["images"]
    assert [item["id"] for item in images][:2] == [second, third]
    assert [item["position"] for item in images] == [1, 2, 3]
    assert urlparse(response.data["image"]).path == urlparse(images[0]["url"]).path


def test_remove_all_images_clears_cover(client):
    created = _create(client, images=_pngs(2)).data

    response = client.patch(
        _product_detail_url(created["id"]),
        {"remove_image_ids": [item["id"] for item in created["images"]]},
        format="json",
    )

    assert response.status_code == 200, response.data
    assert response.data["images"] == []
    assert not Product.objects.get(pk=created["id"]).image


def test_replacing_legacy_image_keeps_one_image(client):
    created = _create(client, image=_png()).data

    response = client.patch(
        _product_detail_url(created["id"]),
        {"image": _png("other.png")},
        format="multipart",
    )

    assert response.status_code == 200, response.data
    assert len(response.data["images"]) == 1
    assert response.data["images"][0]["id"] != created["images"][0]["id"]


def test_cannot_remove_another_products_image(client, business):
    mine = _create(client, images=_pngs(1)).data
    other = _make_product(business=business, category=_make_category("IM2-other"))
    foreign = ProductImage.objects.create(product=other, file=_png(), position=0)

    response = client.patch(
        _product_detail_url(mine["id"]),
        {"remove_image_ids": [foreign.id]},
        format="json",
    )

    assert response.status_code == 400
    assert ProductImage.objects.filter(pk=foreign.pk, is_deleted=False).exists()


def test_public_list_queries_do_not_grow_with_images(client, business):
    category = _make_category("IM2-list")
    products = [_make_product(business=business, category=category) for _ in range(3)]

    def count():
        with CaptureQueriesContext(connection) as context:
            response = APIClient().get(PRODUCT_PUBLIC_LIST_URL)
        assert response.status_code == 200
        return len(context.captured_queries)

    for product in products:
        ProductImage.objects.create(product=product, file=_png(), position=0)
    baseline = count()
    for product in products:
        for position in range(1, 4):
            ProductImage.objects.create(product=product, file=_png(), position=position)

    assert count() == baseline
