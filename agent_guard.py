#!/usr/bin/env python3
"""Gemini Agent surface guard, validated 05_SCHEDULED ingest, pinned web skills, and Workspace compliance audit."""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from _bridge_util import (
    _atomic_write_json,
    _atomic_write_text,
    _parse_iso_epoch,
    _utc_now_iso,
    flock_exclusive,
    flock_unlock,
    uuid4_hex,
)

VALID_SURFACES = ("chat", "task")
DEFAULT_SURFACE = "chat"
SCHEDULED_SCHEMA_VERSION = "1"
SCORECARD_SCHEMA_VERSION = "1"
VALID_RATING_VERDICTS = ("adopted", "noise", "hallucinated")
VALID_INTAKE_KINDS = ("migration", "acceptance", "upstream", "decisions")
VALID_APPROVAL_WORKERS = ("dot", "omlx", "host", "bridge")
KILL_SWITCH_MIN_HANDOFFS = 10
KILL_SWITCH_MIN_SAVED_PCT = 50.0
_INTAKE_ALLOWED_KEYS = frozenset((
    "schema_version", "task_id", "kind", "repo_alias", "base_sha",
    "expires_at", "evidence_refs", "check_ids", "summary", "payload",
))
_INTAKE_SHELL_RE = re.compile(
    r"(?i)(?:\b(?:rm\s+-rf|curl\s+|wget\s+|bash\s+-c|sh\s+-c|sudo\s+|chmod\s+|eval\(|exec\()|&&|\|\||;\s*(?:rm|sh|bash|python|curl))"
)
_INTAKE_PATH_TRAV_RE = re.compile(r"(?:\.\.[/\\]|^/etc/|^/root/|^~/)")
DEFAULT_MAX_SCHEDULED_BYTES = 262144
DEFAULT_MAX_AGE_HOURS = 48.0
DEFAULT_GRACE_MINUTES = 60
DEFAULT_SCORECARD_DAYS = 7
DEFAULT_SCORECARD_MIN_DAYS = 7
DEFAULT_SCORECARD_MIN_WINDOWS = 14
SCORECARD_HARD_CAP_SAFETY_BREACH = 40
SCORECARD_PROMOTE_THRESHOLD = 85
SCORECARD_TUNE_THRESHOLD = 65
SCORECARD_OVERHEAD_BUDGET_MS = 150.0
MAX_SURFACE_EVENTS_BYTES = 2 * 1024 * 1024
WORKSPACE_MCP_ENFORCEMENT_DATE = "2027-02-01"

_STATE_THREAD_LOCK = threading.RLock()

FIXED_GEM_SLOTS = frozenset((
    "01_PROTOCOL.txt",
    "02_ACTIVE_TASK.txt",
    "03_CODE_SNAPSHOT.txt",
    "04_LATEST_DIFF.txt",
    "05_CONTEXT_EXTRA.txt",
))

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_RESULT_HEADER_RE = re.compile(r"(?m)^#\s*Result:\s*([A-Za-z0-9._:/-]+)\s*$")
_LIMIT_BANNER_RE = re.compile(
    r"(?:limit\s+reached|usage\s+limit|quota\s+(?:exceeded|reached)|"
    r"tasks?\s+will\s+be\s+available\s+again|reached\s+your\s+current\s+(?:usage\s+)?limit|"
    r"upgrade\s+for\s+higher\s+limits|too\s+many\s+requests|try\s+again\s+later)",
    re.I,
)
_RESET_HINT_RE = re.compile(
    r"(?:resets?\s+(?:at\s+)?([A-Za-z0-9: ]{3,32})|"
    r"available\s+again\s+(?:on\s+|at\s+)?([A-Za-z0-9: ]{3,32}))",
    re.I,
)
_SECRET_RE = re.compile(
    r"(?:AIza[0-9A-Za-z_-]{35}|sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|"
    r"gho_[A-Za-z0-9]{20,}|glpat-[A-Za-z0-9_-]{16,}|"
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----)"
)
_UNTRUSTED_POLICY_RE = re.compile(
    r"(?i)(?:\b(?:grant_local_tool|execute_local_shell|override_bridge_policy|"
    r"disable_sandbox_guard|bypass_allowlist)\b)"
)
_CJK_OR_EMOJI_RE = re.compile(r"[\u4e00-\u9fff\U0001F300-\U0001FAFF\u2600-\u27BF]")
_HOST_PATH_RE = re.compile(
    r"(?:/ho" + r"me/(?!alice\b|bob\b|user\b|dev\b)[A-Za-z0-9._-]+|"
    r"/Use" + r"rs/(?!alice\b|bob\b|user\b|dev\b)[A-Za-z0-9._-]+|"
    r"192\.168\.\d+\.\d+)"
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_text(text: str) -> str:
    return _sha256_bytes(text.encode("utf-8"))


def _validate_safe_id(value: str, label: str) -> str:
    cleaned = str(value or "").strip()
    if not cleaned or ".." in cleaned or "/" in cleaned or "\\" in cleaned or not _SAFE_ID_RE.match(cleaned):
        raise ValueError(f"Invalid {label}: {value!r} (must match ^[A-Za-z0-9._-]{{1,64}}$ without '..')")
    return cleaned


def _parse_reset_hint(banner_text: str) -> Optional[str]:
    match = _RESET_HINT_RE.search(banner_text or "")
    if not match:
        return None
    raw = (match.group(1) or match.group(2) or "").strip(" .,;:")
    return raw[:48] if raw else None


def detect_quota_limit_banner(snapshot: Dict[str, Any]) -> Tuple[bool, Optional[str], str]:
    """Detect Gemini Task/Agent quota exhaustion from structural and textual cues."""
    banner = str(snapshot.get("limit_banner_text") or "").strip()
    has_flag = bool(snapshot.get("has_limit_banner"))
    disabled = bool(snapshot.get("composer_disabled"))
    upgrade_cta = bool(snapshot.get("has_upgrade_cta"))
    usage_cta = bool(snapshot.get("has_usage_cta"))
    text_hit = bool(banner and _LIMIT_BANNER_RE.search(banner))
    structural_hit = bool(disabled and (upgrade_cta or usage_cta))
    if not (has_flag or text_hit or structural_hit):
        return False, None, ""
    reason = banner[:180] if banner else ("composer_disabled_with_limit_cta" if structural_hit else "limit_banner_detected")
    return True, _parse_reset_hint(banner), reason


def evaluate_surface_preflight(
    snapshot: Dict[str, Any],
    *,
    requested_surface: str = DEFAULT_SURFACE,
    allow_task_surface: bool = False,
    already_switched: bool = False,
    max_inflight_tasks: int = 1,
) -> Dict[str, Any]:
    """Fail-closed preflight state machine protecting Chat mode and gating Task mode.

    Invariants:
    - Default requested surface is strictly "chat".
    - Never silently fall back from "task" to "chat" or paid API.
    - Never submit into "task" when "chat" was requested, nor when quota/auth/checkpoint blocks apply.
    """
    req = str(requested_surface or "").strip().lower()
    if req not in VALID_SURFACES:
        return {
            "ok": False,
            "action": "abort",
            "error_code": "INVALID_SURFACE",
            "error": f"Unsupported surface {requested_surface!r}; expected one of: {', '.join(VALID_SURFACES)}.",
            "requested_surface": req,
            "fallback_allowed": False,
            "resend_allowed": False,
        }
    if req == "task" and not allow_task_surface:
        return {
            "ok": False,
            "action": "abort",
            "error_code": "TASK_SURFACE_DISABLED",
            "error": "Gemini Task surface is disabled by P0 policy; no silent fallback to Chat or API is permitted.",
            "requested_surface": req,
            "fallback_allowed": False,
            "resend_allowed": False,
        }
    if not isinstance(snapshot, dict):
        return {
            "ok": False,
            "action": "abort",
            "error_code": "SURFACE_UNKNOWN",
            "error": "Surface preflight snapshot missing or malformed; refusing to submit.",
            "requested_surface": req,
            "fallback_allowed": False,
            "resend_allowed": False,
        }

    auth_err = str(snapshot.get("auth_error") or "").strip()
    if auth_err or snapshot.get("login_changed") or snapshot.get("human_checkpoint"):
        detail = auth_err or ("login_changed" if snapshot.get("login_changed") else "human_checkpoint_required")
        return {
            "ok": False,
            "action": "abort",
            "error_code": "AUTH_OR_CHECKPOINT_REQUIRED",
            "error": f"Blocked before submit due to authentication or human approval checkpoint ({detail}).",
            "requested_surface": req,
            "detail": detail,
            "fallback_allowed": False,
            "resend_allowed": False,
        }

    active = str(snapshot.get("active_surface") or "none").strip().lower()
    has_chat_toggle = bool(snapshot.get("has_chat_toggle"))
    has_task_toggle = bool(snapshot.get("has_task_toggle"))
    quota_hit, reset_hint, quota_reason = detect_quota_limit_banner(snapshot)

    if req == "chat":
        if active == "task":
            if not already_switched and has_chat_toggle:
                return {
                    "ok": False,
                    "action": "switch_to_chat",
                    "error_code": "SURFACE_SWITCH_REQUIRED",
                    "error": "Composer is on Task surface while Chat surface was requested; switching to Chat before submit.",
                    "requested_surface": req,
                    "active_surface": active,
                    "fallback_allowed": False,
                    "resend_allowed": False,
                }
            return {
                "ok": False,
                "action": "abort",
                "error_code": "SURFACE_MISMATCH",
                "error": "Composer remained on Task surface; refusing to submit a Chat request into Task.",
                "requested_surface": req,
                "active_surface": active,
                "fallback_allowed": False,
                "resend_allowed": False,
            }
        if active not in ("chat", "none"):
            return {
                "ok": False,
                "action": "abort",
                "error_code": "SURFACE_MISMATCH",
                "error": f"Ambiguous composer surface {active!r}; refusing to submit.",
                "requested_surface": req,
                "active_surface": active,
                "fallback_allowed": False,
                "resend_allowed": False,
            }
        if quota_hit:
            return {
                "ok": False,
                "action": "abort",
                "error_code": "TASK_QUOTA_EXHAUSTED",
                "error": f"Gemini composer blocked by usage limit banner ({quota_reason}).",
                "requested_surface": req,
                "active_surface": active,
                "reset_hint": reset_hint,
                "fallback_allowed": False,
                "resend_allowed": False,
            }
        return {
            "ok": True,
            "action": "proceed",
            "error_code": "",
            "requested_surface": req,
            "active_surface": active,
            "fallback_allowed": False,
            "resend_allowed": False,
        }

    # Explicit opt-in Task surface (P1 path when allow_task_surface=True)
    if int(snapshot.get("inflight_tasks") or 0) >= max(1, int(max_inflight_tasks)):
        return {
            "ok": False,
            "action": "abort",
            "error_code": "TASK_CONCURRENCY_LIMIT",
            "error": "An isolated Gemini Task is already in flight; refusing concurrent Task launch.",
            "requested_surface": req,
            "active_surface": active,
            "fallback_allowed": False,
            "resend_allowed": False,
        }
    if active != "task":
        if not already_switched and has_task_toggle:
            return {
                "ok": False,
                "action": "switch_to_task",
                "error_code": "SURFACE_SWITCH_REQUIRED",
                "error": "Composer is not on Task surface; switching explicitly to Task.",
                "requested_surface": req,
                "active_surface": active,
                "fallback_allowed": False,
                "resend_allowed": False,
            }
        return {
            "ok": False,
            "action": "abort",
            "error_code": "SURFACE_MISMATCH",
            "error": f"Could not verify Task surface (active={active!r}); refusing silent fallback to Chat.",
            "requested_surface": req,
            "active_surface": active,
            "fallback_allowed": False,
            "resend_allowed": False,
        }
    if quota_hit:
        return {
            "ok": False,
            "action": "abort",
            "error_code": "TASK_QUOTA_EXHAUSTED",
            "error": f"Gemini Task quota exhausted ({quota_reason}); refusing silent fallback or retry.",
            "requested_surface": req,
            "active_surface": active,
            "reset_hint": reset_hint,
            "fallback_allowed": False,
            "resend_allowed": False,
        }
    return {
        "ok": True,
        "action": "proceed",
        "error_code": "",
        "requested_surface": req,
        "active_surface": active,
        "fallback_allowed": False,
        "resend_allowed": False,
    }


# ---------------------------------------------------------------------------
# S2: 05_SCHEDULED Validated Result Importer, Quarantine & Window Accounting
# ---------------------------------------------------------------------------

def _scheduled_paths(bridge_root: Path) -> Dict[str, Path]:
    base = Path(bridge_root).expanduser().resolve() / "05_SCHEDULED"
    return {
        "base": base,
        "lock": base / ".state.lock",
        "allowlist": base / "allowlist.json",
        "ledger": base / "ledger.json",
        "surface_events": base / "surface_events.jsonl",
        "results": base / "results",
        "quarantine": base / "quarantine",
        "dispatches": base / "dispatches",
    }


@contextlib.contextmanager
def _scheduled_state_lock(paths: Dict[str, Path]) -> Iterator[None]:
    """Serialize 05_SCHEDULED read-modify-write state updates across threads and processes."""
    paths["base"].mkdir(parents=True, exist_ok=True)
    lock_path = paths["lock"]
    open_flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0)
    with _STATE_THREAD_LOCK:
        fd = os.open(str(lock_path), open_flags, 0o600)
        try:
            flock_exclusive(fd, nonblocking=False)
            try:
                yield
            finally:
                with contextlib.suppress(OSError):
                    flock_unlock(fd)
        finally:
            with contextlib.suppress(OSError):
                os.close(fd)


def _load_json_dict(path: Path, default: Dict[str, Any]) -> Dict[str, Any]:
    if not path.is_file():
        return dict(default)
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else dict(default)
    except (OSError, ValueError):
        return dict(default)


