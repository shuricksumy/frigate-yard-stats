"""Unit tests for profile_validator.py -- readable profiles.yaml errors instead of a traceback.
No database or network needed."""
import os
import pathlib

os.environ.setdefault("MQTT_HOST", "localhost")
os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("FRIGATE_API_BASE", "http://frigate.test:5000")
os.environ.setdefault("API_KEY", "test-key")

import pytest  # noqa: E402

import profile_validator as pv  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[1]

# The real-world mistake this validator was built for: one key under an object type indented 3
# spaces instead of 4.
MISINDENTED = """\
object_types:
  car:
    chat_path: /video/v1/chat/completions
    event_prompt: >-
      Describe the vehicle.

   report_schedules:
      - name: night
        start: "21:00"
        end: "07:00"
        send_at: "07:30"
"""


def _messages(issues):
    return [i["message"] for i in issues]


def test_syntax_error_names_line_column_and_indentation_hint():
    result = pv.validate_text(MISINDENTED, source="profiles.yaml")
    assert result["ok"] is False
    [err] = result["errors"]
    assert err["line"] == 7
    msg = err["message"]
    assert "profiles.yaml: invalid YAML at line 7, column 4" in msg
    assert ">    7 |    report_schedules:" in msg
    assert "indented 3 space(s) but the key above it ('event_prompt') is indented 4" in msg


def test_tab_indentation_hint():
    result = pv.validate_text("defaults:\n\tstale_minutes: 5\n")
    assert result["ok"] is False
    assert "TAB" in result["errors"][0]["message"]


def test_load_profile_raises_readable_error_for_bad_yaml(tmp_path):
    path = tmp_path / "profiles.yaml"
    path.write_text(MISINDENTED)
    with pytest.raises(pv.ProfileError) as exc:
        pv.load_profile(str(path))
    assert "line 7, column 4" in str(exc.value)


def test_load_profile_missing_file_is_a_profile_error(tmp_path):
    with pytest.raises(pv.ProfileError, match="cannot read"):
        pv.load_profile(str(tmp_path / "nope.yaml"))


def test_load_profile_rejects_non_mapping_top_level(tmp_path):
    path = tmp_path / "profiles.yaml"
    path.write_text("- just\n- a list\n")
    with pytest.raises(pv.ProfileError, match="top level must be a mapping"):
        pv.load_profile(str(path))


def test_load_profile_logs_semantic_problems_but_still_loads(tmp_path, caplog):
    path = tmp_path / "profiles.yaml"
    path.write_text("defaults:\n  stale_minuts: 5\n")
    with caplog.at_level("WARNING"):
        profile = pv.load_profile(str(path))
    assert profile == {"defaults": {"stale_minuts": 5}}
    assert "line 2 (defaults.stale_minuts)" in caplog.text
    assert "did you mean 'stale_minutes'" in caplog.text


def test_empty_file_loads_as_empty_profile(tmp_path):
    path = tmp_path / "profiles.yaml"
    path.write_text("")
    assert pv.load_profile(str(path)) == {}


@pytest.mark.parametrize("path", [
    ROOT / "profiles.yaml",
    ROOT.parent / "profiles.yaml.example",
])
def test_shipped_profiles_have_no_problems(path):
    if not path.exists():
        pytest.skip(f"{path} not present")
    result = pv.validate_file(str(path))
    assert result["errors"] == []
    assert result["warnings"] == []


def test_semantic_errors_carry_line_and_path():
    text = """\
defaults:
  ai_events_stage_enabled: "true"
  telegram_events_mode: images
  report_schedules:
    - name: night
      start: "25:00"
      end: "07:00"
    - name: night
      start: "07:00"
      end: "21:00"
      send_at: "21:30"
object_types:
  car:
    chat_path: /x
    event_prompt: hi
    timeout_seconds: -1
    provider: claude
reports:
  timezone: Mars/Olympus
"""
    errors = pv.validate_text(text)["errors"]
    by_path = {e["path"]: e for e in errors}
    assert "quoted" in by_path["defaults.ai_events_stage_enabled"]["message"]
    assert by_path["defaults.ai_events_stage_enabled"]["line"] == 2
    assert "images" in by_path["defaults.telegram_events_mode"]["message"]
    assert "missing required 'send_at'" in by_path["defaults.report_schedules[0]"]["message"]
    assert by_path["defaults.report_schedules[0].start"]["line"] == 6
    assert "duplicate schedule name" in by_path["defaults.report_schedules[1].name"]["message"]
    assert by_path["object_types.car.timeout_seconds"]["line"] == 16
    assert "claude" in by_path["object_types.car.provider"]["message"]
    assert "unknown timezone" in by_path["reports.timezone"]["message"]
    # Sorted by line.
    lines = [e["line"] for e in errors]
    assert lines == sorted(lines)


