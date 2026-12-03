# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this project is

"Yard Stats + Vehicle Metadata" extends an existing Frigate NVR setup (Coral TPU detection + LPR)
with a pipeline that logs yard activity and extracts vehicle/person metadata (color, body type,
plate text, clothing description) from Frigate events using local VLMs. It is one project among
several in the user's homelab (alongside n8n, Flowise, WAHA, mcp-proxy, and a
[`llama_slot_proxy`](https://github.com/shuricksumy/llama-slot-proxy) multi-model llama.cpp setup,
itself running on the user's [`llama-service`](https://github.com/shuricksumy/llama-service)
serving setup), and is deliberately kept decoupled from those via its own Postgres instance/schema
and its own containers.

Everything is **MQTT-in, API-in, Postgres-out** — nothing here touches Frigate's own database.

## Repository layout

```
frigate-llm/
  frigate/                   # MAIN project folder -- the pipeline, plus Frigate's own config
    docker-compose.yml        # ONE file, three Compose profiles: pipeline + nvr + mqtt (see below)
    .env.example                # ONE shared template covering both stacks below -- see comments
    sql/queue-debug.sql         # manual check/fix/reset queries for the raw_events queue
    backup-postgres-projects.sh
    ingest-worker/               # the main service -- see below (includes static/, the web UI)
    mosquitto/                    # config/data/log for the optional local MQTT broker profile
    frigate.conf                 # Frigate's own config, read by the "frigate" service/profile
  n8n/                        # additional folder -- importable workflow JSON (AI stage, reports, Q&A)
```

`frigate/docker-compose.yml` holds two independent stacks that still deploy to two different hosts
despite sharing one file and one `.env.example`/`.env` -- `pipeline` (postgres-projects +
ingest-worker) and `nvr` (Frigate itself) -- plus a third, fully optional `mqtt` profile (a local
Mosquitto broker, for a from-scratch dev stack with no external broker dependency). Profiles are
opt-in (`docker compose --profile pipeline up -d` / `docker compose --profile nvr up -d`); a bare
`docker compose up -d` starts nothing, so there's no risk of starting the wrong stack on the wrong
host. Each service only reads the environment variables it references, so the same `.env` can be
copied to both hosts and each one only fills in / relies on its own section (documented via
comments in `.env.example`). Frigate's REST API is reached cross-host at `FRIGATE_API_BASE` (its
LAN-bound IP:port, e.g. `http://192.168.1.10:5000`), not a Docker service name. The `frigate/`
folder name reflects that this pipeline is Frigate-adjacent tooling, not that everything in it
runs on the Frigate host.

## Architecture

```
Frigate (MQTT frigate/events, every object label: car/truck/person/dog/...
         + frigate/reviews, Frigate's own review/alert grouping)
   │
   ▼
ingest-worker/  (Python, one container, no LLM calls)
   - MQTT subscriber -> INSERT raw_events, unfiltered by label
   - Second MQTT subscriber (frigate/reviews) -> INSERT visits, link raw_events.visit_id ->
     fire-and-forget Telegram visit summary if TELEGRAM_ALERTS_MODE includes it
   - Crop-stage poll loop, every POLL_INTERVAL_SECONDS:
       reap stale crop_status='processing' -> count in-progress -> claim batch (FOR UPDATE SKIP LOCKED)
       -> GET Frigate event (region/sub_label/score) -> crop via built-in ffmpeg, size-capped
       -> store crop_image_base64, sub_label, score -> mark crop_status done/retry/failed
       -> fire-and-forget Telegram photo (telegram.py), store its message_id for later reply-threading
   - Video-stage poll loop (own thread, only started if STORE_VIDEO_EVENTS=true), same shape as the crop
     stage but downstream of it (claims crop_status='done' rows):
       reap stale video_status='processing' -> count in-progress -> claim batch
       -> wait VIDEO_INITIAL_WAIT_SECONDS on a fresh claim (Frigate may not have finalized the clip
       yet) -> GET Frigate's clip.mp4 endpoint -> store to VIDEO_STORAGE_PATH, path only in Postgres
       -> mark video_status done/retry/failed -> fire-and-forget Telegram video, replying to the
       stored photo message_id if present
   - Alert-video-stage poll loop (own thread, only started if STORE_VIDEO_ALERTS=true), same shape
     again but against visits instead of raw_events -- one clip per visit's whole span, independent
     of the events flow above
   - Also applies schema.sql on every startup (idempotent) and runs retention cleanup on a slow
     cadence (DB rows *and* their video files, once `video_path` is set)
   - FastAPI surface (Swagger UI at :8080/docs): unauthenticated admin/test endpoints
     (health/status/manual-crop/manual-retention, not part of the normal pipeline) plus an
     X-API-Key-protected API (/events, /sightings, /stats, /reports, /ai-queue, /media/video)
     that n8n and other consumers call instead of querying Postgres directly -- this now includes
     the AI-stage queue mechanics (claim/complete/fail), not just read-only queries -- plus a
     static web report UI at /ui (Alpine.js, no build step) over that same API
   │  (crop_status = 'done', crop_image_base64/sub_label/score already on the row)
   ▼
n8n Metadata Processor (any object type, one shared queue) -- AI stage only, no Frigate/crop/video/
Telegram calls
   - POST /ai-queue/claim -- reap stale, count in-progress, atomically claim a batch, all in one call
   - route by object type (per `profiles.yaml`), call the VLM directly against the claimed row's
     crop_image_base64 -- the prompt alone decides what gets captured, no per-type response schema
   - POST /sightings -- insert + mark ai_status='done' in one call, for ANY object type/label
   - on VLM failure: POST /ai-queue/{id}/fail -- retry-or-fail-with-cap
   │
   ▼
Daily Report / Q&A agent (n8n) -- read-only, calls ingest-worker's query/report API
   (which itself only ever reads sightings rows, i.e. AI-analyzed events)
```

Three independent queue state machines live on `raw_events` -- `crop_status`/`crop_status_changed_at`/
`crop_attempt_count`, `video_status`/`video_status_changed_at`/`video_attempt_count`, and
`ai_status`/`ai_status_changed_at`/`ai_attempt_count` -- and `ingest-worker` *mechanically executes
all three* (the crop- and video-stage poll loops own the first two directly, each in its own
thread; the `/ai-queue/*` endpoints own the third on n8n's behalf). The video stage is a strict
downstream consumer of the crop stage (it only claims `crop_status='done'` rows), the same
relationship the AI stage already has with `crop_status`. n8n still *decides policy* for the AI
stage -- `parallel_limit`/`stale_minutes`/`max_age_hours` are query params on `/ai-queue/claim` and
`max_attempts` is a query param on `/ai-queue/{id}/fail`, all editable directly in those n8n HTTP
Request nodes without touching `ingest-worker` code, the same "tune it here" spirit the old
`Queue Config` node had. `ingest-worker` still never calls an LLM -- n8n still owns the actual VLM
call and prompt; it just no longer runs raw SQL to do so. n8n also never touches Telegram, video
storage, or Frigate directly -- those are entirely `ingest-worker`'s mechanical concern
(`video.py`/`video_worker.py`/`telegram.py`), ported from the `FrigateRetry.json` n8n workflow this
replaced rather than added to n8n.

All three stages use the same shape: `new` (not picked up) → `processing` (claimed, work in flight) →
`retry` (crashed/reaped, or errored below that stage's attempt cap) → `failed` (errored at/above
the cap, terminal) → `done`. `video_status`, `crop_status`, and `ai_status` all additionally have
`skipped`, set at ingest time -- `video_status` when `STORE_VIDEO_EVENTS=false`, `crop_status` **and**
`ai_status` both when the MQTT payload's `has_snapshot` is false. The latter matters because
Frigate can emit a full `new`→`end` MQTT lifecycle for a tracked object it never actually persists
as a real event (confirmed in production: such rows' `det_id` 404s against Frigate's own
`/api/events/<id>`) -- cropping those can never succeed regardless of retries or queue throughput,
so they're marked `skipped` immediately rather than piling up as an eternally-unprocessed `new`.
`ai_status` gets the identical treatment for the identical reason: `claim_ai_batch` hard-requires
`crop_status='done'` (an image is always guaranteed on every claimed row -- see below), so a row
that can never get a crop can also never be claimed for AI analysis; without marking it `skipped`
too, it would sit at `ai_status='new'` forever, indistinguishable on the admin dashboard from a row
genuinely waiting on capacity (confirmed live: this was the large majority -- 1048 of ~1140 -- of a
reported `ai_status='new'` backlog on one production instance). Rows inserted before this existed
are backfilled by a one-time-ish `UPDATE ... WHERE ai_status = 'new' AND crop_status = 'skipped'`
in `schema.sql`, safe to leave in permanently since it's a no-op once caught up.

**Update: `has_snapshot=false` events are no longer inserted into `raw_events` at all.**
`mqtt_ingest._handle_event_message` only ever acts on the `"end"` message (never `"new"`/
`"update"`), so `has_snapshot` is already Frigate's own final, terminal answer for that det_id by
the time it's read -- there's no race where a snapshot could still arrive later for the same
tracked-object lifecycle. Such a row can never be cropped/stored on video/AI-analyzed regardless of
retries (this is exactly why it used to be marked `skipped` immediately -- see above), so inserting
it at all was pure dead weight: confirmed live in production this was the overwhelming majority of
one camera's MQTT traffic (~98% of its `car` detections, roughly 14,000 of the camera's ~16,000
total tracked-object lifecycles) with zero analytical value -- a `skipped` row never gets an image,
video, or AI description, ever, and is never re-queried by any claim function again once marked
terminal. Root-caused to tracker-confidence noise, not a camera hardware/lighting problem alone:
comparing the two cameras' `car` object filters directly, the noisier one's `threshold`/`min_score`/
`min_ratio` were all looser (e.g. `min_score: 0.35` vs `0.45`) and its `motion.threshold` more
sensitive, consistent with more borderline detection candidates being spawned that don't sustain
confidence long enough to become a real confirmed event -- tightening those further was rejected as
a fix on this deployment (one camera is genuinely more light-sensitive; tightening loses real
events without eliminating the noise, confirmed still ~7,000/day skipped even at the camera's own
stricter settings), so the noise is filtered at the application layer instead. This is filtering at
ingest time in `mqtt_ingest.py`, not a change to `db.insert_raw_event` itself (still defensively
marks `crop_status`/`video_status`/`ai_status='skipped'` for a `has_snapshot=false` row if ever
called with one directly, e.g. by a test fixture) -- the skip-status machinery above still exists
and still matters for the rows already in the database from before this change, and for any other
caller that constructs a `raw_events` insert directly.

**A second, distinct ingest-time filter: `min_event_duration_seconds`.** Investigating a
"too many events" report (a Frigate visit with 109 connected raw_events, most of them `car`)
surfaced a different root cause from the noise above: Frigate's tracker has no true
re-identification, so anything that briefly occludes a stationary object -- a person walking past
a parked car, motion/glare flicker -- makes it lose and re-acquire the track, spawning a brand-new
det_id the moment detection resumes, even though the physical object never moved. Confirmed
directly against a real Frigate review dump (pasted from Frigate's own web UI): dozens of `car`
entries each lasting only 1-10 seconds, several literally back-to-back (`detected`/`left` within
the same second), versus a handful of genuinely long `person` tracks (multiple minutes, with real
`stationary`/`active` cycling) in the same review. `min_event_duration_seconds` (per-object-type
resolvable via `profile_config.min_event_duration_seconds`, same two-tier shape as every other
per-type setting) filters a tracked-object lifecycle shorter than this threshold at the exact same
point and for the exact same reason as the `has_snapshot=false` filter above -- `end_time -
start_time`, both already present on the same MQTT `"end"` payload, so no extra Frigate API call is
needed to compute it. Hardcoded fallback is `0` (no filtering) -- unlike the reverted
`ai_only_visit_representative` attempt at this same problem (see below), this default does **not**
change behavior for an upgrading deployment; it's opt-in per type/camera. Deliberately per-type,
not global -- a real fast drive-by car could legitimately be brief too, so this is meant to be set
only for whichever type/camera is actually flickering (confirmed live: 1-3 seconds was the
observed flicker duration on the affected camera) rather than as a blanket threshold that risks
dropping a real short event elsewhere.

**Superseded design, reverted entirely**: an earlier attempt at this same problem
(`ai_only_visit_representative`, `db.claim_ai_batch`'s `only_visit_representative` param wired into
`ai_worker.py`) tried to solve it at the *AI-analysis* layer instead of ingest -- dedup to one
representative raw_event per `(visit_id, objects)`, skipping the AI call for every other same-type
event in a visit. This was reverted entirely (code, tests, docs, and the production config) once
review found the mechanism too blunt: it collapsed **every** same-type event in a whole visit down
to one analysis, not just genuine flicker duplicates. A Frigate visit can legitimately span several
minutes and contain multiple truly distinct objects of the same type (e.g. car A arrives and
leaves, car B arrives later) if there's no gap long enough to end the review in between -- the
reverted mechanism would have silently skipped analyzing the second, genuinely different car,
purely because it shared a visit and a label with the first. `min_event_duration_seconds` avoids
this failure mode by judging each event on its own actual duration rather than its position within
a visit's same-type list, and by filtering at ingest (before any DB row, crop, video, or
notification cost is spent) rather than only at the AI-analysis step.

`FOR UPDATE SKIP LOCKED` is what makes claiming
race-safe against overlapping runs (multiple n8n executions, or this service's own poll loops) --
but only when paired with a CTE, not a plain `WHERE id IN (SELECT ... LIMIT %s FOR UPDATE SKIP
LOCKED)` subquery: confirmed in practice (reproduced directly in psql) that the subquery form,
when it self-references the table being updated, does not reliably cap the claim at `limit` rows
-- 3 eligible rows with `LIMIT 2` claimed all 3. All three claim functions
(`claim_next_batch`/`claim_video_batch`/`claim_ai_batch`) use the CTE form
(`WITH claimable AS (... LIMIT %s FOR UPDATE SKIP LOCKED) UPDATE ... FROM claimable WHERE
raw_events.id = claimable.id`) so `PARALLEL_LIMIT`/`VIDEO_PARALLEL_LIMIT`/n8n's `parallel_limit`
are actually enforced.

## Key pieces

- **`ingest-worker`** does everything that isn't an LLM call: MQTT ingestion, all three queue state
  machines (crop- and video-stage directly, AI-stage via API), Frigate bbox lookup, ffmpeg
  cropping, clip download/storage, Telegram notifications, and a read/query/report/AI-queue/media
  API over the data it collects (`api.py`/`db.py`/`report.py`/`schemas.py`/`auth.py`/`video.py`/
  `video_worker.py`/`telegram.py`), plus the static web report UI (`static/`) served over that same
  API. It's intentionally dumb/mechanical so it can be plain, testable Python instead of n8n
  Code-node gymnastics. Self-contained: builds from its own folder, bakes `schema.sql` and
  `static/` into the image, needs only Postgres + MQTT + Frigate's HTTP API to run (plus Telegram's
  API if `TELEGRAM_EVENTS_MODE` is anything other than `none`).
  Two small shared modules sit under the stages rather than beside them:
  **`poll_loop.py`** owns the run-forever skeleton every background stage's thread runs on (log the
  stage's settings once, then loop calling its `run_once`, swallowing and logging any exception so
  one bad iteration can never kill the thread, then sleep) -- that skeleton was previously copied
  byte-for-byte into all five workers. It is deliberately *only* that; each stage's `run_once` stays
  its own, since the claim function, capacity source and per-row work genuinely differ (see the
  "Superseded design, reverted entirely" note for what over-generalizing a queue stage cost here
  before). **`llm.py`** owns LLM transport -- the three-provider chat dispatch
  (`llama_proxy`/`openai`/`anthropic`), response-text extraction, and the embedding call -- split
  out of `ai_worker.py`, which had grown to own both the AI *stage* and every detail of *talking to
  a model*. `visit_summary_worker.py` (text-only summary call) and `api.py` (`POST /search`'s
  query embed) both needed the latter without the former and were reaching into `ai_worker`'s
  underscore-private functions to get it; they now import `llm` directly. `ai_worker.py` keeps only
  stage logic (claim, analyze, write the sighting back, embedding backfill).
- **n8n** owns everything AI-shaped: deciding when to claim work and calling the VLM(s), the daily
  report, and the Q&A workflow. Its processors never touch Frigate's API, crop or video anything
  themselves, and never call Telegram — they only ever read `crop_image_base64` that's already
  sitting on the claimed row, and no longer run raw SQL at all — claim/complete/fail all go through
  `ingest-worker`'s `/ai-queue/*` and `/sightings/*` endpoints. `ingest-worker` never calls an LLM,
  by design -- **when this n8n-driven flow is what's active.** `ai_worker.py` (see "Internal AI
  stage" below) is an opt-in, off-by-default alternative that deliberately breaks this one
  invariant, calling `llama_slot_proxy` directly instead of going through n8n; the two are meant to
  be run one at a time, not both.
- **VLM inference** goes through the user's existing `llama_slot_proxy` setup — one more per-agent
  slot/port pointing at its own `.gguf` + `mmproj` pair, one slot per Frigate object label (or
  shared across labels via a YAML anchor in `profiles.yaml`, e.g. `car`/`truck` sharing one
  vehicle slot). There is no structured attribute schema requested of the model at all -- the
  prompt asks for whatever's relevant to that label (color/body type/plate for a car, clothing for
  a person, anything at all for a dog) and the model's plain-text answer is stored as-is. Frigate's
  own LPR read (`raw_events.sub_label`) still exists on every row regardless of what the VLM
  prompt for that label asks about, but there's no dedicated `plate_text_llm` column to
  cross-check it against anymore -- a plate reference the VLM includes just lives inside its free
  text `description`, same as any other detail.
- **Postgres**: `postgres-projects` container, database `home_automation`, schema `yard_stats`
  (schema-per-project convention — future unrelated projects get their own schema).

### Universal sightings -- one table per grouping level, not one per object type

There is exactly one AI-analysis result shape in this project: `yard_stats.sightings`
(`raw_event_id`, `object_label`, `description`, `embedding`, `created_at`) for the events stage.
(`yard_stats.visit_sightings`, same shape but keyed by `visit_id`, used to back a second "alerts"
AI stage -- that stage has since been removed entirely, and the table itself has now been dropped
too; see "Alert AI stage" below.) `sightings` has no
single structured column beyond `object_label` (the Frigate label the row came from, e.g.
`car`/`truck`/`person`/`dog`) -- `description` is always plain free text, whatever the VLM said in
response to that label's `profiles.yaml` prompt. There is no `vehicle_sightings`/`person_sightings`
split, no `sighting_type` discriminator, and no per-type parsing/JSON-schema step anywhere in the
pipeline: a car, a person, a dog, and any future label all flow through the exact same
`db.complete_sighting` insert and the exact same `ai_worker.py` code path. Adding support for a
brand-new object type (e.g. `cat`, `package`) is purely a `profiles.yaml` edit (one more
`object_types` entry with its own `chat_path`/`event_prompt`) -- no schema migration, no new table,
no code change of any kind. This was a deliberate from-scratch redesign, not an incremental
migration: the prior
`vehicle_sightings`/`person_sightings`/`visit_vehicle_sightings`/`visit_person_sightings` tables
(with their structured color/body_type/make_guess/model_guess/notable_features/plate_text_llm/
plate_text_frigate/notes columns) were dropped entirely, along with every n8n workflow node and
Python function that assumed a two-category (vehicle/person) world. There is no compatibility
shim and no migration path from the old shape -- a deployment upgrading across this change starts
with an empty `sightings`/`visit_sightings` table, same as a from-scratch install.

### Query/report/AI-queue API

`ingest-worker`'s FastAPI app has two tiers: `/health`, `/status`, `/crop/{id}`, `/retention/run`
are unauthenticated admin/debug endpoints (unchanged since the original split). Everything else --
`/events`, `/sightings`, `/stats/summary`, `/reports/generate`,
`/ai-queue/claim` / `/ai-queue/{id}/fail`, `/search`/`/search/semantic`, and `/retention/purge` --
requires an `X-API-Key` header
(`config.API_KEY`) since they expose queryable sighting data, mutate the
AI-stage queue, or bulk-delete rows over the network. `ingest-worker` never calls an LLM to serve
any of these -- the one exception is `POST /search` (see "Semantic search and the Q&A agent"
below), which calls the embedding backend directly (never a chat/VLM call) since the web UI has no
other way to turn free text into a vector; every other endpoint here just executes the
claim/insert/retry/delete mechanics, with the VLM call and prompt still living entirely in n8n (or
the internal AI stage), which posts the result back.

`POST /retention/purge` is an ad-hoc counterpart to the scheduled `RETENTION_MONTHS` sweep for
when you want to purge on a caller-chosen cutoff rather than waiting on or reconfiguring the
scheduled one. Defaults to a dry run (`confirm` query param defaults to `false`): it always
returns counts of matching rows/files, and only actually acts when `confirm=true` is passed
explicitly. A second mode, `only_media` (defaults to `true`), decides *what* gets purged:

- **`only_media=true`** (default) -- `db.purge_media_older_than`: deletes stored video files off
  disk and clears media columns on rows older than the cutoff, but keeps every row and all its
  text fields (AI analysis description, embeddings) -- old data stays
  fully searchable via `/events`'/`/visits`' `q` filter and `/search/semantic`, just with the media
  payload gone. Never touches `sightings`/`visit_sightings` at all -- neither table carries media
  columns of its own. **Which media gets cleared is itself three independent flags**, not an
  all-or-nothing "clear everything media" switch: `delete_video` (default `true`) clears
  `video_path` on both tables and deletes the file off disk; `delete_snapshots` (default `false`)
  clears `raw_events.crop_image_base64` (the small AI-facing crop, "Event Snapshots" in the admin
  UI); `delete_event_images` (default `true`) clears `raw_events.image_path` (the events stage's
  own full-resolution crop, when `STORE_EVENT_IMAGES` persisted one -- see "Cropping" above) and
  deletes those files too. Video and event images default on because they're the largest stored
  payloads; the small snapshot defaults off since it's comparatively cheap to keep and often still
  useful to glance at even once a row is old. All three are independent and composable -- the
  response's `counts` preview always reports every metric (`raw_events_video_files`,
  `raw_events_snapshots`, `raw_events_image_files`, `visits_video_files`) regardless of which flags
  are set, so a dry run shows everything that's *available* to clear even if the caller only plans
  to clear a subset. Unlike the now-removed alert-images flag this replaced, `delete_event_images`
  lives on `raw_events` (a single-object-type-per-row concept), so it applies cleanly under an
  `object_label`-scoped purge too -- no visits-only exemption needed. The admin dashboard's
  Retention section exposes these as three checkboxes plus a separate, clearly-destructive
  "Delete ALL" checkbox that switches to `only_media=false` -- checking it visually disables the
  three media checkboxes, since they no longer mean anything once the whole row is going away.
  (Earlier versions of this feature also had flags for the visit-preview grid/GIF and the alert
  stage's own gathered images -- both removed along with those features entirely, see "Alert AI
  stage" below; `run_retention_cleanup`/`purge_older_than`, the full-row-delete paths below, still
  collect and delete any pre-existing `visits.alert_image_paths` files as a courtesy, since no new
  row will ever populate that column going forward.)
