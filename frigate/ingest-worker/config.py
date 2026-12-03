import os
import sys


def _env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


MQTT_HOST = _env("MQTT_HOST")
MQTT_PORT = int(_env("MQTT_PORT", "1883"))
MQTT_USERNAME = os.environ.get("MQTT_USERNAME")
MQTT_PASSWORD = os.environ.get("MQTT_PASSWORD")
MQTT_TOPIC = _env("MQTT_TOPIC", "frigate/events")
# Frigate's review/alert stream -- separate from frigate/events, already groups multiple det_ids
# into one segment (Frigate's own tracker re-ID/occlusion handling) via a severity classification
# driven by frigate.conf's review.alerts/detections config. Used to populate the (previously
# unpopulated) visits table / raw_events.visit_id, not to filter or replace anything in the
# crop/video/ai queue pipeline -- see mqtt_ingest.py's review handler / db.record_visit.
MQTT_REVIEWS_TOPIC = _env("MQTT_REVIEWS_TOPIC", "frigate/reviews")
# Frigate's own system-health heartbeat (a periodic JSON blob, every frigate.conf's mqtt.
# stats_interval seconds -- per-camera fps/detection_fps, detector inference speed, CPU/GPU usage)
# and online/offline availability flag -- purely informational, surfaced via GET /status and the
# admin dashboard (see mqtt_ingest.py's _handle_stats_message/_handle_available_message), never
# used by any pipeline/queue logic. Kept in memory only (not persisted to Postgres) since this is
# live current-state, not historical data worth storing.
MQTT_STATS_TOPIC = _env("MQTT_STATS_TOPIC", "frigate/stats")
MQTT_AVAILABLE_TOPIC = _env("MQTT_AVAILABLE_TOPIC", "frigate/available")

# Optional camera allow-list, comma-separated Frigate camera names (e.g. "outside,outside2") --
# applies to both the events flow (frigate/events) and the alerts flow (frigate/reviews), gating
# at ingest time in mqtt_ingest.py so a camera not on the list never gets a raw_events/visits row
# at all, not just hidden from some later view. Empty/unset (the default) means no filter -- every
# camera Frigate reports is processed, today's exact behavior.
CAMERAS = [c.strip() for c in _env("CAMERAS", "").split(",") if c.strip()]

# App version/build metadata -- baked into the image at build time as plain ENV (see the
# Dockerfile's ARG/ENV pair and .github/workflows/ingest-worker-image.yml's build-args), read here
# as ordinary optional env vars with fallbacks so a plain `docker build` with no build-args (e.g.
# local dev) still starts fine. Surfaced by GET /status and rendered as a small footer on both
# static web UI pages (static/app.js's fetchVersionInfo) -- purely informational, not used by any
# pipeline logic.
APP_VERSION = _env("APP_VERSION", "dev")
APP_BUILD_SHA = _env("APP_BUILD_SHA", "unknown")
APP_BUILD_DATE = _env("APP_BUILD_DATE", "")
GITHUB_REPO_URL = _env("GITHUB_REPO_URL", "https://github.com/shuricksumy/frigate-yard-stats")

POSTGRES_HOST = _env("POSTGRES_HOST", "postgres-projects")
POSTGRES_PORT = int(_env("POSTGRES_PORT", "5432"))
POSTGRES_DB = _env("POSTGRES_DB", "home_automation")
POSTGRES_USER = _env("POSTGRES_USER", "n8n_projects")
POSTGRES_PASSWORD = _env("POSTGRES_PASSWORD")
# Connection-pool bounds (db.py). Every worker thread (mqtt ingest + the crop/video/alert-video/
# ai/visit-summary poll loops) and every API request thread checks out its own connection, so this
# caps how many of them can be talking to Postgres at once -- past the cap, a caller waits briefly
# rather than failing (see db._checkout_connection). Stays a plain env var rather than moving into
# profiles.yaml's `defaults:` like the other tuning knobs: the pool is created during
# db.ensure_schema(), which main.py runs BEFORE config.apply_profile_defaults(), so a profiles.yaml
# value would be read too late to take effect -- the same ordering reason EMBEDDING_DIMENSIONS
# stays an env var. Default max (20) comfortably covers this project's ~6 worker threads plus a
# normal web-UI burst (a grid page requests ~24 thumbnails at once) while staying well under
# Postgres's own default max_connections of 100.
POSTGRES_POOL_MIN = int(_env("POSTGRES_POOL_MIN", "1"))
POSTGRES_POOL_MAX = int(_env("POSTGRES_POOL_MAX", "20"))
# How long a caller waits for a free pooled connection before giving up. Only reached when all
# POSTGRES_POOL_MAX connections are genuinely busy at once.
POSTGRES_POOL_WAIT_SECONDS = float(_env("POSTGRES_POOL_WAIT_SECONDS", "10"))

