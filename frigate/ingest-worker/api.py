import base64
import logging
import os
from datetime import datetime, timedelta, timezone

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

import admin
import ai_worker
import config
import crop
import crop_worker
import db
import hourly_summaries
import llm
import mqtt_ingest
import profile_config
import profile_store
import profile_validator
import report
import scheduled_reports
import schemas
import telegram
import video
from auth import require_api_key, require_api_key_header_or_query

# Set once by main.py right after profiles.yaml is loaded (same pattern mqtt_ingest.py's own
# module-level _profile already uses) -- lets /admin/overview resolve real per-deployment
# profiles.yaml settings instead of only ever showing config.py's hardcoded fallback constants.
logger = logging.getLogger(__name__)

_profile: dict | None = None


def set_profile(profile: dict | None) -> None:
    global _profile
    _profile = profile

app = FastAPI(
    title="ingest-worker",
    description=(
        "Frigate event ingest + crop worker, a read-only query/report API, and the AI-stage queue "
        "mechanics (claim/complete/fail) n8n's Metadata Processor calls. /health, /status, "
        "/crop/{id}, /retention/run are unauthenticated admin/debug endpoints for manual testing "
        "-- not part of the normal pipeline. Everything under /events, /sightings, /stats, "
        "/reports, /ai-queue, /retention/purge, /admin requires an X-API-Key header (use the "
        "Authorize button below). A web dashboard over the /admin/* endpoints is at /ui/admin. "
        "ingest-worker never calls an LLM itself -- the actual VLM call and prompt still live in "
        "n8n; this only executes the claim/retry-with-cap mechanics and stores whatever result "
        "n8n posts back. Swagger UI at /docs, ReDoc at /redoc."
    ),
)


def _resolve_window(
    start: datetime | None, end: datetime | None, hours: float
) -> tuple[datetime, datetime]:
    resolved_end = end or datetime.now(timezone.utc)
    resolved_start = start or (resolved_end - timedelta(hours=hours))
    return resolved_start, resolved_end


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/status")
def status():
    # retention/oldest_available_start_ts let a caller (the Q&A agent) tell "nothing happened in
    # that range" apart from "that range was already purged" -- see db.get_retention_info.
    # version/build_sha/build_date/github_url are purely informational (the web UI's footer, see
    # static/app.js's fetchVersionInfo) -- baked into the image at build time, see config.py.
    return {
        "breakdown": db.get_status_breakdown(),
        **db.get_retention_info(),
        "version": config.APP_VERSION,
        "build_sha": config.APP_BUILD_SHA,
        "build_date": config.APP_BUILD_DATE,
        "github_url": config.GITHUB_REPO_URL,
    }


@app.post("/crop/{event_id}")
def crop_one(event_id: int):
    """Manually run the crop step for one raw_event, bypassing the queue/claim logic entirely.
    Useful to test a single event without waiting for the poll loop or fighting PARALLEL_LIMIT."""
    row = db.get_raw_event(event_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"raw_event {event_id} not found")
    crop_worker.process_claimed_event(row)
    updated = db.get_raw_event(event_id)
    return {"event_id": event_id, "crop_status": updated["crop_status"]}


@app.post("/retention/run")
def run_retention_now():
    """Manually trigger the same retention sweep the poll loop runs on its own schedule."""
    db.run_retention_cleanup(config.RETENTION_MONTHS)
    return {"retention_months": config.RETENTION_MONTHS, "ran": True}


