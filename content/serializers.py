from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Prefetch
from rest_framework import serializers

from content.models import Post, PostImage, Reel
from core.media import validate_upload
from core.video_validation import validate_video_upload
from moderation.models import ModerationLog, ModerationQueue
from social.models import Like, Save


def _get_is_liked(obj, context):
    """
    Part BUGFIX-058. True iff request.user has an active Like row on
    this object. Returns False for an unauthenticated/anonymous
    request rather than querying with a null user — the public
    endpoints this serializer backs (PostPublicListView,
    ReelPublicListView, and the home feed via FeedItemSerializer) are
    reachable without auth, and must not leak or error in that case.
    """
    request = context.get("request")
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return False
    content_type = ContentType.objects.get_for_model(obj.__class__)
    return Like.objects.filter(
        user=user, content_type=content_type, object_id=obj.pk
    ).exists()


def _get_is_saved(obj, context):
    """Part BUGFIX-058. Same shape as _get_is_liked, for social.models.Save."""
    request = context.get("request")
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return False
    content_type = ContentType.objects.get_for_model(obj.__class__)
    return Save.objects.filter(
        user=user, content_type=content_type, object_id=obj.pk
    ).exists()


def _get_rejection_reason(obj):
    """
    Part P-044. Return the reason text from the most recent 'rejected'
    ModerationLog entry for this Moderatable object, or None if the
    object is not currently rejected (or — defensively, should not
    normally happen once status == "rejected" — no such log exists
    yet). Used exclusively by the owner-facing PostSerializer/
    ReelSerializer below.

    Deliberately NOT added to PostPublicSerializer/ReelPublicSerializer
    (P-043) — those classes exist specifically to keep moderation
    metadata off the unauthenticated public endpoint; a rejected object
    never appears there anyway (published_objects only), so the field
    would be dead weight there at best.
    """
    if obj.status != obj.Status.REJECTED:
        return None

    content_type = ContentType.objects.get_for_model(obj.__class__)
    queue_item = (
        ModerationQueue.objects.filter(content_type=content_type, object_id=obj.id)
        .order_by("-created_at")
        .first()
    )
    if queue_item is None:
        return None

    log = (
        ModerationLog.objects.filter(
            queue_item=queue_item, action=ModerationLog.Action.REJECTED
        )
        .order_by("-created_at")
        .first()
    )
    return log.reason if log else None


# Part IM3: Post gallery helpers (mirror of IM2's product gallery).
MAX_POST_IMAGES = 10
_POST_IMAGE_MIME_TYPES = ["image/jpeg", "image/png", "image/webp"]
_POST_IMAGE_MAX_BYTES = 5 * 1024 * 1024


def post_images_prefetch():
    """Prefetch of the live gallery rows of a Post, ordered (position, id)."""
    return Prefetch(
        "images",
        queryset=PostImage.objects.filter(is_deleted=False).order_by("position", "id"),
    )


def _live_post_images(post):
    """Live PostImage rows of `post`, ordered. Uses the prefetch cache if set."""
    return sorted(
        (image for image in post.images.all() if not image.is_deleted),
        key=lambda image: (image.position, image.id),
    )


def _file_url(file, context):
    if not file:
        return None
    url = file.url
    request = context.get("request")
    return request.build_absolute_uri(url) if request is not None else url


def _post_gallery(post, context):
    return [
        {
            "id": image.id,
            "url": _file_url(image.file, context),
            "position": image.position,
        }
        for image in _live_post_images(post)
    ]


def _check_gallery_plan(post, live, *, cover, n_images, remove_ids):
    """
    Raise ValidationError (400) for an unknown/deleted/foreign removal id or
    when the total of live images after this request would exceed
    MAX_POST_IMAGES. Same counting rules as the update path below:
    an uploaded cover replaces the current first image; a legacy cover with
    no gallery rows is adopted (counted as 1) only when images are added.
    """
    live_ids = {image.id for image in live}
    unknown = sorted(set(remove_ids) - live_ids)
    if unknown:
        raise serializers.ValidationError(
            {
                "remove_image_ids": [
                    "Unknown image id(s) for this post: "
                    + ", ".join(str(i) for i in unknown)
                ]
            }
        )
    removed = set(remove_ids)
    if cover and live:
        removed.add(live[0].id)
    total = len([image for image in live if image.id not in removed])
    if cover:
        total += 1
    elif post is not None and not live and n_images > 0 and bool(post.image):
        total += 1  # legacy cover adopted as position 0
    total += n_images
    if total > MAX_POST_IMAGES:
        raise serializers.ValidationError(
            {"images": [f"A post can have at most {MAX_POST_IMAGES} images."]}
        )


