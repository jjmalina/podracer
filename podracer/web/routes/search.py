import sqlite3

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from podracer.db import (
    enqueue_episode_pipeline,
    get_active_kinds_for_podcast,
    get_episode_by_guid,
    get_episodes,
    get_podcast,
    get_podcast_by_feed_url,
    subscribe,
    summary_exists,
    upsert_episode,
    upsert_podcast,
)
from podracer.download import ensure_artwork_cached
from podracer.feed import fetch_feed
from podracer.process import SYNC_EPISODE_LIMIT, apply_feed, queue_latest_unprocessed_episode
from podracer.search import search_podcasts
from podracer.web.deps import get_db, validate_external_url

router = APIRouter(prefix="/search")


def _format_duration(seconds: int | None) -> str:
    if not seconds:
        return ""
    h, m = divmod(seconds // 60, 60)
    if h:
        return f"{h}h {m:02d}m"
    return f"{m}m"


@router.get("")
def search_form(request: Request):
    return request.app.state.templates.TemplateResponse(request, "search/form.html", {
        "request": request,
    })


@router.get("/results")
def search_results(request: Request, q: str = ""):
    if not q.strip():
        return HTMLResponse("")
    results = search_podcasts(q)
    return request.app.state.templates.TemplateResponse(request, "search/_results.html", {
        "request": request,
        "results": results,
    })


@router.get("/browse")
def browse_feed(request: Request, feed_url: str, db: sqlite3.Connection = Depends(get_db)):
    validate_external_url(feed_url)
    meta, episodes = fetch_feed(feed_url)
    # If we already know this show, link the episodes we already have (and
    # their status) instead of offering to summarize them again.
    podcast = get_podcast_by_feed_url(db, feed_url)
    known = {ep.guid: ep for ep in get_episodes(db, podcast.id)} if podcast else {}
    active = get_active_kinds_for_podcast(db, podcast.id) if podcast else {}
    return request.app.state.templates.TemplateResponse(request, "search/browse.html", {
        "request": request,
        "meta": meta,
        "episodes": episodes,
        "feed_url": feed_url,
        "podcast": podcast,
        "known": known,
        "active": active,
        "format_duration": _format_duration,
    })


@router.post("/summarize")
def summarize_from_search(
    request: Request,
    feed_url: str = Form(...),
    guid: str = Form(...),
    db: sqlite3.Connection = Depends(get_db),
):
    """Ad-hoc: summarize one episode of a show without subscribing to it.

    Records the show (left unsubscribed, so the worker keeps its episode list
    synced but never auto-queues anything from it), lists its recent episodes
    the same way a sync would, and queues the pipeline for just the chosen one.
    The episode lands in the feed's ad-hoc scope and the show under "Ad hoc"
    on the Podcasts page.
    """
    validate_external_url(feed_url)
    cfg = request.app.state.cfg
    meta, episodes = fetch_feed(feed_url)
    feed_ep = next((ep for ep in episodes if ep.guid == guid), None)
    if feed_ep is None:
        raise HTTPException(status_code=404, detail="episode not found in feed")

    # upsert_podcast never touches `subscribed`: a show you already follow
    # stays subscribed, a new one starts unsubscribed.
    podcast_id = upsert_podcast(db, meta.title, meta.author, feed_url,
                                meta.artwork_url, meta.description)
    # Same bounded listing as a worker sync (episodes + tags + last_synced),
    # plus the chosen episode, which may be older than the sync window.
    apply_feed(db, podcast_id, meta, episodes[:SYNC_EPISODE_LIMIT])
    upsert_episode(db, podcast_id, feed_ep)
    db.commit()
    podcast = get_podcast(db, podcast_id)
    if podcast:
        ensure_artwork_cached(db, podcast, cfg.media_dir)

    episode = get_episode_by_guid(db, podcast_id, guid)
    assert episode is not None  # just upserted
    if summary_exists(db, episode.id):
        flash = None
    elif enqueue_episode_pipeline(db, episode.id, max_attempts=cfg.max_attempts):
        flash = "enqueued"
    else:
        flash = "already-queued"
    url = f"/episodes/{episode.id}" + (f"?flash={flash}" if flash else "")
    return RedirectResponse(url=url, status_code=303)


@router.post("/subscribe")
def subscribe_from_search(request: Request, feed_url: str, db: sqlite3.Connection = Depends(get_db)):
    validate_external_url(feed_url)
    cfg = request.app.state.cfg
    # Single parse: metadata for the podcast row, plus episodes + categories.
    meta, episodes = fetch_feed(feed_url, limit=SYNC_EPISODE_LIMIT)
    podcast_id = upsert_podcast(db, meta.title, meta.author, feed_url,
                                meta.artwork_url, meta.description)
    subscribe(db, podcast_id)

    # Sync recent episodes (so the user has something to browse and we can queue
    # the latest) and apply topic tags from the feed's categories.
    apply_feed(db, podcast_id, meta, episodes)

    # Copy the cover now (primary trigger) so the podcast page shows it
    # immediately; the worker sync is the backstop if this fetch fails.
    podcast = get_podcast(db, podcast_id)
    if podcast:
        ensure_artwork_cached(db, podcast, cfg.media_dir)

    queue_latest_unprocessed_episode(db, cfg, podcast_id)

    return RedirectResponse(url=f"/podcasts/{podcast_id}", status_code=303)