- **`only_media=false`** -- `db.purge_older_than` (today's original behavior): deletes the rows
  entirely -- same FK-safe child-before-parent delete order as `db.run_retention_cleanup`, extended
  to also delete `visit_sightings` before `visits` (added
  alongside the alert AI stage -- see below) and to decouple `raw_events.visit_id` from a
  to-be-deleted `visit` *before* deleting that `visit`, not after. On a real `confirm=true` run,
  the endpoint also rebuilds both HNSW indexes afterward (`db.reindex_vector_indexes`) -- a full
  purge can remove a large fraction of the rows the index was built over, so this keeps it sized
  and accurate for whatever data survives rather than leaving it bloated for data that's gone.

A third, optional `object_label` param restricts either mode to a single Frigate object type
(e.g. `car`) -- for cleaning up one noisy/low-value type without touching everything else's
retention. Deliberately scoped to `raw_events`/`sightings` only: `visits`/`visit_sightings` are
**never** touched at all when `object_label` is set (their counts in the response come back `0`),
since a visit can span multiple distinct object types (`visits.objects` is comma-joined -- see
"Visit grouping" below) and there's no single-type-safe way to decide a multi-type visit row
belongs to just one type's purge. Omitting `object_label` (the
default) still covers `visits`/`visit_sightings` exactly as it did before this param existed --
only a type-scoped purge narrows to events/sightings alone.

A fourth, optional `camera` param restricts either mode to a single Frigate camera -- composable
with `object_label` (both can be set at once, narrowing to their intersection). Unlike
`object_label`, this **does** apply to `visits`/`visit_sightings` too: visit grouping is
per-camera only (see "Visit grouping" below), so `visits.cameras` is always a single, unambiguous
value with none of `object_label`'s multi-type-per-visit ambiguity -- there's no reason to exempt
visits from a camera-scoped purge the way a type-scoped one has to. `purge_older_than`/
`purge_media_older_than` both thread `camera` through every one of their raw_events- and
visits-scoped queries (counts, video-path lookups, and the DELETE/UPDATE statements themselves)
via the same pattern `object_label` already established, just without the "skip visits entirely"
branch.

**Bug found and fixed while adding this**: both `purge_older_than` and `run_retention_cleanup`
deleted `visits` *before* `raw_events`, but `raw_events.visit_id` references `visits(id)` -- the
opposite direction from that delete order. Reproduced live (a raw_event still linked to an
about-to-be-deleted visit): `psycopg2.errors.ForeignKeyViolation` on the `visits` DELETE. This
predates the alert AI stage entirely (the FK direction has always been `raw_events -> visits`) but
had never been exercised in practice -- nothing in this codebase had integration test coverage for
either purge function until this change. Fixed by nulling `raw_events.visit_id` for every row
pointing at a to-be-deleted visit immediately before the `visits` DELETE in both functions, rather
than relying on every visit's linked raw_events always being at least as old as the visit itself
(a long-lived visit -- e.g. a car parked for 20+ minutes -- can have a later-linked event that
individually isn't old enough to be purged in the same pass, so ordering alone wasn't sufficient).

`POST /ai-queue/claim` folds reap-stale + count-in-progress + claim-next-batch into one call
(`db.claim_ai_batch`), returning `{events: [...]}` -- n8n Split Out's that array into items before
looping (an HTTP node's raw JSON-array response doesn't reliably auto-split into n8n items across
versions, so this is explicit rather than relied-upon). It's one shared queue across every
requested `object_types` (never claimed separately per type) ordered newest-`created_at`-first --
when eligible rows outnumber available capacity, older ones simply keep waiting rather than
being processed strictly in arrival order, and only get swept up once the backlog of newer rows
drops below capacity. The optional `max_age_hours` param goes further: rows older than that cutoff
are never claimed at all (they stay `ai_status='new'` indefinitely), a throughput safety valve for
when incoming events outpace analysis capacity and stale backlog isn't worth spending capacity on.
`claim_next_batch` (crop) and `claim_video_batch` (video) claim newest-first too, for the same
reason -- crop is the very first stage, so an oldest-first crop queue meant fresh events waited
behind however deep a backlog had piled up before they were even croppable at all, which cascades
to everything downstream since video/AI can't start until `crop_status='done'`. Confirmed
necessary in production: the crop backlog reached five digits and kept growing faster than
`PARALLEL_LIMIT` could clear it oldest-first.
An image is always guaranteed on every claimed row (`crop_status='done'` is a hard requirement,
not configurable) -- the optional `require_video` param narrows further, only claiming rows that
also already have a stored video (`video_status='done'`) ready, for a future workflow that wants
both artifacts before processing. The VLM call itself still only ever uses the image regardless --
no model in this setup analyzes video directly; `require_video` only changes which rows are
eligible to claim, not what gets sent to the VLM.

The optional `source` param (`events`, the default, or `visits`) lets n8n A/B which grouping level
the AI stage analyzes, without touching completion at all -- `POST /sightings`
still marks the exact same claimed raw_event's `ai_status='done'` either way, since this is purely
a claim-time filter (`db.claim_ai_batch`'s `only_visit_representative` param), not a schema or
queue-state change (no `ai_status` column was added to `visits`). `source=visits` skips analyzing
every duplicate det_id a visit (see "Visit grouping" below) already grouped together -- one
representative raw_event *per distinct object type* the visit grouped is eligible, computed via a
correlated subquery partitioned by `(visit_id, objects)`, not `visit_id` alone (`id = (SELECT ...
WHERE re2.visit_id = raw_events.visit_id AND re2.objects = raw_events.objects ORDER BY start_ts,
id LIMIT 1)`) -- plus every raw_event that was never grouped into a visit at all (`visit_id IS
NULL`), so events Frigate's review never bundled still get analyzed one-to-one exactly as
`source=events` would.

Partitioning by object type too (not just `visit_id`) is a fix, not the original behavior: a
visit's det_ids can be several re-tracks of the *same* real object (tracker re-ID, label flicker --
the case this dedup was originally built for) or genuinely distinct simultaneous objects (a car
and a person in one visit). Partitioning by `visit_id` alone collapsed both cases down to a single
analyzed event, silently dropping a whole object type whenever a visit happened to group more than
one -- confirmed live: a visit with a car det_id and a person det_id only ever got the earlier of
the two analyzed, never both, with nothing surfacing the gap (the other det_id just stayed
`ai_status='new'` forever, since only the representative row is ever eligible under
`source=visits`). Partitioning by `(visit_id, objects)` keeps the original same-type dedup (still
just one analyzed event per repeated re-track) while giving each distinct object type in a visit
its own representative -- `get_report_data`'s matching correlated subquery (`source=visits` on
`/reports/generate`) got the identical fix, for the same reason: it would otherwise keep silently
showing only one of a visit's already-analyzed sightings.

`GET /visits/{visit_id}/sightings` is the visit-scoped combined read this enables -- every
sighting linked to the visit (one per distinct object type, via `db.get_sightings_for_visit`), not
just the single representative event `GET /events/{id}` returns. The web UI's visit lightbox
(`static/app.js`'s `openLightbox`) calls this instead of `GET /events/{id}` whenever opened from
the Visits view (`lightboxEvent.visitId` set), rendering one info block per returned sighting
(`lightboxGroups`) instead of assuming at most one -- a visit with both a car and a person sighting
now shows both, labeled, in the same lightbox. Unlike the plain per-event case, this fetch isn't
gated on the visit's own `ai_status` (that field only reflects the visit's single earliest-linked
event -- a different, display-only "representative" used by `list_visits`, unrelated to which
events actually got analyzed) -- the visit branch always fetches, since one object type's sighting
can be ready while another's is still pending.

The web UI's lightbox renders a sighting's `description` directly, as one plain-text line -- there
is no per-field table (Color/Body type/Make/Model/Plate or similar) to render at all, since the
universal `sightings`/`visit_sightings` schema has no structured fields beyond `object_label`.
This is the same free-text line every other surface (the alerts report, Telegram, semantic search)
reads and embeds -- there's exactly one representation of "what did the VLM say about this
sighting," not a structured form the UI reflows and a separate summary line the report/embedding
code builds from it.

