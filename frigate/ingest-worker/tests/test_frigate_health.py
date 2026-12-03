"""Tests for frigate_health.py -- the gate that stops crop/video stages from piling more requests
onto a Frigate whose API isn't answering, and keeps an outage from using up rows' attempts.

No DB or network: requests.get and the db functions are stubbed.
"""
import os

os.environ.setdefault("MQTT_HOST", "localhost")
os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("FRIGATE_API_BASE", "http://frigate.test:5000")
os.environ.setdefault("API_KEY", "test-key")

import pytest  # noqa: E402
import requests  # noqa: E402

import alert_video_worker  # noqa: E402
import config  # noqa: E402
import crop_worker  # noqa: E402
import frigate_health  # noqa: E402
import video_worker  # noqa: E402


class _Resp:
    def __init__(self, status_code=200):
        self.status_code = status_code


@pytest.fixture
def gate_on(monkeypatch):
    monkeypatch.setattr(config, "FRIGATE_HEALTH_CHECK", True)
    monkeypatch.setattr(config, "FRIGATE_UNAVAILABLE_BACKOFF_SECONDS", 60)
    monkeypatch.setattr(config, "FRIGATE_HEALTH_CACHE_SECONDS", 15)
    frigate_health.reset()
    yield
    frigate_health.reset()


def _frigate(monkeypatch, up: bool):
    calls = []

    def fake_get(url, timeout=None):
        calls.append(url)
        if not up:
            raise requests.ReadTimeout("timed out")
        return _Resp(200)

    monkeypatch.setattr(frigate_health.requests, "get", fake_get)
    return calls


# ---- the gate itself ----

def test_gate_disabled_is_always_available(monkeypatch):
    monkeypatch.setattr(config, "FRIGATE_HEALTH_CHECK", False)
    calls = _frigate(monkeypatch, up=False)
    assert frigate_health.is_available() is True
    assert frigate_health.confirm_down() is False
    assert calls == []


def test_gate_open_when_frigate_answers(gate_on, monkeypatch):
    calls = _frigate(monkeypatch, up=True)
    assert frigate_health.is_available() is True
    assert calls == ["http://frigate.test:5000/api/version"]


def test_successful_probe_is_cached(gate_on, monkeypatch):
    calls = _frigate(monkeypatch, up=True)
    frigate_health.is_available()
    frigate_health.is_available()
    assert len(calls) == 1


def test_gate_closes_and_backs_off_when_frigate_times_out(gate_on, monkeypatch):
    calls = _frigate(monkeypatch, up=False)
    assert frigate_health.is_available() is False
    # Within the backoff window: no new probe, still closed -- even if Frigate came back.
    _frigate(monkeypatch, up=True)
    assert frigate_health.is_available() is False
    assert len(calls) == 1


