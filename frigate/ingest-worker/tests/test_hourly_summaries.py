"""Hourly digests (hourly_summaries.py) and how scheduled reports use them.

Unit tests need nothing; the integration tests need a reachable Postgres with schema.sql applied
(same setup as test_scheduled_reports.py). Each integration test uses a unique object label and
camera so it never sees another test's rows.
"""
import os
import uuid
from datetime import datetime, timedelta, timezone

os.environ.setdefault("MQTT_HOST", "localhost")
os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("FRIGATE_API_BASE", "http://frigate.test:5000")
os.environ.setdefault("API_KEY", "test-key")

import pytest  # noqa: E402

import db  # noqa: E402
import hourly_summaries as hs  # noqa: E402
import scheduled_reports as sr  # noqa: E402

UTC = timezone.utc
NIGHT = {"name": "night", "start": "21:00", "end": "07:00", "send_at": "07:30"}


# ---- which types get digests ----

def test_type_filter_all_group_excludes_only_opted_out_types():
    profile = {
        "defaults": {"report_schedules": [NIGHT]},
        "object_types": {
            "car": {"report_schedules": [NIGHT], "report_prompt": "cars"},  # own group
            "dog": {"report_schedules": []},                                # opted out
            "person": {},
        },
    }
    assert hs.reported_type_filter(profile) == (None, ["dog"])


def test_type_filter_only_custom_groups():
    profile = {
        "defaults": {"report_schedules": []},
        "object_types": {"car": {"report_schedules": [NIGHT]}, "person": {}},
    }
    assert hs.reported_type_filter(profile) == (["car"], None)


def test_type_filter_no_schedules_at_all_means_every_type():
    assert hs.reported_type_filter({"reports": {"enabled": True}}) == (None, None)


def test_hourly_enabled_follows_reports_and_can_be_switched_off():
    assert hs.hourly_enabled({"enabled": True}) is True
    assert hs.hourly_enabled({"enabled": True, "hourly_summaries": False}) is False
    assert hs.hourly_enabled({"enabled": False}) is False


# ---- digest input ----

def test_build_hour_input_has_durations_previous_digest_and_sampling():
    h = datetime(2026, 12, 2, 21, 0, tzinfo=UTC)
    activity = {
        "event_count": 12,
        "sightings": [
            {"start_ts": h + timedelta(minutes=i), "end_ts": h + timedelta(minutes=i, seconds=30 + 3600 * (i == 0)),
             "description": f"silver hatchback {i}\n  parked"}
            for i in range(10)
        ],
    }
    text = hs.build_hour_input("fisheye", "car", h, activity, "silver hatchback parked", UTC, max_lines=5)
    assert "Hour: 2026-12-02 21:00-22:00" in text
    assert "Detected events: 12 (10 with an AI description)" in text
    assert "Previous hour's digest: silver hatchback parked" in text
    assert "(5 of 10, evenly sampled)" in text
    assert "21:00 (lasted 1h 00m) silver hatchback 0 parked" in text
    assert "21:02 (lasted 30s)" in text


# ---- reports built from digests ----

def _sighting(ts, camera="fisheye", label="car", text="desc"):
    return {"start_ts": ts, "camera": camera, "object_label": label, "description": text}


def test_uncovered_sightings_keeps_only_hours_without_a_digest():
    h = datetime(2026, 12, 2, 21, 0, tzinfo=UTC)
    sightings = [_sighting(h + timedelta(minutes=5)), _sighting(h + timedelta(hours=1, minutes=5)),
                 _sighting(h + timedelta(minutes=10), label="person")]
    digests = [{"camera": "fisheye", "object_type": "car", "hour_start": h}]
    left = sr.uncovered_sightings(sightings, digests)
    assert left == [sightings[1], sightings[2]]


