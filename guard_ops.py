#!/usr/bin/env python3
"""First-class operations and observability helpers for agy-guard."""
from __future__ import annotations
import argparse, contextlib, hashlib, importlib.util, inspect, json, os, re, shutil, sys, time
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Sequence

_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

import analytics, autopilot  # noqa: E402
from _bridge_util import DEFAULT_BRIDGE_ROOT, _atomic_write_json, _clamp, _home_dir, _probe_tcp_loopback, load_guard_config_normalized, normalize_browser_policy, normalize_trigger_sensitivity, probe_chrome_devtools_fast  # noqa: E402

GUARD_OPS_VERSION = "3.2.0"
DEFAULT_FUNNEL_MAX_BYTES, DEFAULT_FUNNEL_MAX_ARCHIVES, ENV_CACHE_TTL_SECONDS = analytics.DEFAULT_FUNNEL_MAX_BYTES, analytics.DEFAULT_FUNNEL_MAX_ARCHIVES, 120
VALID_MODES, DEFAULT_MODE = ("off", "shadow", "advisory", "hybrid", "enforce"), "shadow"
VALID_BROWSER_POLICIES, DEFAULT_BROWSER_POLICY = autopilot.VALID_BROWSER_POLICIES, autopilot.DEFAULT_BROWSER_POLICY
VALID_TRIGGER_SENSITIVITIES, DEFAULT_TRIGGER_SENSITIVITY = autopilot.VALID_TRIGGER_SENSITIVITIES, autopilot.DEFAULT_TRIGGER_SENSITIVITY
PLUGIN_INSTALL_REL, SKILL_INSTALL_MODERN_REL, SKILL_INSTALL_LEGACY_REL = Path(".gemini/config/plugins/agy-gemini-bridge"), Path(".agents/skills/agy-gemini-bridge"), Path(".gemini/config/skills/agy-gemini-bridge")
_SINCE_RE, _ENV_SNAP_RE = re.compile(r"^\s*(\d+)\s*([dD]?)\s*$"), re.compile(r"^env_([0-9a-f]{12})\.json$")
_resolve_funnel_max_bytes, _resolve_funnel_max_archives = analytics._resolve_funnel_max_bytes, analytics._resolve_funnel_max_archives
_SNAP_KEYS = "ts_utc platform devtools_active_port browser_harness ego_browser rclone_available local_llm_11435".split()
_STATUS_KEYS = (
    "effective_mode browser_policy trigger_sensitivity no_launch auto_warm_daemon existing_attached_bg_dispatch "
    "default_engineering_model default_engineering_thinking local_llm_auto gemini_account_indices gemini_account_urls "
    "api_pool_enabled api_pool_key_env api_pool_model compact_output_default reingest_mode reingest_max_chars "
    "predispatch_tiers max_parallel_tabs max_parallel_tabs_source max_concurrent_bg_jobs max_concurrent_bg_jobs_source "
    "max_heavy_tabs max_heavy_tabs_source launch_pace_seconds launch_pace_seconds_source config_source "
    "zero_step_read_guard context_handoff_soft_cap_tokens model_switch_guard compact_hook_nudges wave10_holdout_pct sync_max_wait_s output_discipline_guard local_4b_triage_only "
    "sidecar_idle_prefetch worker_cli_canary_enabled worker_cli_canary_lane "
    "worker_cli_canary_workspace worker_cli_canary_allowed_paths worker_cli_canary_permission_scope "
    "guard_config_path guard_config_exists guard_config_valid guard_config_error env_mode_warning"
).split()
_SRC_SPECS = (("AGY_BRIDGE_MAX_PARALLEL_TABS", "max_parallel_tabs", int, 1, 12), (None, "max_concurrent_bg_jobs", int, 1, 16), ("AGY_BRIDGE_MAX_HEAVY_TABS", "max_heavy_tabs", int, 1, None), ("AGY_BRIDGE_LAUNCH_PACE_SECONDS", "launch_pace_seconds", float, 0.0, 10.0))

class GuardOpsError(Exception):
    """Controlled operational error raised by guard_ops commands."""

class CheckRow(NamedTuple):
    """Declarative diagnostic check row shared by guard_ops and dx_ops."""
    cid: str
    label: str
    fn: Callable[[], Dict[str, Any]]

def _chk(cid: str, label: str, status: str, detail: str, remediation: Optional[str] = None, **data: Any) -> Dict[str, Any]:
    return {"id": cid, "label": label, "status": status, "detail": detail, "remediation": remediation, "data": data}

def run_check_rows(rows: Sequence[CheckRow]) -> List[Dict[str, Any]]:
    return [r.fn() for r in rows]

@contextlib.contextmanager
def _temp_env(**updates: Optional[str]):
    prev = {k: os.environ.get(k) for k in updates}
    try:
        for k, v in updates.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        yield
    finally:
        for k, v in prev.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)

def _env(key: str) -> str: return os.environ.get(key, "").strip()
def guard_config_path() -> Path: return _home_dir() / ".config/agy-gemini-bridge/guard.json"
def guard_cache_dir() -> Path: return _home_dir() / ".cache/agy-guard"
def _resolve_repo_root(repo_root: Optional[Path] = None) -> Path: return Path(repo_root).expanduser().resolve() if repo_root is not None else Path(__file__).resolve().parent

