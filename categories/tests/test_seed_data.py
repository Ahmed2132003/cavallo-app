import importlib

import pytest
from django.core.cache import cache

from categories.models import Category
from categories.seed_data import CATEGORY_TREE

pytestmark = pytest.mark.django_db


def _flat():
    for slug, en, ar, children in CATEGORY_TREE:
        yield slug, en, ar
        for c in children:
            yield c


def test_seed_data_is_well_formed():
    slugs = [s for s, _, _ in _flat()]
    assert len(slugs) == len(set(slugs))
    for slug, en, ar in _flat():
        assert en and ar
        assert len(slug) <= 140 and len(en) <= 100 and len(ar) <= 100


def test_seed_migration_is_idempotent_and_keeps_admin_rows():
    from django.apps import apps as django_apps

    mod = importlib.import_module("categories.migrations.0004_seed_default_categories")
    Category.objects.create(name="Fashion Custom", slug="fashion-women")
    mod.seed_categories(django_apps, None)
    mod.seed_categories(django_apps, None)  # second run: no duplicates
    assert Category.objects.filter(slug="fashion-women").count() == 1
    assert Category.objects.get(slug="fashion-women").name == "Fashion Custom"
    assert Category.objects.get(slug="fashion-women").name_ar == "أزياء نسائية"
    assert Category.objects.count() == len(list(_flat()))
    cache.clear()
