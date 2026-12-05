"""IM1: backfill of the legacy cover into position 0 (products 0005, content 0011).

Each test migrates back to the previous migration, creates legacy rows with
the historical models, migrates forward and checks the result. The schema
is restored to the latest migration afterwards.
"""

import importlib

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from businesses.services import create_business_profile
from categories.models import Category

# No serialized_rollback: it deserializes the session-start snapshot, which
# collides on django_content_type when any earlier transactional test has
# already flushed and re-run post_migrate (full-suite order). Plain
# transaction=True is what the rest of the suite uses.
pytestmark = pytest.mark.django_db(transaction=True)

PRODUCTS_BEFORE = [("products", "0004_alter_product_search_vector")]
PRODUCTS_AFTER = [("products", "0005_productimage")]
CONTENT_BEFORE = [("content", "0010_p101_composite_indexes")]
CONTENT_AFTER = [("content", "0011_postimage")]


def _migrate(targets):
    executor = MigrationExecutor(connection)
    executor.migrate(targets)
    executor.loader.build_graph()
    return executor.loader.project_state(targets).apps


@pytest.fixture(autouse=True)
def restore_latest_schema(transactional_db):
    yield
    executor = MigrationExecutor(connection)
    executor.migrate(executor.loader.graph.leaf_nodes())


def _business():
    user = get_user_model().objects.create_user(
        username="im1-migration@example.com",
        email="im1-migration@example.com",
        password="testpass123",
        account_type="business",
    )
    return create_business_profile(
        user=user,
        business_name="IM1 Migration",
        business_type="trader",
        country="EG",
        city="Ismailia",
    )


def test_products_backfill_legacy_cover_into_position_zero():
    business = _business()
    category = Category.objects.create(name="IM1 Migration Cat")
    old = _migrate(PRODUCTS_BEFORE)
    OldProduct = old.get_model("products", "Product")
    now = timezone.now()

    def make(name, **extra):
        return OldProduct.objects.create(
            business_id=business.pk,
            category_id=category.pk,
            name=name,
            price=1,
            currency="EGP",
            **extra,
        )

    with_cover = make("a", image="products/a.png")
    deleted = make("b", image="products/b.png", is_deleted=True, deleted_at=now)
    no_cover = make("c")  # image is NULL
    blank_cover = make("d", image="")

    new = _migrate(PRODUCTS_AFTER)
    Image = new.get_model("products", "ProductImage")
    rows = {row.product_id: row for row in Image._base_manager.all()}

    # parents without a cover give no row
    assert no_cover.pk not in rows and blank_cover.pk not in rows
    assert set(rows) == {with_cover.pk, deleted.pk}
    # legacy cover -> position 0, same file name, live row
    live = rows[with_cover.pk]
    assert (live.position, live.file.name, live.is_deleted) == (0, "products/a.png", False)
    # soft-deleted parent -> soft-deleted row
    gone = rows[deleted.pk]
    assert (gone.position, gone.file.name, gone.is_deleted) == (0, "products/b.png", True)
    assert gone.deleted_at == now
    # the legacy field is untouched
    NewProduct = new.get_model("products", "Product")
    assert NewProduct._base_manager.get(pk=with_cover.pk).image.name == "products/a.png"

    # re-running the backfill does not duplicate anything
    module = importlib.import_module("products.migrations.0005_productimage")
    module.backfill_cover_images(new, None)
    assert Image._base_manager.count() == 2


def test_content_backfill_legacy_cover_into_position_zero():
    business = _business()
    old = _migrate(CONTENT_BEFORE)
    OldPost = old.get_model("content", "Post")
    now = timezone.now()

    def make(caption, **extra):
        return OldPost._base_manager.create(business_id=business.pk, caption=caption, **extra)

    with_cover = make("a", image="posts/a.png")
    deleted = make("b", image="posts/b.png", is_deleted=True, deleted_at=now)
    no_cover = make("c")
    blank_cover = make("d", image="")

    new = _migrate(CONTENT_AFTER)
    Image = new.get_model("content", "PostImage")
    rows = {row.post_id: row for row in Image._base_manager.all()}

    assert no_cover.pk not in rows and blank_cover.pk not in rows
    assert set(rows) == {with_cover.pk, deleted.pk}
    live = rows[with_cover.pk]
    assert (live.position, live.file.name, live.is_deleted) == (0, "posts/a.png", False)
    gone = rows[deleted.pk]
    assert (gone.position, gone.file.name, gone.is_deleted) == (0, "posts/b.png", True)
    assert gone.deleted_at == now
    NewPost = new.get_model("content", "Post")
    assert NewPost._base_manager.get(pk=with_cover.pk).image.name == "posts/a.png"

    module = importlib.import_module("content.migrations.0011_postimage")
    module.backfill_cover_images(new, None)
    assert Image._base_manager.count() == 2
