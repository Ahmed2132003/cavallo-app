"""SD2 - seed_demo --media."""

import io
import shutil

import pytest
from django.contrib.auth import get_user_model
from django.core.files.storage import default_storage
from django.core.management import call_command

from accounts import demo_media
from businesses.models import BusinessProfile
from categories.models import Category
from content.models import Post, PostImage, Reel
from moderation.models import ModerationQueue
from monetization.models import StoredFile
from monetization.storage_usage import get_used_bytes
from products.models import Product, ProductImage

pytest.importorskip("PIL")

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg missing"),
]

MODELS = (Product, ProductImage, Post, PostImage, Reel, ModerationQueue, StoredFile)


@pytest.fixture
def seed(settings, tmp_path, monkeypatch):
    settings.STORAGES = {
        **settings.STORAGES,
        "default": {
            "BACKEND": "django.core.files.storage.FileSystemStorage",
            "OPTIONS": {"location": str(tmp_path / "media")},
        },
    }
    monkeypatch.setattr(demo_media, "REEL_ASSET", tmp_path / "assets" / "reel.mp4")

    def run(*args, traders=2):
        out = io.StringIO()
        call_command(
            "seed_demo", "--media", "--traders", str(traders), "--customers", "0",
            "--password-file", str(tmp_path / "pw"), *args, stdout=out,
        )
        return out.getvalue()

    return run


def _profiles():
    return list(
        BusinessProfile.objects.filter(user__username__startswith="demo_t").order_by(
            "user__username"
        )
    )


def _read(name):
    with default_storage.open(name, "rb") as handle:
        return handle.read()


def test_media_rows_files_and_approval(seed):
    assert "Verification OK." in seed("--verify")
    videos = set()
    for profile in _profiles():
        product = Product.objects.get(business=profile)
        post = Post.published_objects.get(business=profile)
        reel = Reel.published_objects.get(business=profile)
        product_bytes = [
            _read(row.file.name)
            for row in ProductImage.objects.filter(product=product).order_by("position")
        ]
        post_bytes = [
            _read(row.file.name)
            for row in PostImage.objects.filter(post=post).order_by("position")
        ]
        assert len(product_bytes) == 3
        assert len(set(product_bytes)) == 3
        assert product_bytes == post_bytes
        assert all(data[:2] == b"\xff\xd8" for data in product_bytes)
        assert all(len(data) < demo_media.MAX_IMAGE_BYTES for data in product_bytes)
        assert default_storage.exists(reel.thumbnail.name)
        videos.add(reel.video.name)
    assert len(videos) == 1
    assert len(_read(videos.pop())) < demo_media.MAX_VIDEO_BYTES


def test_rerun_is_idempotent_and_storage_is_counted(seed):
    seed()
    counts = [model._base_manager.count() for model in MODELS]
    out = seed("--verify")
    assert [model._base_manager.count() for model in MODELS] == counts
    for profile in _profiles():
        product = Product.objects.get(business=profile)
        post = Post.objects.get(business=profile)
        reel = Reel.objects.get(business=profile)
        names = [r.file.name for r in ProductImage.objects.filter(product=product)]
        names += [r.file.name for r in PostImage.objects.filter(post=post)]
        names += [reel.video.name, reel.thumbnail.name]
        used = get_used_bytes(profile)
        assert used == sum(default_storage.size(name) for name in names)
        assert f"{profile.user.username}: storage used {used} bytes" in out


def test_reset_removes_only_demo_media(seed, django_capture_on_commit_callbacks):
    user_model = get_user_model()
    user = user_model.objects.create(
        username="real_trader",
        email="real@example.com",
        account_type=user_model.ACCOUNT_TYPE_BUSINESS,
    )
    real = BusinessProfile.objects.create(
        user=user,
        business_name="Real",
        business_type=BusinessProfile.BUSINESS_TYPE_TRADER,
        country="EG",
        city="Cairo",
        category=Category.objects.filter(is_active=True).first(),
        phone_number="+201001234567",
        description="x",
    )
    kept = Post.objects.create(business=real, caption="keep me")
    seed()
    with django_capture_on_commit_callbacks(execute=True):
        seed("--reset", traders=0)
    assert list(Post._base_manager.values_list("pk", flat=True)) == [kept.pk]
    for model in (Product, ProductImage, PostImage, Reel, StoredFile):
        assert model._base_manager.count() == 0
    assert ModerationQueue.objects.count() == 1
    assert not default_storage.exists(demo_media.VIDEO_STORAGE_NAME)
