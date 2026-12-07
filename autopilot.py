#!/usr/bin/env python3
"""Persistent Background Autopilot & Async Job Manager for agy-gemini-bridge."""
from __future__ import annotations

import argparse, contextlib, copy, functools, hashlib, inspect, json, math, os, re, signal, socket, subprocess, sys, time
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from _bridge_util import (
    _atomic_write_json as _shared_atomic_write_json,
    _devtools_active_port_candidates,
    _ensure_secure_dir,
    _home_dir,
    _is_flock_held,
    _pid_alive,
    _probe_tcp_loopback,
    _utc_now_iso,
    load_guard_config_file,
    resolve_bridge_root,
    uuid4_hex,
)

AUTOPILOT_VERSION = "3.2.0"
VALID_BROWSER_POLICIES, DEFAULT_BROWSER_POLICY = ("existing-only", "existing-first", "warm-pool"), "existing-first"
_BROWSER_POLICY_ALIASES = {
    "existing-only": "existing-only", "reuse-existing": "existing-only", "no-launch": "existing-only",
    "existing-first": "existing-first", "auto": "existing-first", "warm-pool": "warm-pool", "warmpool": "warm-pool",
}
VALID_TRIGGER_SENSITIVITIES, DEFAULT_TRIGGER_SENSITIVITY = ("conservative", "balanced", "proactive"), "balanced"
_TRIGGER_SENSITIVITY_ALIASES = {
    "conservative": "conservative", "low": "conservative", "strict": "conservative",
    "balanced": "balanced", "default": "balanced", "medium": "balanced", "normal": "balanced",
    "proactive": "proactive", "high": "proactive", "aggressive": "proactive",
}
VALID_PREDISPATCH_TIERS = ("everyday", "research", "heavy_explicit")
VALID_REINGEST_MODES = ("structured_digest", "truncate", "full")
JOB_TTL_SECONDS, MAX_JOB_FILES, MAX_RESULT_STORED_CHARS = 86400, 200, 65536
WARM_DEBOUNCE_SECONDS, DEDUP_WINDOW_SECONDS, MAX_JOB_TIMEOUT_SECONDS = 15.0, 45.0, 900
_VOLUME_FREE_BYTES, _VOLUME_STEP_BYTES, _VOLUME_STEP_SECONDS = 64 * 1024, 64 * 1024, 60
PLAN_AUDIT_TASK_TYPES = ("architecture", "blind-audit")
EXECUTION_TASK_TYPES = ("content-draft", "design-canvas", "data-analysis")
DEFAULT_MAX_PARALLEL_TABS, MIN_PARALLEL_TABS, MAX_PARALLEL_TABS = 6, 1, 8
DEFAULT_MAX_CONCURRENT_BG_JOBS, MIN_CONCURRENT_BG_JOBS, MAX_CONCURRENT_BG_JOBS = 12, 1, 16
DEFAULT_MAX_HEAVY_TABS, MIN_HEAVY_TABS = 4, 1
DEFAULT_LAUNCH_PACE_SECONDS, MIN_LAUNCH_PACE_SECONDS, MAX_LAUNCH_PACE_SECONDS = 1.5, 0.0, 10.0

DEFAULT_AUTOPILOT_CONFIG: Dict[str, Any] = {
    "autopilot": True, "mode": "advisory", "browser_policy": DEFAULT_BROWSER_POLICY,
    "trigger_sensitivity": DEFAULT_TRIGGER_SENSITIVITY, "everyday_auto": True, "background_dispatch": True,
    "auto_warm_daemon": False, "existing_attached_bg_dispatch": False,
    "default_everyday_model": "4 Hydrogen", "default_everyday_thinking": "High",
    "default_execution_model": "4 Hydrogen", "default_execution_thinking": "High",
    "default_heavy_model": "4 Neon", "default_heavy_thinking": "XHigh",
    "max_parallel_tabs": DEFAULT_MAX_PARALLEL_TABS, "max_concurrent_bg_jobs": DEFAULT_MAX_CONCURRENT_BG_JOBS,
    "max_heavy_tabs": DEFAULT_MAX_HEAVY_TABS, "launch_pace_seconds": DEFAULT_LAUNCH_PACE_SECONDS,
    "bg_dispatch_max_chars": 4000, "local_llm_auto": True,
    "local_llm_url": "http://127.0.0.1:11435/v1/chat/completions", "local_llm_fallback_urls": [],
    "local_llm_api_key_env": "", "local_llm_model": "Qwen3.5-4B-RLVR-v3.2.2-Soup-Q4_K_M",
    "local_llm_max_chars": 6000, "local_llm_short_qa_max_chars": 2500, "local_llm_health_ttl_s": 30,
    "gemini_account_indices": [], "gemini_account_urls": [], "per_account_max_tabs": 3,
    "per_account_max_heavy_tabs": 2, "account_rate_limit_cooldown_s": 900,
    "model_cascade_enabled": True, "allow_local_heavy_fallback": False,
    "api_pool_enabled": False, "api_pool_base_url": "", "api_pool_key_env": "AGY_GEMINI_API_KEY",
    "api_pool_key_env_fallbacks": ["AGY_GEMINI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"],
    "api_pool_model": "gemini-2.5-pro", "response_cache_ttl_s": 900,
    "inline_payload_max_bytes": 49152, "hybrid_small_file_inline_bytes": 16384,
    "upload_stall_fast_fail_s": 12, "reingest_max_chars": 6000, "reingest_mode": "structured_digest",
    "compact_output_default": True, "predispatch_tiers": ["everyday", "research", "heavy_explicit"],
}

_SPAWNED_PROCS: List[subprocess.Popen] = []
_atomic_write_json = functools.partial(_shared_atomic_write_json, mode=0o600, dir_mode=0o700, fsync=True)
_TERMINAL_JOB_STATUSES = frozenset({"done", "error", "cancelled", "failed", "not_found"})
_CORRELATION_ENV_FIELDS: Tuple[Tuple[str, str], ...] = (
    ("trigger_id", "AGY_BRIDGE_TRIGGER_ID"), ("decision_id", "AGY_BRIDGE_DECISION_ID"),
    ("session_hash", "AGY_BRIDGE_SESSION_HASH"), ("offload_id", "AGY_BRIDGE_OFFLOAD_ID"), ("attempt_id", "AGY_BRIDGE_ATTEMPT_ID"),
)
_URL_STRIP_RE = re.compile(r"https?://\S+", re.I)
_DEVTOOLS_WS_FAST_RE = re.compile(r"^/devtools/browser/[A-Za-z0-9._-]+$")
_EXTS = r"py|js|mjs|cjs|ts|tsx|jsx|go|rs|java|c|cc|cpp|h|hpp|rb|php|sh|json|ya?ml|toml|md|sql|csv|log|html|css|vue|svelte"
_LOCAL_CONTEXT_FILE_EXT_RE = re.compile(rf"\b[A-Za-z0-9_./-]+\.(?:{_EXTS})\b", re.I)
_LOCAL_CONTEXT_HINT_RE = re.compile(
    rf"(?:(?:^|[\s\"'`(])(?:/(?:Users|home|tmp|var|opt|etc)/|\./|\.\./|~/)|\b[A-Za-z0-9_./-]+\.(?:{_EXTS})\b"
    r"|\u5f53\u524d(?:\u4ed3\u5e93|\u9879\u76ee|\u76ee\u5f55|\u4ee3\u7801|\u5206\u652f|\u6587\u4ef6|\u62a5\u9519|\u65e5\u5fd7)"
    r"|\u8fd9\u4e2a(?:\u4ed3\u5e93|\u9879\u76ee|\u6587\u4ef6|\u51fd\u6570|\u7c7b|\u6a21\u5757|\u63a5\u53e3|\u811a\u672c|\u62a5\u9519|\u65e5\u5fd7)"
    r"|\u6211\u4eec(?:\u7684)?(?:\u4ed3\u5e93|\u9879\u76ee|\u4ee3\u7801|\u670d\u52a1|\u540e\u7aef|\u524d\u7aef)"
    r"|(?:\u5e2e\u6211|\u76f4\u63a5)?(?:\u6539|\u4fee\u6539|\u4fee\u590d|\u91cd\u6784|\u5220\u9664|\u65b0\u589e|\u63d0\u4ea4|commit|push)\s*(?:\u4ee3\u7801|\u6587\u4ef6|\u51fd\u6570|bug)"
    r"|(?<![A-Za-z])(?:this\s+(?:repo|project|codebase|file|function|module|branch|diff|error|log)|"
    r"our\s+(?:repo|codebase|project)|in\s+this\s+directory|git\s+(?:diff|status|log|branch)|"
    r"(?:local|recent|our|my|this\s+machine'?s?)\s+(?:telemetry|metrics|usage|logs?|processes?|ports?|upgrade\s+(?:metrics|data|logs?|stats?))|"
    r"(?:inspect|check|list|show|kill|debug)\s+(?:running\s+)?(?:processes?|ports?|port\s+usage|daemon|local\s+logs?)|"
    r"on\s+this\s+(?:machine|host|laptop|mac|server))(?![A-Za-z])"
    r"|\u672c\u673a|\u8c03\u53d6|\u672c\u5730(?:\u65e5\u5fd7|\u9065\u6d4b|\u6570\u636e|\u7528\u91cf|\u7edf\u8ba1|\u6587\u4ef6|\u76ee\u5f55|\u4ed3\u5e93|\u670d\u52a1|\u8fdb\u7a0b|\u7aef\u53e3|\u914d\u7f6e|\u62a5\u9519|\u73af\u5883)"
    r"|\u5bbf\u4e3b\u673a(?:\u7aef\u53e3|\u8fdb\u7a0b|\u65e5\u5fd7|\u72b6\u6001|\u5185\u5b58|\u91cd\u542f|oom|\u8d44\u6e90)"
    r"|(?:\u67e5\u770b|\u67e5\u4e00\u4e0b|\u68c0\u67e5|\u7edf\u8ba1|\u6574\u7406|\u6c47\u603b|\u5bfc\u51fa|\u62c9\u53d6|\u6838\u5bf9).{0,16}(?:\u9065\u6d4b|\u7528\u91cf|\u8fdb\u7a0b|\u7aef\u53e3|\u65e5\u5fd7|\u62a5\u9519|\u5347\u7ea7\u540e|\u8fd0\u884c\u6570\u636e|\u7edf\u8ba1\u6570\u636e|\u8017\u65f6)"
    r"|(?:\u5b8c\u6210|\u521a\u521a|\u6628\u5929|\u4eca\u5929|\u6700\u8fd1).{0,24}\u5347\u7ea7\u540e)",
    re.I,
)
_MUTATION_INTENT_RE = re.compile(
    r"(?:(?<![A-Za-z])(?:edit|modify|fix|patch|refactor|delete|remove|rewrite|update|write\s+(?:to|into)|"
    r"apply\s+(?:fix|patch|changes?)|commit|push|merge|rebase)\s+(?:the\s+|this\s+)?(?:file|files|code|bug|line|lines|repo|branch|function|class|module)?(?![A-Za-z])"
    r"|(?:git\s+(?:commit|push|merge|rebase|checkout|reset))|(?:\u4fee\u6539|\u7f16\u8f91|\u4fee\u590d|\u91cd\u6784|\u5220\u9664|\u65b0\u589e|\u5199\u5165|\u8986\u76d6|\u63d0\u4ea4|\u5408\u5e76|\u63a8\u9001|\u6539\u4e00\u4e0b"
    r"|\u540c\u610f\u5408\u5165|\u6279\u51c6.{0,30}\u5408\u5165|(?:^|[\uff0c\u3002\uff01\s])\u5408\u5165|\u6682\u4e0d\u5408\u5165|\u6253\s*(?:Release\s*)?Tag"
    r"|\u4f18\u5316\u4e00\u4e0b.{0,20}(?:table|\u8868\u683c|\u6392\u7248|\u53ef\u89c6\u5316|\u6837\u5f0f|\u5e03\u5c40|UI|\u9875\u9762)"
    r"|\u589e\u52a0(?:\u4e0a|\u65b0\u7684)|\u505a\u4e00\u4e2a.{0,12}\u6a21\u677f|\u66f4\u65b0\s*(?:readme|\u6587\u6863|\u7ed3\u679c|\u77e9\u9635)"
    r"|\u62c9\u53d6\u5230\u672c\u5730|\u90e8\u7f72\u6fc0\u6d3b|\u7acb\u5373(?:\u63a8\u8fdb)?\u6267\u884c|\u6267\u884c\s*/compact|\u62c9\u8d77.{0,12}Swarm))",
    re.I,
)
_SESSION_REFERENTIAL_RE = re.compile(
    r"(?:\u6240\u6709\u4efb\u52a1\u90fd?(?:\u6267\u884c)?\u5b8c\u6210|\u6307\u6807\u8fbe\u5230|\u4e4b\u524d\u4e0d\u662f\u8ba9\u4f60|\u540c\u4e00\u4e2a\u77e9\u9635"
    r"|\u8fd9\u51e0\u4e2a|\u4e0a\u9762(?:\u90a3\u4e2a|\u8fd9\u4e9b)|\u521a\u624d|\u521a\u521a|\u6548\u679c\u4e0d\u9519|\u5dee\u8ddd\u8fd8\u662f\u5f88\u5927|\u9a8c\u6536\u5168\u7eff"
    r"|\u7ee7\u7eed\u63a8\u8fdb|\u5269\u4f59\s*\d*\s*\u9879|\u5f53\u524d\u8fdb\u5ea6|\u4e0b\u4e00\u6b65\u884c\u52a8\u65b9\u6848|\u6253\u5305\u538b\u7f29|\u53d1\u5230\u98de\u4e66"
    r"|(?<![A-Za-z])(?:all\s+tasks?\s+(?:done|completed?)|as\s+(?:we\s+)?discussed|above\s+tables?|previous\s+round|same\s+matrix)(?![A-Za-z]))",
    re.I,
)
_EXPLICIT_BRIDGE_ORCHESTRATION_RE = re.compile(
    r"(?:(?:\u548c|\u4e0e|\u8054\u5408|\u53eb\u4e0a|\u8c03\u7528)\s*(?:agy\s*)?bridge(?:\s*(?:carbo+n|neon|hydrogen|pro))?"
    r"|(?:\u8054\u5408|\u4ea4\u53c9)(?:\u8bc4\u5ba1|\u6838\u5bf9)|\u7ea2\u84dd\u5bf9\u6297\u8fa9\u8bba|/compact)",
    re.I,
)
_EXPLICIT_FILE_TOKEN_RE = re.compile(
    rf"(?:(?<=^)|(?<=[\s\"'`(,;]))(?:(?:\./)?[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*\.(?:{_EXTS}|txt|rst))(?=$|[\s\"'`),;:!?])",
    re.I,
)
_SENSITIVE_FILE_BASENAME_RE = re.compile(r"(?:^\.env(?:\.|$)|\.pem$|\.key$|\.p12$|\.pfx$|id_rsa|id_ed25519|\.netrc$|secrets?\.|credentials?\.)", re.I)
_INLINE_SECRET_RE = re.compile(
    r"(?:AIza[0-9A-Za-z_-]{20,}|gh[pousr]_[0-9A-Za-z]{20,}|github_pat_[0-9A-Za-z_]{20,}|sk-[A-Za-z0-9_-]{20,}"
    r"|1//[0-9A-Za-z_-]{20,}|-----BEGIN\s+[A-Z0-9 ]+PRIVATE\s+KEY-----|(?:api[_-]?key|secret|token|password|passwd)\s*[:=]\s*['\"]?[A-Za-z0-9._/+=-]{12,})",
    re.I,
)


