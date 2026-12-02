import base64
import logging

import requests

import config

logger = logging.getLogger(__name__)


def build_caption(row: dict) -> str:
    objects = (row.get("objects") or "event").strip()
    camera = (row.get("camera") or "").upper()
    return f"\U0001F6A8 <b>{objects.upper()} DETECTED</b> | {camera}"


def send_photo(image_base64: str, caption: str, mode: str | None = None) -> int | None:
    """POSTs the crop as a photo. Returns the Telegram message_id on success (needed later so a
    matching video send can reply to it), or None on any failure. Never raises -- mirrors the
    n8n workflow's onError: continueErrorOutput on 'Send Photo (Telegram)'.

    `mode` lets a caller pass an already-resolved per-object-type override (see
    profile_config.telegram_events_mode) instead of the global config.TELEGRAM_EVENTS_MODE --
    omit it (or pass None) to keep using the global default, same as before this existed."""
    effective_mode = mode if mode is not None else config.TELEGRAM_EVENTS_MODE
    if effective_mode not in ("image", "all"):
        return None
    try:
        resp = requests.post(
            f"{config.TELEGRAM_API_BASE_URL}/bot{config.TELEGRAM_BOT_TOKEN}/sendPhoto",
            data={"chat_id": config.TELEGRAM_CHAT_ID, "parse_mode": "HTML", "caption": caption},
            files={"photo": ("crop.jpg", base64.b64decode(image_base64), "image/jpeg")},
            timeout=30,
        )
        resp.raise_for_status()
        result = resp.json().get("result") or {}
        return result.get("message_id")
    except Exception:
        logger.warning("Telegram sendPhoto failed", exc_info=True)
        return None


def build_visit_caption(camera: str, objects: str | None, event_count: int) -> str:
    label = (objects or "activity").strip()
    grouped_note = f" ({event_count} events grouped)" if event_count and event_count > 1 else ""
    return f"\U0001F514 <b>VISIT: {label.upper()}</b> | {(camera or '').upper()}{grouped_note}"


def send_visit_summary(
    camera: str, objects: str | None, event_count: int,
    image_base64: str | None = None, mode: str | None = None,
) -> int | None:
    """Fires once per visit (Frigate review 'end', see mqtt_ingest.py) -- a plain photo of the
    representative event's own crop, or a text-only summary if that isn't ready yet. Gated by
    TELEGRAM_ALERTS_MODE being "image" or "all", independent of TELEGRAM_EVENTS_MODE above (the
    existing per-raw_event notifications) -- lets you A/B per-event vs. per-visit notifications.
    Never raises.

    `mode` lets a caller pass an already-resolved per-object-type override (see
    profile_config.telegram_alerts_mode) instead of the global config.TELEGRAM_ALERTS_MODE --
    omit it (or pass None) to keep using the global default, same as before this existed."""
    effective_mode = mode if mode is not None else config.TELEGRAM_ALERTS_MODE
    if effective_mode not in ("image", "all"):
        return None
    caption = build_visit_caption(camera, objects, event_count)
    try:
        if image_base64:
            resp = requests.post(
                f"{config.TELEGRAM_API_BASE_URL}/bot{config.TELEGRAM_BOT_TOKEN}/sendPhoto",
                data={"chat_id": config.TELEGRAM_CHAT_ID, "parse_mode": "HTML", "caption": caption},
                files={"photo": ("visit.jpg", base64.b64decode(image_base64), "image/jpeg")},
                timeout=30,
            )
        else:
            resp = requests.post(
                f"{config.TELEGRAM_API_BASE_URL}/bot{config.TELEGRAM_BOT_TOKEN}/sendMessage",
                data={"chat_id": config.TELEGRAM_CHAT_ID, "parse_mode": "HTML", "text": caption},
                timeout=30,
            )
        resp.raise_for_status()
        result = resp.json().get("result") or {}
        return result.get("message_id")
    except Exception:
        logger.warning("Telegram visit summary send failed", exc_info=True)
        return None


