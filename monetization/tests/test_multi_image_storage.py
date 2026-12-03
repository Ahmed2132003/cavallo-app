"""IM1: ProductImage / PostImage models and their storage accounting."""

import pytest
from django.contrib.auth import get_user_model
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction

from businesses.services import create_business_profile
from categories.models import Category
from content.models import Post, PostImage
from core.exceptions import StorageQuotaExceeded
from monetization.models import StoredFile, Subscription
from monetization.quota import ensure_quota_available
from monetization.storage_usage import get_used_bytes, recompute_used_bytes
from monetization.tests.helpers import give_subscription
from products.models import Product, ProductImage

User = get_user_model()
pytestmark = pytest.mark.django_db


def _business(suffix="a"):
    email = f"im1-{suffix}@example.com"
    user = User.objects.create_user(
        username=email, email=email, password="testpass123", account_type="business"
    )
    return create_business_profile(
        user=user,
        business_name=f"IM1 Trader {suffix}",
        business_type="trader",
        country="EG",
        city="Ismailia",
    )


def _file(name, size):
    return SimpleUploadedFile(name, b"x" * size)


def _product(business, cover=None):
    category = Category.objects.get_or_create(name="Fashion")[0]
    return Product.objects.create(
        business=business,
        category=category,
        name="P",
        price="10.00",
        currency="EGP",
        image=_file("cover.png", cover) if cover else None,
    )


def _post(business, cover=None):
    return Post.objects.create(
        business=business,
        caption="c",
        image=_file("cover.png", cover) if cover else None,
    )


class TestProductImageModel:
    def test_product_image_create(self):
        product = _product(_business())
        image = ProductImage.objects.create(
            product=product, file=_file("a.png", 10), position=0
        )
        assert list(product.images.all()) == [image]
        assert image.position == 0

    def test_product_image_unique_position(self):
        product = _product(_business())
        ProductImage.objects.create(product=product, file=_file("a.png", 10), position=0)
        with pytest.raises(IntegrityError):
            with transaction.atomic():
                ProductImage.objects.create(
                    product=product, file=_file("b.png", 10), position=0
                )

    def test_product_image_position_per_product(self):
        business = _business()
        p1, p2 = _product(business), _product(business)
        ProductImage.objects.create(product=p1, file=_file("a.png", 10), position=0)
        ProductImage.objects.create(product=p2, file=_file("b.png", 10), position=0)
        assert ProductImage.objects.filter(position=0).count() == 2

    def test_images_are_ordered_by_position(self):
        product = _product(_business())
        ProductImage.objects.create(product=product, file=_file("b.png", 10), position=1)
        ProductImage.objects.create(product=product, file=_file("a.png", 10), position=0)
        assert [i.position for i in product.images.all()] == [0, 1]

    def test_soft_deleted_image_frees_its_position(self):
        product = _product(_business())
        image = ProductImage.objects.create(
            product=product, file=_file("a.png", 10), position=0
        )
        image.delete()
        ProductImage.objects.create(product=product, file=_file("b.png", 10), position=0)
        assert product.images.count() == 1


class TestPostImageModel:
    def test_post_image_create(self):
        post = _post(_business())
        image = PostImage.objects.create(post=post, file=_file("a.png", 10), position=0)
        assert list(post.images.all()) == [image]

    def test_post_image_unique_position(self):
        post = _post(_business())
        PostImage.objects.create(post=post, file=_file("a.png", 10), position=0)
        with pytest.raises(IntegrityError):
            with transaction.atomic():
                PostImage.objects.create(post=post, file=_file("b.png", 10), position=0)

    def test_post_image_position_per_post(self):
        business = _business()
        p1, p2 = _post(business), _post(business)
        PostImage.objects.create(post=p1, file=_file("a.png", 10), position=0)
        PostImage.objects.create(post=p2, file=_file("b.png", 10), position=0)
        assert PostImage.objects.filter(position=0).count() == 2


