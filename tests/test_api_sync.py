"""Incremental sync over the JSON API: audio_url and updated_at on list rows, and
GET /episodes?updated_since= (oldest change first, >= cursor semantics)."""
import sqlite3

from fastapi.testclient import TestClient

from podracer.config import Config
from podracer.db import (
    count_episodes,
    get_connection,
    init_db,
    list_episodes,
    save_summary,
    subscribe,
    upsert_episode,
    upsert_podcast,
)
from podracer.models import Chapter, PodcastSummary
from podracer.web.app import create_app
from tests.conftest import feed_ep, set_episode_created_at, set_podcast_subscribed_at


def _summary() -> str:
    return PodcastSummary(
        summary="s", speakers=[], chapters=[Chapter(title="Intro", timestamp="00:00:00", summary="x")],
    ).model_dump_json()


def _seed_timeline(conn: sqlite3.Connection) -> int:
    """Three episodes with known change times; returns the podcast id.

    ep1 first seen Jan 1; ep2 first seen Feb 1; ep3 first seen Jan 15, summarized Mar 1.
    The show was subscribed before any of it (Dec 1), so subscription isn't the latest change.
    """
    pid = upsert_podcast(conn, "Show", None, "https://e/show.xml")
    subscribe(conn, pid)
    set_podcast_subscribed_at(conn, pid, "2025-12-01 00:00:00")
    for guid in ("a", "b", "c"):
        upsert_episode(conn, pid, feed_ep(guid, title=guid.upper(), url=f"https://cdn/{guid}.mp3"))
    for ep_id, created in ((1, "2026-01-01 00:00:00"), (2, "2026-02-01 00:00:00"), (3, "2026-01-15 00:00:00")):
        set_episode_created_at(conn, ep_id, created)
    save_summary(conn, 3, _summary(), "m", "b")
    conn.execute("UPDATE summaries SET created_at = '2026-03-01 00:00:00' WHERE episode_id = 3")
    conn.commit()
    return pid


def test_list_rows_carry_audio_url_and_updated_at(conn):
    _seed_timeline(conn)
    rows = {r.title: r for r in list_episodes(conn, limit=10)}
    assert rows["A"].audio_url == "https://cdn/a.mp3"
    assert rows["A"].updated_at == "2026-01-01 00:00:00"
    assert rows["C"].updated_at == "2026-03-01 00:00:00"  # the summary is the latest change


def test_updated_since_filters_and_orders_oldest_change_first(conn):
    _seed_timeline(conn)
    rows = list_episodes(conn, limit=10, updated_since="2026-01-20 00:00:00")
    assert [r.title for r in rows] == ["B", "C"]          # Feb 1, then Mar 1 (ep3's summary)
    assert count_episodes(conn, updated_since="2026-01-20 00:00:00") == 2


def test_updated_since_is_inclusive_at_the_cursor(conn):
    _seed_timeline(conn)
    rows = list_episodes(conn, limit=10, updated_since="2026-02-01 00:00:00")
    assert [r.title for r in rows] == ["B", "C"]          # re-reads the boundary row, never skips it


def test_resummarizing_moves_an_episode_past_the_cursor(conn):
    _seed_timeline(conn)
    assert [r.title for r in list_episodes(conn, limit=10, updated_since="2026-03-02 00:00:00")] == []
    save_summary(conn, 1, _summary(), "m", "b")           # created_at = now
    assert [r.title for r in list_episodes(conn, limit=10, updated_since="2026-03-02 00:00:00")] == ["A"]


def test_subscribing_brings_the_backlog_into_scope(conn):
    pid = _seed_timeline(conn)
    set_podcast_subscribed_at(conn, pid, "2026-04-01 00:00:00")
    rows = list_episodes(conn, limit=10, updated_since="2026-03-15 00:00:00")
    assert sorted(r.title for r in rows) == ["A", "B", "C"]


# --- route -------------------------------------------------------------------------


def _client(tmp_path) -> TestClient:
    db_path = str(tmp_path / "sync.db")
    conn = get_connection(db_path)
    init_db(conn)
    _seed_timeline(conn)
    conn.close()
    return TestClient(create_app(Config(db_path=db_path)))


def test_route_rows_expose_iso_updated_at_and_audio_url(tmp_path):
    with _client(tmp_path) as client:
        items = {it["title"]: it for it in client.get("/api/v1/episodes").json()["items"]}
        assert items["A"]["audio_url"] == "https://cdn/a.mp3"
        assert items["C"]["updated_at"] == "2026-03-01T00:00:00Z"


def test_route_updated_since_accepts_z_offsets_and_naive(tmp_path):
    with _client(tmp_path) as client:
        def titles(since: str) -> list[str]:
            r = client.get("/api/v1/episodes", params={"updated_since": since})
            assert r.status_code == 200, r.text
            return [it["title"] for it in r.json()["items"]]

        assert titles("2026-01-20T00:00:00Z") == ["B", "C"]
        assert titles("2026-01-20T00:00:00") == ["B", "C"]          # naive = UTC
        assert titles("2026-01-19T19:00:00-05:00") == ["B", "C"]   # same instant
        # A row's own updated_at, fed back as the cursor, includes that row.
        assert titles("2026-03-01T00:00:00Z") == ["C"]


def test_route_updated_since_paginates_with_total(tmp_path):
    with _client(tmp_path) as client:
        body = client.get("/api/v1/episodes", params={"updated_since": "2025-01-01T00:00:00Z", "limit": 2}).json()
        assert body["total"] == 3
        first = [it["title"] for it in body["items"]]
        second = client.get(
            "/api/v1/episodes", params={"updated_since": "2025-01-01T00:00:00Z", "limit": 2, "offset": 2},
        ).json()["items"]
        assert first + [it["title"] for it in second] == ["A", "B", "C"]   # Jan 1, Feb 1, Mar 1


def test_route_invalid_updated_since_is_422(tmp_path):
    with _client(tmp_path) as client:
        assert client.get("/api/v1/episodes", params={"updated_since": "yesterday"}).status_code == 422
