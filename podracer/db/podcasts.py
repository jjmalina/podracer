import sqlite3
from urllib.parse import urlsplit

from podracer import logger
from podracer.models import Podcast


def _from_row(row: sqlite3.Row) -> Podcast:
    return Podcast(**{k: row[k] for k in row.keys()})


def _attach_topics(conn: sqlite3.Connection, podcasts: list[Podcast]) -> list[Podcast]:
    """Populate each podcast's .topics in one batched query (avoids N+1)."""
    if not podcasts:
        return podcasts
    ids = [p.id for p in podcasts]
    placeholders = ",".join("?" * len(ids))
    rows = conn.execute(
        f"""SELECT pt.podcast_id AS podcast_id, t.name AS name
            FROM podcast_tags pt JOIN tags t ON t.id = pt.tag_id
            WHERE pt.podcast_id IN ({placeholders})
            ORDER BY t.name COLLATE NOCASE""",
        ids,
    ).fetchall()
    by_id: dict[int, list[str]] = {}
    for r in rows:
        by_id.setdefault(r["podcast_id"], []).append(r["name"])
    for p in podcasts:
        p.topics = by_id.get(p.id, [])
    return podcasts


def feed_url_key(feed_url: str) -> str:
    """The identity of a feed URL for matching shows: spellings that reach the
    same feed (http vs https, 'www.', host case, a default port, a trailing
    slash) share one key. Path case and the query string are kept, since
    servers can treat those as different feeds.

    The stored feed_url keeps whatever spelling first added the show; only
    lookups go through the key, so the same show reached via a slightly
    different URL (search result vs pasted link) is not added twice."""
    parts = urlsplit(feed_url.strip())
    host = (parts.hostname or "").lower().removeprefix("www.")
    try:
        port_num = parts.port
    except ValueError:  # malformed port: compare on the rest rather than fail every lookup
        port_num = None
    port = f":{port_num}" if port_num and port_num not in (80, 443) else ""
    path = parts.path.rstrip("/")
    query = f"?{parts.query}" if parts.query else ""
    return f"{host}{port}{path}{query}"


def _podcast_id_for_feed(conn: sqlite3.Connection, feed_url: str) -> int | None:
    # A Python scan, not SQL: the key isn't stored, and the podcasts table is
    # one row per show (tens of rows), so this is cheaper than a migration.
    key = feed_url_key(feed_url)
    for row in conn.execute("SELECT id, feed_url FROM podcasts ORDER BY id"):
        if feed_url_key(row["feed_url"]) == key:
            return row["id"]
    return None


def upsert_podcast(
    conn: sqlite3.Connection,
    title: str,
    author: str | None,
    feed_url: str,
    artwork_url: str | None = None,
    description: str | None = None,
) -> int:
    """Insert a show, or refresh the metadata of the one already stored under
    an equivalent feed URL (see feed_url_key). Never touches `subscribed`."""
    existing = _podcast_id_for_feed(conn, feed_url)
    if existing is not None:
        conn.execute(
            """UPDATE podcasts SET title = ?, author = ?, artwork_url = ?, description = ?
               WHERE id = ?""",
            (title, author, artwork_url, description, existing),
        )
        conn.commit()
        return existing
    # ON CONFLICT still matters: two requests for the same new feed (a
    # double-clicked Summarize) can both miss the scan above while the feed
    # is being fetched; the second must update, not fail on UNIQUE(feed_url).
    conn.execute(
        """INSERT INTO podcasts (title, author, feed_url, artwork_url, description)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(feed_url) DO UPDATE SET
             title=excluded.title, author=excluded.author,
             artwork_url=excluded.artwork_url, description=excluded.description""",
        (title, author, feed_url, artwork_url, description),
    )
    conn.commit()
    row = conn.execute("SELECT id FROM podcasts WHERE feed_url = ?", (feed_url,)).fetchone()
    return row["id"]