FRIGATE_API_BASE = _env("FRIGATE_API_BASE")  # e.g. http://<frigate-host-ip>:5000

# -------------------------------------------------
# Everything from here down to EMBEDDING_DIMENSIONS (excluding paths/tokens/URLs/ports, which stay
# plain env vars) is a technical tuning knob -- queue parallel limits, retry counts, timeouts,
# retention schedule, image-size caps -- with no per-object-type meaning (there's no "PARALLEL_LIMIT
# for cars only"). These are deliberately NOT env vars: configure them via profiles.yaml's
# `defaults:` section instead (apply_profile_defaults() below applies it once at startup, before
# any worker thread starts -- see main.py). The literals assigned here are only the last-resort
# fallback for a deployment that never sets a `defaults:` value at all -- matches this project's
# original behavior, so an empty/missing `defaults:` section is a perfectly valid, fully-working
# configuration.
# -------------------------------------------------
PARALLEL_LIMIT = 2
STALE_MINUTES = 5
MAX_ATTEMPTS = 3
# Frigate is still finalizing the event/clip when the "end" MQTT message fires -- wait this long
# before the *first* crop attempt on a freshly claimed row (mirrors VIDEO_INITIAL_WAIT_SECONDS;
# confirmed in production that a short event's crop can genuinely fail this way, not just long
# events tripping the clip-duration fallback in crop.py).
CROP_INITIAL_WAIT_SECONDS = 5.0
# Last-resort fallback for the AI-facing (and DB-stored) image size -- NOT in _PROFILE_DEFAULTS_MAP
# below, since this is genuinely per-object-type resolvable (see
# profile_config.ai_image_max_dimension) rather than a global-only technical knob -- a plate-heavy
# vehicle prompt may want more resolution than a person/dog prompt. The full-resolution crop
# written to disk (STORE_EVENT_IMAGES) is never capped by this at all.
MAX_CROP_DIMENSION = 1280
# CROP_PADDING_PCT/CROP_DISABLED/CROP_FRAME_OFFSET_PCT (and the record-stream seek+crop primitives
# they used to configure -- crop.crop_and_scale/_build_vf_filter/compute_full_res_box/
# compute_frame_offset_seconds) have been removed entirely: crop.crop_event uses ONLY Frigate's own
# best-detection-score snapshot now (crop.fetch_frigate_snapshot_base64), which has no region-crop
# math left to configure. See crop_event's own comment and CLAUDE.md's "Cropping" section for why a
# seeked frame was rejected in favor of Frigate's own choice (a seek can land on a materially
# different, less representative moment, and there's no way to sync our own seek to Frigate's exact
# choice -- it never exposes that timestamp anywhere in its API).
# A second, much smaller copy of the same crop -- for report/preview UIs that would otherwise
# embed the full MAX_CROP_DIMENSION image inline per row (multiplied across every sighting, that's
# what blew up a 2-hour daily report to 42MB and pushed up n8n's memory while building/emailing
# it). VLM calls still use crop_image_base64 at full size; only reporting uses this one.
THUMBNAIL_MAX_DIMENSION = 240
POLL_INTERVAL_SECONDS = 5.0
# Per-object-type resolvable (profile_config.min_event_duration_seconds), NOT in
# _PROFILE_DEFAULTS_MAP below -- same reasoning as MAX_CROP_DIMENSION above. A tracked-object
# lifecycle this short (end_time - start_time, both already on the MQTT "end" payload -- no extra
# Frigate API call needed) is filtered at ingest time in mqtt_ingest.py, the same place and same
# reasoning as the has_snapshot=false filter just above it: confirmed live that Frigate's tracker
# can repeatedly lose and re-acquire a stationary object (occlusion from foot traffic passing near
# a parked car, or motion/glare flicker) as a brand-new tracked object every few seconds, each one
# an independent 1-3 second "car" lifecycle for what's really the same physical, unmoving vehicle.
# Filtering here means such a det_id is never written to Postgres at all -- no raw_events row, so
# no crop/video/AI/Telegram/disk cost for it either, all for free by simply never inserting it (the
# same "nothing here has any analytical value, don't bother recording it" reasoning already
# established for has_snapshot=false). 0 (the fallback) means no filtering at all -- every event is
# inserted regardless of duration, this project's original behavior.
MIN_EVENT_DURATION_SECONDS = 0

