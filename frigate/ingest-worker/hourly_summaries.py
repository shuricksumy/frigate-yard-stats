"""Hourly digests -- the material scheduled reports are written from.

While reports are enabled (profiles.yaml `reports.enabled: true`, and `reports.hourly_summaries`
not set to false), this stage writes one short LLM digest per camera x object type x hour into
yard_stats.hourly_summaries, a little after each hour closes. A scheduled report then reads a
handful of digests instead of every raw sighting: on a camera overlooking parked cars, the same
car is re-detected and re-described dozens of times an hour, and its plate is read differently
each time, so nothing short of a model can merge those repeats -- doing it once per hour, on a
small input, is far cheaper than doing it for a whole night in one huge prompt.

How it decides what to do (stateless apart from the table, same shape as scheduled_reports.py):
- Every tick it asks the database for closed hours that need a digest (db.get_hourly_candidates):
  none yet, a retry, an abandoned claim, or a finished digest that has since gained sightings (a
  late AI analysis) -- so a digest heals itself instead of going stale.
- An hour is only digested `hourly_settle_minutes` after it ends, and while any of its events are
  still waiting on the AI stage it is held back for up to `hourly_max_wait_minutes`.
- When first switched on it fills in the last `hourly_backfill_hours`, newest first.
- An hour with events but no AI text at all is stored as 'skipped' (its counts still show).
- Each digest gets the previous hour's digest as context, so something still parked isn't
  reported as new every hour.

Which object types: the ones scheduled reports cover (a type opted out with
`report_schedules: []` gets no digests). The prompt is per type (`report_hourly_prompt`, two-tier
like every per-type setting), defaulting to config.REPORT_HOURLY_DEFAULT_PROMPT. The LLM endpoint
is the reports: block's (provider/chat_path/model), with its own smaller `hourly_max_tokens`.
"""
import logging
from datetime import date, datetime, timedelta, timezone

import config
import db
import llm
import poll_loop
import profile_config
import scheduled_reports

logger = logging.getLogger(__name__)

DEFAULTS = {
    "hourly_settle_minutes": 15,
    "hourly_backfill_hours": 24,
    "hourly_max_wait_minutes": 120,
    "hourly_max_tokens": 400,
    "hourly_max_input_lines": 150,
    "hourly_batch_size": 4,
}
_RETRY_WAIT_MINUTES = 5
_POLL_INTERVAL_SECONDS = 60


def hourly_enabled(rcfg: dict) -> bool:
    return bool(rcfg.get("enabled")) and rcfg.get("hourly_summaries", True) is not False


def setting(rcfg: dict, key: str) -> float:
    value = rcfg.get(key, DEFAULTS[key])
    return DEFAULTS[key] if value is None else value


def _floor_hour(dt: datetime) -> datetime:
    return dt.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)


def reported_type_filter(profile: dict | None) -> tuple[list[str] | None, list[str] | None]:
    """(include, exclude) object types that scheduled reports cover -- the union of every report
    group. With an "all" group that's everything except the types opted out entirely; without one
    it's just the types of the custom groups. No groups at all (on-demand reports only) = every
    type."""
    groups = scheduled_reports.build_report_groups(profile)
    if not groups:
        return None, None
    all_group = next((g for g in groups if g["key"] == scheduled_reports.ALL_GROUP_KEY), None)
    custom = sorted({t for g in groups if g["object_types"] for t in g["object_types"]})
    if all_group is None:
        return custom, None
    opted_out = sorted(set(all_group["exclude_object_types"] or []) - set(custom))
    return None, opted_out or None


def ai_types(profile: dict | None) -> list[str]:
    """Types the AI stage analyses -- only their unfinished events are worth waiting for."""
    return [
        label for label in profile_config.object_types_config(profile)
        if profile_config.ai_events_stage_enabled(profile, label)
    ]


def _duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60} min"
    return f"{seconds // 3600}h {seconds % 3600 // 60:02d}m"


