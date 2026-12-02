"""
Feed ranking tiers: follows -> interested -> similar -> nearby ->
suggestions -> older follows -> own content, and "never dry".

Timestamps are relative to now() because the freshness window of the
following tier is relative to now().
"""

import uuid
from datetime import timedelta

from django.contrib.contenttypes.models import ContentType
from django.test import TestCase
from django.utils import timezone

from analytics.models import ContentViewEvent
from analytics.tracking import build_viewer_key
from businesses.models import BusinessProfile, CustomerProfile
from categories.models import Category
from content.models import Post
from feed.cursor import decode_cursor
from feed.services import get_home_feed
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


class TestTierOrder(TestCase):
    def setUp(self):
        self.settings_override = self.settings(
            FEED_FOLLOWING_FRESH_DAYS=7, FEED_WRAP_AROUND=False
        )
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)

    def test_full_order(self):
        customer = make_customer()
        CustomerProfile.objects.create(
            user=customer, display_name="C", country="EG", city="Cairo"
        )
        fashion = make_category("Rank Fashion")

        followed = make_business("Followed")
        set_category(followed, fashion)
        make_follow(customer, followed)
        old_followed = make_post(followed, at=hours_ago(24 * 30))  # tier r
        new_followed = make_post(followed, at=hours_ago(5))  # tier f

        interested = make_business("Interested")
        liked_post = make_post(interested, at=hours_ago(50))
        like(customer, liked_post)  # tier i (his liked business)
        fresh_from_interested = make_post(interested, at=hours_ago(1))

        similar = make_business("Similar")
        set_category(similar, fashion)
        similar_post = make_post(similar, at=hours_ago(60))  # tier s

        nearby = make_business("Nearby")
        set_city(nearby, "Cairo")
        nearby_post = make_post(nearby, at=hours_ago(70))  # tier c

        other = make_business("Other")
        other_post = make_post(other, at=hours_ago(80))  # tier b

        result = get_home_feed(customer, cursor=None, page_size=50)

        assert tiers(result) == [
            ("f", new_followed.id),
            ("i", fresh_from_interested.id),
            ("i", liked_post.id),
            ("s", similar_post.id),
            ("c", nearby_post.id),
            ("b", other_post.id),
            ("r", old_followed.id),
        ]

    def test_view_events_count_as_interest(self):
        customer = make_customer()
        watched = make_business("Watched")
        watched_post = make_post(watched, at=hours_ago(30))
        stranger = make_business("Stranger")
        stranger_post = make_post(stranger, at=hours_ago(2))
        ContentViewEvent.objects.create(
            event_id=uuid.uuid4(),
            viewer_key=build_viewer_key(user=customer, anon_id=None),
            content_kind="post",
            object_id=watched_post.pk,
            business=watched,
            occurred_at=timezone.now(),
            view_date=timezone.now().date(),
        )

        result = get_home_feed(customer, cursor=None, page_size=10)

        # Older, but from a business he watched -> before the newer stranger.
        assert tiers(result) == [("i", watched_post.id), ("b", stranger_post.id)]

    def test_similar_uses_category_of_followed_business(self):
        customer = make_customer()
        shoes = make_category("Rank Shoes")
        bags = make_category("Rank Bags")
        followed = make_business("Followed")
        set_category(followed, shoes)
        make_follow(customer, followed)
        same = make_business("SameCategory")
        set_category(same, shoes)
        different = make_business("DifferentCategory")
        set_category(different, bags)
        same_post = make_post(same, at=hours_ago(40))
        different_post = make_post(different, at=hours_ago(1))

        result = get_home_feed(customer, cursor=None, page_size=10)

        assert tiers(result) == [("s", same_post.id), ("b", different_post.id)]

    def test_new_user_without_signals_still_gets_content(self):
        customer = make_customer()
        a = make_business("A")
        post = make_post(a, at=hours_ago(3))

        result = get_home_feed(customer, cursor=None, page_size=10)

        assert tiers(result) == [("b", post.id)]

    def test_own_content_is_served_last_not_never(self):
        own = make_business("Own")
        # the business user is the owner of `own`
        owner = own.user
        stranger = make_business("Stranger")
        stranger_post = make_post(stranger, at=hours_ago(50))
        own_post = make_post(own, at=hours_ago(1))

        result = get_home_feed(owner, cursor=None, page_size=10)

        # same city as the owner -> nearby tier; own content always last
        assert tiers(result) == [("c", stranger_post.id), ("o", own_post.id)]

    def test_no_duplicates_or_gaps_across_all_tiers_and_page_sizes(self):
        customer = make_customer()
        CustomerProfile.objects.create(
            user=customer, display_name="C", country="EG", city="Cairo"
        )
        cat = make_category("Rank Paging")
        followed = make_business("F")
        set_category(followed, cat)
        make_follow(customer, followed)
        interested = make_business("I")
        similar = make_business("S")
        set_category(similar, cat)
        nearby = make_business("N")
        set_city(nearby, "Cairo")
        other = make_business("O")
        for n, biz in enumerate((followed, interested, similar, nearby, other)):
            for k in range(4):
                make_post(biz, at=hours_ago(2 + n * 10 + k))
        make_post(followed, at=hours_ago(24 * 20))
        make_post(followed, at=hours_ago(24 * 21))
        like(customer, Post.objects.filter(business=interested).first())

        full = get_home_feed(customer, cursor=None, page_size=50)
        expected = [(e.content_type, e.id) for e in full["items"]]
        assert len(expected) == len(set(expected)) == 22

        for page_size in (1, 2, 3, 5, 7, 22):
            collected, cursor = [], None
            for _ in range(len(expected) + 3):
                page = get_home_feed(customer, cursor=cursor, page_size=page_size)
                if not page["items"]:
                    break
                collected += [(e.content_type, e.id) for e in page["items"]]
                cursor = page["next_cursor"]
                if cursor is None:
                    break
            assert collected == expected, f"page_size={page_size}"


