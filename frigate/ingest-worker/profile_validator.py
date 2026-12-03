"""Loads and validates profiles.yaml, producing human-readable problems instead of a traceback.

Three entry points:
- load_profile(path): what main.py uses at startup. A YAML syntax error or a broken top-level
  structure raises ProfileError, whose message names the file, line and column, shows the
  offending lines with a caret, and (for the usual culprit, indentation) says what is wrong.
- validate_text(text): parses and checks the full contents without raising -- used by the admin
  dashboard's "Validate profile" button (GET /admin/profile/validate), so an edited, bind-mounted
  profiles.yaml can be checked BEFORE restarting the container.
- `python profile_validator.py [path]`: the same check from a shell, e.g.
  `docker compose exec ingest-worker python profile_validator.py`. Exit code 1 on any error.

Semantic problems are reported with the line they're on (via yaml.compose's node marks) and are
split into errors (a value the pipeline will ignore or misread -- e.g. a report schedule with a bad
time is dropped) and warnings (most often an unknown key, i.e. a typo that silently does nothing).
Only syntax/structure errors stop the service from starting; the rest is logged loudly at startup,
since the runtime already tolerates each of them.
"""
import logging
import os
import re
import sys
from zoneinfo import ZoneInfo

import yaml

import config

logger = logging.getLogger(__name__)

# ---- What each section may contain ----

# Resolvable per object type, with defaults: as the fallback tier (profile_config.py).
PER_TYPE_KEYS = {
    "telegram_events_mode", "telegram_alerts_mode", "ai_events_stage_enabled",
    "min_event_duration_seconds", "video_pre_padding_seconds", "video_post_padding_seconds",
    "report_schedules", "report_prompt", "report_hourly_prompt", "ai_image_max_dimension", "store_event_images",
    "store_video_events", "store_video_alerts",
}
# Only meaningful on an object_types.<label> entry (the AI stage's own model/prompt routing).
TYPE_ONLY_KEYS = {"chat_path", "timeout_seconds", "event_prompt", "alert_prompt", "provider", "model", "max_tokens",
                  "enable_thinking"}
# Global technical tuning knobs (config.apply_profile_defaults).
DEFAULTS_ONLY_KEYS = set(config._PROFILE_DEFAULTS_MAP.values())

LLM_KEYS = {"provider", "model", "chat_path", "max_tokens", "timeout_seconds", "enable_thinking"}
VISIT_SUMMARY_KEYS = LLM_KEYS | {
    "enabled", "parallel_limit", "stale_minutes", "max_attempts", "poll_interval_seconds",
    "max_age_hours", "prompt",
}
REPORTS_KEYS = LLM_KEYS | {
    "enabled", "timezone", "max_attempts", "max_delay_minutes", "max_input_lines",
    "poll_interval_seconds", "stale_minutes", "wait_for_hourly_minutes",
    "hourly_summaries", "hourly_settle_minutes", "hourly_backfill_hours", "hourly_max_wait_minutes",
    "hourly_max_tokens", "hourly_max_input_lines", "hourly_batch_size",
}
SCHEDULE_KEYS = {"name", "start", "end", "send_at", "title", "per_camera", "cameras", "send_when_empty"}
TOP_LEVEL_KEYS = {"defaults", "object_types", "visit_summary", "reports"}

TELEGRAM_MODES = {"none", "image", "video", "all"}
PROVIDERS = {"llama_proxy", "openai", "anthropic"}
BOOL_KEYS = {
    "ai_events_stage_enabled", "store_event_images", "store_video_events", "store_video_alerts",
    "enabled", "per_camera", "send_when_empty", "enable_thinking", "hourly_summaries",
    "frigate_health_check",
}
STRING_KEYS = {"event_prompt", "alert_prompt", "report_prompt", "report_hourly_prompt", "prompt", "chat_path", "model", "timezone", "title"}
# Numbers that may also be null (= no limit).
NULLABLE_NUMBER_KEYS = {"max_age_hours", "video_max_age_hours", "ai_stage_max_age_hours"}
NUMBER_KEYS = (
    {
        "min_event_duration_seconds", "video_pre_padding_seconds", "video_post_padding_seconds",
        "ai_image_max_dimension", "timeout_seconds", "max_tokens", "parallel_limit", "stale_minutes",
        "max_attempts", "poll_interval_seconds", "max_delay_minutes", "max_input_lines",
        "wait_for_hourly_minutes", "hourly_settle_minutes", "hourly_backfill_hours",
        "hourly_max_wait_minutes", "hourly_max_tokens", "hourly_max_input_lines", "hourly_batch_size",
    }
    | DEFAULTS_ONLY_KEYS
) - NULLABLE_NUMBER_KEYS - BOOL_KEYS