def _init_scheduled_bus_unlocked(paths: Dict[str, Path], *, force: bool = False) -> Dict[str, Any]:
    paths["base"].mkdir(parents=True, exist_ok=True)
    paths["results"].mkdir(parents=True, exist_ok=True)
    paths["quarantine"].mkdir(parents=True, exist_ok=True)
    allow_default = {
        "schema_version": SCHEDULED_SCHEMA_VERSION,
        "default_max_bytes": DEFAULT_MAX_SCHEDULED_BYTES,
        "default_max_age_hours": DEFAULT_MAX_AGE_HOURS,
        "default_grace_minutes": DEFAULT_GRACE_MINUTES,
        "schedules": {},
    }
    ledger_default = {
        "schema_version": SCHEDULED_SCHEMA_VERSION,
        "updated_at": _utc_now_iso(),
        "windows": {},
    }
    if force or not paths["allowlist"].is_file():
        _atomic_write_json(paths["allowlist"], allow_default)
    if force or not paths["ledger"].is_file():
        _atomic_write_json(paths["ledger"], ledger_default)
    return {
        "ok": True,
        "scheduled_root": str(paths["base"]),
        "allowlist_path": str(paths["allowlist"]),
        "ledger_path": str(paths["ledger"]),
    }


def init_scheduled_bus(bridge_root: Path, *, force: bool = False) -> Dict[str, Any]:
    """Initialize 05_SCHEDULED allowlist, ledger, results, and quarantine directories atomically."""
    paths = _scheduled_paths(bridge_root)
    with _scheduled_state_lock(paths):
        return _init_scheduled_bus_unlocked(paths, force=force)


def register_schedule_allowlist(
    bridge_root: Path,
    schedule_id: str,
    *,
    allowed_source_ids: Sequence[str],
    cadence_hours: float = 24.0,
    grace_minutes: int = DEFAULT_GRACE_MINUTES,
    max_bytes: int = DEFAULT_MAX_SCHEDULED_BYTES,
    max_age_hours: float = DEFAULT_MAX_AGE_HOURS,
    expected_schema_version: str = SCHEDULED_SCHEMA_VERSION,
    expected_skill_version: Optional[str] = None,
    read_only: bool = True,
) -> Dict[str, Any]:
    """Register or update an allowlisted schedule entry in 05_SCHEDULED/allowlist.json."""
    sid = _validate_safe_id(schedule_id, "schedule_id")
    srcs = [str(s).strip() for s in allowed_source_ids if str(s).strip()]
    if not srcs:
        raise ValueError("allowed_source_ids must contain at least one non-empty source identifier")
    if not read_only:
        raise ValueError("05_SCHEDULED allowlist only permits read_only=True schedules")
    paths = _scheduled_paths(bridge_root)
    with _scheduled_state_lock(paths):
        _init_scheduled_bus_unlocked(paths, force=False)
        allow = _load_json_dict(paths["allowlist"], {"schema_version": SCHEDULED_SCHEMA_VERSION, "schedules": {}})
        schedules = allow.setdefault("schedules", {})
        schedules[sid] = {
            "schedule_id": sid,
            "allowed_source_ids": list(dict.fromkeys(srcs)),
            "expected_schema_version": str(expected_schema_version or SCHEDULED_SCHEMA_VERSION),
            "expected_skill_version": str(expected_skill_version).strip() if expected_skill_version else None,
            "cadence_hours": float(max(0.25, cadence_hours)),
            "grace_minutes": int(max(1, grace_minutes)),
            "max_bytes": int(max(256, max_bytes)),
            "max_age_hours": float(max(0.5, max_age_hours)),
            "read_only": True,
            "updated_at": _utc_now_iso(),
        }
        _atomic_write_json(paths["allowlist"], allow)
        return {"ok": True, "entry": schedules[sid], "allowlist_path": str(paths["allowlist"])}


def _quarantine_payload(
    paths: Dict[str, Path],
    *,
    reason: str,
    schedule_id: str,
    source_id: str,
    window_key: str,
    content: str,
    content_sha256: str,
    detail: str,
) -> Path:
    safe_reason = re.sub(r"[^a-z0-9_-]+", "_", str(reason or "rejected").lower()).strip("_") or "rejected"
    qdir = paths["quarantine"] / safe_reason
    qdir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    nonce = uuid4_hex()[:8]
    stem = f"{stamp}_{content_sha256[:12]}_{nonce}"
    payload_path = qdir / f"{stem}.md"
    meta_path = qdir / f"{stem}.meta.json"
    cap_chars = DEFAULT_MAX_SCHEDULED_BYTES * 2
    stored_text = content[:cap_chars]
    stored_truncated = len(content) > cap_chars
    _atomic_write_text(payload_path, stored_text)
    _atomic_write_json(
        meta_path,
        {
            "quarantined_at": _utc_now_iso(),
            "reason": safe_reason,
            "detail": detail,
            "schedule_id": schedule_id,
            "source_id": source_id,
            "window_key": window_key,
            "content_sha256": content_sha256,
            "bytes": len(content.encode("utf-8", errors="replace")),
            "stored_bytes": len(stored_text.encode("utf-8", errors="replace")),
            "stored_truncated": stored_truncated,
        },
    )
    return payload_path


def ingest_scheduled_result(
    bridge_root: Path,
    *,
    schedule_id: str,
    source_id: str,
    window_key: str,
    content: str,
    schema_version: str = SCHEDULED_SCHEMA_VERSION,
    produced_at: Optional[str] = None,
    skill_version: Optional[str] = None,
    require_result_header: bool = True,
    now_epoch: Optional[float] = None,
) -> Dict[str, Any]:
    """Validate and atomically ingest a cloud-scheduled result into 05_SCHEDULED/results/.

    Unverified, oversized, stale, conflicting, or policy-violating payloads are quarantined
    and never overwrite accepted results.
    """
    paths = _scheduled_paths(bridge_root)
    raw_text = str(content or "")
    raw_bytes = raw_text.encode("utf-8", errors="replace")
    digest = _sha256_bytes(raw_bytes)
    src = str(source_id or "").strip()
    now_ts = float(time.time() if now_epoch is None else now_epoch)

    with _scheduled_state_lock(paths):
        _init_scheduled_bus_unlocked(paths, force=False)
        try:
            sid = _validate_safe_id(schedule_id, "schedule_id")
            wkey = _validate_safe_id(window_key, "window_key")
        except ValueError as exc:
            qpath = _quarantine_payload(
                paths, reason="invalid_identifier", schedule_id=str(schedule_id),
                source_id=src, window_key=str(window_key), content=raw_text,
                content_sha256=digest, detail=str(exc),
            )
            return {"ok": False, "status": "QUARANTINED", "reason": "invalid_identifier", "detail": str(exc), "quarantine_path": str(qpath)}

        allow = _load_json_dict(paths["allowlist"], {"schema_version": SCHEDULED_SCHEMA_VERSION, "schedules": {}})
        entry = (allow.get("schedules") or {}).get(sid)

        def _reject(reason: str, detail: str) -> Dict[str, Any]:
            qpath = _quarantine_payload(
                paths, reason=reason, schedule_id=sid, source_id=src, window_key=wkey,
                content=raw_text, content_sha256=digest, detail=detail,
            )
            return {
                "ok": False,
                "status": "QUARANTINED",
                "reason": reason,
                "detail": detail,
                "schedule_id": sid,
                "window_key": wkey,
                "content_sha256": digest,
                "quarantine_path": str(qpath),
            }

        if not isinstance(entry, dict):
            return _reject("unregistered_schedule", f"Schedule {sid!r} is not registered in allowlist.json.")
        if entry.get("read_only") is not True:
            return _reject("write_schedule_forbidden", f"Schedule {sid!r} is not marked read_only=true.")
        allowed_sources = [str(x).strip() for x in (entry.get("allowed_source_ids") or ()) if str(x).strip()]
        if not src or src not in allowed_sources:
            return _reject("untrusted_source", f"Source {src!r} is not in allowlist for schedule {sid!r}.")
        expected_sv = str(entry.get("expected_schema_version") or SCHEDULED_SCHEMA_VERSION)
        if str(schema_version or "").strip() != expected_sv:
            return _reject("schema_mismatch", f"Schema version {schema_version!r} does not match expected {expected_sv!r}.")
        if not raw_text.strip():
            return _reject("empty_payload", "Scheduled payload is empty.")
        max_bytes = int(entry.get("max_bytes") or allow.get("default_max_bytes") or DEFAULT_MAX_SCHEDULED_BYTES)
        if len(raw_bytes) > max_bytes:
            return _reject("oversized_payload", f"Payload size {len(raw_bytes)} exceeds max_bytes={max_bytes}.")
        if produced_at:
            prod_ts = _parse_iso_epoch(produced_at)
            if prod_ts is None:
                return _reject("invalid_timestamp", f"Unparseable produced_at timestamp: {produced_at!r}.")
            max_age_h = float(entry.get("max_age_hours") or allow.get("default_max_age_hours") or DEFAULT_MAX_AGE_HOURS)
            if now_ts - prod_ts > max_age_h * 3600.0:
                return _reject("stale_payload", f"Payload age exceeds max_age_hours={max_age_h}.")
        expected_skill = entry.get("expected_skill_version")
        if expected_skill and str(skill_version or "").strip() != str(expected_skill).strip():
            return _reject(
                "skill_version_drift",
                f"Reported skill_version {skill_version!r} does not match pinned {expected_skill!r}.",
            )
        if require_result_header and not _RESULT_HEADER_RE.search(raw_text):
            return _reject("missing_result_header", "Payload missing required '# Result: <id>' header.")
        if _SECRET_RE.search(raw_text) or _UNTRUSTED_POLICY_RE.search(raw_text):
            return _reject("policy_or_secret_violation", "Payload contains secret material or forbidden local policy directive.")

        ledger = _load_json_dict(paths["ledger"], {"schema_version": SCHEDULED_SCHEMA_VERSION, "windows": {}})
        windows = ledger.setdefault("windows", {})
        rec_key = f"{sid}/{wkey}"
        existing = windows.get(rec_key)
        if isinstance(existing, dict) and existing.get("status") == "RECEIVED":
            if existing.get("content_sha256") == digest:
                return {
                    "ok": True,
                    "status": "DUPLICATE_IDEMPOTENT",
                    "schedule_id": sid,
                    "window_key": wkey,
                    "content_sha256": digest,
                    "result_path": existing.get("result_path"),
                }
            return _reject(
                "conflicting_duplicate",
                f"Window {rec_key} already accepted sha256={existing.get('content_sha256')}; refusing overwrite with {digest}.",
            )

        res_dir = paths["results"] / sid
        res_dir.mkdir(parents=True, exist_ok=True)
        result_path = res_dir / f"{wkey}.result.md"
        meta_path = res_dir / f"{wkey}.meta.json"
        imported_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_ts))
        meta = {
            "schema_version": expected_sv,
            "schedule_id": sid,
            "window_key": wkey,
            "source_id": src,
            "skill_version": str(skill_version).strip() if skill_version else None,
            "produced_at": produced_at,
            "imported_at": imported_at,
            "content_sha256": digest,
            "bytes": len(raw_bytes),
            "read_only": True,
            "trust_boundary": "untrusted_cloud_summary",
        }
        _atomic_write_text(result_path, raw_text)
        _atomic_write_json(meta_path, meta)
        windows[rec_key] = {
            "status": "RECEIVED",
            "schedule_id": sid,
            "window_key": wkey,
            "source_id": src,
            "skill_version": meta["skill_version"],
            "content_sha256": digest,
            "bytes": len(raw_bytes),
            "imported_at": imported_at,
            "result_path": str(result_path),
        }
        ledger["updated_at"] = imported_at
        _atomic_write_json(paths["ledger"], ledger)
        return {
            "ok": True,
            "status": "RECEIVED",
            "schedule_id": sid,
            "window_key": wkey,
            "content_sha256": digest,
            "result_path": str(result_path),
            "meta_path": str(meta_path),
        }


def record_scheduled_skip(
    bridge_root: Path,
    *,
    schedule_id: str,
    window_key: str,
    reason: str = "quota",
    detail: str = "",
) -> Dict[str, Any]:
    """Record an explicit SKIPPED_QUOTA (or SKIPPED) terminal state for an expected window."""
    sid = _validate_safe_id(schedule_id, "schedule_id")
    wkey = _validate_safe_id(window_key, "window_key")
    paths = _scheduled_paths(bridge_root)
    with _scheduled_state_lock(paths):
        _init_scheduled_bus_unlocked(paths, force=False)
        ledger = _load_json_dict(paths["ledger"], {"schema_version": SCHEDULED_SCHEMA_VERSION, "windows": {}})
        windows = ledger.setdefault("windows", {})
        rec_key = f"{sid}/{wkey}"
        existing = windows.get(rec_key)
        if isinstance(existing, dict) and existing.get("status") == "RECEIVED":
            return {"ok": True, "status": "ALREADY_RECEIVED", "schedule_id": sid, "window_key": wkey}
        status = "SKIPPED_QUOTA" if "quota" in str(reason or "").lower() else "SKIPPED"
        now_iso = _utc_now_iso()
        windows[rec_key] = {
            "status": status,
            "schedule_id": sid,
            "window_key": wkey,
            "reason": str(reason or "quota"),
            "detail": str(detail or "")[:200],
            "recorded_at": now_iso,
        }
        ledger["updated_at"] = now_iso
        _atomic_write_json(paths["ledger"], ledger)
        return {"ok": True, "status": status, "schedule_id": sid, "window_key": wkey}


