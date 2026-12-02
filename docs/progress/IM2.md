## IM2 - Product multi-image API - STATUS: PARTIAL (2026-12-02)

SUMMARY: ProductSerializer now reads `images=[{id,url,position}]` and accepts multipart `images` and `remove_image_ids`. `quota_guard` adds up the size of all gallery files. The owner list, product detail and public list prefetch images and variants. Search endpoints that reuse ProductSerializer were not given a prefetch. All tests are NOT RUN.

FILES:
- products/serializers.py
- products/views.py
- monetization/quota.py
- products/tests/test_images_api.py (NEW)

INTERFACES:
- `products.serializers.product_images_prefetch() -> Prefetch`: live "images", ordered by (position, id).
- `ProductSerializer` write-only inputs: `images` (list of files, at most 10) and `remove_image_ids` (list of int).
- `ProductSerializer` read: `images: [{"id": int, "url": str, "position": int}]`. `image` is the first image's URL. With no gallery rows, `images` is `[]` and `image` keeps the legacy value.
- `products.views._with_related(queryset)`: select_related business, prefetch variants and images.
- `monetization.quota.quota_guard(business, serializer)`: same signature. It now also counts `validated_data["images"]`.

DECISIONS:
- The limit of 10 applies to a product's total live images.
- On create, the legacy `image` becomes position 0 and any `images` follow it. On update, it replaces the current cover at the same position.
- A legacy cover with no gallery row is adopted as position 0 using the same file name.
- Positions are not renumbered after a removal. New files go after the highest existing position.
- An unknown, deleted or foreign id in `remove_image_ids` returns 400.
- `Product.image` follows the first live gallery image and is cleared when all images are removed.
- Gallery edits run in a transaction with a lock on the product row.

DEVIATIONS:
- Fix for apply error #1: the two import/helper hunks that shared one EDIT block are now two separate EDIT blocks, each ending in `@@@ END`. Their ANCHOR and BEFORE text is unchanged.
- Fix for apply error #10: the test file is given in its final form in the NEW block, with no EDIT on it. The 10/11 limit test is split into two tests.
- The brief suggested reordering after deletion. Positions are left as they are.
- Tests are in a new file instead of products/tests/test_api.py.
- The change may slightly exceed the budget of about 400 changed lines.

TESTS: NOT RUN.

CARRY-OVER:
- Search: add `product_images_prefetch()` to the product querysets that feed search/serializers.py. The view file (probably search/views.py, unverified) was not in the context. Until then, search results may run one image query per product. Check other reuse of ProductSerializer, such as the feed, too.
- IM1's migration backfill tests and model/admin tests remain open.

RISKS:
- Unverified: the views accept multipart through the default DRF parsers, and `TRACKED_FIELDS["products.Product"]` covers `image`.
- Unverified: the storage signals handle `Product.image` being set to an existing file name or to empty.
- The tests assume a business with no Subscription row passes `HasActiveSubscription`.
- Bytes freed by `remove_image_ids` are not credited against new uploads in the same request.
- A database error partway through a multi-file save may leave orphaned files in storage.
- IM1's hand-written migrations are unverified, so run `makemigrations --check`.
- The applier must preserve CRLF line endings in the serializer and quota files.
