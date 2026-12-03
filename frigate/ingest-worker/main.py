import logging
import sys
import threading

import uvicorn

import ai_worker
import alert_video_worker
import config
import crop_worker
import db
import hourly_summaries
import mqtt_ingest
import profile_config
import profile_store
import profile_validator
import scheduled_reports
import video_worker
import visit_summary_worker
import api
from api import app

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def main():
    # Validated first, before touching the database: a profiles.yaml that can't be parsed stops the
    # service with a readable message (file, line, column, the offending lines and a hint) instead
    # of a yaml traceback. Smaller problems (unknown keys, bad values) are logged and startup goes
    # on, since every one of them already has a runtime fallback. Check an edited file without
    # restarting: the admin dashboard's "Validate profile" button, or
    # `docker compose exec ingest-worker python profile_validator.py`.
    try:
        profile = profile_validator.load_profile(config.AI_STAGE_PROFILE_PATH)
    except profile_validator.ProfileError as exc:
        logging.getLogger("main").error("Cannot start -- profiles.yaml is invalid:\n%s", exc)
        sys.exit(1)
    db.ensure_schema()
    # The profile is loaded once (above) and threaded through to every worker that needs to resolve a per-object-type
    # Telegram mode or AI-stage enable flag (profile_config.py) -- avoids each thread re-reading
    # profiles.yaml off disk independently.
    # Lets /admin/overview resolve real per-deployment settings (profile_config.flag_summary)
    # instead of only ever showing config.py's hardcoded fallback -- see api.py's own comment.
    api.set_profile(profile)
    # Applies profiles.yaml's `defaults:` section to config.py's technical-tuning constants (queue
    # parallel limits, retry counts, timeouts, retention schedule -- see config.py's own comment)
    # once, before any worker starts -- these have no per-object-type meaning, unlike the settings
    # profile_config.py resolves per-call.
    config.apply_profile_defaults(profile)
    mqtt_ingest.start(profile)
    # The pipeline itself (MQTT ingest + crop poll loop) runs regardless of the API -- it's a
    # background thread so uvicorn can own the main thread for the admin/test API below.
    threading.Thread(target=crop_worker.run_forever, args=(profile,), name="crop_worker", daemon=True).start()
    # Only spins up a thread at all when video storage OR Telegram-video-without-storage is
    # wanted for at least one object type -- no polling overhead when nothing needs it, rather
    # than a thread that runs and no-ops forever. Checks
    # profile_config.any_video_events_worker_needed (storage OR Telegram video -- see that
    # module's "send-to-Telegram-without-storing" section) rather than the bare global flag -- a
    # profiles.yaml per-type override can start this thread even when the global default is off.
    if profile_config.any_video_events_worker_needed(profile):
        threading.Thread(target=video_worker.run_forever, args=(profile,), name="video_worker", daemon=True).start()
    # Independent switch, independent thread -- the alerts flow can be on/off regardless of the
    # events flow, so the two can be A/B'd separately. Same per-type-override-can-start-it check
    # as above.
    if profile_config.any_video_alerts_worker_needed(profile):
        threading.Thread(target=alert_video_worker.run_forever, args=(profile,), name="alert_video_worker", daemon=True).start()
    # Alternative to n8n/metadata-processor.json (see CLAUDE.md) -- off by default so a fresh
    # deploy still needs n8n for the AI stage until this is deliberately opted into. Checks
    # profile_config.any_ai_events_stage_enabled rather than the bare global flag -- a profiles.yaml
    # per-type override can start this thread even when the global default is off, as long as at
    # least one object type opts in.
    if profile_config.any_ai_events_stage_enabled(profile):
        threading.Thread(target=ai_worker.run_forever, args=(profile,), name="ai_worker", daemon=True).start()
    # Not a per-object-type setting (a visit isn't tied to one type), so this is a plain profile
    # lookup rather than a profile_config.py resolver -- see profiles.yaml's own visit_summary:
    # section.
    # `or {}` rather than a dict.get default -- a bare `visit_summary:` line (no keys under it)
    # parses to None, and .get(key, {}) only falls back when the key is absent, not when its value
    # is None. Without this, that YAML crashes the whole container at startup. Same form
    # visit_summary_worker.run_once already uses.
    if (profile.get("visit_summary") or {}).get("enabled"):
        threading.Thread(
            target=visit_summary_worker.run_forever, args=(profile,), name="visit_summary_worker", daemon=True,
        ).start()
    # Scheduled Telegram reports -- top-level `reports:` block, same plain on/off lookup as
    # visit_summary above; what/when to report is per object type (see scheduled_reports.py).
    # Hourly digests -- collected whenever reports are on (unless reports.hourly_summaries: false);
    # scheduled reports are written from them.
    if hourly_summaries.hourly_enabled(scheduled_reports.reports_config(profile)):
        threading.Thread(
            target=hourly_summaries.run_forever, args=(profile,), name="hourly_summaries", daemon=True,
        ).start()
    if scheduled_reports.reports_config(profile).get("enabled"):
        threading.Thread(
            target=scheduled_reports.run_forever, args=(profile,), name="scheduled_reports", daemon=True,
        ).start()
    uvicorn.run(app, host="0.0.0.0", port=config.API_PORT)
    # "Save & restart" on the admin page's Profile tab stops uvicorn with SIGTERM. Exit non-zero so
    # Docker restarts the container under any restart policy, loading the saved profiles.yaml.
    if profile_store.restart_requested:
        sys.exit(3)


if __name__ == "__main__":
    main()