def _supports_kw(fn: Any, name: str) -> bool:
    with contextlib.suppress(TypeError, ValueError):
        ps = inspect.signature(fn).parameters
        return name in ps or any(p.kind == 4 for p in ps.values())
    return False

def _real(raw: str) -> str:
    with contextlib.suppress(OSError):
        return os.path.realpath(os.path.expanduser(raw))
    return raw

def compute_workspace_hash(workspace_path: Optional[str] = None) -> str:
    """Compute the 12-char SHA-256 workspace hash matching agy_guard.py."""
    base = workspace_path.strip() if isinstance(workspace_path, str) and workspace_path.strip() else ""
    if not base:
        with contextlib.suppress(OSError):
            base = os.getcwd()
    return hashlib.sha256(_real(base or "/").encode("utf-8", errors="ignore")).hexdigest()[:12]

def inspect_bridge_paths(cli_root: Optional[str] = None) -> Dict[str, Any]:
    """Resolve bridge root and telemetry dir with conflict detection."""
    c_res = Path(v).expanduser().resolve() if (v := _env("AGY_GEMINI_BRIDGE_ROOT")) else None
    l_res = Path(v).expanduser().resolve() if (v := _env("AGY_BRIDGE_ROOT")) else None
    cli_c = cli_root.strip() if isinstance(cli_root, str) else ""
    root, src = (Path(cli_c).expanduser().resolve(), "cli") if cli_c else ((c_res, "env:AGY_GEMINI_BRIDGE_ROOT") if c_res else ((l_res, "env:AGY_BRIDGE_ROOT") if l_res else (DEFAULT_BRIDGE_ROOT.expanduser().resolve(), "default")))
    t_raw = _env("AGY_BRIDGE_TELEMETRY_DIR")
    return {"resolved_root": str(root), "root_source": src, "telemetry_dir": str(Path(t_raw).expanduser().resolve() if t_raw else (root.parent / "telemetry")), "telemetry_source": "env:AGY_BRIDGE_TELEMETRY_DIR" if t_raw else "derived", "conflict_warning": "Both AGY_GEMINI_BRIDGE_ROOT and AGY_BRIDGE_ROOT are set to different paths; AGY_GEMINI_BRIDGE_ROOT takes precedence." if (c_res and l_res and c_res != l_res) else None, "agy_gemini_bridge_root": str(c_res) if c_res else None, "agy_bridge_root": str(l_res) if l_res else None}

def _read_json_obj(path: Path):
    try:
        p = json.loads(path.read_text(encoding="utf-8"))
        return (p, None) if isinstance(p, dict) else (None, f"Expected JSON object, got {type(p).__name__}")
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"{type(exc).__name__}: {exc}"

def _read_guard_json_strict(cfg_path: Path):
    if not os.path.lexists(cfg_path):
        return None, True, None
    data, err = _read_json_obj(cfg_path)
    return (data, True, None) if err is None else (None, False, f"guard.json invalid: {err}")

def _read_guard_config_state() -> Dict[str, Any]:
    """Inspect ~/.config/agy-gemini-bridge/guard.json and AGY_BRIDGE_GUARD_MODE."""
    cfg_path = guard_config_path()
    cfg_data, cfg_valid, cfg_err = _read_guard_json_strict(cfg_path)
    cfg_mode = None
    if cfg_valid and isinstance(cfg_data, dict) and cfg_data.get("mode") is not None:
        if (rm := str(cfg_data["mode"]).strip().lower()) in VALID_MODES:
            cfg_mode = rm
        else:
            cfg_valid, cfg_err = False, f"Invalid mode {cfg_data['mode']!r} in guard.json; expected one of {', '.join(VALID_MODES)}"
    raw_em = _env("AGY_BRIDGE_GUARD_MODE").lower()
    eff_mode, src = (raw_em, "env") if raw_em in VALID_MODES else ((cfg_mode, "guard.json") if cfg_valid and cfg_mode in VALID_MODES else (DEFAULT_MODE, "default"))
    out = load_guard_config_normalized(cfg_path, env=os.environ)
    for k in ("default_engineering_model", "default_engineering_thinking"):
        out[k] = v.strip() if isinstance((v := out.get(k)), str) and v.strip() else None
    out.update({"effective_mode": eff_mode, "config_source": src, "no_launch": out["browser_policy"] == "existing-only", "guard_config_path": str(cfg_path), "guard_config_exists": os.path.lexists(cfg_path), "guard_config_valid": cfg_valid, "guard_config_error": cfg_err, "guard_config_mode": cfg_mode, "guard_config_data": cfg_data, "env_mode_warning": f"Ignoring invalid AGY_BRIDGE_GUARD_MODE={raw_em!r}; expected one of {', '.join(VALID_MODES)}." if raw_em and raw_em not in VALID_MODES else None})
    for ek, ck, conv, lo, hi in _SRC_SPECS:
        mx = out["max_parallel_tabs"] if hi is None else hi
        out[f"{ck}_source"] = "env" if (ek and _clamp(os.environ.get(ek), conv, lo, mx) is not None) else ("guard.json" if isinstance(cfg_data, dict) and _clamp(cfg_data.get(ck), conv, lo, mx) is not None else "default")
    return out

