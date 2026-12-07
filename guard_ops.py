#!/usr/bin/env python3
"""First-class operations and observability helpers for agy-guard."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.util
import inspect
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

import analytics  # noqa: E402
import autopilot  # noqa: E402
from _bridge_util import DEFAULT_BRIDGE_ROOT, _atomic_write_text, _home_dir, load_guard_config_file  # noqa: E402

GUARD_OPS_VERSION = "3.2.0"
DEFAULT_FUNNEL_MAX_BYTES = analytics.DEFAULT_FUNNEL_MAX_BYTES
DEFAULT_FUNNEL_MAX_ARCHIVES = analytics.DEFAULT_FUNNEL_MAX_ARCHIVES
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
_resolve_funnel_max_bytes = analytics._resolve_funnel_max_bytes
_resolve_funnel_max_archives = analytics._resolve_funnel_max_archives


class GuardOpsError(Exception):
    """Controlled operational error raised by guard_ops commands."""


def guard_config_path() -> Path:
    return _home_dir() / ".config" / "agy-gemini-bridge" / "guard.json"


def guard_cache_dir() -> Path:
    return _home_dir() / ".cache" / "agy-guard"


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
    """Resolve bridge root and telemetry dir with conflict detection."""
    cli_clean = cli_root.strip() if isinstance(cli_root, str) else ""
    canon_raw, legacy_raw = os.environ.get("AGY_GEMINI_BRIDGE_ROOT", "").strip(), os.environ.get("AGY_BRIDGE_ROOT", "").strip()
    canon_res = Path(canon_raw).expanduser().resolve() if canon_raw else None
    legacy_res = Path(legacy_raw).expanduser().resolve() if legacy_raw else None
    conflict = (
        "Both AGY_GEMINI_BRIDGE_ROOT and AGY_BRIDGE_ROOT are set to different paths; AGY_GEMINI_BRIDGE_ROOT takes precedence."
        if (canon_res is not None and legacy_res is not None and canon_res != legacy_res) else None
    )
    if cli_clean:
        resolved_root, root_source = Path(cli_clean).expanduser().resolve(), "cli"
    elif canon_res is not None:
        resolved_root, root_source = canon_res, "env:AGY_GEMINI_BRIDGE_ROOT"
    elif legacy_res is not None:
        resolved_root, root_source = legacy_res, "env:AGY_BRIDGE_ROOT"
    else:
        resolved_root, root_source = DEFAULT_BRIDGE_ROOT.expanduser().resolve(), "default"
    telem_raw = os.environ.get("AGY_BRIDGE_TELEMETRY_DIR", "").strip()
    telemetry_dir = Path(telem_raw).expanduser().resolve() if telem_raw else (resolved_root.parent / "telemetry")
    return {
        "resolved_root": str(resolved_root), "root_source": root_source,
        "telemetry_dir": str(telemetry_dir), "telemetry_source": "env:AGY_BRIDGE_TELEMETRY_DIR" if telem_raw else "derived",
        "conflict_warning": conflict,
        "agy_gemini_bridge_root": str(canon_res) if canon_res else None,
        "agy_bridge_root": str(legacy_res) if legacy_res else None,
    }


def _read_guard_json_strict(cfg_path: Path) -> Tuple[Optional[Dict[str, Any]], bool, Optional[str]]:
    if not os.path.lexists(cfg_path):
        return None, True, None
    data = load_guard_config_file(cfg_path)
    if data:
        return data, True, None
    try:
        parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
        if isinstance(parsed, dict):
            return parsed, True, None
        return None, False, f"guard.json must contain a JSON object, got {type(parsed).__name__}"
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, False, f"Failed to read/parse guard.json: {type(exc).__name__}: {exc}"


def _setting_source(env_key: Optional[str], cfg: Optional[Dict[str, Any]], cfg_key: str, clamp_fn: Any, lo: float, hi: float) -> str:
    if env_key:
        raw_env = os.environ.get(env_key, "").strip()
        if raw_env and clamp_fn(raw_env, minimum=lo, maximum=hi) is not None:
            return "env"
    if isinstance(cfg, dict) and clamp_fn(cfg.get(cfg_key), minimum=lo, maximum=hi) is not None:
        return "guard.json"
    return "default"


def _read_guard_config_state() -> Dict[str, Any]:
    """Inspect ~/.config/agy-gemini-bridge/guard.json and AGY_BRIDGE_GUARD_MODE."""
    cfg_path, exists = guard_config_path(), os.path.lexists(guard_config_path())
    config_data, config_valid, config_error = _read_guard_json_strict(cfg_path)
    config_mode: Optional[str] = None
    if config_valid and isinstance(config_data, dict) and config_data.get("mode") is not None:
        raw_mode = str(config_data["mode"]).strip().lower()
        if raw_mode in VALID_MODES:
            config_mode = raw_mode
        else:
            config_valid, config_error = False, f"Invalid mode {config_data['mode']!r} in guard.json; expected one of {', '.join(VALID_MODES)}"

    raw_env_mode = os.environ.get("AGY_BRIDGE_GUARD_MODE", "").strip().lower()
    env_mode_warning = f"Ignoring invalid AGY_BRIDGE_GUARD_MODE={raw_env_mode!r}; expected one of {', '.join(VALID_MODES)}." if raw_env_mode and raw_env_mode not in VALID_MODES else None
    if raw_env_mode in VALID_MODES:
        effective_mode, config_source = raw_env_mode, "env"
    elif config_valid and config_mode in VALID_MODES:
        effective_mode, config_source = config_mode, "guard.json"
    else:
        effective_mode, config_source = DEFAULT_MODE, "default"

    eff_bp, eff_sens, eff_no_launch = autopilot.resolve_browser_policy(cfg=config_data, env=os.environ), autopilot.resolve_trigger_sensitivity(cfg=config_data, env=os.environ), autopilot.effective_no_launch(cfg=config_data, env=os.environ)
    eff_auto_warm = bool(config_data["auto_warm_daemon"]) if isinstance(config_data, dict) and config_data.get("auto_warm_daemon") is not None else (eff_bp == "warm-pool")
    if (env_warm := autopilot._env_bool("AGY_BRIDGE_AUTO_WARM")) is not None:
        eff_auto_warm = env_warm
    if eff_no_launch:
        eff_auto_warm = False
    eff_tabs, eff_bg, eff_pace = autopilot.resolve_max_parallel_tabs(cfg=config_data, env=os.environ), autopilot.resolve_max_concurrent_bg_jobs(cfg=config_data), autopilot.resolve_launch_pace_seconds(cfg=config_data, env=os.environ)
    eff_heavy = autopilot.resolve_max_heavy_tabs(max_slots=eff_tabs, cfg=config_data, env=os.environ)
    eff_attached = bool(config_data.get("existing_attached_bg_dispatch", False)) if isinstance(config_data, dict) else False
    if (env_att := autopilot._env_bool("AGY_BRIDGE_EXISTING_ATTACHED_BG_DISPATCH")) is not None:
        eff_attached = env_att
    ap_cfg = autopilot.load_autopilot_config()
    _str_opt = lambda k: str(v).strip() if isinstance(config_data, dict) and isinstance((v := config_data.get(k)), str) and v.strip() else None

    out: Dict[str, Any] = {
        "effective_mode": effective_mode, "config_source": config_source, "browser_policy": eff_bp,
        "trigger_sensitivity": eff_sens, "no_launch": eff_no_launch, "auto_warm_daemon": eff_auto_warm,
        "existing_attached_bg_dispatch": eff_attached,
        "default_engineering_model": _str_opt("default_engineering_model"), "default_engineering_thinking": _str_opt("default_engineering_thinking"),
        "local_llm_auto": bool(ap_cfg.get("local_llm_auto", True)), "gemini_account_indices": list(ap_cfg.get("gemini_account_indices") or []),
        "gemini_account_urls": list(ap_cfg.get("gemini_account_urls") or []), "api_pool_enabled": bool(ap_cfg.get("api_pool_enabled", False)),
        "api_pool_key_env": str(ap_cfg.get("api_pool_key_env") or "AGY_GEMINI_API_KEY"), "api_pool_model": str(ap_cfg.get("api_pool_model") or "gemini-2.5-pro"),
        "compact_output_default": bool(ap_cfg.get("compact_output_default", True)), "reingest_mode": str(ap_cfg.get("reingest_mode") or "structured_digest"),
        "reingest_max_chars": int(ap_cfg.get("reingest_max_chars") or 6000),
        "predispatch_tiers": list(ap_cfg.get("predispatch_tiers") or ["everyday", "research", "heavy_explicit"]),
        "max_parallel_tabs": eff_tabs, "max_concurrent_bg_jobs": eff_bg, "max_heavy_tabs": eff_heavy, "launch_pace_seconds": eff_pace,
        "guard_config_path": str(cfg_path), "guard_config_exists": exists, "guard_config_valid": config_valid,
        "guard_config_error": config_error, "guard_config_mode": config_mode, "guard_config_data": config_data, "env_mode_warning": env_mode_warning,
    }
    for env_k, cfg_k, fn, lo, hi in (
        ("AGY_BRIDGE_MAX_PARALLEL_TABS", "max_parallel_tabs", autopilot._clamp_int, autopilot.MIN_PARALLEL_TABS, autopilot.MAX_PARALLEL_TABS),
        (None, "max_concurrent_bg_jobs", autopilot._clamp_int, autopilot.MIN_CONCURRENT_BG_JOBS, autopilot.MAX_CONCURRENT_BG_JOBS),
        ("AGY_BRIDGE_MAX_HEAVY_TABS", "max_heavy_tabs", autopilot._clamp_int, autopilot.MIN_HEAVY_TABS, eff_tabs),
        ("AGY_BRIDGE_LAUNCH_PACE_SECONDS", "launch_pace_seconds", autopilot._clamp_float, autopilot.MIN_LAUNCH_PACE_SECONDS, autopilot.MAX_LAUNCH_PACE_SECONDS),
    ):
        out[f"{cfg_k}_source"] = _setting_source(env_k, config_data, cfg_k, fn, lo, hi)
    return out


def _inspect_single_env_snapshot(snap_path: Path, ws_hash: str, now: float) -> Dict[str, Any]:
    """Read and evaluate one env_<hash>.json snapshot without mutating it."""
    base: Dict[str, Any] = {
        "workspace_hash": ws_hash, "path": str(snap_path), "exists": False, "valid": False, "expired": True,
        "age_s": None, "ttl_s": None, "ts_utc": None, "platform": None, "devtools_active_port": None,
        "browser_harness": None, "rclone_available": None, "local_llm_11435": None, "error": None,
    }
    if not os.path.lexists(snap_path):
        return base
    try:
        data = json.loads(snap_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"Expected JSON object, got {type(data).__name__}")
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        return {**base, "exists": True, "error": f"Corrupted env snapshot: {type(exc).__name__}: {exc}"}
    ttl_raw, created_raw = data.get("ttl_s", ENV_CACHE_TTL_SECONDS), data.get("created_at")
    ttl_s = float(ttl_raw) if isinstance(ttl_raw, (int, float)) and not isinstance(ttl_raw, bool) else float(ENV_CACHE_TTL_SECONDS)
    age_s, expired = None, True
    if isinstance(created_raw, (int, float)) and not isinstance(created_raw, bool):
        delta = now - float(created_raw)
        age_s, expired = round(max(0.0, delta), 3), (ttl_s <= 0 or delta > ttl_s)
    return {
        **base, "exists": True, "valid": True, "expired": expired, "age_s": age_s, "ttl_s": ttl_s,
        **{k: data.get(k) for k in ("ts_utc", "platform", "devtools_active_port", "browser_harness", "ego_browser", "rclone_available", "local_llm_11435")},
    }


def _resolve_repo_root(repo_root: Optional[Path] = None) -> Path:
    return Path(repo_root).expanduser().resolve() if repo_root is not None else Path(__file__).resolve().parent


def _load_guard_module(repo_root: Optional[Path] = None) -> Any:
    script = _resolve_repo_root(repo_root) / "plugins" / "agy-gemini-bridge" / "scripts" / "agy_guard.py"
    if not script.is_file():
        raise GuardOpsError(f"agy_guard.py not found at {script}")
    spec = importlib.util.spec_from_file_location("agy_guard_runtime", str(script))
    if spec is None or spec.loader is None:
        raise GuardOpsError(f"Failed to load agy_guard module from {script}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _check_symlink_target(target: Path, expected_src: Path) -> Dict[str, Any]:
    exists, is_symlink = os.path.lexists(target), target.is_symlink()
    broken = is_symlink and not target.exists()
    resolved: Optional[str] = None
    if exists and not broken:
        with contextlib.suppress(OSError):
            resolved = str(target.resolve())
    return {
        "path": str(target), "exists": exists, "is_symlink": is_symlink, "broken": broken,
        "resolved": resolved, "points_to_repo": bool(resolved and resolved == str(expected_src.resolve())),
    }


def _install_link_specs(root: Path, *, include_legacy: bool) -> List[Tuple[Path, Path]]:
    home = _home_dir()
    specs = [(root / "plugins" / "agy-gemini-bridge", home / PLUGIN_INSTALL_REL), (root / "skills" / "agy-gemini-bridge", home / SKILL_INSTALL_MODERN_REL)]
    if include_legacy:
        specs.append((root / "skills" / "agy-gemini-bridge", home / SKILL_INSTALL_LEGACY_REL))
    return specs


def _inspect_installation(repo_root: Optional[Path] = None) -> Dict[str, Any]:
    root = _resolve_repo_root(repo_root)
    targets = _install_link_specs(root, include_legacy=True)
    plugin_info, skill_mod, skill_leg = (_check_symlink_target(dst, src) for src, dst in targets)
    plugin_dst = targets[0][1]
    hooks_file, guard_script = plugin_dst / "hooks.json", plugin_dst / "scripts" / "agy_guard.py"
    hooks_valid, hooks_error = False, None
    if hooks_file.is_file():
        try:
            parsed = json.loads(hooks_file.read_text(encoding="utf-8"))
            hooks_valid = isinstance(parsed, dict) and "agy-gemini-bridge-guard" in parsed
        except Exception as exc:
            hooks_error = f"{type(exc).__name__}: {exc}"
    warnings: List[str] = []
    if not plugin_info["exists"] or plugin_info["broken"]:
        warnings.append(f"MISSING_PLUGIN: run `agy-bridge guard install` to link {plugin_dst}")
    elif not hooks_valid or not guard_script.is_file():
        warnings.append(f"BROKEN_PLUGIN_HOOKS: hooks_valid={hooks_valid}, script_exists={guard_script.is_file()}")
    if not ((skill_mod["exists"] and not skill_mod["broken"]) or (skill_leg["exists"] and not skill_leg["broken"])):
        warnings.append(f"MISSING_SKILL: run `agy-bridge guard install` to link {targets[1][1]}")
    return {
        "installed": not warnings, "broken": bool(plugin_info["broken"] or skill_mod["broken"] or skill_leg["broken"]),
        "plugin": plugin_info, "skill_modern": skill_mod, "skill_legacy": skill_leg,
        "hooks_valid": hooks_valid, "hooks_error": hooks_error, "guard_script_exists": guard_script.is_file(), "warnings": warnings,
    }


def _inspect_env_snapshots(workspace: Optional[str], now: float) -> Dict[str, Any]:
    cache_dir, ws_clean = guard_cache_dir(), (workspace.strip() if isinstance(workspace, str) else "")
    if ws_clean:
        ws_hash = compute_workspace_hash(ws_clean)
        snap = _inspect_single_env_snapshot(cache_dir / f"env_{ws_hash}.json", ws_hash, now)
        return {"workspace_hash": ws_hash, "cache_dir": str(cache_dir), "env_snapshot": snap, "env_snapshots": [snap]}
    entries = sorted(os.scandir(cache_dir), key=lambda e: e.name) if cache_dir.is_dir() else []
    snapshots = [_inspect_single_env_snapshot(Path(e.path), m.group(1), now) for e in entries if (m := _ENV_SNAPSHOT_NAME_RE.match(e.name))]
    return {"workspace_hash": None, "cache_dir": str(cache_dir), "env_snapshot": snapshots[0] if len(snapshots) == 1 else None, "env_snapshots": snapshots}


def _inspect_funnel_files(telemetry_dir: Path) -> Dict[str, Any]:
    max_bytes, max_archives = _resolve_funnel_max_bytes(), _resolve_funnel_max_archives()
    specs = [("active", "guard_funnel.jsonl")] + [(f".{k}", f"guard_funnel.jsonl.{k}") for k in range(1, max_archives + 1)]
    files, active_bytes, total_bytes, archive_count, active_exists = [], 0, 0, 0, False
    for label, filename in specs:
        fpath = telemetry_dir / filename
        exists, size = fpath.is_file(), 0
        if exists:
            with contextlib.suppress(OSError):
                size = int(fpath.stat().st_size)
        total_bytes += size
        if label == "active":
            active_exists, active_bytes = exists, size
        elif exists:
            archive_count += 1
        files.append({"label": label, "name": filename, "path": str(fpath), "exists": exists, "bytes": size})
    return {"active_path": str(telemetry_dir / "guard_funnel.jsonl"), "active_exists": active_exists, "active_bytes": active_bytes, "max_bytes": max_bytes, "max_archives": max_archives, "total_bytes": total_bytes, "archive_count": archive_count, "rotated": archive_count > 0, "rotation_needed": active_bytes >= max_bytes, "files": files}


_STATUS_CFG_KEYS = (
    "effective_mode", "browser_policy", "trigger_sensitivity", "no_launch", "auto_warm_daemon",
    "existing_attached_bg_dispatch", "default_engineering_model", "default_engineering_thinking",
    "local_llm_auto", "gemini_account_indices", "gemini_account_urls", "api_pool_enabled",
    "api_pool_key_env", "api_pool_model", "compact_output_default", "reingest_mode", "reingest_max_chars",
    "predispatch_tiers", "max_parallel_tabs", "max_parallel_tabs_source", "max_concurrent_bg_jobs",
    "max_concurrent_bg_jobs_source", "max_heavy_tabs", "max_heavy_tabs_source", "launch_pace_seconds",
    "launch_pace_seconds_source", "config_source", "guard_config_path", "guard_config_exists",
    "guard_config_valid", "guard_config_error", "env_mode_warning",
)


def guard_status(workspace: Optional[str] = None, cli_root: Optional[str] = None, repo_root: Optional[Path] = None) -> Dict[str, Any]:
    """Inspect effective guard mode, installation, paths, env snapshots, and funnel rotation."""
    paths, cfg = inspect_bridge_paths(cli_root=cli_root), _read_guard_config_state()
    env_info = _inspect_env_snapshots(workspace, time.time())
    telem_dir = Path(paths["telemetry_dir"])
    funnel_files, installation = _inspect_funnel_files(telem_dir), _inspect_installation(repo_root=repo_root)
    warnings = list(installation["warnings"]) + [w for w in (cfg["guard_config_error"], cfg["env_mode_warning"], paths["conflict_warning"]) if w]
    if telem_dir.is_dir():
        try:
            stray_baks = sorted(p.name for p in telem_dir.iterdir() if ".bak" in p.name and (p.is_file() or p.is_symlink()))
        except OSError:
            stray_baks = []
        if stray_baks:
            suffix = f" (+{len(stray_baks) - 5} more)" if len(stray_baks) > 5 else ""
            warnings.append(f"Stray backup files detected in telemetry dir: {', '.join(stray_baks[:5])}{suffix}.")
    everyday_auto = True
    with contextlib.suppress(Exception):
        everyday_auto = bool(_load_guard_module(repo_root)._load_guard_config_options().get("everyday_auto", True))
    return {
        "status": "OK" if (cfg["guard_config_valid"] and not installation["broken"]) else "DEGRADED",
        "guard_ops_version": GUARD_OPS_VERSION, "everyday_auto": everyday_auto,
        **{k: cfg[k] for k in _STATUS_CFG_KEYS},
        "resolved_root": paths["resolved_root"], "root_source": paths["root_source"],
        "telemetry_dir": paths["telemetry_dir"], "telemetry_source": paths["telemetry_source"],
        "env_conflict_warning": paths["conflict_warning"],
        "workspace_hash": env_info["workspace_hash"], "cache_dir": env_info["cache_dir"],
        "env_snapshot": env_info["env_snapshot"], "env_snapshots": env_info["env_snapshots"],
        "funnel_files": funnel_files, "installation": installation,
        "warnings": warnings, "remediation": None if installation["installed"] else "agy-bridge guard install",
    }


def parse_since_days(since: Optional[str] = None, days: Optional[int] = None, default_days: int = 14) -> int:
    """Resolve lookback window in days from --since (e.g. '14d') or --days."""
    if since is not None and str(since).strip() != "":
        match = _SINCE_RE.match(str(since).strip())
        if not match:
            raise GuardOpsError(f"Invalid --since duration {since!r}; expected positive days like '14d' or '7d'.")
        parsed_days = int(match.group(1))
        if parsed_days <= 0:
            raise GuardOpsError(f"Invalid --since duration {since!r}; days must be >= 1.")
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


def guard_funnel(*, days: Optional[int] = None, since: Optional[str] = None, workspace: Optional[str] = None, include_synthetic: bool = False, cli_root: Optional[str] = None) -> Dict[str, Any]:
    """Return desensitized guard funnel and readiness summary from analytics."""
    resolved_days, paths = parse_since_days(since=since, days=days, default_days=14), inspect_bridge_paths(cli_root=cli_root)
    ws_clean = workspace.strip() if isinstance(workspace, str) else ""
    ws_hash = compute_workspace_hash(ws_clean) if ws_clean else None
    summarize_fn = getattr(analytics, "summarize_guard_funnel", None)
    if not callable(summarize_fn):
        raise GuardOpsError("analytics.summarize_guard_funnel is unavailable in current analytics module.")
    summary = summarize_fn(Path(paths["telemetry_dir"]), days=resolved_days, include_synthetic=bool(include_synthetic), workspace_hash=ws_hash)
    if not isinstance(summary, dict):
        raise GuardOpsError(f"Unexpected summarize_guard_funnel return type: {type(summary).__name__}")
    out = dict(summary)
    for k, v in (("days", resolved_days), ("include_synthetic", bool(include_synthetic)), ("workspace_hash", ws_hash), ("resolved_root", paths["resolved_root"]), ("telemetry_dir", paths["telemetry_dir"]), ("env_conflict_warning", paths["conflict_warning"])):
        out.setdefault(k, v)
    return out


def _update_guard_config_json(mutator: Callable[[Dict[str, Any], Dict[str, Any]], None]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Atomically read, validate, mutate, and write ~/.config/agy-gemini-bridge/guard.json."""
    cfg_path = guard_config_path()
    with autopilot._guard_config_lock(cfg_path):
        existing_data: Dict[str, Any] = {}
        if os.path.lexists(cfg_path):
            parsed, valid, err = _read_guard_json_strict(cfg_path)
            if not valid or parsed is None:
                raise GuardOpsError(f"Refusing to overwrite corrupted guard config at {cfg_path}: {err}")
            existing_data = dict(parsed)
        updated = dict(existing_data)
        mutator(updated, existing_data)
        try:
            _atomic_write_text(cfg_path, json.dumps(updated, indent=2, ensure_ascii=False) + "\n", mode=0o600, dir_mode=0o700, fsync=True)
        except Exception as exc:
            raise GuardOpsError(f"Failed to write guard config at {cfg_path}: {type(exc).__name__}: {exc}") from exc
        return existing_data, updated


