"""Ad-hoc show lifecycle: dead feeds stop syncing, and a show can be removed.

The worker syncs ad-hoc shows (so their episode list stays current), which
means a feed that has died would be fetched — and logged/alerted — every
interval forever. An ad-hoc feed failing for DEAD_FEED_PAUSE_DAYS is skipped
until a manual Sync succeeds. Subscribed shows are never paused.
"""
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import podracer.process as process_mod
from podracer.config import Config
from podracer.db import (
    enqueue_episode_pipeline,
    get_connection,
    get_podcast,
    get_podcasts_to_sync,
    init_db,
    is_sync_paused,
    record_sync_failure,
    save_summary,
    save_transcript,
    set_podcast_tags,
    subscribe,
    update_podcast_synced,
    upsert_episode,
    upsert_podcast,
)
from podracer.download import delete_media_files
from podracer.models import FeedMetadata
from podracer.web.app import create_app
from podracer.worker import Worker
from tests.conftest import feed_ep


def _failing_since(conn, pid: int, ts: str, last_failed: str | None = None) -> None:
    """Failing since ``ts``; last attempt failed at ``last_failed`` (default: now)."""
    conn.execute(
        "UPDATE podcasts SET sync_failing_since = ?, last_sync_error = 'x', "
        "last_sync_failed_at = COALESCE(?, datetime('now')) WHERE id = ?",
        (ts, last_failed, pid),
    )
    conn.commit()


def test_failure_run_keeps_first_timestamp_and_success_clears_it(conn):
    pid = upsert_podcast(conn, "P", None, "https://e/f.xml")
    record_sync_failure(conn, pid, "ConnectError: boom")
    first = get_podcast(conn, pid).sync_failing_since
    _failing_since(conn, pid, "2020-01-01 00:00:00")
    record_sync_failure(conn, pid, "ConnectError: again")
    p = get_podcast(conn, pid)
    assert first is not None
    assert p.sync_failing_since == "2020-01-01 00:00:00"   # run start is kept
    assert p.last_sync_error == "ConnectError: again"       # latest error shown
    update_podcast_synced(conn, pid)
    p = get_podcast(conn, pid)
    assert p.sync_failing_since is None and p.last_sync_error is None


def test_only_long_dead_adhoc_feeds_are_skipped(conn):
    dead_adhoc = upsert_podcast(conn, "dead adhoc", None, "https://e/1.xml")
    flaky_adhoc = upsert_podcast(conn, "flaky adhoc", None, "https://e/2.xml")
    dead_sub = upsert_podcast(conn, "dead sub", None, "https://e/3.xml")
    healthy = upsert_podcast(conn, "healthy", None, "https://e/4.xml")
    subscribe(conn, dead_sub)
    _failing_since(conn, dead_adhoc, "2020-01-01 00:00:00")
    _failing_since(conn, dead_sub, "2020-01-01 00:00:00")
    record_sync_failure(conn, flaky_adhoc, "x")  # failing, but only just now

    ids = {p.id for p in get_podcasts_to_sync(conn)}
    assert ids == {flaky_adhoc, dead_sub, healthy}
    assert is_sync_paused(conn, dead_adhoc)
    assert not is_sync_paused(conn, dead_sub)


def test_dead_adhoc_feed_is_retried_once_a_day(conn):
    """A paused feed isn't abandoned: once its last failed attempt is over a
    day old it's fetched again, so an outage on our side heals by itself."""
    pid = upsert_podcast(conn, "dead adhoc", None, "https://e/1.xml")
    _failing_since(conn, pid, "2020-01-01 00:00:00", last_failed="2020-01-05 00:00:00")
    assert pid in {p.id for p in get_podcasts_to_sync(conn)}
    record_sync_failure(conn, pid, "still dead")           # retry failed -> paused again
    assert pid not in {p.id for p in get_podcasts_to_sync(conn)}
    assert get_podcast(conn, pid).sync_failing_since == "2020-01-01 00:00:00"


