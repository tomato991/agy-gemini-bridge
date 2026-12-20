#!/usr/bin/env python3
"""Continuous, fail-closed Out-of-Band Swarm Sidecar with P1 > P2 Opportunistic Queue."""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import inspect
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

import log_compactor
from _bridge_util import (
    _atomic_write_json,
    _atomic_write_text,
    _ensure_secure_dir,
    _env_flag,
    _home_dir,
    _is_flock_held,
    _parse_iso_epoch,
    _parse_proc_stat_entry,
    _pid_alive,
    _run_git,
    _utc_now_iso,
    audit_chrome_proxy_split_brain,
    flock_exclusive,
    flock_unlock,
    digest_workspace_hash,
    load_guard_config_file,
    load_guard_config_normalized,
    non_interactive_subprocess_env,
    pid_alive_exact,
    probe_chrome_devtools_fast,
    probe_slot_locks_fast,
    proc_start_ticks,
    read_web_circuit_breaker,
    resolve_bridge_root,
    resolve_git_common_dir,
    resolve_max_heavy_tabs,
    resolve_max_parallel_tabs,
    resolve_path_safe,
    trim_text_at_line_boundary,
    uuid4_hex,
)

SIDECAR_VERSION = "3.5.0"
DEFAULT_INTERVAL_S = 5.0
MAX_WORKTREES_SCAN = 12
WORKTREE_DIFF_MIN_LINES = 60
WORKTREE_COOLDOWN_S = 300.0
RECENT_SESSION_MAX_AGE_S = 1800.0
RECENT_COMMIT_MAX_AGE_S = 900.0
WORKTREE_ACTIVE_MTIME_S = 900.0
WORKTREE_SCAN_BUDGET_S = 0.045
_WORKTREE_WALK_SKIP_DIRS = frozenset({
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    "dist",
    "build",
    ".pytest_cache",
    ".mypy_cache",
    ".cache",
    "target",
})
MAX_DIFF_BYTES = 32768
MAX_STAGED_DIFF_BYTES = 49152
MAX_INLINE_DIFF_BYTES = 10240
MAX_AUDIT_PROMPT_CHARS = 12000
STAGED_DIFF_MAX_FILES = 30
MAX_TRANSCRIPTS_SCAN = 16
MAX_TRANSCRIPT_READ_BYTES = 524288
MAX_STEP_OUTPUT_BYTES = 24576
LOG_COMPRESS_MIN_BYTES = 4096
LOG_OFFLINE_MAX_CHARS = 1500
LOG_LOCAL_MAX_CHARS = 6000
LOG_COMPACT_MAX_CHARS = 12000
WEB_LOG_CONV_COOLDOWN_S = 180.0
P1_WEB_MIN_PACE_S = 25.0
P1_LOCAL_MIN_PACE_S = 5.0
P2_WEB_MIN_PACE_S = 30.0
P_IDLE_WEB_MIN_PACE_S = 15.0
HOT_FILE_MIN_LINES = 250
HOT_FILE_MIN_READS = 2
HOT_SINGLE_READ_MIN_LINES = 350
HOT_SINGLE_READ_RECENCY_S = 180.0
HOT_FILE_MAX_BYTES = 2097152
DIRTY_FILE_MIN_LINES = 250
DIRTY_FILES_PER_REPO_CAP = 3
DIRTY_DIGEST_HASH_DEBOUNCE_S = 10.0
MAX_DIGESTS_PER_HOUR = 24
DIGEST_BUDGET_WINDOW_S = 3600.0
LOCAL_DIGEST_MAX_CHARS = 7200
LOCAL_HEALTH_REFRESH_S = 60.0
ORPHAN_PID_REAP_AFTER_S = 30.0
READ_TOOLS = frozenset({"read_file", "Read", "view_file", "mcp_agy-fast_fast_read_slices", "fast_read_slices"})
ARCHIVE_MAX_ENTRIES = 60
QUEUE_MAX_ENTRIES = 32
QUEUE_TTL_S = 1800.0
DIGEST_FILE_COOLDOWN_S = 1800.0
DIGEST_HASH_DEBOUNCE_S = 60.0
DIGEST_HISTORY_MAX_ENTRIES = 256
SKIP_DYNAMIC_STATE_FILES = frozenset({
    "active_sessions.json",
    "state.json",
    "guard_funnel.jsonl",
    "offload_events.jsonl",
    "transcript.jsonl",
    "local_llm_health.json",
    "active_epoch.json",
    "m2_inflight.json",
    "sidecar.pid",
    "wake.json",
    "latest_report.json",
    "latest_report.md",
    "circuit_breaker.json",
    "web_circuit_breaker.json",
    "browser_slots.json",
    "official_transcript_cache.v1.json",
    "official_transcript_cache.v3.json",
})
SKIP_DYNAMIC_STATE_SEGS = (
    "/.gemini/",
    "/antigravity-cli/",
    "/.gemini/antigravity-cli/brain/",
    "/.system_generated/",
    "/00_STATE/",
    "/02_OUTBOX/",
    "/03_ARCHIVE/",
    "/04_SNAPSHOTS/",
    "/.cache/",
    "/agy-gemini-bridge/telemetry/",
    "/bridge_work/telemetry/",
    "/.local/state/",
)

SIDECAR_SOURCES = frozenset({"swarm_sidecar_audit", "swarm_sidecar_log", "swarm_sidecar_digest"})
_CODE_EXTS = frozenset(
    ".py .ts .tsx .js .jsx .mjs .cjs .go .rs .cpp .cc .cxx .c .h .hpp "
    ".java .kt .swift .sh .sql .yaml .yml .toml".split()
)
_SRC_PRIORITY_EXTS = frozenset(
    ".py .ts .tsx .js .jsx .mjs .cjs .go .rs .cpp .cc .cxx .c .h .hpp .java .kt .swift .sh .sql".split()
)
_SKIP_DIGEST_DIR_SEGS = ("/benchmarks/baselines/", "/schemas/")
_SKIP_LOCK_FILES = frozenset({"package-lock.json", "pnpm-lock.yaml", "shrinkwrap.yaml"})
_SHA_INDEX_BACKFILLED_ROOTS: Set[str] = set()
_SHA_INDEX_BACKFILLED_LOCK = threading.Lock()
_DOC_EXTS = frozenset(".md .rst .txt".split())
_CFG_EXTS = frozenset(".toml .yaml .yml .json .ini .cfg".split())
_SECRET_BASENAME_RE = re.compile(
    r"(?:^\.env(?:\.|$)|\.pem$|\.key$|\.p12$|\.pfx$|\.jks$|id_rsa|id_ed25519|\.netrc$|secrets?\.|credentials?\.)",
    re.I,
)
_GIT_BRACE_RENAME_RE = re.compile(r"\{([^{}]*?)\s*=>\s*([^{}]*?)\}")
_CMD_EXIT_RE = re.compile(r"Command exited with code (-?\d+)")
_SENSITIVE_TEST_RE = re.compile(r"(?:^|/)(?:tests?|__tests__)/|(?:^|/)test_[^/]+$|_(?:test|spec)\.[^.]+$|\.spec\.[^.]+$", re.I)


def _opt_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    with contextlib.suppress(TypeError, ValueError):
        return float(val)
    return None


