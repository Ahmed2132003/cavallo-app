## IM2 - Product multi-image API - STATUS: APPLIED (2026-12-03)


SUMMARY: Product multi-image API (images list, multipart images and remove_image_ids, quota over all gallery files), verified on Linux with Postgres on top of the fixed IM1.

FILES: unchanged code; this round only merged the fixed IM1.

INTERFACES: unchanged.

DECISIONS: the search prefetch carry-over is covered by IM3B (search and feed prefetch), tested on part/IM3.

DEVIATIONS: none.

TESTS: Postgres 14, Django 5.2: products/tests/test_images_api.py 12 passed; products suite plus monetization quota, purge, storage tests 186 passed. Not run: S3/Redis backends, Windows.

CARRY-OVER: none known.

RISKS: none known.
