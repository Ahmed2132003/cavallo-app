from django.db import migrations

from categories.seed_data import CATEGORY_TREE


def seed_categories(apps, schema_editor):
    """Create the default tree. Idempotent: rows are matched by slug and
    existing rows only get missing Arabic/English names filled in, so
    categories an Admin already created are never duplicated or renamed."""
    Category = apps.get_model("categories", "Category")

    def upsert(slug, name_en, name_ar, parent):
        obj, created = Category.objects.get_or_create(
            slug=slug,
            defaults={
                "name": name_en,
                "name_en": name_en,
                "name_ar": name_ar,
                "parent": parent,
                "is_active": True,
            },
        )
        if not created:
            changed = False
            if not obj.name_en:
                obj.name_en = name_en
                changed = True
            if not obj.name_ar:
                obj.name_ar = name_ar
                changed = True
            if changed:
                obj.save(update_fields=["name_en", "name_ar"])
        return obj

    for slug, name_en, name_ar, children in CATEGORY_TREE:
        root = upsert(slug, name_en, name_ar, None)
        for child_slug, child_en, child_ar in children:
            upsert(child_slug, child_en, child_ar, root)


class Migration(migrations.Migration):

    dependencies = [
        ("categories", "0003_copy_name_to_name_en"),
    ]

    operations = [
        # Reverse is a no-op: products/businesses may already point at
        # these rows (Product.category is PROTECT), so never delete them.
        migrations.RunPython(seed_categories, migrations.RunPython.noop),
    ]
