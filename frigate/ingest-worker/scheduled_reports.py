"""Scheduled Telegram reports -- a periodic, LLM-written summary of what each camera saw during a
configurable time window (e.g. the night 21:00-07:00, sent at 07:30), highlighting anything unusual.

Configuration lives entirely in profiles.yaml:

  reports:                  # engine: on/off, timezone, which LLM writes the report
    enabled: true
    timezone: Europe/Kyiv
    provider: llama_proxy    # same three-way dispatch every other LLM call uses (llm.chat_request)
    chat_path: /video/v1/chat/completions
  defaults:                 # what gets reported, and when -- per object type, two tiers
    report_schedules:
      - {name: night, start: "21:00", end: "07:00", send_at: "07:30"}
      - {name: day,   start: "07:00", end: "21:00", send_at: "21:30"}
    report_prompt: ...
  object_types:
    person:
      report_prompt: ...    # person gets its own report (same schedules, its own prompt)
    car:
      report_schedules: []  # cars are left out of reports entirely

report_schedules/report_prompt resolve like every other per-type setting (profile_config.py): a
type's own entry, else defaults:, else the hardcoded fallback (no schedules / a built-in prompt).
Types that resolve to the SAME schedules and prompt are reported together in one message --
build_report_groups. The "all" group (whatever defaults: says) is expressed as an exclude-list, so
it also covers labels that profiles.yaml never mentions.

Scheduling is stateless apart from the scheduled_reports table: every tick computes, for each
schedule, the most recent send_at moment that has passed; if it's within max_delay_minutes and no
row exists yet for that window, the report is claimed (db.claim_scheduled_report -- a UNIQUE
insert, so a window is sent exactly once even across restarts), generated and sent. A container
that was down at send_at still catches up when it comes back, as long as it's within that delay.
"""
import html
import json
import logging
import os
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import config
import db
import llm
import poll_loop
import profile_config
import telegram

logger = logging.getLogger(__name__)

ALL_GROUP_KEY = "all"
ALL_CAMERAS = "*"
_DEFAULT_MAX_DELAY_MINUTES = 120
_DEFAULT_MAX_INPUT_LINES = 300
_DEFAULT_POLL_INTERVAL_SECONDS = 60
_DEFAULT_STALE_MINUTES = 15


def reports_config(profile: dict | None) -> dict:
    # `or {}` -- a bare `reports:` line parses to None (same trap profile_config.object_types_config
    # documents).
    return (profile or {}).get("reports") or {}


def report_timezone(profile: dict | None) -> ZoneInfo:
    name = reports_config(profile).get("timezone") or os.environ.get("TZ") or "UTC"
    try:
        return ZoneInfo(name)
    except Exception:
        logger.warning("Unknown reports.timezone %r -- falling back to UTC", name)
        return ZoneInfo("UTC")


