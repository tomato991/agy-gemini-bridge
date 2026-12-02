#!/usr/bin/env python3
"""First-class operations and observability helpers for agy-guard.

Provides path/conflict inspection, workspace hash computation, status/health
reporting, desensitized funnel aggregation via analytics.summarize_guard_funnel,
safe global mode updates, and isolated per-workspace environment cache resets.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

import analytics  # noqa: E402

GUARD_OPS_VERSION = "1.0.0"

DEFAULT_BRIDGE_ROOT = Path("~/.local/share/agy-gemini-bridge/bridge_work")
DEFAULT_FUNNEL_MAX_BYTES = 5 * 1024 * 1024
ENV_CACHE_TTL_SECONDS = 120
VALID_MODES = ("shadow", "enforce", "off")
DEFAULT_MODE = "shadow"

_SINCE_RE = re.compile(r"^\s*(\d+)\s*([dD]?)\s*$")
_ENV_SNAPSHOT_NAME_RE = re.compile(r"^env_([0-9a-f]{12})\.json$")


class GuardOpsError(Exception):
    """Controlled operational error raised by guard_ops commands."""


def _home_dir() -> Path:
    return Path(os.path.expanduser("~"))


def guard_config_path() -> Path:
    """Return the canonical path to ~/.config/agy-gemini-bridge/guard.json."""
    return _home_dir() / ".config" / "agy-gemini-bridge" / "guard.json"


def guard_cache_dir() -> Path:
    """Return the canonical path to ~/.cache/agy-guard."""
    return _home_dir() / ".cache" / "agy-guard"


def _resolve_funnel_max_bytes() -> int:
    raw = os.environ.get("AGY_GUARD_FUNNEL_MAX_BYTES", "").strip()
    if raw:
        try:
            val = int(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_FUNNEL_MAX_BYTES


def compute_workspace_hash(workspace_path: Optional[str] = None) -> str:
    """Compute the 12-char SHA-256 workspace hash matching agy_guard.py."""
    base = workspace_path.strip() if isinstance(workspace_path, str) else ""
    if not base:
        try:
            base = os.getcwd()
        except OSError:
            base = "/"
    try:
        real_ws = os.path.realpath(os.path.expanduser(base))
    except OSError:
        real_ws = base
    return hashlib.sha256(real_ws.encode("utf-8", errors="ignore")).hexdigest()[:12]


def inspect_bridge_paths(cli_root: Optional[str] = None) -> Dict[str, Any]:
    """Resolve bridge root and telemetry dir with conflict detection.

    Priority for bridge root:
      cli_root > AGY_GEMINI_BRIDGE_ROOT > AGY_BRIDGE_ROOT > DEFAULT_BRIDGE_ROOT
    Priority for telemetry dir (matching analytics.resolve_telemetry_dir):
      AGY_BRIDGE_TELEMETRY_DIR > <resolved_root>.parent / "telemetry"
    """
    cli_clean = cli_root.strip() if isinstance(cli_root, str) else ""
    canon_raw = os.environ.get("AGY_GEMINI_BRIDGE_ROOT", "").strip()
    legacy_raw = os.environ.get("AGY_BRIDGE_ROOT", "").strip()

    canon_resolved: Optional[Path] = (
        Path(canon_raw).expanduser().resolve() if canon_raw else None
    )
    legacy_resolved: Optional[Path] = (
        Path(legacy_raw).expanduser().resolve() if legacy_raw else None
    )

    conflict_warning: Optional[str] = None
    if (
        canon_resolved is not None
        and legacy_resolved is not None
        and canon_resolved != legacy_resolved
    ):
        conflict_warning = (
            "Both AGY_GEMINI_BRIDGE_ROOT and AGY_BRIDGE_ROOT are set to different "
            "paths; AGY_GEMINI_BRIDGE_ROOT takes precedence."
        )

    if cli_clean:
        resolved_root = Path(cli_clean).expanduser().resolve()
        root_source = "cli"
    elif canon_resolved is not None:
        resolved_root = canon_resolved
        root_source = "env:AGY_GEMINI_BRIDGE_ROOT"
    elif legacy_resolved is not None:
        resolved_root = legacy_resolved
        root_source = "env:AGY_BRIDGE_ROOT"
    else:
        resolved_root = DEFAULT_BRIDGE_ROOT.expanduser().resolve()
        root_source = "default"

    telem_raw = os.environ.get("AGY_BRIDGE_TELEMETRY_DIR", "").strip()
    if telem_raw:
        telemetry_dir = Path(telem_raw).expanduser().resolve()
        telemetry_source = "env:AGY_BRIDGE_TELEMETRY_DIR"
    else:
        telemetry_dir = resolved_root.parent / "telemetry"
        telemetry_source = "derived"

    return {
        "resolved_root": str(resolved_root),
        "root_source": root_source,
        "telemetry_dir": str(telemetry_dir),
        "telemetry_source": telemetry_source,
        "conflict_warning": conflict_warning,
        "agy_gemini_bridge_root": str(canon_resolved) if canon_resolved else None,
        "agy_bridge_root": str(legacy_resolved) if legacy_resolved else None,
    }


def _read_guard_config_state() -> Dict[str, Any]:
    """Inspect ~/.config/agy-gemini-bridge/guard.json and AGY_BRIDGE_GUARD_MODE."""
    cfg_path = guard_config_path()
    exists = os.path.lexists(cfg_path)
    config_valid = True
    config_error: Optional[str] = None
    config_mode: Optional[str] = None
    config_data: Optional[Dict[str, Any]] = None

    if exists:
        try:
            with open(cfg_path, "r", encoding="utf-8") as fh:
                parsed = json.load(fh)
            if not isinstance(parsed, dict):
                config_valid = False
                config_error = (
                    f"guard.json must contain a JSON object, got {type(parsed).__name__}"
                )
            else:
                config_data = parsed
                if "mode" in parsed and parsed["mode"] is not None:
                    raw_mode = str(parsed["mode"]).strip().lower()
                    if raw_mode in VALID_MODES:
                        config_mode = raw_mode
                    else:
                        config_valid = False
                        config_error = (
                            f"Invalid mode {parsed['mode']!r} in guard.json; "
                            f"expected one of {', '.join(VALID_MODES)}"
                        )
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            config_valid = False
            config_error = f"Failed to read/parse guard.json: {type(exc).__name__}: {exc}"

    raw_env_mode = os.environ.get("AGY_BRIDGE_GUARD_MODE", "").strip().lower()
    env_mode_warning: Optional[str] = None
    if raw_env_mode and raw_env_mode not in VALID_MODES:
        env_mode_warning = (
            f"Ignoring invalid AGY_BRIDGE_GUARD_MODE={raw_env_mode!r}; "
            f"expected one of {', '.join(VALID_MODES)}."
        )

    if raw_env_mode in VALID_MODES:
        effective_mode = raw_env_mode
        config_source = "env"
    elif config_valid and config_mode in VALID_MODES:
        effective_mode = config_mode
        config_source = "guard.json"
    else:
        effective_mode = DEFAULT_MODE
        config_source = "default"

    return {
        "effective_mode": effective_mode,
        "config_source": config_source,
        "guard_config_path": str(cfg_path),
        "guard_config_exists": exists,
        "guard_config_valid": config_valid,
        "guard_config_error": config_error,
        "guard_config_mode": config_mode,
        "guard_config_data": config_data,
        "env_mode_warning": env_mode_warning,
    }


def _inspect_single_env_snapshot(
    snap_path: Path, ws_hash: str, now: float
) -> Dict[str, Any]:
    """Read and evaluate one env_<hash>.json snapshot without mutating it."""
    if not os.path.lexists(snap_path):
        return {
            "workspace_hash": ws_hash,
            "path": str(snap_path),
            "exists": False,
            "valid": False,
            "expired": True,
            "age_s": None,
            "ttl_s": None,
            "ts_utc": None,
            "platform": None,
            "devtools_active_port": None,
            "browser_harness": None,
            "rclone_available": None,
            "local_llm_11435": None,
            "error": None,
        }

    try:
        with open(snap_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ValueError(f"Expected JSON object, got {type(data).__name__}")
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        return {
            "workspace_hash": ws_hash,
            "path": str(snap_path),
            "exists": True,
            "valid": False,
            "expired": True,
            "age_s": None,
            "ttl_s": None,
            "ts_utc": None,
            "platform": None,
            "devtools_active_port": None,
            "browser_harness": None,
            "rclone_available": None,
            "local_llm_11435": None,
            "error": f"Corrupted env snapshot: {type(exc).__name__}: {exc}",
        }

    created_at_raw = data.get("created_at")
    ttl_raw = data.get("ttl_s", ENV_CACHE_TTL_SECONDS)
    ttl_s: Optional[float] = None
    if isinstance(ttl_raw, (int, float)) and not isinstance(ttl_raw, bool):
        ttl_s = float(ttl_raw)
    else:
        ttl_s = float(ENV_CACHE_TTL_SECONDS)

    age_s: Optional[float] = None
    expired = True
    if isinstance(created_at_raw, (int, float)) and not isinstance(created_at_raw, bool):
        delta = now - float(created_at_raw)
        age_s = round(max(0.0, delta), 3)
        expired = ttl_s <= 0 or delta > ttl_s

    return {
        "workspace_hash": ws_hash,
        "path": str(snap_path),
        "exists": True,
        "valid": True,
        "expired": expired,
        "age_s": age_s,
        "ttl_s": ttl_s,
        "ts_utc": data.get("ts_utc"),
        "platform": data.get("platform"),
        "devtools_active_port": data.get("devtools_active_port"),
        "browser_harness": data.get("browser_harness"),
        "rclone_available": data.get("rclone_available"),
        "local_llm_11435": data.get("local_llm_11435"),
        "error": None,
    }


def _inspect_env_snapshots(
    workspace: Optional[str], now: float
) -> Dict[str, Any]:
    cache_dir = guard_cache_dir()
    ws_clean = workspace.strip() if isinstance(workspace, str) else ""
    if ws_clean:
        ws_hash = compute_workspace_hash(ws_clean)
        snap_path = cache_dir / f"env_{ws_hash}.json"
        snap = _inspect_single_env_snapshot(snap_path, ws_hash, now)
        snapshots = [snap]
        return {
            "workspace_hash": ws_hash,
            "cache_dir": str(cache_dir),
            "env_snapshot": snap,
            "env_snapshots": snapshots,
        }

    snapshots: List[Dict[str, Any]] = []
    if cache_dir.is_dir():
        try:
            entries = sorted(os.scandir(cache_dir), key=lambda e: e.name)
        except OSError:
            entries = []
        for entry in entries:
            match = _ENV_SNAPSHOT_NAME_RE.match(entry.name)
            if not match:
                continue
            snapshots.append(
                _inspect_single_env_snapshot(
                    Path(entry.path), match.group(1), now
                )
            )

    return {
        "workspace_hash": None,
        "cache_dir": str(cache_dir),
        "env_snapshot": snapshots[0] if len(snapshots) == 1 else None,
        "env_snapshots": snapshots,
    }


def _inspect_funnel_files(telemetry_dir: Path) -> Dict[str, Any]:
    max_bytes = _resolve_funnel_max_bytes()
    specs = [
        ("active", "guard_funnel.jsonl"),
        (".1", "guard_funnel.jsonl.1"),
        (".2", "guard_funnel.jsonl.2"),
        (".3", "guard_funnel.jsonl.3"),
    ]
    files: List[Dict[str, Any]] = []
    active_bytes = 0
    active_exists = False
    total_bytes = 0
    archive_count = 0

    for label, filename in specs:
        fpath = telemetry_dir / filename
        exists = fpath.is_file()
        size = 0
        if exists:
            try:
                size = int(fpath.stat().st_size)
            except OSError:
                size = 0
        total_bytes += size
        if label == "active":
            active_exists = exists
            active_bytes = size
        elif exists:
            archive_count += 1
        files.append(
            {
                "label": label,
                "name": filename,
                "path": str(fpath),
                "exists": exists,
                "bytes": size,
            }
        )

    return {
        "active_path": str(telemetry_dir / "guard_funnel.jsonl"),
        "active_exists": active_exists,
        "active_bytes": active_bytes,
        "max_bytes": max_bytes,
        "total_bytes": total_bytes,
        "archive_count": archive_count,
        "rotated": archive_count > 0,
        "rotation_needed": active_bytes >= max_bytes,
        "files": files,
    }


def guard_status(
    workspace: Optional[str] = None,
    cli_root: Optional[str] = None,
) -> Dict[str, Any]:
    """Inspect effective guard mode, paths, env snapshots, and funnel rotation."""
    paths = inspect_bridge_paths(cli_root=cli_root)
    cfg = _read_guard_config_state()
    now = time.time()
    env_info = _inspect_env_snapshots(workspace, now)
    funnel_files = _inspect_funnel_files(Path(paths["telemetry_dir"]))

    return {
        "status": "OK" if cfg["guard_config_valid"] else "DEGRADED",
        "guard_ops_version": GUARD_OPS_VERSION,
        "effective_mode": cfg["effective_mode"],
        "config_source": cfg["config_source"],
        "guard_config_path": cfg["guard_config_path"],
        "guard_config_exists": cfg["guard_config_exists"],
        "guard_config_valid": cfg["guard_config_valid"],
        "guard_config_error": cfg["guard_config_error"],
        "env_mode_warning": cfg["env_mode_warning"],
        "resolved_root": paths["resolved_root"],
        "root_source": paths["root_source"],
        "telemetry_dir": paths["telemetry_dir"],
        "telemetry_source": paths["telemetry_source"],
        "env_conflict_warning": paths["conflict_warning"],
        "workspace_hash": env_info["workspace_hash"],
        "cache_dir": env_info["cache_dir"],
        "env_snapshot": env_info["env_snapshot"],
        "env_snapshots": env_info["env_snapshots"],
        "funnel_files": funnel_files,
    }


def parse_since_days(
    since: Optional[str] = None,
    days: Optional[int] = None,
    default_days: int = 14,
) -> int:
    """Resolve lookback window in days from --since (e.g. '14d') or --days."""
    if since is not None and str(since).strip() != "":
        raw = str(since).strip()
        match = _SINCE_RE.match(raw)
        if not match:
            raise GuardOpsError(
                f"Invalid --since duration {since!r}; expected positive days like '14d' or '7d'."
            )
        parsed_days = int(match.group(1))
        if parsed_days <= 0:
            raise GuardOpsError(
                f"Invalid --since duration {since!r}; days must be >= 1."
            )
        return parsed_days

    if days is not None:
        if isinstance(days, bool):
            raise GuardOpsError("Invalid --days value; expected integer >= 1.")
        try:
            parsed = int(days)
        except (TypeError, ValueError) as exc:
            raise GuardOpsError(f"Invalid --days value {days!r}: {exc}") from exc
        if parsed <= 0:
            raise GuardOpsError(f"Invalid --days value {days!r}; days must be >= 1.")
        return parsed

    return default_days


def guard_funnel(
    *,
    days: Optional[int] = None,
    since: Optional[str] = None,
    workspace: Optional[str] = None,
    include_synthetic: bool = False,
    cli_root: Optional[str] = None,
) -> Dict[str, Any]:
    """Return desensitized guard funnel and readiness summary from analytics."""
    resolved_days = parse_since_days(since=since, days=days, default_days=14)
    paths = inspect_bridge_paths(cli_root=cli_root)
    ws_clean = workspace.strip() if isinstance(workspace, str) else ""
    ws_hash = compute_workspace_hash(ws_clean) if ws_clean else None

    summarize_fn = getattr(analytics, "summarize_guard_funnel", None)
    if not callable(summarize_fn):
        raise GuardOpsError(
            "analytics.summarize_guard_funnel is unavailable in current analytics module."
        )

    summary = summarize_fn(
        Path(paths["telemetry_dir"]),
        days=resolved_days,
        include_synthetic=bool(include_synthetic),
        workspace_hash=ws_hash,
    )
    if not isinstance(summary, dict):
        raise GuardOpsError(
            f"Unexpected summarize_guard_funnel return type: {type(summary).__name__}"
        )

    out = dict(summary)
    out.setdefault("days", resolved_days)
    out.setdefault("include_synthetic", bool(include_synthetic))
    out.setdefault("workspace_hash", ws_hash)
    out.setdefault("resolved_root", paths["resolved_root"])
    out.setdefault("telemetry_dir", paths["telemetry_dir"])
    out.setdefault("env_conflict_warning", paths["conflict_warning"])
    return out


def guard_set_mode(mode: str, *, yes: bool = False) -> Dict[str, Any]:
    """Atomically update mode in ~/.config/agy-gemini-bridge/guard.json.

    - Enabling global 'enforce' requires yes=True.
    - Corrupted guard.json is never silently overwritten.
    - Unknown fields in existing guard.json are preserved.
    - Writes via mkstemp + chmod(0o600) + os.replace.
    """
    mode_clean = str(mode or "").strip().lower()
    if mode_clean not in VALID_MODES:
        raise GuardOpsError(
            f"Invalid guard mode {mode!r}; expected one of: {', '.join(VALID_MODES)}."
        )

    if mode_clean == "enforce" and not yes:
        raise GuardOpsError(
            "Refusing to enable global 'enforce' mode without explicit --yes confirmation. "
            "guard.json applies globally to all workspaces on this machine."
        )

    cfg_path = guard_config_path()
    existing_data: Dict[str, Any] = {}
    previous_mode: Optional[str] = None

    if os.path.lexists(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as fh:
                parsed = json.load(fh)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise GuardOpsError(
                f"Refusing to overwrite corrupted guard config at {cfg_path}: "
                f"{type(exc).__name__}: {exc}"
            ) from exc
        if not isinstance(parsed, dict):
            raise GuardOpsError(
                f"Refusing to overwrite non-object guard config at {cfg_path}: "
                f"got {type(parsed).__name__}"
            )
        existing_data = dict(parsed)
        if "mode" in existing_data and existing_data["mode"] is not None:
            previous_mode = str(existing_data["mode"]).strip().lower()

    updated = dict(existing_data)
    updated["mode"] = mode_clean

    cfg_dir = cfg_path.parent
    os.makedirs(cfg_dir, mode=0o700, exist_ok=True)
    try:
        os.chmod(cfg_dir, 0o700)
    except OSError:
        pass

    encoded = (json.dumps(updated, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    tmp_path = ""
    try:
        fd, tmp_path = tempfile.mkstemp(prefix=".tmp_guard_", dir=str(cfg_dir))
        try:
            os.chmod(tmp_path, 0o600)
            view = memoryview(encoded)
            written = 0
            while written < len(encoded):
                written += os.write(fd, view[written:])
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_path, cfg_path)
    except Exception as exc:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise GuardOpsError(
            f"Failed to write guard config at {cfg_path}: {type(exc).__name__}: {exc}"
        ) from exc

    env_mode = os.environ.get("AGY_BRIDGE_GUARD_MODE", "").strip().lower()
    env_override = env_mode if env_mode in VALID_MODES else None
    effective_mode = env_override if env_override else mode_clean
    config_source = "env" if env_override else "guard.json"

    return {
        "status": "OK",
        "guard_config_path": str(cfg_path),
        "previous_mode": previous_mode,
        "mode": mode_clean,
        "effective_mode": effective_mode,
        "config_source": config_source,
        "env_override": env_override,
        "preserved_keys": [k for k in updated.keys() if k != "mode"],
    }


def guard_reset_env(workspace: str, *, yes: bool = False) -> Dict[str, Any]:
    """Delete only the exact ~/.cache/agy-guard/env_<ws_hash>.json file.

    Defaults to dry-run (yes=False), returning planned_delete without touching disk.
    Never uses globbing and never deletes telemetry or other workspaces' caches.
    """
    ws_clean = workspace.strip() if isinstance(workspace, str) else ""
    if not ws_clean:
        raise GuardOpsError("--workspace is required for guard reset-env.")

    ws_hash = compute_workspace_hash(ws_clean)
    try:
        real_ws = os.path.realpath(os.path.expanduser(ws_clean))
    except OSError:
        real_ws = ws_clean

    cache_dir = guard_cache_dir()
    target_filename = f"env_{ws_hash}.json"
    target_path = cache_dir / target_filename

    if target_path.name != target_filename or target_path.parent != cache_dir:
        raise GuardOpsError(f"Refusing unexpected cache target path: {target_path}")

    existed = os.path.lexists(target_path) and not os.path.isdir(target_path)

    if not yes:
        return {
            "status": "DRY_RUN",
            "dry_run": True,
            "workspace": real_ws,
            "workspace_hash": ws_hash,
            "target_path": str(target_path),
            "exists": existed,
            "planned_delete": str(target_path) if existed else None,
            "deleted": False,
            "deleted_path": None,
        }

    deleted = False
    deleted_path: Optional[str] = None
    if existed:
        try:
            os.unlink(target_path)
            deleted = True
            deleted_path = str(target_path)
        except OSError as exc:
            raise GuardOpsError(
                f"Failed to delete env snapshot {target_path}: {type(exc).__name__}: {exc}"
            ) from exc

    return {
        "status": "OK",
        "dry_run": False,
        "workspace": real_ws,
        "workspace_hash": ws_hash,
        "target_path": str(target_path),
        "existed": existed,
        "planned_delete": None,
        "deleted": deleted,
        "deleted_path": deleted_path,
    }


def register_guard_subparser(
    subparsers: Any,
    parents: Optional[List[argparse.ArgumentParser]] = None,
) -> argparse.ArgumentParser:
    """Register `guard <action>` subparser for bridge.py CLI integration."""
    common_parents = parents or []
    p_guard = subparsers.add_parser(
        "guard",
        parents=common_parents,
        help="Inspect and operate agy-guard status, funnel, mode, and env cache",
    )
    guard_sub = p_guard.add_subparsers(dest="guard_action", required=True)

    p_status = guard_sub.add_parser(
        "status",
        parents=common_parents,
        help="Inspect effective guard mode, paths, env snapshots, and funnel rotation",
    )
    p_status.add_argument("--workspace", default=None, help="Optional workspace path")
    p_status.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit JSON output (default)",
    )

    p_funnel = guard_sub.add_parser(
        "funnel",
        parents=common_parents,
        help="Summarize desensitized guard funnel telemetry and enforce readiness",
    )
    p_funnel.add_argument("--days", type=int, default=None, help="Lookback window in days")
    p_funnel.add_argument("--since", default=None, help="Lookback duration (e.g. 14d, 7d)")
    p_funnel.add_argument("--workspace", default=None, help="Optional workspace path filter")
    p_funnel.add_argument(
        "--include-synthetic",
        action="store_true",
        default=False,
        help="Include synthetic test events",
    )
    p_funnel.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit JSON output (default)",
    )

    p_mode = guard_sub.add_parser(
        "mode",
        parents=common_parents,
        help="Persist global guard mode to ~/.config/agy-gemini-bridge/guard.json",
    )
    p_mode.add_argument("target_mode", choices=VALID_MODES, help="Target guard mode")
    p_mode.add_argument(
        "--yes",
        action="store_true",
        default=False,
        help="Explicitly confirm enabling global enforce mode",
    )

    p_reset = guard_sub.add_parser(
        "reset-env",
        parents=common_parents,
        help="Inspect (dry-run) or delete a single workspace env_<hash>.json snapshot",
    )
    p_reset.add_argument("--workspace", required=True, help="Workspace path to target")
    p_reset.add_argument(
        "--yes",
        action="store_true",
        default=False,
        help="Actually delete the single env_<hash>.json file (default is dry-run)",
    )

    return p_guard


def dispatch_guard_args(args: argparse.Namespace) -> Dict[str, Any]:
    """Dispatch parsed `agy-bridge guard <action>` arguments."""
    action = getattr(args, "guard_action", None)
    cli_root = getattr(args, "bridge_root", None)
    if action == "status":
        return guard_status(
            workspace=getattr(args, "workspace", None),
            cli_root=cli_root,
        )
    if action == "funnel":
        return guard_funnel(
            days=getattr(args, "days", None),
            since=getattr(args, "since", None),
            workspace=getattr(args, "workspace", None),
            include_synthetic=bool(getattr(args, "include_synthetic", False)),
            cli_root=cli_root,
        )
    if action == "mode":
        return guard_set_mode(
            getattr(args, "target_mode"),
            yes=bool(getattr(args, "yes", False)),
        )
    if action == "reset-env":
        return guard_reset_env(
            getattr(args, "workspace"),
            yes=bool(getattr(args, "yes", False)),
        )
    raise GuardOpsError(f"Unknown guard action: {action!r}")