def test_gate_reopens_after_backoff(gate_on, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(frigate_health.time, "monotonic", lambda: clock[0])
    _frigate(monkeypatch, up=False)
    assert frigate_health.is_available() is False
    _frigate(monkeypatch, up=True)
    clock[0] += 61
    assert frigate_health.is_available() is True


def test_5xx_counts_as_down(gate_on, monkeypatch):
    monkeypatch.setattr(frigate_health.requests, "get", lambda url, timeout=None: _Resp(504))
    assert frigate_health.is_available() is False


def test_unreachable_error_classification():
    assert frigate_health.is_frigate_unreachable_error(requests.ReadTimeout())
    assert frigate_health.is_frigate_unreachable_error(requests.ConnectTimeout())
    assert frigate_health.is_frigate_unreachable_error(requests.ConnectionError())
    assert not frigate_health.is_frigate_unreachable_error(requests.HTTPError("404"))
    assert not frigate_health.is_frigate_unreachable_error(RuntimeError())


# ---- crop worker ----

def _stub_crop_db(monkeypatch, rows):
    log = []
    monkeypatch.setattr(crop_worker.retention, "maybe_run_retention", lambda: None)
    monkeypatch.setattr(crop_worker.db, "reap_stale_processing", lambda: None)
    monkeypatch.setattr(crop_worker.db, "count_in_progress", lambda: 0)

    def claim(n):
        log.append(("claim", n))
        return rows

    monkeypatch.setattr(crop_worker.db, "claim_next_batch", claim)
    monkeypatch.setattr(crop_worker.db, "mark_crop_failed", lambda i, *a: log.append(("failed", i)))
    monkeypatch.setattr(crop_worker.db, "release_crop_claim", lambda i: log.append(("released", i)))
    return log


def test_crop_run_once_claims_nothing_while_frigate_down(gate_on, monkeypatch):
    _frigate(monkeypatch, up=False)
    log = _stub_crop_db(monkeypatch, [{"id": 1}])
    crop_worker.run_once()
    assert log == []


def test_crop_timeout_while_frigate_down_is_released_uncounted(gate_on, monkeypatch):
    log = _stub_crop_db(monkeypatch, [])

    def boom(row, **kw):
        _frigate(monkeypatch, up=False)  # Frigate goes down during the request
        raise requests.ReadTimeout("timed out")

    monkeypatch.setattr(crop_worker.crop, "crop_event", boom)
    crop_worker.process_claimed_event({"id": 7, "det_id": "x", "objects": "car"})
    assert log == [("released", 7)]


def test_crop_timeout_while_frigate_up_counts_as_attempt(gate_on, monkeypatch):
    _frigate(monkeypatch, up=True)
    log = _stub_crop_db(monkeypatch, [])

    def boom(row, **kw):
        raise requests.ReadTimeout("timed out")

    monkeypatch.setattr(crop_worker.crop, "crop_event", boom)
    crop_worker.process_claimed_event({"id": 7, "det_id": "x", "objects": "car"})
    assert log == [("failed", 7)]


def test_crop_batch_rest_released_when_frigate_goes_down_midway(gate_on, monkeypatch):
    _frigate(monkeypatch, up=True)
    log = _stub_crop_db(monkeypatch, [{"id": 1}, {"id": 2}, {"id": 3}])
    processed = []

    def process(row, profile=None):
        processed.append(row["id"])
        _frigate(monkeypatch, up=False)
        frigate_health.confirm_down()

    monkeypatch.setattr(crop_worker, "process_claimed_event", process)
    crop_worker.run_once()
    assert processed == [1]
    assert ("released", 2) in log and ("released", 3) in log


# ---- video workers ----

def test_video_run_once_claims_nothing_while_frigate_down(gate_on, monkeypatch):
    _frigate(monkeypatch, up=False)
    claimed = []
    monkeypatch.setattr(video_worker.db, "reap_stale_video_processing", lambda: None)
    monkeypatch.setattr(video_worker.db, "count_video_in_progress", lambda: 0)
    monkeypatch.setattr(video_worker.profile_config, "video_events_claim_filter", lambda p: (None, None))
    monkeypatch.setattr(video_worker.db, "claim_video_batch", lambda *a, **k: claimed.append(1) or [])
    video_worker.run_once()
    assert claimed == []


def test_video_timeout_while_frigate_down_is_released_uncounted(gate_on, monkeypatch):
    log = []
    monkeypatch.setattr(video_worker.db, "mark_video_retry_or_failed", lambda i, m: log.append(("failed", i)))
    monkeypatch.setattr(video_worker.db, "release_video_claim", lambda i: log.append(("released", i)))

    def boom(*a, **k):
        _frigate(monkeypatch, up=False)
        raise requests.ReadTimeout("timed out")

    monkeypatch.setattr(video_worker.video, "download_clip", boom)
    video_worker.process_claimed_event({"id": 9, "det_id": "x", "objects": "car"})
    assert log == [("released", 9)]


def test_visit_video_timeout_while_frigate_up_counts_as_attempt(gate_on, monkeypatch):
    _frigate(monkeypatch, up=True)
    log = []
    monkeypatch.setattr(alert_video_worker.db, "mark_visit_video_retry_or_failed",
                        lambda i, m: log.append(("failed", i)))
    monkeypatch.setattr(alert_video_worker.db, "release_visit_video_claim", lambda i: log.append(("released", i)))
    monkeypatch.setattr(alert_video_worker.db, "get_representative_event_for_visit",
                        lambda vid: {"objects": "car"})
    monkeypatch.setattr(alert_video_worker.db, "count_events_for_visit", lambda vid: 1)

    def boom(*a, **k):
        raise requests.ReadTimeout("timed out")

    monkeypatch.setattr(alert_video_worker.video, "download_clip", boom)
    alert_video_worker.process_claimed_visit(
        {"id": 4, "start_ts": 1, "end_ts": 2, "cameras": "cam", "objects": "car"},
    )
    assert log == [("failed", 4)]


def test_clip_download_uses_configured_timeout(monkeypatch):
    import video

    seen = {}

    class R:
        content = b"x" * 5000

        def raise_for_status(self):
            pass

    def fake_get(url, timeout=None):
        seen["timeout"] = timeout
        return R()

    monkeypatch.setattr(config, "VIDEO_DOWNLOAD_TIMEOUT_SECONDS", 120)
    monkeypatch.setattr(video.requests, "get", fake_get)
    video.download_clip({"start_ts": 100, "end_ts": 110, "camera": "cam", "det_id": "d"})
    assert seen["timeout"] == 120
