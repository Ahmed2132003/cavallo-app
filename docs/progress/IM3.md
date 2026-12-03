## IM3 - Post multi-image API + previews everywhere - STATUS: APPLIED (2026-12-03)


SUMMARY: Post multi-image API and previews with images (social, feed, search, saved list, recency tier), now verified on Linux with Postgres on top of the fixed IM1 and IM2.

FILES: unchanged code from IM3A/IM3B/carry-over; test-only edits in this round: content/tests/test_carryover_prefetch.py (warm-up call so the ContentType cache does not skew the query count), feed/tests/test_backfill_tier.py and feed/tests/test_following_tier.py (expect 3 queries: one per content type plus one batched gallery prefetch).

INTERFACES: unchanged.

DECISIONS: the existing "one query per content type" tests now allow the single batched image-gallery prefetch (not one query per row; the saved-list test proves the count does not grow with rows).

DEVIATIONS: none.

TESTS: Postgres 14, Django 5.2. makemigrations --check: no changes. content 145 passed, social 187 passed, search 60 passed, feed 152 passed (after the test update), products+monetization checked on IM2 (186 passed) with IM1 fixes. Not run here: chat, stories, notifications, moderation, reports suites (timed out), S3/Redis backends, Windows.

CARRY-OVER: _fetch_tier dispatcher in feed/services.py: any Post tier built outside the patched ones would cost one extra images query per row (results stay correct). Not found failing in the feed suite.

RISKS: none known beyond the unrun suites above.
