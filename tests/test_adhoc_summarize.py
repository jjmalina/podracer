"""Ad-hoc summarize: queue one episode of a show without subscribing.

The contract: the show is recorded unsubscribed (the worker keeps syncing its
episode list but never auto-queues from it), its recent episodes are listed
like a sync would, and the pipeline is queued for the chosen episode only. A
show you already follow stays subscribed.
"""
from fastapi.testclient import TestClient

import podracer.web.routes.search as search_routes
from podracer.config import Config
from podracer.db import (
    find_new_episodes,
    get_connection,
    init_db,
    save_summary,
    subscribe,
    upsert_episode,
    upsert_podcast,
)
from podracer.models import FeedMetadata
from podracer.web.app import create_app
from tests.conftest import feed_ep

FEED = "https://example.com/feed.xml"


def _fake_feed(monkeypatch):
    meta = FeedMetadata(title="Show", author="A", feed_url=FEED, categories=["Science"])
    eps = [feed_ep("g3", title="Newest"), feed_ep("g2", title="Middle"), feed_ep("g1", title="Oldest")]
    monkeypatch.setattr(search_routes, "fetch_feed", lambda url, limit=None: (meta, eps))
    monkeypatch.setattr(search_routes, "validate_external_url", lambda url: None)
    monkeypatch.setattr(search_routes, "ensure_artwork_cached", lambda *a, **k: None)


def _client(db_path: str) -> TestClient:
    return TestClient(create_app(Config(db_path=db_path)))


def _query(db_path: str, sql: str, *params):
    conn = get_connection(db_path)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def test_summarize_queues_only_the_chosen_episode_unsubscribed(tmp_path, monkeypatch):
    _fake_feed(monkeypatch)
    db = str(tmp_path / "a.db")
    with _client(db) as client:
        resp = client.post("/search/summarize", data={"feed_url": FEED, "guid": "g3"},
                           follow_redirects=False)
        assert resp.status_code == 303
        g3_id = _query(db, "SELECT id FROM episodes WHERE guid = 'g3'")[0][0]
        assert resp.headers["location"] == f"/episodes/{g3_id}?flash=enqueued"

        # Same click again doesn't double-queue.
        again = client.post("/search/summarize", data={"feed_url": FEED, "guid": "g3"},
                            follow_redirects=False)
        assert again.headers["location"] == f"/episodes/{g3_id}?flash=already-queued"

        # It shows up in the feed's ad-hoc scope and under "Ad hoc" in the library.
        assert "Newest" in client.get("/?scope=adhoc&status=all").text
        assert "Newest" not in client.get("/?scope=subscribed&status=all").text
        assert "Ad hoc" in client.get("/podcasts").text

    assert [tuple(r) for r in _query(db, "SELECT subscribed, subscribed_at FROM podcasts")] == [(0, None)]
    assert {r["guid"] for r in _query(db, "SELECT guid FROM episodes")} == {"g1", "g2", "g3"}
    queued = {(r["guid"], r["kind"]) for r in _query(
        db, "SELECT e.guid AS guid, j.kind AS kind FROM jobs j JOIN episodes e ON e.id = j.episode_id")}
    assert queued == {("g3", "transcribe"), ("g3", "summarize")}

    conn = get_connection(db)
    try:
        assert find_new_episodes(conn) == []  # the worker never auto-queues an ad-hoc show
    finally:
        conn.close()


def test_summarize_keeps_existing_subscription(tmp_path, monkeypatch):
    _fake_feed(monkeypatch)
    db = str(tmp_path / "b.db")
    conn = get_connection(db)
    init_db(conn)
    subscribe(conn, upsert_podcast(conn, "Show", None, FEED))
    conn.close()
    with _client(db) as client:
        client.post("/search/summarize", data={"feed_url": FEED, "guid": "g1"}, follow_redirects=False)
    assert _query(db, "SELECT subscribed FROM podcasts")[0][0] == 1


def test_summarize_already_summarized_just_opens_it(tmp_path, monkeypatch):
    _fake_feed(monkeypatch)
    db = str(tmp_path / "c.db")
    conn = get_connection(db)
    init_db(conn)
    pid = upsert_podcast(conn, "Show", None, FEED)
    upsert_episode(conn, pid, feed_ep("g2", title="Middle"))
    save_summary(conn, 1, '{"summary": "x"}', "m", "b")
    conn.commit()
    conn.close()
    with _client(db) as client:
        resp = client.post("/search/summarize", data={"feed_url": FEED, "guid": "g2"},
                           follow_redirects=False)
    assert resp.headers["location"] == "/episodes/1"
    assert _query(db, "SELECT COUNT(*) FROM jobs")[0][0] == 0


def test_summarize_unknown_guid_404s(tmp_path, monkeypatch):
    _fake_feed(monkeypatch)
    with _client(str(tmp_path / "d.db")) as client:
        resp = client.post("/search/summarize", data={"feed_url": FEED, "guid": "nope"})
    assert resp.status_code == 404


def test_browse_marks_queued_and_summarized_episodes(tmp_path, monkeypatch):
    _fake_feed(monkeypatch)
    db = str(tmp_path / "e.db")
    with _client(db) as client:
        client.post("/search/summarize", data={"feed_url": FEED, "guid": "g3"}, follow_redirects=False)
        html = client.get("/search/browse", params={"feed_url": FEED}).text
    g3_id = _query(db, "SELECT id FROM episodes WHERE guid = 'g3'")[0][0]
    # g3 is in flight -> a job badge, not a button; the other two keep the button.
    assert f'class="badge badge-running" href="/episodes/{g3_id}"' in html
    assert html.count('name="guid"') == 2


def test_status_badge_separates_queued_from_never_requested(tmp_path, monkeypatch):
    """'pending' covers both a queued episode and backlog a sync merely listed;
    the podcast page must not show the backlog as if it were about to run."""
    _fake_feed(monkeypatch)
    db = str(tmp_path / "f.db")
    conn = get_connection(db)
    init_db(conn)
    pid = upsert_podcast(conn, "Show", None, FEED)
    upsert_episode(conn, pid, feed_ep("g1", title="Oldest"))  # listed, never requested
    conn.commit()
    conn.close()
    with _client(db) as client:
        client.post("/search/summarize", data={"feed_url": FEED, "guid": "g3"}, follow_redirects=False)
        html = client.get(f"/podcasts/{pid}?status=all").text
        feed_html = client.get("/?scope=all&status=pending").text
    assert html.count("not processed</span>") == 2  # g1 (pre-existing) + g2 (listed)
    assert "transcribe…</span>" in html
    assert ">pending</span>" not in html
    assert "transcribe…</span>" in feed_html
