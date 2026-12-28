"""GET /api/v1/episodes?scope=: the home feed's scopes over the JSON API, so a
client can sync ad hoc episodes (one-off summaries of shows you don't follow)
without the rest of those shows' back catalogues."""
import sqlite3

from fastapi.testclient import TestClient

from podracer.config import Config
from podracer.db import (
    count_episodes,
    get_connection,
    init_db,
    list_episodes,
    subscribe,
    upsert_episode,
    upsert_podcast,
)
from podracer.web.app import create_app
from tests.conftest import feed_ep


def _seed(conn: sqlite3.Connection) -> None:
    """A subscribed show with one episode; an unsubscribed show with one episode
    summarized ad hoc and two the sync merely listed (one of which has a job)."""
    followed = upsert_podcast(conn, "Followed", None, "https://e/followed.xml")
    subscribe(conn, followed)
    upsert_episode(conn, followed, feed_ep("f1", title="Followed 1"))
    other = upsert_podcast(conn, "Other", None, "https://e/other.xml")
    for guid, title in (("o1", "Ad hoc"), ("o2", "Backlog"), ("o3", "Queued ad hoc")):
        upsert_episode(conn, other, feed_ep(guid, title=title))
    conn.execute("UPDATE episodes SET status = 'summarized' WHERE title = 'Ad hoc'")
    conn.execute(
        "INSERT INTO jobs (episode_id, kind) "
        "SELECT id, 'download' FROM episodes WHERE title = 'Queued ad hoc'"
    )
    conn.commit()


def _titles(conn, **kw) -> set[str]:
    return {r.title for r in list_episodes(conn, limit=50, **kw)}


def test_scopes_match_the_home_feed(conn):
    _seed(conn)
    assert _titles(conn, scope="subscribed") == {"Followed 1"}
    assert _titles(conn, scope="adhoc") == {"Ad hoc", "Queued ad hoc"}
    assert _titles(conn, scope="all") == {"Followed 1", "Ad hoc", "Queued ad hoc"}
    assert count_episodes(conn, scope="all") == 3


def test_without_scope_the_subscribed_flag_still_applies(conn):
    _seed(conn)
    assert _titles(conn) == {"Followed 1"}
    assert _titles(conn, subscribed_only=False) == {"Followed 1", "Ad hoc", "Backlog", "Queued ad hoc"}


def _client(tmp_path) -> TestClient:
    db_path = str(tmp_path / "api.db")
    conn = get_connection(db_path)
    init_db(conn)
    _seed(conn)
    conn.close()
    return TestClient(create_app(Config(db_path=db_path)))


def test_route_scope_overrides_subscribed(tmp_path):
    with _client(tmp_path) as client:
        def titles(**params) -> set[str]:
            r = client.get("/api/v1/episodes", params=params)
            assert r.status_code == 200, r.text
            return {it["title"] for it in r.json()["items"]}

        assert titles() == {"Followed 1"}
        assert titles(scope="all", subscribed="true") == {"Followed 1", "Ad hoc", "Queued ad hoc"}
        assert titles(scope="adhoc") == {"Ad hoc", "Queued ad hoc"}
        assert client.get("/api/v1/episodes", params={"scope": "everything"}).status_code == 422