def test_build_report_input_lists_digests_then_uncovered_sightings():
    tz = UTC
    start = datetime(2026, 12, 2, 21, 0, tzinfo=tz)
    group = {"key": "car+truck", "object_types": ["car", "truck"], "exclude_object_types": None}
    digests = [
        {"camera": "fisheye", "object_type": "car", "hour_start": start, "event_count": 30,
         "summary": "Silver hatchback parked all hour (30 detections)."},
        {"camera": "fisheye", "object_type": "car", "hour_start": start + timedelta(hours=1),
         "event_count": 2, "summary": None},  # skipped -- no AI text, not listed
    ]
    activity = {"counts": [{"object_type": "car", "count": 32}],
                "sightings": [_sighting(start + timedelta(hours=2, minutes=3), text="white van arrives")]}
    text = sr.build_report_input(group, "fisheye", start, start + timedelta(hours=3), activity, 300, digests=digests)
    assert "Hourly digests" in text
    assert "12-02 21:00-22:00 car (30 events): Silver hatchback parked all hour" in text
    assert "Individual sightings not covered by an hourly digest (chronological):" in text
    assert "12-02 23:03 car: white van arrives" in text
    assert text.count("car (") == 1


@pytest.fixture
def report_backend(monkeypatch):
    state = {"digests": [], "prompt": None}
    start = datetime(2026, 12, 2, 21, 0, tzinfo=UTC)
    state["activity"] = {
        "counts": [{"object_type": "car", "count": 40}],
        "sightings": [_sighting(start + timedelta(minutes=m)) for m in range(0, 60, 2)]
                     + [_sighting(start + timedelta(hours=1, minutes=1), text="late van")],
    }
    monkeypatch.setattr(sr.db, "get_report_activity", lambda *a, **k: state["activity"])
    monkeypatch.setattr(sr.db, "get_hourly_summaries_for_window", lambda *a, **k: state["digests"])

    def chat(cfg, prompt, images, timeout):
        state["prompt"] = prompt
        return {"choices": [{"message": {"content": "ok"}}]}

    monkeypatch.setattr(sr.llm, "chat_request", chat)
    state["start"] = start
    return state


GROUP = {"key": "all", "object_types": None, "exclude_object_types": None, "prompt": "P"}
SCHED = {"name": "night", "title": None, "send_when_empty": False}


def test_report_uses_digests_and_reports_what_it_was_built_from(report_backend):
    start = report_backend["start"]
    report_backend["digests"] = [{"camera": "fisheye", "object_type": "car", "hour_start": start,
                                  "event_count": 30, "summary": "One silver hatchback parked."}]
    text, info = sr.generate_report_text(GROUP, SCHED, "fisheye", start, start + timedelta(hours=2),
                                         {"enabled": True})
    assert info == "1 hourly digest + 1 individual sighting"
    assert "One silver hatchback parked." in report_backend["prompt"]
    assert report_backend["prompt"].count("car: desc") == 0  # the covered hour's 30 raw lines are gone
    assert "late van" in report_backend["prompt"]


def test_report_source_raw_ignores_digests(report_backend):
    start = report_backend["start"]
    report_backend["digests"] = [{"camera": "fisheye", "object_type": "car", "hour_start": start,
                                  "event_count": 30, "summary": "One silver hatchback parked."}]
    _text, info = sr.generate_report_text(GROUP, SCHED, "fisheye", start, start + timedelta(hours=2),
                                          {"enabled": True}, source="raw")
    assert info == "raw: 31 sightings"
    assert "One silver hatchback parked." not in report_backend["prompt"]


def test_report_without_hourly_collection_never_reads_digests(report_backend, monkeypatch):
    called = []
    monkeypatch.setattr(sr.db, "get_hourly_summaries_for_window", lambda *a, **k: called.append(1) or [])
    start = report_backend["start"]
    sr.generate_report_text(GROUP, SCHED, "fisheye", start, start + timedelta(hours=2),
                            {"enabled": True, "hourly_summaries": False})
    assert called == []


