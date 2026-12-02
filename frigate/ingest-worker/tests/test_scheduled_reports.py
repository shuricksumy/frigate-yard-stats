"""Tests for scheduled_reports.py (scheduled Telegram reports) and its db.py functions.

Unit tests (no DB/network): window math, schedule validation, per-object-type grouping, message
formatting, and the run_once flow with db/llm/telegram monkeypatched. Integration tests (need a
throwaway Postgres with schema.sql applied, skipped otherwise): the exactly-once claim and the
activity query.
"""
import os
import uuid
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

os.environ.setdefault("MQTT_HOST", "localhost")
os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("FRIGATE_API_BASE", "http://frigate.test:5000")
os.environ.setdefault("API_KEY", "test-key")

import pytest  # noqa: E402

import config  # noqa: E402
import db  # noqa: E402
import scheduled_reports as sr  # noqa: E402

KYIV = ZoneInfo("Europe/Kyiv")
NIGHT = {"name": "night", "start": "21:00", "end": "07:00", "send_at": "07:30"}
DAY = {"name": "day", "start": "07:00", "end": "21:00", "send_at": "21:30"}


def _sched(raw):
    return sr.validate_schedules([raw], "test")[0]


# ---- resolve_window ----

def test_night_window_sent_in_the_morning_covers_last_night():
    now = datetime(2026, 12, 3, 7, 31, tzinfo=KYIV)
    send, start, end = sr.resolve_window(_sched(NIGHT), now)
    assert send == datetime(2026, 12, 3, 7, 30, tzinfo=KYIV)
    assert start == datetime(2026, 12, 2, 21, 0, tzinfo=KYIV)
    assert end == datetime(2026, 12, 3, 7, 0, tzinfo=KYIV)


def test_before_send_time_resolves_to_previous_days_send():
    now = datetime(2026, 12, 3, 7, 29, tzinfo=KYIV)
    send, start, end = sr.resolve_window(_sched(NIGHT), now)
    assert send == datetime(2026, 12, 2, 7, 30, tzinfo=KYIV)
    assert start == datetime(2026, 12, 1, 21, 0, tzinfo=KYIV)


def test_day_window_same_day():
    now = datetime(2026, 12, 3, 22, 0, tzinfo=KYIV)
    _send, start, end = sr.resolve_window(_sched(DAY), now)
    assert (start, end) == (datetime(2026, 12, 3, 7, 0, tzinfo=KYIV), datetime(2026, 12, 3, 21, 0, tzinfo=KYIV))


def test_equal_start_and_end_is_a_full_day():
    s = _sched({"name": "daily", "start": "00:00", "end": "00:00", "send_at": "00:05"})
    _send, start, end = sr.resolve_window(s, datetime(2026, 12, 3, 9, 0, tzinfo=KYIV))
    assert end - start == timedelta(days=1)
    assert end == datetime(2026, 12, 3, 0, 0, tzinfo=KYIV)


def test_send_before_window_end_reports_previous_span():
    s = _sched({"name": "early", "start": "07:00", "end": "21:00", "send_at": "06:00"})
    _send, start, end = sr.resolve_window(s, datetime(2026, 12, 3, 6, 10, tzinfo=KYIV))
    assert (start, end) == (datetime(2026, 12, 2, 7, 0, tzinfo=KYIV), datetime(2026, 12, 2, 21, 0, tzinfo=KYIV))


# ---- validate_schedules ----

def test_validate_accepts_yaml_sexagesimal_ints_and_drops_bad_entries():
    result = sr.validate_schedules([
        {"name": "night", "start": 1260, "end": 420, "send_at": 450},  # unquoted 21:00/07:00/07:30
        {"name": "broken", "start": "25:99"},
        {"name": "night", "start": "01:00", "end": "02:00", "send_at": "03:00"},  # duplicate name
    ], "test")
    assert [s["name"] for s in result] == ["night"]
    assert result[0]["start"] == time(21, 0) and result[0]["send_at"] == time(7, 30)


def test_validate_caps_at_max_schedules():
    raw = [{"name": f"s{i}", "start": "00:00", "end": "01:00", "send_at": "01:05"} for i in range(8)]
    assert len(sr.validate_schedules(raw, "test")) == config.REPORT_MAX_SCHEDULES == 5


# ---- build_report_groups (per object type) ----