def _repo_root() -> Path: return Path(__file__).resolve().parent
def guard_config_path() -> Path: return _home_dir() / ".config" / "agy-gemini-bridge" / "guard.json"
def cache_root_dir() -> Path: return _home_dir() / ".cache" / "agy-guard"
def jobs_dir() -> Path: return Path(d).expanduser().resolve() if (d := os.environ.get("AGY_BRIDGE_JOBS_DIR", "").strip()) else cache_root_dir() / "jobs"
def _resolve_bridge_root_path(bridge_root: Optional[Path] = None) -> Path: return resolve_bridge_root(bridge_root)


def _reap_spawned_procs() -> None:
    if _SPAWNED_PROCS:
        _SPAWNED_PROCS[:] = [p for p in _SPAWNED_PROCS if _safe_poll(p) is None]


def _safe_poll(proc: subprocess.Popen) -> Optional[int]:
    try:
        return proc.poll()
    except Exception:
        return 0


def _try_import(mod_name: str) -> Any:
    try:
        if (rs := str(_repo_root())) not in sys.path:
            sys.path.insert(0, rs)
        return __import__(mod_name)
    except Exception:
        return None


def _try_import_pool_router() -> Any: return _try_import("pool_router")
def _try_import_prompt_presets() -> Any: return _try_import("prompt_presets")
def _strip_urls_for_context_scan(text: str) -> str: return _URL_STRIP_RE.sub(" ", str(text or ""))
def _read_guard_json_dict() -> Dict[str, Any]: return load_guard_config_file(guard_config_path())


def _env_bool_from(env: Optional[Mapping[str, str]], name: str) -> Optional[bool]:
    raw = str((env if env is not None else os.environ).get(name) or "").strip().lower()
    return True if raw in ("1", "true", "on", "yes") else (False if raw in ("0", "false", "off", "no") else None)


def _env_bool(name: str) -> Optional[bool]: return _env_bool_from(os.environ, name)


def _normalize_enum(raw: Any, aliases: Mapping[str, str], valid: Sequence[str], label: str, default: str, strict: bool) -> str:
    cleaned = str(raw or "").strip().lower().replace("_", "-")
    if cleaned in aliases:
        return aliases[cleaned]
    if strict:
        raise ValueError(f"Invalid {label} {raw!r}; expected one of: {', '.join(valid)}")
    return default


def normalize_browser_policy(raw: Any, *, default: str = DEFAULT_BROWSER_POLICY, strict: bool = False) -> str:
    """Normalize browser_policy string (with aliases) to canonical enum."""
    return _normalize_enum(raw, _BROWSER_POLICY_ALIASES, VALID_BROWSER_POLICIES, "browser_policy", default, strict)


def normalize_trigger_sensitivity(raw: Any, *, default: str = DEFAULT_TRIGGER_SENSITIVITY, strict: bool = False) -> str:
    """Normalize trigger_sensitivity string to canonical enum (conservative | balanced | proactive)."""
    return _normalize_enum(raw, _TRIGGER_SENSITIVITY_ALIASES, VALID_TRIGGER_SENSITIVITIES, "trigger_sensitivity", default, strict)


def resolve_browser_policy(cfg: Optional[Dict[str, Any]] = None, env: Optional[Mapping[str, str]] = None) -> str:
    """Resolve effective browser_policy from env (NO_LAUNCH / BROWSER_POLICY) and guard.json."""
    src_env = env if env is not None else os.environ
    if _env_bool_from(src_env, "AGY_BRIDGE_NO_LAUNCH") is True:
        return "existing-only"
    if (ev := str(src_env.get("AGY_BRIDGE_BROWSER_POLICY") or "").strip().lower().replace("_", "-")) in _BROWSER_POLICY_ALIASES:
        return _BROWSER_POLICY_ALIASES[ev]
    src_cfg = cfg if isinstance(cfg, dict) else _read_guard_json_dict()
    if (rc := src_cfg.get("browser_policy")) is not None and str(rc).strip():
        return normalize_browser_policy(rc)
    return DEFAULT_BROWSER_POLICY


def resolve_trigger_sensitivity(cfg: Optional[Mapping[str, Any]] = None, env: Optional[Mapping[str, str]] = None) -> str:
    """Resolve effective trigger_sensitivity from env (AGY_BRIDGE_TRIGGER_SENSITIVITY) and guard.json."""
    src_env = env if env is not None else os.environ
    if (ev := str(src_env.get("AGY_BRIDGE_TRIGGER_SENSITIVITY") or "").strip().lower().replace("_", "-")) in _TRIGGER_SENSITIVITY_ALIASES:
        return _TRIGGER_SENSITIVITY_ALIASES[ev]
    src_cfg = cfg if isinstance(cfg, Mapping) else _read_guard_json_dict()
    if (rc := src_cfg.get("trigger_sensitivity")) is not None and str(rc).strip():
        return normalize_trigger_sensitivity(rc)
    return DEFAULT_TRIGGER_SENSITIVITY


def effective_no_launch(cfg: Optional[Dict[str, Any]] = None, env: Optional[Mapping[str, str]] = None) -> bool:
    """Return True when launching a new browser / warm daemon is prohibited."""
    src_env = env if env is not None else os.environ
    return _env_bool_from(src_env, "AGY_BRIDGE_NO_LAUNCH") is True or resolve_browser_policy(cfg=cfg, env=src_env) == "existing-only"


def _clamp_int(raw: Any, *, minimum: int, maximum: int) -> Optional[int]:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = int(str(raw).strip()) if isinstance(raw, str) else int(raw)
    except (TypeError, ValueError):
        return None
    return max(minimum, min(maximum, val))


def _clamp_float(raw: Any, *, minimum: float, maximum: float) -> Optional[float]:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(str(raw).strip()) if isinstance(raw, str) else float(raw)
    except (TypeError, ValueError):
        return None
    return max(minimum, min(maximum, val)) if math.isfinite(val) else None


def _resolve_clamped(clamp_fn: Any, explicit: Any, env_key: Optional[str], cfg_key: str, minimum: Any, maximum: Any, default: Any, cfg: Optional[Mapping[str, Any]] = None, env: Optional[Mapping[str, str]] = None) -> Any:
    if (v := clamp_fn(explicit, minimum=minimum, maximum=maximum)) is not None:
        return v
    src_env = env if env is not None else os.environ
    if env_key and (raw_e := str(src_env.get(env_key) or "").strip()) and (v := clamp_fn(raw_e, minimum=minimum, maximum=maximum)) is not None:
        return v
    src_cfg = cfg if isinstance(cfg, Mapping) else _read_guard_json_dict()
    if (v := clamp_fn(src_cfg.get(cfg_key), minimum=minimum, maximum=maximum)) is not None:
        return v
    return default


def resolve_max_parallel_tabs(explicit: Optional[int] = None, *, cfg: Optional[Mapping[str, Any]] = None, env: Optional[Mapping[str, str]] = None) -> int:
    return _resolve_clamped(_clamp_int, explicit, "AGY_BRIDGE_MAX_PARALLEL_TABS", "max_parallel_tabs", MIN_PARALLEL_TABS, MAX_PARALLEL_TABS, DEFAULT_MAX_PARALLEL_TABS, cfg, env)


def resolve_max_concurrent_bg_jobs(*, cfg: Optional[Mapping[str, Any]] = None) -> int:
    return _resolve_clamped(_clamp_int, None, None, "max_concurrent_bg_jobs", MIN_CONCURRENT_BG_JOBS, MAX_CONCURRENT_BG_JOBS, DEFAULT_MAX_CONCURRENT_BG_JOBS, cfg, None)


def resolve_max_heavy_tabs(explicit: Optional[int] = None, *, max_slots: Optional[int] = None, cfg: Optional[Mapping[str, Any]] = None, env: Optional[Mapping[str, str]] = None) -> int:
    src_env, src_cfg = env if env is not None else os.environ, (cfg if isinstance(cfg, Mapping) else _read_guard_json_dict())
    cap = resolve_max_parallel_tabs(explicit=max_slots, cfg=src_cfg, env=src_env)
    return _resolve_clamped(_clamp_int, explicit, "AGY_BRIDGE_MAX_HEAVY_TABS", "max_heavy_tabs", MIN_HEAVY_TABS, cap, max(MIN_HEAVY_TABS, min(cap, DEFAULT_MAX_HEAVY_TABS)), src_cfg, src_env)


def resolve_launch_pace_seconds(explicit: Optional[float] = None, *, cfg: Optional[Mapping[str, Any]] = None, env: Optional[Mapping[str, str]] = None) -> float:
    return _resolve_clamped(_clamp_float, explicit, "AGY_BRIDGE_LAUNCH_PACE_SECONDS", "launch_pace_seconds", MIN_LAUNCH_PACE_SECONDS, MAX_LAUNCH_PACE_SECONDS, DEFAULT_LAUNCH_PACE_SECONDS, cfg, env)


def _clean_str_list(raw: Any, *, lower: bool = False) -> List[str]:
    out: List[str] = []
    if isinstance(raw, (list, tuple)):
        for item in raw:
            s = str(item or "").strip()
            if lower:
                s = s.lower()
            if s and s not in out:
                out.append(s)
    return out