def _sync_post_cover(post):
    """
    Keep Post.image equal to the first live gallery image (same stored file
    name, never a copy). Clears the legacy cover only when no live image is
    left.
    """
    first = (
        PostImage.objects.filter(post=post, is_deleted=False)
        .order_by("position", "id")
        .first()
    )
    new_name = first.file.name if first else None
    current = post.image.name if post.image else None
    if new_name != current:
        post.image = new_name
        post.save(update_fields=["image", "updated_at"])


class PostSerializer(serializers.ModelSerializer):
    """
    Write fields: caption, image. Everything else (id, business, status,
    timestamps) is read-only — `business` is resolved server-side from
    request.user.business_profile in the view (P-032's exact pattern),
    and `status` is exclusively managed by moderation.services.approve()/
    reject(), never writable through this app's own serializer.

    `rejection_reason` (Part P-044): a SerializerMethodField, always
    read-only by construction (no need to list it in read_only_fields).
    Populated only when status == "rejected"; None otherwise.
    """

    rejection_reason = serializers.SerializerMethodField()

    class Meta:
        model = Post
        fields = (
            "id",
            "business",
            "caption",
            "image",
            "images",
            "remove_image_ids",
            "status",
            "rejection_reason",
            "created_at",
            "updated_at",
        )
        read_only_fields = ("id", "business", "status", "created_at", "updated_at")

    # Part IM3. Write-only inputs; the read key `images` is added in
    # to_representation() as [{"id", "url", "position"}]. `image` keeps its
    # old meaning and always equals the first live gallery image.
    images = serializers.ListField(
        child=serializers.FileField(),
        write_only=True,
        required=False,
        allow_empty=True,
    )
    remove_image_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        write_only=True,
        required=False,
        allow_empty=True,
    )

    def validate_images(self, value):
        if len(value) > MAX_POST_IMAGES:
            raise serializers.ValidationError(
                f"A post can have at most {MAX_POST_IMAGES} images."
            )
        for file in value:
            validate_upload(
                file,
                allowed_mime_types=_POST_IMAGE_MIME_TYPES,
                max_size_bytes=_POST_IMAGE_MAX_BYTES,
            )
        return value

    def validate_remove_image_ids(self, value):
        return list(dict.fromkeys(value))

    def validate(self, attrs):
        attrs = super().validate(attrs)
        post = self.instance
        live = _live_post_images(post) if post is not None else []
        _check_gallery_plan(
            post,
            live,
            cover=attrs.get("image"),
            n_images=len(attrs.get("images") or []),
            remove_ids=attrs.get("remove_image_ids") or [],
        )
        return attrs

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data["images"] = _post_gallery(instance, self.context)
        return data

    @transaction.atomic
    def create(self, validated_data):
        # `validated_data` is a fresh dict built by serializer.save(), so
        # popping here does not touch serializer.validated_data (quota_guard).
        cover = validated_data.pop("image", None)
        images = list(validated_data.pop("images", None) or [])
        validated_data.pop("remove_image_ids", None)
        post = super().create(validated_data)
        files = ([cover] if cover else []) + images
        for position, file in enumerate(files):
            PostImage.objects.create(post=post, file=file, position=position)
        if files:
            _sync_post_cover(post)
        return post

    def update(self, instance, validated_data):
        images = list(validated_data.pop("images", None) or [])
        remove_ids = list(validated_data.pop("remove_image_ids", None) or [])
        cover = validated_data.get("image")
        if "image" in validated_data and cover is None:
            # Explicit null: legacy "clear the cover" only for a legacy-only
            # post. With a gallery (or gallery edits in this request) it is
            # ignored; the gallery owns the cover.
            if images or remove_ids or _live_post_images(instance):
                validated_data.pop("image")
        if not (images or remove_ids or cover):
            # Old-app path: no gallery change, exactly the previous behaviour.
            return super().update(instance, validated_data)

        validated_data.pop("image", None)
        with transaction.atomic():
            post = Post.objects.select_for_update().get(pk=instance.pk)
            live = _live_post_images(post)
            # Re-check under the lock (validate() ran before it).
            _check_gallery_plan(
                post, live, cover=cover, n_images=len(images), remove_ids=remove_ids
            )
            removed = set(remove_ids)
            replaced = live[0] if (cover and live) else None
            for image in live:
                if image.id in removed or (replaced and image.id == replaced.id):
                    image.delete()  # IM1 soft delete; frees the position
            used = [
                image.position
                for image in live
                if image.id not in removed and not (replaced and image.id == replaced.id)
            ]
            if cover:
                position = replaced.position if replaced is not None else 0
                PostImage.objects.create(post=post, file=cover, position=position)
                used.append(position)
            elif images and not live and post.image:
                # Legacy cover with no gallery row: adopt as position 0,
                # same stored file name (no copy).
                PostImage.objects.create(post=post, file=post.image.name, position=0)
                used.append(0)
            next_position = max(used) + 1 if used else 0
            for file in images:
                PostImage.objects.create(post=post, file=file, position=next_position)
                next_position += 1
            post = super().update(post, validated_data)
            _sync_post_cover(post)
        return post

    def validate_image(self, value):
        if value:
            validate_upload(
                value,
                allowed_mime_types=["image/jpeg", "image/png", "image/webp"],
                max_size_bytes=5 * 1024 * 1024,
            )
        return value

    def get_rejection_reason(self, obj):
        return _get_rejection_reason(obj)