def test_groups_types_sharing_defaults_and_splits_custom_ones():
    profile = {
        "defaults": {"report_schedules": [NIGHT, DAY], "report_prompt": "base prompt"},
        "object_types": {
            "car": {"report_prompt": "vehicle prompt"},
            "truck": {"report_prompt": "vehicle prompt"},
            "person": {"report_schedules": [NIGHT], "report_prompt": "person prompt"},
            "dog": {"report_schedules": []},
            "cat": {},  # inherits defaults -> stays in "all"
        },
    }
    groups = {g["key"]: g for g in sr.build_report_groups(profile)}
    assert set(groups) == {"all", "car+truck", "person"}  # dog opted out (empty schedules)
    assert groups["all"]["exclude_object_types"] == ["car", "dog", "person", "truck"]
    assert groups["all"]["object_types"] is None
    assert groups["car+truck"]["object_types"] == ["car", "truck"]
    assert groups["car+truck"]["prompt"] == "vehicle prompt"
    assert [s["name"] for s in groups["car+truck"]["schedules"]] == ["night", "day"]
    assert [s["name"] for s in groups["person"]["schedules"]] == ["night"]


def test_no_schedules_anywhere_means_no_groups():
    assert sr.build_report_groups({"object_types": {"car": {}}}) == []
    assert sr.build_report_groups(None) == []


def test_prompt_falls_back_to_builtin_default():
    groups = sr.build_report_groups({"defaults": {"report_schedules": [NIGHT]}})
    assert groups[0]["prompt"] == config.REPORT_DEFAULT_PROMPT
    assert groups[0]["exclude_object_types"] is None


# ---- input/message formatting ----

def test_build_report_input_samples_evenly_when_over_limit():
    start = datetime(2026, 12, 2, 21, 0, tzinfo=KYIV)
    activity = {
        "counts": [{"object_type": "car", "count": 10}],
        "sightings": [
            {"start_ts": (start + timedelta(minutes=i)).astimezone(timezone.utc), "camera": "c",
             "object_label": "car", "description": f"car {i}"}
            for i in range(10)
        ],
    }
    group = {"key": "all", "object_types": None, "exclude_object_types": None}
    text = sr.build_report_input(group, "outside", start, start + timedelta(hours=10), activity, max_lines=5)
    assert "5 of 10" in text
    assert "car 0" in text and "car 8" in text and "car 9" not in text
    assert "21:00 car: car 0" in text  # rendered in the report timezone


def test_format_message_escapes_llm_html():
    group = {"key": "person", "object_types": ["person"], "exclude_object_types": None}
    start = datetime(2026, 12, 2, 21, 0, tzinfo=KYIV)
    msg = sr.format_message(group, _sched(NIGHT), "outside", start, start + timedelta(hours=10), "a <b>bold</b> & claim")
    assert "&lt;b&gt;bold&lt;/b&gt; &amp; claim" in msg
    assert "OUTSIDE | person" in msg


# ---- run_once flow (db/llm/telegram mocked) ----

@pytest.fixture
def fake_backend(monkeypatch):
    state = {"claimed": set(), "rows": {}, "sent": [], "llm_calls": 0, "activity": None}

    def claim(group_key, schedule_name, camera, window_start, window_end, stale_minutes):
        key = (group_key, schedule_name, camera, window_start)
        if key in state["claimed"]:
            return None
        state["claimed"].add(key)
        row = {"id": len(state["rows"]) + 1, "camera": camera, "report_text": None}
        state["rows"][row["id"]] = {"key": key, "status": "processing"}
        return row

    def activity(start, end, camera=None, object_types=None, exclude_object_types=None):
        state["activity_args"] = (start, end, camera, object_types, exclude_object_types)
        return state["activity"] or {"counts": [{"object_type": "car", "count": 2}], "sightings": []}

    def chat(cfg, prompt, images, timeout):
        state["llm_calls"] += 1
        state["prompt"] = prompt
        return {"choices": [{"message": {"content": "Quiet night."}}]}

    monkeypatch.setattr(sr.db, "claim_scheduled_report", claim)
    monkeypatch.setattr(sr.db, "get_report_activity", activity)
    monkeypatch.setattr(sr.db, "get_distinct_cameras", lambda: ["outside", "outside2"])
    monkeypatch.setattr(sr.db, "set_scheduled_report_text", lambda rid, text: None)
    monkeypatch.setattr(sr.db, "complete_scheduled_report",
                        lambda rid, status, mid=None: state["rows"][rid].update(status=status))
    monkeypatch.setattr(sr.db, "fail_scheduled_report",
                        lambda rid, max_attempts: state["rows"][rid].update(status="retry"))
    monkeypatch.setattr(sr.llm, "chat_request", chat)
    # Hourly digests: none stored, nothing missing, so reports build from raw sightings
    # immediately (the digest-specific behavior is covered in test_hourly_summaries.py).
    state["digests"] = []
    state["missing"] = 0
    monkeypatch.setattr(sr.db, "get_hourly_summaries_for_window", lambda *a, **k: state["digests"])
    monkeypatch.setattr(sr.db, "count_missing_hourly", lambda *a, **k: state["missing"])
    monkeypatch.setattr(sr.db, "scheduled_report_exists", lambda *a, **k: False)
    monkeypatch.setattr(sr.db, "set_scheduled_report_input_info", lambda rid, info: state.setdefault("info", {}).update({rid: info}))
    monkeypatch.setattr(sr.telegram, "send_text", lambda text: state["sent"].append(text) or 42)
    return state


