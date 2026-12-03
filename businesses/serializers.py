"""
Serializers for Part P-026 — Business/Customer Profile CRUD.

Both serializers are plain ModelSerializers used for BOTH read (GET,
including the public view) and write (POST onboarding / PATCH update):
the same class renders the full representation on output and validates
the writable subset of fields on input. There is deliberately no
separate "public" serializer — nothing on BusinessProfile is sensitive
enough to hide from an anonymous viewer (no raw User fields, no
internal verification-review notes), so BusinessProfilePublicView
(businesses/views.py) reuses this exact class per the part's own
acceptance criteria.

IDOR note (Section 5 rule 10): neither serializer declares `id` or
`user` as a writable field. That is not an oversight — it is the other
half of the structural IDOR mitigation alongside
businesses/views.py's get_object() logic. Any `id`/`user_id` key sent
in a request body is silently dropped by DRF during validation (it is
simply not a declared field), so it can never reach
services.update_business_profile()/update_customer_profile() no matter
what a client sends. Do NOT add `id` or `user` as writable fields to
either serializer later without re-reading businesses/views.py's
IDOR-mitigation docstring first.
"""

import phonenumbers
from django.core.exceptions import ValidationError as DjangoValidationError
from phonenumbers import NumberParseException
from rest_framework import serializers

from core.countries import normalize_iso2
from core.media import validate_upload

from .models import BusinessProfile, CustomerProfile

# Business profile photo limits. Same allow-list as product/post images; 5 MB is
# plenty for a round avatar the app shows at 32-96 px.
_ALLOWED_AVATAR_MIME_TYPES = ["image/jpeg", "image/png", "image/webp"]
_MAX_AVATAR_SIZE_BYTES = 5 * 1024 * 1024

_INVALID_COUNTRY_MESSAGE = (
    "Invalid country code. Please provide a valid ISO2 country code."
)


def _validate_country_code(value):
    """
    Part CT1. Strict write-side check shared by both profile serializers:
    only a registered ISO2 code is accepted (trimmed, case-insensitive,
    stored upper-case). Country names such as "Egypt" or "مصر" and unknown
    codes such as "XX" raise a field error on `country`. Blank/missing values
    never reach this function; DRF's own required/blank rules handle them.
    """
    code = normalize_iso2(value)
    if code is None:
        raise serializers.ValidationError(_INVALID_COUNTRY_MESSAGE)
    return code


class BusinessProfileSerializer(serializers.ModelSerializer):
    """
    Write: business_name, business_type, country, city, description,
    category (category added by this part — see models.py's P-026
    comment on the field; optional/nullable both at the DB level and
    here, via required=False from ModelSerializer's blank=True
    inference), phone_number (added by P-027 — optional, validated
    and normalized to E.164 by validate_phone_number() below; see
    models.py's P-027 comment on the field).

    Read adds: id (read-only), is_verified (computed, read-through
    property — see models.py), follower_count (Part P-052: a real,
    atomically-updated denormalized counter — read-only here; only
    ever mutated by social/views.py's FollowToggleView via F()
    expressions, never through this serializer).
    """

    is_verified = serializers.BooleanField(read_only=True)
    # Part P-110: the stored flag kept in sync by monetization.services
    # (P-087). Read-only, so a client can never write it. Public profile
    # and Search both use this serializer, so the Flutter "Featured"
    # badge gets its data from here.
    # BE-10: the wire name stays `is_featured`; the value is the EFFECTIVE
    # flag (manual Admin Featured OR ultra/infinity plan).
    is_featured = serializers.BooleanField(source="is_featured_effective", read_only=True)
    # Profile photo URL (null when the business has none). READ-ONLY here: it
    # is written only through BusinessAvatarView (multipart), so the existing
    # JSON POST/PATCH /me/ contract is unchanged and a client can never set
    # it by sending a string. Every screen that renders a business (public
    # profile, Search, owner /me/) gets it from this one serializer.
    avatar = serializers.FileField(read_only=True)

    class Meta:
        model = BusinessProfile
        fields = [
            "id",
            "business_name",
            "business_type",
            "country",
            "city",
            "description",
            "category",
            "phone_number",
            "avatar",
            "is_verified",
            "is_featured",
            "follower_count",
        ]
        read_only_fields = ["id", "follower_count"]

    def validate_country(self, value):
        """Part CT1. ISO2 code only; see _validate_country_code()."""
        return _validate_country_code(value)

    def validate_phone_number(self, value):
        """
        Part P-027. Optional field — an empty value (the "no phone on
        file" state, see models.py) skips validation entirely and is
        returned as-is.

        phonenumbers.parse(value, None) deliberately passes None as
        the default region: this forces every input to carry its own
        explicit country code (e.g. +966501234567) instead of silently
        assuming Egypt (or any other single country), per architecture
        assumption A3's explicit MENA-wide requirement. A number
        missing the leading "+" raises NumberParseException here,
        which is the intended behavior, not a bug to work around.
        """
        if not value:
            return value

        try:
            parsed = phonenumbers.parse(value, None)
        except NumberParseException:
            raise serializers.ValidationError(
                "Enter a valid phone number including the country "
                "code, e.g. +201234567890."
            )

        if not phonenumbers.is_valid_number(parsed):
            raise serializers.ValidationError(
                "Enter a valid phone number including the country "
                "code, e.g. +201234567890."
            )

        # Reformat to E.164 so the stored value is always consistent
        # regardless of how the business typed it in (spacing,
        # parentheses, dashes, etc. are all normalized away).
        return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)


