"""Integration tests for the claim-time readiness gates that replaced the workers' in-thread sleeps.

crop_worker/video_worker/alert_video_worker used to time.sleep() once per claimed row (initial
head start) and once per failure (retry wait), idling their single thread. Those waits now live in
the claim SQL instead (db.claim_next_batch / db._video_ready_clause): a row that isn't ready yet is
simply not claimed this tick. Requires a reachable, throwaway Postgres with schema.sql applied.

Each test uses a unique object label so the object_types claim filter isolates it from any other
rows in the table (claim_next_batch has no such filter, so those tests only check membership).
"""
import os
import uuid

os.environ.setdefault("MQTT_HOST", "localhost")
os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("FRIGATE_API_BASE", "http://frigate.test:5000")
os.environ.setdefault("API_KEY", "test-key")

import pytest  # noqa: E402

import db  # noqa: E402


@pytest.fixture
def conn_ok():
    try:
        db.check_connection()
    except Exception as exc:
        pytest.skip(f"Postgres not reachable for integration test: {exc}")


def _label():
    return f"pytest-{uuid.uuid4().hex[:8]}"


def _insert_event(objects, crop_status="done", video_status="new",
                  age_seconds=0, crop_age_seconds=0, end_age_seconds=0, status_age_seconds=0):
    rows = db._execute(
        """
        INSERT INTO yard_stats.raw_events
            (camera, zone, objects, start_ts, end_ts, det_id, has_clip, has_snapshot,
             crop_status, crop_status_changed_at, video_status, video_status_changed_at, created_at)
        VALUES ('pytest-cam', 'pytest-zone', %s,
                now() - (%s * interval '1 second') - interval '5 seconds',
                now() - (%s * interval '1 second'),
                %s, true, true, %s,
                now() - (%s * interval '1 second'), %s,
                now() - (%s * interval '1 second'),
                now() - (%s * interval '1 second'))
        RETURNING id
        """,
        (objects, end_age_seconds, end_age_seconds, f"pytest-{uuid.uuid4()}", crop_status,
         crop_age_seconds, video_status, status_age_seconds, age_seconds),
        fetch=True,
    )
    return rows[0]["id"]


def _insert_visit_with_event(objects, video_status="new", age_seconds=0, end_age_seconds=0, status_age_seconds=0):
    visit_id = db._execute(
        """
        INSERT INTO yard_stats.visits
            (zone, objects, start_ts, end_ts, cameras, camera_count, video_status,
             video_status_changed_at, created_at)
        VALUES ('pytest-zone', %s,
                now() - (%s * interval '1 second') - interval '5 seconds',
                now() - (%s * interval '1 second'),
                'pytest-cam', 1, %s,
                now() - (%s * interval '1 second'),
                now() - (%s * interval '1 second'))
        RETURNING id
        """,
        (objects, end_age_seconds, end_age_seconds, video_status, status_age_seconds, age_seconds),
        fetch=True,
    )[0]["id"]
    # The visit claim's object_types filter matches the representative linked raw_event's label.
    event_id = _insert_event(objects, end_age_seconds=end_age_seconds)
    db._execute("UPDATE yard_stats.raw_events SET visit_id = %s WHERE id = %s", (visit_id, event_id))
    return visit_id, event_id


def _cleanup(event_ids=(), visit_ids=()):
    if event_ids:
        db._execute("DELETE FROM yard_stats.raw_events WHERE id = ANY(%s)", (list(event_ids),))
    if visit_ids:
        db._execute("DELETE FROM yard_stats.visits WHERE id = ANY(%s)", (list(visit_ids),))


# ---- crop ----

def test_crop_claim_skips_new_row_younger_than_initial_wait(conn_ok):
    fresh = _insert_event(_label(), crop_status="new", age_seconds=0)
    old = _insert_event(_label(), crop_status="new", age_seconds=120)
    try:
        claimed = {r["id"] for r in db.claim_next_batch(1000, initial_wait_seconds=60)}
        assert old in claimed
        assert fresh not in claimed
    finally:
        _cleanup(event_ids=[fresh, old])


def test_crop_claim_never_delays_retry_rows(conn_ok):
    retry = _insert_event(_label(), crop_status="retry", age_seconds=0)
    try:
        claimed = {r["id"] for r in db.claim_next_batch(1000, initial_wait_seconds=60)}
        assert retry in claimed
    finally:
        _cleanup(event_ids=[retry])


# ---- per-event video ----

def test_video_claim_waits_initial_wait_after_crop_done(conn_ok):
    label = _label()
    fresh = _insert_event(label, crop_age_seconds=2, end_age_seconds=30)
    ready = _insert_event(label, crop_age_seconds=30, end_age_seconds=60)
    try:
        claimed = {r["id"] for r in db.claim_video_batch(10, object_types=[label], initial_wait_seconds=10)}
        assert claimed == {ready}
    finally:
        _cleanup(event_ids=[fresh, ready])


def test_video_claim_waits_for_post_padding_tail_to_be_recorded(conn_ok):
    label = _label()
    # Cropped long ago, but the event only ended 20s ago: a 30s post-padding tail isn't recorded yet.
    row = _insert_event(label, crop_age_seconds=120, end_age_seconds=20)
    try:
        assert db.claim_video_batch(10, object_types=[label], initial_wait_seconds=5, post_padding_seconds=30) == []
        claimed = db.claim_video_batch(10, object_types=[label], initial_wait_seconds=5, post_padding_seconds=5)
        assert [r["id"] for r in claimed] == [row]
    finally:
        _cleanup(event_ids=[row])


def test_video_claim_waits_retry_wait_after_last_failure(conn_ok):
    label = _label()
    just_failed = _insert_event(label, video_status="retry", status_age_seconds=1)
    failed_a_while_ago = _insert_event(label, video_status="retry", status_age_seconds=60)
    try:
        claimed = {r["id"] for r in db.claim_video_batch(10, object_types=[label], retry_wait_seconds=10)}
        assert claimed == {failed_a_while_ago}
    finally:
        _cleanup(event_ids=[just_failed, failed_a_while_ago])


# ---- per-visit video ----

def test_visit_video_claim_waits_initial_wait_and_post_padding(conn_ok):
    label = _label()
    fresh_visit, fresh_event = _insert_visit_with_event(label, age_seconds=2, end_age_seconds=5)
    ready_visit, ready_event = _insert_visit_with_event(label, age_seconds=60, end_age_seconds=60)
    try:
        claimed = {
            r["id"] for r in db.claim_visit_video_batch(
                10, object_types=[label], initial_wait_seconds=10, post_padding_seconds=5,
            )
        }
        assert claimed == {ready_visit}
    finally:
        _cleanup(event_ids=[fresh_event, ready_event], visit_ids=[fresh_visit, ready_visit])


def test_visit_video_claim_waits_retry_wait(conn_ok):
    label = _label()
    just_failed, e1 = _insert_visit_with_event(label, video_status="retry", status_age_seconds=1)
    failed_a_while_ago, e2 = _insert_visit_with_event(label, video_status="retry", status_age_seconds=60)
    try:
        claimed = {r["id"] for r in db.claim_visit_video_batch(10, object_types=[label], retry_wait_seconds=10)}
        assert claimed == {failed_a_while_ago}
    finally:
        _cleanup(event_ids=[e1, e2], visit_ids=[just_failed, failed_a_while_ago])