def test_scheduled_report_waits_for_missing_digests_then_sends_anyway(monkeypatch):
    sent, claims = [], []
    monkeypatch.setattr(sr.db, "count_missing_hourly", lambda *a, **k: 2)
    monkeypatch.setattr(sr.db, "scheduled_report_exists", lambda *a, **k: False)
    monkeypatch.setattr(sr.db, "claim_scheduled_report", lambda *a, **k: claims.append(a) or None)
    profile = {"reports": {"enabled": True, "timezone": "UTC"},
               "defaults": {"report_schedules": [{**NIGHT, "per_camera": False}]}}
    sr.run_once(profile, now=datetime(2026, 12, 3, 7, 40, tzinfo=UTC))   # 10 min after send_at
    assert claims == []                                                    # still waiting
    sr.run_once(profile, now=datetime(2026, 12, 3, 8, 5, tzinfo=UTC))    # 35 min after: give up waiting
    assert len(claims) == 1
    del sent


# ---- database integration ----

@pytest.fixture
def conn_ok():
    try:
        db.check_connection()
    except Exception as exc:
        pytest.skip(f"Postgres not reachable for integration test: {exc}")


def _event(camera, label, start, seconds=30, ai_status="done", description=None):
    eid = db._execute(
        """
        INSERT INTO yard_stats.raw_events
            (camera, zone, objects, start_ts, end_ts, det_id, has_clip, has_snapshot, ai_status)
        VALUES (%s, 'z', %s, %s, %s, %s, true, true, %s) RETURNING id
        """,
        (camera, label, start, start + timedelta(seconds=seconds), f"pytest-{uuid.uuid4()}", ai_status),
        fetch=True,
    )[0]["id"]
    if description:
        db._execute(
            "INSERT INTO yard_stats.sightings (raw_event_id, object_label, description) VALUES (%s, %s, %s)",
            (eid, label, description),
        )
    return eid


def _cleanup(camera):
    db._execute("DELETE FROM yard_stats.hourly_summaries WHERE camera = %s", (camera,))
    db._execute(
        "DELETE FROM yard_stats.sightings WHERE raw_event_id IN "
        "(SELECT id FROM yard_stats.raw_events WHERE camera = %s)", (camera,))
    db._execute("DELETE FROM yard_stats.raw_events WHERE camera = %s", (camera,))


@pytest.fixture
def scene(conn_ok):
    camera, label = f"pytest-cam-{uuid.uuid4().hex[:6]}", f"pytest-{uuid.uuid4().hex[:6]}"
    hour = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - timedelta(hours=3)
    yield camera, label, hour
    _cleanup(camera)


def _profile(label):
    return {
        "reports": {"enabled": True, "timezone": "UTC", "chat_path": "/x", "hourly_settle_minutes": 15},
        "defaults": {"report_schedules": []},
        "object_types": {label: {"report_schedules": [NIGHT], "ai_events_stage_enabled": True,
                                 "event_prompt": "e", "chat_path": "/x"}},
    }


@pytest.fixture
def fake_llm(monkeypatch):
    calls = []

    def chat(cfg, prompt, images, timeout):
        calls.append({"cfg": cfg, "prompt": prompt})
        return {"choices": [{"message": {"content": f"digest {len(calls)}"}}]}

    monkeypatch.setattr(hs.llm, "chat_request", chat)
    return calls


def test_run_once_digests_closed_hours_skips_textless_and_heals_late_sightings(scene, fake_llm):
    camera, label, hour = scene
    _event(camera, label, hour + timedelta(minutes=5), seconds=4000, description="silver hatchback parked")
    _event(camera, label, hour + timedelta(minutes=20), description="silver hatchback parked")
    _event(camera, label, hour + timedelta(hours=1, minutes=5), ai_status="skipped")  # no text
    profile = _profile(label)

    assert hs.run_once(profile) == 2
    rows = {r["hour_start"]: r for r in db._execute(
        "SELECT * FROM yard_stats.hourly_summaries WHERE camera = %s", (camera,), fetch=True)}
    done = rows[hour]
    assert (done["status"], done["summary"], done["event_count"], done["sighting_count"]) == ("done", "digest 1", 2, 2)
    assert rows[hour + timedelta(hours=1)]["status"] == "skipped"
    assert "lasted 1h 06m" in fake_llm[0]["prompt"]
    assert fake_llm[0]["cfg"]["max_tokens"] == 400
    # Nothing left to do.
    assert hs.run_once(profile) == 0

    # A late AI analysis lands in the digested hour -> the digest is rebuilt from all three.
    _event(camera, label, hour + timedelta(minutes=40), description="white van arrives")
    assert hs.run_once(profile) == 1
    row = db._execute("SELECT * FROM yard_stats.hourly_summaries WHERE camera = %s AND hour_start = %s",
                      (camera, hour), fetch=True)[0]
    assert row["sighting_count"] == 3 and "white van arrives" in fake_llm[-1]["prompt"]


