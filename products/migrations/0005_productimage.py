import django.db.models.deletion
from django.db import migrations, models


def backfill_cover_images(apps, schema_editor):
    """Every non-empty Product.image becomes ProductImage position 0.

    The file name is reused as is (no file is copied or moved) and
    Product.image is left untouched. Soft-deleted products are carried
    over as soft-deleted rows, so nothing is counted for them.
    """
    Product = apps.get_model("products", "Product")
    ProductImage = apps.get_model("products", "ProductImage")
    qs = (
        Product._base_manager.filter(images__isnull=True)
        .exclude(image__isnull=True)
        .exclude(image="")
        .only("pk", "image", "is_deleted", "deleted_at")
    )
    batch = []
    for product in qs.iterator(chunk_size=500):
        batch.append(
            ProductImage(
                product_id=product.pk,
                file=product.image.name,
                position=0,
                is_deleted=product.is_deleted,
                deleted_at=product.deleted_at,
            )
        )
        if len(batch) >= 500:
            ProductImage._base_manager.bulk_create(batch, ignore_conflicts=True)
            batch = []
    if batch:
        ProductImage._base_manager.bulk_create(batch, ignore_conflicts=True)


class Migration(migrations.Migration):

    dependencies = [
        ("products", "0004_alter_product_search_vector"),
    ]

    operations = [
        migrations.CreateModel(
            name="ProductImage",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("is_deleted", models.BooleanField(default=False)),
                ("deleted_at", models.DateTimeField(blank=True, null=True)),
                ("file", models.FileField(upload_to="products/")),
                ("position", models.PositiveIntegerField(default=0)),
                (
                    "product",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="images",
                        to="products.product",
                    ),
                ),
            ],
            options={
                "verbose_name": "Product Image",
                "verbose_name_plural": "Product Images",
                "ordering": ["position", "id"],
            },
        ),
        migrations.AddConstraint(
            model_name="productimage",
            constraint=models.UniqueConstraint(
                condition=models.Q(is_deleted=False),
                fields=("product", "position"),
                name="productimage_unique_position",
            ),
        ),
        migrations.RunPython(backfill_cover_images, migrations.RunPython.noop),
    ]