def move_podcast_feed(
    conn: sqlite3.Connection,
    podcast_id: int,
    feed_url: str,
    guid_changes: list[tuple[int, str, str]],
) -> None:
    """Change a show's feed URL and re-key its episodes, all or nothing.

    ``guid_changes`` is (episode id, old guid, new guid); see feed_move.py for
    how they're worked out. The old guid is checked, so a plan that went stale
    (the worker synced in between) raises instead of half-applying. Clears any
    failure run, so a paused ad-hoc show is retried on the next sync."""
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        for episode_id, old_guid, new_guid in guid_changes:
            changed = conn.execute(
                "UPDATE episodes SET guid = ? WHERE id = ? AND podcast_id = ? AND guid = ?",
                (new_guid, episode_id, podcast_id, old_guid),
            ).rowcount
            if changed != 1:
                raise RuntimeError(f"episode {episode_id} changed since the move was planned")
        changed = conn.execute(
            "UPDATE podcasts SET feed_url = ?, sync_failing_since = NULL, "
            "last_sync_failed_at = NULL, last_sync_error = NULL WHERE id = ?",
            (feed_url, podcast_id),
        ).rowcount
        if changed != 1:
            raise RuntimeError(f"podcast {podcast_id} not found")
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def subscribe(conn: sqlite3.Connection, podcast_id: int) -> None:
    # subscribed_at is the per-podcast watermark — only episodes *published*
    # after this get auto-enqueued by the worker (find_new_episodes). Rows that
    # merely arrive in the DB later (a sync or CLI backfill of the back
    # catalogue) are listed, never auto-processed.
    conn.execute(
        "UPDATE podcasts SET subscribed = 1, subscribed_at = datetime('now') "
        "WHERE id = ?",
        (podcast_id,),
    )
    conn.commit()


def unsubscribe(conn: sqlite3.Connection, podcast_id: int) -> None:
    conn.execute("UPDATE podcasts SET subscribed = 0 WHERE id = ?", (podcast_id,))
    conn.commit()


def get_podcast(conn: sqlite3.Connection, podcast_id: int) -> Podcast | None:
    row = conn.execute("SELECT * FROM podcasts WHERE id = ?", (podcast_id,)).fetchone()
    if not row:
        return None
    return _attach_topics(conn, [_from_row(row)])[0]


def get_podcast_by_feed_url(conn: sqlite3.Connection, feed_url: str) -> Podcast | None:
    """The show stored under an equivalent feed URL (see feed_url_key)."""
    podcast_id = _podcast_id_for_feed(conn, feed_url)
    return get_podcast(conn, podcast_id) if podcast_id is not None else None


def get_subscribed_podcasts(conn: sqlite3.Connection) -> list[Podcast]:
    rows = conn.execute("SELECT * FROM podcasts WHERE subscribed = 1").fetchall()
    return _attach_topics(conn, [_from_row(r) for r in rows])


def get_all_podcasts(conn: sqlite3.Connection) -> list[Podcast]:
    rows = conn.execute("SELECT * FROM podcasts ORDER BY title").fetchall()
    return _attach_topics(conn, [_from_row(r) for r in rows])


def clean_tags(tags: list[str] | None) -> list[str] | None:
    """Drop blanks and the 'all' sentinel; None when nothing real remains.

    Shared by the podcast and episode tag filters so 'what counts as a real
    tag' has one definition."""
    if not tags:
        return None
    cleaned = [t.strip() for t in tags if t and t.strip() and t.strip().lower() != "all"]
    return cleaned or None


def tag_filter_clause(tags: list[str] | None) -> tuple[str, list]:
    """An EXISTS(...) predicate matching podcasts (aliased `p`) that carry any of
    `tags` — OR-semantics, case-insensitive (tags.name is COLLATE NOCASE). Names
    are bound, never interpolated. Returns ('', []) when there's no real tag, so
    callers can skip the clause.
    """
    cleaned = clean_tags(tags)
    if not cleaned:
        return "", []
    placeholders = ",".join("?" * len(cleaned))
    clause = (
        "EXISTS (SELECT 1 FROM podcast_tags pt JOIN tags t ON t.id = pt.tag_id "
        f"WHERE pt.podcast_id = p.id AND t.name IN ({placeholders}))"
    )
    return clause, cleaned


def _podcasts_where(
    *, subscribed_only: bool, tags: list[str] | None,
) -> tuple[str, list]:
    """Shared WHERE for the API podcast list + count. Tags are OR-semantics."""
    clauses: list[str] = []
    params: list = []
    if subscribed_only:
        clauses.append("p.subscribed = 1")
    tag_clause, tag_params = tag_filter_clause(tags)
    if tag_clause:
        clauses.append(tag_clause)
        params.extend(tag_params)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    return where, params


def get_podcasts(
    conn: sqlite3.Connection,
    *,
    tags: list[str] | None = None,
    subscribed_only: bool = True,
    limit: int | None = None,
    offset: int = 0,
) -> list[Podcast]:
    """Podcasts for the JSON API: optional tag (OR-set) filter + pagination.

    Distinct from get_all_podcasts / get_subscribed_podcasts, which take no
    filters and don't paginate. Topics are attached in one batched query.
    """
    where, params = _podcasts_where(subscribed_only=subscribed_only, tags=tags)
    # p.id tiebreaker so pages stay stable when two shows share a title.
    sql = f"SELECT p.* FROM podcasts p{where} ORDER BY p.title, p.id"
    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        params = [*params, int(limit), int(offset)]
    rows = conn.execute(sql, params).fetchall()
    return _attach_topics(conn, [_from_row(r) for r in rows])


