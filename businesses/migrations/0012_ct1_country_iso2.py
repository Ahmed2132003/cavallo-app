"""
Part CT1 - best-effort data migration: legacy free-text country -> ISO2.

BusinessProfile.country and CustomerProfile.country used to hold whatever the
client typed ("Egypt", "مصر", ...). New writes are now ISO2-only (see
businesses/serializers.py), so existing rows are mapped here using the single
registry in core/countries.py (English names case-insensitively, Arabic names
after trimming).

* Values that do not match any registered country are LEFT UNTOUCHED and are
  listed in the migration output; nothing is guessed, nothing is deleted.
* Works on distinct column values, not on every row: memory stays flat and each
  distinct value costs a single UPDATE. Soft-deleted rows are included
  (_base_manager), like the 0011 backfill.
* Historical models only (apps.get_model); no current model class is imported.
* Safe on an empty database. The reverse is a no-op on purpose: the original
  free text cannot be reconstructed from an ISO2 code.
"""

from django.db import migrations

from core.countries import resolve_country_value

MODEL_NAMES = ("BusinessProfile", "CustomerProfile")


def map_legacy_countries(apps, schema_editor):
    for model_name in MODEL_NAMES:
        manager = apps.get_model("businesses", model_name)._base_manager
        distinct_values = list(
            manager.order_by("country").values_list("country", flat=True).distinct()
        )
        updated_rows = 0
        unmatched = []
        for value in distinct_values:
            if value is None or not value.strip():
                continue
            code = resolve_country_value(value)
            if code is None:
                unmatched.append((value, manager.filter(country=value).count()))
            elif code != value:
                updated_rows += manager.filter(country=value).update(country=code)
        listing = ", ".join(f"{value!r} ({count} row(s))" for value, count in unmatched)
        print(
            f"\n  [CT1] businesses.{model_name}: {updated_rows} row(s) mapped to ISO2; "
            f"{len(unmatched)} unmatched value(s) left untouched"
            + (f": {listing}" if unmatched else "")
        )


class Migration(migrations.Migration):

    dependencies = [
        ("businesses", "0011_be10_is_featured_effective"),
    ]

    operations = [
        migrations.RunPython(map_legacy_countries, migrations.RunPython.noop),
    ]
