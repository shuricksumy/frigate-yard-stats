# Yard Stats + Vehicle Metadata

Extends an existing [Frigate](https://frigate.video) NVR setup with a pipeline that logs yard/
driveway activity and uses vision-language models to describe vehicles (color, body type, make,
license plate) and people passing through camera zones — local by default, with an optional
per-object-type hosted provider (OpenAI/Claude) if you want one — and nothing here ever touches
Frigate's own database.

![Web report UI demo](docs/images/web-ui-demo.gif)

*The demo above uses synthetic placeholder data (a throwaway local instance, no real camera
footage) — just to show the UI itself in motion. Same recording as an
[MP4](docs/images/web-ui-demo.mp4), if you'd rather watch it with playback controls.*

## What it does

- Listens to Frigate's `frigate/events` MQTT topic and records every tracked object (car, truck,
  person, dog, ...) to Postgres, and separately to `frigate/reviews` to group multiple detections
  Frigate's own tracker considers the same real-world activity (occlusion/re-ID, label flicker)
  into a "visit".
- Fetches each event's snapshot from Frigate (the same best-moment frame Frigate's own UI shows)
  and stores a scaled copy — no image analysis yet at this point. Optionally stores the clip itself
  (per-event and/or per-visit) and sends Telegram notifications (photo/video per event, or one
  summary + video per visit).