def _inspect_single_env_snapshot(snap_path: Path, ws_hash: str, now: float) -> Dict[str, Any]:
    snap = {"workspace_hash": ws_hash, "path": str(snap_path), "exists": os.path.lexists(snap_path), "valid": False, "expired": True, "age_s": None, "ttl_s": None, "error": None, **dict.fromkeys(_SNAP_KEYS[:-1])}
    snap.pop("ego_browser", None)
    if not snap["exists"]:
        return snap
    data, err = _read_json_obj(snap_path)
    if data is None:
        return {**snap, "error": f"Corrupted env snapshot: {err}"}
    ttl_r, cr_r = data.get("ttl_s", ENV_CACHE_TTL_SECONDS), data.get("created_at")
    ttl_s = float(ttl_r) if isinstance(ttl_r, (int, float)) and not isinstance(ttl_r, bool) else float(ENV_CACHE_TTL_SECONDS)
    delta = (now - float(cr_r)) if isinstance(cr_r, (int, float)) and not isinstance(cr_r, bool) else None
    return {**snap, "valid": True, "ttl_s": ttl_s, "age_s": round(max(0.0, delta), 3) if delta is not None else None, "expired": True if delta is None else (ttl_s <= 0 or delta > ttl_s), **{k: data.get(k) for k in _SNAP_KEYS}}

def _load_guard_module(repo_root: Optional[Path] = None) -> Any:
    script = _resolve_repo_root(repo_root) / "plugins/agy-gemini-bridge/scripts/agy_guard.py"
    if not script.is_file() or not (spec := importlib.util.spec_from_file_location("agy_guard_runtime", str(script))) or spec.loader is None:
        raise GuardOpsError(f"Failed to load agy_guard module from {script}")
    spec.loader.exec_module(mod := importlib.util.module_from_spec(spec))
    return mod

def _install_link_specs(root: Path, *, include_legacy: bool):
    home = _home_dir()
    specs = [(root / "plugins/agy-gemini-bridge", home / PLUGIN_INSTALL_REL), (root / "skills/agy-gemini-bridge", home / SKILL_INSTALL_MODERN_REL)]
    return specs + ([(root / "skills/agy-gemini-bridge", home / SKILL_INSTALL_LEGACY_REL)] if include_legacy else [])

def _check_symlink_target(target: Path, expected_src: Path) -> Dict[str, Any]:
    exists, is_sym, resolved = os.path.lexists(target), target.is_symlink(), None
    broken = is_sym and not target.exists()
    if exists and not broken:
        with contextlib.suppress(OSError):
            resolved = str(target.resolve())
    return {"path": str(target), "exists": exists, "is_symlink": is_sym, "broken": broken, "resolved": resolved, "points_to_repo": bool(resolved and resolved == str(expected_src.resolve()))}

def _inspect_installation(repo_root: Optional[Path] = None) -> Dict[str, Any]:
    targets = _install_link_specs(_resolve_repo_root(repo_root), include_legacy=True)
    p_info, s_mod, s_leg = (_check_symlink_target(dst, src) for src, dst in targets)
    p_dst = targets[0][1]
    hooks_obj, hooks_err = _read_json_obj(p_dst / "hooks.json") if (p_dst / "hooks.json").is_file() else (None, None)
    hooks_valid, gs_ok, warns = bool(isinstance(hooks_obj, dict) and "agy-gemini-bridge-guard" in hooks_obj), (p_dst / "scripts/agy_guard.py").is_file(), []
    if not p_info["exists"] or p_info["broken"]:
        warns.append(f"MISSING_PLUGIN: run `agy-bridge guard install` to link {p_dst}")
    elif not hooks_valid or not gs_ok:
        warns.append(f"BROKEN_PLUGIN_HOOKS: hooks_valid={hooks_valid}, script_exists={gs_ok}")
    if not any(s["exists"] and not s["broken"] for s in (s_mod, s_leg)):
        warns.append(f"MISSING_SKILL: run `agy-bridge guard install` to link {targets[1][1]}")
    return {"installed": not warns, "broken": bool(p_info["broken"] or s_mod["broken"] or s_leg["broken"]), "plugin": p_info, "skill_modern": s_mod, "skill_legacy": s_leg, "hooks_valid": hooks_valid, "hooks_error": hooks_err, "guard_script_exists": gs_ok, "warnings": warns}

def _inspect_funnel_files(telemetry_dir: Path) -> Dict[str, Any]:
    max_b, max_a, files = _resolve_funnel_max_bytes(), _resolve_funnel_max_archives(), []
    for label, fn in [("active", "guard_funnel.jsonl")] + [(f".{k}", f"guard_funnel.jsonl.{k}") for k in range(1, max_a + 1)]:
        fp, sz = telemetry_dir / fn, 0
        if (ok := fp.is_file()):
            with contextlib.suppress(OSError):
                sz = int(fp.stat().st_size)
        files.append({"label": label, "name": fn, "path": str(fp), "exists": ok, "bytes": sz})
    act, arch_n = files[0], sum(1 for f in files[1:] if f["exists"])
    return {"active_path": act["path"], "active_exists": act["exists"], "active_bytes": act["bytes"], "max_bytes": max_b, "max_archives": max_a, "total_bytes": sum(f["bytes"] for f in files), "archive_count": arch_n, "rotated": arch_n > 0, "rotation_needed": act["bytes"] >= max_b, "files": files}

