"""DNS-rebinding guard: requests for a Host we don't know are refused.

A rebound attacker page sends ``Host: attacker.example`` with a matching
Origin and ``Sec-Fetch-Site: same-origin``, so the CSRF check passes it; only
the Host header gives it away.
"""
import pytest
from fastapi.testclient import TestClient

from podracer import config as config_mod
from podracer.config import Config, load_config
from podracer.db import get_connection, init_db, upsert_episode, upsert_podcast
from podracer.web.app import create_app
from podracer.web.hosts import normalize_allowed_hosts, untrusted_host
from tests.conftest import feed_ep

PUBLIC = "podracer.example.com"
ALLOWED = normalize_allowed_hosts([PUBLIC])


@pytest.mark.parametrize("host", [
    PUBLIC,
    f"{PUBLIC}:443",
    "PODRACER.Example.com",
    f"{PUBLIC}.",                 # trailing-dot FQDN
    "localhost:8080",
    "127.0.0.1:8080",
    "192.168.1.20:8080",          # LAN IP, e.g. a monitor or curl on the box
    "[::1]:8080",
    "[fe80::1]",
    "mybox",                      # bare machine name
    "testserver",                 # Starlette's TestClient
])
def test_known_hosts_pass(host):
    assert untrusted_host(host, ALLOWED) is None


@pytest.mark.parametrize("host", [
    "attacker.example:8080",
    "attacker.example",
    f"{PUBLIC}.attacker.example",  # suffix trick
    f"evil{PUBLIC}",
    "127.0.0.1.nip.io",            # wildcard DNS naming an IP
    "localhost.attacker.example",
])
def test_unknown_hosts_refused(host):
    assert untrusted_host(host, ALLOWED) is not None


def test_unconfigured_still_refuses_domains():
    assert untrusted_host("attacker.example", frozenset()) == "attacker.example"
    assert untrusted_host("localhost:8080", frozenset()) is None


def test_star_turns_the_check_off():
    assert untrusted_host("anything.example", normalize_allowed_hosts(["*"])) is None


def test_missing_host_is_not_a_browser():
    assert untrusted_host(None, frozenset()) is None


def test_config_entries_are_normalized():
    assert normalize_allowed_hosts([" Podracer.Example.com:443 "]) == frozenset({PUBLIC})


def _app(tmp_path, allowed_hosts=()):
    db = str(tmp_path / "h.db")
    conn = get_connection(db)
    init_db(conn)
    pid = upsert_podcast(conn, "Show", None, "https://example.com/feed")
    upsert_episode(conn, pid, feed_ep("g1"))
    conn.commit()
    conn.close()
    return db, TestClient(create_app(Config(db_path=db, web_allowed_hosts=list(allowed_hosts))))


def _jobs(db):
    conn = get_connection(db)
    try:
        return conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    finally:
        conn.close()


def test_rebound_process_click_is_refused_and_changes_nothing(tmp_path):
    """Everything a rebound page sends looks same-origin except Host."""
    db, client = _app(tmp_path, [PUBLIC])
    with client:
        resp = client.post("/episodes/1/enqueue", headers={
            "host": "attacker.example:8080",
            "origin": "http://attacker.example:8080",
            "sec-fetch-site": "same-origin",
        }, follow_redirects=False)
    assert resp.status_code == 400
    assert "allowed_hosts" in resp.text
    assert _jobs(db) == 0


def test_rebound_page_cannot_read_either(tmp_path):
    _, client = _app(tmp_path, [PUBLIC])
    with client:
        assert client.get("/api/v1/podcasts", headers={"host": "attacker.example"}).status_code == 400


def test_public_name_and_lan_ip_work(tmp_path):
    db, client = _app(tmp_path, [PUBLIC])
    with client:
        assert client.get("/", headers={"host": PUBLIC}).status_code == 200
        assert client.get("/", headers={"host": "192.168.1.20:8080"}).status_code == 200
        resp = client.post("/episodes/1/enqueue", headers={
            "host": PUBLIC, "origin": f"https://{PUBLIC}", "sec-fetch-site": "same-origin",
        }, follow_redirects=False)
    assert resp.status_code == 303
    assert _jobs(db) >= 1


def _load_with(tmp_path, monkeypatch, toml: str):
    (tmp_path / "config.toml").write_text(toml)
    monkeypatch.setattr(config_mod, "_find_config_file", lambda: tmp_path / "config.toml")
    return load_config()


def test_allowed_hosts_load_from_web_section(tmp_path, monkeypatch):
    cfg = _load_with(tmp_path, monkeypatch, f'[web]\nallowed_hosts = ["{PUBLIC}"]\n')
    assert cfg.web_allowed_hosts == [PUBLIC]


def test_allowed_hosts_default_empty(tmp_path, monkeypatch):
    assert _load_with(tmp_path, monkeypatch, "[daemon]\nmax_attempts = 3\n").web_allowed_hosts == []


@pytest.mark.parametrize("bad", [f'"{PUBLIC}"', "[1]", '[""]'])
def test_allowed_hosts_must_be_a_list_of_names(tmp_path, monkeypatch, bad):
    with pytest.raises(ValueError, match="allowed_hosts"):
        _load_with(tmp_path, monkeypatch, f"[web]\nallowed_hosts = {bad}\n")