class ReelSerializer(serializers.ModelSerializer):
    """
    Part P-042. Write fields: caption, video — that is all. `thumbnail`,
    `duration_seconds` and `processing_status` are read-only here
    because exactly one thing is allowed to set them:
    content.tasks.transcode_reel(). Letting a client PATCH any of the
    three directly would let it fake a "ready" Reel with a fabricated
    thumbnail/duration that never actually went through ffmpeg.

    `business` and `status` are read-only for the exact same reasons as
    PostSerializer above (business resolved server-side in the view;
    status exclusively owned by moderation.services).

    `rejection_reason` (Part P-044): same SerializerMethodField as
    PostSerializer above — populated only when status == "rejected".

    Known, deliberately out-of-scope limitation (flag for a future
    part, not silently "fixed" here): PATCHing `video` on an existing
    Reel replaces the file but does NOT re-trigger transcode_reel, so
    thumbnail/duration_seconds/processing_status would silently go
    stale against the new file. This part's spec only covers the
    create-time pipeline; re-transcoding on update was never in scope.
    """

    rejection_reason = serializers.SerializerMethodField()

    class Meta:
        model = Reel
        fields = (
            "id",
            "business",
            "caption",
            "video",
            "thumbnail",
            "duration_seconds",
            "processing_status",
            "status",
            "rejection_reason",
            "created_at",
            "updated_at",
        )
        read_only_fields = (
            "id",
            "business",
            "thumbnail",
            "duration_seconds",
            "processing_status",
            "status",
            "created_at",
            "updated_at",
        )

    def validate_video(self, value):
        # Accept any real video (phone formats included) up to
        # settings.REEL_MAX_UPLOAD_BYTES; transcode_reel normalises it to MP4.
        validate_video_upload(value)
        return value

    def _legacy_validate_video(self, value):
        # Same P-013 content-sniffing choke point as PostSerializer's
        # validate_image — real MIME detection via libmagic, not the
        # filename extension or client-supplied Content-Type. 100 MB
        # is a placeholder ceiling (this part's spec gives no exact
        # number); revisit once real product limits are decided.
        validate_upload(
            value,
            allowed_mime_types=["video/mp4", "video/quicktime", "video/webm"],
            max_size_bytes=100 * 1024 * 1024,
        )
        return value

    def get_rejection_reason(self, obj):
        return _get_rejection_reason(obj)