def test_record_sync_failure_never_raises(tmp_path):
    """It runs inside error handlers; if the DB itself is the problem it must
    log and return, not abort the worker's sync pass or 500 a request."""
    conn = get_connection(str(tmp_path / "x.db"))
    init_db(conn)
    pid = upsert_podcast(conn, "P", None, "https://e/f.xml")
    conn.close()
    record_sync_failure(conn, pid, "boom")  # closed connection: must not raise


def test_worker_records_failures(conn, monkeypatch):
    pid = upsert_podcast(conn, "P", None, "https://e/f.xml")

    def boom(url, limit=None):
        raise RuntimeError("feed gone")

    monkeypatch.setattr(process_mod, "fetch_feed", boom)
    Worker(conn, Config())._sync_feeds()
    p = get_podcast(conn, pid)
    assert p.sync_failing_since is not None
    assert p.last_sync_error == "RuntimeError: feed gone"


def _seed_two_shows(db_path: str, media: Path) -> tuple[int, int]:
    """'gone' (ad hoc, with every kind of dependent row + files) and 'keep'."""
    conn = get_connection(db_path)
    init_db(conn)
    gone = upsert_podcast(conn, "Gone", None, "https://e/gone.xml")
    keep = upsert_podcast(conn, "Keep", None, "https://e/keep.xml")
    set_podcast_tags(conn, gone, ["Science"])
    for pid, guid in ((gone, "g1"), (gone, "g2"), (keep, "k1")):
        upsert_episode(conn, pid, feed_ep(guid))
    conn.commit()
    ids = {r["guid"]: r["id"] for r in conn.execute("SELECT id, guid FROM episodes")}
    for guid in ("g1", "k1"):
        enqueue_episode_pipeline(conn, ids[guid])
        save_transcript(conn, ids[guid], "text", "b")
        save_summary(conn, ids[guid], '{"summary": "x"}', "m", "b")
    (media / "gone").mkdir(parents=True)
    (media / "keep").mkdir(parents=True)
    (media / "gone" / "g1.mp3").write_bytes(b"a")
    (media / "gone" / "cover.jpg").write_bytes(b"c")
    (media / "keep" / "k1.mp3").write_bytes(b"k")
    conn.execute("UPDATE episodes SET local_path = 'gone/g1.mp3' WHERE id = ?", (ids["g1"],))
    conn.execute("UPDATE episodes SET local_path = 'keep/k1.mp3' WHERE id = ?", (ids["k1"],))
    conn.execute("UPDATE podcasts SET artwork_path = 'gone/cover.jpg' WHERE id = ?", (gone,))
    conn.commit()
    conn.close()
    return gone, keep


def _counts(db_path: str) -> dict[str, int]:
    conn = get_connection(db_path)
    try:
        return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("podcasts", "episodes", "jobs", "summaries", "transcripts", "podcast_tags")}
    finally:
        conn.close()


def test_remove_deletes_the_show_its_rows_and_files_only(tmp_path):
    db, media = str(tmp_path / "r.db"), tmp_path / "media"
    gone, keep = _seed_two_shows(db, media)
    with TestClient(create_app(Config(db_path=db, media_dir=str(media)))) as client:
        resp = client.post(f"/podcasts/{gone}/remove", follow_redirects=False)
    assert resp.status_code == 303 and resp.headers["location"] == "/podcasts"
    # Only Keep's rows remain: 1 show, 1 episode, its 2 jobs, summary, transcript.
    assert _counts(db) == {"podcasts": 1, "episodes": 1, "jobs": 2, "summaries": 1,
                           "transcripts": 1, "podcast_tags": 0}
    assert not (media / "gone").exists()           # files + emptied folder gone
    assert (media / "keep" / "k1.mp3").exists()    # other show untouched


