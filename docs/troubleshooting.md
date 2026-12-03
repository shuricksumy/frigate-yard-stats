# Troubleshooting

A first-things-first checklist for the most common "it's not doing what I expected" situations,
plus how to look under the hood when you need more than this page covers.

## Your two best tools before anything else

```bash
# What is ingest-worker actually doing / logging right now?
docker compose --profile pipeline logs -f ingest-worker

# Is the pipeline even seeing events, and are the three queue stages moving?
curl http://<host>:8080/status
```

`/status` (also linked from Swagger at `/docs`) gives a quick breakdown of how many rows are in
each queue state — if everything's stuck on `new` across the board, the issue is upstream
(MQTT/Frigate); if things are stuck on `processing` or `retry`/`failed`, the issue is in
`ingest-worker` itself or whatever it's calling out to (Frigate's API, the VLM, Telegram).

`frigate/sql/queue-debug.sql` has ready-made queries for a closer look (status breakdowns,
what's in flight, recently failed, force-retry) against both `raw_events` and `visits` — run these
directly against Postgres (`docker compose --profile pipeline exec postgres-projects psql -U
n8n_projects -d home_automation`) when the API-level view isn't enough.

## No events showing up at all

- Confirm Frigate is actually publishing: subscribe to the topic directly
  (`mosquitto_sub -h <broker> -t 'frigate/events'`) and trigger a real detection — if nothing
  arrives here, the problem is Frigate/MQTT, not this project.
- Check `MQTT_HOST`/`MQTT_USERNAME`/`MQTT_PASSWORD` in `.env` match your actual broker, and that
  `ingest-worker`'s logs show a successful MQTT connection on startup, not repeated reconnect
  attempts.
- If you set `CAMERAS` in `.env`, double check the camera name matches Frigate's own name for it
  exactly (case-sensitive) — a camera not on that list is silently never ingested at all, not
  hidden from some later view.

## Events show up but never get a crop image

- Check `/status` or `queue-debug.sql`'s "what's in flight" query — if rows are stuck on
  `crop_status = 'retry'` or `'failed'`, check the logs around that time for the actual error
  (usually a Frigate API call failing).
- Confirm `FRIGATE_API_BASE` is reachable *from the ingest-worker container*, not just from your
  own machine — `docker compose --profile pipeline exec ingest-worker curl -s
  $FRIGATE_API_BASE/api/version` is a quick check.
- A row stuck on `crop_status = 'skipped'` forever is usually correct, not a bug — Frigate can emit
  a full event lifecycle for an object it never actually persisted a snapshot for; there's nothing
  to crop for these no matter how long you wait.
- The stored/displayed/analyzed image is always Frigate's own best-detection-score snapshot
  (`GET /api/events/<id>/snapshot.jpg`) — if it looks wrong (different moment than Frigate's own
  Explore UI shows for that event, wrong resolution), the issue is on Frigate's side (its detect
  stream, or the event hasn't settled yet), not something to tune in `ingest-worker`. If the image
  is too small/large for your VLM, check `ai_image_max_dimension` in `profiles.yaml` (a type's own
  `object_types.<label>` entry, or a profile-wide `defaults:` section, not `.env`) — it only ever
  shrinks the snapshot, never upscales it.

## Events are cropped but never analyzed (`ai_status` stuck on `new`)

This stage is owned by n8n, not `ingest-worker` — see [`n8n.md`](n8n.md):

- Is the Metadata Processor workflow actually **Active** (not just imported)?
- Open its last few executions in n8n and check for errors on the **Claim Next Batch (API)** node
  first (wrong `INGEST_WORKER_HOST`/`PORT`, or a missing/wrong `X-API-Key`) — if that node succeeds
  but returns an empty list every time, nothing is eligible yet (still cropping) or your
  `max_age_hours` query param is excluding a backlog that's older than expected.
- If that node succeeds but a later VLM call node fails, the issue is your VLM endpoint
  (`REPLACE_WITH_VLM_HOST`/`PORT`), not this project.
- If you're using the internal AI stage instead (`ai_events_stage_enabled`, configured in
  `profiles.yaml`, not `.env`) and one object type never gets analyzed while others do, check that
  type's `profiles.yaml` entry (and any profile-wide `defaults:` section) for the actual resolved
  value — or that it has an entry in `profiles.yaml` at all; a label with no entry is never claimed
  by this stage, by design.

## Video never gets stored

- Confirm `store_video_events` (per-event) or `store_video_alerts` (per-visit) actually resolves to `true`
  for that object type in `profiles.yaml` (a type's own entry, or a profile-wide `defaults:`
  section) — these are configured entirely in `profiles.yaml`, not `.env` — and that you restarted
  the container after editing it (`docker compose restart ingest-worker`, not `up -d` — see
  [`docker.md`](docker.md)'s troubleshooting section for why `up -d` alone won't pick up a
  `profiles.yaml` edit).
