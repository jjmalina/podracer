"""The status badge tells a failed episode apart from never-requested backlog.

episodes.status stays 'pending' when a pipeline gives up, so without the job
history a failed episode read "not processed" — exactly like backlog nobody
asked for.
"""
from fastapi.testclient import TestClient

from podracer.config import Config
from podracer.db import (
    enqueue_episode_pipeline,
    get_connection,
    get_job_states_for_podcast,
    init_db,
    upsert_episode,
    upsert_podcast,
)
from podracer.web.app import create_app
from tests.conftest import feed_ep


def _seed(db_path: str) -> tuple[int, dict[str, int]]:
    """An unsubscribed show with: a failed pipeline (transcribe failed,
    summarize blocked), a pipeline still queued, and untouched backlog."""
    conn = get_connection(db_path)
    init_db(conn)
    pid = upsert_podcast(conn, "Show", None, "https://example.com/feed")
    for guid in ("failed", "queued", "backlog"):
        upsert_episode(conn, pid, feed_ep(guid, title=guid))
    conn.commit()
    ids = {r["guid"]: r["id"] for r in conn.execute("SELECT id, guid FROM episodes")}
    t, s = enqueue_episode_pipeline(conn, ids["failed"]) or (0, 0)
    conn.execute("UPDATE jobs SET status = 'failed', finished_at = datetime('now') WHERE id = ?", (t,))
    conn.execute("UPDATE jobs SET status = 'blocked' WHERE id = ?", (s,))
    enqueue_episode_pipeline(conn, ids["queued"])
    conn.commit()
    conn.close()
    return pid, ids


def test_job_states_report_active_and_last_status(tmp_path):
    db = str(tmp_path / "s.db")
    pid, ids = _seed(db)
    conn = get_connection(db)
    states = get_job_states_for_podcast(conn, pid)
    conn.close()
    assert states[ids["failed"]].active_kind is None
    assert states[ids["failed"]].last_status == "blocked"
    assert states[ids["queued"]].active_kind == "transcribe"
    assert ids["backlog"] not in states


def test_podcast_page_shows_failed_with_retry(tmp_path):
    db = str(tmp_path / "s.db")
    pid, ids = _seed(db)
    with TestClient(create_app(Config(db_path=db))) as client:
        html = client.get(f"/podcasts/{pid}?status=all").text
    # failed row: actionable, labelled failed, hover offers retry
    assert 'class="badge badge-failed badge-action"' in html
    assert ">failed</span>" in html and "retry ▸" in html
    # backlog row: actionable "not processed"; queued row: plain job badge
    assert ">not processed</span>" in html
    assert 'badge-running">transcribe…' in html
    assert html.count("badge-action") == 2


def test_feed_and_episode_page_show_failed(tmp_path):
    db = str(tmp_path / "s.db")
    _, ids = _seed(db)
    with TestClient(create_app(Config(db_path=db))) as client:
        feed = client.get("/?scope=adhoc&status=all").text
        episode = client.get(f"/episodes/{ids['failed']}").text
    assert 'class="badge badge-failed"' in feed
    assert "backlog" not in feed  # never requested -> not in the ad-hoc feed
    assert 'class="badge badge-failed"' in episode