class ProfileError(Exception):
    """profiles.yaml can't be used at all (unreadable, invalid YAML, or wrong top-level shape)."""


# ---- YAML syntax errors ----

_KEY_LINE = re.compile(r"^(\s*)(?:-\s+)?[A-Za-z_][\w-]*:(\s|$)")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _syntax_hint(lines: list[str], line_no: int) -> str | None:
    """A one-line explanation for the most common cause (indentation), or None."""
    if not 0 <= line_no < len(lines):
        return None
    line = lines[line_no]
    if "\t" in line[: len(line) - len(line.lstrip())]:
        return "this line is indented with a TAB -- YAML only allows spaces."
    for prev in reversed(lines[:line_no]):
        if not prev.strip() or prev.lstrip().startswith("#"):
            continue
        match = _KEY_LINE.match(prev)
        if not match:
            continue
        here, there = _indent(line), len(match.group(1))
        if here != there and abs(here - there) < 2:
            key = prev.strip().split(":")[0]
            return (
                f"this line is indented {here} space(s) but the key above it ({key!r}) is indented "
                f"{there} -- keys in the same block must start at exactly the same column."
            )
        break
    return "this is almost always an indentation mistake -- check this line and the one above it line up."


def _format_yaml_error(exc: yaml.YAMLError, text: str, source: str) -> str:
    mark = getattr(exc, "problem_mark", None)
    if mark is None:
        return f"{source}: invalid YAML: {exc}"
    lines = text.splitlines()
    problem = getattr(exc, "problem", None) or "invalid YAML"
    out = [f"{source}: invalid YAML at line {mark.line + 1}, column {mark.column + 1}: {problem}"]
    context = getattr(exc, "context", None)
    context_mark = getattr(exc, "context_mark", None)
    if context and context_mark is not None:
        out.append(f"  ({context}, which starts at line {context_mark.line + 1})")
    for n in range(max(0, mark.line - 3), min(len(lines), mark.line + 2)):
        out.append(f"  {'>' if n == mark.line else ' '} {n + 1:4d} | {lines[n]}")
        if n == mark.line:
            out.append(f"         | {' ' * mark.column}^")
    hint = _syntax_hint(lines, mark.line)
    if hint:
        out.append(f"  Hint: {hint}")
    return "\n".join(out)


# ---- Semantic validation ----

def _line_map(text: str) -> dict[tuple, int]:
    """Maps a path tuple (keys and list indexes) to the 1-based line it starts on."""
    lines: dict[tuple, int] = {}

    def walk(node, path, seen):
        if id(node) in seen:  # aliases (*vehicle_profile) point at the anchored node -- visit once
            return
        seen = seen | {id(node)}
        if isinstance(node, yaml.MappingNode):
            for key_node, value_node in node.value:
                child = path + (key_node.value,)
                lines.setdefault(child, key_node.start_mark.line + 1)
                walk(value_node, child, seen)
        elif isinstance(node, yaml.SequenceNode):
            for i, item in enumerate(node.value):
                lines.setdefault(path + (i,), item.start_mark.line + 1)
                walk(item, path + (i,), seen)

    try:
        root = yaml.compose(text)
    except yaml.YAMLError:
        return lines
    if root is not None:
        walk(root, (), frozenset())
    return lines


def _path_str(path: tuple) -> str:
    out = ""
    for part in path:
        out += f"[{part}]" if isinstance(part, int) else (f".{part}" if out else str(part))
    return out