def _normalize_or_raise(norm_fn: Callable[..., str], val: str) -> str:
    try:
        return norm_fn(val, strict=True)
    except ValueError as exc:
        raise GuardOpsError(str(exc)) from exc


def guard_set_mode(mode: str, *, yes: bool = False) -> Dict[str, Any]:
    """Atomically update mode in ~/.config/agy-gemini-bridge/guard.json."""
    mode_clean = str(mode or "").strip().lower()
    if mode_clean not in VALID_MODES:
        raise GuardOpsError(f"Invalid guard mode {mode!r}; expected one of: {', '.join(VALID_MODES)}.")
    if mode_clean == "enforce" and not yes:
        raise GuardOpsError("Refusing to enable global 'enforce' mode without explicit --yes confirmation. guard.json applies globally to all workspaces on this machine.")
    existing, updated = _update_guard_config_json(lambda u, _e: u.__setitem__("mode", mode_clean))
    prev = str(existing["mode"]).strip().lower() if existing.get("mode") is not None else None
    env_mode = os.environ.get("AGY_BRIDGE_GUARD_MODE", "").strip().lower()
    env_ov = env_mode if env_mode in VALID_MODES else None
    return {
        "status": "OK", "guard_config_path": str(guard_config_path()), "previous_mode": prev, "mode": mode_clean,
        "effective_mode": env_ov or mode_clean, "config_source": "env" if env_ov else "guard.json",
        "env_override": env_ov, "preserved_keys": [k for k in updated if k != "mode"],
    }