def load_autopilot_config() -> Dict[str, Any]:
    """Load merged autopilot + guard config from ~/.config/agy-gemini-bridge/guard.json."""
    cfg, raw = dict(DEFAULT_AUTOPILOT_CONFIG), _read_guard_json_dict()
    for k in DEFAULT_AUTOPILOT_CONFIG:
        if k in raw and raw[k] is not None:
            cfg[k] = raw[k]
    eff_pol = resolve_browser_policy(cfg=raw, env=os.environ)
    cfg["browser_policy"] = eff_pol
    cfg["trigger_sensitivity"] = resolve_trigger_sensitivity(cfg=raw, env=os.environ)
    cfg["auto_warm_daemon"] = bool(raw["auto_warm_daemon"]) if raw.get("auto_warm_daemon") is not None else (eff_pol == "warm-pool")
    for env_k, cfg_k in (("AGY_BRIDGE_AUTOPILOT", "autopilot"), ("AGY_BRIDGE_EVERYDAY_AUTO", "everyday_auto"), ("AGY_BRIDGE_BG_DISPATCH", "background_dispatch"), ("AGY_BRIDGE_AUTO_WARM", "auto_warm_daemon"), ("AGY_BRIDGE_EXISTING_ATTACHED_BG_DISPATCH", "existing_attached_bg_dispatch"), ("AGY_BRIDGE_LOCAL_LLM_AUTO", "local_llm_auto"), ("AGY_BRIDGE_COMPACT_OUTPUT", "compact_output_default")):
        if (ev := _env_bool(env_k)) is not None:
            cfg[cfg_k] = ev
        else:
            cfg[cfg_k] = bool(cfg.get(cfg_k, DEFAULT_AUTOPILOT_CONFIG[cfg_k]))
    if eff_pol == "existing-only" or _env_bool("AGY_BRIDGE_NO_LAUNCH") is True:
        cfg["auto_warm_daemon"] = False
    if (em := os.environ.get("AGY_BRIDGE_GUARD_MODE", "").strip().lower()) in ("off", "shadow", "advisory", "hybrid", "enforce"):
        cfg["mode"] = em

    eff_tabs = resolve_max_parallel_tabs(cfg=raw, env=os.environ)
    cfg["max_parallel_tabs"] = eff_tabs
    cfg["max_concurrent_bg_jobs"] = resolve_max_concurrent_bg_jobs(cfg=raw)
    cfg["max_heavy_tabs"] = resolve_max_heavy_tabs(max_slots=eff_tabs, cfg=raw, env=os.environ)
    cfg["launch_pace_seconds"] = resolve_launch_pace_seconds(cfg=raw, env=os.environ)
    cfg["bg_dispatch_max_chars"] = _clamp_int(cfg.get("bg_dispatch_max_chars"), minimum=256, maximum=16000) or 4000
    for ek, ck in (("AGY_BRIDGE_LLM_URL", "local_llm_url"), ("AGY_BRIDGE_LLM_MODEL", "local_llm_model")):
        cfg[ck] = os.environ.get(ek, "").strip() or str(cfg.get(ck) or DEFAULT_AUTOPILOT_CONFIG[ck]).strip()
    for ck, mn, mx, dv in (("local_llm_max_chars", 256, 32000, 6000), ("local_llm_short_qa_max_chars", 128, 16000, 2500), ("local_llm_health_ttl_s", 1, 3600, 30), ("per_account_max_tabs", 1, 8, 3), ("account_rate_limit_cooldown_s", 10, 86400, 900), ("inline_payload_max_bytes", 1024, 524288, 49152), ("hybrid_small_file_inline_bytes", 1024, 262144, 16384), ("upload_stall_fast_fail_s", 2, 120, 12)):
        cfg[ck] = _clamp_int(cfg.get(ck), minimum=mn, maximum=mx) or dv
    cfg["per_account_max_heavy_tabs"] = _clamp_int(cfg.get("per_account_max_heavy_tabs"), minimum=1, maximum=cfg["per_account_max_tabs"]) or min(2, cfg["per_account_max_tabs"])
    cfg["response_cache_ttl_s"] = v if (v := _clamp_int(cfg.get("response_cache_ttl_s"), minimum=0, maximum=86400)) is not None else 900
    cfg["reingest_max_chars"] = _clamp_int(os.environ.get("AGY_BRIDGE_REINGEST_MAX_CHARS", "").strip() or cfg.get("reingest_max_chars"), minimum=500, maximum=100000) or 6000
    raw_rm = (os.environ.get("AGY_BRIDGE_REINGEST_MODE", "").strip() or str(cfg.get("reingest_mode") or "structured_digest")).strip().lower()
    cfg["reingest_mode"] = raw_rm if raw_rm in VALID_REINGEST_MODES else "structured_digest"

    clean_idx: List[int] = []
    if isinstance(ri := cfg.get("gemini_account_indices"), (list, tuple)):
        for it in ri:
            with contextlib.suppress(TypeError, ValueError):
                if (idx := int(it)) >= 0 and idx not in clean_idx:
                    clean_idx.append(idx)
    cfg["gemini_account_indices"] = clean_idx
    cfg["gemini_account_urls"] = _clean_str_list(cfg.get("gemini_account_urls"))
    for bk in ("model_cascade_enabled", "allow_local_heavy_fallback", "api_pool_enabled"):
        cfg[bk] = bool(cfg.get(bk, DEFAULT_AUTOPILOT_CONFIG[bk]))
    cfg["api_pool_base_url"] = str(cfg.get("api_pool_base_url") or "").strip()
    cfg["api_pool_key_env"] = str(cfg.get("api_pool_key_env") or "AGY_GEMINI_API_KEY").strip() or "AGY_GEMINI_API_KEY"
    cfg["api_pool_key_env_fallbacks"] = _clean_str_list(cfg.get("api_pool_key_env_fallbacks")) or list(DEFAULT_AUTOPILOT_CONFIG["api_pool_key_env_fallbacks"])
    cfg["api_pool_model"] = str(cfg.get("api_pool_model") or "gemini-2.5-pro").strip() or "gemini-2.5-pro"
    cfg["predispatch_tiers"] = [t for t in _clean_str_list(cfg.get("predispatch_tiers"), lower=True) if t in VALID_PREDISPATCH_TIERS] or list(VALID_PREDISPATCH_TIERS)
    return cfg


def is_heavy_request(model: Optional[str] = None, thinking: Optional[str] = None) -> bool:
    """Return True for heavy Web Gemini model/thinking combinations (Neon, XHigh, or Carbon High/XHigh)."""
    lm, lt = str(model or "").strip().lower(), str(thinking or "").strip().lower()
    return ("neon" in lm) or (lt == "xhigh") or ("carbon" in lm and lt in ("high", "xhigh"))


def _flatten_files_list(raw_files: Any) -> Optional[List[str]]:
    if not raw_files:
        return None
    out: List[str] = []
    def _walk(item: Any) -> None:
        if item is None: return
        if isinstance(item, str):
            out.extend(p.strip() for p in item.split(",") if p.strip())
        elif isinstance(item, (list, tuple, set)):
            for sub in item: _walk(sub)
        elif (s := str(item).strip()): out.append(s)
    _walk(raw_files)
    return out or None


def compute_volume_aware_timeout(base_timeout_s: int, *, files: Optional[Sequence[str]] = None, project: Optional[str] = None) -> int:
    """Add +60s per 64 KiB beyond 64 KiB of attached local files, clamped to [10, 900]."""
    base = max(10, min(MAX_JOB_TIMEOUT_SECONDS, int(base_timeout_s)))
    if not (flat := _flatten_files_list(files)):
        return base
    base_dir = None
    if project and str(project).strip():
        with contextlib.suppress(OSError):
            base_dir = Path(str(project).strip()).expanduser().resolve()
    total_bytes, seen = 0, set()
    for raw in flat:
        with contextlib.suppress(OSError):
            p = Path(raw).expanduser()
            p = p.resolve() if p.is_absolute() else ((base_dir / p) if base_dir is not None else p.resolve())
            if str(p) not in seen and p.is_file():
                seen.add(str(p)); total_bytes += int(p.stat().st_size)
    if total_bytes <= _VOLUME_FREE_BYTES:
        return base
    chunks = (total_bytes - _VOLUME_FREE_BYTES + _VOLUME_STEP_BYTES - 1) // _VOLUME_STEP_BYTES
    return max(10, min(MAX_JOB_TIMEOUT_SECONDS, base + chunks * _VOLUME_STEP_SECONDS))


def resolve_model_routing(cfg: Mapping[str, Any], *, task_type: str = "research", files: Optional[Sequence[str]] = None, diff: bool = False, model: Optional[str] = None, thinking: Optional[str] = None, source: str = "mcp_background") -> Tuple[str, str, int]:
    """Resolve (model, thinking, default_timeout_s) from task tier and explicit overrides."""
    is_pa = bool(files or diff or task_type in PLAN_AUDIT_TASK_TYPES)
    is_ex = (not is_pa) and (task_type in EXECUTION_TASK_TYPES)
    if source != "autopilot_hook" and is_pa:
        tm, tt = str(cfg.get("default_heavy_model") or "4 Neon"), str(cfg.get("default_heavy_thinking") or "XHigh")
    elif source != "autopilot_hook" and is_ex:
        tm, tt = str(cfg.get("default_execution_model") or "4 Hydrogen"), str(cfg.get("default_execution_thinking") or "High")
    elif is_pa:
        tm, tt = str(cfg.get("default_heavy_model") or "4 Neon"), str(cfg.get("default_heavy_thinking") or "XHigh")
    elif is_ex:
        tm, tt = str(cfg.get("default_execution_model") or "4 Hydrogen"), str(cfg.get("default_execution_thinking") or "High")
    else:
        tm, tt = str(cfg.get("default_everyday_model") or "4 Hydrogen"), str(cfg.get("default_everyday_thinking") or "High")
    rm, rt = str(model or "").strip(), str(thinking or "").strip()
    em = rm or tm
    if rt:
        et = rt
    elif rm:
        lm = rm.lower()
        et = str(cfg.get("default_heavy_thinking") or "XHigh") if "neon" in lm else (str(cfg.get("default_execution_thinking") or "High") if "hydrogen" in lm else ("Low" if "carbon" in lm else tt))
    else:
        et = tt
    lm, lt, fd = em.lower(), et.lower(), bool(files or diff)
    if (is_heavy_request(em, et) and (lt in ("high", "xhigh") or fd)) or (fd and (lt in ("high", "xhigh") or "neon" in lm or "carbon" in lm)):
        return em, et, 360
    return em, et, (240 if (is_pa or is_ex or "neon" in lm or "hydrogen" in lm) else 180)


@contextlib.contextmanager
def _sidecar_flock(lock_path: Path) -> Iterator[None]:
    _ensure_secure_dir(lock_path.parent)
    if fcntl is None:
        yield; return
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        with contextlib.suppress(OSError): os.chmod(lock_path, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try: yield
        finally:
            with contextlib.suppress(OSError): fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        with contextlib.suppress(OSError): os.close(fd)


@contextlib.contextmanager
def _guard_config_lock(cfg_path: Optional[Path] = None) -> Iterator[None]:
    target = cfg_path if cfg_path is not None else guard_config_path()
    with _sidecar_flock(target.with_name(target.name + ".lock")):
        yield


def save_guard_config_patch(patch: Dict[str, Any]) -> Dict[str, Any]:
    """Atomically patch guard.json under exclusive lock, failing closed on corruption."""
    cfg_path = guard_config_path()
    with _guard_config_lock(cfg_path):
        existing: Dict[str, Any] = {}
        if os.path.lexists(cfg_path):
            try:
                raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError(f"Refusing to overwrite corrupted guard.json at {cfg_path}: {type(exc).__name__}: {exc}") from exc
            if not isinstance(raw, dict):
                raise ValueError(f"Refusing to overwrite corrupted guard.json at {cfg_path}: expected JSON object, got {type(raw).__name__}")
            existing = dict(raw)
        existing.update(patch)
        _atomic_write_json(cfg_path, existing)
        return existing


def resolve_relay_socket_path() -> Path:
    if (es := os.environ.get("AGY_BRIDGE_RELAY_SOCK", "").strip()):
        return Path(es).expanduser().resolve()
    return resolve_bridge_root().parent / "relay.sock"


def probe_warm_daemon(socket_path: Optional[Path] = None, *, timeout_s: Optional[float] = None, want_status: bool = False) -> Tuple[bool, Dict[str, Any]]:
    """Ultra-fast AF_UNIX ping/status probe against WarmPoolDaemon (<5ms for ping)."""
    sock_path = Path(socket_path) if socket_path else resolve_relay_socket_path()
    if not sock_path.exists():
        return False, {"running": False, "socket_path": str(sock_path)}
    eff_t = float(timeout_s) if timeout_s is not None else (0.60 if want_status else 0.10)
    sock: Optional[socket.socket] = None
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(eff_t)
        sock.connect(str(sock_path))
        sock.sendall((json.dumps({"op": "status" if want_status else "ping"}, separators=(",", ":")) + "\n").encode("utf-8"))
        buf = bytearray()
        while len(buf) < 65536 and (chunk := sock.recv(4096)):
            buf.extend(chunk)
            if b"\n" in chunk: break
        line = bytes(buf).split(b"\n", 1)[0].decode("utf-8", errors="replace").strip()
        if not line:
            return False, {"running": False, "socket_path": str(sock_path)}
        data = json.loads(line)
        if isinstance(data, dict) and data.get("ok"):
            data.setdefault("running", True); data.setdefault("socket_path", str(sock_path))
            return True, data
        return False, {"running": False, "socket_path": str(sock_path), "raw": data}
    except Exception as exc:
        return False, {"running": False, "socket_path": str(sock_path), "error": type(exc).__name__}
    finally:
        if sock is not None:
            with contextlib.suppress(OSError): sock.close()


def trigger_background_warm_daemon(*, force: bool = False, pool_size: Optional[int] = None, bridge_root: Optional[str] = None) -> Dict[str, Any]:
    """Non-blockingly spawn `agy-bridge --no-sync daemon start` in background with debounce."""
    if _env_bool("AGY_BRIDGE_AUTO_WARM") is False:
        return {"started": False, "skipped": True, "reason": "auto_warm_disabled"}
    if effective_no_launch():
        return {"started": False, "skipped": True, "reason": "browser_policy_existing_only"}
    alive, info = probe_warm_daemon(timeout_s=0.06)
    if alive:
        return {"started": False, "already_running": True, "daemon": info}
    db_file, now = cache_root_dir() / ".warm_debounce", time.time()
    if not force and db_file.is_file():
        with contextlib.suppress(OSError):
            if 0 <= (age := now - db_file.stat().st_mtime) < WARM_DEBOUNCE_SECONDS:
                return {"started": False, "already_running": False, "debounced": True, "age_s": round(age, 2)}
    with contextlib.suppress(OSError):
        _ensure_secure_dir(cache_root_dir()); db_file.write_text(f"{now:.3f}\n", encoding="utf-8")
    bridge_py = _repo_root() / "bridge.py"
    if not bridge_py.is_file():
        return {"started": False, "error": f"bridge.py not found at {bridge_py}"}
    cmd = [sys.executable, "-B", str(bridge_py), "--no-sync"] + (["--bridge-root", str(bridge_root)] if bridge_root else []) + ["daemon", "start"] + (["--pool-size", str(int(pool_size))] if pool_size is not None else [])
    env = {**os.environ, "AGY_DISABLE_BRIDGE_GUARD_HOOK": "1"}
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True, env=env)
        _SPAWNED_PROCS.append(proc); _reap_spawned_procs()
        return {"started": True, "already_running": False, "launcher_pid": proc.pid}
    except Exception as exc:
        return {"started": False, "error": f"{type(exc).__name__}: {exc}"}


