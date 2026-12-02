#!/usr/bin/env python3
"""Dual-platform (AGY / Claude Code) context offload guard hook.

Pure Python 3 stdlib, designed for <15ms normal execution and strict fail-open
safety. Separates AGY and Claude Code hook JSON schemas cleanly without mixing
fields, and tracks per-session offload progress in ~/.cache/agy-guard/sessions.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shlex
import sys
import tempfile
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

GUARD_VERSION = "2.3.1"
POLICY_VERSION = "2.3.1-p0"
SCHEMA_VERSION = "1.0.0"
FUNNEL_SCHEMA_VERSION = 2
DEFAULT_FUNNEL_MAX_BYTES = 5 * 1024 * 1024

VALID_DECISION_ACTIONS = ("none", "nudge", "would_deny", "deny")
VALID_DECISION_REASONS = frozenset({
    "heavy_intent_prompt",
    "below_threshold",
    "sliced_within_budget",
    "large_file_budget_reached",
    "unknown_width",
    "bridge_in_progress",
    "override_local_only",
    "whitelisted",
})
VALID_STOP_AUDIT_RESULTS = (
    "collected",
    "pack_or_relay_uncollected",
    "not_applicable",
)

VALID_PLATFORMS = ("agy", "claude")
VALID_EVENTS = (
    "SessionStart",
    "PreInvocation",
    "PreToolUse",
    "PostToolUse",
    "UserPromptSubmit",
    "Stop",
)
VALID_MODES = ("shadow", "enforce", "off")

EXEMPT_ENV_VARS = (
    "AGY_DISABLE_BRIDGE_GUARD_HOOK",
    "AGYD_INTERNAL_CALL",
    "AGY_CICD_WATCHDOG_ACTIVE",
)

READ_TOOLS = frozenset({
    "read_file",
    "Read",
    "mcp_agy-fast_fast_read_slices",
    "fast_read_slices",
    "view_file",
})
CMD_TOOLS = frozenset({"run_command", "Bash", "bash"})

WIDE_READ_THRESHOLD = 220
LARGE_FILE_LINE_THRESHOLD = 300
LARGE_FILE_SCAN_CAP = 305
LARGE_FILE_COUNT_LIMIT = 3

SESSION_TTL_SECONDS = 86400
MAX_SESSION_FILES = 500
MAX_SESSION_BYTES = 64 * 1024
ENV_CACHE_TTL_SECONDS = 120
MAX_SEEN_TOOL_IDS = 64

VALID_BRIDGE_STATUSES = ("idle", "in_progress", "collected")

WHITELIST_SEGMENTS = (
    "/.gemini/",
    "/skills/",
    "/artifacts/",
    "/brain/",
    "/03_ARCHIVE/",
    "/02_OUTBOX/",
)
WHITELIST_TELEMETRY_FILENAMES = frozenset({
    "guard_funnel.jsonl",
    "offload_events.jsonl",
    "latest_report.md",
    "latest_report.json",
    "x_publish_draft.md",
    "baseline_before_bridge.json",
})
ARCHIVE_RESULT_RE = re.compile(r"(?:^|/)03_ARCHIVE/.*\.result\.md$")

WORKER_BRIEF_RE = re.compile(r"^\s*你是[^\n]{0,160}(?:Swarm|swarm)")
OVERRIDE_RE = re.compile(
    r"(?:local-only|(?:不走|不用|禁用)\s*bridge)",
    re.IGNORECASE,
)
HEAVY_INTENT_RE = re.compile(
    r"(?:"
    r"全库梳理|全库|架构摸底|全仓|"
    r"盲审|深度调研|"
    r"大量日志|日志分析|"
    r"长\s*rfc|rfc\s*起草|"
    r"读\s*3\s*个以上大文件|3\s*个以上[^\n]{0,12}大文件|>=\s*3[^\n]{0,12}大文件|读多个大文件|"
    r"(?<![A-Za-z])(?:repo-wide|codebase\s+overview|blind\s*audit|blind\s*review|"
    r"deep\s*research|csv|log\s+analysis|draft\s*rfc|canvas|"
    r"multiple\s+large\s+files|read\s+3\+)(?![A-Za-z])"
    r")",
    re.IGNORECASE,
)
NEGATION_PREFIX_RE = re.compile(
    r"(?:不要|无需|不用|不必|别|禁止|跳过|免于|不做|不进行|不跑|"
    r"no|not|without|skip|avoid|don't|do\s+not)"
    r"\s*(?:做|跑|进行|执行|do|run|use)?\s*$",
    re.IGNORECASE,
)
USER_REQUEST_RE = re.compile(
    r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>",
    re.DOTALL | re.IGNORECASE,
)
CONTEXT_SUMMARY_RE = re.compile(
    r"<CONTEXT_SUMMARY>.*?</CONTEXT_SUMMARY>",
    re.DOTALL | re.IGNORECASE,
)

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_HOST_PATH_PREFIXES = r"(?:/home|/public|/tmp|/Users|/root|/var|/opt|/mnt|/run/user)"
_HOST_PATH_RE = re.compile(
    rf"(?:{_HOST_PATH_PREFIXES}|~)(?:/[^\s\"'`<>|;,)\]]*)+/?|{_HOST_PATH_PREFIXES}/?"
)
_DEVTOOLS_WS_RE = re.compile(r"^/devtools/browser/[A-Za-z0-9._-]+$")


def _utc_now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _local_today_str() -> str:
    return time.strftime("%Y-%m-%d", time.localtime())


def _sanitize_text(text: str) -> str:
    if not text:
        return ""
    cleaned = _EMAIL_RE.sub("[REDACTED_EMAIL]", str(text))
    cleaned = _HOST_PATH_RE.sub("[REDACTED_PATH]", cleaned)
    return cleaned


def _home_dir() -> str:
    return os.path.expanduser("~")


def _cache_root() -> str:
    return os.path.join(_home_dir(), ".cache", "agy-guard")


def _sessions_dir() -> str:
    return os.path.join(_cache_root(), "sessions")


def _error_log_path() -> str:
    return os.path.join(_cache_root(), "guard_errors.log")


def _extract_payload_cwd(payload: Optional[Dict[str, Any]]) -> str:
    cwd = ""
    if isinstance(payload, dict):
        cwd = str(payload.get("cwd") or "").strip()
        if not cwd:
            ws = payload.get("workspacePaths")
            if isinstance(ws, list) and ws:
                cwd = str(ws[0] or "").strip()
    if not cwd:
        try:
            cwd = os.getcwd()
        except OSError:
            cwd = "/"
    try:
        return os.path.realpath(os.path.expanduser(cwd))
    except OSError:
        return cwd


def _workspace_hash(payload: Optional[Dict[str, Any]] = None) -> str:
    real_cwd = _extract_payload_cwd(payload)
    return hashlib.sha256(
        real_cwd.encode("utf-8", errors="ignore")
    ).hexdigest()[:12]


def _env_cache_path(cwd: str = "") -> str:
    base = cwd.strip() if isinstance(cwd, str) else ""
    if not base:
        try:
            base = os.getcwd()
        except OSError:
            base = "/"
    try:
        real_cwd = os.path.realpath(os.path.expanduser(base))
    except OSError:
        real_cwd = base
    ws_hash = hashlib.sha256(
        real_cwd.encode("utf-8", errors="ignore")
    ).hexdigest()[:12]
    return os.path.join(_cache_root(), f"env_{ws_hash}.json")


def _resolve_bridge_root() -> str:
    canonical = os.environ.get("AGY_GEMINI_BRIDGE_ROOT", "").strip()
    alias = os.environ.get("AGY_BRIDGE_ROOT", "").strip()
    raw = (
        canonical
        or alias
        or os.path.join(
            _home_dir(), ".local", "share", "agy-gemini-bridge", "bridge_work"
        )
    )
    return os.path.abspath(os.path.expanduser(raw))


def _resolve_telemetry_dir() -> str:
    env_dir = os.environ.get("AGY_BRIDGE_TELEMETRY_DIR", "").strip()
    if env_dir:
        return os.path.abspath(os.path.expanduser(env_dir))
    return os.path.join(os.path.dirname(_resolve_bridge_root()), "telemetry")


def _telemetry_file_path() -> str:
    return os.path.join(_resolve_telemetry_dir(), "guard_funnel.jsonl")


def _log_guard_error(platform: str, event: str, exc: BaseException) -> None:
    try:
        cache_dir = _cache_root()
        os.makedirs(cache_dir, mode=0o700, exist_ok=True)
        line = (
            f"{_utc_now_iso()} [{platform}:{event}] "
            f"{type(exc).__name__}: {_sanitize_text(str(exc))[:300]}\n"
        )
        with open(_error_log_path(), "a", encoding="utf-8") as fh:
            fh.write(line)
    except Exception:
        pass


def _allow_response(platform: str, event: Optional[str]) -> Dict[str, Any]:
    if event == "PreToolUse":
        if platform == "claude":
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "allow",
                }
            }
        return {"decision": "allow"}
    return {}


def _deny_response(platform: str, reason: str) -> Dict[str, Any]:
    if platform == "claude":
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        }
    return {"decision": "deny", "reason": reason}


def _prompt_nudge_response(platform: str, message: str) -> Dict[str, Any]:
    if platform == "claude":
        return {
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": message,
            }
        }
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": message,
                }
            }
        ]
    }


def _resolve_mode() -> str:
    env_mode = os.environ.get("AGY_BRIDGE_GUARD_MODE", "").strip().lower()
    if env_mode in VALID_MODES:
        return env_mode
    cfg_path = os.path.join(
        _home_dir(), ".config", "agy-gemini-bridge", "guard.json"
    )
    try:
        if os.path.isfile(cfg_path):
            with open(cfg_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                cfg_mode = str(data.get("mode", "")).strip().lower()
                if cfg_mode in VALID_MODES:
                    return cfg_mode
    except Exception:
        pass
    return "shadow"


def _is_exempt() -> bool:
    for name in EXEMPT_ENV_VARS:
        if os.environ.get(name) == "1":
            return True
    return False


def _ensure_secure_dir(path: str) -> None:
    os.makedirs(path, mode=0o700, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _opportunistic_cleanup(now: float) -> None:
    cache_dir = _cache_root()
    if os.path.isdir(cache_dir):
        try:
            with os.scandir(cache_dir) as it:
                for entry in it:
                    name = entry.name
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if name.startswith(".tmp_env_") and now - st.st_mtime > 60:
                        try:
                            os.unlink(entry.path)
                        except OSError:
                            pass
                        continue
                    if (
                        name.startswith("env_")
                        and name.endswith(".json")
                        and now - st.st_mtime > ENV_CACHE_TTL_SECONDS
                    ):
                        try:
                            os.unlink(entry.path)
                        except OSError:
                            pass
        except OSError:
            pass

    sess_dir = _sessions_dir()
    if not os.path.isdir(sess_dir):
        return

    live_json: List[Tuple[float, str]] = []
    try:
        with os.scandir(sess_dir) as it:
            for entry in it:
                name = entry.name
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if name.startswith(".tmp_") and now - st.st_mtime > 60:
                    try:
                        os.unlink(entry.path)
                    except OSError:
                        pass
                    continue
                if now - st.st_mtime > SESSION_TTL_SECONDS:
                    if name.endswith(".json") or name.endswith(".lock"):
                        try:
                            os.unlink(entry.path)
                        except OSError:
                            pass
                    continue
                if name.endswith(".json") and not name.startswith("."):
                    live_json.append((st.st_mtime, entry.path))
    except OSError:
        return

    if len(live_json) > MAX_SESSION_FILES:
        live_json.sort(key=lambda item: item[0])
        excess = len(live_json) - MAX_SESSION_FILES
        for _, path in live_json[:excess]:
            try:
                os.unlink(path)
            except OSError:
                pass
            lock_path = os.path.join(
                os.path.dirname(path), f".{os.path.basename(path)}.lock"
            )
            try:
                os.unlink(lock_path)
            except OSError:
                pass


def _session_key_filename(platform: str, payload: Dict[str, Any]) -> str:
    conv_id = str(
        os.environ.get("AGY_GUARD_ROOT_SESSION")
        or payload.get("conversationId")
        or payload.get("session_id")
        or "default"
    ).strip()
    if not conv_id:
        conv_id = "default"

    real_cwd = _extract_payload_cwd(payload)
    root_hash = hashlib.sha256(
        real_cwd.encode("utf-8", errors="ignore")
    ).hexdigest()[:12]
    raw_key = f"{platform}:{conv_id}:{root_hash}"
    key_digest = hashlib.sha256(
        raw_key.encode("utf-8", errors="ignore")
    ).hexdigest()[:12]
    safe_conv = re.sub(r"[^A-Za-z0-9_-]+", "_", conv_id).strip("_")[:32] or "default"
    return f"{platform}_{safe_conv}_{root_hash}_{key_digest}.json"


def _default_state(platform: str) -> Dict[str, Any]:
    return {
        "version": 2,
        "platform": platform,
        "updated_at": time.time(),
        "large_files": [],
        "large_file_ids": [],
        "nudged_tasks": [],
        "override_local_only": False,
        "bridge_status": "idle",
        "episode_id": 1,
        "last_collected_at": None,
        "last_decision_id": None,
        "pending_collect_audit": False,
        "seen_tool_ids": [],
    }


def _normalize_state(raw: Any, platform: str) -> Dict[str, Any]:
    state = _default_state(platform)
    if not isinstance(raw, dict):
        return state
    if isinstance(raw.get("large_files"), list):
        state["large_files"] = [str(x) for x in raw["large_files"] if isinstance(x, str)]
    if isinstance(raw.get("large_file_ids"), list):
        state["large_file_ids"] = [
            str(x) for x in raw["large_file_ids"] if isinstance(x, str)
        ]
    if isinstance(raw.get("nudged_tasks"), list):
        state["nudged_tasks"] = [str(x) for x in raw["nudged_tasks"] if isinstance(x, str)]
    state["override_local_only"] = bool(raw.get("override_local_only", False))

    raw_status = raw.get("bridge_status")
    if isinstance(raw_status, str) and raw_status in VALID_BRIDGE_STATUSES:
        state["bridge_status"] = raw_status
    elif raw.get("bridge_in_progress"):
        state["bridge_status"] = "in_progress"
    else:
        state["bridge_status"] = "idle"

    ep = _to_int(raw.get("episode_id"))
    if ep is not None and ep >= 1:
        state["episode_id"] = ep
    elif ep == 0 and state["bridge_status"] == "in_progress":
        state["episode_id"] = 0
    else:
        state["episode_id"] = 1

    lca = raw.get("last_collected_at")
    if isinstance(lca, (int, float)) and not isinstance(lca, bool):
        state["last_collected_at"] = float(lca)

    ldi = raw.get("last_decision_id")
    if isinstance(ldi, str) and ldi.strip():
        state["last_decision_id"] = ldi.strip()

    state["pending_collect_audit"] = bool(raw.get("pending_collect_audit", False))

    if isinstance(raw.get("seen_tool_ids"), list):
        state["seen_tool_ids"] = [
            str(x) for x in raw["seen_tool_ids"] if isinstance(x, str)
        ][-MAX_SEEN_TOOL_IDS:]
    return state


def _fit_state_size(state: Dict[str, Any]) -> bytes:
    state["updated_at"] = time.time()
    if len(state.get("seen_tool_ids", [])) > MAX_SEEN_TOOL_IDS:
        state["seen_tool_ids"] = state["seen_tool_ids"][-MAX_SEEN_TOOL_IDS:]
    encoded = json.dumps(
        state, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    if len(encoded) <= MAX_SESSION_BYTES:
        return encoded

    state["nudged_tasks"] = list(state.get("nudged_tasks", []))[-20:]
    state["seen_tool_ids"] = list(state.get("seen_tool_ids", []))[-16:]
    large = list(state.get("large_files", []))
    large_ids = list(state.get("large_file_ids", []))
    while len(encoded) > MAX_SESSION_BYTES and len(large) > 3:
        large = large[len(large) // 2 :]
        large_ids = large_ids[len(large_ids) // 2 :]
        state["large_files"] = large
        state["large_file_ids"] = large_ids
        encoded = json.dumps(
            state, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
    if len(encoded) > MAX_SESSION_BYTES:
        state["large_files"] = large[-3:]
        state["large_file_ids"] = large_ids[-3:]
        state["nudged_tasks"] = state["nudged_tasks"][-5:]
        state["seen_tool_ids"] = state["seen_tool_ids"][-8:]
        encoded = json.dumps(
            state, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
    return encoded


def _with_session_state(
    platform: str,
    payload: Dict[str, Any],
    callback: Callable[[Dict[str, Any]], Tuple[Any, bool]],
) -> Any:
    cache_dir = _cache_root()
    sess_dir = _sessions_dir()
    _ensure_secure_dir(cache_dir)
    _ensure_secure_dir(sess_dir)

    filename = _session_key_filename(platform, payload)
    state_path = os.path.join(sess_dir, filename)
    lock_path = os.path.join(sess_dir, f".{filename}.lock")

    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            os.chmod(lock_path, 0o600)
        except OSError:
            pass
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        try:
            raw_state: Any = None
            if os.path.isfile(state_path):
                try:
                    with open(state_path, "r", encoding="utf-8") as fh:
                        raw_state = json.load(fh)
                except Exception:
                    raw_state = None

            state = _normalize_state(raw_state, platform)
            result, modified = callback(state)

            if modified:
                encoded = _fit_state_size(state)
                tmp_path = os.path.join(
                    sess_dir, f".tmp_{os.getpid()}_{os.urandom(6).hex()}"
                )
                tmp_fd = os.open(
                    tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
                )
                try:
                    try:
                        os.chmod(tmp_path, 0o600)
                    except OSError:
                        pass
                    view = memoryview(encoded)
                    written = 0
                    while written < len(encoded):
                        written += os.write(tmp_fd, view[written:])
                    os.fsync(tmp_fd)
                finally:
                    os.close(tmp_fd)
                os.replace(tmp_path, state_path)
            return result
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        os.close(lock_fd)


def _peek_session_episode_id(
    platform: str, payload: Dict[str, Any]
) -> Optional[int]:
    sess_dir = _sessions_dir()
    state_path = os.path.join(sess_dir, _session_key_filename(platform, payload))
    if not os.path.isfile(state_path):
        return None
    try:
        with open(state_path, "r", encoding="utf-8") as fh:
            raw_state = json.load(fh)
        state = _normalize_state(raw_state, platform)
        return int(state["episode_id"])
    except Exception:
        return None


def _is_truthy_flag(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return val == 1
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on")
    return False


def _is_synthetic(payload: Optional[Dict[str, Any]] = None) -> bool:
    if _is_truthy_flag(os.environ.get("AGY_BRIDGE_SYNTHETIC", "")):
        return True
    if isinstance(payload, dict) and _is_truthy_flag(payload.get("synthetic")):
        return True
    return False


def _funnel_max_bytes() -> int:
    raw = os.environ.get("AGY_GUARD_FUNNEL_MAX_BYTES", "").strip()
    if raw:
        try:
            val = int(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_FUNNEL_MAX_BYTES


def _rotate_funnel_if_needed(telem_path: str, max_bytes: int) -> None:
    try:
        current_size = os.path.getsize(telem_path)
    except FileNotFoundError:
        return
    if current_size < max_bytes:
        return

    p3 = f"{telem_path}.3"
    p2 = f"{telem_path}.2"
    p1 = f"{telem_path}.1"

    if os.path.lexists(p3):
        os.unlink(p3)
    if os.path.lexists(p2):
        os.replace(p2, p3)
    if os.path.lexists(p1):
        os.replace(p1, p2)
    if os.path.lexists(telem_path):
        os.replace(telem_path, p1)


def _record_funnel_event(
    event: Dict[str, Any],
    payload: Optional[Dict[str, Any]] = None,
    *,
    platform: str = "agy",
) -> None:
    event_name = str(event.get("event") or event.get("event_type") or "unknown")
    try:
        telem_path = _telemetry_file_path()
        telem_dir = os.path.dirname(telem_path)
        os.makedirs(telem_dir, exist_ok=True)
        ts_now = _utc_now_iso()
        ws_hash = _workspace_hash(payload)
        ep_raw = event.get("episode_id")
        ep_val = int(ep_raw) if isinstance(ep_raw, int) and not isinstance(ep_raw, bool) else None
        clean_event: Dict[str, Any] = {
            "schema_version": FUNNEL_SCHEMA_VERSION,
            "event_id": str(uuid.uuid4()),
            "ts": ts_now,
            "ts_utc": ts_now,
            "date_local": _local_today_str(),
            "event": event_name,
            "workspace_hash": ws_hash,
            "episode_id": ep_val,
            "mode": str(event.get("mode") or _resolve_mode()),
            "synthetic": _is_synthetic(payload),
            "guard_version": GUARD_VERSION,
            "policy_version": POLICY_VERSION,
        }
        reserved = frozenset(clean_event.keys())
        for key, val in event.items():
            if key in reserved:
                continue
            if isinstance(val, str):
                clean_event[key] = _sanitize_text(val)
            else:
                clean_event[key] = val

        line = json.dumps(clean_event, ensure_ascii=False, separators=(",", ":")) + "\n"
        lock_path = os.path.join(telem_dir, ".guard_funnel.lock")
        max_bytes = _funnel_max_bytes()

        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                os.chmod(lock_path, 0o600)
            except OSError:
                pass
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            try:
                _rotate_funnel_if_needed(telem_path, max_bytes)
                with open(telem_path, "a", encoding="utf-8") as fh:
                    fh.write(line)
                    fh.flush()
                    os.fsync(fh.fileno())
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)
    except Exception as exc:
        _log_guard_error(str(event.get("platform") or platform), event_name, exc)


def _probe_tcp_loopback(port: int, timeout: float = 0.25) -> bool:
    import socket

    if not (1 <= port <= 65535):
        return False
    sock = None
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        return True
    except OSError:
        return False
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def _probe_devtools_active_port() -> Dict[str, Any]:
    override = os.environ.get("AGY_BRIDGE_DEVTOOLS_ACTIVE_PORT", "").strip()
    target = (
        os.path.expanduser(override)
        if override
        else os.path.join(_home_dir(), ".config", "google-chrome", "DevToolsActivePort")
    )
    if not os.path.isfile(target):
        return {"present": False, "valid": False, "reachable": False, "port": None}
    try:
        with open(target, "rb") as fh:
            raw = fh.read(4096)
        if not raw or b"\r" in raw or b"\x00" in raw:
            return {"present": True, "valid": False, "reachable": False, "port": None}
        lines = raw.decode("utf-8", errors="strict").split("\n")
        if lines and lines[-1] == "":
            lines = lines[:-1]
        if len(lines) != 2:
            return {"present": True, "valid": False, "reachable": False, "port": None}
        port_s, ws_path = lines[0], lines[1]
        if not port_s.isdigit():
            return {"present": True, "valid": False, "reachable": False, "port": None}
        port = int(port_s)
        if not (1 <= port <= 65535) or not _DEVTOOLS_WS_RE.match(ws_path):
            return {"present": True, "valid": False, "reachable": False, "port": None}
        reachable = _probe_tcp_loopback(port, timeout=0.25)
        return {"present": True, "valid": True, "reachable": reachable, "port": port}
    except Exception:
        return {"present": True, "valid": False, "reachable": False, "port": None}


def _probe_browser_harness() -> Dict[str, Any]:
    import shutil

    env_bin = os.environ.get("AGY_BRIDGE_BROWSER_HARNESS", "").strip()
    candidates = []
    if env_bin:
        candidates.append(os.path.expanduser(env_bin))
    which_bin = shutil.which("browser-harness")
    if which_bin:
        candidates.append(which_bin)
    candidates.append(
        os.path.join(
            _home_dir(), ".local", "share", "jev-ultrafast", ".venv", "bin", "browser-harness"
        )
    )
    installed = any(os.path.isfile(c) and os.access(c, os.X_OK) for c in candidates)

    running = False
    if os.path.isdir("/proc"):
        try:
            with os.scandir("/proc") as it:
                for entry in it:
                    if not entry.name.isdigit():
                        continue
                    try:
                        with open(
                            os.path.join(entry.path, "cmdline"), "rb"
                        ) as fh:
                            cmd = fh.read(512)
                        if b"browser-harness" in cmd or b"browser_harness" in cmd:
                            running = True
                            break
                    except OSError:
                        continue
        except OSError:
            pass

    ipc_present = False
    uid = os.getuid()
    for sock_dir in ("/tmp", f"/run/user/{uid}", os.path.join(_home_dir(), ".cache")):
        if not os.path.isdir(sock_dir):
            continue
        try:
            with os.scandir(sock_dir) as it:
                for entry in it:
                    lname = entry.name.lower()
                    if "browser-harness" in lname or "browser_harness" in lname:
                        ipc_present = True
                        break
            if ipc_present:
                break
        except OSError:
            continue

    return {
        "installed": installed,
        "running": running,
        "ipc_present": ipc_present,
    }


def _probe_rclone() -> bool:
    import shutil

    if shutil.which("rclone"):
        return True
    fallback = os.path.join(_home_dir(), ".local", "bin", "rclone")
    return os.path.isfile(fallback) and os.access(fallback, os.X_OK)


def _handle_session_start(
    platform: str, payload: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    now = time.time()
    cache_data = {
        "schema_version": SCHEMA_VERSION,
        "platform": platform,
        "ts_utc": _utc_now_iso(),
        "created_at": now,
        "ttl_s": ENV_CACHE_TTL_SECONDS,
        "devtools_active_port": _probe_devtools_active_port(),
        "browser_harness": _probe_browser_harness(),
        "rclone_available": _probe_rclone(),
        "local_llm_11435": _probe_tcp_loopback(11435, timeout=0.25),
    }
    cache_dir = _cache_root()
    env_path = _env_cache_path(_extract_payload_cwd(payload))
    tmp_path = ""
    try:
        _ensure_secure_dir(cache_dir)
        encoded = (
            json.dumps(cache_data, ensure_ascii=False, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        fd, tmp_path = tempfile.mkstemp(prefix=".tmp_env_", dir=cache_dir)
        try:
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            view = memoryview(encoded)
            written = 0
            while written < len(encoded):
                written += os.write(fd, view[written:])
        finally:
            os.close(fd)
        os.replace(tmp_path, env_path)
    except Exception:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return {}


def _extract_prompt_text(platform: str, payload: Dict[str, Any]) -> str:
    if platform == "claude":
        raw = (
            payload.get("prompt")
            or payload.get("user_prompt")
            or payload.get("lastUserInput")
            or ""
        )
    else:
        raw = payload.get("lastUserInput") or payload.get("prompt") or ""
    text = str(raw).strip()
    if not text:
        return ""
    user_reqs = USER_REQUEST_RE.findall(text)
    if user_reqs:
        return user_reqs[-1].strip()
    return CONTEXT_SUMMARY_RE.sub("", text).strip()


def _has_unnegated_heavy_intent(text: str) -> bool:
    for match in HEAVY_INTENT_RE.finditer(text):
        prefix = text[max(0, match.start() - 24) : match.start()]
        if NEGATION_PREFIX_RE.search(prefix):
            continue
        return True
    return False


def _is_bridge_self_debug(text: str) -> bool:
    if len(text) > 240:
        return False
    lower = text.lower()
    if "agy-gemini-bridge" not in lower and "agy_guard" not in lower:
        return False
    if re.search(r"全库|架构摸底|盲审|deep\s*research", lower):
        return False
    return True


def _handle_prompt_submit(
    platform: str, payload: Dict[str, Any], mode: str
) -> Dict[str, Any]:
    text = _extract_prompt_text(platform, payload)
    if not text:
        return {}
    if WORKER_BRIEF_RE.match(text):
        return {}
    if _is_bridge_self_debug(text):
        return {}

    if OVERRIDE_RE.search(text):
        def _mark_override(state: Dict[str, Any]) -> Tuple[int, bool]:
            ep_id = int(state.get("episode_id", 1))
            if state.get("override_local_only"):
                return ep_id, False
            state["override_local_only"] = True
            return ep_id, True

        ep_id = _with_session_state(platform, payload, _mark_override)
        _record_funnel_event(
            {
                "event": "guard_decision",
                "event_type": "guard_decision",
                "platform": platform,
                "mode": mode,
                "episode_id": ep_id,
                "decision_id": str(uuid.uuid4()),
                "candidate": True,
                "eligible": False,
                "unknown_width": False,
                "action": "none",
                "reason": "override_local_only",
            },
            payload=payload,
            platform=platform,
        )
        return {}

    if not _has_unnegated_heavy_intent(text):
        ep_id = _peek_session_episode_id(platform, payload)
        _record_funnel_event(
            {
                "event": "guard_decision",
                "event_type": "guard_decision",
                "platform": platform,
                "mode": mode,
                "episode_id": ep_id,
                "decision_id": str(uuid.uuid4()),
                "candidate": False,
                "eligible": False,
                "unknown_width": False,
                "action": "none",
                "reason": "below_threshold",
            },
            payload=payload,
            platform=platform,
        )
        return {}

    task_key = hashlib.sha256(
        text[:512].encode("utf-8", errors="ignore")
    ).hexdigest()[:16]
    decision_id = str(uuid.uuid4())

    def _maybe_nudge(state: Dict[str, Any]) -> Tuple[Tuple[str, int], bool]:
        ep_id = int(state.get("episode_id", 1))
        if state.get("override_local_only"):
            return ("override", ep_id), False
        nudged = state["nudged_tasks"]
        if task_key in nudged:
            return ("dedup", ep_id), False
        nudged.append(task_key)
        if len(nudged) > 50:
            state["nudged_tasks"] = nudged[-50:]
        state["last_decision_id"] = decision_id
        return ("nudge", ep_id), True

    outcome, ep_id = _with_session_state(platform, payload, _maybe_nudge)
    if outcome == "dedup":
        return {}
    if outcome == "override":
        _record_funnel_event(
            {
                "event": "guard_decision",
                "event_type": "guard_decision",
                "platform": platform,
                "mode": mode,
                "episode_id": ep_id,
                "decision_id": decision_id,
                "candidate": True,
                "eligible": False,
                "unknown_width": False,
                "action": "none",
                "reason": "override_local_only",
            },
            payload=payload,
            platform=platform,
        )
        return {}

    _record_funnel_event(
        {
            "event": "guard_decision",
            "event_type": "guard_decision",
            "platform": platform,
            "mode": mode,
            "episode_id": ep_id,
            "decision_id": decision_id,
            "candidate": True,
            "eligible": True,
            "unknown_width": False,
            "action": "nudge",
            "reason": "heavy_intent_prompt",
        },
        payload=payload,
        platform=platform,
    )
    _record_funnel_event(
        {
            "event": "prompt_nudge",
            "event_type": "prompt_nudge",
            "platform": platform,
            "mode": mode,
            "episode_id": ep_id,
            "decision_id": decision_id,
            "action": "nudge",
            "reason": "heavy_intent_prompt",
            "decision": "nudge",
            "status": "ok",
        },
        payload=payload,
        platform=platform,
    )

    msg = (
        "[agy-guard] Heavy-context task detected. Probe structure first with "
        "quick_outline and targeted <=150-line slices; for >=3 >300-line files "
        "or repo-wide audits/research/drafts, offload via "
        "agy-bridge pack -> relay --mode auto -> collect."
    )
    return _prompt_nudge_response(platform, msg)


def _parse_args_dict(raw_args: Any) -> Dict[str, Any]:
    if isinstance(raw_args, dict):
        return raw_args
    if isinstance(raw_args, str):
        stripped = raw_args.strip()
        if stripped:
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                return {}
    return {}


def _normalize_tool_name(name: str) -> str:
    s = str(name or "").strip()
    if s in (
        "fast_read_slices",
        "agy-fast:fast_read_slices",
        "agy-fast.fast_read_slices",
        "mcp_agy-fast_fast_read_slices",
    ):
        return "mcp_agy-fast_fast_read_slices"
    return s


def _extract_tool_use_id(platform: str, payload: Dict[str, Any]) -> Optional[str]:
    tool_call = payload.get("toolCall")
    if isinstance(tool_call, dict):
        tid = tool_call.get("id")
        if isinstance(tid, str) and tid.strip():
            return tid.strip()
    for key in ("tool_use_id", "toolUseId", "toolCallId"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _extract_tool_call(
    platform: str, payload: Dict[str, Any]
) -> Tuple[str, Dict[str, Any]]:
    tool_call = payload.get("toolCall")
    if isinstance(tool_call, dict):
        name = str(tool_call.get("name") or "").strip()
        args = _parse_args_dict(tool_call.get("args"))
    else:
        name = str(payload.get("tool_name") or "").strip()
        args = _parse_args_dict(payload.get("tool_input"))

    if name == "call_mcp_tool":
        inner_name = str(
            args.get("ToolName")
            or args.get("toolName")
            or args.get("tool_name")
            or ""
        ).strip()
        raw_inner = (
            args.get("Arguments") if "Arguments" in args else args.get("arguments")
        )
        inner_args = _parse_args_dict(raw_inner)
        if inner_name:
            return _normalize_tool_name(inner_name), inner_args

    return _normalize_tool_name(name), args


def _to_int(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _normalize_path(raw_path: str, cwd: str) -> str:
    expanded = os.path.expanduser(raw_path.strip())
    if not os.path.isabs(expanded):
        base = os.path.expanduser(cwd) if cwd else os.getcwd()
        expanded = os.path.join(base, expanded)
    try:
        return os.path.realpath(expanded)
    except OSError:
        return os.path.abspath(expanded)


def _file_identity(raw_path: str, cwd: str) -> Tuple[str, str]:
    norm_path = _normalize_path(raw_path, cwd)
    dev_ino = ""
    try:
        st = os.stat(norm_path)
        dev_ino = f"{st.st_dev}:{st.st_ino}"
    except OSError:
        dev_ino = ""
    return norm_path, dev_ino


def _is_whitelisted_path(norm_path: str) -> bool:
    p = norm_path.replace("\\", "/")
    if p.startswith("/tmp/"):
        return True
    for seg in WHITELIST_SEGMENTS:
        if seg in p:
            return True
    base = os.path.basename(p)
    if base in WHITELIST_TELEMETRY_FILENAMES:
        return True
    if "transcript" in base.lower():
        return True
    return False


def _is_archive_result_path(norm_path: str) -> bool:
    return bool(ARCHIVE_RESULT_RE.search(norm_path.replace("\\", "/")))


def _count_lines_capped(file_path: str, cap: int = LARGE_FILE_SCAN_CAP) -> int:
    if not file_path or not os.path.isfile(file_path):
        return 0
    newlines = 0
    total_bytes = 0
    last_byte = b""
    try:
        with open(file_path, "rb") as fh:
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                total_bytes += len(chunk)
                newlines += chunk.count(b"\n")
                last_byte = chunk[-1:]
                if newlines > cap:
                    return newlines
    except OSError:
        return 0
    if total_bytes == 0:
        return 0
    if last_byte != b"\n":
        newlines += 1
    return newlines


def _merge_intervals(intervals: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    if not intervals:
        return []
    sorted_iv = sorted(intervals, key=lambda x: (x[0], x[1]))
    merged: List[Tuple[int, int]] = [sorted_iv[0]]
    for s, e in sorted_iv[1:]:
        prev_s, prev_e = merged[-1]
        if s <= prev_e:
            merged[-1] = (prev_s, max(prev_e, e))
        else:
            merged.append((s, e))
    return merged


def _extract_read_requests_detailed(
    tool_name: str, args: Dict[str, Any], cwd: str
) -> Tuple[List[Dict[str, Any]], List[str]]:
    requests: List[Dict[str, Any]] = []
    parse_issues: List[str] = []

    if tool_name == "mcp_agy-fast_fast_read_slices":
        has_fast_keys = any(k in args for k in ("outlines", "slices", "lineRanges"))
        if has_fast_keys:
            grouped: Dict[str, Dict[str, Any]] = {}
            outline_items: Dict[str, Tuple[str, str]] = {}

            def _bucket(raw_p: str) -> Tuple[str, Dict[str, Any]]:
                norm_path, dev_ino = _file_identity(raw_p, cwd)
                canon = f"devino:{dev_ino}" if dev_ino else f"path:{norm_path}"
                entry = grouped.get(canon)
                if entry is None:
                    entry = {
                        "norm_path": norm_path,
                        "dev_ino": dev_ino,
                        "intervals": [],
                        "extra_widths": [],
                        "has_unknown": False,
                    }
                    grouped[canon] = entry
                return canon, entry

            outlines = args.get("outlines")
            if isinstance(outlines, list):
                for item in outlines:
                    if isinstance(item, str):
                        raw_p = item.strip()
                    elif isinstance(item, dict):
                        raw_p = str(
                            item.get("path")
                            or item.get("Path")
                            or item.get("file_path")
                            or ""
                        ).strip()
                    else:
                        continue
                    if raw_p:
                        norm_path, dev_ino = _file_identity(raw_p, cwd)
                        canon = f"devino:{dev_ino}" if dev_ino else f"path:{norm_path}"
                        outline_items[canon] = (norm_path, dev_ino)

            slices = args.get("slices")
            if slices is not None and not isinstance(slices, list):
                parse_issues.append("parse_error")
            elif isinstance(slices, list):
                for entry in slices:
                    if not isinstance(entry, dict):
                        parse_issues.append("parse_error")
                        continue
                    raw_p = str(
                        entry.get("path")
                        or entry.get("Path")
                        or entry.get("file_path")
                        or entry.get("file")
                        or ""
                    ).strip()
                    if not raw_p:
                        parse_issues.append("parse_error")
                        continue
                    _, bucket = _bucket(raw_p)
                    if "ranges" in entry:
                        raw_ranges = entry.get("ranges")
                        if raw_ranges is None or raw_ranges == []:
                            bucket["has_unknown"] = True
                            parse_issues.append("unknown_width")
                        elif not isinstance(raw_ranges, list):
                            bucket["has_unknown"] = True
                            parse_issues.append("parse_error")
                        else:
                            for rng in raw_ranges:
                                if not isinstance(rng, (list, tuple)) or len(rng) != 2:
                                    bucket["has_unknown"] = True
                                    parse_issues.append("parse_error")
                                    continue
                                s = _to_int(rng[0])
                                e = _to_int(rng[1])
                                if s is None or e is None or s < 1 or e < s:
                                    bucket["has_unknown"] = True
                                    parse_issues.append("parse_error")
                                    continue
                                bucket["intervals"].append((s, e))
                    else:
                        s = _to_int(
                            entry.get("start_line")
                            if entry.get("start_line") is not None
                            else entry.get("StartLine")
                        )
                        e = _to_int(
                            entry.get("end_line")
                            if entry.get("end_line") is not None
                            else entry.get("EndLine")
                        )
                        limit = _to_int(entry.get("limit"))
                        if s is not None and e is not None and s >= 1 and e >= s:
                            bucket["intervals"].append((s, e))
                        elif limit is not None and limit >= 1:
                            bucket["extra_widths"].append(limit)
                        else:
                            bucket["has_unknown"] = True
                            parse_issues.append("unknown_width")

            line_ranges = args.get("lineRanges")
            if line_ranges is not None and not isinstance(line_ranges, list):
                parse_issues.append("parse_error")
            elif isinstance(line_ranges, list):
                for item in line_ranges:
                    if not isinstance(item, str) or not item.strip():
                        parse_issues.append("parse_error")
                        continue
                    text = item.strip()
                    if ":" not in text:
                        _, bucket = _bucket(text)
                        bucket["has_unknown"] = True
                        parse_issues.append("unknown_width")
                        continue
                    raw_p, range_spec = text.rsplit(":", 1)
                    raw_p = raw_p.strip()
                    range_spec = range_spec.strip()
                    if not raw_p:
                        parse_issues.append("parse_error")
                        continue
                    _, bucket = _bucket(raw_p)
                    if not range_spec:
                        bucket["has_unknown"] = True
                        parse_issues.append("unknown_width")
                        continue
                    for tok in range_spec.split(","):
                        tok = tok.strip()
                        m = re.match(r"^(\d+)-(\d+)$", tok)
                        if not m:
                            bucket["has_unknown"] = True
                            parse_issues.append("parse_error")
                            continue
                        s = int(m.group(1))
                        e = int(m.group(2))
                        if s < 1 or e < s:
                            bucket["has_unknown"] = True
                            parse_issues.append("parse_error")
                            continue
                        bucket["intervals"].append((s, e))

            for bucket in grouped.values():
                if bucket["has_unknown"]:
                    width: Optional[int] = None
                else:
                    merged = _merge_intervals(bucket["intervals"])
                    max_span = max((e - s + 1 for s, e in merged), default=0)
                    merged_total = sum(e - s + 1 for s, e in merged) + sum(
                        bucket["extra_widths"]
                    )
                    if bucket["extra_widths"]:
                        max_span = max(max_span, max(bucket["extra_widths"]))
                    width = max(max_span, merged_total) if (merged or bucket["extra_widths"]) else None
                requests.append(
                    {
                        "norm_path": bucket["norm_path"],
                        "dev_ino": bucket["dev_ino"],
                        "width": width,
                        "is_outline": False,
                    }
                )

            for canon, (norm_path, dev_ino) in outline_items.items():
                if canon not in grouped:
                    requests.append(
                        {
                            "norm_path": norm_path,
                            "dev_ino": dev_ino,
                            "width": 1,
                            "is_outline": True,
                        }
                    )
            return requests, parse_issues

    raw_path = str(
        args.get("Path")
        or args.get("file_path")
        or args.get("AbsolutePath")
        or args.get("path")
        or ""
    ).strip()
    if not raw_path:
        return requests, parse_issues

    if tool_name == "Read":
        limit = _to_int(args.get("limit"))
        width = limit if (limit is not None and limit >= 1) else None
    else:
        s = _to_int(
            args.get("StartLine")
            if args.get("StartLine") is not None
            else args.get("start_line")
        )
        e = _to_int(
            args.get("EndLine")
            if args.get("EndLine") is not None
            else args.get("end_line")
        )
        limit = _to_int(args.get("limit"))
        if s is not None and e is not None and s >= 1 and e >= s:
            width = e - s + 1
        elif limit is not None and limit >= 1:
            width = limit
        else:
            width = None

    norm_path, dev_ino = _file_identity(raw_path, cwd)
    requests.append(
        {
            "norm_path": norm_path,
            "dev_ino": dev_ino,
            "width": width,
            "is_outline": False,
        }
    )
    return requests, parse_issues


def _extract_read_requests(
    tool_name: str, args: Dict[str, Any], cwd: str
) -> List[Tuple[str, Optional[int]]]:
    requests, _ = _extract_read_requests_detailed(tool_name, args, cwd)
    return [(req["norm_path"], req["width"]) for req in requests]


_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*")
_PYTHON_BIN_RE = re.compile(r"^python(?:\d+(?:\.\d+)*)?$")
_PYTHON_NOARG_FLAGS = frozenset({
    "-B", "-E", "-I", "-O", "-OO", "-P", "-S", "-s", "-u", "-v", "-x", "-q",
})


def _split_shell_segments(cmd: str) -> List[str]:
    segments: List[str] = []
    buf: List[str] = []
    in_single = False
    in_double = False
    escape = False
    n = len(cmd)
    i = 0
    while i < n:
        ch = cmd[i]
        if escape:
            buf.append(ch)
            escape = False
            i += 1
            continue
        if in_single:
            if ch == "'":
                in_single = False
            buf.append(ch)
            i += 1
            continue
        if in_double:
            if ch == "\\":
                escape = True
            elif ch == '"':
                in_double = False
            buf.append(ch)
            i += 1
            continue
        if ch == "\\":
            escape = True
            buf.append(ch)
            i += 1
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            buf.append(ch)
            i += 1
            continue
        if ch == "#" and (not buf or buf[-1].isspace()):
            while i < n and cmd[i] != "\n":
                i += 1
            continue
        if ch in (";", "\n"):
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 1
            continue
        if cmd[i : i + 2] in ("&&", "||"):
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 2
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def _classify_bridge_command(cmd: str) -> str:
    found_start = False
    for seg in _split_shell_segments(cmd):
        try:
            tokens = shlex.split(seg, posix=True)
        except ValueError:
            tokens = seg.split()
        while tokens and _ENV_ASSIGN_RE.match(tokens[0]):
            tokens.pop(0)
        if not tokens:
            continue
        exe = os.path.basename(tokens[0])
        rest: Optional[List[str]] = None
        if exe == "agy-bridge":
            rest = tokens[1:]
        elif _PYTHON_BIN_RE.match(exe):
            idx = 1
            while idx < len(tokens):
                tok = tokens[idx]
                if tok in _PYTHON_NOARG_FLAGS:
                    idx += 1
                elif tok in ("-W", "-X") and idx + 1 < len(tokens):
                    idx += 2
                elif tok.startswith(("-W", "-X")):
                    idx += 1
                elif tok.startswith("-"):
                    break
                else:
                    if os.path.basename(tok) == "bridge.py":
                        rest = tokens[idx + 1 :]
                    break
        if rest is None:
            continue
        subcmd = next((t for t in rest if not t.startswith("-")), "")
        if subcmd == "collect" or (subcmd == "pull-doc" and "--collect" in rest):
            return "collect"
        if subcmd in ("pack", "relay"):
            found_start = True
    return "start" if found_start else ""


def _collect_response_texts(val: Any, out: List[str]) -> None:
    if isinstance(val, str):
        if val:
            out.append(val)
    elif isinstance(val, list):
        for item in val:
            _collect_response_texts(item, out)
    elif isinstance(val, dict):
        for key in ("output", "stdout", "stderr", "text", "message", "content"):
            if key in val:
                _collect_response_texts(val[key], out)


def _post_tool_succeeded(payload: Dict[str, Any]) -> bool:
    if payload.get("error") or payload.get("is_error") is True or payload.get("isError") is True:
        return False
    for key in ("exitCode", "returncode", "exit_code"):
        val = _to_int(payload.get(key))
        if val is not None and val != 0:
            return False

    texts: List[str] = []
    for key in ("output", "stdout", "stderr"):
        _collect_response_texts(payload.get(key), texts)

    for resp_key in ("tool_response", "toolResponse", "result", "response"):
        resp = payload.get(resp_key)
        if isinstance(resp, dict):
            if (
                resp.get("error")
                or resp.get("is_error") is True
                or resp.get("isError") is True
            ):
                return False
            for key in ("exitCode", "returncode", "exit_code"):
                val = _to_int(resp.get(key))
                if val is not None and val != 0:
                    return False
            _collect_response_texts(resp, texts)
        elif isinstance(resp, str):
            texts.append(resp)

    for txt in texts:
        m = re.search(r"Command exited with code\s+(-?\d+)", txt)
        if m and int(m.group(1)) != 0:
            return False
        if "Error:" in txt:
            return False
    return True


def _record_seen_tool_id(state: Dict[str, Any], key: str) -> None:
    seen = state.setdefault("seen_tool_ids", [])
    if key not in seen:
        seen.append(key)
        if len(seen) > MAX_SEEN_TOOL_IDS:
            state["seen_tool_ids"] = seen[-MAX_SEEN_TOOL_IDS:]


def _reset_episode_on_collect(
    state: Dict[str, Any], *, from_collect_cmd: bool = False
) -> Tuple[int, Optional[str]]:
    completed_ep = int(state.get("episode_id", 1))
    last_dec_id = state.get("last_decision_id")
    was_in_progress = state.get("bridge_status") == "in_progress"
    state["large_files"] = []
    state["large_file_ids"] = []
    state["bridge_status"] = "idle"
    state["episode_id"] = completed_ep + 1
    state["last_collected_at"] = time.time()
    state["last_decision_id"] = None
    if from_collect_cmd or was_in_progress:
        state["pending_collect_audit"] = True
    return completed_ep, last_dec_id if isinstance(last_dec_id, str) else None


def _handle_pre_tool_use(
    platform: str, payload: Dict[str, Any], mode: str
) -> Dict[str, Any]:
    tool_name, args = _extract_tool_call(platform, payload)
    if tool_name in CMD_TOOLS or tool_name not in READ_TOOLS:
        return _allow_response(platform, "PreToolUse")

    cwd = _extract_payload_cwd(payload)
    requests, parse_issues = _extract_read_requests_detailed(tool_name, args, cwd)
    unique_issues = list(dict.fromkeys(parse_issues))
    if not requests and not unique_issues:
        return _allow_response(platform, "PreToolUse")

    tool_id = _extract_tool_use_id(platform, payload)

    if not requests and unique_issues:
        decision_id = str(uuid.uuid4())
        ep_id = _peek_session_episode_id(platform, payload)
        _record_funnel_event(
            {
                "event": "guard_decision",
                "event_type": "guard_decision",
                "platform": platform,
                "mode": mode,
                "episode_id": ep_id,
                "decision_id": decision_id,
                "candidate": True,
                "eligible": False,
                "unknown_width": True,
                "action": "none",
                "reason": "unknown_width",
                "tool": tool_name,
            },
            payload=payload,
            platform=platform,
        )
        for issue in unique_issues:
            _record_funnel_event(
                {
                    "event": "unknown_width",
                    "event_type": "pre_tool_use",
                    "platform": platform,
                    "mode": mode,
                    "episode_id": ep_id,
                    "decision_id": decision_id,
                    "decision": "parse_warning",
                    "tool": tool_name,
                    "issue": issue,
                    "status": issue,
                    "reason": "unknown_width",
                },
                payload=payload,
                platform=platform,
            )
        return _allow_response(platform, "PreToolUse")

    all_whitelisted = (
        not unique_issues
        and all(_is_whitelisted_path(req["norm_path"]) for req in requests)
    )
    if all_whitelisted:
        if any(
            (not req["is_outline"]) and _is_archive_result_path(req["norm_path"])
            for req in requests
        ):
            def _archive_reset(state: Dict[str, Any]) -> Tuple[None, bool]:
                if tool_id and f"pre:{tool_id}:allow" in state["seen_tool_ids"]:
                    return None, False
                modified = False
                if (
                    state.get("bridge_status") == "in_progress"
                    or state["large_files"]
                    or state["large_file_ids"]
                ):
                    _reset_episode_on_collect(state, from_collect_cmd=False)
                    modified = True
                if tool_id:
                    _record_seen_tool_id(state, f"pre:{tool_id}:allow")
                    modified = True
                return None, modified

            _with_session_state(platform, payload, _archive_reset)
        return _allow_response(platform, "PreToolUse")

    decision_id = str(uuid.uuid4())
    has_unknown = bool(unique_issues)

    def _evaluate(
        state: Dict[str, Any],
    ) -> Tuple[Dict[str, Any], bool]:
        ep_id = int(state.get("episode_id", 1))
        if tool_id:
            if f"pre:{tool_id}:allow" in state["seen_tool_ids"]:
                return {
                    "triggered": False,
                    "info": None,
                    "already_logged": True,
                    "episode_id": ep_id,
                }, False
            if f"pre:{tool_id}:deny" in state["seen_tool_ids"]:
                return {
                    "triggered": True,
                    "info": (len(state["large_files"]) + 1, 0, ""),
                    "already_logged": True,
                    "episode_id": ep_id,
                }, False

        modified = False

        for req in requests:
            if not req["is_outline"] and _is_archive_result_path(req["norm_path"]):
                if (
                    state.get("bridge_status") == "in_progress"
                    or state["large_files"]
                    or state["large_file_ids"]
                ):
                    _reset_episode_on_collect(state, from_collect_cmd=False)
                    ep_id = int(state.get("episode_id", 1))
                    modified = True
                break

        all_sliced_or_outline = (not has_unknown) and all(
            req["is_outline"]
            or _is_whitelisted_path(req["norm_path"])
            or (req["width"] is not None and 1 <= req["width"] <= WIDE_READ_THRESHOLD)
            for req in requests
        )
        if all_sliced_or_outline:
            if tool_id:
                _record_seen_tool_id(state, f"pre:{tool_id}:allow")
                modified = True
            return {
                "triggered": False,
                "info": None,
                "already_logged": False,
                "episode_id": ep_id,
                "candidate": False,
                "eligible": False,
                "unknown_width": False,
                "action": "none",
                "reason": "sliced_within_budget",
            }, modified

        if state.get("override_local_only"):
            if tool_id:
                _record_seen_tool_id(state, f"pre:{tool_id}:allow")
                modified = True
            return {
                "triggered": False,
                "info": None,
                "already_logged": False,
                "episode_id": ep_id,
                "candidate": True,
                "eligible": False,
                "unknown_width": has_unknown,
                "action": "none",
                "reason": "override_local_only",
            }, modified

        if state.get("bridge_status") == "in_progress":
            if tool_id:
                _record_seen_tool_id(state, f"pre:{tool_id}:allow")
                modified = True
            return {
                "triggered": False,
                "info": None,
                "already_logged": False,
                "episode_id": ep_id,
                "candidate": True,
                "eligible": False,
                "unknown_width": has_unknown,
                "action": "none",
                "reason": "bridge_in_progress",
            }, modified

        triggered_info: Optional[Tuple[int, int, str]] = None
        any_gt_300 = False
        for req in requests:
            if req["is_outline"]:
                continue
            norm_path = req["norm_path"]
            dev_ino = req["dev_ino"]
            width = req["width"]

            if _is_whitelisted_path(norm_path):
                continue
            if width is not None and 1 <= width <= WIDE_READ_THRESHOLD:
                continue
            actual_lines = _count_lines_capped(norm_path, LARGE_FILE_SCAN_CAP)
            if actual_lines <= LARGE_FILE_LINE_THRESHOLD:
                continue

            any_gt_300 = True
            large_files = state["large_files"]
            large_file_ids = state["large_file_ids"]
            if norm_path in large_files or (dev_ino and dev_ino in large_file_ids):
                continue

            prospective_count = len(large_files) + 1
            if prospective_count >= LARGE_FILE_COUNT_LIMIT:
                triggered_info = (prospective_count, actual_lines, norm_path)
                if mode == "enforce":
                    break
            large_files.append(norm_path)
            if dev_ino and dev_ino not in large_file_ids:
                large_file_ids.append(dev_ino)
            modified = True

        if triggered_info is not None:
            action = "would_deny" if mode == "shadow" else "deny"
            reason = "large_file_budget_reached"
            candidate = True
            eligible = True
        elif any_gt_300:
            action = "none"
            reason = "unknown_width" if has_unknown else "below_threshold"
            candidate = True
            eligible = True
        else:
            action = "none"
            reason = "unknown_width" if has_unknown else "below_threshold"
            candidate = has_unknown
            eligible = False

        if eligible:
            state["last_decision_id"] = decision_id
            modified = True

        if tool_id:
            suffix = "deny" if (triggered_info is not None and mode == "enforce") else "allow"
            _record_seen_tool_id(state, f"pre:{tool_id}:{suffix}")
            modified = True

        return {
            "triggered": triggered_info is not None,
            "info": triggered_info,
            "already_logged": False,
            "episode_id": ep_id,
            "candidate": candidate,
            "eligible": eligible,
            "unknown_width": has_unknown,
            "action": action,
            "reason": reason,
        }, modified

    eval_res = _with_session_state(platform, payload, _evaluate)
    triggered = eval_res["triggered"]
    info = eval_res["info"]
    already_logged = eval_res["already_logged"]
    ep_id = eval_res["episode_id"]

    if not already_logged:
        _record_funnel_event(
            {
                "event": "guard_decision",
                "event_type": "guard_decision",
                "platform": platform,
                "mode": mode,
                "episode_id": ep_id,
                "decision_id": decision_id,
                "candidate": eval_res["candidate"],
                "eligible": eval_res["eligible"],
                "unknown_width": eval_res["unknown_width"],
                "action": eval_res["action"],
                "reason": eval_res["reason"],
                "tool": tool_name,
            },
            payload=payload,
            platform=platform,
        )
        for issue in unique_issues:
            _record_funnel_event(
                {
                    "event": "unknown_width",
                    "event_type": "pre_tool_use",
                    "platform": platform,
                    "mode": mode,
                    "episode_id": ep_id,
                    "decision_id": decision_id,
                    "decision": "parse_warning",
                    "tool": tool_name,
                    "issue": issue,
                    "status": issue,
                    "reason": "unknown_width",
                },
                payload=payload,
                platform=platform,
            )

    if not triggered or info is None:
        return _allow_response(platform, "PreToolUse")

    large_count, file_lines, target_norm = info
    decision = "would_deny" if mode == "shadow" else "deny"

    if not already_logged:
        _record_funnel_event(
            {
                "event": decision,
                "event_type": "pre_tool_use",
                "platform": platform,
                "mode": mode,
                "episode_id": ep_id,
                "decision_id": decision_id,
                "action": decision,
                "reason": "large_file_budget_reached",
                "decision": decision,
                "tool": tool_name,
                "large_files_count": large_count,
                "file_lines": file_lines,
                "file_hash": hashlib.sha256(
                    target_norm.encode("utf-8", errors="ignore")
                ).hexdigest()[:12],
                "status": decision,
            },
            payload=payload,
            platform=platform,
        )

    if mode == "shadow":
        return _allow_response(platform, "PreToolUse")

    reason = (
        f"[agy-guard] Wide read blocked on large file #{large_count} (>300 lines, "
        f"width >{WIDE_READ_THRESHOLD}). Choose Option A: use quick_outline / rg -n "
        "and targeted <=150-line slices (StartLine/EndLine or offset/limit <= 150); "
        "or Option B: offload multi-file analysis via "
        "agy-bridge pack -> relay --mode auto -> collect."
    )
    return _deny_response(platform, reason)


def _handle_post_tool_use(
    platform: str, payload: Dict[str, Any], mode: str
) -> Dict[str, Any]:
    if not _post_tool_succeeded(payload):
        return {}

    tool_name, args = _extract_tool_call(platform, payload)
    tool_id = _extract_tool_use_id(platform, payload)

    if tool_name in CMD_TOOLS:
        cmd = str(args.get("CommandLine") or args.get("command") or "")
        action = _classify_bridge_command(cmd)
        if not action:
            return {}

        def _update_cmd(
            state: Dict[str, Any],
        ) -> Tuple[Optional[Tuple[str, int, Optional[str]]], bool]:
            if tool_id and f"post:{tool_id}" in state["seen_tool_ids"]:
                return None, False
            if action == "collect":
                completed_ep, last_dec_id = _reset_episode_on_collect(
                    state, from_collect_cmd=True
                )
                if tool_id:
                    _record_seen_tool_id(state, f"post:{tool_id}")
                return ("bridge_collected", completed_ep, last_dec_id), True
            if action == "start":
                if state.get("bridge_status") == "in_progress":
                    if tool_id:
                        _record_seen_tool_id(state, f"post:{tool_id}")
                        return None, True
                    return None, False
                state["bridge_status"] = "in_progress"
                if tool_id:
                    _record_seen_tool_id(state, f"post:{tool_id}")
                last_dec_id = state.get("last_decision_id")
                return (
                    "bridge_started",
                    int(state.get("episode_id", 1)),
                    last_dec_id if isinstance(last_dec_id, str) else None,
                ), True
            return None, False

        res = _with_session_state(platform, payload, _update_cmd)
        if res:
            ev_name, ep_id, last_dec_id = res
            _record_funnel_event(
                {
                    "event": ev_name,
                    "event_type": ev_name,
                    "platform": platform,
                    "mode": mode,
                    "episode_id": ep_id,
                    "last_decision_id": last_dec_id,
                    "status": "ok",
                },
                payload=payload,
                platform=platform,
            )
        return {}

    if tool_name in READ_TOOLS:
        cwd = _extract_payload_cwd(payload)
        requests, _ = _extract_read_requests_detailed(tool_name, args, cwd)
        if any(
            (not req["is_outline"]) and _is_archive_result_path(req["norm_path"])
            for req in requests
        ):
            def _mark_collected(state: Dict[str, Any]) -> Tuple[bool, bool]:
                if tool_id and f"post:{tool_id}" in state["seen_tool_ids"]:
                    return False, False
                if (
                    state.get("bridge_status") != "in_progress"
                    and not state["large_files"]
                    and not state["large_file_ids"]
                ):
                    return False, False
                _reset_episode_on_collect(state, from_collect_cmd=False)
                if tool_id:
                    _record_seen_tool_id(state, f"post:{tool_id}")
                return True, True

            _with_session_state(platform, payload, _mark_collected)

    return {}


def _handle_stop(
    platform: str, payload: Dict[str, Any], mode: str
) -> Dict[str, Any]:
    sess_dir = _sessions_dir()
    state_path = os.path.join(sess_dir, _session_key_filename(platform, payload))
    if not os.path.isfile(state_path):
        _record_funnel_event(
            {
                "event": "stop_audit",
                "event_type": "stop_audit",
                "platform": platform,
                "mode": mode,
                "episode_id": None,
                "audit_id": str(uuid.uuid4()),
                "result": "not_applicable",
                "status": "not_applicable",
                "large_files_count": 0,
            },
            payload=payload,
            platform=platform,
        )
        return {}

    def _inspect_stop(state: Dict[str, Any]) -> Tuple[Tuple[str, int, int], bool]:
        ep_id = int(state.get("episode_id", 1))
        large_count = len(state.get("large_files", []))
        if state.get("bridge_status") == "in_progress":
            return ("pack_or_relay_uncollected", ep_id, large_count), False
        if state.get("pending_collect_audit"):
            state["pending_collect_audit"] = False
            return ("collected", ep_id, large_count), True
        return ("not_applicable", ep_id, large_count), False

    audit_result, ep_id, large_count = _with_session_state(
        platform, payload, _inspect_stop
    )
    _record_funnel_event(
        {
            "event": "stop_audit",
            "event_type": "stop_audit",
            "platform": platform,
            "mode": mode,
            "episode_id": ep_id,
            "audit_id": str(uuid.uuid4()),
            "result": audit_result,
            "status": audit_result,
            "large_files_count": large_count,
        },
        payload=payload,
        platform=platform,
    )
    return {}


def _parse_cli_args(argv: List[str]) -> Tuple[str, Optional[str]]:
    platform = "agy"
    event: Optional[str] = None
    idx = 0
    while idx < len(argv):
        arg = argv[idx]
        if arg == "--platform" and idx + 1 < len(argv):
            platform = argv[idx + 1].strip().lower()
            idx += 2
            continue
        if arg.startswith("--platform="):
            platform = arg.split("=", 1)[1].strip().lower()
            idx += 1
            continue
        if arg == "--event" and idx + 1 < len(argv):
            event = argv[idx + 1].strip()
            idx += 2
            continue
        if arg.startswith("--event="):
            event = arg.split("=", 1)[1].strip()
            idx += 1
            continue
        idx += 1
    if platform not in VALID_PLATFORMS:
        raise ValueError(f"Unsupported platform: {platform}")
    if event is not None and event not in VALID_EVENTS:
        raise ValueError(f"Unsupported event: {event}")
    return platform, event


def evaluate_hook(
    platform: str,
    event: Optional[str],
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    """Evaluate a single hook invocation and return strict platform JSON."""
    if event is None:
        raw_ev = payload.get("hookEventName") or payload.get("hook_event_name")
        event = str(raw_ev).strip() if raw_ev else None

    if _is_exempt():
        return _allow_response(platform, event)

    mode = _resolve_mode()
    if mode == "off":
        return _allow_response(platform, event)

    _opportunistic_cleanup(time.time())

    if event == "SessionStart":
        return _handle_session_start(platform, payload)
    if event in ("PreInvocation", "UserPromptSubmit"):
        return _handle_prompt_submit(platform, payload, mode)
    if event == "PreToolUse":
        return _handle_pre_tool_use(platform, payload, mode)
    if event == "PostToolUse":
        return _handle_post_tool_use(platform, payload, mode)
    if event == "Stop":
        return _handle_stop(platform, payload, mode)
    return _allow_response(platform, event)


def main(argv: Optional[List[str]] = None) -> int:
    platform = "agy"
    event: Optional[str] = None
    try:
        platform, event = _parse_cli_args(sys.argv[1:] if argv is None else argv)
        raw_stdin = sys.stdin.read()
        payload = json.loads(raw_stdin) if raw_stdin.strip() else {}
        if not isinstance(payload, dict):
            raise ValueError("Hook stdin JSON root must be an object")
        if event is None:
            raw_ev = payload.get("hookEventName") or payload.get("hook_event_name")
            event = str(raw_ev).strip() if raw_ev else None
        result = evaluate_hook(platform, event, payload)
    except Exception as exc:
        _log_guard_error(platform, event or "unknown", exc)
        result = _allow_response(platform, event)

    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