def guard_status(workspace: Optional[str] = None, cli_root: Optional[str] = None, repo_root: Optional[Path] = None) -> Dict[str, Any]:
    """Inspect effective guard mode, installation, paths, env snapshots, and funnel rotation."""
    paths, cfg, now = inspect_bridge_paths(cli_root=cli_root), _read_guard_config_state(), time.time()
    cdir, ws = guard_cache_dir(), (workspace.strip() if isinstance(workspace, str) else "")
    ws_hash = compute_workspace_hash(ws) if ws else None
    snaps = [_inspect_single_env_snapshot(cdir / f"env_{ws_hash}.json", ws_hash, now)] if ws_hash else [_inspect_single_env_snapshot(Path(e.path), m.group(1), now) for e in (sorted(os.scandir(cdir), key=lambda x: x.name) if cdir.is_dir() else []) if (m := _ENV_SNAP_RE.match(e.name))]
    tdir, inst = Path(paths["telemetry_dir"]), _inspect_installation(repo_root=repo_root)
    warns = list(inst["warnings"]) + [w for w in (cfg["guard_config_error"], cfg["env_mode_warning"], paths["conflict_warning"]) if w]
    if tdir.is_dir():
        with contextlib.suppress(OSError):
            if baks := sorted(p.name for p in tdir.iterdir() if ".bak" in p.name and not p.is_dir()):
                warns.append(f"Stray backup files detected in telemetry dir: {', '.join(baks[:5])}{f' (+{len(baks) - 5} more)' if len(baks) > 5 else ''}.")
    return {"status": "OK" if (cfg["guard_config_valid"] and not inst["broken"]) else "DEGRADED", "guard_ops_version": GUARD_OPS_VERSION, "native_read_policy": "verbatim", "everyday_auto": bool(cfg.get("everyday_auto", True)), **{k: cfg[k] for k in _STATUS_KEYS}, "resolved_root": paths["resolved_root"], "root_source": paths["root_source"], "telemetry_dir": paths["telemetry_dir"], "telemetry_source": paths["telemetry_source"], "env_conflict_warning": paths["conflict_warning"], "workspace_hash": ws_hash, "cache_dir": str(cdir), "env_snapshot": snaps[0] if (ws_hash or len(snaps) == 1) else None, "env_snapshots": snaps, "funnel_files": _inspect_funnel_files(tdir), "installation": inst, "warnings": warns, "remediation": None if inst["installed"] else "agy-bridge guard install"}

def parse_since_days(since: Optional[str] = None, days: Optional[int] = None, default_days: int = 14) -> int:
    """Resolve lookback window in days from --since (e.g. '14d') or --days."""
    if since is not None and str(since).strip():
        if not (m := _SINCE_RE.match(str(since).strip())) or int(m.group(1)) <= 0:
            raise GuardOpsError(f"Invalid --since duration {since!r}; expected positive days like '14d' or '7d'.")
        return int(m.group(1))
    if days is not None:
        try:
            d = -1 if isinstance(days, bool) else int(days)
        except (TypeError, ValueError) as exc:
            raise GuardOpsError(f"Invalid --days value {days!r}: {exc}") from exc
        if d <= 0:
            raise GuardOpsError(f"Invalid --days value {days!r}; days must be >= 1.")
        return d
    return default_days

def guard_funnel(*, days: Optional[int] = None, since: Optional[str] = None, workspace: Optional[str] = None, include_synthetic: bool = False, cli_root: Optional[str] = None) -> Dict[str, Any]:
    """Return desensitized guard funnel and readiness summary from analytics."""
    rdays, paths = parse_since_days(since=since, days=days, default_days=14), inspect_bridge_paths(cli_root=cli_root)
    ws_hash = compute_workspace_hash(workspace) if (isinstance(workspace, str) and workspace.strip()) else None
    if not callable(fn := getattr(analytics, "summarize_guard_funnel", None)):
        raise GuardOpsError("analytics.summarize_guard_funnel is unavailable in current analytics module.")
    if not isinstance(summary := fn(Path(paths["telemetry_dir"]), days=rdays, include_synthetic=bool(include_synthetic), workspace_hash=ws_hash), dict):
        raise GuardOpsError(f"Unexpected summarize_guard_funnel return type: {type(summary).__name__}")
    return {"days": rdays, "include_synthetic": bool(include_synthetic), "workspace_hash": ws_hash, "resolved_root": paths["resolved_root"], "telemetry_dir": paths["telemetry_dir"], "env_conflict_warning": paths["conflict_warning"], **summary}

def _update_guard_config_json(mutator):
    cfg_path = guard_config_path()
    with autopilot._guard_config_lock(cfg_path):
        existing = {}
        if os.path.lexists(cfg_path):
            parsed, valid, err = _read_guard_json_strict(cfg_path)
            if not valid or parsed is None:
                raise GuardOpsError(f"Refusing to overwrite corrupted guard config at {cfg_path}: {err}")
            existing = dict(parsed)
        updated = dict(existing)
        mutator(updated, existing)
        try:
            _atomic_write_json(cfg_path, updated, mode=0o600, dir_mode=0o700, fsync=True)
        except Exception as exc:
            raise GuardOpsError(f"Failed to write guard config at {cfg_path}: {type(exc).__name__}: {exc}") from exc
        return existing, updated

