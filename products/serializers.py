"""
Serializers for Part P-032 — Product CRUD (Business-Owned, IDOR-Protected)
+ Media Upload.

IDOR note (same structural pattern as businesses/serializers.py, P-026):
``business`` is deliberately listed in ``read_only_fields`` below, not
left off ``fields`` entirely, so it still renders on read (the caller
needs to see which business owns a public product) while remaining
completely non-writable. Any ``business``/``business_id`` key sent in a
request body is not a writable field, so DRF drops it silently during
validation — it can never reach the view/service layer no matter what a
client sends. Ownership is assigned exclusively in
``products/views.py``'s ``ProductListCreateView.perform_create()``, from
``request.user.business_profile`` — never from client input. This is
the "many-owned-resources" application of P-026's own proven pattern
(see that part's handoff note and this part's own module docstring in
views.py).

Currency validation gap closure (P-031's own flagged, deliberate gap):
Django's ``choices=`` on a model field is enforced by ``full_clean()``,
never at the raw ``.save()``/DB level (P-031's
``test_direct_save_does_not_enforce_choices_known_gap`` documents this).
DRF's ``ModelSerializer`` auto-generates a ``ChoiceField`` for any model
field that declares ``choices``, so routing every write through this
serializer (as every view in this part does) closes that gap for the
real write path with no extra code — see
``TestProductCurrencyValidation`` in ``tests/test_api.py`` for the test
that locks this in.
"""

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Prefetch
from rest_framework import serializers

from core.media import validate_upload

from .models import Product, ProductImage, ProductVariant

# Part P-013's own convention (see core/tests/test_media.py and its
# handoff note): a fixed, explicit allow-list per upload site, never a
# shared "any image" wildcard. 5 MB matches the part spec's own
# suggested reasonable default for a single product image.
_ALLOWED_IMAGE_MIME_TYPES = ["image/jpeg", "image/png", "image/webp"]
_MAX_IMAGE_SIZE_BYTES = 5 * 1024 * 1024  # 5 MB
_MAX_PRODUCT_IMAGES = 10


def _live_images(product):
    return ProductImage.objects.filter(product=product, is_deleted=False).order_by(
        "position", "id"
    )


def product_images_prefetch():
    """Prefetch of a product's live gallery, for every list/detail queryset."""
    return Prefetch(
        "images",
        queryset=ProductImage.objects.filter(is_deleted=False).order_by(
            "position", "id"
        ),
    )


def _cover_name(product):
    return product.image.name if product.image else ""


def _adopt_legacy_cover(product):
    """A cover with no gallery row becomes position 0 (same file, no copy)."""
    name = _cover_name(product)
    if name and not _live_images(product).exists():
        ProductImage.objects.create(product=product, file=name, position=0)


def _add_images(product, files, start):
    for offset, file in enumerate(files):
        ProductImage.objects.create(product=product, file=file, position=start + offset)


def _sync_cover(product, excluded_ids=()):
    """Point Product.image at the first gallery file (no second write)."""
    first = _live_images(product).exclude(pk__in=excluded_ids).first()
    name = first.file.name if first else ""
    if _cover_name(product) != name:
        product.image = name
        product.save(update_fields=["image", "updated_at"])


class _FormSafeBooleanField(serializers.BooleanField):
    """
    Part P-094 (finding F-3). DRF treats a MISSING BooleanField in
    multipart/form input as False, ignoring the model default. Since product
    creation with an image is multipart, that silently created every product
    with is_active=False (hidden from /api/v1/products/public/).
    Setting default_empty_html to `empty` makes an absent field count as
    "not provided", so the model default (True) applies on create and
    PATCH stays untouched.
    """

    default_empty_html = serializers.empty


class ProductVariantSerializer(serializers.ModelSerializer):
    """Read-only nested representation of a Product's variants.

    Deliberately read-only here: this part's own execution prompt scopes
    ProductSerializer to "all P-031 fields, plus an images field" only —
    variant creation/editing is not part of P-032's scope and is left
    for a future part to add as its own explicit write path (e.g. a
    nested-list endpoint), rather than silently smuggled in through this
    serializer. Exposing them read-only here costs nothing and lets a
    product's existing variants (however they were created, e.g. via
    Django Admin) show up in the public/API representation today.
    """

    class Meta:
        model = ProductVariant
        fields = ["id", "name", "value"]
        read_only_fields = ["id", "name", "value"]


