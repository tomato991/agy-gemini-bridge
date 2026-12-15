#!/usr/bin/env python3
"""Persistent Background Autopilot & Async Job Manager for agy-gemini-bridge."""
from __future__ import annotations

import argparse, atexit, contextlib, copy, errno, functools, hashlib, inspect, io, json, math, os, re, signal, socket, subprocess, sys, threading, time
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Set, Tuple

try: import fcntl
except ImportError: fcntl = None  # type: ignore[assignment]
from _bridge_util import (
    _GUARD_DEFAULTS, _atomic_write_json as _shared_atomic_write_json, _clamp, _dedup_strs, _ensure_secure_dir,
    _env_flag, _home_dir, _is_flock_held, _pid_alive, _probe_tcp_loopback, _run_git, _safety_rules, _utc_now_iso,
    is_safe_for_background_predispatch_common, load_guard_config_file, load_guard_config_normalized,
    normalize_browser_policy, normalize_trigger_sensitivity, parse_antigravity_source_metadata, pid_alive_exact,
    probe_chrome_devtools_fast, proc_start_ticks, resolve_bridge_root, resolve_max_heavy_tabs,
    resolve_max_parallel_tabs, resolve_path_safe, uuid4_hex,
)

AUTOPILOT_VERSION = "3.4.0"
VALID_BROWSER_POLICIES, DEFAULT_BROWSER_POLICY = ("existing-only", "existing-first", "warm-pool"), "existing-first"
VALID_TRIGGER_SENSITIVITIES, DEFAULT_TRIGGER_SENSITIVITY = ("conservative", "balanced", "proactive"), "balanced"
VALID_PREDISPATCH_TIERS, VALID_REINGEST_MODES = ("everyday", "research", "heavy_explicit"), ("structured_digest", "truncate", "full")
JOB_TTL_SECONDS, MAX_JOB_FILES, MAX_RESULT_STORED_CHARS = 86400, 200, 65536
WARM_DEBOUNCE_SECONDS, DEDUP_WINDOW_SECONDS, MAX_JOB_TIMEOUT_SECONDS = 15.0, 45.0, 900
PLAN_AUDIT_TASK_TYPES, EXECUTION_TASK_TYPES = ("architecture", "blind-audit"), ("content-draft", "design-canvas", "data-analysis")
FAST_UTILITY_TASK_TYPES = ("log-compress", "digest", "read-digest")
DEFAULT_MAX_PARALLEL_TABS, MIN_PARALLEL_TABS, MAX_PARALLEL_TABS = 4, 1, 12
DEFAULT_MAX_CONCURRENT_BG_JOBS, MIN_CONCURRENT_BG_JOBS, MAX_CONCURRENT_BG_JOBS = 12, 1, 16
DEFAULT_MAX_HEAVY_TABS, MIN_HEAVY_TABS = 2, 1
DEFAULT_LAUNCH_PACE_SECONDS, MIN_LAUNCH_PACE_SECONDS, MAX_LAUNCH_PACE_SECONDS = 3.0, 0.0, 10.0
_GUARD_ONLY_KEYS = frozenset(
    "warn_once_deny default_engineering_model default_engineering_thinking cum_lines_soft cum_lines_hard "
    "cum_bytes_soft cum_bytes_hard per_file_slice_promote_lines extra_whitelist_segments swarm_brief_inject "
    "swarm_brief_max_chars swarm_pre_offload_hint subagent_pool_budget".split()
)
DEFAULT_AUTOPILOT_CONFIG: Dict[str, Any] = {**{k: v for k, v in _GUARD_DEFAULTS.items() if k not in _GUARD_ONLY_KEYS}, "response_cache_ttl_s": 900}
_SPAWNED_PROCS: List[subprocess.Popen] = []
_SPAWNED_WORKER_PIDS: Set[int] = set()
_SPAWNED_WORKER_PIDS_LOCK = threading.Lock()
_MAX_TRACKED_WORKER_PIDS = 256
_atomic_write_json = functools.partial(_shared_atomic_write_json, mode=0o600, dir_mode=0o700, fsync=True)
_TERMINAL_JOB_STATUSES = frozenset({"done", "error", "cancelled", "failed", "not_found", "busy_deferred"})
DEFAULT_HEAVY_WAIT_CAP_S = 30.0
DEFAULT_BUSY_DEFER_RETRY_AFTER_S = 45
DEFAULT_MAX_INFLIGHT_BG_BYTES = 16 * 1024 * 1024
_RETRYABLE_WORKER_PHASES = frozenset({"probe", "nav", "send", "ttft"})
_SPECULATIVE_BG_SOURCES = frozenset({
    "m2_hook",
    "swarm_sidecar_digest",
    "swarm_sidecar_audit",
    "hot_file_predigest",
    "pre_read_cold_web",
})
_CHROME_NETWORK_ERR_TOKENS = (
    "chrome-error://",
    "chrome_network_error",
    "err_proxy_connection_failed",
    "err_connection_refused",
    "err_tunnel_connection_failed",
    "err_internet_disconnected",
    "err_name_not_resolved",
    "err_connection_reset",
    "err_connection_timed_out",
    "err_timed_out",
    "err_empty_response",
    "err_ssl_protocol_error",
    "err_network_changed",
    "err_socks_connection_failed",
)
_CIRCUIT_OPEN_ERR_TOKENS = (
    "web_circuit_breaker",
    "proxy_split_brain",
    "circuit breaker is open",
    "circuit tripped",
    *_CHROME_NETWORK_ERR_TOKENS,
)
_NON_RETRYABLE_ERR_TOKENS = (
    "auth_error",
    "auth_gate",
    "signin_required",
    "requires manual login",
    "sorry/index",
    "captcha",
    "recaptcha",
    "turnstile",
    "verify you are human",
    "unusual traffic",
    "web_circuit_breaker",
    "proxy_split_brain",
    "circuit open",
    "circuit tripped",
    "cancelled by user",
) + _CHROME_NETWORK_ERR_TOKENS
_CORR_FIELDS = (("trigger_id", "AGY_BRIDGE_TRIGGER_ID"), ("decision_id", "AGY_BRIDGE_DECISION_ID"), ("session_hash", "AGY_BRIDGE_SESSION_HASH"), ("offload_id", "AGY_BRIDGE_OFFLOAD_ID"), ("attempt_id", "AGY_BRIDGE_ATTEMPT_ID"), ("source", "AGY_BRIDGE_SOURCE"), ("agy_session_id", "AGY_BRIDGE_AGY_SESSION_ID"), ("root_session_hash", "AGY_BRIDGE_ROOT_SESSION_HASH"))
_EXTS = r"py|js|mjs|cjs|ts|tsx|jsx|go|rs|java|c|cc|cpp|h|hpp|rb|php|sh|json|ya?ml|toml|md|sql|csv|log|html|css|vue|svelte"
_LOCAL_CONTEXT_FILE_EXT_RE = re.compile(rf"\b[A-Za-z0-9_./-]+\.(?:{_EXTS})\b", re.I)
_EXPLICIT_FILE_TOKEN_RE = re.compile(rf"(?:(?<=^)|(?<=[\s\"'`(,;]))(?:(?:\./)?[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*\.(?:{_EXTS}|txt|rst))(?=$|[\s\"'`),;:!?])", re.I)
_SENSITIVE_FILE_BASENAME_RE = re.compile(r"(?:^\.env(?:\.|$)|\.pem$|\.key$|\.p12$|\.pfx$|id_rsa|id_ed25519|\.netrc$|secrets?\.|credentials?\.)", re.I)
_SAFETY_R4, _URL_STRIP_RE, _INLINE_SECRET_RE = _safety_rules()
_LOCAL_CONTEXT_HINT_RE = _SAFETY_R4[3][1]
_LOCAL_IMPERATIVE_CONTEXT_RE = re.compile(
    r"(?:\u7acb\u5373\u6267\u884c|\u9a6c\u4e0a\u8dd1|\u8dd1\u4e00\u4e0b|\u6211\u4eec\u81ea\u5df1\u7684"
    r"|(?<![A-Za-z])(?:run\s+(?:the\s+|all\s+|our\s+|unit\s+|local\s+)?(?:tests?|pytest|jest|vitest)|execute\s+(?:the\s+|local\s+)?tests?)(?![A-Za-z]))",
    re.I,
)
_BARE_SESSION_REF_RE = re.compile(r"^(?:\u7ee7\u7eed(?:\u6267\u884c|\u5427)?|continue|go\s+on|proceed|resume)[.!?~\s]*$", re.I)
_RESEARCH_AUDIT_INTENT_RE = re.compile(
    r"(?:(?<![A-Za-z])(?:research|audit|analy[sz]e|analysis|architect(?:ure)?|blind-audit|review|inspect|investigate|diagnos(?:e|is)|compar(?:e|ison)|invariants?|root\s+cause|explain|summar(?:y|ize))(?![A-Za-z])"
    r"|(?:\u5ba1\u8ba1|\u5206\u6790|\u67b6\u6784|\u6392\u67e5|\u5bf9\u6bd4|\u8bc4\u5ba1|\u6478\u5e95|\u7814\u7a76|\u6839\u56e0|\u603b\u7ed3|\u89e3\u91ca))",
    re.I,
)
_SOURCE_FILE_SUFFIX_RE = re.compile(rf"\.(?:{_EXTS}|txt|rst)$", re.I)
_WISH_PATCH_TEST_REFACTOR_RE = re.compile(
    r"(?:(?<![A-Za-z])(?:write\s+(?:new\s+|unit\s+)?tests?|add\s+(?:unit\s+)?tests?|unit\s+tests?|test\s+suite|refactor(?:ing)?|unified\s+diff|AGY_PATCH_V1)(?![A-Za-z])"
    r"|(?:\u65b0\u589e\u5355\u6d4b|\u8865\u5168\u6d4b\u8bd5|\u8865\u5145\u5355\u6d4b|\u6dfb\u52a0\u6d4b\u8bd5|\u5199\u5355\u6d4b|\u5355\u5143\u6d4b\u8bd5|\u91cd\u6784))",
    re.I,
)
_WISH_PATCH_DOC_RE = re.compile(
    r"(?:(?<![A-Za-z])(?:draft\s+docs?|write\s+docs?|update\s+readme|documentation)(?![A-Za-z])"
    r"|(?:\u751f\u6210\u6587\u6863|\u8865\u5168\u6587\u6863|\u64b0\u5199\u6587\u6863|\u66f4\u65b0\u6587\u6863))",
    re.I,
)
_REPO_ROOT = Path(__file__).resolve().parent
def guard_config_path() -> Path: return _home_dir() / ".config" / "agy-gemini-bridge" / "guard.json"
def cache_root_dir() -> Path: return _home_dir() / ".cache" / "agy-guard"
def jobs_dir() -> Path:
    if d := _s(os.environ.get("AGY_BRIDGE_JOBS_DIR")):
        return Path(d).expanduser().resolve()
    if cd := _s(os.environ.get("AGY_BRIDGE_CACHE_DIR")):
        return Path(cd).expanduser().resolve() / "jobs"
    return cache_root_dir() / "jobs"
def _env_bool(name: str) -> Optional[bool]: return _env_flag(os.environ, name)
def _clamp_int(raw: Any, *, minimum: int, maximum: int) -> Optional[int]: return _clamp(raw, int, minimum, maximum)
def _clamp_float(raw: Any, *, minimum: float, maximum: float) -> Optional[float]: return _clamp(raw, float, minimum, maximum)
def _elapsed_s(now: float, ts: Any) -> float: return max(0.0, float(now) - float(ts or 0.0))
def _s(v: Any, default: str = "") -> str: return str(v or default).strip()
def _is_terminal_job_status(status: Any) -> bool: return str(status or "") in _TERMINAL_JOB_STATUSES
def _supports_kw(fn: Any, key: str) -> bool:
    with contextlib.suppress(TypeError, ValueError):
        ps = inspect.signature(fn).parameters
        return key in ps or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in ps.values())
    return False
def _track_spawned_worker_pid(pid: int, proc: Optional[subprocess.Popen] = None) -> None:
    with _SPAWNED_WORKER_PIDS_LOCK:
        if pid > 0:
            while len(_SPAWNED_WORKER_PIDS) >= _MAX_TRACKED_WORKER_PIDS:
                _SPAWNED_WORKER_PIDS.pop()
            _SPAWNED_WORKER_PIDS.add(pid)
        if proc is not None:
            _SPAWNED_PROCS.append(proc)
def _reap_spawned_workers() -> List[int]:
    with _SPAWNED_WORKER_PIDS_LOCK:
        procs = list(_SPAWNED_PROCS)
        tracked = set(_SPAWNED_WORKER_PIDS)
    live_procs: List[subprocess.Popen] = []
    proc_pids: Set[int] = set()
    reaped: List[int] = []
    for p in procs:
        pid = getattr(p, "pid", None)
        if isinstance(pid, int) and pid > 0:
            proc_pids.add(pid)
        if _safe_poll(p) is None:
            live_procs.append(p)
        elif isinstance(pid, int) and pid > 0 and pid in tracked:
            reaped.append(pid)
    for pid in (p for p in tracked if p not in proc_pids):
        still_running = False
        with contextlib.suppress(ChildProcessError, OSError):
            wpid, _ = os.waitpid(pid, os.WNOHANG)
            still_running = (wpid == 0)
        if not still_running:
            reaped.append(pid)
    with _SPAWNED_WORKER_PIDS_LOCK:
        polled_set = set(procs)
        live_set = set(live_procs)
        _SPAWNED_PROCS[:] = [p for p in _SPAWNED_PROCS if (p in live_set or p not in polled_set)]
        if reaped:
            _SPAWNED_WORKER_PIDS.difference_update(reaped)
    return reaped
def _reap_spawned_procs() -> None:
    _reap_spawned_workers()
def _safe_poll(proc: subprocess.Popen) -> Optional[int]:
    try: return proc.poll()
    except Exception: return 0
def _try_import(mod_name: str) -> Any:
    with contextlib.suppress(Exception):
        if (rs := str(_REPO_ROOT)) not in sys.path: sys.path.insert(0, rs)
        return __import__(mod_name)
    return None
def _resolve_enum_opt(env_key: str, cfg_key: str, norm_fn: Callable[..., str], default: str, cfg: Optional[Mapping[str, Any]], env: Optional[Mapping[str, str]]) -> str:
    se = os.environ if env is None else env
    if ev := _s(se.get(env_key)):
        with contextlib.suppress(ValueError): return norm_fn(ev, strict=True)
    sc = cfg if isinstance(cfg, Mapping) else load_guard_config_file(guard_config_path())
    return norm_fn(rc, default=default) if ((rc := sc.get(cfg_key)) is not None and _s(rc)) else default
def resolve_browser_policy(cfg: Optional[Mapping[str, Any]] = None, env: Optional[Mapping[str, str]] = None) -> str:
    se = os.environ if env is None else env
    return "existing-only" if _env_flag(se, "AGY_BRIDGE_NO_LAUNCH") is True else _resolve_enum_opt("AGY_BRIDGE_BROWSER_POLICY", "browser_policy", normalize_browser_policy, DEFAULT_BROWSER_POLICY, cfg, se)
def resolve_trigger_sensitivity(cfg: Optional[Mapping[str, Any]] = None, env: Optional[Mapping[str, str]] = None) -> str:
    return _resolve_enum_opt("AGY_BRIDGE_TRIGGER_SENSITIVITY", "trigger_sensitivity", normalize_trigger_sensitivity, DEFAULT_TRIGGER_SENSITIVITY, cfg, env)
def effective_no_launch(cfg: Optional[Mapping[str, Any]] = None, env: Optional[Mapping[str, str]] = None) -> bool:
    se = os.environ if env is None else env
    return _env_flag(se, "AGY_BRIDGE_NO_LAUNCH") is True or resolve_browser_policy(cfg=cfg, env=se) == "existing-only"
def resolve_max_concurrent_bg_jobs(*, cfg: Optional[Mapping[str, Any]] = None) -> int:
    sc = cfg if isinstance(cfg, Mapping) else load_guard_config_file(guard_config_path())
    return v if (v := _clamp(sc.get("max_concurrent_bg_jobs"), int, MIN_CONCURRENT_BG_JOBS, MAX_CONCURRENT_BG_JOBS)) is not None else DEFAULT_MAX_CONCURRENT_BG_JOBS