PROFILE = {
    "reports": {"enabled": True, "timezone": "Europe/Kyiv"},
    "defaults": {"report_schedules": [NIGHT, DAY], "report_prompt": "PROMPT"},
}


def test_run_once_sends_one_report_per_camera_once(fake_backend):
    now = datetime(2026, 12, 3, 7, 35, tzinfo=KYIV)
    sr.run_once(PROFILE, now=now)
    assert len(fake_backend["sent"]) == 2  # night report for each camera; day isn't due
    assert "Night report" in fake_backend["sent"][0]
    assert fake_backend["prompt"].startswith("PROMPT\n\n")
    start, end, *_ = fake_backend["activity_args"]
    assert start == datetime(2026, 12, 2, 19, 0, tzinfo=timezone.utc)  # 21:00 Kyiv (UTC+2)
    assert end == datetime(2026, 12, 3, 5, 0, tzinfo=timezone.utc)
    sr.run_once(PROFILE, now=now + timedelta(minutes=1))
    assert len(fake_backend["sent"]) == 2  # already claimed -- never sent twice


def test_run_once_skips_send_older_than_max_delay(fake_backend):
    sr.run_once(PROFILE, now=datetime(2026, 12, 3, 10, 0, tzinfo=KYIV))  # 07:30 + 2h passed
    assert fake_backend["sent"] == []


def test_run_once_disabled_does_nothing(fake_backend):
    sr.run_once({**PROFILE, "reports": {"enabled": False}}, now=datetime(2026, 12, 3, 7, 35, tzinfo=KYIV))
    assert fake_backend["sent"] == [] and not fake_backend["claimed"]


def test_empty_window_is_skipped_without_llm_call(fake_backend):
    fake_backend["activity"] = {"counts": [], "sightings": []}
    sr.run_once(PROFILE, now=datetime(2026, 12, 3, 7, 35, tzinfo=KYIV))
    assert fake_backend["sent"] == [] and fake_backend["llm_calls"] == 0
    assert all(r["status"] == "skipped" for r in fake_backend["rows"].values())


def test_send_when_empty_sends_without_llm(fake_backend):
    fake_backend["activity"] = {"counts": [], "sightings": []}
    profile = {**PROFILE, "defaults": {"report_schedules": [{**NIGHT, "send_when_empty": True, "per_camera": False}]}}
    sr.run_once(profile, now=datetime(2026, 12, 3, 7, 35, tzinfo=KYIV))
    assert len(fake_backend["sent"]) == 1 and "No activity detected." in fake_backend["sent"][0]
    assert "ALL CAMERAS" in fake_backend["sent"][0]
    assert fake_backend["llm_calls"] == 0


def test_telegram_failure_marks_retry(fake_backend, monkeypatch):
    monkeypatch.setattr(sr.telegram, "send_text", lambda text: None)
    sr.run_once(PROFILE, now=datetime(2026, 12, 3, 7, 35, tzinfo=KYIV))
    assert all(r["status"] == "retry" for r in fake_backend["rows"].values())


def test_per_type_group_passes_its_type_filter(fake_backend):
    profile = {
        "reports": {"enabled": True, "timezone": "Europe/Kyiv"},
        "defaults": {"report_schedules": []},
        "object_types": {"person": {"report_schedules": [{**NIGHT, "cameras": ["outside"]}]}},
    }
    sr.run_once(profile, now=datetime(2026, 12, 3, 7, 35, tzinfo=KYIV))
    assert len(fake_backend["sent"]) == 1
    _s, _e, camera, include, exclude = fake_backend["activity_args"]
    assert (camera, include, exclude) == ("outside", ["person"], None)