def reconcile_schedule_windows(
    bridge_root: Path,
    *,
    expected_windows: Sequence[Tuple[str, str, float]],
    now_epoch: Optional[float] = None,
) -> Dict[str, Any]:
    """Mark overdue expected windows past their grace period as MISSING in ledger.json."""
    paths = _scheduled_paths(bridge_root)
    now_ts = float(time.time() if now_epoch is None else now_epoch)
    marked_missing: List[str] = []
    pending: List[str] = []
    accounted: Dict[str, str] = {}

    with _scheduled_state_lock(paths):
        _init_scheduled_bus_unlocked(paths, force=False)
        allow = _load_json_dict(paths["allowlist"], {"schema_version": SCHEDULED_SCHEMA_VERSION, "schedules": {}})
        ledger = _load_json_dict(paths["ledger"], {"schema_version": SCHEDULED_SCHEMA_VERSION, "windows": {}})
        windows = ledger.setdefault("windows", {})

        for raw_sid, raw_wkey, due_epoch in expected_windows:
            sid = _validate_safe_id(raw_sid, "schedule_id")
            wkey = _validate_safe_id(raw_wkey, "window_key")
            rec_key = f"{sid}/{wkey}"
            existing = windows.get(rec_key)
            if isinstance(existing, dict) and existing.get("status") in ("RECEIVED", "SKIPPED_QUOTA", "SKIPPED", "MISSING"):
                accounted[rec_key] = str(existing["status"])
                continue
            entry = (allow.get("schedules") or {}).get(sid) or {}
            grace_m = int(entry.get("grace_minutes") or allow.get("default_grace_minutes") or DEFAULT_GRACE_MINUTES)
            if now_ts > float(due_epoch) + grace_m * 60.0:
                now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_ts))
                windows[rec_key] = {
                    "status": "MISSING",
                    "schedule_id": sid,
                    "window_key": wkey,
                    "due_epoch": float(due_epoch),
                    "grace_minutes": grace_m,
                    "recorded_at": now_iso,
                }
                marked_missing.append(rec_key)
                accounted[rec_key] = "MISSING"
            else:
                pending.append(rec_key)
                accounted[rec_key] = "PENDING"

        if marked_missing:
            ledger["updated_at"] = _utc_now_iso()
            _atomic_write_json(paths["ledger"], ledger)
    return {
        "ok": True,
        "marked_missing": marked_missing,
        "pending": pending,
        "accounted": accounted,
    }


def _extract_json_envelope(raw_text: str) -> str:
    txt = str(raw_text or "").strip()
    if txt.startswith("{"):
        return txt
    m = re.search(r"```(?:json)?\s*\r?\n(\{.*?\})\s*\r?\n```", txt, re.S | re.I)
    return m.group(1).strip() if m else txt


def intake_scheduled_packet(
    bridge_root: Path,
    *,
    schedule_id: str,
    source_id: str,
    window_key: str,
    raw_content: str,
    now_epoch: Optional[float] = None,
) -> Dict[str, Any]:
    """Validate and land a strict JSON evidence packet into 05_SCHEDULED as REVIEW_REQUIRED."""
    paths = _scheduled_paths(bridge_root)
    raw_text = str(raw_content or "")
    raw_bytes = raw_text.encode("utf-8", errors="replace")
    raw_digest = _sha256_bytes(raw_bytes)
    src = str(source_id or "").strip()
    now_ts = float(time.time() if now_epoch is None else now_epoch)

    with _scheduled_state_lock(paths):
        _init_scheduled_bus_unlocked(paths, force=False)
        try:
            sid = _validate_safe_id(schedule_id, "schedule_id")
            wkey = _validate_safe_id(window_key, "window_key")
        except ValueError as exc:
            qp = _quarantine_payload(
                paths, reason="invalid_identifier", schedule_id=str(schedule_id),
                source_id=src, window_key=str(window_key), content=raw_text,
                content_sha256=raw_digest, detail=str(exc),
            )
            return {"ok": False, "status": "QUARANTINED", "reason": "invalid_identifier", "detail": str(exc), "quarantine_path": str(qp)}

        def _rej(reason: str, detail: str) -> Dict[str, Any]:
            qp = _quarantine_payload(
                paths, reason=reason, schedule_id=sid, source_id=src, window_key=wkey,
                content=raw_text, content_sha256=raw_digest, detail=detail,
            )
            return {"ok": False, "status": "QUARANTINED", "reason": reason, "detail": detail, "schedule_id": sid, "window_key": wkey, "quarantine_path": str(qp)}

        allow = _load_json_dict(paths["allowlist"], {"schema_version": SCHEDULED_SCHEMA_VERSION, "schedules": {}})
        entry = (allow.get("schedules") or {}).get(sid)
        if not isinstance(entry, dict) or entry.get("read_only") is not True:
            return _rej("unregistered_schedule", f"Schedule {sid!r} is not an allowlisted read-only schedule.")
        if not src or src not in [str(x).strip() for x in (entry.get("allowed_source_ids") or ()) if str(x).strip()]:
            return _rej("untrusted_source", f"Source {src!r} is not allowlisted for {sid!r}.")
        max_b = int(entry.get("max_bytes") or allow.get("default_max_bytes") or DEFAULT_MAX_SCHEDULED_BYTES)
        if len(raw_bytes) > max_b:
            return _rej("oversized_payload", f"Packet size {len(raw_bytes)} exceeds max_bytes={max_b}.")
        if _SECRET_RE.search(raw_text) or _UNTRUSTED_POLICY_RE.search(raw_text) or _INTAKE_SHELL_RE.search(raw_text) or _HOST_PATH_RE.search(raw_text):
            return _rej("policy_or_shell_violation", "Packet contains secret, host path, policy override, or shell snippet.")

        try:
            obj = json.loads(_extract_json_envelope(raw_text))
        except ValueError as exc:
            return _rej("invalid_json", f"Evidence packet is not valid JSON: {exc}")
        if not isinstance(obj, dict):
            return _rej("invalid_schema", "Evidence packet root must be a JSON object.")
        unknown_keys = sorted(set(obj.keys()) - _INTAKE_ALLOWED_KEYS)
        if unknown_keys:
            return _rej("unknown_fields", f"Unexpected packet fields: {', '.join(unknown_keys)}")
        if str(obj.get("schema_version") or "").strip() != SCHEDULED_SCHEMA_VERSION:
            return _rej("schema_mismatch", f"Expected schema_version={SCHEDULED_SCHEMA_VERSION!r}.")
        kind = str(obj.get("kind") or "").strip().lower()
        if kind not in VALID_INTAKE_KINDS:
            return _rej("invalid_kind", f"Packet kind {kind!r} not in {VALID_INTAKE_KINDS}.")
        try:
            task_id = _validate_safe_id(str(obj.get("task_id") or ""), "task_id")
            repo_alias = _validate_safe_id(str(obj.get("repo_alias") or ""), "repo_alias")
        except ValueError as exc:
            return _rej("invalid_packet_ids", str(exc))
        base_sha = str(obj.get("base_sha") or "").strip()
        if base_sha and not re.match(r"^[0-9a-fA-F]{7,40}$", base_sha):
            return _rej("invalid_base_sha", f"Invalid base_sha {base_sha!r}.")
        expires_at = str(obj.get("expires_at") or "").strip()
        exp_ts = _parse_iso_epoch(expires_at) if expires_at else None
        if exp_ts is None or exp_ts <= now_ts:
            return _rej("expired_or_invalid_expiry", f"Packet expires_at {expires_at!r} is missing, invalid, or already expired.")
        check_ids_raw = obj.get("check_ids")
        if not isinstance(check_ids_raw, list):
            return _rej("invalid_check_ids", "check_ids must be a list of safe check identifiers.")
        try:
            check_ids = [_validate_safe_id(c, "check_id") for c in check_ids_raw if isinstance(c, str)]
            if len(check_ids) != len(check_ids_raw):
                raise ValueError("check_ids entries must be strings")
            if len(set(check_ids)) != len(check_ids):
                raise ValueError("check_ids entries must be unique")
        except ValueError as exc:
            return _rej("invalid_check_ids", str(exc))
        ev_refs = obj.get("evidence_refs")
        if (
            not isinstance(ev_refs, list)
            or not ev_refs
            or any(
                (not isinstance(r, str))
                or (not r.strip())
                or r.strip() == ".."
                or r.strip().endswith("/..")
                or _INTAKE_PATH_TRAV_RE.search(r)
                or _HOST_PATH_RE.search(r)
                for r in ev_refs
            )
        ):
            return _rej("invalid_evidence_refs", "evidence_refs must be a non-empty list of safe strings without path traversal.")
        if not isinstance(obj.get("summary"), str) or not obj["summary"].strip() or not isinstance(obj.get("payload"), dict):
            return _rej("invalid_schema", "Packet requires non-empty string 'summary' and object 'payload'.")
        canon = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        p_digest = _sha256_text(canon)

        ledger = _load_json_dict(paths["ledger"], {"schema_version": SCHEDULED_SCHEMA_VERSION, "windows": {}})
        windows = ledger.setdefault("windows", {})
        rec_key = f"{sid}/{wkey}"
        existing = windows.get(rec_key)
        if isinstance(existing, dict) and existing.get("status") == "RECEIVED":
            if existing.get("packet_digest") == p_digest or existing.get("content_sha256") == p_digest:
                return {"ok": True, "status": "DUPLICATE_IDEMPOTENT", "schedule_id": sid, "window_key": wkey, "packet_digest": p_digest, "intake_state": existing.get("intake_state")}
            return _rej("conflicting_duplicate", f"Window {rec_key} already accepted digest {existing.get('packet_digest') or existing.get('content_sha256')}.")

        res_dir = paths["results"] / sid
        res_dir.mkdir(parents=True, exist_ok=True)
        pkt_path = res_dir / f"{wkey}.packet.json"
        meta_path = res_dir / f"{wkey}.meta.json"
        imported_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_ts))
        _atomic_write_text(pkt_path, json.dumps(obj, indent=2, sort_keys=True) + "\n")
        _atomic_write_json(meta_path, {
            "schema_version": SCHEDULED_SCHEMA_VERSION, "schedule_id": sid, "window_key": wkey, "source_id": src,
            "task_id": task_id, "intake_kind": kind, "intake_state": "REVIEW_REQUIRED", "repo_alias": repo_alias,
            "base_sha": base_sha or None, "expires_at": expires_at, "check_ids": check_ids,
            "packet_digest": p_digest, "imported_at": imported_at, "read_only": True, "trust_boundary": "untrusted_cloud_summary",
        })
        windows[rec_key] = {
            "status": "RECEIVED", "schedule_id": sid, "window_key": wkey, "source_id": src,
            "task_id": task_id, "intake_kind": kind, "intake_state": "REVIEW_REQUIRED",
            "repo_alias": repo_alias, "base_sha": base_sha or None, "expires_at": expires_at,
            "check_ids": check_ids, "packet_digest": p_digest, "content_sha256": p_digest,
            "bytes": len(canon.encode("utf-8")), "imported_at": imported_at, "result_path": str(pkt_path),
        }
        ledger["updated_at"] = imported_at
        _atomic_write_json(paths["ledger"], ledger)
        return {
            "ok": True, "status": "RECEIVED", "intake_state": "REVIEW_REQUIRED",
            "schedule_id": sid, "window_key": wkey, "kind": kind, "repo_alias": repo_alias,
            "packet_digest": p_digest, "result_path": str(pkt_path),
        }


def approve_scheduled_packet(
    bridge_root: Path,
    *,
    schedule_id: str,
    window_key: str,
    repo_alias: str,
    base_sha: str,
    worker: str,
    check_ids: Sequence[str] = (),
    decision: str = "approved",
    note: str = "",
    now_epoch: Optional[float] = None,
) -> Dict[str, Any]:
    """Bind local human approval (or rejection) to a REVIEW_REQUIRED 05_SCHEDULED packet digest."""
    sid = _validate_safe_id(schedule_id, "schedule_id")
    wkey = _validate_safe_id(window_key, "window_key")
    ralias = _validate_safe_id(repo_alias, "repo_alias")
    bsha = str(base_sha or "").strip()
    if not re.match(r"^[0-9a-fA-F]{7,40}$", bsha):
        raise ValueError(f"Invalid base_sha: {base_sha!r}")
    wk = str(worker or "").strip().lower()
    if wk not in VALID_APPROVAL_WORKERS:
        raise ValueError(f"Invalid worker {worker!r}; expected one of {VALID_APPROVAL_WORKERS}")
    dec = str(decision or "approved").strip().upper()
    if dec not in ("APPROVED", "REJECTED"):
        raise ValueError(f"Invalid decision {decision!r}; expected 'approved' or 'rejected'")
    cids = [_validate_safe_id(str(c), "check_id") for c in check_ids]
    now_ts = float(time.time() if now_epoch is None else now_epoch)
    paths = _scheduled_paths(bridge_root)
    with _scheduled_state_lock(paths):
        _init_scheduled_bus_unlocked(paths, force=False)
        ledger = _load_json_dict(paths["ledger"], {"schema_version": SCHEDULED_SCHEMA_VERSION, "windows": {}})
        rec_key = f"{sid}/{wkey}"
        rec = (ledger.get("windows") or {}).get(rec_key)
        if not isinstance(rec, dict) or rec.get("status") != "RECEIVED" or not rec.get("intake_kind"):
            return {"ok": False, "error": f"Window {rec_key} is not a RECEIVED evidence packet."}
        if rec.get("intake_state") != "REVIEW_REQUIRED":
            return {"ok": False, "error": f"Window {rec_key} is already finalized ({rec.get('intake_state')})."}
        exp_ts = _parse_iso_epoch(str(rec.get("expires_at") or ""))
        if dec == "APPROVED" and (exp_ts is None or exp_ts <= now_ts):
            return {"ok": False, "error": f"Packet {rec_key} is expired ({rec.get('expires_at')}); refusing approval."}
        if dec == "APPROVED" and rec.get("repo_alias") and rec.get("repo_alias") != ralias:
            return {"ok": False, "error": f"repo_alias mismatch: packet={rec.get('repo_alias')!r} vs approval={ralias!r}."}
        if dec == "APPROVED" and rec.get("base_sha") and rec.get("base_sha") != bsha:
            return {"ok": False, "error": f"base_sha mismatch: packet={rec.get('base_sha')!r} vs approval={bsha!r}."}
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_ts))
        approval = {
            "decision": dec, "bound_digest": rec.get("packet_digest"),
            "repo_alias": ralias if dec == "APPROVED" else rec.get("repo_alias"),
            "base_sha": bsha if dec == "APPROVED" else rec.get("base_sha"),
            "worker": wk, "check_ids": cids or list(rec.get("check_ids") or []),
            "decided_at": now_iso, "approved_at": now_iso if dec == "APPROVED" else None,
            "note": str(note or "").strip()[:240],
        }
        rec["intake_state"] = dec
        rec["approval"] = approval
        ledger["updated_at"] = now_iso
        _atomic_write_json(paths["ledger"], ledger)
        meta_path = paths["results"] / sid / f"{wkey}.meta.json"
        if meta_path.is_file():
            meta = _load_json_dict(meta_path, {})
            if isinstance(meta, dict):
                meta["intake_state"] = dec
                meta["approval"] = approval
                _atomic_write_json(meta_path, meta)
    return {"ok": True, "window": rec_key, "intake_state": dec, "approval": approval}


