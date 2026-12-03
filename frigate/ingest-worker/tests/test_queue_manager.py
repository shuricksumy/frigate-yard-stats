"""Tests for the admin Queue manager (db.queue_preview/queue_apply, GET /admin/queue/preview,
POST /admin/queue/apply). Needs a throwaway Postgres with schema.sql applied (skipped otherwise).
Endpoints are called directly with every parameter passed (see test_scheduled_reports.py)."""
import os
import uuid

os.environ.setdefault("MQTT_HOST", "localhost")
os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("FRIGATE_API_BASE", "http://frigate.test:5000")
os.environ.setdefault("API_KEY", "test-key")

import pytest  # noqa: E402
from fastapi import HTTPException  # noqa: E402

import api  # noqa: E402
import config  # noqa: E402
import db  # noqa: E402


@pytest.fixture
def cam():
    try:
        db.check_connection()
    except Exception as exc:
        pytest.skip(f"Postgres not reachable for integration test: {exc}")
    camera = f"qm-{uuid.uuid4().hex[:8]}"
    yield camera
    db._execute("DELETE FROM yard_stats.raw_events WHERE camera = %s", (camera,))
    db._execute("DELETE FROM yard_stats.visits WHERE cameras = %s", (camera,))


def _event(camera, objects, hours_ago, crop_status, attempts=3):
    return db._execute(
        """INSERT INTO yard_stats.raw_events (det_id, camera, objects, start_ts, end_ts, crop_status, crop_attempt_count)
           VALUES (%s, %s, %s, now() - %s * interval '1 hour', now() - %s * interval '1 hour', %s, %s) RETURNING id""",
        (f"qm-{uuid.uuid4()}", camera, objects, hours_ago, hours_ago, crop_status, attempts), fetch=True)[0]["id"]


def _status(eid):
    return db._execute("SELECT crop_status, crop_attempt_count FROM yard_stats.raw_events WHERE id = %s", (eid,), fetch=True)[0]


def test_preview_filters_by_status_age_camera_and_type(cam):
    old_car = _event(cam, "car", 30, "failed")
    _event(cam, "person", 30, "failed")
    _event(cam, "car", 0.1, "failed")
    _event(cam, "car", 30, "retry")
    _event(cam, "car", 30, "done")
    p = db.queue_preview("raw_events", "crop", ["failed"], older_than_minutes=24 * 60, camera=cam, object_type="car")
    assert p["count"] == 1 and p["sample"][0]["id"] == old_car
    p = db.queue_preview("raw_events", "crop", ["failed", "retry"], camera=cam)
    assert p["count"] == 4
    assert {r["key"]: r["count"] for r in p["by_status"]} == {"failed": 3, "retry": 1}
    p = db.queue_preview("raw_events", "crop", ["failed"], newer_than_minutes=60, camera=cam)
    assert p["count"] == 1


def test_apply_retry_resets_attempts_and_skip_is_terminal(cam):
    a = _event(cam, "car", 30, "failed", attempts=3)
    b = _event(cam, "car", 1, "failed", attempts=3)
    done = _event(cam, "car", 30, "done", attempts=1)
    assert db.queue_apply("retry", "raw_events", "crop", ["failed"], older_than_minutes=600, camera=cam) == 1
    assert _status(a) == {"crop_status": "retry", "crop_attempt_count": 0}
    assert _status(b)["crop_status"] == "failed"
    assert db.queue_apply("skip", "raw_events", "crop", ["failed", "retry"], camera=cam) == 2
    assert _status(a)["crop_status"] == "skipped" and _status(b)["crop_status"] == "skipped"
    assert _status(done)["crop_status"] == "done"
    # skipped rows can be brought back
    assert db.queue_apply("retry", "raw_events", "crop", ["skipped"], camera=cam) == 2


def test_processing_and_done_are_never_selectable(cam):
    with pytest.raises(ValueError):
        db.queue_preview("raw_events", "crop", ["processing", "done"])
    with pytest.raises(ValueError):
        db.queue_preview("raw_events", "nope", ["failed"])


def test_visits_object_type_matches_comma_joined_objects(cam):
    db._execute(
        """INSERT INTO yard_stats.visits (zone, objects, start_ts, end_ts, cameras, camera_count, video_status)
           VALUES ('z', 'car,person', now(), now(), %s, 1, 'retry')""", (cam,))
    assert db.queue_preview("visits", "video", ["retry"], camera=cam, object_type="person")["count"] == 1
    assert db.queue_preview("visits", "video", ["retry"], camera=cam, object_type="dog")["count"] == 0


def test_api_preview_reports_rows_beyond_max_age(cam, monkeypatch):
    _event(cam, "car", 30, "failed")
    _event(cam, "car", 0.1, "failed")
    monkeypatch.setattr(config, "VIDEO_MAX_AGE_HOURS", 1)
    db._execute("UPDATE yard_stats.raw_events SET video_status = crop_status WHERE camera = %s", (cam,))
    r = api.admin_queue_preview(table="raw_events", stage="video", status="failed", older_than_minutes=None,
                                newer_than_minutes=None, camera=cam, object_type=None)
    assert r["count"] == 2 and r["max_age_hours"] == 1 and r["beyond_max_age"] == 1
    with pytest.raises(HTTPException) as exc:
        api.admin_queue_preview(table="raw_events", stage="crop", status="done", older_than_minutes=None,
                                newer_than_minutes=None, camera=cam, object_type=None)
    assert exc.value.status_code == 400
    out = api.admin_queue_apply(action="skip", table="raw_events", stage="video", status="failed",
                                older_than_minutes=60, newer_than_minutes=None, camera=cam, object_type=None)
    assert out["changed"] == 1
