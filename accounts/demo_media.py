"""
SD2 - media and content rows for the seed_demo traders (dev/test only).

Per trader: 1 Product (3 gallery images), 1 Post (copies of the same 3
images) and 1 ready Reel (one shared mp4 plus a thumbnail). Post and Reel
are published with an approved ModerationQueue row. Product is not
Moderatable.

Pillow is imported lazily, so seed_demo without --media does not need it.
"""

import io
import random
import shutil
import subprocess
from decimal import Decimal
from pathlib import Path

from django.contrib.contenttypes.models import ContentType
from django.contrib.postgres.search import SearchVector
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.management.base import CommandError
from django.db import transaction

from businesses.models import BusinessProfile
from content.models import Post, PostImage, Reel
from core.media import validate_upload
from moderation.models import Moderatable, ModerationQueue
from monetization.storage_usage import get_used_bytes, recompute_used_bytes
from products.models import Product, ProductImage

IMAGE_COUNT = 3
MAX_IMAGE_BYTES = 60 * 1024
MAX_VIDEO_BYTES = 1024 * 1024
# "Far below the quota": demo media may use at most 1/10 of it.
QUOTA_DIVISOR = 10
REEL_SECONDS = 2
VIDEO_STORAGE_NAME = "reels/videos/demo_shared_reel.mp4"
REEL_ASSET = (
    Path(__file__).resolve().parents[1] / "scripts" / "demo_assets" / "demo_reel.mp4"
)


def _validate(data, mime, max_bytes):
    try:
        validate_upload(ContentFile(data), [mime], max_bytes)
    except ValidationError as exc:
        raise CommandError(f"Generated demo file rejected: {exc.messages}") from exc


def ensure_reel_asset():
    """Create the shared mp4 with ffmpeg if missing. Returns its path."""
    if not (REEL_ASSET.is_file() and REEL_ASSET.stat().st_size):
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise CommandError("ffmpeg not found on PATH; cannot build the demo reel.")
        REEL_ASSET.parent.mkdir(parents=True, exist_ok=True)
        tmp = REEL_ASSET.with_name("tmp_" + REEL_ASSET.name)
        command = [
            ffmpeg, "-y",
            "-f", "lavfi", "-i", f"testsrc=size=240x426:rate=15:duration={REEL_SECONDS}",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={REEL_SECONDS}",
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            "-b:v", "200k", "-c:a", "aac", "-b:a", "48k",
            "-shortest", "-movflags", "+faststart", str(tmp),
        ]
        try:
            subprocess.run(command, check=True, capture_output=True, timeout=60)
        except (subprocess.SubprocessError, OSError) as exc:
            tmp.unlink(missing_ok=True)
            raise CommandError(f"ffmpeg failed to build the demo reel: {exc}") from exc
        tmp.replace(REEL_ASSET)
    _validate(REEL_ASSET.read_bytes(), "video/mp4", MAX_VIDEO_BYTES)
    return REEL_ASSET


def preflight():
    """Fail before any write if Pillow or the reel asset is unavailable."""
    try:
        import PIL  # noqa: F401
    except ImportError as exc:
        raise CommandError("Pillow is not installed; --media needs it.") from exc
    ensure_reel_asset()


def make_jpeg(username, number):
    """Deterministic labelled JPEG bytes."""
    from PIL import Image, ImageDraw, ImageFont

    rng = random.Random(f"seed_demo:img:{username}:{number}")
    color = tuple(rng.randint(30, 150) for _ in range(3))
    image = Image.new("RGB", (480, 480), color)
    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.load_default(size=36)
    except TypeError:
        font = ImageFont.load_default()
    top = 40 + 100 * (number - 1)
    draw.rectangle((40, top, 440, top + 12), fill="white")
    draw.text((40, 360), f"{username}\nimage {number}", fill="white", font=font)
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=80)
    return buffer.getvalue()


def _ensure_file(name, data):
    """Store ``data`` under a deterministic name unless it is already there."""
    if default_storage.exists(name):
        return name
    return default_storage.save(name, ContentFile(data))


def _existing(model, **lookup):
    obj = model._base_manager.filter(**lookup).order_by("is_deleted", "pk").first()
    if obj is not None and obj.is_deleted:
        raise CommandError(
            f"Soft-deleted demo {model.__name__} {obj.pk} found; run --reset."
        )
    return obj


def _ensure_gallery(model, parent_field, parent, names):
    for position, name in enumerate(names):
        lookup = {parent_field: parent, "position": position}
        if not model._base_manager.filter(is_deleted=False, **lookup).exists():
            model.objects.create(file=name, **lookup)


def _approve(obj):
    """Publish demo content and leave one approved ModerationQueue trail."""
    model = type(obj)
    model._base_manager.filter(pk=obj.pk).update(status=Moderatable.Status.PUBLISHED)
    content_type = ContentType.objects.get_for_model(model)
    rows = ModerationQueue.objects.filter(content_type=content_type, object_id=obj.pk)
    if rows.exists():
        rows.update(status=ModerationQueue.Status.APPROVED)
    else:
        ModerationQueue.objects.create(
            content_type=content_type,
            object_id=obj.pk,
            status=ModerationQueue.Status.APPROVED,
        )


def _seed_product(profile, username, images):
    names = [
        _ensure_file(f"products/{username}_product_{n}.jpg", data)
        for n, data in enumerate(images, 1)
    ]
    title = f"Demo Product {username}"
    product = _existing(Product, business=profile, name=title)
    if product is None:
        rng = random.Random(f"seed_demo:product:{username}")
        currency = {
            "EG": Product.CURRENCY_EGP,
            "SA": Product.CURRENCY_SAR,
            "AE": Product.CURRENCY_AED,
            "JO": Product.CURRENCY_JOD,
        }.get(profile.country, Product.CURRENCY_AED)
        product = Product.objects.create(
            business=profile,
            category=profile.category,
            name=title,
            description=f"Demo product of {profile.business_name}.",
            price=Decimal(rng.randint(10, 5000)),
            currency=currency,
            image=names[0],
        )
    _ensure_gallery(ProductImage, "product", product, names)
    Product._base_manager.filter(pk=product.pk).update(
        search_vector=SearchVector("name", "description")
    )