# Seconds of footage to include before start_ts / after end_ts when downloading a clip from
# Frigate (video.build_clip_url) -- applies to both per-event clips (video_worker.py) and per-visit
# clips (alert_video_worker.py), and therefore to what gets stored AND sent to Telegram.
# Per-object-type resolvable via profiles.yaml (video_pre_padding_seconds/
# video_post_padding_seconds, see profile_config.py) -- these constants are only the hardcoded
# last-resort fallback, matching the original fixed -5s/+5s window.
VIDEO_PRE_PADDING_SECONDS = 5
VIDEO_POST_PADDING_SECONDS = 5

# Scheduled Telegram reports (scheduled_reports.py) -- hardcoded fallbacks only; everything is
# configured in profiles.yaml: the top-level `reports:` block (enabled/timezone/LLM endpoint) plus
# per-object-type `report_schedules`/`report_prompt` (defaults: or object_types.<label>, resolved
# by profile_config.report_schedules/report_prompt). No schedules configured anywhere = no reports.
REPORT_MAX_SCHEDULES = 5
REPORT_DEFAULT_PROMPT = (
    "You are given the activity log of one security camera for one time period: event counts per "
    "object type, then hourly digests (one per hour and object type) and/or individual "
    "AI-described sightings (local time, object type, description). "
    "Write a short report for the property owner. Start with one or two sentences summarizing the "
    "period overall (how busy it was and what kind of activity). Then list anything unusual or "
    "noteworthy, if any -- e.g. unfamiliar vehicles, people at odd hours, someone lingering, "
    "deliveries, animals. If nothing stands out, say so in one sentence. Be concise and factual; "
    "do not invent details that are not in the log. Do not describe your process."
)

# The instruction for one hour's digest (hourly_summaries.py) when profiles.yaml sets no
# report_hourly_prompt for the type. Scheduled reports are written from these digests.
REPORT_HOURLY_DEFAULT_PROMPT = (
    "You are given every AI-described sighting of one object type on one security camera during "
    "one hour: local time, how long the detection lasted, and the description. The previous "
    "hour's digest may be included for context. Write a compact, factual digest of this hour in "
    "at most 5 short lines. Merge repeated detections of what is clearly the same object (same "
    "plate, or same color + type + make, or same clothing) into one line with its time span and "
    "how many times it was detected -- detections lasting many minutes are usually something "
    "parked or standing still, not new activity. Keep identifying details (color, type, make/model, "
    "plate exactly as written, clothing) and what the object did (arrived, left, parked, walked to "
    "the door). If something was already there in the previous hour, say it is still there rather "
    "than describing it as new. Mention anything unusual. No introduction or conclusion; do not "
    "describe your process."
)

# How long to keep data before retention-cleanup deletes it (matches the default that used to
# live only in n8n's retention-cleanup.json -- that workflow is now superseded by this service).
RETENTION_MONTHS = 12
# Retention is a DELETE sweep across the whole table, not a per-event check -- run it on a much
# slower cadence than the crop poll loop, not every POLL_INTERVAL_SECONDS.
RETENTION_CHECK_INTERVAL_SECONDS = 86400.0

# Path to the schema file this service applies on every startup (idempotent -- CREATE ... IF NOT
# EXISTS throughout), so a brand new Postgres instance is ready with no manual `psql -f` step.
SCHEMA_SQL_PATH = _env("SCHEMA_SQL_PATH", "/app/schema.sql")

# Admin/test API (health, status, manual crop/retention trigger) -- Swagger UI at /docs.
API_PORT = int(_env("API_PORT", "8080"))

