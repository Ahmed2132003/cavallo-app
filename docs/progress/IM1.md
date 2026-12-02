## IM1 - Multi-image models: ProductImage and PostImage - STATUS: PARTIAL (2026-12-02)


SUMMARY: Added ProductImage and PostImage (soft-delete, timestamps, position from 0, unique (parent, position) among live rows) with one migration each, including a backfill of the legacy cover into position 0. Registered both in the storage ledger with an explicit no-double-count rule, and cascaded parent soft delete to the images. Added the admin inline and a new test file. NOT RUN: nothing was executed, neither the tests, the migrations, nor makemigrations --check.

FILES: (8) products/models.py, content/models.py, products/migrations/0005_productimage.py (NEW), content/migrations/0011_postimage.py (NEW), monetization/storage_usage.py, monetization/storage_signals.py, products/admin.py, monetization/tests/test_multi_image_storage.py (NEW).

INTERFACES:
- ProductImage(product FK related_name="images", file, position); PostImage(post FK related_name="images", file, position). Both are TimestampedModel + SoftDeleteModel. Default ordering is (position, id). `business_id` is a read-only property that returns the parent's business.
- Constraints: productimage_unique_position and postimage_unique_position, both conditional on is_deleted=False.
- monetization.storage_usage: TRACKED_FIELDS now includes "products.ProductImage" and "content.PostImage" with ("file",). New: CHILD_PARENT_FIELDS, PARENT_CHILDREN, LEGACY_COVER_LABELS, CHILD_LABELS, soft_delete_child_rows(parent), _live_rows, _deleted_rows.
- get_used_bytes(business) skips a legacy cover row (Product.image / Post.image) while a gallery row of the same business has the same file_name.
- For IM2/IM3: a new cover upload must write the file once. Creating the position-0 gallery row with `file=<cover.name>` (the same name, never a copy) keeps usage counted once. net_incoming_bytes/quota_guard work as is for gallery serializers (label from serializer.Meta.model).

DECISIONS:
- Accounting rule: the migration reuses the cover's file name, so the legacy ledger row is not summed while a gallery row of the same file exists. Every other row is summed as before. Existing tests are unaffected because only legacy-vs-gallery pairs are deduplicated.
- If the position-0 gallery row is deleted while the cover still references the file, the file is kept (existing shared-file rule) and the cover counts again.
- Children are soft-delete models. Soft-deleting the parent soft-deletes its images (files purged and ledger rows removed, through the normal signal path). A hard parent delete cascades at the DB level and the post_delete signals free the bytes.
- The unique constraint is conditional (is_deleted=False), so a deleted image frees its position.
- Schema and backfill are in a single migration per app. The backfill uses historical models and bulk_create(ignore_conflicts=True) and copies soft-deleted parents as soft-deleted rows. File names are reused with no copying, and Product.image / Post.image are untouched. The reverse is a noop.
- No ledger rows are created by the migration, so usage stays correct and nothing is double counted before any recompute.
- upload_to for new gallery files matches the legacy folders ("products/", "posts/").

DEVIATIONS:
- Tests are in one new file, monetization/tests/test_multi_image_storage.py, instead of products/tests/test_models.py, content/tests/test_models.py, test_storage_usage.py and test_quota_enforcement.py. Reason: the 8-file budget.
- quota.py and core/models.py are unchanged; the existing interfaces were enough.
- The brief says to use the existing soft-delete mechanism; the unique constraint is conditional because of it.

TESTS: NOT RUN (see above). The test file covers create, unique position, position per parent, ordering, position reuse after soft delete, storage counting, no double count (product and post), deleting an image frees bytes, deleting the cover row, parent soft-delete cascade, recompute total, and quota. Product/Post tests use real default_storage like the existing storage tests.

CARRY-OVER:
- Migration backfill tests (test_product_image_migration_backfills_legacy_cover, test_post_image_migration_backfills_legacy_cover), which need MigrationExecutor. The manual count command in FULL checks it for now.
- Model tests in products/tests/test_models.py and content/tests/test_models.py, and admin inline tests.
- A test through the view/serializer layer for quota (belongs to IM2/IM3).
- Run the recompute command (recompute_storage_usage, options unverified) once after migrating, so the position-0 rows get their own ledger rows.

RISKS:
- The migrations were written by hand. The id field assumes DEFAULT_AUTO_FIELD = BigAutoField. If `makemigrations --check` reports a diff, regenerate with makemigrations and keep the RunPython. This is the first thing to check.
- Imports and fixtures assumed from the context, unverified: monetization.tests.helpers.give_subscription, core.exceptions.StorageQuotaExceeded, and django_capture_on_commit_callbacks (used the same way in the existing storage tests).
- The ledger exclusion uses a correlated Exists; get_used_bytes now runs one slightly heavier query.
- Before the recompute runs, a business that gets a gallery row through the model's own save() has the ledger counting both rows. The dedup rule handles that.
- Admin inline deletes go through SoftDeleteModel.delete(), so deleting there is soft.