def guard_set_everyday(enabled: bool) -> Dict[str, Any]:
    """Persist everyday_auto toggle in guard.json."""
    existing, _ = _update_guard_config_json(lambda u, _e: u.__setitem__("everyday_auto", bool(enabled)))
    return {"status": "OK", "guard_config_path": str(guard_config_path()), "previous_everyday_auto": bool(existing.get("everyday_auto", True)), "everyday_auto": bool(enabled)}


def guard_set_browser_policy(policy: str) -> Dict[str, Any]:
    """Persist global browser_policy (existing-only | existing-first | warm-pool) in guard.json."""
    norm = _normalize_or_raise(autopilot.normalize_browser_policy, policy)
    existing, updated = _update_guard_config_json(lambda u, _e: u.update({"browser_policy": norm, "auto_warm_daemon": norm == "warm-pool"}))
    prev = existing.get("browser_policy")
    return {
        "status": "OK", "guard_config_path": str(guard_config_path()),
        "previous_browser_policy": autopilot.normalize_browser_policy(prev) if prev is not None and str(prev).strip() else None,
        "browser_policy": norm, "effective_browser_policy": autopilot.resolve_browser_policy(cfg=updated),
        "auto_warm_daemon": bool(updated["auto_warm_daemon"]), "no_launch": autopilot.effective_no_launch(cfg=updated),
    }