def _opt_int(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    with contextlib.suppress(TypeError, ValueError):
        return int(val)
    return None


def _state_dir(bridge_root: Optional[Path] = None) -> Path:
    return resolve_bridge_root(bridge_root) / "00_STATE" / "swarm_sidecar"


def _guard_config_path() -> Path:
    return _home_dir() / ".config" / "agy-gemini-bridge" / "guard.json"


def _load_sidecar_config(cfg: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    env_sc = _env_flag(os.environ, "AGY_BRIDGE_SIDECAR_ENABLED")
    gp = _guard_config_path()
    if cfg is not None:
        out = dict(cfg)
        if "sidecar_enabled" not in out:
            out["sidecar_enabled"] = True if env_sc is None else env_sc
        sc_cap = _opt_int(out.get("sidecar_max_concurrency"))
        if sc_cap is not None:
            out["sidecar_max_concurrency"] = sc_cap
        else:
            raw = load_guard_config_file(gp)
            raw_cap = _opt_int(raw.get("sidecar_max_concurrency")) if isinstance(raw, Mapping) else None
            if raw_cap is not None:
                out["sidecar_max_concurrency"] = raw_cap
        return out
    raw = load_guard_config_file(gp)
    out = load_guard_config_normalized(gp, env=os.environ)
    out["_raw_browser_policy"] = raw.get("browser_policy") if isinstance(raw, Mapping) else None
    if env_sc is not None:
        out["sidecar_enabled"] = env_sc
    elif "sidecar_enabled" in raw and raw["sidecar_enabled"] is not None:
        out["sidecar_enabled"] = bool(raw["sidecar_enabled"])
    else:
        out["sidecar_enabled"] = True
    if "sidecar_max_concurrency" in raw and raw["sidecar_max_concurrency"] is not None:
        sc_cap = _opt_int(raw["sidecar_max_concurrency"])
        if sc_cap is not None:
            out["sidecar_max_concurrency"] = sc_cap
    return out


def _read_json_dict(path: Path) -> Optional[Dict[str, Any]]:
    with contextlib.suppress(OSError, ValueError, TypeError):
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(data, dict):
                return data
    return None


def _default_state() -> Dict[str, Any]:
    return {
        "version": 1,
        "updated_at": _utc_now_iso(),
        "running": False,
        "last_tick_at": None,
        "last_p1_at": None,
        "last_p1_local_at": None,
        "last_p2_at": None,
        "governor": {},
        "counts": {"p1_audit": 0, "p1_log": 0, "p1_log_offline": 0, "p2_digest": 0, "skipped": 0},
        "transcript_offsets": {},
        "worktree_hashes": {},
        "log_hashes": {},
        "web_log_conv_ts": {},
        "hot_reads": {},
        "digest_history": {},
        "digest_dispatches_ts": [],
        "active_jobs": {},
        "queue": [],
    }


def _prune_digest_dispatches_ts(
    ts_list: Sequence[Any],
    eff_now: float,
    window_s: float = DIGEST_BUDGET_WINDOW_S,
) -> List[float]:
    out: List[float] = []
    for raw_ts in ts_list:
        val = _opt_float(raw_ts)
        if val is None:
            continue
        age = eff_now - val
        if -60.0 <= age < window_s:
            out.append(val)
    return out


def _normalize_state(raw: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    st = _default_state()
    if not isinstance(raw, Mapping):
        return st
    for key in ("updated_at", "last_tick_at", "last_p1_at", "last_p1_local_at", "last_p2_at"):
        if key in raw:
            st[key] = raw[key]
    st["running"] = bool(raw.get("running", False))
    if isinstance(raw.get("governor"), Mapping):
        st["governor"] = dict(raw["governor"])
    raw_counts = raw.get("counts")
    if isinstance(raw_counts, Mapping):
        for ck in ("p1_audit", "p1_log", "p1_log_offline", "p2_digest", "skipped"):
            st["counts"][ck] = max(0, int(raw_counts.get(ck) or 0))
    for dk in ("transcript_offsets", "worktree_hashes", "log_hashes", "web_log_conv_ts", "hot_reads", "digest_history", "active_jobs"):
        if isinstance(raw.get(dk), Mapping):
            st[dk] = dict(raw[dk])
    if isinstance(raw.get("digest_dispatches_ts"), list):
        clean_ts: List[float] = []
        for raw_ts in raw["digest_dispatches_ts"]:
            val = _opt_float(raw_ts)
            if val is not None:
                clean_ts.append(val)
        st["digest_dispatches_ts"] = clean_ts[-128:]
    if isinstance(raw.get("queue"), list):
        st["queue"] = [dict(item) for item in raw["queue"] if isinstance(item, Mapping)]
    return st


def _load_state(bridge_root: Optional[Path] = None) -> Dict[str, Any]:
    return _normalize_state(_read_json_dict(_state_dir(bridge_root) / "state.json"))


def _save_state(bridge_root: Path, state: Mapping[str, Any]) -> Path:
    sdir = _state_dir(bridge_root)
    _ensure_secure_dir(sdir)
    out = dict(state)
    out["version"] = 1
    out["updated_at"] = _utc_now_iso()
    sp = sdir / "state.json"
    _atomic_write_json(sp, out, mode=0o600, dir_mode=0o700, fsync=False)
    return sp


@contextlib.contextmanager
def _with_lock(lock_path: Path):
    _ensure_secure_dir(lock_path.parent)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        with contextlib.suppress(OSError):
            os.chmod(lock_path, 0o600)
        flock_exclusive(fd, nonblocking=False)
        try:
            yield
        finally:
            flock_unlock(fd)
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def _pid_is_live(pid: Any, start_ticks: Optional[str] = None) -> bool:
    if not (isinstance(pid, int) and not isinstance(pid, bool) and pid > 0):
        return False
    if not _pid_alive(pid):
        return False
    stat_info = _parse_proc_stat_entry(f"/proc/{pid}/stat")
    if stat_info is not None:
        raw_path = f"/proc/{pid}/stat"
        with contextlib.suppress(OSError):
            txt = Path(raw_path).read_text(encoding="utf-8", errors="replace")
            rp = txt.rfind(")")
            if rp >= 0:
                rest = txt[rp + 1 :].split()
                if rest and rest[0].strip() == "Z":
                    return False
    return pid_alive_exact(pid, start_ticks)


def _check_sidecar_running(sdir: Path) -> Tuple[bool, Optional[int]]:
    pid_meta = _read_json_dict(sdir / "sidecar.pid")
    if pid_meta is not None:
        pid = _opt_int(pid_meta.get("pid"))
        ticks = str(pid_meta.get("start_ticks") or "").strip() or None
        if pid is not None and _pid_is_live(pid, ticks):
            return True, pid
        return False, None
    lock_path = sdir / "sidecar.lock"
    if lock_path.exists() and _is_flock_held(lock_path):
        return True, None
    return False, None


def _count_meta_files(dirpath: Path) -> int:
    if not dirpath.is_dir():
        return 0
    cnt = 0
    with contextlib.suppress(OSError), os.scandir(dirpath) as it:
        for ent in it:
            if ent.name.endswith(".meta.json") and not ent.name.startswith("."):
                cnt += 1
    return cnt


def get_sidecar_status(bridge_root: Optional[Path] = None) -> Dict[str, Any]:
    """Return fast (<2ms), read-only status of the Swarm Sidecar without launching subprocesses."""
    b_root = resolve_bridge_root(bridge_root)
    sdir = _state_dir(b_root)
    running, pid = _check_sidecar_running(sdir)
    cfg = _load_sidecar_config(None)
    enabled = not (
        str(cfg.get("mode") or "").strip().lower() == "off"
        or cfg.get("autopilot", True) is False
        or cfg.get("sidecar_enabled", True) is False
    )
    st = _load_state(b_root)
    return {
        "running": bool(running),
        "pid": pid,
        "enabled": bool(enabled),
        "state_path": str(sdir / "state.json"),
        "last_tick_at": _opt_float(st.get("last_tick_at")),
        "governor": dict(st.get("governor") or {}),
        "counts": dict(st.get("counts") or {"p1_audit": 0, "p1_log": 0, "p1_log_offline": 0, "p2_digest": 0, "skipped": 0}),
        "recent_audits_count": _count_meta_files(sdir / "audits"),
        "recent_logs_count": _count_meta_files(sdir / "logs"),
    }


def _is_sidecar_job(job: Mapping[str, Any]) -> bool:
    ck = str(job.get("caller_kind") or "").strip()
    src = str(job.get("source") or "").strip()
    return ck == "swarm_sidecar" or src in SIDECAR_SOURCES or src.startswith("swarm_sidecar_")


def _is_local_job(job: Mapping[str, Any]) -> bool:
    return str(job.get("mode") or "").strip().lower() == "local-llm" or str(job.get("pool") or "").strip().lower() == "local-llm"


def _try_mod(name: str) -> Any:
    if name in sys.modules:
        return sys.modules[name]
    repo_dir = str(Path(__file__).resolve().parent)
    if repo_dir not in sys.path:
        sys.path.insert(0, repo_dir)
    with contextlib.suppress(Exception):
        return __import__(name)
    return None


def _is_breaker_open(wb: Optional[Mapping[str, Any]], eff_now: float) -> bool:
    if not isinstance(wb, Mapping):
        return False
    if "open" in wb and not bool(wb.get("open")):
        return False
    wb_exp = _opt_float(wb.get("expires_at_ts"))
    return wb_exp is None or wb_exp > eff_now


def _read_web_breaker_state(b_root: Path, eff_now: float) -> Optional[Mapping[str, Any]]:
    wr = _try_mod("web_relay")
    read_fn = getattr(wr, "read_web_circuit_breaker", None) if wr is not None else None
    if callable(read_fn):
        with contextlib.suppress(Exception):
            res = read_fn(b_root, now=eff_now) if _fn_accepts_kwarg(read_fn, "now") else read_fn(b_root)
            if isinstance(res, Mapping):
                return res
    return read_web_circuit_breaker(b_root, now=eff_now)


def _probe_ego_browser_for_sidecar(eff_cfg: Mapping[str, Any]) -> Dict[str, Any]:
    """Check if macOS ego-browser is the preferred auto channel and executable (no launch).

    Note: Sidecar launchd/systemd units export AGY_BRIDGE_NO_LAUNCH=1 to prevent
    cold-launching Google Chrome; exclude that daemon env flag when probing the
    macOS ego-browser channel while still honoring explicit cfg browser_policy /
    no_launch / authorization_required / browser_channel settings.
    """
    pr = _try_mod("pool_router")
    if pr is None or not hasattr(pr, "detect_host_capability_profile"):
        return {"reachable": False, "state": "pool_router_unavailable"}
    probe_env = {k: v for k, v in os.environ.items() if k != "AGY_BRIDGE_NO_LAUNCH"}
    probe_cfg = dict(eff_cfg)
    if (
        "_raw_browser_policy" in probe_cfg
        and str(probe_cfg.get("browser_policy") or "").strip().lower() == "existing-only"
        and str(probe_cfg.get("_raw_browser_policy") or "").strip().lower() != "existing-only"
        and _env_flag(os.environ, "AGY_BRIDGE_NO_LAUNCH") is True
    ):
        probe_cfg["browser_policy"] = probe_cfg.get("_raw_browser_policy") or "existing-first"
    try:
        profile = pr.detect_host_capability_profile(cfg=probe_cfg, env=probe_env, allow_live_probe=False)
    except Exception:
        return {"reachable": False, "state": "probe_error"}
    if str(profile.get("auto_channel") or "").strip().lower() == "ego-browser":
        return {"reachable": True, "state": "ego_browser_ready", "channel": "ego-browser"}
    return {"reachable": False, "state": "ego_browser_unavailable"}


def evaluate_governor(
    bridge_root: Path,
    cfg: Dict[str, Any],
    *,
    now: Optional[float] = None,
    state: Optional[Mapping[str, Any]] = None,
    chrome_probe: Optional[Mapping[str, Any]] = None,
    ego_probe: Optional[Mapping[str, Any]] = None,
    slot_summary: Optional[Mapping[str, Any]] = None,
    account_pool: Optional[Mapping[str, Any]] = None,
    local_health: Optional[Tuple[bool, Mapping[str, Any]]] = None,
    active_jobs_list: Optional[Sequence[Mapping[str, Any]]] = None,
    web_breaker: Optional[Mapping[str, Any]] = None,
    proxy_audit: Optional[Mapping[str, Any]] = None,
    daemon_status: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Fail-closed governor separating Web Gemini and local-model eligibility."""
    b_root = resolve_bridge_root(bridge_root)
    eff_cfg = _load_sidecar_config(cfg)
    eff_now = float(now) if now is not None else time.time()
    st = _normalize_state(state) if state is not None else _load_state(b_root)

    pace_base = float(eff_cfg.get("launch_pace_seconds") or 3.0)
    p1_local_pace = P1_LOCAL_MIN_PACE_S
    last_p1 = _opt_float(st.get("last_p1_at"))
    last_p1_local = _opt_float(st.get("last_p1_local_at"))
    last_p2 = _opt_float(st.get("last_p2_at"))

    max_tabs = resolve_max_parallel_tabs(cfg=eff_cfg, env=os.environ)
    max_heavy = resolve_max_heavy_tabs(max_slots=max_tabs, cfg=eff_cfg, env=os.environ)

    slots = slot_summary
    if slots is None:
        ap = _try_mod("autopilot")
        if ap is not None and hasattr(ap, "get_browser_slot_summary"):
            with contextlib.suppress(Exception):
                slots = ap.get_browser_slot_summary(bridge_root=b_root, max_slots=max_tabs, max_heavy_slots=max_heavy)
        if not isinstance(slots, Mapping):
            slots = probe_slot_locks_fast(b_root, max_tabs, max_heavy)

    legacy_held = bool(slots.get("legacy_lock_held", False))
    max_slots = int(slots.get("effective_max_slots") or slots.get("max_slots") or max_tabs)
    busy_slots = max_slots if legacy_held else int(slots.get("busy_slots") or 0)
    if legacy_held or bool(slots.get("all_busy", False)):
        free_slots = 0
    elif slots.get("free_slots") is not None:
        free_slots = max(0, int(slots.get("free_slots") or 0))
    else:
        free_slots = max(0, max_slots - busy_slots)
    heavy_busy = int(slots.get("heavy_busy_slots") or slots.get("heavy_busy") or 0)

    jobs = active_jobs_list
    if jobs is None:
        ap = _try_mod("autopilot")
        if ap is not None and hasattr(ap, "list_jobs"):
            with contextlib.suppress(Exception):
                jobs = ap.list_jobs(limit=50)
        if jobs is None:
            jobs = []

    live_jobs = [j for j in jobs if isinstance(j, Mapping) and str(j.get("status") or "").lower() in ("queued", "running")]
    sidecar_web_active = sum(1 for j in live_jobs if _is_sidecar_job(j) and not _is_local_job(j))
    sidecar_web_running = sum(
        1
        for j in live_jobs
        if _is_sidecar_job(j) and not _is_local_job(j) and str(j.get("status") or "").lower() == "running"
    )
    p0_bg_web = sum(1 for j in live_jobs if not _is_sidecar_job(j) and not _is_local_job(j))
    non_sidecar_slots = max(0, busy_slots - sidecar_web_running)
    p0_active = max(p0_bg_web, non_sidecar_slots)

    avail_for_sidecar = max(0, max_slots - p0_active)
    fast_idle = (p0_active == 0) and (avail_for_sidecar >= 6)
    p1_pace = max(P_IDLE_WEB_MIN_PACE_S if fast_idle else P1_WEB_MIN_PACE_S, pace_base * 5.0)
    p2_pace = max(P_IDLE_WEB_MIN_PACE_S if fast_idle else P2_WEB_MIN_PACE_S, pace_base * 2.0)
    next_p1_in_s = 0.0 if last_p1 is None else round(max(0.0, p1_pace - max(0.0, eff_now - last_p1)), 3)
    next_p1_local_in_s = (
        0.0 if last_p1_local is None else round(max(0.0, p1_local_pace - max(0.0, eff_now - last_p1_local)), 3)
    )
    next_p2_in_s = 0.0 if last_p2 is None else round(max(0.0, p2_pace - max(0.0, eff_now - last_p2)), 3)

    cfg_cap = _opt_int(eff_cfg.get("sidecar_max_concurrency"))
    if p0_active == 0 and avail_for_sidecar >= 8:
        if cfg_cap is not None and cfg_cap >= 1:
            sidecar_cap = min(max(1, max_slots - 1), cfg_cap)
        else:
            sidecar_cap = min(4, max(2, avail_for_sidecar - 4))
    else:
        base_cap = min(2, max(1, max_slots - 1))
        sidecar_cap = min(base_cap, cfg_cap) if (cfg_cap is not None and cfg_cap >= 1) else base_cap

    def _result(
        web_ok: bool,
        web_rsn: str,
        loc_ok: bool,
        loc_rsn: str,
        web_cb_rsn: str = "",
        web_ch: str = "",
        eff_free_slots: Optional[int] = None,
        eff_max_slots: Optional[int] = None,
        eff_sidecar_cap: Optional[int] = None,
        warm_pool_seats: Optional[int] = None,
    ) -> Dict[str, Any]:
        out = {
            "web_allowed": bool(web_ok),
            "web_reason": web_rsn,
            "web_channel": web_ch,
            "web_circuit_reason": web_cb_rsn,
            "local_allowed": bool(loc_ok),
            "local_reason": loc_rsn,
            "local_llm_model": eff_cfg.get("local_llm_model"),
            "metrics_scope": "macos_alignment_only" if sys.platform == "darwin" else sys.platform,
            "free_slots": int(free_slots if eff_free_slots is None else eff_free_slots),
            "max_slots": int(max_slots if eff_max_slots is None else eff_max_slots),
            "heavy_busy": int(heavy_busy),
            "p0_active": int(p0_active),
            "sidecar_active": int(sidecar_web_active),
            "sidecar_cap": int(sidecar_cap if eff_sidecar_cap is None else eff_sidecar_cap),
            "p1_pace_s": float(p1_pace),
            "p2_pace_s": float(p2_pace),
            "next_p1_in_s": float(next_p1_in_s),
            "next_p1_local_in_s": float(next_p1_local_in_s),
            "next_p2_in_s": float(next_p2_in_s),
        }
        if warm_pool_seats is not None:
            out["warm_pool_seats"] = int(warm_pool_seats)
        return out

    # Global hard pauses fail-closed for both Web and Local pools.
    if str(eff_cfg.get("mode") or "").strip().lower() == "off":
        return _result(False, "mode_off", False, "mode_off")
    if eff_cfg.get("autopilot", True) is False:
        return _result(False, "autopilot_off", False, "autopilot_off")
    if eff_cfg.get("sidecar_enabled", True) is False:
        return _result(False, "sidecar_disabled", False, "sidecar_disabled")

    # Independent local check (refresh live every 60s when cache is stale).
    local_allowed = False
    local_reason = "local_llm_unhealthy"
    if not eff_cfg.get("local_llm_auto", True):
        local_reason = "local_llm_auto_disabled"
    else:
        lh = local_health
        if lh is None:
            pr = _try_mod("pool_router")
            if pr is not None and hasattr(pr, "probe_local_llm_cached"):
                probe_cfg = dict(eff_cfg)
                probe_cfg["local_llm_health_ttl_s"] = min(30.0, float(probe_cfg.get("local_llm_health_ttl_s") or 30.0))
                if sys.platform == "darwin" and hasattr(pr, "detect_host_capability_profile"):
                    profile = pr.detect_host_capability_profile(cfg=probe_cfg, write_cache=True)
                    if profile.get("local_llm_source") == "omlx" or not str(eff_cfg.get("local_llm_url") or "").strip():
                        for k in ("local_llm_url", "local_llm_model", "local_llm_api_key_env"):
                            if profile.get(k):
                                probe_cfg[k] = profile[k]
                                if profile.get("local_llm_source") == "omlx":
                                    eff_cfg[k] = profile[k]
                llm_url = str(probe_cfg.get("local_llm_url") or getattr(pr, "DEFAULT_LOCAL_LLM_URL", "http://127.0.0.1:11435/v1/chat/completions"))
                ttl_s = min(LOCAL_HEALTH_REFRESH_S, float(probe_cfg.get("local_llm_health_ttl_s") or LOCAL_HEALTH_REFRESH_S))
                lh_kw: Dict[str, Any] = {"llm_url": llm_url, "ttl_s": ttl_s, "allow_live_probe": True}
                if _fn_accepts_kwarg(pr.probe_local_llm_cached, "probe_timeout_s"):
                    lh_kw["probe_timeout_s"] = 1.0
                api_key_env = str(probe_cfg.get("local_llm_api_key_env") or "").strip() or None
                if api_key_env and _fn_accepts_kwarg(pr.probe_local_llm_cached, "api_key_env"):
                    lh_kw["api_key_env"] = api_key_env
                with contextlib.suppress(Exception):
                    lh = pr.probe_local_llm_cached(**lh_kw)
        if isinstance(lh, tuple) and len(lh) >= 2:
            if bool(lh[0]):
                local_allowed = True
                local_reason = "ok"
            else:
                info = lh[1] if isinstance(lh[1], Mapping) else {}
                raw_rsn = str(info.get("reason") or "local_llm_unhealthy")
                local_reason = f"auth_rejected:{raw_rsn}" if raw_rsn in ("http_401", "http_403") else raw_rsn

    # Host-wide Web breaker and Chrome proxy split-brain check (fail-closed for Web, Local stays independent).
    wb = web_breaker if web_breaker is not None else _read_web_breaker_state(b_root, eff_now)
    if _is_breaker_open(wb, eff_now):
        cb_detail = str(wb.get("reason") or "open") if isinstance(wb, Mapping) else "open"
        return _result(False, "web_circuit_breaker", local_allowed, local_reason, web_cb_rsn=cb_detail)

    pa = proxy_audit if proxy_audit is not None else audit_chrome_proxy_split_brain()
    if isinstance(pa, Mapping) and bool(pa.get("split_brain", False)):
        return _result(False, "proxy_split_brain", local_allowed, local_reason)

    # Independent Web Gemini fail-closed check (Chrome CDP first, then macOS ego-browser fallback).
    web_channel = "auto"
    c_probe = chrome_probe
    if c_probe is None:
        try:
            c_probe = probe_chrome_devtools_fast(timeout=0.10, check_cdp_port=True)
        except Exception:
            c_probe = {"reachable": False, "state": "probe_error"}
    if not isinstance(c_probe, Mapping) or not bool(c_probe.get("reachable", False)):
        e_probe = ego_probe
        if e_probe is None and chrome_probe is None and sys.platform == "darwin":
            e_probe = _probe_ego_browser_for_sidecar(eff_cfg)
        if isinstance(e_probe, Mapping) and bool(e_probe.get("reachable", False)):
            web_channel = str(e_probe.get("channel") or "ego-browser")
        else:
            c_state = str(c_probe.get("state") or "unreachable") if isinstance(c_probe, Mapping) else "unreachable"
            return _result(False, f"chrome_{c_state}", local_allowed, local_reason)

    if legacy_held:
        return _result(False, "legacy_lock_held", local_allowed, local_reason)

    # Align warm-pool seat budget on ego-browser so Sidecar never saturates all warm tabs and starves P0 foreground jobs.
    eff_max_slots = max_slots
    eff_free_slots = free_slots
    eff_sidecar_cap = sidecar_cap
    warm_pool_seats: Optional[int] = None
    if web_channel in ("ego-browser", "ego-browser-warm"):
        status = daemon_status
        if status is None and chrome_probe is None and ego_probe is None:
            with contextlib.suppress(Exception):
                rd = _try_mod("relay_daemon")
                if rd is not None:
                    ds_kw: Dict[str, Any] = {"timeout": 0.15}
                    if _fn_accepts_kwarg(rd.daemon_status, "sock_path"):
                        cand_sock = b_root.parent / "relay.sock"
                        if cand_sock.exists() or os.environ.get("PYTEST_CURRENT_TEST"):
                            ds_kw["sock_path"] = cand_sock
                    status = rd.daemon_status(**ds_kw)
        raw_pool: Optional[int] = None
        daemon_busy = 0
        if isinstance(status, Mapping) and status.get("running") is True:
            pool_size = status.get("pool_size")
            if type(pool_size) is int and pool_size > 0:
                raw_pool = pool_size
            with contextlib.suppress(TypeError, ValueError, OverflowError):
                daemon_busy = max(0, int(status.get("active_relays") or 0))
            tabs = status.get("tabs")
            if isinstance(tabs, Mapping):
                daemon_busy = max(
                    daemon_busy,
                    sum(1 for tab in tabs.values() if isinstance(tab, Mapping) and tab.get("busy") is True),
                )
        if raw_pool is None:
            raw_pool = _opt_int(os.environ.get("AGY_BRIDGE_RELAY_POOL_SIZE"))
        if raw_pool is None:
            raw_pool = _opt_int(eff_cfg.get("relay_pool_size"))
        warm_pool_seats = max(1, min(8, raw_pool if raw_pool is not None else 2))
        eff_max_slots = min(max_slots, warm_pool_seats)
        live_web_busy = max(busy_slots, p0_bg_web + sidecar_web_active, daemon_busy)
        eff_free_slots = max(0, eff_max_slots - live_web_busy)
        eff_sidecar_cap = min(sidecar_cap, max(0, eff_max_slots - 1))

    # SAFETY: Strictly reserve >= 1 free slot for P0 foreground traffic at all times.
    if eff_free_slots < 2:
        return _result(
            False,
            f"insufficient_free_slots:{eff_free_slots}<2",
            local_allowed,
            local_reason,
            eff_free_slots=eff_free_slots,
            eff_max_slots=eff_max_slots,
            eff_sidecar_cap=eff_sidecar_cap,
            warm_pool_seats=warm_pool_seats,
        )

    if sidecar_web_active >= eff_sidecar_cap:
        return _result(
            False,
            f"sidecar_concurrency_cap:{sidecar_web_active}>={eff_sidecar_cap}",
            local_allowed,
            local_reason,
            eff_free_slots=eff_free_slots,
            eff_max_slots=eff_max_slots,
            eff_sidecar_cap=eff_sidecar_cap,
            warm_pool_seats=warm_pool_seats,
        )

    acct_pool = account_pool
    if acct_pool is None:
        pr = _try_mod("pool_router")
        if pr is not None and hasattr(pr, "get_account_pool_status"):
            with contextlib.suppress(Exception):
                acct_pool = pr.get_account_pool_status(b_root, cfg=eff_cfg)
    if not isinstance(acct_pool, Mapping):
        return _result(False, "account_pool_unavailable", local_allowed, local_reason, eff_free_slots=eff_free_slots, eff_max_slots=eff_max_slots, eff_sidecar_cap=eff_sidecar_cap, warm_pool_seats=warm_pool_seats)
    # INV-W9-4: Single-account errors/cooldowns/quarantines are isolated per account as long as >= 1 healthy account exists.
    if int(acct_pool.get("healthy_accounts") or 0) <= 0:
        return _result(False, "no_healthy_accounts", local_allowed, local_reason, eff_free_slots=eff_free_slots, eff_max_slots=eff_max_slots, eff_sidecar_cap=eff_sidecar_cap, warm_pool_seats=warm_pool_seats)

    return _result(True, "ok", local_allowed, local_reason, web_ch=web_channel, eff_free_slots=eff_free_slots, eff_max_slots=eff_max_slots, eff_sidecar_cap=eff_sidecar_cap, warm_pool_seats=warm_pool_seats)


def evaluate_p3_radar_eligibility(
    bridge_root: Path,
    cfg: Optional[Dict[str, Any]] = None,
    *,
    gov: Optional[Mapping[str, Any]] = None,
    p1_inflight: int = 0,
    p1_queued: int = 0,
    p2_inflight: int = 0,
    active_p3: int = 0,
    radar_root: Optional[Path] = None,
    source_key: str = "",
    synthetic: bool = False,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Fail-closed P3 Frontier Radar gate strictly below P0 (interactive), P1 (audit/log), and P2 (digest)."""
    eff_now = float(now) if now is not None else time.time()
    eff_gov = dict(gov) if isinstance(gov, Mapping) else evaluate_governor(bridge_root, dict(cfg or {}), now=eff_now)
    free_slots = int(eff_gov.get("free_slots") or 0)
    p0_active = int(eff_gov.get("p0_active") or 0)

    def _deny(reason: str) -> Dict[str, Any]:
        return {
            "allowed": False,
            "reason": reason,
            "priority": "P3",
            "free_slots": free_slots,
            "p0_active": p0_active,
        }

    if int(active_p3) > 0:
        return _deny("p3_already_active")
    if not bool(eff_gov.get("web_allowed")):
        return _deny(str(eff_gov.get("web_reason") or "web_paused"))
    if p0_active > 0:
        return _deny("p0_active")
    if int(p1_inflight) > 0 or int(p1_queued) > 0:
        return _deny("p1_preempts_p3")
    if int(p2_inflight) > 0:
        return _deny("p2_preempts_p3")
    if free_slots < 2:
        return _deny(f"reserved_slots_insufficient:{free_slots}<2")
    if radar_root is not None and source_key:
        rg = _try_mod("radar_gate")
        if rg is not None and hasattr(rg, "is_source_breaker_open"):
            is_open, brk = rg.is_source_breaker_open(Path(radar_root), source_key, synthetic=synthetic, now_epoch=eff_now)
            if is_open:
                return _deny(f"radar_source_breaker_open:{brk.get('cooldown_remaining_s')}s")
    return {
        "allowed": True,
        "reason": "p3_allowed",
        "priority": "P3",
        "free_slots": free_slots,
        "p0_active": p0_active,
    }


def _prune_archive_dir(adir: Path, max_entries: int = ARCHIVE_MAX_ENTRIES, *, ext: str = ".meta.json") -> None:
    if not adir.is_dir():
        return
    entries: List[Tuple[float, Path]] = []
    with contextlib.suppress(OSError), os.scandir(adir) as it:
        for ent in it:
            if ent.name.endswith(ext) and not ent.name.startswith("."):
                with contextlib.suppress(OSError):
                    entries.append((ent.stat().st_mtime, Path(ent.path)))
    if len(entries) <= max_entries:
        return
    entries.sort(key=lambda item: item[0])
    for _, old_p in entries[: len(entries) - max_entries]:
        with contextlib.suppress(OSError):
            old_p.unlink()
        if ext == ".meta.json":
            sib_md = old_p.with_name(old_p.name[: -len(ext)] + ".md")
            with contextlib.suppress(OSError):
                if sib_md.is_file():
                    sib_md.unlink()


def _extract_result_summary(job: Mapping[str, Any], max_chars: int = 800) -> str:
    txt = str(job.get("result_text") or "").strip()
    rpath = str(job.get("result_path") or "").strip()
    if not txt and rpath and os.path.isfile(rpath):
        with contextlib.suppress(OSError), open(rpath, "rb") as fh:
            txt = fh.read(8192).decode("utf-8", errors="replace").strip()
    if not txt:
        txt = str(job.get("result_preview") or "").strip()
    if not txt:
        return ""
    lines = txt.splitlines()
    while lines and (not lines[0].strip() or lines[0].strip().lower() == "# result" or lines[0].strip().lower().startswith("# result:")):
        lines.pop(0)
    clean = "\n".join(lines).strip()
    san = _try_mod("sanitizer")
    if san is not None and hasattr(san, "redact_text"):
        with contextlib.suppress(Exception):
            clean = san.redact_text(clean)[0]
    return trim_text_at_line_boundary(clean, max_chars).rstrip()


def _safe_slug(raw: str, fallback: str = "item", max_len: int = 32) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", str(raw or "")).strip("_")
    return (cleaned[:max_len] or fallback)


def _sidecar_identity(job: Mapping[str, Any], meta: Mapping[str, Any]) -> Dict[str, Any]:
    """Use the actual producer's identifiers, not a later read's or a cache lookup's."""
    trace = job.get("trace_id") or job.get("offload_id") or meta.get("trace_id") or meta.get("offload_id")
    attempt = job.get("attempt_id") or meta.get("attempt_id")
    return {k: str(v) for k, v in (("trace_id", trace), ("attempt_id", attempt)) if v}


def _harvest_active_jobs(
    b_root: Path,
    state: Dict[str, Any],
    eff_now: float,
    *,
    dry_run: bool = False,
) -> Dict[str, List[str]]:
    harvested: Dict[str, List[str]] = {"audits": [], "logs": [], "digests": [], "errors": []}
    active = state.get("active_jobs")
    if not isinstance(active, dict) or not active:
        return harvested
    ap = _try_mod("autopilot")
    if ap is None or not hasattr(ap, "get_job"):
        return harvested
    sdir = _state_dir(b_root)

    for jid, meta in list(active.items()):
        if not isinstance(meta, Mapping):
            if not dry_run:
                active.pop(jid, None)
            continue
        job = None
        with contextlib.suppress(Exception):
            job = ap.get_job(jid, include_result=True)
        if job is None:
            dispatched_at = _opt_float(meta.get("dispatched_at")) or 0.0
            wpid = _opt_int(meta.get("worker_pid") or meta.get("pid"))
            wticks = str(meta.get("worker_start_ticks") or meta.get("pid_start_ticks") or "").strip() or None
            age_s = eff_now - dispatched_at
            if age_s > ORPHAN_PID_REAP_AFTER_S and (wpid is None or not _pid_is_live(wpid, wticks)):
                harvested["errors"].append(jid)
                if not dry_run:
                    active.pop(jid, None)
            elif not dry_run and age_s > 86400.0:
                active.pop(jid, None)
            continue
        st = str(job.get("status") or "").lower()
        if st in ("queued", "running"):
            wpid = _opt_int(job.get("worker_pid") or job.get("pid") or meta.get("worker_pid") or meta.get("pid"))
            wticks = str(job.get("pid_start_ticks") or meta.get("worker_start_ticks") or meta.get("pid_start_ticks") or "").strip() or None
            started_ts = (
                _opt_float(job.get("started_at_ts"))
                or _opt_float(job.get("created_at_ts"))
                or _opt_float(meta.get("dispatched_at"))
                or 0.0
            )
            if (eff_now - started_ts) > ORPHAN_PID_REAP_AFTER_S and (
                (st == "queued" and wpid is None) or (wpid is not None and not _pid_is_live(wpid, wticks))
            ):
                harvested["errors"].append(jid)
                if not dry_run:
                    active.pop(jid, None)
            continue
        if st in ("error", "cancelled", "failed", "not_found", "busy_deferred"):
            harvested["errors"].append(jid)
            if not dry_run:
                active.pop(jid, None)
            continue
        if st != "done":
            continue

        src = str(meta.get("source") or job.get("source") or "")
        rpath = str(job.get("result_path") or "")
        summary = _extract_result_summary(job)
        if not dry_run:
            active.pop(jid, None)

        if src == "swarm_sidecar_audit" or meta.get("kind") == "audit":
            wt = str(meta.get("worktree") or job.get("project") or "")
            dsha = str(meta.get("diff_sha") or hashlib.sha256(jid.encode("utf-8")).hexdigest())
            task_id = str(job.get("task_id") or meta.get("task_id") or "")
            slug = _safe_slug(Path(wt).name if wt else "repo", "repo")
            rec_id = f"{slug}_{dsha[:12]}"
            harvested["audits"].append(rec_id)
            if not dry_run:
                adir = sdir / "audits"
                _ensure_secure_dir(adir)
                _atomic_write_json(
                    adir / f"{rec_id}.meta.json",
                    {
                        "id": rec_id,
                        "job_id": jid,
                        "task_id": task_id,
                        **_sidecar_identity(job, meta),
                        "worktree": wt,
                        "git_common_dir": str(meta.get("git_common_dir") or ""),
                        "diff_sha": dsha,
                        "artifact_content_sha256": dsha,
                        "result_path": rpath,
                        "summary": summary,
                        "created_at": _utc_now_iso(),
                        "created_at_ts": eff_now,
                    },
                    mode=0o600,
                    dir_mode=0o700,
                    fsync=False,
                )
                _prune_archive_dir(adir, ARCHIVE_MAX_ENTRIES)
        elif src == "swarm_sidecar_log" or meta.get("kind") == "log":
            conv_id = str(meta.get("conv_id") or "")
            osha = str(meta.get("output_sha") or hashlib.sha256(jid.encode("utf-8")).hexdigest())
            task_id = str(job.get("task_id") or meta.get("task_id") or "")
            slug = _safe_slug(conv_id[:16] if conv_id else "worker", "worker", 16)
            rec_id = f"{slug}_{osha[:12]}"
            harvested["logs"].append(rec_id)
            if not dry_run:
                ldir = sdir / "logs"
                _ensure_secure_dir(ldir)
                _atomic_write_json(
                    ldir / f"{rec_id}.meta.json",
                    {
                        "id": rec_id,
                        "job_id": jid,
                        "task_id": task_id,
                        **_sidecar_identity(job, meta),
                        "conv_id": conv_id,
                        "output_sha": osha,
                        "artifact_content_sha256": osha,
                        "result_path": rpath,
                        "summary": summary,
                        "created_at": _utc_now_iso(),
                        "created_at_ts": eff_now,
                    },
                    mode=0o600,
                    dir_mode=0o700,
                    fsync=False,
                )
                _prune_archive_dir(ldir, ARCHIVE_MAX_ENTRIES)
        elif src == "swarm_sidecar_digest" or meta.get("kind") == "digest":
            rel_path = str(meta.get("rel_path") or "")
            file_sha = str(meta.get("file_sha256") or "")
            task_id = str(job.get("task_id") or meta.get("task_id") or "")
            root_cid = str(meta.get("root_cid") or "swarm_sidecar")
            if (_stale_digest_reason(meta) or
                    (file_sha and job.get("artifact_content_sha256") and job["artifact_content_sha256"] != file_sha)):
                harvested["errors"].append(jid)
                continue
            harvested["digests"].append(rel_path or jid)
            if not dry_run and rel_path and file_sha:
                pr = _try_mod("pool_router")
                if pr is not None and hasattr(pr, "compute_digest_key"):
                    dkey = pr.compute_digest_key({rel_path: file_sha}, schema_ver="v1")
                    tags = {k: meta[k] for k in ("permission_scope", "tenant_scope", "workspace_hash", "read_range") if k in meta}
                    if meta.get("worktree"):
                        tags.setdefault("workspace_hash", digest_workspace_hash(meta["worktree"]))
                    if pr.read_file_digest(dkey, root=b_root, file_sha256=file_sha, **tags) is None:
                        content = str(job.get("result_text") or "").strip()
                        if not content and rpath and os.path.isfile(rpath):
                            with contextlib.suppress(OSError):
                                content = Path(rpath).read_text(encoding="utf-8", errors="replace").strip()
                        if content:
                            origin = _sidecar_identity(job, meta)
                            if meta.get("full_path"):
                                path = os.path.realpath(str(meta["full_path"]))
                                origin["file_hash"] = hashlib.sha256(path.encode("utf-8", errors="ignore")).hexdigest()[:12]
                            local = job.get("channel") == "local-llm" or job.get("mode") == "local-llm"
                            pr.write_file_digest(
                                dkey,
                                content,
                                meta={
                                    **origin,
                                    **tags,
                                    "tier": "tier1_4b" if local else "tier2_web",
                                    "channel": str(job.get("channel") or ("local-llm" if local else "web-gemini")),
                                    "source": "swarm_sidecar_digest",
                                    "task_id": task_id,
                                    "files": [rel_path],
                                    "file_sha256": file_sha,
                                    "artifact_content_sha256": file_sha,
                                    "file_hashes": {rel_path: file_sha},
                                    "schema_ver": "v1",
                                },
                                root=b_root,
                            )
                    if (stored := pr.read_file_digest(dkey, root=b_root, file_sha256=file_sha, **tags)) is not None:
                        dp_rel = stored["rel_path"]
                        stored_meta = stored.get("meta") or {}
                        idx_kwargs: Dict[str, Any] = {
                            "root": b_root,
                            "file_hashes": {rel_path: file_sha},
                        }
                        if _fn_accepts_kwarg(pr.update_swarm_digest_index, "meta"):
                            idx_kwargs["meta"] = stored_meta
                        elif _fn_accepts_kwarg(pr.update_swarm_digest_index, "task_id"):
                            idx_kwargs["task_id"] = stored_meta.get("task_id")
                        pr.update_swarm_digest_index(
                            root_cid,
                            [rel_path],
                            dp_rel,
                            **idx_kwargs,
                        )
    return harvested


def _sessions_dir() -> Path:
    ov = str(os.environ.get("AGY_GUARD_SESSIONS_DIR") or "").strip()
    if ov:
        return Path(ov).expanduser().resolve()
    return _home_dir() / ".cache" / "agy-guard" / "sessions"


def _brain_dir() -> Path:
    ov = str(os.environ.get("AGY_BRAIN_DIR") or "").strip()
    if ov:
        return Path(ov).expanduser().resolve()
    return _home_dir() / ".gemini" / "antigravity-cli" / "brain"


def _parse_worktree_porcelain(stdout: str) -> List[str]:
    out: List[str] = []
    cur_path: Optional[str] = None
    is_bare = False
    for raw_ln in (stdout or "").splitlines() + [""]:
        ln = raw_ln.strip()
        if not ln:
            if cur_path and not is_bare:
                out.append(cur_path)
            cur_path, is_bare = None, False
        elif ln.startswith("worktree "):
            cur_path = ln[9:].strip()
        elif ln == "bare":
            is_bare = True
    return out


def _is_verified_git_worktree(cand_path: str) -> Optional[str]:
    if not cand_path or not os.path.isdir(cand_path):
        return None
    real_cand = os.path.realpath(cand_path)
    top = _run_git(real_cand, ["rev-parse", "--show-toplevel"], timeout=1.0)
    if top.returncode != 0 or not top.stdout.strip():
        return None
    if os.path.realpath(top.stdout.strip()) != real_cand:
        return None
    return real_cand


def _parse_active_sessions_worktrees(md_path: Path, base_dir: Path) -> List[str]:
    if not md_path.is_file():
        return []
    raw = ""
    with contextlib.suppress(OSError), open(md_path, "rb") as fh:
        raw = fh.read(262144).decode("utf-8", errors="replace")
    if not raw:
        return []
    cands: List[str] = []
    saw_active = False
    in_active = False
    for raw_ln in raw.splitlines():
        ln = raw_ln.strip()
        low = ln.lower()
        if low.startswith("## "):
            if low == "## active":
                saw_active = True
                in_active = True
            elif in_active:
                break
            continue
        if saw_active and not in_active:
            continue
        if not ln.startswith("|"):
            continue
        if re.match(r"^\|\s*:?-{2,}", ln):
            continue
        tokens: List[str] = []
        for span in re.findall(r"`([^`]+)`", ln):
            tokens.extend(part.strip() for part in span.split("<br>") if part.strip())
        if not tokens:
            for cell in ln.split("|")[1:-1]:
                tokens.extend(part.strip() for part in cell.split("<br>") if part.strip())
        for tok in tokens:
            if tok == "-" or ("/" not in tok and "\\" not in tok and not tok.startswith(".")):
                continue
            p = Path(tok)
            if not p.is_absolute():
                p = base_dir / p
            if p.is_dir():
                cands.append(str(p))
    return cands


def _consume_wake_signal(b_root: Path, *, dry_run: bool = False) -> Tuple[List[str], bool]:
    wake_p = _state_dir(b_root) / "wake.json"
    if not wake_p.is_file():
        return [], False
    data = _read_json_dict(wake_p) or {}
    if not dry_run:
        with contextlib.suppress(OSError):
            wake_p.unlink()
    wts: List[str] = []
    raw_wt = str(data.get("worktree") or "").strip()
    if raw_wt:
        wts.append(raw_wt)
    raw_list = data.get("worktrees")
    if isinstance(raw_list, list):
        for item in raw_list:
            s = str(item or "").strip()
            if s:
                wts.append(s)
    return wts, True


def wake_sidecar(
    bridge_root: Optional[Path] = None,
    *,
    worktree: Optional[str] = None,
    reason: str = "hook_ping",
) -> Path:
    """Write lightweight wake.json ping so sidecar wakes and inspects dirty worktrees promptly."""
    sdir = _state_dir(resolve_bridge_root(bridge_root))
    _ensure_secure_dir(sdir)
    wp = sdir / "wake.json"
    _atomic_write_json(
        wp,
        {"ts": time.time(), "worktree": str(worktree or "").strip(), "reason": str(reason or "hook_ping")},
        mode=0o600,
        dir_mode=0o700,
        fsync=False,
    )
    return wp


def wake_canary_digest(*, bridge_root, worktree, rel_path, file_sha256, read_range, permission_scope,
                       lane, role, task_id, trace_id, attempt_id, agy_session_id="", session_hash=""):
    """Coalesce retries of one attempt, never another task's lifecycle."""
    import pool_router
    span = pool_router.digest_range(read_range)
    if not span or not re.fullmatch(r"[0-9a-f]{64}", file_sha256):
        return None
    identity = dict(worktree=worktree, rel_path=rel_path, permission_scope=permission_scope,
                    read_range=span, file_sha256=file_sha256, lane=lane)
    dedupe = [identity, session_hash, task_id, trace_id, attempt_id]
    key = hashlib.sha256(json.dumps(dedupe, sort_keys=True).encode()).hexdigest()
    pending = _state_dir(bridge_root) / "canary"
    _ensure_secure_dir(pending)
    path = pending / f"{key}.json"
    with _with_lock(pending / ".enqueue.lock"):
        if path.exists():
            return path
        if sum(1 for _ in pending.glob("*.json")) >= 64:
            return None
        _atomic_write_json(path, dict(**identity, role=role, task_id=task_id, trace_id=trace_id,
                                     attempt_id=attempt_id, agy_session_id=agy_session_id,
                                     session_hash=session_hash), mode=0o600, dir_mode=0o700, fsync=False)
        return path


def _serve_canary_demand(b_root, cfg):
    """One explicitly requested Tier-0 outline per tick; no Web or whole-file worker fallback."""
    pending = next((_state_dir(b_root) / "canary").glob("*.json"), None)
    if pending is None:
        return None
    from _bridge_util import tier0_snapshot_map
    import fast_cli
    import pool_router as pr

    req = _read_json_dict(pending) or {}
    meta = {k: req.get(k) for k in ("task_id", "trace_id", "attempt_id", "agy_session_id", "session_hash",
                                    "lane", "role", "permission_scope", "read_range", "file_sha256")}

    def failed(reason):
        if meta["task_id"]:
            with contextlib.suppress(OSError, RuntimeError):
                fast_cli.canary_event(b_root, "worker_cli_canary_failed", **meta, reason=reason)
        return reason

    try:
        if (not cfg.get("sidecar_enabled", True) or cfg.get("worker_cli_canary_enabled") is not True
                or req["lane"] != cfg.get("worker_cli_canary_lane", "swarm-review")
                or req["role"] not in fast_cli._CANARY_ROLES):
            return failed("disabled")
        fast_cli.canary_event(b_root, "worker_cli_canary_started", **meta)
        # Permissions and bytes may have changed since enqueue. Re-authorize
        # and summarize this exact, stable snapshot, never a second file open.
        root, rel, sha, _, raw = fast_cli.canary_source(
            cfg, req["worktree"], req["rel_path"], req["permission_scope"], include_bytes=True)
        span = pr.digest_range(req["read_range"])
        if not span or sha != req["file_sha256"]:
            return failed("stale")
        tags = dict(workspace_hash=pr.digest_workspace_hash(root), permission_scope=req["permission_scope"],
                    read_range=span)
        meta.update(tags, file_sha256=sha, file_hash=hashlib.sha256(str(root / rel).encode()).hexdigest()[:12])
        key = pr.compute_digest_key({rel: sha})
        hit = pr.read_file_digest(key, root=b_root, file_sha256=sha, **tags)
        if hit and hit["meta"].get("rel_path") == rel and hit["meta"].get("read_range") == span:
            meta["artifact_content_sha256"] = hit["meta"]["digest_sha256"]
        else:
            first = 1
            if span != "full":
                lines = raw.splitlines(keepends=True)
                first, last = span["start_line"], span["end_line"]
                if last > len(lines):
                    return failed("stale")
                raw = b"".join(lines[first - 1:last])
            _, _, outline = tier0_snapshot_map(raw, rel, first_line=first)
            meta["artifact_content_sha256"] = hashlib.sha256(outline.encode()).hexdigest()
            receipt = pr.write_file_digest(key, outline, root=b_root, meta={
                **meta, "rel_path": rel, "tier": "tier0_local", "source": "worker_cli_canary",
            })
            if receipt is None:
                return failed("unavailable")
        fast_cli.canary_event(b_root, "worker_cli_canary_completed", **meta)
        return "ready"
    except (KeyError, OSError, RuntimeError, TypeError, ValueError):
        return failed("rejected")
    finally:
        with contextlib.suppress(OSError):
            pending.unlink()


def _is_pytest_unredirected_home() -> bool:
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    with contextlib.suppress(Exception):
        import pwd

        real_home = os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir)
        cur_home = os.path.realpath(str(_home_dir()))
        return cur_home == real_home
    return True


def _worktree_scan_roots(scan_roots: Optional[Sequence[Any]] = None) -> List[Path]:
    if scan_roots is not None:
        return [Path(r).expanduser() for r in scan_roots if str(r or "").strip()]
    if "AGY_WORKTREE_SCAN_ROOTS" in os.environ:
        raw = str(os.environ.get("AGY_WORKTREE_SCAN_ROOTS") or "").strip()
        return [Path(p).expanduser() for p in raw.split(os.pathsep) if p.strip()] if raw else []
    if _is_pytest_unredirected_home():
        return []
    h = _home_dir()
    return [
        h / ".gemini" / "antigravity-cli" / "worktrees",
        h / ".gemini" / "antigravity" / "worktrees",
    ]


def _tmp_worktree_scan_root(tmp_scan_root: Optional[Any] = None) -> Optional[Path]:
    if tmp_scan_root is not None:
        s = str(tmp_scan_root).strip()
        return Path(s).expanduser() if s else None
    if "AGY_TMP_WORKTREE_ROOT" in os.environ:
        s = str(os.environ.get("AGY_TMP_WORKTREE_ROOT") or "").strip()
        return Path(s).expanduser() if s else None
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    return Path("/tmp")


def _worktree_activity_mtime(wt_path: str, *, deadline: float) -> Optional[float]:
    max_mt: Optional[float] = None

    def _bump(p: str) -> None:
        nonlocal max_mt
        with contextlib.suppress(OSError):
            mt = os.stat(p).st_mtime
            if max_mt is None or mt > max_mt:
                max_mt = mt

    _bump(wt_path)
    git_p = os.path.join(wt_path, ".git")
    _bump(git_p)
    if os.path.isdir(git_p):
        _bump(os.path.join(git_p, "index"))
        _bump(os.path.join(git_p, "HEAD"))
    elif os.path.isfile(git_p):
        with contextlib.suppress(OSError), open(git_p, "rb") as fh:
            line = fh.read(512).decode("utf-8", errors="ignore").strip()
        if line.lower().startswith("gitdir:"):
            gdir = line.split(":", 1)[1].strip()
            if gdir:
                if not os.path.isabs(gdir):
                    gdir = os.path.normpath(os.path.join(wt_path, gdir))
                _bump(gdir)
                _bump(os.path.join(gdir, "index"))
                _bump(os.path.join(gdir, "HEAD"))

    # Bounded shallow scan catches in-place dirty edits before git add/commit.
    queue: List[Tuple[str, int]] = [(wt_path, 0)]
    stat_budget = 160
    while queue and stat_budget > 0 and time.monotonic() < deadline:
        cur_dir, depth = queue.pop(0)
        with contextlib.suppress(OSError), os.scandir(cur_dir) as it:
            for ent in it:
                if stat_budget <= 0 or time.monotonic() >= deadline:
                    break
                name = ent.name
                if name in _WORKTREE_WALK_SKIP_DIRS or name in SKIP_DYNAMIC_STATE_FILES:
                    continue
                stat_budget -= 1
                with contextlib.suppress(OSError):
                    st = ent.stat(follow_symlinks=False)
                    if max_mt is None or st.st_mtime > max_mt:
                        max_mt = st.st_mtime
                    if depth < 2 and not name.startswith(".") and ent.is_dir(follow_symlinks=False):
                        queue.append((ent.path, depth + 1))
    return max_mt


def _collect_fs_worktree_candidates(
    eff_now: float,
    *,
    scan_roots: Optional[Sequence[Any]] = None,
    tmp_scan_root: Optional[Any] = None,
) -> List[str]:
    deadline = time.monotonic() + WORKTREE_SCAN_BUDGET_S
    raw_cands: List[str] = []
    seen_raw: set = set()

    def _queue_git_cand(p: str) -> None:
        if p not in seen_raw and os.path.exists(os.path.join(p, ".git")):
            seen_raw.add(p)
            raw_cands.append(p)

    for root_p in _worktree_scan_roots(scan_roots):
        if time.monotonic() >= deadline or not root_p.is_dir():
            continue
        with contextlib.suppress(OSError), os.scandir(root_p) as it:
            for ent in it:
                if time.monotonic() >= deadline:
                    break
                if ent.name.startswith(".") or not ent.is_dir(follow_symlinks=False):
                    continue
                if os.path.exists(os.path.join(ent.path, ".git")):
                    _queue_git_cand(ent.path)
                    continue
                with contextlib.suppress(OSError), os.scandir(ent.path) as sub_it:
                    for sub in sub_it:
                        if time.monotonic() >= deadline:
                            break
                        if sub.name.startswith(".") or not sub.is_dir(follow_symlinks=False):
                            continue
                        _queue_git_cand(sub.path)

    tmp_root = _tmp_worktree_scan_root(tmp_scan_root)
    if tmp_root is not None and time.monotonic() < deadline and tmp_root.is_dir():
        with contextlib.suppress(OSError), os.scandir(tmp_root) as it:
            for ent in it:
                if time.monotonic() >= deadline:
                    break
                name = ent.name
                if (
                    name.startswith(".")
                    or name.startswith("pytest-of-")
                    or name.startswith("tmp")
                    or "-wt-" not in name
                    or not ent.is_dir(follow_symlinks=False)
                ):
                    continue
                _queue_git_cand(ent.path)

    scored: List[Tuple[float, str]] = []
    for cand in raw_cands:
        if time.monotonic() >= deadline:
            break
        mt = _worktree_activity_mtime(cand, deadline=deadline)
        if mt is None:
            continue
        if (eff_now - mt) <= WORKTREE_ACTIVE_MTIME_S:
            scored.append((mt, cand))
    scored.sort(key=lambda item: item[0], reverse=True)
    return [cand for _, cand in scored]


def _discover_active_worktrees(
    eff_now: float,
    *,
    extra_worktrees: Optional[Sequence[str]] = None,
    scan_roots: Optional[Sequence[Any]] = None,
    tmp_scan_root: Optional[Any] = None,
) -> List[str]:
    sdir = _sessions_dir()
    seed_cwds: List[Tuple[float, str]] = []
    if sdir.is_dir():
        with contextlib.suppress(OSError), os.scandir(sdir) as it:
            for ent in it:
                if not (ent.name.endswith(".json") and not ent.name.startswith(".")):
                    continue
                with contextlib.suppress(OSError):
                    st = ent.stat()
                    if (eff_now - st.st_mtime) > RECENT_SESSION_MAX_AGE_S:
                        continue
                    data = _read_json_dict(Path(ent.path))
                    if not data:
                        continue
                    cand = str(data.get("last_git_cwd") or data.get("last_cwd") or "").strip()
                    if cand and os.path.isdir(cand):
                        seed_cwds.append((st.st_mtime, cand))
    seed_cwds.sort(key=lambda item: item[0], reverse=True)

    discovered: List[str] = []
    seen: set = set()
    checked_roots: set = set()

    def _add_verified(raw_wt: str, *, preverified: bool = False) -> bool:
        if len(discovered) >= MAX_WORKTREES_SCAN:
            return False
        real_wt = os.path.realpath(raw_wt) if (preverified and os.path.isdir(raw_wt)) else _is_verified_git_worktree(raw_wt)
        if real_wt and real_wt not in seen:
            seen.add(real_wt)
            discovered.append(real_wt)
            return True
        return False

    def _scan_root_extras(root_dir: str) -> None:
        if len(discovered) >= MAX_WORKTREES_SCAN or not os.path.isdir(root_dir):
            return
        real_root = os.path.realpath(root_dir)
        if real_root in checked_roots:
            return
        checked_roots.add(real_root)
        wt_sub = Path(real_root) / ".worktrees"
        if wt_sub.is_dir():
            sub_ents: List[Tuple[float, str]] = []
            with contextlib.suppress(OSError), os.scandir(wt_sub) as it:
                for ent in it:
                    if not ent.name.startswith(".") and ent.is_dir(follow_symlinks=False):
                        with contextlib.suppress(OSError):
                            sub_ents.append((ent.stat().st_mtime, ent.path))
            sub_ents.sort(key=lambda item: item[0], reverse=True)
            for _, sub_p in sub_ents:
                _add_verified(sub_p)
                if len(discovered) >= MAX_WORKTREES_SCAN:
                    return
        as_md = Path(real_root) / "ACTIVE_SESSIONS.md"
        for cand in _parse_active_sessions_worktrees(as_md, Path(real_root)):
            _add_verified(cand)
            if len(discovered) >= MAX_WORKTREES_SCAN:
                return

    for _, cwd in seed_cwds:
        if len(discovered) >= MAX_WORKTREES_SCAN:
            break
        porcelain_wts: List[str] = []
        proc = _run_git(cwd, ["worktree", "list", "--porcelain"], timeout=1.5)
        if proc.returncode == 0 and proc.stdout:
            porcelain_wts.extend(_parse_worktree_porcelain(proc.stdout))
        else:
            top = _run_git(cwd, ["rev-parse", "--show-toplevel"], timeout=1.0)
            if top.returncode == 0 and top.stdout.strip():
                porcelain_wts.append(top.stdout.strip())
        for raw_wt in porcelain_wts:
            _add_verified(raw_wt, preverified=True)
            if len(discovered) >= MAX_WORKTREES_SCAN:
                break
        for root_cand in (cwd, *(porcelain_wts[:1])):
            _scan_root_extras(root_cand)
            if len(discovered) >= MAX_WORKTREES_SCAN:
                break

    ov_as = str(os.environ.get("AGY_ACTIVE_SESSIONS_PATH") or "").strip()
    if ov_as and len(discovered) < MAX_WORKTREES_SCAN:
        as_p = Path(ov_as).expanduser().resolve()
        for cand in _parse_active_sessions_worktrees(as_p, as_p.parent):
            _add_verified(cand)
            if len(discovered) >= MAX_WORKTREES_SCAN:
                break
    for raw_extra in (extra_worktrees or ()):
        if len(discovered) >= MAX_WORKTREES_SCAN:
            break
        _add_verified(str(raw_extra))
    if len(discovered) < MAX_WORKTREES_SCAN:
        for fs_cand in _collect_fs_worktree_candidates(
            eff_now,
            scan_roots=scan_roots,
            tmp_scan_root=tmp_scan_root,
        ):
            if len(discovered) >= MAX_WORKTREES_SCAN:
                break
            _add_verified(fs_cand)
    return discovered


def _parse_numstat_entries(stdout: str) -> Tuple[int, List[str]]:
    total = 0
    files: List[str] = []
    for ln in (stdout or "").splitlines():
        cols = ln.split("\t", 2)
        if len(cols) < 3:
            continue
        a_s, d_s, raw_p = cols[0].strip(), cols[1].strip(), cols[2].strip().strip('"').replace("\\", "/")
        if a_s.isdigit():
            total += int(a_s)
        if d_s.isdigit():
            total += int(d_s)
        if "{" in raw_p and "=>" in raw_p:
            raw_p = _GIT_BRACE_RENAME_RE.sub(r"\2", raw_p)
        elif " => " in raw_p:
            raw_p = raw_p.split(" => ", 1)[1]
        raw_p = re.sub(r"/+", "/", raw_p).lstrip("/")
        if raw_p:
            files.append(raw_p)
    return total, list(dict.fromkeys(files))


def _is_secret_rel_path(rel_path: str) -> bool:
    norm = str(rel_path or "").replace("\\", "/").strip()
    if not norm:
        return True
    san = _try_mod("sanitizer")
    if san is not None and hasattr(san, "is_excluded_rel_path"):
        with contextlib.suppress(Exception):
            if san.is_excluded_rel_path(norm)[0]:
                return True
    return bool(_SECRET_BASENAME_RE.search(os.path.basename(norm)))


def _fn_accepts_kwarg(fn: Any, kwarg: str) -> bool:
    with contextlib.suppress(TypeError, ValueError):
        sig = inspect.signature(fn)
        if kwarg in sig.parameters:
            return True
        return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    return False


_WORKTREE_HOME_PREFIXES = (
    "/.gemini/antigravity-cli/worktrees/",
    "/.gemini/antigravity/worktrees/",
)


def _is_dynamic_state_path(path_str: str) -> bool:
    norm = str(path_str or "").replace("\\", "/").strip()
    if not norm:
        return True
    base = os.path.basename(norm).lower()
    if base in SKIP_DYNAMIC_STATE_FILES or base.endswith((".jsonl", ".log", ".lock")):
        return True
    padded = "/" + norm.lstrip("/")
    for wt_pfx in _WORKTREE_HOME_PREFIXES:
        if wt_pfx in padded:
            padded = "/" + padded.split(wt_pfx, 1)[1].lstrip("/")
            break
    return any(seg in padded for seg in SKIP_DYNAMIC_STATE_SEGS)


def _bound_digest_history(dhist: Dict[str, Any], max_entries: int = DIGEST_HISTORY_MAX_ENTRIES) -> None:
    if len(dhist) <= max_entries:
        return
    ranked = sorted(
        dhist.items(),
        key=lambda kv: max(
            float(_opt_float(kv[1].get("last_dispatched_at")) or 0.0) if isinstance(kv[1], Mapping) else 0.0,
            float(_opt_float(kv[1].get("first_seen_at")) or 0.0) if isinstance(kv[1], Mapping) else 0.0,
        ),
    )
    for old_k, _ in ranked[: len(dhist) - max_entries]:
        dhist.pop(old_k, None)


def _prune_hot_reads(hot_reads: Mapping[str, Any], eff_now: float) -> Dict[str, Any]:
    max_age_s = RECENT_SESSION_MAX_AGE_S * 4.0
    out: Dict[str, Any] = {}
    for raw_k, raw_v in hot_reads.items():
        key = str(raw_k or "").strip()
        if not key or _is_dynamic_state_path(key):
            continue
        ent = dict(raw_v) if isinstance(raw_v, Mapping) else {"count": _opt_int(raw_v) or 0}
        lsa = _opt_float(ent.get("last_seen_at"))
        if lsa is not None and (eff_now - lsa) > max_age_s:
            continue
        out[key] = ent
    return out


def _rank_diff_file(rel_path: str) -> Tuple[int, str]:
    norm = rel_path.replace("\\", "/").strip().lower()
    ext = os.path.splitext(norm)[1]
    if _SENSITIVE_TEST_RE.search(norm):
        return (1, norm)
    if ext in _DOC_EXTS or os.path.basename(norm).startswith(("readme", "changelog", "license")):
        return (3, norm)
    if ext in _SRC_PRIORITY_EXTS:
        return (0, norm)
    if ext in _CFG_EXTS:
        return (2, norm)
    return (2, norm)


def _git_bounded_stdout(cwd: str, args: Sequence[str], max_bytes: int = MAX_DIFF_BYTES, timeout_s: float = 2.0) -> str:
    proc = _run_git(cwd, args, timeout=timeout_s)
    if proc.returncode != 0 or not proc.stdout:
        return ""
    return trim_text_at_line_boundary(proc.stdout, max_bytes, marker="\n... [diff truncated at 32KiB] ...")


def _produce_worktree_audits(
    state: Dict[str, Any],
    eff_now: float,
    *,
    bridge_root: Optional[Path] = None,
    dry_run: bool = False,
    worktrees: Optional[Sequence[str]] = None,
) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    wt_hashes = state.get("worktree_hashes") if isinstance(state.get("worktree_hashes"), dict) else {}
    san = _try_mod("sanitizer")
    wt_list = list(worktrees) if worktrees is not None else _discover_active_worktrees(eff_now)

    for wt_real in wt_list:
        prev = wt_hashes.get(wt_real) if isinstance(wt_hashes.get(wt_real), Mapping) else {}
        prev_ts = _opt_float(prev.get("ts"))
        if prev_ts is not None and 0.0 <= (eff_now - prev_ts) < WORKTREE_COOLDOWN_S:
            continue

        diff_cmd_base = ["diff", "HEAD"]
        r_num = _run_git(wt_real, ["diff", "HEAD", "--numstat"], timeout=1.5)
        if r_num.returncode != 0:
            diff_cmd_base = ["diff"]
            r_num = _run_git(wt_real, ["diff", "--numstat"], timeout=1.5)

        changed, raw_files = _parse_numstat_entries(r_num.stdout if r_num.returncode == 0 else "")
        is_post_commit = False
        head_sha = ""
        use_show = False

        if changed < WORKTREE_DIFF_MIN_LINES:
            r_show = _run_git(wt_real, ["show", "-s", "--format=%H %ct", "HEAD"], timeout=1.0)
            if r_show.returncode != 0 or not r_show.stdout.strip():
                continue
            parts = r_show.stdout.strip().split()
            head_sha = parts[0].strip() if parts else ""
            commit_ts = _opt_float(parts[1]) if len(parts) >= 2 else None
            if not head_sha or commit_ts is None or (eff_now - commit_ts) > RECENT_COMMIT_MAX_AGE_S or (eff_now - commit_ts) < -60.0:
                continue
            r_pc = _run_git(wt_real, ["diff", "HEAD~1", "HEAD", "--numstat"], timeout=1.5)
            if r_pc.returncode != 0:
                use_show = True
                r_pc = _run_git(wt_real, ["show", "--numstat", "--format=", "HEAD"], timeout=1.5)
            if r_pc.returncode != 0:
                continue
            changed, raw_files = _parse_numstat_entries(r_pc.stdout)
            if changed < WORKTREE_DIFF_MIN_LINES:
                continue
            is_post_commit = True

        ranked = sorted((f for f in raw_files if not _is_secret_rel_path(f)), key=_rank_diff_file)
        existing_ranked: List[str] = []
        for rel in ranked:
            with contextlib.suppress(OSError, ValueError):
                fp = resolve_path_safe(Path(wt_real) / rel, (wt_real,))
                if fp.is_file():
                    existing_ranked.append(rel)
        scoped = (existing_ranked or ranked)[:12]
        if not scoped:
            continue

        if is_post_commit:
            dcmd = ["show", "--format=", "HEAD", "--", *scoped] if use_show else ["diff", "HEAD~1", "HEAD", "--", *scoped]
            diff_txt = _git_bounded_stdout(wt_real, dcmd, max_bytes=MAX_STAGED_DIFF_BYTES, timeout_s=2.0)
            diff_sha = head_sha
        else:
            dcmd = [*diff_cmd_base, "--", *scoped]
            diff_txt = _git_bounded_stdout(wt_real, dcmd, max_bytes=MAX_STAGED_DIFF_BYTES, timeout_s=2.0)
            diff_sha = hashlib.sha256(f"{r_num.stdout}\n{diff_txt}".encode("utf-8", errors="ignore")).hexdigest()

        if not diff_txt.strip():
            continue
        if prev.get("sha") == diff_sha or diff_sha in (prev.get("seen_shas") or ()):
            continue

        safe_diff = san.redact_text(diff_txt)[0] if (san is not None and hasattr(san, "redact_text")) else diff_txt
        safe_diff_bytes = len(safe_diff.encode("utf-8", errors="ignore"))
        staged_note = ""
        if safe_diff_bytes > MAX_INLINE_DIFF_BYTES:
            slug = _safe_slug(Path(wt_real).name, "repo")
            staged_name = f"{slug}_{diff_sha[:12]}.diff"
            if bridge_root is not None and not dry_run:
                staged_dir = _state_dir(bridge_root) / "staged_diffs"
                _ensure_secure_dir(staged_dir)
                _atomic_write_text(
                    staged_dir / staged_name,
                    safe_diff,
                    mode=0o600,
                    dir_mode=0o700,
                    fsync=False,
                )
                _prune_archive_dir(staged_dir, STAGED_DIFF_MAX_FILES, ext=".diff")
            inline_diff = trim_text_at_line_boundary(
                safe_diff,
                MAX_INLINE_DIFF_BYTES,
                marker="\n... [inline diff truncated at 10KiB] ...",
            )
            staged_note = f"Staged full diff ({safe_diff_bytes}B): staged_diffs/{staged_name}\n"
        else:
            inline_diff = safe_diff

        common_dir = resolve_git_common_dir(wt_real) or ""
        label = f"commit {head_sha[:12]}" if is_post_commit else "uncommitted diff"
        prompt = (
            f"Blind-audit {label} ({changed} changed lines) for correctness regressions, "
            f"edge cases, concurrency hazards, and missing tests.\n"
            f"Ranked files: {', '.join(scoped[:8])}\n"
            f"{staged_note}\n"
            f"```diff\n{inline_diff}\n```"
        )
        if len(prompt) > MAX_AUDIT_PROMPT_CHARS:
            prompt = trim_text_at_line_boundary(
                prompt,
                MAX_AUDIT_PROMPT_CHARS,
                marker="\n... [prompt truncated] ...\n```",
            )
        items.append(
            {
                "priority": 1,
                "kind": "audit",
                "dedupe_key": f"audit:{wt_real}:{diff_sha}",
                "worktree": wt_real,
                "git_common_dir": common_dir,
                "diff_sha": diff_sha,
                "files": existing_ranked[:8],
                "is_post_commit": is_post_commit,
                "pass_diff": not is_post_commit,
                "prompt": prompt,
                "title": f"Sidecar Blind-Audit: {Path(wt_real).name}",
                "created_at_ts": eff_now,
            }
        )
    return items


def _unquote_tool_path(raw: Any) -> str:
    s = str(raw or "").strip()
    for _ in range(2):
        if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
            with contextlib.suppress(ValueError):
                parsed = json.loads(s)
                if isinstance(parsed, str):
                    s = parsed.strip()
                    continue
            s = s[1:-1].strip()
        else:
            break
    return s


def _has_failing_cmd_marker(text: str) -> bool:
    if not text:
        return False
    if "[FAIL (exit " in text or "Traceback (most recent call last)" in text:
        return True
    for m in _CMD_EXIT_RE.finditer(text):
        with contextlib.suppress(ValueError):
            if int(m.group(1)) != 0:
                return True
    return False


def _read_step_output(conv_dir: Path, step_index: Any) -> str:
    idx = _opt_int(step_index)
    if idx is None or idx < 0:
        return ""
    steps_root = conv_dir / ".system_generated" / "steps"
    cand = steps_root / str(idx) / "output.txt"
    with contextlib.suppress(OSError, ValueError):
        safe_cand = resolve_path_safe(cand, (steps_root,))
        if safe_cand.is_file():
            with open(safe_cand, "rb") as fh:
                return fh.read(MAX_STEP_OUTPUT_BYTES).decode("utf-8", errors="replace")
    return ""


def _record_bounded_ts(ts_map: Dict[str, Any], key: str, ts_val: float, max_entries: int = 256) -> None:
    if not key:
        return
    ts_map[key] = ts_val
    if len(ts_map) > max_entries:
        oldest = sorted(ts_map.items(), key=lambda kv: float(kv[1] or 0.0))[: len(ts_map) - max_entries]
        for ok_k, _ in oldest:
            ts_map.pop(ok_k, None)


def _web_log_cooldown_ok(web_conv_ts: Mapping[str, Any], conv_id: str, eff_now: float) -> bool:
    if not conv_id:
        return True
    last_ts = _opt_float(web_conv_ts.get(conv_id))
    if last_ts is None:
        return True
    delta = eff_now - last_ts
    return delta >= WEB_LOG_CONV_COOLDOWN_S or delta < 0.0


def _archive_offline_log(
    b_root: Optional[Path],
    state: Dict[str, Any],
    *,
    conv_id: str,
    osha: str,
    summary: str,
    framework: str,
    orig_chars: int,
    comp_chars: int,
    eff_now: float,
    dry_run: bool,
) -> str:
    slug = _safe_slug(conv_id[:16] if conv_id else "worker", "worker", 16)
    rec_id = f"{slug}_{osha[:12]}"
    if dry_run or b_root is None:
        return rec_id

    ldir = _state_dir(b_root) / "logs"
    _ensure_secure_dir(ldir)
    md_path = ldir / f"{rec_id}.md"
    md_body = (
        "# Offline Compacted Log Summary\n\n"
        f"- Framework: {framework}\n"
        f"- Conversation: {conv_id}\n"
        f"- Original chars: {orig_chars}\n"
        f"- Compacted chars: {comp_chars}\n\n"
        f"```text\n{summary}\n```\n"
    )
    _atomic_write_text(md_path, md_body, mode=0o600, dir_mode=0o700, fsync=False)
    _atomic_write_json(
        ldir / f"{rec_id}.meta.json",
        {
            "id": rec_id,
            "job_id": "offline-compact",
            "conv_id": conv_id,
            "output_sha": osha,
            "result_path": str(md_path),
            "summary": trim_text_at_line_boundary(summary, 800).rstrip(),
            "framework": framework,
            "compacted_offline": True,
            "created_at": _utc_now_iso(),
            "created_at_ts": eff_now,
        },
        mode=0o600,
        dir_mode=0o700,
        fsync=False,
    )
    _prune_archive_dir(ldir, ARCHIVE_MAX_ENTRIES)
    lh_map = state.setdefault("log_hashes", {})
    _record_bounded_ts(lh_map, osha, eff_now, max_entries=256)
    counts = state.setdefault("counts", {})
    counts["p1_log_offline"] = int(counts.get("p1_log_offline") or 0) + 1
    return rec_id


def _load_session_cwds(
    eff_now: float,
) -> Tuple[Dict[str, str], Dict[str, str], List[Tuple[str, str]], List[str]]:
    """Index active session CWDs (last_git_cwd/last_cwd) for canonical relative path resolution."""
    by_conv: Dict[str, str] = {}
    by_hash: Dict[str, str] = {}
    by_fname: List[Tuple[str, str]] = []
    ordered_cwds: List[str] = []
    seen_cwds: Set[str] = set()
    sdir = _sessions_dir()
    if not sdir.is_dir():
        return by_conv, by_hash, by_fname, ordered_cwds
    entries: List[Tuple[float, str, Path]] = []
    with contextlib.suppress(OSError), os.scandir(sdir) as it:
        for ent in it:
            if not (ent.name.endswith(".json") and not ent.name.startswith(".")):
                continue
            with contextlib.suppress(OSError):
                st = ent.stat()
                if (eff_now - st.st_mtime) <= RECENT_SESSION_MAX_AGE_S:
                    entries.append((st.st_mtime, ent.name, Path(ent.path)))
    entries.sort(key=lambda item: item[0], reverse=True)
    for _, fname, spath in entries:
        data = _read_json_dict(spath)
        if not data:
            continue
        cwd_cand = str(data.get("last_git_cwd") or data.get("last_cwd") or "").strip()
        if not cwd_cand or not os.path.isdir(cwd_cand):
            continue
        if cwd_cand not in seen_cwds:
            seen_cwds.add(cwd_cand)
            ordered_cwds.append(cwd_cand)
        by_fname.append((fname, cwd_cand))
        for ck in ("conversation_id", "conversationId", "conv_id", "agy_session_id", "session_id", "root_conversation_id"):
            cid_val = str(data.get(ck) or "").strip()
            if cid_val and cid_val not in by_conv:
                by_conv[cid_val] = cwd_cand
        for hk in ("session_hash", "last_stop_audit_session_hash", "last_log_compress_session_hash", "last_bg_job_session_hash"):
            h_val = str(data.get(hk) or "").strip()
            if h_val and h_val not in by_hash:
                by_hash[h_val] = cwd_cand
    return by_conv, by_hash, by_fname, ordered_cwds


def _resolve_conv_base_cwd(
    conv_id: str,
    prev_entry: Mapping[str, Any],
    records: Sequence[Mapping[str, Any]],
    sess_cwds: Tuple[Dict[str, str], Dict[str, str], List[Tuple[str, str]], List[str]],
) -> str:
    by_conv, by_hash, by_fname, ordered_cwds = sess_cwds
    if conv_id in by_conv:
        return by_conv[conv_id]
    cid_hash = hashlib.sha256(conv_id.encode("utf-8")).hexdigest()[:16]
    if cid_hash in by_hash:
        return by_hash[cid_hash]
    cid_slug = re.sub(r"[^A-Za-z0-9_-]+", "_", conv_id).strip("_")[:32]
    for fname, cwd_cand in by_fname:
        stem = os.path.splitext(fname)[0]
        if stem == conv_id or (cid_slug and (f"_{cid_slug}_" in fname or fname.startswith(f"{cid_slug}_"))):
            return cwd_cand
    for rec in records:
        for rk in ("last_git_cwd", "last_cwd", "git_cwd", "cwd", "worktree"):
            cand = str(rec.get(rk) or "").strip()
            if cand and os.path.isdir(cand):
                return cand
    prev_cwd = str(prev_entry.get("base_cwd") or "").strip()
    if prev_cwd and os.path.isdir(prev_cwd):
        return prev_cwd
    if len(ordered_cwds) == 1:
        return ordered_cwds[0]
    return ""


def _resolve_read_path(clean_p: str, base_cwd: str, ordered_cwds: Sequence[str]) -> str:
    cand = clean_p
    if cand.startswith("~/"):
        cand = os.path.expanduser(cand)
    if os.path.isabs(cand):
        return os.path.normpath(cand)
    if base_cwd:
        return os.path.normpath(os.path.join(base_cwd, cand))
    if len(ordered_cwds) > 1:
        matches: List[str] = []
        for cwd_cand in ordered_cwds:
            joined = os.path.normpath(os.path.join(cwd_cand, cand))
            if os.path.isfile(joined):
                matches.append(joined)
        if len(matches) == 1:
            return matches[0]
    return ""


def _record_event_ts(rec: Mapping[str, Any], fst_mtime: float, eff_now: float) -> float:
    for tk in ("ts", "created_at", "timestamp", "ts_utc"):
        raw_t = rec.get(tk)
        if raw_t is None:
            continue
        num_t = _opt_float(raw_t)
        if num_t is not None:
            return min(eff_now, num_t)
        iso_t = _parse_iso_epoch(raw_t)
        if iso_t is not None:
            return min(eff_now, iso_t)
    return min(eff_now, float(fst_mtime))


def _scan_transcripts(
    state: Dict[str, Any],
    eff_now: float,
    *,
    dry_run: bool = False,
    bridge_root: Optional[Path] = None,
    gov: Optional[Mapping[str, Any]] = None,
    offline_out: Optional[List[str]] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    hot_reads = state.get("hot_reads") if isinstance(state.get("hot_reads"), dict) else {}
    new_hot_reads = _prune_hot_reads(hot_reads, eff_now)
    bdir = _brain_dir()
    if not bdir.is_dir():
        if not dry_run:
            state["hot_reads"] = new_hot_reads
        return [], new_hot_reads
    cands: List[Tuple[float, str, Path, os.stat_result]] = []
    with contextlib.suppress(OSError), os.scandir(bdir) as it:
        for ent in it:
            if not ent.is_dir(follow_symlinks=False):
                continue
            tpath = Path(ent.path) / ".system_generated" / "logs" / "transcript.jsonl"
            with contextlib.suppress(OSError):
                st = os.stat(tpath)
                if (eff_now - st.st_mtime) <= RECENT_SESSION_MAX_AGE_S:
                    cands.append((st.st_mtime, ent.name, tpath, st))
    cands.sort(key=lambda item: item[0], reverse=True)
    cands = cands[:MAX_TRANSCRIPTS_SCAN]

    offsets = state.get("transcript_offsets") if isinstance(state.get("transcript_offsets"), dict) else {}
    log_hashes = state.get("log_hashes") if isinstance(state.get("log_hashes"), dict) else {}
    san = _try_mod("sanitizer")

    new_offsets: Dict[str, Any] = dict(offsets)
    log_items: List[Dict[str, Any]] = []
    seen_log_shas: set = set(log_hashes.keys())
    sess_cwds = _load_session_cwds(eff_now)
    ordered_cwds = sess_cwds[3]

    for _, conv_id, tpath, fst in cands:
        conv_dir = tpath.parent.parent.parent
        prev = new_offsets.get(conv_id) if isinstance(new_offsets.get(conv_id), Mapping) else {}
        prev_ino = _opt_int(prev.get("inode"))
        prev_off = _opt_int(prev.get("offset")) or 0
        if prev_ino == int(fst.st_ino) and fst.st_size >= prev_off:
            start_off = prev_off
            has_swarm_tool = bool(prev.get("has_swarm_tool", False))
            has_worker_hdr = bool(prev.get("has_worker_hdr", False))
        else:
            start_off = 0
            has_swarm_tool = False
            has_worker_hdr = False

        if fst.st_size <= start_off:
            new_offsets[conv_id] = {
                "inode": int(fst.st_ino),
                "offset": int(start_off),
                "has_swarm_tool": has_swarm_tool,
                "has_worker_hdr": has_worker_hdr,
                "base_cwd": str(prev.get("base_cwd") or ""),
                "updated_at": eff_now,
            }
            continue

        chunk = b""
        with contextlib.suppress(OSError), open(tpath, "rb") as fh:
            fh.seek(start_off)
            chunk = fh.read(MAX_TRANSCRIPT_READ_BYTES)
        if not chunk:
            continue
        last_nl = chunk.rfind(b"\n")
        if last_nl >= 0:
            consumed = last_nl + 1
            raw_slice = chunk[:consumed]
        elif len(chunk) >= MAX_TRANSCRIPT_READ_BYTES:
            consumed = len(chunk)
            raw_slice = chunk
        else:
            consumed = 0
            raw_slice = b""

        new_off = start_off + consumed
        records: List[Dict[str, Any]] = []
        for ln in raw_slice.decode("utf-8", errors="replace").splitlines():
            s_ln = ln.strip()
            if not s_ln:
                continue
            with contextlib.suppress(ValueError):
                obj = json.loads(s_ln)
                if isinstance(obj, dict):
                    records.append(obj)

        base_cwd = _resolve_conv_base_cwd(conv_id, prev, records, sess_cwds)
        pending_logs: List[Tuple[str, str]] = []
        for rec in records:
            rtype = str(rec.get("type") or "")
            content = str(rec.get("content") or "")
            if "<swarm_worker>" in content or "one agent in a swarm" in content or "Your assignment (recorded on the board" in content:
                has_worker_hdr = True

            if rtype == "PLANNER_RESPONSE" and isinstance(rec.get("tool_calls"), list):
                event_ts = _record_event_ts(rec, float(fst.st_mtime), eff_now)
                for tc in rec["tool_calls"]:
                    if not isinstance(tc, Mapping):
                        continue
                    tname = str(tc.get("name") or "")
                    if tname == "swarm":
                        has_swarm_tool = True
                    elif tname in READ_TOOLS:
                        args = tc.get("args") if isinstance(tc.get("args"), Mapping) else {}
                        raw_paths: List[Any] = []
                        for pk in ("Path", "path", "AbsolutePath", "file_path", "file"):
                            if pk in args and args.get(pk):
                                raw_paths.append(args.get(pk))
                                break
                        reqs = args.get("requests")
                        if isinstance(reqs, list):
                            for req in reqs:
                                if isinstance(req, Mapping):
                                    rp = req.get("path") if "path" in req else req.get("Path")
                                    if rp:
                                        raw_paths.append(rp)
                        for raw_p in raw_paths:
                            clean_p = _unquote_tool_path(raw_p)
                            if not clean_p or _is_dynamic_state_path(clean_p):
                                continue
                            norm_p = _resolve_read_path(clean_p, base_cwd, ordered_cwds)
                            if norm_p and not _is_dynamic_state_path(norm_p):
                                ent_hr = new_hot_reads.get(norm_p) if isinstance(new_hot_reads.get(norm_p), dict) else {"count": 0}
                                ent_hr["count"] = int(ent_hr.get("count") or 0) + 1
                                prev_seen = _opt_float(ent_hr.get("last_seen_at"))
                                ent_hr["last_seen_at"] = max(prev_seen, event_ts) if prev_seen is not None else event_ts
                                ent_hr["conv_id"] = conv_id
                                new_hot_reads[norm_p] = ent_hr

            step_out = ""
            if rec.get("truncated_fields") or rec.get("step_index") is not None:
                step_out = _read_step_output(conv_dir, rec.get("step_index"))
            log_text = step_out if step_out else content
            if (_has_failing_cmd_marker(content) or _has_failing_cmd_marker(step_out)) and len(log_text.encode("utf-8", errors="replace")) > LOG_COMPRESS_MIN_BYTES:
                pending_logs.append((log_text, conv_id))

        is_coordinator = has_swarm_tool and not has_worker_hdr
        web_conv_ts = state.get("web_log_conv_ts") if isinstance(state.get("web_log_conv_ts"), Mapping) else {}
        queued_web_cids: set = {
            str(it.get("conv_id") or "")
            for it in (state.get("queue") or ())
            if isinstance(it, Mapping) and it.get("kind") == "log" and not it.get("prefer_local")
        }
        if not is_coordinator:
            for log_text, cid in pending_logs:
                osha = hashlib.sha256(log_text.encode("utf-8", errors="replace")).hexdigest()
                if osha in seen_log_shas:
                    continue
                seen_log_shas.add(osha)
                safe_log = san.redact_text(log_text)[0] if (san is not None and hasattr(san, "redact_text")) else log_text
                comp = log_compactor.compact_command_output(safe_log, exit_code=1, max_chars=LOG_COMPACT_MAX_CHARS)
                comp_summary = str(comp.get("summary") or "")
                comp_chars = int(comp.get("compacted_chars") or len(comp_summary))
                comp_fw = str(comp.get("framework") or "generic")
                orig_chars = int(comp.get("original_chars") or len(safe_log))

                route_local = LOG_OFFLINE_MAX_CHARS < comp_chars <= LOG_LOCAL_MAX_CHARS
                route_web = comp_chars > LOG_LOCAL_MAX_CHARS
                local_ok = True if gov is None else bool(gov.get("local_allowed"))
                web_ok = True if gov is None else bool(gov.get("web_allowed"))

                if route_local and local_ok:
                    log_items.append(
                        {
                            "priority": 1,
                            "kind": "log",
                            "dedupe_key": f"log:{osha}",
                            "conv_id": cid,
                            "output_sha": osha,
                            "log_chars": comp_chars,
                            "framework": comp_fw,
                            "prefer_local": True,
                            "local_only": True,
                            "prompt": (
                                f"Compress this failing {comp_fw} command log ({comp_chars} chars, compacted from {orig_chars}) "
                                f"into root cause, failing file/line symbols, and minimal fix hypothesis.\n\n"
                                f"```text\n{comp_summary}\n```"
                            ),
                            "title": f"Sidecar Log Compress: {cid[:12]}",
                            "created_at_ts": eff_now,
                        }
                    )
                elif route_web and web_ok and cid not in queued_web_cids and _web_log_cooldown_ok(web_conv_ts, cid, eff_now):
                    queued_web_cids.add(cid)
                    web_excerpt = (
                        trim_text_at_line_boundary(comp_summary, 10000)
                        if len(comp_summary) > 10000
                        else comp_summary
                    )
                    log_items.append(
                        {
                            "priority": 1,
                            "kind": "log",
                            "dedupe_key": f"log:{osha}",
                            "conv_id": cid,
                            "output_sha": osha,
                            "log_chars": len(web_excerpt),
                            "framework": comp_fw,
                            "prefer_local": False,
                            "local_only": False,
                            "prompt": (
                                f"Compress this massive failing {comp_fw} log ({len(web_excerpt)} chars, compacted from {orig_chars}) "
                                f"into root cause, failing file/line symbols, and minimal fix hypothesis.\n\n"
                                f"```text\n{web_excerpt}\n```"
                            ),
                            "title": f"Sidecar Log Compress: {cid[:12]}",
                            "created_at_ts": eff_now,
                        }
                    )
                else:
                    rec_id = _archive_offline_log(
                        bridge_root,
                        state,
                        conv_id=cid,
                        osha=osha,
                        summary=comp_summary,
                        framework=comp_fw,
                        orig_chars=orig_chars,
                        comp_chars=comp_chars,
                        eff_now=eff_now,
                        dry_run=dry_run,
                    )
                    if offline_out is not None:
                        offline_out.append(rec_id)

        new_offsets[conv_id] = {
            "inode": int(fst.st_ino),
            "offset": int(new_off),
            "has_swarm_tool": has_swarm_tool,
            "has_worker_hdr": has_worker_hdr,
            "base_cwd": base_cwd,
            "updated_at": eff_now,
        }

    if not dry_run:
        if len(new_offsets) > 128:
            sorted_o = sorted(new_offsets.items(), key=lambda kv: float((kv[1] or {}).get("updated_at") or 0.0), reverse=True)[:128]
            state["transcript_offsets"] = dict(sorted_o)
        else:
            state["transcript_offsets"] = new_offsets
        if len(new_hot_reads) > 256:
            sorted_h = sorted(new_hot_reads.items(), key=lambda kv: (int((kv[1] or {}).get("count") or 0), float((kv[1] or {}).get("last_seen_at") or 0.0)), reverse=True)[:256]
            state["hot_reads"] = dict(sorted_h)
        else:
            state["hot_reads"] = new_hot_reads

    return log_items, new_hot_reads


def _find_git_root_for_file(file_path: Path) -> Optional[Path]:
    cur = file_path.parent
    for _ in range(12):
        if (cur / ".git").exists():
            return cur
        if cur.parent == cur:
            break
        cur = cur.parent
    return None


def _digest_cooldown_active(dhist: Mapping[str, Any], norm_key: str, eff_now: float) -> bool:
    prev_d = dhist.get(norm_key)
    if not isinstance(prev_d, Mapping):
        return False
    last_disp = _opt_float(prev_d.get("last_dispatched_at"))
    last_sha = str(prev_d.get("last_sha") or "")
    return bool(
        last_disp is not None
        and (last_disp > 0.0 or last_sha)
        and 0.0 <= (eff_now - last_disp) < DIGEST_FILE_COOLDOWN_S
    )


def _stale_digest_reason(item: Mapping[str, Any]) -> Optional[str]:
    if str(item.get("kind") or "") != "digest":
        return None
    fp = str(item.get("full_path") or "").strip()
    want_sha = str(item.get("file_sha256") or "").strip().lower()
    if not fp or not want_sha:
        return None
    cur_sha = ""
    with contextlib.suppress(OSError):
        cur_sha = hashlib.sha256(Path(fp).read_bytes()).hexdigest().lower()
    if not cur_sha:
        return "missing_digest_file"
    if cur_sha != want_sha:
        return "stale_digest_sha"
    return None


def _eval_digest_candidate(
    b_root: Path,
    raw_path: str,
    eff_now: float,
    dhist: Dict[str, Any],
    *,
    min_lines: int,
    debounce_s: float,
    proj_override: Optional[str] = None,
    rel_override: Optional[str] = None,
    root_cid: str = "swarm_sidecar",
    extra_val: int = 0,
) -> Optional[Tuple[int, int, str, str, str, str, str]]:
    if _is_dynamic_state_path(raw_path):
        return None
    p = Path(raw_path)
    base_l = p.name.lower()
    if base_l in _SKIP_LOCK_FILES or base_l.endswith(".lock"):
        return None
    if not p.is_file() or p.suffix.lower() not in _CODE_EXTS:
        return None
    with contextlib.suppress(OSError):
        real_p = Path(os.path.realpath(str(p)))
        norm_key = real_p.as_posix()
        norm_l = "/" + norm_key.lstrip("/").lower()
        if _is_dynamic_state_path(norm_key) or any(seg in norm_l for seg in _SKIP_DIGEST_DIR_SEGS):
            return None
        if _digest_cooldown_active(dhist, norm_key, eff_now):
            return None
        st_res = real_p.stat()
        sz = int(st_res.st_size)
        if sz <= 0 or sz > HOT_FILE_MAX_BYTES:
            return None
        raw_bytes = real_p.read_bytes()
        if b"\x00" in raw_bytes[:8192]:
            return None
        lc = raw_bytes.count(b"\n") + (0 if raw_bytes.endswith(b"\n") else 1)
        if lc <= min_lines:
            return None
        if proj_override and rel_override:
            proj = proj_override
            rel = rel_override.replace("\\", "/").lstrip("/")
        else:
            g_root = _find_git_root_for_file(real_p)
            if g_root is not None:
                proj = os.path.realpath(str(g_root))
                rel = real_p.relative_to(Path(proj)).as_posix()
            else:
                rel = real_p.name
                proj = str(real_p.parent)
        rel_l = "/" + rel.lstrip("/").lower()
        if _is_secret_rel_path(rel) or _is_dynamic_state_path(rel) or any(seg in rel_l for seg in _SKIP_DIGEST_DIR_SEGS):
            return None
        fsha = hashlib.sha256(raw_bytes).hexdigest()
        prev_d = dhist.get(norm_key) if isinstance(dhist.get(norm_key), Mapping) else {}
        last_disp = _opt_float(prev_d.get("last_dispatched_at"))
        last_sha = str(prev_d.get("last_sha") or "")
        first_sha = str(prev_d.get("first_seen_sha") or "")
        first_at = _opt_float(prev_d.get("first_seen_at"))
        mtime_age = eff_now - float(st_res.st_mtime)
        if first_sha != fsha or first_at is None:
            dhist[norm_key] = {
                "last_dispatched_at": float(last_disp) if last_disp is not None else 0.0,
                "last_sha": last_sha,
                "first_seen_sha": fsha,
                "first_seen_at": eff_now,
            }
            if mtime_age < debounce_s:
                return None
        elif (eff_now - first_at) < debounce_s and mtime_age < debounce_s:
            return None
        import pool_router
        if pool_router.read_file_digest(pool_router.compute_digest_key({rel: fsha}), root=b_root,
                                        file_sha256=fsha, workspace_hash=digest_workspace_hash(proj)):
            return None
        char_len = (
            len(raw_bytes.decode("utf-8", errors="replace"))
            if sz <= LOCAL_DIGEST_MAX_CHARS * 4
            else sz
        )
        return (extra_val, char_len, norm_key, rel, proj, fsha, root_cid)
    return None


def _collect_dirty_and_recent_rel_paths(wt_real: str) -> List[Tuple[str, int]]:
    """Return deduplicated (rel_path, is_dirty_flag) from active git status --porcelain only."""
    found: Dict[str, int] = {}
    st_proc = _run_git(wt_real, ["status", "--porcelain", "-uall"], timeout=1.5)
    if st_proc.returncode == 0 and st_proc.stdout:
        for raw_ln in st_proc.stdout.splitlines():
            ln = raw_ln.rstrip("\r\n")
            if len(ln) <= 3:
                continue
            xy = ln[:2]
            if "D" in xy and "R" not in xy:
                continue
            body = ln[3:].strip()
            if " -> " in body:
                body = body.split(" -> ", 1)[1].strip()
            rel = _unquote_tool_path(body).replace("\\", "/").lstrip("/")
            if rel:
                found[rel] = 1
    return list(found.items())


def _produce_dirty_file_digests(
    b_root: Path,
    eff_now: float,
    *,
    digest_history: Optional[Dict[str, Any]] = None,
    worktrees: Optional[Sequence[str]] = None,
    dry_run: bool = False,
) -> List[Dict[str, Any]]:
    """P1.5 pre-digest producer for active dirty/untracked >250L files before first read."""
    dhist: Dict[str, Any] = (
        dict(digest_history) if dry_run else digest_history
    ) if isinstance(digest_history, dict) else {}
    wt_list = list(worktrees) if worktrees is not None else _discover_active_worktrees(eff_now)
    cands: List[Tuple[float, Tuple[int, int, str, str, str, str, str]]] = []
    seen_real: set = set()
    for wt_real in wt_list:
        repo_cands: List[Tuple[float, Tuple[int, int, str, str, str, str, str]]] = []
        for rel_p, is_dirty in _collect_dirty_and_recent_rel_paths(wt_real):
            if _is_secret_rel_path(rel_p) or _is_dynamic_state_path(rel_p):
                continue
            try:
                safe_p = resolve_path_safe(Path(wt_real) / rel_p, (wt_real,))
            except (OSError, ValueError):
                continue
            cand = _eval_digest_candidate(
                b_root,
                str(safe_p),
                eff_now,
                dhist,
                min_lines=DIRTY_FILE_MIN_LINES,
                debounce_s=DIRTY_DIGEST_HASH_DEBOUNCE_S,
                proj_override=wt_real,
                rel_override=rel_p,
                root_cid="swarm_sidecar_p15",
                extra_val=is_dirty,
            )
            if cand is not None and cand[2] not in seen_real:
                mtime = 0.0
                with contextlib.suppress(OSError):
                    mtime = float(os.stat(cand[2]).st_mtime)
                repo_cands.append((mtime, cand))
        repo_cands.sort(key=lambda item: (item[0], item[1][1]), reverse=True)
        for mtime, cand in repo_cands[:DIRTY_FILES_PER_REPO_CAP]:
            if cand[2] not in seen_real:
                seen_real.add(cand[2])
                cands.append((mtime, cand))

    if not dry_run and isinstance(digest_history, dict):
        _bound_digest_history(digest_history)

    local_cands = [
        c for _, c in sorted([it for it in cands if it[1][1] <= LOCAL_DIGEST_MAX_CHARS], key=lambda it: (it[0], it[1][0], it[1][1]), reverse=True)[:4]
    ]
    web_cands = [
        c for _, c in sorted([it for it in cands if it[1][1] > LOCAL_DIGEST_MAX_CHARS], key=lambda it: (it[0], it[1][0], it[1][1]), reverse=True)[:4]
    ]
    items: List[Dict[str, Any]] = []
    for _, sz, real_p, rel, proj, fsha, root_cid in [*local_cands, *web_cands]:
        prefer_local = sz <= LOCAL_DIGEST_MAX_CHARS
        items.append(
            {
                "priority": 1.5,
                "kind": "digest",
                "dirty_preread": True,
                "prefer_local": prefer_local,
                "local_only": False,
                "dedupe_key": f"digest:{proj}:{rel}:{fsha}",
                "workspace_hash": digest_workspace_hash(proj),
                "project": proj,
                "rel_path": rel,
                "full_path": real_p,
                "file_sha256": fsha,
                "root_cid": root_cid,
                "read_count": 0,
                "files": [rel],
                "prompt": "Produce a concise <=2.5KB structural file digest (public symbols + line spans, invariants, cross-module calls, traps).",
                "title": f"Sidecar Pre-Digest: {Path(rel).name}",
                "created_at_ts": eff_now,
            }
        )
    return items


def _produce_hot_digests(
    b_root: Path,
    hot_reads: Mapping[str, Any],
    eff_now: float,
    digest_history: Optional[Dict[str, Any]] = None,
    dry_run: bool = False,
) -> List[Dict[str, Any]]:
    dhist: Dict[str, Any] = (
        dict(digest_history) if dry_run else digest_history
    ) if isinstance(digest_history, dict) else {}
    cands: List[Tuple[int, int, str, str, str, str, str]] = []
    for raw_p, meta in hot_reads.items():
        raw_s = str(raw_p or "").strip()
        if not raw_s or not os.path.isabs(raw_s):
            continue
        cnt = int((meta.get("count") if isinstance(meta, Mapping) else meta) or 0)
        if cnt <= 0:
            continue
        ext = Path(raw_s).suffix.lower()
        if cnt >= HOT_FILE_MIN_READS:
            req_min_lines = HOT_FILE_MIN_LINES
        elif cnt == 1 and HOT_FILE_MIN_READS == 2:
            if ext not in _SRC_PRIORITY_EXTS:
                continue
            last_seen = _opt_float(meta.get("last_seen_at")) if isinstance(meta, Mapping) else None
            if last_seen is None:
                continue
            read_age = eff_now - last_seen
            if read_age > HOT_SINGLE_READ_RECENCY_S or read_age < -60.0:
                continue
            req_min_lines = HOT_SINGLE_READ_MIN_LINES - 1
        else:
            continue
        root_cid = str(meta.get("conv_id") or "swarm_sidecar") if isinstance(meta, Mapping) else "swarm_sidecar"
        cand = _eval_digest_candidate(
            b_root,
            raw_s,
            eff_now,
            dhist,
            min_lines=req_min_lines,
            debounce_s=DIGEST_HASH_DEBOUNCE_S,
            root_cid=root_cid,
            extra_val=cnt,
        )
        if cand is not None:
            cands.append(cand)

    if not dry_run and isinstance(digest_history, dict):
        _bound_digest_history(digest_history)

    cands.sort(key=lambda item: (item[0], item[1]), reverse=True)
    items: List[Dict[str, Any]] = []
    for cnt, _, real_p, rel, proj, fsha, root_cid in cands[:8]:
        items.append(
            {
                "priority": 2,
                "kind": "digest",
                "dedupe_key": f"digest:{proj}:{rel}:{fsha}",
                "workspace_hash": digest_workspace_hash(proj),
                "project": proj,
                "rel_path": rel,
                "full_path": real_p,
                "file_sha256": fsha,
                "root_cid": root_cid,
                "read_count": cnt,
                "files": [rel],
                "prompt": "Produce a concise <=2.5KB structural file digest (public symbols + line spans, invariants, cross-module calls, traps).",
                "title": f"Sidecar Digest: {Path(rel).name}",
                "created_at_ts": eff_now,
            }
        )
    return items


def _is_missing_audit_project(item: Mapping[str, Any]) -> bool:
    if str(item.get("kind") or "") != "audit":
        return False
    project = str(item.get("worktree") or item.get("project") or "").strip()
    return not project or not os.path.isdir(project)


def _dispatch_sidecar_job(
    b_root: Path,
    item: Mapping[str, Any],
    cfg: Mapping[str, Any],
    *,
    use_local: bool,
    web_channel: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Dispatch a single sidecar job with strict Zero Cold-Storm invariants."""
    os.environ.pop("AGY_BRIDGE_COLD", None)
    if _is_missing_audit_project(item):
        return {"dispatched": False, "dropped": True, "reason": "deleted_worktree"}
    stale_rsn = _stale_digest_reason(item)
    if stale_rsn:
        return {"dispatched": False, "dropped": True, "reason": stale_rsn}
    if item.get("kind") == "digest" and (item.get("read_range", "full") != "full"
            or "permission_scope" in item or "tenant_scope" in item):
        # Generic workers only support full-file reads. Scoped CLI requests
        # must pass through the local, re-authorizing canary consumer.
        return {"dispatched": False, "dropped": True, "reason": "requires_scoped_worker"}
    ap = _try_mod("autopilot")
    if ap is None or not hasattr(ap, "spawn_background_job"):
        return {"dispatched": False, "reason": "autopilot_unavailable"}

    kind = str(item.get("kind") or "")
    if kind == "audit":
        source, task_type = "swarm_sidecar_audit", "blind-audit"
    elif kind == "log":
        source, task_type = "swarm_sidecar_log", "research"
    else:
        source, task_type = "swarm_sidecar_digest", "digest"

    use_ego = (not use_local) and str(web_channel or "").strip().lower() == "ego-browser"
    if use_local:
        mode = "local-llm"
        model = str(cfg.get("local_llm_model") or "Qwen3.5-4B-RLVR-v3.2.2-Soup-Q4_K_M")
        thinking = "Low"
    else:
        mode = "ego-browser" if use_ego else "auto"
        model = "4 Hydrogen"
        thinking = "High"

    content_sha = str(
        item.get("artifact_content_sha256")
        or item.get("file_sha256")
        or item.get("diff_sha")
        or item.get("output_sha")
        or ""
    )
    spawn_kwargs: Dict[str, Any] = {
        "prompt": str(item.get("prompt") or ""),
        "title": str(item.get("title") or "Swarm Sidecar Task"),
        "task_type": task_type,
        "model": model,
        "thinking": thinking,
        "mode": mode,
        "project": item.get("worktree") or item.get("project"),
        "files": list(item.get("files") or ()) or None,
        "diff": bool(item.get("pass_diff", False)),
        "source": source,
        "bridge_root": str(b_root),
        "reuse_existing": not use_ego,
        "no_launch": not use_ego,
        "compact": True,
        "caller_kind": "swarm_sidecar",
    }
    if content_sha and _fn_accepts_kwarg(ap.spawn_background_job, "artifact_content_sha256"):
        spawn_kwargs["artifact_content_sha256"] = content_sha
    # offload_id is the trace key supported by the existing worker and collect event.
    for key, value in (("offload_id", item.get("trace_id") or item.get("offload_id")),
                       ("attempt_id", item.get("attempt_id"))):
        if _fn_accepts_kwarg(ap.spawn_background_job, key):
            spawn_kwargs[key] = value or uuid4_hex()
    if use_ego and "AGY_BRIDGE_NO_LAUNCH" in os.environ:
        saved_nl = os.environ.pop("AGY_BRIDGE_NO_LAUNCH", None)
        try:
            res = ap.spawn_background_job(**spawn_kwargs)
        finally:
            if saved_nl is not None:
                os.environ["AGY_BRIDGE_NO_LAUNCH"] = saved_nl
    else:
        res = ap.spawn_background_job(**spawn_kwargs)
    if not isinstance(res, Mapping):
        return None
    if res.get("skipped"):
        return None
    if res.get("dispatched") and not str(res.get("job_id") or "").strip():
        return None
    if not res.get("dispatched") and not res.get("dropped") and not str(res.get("reason") or "").strip():
        return None
    identity = _sidecar_identity(res, {} if res.get("deduplicated") else spawn_kwargs)
    return {**res, **identity}


def _merge_queue(
    existing_queue: Sequence[Mapping[str, Any]],
    new_items: Sequence[Mapping[str, Any]],
    active_jobs: Mapping[str, Any],
    eff_now: float,
) -> List[Dict[str, Any]]:
    active_dedupes = {
        str(v.get("dedupe_key"))
        for v in active_jobs.values()
        if isinstance(v, Mapping) and v.get("dedupe_key")
    }
    merged: List[Dict[str, Any]] = []
    seen: set = set()
    digest_idx_by_path: Dict[str, int] = {}
    for src in (existing_queue, new_items):
        for raw in src:
            if not isinstance(raw, Mapping):
                continue
            dk = str(raw.get("dedupe_key") or "")
            if not dk or dk in seen or dk in active_dedupes:
                continue
            cts = _opt_float(raw.get("created_at_ts")) or eff_now
            if (eff_now - cts) > QUEUE_TTL_S:
                continue
            if str(raw.get("kind") or "") == "digest":
                fp_norm = str(raw.get("full_path") or "").replace("\\", "/").strip()
                if fp_norm and fp_norm in digest_idx_by_path:
                    rep_idx = digest_idx_by_path[fp_norm]
                    old_it = merged[rep_idx]
                    old_sha = str(old_it.get("file_sha256") or "")
                    new_sha = str(raw.get("file_sha256") or "")
                    old_pr = float(old_it.get("priority") or 9.0)
                    new_pr = float(raw.get("priority") or 9.0)
                    if new_sha != old_sha or new_pr < old_pr:
                        seen.discard(str(old_it.get("dedupe_key") or ""))
                        seen.add(dk)
                        merged[rep_idx] = dict(raw)
                    continue
                if fp_norm:
                    digest_idx_by_path[fp_norm] = len(merged)
            seen.add(dk)
            merged.append(dict(raw))
    merged.sort(key=lambda it: (float(it.get("priority") or 9.0), float(it.get("created_at_ts") or 0.0)))
    return merged[:QUEUE_MAX_ENTRIES]


def _can_dispatch_item(
    item: Mapping[str, Any],
    gov: Mapping[str, Any],
    *,
    p1_inflight: int,
    p1_queued: int,
    web_log_conv_ts: Optional[Mapping[str, Any]] = None,
    digest_history: Optional[Mapping[str, Any]] = None,
    eff_now: Optional[float] = None,
    digest_hourly_count: int = 0,
) -> Tuple[bool, bool, str]:
    """Return (allowed, use_local, reason) for a queued sidecar item."""
    prio = float(item.get("priority") or 2.0)
    kind = str(item.get("kind") or "")
    if prio <= 1.0:
        if kind == "log" and bool(item.get("prefer_local")):
            if gov.get("local_allowed"):
                if float(gov.get("next_p1_local_in_s") or 0.0) > 0.0:
                    return False, False, "p1_local_pacing"
                return True, True, "local_allowed"
            if bool(item.get("local_only")):
                return False, False, str(gov.get("local_reason") or "local_llm_unhealthy")
        if kind == "log" and web_log_conv_ts is not None and eff_now is not None:
            cid = str(item.get("conv_id") or "")
            if not _web_log_cooldown_ok(web_log_conv_ts, cid, eff_now):
                return False, False, "web_log_conv_cooldown"
        if not gov.get("web_allowed"):
            return False, False, str(gov.get("web_reason") or "web_paused")
        if float(gov.get("next_p1_in_s") or 0.0) > 0.0:
            return False, False, "p1_pacing"
        return True, False, "web_allowed"

    if kind == "digest":
        if digest_hourly_count >= MAX_DIGESTS_PER_HOUR:
            return False, False, "digest_hourly_budget_exhausted"
        if digest_history is not None and eff_now is not None:
            fp_key = str(item.get("full_path") or "").strip()
            if fp_key and _digest_cooldown_active(digest_history, fp_key, eff_now):
                return False, False, "digest_file_cooldown"

    if prio < 2.0:
        if bool(item.get("prefer_local")):
            if gov.get("local_allowed"):
                if float(gov.get("next_p1_local_in_s") or 0.0) > 0.0:
                    return False, False, "p1_local_pacing"
                return True, True, "local_allowed"
            if bool(item.get("local_only")):
                return False, False, str(gov.get("local_reason") or "local_llm_unhealthy")

    # Web digest (P1.5/P2) runs strictly when idle: web_allowed & p0_active == 0 & p1_inflight == 0 & p1_queued == 0.
    if not gov.get("web_allowed"):
        return False, False, str(gov.get("web_reason") or "web_paused")
    if int(gov.get("p0_active") or 0) > 0:
        return False, False, "p0_active"
    if p1_inflight > 0 or p1_queued > 0:
        return False, False, "p1_preempts_p2"
    if float(gov.get("next_p2_in_s") or 0.0) > 0.0:
        return False, False, "p2_pacing"
    return True, False, "web_allowed"


def _format_prio_tag(raw_prio: Any) -> str:
    p = float(raw_prio if raw_prio is not None else 2.0)
    if p <= 1.0:
        return "P1"
    if p < 2.0:
        return "P1.5"
    return "P2"


def _maybe_backfill_digest_sha_index(b_root: Path) -> None:
    root_key = str(b_root.resolve())
    with _SHA_INDEX_BACKFILLED_LOCK:
        if root_key in _SHA_INDEX_BACKFILLED_ROOTS:
            return
        pr = _try_mod("pool_router")
        if pr is not None and hasattr(pr, "backfill_digest_sha_index"):
            with contextlib.suppress(Exception):
                pr.backfill_digest_sha_index(b_root)
                _SHA_INDEX_BACKFILLED_ROOTS.add(root_key)


def _half_open_web_probe_ok(b_root: Path, eff_now: float) -> bool:
    wr = _try_mod("web_relay")
    if wr is None:
        return True
    brk = _read_web_breaker_state(b_root, eff_now)
    if not (
        isinstance(brk, Mapping)
        and brk.get("expired")
        and str(brk.get("reason") or "").startswith("chrome_network_error")
    ):
        return True
    probe_fn = getattr(wr, "probe_gemini_proxy_reachability", None)
    if not callable(probe_fn):
        return True
    try:
        probe = probe_fn(timeout_s=2.5)
    except Exception as exc:
        probe = {"ok": False, "reason": f"probe_error:{type(exc).__name__}"}
    if isinstance(probe, Mapping) and probe.get("ok"):
        reset_fn = getattr(wr, "reset_web_circuit_breaker", None)
        if callable(reset_fn):
            with contextlib.suppress(Exception):
                reset_fn(b_root)
        return True
    p_rsn = str(probe.get("reason") or "tunnel_probe_failed") if isinstance(probe, Mapping) else "tunnel_probe_failed"
    trip_fn = getattr(wr, "trip_web_circuit_breaker", None)
    if callable(trip_fn):
        ttl_val = float(getattr(wr, "DEFAULT_CHROME_NETWORK_BREAKER_TTL_S", 150.0))
        trip_kw: Dict[str, Any] = {
            "reason": f"chrome_network_error:{p_rsn}",
            "detail": p_rsn,
            "ttl_s": ttl_val,
        }
        if _fn_accepts_kwarg(trip_fn, "now"):
            trip_kw["now"] = eff_now
        with contextlib.suppress(Exception):
            trip_fn(b_root, **trip_kw)
    return False


def _run_once_unlocked(
    b_root: Path,
    eff_cfg: Dict[str, Any],
    *,
    dry_run: bool,
    eff_now: float,
) -> Dict[str, Any]:
    os.environ.pop("AGY_BRIDGE_COLD", None)
    if not dry_run:
        _maybe_backfill_digest_sha_index(b_root)
    state = _load_state(b_root)

    harvested = _harvest_active_jobs(b_root, state, eff_now, dry_run=dry_run)
    gov = evaluate_governor(b_root, eff_cfg, now=eff_now, state=state)
    if gov.get("local_llm_model"):
        eff_cfg["local_llm_model"] = gov["local_llm_model"]

    wake_wts, woke_from_signal = _consume_wake_signal(b_root, dry_run=dry_run)
    canary = None if dry_run else _serve_canary_demand(b_root, eff_cfg)
    active_wts = _discover_active_worktrees(eff_now, extra_worktrees=wake_wts)
    p1_audits = _produce_worktree_audits(state, eff_now, bridge_root=b_root, dry_run=dry_run, worktrees=active_wts)
    offline_logs: List[str] = []
    p1_logs, hot_reads_snap = _scan_transcripts(
        state,
        eff_now,
        dry_run=dry_run,
        bridge_root=b_root,
        gov=gov,
        offline_out=offline_logs,
    )
    dhist = state.setdefault("digest_history", {})
    prefetch = eff_cfg.get("sidecar_idle_prefetch") is True
    # A generic ping does not authorize a global dirty-file or hot-file scan.
    demand = {os.path.realpath(w) for w in wake_wts if os.path.isabs(w)} if woke_from_signal else set()
    wanted = active_wts if prefetch else [w for w in active_wts if os.path.realpath(w) in demand]
    p15_digests = _produce_dirty_file_digests(
        b_root, eff_now, digest_history=dhist, worktrees=wanted, dry_run=dry_run
    ) if wanted else []
    p2_digests = _produce_hot_digests(
        b_root, hot_reads_snap, eff_now, digest_history=dhist, dry_run=dry_run
    ) if prefetch else []

    active_jobs = state.get("active_jobs") if isinstance(state.get("active_jobs"), dict) else {}
    pending = state.get("queue") or ()
    if not prefetch:
        # Purge speculative jobs persisted by earlier releases, not P1 work.
        pending = [it for it in pending if it.get("kind") != "digest"]
    queue = _merge_queue(pending, [*p1_audits, *p1_logs, *p15_digests, *p2_digests], active_jobs, eff_now)

    skipped_reason: Optional[str] = None
    purged_queue: List[Dict[str, Any]] = []
    purged_skip_inc = 0
    for q_it in queue:
        if _is_missing_audit_project(q_it):
            skipped_reason = skipped_reason or "deleted_worktree"
            purged_skip_inc += 1
            continue
        stale_rsn = _stale_digest_reason(q_it)
        if stale_rsn:
            skipped_reason = skipped_reason or stale_rsn
            purged_skip_inc += 1
            continue
        purged_queue.append(q_it)
    queue = purged_queue

    tick_digest_ts = _prune_digest_dispatches_ts(state.get("digest_dispatches_ts") or (), eff_now)
    tick_skip_recorded = False
    if not dry_run:
        state["digest_dispatches_ts"] = list(tick_digest_ts)
        if purged_skip_inc > 0:
            state["counts"]["skipped"] = int(state["counts"].get("skipped") or 0) + purged_skip_inc
            tick_skip_recorded = True

    p1_inflight = sum(
        1
        for v in active_jobs.values()
        if isinstance(v, Mapping) and str(v.get("kind") or "") in ("audit", "log")
    )
    p1_queued = sum(1 for it in queue if float(it.get("priority") or 2.0) <= 1.0)

    dispatched_items: List[Dict[str, Any]] = []
    dispatched_web = False
    dispatched_local = False
    web_tunnel_checked = False
    web_tunnel_failed = False
    dropped_indices: set = set()
    first_block_reason: Optional[str] = None
    web_conv_ts = state.get("web_log_conv_ts") if isinstance(state.get("web_log_conv_ts"), Mapping) else {}

    for idx, item in enumerate(queue):
        if dispatched_web and dispatched_local:
            break
        ok, use_local, rsn = _can_dispatch_item(
            item,
            gov,
            p1_inflight=p1_inflight,
            p1_queued=p1_queued,
            web_log_conv_ts=web_conv_ts,
            digest_history=dhist,
            eff_now=eff_now,
            digest_hourly_count=len(tick_digest_ts),
        )
        if not ok:
            if first_block_reason is None:
                first_block_reason = rsn
            continue
        if use_local and dispatched_local:
            continue
        if not use_local and dispatched_web:
            continue

        if dry_run:
            d_info = {
                "dry_run": True,
                "priority": _format_prio_tag(item.get("priority")),
                "kind": item.get("kind"),
                "mode": "local-llm" if use_local else ("ego-browser" if str(gov.get("web_channel") or "") == "ego-browser" else "auto"),
                "model": str(eff_cfg.get("local_llm_model") or "Qwen3.5-4B-RLVR-v3.2.2-Soup-Q4_K_M") if use_local else "4 Hydrogen",
                "thinking": "Low" if use_local else "High",
                "source": (
                    "swarm_sidecar_audit"
                    if item.get("kind") == "audit"
                    else ("swarm_sidecar_log" if item.get("kind") == "log" else "swarm_sidecar_digest")
                ),
            }
            dispatched_items.append(d_info)
            if str(item.get("kind") or "") == "digest":
                tick_digest_ts.append(eff_now)
            if use_local:
                dispatched_local = True
            else:
                dispatched_web = True
                if float(item.get("priority") or 2.0) <= 1.0:
                    p1_queued = max(0, p1_queued - 1)
                    p1_inflight += 1
            continue

        if not use_local:
            if web_tunnel_failed:
                continue
            if not web_tunnel_checked:
                web_tunnel_checked = True
                if not _half_open_web_probe_ok(b_root, eff_now):
                    web_tunnel_failed = True
                    gov["web_allowed"] = False
                    gov["web_reason"] = "web_tunnel_probe_failed"
                    skipped_reason = skipped_reason or "web_tunnel_probe_failed"
                    continue

        res = _dispatch_sidecar_job(b_root, item, eff_cfg, use_local=use_local, web_channel=str(gov.get("web_channel") or ""))
        if isinstance(res, Mapping) and res.get("dispatched"):
            dropped_indices.add(idx)
            jid = str(res.get("job_id") or "")
            kind = str(item.get("kind") or "")
            wpid = _opt_int(res.get("pid"))
            wticks = proc_start_ticks(wpid) if wpid is not None else None
            if jid:
                active_jobs[jid] = {
                    "job_id": jid,
                    "kind": kind,
                    **_sidecar_identity(res, {}),
                    **{k: item[k] for k in ("permission_scope", "tenant_scope", "workspace_hash") if k in item},
                    "read_range": item.get("read_range", "full"),
                    "source": res.get("source"),
                    "dedupe_key": item.get("dedupe_key"),
                    "worktree": item.get("worktree") or item.get("project", ""),
                    "git_common_dir": item.get("git_common_dir", ""),
                    "diff_sha": item.get("diff_sha", ""),
                    "conv_id": item.get("conv_id", ""),
                    "output_sha": item.get("output_sha", ""),
                    "rel_path": item.get("rel_path", ""),
                    "full_path": item.get("full_path", ""),
                    "file_sha256": item.get("file_sha256", ""),
                    "artifact_content_sha256": str(
                        item.get("artifact_content_sha256")
                        or item.get("file_sha256")
                        or item.get("diff_sha")
                        or item.get("output_sha")
                        or ""
                    ),
                    "root_cid": item.get("root_cid", ""),
                    "worker_pid": wpid,
                    "worker_start_ticks": wticks,
                    "dispatched_at": eff_now,
                }
            if kind == "audit":
                state["counts"]["p1_audit"] = int(state["counts"].get("p1_audit") or 0) + 1
                wt = str(item.get("worktree") or "")
                dsha = str(item.get("diff_sha") or "")
                if wt and dsha:
                    wt_map = state.setdefault("worktree_hashes", {})
                    prev_ent = wt_map.get(wt) if isinstance(wt_map.get(wt), Mapping) else {}
                    seen_shas = list(prev_ent.get("seen_shas") or [])
                    if dsha not in seen_shas:
                        seen_shas.append(dsha)
                    wt_map[wt] = {"sha": dsha, "ts": eff_now, "seen_shas": seen_shas[-16:]}
                    if len(wt_map) > 64:
                        oldest = sorted(wt_map.items(), key=lambda kv: float((kv[1] or {}).get("ts") or 0.0))[: len(wt_map) - 64]
                        for ok_wt, _ in oldest:
                            wt_map.pop(ok_wt, None)
                state["last_p1_at"] = eff_now
            elif kind == "log":
                state["counts"]["p1_log"] = int(state["counts"].get("p1_log") or 0) + 1
                osha = str(item.get("output_sha") or "")
                if osha:
                    _record_bounded_ts(state.setdefault("log_hashes", {}), osha, eff_now, max_entries=256)
                if use_local:
                    state["last_p1_local_at"] = eff_now
                else:
                    state["last_p1_at"] = eff_now
                    cid = str(item.get("conv_id") or "")
                    if cid:
                        _record_bounded_ts(
                            state.setdefault("web_log_conv_ts", {}),
                            cid,
                            eff_now,
                            max_entries=128,
                        )
            else:
                state["counts"]["p2_digest"] = int(state["counts"].get("p2_digest") or 0) + 1
                tick_digest_ts.append(eff_now)
                state["digest_dispatches_ts"] = list(tick_digest_ts)
                if not use_local:
                    state["last_p2_at"] = eff_now
                fp_key = str(item.get("full_path") or "")
                fsha_d = str(item.get("file_sha256") or "")
                if fp_key and fsha_d:
                    prev_e = dhist.get(fp_key) if isinstance(dhist.get(fp_key), Mapping) else {}
                    dhist[fp_key] = {
                        "last_dispatched_at": eff_now,
                        "last_sha": fsha_d,
                        "first_seen_sha": str(prev_e.get("first_seen_sha") or fsha_d),
                        "first_seen_at": float(_opt_float(prev_e.get("first_seen_at")) or eff_now),
                    }
                    _bound_digest_history(dhist)

            d_info = {
                "priority": _format_prio_tag(item.get("priority")),
                "kind": kind,
                "job_id": jid,
                "mode": res.get("mode"),
                "model": res.get("model"),
                "thinking": res.get("thinking"),
                "source": res.get("source"),
                "deduplicated": bool(res.get("deduplicated", False)),
            }
            dispatched_items.append(d_info)
            if use_local:
                dispatched_local = True
            else:
                dispatched_web = True
                if float(item.get("priority") or 2.0) <= 1.0:
                    p1_queued = max(0, p1_queued - 1)
                    p1_inflight += 1
        else:
            if isinstance(res, Mapping):
                if res.get("dropped"):
                    dropped_indices.add(idx)
                skipped_reason = skipped_reason or str(res.get("skip_reason") or res.get("reason") or "dispatch_failed")
            else:
                skipped_reason = skipped_reason or "dispatch_skipped"
            if not tick_skip_recorded:
                state["counts"]["skipped"] = int(state["counts"].get("skipped") or 0) + 1
                tick_skip_recorded = True

    if dropped_indices:
        queue = [it for i, it in enumerate(queue) if i not in dropped_indices]

    if not dispatched_items:
        skipped_reason = skipped_reason or first_block_reason or "queue_empty"
        if not dry_run and queue and not tick_skip_recorded:
            state["counts"]["skipped"] = int(state["counts"].get("skipped") or 0) + 1

    dispatched_info = dispatched_items[0] if dispatched_items else None
    state_path = _state_dir(b_root) / "state.json"
    if not dry_run:
        state["last_tick_at"] = eff_now
        state["governor"] = gov
        state["queue"] = queue
        running_flag, _ = _check_sidecar_running(_state_dir(b_root))
        state["running"] = bool(running_flag)
        state_path = _save_state(b_root, state)

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "tick_at": eff_now,
        "bridge_root": str(b_root),
        "state_path": str(state_path),
        "woke_from_signal": woke_from_signal,
        "canary_demand": canary,
        "governor": gov,
        "harvested": harvested,
        "produced": {
            "p1_audit": len(p1_audits),
            "p1_log": len(p1_logs),
            "p1_log_offline": len(offline_logs),
            "p15_digest": len(p15_digests),
            "p2_digest": len(p2_digests),
        },
        "queue_len": len(queue),
        "p1_queued": sum(1 for it in queue if float(it.get("priority") or 2.0) <= 1.0),
        "p15_queued": sum(1 for it in queue if 1.0 < float(it.get("priority") or 2.0) < 2.0),
        "p2_queued": sum(1 for it in queue if float(it.get("priority") or 2.0) >= 2.0),
        "dispatched": dispatched_info,
        "dispatched_items": dispatched_items,
        "skipped_reason": skipped_reason,
        "counts": dict(state["counts"]),
    }


def run_once(
    bridge_root: Optional[Path] = None,
    cfg: Optional[Dict[str, Any]] = None,
    *,
    dry_run: bool = False,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Run one sidecar tick: harvest + producers + up to 1 local and 1 web dispatch."""
    b_root = resolve_bridge_root(bridge_root)
    eff_cfg = _load_sidecar_config(cfg)
    eff_now = float(now) if now is not None else time.time()
    if dry_run:
        return _run_once_unlocked(b_root, eff_cfg, dry_run=True, eff_now=eff_now)
    with _with_lock(_state_dir(b_root) / ".tick.lock"):
        return _run_once_unlocked(b_root, eff_cfg, dry_run=False, eff_now=eff_now)


def sidecar_start(
    bridge_root: Optional[Path] = None,
    *,
    foreground: bool = False,
    interval_s: float = DEFAULT_INTERVAL_S,
) -> Dict[str, Any]:
    """Start single-instance Swarm Sidecar via flock + PID metadata."""
    b_root = resolve_bridge_root(bridge_root)
    sdir = _state_dir(b_root)
    _ensure_secure_dir(sdir)
    lock_path = sdir / "sidecar.lock"
    pid_path = sdir / "sidecar.pid"
    eff_interval = max(0.05, float(interval_s or DEFAULT_INTERVAL_S))

    running, existing_pid = _check_sidecar_running(sdir)
    if running:
        return {"ok": True, "already_running": True, "pid": existing_pid, "state_path": str(sdir / "state.json")}

    if not foreground:
        cmd = [
            sys.executable,
            "-B",
            "-m",
            "swarm_sidecar",
            "start",
            "--foreground",
            "--interval",
            str(eff_interval),
            "--bridge-root",
            str(b_root),
        ]
        child_env = non_interactive_subprocess_env(os.environ)
        child_env["AGY_BRIDGE_NO_LAUNCH"] = "1"
        child_env["AGY_DISABLE_BRIDGE_GUARD_HOOK"] = "1"
        child_env["AGY_BRIDGE_ROOT"] = str(b_root)
        child_env.pop("AGY_BRIDGE_COLD", None)
        repo_dir = str(Path(__file__).resolve().parent)
        old_pp = child_env.get("PYTHONPATH", "")
        child_env["PYTHONPATH"] = f"{repo_dir}{os.pathsep}{old_pp}" if old_pp else repo_dir

        proc = subprocess.Popen(
            cmd,
            cwd=repo_dir,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
            env=child_env,
        )
        dl = time.monotonic() + 2.0
        while time.monotonic() < dl:
            if proc.poll() is not None:
                now_run, cur_pid = _check_sidecar_running(sdir)
                if now_run:
                    return {"ok": True, "already_running": True, "pid": cur_pid, "state_path": str(sdir / "state.json")}
                return {"ok": False, "already_running": False, "error": f"sidecar exited early (code={proc.returncode})"}
            pm = _read_json_dict(pid_path)
            if pm and _opt_int(pm.get("pid")) == proc.pid:
                break
            time.sleep(0.025)
        return {"ok": True, "already_running": False, "pid": proc.pid, "state_path": str(sdir / "state.json")}

    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    locked = False
    try:
        with contextlib.suppress(OSError):
            os.chmod(lock_path, 0o600)
        try:
            flock_exclusive(fd, nonblocking=True)
            locked = True
        except OSError:
            _, cur_pid = _check_sidecar_running(sdir)
            return {"ok": True, "already_running": True, "pid": cur_pid, "state_path": str(sdir / "state.json")}

        my_pid = os.getpid()
        _atomic_write_json(
            pid_path,
            {"pid": my_pid, "start_ticks": proc_start_ticks(my_pid), "started_at": _utc_now_iso()},
            mode=0o600,
            dir_mode=0o700,
            fsync=False,
        )
        stop_ev = threading.Event()
        is_main = threading.current_thread() is threading.main_thread()
        old_term = signal.getsignal(signal.SIGTERM) if is_main else None
        old_int = signal.getsignal(signal.SIGINT) if is_main else None

        def _handle_sig(_signum: int, _frame: Any) -> None:
            stop_ev.set()

        if is_main:
            signal.signal(signal.SIGTERM, _handle_sig)
            signal.signal(signal.SIGINT, _handle_sig)

        try:
            wake_p = sdir / "wake.json"
            while not stop_ev.is_set():
                try:
                    run_once(b_root)
                except Exception as exc:
                    with contextlib.suppress(Exception):
                        st = _load_state(b_root)
                        st["last_error"] = f"{type(exc).__name__}: {exc}"
                        _save_state(b_root, st)
                rem_w = eff_interval
                while rem_w > 0.0 and not stop_ev.is_set():
                    step_w = min(rem_w, 0.5)
                    if stop_ev.wait(step_w):
                        break
                    rem_w -= step_w
                    if wake_p.is_file() or any((sdir / "canary").glob("*.json")):
                        break
        finally:
            if is_main:
                if old_term is not None:
                    signal.signal(signal.SIGTERM, old_term)
                if old_int is not None:
                    signal.signal(signal.SIGINT, old_int)
            with contextlib.suppress(Exception):
                st = _load_state(b_root)
                st["running"] = False
                _save_state(b_root, st)
            cur_meta = _read_json_dict(pid_path)
            if cur_meta is None or _opt_int(cur_meta.get("pid")) == my_pid:
                with contextlib.suppress(OSError):
                    pid_path.unlink()
        return {"ok": True, "already_running": False, "pid": my_pid, "stopped": True, "state_path": str(sdir / "state.json")}
    finally:
        if locked:
            with contextlib.suppress(OSError):
                flock_unlock(fd)
        with contextlib.suppress(OSError):
            os.close(fd)


def sidecar_stop(
    bridge_root: Optional[Path] = None,
    *,
    timeout_s: float = 5.0,
) -> Dict[str, Any]:
    """Stop running Swarm Sidecar after verifying exact PID liveness."""
    b_root = resolve_bridge_root(bridge_root)
    sdir = _state_dir(b_root)
    pid_path = sdir / "sidecar.pid"
    pid_meta = _read_json_dict(pid_path)
    if pid_meta is None:
        return {"ok": True, "stopped": False, "already_stopped": True}

    pid = _opt_int(pid_meta.get("pid"))
    ticks = str(pid_meta.get("start_ticks") or "").strip() or None
    if pid is None or not _pid_is_live(pid, ticks):
        with contextlib.suppress(OSError):
            pid_path.unlink()
        if (sdir / "state.json").is_file():
            with contextlib.suppress(Exception):
                st = _load_state(b_root)
                st["running"] = False
                _save_state(b_root, st)
        return {"ok": True, "stopped": False, "stale_cleaned": True, "pid": pid}

    with contextlib.suppress(OSError):
        os.kill(pid, signal.SIGTERM)

    eff_t = max(0.1, float(timeout_s or 5.0))
    dl = time.monotonic() + eff_t
    while time.monotonic() < dl:
        with contextlib.suppress(ChildProcessError, OSError):
            os.waitpid(pid, os.WNOHANG)
        if not _pid_is_live(pid, ticks):
            break
        time.sleep(0.05)

    forced = False
    if _pid_is_live(pid, ticks):
        forced = True
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)
        kdl = time.monotonic() + 0.5
        while time.monotonic() < kdl:
            with contextlib.suppress(ChildProcessError, OSError):
                os.waitpid(pid, os.WNOHANG)
            if not _pid_is_live(pid, ticks):
                break
            time.sleep(0.025)

    with contextlib.suppress(OSError):
        pid_path.unlink()
    if (sdir / "state.json").is_file():
        with contextlib.suppress(Exception):
            st = _load_state(b_root)
            st["running"] = False
            _save_state(b_root, st)
    return {"ok": True, "stopped": True, "pid": pid, "forced_kill": forced}


_TERMINAL_WORKER_STATES = frozenset({"done", "completed", "finished", "failed", "error", "cancelled", "canceled", "closed"})


def _parse_swarm_board_workers(board_path: Optional[Path], b_root: Path) -> List[Dict[str, str]]:
    """Read worker statuses from JSON board, Markdown board, or collab_sessions ACTIVE_SESSIONS.md."""
    target = board_path
    if target is None:
        cand = b_root / "00_STATE" / "ACTIVE_SESSIONS.md"
        target = cand if cand.is_file() else None
    if target is None or not target.is_file():
        return []
    try:
        raw = target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    if target.suffix.lower() == ".json":
        with contextlib.suppress(ValueError, json.JSONDecodeError):
            obj = json.loads(raw)
            rows = obj.get("workers") if isinstance(obj, dict) else (obj if isinstance(obj, list) else [])
            out: List[Dict[str, str]] = []
            for r in rows or []:
                if isinstance(r, dict):
                    out.append({
                        "id": str(r.get("id") or r.get("name") or r.get("role") or "worker")[:48],
                        "status": str(r.get("status") or r.get("state") or "running").strip().lower(),
                        "summary": str(r.get("summary") or r.get("note") or r.get("detail") or "").strip()[:180],
                    })
            return out
    out_md: List[Dict[str, str]] = []
    md_lines = raw.splitlines()
    for idx_ln, ln in enumerate(md_lines):
        s = ln.strip()
        if not s.startswith("|"):
            continue
        cols = [c.strip() for c in s.strip("|").split("|")]
        if len(cols) < 3 or not cols[0] or all(ch in "-: " for ch in cols[0]):
            continue
        if idx_ln + 1 < len(md_lines) and set(md_lines[idx_ln + 1].strip().replace("|", "").replace(" ", "")) <= {"-", ":"}:
            continue
        if cols[0].lower() in ("session", "worker", "task", "id", "name", "role"):
            continue
        status_val = cols[2].lower()
        for tok in cols[1:]:
            tl = tok.lower()
            if tl in _TERMINAL_WORKER_STATES or tl in ("active", "running", "pending", "in_progress", "blocked"):
                status_val = tl
                break
        out_md.append({
            "id": cols[0][:48],
            "status": status_val,
            "summary": " | ".join(cols[3:5])[:180] if len(cols) > 3 else "",
        })
    return out_md


def watch_swarm_until_settled(
    *,
    board_path: Optional[Path] = None,
    bridge_root: Optional[Path] = None,
    timeout_s: float = 600.0,
    poll_interval_s: float = 2.0,
    max_summary_chars: int = 3600,
) -> Dict[str, Any]:
    """Zero-context external watcher: blocks outside LLM context until all swarm workers reach terminal status."""
    b_root = resolve_bridge_root(bridge_root)
    t0 = time.monotonic()
    deadline = t0 + max(0.05, float(timeout_s))
    step_s = max(0.02, min(10.0, float(poll_interval_s)))
    workers: List[Dict[str, str]] = []
    settled = False
    while True:
        workers = _parse_swarm_board_workers(board_path, b_root)
        pending = [w for w in workers if w["status"] not in _TERMINAL_WORKER_STATES]
        if workers and not pending:
            settled = True
            break
        rem = deadline - time.monotonic()
        if rem <= 0.0:
            break
        time.sleep(min(step_s, rem))
    elapsed = round(max(0.0, time.monotonic() - t0), 2)
    term_n = sum(1 for w in workers if w["status"] in _TERMINAL_WORKER_STATES)
    pend_n = len(workers) - term_n
    lines = [
        f"Swarm Watch ({'SETTLED' if settled else 'TIMEOUT'} in {elapsed}s): {term_n}/{len(workers)} terminal, {pend_n} pending",
    ]
    for w in workers:
        sfx = f" -- {w['summary']}" if w.get("summary") else ""
        lines.append(f"- {w['id']}: {w['status']}{sfx}")
    summary = "\n".join(lines)[: max(256, int(max_summary_chars))]
    return {
        "ok": True,
        "settled": settled,
        "elapsed_s": elapsed,
        "workers_total": len(workers),
        "workers_terminal": term_n,
        "workers_pending": pend_n,
        "workers": workers,
        "summary_text": summary,
    }


def _emit_cli(res: Mapping[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(res, indent=2, sort_keys=True))
    else:
        print(json.dumps(res, sort_keys=True))


def cli_main(argv: Optional[List[str]] = None) -> int:
    """CLI entrypoint for swarm_sidecar (`start`, `stop`, `status`, `once`, `watch-swarm`)."""
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--bridge-root", default=None, help="Explicit bridge_work root path")
    common.add_argument("--json", action="store_true", default=False, help="Emit JSON output")

    parser = argparse.ArgumentParser(prog="swarm_sidecar", description="Out-of-Band Swarm Sidecar")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_start = sub.add_parser("start", parents=[common], help="Start sidecar daemon")
    p_start.add_argument("--foreground", action="store_true", default=False, help="Run in foreground loop")
    p_start.add_argument("--interval", type=float, default=DEFAULT_INTERVAL_S, help="Tick interval in seconds")

    p_stop = sub.add_parser("stop", parents=[common], help="Stop sidecar daemon")
    p_stop.add_argument("--timeout", type=float, default=5.0, help="Shutdown timeout in seconds")

    sub.add_parser("status", parents=[common], help="Show sidecar status")

    p_once = sub.add_parser("once", parents=[common], help="Run one sidecar tick")
    p_once.add_argument("--dry-run", action="store_true", default=False, help="Inspect without dispatching or mutating state")

    p_watch = sub.add_parser("watch-swarm", parents=[common], help="Zero-context external watcher until swarm workers settle")
    p_watch.add_argument("--board", default=None, help="Path to JSON or Markdown swarm board (defaults to 00_STATE/ACTIVE_SESSIONS.md)")
    p_watch.add_argument("--timeout", type=float, default=600.0, help="Max wait seconds before returning delta summary")
    p_watch.add_argument("--poll-interval", type=float, default=2.0, help="Poll interval seconds")
    p_watch.add_argument("--max-chars", type=int, default=3600, help="Max summary characters (<=1K tok)")

    args = parser.parse_args(argv)
    b_root = Path(args.bridge_root).expanduser().resolve() if args.bridge_root else None

    if args.cmd == "start":
        res = sidecar_start(b_root, foreground=bool(args.foreground), interval_s=float(args.interval))
        _emit_cli(res, bool(args.json))
        return 0 if res.get("ok") else 1
    if args.cmd == "stop":
        res = sidecar_stop(b_root, timeout_s=float(args.timeout))
        _emit_cli(res, bool(args.json))
        return 0 if res.get("ok") else 1
    if args.cmd == "status":
        res = get_sidecar_status(b_root)
        _emit_cli(res, bool(args.json))
        return 0
    if args.cmd == "once":
        res = run_once(b_root, dry_run=bool(args.dry_run))
        _emit_cli(res, bool(args.json))
        return 0 if res.get("ok") else 1
    if args.cmd == "watch-swarm":
        bp = Path(args.board).expanduser().resolve() if args.board else None
        res = watch_swarm_until_settled(
            board_path=bp,
            bridge_root=b_root,
            timeout_s=float(args.timeout),
            poll_interval_s=float(args.poll_interval),
            max_summary_chars=int(args.max_chars),
        )
        if bool(args.json):
            _emit_cli(res, True)
        else:
            print(res["summary_text"])
        return 0 if res.get("settled") else 2
    return 1


if __name__ == "__main__":
    raise SystemExit(cli_main())