- Check the relevant bind-mount directory actually exists and is writable
  (`VIDEO_STORAGE_EVENTS_PATH`/`VIDEO_STORAGE_ALERTS_HOST_PATH` on the host).
- A row permanently stuck on `video_status = 'failed'` after using up its retry attempts is often
  Frigate's recording buffer having already rolled the clip off before `ingest-worker` got to it —
  see [`frigate.md`](frigate.md)'s retention section. Raising `record.continuous.days` (per-camera
  in `frigate.conf`) or lowering `video_max_age_hours` (a technical tuning knob in `profiles.yaml`'s
  `defaults:`, not `.env` — so a backlogged row gives up sooner instead of burning attempts on a
  clip that's already gone) are the two real levers here.

## Frigate turns `unhealthy` / crop and video requests time out

Symptoms: `docker ps` shows Frigate as `(unhealthy)`, Frigate's own log repeats
`upstream timed out ... subrequest: "/auth"` for `GET /api/version`, and `ingest-worker` logs
`Read timed out` for `/api/events/<id>` or `clip.mp4`. Inside Frigate, `pgrep -c ffmpeg` shows far
more ffmpeg processes than you have cameras.

Cause: every `clip.mp4` request makes Frigate export the clip with ffmpeg, and Frigate keeps
running that export after the client disconnects. If clip requests time out and are retried, the
abandoned exports pile up until Frigate's API has no free workers left, and even its own
healthcheck fails.

- Recover: `docker stop ingest-worker`, `docker restart frigate`, wait for `(healthy)`, then start
  `ingest-worker` again.
- Prevent: keep `video_download_timeout_seconds` (default `120`) long enough for Frigate to export
  a clip under load, and leave `frigate_health_check` on (default) so the crop/video stages pause
  while Frigate isn't answering. Raising `video_initial_wait_seconds` (e.g. `60`) also helps, since
  a clip whose last minutes are still being recorded is slower to export. See
  [configuration.md](configuration.md#video-storage).
- While Frigate is down, rows go back to `retry` without using up an attempt
  (`ingest-worker` logs `deferred ... Frigate API not answering`), so they're processed once
  Frigate recovers rather than ending up `failed`.

## Event images never get stored (`store_event_images` on, but `raw_events.image_path` stays null)

This project used to have a separate "alert stage" that gathered and could optionally store its
own high-res crops per visit — that stage has since been removed entirely, along with its
`STORE_ALERT_IMAGES` option. The events stage's own full-resolution crop (`crop.crop_event`, always
built regardless of this setting) is what `store_event_images` now persists. If it's on for an
object type but `raw_events.image_path` stays null for that type's events:

- Check that `EVENT_IMAGES_STORAGE_HOST_PATH` is actually bind-mounted and writable in
  `docker-compose.yml` (same check as the video paths above) — a disk-write failure here is logged
  but swallowed, non-fatal to the crop stage itself, so a full/misconfigured mount fails silently
  from the pipeline's own point of view; check `ingest-worker`'s logs for a "Failed to persist
  event image to disk" warning.
- Confirm `store_event_images` actually resolves to `true` for that object type (a type's own
  entry, or a profile-wide `defaults:` section) — same resolution mechanism as `store_video_events`.

## Telegram messages never arrive

- Confirm `telegram_events_mode`/`telegram_alerts_mode` (whichever you expect) resolves to `image`,
  `video`, or `all` for that object type in `profiles.yaml` (a type's own entry, or a profile-wide
  `defaults:` section) — not left at the hardcoded default `none` — and that it actually covers
  what you're waiting for (`video` alone does not also send the photo/summary; only `all` sends
  both). These are configured entirely in `profiles.yaml`, not `.env`. Also confirm
  `TELEGRAM_BOT_TOKEN`/`TELEGRAM_CHAT_ID` (still plain `.env` settings) are both real values, not
  the `changeme` placeholder.
- Message your bot at least once first — Telegram bots can't message a chat that's never
  messaged them (see [`configuration.md`](configuration.md#telegram-notifications) for the
  bot-creation steps).
- A Telegram failure never blocks or fails the crop/video/alert-analysis pipeline itself by design — check
  `ingest-worker`'s logs for a warning around the time you expected a message, rather than assuming
  the whole pipeline is broken because a notification didn't show up.

## Starting over

If you want to wipe everything and let `ingest-worker` rebuild its schema from scratch (e.g. after
significant testing, or moving to a fresh production instance):

```bash
cd frigate
docker compose --profile pipeline down
rm -rf ./postgres-projects   # this is a bind-mounted host directory, not a named Docker volume
docker compose --profile pipeline up -d
```

`ingest-worker` applies `schema.sql` on every startup (idempotent — safe to run against either a
brand new or an already-populated database), so a completely empty Postgres just gets initialized
fresh with no extra steps. This is destructive — it deletes all recorded history, not just queue
state — so only do this on data you're fine losing.