def _norm_strict(norm_fn, val: str) -> str:
    try:
        return norm_fn(val, strict=True)
    except ValueError as exc:
        raise GuardOpsError(str(exc)) from exc

def _set_policy_field(key: str, val: str, norm_fn, env_key: str, extra=None):
    norm = _norm_strict(norm_fn, val)
    existing, updated = _update_guard_config_json(lambda u, _e: u.update({key: norm, **(extra(norm) if extra else {})}))
    prev = existing.get(key)
    return {"status": "OK", "guard_config_path": str(guard_config_path()), f"previous_{key}": norm_fn(prev) if prev is not None and str(prev).strip() else None, key: norm, f"effective_{key}": norm_fn(_env(env_key) or norm)}, updated

def guard_set_mode(mode: str, *, yes: bool = False) -> Dict[str, Any]:
    """Atomically update mode in ~/.config/agy-gemini-bridge/guard.json."""
    if (mc := str(mode or "").strip().lower()) not in VALID_MODES:
        raise GuardOpsError(f"Invalid guard mode {mode!r}; expected one of: {', '.join(VALID_MODES)}.")
    if mc == "enforce" and not yes:
        raise GuardOpsError("Refusing to enable global 'enforce' mode without explicit --yes confirmation. guard.json applies globally to all workspaces on this machine.")
    existing, updated = _update_guard_config_json(lambda u, _e: u.__setitem__("mode", mc))
    env_ov = em if (em := _env("AGY_BRIDGE_GUARD_MODE").lower()) in VALID_MODES else None
    return {"status": "OK", "guard_config_path": str(guard_config_path()), "previous_mode": str(existing["mode"]).strip().lower() if existing.get("mode") is not None else None, "mode": mc, "effective_mode": env_ov or mc, "config_source": "env" if env_ov else "guard.json", "env_override": env_ov, "preserved_keys": [k for k in updated if k != "mode"]}

def guard_set_everyday(enabled: bool) -> Dict[str, Any]:
    existing, _ = _update_guard_config_json(lambda u, _e: u.__setitem__("everyday_auto", bool(enabled)))
    return {"status": "OK", "guard_config_path": str(guard_config_path()), "previous_everyday_auto": bool(existing.get("everyday_auto", True)), "everyday_auto": bool(enabled)}

def guard_set_browser_policy(policy: str) -> Dict[str, Any]:
    res, updated = _set_policy_field("browser_policy", policy, normalize_browser_policy, "AGY_BRIDGE_BROWSER_POLICY", lambda n: {"auto_warm_daemon": n == "warm-pool"})
    if _env("AGY_BRIDGE_NO_LAUNCH").lower() in ("1", "true", "on", "yes"):
        res["effective_browser_policy"] = "existing-only"
    return {**res, "auto_warm_daemon": bool(updated["auto_warm_daemon"]), "no_launch": res["effective_browser_policy"] == "existing-only"}

def guard_set_sensitivity(sensitivity: str) -> Dict[str, Any]:
    return _set_policy_field("trigger_sensitivity", sensitivity, normalize_trigger_sensitivity, "AGY_BRIDGE_TRIGGER_SENSITIVITY")[0]

def guard_reset_env(workspace: str, *, yes: bool = False) -> Dict[str, Any]:
    """Delete only the exact ~/.cache/agy-guard/env_<ws_hash>.json file (dry-run by default)."""
    if not (ws := workspace.strip() if isinstance(workspace, str) else ""):
        raise GuardOpsError("--workspace is required for guard reset-env.")
    ws_hash = compute_workspace_hash(ws)
    tpath = guard_cache_dir() / f"env_{ws_hash}.json"
    existed = os.path.lexists(tpath) and not os.path.isdir(tpath)
    base = {"workspace": _real(ws), "workspace_hash": ws_hash, "target_path": str(tpath)}
    if not yes:
        return {**base, "status": "DRY_RUN", "dry_run": True, "exists": existed, "planned_delete": str(tpath) if existed else None, "deleted": False, "deleted_path": None}
    if existed:
        try:
            os.unlink(tpath)
        except OSError as exc:
            raise GuardOpsError(f"Failed to delete env snapshot {tpath}: {type(exc).__name__}: {exc}") from exc
    return {**base, "status": "OK", "dry_run": False, "existed": existed, "planned_delete": None, "deleted": existed, "deleted_path": str(tpath) if existed else None}