def test_hour_waits_while_ai_analysis_pending_then_gives_up(scene, fake_llm):
    camera, label, hour = scene
    _event(camera, label, hour + timedelta(minutes=5), description="person at the door")
    _event(camera, label, hour + timedelta(minutes=6), ai_status="new")  # still being analysed
    profile = _profile(label)
    profile["reports"]["hourly_max_wait_minutes"] = 600
    assert hs.run_once(profile) == 0  # held back
    profile["reports"]["hourly_max_wait_minutes"] = 60  # hour ended 2h ago -> stop waiting
    assert hs.run_once(profile) == 1


def test_current_hour_and_settle_delay_are_not_digested(conn_ok, fake_llm):
    camera, label = f"pytest-cam-{uuid.uuid4().hex[:6]}", f"pytest-{uuid.uuid4().hex[:6]}"
    try:
        _event(camera, label, datetime.now(UTC) - timedelta(minutes=1), description="just now")
        assert hs.run_once(_profile(label)) == 0
    finally:
        _cleanup(camera)


def test_previous_hour_digest_is_passed_as_context(scene, fake_llm):
    camera, label, hour = scene
    _event(camera, label, hour + timedelta(minutes=5), description="silver hatchback parks")
    _event(camera, label, hour + timedelta(hours=1, minutes=5), description="silver hatchback still parked")
    profile = _profile(label)
    profile["reports"]["hourly_batch_size"] = 1
    hs.run_once(profile)  # newest hour first: no previous digest yet
    hs.run_once(profile)  # older hour
    db.regenerate_hourly_summary(db._execute(
        "SELECT id FROM yard_stats.hourly_summaries WHERE camera = %s AND hour_start = %s",
        (camera, hour + timedelta(hours=1)), fetch=True)[0]["id"])
    hs.run_once(profile)
    assert "Previous hour's digest: digest 2" in fake_llm[-1]["prompt"]


def test_failed_llm_call_retries_then_fails(scene, monkeypatch):
    camera, label, hour = scene
    _event(camera, label, hour + timedelta(minutes=5), description="x")

    def boom(*a, **k):
        raise RuntimeError("model down")

    monkeypatch.setattr(hs.llm, "chat_request", boom)
    profile = _profile(label)
    profile["reports"]["max_attempts"] = 2
    hs.run_once(profile)
    row = db._execute("SELECT * FROM yard_stats.hourly_summaries WHERE camera = %s", (camera,), fetch=True)[0]
    assert row["status"] == "retry"
    db._execute("UPDATE yard_stats.hourly_summaries SET status_changed_at = now() - interval '1 hour' WHERE id = %s",
                (row["id"],))
    hs.run_once(profile)
    assert db.get_hourly_summary(row["id"])["status"] == "failed"


def test_window_digests_count_missing_and_coverage(scene, fake_llm):
    camera, label, hour = scene
    _event(camera, label, hour + timedelta(minutes=5), description="a")
    _event(camera, label, hour + timedelta(hours=1, minutes=5), description="b")
    window = (hour, hour + timedelta(hours=2))
    assert db.count_missing_hourly(*window, camera, [label], None) == 2
    profile = _profile(label)
    hs.run_once(profile)
    assert db.count_missing_hourly(*window, camera, [label], None) == 0
    digests = db.get_hourly_summaries_for_window(*window, camera, [label], None)
    assert [d["summary"] for d in digests] == ["digest 2", "digest 1"]  # chronological; newest built first
    # A window cutting an hour in half doesn't use that hour's digest.
    assert len(db.get_hourly_summaries_for_window(hour + timedelta(minutes=30), window[1], camera, [label], None)) == 1

    cov = hs.coverage(profile, hours=6, camera=camera)
    states = {c["hour_start"]: c["state"] for c in cov["cells"]}
    assert states == {hour: "done", hour + timedelta(hours=1): "done"}
    assert cov["totals"] == {"done": 2}
    assert len(cov["hours"]) == 6 and cov["enabled"] is True


