import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import ProtectedError

from accounts.models import User
from businesses.models import BusinessProfile
from categories.models import Category
from products.models import Product, ProductImage, ProductVariant

pytestmark = pytest.mark.django_db


def _make_business(email: str) -> BusinessProfile:
    user = User.objects.create_user(
        username=email,
        email=email,
        password="Str0ngPass!23",
        account_type="business",
    )
    return BusinessProfile.objects.create(
        user=user,
        business_name="Acme Trading",
        business_type=BusinessProfile.BUSINESS_TYPE_TRADER,
        country="Egypt",
        city="Cairo",
    )


def _make_category(name: str = "Fashion") -> Category:
    return Category.objects.create(name=name)


def _make_product(business=None, category=None, **overrides) -> Product:
    defaults = {
        "business": business or _make_business("p031-owner@example.com"),
        "category": category or _make_category(),
        "name": "Classic Shirt",
        "description": "A shirt.",
        "price": "199.99",
        "currency": Product.CURRENCY_EGP,
    }
    defaults.update(overrides)
    return Product.objects.create(**defaults)


class TestProductVariantRelationship:
    def test_product_with_two_variants_creates_and_queries_correctly(self):
        product = _make_product()
        ProductVariant.objects.create(product=product, name="Size", value="M")
        ProductVariant.objects.create(product=product, name="Size", value="L")

        variants = product.variants.order_by("id")

        assert variants.count() == 2
        assert [v.value for v in variants] == ["M", "L"]
        assert all(v.product_id == product.id for v in variants)

    def test_variant_str_reads_name_and_value(self):
        product = _make_product()
        variant = ProductVariant.objects.create(
            product=product, name="Color", value="Black"
        )
        assert str(variant) == "Color: Black"


class TestProductCurrencyChoices:
    def test_full_clean_rejects_currency_outside_choice_set(self):
        product = _make_product()
        product.currency = "USD"  # not in Product.CURRENCY_CHOICES
        with pytest.raises(ValidationError):
            product.full_clean()

    def test_full_clean_accepts_every_documented_currency(self):
        product = _make_product()
        for code, _label in Product.CURRENCY_CHOICES:
            product.currency = code
            product.full_clean()  # must not raise for any documented code

    def test_direct_save_does_not_enforce_choices_known_gap(self):
        """Documents a known, flagged limitation (see models.py's
        Product.currency comment): Django's `choices` is a form/
        full_clean()-level validation only, never a database-level
        constraint. A direct .save() bypassing full_clean() currently
        lets an invalid currency through. This is not a bug in this
        part - it is the exact gap P-032's ProductSerializer MUST
        close on the real write path. This test exists so that gap
        cannot silently regress or be forgotten."""
        product = _make_product()
        product.currency = "USD"
        product.save()  # does NOT call full_clean() - no error raised
        product.refresh_from_db()
        assert product.currency == "USD"


class TestProductForeignKeyIntegrity:
    def test_business_soft_delete_does_not_touch_products(self):
        business = _make_business("p031-softdel@example.com")
        product = _make_product(business=business)

        business.delete()  # SoftDeleteModel.delete() - never hits PROTECT

        product.refresh_from_db()
        assert product.business_id == business.id
        business.refresh_from_db()
        assert business.is_deleted is True

    def test_business_hard_delete_blocked_by_protect_when_products_exist(self):
        business = _make_business("p031-harddel@example.com")
        _make_product(business=business)

        with pytest.raises(ProtectedError):
            business.hard_delete()

    def test_business_hard_delete_succeeds_once_products_are_gone(self):
        business = _make_business("p031-harddel-clean@example.com")
        product = _make_product(business=business)
        product.delete()  # Product's own soft delete...
        product.hard_delete()  # ...but PROTECT checks real DB rows, so
        # the product row itself must be truly gone, not just
        # soft-deleted, before the business can be hard-deleted.

        business.hard_delete()  # must not raise now

        assert BusinessProfile.all_objects.filter(pk=business.pk).exists() is False

    # Bonus coverage, same architectural decision as the business FK
    # above (see models.py's Product.category comment) - not
    # explicitly named in this part's Testing section, but cheap to
    # add and guards the identical PROTECT choice on the category FK.
    def test_category_hard_delete_blocked_by_protect_when_products_exist(self):
        category = _make_category("Electronics")
        _make_product(category=category)

        with pytest.raises(ProtectedError):
            category.delete()  # Category has no soft delete (P-025) -
            # its own .delete() IS the real, hard delete.


class TestProductImageModel:
    """IM1. File names are plain strings: no upload is needed here."""

    def test_str_and_business_id_property(self):
        product = _make_product()
        image = ProductImage.objects.create(
            product=product, file="products/a.png", position=2
        )
        assert str(image) == f"ProductImage({image.pk}) product={product.pk} pos=2"
        assert image.business_id == product.business_id

    def test_images_are_ordered_by_position_then_id(self):
        product = _make_product()
        ProductImage.objects.create(product=product, file="products/b.png", position=1)
        ProductImage.objects.create(product=product, file="products/a.png", position=0)
        assert [i.position for i in product.images.all()] == [0, 1]

    def test_position_is_unique_per_product(self):
        product = _make_product()
        ProductImage.objects.create(product=product, file="products/a.png", position=0)
        with pytest.raises(IntegrityError):
            with transaction.atomic():
                ProductImage.objects.create(
                    product=product, file="products/b.png", position=0
                )

    def test_same_position_is_allowed_on_another_product(self):
        business = _make_business("im1-pos@example.com")
        p1 = _make_product(business=business)
        p2 = _make_product(business=business)
        ProductImage.objects.create(product=p1, file="products/a.png", position=0)
        ProductImage.objects.create(product=p2, file="products/b.png", position=0)
        assert ProductImage.objects.filter(position=0).count() == 2

    def test_soft_delete_hides_the_row_and_frees_the_position(self):
        product = _make_product()
        image = ProductImage.objects.create(
            product=product, file="products/a.png", position=0
        )
        image.delete()

        assert not ProductImage.objects.filter(pk=image.pk).exists()
        assert ProductImage.all_objects.get(pk=image.pk).is_deleted is True
        ProductImage.objects.create(product=product, file="products/b.png", position=0)
        assert product.images.count() == 1

    def test_soft_deleting_the_product_soft_deletes_its_images(self):
        product = _make_product()
        ProductImage.objects.create(product=product, file="products/a.png", position=0)
        ProductImage.objects.create(product=product, file="products/b.png", position=1)

        product.delete()

        rows = ProductImage.all_objects.filter(product=product)
        assert rows.count() == 2
        assert all(row.is_deleted for row in rows)

    def test_hard_deleting_the_product_removes_its_images(self):
        product = _make_product()
        ProductImage.objects.create(product=product, file="products/a.png", position=0)

        product.hard_delete()

        assert ProductImage.all_objects.count() == 0