class _Checker:
    def __init__(self, line_map: dict[tuple, int]):
        self.lines = line_map
        self.errors: list[dict] = []
        self.warnings: list[dict] = []

    def _add(self, bucket, path, message):
        bucket.append({"line": self.lines.get(path), "path": _path_str(path), "message": message})

    def error(self, path, message):
        self._add(self.errors, path, message)

    def warn(self, path, message):
        self._add(self.warnings, path, message)

    def mapping(self, value, path) -> dict | None:
        if value is None:
            return {}
        if not isinstance(value, dict):
            self.error(path, f"must be a mapping of key: value pairs, got {type(value).__name__}")
            return None
        return value

    def unknown_keys(self, section: dict, allowed: set, path: tuple, where: str, misplaced: dict | None = None):
        for key in section:
            if key in allowed:
                continue
            if misplaced and key in misplaced:
                self.warn(path + (key,), f"{key!r} has no effect here -- {misplaced[key]}")
            else:
                close = _closest(str(key), allowed)
                suggestion = f" (did you mean {close!r}?)" if close else ""
                self.warn(path + (key,), f"unknown key {key!r} in {where} -- it is ignored{suggestion}")

    def values(self, section: dict, path: tuple):
        for key, value in section.items():
            p = path + (key,)
            if key in BOOL_KEYS and not isinstance(value, bool):
                self.error(p, f"must be true or false, got {value!r}"
                           + (" (quoted -- remove the quotes)" if isinstance(value, str) else ""))
            elif key in NUMBER_KEYS and (isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0):
                self.error(p, f"must be a number >= 0, got {value!r}")
            elif key in NULLABLE_NUMBER_KEYS and value is not None and (
                isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0
            ):
                self.error(p, f"must be a number >= 0 or null, got {value!r}")
            elif key in STRING_KEYS and not (isinstance(value, str) and value.strip()):
                self.error(p, f"must be a non-empty text value, got {value!r}")
            elif key in ("telegram_events_mode", "telegram_alerts_mode") and value not in TELEGRAM_MODES:
                self.error(p, f"must be one of {sorted(TELEGRAM_MODES)}, got {value!r}")
            elif key == "provider" and value not in PROVIDERS:
                self.error(p, f"must be one of {sorted(PROVIDERS)}, got {value!r}")
            elif key == "report_schedules":
                self.schedules(value, p)

    def schedules(self, value, path):
        if value is None:
            return
        if not isinstance(value, list):
            self.error(path, "must be a list of schedules (each line starting with '- name: ...'), "
                             f"got {type(value).__name__}")
            return
        names: set[str] = set()
        for i, item in enumerate(value):
            p = path + (i,)
            if not isinstance(item, dict):
                self.error(p, f"each schedule must be a mapping with name/start/end/send_at, got {item!r}")
                continue
            for key in ("name", "start", "end", "send_at"):
                if item.get(key) in (None, ""):
                    self.error(p, f"schedule is missing required {key!r} -- it will be ignored")
            for key in ("start", "end", "send_at"):
                if item.get(key) not in (None, "") and not _valid_hhmm(item[key]):
                    self.error(p + (key,), f"{item[key]!r} is not a valid HH:MM time (use quotes, e.g. \"07:30\")")
            name = str(item.get("name") or "").strip()
            if name and name in names:
                self.error(p + ("name",), f"duplicate schedule name {name!r} -- only the first is used")
            names.add(name)
            self.unknown_keys(item, SCHEDULE_KEYS, p, "a report schedule")
            self.values({k: v for k, v in item.items() if k in BOOL_KEYS | {"title"}}, p)
            if "cameras" in item and item["cameras"] is not None and not isinstance(item["cameras"], list):
                self.error(p + ("cameras",), "must be a list, e.g. [driveway, backyard]")
        if len(value) > config.REPORT_MAX_SCHEDULES:
            self.warn(path, f"{len(value)} schedules -- only the first {config.REPORT_MAX_SCHEDULES} are used")


def _valid_hhmm(value) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):  # YAML 1.1 reads unquoted 21:00 as 1260 -- accepted at runtime
        return 0 <= value < 24 * 60
    match = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", str(value))
    return bool(match) and int(match.group(1)) < 24 and int(match.group(2)) < 60


def _closest(key: str, allowed: set) -> str | None:
    import difflib
    matches = difflib.get_close_matches(key, sorted(allowed), n=1, cutoff=0.75)
    return matches[0] if matches else None