class PostPublicSerializer(serializers.ModelSerializer):
    """
    Part P-043. Read-only, public-facing representation of a Post —
    used exclusively by PostPublicListView (GET /api/v1/posts/public/).

    Deliberately a SEPARATE class from PostSerializer above, not a
    reused/subset config of it: this class exists specifically to keep
    internal moderation metadata (the `status` field — and, by
    extension, any future rejection-reason field) off the one endpoint
    a Customer with no auth at all can hit. Every row PostPublicListView
    ever returns already has status="published" by construction (via
    Post.published_objects), so re-exposing that field here would only
    ever show one constant value while creating a place a future
    moderation-metadata field could leak through by accident.

    Part BUGFIX-058: adds `is_liked`/`is_saved` (per-request-user,
    SerializerMethodField, False when unauthenticated) and
    `likes_count`/`comments_count`/`shares_count` (the existing
    denormalized counters already on the Post model -- no migration
    needed). Fixes the cross-account like/save state leak documented
    in cavallo-mobile's ContentActionRow "KNOWN GAP".
    """

    is_liked = serializers.SerializerMethodField()
    is_saved = serializers.SerializerMethodField()
    # Part P-110: resolved through the business join (P-087 design); no
    # is_featured column exists on Post. Views/feed use select_related.
    # BE-10: reads the EFFECTIVE flag (manual Admin OR ultra/infinity plan).
    is_featured = serializers.BooleanField(
        source="business.is_featured_effective", read_only=True
    )

    class Meta:
        model = Post
        fields = (
            "id",
            "business",
            "is_featured",
            "caption",
            "image",
            "images",
            "likes_count",
            "comments_count",
            "shares_count",
            "is_liked",
            "is_saved",
            "created_at",
            "updated_at",
        )
        read_only_fields = fields

    def get_is_liked(self, obj):
        return _get_is_liked(obj, self.context)

    def get_is_saved(self, obj):
        return _get_is_saved(obj, self.context)

    # Part IM3: additive key; `image` above is unchanged for old app builds.
    images = serializers.SerializerMethodField()

    def get_images(self, obj):
        return _post_gallery(obj, self.context)


class ReelPublicSerializer(serializers.ModelSerializer):
    """
    Part P-043. Read-only, public-facing representation of a Reel —
    used exclusively by ReelPublicListView (GET /api/v1/reels/public/).

    Same rationale as PostPublicSerializer above, plus one more
    exclusion specific to Reel: `processing_status` is also left off.
    Every row ReelPublicListView ever returns already has
    processing_status="ready" by construction (via
    Reel.published_objects / ReelPublishedManager), so — exactly like
    `status` — it would only ever show one constant value here while
    needlessly exposing an internal pipeline-state field to an
    unauthenticated caller.

    Part BUGFIX-058: adds `is_liked`/`is_saved` (per-request-user,
    SerializerMethodField, False when unauthenticated) and
    `likes_count`/`comments_count`/`shares_count` (the existing
    denormalized counters already on the Reel model -- no migration
    needed). Fixes the cross-account like/save state leak documented
    in cavallo-mobile's ContentActionRow "KNOWN GAP".
    """

    is_liked = serializers.SerializerMethodField()
    is_saved = serializers.SerializerMethodField()
    # Part P-110: same join-based resolution as PostPublicSerializer.
    # BE-10: reads the EFFECTIVE flag (manual Admin OR ultra/infinity plan).
    is_featured = serializers.BooleanField(
        source="business.is_featured_effective", read_only=True
    )

    class Meta:
        model = Reel
        fields = (
            "id",
            "business",
            "is_featured",
            "caption",
            "video",
            "thumbnail",
            "duration_seconds",
            "likes_count",
            "comments_count",
            "shares_count",
            "is_liked",
            "is_saved",
            "created_at",
            "updated_at",
        )
        read_only_fields = fields

    def get_is_liked(self, obj):
        return _get_is_liked(obj, self.context)

    def get_is_saved(self, obj):
        return _get_is_saved(obj, self.context)