def read_local_llm_health_cached(cfg: Optional[Mapping[str, Any]] = None) -> Tuple[bool, Dict[str, Any]]:
    """Read cached local :11435 health strictly from disk (ZERO live network sockets)."""
    eff_cfg = cfg if cfg is not None else load_autopilot_config()
    llm_url = str(eff_cfg.get("local_llm_url") or DEFAULT_AUTOPILOT_CONFIG["local_llm_url"]).strip()
    try: ttl_s = max(1.0, float(eff_cfg.get("local_llm_health_ttl_s", 30) or 30))
    except (TypeError, ValueError): ttl_s = 30.0
    if (pr := sys.modules.get("pool_router")) is not None and hasattr(pr, "probe_local_llm_cached"):
        with contextlib.suppress(Exception):
            return pr.probe_local_llm_cached(llm_url=llm_url, ttl_s=ttl_s, allow_live_probe=False)
    raw_cache = os.environ.get("AGY_BRIDGE_LOCAL_HEALTH_CACHE", "").strip()
    cp = Path(raw_cache).expanduser() if raw_cache else (_home_dir() / ".cache" / "agy-gemini-bridge" / "local_llm_health.json")
    if not cp.is_file():
        return False, {"healthy": False, "cached": False, "reason": "cache_missing", "cache_path": str(cp)}
    try:
        data = json.loads(cp.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return False, {"healthy": False, "cached": False, "reason": "invalid_cache"}
        if (cu := str(data.get("llm_url") or data.get("url") or "").strip().rstrip("/")) and cu != llm_url.rstrip("/"):
            return False, {"healthy": False, "cached": False, "reason": "url_mismatch"}
        ts_val = next((data.get(k) for k in ("checked_at", "checked_at_ts", "ts", "timestamp") if data.get(k) is not None), None)
        age = time.time() - (float(ts_val) if ts_val is not None else cp.stat().st_mtime)
        if age < 0 or age > ttl_s:
            return False, {"healthy": False, "cached": True, "stale": True, "age_s": round(age, 2)}
        return bool(data.get("healthy", False)), {**data, "cached": True, "age_s": round(age, 2)}
    except Exception:
        return False, {"healthy": False, "cached": False, "reason": "cache_read_error"}


def extract_explicit_existing_files(prompt: str, cwd: Optional[str] = None, max_files: int = 8, max_total_bytes: int = 262144) -> List[str]:
    """Resolve real readable repo-relative files explicitly mentioned in a prompt."""
    cleaned = _strip_urls_for_context_scan(str(prompt or ""))
    if not cleaned.strip() or max_files <= 0 or max_total_bytes <= 0:
        return []
    if not (matches := list(_EXPLICIT_FILE_TOKEN_RE.finditer(cleaned))):
        return []
    try:
        base_dir = Path(cwd).expanduser().resolve() if cwd and str(cwd).strip() else Path.cwd().resolve()
    except OSError:
        return []
    if not base_dir.is_dir():
        return []
    resolved, seen, total_bytes = [], set(), 0
    for m in matches:
        tok = m.group(0).strip().strip("`\"'(),;:")
        if not tok or tok.startswith("~"):
            continue
        try:
            cp = Path(tok)
            full = cp.resolve() if cp.is_absolute() else (base_dir / cp).resolve()
            rel = full.relative_to(base_dir).as_posix()
            if not rel or rel == "." or rel in seen or _SENSITIVE_FILE_BASENAME_RE.search(full.name):
                continue
            if not full.is_file() or not os.access(str(full), os.R_OK):
                continue
            sz = int(full.stat().st_size)
        except (OSError, ValueError):
            continue
        if 0 < sz <= max_total_bytes and total_bytes + sz <= max_total_bytes:
            seen.add(rel); resolved.append(rel); total_bytes += sz
            if len(resolved) >= max_files: break
    return resolved


def compact_result_for_reingest(result_text: str, result_path: Optional[str] = None, *, max_chars: int = 6000, mode: str = "structured_digest") -> Dict[str, Any]:
    """Compact oversized bridge output for AGY re-ingestion while preserving disk archive."""
    raw, eff_mode = str(result_text or ""), str(mode or "structured_digest").strip().lower()
    orig_len = len(raw)
    if eff_mode == "full" or orig_len <= max_chars:
        return {"text": raw, "compacted": False, "original_chars": orig_len, "compacted_chars": orig_len, "saved_chars": 0, "headings": [], "filler_chars_removed": 0}
    if (pp := _try_import_prompt_presets()) is not None and hasattr(pp, "compact_for_agy_reingest"):
        with contextlib.suppress(Exception):
            res = pp.compact_for_agy_reingest(raw, result_path=result_path, max_chars=max_chars, mode=eff_mode)
            if isinstance(res, dict) and isinstance(res.get("text"), str): return res
    headings = [ln.strip() for ln in raw.splitlines() if ln.lstrip().startswith("#") and len(ln.strip()) <= 120][:24]
    pointer = f"\n\n[Full output archived at {result_path}]" if result_path else "\n\n[Output truncated for re-ingestion]"
    if eff_mode == "truncate":
        comp = raw[: max(200, max_chars - len(pointer))].rstrip() + pointer
    else:
        hb = ("## Headings\n" + "\n".join(f"- {h}" for h in headings[:16]) + "\n\n") if headings else ""
        budget = max(400, max_chars - len(hb) - len(pointer) - 64)
        hc = min(2400, max(200, int(budget * 0.65)))
        tc = min(1200, max(100, budget - hc))
        hp, tp = raw[:hc].rstrip(), (raw[-tc:].lstrip() if tc > 0 else "")
        comp = f"{hb}{hp}\n\n... [omitted {max(0, orig_len - len(hp) - len(tp))} chars; structured digest] ...\n\n{tp}{pointer}"
        if len(comp) > max_chars:
            comp = comp[: max(200, max_chars - len(pointer))].rstrip() + pointer
    return {"text": comp, "compacted": True, "original_chars": orig_len, "compacted_chars": len(comp), "saved_chars": max(0, orig_len - len(comp)), "headings": headings, "filler_chars_removed": 0}


_SAFETY_RULES: Tuple[Tuple[str, re.Pattern], ...] = (
    ("mutation_intent", _MUTATION_INTENT_RE),
    ("session_referential", _SESSION_REFERENTIAL_RE),
    ("explicit_bridge_orchestration", _EXPLICIT_BRIDGE_ORCHESTRATION_RE),
    ("references_local_context", _LOCAL_CONTEXT_HINT_RE),
)


def is_safe_for_background_predispatch(prompt: str, *, tier: str, max_chars: int = 4000, browser_policy: Optional[str] = None, daemon_alive: Optional[bool] = None, existing_attached_bg_dispatch: Optional[bool] = None, cfg: Optional[Mapping[str, Any]] = None) -> Tuple[bool, str]:
    """Decide whether a prompt is safe to speculatively pre-dispatch without local files."""
    text = str(prompt or "").strip()
    if not text: return False, "empty_prompt"
    if tier != "everyday": return False, "not_everyday_tier"
    if len(text) > max_chars: return False, "exceeds_max_chars"
    scan_text = _strip_urls_for_context_scan(text)
    for reason, pat in _SAFETY_RULES:
        if pat.search(scan_text): return False, reason
    if _INLINE_SECRET_RE.search(text): return False, "possible_inline_secret"
    eff_pol = normalize_browser_policy(browser_policy) if browser_policy is not None else resolve_browser_policy(cfg=cfg)
    if eff_pol != "warm-pool":
        if existing_attached_bg_dispatch is not None:
            eff_att = bool(existing_attached_bg_dispatch)
        elif (eb := _env_bool("AGY_BRIDGE_EXISTING_ATTACHED_BG_DISPATCH")) is not None:
            eff_att = eb
        else:
            eff_att = bool((cfg if cfg is not None else load_autopilot_config()).get("existing_attached_bg_dispatch", False))
        if not eff_att: return False, "existing_chrome_policy"
        ready, _ = probe_existing_chrome_ready(timeout_s=0.01, cfg=cfg)
        return (True, "eligible") if ready else (False, "existing_chrome_not_ready")
    if daemon_alive is False or (daemon_alive is None and not probe_warm_daemon(want_status=False, timeout_s=0.06)[0]):
        return False, "daemon_not_running"
    return True, "eligible"


def _no_disp(reason: str, files: Sequence[str] = ()) -> Dict[str, Any]:
    return {"dispatch": False, "tier": None, "pool": None, "files": list(files), "reason": reason}


def evaluate_predispatch_plan(
    prompt: str, *, tier: str = "everyday", cwd: Optional[str] = None, cfg: Optional[Mapping[str, Any]] = None,
    local_llm_healthy: bool = False, chrome_ready: bool = False, daemon_alive: bool = False,
    repo_planning: bool = False, execution_writing: bool = False, task_type: Optional[str] = None,
    model: Optional[str] = None, thinking: Optional[str] = None,
) -> Dict[str, Any]:
    """Evaluate 3-tier background pre-dispatch plan with zero live network sockets."""
    eff_cfg = {**DEFAULT_AUTOPILOT_CONFIG, **dict(cfg)} if cfg is not None else load_autopilot_config()
    text = str(prompt or "").strip()
    if not text: return _no_disp("empty_prompt")
    if not bool(eff_cfg.get("autopilot", True)): return _no_disp("autopilot_off")
    if not bool(eff_cfg.get("background_dispatch", True)): return _no_disp("bg_dispatch_disabled")
    if _INLINE_SECRET_RE.search(text): return _no_disp("possible_inline_secret")

    scan_text, files = _strip_urls_for_context_scan(text), extract_explicit_existing_files(text, cwd=cwd)
    for reason, pat in _SAFETY_RULES[:3]:
        if pat.search(scan_text): return _no_disp(reason, files)
    has_local = bool(_LOCAL_CONTEXT_HINT_RE.search(scan_text))
    compact = bool(eff_cfg.get("compact_output_default", True))
    tiers = _clean_str_list(eff_cfg.get("predispatch_tiers"), lower=True) or list(VALID_PREDISPATCH_TIERS)
    norm_tier = str(tier or "everyday").strip().lower()
    eff_tt = str(task_type or ("content-draft" if execution_writing else "research")).strip()
    allow_lh = bool(eff_cfg.get("allow_local_heavy_fallback", False))
    heavy_a = bool(repo_planning or eff_tt in PLAN_AUDIT_TASK_TYPES or norm_tier == "heavy_explicit" or (norm_tier == "heavy" and not allow_lh))

    if bool(eff_cfg.get("local_llm_auto", True)) and local_llm_healthy and len(text) <= int(eff_cfg.get("local_llm_max_chars", 6000) or 6000) and not files and not has_local and (norm_tier in ("everyday", "research") or allow_lh) and not heavy_a:
        return {"dispatch": True, "tier": "local", "pool": "local-llm", "mode": "local-llm", "model": str(eff_cfg.get("local_llm_model") or DEFAULT_AUTOPILOT_CONFIG["local_llm_model"]), "thinking": "Low", "task_type": "research", "files": [], "preset": None, "compact": compact, "reason": "local_llm_fast_predispatch"}

    if not (chrome_ready or daemon_alive):
        if has_local and not files: return _no_disp("references_local_context")
        if resolve_browser_policy(cfg=eff_cfg) == "warm-pool": return _no_disp("daemon_not_running")
        return _no_disp("existing_chrome_not_ready" if bool(eff_cfg.get("existing_attached_bg_dispatch", False)) else "existing_chrome_policy")

    ev_m = str(model or eff_cfg.get("default_execution_model" if execution_writing else "default_everyday_model") or "4 Hydrogen")
    ev_t = str(thinking or eff_cfg.get("default_execution_thinking" if execution_writing else "default_everyday_thinking") or "High")
    bg_max = int(eff_cfg.get("bg_dispatch_max_chars", 4000) or 4000)

    if norm_tier == "everyday" and "everyday" in tiers and len(text) <= bg_max and not files and not has_local:
        return {"dispatch": True, "tier": "everyday", "pool": "web-gemini", "mode": "auto", "model": ev_m, "thinking": ev_t, "task_type": eff_tt, "files": [], "preset": None, "compact": compact, "reason": "everyday_web_predispatch"}
    if norm_tier == "research" and "research" in tiers and not files and not has_local and len(text) <= 12000:
        rm = str(model or (eff_cfg.get("default_heavy_model") if repo_planning else ev_m) or "4 Hydrogen")
        rt = str(thinking or (eff_cfg.get("default_heavy_thinking") if repo_planning else ev_t) or "High")
        rtt = "architecture" if (repo_planning or eff_tt == "architecture") else eff_tt
        return {"dispatch": True, "tier": "research", "pool": "web-gemini", "mode": "auto", "model": rm, "thinking": rt, "task_type": rtt, "files": [], "preset": ("wish-plan" if rtt == "architecture" else None), "compact": compact, "reason": "research_self_contained_predispatch"}
    if "heavy_explicit" in tiers and len(files) >= 1:
        r_set, r_names = set(files), {Path(f).name for f in files}
        if not [mf for m in _LOCAL_CONTEXT_FILE_EXT_RE.finditer(scan_text) if (mf := m.group(0).strip().lstrip("./")) not in r_set and Path(mf).name not in r_names]:
            hm = str(model or eff_cfg.get("default_heavy_model") or "4 Neon")
            ht = str(thinking or eff_cfg.get("default_heavy_thinking") or "XHigh")
            htt = str(task_type or ("architecture" if repo_planning else "research"))
            return {"dispatch": True, "tier": "heavy_explicit", "pool": "web-gemini", "mode": "auto", "model": hm, "thinking": ht, "task_type": htt, "files": files, "preset": ("wish-audit" if htt == "blind-audit" else None), "compact": compact, "reason": "heavy_explicit_files_predispatch"}
    if has_local: return _no_disp("references_local_context", files)
    return _no_disp("exceeds_max_chars" if len(text) > bg_max else "not_eligible", files)


def _compute_prompt_hash(prompt: str, task_type: str, model: str, thinking: str) -> str:
    return hashlib.sha256(f"{task_type}|{model}|{thinking}|{prompt[:2048]}".encode("utf-8", errors="ignore")).hexdigest()[:16]


def _job_file_path(job_id: str) -> Path:
    if not (safe_id := re.sub(r"[^A-Za-z0-9_-]+", "", str(job_id or ""))[:64]):
        raise ValueError("Invalid job_id")
    return jobs_dir() / f"{safe_id}.json"


def _read_job_file(path: Path) -> Optional[Dict[str, Any]]:
    for attempt in range(3):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (json.JSONDecodeError, ValueError):
            if attempt < 2 and path.exists():
                time.sleep(0.005)
                continue
            return None
        except Exception:
            return None
    return None


def _is_terminal_job_status(status: Any) -> bool: return str(status or "") in _TERMINAL_JOB_STATUSES
def _is_forbidden_transition(prev_s: str, next_s: str) -> bool: return bool(prev_s and prev_s != next_s and (prev_s in _TERMINAL_JOB_STATUSES or (prev_s == "running" and next_s == "queued")))


@contextlib.contextmanager
def _jobs_dir_lock(jobs_root: Optional[Path] = None) -> Iterator[None]:
    with _sidecar_flock((jobs_root if jobs_root is not None else jobs_dir()) / ".jobs.lock"): yield


@contextlib.contextmanager
def _job_lock(job_path: Path) -> Iterator[None]:
    with _sidecar_flock(job_path.with_suffix(".lock")): yield


def _mutate_job(job_path: Path, mutator: Callable[[Dict[str, Any]], Any], fallback_record: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Atomically read, mutate, enforce monotonic transitions, and write job JSON under <job_id>.lock."""
    with _job_lock(job_path):
        disk_rec = _read_job_file(job_path)
        if disk_rec is not None: base = copy.deepcopy(disk_rec)
        elif fallback_record is not None: base = copy.deepcopy(fallback_record)
        else: raise FileNotFoundError(f"Job record missing or unreadable: {job_path}")
        snap = copy.deepcopy(base)
        mutator(base)
        if _is_forbidden_transition(str(snap.get("status") or ""), str(base.get("status") or "")):
            base = snap
        if disk_rec is None or base != snap:
            _atomic_write_json(job_path, base)
        return base


def _is_bare_or_missing_chat_url(url: Any) -> bool:
    base = str(url or "").strip().split("?", 1)[0].split("#", 1)[0].rstrip("/")
    return not base or base == "/app" or base.endswith("/app")


def _read_chat_url_sidecar(job_path: Path) -> str:
    with contextlib.suppress(OSError):
        if (sc := job_path.with_suffix(".chat_url")).is_file():
            for ln in sc.read_text(encoding="utf-8", errors="replace").splitlines():
                if ln.strip(): return ln.strip()
    return ""


def _populate_chat_url_from_sidecar(job: Dict[str, Any], job_path: Path) -> None:
    if _is_bare_or_missing_chat_url(job.get("chat_url")) and (sc := _read_chat_url_sidecar(job_path)):
        if not _is_bare_or_missing_chat_url(sc) or not str(job.get("chat_url") or "").strip():
            job["chat_url"] = sc


def _worker_env_vars(job_record: Mapping[str, Any], job_path: Path) -> Dict[str, str]:
    env = {"AGY_DISABLE_BRIDGE_GUARD_HOOK": "1", "AGY_BRIDGE_CHAT_URL_FILE": str(job_path.with_suffix(".chat_url"))}
    for f, k in _CORRELATION_ENV_FIELDS:
        if (v := str(job_record.get(f) or "").strip()): env[k] = v
    return env


def _build_worker_env(job_record: Mapping[str, Any], job_path: Path, base_env: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    return {**(base_env if base_env is not None else os.environ), **_worker_env_vars(job_record, job_path)}


@contextlib.contextmanager
def _scoped_worker_env(job_record: Mapping[str, Any], job_path: Path) -> Iterator[None]:
    desired = _worker_env_vars(job_record, job_path)
    prev = {k: os.environ.get(k) for k in desired}
    os.environ.update(desired)
    try: yield
    finally:
        for k, v in prev.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


def is_browser_harness_lock_busy(bridge_root: Optional[Path] = None) -> bool:
    return _is_flock_held(_resolve_bridge_root_path(bridge_root) / "00_STATE" / "browser_harness.lock")


def get_browser_slot_pool_status(bridge_root: Optional[Path] = None, max_slots: Optional[int] = None, max_heavy_slots: Optional[int] = None) -> Dict[str, Any]:
    """Non-blocking probe of legacy browser_harness.lock, slot locks, and optional heavy-tab pool."""
    k = resolve_max_parallel_tabs(explicit=max_slots)
    h = resolve_max_heavy_tabs(explicit=max_heavy_slots, max_slots=k)
    root = _resolve_bridge_root_path(bridge_root)
    if (wr := _try_import("web_relay")) is not None and callable(rp := getattr(wr, "get_browser_slot_pool_status", None)):
        with contextlib.suppress(Exception):
            kw: Dict[str, Any] = {"bridge_root": root, "max_slots": k}
            with contextlib.suppress(TypeError, ValueError):
                ps = inspect.signature(rp).parameters
                if "max_heavy_slots" in ps or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in ps.values()):
                    kw["max_heavy_slots"] = h
            if isinstance(res := rp(**kw), dict): return dict(res)
    return _probe_browser_slot_locks_fast(bridge_root=root, max_slots=k, max_heavy_slots=h)


_ORIG_GET_BROWSER_SLOT_POOL_STATUS = get_browser_slot_pool_status


def _probe_browser_slot_locks_fast(bridge_root: Optional[Path] = None, max_slots: int = DEFAULT_MAX_PARALLEL_TABS, max_heavy_slots: Optional[int] = None) -> Dict[str, Any]:
    state_dir = _resolve_bridge_root_path(bridge_root) / "00_STATE"
    legacy = _is_flock_held(state_dir / "browser_harness.lock")
    sdir = state_dir / "browser_slots"
    busy_ids = [i for i in range(max_slots) if _is_flock_held(sdir / f"slot_{i}.lock")]
    h = max(MIN_HEAVY_TABS, min(max_slots, int(max_heavy_slots) if max_heavy_slots is not None else DEFAULT_MAX_HEAVY_TABS))
    h_busy_ids = [i for i in range(h) if _is_flock_held(sdir / f"heavy_{i}.lock")]
    return {
        "max_slots": max_slots, "busy_slots": len(busy_ids), "free_slots": 0 if legacy else max(0, max_slots - len(busy_ids)),
        "busy_slot_ids": busy_ids, "legacy_lock_held": legacy, "all_busy": legacy or len(busy_ids) >= max_slots,
        "max_heavy_slots": h, "heavy_busy_slots": len(h_busy_ids), "heavy_free_slots": 0 if legacy else max(0, h - len(h_busy_ids)),
        "heavy_busy_slot_ids": h_busy_ids, "heavy_all_busy": legacy or len(h_busy_ids) >= h,
    }


def get_browser_slot_summary(bridge_root: Optional[Path] = None, max_slots: Optional[int] = None, max_heavy_slots: Optional[int] = None) -> Dict[str, Any]:
    if "web_relay" in sys.modules or get_browser_slot_pool_status is not _ORIG_GET_BROWSER_SLOT_POOL_STATUS:
        return get_browser_slot_pool_status(bridge_root=bridge_root, max_slots=max_slots, max_heavy_slots=max_heavy_slots)
    k = resolve_max_parallel_tabs(explicit=max_slots)
    return _probe_browser_slot_locks_fast(bridge_root=bridge_root, max_slots=k, max_heavy_slots=resolve_max_heavy_tabs(explicit=max_heavy_slots, max_slots=k))


def _is_fn_monkeypatched(mod: Any, attr: str, expected_mod: str) -> bool:
    fn = getattr(mod, attr, None)
    return fn is not None and (type(fn).__module__.startswith("unittest.mock") or hasattr(fn, "assert_called") or getattr(fn, "__module__", None) != expected_mod or getattr(fn, "__name__", None) != attr)


def _read_devtools_port_fast(path: Path) -> Optional[int]:
    try:
        if not path.is_file() or not (raw := path.read_bytes()) or len(raw) > 4096 or b"\r" in raw or b"\x00" in raw:
            return None
        lines = raw.decode("utf-8", errors="strict").split("\n")
        if lines and lines[-1] == "": lines = lines[:-1]
        if len(lines) != 2 or not (ps := lines[0]) or ps != ps.strip() or not ps.isdigit() or not (1 <= (port := int(ps)) <= 65535):
            return None
        ws = lines[1]
        return port if ws and ws == ws.strip() and not any(c.isspace() for c in ws) and _DEVTOOLS_WS_FAST_RE.match(ws) else None
    except (OSError, UnicodeDecodeError, ValueError):
        return None


def _probe_chrome_devtools_fast(timeout_s: float = 0.01, cdp_url: Optional[str] = None) -> Dict[str, Any]:
    deadline = time.monotonic() + max(0.002, float(timeout_s))
    port = int(rp) if (rp := os.environ.get("AGY_BRIDGE_CDP_PORT", "").strip()).isdigit() and 1 <= int(rp) <= 65535 else 9222
    if cdp_url and (m := re.match(r"^https?://(?:127\.0\.0\.1|localhost|\[::1\]):(\d+)", str(cdp_url).strip(), re.I)) and 1 <= int(m.group(1)) <= 65535:
        port = int(m.group(1))
    if (rem := deadline - time.monotonic()) > 0 and _probe_tcp_loopback(port, timeout=max(0.002, min(float(timeout_s), rem))):
        return {"reachable": True, "state": "tcp_ok", "source": "cdp_tcp", "port": port}
    stale = None
    for cand in _devtools_active_port_candidates():
        if (rem := deadline - time.monotonic()) <= 0: break
        if (dp := _read_devtools_port_fast(Path(cand))) is None: continue
        if _probe_tcp_loopback(dp, timeout=max(0.002, min(float(timeout_s), rem))):
            return {"reachable": True, "state": "ws_available", "source": "DevToolsActivePort", "port": dp}
        if stale is None: stale = dp
    return {"reachable": False, "state": "stale", "source": "DevToolsActivePort", "port": stale} if stale is not None else {"reachable": False, "state": "unreachable", "source": None, "port": port}


def probe_existing_chrome_ready(timeout_s: float = 0.01, cfg: Optional[Mapping[str, Any]] = None, *, bridge_root: Optional[Path] = None, cdp_url: Optional[str] = None) -> Tuple[bool, Dict[str, Any]]:
    """Fast fail-closed check for an attached Chrome DevTools port + free non-heavy slot."""
    eff_t = max(0.002, min(1.0, float(timeout_s)))
    try:
        eff_cfg = cfg if cfg is not None else load_autopilot_config()
        max_tabs = resolve_max_parallel_tabs(cfg=eff_cfg, env=os.environ)
        max_heavy = resolve_max_heavy_tabs(max_slots=max_tabs, cfg=eff_cfg, env=os.environ)
        slots = get_browser_slot_summary(bridge_root=bridge_root, max_slots=max_tabs, max_heavy_slots=max_heavy)
        if not isinstance(slots, dict):
            return False, {"ready": False, "reason": "invalid_slot_summary"}
        legacy = bool(slots.get("legacy_lock_held", False))
        eff_max = int(slots.get("max_slots") or max_tabs)
        busy = eff_max if legacy else int(slots.get("busy_slots") or 0)
        free = max(0, eff_max - busy)
        if legacy or bool(slots.get("all_busy", False)) or busy >= eff_max:
            return False, {"ready": False, "reason": "no_free_browser_slot", "busy_slots": busy, "max_parallel_tabs": eff_max, "free_slots": free, "slot_summary": slots}
        wr = sys.modules.get("web_relay")
        disc = wr.discover_cdp_endpoint(cdp_url=cdp_url or getattr(wr, "DEFAULT_CDP_URL", "http://127.0.0.1:9222"), timeout=eff_t) if (wr is not None and _is_fn_monkeypatched(wr, "discover_cdp_endpoint", "web_relay")) else _probe_chrome_devtools_fast(timeout_s=eff_t, cdp_url=cdp_url)
        if not isinstance(disc, dict):
            return False, {"ready": False, "reason": "invalid_cdp_discovery"}
        ok = bool(disc.get("reachable", False))
        return ok, {"ready": ok, "reason": "ready" if ok else f"chrome_{disc.get('state') or 'unreachable'}", "chrome_state": disc.get("state"), "source": disc.get("source"), "port": disc.get("port"), "busy_slots": busy, "max_parallel_tabs": eff_max, "free_slots": free, "slot_summary": slots}
    except Exception as exc:
        return False, {"ready": False, "reason": f"probe_error:{type(exc).__name__}"}


def are_all_browser_slots_busy(bridge_root: Optional[Path] = None, max_slots: Optional[int] = None, *, is_heavy: bool = False, max_heavy_slots: Optional[int] = None, model: Optional[str] = None, thinking: Optional[str] = None) -> bool:
    eff_heavy = bool(is_heavy) or (is_heavy_request(model, thinking) if (model is not None or thinking is not None) else False)
    kw: Dict[str, Any] = {"bridge_root": bridge_root, "max_slots": max_slots}
    with contextlib.suppress(TypeError, ValueError):
        ps = inspect.signature(get_browser_slot_pool_status).parameters
        if "max_heavy_slots" in ps or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in ps.values()):
            kw["max_heavy_slots"] = max_heavy_slots
    st = get_browser_slot_pool_status(**kw)
    return bool(st.get("all_busy", False)) or (eff_heavy and bool(st.get("heavy_all_busy", False)))


def _reconcile_job_liveness(job: Dict[str, Any], path: Path) -> Dict[str, Any]:
    status = str(job.get("status") or "")
    if status not in ("queued", "running"):
        return job
    pid, age_s = job.get("pid"), time.time() - float(job.get("created_at_ts") or 0.0)
    if isinstance(pid, int) and pid > 0 and not _pid_alive(pid) and age_s > 2.0:
        def _mark_dead(rec: Dict[str, Any]) -> None:
            if str(rec.get("status") or "") not in ("queued", "running") or (isinstance(rec.get("pid"), int) and rec["pid"] > 0 and _pid_alive(rec["pid"])):
                return
            rec.update({"status": "error", "error": rec.get("error") or "Background bridge worker exited unexpectedly.", "finished_at": _utc_now_iso(), "finished_at_ts": time.time()})
            _populate_chat_url_from_sidecar(rec, path)
            if (cu := str(rec.get("chat_url") or "").strip()) and cu not in str(rec["error"]):
                rec["error"] = f"{rec['error']} (chat_url={cu})"
        with contextlib.suppress(OSError): return _mutate_job(path, _mark_dead, fallback_record=job)
    elif status == "queued" and age_s > 30.0 and not pid:
        def _mark_stale(rec: Dict[str, Any]) -> None:
            if str(rec.get("status") or "") == "queued" and not rec.get("pid"):
                rec.update({"status": "error", "error": "Background bridge worker failed to start within 30s.", "finished_at": _utc_now_iso(), "finished_at_ts": time.time()})
        with contextlib.suppress(OSError): return _mutate_job(path, _mark_stale, fallback_record=job)
    return job


def _unlink_job_and_sidecars(job_path: Path) -> None:
    for p in (job_path, job_path.with_suffix(".chat_url")):
        with contextlib.suppress(OSError): p.unlink()
    lp = job_path.with_suffix(".lock")
    if fcntl is None or not lp.exists():
        return
    try: fd = os.open(str(lp), os.O_RDWR)
    except OSError: return
    locked = False
    try:
        try: fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB); locked = True
        except OSError: return
        with contextlib.suppress(OSError): lp.unlink()
    finally:
        if locked:
            with contextlib.suppress(OSError): fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError): os.close(fd)


def _prune_old_jobs() -> None:
    jdir = jobs_dir()
    if not jdir.is_dir(): return
    now, entries = time.time(), []
    try:
        with os.scandir(jdir) as it:
            for e in it:
                if not e.name.endswith(".json") or e.name.startswith("."): continue
                with contextlib.suppress(OSError):
                    st, p = e.stat(), Path(e.path)
                    if now - st.st_mtime > JOB_TTL_SECONDS: _unlink_job_and_sidecars(p)
                    else: entries.append((st.st_mtime, p))
    except OSError: return
    if len(entries) > MAX_JOB_FILES:
        entries.sort(key=lambda item: item[0])
        for _, p in entries[: len(entries) - MAX_JOB_FILES]: _unlink_job_and_sidecars(p)


def list_jobs(*, limit: int = 20, status_filter: Optional[str] = None, prefix: Optional[str] = None) -> List[Dict[str, Any]]:
    """List background bridge jobs ordered newest-first (summary view, no huge body)."""
    _reap_spawned_procs()
    jdir = jobs_dir()
    if not jdir.is_dir(): return []
    eff_limit, eff_prefix, entries = max(1, int(limit)), str(prefix or "").strip(), []
    try:
        with os.scandir(jdir) as it:
            for e in it:
                if e.name.endswith(".json") and not e.name.startswith(".") and (not eff_prefix or e.name.startswith(eff_prefix)):
                    with contextlib.suppress(OSError): entries.append((e.stat().st_mtime, Path(e.path)))
    except OSError: return []
    entries.sort(key=lambda item: item[0], reverse=True)
    records: List[Dict[str, Any]] = []
    for _, p in entries:
        if not (job := _read_job_file(p)): continue
        job = _reconcile_job_liveness(job, p)
        if eff_prefix and not str(job.get("job_id") or "").startswith(eff_prefix): continue
        if status_filter and str(job.get("status")) != status_filter: continue
        job.pop("result_text", None); job.pop("prompt", None)
        records.append(job)
        if len(records) >= eff_limit: break
    return records


def get_job(job_id: str, *, include_result: bool = True) -> Optional[Dict[str, Any]]:
    _reap_spawned_procs()
    try: p = _job_file_path(job_id)
    except ValueError: return None
    if not p.is_file() or not (job := _read_job_file(p)): return None
    job = _reconcile_job_liveness(job, p)
    _populate_chat_url_from_sidecar(job, p)
    if not include_result:
        job.pop("result_text", None); job.pop("prompt", None)
    return job


_ORIG_GET_JOB = get_job


def get_job_status(job_id: str, *, include_result: bool = True) -> Optional[Dict[str, Any]]:
    return get_job(job_id, include_result=include_result)


def cancel_job(job_id: str) -> Dict[str, Any]:
    try: p = _job_file_path(job_id)
    except ValueError: return {"ok": False, "error": f"Invalid job_id: {job_id!r}"}
    if not p.is_file(): return {"ok": False, "error": f"Job not found: {job_id}"}
    if not (job := _read_job_file(p)): return {"ok": False, "error": f"Corrupted job file: {job_id}"}
    if _is_terminal_job_status(st := str(job.get("status") or "")):
        return {"ok": True, "job_id": job_id, "status": st, "already_terminal": True}
    pid, killed = job.get("pid"), False
    if isinstance(pid, int) and pid > 0 and _pid_alive(pid):
        with contextlib.suppress(OSError): os.kill(pid, signal.SIGTERM); killed = True
    for proc in list(_SPAWNED_PROCS):
        if proc.pid == pid:
            with contextlib.suppress(Exception): proc.wait(timeout=2.0)
    _reap_spawned_procs()
    def _mark_cancelled(rec: Dict[str, Any]) -> None:
        if not _is_terminal_job_status(rec.get("status")):
            rec.update({"status": "cancelled", "finished_at": _utc_now_iso(), "finished_at_ts": time.time(), "error": "Cancelled by user/agent."})
    updated = _mutate_job(p, _mark_cancelled, fallback_record=job)
    if (fs := str(updated.get("status") or "")) != "cancelled":
        return {"ok": True, "job_id": job_id, "status": fs, "already_terminal": True}
    return {"ok": True, "job_id": job_id, "status": "cancelled", "killed_pid": pid if killed else None}


def spawn_background_job(
    *, prompt: str, title: str = "Background Bridge Task", task_type: str = "research",
    model: Optional[str] = None, thinking: Optional[str] = None, mode: str = "auto", transport: str = "auto",
    project: Optional[str] = None, files: Optional[List[str]] = None, diff: bool = False,
    from_brain: Optional[str] = None, source: str = "mcp_background", bridge_root: Optional[str] = None,
    synthetic: bool = False, timeout_seconds: Optional[int] = None, reuse_existing: Optional[bool] = None,
    no_launch: Optional[bool] = None, dedup_window_s: float = DEDUP_WINDOW_SECONDS,
    trigger_id: Optional[str] = None, decision_id: Optional[str] = None, role: Optional[str] = None,
    session_hash: Optional[str] = None, offload_id: Optional[str] = None, attempt_id: Optional[str] = None,
    preset: Optional[str] = None, compact: Optional[bool] = None, account_url: Optional[str] = None,
    pool: Optional[str] = None, account_index: Optional[int] = None, no_cache: bool = False,
) -> Dict[str, Any]:
    """Create a persistent job record and spawn a detached background worker (<5ms)."""
    cfg = load_autopilot_config()
    em, et, def_t = resolve_model_routing(cfg, task_type=task_type, files=files, diff=diff, model=model, thinking=thinking, source=source)
    eff_preset = str(preset).strip() if preset and str(preset).strip() else None
    eff_compact = bool(cfg.get("compact_output_default", True)) if compact is None else bool(compact)
    eff_url = str(account_url).strip() if account_url and str(account_url).strip() else None
    eff_pool = str(pool).strip() if pool and str(pool).strip() else ("local-llm" if mode == "local-llm" else None)
    p_nl = effective_no_launch(cfg=cfg)
    eff_nl = (bool(no_launch) or p_nl) if no_launch is not None else p_nl
    eff_reuse = (bool(reuse_existing) or eff_nl) if reuse_existing is not None else eff_nl
    eff_t, t_src = (max(10, min(MAX_JOB_TIMEOUT_SECONDS, int(timeout_seconds))), "explicit") if timeout_seconds is not None else (compute_volume_aware_timeout(def_t, files=files, project=project), "default")
    jdir = jobs_dir()
    _ensure_secure_dir(jdir)
    p_hash, now = _compute_prompt_hash(prompt, task_type, em, et), time.time()

    with _jobs_dir_lock(jdir):
        _prune_old_jobs()
        active_count = 0
        for ex in list_jobs(limit=50):
            st = str(ex.get("status") or "")
            if st in ("queued", "running"): active_count += 1
            if dedup_window_s > 0 and ex.get("prompt_hash") == p_hash and st in ("queued", "running", "done") and (now - float(ex.get("created_at_ts") or 0.0)) <= dedup_window_s:
                return {"dispatched": True, "deduplicated": True, "job_id": ex["job_id"], "status": st, "model": ex.get("model"), "thinking": ex.get("thinking"), "source": ex.get("source")}
        max_conc = int(cfg.get("max_concurrent_bg_jobs", DEFAULT_MAX_CONCURRENT_BG_JOBS))
        if active_count >= max_conc:
            return {"dispatched": False, "reason": "concurrency_cap", "active_jobs": active_count, "max_concurrent_bg_jobs": max_conc}

        job_id = f"bg-{time.strftime('%Y%m%d-%H%M%S')}-{uuid4_hex()[:6]}"
        job_path = _job_file_path(job_id)
        record: Dict[str, Any] = {
            "job_id": job_id, "status": "queued", "source": source, "title": str(title or "Background Bridge Task")[:120],
            "task_type": task_type, "model": em, "thinking": et, "mode": mode, "transport": transport,
            "project": project, "files": list(files) if files else [], "diff": bool(diff), "from_brain": from_brain,
            "bridge_root": bridge_root, "synthetic": bool(synthetic), "timeout_seconds": eff_t, "timeout_source": t_src,
            "reuse_existing": eff_reuse, "no_launch": eff_nl, "preset": eff_preset, "compact": eff_compact,
            "account_url": eff_url, "pool": eff_pool, "account_index": account_index, "no_cache": bool(no_cache),
            "prompt": prompt, "prompt_chars": len(prompt), "prompt_hash": p_hash, "created_at": _utc_now_iso(),
            "created_at_ts": now, "started_at": None, "finished_at": None, "finished_at_ts": None, "elapsed_ms": None,
            "pid": None, "task_id": None, "channel": None, "result_path": None, "result_preview": None,
            "result_text": None, "usage_tokens": None, "error": None,
        }
        for k, v in (("trigger_id", trigger_id), ("decision_id", decision_id), ("role", role), ("session_hash", session_hash), ("offload_id", offload_id), ("attempt_id", attempt_id)):
            if v and str(v).strip(): record[k] = str(v).strip()
        _atomic_write_json(job_path, record)

    w_cmd = [sys.executable, "-B", str(Path(__file__).resolve()), "_worker", "--job-id", job_id] + (["--no-cache"] if no_cache else [])
    try:
        proc = subprocess.Popen(w_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True, env=_build_worker_env(record, job_path))
        _SPAWNED_PROCS.append(proc); _reap_spawned_procs()
        record = _mutate_job(job_path, lambda rec: rec.__setitem__("pid", proc.pid) if not rec.get("pid") else None, fallback_record=record)
    except Exception as exc:
        err_msg = f"Failed to spawn background worker: {type(exc).__name__}: {exc}"
        def _mark_spawn_err(rec: Dict[str, Any]) -> None:
            if not _is_terminal_job_status(rec.get("status")):
                rec.update({"status": "error", "error": err_msg, "finished_at": _utc_now_iso(), "finished_at_ts": time.time()})
        record = _mutate_job(job_path, _mark_spawn_err, fallback_record=record)
        return {"dispatched": False, "reason": "spawn_error", "job_id": job_id, "error": record.get("error") or "Failed to spawn background worker"}

    return {"dispatched": True, "deduplicated": False, "job_id": job_id, "status": str(record.get("status") or "queued"), "pid": proc.pid, "model": em, "thinking": et, "mode": mode, "source": source, "preset": eff_preset, "compact": eff_compact, "pool": eff_pool, "account_url": eff_url}


def wait_jobs(job_ids: Sequence[str], *, wait_mode: str = "all", timeout_s: float = 120.0, poll_interval: float = 0.2, include_full_text: bool = False) -> Dict[str, Any]:
    """Wait on multiple background bridge jobs in a single round-trip (`any` or `all`)."""
    clean_ids = list(dict.fromkeys(str(r or "").strip() for r in (job_ids or ()) if str(r or "").strip()))
    mode = str(wait_mode or "all").strip().lower()
    if mode not in ("any", "all"):
        raise ValueError(f"Invalid wait_mode {wait_mode!r}; expected 'any' or 'all'")
    if not clean_ids:
        return {"ok": False, "wait_mode": mode, "timed_out": False, "completed_ids": [], "pending_ids": [], "jobs": {}, "error": "job_ids must not be empty"}
    deadline, step, snaps = time.monotonic() + max(0.0, float(timeout_s)), max(0.005, min(2.0, float(poll_interval))), {}
    while True:
        done_ids, pend_ids = [], []
        for jid in clean_ids:
            if (rec := get_job(jid, include_result=include_full_text)) is None:
                snaps[jid] = {"job_id": jid, "status": "not_found"}; done_ids.append(jid); continue
            snaps[jid] = rec
            (done_ids if str(rec.get("status") or "unknown") in _TERMINAL_JOB_STATUSES else pend_ids).append(jid)
        if (mode == "any" and done_ids) or (mode == "all" and not pend_ids):
            return {"ok": True, "wait_mode": mode, "timed_out": False, "completed_ids": done_ids, "pending_ids": pend_ids, "jobs": snaps}
        if (rem := deadline - time.monotonic()) <= 0:
            return {"ok": True, "wait_mode": mode, "timed_out": True, "completed_ids": done_ids, "pending_ids": pend_ids, "jobs": snaps}
        time.sleep(min(step, rem))


def _job_stat_sig(job_path: Path, chat_url_path: Optional[Path]) -> Optional[Tuple[int, int, int, Optional[int]]]:
    try:
        st = job_path.stat()
        cu = None
        if chat_url_path is not None:
            with contextlib.suppress(OSError): cu = chat_url_path.stat().st_mtime_ns
        return (st.st_mtime_ns, st.st_size, st.st_ino, cu)
    except OSError:
        return None


def wait_job(job_id: str, *, timeout_s: float = 120.0, poll_interval: float = 0.2, include_full_text: bool = False) -> Dict[str, Any]:
    """Wait until a background job reaches terminal state or timeout expires."""
    start, deadline, base_poll = time.monotonic(), time.monotonic() + max(0.1, float(timeout_s)), max(0.05, min(1.0, float(poll_interval)))
    last: Optional[Dict[str, Any]] = None
    last_sig: Optional[Tuple[int, int, int, Optional[int]]] = None
    try:
        jpath = _job_file_path(job_id); cupath: Optional[Path] = jpath.with_suffix(".chat_url")
    except ValueError:
        jpath, cupath = None, None
    patched = get_job is not _ORIG_GET_JOB or type(get_job).__module__.startswith("unittest.mock") or hasattr(get_job, "assert_called")

    while True:
        job = None
        if not patched and last is not None and jpath is not None:
            if (cur := _job_stat_sig(jpath, cupath)) is not None and cur == last_sig:
                job = _reconcile_job_liveness(last, jpath)
            elif cur is None:
                last_sig = None
        if job is None:
            if (job := get_job(job_id, include_result=True)) is None:
                return {"ok": False, "job_id": job_id, "error": f"Job not found: {job_id}"}
            if jpath is not None:
                _populate_chat_url_from_sidecar(job, jpath)
                if not patched: last_sig = _job_stat_sig(jpath, cupath)
        last = job
        status = str(job.get("status") or "")
        if status in ("done", "error", "cancelled"):
            raw_txt, rpath = job.get("result_text"), job.get("result_path")
            out_txt, cmeta = raw_txt, None
            if status == "done" and not include_full_text and isinstance(raw_txt, str):
                cfg = load_autopilot_config()
                rm, rmax = str(cfg.get("reingest_mode") or "structured_digest").strip().lower(), int(cfg.get("reingest_max_chars") or 6000)
                if rm != "full" and len(raw_txt) > rmax:
                    cmeta = compact_result_for_reingest(raw_txt, result_path=str(rpath) if rpath else None, max_chars=rmax, mode=rm)
                    out_txt = cmeta["text"]
            out: Dict[str, Any] = {
                "ok": status == "done", "job_id": job_id, "status": status, "task_id": job.get("task_id"),
                "channel": job.get("channel"), "model": job.get("model"), "thinking": job.get("thinking"),
                "elapsed_ms": job.get("elapsed_ms"), "result_path": rpath, "result_text": out_txt,
                "usage_tokens": job.get("usage_tokens"), "chat_url": job.get("chat_url"), "error": job.get("error"),
            }
            for k in ("pool", "account_index", "cascade_hops", "preset", "partial_chars"):
                if job.get(k) is not None: out[k] = job.get(k)
            for k in ("partial_path", "partial_preview"):
                if job.get(k): out[k] = job.get(k)
            if job.get("response_cache_hit") is not None: out["response_cache_hit"] = bool(job.get("response_cache_hit"))
            if cmeta and cmeta.get("compacted"):
                out.update({"reingest_compacted": True, "reingest_original_chars": cmeta.get("original_chars"), "reingest_compacted_chars": cmeta.get("compacted_chars"), "reingest_saved_chars": cmeta.get("saved_chars")})
            return out
        if (now := time.monotonic()) >= deadline:
            return {"ok": False, "timed_out": True, "job_id": job_id, "status": status, "model": last.get("model"), "thinking": last.get("thinking"), "chat_url": last.get("chat_url"), "error": f"Job {job_id} is still {status} after {timeout_s:.1f}s; call wait again or check status."}
        step = min(1.0, max(base_poll, 0.5)) if (now - start) >= 5.0 else base_poll
        time.sleep(max(0.01, min(step, deadline - now)))


def _set_int_field(rec: Dict[str, Any], key: str, val: Any, *, round_float: bool = False) -> None:
    if val is not None:
        with contextlib.suppress(TypeError, ValueError):
            rec[key] = int(round(float(val))) if round_float else int(val)


def _execute_worker_job(job_id: str, *, no_cache: Optional[bool] = None) -> int:
    """Internal detached worker entrypoint: executes a queued job via bridge.cmd_run."""
    job_path, t0 = _job_file_path(job_id), time.monotonic()
    def _mark_run(rec: Dict[str, Any]) -> None:
        if not _is_terminal_job_status(rec.get("status")):
            rec.update({"status": "running", "pid": os.getpid(), "started_at": _utc_now_iso()})
    try: job = _mutate_job(job_path, _mark_run)
    except (FileNotFoundError, OSError): return 1
    if _is_terminal_job_status(job.get("status")): return 0

    with _scoped_worker_env(job, job_path):
        try:
            if (mock_reply := os.environ.get("AGY_BRIDGE_MOCK_WORKER_REPLY", "").strip()):
                if (md := float(os.environ.get("AGY_BRIDGE_MOCK_WORKER_DELAY_S", "0") or "0")) > 0:
                    time.sleep(min(5.0, md))
                elapsed_ms = int(round((time.monotonic() - t0) * 1000))
                def _mark_mock(rec: Dict[str, Any]) -> None:
                    if not _is_terminal_job_status(rec.get("status")):
                        rec.update({"status": "done", "channel": "mock-warm-pool", "task_id": f"mock-{job_id}", "result_text": mock_reply[:MAX_RESULT_STORED_CHARS], "result_preview": mock_reply[:300], "elapsed_ms": elapsed_ms, "usage_tokens": {"input_est": max(1, len(str(rec.get("prompt") or "")) // 4), "output_est": max(1, len(mock_reply) // 4)}, "finished_at": _utc_now_iso(), "finished_at_ts": time.time()})
                        _populate_chat_url_from_sidecar(rec, job_path)
                job = _mutate_job(job_path, _mark_mock, fallback_record=job)
                if job.get("status") == "done": _emit_worker_correlation(job, status="complete", elapsed_ms=elapsed_ms)
                return 0

            if (rs := str(_repo_root())) not in sys.path: sys.path.insert(0, rs)
            import bridge  # noqa: E402
            cfg, nl = load_autopilot_config(), bool(job.get("no_launch", False)) or effective_no_launch()
            files_arg = _flatten_files_list(job.get("files"))
            em, et, def_t = resolve_model_routing(cfg, task_type=str(job.get("task_type") or "research"), files=files_arg, diff=bool(job.get("diff", False)), model=job.get("model"), thinking=job.get("thinking"), source=str(job.get("source") or "mcp_background"))
            comp_t = compute_volume_aware_timeout(def_t, files=files_arg, project=job.get("project"))
            raw_t = None
            with contextlib.suppress(TypeError, ValueError):
                if job.get("timeout_seconds") is not None: raw_t = int(job["timeout_seconds"])
            eff_t = max(10, min(MAX_JOB_TIMEOUT_SECONDS, raw_t if (raw_t is not None and (str(job.get("timeout_source") or "").strip().lower() == "explicit" or raw_t > comp_t)) else comp_t))
            ns = argparse.Namespace(
                bridge_root=job.get("bridge_root"), remote=None, no_sync=True, type=job.get("task_type") or "research",
                title=job.get("title") or "Background Bridge Task", project=job.get("project"), files=files_arg, diff=bool(job.get("diff", False)),
                extra_context=None, from_brain=job.get("from_brain"), brain_max_kb=16, brain_turns=6, max_snapshot_kb=512,
                model=em, thinking=et, instructions=job.get("prompt") or "", mode=job.get("mode") or "auto", transport=job.get("transport") or "auto",
                writeback="dom", git_remote=None, sync_repo=None, allow_dirty=False, attach=None, tool_mode="", timeout=eff_t,
                cdp_url=bridge.DEFAULT_CDP_URL, llm_url=str(cfg.get("local_llm_url") or bridge.DEFAULT_LLM_URL),
                llm_model=str(cfg.get("local_llm_model") or bridge.DEFAULT_LLM_MODEL), gem_url=job.get("account_url") or None,
                account_url=job.get("account_url") or None, preset=job.get("preset") or None,
                compact=bool(job["compact"]) if job.get("compact") is not None else bool(cfg.get("compact_output_default", True)),
                full_stdout=False, reuse_existing=bool(job.get("reuse_existing", False)) or nl, no_launch=nl, attach_existing=False,
                wait_allow=bridge.DEFAULT_WAIT_ALLOW_SECONDS, devtools_active_port_file=None, upload_timeout=bridge.DEFAULT_UPLOAD_TIMEOUT_SECONDS,
                debug_upload=False, gem_slots=False, async_sync=True, cold=False, strict_warm_pool=False, pool_size=None,
                no_cache=(bool(no_cache) or bool(job.get("no_cache", False))), synthetic=bool(job.get("synthetic", False)),
            )
            res = bridge.cmd_run(ns)
            elapsed_ms = int(round((time.monotonic() - t0) * 1000))
            rpath = res.get("archived_result") or res.get("result_path") or res.get("outbox_result")
            rtext = ""
            if isinstance(rpath, str) and os.path.isfile(rpath):
                with contextlib.suppress(OSError): rtext = Path(rpath).read_text(encoding="utf-8", errors="replace")
            for k in ("result_md", "reply_preview", "bundle_instructions"):
                if not rtext and isinstance(res.get(k), str): rtext = res[k]

            def _mark_done(rec: Dict[str, Any]) -> None:
                if _is_terminal_job_status(rec.get("status")): return
                rec.update({
                    "status": "done", "task_id": res.get("task_id") or res.get("taskId"), "channel": res.get("channel") or res.get("mode"),
                    "result_path": rpath, "result_text": rtext[:MAX_RESULT_STORED_CHARS], "result_preview": rtext[:300],
                    "elapsed_ms": elapsed_ms, "finished_at": _utc_now_iso(), "finished_at_ts": time.time(),
                    "usage_tokens": {"input_est": res.get("input_tokens_est") or res.get("estimated_input_tokens"), "output_est": res.get("output_tokens_est") or res.get("estimated_output_tokens"), "saved_est": res.get("estimated_saved_tokens"), "prompt_tokens_est": res.get("prompt_tokens_est"), "bundle_tokens_est": res.get("bundle_tokens_est"), "input_scope": res.get("input_scope")},
                })
                if (cu := str(res.get("chat_url") or "").strip()) and not _is_bare_or_missing_chat_url(cu): rec["chat_url"] = cu
                _populate_chat_url_from_sidecar(rec, job_path)
                _set_int_field(rec, "slot_id", res.get("slot_id")); _set_int_field(rec, "queue_wait_ms", res.get("queue_wait_ms"), round_float=True)
                _set_int_field(rec, "account_index", res.get("account_index")); _set_int_field(rec, "cascade_hops", res.get("cascade_hops"))
                _set_int_field(rec, "reingest_saved_tokens_est", res.get("reingest_saved_tokens_est"))
                if res.get("pool") is not None: rec["pool"] = str(res["pool"])
                if res.get("preset") is not None and not rec.get("preset"): rec["preset"] = str(res["preset"])
                if res.get("response_cache_hit") is not None: rec["response_cache_hit"] = bool(res["response_cache_hit"])

            job = _mutate_job(job_path, _mark_done, fallback_record=job)
            if job.get("status") != "done": return 0
            raw_st = str(res.get("status") or "OK").strip().upper()
            _emit_worker_correlation(job, status=("partial" if "PARTIAL" in raw_st else ("error" if raw_st in ("ERROR", "FAIL", "FAILED") or res.get("error") else "complete")), elapsed_ms=elapsed_ms)
            return 0
        except BaseException as exc:
            elapsed_ms, raw_exc = int(round((time.monotonic() - t0) * 1000)), str(exc)
            err_msg = f"{type(exc).__name__}: {raw_exc[:600]}"
            exc_cu, exc_tid, exc_pmd = str(getattr(exc, "chat_url", "") or "").strip(), str(getattr(exc, "task_id", "") or "").strip(), str(getattr(exc, "partial_md", "") or "")
            exc_pc = len(exc_pmd)
            with contextlib.suppress(TypeError, ValueError):
                if getattr(exc, "partial_chars", None) is not None: exc_pc = int(getattr(exc, "partial_chars"))
            exc_pp = exc_pmd[:4000]
            exc_ppath = str(getattr(exc, "partial_path", "") or "").strip()
            if not exc_ppath and (mp := re.search(r"Partial sanitized output saved to:\s*([^\r\n]+)", raw_exc)): exc_ppath = mp.group(1).strip()
            if not exc_ppath and exc_tid:
                with contextlib.suppress(OSError):
                    if (cp := _resolve_bridge_root_path(job.get("bridge_root")) / "02_OUTBOX" / f"{exc_tid}.partial.md").is_file(): exc_ppath = str(cp)

            def _mark_err(rec: Dict[str, Any]) -> None:
                if _is_terminal_job_status(rec.get("status")): return
                rec.update({"status": "error", "elapsed_ms": elapsed_ms, "finished_at": _utc_now_iso(), "finished_at_ts": time.time()})
                if exc_tid and not rec.get("task_id"): rec["task_id"] = exc_tid
                _set_int_field(rec, "slot_id", getattr(exc, "slot_id", None)); _set_int_field(rec, "queue_wait_ms", getattr(exc, "queue_wait_ms", None), round_float=True)
                if exc_pc > 0 or exc_pp: rec["partial_chars"] = exc_pc
                if exc_pp: rec["partial_preview"] = exc_pp
                if exc_ppath: rec["partial_path"] = exc_ppath
                if exc_cu and not _is_bare_or_missing_chat_url(exc_cu): rec["chat_url"] = exc_cu
                _populate_chat_url_from_sidecar(rec, job_path)
                rcu = str(rec.get("chat_url") or "").strip()
                rec["error"] = f"{err_msg} (chat_url={rcu})" if (rcu and rcu not in err_msg) else err_msg

            job = _mutate_job(job_path, _mark_err, fallback_record=job)
            _emit_worker_correlation(job, status="error", elapsed_ms=elapsed_ms, note=job.get("error") or err_msg)
            return 1


def _emit_worker_correlation(job: Mapping[str, Any], *, status: str, elapsed_ms: Optional[int] = None, note: str = "") -> None:
    if not (job.get("trigger_id") or job.get("decision_id")):
        return
    try:
        if (analytics := _try_import("analytics")) is None:
            return
        b_root = Path(str(job["bridge_root"])).expanduser().resolve() if job.get("bridge_root") else None
        kw: Dict[str, Any] = {
            "status": status, "role": str(job.get("role") or job.get("model") or ""), "model": str(job.get("model") or ""),
            "thinking": str(job.get("thinking") or ""), "task_type": str(job.get("task_type") or ""),
            "task_id": str(job.get("task_id") or "") or None, "channel": str(job.get("channel") or "") or None,
            "trigger_id": str(job.get("trigger_id") or "") or None, "decision_id": str(job.get("decision_id") or "") or None,
            "elapsed_ms": elapsed_ms, "synthetic": bool(job.get("synthetic", False)) or (_env_bool("AGY_BRIDGE_SYNTHETIC") is True), "note": note,
        }
        with contextlib.suppress(TypeError, ValueError):
            ps = inspect.signature(analytics.record_bridge_run_event).parameters
            vk = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in ps.values())
            for k, fn in (("slot_id", int), ("queue_wait_ms", lambda v: int(round(float(v)))), ("pool", str), ("preset", str), ("account_index", int), ("cascade_hops", int), ("reingest_saved_tokens_est", int)):
                if job.get(k) is not None and (vk or k in ps): kw[k] = fn(job[k])
        analytics.record_bridge_run_event(b_root, **kw)
    except Exception:
        pass


def autopilot_enable(*, mode: str = "advisory", everyday: bool = True, background_dispatch: bool = True, warm_daemon: Optional[bool] = None, browser_policy: Optional[str] = None, trigger_sensitivity: Optional[str] = None, existing_attached_bg_dispatch: Optional[bool] = None, bridge_root: Optional[str] = None) -> Dict[str, Any]:
    """Enable persistent background Bridge Autopilot (equivalent to `/bridge on`)."""
    eff_mode, raw_cfg = (mode if mode in ("advisory", "hybrid", "enforce", "shadow") else "advisory"), _read_guard_json_dict()
    p_pol = normalize_browser_policy(browser_policy if browser_policy is not None else raw_cfg.get("browser_policy"))
    p_sens = normalize_trigger_sensitivity(trigger_sensitivity if trigger_sensitivity is not None else raw_cfg.get("trigger_sensitivity"))
    p_warm = False if p_pol == "existing-only" else (bool(warm_daemon) if warm_daemon is not None else p_pol == "warm-pool")
    p_att = bool(existing_attached_bg_dispatch) if existing_attached_bg_dispatch is not None else bool(raw_cfg.get("existing_attached_bg_dispatch", False))
    patch: Dict[str, Any] = {"autopilot": True, "mode": eff_mode, "browser_policy": p_pol, "trigger_sensitivity": p_sens, "everyday_auto": bool(everyday), "background_dispatch": bool(background_dispatch), "auto_warm_daemon": bool(p_warm)}
    if existing_attached_bg_dispatch is not None: patch["existing_attached_bg_dispatch"] = p_att
    saved = save_guard_config_patch(patch)
    r_pol, r_sens = resolve_browser_policy(cfg=saved, env=os.environ), resolve_trigger_sensitivity(cfg=saved, env=os.environ)
    r_att = eb if (eb := _env_bool("AGY_BRIDGE_EXISTING_ATTACHED_BG_DISPATCH")) is not None else bool(saved.get("existing_attached_bg_dispatch", p_att))
    eff_warm = bool(p_warm) and r_pol != "existing-only" and _env_bool("AGY_BRIDGE_AUTO_WARM") is not False
    warm_res, alive, dinfo = {"skipped": True}, False, {}
    if eff_warm:
        warm_res = trigger_background_warm_daemon(bridge_root=bridge_root)
        if warm_res.get("already_running") and isinstance(warm_res.get("daemon"), dict):
            alive, dinfo = True, dict(warm_res["daemon"])
    elif warm_daemon is True and r_pol == "existing-only":
        warm_res = {"started": False, "skipped": True, "reason": "browser_policy_existing_only"}
    if not alive and not warm_res.get("started"):
        alive, dinfo = probe_warm_daemon(want_status=False, timeout_s=0.10)
    return {
        "ok": True, "autopilot": True, "mode": eff_mode, "browser_policy": r_pol, "trigger_sensitivity": r_sens,
        "no_launch": effective_no_launch(cfg=saved), "everyday_auto": bool(everyday), "background_dispatch": bool(background_dispatch),
        "auto_warm_daemon": eff_warm, "existing_attached_bg_dispatch": r_att, "guard_config_path": str(guard_config_path()),
        "saved_config": saved, "warm_launch": warm_res, "warm_daemon": dinfo if alive else {"running": False, "warming": bool(warm_res.get("started"))},
        "active_jobs": [j for j in list_jobs(limit=10) if j.get("status") in ("queued", "running")],
    }


def autopilot_disable(*, stop_daemon: bool = False, keep_mode: Optional[str] = None) -> Dict[str, Any]:
    """Disable persistent background Bridge Autopilot (equivalent to `/bridge off`)."""
    tmode = keep_mode if keep_mode in ("off", "shadow", "advisory", "hybrid") else "off"
    saved = save_guard_config_patch({"autopilot": False, "background_dispatch": False, "mode": tmode})
    stop_res: Dict[str, Any] = {"skipped": True}
    if stop_daemon:
        try:
            rd = _try_import("relay_daemon")
            stop_res = rd.daemon_stop() if rd is not None else {"ok": False, "error": "ImportError: relay_daemon"}
        except Exception as exc:
            stop_res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    return {"ok": True, "autopilot": False, "mode": tmode, "background_dispatch": False, "guard_config_path": str(guard_config_path()), "saved_config": saved, "daemon_stop": stop_res}


def autopilot_status(*, bridge_root: Optional[str] = None) -> Dict[str, Any]:
    """Return live status of Autopilot config, Warm Pool Daemon, background jobs, and today's usage."""
    cfg = load_autopilot_config()
    alive, dinfo = probe_warm_daemon(want_status=True, timeout_s=0.60)
    recent = list_jobs(limit=10)
    active = [j for j in recent if j.get("status") in ("queued", "running")]
    today: Dict[str, Any] = {}
    try:
        if (ur := _try_import("usage_report")) is not None:
            rep = ur.build_usage_report(_resolve_bridge_root_path(Path(bridge_root) if bridge_root else None), today_only=True)
            bt, agy, at = rep["bridge_tokens"], rep["agy_savings"], rep["auto_triggers"]
            today = {
                "completed_tasks": rep["invocations"]["completed_tasks"], "bridge_input_tokens": bt["input_tokens_est"],
                "bridge_output_tokens": bt["output_tokens_est"], "bridge_tokens_total": bt["total_tokens_est"],
                "direct_tokens_saved_1x": agy.get("direct_tokens_saved_est", 0), "api_equiv_cost_usd": agy.get("api_equiv_cost_usd", 0.0),
                "auto_triggers": at["total_triggers"], "everyday_triggers": at["everyday_triggers"], "heavy_triggers": at["heavy_triggers"],
                "background_dispatched_triggers": at.get("background_dispatched_triggers", 0), "conversion_rate_pct": at["conversion_rate_pct"],
            }
    except Exception:
        today = {}
    return {
        "ok": True, "version": AUTOPILOT_VERSION, "autopilot": bool(cfg.get("autopilot", False)), "mode": cfg.get("mode", "shadow"),
        "browser_policy": cfg.get("browser_policy", DEFAULT_BROWSER_POLICY), "trigger_sensitivity": cfg.get("trigger_sensitivity", DEFAULT_TRIGGER_SENSITIVITY),
        "no_launch": effective_no_launch(cfg=cfg), "everyday_auto": bool(cfg.get("everyday_auto", True)),
        "background_dispatch": bool(cfg.get("background_dispatch", True)), "auto_warm_daemon": bool(cfg.get("auto_warm_daemon", False)),
        "existing_attached_bg_dispatch": bool(cfg.get("existing_attached_bg_dispatch", False)),
        "max_parallel_tabs": int(cfg.get("max_parallel_tabs", DEFAULT_MAX_PARALLEL_TABS)),
        "max_concurrent_bg_jobs": int(cfg.get("max_concurrent_bg_jobs", DEFAULT_MAX_CONCURRENT_BG_JOBS)),
        "max_heavy_tabs": int(cfg.get("max_heavy_tabs", DEFAULT_MAX_HEAVY_TABS)),
        "launch_pace_seconds": float(cfg.get("launch_pace_seconds", DEFAULT_LAUNCH_PACE_SECONDS)),
        "browser_slot_pool": get_browser_slot_pool_status(bridge_root=Path(bridge_root) if bridge_root else None, max_slots=cfg.get("max_parallel_tabs"), max_heavy_slots=cfg.get("max_heavy_tabs")),
        "default_everyday_model": cfg.get("default_everyday_model"), "default_everyday_thinking": cfg.get("default_everyday_thinking"),
        "default_execution_model": cfg.get("default_execution_model"), "default_execution_thinking": cfg.get("default_execution_thinking"),
        "default_heavy_model": cfg.get("default_heavy_model"), "default_heavy_thinking": cfg.get("default_heavy_thinking"),
        "guard_config_path": str(guard_config_path()), "warm_daemon": dinfo if alive else {"running": False, "socket_path": str(resolve_relay_socket_path())},
        "active_jobs_count": len(active), "active_jobs": active, "recent_jobs_count": len(recent), "today": today,
        "local_llm_auto": bool(cfg.get("local_llm_auto", True)), "compact_output_default": bool(cfg.get("compact_output_default", True)),
        "reingest_mode": cfg.get("reingest_mode", "structured_digest"), "reingest_max_chars": int(cfg.get("reingest_max_chars", 6000)),
        "predispatch_tiers": list(cfg.get("predispatch_tiers", list(VALID_PREDISPATCH_TIERS))),
    }


def autopilot_pools(*, bridge_root: Optional[str] = None, allow_live_probe: bool = True) -> Dict[str, Any]:
    """Return live multi-pool readiness: Local :11435, Web Gemini accounts, HTTP API, Warm Pool."""
    cfg, b_root, pr = load_autopilot_config(), _resolve_bridge_root_path(Path(bridge_root) if bridge_root else None), _try_import_pool_router()
    llm_url, ttl_s = str(cfg.get("local_llm_url") or DEFAULT_AUTOPILOT_CONFIG["local_llm_url"]).strip(), float(cfg.get("local_llm_health_ttl_s", 30) or 30)
    if pr is not None and hasattr(pr, "probe_local_llm_cached"):
        try: local_ok, local_info = pr.probe_local_llm_cached(llm_url=llm_url, ttl_s=ttl_s, allow_live_probe=allow_live_probe)
        except Exception as exc: local_ok, local_info = False, {"healthy": False, "error": type(exc).__name__}
    else:
        local_ok, local_info = read_local_llm_health_cached(cfg=cfg)
        if not local_ok and allow_live_probe and (mp := re.match(r"^https?://(?:127\.0\.0\.1|localhost):(\d+)", llm_url, re.I)):
            local_ok = _probe_tcp_loopback(int(mp.group(1)), timeout=0.15)
            local_info = {**local_info, "healthy": local_ok, "tcp_reachable": local_ok}

    if pr is not None and hasattr(pr, "get_account_pool_status"):
        try: accts = pr.get_account_pool_status(b_root, cfg=cfg)
        except Exception as exc: accts = {"error": type(exc).__name__, "accounts": []}
    else:
        raw_urls = list(dict.fromkeys([*(cfg.get("gemini_account_urls") or []), *(f"https://gemini.google.com/u/{i}/app" for i in cfg.get("gemini_account_indices") or [])])) or ["https://gemini.google.com/app"]
        accts = {"configured_urls": raw_urls, "account_count": len(raw_urls), "per_account_max_tabs": int(cfg.get("per_account_max_tabs", 3)), "per_account_max_heavy_tabs": int(cfg.get("per_account_max_heavy_tabs", 2)), "cooldown_s": int(cfg.get("account_rate_limit_cooldown_s", 900)), "slots": get_browser_slot_pool_status(bridge_root=b_root, max_slots=cfg.get("max_parallel_tabs"), max_heavy_slots=cfg.get("max_heavy_tabs"))}

    if pr is not None and hasattr(pr, "check_http_api_available"):
        try: api_ok, api_info = pr.check_http_api_available(cfg=cfg)
        except Exception as exc: api_ok, api_info = False, {"available": False, "error": type(exc).__name__}
    else:
        k_env = str(cfg.get("api_pool_key_env") or "AGY_GEMINI_API_KEY").strip() or "AGY_GEMINI_API_KEY"
        cands = list(dict.fromkeys([k_env, *_clean_str_list(cfg.get("api_pool_key_env_fallbacks") or DEFAULT_AUTOPILOT_CONFIG["api_pool_key_env_fallbacks"])]))
        res_env = next((e for e in cands if os.environ.get(e, "").strip()), "")
        api_en = bool(cfg.get("api_pool_enabled", False))
        api_ok = api_en and bool(res_env)
        api_info = {"enabled": api_en, "available": api_ok, "key_env": res_env or k_env, "key_present": bool(res_env), "model": str(cfg.get("api_pool_model") or "gemini-2.5-pro"), "base_url": str(cfg.get("api_pool_base_url") or "")}

    d_alive, d_info = probe_warm_daemon(want_status=True, timeout_s=0.30)
    c_ready, c_info = probe_existing_chrome_ready(timeout_s=0.05, cfg=cfg, bridge_root=b_root)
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
    return _execute_worker_job(args.job_id, no_cache=bool(args.no_cache)) if args.cmd == "_worker" else 1


if __name__ == "__main__":
    raise SystemExit(_main())