class TestStorageUsage:
    def test_product_image_included_in_storage_usage(self):
        business = _business()
        product = _product(business)
        ProductImage.objects.create(product=product, file=_file("a.png", 700), position=0)
        assert get_used_bytes(business) == 700

    def test_post_image_included_in_storage_usage(self):
        business = _business()
        post = _post(business)
        PostImage.objects.create(post=post, file=_file("a.png", 900), position=0)
        assert get_used_bytes(business) == 900

    def test_legacy_cover_not_double_counted(self):
        business = _business()
        product = _product(business, cover=1000)
        ProductImage.objects.create(
            product=product, file=product.image.name, position=0
        )
        assert StoredFile.objects.filter(business=business).count() == 2
        assert get_used_bytes(business) == 1000

        ProductImage.objects.create(product=product, file=_file("g.png", 500), position=1)
        assert get_used_bytes(business) == 1500

    def test_legacy_post_cover_not_double_counted(self):
        business = _business()
        post = _post(business, cover=1000)
        PostImage.objects.create(post=post, file=post.image.name, position=0)
        assert get_used_bytes(business) == 1000

    def test_deleting_cover_row_keeps_file_and_cover_counts_again(
        self, django_capture_on_commit_callbacks
    ):
        business = _business()
        product = _product(business, cover=1000)
        cover_row = ProductImage.objects.create(
            product=product, file=product.image.name, position=0
        )
        with django_capture_on_commit_callbacks(execute=True):
            cover_row.delete()
        assert get_used_bytes(business) == 1000
        assert default_storage.exists(product.image.name)

    def test_deleting_product_image_frees_storage(
        self, django_capture_on_commit_callbacks
    ):
        business = _business()
        product = _product(business)
        image = ProductImage.objects.create(
            product=product, file=_file("g.png", 800), position=0
        )
        name = image.file.name
        assert get_used_bytes(business) == 800
        with django_capture_on_commit_callbacks(execute=True):
            image.delete()
        assert get_used_bytes(business) == 0
        assert not default_storage.exists(name)

    def test_deleting_post_image_frees_storage(
        self, django_capture_on_commit_callbacks
    ):
        business = _business()
        post = _post(business)
        image = PostImage.objects.create(post=post, file=_file("g.png", 800), position=0)
        name = image.file.name
        with django_capture_on_commit_callbacks(execute=True):
            image.delete()
        assert get_used_bytes(business) == 0
        assert not default_storage.exists(name)

    def test_soft_deleting_product_takes_its_images_along(
        self, django_capture_on_commit_callbacks
    ):
        business = _business()
        product = _product(business, cover=1000)
        ProductImage.objects.create(product=product, file=_file("g.png", 500), position=1)
        with django_capture_on_commit_callbacks(execute=True):
            product.delete()
        assert get_used_bytes(business) == 0
        assert not ProductImage.all_objects.filter(
            product=product, is_deleted=False
        ).exists()

    def test_soft_deleting_post_takes_its_images_along(
        self, django_capture_on_commit_callbacks
    ):
        business = _business()
        post = _post(business)
        PostImage.objects.create(post=post, file=_file("g.png", 500), position=0)
        with django_capture_on_commit_callbacks(execute=True):
            post.delete()
        assert get_used_bytes(business) == 0
        assert not PostImage.all_objects.filter(post=post, is_deleted=False).exists()

    def test_recompute_keeps_the_same_total(self):
        business = _business()
        product = _product(business, cover=1000)
        ProductImage.objects.create(
            product=product, file=product.image.name, position=0
        )
        ProductImage.objects.create(product=product, file=_file("g.png", 500), position=1)
        post = _post(business)
        PostImage.objects.create(post=post, file=_file("p.png", 300), position=0)
        before = get_used_bytes(business)
        assert before == 1800
        assert recompute_used_bytes(business) == before


class TestQuota:
    def test_multi_image_storage_quota_enforcement(self):
        business = _business()
        give_subscription(business, Subscription.STATUS_ACTIVE, period_days=10)
        product = _product(business)
        ProductImage.objects.create(product=product, file=_file("a.png", 300), position=0)
        ProductImage.objects.create(product=product, file=_file("b.png", 300), position=1)
        assert get_used_bytes(business) == 600

        ensure_quota_available(business, 424)  # exactly fills the 1024 quota
        with pytest.raises(StorageQuotaExceeded):
            ensure_quota_available(business, 425)
