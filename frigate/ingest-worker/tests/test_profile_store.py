"""Tests for profile_store.py and the admin Profile-tab endpoints (edit/validate/save profiles.yaml).
Unit tests use a temp file with db.insert_profile_version monkeypatched; the version-history test
needs a throwaway Postgres with schema.sql applied (skipped otherwise). Endpoints are called
directly (see test_scheduled_reports.py for why not TestClient)."""
import os

os.environ.setdefault("MQTT_HOST", "localhost")
os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("FRIGATE_API_BASE", "http://frigate.test:5000")
os.environ.setdefault("API_KEY", "test-key")

import pytest  # noqa: E402
from fastapi import HTTPException  # noqa: E402

import api  # noqa: E402
import config  # noqa: E402
import db  # noqa: E402
import profile_store  # noqa: E402
import schemas  # noqa: E402

GOOD = "defaults:\n  parallel_limit: 2\n"
GOOD2 = "defaults:\n  parallel_limit: 3\n"


@pytest.fixture
def profile_file(tmp_path, monkeypatch):
    p = tmp_path / "profiles.yaml"
    p.write_text(GOOD)
    monkeypatch.setattr(config, "AI_STAGE_PROFILE_PATH", str(p))
    saved = []
    monkeypatch.setattr(db, "insert_profile_version",
                        lambda content, sha, note, keep: saved.append(content) or len(saved))
    monkeypatch.setattr(profile_store, "restart_requested", False)
    return p, saved


def test_read_reports_text_hash_and_writability(profile_file):
    p, _ = profile_file
    r = profile_store.read()
    assert r["text"] == GOOD and r["sha256"] == profile_store.sha256(GOOD) and r["writable"]


def test_save_writes_in_place_and_backs_up_previous(profile_file):
    p, saved = profile_file
    inode = os.stat(p).st_ino
    r = profile_store.save(GOOD2, profile_store.sha256(GOOD))
    assert r["changed"] and p.read_text() == GOOD2
    assert saved == [GOOD]
    # same inode: a single-file bind mount keeps pointing at the host file
    assert os.stat(p).st_ino == inode


def test_save_adds_trailing_newline_and_noop_when_unchanged(profile_file):
    p, saved = profile_file
    r = profile_store.save(GOOD.rstrip("\n"), None)
    assert r["changed"] is False and saved == []


def test_save_refuses_unparseable_yaml(profile_file):
    p, saved = profile_file
    with pytest.raises(profile_store.InvalidProfileError) as exc:
        profile_store.save("defaults:\n  a: [1, 2\n", None)
    assert exc.value.result["fatal"] is True
    assert p.read_text() == GOOD and saved == []


def test_save_refuses_errors_unless_allowed(profile_file):
    p, _ = profile_file
    bad = "defaults:\n  parallel_limit: lots\n"
    result, _ = profile_store.validate(bad)
    assert result["errors"] and not result["fatal"]
    with pytest.raises(profile_store.InvalidProfileError):
        profile_store.save(bad, None)
    profile_store.save(bad, None, allow_errors=True)
    assert p.read_text() == bad


def test_save_detects_conflicting_edit_on_disk(profile_file):
    p, _ = profile_file
    base = profile_store.sha256(GOOD)
    p.write_text("defaults: {}\n")  # edited over SSH meanwhile
    with pytest.raises(profile_store.ConflictError):
        profile_store.save(GOOD2, base)
    assert p.read_text() == "defaults: {}\n"


def test_save_refuses_read_only_file(profile_file, monkeypatch):
    monkeypatch.setattr(profile_store, "is_writable", lambda: False)
    with pytest.raises(PermissionError):
        profile_store.save(GOOD2, None)


def test_api_get_flags_restart_needed(profile_file, monkeypatch):
    monkeypatch.setattr(api, "_profile", {"defaults": {"parallel_limit": 2}})
    assert api.admin_get_profile()["restart_needed"] is False
    monkeypatch.setattr(api, "_profile", {"defaults": {"parallel_limit": 9}})
    assert api.admin_get_profile()["restart_needed"] is True


def test_api_validate_text(profile_file):
    r = api.admin_validate_profile_text(schemas.ProfileText(text="defaults:\n  paralel_limit: 2\n"))
    assert r["ok"] and not r["fatal"]
    assert any("parallel_limit" in w["message"] for w in r["warnings"])


def test_api_save_status_codes(profile_file, monkeypatch):
    p, _ = profile_file
    with pytest.raises(HTTPException) as exc:
        api.admin_save_profile(schemas.ProfileSave(text="a: [", base_sha256=None))
    assert exc.value.status_code == 422 and exc.value.detail["fatal"]
    with pytest.raises(HTTPException) as exc:
        api.admin_save_profile(schemas.ProfileSave(text=GOOD2, base_sha256="stale"))
    assert exc.value.status_code == 409
    restarts = []
    monkeypatch.setattr(profile_store, "request_restart", lambda: restarts.append(1))
    r = api.admin_save_profile(schemas.ProfileSave(text=GOOD2, base_sha256=profile_store.sha256(GOOD), restart=True))
    assert r["changed"] and r["restarting"] and restarts == [1]


@pytest.fixture
def conn_ok():
    try:
        db.check_connection()
    except Exception as exc:
        pytest.skip(f"Postgres not reachable for integration test: {exc}")


def test_profile_versions_dedupe_and_prune(conn_ok):
    db._execute("DELETE FROM yard_stats.profile_versions")
    a = db.insert_profile_version("a: 1\n", "sha-a", None, keep=2)
    assert db.insert_profile_version("a: 1\n", "sha-a", None, keep=2) == a  # same content twice
    db.insert_profile_version("b: 1\n", "sha-b", None, keep=2)
    c = db.insert_profile_version("c: 1\n", "sha-c", "note", keep=2)
    versions = db.list_profile_versions()
    assert [v["sha256"] for v in versions] == ["sha-c", "sha-b"]
    assert versions[0]["lines"] == 2
    assert db.get_profile_version(c)["content"] == "c: 1\n"
    assert db.get_profile_version(a) is None
    db._execute("DELETE FROM yard_stats.profile_versions")