# Required on the read/query/report endpoints (X-API-Key header) -- NOT on /health, /status,
# /crop/{id}, /retention/run, which stay as the existing unauthenticated internal admin surface.
API_KEY = _env("API_KEY")

# -------------------------------------------------
# Video storage (third queue stage: video_status) -- see video.py / video_worker.py.
# STORE_VIDEO_EVENTS/STORE_VIDEO_ALERTS below are deliberately NOT env vars -- configure them via
# profiles.yaml (a `defaults:` section for a global change, object_types.<label> for one type) --
# see profile_config.py. The literals below are only the last-resort fallback when profiles.yaml
# doesn't set a `defaults:` value for that key either -- matches this project's original defaults.
# Renamed from STORE_VIDEO_EVENTS -- symmetry with STORE_VIDEO_ALERTS (events vs. alerts flow), same
# reasoning as the earlier VIDEO_STORAGE_HOST_PATH -> VIDEO_STORAGE_EVENTS_PATH rename.
# -------------------------------------------------
STORE_VIDEO_EVENTS = False
# Mount point inside the container -- pair with a bind mount in docker-compose.yml
# (VIDEO_STORAGE_EVENTS_PATH on the host side). Files are laid out as
# {VIDEO_STORAGE_PATH}/{YYYY}/{MM}/{DD}/{object_type}-{event_id}-{start_ts_epoch}.mp4.
VIDEO_STORAGE_PATH = _env("VIDEO_STORAGE_PATH", "/data/video")
# How many rows may be video_status='processing' at once -- kept separate from (and by default
# lower than) PARALLEL_LIMIT so the video stage doesn't compete with the crop stage for Frigate's
# API/bandwidth. A technical tuning knob (see the block above PARALLEL_LIMIT) -- configure via
# profiles.yaml's `defaults:`, not an env var.
VIDEO_PARALLEL_LIMIT = 1
# Frigate is still finalizing the recording segment when the "end" event fires -- wait this long
# before the *first* download attempt on a freshly claimed row (mirrors the n8n workflow's
# "Wait 10s" node ahead of "Download Clip").
VIDEO_INITIAL_WAIT_SECONDS = 10.0
# A response body at/below this size is treated as Frigate's "not ready yet" placeholder, not a
# real clip -- same >1000-byte check as the n8n workflow's "Check Clip Size" node.
VIDEO_MIN_VALID_BYTES = 1000
VIDEO_MAX_ATTEMPTS = 5
# How long to wait for Frigate's clip.mp4 response. Frigate builds the clip with ffmpeg when asked
# and keeps doing so even after the client disconnects. A timeout shorter than Frigate needs under
# load therefore leaves an abandoned ffmpeg job behind on every retry (seen live: ~50 of them, and
# Frigate's API stopped answering). Waiting long enough means at most VIDEO_PARALLEL_LIMIT clip
# jobs per video stage are ever running in Frigate on our behalf.
VIDEO_DOWNLOAD_TIMEOUT_SECONDS = 120.0
VIDEO_RETRY_WAIT_SECONDS = 5.0
# If set, never claim rows older than this many hours -- same throughput safety valve as
# /ai-queue/claim's max_age_hours, applied here since the video stage's clip source (Frigate's
# continuous-recording buffer, a much shorter retention window than the event-scoped clip crop.py
# reads from) can roll a clip off before a backlogged worker ever gets to it -- confirmed in
# production a clip was already gone ~36 minutes after the event. Past this cutoff a row just
# stays video_status='new'/'retry' indefinitely rather than burning attempts on a clip that's
# very likely already gone. None (the fallback default) means no age limit.
VIDEO_MAX_AGE_HOURS = None

# Frigate health gate (frigate_health.py): crop/video stages probe GET /api/version before claiming
# work and pause while Frigate isn't answering, instead of adding more requests to an overloaded
# Frigate. A timeout/connection error on a row is only counted as a failed attempt if Frigate is
# answering its health probe; during an outage the row goes back to 'retry' uncounted.
FRIGATE_HEALTH_CHECK = True
FRIGATE_HEALTH_TIMEOUT_SECONDS = 3.0
# How long to pause the stages after a failed probe before probing again.
FRIGATE_UNAVAILABLE_BACKOFF_SECONDS = 60.0
# Reuse a successful probe result for this long instead of probing on every poll tick.
FRIGATE_HEALTH_CACHE_SECONDS = 15.0