def count_podcasts(
    conn: sqlite3.Connection, *, tags: list[str] | None = None, subscribed_only: bool = True,
) -> int:
    """Total rows get_podcasts would return — for pagination. Same WHERE."""
    where, params = _podcasts_where(subscribed_only=subscribed_only, tags=tags)
    row = conn.execute(f"SELECT COUNT(*) AS cnt FROM podcasts p{where}", params).fetchone()
    return row["cnt"]


def update_podcast_synced(conn: sqlite3.Connection, podcast_id: int) -> None:
    """A successful sync: stamp it and clear any failure run (which also
    un-pauses a dead ad-hoc feed that came back)."""
    conn.execute(
        "UPDATE podcasts SET last_synced_at = datetime('now'), "
        "sync_failing_since = NULL, last_sync_failed_at = NULL, last_sync_error = NULL WHERE id = ?",
        (podcast_id,),
    )
    conn.commit()


# An ad-hoc (unsubscribed) show whose feed has failed every sync for
# DEAD_FEED_PAUSE_DAYS is treated as dead: instead of every sync interval
# (logging/alerting each time), the worker retries it once per
# DEAD_FEED_RETRY_HOURS, so a feed that comes back — or every feed after an
# outage on our side — recovers on its own within a day. A manual Sync always
# tries immediately. Subscribed shows are never paused: a broken feed you
# follow should keep surfacing errors.
DEAD_FEED_PAUSE_DAYS = 3
DEAD_FEED_RETRY_HOURS = 24

# Over a ``podcasts p`` alias; bound params: dead_feed_params(). Paused =
# dead long enough AND already tried within the retry window.
SYNC_PAUSED_PREDICATE = (
    "(p.subscribed = 0 AND p.sync_failing_since IS NOT NULL "
    "AND p.sync_failing_since <= datetime('now', ?) "
    "AND p.last_sync_failed_at > datetime('now', ?))"
)


def dead_feed_params() -> tuple[str, str]:
    return (f"-{DEAD_FEED_PAUSE_DAYS} days", f"-{DEAD_FEED_RETRY_HOURS} hours")


def record_sync_failure(conn: sqlite3.Connection, podcast_id: int, error: str) -> None:
    """Note a failed sync. sync_failing_since keeps the *first* failure of the
    current run, so the pause window measures how long the feed has been dead.

    Best-effort and never raises: it's called from error handlers, and the
    original failure may itself be the DB (locked/busy). Raising here would
    abort the rest of the worker's sync pass, or 500 a web request."""
    try:
        conn.execute(
            "UPDATE podcasts SET sync_failing_since = COALESCE(sync_failing_since, datetime('now')), "
            "last_sync_failed_at = datetime('now'), last_sync_error = ? WHERE id = ?",
            (error[:500], podcast_id),
        )
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        logger.exception("record_sync_failure_failed", podcast_id=podcast_id)


def get_podcasts_to_sync(conn: sqlite3.Connection) -> list[Podcast]:
    """Every show the worker should fetch: subscribed and ad hoc alike, minus
    ad-hoc shows whose feed is dead (SYNC_PAUSED_PREDICATE)."""
    rows = conn.execute(
        f"SELECT p.* FROM podcasts p WHERE NOT {SYNC_PAUSED_PREDICATE} ORDER BY p.id",
        dead_feed_params(),
    ).fetchall()
    return _attach_topics(conn, [_from_row(r) for r in rows])


def is_sync_paused(conn: sqlite3.Connection, podcast_id: int) -> bool:
    row = conn.execute(
        f"SELECT {SYNC_PAUSED_PREDICATE} AS paused FROM podcasts p WHERE p.id = ?",
        (*dead_feed_params(), podcast_id),
    ).fetchone()
    return bool(row and row["paused"])


class PodcastBusy(Exception):
    """The show has a job mid-run; deleting it now would pull rows out from
    under the worker."""