def _parse_hhmm(value) -> time:
    # YAML 1.1 parses an unquoted 21:00 as the sexagesimal integer 1260 (minutes) -- accept that
    # too rather than failing on a very easy-to-make config mistake.
    if isinstance(value, int):
        return time(value // 60 % 24, value % 60)
    hours, minutes = str(value).strip().split(":")
    return time(int(hours), int(minutes))


def validate_schedules(schedules: list, context: str) -> list[dict]:
    """Normalizes one resolved report_schedules list: parses times, drops (with a warning) any
    malformed or duplicate-named entry, and caps the list at config.REPORT_MAX_SCHEDULES."""
    valid: list[dict] = []
    seen: set[str] = set()
    for raw in schedules or []:
        try:
            name = str(raw["name"]).strip()
            if not name:
                raise ValueError("empty name")
            if name in seen:
                raise ValueError(f"duplicate name {name!r}")
            entry = {
                "name": name,
                "start": _parse_hhmm(raw["start"]),
                "end": _parse_hhmm(raw["end"]),
                "send_at": _parse_hhmm(raw["send_at"]),
                "title": raw.get("title"),
                "per_camera": bool(raw.get("per_camera", True)),
                "cameras": [str(c) for c in (raw.get("cameras") or [])] or None,
                "send_when_empty": bool(raw.get("send_when_empty", False)),
            }
        except Exception as exc:
            logger.warning("Ignoring invalid report schedule in %s: %r (%s)", context, raw, exc)
            continue
        seen.add(name)
        valid.append(entry)
    if len(valid) > config.REPORT_MAX_SCHEDULES:
        logger.warning(
            "%s has %d report schedules -- only the first %d are used",
            context, len(valid), config.REPORT_MAX_SCHEDULES,
        )
        valid = valid[: config.REPORT_MAX_SCHEDULES]
    return valid


def _config_signature(schedules: list, prompt: str) -> str:
    return json.dumps([schedules, prompt], sort_keys=True, default=str)


def build_report_groups(profile: dict | None) -> list[dict]:
    """Splits object types into report groups: every type whose resolved (report_schedules,
    report_prompt) matches the defaults: tier joins the "all" group (an exclude-list of the
    types that differ); types with their own config are grouped with any other type that
    resolves identically (e.g. car+truck sharing a YAML anchor) into an include-list group.
    Groups with no schedules are dropped -- that's how `report_schedules: []` opts a type out."""
    base_schedules = profile_config.report_schedules(profile, None)
    base_prompt = profile_config.report_prompt(profile, None)
    base_sig = _config_signature(base_schedules, base_prompt)

    differing: list[str] = []
    custom: dict[str, dict] = {}
    for label in sorted(profile_config.object_types_config(profile)):
        schedules = profile_config.report_schedules(profile, label)
        prompt = profile_config.report_prompt(profile, label)
        sig = _config_signature(schedules, prompt)
        if sig == base_sig:
            continue
        differing.append(label)
        group = custom.setdefault(sig, {"labels": [], "schedules": schedules, "prompt": prompt})
        group["labels"].append(label)

    groups = []
    schedules = validate_schedules(base_schedules, "defaults")
    if schedules:
        groups.append({
            "key": ALL_GROUP_KEY, "object_types": None,
            "exclude_object_types": differing or None,
            "prompt": base_prompt, "schedules": schedules,
        })
    for group in custom.values():
        key = "+".join(group["labels"])
        schedules = validate_schedules(group["schedules"], f"object_types.{key}")
        if schedules:
            groups.append({
                "key": key, "object_types": group["labels"], "exclude_object_types": None,
                "prompt": group["prompt"], "schedules": schedules,
            })
    return groups


def resolve_window(schedule: dict, now_local: datetime) -> tuple[datetime, datetime, datetime]:
    """(send_at, window_start, window_end) for the most recent send_at moment <= now_local, all
    timezone-aware in now_local's zone. The window is the most recent [start, end) span that ended
    at or before that send moment, so a 21:00-07:00 window sent at 07:30 covers last night, and a
    send_at earlier than end (e.g. 06:00 for a window ending 07:00) reports the previous day's
    span. start == end means a full 24 hours. Day arithmetic is wall-clock (zoneinfo), so DST
    changes shift the window's length, never its local times."""
    tz = now_local.tzinfo

    def at(day, t):
        return datetime(day.year, day.month, day.day, t.hour, t.minute, tzinfo=tz)

    send_dt = at(now_local.date(), schedule["send_at"])
    if send_dt > now_local:
        send_dt = at(now_local.date() - timedelta(days=1), schedule["send_at"])
    end_dt = at(send_dt.date(), schedule["end"])
    if end_dt > send_dt:
        end_dt = at(send_dt.date() - timedelta(days=1), schedule["end"])
    start_dt = at(end_dt.date(), schedule["start"])
    if start_dt >= end_dt:
        start_dt = at(end_dt.date() - timedelta(days=1), schedule["start"])
    return send_dt, start_dt, end_dt


def _types_label(group: dict) -> str:
    if group["object_types"] is not None:
        return ", ".join(group["object_types"])
    if group["exclude_object_types"]:
        return "all except " + ", ".join(group["exclude_object_types"])
    return "all object types"


def _hour_key(camera: str, object_type: str, ts: datetime) -> tuple:
    return camera, object_type, ts.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)