class ProductSerializer(serializers.ModelSerializer):
    """
    Write (via the owning business only — see views.py): category, name,
    description, price, currency, image, is_active.

    Read adds: id (read-only), business (read-only — see module
    docstring), created_at/updated_at (read-only), variants (read-only
    nested list, see ProductVariantSerializer above).

    Deliberately the single serializer class for every read path
    (owner's own list, owner's own detail, public detail, public list)
    — mirrors businesses/serializers.py's own reasoning: nothing on
    Product is sensitive enough to need a separate "public" subset (no
    raw User/BusinessProfile internals are ever exposed, just the
    BusinessProfile's own id).
    """

    variants = ProductVariantSerializer(many=True, read_only=True)
    # Part P-110: the owning business's Featured state, resolved through
    # the join (P-087 design) -- never a column on Product.
    # BE-10: reads the EFFECTIVE flag (manual Admin OR ultra/infinity plan).
    is_featured = serializers.BooleanField(
        source="business.is_featured_effective", read_only=True
    )
    is_active = _FormSafeBooleanField(required=False)
    # IM2: write-only inputs. The read shape of `images` is built in
    # to_representation().
    images = serializers.ListField(
        child=serializers.ImageField(),
        required=False,
        write_only=True,
        max_length=_MAX_PRODUCT_IMAGES,
    )
    remove_image_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        required=False,
        write_only=True,
    )

    class Meta:
        model = Product
        fields = [
            "id",
            "business",
            "is_featured",
            "category",
            "name",
            "description",
            "price",
            "currency",
            "image",
            "images",
            "remove_image_ids",
            "is_active",
            "variants",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "business", "created_at", "updated_at"]

    def validate_image(self, value):
        """
        Part P-013 integration (per that part's own handoff note): call
        validate_upload() from inside a serializer's validate_<field>()
        method so DRF converts the resulting
        django.core.exceptions.ValidationError into DRF's own
        ValidationError automatically, which is what
        core.exceptions.custom_exception_handler (P-012) then reshapes
        into the project's standard {"error": {...}} envelope. No
        separate, ad hoc MIME/size check is implemented here — this is
        the single shared choke point P-013 requires every
        upload-handling part to reuse.

        ``value`` is None/absent whenever the client omits the image
        entirely (an optional field, per the model) — skip validation
        in that case exactly like BusinessProfileSerializer's
        validate_phone_number() (P-027) skips its own optional field.
        """
        if not value:
            return value

        try:
            validate_upload(
                value,
                allowed_mime_types=_ALLOWED_IMAGE_MIME_TYPES,
                max_size_bytes=_MAX_IMAGE_SIZE_BYTES,
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(list(exc.messages))

        return value

    def validate_images(self, value):
        for file in value:
            self.validate_image(file)
        return value

    def validate(self, attrs):
        attrs = super().validate(attrs)
        new_files = attrs.get("images") or []
        remove_ids = set(attrs.get("remove_image_ids") or [])
        instance = self.instance

        rows = list(_live_images(instance)) if instance is not None else []
        live_ids = {row.id for row in rows}
        if remove_ids - live_ids:
            raise serializers.ValidationError(
                {"remove_image_ids": ["Unknown image id for this product."]}
            )

        if not new_files:
            return attrs

        old_cover = _cover_name(instance) if instance is not None else ""
        if rows:
            total = len(live_ids - remove_ids)
        else:
            total = 1 if old_cover else 0
        if "image" in attrs:
            cover = next(
                (row for row in rows if row.file.name == old_cover),
                rows[0] if rows else None,
            )
            replaces_row = cover is not None and cover.id not in remove_ids
            if replaces_row or (not rows and old_cover):
                total -= 1
            if attrs["image"]:
                total += 1
        if total + len(new_files) > _MAX_PRODUCT_IMAGES:
            raise serializers.ValidationError(
                {
                    "images": [
                        f"A product can have at most {_MAX_PRODUCT_IMAGES} images."
                    ]
                }
            )
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        new_files = validated_data.pop("images", [])
        validated_data.pop("remove_image_ids", None)
        product = super().create(validated_data)
        _adopt_legacy_cover(product)
        _add_images(product, new_files, start=1 if product.image else 0)
        if new_files:
            _sync_cover(product)
        return product

    @transaction.atomic
    def update(self, instance, validated_data):
        new_files = validated_data.pop("images", [])
        remove_ids = set(validated_data.pop("remove_image_ids", []))
        replaces_cover = "image" in validated_data
        if not (new_files or remove_ids or replaces_cover):
            return super().update(instance, validated_data)

        # Serialises parallel gallery edits so positions cannot collide.
        Product.objects.select_for_update().get(pk=instance.pk)
        _adopt_legacy_cover(instance)
        old_cover = _cover_name(instance)
        product = super().update(instance, validated_data)

        rows = list(_live_images(product))
        next_position = max((row.position for row in rows), default=-1) + 1

        if replaces_cover:
            cover = next(
                (row for row in rows if row.file.name == old_cover),
                rows[0] if rows else None,
            )
            position = cover.position if cover else 0
            if cover is not None:
                remove_ids.discard(cover.id)
                cover.delete()
            if product.image:
                ProductImage.objects.create(
                    product=product, file=product.image.name, position=position
                )
                next_position = max(next_position, position + 1)

        _add_images(product, new_files, start=next_position)
        # Move the cover first, delete afterwards: a removed file is then no
        # longer referenced by Product.image when its row is deleted.
        _sync_cover(product, excluded_ids=remove_ids)
        for row in _live_images(product).filter(pk__in=remove_ids):
            row.delete()

        product._prefetched_objects_cache = {}
        return product

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        rows = sorted(
            (row for row in instance.images.all() if not row.is_deleted),
            key=lambda row: (row.position, row.id),
        )
        images = []
        for row in rows:
            url = row.file.url
            if request is not None:
                url = request.build_absolute_uri(url)
            images.append({"id": row.id, "url": url, "position": row.position})
        data["images"] = images
        if images:
            data["image"] = images[0]["url"]
        return data


class ProductVariantWriteSerializer(serializers.ModelSerializer):
    """
    Write-path serializer for a single ProductVariant — Part P-032B.

    Deliberately a SEPARATE class from ProductVariantSerializer above
    (P-032), which stays exactly as it was: read-only, nested inside
    ProductSerializer for every Product read path. This class is never
    nested inside ProductSerializer and is used only by the new
    create/update variant endpoints (products/views.py, this same
    part) — P-032's existing read behavior is completely unaffected by
    this addition.

    ``product`` is deliberately NOT a field here: the ProductVariant a
    request creates or updates is always resolved from the URL's
    ``product_pk`` in views.py (get_object_or_404(Product, pk=...)),
    never from a client-supplied ``product``/``product_id`` key in the
    body — the same "resolve ownership server-side, never trust client
    input" principle P-026/P-032 already established for ``business``.
    """

    class Meta:
        model = ProductVariant
        fields = ["id", "name", "value"]
        read_only_fields = ["id"]

    def validate_name(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError("This field may not be blank.")
        return value

    def validate_value(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError("This field may not be blank.")
        return value
