import pytest


@pytest.fixture(autouse=True)
def _legacy_following_window(settings):
    """The original feed tests use 2026-01-01 timestamps and expect every
    followed item in the first tier. None = no freshness window. The
    ranking tests set FEED_FOLLOWING_FRESH_DAYS / FEED_WRAP_AROUND themselves."""
    settings.FEED_FOLLOWING_FRESH_DAYS = None
    settings.FEED_WRAP_AROUND = False
