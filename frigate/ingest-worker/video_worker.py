import logging

import config
import db
import frigate_health
import poll_loop
import profile_config
import telegram
import video

logger = logging.getLogger(__name__)


def process_claimed_event(row: dict, profile: dict | None = None) -> None:
    event_id = row["id"]
    object_label = row.get("objects")
    # No head-start/retry sleeps in here -- VIDEO_INITIAL_WAIT_SECONDS/VIDEO_RETRY_WAIT_SECONDS
    # (plus the clip's post-padding tail) are enforced at claim time by db.claim_video_batch, so
    # this single thread never idles between rows.

    # This row was only claimed at all because EITHER storage is on OR Telegram wants a video for
    # this type (profile_config.video_events_claim_filter) -- resolve both here once, up front,
    # rather than re-deriving "why was I claimed" deeper in the function.
    store = profile_config.store_video_events_enabled(profile, object_label)
    mode = profile_config.telegram_events_mode(profile, object_label)
    reply_to = row.get("telegram_photo_message_id")
    filename = f"{object_label or 'event'}-{event_id}.mp4"

    try:
        # download_clip already returns the full clip as bytes in memory -- store_clip (below)
        # is a genuinely separate, optional step from here, not a precondition of sending to
        # Telegram; content itself is what gets sent either way, whether or not it's also
        # persisted to disk (see telegram._post_video's own comment).
        content = video.download_clip(
            row,
            profile_config.video_pre_padding_seconds(profile, object_label),
            profile_config.video_post_padding_seconds(profile, object_label),
        )

        if store:
            path = video.store_clip(row, content)
            db.mark_video_done(event_id, path)
            logger.info("Stored video for raw_event id=%s det_id=%s path=%s", event_id, row.get("det_id"), path)
            try:
                telegram.send_video(
                    content, filename, telegram.build_caption(row), reply_to_message_id=reply_to, mode=mode,
                )
            except Exception:
                # telegram.py itself shouldn't raise, but never let a Telegram hiccup take down
                # the video poll loop -- storage already succeeded, so a notification failure is
                # logged only, same as before send-without-store existed.
                logger.warning("Telegram video send raised unexpectedly for raw_event id=%s", event_id, exc_info=True)
        else:
            # Storage is off for this type -- the only reason this row was claimed at all is that
            # Telegram wants a video for it, so the send's own success/failure IS the outcome here
            # (unlike the storage branch above, where a Telegram hiccup doesn't affect an already-
            # successful video_status). A failed send with nothing stored is a genuine failure --
            # raise so the existing retry-or-fail-with-cap handling below applies, the same as a
            # download failure would.
            sent = telegram.send_video(
                content, filename, telegram.build_caption(row), reply_to_message_id=reply_to, mode=mode,
            )
            if not sent:
                raise RuntimeError(
                    f"Telegram video send failed for raw_event id={event_id} and storage is disabled"
                )
            db.mark_video_done(event_id, None)
            logger.info(
                "Sent video to Telegram (not stored) for raw_event id=%s det_id=%s", event_id, row.get("det_id"),
            )

    except Exception as exc:
        if frigate_health.is_frigate_unreachable_error(exc) and frigate_health.confirm_down():
            # Frigate itself isn't answering -- release uncounted; the gate pauses this stage.
            logger.warning(
                "Video deferred for raw_event id=%s det_id=%s: Frigate API not answering (%s)",
                event_id, row.get("det_id"), exc,
            )
            db.release_video_claim(event_id)
            return
        logger.warning(
            "Video download/send not ready or failed for raw_event id=%s det_id=%s (attempt %s/%s)",
            event_id, row.get("det_id"), row.get("video_attempt_count", 0) + 1, config.VIDEO_MAX_ATTEMPTS,
        )
        db.mark_video_retry_or_failed(event_id, config.VIDEO_MAX_ATTEMPTS)


def run_once(profile: dict | None = None) -> None:
    db.reap_stale_video_processing()
    in_progress = db.count_video_in_progress()
    available_capacity = max(0, config.VIDEO_PARALLEL_LIMIT - in_progress)
    if available_capacity <= 0:
        return

    # Eligible if EITHER storage is on OR Telegram wants a video for that type (send-without-
    # store) -- see profile_config.py's "send-to-Telegram-without-storing" section.
    object_types, exclude_object_types = profile_config.video_events_claim_filter(profile)
    # An EMPTY list means "base disabled and nothing opted in per-type" -- nothing for this stage
    # to do at all. None means "no filter", i.e. every type is eligible, so the two must not be
    # conflated (a plain `if not object_types` would wrongly skip the unfiltered case).
    if object_types is not None and not object_types:
        return
    # Don't add clip exports to a Frigate that isn't answering (see frigate_health.py).
    if not frigate_health.is_available():
        return
    # Past video_max_age_hours a row can't be claimed any more -- close it instead of leaving it
    # waiting forever.
    expired = db.expire_old_video_backlog("raw_events", config.VIDEO_MAX_AGE_HOURS)
    if expired:
        logger.info("Skipped %d raw_events video row(s) older than video_max_age_hours=%s", expired, config.VIDEO_MAX_AGE_HOURS)
    claimed = db.claim_video_batch(
        available_capacity, config.VIDEO_MAX_AGE_HOURS,
        object_types=object_types, exclude_object_types=exclude_object_types,
        post_padding_seconds=profile_config.max_video_post_padding_seconds(profile),
    )
    for i, row in enumerate(claimed):
        if i > 0 and not frigate_health.is_available():
            # Frigate went down mid-batch: release the rest uncounted (see crop_worker.run_once).
            for rest in claimed[i:]:
                db.release_video_claim(rest["id"])
            break
        process_claimed_event(row, profile)


def run_forever(profile: dict | None = None) -> None:
    poll_loop.run_forever(
        "video_worker",
        lambda: run_once(profile),
        config.POLL_INTERVAL_SECONDS,
        _startup_settings(),
    )


def _startup_settings() -> dict:
    return {
        "parallel_limit": config.VIDEO_PARALLEL_LIMIT,
        "initial_wait": f"{config.VIDEO_INITIAL_WAIT_SECONDS}s",
        "min_valid_bytes": config.VIDEO_MIN_VALID_BYTES,
        "max_attempts": config.VIDEO_MAX_ATTEMPTS,
        "retry_wait": f"{config.VIDEO_RETRY_WAIT_SECONDS}s",
        "download_timeout": f"{config.VIDEO_DOWNLOAD_TIMEOUT_SECONDS}s",
        "frigate_health_check": config.FRIGATE_HEALTH_CHECK,
        "max_age_hours": config.VIDEO_MAX_AGE_HOURS,
        "poll_interval": f"{config.POLL_INTERVAL_SECONDS}s",
    }