# Independent video-storage switch for the visits flow (frigate/reviews) -- separate from
# STORE_VIDEO_EVENTS above, which only ever gates the events flow (frigate/events, per-raw_event clips).
# Renamed from STORE_VIDEO_ALERTS -- "alerts" was a holdover name from the removed alert AI stage;
# this flag has always gated per-VISIT video storage, not anything alert-specific, so the name was
# genuinely confusing next to the events-flow STORE_VIDEO_EVENTS above. Both flows share the same
# VIDEO_PARALLEL_LIMIT/VIDEO_INITIAL_WAIT_SECONDS/VIDEO_MIN_VALID_BYTES/VIDEO_MAX_ATTEMPTS/
# VIDEO_RETRY_WAIT_SECONDS/VIDEO_MAX_AGE_HOURS tuning above (mechanically identical
# download/validation logic, just against visits instead of raw_events) -- only the on/off switch
# is separate, so you can toggle each flow independently without doubling every tuning knob. See
# alert_video_worker.py (module name unchanged -- not part of this rename).
STORE_VIDEO_ALERTS = False
# A genuinely separate storage location from VIDEO_STORAGE_PATH (own mount point, own bind mount
# in docker-compose.yml via VIDEO_STORAGE_ALERTS_HOST_PATH -- env var/path names unchanged, not
# part of this rename) rather than a subfolder of it -- lets the two flows' disk usage/retention be
# measured and managed independently, e.g. pointing visit clips at different storage entirely.
# Files are laid out as
# {VIDEO_STORAGE_PATH_ALERTS}/{YYYY}/{MM}/{DD}/visit-{object_type}-{visit_id}-{start_ts_epoch}-
# {start_ts_iso}.mp4 (see video.store_visit_clip).
VIDEO_STORAGE_PATH_ALERTS = _env("VIDEO_STORAGE_PATH_ALERTS", "/data/video-alerts")

# -------------------------------------------------
# Opt-in filesystem persistence of the full-resolution crop crop.crop_event already builds for
# every event (the AI-facing copy in crop_image_base64 is always a downscale of this same crop) --
# off by default, so the full-res copy is simply discarded unless this is turned on. Deliberately
# NOT an env var, same reasoning as STORE_VIDEO_EVENTS -- resolved per-object-type via
# profile_config.store_event_images (a plain per-row resolver, not a claim-filter/thread-gating
# setting -- persisting is a synchronous side effect inside the existing crop_worker thread, not a
# separate poll loop/queue stage). See event_images.py.
# -------------------------------------------------
STORE_EVENT_IMAGES = False
# Mount point inside the container -- pair with a bind mount in docker-compose.yml
# (EVENT_IMAGES_STORAGE_HOST_PATH on the host side). A genuinely separate storage location from
# VIDEO_STORAGE_PATH/VIDEO_STORAGE_PATH_ALERTS, so this flow's disk usage can be measured/managed
# independently. Files are laid out as
# {EVENT_IMAGES_STORAGE_PATH}/{camera}/{YYYY}/{MM}/{DD}/{object_type}-{event_id}-{start_ts_epoch}-
# {start_ts_iso}.jpg -- see event_images.py.
EVENT_IMAGES_STORAGE_PATH = _env("EVENT_IMAGES_STORAGE_PATH", "/data/event-images")

