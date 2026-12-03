"""
Serializers for Part P-054 — Save list output.

Follow/Like don't have serializers (their views return a plain
{"following"/"liked": bool} dict) — Save is the first social/ feature
that needs a real list representation.
"""

from rest_framework import serializers

from accounts.serializers import UserPublicSerializer
from .models import Comment, Save


def _gallery_for(content_object):
    """
    Part IM3B. Live gallery rows of a Post or Product as
    [{"id", "url", "position"}], ordered (position, id). Same item shape as
    the `images` key of PostSerializer/ProductSerializer. URLs are
    request-less (relative), like the sibling `preview_image_url`.
    Uses the prefetch cache when the caller set one.
    """
    rows = sorted(
        (row for row in content_object.images.all() if not row.is_deleted),
        key=lambda row: (row.position, row.id),
    )
    return [
        {
            "id": row.id,
            "url": row.file.url if row.file else None,
            "position": row.position,
        }
        for row in rows
    ]


def _preview_for(content_object):
    """
    Content-type-agnostic preview, same two-key contract as
    Moderatable.get_moderation_preview() (moderation/models.py):
    {"preview_text": str, "preview_image_url": str|None}.

    Post/Reel already implement get_moderation_preview() (they're
    Moderatable) — reused directly. Product is NOT Moderatable (P-031:
    SoftDeleteModel only), so it gets an equivalent, hand-written
    fallback here rather than adding get_moderation_preview() to a
    model that has nothing to do with the moderation queue.
    """
    if hasattr(content_object, "get_moderation_preview"):
        preview = dict(content_object.get_moderation_preview())
    else:
        # Product fallback.
        preview = {
            "preview_text": (content_object.name or "")[:200],
            "preview_image_url": (
                content_object.image.url if content_object.image else None
            ),
        }
    # Part IM3B: additive `images` key for Post and Product (the two types
    # with a gallery). Reel has no `images` relation and keeps the old shape.
    # The old keys are untouched. chat's build_shared_content_payload() and
    # SaveSerializer both go through this function.
    if hasattr(content_object, "images"):
        preview["images"] = _gallery_for(content_object)
    return preview


class SaveSerializer(serializers.ModelSerializer):
    content_type = serializers.SerializerMethodField()
    preview = serializers.SerializerMethodField()

    class Meta:
        model = Save
        fields = ("id", "content_type", "object_id", "preview", "created_at")
        read_only_fields = fields

    def get_content_type(self, obj):
        # ContentType.model is already the lowercase model name
        # ("post"/"reel"/"product") — matches SAVE_ALLOWED_CONTENT_TYPES'
        # keys directly, no separate reverse-lookup table needed.
        return obj.content_type.model

    def get_preview(self, obj):
        content_object = obj.content_object
        if content_object is None:
            # Target row was hard-deleted; content_object resolves to
            # None rather than raising. Surface a null preview instead
            # of a 500 — the Save row itself is still valid data.
            return None
        return _preview_for(content_object)


# Part P-055 — PLACEHOLDER max comment length (the spec is silent on it;
# an unbounded TextField would let a single request store megabytes).
# Tunable; not a product-confirmed value.
COMMENT_MAX_LENGTH = 1000


class CommentCreateSerializer(serializers.Serializer):
    """
    Input validation for POST /api/v1/comments/. `content_type` is only
    checked as a non-empty string here; the closed whitelist check
    (post/reel) lives in the view, next to COMMENT_ALLOWED_CONTENT_TYPES.
    """

    content_type = serializers.CharField()
    object_id = serializers.IntegerField(min_value=1)
    text = serializers.CharField(max_length=COMMENT_MAX_LENGTH)


# Part CN1: last-resort name for a comment author who has no name anywhere.
# A neutral literal on purpose: never the username or the e-mail.
COMMENT_AUTHOR_FALLBACK_NAME = "User"


class CommentAuthorPublicSerializer(UserPublicSerializer):
    """
    UserPublicSerializer for comment authors (Part CN1): same two keys and
    same name order, but ``display_name`` is never empty.

    Kept as a subclass so the "" fallback of UserPublicSerializer stays
    unchanged for its other callers.
    """

    def get_display_name(self, user):
        return super().get_display_name(user) or COMMENT_AUTHOR_FALLBACK_NAME


class CommentSerializer(serializers.ModelSerializer):
    """
    Public representation of a Comment. `reports_count` is deliberately
    NOT exposed. `is_hidden` is included so that the author/moderators
    (the only viewers who ever receive a hidden comment, see Part
    P-055's list endpoint) can render a "hidden" marker.
    """

    content_type = serializers.SerializerMethodField()
    # Part P-116A-2b: public info of the comment author. The bare `user` id
    # stays as it is. Needs select_related(user, profiles) on the queryset.
    user_public = CommentAuthorPublicSerializer(source="user", read_only=True)

    class Meta:
        model = Comment
        fields = (
            "id",
            "user",
            "user_public",
            "content_type",
            "object_id",
            "text",
            "is_hidden",
            "created_at",
        )
        read_only_fields = fields

    def get_content_type(self, obj):
        return obj.content_type.model


class CommentListQuerySerializer(serializers.Serializer):
    """Query-string validation for GET /api/v1/comments/."""

    content_type = serializers.CharField()
    object_id = serializers.IntegerField(min_value=1)


class ShareCreateSerializer(serializers.Serializer):
    """
    Input validation for POST /api/v1/shares/ (Part P-056). The closed
    whitelist check (post/reel) lives in the view, next to
    SHARE_ALLOWED_CONTENT_TYPES.
    """

    content_type = serializers.CharField()
    object_id = serializers.IntegerField(min_value=1)