def _post_video(content: bytes, filename: str, caption: str, reply_to_message_id: int | None) -> bool:
    # Bytes-based rather than a filesystem path -- video_worker.py/alert_video_worker.py already
    # have the clip's full content in memory (video.download_clip's own return value) whether or
    # not they also persist it to disk, so sending straight from that same buffer works
    # identically either way and is the only option at all when storage is disabled (see
    # profile_config.py's "send-to-Telegram-without-storing" section) -- there's no video_path to
    # read back from in that case.
    try:
        data = {"chat_id": config.TELEGRAM_CHAT_ID, "parse_mode": "HTML", "caption": caption}
        if reply_to_message_id is not None:
            data["reply_to_message_id"] = reply_to_message_id
        resp = requests.post(
            f"{config.TELEGRAM_API_BASE_URL}/bot{config.TELEGRAM_BOT_TOKEN}/sendVideo",
            data=data,
            files={"video": (filename, content, "video/mp4")},
            timeout=120,
        )
        resp.raise_for_status()
        return True
    except Exception:
        logger.warning("Telegram sendVideo failed for %s", filename, exc_info=True)
        return False


def send_video(
    content: bytes, filename: str, caption: str, reply_to_message_id: int | None, mode: str | None = None,
) -> bool:
    """POSTs the clip as a video (from an in-memory buffer, whether or not it's also stored to
    disk), replying to reply_to_message_id if given (mirrors the n8n workflow's 'Has Reply
    Target?' branch -- 'Send Video (Reply)' vs 'Send Video (No Reply)'). Never raises; logs a
    warning and returns False on failure so the caller can carry on.

    `mode` lets a caller pass an already-resolved per-object-type override (see
    profile_config.telegram_events_mode) instead of the global config.TELEGRAM_EVENTS_MODE."""
    effective_mode = mode if mode is not None else config.TELEGRAM_EVENTS_MODE
    if effective_mode not in ("video", "all"):
        return False
    return _post_video(content, filename, caption, reply_to_message_id)


def send_visit_video(
    content: bytes, filename: str, caption: str, reply_to_message_id: int | None, mode: str | None = None,
) -> bool:
    """Alerts-flow counterpart to send_video -- gated by TELEGRAM_ALERTS_MODE being "video" or
    "all" instead of TELEGRAM_EVENTS_MODE, otherwise identical (same reply-threading onto the
    earlier visit-summary message, same never-raises failure handling, same in-memory-buffer
    source). Called by alert_video_worker once a visit's clip finishes downloading.

    `mode` lets a caller pass an already-resolved per-object-type override (see
    profile_config.telegram_alerts_mode) instead of the global config.TELEGRAM_ALERTS_MODE."""
    effective_mode = mode if mode is not None else config.TELEGRAM_ALERTS_MODE
    if effective_mode not in ("video", "all"):
        return False
    return _post_video(content, filename, caption, reply_to_message_id)


# Telegram's hard limit for one sendMessage text.
TELEGRAM_MAX_MESSAGE_CHARS = 4096


def send_text(text: str) -> int | None:
    """Plain HTML text message (scheduled reports -- scheduled_reports.py). Not gated by any
    TELEGRAM_*_MODE: a report is only ever configured on purpose, via profiles.yaml's
    report_schedules. Truncates to Telegram's 4096-character limit. Returns the message_id, or
    None on any failure (including no bot token/chat configured). Never raises."""
    if not config.TELEGRAM_BOT_TOKEN or not config.TELEGRAM_CHAT_ID:
        logger.warning("Telegram send_text skipped: TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID not configured")
        return None
    if len(text) > TELEGRAM_MAX_MESSAGE_CHARS:
        text = text[: TELEGRAM_MAX_MESSAGE_CHARS - 1] + "\u2026"
    try:
        resp = requests.post(
            f"{config.TELEGRAM_API_BASE_URL}/bot{config.TELEGRAM_BOT_TOKEN}/sendMessage",
            data={"chat_id": config.TELEGRAM_CHAT_ID, "parse_mode": "HTML", "text": text},
            timeout=30,
        )
        resp.raise_for_status()
        return (resp.json().get("result") or {}).get("message_id")
    except Exception:
        logger.warning("Telegram sendMessage failed", exc_info=True)
        return None
