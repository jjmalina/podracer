"""Moving a show to a new feed URL whose episodes have new GUIDs."""
import sys

import pytest

from podracer import cli
from podracer.db import (
    find_new_episodes,
    get_episodes,
    get_podcast,
    move_podcast_feed,
    record_sync_failure,
    save_transcript,
    subscribe,
    upsert_episode,
    upsert_podcast,
)
from podracer.feed_move import plan_feed_move
from podracer.models import FeedEpisode, FeedMetadata
from podracer.process import apply_feed
from tests.conftest import feed_ep, set_podcast_subscribed_at

OLD = "https://old.example/feed"
NEW = "https://new.example/feed"


def _ep(guid: str, title: str, day: str = "2026-06-01") -> FeedEpisode:
    return feed_ep(guid, title).model_copy(update={"published_at": f"{day}T12:00:00"})


@pytest.fixture
def show(conn):
    pid = upsert_podcast(conn, "Show", None, OLD)
    subscribe(conn, pid)
    set_podcast_subscribed_at(conn, pid, "2026-01-01 00:00:00")
    for ep in (_ep("old-1", "It’s One…"), _ep("old-2", "Two (Guest: A & B)")):
        upsert_episode(conn, pid, ep)
    conn.execute("UPDATE episodes SET status = 'summarized'")
    conn.commit()
    return pid


def _run(monkeypatch, conn, episodes, *argv):
    monkeypatch.setattr(cli, "_db", lambda: conn)
    monkeypatch.setattr(cli, "fetch_feed",
                        lambda url: (FeedMetadata(title="Show", feed_url=url), episodes))
    monkeypatch.setattr(sys, "argv", ["podracer", *argv])
    cli.main()


def _guids(conn, pid):
    return {e.title: e.guid for e in get_episodes(conn, pid)}


NEW_FEED = [_ep("new-3", "Three"), _ep("new-1", "IT'S ONE..."), _ep("new-2", "Two (guest: A & B)")]


def test_move_keeps_history_and_next_sync_adds_only_new(conn, show, monkeypatch):
    first = next(e for e in get_episodes(conn, show) if e.guid == "old-1")
    save_transcript(conn, first.id, "text", "m")
    conn.execute("UPDATE episodes SET status = 'summarized'")
    for e in get_episodes(conn, show):
        conn.execute("INSERT INTO summaries (episode_id, data, model, backend) VALUES (?, '{}', 'm', 'b')",
                     (e.id,))
    record_sync_failure(conn, show, "404")

    _run(monkeypatch, conn, NEW_FEED, "move-feed", str(show), NEW)

    podcast = get_podcast(conn, show)
    assert podcast and podcast.feed_url == NEW
    row = conn.execute("SELECT * FROM podcasts WHERE id = ?", (show,)).fetchone()
    assert row["sync_failing_since"] is None

    apply_feed(conn, show, FeedMetadata(title="Show", feed_url=NEW), NEW_FEED)
    eps = get_episodes(conn, show)
    assert len(eps) == 3
    assert next(e for e in eps if e.guid == "new-1").id == first.id
    assert find_new_episodes(conn) == [next(e.id for e in eps if e.guid == "new-3")]


def test_dry_run_changes_nothing(conn, show, monkeypatch, capsys):
    before = _guids(conn, show)
    _run(monkeypatch, conn, NEW_FEED, "move-feed", str(show), NEW, "--dry-run")
    assert "2 stored episodes matched" in capsys.readouterr().out
    assert _guids(conn, show) == before
    podcast = get_podcast(conn, show)
    assert podcast and podcast.feed_url == OLD


def test_unmatched_processed_episode_blocks_unless_forced(conn, show, monkeypatch):
    feed = NEW_FEED[:2]
    with pytest.raises(SystemExit):
        _run(monkeypatch, conn, feed, "move-feed", str(show), NEW)
    assert set(_guids(conn, show).values()) == {"old-1", "old-2"}
    _run(monkeypatch, conn, feed, "move-feed", str(show), NEW, "--force")
    assert set(_guids(conn, show).values()) == {"new-1", "old-2"}


def test_refuses_feed_of_another_show_and_empty_feed(conn, show, monkeypatch):
    upsert_podcast(conn, "Other", None, NEW)
    with pytest.raises(SystemExit):
        _run(monkeypatch, conn, NEW_FEED, "move-feed", str(show), NEW + "/")
    with pytest.raises(SystemExit):
        _run(monkeypatch, conn, [], "move-feed", str(show), "https://third.example/feed")
    podcast = get_podcast(conn, show)
    assert podcast and podcast.feed_url == OLD


def test_repeated_titles_match_by_date_or_not_at_all(conn):
    pid = upsert_podcast(conn, "Show", None, OLD)
    for ep in (_ep("a", "Q&A", "2026-06-01"), _ep("b", "Q&A", "2026-07-01"),
               _ep("c", "Q&A", "2026-08-01"), _ep("same", "Kept")):
        upsert_episode(conn, pid, ep)
    plan = plan_feed_move(get_episodes(conn, pid), [
        _ep("x", "Q&A", "2026-06-01"), _ep("y", "Q&A", "2026-07-01"),
        _ep("z1", "Q&A", "2026-08-01"), _ep("z2", "Q&A", "2026-08-01"),
        _ep("same", "Kept, retitled")])
    assert {(o.guid, n.guid) for o, n in plan.rekeyed} == {("a", "x"), ("b", "y")}
    assert [e.guid for e in plan.unmatched] == ["c"]
    assert [e.guid for e in plan.unchanged] == ["same"]
    assert {e.guid for e in plan.new} == {"z1", "z2"}


def test_stale_plan_rolls_back(conn, show):
    eps = get_episodes(conn, show)
    changes = [(eps[0].id, eps[0].guid, "n1"), (eps[1].id, "not-its-guid", "n2")]
    with pytest.raises(RuntimeError):
        move_podcast_feed(conn, show, NEW, changes)
    assert set(_guids(conn, show).values()) == {"old-1", "old-2"}
    podcast = get_podcast(conn, show)
    assert podcast and podcast.feed_url == OLD