def test_remove_keeps_files_another_show_still_uses(tmp_path):
    """Media paths are title slugs, so a same-titled show (e.g. the same
    podcast re-added under a new feed URL) shares files. Removing one copy
    must not delete audio/cover the other still references."""
    db, media = str(tmp_path / "r.db"), tmp_path / "media"
    gone, keep = _seed_two_shows(db, media)
    conn = get_connection(db)
    k1 = conn.execute("SELECT id FROM episodes WHERE guid = 'k1'").fetchone()[0]
    conn.execute("UPDATE episodes SET local_path = 'gone/g1.mp3' WHERE id = ?", (k1,))
    conn.execute("UPDATE podcasts SET artwork_path = 'gone/cover.jpg' WHERE id = ?", (keep,))
    conn.commit()
    conn.close()
    with TestClient(create_app(Config(db_path=db, media_dir=str(media)))) as client:
        client.post(f"/podcasts/{gone}/remove", follow_redirects=False)
    assert (media / "gone" / "g1.mp3").exists()
    assert (media / "gone" / "cover.jpg").exists()
    assert _counts(db)["podcasts"] == 1


def test_remove_refuses_subscribed_and_running(tmp_path):
    db, media = str(tmp_path / "r.db"), tmp_path / "media"
    gone, keep = _seed_two_shows(db, media)
    conn = get_connection(db)
    subscribe(conn, keep)
    g2 = conn.execute("SELECT id FROM episodes WHERE guid = 'g2'").fetchone()[0]
    enqueue_episode_pipeline(conn, g2)
    conn.execute("UPDATE jobs SET status = 'running' WHERE episode_id = ? AND kind = 'transcribe'", (g2,))
    conn.commit()
    conn.close()
    before = _counts(db)
    with TestClient(create_app(Config(db_path=db, media_dir=str(media)))) as client:
        sub = client.post(f"/podcasts/{keep}/remove", follow_redirects=False)
        busy = client.post(f"/podcasts/{gone}/remove", follow_redirects=False)
    assert sub.headers["location"].endswith("flash=unsubscribe-first")
    assert busy.headers["location"].endswith("flash=busy")
    assert _counts(db) == before


def test_remove_button_only_on_adhoc_shows(tmp_path):
    db, media = str(tmp_path / "r.db"), tmp_path / "media"
    gone, keep = _seed_two_shows(db, media)
    conn = get_connection(db)
    subscribe(conn, keep)
    conn.close()
    with TestClient(create_app(Config(db_path=db, media_dir=str(media)))) as client:
        assert "Remove show" in client.get(f"/podcasts/{gone}").text
        assert "Remove show" not in client.get(f"/podcasts/{keep}").text


@pytest.mark.parametrize("evil", ["../outside.txt", "/../outside.txt", "gone/../../outside.txt"])
def test_media_delete_never_leaves_media_dir(tmp_path, evil):
    media = tmp_path / "media"
    media.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("keep me")
    assert delete_media_files(str(media), [evil]) == 0
    assert outside.exists()


def test_manual_sync_failure_records_and_shows_it(tmp_path, monkeypatch):
    db = str(tmp_path / "s.db")
    conn = get_connection(db)
    init_db(conn)
    pid = upsert_podcast(conn, "P", None, "https://e/f.xml")
    conn.close()

    def boom(url, limit=None):
        raise RuntimeError("feed gone")

    monkeypatch.setattr(process_mod, "fetch_feed", boom)
    with TestClient(create_app(Config(db_path=db))) as client:
        resp = client.post(f"/podcasts/{pid}/sync")
    assert resp.status_code == 200
    assert "Sync failed: RuntimeError: feed gone" in resp.text

    meta = FeedMetadata(title="P", feed_url="https://e/f.xml")
    monkeypatch.setattr(process_mod, "fetch_feed", lambda url, limit=None: (meta, [feed_ep("a")]))
    with TestClient(create_app(Config(db_path=db))) as client:
        client.post(f"/podcasts/{pid}/sync")
    conn = get_connection(db)
    assert get_podcast(conn, pid).sync_failing_since is None   # recovered
    conn.close()
