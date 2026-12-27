"""Point a show at a new feed URL without losing its history.

When a show changes host, the new feed usually gives every episode a new GUID.
Episodes are keyed on (podcast_id, guid), so changing only the URL would make
the next sync insert the recent episodes again and auto-queue them for paid
transcription. A move therefore re-keys the stored episodes to the new feed's
GUIDs in the same transaction that changes the URL.
"""
import re
import sqlite3
import unicodedata
from collections import defaultdict

from pydantic import BaseModel

from podracer.db import move_podcast_feed
from podracer.models import Episode, FeedEpisode


class FeedMovePlan(BaseModel):
    rekeyed: list[tuple[Episode, FeedEpisode]] = []  # same episode, new GUID
    unchanged: list[Episode] = []  # GUID survived the move
    unmatched: list[Episode] = []  # stored, but not identifiable in the new feed
    new: list[FeedEpisode] = []  # in the new feed only

    @property
    def unmatched_processed(self) -> list[Episode]:
        """Unmatched episodes we've already spent work on. If the new feed does
        carry one (say, retitled), a sync would add and process it again."""
        return [e for e in self.unmatched if e.status != "pending"]


def _title_key(title: str) -> str:
    """Letters and digits only: hosts differ in case, quotes, dashes, ellipses."""
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", title).casefold())


def plan_feed_move(stored: list[Episode], feed: list[FeedEpisode]) -> FeedMovePlan:
    """Pair stored episodes with the new feed's: by GUID, then by title.

    A title used more than once on either side only pairs up when the publish
    date singles out one episode on each side. Anything still ambiguous is
    left unmatched rather than guessed, since a wrong pair would attach a
    transcript to the wrong episode.
    """
    plan = FeedMovePlan()
    feed_guids = {e.guid for e in feed}
    stored_guids = {e.guid for e in stored}

    stored_by_title: dict[str, list[Episode]] = defaultdict(list)
    for ep in stored:
        if ep.guid in feed_guids:
            plan.unchanged.append(ep)
        else:
            stored_by_title[_title_key(ep.title)].append(ep)
    feed_by_title: dict[str, list[FeedEpisode]] = defaultdict(list)
    for item in feed:
        if item.guid not in stored_guids:
            feed_by_title[_title_key(item.title)].append(item)

    matched_guids: set[str] = set()
    for key, eps in stored_by_title.items():
        items = feed_by_title.get(key, []) if key else []
        for ep in eps:
            match = None
            if len(eps) == 1 and len(items) == 1:
                match = items[0]
            elif ep.published_at:
                day = ep.published_at[:10]
                same_day = [i for i in items if (i.published_at or "")[:10] == day]
                rivals = [e for e in eps if (e.published_at or "")[:10] == day]
                if len(same_day) == 1 and len(rivals) == 1:
                    match = same_day[0]
            if match:
                plan.rekeyed.append((ep, match))
                matched_guids.add(match.guid)
            else:
                plan.unmatched.append(ep)

    plan.new = [e for e in feed if e.guid not in stored_guids and e.guid not in matched_guids]
    return plan


def apply_feed_move(
    conn: sqlite3.Connection, podcast_id: int, feed_url: str, plan: FeedMovePlan,
) -> None:
    move_podcast_feed(
        conn, podcast_id, feed_url,
        [(old.id, old.guid, new.guid) for old, new in plan.rekeyed],
    )