@app.post("/retention/purge", tags=["retention"], dependencies=[Depends(require_api_key)])
def purge_old_records(
    older_than_days: int = Query(..., ge=1, description="Delete/clear data with start_ts older than this many days"),
    confirm: bool = Query(False, description="Must be true to actually delete. Omitted/false previews counts only -- no rows are removed"),
    only_media: bool = Query(True, description="Default true: keeps every row and all its text/structured AI analysis (including embeddings) -- only clears the media categories selected below, so old data stays searchable with just the media gone. false: deletes the rows entirely (raw_events, visits, and their dependent sightings) -- today's original full purge -- and rebuilds the vector search index afterward against whatever data remains. When false, the delete_* params below are ignored entirely (a full row delete already covers all of their columns)."),
    delete_video: bool = Query(True, description="only_media=true only: delete stored video clip files off disk and clear video_path (raw_events and visits)."),
    delete_snapshots: bool = Query(False, description="only_media=true only: clear raw_events.crop_image_base64 (the per-event still crop, aka 'Event Snapshots')."),
    delete_event_images: bool = Query(True, description="only_media=true only: delete the events stage's own full-resolution crop files off disk and clear raw_events.image_path (STORE_EVENT_IMAGES). Single-object-type-per-row, so unlike video/snapshots for visits, this applies cleanly under an object_label-scoped purge too."),
    object_label: str | None = Query(None, description="Restrict this purge to a single Frigate object label (e.g. 'car'). Only ever affects raw_events and their sightings -- visits/visit_summaries are never touched when this is set, since a visit can span multiple distinct object types and there's no single-type-safe way to decide the visit row belongs to just one type's purge. Omit for the existing all-types behavior, which does cover visits/visit_summaries same as before this param existed."),
    camera: str | None = Query(None, description="Restrict this purge to a single Frigate camera. Unlike object_label, this DOES apply to visits/visit_summaries too -- visit grouping is per-camera only, so a visit's own `cameras` column is always a single, unambiguous value. Composes with object_label (both can be set at once)."),
):
    """Ad-hoc bulk purge with a caller-chosen cutoff, independent of the scheduled
    RETENTION_MONTHS sweep -- e.g. to clear out a backlog of old test data, reclaim space sooner
    than the configured retention window, or (only_media=true, the default) strip old
    media while keeping every row's AI analysis text and plate reads searchable indefinitely.
    only_media mode is itself three independently toggleable categories (delete_video/
    delete_snapshots/delete_event_images) rather than one all-or-nothing "media" concept, since
    they have very different storage cost and "still worth keeping" answers. Unlike /retention/run,
    the cutoff here is caller-controlled and the delete has no undo, so this requires X-API-Key and
    defaults to a dry run: call once without confirm=true to see how many rows/files would be
    affected, then again with confirm=true to actually apply it."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=older_than_days)
    if only_media:
        counts = db.purge_media_older_than(
            cutoff, execute=confirm, object_label=object_label, camera=camera,
            delete_video=delete_video, delete_snapshots=delete_snapshots,
            delete_event_images=delete_event_images,
        )
        return {
            "cutoff": cutoff, "dry_run": not confirm, "only_media": True, "object_label": object_label,
            "camera": camera,
            "delete_video": delete_video, "delete_snapshots": delete_snapshots,
            "delete_event_images": delete_event_images,
            "counts": counts,
        }
    counts = db.purge_older_than(cutoff, execute=confirm, object_label=object_label, camera=camera)
    result = {
        "cutoff": cutoff, "dry_run": not confirm, "only_media": False,
        "object_label": object_label, "camera": camera, "counts": counts,
    }
    if confirm:
        # A full purge can remove a large fraction of the embedded rows the HNSW index was built
        # over -- rebuilding it against whatever survives keeps the index accurate/compact rather
        # than leaving it sized for data that's now gone.
        result["reindexed"] = db.reindex_vector_indexes()
    return result


@app.post("/events/delete", response_model=schemas.EventDeleteResponse, tags=["admin"], dependencies=[Depends(require_api_key)])
def delete_events(request: schemas.EventDeleteRequest):
    """Permanently delete specific raw_events, and sweep any visit they leave empty.

    Built for cleaning up false alarms (repeated re-detections of one parked car, which cluster at
    a few seconds each -- see CLAUDE.md's min_event_duration_seconds notes). Distinct from
    POST /retention/purge, which is age-based housekeeping across everything past a cutoff; this
    is selective and interactive.

    Two-step by design, same dry-run-first contract /retention/purge uses:

    1. POST with filters and no `confirm` -- returns the counts plus a `sample` of matching events
       (thumbnail-ready fields) for the admin dashboard's preview grid. Nothing is deleted.
    2. POST with `event_ids` (the ones left ticked in that grid) and `confirm=true` -- deletes
       exactly those.

    Visit handling is the part that can't be done by deleting rows alone: a visit whose every
    linked raw_event is in the selection would otherwise survive as an empty shell, still listed
    on the Visits tab with nothing behind it. Those are deleted too, along with their
    visit_summaries and stored clip. A visit that keeps at least one event is left
    alone -- only its now-shorter event list changes.

    A request with neither `event_ids` nor any filter is rejected (400) rather than treated as
    "match everything" -- deleting the entire table should never be one missing parameter away.
    """
    selection = {
        "event_ids": request.event_ids,
        "camera": request.camera,
        "object_label": request.object_label,
        "start": request.start,
        "end": request.end,
        "max_duration_seconds": request.max_duration_seconds,
        "ai_status": request.ai_status,
        "q": request.q,
    }
    try:
        if not request.confirm:
            preview = db.preview_event_deletion(limit=request.limit, offset=request.offset, **selection)
            return {"confirmed": False, **preview}
        result = db.delete_events(**selection)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"confirmed": True, **result, "sample": [], "sample_truncated": False}


@app.post("/embeddings/backfill", tags=["sightings"], dependencies=[Depends(require_api_key)])
def backfill_embeddings(
    limit: int = Query(50, ge=1, le=500, description="Max rows per sighting type to process in this call -- call repeatedly (each with confirm=true) until the counts reach zero for a larger backlog."),
    confirm: bool = Query(False, description="Must be true to actually call the embedding model and update rows. Omitted/false previews counts only -- no embedding calls are made."),
):
    """Fills in the embedding column for sightings that existed before semantic search was added
    (or came from any run that didn't attach one) -- calls llama_slot_proxy directly
    (LLAMA_PROXY_BASE_URL/LLAMA_PROXY_EMBED_PATH) to re-embed each sighting's own already-stored
    fields, independent of AI_EVENTS_STAGE_ENABLED and without re-running the VLM. Defaults to a dry run
    like /retention/purge: call once without confirm=true to see how many rows are missing an
    embedding, then repeatedly with confirm=true (bounded by limit per call) until both counts
    reach zero."""
    if not confirm:
        return {"confirm": False, **db.count_sightings_missing_embedding()}
    if not config.LLAMA_PROXY_BASE_URL:
        raise HTTPException(status_code=400, detail="LLAMA_PROXY_BASE_URL is not configured")
    return {"confirm": True, **ai_worker.run_embedding_backfill(limit)}


@app.get("/object-types", tags=["events"], dependencies=[Depends(require_api_key)])
def get_object_types():
    """Configured object labels (OBJECT_TYPES, comma-separated in .env) -- lets the web UI's Type
    filter dropdown stay in sync with whatever labels your Frigate config actually produces
    (e.g. car/truck/person/dog) without a frontend code change."""
    return {"object_types": config.OBJECT_TYPES}


@app.get("/cameras", tags=["events"], dependencies=[Depends(require_api_key)])
def get_cameras():
    """Distinct camera names actually present in raw_events -- unlike /object-types (a manually
    maintained env var), this is queried live so the web UI's Camera filter dropdown always
    reflects reality rather than needing a config bump whenever a camera is added/renamed."""
    return {"cameras": db.get_distinct_cameras()}


@app.get("/events", response_model=list[schemas.EventSummary], tags=["events"], dependencies=[Depends(require_api_key)])
def get_events(
    response: Response,
    object_type: str | None = Query(None, description="Comma-separated Frigate object labels, e.g. 'car,truck'. Omit or pass 'all' for no filter"),
    camera: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    crop_status: str | None = None,
    ai_status: str | None = None,
    video_status: str | None = None,
    has_media: bool = Query(True, description="Only return rows with a stored crop image and/or video -- default true, since a row with neither (crop_status not yet 'done', including 'skipped') has nothing to show. Pass false to see every row regardless."),
    event_id: int | None = Query(None, description="Exact-match a single event by id -- ignores the start/end/hours window entirely, since you're looking for one specific known event, not browsing a range."),
    visit_id: int | None = Query(None, description="Every raw_event linked to one specific visit -- ignores the start/end/hours window and has_media default entirely, same reasoning as event_id: you're looking for every det_id a visit grouped, not browsing a range. Lets the web UI's visit lightbox show all connected events, not just the deduped AI-analyzed ones GET /visits/{id}/sightings returns."),
    q: str | None = Query(None, description="Free-text search (substring, case-insensitive) across the AI analysis result -- vehicle color/body_type/make/model/notable_features/plate/notes, or person description/notes. Only matches rows that already have a sighting (ai_status='done'). Combines with start/end/hours (and every other filter) rather than bypassing them -- searches within the selected window, not your whole history."),
    hours: float = Query(1, gt=0, description="Used when start/end aren't both given -- window is the last N hours (default: last 1 hour). Ignored if event_id/visit_id is given; still applies alongside q."),
    limit: int = Query(20, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    """List raw_events, most recent first. Defaults to the last 1 hour, every object type, every
    ai_status, media-only -- matching the web report's default view. No image field -- keeps list
    responses small; use GET /events/{id} for full detail or GET /events/{id}/thumbnail for a
    small preview image. Sets an X-Total-Count response header (total rows matching the same
    filters, ignoring limit/offset) so a caller can compute a page count without a second request."""
    if event_id is not None or visit_id is not None:
        resolved_start = resolved_end = None
    else:
        resolved_start, resolved_end = _resolve_window(start, end, hours)
    total = db.count_events(
        object_type, camera, resolved_start, resolved_end,
        crop_status, ai_status, video_status, has_media, event_id, q, visit_id,
    )
    response.headers["X-Total-Count"] = str(total)
    return db.list_events(
        object_type, camera, resolved_start, resolved_end,
        crop_status, ai_status, video_status, has_media, event_id, q, limit, offset, visit_id,
    )


@app.get("/visits", response_model=list[schemas.VisitSummary], tags=["events"], dependencies=[Depends(require_api_key)])
def get_visits(
    response: Response,
    object_type: str | None = Query(None, description="Comma-separated Frigate object labels, e.g. 'car,truck'. Matches if the visit contains any of the given types. Omit or pass 'all' for no filter"),
    camera: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    q: str | None = Query(None, description="Free-text search (substring, case-insensitive) across every linked raw_event's AI analysis result -- matches the visit if ANY of its grouped events matches, same fields GET /events' own q searches. Combines with start/end/hours (and every other filter) rather than bypassing them -- searches within the selected window, not your whole history."),
    hours: float = Query(1, gt=0, description="Used when start/end aren't both given -- window is the last N hours (default: last 1 hour). Still applies alongside q."),
    limit: int = Query(20, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    """List visits (Frigate review/alert-grouped raw_events), most recent first -- a comparison
    view alongside GET /events: one row per real-world activity segment instead of one per
    tracked-object det_id, so duplicate det_ids from tracker re-ID/label flicker collapse into a
    single row. representative_event_id is the visit's earliest-linked raw_event (used for the
    thumbnail/lightbox); event_count is how many det_ids were grouped into it. Read-only and
    purely additive -- doesn't affect GET /events, the AI queue, or Telegram notifications. Sets
    an X-Total-Count response header (total visits matching the same filters, ignoring
    limit/offset) so a caller can compute a page count without a second request."""
    resolved_start, resolved_end = _resolve_window(start, end, hours)
    total = db.count_visits(object_type, camera, resolved_start, resolved_end, q)
    response.headers["X-Total-Count"] = str(total)
    return db.list_visits(object_type, camera, resolved_start, resolved_end, q, limit, offset)


@app.get("/visits/{visit_id}/sightings", response_model=schemas.VisitSightings, tags=["events"], dependencies=[Depends(require_api_key)])
def get_visit_sightings(visit_id: int):
    """Every AI analysis result linked to this visit, not just the representative event's --
    claim_ai_batch analyzes one representative event per distinct object type a visit grouped
    together (see its only_visit_representative comment), so a visit spanning e.g. a car and a
    person has one sighting each here, not just whichever was analyzed first. GET /events/{id}
    still only ever returns a single event's own sighting; this is the visit-scoped combined view
    the web UI's lightbox uses instead."""
    if db.get_visit(visit_id) is None:
        raise HTTPException(status_code=404, detail=f"visit {visit_id} not found")
    return {
        "sightings": db.get_sightings_for_visit(visit_id),
        "visit_summary": db.get_visit_summary(visit_id),
    }


@app.get("/events/{event_id}", response_model=schemas.EventDetail, tags=["events"], dependencies=[Depends(require_api_key)])
def get_event(event_id: int):
    """Single event's full detail, including its stored crop_image_base64 and, once
    ai_status='done', the AI analysis result."""
    row = db.get_raw_event(event_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"raw_event {event_id} not found")
    row = dict(row)
    row["sighting"] = db.get_sighting_for_event(event_id)
    return row


@app.get("/events/{event_id}/thumbnail", tags=["events"], dependencies=[Depends(require_api_key_header_or_query)])
def get_event_thumbnail(event_id: int):
    """A small on-the-fly JPEG (THUMBNAIL_MAX_DIMENSION, reuses report.py's same scale-down
    helper) for the web report's grid view -- keeps GET /events list-sized responses light by
    never embedding the full image there. Prefers the full-resolution file on disk (image_path,
    STORE_EVENT_IMAGES) if present, then the AI-facing copy in Postgres (crop_image_base64), then a
    frame pulled from the stored video (belt and suspenders -- in practice a video always implies a
    crop image already exists). Accepts X-API-Key header or ?api_key= query param since this is
    loaded directly by an <img> tag."""
    row = db.get_raw_event_media(event_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"raw_event {event_id} not found")
    if row.get("image_path") and os.path.isfile(row["image_path"]):
        with open(row["image_path"], "rb") as f:
            image_base64 = base64.b64encode(f.read()).decode()
        thumbnail_base64 = crop.scale_image_base64(image_base64, config.THUMBNAIL_MAX_DIMENSION)
        return Response(content=base64.b64decode(thumbnail_base64), media_type="image/jpeg")
    if row.get("crop_image_base64"):
        thumbnail_base64 = crop.scale_image_base64(row["crop_image_base64"], config.THUMBNAIL_MAX_DIMENSION)
        return Response(content=base64.b64decode(thumbnail_base64), media_type="image/jpeg")
    if row.get("video_path") and os.path.isfile(row["video_path"]):
        return Response(content=video.extract_frame_jpeg(row["video_path"], config.THUMBNAIL_MAX_DIMENSION), media_type="image/jpeg")
    raise HTTPException(status_code=404, detail=f"No crop image or video for raw_event {event_id}")


@app.get("/events/{event_id}/image", tags=["events"], dependencies=[Depends(require_api_key_header_or_query)])
def get_event_image(event_id: int):
    """Full-size image as raw JPEG bytes -- used by the web report's lightbox when an event has no
    video, or when viewing the still image side of an event that has both. Prefers the
    full-resolution file on disk (image_path, STORE_EVENT_IMAGES) if present, then the AI-facing
    copy stored in Postgres (crop_image_base64), then a frame pulled from the stored video.
    Accepts X-API-Key header or ?api_key= query param since this is loaded directly by an <img>
    tag."""
    row = db.get_raw_event_media(event_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"raw_event {event_id} not found")
    if row.get("image_path") and os.path.isfile(row["image_path"]):
        return FileResponse(row["image_path"], media_type="image/jpeg")
    if row.get("crop_image_base64"):
        return Response(content=base64.b64decode(row["crop_image_base64"]), media_type="image/jpeg")
    if row.get("video_path") and os.path.isfile(row["video_path"]):
        return Response(content=video.extract_frame_jpeg(row["video_path"]), media_type="image/jpeg")
    raise HTTPException(status_code=404, detail=f"No crop image or video for raw_event {event_id}")


@app.get("/visits/{visit_id}/thumbnail", tags=["events"], dependencies=[Depends(require_api_key_header_or_query)])
def get_visit_thumbnail(visit_id: int):
    """A small on-the-fly image for the Visits view grid -- prefers the representative event's own
    full-resolution file on disk (image_path, STORE_EVENT_IMAGES), then its AI-facing copy in
    Postgres (crop_image_base64), falling back to a frame from the visit's own stored video, same
    belt-and-suspenders reasoning as GET /events/{id}/thumbnail. Accepts X-API-Key header or
    ?api_key= query param since this is loaded directly by an <img> tag."""
    visit = db.get_visit(visit_id)
    if visit is None:
        raise HTTPException(status_code=404, detail=f"visit {visit_id} not found")
    representative = db.get_representative_event_for_visit(visit_id) or {}
    image_path = representative.get("image_path")
    if image_path and os.path.isfile(image_path):
        with open(image_path, "rb") as f:
            image_base64 = base64.b64encode(f.read()).decode()
        thumbnail_base64 = crop.scale_image_base64(image_base64, config.THUMBNAIL_MAX_DIMENSION)
        return Response(content=base64.b64decode(thumbnail_base64), media_type="image/jpeg")
    if representative.get("crop_image_base64"):
        thumbnail_base64 = crop.scale_image_base64(representative["crop_image_base64"], config.THUMBNAIL_MAX_DIMENSION)
        return Response(content=base64.b64decode(thumbnail_base64), media_type="image/jpeg")
    if visit.get("video_path") and os.path.isfile(visit["video_path"]):
        return Response(content=video.extract_frame_jpeg(visit["video_path"], config.THUMBNAIL_MAX_DIMENSION), media_type="image/jpeg")
    raise HTTPException(status_code=404, detail=f"No crop image or video for visit {visit_id}")


@app.get("/visits/{visit_id}/image", tags=["events"], dependencies=[Depends(require_api_key_header_or_query)])
def get_visit_image(visit_id: int):
    """Full-size image as raw JPEG bytes -- same source preference as GET /visits/{id}/thumbnail
    (representative event's full-resolution file, then its AI-facing crop, then a frame from the
    visit's stored video), used by the web report's lightbox when viewing a Visits-view card.
    Accepts X-API-Key header or ?api_key= query param since this is loaded directly by an <img>
    tag."""
    visit = db.get_visit(visit_id)
    if visit is None:
        raise HTTPException(status_code=404, detail=f"visit {visit_id} not found")
    representative = db.get_representative_event_for_visit(visit_id) or {}
    image_path = representative.get("image_path")
    if image_path and os.path.isfile(image_path):
        return FileResponse(image_path, media_type="image/jpeg")
    if representative.get("crop_image_base64"):
        return Response(content=base64.b64decode(representative["crop_image_base64"]), media_type="image/jpeg")
    if visit.get("video_path") and os.path.isfile(visit["video_path"]):
        return Response(content=video.extract_frame_jpeg(visit["video_path"]), media_type="image/jpeg")
    raise HTTPException(status_code=404, detail=f"No crop image or video for visit {visit_id}")


@app.get("/media/video/{event_id}", tags=["events"], dependencies=[Depends(require_api_key_header_or_query)])
def get_event_video(event_id: int):
    """Streams the stored clip off disk (range requests supported via Starlette's FileResponse,
    so the browser's video scrubber works) -- never queried through Postgres, video_path only
    ever points at a file under VIDEO_STORAGE_PATH. Accepts X-API-Key header or ?api_key= query
    param since this is loaded directly by a <video> tag."""
    video_path = db.get_raw_event_video_path(event_id)
    if not video_path:
        raise HTTPException(status_code=404, detail=f"No video for raw_event {event_id}")
    if not os.path.isfile(video_path):
        raise HTTPException(status_code=404, detail=f"Video file missing on disk for raw_event {event_id}")
    return FileResponse(video_path, media_type="video/mp4", filename=os.path.basename(video_path))


@app.get("/media/video/visit/{visit_id}", tags=["events"], dependencies=[Depends(require_api_key_header_or_query)])
def get_visit_video(visit_id: int):
    """Visits-flow counterpart to GET /media/video/{event_id} -- a visit's own clip
    (STORE_VIDEO_ALERTS/alert_video_worker.py) lives under VIDEO_STORAGE_PATH_ALERTS, a completely
    separate storage location from any raw_event's video_path, so it needs its own endpoint rather
    than overloading the event one with two different id spaces."""
    row = db.get_visit(visit_id)
    if row is None or not row.get("video_path"):
        raise HTTPException(status_code=404, detail=f"No video for visit {visit_id}")
    video_path = row["video_path"]
    if not os.path.isfile(video_path):
        raise HTTPException(status_code=404, detail=f"Video file missing on disk for visit {visit_id}")
    return FileResponse(video_path, media_type="video/mp4", filename=os.path.basename(video_path))


@app.get("/sightings", response_model=list[schemas.Sighting], tags=["sightings"], dependencies=[Depends(require_api_key)])
def get_sightings(
    camera: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    object_label: str | None = Query(None, description="Exact match against the Frigate object label (e.g. 'car', 'dog') -- omit for every type"),
    q: str | None = Query(None, description="Substring match against the sighting's description"),
    limit: int = Query(20, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    """Sightings, most recent first -- e.g. ?object_label=car&limit=10 for the last 10 cars.
    Replaces the former /sightings/vehicles and /sightings/persons (one universal list now, no
    per-type endpoints)."""
    return db.get_sightings(camera, start, end, object_label, q, limit, offset)


@app.get("/stats/summary", response_model=schemas.StatsSummary, tags=["stats"], dependencies=[Depends(require_api_key)])
def get_stats_summary(
    start: datetime | None = None,
    end: datetime | None = None,
    hours: float = Query(24, gt=0, description="Used when start/end aren't both given -- window is the last N hours"),
):
    """Aggregate counts (total events/sightings, breakdown by camera/object type/day) over a
    time window -- defaults to the last 24 hours."""
    resolved_start, resolved_end = _resolve_window(start, end, hours)
    return db.get_stats_summary(resolved_start, resolved_end)


@app.get("/reports/generate", response_model=schemas.ReportResponse, tags=["reports"], dependencies=[Depends(require_api_key)])
def generate_report(
    start: datetime | None = None,
    end: datetime | None = None,
    hours: float = Query(24, gt=0, description="Used when start/end aren't both given -- window is the last N hours"),
    source: str = Query("events", pattern="^(events|visits)$", description="'events' (default) includes every sighting independently -- today's exact behavior. 'visits' dedups the same way POST /ai-queue/claim's source=visits does: only the sighting for a visit's earliest-linked raw_event, plus every sighting whose raw_event was never grouped into a visit -- for an alerts-scoped report where one real-world visit shouldn't show up once per det_id."),
    include_image: bool = Query(True, description="False skips the row image entirely, for a caller that wants the smallest possible payload -- the field is never even fetched from Postgres in that mode."),
    object_label: str | None = Query(None, description="Restrict the report to a single Frigate object label (e.g. 'car') -- for a per-type report alongside the default report covering every type. Omit for no filter (today's behavior)."),
):
    """Builds the same HTML report daily-report.json used to build itself in a Code node --
    n8n now just calls this and emails/Telegrams the result. Each row's inline image is a small
    on-the-fly thumbnail (never touching the stored full-quality crop); the full-size image is
    still available via the report's click-to-enlarge lightbox, embedded once, not twice."""
    resolved_start, resolved_end = _resolve_window(start, end, hours)
    return report.generate_report(resolved_start, resolved_end, source, include_image, object_label)


@app.get("/reports/scheduled", tags=["reports"], dependencies=[Depends(require_api_key)])
def get_scheduled_reports(limit: int = Query(20, ge=1, le=200)):
    """How profiles.yaml's scheduled-report settings were resolved (report groups per object type,
    each schedule's last window and next send time) plus the most recent generated reports."""
    return {**scheduled_reports.describe(_profile), "recent": db.list_scheduled_reports(limit)}


def _parse_month(month: str | None, profile) -> tuple[datetime | None, datetime | None]:
    if not month:
        return None, None
    try:
        first = datetime.strptime(month, "%Y-%m").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="month must look like 2026-12")
    win = hourly_summaries.period_window(profile, "month", first)
    return win["since"], win["until"]


@app.get("/reports/scheduled/history", tags=["reports"], dependencies=[Depends(require_api_key)])
def get_scheduled_report_history(
    month: str | None = Query(None, description="Only reports whose window starts in this month (YYYY-MM, reports timezone). Omit for all time."),
    camera: str | None = Query(None),
    group: str | None = Query(None, description="Report group key ('all', 'car+truck', ...)"),
    schedule: str | None = Query(None, description="Schedule name ('night', 'day', ...)"),
    status: str | None = Query(None, pattern="^(processing|retry|failed|done|skipped)$"),
    limit: int = Query(20, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    """Every generated scheduled report, newest window first, filterable and paged -- backs the
    admin page's Report history. `total` counts every match, ignoring limit/offset."""
    start, end = _parse_month(month, _profile)
    filters = dict(start=start, end=end, camera=camera, group_key=group, schedule_name=schedule, status=status)
    return {
        "total": db.count_scheduled_reports(**filters),
        "limit": limit, "offset": offset,
        "items": db.list_scheduled_reports(limit, offset, **filters),
    }


@app.get("/reports/hourly", tags=["reports"], dependencies=[Depends(require_api_key)])
def get_hourly_summaries(
    hours: int = Query(48, ge=1, le=24 * 14, description="How many hours back to show, ending with the current hour (ignored when `view` is given)"),
    camera: str | None = Query(None, description="Only this camera"),
    view: str | None = Query(None, pattern="^(day|week|month)$", description="A calendar period instead of the last N hours: day and week have one cell per hour, month one cell per day"),
    date_: str | None = Query(None, alias="date", description="Any date inside the period (YYYY-MM-DD, reports timezone). Default: today."),
):
    """What the database holds in hourly digests (hourly_summaries.py) -- backs the admin page's
    coverage grid: one cell per camera x object type x hour that had events or has a digest, each
    with a state (done / no_text / stale / pending / collecting / processing / retry / failed /
    off), plus totals and the active settings. With `view`, a calendar period with `prev`/`next`
    dates for paging; `view=month` returns `day_cells` (hours rolled up per day) instead of
    `cells`. Digest text isn't included; see GET /reports/hourly/{id}."""
    if view is None:
        return hourly_summaries.coverage(_profile, hours, camera)
    anchor = None
    if date_:
        try:
            anchor = datetime.strptime(date_, "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(status_code=400, detail="date must look like 2026-12-02")
    return hourly_summaries.period_coverage(_profile, view, anchor, camera)


@app.get("/reports/hourly/{summary_id}", tags=["reports"], dependencies=[Depends(require_api_key)])
def get_hourly_summary(summary_id: int):
    row = db.get_hourly_summary(summary_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Hourly digest not found")
    return row


@app.post("/reports/hourly/{summary_id}/regenerate", tags=["reports"], dependencies=[Depends(require_api_key)])
def regenerate_hourly_summary(summary_id: int):
    """Queues one hour's digest to be rebuilt by the next tick (about a minute) -- e.g. after
    changing report_hourly_prompt."""
    if not db.regenerate_hourly_summary(summary_id):
        raise HTTPException(status_code=404, detail="Hourly digest not found")
    return {"id": summary_id, "status": "retry"}


@app.post("/reports/scheduled/preview", tags=["reports"], dependencies=[Depends(require_api_key)])
def preview_scheduled_report(
    camera: str = Query(scheduled_reports.ALL_CAMERAS, description="Camera name, or '*' (default) for one report across every camera"),
    schedule: str | None = Query(None, description="Schedule name (e.g. 'night') -- report that schedule's most recent window. Omit to use `hours` instead."),
    hours: float = Query(24, gt=0, le=24 * 31, description="When no schedule is given: report the last N hours, ending now"),
    group: str = Query(scheduled_reports.ALL_GROUP_KEY, description="Report group key from GET /reports/scheduled ('all', or e.g. 'person' / 'car+truck') -- picks the object types and prompt"),
    send: bool = Query(False, description="Also send the result to Telegram. Never recorded, so it doesn't stop the real scheduled send."),
    source: str = Query("hourly", pattern="^(hourly|raw)$", description="'hourly' (default): built from the stored hourly digests, with raw sightings only for hours that have none. 'raw': every sighting goes to the model -- slow on a busy window, for when the digests are missing or suspect."),
    start: datetime | None = Query(None, description="Custom window start (ISO 8601, with timezone). Takes precedence over schedule/hours."),
    end: datetime | None = Query(None, description="Custom window end (ISO 8601). Defaults to now when only start is given."),
):
    """Generates a report on demand -- a custom start/end range, a schedule's most recent window,
    or the last N hours -- for trying out a prompt or getting a report right now. Backs the admin
    page's "Generate report" button. Works even when reports aren't enabled/scheduled (uses the
    defaults: prompt). Always produces text (even for an empty window)."""
    if end is not None and start is None:
        raise HTTPException(status_code=400, detail="end needs a start")
    if start is not None:
        if start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)
        end = (end or datetime.now(timezone.utc))
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        if end <= start:
            raise HTTPException(status_code=400, detail="end must be after start")
        if end - start > timedelta(days=31):
            raise HTTPException(status_code=400, detail="A custom range can be at most 31 days")
    try:
        result = scheduled_reports.preview(_profile, group, camera, schedule_name=schedule, hours=hours,
                                           source=source, start=start, end=end)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc.args[0]))
    except Exception as exc:
        llm.log_call_failure(logger, "On-demand report (group=%s camera=%s) failed", group, camera)
        raise HTTPException(status_code=502, detail=f"Report generation failed: {exc}")
    if send:
        result["telegram_message_id"] = telegram.send_text(result["text"])
    return result


@app.post("/ai-queue/claim", response_model=schemas.ClaimResponse, tags=["ai-queue"], dependencies=[Depends(require_api_key)])
def claim_ai_batch(
    object_types: str = Query("car,truck,person", description="Comma-separated Frigate object labels to claim"),
    parallel_limit: int = Query(3, ge=1, description="Max rows allowed ai_status='processing' at once"),
    stale_minutes: int = Query(5, ge=1, description="Reap rows stuck 'processing' longer than this"),
    max_age_hours: float | None = Query(None, gt=0, description="If set, never claim rows older than this many hours -- lets a backlog age out instead of being processed once it's stale. Omit for no age limit (default)."),
    require_video: bool = Query(False, description="If true, only claim rows that also have a stored video ready (video_status='done'), not just a crop image. Default false -- an image is always guaranteed regardless (crop_status='done' is required either way); this only narrows further for a workflow that wants both artifacts before processing. The VLM call itself still only ever uses the image."),
    source: str = Query("events", pattern="^(events|visits)$", description="'events' (default) analyzes every eligible raw_event independently -- today's exact behavior. 'visits' skips duplicate det_ids already grouped into a visit by Frigate's review/alert stream -- only the earliest (representative) raw_event per visit is claimed, plus every raw_event never grouped into a visit at all (unless visits_only is also set). Lets you A/B whether per-event or per-visit analysis produces better/less-redundant results; completion (POST /sightings/*) is identical either way, since this only changes which rows are eligible to claim, not ai_status semantics."),
    visits_only: bool = Query(False, description="Only meaningful when source=visits. If true, never claim a raw_event that Frigate's review/alert stream never grouped into a visit at all (visit_id IS NULL) -- strictly limits this call to actual alert/visit activity. Default false keeps source=visits' existing fallback: ungrouped events are still claimed so they don't sit unanalyzed forever if only a visits-scoped workflow is active."),
):
    """Replaces n8n's old Reap Stale Processing Items / Count In-Progress Items / Check Capacity /
    Claim Next Batch nodes with one call: reaps stale rows, computes available capacity, and
    atomically claims up to that many crop_status='done' rows of the given object types, newest
    first (one shared queue across all requested types, not claimed separately per type) --
    older rows only get swept up once the backlog of newer ones drops below available capacity.
    `events` is an empty list if there's no capacity or no work -- n8n Split Out's the array then
    loops over whatever comes back."""
    types = [t.strip() for t in object_types.split(",") if t.strip()]
    events = db.claim_ai_batch(
        types, parallel_limit, stale_minutes, max_age_hours, require_video,
        only_visit_representative=(source == "visits"),
        visits_only=visits_only,
    )
    return {"events": events}


@app.post("/sightings", response_model=schemas.SightingCreated, tags=["sightings"], dependencies=[Depends(require_api_key)])
def create_sighting(sighting: schemas.SightingCreate):
    """Inserts a sighting and marks the raw_event's ai_status='done' in one transaction --
    replaces the old Insert Vehicle/Person Sighting + Mark Done pair of n8n Postgres nodes, and
    the former separate /sightings/vehicles and /sightings/persons endpoints (one universal
    completion shape now, object_label is just data on the row)."""
    sighting_id = db.complete_sighting(
        sighting.raw_event_id, sighting.object_label, sighting.description, sighting.embedding,
    )
    return {"id": sighting_id, "ai_status": "done"}


@app.post("/search/semantic", response_model=list[schemas.SemanticSearchResult], tags=["sightings"], dependencies=[Depends(require_api_key)])
def semantic_search(search: schemas.SemanticSearchRequest):
    """Cosine-similarity search over already-analyzed sightings' embeddings, filtered by the
    caller-resolved time range -- a POST (not GET) since the embedding vector doesn't belong in a
    query string. Built for the Q&A agent's fuzzy-content asks ("anything unusual"), as opposed to
    /events'/'/sightings/*'s structured filters."""
    if len(search.embedding) != config.EMBEDDING_DIMENSIONS:
        raise HTTPException(
            status_code=422,
            detail=f"embedding must have {config.EMBEDDING_DIMENSIONS} dimensions, got {len(search.embedding)}",
        )
    return db.semantic_search_sightings(
        search.embedding, search.start, search.end, search.object_types, search.limit,
    )


@app.post("/search", response_model=schemas.TextSearchResponse, tags=["sightings"], dependencies=[Depends(require_api_key)])
def text_search(search: schemas.TextSearchRequest):
    """The web UI Search tab's own entry point -- takes plain query text (not a pre-computed
    embedding, unlike POST /search/semantic above, which is n8n's contract and stays untouched),
    embeds it server-side, then ranks by cosine similarity across sightings and/or visit_summaries
    (db.semantic_search_combined) depending on `source`. A browser can't call the embedding
    backend directly, so this is the one endpoint that does the embed-then-search round trip in a
    single call for it."""
    try:
        embedding = llm.embed_query_text(search.query)
    except Exception as exc:
        raise HTTPException(
            status_code=502, detail=f"Embedding backend unavailable or misconfigured: {exc}",
        )
    resolved_start, resolved_end = _resolve_window(search.start, search.end, search.hours)
    results = db.semantic_search_combined(
        embedding, resolved_start, resolved_end, search.object_types, search.limit,
        source=search.source, max_distance=search.max_distance, query_text=search.query,
        camera=search.camera,
    )
    return {"results": results}


@app.post("/ai-queue/{event_id}/fail", response_model=schemas.FailResponse, tags=["ai-queue"], dependencies=[Depends(require_api_key)])
def fail_ai_event(
    event_id: int,
    max_attempts: int = Query(3, ge=1, description="Attempt count at/above which the event goes terminal 'failed'"),
):
    """Same retry-or-fail-with-cap logic as n8n's old Handle Failure (Retry or Fail) node --
    below max_attempts this goes back to ai_status='retry' (picked up on a future claim), at/above
    it goes terminal 'failed'."""
    return db.fail_ai_event(event_id, max_attempts)


@app.get("/admin/overview", tags=["admin"], dependencies=[Depends(require_api_key)])
def admin_overview():
    """Everything the /ui/admin dashboard needs for its fast-loading section -- row counts,
    per-stage queue status breakdown, embedding coverage, DB size, vector index health, retention
    info, and the feature-flag switches currently on. Deliberately excludes anything that's a real
    network/filesystem call (see /admin/disk-usage, /admin/embedding-backend/check) so this stays
    cheap enough to load on every dashboard visit.

    feature_flags resolves each setting through profile_config.py against the loaded profiles.yaml
    (object_label=None, i.e. the effective base every type falls back to unless it overrides it),
    not just config.py's hardcoded fallback -- confirmed live that the previous, config.py-only
    version showed every flag as off/none on a production instance whose profiles.yaml actually had
    several of them on via `defaults:`. Each entry also reports which tier it came from
    (`defaults` vs `hardcoded`) and which object types (if any) override it to a different value,
    so a real per-type split isn't silently hidden behind one summary value."""
    missing_embeddings = db.count_sightings_missing_embedding()
    row_counts = db.get_table_row_counts()
    return {
        "row_counts": row_counts,
        "row_counts_by_object_type": db.get_row_counts_by_object_type(),
        "row_counts_by_camera": db.get_row_counts_by_camera(),
        "stage_counts": db.get_stage_counts(),
        # Frigate's own system-health heartbeat (frigate/stats + frigate/available over MQTT) --
        # live current-state kept in memory by mqtt_ingest, not a DB query. None/None if the MQTT
        # connection hasn't received either message yet (e.g. right after a restart, before
        # Frigate's next stats_interval tick).
        "frigate_health": mqtt_ingest.get_frigate_health(),
        "embeddings": {
            "sightings_missing": missing_embeddings["sightings"],
            "sightings_total": row_counts["sightings"],
            "visit_summaries_missing": missing_embeddings["visit_summaries"],
            "visit_summaries_total": row_counts["visit_summaries"],
        },
        "db_size": db.get_db_size_info(),
        "db_size_by_object_type": db.get_db_size_by_object_type(),
        "vector_index": db.get_vector_index_status(),
        "retention": db.get_retention_info(),
        "feature_flags": {
            "ai_events_stage_enabled": profile_config.flag_summary(
                _profile, "ai_events_stage_enabled", config.AI_EVENTS_STAGE_ENABLED,
            ),
            "store_video_events": profile_config.flag_summary(_profile, "store_video_events", config.STORE_VIDEO_EVENTS),
            "store_video_alerts": profile_config.flag_summary(
                _profile, "store_video_alerts", config.STORE_VIDEO_ALERTS,
            ),
            "store_event_images": profile_config.flag_summary(
                _profile, "store_event_images", config.STORE_EVENT_IMAGES,
            ),
            "telegram_events_mode": profile_config.flag_summary(
                _profile, "telegram_events_mode", config.TELEGRAM_EVENTS_MODE,
            ),
            "telegram_alerts_mode": profile_config.flag_summary(
                _profile, "telegram_alerts_mode", config.TELEGRAM_ALERTS_MODE,
            ),
        },
    }


@app.get("/admin/disk-usage", tags=["admin"], dependencies=[Depends(require_api_key)])
def admin_disk_usage():
    """Walks VIDEO_STORAGE_PATH/VIDEO_STORAGE_PATH_ALERTS/EVENT_IMAGES_STORAGE_PATH on disk to
    report real bytes used -- kept separate from /admin/overview since this is a real filesystem
    walk (can be slow with a large video backlog), not a cheap SQL query."""
    return {
        "video_storage": admin.dir_size_bytes(config.VIDEO_STORAGE_PATH),
        "video_storage_alerts": admin.dir_size_bytes(config.VIDEO_STORAGE_PATH_ALERTS),
        "video_storage_by_object_type": admin.dir_size_by_object_type(config.VIDEO_STORAGE_PATH),
        "video_storage_alerts_by_object_type": admin.dir_size_by_object_type(config.VIDEO_STORAGE_PATH_ALERTS),
        "video_storage_by_camera": admin.dir_size_by_camera(config.VIDEO_STORAGE_PATH),
        "video_storage_alerts_by_camera": admin.dir_size_by_camera(config.VIDEO_STORAGE_PATH_ALERTS),
        # STORE_EVENT_IMAGES -- same camera-first layout/filename convention video.py already
        # established, so the exact same generic helpers apply unchanged.
        "event_images_storage": admin.dir_size_bytes(config.EVENT_IMAGES_STORAGE_PATH),
        "event_images_storage_by_object_type": admin.dir_size_by_object_type(config.EVENT_IMAGES_STORAGE_PATH),
        "event_images_storage_by_camera": admin.dir_size_by_camera(config.EVENT_IMAGES_STORAGE_PATH),
    }


@app.get("/admin/profile/validate", tags=["admin"], dependencies=[Depends(require_api_key)])
def admin_validate_profile():
    """Re-reads profiles.yaml from disk (AI_STAGE_PROFILE_PATH) and validates it -- YAML syntax with
    line/column and a hint, unknown keys (typos), bad values, report schedules. The file is
    bind-mounted, so this checks an edit BEFORE restarting the container. `restart_needed` is true
    when the file on disk now parses to something different from what the running service loaded at
    startup (edits only take effect after a restart)."""
    result = profile_validator.validate_file(config.AI_STAGE_PROFILE_PATH)
    on_disk = result.pop("profile")
    return {
        "path": config.AI_STAGE_PROFILE_PATH,
        **result,
        "restart_needed": on_disk is not None and on_disk != (_profile or {}),
    }


@app.get("/admin/profile", tags=["admin"], dependencies=[Depends(require_api_key)])
def admin_get_profile():
    """The profiles.yaml file as it is on disk, for the admin page's Profile tab: its text, a
    sha256 to send back on save (conflict detection), whether it can be written (the bind mount
    must not be :ro), and whether it differs from what the running service loaded at startup."""
    try:
        current = profile_store.read()
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"cannot read {profile_store.path()}: {exc.strerror or exc}")
    _, parsed = profile_store.validate(current["text"])
    return {**current, "restart_needed": parsed is not None and parsed != (_profile or {})}


@app.post("/admin/profile/validate", tags=["admin"], dependencies=[Depends(require_api_key)])
def admin_validate_profile_text(body: schemas.ProfileText):
    """Validates profiles.yaml text without saving it -- the editor's live check. Same validator the
    service runs at startup. `fatal` means the service could not start with this text at all."""
    result, parsed = profile_store.validate(body.text)
    return {**result, "differs_from_running": parsed is not None and parsed != (_profile or {})}


@app.put("/admin/profile", tags=["admin"], dependencies=[Depends(require_api_key)])
def admin_save_profile(body: schemas.ProfileSave):
    """Saves profiles.yaml after validating it; the previous content is kept in
    yard_stats.profile_versions. 422 with the validation result if it is unusable (or has errors and
    allow_errors is false), 409 if the file changed on disk since base_sha256, 403 if the mount is
    read-only. Settings apply on restart: `restart: true` restarts the service once saved."""
    try:
        result = profile_store.save(body.text, body.base_sha256, allow_errors=body.allow_errors, note=body.note)
    except profile_store.InvalidProfileError as exc:
        raise HTTPException(status_code=422, detail={"message": "profile has errors", **exc.result})
    except profile_store.ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    restarting = bool(body.restart)
    if restarting:
        profile_store.request_restart()
    return {**result, "restarting": restarting}


@app.post("/admin/restart", tags=["admin"], dependencies=[Depends(require_api_key)])
def admin_restart():
    """Restarts the service (the container's restart policy brings it back), e.g. to apply a
    profiles.yaml saved earlier without restarting."""
    profile_store.request_restart()
    return {"restarting": True}


@app.get("/admin/profile/versions", tags=["admin"], dependencies=[Depends(require_api_key)])
def admin_list_profile_versions():
    """Previous profiles.yaml contents kept on each save from the Profile tab, newest first."""
    return {"versions": db.list_profile_versions()}


@app.get("/admin/profile/versions/{version_id}", tags=["admin"], dependencies=[Depends(require_api_key)])
def admin_get_profile_version(version_id: int):
    row = db.get_profile_version(version_id)
    if row is None:
        raise HTTPException(status_code=404, detail="version not found")
    return row


@app.get("/admin/embedding-backend/check", tags=["admin"], dependencies=[Depends(require_api_key)])
def admin_check_embedding_backend():
    """On-demand live smoke test against LLAMA_PROXY_BASE_URL/LLAMA_PROXY_EMBED_PATH -- confirms
    it answers at all and returns EMBEDDING_DIMENSIONS-sized vectors, the same check every real
    embedding call already makes. A real network call, so this is button-triggered from the
    dashboard rather than loaded automatically."""
    return admin.check_embedding_backend()


@app.post("/admin/vector/reindex", tags=["admin"], dependencies=[Depends(require_api_key)])
def admin_reindex_vector():
    """Rebuilds both HNSW embedding indexes in place -- fixes an invalid index (e.g. left behind
    by an interrupted build) and is a reasonable "tidy up" action after a large
    /embeddings/backfill run. Non-destructive to the underlying data either way."""
    return {"reindexed": db.reindex_vector_indexes()}


@app.post("/admin/queue/requeue-failed", tags=["admin"], dependencies=[Depends(require_api_key)])
def admin_requeue_failed(
    table: str = Query(..., description="'raw_events' or 'visits'"),
    stage: str = Query(..., description="raw_events: 'crop'/'video'/'ai'. visits: 'video'/'summary'."),
):
    """Resets every row currently stuck at {stage}_status='failed' back to 'retry' with a fresh
    attempt count, so the next poll tick/claim picks it back up -- the exact fix
    sql/queue-debug.sql's "retry every ai-failed item" query applies by hand, exposed as a real
    button instead of requiring direct psql access."""
    try:
        count = db.requeue_failed(table, stage)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"table": table, "stage": stage, "requeued": count}


@app.post("/admin/queue/skip-failed", tags=["admin"], dependencies=[Depends(require_api_key)])
def admin_skip_failed(
    table: str = Query(..., description="'raw_events' or 'visits'"),
    stage: str = Query(..., description="raw_events: 'crop'/'video'/'ai'. visits: 'video'/'summary'."),
    days: int = Query(7, ge=1, description="Mark {stage}_status='failed' rows older than this many days as 'skipped' instead of retrying them."),
):
    """The other lever for a stuck 'failed' bucket, alongside requeue-failed above -- some
    failures are permanent (bad media, a det_id Frigate no longer has) and just re-fail on the
    very next retry, piling back into the same bucket. This marks anything that's been failed for
    at least `days` as 'skipped' instead -- terminal, never retried again, without deleting the
    row."""
    try:
        count = db.skip_failed_older_than(table, stage, days)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"table": table, "stage": stage, "days": days, "skipped": count}