def build_hour_input(camera: str, object_type: str, hour_start: datetime, activity: dict,
                     previous: str | None, tz, max_lines: int) -> str:
    start_local = hour_start.astimezone(tz)
    end_local = (hour_start + timedelta(hours=1)).astimezone(tz)
    sightings = activity["sightings"]
    lines = [
        f"Camera: {camera} | Object type: {object_type} | "
        f"Hour: {start_local:%Y-%m-%d %H:%M}-{end_local:%H:%M} ({tz})",
        f"Detected events: {activity['event_count']} ({len(sightings)} with an AI description)",
    ]
    if previous:
        lines.append(f"Previous hour's digest: {' '.join(previous.split())}")
    if len(sightings) > max_lines > 0:
        step = len(sightings) / max_lines
        sightings = [sightings[int(i * step)] for i in range(max_lines)]
        lines.append(f"Sightings ({max_lines} of {len(activity['sightings'])}, evenly sampled):")
    else:
        lines.append("Sightings:")
    for s in sightings:
        when = s["start_ts"].astimezone(tz).strftime("%H:%M")
        lasted = _duration((s["end_ts"] - s["start_ts"]).total_seconds()) if s.get("end_ts") else "?"
        lines.append(f"{when} (lasted {lasted}) {' '.join(s['description'].split())}")
    return "\n".join(lines)


def process_hour(row: dict, profile: dict | None, rcfg: dict, tz) -> None:
    summary_id = row["id"]
    camera, object_type, hour_start = row["camera"], row["object_type"], row["hour_start"]
    max_attempts = int(rcfg.get("max_attempts", config.AI_STAGE_MAX_ATTEMPTS))
    try:
        activity = db.get_hour_activity(camera, object_type, hour_start)
        if not activity["sightings"]:
            db.complete_hourly_summary(summary_id, "skipped", None, activity["event_count"], 0)
            return
        previous = db.get_hourly_summary_text(camera, object_type, hour_start - timedelta(hours=1))
        text = build_hour_input(camera, object_type, hour_start, activity, previous, tz,
                                int(setting(rcfg, "hourly_max_input_lines")))
        llm_config = {**rcfg, "max_tokens": int(setting(rcfg, "hourly_max_tokens"))}
        response = llm.chat_request(
            llm_config, f"{profile_config.report_hourly_prompt(profile, object_type)}\n\n{text}", [],
            rcfg.get("timeout_seconds", config.AI_STAGE_DEFAULT_TIMEOUT_SECONDS),
        )
        summary = llm.extract_response_text(response, llm_config).strip()
        db.complete_hourly_summary(summary_id, "done", summary, activity["event_count"], len(activity["sightings"]))
        logger.info("Hourly digest done: %s/%s %s (%d sightings)",
                    camera, object_type, hour_start.isoformat(), len(activity["sightings"]))
    except Exception:
        llm.log_call_failure(logger, "Hourly digest %s/%s %s failed", camera, object_type, hour_start.isoformat())
        db.fail_hourly_summary(summary_id, max_attempts)


def run_once(profile: dict | None, now: datetime | None = None) -> int:
    """Digests up to hourly_batch_size hours; returns how many were processed."""
    rcfg = scheduled_reports.reports_config(profile)
    if not hourly_enabled(rcfg):
        return 0
    now = now or datetime.now(timezone.utc)
    include, exclude = reported_type_filter(profile)
    stale_minutes = float(rcfg.get("stale_minutes", scheduled_reports._DEFAULT_STALE_MINUTES))
    candidates = db.get_hourly_candidates(
        since=_floor_hour(now - timedelta(hours=float(setting(rcfg, "hourly_backfill_hours")))),
        closed_before=_floor_hour(now - timedelta(minutes=float(setting(rcfg, "hourly_settle_minutes")))),
        ai_types=ai_types(profile), object_types=include, exclude_object_types=exclude,
        max_wait_minutes=float(setting(rcfg, "hourly_max_wait_minutes")),
        stale_minutes=stale_minutes, retry_wait_minutes=_RETRY_WAIT_MINUTES,
        limit=int(setting(rcfg, "hourly_batch_size")),
    )
    tz = scheduled_reports.report_timezone(profile)
    processed = 0
    for c in candidates:
        row = db.claim_hourly_summary(c["camera"], c["object_type"], c["hour_start"],
                                      c["sighting_count"], stale_minutes)
        if row is not None:
            process_hour(row, profile, rcfg, tz)
            processed += 1
    return processed


