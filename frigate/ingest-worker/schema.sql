-- Applied on every ingest-worker startup (idempotent -- CREATE ... IF NOT EXISTS throughout), so a
-- brand new Postgres instance is ready with no manual `psql -f` step. This file was consolidated
-- from its incremental ALTER-based migration history into a single clean baseline (the project's
-- one production instance was reset from scratch at the same time) -- any *future* column/table
-- change should still follow the old idiom (ALTER TABLE ... ADD COLUMN IF NOT EXISTS, added below
-- rather than edited into the CREATE TABLE blocks) so this file stays safe to re-apply against a
-- live, already-populated database.

CREATE SCHEMA IF NOT EXISTS yard_stats;

-- Backs sightings.embedding/visit_summaries.embedding (see below) -- requires the
-- pgvector/pgvector:pg16 Postgres image (see docker-compose.yml's postgres-projects service);
-- plain postgres:16 doesn't ship this extension's .so.
CREATE EXTENSION IF NOT EXISTS vector;

-- One row per Frigate review/alert segment (frigate/reviews MQTT topic) -- groups the raw_events
-- det_ids Frigate's own tracker considers the same real-world activity (occlusion handling,
-- re-ID, label flicker e.g. car -> truck mid-track). Populated by db.record_visit. See CLAUDE.md's
-- "Visit grouping via Frigate's review/alert stream" section for the full picture.
CREATE TABLE IF NOT EXISTS yard_stats.visits (
  id SERIAL PRIMARY KEY,
  zone TEXT,
  objects TEXT,
  start_ts TIMESTAMPTZ NOT NULL,
  end_ts TIMESTAMPTZ NOT NULL,
  cameras TEXT,
  camera_count INTEGER,
  -- Fourth queue stage (STORE_VIDEO_ALERTS) -- one clip per visit's whole start_ts->end_ts span,
  -- independent of whether any of its linked raw_events also has its own per-event video. Same
  -- shape as raw_events.video_status below. See alert_video_worker.py.
  video_status TEXT NOT NULL DEFAULT 'new'
    CHECK (video_status IN ('new', 'processing', 'retry', 'failed', 'done', 'skipped')),
  video_status_changed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  video_attempt_count INTEGER NOT NULL DEFAULT 0,
  -- Only the filesystem path is stored here -- the file itself lives on disk only
  -- (VIDEO_STORAGE_PATH_ALERTS), never in Postgres.
  video_path TEXT,
  -- Durable reply-threading target for the visit's video/summary Telegram messages
  -- (TELEGRAM_ALERTS_MODE) -- same idea as raw_events.telegram_photo_message_id below.
  telegram_photo_message_id BIGINT,
  -- Frigate's own review "best frame" timestamp -- stored for reference only, not read by any
  -- code path.
  thumb_time DOUBLE PRECISION,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_visits_zone_ts ON yard_stats.visits (zone, start_ts);
CREATE INDEX IF NOT EXISTS idx_visits_video_status ON yard_stats.visits (video_status);

-- Removed features' leftover schema, dropped (CLAUDE.md's "Alert AI stage (removed)" / "Visit
-- preview (removed)" sections): the visit preview grid/GIF stage (crop_image_base64,
-- preview_gif_base64, thumb_crop_*) and the alert AI stage (alert_ai_*, alert_image_paths, and the
-- visit_sightings table further below). Nothing has read or written any of these since those
-- features were removed. IF EXISTS throughout, so this is a no-op on a fresh database and on every
-- startup after the first one that drops them. DROP COLUMN also drops the columns' own indexes
-- (idx_visits_thumb_crop_status/idx_visits_alert_ai_status). Destroys historical data
-- permanently -- take a backup (backup-postgres-projects.sh) before deploying the first image
-- that contains this.
ALTER TABLE yard_stats.visits
  DROP COLUMN IF EXISTS crop_image_base64,
  DROP COLUMN IF EXISTS preview_gif_base64,
  DROP COLUMN IF EXISTS thumb_crop_status,
  DROP COLUMN IF EXISTS thumb_crop_status_changed_at,
  DROP COLUMN IF EXISTS thumb_crop_attempt_count,
  DROP COLUMN IF EXISTS alert_ai_status,
  DROP COLUMN IF EXISTS alert_ai_status_changed_at,
  DROP COLUMN IF EXISTS alert_ai_attempt_count,
  DROP COLUMN IF EXISTS alert_image_paths;