# ---- Queue manager (admin Queue tab) ----

# The profiles.yaml max-age cutoff each stage's claim applies: rows older than this are never
# picked up, so retrying them does nothing (video rows are even closed as skipped right away).
def _stage_max_age_hours(table: str, stage: str) -> float | None:
    if stage == "video":
        return config.VIDEO_MAX_AGE_HOURS
    if table == "raw_events" and stage == "ai":
        return config.AI_STAGE_MAX_AGE_HOURS
    return None


def _queue_args(table, stage, status, older_than_minutes, newer_than_minutes, camera, object_type):
    return dict(table=table, stage=stage, statuses=[s.strip() for s in status.split(",") if s.strip()],
                older_than_minutes=older_than_minutes, newer_than_minutes=newer_than_minutes,
                camera=camera or None, object_type=object_type or None)


_Q_TABLE = Query(..., description="'raw_events' or 'visits'")
_Q_STAGE = Query(..., description="raw_events: 'crop'/'video'/'ai'. visits: 'video'/'summary'.")
_Q_STATUS = Query("failed", description="Comma-separated: new, retry, failed, skipped")
_Q_OLDER = Query(None, ge=0, description="Only rows whose event started more than this many minutes ago")
_Q_NEWER = Query(None, ge=0, description="Only rows whose event started less than this many minutes ago")


