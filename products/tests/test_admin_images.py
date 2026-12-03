"""IM1: the ProductImage inline in the Product admin."""

import pytest
from django.contrib.admin.sites import site
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory
from django.urls import reverse

from businesses.services import create_business_profile
from categories.models import Category
from monetization.storage_usage import get_used_bytes
from products.admin import ProductAdmin, ProductImageInline
from products.models import Product, ProductImage

pytestmark = pytest.mark.django_db

User = get_user_model()


def _staff():
    user = User.objects.create_user(
        username="im1-admin@example.com",
        email="im1-admin@example.com",
        password="testpass123",
        account_type="business",
    )
    user.is_staff = True
    user.is_superuser = True
    user.save()
    return user


def _product():
    owner = User.objects.create_user(
        username="im1-owner@example.com",
        email="im1-owner@example.com",
        password="testpass123",
        account_type="business",
    )
    business = create_business_profile(
        user=owner,
        business_name="IM1 Admin Trader",
        business_type="trader",
        country="EG",
        city="Ismailia",
    )
    return Product.objects.create(
        business=business,
        category=Category.objects.get_or_create(name="Fashion")[0],
        name="P",
        price="10.00",
        currency="EGP",
    )


def test_inline_is_registered_on_the_product_admin():
    assert ProductImageInline in ProductAdmin.inlines
    assert ProductImageInline in type(site._registry[Product]).inlines
    assert ProductImageInline.model is ProductImage
    assert ProductImageInline.fields == ("file", "position")
    assert ProductImageInline.extra == 0


def test_change_page_shows_the_images_inline(client):
    product = _product()
    client.force_login(_staff())

    response = client.get(reverse("admin:products_product_change", args=[product.pk]))

    assert response.status_code == 200
    prefixes = [fs.formset.prefix for fs in response.context["inline_admin_formsets"]]
    assert "images" in prefixes


def test_deleting_an_image_through_the_inline_is_a_soft_delete(
    django_capture_on_commit_callbacks,
):
    product = _product()
    image = ProductImage.objects.create(
        product=product, file=SimpleUploadedFile("a.png", b"x" * 50), position=0
    )
    assert get_used_bytes(product.business_id) == 50

    request = RequestFactory().get("/")
    request.user = _staff()
    formset_class = ProductImageInline(Product, site).get_formset(request, product)
    prefix = formset_class.get_default_prefix()
    formset = formset_class(
        {
            f"{prefix}-TOTAL_FORMS": "1",
            f"{prefix}-INITIAL_FORMS": "1",
            f"{prefix}-MIN_NUM_FORMS": "0",
            f"{prefix}-MAX_NUM_FORMS": "1000",
            f"{prefix}-0-id": str(image.pk),
            f"{prefix}-0-product": str(product.pk),
            f"{prefix}-0-position": "0",
            f"{prefix}-0-DELETE": "on",
        },
        instance=product,
    )
    assert formset.is_valid(), formset.errors
    with django_capture_on_commit_callbacks(execute=True):
        formset.save()

    stored = ProductImage.all_objects.get(pk=image.pk)
    assert stored.is_deleted is True  # the row is kept: soft delete
    assert not ProductImage.objects.filter(pk=image.pk).exists()
    assert get_used_bytes(product.business_id) == 0