def _seed_post(profile, username, images):
    names = [
        _ensure_file(f"posts/{username}_post_{n}.jpg", data)
        for n, data in enumerate(images, 1)
    ]
    caption = f"Demo post {username}"
    post = _existing(Post, business=profile, caption=caption)
    if post is None:
        post = Post.objects.create(business=profile, caption=caption, image=names[0])
    _ensure_gallery(PostImage, "post", post, names)
    _approve(post)


def _seed_reel(profile, username, thumbnail_data, video_data):
    video = _ensure_file(VIDEO_STORAGE_NAME, video_data)
    thumbnail = _ensure_file(f"reels/thumbnails/{username}_reel.jpg", thumbnail_data)
    caption = f"Demo reel {username}"
    reel = _existing(Reel, business=profile, caption=caption)
    if reel is None:
        reel = Reel.objects.create(
            business=profile,
            caption=caption,
            video=video,
            thumbnail=thumbnail,
            duration_seconds=REEL_SECONDS,
            processing_status=Reel.ProcessingStatus.READY,
        )
    _approve(reel)


def seed_trader_media(username):
    """Seed one trader's media. Returns (used_bytes, quota_bytes)."""
    profile = BusinessProfile._base_manager.select_related(
        "category", "subscription"
    ).get(user__username=username)
    images = [make_jpeg(username, n) for n in range(1, IMAGE_COUNT + 1)]
    for data in images:
        _validate(data, "image/jpeg", MAX_IMAGE_BYTES)
    video_data = ensure_reel_asset().read_bytes()
    with transaction.atomic():
        _seed_product(profile, username, images)
        _seed_post(profile, username, images)
        _seed_reel(profile, username, images[0], video_data)
    used = recompute_used_bytes(profile)
    quota = profile.subscription.quota_bytes
    if used > quota // QUOTA_DIVISOR:
        raise CommandError(f"{username}: demo media uses {used} of {quota} bytes.")
    return used, quota


def delete_media(user_ids):
    """Hard delete the content of the given (demo) users' businesses."""
    business_ids = list(
        BusinessProfile._base_manager.filter(user_id__in=user_ids).values_list(
            "pk", flat=True
        )
    )
    for model in (Post, Reel):
        ids = list(
            model._base_manager.filter(business_id__in=business_ids).values_list(
                "pk", flat=True
            )
        )
        ModerationQueue.objects.filter(
            content_type=ContentType.objects.get_for_model(model), object_id__in=ids
        ).delete()
    PostImage._base_manager.filter(post__business_id__in=business_ids).delete()
    ProductImage._base_manager.filter(product__business_id__in=business_ids).delete()
    for model in (Post, Reel, Product):
        model._base_manager.filter(business_id__in=business_ids).delete()


def _missing(username, names):
    return [
        f"{username}: missing file {name!r}"
        for name in names
        if not name or not default_storage.exists(name)
    ]


def verify_media(usernames):
    """Return a list of problem strings (empty list = everything is fine)."""
    problems = []
    for username in usernames:
        profile = (
            BusinessProfile._base_manager.select_related("subscription")
            .filter(user__username=username)
            .first()
        )
        if profile is None:
            problems.append(f"{username}: BusinessProfile missing")
            continue
        found = {}
        for model in (Product, Post, Reel):
            rows = list(model._base_manager.filter(business=profile, is_deleted=False))
            if len(rows) == 1:
                found[model] = rows[0]
            else:
                problems.append(f"{username}: {len(rows)} {model.__name__}, expected 1")
        for model, image_model, field in (
            (Product, ProductImage, "product"),
            (Post, PostImage, "post"),
        ):
            parent = found.get(model)
            if parent is None:
                continue
            rows = list(
                image_model._base_manager.filter(
                    is_deleted=False, **{field: parent}
                ).order_by("position")
            )
            names = [row.file.name for row in rows]
            if [row.position for row in rows] != list(range(IMAGE_COUNT)):
                problems.append(f"{username}: wrong {field} gallery")
            elif len(set(names)) != IMAGE_COUNT or parent.image.name != names[0]:
                problems.append(f"{username}: wrong {field} files or cover")
            problems.extend(_missing(username, names))
        product = found.get(Product)
        if product and (not product.is_active or product.search_vector is None):
            problems.append(f"{username}: product hidden or not indexed")
        reel = found.get(Reel)
        if reel:
            if reel.processing_status != Reel.ProcessingStatus.READY:
                problems.append(f"{username}: reel not ready")
            problems.extend(
                _missing(username, [reel.video.name, reel.thumbnail.name])
            )
        for model in (Post, Reel):
            obj = found.get(model)
            if obj is None:
                continue
            approved = ModerationQueue.objects.filter(
                content_type=ContentType.objects.get_for_model(model),
                object_id=obj.pk,
                status=ModerationQueue.Status.APPROVED,
            ).exists()
            if obj.status != Moderatable.Status.PUBLISHED or not approved:
                problems.append(f"{username}: {model.__name__} not approved")
        used = get_used_bytes(profile)
        subscription = getattr(profile, "subscription", None)
        if subscription is None:
            problems.append(f"{username}: no subscription")
        elif not 0 < used <= subscription.quota_bytes // QUOTA_DIVISOR:
            problems.append(f"{username}: unexpected storage usage {used}")
    return problems