The optional `visits_only` param (default `false`, only meaningful alongside `source=visits`)
drops that ungrouped-event fallback entirely -- with it set, a raw_event Frigate's review never
grouped into a visit is never claimed by this call at all, however long it waits. This used to be
`n8n/metadata-processor-alerts.json`'s default config, back when there were two separate
processing workflows (see below) -- confirmed necessary at the time because plain `source=visits`
was still marking ordinary, non-alert raw_events `ai_status='done'` (visible as unexpected "done"
rows under the web UI's Events tab, not the Visits tab) in a way that workflow didn't want, since
its whole purpose was staying alerts-scoped while a separate events-only workflow handled the
plain case. Now that `claim_ai_batch`'s dedup is object-type-aware (see below) rather than
collapsing a whole visit to one event regardless of type, plain `source=visits` (i.e.
`visits_only=false`) is a strict superset of the old events-only mode -- every ungrouped raw_event
still gets analyzed one-to-one via the fallback, and every visit-grouped one gets analyzed once
per distinct object type -- this was the shape `n8n/metadata-processor.json` used back when it was
n8n's only processing workflow (plain `source=visits`, never `visits_only`), before that file was
deleted as stale (see "Internal AI stage" below); `ai_worker.py`, the only AI-stage implementation
running today, doesn't set `source` at all (plain `source=events`). The param still exists for
whichever caller wants strictly alert-scoped analysis (never touch an ungrouped raw_event at all).

(Bug fixed in passing while building `source`: `claim_ai_batch`'s `RETURNING yard_stats.raw_events.*`
never included the computed `has_video`/`has_image` fields `EventDetail` requires -- every call
that actually claimed rows was crashing at FastAPI's response-serialization step with a 500,
*after* the UPDATE had already committed `ai_status='processing'` in the DB. n8n never received
the claimed rows, which then sat until `stale_minutes` reaped them back to `retry` and the cycle
repeated -- confirmed by reproducing the exact 500 locally, then confirming claims complete
cleanly end-to-end once the two computed columns were added to the `RETURNING` clause.)

`POST /sightings` inserts the sighting (any `object_label`) and marks `ai_status='done'` in one DB
transaction (`db.complete_sighting`, temporarily flipping the module connection to
`autocommit=False`) -- this closes a small gap the old two-Postgres-node version had, where a
crash between Insert and Mark Done left the row `processing` until the next reap. One endpoint
handles every object type -- there's no `/sightings/vehicles` vs `/sightings/persons` split to
route between, since the row shape is identical regardless of label.

`/reports/generate` replaced what used to be two Postgres query nodes plus a Code-node HTML
builder inside `n8n/daily-report.json` (`report.py` now owns that logic) — this also fixed a real
bug: the old n8n version embedded the full `MAX_CROP_DIMENSION`-sized crop *twice* per row (once
for the visible thumbnail, once again in the click-to-enlarge lightbox — identical bytes both
times), which blew a 2-hour report window up to 42MB. `report.py` generates a real small
on-the-fly thumbnail per row (`THUMBNAIL_MAX_DIMENSION`, default 240px, via
`crop.scale_image_base64`) for the inline preview, and only embeds the full-size image once, in
the lightbox.

`/reports/generate` also takes the same `source=events|visits` param `/ai-queue/claim` does
(`report.generate_report`/`db.get_report_data`) -- `source=visits` applies the identical dedup
`only_visit_representative` does (see above: one sighting per distinct object type a visit
grouped, partitioned by `(visit_id, objects)`, plus every sighting whose raw_event was never
grouped into a visit at all), so one real-world visit spanning several det_ids of the *same*
object (re-track, label flicker) shows up once per object type in the report instead of once per
det_id. Unlike the `source` param on the AI-queue claim (which changes which rows are *eligible to
claim*, i.e. a live queue-state decision), this is a pure read-time filter over already-`done`
sightings -- it never touches `ai_status`, so `n8n/daily-report.json` (events, `source=events`,
the default) and `n8n/alerts-report.json` (visits, `source=visits`) can both run on their own
schedules without any conflict.

An optional `object_label` param (e.g. `car`) restricts the report to one Frigate object type --
for a "cars only" report alongside the default report covering every type. Applied as one more
`WHERE s.object_label = %s` clause in `db.get_report_data`'s query, so it composes with `source`
exactly like every other filter there: under `source=visits`, a visit spanning several object
types (e.g. a car and a person) still groups by `visit_id` as normal, just with only the
matching-type sighting(s) present in that group. The HTML title/caption gain a
`(<object_label> only)` suffix (`report.generate_report`) so a filtered report doesn't read
identically to the unfiltered one; the table itself needs no separate rendering path, since a
filtered query just returns fewer rows.

`source=visits`'s HTML also renders differently from `source=events`'s, not just differently
dedup'd: `report.py`'s `_group_by_visit` groups every sighting a visit produced (any mix of object
labels -- a car and a person, two cars, whatever Frigate actually grouped) into one combined alert
row (image, time, camera, one "Sightings" column) instead of one row per sighting -- a visit's
several sightings (e.g. someone getting out of their car) are the same real-world activity, so the
alerts report shows them together rather than as separately-scrolled, unrelated-looking rows a
reader has to manually reassociate by timestamp. Grouping key is `visit_id` (added to
`get_report_data`'s SELECT for exactly this), falling back to the raw_event's own id for a sighting
that was never grouped into a visit at all (a group of one, same as today). The earliest sighting
in a group represents its time/camera/image -- `crop_image_base64` always comes from that
representative event's own crop (there's no visit-level stored image to prefer instead, see
"Alert AI stage" above). `_build_alert_rows` joins each group's sightings into one labeled line per sighting
(`"{object_label}: {description}"`, e.g. `"car: orange suv, roof rails, plate 10MO407"` /
`"person: dark jacket"`), joined with `; ` -- there's no separate summary-flattening step, since
`description` already is the one-line summary for every object type.

(This report used to also support an `include_alert_images` param, embedding a thumbnail strip of
the now-removed alert stage's own gathered high-res crops under each alert row -- removed along
with that stage; see "Alert AI stage" below.)

`source=events` (the default,
`n8n/daily-report.json`) renders one row per sighting with its own Type/Description columns --
there's no visit grouping concept to apply there, every sighting already stands alone.

### One AI-stage n8n processing workflow, not two

`n8n/metadata-processor.json` used to have a sibling, `n8n/metadata-processor-alerts.json`,
identical except for `source=events` vs `source=visits`+`visits_only=true` on their `Claim Next
Batch (API)` node -- kept as two workflows specifically because, at the time, `source=visits`
alone couldn't safely replace `source=events`: the dedup partitioned by `visit_id` alone, so a
visit grouping genuinely distinct object types (a car and a person) collapsed down to analyzing
only one of them, silently dropping the other. Since `only_visit_representative` now partitions by
`(visit_id, objects)` instead (see above), plain `source=visits` (no `visits_only`) is a strict
superset of the old `source=events` mode -- every ungrouped raw_event still gets analyzed
one-to-one via the fallback, every visit-grouped one gets analyzed once per distinct object type,
and same-type re-tracked duplicates still collapse to one. There's no longer a reason to run two
workflows or ever pick plain `source=events` -- `n8n/metadata-processor.json` became the only
processing workflow, using `source=visits` unconditionally; `metadata-processor-alerts.json` was
removed. `metadata-processor.json` itself has since been deleted too, once it was clear it needed a
real rework (see "Internal AI stage" below and the note near the bottom of this section) rather
than a quick fix to keep pace with the universal `/sightings` schema -- `ai_worker.py` is now the
only AI-stage implementation in this project, in n8n or otherwise.

### Internal AI stage (`ai_worker.py`) -- now the only AI-stage implementation

`metadata-processor.json`'s own logic -- claim work, call the VLM, parse the response, insert the
sighting -- was genuinely deterministic control flow; the only actual "AI" part is the VLM call
itself, which happens regardless of which language issues it. `ai_worker.py` is that same logic
ported straight into `ingest-worker` as a real, testable Python poll-loop stage, following the
exact same `process_claimed_event`/`run_once`/`run_forever` shape `crop_worker.py`/`video_worker.py`
already use -- own daemon thread, started conditionally in `main.py`
(`if config.AI_EVENTS_STAGE_ENABLED`), off by default like `STORE_VIDEO_EVENTS`. This is the **events**
stage -- always analyzes a raw_event's own single crop; a second, independent "alerts" stage used
to exist alongside it (analyzing a series of high-res crops gathered fresh per visit) but has since
been removed entirely -- see "Alert AI stage" below for that history. (Renamed from the original
single `AI_STAGE_ENABLED` once that second stage existed to split from -- the "events" qualifier
in the name stuck around even after the sibling stage it was distinguishing itself from was later
removed, since a rename back would just be more churn for no clarity gain.) It calls the exact same
three `db.py`
functions n8n's HTTP calls already wrap -- `claim_ai_batch`, `fail_ai_event`,
`complete_sighting` -- directly rather than over HTTP, so **no
`db.py`/`api.py`/schema change was needed at all** for the queue mechanics. `claim_ai_batch` already
folds reap-stale + count-in-progress + capacity + claim into one call (unlike crop/video's claim
functions), so `ai_worker.run_once` is simpler than `crop_worker.run_once` -- just one call plus a
loop.

**This started as an alternative, not a replacement, but is now the only implementation** --
`n8n/metadata-processor.json` was originally left untouched and inactive in n8n specifically so the
n8n-driven flow could be re-enabled at any time; every relevant API endpoint (`/ai-queue/*`,
`/sightings/*`, `/search/semantic`, etc.) still fully supports that mode today, unchanged. But the
n8n file itself was never reworked for the universal `/sightings` schema (see the note near the
bottom of this section) and had drifted into duplicate-import clutter on the live n8n instance with
no upside over the maintained Python version, so it was deleted from this repo -- `ai_worker.py` is
now the only AI-stage implementation, in n8n or otherwise. Reviving an n8n-driven AI stage from
scratch is still possible (the API contract hasn't changed), it just isn't a matter of reactivating
an existing file anymore.

**Prompts and per-object-type model routing live in `frigate/profiles.yaml`, not env vars** --
`docker-compose.yml` bind-mounts this file (repo root, alongside `docker-compose.yml` itself) over
`/app/profiles.yaml` by default (read-only), the same path `AI_STAGE_PROFILE_PATH` already defaults
to -- so editing it and restarting the container is enough to change prompts/models, no image
rebuild needed. `frigate/ingest-worker/profiles.yaml` is a separate copy still baked into the image
via the Dockerfile's `COPY . .` (same as `schema.sql`) purely as a fallback default for if that
bind mount is ever removed -- the two aren't linked, keep them in sync by hand if you edit one.
**Flat structure, one level, universal across every object type**: `object_types` maps a Frigate
object label (`raw_events.objects`, e.g. `car`, `truck`, `person`, or any future label like `dog`)
directly to that label's own `{chat_path, timeout_seconds, event_prompt, alert_prompt}` -- there is
no intermediate `sighting_type`/"vehicle-or-person" grouping level, and no separate
`vehicle:`/`person:` sections holding shared config. `chat_path` is appended to
`LLAMA_PROXY_BASE_URL` (`llama_slot_proxy`'s convention is one URL path segment per model slot,
e.g. `/spare/v1/chat/completions`, not a `model` field in the request body); two labels that should
share one model/prompt (e.g. `car` and `truck`) just point at the same YAML anchor
(`&vehicle_profile`/`*vehicle_profile`) rather than needing a grouping concept in the schema.
`event_prompt` (this stage -- framed for the single static frame it actually receives) and
`alert_prompt` (the alert stage below -- framed for the series of separate high-res crops it
receives instead) are plain free-text instructions, e.g. "describe the vehicle's color, body type,
and the license plate text if visible" or "describe their clothing colors and what they appear to
be doing" -- the model's
answer is stored verbatim as `description`, with **no JSON schema requested and no response
parsing at all**. This is deliberate, not a simplification left for later: a fixed JSON
schema/per-field parser is exactly the kind of per-type structure this redesign removed -- adding a
new object type is a `profiles.yaml` edit alone, never a new parser function. **A Frigate object
label with no `object_types` entry (e.g. a label you haven't written a prompt for yet) is simply
never claimed by this stage at all** -- its `object_types` keys become exactly the `object_types`
list passed to `claim_ai_batch`, so an unmapped type's rows just stay `ai_status='new'`
indefinitely, the same "nothing to do" treatment described below for the alert stage.

`ai_worker.parse_sighting_response` is a two-line function: pull `response["choices"][0]
["message"]["content"]` as-is for `description`, and `row["objects"]` as-is for `object_label` --
there is no regex/JSON-extraction/plate-sanitizing step of any kind, since there's no structured
shape to extract. Embed text is just that same `description` string, passed straight to
`_embed_text` -- `report.py` no longer has a `_vehicle_summary`/`_person_summary` combination step
to reuse, because `description` already **is** the one-line summary for every object type; the
report, Telegram, and the embedding call all read the identical field. An embedding-call failure
falls back to `embedding=None` rather than losing the whole sighting (same decision the n8n version
used) -- only a chat-call failure routes to `db.fail_ai_event(event_id,
config.AI_STAGE_MAX_ATTEMPTS)`, mirroring `crop_worker.py`'s except-block pattern exactly.

`LLAMA_PROXY_BASE_URL`/`LLAMA_PROXY_TOKEN`/`LLAMA_PROXY_EMBED_PATH` point this stage at
`llama_slot_proxy` directly, the same host n8n's VLM nodes already call -- `LLAMA_PROXY_TOKEN` is
optional (blank means no `Authorization` header at all, since `llama_slot_proxy` is unauthenticated
on the LAN today, same as every VLM call n8n makes directly); it exists for whenever that changes,
not because it's required now.

Each `profiles.yaml` type entry has its own `timeout_seconds` for that type's chat-completion call
(falls back to `AI_STAGE_DEFAULT_TIMEOUT_SECONDS`, default 180, if omitted) -- a local model's
response time genuinely depends on which model/prompt is selected (a longer combined-attributes-
plus-plate prompt vs. a short one-sentence description prompt), so this is a per-type profile value,
not a single global one. The embedding call gets its own separate, shorter default
(`AI_STAGE_EMBED_TIMEOUT_SECONDS`, default 60) -- a single forward pass, not autoregressive
generation, so normally much faster regardless of which chat model/prompt was used for the same
row. A timeout still counts as a failure for retry-with-a-cap purposes -- it routes to
`db.fail_ai_event` exactly like any other chat-call exception (see above), it isn't a special case.

Each poll tick's claimed batch is processed sequentially within the thread (one `_chat_request` at
a time, same limitation `video_worker.py` already has regardless of its own `*_PARALLEL_LIMIT` --
see "Video storage" below) -- a slow call only delays this stage's own next claimed row, never the
crop/video/visit-thumb-crop stages, MQTT ingestion, or the FastAPI app, since each runs in its own
daemon thread and Python releases the GIL during the blocking HTTP wait. The one shared resource is
the single global Postgres connection (`db.get_conn()`) every thread already uses -- `ai_worker.py`
only touches it briefly, for the claim and the final insert, never while waiting on the VLM/
embedding response.

#### Bug found and fixed in production: the shared connection had no locking around its own multi-statement transactions

"Only touches it briefly" (above) turned out not to be short enough. `record_visit`,
`complete_sighting`, and `complete_visit_summary` each temporarily flip the single shared
`db.get_conn()` connection's `autocommit` off to wrap two-or-three statements in one transaction,
then flip it back on -- but nothing serialized this against another thread doing the identical
thing to the *same* connection at the same time. Confirmed live in production, right after
`visit_summary_worker` (a third concurrent writer alongside `mqtt_ingest`'s `record_visit` and
`ai_worker`'s `complete_sighting`) started running: `ai_worker` repeatedly failed with
`psycopg2.ProgrammingError: set_session cannot be used inside a transaction`, and `mqtt_ingest`
failed the same way inside `record_visit` moments later. Root cause: thread A sets
`conn.autocommit = False` and runs its first statement (leaving the connection genuinely
mid-transaction, not yet committed); thread B, running a *different* one of these three functions
concurrently, tries to set `conn.autocommit = False` on that same connection -- psycopg2 requires
the connection to be idle before changing this, and raises instead. This wasn't just a noisy
error, either: had a plain single-statement `_execute()` call from some other thread landed in that
same window instead of another autocommit-flip, it would have silently become part of thread A's
own uncommitted transaction (same connection, same transaction state) -- committed or rolled back
together with unrelated work, not independently. This bug predates today's `STORE_VIDEO_EVENTS`
rename entirely (none of these three functions' transaction logic was touched by it) and had
likely always been theoretically possible; it only started actually colliding once
`visit_summary_worker` added a third concurrent caller of this shape.

Fixed *first* with a module-level `threading.Lock` (`db._conn_lock`) wrapping every point of contact
with the shared connection. That was correct but blunt -- see the next section for what replaced it.

#### Superseded by a connection pool -- the lock fixed correctness but serialized the whole process

The lock above closed the bug, but made **every** database call in the process mutually exclusive:
`_execute` held it for the full duration of each query, so a single semantic search (measured at
**357 ms** against real production data) blocked MQTT ingestion, all five poll loops, and every
other in-flight HTTP request for its whole duration. FastAPI runs this project's `def` endpoints in
a threadpool, so a web-UI grid page requesting ~24 thumbnails at once queued them all behind one
another too.

Replaced with a **`psycopg2.pool.ThreadedConnectionPool`** (`db._get_pool`/`db._checkout_connection`),
which fixes both properties at once and is strictly better than the lock:

- **The original bug becomes structurally impossible rather than merely guarded against.** Each
  caller checks out its *own* connection, so there is no shared transaction state for a concurrent
  `autocommit` flip to corrupt. `record_visit`/`complete_sighting`/`complete_visit_summary` keep
  their transactions verbatim, just on a private connection, and no longer take any lock at all.
- **Independent work runs genuinely concurrently.** Measured directly: 10 concurrent 0.3s queries
  took **0.43 s** through the pool versus the ~3.0 s the lock would have forced.

`_checkout_connection(autocommit=...)` is the one way to reach a connection. It sets `autocommit`
explicitly on *every* checkout rather than once at connect time, so a connection previously used
for a transaction can never leak `autocommit=False` into an unrelated caller that assumes the plain
behavior (a leak that would silently run that caller inside a transaction nothing ever commits).
psycopg2's own `putconn` rolls back any still-open transaction on release, so an exception
mid-transaction can't hand a poisoned connection to the next caller either.

`psycopg2`'s pool raises `PoolError` immediately when every connection is busy, which would turn a
normal thumbnail burst into hard failures -- so `_checkout_connection` waits and retries up to
`POSTGRES_POOL_WAIT_SECONDS` first, preserving the old lock's "queue until free" behavior for that
case while still allowing real concurrency up to `POSTGRES_POOL_MAX`. Sizing lives in `.env`
(`POSTGRES_POOL_MIN`/`MAX`/`WAIT_SECONDS`, default 1/20/10s) rather than `profiles.yaml`'s
`defaults:` like the other tuning knobs, for the same ordering reason `EMBEDDING_DIMENSIONS` is an
env var: the pool is created during `db.ensure_schema()`, which `main.py` runs *before*
`config.apply_profile_defaults()`, so a `profiles.yaml` value would be read too late to matter.

`db.get_conn()` is gone entirely, replaced by `db.check_connection()` (a readiness probe that
borrows and immediately releases). With a pool there is no long-lived connection to hand out, and a
function returning a connection that has already been released back to the pool would be a
footgun. Every call site was a reachability check that ignored the return value anyway.

`tests/test_db_connection_lock.py` was replaced by `tests/test_db_connection_pool.py`, which asserts
the invariant that actually matters now (no two concurrent callers ever hold the same connection)
plus the properties the pool needs for that to be worth anything: connections are always returned
even when a query raises mid-transaction, `autocommit` never leaks between callers, and a burst
larger than the pool waits rather than failing.

### Alert AI stage (removed) -- history of a feature that was built, fixed twice, then dropped

This project used to have a second internal AI stage, `alert_ai_worker.py` (`AI_ALERTS_ENABLED`),
alongside the events stage (`ai_worker.py`). **It has since been removed entirely** -- a visit's
"alert" is now its own stored video (`STORE_VIDEO_ALERTS`) plus its individually-analyzed connected
events (each event's own `sightings` row, from the ordinary events stage), not a second
gathered-image VLM call over a separately-analyzed visit-level artifact. The history below is kept
because it explains several real production bugs and a schema-migration precedent this project
still follows, even though the feature itself is gone.

Briefly, in the order they happened:

1. **Single-frame bug**: `profiles.yaml`'s `alert_prompt` was originally written as if it were
   analyzing a 2x2 grid, but the code never actually built one -- every alert-stage VLM call was
   silently analyzing a plain single low-res frame while being told it was looking at 4 frames of
   motion.
2. **Composite-grid fix**: added a genuinely separate stage/queue that built and stored a real
   composite 2x2 grid image plus a matching animated GIF (`visits.crop_image_base64`/
   `preview_gif_base64`, sampling 4 frames proportionally across the visit's own clip) -- the grid
   was what got analyzed, the GIF was a human-preview-only artifact. This design had its own real
   bugs (Frigate's continuous-recording clip endpoint padding an unpredictable amount of extra
   footage onto either edge of a requested window, confirmed across three separate real visits,
   each breaking a different anchor-correction attempt) before being superseded by (3).
3. **Per-event-crop redesign**: replaced the fixed 4-frame composite with several genuinely
   high-resolution crops gathered fresh per visit at analysis time (one representative per distinct
   object type in the visit, plus temporally-spread re-tracks up to a cap), via the same durable,
   event-id-scoped Frigate clip endpoint the events stage's own crop already used
   (`crop.crop_event_high_res`, since folded into `crop.crop_event` -- see "Cropping" below). An
   opt-in filesystem-persistence option (`STORE_ALERT_IMAGES`/`store_alert_images`,
   `alert_images.py`) let a deployment keep these gathered images on disk instead of discarding them
   after the VLM call.
4. **Removed entirely**: once the events stage's own crop became a genuine full-resolution,
   fully-controlled record-stream capture for every event (see "Cropping" below), there was no
   remaining gap the alert stage's separate gather-and-analyze machinery was filling -- a visit's
   video plus its own linked events' individual analyses covers the same ground with one crop path,
   one image-storage flag, and no second VLM call per visit. Removed:
   `alert_ai_worker.py`/`alert_images.py`, `AI_ALERTS_ENABLED`/`STORE_ALERT_IMAGES`/
   `ALERT_AI_MAX_IMAGES`/`ALERT_AI_INITIAL_WAIT_SECONDS`/`ALERT_IMAGES_STORAGE_PATH`,
   `db.claim_alert_ai_batch`/`complete_visit_sighting`/`fail_alert_ai_event`/
   `get_visit_alert_sighting`/`set_visit_alert_image_paths`/`get_visit_alert_image_paths`,
   `alert_provider`/`alert_model`/`alert_chat_path`/`alert_crop_frame_offset_pct` in
   `profiles.yaml`, and the web UI's alert-image gallery/`alert_sighting` preference (the visit
   lightbox's existing "Connected events" strip, already showing every linked raw_event, covers
   what the gallery used to for -- see "Video storage, Telegram notifications, and the web report
   UI" below). Superseded by `raw_events.image_path`/`STORE_EVENT_IMAGES`/`event_images.py` (see
   "Cropping" below) for per-event full-resolution persistence.

**Schema migration note -- now done**: the removal itself deliberately left `visits.alert_ai_status`/
`alert_ai_status_changed_at`/`alert_ai_attempt_count`/`alert_image_paths`, `yard_stats.visit_sightings`
and `idx_visits_alert_ai_status` (plus the step-2 grid/GIF leftovers `visits.crop_image_base64`/
`preview_gif_base64`/`thumb_crop_*` and `idx_visits_thumb_crop_status`) in place, unwritten and
unread, so dropping them could be its own explicitly-confirmed step. That step has since happened:
`schema.sql` now `ALTER TABLE visits DROP COLUMN IF EXISTS ...` for all of them and `DROP TABLE IF
EXISTS visit_sightings` (idempotent, a no-op on every startup after the first), and every code path
that still counted/purged/backfilled them was removed (admin counts, retention's courtesy
`alert_image_paths` file cleanup, the dead `visit_sightings` embedding-backfill loop). Back up with
`backup-postgres-projects.sh` before deploying a pre-drop database onto it -- the data is gone
after. Found while doing it: `_ensure_embedding_dimension`, `get_vector_index_status` and
`reindex_vector_indexes` all covered `visit_sightings` but **not** `visit_summaries` -- so an
`EMBEDDING_DIMENSIONS` change would never have widened `visit_summaries.embedding` (every later
visit-summary embedding insert failing on a dimension mismatch), and its HNSW index was invisible to
the admin dashboard's health/reindex. All three now cover `sightings` + `visit_summaries`.

### Visit summary stage (`visit_summary_worker.py`) -- a synthesized text summary of a whole visit

A third, independent internal AI stage, distinct from both the events stage above and the
now-removed alert stage -- and distinct in kind, not just in scope: the events/alert stages both
analyze **images**; this one analyzes **already-produced text**, the per-event `sightings.
description` rows a visit's own linked events already have. It exists because a visit can group
several distinct events, sometimes of different object types (a car and a person), each already
independently described by the events stage -- there was previously no single synthesized account
of "what happened during this whole visit," only the separate per-event descriptions side by side.

`db.claim_visit_summary_batch` only claims a visit once every `raw_event` it grouped has settled
its own `ai_status` (`done`/`skipped`/`failed` -- i.e. non-terminal states `new`/`processing`/
`retry` block a claim), the same "only claim what the upstream stage already finished" relationship
the video/AI stages already have with the crop stage, one level further downstream. `visit_summary_
worker.build_summary_input` joins every linked sighting's `"{object_label}: {description}"` into one
chronological block of text (via the existing `db.get_sightings_for_visit`, already ordered
`start_ts ASC`) and sends it, plus `profiles.yaml`'s `visit_summary.prompt`, to `ai_worker.
_chat_request` with `images=[]` -- a text-only call. This is the one caller in the project that
exercises `_chat_request`'s empty-images path: `_llama_proxy_chat_request` originally built its
image content block unconditionally (`images[0]`), which would `IndexError` on an empty list, so it
was generalized to skip the image block entirely when `images` is empty (the other two providers'
list-comprehension spread already tolerated this fine). A visit whose linked events produced no
real sighting text at all (e.g. every one ended up `skipped`/`failed` with no actual `sightings`
row) is marked `summary_status='skipped'` immediately -- terminal, same "nothing to do here, ever"
treatment a `has_snapshot=false` row already gets at ingest time -- rather than retried forever.

**A visit is summarized from whatever's available, not held hostage by a permanently-failed
event** -- `failed` counts as "settled" exactly like `done`/`skipped` for
`claim_visit_summary_batch`'s own purposes, so a visit with e.g. 3 done events and 1 permanently
failed one still gets summarized (from the 3 real sightings) rather than waiting forever on the
one that will never produce a sighting. **If that failed event is later requeued (`/admin/queue/
requeue-failed`) and succeeds**, the visit's already-computed summary is now stale -- built from an
incomplete set. `db.complete_sighting` handles this: after marking the event's own `ai_status=
'done'`, in the same transaction, it resets the linked visit's `summary_status` back to `'new'`
(and `summary_attempt_count` to `0`) *whenever that visit's summary is currently in a terminal
state* (`done`/`failed`/`skipped`) -- never while it's still `new`/`retry`/`processing`, which is
already going to (re)compute against whatever's linked once it's next claimed regardless. This
makes the visit summary self-healing across a retry: `visit_summary_worker` picks it back up on
its next poll and recomputes from the now-fuller set (the previously-done sightings plus the
newly-succeeded one), **overriding** the stale result. `complete_visit_summary` does a plain
`INSERT`, never an upsert, so the stale row isn't deleted -- it just stops being the newest one
`get_visit_summary`'s `ORDER BY id DESC LIMIT 1` returns, kept around as history the same way an
old, superseded value would be anywhere else in this project.

**Not per-object-type, deliberately** -- `profiles.yaml`'s `visit_summary:` block is a new top-level
section, sibling to `defaults:`/`object_types:`, not nested under either: a visit isn't tied to one
type, so there's exactly one shared `prompt`/`provider`/`model`/`chat_path` for this stage, not one
per label. `provider`/`model`/`chat_path`/`max_tokens` reuse the *exact* same three-way dispatch
(`llama_proxy`/`openai`/`anthropic`) every other AI call in this project already uses -- "the same
endpoint config every other AI call has" was an explicit requirement, not a new mechanism. Its own
queue-tuning knobs (`parallel_limit`/`stale_minutes`/`max_attempts`/`poll_interval_seconds`/
`max_age_hours`) live inside this same `visit_summary:` block rather than `defaults:`'s
technical-tuning-knobs mechanism (`config.apply_profile_defaults`'s `_PROFILE_DEFAULTS_MAP`) --
that mechanism is a fixed map onto `config.py` module constants, and this stage's tuning has no such
constant to map onto, so keeping it self-contained here means the whole feature is configured in
one place. Every key falls back to the existing `AI_STAGE_*` constants when omitted -- one more
caller of the same family of defaults, not a new set. `main.py` starts the stage's poll thread with
a plain `profile.get("visit_summary", {}).get("enabled")` check (not a `profile_config.py`
resolver, since there's no per-object-type dimension to resolve).

**Storage: a new table, not a revival of the deprecated `visit_sightings`.** `yard_stats.
visit_summaries` (`id`, `visit_id`, `summary`, `created_at`, plus a nullable `embedding vector(N)` +
HNSW index, same templated shape as `sightings`/`visit_sightings`) is a fresh table rather than
reusing `visit_sightings` (marked "removed, kept only for historical data" earlier in this same
session for the now-gone alert stage) -- repurposing it for this new, different-meaning artifact
would contradict that just-written history, and this project's own convention is a dedicated table
per distinct artifact/flow (the same reasoning that originally justified `visit_sightings` as
separate from plain `sightings`). Unlike `sightings`/`visit_sightings`, it has no `object_label`
column at all -- a whole-visit summary isn't tied to one type the way a per-event/per-image analysis
is. `db.complete_visit_summary` mirrors `complete_sighting`'s insert-plus-mark-done-in-one-
transaction shape exactly, just against `visit_summaries`/`visits.summary_status` instead of
`sightings`/`raw_events.ai_status`. New queue-state columns on `visits` (`summary_status`/
`summary_status_changed_at`/`summary_attempt_count`, the same `new -> processing -> retry/failed ->
done`/`skipped` shape every stage uses) were added as plain `ALTER TABLE ... ADD COLUMN IF NOT
EXISTS` statements, **not** inside `CREATE TABLE IF NOT EXISTS` -- learned the hard way earlier this
session (`raw_events.image_path` was briefly added inside that block and silently never reached a
live production database, since `CREATE TABLE IF NOT EXISTS` no-ops against an already-existing
table; see the retention/purge section above for the live incident this caused and how it was
fixed).

**Surfaced on `GET /visits/{visit_id}/sightings`** as one more field, `visit_summary` (`{id,
visit_id, summary}` or `null` until the stage is enabled and has finished, or was skipped) --
alongside the existing `sightings` list, not a new endpoint, matching the "configurable like all
other AI endpoints" framing this feature was requested with. The web UI's Visit lightbox
(`static/app.js`'s `openLightbox`) renders it as its own "Visit summary" block above the per-event
sighting groups, only on the Visits tab (an Events-tab lightbox never has one). **Searchable the
same way every other sighting already is**: `_build_visits_query`'s `q` filter now OR-in's an
`EXISTS` against `visit_summaries.summary ILIKE %s` alongside its existing per-event-sighting
`EXISTS`, so a visit-level summary match surfaces a visit even when no individual linked event's own
description matches. `semantic_search_combined`'s `source in (None, "visits")` branch -- previously
reading from `visit_sightings`/`v.alert_ai_status` (permanently empty/stale now that the alert stage
that wrote them is gone) -- was **repointed** to `visit_summaries`/`v.summary_status`, with
`object_types` filtering changed to an array-overlap against `v.objects` (matching
`_build_visits_query`'s own semantics) since a whole-visit summary has no single type the way the
old per-image alert analysis did. `ai_worker.run_embedding_backfill` gained a third loop
(`visit_summaries_processed`/`visit_summaries_updated`) alongside the existing `sightings`/
`visit_sightings` ones -- the `visit_sightings` loop itself is left in place as harmless dead code,
same "deprecated, not removed" stance the rest of that table's plumbing already takes.

### Scheduled Telegram reports (`scheduled_reports.py`) -- per-camera summaries on a schedule

A fourth LLM caller, text-only like the visit summary stage: for each configured time window
(e.g. night 21:00-07:00 sent at 07:30, day 07:00-21:00 sent at 21:30) it builds a plain-text log
for one camera -- per-type `raw_events` counts plus every AI-described sighting in the window,
chronological, in local time (`db.get_report_activity`, half-open `[start, end)` on `start_ts` so
back-to-back windows never double-count) -- and asks the LLM for a short summary that calls out
anything unusual, then sends it with `telegram.send_text` (HTML-escaped, truncated to Telegram's
4096 chars). Not gated by `TELEGRAM_*_MODE` -- a report only exists if configured on purpose.

**Configured per object type, like every other per-type setting** -- deliberately, per explicit
request: `report_schedules` (a list of up to `config.REPORT_MAX_SCHEDULES` = 5 `{name, start, end,
send_at}` entries, optional `title`/`per_camera`/`cameras`/`send_when_empty`) and `report_prompt`
resolve through `profile_config.py`'s usual two tiers (`object_types.<label>`, then `defaults:`;
hardcoded fallback: no schedules, `config.REPORT_DEFAULT_PROMPT`). `build_report_groups` turns that
into report *groups*: every type whose resolved (schedules, prompt) equals the `defaults:` tier's
joins the `"all"` group, expressed as an **exclude**-list of the types that differ -- the same
include-or-exclude reasoning as `store_video_events_claim_filter`, so a label `profiles.yaml` never
mentions is still reported; types with their own config are grouped with any other type that
resolves identically (e.g. `car`/`truck` sharing a YAML anchor -> group `"car+truck"`), as an
include-list. `report_schedules: []` on a type opts it out (a group with no schedules is dropped).
Only the engine is a top-level block: `reports:` (`enabled`, `timezone` -- IANA, default `$TZ` then
UTC; `tzdata` is in requirements.txt since the slim image ships no zoneinfo -- the same
`provider`/`chat_path`/`model`/`max_tokens` dispatch as `visit_summary`, plus `max_attempts`,
`max_delay_minutes`, `max_input_lines`, `poll_interval_seconds`, `stale_minutes`).

**Scheduling is stateless except for `yard_stats.scheduled_reports`.** Each tick (60s),
`resolve_window` computes per schedule the most recent `send_at` <= now (local wall-clock, so DST
shifts a window's length, never its local times) and the most recent `[start, end)` span that
ended at or before it (`start == end` = 24h). If that send moment is within `max_delay_minutes`,
each camera's report is claimed via `db.claim_scheduled_report` -- an `INSERT ... ON CONFLICT` on
the table's UNIQUE `(group_key, schedule_name, camera, window_start)` that only returns a row for a
brand-new window, a `retry`, or a `processing` row stale for `stale_minutes`. That single statement
is the whole exactly-once mechanism (restarts, overlapping ticks) and the catch-up mechanism (a
container down at `send_at` still sends on startup, within the delay) -- no separate reap step.
The generated text is saved before sending (`set_scheduled_report_text`), so a Telegram failure
retries only the send, never the LLM call. A window with no events at all is marked `skipped`
without an LLM call unless the schedule sets `send_when_empty`. Over `max_input_lines` sightings are
sampled evenly across the window rather than truncated, so a busy evening can't hide the night.
Rows follow `RETENTION_MONTHS` (`run_retention_cleanup`).

`GET /reports/scheduled` returns the resolved groups/schedules (last window, next send) plus recent
rows; `POST /reports/scheduled/preview?camera=&group=&schedule=|hours=&send=` generates a report on
demand -- a schedule's most recent window, or the last N hours (default 24, camera `*` = all) --
never recorded, so it can't suppress the real send. Works with no schedules/`enabled: false` too
(an implicit "all" group with the `defaults:` prompt). Backs the admin dashboard's **AI report**
card (time-frame -- including a custom From/To range, `start`/`end`, max 31 days --
camera/group selectors, "Also send to Telegram", inline result). `GET /reports/scheduled/history`
(`month=YYYY-MM`, camera/group/schedule/status filters, `limit`/`offset`, returns `total`) backs the
paged **Report history** card. The admin page itself is split into Overview / Queue / Maintenance /
Reports tabs (URL hash); the Reports tab only loads its data while open. Overview is read-only (a
status strip per subsystem, volume KPIs, one stacked status bar per pipeline stage, effective
feature flags, Frigate stats, per-type/per-camera breakdowns, storage). Every action lives
elsewhere: Requeue / give-up-on-failures per stage (now including `visits`/`summary`) and the
search-index backfill/reindex on **Queue**; the embedding-backend check and profiles.yaml
validation as "System checks" on **Maintenance**, above retention purge and event deletion.

### Hourly digests (`hourly_summaries.py`) -- what scheduled reports are written from

Sending every raw sighting of a report window to the model didn't scale. Production data from a
camera overlooking a parking area made this concrete: in 24 hours it had 76 car sightings, mostly
the same few parked cars re-detected for hours. Every description also re-described the
neighbouring cars, and the plate OCR differed each time ("24-D 5831" / "240 SRB" / "240 583").
Embedding similarity of consecutive sightings removed almost nothing (76 -> 73 at cosine distance
0.10), because the wording varies too. A 9B local model at ~6 tok/s then had to chew through
10k+ token prompts.

So, while reports are enabled (`hourly_enabled`: `reports.enabled` and `reports.hourly_summaries`
not false), a fifth text-only LLM caller writes one digest per **(camera, object type, UTC hour)**
into `yard_stats.hourly_summaries`. Scheduled and on-demand reports read the digests.

- **Claiming.** `db.get_hourly_candidates` and `db.claim_hourly_summary` decide what to digest,
  stateless apart from the table. A bucket (`_HOUR_BUCKETS_SQL`: raw_events grouped by camera,
  objects and UTC hour, with sighting and pending-AI counts) becomes a candidate when it has no
  row, a `retry` older than 5 min, a stale `processing` row, or a done/skipped row whose
  `sighting_count` is lower than the bucket's current count. The last case is the self-healing
  path for late AI analyses: no hook in `complete_sighting` is needed, unlike the visit summary
  stage. The claim is the same `INSERT ... ON CONFLICT DO UPDATE WHERE` exactly-once shape as
  `claim_scheduled_report`.
- **Timing.** A bucket is held back while any of its events of an AI-enabled type are still
  new/processing/retry, until `hourly_max_wait_minutes` past the hour's end. Types without AI
  never count as pending; otherwise their eternally-`new` rows would hold every hour. Hours are
  only claimed once they end `hourly_settle_minutes` ago, within `hourly_backfill_hours`, newest
  first.
- **Digest input and storage.** The input gives each sighting's duration (parked vs. drive-by)
  and the previous hour's digest as context. The prompt is per type (`report_hourly_prompt`,
  `profile_config.report_hourly_prompt`, fallback `config.REPORT_HOURLY_DEFAULT_PROMPT`). An hour
  with events but no AI text is stored `skipped`, with counts.
- **Which types.** `reported_type_filter` covers every type any report group covers. "All except
  the opted-out types" keeps unmentioned labels in, the same include/exclude reasoning as
  `store_video_events_claim_filter`. With no groups at all (on-demand only), every type is
  digested.
- **Reports.** `scheduled_reports.generate_report_text(..., source="hourly"|"raw")` reads finished
  digests for hours lying **entirely** inside the window (`get_hourly_summaries_for_window`).
  `uncovered_sightings` keeps raw lines only for hours without one, which includes partial edge
  hours of a window that isn't hour-aligned. Before claiming a not-yet-claimed window,
  `_waiting_for_digests` holds the report back while `count_missing_hourly` > 0, for up to
  `wait_for_hourly_minutes` after `send_at`. The report records `scheduled_reports.input_info`
  (what it was built from). `source=raw` on the preview endpoint, and the admin card's "Raw
  events", is the explicit exception.
- **Admin and API.** `GET /reports/hourly` returns `hourly_summaries.coverage`: per-cell display
  states plus totals. With `view=day|week|month&date=` it covers one calendar period in the
  reports timezone (`period_window`, Monday-start weeks), with `prev`/`next` dates for paging back
  to the retention limit; `view=month` rolls hours up per local day (`day_cells`, coloured by
  progress, failures flagged as `has_failed` instead of turning a mostly-good day red). The
  **Hourly digests** card renders it as a camera·type × hour (or × day) grid
  (`hourlyRows`, cells keyed by epoch ms, since the API's and psycopg2's ISO offsets can differ).
  Clicking a cell loads `GET /reports/hourly/{id}`; **Regenerate** calls
  `POST .../regenerate` (status `retry` with a back-dated `status_changed_at`, so the 5-minute
  retry wait doesn't apply).
- **Retention.** Rows follow `RETENTION_MONTHS`.

The LLM endpoint is the `reports:` block's. Every llama_proxy call now sends `max_tokens` (default
1024; digests use `hourly_max_tokens`, 400) and `chat_template_kwargs: {enable_thinking: false}`,
unless a stage sets `enable_thinking: true`. This was found live: Qwen3.5 with thinking on,
temperature 0 and llama.cpp's unlimited default looped for 8k+ tokens on one request. The server
effectively runs one request at a time, so it stalled every other stage.

### Cloud VLM providers (OpenAI / Claude) as an alternative to `llama_slot_proxy`

`ai_worker.py` originally spoke exactly one wire shape for its chat call -- `llama_slot_proxy`'s
OpenAI-compatible chat-completions API, model selection entirely via `chat_path` (one URL path
segment per slot), no `model` field in the body at all. That single-provider assumption was lifted
into a **per-object-type provider dispatch**: `ai_worker._chat_request(type_config, prompt, images,
timeout)` (`images: list[str]` -- widened from a single image back when the now-removed alert
stage needed to send several high-res crops in one call; the events stage always passes a
one-element list, the visit-summary stage always passes an empty one -- see "Visit summary stage"
below) reads `type_config["provider"]` (`profiles.yaml`, same tier the always-per-type
`chat_path`/`event_prompt`/`timeout_seconds` already live at -- **not** `profile_config.py`'s
two-tier `defaults:`-then-hardcoded-fallback resolver, since there's no sensible profile-wide
default for "which cloud account" the way there is for e.g. `ai_image_max_dimension`) and
dispatches to one of three private request builders:
`_llama_proxy_chat_request` (today's original behavior, unchanged for the single-image case, and
still the default when `provider` is omitted entirely -- an existing deployment's `profiles.yaml`
needs no edit), `_openai_chat_request`, or `_anthropic_chat_request`. OpenAI/Anthropic build one
image content block per entry in `images`, so a multi-image call is native to those two providers
(unexercised today now that every caller only ever sends one image); `_llama_proxy_chat_request`
only ever sends `images[0]`, logging a warning once (`_warned_llama_proxy_multi_image`) if handed
more than one -- multi-image support on a self-hosted backend is unverified, so this is a graceful
degradation rather than an error.

OpenAI's Chat Completions API is close enough to `llama_slot_proxy`'s own (deliberately
OpenAI-compatible) shape that `_openai_chat_request` reuses the identical message/content-block
structure (`image_url` with a `data:image/jpeg;base64,...` URI) -- the only real differences are
the base URL/auth (`OPENAI_BASE_URL`/`OPENAI_API_KEY`, `Authorization: Bearer` header) and that
OpenAI selects the model via a `"model"` body field (`type_config["model"]`) rather than the URL
path, since OpenAI has no per-model URL convention the way a self-hosted multi-slot proxy does.
Claude's Messages API is a genuinely different shape, not just a different host:
`_anthropic_chat_request` posts to `{ANTHROPIC_BASE_URL}/v1/messages` with `x-api-key`/
`anthropic-version` headers (not `Authorization: Bearer`), an image `source` block instead of a
data-URI `image_url` (`{"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
"data": ...}}`), and a required top-level `max_tokens` -- unlike the other two providers, Claude's
API has no server-side default and 400s without it. `max_tokens` follows the identical two-tier
shape `timeout_seconds` already established (`type_config.get("max_tokens",
config.AI_STAGE_DEFAULT_MAX_TOKENS)`, default `1024`), for the same reason: a type-appropriate
value (a one-sentence person description needs far fewer output tokens than a detailed vehicle
plate/make/model/features answer), not a single global constant with no per-type escape hatch.

Response parsing has the identical branch point, in reverse: `ai_worker._extract_response_text
(response, type_config)` reads `content[0]["text"]` for `provider: anthropic`, else falls through
to the original `choices[0]["message"]["content"]` shape both `llama_proxy` and `openai` share.
`type_config` is optional (defaults treat a missing/`None` config as the original shape) so every
pre-existing caller/test that only ever dealt with the OpenAI-compatible response continues to
work with no signature change forced on it -- `parse_sighting_response` grew an optional third
`type_config` parameter for exactly this reason, threaded through from `process_claimed_event`,
which already had the row's `type_config` in scope. No JSON parsing was added -- this is strictly
"which response envelope holds the text," not a return to the structured-response world this
project deliberately left behind (see "Universal sightings" above); the extracted string still
becomes `sightings.description` verbatim regardless of which provider produced it.

**Embeddings are a separate axis, deliberately not folded into the same per-type `provider`
key.** Claude has no embeddings endpoint at all, so a type routed to `provider: anthropic` for its
chat/description call still needs semantic search's embedding step pointed somewhere else --
`config.EMBEDDING_PROVIDER` (`llama_proxy` default, or `openai`) is a **global** `.env` setting,
not a `profiles.yaml` per-type one, read by a new shared `ai_worker._embed_request(text, timeout)`
helper that both `_embed_text` (the AI-stage's own post-chat embed step) and `embed_query_text`
(the web UI Search tab's query-embed path) now call instead of building the `requests.post` call
inline themselves. `OPENAI_EMBED_MODEL` (default `text-embedding-3-small`, 1536 dimensions) only
matters when `EMBEDDING_PROVIDER=openai`; switching providers still means updating
`EMBEDDING_DIMENSIONS` and re-running `POST /embeddings/backfill?confirm=true` for the same reason
switching local embedding models already required one (an incomparable vector space regardless of
dimension) -- this migration cost is unchanged by this feature, not new.

This is opt-in and additive in every direction: a deployment that never sets `provider` in
`profiles.yaml`, never sets `EMBEDDING_PROVIDER`, and never sets `OPENAI_API_KEY`/
`ANTHROPIC_API_KEY` behaves byte-for-byte identically to before this existed (confirmed by the
full existing test suite passing unmodified). See `frigate/profiles.yaml.example`'s `car` entry
and `frigate/.env.example` for the exact keys, and `docs/configuration.md`'s "Hosted VLM providers"
section for the operational/cost/privacy tradeoffs and which provider tends to suit which kind of
description task.

### Profile validation (`profile_validator.py`)

`main.py` loads `profiles.yaml` through `profile_validator.load_profile` **before**
`db.ensure_schema()`. A file that can't be used at all (unreadable, invalid YAML, or a non-mapping
top level) raises `ProfileError`, which `main.py` logs as one readable message and exits 1 on. The
message gives the file, line and column, the surrounding lines with a caret, and an indentation
hint (the usual cause: a key one space off from its sibling, or a TAB). Everything else (unknown
keys with a `difflib` "did you mean", misplaced keys, bad bool/number/mode/provider values, report
schedule shape/times, timezone) is reported with its line number (via `yaml.compose` node marks)
and only *logged*, since each already has a runtime fallback. The known-key sets live at the top of
`profile_validator.py`; **add a new `profiles.yaml` key there too**, or every deployment that sets
it gets an "unknown key" warning (`tests/test_profile_validator.py` asserts that the shipped
`profiles.yaml`/`profiles.yaml.example` produce zero warnings, which catches this).
`ai_worker.load_profile` delegates to it. `GET /admin/profile/validate` (the admin Health card's
**Validate** button) re-reads the bind-mounted file, so an edit can be checked before a restart,
and reports `restart_needed` when the file on disk differs from what was loaded. The CLI form is
`python profile_validator.py [path]`.

**Profile tab (`profile_store.py`)**: the admin page's fifth tab edits the file itself.
`GET /admin/profile` (text, sha256, `writable`, `restart_needed`), `POST /admin/profile/validate`
(live check of unsaved text; `fatal` = the service couldn't start with it), `PUT /admin/profile`
(422 when fatal, or when there are errors without `allow_errors`; 409 when the file's sha256 no
longer matches `base_sha256`, i.e. it was edited on disk meanwhile; 403 on a read-only mount),
`POST /admin/restart`, and `GET /admin/profile/versions[/{id}]`. The previous content goes to
`yard_stats.profile_versions` (newest 50, consecutive duplicates skipped) before each save. The
file is rewritten **in place** (`open("w")`), never temp-file-plus-rename: a single-file bind mount
can't be renamed over (EBUSY), and a rename would detach the container from the host file.
Restart = SIGTERM to the process after the response; `main.py` then exits 3 so Docker restarts it
under any restart policy. The compose mount is writable for this (it used to be `:ro`).

### Per-object-type overrides (`profile_config.py`)

A number of settings live entirely in `profiles.yaml`, not `.env` -- deliberately: these are all
settings you'd realistically want different per Frigate object type, so this file (not a split
between `.env` and here) is the one place to configure them. These settings were originally plain
env vars, then grew a per-type-override capability on top while keeping the env var as the global
default; that middle stage is gone now -- the env vars themselves were removed from `config.py`,
`docker-compose.yml`, and `.env.example` entirely, since keeping the same setting configurable in
two different files was confusing without adding real flexibility (a `profiles.yaml`-only
`defaults:` section already covers "set it globally" just as well as an env var did). Two tiers,
checked in order: a type's own `object_types.<label>` entry (highest), then a profile-wide
`defaults` section (a common value applied to every type that doesn't set its own -- for "change
this everywhere except one or two exceptions"). If neither tier sets a given key, resolution falls
through to a plain Python constant in `config.py` -- a hardcoded last-resort default matching this
project's original behavior, **not** a third configurable tier: nothing backs it with an env var
any more, so changing it means editing `config.py` and building a new image, the same as changing
any other hardcoded literal in this codebase would. Every resolver lives in `profile_config.py` --
a small, pure (no I/O, no caching) module built around one shared `_resolve(profile, object_label,
key, hardcoded_default)` helper that walks the two tiers.

Two families of overridable settings:

- **Plain per-row settings**, resolved fresh for whatever row is currently being processed:
  `telegram_events_mode`, `telegram_alerts_mode`, `ai_events_stage_enabled`, `ai_image_max_dimension`,
  `store_event_images`, and `min_event_duration_seconds` (resolved in `mqtt_ingest.py` before a
  row exists at all -- see "Cropping"/ingest-time-filtering above for the full mechanics). None of
  these have any claim-time/thread implications --
  `crop_worker.py` already processes every object type regardless, so resolving per-row is enough.
  (`crop_disabled`/`crop_frame_offset_pct`/`crop_padding_pct` used to live in this same family too,
  accepted as optional overrides on `crop.py`'s `crop_event`/`crop_and_scale` -- removed entirely,
  along with `crop_and_scale`/`_build_vf_filter`/`compute_full_res_box`/
  `compute_frame_offset_seconds` themselves, once `crop_event` switched to using Frigate's own
  snapshot exclusively; see "Cropping" below.)
- **`store_video_events` / `store_video_alerts`** (the latter renamed from `store_video_alerts` -- "alerts"
  was a holdover name from the removed alert AI stage; this flag has always gated per-VISIT video
  storage) -- these gate a whole poll thread (`main.py`, via
  `profile_config.any_store_video_events_enabled`/`any_store_video_alerts_enabled`, same "per-type
  override can start it even when the global default is off" precedent the AI-stage flag already
  established) *and* narrow which rows their claim function is even allowed to look at
  (`claim_video_batch`/`claim_visit_video_batch`, each taking optional
  `object_types`/`exclude_object_types` params). Unlike the AI-stage flag (which only ever applies
  to types with a `profiles.yaml` prompt entry in the first place), these two apply to *any*
  Frigate label by default -- so their resolvers (`profile_config.store_video_events_claim_filter`/etc.)
  deliberately return an **include-or-exclude split**, never a plain include-list checked against
  every "known" label: if the effective base (the `defaults` section, else `config.py`'s hardcoded
  fallback) is enabled, only the explicit per-type opt-outs need excluding (or `(None, None)`, i.e.
  no filter at all, exactly the unfiltered query this project ran before per-type overrides
  existed); if the base is disabled, only the explicit per-type opt-ins are eligible. This avoids a
  real regression an include-list approach would have introduced: `OBJECT_TYPES` (the env var
  powering the web UI's Type dropdown) has always been cosmetic-only, never a pipeline allow-list,
  so filtering against it as a completeness enumeration would have silently stopped storing video
  for any real Frigate label that was never added to it. `claim_visit_video_batch` applies this
  filter via a `LATERAL`-joined representative event, not `visits.objects`, for the same
  multi-type-per-visit reason described elsewhere in this doc.

`main.py` loads `profiles.yaml` once at startup and threads that same dict down to every worker
that needs it (`crop_worker`/`video_worker`/`mqtt_ingest`/`alert_video_worker`/`ai_worker`) rather
than each thread re-reading the file independently. `ai_worker.run_once` filters which types
actually get claimed via `profile_config.ai_events_stage_enabled` per label, so a type that doesn't
want this stage never gets claimed even while the thread itself is running for other types;
`video_worker.run_once`/`alert_video_worker.run_once` do the analogous thing via their own
`*_claim_filter` functions, additionally skipping the claim call entirely (rather than calling it
with an always-empty filter) whenever nothing at all is enabled.

Telegram's four send functions (`telegram.send_photo`/`send_video`/`send_visit_summary`/
`send_visit_video`) each gained an optional `mode: str | None = None` parameter -- when a caller
passes an already-resolved mode (`profile_config.telegram_events_mode`/`telegram_alerts_mode`),
that wins; omitted (`None`), the function falls back to the matching global `config.
TELEGRAM_EVENTS_MODE`/`TELEGRAM_ALERTS_MODE` exactly as before this existed. `crop_worker.py`/
`video_worker.py` resolve against the claimed row's own `objects` label directly. The alerts-flow
callers (`mqtt_ingest.py`'s immediate summary, sent right after `record_visit` succeeds, and
`alert_video_worker.py`'s video reply) all resolve against the visit's own **representative**
event's `objects` (`db.get_representative_event_for_visit`), not `visits.objects` -- the same
single-type-per-visit convention `claim_visit_video_batch` already uses, since a visit can span
multiple distinct object types (`visits.objects` is comma-joined) but there's still exactly one
representative event whose type the notification is resolved against.
`mqtt_ingest.py` stores the loaded profile in a module-level `_profile` (set once by
`start(profile)`) rather than threading it through every MQTT callback argument, since paho-mqtt's
`on_message` signature is fixed and leaves no room for an extra parameter.

**A second, unrelated category also lives in `defaults:` now**: plain technical tuning knobs with
no per-object-type meaning at all -- `parallel_limit`/`stale_minutes`/`max_attempts`/
`crop_initial_wait_seconds`/`max_crop_dimension`/`thumbnail_max_dimension`/`poll_interval_seconds`,
`retention_months`/`retention_check_interval_seconds`, the `video_*`/`ai_stage_*`/`alert_ai_*`
queue-tuning equivalents, and `ai_stage_default_timeout_seconds`/
`ai_stage_embed_timeout_seconds` (see `config.py`'s own comment for the exact list and each one's
hardcoded fallback). These were plain env vars with no override capability at all until now; there
was never a reason to make them *per-object-type* resolvable (there's no "`PARALLEL_LIMIT` for cars
only"), but the user still wanted `.env` reserved for genuinely external facts (connection info,
paths, tokens, URLs) and everything else centralized in `profiles.yaml`. Rather than inventing a
second top-level YAML section for "global-only technical settings" alongside `defaults:` (which
already means "the global tier" from the per-object-type reader's perspective), these reuse the
exact same `defaults:` section -- just resolved differently under the hood:
`config.apply_profile_defaults(profile)` (a new `config.py` function, driven by a
`_PROFILE_DEFAULTS_MAP` of `{CONSTANT_NAME: "profiles.yaml key"}` pairs) overwrites the
corresponding module-level constants **once**, called from `main.py` right after `profile` is
loaded and before any worker thread starts -- not a per-call resolution like
`profile_config.py`'s functions, since these settings can't vary by row/type anyway. This works
because every reader of these constants elsewhere in the codebase (`crop_worker.py`, `db.py`,
`retention.py`, `video.py`, `ai_worker.py`, etc.) does a plain `config.SOME_SETTING` module-attribute
access rather than `from config import SOME_SETTING` (confirmed via grep -- the latter would freeze
a stale copy at import time and silently ignore the override), so overwriting the attribute once at
startup is sufficient for the new value to reach every caller with no signature threading needed
anywhere. `EMBEDDING_DIMENSIONS` deliberately stays a plain env var and was not swept into this
migration -- `db.ensure_schema()` reads it *before* `profiles.yaml` is even loaded in `main.py` and
changing it has real DB-migration implications (a backfill). (`RECORD_WIDTH`/`RECORD_HEIGHT` used
to be a similar camera-hardware-describing env var pair here too -- removed entirely, not migrated,
once their only reader -- the record-stream bounding-box scaling math `crop_event` used before
switching to Frigate's own snapshot exclusively -- was itself removed; see "Cropping" below.)

**Migrating from the env-var era**: an existing deployment with, say, `STORE_VIDEO_EVENTS=true` in `.env`
needs that moved into `profiles.yaml`'s `defaults:` section (`defaults: {store_video_events: true, ...}`)
to keep behaving identically after upgrading -- the env var is silently ignored once this ships
(`docker-compose.yml` no longer even passes it through), not an error, so double-check
`profiles.yaml` actually has the equivalent `defaults:` entries before/immediately after upgrading
rather than assuming the old `.env` values still apply. Same applies to any of the technical tuning
knobs above that were previously set to a non-default value in `.env`.

**Bug found and fixed while migrating `store_video_events`/`store_video_alerts` off their env vars**:
`db.insert_raw_event`/`db.record_visit` (which decide a freshly-ingested row's *initial*
`video_status` -- `'new'` vs `'skipped'`, see the queue-state-machine section above) were still
reading the bare `config.STORE_VIDEO_EVENTS`/`config.STORE_VIDEO_ALERTS` constants directly, never
resolving through `profile_config.py`. This gap existed from the very first per-object-type-
overrides round (these settings only ever affected which *worker thread* started and which rows a
*claim* function could see, never the ingest-time initial value) but stayed invisible as long as a
matching env var kept the global constant in sync with what a deployment actually wanted. Once the
env var was removed entirely (this round), the constant became a permanently-hardcoded `False`
with no way to override it at ingest time at all -- confirmed live in production: `profiles.yaml`'s
`defaults: {store_video_alerts: true}` correctly started the matching worker thread and correctly
scoped its claim query, but every new visit still got `video_status='skipped'` at insert time
regardless, so the worker never had anything to claim. Fixed by adding plain per-label resolvers
(`profile_config.store_video_events_enabled`/`store_video_alerts_enabled`) and threading `profile` into
`insert_raw_event`/`record_visit` (both optional params, defaulting to `None` for backward
compatibility). `record_visit` resolves the visit's representative object type via a new
`_get_representative_object_label_for_det_ids` helper -- the usual `get_representative_event_for_
visit` can't be used yet at this point, since the visit row (and its `raw_events.visit_id` link)
doesn't exist until later in the same function; this queries by `det_id` instead, same
`ORDER BY start_ts ASC, id ASC LIMIT 1` convention. (This bug predates, and is unrelated to, the
now-removed visit-preview grid/thumb-crop stage -- see "Alert AI stage" above -- which used to have
its own analogous per-type resolver and a Telegram-summary-deferral mechanism, both deleted along
with that feature; `mqtt_ingest.py`'s visit summary is sent immediately now, with no deferral of
any kind.)

### Video storage, Telegram notifications, and the web report UI

`STORE_VIDEO_EVENTS=true` turns on the third queue stage (`video_status`) and its poll loop thread
(`video_worker.py`/`video.py`). Frigate is often still finalizing the recording segment when the
`end` event fires, so a fresh row only becomes claimable `VIDEO_INITIAL_WAIT_SECONDS` after its crop
finished (and only once the clip's post-padding tail has actually been recorded) -- see "Readiness
waits are claim-time gates" below; the clip is fetched from Frigate's own
`/api/{camera}/start/{start_ts-pre}/end/{end_ts+post}/clip.mp4` endpoint (not the event-id endpoint
`crop.py` uses; `pre`/`post` are `video_pre_padding_seconds`/`video_post_padding_seconds`,
per-object-type resolvable via `profile_config.py`, hardcoded fallback 5s each -- the same window
governs event and visit clips, stored and Telegram-sent alike, visits resolving against their
representative event's type), and a response at/below `VIDEO_MIN_VALID_BYTES` is treated as Frigate's
not-ready-yet placeholder rather than a real clip, retried up to `VIDEO_MAX_ATTEMPTS` times. Only
the resulting filesystem path (`VIDEO_STORAGE_PATH/{camera}/{YYYY}/{MM}/{DD}/{object_type}-
{event_id}-{start_ts_epoch}-{start_ts_iso}.mp4` -- epoch for a stable/sortable key, an ISO-ish UTC
timestamp alongside it since the epoch alone isn't recognizable at a glance in a directory
listing) is stored in Postgres (`video_path`) -- the file itself lives on disk only. The
camera-first directory (`video.store_clip`/`store_visit_clip`, `row.get("camera")`/
`visit.get("cameras")`, falling back to `"unknown"` if somehow absent) lets disk usage/backup/
retention be reasoned about per-camera directly on the filesystem, the same thing that motivated
the admin dashboard's "By camera" disk-usage breakdown (`admin.dir_size_by_camera`, see "Admin
dashboard" below) -- it only works because the camera is now the top-level directory, not
something to parse out of a filename. This is the layout for newly-stored files only: a clip
stored before this existed sits directly under a `{YYYY}/{MM}/{DD}` folder with no camera
directory above it, and nothing migrates existing files into the new layout automatically (the
value stored in `raw_events.video_path`/`visits.video_path` is always whatever `store_clip`/
`store_visit_clip` actually returned, so an old row's path stays correct regardless). The
`{YYYY}/{MM}/{DD}` folder itself is keyed on the *event's* `start_ts`, not on when the file was actually written -- under a
backlog, a folder for a day that's already passed can still gain new files today if that backlog
hasn't been swept up yet (`claim_video_batch` claims newest-first, see above, so this is now the
exception once fresh events are caught up, not the default state it was before that change). The
worker is also single-threaded, one clip at a time regardless of `VIDEO_PARALLEL_LIMIT` -- that
only lets it claim/burn through a bigger batch per poll tick without the inter-item poll-sleep,
not true concurrent downloads. `VIDEO_MAX_AGE_HOURS`, if set, goes further than newest-first
ordering alone: same throughput safety valve as the AI queue's `max_age_hours` (see above) --
past the cutoff a row just stays `video_status='new'`/`'retry'` rather than spending an attempt
on a clip that's very likely already rolled off Frigate's continuous-recording buffer (confirmed
in production: a clip was already gone `"No recordings found for the specified time range"` only
~36 minutes after the event -- a much shorter retention window than the event-scoped clip
`crop.py` reads from, which persisted for over an hour in the same test). This whole stage ports
the behavioral spec proved out by the `FrigateRetry.json` n8n workflow it replaces, straight into
Python rather than adding new n8n nodes.

**Sending a clip to Telegram doesn't require storing it.** Storage (`store_video_events`/
`store_video_alerts`) and Telegram delivery (`telegram_events_mode`/`telegram_alerts_mode` set to
`video`/`all`) are independent axes, not "Telegram needs storage on first" -- `video.download_clip`
already returns the full clip as `bytes` in memory before `video.store_clip`/`store_visit_clip`
ever touches disk, so `telegram.send_video`/`send_visit_video` take that same in-memory buffer
directly (`requests`' `files=` accepts a bytes object exactly like a file handle) rather than a
`video_path` to read back from -- there's no temp file involved even when nothing is persisted.
`profile_config.video_events_needed`/`video_alerts_needed` (plain per-row, used for the *initial*
`video_status` at ingest -- `db.insert_raw_event`/`record_visit`) and their own
`video_events_claim_filter`/`video_alerts_claim_filter`/`any_video_events_worker_needed`/
`any_video_alerts_worker_needed` siblings (claim-time filtering and thread-start gating) all
resolve "storage OR Telegram wants a video" as a genuine per-type union of two independently-
resolved settings -- this can't be expressed by the plain single-key `_claim_filter` helper every
other setting here uses (a type could have storage off but Telegram video on, or vice versa, so
each type's own combined value has to be computed and compared against the combined global base,
not derived from either setting's own claim filter alone). `video_worker.process_claimed_event`/
`alert_video_worker.process_claimed_visit` branch on `store_video_events_enabled`/
`store_video_alerts_enabled` (the plain, storage-only resolver) once per claimed row: if storage is
on, behavior is unchanged from before this existed (store, mark `done` with the real path, then a
best-effort Telegram send whose own failure is logged only, since storage already succeeded); if
storage is off, the row was only ever claimed because Telegram wants a video for that type, so the
send's own success/failure directly becomes the outcome (`video_status='done'`/`video_path=NULL`
on success; a failed send goes through the exact same retry-or-fail-with-cap path a download
failure already does, since there's nothing else to call "complete").

The per-event Telegram photo (`crop_worker.py`'s photo-first notification, right after crop) sends
`full_res_image_base64` -- Frigate's own unmodified snapshot -- not the downscaled
`crop_image_base64` stored in Postgres for AI analysis. Both are already sitting in memory from the
same `crop.crop_event` call regardless of `STORE_EVENT_IMAGES` (that flag only controls whether the
full-res bytes are *persisted to disk*, not whether they're computed at all), so there's no extra
cost to sending the better one to Telegram.

`TELEGRAM_EVENTS_MODE` turns on fire-and-forget notifications (`telegram.py`) -- a mode, not a
bool: `none` (off, the default), `image` (photo only, right after crop -- regardless of
`STORE_VIDEO_EVENTS`, photo-only is a valid steady state), `video` (the clip only, once stored, sent
standalone rather than threaded onto a photo that was never sent), or `all` (both -- the video
sent as a reply to the earlier photo, `telegram_photo_message_id` persisted on the row so the
reply-threading survives a service restart, a durable version of the `FrigateRetry.json`
workflow's in-memory `pendingReplies` map). `image` and `video` are independent halves, not a
ladder -- `video` does not imply `image` is also sent, only `all` sends both. Both directions are
wrapped so a Telegram failure (bad token, rate limit, network blip) can never take down the crop
or video poll loop.

`STORE_VIDEO_ALERTS=true` turns on a fourth, independent video queue -- same `new` -> `processing`
-> `retry`/`failed` -> `done`/`skipped` shape, but on `visits` instead of `raw_events`
(`alert_video_worker.py`, its own poll thread, only started when the flag is on). One clip per
visit's whole `start_ts`->`end_ts` span (not per det_id) is fetched from the same Frigate
continuous-recording endpoint `video.py` already uses for the events flow, via a small adapter
dict (`{start_ts, end_ts, camera: visit["cameras"], det_id: "visit-{id}"}`) so `download_clip`/
`build_clip_url` need no changes -- and stored under `VIDEO_STORAGE_PATH_ALERTS` (its own mount
point/bind mount, `VIDEO_STORAGE_ALERTS_HOST_PATH` on the host side -- a genuinely separate
storage location from `VIDEO_STORAGE_PATH`/`VIDEO_STORAGE_EVENTS_PATH`, not a subfolder of it, so
the two flows' disk usage can be measured/managed independently) with a `visit-` filename prefix
(`video.store_visit_clip`) so it's never confused with a per-event clip that happens to share the
same numeric id (visit ids and raw_event ids are independent sequences). Shares
`VIDEO_PARALLEL_LIMIT`/`VIDEO_INITIAL_WAIT_SECONDS`/`VIDEO_MIN_VALID_BYTES`/`VIDEO_MAX_ATTEMPTS`/
`VIDEO_RETRY_WAIT_SECONDS`/`VIDEO_MAX_AGE_HOURS` with the events flow (mechanically identical
download/validation logic) -- only the on/off switch, storage location, and poll thread are
separate, so the two flows can be A/B'd without doubling every tuning knob. Retention cleanup
(`run_retention_cleanup`/`purge_older_than`) collects and deletes `visits.video_path` files the
same way it already did for `raw_events.video_path`, so a visit-level clip doesn't outlive its
retention window as an orphaned file once its DB row is swept.

`TELEGRAM_ALERTS_MODE` turns on a separate notification path for the alerts/visits flow -- same
`none`/`image`/`video`/`all` shape as `TELEGRAM_EVENTS_MODE` above, just against `visits` instead
of `raw_events`. `image` sends one summary message per visit (`telegram.send_visit_summary`),
fired once from `mqtt_ingest._handle_review_message` right after `db.record_visit` succeeds (not
from a poll loop) -- uses the visit's representative event's `crop_image_base64` as a photo if the
crop stage has already finished it by the time the review closes, falls back to a text-only
`sendMessage` otherwise, since crop timing isn't guaranteed to have caught up yet. `video` sends
the visit's own stored clip (see `STORE_VIDEO_ALERTS` below) as a reply to that summary once
downloaded; `all` sends both, `none` neither. Independent of `TELEGRAM_EVENTS_MODE` above (the
existing per-raw_event photo/video messages) -- any combination of the two can be set at once,
specifically so you can compare which notification granularity is more useful for your traffic
rather than committing to one upfront.

If `STORE_VIDEO_ALERTS` is also on and `TELEGRAM_ALERTS_MODE` includes `video`, the visit's video
is sent as a reply to that same summary message once `alert_video_worker` finishes downloading it
(`telegram.send_visit_video`, reply-threaded via `visits.telegram_photo_message_id` -- durable
across a restart, same idea as `raw_events.telegram_photo_message_id`) -- mirroring how the events
flow's video reply threads onto its earlier photo. `STORE_VIDEO_ALERTS` and `TELEGRAM_ALERTS_MODE`
are otherwise fully independent (one can be on
without the other; a visit clip download failure/retry never blocks or delays the summary
message, and vice versa) -- this reply-threading is the one place they connect.

#### Readiness waits are claim-time gates, not in-thread sleeps

`CROP_INITIAL_WAIT_SECONDS`/`VIDEO_INITIAL_WAIT_SECONDS`/`VIDEO_RETRY_WAIT_SECONDS` used to be
`time.sleep()` calls inside `crop_worker`/`video_worker`/`alert_video_worker` -- once per claimed
row (initial head start) and once per failure (retry wait). Each worker is a single thread working
its batch sequentially, so a batch of N fresh rows idled N x the wait before the last one was even
attempted, and every failure stalled the next row too. The waits now live in the claim SQL instead:
`db.claim_next_batch` only returns a `new` row whose `created_at` is at least
`CROP_INITIAL_WAIT_SECONDS` old (`retry` rows never waited and still don't);
`claim_video_batch`/`claim_visit_video_batch` share `db._video_ready_clause` -- a `new` row is
claimable once `VIDEO_INITIAL_WAIT_SECONDS` have passed since BOTH its anchor (crop completion,
`crop_status_changed_at`, for an event; the visit row's `created_at` for a visit) and
`end_ts + post_padding_seconds`, and a `retry` row once `VIDEO_RETRY_WAIT_SECONDS` have passed since
`video_status_changed_at`. A not-ready row simply isn't claimed this tick. The `end_ts +
post_padding` term is new, not a port of the old sleep: with `video_post_padding_seconds` raised
(e.g. 30s), the old fixed wait could request a clip whose tail Frigate hadn't recorded yet. The
claim query can't resolve a per-row type override, so the workers pass
`profile_config.max_video_post_padding_seconds` (the largest value any type resolves to) --
conservative, never too early. `tests/conftest.py` zeroes all three waits suite-wide (almost every
DB test claims a row it inserted the same instant); `tests/test_claim_readiness_gate.py` tests the
gates themselves with explicit values.

#### Frigate health gate (`frigate_health.py`) and the clip-export pile-up

Found live: Frigate went `unhealthy` with ~50 ffmpeg processes and its API (even its own
`/api/version` healthcheck, via nginx's `/auth` subrequest) timing out. Cause: `video.download_clip`
used a hard-coded 30s timeout, and Frigate keeps exporting a `clip.mp4` after the client
disconnects. Each timed-out request plus its retry (every ~35s) left one more orphaned ffmpeg job
inside Frigate; `VIDEO_PARALLEL_LIMIT` only bounds requests we are still waiting on, not abandoned
ones. The crop stage's 10s `/api/events/<id>` requests then timed out too, and each burned one of
the row's `MAX_ATTEMPTS`, so every event in the outage window ended up `failed`.

Fix, three parts:
- `VIDEO_DOWNLOAD_TIMEOUT_SECONDS` (`video_download_timeout_seconds`, default 120) replaces the
  hard-coded 30s, so we wait for the export instead of abandoning it.
- `frigate_health.is_available()` gates `crop_worker`/`video_worker`/`alert_video_worker`'s
  `run_once` before they claim: a `GET /api/version` probe (`frigate_health_timeout_seconds`, 3s),
  cached for `frigate_health_cache_seconds` when OK; on failure the gate closes for
  `frigate_unavailable_backoff_seconds` (60s). Module-level state shared by the threads. If the
  gate closes mid-batch, the rest of the claimed batch is released back to `retry`.
- On a connect/timeout error, the worker calls `frigate_health.confirm_down()` (a fresh probe). If
  Frigate is really down, the row is released with `db.release_crop_claim`/`release_video_claim`/
  `release_visit_video_claim` (status `retry`, attempt count unchanged). If the probe succeeds,
  the failure is counted as normal, so one permanently-bad row can't retry forever.
`frigate_health_check: false` turns all of it off.

Also found on the same server afterwards: 99 visit-video rows requeued after the outage sat at
`retry` forever, because the claim's `video_max_age_hours` clause never hands out a row past the
cutoff. `db.expire_old_video_backlog` (called by `video_worker`/`alert_video_worker` before each
claim) now marks such `new`/`retry` rows `skipped`. The validator also warns when
`video_parallel_limit` x `video_download_timeout_seconds` reaches `stale_minutes`, since a claimed
batch is downloaded one by one and would otherwise be reaped mid-download and fetched twice. `tests/conftest.py` disables the gate
suite-wide (the test `FRIGATE_API_BASE` isn't reachable); `tests/test_frigate_health.py` covers it.

#### `TELEGRAM_API_BASE_URL` -- optional self-hosted Local Bot API server

Every Telegram request in `telegram.py` (`send_photo`/`send_visit_summary`/`_post_video`) builds
its URL as `f"{config.TELEGRAM_API_BASE_URL}/bot{config.TELEGRAM_BOT_TOKEN}/<method>"` rather than
a hardcoded `https://api.telegram.org` -- `TELEGRAM_API_BASE_URL` defaults to that same cloud API,
so this is purely additive, but can instead point at a self-hosted Local Bot API server
(`telegram-bot-api`, an optional Compose profile alongside `mqtt`, image
`aiogram/telegram-bot-api:latest` -- a prebuilt wrapper around the official
`github.com/tdlib/telegram-bot-api`) reachable over the Docker network at
`http://telegram-bot-api:8081`. Same request/response shape either way (still one POST per
`<method>`), so this is the only change `telegram.py` needed.

Two independent reasons to turn it on, both about `STORE_VIDEO_EVENTS`/`STORE_VIDEO_ALERTS` clips
specifically, since those are by far the largest payloads this project ever sends to Telegram
(a cropped JPEG or composite-grid/GIF is comparatively tiny): lower latency (the request never
leaves the Docker network/LAN, unlike a round trip to `api.telegram.org` over the public
internet), and a much higher upload cap -- Telegram's cloud Bot API caps a bot's own file uploads
at 50MB, while the Local Bot API server raises that to 2000MB. This project's clips come from a
3840x2160 record stream, so a `STORE_VIDEO_ALERTS` clip spanning a longer visit can realistically
exceed 50MB and simply fail to send (`_post_video`'s `except Exception` swallows it as a logged
warning, same as any other Telegram failure -- there's no separate signal distinguishing
"too large" from "network blip" today). The Local Bot API server needs its own `api_id`/`api_hash`
from `https://my.telegram.org` (a Telegram *account* credential used to authenticate the server
itself against Telegram's MTProto backend -- unrelated to, and not a replacement for, the bot
token `TELEGRAM_BOT_TOKEN` already used in every request's URL) -- set as `TELEGRAM_API_ID`/
`TELEGRAM_API_HASH` in `.env`. Bring it up with `docker compose --profile pipeline --profile
telegram-bot-api up -d`, same fully-opt-in pattern the `mosquitto` profile already uses -- it
never collides with plain `api.telegram.org` usage unless `TELEGRAM_API_BASE_URL` is deliberately
pointed at it.

`GET /events` also defaults `has_media=true` -- rows with neither `crop_image_base64` nor
`video_path` (not yet `crop_status='done'`, including `'skipped'` rows) are hidden by default
since there's nothing to show for them; pass `has_media=false` to see every row regardless.
**Update: the web UI's own "Only with media" checkbox was removed** -- it always sent
`has_media=true` (its checked-by-default, never-unchecked-in-practice state), so the toggle itself
added a control for a choice nobody was making; the frontend now simply omits the `has_media`
param and lets the backend's own default apply, same effective behavior with one less UI element.
`has_media=false` is still fully supported for any other caller that wants it. In practice
`video_path` is never set without `crop_image_base64` already being set too (`claim_video_batch`
only ever claims `crop_status='done'` rows), so this default is currently equivalent to
crop-image-only -- but the check covers both so it stays correct if that invariant ever changes.
`GET /events?event_id=<id>` exact-matches a single event and bypasses every other filter
(time window and `has_media` included) -- searching for one specific known event should find it
regardless, not get filtered out by the defaults built for browsing a range.

`GET /events?visit_id=<id>` is the same bypass, scoped to every raw_event a visit grouped together
instead of one specific event -- same reasoning: a connected event's own age or crop/media state
shouldn't hide it from "show me everything this visit grouped." Lets the web UI's visit lightbox
show a "Connected events" strip (`static/app.js`'s `openLightbox`, fetched alongside `GET
/visits/{id}/sightings` in parallel) -- every det_id the visit grouped, not just the deduped
AI-analyzed representative(s) that endpoint returns, each clickable to open that specific event's
own lightbox. `db._build_events_query`'s `has_media` clause is skipped whenever either `event_id`
or `visit_id` is given (not just `event_id` alone); the time-window bypass itself lives one level
up, in `GET /events`'s own handler (skips resolving `start`/`end` from `hours` at all when either
is given) -- `db.list_events`/`db.count_events` still apply whatever window they're explicitly
passed, they just aren't passed one for this call.

`GET /events?q=<text>` free-text searches (case-insensitive substring) across the AI analysis
result -- `sightings.description`, the one free-text field every object type's sighting has -- via
a `LEFT JOIN` to that single table (`SELECT DISTINCT` guards against a fan-out if `sightings` ever
had more than one row per `raw_event_id`, which nothing enforces at the schema level). Only ever
matches rows that already have a sighting, i.e. `ai_status='done'`, so it composes harmlessly with
`has_media`'s default. Unlike `event_id`, `q` does *not* bypass the time window -- it combines
with `start`/`end`/`hours` (and every other filter) rather than overriding them, so a search only
looks within whatever range is currently selected. (An earlier version bypassed the window
entirely, the same way `event_id` still does -- reverted once it became clear a search result
from outside the visibly selected range, with no indication why, read as broken rather than a
deliberate whole-history search.)

`GET /events/{id}/thumbnail` and `GET /events/{id}/image` fall back to extracting a frame from the
stored video (`video.extract_frame_jpeg`, ffmpeg, 0.1s in to dodge a black first frame on some
encoders) when there's a video but no crop image -- belt and suspenders for the same reason
`has_media` checks both; not reachable in practice today either.

`GET /object-types` returns `config.OBJECT_TYPES` (from the `OBJECT_TYPES` env var,
comma-separated, e.g. `car,truck,person,dog`) -- Frigate's object labels aren't fixed (depends on
your model/config), so the web UI's Type filter dropdown is populated from this at load time
instead of being hardcoded in the HTML; add a label to the env var and it shows up in the
dropdown on next restart.

`GET /cameras` (`db.get_distinct_cameras`, `SELECT DISTINCT camera FROM raw_events`) backs the web
UI's Camera filter dropdown -- deliberately queried live rather than sourced from a config value
the way `OBJECT_TYPES` is, since `config.CAMERAS` is an optional ingest-time allow-list that's
usually unset (meaning "no filter," not "here is the list of cameras") and would otherwise give an
empty/stale dropdown, or silently miss a newly added camera until someone remembered to update a
env var. `camera` is now a plain equality filter alongside `object_type` on `GET /events`
(`re.camera = %s`) and `GET /visits` (`v.cameras = %s` -- exact match is safe since visit grouping
is per-camera only, see "Visit grouping" above) -- both already accepted this param before the web
UI exposed it, so only the frontend and `POST /search`/`db.semantic_search_combined` (which didn't
have a camera filter at all) needed changes to add it.

`GET /events/{id}` also returns `sighting` (via
`db.get_sighting_for_event`, one targeted indexed lookup against the single universal table) --
`null` until `ai_status='done'`. Kept off the `GET /events` list response deliberately (same
reasoning as `crop_image_base64` already being list-response-only) -- the web UI's lightbox fetches
full detail only when actually opened, not for every row in a page.

`GET /visits` is a read-only comparison view alongside `GET /events` -- one row per Frigate
review/alert segment (`visits`, see above) instead of one per raw_event, so duplicate det_ids from
tracker re-ID/label flicker collapse into a single row. `representative_event_id` is the visit's
earliest-linked raw_event (`row_number()` over each visit's linked `raw_events`, ordered by
`start_ts` then `id` -- the simplest deterministic pick for a first comparison pass, not a
"best crop" heuristic); `event_count` is how many det_ids were grouped into it, both computed in
one pass via window functions over a `visit_id`-linked join, not two separate queries. Filterable
by `object_type`/`camera`/`start`/`end`/`hours`/`q` -- `event_id`/`ai_status`/`has_media` are still
per-raw_event concepts that don't compose cleanly with a grouped view, so this endpoint doesn't
accept them at all rather than half-supporting them. Purely additive and read-only -- doesn't
affect `GET /events`, the AI queue, or Telegram notifications; exists so `visits` data can be
judged visually against real traffic before deciding whether to build the actual dedup behavior
described above.

`q` (added after the fact, once `only_visit_representative`'s dedup became object-type-aware --
see above) matches a visit if **any** of its linked raw_events has a sighting
whose AI analysis text matches -- same fields/ILIKE substring match `GET /events`'
own `q` uses (`db.list_visits`'s `EXISTS` subquery against a fresh `raw_events`/sighting join, not
a condition on the row `list_visits`'s own CTE already joined in for `representative_event_id`/
`event_count` -- a visit's match can come from a *different* linked event than whichever one
`row_number()` picks as representative, e.g. searching a person's description on a visit whose
representative happens to be the car, so this has to check across every linked event
independently rather than filtering the CTE's per-row join, which would also wrongly skew
`event_count`). Same as `GET /events`' `q` -- combines with `start`/`end`/`hours` rather than
bypassing them, so a search only looks within the currently selected range.

`has_video`/`video_status` on `GET /visits` describe the *visit's own* video
(`STORE_VIDEO_ALERTS`/`alert_video_worker.py`), not the representative raw_event's -- those are
two entirely separate video flows/storage locations (`VIDEO_STORAGE_PATH_ALERTS` vs.
`VIDEO_STORAGE_PATH`). Bug fixed in production: `list_visits`' original `WITH linked AS (...)` CTE
selected `re.video_status`/`(re.video_path IS NOT NULL)` from the representative raw_event instead
of `v.video_status`/`v.video_path` from the visit itself -- confirmed live (7 visits with genuine,
correctly-downloaded clips on disk, `video_status='done'`, but every one reported `has_video:
false` via the API, since `STORE_VIDEO_EVENTS` was off so the representative event's own video_path was
always NULL). `GET /media/video/{event_id}` also only ever served a raw_event's video_path, with
no route at all for a visit's -- so even a correctly-reported `has_video` couldn't have been
played. Fixed with a parallel `GET /media/video/visit/{visit_id}` (`db.get_visit`, same
range-request `FileResponse` pattern) and the web UI's `openVisitLightbox` now carries the
visit's own id (`visitId`) alongside `representative_event_id` so `lightboxVideoUrl()` can pick
the right endpoint -- the image/AI-analysis side of the lightbox still always comes from the
representative event (that's the only place crop images and sightings exist), only video
playback branches on which id space it's in.

The web report UI (`/ui`, static files baked into the image, Alpine.js vendored locally -- no CDN
requests) reads the same API everything else does. An Events/Visits toggle switches the whole page
between `GET /events` and `GET /visits` (`viewMode`, drives `fetchEvents`/`fetchVisits` via a
shared `refresh()` dispatcher so `applyFilters`/`prevPage`/`nextPage` stay view-agnostic); a visit
card's click handler (`openVisitLightbox`) builds a minimal event-shaped object from the visit's
`representative_event_id`/`has_image`/`has_video`/`ai_status` and hands it to the same
`openLightbox` the Events view uses, rather than a separate lightbox implementation.

The filter bar shows only whatever's actually relevant to the active view, rather than every field
regardless of `viewMode`. Event ID, AI status, and Only-with-media are per-raw_event concepts
`fetchVisits` has no use for (see its own comment) -- their `<label>`s carry
`x-show="viewMode === 'events'"` and disappear entirely on the Visits tab, rather than sitting
there doing nothing. This replaced two earlier, less direct attempts: first disabling them via
`:disabled` bindings (half the filter bar visually greyed out with no obvious reason why), then
leaving them enabled with just a `:title` tooltip (Search/Event ID/AI status doing nothing on the
Visits tab read as a real bug in practice, not just an unclear-but-inert control) plus an
auto-switch-to-Events-on-search fallback. Search AI analysis (`q`) no longer needs any of that --
`GET /visits` gained its own `q` support (see above), so it's a real filter in both views now, not
an Events-only one; it's shown unconditionally. `applyFilters` still auto-switches `viewMode` to
`'events'` if Event ID or AI status is somehow set while on the Visits tab (a stale value rather
than the normal path, since both fields are hidden there), as a safety net rather than the primary
mechanism now.

Switching tabs (`switchView`) or toggling advanced/simple mode (`toggleAdvancedSearch`) both reset
every filter back to its default (`_defaultFilters()`, one shared helper the two plus
`resetFilters` all call) -- a value set in one view/mode otherwise kept silently applying once its
field disappeared after switching (e.g. an Events-only AI status filter carrying over after
switching to Visits and back, or an advanced-mode From/To range overriding the reappeared Time
range preset in simple mode) -- resetting on every context switch avoids that whole class of
confusion rather than patching each case individually. The filter bar itself defaults to
a simplified view -- Search AI analysis
plus a "Time range" preset dropdown (`filters.hours`, options `[1, 3, 6, 12, 24]` hours, sent as
`GET /events`'/`GET /visits`'s own `hours` param) -- with an "Advanced filters" toggle
(`advancedSearch`) that reveals From/To/Type (both views) plus Event ID/AI status/Only-with-media
(Events view only, per the `x-show` above) on demand; those fields' wrapping
`<div class="advanced-filters">` is `display: contents` in CSS so they flow as direct flex items
of `.filters` when shown, rather than nesting a visible sub-box. The Time range preset itself is
hidden while the advanced panel is open (`x-show="!advancedSearch"`) rather than shown redundantly
alongside From/To -- the advanced panel's own date pickers cover the same need. Those From/To
pickers override the Time range preset when either is set (`fetchEvents`/`fetchVisits` check
`filters.start || filters.end` first, falling back to `hours` only when both are empty) -- same
precedence `q`/`event_id` already had over the time window, just extended to cover the preset too.

Every filter except the two free-text inputs (Search AI analysis, Event ID) applies immediately on
`@change` (Time range, From, To, Type, AI status, Only-with-media) rather than needing the Search
button/Enter -- changing a dropdown or picking a date with no visible effect until a separate
submit click read as those controls being broken, not just requiring an extra step. The two
text inputs stay submit-only deliberately -- firing a request per keystroke would be wasteful and
janky for something typed character-by-character, unlike a discrete dropdown/date selection.

**Update: Camera promoted to the simple filter bar; Event ID removed from the web UI entirely.**
`filters.camera` (backed by the new `GET /cameras`, see above) now sits in the simple/default
filter row alongside Search/Time range, shown unconditionally (no `x-show` gating at all, same
always-visible treatment Search AI analysis already had) rather than being one more field buried
behind "Advanced filters" -- camera is common enough to filter by that hiding it behind a toggle
added friction for no real benefit. Event ID's own `<label>`/`<input>` was removed from
`index.html` outright (not just moved), along with `filters.eventId` and every reference to it in
`static/app.js` (`_defaultFilters`, `applyFilters`' events-only auto-switch check, `fetchEvents`'
former `if (eventId) {...} else {...}` branch, now just the unconditional `else` contents) --
dead frontend state/branches otherwise, once the only thing that ever set `filters.eventId` no
longer exists. `GET /events`'s own `event_id` query param is untouched (see below) -- this was a
web-UI-only removal, not an API contract change; a caller that already knows a specific event id
can still request it directly (`GET /events?event_id=...`), just not from this control.
`GET /events` itself is filterable by
`object_type`/`crop_status`/`ai_status`/`video_status`/`has_media`/`event_id`/`q`, defaults to the
last 1 hour, media-only. Both `GET /events` and `GET /visits` set an `X-Total-Count` response
header -- total rows matching the current filters with `limit`/`offset` ignored (`db.count_events`/
`db.count_visits`, sharing the exact same filter-building as `db.list_events`/`db.list_visits` via
`_build_events_query`/`_build_visits_query` so the two can never drift apart) -- so the web UI's
pager can show "page X of Y" (`totalPages()` in `static/app.js`) instead of just a bare "Prev/Next"
with no sense of how much data there is. `GET /events/{id}/thumbnail` (a small on-the-fly JPEG, same
`crop.scale_image_base64` helper `report.py` uses) feeds the grid in both views, and
`GET /media/video/{id}` (range-request `FileResponse`, so the browser's scrubber works) or
`GET /events/{id}/image` feed the lightbox depending on `has_video`/`has_image` -- when an event
has both, toggle buttons switch between them (video shown by default) instead of only ever picking
one; the lightbox also shows the AI analysis result (via `GET /events/{id}`) once
`ai_status='done'`. Those three endpoints alone also accept the API key as an `?api_key=` query
param (in addition to the usual `X-API-Key` header) since `<img>`/`<video>` tags can't attach
custom headers -- the UI itself just stores the key in a long-lived cookie after validating it
against the API once. A download button (`lightboxDownloadUrl`/`lightboxDownloadFilename`) sits
next to the close button, pointing at whichever of video/image is currently on screen (same
`has_video`/`lightboxMode` check the toggle buttons use) -- a plain `<a download>` works here since
every one of these media endpoints already accepts the API key via `?api_key=`, no extra plumbing
needed. The suggested filename is `event-{id}` or `visit-{id}` (whichever id space the open
lightbox is in) with a `.mp4`/`.jpg` extension matching what's actually being downloaded.

**The lightbox is now a full-screen zoomable viewer** (`static/index.html`'s `.viewer`, the
`zoom*`/`stage*`/`video*`/`viewer*` methods in `static/app.js`). Zoom is one CSS
`translate() scale()` on a `.zoom-layer` covering the stage (`transform-origin: 0 0`), so it works
identically on the `<img>` and the `<video>` -- the video therefore uses custom controls in a
`.video-bar` *outside* the zoomed layer (native controls would scale with it). Pan is clamped to
the letterboxed content box (`_contentBox`, from the media's natural size). Gestures are pointer
events: two pointers pinch; one pans when zoomed, otherwise swipes (left/right = `viewerStep`
through the list the card was opened from via `openAt(i)`, down = close). Two traps found while
building it: (1) on touch, the browser also fires a native `dblclick` after a double-tap, so
handling both toggled the zoom twice and ended back at 100% -- touch/pen double-tap is detected in
`stageUp`, `dblclick` only acts when the last pointer was a mouse (`_ptrType`); (2) the global
`header { margin-bottom: 16px }` rule leaked onto `header.viewer-bar`, leaving a see-through strip
under the bar on phones.


An optional `mosquitto` Compose profile (`--profile mqtt`) provides a local/dev MQTT broker for
bringing up the whole pipeline from scratch without an existing broker -- fully opt-in, never
collides with a production broker unless you deliberately point `MQTT_HOST=mosquitto` at it.

### Cropping — Frigate's own best-moment snapshot, ONLY

`crop.crop_event` uses **only** `crop.fetch_frigate_snapshot_base64` -- Frigate's own
already-rendered best-detection-score frame (`GET /api/events/<det_id>/snapshot.jpg`), the exact
same image/framing Frigate's own Explore UI shows for that event, bbox/label/timestamp overlay
baked in. This is deliberately the *only* image source for an event's crop -- there is no
ffmpeg seek-from-the-record-stream fallback or alternative in the current code path.

#### Bug found and fixed: a seek-based crop briefly replaced Frigate's own snapshot for every event

Commit `b1cd068` (folding the now-removed alert stage's high-res crop path into the events stage)
switched `crop_event` over to an ffmpeg seek+crop from the record-stream clip (at a computed offset
into the event's own start/end span, `CROP_FRAME_OFFSET_PCT`) for *every* event, unconditionally --
removing `FRIGATE_SNAPSHOT_ENABLED` (previously `true` by default) entirely in the process. This was
a real regression, not an intentional trade-off: the seeked frame can land on a materially
different, less representative moment than the one Frigate itself already judged as this event's
best frame and rendered as its own snapshot -- confirmed directly against production traffic, where
the stored/analyzed crop no longer matched Frigate's own event thumbnail (a different moment, no
detected-object framing/overlay). Fixed by restoring `fetch_frigate_snapshot_base64` and making
`crop_event` call it unconditionally again -- the seek-based path is no longer invoked by any code
path at all (see below for what remains and why).

**Update: `crop_disabled`/`crop_frame_offset_pct`/`crop_padding_pct` have since been removed
entirely**, not just left as no-op parameters -- once confirmed there was no region-crop math left
to configure on top of an image Frigate itself already framed and rendered, keeping these around on
`crop.crop_event`'s signature (and their `profile_config.py` resolvers, and their `config.py`
constants) served no purpose but to mislead a reader into thinking they still did something. The
underlying record-stream seek+crop primitives they used to configure
(`crop.crop_and_scale`/`_build_vf_filter`/`compute_full_res_box`/`compute_frame_offset_seconds`,
plus `config.RECORD_WIDTH`/`RECORD_HEIGHT`, their only remaining reader) were deleted along with
them -- `crop_event` now takes only `raw_event`/`ai_image_max_dimension`. `crop_worker.py` no
longer resolves or passes the three removed settings at all.

**Two-resolution split, unchanged in shape**: `crop.scale_image_base64` produces a downscaled copy
of the fetched snapshot (no second network fetch) capped at `ai_image_max_dimension`
(per-object-type resolvable via `profile_config.ai_image_max_dimension`, hardcoded fallback
`config.MAX_CROP_DIMENSION`, default 1280px long side) — VLMs downsample beyond that internally
anyway, so there's no analysis benefit to sending a bigger image. The AI-facing copy
(`crop_image_base64`) is what's stored in Postgres, sent to the VLM, and shown as the grid
thumbnail; the unscaled snapshot bytes (`full_res_image_base64`) are never stored in the database
and are discarded unless `STORE_EVENT_IMAGES`/`store_event_images` opts in (see below) -- "full
res" here just means "as Frigate rendered it," since Frigate's snapshot has no separate
higher-resolution version to fetch instead.

**Resolution/overlay trade-off, an intentional and accepted one**: Frigate's snapshot comes from the
lower-res detect stream (800x448 in testing, vs. this setup's 3840x2160 record stream), with a
bounding-box/label/timestamp overlay baked in that this Frigate version's REST API has no way to
suppress (confirmed directly by re-testing with `bbox=0&timestamp=0&h=720` query params:
byte-identical response to no params at all, overlay still present, resolution still 800x448). This
was rejected early in the project's history for exactly that reason, then later accepted anyway
(`FRIGATE_SNAPSHOT_ENABLED=true` becoming the default) once it became clear Frigate's own
best-detection-score frame judgment beats a fixed-offset seek often enough in practice to be worth
the trade-off broadly -- see the now-superseded `CROP_FRAME_OFFSET_PCT` discussion below for why
that seek-based judgment call was never reliable in the first place.

**Why a seek-based offset could never reliably match Frigate's own choice** (the reason this is a
regression, not a lateral trade-off): Frigate exposes no timestamp for its own best-frame/snapshot
choice anywhere -- not in `GET /api/events/<id>`'s JSON (`data.score`/`data.top_score` are bare
numbers with no associated time; `data.path_data` is a movement trail, `[[x, y], timestamp]` pairs
for drawing a path overlay, not a per-frame score), not in the snapshot image's own HTTP response
headers (no `Last-Modified`, no custom header), and not in its EXIF (none present at all). The
*only* place a moment's real wall-clock time is visible at all is the camera's own burned-in
on-screen timestamp overlay baked into the image's pixels -- readable by eye, not programmatically
extractable without OCR. Confirmed live against production by comparing two real events' Frigate-
side snapshot timestamps (read off the snapshot's own burned-in clock) against their start/end: one
event's snapshot landed almost exactly at event *start*, another landed *past* the midpoint -- a
single fixed `CROP_FRAME_OFFSET_PCT` value could never universally match this per-event,
content-dependent choice, which is exactly why using Frigate's own already-rendered choice directly
is more reliable than approximating it via a seek.

`CROP_INITIAL_WAIT_SECONDS` (default 5s, same idea as `VIDEO_INITIAL_WAIT_SECONDS`) gives Frigate a
head start to finalize the event before the *first* crop attempt -- confirmed in production that
even an ordinary short event's crop can fail this way if attempted immediately after the "end" MQTT
message. Enforced at claim time (`db.claim_next_batch` only hands back a `new` row at least this
old; `retry` rows are never delayed) -- see "Readiness waits are claim-time gates" below. This still applies regardless of the snapshot-only change above -- Frigate's
own snapshot endpoint can equally 404/error if hit before the event has genuinely settled.

### Visit preview (removed) -- a composite grid + animated GIF, superseded then removed entirely

This project used to have a fifth queue stage, a visit-level "preview" artifact built specifically
because the alert AI stage (see above) needed *some* image richer than a single low-res frame to
analyze. Its history, briefly, since several real production bugs shaped it: Frigate's own
per-review "best frame" timestamp (`data.thumb_time`) turned out to have no reliable way to
reproduce against the full-res record stream (its continuous-recording clip endpoint pads an
*unpredictable*, direction-varying amount of extra footage onto either edge of a requested
window, confirmed across three separate real visits, each breaking a different anchor-correction
attempt) -- so the design pivoted to sampling 4 frames proportionally across the clip's own
measured duration (`VISIT_PREVIEW_FRAME_PERCENTAGES`) instead of chasing one precise "best moment."
Those 4 frames were combined into a composite 2x2 grid image (`visits.crop_image_base64`, the
artifact actually analyzed) plus a separate animated GIF (`visits.preview_gif_base64`,
human-preview-only, served via a since-removed `GET /visits/{id}/preview.gif`, never sent to any
VLM). Later fixes hardened this against Frigate returning a not-yet-finalized/placeholder clip
(a probed-duration-vs-nominal-window ratio check) and against its own continuous-recording
retention window being shorter than the visit's span (replacing one whole-span clip request with
four independent per-moment requests, each with its own small padding window, so a gap at one
moment didn't fail the whole grid).

**This whole feature has been removed** -- schema/DB/GET-endpoint/web-UI/Telegram/report
references are gone (the columns/index have since been dropped too, see the schema-migration note
under "Alert AI stage" above) -- superseded first by the alert stage
gathering genuinely high-resolution *per-event* crops directly at analysis time, and later by
removing the alert stage itself entirely once the events stage's own crop became a full-resolution
capture for every event (see "Alert AI stage" above for the full sequence). The fixed 4-percentage
sampling never reliably landed on the actual moment worth seeing, and the composite grid's
resolution was capped well below what a real per-event crop already provides for free. A visit's
own thumbnail/lightbox image now always falls back to the representative event's own crop, same as
before this feature existed.

#### Bug (still applies): a media-only retention purge made its own rows permanently unopenable

`purge_media_older_than` (see "Query/report/AI-queue API" above) deliberately clears media columns
but keeps every row and its AI analysis text, specifically so old data stays "fully searchable...
just with the media payload gone." But every card's clickability in the web UI (Events, Visits,
Search) was gated purely on `has_image || has_video` -- once a purge cleared those, the card
stopped being clickable at all, taking the description text down with it even though `ai_status`
(and the underlying `sightings`/`visit_sightings` row) was untouched. There was no way to reach
that surviving text from the grid view once its media was gone -- confirmed by reading the actual
gating logic, not just inferred from the purge's own behavior.

Fixed with a shared `isOpenable(row)` helper in `static/app.js`
(`row.has_image || row.has_video || row.ai_status === "done"`), used by all three views' card
`clickable` class and click handler instead of the old `has_image || has_video` check directly --
`ai_status === 'done'` survives a media purge by design (see above), so it's the correct fallback
signal for "there's still something worth opening this for." Each card's own `.no-image`
placeholder is similarly now two-state, not a flat "no media (crop_status)" -- once `ai_status`
is `'done'`, it reads "media cleared — click for description" instead, so the empty thumbnail
itself hints that clicking still does something.

The lightbox's own media template had a matching gap once purged-but-analyzed rows became
openable: `<img :src="lightboxImageUrl()">` rendered unconditionally whenever no video applied,
with no check that `has_image` was actually true -- would have shown a broken image for exactly
the rows this fix was meant to make openable. Fixed by adding `lightboxEvent.has_image &&` to that
template's condition, plus a sibling `.lightbox-no-media` placeholder (shown only when neither
`has_image`/`has_video` are true) explaining the media was likely cleared by a retention purge and
that the AI analysis below is still preserved. The `.lightbox-info` panel itself needed no change
-- it was already gated on `visitId || ai_status === 'done'`, independent of media presence.

### Camera allow-list

`CAMERAS` (optional, comma-separated Frigate camera names, e.g. `outside,outside2`) gates both
`mqtt_ingest.py` handlers at ingest time -- `_handle_event_message` and `_handle_review_message`
each check `event["camera"]`/`review["camera"]` against the list right after confirming
`type == "end"`, before calling `db.insert_raw_event`/`db.record_visit` at all. A camera not on
the list never gets a `raw_events` or `visits` row -- not filtered out later, not hidden from some
view, simply never ingested. One shared list across both flows (not separate events/alerts
filters) -- unset/blank (the default) means no filter, every camera Frigate reports is processed,
today's behavior unchanged.

### Visit grouping via Frigate's review/alert stream

`frigate/reviews` (MQTT, same `{type, before, after}` envelope as `frigate/events`) is Frigate's
own review/alert system -- it already groups multiple tracked-object det_ids into one segment
representing a single real-world activity, using Frigate's own tracker (occlusion handling,
re-ID, label flicker -- confirmed live against production: one review spanned 4 det_ids over
~19 seconds with `data.objects` showing both `car` and `truck`, clearly the same vehicle mid-track
rather than two separate ones). `mqtt_ingest.py` subscribes to this as a second topic alongside
`frigate/events` (`config.MQTT_REVIEWS_TOPIC`, default `frigate/reviews`) and, on each `end`
message, calls `db.record_visit` to INSERT into `visits` and link every `raw_events` row whose
`det_id` appears in that review's `data.detections` (`visit_id` + `reconciled`, both columns that
already existed on `raw_events` but were previously never populated by any code). This is purely
additive -- it doesn't touch `crop_status`/`video_status`/`ai_status` or any of the three queue
poll loops/claim functions at all; a raw_event still moves through crop/video/AI exactly as before
regardless of whether or when it later gets linked to a visit.

Grouping is per-camera only -- confirmed live that a review's `camera` field is a single value,
never a list, so `visits.cameras`/`camera_count` are currently always one camera / `1`. Frigate
does *not* merge the same real-world vehicle seen by both `outside` and `outside2` into one
review, even though both cameras share zone names specifically so a cross-camera merge could work
(see Prerequisites below) -- this is deliberate, not a gap to fill: two overlapping cameras can be
framing genuinely different angles/areas of the same yard, so a raw_event appearing once per
camera is correct, wanted behavior, not duplication to collapse.

Using `visit_id` to actually reduce work is now available but opt-in, not the default: `POST
/ai-queue/claim`'s `source=visits` skips analyzing duplicate det_ids a visit already grouped (see
Query/report/AI-queue API above), and `STORE_VIDEO_ALERTS`/`TELEGRAM_ALERTS_MODE` add
independent per-visit video/notification flows alongside (not instead of) the existing per-event
`STORE_VIDEO_EVENTS`/`TELEGRAM_EVENTS_MODE` ones (see Video storage above). All three are deliberately
independent switches from their events-flow counterparts -- the point is to A/B per-event vs.
per-visit behavior against real traffic, not to pick one and commit. `GET /visits` remains the
read-only comparison view for judging `visits` data itself, separate from these behavior switches.

`review.alerts`/`review.detections` in `frigate.conf` currently share identical `required_zones`
per camera, so `severity` (`alert` vs `detection`) isn't a useful noise filter today -- nearly
everything in-zone comes back `alert`. Tightening `detections.required_zones` to be narrower than
`alerts.required_zones` would change that, but that's a Frigate config decision, not something
`ingest-worker` can affect.

### Semantic search and the Q&A agent

Answering free-form questions ("any new cars in the last 2 weeks?", "what interesting happened
today?") combines two different kinds of lookup: **structured filtering** (time range, camera,
object type -- resolved from natural language into concrete `start`/`end` by the agent itself, then
passed as real query params to the existing read API) and **semantic/fuzzy matching** over the
AI-written sighting text for asks that don't map to a column ("anything unusual", "a red truck with
a ladder rack"). Embeddings are generated by **n8n**, not `ingest-worker` -- preserves the existing
"`ingest-worker` never calls an LLM" boundary (see above) -- and stored as a `vector` column
directly on `sightings`/`visit_sightings` via **pgvector**, not a separate vector DB. This
keeps the project's "own Postgres instance/schema, no new moving parts" philosophy, and means
embeddings are swept for free by the existing retention-cleanup delete (`run_retention_cleanup`/
`purge_older_than`) with no separate sync-on-delete logic needed -- a row's embedding lives and
dies with the row itself. Regeneration is always possible for any row that still exists, since the
source text is stored durably alongside it.

`postgres-projects` runs `pgvector/pgvector:pg16` (a drop-in build on top of plain `postgres:16` --
same data directory/volume, existing data untouched, just adds `CREATE EXTENSION vector`
capability) instead of plain `postgres:16`; the CI workflow's Postgres service container was
switched the same way, for the same reason the ffmpeg CI gap got fixed -- a capability the code now
depends on has to actually be present in the CI service container, not just assumed. `schema.sql`
adds `CREATE EXTENSION IF NOT EXISTS vector;` near the top (idempotent, applied by `ensure_schema()`
on every startup like everything else in that file) plus a nullable `embedding vector(N)` column
on both `sightings` and `visit_sightings` (N = `config.EMBEDDING_DIMENSIONS`, deployment-configurable
since the exact embedding model in use varies -- 1024 for `Qwen3-Embedding-0.6B-GGUF`, 768 for
`nomic-embed-text-v1.5`, etc. -- one more slot in the user's existing `llama_slot_proxy` multi-model
setup, no `mmproj` needed since it's text-only) with an HNSW cosine-distance index on each (`vector_cosine_ops` --
HNSW rather than ivfflat since it needs no existing rows to "train" on, safe to create immediately
against a column that starts empty).

`db.py` formats a Python list as a pgvector input literal (`"[0.1,0.2,...]"`) passed through
psycopg2 as a plain string param and cast with `::vector` in SQL (`_vector_literal`), rather than
depending on the separate `pgvector` package's connection-level type adapter -- avoids that
package's own registration-ordering hazard (it needs the extension already created in the database
before it can register) for a column this code only ever writes or ranks by distance, never reads
back as a Python list. `complete_sighting` takes an
optional `embedding` parameter, stored in the same existing transaction -- no new queue stage, since
n8n (or the internal AI stage) computes the vector *before* calling `POST /sightings`, the same
request/response shape as today plus one more optional field. Omitted or null just means that
sighting isn't semantically searchable, not an error -- this is how every pre-existing sighting row
(from before this feature existed) behaves until/unless backfilled.

**`POST /search/semantic`** (`X-API-Key` protected, `db.semantic_search_sightings`): cosine-distance
(`<=>`) ordered search against `sightings`, filtered by the caller-resolved
`object_types`/`start`/`end` window -- `object_types` filters `sightings.object_label = ANY(...)`
directly now (any Frigate label, not a "vehicle"/"person" pseudo-category), since there's only one
table to search regardless of which types are requested. A POST, not GET, since a
multi-hundred-float array doesn't belong in a query string. `embedding IS NOT NULL` naturally
excludes sightings that predate this feature or came from a run that didn't attach one; that's a
narrower result set, not an error. Rows without their own embedding just aren't candidates, same as
`GET /events`' `q` only ever matching rows that already have a sighting.

**`POST /embeddings/backfill`** (`X-API-Key` protected, `ai_worker.run_embedding_backfill`) fills
in `embedding` for sightings that existed before this feature did, or came from any run that didn't
attach one -- same dry-run-by-default shape `/retention/purge` already uses (`confirm` defaults to
`false`, previews `db.count_sightings_missing_embedding()`'s counts with no embedding calls made;
`confirm=true` actually processes up to `limit` rows per table, call it repeatedly until
both counts reach zero). Deliberately independent of `AI_EVENTS_STAGE_ENABLED`/`process_claimed_event` --
it only ever re-embeds a sighting's own already-stored `description` (`db.get_sightings_missing_
embedding`/`get_visit_sightings_missing_embedding`), never re-runs the VLM, so it works regardless
of whether `ai_worker.py` (the only AI-stage implementation now) is currently running. Embeds
`description` directly (no combination step needed -- it's already the one-line
summary for every object type) via the same `ai_worker._embed_text` helper
`process_claimed_event`'s own embed step already uses, so a backfilled row's embedding means the
same thing as a freshly-computed one. Requires
`LLAMA_PROXY_BASE_URL` to be set regardless of `AI_EVENTS_STAGE_ENABLED` (400 if it isn't, checked before
any row is touched) -- this is the one place a plain n8n-only deployment still needs that env var,
specifically to backfill.

**`GET /status`** additionally returns `retention_months` (`config.RETENTION_MONTHS`) and
`oldest_available_start_ts` (`db.get_retention_info`, `MIN(raw_events.start_ts)`) -- lets the Q&A
agent tell "nothing happened in that range" apart from "that range was already purged" instead of
reporting a quiet day that was actually just missing data. The true oldest surviving row can be
somewhat newer than the nominal `RETENTION_MONTHS` cutoff, since the scheduled sweep runs on its own
slow cadence -- this reflects what's actually still in the database right now, not the configured
policy alone.

**Update:** `n8n/metadata-processor.json` was deleted from this repo -- it never received the
follow-up pass it would have needed (new prompts per `profiles.yaml`'s `event_prompt`s, one shared
POST node instead of two) and remained on the old vehicle/person shape (separate `Call Qwen
(Attributes + Plate)`/`Call VLM (Person)` branches, JSON-schema prompts, `POST
/sightings/vehicles|persons`), all of which the universal `/sightings` schema had already removed
-- reactivating it as-is would have 500'd on its very first insert. Keeping a known-broken workflow
file around had no upside and had contributed to n8n import clutter in practice (multiple stale
re-imported copies of it were found and cleaned up from a live n8n instance). `ai_worker.py` remains
the reference implementation for the universal shape, and is now the only one.

**`n8n/yard-stats-qa.json`** was upgraded in place (same `Ask Webhook`/`Respond` shape any existing
caller already uses) from a naive "dump the last 200 rows, ask once" workflow -- which had no time
filtering at all and silently truncated past 200 rows -- into a real tool-calling **AI Agent**
(`@n8n/n8n-nodes-langchain.agent`, the first use of LangChain-style nodes in this project's `n8n/`
folder). Its system prompt injects the current date/time (`{{ $now.toISO() }}`) so it resolves
"last week"/"today" itself before calling any tool, plus the retention-boundary fact from
`GET /status` above (fetched once up front by a `Get Status (API)` node). Tools, each following the
existing `httpHeaderAuth`/`REPLACE_AFTER_IMPORT` pattern already used for every `ingest-worker` call
in this project:
- **`get_summary_stats`** -> `GET /stats/summary` (aggregate counts)
- **`search_events`** -> `GET /events` (structured filters: time range, camera, object type, exact
  substring match)
- **`semantic_search`** -> a separate sub-workflow, **`n8n/yard-stats-semantic-search-tool.json`**
  (`@n8n/n8n-nodes-langchain.toolWorkflow`, called via `workflowId`, filled in after both workflows
  are imported), rather than a single HTTP Request Tool node -- a tool node can only make one HTTP
  call, but this needs two (embed the query text, then `POST /search/semantic`), and packaging it as
  its own callable sub-workflow means the 1024-float embedding vector is computed and consumed
  entirely server-side, never round-tripping through the Agent's own context/tokens the way passing
  it between two separate tool calls would require.
- **`get_event_detail`** / **`get_visit_sightings`** -> `GET /events/{id}` /
  `GET /visits/{id}/sightings`, for drilling into whichever specific rows the agent decides are
  worth a closer look, instead of dumping every row into context up front.

The Chat Model (`@n8n/n8n-nodes-langchain.lmChatOpenAi`) points at the same VLM host via
`llama_slot_proxy` the old `Ask Qwen` node called directly -- unlike the plain HTTP nodes used
everywhere else in this project, this LangChain sub-node type requires a credential object to hold
its base URL, it can't call a bare unauthenticated URL the way `Call Qwen (Attributes + Plate)` etc.
do; the API Key field can be any placeholder value since `llama_slot_proxy` doesn't check it.

### Web UI Search tab -- `POST /search`, `db.semantic_search_combined`

A third tab alongside Events/Visits (`static/index.html`'s `view-toggle`, `viewMode === "search"`)
gives the same semantic search the n8n Q&A agent's `semantic_search` tool already has, but reached
directly from the browser with no agent/LLM synthesis step in between -- a ranked grid of results,
not a written answer (a narrower, deliberately simpler feature than the Q&A agent: no natural-
language date resolution, no follow-up questions, just "rank what's already been analyzed by how
well it matches this text").

`POST /search` (`schemas.TextSearchRequest`/`TextSearchResponse`) is a new, separate endpoint from
n8n's existing `POST /search/semantic` contract, which is left completely untouched -- n8n's own
Q&A sub-workflow already embeds its query text itself (via a dedicated tool-workflow call) before
calling that endpoint with a vector, and changing that contract wasn't needed or wanted for this.
`POST /search` instead takes plain free text (`ai_worker.embed_query_text`, a new function --
raises on any failure, unlike the existing `_embed_text` used when completing a sighting, which
swallows a failure and just stores `embedding=None`; a search request has nothing useful to return
with no vector, so `api.py` turns that raise into a 502) and does the embed-then-search round trip
in one call, since a browser can't reach the embedding backend directly the way n8n's own workflow
does.

`db.semantic_search_combined` (the function backing this, also new and separate from
`semantic_search_sightings`, which keeps serving `/search/semantic` unchanged) is a `UNION ALL`
across `sightings` and `visit_sightings` together, tagging each row `kind` ("event"/"visit") plus
that row's own `id` (a raw_event id or visit id -- independent sequences that can collide, so
`kind` is mandatory, never inferred) so the web UI knows which lightbox to open. An optional
`source` param (`"events"`/`"visits"`) narrows to one table -- the web UI itself doesn't expose
this, always searching both, per an explicit product decision that "anything relevant" beats
picking one flow upfront.

Each result also carries `has_image`/`has_video`/`ai_status` -- the same fields
`EventSummary`/`VisitSummary` already expose -- computed directly in this query rather than
requiring a follow-up fetch per clicked result. This was a deliberate design choice over the
alternative (add a new `GET /visits/{visit_id}` single-item endpoint, since none currently exists,
and have the frontend fetch full detail on click): computing these fields once, in the same query
that already joins to the row, is strictly cheaper than a second network round-trip per click, and
avoids growing the API surface for a need this query can already satisfy. For the visit branch,
`has_image` mirrors `_build_visits_query`'s own definition exactly -- a correlated subquery for the
representative (earliest-linked, same `get_representative_event_for_visit` definition) raw_event's
own crop -- same fallback chain `GET /visits/{id}/thumbnail` already applies server-side, so a
search result never disagrees with what every other view of the same visit already shows.

The web UI's Search tab (`static/app.js`'s `fetchSearchResults`/`openSearchResult`) reuses the
existing filter bar rather than inventing a new one -- the same "Search AI analysis" text field
(relabeled "Ask about your yard" while this tab is active) is the query text, and Time range/
From-To/Type all carry over unchanged; Event ID/AI status/"Only with media" stay hidden (already
gated to the Events tab only) since they're per-raw_event concepts with no equivalent here. There
is no pagination -- this is a fixed-size ranked top-N grid (`limit`, no `offset`), not a browsable
list, so the pager is hidden for this tab. Clicking a result routes into the exact same shared
lightbox (`openLightbox`) Events/Visits already use, building the same `{id, visitId, has_video,
has_image, ai_status}` shape `openVisitLightbox` already constructs for a plain
`VisitSummary` -- no new lightbox code was needed, only a new way to construct its input.

### Search relevance -- default time window, a `max_distance` cutoff, and a whole-word keyword fallback

Four related bugs, found by directly comparing what the Search tab showed against a raw
production `POST /search` call over SSH, not by inspection alone.

**Bug 1 -- Search tab silently inherited the Events/Visits tabs' 1-hour default.** `static/app.js`'s
`filters.hours` defaulted to `1` everywhere, including the Search tab, while `POST /search`'s own
schema default is `hours: 24`. A query like "dog" with genuinely relevant sightings older than an
hour would have them excluded by the UI's own default before the request was even sent, and the
API (correctly) returned whatever was next-closest *within* that narrow window instead -- which
read as "semantic search returns nonsense" rather than "an invisible 1-hour filter is active."
Fixed by making `_defaultFilters(mode)` take the view mode: Search now defaults to `hours: 24`
(matching the backend), Events/Visits keep `hours: 1` unchanged. Applied everywhere the filters get
reset (`switchView`/`resetFilters`/`toggleAdvancedSearch`), not just initial load.

**Bug 2 -- no relevance cutoff at all, so a weak query always pads out to `limit`.** Confirmed live:
searching "dog" over 24h returned exactly `limit` (24) results, but only 8 of them actually
mentioned a dog -- the embedding model (`Qwen3-Embedding-0.6B`, 1024-dim) doesn't separate "dog"
from generic "person walking near parked cars" strongly: true matches landed at cosine distance
~0.39-0.52, false positives at ~0.50-0.52, a heavily overlapping range for this small/general model.
This isn't a ranking bug (results were correctly sorted by distance) -- it's that `POST /search`
had no way to say "stop once matches get weak," so it always filled the response out to `limit`
with whatever was next-closest, however irrelevant. Fixed with an optional `max_distance` param on
`TextSearchRequest`/`db.semantic_search_combined` (rows past the cutoff are excluded, see
`schemas.py` for the exact param doc) and a **Precision** dropdown on the Search tab's simple view
(`High precision` = 0.45 default / `Balanced` = 0.55 / `Show everything` = no cutoff), plus a
`Precision (exact)` `step="0.01"` numeric override in Advanced mode (defaults to `0.5`, only takes
effect while the advanced panel is open -- gated on `advancedSearch` itself, not just whether the
field has a value, so its own default can't silently override the simple dropdown when the panel
isn't even shown). The simple Precision dropdown hides while Advanced mode is open, so there's
exactly one active precision control at a time, not two disagreeing ones. Each result card shows a
`matchPercent(distance)` badge (`round((1-distance)*100) + "% match"`, clamped to [0,100] -- a
rough human-friendly stand-in, not a calibrated probability; the raw distance is still in the
badge's tooltip).

**Bug 3 -- the cutoff's own literal-keyword fallback used a plain substring match, not a whole
word.** A cutoff can still exclude a sighting that literally contains the query word, just because
the rest of the sentence is about something else (confirmed: "...an adult in a grey t-shirt...
with a small dog nearby" scored 0.457, just past a 0.45 cutoff, despite "dog" being right there) --
so `max_distance` filtering always ORs in `description ILIKE '%{query}%'` as a fallback,
guaranteeing a literal keyword is never hidden by the cutoff regardless of embedding geometry. The
first implementation of that fallback used a plain substring match, which was itself a bug:
confirmed live that searching "cat" (no `cat` object type exists in `profiles.yaml` at all, so
there's nothing genuinely cat-related in this dataset) returned 24 completely unrelated
car/person/truck results, every one already past its own distance cutoff on merit -- all 24 matched
via the substring fallback catching "cat" inside **indi-CAT-ion** and **lo-CAT-ion**. Fixed by
switching the fallback to Postgres's `~*` case-insensitive regex with `\y` word-boundary anchors
(`\ydog\y` matches "a dog on a leash" but not "underdog"/"doggo"), with the caller's query text
passed through `re.escape()` before being embedded in the pattern -- still a bound parameter, never
concatenated into the SQL string, so this is about correct regex semantics, not injection safety.
Re-tested "cat" after the fix: 0 results, correctly.

**Bug 4 -- the keyword fallback let a literal match into the qualifying set, but a plain
`ORDER BY distance ASC LIMIT` still cut it off before it was ever reached.** Confirmed live: "police
car" was a literal substring in two real sightings (both with valid, already-stored embeddings),
but neither surfaced anywhere in the Search tab's results, at any precision setting, over the full
time range. The OR clause described above (Bug 3's fix) correctly widens the *candidate* set to
include a literal keyword match past the distance cutoff -- but the final ranking was still a flat
`ORDER BY distance ASC LIMIT %s` over that whole candidate set, so a keyword match with a genuinely
poor embedding distance (this deployment's small/general embedding model doesn't weight "police"
strongly relative to the hundreds of other car descriptions in the corpus) still lost out to dozens
of unrelated-but-closer-by-distance rows and never survived the LIMIT. Confirmed by directly
widening `limit` to 5000 against production: the two sightings ranked 82nd and 1048th purely by
cosine distance -- nowhere near any realistic page size. Fixed by sorting a keyword match ahead of
every pure-distance row (`ORDER BY (description ~* pattern) DESC, distance ASC`) in
`db.semantic_search_combined`, so a literal word match is guaranteed to survive the LIMIT
regardless of how the embedding model itself scores it. This priority now also applies when
`max_distance` isn't set at all (the "Show everything" precision preset) -- that path previously
had no keyword-fallback protection whatsoever, since the OR-clause widening only ever existed
inside the `max_distance is not None` branch.

**Update: the keyword fallback is now Postgres full-text search, not a regex.** The `~* '\yword\y'`
fallback (Bug 3's fix) could use no index (every Search request scanned every description) and
treated a multi-word query as one exact adjacent phrase ("police car" missed "a police patrol
vehicle ... dark blue car"). Replaced with a generated, STORED, GIN-indexed `tsvector` column
(`sightings.description_tsv`/`visit_summaries.summary_tsv`, `to_tsvector('english', ...)`) matched
against `websearch_to_tsquery('english', query)`: whole words with stemming (dogs -> dog; "cat"
still never matches indication/location), words match anywhere, `"quoted"` = exact phrase, a
stop-word-only query matches nothing. Each row now carries `keyword_match` (shown as a badge in the
UI) and ordering is `keyword_match DESC, distance ASC NULLS LAST` -- Bug 4's guarantee unchanged. A
keyword match no longer requires an embedding either (`distance` is then NULL), so a sighting whose
embed call failed is still findable by its words. `GET /events`'/`GET /visits`' own `q` filter
deliberately stays a substring `ILIKE` -- whole-word matching would break partial plate searches
("10MO" for "10MO407"). `semantic_search_sightings` (n8n's `/search/semantic`) is untouched.

### Prompt-echo in `person`/`dog` sightings -- a missing anti-narration instruction

Found the same way -- directly querying production `sightings`/`visit_sightings` for suspicious
text, not from code inspection. ~3% of all sightings (25 of 862 at the time) had `description`
starting with the literal prompt text itself ("The image shows a single moment of one person.
Describe their clothing colors...") instead of an actual answer, and a further ~11 more recent rows
had an otherwise-fine description with `profiles.yaml`'s own trailing guardrail clause
("...No speculation about identity, exact age, or other personal characteristics beyond apparent
child vs. adult.") echoed back verbatim by the model. Breakdown by object type: **100% `person`**
(25/25 full-echo sightings, 4/5 of the milder trailing-echo ones) plus one anomalous `car`-labeled
visit sighting (traced to a real mixed `car,person` visit -- the alert stage correctly used the
representative, earliest car det_id's prompt/label, but the grid's later sampled frames genuinely
showed the person who arrived ~26s in, which is why the model *mentioned* a person at all).
Zero from `truck`/`dog` at the time this was found. Root cause: `car`/`truck`'s prompts both end
with an explicit `"Do not describe your process."` instruction; `person`'s (and `dog`'s) prompts
had no equivalent anti-narration instruction at all, ending only on the content instruction itself
-- which the model apparently sometimes treats as something to recite back rather than silently
follow. Fixed by appending `"Do not describe your process or repeat these instructions --
respond with only the one-sentence description."` to `person`'s and `dog`'s `event_prompt`/
`alert_prompt` in `profiles.yaml`/`profiles.yaml.example`, matching the instruction `car`/`truck`
already had.

### Admin dashboard (`/ui/admin`)

A second static page alongside the report UI (`/ui`), for operational health/maintenance rather
than browsing sightings -- born directly out of a real production incident (an embedding
dimension mismatch that silently failed 34 events' AI analysis) that had to be diagnosed and fixed
by hand over SSH/psql, following `sql/queue-debug.sql`'s manual queries. Every action this page
exposes was previously only reachable that way; this turns them into real, authenticated buttons.
Same auth as `/ui` -- shares the same `api_key` cookie (`static/admin.js` reuses the identical
cookie name/mechanism as `static/app.js`, logging in on one page logs you into both), and every
`/admin/*` endpoint requires `X-API-Key` like any other write/read endpoint beyond `/health`/
`/status`. `GET /ui/admin` itself is a plain unauthenticated static page (same as `/ui/index.html`)
-- the login modal and every actual data fetch is what's protected, not the HTML shell.

Registered as an explicit `@app.get("/ui/admin")` route (`api.py`, just above the `/ui`
`StaticFiles(html=True)` mount) rather than relying on the mount alone -- `StaticFiles(html=True)`
only auto-resolves `index.html` for a directory path, not an arbitrary `/admin` -> `admin.html`
mapping, so without this route the page would only be reachable at the uglier `/ui/admin.html`.
Registered before the mount so it isn't shadowed; `static/admin.js`/shared `static/style.css` are
still served fine through the mount itself (`/ui/admin.js`, `/ui/style.css`).

**`GET /admin/overview`** is the dashboard's one fast-loading call -- row counts (`raw_events`/
`visits`/`sightings`/`visit_sightings`), per-stage queue status breakdown (`db.
get_stage_counts()`: crop/video/ai on `raw_events`, video on `visits`),
embedding coverage (reuses `count_sightings_missing_embedding`), DB size (`db.get_db_size_info()` --
`pg_database_size` total plus `pg_total_relation_size` per `yard_stats` table, so it matches what
actually shows up on the Postgres data volume, not just row bytes), vector index health (`db.
get_vector_index_status()` -- pgvector extension version, `EMBEDDING_DIMENSIONS`, and each HNSW
index's `indisvalid`/`indisready`), `get_retention_info()` (already existed, reused as-is), and a
feature-flags summary (`ai_events_stage_enabled`/`store_video_events`/`store_video_alerts`/
`store_event_images`/`telegram_events_mode`/`telegram_alerts_mode`) so "what's currently turned on"
is visible at a glance instead of having to check `profiles.yaml` by hand. Everything in this call
is cheap SQL -- deliberately excludes anything that's a real filesystem walk or network call, so
the dashboard's main section always loads fast regardless of video backlog size or whether the VLM
host is reachable.

**Bug found and fixed: the feature-flags summary never actually reflected `profiles.yaml`.** Each
flag used to be a plain `config.SOME_CONSTANT` read -- since these settings have no env var backing
at all (see "Per-object-type overrides" above), that constant is always just its hardcoded
last-resort literal, regardless of whatever a real deployment's `profiles.yaml` actually set.
Confirmed live: a production instance with `ai_events_stage_enabled: true`/`store_video_alerts:
true`/`store_event_images: true`/`telegram_alerts_mode: video` all set in its own `defaults:`
section still showed every one of those as off/none on the dashboard. Fixed with
`profile_config.flag_summary(profile, key, global_default)` -- resolves the *effective* value
through the normal two-tier lookup (`object_label=None`, i.e. whatever every type falls back to
unless it overrides it) and additionally reports which tier it came from (`defaults` vs
`hardcoded`) and which object types, if any, override it to a different value
(`overridden_for`), so a real per-type split isn't silently flattened into one summary number. This
needed the loaded `profile` dict reachable from `api.py`, which previously had no access to it at
all (only worker threads did) -- `api.set_profile(profile)`/a module-level `_profile`, called once
from `main.py` right after loading, the same pattern `mqtt_ingest.py`'s own module-level `_profile`
already used for a similar reason. The "By object type" section's row counts (below) still reflect
whatever actually happened regardless, which is its own independent source of truth.

`row_counts` additionally includes `row_counts_by_object_type` (`db.get_row_counts_by_object_type`)
-- a per-Frigate-label breakdown of `raw_events`/`sightings`/`visit_sightings` row counts (three
separate lists, one `GROUP BY` each, rather than one joined table -- a type can have `raw_events`
with no sighting yet, so summing across tables would either double- or under-count depending on
how it's done). `db_size` similarly gains `db_size_by_object_type`
(`db.get_db_size_by_object_type`) -- an *estimated* per-type Postgres footprint, computed as
(that type's row count) x (average row size measured over a small sample of that type's own newest
rows, `db._estimated_size_by_label`). Still an approximation of true on-disk footprint (no tuple
overhead, no index space) -- `get_db_size_info()`'s `pg_total_relation_size` figures remain the
authoritative whole-table sizes; this is for relative "which type is using the most space"
comparison, not a precise accounting. The dashboard's "By object type" section combines this with
disk usage below into one row per type.

**Sampled rather than measured exactly, because the exact version was the admin dashboard's whole
load time.** The original implementation was the obvious `sum(pg_column_size(t.*)) GROUP BY label`,
which looks cheap and is a trap on this schema: building the whole-row composite forces Postgres to
**detoast every row**, and `raw_events` is ~99.9% TOAST (measured live: 1305 MB total, of which
1304 MB is out-of-line `crop_image_base64`, against a 1.6 MB heap). So every single admin page load
read and decompressed the entire 1.3 GB table -- 192k buffers touched, 165k of them read from disk,
**~3.0 s** -- purely to produce a number only ever used for relative comparison. `EXPLAIN` gives no
warning either: it costed that sequential scan at 277, because the detoast happens during
projection where the planner can't see it. Found by timing each of `/admin/overview`'s queries
individually against production: this one was **2073 ms of a 1620 ms** request (the rest of the
endpoint totals ~100 ms), i.e. ~95% of the page's load time.

Sampling **per type**, not globally, is the part that matters: a global newest-N sample missed
`truck` entirely on production and reported it as **0 bytes**, which reads as "this type uses no
space" rather than "not sampled" -- worse than an approximation. A `CROSS JOIN LATERAL` gives every
type that has any rows at all its own bounded sample. Accuracy against the exact figures on real
production data: car -4.9%, person -4.0%, truck -0.2%, dog -0.00006%, ranking preserved -- at
**46 ms and zero disk reads** instead of 3.0 s and 1.3 GB. `tests/test_admin.py` covers the
rare-type case specifically, inserting the rare type *first* so it falls outside any newest-N
window (inserting it last leaves it among the newest rows, where even the buggy global-sample
version happens to find it -- confirmed by reproducing both shapes against a real database).

`row_counts` also includes `row_counts_by_camera` (`db.get_row_counts_by_camera`) -- same shape as
`row_counts_by_object_type`, grouped by camera instead. `raw_events` has its own `camera` column
directly; `sightings`/`visit_sightings` don't (only `object_label`), so those two lists join back
to `raw_events`/`visits` to attribute a camera. No per-camera DB-size figure exists (unlike
object type) -- that would need the same join-back cost for every table just to duplicate totals
already shown elsewhere in this endpoint, for a "nice to have" the video-storage-by-camera figure
below already covers the actual "what's using space" question per camera.

**`frigate_health` on `GET /admin/overview`** -- Frigate's own system-health heartbeat over MQTT
(`frigate/stats`, a periodic JSON blob every `frigate.conf`'s `mqtt.stats_interval` seconds, and
`frigate/available`, an online/offline flag), surfaced on the admin dashboard's "Frigate health"
card -- found by directly subscribing to `frigate/#` on a live broker to catalog what Frigate
actually publishes beyond the `frigate/events`/`frigate/reviews` topics already consumed, since
`frigate/stats` turned out to carry genuinely useful, currently-uncaptured signal (per-camera
`camera_fps`/`detection_fps`, detector `inference_speed`, CPU/GPU usage) that would otherwise only
surface indirectly, days later, as degraded/missed detections. `mqtt_ingest.py` subscribes to both
topics alongside its existing two, keeping only the latest snapshot of each in memory via plain
module-level globals (`_latest_stats`/`_frigate_available`, same pattern `_profile` already uses --
paho-mqtt callbacks all run on one thread, so there's no concurrent-write race to guard against) --
this is live current-state, not history worth persisting to Postgres the way `raw_events`/`visits`
are. `mqtt_ingest.summarize_stats` trims the raw payload down before storing it: the raw blob also
includes a `cpu_usages` entry per OS process inside Frigate's own container (`s6-supervise`,
`nginx`, `go2rtc`, ...), irrelevant noise for this purpose, kept down to per-camera fps/detection
state, detector inference speed, Frigate's own overall process CPU/mem
(`cpu_usages["frigate.full_system"]`), and `gpu_usages` passed through generically (the vendor key
varies by hardware -- `amd-vaapi`, `nvidia`, etc. -- so nothing here hardcodes one). `available` is
three-state on the dashboard (`true`/`false`/`null`), not a plain boolean flag like the feature
flags above it -- `null` means no `frigate/available` message has been received at all yet (e.g.
right after an `ingest-worker` restart, before Frigate's next heartbeat), which reads differently
from a confirmed `false` (Frigate genuinely reported itself offline).

**`GET /admin/disk-usage`** is split out specifically because it *is* a real filesystem walk
(`admin.dir_size_bytes`, `os.walk` summing real file sizes under `VIDEO_STORAGE_PATH`/
`VIDEO_STORAGE_PATH_ALERTS`/`EVENT_IMAGES_STORAGE_PATH`) -- kept separate so a large video backlog's
scan time never blocks the rest of the dashboard from rendering. A path that doesn't exist (e.g.
`VIDEO_STORAGE_PATH_ALERTS` when `STORE_VIDEO_ALERTS` has never been turned on, or
`EVENT_IMAGES_STORAGE_PATH` when `STORE_EVENT_IMAGES` hasn't) reports as zero bytes rather than an
error -- an unused optional storage location isn't a fault. Also returns
`video_storage[_alerts]_by_object_type`/`event_images_storage_by_object_type`
(`admin.dir_size_by_object_type`) -- the same walk, but bucketed by object type parsed from each
file's own name (`video.py`'s `store_clip`/`store_visit_clip` and `event_images.py`'s
`store_event_image` all name a file `{object_type}-{id}-...` or `visit-{object_type}-{id}-...`,
so the type is always either the first hyphen-token or the token right after a leading `visit-`).
A name that doesn't match this pattern at all buckets under `"unknown"` rather than raising or
being silently dropped from the total.

Also returns `video_storage[_alerts]_by_camera`/`event_images_storage_by_camera`
(`admin.dir_size_by_camera`) -- unlike the object-type breakdown, this needs no filename parsing at
all: `video.py`'s `store_clip`/`store_visit_clip` and `event_images.py`'s `store_event_image` all
write under a camera-named top-level directory
(`VIDEO_STORAGE_PATH/{camera}/{YYYY}/{MM}/{DD}/...` -- see "Video storage" below), so the camera is
just that top-level directory's own name. `admin.dir_size_by_camera`
walks one level with `os.scandir` to enumerate the top-level directories (the cameras), then
`os.walk`s each one to sum its bytes -- a file sitting directly at the root (not under any camera
directory) isn't itself a camera and is correctly excluded from every bucket, unlike
`dir_size_by_object_type`'s flat walk which has no such root/non-root distinction to make. A clip
stored before this layout existed sits directly under a year directory instead of a camera one, so
it buckets under that year (e.g. `"2026"`) rather than a real camera name -- an expected one-time
artifact of files predating this change, not a bug: nothing migrates existing files into the new
layout automatically (see "Video storage" below). `event_images.py`'s layout was camera-first from
the start, so this only applies to video.

**`GET /admin/embedding-backend/check`** is a live, on-demand smoke test against
`LLAMA_PROXY_BASE_URL`/`LLAMA_PROXY_EMBED_PATH` (`admin.check_embedding_backend`) -- sends a tiny
real embedding request and checks both that something answers at all and that the dimension
matches `config.EMBEDDING_DIMENSIONS`, the exact same check `ai_worker._embed_text` already applies
on every real call. Button-triggered rather than part of `/admin/overview` since it's a genuine
network round-trip, not a cheap query -- this is precisely the check that would have caught the
`llama-slot-proxy` embedding-slot outage (a `501 not_supported_error` from a `--embeddings`-less
model) discovered live in production while building this feature, without needing to manually curl
the endpoint from a shell.

**`POST /admin/vector/reindex`** (`db.reindex_vector_indexes`) runs `REINDEX INDEX` on both HNSW
embedding indexes -- fixes an `indisvalid=false` index (e.g. left behind by an interrupted
concurrent build) and is a reasonable "tidy up" action after a large `/embeddings/backfill` run.
Non-destructive to the underlying embedding data either way, so no confirmation step is needed
(unlike retention purge below).

**`POST /admin/queue/requeue-failed?table=<raw_events|visits>&stage=<...>`** (`db.requeue_failed`)
is the exact fix `sql/queue-debug.sql`'s "retry every crop-failed / ai-failed item" query already
documented for manual use, now a real button: resets every row at `{stage}_status='failed'` back
to `'retry'` with `{stage}_attempt_count` reset to `0`, so the next poll tick/claim picks it back
up. `table`/`stage` are validated against a fixed whitelist (`db._REQUEUE_TARGETS`) before ever
touching SQL -- a `raw_events` row can be requeued for `crop`/`video`/`ai`, a `visits` row for
`video`/`alert_ai`; an unknown combination is a 400, not a SQL injection surface. The dashboard
shows a "Requeue N failed" button next to any stage currently at 1+ failed, matching how this
session's production incident (34 events failed on an embedding dimension mismatch) was actually
resolved by hand over SSH before this button existed.

**Queue manager** (Queue tab): `GET /admin/queue/preview` / `POST /admin/queue/apply?action=retry|skip`
(`db.queue_preview`/`queue_apply`, same `_REQUEUE_TARGETS` whitelist) select rows by stage, a set
of statuses, event age (`older_than_minutes`/`newer_than_minutes` on `start_ts` -- the clock the
max-age settings use), camera and object type (visits: membership in the comma-joined `objects`).
Selectable statuses are `new`/`retry`/`failed`/`skipped` only: `processing` belongs to the stale
reaper and `done` is never redone (it would e.g. write a second sighting). The preview also counts
rows past the stage's max-age cutoff (`beyond_max_age`), since retrying those is pointless. The UI
replaced the per-stage "give up on failures older than 7 days" button (its endpoint,
`/admin/queue/skip-failed`, is kept for API callers).

**Embeddings backfill and retention purge are exposed as buttons too, reusing the existing
endpoints** (`POST /embeddings/backfill?confirm=true&limit=200`, `POST /retention/purge`) -- both
already had the right dry-run-by-default shape. The retention purge control mirrors the API's two
independent purge flags directly (`purgeDeleteVideo`/`purgeDeleteSnapshots`/`purgeDeleteAll` -- see
"Query/report/AI-queue API" above for what each one clears): the two media checkboxes are disabled
(greyed, not just ignored) while "Delete ALL" is checked, since they no longer mean anything once
the whole row is going away. Checking "Delete ALL" switches the effective `only_media` param to
`false` and shows the full row-count preview plus a starker PERMANENTLY-delete confirmation that
also mentions the vector-index rebuild that follows; leaving it unchecked keeps `only_media=true`
and shows a media-focused preview (video file/snapshot counts) with a lighter confirmation listing
only the categories actually checked ("rows and all AI analysis text are kept"). Confirming with
every media checkbox unchecked and "Delete ALL" also unchecked is a no-op the UI catches before the
confirm dialog even opens ("Select at least one category to clear (or check \"Delete ALL\")."),
rather than silently doing nothing after a scary-sounding dialog. Either way, a native JS
`confirm()` dialog spells out
exact counts (from a mandatory preview call first) before the real `confirm=true` call fires --
the same two-step preview-then-confirm flow the API itself already enforces, just made impossible
to skip from the UI as well, since both modes are irreversible once confirmed. An "Object type"
dropdown and a "Camera" dropdown (backed by `GET /object-types`/`GET /cameras`, the latter fetched
once on first login the same way `objectTypes` already was) map to `object_label`/`camera` and
compose with each other and with every checkbox above -- see "Query/report/AI-queue API" above for
why `camera` (unlike `object_label`) also scopes visits.

### Schema (`yard_stats`)

- `raw_events` — one row per Frigate `end` event, any label. Carries all three queue state machines
  plus `crop_image_base64` (the small, AI-facing downscaled crop), `sub_label` (Frigate's own LPR
  read), `score` — all captured by `ingest-worker` from one Frigate API fetch, so n8n never needs
  to call Frigate itself — and, when video storage is on, `video_path` (filesystem path only, never
  the file itself) and `telegram_photo_message_id` (for threading the later video reply).
  `image_path` (nullable) is the opt-in `STORE_EVENT_IMAGES` persistence of the same event's
  full-resolution crop -- only the filesystem path lives here, the JPEG bytes live under
  `EVENT_IMAGES_STORAGE_PATH` on disk (see "Cropping" above). `visit_id`/`reconciled` link a row to
  the `visits` segment Frigate's own review/alert stream grouped it into (see above).
- `visits` — one row per Frigate review/alert segment (`frigate/reviews`), grouping the
  `raw_events` det_ids Frigate's own tracker considers the same real-world activity. Populated by
  `db.record_visit`; cross-camera merging is not yet implemented (see above). Carries `thumb_time`
  (Frigate's own review "best frame" timestamp, informational only -- not read by any code path).
  The removed grid/GIF preview and alert AI stages' columns have been dropped (see "Alert AI
  stage" above). `summary_status`/`summary_status_changed_at`/
  `summary_attempt_count` are this visit's own visit-summary-stage queue state (see "Visit summary
  stage" above), entirely independent of any linked raw_event's `ai_status`.
- `sightings` — one row per AI-analyzed event, **any** object label (`object_label`, straight from
  `raw_events.objects` -- car, truck, person, dog, whatever `profiles.yaml` maps). `description` is
  the VLM's plain free-text answer to that label's `event_prompt` -- there is no structured
  per-type column of any kind (no `color`/`body_type`/`plate_text_llm`/`notes`, etc.); a plate
  reference, if the model mentions one, just lives inside `description` like any other detail.
  Frigate's own LPR read (`raw_events.sub_label`) still exists on the event row itself regardless
  of what a given label's prompt asks about, but there's no dedicated cross-check column against
  it anymore. Also carries a nullable `embedding vector(N)` (pgvector, N = `EMBEDDING_DIMENSIONS`)
  for `POST /search/semantic` -- see "Semantic search and the Q&A agent" above.
- `visit_summaries` — one row per visit-summary-analyzed visit (`visit_summary_worker.py`, see
  "Visit summary stage" above), a synthesized text summary built from all of that visit's own
  already-produced per-event `sightings`, not a second image-analysis pass the way the now-removed
  (since dropped) `visit_sightings` was. No `object_label` column -- a whole-visit summary isn't
  tied to one type. Carries its own nullable `embedding vector(N)` + HNSW index for the Search
  tab/`q` filter, same shape as `sightings`. Both carry a generated, GIN-indexed `tsvector`
  (`description_tsv`/`summary_tsv`) for the Search tab's keyword matching.
- `hourly_summaries` — one AI digest per (camera, object type, UTC hour) while reports are on
  (see "Hourly digests" above); `sighting_count` drives the rebuild-on-late-analysis path.
- `scheduled_reports` — one row per scheduled Telegram report window actually generated (see
  "Scheduled Telegram reports" above); its UNIQUE `(group_key, schedule_name, camera,
  window_start)` key is what makes each send exactly-once.

### Prerequisites this plan assumes

- Frigate **0.16+** (required for LPR and face recognition), `lpr.enabled: true`.
- Record stream at full camera resolution (separate from the low-res detect stream the Coral
  uses) — clips and crops come from the record stream (confirmed 3840x2160 on this setup).
- Same zone name configured across overlapping cameras so cross-camera dedup can match on zone.

## Working conventions

- Keep new pieces as **separate containers**, not baked into a monolith (matches WAHA, mcp-proxy).
- Version/store prompts in one place (a `Set` node / small config table), not inlined across
  multiple n8n workflows.
- Unattended workflows retry-with-a-cap rather than failing immediately or retrying forever:
  all three queue stages increment an attempt counter and only go terminal (`failed`) at/above
  that stage's max-attempts setting (`MAX_ATTEMPTS`/`VIDEO_MAX_ATTEMPTS`, both default small) —
  below that, a failure goes back to `retry` and is picked up on a later run, not looped within
  the same execution.
- Treat plate text and clips as semi-sensitive data — `ingest-worker` applies a retention sweep
  (`RETENTION_MONTHS`, default 12) on its own schedule (`RETENTION_CHECK_INTERVAL_SECONDS`),
  deleting stored video files off disk (best-effort) alongside the DB rows; an equivalent n8n
  workflow existed early on but has since been removed from `n8n/` as superseded.
- The Coral's base detection model is the accuracy ceiling for anything reaching this pipeline
  (missed detections never generate an event at all) — a Frigate/Frigate+ concern, not something
  to compensate for at the LLM layer.

## Commands

- Run the pipeline stack: `docker compose --profile pipeline up -d` (from `frigate/`; requires
  `.env` filled in from `.env.example`). `ingest-worker` pulls its image from GHCR by default
  (built by `.github/workflows/ingest-worker-image.yml`); use `docker compose --profile pipeline
  build ingest-worker` first only if overriding the compose file's `image:` with `build:
  ./ingest-worker` for local development.
- Add `--profile mqtt` to also bring up a local Mosquitto broker (`MQTT_HOST=mosquitto`) for a
  from-scratch local/dev stack with no external broker dependency.
- Manual DB checks/fixes: `frigate/sql/queue-debug.sql` (status breakdowns, force-retry, resets).
- Manual API testing: `http://<host>:8080/docs` (Swagger UI) once `ingest-worker` is running; the
  web report UI is at `http://<host>:8080/ui`.
- n8n workflows are plain JSON exports under `n8n/` — import via n8n's UI, fill in credentials
  after import (`REPLACE_AFTER_IMPORT` placeholders), then manually trigger once against a few
  real rows before enabling a workflow's schedule trigger.
- Frigate's own stack: same `frigate/.env` (fill in its section), then deploy on the actual NVR
  host via `docker compose --profile nvr up -d`.