def uncovered_sightings(sightings: list[dict], digests: list[dict]) -> list[dict]:
    """The sightings no finished hourly digest already covers -- a report falls back to these raw
    lines for any hour (or partial edge hour of the window) that has no digest yet."""
    covered = {_hour_key(d["camera"], d["object_type"], d["hour_start"]) for d in digests}
    return [s for s in sightings if _hour_key(s["camera"], s["object_label"], s["start_ts"]) not in covered]


def build_report_input(group: dict, camera: str, start_local: datetime, end_local: datetime,
                       activity: dict, max_lines: int, digests: list[dict] | None = None) -> str:
    """The plain-text log the LLM writes the report from: event counts, then the hourly digests
    covering the window (hourly_summaries.py), then the individual sightings no digest covers
    (all of them when there are no digests). Raw sightings are sampled evenly across the window
    (not truncated at the end) when there are more than max_lines, so a busy evening doesn't hide
    the whole night behind it."""
    counts = ", ".join(f"{c['object_type']} {c['count']}" for c in activity["counts"]) or "none"
    tz = start_local.tzinfo
    lines = [
        f"Camera: {'all cameras' if camera == ALL_CAMERAS else camera}",
        f"Period: {start_local:%Y-%m-%d %H:%M} to {end_local:%Y-%m-%d %H:%M} ({tz})",
        f"Object types covered: {_types_label(group)}",
        f"Detected events per type: {counts}",
    ]
    digests = [d for d in (digests or []) if d.get("summary")]
    if digests:
        lines.append("Hourly digests (chronological; each summarizes one hour of one object type):")
        for d in digests:
            h0 = d["hour_start"].astimezone(tz)
            cam = f" [{d['camera']}]" if camera == ALL_CAMERAS else ""
            lines.append(
                f"{h0:%m-%d %H:%M}-{h0 + timedelta(hours=1):%H:%M}{cam} {d['object_type']} "
                f"({d['event_count']} events): {' '.join(d['summary'].split())}"
            )
    sightings = activity["sightings"]
    if not sightings:
        if not digests:
            lines.append("(no AI-described sightings in this period)")
        return "\n".join(lines)
    label = "Individual sightings not covered by an hourly digest" if digests else "Sightings"
    if len(sightings) > max_lines > 0:
        step = len(sightings) / max_lines
        sightings = [sightings[int(i * step)] for i in range(max_lines)]
        lines.append(f"{label} ({max_lines} of {len(activity['sightings'])}, evenly sampled, chronological):")
    else:
        lines.append(f"{label} (chronological):")
    for s in sightings:
        when = s["start_ts"].astimezone(tz).strftime("%m-%d %H:%M")
        cam = f" [{s['camera']}]" if camera == ALL_CAMERAS else ""
        lines.append(f"{when}{cam} {s['object_label']}: {' '.join(s['description'].split())}")
    return "\n".join(lines)


def format_message(group: dict, schedule: dict, camera: str, start_local: datetime,
                   end_local: datetime, body: str) -> str:
    title = schedule.get("title") or f"{schedule['name'].capitalize()} report"
    cam = "ALL CAMERAS" if camera == ALL_CAMERAS else camera.upper()
    types = "" if group["key"] == ALL_GROUP_KEY and not group["exclude_object_types"] else f" | {_types_label(group)}"
    header = (
        f"\U0001F4CB <b>{html.escape(title)}</b> | {html.escape(cam)}{html.escape(types)}\n"
        f"<i>{start_local:%d.%m %H:%M} – {end_local:%d.%m %H:%M}</i>"
    )
    # The LLM's text is untrusted for HTML purposes -- escape it so a stray "<" can't break
    # Telegram's parse_mode=HTML and fail the whole send.
    return f"{header}\n\n{html.escape(body.strip())}"