# -------------------------------------------------
# Telegram notifications -- see telegram.py. Each is a mode, not a bool: "none" (off, the
# default), "image" (photo/GIF only, no video clip), "video" (video clip only, no photo/GIF), or
# "all" (both). Splitting photo from video lets you skip uploading large video clips to Telegram
# while still getting the lightweight photo/GIF notification, or the other way around, instead of
# an all-or-nothing switch.
#
# TELEGRAM_EVENTS_MODE and TELEGRAM_ALERTS_MODE below are deliberately NOT env vars -- same
# reasoning as the crop settings above, configure via profiles.yaml (`defaults:` for a global
# change, object_types.<label> to silence/enable just one noisy type) -- see profile_config.py.
# The literal below is only the last-resort fallback ("none", off, matching this project's
# original default) for a deployment that never sets this in profiles.yaml at all.
# -------------------------------------------------
TELEGRAM_EVENTS_MODE = "none"
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")
# Defaults to Telegram's own cloud API -- can be pointed at a self-hosted Local Bot API server
# (github.com/tdlib/telegram-bot-api, the optional telegram-bot-api Compose service/profile in
# docker-compose.yml) instead, for lower latency (LAN/Docker-network hop instead of the public
# internet) and a much higher upload cap (2000MB vs. the cloud API's 50MB, which this project's
# 4K-record-stream video clips -- STORE_VIDEO_EVENTS/STORE_VIDEO_ALERTS -- can realistically exceed).
# Same request shape either way (still POSTs to /bot<token>/<method>), so telegram.py needs no
# other change. Trailing slash stripped so callers can always do f"{base}/bot...".
TELEGRAM_API_BASE_URL = _env("TELEGRAM_API_BASE_URL", "https://api.telegram.org").rstrip("/")
# Independent mode for the alerts/visits flow -- "image" sends the single per-visit summary
# (preview GIF/photo + caption), "video" sends the visit's own stored clip as a reply to that
# summary, fired once when a Frigate review closes. Separate from TELEGRAM_EVENTS_MODE above,
# which gates the existing per-raw_event photo/video notifications -- lets you A/B whether
# per-event or per-visit notifications (or both, or neither) are more useful for your traffic.
TELEGRAM_ALERTS_MODE = "none"

# -------------------------------------------------
# Web report UI -- see static/index.html. Frigate object labels aren't fixed (depends on your
# model/config, e.g. car/truck/person/dog), so the UI's "Type" filter dropdown is populated from
# this list (via GET /object-types) rather than being hardcoded in the HTML -- add a label here
# and it shows up in the dropdown on next restart, no frontend change needed.
# -------------------------------------------------
OBJECT_TYPES = [t.strip() for t in _env("OBJECT_TYPES", "car,truck,person,dog").split(",") if t.strip()]

