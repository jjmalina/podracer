"""SQLite data layer for podracer.

This package is the only place that talks to the database. Imports
re-export everything so callers can keep using `from podracer.db import X`.
"""
from podracer.db.connection import (
    DEFAULT_DB_PATH,
    DEFAULT_MEDIA_DIR,
    get_config,
    get_connection,
    init_db,
    set_config,
)
from podracer.db.episodes import (
    FEED_SCOPES,
    count_episodes,
    count_recent_episodes,
    get_episode,
    get_episode_by_guid,
    get_episode_count,
    get_episodes,
    get_recent_episodes,
    list_episodes,
    update_episode_download,
    upsert_episode,
)
from podracer.db.jobs import (
    HEARTBEAT_KEY,
    LAST_SYNC_KEY,
    NEEDS_PIPELINE_PREDICATE,
    WATERMARK_KEY,
    cancel_job,
    cascade_block_dependents,
    claim_next_job,
    enqueue_episode_pipeline,
    find_new_episodes,
    get_active_kind,
    get_active_kinds_for_podcast,
    get_blocked_jobs,
    get_done_jobs,
    get_failed_jobs,
    get_job,
    get_job_counts,
    get_queued_jobs,
    get_running_jobs,
    get_worker_heartbeat,
    get_worker_last_sync,
    get_worker_watermark,
    init_worker_watermark,
    mark_job_done,
    mark_job_failed,
    needs_pipeline_params,
    reset_running_jobs,
    retry_job,
    set_worker_heartbeat,
    set_worker_last_sync,
    set_worker_watermark,
)
from podracer.db.podcasts import (
    count_podcasts,
    get_all_podcasts,
    get_all_tags,
    get_podcast,
    get_podcast_by_feed_url,
    get_podcasts,
    get_subscribed_podcasts,
    set_podcast_artwork_path,
    set_podcast_tags,
    subscribe,
    unsubscribe,
    update_podcast_synced,
    upsert_podcast,
)
from podracer.db.summaries import (
    delete_summary,
    get_summary,
    save_summary,
    summary_exists,
)
from podracer.db.transcripts import (
    get_transcript,
    save_transcript,
    transcript_exists,
)

__all__ = [
    # connection
    "DEFAULT_DB_PATH", "DEFAULT_MEDIA_DIR",
    "get_connection", "init_db", "get_config", "set_config",
    # podcasts
    "upsert_podcast", "subscribe", "unsubscribe", "get_podcast",
    "get_subscribed_podcasts", "get_all_podcasts", "update_podcast_synced",
    "set_podcast_artwork_path", "set_podcast_tags", "get_all_tags",
    "get_podcasts", "count_podcasts", "get_podcast_by_feed_url",
    # episodes
    "upsert_episode", "get_episode", "get_episodes", "get_episode_count",
    "get_episode_by_guid", "FEED_SCOPES",
    "update_episode_download", "get_recent_episodes", "count_recent_episodes",
    "list_episodes", "count_episodes",
    # transcripts
    "save_transcript", "get_transcript", "transcript_exists",
    # summaries
    "save_summary", "get_summary", "delete_summary", "summary_exists",
    # jobs / watermark
    "WATERMARK_KEY", "LAST_SYNC_KEY", "HEARTBEAT_KEY",
    "NEEDS_PIPELINE_PREDICATE", "needs_pipeline_params",
    "init_worker_watermark", "get_worker_watermark", "set_worker_watermark",
    "get_worker_last_sync", "set_worker_last_sync",
    "get_worker_heartbeat", "set_worker_heartbeat",
    "enqueue_episode_pipeline", "find_new_episodes", "get_active_kinds_for_podcast",
    "claim_next_job", "mark_job_done", "mark_job_failed",
    "cascade_block_dependents", "reset_running_jobs",
    "get_job_counts", "get_running_jobs", "get_queued_jobs",
    "get_done_jobs", "get_failed_jobs", "get_blocked_jobs",
    "get_job", "retry_job", "cancel_job", "get_active_kind",
]