@app.get("/admin/queue/preview", tags=["admin"], dependencies=[Depends(require_api_key)])
def admin_queue_preview(
    table: str = _Q_TABLE, stage: str = _Q_STAGE, status: str = _Q_STATUS,
    older_than_minutes: int | None = _Q_OLDER, newer_than_minutes: int | None = _Q_NEWER,
    camera: str | None = Query(None), object_type: str | None = Query(None),
):
    """What a queue-manager action would touch: count, oldest/newest event, breakdowns by status,
    camera and object type, the newest few rows, and how many are past the stage's max-age cutoff
    (retrying those does nothing). Read-only."""
    args = _queue_args(table, stage, status, older_than_minutes, newer_than_minutes, camera, object_type)
    try:
        result = db.queue_preview(**args)
        max_age = _stage_max_age_hours(table, stage)
        result["max_age_hours"] = max_age
        result["beyond_max_age"] = db.queue_count_older_than(hours=max_age, **args) if max_age is not None else 0
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return result


@app.post("/admin/queue/apply", tags=["admin"], dependencies=[Depends(require_api_key)])
def admin_queue_apply(
    action: str = Query(..., pattern="^(retry|skip)$", description="retry: fresh attempts; skip: mark skipped (kept, never processed)"),
    table: str = _Q_TABLE, stage: str = _Q_STAGE, status: str = _Q_STATUS,
    older_than_minutes: int | None = _Q_OLDER, newer_than_minutes: int | None = _Q_NEWER,
    camera: str | None = Query(None), object_type: str | None = Query(None),
):
    """Bulk retry or skip of the rows the same filters select in /admin/queue/preview. Rows that
    are processing right now are never touched, nor are finished ('done') ones."""
    args = _queue_args(table, stage, status, older_than_minutes, newer_than_minutes, camera, object_type)
    try:
        count = db.queue_apply(action, **args)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"action": action, "table": table, "stage": stage, "changed": count}


