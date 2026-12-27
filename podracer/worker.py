"""Long-running worker loop: sync feeds, enqueue new episodes, drain jobs."""
import signal
import sqlite3
import threading
import time
from datetime import UTC, datetime

import sentry_sdk
import structlog

from podracer import logger
from podracer.config import Config
from podracer.db import (
    cascade_block_dependents,
    claim_next_job,
    enqueue_episode_pipeline,
    find_new_episodes,
    get_podcast,
    get_podcasts_to_sync,
    init_worker_watermark,
    mark_job_done,
    mark_job_failed,
    record_sync_failure,
    reset_running_jobs,
    set_worker_heartbeat,
    set_worker_last_sync,
    set_worker_watermark,
)
from podracer.download import ensure_artwork_cached
from podracer.models import Job
from podracer.process import (
    SYNC_EPISODE_LIMIT,
    summarize_episode,
    sync_podcast,
    transcribe_episode,
)
from podracer.sd_notify import notify


def _utcnow_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _sqlite_now(conn: sqlite3.Connection) -> str:
    """Match the format the schema uses for created_at columns."""
    return conn.execute("SELECT datetime('now') AS ts").fetchone()["ts"]


class Worker:
    def __init__(self, conn: sqlite3.Connection, cfg: Config):
        self.conn = conn
        self.cfg = cfg
        self.shutdown = threading.Event()

    def install_signal_handlers(self) -> None:
        def _stop(signum, _frame):
            logger.info("shutdown_signal", signal=signum)
            self.shutdown.set()
        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGINT, _stop)

    def run_once(self) -> None:
        """Single iteration: sync feeds, enqueue, drain queue. Used by --once."""
        self._sync_feeds()
        self._enqueue_new()
        self._drain_queue()

    def run_forever(self) -> None:
        """Long-running loop. Drains the queue frequently (drain_interval_seconds)
        so UI-queued work picks up fast; syncs feeds periodically
        (sync_interval_minutes) since RSS doesn't change in seconds."""
        requeued = reset_running_jobs(self.conn)
        if requeued:
            logger.info("orphan_recovery", requeued=requeued)
        init_worker_watermark(self.conn)

        # Startup init is done; tell systemd we're ready. From here on we call
        # _progress() wherever the loop makes progress (top of each iteration and
        # once per sync/drain step) so a hang stops the pings. The homelab unit
        # sets WatchdogSec larger than the worst-case single-job processing time,
        # so these mid-operation pings keep the loop "alive" between long ops.
        notify("READY=1")

        sync_interval = self.cfg.sync_interval_minutes * 60
        drain_interval = self.cfg.drain_interval_seconds
        last_sync = 0.0  # forces a sync on the first iteration

        while not self.shutdown.is_set():
            self._progress()
            now = time.monotonic()
            try:
                if now - last_sync >= sync_interval:
                    self._sync_feeds()
                    self._enqueue_new()
                    last_sync = now
                self._drain_queue()
            except Exception:
                logger.exception("worker_iteration_failed")
                sentry_sdk.capture_exception()
            self.shutdown.wait(timeout=drain_interval)

    # --- internals ---

    def _progress(self) -> None:
        """Signal loop liveness at a point where the worker just made progress.

        Two consumers, kept in lockstep so they can't disagree about whether the
        worker is alive:
          - systemd: WATCHDOG=1 resets WatchdogSec (kills+restarts a hung unit).
          - /health: worker_heartbeat is the timestamp the endpoint reads. Unlike
            last_sync (advanced only once per feed-sync), this advances before
            every job too, so a long queue drain no longer looks stale.
        Best-effort: a heartbeat write must never crash the loop.
        """
        notify("WATCHDOG=1")
        try:
            set_worker_heartbeat(self.conn, _utcnow_iso())
        except Exception:
            logger.exception("heartbeat_write_failed")

    def _sync_feeds(self) -> None:
        # Every show is synced, subscribed or ad hoc: syncing only *lists*
        # episodes (so an ad-hoc show's page stays current and you can pick
        # its next episode). Queueing is separate — _enqueue_new only ever
        # picks episodes of subscribed shows. Ad-hoc feeds that have been
        # dead for days are skipped (get_podcasts_to_sync).
        podcasts = get_podcasts_to_sync(self.conn)
        for podcast in podcasts:
            if self.shutdown.is_set():
                return
            self._progress()  # a slow feed fetch shouldn't trip the watchdog
            try:
                # Upserts episodes, bumps last_synced_at, and refreshes topic
                # tags from the feed's iTunes categories — one shared path.
                count = sync_podcast(self.conn, podcast.id, podcast.feed_url,
                                     limit=SYNC_EPISODE_LIMIT)
                # Backstop the subscribe-time copy: heal any podcast whose cover
                # wasn't cached yet (host was down, subscribed before this landed).
                # Re-read: the sync may have just updated artwork_url.
                ensure_artwork_cached(
                    self.conn, get_podcast(self.conn, podcast.id) or podcast, self.cfg.media_dir)
                logger.info("feed_synced", podcast=podcast.title, episodes=count)
            except Exception as e:
                # Drop any partial batch — without this, pending upserts would
                # ride along in whatever commit happens next on this connection.
                self.conn.rollback()
                logger.exception("feed_sync_failed", podcast=podcast.title)
                sentry_sdk.capture_exception()
                record_sync_failure(self.conn, podcast.id, f"{type(e).__name__}: {e}")
        set_worker_last_sync(self.conn, _utcnow_iso())

    def _enqueue_new(self) -> None:
        # find_new_episodes uses each podcast's subscribed_at watermark — only
        # episodes that arrived in the DB after subscribing get auto-enqueued —
        # and drops episodes whose pipeline is complete, has spent its
        # auto-retry budget, or failed within the cooldown, so this runs to a
        # fixed point instead of re-enqueueing every finished episode as a
        # no-op pipeline on every sync.
        new_ids = find_new_episodes(
            self.conn,
            auto_retry_pipelines=self.cfg.auto_retry_pipelines,
            auto_retry_cooldown_hours=self.cfg.auto_retry_cooldown_hours,
        )
        for episode_id in new_ids:
            if self.shutdown.is_set():
                return
            result = enqueue_episode_pipeline(
                self.conn, episode_id, max_attempts=self.cfg.max_attempts,
            )
            if result:
                logger.info("episode_enqueued", episode_id=episode_id,
                            transcribe=result[0], summarize=result[1])
        # Keep the global watermark advancing for `podracer status` visibility.
        set_worker_watermark(self.conn, _sqlite_now(self.conn))

    def _drain_queue(self) -> None:
        while not self.shutdown.is_set():
            self._progress()  # ping before each (possibly long) job runs
            job = claim_next_job(self.conn)
            if job is None:
                return
            self._run_job(job)

    def _run_job(self, job: Job) -> None:
        # Bind job context so every log emitted while this job runs — including
        # the LLM token-usage events deep in summarize — carries job_id /
        # episode_id / job_kind, making per-episode filtering trivial. The
        # context manager resets exactly these on exit (clear_contextvars would
        # wipe anything else an outer scope may have bound).
        with structlog.contextvars.bound_contextvars(
            job_id=job.id, episode_id=job.episode_id, job_kind=job.kind,
        ), sentry_sdk.new_scope() as scope:
            # Tag any Sentry event from this job so GlitchTip issues are
            # filterable by episode/kind (no-op when Sentry isn't initialized).
            scope.set_tag("job_kind", job.kind)
            scope.set_tag("episode_id", str(job.episode_id))
            scope.set_tag("job_id", str(job.id))
            logger.info("job_running", attempt=job.attempts + 1, max_attempts=job.max_attempts)
            try:
                self._dispatch(job)
                mark_job_done(self.conn, job.id)
                logger.info("job_done")
            except Exception as e:
                logger.exception("job_failed", error=str(e))
                # Finish ALL bookkeeping before reporting to Sentry.
                # capture_exception serializes the failing frames, which for a
                # transcribe job can hold the whole audio file; if that blows the
                # memory cgroup (2026-09-18: 11 OOM kills in a row), anything
                # after it never runs. With the report last, the retry budget
                # advances and dependents get blocked even if the report itself
                # is what kills us — instead of orphan recovery requeueing the
                # still-"running" job and the next start dying the same way.
                terminal = mark_job_failed(self.conn, job.id, str(e))
                if terminal:
                    blocked = cascade_block_dependents(self.conn, job.id)
                    logger.warning("job_exhausted_retries", blocked=blocked)
                sentry_sdk.capture_exception(e)

    def _dispatch(self, job: Job) -> None:
        if job.kind == "transcribe":
            transcribe_episode(self.conn, self.cfg, job.episode_id, force=job.force)
        elif job.kind == "summarize":
            summarize_episode(self.conn, self.cfg, job.episode_id, force=job.force)
        else:
            raise ValueError(f"unknown job kind: {job.kind}")