def validate(profile, line_map: dict[tuple, int] | None = None) -> tuple[list[dict], list[dict]]:
    """Checks an already-parsed profile. Returns (errors, warnings), each a list of
    {line, path, message} dicts (line is None when unknown)."""
    c = _Checker(line_map or {})
    if profile is None:
        c.warn((), "profiles.yaml is empty -- every setting uses its built-in default and no "
                   "object type gets AI analysis")
        return c.errors, c.warnings
    if not isinstance(profile, dict):
        c.error((), f"the top level must be a mapping (defaults:, object_types:, ...), got {type(profile).__name__}")
        return c.errors, c.warnings

    c.unknown_keys(profile, TOP_LEVEL_KEYS, (), "the top level", misplaced={
        k: "it belongs under defaults: or object_types.<label>:" for k in PER_TYPE_KEYS | DEFAULTS_ONLY_KEYS
    })

    defaults = c.mapping(profile.get("defaults"), ("defaults",))
    if defaults is not None:
        c.unknown_keys(defaults, PER_TYPE_KEYS | DEFAULTS_ONLY_KEYS, ("defaults",), "defaults:", misplaced={
            k: "set it on each object_types.<label>: entry instead" for k in TYPE_ONLY_KEYS
        })
        c.values(defaults, ("defaults",))

    types = c.mapping(profile.get("object_types"), ("object_types",))
    if types is not None:
        if not types:
            c.warn(("object_types",), "no object types configured -- the AI stage has nothing to analyze")
        for label, entry in types.items():
            path = ("object_types", label)
            entry = c.mapping(entry, path)
            if entry is None:
                continue
            c.unknown_keys(entry, PER_TYPE_KEYS | TYPE_ONLY_KEYS, path, f"object_types.{label}:", misplaced={
                k: "global tuning knobs only work under defaults:" for k in DEFAULTS_ONLY_KEYS
            })
            c.values(entry, path)
            ai_on = entry.get("ai_events_stage_enabled", (defaults or {}).get("ai_events_stage_enabled", config.AI_EVENTS_STAGE_ENABLED))
            if ai_on is True:
                if not entry.get("event_prompt"):
                    c.error(path, f"AI analysis is enabled for {label!r} but it has no event_prompt -- every analysis will fail")
                if entry.get("provider", "llama_proxy") == "llama_proxy" and not entry.get("chat_path"):
                    c.error(path, f"{label!r} uses provider llama_proxy but has no chat_path -- every analysis will fail")

    for section, allowed in (("visit_summary", VISIT_SUMMARY_KEYS), ("reports", REPORTS_KEYS)):
        block = c.mapping(profile.get(section), (section,))
        if block is None:
            continue
        c.unknown_keys(block, allowed, (section,), f"{section}:")
        c.values(block, (section,))
        if block.get("enabled") is True and block.get("provider", "llama_proxy") == "llama_proxy" and not block.get("chat_path"):
            c.error((section,), f"{section} is enabled with provider llama_proxy but has no chat_path")

    reports = profile.get("reports")
    if isinstance(reports, dict):
        tz = reports.get("timezone")
        if isinstance(tz, str) and tz.strip():
            try:
                ZoneInfo(tz)
            except Exception:
                c.error(("reports", "timezone"), f"unknown timezone {tz!r} -- use an IANA name like "
                                                 "Europe/Berlin; reports fall back to UTC")
        elif reports.get("enabled") is True and not os.environ.get("TZ"):
            c.warn(("reports",), "no reports.timezone set (and no $TZ) -- schedule times are read as UTC")

    _check_timeouts_vs_stale(c, profile, defaults or {}, types or {})

    by_line = lambda issue: issue["line"] or 0  # noqa: E731
    return sorted(c.errors, key=by_line), sorted(c.warnings, key=by_line)


def _num(value, fallback):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else fallback