-- Visit summary stage (visit_summary_worker.py, profiles.yaml's top-level visit_summary: block) --
-- a NEW, active stage (not deprecated like the two blocks above): once every raw_event linked to a
-- visit has settled its own ai_status (done/skipped/failed -- see claim_visit_summary_batch), this
-- synthesizes one text summary from all of the visit's already-produced per-event sightings
-- (yard_stats.visit_summaries below), not a second image-analysis pass. Same
-- new -> processing -> retry/failed -> done shape as every other queue stage, plus 'skipped' for
-- a visit whose linked events produced no sighting text at all to summarize.
ALTER TABLE yard_stats.visits ADD COLUMN IF NOT EXISTS summary_status TEXT NOT NULL DEFAULT 'new'
  CHECK (summary_status IN ('new', 'processing', 'retry', 'failed', 'done', 'skipped'));
ALTER TABLE yard_stats.visits ADD COLUMN IF NOT EXISTS summary_status_changed_at TIMESTAMPTZ NOT NULL DEFAULT now();
ALTER TABLE yard_stats.visits ADD COLUMN IF NOT EXISTS summary_attempt_count INTEGER NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS idx_visits_summary_status ON yard_stats.visits (summary_status);

-- One row per Frigate "end" event, any label (car/truck/person/dog/...). Carries three
-- independent queue state machines -- crop_status/video_status owned directly by ingest-worker,
-- ai_status owned by n8n via ingest-worker's /ai-queue/* API -- see CLAUDE.md's "Architecture"
-- section for the full write-up of who owns which and why. All three share the same shape:
-- new -> processing -> retry/failed -> done, plus 'skipped' for a state a row can start in but
-- never needs to leave (crop_status: has_snapshot=false at ingest time; video_status: neither
-- storage nor Telegram wants a video for this type at ingest time; ai_status: also
-- has_snapshot=false at ingest time -- a row that can never get
-- a crop can never satisfy claim_ai_batch's crop_status='done' requirement either, so it would
-- otherwise sit at ai_status='new' forever, indistinguishable from a row genuinely waiting on
-- capacity).
CREATE TABLE IF NOT EXISTS yard_stats.raw_events (
  id SERIAL PRIMARY KEY,
  camera TEXT NOT NULL,
  zone TEXT,
  objects TEXT,
  start_ts TIMESTAMPTZ NOT NULL,
  end_ts TIMESTAMPTZ NOT NULL,
  det_id TEXT,
  has_clip BOOLEAN,
  has_snapshot BOOLEAN,
  crop_status TEXT NOT NULL DEFAULT 'new'
    CHECK (crop_status IN ('new', 'processing', 'retry', 'failed', 'done', 'skipped')),
  crop_status_changed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  crop_attempt_count INTEGER NOT NULL DEFAULT 0,
  ai_status TEXT NOT NULL DEFAULT 'new'
    CHECK (ai_status IN ('new', 'processing', 'retry', 'failed', 'done', 'skipped')),
  ai_status_changed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  ai_attempt_count INTEGER NOT NULL DEFAULT 0,
  video_status TEXT NOT NULL DEFAULT 'new'
    CHECK (video_status IN ('new', 'processing', 'retry', 'failed', 'done', 'skipped')),
  video_status_changed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  video_attempt_count INTEGER NOT NULL DEFAULT 0,
  -- Only the filesystem path is stored here -- the file itself lives on disk only
  -- (VIDEO_STORAGE_PATH), never in Postgres.
  video_path TEXT,
  -- The exact cropped JPEG (base64) ingest-worker produced for this event -- lives here (not the
  -- sightings tables) since it's produced before AI analysis and is label-agnostic. This is
  -- always a downscale (crop.py's scale_image_base64) of the full-resolution crop crop.crop_event
  -- itself built -- see image_path below for the full-resolution original.
  crop_image_base64 TEXT,
  -- Captured from the same Frigate API fetch used to get the crop region -- the settled/final LPR
  -- read and detection score, not the live MQTT "end" payload's values (sub_label in particular
  -- can resolve after the event first fires). Kept here so n8n's AI stage never calls Frigate's
  -- API itself.
  sub_label TEXT,
  score DOUBLE PRECISION,
  -- Durable equivalent of an in-memory pendingReplies map -- lets the later video Telegram send
  -- reply-thread onto the earlier photo send, even across a service restart.
  telegram_photo_message_id BIGINT,
  -- Links this event to the visits row Frigate's own review/alert stream grouped it into -- set by
  -- db.record_visit once the review closes (not at ingest time, since a review can close well
  -- after the event itself).
  reconciled BOOLEAN NOT NULL DEFAULT false,
  visit_id INTEGER REFERENCES yard_stats.visits(id),
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_raw_events_reconciled ON yard_stats.raw_events (reconciled);
CREATE INDEX IF NOT EXISTS idx_raw_events_zone_ts ON yard_stats.raw_events (zone, start_ts);
CREATE INDEX IF NOT EXISTS idx_raw_events_has_snapshot ON yard_stats.raw_events (has_snapshot);
CREATE INDEX IF NOT EXISTS idx_raw_events_crop_status ON yard_stats.raw_events (crop_status);
CREATE INDEX IF NOT EXISTS idx_raw_events_ai_status ON yard_stats.raw_events (ai_status);
CREATE INDEX IF NOT EXISTS idx_raw_events_video_status ON yard_stats.raw_events (video_status);
CREATE INDEX IF NOT EXISTS idx_raw_events_visit_id ON yard_stats.raw_events (visit_id);

-- Indexes matching the queries this table actually gets hit with, added after the ones above.
--
-- The pre-existing idx_raw_events_zone_ts leads on `zone`, which no read path filters by -- so it
-- can't serve the browsing query at all. GET /events (db._build_events_query, the web UI's main
-- view and the busiest read here) filters `start_ts` as a range plus an optional camera, and
-- always ORDER BY start_ts DESC.
CREATE INDEX IF NOT EXISTS idx_raw_events_start_ts ON yard_stats.raw_events (start_ts DESC);
CREATE INDEX IF NOT EXISTS idx_raw_events_camera_start_ts ON yard_stats.raw_events (camera, start_ts DESC);
-- The three claim functions each filter on their own status column and then take the NEWEST rows
-- (ORDER BY created_at DESC -- see claim_next_batch's comment for why newest-first). The
-- single-column status indexes above narrow the rows but leave the ordering to a sort; these
-- composites let the claim read straight down the index instead. Matters most for crop, which is
-- the first stage and so carries the deepest backlog when anything falls behind (confirmed in
-- production: the crop backlog reached five digits).
CREATE INDEX IF NOT EXISTS idx_raw_events_crop_status_created
  ON yard_stats.raw_events (crop_status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_raw_events_ai_status_created
  ON yard_stats.raw_events (ai_status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_raw_events_video_status_created
  ON yard_stats.raw_events (video_status, created_at DESC);

-- Optional filesystem path to the full-resolution version of the same event's crop
-- (STORE_EVENT_IMAGES/store_event_images, see event_images.py) -- only the path lives here, the
-- JPEG bytes live under EVENT_IMAGES_STORAGE_PATH on disk, never in Postgres. NULL until the crop
-- stage has both run and had this option enabled for the event's own object type. Added after the
-- initial baseline, so (per this file's own convention at the top) this is an ALTER TABLE, not
-- part of the CREATE TABLE block above -- that block only takes effect for a brand-new table.
ALTER TABLE yard_stats.raw_events ADD COLUMN IF NOT EXISTS image_path TEXT;

-- Widens ai_status's CHECK constraint to allow 'skipped' -- CREATE TABLE IF NOT EXISTS above only
-- takes effect for a brand new table, so an already-deployed database's constraint (added before
-- 'skipped' was a valid ai_status) needs this explicit widen. Safe to re-run every startup: DROP
-- IF EXISTS is a no-op once the constraint is already named as below, and re-adding an identical
-- CHECK is idempotent (Postgres re-validates existing rows against it, cheap at this project's
-- scale). The auto-generated name for an inline CHECK on a freshly-created table would already be
-- this same "<table>_<column>_check" form, so this also matches what CREATE TABLE would have named
-- it on a brand new database -- nothing to drop there, ADD CONSTRAINT just succeeds directly.
ALTER TABLE yard_stats.raw_events DROP CONSTRAINT IF EXISTS raw_events_ai_status_check;
ALTER TABLE yard_stats.raw_events ADD CONSTRAINT raw_events_ai_status_check
  CHECK (ai_status IN ('new', 'processing', 'retry', 'failed', 'done', 'skipped'));

-- One-time-ish backfill for rows inserted before ai_status='skipped' existed -- a row whose crop
-- was never possible (has_snapshot=false at ingest) but was inserted under the old code sits at
-- ai_status='new' forever (claim_ai_batch's crop_status='done' requirement can never be satisfied
-- for it), indistinguishable on the admin dashboard from a row genuinely waiting on capacity.
-- Confirmed live: crop_status='skipped' rows accounted for the large majority of a reported
-- ai_status='new' backlog. Safe to re-run every startup -- it's a no-op once caught up, since new
-- rows are now inserted with the correct initial ai_status directly (see insert_raw_event).
UPDATE yard_stats.raw_events SET ai_status = 'skipped', ai_status_changed_at = now()
  WHERE ai_status = 'new' AND crop_status = 'skipped';

-- One row per AI-analyzed event, ANY object type (car/truck/person/dog/whatever profiles.yaml has
-- a prompt for) -- deliberately universal, no per-type columns/tables. object_label carries the
-- actual Frigate label so many different types can share this one table while staying
-- distinguishable in queries/stats/search; description is the VLM's own free-text answer to
-- whatever event_prompt profiles.yaml configured for that label -- the prompt itself decides
-- what's worth mentioning (color, plate, breed, clothing, whatever), not a fixed set of columns.
-- Replaces the former vehicle_sightings/person_sightings split (see CLAUDE.md's "Universal
-- sightings" section for why) -- deliberately not migrated, this project's data was reset from
-- scratch at the same time, matching this file's own established precedent for a breaking change.
CREATE TABLE IF NOT EXISTS yard_stats.sightings (
  id SERIAL PRIMARY KEY,
  raw_event_id INTEGER REFERENCES yard_stats.raw_events(id),
  object_label TEXT,
  description TEXT,
  created_at TIMESTAMPTZ DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_sightings_raw_event ON yard_stats.sightings (raw_event_id);
CREATE INDEX IF NOT EXISTS idx_sightings_object_label ON yard_stats.sightings (object_label);

-- Backed the removed alert AI stage -- see the DROP COLUMN block near the top of this file.
DROP TABLE IF EXISTS yard_stats.visit_sightings;

-- One row per visit-summary-analyzed visit (visit_summary_worker.py) -- a synthesized text summary
-- built from all of the visit's own already-produced per-event sightings (see
-- db.get_sightings_for_visit), not a second image-analysis pass the way the now-removed alert AI
-- stage's (since dropped) visit_sightings table was. No object_label column (unlike sightings) --
-- a whole-visit summary isn't tied to one type, since a visit can group several distinct ones.
CREATE TABLE IF NOT EXISTS yard_stats.visit_summaries (
  id SERIAL PRIMARY KEY,
  visit_id INTEGER REFERENCES yard_stats.visits(id),
  summary TEXT,
  created_at TIMESTAMPTZ DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_visit_summaries_visit ON yard_stats.visit_summaries (visit_id);

-- Semantic search over AI-written sighting text, embedded via whatever model is loaded behind
-- LLAMA_PROXY_EMBED_PATH (Qwen3-Embedding-0.6B-GGUF, 1024 dims, in this deployment). Nullable:
-- only newly-analyzed sightings get one; existing rows stay searchable by every other filter, just
-- not semantically, until/unless backfilled. HNSW (not ivfflat) since it needs no existing rows to
-- "train" on, so it's safe to create immediately against a column that starts empty.
--
-- __EMBEDDING_DIMENSIONS__ is a template placeholder, substituted by db.ensure_schema() from
-- config.EMBEDDING_DIMENSIONS (env var, default 1024) before this file is executed -- this file is
-- never run directly against psql with the placeholder still in it. This ADD COLUMN only sizes a
-- brand new column correctly; widening an *existing* column to a new dimension after a model swap
-- is handled separately by db._ensure_embedding_dimension() (conditional on the current dimension
-- actually differing -- unlike this file's other statements, that ALTER can't safely be
-- unconditional/idempotent, since it clears the column's data).
ALTER TABLE yard_stats.sightings ADD COLUMN IF NOT EXISTS embedding vector(__EMBEDDING_DIMENSIONS__);
ALTER TABLE yard_stats.visit_summaries ADD COLUMN IF NOT EXISTS embedding vector(__EMBEDDING_DIMENSIONS__);
CREATE INDEX IF NOT EXISTS idx_sightings_embedding ON yard_stats.sightings
  USING hnsw (embedding vector_cosine_ops);
CREATE INDEX IF NOT EXISTS idx_visit_summaries_embedding ON yard_stats.visit_summaries
  USING hnsw (embedding vector_cosine_ops);

-- Full-text keyword search for the Search tab (db.semantic_search_combined) -- replaces a
-- `description ~* '\yword\y'` regex fallback that could use no index and treated a multi-word
-- query as one exact adjacent phrase. Generated + STORED, so every insert/update keeps it in sync
-- with no application code involved; 'english' gives stemming (dogs -> dog) and stop-word removal.
-- Adding a STORED generated column rewrites the table once -- cheap here, these tables hold short
-- text only (no images). GET /events / GET /visits' `q` filter deliberately stays a substring
-- ILIKE: whole-word matching would break partial plate searches (e.g. "10MO" for "10MO407").
ALTER TABLE yard_stats.sightings ADD COLUMN IF NOT EXISTS description_tsv tsvector
  GENERATED ALWAYS AS (to_tsvector('english', coalesce(description, ''))) STORED;
CREATE INDEX IF NOT EXISTS idx_sightings_description_tsv ON yard_stats.sightings USING gin (description_tsv);
ALTER TABLE yard_stats.visit_summaries ADD COLUMN IF NOT EXISTS summary_tsv tsvector
  GENERATED ALWAYS AS (to_tsvector('english', coalesce(summary, ''))) STORED;
CREATE INDEX IF NOT EXISTS idx_visit_summaries_summary_tsv ON yard_stats.visit_summaries USING gin (summary_tsv);

-- Scheduled Telegram reports (scheduled_reports.py) -- one row per report actually generated: a
-- (report group, schedule, camera, window) combination. The UNIQUE key is what makes sending
-- exactly-once across restarts and overlapping poll ticks: a report is "claimed" by inserting its
-- row (db.claim_scheduled_report, INSERT ... ON CONFLICT), so a second attempt for the same window
-- finds the row instead of generating a duplicate. Same status shape as every queue stage.
-- group_key names which object types the report covers ("all" = every type on the defaults:
-- schedule/prompt, or e.g. "person" / "car+truck" for types with their own); camera is '*' for a
-- report that spans every camera (per_camera: false).
CREATE TABLE IF NOT EXISTS yard_stats.scheduled_reports (
  id SERIAL PRIMARY KEY,
  group_key TEXT NOT NULL,
  schedule_name TEXT NOT NULL,
  camera TEXT NOT NULL,
  window_start TIMESTAMPTZ NOT NULL,
  window_end TIMESTAMPTZ NOT NULL,
  status TEXT NOT NULL DEFAULT 'processing'
    CHECK (status IN ('processing', 'retry', 'failed', 'done', 'skipped')),
  status_changed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  attempt_count INTEGER NOT NULL DEFAULT 0,
  report_text TEXT,
  telegram_message_id BIGINT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (group_key, schedule_name, camera, window_start)
);
CREATE INDEX IF NOT EXISTS idx_scheduled_reports_created ON yard_stats.scheduled_reports (created_at DESC);
-- What a scheduled report was built from, e.g. "18 hourly summaries + 6 individual sightings".
ALTER TABLE yard_stats.scheduled_reports ADD COLUMN IF NOT EXISTS input_info TEXT;

-- Hourly digests (hourly_summaries.py): one short LLM-written summary per camera x object type x
-- hour, built a little after each hour closes while reports are enabled. Scheduled reports are
-- written from these instead of from every raw sighting -- a parked car re-detected 30 times an
-- hour becomes one line. hour_start is a UTC hour boundary. sighting_count is how many sightings
-- the digest was built from: when more arrive later (a late AI analysis) the digest is redone.
CREATE TABLE IF NOT EXISTS yard_stats.hourly_summaries (
  id SERIAL PRIMARY KEY,
  camera TEXT NOT NULL,
  object_type TEXT NOT NULL,
  hour_start TIMESTAMPTZ NOT NULL,
  status TEXT NOT NULL DEFAULT 'processing'
    CHECK (status IN ('processing', 'retry', 'failed', 'done', 'skipped')),
  status_changed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  attempt_count INTEGER NOT NULL DEFAULT 0,
  event_count INTEGER NOT NULL DEFAULT 0,
  sighting_count INTEGER NOT NULL DEFAULT 0,
  summary TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (camera, object_type, hour_start)
);
CREATE INDEX IF NOT EXISTS idx_hourly_summaries_hour ON yard_stats.hourly_summaries (hour_start DESC);

-- profiles.yaml versions saved from the admin page's Profile tab (profile_store.py): the file's
-- previous content is stored here before every save, so a bad edit can be rolled back from the UI.
-- Only the newest PROFILE_VERSIONS_KEEP rows are kept.
CREATE TABLE IF NOT EXISTS yard_stats.profile_versions (
  id SERIAL PRIMARY KEY,
  content TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  note TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_profile_versions_created ON yard_stats.profile_versions (created_at DESC);