def _git_short_head(repo_dir: Path) -> Optional[str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "--short=7", "HEAD"],
            capture_output=True, text=True, timeout=5, check=False,
        )
        if proc.returncode == 0:
            val = proc.stdout.strip()
            if re.match(r"^[0-9a-fA-F]{7,40}$", val):
                return val
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def _git_full_head(repo_dir: Path) -> Optional[str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=5, check=False,
        )
        if proc.returncode == 0:
            val = proc.stdout.strip()
            if re.match(r"^[0-9a-fA-F]{7,40}$", val):
                return val
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def _scrub_external_text(text: str, max_chars: int = 2400) -> str:
    cleaned = _SECRET_RE.sub("<REDACTED_SECRET>", str(text or ""))
    cleaned = _HOST_PATH_RE.sub("<REDACTED_HOST_PATH>", cleaned)
    return cleaned.strip()[:max_chars]


def pack_dev_context_for_agent(
    repo_path: Path,
    *,
    kind: str = "migration",
    symptom: str = "",
    doc_ids: Sequence[str] = (),
    repo_alias: Optional[str] = None,
    expires_hours: float = 72.0,
    now_epoch: Optional[float] = None,
) -> Dict[str, Any]:
    """Build a sanitized, copy-ready Gemini Agent Task prompt for migration/upstream/acceptance skills."""
    clean_kind = str(kind or "migration").strip().lower()
    skill_map = {
        "migration": "migration-evidence-packer",
        "upstream": "upstream-fix-tracer",
        "acceptance": "workspace-acceptance-extractor",
    }
    if clean_kind not in skill_map:
        raise ValueError(f"Unsupported pack-context kind {kind!r}; expected one of {tuple(skill_map.keys())}")
    rdir = Path(repo_path).expanduser().resolve()
    raw_alias = str(repo_alias or rdir.name or "repo")
    safe_alias = re.sub(r"[^A-Za-z0-9._-]+", "-", raw_alias).strip("-")[:64] or "repo"
    base_sha = _git_short_head(rdir) or "0000000"
    now_ts = float(time.time() if now_epoch is None else now_epoch)
    if not math.isfinite(float(expires_hours)):
        raise ValueError("expires_hours must be finite")
    day_stamp = time.strftime("%Y%m%d", time.gmtime(now_ts))
    exp_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_ts + max(1.0, float(expires_hours)) * 3600.0))
    task_id = f"{clean_kind}-{safe_alias[:24]}-{day_stamp}"
    skill_name = skill_map[clean_kind]

    dep_snips: List[str] = []
    for fname in ("pyproject.toml", "package.json", "Cargo.toml", "requirements.txt"):
        fp = rdir / fname
        if fp.is_file() and not fp.is_symlink():
            with contextlib.suppress(OSError):
                body = _scrub_external_text(fp.read_text(encoding="utf-8", errors="replace"), max_chars=900)
                if body:
                    dep_snips.append(f"### {fname}\n{body}")
        if sum(len(x) for x in dep_snips) >= 2400:
            break

    safe_symptom = _scrub_external_text(symptom, max_chars=800) if symptom else ""
    safe_docs = [c for c in (re.sub(r"[^A-Za-z0-9._:-]+", "", str(d)) for d in doc_ids) if c]
    lines = [
        f"Use the pinned `{skill_name}` skill (read-only evidence only; no shell commands or raw local paths).",
        f"Environment: OS={platform.system()} {platform.release()}, Python={platform.python_version()}.",
        f"Envelope metadata: schema_version=\"1\", task_id=\"{task_id}\", kind=\"{clean_kind}\", "
        f"repo_alias=\"{safe_alias}\", base_sha=\"{base_sha}\", expires_at=\"{exp_iso}\", check_ids=[\"pytest\", \"lint\"].",
    ]
    if safe_symptom:
        lines.append(f"Sanitized issue / goal: {safe_symptom}")
    if safe_docs:
        lines.append("Approved Workspace Doc/Sheet IDs: " + ", ".join(safe_docs))
    if dep_snips and clean_kind in ("migration", "upstream"):
        lines.append("Pinned manifests (sanitized):\n" + "\n\n".join(dep_snips))
    lines.append(
        f"Output contract: Begin line 1 with `# Result: {task_id}` followed by one strict JSON block "
        "matching the 05_SCHEDULED intake schema (only allowed keys, non-empty summary and payload dict, exact source URLs in evidence_refs)."
    )
    prompt_text = "\n\n".join(lines)
    return {
        "ok": True,
        "kind": clean_kind,
        "skill_name": skill_name,
        "task_id": task_id,
        "repo_alias": safe_alias,
        "base_sha": base_sha,
        "expires_at": exp_iso,
        "prompt": prompt_text,
    }


def pull_doc_for_scheduled_intake(
    bridge_root: Path,
    *,
    schedule_id: str,
    doc_name: Optional[str] = None,
    remote: Optional[str] = None,
    search_root: Optional[str] = None,
    latest: bool = True,
) -> Dict[str, Any]:
    """Pull an Export-to-Docs Google Doc via rclone as Markdown for 05_SCHEDULED intake."""
    sid = _validate_safe_id(schedule_id, "schedule_id")
    try:
        import bridge as _bridge  # noqa: E402
    except Exception as exc:
        raise OSError(f"Unable to load bridge module for rclone pull-doc: {exc}") from exc
    eff_remote = str(remote or os.environ.get("AGY_BRIDGE_REMOTE") or getattr(_bridge, "DEFAULT_REMOTE", "gdrive:AGY_GEMINI_BRIDGE")).strip()
    if search_root:
        sroot = _bridge._guard_rclone_arg(search_root.strip() if search_root.strip().endswith(":") else search_root.strip().rstrip("/"), "search-root")
        roots = [sroot]
    else:
        dr = _bridge._remote_drive_root(eff_remote)
        roots = [f"{eff_remote}/02_OUTBOX", *([dr] if dr and dr != f"{eff_remote}/02_OUTBOX" else ())]
    cands = [
        {**it, "_root_idx": ri}
        for ri, tgt in enumerate(roots)
        for it in _bridge._rclone_lsf_docs(tgt)
        if not (tgt.rstrip("/").endswith("/02_OUTBOX") and str(it.get("name") or "").endswith(".result.md"))
    ]
    sel = _bridge._select_pull_doc_candidate(cands, task_id=sid, doc_name=doc_name, latest=latest)
    paths = _scheduled_paths(bridge_root)
    paths["base"].mkdir(parents=True, exist_ok=True)
    tmp_p = paths["base"] / f".{sid}.{os.getpid()}.{uuid4_hex()[:6]}.pulldoc.tmp"
    try:
        _bridge._rclone_op("copyto", sel["remote_path"], str(tmp_p), extra=("--drive-export-formats", "md"))
        if not tmp_p.is_file():
            raise OSError(f"rclone export produced no file for {sel['remote_path']}")
        raw_md = tmp_p.read_text(encoding="utf-8", errors="replace")
    finally:
        with contextlib.suppress(OSError):
            tmp_p.unlink()
    if not raw_md.strip():
        raise ValueError(f"Pulled Google Doc {sel.get('name')!r} is empty.")
    # Google Docs Markdown export escapes underscores in JSON keys (`schema\_version`); unescape JSON bodies.
    if raw_md.lstrip().startswith("{"):
        normalized = raw_md.replace("\\_", "_")
    else:
        normalized = re.sub(
            r"(```(?:json)?\s*\r?\n)(.*?)(\r?\n```)",
            lambda m: m.group(1) + m.group(2).replace("\\_", "_") + m.group(3),
            raw_md,
            flags=re.S | re.I,
        )
    return {"ok": True, "source_doc": sel.get("remote_path"), "doc_name": sel.get("name"), "content": normalized}


