# The web report UI, a tour

`ingest-worker` serves a small static web page at `http://<host>:8080/ui` — no separate service,
no build step (plain HTML/CSS + [Alpine.js](https://alpinejs.dev), vendored locally so nothing
loads from a CDN). It reads the exact same API n8n and everything else uses; it isn't a special
privileged view into the database.

It also works unchanged behind a reverse proxy that serves it under a sub-path — including as a
**Home Assistant sidebar panel**, via the `frigate_yard_stats_proxy` add-on in
[home-assistant-apps](https://github.com/shuricksumy/home-assistant-apps). Nothing to configure on
either side; see
[`configuration.md`](configuration.md#behind-a-reverse-proxy--sub-path-home-assistant-ingress)
for why.

## Logging in

The first time you open `/ui`, it asks for your API key (the same `API_KEY` value from `.env`).
It validates that key against the API once, then stores it in a cookie so you don't need to
re-enter it — "Change API key" in the header logs out and clears that cookie.

## Events, Visits, and Search

A toggle at the top switches the whole page between three views:

- **Events** — one card per Frigate detection (`raw_events`), the most granular view.
- **Visits** — one card per Frigate review/alert (`visits`) — multiple detections Frigate's own
  tracker considers the same real-world activity (occlusion, re-ID, label flicker) collapsed into
  one card, with an "N events grouped" badge when it bundled more than one.
- **Search** — ask a free-text question ("red pickup truck backing into the driveway") and get
  back a ranked grid of the most semantically similar sightings, across both events and visits at
  once. See "Search" below.

Switching views resets the filter bar back to defaults — a filter that only makes sense in one
view (see below) doesn't silently keep applying once you can't see it anymore.

## Filtering

The simple filter bar has:

- **Search AI analysis** — free-text search across whatever the VLM wrote (color, plate, notable
  features, description...) for any already-analyzed sighting. Works in both views.
- **Time range** — a quick preset (last 1/3/6/12/24 hours).
- **Camera** — populated live from whatever cameras actually have data, not a fixed config list.

**Advanced filters** (toggle to reveal) adds From/To date pickers (override the Time range preset
when set), Type (object label), and — Events view only — AI status. Camera moves down to sit
after Type (and after AI status on the Events tab) while Advanced is open, rather than staying in
its simple-mode spot.

Every filter except the free-text Search box applies the instant you change it — no separate
"Search" click needed for a dropdown or date picker.

## Search

The Search tab reuses the same "Search AI analysis" text box — its label changes to "Ask about
your yard" while this tab is active — but instead of an exact substring match, it embeds your
query text server-side (`POST /search`, via `ingest-worker`'s configured embedding backend) and
ranks sightings by semantic similarity (cosine distance), same idea as the `semantic_search`
tool the n8n Q&A agent already uses, just reachable directly from the browser with no agent in
the loop. Time range/Camera/From-To/Type still apply exactly as they do on the other two tabs;
AI status doesn't apply here (hidden, same as on the Visits tab) since a search result already
implies AI analysis exists.

Results are a flat, ranked grid — most relevant first, no "page 2" concept — spanning both
per-event sightings and per-visit summaries together (there's no separate toggle for
"just events" or "just visits" in the UI). Click a result to open the same viewer the
Events/Visits tabs use, whether it's an event or a visit under the hood. If the embedding backend
is unreachable or misconfigured, an error banner explains why instead of silently showing an empty
grid. Each card shows a rough **match %** badge (hover for the exact cosine distance) — a
human-friendly stand-in for how confident the match is, not a calibrated probability.

A query with fewer genuinely relevant sightings than the page size can otherwise pad itself out
with weak, barely-related filler once it runs out of real matches. The **Precision** dropdown
(simple view) controls a relevance cutoff: **High precision** (default) drops anything past a
fairly strict distance threshold, **Balanced** is more lenient, and **Show everything** disables
the cutoff entirely (today's original behavior). A cutoff never hides a sighting that literally
contains your query word, even past the threshold — so searching "dog" still surfaces a mostly
unrelated sentence that happens to mention a dog in passing. Advanced mode swaps the dropdown for
a **Precision (exact)** number field if you want to dial in the exact cutoff value yourself.

## Opening a card

Click any card to open the viewer (the "lightbox"). On a phone it fills the screen: media on top,
details below. On a wide screen the media sits on the left and the details in a panel on the right.

If a row has both artifacts, a **Video / Photo** switch in the top bar flips between them:

- **Video**: the stored clip, if `STORE_VIDEO_EVENTS`/`STORE_VIDEO_ALERTS` downloaded one. It
  starts muted and looping, with its own control bar under the picture: play/pause, a seek
  slider, the time, a speed button (1× → 2× → 4× → 0.5×) and mute. Range requests are supported,
  so seeking works at any point.
- **Photo**: the still crop. For a visit this is the representative event's own crop, since a
  visit has no stored image of its own.

Video opens by default when there is one; the switch only appears when there's something to
switch to.

**Zoom and pan work the same on the photo and the video:**

| | Phone / tablet | Mouse / keyboard |
|---|---|---|
| Zoom | pinch, or double-tap a spot (again to reset) | scroll wheel, or double-click a spot; `+` / `-` / `0` |
| Pan when zoomed | drag with one finger | drag |
| Next / previous card | swipe left / right (when not zoomed) | `←` / `→`, or the side arrows |
| Play / pause video | single tap | `Space` or `K` |
| Close | swipe down (when not zoomed), or `×` | `Esc` |
| Full screen | ⛶ button | `F` |

The −/%/+ buttons in the bottom corner show the current zoom (up to 800%) and work everywhere.
Zoom stays inside the picture's edges, so you can't lose it off-screen. A short hint about the
gestures shows the first few times you open the viewer. Next/previous steps through the cards of
whatever list you opened from (Events, Visits or Search results); the counter shows where you are.

Below the media, once AI analysis has finished, you'll see the AI's description as a single line of
plain text (whatever the VLM said in response to that object type's prompt — color/body
type/plate for a car, clothing/activity for a person, or anything at all for any other label you've
configured — there's no per-field table, just the model's own words). On the Events tab this is
always the event's own analysis (`AI_EVENTS_STAGE_ENABLED`). On the Visits tab, you'll see one
block per sighting linked to that visit — a visit that grouped several distinct object types (e.g.
a car and a person) shows each one's own sighting, labeled separately, rather than picking just
one. (A visit used to also have its own separate "alert-stage" analysis, from a series of high-res
crops gathered fresh per visit — that stage has since been removed entirely; the "Connected
events" strip below now covers the same ground, since every linked event is already individually
analyzed.)

If the **visit summary** stage (`visit_summary_worker.py`, off by default — see
[`configuration.md`](configuration.md#visit-summary-stage)) is enabled and has finished for that
visit, a "Visit summary" block appears above the per-event sightings — one or two sentences
synthesizing everything the visit's own individually-analyzed events already described (e.g. "a car
arrived and parked, then a person got out and approached the door"), rather than one more
individual sighting to read separately. Events-tab lightboxes never show this block — it only ever
applies to a visit as a whole.

On the Visits tab specifically, below that a "Connected events" strip shows every individual
det_id Frigate's own tracker grouped into that visit (not just the deduped sighting(s) above) —
small thumbnails in chronological order, each clickable to jump straight into that specific
event's own lightbox. The strip stays visible and clickable even after you've drilled into one of
those events, so you can jump directly between siblings without bouncing back through the visit
each time — whichever one is currently open gets a highlighted border. A "← Back to alert" link
returns you to the visit's own representative view (its stored video, visit summary, and every
linked sighting) whenever you want it.

The download button in the top bar grabs whichever of video/photo is currently on screen.

## What the badges mean

- **`ai: <status>`** — `new` (not analyzed yet), `processing` (being analyzed right
  now), `retry` (a previous attempt didn't finish cleanly, will be picked up again), `failed`
  (gave up after repeated errors), `done` (a sighting exists — click the card to see it), `skipped`
  (this event never had a snapshot to crop in the first place — Frigate detected it but never
  persisted a real event for it, so there's nothing to analyze regardless of how long you wait).
- **`video`** — this row has a stored clip available.
- **`N events grouped`** (Visits view only) — how many individual detections Frigate's tracker
  bundled into this one visit.

## Paging

Prev/Next buttons below the grid step through results; the label between them shows
`<page> / <total pages>` (e.g. `2 / 5`), computed from the total row count matching your current
filters — not just "there might be more data" from a full page of results. The Search tab has no
pager — it's a fixed-size ranked top-N grid, not a browsable list.

## Auto-refresh

Off by default, so the grid stays put while you browse. Tick the **Auto-refresh** checkbox next to
the Search button to reload the current page every 15 seconds, for watching activity come in live.

## Admin dashboard

A separate page at `/ui/admin` (linked from the main report UI's header) for operational
health and maintenance rather than browsing sightings. It uses the same login: the same API key and
cookie work on both pages. It has five tabs; the open tab is kept in the address bar
(`/ui/admin#queue`), so a reload or a bookmark lands on the same one.

### Overview

Read-only: everything here only displays information, and every action lives on another tab.

- **Status tiles** for Frigate (online / offline / no heartbeat), Processing (failures and how
  much is waiting), Search index (how much AI text is searchable), Reports (on/off and the next
  send) and Storage. Each is green, yellow or red; clicking one opens the tab that deals with it.
- **Totals**: events, visits, AI descriptions, visit summaries, events per day and days of history.
- **Pipeline**: one bar per processing stage (snapshots, AI descriptions, event videos, visit
  videos, visit summaries) showing done / skipped / waiting / in progress / retrying / failed.
- **Features**: what is switched on, as resolved from `profiles.yaml`. A per-type override is
  spelled out, e.g. "on for car, person".
- **Frigate**: per-camera fps, detector inference speed, CPU, memory and GPU, from Frigate's own
  MQTT stats.
- **By object type** and **By camera**: events, AI descriptions, approximate database size and
  stored files. Stored files are counted per camera from each camera's top-level storage directory
  (see [`configuration.md`](configuration.md#video-storage-layout)); a clip stored before that
  layout existed shows under its year directory instead.
- **Storage**: database size per table, plus stored videos and event images.

### Queue

For re-running or giving up on stuck work. Nothing here deletes anything.

- **Queue manager**: choose exactly which rows to act on, in four steps:
  1. **Stage**: snapshots, AI descriptions, event videos, visit videos or visit summaries (each
     card shows its failed / retrying / waiting counts).
  2. **Rows in status**: any mix of Failed, Retrying, Waiting and Skipped. Rows being processed
     right now and finished ones can't be selected.
  3. **Event age**: any, older than 1 h / 6 h / 1 day / 7 days / 30 days, or a custom range
     ("older than 2 hours and newer than 3 days"). Age is the event's own time, the same clock
     `video_max_age_hours` / `ai_stage_max_age_hours` use.
  4. Optionally one **camera** and one **object type**.

  The preview on the right updates as you choose: how many rows match, their time span, bars by
  status, camera and object type, and the newest few rows. It warns when some of them are older
  than the stage's max age in `profiles.yaml`, since those won't be processed again anyway
  (skipping them is the right call). Then:
  - **Retry**: back to the queue with a fresh set of attempts.
  - **Skip**: marked skipped, never processed. The rows are kept, and you can bring them back by
    selecting **Skipped** and pressing Retry.

  Both ask for confirmation with the exact count first.
- **Processing queues**: one row per stage with its full status breakdown. A stage with failures
  gets **Requeue N failed** (every failed row gets a fresh set of attempts) and **Manage…**, which
  opens the queue manager on that stage.
- **Search index**: how many AI descriptions and visit summaries have an embedding, the vector
  index status, and **Backfill missing embeddings** / **Rebuild vector indexes**.

### Maintenance

- **System checks**: **Check now** sends one test embedding to your embedding backend
  (`LLAMA_PROXY_EMBED_PATH`) and checks the vector size; **Validate** re-reads `profiles.yaml` from
  disk and lists any errors or warnings with their line numbers, and whether a restart is needed to
  apply it.
- **Retention purge** — pick a cutoff in days, then hit Preview to see exactly what would happen,
  and Delete/Clear now, which asks for an explicit confirmation spelling out those same numbers
  before anything actually changes. Nothing happens from a single click. Four checkboxes control
  what "purge" actually clears — three independent media categories, plus a separate, clearly
  destructive "Delete ALL":
  - **Delete video files** (on by default) — clears stored video clips (`raw_events` and `visits`)
    older than the cutoff, and deletes the files off disk.
  - **Delete Event Snapshots** (off by default) — clears the small AI-facing crop
    (`raw_events.crop_image_base64`).
  - **Delete full-resolution event images** (on by default) — clears the events stage's own
    full-resolution crop (`raw_events.image_path`, `store_event_images`) and deletes those files too.
  - **Delete ALL (rows, text, and media — permanent)** (off by default) — a separate, more drastic
    switch: instead of clearing media and keeping the row, this deletes the matching events/visits
    (and their sightings) entirely, then rebuilds the semantic search index against whatever
    remains. Checking it visually disables the three media checkboxes above, since they no longer
    mean anything once the whole row is going away.

  Video and full-resolution event images default on because they're the largest stored payloads;
  the small AI-facing snapshot defaults off since it's comparatively cheap to keep and often still
  useful to glance at even once a row is old. All three media checkboxes are independent and
  composable — you can check just "Delete Event Snapshots" alone, for example, and nothing else is
  touched. Rows, embeddings, and every text field (AI analysis, plate reads) always survive a
  media-only purge regardless of which boxes are checked — only "Delete ALL" removes the row
  itself.

  An "Object type" dropdown (defaults to "All types") restricts any of the above to one Frigate
  label at a time -- e.g. clean up just `dog` events without touching everything else's retention.
  Only ever affects events/sightings of that type: visits (which can span multiple distinct object
  types in one row) are never touched by a type-scoped purge, so leave "All types" selected to
  also cover those. A "Camera" dropdown (defaults to "All cameras") does the equivalent for a
  single camera — unlike object type, this **does** apply to visits too, since visit grouping is
  per-camera only (a visit's own camera is always a single, unambiguous value). Object type and
  camera compose — set both to restrict to, say, just `car` events on one specific camera.
- **Delete events** — permanently remove *specific* events, for clearing out false alarms. This is
  a different job from Retention purge above: that one is age-based housekeeping ("everything older
  than N days"), this one is "these particular events are wrong". Narrow with the filters, hit
  Preview, and the matching events come back as a grid of thumbnails with their AI description and
  duration — the same view you'd use to recognise a false alarm while browsing. Tick the ones to remove
  (or "Select all shown"), then Delete, which asks for confirmation spelling out the counts first.

  **"Shorter than (seconds)" is usually the filter that isolates false alarms.** Repeated
  re-detections of one parked car are typically only a few seconds each — Frigate's tracker losing
  and re-acquiring a stationary object — while genuine activity lasts longer. See
  [`frigate.md`](frigate.md) for why that happens and how to reduce it at the source.

  **Advanced filters** (toggle to reveal, same idea as the browsing UI's own advanced panel) adds
  From/To, AI status, and a free-text search over the AI description — so you can delete, say,
  everything whose analysis mentions a specific parked car, or everything stuck at `failed`.

  At least one filter is required: this never matches every event by default, so deleting the whole
  table is never one missing field away.

  **Paging.** The grid shows 48 at a time with Prev/Next and a "page N of M" indicator, so a large
  cleanup isn't capped at one screenful. Two things worth knowing about how selection interacts
  with it:
  - **Nothing is selected by default.** Deleting is irreversible, so including a row takes a
    deliberate tick rather than a deliberate untick — a filter that matches more than you expected
    then costs you nothing. "Select all shown" is one click away when the filter really is right.
  - **Clicking a card opens a larger preview** (full image, time, duration, event/visit id, and the
    AI analysis) with its own select/deselect button — for looking closer at a borderline event
    before deciding. Selection itself is the checkbox on each card, so a mis-click can't silently
    arm or spare something.
  - **Selection persists across pages.** Page through, keep ticking, and Delete removes everything
    ticked anywhere — not just the page you're looking at. The button and the confirmation dialog
    always show the full total, and a note appears once your selection reaches beyond the current
    page so the number is never a surprise.
  - **"Select all shown" and "Clear selection" only affect the current page**, exactly as named —
    clearing wouldn't silently discard choices you made on pages you can no longer see.

  After a delete, the panel re-previews what's left from page 1, so working through a big backlog
  is delete → delete → delete rather than re-entering the filters each time.

  **Visits are handled for you.** A visit groups several events, so deleting all of a visit's
  events would otherwise leave the visit behind as an empty shell — still listed on the Visits tab
  with nothing behind it. Any visit left with no events at all is removed too (along with its
  summary and stored clip); a visit that keeps even one event is left alone, just with a shorter
  event list. The preview tells you up front how many visits this would empty.

  Deletion is permanent and covers the events' sightings (AI analysis text and embeddings) and any
  stored images/clips on disk. There is no undo — if you only want to reclaim space and would
  rather keep the text searchable, use Retention purge's media-only mode instead.
### Reports

- **AI report**: generate the same LLM-written report the scheduled Telegram reports send, for
  the last 1–24 hours, a schedule's last window, or a **Custom range…** of up to 31 days. Pick a
  camera (or all) and a report (all types, or a type with its own report), optionally send it to
  Telegram too. It is built from the hourly digests by default; **Source: Raw events** sends every
  sighting to the model instead (slow on a busy window).
- **Report history**: every scheduled report that was generated, newest first, 50 per page,
  grouped under one heading per window and schedule (with its sent/skipped counts). Cameras that
  had no activity in a window fold into a single "Skipped" line. Filter by month (‹ › to step),
  camera, report, schedule and status; click a row to read the report.
- **Hourly digests**: which hours have a stored digest, as a grid by **Day**, **Week** or
  **Month** with ‹ › to go back as far as your data does. In the month view each cell is a day,
  numbered with how many of its hours are ready, with a red dot if an hour failed; click it to open
  that day. Click an hour to read its digest or **Regenerate** it. See
  [`configuration.md`](configuration.md#hourly-digests-what-scheduled-reports-are-written-from).
- **HTML report export**: generate a report on demand (Events or Visits/alerts, any object type
  or all, a time window, an "Include image" checkbox) and open it in a new tab -- the exact same
  HTML n8n's scheduled report workflows email/Telegram.

### Profile

An editor for `profiles.yaml`, like Frigate's own config editor:

- Line numbers and YAML colouring. Tab indents by two spaces, Enter keeps the indentation, and
  Ctrl/Cmd+S saves.
- The text is validated as you type, with the same checks the service runs at startup. Lines with
  a problem are marked red (error) or yellow (warning); the list under the editor names each one,
  and clicking it jumps to that line.
- **Show changes** compares your edit with the saved file. **Revert** throws the edit away.
- **Save** writes the file; **Save & restart** also restarts the service so the change applies
  (nearly every setting is read at startup). The page waits for the service to come back and
  reloads. A file that can't be parsed can't be saved; one with errors only after you confirm,
  since those settings fall back to their defaults.
- Every save keeps the previous file in the database (the last 50). Pick one under
  **Previous versions** to load it into the editor, check it with **Show changes**, then save it to
  roll back.
- If the file was changed on disk (for example over SSH) after you opened it, the save is refused
  rather than overwriting that change.

Saving needs the file mounted writable: `./profiles.yaml:/app/profiles.yaml` in
`docker-compose.yml`, without `:ro` (older compose files had `:ro`; recreate the container after
changing it). With a read-only mount the tab still edits and validates, but can't save. The
restart relies on the container's restart policy (`restart: unless-stopped`) to bring it back.