# ---- db integration ----

@pytest.fixture
def conn_ok():
    try:
        db.check_connection()
    except Exception as exc:
        pytest.skip(f"Postgres not reachable for integration test: {exc}")


def test_claim_scheduled_report_is_exactly_once_and_retry_reclaimable(conn_ok):
    key = f"pytest-{uuid.uuid4()}"
    ws = datetime(2026, 12, 2, 19, 0, tzinfo=timezone.utc)
    we = ws + timedelta(hours=10)
    try:
        row = db.claim_scheduled_report(key, "night", "outside", ws, we, stale_minutes=15)
        assert row is not None and row["status"] == "processing"
        assert db.claim_scheduled_report(key, "night", "outside", ws, we, stale_minutes=15) is None
        # A different camera/window is a separate report.
        assert db.claim_scheduled_report(key, "night", "outside2", ws, we, stale_minutes=15) is not None

        db.fail_scheduled_report(row["id"], max_attempts=3)
        again = db.claim_scheduled_report(key, "night", "outside", ws, we, stale_minutes=15)
        assert again is not None and again["id"] == row["id"] and again["attempt_count"] == 1

        db.set_scheduled_report_text(row["id"], "text")
        db.complete_scheduled_report(row["id"], "done", 99)
        assert db.claim_scheduled_report(key, "night", "outside", ws, we, stale_minutes=15) is None
        recent = {r["id"]: r for r in db.list_scheduled_reports(200)}
        assert recent[row["id"]]["telegram_message_id"] == 99
        assert recent[row["id"]]["report_text"] == "text"
    finally:
        db._execute("DELETE FROM yard_stats.scheduled_reports WHERE group_key = %s", (key,))


def test_claim_reclaims_stale_processing(conn_ok):
    key = f"pytest-{uuid.uuid4()}"
    ws = datetime(2026, 12, 2, 19, 0, tzinfo=timezone.utc)
    try:
        row = db.claim_scheduled_report(key, "night", "c", ws, ws + timedelta(hours=1), stale_minutes=15)
        db._execute(
            "UPDATE yard_stats.scheduled_reports SET status_changed_at = now() - interval '1 hour' WHERE id = %s",
            (row["id"],),
        )
        assert db.claim_scheduled_report(key, "night", "c", ws, ws + timedelta(hours=1), stale_minutes=15) is not None
    finally:
        db._execute("DELETE FROM yard_stats.scheduled_reports WHERE group_key = %s", (key,))


def test_get_report_activity_filters_window_camera_and_types(conn_ok):
    camera = f"pytest-report-{uuid.uuid4()}"
    base = datetime(2026, 1, 10, 12, 0, tzinfo=timezone.utc)
    ids = []

    def add(objects, offset_min, description):
        event_id = db._execute(
            """
            INSERT INTO yard_stats.raw_events (camera, zone, objects, start_ts, end_ts, det_id, has_snapshot)
            VALUES (%s, 'z', %s, %s, %s, %s, true) RETURNING id
            """,
            (camera, objects, base + timedelta(minutes=offset_min), base + timedelta(minutes=offset_min),
             f"pytest-{uuid.uuid4()}"), fetch=True,
        )[0]["id"]
        ids.append(event_id)
        if description:
            db._execute(
                "INSERT INTO yard_stats.sightings (raw_event_id, object_label, description) VALUES (%s, %s, %s)",
                (event_id, objects, description),
            )

    try:
        add("car", 0, "red car")
        add("person", 10, "person in a jacket")
        add("car", 20, None)  # counted, not described
        add("car", 60, "outside the window")  # window end is exclusive
        end = base + timedelta(minutes=60)
        all_types = db.get_report_activity(base, end, camera=camera)
        assert {c["object_type"]: c["count"] for c in all_types["counts"]} == {"car": 2, "person": 1}
        assert [s["description"] for s in all_types["sightings"]] == ["red car", "person in a jacket"]

        only_person = db.get_report_activity(base, end, camera=camera, object_types=["person"])
        assert [s["object_label"] for s in only_person["sightings"]] == ["person"]
        no_person = db.get_report_activity(base, end, camera=camera, exclude_object_types=["person"])
        assert {c["object_type"] for c in no_person["counts"]} == {"car"}
    finally:
        db._execute("DELETE FROM yard_stats.sightings WHERE raw_event_id = ANY(%s)", (ids,))
        db._execute("DELETE FROM yard_stats.raw_events WHERE id = ANY(%s)", (ids,))


