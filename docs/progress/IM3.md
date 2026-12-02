## IM3 - Post multi-image API + previews everywhere - STATUS: PARTIAL (2026-12-03)


SUMMARY: `fetch_recency_tier` now calls `_with_post_images(model, queryset)`. `_fetch_suggestions_tier` already goes through `fetch_backfill_tier`, which IM3B patched, so it needed nothing. `SaveListView.get_queryset` now uses a `GenericPrefetch` on `content_object` for Post and Product, with their image galleries prefetched. The saved Post and Product previews (`images` from IM3B) no longer cost one query per row.

FILES:
- feed/services.py (EDIT)
- social/views.py (EDIT)
- content/tests/test_carryover_prefetch.py (NEW)

INTERFACES: No new names. `SaveListView.get_queryset()` keeps its signature. `feed.services._with_post_images(model, queryset)` (from IM3B) is now also used in `fetch_recency_tier`.

DECISIONS:
- The saved-list prefetch uses `Model._base_manager` for Post and Product. `GenericForeignKey` itself loads targets through the base manager, so soft-deleted or unpublished saved targets still resolve and still get a preview, as before. A prefetch with `Post.objects` would have turned them into `null` previews.
- Reel has no queryset in the `GenericPrefetch`. Django falls back to its default loading for a content type without a custom queryset, so Reel saves behave as before.
- Imports are local to `get_queryset`, because the `social/views.py` import block was not in the context.

DEVIATIONS:
- The ANCHOR and BEFORE text come from your excerpts, not from the context file. I could not check them byte for byte against the files.
- The tests are in a new file (`content/tests/test_carryover_prefetch.py`), not in the existing feed and social test files, which are not in the context. The recency tier has no direct test: `fetch_recency_tier` needs a `_FeedContext`, which I cannot build from the excerpt. The existing feed tests in the FULL run exercise that path, and the backfill test covers the same helper.

TESTS: NOT RUN. Three tests were written: the saved list costs the same number of queries for 1 and 3 saves, a soft-deleted saved Post still returns a preview, and backfill-tier Posts have a prefetched gallery (0 extra queries). Nothing was executed, not even py_compile for this patch.

CARRY-OVER:
- `feed/services.py`: `_fetch_tier` (the dispatcher after line ~430) and any other tier built outside the excerpts and outside `fetch_following_tier`, `fetch_backfill_tier` and `fetch_recency_tier`. If any of them builds its own Post queryset, it still costs one extra `images` query per Post. Results stay correct. To close it, send every use of `published_objects` or `_CONTENT_SOURCES` outside lines 195-262 and 380-430.
- IM1 items still open: migration backfill tests, model and admin tests, `makemigrations --check`.
- Still unverified from IM3B: `ProductImage` has `file`, `position`, `is_deleted` and the relation `images`. The saved list and chat Product previews depend on it.

RISKS:
- `GenericPrefetch` needs Django 5.0 or newer. The project is on 5.2, so this should be fine.
- Unverified: the `GenericPrefetch` field name `content_object` is the `GenericForeignKey` on `Save`. `SaveSerializer.get_preview` reads `obj.content_object`, so the name should match.
- Unverified: `Product._base_manager` and `Post._base_manager` are plain managers (no `base_manager_name` in Meta), the same as what Django uses for `GenericForeignKey` loading.
- Unverified test assumptions: route `/api/v1/saves/me/`, `Save` creation fields, the `business` fixture, and that the business is not treated as locked.
- Test 1 counts `"images"` in the raw response bytes. That works only if the response is plain JSON with the preview inside each result.
- The applier must keep CRLF line endings in `feed/services.py` and `social/views.py`.