def _apply_symlink(src: Path, dst: Path, *, mode: str, force: bool = False, dry_run: bool = False) -> Dict[str, Any]:
    info = _check_symlink_target(dst, src)
    ex, sym, brk, pts = info["exists"], info["is_symlink"], info["broken"], info["points_to_repo"]
    if mode == "unlink":
        act = "not_present" if not ex else ("skipped_non_symlink" if not sym else ("skipped_foreign_symlink" if not pts and not brk else "unlinked"))
        if act == "unlinked" and not dry_run:
            os.unlink(dst)
        return {"path": str(dst), "action": act}
    if not src.exists():
        raise GuardOpsError(f"Source path missing: {src}")
    s_res = src.resolve()
    if ex and sym and pts:
        return {"target": str(dst), "source": str(s_res), "action": "already_linked", "backup": None}
    if ex and not brk and not force:
        raise GuardOpsError(f"Target already exists and does not point to {s_res}: {dst}. Pass --force to back up and replace.")
    act, backup_path = (("relink_broken" if brk else "backup_and_relink") if ex else "symlink_created"), None
    if not dry_run:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if ex:
            os.unlink(dst) if sym else os.replace(dst, bak := dst.parent / f"{dst.name}.bak.{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}")
            if not sym:
                backup_path = str(bak)
        try:
            os.symlink(str(s_res), str(dst))
        except OSError:
            if not s_res.is_dir():
                raise
            shutil.copytree(str(s_res), str(dst))
            act = "copied_fallback"
    return {"target": str(dst), "source": str(s_res), "action": act, "backup": backup_path}

