"""Shared "is Frigate's API answering right now?" gate for every stage that calls Frigate.

Why this exists: when Frigate's API stops answering (its worker threads all busy, e.g. dozens of
clip.mp4 exports still running in ffmpeg), every crop/video request here times out. Before this
gate, each timeout was retried a few seconds later. Frigate keeps running a clip export after the
client gives up, so every retry started one more ffmpeg job inside Frigate. A brief overload
turned into a pile-up of ~50 abandoned jobs and an unhealthy Frigate until restart. The retries
also used up each row's attempt budget, so every event in the outage window ended up `failed`.

How it works:
- `is_available()` is called once per poll tick by crop_worker/video_worker/alert_video_worker
  before they claim anything. It probes `GET /api/version` with a short timeout, at most once per
  `FRIGATE_HEALTH_CACHE_SECONDS`. If Frigate doesn't answer, the gate closes for
  `FRIGATE_UNAVAILABLE_BACKOFF_SECONDS` and the stages claim nothing in that time.
- `is_frigate_unreachable_error(exc)` says whether an exception is "Frigate didn't answer" (connect
  error, timeout) as opposed to a real answer such as a 404.
- `confirm_down()` is what a worker calls after such an error: it re-probes right away. If Frigate
  is really down, the row is released back to `retry` without counting an attempt (an outage
  delays events, it doesn't fail them). If the probe succeeds, Frigate is up and only this one
  request is slow, so the failure counts as normal. That keeps one permanently-bad event from
  retrying forever.

Module-level state shared by all threads, guarded by a lock. `FRIGATE_HEALTH_CHECK: false` turns
the whole gate off (always available, failures always count).
"""
import logging
import threading
import time

import requests

import config

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_last_probe_at = 0.0
_last_probe_ok = True
_unavailable_until = 0.0


def _probe() -> bool:
    try:
        resp = requests.get(
            f"{config.FRIGATE_API_BASE}/api/version", timeout=config.FRIGATE_HEALTH_TIMEOUT_SECONDS,
        )
        return resp.status_code < 500
    except requests.RequestException:
        return False


def _record(ok: bool, now: float) -> None:
    global _last_probe_at, _last_probe_ok, _unavailable_until
    was_ok = _last_probe_ok
    _last_probe_at = now
    _last_probe_ok = ok
    if ok:
        _unavailable_until = 0.0
        if not was_ok:
            logger.info("Frigate API is answering again; resuming crop/video stages")
    else:
        _unavailable_until = now + config.FRIGATE_UNAVAILABLE_BACKOFF_SECONDS
        if was_ok:
            logger.warning(
                "Frigate API not answering (%s/api/version); pausing crop/video stages for %ss",
                config.FRIGATE_API_BASE, config.FRIGATE_UNAVAILABLE_BACKOFF_SECONDS,
            )


def is_available() -> bool:
    if not config.FRIGATE_HEALTH_CHECK:
        return True
    with _lock:
        now = time.monotonic()
        if now < _unavailable_until:
            return False
        if now - _last_probe_at < config.FRIGATE_HEALTH_CACHE_SECONDS:
            return _last_probe_ok
        ok = _probe()
        _record(ok, time.monotonic())
        return ok


def confirm_down() -> bool:
    """Re-probe now. True means Frigate is really not answering (the gate is closed)."""
    if not config.FRIGATE_HEALTH_CHECK:
        return False
    with _lock:
        ok = _probe()
        _record(ok, time.monotonic())
        return not ok


def is_frigate_unreachable_error(exc: BaseException) -> bool:
    return isinstance(exc, (requests.ConnectionError, requests.Timeout))


def reset() -> None:
    """Test helper: forget all cached state."""
    global _last_probe_at, _last_probe_ok, _unavailable_until
    with _lock:
        _last_probe_at = 0.0
        _last_probe_ok = True
        _unavailable_until = 0.0
