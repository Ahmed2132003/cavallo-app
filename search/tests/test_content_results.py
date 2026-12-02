"""
Search returns posts and reels: result_type "post"/"reel", relevance,
typo tolerance (pg_trgm), the personal category boost, and the same
visibility rules as the feed (published_objects only).
"""

from django.test import TestCase
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from businesses.models import BusinessProfile
from categories.models import Category
from content.models import Post, Reel
from search.services import SearchFilters, get_search_results
from search.tests.test_api import make_business, make_category, make_product

SEARCH_URL = reverse("search")


def make_post(business, caption, *, status="published", deleted=False):
    post = Post.objects.create(business=business, caption=caption, status=status)
    if deleted:
        Post.objects.filter(pk=post.pk).update(is_deleted=True)
        post.refresh_from_db()
    return post


def make_reel(business, caption, *, status="published", processing_status="ready"):
    # `video` is given as a plain storage path: FileField does not upload
    # anything for a string value, so these tests never touch object storage.
    return Reel.objects.create(
        business=business,
        caption=caption,
        video="reels/videos/search-test.mp4",
        status=status,
        processing_status=processing_status,
    )


def _typed_ids(response_data):
    return [(item["result_type"], item["id"]) for item in response_data["items"]]


class TestPostsAndReelsAppear(APITestCase):
    def test_post_and_reel_results_carry_their_result_type(self):
        biz = make_business("Alpha Crafts")
        post = make_post(biz, "handmade leather wallet")
        reel = make_reel(biz, "leather belt video")

        response = self.client.get(SEARCH_URL, {"q": "leather"})

        assert response.status_code == status.HTTP_200_OK
        typed = _typed_ids(response.data)
        assert ("post", post.id) in typed
        assert ("reel", reel.id) in typed
        by_id = {item["id"]: item for item in response.data["items"]}
        assert by_id[post.id]["caption"] == "handmade leather wallet"
        assert by_id[reel.id]["caption"] == "leather belt video"

    def test_only_published_content_is_found(self):
        biz = make_business("Visibility Crafts")
        make_post(biz, "leather pending", status="pending_review")
        make_post(biz, "leather deleted", deleted=True)
        make_reel(biz, "leather processing", processing_status="processing")
        visible = make_post(biz, "leather visible")

        response = self.client.get(SEARCH_URL, {"q": "leather"})

        typed = _typed_ids(response.data)
        content = [(kind, pk) for kind, pk in typed if kind in ("post", "reel")]
        assert content == [("post", visible.id)]


class TestContentTypoTolerance(APITestCase):
    def test_misspelled_caption_word_is_found(self):
        biz = make_business("Caption Typo")
        post = make_post(biz, "premium leather goods")

        response = self.client.get(SEARCH_URL, {"q": "leathr"})

        assert ("post", post.id) in _typed_ids(response.data)

    def test_misspelled_business_name_finds_its_content(self):
        biz = make_business("Leather World")
        post = make_post(biz, "new arrivals this week")

        response = self.client.get(SEARCH_URL, {"q": "leathr"})

        assert ("post", post.id) in _typed_ids(response.data)

    def test_unrelated_word_still_matches_no_content(self):
        biz = make_business("Unrelated Typo")
        make_post(biz, "premium leather goods")

        response = self.client.get(SEARCH_URL, {"q": "zzqxv"})

        assert response.data["items"] == []


class TestContentRelevanceBeforeFeatured(APITestCase):
    def test_exact_caption_match_beats_unrelated_featured_partial(self):
        featured = make_business("Featured Featured", featured=True)
        make_post(featured, "leather outlet deluxe shoes palace leather")
        plain = make_business("Plain Plain")
        exact = make_post(plain, "leather")

        response = self.client.get(SEARCH_URL, {"q": "leather"})

        typed = _typed_ids(response.data)
        post_keys = [pk for kind, pk in typed if kind == "post"]
        assert post_keys.index(exact.id) < post_keys.index(
            Post.objects.get(caption="leather outlet deluxe shoes palace leather").id
        )


class TestContentCategoryBoost(TestCase):
    def test_boosted_category_lifts_matching_post(self):
        boosted_cat = Category.objects.create(name="Content Boost Cat")
        plain_biz = make_business("Plain Content")
        boosted_biz = make_business("Boosted Content")
        BusinessProfile.objects.filter(pk=boosted_biz.pk).update(
            category=boosted_cat
        )
        make_post(plain_biz, "leather bag")
        boosted_post = make_post(boosted_biz, "leather bag")

        result = get_search_results(
            SearchFilters(), q="leather", boost_category_ids=(boosted_cat.id,)
        )

        post_ids = [e.id for e in result["items"] if e.content_type == "post"]
        assert post_ids[0] == boosted_post.id


class TestContentFilters(APITestCase):
    def test_category_filter_applies_to_content_through_the_business(self):
        cat_a = make_category("Cat A")
        cat_b = make_category("Cat B")
        biz_a = make_business("Biz A", category=cat_a)
        biz_b = make_business("Biz B", category=cat_b)
        post_a = make_post(biz_a, "leather from a")
        make_post(biz_b, "leather from b")

        response = self.client.get(SEARCH_URL, {"q": "leather", "category": cat_a.id})

        typed = _typed_ids(response.data)
        assert ("post", post_a.id) in typed
        assert all(kind != "post" or pk == post_a.id for kind, pk in typed)

    def test_featured_only_applies_to_content(self):
        featured = make_business("Featured Only Biz", featured=True)
        plain = make_business("Plain Only Biz")
        featured_post = make_post(featured, "leather featured")
        make_post(plain, "leather plain")

        response = self.client.get(
            SEARCH_URL, {"q": "leather", "featured_only": "true"}
        )

        typed = _typed_ids(response.data)
        post_ids = [pk for kind, pk in typed if kind == "post"]
        assert post_ids == [featured_post.id]


class TestContentRecencyMode(APITestCase):
    def test_browse_mode_includes_posts_and_reels_featured_first(self):
        cat = make_category()
        regular = make_business("Regular Recency")
        make_post(regular, "regular post")
        featured = make_business("Featured Recency", featured=True)
        featured_reel = make_reel(featured, "featured reel")

        response = self.client.get(SEARCH_URL)

        typed = _typed_ids(response.data)
        assert ("reel", featured_reel.id) in typed
        # The featured business's reel sorts ahead of everything regular.
        first_non_business = next(
            (kind, pk) for kind, pk in typed if kind in ("post", "reel", "product")
        )
        assert first_non_business == ("reel", featured_reel.id)


class TestContentCursorPaging(TestCase):
    def test_relevance_cursor_covers_all_four_types_without_gaps_or_dups(self):
        cat = make_category()
        for n in range(3):
            biz = make_business(f"Leather Biz {n}")
            make_product(biz, cat, f"Leather Product {n}")
            make_post(biz, f"leather post {n}")
            make_reel(biz, f"leather reel {n}")

        seen, cursor = [], None
        for _ in range(20):
            result = get_search_results(
                SearchFilters(), q="leather", cursor=cursor, page_size=4
            )
            seen += [(e.content_type, e.id) for e in result["items"]]
            cursor = result["next_cursor"]
            if cursor is None:
                break
        assert len(seen) == len(set(seen)) == 12
        assert {kind for kind, _ in seen} == {
            "business",
            "product",
            "post",
            "reel",
        }
