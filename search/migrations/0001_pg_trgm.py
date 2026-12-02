from django.contrib.postgres.operations import TrigramExtension
from django.db import migrations


class Migration(migrations.Migration):
    """Enables pg_trgm (typo-tolerant search). Safe to re-run: IF NOT EXISTS."""

    dependencies = []

    operations = [TrigramExtension()]