def _cameras_for(schedule: dict) -> list[str]:
    if not schedule["per_camera"]:
        return [ALL_CAMERAS]
    return schedule["cameras"] or db.get_distinct_cameras()


def _hourly_on(rcfg: dict) -> bool:
    # Lazy import: hourly_summaries imports this module (report groups, timezone).
    import hourly_summaries
    return hourly_summaries.hourly_enabled(rcfg)


def generate_report_text(group: dict, schedule: dict, camera: str, start_local: datetime,
                         end_local: datetime, rcfg: dict, source: str = "hourly") -> tuple[str | None, str]:
    """Builds the full Telegram message and a short note of what it was built from, e.g.
    "18 hourly digests + 6 individual sightings". The message is None when the window had no
    activity at all and the schedule doesn't ask for empty reports. Raises on an LLM failure.

    source="hourly" (default) reads the stored hourly digests for every hour they cover and raw
    sightings only for the rest; source="raw" ignores the digests -- every sighting goes to the
    model, as before hourly digests existed (slow on a busy window; the admin page's exception)."""
    start_utc, end_utc = start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)
    cam = None if camera == ALL_CAMERAS else camera
    activity = db.get_report_activity(
        start_utc, end_utc, camera=cam,
        object_types=group["object_types"], exclude_object_types=group["exclude_object_types"],
    )
    if not activity["counts"] and not activity["sightings"]:
        if not schedule["send_when_empty"]:
            return None, "no activity"
        return format_message(group, schedule, camera, start_local, end_local, "No activity detected."), "no activity"
    digests: list[dict] = []
    if source != "raw" and _hourly_on(rcfg):
        digests = db.get_hourly_summaries_for_window(
            start_utc, end_utc, cam, group["object_types"], group["exclude_object_types"])
    raw = uncovered_sightings(activity["sightings"], digests) if digests else activity["sightings"]
    with_text = sum(1 for d in digests if d.get("summary"))
    info = (f"{with_text} hourly digest{'s' if with_text != 1 else ''} + {len(raw)} individual sighting"
            f"{'s' if len(raw) != 1 else ''}") if source != "raw" else f"raw: {len(raw)} sightings"
    log_text = build_report_input(
        group, camera, start_local, end_local, {**activity, "sightings": raw},
        int(rcfg.get("max_input_lines", _DEFAULT_MAX_INPUT_LINES)), digests=digests,
    )
    response = llm.chat_request(
        rcfg, f"{group['prompt']}\n\n{log_text}", [],
        rcfg.get("timeout_seconds", config.AI_STAGE_DEFAULT_TIMEOUT_SECONDS),
    )
    body = llm.extract_response_text(response, rcfg)
    return format_message(group, schedule, camera, start_local, end_local, body), info


def process_report(row: dict, group: dict, schedule: dict, start_local: datetime,
                   end_local: datetime, rcfg: dict) -> None:
    report_id = row["id"]
    max_attempts = int(rcfg.get("max_attempts", config.AI_STAGE_MAX_ATTEMPTS))
    try:
        text = row.get("report_text")
        if not text:
            text, info = generate_report_text(group, schedule, row["camera"], start_local, end_local, rcfg)
            db.set_scheduled_report_input_info(report_id, info)
            if text is None:
                db.complete_scheduled_report(report_id, "skipped")
                logger.info("Scheduled report %s/%s/%s skipped (no activity)",
                            group["key"], schedule["name"], row["camera"])
                return
            db.set_scheduled_report_text(report_id, text)
        message_id = telegram.send_text(text)
        if message_id is None:
            raise RuntimeError("Telegram send failed")
        db.complete_scheduled_report(report_id, "done", message_id)
        logger.info("Scheduled report %s/%s/%s sent", group["key"], schedule["name"], row["camera"])
    except Exception:
        llm.log_call_failure(logger, "Scheduled report id=%s (%s/%s/%s) failed",
                             report_id, group["key"], schedule["name"], row["camera"])
        db.fail_scheduled_report(report_id, max_attempts)