- An internal AI-stage poll loop (off by default): `ai_worker.py` sends each event's own cropped
  image to a VLM, using whatever prompt `profiles.yaml` defines for that Frigate object type — a
  vehicle prompt asking for color/body-type/plate, a person prompt asking for a clothing
  description, and so on. Locally-hosted by default, or OpenAI/Claude per object type if you'd
  rather use a hosted provider for one or more types (see
  [`docs/configuration.md`](docs/configuration.md#hosted-vlm-providers-openai--claude)). Frigate's
  own LPR read is kept alongside whatever the VLM says as a cross-check. A visit's own lightbox in
  the web UI shows every one of its linked events' sightings together, plus its own stored video —
  there's no separate visit-level VLM call.
- An optional visit summary stage turns each visit's individual descriptions into one or two
  sentences about the whole visit ("a car parked, then a person walked to the door").
- **Scheduled Telegram reports** (per camera, per time window, per object type): an LLM-written
  summary of a night or a day that calls out anything unusual. They're written from **hourly
  digests** — one short AI summary per camera, object type and hour — so a parked car re-detected
  dozens of times becomes one line, and a whole night fits easily in a small local model's
  context. See [`docs/configuration.md`](docs/configuration.md#scheduled-telegram-reports).
- A read/query/report/AI-queue API on `ingest-worker` (events, visits, sightings, aggregate stats,
  HTML report generation, plus the AI-stage queue mechanics the internal stage uses and n8n or any
  other caller can use instead) and a natural-language
  Q&A workflow sit on top. The static web report UI shown above (`/ui`, no build step) browses the
  same data — Events or Visits view, filters, and a full-screen media viewer with pinch/double-tap/wheel zoom on
  photos and video, swipe or arrow keys between cards.
- A configurable retention sweep deletes data (DB rows and any stored video files) past a set age
  (default 12 months) automatically, plus an ad-hoc purge API for a caller-chosen cutoff.
- An admin dashboard (`/ui/admin`) in five tabs: a read-only **Overview** (subsystem status,
  pipeline progress, features, Frigate stats, storage); **Queue** (a queue manager that retries or
  skips exactly the rows you pick by stage, status, event age, camera and type, with a live
  preview; search-index backfill/rebuild); **Maintenance** (system checks, preview-then-confirm
  retention purge, deleting false alarms); **Reports** (on-demand AI reports for any date range,
  report history, and the hourly digests by day, week or month); and **Profile** (edit
  `profiles.yaml` in the browser with live validation, save with a kept backup, restart). See
  [`docs/web-ui.md`](docs/web-ui.md#admin-dashboard).
- `profiles.yaml` is validated on every start: a mistake stops the service with the exact line and
  a hint instead of a stack trace, and typos are logged with their line number. See
  [`docs/configuration.md`](docs/configuration.md#validating-profilesyaml).

## Documentation

This README covers the overview and quick start. For a deeper, plain-language walkthrough of any
one piece (aimed at readers who haven't necessarily used that tool before), see **[`docs/`](docs/)**:

| Guide | For when you want to understand... |
|---|---|
| [`docs/docker.md`](docs/docker.md) | Docker & Docker Compose basics, this project's compose profiles, everyday commands |
| [`docs/frigate.md`](docs/frigate.md) | The parts of `frigate.conf` this project actually depends on — streams, zones, LPR, recording retention |
| [`docs/n8n.md`](docs/n8n.md) | Importing and wiring up the n8n workflows, credentials, testing before enabling |
| [`docs/configuration.md`](docs/configuration.md) | Every `.env` setting, grouped by feature, with a suggested rollout order |
| [`docs/web-ui.md`](docs/web-ui.md) | A tour of the web report UI shown above |
| [`docs/troubleshooting.md`](docs/troubleshooting.md) | Common "it's not doing what I expected" situations and their fixes |

For the full architectural write-up — every queue stage, API endpoint, and the real production
issues that shaped this design — see [`CLAUDE.md`](CLAUDE.md).

## Architecture

```
Frigate (MQTT frigate/events, every object label: car/truck/person/dog/...
         + frigate/reviews, Frigate's own review/alert grouping)
   │
   ▼
ingest-worker/  (Python, one container)
   - MQTT subscribers -> Postgres (raw_events unfiltered by label, visits from the review stream)
   - Poll loops (snapshot, video, visit-video): claim work race-safely
     (FOR UPDATE SKIP LOCKED), fetch from Frigate, download clips via ffmpeg, store the result,
     fire-and-forget Telegram notifications
   - Applies its own Postgres schema on startup and runs retention cleanup on a schedule
   - FastAPI surface (Swagger UI at :8080/docs): unauthenticated admin/debug endpoints
     (/health, /status, /crop/{id}, /retention/run) plus an X-API-Key-protected API
     (/events, /visits, /sightings, /stats, /reports, /ai-queue/*, /media/video) that n8n and
     other consumers call instead of querying Postgres directly, plus a static web report UI
     at /ui over that same API
   │  (crop_status = 'done')
   ▼
AI stage (ai_worker.py, an internal ingest-worker poll-loop thread, off by
          default -- or a custom n8n workflow/script calling the same /ai-queue/* API instead)
   - claims individual events, calls the VLM with that event's own crop, per profiles.yaml's
     prompt for that object type, writes the sighting back
   │
   ▼
Text-only LLM stages (internal, optional): visit summaries, hourly digests, scheduled
Telegram reports -- all built from the sightings above, never from images
   │
   ▼
Q&A / report workflows (n8n, optional) -- read-only, call ingest-worker's report/query API
```

Three independent retry-with-backoff queue stages live on `raw_events` (snapshot, video, AI) and
two more on `visits` (video, summary) — `ingest-worker` owns all of them mechanically,
including the AI stage's own policy (parallel limit, stale/max-age cutoffs, all tunable in
`profiles.yaml`/`.env`) when using the built-in `ai_worker.py`; an external caller driving the same
`/ai-queue/*` API instead (e.g. a custom n8n workflow) would decide that policy itself via query
params. See [`CLAUDE.md`](CLAUDE.md) for the full write-up of every stage, endpoint, and the
production issues that shaped this design.

## Semantic search — finding things by meaning, not exact words

Every AI-analyzed sighting has a short written description (e.g. `"silver sedan, four-door, no
visible damage, plate reads 7ABC123"` for a vehicle, or `"person in a dark jacket carrying a small
box"` for a person). The plain `GET /events?q=...` search only matches if your search text is a
literal substring of that description — search for `"package"` and a sighting that says `"box"`
instead simply won't show up, even though a human would obviously call that the same thing.

**Semantic search fixes that** by comparing *meaning* instead of *spelling*. Every sighting's
description text is run through an embedding model, which turns the sentence into a list of ~1000
numbers (a "vector") that represents its meaning — sentences with similar meaning end up as nearby
points in that number-space, regardless of which exact words were used. A search query gets turned
into a vector the same way, and the database just finds whichever stored sightings' vectors are
closest to it.

**Example:**

| You search for | It finds sightings whose description actually said |
|---|---|
| `"someone dropping off a delivery"` | `"person carrying a small brown box walks to the front door"` |
| `"a beat-up old pickup"` | `"faded red pickup truck, visible rust on the rear panel"` |
| `"kids playing outside"` | `"two children running across the driveway"` |

None of those share a single matching word with the search text — a plain text search would find
nothing, but semantic search finds them because the *meaning* lines up.

This is exposed as `POST /search/semantic` (send a query, get back the closest-matching sightings
ranked by similarity), and it's also one of the tools the natural-language **Q&A workflow** (n8n)
can reach for on its own — ask it something vague like *"anything unusual in the yard today?"* and
it can fall back to meaning-based search instead of requiring an exact keyword, while something
like *"cars seen last week"* still goes through the normal structured filters (time range,
object type) since that maps cleanly to real fields.

Under the hood, this uses **pgvector** (a Postgres extension), not a separate vector database — the
embeddings live as one more column right alongside everything else in the same `sightings`/
`visit_summaries` tables, so there's no extra service to run or keep in sync. The actual embedding
model is, by default, one more slot on your locally-hosted VLM setup (e.g.
[`llama-slot-proxy`](https://github.com/shuricksumy/llama-slot-proxy)), or OpenAI's own embeddings
API instead (`EMBEDDING_PROVIDER=openai`) — see [`docs/configuration.md`](docs/configuration.md)
for `LLAMA_PROXY_EMBED_PATH`/`EMBEDDING_DIMENSIONS`/`EMBEDDING_PROVIDER`, and
`POST /embeddings/backfill` to fill this in for sightings that already existed before semantic
search was turned on.

## Repository layout

```
frigate/                        # main project folder -- the pipeline + Frigate's own config
  docker-compose.yml             # ONE file, three Compose profiles: pipeline + nvr + mqtt
  .env.example                    # ONE shared template -- covers both stacks below (see comments)
  profiles.yaml                    # internal AI stage's object-type/prompt/model config, bind-mounted
  sql/queue-debug.sql             # manual check/fix/reset queries (raw_events AND visits queues)
  ingest-worker/                  # the Python service, including its static/ web report UI
  mosquitto/                      # optional local MQTT broker (--profile mqtt), for dev/testing
  backup-postgres-projects.sh
  frigate.conf                     # Frigate's own config, read by the "frigate" service/profile
n8n/                             # importable workflow JSON (reports, Q&A -- AI analysis is internal, see ai_worker.py)
docs/                            # plain-language guides -- see Documentation above
```

Despite sharing one `docker-compose.yml`, `pipeline` (postgres-projects + ingest-worker) and `nvr`
(Frigate itself) still deploy to two different hosts — Frigate's stack stays on the camera/NVR
host; the pipeline runs wherever you run n8n. `mqtt` is a third, fully optional profile (a local
Mosquitto broker) for a from-scratch dev stack with no external broker dependency. See
[`docs/docker.md`](docs/docker.md) for the full explanation of how the profiles work.

## Prerequisites

- Frigate **0.16+** (tested on 0.17 and 0.18), with snapshots enabled on the cameras you want
  analyzed and a full-resolution record stream (separate from the low-res detect stream) — clips
  come from the record stream. `lpr.enabled: true` is optional (Frigate's plate read is kept
  alongside the AI description).
- A locally-hosted OpenAI-compatible VLM endpoint (e.g. a `llama.cpp` server, or
  [`llama-slot-proxy`](https://github.com/shuricksumy/llama-slot-proxy) — see Related projects
  below) reachable over HTTP — or, per object type, a hosted provider (OpenAI/Claude) instead, see
  [`docs/configuration.md`](docs/configuration.md#hosted-vlm-providers-openai--claude). Semantic
  search's embedding step is separately configurable to either a local model or OpenAI (Claude has
  no embeddings API), regardless of which provider(s) chat routes to.
- (Optional) An n8n instance, if you want the daily/alerts report emails or the Q&A webhook — not
  required for the core pipeline, which analyzes events internally via `ai_worker.py`.
- Docker + Docker Compose.

## Quick start

1. `cd frigate && cp .env.example .env` and fill in the required values (Postgres password, MQTT
   broker, Frigate's API base URL, an `API_KEY` you make up) — see
   [`docs/configuration.md`](docs/configuration.md) for what everything else does; most settings
   are optional and off by default.
2. `docker compose --profile pipeline up -d` — pulls `ingest-worker`'s image from GHCR (built
   automatically, gated on its test suite passing). See [`docs/docker.md`](docs/docker.md) if
   any of this is new to you.
3. Open `http://<host>:8080/ui` (or `/docs` for the raw API) to confirm it's ingesting and
   cropping real events — see [`docs/web-ui.md`](docs/web-ui.md) for a tour.
4. Turn on AI analysis: set `ai_events_stage_enabled: true` under `defaults` (or per object type)
   in `frigate/profiles.yaml`, and point `LLAMA_PROXY_BASE_URL` (`.env`) at your VLM host —
   `ai_worker.py` then claims cropped events, calls the VLM, and writes each sighting back, no n8n
   required. n8n is optional, for the daily/alerts report emails and the Q&A webhook — see
   [`docs/n8n.md`](docs/n8n.md) if you want those.
5. Separately, if you also need Frigate itself: same `frigate/.env` on the NVR host, then
   `docker compose --profile nvr up -d`. See [`docs/frigate.md`](docs/frigate.md) for the parts of
   `frigate.conf` this project actually depends on.

Something not behaving as expected? [`docs/troubleshooting.md`](docs/troubleshooting.md) covers
the most common situations.

## Going easy on Frigate

Every clip this pipeline fetches (`store_video_*`, or Telegram in `video`/`all` mode) makes Frigate
export a `clip.mp4` with its own ffmpeg job, and Frigate keeps exporting even after the client
gives up. With short timeouts and quick retries those jobs pile up until Frigate stops answering;
this happened in production. Three things guard against it, all set in `profiles.yaml`'s
`defaults:`:

- **Wait for the export.** `video_download_timeout_seconds` (default 120) instead of abandoning
  the request and retrying.
- **Pause while Frigate is down.** With `frigate_health_check: true` (the default), the crop and
  video stages probe Frigate's `/api/version` (`frigate_health_timeout_seconds`, 3s) before
  claiming work, and pause for `frigate_unavailable_backoff_seconds` (60s) when it doesn't answer.
  Work interrupted by an outage goes back to the queue without using up a retry attempt.
- **Ask less often.** For a busy or slow Frigate, a gentler video queue:

  ```yaml
  defaults:
    video_initial_wait_seconds: 60   # first attempt 1 min after the event/visit ends
    video_retry_wait_seconds: 60
    video_max_attempts: 3
    video_max_age_hours: 1           # don't request clips that already rolled out of Frigate
  ```

  With `video_max_age_hours` set, a clip still waiting past that age is marked `skipped` instead
  of staying in the queue forever (for example a batch requeued after an outage).

Keep `video_parallel_limit` × (`video_download_timeout_seconds` + Telegram upload time) below
`stale_minutes` (5 by default), or a slow download is treated as crashed and fetched a second time.
The validator warns about this. See [`docs/configuration.md`](docs/configuration.md) for every key.

## Data retention & privacy

Plate text and clips are treated as semi-sensitive — `ingest-worker` runs a retention sweep
(`RETENTION_MONTHS`, default 12) on its own schedule, deleting both the DB rows and any stored
video files, rather than accumulating data indefinitely. `POST /retention/purge` (also exposed as
checkboxes on the [admin dashboard](docs/web-ui.md#admin-dashboard)) is an ad-hoc counterpart
for purging on a caller-chosen cutoff (dry-run by default) — `only_media=true` (the default) keeps
every row and its AI analysis text/plate reads searchable forever, clearing only the media
categories you choose (video on by default, still-image snapshots off by default);
`only_media=false` deletes the rows entirely. An optional `object_label` and/or `camera` param
scopes either mode to a single Frigate object type and/or camera. See
[`frigate/sql/queue-debug.sql`](frigate/sql/queue-debug.sql) for manual checks/fixes/resets if you
need to inspect or intervene by hand.

## Related projects

This is one project among several in the author's homelab, kept deliberately decoupled from each
other (own containers, own Postgres schema — see `CLAUDE.md`), but designed to plug together:

- [**llama-slot-proxy**](https://github.com/shuricksumy/llama-slot-proxy) — a multi-model
  `llama.cpp` slot proxy, one URL path segment per model (chat/VLM/embedding). This is the
  `LLAMA_PROXY_BASE_URL` this project's AI stage and n8n workflows call for VLM/OCR/embedding
  inference — see [`docs/configuration.md`](docs/configuration.md#internal-ai-stages)
  and `frigate/profiles.yaml`.
- [**llama-service**](https://github.com/shuricksumy/llama-service) — the underlying local LLM
  serving setup this pipeline's VLM/embedding calls ultimately run on.
- [**home-assistant-apps**](https://github.com/shuricksumy/home-assistant-apps) — Home Assistant
  add-ons, including `frigate_yard_stats_proxy`, which serves this project's web report UI as a
  Home Assistant sidebar panel via Ingress. The add-on does no response rewriting: the UI resolves
  every API call relative to its own location, so it works under Ingress' generated sub-path with
  no base-URL setting and no extra configuration on either side — see
  [`docs/configuration.md`](docs/configuration.md#behind-a-reverse-proxy--sub-path-home-assistant-ingress).

## License

MIT — see [LICENSE](LICENSE).