# -------------------------------------------------
# Internal AI stage (ai_worker.py) -- an alternative to n8n/metadata-processor.json, not a
# replacement for it: that workflow is left untouched in the repo and can be re-enabled in n8n at
# any time. Off by default, same convention as STORE_VIDEO_EVENTS above.
#
#   AI_EVENTS_STAGE_ENABLED -- ai_worker.py, analyzes each raw_event's own single-frame crop with
#     event_prompt. When on, this thread claims the exact same ai_status='new'/'retry' rows
#     metadata-processor.json's "Claim Next Batch (API)" node does (via db.claim_ai_batch directly,
#     not over HTTP), so the two must not run against the same queue at the same time. This is the
#     renamed former AI_STAGE_ENABLED -- was previously the only stage; splitting it out clarifies
#     that it only ever analyzed one event's own crop. (A second stage, AI_ALERTS_ENABLED, used to
#     exist alongside this one -- analyzing a series of high-res crops gathered fresh per visit --
#     but was removed entirely: a visit's "alert" is now its video plus its own individually-
#     analyzed connected events, not a second gathered-image VLM call. See CLAUDE.md's "Alert AI
#     stage" section for the full history of why it existed and why it was removed.)
#
# Deliberately NOT an env var -- configure via profiles.yaml (`defaults:` for a global change,
# object_types.<label> for a type that needs to behave differently from the rest) -- see
# profile_config.py. The literal below is only the last-resort fallback (off, matching this
# project's original default) for a deployment that never sets it in profiles.yaml at all.
# -------------------------------------------------
AI_EVENTS_STAGE_ENABLED = False
# Same idea as SCHEMA_SQL_PATH -- baked into the image by default, bind-mount a different file and
# point this at it to customize prompts/models without a rebuild.
AI_STAGE_PROFILE_PATH = _env("AI_STAGE_PROFILE_PATH", "/app/profiles.yaml")
# Queue-tuning knobs below. Technical tuning knobs (see the block above PARALLEL_LIMIT) --
# configure via profiles.yaml's `defaults:`, not env vars.
AI_STAGE_PARALLEL_LIMIT = 2
AI_STAGE_STALE_MINUTES = 5
AI_STAGE_MAX_ATTEMPTS = 3
# Optional throughput safety valve, same purpose as VIDEO_MAX_AGE_HOURS -- None (the fallback
# default) means no cutoff, every eligible row is still claimable regardless of age.
AI_STAGE_MAX_AGE_HOURS = None
AI_STAGE_POLL_INTERVAL_SECONDS = 5.0
# llama_slot_proxy's own base URL, called directly instead of going through n8n -- e.g.
# http://llama-proxy-host:port. Only required when AI_EVENTS_STAGE_ENABLED is true.
LLAMA_PROXY_BASE_URL = _env("LLAMA_PROXY_BASE_URL", "").rstrip("/")
# Optional -- llama_slot_proxy is unauthenticated on the LAN today (same as every VLM call n8n
# makes directly), so this is future-proofing rather than a hard requirement. Blank means no
# Authorization header is sent at all.
LLAMA_PROXY_TOKEN = _env("LLAMA_PROXY_TOKEN", "")
LLAMA_PROXY_EMBED_PATH = _env("LLAMA_PROXY_EMBED_PATH", "/REPLACE_WITH_EMBED_SLOT/v1/embeddings")
# Hosted-provider credentials, opt-in per profiles.yaml object type via `provider: openai` /
# `provider: anthropic` (see profiles.yaml.example) -- llama_slot_proxy above stays the default for
# any type that doesn't set `provider` at all, so a deployment that never touches these two blocks
# behaves exactly as before. Only required for whichever provider(s) a profiles.yaml entry actually
# names; an unset key/token for a provider nothing routes to is simply never read.
OPENAI_API_KEY = _env("OPENAI_API_KEY", "")
OPENAI_BASE_URL = _env("OPENAI_BASE_URL", "https://api.openai.com").rstrip("/")
ANTHROPIC_API_KEY = _env("ANTHROPIC_API_KEY", "")
ANTHROPIC_BASE_URL = _env("ANTHROPIC_BASE_URL", "https://api.anthropic.com").rstrip("/")
ANTHROPIC_VERSION = _env("ANTHROPIC_VERSION", "2023-06-01")
# Answer-length cap for every model call that doesn't set its own `max_tokens` (per type, or in
# visit_summary:/reports:). Claude's Messages API requires one on every request; llama_proxy calls
# send it too, since llama.cpp's own default is unlimited and a looping reasoning model would
# otherwise generate until its context fills (see llm._llama_proxy_chat_request).
AI_STAGE_DEFAULT_MAX_TOKENS = 1024
# Which backend _embed_text/embed_query_text call -- "llama_proxy" (default, unchanged behavior)
# or "openai". Independent of the chat provider(s) profiles.yaml routes individual object types to
# -- Claude has no embeddings endpoint at all, so a deployment running `provider: anthropic` for
# chat still needs either llama_proxy (default) or "openai" here for semantic search/backfill to
# work. OPENAI_EMBED_MODEL only matters when this is "openai"; EMBEDDING_DIMENSIONS must still
# match whatever model actually answers (1536 for text-embedding-3-small, OpenAI's own default).
EMBEDDING_PROVIDER = _env("EMBEDDING_PROVIDER", "llama_proxy")
OPENAI_EMBED_MODEL = _env("OPENAI_EMBED_MODEL", "text-embedding-3-small")
# Fallback chat-completion timeout (seconds) for a profiles.yaml entry that doesn't set its own
# timeout_seconds -- a local model's response time genuinely varies by prompt/model, so the real
# per-call value lives in the profile, not here (see profiles.yaml's own comment). A technical
# tuning knob (see the block above PARALLEL_LIMIT) -- configure via profiles.yaml's `defaults:`.
AI_STAGE_DEFAULT_TIMEOUT_SECONDS = 180.0
# Separate, shorter default -- a single small forward pass, not autoregressive generation like a
# chat completion, so it's normally much faster regardless of which chat model/prompt was used.
AI_STAGE_EMBED_TIMEOUT_SECONDS = 60.0
# Must match the output size of whatever model is loaded behind LLAMA_PROXY_EMBED_PATH (e.g. 1024
# for Qwen3-Embedding-0.6B-GGUF, 768 for nomic-embed-text-v1.5) -- db.ensure_schema() sizes the
# pgvector embedding columns off this value, and db._vector_literal validates against it before
# every insert. Switching embedding models means changing this AND re-running
# POST /embeddings/backfill?confirm=true for every sighting -- a different model's vectors live in
# an incomparable vector space, so old embeddings can't just be kept around at the new dimension.
# Stays a plain env var (unlike the technical tuning knobs above) -- db.ensure_schema() reads this
# before profiles.yaml is even loaded (main.py applies schema before loading the profile), and
# changing it has real DB-migration implications (a backfill), unlike a queue timeout/retry count.
EMBEDDING_DIMENSIONS = int(_env("EMBEDDING_DIMENSIONS", "1024"))

