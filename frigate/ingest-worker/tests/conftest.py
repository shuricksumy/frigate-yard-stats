"""Suite-wide test defaults.

The crop/video claim functions gate 'new'/'retry' rows on how long ago they became ready
(CROP_INITIAL_WAIT_SECONDS / VIDEO_INITIAL_WAIT_SECONDS / VIDEO_RETRY_WAIT_SECONDS -- see
db.claim_next_batch/_video_ready_clause). Almost every DB test inserts a row and claims it in the
same instant, which those gates would (correctly) refuse. Zero them by default so tests about
other claim behavior aren't coupled to the readiness gate; tests about the gate itself pass
explicit wait values instead (see test_claim_readiness_gate.py).
"""
import os

os.environ.setdefault("MQTT_HOST", "localhost")
os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("FRIGATE_API_BASE", "http://frigate.test:5000")
os.environ.setdefault("API_KEY", "test-key")

import pytest  # noqa: E402

import config  # noqa: E402


@pytest.fixture(autouse=True)
def _no_claim_readiness_waits(monkeypatch):
    monkeypatch.setattr(config, "CROP_INITIAL_WAIT_SECONDS", 0)
    monkeypatch.setattr(config, "VIDEO_INITIAL_WAIT_SECONDS", 0)
    monkeypatch.setattr(config, "VIDEO_RETRY_WAIT_SECONDS", 0)