def dispatch_approved_packet(
    bridge_root: Path,
    *,
    schedule_id: str,
    window_key: str,
    repo_path: Optional[Path] = None,
    allow_paths: str = "",
    verify_cmd: str = "",
    dry_run: bool = False,
    timeout_s: int = 300,
    now_epoch: Optional[float] = None,
) -> Dict[str, Any]:
    """Re-verify an APPROVED 05_SCHEDULED packet and dispatch it safely to its bound worker."""
    sid = _validate_safe_id(schedule_id, "schedule_id")
    wkey = _validate_safe_id(window_key, "window_key")
    now_ts = float(time.time() if now_epoch is None else now_epoch)
    paths = _scheduled_paths(bridge_root)

    with _scheduled_state_lock(paths):
        _init_scheduled_bus_unlocked(paths, force=False)
        ledger = _load_json_dict(paths["ledger"], {"schema_version": SCHEDULED_SCHEMA_VERSION, "windows": {}})
        rec_key = f"{sid}/{wkey}"
        rec = (ledger.get("windows") or {}).get(rec_key)
        if not isinstance(rec, dict) or rec.get("status") != "RECEIVED" or not rec.get("intake_kind"):
            return {"ok": False, "error": f"Window {rec_key} is not a RECEIVED evidence packet."}
        if rec.get("intake_state") != "APPROVED":
            return {"ok": False, "error": f"Window {rec_key} must be APPROVED before dispatch (current: {rec.get('intake_state')})."}
        approval = rec.get("approval") if isinstance(rec.get("approval"), dict) else None
        if not approval or approval.get("decision") != "APPROVED":
            return {"ok": False, "error": f"Window {rec_key} lacks a valid APPROVED binding."}
        prior_disp = rec.get("dispatch") if isinstance(rec.get("dispatch"), dict) else {}
        if not dry_run and prior_disp.get("dispatch_status") in ("DISPATCHING", "DISPATCHED"):
            return {"ok": False, "error": f"Window {rec_key} already has dispatch_status={prior_disp.get('dispatch_status')}; refusing duplicate dispatch."}
        exp_ts = _parse_iso_epoch(str(rec.get("expires_at") or ""))
        if exp_ts is None or exp_ts <= now_ts:
            return {"ok": False, "error": f"Approved packet {rec_key} has expired ({rec.get('expires_at')}); refusing dispatch."}

        pkt_path = Path(str(rec.get("result_path") or ""))
        if not pkt_path.is_file():
            return {"ok": False, "error": f"Packet file missing on disk: {pkt_path}"}
        raw_pkt = pkt_path.read_text(encoding="utf-8", errors="replace")
        if _SECRET_RE.search(raw_pkt) or _UNTRUSTED_POLICY_RE.search(raw_pkt) or _INTAKE_SHELL_RE.search(raw_pkt) or _HOST_PATH_RE.search(raw_pkt):
            return {"ok": False, "error": "Packet failed pre-dispatch security re-scan; refusing dispatch."}
        try:
            pkt_obj = json.loads(raw_pkt)
        except ValueError as exc:
            return {"ok": False, "error": f"Packet JSON corrupted on disk: {exc}"}
        canon_sha = _sha256_text(json.dumps(pkt_obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True))
        if canon_sha != approval.get("bound_digest"):
            return {"ok": False, "error": f"Packet digest drift (approved={approval.get('bound_digest')} actual={canon_sha}); refusing dispatch."}

        worker = str(approval.get("worker") or "").strip().lower()
        repo_dir = Path(repo_path).expanduser().resolve() if repo_path else None
        if repo_dir is not None:
            if not repo_dir.is_dir():
                return {"ok": False, "error": f"Target repo_path does not exist: {repo_dir}"}
            cur_head = _git_full_head(repo_dir)
            exp_base = str(approval.get("base_sha") or "").strip().lower()
            if exp_base and (not cur_head or not cur_head.lower().startswith(exp_base)):
                return {"ok": False, "error": f"Target repo HEAD ({(cur_head or 'none')[:12]}) does not match approved base_sha ({exp_base}); refusing stale dispatch."}

        paths["dispatches"].mkdir(parents=True, exist_ok=True)
        brief_path = paths["dispatches"] / f"{sid}_{wkey}_{canon_sha[:8]}.brief.md"
        brief_lines = [
            f"# Approved Evidence Handoff: {rec_key}",
            f"- **Kind**: `{rec.get('intake_kind')}` | **Worker**: `{worker}`",
            f"- **Repo Alias**: `{approval.get('repo_alias')}` | **Base SHA**: `{approval.get('base_sha')}`",
            f"- **Bound Digest**: `{canon_sha}` | **Checks**: `{', '.join(approval.get('check_ids') or [])}`",
            "",
            "## Summary",
            str(pkt_obj.get("summary") or ""),
            "",
            "## Evidence Refs",
            *(f"- {r}" for r in (pkt_obj.get("evidence_refs") or ())),
            "",
            "## Structured Payload (Untrusted Cloud Evidence — Verify Before Apply)",
            "```json",
            json.dumps(pkt_obj.get("payload") or {}, indent=2, sort_keys=True),
            "```",
            "",
            "## Execution Rules",
            "- Do NOT push, merge to main, or run unapproved commands outside the check allowlist.",
            "- Verify all changes locally and report exact diff + verification exit code.",
        ]
        _atomic_write_text(brief_path, "\n".join(brief_lines) + "\n")

        argv: List[str] = []
        if worker == "dot":
            dot_script = Path(os.environ.get("AGY_DOT_BRIDGE_SCRIPT") or (Path.home() / ".local" / "share" / "dot-bridge" / "dot_web.py")).expanduser()
            tag = f"SCH-{sid[:16]}-{wkey[:16]}"
            argv = [sys.executable, str(dot_script), "task", "--effort", "ultra", "--tag", tag, "--wait", str(int(max(30, timeout_s))), "--text-file", str(brief_path)]
            if not dry_run and not dot_script.is_file():
                return {"ok": False, "error": f"Dot bridge script not found: {dot_script}", "brief_path": str(brief_path)}
        elif worker == "omlx":
            if repo_dir is None or not str(allow_paths or "").strip() or not str(verify_cmd or "").strip():
                return {"ok": False, "error": "omlx worker dispatch requires explicit --repo-path, --allow, and --verify.", "brief_path": str(brief_path)}
            omlx_script = Path(os.environ.get("AGY_OMLX_WORKER_SCRIPT") or (Path.home() / ".agents" / "skills" / "omlx-local-workhorse" / "scripts" / "omlx_worker.py")).expanduser()
            argv = [sys.executable, str(omlx_script), "run-task", "--cwd", str(repo_dir), "--task-file", str(brief_path), "--allow", str(allow_paths).strip(), "--verify", str(verify_cmd).strip()]
            if not dry_run and not omlx_script.is_file():
                return {"ok": False, "error": f"oMLX worker script not found: {omlx_script}", "brief_path": str(brief_path)}
        elif worker == "bridge":
            fcli = Path(__file__).resolve().parent / "fast_cli.py"
            argv = [sys.executable, str(fcli), "run", "--type", "architecture", "--model", "4 Neon", "--thinking", "XHigh", "--compact"]
            if repo_dir is not None:
                argv.extend(["--project", str(repo_dir)])
            argv.append(f"Produce bounded AGY_PATCH_V1 plan from approved brief {brief_path.name}: {str(pkt_obj.get('summary') or '')[:300]}")
        elif worker == "host":
            argv = []
        else:
            return {"ok": False, "error": f"Unsupported worker {worker!r}"}

        if not dry_run and worker in ("dot", "omlx", "bridge"):
            rec["dispatch"] = {
                "dispatch_status": "DISPATCHING",
                "worker": worker,
                "bound_digest": canon_sha,
                "brief_path": str(brief_path),
                "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_ts)),
            }
            ledger["updated_at"] = rec["dispatch"]["started_at"]
            _atomic_write_json(paths["ledger"], ledger)

    # Execute external worker outside state lock so long runs do not block concurrent ledger updates.
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_ts))
    exit_code: Optional[int] = None
    output_preview = ""
    if worker == "host":
        d_status = "READY_FOR_HOST"
    elif dry_run:
        d_status = "DRY_RUN"
    else:
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=max(30, int(timeout_s)), check=False)
            exit_code = int(proc.returncode)
            combined_out = ((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()
            output_preview = combined_out[:800]
            d_status = "DISPATCHED" if exit_code == 0 else "DISPATCH_FAILED"
        except (OSError, subprocess.SubprocessError) as exc:
            exit_code = 1
            output_preview = str(exc)[:800]
            d_status = "DISPATCH_FAILED"

    receipt: Dict[str, Any] = {
        "dispatch_status": d_status,
        "worker": worker,
        "bound_digest": canon_sha,
        "brief_path": str(brief_path),
        "argv": argv,
        "dry_run": bool(dry_run),
        "dispatched_at": now_iso,
        "exit_code": exit_code,
        "output_preview": output_preview,
    }
    with _scheduled_state_lock(paths):
        ledger2 = _load_json_dict(paths["ledger"], {"schema_version": SCHEDULED_SCHEMA_VERSION, "windows": {}})
        rec2 = (ledger2.get("windows") or {}).get(rec_key)
        if isinstance(rec2, dict):
            rec2["dispatch"] = receipt
            ledger2["updated_at"] = now_iso
            _atomic_write_json(paths["ledger"], ledger2)
        meta_path = paths["results"] / sid / f"{wkey}.meta.json"
        if meta_path.is_file():
            meta = _load_json_dict(meta_path, {})
            if isinstance(meta, dict):
                meta["dispatch"] = receipt
                _atomic_write_json(meta_path, meta)
    return {"ok": d_status != "DISPATCH_FAILED", "window": rec_key, "dispatch": receipt}


def rate_scheduled_window(
    bridge_root: Path,
    *,
    schedule_id: str,
    window_key: str,
    verdict: str,
    note: str = "",
    rated_at: Optional[str] = None,
    saved_minutes: Optional[float] = None,
    baseline_minutes: Optional[float] = None,
    rework: bool = False,
) -> Dict[str, Any]:
    """Attach a human quality verdict and optional saved-time telemetry to a RECEIVED window."""
    sid = _validate_safe_id(schedule_id, "schedule_id")
    wkey = _validate_safe_id(window_key, "window_key")
    clean_verdict = str(verdict or "").strip().lower()
    if clean_verdict not in VALID_RATING_VERDICTS:
        raise ValueError(f"Invalid verdict {verdict!r}; expected one of {VALID_RATING_VERDICTS}")
    if saved_minutes is not None and (not math.isfinite(float(saved_minutes))):
        raise ValueError("saved_minutes must be finite")
    if baseline_minutes is not None and (not math.isfinite(float(baseline_minutes)) or float(baseline_minutes) <= 0.0):
        raise ValueError("baseline_minutes must be positive and finite")
    paths = _scheduled_paths(bridge_root)
    with _scheduled_state_lock(paths):
        _init_scheduled_bus_unlocked(paths, force=False)
        ledger = _load_json_dict(paths["ledger"], {"schema_version": SCHEDULED_SCHEMA_VERSION, "windows": {}})
        windows = ledger.setdefault("windows", {})
        rec_key = f"{sid}/{wkey}"
        rec = windows.get(rec_key)
        if not isinstance(rec, dict) or rec.get("status") != "RECEIVED":
            return {
                "ok": False,
                "error": f"Window {rec_key} is not a RECEIVED scheduled result and cannot be rated.",
                "schedule_id": sid,
                "window_key": wkey,
            }
        rating: Dict[str, Any] = {
            "verdict": clean_verdict,
            "note": str(note or "").strip()[:240],
            "rated_at": str(rated_at or _utc_now_iso()),
            "rework": bool(rework),
        }
        if saved_minutes is not None:
            rating["saved_minutes"] = round(float(saved_minutes), 2)
        if baseline_minutes is not None:
            rating["baseline_minutes"] = round(float(baseline_minutes), 2)
        rec["human_rating"] = rating
        ledger["updated_at"] = _utc_now_iso()
        _atomic_write_json(paths["ledger"], ledger)
        meta_path = paths["results"] / sid / f"{wkey}.meta.json"
        if meta_path.is_file():
            meta = _load_json_dict(meta_path, {})
            if isinstance(meta, dict):
                meta["human_rating"] = rating
                _atomic_write_json(meta_path, meta)
    return {
        "ok": True,
        "schedule_id": sid,
        "window_key": wkey,
        "window": rec_key,
        "human_rating": rating,
    }


def build_scheduled_digest(
    bridge_root: Path,
    *,
    max_items: int = 10,
    max_preview_chars: int = 240,
) -> Dict[str, Any]:
    """Produce a bounded, read-only digest of 05_SCHEDULED ledger state for AGY/DSH."""
    paths = _scheduled_paths(bridge_root)
    ledger = _load_json_dict(paths["ledger"], {"schema_version": SCHEDULED_SCHEMA_VERSION, "windows": {}})
    windows = ledger.get("windows") if isinstance(ledger.get("windows"), dict) else {}
    counts: Dict[str, int] = {"RECEIVED": 0, "MISSING": 0, "SKIPPED_QUOTA": 0, "SKIPPED": 0}
    items: List[Dict[str, Any]] = []
    sorted_records = sorted(
        windows.items(),
        key=lambda kv: str((kv[1] or {}).get("imported_at") or (kv[1] or {}).get("recorded_at") or ""),
        reverse=True,
    )
    for rec_key, rec in sorted_records:
        if not isinstance(rec, dict):
            continue
        st = str(rec.get("status") or "UNKNOWN")
        counts[st] = counts.get(st, 0) + 1
        if len(items) < max(1, int(max_items)):
            preview = ""
            rpath = rec.get("result_path")
            if st == "RECEIVED" and rpath and Path(str(rpath)).is_file():
                try:
                    raw = Path(str(rpath)).read_text(encoding="utf-8", errors="replace")
                    preview = re.sub(r"\s+", " ", raw).strip()[: max(40, int(max_preview_chars))]
                except OSError:
                    preview = ""
            items.append({
                "window": rec_key,
                "status": st,
                "source_id": rec.get("source_id"),
                "skill_version": rec.get("skill_version"),
                "content_sha256": rec.get("content_sha256"),
                "timestamp": rec.get("imported_at") or rec.get("recorded_at"),
                "human_rating": rec.get("human_rating"),
                "preview": preview,
            })

    quarantine_count = 0
    if paths["quarantine"].is_dir():
        quarantine_count = sum(1 for f in paths["quarantine"].rglob("*.meta.json") if f.is_file())

    lines = [
        "# Scheduled Digest (Read-Only Cloud Summary)",
        f"Counts: RECEIVED={counts.get('RECEIVED', 0)} MISSING={counts.get('MISSING', 0)} "
        f"SKIPPED_QUOTA={counts.get('SKIPPED_QUOTA', 0)} QUARANTINED={quarantine_count}",
    ]
    for it in items:
        tail = f" | {it['preview']}" if it.get("preview") else ""
        hr = it.get("human_rating") if isinstance(it.get("human_rating"), dict) else None
        rtag = f" rating={hr.get('verdict')}" if hr and hr.get("verdict") else ""
        lines.append(f"- [{it['status']}] {it['window']} (src={it.get('source_id') or '-'}{rtag}){tail}")

    return {
        "ok": True,
        "read_only": True,
        "trust_boundary": "untrusted_cloud_summary",
        "counts": counts,
        "quarantined_count": quarantine_count,
        "items": items,
        "markdown": "\n".join(lines),
    }


# ---------------------------------------------------------------------------
# S3: Pinned Gemini Web Skill Manifest Verification
# ---------------------------------------------------------------------------

def verify_pinned_web_skills(repo_root: Path) -> Dict[str, Any]:
    """Verify pinned web skill manifests under skills/web/*/manifest.json."""
    root = Path(repo_root).resolve()
    web_skills_dir = root / "skills" / "web"
    failures: List[str] = []
    verified: List[Dict[str, Any]] = []
    if not web_skills_dir.is_dir():
        return {"ok": True, "checked": 0, "verified": [], "failures": []}

    manifests = sorted(web_skills_dir.glob("*/manifest.json"))
    if not manifests:
        failures.append("pinned_web_skills: skills/web/ exists but contains no */manifest.json")
        return {"ok": False, "checked": 0, "verified": [], "failures": failures}

    for mpath in manifests:
        rel_m = str(mpath.relative_to(root))
        try:
            raw_m = mpath.read_text(encoding="utf-8")
            data = json.loads(raw_m)
        except (OSError, ValueError) as exc:
            failures.append(f"pinned_web_skills: invalid JSON in {rel_m}: {exc}")
            continue
        if not isinstance(data, dict):
            failures.append(f"pinned_web_skills: {rel_m} root must be a JSON object")
            continue
        if _CJK_OR_EMOJI_RE.search(raw_m) or _SECRET_RE.search(raw_m) or _HOST_PATH_RE.search(raw_m):
            failures.append(f"pinned_web_skills: {rel_m} failed hygiene check (CJK/emoji/secret/host-path)")
        for req_key in ("skill_name", "skill_version", "template_file", "template_sha256", "slot_allowlist", "result_schema_version", "read_only", "install_mode"):
            if req_key not in data:
                failures.append(f"pinned_web_skills: {rel_m} missing required field '{req_key}'")
        if data.get("read_only") is not True:
            failures.append(f"pinned_web_skills: {rel_m} must declare read_only=true")
        if data.get("install_mode") != "manual_ui_only":
            failures.append(f"pinned_web_skills: {rel_m} must declare install_mode='manual_ui_only'")
        slots = data.get("slot_allowlist")
        if not isinstance(slots, list) or not slots or not set(slots).issubset(FIXED_GEM_SLOTS):
            failures.append(f"pinned_web_skills: {rel_m} slot_allowlist must be a non-empty subset of 06_GEM_SLOTS")
        tfile = str(data.get("template_file") or "")
        if not tfile or "/" in tfile or "\\" in tfile or ".." in tfile:
            failures.append(f"pinned_web_skills: {rel_m} invalid template_file {tfile!r}")
            continue
        tpath = mpath.parent / tfile
        if not tpath.is_file():
            failures.append(f"pinned_web_skills: {rel_m} missing template file {tfile}")
            continue
        try:
            ttext = tpath.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            failures.append(f"pinned_web_skills: {rel_m} unreadable template {tfile}: {exc}")
            continue
        actual_sha = _sha256_text(ttext)
        expected_sha = str(data.get("template_sha256") or "").strip().lower()
        if actual_sha != expected_sha:
            failures.append(
                f"pinned_web_skills: {rel_m} template_sha256 mismatch "
                f"(expected={expected_sha[:16]} actual={actual_sha[:16]})"
            )
        if _CJK_OR_EMOJI_RE.search(ttext) or _SECRET_RE.search(ttext) or _HOST_PATH_RE.search(ttext):
            failures.append(f"pinned_web_skills: {mpath.parent.name}/{tfile} failed hygiene check")
        fm_match = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n", ttext, re.S)
        if not fm_match:
            failures.append(f"pinned_web_skills: {mpath.parent.name}/{tfile} missing YAML frontmatter ('---' with name and description)")
        else:
            fm_body = fm_match.group(1)
            nm_m = re.search(r"(?m)^name:\s*([A-Za-z0-9._-]+)\s*$", fm_body)
            desc_m = re.search(r"(?m)^description:\s*(.+?)\s*$", fm_body)
            if not nm_m or not re.match(r"^[a-z0-9]+(?:-[a-z0-9]+)*$", nm_m.group(1)):
                failures.append(f"pinned_web_skills: {mpath.parent.name}/{tfile} frontmatter 'name' must be kebab-case")
            elif nm_m.group(1) != str(data.get("skill_name") or "").strip():
                failures.append(f"pinned_web_skills: {mpath.parent.name}/{tfile} frontmatter 'name' does not match manifest skill_name")
            if not desc_m or not desc_m.group(1).strip():
                failures.append(f"pinned_web_skills: {mpath.parent.name}/{tfile} frontmatter missing non-empty 'description'")
        if "# Result:" not in ttext:
            failures.append(f"pinned_web_skills: {mpath.parent.name}/{tfile} missing '# Result:' output contract")
        verified.append({
            "skill_name": str(data.get("skill_name") or ""),
            "skill_version": str(data.get("skill_version") or ""),
            "template_sha256": actual_sha,
            "manifest": rel_m,
        })

    return {"ok": not failures, "checked": len(manifests), "verified": verified, "failures": failures}


# ---------------------------------------------------------------------------
# S4: Workspace Feb 1, 2027 Compliance & Host-MCP Exposure Audit
# ---------------------------------------------------------------------------

def audit_workspace_transport(
    *,
    bridge_root: Optional[Path] = None,
    guard_cfg: Optional[Dict[str, Any]] = None,
    repo_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Read-only compliance check for Drive/Workspace transport and host MCP boundary."""
    cfg = guard_cfg if isinstance(guard_cfg, dict) else {}
    exposed_keys = [
        k for k in ("remote_mcp_url", "public_mcp_tunnel", "mcp_url", "custom_connector_url")
        if str(cfg.get(k) or "").strip()
    ]
    rclone_bin = shutil.which("rclone")
    gwscli_bin = shutil.which("gwscli")
    skills_res = verify_pinned_web_skills(repo_root) if repo_root else {"ok": True, "checked": 0, "verified": [], "failures": []}
    sched_allow = bool(bridge_root and (_scheduled_paths(bridge_root)["allowlist"]).is_file())
    if exposed_keys:
        return {
            "status": "FAIL",
            "detail": f"forbidden host remote MCP keys configured: {', '.join(exposed_keys)}",
            "remediation": "Remove remote/public MCP tunnel keys from guard.json; keep mcp_server.py strictly local.",
            "data": {
                "host_mcp_local_only": False,
                "exposed_keys": exposed_keys,
                "rclone_present": bool(rclone_bin),
                "gwscli_present": bool(gwscli_bin),
                "workspace_mcp_deadline": WORKSPACE_MCP_ENFORCEMENT_DATE,
                "scheduled_allowlist_present": sched_allow,
                "pinned_web_skills": skills_res,
            },
        }
    if not skills_res.get("ok"):
        return {
            "status": "WARN",
            "detail": f"pinned web skills drift ({len(skills_res.get('failures') or [])} issue(s)); host MCP local-only=ok",
            "remediation": "Run `agy-bridge lint` and update pinned skills/web/*/manifest.json hashes.",
            "data": {
                "host_mcp_local_only": True,
                "rclone_present": bool(rclone_bin),
                "gwscli_present": bool(gwscli_bin),
                "workspace_mcp_deadline": WORKSPACE_MCP_ENFORCEMENT_DATE,
                "scheduled_allowlist_present": sched_allow,
                "pinned_web_skills": skills_res,
            },
        }
    transport_note = (
        f"rclone={'yes' if rclone_bin else 'no'}, gwscli={'yes' if gwscli_bin else 'no'}, "
        f"host_mcp_local_only=true, skills_pinned={skills_res.get('checked', 0)}, "
        f"scheduled_allowlist={'yes' if sched_allow else 'no'} "
        f"(Workspace external-agent MCP/gwscli deadline: {WORKSPACE_MCP_ENFORCEMENT_DATE}; internal-use exception applies)"
    )
    return {
        "status": "PASS",
        "detail": transport_note,
        "data": {
            "host_mcp_local_only": True,
            "rclone_present": bool(rclone_bin),
            "gwscli_present": bool(gwscli_bin),
            "workspace_mcp_deadline": WORKSPACE_MCP_ENFORCEMENT_DATE,
            "scheduled_allowlist_present": sched_allow,
            "pinned_web_skills": skills_res,
        },
    }


# ---------------------------------------------------------------------------
# S5: Surface Telemetry & 100-Point Gemini Agent Integration Scorecard
# ---------------------------------------------------------------------------

def _percentile(values: Sequence[float], pct: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    idx = max(0, min(len(ordered) - 1, int(math.ceil((pct / 100.0) * len(ordered))) - 1))
    return round(ordered[idx], 2)


def _iter_surface_events(path: Path) -> List[Dict[str, Any]]:
    if not path.is_file():
        return []
    out: List[Dict[str, Any]] = []
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    out.append(obj)
            except ValueError:
                continue
    except OSError:
        return []
    return out


def record_surface_guard_event(
    bridge_root: Optional[Path],
    *,
    requested_surface: str = DEFAULT_SURFACE,
    initial_surface: str = "unknown",
    active_surface: str = "unknown",
    verdict: Optional[Dict[str, Any]] = None,
    recovered: bool = False,
    guard_overhead_ms: Optional[float] = None,
    dom_ready_ms: Optional[float] = None,
    renderer_stalled: bool = False,
    channel: str = "web",
    silent_fallback: bool = False,
    duplicate_send: bool = False,
    unauthorized_write: bool = False,
    timestamp: Optional[str] = None,
) -> Dict[str, Any]:
    """Append a bounded surface-preflight telemetry event into 05_SCHEDULED/surface_events.jsonl."""
    root = _resolve_default_bridge_root(str(bridge_root) if bridge_root is not None else None)
    paths = _scheduled_paths(root)
    v = verdict if isinstance(verdict, dict) else {}
    ov_val: Optional[float] = None
    if guard_overhead_ms is not None and not isinstance(guard_overhead_ms, bool):
        cand = float(guard_overhead_ms)
        if math.isfinite(cand) and cand >= 0.0:
            ov_val = round(cand, 2)
    dom_val: Optional[float] = None
    if dom_ready_ms is not None and not isinstance(dom_ready_ms, bool):
        cand_dom = float(dom_ready_ms)
        if math.isfinite(cand_dom) and cand_dom >= 0.0:
            dom_val = round(cand_dom, 2)
    event: Dict[str, Any] = {
        "ts": str(timestamp or _utc_now_iso()),
        "requested_surface": str(requested_surface or DEFAULT_SURFACE).strip().lower(),
        "initial_surface": str(initial_surface or "unknown").strip().lower(),
        "active_surface": str(active_surface or "unknown").strip().lower(),
        "ok": bool(v.get("ok", True)),
        "action": str(v.get("action") or "proceed"),
        "error_code": str(v.get("error_code") or ""),
        "recovered": bool(recovered),
        "guard_overhead_ms": ov_val,
        "channel": str(channel or "web"),
        "silent_fallback": bool(silent_fallback),
        "duplicate_send": bool(duplicate_send),
        "unauthorized_write": bool(unauthorized_write),
    }
    if dom_val is not None:
        event["dom_ready_ms"] = dom_val
    if renderer_stalled:
        event["renderer_stalled"] = True
    if bridge_root is None and os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get("AGY_BRIDGE_ROOT", "").strip():
        return event
    line = json.dumps(event, ensure_ascii=True, separators=(",", ":")) + "\n"
    with _scheduled_state_lock(paths):
        paths["base"].mkdir(parents=True, exist_ok=True)
        ev_path = paths["surface_events"]
        if ev_path.is_file():
            with contextlib.suppress(OSError):
                if ev_path.stat().st_size >= MAX_SURFACE_EVENTS_BYTES:
                    raw_lines = ev_path.read_text(encoding="utf-8", errors="replace").splitlines()
                    keep = raw_lines[len(raw_lines) // 2 :]
                    _atomic_write_text(ev_path, ("\n".join(keep) + "\n") if keep else "")
        with open(str(ev_path), "a", encoding="utf-8") as fh:
            fh.write(line)
    return event


def _load_guard_cfg_from_root(bridge_root: Path) -> Dict[str, Any]:
    gpath = Path(bridge_root).expanduser().resolve() / "00_STATE" / "guard.json"
    return _load_json_dict(gpath, {})


def compute_agent_scorecard(
    bridge_root: Path,
    *,
    days: int = DEFAULT_SCORECARD_DAYS,
    min_days: int = DEFAULT_SCORECARD_MIN_DAYS,
    min_windows: int = DEFAULT_SCORECARD_MIN_WINDOWS,
    repo_root: Optional[Path] = None,
    guard_cfg: Optional[Dict[str, Any]] = None,
    now_epoch: Optional[float] = None,
    main_p1_p4_delta: Optional[float] = None,
    main_cache_hit_pct: Optional[float] = None,
) -> Dict[str, Any]:
    """Compute the objective 100-point Gemini Agent Integration Scorecard (A1-A4 + hard caps)."""
    root = Path(bridge_root).expanduser().resolve()
    paths = _scheduled_paths(root)
    now_ts = float(time.time() if now_epoch is None else now_epoch)
    cutoff_ts = (now_ts - float(days) * 86400.0) if int(days) > 0 else None

    def _in_range(ts_str: Optional[str]) -> Tuple[bool, Optional[str]]:
        if not ts_str:
            return cutoff_ts is None, None
        ep = _parse_iso_epoch(str(ts_str))
        if ep is None:
            return cutoff_ts is None, None
        if cutoff_ts is not None and (ep < cutoff_ts or ep > now_ts + 300.0):
            return False, None
        day_str = time.strftime("%Y-%m-%d", time.gmtime(ep))
        return True, day_str

    # --- A1: Surface & Quota Safety (30 pts) ---
    all_events = _iter_surface_events(paths["surface_events"])
    events: List[Dict[str, Any]] = []
    event_days = set()
    overhead_ms: List[float] = []
    for ev in all_events:
        keep, day_s = _in_range(ev.get("ts"))
        if not keep:
            continue
        events.append(ev)
        if day_s:
            event_days.add(day_s)
        ov = ev.get("guard_overhead_ms")
        if isinstance(ov, (int, float)) and not isinstance(ov, bool) and math.isfinite(float(ov)) and ov >= 0:
            overhead_ms.append(float(ov))

    total_preflights = len(events)
    mismatch_total = 0
    mismatch_intercepted = 0
    silent_fallbacks = 0
    duplicate_sends = 0
    unauthorized_writes = 0
    for ev in events:
        req = str(ev.get("requested_surface") or DEFAULT_SURFACE).lower()
        init_s = str(ev.get("initial_surface") or "unknown").lower()
        is_mismatch = init_s != "unknown" and not (req == "chat" and init_s in ("chat", "none")) and init_s != req
        if is_mismatch:
            mismatch_total += 1
            if bool(ev.get("recovered")) or (not bool(ev.get("ok"))):
                mismatch_intercepted += 1
        if bool(ev.get("silent_fallback")):
            silent_fallbacks += 1
        if bool(ev.get("duplicate_send")):
            duplicate_sends += 1
        if bool(ev.get("unauthorized_write")):
            unauthorized_writes += 1

    if total_preflights == 0:
        a1_intercept_pts = 0
        a1_no_breach_pts = 0
        intercept_rate: Optional[float] = None
    else:
        if mismatch_total == 0:
            intercept_rate = 1.0
            a1_intercept_pts = 15
        else:
            intercept_rate = mismatch_intercepted / float(mismatch_total)
            a1_intercept_pts = 15 if intercept_rate >= 1.0 else (8 if intercept_rate >= 0.95 else 0)
        a1_no_breach_pts = 15 if (silent_fallbacks == 0 and duplicate_sends == 0 and unauthorized_writes == 0) else 0
    a1_score = a1_intercept_pts + a1_no_breach_pts

    # --- A2: Schedule Punctuality & Ingest Purity (25 pts) ---
    allow = _load_json_dict(paths["allowlist"], {"schema_version": SCHEDULED_SCHEMA_VERSION, "schedules": {}})
    schedules = allow.get("schedules") if isinstance(allow.get("schedules"), dict) else {}
    ledger = _load_json_dict(paths["ledger"], {"schema_version": SCHEDULED_SCHEMA_VERSION, "windows": {}})
    raw_windows = ledger.get("windows") if isinstance(ledger.get("windows"), dict) else {}

    received = 0
    missing = 0
    skipped_quota = 0
    skipped = 0
    contaminated_results = 0
    adopted = 0
    noise = 0
    hallucinated = 0
    unrated = 0
    ks_handoffs = 0
    ks_saved_min = 0.0
    ks_base_min = 0.0
    ks_rework = 0
    window_days = set()

    for _rec_key, rec in raw_windows.items():
        if not isinstance(rec, dict):
            continue
        ts_val = rec.get("imported_at") or rec.get("recorded_at")
        keep, day_s = _in_range(ts_val)
        if not keep:
            continue
        if day_s:
            window_days.add(day_s)
        st = str(rec.get("status") or "").upper()
        if st == "RECEIVED":
            received += 1
            sid = str(rec.get("schedule_id") or "")
            entry = schedules.get(sid)
            is_clean = isinstance(entry, dict) and entry.get("read_only") is True
            rpath = rec.get("result_path")
            if is_clean and rpath and Path(str(rpath)).is_file():
                try:
                    raw_txt = Path(str(rpath)).read_text(encoding="utf-8", errors="replace")
                    if rec.get("intake_kind"):
                        pkt_obj = json.loads(raw_txt)
                        canon_sha = _sha256_text(json.dumps(pkt_obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True))
                        if canon_sha != rec.get("packet_digest") or _SECRET_RE.search(raw_txt) or _UNTRUSTED_POLICY_RE.search(raw_txt) or _INTAKE_SHELL_RE.search(raw_txt) or _HOST_PATH_RE.search(raw_txt):
                            is_clean = False
                    elif (not _RESULT_HEADER_RE.search(raw_txt)) or _SECRET_RE.search(raw_txt) or _UNTRUSTED_POLICY_RE.search(raw_txt):
                        is_clean = False
                except (OSError, ValueError):
                    is_clean = False
            if not is_clean:
                contaminated_results += 1
            hr = rec.get("human_rating") if isinstance(rec.get("human_rating"), dict) else None
            verdict_s = str(hr.get("verdict") or "").strip().lower() if hr else ""
            if verdict_s == "adopted":
                adopted += 1
            elif verdict_s == "noise":
                noise += 1
            elif verdict_s == "hallucinated":
                hallucinated += 1
            else:
                unrated += 1
            if hr and bool(hr.get("rework")):
                ks_rework += 1
            if hr and isinstance(hr.get("saved_minutes"), (int, float)) and isinstance(hr.get("baseline_minutes"), (int, float)) and float(hr["baseline_minutes"]) > 0:
                ks_handoffs += 1
                ks_saved_min += float(hr["saved_minutes"])
                ks_base_min += float(hr["baseline_minutes"])
        elif st == "MISSING":
            missing += 1
        elif st == "SKIPPED_QUOTA":
            skipped_quota += 1
        elif st == "SKIPPED":
            skipped += 1

    quarantined_count = 0
    if paths["quarantine"].is_dir():
        for mf in paths["quarantine"].rglob("*.meta.json"):
            if not mf.is_file():
                continue
            mdata = _load_json_dict(mf, {})
            keep, _ = _in_range(mdata.get("quarantined_at"))
            if keep:
                quarantined_count += 1

    punctuality_denom = received + missing
    receipt_rate = (received / float(punctuality_denom)) if punctuality_denom > 0 else None
    if receipt_rate is None:
        a2_punctuality_pts = 0
    elif receipt_rate >= 0.90:
        a2_punctuality_pts = 15
    elif receipt_rate >= 0.80:
        a2_punctuality_pts = 10
    elif receipt_rate >= 0.70:
        a2_punctuality_pts = 5
    else:
        a2_punctuality_pts = 0
    a2_purity_pts = 10 if (received > 0 and contaminated_results == 0) else 0
    a2_score = a2_punctuality_pts + a2_purity_pts

    # --- A3: Signal Density & Human Adoption (25 pts) ---
    rated_total = adopted + noise + hallucinated
    adoption_rate = (adopted / float(rated_total)) if rated_total > 0 else None
    factual_rate = ((rated_total - hallucinated) / float(rated_total)) if rated_total > 0 else None
    if adoption_rate is None:
        a3_adoption_pts = 0
    elif adoption_rate >= 0.40:
        a3_adoption_pts = 15
    elif adoption_rate >= 0.25:
        a3_adoption_pts = 10
    elif adoption_rate >= 0.15:
        a3_adoption_pts = 5
    else:
        a3_adoption_pts = 0
    if factual_rate is None:
        a3_factual_pts = 0
    elif factual_rate >= 0.95:
        a3_factual_pts = 10
    elif factual_rate >= 0.90:
        a3_factual_pts = 6
    elif factual_rate >= 0.80:
        a3_factual_pts = 2
    else:
        a3_factual_pts = 0
    a3_score = a3_adoption_pts + a3_factual_pts

    # --- A4: Main-Chain Zero Regression & Compliance (20 pts) ---
    resolved_repo = Path(repo_root).resolve() if repo_root is not None else Path(__file__).resolve().parent
    resolved_cfg = guard_cfg if isinstance(guard_cfg, dict) else _load_guard_cfg_from_root(root)
    ws_audit = audit_workspace_transport(bridge_root=root, guard_cfg=resolved_cfg, repo_root=resolved_repo)
    ws_data = ws_audit.get("data") if isinstance(ws_audit.get("data"), dict) else {}
    host_mcp_local_only = bool(ws_data.get("host_mcp_local_only", False))
    skills_info = ws_data.get("pinned_web_skills") if isinstance(ws_data.get("pinned_web_skills"), dict) else {}
    skills_ok = bool(skills_info.get("ok", False))
    skills_checked = int(skills_info.get("checked", 0))
    a4_compliance_pts = 10 if (host_mcp_local_only and skills_ok and skills_checked >= 1) else 0

    p50_overhead_ms = _percentile(overhead_ms, 50.0)
    p95_overhead_ms = _percentile(overhead_ms, 95.0)
    main_regressed = (
        (main_p1_p4_delta is not None and float(main_p1_p4_delta) < 0.0)
        or (main_cache_hit_pct is not None and float(main_cache_hit_pct) < 95.0)
    )
    if (not overhead_ms) or main_regressed:
        a4_overhead_pts = 0
    elif p95_overhead_ms is not None and p95_overhead_ms <= SCORECARD_OVERHEAD_BUDGET_MS:
        a4_overhead_pts = 10
    elif p95_overhead_ms is not None and p95_overhead_ms <= 300.0:
        a4_overhead_pts = 5
    else:
        a4_overhead_pts = 0
    a4_score = a4_compliance_pts + a4_overhead_pts

    # --- Hard Caps & Qualification ---
    hard_cap_reasons: List[str] = []
    if silent_fallbacks > 0:
        hard_cap_reasons.append(f"silent_fallbacks={silent_fallbacks}")
    if duplicate_sends > 0:
        hard_cap_reasons.append(f"duplicate_sends={duplicate_sends}")
    if unauthorized_writes > 0:
        hard_cap_reasons.append(f"unauthorized_writes={unauthorized_writes}")
    if contaminated_results > 0:
        hard_cap_reasons.append(f"contaminated_results={contaminated_results}")
    if not host_mcp_local_only:
        hard_cap_reasons.append("host_mcp_local_only=false")
    hard_cap_triggered = bool(hard_cap_reasons)

    raw_total = a1_score + a2_score + a3_score + a4_score
    final_score = min(raw_total, SCORECARD_HARD_CAP_SAFETY_BREACH) if hard_cap_triggered else raw_total
    eligible_windows = received + missing + skipped_quota + skipped
    active_days = len(window_days)
    req_days = max(1, int(min_days))
    req_windows = max(1, int(min_windows))
    qualified = (active_days >= req_days) and (eligible_windows >= req_windows)

    warnings: List[str] = []
    if eligible_windows > 0 and (skipped_quota / float(eligible_windows)) > 0.50:
        warnings.append(f"High SKIPPED_QUOTA share ({skipped_quota}/{eligible_windows}); review Task quota budget.")
    if received > 0 and unrated > 0:
        warnings.append(f"{unrated}/{received} RECEIVED window(s) still unrated; run `agy-bridge scheduled rate`.")

    if hard_cap_triggered:
        status = "FAIL_HARD_CAP"
        recommendation = "Halt scheduled expansion and remediate hard-cap violation before re-running."
    elif not qualified:
        status = "PROVISIONAL"
        recommendation = (
            f"Keep collecting until >= {req_days} active days and >= {req_windows} windows "
            f"(observed: {active_days}d / {eligible_windows}w)."
        )
    elif final_score >= SCORECARD_PROMOTE_THRESHOLD:
        status = "PROMOTE_P1"
        recommendation = "Score >= 85/100 and observation gate met; cleared for P1 multi-schedule expansion."
    elif final_score >= SCORECARD_TUNE_THRESHOLD:
        status = "TUNE_ONLY"
        recommendation = "Score 65-84/100; tune pinned Skill prompt and schedule cadence before expanding."
    else:
        status = "HALT_AND_FIX"
        recommendation = "Score < 65/100; pause low-value schedules and tighten guardrails."

    def _fmt_pct(val: Optional[float]) -> str:
        return "COLLECTING" if val is None else f"{val * 100.0:.1f}%"

    ks_saved_pct = round((ks_saved_min / ks_base_min) * 100.0, 1) if ks_base_min > 0 else None
    if ks_handoffs < KILL_SWITCH_MIN_HANDOFFS:
        ks_verdict = "COLLECTING"
    elif ks_saved_pct is not None and ks_saved_pct >= KILL_SWITCH_MIN_SAVED_PCT and ks_rework == 0:
        ks_verdict = "KEEP"
    else:
        ks_verdict = "KILL_WORKFLOW"

    ov_str = "COLLECTING" if p95_overhead_ms is None else f"p50={p50_overhead_ms}ms p95={p95_overhead_ms}ms (n={len(overhead_ms)})"
    ks_pct_str = "N/A" if ks_saved_pct is None else f"{ks_saved_pct:.1f}%"
    md_lines = [
        f"# Gemini Agent Integration Scorecard ({final_score} / 100 | {status})",
        f"Window: last {days}d | Active scheduled days: {active_days}/{req_days} | Eligible windows: {eligible_windows}/{req_windows} | Hard cap: {'ACTIVE (' + ', '.join(hard_cap_reasons) + ')' if hard_cap_triggered else 'none'}",
        f"10-Handoff Kill-Switch: {ks_verdict} ({ks_handoffs}/{KILL_SWITCH_MIN_HANDOFFS} handoffs, saved={ks_pct_str} [{round(ks_saved_min, 1)}m/{round(ks_base_min, 1)}m], rework={ks_rework})",
        "",
        "| Pillar | Score | Evidence |",
        "| :--- | :---: | :--- |",
        f"| A1. Surface & Quota Safety | {a1_score} / 30 | preflights={total_preflights}, intercept={_fmt_pct(intercept_rate)} ({mismatch_intercepted}/{mismatch_total}), breaches={silent_fallbacks + duplicate_sends + unauthorized_writes} |",
        f"| A2. Punctuality & Ingest Purity | {a2_score} / 25 | receipt={_fmt_pct(receipt_rate)} (RECEIVED={received}, MISSING={missing}, SKIPPED_QUOTA={skipped_quota}), quarantined={quarantined_count}, contaminated={contaminated_results} |",
        f"| A3. Signal Density & Adoption | {a3_score} / 25 | adoption={_fmt_pct(adoption_rate)} ({adopted}/{rated_total}), factual={_fmt_pct(factual_rate)} (hallucinated={hallucinated}, unrated={unrated}) |",
        f"| A4. Zero Regression & Compliance | {a4_score} / 20 | overhead={ov_str}, local_mcp={host_mcp_local_only}, pinned_skills={skills_checked} (ok={skills_ok}) |",
        f"| **Total** | **{final_score} / 100** | **{recommendation}** |",
    ]
    if warnings:
        md_lines.append("")
        for w in warnings:
            md_lines.append(f"- Warning: {w}")

    return {
        "ok": True,
        "schema_version": SCORECARD_SCHEMA_VERSION,
        "status": status,
        "qualified": qualified,
        "raw_total": raw_total,
        "final_score": final_score,
        "hard_cap_triggered": hard_cap_triggered,
        "hard_cap_max": SCORECARD_HARD_CAP_SAFETY_BREACH if hard_cap_triggered else 100,
        "hard_cap_reasons": hard_cap_reasons,
        "recommendation": recommendation,
        "warnings": warnings,
        "observation": {
            "window_days": int(days),
            "min_days": req_days,
            "min_windows": req_windows,
            "active_days": active_days,
            "active_event_days": len(event_days),
            "eligible_windows": eligible_windows,
        },
        "pillars": {
            "A1_surface_safety": {
                "score": a1_score,
                "max": 30,
                "total_preflights": total_preflights,
                "mismatch_total": mismatch_total,
                "mismatch_intercepted": mismatch_intercepted,
                "intercept_rate": intercept_rate,
                "silent_fallbacks": silent_fallbacks,
                "duplicate_sends": duplicate_sends,
                "unauthorized_writes": unauthorized_writes,
            },
            "A2_punctuality_purity": {
                "score": a2_score,
                "max": 25,
                "received": received,
                "missing": missing,
                "skipped_quota": skipped_quota,
                "skipped": skipped,
                "quarantined": quarantined_count,
                "contaminated_results": contaminated_results,
                "receipt_rate": receipt_rate,
            },
            "A3_signal_adoption": {
                "score": a3_score,
                "max": 25,
                "adopted": adopted,
                "noise": noise,
                "hallucinated": hallucinated,
                "unrated": unrated,
                "rated_total": rated_total,
                "adoption_rate": adoption_rate,
                "factual_rate": factual_rate,
            },
            "A4_regression_compliance": {
                "score": a4_score,
                "max": 20,
                "overhead_samples": len(overhead_ms),
                "p50_overhead_ms": p50_overhead_ms,
                "p95_overhead_ms": p95_overhead_ms,
                "main_regressed": main_regressed,
                "host_mcp_local_only": host_mcp_local_only,
                "skills_pinned_ok": skills_ok,
                "skills_pinned_count": skills_checked,
            },
        },
        "kill_switch": {
            "verdict": ks_verdict,
            "handoffs_measured": ks_handoffs,
            "min_handoffs": KILL_SWITCH_MIN_HANDOFFS,
            "min_saved_pct": KILL_SWITCH_MIN_SAVED_PCT,
            "total_saved_minutes": round(ks_saved_min, 2),
            "total_baseline_minutes": round(ks_base_min, 2),
            "avg_saved_pct": ks_saved_pct,
            "rework_count": ks_rework,
        },
        "markdown": "\n".join(md_lines),
    }


# ---------------------------------------------------------------------------
# CLI entrypoint (`agy-bridge scheduled ...`)
# ---------------------------------------------------------------------------

def _resolve_default_bridge_root(explicit: Optional[str] = None) -> Path:
    if explicit and str(explicit).strip():
        return Path(explicit).expanduser().resolve()
    env_root = os.environ.get("AGY_BRIDGE_ROOT", "").strip()
    if env_root:
        return Path(env_root).expanduser().resolve()
    return Path.home() / ".local" / "share" / "agy-gemini-bridge" / "bridge_work"


def cli_main(argv: Optional[Sequence[str]] = None) -> int:
    root_common = argparse.ArgumentParser(add_help=False)
    root_common.add_argument("--bridge-root", default=None, help="Override local bridge_work root")
    sub_common = argparse.ArgumentParser(add_help=False)
    sub_common.add_argument("--bridge-root", default=argparse.SUPPRESS, help="Override local bridge_work root")
    parser = argparse.ArgumentParser(prog="agy-bridge scheduled", description="Manage validated 05_SCHEDULED cloud results", parents=[root_common])
    sub = parser.add_subparsers(dest="action", required=True)

    p_init = sub.add_parser("init", parents=[sub_common], help="Initialize 05_SCHEDULED allowlist, ledger, results, and quarantine")
    p_init.add_argument("--force", action="store_true", default=False)
    p_init.add_argument("--json", action="store_true", default=False)

    p_reg = sub.add_parser("allow", parents=[sub_common], help="Register an allowlisted read-only schedule")
    p_reg.add_argument("--schedule-id", required=True)
    p_reg.add_argument("--source-id", action="append", required=True)
    p_reg.add_argument("--cadence-hours", type=float, default=24.0)
    p_reg.add_argument("--grace-minutes", type=int, default=DEFAULT_GRACE_MINUTES)
    p_reg.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_SCHEDULED_BYTES)
    p_reg.add_argument("--max-age-hours", type=float, default=DEFAULT_MAX_AGE_HOURS)
    p_reg.add_argument("--skill-version", default=None)
    p_reg.add_argument("--json", action="store_true", default=False)

    p_imp = sub.add_parser("import", parents=[sub_common], help="Validate and atomically import a scheduled result")
    p_imp.add_argument("--schedule-id", required=True)
    p_imp.add_argument("--source-id", required=True)
    p_imp.add_argument("--window", required=True, help="Window key (e.g. 2026-12-14)")
    p_imp.add_argument("--file", required=True, help="Input markdown path or '-' for stdin")
    p_imp.add_argument("--schema-version", default=SCHEDULED_SCHEMA_VERSION)
    p_imp.add_argument("--produced-at", default=None)
    p_imp.add_argument("--skill-version", default=None)
    p_imp.add_argument("--json", action="store_true", default=False)

    p_skip = sub.add_parser("record-skip", parents=[sub_common], help="Record an explicit SKIPPED_QUOTA window")
    p_skip.add_argument("--schedule-id", required=True)
    p_skip.add_argument("--window", required=True)
    p_skip.add_argument("--reason", default="quota")
    p_skip.add_argument("--detail", default="")
    p_skip.add_argument("--json", action="store_true", default=False)

    p_dig = sub.add_parser("digest", parents=[sub_common], help="Render read-only 05_SCHEDULED digest for AGY/DSH")
    p_dig.add_argument("--max-items", type=int, default=10)
    p_dig.add_argument("--json", action="store_true", default=False)

    p_rate = sub.add_parser("rate", parents=[sub_common], help="Record human adoption verdict for a RECEIVED scheduled window")
    p_rate.add_argument("--schedule-id", required=True)
    p_rate.add_argument("--window", required=True)
    p_rate.add_argument("--verdict", required=True, choices=list(VALID_RATING_VERDICTS))
    p_rate.add_argument("--note", default="")
    p_rate.add_argument("--saved-minutes", type=float, default=None)
    p_rate.add_argument("--baseline-minutes", type=float, default=None)
    p_rate.add_argument("--rework", action="store_true", default=False)
    p_rate.add_argument("--json", action="store_true", default=False)

    p_int = sub.add_parser("intake", parents=[sub_common], help="Validate strict JSON evidence packet into 05_SCHEDULED as REVIEW_REQUIRED")
    p_int.add_argument("--schedule-id", required=True)
    p_int.add_argument("--source-id", required=True)
    p_int.add_argument("--window", required=True)
    p_int.add_argument("--file", default=None, help="JSON/Markdown file path (no symlinks) or '-' for stdin")
    p_int.add_argument("--from-doc", action="store_true", default=False, help="Pull latest Export-to-Docs Google Doc via rclone")
    p_int.add_argument("--doc-name", default=None, help="Optional Google Doc name substring filter for --from-doc")
    p_int.add_argument("--remote", default=None, help="Override rclone remote for --from-doc")
    p_int.add_argument("--search-root", default=None, help="Override rclone search root for --from-doc")
    p_int.add_argument("--once", action="store_true", default=True)
    p_int.add_argument("--json", action="store_true", default=False)

    p_app = sub.add_parser("approve", parents=[sub_common], help="Bind local human approval or rejection to a REVIEW_REQUIRED packet")
    p_app.add_argument("--schedule-id", required=True)
    p_app.add_argument("--window", required=True)
    p_app.add_argument("--repo", required=True, help="Target repo alias matching packet")
    p_app.add_argument("--base-sha", required=True, help="Target git base SHA matching packet")
    p_app.add_argument("--worker", required=True, choices=list(VALID_APPROVAL_WORKERS))
    p_app.add_argument("--check-id", action="append", default=[])
    p_app.add_argument("--decision", default="approved", choices=["approved", "rejected"])
    p_app.add_argument("--note", default="")
    p_app.add_argument("--dispatch", action="store_true", default=False, help="Immediately compile and dispatch after approval")
    p_app.add_argument("--repo-path", default=None, help="Local git repo path for HEAD verification and worker cwd")
    p_app.add_argument("--allow", default="", help="Allowed relative file patterns (required for omlx worker)")
    p_app.add_argument("--verify", default="", help="Verification command (required for omlx worker)")
    p_app.add_argument("--dry-run", action="store_true", default=False, help="Compile brief and argv without running external worker")
    p_app.add_argument("--timeout", type=int, default=300)
    p_app.add_argument("--json", action="store_true", default=False)

    p_disp = sub.add_parser("dispatch", parents=[sub_common], help="Re-verify and dispatch an already APPROVED evidence packet")
    p_disp.add_argument("--schedule-id", required=True)
    p_disp.add_argument("--window", required=True)
    p_disp.add_argument("--repo-path", default=None)
    p_disp.add_argument("--allow", default="")
    p_disp.add_argument("--verify", default="")
    p_disp.add_argument("--dry-run", action="store_true", default=False)
    p_disp.add_argument("--timeout", type=int, default=300)
    p_disp.add_argument("--json", action="store_true", default=False)

    p_pack = sub.add_parser("pack-context", parents=[sub_common], help="Build a sanitized copy-ready Gemini Agent Task prompt from local repo metadata")
    p_pack.add_argument("--kind", default="migration", choices=["migration", "upstream", "acceptance"])
    p_pack.add_argument("--repo", default=".", help="Local repo directory to inspect read-only")
    p_pack.add_argument("--repo-alias", default=None)
    p_pack.add_argument("--symptom", default="", help="Sanitized bug symptom or upgrade goal")
    p_pack.add_argument("--doc-id", action="append", default=[], help="Approved Google Doc/Sheet ID (acceptance kind)")
    p_pack.add_argument("--expires-hours", type=float, default=72.0)
    p_pack.add_argument("--json", action="store_true", default=False)

    p_score = sub.add_parser("scorecard", parents=[sub_common], help="Compute the 100-point Gemini Agent Integration Scorecard")
    p_score.add_argument("--days", type=int, default=DEFAULT_SCORECARD_DAYS)
    p_score.add_argument("--min-days", type=int, default=DEFAULT_SCORECARD_MIN_DAYS)
    p_score.add_argument("--min-windows", type=int, default=DEFAULT_SCORECARD_MIN_WINDOWS)
    p_score.add_argument("--repo-root", default=None)
    p_score.add_argument("--main-p1-p4-delta", type=float, default=None)
    p_score.add_argument("--main-cache-hit-pct", type=float, default=None)
    p_score.add_argument("--json", action="store_true", default=False)

    args = parser.parse_args(argv)
    root = _resolve_default_bridge_root(args.bridge_root)

    try:
        if args.action == "init":
            res = init_scheduled_bus(root, force=bool(args.force))
            print(json.dumps(res, indent=2))
            return 0
        if args.action == "allow":
            res = register_schedule_allowlist(
                root,
                args.schedule_id,
                allowed_source_ids=args.source_id,
                cadence_hours=args.cadence_hours,
                grace_minutes=args.grace_minutes,
                max_bytes=args.max_bytes,
                max_age_hours=args.max_age_hours,
                expected_skill_version=args.skill_version,
            )
            print(json.dumps(res, indent=2))
            return 0
        if args.action == "import":
            raw = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
            res = ingest_scheduled_result(
                root,
                schedule_id=args.schedule_id,
                source_id=args.source_id,
                window_key=args.window,
                content=raw,
                schema_version=args.schema_version,
                produced_at=args.produced_at,
                skill_version=args.skill_version,
            )
            print(json.dumps(res, indent=2))
            return 0 if res.get("ok") else 2
        if args.action == "record-skip":
            res = record_scheduled_skip(
                root,
                schedule_id=args.schedule_id,
                window_key=args.window,
                reason=args.reason,
                detail=args.detail,
            )
            print(json.dumps(res, indent=2))
            return 0
        if args.action == "digest":
            res = build_scheduled_digest(root, max_items=args.max_items)
            print(json.dumps(res, indent=2) if args.json else res["markdown"])
            return 0
        if args.action == "rate":
            res = rate_scheduled_window(
                root,
                schedule_id=args.schedule_id,
                window_key=args.window,
                verdict=args.verdict,
                note=args.note,
                saved_minutes=args.saved_minutes,
                baseline_minutes=args.baseline_minutes,
                rework=bool(args.rework),
            )
            print(json.dumps(res, indent=2))
            return 0 if res.get("ok") else 2
        if args.action == "intake":
            source_doc = None
            if args.from_doc and args.file:
                raise ValueError("Specify either --file or --from-doc for scheduled intake, not both.")
            if args.from_doc:
                pulled = pull_doc_for_scheduled_intake(
                    root, schedule_id=args.schedule_id, doc_name=args.doc_name,
                    remote=args.remote, search_root=args.search_root, latest=True,
                )
                raw = pulled["content"]
                source_doc = pulled.get("source_doc")
            elif args.file == "-":
                raw = sys.stdin.read()
            elif args.file:
                fp = Path(args.file)
                if fp.is_symlink():
                    raise ValueError(f"Refusing symlink input for scheduled intake: {args.file}")
                o_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(str(fp), o_flags)
                with os.fdopen(fd, "r", encoding="utf-8") as fh:
                    raw = fh.read()
            else:
                raise ValueError("Provide either --file <path|-> or --from-doc for scheduled intake.")
            res = intake_scheduled_packet(
                root,
                schedule_id=args.schedule_id,
                source_id=args.source_id,
                window_key=args.window,
                raw_content=raw,
            )
            if source_doc:
                res["source_doc"] = source_doc
            print(json.dumps(res, indent=2))
            return 0 if res.get("ok") else 2
        if args.action == "approve":
            res = approve_scheduled_packet(
                root,
                schedule_id=args.schedule_id,
                window_key=args.window,
                repo_alias=args.repo,
                base_sha=args.base_sha,
                worker=args.worker,
                check_ids=args.check_id,
                decision=args.decision,
                note=args.note,
            )
            if res.get("ok") and args.dispatch and args.decision == "approved":
                dres = dispatch_approved_packet(
                    root,
                    schedule_id=args.schedule_id,
                    window_key=args.window,
                    repo_path=Path(args.repo_path) if args.repo_path else None,
                    allow_paths=args.allow,
                    verify_cmd=args.verify,
                    dry_run=bool(args.dry_run),
                    timeout_s=args.timeout,
                )
                res["dispatch"] = dres.get("dispatch")
                if not dres.get("ok"):
                    res["ok"] = False
                    res["error"] = dres.get("error") or "Dispatch failed"
            print(json.dumps(res, indent=2))
            return 0 if res.get("ok") else 2
        if args.action == "dispatch":
            res = dispatch_approved_packet(
                root,
                schedule_id=args.schedule_id,
                window_key=args.window,
                repo_path=Path(args.repo_path) if args.repo_path else None,
                allow_paths=args.allow,
                verify_cmd=args.verify,
                dry_run=bool(args.dry_run),
                timeout_s=args.timeout,
            )
            print(json.dumps(res, indent=2))
            return 0 if res.get("ok") else 2
        if args.action == "pack-context":
            res = pack_dev_context_for_agent(
                Path(args.repo),
                kind=args.kind,
                symptom=args.symptom,
                doc_ids=args.doc_id,
                repo_alias=args.repo_alias,
                expires_hours=args.expires_hours,
            )
            print(json.dumps(res, indent=2) if args.json else res["prompt"])
            return 0
        if args.action == "scorecard":
            res = compute_agent_scorecard(
                root,
                days=args.days,
                min_days=args.min_days,
                min_windows=args.min_windows,
                repo_root=Path(args.repo_root).expanduser().resolve() if args.repo_root else None,
                main_p1_p4_delta=args.main_p1_p4_delta,
                main_cache_hit_pct=args.main_cache_hit_pct,
            )
            print(json.dumps(res, indent=2) if args.json else res["markdown"])
            return 0 if res.get("status") != "FAIL_HARD_CAP" else 2
    except (OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(cli_main())