# Maps this module's technical-tuning constants (see the block above PARALLEL_LIMIT) to their
# profiles.yaml `defaults:` key -- used by apply_profile_defaults() below. Deliberately excludes
# every per-object-type-resolvable setting (store_video_events, telegram_events_mode, ai_image_max_dimension,
# etc.) -- those are resolved fresh per-call by profile_config.py instead, since they can vary by
# Frigate object type; the settings below apply once, globally, with no such per-type meaning.
_PROFILE_DEFAULTS_MAP = {
    "PARALLEL_LIMIT": "parallel_limit",
    "STALE_MINUTES": "stale_minutes",
    "MAX_ATTEMPTS": "max_attempts",
    "CROP_INITIAL_WAIT_SECONDS": "crop_initial_wait_seconds",
    "THUMBNAIL_MAX_DIMENSION": "thumbnail_max_dimension",
    "POLL_INTERVAL_SECONDS": "poll_interval_seconds",
    "RETENTION_MONTHS": "retention_months",
    "RETENTION_CHECK_INTERVAL_SECONDS": "retention_check_interval_seconds",
    "VIDEO_PARALLEL_LIMIT": "video_parallel_limit",
    "VIDEO_INITIAL_WAIT_SECONDS": "video_initial_wait_seconds",
    "VIDEO_MIN_VALID_BYTES": "video_min_valid_bytes",
    "VIDEO_MAX_ATTEMPTS": "video_max_attempts",
    "VIDEO_RETRY_WAIT_SECONDS": "video_retry_wait_seconds",
    "VIDEO_MAX_AGE_HOURS": "video_max_age_hours",
    "VIDEO_DOWNLOAD_TIMEOUT_SECONDS": "video_download_timeout_seconds",
    "FRIGATE_HEALTH_CHECK": "frigate_health_check",
    "FRIGATE_HEALTH_TIMEOUT_SECONDS": "frigate_health_timeout_seconds",
    "FRIGATE_UNAVAILABLE_BACKOFF_SECONDS": "frigate_unavailable_backoff_seconds",
    "FRIGATE_HEALTH_CACHE_SECONDS": "frigate_health_cache_seconds",
    "AI_STAGE_PARALLEL_LIMIT": "ai_stage_parallel_limit",
    "AI_STAGE_STALE_MINUTES": "ai_stage_stale_minutes",
    "AI_STAGE_MAX_ATTEMPTS": "ai_stage_max_attempts",
    "AI_STAGE_MAX_AGE_HOURS": "ai_stage_max_age_hours",
    "AI_STAGE_POLL_INTERVAL_SECONDS": "ai_stage_poll_interval_seconds",
    "AI_STAGE_DEFAULT_TIMEOUT_SECONDS": "ai_stage_default_timeout_seconds",
    "AI_STAGE_EMBED_TIMEOUT_SECONDS": "ai_stage_embed_timeout_seconds",
}


def apply_profile_defaults(profile: dict | None) -> None:
    """Overrides this module's technical-tuning constants from profiles.yaml's `defaults:` section,
    if present. Called once at startup (main.py), before any worker thread starts -- these settings
    have no per-object-type meaning, so unlike profile_config.py's resolvers this is a single global
    resolution done once, not a per-call lookup. Every other read of these constants elsewhere in
    the codebase is a plain `config.SOME_SETTING` module-attribute access (never `from config import
    SOME_SETTING`, which would freeze a stale copy at import time), so overwriting the attribute
    here is enough for the new value to take effect everywhere without threading `profile` through
    every function that uses one of these settings.
    """
    defaults = (profile or {}).get("defaults") or {}
    module = sys.modules[__name__]
    for attr, key in _PROFILE_DEFAULTS_MAP.items():
        if key in defaults:
            setattr(module, attr, defaults[key])