def guard_set_sensitivity(sensitivity: str) -> Dict[str, Any]:
    """Persist global trigger_sensitivity (conservative | balanced | proactive) in guard.json."""
    norm = _normalize_or_raise(autopilot.normalize_trigger_sensitivity, sensitivity)
    existing, updated = _update_guard_config_json(lambda u, _e: u.__setitem__("trigger_sensitivity", norm))
    prev = existing.get("trigger_sensitivity")
    return {
        "status": "OK", "guard_config_path": str(guard_config_path()),
        "previous_trigger_sensitivity": autopilot.normalize_trigger_sensitivity(prev) if prev is not None and str(prev).strip() else None,
        "trigger_sensitivity": norm, "effective_trigger_sensitivity": autopilot.resolve_trigger_sensitivity(cfg=updated),
    }


def guard_reset_env(workspace: str, *, yes: bool = False) -> Dict[str, Any]:
    """Delete only the exact ~/.cache/agy-guard/env_<ws_hash>.json file (dry-run by default)."""
    ws_clean = workspace.strip() if isinstance(workspace, str) else ""
    if not ws_clean:
        raise GuardOpsError("--workspace is required for guard reset-env.")
    ws_hash = compute_workspace_hash(ws_clean)
    try:
        real_ws = os.path.realpath(os.path.expanduser(ws_clean))
    except OSError:
        real_ws = ws_clean
    cache_dir, target_filename = guard_cache_dir(), f"env_{ws_hash}.json"
    target_path = cache_dir / target_filename
    if target_path.name != target_filename or target_path.parent != cache_dir:
        raise GuardOpsError(f"Refusing unexpected cache target path: {target_path}")
    existed = os.path.lexists(target_path) and not os.path.isdir(target_path)
    base = {"workspace": real_ws, "workspace_hash": ws_hash, "target_path": str(target_path)}
    if not yes:
        return {**base, "status": "DRY_RUN", "dry_run": True, "exists": existed, "planned_delete": str(target_path) if existed else None, "deleted": False, "deleted_path": None}
    deleted, deleted_path = False, None
    if existed:
        try:
            os.unlink(target_path)
            deleted, deleted_path = True, str(target_path)
        except OSError as exc:
            raise GuardOpsError(f"Failed to delete env snapshot {target_path}: {type(exc).__name__}: {exc}") from exc
    return {**base, "status": "OK", "dry_run": False, "existed": existed, "planned_delete": None, "deleted": deleted, "deleted_path": deleted_path}