def test_coverage_states_pending_and_off(scene):
    camera, label, hour = scene
    _event(camera, label, hour + timedelta(minutes=5), description="a")
    other = f"pytest-{uuid.uuid4().hex[:6]}"  # not covered by any report group
    _event(camera, other, hour + timedelta(minutes=5), description="b")
    cov = hs.coverage(_profile(label), hours=6, camera=camera)
    states = {c["object_type"]: c["state"] for c in cov["cells"]}
    assert states == {label: "pending", other: "off"}


# ---- calendar periods (admin page Day / Week / Month views) ----

DUBLIN = {"reports": {"enabled": True, "timezone": "Europe/Dublin"}}
NOW = datetime(2026, 12, 2, 20, 30, tzinfo=UTC)  # a Wednesday


def test_period_window_day_week_month_and_paging():
    day = hs.period_window(DUBLIN, "day", now=NOW)
    assert (day["date"], day["prev"], day["next"], day["is_current"]) == ("2026-12-02", "2026-12-01", None, True)
    assert day["since"].isoformat() == "2026-12-02T00:00:00+00:00"

    week = hs.period_window(DUBLIN, "week", datetime(2026, 11, 26).date(), now=NOW)
    assert week["first_day"].isoformat() == "2026-11-23"  # Monday
    assert (week["prev"], week["next"], week["is_current"]) == ("2026-11-16", "2026-11-30", False)

    month = hs.period_window(DUBLIN, "month", datetime(2026, 3, 15).date(), now=NOW)
    assert month["label"] == "March 2026"
    assert (month["prev"], month["next"]) == ("2026-02-01", "2026-04-01")
    # Summer time: local midnight of 1 April is 23:00 UTC the day before.
    assert month["until"].astimezone(UTC).isoformat() == "2026-03-31T23:00:00+00:00"
    assert hs.period_window(DUBLIN, "month", now=NOW)["next"] is None  # can't page into the future


def test_period_window_rejects_unknown_view():
    with pytest.raises(ValueError):
        hs.period_window(DUBLIN, "year", now=NOW)


def test_month_view_rolls_hours_up_into_days(scene, fake_llm):
    camera, label, hour = scene
    _event(camera, label, hour + timedelta(minutes=5), description="a")
    _event(camera, label, hour + timedelta(hours=1, minutes=5), description="b")
    profile = _profile(label)
    hs.run_once(profile)
    _event(camera, label, hour + timedelta(minutes=40), description="late")  # makes the first hour stale

    cov = hs.period_coverage(profile, "month", hour.date(), camera)
    assert cov["granularity"] == "day" and cov["cells"] == []
    assert hour.date().isoformat() in cov["days"]
    by_day = {}
    for c in cov["day_cells"]:
        by_day.setdefault(c["day"], []).append(c)
    total_events = sum(c["event_count"] for cells in by_day.values() for c in cells)
    assert total_events == 3
    states = {s for cells in by_day.values() for c in cells for s in c["states"]}
    assert states == {"done", "stale"}
    # A day still being worked on shows as such, and nothing failed.
    assert any(c["state"] == "stale" for cells in by_day.values() for c in cells)
    assert not any(c["has_failed"] for cells in by_day.values() for c in cells)

    day = hs.period_coverage(profile, "day", hour.date(), camera)
    assert day["granularity"] == "hour" and len(day["hours"]) == 24


def test_hourly_api_rejects_a_bad_date():
    # Called directly: fastapi.testclient needs an extra package CI doesn't install. (An unknown
    # `view` is rejected by the Query pattern before the function runs -- 422 from FastAPI.)
    from fastapi import HTTPException
    import api
    with pytest.raises(HTTPException) as exc:
        api.get_hourly_summaries(hours=48, camera=None, view="day", date_="02-12-2026")
    assert exc.value.status_code == 400
