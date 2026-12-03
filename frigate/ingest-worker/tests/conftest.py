"""Suite-wide test defaults.

The crop/video claim functions gate 'new'/'retry' rows on how long ago they became ready
(CROP_INITIAL_WAIT_SECONDS / VIDEO_INITIAL_WAIT_SECONDS / VIDEO_RETRY_WAIT_SECONDS -- see
db.claim_next_batch/_video_ready_clause). Almost every DB test inserts a row and claims it in the
same instant, which those gates would (correctly) refuse. Zero them by default so tests about
other claim behavior aren't coupled to the readiness gate; tests about the gate itself pass
explicit wait values instead (see test_claim_readiness_gate.py).

The Frigate health gate (frigate_health.py) is also off by default: the test FRIGATE_API_BASE
isn't reachable, so the gate would otherwise pause every worker test. test_frigate_health.py turns
it back on explicitly.
"""
import os

os.environ.setdefault("MQTT_HOST", "localhost")
os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("FRIGATE_API_BASE", "http://frigate.test:5000")
os.environ.setdefault("API_KEY", "test-key")

import pytest  # noqa: E402

import config  # noqa: E402
import frigate_health  # noqa: E402


@pytest.fixture(autouse=True)
def _no_claim_readiness_waits(monkeypatch):
    monkeypatch.setattr(config, "CROP_INITIAL_WAIT_SECONDS", 0)
    monkeypatch.setattr(config, "VIDEO_INITIAL_WAIT_SECONDS", 0)
    monkeypatch.setattr(config, "VIDEO_RETRY_WAIT_SECONDS", 0)
    monkeypatch.setattr(config, "FRIGATE_HEALTH_CHECK", False)
    frigate_health.reset()