VIEWS = ("day", "week", "month")

# A month-view day cell is coloured by its overall progress -- still being worked on, else ready,
# else whatever is left; failed/retrying hours are flagged separately (`has_failed`) rather than
# turning a day with 20 good hours red.
_DAY_STATE_PRIORITY = ("processing", "stale", "pending", "collecting", "done", "retry", "failed",
                       "no_text", "off")


def _local_midnight(d: date, tz) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=tz)


def period_window(profile: dict | None, view: str, anchor: date | None = None,
                  now: datetime | None = None) -> dict:
    """The calendar day / Monday-start week / month containing `anchor` (default: today), in the
    reports timezone -- plus the anchors of the periods before and after it, for paging."""
    if view not in VIEWS:
        raise ValueError(f"view must be one of {', '.join(VIEWS)}")
    tz = scheduled_reports.report_timezone(profile)
    today = (now or datetime.now(timezone.utc)).astimezone(tz).date()
    anchor = anchor or today
    if view == "day":
        first, after = anchor, anchor + timedelta(days=1)
        prev_anchor, label = anchor - timedelta(days=1), anchor.strftime("%a %d %b %Y")
    elif view == "week":
        first = anchor - timedelta(days=anchor.weekday())
        after = first + timedelta(days=7)
        prev_anchor = first - timedelta(days=7)
        last = after - timedelta(days=1)
        label = f"{first:%d %b} – {last:%d %b %Y}"
    else:
        first = anchor.replace(day=1)
        after = (first + timedelta(days=32)).replace(day=1)
        prev_anchor = (first - timedelta(days=1)).replace(day=1)
        label = first.strftime("%B %Y")
    return {
        "view": view, "label": label, "date": anchor.isoformat(),
        "first_day": first, "after_day": after,
        "since": _local_midnight(first, tz), "until": _local_midnight(after, tz),
        "prev": prev_anchor.isoformat(),
        "next": after.isoformat() if after <= today else None,
        "is_current": first <= today < after,
        "today": today.isoformat(),
    }


def period_coverage(profile: dict | None, view: str, anchor: date | None = None,
                    camera: str | None = None, now: datetime | None = None) -> dict:
    """coverage() for one calendar period. Day and week views keep one cell per hour; the month
    view rolls hours up into one cell per (camera, type, local day) so a month is ~31 columns --
    and any month back to the retention limit can be paged to."""
    win = period_window(profile, view, anchor, now)
    result = coverage(profile, None, camera, now, since=win["since"], until=win["until"])
    result.update({k: win[k] for k in ("view", "label", "date", "prev", "next", "is_current", "today")})
    result["granularity"] = "hour"
    if view == "month":
        result.update(_roll_up_days(result, win, scheduled_reports.report_timezone(profile)))
    return result


def _roll_up_days(result: dict, win: dict, tz) -> dict:
    days = []
    d = win["first_day"]
    while d < win["after_day"]:
        days.append(d.isoformat())
        d += timedelta(days=1)
    buckets: dict[tuple, dict] = {}
    for c in result["cells"]:
        day = c["hour_start"].astimezone(tz).date().isoformat()
        b = buckets.setdefault((c["camera"], c["object_type"], day), {
            "camera": c["camera"], "object_type": c["object_type"], "day": day,
            "event_count": 0, "sighting_count": 0, "pending_ai": 0, "hours": 0, "states": {},
        })
        b["event_count"] += c["event_count"] or 0
        b["sighting_count"] += c["sighting_count"] or 0
        b["pending_ai"] += c["pending_ai"] or 0
        b["hours"] += 1
        b["states"][c["state"]] = b["states"].get(c["state"], 0) + 1
    for b in buckets.values():
        b["state"] = next((s for s in _DAY_STATE_PRIORITY if s in b["states"]), "done")
        b["has_failed"] = bool(b["states"].get("failed") or b["states"].get("retry"))
    return {"granularity": "day", "days": days, "day_cells": list(buckets.values()), "cells": []}


