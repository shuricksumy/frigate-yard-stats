"""Reading and writing profiles.yaml for the admin page's Profile tab.

The file is a single-file bind mount (docker-compose.yml: ./profiles.yaml:/app/profiles.yaml), so it
is rewritten IN PLACE (open "w", same inode). The usual write-temp-then-rename would fail with EBUSY
on a bind-mounted file, and would detach the container's view from the host file even where it
worked. Before each write the previous content goes to yard_stats.profile_versions, so a bad edit can
be restored from the UI.

Nothing here applies a new profile to the running service: almost every setting is read once at
startup (worker threads, config.apply_profile_defaults), so a saved edit takes effect on restart.
request_restart() exits the process for that; the container's `restart: unless-stopped` brings it
back up with the new file.
"""
import hashlib
import logging
import os
import signal
import threading

import config
import db
import profile_validator

logger = logging.getLogger(__name__)

# How many previous versions the Profile tab keeps.
PROFILE_VERSIONS_KEEP = 50

# Set by request_restart(); main.py exits non-zero once uvicorn has stopped, so the container is
# restarted under `restart: on-failure` as well as `unless-stopped`/`always`.
restart_requested = False


class ConflictError(Exception):
    """The file changed on disk since the editor loaded it."""


class InvalidProfileError(Exception):
    def __init__(self, result: dict):
        super().__init__("profile is invalid")
        self.result = result


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def path() -> str:
    return config.AI_STAGE_PROFILE_PATH


def is_writable() -> bool:
    p = path()
    return os.path.isfile(p) and os.access(p, os.W_OK)


def read() -> dict:
    p = path()
    with open(p, encoding="utf-8") as f:
        text = f.read()
    return {
        "path": p,
        "text": text,
        "sha256": sha256(text),
        "writable": is_writable(),
        "modified_at": os.path.getmtime(p),
    }


def validate(text: str) -> tuple[dict, dict | None]:
    """validate_text() minus the parsed profile, plus `fatal`: true when the service could not
    start with this text at all (unparseable YAML, or a top level that isn't a mapping)."""
    result = profile_validator.validate_text(text, source=os.path.basename(path()))
    profile = result.pop("profile")
    fatal = (profile is None and bool(result["errors"])) or (profile is not None and not isinstance(profile, dict))
    result["fatal"] = fatal
    return result, (profile if not fatal else None)


def save(text: str, base_sha256: str | None, allow_errors: bool = False, note: str | None = None) -> dict:
    """Validates, backs up the current file and writes `text`. Refuses (InvalidProfileError) a
    profile the service couldn't start with, and one with errors unless allow_errors -- errors are
    only logged at startup and fall back to defaults, so saving them is possible but deliberate.
    Refuses (ConflictError) when the file changed on disk since `base_sha256` was read, so an edit
    made over SSH meanwhile is never silently overwritten."""
    if not text.endswith("\n"):
        text += "\n"
    result, _ = validate(text)
    if result["fatal"] or (result["errors"] and not allow_errors):
        raise InvalidProfileError(result)
    if not is_writable():
        raise PermissionError(
            f"{path()} is read-only -- mount it writable in docker-compose.yml "
            "(./profiles.yaml:/app/profiles.yaml, without :ro) and recreate the container"
        )
    current = read()
    if base_sha256 and current["sha256"] != base_sha256:
        raise ConflictError("profiles.yaml changed on disk since it was loaded -- reload it first")
    if current["text"] == text:
        return {"changed": False, "sha256": current["sha256"], "version_id": None, **result}
    version_id = db.insert_profile_version(current["text"], current["sha256"], note, PROFILE_VERSIONS_KEEP)
    with open(path(), "w", encoding="utf-8") as f:  # in place -- see the module docstring
        f.write(text)
    logger.info("profiles.yaml saved from the admin page (previous content kept as version %s)", version_id)
    return {"changed": True, "sha256": sha256(text), "version_id": version_id, **result}


def request_restart(delay_seconds: float = 1.0) -> None:
    """Stops the process shortly after the HTTP response has gone out. SIGTERM makes uvicorn shut
    down cleanly and main.py return; Docker's restart policy (restart: unless-stopped) then starts
    the container again, which loads the saved profiles.yaml."""
    def _stop():
        logger.warning("Restarting to apply profiles.yaml (requested from the admin page)")
        os.kill(os.getpid(), signal.SIGTERM)

    global restart_requested
    restart_requested = True
    threading.Timer(delay_seconds, _stop).start()