def resolve_launch_pace_seconds(explicit: Optional[float] = None, *, cfg: Optional[Mapping[str, Any]] = None, env: Optional[Mapping[str, str]] = None) -> float:
    se, sc = (os.environ if env is None else env), (cfg if isinstance(cfg, Mapping) else load_guard_config_file(guard_config_path()))
    return next((v for r in (explicit, se.get("AGY_BRIDGE_LAUNCH_PACE_SECONDS"), sc.get("launch_pace_seconds")) if (v := _clamp(r, float, MIN_LAUNCH_PACE_SECONDS, MAX_LAUNCH_PACE_SECONDS)) is not None), DEFAULT_LAUNCH_PACE_SECONDS)
def load_autopilot_config() -> Dict[str, Any]:
    """Load merged autopilot + guard config from ~/.config/agy-gemini-bridge/guard.json."""
    cp = guard_config_path()
    raw, cfg = load_guard_config_file(cp), load_guard_config_normalized(cp, env=os.environ)
    if raw.get("response_cache_ttl_s") is None: cfg["response_cache_ttl_s"] = DEFAULT_AUTOPILOT_CONFIG["response_cache_ttl_s"]
    return cfg
def is_heavy_request(model: Optional[str] = None, thinking: Optional[str] = None) -> bool:
    lm, lt = _s(model).lower(), _s(thinking).lower()
    return ("neon" in lm) or (lt == "xhigh") or ("carbon" in lm and lt in ("high", "xhigh"))
def _flatten_files_list(raw_files: Any) -> Optional[List[str]]:
    if not raw_files: return None
    out: List[str] = []
    def _walk(item: Any) -> None:
        if isinstance(item, str): out.extend(p.strip() for p in item.split(",") if p.strip())
        elif isinstance(item, (list, tuple, set)):
            for sub in item: _walk(sub)
        elif item is not None and (s := _s(item)): out.append(s)
    _walk(raw_files)
    return out or None

