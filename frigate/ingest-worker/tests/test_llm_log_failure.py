"""llm.log_call_failure: expected network failures of a model call log one line, not a traceback."""
import logging
import os

os.environ.setdefault("MQTT_HOST", "localhost")
os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("FRIGATE_API_BASE", "http://frigate.test:5000")
os.environ.setdefault("API_KEY", "test-key")

import requests  # noqa: E402

import llm  # noqa: E402

log = logging.getLogger("test-llm-failure")


def _log(exc, caplog):
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="test-llm-failure"):
        try:
            raise exc
        except Exception:
            llm.log_call_failure(log, "Visit summary failed for visit id=%s", 7)
    [record] = caplog.records
    return record


def test_timeout_is_one_warning_line_without_traceback(caplog):
    record = _log(requests.ReadTimeout("Read timed out. (read timeout=60)"), caplog)
    assert record.levelno == logging.WARNING
    assert record.exc_info is None
    msg = record.getMessage()
    assert "visit id=7" in msg and "did not answer in time" in msg and "read timeout=60" in msg


def test_connection_error_is_one_warning_line(caplog):
    record = _log(requests.ConnectionError("refused"), caplog)
    assert record.exc_info is None and "cannot reach the model" in record.getMessage()


def test_http_error_shows_status_and_body(caplog):
    resp = requests.Response()
    resp.status_code = 501
    resp._content = b'{"error": "not_supported_error"}'
    resp.url = "http://llm/x"
    record = _log(requests.HTTPError(response=resp), caplog)
    assert record.levelno == logging.ERROR and record.exc_info is None
    assert "HTTP 501" in record.getMessage() and "not_supported_error" in record.getMessage()


def test_unexpected_error_keeps_traceback(caplog):
    record = _log(KeyError("prompt"), caplog)
    assert record.exc_info is not None