def run_once(profile: dict | None, now: datetime | None = None) -> None:
    rcfg = reports_config(profile)
    if not rcfg.get("enabled"):
        return
    tz = report_timezone(profile)
    now_local = (now or datetime.now(timezone.utc)).astimezone(tz)
    max_delay = timedelta(minutes=float(rcfg.get("max_delay_minutes", _DEFAULT_MAX_DELAY_MINUTES)))
    stale_minutes = int(rcfg.get("stale_minutes", _DEFAULT_STALE_MINUTES))
    for group in build_report_groups(profile):
        for schedule in group["schedules"]:
            send_dt, start_dt, end_dt = resolve_window(schedule, now_local)
            if now_local - send_dt > max_delay:
                continue
            for camera in _cameras_for(schedule):
                if _waiting_for_digests(group, schedule, camera, send_dt, start_dt, end_dt, now_local, rcfg):
                    continue
                row = db.claim_scheduled_report(
                    group["key"], schedule["name"], camera,
                    start_dt.astimezone(timezone.utc), end_dt.astimezone(timezone.utc), stale_minutes,
                )
                if row is not None:
                    process_report(row, group, schedule, start_dt, end_dt, rcfg)


_DEFAULT_WAIT_FOR_HOURLY_MINUTES = 30


def _waiting_for_digests(group: dict, schedule: dict, camera: str, send_dt: datetime,
                         start_dt: datetime, end_dt: datetime, now_local: datetime, rcfg: dict) -> bool:
    """True while a report that hasn't been claimed yet should hold off because some hour of its
    window has sightings but no hourly digest yet -- for at most wait_for_hourly_minutes after
    send_at. After that it is built anyway, with raw lines for the missing hours."""
    if not _hourly_on(rcfg):
        return False
    wait = timedelta(minutes=float(rcfg.get("wait_for_hourly_minutes", _DEFAULT_WAIT_FOR_HOURLY_MINUTES)))
    if now_local - send_dt >= wait:
        return False
    start_utc = start_dt.astimezone(timezone.utc)
    if db.scheduled_report_exists(group["key"], schedule["name"], camera, start_utc):
        return False
    missing = db.count_missing_hourly(
        start_utc, end_dt.astimezone(timezone.utc), None if camera == ALL_CAMERAS else camera,
        group["object_types"], group["exclude_object_types"])
    if missing:
        logger.info("Report %s/%s/%s waiting for %d hourly digest(s)", group["key"], schedule["name"], camera, missing)
    return missing > 0


def _find_group(profile: dict | None, group_key: str) -> dict:
    group = next((g for g in build_report_groups(profile) if g["key"] == group_key), None)
    if group is None and group_key == ALL_GROUP_KEY:
        # No schedules configured at all -- an on-demand report still works, over every type,
        # with whatever prompt defaults: (or the built-in fallback) gives.
        group = {"key": ALL_GROUP_KEY, "object_types": None, "exclude_object_types": None,
                 "prompt": profile_config.report_prompt(profile, None), "schedules": []}
    if group is None:
        raise KeyError(f"Unknown report group {group_key!r}")
    return group