def _check_timeouts_vs_stale(c: _Checker, profile: dict, defaults: dict, types: dict) -> None:
    """A claimed row still 'processing' after stale_minutes is assumed crashed and handed out
    again -- so a model call allowed to run longer than that (a slow local model, timeout_seconds
    raised to several minutes) gets the same row processed twice, in parallel. Warn when the
    timeout doesn't fit inside the stale window."""
    def check(path, timeout, stale_minutes, stale_where):
        if timeout >= stale_minutes * 60:
            c.warn(path, (
                f"timeout_seconds {timeout:g} is not below the stale window ({stale_minutes:g} min = "
                f"{stale_minutes * 60:g}s, {stale_where}) -- a call still running at that point is "
                f"treated as crashed and the same row is processed again. Set {stale_where} to at "
                f"least {int(timeout // 60) + 2}."
            ))

    ai_stale = _num(defaults.get("ai_stage_stale_minutes"), config.AI_STAGE_STALE_MINUTES)
    ai_timeout = _num(defaults.get("ai_stage_default_timeout_seconds"), config.AI_STAGE_DEFAULT_TIMEOUT_SECONDS)
    for label, entry in types.items():
        if isinstance(entry, dict):
            timeout = _num(entry.get("timeout_seconds"), ai_timeout)
            path = ("object_types", label, "timeout_seconds") if "timeout_seconds" in entry else ("object_types", label)
            check(path, timeout, ai_stale, "defaults.ai_stage_stale_minutes")

    # A video row stays 'processing' while its whole claimed batch is worked through one at a time:
    # up to video_parallel_limit downloads (plus a Telegram upload each) before the last one ends.
    v_limit = _num(defaults.get("video_parallel_limit"), config.VIDEO_PARALLEL_LIMIT)
    v_timeout = _num(defaults.get("video_download_timeout_seconds"), config.VIDEO_DOWNLOAD_TIMEOUT_SECONDS)
    stale = _num(defaults.get("stale_minutes"), config.STALE_MINUTES)
    if v_limit * v_timeout >= stale * 60:
        where = "video_download_timeout_seconds" if "video_download_timeout_seconds" in defaults else (
            "video_parallel_limit" if "video_parallel_limit" in defaults else None)
        c.warn(("defaults", where) if where else ("defaults",), (
            f"video_parallel_limit {v_limit:g} x video_download_timeout_seconds {v_timeout:g} = "
            f"{v_limit * v_timeout:g}s is not below stale_minutes ({stale:g} min = {stale * 60:g}s) -- "
            f"a batch of slow clip downloads is treated as crashed and requested from Frigate again. "
            f"Lower one of them or raise stale_minutes."
        ))

    vs = profile.get("visit_summary")
    if isinstance(vs, dict) and vs.get("enabled") is True:
        check(("visit_summary", "timeout_seconds") if "timeout_seconds" in vs else ("visit_summary",),
              _num(vs.get("timeout_seconds"), ai_timeout),
              _num(vs.get("stale_minutes"), ai_stale), "visit_summary.stale_minutes")

    rp = profile.get("reports")
    if isinstance(rp, dict) and rp.get("enabled") is True:
        check(("reports", "timeout_seconds") if "timeout_seconds" in rp else ("reports",),
              _num(rp.get("timeout_seconds"), ai_timeout),
              _num(rp.get("stale_minutes"), 15), "reports.stale_minutes")


def validate_text(text: str, source: str = "profiles.yaml") -> dict:
    """Parses and validates profile text without raising. Used by the admin endpoint and the CLI."""
    try:
        profile = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        return {
            "ok": False,
            "profile": None,
            "errors": [{
                "line": mark.line + 1 if mark else None,
                "path": "",
                "syntax": True,
                "message": _format_yaml_error(exc, text, source),
            }],
            "warnings": [],
        }
    errors, warnings = validate(profile, _line_map(text))
    return {"ok": not errors, "profile": profile, "errors": errors, "warnings": warnings}


def validate_file(path: str) -> dict:
    try:
        with open(path) as f:
            text = f.read()
    except OSError as exc:
        return {"ok": False, "profile": None, "warnings": [],
                "errors": [{"line": None, "path": "", "message": f"cannot read {path}: {exc.strerror or exc}"}]}
    return validate_text(text, source=path)


def format_issue(issue: dict) -> str:
    if issue.get("syntax"):  # already a complete, multi-line message with file/line/column
        return issue["message"]
    where = f"line {issue['line']}" if issue.get("line") else ""
    if issue.get("path"):
        where = f"{where} ({issue['path']})" if where else issue["path"]
    return f"{where}: {issue['message']}" if where else issue["message"]


def load_profile(path: str) -> dict:
    """Startup loader: returns the parsed profile, logging every semantic problem; raises
    ProfileError (with a readable, multi-line message) only when the file can't be used at all."""
    result = validate_file(path)
    profile = result["profile"]
    if profile is None and result["errors"]:
        raise ProfileError("\n".join(e["message"] for e in result["errors"]))
    if profile is not None and not isinstance(profile, dict):
        raise ProfileError(f"{path}: " + result["errors"][0]["message"])
    for issue in result["errors"]:
        logger.error("profiles.yaml problem: %s", format_issue(issue))
    for issue in result["warnings"]:
        logger.warning("profiles.yaml: %s", format_issue(issue))
    if not result["errors"] and not result["warnings"]:
        logger.info("profiles.yaml (%s) validated: no problems found", path)
    return profile or {}


def main(argv: list[str]) -> int:
    path = argv[1] if len(argv) > 1 else config.AI_STAGE_PROFILE_PATH
    result = validate_file(path)
    for issue in result["errors"]:
        print(f"ERROR   {format_issue(issue)}")
    for issue in result["warnings"]:
        print(f"WARNING {format_issue(issue)}")
    if result["ok"]:
        print(f"OK: {path} is valid" + (f" ({len(result['warnings'])} warning(s))" if result["warnings"] else ""))
    else:
        print(f"FAILED: {path} has {len(result['errors'])} error(s)")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
