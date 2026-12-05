#!/usr/bin/env python3
"""First-class operations and observability helpers for agy-guard.

Provides path/conflict inspection, workspace hash computation, status/health
reporting, desensitized funnel aggregation via analytics.summarize_guard_funnel,
safe global mode updates, and isolated per-workspace environment cache resets.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import inspect
import json
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

import analytics  # noqa: E402
import autopilot  # noqa: E402

GUARD_OPS_VERSION = "2.11.0"

DEFAULT_BRIDGE_ROOT = Path("~/.local/share/agy-gemini-bridge/bridge_work")
DEFAULT_FUNNEL_MAX_BYTES = 15 * 1024 * 1024
DEFAULT_FUNNEL_MAX_ARCHIVES = 5
ENV_CACHE_TTL_SECONDS = 120
VALID_MODES = ("off", "shadow", "advisory", "hybrid", "enforce")
DEFAULT_MODE = "shadow"
VALID_BROWSER_POLICIES = autopilot.VALID_BROWSER_POLICIES
DEFAULT_BROWSER_POLICY = autopilot.DEFAULT_BROWSER_POLICY
VALID_TRIGGER_SENSITIVITIES = autopilot.VALID_TRIGGER_SENSITIVITIES
DEFAULT_TRIGGER_SENSITIVITY = autopilot.DEFAULT_TRIGGER_SENSITIVITY

PLUGIN_INSTALL_REL = Path(".gemini") / "config" / "plugins" / "agy-gemini-bridge"
SKILL_INSTALL_MODERN_REL = Path(".agents") / "skills" / "agy-gemini-bridge"
SKILL_INSTALL_LEGACY_REL = Path(".gemini") / "config" / "skills" / "agy-gemini-bridge"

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


def _resolve_funnel_max_archives() -> int:
    raw = os.environ.get("AGY_GUARD_FUNNEL_MAX_ARCHIVES", "").strip()
    if raw:
        try:
            val = int(raw)
            if val >= 1:
                return val
        except ValueError:
            pass
    return DEFAULT_FUNNEL_MAX_ARCHIVES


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

    eff_bp = autopilot.resolve_browser_policy(cfg=config_data, env=os.environ)
    eff_sens = autopilot.resolve_trigger_sensitivity(cfg=config_data, env=os.environ)
    eff_no_launch = autopilot.effective_no_launch(cfg=config_data, env=os.environ)
    if isinstance(config_data, dict) and "auto_warm_daemon" in config_data and config_data["auto_warm_daemon"] is not None:
        eff_auto_warm = bool(config_data["auto_warm_daemon"])
    else:
        eff_auto_warm = eff_bp == "warm-pool"
    env_warm = autopilot._env_bool("AGY_BRIDGE_AUTO_WARM")
    if env_warm is not None:
        eff_auto_warm = env_warm
    if eff_no_launch:
        eff_auto_warm = False

    eff_max_parallel_tabs = autopilot.resolve_max_parallel_tabs(cfg=config_data, env=os.environ)
    raw_env_tabs = os.environ.get("AGY_BRIDGE_MAX_PARALLEL_TABS", "").strip()
    if raw_env_tabs and autopilot._clamp_int(
        raw_env_tabs,
        minimum=autopilot.MIN_PARALLEL_TABS,
        maximum=autopilot.MAX_PARALLEL_TABS,
    ) is not None:
        parallel_tabs_source = "env"
    elif isinstance(config_data, dict) and autopilot._clamp_int(
        config_data.get("max_parallel_tabs"),
        minimum=autopilot.MIN_PARALLEL_TABS,
        maximum=autopilot.MAX_PARALLEL_TABS,
    ) is not None:
        parallel_tabs_source = "guard.json"
    else:
        parallel_tabs_source = "default"

    eff_max_bg_jobs = autopilot.resolve_max_concurrent_bg_jobs(cfg=config_data)
    if isinstance(config_data, dict) and autopilot._clamp_int(
        config_data.get("max_concurrent_bg_jobs"),
        minimum=autopilot.MIN_CONCURRENT_BG_JOBS,
        maximum=autopilot.MAX_CONCURRENT_BG_JOBS,
    ) is not None:
        bg_jobs_source = "guard.json"
    else:
        bg_jobs_source = "default"

    eff_max_heavy_tabs = autopilot.resolve_max_heavy_tabs(
        max_slots=eff_max_parallel_tabs,
        cfg=config_data,
        env=os.environ,
    )
    raw_env_heavy = os.environ.get("AGY_BRIDGE_MAX_HEAVY_TABS", "").strip()
    if raw_env_heavy and autopilot._clamp_int(
        raw_env_heavy,
        minimum=autopilot.MIN_HEAVY_TABS,
        maximum=eff_max_parallel_tabs,
    ) is not None:
        heavy_tabs_source = "env"
    elif isinstance(config_data, dict) and autopilot._clamp_int(
        config_data.get("max_heavy_tabs"),
        minimum=autopilot.MIN_HEAVY_TABS,
        maximum=eff_max_parallel_tabs,
    ) is not None:
        heavy_tabs_source = "guard.json"
    else:
        heavy_tabs_source = "default"

    eff_launch_pace_seconds = autopilot.resolve_launch_pace_seconds(cfg=config_data, env=os.environ)
    raw_env_pace = os.environ.get("AGY_BRIDGE_LAUNCH_PACE_SECONDS", "").strip()
    if raw_env_pace and autopilot._clamp_float(
        raw_env_pace,
        minimum=autopilot.MIN_LAUNCH_PACE_SECONDS,
        maximum=autopilot.MAX_LAUNCH_PACE_SECONDS,
    ) is not None:
        launch_pace_source = "env"
    elif isinstance(config_data, dict) and autopilot._clamp_float(
        config_data.get("launch_pace_seconds"),
        minimum=autopilot.MIN_LAUNCH_PACE_SECONDS,
        maximum=autopilot.MAX_LAUNCH_PACE_SECONDS,
    ) is not None:
        launch_pace_source = "guard.json"
    else:
        launch_pace_source = "default"

    eff_attached_bg = (
        bool(config_data.get("existing_attached_bg_dispatch", False))
        if isinstance(config_data, dict)
        else False
    )
    env_attached_bg = autopilot._env_bool("AGY_BRIDGE_EXISTING_ATTACHED_BG_DISPATCH")
    if env_attached_bg is not None:
        eff_attached_bg = env_attached_bg

    raw_eng_model = config_data.get("default_engineering_model") if isinstance(config_data, dict) else None
    default_eng_model = (
        str(raw_eng_model).strip()
        if isinstance(raw_eng_model, str) and raw_eng_model.strip()
        else None
    )
    raw_eng_thinking = config_data.get("default_engineering_thinking") if isinstance(config_data, dict) else None
    default_eng_thinking = (
        str(raw_eng_thinking).strip()
        if isinstance(raw_eng_thinking, str) and raw_eng_thinking.strip()
        else None
    )

    ap_cfg = autopilot.load_autopilot_config()

    return {
        "effective_mode": effective_mode,
        "config_source": config_source,
        "browser_policy": eff_bp,
        "trigger_sensitivity": eff_sens,
        "no_launch": eff_no_launch,
        "auto_warm_daemon": eff_auto_warm,
        "existing_attached_bg_dispatch": eff_attached_bg,
        "default_engineering_model": default_eng_model,
        "default_engineering_thinking": default_eng_thinking,
        "local_llm_auto": bool(ap_cfg.get("local_llm_auto", True)),
        "gemini_account_indices": list(ap_cfg.get("gemini_account_indices") or []),
        "gemini_account_urls": list(ap_cfg.get("gemini_account_urls") or []),
        "api_pool_enabled": bool(ap_cfg.get("api_pool_enabled", False)),
        "api_pool_key_env": str(ap_cfg.get("api_pool_key_env") or "AGY_GEMINI_API_KEY"),
        "api_pool_model": str(ap_cfg.get("api_pool_model") or "gemini-2.5-pro"),
        "compact_output_default": bool(ap_cfg.get("compact_output_default", True)),
        "reingest_mode": str(ap_cfg.get("reingest_mode") or "structured_digest"),
        "reingest_max_chars": int(ap_cfg.get("reingest_max_chars") or 6000),
        "predispatch_tiers": list(ap_cfg.get("predispatch_tiers") or ["everyday", "research", "heavy_explicit"]),
        "max_parallel_tabs": eff_max_parallel_tabs,
        "max_parallel_tabs_source": parallel_tabs_source,
        "max_concurrent_bg_jobs": eff_max_bg_jobs,
        "max_concurrent_bg_jobs_source": bg_jobs_source,
        "max_heavy_tabs": eff_max_heavy_tabs,
        "max_heavy_tabs_source": heavy_tabs_source,
        "launch_pace_seconds": eff_launch_pace_seconds,
        "launch_pace_seconds_source": launch_pace_source,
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
        "ego_browser": data.get("ego_browser"),
        "rclone_available": data.get("rclone_available"),
        "local_llm_11435": data.get("local_llm_11435"),
        "error": None,
    }


def _resolve_repo_root(repo_root: Optional[Path] = None) -> Path:
    if repo_root is not None:
        return Path(repo_root).expanduser().resolve()
    return Path(__file__).resolve().parent


def _load_guard_module(repo_root: Optional[Path] = None) -> Any:
    root = _resolve_repo_root(repo_root)
    script = root / "plugins" / "agy-gemini-bridge" / "scripts" / "agy_guard.py"
    if not script.is_file():
        raise GuardOpsError(f"agy_guard.py not found at {script}")
    spec = importlib.util.spec_from_file_location("agy_guard_runtime", str(script))
    if spec is None or spec.loader is None:
        raise GuardOpsError(f"Failed to load agy_guard module from {script}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _check_symlink_target(target: Path, expected_src: Path) -> Dict[str, Any]:
    exists = os.path.lexists(target)
    is_symlink = target.is_symlink()
    broken = is_symlink and not target.exists()
    resolved: Optional[str] = None
    if exists and not broken:
        try:
            resolved = str(target.resolve())
        except OSError:
            resolved = None
    expected_resolved = str(expected_src.resolve())
    points_to_repo = resolved == expected_resolved if resolved else False
    return {
        "path": str(target),
        "exists": exists,
        "is_symlink": is_symlink,
        "broken": broken,
        "resolved": resolved,
        "points_to_repo": points_to_repo,
    }


def _inspect_installation(repo_root: Optional[Path] = None) -> Dict[str, Any]:
    root = _resolve_repo_root(repo_root)
    home = _home_dir()
    plugin_src = root / "plugins" / "agy-gemini-bridge"
    skill_src = root / "skills" / "agy-gemini-bridge"

    plugin_dst = home / PLUGIN_INSTALL_REL
    skill_modern_dst = home / SKILL_INSTALL_MODERN_REL
    skill_legacy_dst = home / SKILL_INSTALL_LEGACY_REL

    plugin_info = _check_symlink_target(plugin_dst, plugin_src)
    skill_modern = _check_symlink_target(skill_modern_dst, skill_src)
    skill_legacy = _check_symlink_target(skill_legacy_dst, skill_src)

    hooks_file = plugin_dst / "hooks.json"
    guard_script = plugin_dst / "scripts" / "agy_guard.py"
    hooks_valid = False
    hooks_error: Optional[str] = None
    if hooks_file.is_file():
        try:
            parsed = json.loads(hooks_file.read_text(encoding="utf-8"))
            hooks_valid = isinstance(parsed, dict) and "agy-gemini-bridge-guard" in parsed
        except Exception as exc:
            hooks_error = f"{type(exc).__name__}: {exc}"

    warnings: List[str] = []
    if not plugin_info["exists"] or plugin_info["broken"]:
        warnings.append(
            f"MISSING_PLUGIN: run `agy-bridge guard install` to link {plugin_dst}"
        )
    elif not hooks_valid or not guard_script.is_file():
        warnings.append(
            f"BROKEN_PLUGIN_HOOKS: hooks_valid={hooks_valid}, script_exists={guard_script.is_file()}"
        )

    modern_ok = skill_modern["exists"] and not skill_modern["broken"]
    legacy_ok = skill_legacy["exists"] and not skill_legacy["broken"]
    if not modern_ok and not legacy_ok:
        warnings.append(
            f"MISSING_SKILL: run `agy-bridge guard install` to link {skill_modern_dst}"
        )

    return {
        "installed": not warnings,
        "broken": bool(plugin_info["broken"] or skill_modern["broken"] or skill_legacy["broken"]),
        "plugin": plugin_info,
        "skill_modern": skill_modern,
        "skill_legacy": skill_legacy,
        "hooks_valid": hooks_valid,
        "hooks_error": hooks_error,
        "guard_script_exists": guard_script.is_file(),
        "warnings": warnings,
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
    max_archives = _resolve_funnel_max_archives()
    specs = [("active", "guard_funnel.jsonl")] + [
        (f".{k}", f"guard_funnel.jsonl.{k}") for k in range(1, max_archives + 1)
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
        "max_archives": max_archives,
        "total_bytes": total_bytes,
        "archive_count": archive_count,
        "rotated": archive_count > 0,
        "rotation_needed": active_bytes >= max_bytes,
        "files": files,
    }


def guard_status(
    workspace: Optional[str] = None,
    cli_root: Optional[str] = None,
    repo_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Inspect effective guard mode, installation, paths, env snapshots, and funnel rotation."""
    paths = inspect_bridge_paths(cli_root=cli_root)
    cfg = _read_guard_config_state()
    now = time.time()
    env_info = _inspect_env_snapshots(workspace, now)
    telem_dir = Path(paths["telemetry_dir"])
    funnel_files = _inspect_funnel_files(telem_dir)
    installation = _inspect_installation(repo_root=repo_root)

    warnings = list(installation["warnings"])
    if cfg["guard_config_error"]:
        warnings.append(cfg["guard_config_error"])
    if cfg["env_mode_warning"]:
        warnings.append(cfg["env_mode_warning"])
    if paths["conflict_warning"]:
        warnings.append(paths["conflict_warning"])
    if telem_dir.is_dir():
        try:
            stray_baks = sorted(
                p.name
                for p in telem_dir.iterdir()
                if ".bak" in p.name and (p.is_file() or p.is_symlink())
            )
        except OSError:
            stray_baks = []
        if stray_baks:
            preview = ", ".join(stray_baks[:5])
            suffix = f" (+{len(stray_baks) - 5} more)" if len(stray_baks) > 5 else ""
            warnings.append(
                f"Stray backup files detected in telemetry dir: {preview}{suffix}."
            )

    healthy = bool(cfg["guard_config_valid"] and not installation["broken"])
    remediation = None if installation["installed"] else "agy-bridge guard install"

    everyday_auto = True
    try:
        mod = _load_guard_module(repo_root)
        everyday_auto = bool(mod._load_guard_config_options().get("everyday_auto", True))
    except Exception:
        pass

    return {
        "status": "OK" if healthy else "DEGRADED",
        "guard_ops_version": GUARD_OPS_VERSION,
        "effective_mode": cfg["effective_mode"],
        "browser_policy": cfg["browser_policy"],
        "trigger_sensitivity": cfg["trigger_sensitivity"],
        "no_launch": cfg["no_launch"],
        "auto_warm_daemon": cfg["auto_warm_daemon"],
        "existing_attached_bg_dispatch": cfg["existing_attached_bg_dispatch"],
        "default_engineering_model": cfg["default_engineering_model"],
        "default_engineering_thinking": cfg["default_engineering_thinking"],
        "local_llm_auto": cfg["local_llm_auto"],
        "gemini_account_indices": cfg["gemini_account_indices"],
        "gemini_account_urls": cfg["gemini_account_urls"],
        "api_pool_enabled": cfg["api_pool_enabled"],
        "api_pool_key_env": cfg["api_pool_key_env"],
        "api_pool_model": cfg["api_pool_model"],
        "compact_output_default": cfg["compact_output_default"],
        "reingest_mode": cfg["reingest_mode"],
        "reingest_max_chars": cfg["reingest_max_chars"],
        "predispatch_tiers": cfg["predispatch_tiers"],
        "max_parallel_tabs": cfg["max_parallel_tabs"],
        "max_parallel_tabs_source": cfg["max_parallel_tabs_source"],
        "max_concurrent_bg_jobs": cfg["max_concurrent_bg_jobs"],
        "max_concurrent_bg_jobs_source": cfg["max_concurrent_bg_jobs_source"],
        "max_heavy_tabs": cfg["max_heavy_tabs"],
        "max_heavy_tabs_source": cfg["max_heavy_tabs_source"],
        "launch_pace_seconds": cfg["launch_pace_seconds"],
        "launch_pace_seconds_source": cfg["launch_pace_seconds_source"],
        "everyday_auto": everyday_auto,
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
        "installation": installation,
        "warnings": warnings,
        "remediation": remediation,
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


def _update_guard_config_json(mutator: Any) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Atomically read, validate, mutate, and write ~/.config/agy-gemini-bridge/guard.json."""
    cfg_path = guard_config_path()
    with autopilot._guard_config_lock(cfg_path):
        existing_data: Dict[str, Any] = {}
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

        updated = dict(existing_data)
        mutator(updated, existing_data)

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
        return existing_data, updated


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

    def _mutate(updated: Dict[str, Any], _existing: Dict[str, Any]) -> None:
        updated["mode"] = mode_clean

    existing_data, updated = _update_guard_config_json(_mutate)
    previous_mode: Optional[str] = None
    if "mode" in existing_data and existing_data["mode"] is not None:
        previous_mode = str(existing_data["mode"]).strip().lower()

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


def guard_set_everyday(enabled: bool) -> Dict[str, Any]:
    """Persist everyday_auto (everyday conversation auto-trigger) toggle in guard.json."""
    cfg_path = guard_config_path()

    def _mutate(updated: Dict[str, Any], _existing: Dict[str, Any]) -> None:
        updated["everyday_auto"] = bool(enabled)

    existing_data, _updated = _update_guard_config_json(_mutate)
    previous = existing_data.get("everyday_auto", True)
    return {
        "status": "OK",
        "guard_config_path": str(cfg_path),
        "previous_everyday_auto": bool(previous),
        "everyday_auto": bool(enabled),
    }


def guard_set_browser_policy(policy: str) -> Dict[str, Any]:
    """Persist global browser_policy (existing-only | existing-first | warm-pool) in guard.json."""
    try:
        norm_policy = autopilot.normalize_browser_policy(policy, strict=True)
    except ValueError as exc:
        raise GuardOpsError(str(exc)) from exc

    cfg_path = guard_config_path()

    def _mutate(updated: Dict[str, Any], _existing: Dict[str, Any]) -> None:
        updated["browser_policy"] = norm_policy
        updated["auto_warm_daemon"] = norm_policy == "warm-pool"

    existing_data, updated = _update_guard_config_json(_mutate)
    prev_raw = existing_data.get("browser_policy")
    prev_policy = (
        autopilot.normalize_browser_policy(prev_raw)
        if prev_raw is not None and str(prev_raw).strip()
        else None
    )
    return {
        "status": "OK",
        "guard_config_path": str(cfg_path),
        "previous_browser_policy": prev_policy,
        "browser_policy": norm_policy,
        "effective_browser_policy": autopilot.resolve_browser_policy(cfg=updated),
        "auto_warm_daemon": bool(updated["auto_warm_daemon"]),
        "no_launch": autopilot.effective_no_launch(cfg=updated),
    }


def guard_set_sensitivity(sensitivity: str) -> Dict[str, Any]:
    """Persist global trigger_sensitivity (conservative | balanced | proactive) in guard.json."""
    try:
        norm_sens = autopilot.normalize_trigger_sensitivity(sensitivity, strict=True)
    except ValueError as exc:
        raise GuardOpsError(str(exc)) from exc

    cfg_path = guard_config_path()

    def _mutate(updated: Dict[str, Any], _existing: Dict[str, Any]) -> None:
        updated["trigger_sensitivity"] = norm_sens

    existing_data, updated = _update_guard_config_json(_mutate)
    prev_raw = existing_data.get("trigger_sensitivity")
    prev_sens = (
        autopilot.normalize_trigger_sensitivity(prev_raw)
        if prev_raw is not None and str(prev_raw).strip()
        else None
    )
    return {
        "status": "OK",
        "guard_config_path": str(cfg_path),
        "previous_trigger_sensitivity": prev_sens,
        "trigger_sensitivity": norm_sens,
        "effective_trigger_sensitivity": autopilot.resolve_trigger_sensitivity(cfg=updated),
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


def _link_target_safely(
    src: Path, dst: Path, *, force: bool = False, dry_run: bool = False
) -> Dict[str, Any]:
    if not src.exists():
        raise GuardOpsError(f"Source path missing: {src}")
    src_resolved = src.resolve()
    exists = os.path.lexists(dst)
    if exists:
        if dst.is_symlink() and not dst.exists():
            action = "relink_broken"
        else:
            try:
                if dst.resolve() == src_resolved and dst.is_symlink():
                    return {
                        "target": str(dst),
                        "source": str(src_resolved),
                        "action": "already_linked",
                        "backup": None,
                    }
            except OSError:
                pass
            if not force:
                raise GuardOpsError(
                    f"Target already exists and does not point to {src_resolved}: {dst}. "
                    "Pass --force to back up and replace."
                )
            action = "backup_and_relink"
    else:
        action = "symlink_created"

    backup_path: Optional[str] = None
    if not dry_run:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if exists:
            if dst.is_symlink() and not dst.exists():
                os.unlink(dst)
            elif dst.is_symlink():
                os.unlink(dst)
            else:
                ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
                backup = dst.parent / f"{dst.name}.bak.{ts}"
                os.replace(dst, backup)
                backup_path = str(backup)
        os.symlink(str(src_resolved), str(dst))

    return {
        "target": str(dst),
        "source": str(src_resolved),
        "action": action,
        "backup": backup_path,
    }


def guard_install(
    *,
    mode: str = "advisory",
    browser_policy: Optional[str] = None,
    trigger_sensitivity: Optional[str] = None,
    warm_daemon: bool = False,
    legacy_skill: bool = False,
    force: bool = False,
    dry_run: bool = False,
    workspace: Optional[str] = None,
    repo_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Install plugin & skill symlinks, initialize guard.json if absent, and warm up SessionStart."""
    mode_clean = str(mode or "advisory").strip().lower()
    if mode_clean not in VALID_MODES:
        raise GuardOpsError(
            f"Invalid guard mode {mode!r}; expected one of: {', '.join(VALID_MODES)}."
        )
    norm_bp: Optional[str] = None
    if browser_policy is not None:
        try:
            norm_bp = autopilot.normalize_browser_policy(browser_policy, strict=True)
        except ValueError as exc:
            raise GuardOpsError(str(exc)) from exc
    norm_sens: Optional[str] = None
    if trigger_sensitivity is not None:
        try:
            norm_sens = autopilot.normalize_trigger_sensitivity(trigger_sensitivity, strict=True)
        except ValueError as exc:
            raise GuardOpsError(str(exc)) from exc

    root = _resolve_repo_root(repo_root)
    home = _home_dir()

    link_specs: List[Tuple[Path, Path]] = [
        (root / "plugins" / "agy-gemini-bridge", home / PLUGIN_INSTALL_REL),
        (root / "skills" / "agy-gemini-bridge", home / SKILL_INSTALL_MODERN_REL),
    ]
    if legacy_skill:
        link_specs.append(
            (root / "skills" / "agy-gemini-bridge", home / SKILL_INSTALL_LEGACY_REL)
        )

    links = [_link_target_safely(src, dst, force=force, dry_run=dry_run) for src, dst in link_specs]

    cfg_path = guard_config_path()
    cfg_action = "preserved_existing"
    if not os.path.lexists(cfg_path):
        init_bp = norm_bp if norm_bp is not None else autopilot.DEFAULT_BROWSER_POLICY
        init_sens = norm_sens if norm_sens is not None else autopilot.DEFAULT_TRIGGER_SENSITIVITY
        eff_warm = (
            False
            if init_bp == "existing-only"
            else (True if init_bp == "warm-pool" else bool(warm_daemon))
        )
        cfg_action = f"initialized:{mode_clean}"
        if not dry_run:
            guard_set_mode(mode_clean, yes=(mode_clean == "enforce"))
            patch: Dict[str, Any] = {
                "browser_policy": init_bp,
                "trigger_sensitivity": init_sens,
                "auto_warm_daemon": eff_warm,
            }
            if mode_clean != "off":
                patch.update({
                    "autopilot": True,
                    "everyday_auto": True,
                    "background_dispatch": True,
                })
            autopilot.save_guard_config_patch(patch)
        eff_sens = init_sens
    else:
        if norm_bp is not None:
            cfg_action = f"updated_browser_policy:{norm_bp}"
            if not dry_run:
                guard_set_browser_policy(norm_bp)
        if norm_sens is not None:
            cfg_action = (
                f"{cfg_action}+trigger_sensitivity:{norm_sens}"
                if norm_bp is not None
                else f"updated_trigger_sensitivity:{norm_sens}"
            )
            if not dry_run:
                guard_set_sensitivity(norm_sens)
        eff_sens = (
            norm_sens
            if norm_sens is not None
            else autopilot.resolve_trigger_sensitivity(cfg=_read_guard_config_state().get("guard_config_data"))
        )

    session_warmup = None
    if not dry_run:
        mod = _load_guard_module(root)
        ws = workspace or os.getcwd()
        prev_auto_warm = os.environ.get("AGY_BRIDGE_AUTO_WARM")
        os.environ["AGY_BRIDGE_AUTO_WARM"] = "0"
        try:
            session_warmup = mod.evaluate_hook(
                "agy", "SessionStart", {"conversationId": "guard-install-warmup", "cwd": ws}
            )
        finally:
            if prev_auto_warm is None:
                os.environ.pop("AGY_BRIDGE_AUTO_WARM", None)
            else:
                os.environ["AGY_BRIDGE_AUTO_WARM"] = prev_auto_warm

    return {
        "status": "OK" if not dry_run else "DRY_RUN",
        "dry_run": dry_run,
        "links": links,
        "guard_config_path": str(cfg_path),
        "guard_config_action": cfg_action,
        "trigger_sensitivity": eff_sens,
        "session_warmup": session_warmup,
        "notice": "Start a new session or run `agy -r <conversationId>` to reload hooks.",
    }


def guard_uninstall(
    *,
    purge_config: bool = False,
    dry_run: bool = False,
    repo_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Remove repo-owned plugin/skill symlinks cleanly without touching user directories."""
    root = _resolve_repo_root(repo_root)
    home = _home_dir()
    targets: List[Tuple[Path, Path]] = [
        (root / "plugins" / "agy-gemini-bridge", home / PLUGIN_INSTALL_REL),
        (root / "skills" / "agy-gemini-bridge", home / SKILL_INSTALL_MODERN_REL),
        (root / "skills" / "agy-gemini-bridge", home / SKILL_INSTALL_LEGACY_REL),
    ]
    removed: List[Dict[str, Any]] = []
    for src, dst in targets:
        if not os.path.lexists(dst):
            removed.append({"path": str(dst), "action": "not_present"})
            continue
        if not dst.is_symlink():
            removed.append({"path": str(dst), "action": "skipped_non_symlink"})
            continue
        points_to_repo = False
        try:
            points_to_repo = dst.resolve() == src.resolve()
        except OSError:
            points_to_repo = False
        if not points_to_repo and dst.exists():
            removed.append({"path": str(dst), "action": "skipped_foreign_symlink"})
            continue
        if not dry_run:
            os.unlink(dst)
        removed.append({"path": str(dst), "action": "unlinked"})

    cfg_path = guard_config_path()
    cfg_action = "preserved"
    if purge_config and os.path.lexists(cfg_path) and not os.path.isdir(cfg_path):
        cfg_action = "purged"
        if not dry_run:
            os.unlink(cfg_path)

    return {
        "status": "DRY_RUN" if dry_run else "OK",
        "dry_run": dry_run,
        "targets": removed,
        "guard_config_action": cfg_action,
    }


def guard_doctor(
    *,
    workspace: Optional[str] = None,
    cli_root: Optional[str] = None,
    repo_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Run one-stop installation, hook latency (<15ms), and cross-platform channel diagnostics."""
    root = _resolve_repo_root(repo_root)
    status = guard_status(workspace=workspace, cli_root=cli_root, repo_root=root)

    mod = _load_guard_module(root)
    ws = workspace or os.getcwd()
    t0 = time.perf_counter()
    mod.evaluate_hook(
        "agy",
        "PreInvocation",
        {
            "conversationId": "doctor-probe",
            "cwd": ws,
            "lastUserInput": "fix typo on line 1",
            "synthetic": True,
        },
    )
    hook_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    ego_probe = mod._probe_ego_browser()
    harness_probe = mod._probe_browser_harness()
    dtp_probe = mod._probe_devtools_active_port()
    rclone_ok = mod._probe_rclone()
    local_llm_ok = mod._probe_tcp_loopback(11435, timeout=0.2)

    funnel_bytes = status["funnel_files"]["active_bytes"]
    checks = {
        "plugin_linked": bool(status["installation"]["plugin"]["points_to_repo"]),
        "skill_linked": bool(
            status["installation"]["skill_modern"]["points_to_repo"]
            or status["installation"]["skill_legacy"]["points_to_repo"]
        ),
        "hooks_valid": bool(status["installation"]["hooks_valid"]),
        "guard_config_valid": bool(status["guard_config_valid"]),
        "hook_latency_ms": hook_ms,
        "hook_latency_under_15ms": hook_ms < 15.0,
        "ego_browser_ready": bool(ego_probe.get("installed")),
        "browser_harness_ready": bool(harness_probe.get("installed")),
        "chrome_devtools_active_port": bool(dtp_probe.get("present")),
        "rclone_ready": bool(rclone_ok),
        "local_llm_11435": bool(local_llm_ok),
        "funnel_active_bytes": funnel_bytes,
    }
    healthy = (
        checks["plugin_linked"]
        and checks["skill_linked"]
        and checks["hooks_valid"]
        and checks["guard_config_valid"]
    )
    api_key_env = str(status.get("api_pool_key_env") or "AGY_GEMINI_API_KEY")
    api_enabled = bool(status.get("api_pool_enabled", False))
    api_key_present = bool(os.environ.get(api_key_env, "").strip())
    acct_urls = list(status.get("gemini_account_urls") or [])
    for idx in status.get("gemini_account_indices") or []:
        u = f"https://gemini.google.com/u/{idx}/app"
        if u not in acct_urls:
            acct_urls.append(u)
    if not acct_urls:
        acct_urls = ["https://gemini.google.com/app"]

    return {
        "status": "OK" if healthy else "DEGRADED",
        "platform": sys.platform,
        "effective_mode": status["effective_mode"],
        "checks": checks,
        "multi_pool": {
            "local_llm_11435": bool(local_llm_ok),
            "local_llm_auto": bool(status.get("local_llm_auto", True)),
            "web_account_urls": acct_urls,
            "web_account_count": len(acct_urls),
            "api_pool_enabled": api_enabled,
            "api_pool_ready": api_enabled and api_key_present,
            "api_pool_key_env": api_key_env,
        },
        "installation": status["installation"],
        "warnings": status["warnings"],
        "remediation": status["remediation"],
    }


def guard_test_prompt(
    prompt: str,
    *,
    repo_root: Optional[Path] = None,
    everyday: Optional[bool] = None,
    sensitivity: Optional[str] = None,
) -> Dict[str, Any]:
    """Evaluate prompt intent classification score, clauses, role routing, and rendered nudge (read-only)."""
    if sensitivity is not None:
        try:
            eff_sens = autopilot.normalize_trigger_sensitivity(sensitivity, strict=True)
        except ValueError as exc:
            raise GuardOpsError(str(exc)) from exc
    else:
        eff_sens = autopilot.resolve_trigger_sensitivity()

    mod = _load_guard_module(repo_root)
    classify_fn = mod.classify_prompt_intent
    try:
        sig_params = inspect.signature(classify_fn).parameters
        supports_sensitivity = "sensitivity" in sig_params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values()
        )
    except (TypeError, ValueError):
        supports_sensitivity = False

    t0 = time.perf_counter()
    if supports_sensitivity:
        res = classify_fn(prompt, everyday=everyday, sensitivity=eff_sens)
    else:
        res = classify_fn(prompt, everyday=everyday)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    would_nudge = bool(res.get("would_nudge"))
    tier = str(res.get("tier") or ("heavy" if would_nudge else "none"))
    reason = str(res.get("reason") or ("heavy_intent_prompt" if would_nudge else "below_threshold"))
    signals = list(res.get("signals") or [])
    raw_penalties = res.get("penalties")
    if isinstance(raw_penalties, dict):
        penalties: Any = dict(raw_penalties)
    elif isinstance(raw_penalties, list):
        penalties = list(raw_penalties)
    else:
        penalties = ["light_edit_anchor"] if "light_edit_anchor" in signals else []

    raw_clauses = res.get("clauses")
    if isinstance(raw_clauses, list):
        clauses = list(raw_clauses)
    else:
        clauses = [c.strip() for c in re.split(r"[;\n。！？]+", str(prompt or "").strip()) if c and c.strip()]

    norm_text = res.get("normalized_text")
    if not isinstance(norm_text, str):
        norm_text = str(prompt or "").strip()

    rec_model = res.get("recommended_model")
    rec_thinking = res.get("recommended_thinking")
    if rec_model is None and would_nudge:
        if tier == "everyday":
            rec_model = "4 Hydrogen"
            rec_thinking = rec_thinking or "High"
        elif tier == "heavy":
            rec_model = "4 Neon"
            rec_thinking = rec_thinking or "XHigh"

    dispatch_decision = res.get("dispatch_decision")
    if dispatch_decision is None:
        dispatch_decision = "nudge" if would_nudge else ("override" if res.get("override") else "none")

    return {
        "status": "OK",
        "trigger_sensitivity": eff_sens,
        "would_nudge": would_nudge,
        "tier": tier,
        "reason": reason,
        "score": int(res.get("score") or 0),
        "override": bool(res.get("override")),
        "worker_exempt": bool(res.get("worker_exempt", False)),
        "repo_planning": bool(res.get("repo_planning", False)),
        "execution_writing": bool(res.get("execution_writing", False)),
        "normalized_text": norm_text,
        "clauses": clauses,
        "signals": signals,
        "matched_signals": signals,
        "penalties": penalties,
        "recommended_model": rec_model,
        "recommended_thinking": rec_thinking,
        "dispatch_decision": dispatch_decision,
        "dispatch_action": dispatch_decision,
        "bg_skip_reason": res.get("bg_skip_reason"),
        "rendered_nudge": str(res.get("rendered_nudge") or ""),
        "elapsed_ms": elapsed_ms,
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
        aliases=["set-mode"],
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

    p_install = guard_sub.add_parser(
        "install",
        parents=common_parents,
        help="Idempotently link plugin & skill symlinks and initialize advisory guard.json",
    )
    p_install.add_argument(
        "--mode",
        choices=VALID_MODES,
        default="advisory",
        help="Initial mode if guard.json does not exist (default: advisory)",
    )
    p_install.add_argument(
        "--browser-policy",
        choices=VALID_BROWSER_POLICIES,
        default=None,
        help="Initial/target browser_policy in guard.json (default: existing-first)",
    )
    p_install.add_argument(
        "--trigger-sensitivity",
        choices=VALID_TRIGGER_SENSITIVITIES,
        default=None,
        help="Initial/target trigger_sensitivity in guard.json (default: balanced)",
    )
    p_install.add_argument(
        "--warm-daemon",
        action="store_true",
        default=False,
        help="Opt in to auto_warm_daemon when initializing guard.json (ignored for existing-only)",
    )
    p_install.add_argument("--legacy-skill", action="store_true", default=False)
    p_install.add_argument("--force", action="store_true", default=False)
    p_install.add_argument("--dry-run", action="store_true", default=False)
    p_install.add_argument("--workspace", default=None)

    p_uninstall = guard_sub.add_parser(
        "uninstall",
        parents=common_parents,
        help="Unlink repo-owned plugin/skill symlinks cleanly",
    )
    p_uninstall.add_argument("--purge-config", action="store_true", default=False)
    p_uninstall.add_argument("--dry-run", action="store_true", default=False)

    p_doctor = guard_sub.add_parser(
        "doctor",
        parents=common_parents,
        help="Check installation, hook latency (<15ms), and macOS/Linux channel health",
    )
    p_doctor.add_argument("--workspace", default=None)
    p_doctor.add_argument("--json", action="store_true", default=False)

    p_test_prompt = guard_sub.add_parser(
        "test-prompt",
        parents=common_parents,
        help="Test heavy/everyday prompt classification score and matched signals",
    )
    p_test_prompt.add_argument("prompt_text", help="Prompt text to inspect")
    p_test_prompt.add_argument(
        "--no-everyday",
        action="store_true",
        default=False,
        help="Disable everyday auto-trigger tier during test-prompt evaluation",
    )
    p_test_prompt.add_argument(
        "--sensitivity",
        choices=VALID_TRIGGER_SENSITIVITIES,
        default=None,
        help="Optional trigger_sensitivity override for test-prompt evaluation",
    )

    p_everyday = guard_sub.add_parser(
        "everyday",
        parents=common_parents,
        help="Toggle everyday conversation auto-triggering (on | off) in guard.json",
    )
    p_everyday.add_argument("state", choices=("on", "off"), help="Enable or disable everyday auto-trigger")

    p_bp = guard_sub.add_parser(
        "browser-policy",
        parents=common_parents,
        help="Persist global browser_policy (existing-only | existing-first | warm-pool) in guard.json",
    )
    p_bp.add_argument(
        "policy",
        choices=VALID_BROWSER_POLICIES,
        help="Target browser policy",
    )

    p_sens = guard_sub.add_parser(
        "sensitivity",
        parents=common_parents,
        help="Persist global trigger_sensitivity (conservative | balanced | proactive) in guard.json",
    )
    p_sens.add_argument(
        "sensitivity",
        choices=VALID_TRIGGER_SENSITIVITIES,
        help="Target trigger sensitivity",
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
    if action in ("mode", "set-mode"):
        return guard_set_mode(
            getattr(args, "target_mode"),
            yes=bool(getattr(args, "yes", False)),
        )
    if action == "everyday":
        return guard_set_everyday(getattr(args, "state") == "on")
    if action == "browser-policy":
        return guard_set_browser_policy(getattr(args, "policy"))
    if action == "sensitivity":
        return guard_set_sensitivity(getattr(args, "sensitivity"))
    if action == "reset-env":
        return guard_reset_env(
            getattr(args, "workspace"),
            yes=bool(getattr(args, "yes", False)),
        )
    if action == "install":
        return guard_install(
            mode=getattr(args, "mode", "advisory"),
            browser_policy=getattr(args, "browser_policy", None),
            trigger_sensitivity=getattr(args, "trigger_sensitivity", None),
            warm_daemon=bool(getattr(args, "warm_daemon", False)),
            legacy_skill=bool(getattr(args, "legacy_skill", False)),
            force=bool(getattr(args, "force", False)),
            dry_run=bool(getattr(args, "dry_run", False)),
            workspace=getattr(args, "workspace", None),
        )
    if action == "uninstall":
        return guard_uninstall(
            purge_config=bool(getattr(args, "purge_config", False)),
            dry_run=bool(getattr(args, "dry_run", False)),
        )
    if action == "doctor":
        return guard_doctor(
            workspace=getattr(args, "workspace", None),
            cli_root=cli_root,
        )
    if action == "test-prompt":
        ev_override = False if getattr(args, "no_everyday", False) else None
        return guard_test_prompt(
            getattr(args, "prompt_text", ""),
            everyday=ev_override,
            sensitivity=getattr(args, "sensitivity", None),
        )
    raise GuardOpsError(f"Unknown guard action: {action!r}")