def _link_target_safely(src: Path, dst: Path, *, force: bool = False, dry_run: bool = False) -> Dict[str, Any]:
    if not src.exists():
        raise GuardOpsError(f"Source path missing: {src}")
    src_resolved, exists = src.resolve(), os.path.lexists(dst)
    if exists:
        if dst.is_symlink() and not dst.exists():
            action = "relink_broken"
        else:
            with contextlib.suppress(OSError):
                if dst.resolve() == src_resolved and dst.is_symlink():
                    return {"target": str(dst), "source": str(src_resolved), "action": "already_linked", "backup": None}
            if not force:
                raise GuardOpsError(f"Target already exists and does not point to {src_resolved}: {dst}. Pass --force to back up and replace.")
            action = "backup_and_relink"
    else:
        action = "symlink_created"
    backup_path: Optional[str] = None
    if not dry_run:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if exists:
            if dst.is_symlink():
                os.unlink(dst)
            else:
                backup = dst.parent / f"{dst.name}.bak.{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
                os.replace(dst, backup)
                backup_path = str(backup)
        os.symlink(str(src_resolved), str(dst))
    return {"target": str(dst), "source": str(src_resolved), "action": action, "backup": backup_path}


def guard_install(
    *, mode: str = "advisory", browser_policy: Optional[str] = None, trigger_sensitivity: Optional[str] = None,
    warm_daemon: bool = False, legacy_skill: bool = False, force: bool = False, dry_run: bool = False,
    workspace: Optional[str] = None, repo_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Install plugin & skill symlinks, initialize guard.json if absent, and warm up SessionStart."""
    mode_clean = str(mode or "advisory").strip().lower()
    if mode_clean not in VALID_MODES:
        raise GuardOpsError(f"Invalid guard mode {mode!r}; expected one of: {', '.join(VALID_MODES)}.")
    norm_bp = _normalize_or_raise(autopilot.normalize_browser_policy, browser_policy) if browser_policy is not None else None
    norm_sens = _normalize_or_raise(autopilot.normalize_trigger_sensitivity, trigger_sensitivity) if trigger_sensitivity is not None else None
    root = _resolve_repo_root(repo_root)
    links = [_link_target_safely(src, dst, force=force, dry_run=dry_run) for src, dst in _install_link_specs(root, include_legacy=legacy_skill)]

    cfg_path, cfg_action = guard_config_path(), "preserved_existing"
    if not os.path.lexists(cfg_path):
        init_bp = norm_bp if norm_bp is not None else DEFAULT_BROWSER_POLICY
        init_sens = norm_sens if norm_sens is not None else DEFAULT_TRIGGER_SENSITIVITY
        eff_warm = False if init_bp == "existing-only" else (True if init_bp == "warm-pool" else bool(warm_daemon))
        cfg_action = f"initialized:{mode_clean}"
        if not dry_run:
            guard_set_mode(mode_clean, yes=(mode_clean == "enforce"))
            patch: Dict[str, Any] = {"browser_policy": init_bp, "trigger_sensitivity": init_sens, "auto_warm_daemon": eff_warm}
            if mode_clean != "off":
                patch.update({"autopilot": True, "everyday_auto": True, "background_dispatch": True})
            autopilot.save_guard_config_patch(patch)
        eff_sens = init_sens
    else:
        parts = []
        for label, val, fn in (("browser_policy", norm_bp, guard_set_browser_policy), ("trigger_sensitivity", norm_sens, guard_set_sensitivity)):
            if val is not None:
                parts.append(f"{label}:{val}")
                if not dry_run:
                    fn(val)
        if parts:
            cfg_action = "updated_" + "+".join(parts)
        eff_sens = norm_sens if norm_sens is not None else autopilot.resolve_trigger_sensitivity(cfg=_read_guard_config_state().get("guard_config_data"))

    session_warmup = None
    if not dry_run:
        mod, prev_warm = _load_guard_module(root), os.environ.get("AGY_BRIDGE_AUTO_WARM")
        os.environ["AGY_BRIDGE_AUTO_WARM"] = "0"
        try:
            session_warmup = mod.evaluate_hook("agy", "SessionStart", {"conversationId": "guard-install-warmup", "cwd": workspace or os.getcwd()})
        finally:
            if prev_warm is None:
                os.environ.pop("AGY_BRIDGE_AUTO_WARM", None)
            else:
                os.environ["AGY_BRIDGE_AUTO_WARM"] = prev_warm
    return {
        "status": "OK" if not dry_run else "DRY_RUN", "dry_run": dry_run, "links": links,
        "guard_config_path": str(cfg_path), "guard_config_action": cfg_action,
        "trigger_sensitivity": eff_sens, "session_warmup": session_warmup,
        "notice": "Start a new session or run `agy -r <conversationId>` to reload hooks.",
    }


def guard_uninstall(*, purge_config: bool = False, dry_run: bool = False, repo_root: Optional[Path] = None) -> Dict[str, Any]:
    """Remove repo-owned plugin/skill symlinks cleanly without touching user directories."""
    root = _resolve_repo_root(repo_root)
    removed: List[Dict[str, Any]] = []
    for src, dst in _install_link_specs(root, include_legacy=True):
        if not os.path.lexists(dst):
            removed.append({"path": str(dst), "action": "not_present"})
        elif not dst.is_symlink():
            removed.append({"path": str(dst), "action": "skipped_non_symlink"})
        else:
            points = False
            with contextlib.suppress(OSError):
                points = dst.resolve() == src.resolve()
            if not points and dst.exists():
                removed.append({"path": str(dst), "action": "skipped_foreign_symlink"})
            else:
                if not dry_run:
                    os.unlink(dst)
                removed.append({"path": str(dst), "action": "unlinked"})
    cfg_path, cfg_action = guard_config_path(), "preserved"
    if purge_config and os.path.lexists(cfg_path) and not os.path.isdir(cfg_path):
        cfg_action = "purged"
        if not dry_run:
            os.unlink(cfg_path)
    return {"status": "DRY_RUN" if dry_run else "OK", "dry_run": dry_run, "targets": removed, "guard_config_action": cfg_action}


def guard_doctor(*, workspace: Optional[str] = None, cli_root: Optional[str] = None, repo_root: Optional[Path] = None) -> Dict[str, Any]:
    """Run one-stop installation, hook latency (<15ms), and cross-platform channel diagnostics."""
    root = _resolve_repo_root(repo_root)
    status, mod = guard_status(workspace=workspace, cli_root=cli_root, repo_root=root), _load_guard_module(root)
    t0 = time.perf_counter()
    mod.evaluate_hook("agy", "PreInvocation", {"conversationId": "doctor-probe", "cwd": workspace or os.getcwd(), "lastUserInput": "fix typo on line 1", "synthetic": True})
    hook_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    ego_probe, harness_probe, dtp_probe, rclone_ok, local_ok = mod._probe_ego_browser(), mod._probe_browser_harness(), mod._probe_devtools_active_port(), mod._probe_rclone(), mod._probe_tcp_loopback(11435, timeout=0.2)
    inst = status["installation"]
    checks = {
        "plugin_linked": bool(inst["plugin"]["points_to_repo"]),
        "skill_linked": bool(inst["skill_modern"]["points_to_repo"] or inst["skill_legacy"]["points_to_repo"]),
        "hooks_valid": bool(inst["hooks_valid"]), "guard_config_valid": bool(status["guard_config_valid"]),
        "hook_latency_ms": hook_ms, "hook_latency_under_15ms": hook_ms < 15.0,
        "ego_browser_ready": bool(ego_probe.get("installed")), "browser_harness_ready": bool(harness_probe.get("installed")),
        "chrome_devtools_active_port": bool(dtp_probe.get("present")), "rclone_ready": bool(rclone_ok),
        "local_llm_11435": bool(local_ok), "funnel_active_bytes": status["funnel_files"]["active_bytes"],
    }
    healthy = all(checks[k] for k in ("plugin_linked", "skill_linked", "hooks_valid", "guard_config_valid"))
    api_key_env, api_enabled = str(status.get("api_pool_key_env") or "AGY_GEMINI_API_KEY"), bool(status.get("api_pool_enabled", False))
    acct_urls = list(dict.fromkeys([*(status.get("gemini_account_urls") or []), *(f"https://gemini.google.com/u/{i}/app" for i in (status.get("gemini_account_indices") or []))])) or ["https://gemini.google.com/app"]
    return {
        "status": "OK" if healthy else "DEGRADED", "platform": sys.platform, "effective_mode": status["effective_mode"], "checks": checks,
        "multi_pool": {
            "local_llm_11435": bool(local_ok), "local_llm_auto": bool(status.get("local_llm_auto", True)),
            "web_account_urls": acct_urls, "web_account_count": len(acct_urls),
            "api_pool_enabled": api_enabled, "api_pool_ready": api_enabled and bool(os.environ.get(api_key_env, "").strip()), "api_pool_key_env": api_key_env,
        },
        "installation": inst, "warnings": status["warnings"], "remediation": status["remediation"],
    }


def guard_test_prompt(prompt: str, *, repo_root: Optional[Path] = None, everyday: Optional[bool] = None, sensitivity: Optional[str] = None) -> Dict[str, Any]:
    """Evaluate prompt intent classification score, clauses, role routing, and rendered nudge (read-only)."""
    eff_sens = _normalize_or_raise(autopilot.normalize_trigger_sensitivity, sensitivity) if sensitivity is not None else autopilot.resolve_trigger_sensitivity()
    classify_fn = _load_guard_module(repo_root).classify_prompt_intent
    try:
        sig_params = inspect.signature(classify_fn).parameters
        supports_sens = "sensitivity" in sig_params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values())
    except (TypeError, ValueError):
        supports_sens = False
    t0 = time.perf_counter()
    res = classify_fn(prompt, everyday=everyday, sensitivity=eff_sens) if supports_sens else classify_fn(prompt, everyday=everyday)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    would_nudge = bool(res.get("would_nudge"))
    tier = str(res.get("tier") or ("heavy" if would_nudge else "none"))
    reason = str(res.get("reason") or ("heavy_intent_prompt" if would_nudge else "below_threshold"))
    signals, raw_pen, raw_clauses = list(res.get("signals") or []), res.get("penalties"), res.get("clauses")
    penalties: Any = dict(raw_pen) if isinstance(raw_pen, dict) else (list(raw_pen) if isinstance(raw_pen, list) else (["light_edit_anchor"] if "light_edit_anchor" in signals else []))
    clauses = list(raw_clauses) if isinstance(raw_clauses, list) else [c.strip() for c in re.split(r"[;\n\u3002\uff01\uff1f]+", str(prompt or "").strip()) if c and c.strip()]
    norm_text = res.get("normalized_text") if isinstance(res.get("normalized_text"), str) else str(prompt or "").strip()
    rec_model, rec_thinking = res.get("recommended_model"), res.get("recommended_thinking")
    if rec_model is None and would_nudge:
        rec_model = "4 Hydrogen" if tier == "everyday" else ("4 Neon" if tier == "heavy" else None)
        rec_thinking = rec_thinking or ("High" if tier == "everyday" else ("XHigh" if tier == "heavy" else None))
    disp = res.get("dispatch_decision") or ("nudge" if would_nudge else ("override" if res.get("override") else "none"))
    return {
        "status": "OK", "trigger_sensitivity": eff_sens, "would_nudge": would_nudge, "tier": tier, "reason": reason,
        "score": int(res.get("score") or 0), "override": bool(res.get("override")),
        "worker_exempt": bool(res.get("worker_exempt", False)), "repo_planning": bool(res.get("repo_planning", False)),
        "execution_writing": bool(res.get("execution_writing", False)), "normalized_text": norm_text,
        "clauses": clauses, "signals": signals, "matched_signals": signals, "penalties": penalties,
        "recommended_model": rec_model, "recommended_thinking": rec_thinking,
        "dispatch_decision": disp, "dispatch_action": disp, "bg_skip_reason": res.get("bg_skip_reason"),
        "rendered_nudge": str(res.get("rendered_nudge") or ""), "elapsed_ms": elapsed_ms,
    }


def _arg(*flags: str, **kw: Any) -> Tuple[Tuple[str, ...], Dict[str, Any]]:
    return flags, kw


_GUARD_CLI_SPECS = (
    ("status", (), "Inspect effective guard mode, paths, env snapshots, and funnel rotation", (_arg("--workspace", default=None), _arg("--json", action="store_true", default=False))),
    ("funnel", (), "Summarize desensitized guard funnel telemetry and enforce readiness", (_arg("--days", type=int, default=None), _arg("--since", default=None), _arg("--workspace", default=None), _arg("--include-synthetic", action="store_true", default=False), _arg("--json", action="store_true", default=False))),
    ("mode", ("set-mode",), "Persist global guard mode to guard.json", (_arg("target_mode", choices=VALID_MODES), _arg("--yes", action="store_true", default=False))),
    ("reset-env", (), "Inspect or delete a single workspace env_<hash>.json snapshot", (_arg("--workspace", required=True), _arg("--yes", action="store_true", default=False))),
    ("install", (), "Link plugin & skill symlinks and initialize guard.json", (_arg("--mode", choices=VALID_MODES, default="advisory"), _arg("--browser-policy", choices=VALID_BROWSER_POLICIES, default=None), _arg("--trigger-sensitivity", choices=VALID_TRIGGER_SENSITIVITIES, default=None), _arg("--warm-daemon", action="store_true", default=False), _arg("--legacy-skill", action="store_true", default=False), _arg("--force", action="store_true", default=False), _arg("--dry-run", action="store_true", default=False), _arg("--workspace", default=None))),
    ("uninstall", (), "Unlink repo-owned plugin/skill symlinks cleanly", (_arg("--purge-config", action="store_true", default=False), _arg("--dry-run", action="store_true", default=False))),
    ("doctor", (), "Check installation, hook latency (<15ms), and channel health", (_arg("--workspace", default=None), _arg("--json", action="store_true", default=False))),
    ("test-prompt", (), "Test heavy/everyday prompt classification score and matched signals", (_arg("prompt_text"), _arg("--no-everyday", action="store_true", default=False), _arg("--sensitivity", choices=VALID_TRIGGER_SENSITIVITIES, default=None))),
    ("everyday", (), "Toggle everyday conversation auto-triggering (on | off)", (_arg("state", choices=("on", "off")),)),
    ("browser-policy", (), "Persist global browser_policy in guard.json", (_arg("policy", choices=VALID_BROWSER_POLICIES),)),
    ("sensitivity", (), "Persist global trigger_sensitivity in guard.json", (_arg("sensitivity", choices=VALID_TRIGGER_SENSITIVITIES),)),
)


def register_guard_subparser(subparsers: Any, parents: Optional[List[argparse.ArgumentParser]] = None) -> argparse.ArgumentParser:
    """Register `guard <action>` subparser for bridge.py CLI integration."""
    common_parents = parents or []
    p_guard = subparsers.add_parser("guard", parents=common_parents, help="Inspect and operate agy-guard status, funnel, mode, and env cache")
    guard_sub = p_guard.add_subparsers(dest="guard_action", required=True)
    for name, aliases, help_txt, args_spec in _GUARD_CLI_SPECS:
        sub = guard_sub.add_parser(name, parents=common_parents, help=help_txt, **({"aliases": list(aliases)} if aliases else {}))
        for flags, opt_kw in args_spec:
            sub.add_argument(*flags, **opt_kw)
    return p_guard


_GUARD_DISPATCH: Dict[str, Callable[[argparse.Namespace, Optional[str]], Dict[str, Any]]] = {
    "status": lambda a, r: guard_status(workspace=getattr(a, "workspace", None), cli_root=r),
    "funnel": lambda a, r: guard_funnel(days=getattr(a, "days", None), since=getattr(a, "since", None), workspace=getattr(a, "workspace", None), include_synthetic=bool(getattr(a, "include_synthetic", False)), cli_root=r),
    "mode": lambda a, _r: guard_set_mode(getattr(a, "target_mode"), yes=bool(getattr(a, "yes", False))),
    "set-mode": lambda a, _r: guard_set_mode(getattr(a, "target_mode"), yes=bool(getattr(a, "yes", False))),
    "everyday": lambda a, _r: guard_set_everyday(getattr(a, "state") == "on"),
    "browser-policy": lambda a, _r: guard_set_browser_policy(getattr(a, "policy")),
    "sensitivity": lambda a, _r: guard_set_sensitivity(getattr(a, "sensitivity")),
    "reset-env": lambda a, _r: guard_reset_env(getattr(a, "workspace"), yes=bool(getattr(a, "yes", False))),
    "install": lambda a, _r: guard_install(mode=getattr(a, "mode", "advisory"), browser_policy=getattr(a, "browser_policy", None), trigger_sensitivity=getattr(a, "trigger_sensitivity", None), warm_daemon=bool(getattr(a, "warm_daemon", False)), legacy_skill=bool(getattr(a, "legacy_skill", False)), force=bool(getattr(a, "force", False)), dry_run=bool(getattr(a, "dry_run", False)), workspace=getattr(a, "workspace", None)),
    "uninstall": lambda a, _r: guard_uninstall(purge_config=bool(getattr(a, "purge_config", False)), dry_run=bool(getattr(a, "dry_run", False))),
    "doctor": lambda a, r: guard_doctor(workspace=getattr(a, "workspace", None), cli_root=r),
    "test-prompt": lambda a, _r: guard_test_prompt(getattr(a, "prompt_text", ""), everyday=False if getattr(a, "no_everyday", False) else None, sensitivity=getattr(a, "sensitivity", None)),
}


def dispatch_guard_args(args: argparse.Namespace) -> Dict[str, Any]:
    """Dispatch parsed `agy-bridge guard <action>` arguments."""
    fn = _GUARD_DISPATCH.get(getattr(args, "guard_action", None) or "")
    if fn is None:
        raise GuardOpsError(f"Unknown guard action: {getattr(args, 'guard_action', None)!r}")
    return fn(args, getattr(args, "bridge_root", None))