def preview(profile: dict | None, group_key: str, camera: str, schedule_name: str | None = None,
            hours: float | None = None, now: datetime | None = None, source: str = "hourly",
            start: datetime | None = None, end: datetime | None = None) -> dict:
    """Generates (but never records) a report on demand -- backs POST /reports/scheduled/preview
    and the admin page's "Generate report" button. Window: the most recent window of
    `schedule_name`, or else the last `hours` hours (default 24) ending now. Never recorded in
    scheduled_reports, so it can't suppress a real scheduled send. Always produces text, even for
    an empty window."""
    rcfg = reports_config(profile)
    group = _find_group(profile, group_key)
    tz = report_timezone(profile)
    now_local = (now or datetime.now(timezone.utc)).astimezone(tz)
    if start is not None:
        start_dt = start.astimezone(tz)
        end_dt = (end or now_local).astimezone(tz)
        schedule = {"name": "custom", "title": f"Report {start_dt:%d.%m %H:%M} – {end_dt:%d.%m %H:%M}",
                    "send_when_empty": True}
        schedule_name = None
    elif schedule_name:
        schedule = next((s for s in group["schedules"] if s["name"] == schedule_name), None)
        if schedule is None:
            raise KeyError(f"Unknown schedule {schedule_name!r} in group {group_key!r}")
        _send_dt, start_dt, end_dt = resolve_window(schedule, now_local)
    else:
        span = float(hours or 24)
        schedule = {"name": "custom", "title": f"Report (last {span:g}h)", "send_when_empty": True}
        end_dt = now_local
        start_dt = now_local - timedelta(hours=span)
    text, info = generate_report_text(group, {**schedule, "send_when_empty": True}, camera,
                                      start_dt, end_dt, rcfg, source=source)
    return {"group": group_key, "schedule": schedule_name, "camera": camera, "source": source,
            "window_start": start_dt, "window_end": end_dt, "text": text, "input_info": info}


def describe(profile: dict | None, now: datetime | None = None) -> dict:
    """The resolved configuration plus each schedule's last window and next send time -- backs
    GET /reports/scheduled, so it's visible how profiles.yaml was actually interpreted."""
    rcfg = reports_config(profile)
    tz = report_timezone(profile)
    now_local = (now or datetime.now(timezone.utc)).astimezone(tz)
    groups = []
    for group in build_report_groups(profile):
        schedules = []
        for s in group["schedules"]:
            send_dt, start_dt, end_dt = resolve_window(s, now_local)
            schedules.append({
                "name": s["name"], "title": s["title"],
                "start": s["start"].strftime("%H:%M"), "end": s["end"].strftime("%H:%M"),
                "send_at": s["send_at"].strftime("%H:%M"),
                "per_camera": s["per_camera"], "cameras": s["cameras"],
                "send_when_empty": s["send_when_empty"],
                "last_window_start": start_dt, "last_window_end": end_dt,
                "last_send_at": send_dt, "next_send_at": send_dt + timedelta(days=1),
            })
        groups.append({
            "key": group["key"], "object_types": group["object_types"],
            "exclude_object_types": group["exclude_object_types"],
            "prompt": group["prompt"], "schedules": schedules,
        })
    import hourly_summaries
    return {
        "enabled": bool(rcfg.get("enabled")), "timezone": str(tz), "groups": groups,
        "hourly": {
            "enabled": hourly_summaries.hourly_enabled(rcfg),
            **{k: hourly_summaries.setting(rcfg, k) for k in hourly_summaries.DEFAULTS},
            "wait_for_hourly_minutes": rcfg.get("wait_for_hourly_minutes", _DEFAULT_WAIT_FOR_HOURLY_MINUTES),
        },
    }


def run_forever(profile: dict | None) -> None:
    rcfg = reports_config(profile)
    poll_interval = rcfg.get("poll_interval_seconds", _DEFAULT_POLL_INTERVAL_SECONDS)
    groups = build_report_groups(profile)
    poll_loop.run_forever(
        "scheduled_reports",
        lambda: run_once(profile),
        poll_interval,
        {
            "timezone": str(report_timezone(profile)),
            "groups": ", ".join(f"{g['key']}({len(g['schedules'])})" for g in groups) or "none",
            "provider": rcfg.get("provider", "llama_proxy"),
            "poll_interval": f"{poll_interval}s",
        },
    )