class CustomerProfileSerializer(serializers.ModelSerializer):
    """Write: display_name, country, city. Read adds: id (read-only).

    No public view exists for CustomerProfile (see views.py) — this
    serializer is only ever used against request.user's own profile,
    so it carries no analogue of BusinessProfileSerializer's
    is_verified/follower_count read-only additions.
    """

    class Meta:
        model = CustomerProfile
        fields = ["id", "display_name", "country", "city"]
        read_only_fields = ["id"]

    def validate_country(self, value):
        """Part CT1. ISO2 code only; see _validate_country_code()."""
        return _validate_country_code(value)


class BusinessProfileOwnerSerializer(BusinessProfileSerializer):
    """
    Part P-092 (STEP 3). Output serializer for the OWNER-ONLY
    /api/v1/businesses/me/ responses (GET, POST, PATCH).

    Adds two read-only fields to BusinessProfileSerializer so the Web
    Dashboard can show "Featured until [date]" without another call:

    * is_featured     the stored flag (P-087), kept in sync by
                      monetization.services only.
    * featured_until  ``expires_at`` of the business's ACTIVE
                      FeaturedSubscription, or null when none is active.
                      It can lag reality by up to one run of the daily
                      expiry job (P-088); is_featured has the same lag.

    NOT used for the public profile view or Search: those keep the base
    serializer (the public read is cached for 5 minutes and must not
    expose subscription dates). Input validation in POST/PATCH still uses
    the base serializer, so neither field can be written by a client.
    """

    # is_featured is inherited from BusinessProfileSerializer since P-110.
    featured_until = serializers.SerializerMethodField()

    class Meta(BusinessProfileSerializer.Meta):
        fields = BusinessProfileSerializer.Meta.fields + [
            "featured_until",
        ]

    def get_featured_until(self, obj):
        expires_at = (
            obj.featured_subscriptions.filter(is_active=True)
            .values_list("expires_at", flat=True)
            .first()
        )
        if expires_at is None:
            return None
        return serializers.DateTimeField().to_representation(expires_at)


class BusinessAvatarUploadSerializer(serializers.Serializer):
    """
    Input for POST /api/v1/businesses/me/avatar/ (multipart, one `avatar`
    file). The content check goes through the single shared choke point
    core.media.validate_upload() (real MIME sniffing + size), exactly like
    ProductSerializer.validate_image(); DRF turns the Django
    ValidationError into the project's standard error envelope.
    """

    avatar = serializers.FileField(allow_empty_file=False)

    def validate_avatar(self, value):
        try:
            validate_upload(
                value,
                allowed_mime_types=_ALLOWED_AVATAR_MIME_TYPES,
                max_size_bytes=_MAX_AVATAR_SIZE_BYTES,
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(list(exc.messages))
        return value
