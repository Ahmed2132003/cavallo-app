"""
Discover feed ranking: interested -> similar -> nearby -> suggestions
(i -> s -> c -> b), followed/own content still excluded, and "never
dry" wrap-around — the same rules the Home Feed follows, minus the
tiers that make no sense for browsing something new.

Timestamps are relative to now() where the freshness window matters,
mirroring test_ranking.py's conventions.
"""

from datetime import timedelta

from django.contrib.contenttypes.models import ContentType
from django.test import TestCase
from django.utils import timezone

from businesses.models import BusinessProfile, CustomerProfile
from categories.models import Category
from content.models import Post
from feed.cursor import PHASE_BACKFILL, encode_cursor
from feed.services import FeedEntry, get_discover_feed
from feed.tests.helpers import make_business, make_customer, make_follow, make_post
from social.models import Like


def hours_ago(hours):
    return timezone.now() - timedelta(hours=hours)


def tiers(result):
    return [(e.tier, e.id) for e in result["items"]]


def make_category(name):
    return Category.objects.create(name=name)


def set_category(business, category):
    BusinessProfile.objects.filter(pk=business.pk).update(category=category)


def set_city(business, city, country="EG"):
    BusinessProfile.objects.filter(pk=business.pk).update(city=city, country=country)


def like(user, post):
    Like.objects.create(
        user=user,
        content_type=ContentType.objects.get_for_model(Post),
        object_id=post.pk,
    )


class DiscoverRankingTestCase(TestCase):
    def setUp(self):
        self.settings_override = self.settings(
            FEED_FOLLOWING_FRESH_DAYS=7, FEED_WRAP_AROUND=False
        )
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)


class TestDiscoverTierOrder(DiscoverRankingTestCase):
    def test_interested_similar_nearby_then_suggestions(self):
        customer = make_customer()
        CustomerProfile.objects.create(
            user=customer, display_name="C", country="EG", city="Cairo"
        )
        fashion = make_category("Discover Fashion")

        # i: a business he liked (not followed). Both its posts serve
        # in tier i, newest first.
        interested = make_business("Interested")
        set_category(interested, fashion)
        old_i_post = make_post(interested, at=hours_ago(50))
        like(customer, old_i_post)
        i_post = make_post(interested, at=hours_ago(1))

        # s: same top category, no direct interest
        similar = make_business("Similar")
        set_category(similar, fashion)
        s_post = make_post(similar, at=hours_ago(2))

        # c: same city/country, other category
        nearby = make_business("Nearby")
        set_city(nearby, "Cairo", "EG")
        c_post = make_post(nearby, at=hours_ago(3))

        # b: everyone else, Featured first
        featured = make_business("Featured", featured=True)
        set_city(featured, "Aswan", "EG")
        b_featured_post = make_post(featured, at=hours_ago(4))
        plain = make_business("Plain")
        set_city(plain, "Aswan", "EG")
        b_plain_post = make_post(plain, at=hours_ago(5))

        result = get_discover_feed(customer, cursor=None, page_size=10)

        assert tiers(result) == [
            ("i", i_post.id),
            ("i", old_i_post.id),
            ("s", s_post.id),
            ("c", c_post.id),
            ("b", b_featured_post.id),
            ("b", b_plain_post.id),
        ]

    def test_followed_and_own_content_never_appears_even_when_similar(self):
        customer = make_customer()
        CustomerProfile.objects.create(
            user=customer, display_name="C", country="EG", city="Cairo"
        )
        fashion = make_category("Discover Exclusions")

        followed = make_business("Followed")
        set_category(followed, fashion)
        set_city(followed, "Cairo", "EG")
        make_follow(customer, followed)
        make_post(followed, at=hours_ago(1))

        own = make_business("Own")
        # The caller is a business owner this time.
        own_post = make_post(own, at=hours_ago(1))

        other = make_business("Other")
        set_city(other, "Aswan", "EG")
        other_post = make_post(other, at=hours_ago(2))

        result = get_discover_feed(customer, cursor=None, page_size=10)
        ids = [e.id for e in result["items"]]
        # The followed business never appears, even though its category
        # and city would otherwise qualify it for tiers s and c. The
        # unrelated owner's business is just another suggestion here.
        assert all(
            entry.obj.business_id != followed.id for entry in result["items"]
        )
        assert set(ids) == {own_post.id, other_post.id}

        result = get_discover_feed(own.user, cursor=None, page_size=10)
        ids = [e.id for e in result["items"]]
        assert other_post.id in ids
        assert all(
            entry.obj.business_id != own.id for entry in result["items"]
        )


class TestDiscoverWrapAround(TestCase):
    def setUp(self):
        self.settings_override = self.settings(
            FEED_FOLLOWING_FRESH_DAYS=7, FEED_WRAP_AROUND=True
        )
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)

    def test_discover_never_runs_dry_and_never_repeats_within_a_page(self):
        customer = make_customer()
        biz = make_business("Wrap Biz")
        posts = [make_post(biz, at=hours_ago(n + 1)) for n in range(3)]
        newest_first = [("post", p.id) for p in posts]  # hours_ago(1) is newest

        keys, cursor = [], None
        for _ in range(4):
            result = get_discover_feed(customer, cursor=cursor, page_size=2)
            page = [(e.content_type, e.id) for e in result["items"]]
            assert len(page) == 2  # every page is full: the feed never ends
            assert len(set(page)) == 2  # no repeat inside one page
            keys.append(page)
            cursor = result["next_cursor"]
            assert cursor is not None

        flat = [key for page in keys for key in page]
        assert set(flat) == set(newest_first)  # only the 3 real posts, cycling
        assert keys[0] == [newest_first[0], newest_first[1]]
        assert keys[3] == keys[0]  # the cycle comes back around exactly

    def test_a_preranking_backfill_cursor_is_still_accepted(self):
        customer = make_customer()
        biz = make_business("Cursor Biz")
        posts = [make_post(biz, at=hours_ago(n + 1)) for n in range(3)]

        # A cursor shaped exactly like the ones pre-ranking Discover
        # issued (phase "b" — the only phase it ever produced).
        legacy_cursor = encode_cursor(
            FeedEntry(
                content_type="post", obj=posts[0], is_featured=False
            ).to_cursor(PHASE_BACKFILL)
        )

        result = get_discover_feed(customer, cursor=legacy_cursor, page_size=10)

        keys = [(e.content_type, e.id) for e in result["items"]]
        # Resumes strictly after the cursor item (the two older posts
        # come first); with wrap-around on, the cursor item then comes
        # round again from the top — the never-dry behaviour.
        assert keys[:2] == [("post", posts[1].id), ("post", posts[2].id)]
        assert keys[2:] == [("post", posts[0].id)]