def guard_install(
    *, mode: str = "advisory", browser_policy: Optional[str] = None, trigger_sensitivity: Optional[str] = None,
    warm_daemon: bool = False, legacy_skill: bool = False, force: bool = False, dry_run: bool = False,
    workspace: Optional[str] = None, repo_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Install plugin & skill symlinks, initialize guard.json if absent, and warm up SessionStart."""
    if (mc := str(mode or "advisory").strip().lower()) not in VALID_MODES:
        raise GuardOpsError(f"Invalid guard mode {mode!r}; expected one of: {', '.join(VALID_MODES)}.")
    norm_bp = _norm_strict(normalize_browser_policy, browser_policy) if browser_policy is not None else None
    norm_sens = _norm_strict(normalize_trigger_sensitivity, trigger_sensitivity) if trigger_sensitivity is not None else None
    root = _resolve_repo_root(repo_root)
    links = [_apply_symlink(src, dst, mode="link", force=force, dry_run=dry_run) for src, dst in _install_link_specs(root, include_legacy=legacy_skill)]
    cfg_path, patch = guard_config_path(), {}
    if not os.path.lexists(cfg_path):
        bp, sens = norm_bp or DEFAULT_BROWSER_POLICY, norm_sens or DEFAULT_TRIGGER_SENSITIVITY
        cfg_action, patch = f"initialized:{mc}", {"mode": mc, "browser_policy": bp, "trigger_sensitivity": sens, "auto_warm_daemon": False if bp == "existing-only" else (bp == "warm-pool" or bool(warm_daemon)), **({"autopilot": True, "everyday_auto": True, "background_dispatch": True} if mc != "off" else {})}
    else:
        if norm_bp is not None:
            patch.update({"browser_policy": norm_bp, "auto_warm_daemon": norm_bp == "warm-pool"})
        if norm_sens is not None:
            patch["trigger_sensitivity"] = norm_sens
        cfg_action = ("updated_" + "+".join(f"{k}:{patch[k]}" for k in ("browser_policy", "trigger_sensitivity") if k in patch)) if patch else "preserved_existing"
        sens = norm_sens or load_guard_config_normalized(cfg_path, env=os.environ)["trigger_sensitivity"]
    if patch and not dry_run:
        _update_guard_config_json(lambda u, _e: u.update(patch))
    warmup = None
    if not dry_run:
        with _temp_env(AGY_BRIDGE_AUTO_WARM="0"):
            warmup = _load_guard_module(root).evaluate_hook("agy", "SessionStart", {"conversationId": "guard-install-warmup", "cwd": workspace or os.getcwd()})
    return {"status": "DRY_RUN" if dry_run else "OK", "dry_run": dry_run, "links": links, "guard_config_path": str(cfg_path), "guard_config_action": cfg_action, "trigger_sensitivity": sens, "session_warmup": warmup, "notice": "Start a new session or run `agy -r <conversationId>` to reload hooks."}

def guard_uninstall(*, purge_config: bool = False, dry_run: bool = False, repo_root: Optional[Path] = None) -> Dict[str, Any]:
    """Remove repo-owned plugin/skill symlinks cleanly without touching user directories."""
    removed = [_apply_symlink(src, dst, mode="unlink", dry_run=dry_run) for src, dst in _install_link_specs(_resolve_repo_root(repo_root), include_legacy=True)]
    cfg_path, cfg_action = guard_config_path(), "preserved"
    if purge_config and os.path.lexists(cfg_path) and not os.path.isdir(cfg_path):
        cfg_action = "purged"
        if not dry_run:
            os.unlink(cfg_path)
    return {"status": "DRY_RUN" if dry_run else "OK", "dry_run": dry_run, "targets": removed, "guard_config_action": cfg_action}

def build_multi_pool_info(cfg: Dict[str, Any], *, local_ok: bool, count_key: str = "web_account_count", api_state_mode: str = "bool") -> Dict[str, Any]:
    """Build shared multi-pool status block for guard_doctor and dx_ops."""
    try:
        import pool_router  # noqa: E402
        acct_urls = [u for _idx, u in pool_router.resolve_account_urls(cfg)]
    except Exception:
        acct_urls = list(dict.fromkeys([*(cfg.get("gemini_account_urls") or []), *(f"https://gemini.google.com/u/{i}/app" for i in (cfg.get("gemini_account_indices") or []))])) or ["https://gemini.google.com/app"]
    api_en, api_env = bool(cfg.get("api_pool_enabled", False)), str(cfg.get("api_pool_key_env") or "AGY_GEMINI_API_KEY").strip() or "AGY_GEMINI_API_KEY"
    api_key = bool(_env(api_env))
    info: Dict[str, Any] = {"local_llm_11435": local_ok, "local_llm_auto": bool(cfg.get("local_llm_auto", True)), "web_account_urls": acct_urls, count_key: len(acct_urls), "api_pool_enabled": api_en, "api_pool_key_env": api_env}
    if api_state_mode == "state":
        info.update({"local_llm_model": str(cfg.get("local_llm_model") or ""), "api_pool_state": "ready" if (api_en and api_key) else ("missing_key" if api_en else "off"), "api_pool_model": str(cfg.get("api_pool_model") or "gemini-2.5-pro")})
    else:
        info["api_pool_ready"] = api_en and api_key
    return info

def guard_doctor(*, workspace: Optional[str] = None, cli_root: Optional[str] = None, repo_root: Optional[Path] = None) -> Dict[str, Any]:
    """Run one-stop installation, hook latency (<15ms), and cross-platform channel diagnostics."""
    root = _resolve_repo_root(repo_root)
    status, mod = guard_status(workspace=workspace, cli_root=cli_root, repo_root=root), _load_guard_module(root)
    t0 = time.perf_counter()
    mod.evaluate_hook("agy", "PreInvocation", {"conversationId": "doctor-probe", "cwd": workspace or os.getcwd(), "lastUserInput": "fix typo on line 1", "synthetic": True})
    hook_ms, inst, local_ok = round((time.perf_counter() - t0) * 1000.0, 2), status["installation"], bool(_probe_tcp_loopback(11435, timeout=0.2))
    checks = {"plugin_linked": bool(inst["plugin"]["points_to_repo"]), "skill_linked": bool(inst["skill_modern"]["points_to_repo"] or inst["skill_legacy"]["points_to_repo"]), "hooks_valid": bool(inst["hooks_valid"]), "guard_config_valid": bool(status["guard_config_valid"]), "hook_latency_ms": hook_ms, "hook_latency_under_15ms": hook_ms < 15.0, "ego_browser_ready": bool(mod._probe_ego_browser().get("installed")), "browser_harness_ready": bool(mod._probe_browser_harness().get("installed")), "chrome_devtools_active_port": bool(probe_chrome_devtools_fast(check_cdp_port=False).get("present")), "rclone_ready": bool(mod._probe_rclone()), "local_llm_11435": local_ok, "funnel_active_bytes": status["funnel_files"]["active_bytes"]}
    healthy = all(checks[k] for k in ("plugin_linked", "skill_linked", "hooks_valid", "guard_config_valid"))
    return {"status": "OK" if healthy else "DEGRADED", "platform": sys.platform, "effective_mode": status["effective_mode"], "checks": checks, "multi_pool": build_multi_pool_info(status, local_ok=local_ok), "installation": inst, "warnings": status["warnings"], "remediation": status["remediation"]}

def guard_test_prompt(prompt: str, *, repo_root: Optional[Path] = None, everyday: Optional[bool] = None, sensitivity: Optional[str] = None) -> Dict[str, Any]:
    """Evaluate prompt intent classification score, clauses, role routing, and rendered nudge (read-only)."""
    eff_sens = _norm_strict(normalize_trigger_sensitivity, sensitivity) if sensitivity is not None else load_guard_config_normalized(guard_config_path(), env=os.environ)["trigger_sensitivity"]
    fn = _load_guard_module(repo_root).classify_prompt_intent
    t0 = time.perf_counter()
    res = fn(prompt, everyday=everyday, **({"sensitivity": eff_sens} if _supports_kw(fn, "sensitivity") else {}))
    ms, g = round((time.perf_counter() - t0) * 1000.0, 3), res.get
    wn, sigs, pen, cl = bool(g("would_nudge")), list(g("signals") or []), g("penalties"), g("clauses")
    tier, rm, rt = str(g("tier") or ("heavy" if wn else "none")), g("recommended_model"), g("recommended_thinking")
    if rm is None and wn and tier in ("everyday", "heavy"):
        rm, rt = "4 Neon", (rt or "XHigh")
    disp = g("dispatch_decision") or ("nudge" if wn else ("override" if g("override") else "none"))
    return {"status": "OK", "trigger_sensitivity": eff_sens, "would_nudge": wn, "tier": tier, "reason": str(g("reason") or ("heavy_intent_prompt" if wn else "below_threshold")), "score": int(g("score") or 0), **{k: bool(g(k, False)) for k in ("override", "worker_exempt", "repo_planning", "execution_writing")}, "normalized_text": g("normalized_text") if isinstance(g("normalized_text"), str) else str(prompt or "").strip(), "clauses": list(cl) if isinstance(cl, list) else [c.strip() for c in re.split(r"[;\n\u3002\uff01\uff1f]+", str(prompt or "").strip()) if c.strip()], "signals": sigs, "matched_signals": sigs, "penalties": pen.copy() if isinstance(pen, (dict, list)) else (["light_edit_anchor"] if "light_edit_anchor" in sigs else []), "recommended_model": rm, "recommended_thinking": rt, "dispatch_decision": disp, "dispatch_action": disp, "bg_skip_reason": g("bg_skip_reason"), "rendered_nudge": str(g("rendered_nudge") or ""), "elapsed_ms": ms}

_CLI_SPECS = (
    ("status", (), "Inspect effective guard mode, paths, env snapshots, and funnel rotation", ("--workspace", "--json"), guard_status, "workspace @root"),
    ("funnel", (), "Summarize desensitized guard funnel telemetry and enforce readiness", (("--days", int), "--since", "--workspace", "--include-synthetic", "--json"), guard_funnel, "days since workspace include_synthetic @root"),
    ("mode", ("set-mode",), "Persist global guard mode to guard.json", (("target_mode", VALID_MODES), "--yes"), guard_set_mode, "target_mode:mode yes"),
    ("reset-env", (), "Inspect or delete a single workspace env_<hash>.json snapshot", ("--workspace!", "--yes"), guard_reset_env, "workspace yes"),
    ("install", (), "Link plugin & skill symlinks and initialize guard.json", (("--mode", VALID_MODES, "advisory"), ("--browser-policy", VALID_BROWSER_POLICIES, None), ("--trigger-sensitivity", VALID_TRIGGER_SENSITIVITIES, None), "--warm-daemon", "--legacy-skill", "--force", "--dry-run", "--workspace"), guard_install, "mode browser_policy trigger_sensitivity warm_daemon legacy_skill force dry_run workspace"),
    ("uninstall", (), "Unlink repo-owned plugin/skill symlinks cleanly", ("--purge-config", "--dry-run"), guard_uninstall, "purge_config dry_run"),
    ("doctor", (), "Check installation, hook latency (<15ms), and channel health", ("--workspace", "--json"), guard_doctor, "workspace @root"),
    ("test-prompt", (), "Test heavy/everyday prompt classification score and matched signals", ("prompt_text", "--no-everyday", ("--sensitivity", VALID_TRIGGER_SENSITIVITIES, None)), lambda a, _r: guard_test_prompt(a.prompt_text, everyday=False if a.no_everyday else None, sensitivity=a.sensitivity), None),
    ("everyday", (), "Toggle everyday conversation auto-triggering (on | off)", (("state", ("on", "off")),), lambda a, _r: guard_set_everyday(a.state == "on"), None),
    ("browser-policy", (), "Persist global browser_policy in guard.json", (("policy", VALID_BROWSER_POLICIES),), guard_set_browser_policy, "policy"),
    ("sensitivity", (), "Persist global trigger_sensitivity in guard.json", (("sensitivity", VALID_TRIGGER_SENSITIVITIES),), guard_set_sensitivity, "sensitivity"),
)
_GUARD_DISPATCH = {k: (fn, spec) for name, aliases, _h, _s, fn, spec in _CLI_SPECS for k in (name, *aliases)}
_BOOL_FLAGS = frozenset("--json --yes --include-synthetic --warm-daemon --legacy-skill --force --dry-run --purge-config --no-everyday --with-drive --offline --wave11-defaults".split())

def _add_opts(sub: argparse.ArgumentParser, opts: Sequence[Any]) -> None:
    for opt in opts:
        if isinstance(opt, tuple):
            sub.add_argument(opt[0], **({"type": opt[1], "default": opt[2] if len(opt) > 2 else None} if isinstance(opt[1], type) else {"choices": opt[1], **({"default": opt[2]} if len(opt) > 2 else {})}))
        else:
            sub.add_argument(opt[:-1] if opt.endswith("!") else opt, **({"action": "store_true", "default": False} if opt in _BOOL_FLAGS else ({"required": True} if opt.endswith("!") else ({"default": None} if opt.startswith("-") else {}))))

def register_guard_subparser(subparsers: Any, parents: Optional[List[argparse.ArgumentParser]] = None) -> argparse.ArgumentParser:
    """Register `guard <action>` subparser for bridge.py CLI integration."""
    cp = parents or []
    p_guard = subparsers.add_parser("guard", parents=cp, help="Inspect and operate agy-guard status, funnel, mode, and env cache")
    gsub = p_guard.add_subparsers(dest="guard_action", required=True)
    for name, aliases, help_txt, opts, _fn, _spec in _CLI_SPECS:
        _add_opts(gsub.add_parser(name, parents=cp, help=help_txt, **({"aliases": list(aliases)} if aliases else {})), opts)
    return p_guard

def dispatch_guard_args(args: argparse.Namespace) -> Dict[str, Any]:
    """Dispatch parsed `agy-bridge guard <action>` arguments."""
    if not (entry := _GUARD_DISPATCH.get(getattr(args, "guard_action", None) or "")):
        raise GuardOpsError(f"Unknown guard action: {getattr(args, 'guard_action', None)!r}")
    fn, spec = entry
    root = getattr(args, "bridge_root", None)
    return fn(args, root) if spec is None else fn(**{("cli_root" if t == "@root" else (t.partition(":")[2] or t)): (root if t == "@root" else getattr(args, t.partition(":")[0])) for t in spec.split()})
