"""A show is one row however its feed URL is spelled.

Search results, pasted links and the CLI can hand us the same feed as
http vs https, with or without 'www.' or a trailing slash. Matching on the
raw string created a second (unsubscribed) copy of a show you already
follow, which the worker then synced twice.
"""
import pytest

from podracer.db import get_podcast_by_feed_url, subscribe, upsert_podcast
from podracer.db.podcasts import feed_url_key


@pytest.mark.parametrize("variant", [
    "https://example.com/feed/podcast/",
    "https://example.com/feed/podcast",
    "http://example.com/feed/podcast/",
    "https://www.example.com/feed/podcast/",
    "https://EXAMPLE.com/feed/podcast/",
    "https://example.com:443/feed/podcast/",
    "  https://example.com/feed/podcast/ ",
])
def test_equivalent_spellings_share_one_show(conn, variant):
    pid = upsert_podcast(conn, "Show", None, "https://example.com/feed/podcast/")
    subscribe(conn, pid)

    assert upsert_podcast(conn, "Show (renamed)", "A", variant) == pid
    assert conn.execute("SELECT COUNT(*) FROM podcasts").fetchone()[0] == 1
    row = conn.execute("SELECT title, subscribed, feed_url FROM podcasts").fetchone()
    assert row["title"] == "Show (renamed)"           # metadata refreshed
    assert row["subscribed"] == 1                      # subscription untouched
    assert row["feed_url"] == "https://example.com/feed/podcast/"  # first spelling kept
    found = get_podcast_by_feed_url(conn, variant)
    assert found is not None and found.id == pid


@pytest.mark.parametrize("a, b", [
    ("https://example.com/feed?show=1", "https://example.com/feed?show=2"),
    ("https://example.com/Feed", "https://example.com/feed"),
    ("https://example.com/a", "https://example.com/b"),
    ("https://example.com:8080/feed", "https://example.com/feed"),
])
def test_different_feeds_stay_different(a, b):
    assert feed_url_key(a) != feed_url_key(b)


def test_unknown_feed_is_none(conn):
    upsert_podcast(conn, "Show", None, "https://example.com/feed")
    assert get_podcast_by_feed_url(conn, "https://other.example/feed") is None
