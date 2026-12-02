"""
Search relevance: typo tolerance (pg_trgm), relevance before "featured",
and the personal category boost.
"""

from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from businesses.models import BusinessProfile
from categories.models import Category
from search.services import SearchFilters, get_search_results
from search.tests.test_api import make_business, make_category, make_product

SEARCH_URL = reverse("search")


def _names(response_data):
    """Ordered list of result names (the shared helper returns a set)."""
    return [
        item.get("business_name") or item.get("name")
        for item in response_data["items"]
    ]


def make_featured(name):
    business = make_business(name)
    BusinessProfile.objects.filter(pk=business.pk).update(
        is_featured=True, is_featured_effective=True
    )
    business.refresh_from_db()
    return business


class TestTypoTolerance(APITestCase):
    def test_misspelled_business_and_product_are_found(self):
        cat = make_category()
        biz = make_business("Leather World")
        make_product(biz, cat, "Leather Bag")

        response = self.client.get(SEARCH_URL, {"q": "leathr"})

        assert response.status_code == status.HTTP_200_OK
        names = _names(response.data)
        assert "Leather World" in names
        assert "Leather Bag" in names

    def test_unrelated_word_still_matches_nothing(self):
        make_business("Leather World")

        response = self.client.get(SEARCH_URL, {"q": "zzqxv"})

        assert response.status_code == status.HTTP_200_OK
        assert _names(response.data) == []


class TestRelevanceBeforeFeatured(APITestCase):
    def test_exact_name_match_beats_unrelated_featured_partial(self):
        make_featured("Shoes Palace Leather Outlet Deluxe")
        exact = make_business("Leather")

        response = self.client.get(SEARCH_URL, {"q": "leather"})

        names = _names(response.data)
        assert names.index("Leather") < names.index(
            "Shoes Palace Leather Outlet Deluxe"
        )
        assert exact.business_name == "Leather"

    def test_featured_wins_only_as_a_tie_break(self):
        make_business("Leather Plain")
        make_featured("Leather Boost")

        response = self.client.get(SEARCH_URL, {"q": "leather"})

        names = _names(response.data)
        assert set(names) == {"Leather Plain", "Leather Boost"}
        assert names[0] == "Leather Boost"


class TestInterestBoostAndPaging(APITestCase):
    def test_category_boost_lifts_matching_business(self):
        boosted_cat = Category.objects.create(name="Search Boost Cat")
        plain = make_business("Leather One")
        boosted = make_business("Leather Two")
        BusinessProfile.objects.filter(pk=boosted.pk).update(category=boosted_cat)

        result = get_search_results(
            SearchFilters(), q="leather", boost_category_ids=(boosted_cat.id,)
        )

        ids = [e.id for e in result["items"] if e.content_type == "business"]
        assert ids == [boosted.id, plain.id]

    def test_relevance_cursor_has_no_gaps_or_duplicates(self):
        for n in range(7):
            make_business(f"Leather Shop {n}")
        make_featured("Leather Featured")

        seen, cursor = [], None
        for _ in range(10):
            result = get_search_results(
                SearchFilters(), q="leather", cursor=cursor, page_size=3
            )
            seen += [(e.content_type, e.id) for e in result["items"]]
            cursor = result["next_cursor"]
            if cursor is None:
                break
        assert len(seen) == len(set(seen)) == 8