# ---- on-demand preview (admin page "Generate report") ----

def test_preview_last_hours_works_without_any_schedules(fake_backend):
    now = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
    result = sr.preview({"reports": {"timezone": "UTC"}}, "all", "*", hours=6, now=now)
    start, end, camera, include, exclude = fake_backend["activity_args"]
    assert (start, end) == (now - timedelta(hours=6), now)
    assert (camera, include, exclude) == (None, None, None)
    assert "Report (last 6h)" in result["text"] and "Quiet night." in result["text"]
    assert not fake_backend["claimed"]  # never recorded as a scheduled send


def test_preview_schedule_window_and_unknown_names(fake_backend):
    now = datetime(2026, 12, 3, 12, 0, tzinfo=KYIV)
    result = sr.preview(PROFILE, "all", "outside", schedule_name="night", now=now)
    assert result["window_start"] == datetime(2026, 12, 2, 21, 0, tzinfo=KYIV)
    with pytest.raises(KeyError):
        sr.preview(PROFILE, "all", "outside", schedule_name="nope", now=now)
    with pytest.raises(KeyError):
        sr.preview(PROFILE, "person", "outside", now=now)


def test_preview_custom_range_uses_exact_start_and_end(fake_backend):
    start = datetime(2026, 11, 28, 18, 0, tzinfo=timezone.utc)
    end = datetime(2026, 11, 30, 6, 30, tzinfo=timezone.utc)
    result = sr.preview(PROFILE, "all", "outside", start=start, end=end,
                        now=datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc))
    s, e, *_ = fake_backend["activity_args"]
    assert (s, e) == (start, end)
    assert result["schedule"] is None
    assert "Report 28.11 20:00 – 30.11 08:30" in result["text"]  # titled in the report timezone (Kyiv)


# The endpoint functions are called directly (all params passed, since a bare call would get
# FastAPI's Query() defaults) -- fastapi.testclient needs an extra package CI doesn't install.
def _preview(start=None, end=None):
    import api
    return api.preview_scheduled_report(camera="*", schedule=None, hours=24, group="all", send=False,
                                        source="hourly", start=start, end=end)


def test_preview_api_validates_custom_range(monkeypatch):
    from fastapi import HTTPException
    d = lambda s: datetime.fromisoformat(s).replace(tzinfo=timezone.utc)  # noqa: E731
    for start, end, detail in ((None, d("2026-12-01"), "start"),
                               (d("2026-12-02"), d("2026-12-01"), "after"),
                               (d("2026-10-01"), d("2026-12-01"), "31 days")):
        with pytest.raises(HTTPException) as exc:
            _preview(start, end)
        assert exc.value.status_code == 400 and detail in exc.value.detail


def _history(**kw):
    import api
    args = dict(month=None, camera=None, group=None, schedule=None, status=None, limit=20, offset=0)
    return api.get_scheduled_report_history(**{**args, **kw})


def test_report_history_filters_and_pages(conn_ok):
    from fastapi import HTTPException
    group = f"pytest-{uuid.uuid4().hex[:6]}"
    base = datetime(2026, 11, 1, 21, tzinfo=timezone.utc)
    try:
        for i in range(5):
            start = base + timedelta(days=i * 10)  # Nov 1, 11, 21; Dec 1, 11
            row = db.claim_scheduled_report(group, "night", "cam", start, start + timedelta(hours=10), 15)
            db.complete_scheduled_report(row["id"], "skipped" if i == 0 else "done")
        r = _history(group=group, limit=2)
        assert r["total"] == 5 and len(r["items"]) == 2
        assert r["items"][0]["window_start"].date().isoformat() == "2026-12-11"  # newest window first
        r = _history(group=group, limit=2, offset=4)
        assert [i["window_start"].date().isoformat() for i in r["items"]] == ["2026-11-01"]
        assert _history(group=group, month="2026-11")["total"] == 3
        assert _history(group=group, status="skipped")["total"] == 1
        with pytest.raises(HTTPException) as exc:
            _history(month="nov")
        assert exc.value.status_code == 400
    finally:
        db._execute("DELETE FROM yard_stats.scheduled_reports WHERE group_key = %s", (group,))
