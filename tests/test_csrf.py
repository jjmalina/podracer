"""CSRF guard: cross-site state-changing requests are refused.

A form auto-submitted from another site would otherwise be sent with the
user's browser and could queue paid transcription (Summarize / Process).
"""
import pytest
from fastapi.testclient import TestClient
from starlette.datastructures import Headers

from podracer.config import Config
from podracer.db import get_connection, init_db, upsert_episode, upsert_podcast
from podracer.web.app import create_app
from podracer.web.csrf import cross_site_reason
from tests.conftest import feed_ep

HOST = "podracer.example"


def reason(method="POST", host=HOST, **headers):
    hdrs = {"host": host, **{k.replace("_", "-"): v for k, v in headers.items()}}
    return cross_site_reason(method, Headers(hdrs))


@pytest.mark.parametrize("headers", [
    {"sec_fetch_site": "same-origin"},
    {"sec_fetch_site": "none"},                          # typed / bookmarked
    {"sec_fetch_site": "Same-Origin"},                   # header value case
    {"origin": f"https://{HOST}"},                       # older browser, same host
    {"origin": f"http://{HOST}"},                        # scheme differs behind TLS proxy
    {"referer": f"https://{HOST}/podcasts/3?status=all"},
    {"origin": "https://public.example", "x_forwarded_host": "public.example"},  # proxy rewrote Host
    {},                                                  # curl / CLI / script
])
def test_allowed(headers):
    assert reason(**headers) is None


@pytest.mark.parametrize("headers", [
    {"sec_fetch_site": "cross-site"},
    {"sec_fetch_site": "same-site"},                     # sibling subdomain app
    {"sec_fetch_site": "cross-site", "origin": f"https://{HOST}"},  # fetch-site wins
    {"origin": "https://evil.example"},
    {"origin": f"https://{HOST}.evil.example"},          # suffix trick
    {"origin": "null"},                                  # sandboxed iframe / data: URL
    {"referer": "https://evil.example/page"},
])
def test_blocked(headers):
    assert reason(**headers) is not None


@pytest.mark.parametrize(("host", "origin"), [
    ("localhost:8080", "http://localhost:8080"),
    ("127.0.0.1:8080", "http://127.0.0.1:8080"),
    ("[::1]:8080", "http://[::1]:8080"),
    ("PODRACER.example", "https://podracer.example"),    # host case
    (f"{HOST}:443", f"https://{HOST}"),                  # proxy forwards default port
    (HOST, f"https://{HOST}:443"),
    (f"{HOST}:80", f"http://{HOST}"),
])
def test_allowed_local_and_default_ports(host, origin):
    assert reason(host=host, origin=origin) is None


@pytest.mark.parametrize(("host", "headers"), [
    ("localhost:8080", {"origin": "http://localhost:3000"}),       # other app, same machine
    ("localhost:8080", {"origin": "http://localhost"}),            # port 80 != 8080
    ("localhost:8080", {"origin": "http://localhost:80"}),         # :8080 must not be read as :80
    ("localhost:8080", {"sec_fetch_site": "same-site"}),
    (HOST, {"referer": f"https://evil.example/?next=https://{HOST}/"}),  # host only in query
])
def test_blocked_other_port_and_referer_query(host, headers):
    assert reason(host=host, **headers) is not None


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "PROPFIND", "post"])
def test_every_non_safe_method_is_checked(method):
    assert reason(method, sec_fetch_site="cross-site") is not None


@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
def test_safe_methods_never_blocked(method):
    assert reason(method, sec_fetch_site="cross-site", origin="https://evil.example") is None


def _app(tmp_path):
    db = str(tmp_path / "c.db")
    conn = get_connection(db)
    init_db(conn)
    pid = upsert_podcast(conn, "Show", None, "https://example.com/feed")
    upsert_episode(conn, pid, feed_ep("g1"))
    conn.commit()
    conn.close()
    return db, TestClient(create_app(Config(db_path=db)))


def _jobs(db):
    conn = get_connection(db)
    try:
        return conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    finally:
        conn.close()


def test_forged_process_click_is_refused_and_changes_nothing(tmp_path):
    db, client = _app(tmp_path)
    with client:
        resp = client.post("/episodes/1/enqueue",
                           headers={"sec-fetch-site": "cross-site", "origin": "https://evil.example"},
                           follow_redirects=False)
    assert resp.status_code == 403
    assert _jobs(db) == 0


def test_forged_summarize_is_refused_before_any_feed_fetch(tmp_path):
    db, client = _app(tmp_path)
    with client:
        resp = client.post("/search/summarize", data={"feed_url": "https://example.com/feed", "guid": "g1"},
                           headers={"origin": "https://evil.example"}, follow_redirects=False)
    assert resp.status_code == 403
    assert _jobs(db) == 0


def test_own_page_post_still_works(tmp_path):
    db, client = _app(tmp_path)
    with client:
        resp = client.post("/episodes/1/enqueue",
                           headers={"sec-fetch-site": "same-origin", "origin": "http://testserver"},
                           follow_redirects=False)
    assert resp.status_code == 303
    assert _jobs(db) >= 1


def test_cross_site_get_is_unaffected(tmp_path):
    _, client = _app(tmp_path)
    with client:
        assert client.get("/", headers={"sec-fetch-site": "cross-site"}).status_code == 200
