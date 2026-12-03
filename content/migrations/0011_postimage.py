import django.db.models.deletion
from django.db import migrations, models


def backfill_cover_images(apps, schema_editor):
    """Every non-empty Post.image becomes PostImage position 0.

    The file name is reused as is (no file is copied or moved) and
    Post.image is left untouched. Soft-deleted posts are carried over as
    soft-deleted rows, so nothing is counted for them.
    """
    Post = apps.get_model("content", "Post")
    PostImage = apps.get_model("content", "PostImage")
    qs = (
        Post._base_manager.filter(images__isnull=True)
        .exclude(image__isnull=True)
        .exclude(image="")
        .only("pk", "image", "is_deleted", "deleted_at")
    )
    batch = []
    for post in qs.iterator(chunk_size=500):
        batch.append(
            PostImage(
                post_id=post.pk,
                file=post.image.name,
                position=0,
                is_deleted=post.is_deleted,
                deleted_at=post.deleted_at,
            )
        )
        if len(batch) >= 500:
            PostImage._base_manager.bulk_create(batch, ignore_conflicts=True)
            batch = []
    if batch:
        PostImage._base_manager.bulk_create(batch, ignore_conflicts=True)


class Migration(migrations.Migration):

    dependencies = [
        ("content", "0010_p101_composite_indexes"),
    ]

    operations = [
        migrations.CreateModel(
            name="PostImage",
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
                ("file", models.FileField(upload_to="posts/")),
                ("position", models.PositiveIntegerField(default=0)),
                (
                    "post",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="images",
                        to="content.post",
                    ),
                ),
            ],
            options={
                "verbose_name": "Post Image",
                "verbose_name_plural": "Post Images",
                "ordering": ["position", "id"],
            },
        ),
        migrations.AddConstraint(
            model_name="postimage",
            constraint=models.UniqueConstraint(
                condition=models.Q(is_deleted=False),
                fields=("post", "position"),
                name="postimage_unique_position",
            ),
        ),
        migrations.RunPython(backfill_cover_images, migrations.RunPython.noop),
    ]