class TestNeverDry(TestCase):
    def test_wraps_around_instead_of_ending(self):
        with self.settings(FEED_WRAP_AROUND=True, FEED_FOLLOWING_FRESH_DAYS=7):
            customer = make_customer()
            biz = make_business("Only")
            posts = [make_post(biz, at=hours_ago(h)) for h in (3, 2, 1)]

            page1 = get_home_feed(customer, cursor=None, page_size=2)
            assert len(page1["items"]) == 2 and page1["next_cursor"]
            page2 = get_home_feed(customer, cursor=page1["next_cursor"], page_size=2)
            page3 = get_home_feed(customer, cursor=page2["next_cursor"], page_size=2)

            for page in (page2, page3):
                assert page["items"], "feed ran dry"
                keys = [(e.content_type, e.id) for e in page["items"]]
                assert len(keys) == len(set(keys))
            # everything on the platform was served at least once
            served = {e.id for p in (page1, page2, page3) for e in p["items"]}
            assert served == {p.id for p in posts}

    def test_first_page_never_repeats_itself(self):
        with self.settings(FEED_WRAP_AROUND=True):
            customer = make_customer()
            biz = make_business("Only")
            make_post(biz, at=hours_ago(2))
            make_post(biz, at=hours_ago(1))

            page = get_home_feed(customer, cursor=None, page_size=10)

            assert len(page["items"]) == 2
            assert page["next_cursor"] is None

    def test_cursor_phase_is_a_tier_letter(self):
        with self.settings(FEED_WRAP_AROUND=False):
            customer = make_customer()
            biz = make_business("Only")
            for h in (3, 2, 1):
                make_post(biz, at=hours_ago(h))
            page = get_home_feed(customer, cursor=None, page_size=2)
            assert decode_cursor(page["next_cursor"]).phase == "b"
