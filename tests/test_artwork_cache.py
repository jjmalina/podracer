"""Cover art: only real images are cached, and a bad cached file heals."""
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

import podracer.download as download_mod
import podracer.process as process_mod
from podracer.config import Config
from podracer.db import get_connection, get_podcast, init_db, set_podcast_artwork_path, subscribe, upsert_podcast
from podracer.download import cached_artwork_file, download_artwork, ensure_artwork_cached
from podracer.models import FeedMetadata
from podracer.web.app import create_app
from podracer.worker import Worker

HTML = b"<html><head><meta http-equiv='refresh' content='0;/captcha'></head></html>"
JPEG = b"\xff\xd8\xff\xe0" + b"\0" * 32
OLD_ART = "https://old.example/logo.jpg"
NEW_ART = "https://cdn.example/logo.jpg"


@pytest.fixture
def images(monkeypatch):
    """Serve canned bodies by URL, always with status 200; records requests."""
    bodies: dict[str, bytes] = {}
    requested: list[str] = []

    def fake_get(url, **kwargs):
        requested.append(url)
        return httpx.Response(200, content=bodies[url], request=httpx.Request("GET", url))

    monkeypatch.setattr(download_mod.httpx, "get", fake_get)
    return bodies, requested


def _show_with_html_cover(conn, media: Path) -> int:
    pid = upsert_podcast(conn, "Show", None, "https://x/feed", OLD_ART)
    subscribe(conn, pid)
    (media / "show").mkdir()
    (media / "show/cover.jpg").write_bytes(HTML)
    set_podcast_artwork_path(conn, pid, "show/cover.jpg")
    return pid


@pytest.mark.parametrize("body", [
    JPEG, b"\x89PNG\r\n\x1a\n" + b"\0" * 16, b"GIF89a" + b"\0" * 16, b"RIFF\0\0\0\0WEBPVP8 ",
])
def test_image_types_are_cached(tmp_path, images, body):
    images[0][OLD_ART] = body
    path = download_artwork(OLD_ART, str(tmp_path), "Show")
    assert cached_artwork_file(str(tmp_path), path) == tmp_path / path


def test_html_answer_is_not_cached(conn, tmp_path, images):
    images[0][OLD_ART] = HTML
    pid = upsert_podcast(conn, "Show", None, "https://x/feed", OLD_ART)
    podcast = get_podcast(conn, pid)
    assert podcast and ensure_artwork_cached(conn, podcast, str(tmp_path)) is False
    assert not (tmp_path / "show/cover.jpg").exists()
    podcast = get_podcast(conn, pid)
    assert podcast and podcast.artwork_path is None


def test_one_sync_replaces_bad_cover_from_the_feeds_new_url(conn, tmp_path, images, monkeypatch):
    bodies, requested = images
    bodies[NEW_ART] = JPEG
    pid = _show_with_html_cover(conn, tmp_path)
    monkeypatch.setattr(process_mod, "fetch_feed", lambda url, limit=None: (
        FeedMetadata(title="Show", feed_url=url, artwork_url=NEW_ART), []))
    worker = Worker(conn, Config(media_dir=str(tmp_path)))

    worker._sync_feeds()
    podcast = get_podcast(conn, pid)
    assert podcast and podcast.artwork_url == NEW_ART
    assert (tmp_path / "show/cover.jpg").read_bytes() == JPEG

    worker._sync_feeds()  # a good copy is left alone
    assert requested == [NEW_ART]


def test_feed_without_artwork_keeps_the_stored_url(conn):
    pid = upsert_podcast(conn, "Show", None, "https://x/feed", OLD_ART)
    process_mod.apply_feed(conn, pid, FeedMetadata(title="Show", feed_url="https://x/feed"), [])
    podcast = get_podcast(conn, pid)
    assert podcast and podcast.artwork_url == OLD_ART


def test_bad_cached_cover_is_served_as_placeholder(tmp_path):
    db_path = str(tmp_path / "w.db")
    conn = get_connection(db_path)
    init_db(conn)
    pid = _show_with_html_cover(conn, tmp_path)
    conn.close()
    with TestClient(create_app(Config(db_path=db_path, media_dir=str(tmp_path)))) as client:
        resp = client.get(f"/podcasts/{pid}/artwork")
        assert resp.headers["content-type"].startswith("image/svg+xml")
        assert resp.headers["cache-control"] == "no-cache"
        (tmp_path / "show/cover.jpg").write_bytes(JPEG)
        assert client.get(f"/podcasts/{pid}/artwork").content == JPEG