def coverage(profile: dict | None, hours: float | None, camera: str | None = None,
             now: datetime | None = None, since: datetime | None = None,
             until: datetime | None = None) -> dict:
    """What the database holds, for the admin page's grid: one cell per camera x type x hour that
    had events or has a digest, each with a display state:
      done      -- digest ready
      no_text   -- events, but none had an AI description (nothing to digest)
      stale     -- digest exists but more sightings arrived since; it will be rebuilt
      pending   -- closed hour, not digested yet (queued, or waiting on the AI stage)
      collecting-- the current hour, or one still inside the settle delay
      processing / retry / failed -- as stored
      off       -- a type scheduled reports don't cover, so it is never digested
    """
    rcfg = scheduled_reports.reports_config(profile)
    now = now or datetime.now(timezone.utc)
    tz = scheduled_reports.report_timezone(profile)
    if since is None:
        until = _floor_hour(now) + timedelta(hours=1)
        since = until - timedelta(hours=float(hours))
    else:
        since = _floor_hour(since)
        until = _floor_hour(until) if until is not None else _floor_hour(now) + timedelta(hours=1)
    closed_before = _floor_hour(now - timedelta(minutes=float(setting(rcfg, "hourly_settle_minutes"))))
    include, exclude = reported_type_filter(profile)
    rows = db.get_hourly_coverage(since, until, camera, ai_types(profile))

    def covered(label: str) -> bool:
        if include is not None:
            return label in include
        return not (exclude and label in exclude)

    cells, totals = [], {}
    for r in rows:
        status = r["summary_status"]
        if not covered(r["object_type"]) and status is None:
            state = "off"
        elif status == "done":
            state = "stale" if r["sighting_count"] > (r["summarized_count"] or 0) else "done"
        elif status == "skipped":
            state = "stale" if r["sighting_count"] > (r["summarized_count"] or 0) else "no_text"
        elif status in ("processing", "retry", "failed"):
            state = status
        elif r["hour_start"] >= closed_before:
            state = "collecting"
        else:
            state = "pending"
        totals[state] = totals.get(state, 0) + 1
        cells.append({
            "camera": r["camera"], "object_type": r["object_type"], "hour_start": r["hour_start"],
            "state": state, "event_count": r["event_count"], "sighting_count": r["sighting_count"],
            "pending_ai": r["pending_ai"], "summary_id": r["summary_id"],
            "attempt_count": r["attempt_count"],
        })
    return {
        "enabled": hourly_enabled(rcfg),
        "reports_enabled": bool(rcfg.get("enabled")),
        "timezone": str(tz),
        "since": since, "until": until,
        "hours": [since + timedelta(hours=i) for i in range(int((until - since).total_seconds() // 3600))],
        "settings": {k: setting(rcfg, k) for k in DEFAULTS},
        "object_types_included": include, "object_types_excluded": exclude,
        "totals": totals,
        "cells": cells,
    }


def run_forever(profile: dict | None) -> None:
    rcfg = scheduled_reports.reports_config(profile)
    include, exclude = reported_type_filter(profile)
    poll_loop.run_forever(
        "hourly_summaries",
        lambda: run_once(profile),
        _POLL_INTERVAL_SECONDS,
        {
            "types": ("only " + ",".join(include)) if include is not None
            else ("all" + (" except " + ",".join(exclude) if exclude else "")),
            **{k: setting(rcfg, k) for k in DEFAULTS},
        },
    )
