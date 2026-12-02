import pytest

from categories.models import Category


@pytest.fixture(autouse=True)
def _start_with_no_categories(db):
    """The 0004 data migration seeds the default categories into the test
    database, so every test would otherwise start with ~100 rows. These tests
    assume a clean table and build their own data.

    Category.parent is PROTECT, so a bulk delete fails. Delete the leaves
    first, level by level, until the table is empty."""
    while Category.objects.exists():
        parent_ids = Category.objects.exclude(parent__isnull=True).values_list(
            "parent_id", flat=True
        )
        leaves = Category.objects.exclude(pk__in=set(parent_ids))
        leaves.delete()