def test_unknown_and_misplaced_keys_are_warnings():
    text = """\
defaults:
  chat_path: /x
object_types:
  car:
    chat_path: /x
    event_prompt: hi
    parallel_limit: 3
    report_schedules:
      - {name: a, start: "01:00", end: "02:00", send_at: "03:00", cameraz: [x]}
store_video_events: true
"""
    result = pv.validate_text(text)
    assert result["ok"] is True
    warnings = " | ".join(_messages(result["warnings"]))
    assert "'chat_path' has no effect here" in warnings
    assert "'parallel_limit' has no effect here" in warnings
    assert "did you mean 'cameras'" in warnings
    assert "'store_video_events' has no effect here -- it belongs under defaults:" in warnings


def test_ai_enabled_type_without_prompt_or_chat_path_is_an_error():
    text = "defaults:\n  ai_events_stage_enabled: true\nobject_types:\n  dog:\n    timeout_seconds: 5\n"
    messages = _messages(pv.validate_text(text)["errors"])
    assert any("no event_prompt" in m for m in messages)
    assert any("no chat_path" in m for m in messages)


def test_alias_shared_entries_validate_without_duplicates():
    text = """\
object_types:
  car: &v
    chat_path: /x
    event_prompt: hi
    bogus_key: 1
  truck: *v
"""
    warnings = pv.validate_text(text)["warnings"]
    # Reported once per label that uses it, each pointing at the anchored entry's line.
    assert {w["path"] for w in warnings} == {"object_types.car.bogus_key", "object_types.truck.bogus_key"}
    assert warnings[0]["line"] == 5


def test_reports_enabled_without_timezone_warns(monkeypatch):
    monkeypatch.delenv("TZ", raising=False)
    result = pv.validate_text("reports:\n  enabled: true\n  chat_path: /x\n")
    assert any("read as UTC" in m for m in _messages(result["warnings"]))


def test_unquoted_sexagesimal_times_are_accepted():
    # YAML 1.1 reads unquoted 21:00 as the integer 1260 -- scheduled_reports accepts that too.
    text = "defaults:\n  report_schedules:\n    - {name: n, start: 21:00, end: 07:00, send_at: 07:30}\n"
    assert pv.validate_text(text)["errors"] == []


def test_cli_exit_codes(tmp_path, capsys):
    good = tmp_path / "good.yaml"
    good.write_text("object_types: {}\n")
    bad = tmp_path / "bad.yaml"
    bad.write_text(MISINDENTED)
    assert pv.main(["x", str(good)]) == 0
    assert pv.main(["x", str(bad)]) == 1
    out = capsys.readouterr().out
    assert "FAILED" in out and "line 7, column 4" in out


def test_timeout_longer_than_stale_window_warns():
    text = """\
visit_summary:
  enabled: true
  chat_path: /x
  prompt: p
  timeout_seconds: 600
  stale_minutes: 5
object_types:
  car:
    chat_path: /x
    event_prompt: hi
    timeout_seconds: 600
"""
    warnings = pv.validate_text(text)["warnings"]
    paths = {w["path"]: w["message"] for w in warnings}
    assert "Set visit_summary.stale_minutes to at least 12" in paths["visit_summary.timeout_seconds"]
    assert "defaults.ai_stage_stale_minutes" in paths["object_types.car.timeout_seconds"]


def test_timeout_inside_stale_window_is_fine():
    text = """\
defaults:
  ai_stage_stale_minutes: 12
object_types:
  car: {chat_path: /x, event_prompt: hi, timeout_seconds: 600}
visit_summary: {enabled: true, chat_path: /x, prompt: p, timeout_seconds: 600, stale_minutes: 12}
reports: {enabled: true, chat_path: /x, timezone: UTC, timeout_seconds: 600, stale_minutes: 15}
"""
    assert pv.validate_text(text)["warnings"] == []


def test_video_download_batch_longer_than_stale_window_warns():
    _, warnings = pv.validate({"defaults": {"video_parallel_limit": 3, "video_download_timeout_seconds": 120}})
    assert any("video_parallel_limit" in w["message"] and "stale_minutes" in w["message"] for w in warnings)
    _, warnings = pv.validate({"defaults": {"video_parallel_limit": 1, "video_download_timeout_seconds": 120}})
    assert not any("video_parallel_limit" in w["message"] for w in warnings)