# Static web report UI (index.html/app.js/style.css/vendor/*) -- all local files, no CDN
# requests. Calls back into GET /events, /events/{id}/thumbnail, /media/video/{id} above using an
# API key the user enters once and stores in a cookie. Baked into the image by the Dockerfile
# (COPY static/ ./static/); mounted last so it doesn't shadow any API route above.
_STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")


@app.get("/ui/admin", tags=["admin"], include_in_schema=False)
def admin_ui():
    """Clean URL for the admin dashboard (static/admin.html) -- registered before the /ui
    StaticFiles mount below so it isn't shadowed; StaticFiles(html=True) only auto-resolves
    index.html for a directory path, not arbitrary/admin -> admin.html, so this route is what
    makes /ui/admin (no .html) work. Same unauthenticated-page-plus-client-side-key pattern as
    /ui/index.html -- the page itself carries no data, every fetch() it makes still sends
    X-API-Key and is protected server-side same as any other admin endpoint."""
    # Same no-cache reasoning as _RevalidatingStaticFiles below: this HTML references admin.js by
    # name, so serving a stale copy of either half is what produces a broken page after an upgrade.
    return FileResponse(
        os.path.join(_STATIC_DIR, "admin.html"), headers={"Cache-Control": "no-cache"},
    )


@app.get("/ui", include_in_schema=False)
def ui_root_redirect():
    """Redirect /ui -> /ui/ ourselves, with a RELATIVE Location, instead of letting the
    StaticFiles mount below do it.

    Two reasons the mount's own redirect is wrong behind a reverse proxy:

    1. It emits an ABSOLUTE Location built from the request as the backend sees it (confirmed:
       `Location: http://127.0.0.1:8899/ui/`). Served through a proxy that does no response
       rewriting -- which the Home Assistant add-on deliberately doesn't -- that sends the
       browser to the backend's own internal address instead of back through the proxy.
    2. The trailing slash is load-bearing for the UI itself. static/app.js derives its API root
       as `new URL("..", document.baseURI)`, so at `/api/hassio_ingress/TOK/ui/` it correctly
       resolves to `/api/hassio_ingress/TOK`, but at `/api/hassio_ingress/TOK/ui` (no slash) it
       resolves one level too high and silently drops the token from every API call.

    A relative Location ("ui/") is resolved by the browser against whatever URL it actually
    requested, so it lands on `<whatever-prefix>/ui/` in every deployment with no knowledge of
    the prefix on our side. Registered before the mount so it isn't shadowed by it.
    """
    return RedirectResponse(url="ui/", status_code=307)


class _RevalidatingStaticFiles(StaticFiles):
    """StaticFiles that always makes the browser revalidate before reusing a cached asset.

    Plain StaticFiles sends `etag` and `last-modified` but NO `Cache-Control`. With no directive,
    browsers fall back to HEURISTIC caching -- they may reuse a stored copy for a while without
    asking the server at all. For this app that produces a specific, confusing failure: after an
    upgrade the browser loads the new admin.html but reuses the OLD admin.js, so the markup
    references handlers the cached script doesn't define, and the page dies with
    "X is not defined" (observed in production after shipping the delete-preview popup).

    `no-cache` does not mean "don't store" -- it means "revalidate before use". Since the ETag is
    already sent, an unchanged file costs one conditional request answered with a bodyless 304, so
    the practical cost is a round trip rather than a re-download. That's the right trade for a
    handful of small assets that must never be a version behind the HTML that references them.
    """

    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        response.headers.setdefault("Cache-Control", "no-cache")
        return response


if os.path.isdir(_STATIC_DIR):
    app.mount("/ui", _RevalidatingStaticFiles(directory=_STATIC_DIR, html=True), name="ui")
