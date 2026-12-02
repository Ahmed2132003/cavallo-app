## IM3 - Post multi-image API + previews everywhere - STATUS: PARTIAL (2026-12-03)


SUMMARY: `PostSerializer` now reads `images=[{id,url,position}]` and accepts multipart `images` and `remove_image_ids`. `PostPublicSerializer` also returns `images`. `image` is kept in sync with the first live gallery image and keeps its old meaning. The owner list, the post detail lookup and the public list prefetch the images. All tests are NOT RUN.

FILES:
- content/serializers.py (EDIT)
- content/views.py (EDIT)
- content/tests/test_post_images_api.py (NEW)

INTERFACES:
- `content.serializers.post_images_prefetch() -> Prefetch`: live "images" of a Post, ordered (position, id).
- `content.serializers.MAX_POST_IMAGES = 10`.
- `content.serializers._post_gallery(post, context) -> list[{"id": int, "url": str|None, "position": int}]`. Use it in IM3B previews. It uses the prefetch cache if present.
- `content.serializers._live_post_images(post) -> list[PostImage]`, ordered.
- `content.serializers._sync_post_cover(post)`: sets `Post.image` to the first live row's file name, or to None.
- `PostSerializer` write-only inputs: `images` (list of files, each validated by `validate_upload`) and `remove_image_ids` (list of int). Read: `images` as above. `image` is unchanged.
- `PostPublicSerializer` read: new key `images`, same shape. `image` is unchanged.

DECISIONS:
- Same rules as IM2. The limit of 10 applies to the live images in total. Positions are not renumbered after a removal. New files go after the highest position.
- On create, the legacy `image` upload becomes position 0 and `images` follow. If only `images` is sent, the first one is the cover. `Post.image` is then set to the row's stored file name, so there is no file copy.
- On update, an uploaded `image` replaces the current first image at the same position. The old row is soft-deleted. A legacy cover with no gallery row is adopted as position 0 with the same file name, and only when `images` are added.
- An unknown, deleted or foreign removal id returns 400. The message does not say whether the id exists elsewhere.
- A PATCH with no `images`, `remove_image_ids` or uploaded `image` goes through the old `super().update` path unchanged. Explicit `image=null` still clears a legacy-only post. It is ignored when the post has a gallery or the request edits the gallery.
- Gallery edits run in `transaction.atomic` with `select_for_update` on the Post row. The plan (ids and limit) is checked again under the lock.
- Removed images are soft-deleted per instance with `image.delete()`, not through a queryset delete.

DEVIATIONS:
- The brief listed `content/tests/test_api.py` for the tests. That file is not in the context, so I could not write an EDIT for it. The tests are in the new file `content/tests/test_post_images_api.py`, the same approach IM2 used.
- The brief's "inspect then edit" step: the context file has the full source of `content/serializers.py`, `content/views.py` and `content/models.py`, and the IM2 notes. I used those. I did not see `products/serializers.py`, `monetization/quota.py` or `monetization/storage_usage.py`. The IM2 behaviour was copied from `docs/progress/IM2.md` only.
- No other conflict between the brief and the context file.

TESTS: NOT RUN. Seven tests were written: the five from the brief, plus `test_post_legacy_cover_adopted_when_images_added` and `test_post_remove_all_images_clears_cover`. Nothing was executed, including the compile check, `makemigrations --check` and IM1's migration tests.

CARRY-OVER:
- `social/serializers.py`: share preview (`_preview_for`, ~line 34) and saved items. Add `images` and keep the old `image` key.
- `content/models.py`: `Post.get_moderation_preview` has `preview_image_url`. Add an `images` list only if it is useful there. `Product` is not in this file.
- `feed/serializers.py`: feed post items. Prefetch `post_images_prefetch()` in the feed query.
- `search/serializers.py`: post and product results. Also in `search/services.py`, add `post_images_prefetch()` and `product_images_prefetch()` to the product and post querysets (IM2 carry-over, ~line 434). That file is not in the context. For the next part I need `search/services.py` lines ~400-470 and the view or service that builds the post queryset.
- `chat/serializers.py`: shared-content payload (lines 138-250 are in the context). Keep the old keys.
- Tests for each of these places in the existing social, feed, search and chat test files, which are not in the context.
- IM1: migration backfill tests, model and admin tests, and `makemigrations --check` are still open.

RISKS:
- The test setup is unverified. The routes `/api/v1/posts/` and `/api/v1/posts/<id>/` are assumed. So are `create_user(<USERNAME_FIELD>=...)` and `BusinessProfile.objects.create(user=...)`. `BusinessProfile` may have required fields I could not see. The success envelope is unwrapped by `_body`, which is a guess. A failing run may be a setup problem, not a code problem.
- Unverified: `HasActiveSubscription` passes for a business with no Subscription row (same assumption as IM2).
- Unverified: `SoftDeleteModel.delete()` is a soft delete that frees the `postimage_unique_position` slot, and `post.images.all()` skips soft-deleted rows. The code also filters `is_deleted` itself.
- Unverified: the storage ledger. `quota_guard` is assumed to count `validated_data["images"]`, as IM2 says. Setting `Post.image` to the file name of a gallery row must not count the bytes twice. If `Post.image` and `PostImage.file` are both tracked, the cover may be counted twice. Check that first.
- Bytes freed by `remove_image_ids` are not credited against new uploads in the same request. This is the same as IM2.
- A failure after files are written (database error, rollback) can leave orphaned files in storage.
- A Post created from a legacy `image` upload now also gets a PostImage row at position 0, and `Post.image` is saved a second time with `update_fields=["image", "updated_at"]`. Check that the moderation and storage signals handle this.
- Multipart list parsing (`images`, `remove_image_ids`) relies on the default DRF parsers and `ListField` getlist behaviour.
- The applier must keep CRLF line endings in `content/serializers.py` and `content/views.py`. ANCHOR and BEFORE were copied from the LF-normalised text.
