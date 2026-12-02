## IM3 - Post multi-image API + previews everywhere - STATUS: PARTIAL (2026-12-03)


SUMMARY: `_preview_for` (social/serializers.py) now adds `images` for Post and Product and keeps `preview_text` and `preview_image_url`. Saved items (`SaveSerializer.get_preview`) and the chat shared-content payload (`build_shared_content_payload`) both call `_preview_for`, so both get the key with no edit of their own. Feed and search results go through `PostPublicSerializer` and `ProductSerializer`, which already return `images` (IM3A and IM2), so those serializers needed no change. I added the Post images prefetch to the feed following and backfill tiers, and to the Post search queryset. I added `product_images_prefetch()` to the Product search queryset (IM2 carry-over).

FILES:
- social/serializers.py (EDIT)
- feed/services.py (EDIT)
- search/services.py (EDIT)
- content/tests/test_preview_images.py (NEW)

INTERFACES:
- `social.serializers._gallery_for(content_object) -> list[{"id": int, "url": str|None, "position": int}]`: live `images` of a Post or Product, ordered. URLs are request-less (relative), like `preview_image_url`.
- `social.serializers._preview_for(content_object) -> dict`: old keys unchanged. New key `images` for Post and Product only. Reel has no `images` key.
- `feed.services._with_post_images(model, queryset) -> queryset`: prefetches `post_images_prefetch()` when `model is Post`, otherwise returns the queryset unchanged.

DECISIONS:
- Post and Product previews carry `images`. Reel does not, because it has no gallery. A Reel preview keeps exactly its two old keys.
- Preview URLs in `images` are relative, like the sibling `preview_image_url`. `_preview_for` has no request. The feed's `FeedItemSerializer` also builds items without a request context.
- `Post.get_moderation_preview()` and `Reel.get_moderation_preview()` in content/models.py are unchanged on purpose: that is the moderation queue contract. A moderator still sees only the cover.
- The prefetch imports are local to the function, because the module import blocks of feed/services.py and search/services.py were not in the context.
- Search edits are on the Post/Reel and Product queryset code only. The business search path has no images.

DEVIATIONS:
- chat/serializers.py, feed/serializers.py and search/serializers.py have no edits, as explained in SUMMARY.
- Anchors and BEFORE text for feed/services.py and search/services.py come from your excerpts, not from the context file. I could not check them byte for byte against the file.
- The tests are in a new file (`content/tests/test_preview_images.py`), because the existing social, feed, search and chat test files are not in the context. The Product preview test uses a stand-in object, not a real Product. The search queryset prefetch has no direct test: I cannot see the `filters` object that `_fetch_content_entries` and `_fetch_product_entries` need. The existing search tests in the FULL run cover that code path.

TESTS: NOT RUN. Nine tests were written: Post gallery preview, legacy Post without gallery, soft-deleted image skipped, Reel unchanged, Product preview shape, feed item serializer, search result serializer, feed prefetch with 0 extra queries, Reel queryset unchanged. Nothing was executed, not even py_compile for this patch.

CARRY-OVER:
- feed/services.py: the other feed tiers (the codes f/i/s/c/b/r/o in `feed_tier`) and the Discover code (P-062) that build Post querysets are outside the excerpt. Please send every place that uses `published_objects` or `_CONTENT_SOURCES` in that file, so I can add `_with_post_images(model, queryset)` there. Until then, those items cost one extra `images` query per Post, and the result is still correct.
- Saved list: the view or queryset that feeds `SaveSerializer` (social/views.py, probably `SaveListView.get_queryset`) is not in the context. It could prefetch the images with `GenericPrefetch("content_object", [...])` (Django 5.2). Until then, each saved Post or Product costs one extra query. `content_object` already costs one query per row.
- Chat: `build_shared_content_payload` still costs one query per shared message plus one for the images. The docstring documents this as a known limit. No change needed.
- IM1 items still open: migration backfill tests, model and admin tests, `makemigrations --check`.

RISKS:
- Top risk: `_gallery_for` assumes `ProductImage` rows have `file`, `position`, `id` and `is_deleted`, and that the Product relation is `images`. These were not in the context. IM1 and IM2 describe PostImage and ProductImage as mirrors, and PostImage does have them. If `ProductImage` differs, saved Product items and chat Product shares would raise instead of returning a preview. Check `products/models.py` first.
- `hasattr(content_object, "images")` is how Post and Product are told apart from Reel. This breaks if Reel or another previewed model ever gets an `images` relation.
- Unverified: `model is Post` in the feed/search code holds for the real `_CONTENT_SOURCES` and `model` argument. A different class object would silently skip the prefetch (still correct, only slower).
- The test setup is unverified: the `business` fixture (`create_user`, `BusinessProfile.objects.create(user=...)`), `FeedEntry(content_type=, obj=)`, and `SearchResult(content_type=, obj=, is_featured=, secondary=)`. These come from the excerpts. A failure in the first run may be setup, not code.
- The applier must keep CRLF line endings in `social/serializers.py`, `feed/services.py` and `search/services.py`.