def compute_volume_aware_timeout(base_timeout_s: int, *, files: Optional[Sequence[str]] = None, project: Optional[str] = None) -> int:
    """Add +60s per 64 KiB beyond 64 KiB of attached local files, clamped to [10, 900]."""
    base = max(10, min(MAX_JOB_TIMEOUT_SECONDS, int(base_timeout_s)))
    if not (flat := _flatten_files_list(files)): return base
    base_dir = None
    if _s(project):
        with contextlib.suppress(OSError): base_dir = Path(_s(project)).expanduser().resolve()
    total_bytes, seen = 0, set()
    for raw in flat:
        with contextlib.suppress(OSError):
            p = Path(raw).expanduser()
            p = p.resolve() if p.is_absolute() else ((base_dir / p) if base_dir is not None else p.resolve())
            if str(p) not in seen and p.is_file():
                seen.add(str(p))
                total_bytes += int(p.stat().st_size)
    return base if total_bytes <= 65536 else max(10, min(MAX_JOB_TIMEOUT_SECONDS, base + ((total_bytes - 1) // 65536) * 60))
def resolve_model_routing(cfg: Mapping[str, Any], *, task_type: str = "research", files: Optional[Sequence[str]] = None, diff: bool = False, model: Optional[str] = None, thinking: Optional[str] = None, source: str = "mcp_background") -> Tuple[str, str, int]:
    """Resolve (model, thinking, default_timeout_s) from task tier and explicit overrides."""
    is_fast_util = _s(task_type).lower() in FAST_UTILITY_TASK_TYPES
    is_pa = (not is_fast_util) and bool(files or diff or task_type in PLAN_AUDIT_TASK_TYPES)
    is_ex = (not is_fast_util) and (not is_pa) and (task_type in EXECUTION_TASK_TYPES)
    tk = "heavy" if is_pa else ("execution" if is_ex else "everyday")
    tm = "4 Hydrogen" if is_fast_util else str(cfg.get(f"default_{tk}_model") or "4 Neon")
    tt = "High" if is_fast_util else str(cfg.get(f"default_{tk}_thinking") or "XHigh")
    rm, rt = _s(model), _s(thinking)
    em = rm or tm
    et = rt or (str(cfg.get("default_heavy_thinking") or "XHigh") if "neon" in rm.lower() else ("High" if "hydrogen" in rm.lower() else ("Low" if "carbon" in rm.lower() else tt)) if rm else tt)
    lm, lt, fd = em.lower(), et.lower(), bool(files or diff)
    if is_fast_util and ("carbon" not in lm) and not is_heavy_request(em, et):
        return em, et, 240
    bridge_mod = _try_import("bridge")
    if bridge_mod is not None and hasattr(bridge_mod, "resolve_default_timeout_s"):
        return em, et, int(bridge_mod.resolve_default_timeout_s(em, et, files_or_diff=fd, is_heavy_task=is_pa, is_exec_task=is_ex))
    if "carbon" in lm:
        if lt in ("high", "xhigh", "extra high", "extra-high"):
            return em, et, 420
        if lt == "medium":
            return em, et, 300
        return em, et, (360 if fd else 180)
    if "neon" in lm or lt in ("xhigh", "extra high", "extra-high"):
        return em, et, 420
    if (is_heavy_request(em, et) and (lt in ("high", "xhigh") or fd)) or (fd and (lt in ("high", "xhigh") or "neon" in lm)):
        return em, et, 360
    return em, et, (240 if (is_pa or is_ex or "neon" in lm or "hydrogen" in lm) else 180)
@contextlib.contextmanager
def _sidecar_flock(lock_path: Path, *, timeout_s: Optional[float] = None) -> Iterator[None]:
    _ensure_secure_dir(lock_path.parent)
    if fcntl is None:
        yield
        return
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        with contextlib.suppress(OSError): os.chmod(lock_path, 0o600)
        if timeout_s is None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        else:
            dl = time.monotonic() + max(0.0, float(timeout_s))
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                        raise
                    if time.monotonic() >= dl:
                        raise TimeoutError(f"Timed out waiting for lock {lock_path}") from exc
                    time.sleep(min(0.02, max(0.002, dl - time.monotonic())))
        try: yield
        finally:
            with contextlib.suppress(OSError): fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        with contextlib.suppress(OSError): os.close(fd)
@contextlib.contextmanager
def _guard_config_lock(cfg_path: Optional[Path] = None) -> Iterator[None]:
    target = cfg_path if cfg_path is not None else guard_config_path()
    with _sidecar_flock(target.with_name(target.name + ".lock")): yield
def save_guard_config_patch(patch: Dict[str, Any]) -> Dict[str, Any]:
    """Atomically patch guard.json under exclusive lock, failing closed on corruption."""
    cfg_path = guard_config_path()
    with _guard_config_lock(cfg_path):
        existing: Dict[str, Any] = {}
        if os.path.lexists(cfg_path):
            try: raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError(f"Refusing to overwrite corrupted guard.json at {cfg_path}: {type(exc).__name__}: {exc}") from exc
            if not isinstance(raw, dict): raise ValueError(f"Refusing to overwrite corrupted guard.json at {cfg_path}: expected JSON object, got {type(raw).__name__}")
            existing = dict(raw)
        existing.update(patch)
        _atomic_write_json(cfg_path, existing)
        return existing
def resolve_relay_socket_path() -> Path:
    return Path(es).expanduser().resolve() if (es := _s(os.environ.get("AGY_BRIDGE_RELAY_SOCK"))) else resolve_bridge_root().parent / "relay.sock"

def probe_warm_daemon(socket_path: Optional[Path] = None, *, timeout_s: Optional[float] = None, want_status: bool = False) -> Tuple[bool, Dict[str, Any]]:
    """Ultra-fast AF_UNIX ping/status probe against WarmPoolDaemon (<5ms for ping)."""
    sock_path = Path(socket_path) if socket_path else resolve_relay_socket_path()
    if not sock_path.exists(): return False, {"running": False, "socket_path": str(sock_path)}
    eff_t = float(timeout_s) if timeout_s is not None else (0.60 if want_status else 0.10)
    try:
        with contextlib.closing(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)) as sock:
            sock.settimeout(eff_t)
            sock.connect(str(sock_path))
            sock.sendall((json.dumps({"op": "status" if want_status else "ping"}, separators=(",", ":")) + "\n").encode("utf-8"))
            buf = bytearray()
            while len(buf) < 65536 and (chunk := sock.recv(4096)):
                buf.extend(chunk)
                if b"\n" in chunk: break
            line = bytes(buf).split(b"\n", 1)[0].decode("utf-8", errors="replace").strip()
            if line and isinstance(data := json.loads(line), dict) and data.get("ok"):
                return True, {"running": True, "socket_path": str(sock_path), **data}
            return False, {"running": False, "socket_path": str(sock_path)}
    except Exception as exc: return False, {"running": False, "socket_path": str(sock_path), "error": type(exc).__name__}
def trigger_background_warm_daemon(*, force: bool = False, pool_size: Optional[int] = None, bridge_root: Optional[str] = None) -> Dict[str, Any]:
    """Non-blockingly spawn `agy-bridge --no-sync daemon start` in background with debounce."""
    if _env_bool("AGY_BRIDGE_AUTO_WARM") is False: return {"started": False, "skipped": True, "reason": "auto_warm_disabled"}
    if effective_no_launch(): return {"started": False, "skipped": True, "reason": "browser_policy_existing_only"}
    if (ai := probe_warm_daemon(timeout_s=0.06))[0]: return {"started": False, "already_running": True, "daemon": ai[1]}
    db_file, now = cache_root_dir() / ".warm_debounce", time.time()
    if not force and db_file.is_file():
        with contextlib.suppress(OSError):
            if 0 <= (age := now - db_file.stat().st_mtime) < WARM_DEBOUNCE_SECONDS:
                return {"started": False, "already_running": False, "debounced": True, "age_s": round(age, 2)}
    with contextlib.suppress(OSError):
        _ensure_secure_dir(cache_root_dir())
        db_file.write_text(f"{now:.3f}\n", encoding="utf-8")
    if not (bridge_py := _REPO_ROOT / "bridge.py").is_file(): return {"started": False, "error": f"bridge.py not found at {bridge_py}"}
    cmd = [sys.executable, "-B", str(bridge_py), "--no-sync"] + (["--bridge-root", str(bridge_root)] if bridge_root else []) + ["daemon", "start"] + (["--pool-size", str(int(pool_size))] if pool_size is not None else [])
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True, env={**os.environ, "AGY_DISABLE_BRIDGE_GUARD_HOOK": "1"})
        with _SPAWNED_WORKER_PIDS_LOCK:
            _SPAWNED_PROCS.append(proc)
        _reap_spawned_procs()
        return {"started": True, "already_running": False, "launcher_pid": proc.pid}
    except Exception as exc: return {"started": False, "error": f"{type(exc).__name__}: {exc}"}
def read_local_llm_health_cached(cfg: Optional[Mapping[str, Any]] = None) -> Tuple[bool, Dict[str, Any]]:
    """Read cached local :11435 health strictly from disk via pool_router (ZERO live network sockets)."""
    eff_cfg = cfg if cfg is not None else load_autopilot_config()
    llm_url = _s(eff_cfg.get("local_llm_url") or DEFAULT_AUTOPILOT_CONFIG["local_llm_url"])
    ttl_s = float(_clamp(eff_cfg.get("local_llm_health_ttl_s", 180), float, 1.0, 3600.0) or 180.0)
    if (pr := _try_import("pool_router")) is not None and hasattr(pr, "probe_local_llm_cached"):
        with contextlib.suppress(Exception):
            return pr.probe_local_llm_cached(llm_url=llm_url, ttl_s=ttl_s, allow_live_probe=False)
    return False, {"healthy": False, "cached": False, "reason": "pool_router_unavailable"}
def extract_explicit_existing_files(prompt: str, cwd: Optional[str] = None, max_files: int = 8, max_total_bytes: int = 262144) -> List[str]:
    """Resolve real readable repo-relative files explicitly mentioned in a prompt."""
    cleaned = _URL_STRIP_RE.sub(" ", str(prompt or ""))
    if not cleaned.strip() or max_files <= 0 or max_total_bytes <= 0 or not (matches := list(_EXPLICIT_FILE_TOKEN_RE.finditer(cleaned))):
        return []
    try: base_dir = Path(_s(cwd)).expanduser().resolve() if _s(cwd) else Path.cwd().resolve()
    except OSError: return []
    if not base_dir.is_dir(): return []
    resolved, seen, total_bytes = [], set(), 0
    for m in matches:
        tok = m.group(0).strip().strip("`\"'(),;:")
        if not tok or tok.startswith("~"): continue
        with contextlib.suppress(OSError, ValueError):
            cp = Path(tok)
            full = resolve_path_safe(cp if cp.is_absolute() else (base_dir / cp), (base_dir,))
            rel = full.relative_to(base_dir).as_posix()
            if rel and rel != "." and rel not in seen and not _SENSITIVE_FILE_BASENAME_RE.search(full.name) and full.is_file() and os.access(str(full), os.R_OK):
                sz = int(full.stat().st_size)
                if 0 < sz <= max_total_bytes and total_bytes + sz <= max_total_bytes:
                    seen.add(rel)
                    resolved.append(rel)
                    total_bytes += sz
                    if len(resolved) >= max_files: break
    return resolved

def compact_result_for_reingest(result_text: str, result_path: Optional[str] = None, *, max_chars: int = 6000, mode: str = "structured_digest") -> Dict[str, Any]:
    """Compact oversized bridge output for AGY re-ingestion while preserving disk archive."""
    raw, eff_mode = str(result_text or ""), _s(mode or "structured_digest").lower()
    orig_len = len(raw)
    if eff_mode == "full" or orig_len <= max_chars:
        return {"text": raw, "compacted": False, "original_chars": orig_len, "compacted_chars": orig_len, "saved_chars": 0, "headings": [], "filler_chars_removed": 0}
    if (pp := _try_import("prompt_presets")) is not None and hasattr(pp, "compact_for_agy_reingest"):
        with contextlib.suppress(Exception):
            if isinstance(res := pp.compact_for_agy_reingest(raw, result_path=result_path, max_chars=max_chars, mode=eff_mode), dict) and isinstance(res.get("text"), str):
                return res
    ptr = f"\n\n[Full output archived at {result_path}]" if result_path else "\n\n[Output truncated for re-ingestion]"
    comp = raw[: max(200, max_chars - len(ptr))].rstrip() + ptr
    return {"text": comp, "compacted": True, "original_chars": orig_len, "compacted_chars": len(comp), "saved_chars": max(0, orig_len - len(comp)), "headings": [], "filler_chars_removed": 0}
def _resolve_existing_attached_bg_dispatch(eff_pol: str, *, explicit: Optional[bool] = None, cfg: Optional[Mapping[str, Any]] = None) -> bool:
    if explicit is not None:
        return bool(explicit)
    if (eb := _env_bool("AGY_BRIDGE_EXISTING_ATTACHED_BG_DISPATCH")) is not None:
        return eb
    raw_cfg = cfg if cfg is not None else load_guard_config_file(guard_config_path())
    raw_att = raw_cfg.get("existing_attached_bg_dispatch")
    return bool(raw_att) if raw_att is not None else (eff_pol == "existing-first")

def is_safe_for_background_predispatch(prompt: str, *, tier: str, max_chars: int = 4000, browser_policy: Optional[str] = None, daemon_alive: Optional[bool] = None, existing_attached_bg_dispatch: Optional[bool] = None, cfg: Optional[Mapping[str, Any]] = None) -> Tuple[bool, str]:
    ok, reason = is_safe_for_background_predispatch_common(prompt, tier=tier, max_chars=max_chars)
    if not ok: return False, reason
    if _LOCAL_IMPERATIVE_CONTEXT_RE.search(_URL_STRIP_RE.sub(" ", str(prompt or ""))): return False, "references_local_context"
    eff_pol = normalize_browser_policy(browser_policy) if browser_policy is not None else resolve_browser_policy(cfg=cfg)
    if eff_pol != "warm-pool":
        if not _resolve_existing_attached_bg_dispatch(eff_pol, explicit=existing_attached_bg_dispatch, cfg=cfg):
            return False, "existing_chrome_policy"
        return (True, "eligible") if probe_existing_chrome_ready(timeout_s=0.05, cfg=cfg)[0] else (False, "existing_chrome_not_ready")
    return (False, "daemon_not_running") if (daemon_alive is False or (daemon_alive is None and not probe_warm_daemon(want_status=False, timeout_s=0.06)[0])) else (True, "eligible")
def _plan(dispatch: bool, reason: str, files: Sequence[str] = (), *vals: Any, extra: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {"dispatch": dispatch, "tier": vals[0] if vals else None, "pool": vals[1] if vals else None, "files": list(files), "reason": reason}
    if dispatch:
        out.update(zip(("tier", "pool", "mode", "model", "thinking", "task_type", "preset", "compact"), vals))
        if extra: out.update(extra)
    return out
def detect_wish_patch_intent(prompt: str, files: Sequence[str] = ()) -> bool:
    """Return True when prompt requests refactoring, unit-test generation, or doc drafting over >=1 resolved file."""
    if not files or not (text := _s(prompt)):
        return False
    return bool(_WISH_PATCH_TEST_REFACTOR_RE.search(text) or _WISH_PATCH_DOC_RE.search(text))

def _resolve_git_repo_paths(
    cwd: Optional[str],
    git_args: Sequence[str],
    extract_tok: Callable[[str], Optional[str]],
    *,
    max_files: int,
    max_total_bytes: int,
    timeout_s: float,
) -> List[str]:
    if not cwd or max_files <= 0 or max_total_bytes <= 0:
        return []
    try:
        base_dir = Path(_s(cwd)).expanduser().resolve()
    except OSError:
        return []
    if not base_dir.is_dir():
        return []
    git_root = next((p for p in (base_dir, *base_dir.parents) if (p / ".git").exists()), None)
    if git_root is None:
        return []
    try:
        proc = _run_git(git_root, git_args, timeout=max(0.01, float(timeout_s)))
    except Exception:
        return []
    if proc.returncode != 0 or not proc.stdout:
        return []
    resolved, seen, total_bytes = [], set(), 0
    for ln in proc.stdout.splitlines():
        tok = extract_tok(ln)
        if not tok or not _SOURCE_FILE_SUFFIX_RE.search(tok):
            continue
        with contextlib.suppress(OSError, ValueError):
            full = resolve_path_safe(git_root / tok, (git_root,))
            rel = full.relative_to(base_dir).as_posix()
            if (
                rel and rel != "." and rel not in seen
                and not _SENSITIVE_FILE_BASENAME_RE.search(full.name)
                and not full.name.endswith((".lock", "-lock.json", "-lock.yaml"))
                and full.is_file() and os.access(str(full), os.R_OK)
            ):
                sz = int(full.stat().st_size)
                if 0 < sz <= max_total_bytes and total_bytes + sz <= max_total_bytes:
                    seen.add(rel)
                    resolved.append(rel)
                    total_bytes += sz
                    if len(resolved) >= max_files:
                        break
    return resolved

def _resolve_dirty_git_files(cwd: Optional[str], max_files: int = 3, max_total_bytes: int = 262144, timeout_s: float = 0.25) -> List[str]:
    def _dirty_tok(ln: str) -> Optional[str]:
        if len(ln) < 4:
            return None
        xy, raw_p = ln[:2], ln[3:].strip()
        if "D" in xy or xy in ("??", "!!") or not any(c in ("M", "A", "R", "C") for c in xy):
            return None
        if "R" in xy and " -> " in raw_p:
            raw_p = raw_p.split(" -> ", 1)[1].strip()
        return raw_p.strip("\"") or None
    return _resolve_git_repo_paths(cwd, ["status", "--porcelain", "--untracked-files=no"], _dirty_tok, max_files=max_files, max_total_bytes=max_total_bytes, timeout_s=timeout_s)

def _resolve_recent_repo_files(cwd: Optional[str], max_files: int = 3, max_total_bytes: int = 262144, timeout_s: float = 0.20) -> List[str]:
    """Resolve up to max_files recent committed source files from git log without failing on non-git dirs."""
    return _resolve_git_repo_paths(cwd, ["log", "-n", "3", "--name-only", "--pretty=format:"], lambda ln: ln.strip().strip("\"") or None, max_files=max_files, max_total_bytes=max_total_bytes, timeout_s=timeout_s)

def evaluate_predispatch_plan(prompt: str, *, tier: str = "everyday", cwd: Optional[str] = None, cfg: Optional[Mapping[str, Any]] = None, local_llm_healthy: bool = False, chrome_ready: bool = False, daemon_alive: bool = False, repo_planning: bool = False, execution_writing: bool = False, task_type: Optional[str] = None, model: Optional[str] = None, thinking: Optional[str] = None) -> Dict[str, Any]:
    """Evaluate 3-tier background pre-dispatch plan with zero live network sockets."""
    eff_cfg, text = ({**DEFAULT_AUTOPILOT_CONFIG, **dict(cfg)} if cfg is not None else load_autopilot_config()), _s(prompt)
    if cfg is None or "existing_attached_bg_dispatch" not in cfg:
        eff_cfg["existing_attached_bg_dispatch"] = _resolve_existing_attached_bg_dispatch(resolve_browser_policy(cfg=eff_cfg), cfg=cfg)
    if bad := next((r for c, r in ((not text, "empty_prompt"), (not eff_cfg.get("autopilot", True), "autopilot_off"), (not eff_cfg.get("background_dispatch", True), "bg_dispatch_disabled"), (bool(_INLINE_SECRET_RE.search(text)), "possible_inline_secret")) if c), None):
        return _plan(False, bad)
    scan_text, files = _URL_STRIP_RE.sub(" ", text), extract_explicit_existing_files(text, cwd=cwd)
    if hit := next((r for r, p in _SAFETY_R4[1:3] if p.search(scan_text)), None): return _plan(False, hit, files)
    if _BARE_SESSION_REF_RE.match(scan_text.strip()): return _plan(False, "session_referential", files)
    has_imp_local = bool(_LOCAL_IMPERATIVE_CONTEXT_RE.search(scan_text))
    has_local, compact = bool(_LOCAL_CONTEXT_HINT_RE.search(scan_text) or has_imp_local), bool(eff_cfg.get("compact_output_default", True))
    tiers = [t.lower() for t in _dedup_strs(eff_cfg.get("predispatch_tiers")) if t.lower() in VALID_PREDISPATCH_TIERS] or list(VALID_PREDISPATCH_TIERS)
    norm_tier, eff_tt, allow_lh = _s(tier or "everyday").lower(), _s(task_type or ("content-draft" if execution_writing else "research")), bool(eff_cfg.get("allow_local_heavy_fallback", False))
    has_mut = bool(_SAFETY_R4[0][1].search(scan_text))
    wp_test_ref = bool(_WISH_PATCH_TEST_REFACTOR_RE.search(scan_text))
    wp_doc = bool(_WISH_PATCH_DOC_RE.search(scan_text))
    strong_research = bool(repo_planning or _s(task_type).lower() in ("research", "architecture", "blind-audit") or _RESEARCH_AUDIT_INTENT_RE.search(scan_text))
    if not files and norm_tier in ("heavy", "heavy_explicit") and (strong_research or wp_test_ref or wp_doc) and cwd:
        files = _resolve_dirty_git_files(cwd, max_files=3, timeout_s=0.25) or _resolve_recent_repo_files(cwd, max_files=3, timeout_s=0.20)
    if has_mut and not files and not strong_research:
        return _plan(False, "mutation_intent", files)
    if has_mut and eff_tt not in ("research", "architecture", "blind-audit"):
        eff_tt = "architecture" if repo_planning else "research"
    mut_extra = {"read_only_scoped": True, "prompt": f"Read-only analysis scoped to {', '.join(files)}: {text}" if files else f"Read-only analysis: {text}"} if has_mut else None
    heavy_a = bool(repo_planning or eff_tt in PLAN_AUDIT_TASK_TYPES or norm_tier == "heavy_explicit" or (norm_tier == "heavy" and not allow_lh))

    if bool(eff_cfg.get("local_llm_auto", True)) and local_llm_healthy and len(text) <= int(eff_cfg.get("local_llm_max_chars", 6000) or 6000) and not files and not has_local and (norm_tier in ("everyday", "research") or allow_lh) and not heavy_a:
        return _plan(True, "local_llm_fast_predispatch", (), "local", "local-llm", "local-llm", str(eff_cfg.get("local_llm_model") or DEFAULT_AUTOPILOT_CONFIG["local_llm_model"]), "Low", "research", None, compact, extra=mut_extra)
    if not (chrome_ready or daemon_alive):
        local_block = (has_imp_local or (norm_tier != "heavy" and has_local)) and not files
        return _plan(False, "references_local_context" if local_block else ("daemon_not_running" if resolve_browser_policy(cfg=eff_cfg) == "warm-pool" else ("existing_chrome_not_ready" if eff_cfg.get("existing_attached_bg_dispatch", False) else "existing_chrome_policy")))

    def _pre_think(cfg_val: Any) -> str:
        return str(thinking or ("High" if (model and "hydrogen" in model.lower()) else (cfg_val or "XHigh")))
    ev_m = str(model or eff_cfg.get("default_execution_model" if execution_writing else "default_everyday_model") or "4 Neon")
    ev_t = _pre_think(eff_cfg.get("default_execution_thinking" if execution_writing else "default_everyday_thinking"))
    bg_max = int(eff_cfg.get("bg_dispatch_max_chars", 4000) or 4000)
    if norm_tier == "everyday" and "everyday" in tiers and len(text) <= bg_max and not files and not has_local:
        fast_m = ev_m if (model or repo_planning) else "4 Hydrogen"
        fast_t = ev_t if (model or repo_planning) else str(thinking or "High")
        return _plan(True, "everyday_web_predispatch", (), "everyday", "web-gemini", "auto", fast_m, fast_t, eff_tt, None, compact, extra=mut_extra)
    if norm_tier == "research" and "research" in tiers and not files and not has_local and len(text) <= 12000:
        if model or repo_planning:
            rm = str(model or (eff_cfg.get("default_heavy_model") if repo_planning else ev_m) or "4 Neon")
            rt = _pre_think(eff_cfg.get("default_heavy_thinking") if repo_planning else ev_t)
        else:
            rm, rt = "4 Hydrogen", str(thinking or "High")
        rtt = "architecture" if (repo_planning or eff_tt == "architecture") else eff_tt
        return _plan(True, "research_self_contained_predispatch", (), "research", "web-gemini", "auto", rm, rt, rtt, "wish-plan" if rtt == "architecture" else None, compact, extra=mut_extra)
    if "heavy_explicit" in tiers and files and norm_tier != "none":
        r_set, r_names = set(files), {Path(f).name for f in files}
        if not [mf for m in _LOCAL_CONTEXT_FILE_EXT_RE.finditer(scan_text) if (mf := m.group(0).strip().lstrip("./")) not in r_set and Path(mf).name not in r_names and _SENSITIVE_FILE_BASENAME_RE.search(Path(mf).name)]:
            is_wp = detect_wish_patch_intent(text, files) and _s(task_type).lower() != "blind-audit"
            if is_wp:
                htt = str(task_type or ("content-draft" if (wp_doc and not wp_test_ref) else "architecture"))
                hm, ht, hpreset = str(model or eff_cfg.get("default_heavy_model") or "4 Neon"), _pre_think(eff_cfg.get("default_heavy_thinking")), "wish-patch"
                hrsn = "heavy_wish_patch_predispatch"
            else:
                htt = str(task_type or ("architecture" if repo_planning else "research"))
                if has_mut and htt not in ("research", "architecture", "blind-audit"): htt = "architecture" if repo_planning else "research"
                hm, ht = str(model or eff_cfg.get("default_heavy_model") or "4 Neon"), _pre_think(eff_cfg.get("default_heavy_thinking"))
                hpreset, hrsn = ("wish-audit" if htt == "blind-audit" else None), "heavy_explicit_files_predispatch"
            wp_extra = ({"read_only_scoped": True} if (is_wp and has_mut) else mut_extra)
            return _plan(True, hrsn, files, "heavy_explicit", "web-gemini", "auto", hm, ht, htt, hpreset, compact, extra=wp_extra)
    if "heavy_explicit" in tiers and norm_tier == "heavy" and not files and not has_imp_local and not has_mut and strong_research and 12 <= len(text) <= 12000:
        htt = str(task_type or ("architecture" if repo_planning else "research"))
        if has_mut and htt not in ("research", "architecture", "blind-audit"): htt = "architecture" if repo_planning else "research"
        hm, ht = str(model or eff_cfg.get("default_heavy_model") or "4 Neon"), _pre_think(eff_cfg.get("default_heavy_thinking"))
        return _plan(True, "heavy_self_contained_predispatch", (), "heavy_explicit", "web-gemini", "auto", hm, ht, htt, "wish-audit" if htt == "blind-audit" else None, compact, extra=mut_extra)
    return _plan(False, "references_local_context" if has_local else ("mutation_intent" if (has_mut and not files) else ("exceeds_max_chars" if len(text) > bg_max else "not_eligible")), files)

def _job_file_path(job_id: str) -> Path:
    if not (safe_id := re.sub(r"[^A-Za-z0-9_-]+", "", str(job_id or ""))[:64]): raise ValueError("Invalid job_id")
    return jobs_dir() / f"{safe_id}.json"
def _read_job_file(path: Path) -> Optional[Dict[str, Any]]:
    for attempt in range(3):
        try: return data if isinstance(data := json.loads(path.read_text(encoding="utf-8")), dict) else None
        except (json.JSONDecodeError, ValueError):
            if attempt < 2 and path.exists():
                time.sleep(0.005)
                continue
            return None
        except Exception: return None
    return None
@contextlib.contextmanager
def _jobs_dir_lock(jobs_root: Optional[Path] = None) -> Iterator[None]:
    with _sidecar_flock((jobs_root if jobs_root is not None else jobs_dir()) / ".jobs.lock"): yield
def _mutate_job(job_path: Path, mutator: Callable[[Dict[str, Any]], Any], fallback_record: Optional[Dict[str, Any]] = None, *, lock_timeout_s: Optional[float] = None) -> Dict[str, Any]:
    """Atomically read, mutate, enforce monotonic transitions, and write job JSON under <job_id>.lock."""
    with _sidecar_flock(job_path.with_suffix(".lock"), timeout_s=lock_timeout_s):
        disk_rec = _read_job_file(job_path)
        if disk_rec is None and fallback_record is None: raise FileNotFoundError(f"Job record missing or unreadable: {job_path}")
        snap = copy.deepcopy(base := copy.deepcopy(disk_rec if disk_rec is not None else fallback_record))
        mutator(base)
        ps, ns = str(snap.get("status") or ""), str(base.get("status") or "")
        retry_bump = int(base.get("retry_count") or 0) > int(snap.get("retry_count") or 0)
        if ps and ps != ns and (ps in _TERMINAL_JOB_STATUSES or (ps == "running" and ns == "queued" and not retry_bump)): base = snap
        if disk_rec is None or base != snap: _atomic_write_json(job_path, base)
        return base
def _is_bare_or_missing_chat_url(url: Any) -> bool:
    base = _s(url).split("?", 1)[0].split("#", 1)[0].rstrip("/")
    return not base or base == "/app" or base.endswith("/app")
def _populate_chat_url_from_sidecar(job: Dict[str, Any], job_path: Path) -> None:
    if not _is_bare_or_missing_chat_url(job.get("chat_url")): return
    with contextlib.suppress(OSError):
        if (sc := job_path.with_suffix(".chat_url")).is_file():
            for ln in sc.read_text(encoding="utf-8", errors="replace").splitlines():
                if s := ln.strip():
                    if not _is_bare_or_missing_chat_url(s) or not _s(job.get("chat_url")): job["chat_url"] = s
                    return
def _worker_env_vars(job_record: Mapping[str, Any], job_path: Path) -> Dict[str, str]:
    is_bg_low = _s(job_record.get("caller_kind")).lower() in ("swarm_sidecar", "sidecar", "background", "batch", "prefetch") or _s(job_record.get("source")).lower().startswith("swarm_sidecar")
    return {
        "AGY_DISABLE_BRIDGE_GUARD_HOOK": "1",
        "AGY_BRIDGE_CHAT_URL_FILE": str(job_path.with_suffix(".chat_url")),
        "AGY_BRIDGE_HARNESS_LOCK_TIMEOUT": _s(os.environ.get("AGY_BRIDGE_HARNESS_LOCK_TIMEOUT")) or "30",
        **({"AGY_BRIDGE_SLOT_PRIORITY": "1"} if is_bg_low and not _s(os.environ.get("AGY_BRIDGE_SLOT_PRIORITY")) else {}),
        **{k: v for f, k in _CORR_FIELDS if (v := _s(job_record.get(f)))},
    }
@contextlib.contextmanager
def _scoped_worker_env(job_record: Mapping[str, Any], job_path: Path) -> Iterator[None]:
    desired = _worker_env_vars(job_record, job_path)
    prev = {k: os.environ.get(k) for k in desired}
    os.environ.update(desired)
    try: yield
    finally:
        for k, v in prev.items(): os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
def _proc_stat_state(pid: int, *, proc_root: str = "/proc") -> Optional[str]:
    with contextlib.suppress(OSError, ValueError):
        raw = Path(proc_root, str(int(pid)), "stat").read_text(encoding="utf-8", errors="replace")
        rp = raw.rfind(")")
        if rp >= 0 and (rest := raw[rp + 1 :].split()):
            return rest[0].strip()
    return None
def pid_alive(pid: Any, start_ticks: Optional[str] = None, *, proc_root: str = "/proc") -> bool:
    if not (isinstance(pid, int) and not isinstance(pid, bool) and pid > 0):
        return False
    if not _pid_alive(pid):
        return False
    if _proc_stat_state(pid, proc_root=proc_root) == "Z":
        return False
    return pid_alive_exact(pid, start_ticks, proc_root=proc_root)
def _job_pid_alive(pid: Any, start_ticks: Optional[str] = None) -> bool:
    return pid_alive(pid, start_ticks)
def is_browser_harness_lock_busy(bridge_root: Optional[Path] = None) -> bool:
    return _is_flock_held(resolve_bridge_root(bridge_root) / "00_STATE" / "browser_harness.lock")

def _probe_browser_slot_locks_fast(bridge_root: Optional[Path] = None, max_slots: Optional[int] = None, max_heavy_slots: Optional[int] = None) -> Dict[str, Any]:
    k = resolve_max_parallel_tabs(explicit=max_slots)
    h = resolve_max_heavy_tabs(explicit=max_heavy_slots, max_slots=k)
    state_dir = resolve_bridge_root(bridge_root) / "00_STATE"
    legacy, sdir = _is_flock_held(state_dir / "browser_harness.lock"), state_dir / "browser_slots"
    busy, h_busy = [i for i in range(k) if _is_flock_held(sdir / f"slot_{i}.lock")], [i for i in range(h) if _is_flock_held(sdir / f"heavy_{i}.lock")]
    return {
        "max_slots": k, "busy_slots": len(busy), "free_slots": 0 if legacy else max(0, k - len(busy)), "busy_slot_ids": busy, "legacy_lock_held": legacy,
        "all_busy": legacy or len(busy) >= k, "max_heavy_slots": h, "heavy_busy_slots": len(h_busy), "heavy_free_slots": 0 if legacy else max(0, h - len(h_busy)),
        "heavy_busy_slot_ids": h_busy, "heavy_all_busy": legacy or len(h_busy) >= h,
    }

def get_browser_slot_pool_status(bridge_root: Optional[Path] = None, max_slots: Optional[int] = None, max_heavy_slots: Optional[int] = None) -> Dict[str, Any]:
    """Non-blocking probe of legacy browser_harness.lock, slot locks, and optional heavy-tab pool."""
    k, root = resolve_max_parallel_tabs(explicit=max_slots), resolve_bridge_root(bridge_root)
    h = resolve_max_heavy_tabs(explicit=max_heavy_slots, max_slots=k)
    if (wr := _try_import("web_relay")) is not None and callable(rp := getattr(wr, "get_browser_slot_pool_status", None)):
        with contextlib.suppress(Exception):
            if isinstance(res := rp(bridge_root=root, max_slots=k, **({"max_heavy_slots": h} if _supports_kw(rp, "max_heavy_slots") else {})), dict): return dict(res)
    return _probe_browser_slot_locks_fast(bridge_root=root, max_slots=k, max_heavy_slots=h)
_ORIG_GET_BROWSER_SLOT_POOL_STATUS = get_browser_slot_pool_status
def get_browser_slot_summary(bridge_root: Optional[Path] = None, max_slots: Optional[int] = None, max_heavy_slots: Optional[int] = None) -> Dict[str, Any]:
    if "web_relay" in sys.modules or get_browser_slot_pool_status is not _ORIG_GET_BROWSER_SLOT_POOL_STATUS:
        return get_browser_slot_pool_status(bridge_root=bridge_root, max_slots=max_slots, max_heavy_slots=max_heavy_slots)
    return _probe_browser_slot_locks_fast(bridge_root=bridge_root, max_slots=max_slots, max_heavy_slots=max_heavy_slots)
def _is_fn_monkeypatched(mod: Any, attr: str, expected_mod: str) -> bool:
    fn = getattr(mod, attr, None)
    return fn is not None and (type(fn).__module__.startswith("unittest.mock") or hasattr(fn, "assert_called") or getattr(fn, "__module__", None) != expected_mod or getattr(fn, "__name__", None) != attr)

def probe_existing_chrome_ready(timeout_s: float = 0.05, cfg: Optional[Mapping[str, Any]] = None, *, bridge_root: Optional[Path] = None, cdp_url: Optional[str] = None, is_heavy: bool = False) -> Tuple[bool, Dict[str, Any]]:
    """Fast fail-closed check for an attached Chrome DevTools port + free slot."""
    eff_t = max(0.002, min(1.0, float(timeout_s)))
    try:
        eff_cfg = cfg if cfg is not None else load_autopilot_config()
        max_tabs = resolve_max_parallel_tabs(cfg=eff_cfg, env=os.environ)
        slots = get_browser_slot_summary(bridge_root=bridge_root, max_slots=max_tabs, max_heavy_slots=resolve_max_heavy_tabs(max_slots=max_tabs, cfg=eff_cfg, env=os.environ))
        if not isinstance(slots, dict): return False, {"ready": False, "reason": "invalid_slot_summary"}
        legacy, raw_eff = bool(slots.get("legacy_lock_held", False)), slots.get("effective_max_slots")
        eff_max = int(raw_eff) if raw_eff is not None else int(slots.get("max_slots") or max_tabs)
        busy = eff_max if legacy else int(slots.get("busy_slots") or 0)
        base = {"busy_slots": busy, "max_parallel_tabs": eff_max, "free_slots": max(0, eff_max - busy), "slot_summary": slots}
        if legacy or bool(slots.get("all_busy", False)) or busy >= eff_max or (is_heavy and bool(slots.get("heavy_all_busy", False))): return False, {"ready": False, "reason": "no_free_browser_slot", **base}
        wr = sys.modules.get("web_relay")
        disc = wr.discover_cdp_endpoint(cdp_url=cdp_url or getattr(wr, "DEFAULT_CDP_URL", "http://127.0.0.1:9222"), timeout=eff_t) if (wr is not None and _is_fn_monkeypatched(wr, "discover_cdp_endpoint", "web_relay")) else probe_chrome_devtools_fast(timeout=eff_t, cdp_url=cdp_url)
        if not isinstance(disc, dict): return False, {"ready": False, "reason": "invalid_cdp_discovery"}
        ok = bool(disc.get("reachable", False))
        return ok, {"ready": ok, "reason": "ready" if ok else f"chrome_{disc.get('state') or 'unreachable'}", "chrome_state": disc.get("state"), "source": disc.get("source"), "port": disc.get("port"), **base}
    except Exception as exc: return False, {"ready": False, "reason": f"probe_error:{type(exc).__name__}"}
def _err_stamp(rec: Dict[str, Any], default_err: str) -> None:
    rec.update({"status": "error", "error": rec.get("error") or default_err, "finished_at": _utc_now_iso(), "finished_at_ts": time.time()})
def are_all_browser_slots_busy(bridge_root: Optional[Path] = None, max_slots: Optional[int] = None, *, is_heavy: bool = False, max_heavy_slots: Optional[int] = None, model: Optional[str] = None, thinking: Optional[str] = None) -> bool:
    eff_heavy, eff_slots = bool(is_heavy) or (is_heavy_request(model, thinking) if (model is not None or thinking is not None) else False), resolve_max_parallel_tabs(explicit=max_slots)
    st = get_browser_slot_pool_status(bridge_root=bridge_root, max_slots=eff_slots, **({"max_heavy_slots": resolve_max_heavy_tabs(explicit=max_heavy_slots, max_slots=eff_slots)} if _supports_kw(get_browser_slot_pool_status, "max_heavy_slots") else {}))
    return bool(st.get("all_busy", False)) or (eff_heavy and bool(st.get("heavy_all_busy", False)))

def _read_stderr_tail(stderr_path: Path, max_bytes: int = 2048) -> str:
    with contextlib.suppress(OSError):
        if stderr_path.is_file():
            raw = stderr_path.read_bytes()
            if len(raw) > max_bytes:
                raw = raw[-max_bytes:]
            return raw.decode("utf-8", errors="replace").strip()
    return ""

def _reconcile_job_liveness(job: Dict[str, Any], path: Path) -> Dict[str, Any]:
    if (status := str(job.get("status") or "")) not in ("queued", "running"): return job
    pid, age_s = job.get("pid"), _elapsed_s(time.time(), job.get("created_at_ts"))
    if isinstance(pid, int) and pid > 0 and not _job_pid_alive(pid, job.get("pid_start_ticks")) and age_s > 2.0:
        stail = _read_stderr_tail(path.with_suffix(".stderr"))
        if str(job.get("phase") or "") in _RETRYABLE_WORKER_PHASES and int(job.get("retry_count") or 0) == 0 and not _is_non_retryable_text(job.get("error")):
            retried = _respawn_dead_worker_once(path, job, stail)
            if retried is not None:
                return retried
        def _mark_dead(rec: Dict[str, Any]) -> None:
            if str(rec.get("status") or "") in ("queued", "running") and not _job_pid_alive(rec.get("pid"), rec.get("pid_start_ticks")):
                _err_stamp(rec, "Background bridge worker exited unexpectedly.")
                if stail and not rec.get("stderr_tail"):
                    rec["stderr_tail"] = stail
                _populate_chat_url_from_sidecar(rec, path)
                if (cu := _s(rec.get("chat_url"))) and cu not in str(rec["error"]): rec["error"] = f"{rec['error']} (chat_url={cu})"
        with contextlib.suppress(OSError): return _mutate_job(path, _mark_dead, fallback_record=job)
    elif status == "queued" and age_s > 30.0 and not pid:
        with contextlib.suppress(OSError):
            return _mutate_job(path, lambda rec: _err_stamp(rec, "Background bridge worker failed to start within 30s.") if (str(rec.get("status") or "") == "queued" and not rec.get("pid")) else None, fallback_record=job)
    return job

def _unlink_job_and_sidecars(job_path: Path) -> None:
    for p in (job_path, job_path.with_suffix(".chat_url"), job_path.with_suffix(".stderr"), job_path.with_suffix(".phase")):
        with contextlib.suppress(OSError): p.unlink()
    if fcntl is None or not (lp := job_path.with_suffix(".lock")).exists(): return
    with contextlib.suppress(OSError):
        fd, locked = os.open(str(lp), os.O_RDWR), False
        try:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                lp.unlink()
        finally:
            if locked:
                with contextlib.suppress(OSError): fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
def _scan_job_entries(jdir: Path, prefix: str = "") -> List[Tuple[float, Path]]:
    entries: List[Tuple[float, Path]] = []
    if jdir.is_dir():
        with contextlib.suppress(OSError), os.scandir(jdir) as it:
            for e in it:
                if e.name.endswith(".json") and not e.name.startswith(".") and (not prefix or e.name.startswith(prefix)):
                    with contextlib.suppress(OSError): entries.append((e.stat().st_mtime, Path(e.path)))
    return entries
def _prune_old_jobs() -> None:
    now, keep = time.time(), []
    for mt, p in _scan_job_entries(jobs_dir()):
        _unlink_job_and_sidecars(p) if _elapsed_s(now, mt) > JOB_TTL_SECONDS else keep.append((mt, p))
    if len(keep) > MAX_JOB_FILES:
        keep.sort(key=lambda item: item[0])
        for _, p in keep[: len(keep) - MAX_JOB_FILES]: _unlink_job_and_sidecars(p)
def _summary_job(job: Dict[str, Any]) -> Dict[str, Any]:
    job.pop("result_text", None)
    job.pop("prompt", None)
    return job

def list_jobs(*, limit: int = 20, status_filter: Optional[str] = None, prefix: Optional[str] = None) -> List[Dict[str, Any]]:
    """List background bridge jobs ordered newest-first (summary view, no huge body)."""
    _reap_spawned_procs()
    eff_limit, eff_prefix, records = max(1, int(limit)), _s(prefix), []
    for _, p in sorted(_scan_job_entries(jobs_dir(), prefix=eff_prefix), key=lambda item: item[0], reverse=True):
        if not (job := _read_job_file(p)): continue
        job = _reconcile_job_liveness(job, p)
        if (eff_prefix and not str(job.get("job_id") or "").startswith(eff_prefix)) or (status_filter and str(job.get("status")) != status_filter): continue
        records.append(_summary_job(job))
        if len(records) >= eff_limit: break
    return records
def get_job(job_id: str, *, include_result: bool = True) -> Optional[Dict[str, Any]]:
    _reap_spawned_procs()
    with contextlib.suppress(ValueError):
        if (p := _job_file_path(job_id)).is_file() and (job := _read_job_file(p)):
            job = _reconcile_job_liveness(job, p)
            _populate_chat_url_from_sidecar(job, p)
            return job if include_result else _summary_job(job)
    return None
_ORIG_GET_JOB = get_job
def get_job_status(job_id: str, *, include_result: bool = True) -> Optional[Dict[str, Any]]: return get_job(job_id, include_result=include_result)
def cancel_job(job_id: str) -> Dict[str, Any]:
    try: p = _job_file_path(job_id)
    except ValueError: return {"ok": False, "error": f"Invalid job_id: {job_id!r}"}
    if not p.is_file(): return {"ok": False, "error": f"Job not found: {job_id}"}
    if not (job := _read_job_file(p)): return {"ok": False, "error": f"Corrupted job file: {job_id}"}
    if _is_terminal_job_status(st := str(job.get("status") or "")): return {"ok": True, "job_id": job_id, "status": st, "already_terminal": True}
    updated = _mutate_job(p, lambda rec: rec.update({"status": "cancelled", "finished_at": _utc_now_iso(), "finished_at_ts": time.time(), "error": "Cancelled by user/agent."}) if not _is_terminal_job_status(rec.get("status")) else None, fallback_record=job)
    if (fs := str(updated.get("status") or "")) != "cancelled":
        return {"ok": True, "job_id": job_id, "status": fs, "already_terminal": True}
    pid, ticks, killed = updated.get("pid") or job.get("pid"), updated.get("pid_start_ticks") or job.get("pid_start_ticks"), False
    if _job_pid_alive(pid, ticks):
        with contextlib.suppress(OSError):
            os.kill(int(pid), signal.SIGTERM)
            killed = True
    with _SPAWNED_WORKER_PIDS_LOCK:
        procs_snap = list(_SPAWNED_PROCS)
    for proc in procs_snap:
        if proc.pid == pid:
            with contextlib.suppress(Exception): proc.wait(timeout=2.0)
    _reap_spawned_procs()
    return {"ok": True, "job_id": job_id, "status": "cancelled", "killed_pid": pid if killed else None}

def _resolve_max_inflight_bg_bytes(cfg: Optional[Mapping[str, Any]] = None) -> int:
    raw = os.environ.get("AGY_BRIDGE_MAX_INFLIGHT_BG_BYTES", "").strip()
    if raw:
        with contextlib.suppress(TypeError, ValueError):
            val = int(raw)
            if val >= 0:
                return val
    if isinstance(cfg, Mapping) and cfg.get("max_inflight_bg_bytes") is not None:
        with contextlib.suppress(TypeError, ValueError):
            val = int(cfg["max_inflight_bg_bytes"])
            if val >= 0:
                return val
    return DEFAULT_MAX_INFLIGHT_BG_BYTES

def _estimate_bg_job_bytes(prompt: str, files: Optional[List[str]] = None, project: Optional[str] = None) -> int:
    total = len(str(prompt or "").encode("utf-8", errors="ignore"))
    if not (flat := _flatten_files_list(files)):
        return max(0, total)
    base = Path(str(project)).expanduser() if project else None
    seen = set()
    for fs in flat:
        with contextlib.suppress(OSError):
            fp = Path(fs).expanduser()
            fp = fp.resolve() if fp.is_absolute() else ((base / fp).resolve() if base is not None else fp.resolve())
            key = str(fp)
            if key not in seen and fp.is_file():
                seen.add(key)
                total += max(0, int(fp.stat().st_size))
    return max(0, total)

def spawn_background_job(*, prompt: str, title: str = "Background Bridge Task", task_type: str = "research", model: Optional[str] = None, thinking: Optional[str] = None, mode: str = "auto", transport: str = "auto", project: Optional[str] = None, files: Optional[List[str]] = None, diff: bool = False, from_brain: Optional[str] = None, source: str = "mcp_background", bridge_root: Optional[str] = None, synthetic: bool = False, timeout_seconds: Optional[int] = None, reuse_existing: Optional[bool] = None, no_launch: Optional[bool] = None, dedup_window_s: float = DEDUP_WINDOW_SECONDS, trigger_id: Optional[str] = None, decision_id: Optional[str] = None, role: Optional[str] = None, session_hash: Optional[str] = None, offload_id: Optional[str] = None, attempt_id: Optional[str] = None, preset: Optional[str] = None, compact: Optional[bool] = None, account_url: Optional[str] = None, pool: Optional[str] = None, account_index: Optional[int] = None, no_cache: bool = False, timeout_explicit: Optional[bool] = None, model_explicit: Optional[bool] = None, thinking_explicit: Optional[bool] = None, caller_kind: Optional[str] = None, agy_session_id: Optional[str] = None, root_session_hash: Optional[str] = None, artifact_content_sha256: Optional[str] = None, consumed_by_agy: Optional[bool] = None) -> Dict[str, Any]:
    """Create a persistent job record and spawn a detached background worker (<5ms)."""
    cfg = load_autopilot_config()
    em, et, def_t = resolve_model_routing(cfg, task_type=task_type, files=files, diff=diff, model=model, thinking=thinking, source=source)
    eff_mode = mode
    eff_preset, eff_compact, eff_url = _s(preset) or None, (bool(cfg.get("compact_output_default", True)) if compact is None else bool(compact)), _s(account_url) or None
    eff_pool, eff_nl = (_s(pool) or ("local-llm" if eff_mode == "local-llm" else None)), ((bool(no_launch) or effective_no_launch(cfg=cfg)) if no_launch is not None else effective_no_launch(cfg=cfg))
    eff_reuse = (bool(reuse_existing) or eff_nl) if reuse_existing is not None else eff_nl
    eff_t, t_src = (max(10, min(MAX_JOB_TIMEOUT_SECONDS, int(timeout_seconds))), ("default" if timeout_explicit is False else "explicit")) if timeout_seconds is not None else (compute_volume_aware_timeout(def_t, files=files, project=project), "explicit" if timeout_explicit is True else "default")
    m_exp = bool(model_explicit) if model_explicit is not None else bool(_s(model))
    th_exp = bool(thinking_explicit) if thinking_explicit is not None else bool(_s(thinking))
    b_root = Path(str(bridge_root)).expanduser().resolve() if bridge_root else None
    failover_reason: Optional[str] = None
    if eff_mode not in ("local-llm", "http-api", "bundle") and eff_pool != "local-llm":
        brk = check_web_circuit_breaker(b_root)
        is_spec = _s(source).lower() in _SPECULATIVE_BG_SOURCES
        if brk.get("open"):
            pseudo_job = {"prompt": prompt, "files": files, "diff": diff}
            if _is_local_failover_eligible(pseudo_job, cfg) and _probe_local_llm_for_failover(cfg):
                eff_mode, eff_pool = "local-llm", "local-llm"
                em = str(cfg.get("local_llm_model") or DEFAULT_AUTOPILOT_CONFIG["local_llm_model"])
                et, failover_reason = "Low", "web_circuit_breaker"
            elif is_spec:
                return {
                    "dispatched": False,
                    "skipped": True,
                    "skip_reason": "web_circuit_open",
                    "reason": str(brk.get("reason") or "web_circuit_open"),
                    "remaining_s": float(brk.get("remaining_s") or 0.0),
                }
        elif brk.get("expired") and str(brk.get("reason") or "").startswith("chrome_network_error") and is_spec:
            wr = _try_import("web_relay")
            if wr is not None and callable(getattr(wr, "probe_gemini_proxy_reachability", None)):
                probe = wr.probe_gemini_proxy_reachability(timeout_s=2.5)
                if not probe.get("ok"):
                    p_reason = str(probe.get("reason") or "tunnel_probe_failed")
                    ttl_def = float(getattr(wr, "DEFAULT_CHROME_NETWORK_BREAKER_TTL_S", 150.0) or 150.0)
                    rem_s = ttl_def
                    if callable(getattr(wr, "trip_web_circuit_breaker", None)):
                        tripped = wr.trip_web_circuit_breaker(
                            b_root,
                            reason=f"chrome_network_error:{p_reason}",
                            detail=p_reason,
                            ttl_s=ttl_def,
                        )
                        if isinstance(tripped, Mapping):
                            with contextlib.suppress(TypeError, ValueError):
                                rem_s = float(tripped.get("remaining_s") or ttl_def)
                    return {
                        "dispatched": False,
                        "skipped": True,
                        "skip_reason": "web_tunnel_probe_failed",
                        "reason": f"chrome_network_error:{p_reason}",
                        "remaining_s": rem_s,
                    }
                if callable(getattr(wr, "reset_web_circuit_breaker", None)) and not check_web_circuit_breaker(b_root).get("open"):
                    wr.reset_web_circuit_breaker(b_root)
    _ensure_secure_dir(jdir := jobs_dir())
    p_hash, now = hashlib.sha256(f"{task_type}|{em}|{et}|{prompt[:2048]}".encode("utf-8", errors="ignore")).hexdigest()[:16], time.time()

    is_spec_src = _s(source).lower() in _SPECULATIVE_BG_SOURCES
    req_bytes = _estimate_bg_job_bytes(prompt, files=files, project=project)
    max_bg_bytes = _resolve_max_inflight_bg_bytes(cfg)

    _reap_spawned_workers()
    with _jobs_dir_lock(jdir):
        _prune_old_jobs()
        active_count, active_bytes = 0, 0
        for ex in list_jobs(limit=50):
            if (st := str(ex.get("status") or "")) in ("queued", "running"):
                active_count += 1
                with contextlib.suppress(TypeError, ValueError):
                    active_bytes += max(0, int(ex.get("estimated_bytes") if ex.get("estimated_bytes") is not None else (ex.get("prompt_chars") or 0)))
            if dedup_window_s > 0 and ex.get("prompt_hash") == p_hash and st in ("queued", "running", "done") and _elapsed_s(now, ex.get("created_at_ts")) <= dedup_window_s:
                return {"dispatched": True, "deduplicated": True, "job_id": ex["job_id"], "status": st, "model": ex.get("model"), "thinking": ex.get("thinking"), "source": ex.get("source")}
        if active_count >= (max_conc := int(cfg.get("max_concurrent_bg_jobs", DEFAULT_MAX_CONCURRENT_BG_JOBS))):
            return {"dispatched": False, "reason": "concurrency_cap", "active_jobs": active_count, "max_concurrent_bg_jobs": max_conc, **({"skipped": True, "skip_reason": "concurrency_cap"} if is_spec_src else {})}
        if max_bg_bytes > 0 and ((active_count > 0 and (active_bytes + req_bytes) > max_bg_bytes) or (is_spec_src and req_bytes > max_bg_bytes)):
            return {"dispatched": False, "reason": "admission_byte_cap", "active_bytes": active_bytes, "request_bytes": req_bytes, "max_inflight_bg_bytes": max_bg_bytes, **({"skipped": True, "skip_reason": "admission_byte_cap"} if is_spec_src else {})}
        job_id = f"bg-{time.strftime('%Y%m%d-%H%M%S')}-{uuid4_hex()[:6]}"
        job_path = _job_file_path(job_id)
        record: Dict[str, Any] = {
            "job_id": job_id, "status": "queued", "source": source, "title": str(title or "Background Bridge Task")[:120],
            "task_type": task_type, "model": em, "thinking": et, "mode": eff_mode, "transport": transport, "project": project,
            "files": list(files) if files else [], "diff": bool(diff), "from_brain": from_brain, "bridge_root": bridge_root,
            "synthetic": bool(synthetic), "timeout_seconds": eff_t, "timeout_source": t_src, "reuse_existing": eff_reuse,
            "no_launch": eff_nl, "preset": eff_preset, "compact": eff_compact, "account_url": eff_url, "pool": eff_pool,
            "account_index": account_index, "no_cache": bool(no_cache), "model_explicit": m_exp, "thinking_explicit": th_exp, "prompt": prompt, "prompt_chars": len(prompt), "estimated_bytes": req_bytes,
            "prompt_hash": p_hash, "created_at": _utc_now_iso(), "created_at_ts": now,
            **({"failover_reason": failover_reason} if failover_reason else {}),
            **dict.fromkeys(("started_at", "finished_at", "finished_at_ts", "elapsed_ms", "pid", "pid_start_ticks", "task_id", "channel", "result_path", "result_preview", "result_text", "usage_tokens", "error")),
        }
        src_meta = parse_antigravity_source_metadata()
        eff_agy_sid = _s(agy_session_id) or _s(os.environ.get("AGY_BRIDGE_AGY_SESSION_ID")) or _s(src_meta.get("conversation_id")) or _s(src_meta.get("root_conversation_id")) or _s(root_session_hash) or _s(session_hash)
        eff_art_sha = _s(artifact_content_sha256) or hashlib.sha256(f"{task_type}|{prompt}".encode("utf-8", errors="ignore")).hexdigest()
        is_sc = (_s(caller_kind).lower() == "swarm_sidecar") or _s(source).lower().startswith("swarm_sidecar")
        eff_cons: Optional[bool] = False if is_sc else (consumed_by_agy if isinstance(consumed_by_agy, bool) else None)
        for k, v in (("trigger_id", trigger_id), ("decision_id", decision_id), ("role", role), ("session_hash", session_hash), ("offload_id", offload_id), ("attempt_id", attempt_id), ("caller_kind", caller_kind), ("agy_session_id", eff_agy_sid), ("root_session_hash", root_session_hash), ("artifact_content_sha256", eff_art_sha)):
            if _s(v): record[k] = _s(v)
        if eff_cons is not None:
            record["consumed_by_agy"] = eff_cons
        _atomic_write_json(job_path, record)

    w_cmd = [sys.executable, "-B", str(Path(__file__).resolve()), "_worker", "--job-id", job_id] + (["--no-cache"] if no_cache else [])
    stderr_fd: Optional[int] = None
    try:
        stderr_fd = os.open(str(job_path.with_suffix(".stderr")), os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
        proc = subprocess.Popen(w_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=stderr_fd, start_new_session=True, close_fds=True, env={**os.environ, **_worker_env_vars(record, job_path)})
        _track_spawned_worker_pid(proc.pid, proc=proc)
        _reap_spawned_procs()
        ticks = proc_start_ticks(proc.pid)
        record = _mutate_job(job_path, lambda rec: rec.update({**({"pid": proc.pid} if not rec.get("pid") else {}), **({"pid_start_ticks": ticks} if ticks and not rec.get("pid_start_ticks") else {})}), fallback_record=record)
    except Exception as exc:
        err_msg = f"Failed to spawn background worker: {type(exc).__name__}: {exc}"
        record = _mutate_job(job_path, lambda rec: _err_stamp(rec, err_msg) if not _is_terminal_job_status(rec.get("status")) else None, fallback_record=record)
        return {"dispatched": False, "reason": "spawn_error", "job_id": job_id, "error": record.get("error") or err_msg}
    finally:
        if stderr_fd is not None:
            with contextlib.suppress(OSError):
                os.close(stderr_fd)
    return {"dispatched": True, "deduplicated": False, "job_id": job_id, "status": str(record.get("status") or "queued"), "pid": proc.pid, "model": em, "thinking": et, "mode": eff_mode, "source": source, "preset": eff_preset, "compact": eff_compact, "pool": eff_pool, "account_url": eff_url, **({"failover_reason": failover_reason} if failover_reason else {})}
def wait_jobs(job_ids: Sequence[str], *, wait_mode: str = "all", timeout_s: float = 120.0, poll_interval: float = 0.2, include_full_text: bool = False) -> Dict[str, Any]:
    """Wait on multiple background bridge jobs in a single round-trip (`any` or `all`)."""
    clean_ids, mode = list(dict.fromkeys(_s(r) for r in (job_ids or ()) if _s(r))), _s(wait_mode or "all").lower()
    if mode not in ("any", "all"): raise ValueError(f"Invalid wait_mode {wait_mode!r}; expected 'any' or 'all'")
    if not clean_ids: return {"ok": False, "wait_mode": mode, "timed_out": False, "completed_ids": [], "pending_ids": [], "jobs": {}, "error": "job_ids must not be empty"}
    deadline, step, snaps = time.monotonic() + max(0.0, float(timeout_s)), max(0.005, min(2.0, float(poll_interval))), {}
    while True:
        done_ids, pend_ids = [], []
        for jid in clean_ids:
            snaps[jid] = rec = get_job(jid, include_result=include_full_text) or {"job_id": jid, "status": "not_found"}
            (done_ids if str(rec.get("status") or "unknown") in _TERMINAL_JOB_STATUSES else pend_ids).append(jid)
        if (done := (mode == "any" and done_ids) or (mode == "all" and not pend_ids)) or (rem := deadline - time.monotonic()) <= 0:
            return {"ok": True, "wait_mode": mode, "timed_out": not done, "completed_ids": done_ids, "pending_ids": pend_ids, "jobs": snaps}
        time.sleep(min(step, rem))
def _job_stat_sig(job_path: Path, chat_url_path: Optional[Path]) -> Optional[Tuple[int, int, int, Optional[int]]]:
    with contextlib.suppress(OSError):
        st, cu = job_path.stat(), None
        if chat_url_path is not None:
            with contextlib.suppress(OSError): cu = chat_url_path.stat().st_mtime_ns
        return (st.st_mtime_ns, st.st_size, st.st_ino, cu)
    return None

def wait_job(job_id: str, *, timeout_s: float = 120.0, poll_interval: float = 0.2, include_full_text: bool = False) -> Dict[str, Any]:
    """Wait until a background job reaches terminal state or timeout expires."""
    start, deadline, base_poll = time.monotonic(), time.monotonic() + max(0.1, float(timeout_s)), max(0.05, min(1.0, float(poll_interval)))
    last, last_sig = None, None
    try: jpath, cupath = _job_file_path(job_id), _job_file_path(job_id).with_suffix(".chat_url")
    except ValueError: jpath, cupath = None, None
    patched = get_job is not _ORIG_GET_JOB or type(get_job).__module__.startswith("unittest.mock") or hasattr(get_job, "assert_called")

    while True:
        job = None
        if not patched and last is not None and jpath is not None:
            if (cur := _job_stat_sig(jpath, cupath)) is not None and cur == last_sig: job = _reconcile_job_liveness(last, jpath)
            elif cur is None: last_sig = None
        if job is None:
            if (job := get_job(job_id, include_result=True)) is None: return {"ok": False, "job_id": job_id, "error": f"Job not found: {job_id}"}
            if jpath is not None:
                _populate_chat_url_from_sidecar(job, jpath)
                if not patched: last_sig = _job_stat_sig(jpath, cupath)
        last, status = job, str(job.get("status") or "")
        if status in ("done", "error", "cancelled", "busy_deferred"):
            raw_txt, rpath, cmeta = job.get("result_text"), job.get("result_path"), None
            out_txt = raw_txt
            if status == "done" and not include_full_text and isinstance(raw_txt, str):
                cfg = load_autopilot_config()
                rm, rmax = _s(cfg.get("reingest_mode") or "structured_digest").lower(), int(cfg.get("reingest_max_chars") or 6000)
                if rm != "full" and len(raw_txt) > rmax:
                    cmeta = compact_result_for_reingest(raw_txt, result_path=str(rpath) if rpath else None, max_chars=rmax, mode=rm)
                    out_txt = cmeta["text"]
            out: Dict[str, Any] = {"ok": status == "done", "job_id": job_id, "status": status, "result_text": out_txt, **{k: job.get(k) for k in ("task_id", "channel", "model", "thinking", "elapsed_ms", "result_path", "usage_tokens", "chat_url", "error")}}
            for k in ("pool", "account_index", "cascade_hops", "preset", "partial_chars", "partial_path", "partial_preview", "source", "caller_kind", "agy_session_id", "root_session_hash", "session_hash", "artifact_content_sha256", "bridge_root", "retry_after_s", "deferred_reason", "cascade_reason", "failover_reason", "phase", "returncode", "signal", "stderr_tail", "retry_count"):
                if (v := job.get(k)) is not None and (k not in ("partial_path", "partial_preview", "stderr_tail") or v): out[k] = v
            if job.get("response_cache_hit") is not None: out["response_cache_hit"] = bool(job["response_cache_hit"])
            if cmeta and cmeta.get("compacted"):
                out.update({"reingest_compacted": True, **{f"reingest_{k}": cmeta.get(k) for k in ("original_chars", "compacted_chars", "saved_chars")}})
            return out
        if (now := time.monotonic()) >= deadline:
            return {"ok": False, "timed_out": True, "job_id": job_id, "status": status, "model": last.get("model"), "thinking": last.get("thinking"), "chat_url": last.get("chat_url"), "error": f"Job {job_id} is still {status} after {timeout_s:.1f}s; call wait again or check status."}
        time.sleep(max(0.01, min((min(1.0, max(base_poll, 0.5)) if (now - start) >= 5.0 else base_poll), deadline - now)))

def _set_int_field(rec: Dict[str, Any], key: str, val: Any, *, round_float: bool = False) -> None:
    if val is not None:
        with contextlib.suppress(TypeError, ValueError): rec[key] = int(round(float(val))) if round_float else int(val)
def _finish_worker_job(job_path: Path, fallback: Dict[str, Any], status: str, elapsed_ms: int, mut_fn: Callable[[Dict[str, Any]], None], *, corr_status: Optional[str] = None, corr_note: str = "", lock_timeout_s: Optional[float] = None) -> Dict[str, Any]:
    def _apply(rec: Dict[str, Any]) -> None:
        if not _is_terminal_job_status(rec.get("status")):
            rec.update({"status": status, "elapsed_ms": elapsed_ms, "finished_at": _utc_now_iso(), "finished_at_ts": time.time()})
            mut_fn(rec)
            _populate_chat_url_from_sidecar(rec, job_path)
    job = _mutate_job(job_path, _apply, fallback_record=fallback, lock_timeout_s=lock_timeout_s)
    if job.get("status") == status and corr_status: _emit_worker_correlation(job, status=corr_status, elapsed_ms=elapsed_ms, note=corr_note)
    return job
def compute_worker_watchdog_s(eff_t: int, mode: str) -> float:
    if raw_ov := _s(os.environ.get("AGY_BRIDGE_WORKER_WATCHDOG_S")):
        with contextlib.suppress(ValueError):
            if (ov := float(raw_ov)) > 0:
                return max(0.05, ov)
    if _s(mode).lower() == "local-llm":
        return max(90.0, float(eff_t) + 60.0)
    return max(float(eff_t) + 240.0, min(float(MAX_JOB_TIMEOUT_SECONDS) + 120.0, float(eff_t) * 2.0 + 120.0))
def _start_worker_watchdog(job_path: Path, fallback: Dict[str, Any], t0: float, wd_s: float) -> threading.Timer:
    def _fire() -> None:
        with contextlib.suppress(Exception):
            err_msg = f"worker_watchdog_timeout after {wd_s:.0f}s"
            _finish_worker_job(job_path, fallback, "error", int(round((time.monotonic() - t0) * 1000)), lambda rec: rec.update({"error": rec.get("error") or err_msg}), corr_status="error", corr_note=err_msg, lock_timeout_s=2.0)
        os._exit(124)
    timer = threading.Timer(wd_s, _fire)
    timer.daemon = True
    timer.start()
    return timer
def _resolve_heavy_wait_cap_s() -> float:
    raw = _s(os.environ.get("AGY_BRIDGE_HEAVY_WAIT_CAP_S"))
    if raw:
        with contextlib.suppress(ValueError):
            val = float(raw)
            if val > 0.0:
                return max(0.01, min(120.0, val))
    return DEFAULT_HEAVY_WAIT_CAP_S

def is_strict_heavy_task(job: Mapping[str, Any], model: str, thinking: str) -> bool:
    tt = _s(job.get("task_type") or "research").lower()
    if tt in PLAN_AUDIT_TASK_TYPES:
        return True
    has_files_or_diff = bool(_flatten_files_list(job.get("files")) or job.get("diff"))
    explicit_heavy = bool(job.get("model_explicit") or job.get("thinking_explicit")) and is_heavy_request(model, thinking)
    return bool(explicit_heavy and has_files_or_diff)

def _is_non_retryable_text(text: Any) -> bool:
    low = str(text or "").lower()
    return any(tok in low for tok in _NON_RETRYABLE_ERR_TOKENS)

def check_web_circuit_breaker(bridge_root: Optional[Any] = None) -> Dict[str, Any]:
    """Check persistent Web Gemini circuit breaker state via web_relay (or _bridge_util fallback)."""
    res: Any = None
    wr = _try_import("web_relay")
    if wr is not None:
        if callable(fn := getattr(wr, "check_web_circuit_breaker", None)):
            res = fn(bridge_root)
        elif callable(fn := getattr(wr, "read_web_circuit_breaker", None)):
            res = fn(bridge_root)
    if res is None:
        bu = _try_import("_bridge_util")
        if bu is not None and callable(fn := getattr(bu, "read_web_circuit_breaker", None)):
            res = fn(bridge_root)
    if not isinstance(res, Mapping):
        return {"open": False}
    out = dict(res)
    if "remaining_s" in out:
        try:
            out["remaining_s"] = float(out["remaining_s"] or 0.0)
        except (TypeError, ValueError):
            out["remaining_s"] = 0.0
    raw_exp = out.get("expires_at_ts") if "expires_at_ts" in out else out.get("until_ts")
    if raw_exp is not None:
        try:
            exp_ts = float(raw_exp or 0.0)
        except (TypeError, ValueError):
            out["open"] = False
            out["remaining_s"] = 0.0
            out["expires_at_ts"] = 0.0
        else:
            out["expires_at_ts"] = exp_ts
            if not math.isfinite(exp_ts):
                out["open"] = False
                out["remaining_s"] = 0.0
            elif bool(out.get("open")) and exp_ts <= time.time():
                out["open"] = False
                out["remaining_s"] = 0.0
                out["expired"] = True
    return out

def _is_circuit_open_error(exc: BaseException) -> bool:
    cur: Optional[BaseException] = exc
    for _ in range(4):
        if cur is None:
            break
        if type(cur).__name__ == "WebRelayCircuitOpenError":
            return True
        low = str(cur or "").lower()
        if any(tok in low for tok in _CIRCUIT_OPEN_ERR_TOKENS):
            return True
        cur = getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)
    return False

def _is_local_failover_eligible(job: Mapping[str, Any], cfg: Mapping[str, Any]) -> bool:
    if not bool(cfg.get("local_llm_auto", True)):
        return False
    max_c = int(cfg.get("local_llm_max_chars") or 6000)
    prompt = str(job.get("prompt") or "")
    return len(prompt) <= max_c and not _flatten_files_list(job.get("files")) and not bool(job.get("diff"))

def _try_local_4b_failover(
    job: Dict[str, Any],
    job_path: Path,
    cfg: Mapping[str, Any],
) -> Optional[Tuple[Dict[str, Any], str, str, str, str, str]]:
    if not (_is_local_failover_eligible(job, cfg) and _probe_local_llm_for_failover(cfg)):
        return None
    eff_mode, eff_pool = "local-llm", "local-llm"
    em = str(cfg.get("local_llm_model") or DEFAULT_AUTOPILOT_CONFIG["local_llm_model"])
    et, failover_reason = "Low", "web_circuit_breaker"
    updated = _mutate_job(
        job_path,
        lambda rec: rec.update({"mode": eff_mode, "pool": eff_pool, "model": em, "thinking": et, "failover_reason": failover_reason})
        if not _is_terminal_job_status(rec.get("status"))
        else None,
        fallback_record=job,
    )
    return updated, eff_mode, eff_pool, em, et, failover_reason

def _probe_local_llm_for_failover(cfg: Mapping[str, Any]) -> bool:
    ok, _ = read_local_llm_health_cached(cfg)
    if ok:
        return True
    if _is_fn_monkeypatched(sys.modules[__name__], "read_local_llm_health_cached", __name__):
        return False
    if (pr := _try_import("pool_router")) is not None and hasattr(pr, "probe_local_llm_cached"):
        with contextlib.suppress(Exception):
            llm_url = _s(cfg.get("local_llm_url") or DEFAULT_AUTOPILOT_CONFIG["local_llm_url"])
            ttl_s = float(_clamp(cfg.get("local_llm_health_ttl_s", 180), float, 1.0, 3600.0) or 180.0)
            live_ok, _ = pr.probe_local_llm_cached(llm_url=llm_url, ttl_s=ttl_s, allow_live_probe=True)
            return bool(live_ok)
    return False

def _is_non_retryable_worker_error(exc: BaseException, disk_job: Optional[Mapping[str, Any]]) -> bool:
    if isinstance(disk_job, Mapping) and str(disk_job.get("status") or "") == "cancelled":
        return True
    if type(exc).__name__ in ("WebRelayAuthError", "WebRelayCircuitOpenError") or _is_circuit_open_error(exc):
        return True
    return _is_non_retryable_text(exc)

def _infer_error_phase(exc: BaseException, current_phase: str) -> str:
    explicit = _s(getattr(exc, "phase", ""))
    if explicit in ("probe", "nav", "send", "ttft", "stream", "finalize"):
        return explicit
    if current_phase == "finalize":
        return "finalize"
    low = str(exc or "").lower()
    if "ttft" in low:
        return "ttft"
    if any(tok in low for tok in ("mid-stream", "before gemini response settled", "waiting for gemini", "waiting for response", "reply generated", "dom poll", "dead_empty_spinner", "soft error", "stream_idle", "max_wall")):
        return "stream"
    if any(tok in low for tok in ("upload", "inject_prompt", "insert_and_send", "submit_not_accepted", "eof canary")):
        return "send"
    if any(tok in low for tok in ("goto", "wait_ready", "timeout_waiting_for_gemini_ready", "select_model", "nav")):
        return "nav"
    if any(tok in low for tok in ("probe", "discover_cdp", "browser-harness", "slot pool", "not reachable", "not installed", "preflight", "circuit")):
        return "probe"
    return current_phase if current_phase in ("probe", "nav", "send", "ttft", "stream", "finalize") else "probe"

class _WorkerSignalInterrupt(BaseException):
    def __init__(self, signum: int) -> None:
        super().__init__(f"Terminated by signal {signum}")
        self.signum = int(signum)

class _TeeStderr:
    def __init__(self, orig: Any, buf: io.StringIO, max_chars: int = 8192) -> None:
        self._orig = orig
        self._buf = buf
        self._max_chars = max_chars
    def write(self, data: Any) -> int:
        s = str(data or "")
        if self._orig is not None:
            with contextlib.suppress(Exception):
                self._orig.write(s)
        cur = self._buf.getvalue() + s
        if len(cur) > self._max_chars:
            cur = cur[-self._max_chars:]
            self._buf.seek(0)
            self._buf.truncate(0)
            self._buf.write(cur)
        else:
            self._buf.write(s)
        return len(s)
    def flush(self) -> None:
        if self._orig is not None:
            with contextlib.suppress(Exception):
                self._orig.flush()
    def __getattr__(self, name: str) -> Any:
        return getattr(self._orig, name)

def _collect_stderr_tail(job_path: Path, buf: Optional[io.StringIO], max_bytes: int = 2048) -> str:
    file_tail = _read_stderr_tail(job_path.with_suffix(".stderr"), max_bytes=max_bytes)
    mem_tail = ""
    if buf is not None:
        raw = buf.getvalue().encode("utf-8", errors="replace")
        if len(raw) > max_bytes:
            raw = raw[-max_bytes:]
        mem_tail = raw.decode("utf-8", errors="replace").strip()
    if file_tail and mem_tail and mem_tail not in file_tail:
        joined = (file_tail + "\n" + mem_tail).encode("utf-8", errors="replace")
        return joined[-max_bytes:].decode("utf-8", errors="replace").strip()
    return file_tail or mem_tail

def _respawn_dead_worker_once(job_path: Path, fallback: Dict[str, Any], stderr_tail: str) -> Optional[Dict[str, Any]]:
    job_id = str(fallback.get("job_id") or job_path.stem)
    claimed = False
    def _prep_retry(rec: Dict[str, Any]) -> None:
        nonlocal claimed
        claimed = False
        if str(rec.get("status") or "") in ("queued", "running") and int(rec.get("retry_count") or 0) == 0 and str(rec.get("phase") or "") in _RETRYABLE_WORKER_PHASES and not _is_non_retryable_text(rec.get("error")):
            claimed = True
            rec["retry_count"] = 1
            rec["last_phase"] = str(rec.get("phase") or "")
            rec["last_error"] = rec.get("error") or "Worker process exited unexpectedly before completion."
            if stderr_tail:
                rec["stderr_tail"] = stderr_tail
            rec["status"] = "queued"
            rec["pid"] = None
            rec["pid_start_ticks"] = None
    updated = _mutate_job(job_path, _prep_retry, fallback_record=fallback)
    if not claimed or str(updated.get("status") or "") != "queued" or int(updated.get("retry_count") or 0) != 1:
        return None
    if not Path(__file__).is_file():
        return updated
    w_cmd = [sys.executable, "-B", str(Path(__file__).resolve()), "_worker", "--job-id", job_id] + (["--no-cache"] if updated.get("no_cache") else [])
    stderr_fd: Optional[int] = None
    try:
        stderr_fd = os.open(str(job_path.with_suffix(".stderr")), os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
        proc = subprocess.Popen(w_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=stderr_fd, start_new_session=True, close_fds=True, env={**os.environ, **_worker_env_vars(updated, job_path)})
        _track_spawned_worker_pid(proc.pid, proc=proc)
        ticks = proc_start_ticks(proc.pid)
        return _mutate_job(job_path, lambda rec: rec.update({"pid": proc.pid, **({"pid_start_ticks": ticks} if ticks else {})}) if not _is_terminal_job_status(rec.get("status")) else None, fallback_record=updated)
    except Exception as exc:
        return _mutate_job(job_path, lambda rec: _err_stamp(rec, f"Retry worker spawn failed: {type(exc).__name__}: {exc}") if not _is_terminal_job_status(rec.get("status")) else None, fallback_record=updated)
    finally:
        if stderr_fd is not None:
            with contextlib.suppress(OSError):
                os.close(stderr_fd)

def _admit_heavy_slot_or_cascade(job: Mapping[str, Any], job_path: Path, cfg: Mapping[str, Any], em: str, et: str, files_arg: Optional[List[str]], b_root: Optional[Path]) -> Tuple[str, str, str, str, Optional[str], Optional[str]]:
    """Wait up to AGY_BRIDGE_HEAVY_WAIT_CAP_S (default 30s) when heavy slots are saturated, then cascade or defer."""
    mode = str(job.get("mode") or "auto")
    pool = job.get("pool")
    if mode in ("local-llm", "http-api", "bundle") or pool == "local-llm" or not is_heavy_request(em, et):
        return ("admit", em, et, mode, pool, None)
    if check_web_circuit_breaker(b_root).get("open"):
        return ("admit", em, et, mode, pool, None)
    max_tabs = resolve_max_parallel_tabs(cfg=cfg, env=os.environ)
    max_heavy = resolve_max_heavy_tabs(max_slots=max_tabs, cfg=cfg, env=os.environ)
    slots = get_browser_slot_summary(bridge_root=b_root, max_slots=max_tabs, max_heavy_slots=max_heavy)
    if not isinstance(slots, dict) or not bool(slots.get("heavy_all_busy", False)):
        return ("admit", em, et, mode, pool, None)
    cap_s = _resolve_heavy_wait_cap_s()
    dl = time.monotonic() + cap_s
    step = min(0.25, max(0.005, cap_s / 4.0))
    while time.monotonic() < dl:
        disk = _read_job_file(job_path)
        if isinstance(disk, Mapping) and _is_terminal_job_status(disk.get("status")):
            return ("terminal", em, et, mode, pool, None)
        time.sleep(min(step, max(0.001, dl - time.monotonic())))
        slots = get_browser_slot_summary(bridge_root=b_root, max_slots=max_tabs, max_heavy_slots=max_heavy)
        if not isinstance(slots, dict) or not bool(slots.get("heavy_all_busy", False)):
            return ("admit", em, et, mode, pool, None)
    if is_strict_heavy_task(job, em, et):
        return ("defer", em, et, mode, pool, "heavy_slots_saturated")
    normal_free = (not bool(slots.get("all_busy", False))) and int(slots.get("free_slots") or 0) > 0
    if not normal_free and _is_local_failover_eligible(job, cfg) and _probe_local_llm_for_failover(cfg):
        llm_m = str(cfg.get("local_llm_model") or DEFAULT_AUTOPILOT_CONFIG["local_llm_model"])
        return ("cascade", llm_m, "Low", "local-llm", "local-llm", "heavy_slot_saturated_30s")
    return ("cascade", "4 Hydrogen", "High", mode, pool, "heavy_slot_saturated_30s")

def _run_background_worker(job_id: str, *, no_cache: Optional[bool] = None) -> int:
    """Hardened detached worker entrypoint with crash trap, SIGTERM/atexit safety, heavy admission, failover, and 1x retry."""
    return _execute_worker_job(job_id, no_cache=no_cache)

def _execute_worker_job(job_id: str, *, no_cache: Optional[bool] = None) -> int:
    """Internal detached worker entrypoint: executes a queued job via bridge.cmd_run."""
    job_path, t0, my_ticks = _job_file_path(job_id), time.monotonic(), proc_start_ticks(os.getpid())
    disk0 = _read_job_file(job_path)
    if disk0 is None:
        return 1
    if _is_terminal_job_status(disk0.get("status")):
        return 0
    job: Dict[str, Any] = dict(disk0)
    stderr_buf = io.StringIO()
    orig_stderr = sys.stderr
    trap: Dict[str, Any] = {"phase": "probe", "finished": False, "signal": None, "returncode": 0}
    prev_sigterm: Any = None
    has_main_sig = threading.current_thread() is threading.main_thread()

    def _on_sigterm(signum: int, _frame: Any) -> None:
        trap["signal"] = int(signum)
        trap["returncode"] = 128 + int(signum)
        raise _WorkerSignalInterrupt(signum)

    def _atexit_safety_net() -> None:
        if trap.get("finished"):
            return
        with contextlib.suppress(Exception):
            cur = _read_job_file(job_path)
            if cur is None or _is_terminal_job_status(cur.get("status")):
                return
            stail = _collect_stderr_tail(job_path, stderr_buf)
            sig_v = trap.get("signal")
            rc_v = int(trap.get("returncode") or (128 + sig_v if sig_v else 1))
            ph_v = str(trap.get("phase") or "probe")
            err_m = f"Worker exited unexpectedly during phase={ph_v} (rc={rc_v}, signal={sig_v})"
            _finish_worker_job(
                job_path,
                cur,
                "error",
                int(round((time.monotonic() - t0) * 1000)),
                lambda rec: rec.update({
                    "phase": ph_v,
                    "returncode": rc_v,
                    **({"signal": sig_v} if sig_v is not None else {}),
                    **({"stderr_tail": stail} if stail else {}),
                    "error": rec.get("error") or err_m,
                }),
                corr_status="error",
                corr_note=err_m,
                lock_timeout_s=2.0,
            )

    sys.stderr = _TeeStderr(orig_stderr, stderr_buf)  # type: ignore[assignment]
    if has_main_sig:
        with contextlib.suppress(Exception):
            prev_sigterm = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGTERM, _on_sigterm)
    atexit.register(_atexit_safety_net)
    wd_timer: Optional[threading.Timer] = None
    try:
        with _scoped_worker_env(job, job_path):
            if mock_reply := _s(os.environ.get("AGY_BRIDGE_MOCK_WORKER_REPLY")):
                job = _mutate_job(job_path, lambda rec: rec.update({"status": "running", "pid": os.getpid(), "pid_start_ticks": my_ticks, "started_at": _utc_now_iso(), "phase": "probe"}) if not _is_terminal_job_status(rec.get("status")) else None)
                if _is_terminal_job_status(job.get("status")):
                    trap["finished"] = True
                    return 0
                init_t = int(job["timeout_seconds"]) if job.get("timeout_seconds") is not None and str(job["timeout_seconds"]).lstrip("-").isdigit() else 180
                wd_timer = _start_worker_watchdog(job_path, job, t0, compute_worker_watchdog_s(init_t, str(job.get("mode") or "auto")))
                if (md := float(os.environ.get("AGY_BRIDGE_MOCK_WORKER_DELAY_S", "0") or "0")) > 0:
                    time.sleep(min(5.0, md))
                if wd_timer is not None:
                    wd_timer.cancel()
                trap["phase"] = "finalize"
                _finish_worker_job(job_path, job, "done", int(round((time.monotonic() - t0) * 1000)), lambda rec: rec.update({"phase": "finalize", "channel": "mock-warm-pool", "task_id": f"mock-{job_id}", "result_text": mock_reply[:MAX_RESULT_STORED_CHARS], "result_preview": mock_reply[:300], "usage_tokens": {"input_est": max(1, len(str(rec.get("prompt") or "")) // 4), "output_est": max(1, len(mock_reply) // 4)}}), corr_status="complete")
                trap["finished"] = True
                return 0

            cfg, nl, files_arg = load_autopilot_config(), bool(job.get("no_launch", False)) or effective_no_launch(), _flatten_files_list(job.get("files"))
            b_root = Path(str(job["bridge_root"])).expanduser().resolve() if job.get("bridge_root") else None
            em, et, def_t = resolve_model_routing(cfg, task_type=str(job.get("task_type") or "research"), files=files_arg, diff=bool(job.get("diff", False)), model=job.get("model"), thinking=job.get("thinking"), source=str(job.get("source") or "mcp_background"))
            eff_mode, eff_pool = str(job.get("mode") or "auto"), job.get("pool")
            cascade_reason: Optional[str] = None
            failover_reason: Optional[str] = _s(job.get("failover_reason")) or None

            adm_act, em, et, eff_mode, eff_pool, adm_reason = _admit_heavy_slot_or_cascade(job, job_path, cfg, em, et, files_arg, b_root)
            if adm_act == "terminal":
                trap["finished"] = True
                return 0
            if adm_act == "defer":
                trap["finished"] = True
                _finish_worker_job(
                    job_path,
                    job,
                    "busy_deferred",
                    int(round((time.monotonic() - t0) * 1000)),
                    lambda rec: rec.update({
                        "pid": os.getpid(),
                        "pid_start_ticks": my_ticks,
                        "phase": "probe",
                        "retry_after_s": DEFAULT_BUSY_DEFER_RETRY_AFTER_S,
                        "deferred_reason": "heavy_slots_saturated",
                        "error": f"Heavy slots saturated past {_resolve_heavy_wait_cap_s():.0f}s cap; deferred (retry_after_s={DEFAULT_BUSY_DEFER_RETRY_AFTER_S}).",
                    }),
                    corr_status="error",
                    corr_note="heavy_slots_saturated",
                )
                return 0
            if adm_act == "cascade":
                cascade_reason = adm_reason

            def _mark_running(rec: Dict[str, Any]) -> None:
                if _is_terminal_job_status(rec.get("status")):
                    return
                rec.update({"status": "running", "pid": os.getpid(), "pid_start_ticks": my_ticks, "started_at": rec.get("started_at") or _utc_now_iso(), "phase": "probe", "model": em, "thinking": et, "mode": eff_mode})
                if eff_pool is not None:
                    rec["pool"] = eff_pool
                if cascade_reason:
                    rec["cascade_reason"] = cascade_reason

            job = _mutate_job(job_path, _mark_running, fallback_record=job)
            if _is_terminal_job_status(job.get("status")):
                trap["finished"] = True
                return 0

            comp_t = compute_volume_aware_timeout(def_t, files=files_arg, project=job.get("project"))
            raw_t = int(job["timeout_seconds"]) if job.get("timeout_seconds") is not None and str(job["timeout_seconds"]).lstrip("-").isdigit() else None
            eff_t = max(10, min(MAX_JOB_TIMEOUT_SECONDS, raw_t if (raw_t is not None and (_s(job.get("timeout_source")).lower() == "explicit" or raw_t > comp_t)) else comp_t))
            wd_s = compute_worker_watchdog_s(eff_t, eff_mode)
            wd_timer = _start_worker_watchdog(job_path, job, t0, wd_s)

            if (rs := str(_REPO_ROOT)) not in sys.path:
                sys.path.insert(0, rs)
            import bridge  # noqa: E402

            for attempt in range(2):
                trap["phase"] = "probe"
                try:
                    if eff_mode not in ("local-llm", "http-api", "bundle") and eff_pool != "local-llm":
                        brk = check_web_circuit_breaker(b_root)
                        wr = _try_import("web_relay")
                        if brk.get("open"):
                            if fo := _try_local_4b_failover(job, job_path, cfg):
                                job, eff_mode, eff_pool, em, et, failover_reason = fo
                            else:
                                rsn = str(brk.get("reason") or "web_circuit_open")
                                try:
                                    rem = float(brk.get("remaining_s") or 0.0)
                                except (TypeError, ValueError):
                                    rem = 0.0
                                msg = f"Web Gemini circuit breaker is open ({rsn}, {rem:.0f}s remaining)."
                                if wr is not None and callable(err_cls := getattr(wr, "WebRelayCircuitOpenError", None)):
                                    raise err_cls(msg, reason=rsn, remaining_s=rem)
                                raise RuntimeError(msg)
                        elif wr is not None and callable(getattr(wr, "_preflight_web_circuit_and_proxy", None)):
                            try:
                                wr._preflight_web_circuit_and_proxy(bridge_root=b_root)
                            except Exception as cb_exc:
                                if _is_circuit_open_error(cb_exc) and (fo := _try_local_4b_failover(job, job_path, cfg)):
                                    job, eff_mode, eff_pool, em, et, failover_reason = fo
                                else:
                                    raise
                    is_sc = (_s(job.get("caller_kind")).lower() == "swarm_sidecar") or _s(job.get("source")).lower().startswith("swarm_sidecar")
                    job_cons = False if is_sc else (job["consumed_by_agy"] if isinstance(job.get("consumed_by_agy"), bool) else False)
                    ns_kw = dict(
                        bridge_root=job.get("bridge_root"), remote=None, no_sync=True, async_sync=True, type=job.get("task_type") or "research",
                        title=job.get("title") or "Background Bridge Task", project=job.get("project"), files=files_arg, diff=bool(job.get("diff", False)),
                        from_brain=job.get("from_brain"), model=em, thinking=et, instructions=job.get("prompt") or "", mode=eff_mode,
                        transport=job.get("transport") or "auto", timeout=eff_t, llm_url=str(cfg.get("local_llm_url") or bridge.DEFAULT_LLM_URL),
                        llm_model=str(cfg.get("local_llm_model") or bridge.DEFAULT_LLM_MODEL), gem_url=job.get("account_url") or None,
                        account_url=job.get("account_url") or None, preset=job.get("preset") or None,
                        compact=bool(job["compact"]) if job.get("compact") is not None else bool(cfg.get("compact_output_default", True)),
                        reuse_existing=bool(job.get("reuse_existing", False)) or nl, no_launch=nl, no_cache=(bool(no_cache) or bool(job.get("no_cache", False))), synthetic=bool(job.get("synthetic", False)),
                        timeout_explicit=True,
                        model_explicit=(bool(job["model_explicit"]) if job.get("model_explicit") is not None else bool(job.get("model"))),
                        thinking_explicit=(bool(job["thinking_explicit"]) if job.get("thinking_explicit") is not None else bool(job.get("thinking"))),
                        pool=eff_pool or None, source=job.get("source") or "mcp_background",
                        decision_id=_s(job.get("decision_id")) or None, trigger_id=_s(job.get("trigger_id")) or None,
                        session_hash=_s(job.get("session_hash")) or None, offload_id=_s(job.get("offload_id")) or None,
                        attempt_id=_s(job.get("attempt_id")) or None, caller_kind=_s(job.get("caller_kind")) or None,
                        agy_session_id=_s(job.get("agy_session_id")) or None, root_session_hash=_s(job.get("root_session_hash")) or None,
                        artifact_content_sha256=_s(job.get("artifact_content_sha256")) or None, consumed_by_agy=job_cons,
                    )
                    try:
                        res = bridge.cmd_run(argparse.Namespace(**ns_kw))
                    except BaseException as run_exc:
                        if eff_mode not in ("local-llm", "http-api", "bundle") and eff_pool != "local-llm" and _is_circuit_open_error(run_exc) and (fo := _try_local_4b_failover(job, job_path, cfg)):
                            job, eff_mode, eff_pool, em, et, failover_reason = fo
                            ns_kw.update({"mode": eff_mode, "pool": eff_pool, "model": em, "thinking": et})
                            res = bridge.cmd_run(argparse.Namespace(**ns_kw))
                        else:
                            raise
                    trap["phase"] = "finalize"
                    elapsed_ms, rpath = int(round((time.monotonic() - t0) * 1000)), res.get("archived_result") or res.get("result_path") or res.get("outbox_result")
                    rtext = (Path(rpath).read_text(encoding="utf-8", errors="replace") if isinstance(rpath, str) and os.path.isfile(rpath) else "") or next((res[k] for k in ("result_md", "reply_preview", "bundle_instructions") if isinstance(res.get(k), str)), "")
                    def _fill_done(rec: Dict[str, Any]) -> None:
                        rec.update({"phase": "finalize", "model": em, "thinking": et, "mode": eff_mode, "task_id": res.get("task_id") or res.get("taskId"), "channel": res.get("channel") or res.get("mode"), "result_path": rpath, "result_text": rtext[:MAX_RESULT_STORED_CHARS], "result_preview": rtext[:300], "usage_tokens": {"input_est": res.get("input_tokens_est") or res.get("estimated_input_tokens"), "output_est": res.get("output_tokens_est") or res.get("estimated_output_tokens"), "saved_est": res.get("estimated_saved_tokens"), "prompt_tokens_est": res.get("prompt_tokens_est"), "bundle_tokens_est": res.get("bundle_tokens_est"), "input_scope": res.get("input_scope")}})
                        if (cu := _s(res.get("chat_url"))) and not _is_bare_or_missing_chat_url(cu): rec["chat_url"] = cu
                        for rk, rf in (("slot_id", False), ("queue_wait_ms", True), ("account_index", False), ("cascade_hops", False), ("reingest_saved_tokens_est", False)): _set_int_field(rec, rk, res.get(rk), round_float=rf)
                        if res.get("pool") is not None: rec["pool"] = str(res["pool"])
                        elif eff_pool is not None: rec["pool"] = str(eff_pool)
                        if cascade_reason: rec["cascade_reason"] = cascade_reason
                        if failover_reason: rec["failover_reason"] = failover_reason
                        if res.get("preset") is not None and not rec.get("preset"): rec["preset"] = str(res["preset"])
                        if res.get("response_cache_hit") is not None: rec["response_cache_hit"] = bool(res["response_cache_hit"])
                    raw_st = _s(res.get("status") or "OK").upper()
                    if wd_timer is not None:
                        wd_timer.cancel()
                    trap["finished"] = True
                    _finish_worker_job(job_path, job, "done", elapsed_ms, _fill_done, corr_status=("partial" if "PARTIAL" in raw_st else ("error" if raw_st in ("ERROR", "FAIL", "FAILED") or res.get("error") else "complete")))
                    return 0
                except BaseException as exc:
                    elapsed_ms, raw_exc = int(round((time.monotonic() - t0) * 1000)), str(exc)
                    phase = _infer_error_phase(exc, str(trap.get("phase") or "probe"))
                    trap["phase"] = phase
                    stail = _collect_stderr_tail(job_path, stderr_buf)
                    sig_v = trap.get("signal")
                    rc_v = int(getattr(exc, "code", 1) or 1) if isinstance(exc, SystemExit) else (128 + int(sig_v) if sig_v else 1)
                    disk_now = _read_job_file(job_path)
                    if isinstance(disk_now, Mapping) and str(disk_now.get("status") or "") == "cancelled":
                        trap["finished"] = True
                        return rc_v
                    cur_retry = int((disk_now or job).get("retry_count") or 0)
                    can_retry = (
                        attempt == 0
                        and cur_retry == 0
                        and not isinstance(exc, _WorkerSignalInterrupt)
                        and phase in _RETRYABLE_WORKER_PHASES
                        and not _is_non_retryable_worker_error(exc, disk_now)
                    )
                    if can_retry:
                        retry_err = f"{type(exc).__name__}: {raw_exc[:400]}"
                        def _bump_retry(rec: Dict[str, Any]) -> None:
                            if not _is_terminal_job_status(rec.get("status")):
                                rec.update({"status": "queued", "retry_count": 1, "last_phase": phase, "last_error": retry_err, "phase": phase})
                                if stail:
                                    rec["stderr_tail"] = stail
                        job = _mutate_job(job_path, _bump_retry, fallback_record=job)
                        if str(job.get("status") or "") == "queued":
                            job = _mutate_job(job_path, lambda rec: rec.update({"status": "running", "phase": "probe"}) if not _is_terminal_job_status(rec.get("status")) else None, fallback_record=job)
                            if not _is_terminal_job_status(job.get("status")):
                                continue
                    err_msg, exc_cu, exc_tid, exc_pmd = f"{type(exc).__name__}: {raw_exc[:600]}", _s(getattr(exc, "chat_url", "")), _s(getattr(exc, "task_id", "")), str(getattr(exc, "partial_md", "") or "")
                    exc_pc = int(getattr(exc, "partial_chars")) if isinstance(getattr(exc, "partial_chars", None), int) else len(exc_pmd)
                    exc_pp, exc_ppath = exc_pmd[:4000], _s(getattr(exc, "partial_path", ""))
                    if not exc_ppath and (mp := re.search(r"Partial sanitized output saved to:\s*([^\r\n]+)", raw_exc)): exc_ppath = mp.group(1).strip()
                    if not exc_ppath and exc_tid:
                        with contextlib.suppress(OSError):
                            if (cp := resolve_bridge_root(job.get("bridge_root")) / "02_OUTBOX" / f"{exc_tid}.partial.md").is_file(): exc_ppath = str(cp)
                    def _fill_err(rec: Dict[str, Any]) -> None:
                        rec["phase"] = phase
                        rec["returncode"] = rc_v
                        if sig_v is not None:
                            rec["signal"] = sig_v
                        if stail:
                            rec["stderr_tail"] = stail
                        if cascade_reason:
                            rec["cascade_reason"] = cascade_reason
                        if failover_reason:
                            rec["failover_reason"] = failover_reason
                        if exc_tid and not rec.get("task_id"): rec["task_id"] = exc_tid
                        _set_int_field(rec, "slot_id", getattr(exc, "slot_id", None))
                        _set_int_field(rec, "queue_wait_ms", getattr(exc, "queue_wait_ms", None), round_float=True)
                        if exc_pc > 0 or exc_pp: rec["partial_chars"] = exc_pc
                        if exc_pp: rec["partial_preview"] = exc_pp
                        if exc_ppath: rec["partial_path"] = exc_ppath
                        if exc_cu and not _is_bare_or_missing_chat_url(exc_cu): rec["chat_url"] = exc_cu
                        _populate_chat_url_from_sidecar(rec, job_path)
                        rcu = _s(rec.get("chat_url"))
                        rec["error"] = f"{err_msg} (chat_url={rcu})" if (rcu and rcu not in err_msg) else err_msg
                    if wd_timer is not None:
                        wd_timer.cancel()
                    trap["finished"] = True
                    job = _finish_worker_job(job_path, job, "error", elapsed_ms, _fill_err)
                    _emit_worker_correlation(job, status="error", elapsed_ms=elapsed_ms, note=job.get("error") or err_msg)
                    return rc_v
    finally:
        if wd_timer is not None:
            wd_timer.cancel()
        with contextlib.suppress(Exception):
            atexit.unregister(_atexit_safety_net)
        if has_main_sig and prev_sigterm is not None:
            with contextlib.suppress(Exception):
                signal.signal(signal.SIGTERM, prev_sigterm)
        sys.stderr = orig_stderr
    return 1

def _emit_worker_correlation(job: Mapping[str, Any], *, status: str, elapsed_ms: Optional[int] = None, note: str = "") -> None:
    if not (job.get("trigger_id") or job.get("decision_id")): return
    with contextlib.suppress(Exception):
        if (analytics := _try_import("analytics")) is None: return
        b_root = Path(str(job["bridge_root"])).expanduser().resolve() if job.get("bridge_root") else None
        kw: Dict[str, Any] = {"status": status, "role": str(job.get("role") or job.get("model") or ""), "elapsed_ms": elapsed_ms, "synthetic": bool(job.get("synthetic", False)) or (_env_bool("AGY_BRIDGE_SYNTHETIC") is True), "note": note, **{k: str(job.get(k) or "") for k in ("model", "thinking", "task_type")}, **{k: str(job.get(k) or "") or None for k in ("task_id", "channel", "trigger_id", "decision_id")}}
        for k, fn in (("slot_id", int), ("queue_wait_ms", lambda v: int(round(float(v)))), ("pool", str), ("preset", str), ("account_index", int), ("cascade_hops", int), ("reingest_saved_tokens_est", int), ("source", str), ("caller_kind", str)):
            if job.get(k) is not None and _supports_kw(analytics.record_bridge_run_event, k): kw[k] = fn(job[k])
        analytics.record_bridge_run_event(b_root, **kw)

def autopilot_enable(*, mode: str = "advisory", everyday: bool = True, background_dispatch: bool = True, warm_daemon: Optional[bool] = None, browser_policy: Optional[str] = None, trigger_sensitivity: Optional[str] = None, existing_attached_bg_dispatch: Optional[bool] = None, bridge_root: Optional[str] = None) -> Dict[str, Any]:
    """Enable persistent background Bridge Autopilot (equivalent to `/bridge on`)."""
    eff_mode, raw_cfg = (mode if mode in ("advisory", "hybrid", "enforce", "shadow") else "advisory"), load_guard_config_file(guard_config_path())
    p_pol, p_sens = normalize_browser_policy(browser_policy if browser_policy is not None else raw_cfg.get("browser_policy")), normalize_trigger_sensitivity(trigger_sensitivity if trigger_sensitivity is not None else raw_cfg.get("trigger_sensitivity"))
    p_warm = False if p_pol == "existing-only" else (bool(warm_daemon) if warm_daemon is not None else p_pol == "warm-pool")
    p_att = bool(existing_attached_bg_dispatch) if existing_attached_bg_dispatch is not None else (bool(raw_cfg["existing_attached_bg_dispatch"]) if raw_cfg.get("existing_attached_bg_dispatch") is not None else (p_pol == "existing-first"))
    saved = save_guard_config_patch({"autopilot": True, "mode": eff_mode, "browser_policy": p_pol, "trigger_sensitivity": p_sens, "everyday_auto": bool(everyday), "background_dispatch": bool(background_dispatch), "auto_warm_daemon": bool(p_warm), **({"existing_attached_bg_dispatch": p_att} if existing_attached_bg_dispatch is not None else {})})
    r_pol, r_sens = resolve_browser_policy(cfg=saved, env=os.environ), resolve_trigger_sensitivity(cfg=saved, env=os.environ)
    r_att = eb if (eb := _env_bool("AGY_BRIDGE_EXISTING_ATTACHED_BG_DISPATCH")) is not None else bool(saved.get("existing_attached_bg_dispatch", p_att))
    eff_warm = bool(p_warm) and r_pol != "existing-only" and _env_bool("AGY_BRIDGE_AUTO_WARM") is not False
    warm_res = trigger_background_warm_daemon(bridge_root=bridge_root) if eff_warm else ({"started": False, "skipped": True, "reason": "browser_policy_existing_only"} if (warm_daemon is True and r_pol == "existing-only") else {"skipped": True})
    alive, dinfo = (True, dict(warm_res["daemon"])) if (warm_res.get("already_running") and isinstance(warm_res.get("daemon"), dict)) else ((False, {}) if warm_res.get("started") else probe_warm_daemon(want_status=False, timeout_s=0.10))
    return {"ok": True, "autopilot": True, "mode": eff_mode, "browser_policy": r_pol, "trigger_sensitivity": r_sens, "no_launch": effective_no_launch(cfg=saved), "everyday_auto": bool(everyday), "background_dispatch": bool(background_dispatch), "auto_warm_daemon": eff_warm, "existing_attached_bg_dispatch": r_att, "guard_config_path": str(guard_config_path()), "saved_config": saved, "warm_launch": warm_res, "warm_daemon": dinfo if alive else {"running": False, "warming": bool(warm_res.get("started"))}, "active_jobs": [j for j in list_jobs(limit=10) if j.get("status") in ("queued", "running")]}
def autopilot_disable(*, stop_daemon: bool = False, keep_mode: Optional[str] = None) -> Dict[str, Any]:
    """Disable persistent background Bridge Autopilot (equivalent to `/bridge off`)."""
    tmode = keep_mode if keep_mode in ("off", "shadow", "advisory", "hybrid") else "off"
    saved, stop_res = save_guard_config_patch({"autopilot": False, "background_dispatch": False, "mode": tmode}), {"skipped": True}
    if stop_daemon:
        try:
            rd = _try_import("relay_daemon")
            stop_res = rd.daemon_stop() if rd is not None else {"ok": False, "error": "ImportError: relay_daemon"}
        except Exception as exc: stop_res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    return {"ok": True, "autopilot": False, "mode": tmode, "background_dispatch": False, "guard_config_path": str(guard_config_path()), "saved_config": saved, "daemon_stop": stop_res}
def autopilot_status(*, bridge_root: Optional[str] = None) -> Dict[str, Any]:
    """Return live status of Autopilot config, Warm Pool Daemon, background jobs, and today's usage."""
    cfg, (alive, dinfo), recent = load_autopilot_config(), probe_warm_daemon(want_status=True, timeout_s=0.60), list_jobs(limit=10)
    active, today = [j for j in recent if j.get("status") in ("queued", "running")], {}
    with contextlib.suppress(Exception):
        if (ur := _try_import("usage_report")) is not None:
            rep = ur.build_usage_report(resolve_bridge_root(Path(bridge_root) if bridge_root else None), today_only=True)
            bt, agy, at = rep["bridge_tokens"], rep["agy_savings"], rep["auto_triggers"]
            today = {"completed_tasks": rep["invocations"]["completed_tasks"], "bridge_input_tokens": bt["input_tokens_est"], "bridge_output_tokens": bt["output_tokens_est"], "bridge_tokens_total": bt["total_tokens_est"], "direct_tokens_saved_1x": agy.get("direct_tokens_saved_est", 0), "api_equiv_cost_usd": agy.get("api_equiv_cost_usd", 0.0), "auto_triggers": at["total_triggers"], "everyday_triggers": at["everyday_triggers"], "heavy_triggers": at["heavy_triggers"], "background_dispatched_triggers": at.get("background_dispatched_triggers", 0), "conversion_rate_pct": at["conversion_rate_pct"]}
    sidecar_info: Dict[str, Any] = {"running": False, "available": False}
    with contextlib.suppress(Exception):
        if (ss := _try_import("swarm_sidecar")) is not None and callable(getattr(ss, "get_sidecar_status", None)):
            if isinstance(res_sc := ss.get_sidecar_status(bridge_root), dict):
                sidecar_info = {"available": True, **res_sc}
    return {
        "ok": True, "version": AUTOPILOT_VERSION, "autopilot": bool(cfg.get("autopilot", False)), "mode": cfg.get("mode", "shadow"),
        "browser_policy": cfg.get("browser_policy", DEFAULT_BROWSER_POLICY), "trigger_sensitivity": cfg.get("trigger_sensitivity", DEFAULT_TRIGGER_SENSITIVITY),
        "no_launch": effective_no_launch(cfg=cfg), "launch_pace_seconds": float(cfg.get("launch_pace_seconds", DEFAULT_LAUNCH_PACE_SECONDS)),
        **{k: bool(cfg.get(k, d)) for k, d in (("everyday_auto", True), ("background_dispatch", True), ("auto_warm_daemon", False), ("existing_attached_bg_dispatch", False), ("local_llm_auto", True), ("compact_output_default", True))},
        **{k: int(cfg.get(k, d)) for k, d in (("max_parallel_tabs", DEFAULT_MAX_PARALLEL_TABS), ("max_concurrent_bg_jobs", DEFAULT_MAX_CONCURRENT_BG_JOBS), ("max_heavy_tabs", DEFAULT_MAX_HEAVY_TABS), ("reingest_max_chars", 6000))},
        **{k: cfg.get(k) for k in ("default_everyday_model", "default_everyday_thinking", "default_execution_model", "default_execution_thinking", "default_heavy_model", "default_heavy_thinking")},
        "browser_slot_pool": get_browser_slot_pool_status(bridge_root=Path(bridge_root) if bridge_root else None, max_slots=cfg.get("max_parallel_tabs"), max_heavy_slots=cfg.get("max_heavy_tabs")),
        "swarm_sidecar": sidecar_info,
        "guard_config_path": str(guard_config_path()), "warm_daemon": dinfo if alive else {"running": False, "socket_path": str(resolve_relay_socket_path())},
        "active_jobs_count": len(active), "active_jobs": active, "recent_jobs_count": len(recent), "today": today,
        "reingest_mode": cfg.get("reingest_mode", "structured_digest"), "predispatch_tiers": list(cfg.get("predispatch_tiers", list(VALID_PREDISPATCH_TIERS))),
    }

def _safe_pr(pr: Any, attr: str, fallback: Any, *args: Any, **kwargs: Any) -> Any:
    if pr is not None and hasattr(pr, attr):
        try: return getattr(pr, attr)(*args, **kwargs)
        except Exception as exc: return fallback(exc)
    return fallback(None)

def autopilot_pools(*, bridge_root: Optional[str] = None, allow_live_probe: bool = True) -> Dict[str, Any]:
    """Return live multi-pool readiness: Local :11435, Web Gemini accounts, HTTP API, Warm Pool."""
    cfg, b_root, pr = load_autopilot_config(), resolve_bridge_root(Path(bridge_root) if bridge_root else None), _try_import("pool_router")
    llm_url, ttl_s = _s(cfg.get("local_llm_url") or DEFAULT_AUTOPILOT_CONFIG["local_llm_url"]), float(cfg.get("local_llm_health_ttl_s", 180) or 180)
    local_ok, local_info = _safe_pr(pr, "probe_local_llm_cached", lambda exc: (False, {"healthy": False, "error": type(exc).__name__} if exc else {"healthy": False}), llm_url=llm_url, ttl_s=ttl_s, allow_live_probe=allow_live_probe)
    accts = _safe_pr(pr, "get_account_pool_status", lambda exc: {"error": type(exc).__name__ if exc else "pool_router_unavailable", "accounts": []}, b_root, cfg=cfg)
    api_ok, api_info = _safe_pr(pr, "check_http_api_available", lambda exc: (False, {"available": False, "error": type(exc).__name__ if exc else "pool_router_unavailable"}), cfg=cfg)
    (d_alive, d_info), (c_ready, c_info) = probe_warm_daemon(want_status=True, timeout_s=0.30), probe_existing_chrome_ready(timeout_s=0.05, cfg=cfg, bridge_root=b_root)
    return {
        "ok": True, "version": AUTOPILOT_VERSION, "bridge_root": str(b_root),
        "local_llm": {"auto": bool(cfg.get("local_llm_auto", True)), "healthy": bool(local_ok), "url": llm_url, "model": str(cfg.get("local_llm_model") or DEFAULT_AUTOPILOT_CONFIG["local_llm_model"]), "max_chars": int(cfg.get("local_llm_max_chars", 6000)), "detail": local_info},
        "web_gemini": {"browser_policy": cfg.get("browser_policy", DEFAULT_BROWSER_POLICY), "chrome_ready": bool(c_ready), "chrome_detail": c_info, "model_cascade_enabled": bool(cfg.get("model_cascade_enabled", True)), "allow_local_heavy_fallback": bool(cfg.get("allow_local_heavy_fallback", False)), "accounts": accts},
        "http_api": {"available": bool(api_ok), **{k: v for k, v in api_info.items() if k != "api_key"}},
        "warm_pool": d_info if d_alive else {"running": False, "socket_path": str(resolve_relay_socket_path())},
    }

def _main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="autopilot.py")
    p_w = parser.add_subparsers(dest="cmd", required=True).add_parser("_worker")
    p_w.add_argument("--job-id", required=True)
    p_w.add_argument("--no-cache", action="store_true", default=False)
    args = parser.parse_args(argv)
    if args.cmd != "_worker":
        return 1
    try:
        return _run_background_worker(args.job_id, no_cache=bool(args.no_cache))
    except BaseException as exc:
        with contextlib.suppress(Exception):
            jp = _job_file_path(args.job_id)
            cur = _read_job_file(jp)
            if cur is not None and not _is_terminal_job_status(cur.get("status")):
                stail = _read_stderr_tail(jp.with_suffix(".stderr"))
                _finish_worker_job(jp, cur, "error", 0, lambda rec: rec.update({"phase": str(rec.get("phase") or "probe"), "returncode": 1, **({"stderr_tail": stail} if stail else {}), "error": f"{type(exc).__name__}: {str(exc)[:400]}"}))
        return 1
if __name__ == "__main__": raise SystemExit(_main())