def delete_podcast(conn: sqlite3.Connection, podcast_id: int) -> list[str]:
    """Delete a show and everything hanging off it — jobs, summaries,
    transcripts, episodes, topic links — in one transaction (the schema
    doesn't cascade these). Returns the media-relative paths of its files
    (episode audio + cached cover) that are now safe to remove from disk.

    Runs under BEGIN IMMEDIATE so the running-job check and the deletes are
    atomic against the worker: it can't claim one of these jobs in between.
    Raises PodcastBusy if a job is running.

    Media paths are slugs of show/episode titles, so two shows with the same
    title share files; a path still referenced by another show after the
    delete is left out of the returned list.
    """
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        if has_running_job(conn, podcast_id):
            raise PodcastBusy(podcast_id)
        paths = [
            r["local_path"] for r in conn.execute(
                "SELECT local_path FROM episodes WHERE podcast_id = ? AND local_path IS NOT NULL",
                (podcast_id,),
            )
        ]
        art = conn.execute("SELECT artwork_path FROM podcasts WHERE id = ?", (podcast_id,)).fetchone()
        if art and art["artwork_path"]:
            paths.append(art["artwork_path"])
        episodes = "SELECT id FROM episodes WHERE podcast_id = ?"
        # Dependents first: summarize jobs reference transcribe jobs, so drop
        # the dependency links before the rows themselves.
        conn.execute(f"UPDATE jobs SET depends_on_job_id = NULL WHERE episode_id IN ({episodes})",
                     (podcast_id,))
        for table in ("jobs", "summaries", "transcripts"):
            conn.execute(f"DELETE FROM {table} WHERE episode_id IN ({episodes})", (podcast_id,))
        conn.execute("DELETE FROM episodes WHERE podcast_id = ?", (podcast_id,))
        conn.execute("DELETE FROM podcast_tags WHERE podcast_id = ?", (podcast_id,))
        conn.execute("DELETE FROM podcasts WHERE id = ?", (podcast_id,))
        # This show's rows are gone, so any remaining reference is another show's.
        unshared = [
            p for p in paths
            if not conn.execute(
                "SELECT 1 FROM episodes WHERE local_path = ? "
                "UNION ALL SELECT 1 FROM podcasts WHERE artwork_path = ? LIMIT 1",
                (p, p),
            ).fetchone()
        ]
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return unshared


def has_running_job(conn: sqlite3.Connection, podcast_id: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM jobs j JOIN episodes e ON e.id = j.episode_id "
        "WHERE e.podcast_id = ? AND j.status = 'running' LIMIT 1",
        (podcast_id,),
    ).fetchone()
    return row is not None


def set_podcast_artwork_path(conn: sqlite3.Connection, podcast_id: int, path: str) -> None:
    conn.execute(
        "UPDATE podcasts SET artwork_path = ? WHERE id = ?",
        (path, podcast_id),
    )
    conn.commit()


def set_podcast_artwork_url(conn: sqlite3.Connection, podcast_id: int, url: str) -> None:
    conn.execute(
        "UPDATE podcasts SET artwork_url = ? WHERE id = ? AND artwork_url IS NOT ?",
        (url, podcast_id, url),
    )
    conn.commit()


def set_podcast_tags(conn: sqlite3.Connection, podcast_id: int, names: list[str]) -> None:
    """Replace a podcast's topic tags with `names` (canonical category names).

    Two deliberate no-ops keep this safe to call on every sync:

    - **Empty `names` is ignored.** Feeds intermittently drop their categories
      (transient host errors, a feed that omits <itunes:category>, or categories
      that aren't on the Apple whitelist). Wiping good tags on a category-less
      sync would be silent data loss, so we leave the existing tags untouched.
    - **Unchanged tag sets skip all writes.** iTunes categories almost never
      change, so we avoid the DELETE+INSERT churn (and redundant commits) when
      the desired set already matches what's stored.
    """
    desired: list[str] = []
    seen: set[str] = set()
    for raw in names:
        name = raw.strip()
        if name and name.lower() not in seen:
            seen.add(name.lower())
            desired.append(name)
    if not desired:
        return

    current = {
        r["name"].lower()
        for r in conn.execute(
            "SELECT t.name AS name FROM podcast_tags pt JOIN tags t ON t.id = pt.tag_id "
            "WHERE pt.podcast_id = ?",
            (podcast_id,),
        ).fetchall()
    }
    if current == seen:
        return

    conn.execute("DELETE FROM podcast_tags WHERE podcast_id = ?", (podcast_id,))
    for name in desired:
        conn.execute("INSERT OR IGNORE INTO tags (name) VALUES (?)", (name,))
        row = conn.execute("SELECT id FROM tags WHERE name = ?", (name,)).fetchone()
        conn.execute(
            "INSERT OR IGNORE INTO podcast_tags (podcast_id, tag_id) VALUES (?, ?)",
            (podcast_id, row["id"]),
        )
    conn.commit()


def get_all_tags(conn: sqlite3.Connection, subscribed_only: bool = True) -> list[str]:
    """Distinct topic names that are actually attached to a (subscribed) show."""
    query = (
        "SELECT DISTINCT t.name AS name FROM tags t "
        "JOIN podcast_tags pt ON pt.tag_id = t.id "
        "JOIN podcasts p ON p.id = pt.podcast_id"
    )
    if subscribed_only:
        query += " WHERE p.subscribed = 1"
    query += " ORDER BY t.name COLLATE NOCASE"
    return [r["name"] for r in conn.execute(query).fetchall()]
