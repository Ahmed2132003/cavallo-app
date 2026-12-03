## IM1 - Multi-image models: ProductImage and PostImage - STATUS: APPLIED (2026-12-03)


SUMMARY: Fixed the purge regression (purge.py resolves ProductImage/PostImage through their parent; both added to ALLOWED_DELETES), added purge tests for gallery rows, migration backfill tests (products 0005, content 0011), model tests and admin inline tests. Migration backfill made idempotent (only parents without gallery rows).

FILES: monetization/purge.py, monetization/tests/test_purge.py, products/migrations/0005_productimage.py, content/migrations/0011_postimage.py, products/tests/test_models.py, content/tests/test_models.py, NEW monetization/tests/test_multi_image_migrations.py, NEW products/tests/test_admin_images.py

INTERFACES: purge._business_rows(label, model, business_id) resolves gallery models via product__business_id / post__business_id; ALLOWED_DELETES gains products.productimage and content.postimage.

DECISIONS: gallery rows are deleted before their parents; a cover and its position-0 row share one file name, queued once; backfill selects only parents with no gallery rows so reruns do not duplicate.

DEVIATIONS: none from the plan; test files split across apps as the carry-over asked.

TESTS: Postgres 14 (pg_trgm), Django 5.2, pytest. makemigrations --check: No changes detected. monetization: all pass except 2 test_featured_ranking_integration tests that also fail on base CV00B. products + content: 210 passed. Storage backend was FileSystemStorage and cache/channels in-memory (no S3/Redis here).

CARRY-OVER: none known. Not run: tests against S3/Redis backends, Windows.

RISKS: the migration tests migrate the schema back and forward in a transaction test; run them alone first if a later test misses seeded plans (not seen in a fresh DB).
