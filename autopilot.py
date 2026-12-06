#!/usr/bin/env python3
"""Persistent Background Autopilot & Async Job Manager for agy-gemini-bridge.

Provides an official AGY-style background toggle (`/bridge on|off|status|enforce`),
detached Warm Ego Lite Tab Pool pre-warming, speculative background pre-dispatch
for pure everyday queries, and a persistent non-blocking background job queue
(~/.cache/agy-guard/jobs/<job_id>.json) consumable from both the native MCP server
and CLI (`agy-bridge autopilot` / `agy-bridge jobs`).

Pure Python 3 stdlib; fast import (<10ms) with lazy imports for heavy bridge modules.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import errno
import hashlib
import inspect
import json
import math
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

AUTOPILOT_VERSION = "3.2.0"

VALID_BROWSER_POLICIES = ("existing-only", "existing-first", "warm-pool")
DEFAULT_BROWSER_POLICY = "existing-first"
_BROWSER_POLICY_ALIASES: Dict[str, str] = {
    "existing-only": "existing-only",
    "reuse-existing": "existing-only",
    "no-launch": "existing-only",
    "existing-first": "existing-first",
    "auto": "existing-first",
    "warm-pool": "warm-pool",
    "warmpool": "warm-pool",
}

VALID_TRIGGER_SENSITIVITIES = ("conservative", "balanced", "proactive")
DEFAULT_TRIGGER_SENSITIVITY = "balanced"
_TRIGGER_SENSITIVITY_ALIASES: Dict[str, str] = {
    "conservative": "conservative",
    "low": "conservative",
    "strict": "conservative",
    "balanced": "balanced",
    "default": "balanced",
    "medium": "balanced",
    "normal": "balanced",
    "proactive": "proactive",
    "high": "proactive",
    "aggressive": "proactive",
}

JOB_TTL_SECONDS = 86400
MAX_JOB_FILES = 200
MAX_RESULT_STORED_CHARS = 65536
WARM_DEBOUNCE_SECONDS = 15.0
DEDUP_WINDOW_SECONDS = 45.0

_SPAWNED_PROCS: List[subprocess.Popen] = []


def _reap_spawned_procs() -> None:
    """Non-blockingly reap finished background child processes to prevent zombies."""
    if not _SPAWNED_PROCS:
        return
    alive: List[subprocess.Popen] = []
    for proc in _SPAWNED_PROCS:
        try:
            if proc.poll() is None:
                alive.append(proc)
        except Exception:
            pass
    _SPAWNED_PROCS[:] = alive

DEFAULT_MAX_PARALLEL_TABS = 6
MIN_PARALLEL_TABS = 1
MAX_PARALLEL_TABS = 8
DEFAULT_MAX_CONCURRENT_BG_JOBS = 12
MIN_CONCURRENT_BG_JOBS = 1
MAX_CONCURRENT_BG_JOBS = 16
DEFAULT_MAX_HEAVY_TABS = 4
MIN_HEAVY_TABS = 1
DEFAULT_LAUNCH_PACE_SECONDS = 1.5
MIN_LAUNCH_PACE_SECONDS = 0.0
MAX_LAUNCH_PACE_SECONDS = 10.0

DEFAULT_AUTOPILOT_CONFIG: Dict[str, Any] = {
    "autopilot": True,
    "mode": "advisory",
    "browser_policy": DEFAULT_BROWSER_POLICY,
    "trigger_sensitivity": DEFAULT_TRIGGER_SENSITIVITY,
    "everyday_auto": True,
    "background_dispatch": True,
    "auto_warm_daemon": False,
    "existing_attached_bg_dispatch": False,
    "default_everyday_model": "4 Hydrogen",
    "default_everyday_thinking": "High",
    "default_execution_model": "4 Hydrogen",
    "default_execution_thinking": "High",
    "default_heavy_model": "4 Neon",
    "default_heavy_thinking": "XHigh",
    "max_parallel_tabs": DEFAULT_MAX_PARALLEL_TABS,
    "max_concurrent_bg_jobs": DEFAULT_MAX_CONCURRENT_BG_JOBS,
    "max_heavy_tabs": DEFAULT_MAX_HEAVY_TABS,
    "launch_pace_seconds": DEFAULT_LAUNCH_PACE_SECONDS,
    "bg_dispatch_max_chars": 4000,
    "local_llm_auto": True,
    "local_llm_url": "http://127.0.0.1:11435/v1/chat/completions",
    "local_llm_fallback_urls": [],
    "local_llm_api_key_env": "",
    "local_llm_model": "Qwen3.5-4B-RLVR-v3.2.2-Soup-Q4_K_M",
    "local_llm_max_chars": 6000,
    "local_llm_short_qa_max_chars": 2500,
    "local_llm_health_ttl_s": 30,
    "gemini_account_indices": [],
    "gemini_account_urls": [],
    "per_account_max_tabs": 3,
    "per_account_max_heavy_tabs": 2,
    "account_rate_limit_cooldown_s": 900,
    "model_cascade_enabled": True,
    "allow_local_heavy_fallback": False,
    "api_pool_enabled": False,
    "api_pool_base_url": "",
    "api_pool_key_env": "AGY_GEMINI_API_KEY",
    "api_pool_key_env_fallbacks": ["AGY_GEMINI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"],
    "api_pool_model": "gemini-2.5-pro",
    "response_cache_ttl_s": 900,
    "inline_payload_max_bytes": 49152,
    "hybrid_small_file_inline_bytes": 16384,
    "upload_stall_fast_fail_s": 12,
    "reingest_max_chars": 6000,
    "reingest_mode": "structured_digest",
    "compact_output_default": True,
    "predispatch_tiers": ["everyday", "research", "heavy_explicit"],
}

MAX_JOB_TIMEOUT_SECONDS = 900
_VOLUME_FREE_BYTES = 64 * 1024
_VOLUME_STEP_BYTES = 64 * 1024
_VOLUME_STEP_SECONDS = 60

PLAN_AUDIT_TASK_TYPES = ("architecture", "blind-audit")
EXECUTION_TASK_TYPES = ("content-draft", "design-canvas", "data-analysis")


def is_heavy_request(
    model: Optional[str] = None,
    thinking: Optional[str] = None,
) -> bool:
    """Return True for heavy Web Gemini model/thinking combinations (Neon, XHigh, or Carbon High/XHigh)."""
    low_m = str(model or "").strip().lower()
    low_t = str(thinking or "").strip().lower()
    if "neon" in low_m:
        return True
    if low_t == "xhigh":
        return True
    if "carbon" in low_m and low_t in ("high", "xhigh"):
        return True
    return False


def _flatten_files_list(raw_files: Any) -> Optional[List[str]]:
    """Flatten string or nested-sequence file specifications into a clean List[str] or None."""
    if not raw_files:
        return None
    out: List[str] = []

    def _walk(item: Any) -> None:
        if item is None:
            return
        if isinstance(item, str):
            for part in item.split(","):
                cleaned = part.strip()
                if cleaned:
                    out.append(cleaned)
        elif isinstance(item, (list, tuple, set)):
            for sub in item:
                _walk(sub)
        else:
            cleaned = str(item).strip()
            if cleaned:
                out.append(cleaned)

    _walk(raw_files)
    return out or None


def compute_volume_aware_timeout(
    base_timeout_s: int,
    *,
    files: Optional[Sequence[str]] = None,
    project: Optional[str] = None,
) -> int:
    """Add +60s per 64 KiB beyond 64 KiB of attached local files, clamped to [10, 900]."""
    base = max(10, min(MAX_JOB_TIMEOUT_SECONDS, int(base_timeout_s)))
    flat_files = _flatten_files_list(files)
    if not flat_files:
        return base
    base_dir: Optional[Path] = None
    if project and str(project).strip():
        try:
            base_dir = Path(str(project).strip()).expanduser().resolve()
        except OSError:
            base_dir = None
    total_bytes = 0
    seen = set()
    for raw_spec in flat_files:
        try:
            p = Path(raw_spec).expanduser()
            if not p.is_absolute():
                p = (base_dir / p) if base_dir is not None else p.resolve()
            else:
                p = p.resolve()
            key = str(p)
            if key in seen:
                continue
            seen.add(key)
            if p.is_file():
                total_bytes += int(p.stat().st_size)
        except OSError:
            continue
    if total_bytes <= _VOLUME_FREE_BYTES:
        return base
    excess_bytes = total_bytes - _VOLUME_FREE_BYTES
    extra_chunks = (excess_bytes + _VOLUME_STEP_BYTES - 1) // _VOLUME_STEP_BYTES
    return max(10, min(MAX_JOB_TIMEOUT_SECONDS, base + extra_chunks * _VOLUME_STEP_SECONDS))


def resolve_model_routing(
    cfg: Mapping[str, Any],
    *,
    task_type: str = "research",
    files: Optional[Sequence[str]] = None,
    diff: bool = False,
    model: Optional[str] = None,
    thinking: Optional[str] = None,
    source: str = "mcp_background",
) -> Tuple[str, str, int]:
    """Resolve (model, thinking, default_timeout_s) from task tier and explicit overrides."""
    is_plan_or_audit = bool(files or diff or task_type in PLAN_AUDIT_TASK_TYPES)
    is_execution_write = (not is_plan_or_audit) and (task_type in EXECUTION_TASK_TYPES)
    if source == "autopilot_hook" and not is_plan_or_audit and not is_execution_write:
        tier_model = str(cfg.get("default_everyday_model") or "4 Hydrogen")
        tier_thinking = str(cfg.get("default_everyday_thinking") or "High")
    elif is_plan_or_audit:
        tier_model = str(cfg.get("default_heavy_model") or "4 Neon")
        tier_thinking = str(cfg.get("default_heavy_thinking") or "XHigh")
    elif is_execution_write:
        tier_model = str(cfg.get("default_execution_model") or "4 Hydrogen")
        tier_thinking = str(cfg.get("default_execution_thinking") or "High")
    else:
        tier_model = str(cfg.get("default_everyday_model") or "4 Hydrogen")
        tier_thinking = str(cfg.get("default_everyday_thinking") or "High")

    raw_model = str(model or "").strip()
    raw_thinking = str(thinking or "").strip()
    eff_model = raw_model or tier_model

    if raw_thinking:
        eff_thinking = raw_thinking
    elif raw_model:
        low_m = raw_model.lower()
        if "neon" in low_m:
            eff_thinking = str(cfg.get("default_heavy_thinking") or "XHigh")
        elif "hydrogen" in low_m:
            eff_thinking = str(cfg.get("default_execution_thinking") or "High")
        elif "carbon" in low_m:
            eff_thinking = "Low"
        else:
            eff_thinking = tier_thinking
    else:
        eff_thinking = tier_thinking

    low_m = eff_model.lower()
    low_t = eff_thinking.lower()
    has_files_or_diff = bool(files or diff)
    heavy_model_or_xhigh = is_heavy_request(eff_model, eff_thinking)
    is_deep_thinking_timeout = bool(
        (heavy_model_or_xhigh and (low_t in ("high", "xhigh") or has_files_or_diff))
        or (has_files_or_diff and (low_t in ("high", "xhigh") or "neon" in low_m or "carbon" in low_m))
    )
    is_standard_timeout = bool(
        is_plan_or_audit
        or is_execution_write
        or "neon" in low_m
        or "hydrogen" in low_m
    )
    if is_deep_thinking_timeout:
        default_timeout_s = 360
    elif is_standard_timeout:
        default_timeout_s = 240
    else:
        default_timeout_s = 180
    return eff_model, eff_thinking, default_timeout_s

_URL_STRIP_RE = re.compile(r"https?://\S+", re.IGNORECASE)

# Prompts referencing local repo files or code-edit actions should NOT be
# speculatively pre-dispatched without attaching those files; AGY should call
# bridge_run(files=...) explicitly instead.
_LOCAL_CONTEXT_HINT_RE = re.compile(
    r"(?:"
    r"(?:^|[\s\"'`(])(?:/(?:Users|home|tmp|var|opt|etc)/|\./|\.\./|~/)"
    r"|\b[A-Za-z0-9_./-]+\.(?:py|js|mjs|cjs|ts|tsx|jsx|go|rs|java|c|cc|cpp|h|hpp|rb|php|sh|json|ya?ml|toml|md|sql|csv|log|html|css|vue|svelte)\b"
    r"|\u5f53\u524d(?:\u4ed3\u5e93|\u9879\u76ee|\u76ee\u5f55|\u4ee3\u7801|\u5206\u652f|\u6587\u4ef6|\u62a5\u9519|\u65e5\u5fd7)"
    r"|\u8fd9\u4e2a(?:\u4ed3\u5e93|\u9879\u76ee|\u6587\u4ef6|\u51fd\u6570|\u7c7b|\u6a21\u5757|\u63a5\u53e3|\u811a\u672c|\u62a5\u9519|\u65e5\u5fd7)"
    r"|\u6211\u4eec(?:\u7684)?(?:\u4ed3\u5e93|\u9879\u76ee|\u4ee3\u7801|\u670d\u52a1|\u540e\u7aef|\u524d\u7aef)"
    r"|(?:\u5e2e\u6211|\u76f4\u63a5)?(?:\u6539|\u4fee\u6539|\u4fee\u590d|\u91cd\u6784|\u5220\u9664|\u65b0\u589e|\u63d0\u4ea4|commit|push)\s*(?:\u4ee3\u7801|\u6587\u4ef6|\u51fd\u6570|bug)"
    r"|(?<![A-Za-z])(?:this\s+(?:repo|project|codebase|file|function|module|branch|diff|error|log)|"
    r"our\s+(?:repo|codebase|project)|in\s+this\s+directory|git\s+(?:diff|status|log|branch)|"
    r"(?:local|recent|our|my|this\s+machine'?s?)\s+(?:telemetry|metrics|usage|logs?|processes?|ports?|upgrade\s+(?:metrics|data|logs?|stats?))|"
    r"(?:inspect|check|list|show|kill|debug)\s+(?:running\s+)?(?:processes?|ports?|port\s+usage|daemon|local\s+logs?)|"
    r"on\s+this\s+(?:machine|host|laptop|mac|server))(?![A-Za-z])"
    r"|\u672c\u673a|\u8c03\u53d6"
    r"|\u672c\u5730(?:\u65e5\u5fd7|\u9065\u6d4b|\u6570\u636e|\u7528\u91cf|\u7edf\u8ba1|\u6587\u4ef6|\u76ee\u5f55|\u4ed3\u5e93|\u670d\u52a1|\u8fdb\u7a0b|\u7aef\u53e3|\u914d\u7f6e|\u62a5\u9519|\u73af\u5883)"
    r"|\u5bbf\u4e3b\u673a(?:\u7aef\u53e3|\u8fdb\u7a0b|\u65e5\u5fd7|\u72b6\u6001|\u5185\u5b58|\u91cd\u542f|oom|\u8d44\u6e90)"
    r"|(?:\u67e5\u770b|\u67e5\u4e00\u4e0b|\u68c0\u67e5|\u7edf\u8ba1|\u6574\u7406|\u6c47\u603b|\u5bfc\u51fa|\u62c9\u53d6|\u6838\u5bf9).{0,16}(?:\u9065\u6d4b|\u7528\u91cf|\u8fdb\u7a0b|\u7aef\u53e3|\u65e5\u5fd7|\u62a5\u9519|\u5347\u7ea7\u540e|\u8fd0\u884c\u6570\u636e|\u7edf\u8ba1\u6570\u636e|\u8017\u65f6)"
    r"|(?:\u5b8c\u6210|\u521a\u521a|\u6628\u5929|\u4eca\u5929|\u6700\u8fd1).{0,24}\u5347\u7ea7\u540e"
    r")",
    re.IGNORECASE,
)

_MUTATION_INTENT_RE = re.compile(
    r"(?:"
    r"(?<![A-Za-z])(?:edit|modify|fix|patch|refactor|delete|remove|rewrite|update|write\s+(?:to|into)|"
    r"apply\s+(?:fix|patch|changes?)|commit|push|merge|rebase)\s+(?:the\s+|this\s+)?(?:file|files|code|bug|line|lines|repo|branch|function|class|module)?(?![A-Za-z])"
    r"|(?:git\s+(?:commit|push|merge|rebase|checkout|reset))"
    r"|(?:\u4fee\u6539|\u7f16\u8f91|\u4fee\u590d|\u91cd\u6784|\u5220\u9664|\u65b0\u589e|\u5199\u5165|\u8986\u76d6|\u63d0\u4ea4|\u5408\u5e76|\u63a8\u9001|\u6539\u4e00\u4e0b"
    r"|\u540c\u610f\u5408\u5165|\u6279\u51c6.{0,30}\u5408\u5165|(?:^|[\uff0c\u3002\uff01\s])\u5408\u5165|\u6682\u4e0d\u5408\u5165"
    r"|\u6253\s*(?:Release\s*)?Tag"
    r"|\u4f18\u5316\u4e00\u4e0b.{0,20}(?:table|\u8868\u683c|\u6392\u7248|\u53ef\u89c6\u5316|\u6837\u5f0f|\u5e03\u5c40|UI|\u9875\u9762)"
    r"|\u589e\u52a0(?:\u4e0a|\u65b0\u7684)|\u505a\u4e00\u4e2a.{0,12}\u6a21\u677f"
    r"|\u66f4\u65b0\s*(?:readme|\u6587\u6863|\u7ed3\u679c|\u77e9\u9635)"
    r"|\u62c9\u53d6\u5230\u672c\u5730|\u90e8\u7f72\u6fc0\u6d3b|\u7acb\u5373(?:\u63a8\u8fdb)?\u6267\u884c|\u6267\u884c\s*/compact|\u62c9\u8d77.{0,12}Swarm)"
    r")",
    re.IGNORECASE,
)

_SESSION_REFERENTIAL_RE = re.compile(
    r"(?:"
    r"\u6240\u6709\u4efb\u52a1\u90fd?(?:\u6267\u884c)?\u5b8c\u6210|\u6307\u6807\u8fbe\u5230|\u4e4b\u524d\u4e0d\u662f\u8ba9\u4f60|\u540c\u4e00\u4e2a\u77e9\u9635"
    r"|\u8fd9\u51e0\u4e2a|\u4e0a\u9762(?:\u90a3\u4e2a|\u8fd9\u4e9b)|\u521a\u624d|\u521a\u521a|\u6548\u679c\u4e0d\u9519|\u5dee\u8ddd\u8fd8\u662f\u5f88\u5927|\u9a8c\u6536\u5168\u7eff"
    r"|\u7ee7\u7eed\u63a8\u8fdb|\u5269\u4f59\s*\d*\s*\u9879|\u5f53\u524d\u8fdb\u5ea6|\u4e0b\u4e00\u6b65\u884c\u52a8\u65b9\u6848|\u6253\u5305\u538b\u7f29|\u53d1\u5230\u98de\u4e66"
    r"|(?<![A-Za-z])(?:all\s+tasks?\s+(?:done|completed?)|as\s+(?:we\s+)?discussed|above\s+tables?|previous\s+round|same\s+matrix)(?![A-Za-z])"
    r")",
    re.IGNORECASE,
)

_EXPLICIT_BRIDGE_ORCHESTRATION_RE = re.compile(
    r"(?:"
    r"(?:\u548c|\u4e0e|\u8054\u5408|\u53eb\u4e0a|\u8c03\u7528)\s*(?:agy\s*)?bridge(?:\s*(?:carbo+n|neon|hydrogen|pro))?"
    r"|(?:\u8054\u5408|\u4ea4\u53c9)(?:\u8bc4\u5ba1|\u6838\u5bf9)|\u7ea2\u84dd\u5bf9\u6297\u8fa9\u8bba|/compact"
    r")",
    re.IGNORECASE,
)

_EXPLICIT_FILE_TOKEN_RE = re.compile(
    r"(?:(?<=^)|(?<=[\s\"'`(,;]))"
    r"(?:(?:\./)?[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*"
    r"\.(?:py|js|mjs|cjs|ts|tsx|jsx|go|rs|java|c|cc|cpp|h|hpp|rb|php|sh|json|ya?ml|toml|md|txt|rst|sql|csv|log|html|css|vue|svelte))"
    r"(?=$|[\s\"'`),;:!?])",
    re.IGNORECASE,
)

_SENSITIVE_FILE_BASENAME_RE = re.compile(
    r"(?:^\.env(?:\.|$)|\.pem$|\.key$|\.p12$|\.pfx$|id_rsa|id_ed25519|\.netrc$|secrets?\.|credentials?\.)",
    re.IGNORECASE,
)

_LOCAL_CONTEXT_FILE_EXT_RE = re.compile(
    r"\b[A-Za-z0-9_./-]+\.(?:py|js|mjs|cjs|ts|tsx|jsx|go|rs|java|c|cc|cpp|h|hpp|rb|php|sh|json|ya?ml|toml|md|sql|csv|log|html|css|vue|svelte)\b",
    re.IGNORECASE,
)

VALID_PREDISPATCH_TIERS = ("everyday", "research", "heavy_explicit")
VALID_REINGEST_MODES = ("structured_digest", "truncate", "full")

# Lightweight inline secret detector to prevent blind pre-dispatch of raw secrets.
_INLINE_SECRET_RE = re.compile(
    r"(?:"
    r"AIza[0-9A-Za-z_-]{20,}"
    r"|gh[pousr]_[0-9A-Za-z]{20,}"
    r"|github_pat_[0-9A-Za-z_]{20,}"
    r"|sk-[A-Za-z0-9_-]{20,}"
    r"|1//[0-9A-Za-z_-]{20,}"
    r"|-----BEGIN\s+[A-Z0-9 ]+PRIVATE\s+KEY-----"
    r"|(?:api[_-]?key|secret|token|password|passwd)\s*[:=]\s*['\"]?[A-Za-z0-9._/+=-]{12,}"
    r")",
    re.IGNORECASE,
)


from _bridge_util import _ensure_secure_dir, _home_dir, _utc_now_iso


def _repo_root() -> Path:
    return Path(__file__).resolve().parent


def guard_config_path() -> Path:
    return _home_dir() / ".config" / "agy-gemini-bridge" / "guard.json"


def cache_root_dir() -> Path:
    return _home_dir() / ".cache" / "agy-guard"


def jobs_dir() -> Path:
    env_dir = os.environ.get("AGY_BRIDGE_JOBS_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return cache_root_dir() / "jobs"




import functools as _functools
from _bridge_util import (
    _atomic_write_json as _shared_atomic_write_json,
    _is_flock_held,
    _pid_alive,
)

_atomic_write_json = _functools.partial(_shared_atomic_write_json, mode=0o600, dir_mode=0o700, fsync=True)


def _env_bool_from(env: Optional[Mapping[str, str]], name: str) -> Optional[bool]:
    src = env if env is not None else os.environ
    raw = str(src.get(name) or "").strip().lower()
    if raw in ("1", "true", "on", "yes"):
        return True
    if raw in ("0", "false", "off", "no"):
        return False
    return None


def _env_bool(name: str) -> Optional[bool]:
    return _env_bool_from(os.environ, name)


def normalize_browser_policy(
    raw: Any,
    *,
    default: str = DEFAULT_BROWSER_POLICY,
    strict: bool = False,
) -> str:
    """Normalize browser_policy string (with aliases) to canonical enum."""
    cleaned = str(raw or "").strip().lower().replace("_", "-")
    if cleaned in _BROWSER_POLICY_ALIASES:
        return _BROWSER_POLICY_ALIASES[cleaned]
    if strict:
        raise ValueError(
            f"Invalid browser_policy {raw!r}; expected one of: {', '.join(VALID_BROWSER_POLICIES)}"
        )
    return default


def _read_guard_json_dict() -> Dict[str, Any]:
    cfg_path = guard_config_path()
    try:
        if cfg_path.is_file():
            with open(cfg_path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                return raw
    except Exception:
        pass
    return {}


def resolve_browser_policy(
    cfg: Optional[Dict[str, Any]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> str:
    """Resolve effective browser_policy from env (NO_LAUNCH / BROWSER_POLICY) and guard.json."""
    src_env = env if env is not None else os.environ
    if _env_bool_from(src_env, "AGY_BRIDGE_NO_LAUNCH") is True:
        return "existing-only"
    env_raw = str(src_env.get("AGY_BRIDGE_BROWSER_POLICY") or "").strip()
    if env_raw:
        cleaned = env_raw.lower().replace("_", "-")
        if cleaned in _BROWSER_POLICY_ALIASES:
            return _BROWSER_POLICY_ALIASES[cleaned]
    src_cfg = cfg if isinstance(cfg, dict) else _read_guard_json_dict()
    raw_cfg = src_cfg.get("browser_policy")
    if raw_cfg is not None and str(raw_cfg).strip():
        return normalize_browser_policy(raw_cfg)
    return DEFAULT_BROWSER_POLICY


def normalize_trigger_sensitivity(
    raw: Any,
    *,
    default: str = DEFAULT_TRIGGER_SENSITIVITY,
    strict: bool = False,
) -> str:
    """Normalize trigger_sensitivity string to canonical enum (conservative | balanced | proactive)."""
    cleaned = str(raw or "").strip().lower().replace("_", "-")
    if cleaned in _TRIGGER_SENSITIVITY_ALIASES:
        return _TRIGGER_SENSITIVITY_ALIASES[cleaned]
    if strict:
        raise ValueError(
            f"Invalid trigger_sensitivity {raw!r}; expected one of: {', '.join(VALID_TRIGGER_SENSITIVITIES)}"
        )
    return default


def resolve_trigger_sensitivity(
    cfg: Optional[Mapping[str, Any]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> str:
    """Resolve effective trigger_sensitivity from env (AGY_BRIDGE_TRIGGER_SENSITIVITY) and guard.json."""
    src_env = env if env is not None else os.environ
    env_raw = str(src_env.get("AGY_BRIDGE_TRIGGER_SENSITIVITY") or "").strip()
    if env_raw:
        cleaned = env_raw.lower().replace("_", "-")
        if cleaned in _TRIGGER_SENSITIVITY_ALIASES:
            return _TRIGGER_SENSITIVITY_ALIASES[cleaned]
    src_cfg = cfg if isinstance(cfg, Mapping) else _read_guard_json_dict()
    raw_cfg = src_cfg.get("trigger_sensitivity")
    if raw_cfg is not None and str(raw_cfg).strip():
        return normalize_trigger_sensitivity(raw_cfg)
    return DEFAULT_TRIGGER_SENSITIVITY


def effective_no_launch(
    cfg: Optional[Dict[str, Any]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> bool:
    """Return True when launching a new browser / warm daemon is prohibited."""
    src_env = env if env is not None else os.environ
    if _env_bool_from(src_env, "AGY_BRIDGE_NO_LAUNCH") is True:
        return True
    return resolve_browser_policy(cfg=cfg, env=src_env) == "existing-only"




def _clamp_int(
    raw: Any,
    *,
    minimum: int,
    maximum: int,
) -> Optional[int]:
    """Parse an integer (rejecting booleans) and clamp to [minimum, maximum], or None."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = int(str(raw).strip()) if isinstance(raw, str) else int(raw)
    except (TypeError, ValueError):
        return None
    return max(minimum, min(maximum, val))


def _clamp_float(
    raw: Any,
    *,
    minimum: float,
    maximum: float,
) -> Optional[float]:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(str(raw).strip()) if isinstance(raw, str) else float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val):
        return None
    return max(minimum, min(maximum, val))


def resolve_max_parallel_tabs(
    explicit: Optional[int] = None,
    *,
    cfg: Optional[Mapping[str, Any]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> int:
    """Resolve max parallel browser tabs (explicit > env > guard.json > default 6), clamped [1, 8]."""
    parsed_explicit = _clamp_int(explicit, minimum=MIN_PARALLEL_TABS, maximum=MAX_PARALLEL_TABS)
    if parsed_explicit is not None:
        return parsed_explicit
    src_env = env if env is not None else os.environ
    raw_env = str(src_env.get("AGY_BRIDGE_MAX_PARALLEL_TABS") or "").strip()
    if raw_env:
        parsed_env = _clamp_int(raw_env, minimum=MIN_PARALLEL_TABS, maximum=MAX_PARALLEL_TABS)
        if parsed_env is not None:
            return parsed_env
    src_cfg = cfg if isinstance(cfg, Mapping) else _read_guard_json_dict()
    parsed_cfg = _clamp_int(
        src_cfg.get("max_parallel_tabs"),
        minimum=MIN_PARALLEL_TABS,
        maximum=MAX_PARALLEL_TABS,
    )
    if parsed_cfg is not None:
        return parsed_cfg
    return DEFAULT_MAX_PARALLEL_TABS


def resolve_max_concurrent_bg_jobs(
    *,
    cfg: Optional[Mapping[str, Any]] = None,
) -> int:
    """Resolve max concurrent background jobs from guard.json or default 12, clamped [1, 16]."""
    src_cfg = cfg if isinstance(cfg, Mapping) else _read_guard_json_dict()
    parsed_cfg = _clamp_int(
        src_cfg.get("max_concurrent_bg_jobs"),
        minimum=MIN_CONCURRENT_BG_JOBS,
        maximum=MAX_CONCURRENT_BG_JOBS,
    )
    if parsed_cfg is not None:
        return parsed_cfg
    return DEFAULT_MAX_CONCURRENT_BG_JOBS


def resolve_max_heavy_tabs(
    explicit: Optional[int] = None,
    *,
    max_slots: Optional[int] = None,
    cfg: Optional[Mapping[str, Any]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> int:
    """Resolve max concurrent heavy tabs (explicit > env > guard.json > default 4), clamped [1, max_parallel_tabs]."""
    src_env = env if env is not None else os.environ
    src_cfg = cfg if isinstance(cfg, Mapping) else _read_guard_json_dict()
    cap = resolve_max_parallel_tabs(explicit=max_slots, cfg=src_cfg, env=src_env)
    parsed_explicit = _clamp_int(explicit, minimum=MIN_HEAVY_TABS, maximum=cap)
    if parsed_explicit is not None:
        return parsed_explicit
    raw_env = str(src_env.get("AGY_BRIDGE_MAX_HEAVY_TABS") or "").strip()
    if raw_env:
        parsed_env = _clamp_int(raw_env, minimum=MIN_HEAVY_TABS, maximum=cap)
        if parsed_env is not None:
            return parsed_env
    parsed_cfg = _clamp_int(
        src_cfg.get("max_heavy_tabs"),
        minimum=MIN_HEAVY_TABS,
        maximum=cap,
    )
    if parsed_cfg is not None:
        return parsed_cfg
    return max(MIN_HEAVY_TABS, min(cap, DEFAULT_MAX_HEAVY_TABS))


def resolve_launch_pace_seconds(
    explicit: Optional[float] = None,
    *,
    cfg: Optional[Mapping[str, Any]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> float:
    """Resolve launch pace seconds (explicit > env > guard.json > default 1.5), clamped [0.0, 10.0]."""
    parsed_explicit = _clamp_float(
        explicit,
        minimum=MIN_LAUNCH_PACE_SECONDS,
        maximum=MAX_LAUNCH_PACE_SECONDS,
    )
    if parsed_explicit is not None:
        return parsed_explicit
    src_env = env if env is not None else os.environ
    raw_env = str(src_env.get("AGY_BRIDGE_LAUNCH_PACE_SECONDS") or "").strip()
    if raw_env:
        parsed_env = _clamp_float(
            raw_env,
            minimum=MIN_LAUNCH_PACE_SECONDS,
            maximum=MAX_LAUNCH_PACE_SECONDS,
        )
        if parsed_env is not None:
            return parsed_env
    src_cfg = cfg if isinstance(cfg, Mapping) else _read_guard_json_dict()
    parsed_cfg = _clamp_float(
        src_cfg.get("launch_pace_seconds"),
        minimum=MIN_LAUNCH_PACE_SECONDS,
        maximum=MAX_LAUNCH_PACE_SECONDS,
    )
    if parsed_cfg is not None:
        return parsed_cfg
    return DEFAULT_LAUNCH_PACE_SECONDS


def load_autopilot_config() -> Dict[str, Any]:
    """Load merged autopilot + guard config from ~/.config/agy-gemini-bridge/guard.json."""
    cfg = dict(DEFAULT_AUTOPILOT_CONFIG)
    raw = _read_guard_json_dict()
    for key in DEFAULT_AUTOPILOT_CONFIG:
        if key in raw and raw[key] is not None:
            cfg[key] = raw[key]

    eff_policy = resolve_browser_policy(cfg=raw, env=os.environ)
    cfg["browser_policy"] = eff_policy
    cfg["trigger_sensitivity"] = resolve_trigger_sensitivity(cfg=raw, env=os.environ)
    if "auto_warm_daemon" in raw and raw["auto_warm_daemon"] is not None:
        cfg["auto_warm_daemon"] = bool(raw["auto_warm_daemon"])
    else:
        cfg["auto_warm_daemon"] = eff_policy == "warm-pool"

    env_ap = _env_bool("AGY_BRIDGE_AUTOPILOT")
    if env_ap is not None:
        cfg["autopilot"] = env_ap
    env_ev = _env_bool("AGY_BRIDGE_EVERYDAY_AUTO")
    if env_ev is not None:
        cfg["everyday_auto"] = env_ev
    env_bg = _env_bool("AGY_BRIDGE_BG_DISPATCH")
    if env_bg is not None:
        cfg["background_dispatch"] = env_bg
    env_warm = _env_bool("AGY_BRIDGE_AUTO_WARM")
    if env_warm is not None:
        cfg["auto_warm_daemon"] = env_warm
    if eff_policy == "existing-only" or _env_bool("AGY_BRIDGE_NO_LAUNCH") is True:
        cfg["auto_warm_daemon"] = False
    env_mode = os.environ.get("AGY_BRIDGE_GUARD_MODE", "").strip().lower()
    if env_mode in ("off", "shadow", "advisory", "hybrid", "enforce"):
        cfg["mode"] = env_mode
    env_attached_bg = _env_bool("AGY_BRIDGE_EXISTING_ATTACHED_BG_DISPATCH")
    if env_attached_bg is not None:
        cfg["existing_attached_bg_dispatch"] = env_attached_bg
    else:
        cfg["existing_attached_bg_dispatch"] = bool(cfg.get("existing_attached_bg_dispatch", False))

    eff_max_tabs = resolve_max_parallel_tabs(cfg=raw, env=os.environ)
    cfg["max_parallel_tabs"] = eff_max_tabs
    cfg["max_concurrent_bg_jobs"] = resolve_max_concurrent_bg_jobs(cfg=raw)
    cfg["max_heavy_tabs"] = resolve_max_heavy_tabs(max_slots=eff_max_tabs, cfg=raw, env=os.environ)
    cfg["launch_pace_seconds"] = resolve_launch_pace_seconds(cfg=raw, env=os.environ)
    try:
        cfg["bg_dispatch_max_chars"] = max(256, min(16000, int(cfg.get("bg_dispatch_max_chars", 4000))))
    except (TypeError, ValueError):
        cfg["bg_dispatch_max_chars"] = 4000

    env_local_auto = _env_bool("AGY_BRIDGE_LOCAL_LLM_AUTO")
    if env_local_auto is not None:
        cfg["local_llm_auto"] = env_local_auto
    else:
        cfg["local_llm_auto"] = bool(cfg.get("local_llm_auto", True))

    env_llm_url = os.environ.get("AGY_BRIDGE_LLM_URL", "").strip()
    if env_llm_url:
        cfg["local_llm_url"] = env_llm_url
    else:
        cfg["local_llm_url"] = str(cfg.get("local_llm_url") or DEFAULT_AUTOPILOT_CONFIG["local_llm_url"]).strip()

    env_llm_model = os.environ.get("AGY_BRIDGE_LLM_MODEL", "").strip()
    if env_llm_model:
        cfg["local_llm_model"] = env_llm_model
    else:
        cfg["local_llm_model"] = str(cfg.get("local_llm_model") or DEFAULT_AUTOPILOT_CONFIG["local_llm_model"]).strip()

    cfg["local_llm_max_chars"] = _clamp_int(cfg.get("local_llm_max_chars"), minimum=256, maximum=32000) or 6000
    cfg["local_llm_short_qa_max_chars"] = _clamp_int(cfg.get("local_llm_short_qa_max_chars"), minimum=128, maximum=16000) or 2500
    cfg["local_llm_health_ttl_s"] = _clamp_int(cfg.get("local_llm_health_ttl_s"), minimum=1, maximum=3600) or 30

    raw_indices = cfg.get("gemini_account_indices")
    clean_indices: List[int] = []
    if isinstance(raw_indices, (list, tuple)):
        for item in raw_indices:
            try:
                idx = int(item)
                if idx >= 0 and idx not in clean_indices:
                    clean_indices.append(idx)
            except (TypeError, ValueError):
                continue
    cfg["gemini_account_indices"] = clean_indices

    raw_urls = cfg.get("gemini_account_urls")
    clean_urls: List[str] = []
    if isinstance(raw_urls, (list, tuple)):
        for item in raw_urls:
            s = str(item or "").strip()
            if s and s not in clean_urls:
                clean_urls.append(s)
    cfg["gemini_account_urls"] = clean_urls

    cfg["per_account_max_tabs"] = _clamp_int(cfg.get("per_account_max_tabs"), minimum=1, maximum=8) or 3
    cfg["per_account_max_heavy_tabs"] = _clamp_int(cfg.get("per_account_max_heavy_tabs"), minimum=1, maximum=cfg["per_account_max_tabs"]) or min(2, cfg["per_account_max_tabs"])
    cfg["account_rate_limit_cooldown_s"] = _clamp_int(cfg.get("account_rate_limit_cooldown_s"), minimum=10, maximum=86400) or 900
    cfg["model_cascade_enabled"] = bool(cfg.get("model_cascade_enabled", True))
    cfg["allow_local_heavy_fallback"] = bool(cfg.get("allow_local_heavy_fallback", False))
    cfg["api_pool_enabled"] = bool(cfg.get("api_pool_enabled", False))
    cfg["api_pool_base_url"] = str(cfg.get("api_pool_base_url") or "").strip()
    cfg["api_pool_key_env"] = str(cfg.get("api_pool_key_env") or "AGY_GEMINI_API_KEY").strip() or "AGY_GEMINI_API_KEY"
    raw_key_fallbacks = cfg.get("api_pool_key_env_fallbacks")
    clean_key_fallbacks: List[str] = []
    if isinstance(raw_key_fallbacks, (list, tuple)):
        for item in raw_key_fallbacks:
            env_name = str(item or "").strip()
            if env_name and env_name not in clean_key_fallbacks:
                clean_key_fallbacks.append(env_name)
    cfg["api_pool_key_env_fallbacks"] = (
        clean_key_fallbacks
        if clean_key_fallbacks
        else list(DEFAULT_AUTOPILOT_CONFIG["api_pool_key_env_fallbacks"])
    )
    cfg["api_pool_model"] = str(cfg.get("api_pool_model") or "gemini-2.5-pro").strip() or "gemini-2.5-pro"
    parsed_cache_ttl = _clamp_int(cfg.get("response_cache_ttl_s"), minimum=0, maximum=86400)
    cfg["response_cache_ttl_s"] = 900 if parsed_cache_ttl is None else parsed_cache_ttl

    cfg["inline_payload_max_bytes"] = _clamp_int(cfg.get("inline_payload_max_bytes"), minimum=1024, maximum=524288) or 49152
    cfg["hybrid_small_file_inline_bytes"] = _clamp_int(cfg.get("hybrid_small_file_inline_bytes"), minimum=1024, maximum=262144) or 16384
    cfg["upload_stall_fast_fail_s"] = _clamp_int(cfg.get("upload_stall_fast_fail_s"), minimum=2, maximum=120) or 12

    env_reingest_max = os.environ.get("AGY_BRIDGE_REINGEST_MAX_CHARS", "").strip()
    if env_reingest_max:
        parsed_rm = _clamp_int(env_reingest_max, minimum=500, maximum=100000)
        cfg["reingest_max_chars"] = parsed_rm if parsed_rm is not None else 6000
    else:
        cfg["reingest_max_chars"] = _clamp_int(cfg.get("reingest_max_chars"), minimum=500, maximum=100000) or 6000

    env_reingest_mode = os.environ.get("AGY_BRIDGE_REINGEST_MODE", "").strip().lower()
    raw_rmode = env_reingest_mode or str(cfg.get("reingest_mode") or "structured_digest").strip().lower()
    cfg["reingest_mode"] = raw_rmode if raw_rmode in VALID_REINGEST_MODES else "structured_digest"

    env_compact = _env_bool("AGY_BRIDGE_COMPACT_OUTPUT")
    if env_compact is not None:
        cfg["compact_output_default"] = env_compact
    else:
        cfg["compact_output_default"] = bool(cfg.get("compact_output_default", True))

    raw_tiers = cfg.get("predispatch_tiers")
    clean_tiers: List[str] = []
    if isinstance(raw_tiers, (list, tuple)):
        for item in raw_tiers:
            t_name = str(item or "").strip().lower()
            if t_name in VALID_PREDISPATCH_TIERS and t_name not in clean_tiers:
                clean_tiers.append(t_name)
    cfg["predispatch_tiers"] = clean_tiers if clean_tiers else list(VALID_PREDISPATCH_TIERS)
    return cfg


@contextlib.contextmanager
def _sidecar_flock(lock_path: Path) -> Iterator[None]:
    """Acquire an exclusive advisory flock on a persistent sidecar lock file."""
    _ensure_secure_dir(lock_path.parent)
    if fcntl is None:
        yield
        return
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            os.chmod(lock_path, 0o600)
        except OSError:
            pass
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


@contextlib.contextmanager
def _guard_config_lock(cfg_path: Optional[Path] = None) -> Iterator[None]:
    """Acquire the shared exclusive lock for guard.json."""
    target = cfg_path if cfg_path is not None else guard_config_path()
    lock_path = target.with_name(target.name + ".lock")
    with _sidecar_flock(lock_path):
        yield


def save_guard_config_patch(patch: Dict[str, Any]) -> Dict[str, Any]:
    """Atomically patch guard.json under exclusive lock, failing closed on corruption."""
    cfg_path = guard_config_path()
    with _guard_config_lock(cfg_path):
        existing: Dict[str, Any] = {}
        if os.path.lexists(cfg_path):
            try:
                raw_text = cfg_path.read_text(encoding="utf-8")
                raw = json.loads(raw_text)
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError(
                    f"Refusing to overwrite corrupted guard.json at {cfg_path}: "
                    f"{type(exc).__name__}: {exc}"
                ) from exc
            if not isinstance(raw, dict):
                raise ValueError(
                    f"Refusing to overwrite corrupted guard.json at {cfg_path}: "
                    f"expected JSON object, got {type(raw).__name__}"
                )
            existing = dict(raw)
        existing.update(patch)
        _atomic_write_json(cfg_path, existing)
        return existing


def resolve_relay_socket_path() -> Path:
    env_sock = os.environ.get("AGY_BRIDGE_RELAY_SOCK", "").strip()
    if env_sock:
        return Path(env_sock).expanduser().resolve()
    canon = os.environ.get("AGY_GEMINI_BRIDGE_ROOT", "").strip()
    alias = os.environ.get("AGY_BRIDGE_ROOT", "").strip()
    raw = canon or alias or str(_home_dir() / ".local" / "share" / "agy-gemini-bridge" / "bridge_work")
    bridge_root = Path(raw).expanduser().resolve()
    return bridge_root.parent / "relay.sock"


def probe_warm_daemon(
    socket_path: Optional[Path] = None,
    *,
    timeout_s: Optional[float] = None,
    want_status: bool = False,
) -> Tuple[bool, Dict[str, Any]]:
    """Ultra-fast AF_UNIX ping/status probe against WarmPoolDaemon (<5ms for ping)."""
    sock_path = Path(socket_path) if socket_path else resolve_relay_socket_path()
    if not sock_path.exists():
        return False, {"running": False, "socket_path": str(sock_path)}
    op = "status" if want_status else "ping"
    eff_timeout = float(timeout_s) if timeout_s is not None else (0.60 if want_status else 0.10)
    req_line = (json.dumps({"op": op}, separators=(",", ":")) + "\n").encode("utf-8")
    sock: Optional[socket.socket] = None
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(eff_timeout)
        sock.connect(str(sock_path))
        sock.sendall(req_line)
        buf = bytearray()
        while len(buf) < 65536:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf.extend(chunk)
            if b"\n" in chunk:
                break
        line = bytes(buf).split(b"\n", 1)[0].decode("utf-8", errors="replace").strip()
        if not line:
            return False, {"running": False, "socket_path": str(sock_path)}
        data = json.loads(line)
        if isinstance(data, dict) and data.get("ok"):
            data.setdefault("running", True)
            data.setdefault("socket_path", str(sock_path))
            return True, data
        return False, {"running": False, "socket_path": str(sock_path), "raw": data}
    except Exception as exc:
        return False, {
            "running": False,
            "socket_path": str(sock_path),
            "error": type(exc).__name__,
        }
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def trigger_background_warm_daemon(
    *,
    force: bool = False,
    pool_size: Optional[int] = None,
    bridge_root: Optional[str] = None,
) -> Dict[str, Any]:
    """Non-blockingly spawn `agy-bridge --no-sync daemon start` in background with debounce."""
    if _env_bool("AGY_BRIDGE_AUTO_WARM") is False:
        return {"started": False, "skipped": True, "reason": "auto_warm_disabled"}
    if effective_no_launch():
        return {"started": False, "skipped": True, "reason": "browser_policy_existing_only"}

    alive, info = probe_warm_daemon(timeout_s=0.06)
    if alive:
        return {"started": False, "already_running": True, "daemon": info}

    debounce_file = cache_root_dir() / ".warm_debounce"
    now = time.time()
    if not force and debounce_file.is_file():
        try:
            age = now - debounce_file.stat().st_mtime
            if 0 <= age < WARM_DEBOUNCE_SECONDS:
                return {"started": False, "already_running": False, "debounced": True, "age_s": round(age, 2)}
        except OSError:
            pass

    try:
        _ensure_secure_dir(cache_root_dir())
        debounce_file.write_text(f"{now:.3f}\n", encoding="utf-8")
    except OSError:
        pass

    bridge_py = _repo_root() / "bridge.py"
    if not bridge_py.is_file():
        return {"started": False, "error": f"bridge.py not found at {bridge_py}"}

    cmd = [sys.executable, "-B", str(bridge_py), "--no-sync"]
    if bridge_root:
        cmd.extend(["--bridge-root", str(bridge_root)])
    cmd.extend(["daemon", "start"])
    if pool_size is not None:
        cmd.extend(["--pool-size", str(int(pool_size))])

    env = os.environ.copy()
    env["AGY_DISABLE_BRIDGE_GUARD_HOOK"] = "1"
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
            env=env,
        )
        _SPAWNED_PROCS.append(proc)
        _reap_spawned_procs()
        return {"started": True, "already_running": False, "launcher_pid": proc.pid}
    except Exception as exc:
        return {"started": False, "error": f"{type(exc).__name__}: {exc}"}


def _try_import_pool_router() -> Any:
    """Safely import pool_router if present in repo_root; return None if unavailable."""
    try:
        repo_str = str(_repo_root())
        if repo_str not in sys.path:
            sys.path.insert(0, repo_str)
        import pool_router  # noqa: E402

        return pool_router
    except Exception:
        return None


def _try_import_prompt_presets() -> Any:
    """Safely import prompt_presets if present in repo_root; return None if unavailable."""
    try:
        repo_str = str(_repo_root())
        if repo_str not in sys.path:
            sys.path.insert(0, repo_str)
        import prompt_presets  # noqa: E402

        return prompt_presets
    except Exception:
        return None


def _strip_urls_for_context_scan(text: str) -> str:
    """Strip http(s) URLs so web doc links do not trigger local file path heuristics."""
    return _URL_STRIP_RE.sub(" ", str(text or ""))


def read_local_llm_health_cached(
    cfg: Optional[Mapping[str, Any]] = None,
) -> Tuple[bool, Dict[str, Any]]:
    """Read cached local :11435 health strictly from disk (ZERO live network sockets)."""
    eff_cfg = cfg if cfg is not None else load_autopilot_config()
    llm_url = str(eff_cfg.get("local_llm_url") or DEFAULT_AUTOPILOT_CONFIG["local_llm_url"]).strip()
    try:
        ttl_s = max(1.0, float(eff_cfg.get("local_llm_health_ttl_s", 30) or 30))
    except (TypeError, ValueError):
        ttl_s = 30.0

    pr = sys.modules.get("pool_router")
    if pr is not None and hasattr(pr, "probe_local_llm_cached"):
        try:
            return pr.probe_local_llm_cached(
                llm_url=llm_url,
                ttl_s=ttl_s,
                allow_live_probe=False,
            )
        except Exception:
            pass

    raw_cache = os.environ.get("AGY_BRIDGE_LOCAL_HEALTH_CACHE", "").strip()
    cache_path = (
        Path(raw_cache).expanduser()
        if raw_cache
        else (_home_dir() / ".cache" / "agy-gemini-bridge" / "local_llm_health.json")
    )
    if not cache_path.is_file():
        return False, {"healthy": False, "cached": False, "reason": "cache_missing", "cache_path": str(cache_path)}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return False, {"healthy": False, "cached": False, "reason": "invalid_cache"}
        cached_url = str(data.get("llm_url") or data.get("url") or "").strip().rstrip("/")
        if cached_url and cached_url != llm_url.rstrip("/"):
            return False, {"healthy": False, "cached": False, "reason": "url_mismatch"}
        ts_val = data.get("checked_at")
        if ts_val is None:
            ts_val = data.get("checked_at_ts")
        if ts_val is None:
            ts_val = data.get("ts")
        if ts_val is None:
            ts_val = data.get("timestamp")
        if ts_val is not None:
            age = time.time() - float(ts_val)
        else:
            age = time.time() - cache_path.stat().st_mtime
        if age < 0 or age > ttl_s:
            return False, {"healthy": False, "cached": True, "stale": True, "age_s": round(age, 2)}
        healthy = bool(data.get("healthy", False))
        info = dict(data)
        info["cached"] = True
        info["age_s"] = round(age, 2)
        return healthy, info
    except Exception:
        return False, {"healthy": False, "cached": False, "reason": "cache_read_error"}


def extract_explicit_existing_files(
    prompt: str,
    cwd: Optional[str] = None,
    max_files: int = 8,
    max_total_bytes: int = 262144,
) -> List[str]:
    """Resolve real readable repo-relative files explicitly mentioned in a prompt."""
    cleaned = _strip_urls_for_context_scan(str(prompt or ""))
    if not cleaned.strip() or max_files <= 0 or max_total_bytes <= 0:
        return []
    matches = list(_EXPLICIT_FILE_TOKEN_RE.finditer(cleaned))
    if not matches:
        return []
    try:
        base_dir = Path(cwd).expanduser().resolve() if cwd and str(cwd).strip() else Path.cwd().resolve()
    except OSError:
        return []
    if not base_dir.is_dir():
        return []

    resolved: List[str] = []
    seen = set()
    total_bytes = 0
    for match in matches:
        raw_tok = match.group(0).strip().strip("`\"'(),;:")
        if not raw_tok:
            continue
        if raw_tok.startswith("~"):
            continue
        cand_path = Path(raw_tok)
        try:
            full = (base_dir / cand_path).resolve() if not cand_path.is_absolute() else cand_path.resolve()
            rel = full.relative_to(base_dir).as_posix()
        except (OSError, ValueError):
            continue
        if not rel or rel == "." or rel in seen:
            continue
        if _SENSITIVE_FILE_BASENAME_RE.search(full.name):
            continue
        try:
            if not full.is_file() or not os.access(str(full), os.R_OK):
                continue
            size = int(full.stat().st_size)
        except OSError:
            continue
        if size <= 0 or size > max_total_bytes:
            continue
        if total_bytes + size > max_total_bytes:
            continue
        seen.add(rel)
        resolved.append(rel)
        total_bytes += size
        if len(resolved) >= max_files:
            break
    return resolved


def compact_result_for_reingest(
    result_text: str,
    result_path: Optional[str] = None,
    *,
    max_chars: int = 6000,
    mode: str = "structured_digest",
) -> Dict[str, Any]:
    """Compact oversized bridge output for AGY re-ingestion while preserving disk archive."""
    raw = str(result_text or "")
    orig_len = len(raw)
    eff_mode = str(mode or "structured_digest").strip().lower()
    if eff_mode == "full" or orig_len <= max_chars:
        return {
            "text": raw,
            "compacted": False,
            "original_chars": orig_len,
            "compacted_chars": orig_len,
            "saved_chars": 0,
            "headings": [],
            "filler_chars_removed": 0,
        }

    pp = _try_import_prompt_presets()
    if pp is not None and hasattr(pp, "compact_for_agy_reingest"):
        try:
            res = pp.compact_for_agy_reingest(
                raw,
                result_path=result_path,
                max_chars=max_chars,
                mode=eff_mode,
            )
            if isinstance(res, dict) and isinstance(res.get("text"), str):
                return res
        except Exception:
            pass

    headings = [
        ln.strip()
        for ln in raw.splitlines()
        if ln.lstrip().startswith("#") and len(ln.strip()) <= 120
    ][:24]
    pointer = f"\n\n[Full output archived at {result_path}]" if result_path else "\n\n[Output truncated for re-ingestion]"
    if eff_mode == "truncate":
        keep = max(200, max_chars - len(pointer))
        compacted_text = raw[:keep].rstrip() + pointer
    else:
        heading_block = ""
        if headings:
            heading_block = "## Headings\n" + "\n".join(f"- {h}" for h in headings[:16]) + "\n\n"
        budget = max(400, max_chars - len(heading_block) - len(pointer) - 64)
        head_chars = min(2400, max(200, int(budget * 0.65)))
        tail_chars = min(1200, max(100, budget - head_chars))
        head_part = raw[:head_chars].rstrip()
        tail_part = raw[-tail_chars:].lstrip() if tail_chars > 0 else ""
        omitted = max(0, orig_len - len(head_part) - len(tail_part))
        compacted_text = (
            f"{heading_block}"
            f"{head_part}\n\n"
            f"... [omitted {omitted} chars; structured digest] ...\n\n"
            f"{tail_part}{pointer}"
        )
        if len(compacted_text) > max_chars:
            trim_budget = max(200, max_chars - len(pointer))
            compacted_text = compacted_text[:trim_budget].rstrip() + pointer

    comp_len = len(compacted_text)
    return {
        "text": compacted_text,
        "compacted": True,
        "original_chars": orig_len,
        "compacted_chars": comp_len,
        "saved_chars": max(0, orig_len - comp_len),
        "headings": headings,
        "filler_chars_removed": 0,
    }


def is_safe_for_background_predispatch(
    prompt: str,
    *,
    tier: str,
    max_chars: int = 4000,
    browser_policy: Optional[str] = None,
    daemon_alive: Optional[bool] = None,
    existing_attached_bg_dispatch: Optional[bool] = None,
    cfg: Optional[Mapping[str, Any]] = None,
) -> Tuple[bool, str]:
    """Decide whether a prompt is safe to speculatively pre-dispatch without local files."""
    text = str(prompt or "").strip()
    if not text:
        return False, "empty_prompt"
    if tier != "everyday":
        return False, "not_everyday_tier"
    if len(text) > max_chars:
        return False, "exceeds_max_chars"
    scan_text = _strip_urls_for_context_scan(text)
    if _MUTATION_INTENT_RE.search(scan_text):
        return False, "mutation_intent"
    if _SESSION_REFERENTIAL_RE.search(scan_text):
        return False, "session_referential"
    if _EXPLICIT_BRIDGE_ORCHESTRATION_RE.search(scan_text):
        return False, "explicit_bridge_orchestration"
    if _LOCAL_CONTEXT_HINT_RE.search(scan_text):
        return False, "references_local_context"
    if _INLINE_SECRET_RE.search(text):
        return False, "possible_inline_secret"
    eff_policy = (
        normalize_browser_policy(browser_policy)
        if browser_policy is not None
        else resolve_browser_policy(cfg=cfg)
    )
    if eff_policy != "warm-pool":
        if existing_attached_bg_dispatch is not None:
            eff_attached_bg = bool(existing_attached_bg_dispatch)
        else:
            env_attached_bg = _env_bool("AGY_BRIDGE_EXISTING_ATTACHED_BG_DISPATCH")
            if env_attached_bg is not None:
                eff_attached_bg = env_attached_bg
            elif cfg is not None:
                eff_attached_bg = bool(cfg.get("existing_attached_bg_dispatch", False))
            else:
                eff_attached_bg = bool(load_autopilot_config().get("existing_attached_bg_dispatch", False))
        if not eff_attached_bg:
            return False, "existing_chrome_policy"
        ready, _info = probe_existing_chrome_ready(timeout_s=0.01, cfg=cfg)
        if not ready:
            return False, "existing_chrome_not_ready"
        return True, "eligible"
    if daemon_alive is False:
        return False, "daemon_not_running"
    if daemon_alive is None:
        alive, _ = probe_warm_daemon(want_status=False, timeout_s=0.06)
        if not alive:
            return False, "daemon_not_running"
    return True, "eligible"


def evaluate_predispatch_plan(
    prompt: str,
    *,
    tier: str = "everyday",
    cwd: Optional[str] = None,
    cfg: Optional[Mapping[str, Any]] = None,
    local_llm_healthy: bool = False,
    chrome_ready: bool = False,
    daemon_alive: bool = False,
    repo_planning: bool = False,
    execution_writing: bool = False,
    task_type: Optional[str] = None,
    model: Optional[str] = None,
    thinking: Optional[str] = None,
) -> Dict[str, Any]:
    """Evaluate 3-tier background pre-dispatch plan with zero live network sockets.

    Tier A: Local :11435 instant pre-dispatch (from cached health ONLY).
    Tier B: Everyday Web Gemini (URL-stripped safety check).
    Tier C: Smart Research & Heavy Explicit file-grounded pre-dispatch.
    """
    eff_cfg = dict(DEFAULT_AUTOPILOT_CONFIG)
    if cfg is not None:
        eff_cfg.update(dict(cfg))
    else:
        eff_cfg = load_autopilot_config()

    text = str(prompt or "").strip()
    if not text:
        return {"dispatch": False, "tier": None, "pool": None, "files": [], "reason": "empty_prompt"}
    if not bool(eff_cfg.get("autopilot", True)):
        return {"dispatch": False, "tier": None, "pool": None, "files": [], "reason": "autopilot_off"}
    if not bool(eff_cfg.get("background_dispatch", True)):
        return {"dispatch": False, "tier": None, "pool": None, "files": [], "reason": "bg_dispatch_disabled"}
    if _INLINE_SECRET_RE.search(text):
        return {"dispatch": False, "tier": None, "pool": None, "files": [], "reason": "possible_inline_secret"}

    scan_text = _strip_urls_for_context_scan(text)
    resolved_files = extract_explicit_existing_files(text, cwd=cwd)
    has_local_hint = bool(_LOCAL_CONTEXT_HINT_RE.search(scan_text))
    has_mutation_intent = bool(_MUTATION_INTENT_RE.search(scan_text))
    has_session_referential = bool(_SESSION_REFERENTIAL_RE.search(scan_text))
    has_explicit_bridge_orch = bool(_EXPLICIT_BRIDGE_ORCHESTRATION_RE.search(scan_text))
    if has_mutation_intent:
        return {"dispatch": False, "tier": None, "pool": None, "files": resolved_files, "reason": "mutation_intent"}
    if has_session_referential:
        return {"dispatch": False, "tier": None, "pool": None, "files": resolved_files, "reason": "session_referential"}
    if has_explicit_bridge_orch:
        return {"dispatch": False, "tier": None, "pool": None, "files": resolved_files, "reason": "explicit_bridge_orchestration"}
    compact_default = bool(eff_cfg.get("compact_output_default", True))
    raw_tiers = eff_cfg.get("predispatch_tiers")
    predispatch_tiers = (
        [str(t).strip().lower() for t in raw_tiers if str(t).strip()]
        if isinstance(raw_tiers, (list, tuple))
        else list(VALID_PREDISPATCH_TIERS)
    )

    norm_tier = str(tier or "everyday").strip().lower()
    local_llm_auto = bool(eff_cfg.get("local_llm_auto", True))
    local_max_chars = int(eff_cfg.get("local_llm_max_chars", 6000) or 6000)
    local_model = str(eff_cfg.get("local_llm_model") or DEFAULT_AUTOPILOT_CONFIG["local_llm_model"])
    allow_local_heavy = bool(eff_cfg.get("allow_local_heavy_fallback", False))
    eff_task_type = str(task_type or ("content-draft" if execution_writing else "research")).strip()

    # Tier A: Local :11435 Instant Pre-Dispatch (zero files, zero local hints, zero secrets, zero mutation/session/orch)
    is_heavy_tier_a = bool(
        repo_planning
        or eff_task_type in PLAN_AUDIT_TASK_TYPES
        or norm_tier == "heavy_explicit"
        or (norm_tier == "heavy" and not allow_local_heavy)
    )
    if (
        local_llm_auto
        and local_llm_healthy
        and len(text) <= local_max_chars
        and not resolved_files
        and not has_local_hint
        and not has_mutation_intent
        and not has_session_referential
        and not has_explicit_bridge_orch
        and (norm_tier in ("everyday", "research") or allow_local_heavy)
        and not is_heavy_tier_a
    ):
        return {
            "dispatch": True,
            "tier": "local",
            "pool": "local-llm",
            "mode": "local-llm",
            "model": local_model,
            "thinking": "Low",
            "task_type": "research",
            "files": [],
            "preset": None,
            "compact": compact_default,
            "reason": "local_llm_fast_predispatch",
        }

    web_ready = bool(chrome_ready or daemon_alive)
    if not web_ready:
        if has_local_hint and not resolved_files:
            return {"dispatch": False, "tier": None, "pool": None, "files": [], "reason": "references_local_context"}
        eff_pol = resolve_browser_policy(cfg=eff_cfg)
        if eff_pol == "warm-pool":
            return {"dispatch": False, "tier": None, "pool": None, "files": [], "reason": "daemon_not_running"}
        if not bool(eff_cfg.get("existing_attached_bg_dispatch", False)):
            return {"dispatch": False, "tier": None, "pool": None, "files": [], "reason": "existing_chrome_policy"}
        return {"dispatch": False, "tier": None, "pool": None, "files": [], "reason": "existing_chrome_not_ready"}

    ev_model = str(model or eff_cfg.get("default_everyday_model") or "4 Hydrogen")
    ev_thinking = str(thinking or eff_cfg.get("default_everyday_thinking") or "High")
    if execution_writing:
        ev_model = str(model or eff_cfg.get("default_execution_model") or ev_model)
        ev_thinking = str(thinking or eff_cfg.get("default_execution_thinking") or ev_thinking)

    bg_max_chars = int(eff_cfg.get("bg_dispatch_max_chars", 4000) or 4000)

    # Tier B: Everyday Web Gemini
    if (
        norm_tier == "everyday"
        and "everyday" in predispatch_tiers
        and len(text) <= bg_max_chars
        and not resolved_files
        and not has_local_hint
        and not has_mutation_intent
        and not has_session_referential
        and not has_explicit_bridge_orch
    ):
        return {
            "dispatch": True,
            "tier": "everyday",
            "pool": "web-gemini",
            "mode": "auto",
            "model": ev_model,
            "thinking": ev_thinking,
            "task_type": eff_task_type,
            "files": [],
            "preset": None,
            "compact": compact_default,
            "reason": "everyday_web_predispatch",
        }

    # Tier C: Smart Research & Heavy Explicit Pre-Dispatch
    if "research" in predispatch_tiers or "heavy_explicit" in predispatch_tiers:
        if (
            norm_tier == "research"
            and "research" in predispatch_tiers
            and not resolved_files
            and not has_local_hint
            and not has_mutation_intent
            and len(text) <= 12000
        ):
            r_model = str(model or (eff_cfg.get("default_heavy_model") if repo_planning else ev_model) or "4 Hydrogen")
            r_thinking = str(thinking or (eff_cfg.get("default_heavy_thinking") if repo_planning else ev_thinking) or "High")
            r_task_type = "architecture" if (repo_planning or eff_task_type == "architecture") else eff_task_type
            return {
                "dispatch": True,
                "tier": "research",
                "pool": "web-gemini",
                "mode": "auto",
                "model": r_model,
                "thinking": r_thinking,
                "task_type": r_task_type,
                "files": [],
                "preset": ("wish-plan" if r_task_type == "architecture" else None),
                "compact": compact_default,
                "reason": "research_self_contained_predispatch",
            }

        if (
            "heavy_explicit" in predispatch_tiers
            and len(resolved_files) >= 1
            and not has_mutation_intent
        ):
            # Ensure prompt doesn't mention unresolved file names alongside the resolved ones
            mentioned_files = {
                m.group(0).strip().lstrip("./")
                for m in _LOCAL_CONTEXT_FILE_EXT_RE.finditer(scan_text)
            }
            resolved_basenames = {Path(f).name for f in resolved_files}
            resolved_set = set(resolved_files)
            unresolved = [
                mf for mf in mentioned_files
                if mf not in resolved_set and Path(mf).name not in resolved_basenames
            ]
            if not unresolved:
                h_model = str(model or eff_cfg.get("default_heavy_model") or "4 Neon")
                h_thinking = str(thinking or eff_cfg.get("default_heavy_thinking") or "XHigh")
                h_task_type = str(task_type or ("architecture" if repo_planning else "research"))
                return {
                    "dispatch": True,
                    "tier": "heavy_explicit",
                    "pool": "web-gemini",
                    "mode": "auto",
                    "model": h_model,
                    "thinking": h_thinking,
                    "task_type": h_task_type,
                    "files": resolved_files,
                    "preset": ("wish-audit" if h_task_type == "blind-audit" else None),
                    "compact": compact_default,
                    "reason": "heavy_explicit_files_predispatch",
                }

    if has_local_hint:
        return {"dispatch": False, "tier": None, "pool": None, "files": resolved_files, "reason": "references_local_context"}
    if len(text) > bg_max_chars:
        return {"dispatch": False, "tier": None, "pool": None, "files": resolved_files, "reason": "exceeds_max_chars"}
    return {"dispatch": False, "tier": None, "pool": None, "files": resolved_files, "reason": "not_eligible"}


def _compute_prompt_hash(prompt: str, task_type: str, model: str, thinking: str) -> str:
    raw = f"{task_type}|{model}|{thinking}|{prompt[:2048]}"
    return hashlib.sha256(raw.encode("utf-8", errors="ignore")).hexdigest()[:16]


def _job_file_path(job_id: str) -> Path:
    safe_id = re.sub(r"[^A-Za-z0-9_-]+", "", str(job_id or ""))[:64]
    if not safe_id:
        raise ValueError("Invalid job_id")
    return jobs_dir() / f"{safe_id}.json"


def _read_job_file(path: Path) -> Optional[Dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


_TERMINAL_JOB_STATUSES = ("done", "error", "cancelled", "failed")

_CORRELATION_ENV_FIELDS: Tuple[Tuple[str, str], ...] = (
    ("trigger_id", "AGY_BRIDGE_TRIGGER_ID"),
    ("decision_id", "AGY_BRIDGE_DECISION_ID"),
    ("session_hash", "AGY_BRIDGE_SESSION_HASH"),
    ("offload_id", "AGY_BRIDGE_OFFLOAD_ID"),
    ("attempt_id", "AGY_BRIDGE_ATTEMPT_ID"),
)


def _is_terminal_job_status(status: Any) -> bool:
    return str(status or "") in _TERMINAL_JOB_STATUSES


def _is_forbidden_transition(prev_status: str, next_status: str) -> bool:
    if not prev_status or prev_status == next_status:
        return False
    if prev_status in _TERMINAL_JOB_STATUSES:
        return True
    if prev_status == "running" and next_status == "queued":
        return True
    return False


@contextlib.contextmanager
def _jobs_dir_lock(jobs_root: Optional[Path] = None) -> Iterator[None]:
    """Acquire an exclusive flock on <jobs_dir>/.jobs.lock."""
    jdir = jobs_root if jobs_root is not None else jobs_dir()
    with _sidecar_flock(jdir / ".jobs.lock"):
        yield


@contextlib.contextmanager
def _job_lock(job_path: Path) -> Iterator[None]:
    """Acquire an exclusive flock on the persistent <job_id>.lock sidecar."""
    with _sidecar_flock(job_path.with_suffix(".lock")):
        yield


def _mutate_job(
    job_path: Path,
    mutator: Callable[[Dict[str, Any]], Any],
    fallback_record: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Atomically read, mutate, enforce monotonic transitions, and write job JSON under <job_id>.lock."""
    with _job_lock(job_path):
        disk_rec = _read_job_file(job_path)
        if disk_rec is not None:
            base = copy.deepcopy(disk_rec)
        elif fallback_record is not None:
            base = copy.deepcopy(fallback_record)
        else:
            raise FileNotFoundError(f"Job record missing or unreadable: {job_path}")

        snapshot = copy.deepcopy(base)
        prev_status = str(snapshot.get("status") or "")
        mutator(base)
        next_status = str(base.get("status") or "")
        if _is_forbidden_transition(prev_status, next_status):
            base = snapshot

        if disk_rec is None or base != snapshot:
            _atomic_write_json(job_path, base)
        return base


def _is_bare_or_missing_chat_url(url: Any) -> bool:
    s = str(url or "").strip()
    if not s:
        return True
    base = s.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    return base == "/app" or base.endswith("/app")


def _read_chat_url_sidecar(job_path: Path) -> str:
    sidecar = job_path.with_suffix(".chat_url")
    try:
        if sidecar.is_file():
            raw = sidecar.read_text(encoding="utf-8", errors="replace").strip()
            for line in raw.splitlines():
                cleaned = line.strip()
                if cleaned:
                    return cleaned
    except OSError:
        pass
    return ""


def _populate_chat_url_from_sidecar(job: Dict[str, Any], job_path: Path) -> None:
    if not _is_bare_or_missing_chat_url(job.get("chat_url")):
        return
    sidecar_url = _read_chat_url_sidecar(job_path)
    if sidecar_url and not _is_bare_or_missing_chat_url(sidecar_url):
        job["chat_url"] = sidecar_url
    elif sidecar_url and not str(job.get("chat_url") or "").strip():
        job["chat_url"] = sidecar_url


def _build_worker_env(
    job_record: Mapping[str, Any],
    job_path: Path,
    base_env: Optional[Mapping[str, str]] = None,
) -> Dict[str, str]:
    env = dict(base_env if base_env is not None else os.environ)
    env["AGY_DISABLE_BRIDGE_GUARD_HOOK"] = "1"
    env["AGY_BRIDGE_CHAT_URL_FILE"] = str(job_path.with_suffix(".chat_url"))
    for field, env_key in _CORRELATION_ENV_FIELDS:
        val = str(job_record.get(field) or "").strip()
        if val:
            env[env_key] = val
    return env


@contextlib.contextmanager
def _scoped_worker_env(job_record: Mapping[str, Any], job_path: Path) -> Iterator[None]:
    desired: Dict[str, str] = {
        "AGY_DISABLE_BRIDGE_GUARD_HOOK": "1",
        "AGY_BRIDGE_CHAT_URL_FILE": str(job_path.with_suffix(".chat_url")),
    }
    for field, env_key in _CORRELATION_ENV_FIELDS:
        val = str(job_record.get(field) or "").strip()
        if val:
            desired[env_key] = val
    prev: Dict[str, Optional[str]] = {k: os.environ.get(k) for k in desired}
    os.environ.update(desired)
    try:
        yield
    finally:
        for k, old_v in prev.items():
            if old_v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = old_v


def _resolve_bridge_root_path(bridge_root: Optional[Path] = None) -> Path:
    """Resolve bridge_work root path without creating directories."""
    if bridge_root is not None and str(bridge_root).strip():
        return Path(bridge_root).expanduser().resolve()
    raw_env = (
        os.environ.get("AGY_GEMINI_BRIDGE_ROOT", "").strip()
        or os.environ.get("AGY_BRIDGE_ROOT", "").strip()
    )
    if raw_env:
        return Path(raw_env).expanduser().resolve()
    return _home_dir() / ".local" / "share" / "agy-gemini-bridge" / "bridge_work"




def is_browser_harness_lock_busy(bridge_root: Optional[Path] = None) -> bool:
    """Non-blocking probe returning True if browser_harness.lock is currently held."""
    root = _resolve_bridge_root_path(bridge_root)
    return _is_flock_held(root / "00_STATE" / "browser_harness.lock")


def get_browser_slot_pool_status(
    bridge_root: Optional[Path] = None,
    max_slots: Optional[int] = None,
    max_heavy_slots: Optional[int] = None,
) -> Dict[str, Any]:
    """Non-blocking probe of legacy browser_harness.lock, slot locks, and optional heavy-tab pool."""
    k = resolve_max_parallel_tabs(explicit=max_slots)
    h = resolve_max_heavy_tabs(explicit=max_heavy_slots, max_slots=k)
    root = _resolve_bridge_root_path(bridge_root)
    try:
        repo_str = str(_repo_root())
        if repo_str not in sys.path:
            sys.path.insert(0, repo_str)
        import web_relay  # noqa: E402

        relay_probe = getattr(web_relay, "get_browser_slot_pool_status", None)
        if callable(relay_probe):
            call_kwargs: Dict[str, Any] = {"bridge_root": root, "max_slots": k}
            try:
                params = inspect.signature(relay_probe).parameters
                if "max_heavy_slots" in params or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                ):
                    call_kwargs["max_heavy_slots"] = h
            except (TypeError, ValueError):
                pass
            res = relay_probe(**call_kwargs)
            if isinstance(res, dict):
                return dict(res)
    except Exception:
        pass

    return _probe_browser_slot_locks_fast(
        bridge_root=root,
        max_slots=k,
        max_heavy_slots=h,
    )


_ORIG_GET_BROWSER_SLOT_POOL_STATUS = get_browser_slot_pool_status
_DEVTOOLS_WS_FAST_RE = re.compile(r"^/devtools/browser/[A-Za-z0-9._-]+$")


def _probe_browser_slot_locks_fast(
    bridge_root: Optional[Path] = None,
    max_slots: int = DEFAULT_MAX_PARALLEL_TABS,
    max_heavy_slots: Optional[int] = None,
) -> Dict[str, Any]:
    """Pure-stdlib non-blocking slot lock probe (zero web_relay import)."""
    root = _resolve_bridge_root_path(bridge_root)
    state_dir = root / "00_STATE"
    legacy_held = _is_flock_held(state_dir / "browser_harness.lock")
    slots_dir = state_dir / "browser_slots"
    busy_slot_ids = [i for i in range(max_slots) if _is_flock_held(slots_dir / f"slot_{i}.lock")]
    busy_slots = len(busy_slot_ids)
    free_slots = 0 if legacy_held else max(0, max_slots - busy_slots)
    all_busy = legacy_held or (busy_slots >= max_slots)
    h = (
        max(MIN_HEAVY_TABS, min(max_slots, int(max_heavy_slots)))
        if max_heavy_slots is not None
        else max(MIN_HEAVY_TABS, min(max_slots, DEFAULT_MAX_HEAVY_TABS))
    )
    heavy_busy_ids = [i for i in range(h) if _is_flock_held(slots_dir / f"heavy_{i}.lock")]
    heavy_busy = len(heavy_busy_ids)
    return {
        "max_slots": max_slots,
        "busy_slots": busy_slots,
        "free_slots": free_slots,
        "busy_slot_ids": busy_slot_ids,
        "legacy_lock_held": legacy_held,
        "all_busy": all_busy,
        "max_heavy_slots": h,
        "heavy_busy_slots": heavy_busy,
        "heavy_free_slots": 0 if legacy_held else max(0, h - heavy_busy),
        "heavy_busy_slot_ids": heavy_busy_ids,
        "heavy_all_busy": legacy_held or (heavy_busy >= h),
    }


def get_browser_slot_summary(
    bridge_root: Optional[Path] = None,
    max_slots: Optional[int] = None,
    max_heavy_slots: Optional[int] = None,
) -> Dict[str, Any]:
    """Return non-blocking browser slot pool status summary without forced heavy imports."""
    if "web_relay" in sys.modules or get_browser_slot_pool_status is not _ORIG_GET_BROWSER_SLOT_POOL_STATUS:
        return get_browser_slot_pool_status(
            bridge_root=bridge_root,
            max_slots=max_slots,
            max_heavy_slots=max_heavy_slots,
        )
    k = resolve_max_parallel_tabs(explicit=max_slots)
    h = resolve_max_heavy_tabs(explicit=max_heavy_slots, max_slots=k)
    return _probe_browser_slot_locks_fast(
        bridge_root=bridge_root,
        max_slots=k,
        max_heavy_slots=h,
    )


def _is_fn_monkeypatched(mod: Any, attr_name: str, expected_module: str) -> bool:
    fn = getattr(mod, attr_name, None)
    if fn is None:
        return False
    if type(fn).__module__.startswith("unittest.mock") or hasattr(fn, "assert_called"):
        return True
    if getattr(fn, "__module__", None) != expected_module:
        return True
    if getattr(fn, "__name__", None) != attr_name:
        return True
    return False


def _devtools_active_port_candidates_fast() -> List[Path]:
    explicit = os.environ.get("AGY_BRIDGE_DEVTOOLS_ACTIVE_PORT", "").strip()
    if explicit:
        return [Path(explicit).expanduser()]
    home = _home_dir()
    if sys.platform == "darwin":
        app_support = home / "Library" / "Application Support"
        return [
            app_support / "Google" / "Chrome" / "DevToolsActivePort",
            app_support / "Google" / "Chrome Canary" / "DevToolsActivePort",
            app_support / "Google" / "Chrome Beta" / "DevToolsActivePort",
            app_support / "Chromium" / "DevToolsActivePort",
            app_support / "BraveSoftware" / "Brave-Browser" / "DevToolsActivePort",
        ]
    cfg_dir = home / ".config"
    return [
        cfg_dir / "google-chrome" / "DevToolsActivePort",
        cfg_dir / "google-chrome-beta" / "DevToolsActivePort",
        cfg_dir / "google-chrome-unstable" / "DevToolsActivePort",
        cfg_dir / "chromium" / "DevToolsActivePort",
        home / "snap" / "chromium" / "common" / "chromium" / "DevToolsActivePort",
        cfg_dir / "BraveSoftware" / "Brave-Browser" / "DevToolsActivePort",
    ]


def _read_devtools_port_fast(path: Path) -> Optional[int]:
    try:
        if not path.is_file():
            return None
        raw = path.read_bytes()
        if not raw or len(raw) > 4096 or b"\r" in raw or b"\x00" in raw:
            return None
        lines = raw.decode("utf-8", errors="strict").split("\n")
        if lines and lines[-1] == "":
            lines = lines[:-1]
        if len(lines) != 2:
            return None
        port_str, ws_path = lines[0], lines[1]
        if not port_str or port_str != port_str.strip() or not port_str.isdigit():
            return None
        port = int(port_str)
        if not (1 <= port <= 65535):
            return None
        if not ws_path or ws_path != ws_path.strip() or any(ch.isspace() for ch in ws_path):
            return None
        if not ws_path.startswith("/devtools/browser/") or not _DEVTOOLS_WS_FAST_RE.match(ws_path):
            return None
        return port
    except (OSError, UnicodeDecodeError, ValueError):
        return None


def _tcp_connect_loopback_fast(port: int, timeout_s: float) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=max(0.002, float(timeout_s))):
            return True
    except OSError:
        return False


def _probe_chrome_devtools_fast(
    timeout_s: float = 0.01,
    cdp_url: Optional[str] = None,
) -> Dict[str, Any]:
    """Pure-stdlib fast probe for localhost CDP port or DevToolsActivePort."""
    deadline = time.monotonic() + max(0.002, float(timeout_s))
    port = 9222
    raw_port = os.environ.get("AGY_BRIDGE_CDP_PORT", "").strip()
    if raw_port.isdigit():
        cand_port = int(raw_port)
        if 1 <= cand_port <= 65535:
            port = cand_port
    if cdp_url:
        m = re.match(r"^https?://(?:127\.0\.0\.1|localhost|\[::1\]):(\d+)", str(cdp_url).strip(), re.I)
        if m:
            cand_port = int(m.group(1))
            if 1 <= cand_port <= 65535:
                port = cand_port

    rem = deadline - time.monotonic()
    if rem > 0 and _tcp_connect_loopback_fast(port, min(float(timeout_s), rem)):
        return {
            "reachable": True,
            "state": "tcp_ok",
            "source": "cdp_tcp",
            "port": port,
        }

    stale_port: Optional[int] = None
    for cand in _devtools_active_port_candidates_fast():
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        dtp_port = _read_devtools_port_fast(cand)
        if dtp_port is None:
            continue
        if _tcp_connect_loopback_fast(dtp_port, min(float(timeout_s), rem)):
            return {
                "reachable": True,
                "state": "ws_available",
                "source": "DevToolsActivePort",
                "port": dtp_port,
            }
        if stale_port is None:
            stale_port = dtp_port

    if stale_port is not None:
        return {
            "reachable": False,
            "state": "stale",
            "source": "DevToolsActivePort",
            "port": stale_port,
        }
    return {
        "reachable": False,
        "state": "unreachable",
        "source": None,
        "port": port,
    }


def probe_existing_chrome_ready(
    timeout_s: float = 0.01,
    cfg: Optional[Mapping[str, Any]] = None,
    *,
    bridge_root: Optional[Path] = None,
    cdp_url: Optional[str] = None,
) -> Tuple[bool, Dict[str, Any]]:
    """Fast fail-closed check for an attached Chrome DevTools port + free non-heavy slot.

    Avoids importing web_relay or re-reading guard.json when cfg is supplied; never launches
    Chrome and verifies get_browser_slot_summary() shows at least 1 free slot
    (busy_slots < max_parallel_tabs).
    """
    eff_timeout = max(0.002, min(1.0, float(timeout_s)))
    try:
        eff_cfg: Mapping[str, Any] = cfg if cfg is not None else load_autopilot_config()
        max_tabs = resolve_max_parallel_tabs(cfg=eff_cfg, env=os.environ)
        max_heavy = resolve_max_heavy_tabs(max_slots=max_tabs, cfg=eff_cfg, env=os.environ)
        slot_summary = get_browser_slot_summary(
            bridge_root=bridge_root,
            max_slots=max_tabs,
            max_heavy_slots=max_heavy,
        )
        if not isinstance(slot_summary, dict):
            return False, {"ready": False, "reason": "invalid_slot_summary"}

        legacy_held = bool(slot_summary.get("legacy_lock_held", False))
        eff_max_tabs = int(slot_summary.get("max_slots") or max_tabs)
        busy_slots = eff_max_tabs if legacy_held else int(slot_summary.get("busy_slots") or 0)
        free_slots = max(0, eff_max_tabs - busy_slots)
        has_free_slot = (
            not legacy_held
            and not bool(slot_summary.get("all_busy", False))
            and busy_slots < eff_max_tabs
        )
        if not has_free_slot:
            return False, {
                "ready": False,
                "reason": "no_free_browser_slot",
                "busy_slots": busy_slots,
                "max_parallel_tabs": eff_max_tabs,
                "free_slots": free_slots,
                "slot_summary": slot_summary,
            }

        wr = sys.modules.get("web_relay")
        if wr is not None and _is_fn_monkeypatched(wr, "discover_cdp_endpoint", "web_relay"):
            disc = wr.discover_cdp_endpoint(
                cdp_url=cdp_url or getattr(wr, "DEFAULT_CDP_URL", "http://127.0.0.1:9222"),
                timeout=eff_timeout,
            )
        else:
            disc = _probe_chrome_devtools_fast(timeout_s=eff_timeout, cdp_url=cdp_url)

        if not isinstance(disc, dict):
            return False, {"ready": False, "reason": "invalid_cdp_discovery"}

        reachable = bool(disc.get("reachable", False))
        info: Dict[str, Any] = {
            "ready": reachable,
            "reason": "ready" if reachable else f"chrome_{disc.get('state') or 'unreachable'}",
            "chrome_state": disc.get("state"),
            "source": disc.get("source"),
            "port": disc.get("port"),
            "busy_slots": busy_slots,
            "max_parallel_tabs": eff_max_tabs,
            "free_slots": free_slots,
            "slot_summary": slot_summary,
        }
        return reachable, info
    except Exception as exc:
        return False, {"ready": False, "reason": f"probe_error:{type(exc).__name__}"}


def are_all_browser_slots_busy(
    bridge_root: Optional[Path] = None,
    max_slots: Optional[int] = None,
    *,
    is_heavy: bool = False,
    max_heavy_slots: Optional[int] = None,
    model: Optional[str] = None,
    thinking: Optional[str] = None,
) -> bool:
    """Return True when legacy lock is held, all K slots are busy, or (is_heavy and heavy pool is busy)."""
    eff_heavy = bool(is_heavy) or (
        is_heavy_request(model, thinking) if (model is not None or thinking is not None) else False
    )
    try:
        params = inspect.signature(get_browser_slot_pool_status).parameters
        accepts_heavy = "max_heavy_slots" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
    except (TypeError, ValueError):
        accepts_heavy = False
    if accepts_heavy:
        st = get_browser_slot_pool_status(
            bridge_root=bridge_root,
            max_slots=max_slots,
            max_heavy_slots=max_heavy_slots,
        )
    else:
        st = get_browser_slot_pool_status(bridge_root=bridge_root, max_slots=max_slots)
    all_busy = bool(st.get("all_busy", False))
    heavy_all_busy = bool(st.get("heavy_all_busy", False))
    return all_busy or (eff_heavy and heavy_all_busy)




def _reconcile_job_liveness(job: Dict[str, Any], path: Path) -> Dict[str, Any]:
    """If a job claims to be running/queued but its worker PID died, mark it error."""
    status = str(job.get("status") or "")
    if status not in ("queued", "running"):
        return job
    pid = job.get("pid")
    age_s = time.time() - float(job.get("created_at_ts") or 0.0)
    if isinstance(pid, int) and pid > 0 and not _pid_alive(pid):
        # Allow a tiny grace window right after spawn before worker writes pid/done
        if age_s > 2.0:
            def _mark_dead_pid(rec: Dict[str, Any]) -> None:
                if str(rec.get("status") or "") not in ("queued", "running"):
                    return
                rec_pid = rec.get("pid")
                if isinstance(rec_pid, int) and rec_pid > 0 and _pid_alive(rec_pid):
                    return
                rec["status"] = "error"
                rec["error"] = rec.get("error") or "Background bridge worker exited unexpectedly."
                rec["finished_at"] = _utc_now_iso()
                rec["finished_at_ts"] = time.time()
                _populate_chat_url_from_sidecar(rec, path)
                rec_chat_url = str(rec.get("chat_url") or "").strip()
                if rec_chat_url and rec_chat_url not in str(rec["error"]):
                    rec["error"] = f"{rec['error']} (chat_url={rec_chat_url})"

            try:
                return _mutate_job(path, _mark_dead_pid, fallback_record=job)
            except OSError:
                pass
    elif status == "queued" and age_s > 30.0 and not pid:
        def _mark_stale_queued(rec: Dict[str, Any]) -> None:
            if str(rec.get("status") or "") != "queued" or rec.get("pid"):
                return
            rec["status"] = "error"
            rec["error"] = "Background bridge worker failed to start within 30s."
            rec["finished_at"] = _utc_now_iso()
            rec["finished_at_ts"] = time.time()

        try:
            return _mutate_job(path, _mark_stale_queued, fallback_record=job)
        except OSError:
            pass
    return job


def _unlink_job_and_sidecars(job_path: Path) -> None:
    """Delete an expired/evicted job JSON along with .chat_url and unheld .lock sidecars."""
    try:
        job_path.unlink()
    except OSError:
        pass
    try:
        job_path.with_suffix(".chat_url").unlink()
    except OSError:
        pass
    lock_path = job_path.with_suffix(".lock")
    if fcntl is None or not lock_path.exists():
        return
    try:
        fd = os.open(str(lock_path), os.O_RDWR)
    except OSError:
        return
    locked = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except OSError:
            return
        try:
            lock_path.unlink()
        except OSError:
            pass
    finally:
        if locked:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass


def _prune_old_jobs() -> None:
    jdir = jobs_dir()
    if not jdir.is_dir():
        return
    now = time.time()
    entries: List[Tuple[float, Path]] = []
    try:
        with os.scandir(jdir) as it:
            for entry in it:
                name = entry.name
                if not name.endswith(".json") or name.startswith("."):
                    continue
                try:
                    st = entry.stat()
                except OSError:
                    continue
                p = Path(entry.path)
                if now - st.st_mtime > JOB_TTL_SECONDS:
                    _unlink_job_and_sidecars(p)
                    continue
                entries.append((st.st_mtime, p))
    except OSError:
        return
    if len(entries) > MAX_JOB_FILES:
        entries.sort(key=lambda item: item[0])
        for _, p in entries[: len(entries) - MAX_JOB_FILES]:
            _unlink_job_and_sidecars(p)


def list_jobs(
    *,
    limit: int = 20,
    status_filter: Optional[str] = None,
    prefix: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """List background bridge jobs ordered newest-first (summary view, no huge body)."""
    _reap_spawned_procs()
    jdir = jobs_dir()
    if not jdir.is_dir():
        return []
    eff_limit = max(1, int(limit))
    eff_prefix = str(prefix or "").strip()
    entries: List[Tuple[float, Path]] = []
    try:
        with os.scandir(jdir) as it:
            for entry in it:
                name = entry.name
                if not name.endswith(".json") or name.startswith("."):
                    continue
                if eff_prefix and not name.startswith(eff_prefix):
                    continue
                try:
                    st = entry.stat()
                except OSError:
                    continue
                entries.append((st.st_mtime, Path(entry.path)))
    except OSError:
        return []
    entries.sort(key=lambda item: item[0], reverse=True)
    records: List[Dict[str, Any]] = []
    for _, p in entries:
        job = _read_job_file(p)
        if not job:
            continue
        job = _reconcile_job_liveness(job, p)
        if eff_prefix and not str(job.get("job_id") or "").startswith(eff_prefix):
            continue
        if status_filter and str(job.get("status")) != status_filter:
            continue
        job.pop("result_text", None)
        job.pop("prompt", None)
        records.append(job)
        if len(records) >= eff_limit:
            break
    return records


def get_job(job_id: str, *, include_result: bool = True) -> Optional[Dict[str, Any]]:
    _reap_spawned_procs()
    try:
        p = _job_file_path(job_id)
    except ValueError:
        return None
    if not p.is_file():
        return None
    job = _read_job_file(p)
    if not job:
        return None
    job = _reconcile_job_liveness(job, p)
    _populate_chat_url_from_sidecar(job, p)
    if not include_result:
        job.pop("result_text", None)
        job.pop("prompt", None)
    return job


_ORIG_GET_JOB = get_job


def get_job_status(job_id: str, *, include_result: bool = True) -> Optional[Dict[str, Any]]:
    """Backward/alias wrapper around get_job() populating early .chat_url sidecar."""
    return get_job(job_id, include_result=include_result)


def cancel_job(job_id: str) -> Dict[str, Any]:
    try:
        p = _job_file_path(job_id)
    except ValueError:
        return {"ok": False, "error": f"Invalid job_id: {job_id!r}"}
    if not p.is_file():
        return {"ok": False, "error": f"Job not found: {job_id}"}
    job = _read_job_file(p)
    if not job:
        return {"ok": False, "error": f"Corrupted job file: {job_id}"}
    status = str(job.get("status") or "")
    if _is_terminal_job_status(status):
        return {"ok": True, "job_id": job_id, "status": status, "already_terminal": True}
    pid = job.get("pid")
    killed = False
    if isinstance(pid, int) and pid > 0 and _pid_alive(pid):
        try:
            os.kill(pid, signal.SIGTERM)
            killed = True
        except OSError:
            pass
    for proc in list(_SPAWNED_PROCS):
        if proc.pid == pid:
            try:
                proc.wait(timeout=2.0)
            except Exception:
                pass
    _reap_spawned_procs()

    def _mark_cancelled(rec: Dict[str, Any]) -> None:
        if _is_terminal_job_status(rec.get("status")):
            return
        rec["status"] = "cancelled"
        rec["finished_at"] = _utc_now_iso()
        rec["finished_at_ts"] = time.time()
        rec["error"] = "Cancelled by user/agent."

    updated = _mutate_job(p, _mark_cancelled, fallback_record=job)
    final_status = str(updated.get("status") or "")
    if final_status != "cancelled":
        return {"ok": True, "job_id": job_id, "status": final_status, "already_terminal": True}
    return {"ok": True, "job_id": job_id, "status": "cancelled", "killed_pid": pid if killed else None}


def spawn_background_job(
    *,
    prompt: str,
    title: str = "Background Bridge Task",
    task_type: str = "research",
    model: Optional[str] = None,
    thinking: Optional[str] = None,
    mode: str = "auto",
    transport: str = "auto",
    project: Optional[str] = None,
    files: Optional[List[str]] = None,
    diff: bool = False,
    from_brain: Optional[str] = None,
    source: str = "mcp_background",
    bridge_root: Optional[str] = None,
    synthetic: bool = False,
    timeout_seconds: Optional[int] = None,
    reuse_existing: Optional[bool] = None,
    no_launch: Optional[bool] = None,
    dedup_window_s: float = DEDUP_WINDOW_SECONDS,
    trigger_id: Optional[str] = None,
    decision_id: Optional[str] = None,
    role: Optional[str] = None,
    session_hash: Optional[str] = None,
    offload_id: Optional[str] = None,
    attempt_id: Optional[str] = None,
    preset: Optional[str] = None,
    compact: Optional[bool] = None,
    account_url: Optional[str] = None,
    pool: Optional[str] = None,
    account_index: Optional[int] = None,
    no_cache: bool = False,
) -> Dict[str, Any]:
    """Create a persistent job record and spawn a detached background worker (<5ms)."""
    cfg = load_autopilot_config()
    eff_model, eff_thinking, default_timeout_s = resolve_model_routing(
        cfg,
        task_type=task_type,
        files=files,
        diff=diff,
        model=model,
        thinking=thinking,
        source=source,
    )
    eff_preset = str(preset).strip() if preset and str(preset).strip() else None
    eff_compact = bool(cfg.get("compact_output_default", True)) if compact is None else bool(compact)
    eff_account_url = str(account_url).strip() if account_url and str(account_url).strip() else None
    eff_pool = str(pool).strip() if pool and str(pool).strip() else ("local-llm" if mode == "local-llm" else None)
    policy_no_launch = effective_no_launch(cfg=cfg)
    eff_no_launch = (bool(no_launch) or policy_no_launch) if no_launch is not None else policy_no_launch
    eff_reuse_existing = (bool(reuse_existing) or eff_no_launch) if reuse_existing is not None else eff_no_launch
    if timeout_seconds is not None:
        eff_timeout_s = max(10, min(MAX_JOB_TIMEOUT_SECONDS, int(timeout_seconds)))
        timeout_source = "explicit"
    else:
        eff_timeout_s = compute_volume_aware_timeout(
            default_timeout_s,
            files=files,
            project=project,
        )
        timeout_source = "default"
    jdir = jobs_dir()
    _ensure_secure_dir(jdir)

    prompt_hash = _compute_prompt_hash(prompt, task_type, eff_model, eff_thinking)
    now = time.time()

    with _jobs_dir_lock(jdir):
        _prune_old_jobs()

        # Check active concurrency and deduplication atomically under .jobs.lock
        active_count = 0
        for existing in list_jobs(limit=50):
            st = str(existing.get("status") or "")
            if st in ("queued", "running"):
                active_count += 1
            if (
                dedup_window_s > 0
                and existing.get("prompt_hash") == prompt_hash
                and st in ("queued", "running", "done")
                and (now - float(existing.get("created_at_ts") or 0.0)) <= dedup_window_s
            ):
                return {
                    "dispatched": True,
                    "deduplicated": True,
                    "job_id": existing["job_id"],
                    "status": st,
                    "model": existing.get("model"),
                    "thinking": existing.get("thinking"),
                    "source": existing.get("source"),
                }

        max_conc = int(cfg.get("max_concurrent_bg_jobs", DEFAULT_MAX_CONCURRENT_BG_JOBS))
        if active_count >= max_conc:
            return {
                "dispatched": False,
                "reason": "concurrency_cap",
                "active_jobs": active_count,
                "max_concurrent_bg_jobs": max_conc,
            }

        job_id = f"bg-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        job_path = _job_file_path(job_id)
        record: Dict[str, Any] = {
            "job_id": job_id,
            "status": "queued",
            "source": source,
            "title": str(title or "Background Bridge Task")[:120],
            "task_type": task_type,
            "model": eff_model,
            "thinking": eff_thinking,
            "mode": mode,
            "transport": transport,
            "project": project,
            "files": list(files) if files else [],
            "diff": bool(diff),
            "from_brain": from_brain,
            "bridge_root": bridge_root,
            "synthetic": bool(synthetic),
            "timeout_seconds": eff_timeout_s,
            "timeout_source": timeout_source,
            "reuse_existing": eff_reuse_existing,
            "no_launch": eff_no_launch,
            "preset": eff_preset,
            "compact": eff_compact,
            "account_url": eff_account_url,
            "pool": eff_pool,
            "account_index": account_index,
            "no_cache": bool(no_cache),
            "prompt": prompt,
            "prompt_chars": len(prompt),
            "prompt_hash": prompt_hash,
            "created_at": _utc_now_iso(),
            "created_at_ts": now,
            "started_at": None,
            "finished_at": None,
            "finished_at_ts": None,
            "elapsed_ms": None,
            "pid": None,
            "task_id": None,
            "channel": None,
            "result_path": None,
            "result_preview": None,
            "result_text": None,
            "usage_tokens": None,
            "error": None,
        }
        if trigger_id and str(trigger_id).strip():
            record["trigger_id"] = str(trigger_id).strip()
        if decision_id and str(decision_id).strip():
            record["decision_id"] = str(decision_id).strip()
        if role and str(role).strip():
            record["role"] = str(role).strip()
        if session_hash and str(session_hash).strip():
            record["session_hash"] = str(session_hash).strip()
        if offload_id and str(offload_id).strip():
            record["offload_id"] = str(offload_id).strip()
        if attempt_id and str(attempt_id).strip():
            record["attempt_id"] = str(attempt_id).strip()
        _atomic_write_json(job_path, record)

    worker_cmd = [
        sys.executable,
        "-B",
        str(Path(__file__).resolve()),
        "_worker",
        "--job-id",
        job_id,
    ]
    if no_cache:
        worker_cmd.append("--no-cache")
    env = _build_worker_env(record, job_path)
    try:
        proc = subprocess.Popen(
            worker_cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
            env=env,
        )
        _SPAWNED_PROCS.append(proc)
        _reap_spawned_procs()

        def _attach_pid(rec: Dict[str, Any]) -> None:
            if not rec.get("pid"):
                rec["pid"] = proc.pid

        record = _mutate_job(job_path, _attach_pid, fallback_record=record)
    except Exception as exc:
        err_msg = f"Failed to spawn background worker: {type(exc).__name__}: {exc}"

        def _mark_spawn_error(rec: Dict[str, Any]) -> None:
            if _is_terminal_job_status(rec.get("status")):
                return
            rec["status"] = "error"
            rec["error"] = err_msg
            rec["finished_at"] = _utc_now_iso()
            rec["finished_at_ts"] = time.time()

        record = _mutate_job(job_path, _mark_spawn_error, fallback_record=record)
        return {
            "dispatched": False,
            "reason": "spawn_error",
            "job_id": job_id,
            "error": record.get("error") or "Failed to spawn background worker",
        }

    return {
        "dispatched": True,
        "deduplicated": False,
        "job_id": job_id,
        "status": str(record.get("status") or "queued"),
        "pid": proc.pid,
        "model": eff_model,
        "thinking": eff_thinking,
        "mode": mode,
        "source": source,
        "preset": eff_preset,
        "compact": eff_compact,
        "pool": eff_pool,
        "account_url": eff_account_url,
    }


_TERMINAL_JOB_STATUSES = frozenset({"done", "error", "cancelled", "not_found"})


def wait_jobs(
    job_ids: Sequence[str],
    *,
    wait_mode: str = "all",
    timeout_s: float = 120.0,
    poll_interval: float = 0.2,
    include_full_text: bool = False,
) -> Dict[str, Any]:
    """Wait on multiple background bridge jobs in a single round-trip (`any` or `all`)."""
    clean_ids: List[str] = []
    for raw_id in job_ids or ():
        jid = str(raw_id or "").strip()
        if jid and jid not in clean_ids:
            clean_ids.append(jid)
    mode = str(wait_mode or "all").strip().lower()
    if mode not in ("any", "all"):
        raise ValueError(f"Invalid wait_mode {wait_mode!r}; expected 'any' or 'all'")
    if not clean_ids:
        return {
            "ok": False,
            "wait_mode": mode,
            "timed_out": False,
            "completed_ids": [],
            "pending_ids": [],
            "jobs": {},
            "error": "job_ids must not be empty",
        }

    deadline = time.monotonic() + max(0.0, float(timeout_s))
    step = max(0.005, min(2.0, float(poll_interval)))
    snapshots: Dict[str, Dict[str, Any]] = {}

    while True:
        completed: List[str] = []
        pending: List[str] = []
        for jid in clean_ids:
            rec = get_job(jid, include_result=include_full_text)
            if rec is None:
                snapshots[jid] = {"job_id": jid, "status": "not_found"}
                completed.append(jid)
                continue
            st = str(rec.get("status") or "unknown")
            snapshots[jid] = rec
            if st in _TERMINAL_JOB_STATUSES:
                completed.append(jid)
            else:
                pending.append(jid)

        done_any = mode == "any" and bool(completed)
        done_all = mode == "all" and not pending
        if done_any or done_all:
            return {
                "ok": True,
                "wait_mode": mode,
                "timed_out": False,
                "completed_ids": completed,
                "pending_ids": pending,
                "jobs": snapshots,
            }
        rem = deadline - time.monotonic()
        if rem <= 0:
            return {
                "ok": True,
                "wait_mode": mode,
                "timed_out": True,
                "completed_ids": completed,
                "pending_ids": pending,
                "jobs": snapshots,
            }
        time.sleep(min(step, rem))


def wait_job(
    job_id: str,
    *,
    timeout_s: float = 120.0,
    poll_interval: float = 0.2,
    include_full_text: bool = False,
) -> Dict[str, Any]:
    """Wait until a background job reaches terminal state or timeout expires."""
    start = time.monotonic()
    deadline = start + max(0.1, float(timeout_s))
    base_poll = max(0.05, min(1.0, float(poll_interval)))
    last: Optional[Dict[str, Any]] = None
    last_stat_sig: Optional[Tuple[int, int, int, Optional[int]]] = None
    try:
        job_path = _job_file_path(job_id)
        chat_url_path = job_path.with_suffix(".chat_url")
    except ValueError:
        job_path = None
        chat_url_path = None
    get_job_monkeypatched = (
        get_job is not _ORIG_GET_JOB
        or type(get_job).__module__.startswith("unittest.mock")
        or hasattr(get_job, "assert_called")
    )

    while True:
        job: Optional[Dict[str, Any]] = None
        if not get_job_monkeypatched and last is not None and job_path is not None:
            try:
                st = job_path.stat()
                try:
                    cu_mtime_ns: Optional[int] = (
                        chat_url_path.stat().st_mtime_ns if chat_url_path is not None else None
                    )
                except OSError:
                    cu_mtime_ns = None
                cur_sig = (st.st_mtime_ns, st.st_size, st.st_ino, cu_mtime_ns)
                if cur_sig == last_stat_sig:
                    job = _reconcile_job_liveness(last, job_path)
            except OSError:
                last_stat_sig = None

        if job is None:
            job = get_job(job_id, include_result=True)
            if job is None:
                return {"ok": False, "job_id": job_id, "error": f"Job not found: {job_id}"}
            if job_path is not None:
                _populate_chat_url_from_sidecar(job, job_path)
                if not get_job_monkeypatched:
                    try:
                        st = job_path.stat()
                        try:
                            cu_mtime_ns = (
                                chat_url_path.stat().st_mtime_ns
                                if chat_url_path is not None
                                else None
                            )
                        except OSError:
                            cu_mtime_ns = None
                        last_stat_sig = (st.st_mtime_ns, st.st_size, st.st_ino, cu_mtime_ns)
                    except OSError:
                        last_stat_sig = None

        last = job
        status = str(job.get("status") or "")
        if status in ("done", "error", "cancelled"):
            raw_result_text = job.get("result_text")
            res_path = job.get("result_path")
            out_result_text = raw_result_text
            compaction_meta: Optional[Dict[str, Any]] = None
            if status == "done" and not include_full_text and isinstance(raw_result_text, str):
                cfg = load_autopilot_config()
                rmode = str(cfg.get("reingest_mode") or "structured_digest").strip().lower()
                rmax = int(cfg.get("reingest_max_chars") or 6000)
                if rmode != "full" and len(raw_result_text) > rmax:
                    compaction_meta = compact_result_for_reingest(
                        raw_result_text,
                        result_path=str(res_path) if res_path else None,
                        max_chars=rmax,
                        mode=rmode,
                    )
                    out_result_text = compaction_meta["text"]
            out: Dict[str, Any] = {
                "ok": status == "done",
                "job_id": job_id,
                "status": status,
                "task_id": job.get("task_id"),
                "channel": job.get("channel"),
                "model": job.get("model"),
                "thinking": job.get("thinking"),
                "elapsed_ms": job.get("elapsed_ms"),
                "result_path": res_path,
                "result_text": out_result_text,
                "usage_tokens": job.get("usage_tokens"),
                "chat_url": job.get("chat_url"),
                "error": job.get("error"),
            }
            if job.get("pool") is not None:
                out["pool"] = job.get("pool")
            if job.get("account_index") is not None:
                out["account_index"] = job.get("account_index")
            if job.get("cascade_hops") is not None:
                out["cascade_hops"] = job.get("cascade_hops")
            if job.get("preset") is not None:
                out["preset"] = job.get("preset")
            if job.get("response_cache_hit") is not None:
                out["response_cache_hit"] = bool(job.get("response_cache_hit"))
            if compaction_meta and compaction_meta.get("compacted"):
                out["reingest_compacted"] = True
                out["reingest_original_chars"] = compaction_meta.get("original_chars")
                out["reingest_compacted_chars"] = compaction_meta.get("compacted_chars")
                out["reingest_saved_chars"] = compaction_meta.get("saved_chars")
            if job.get("partial_chars") is not None:
                out["partial_chars"] = job.get("partial_chars")
            if job.get("partial_path"):
                out["partial_path"] = job.get("partial_path")
            if job.get("partial_preview"):
                out["partial_preview"] = job.get("partial_preview")
            return out
        now = time.monotonic()
        if now >= deadline:
            return {
                "ok": False,
                "timed_out": True,
                "job_id": job_id,
                "status": status,
                "model": last.get("model"),
                "thinking": last.get("thinking"),
                "chat_url": last.get("chat_url"),
                "error": f"Job {job_id} is still {status} after {timeout_s:.1f}s; call wait again or check status.",
            }
        elapsed = now - start
        step = min(1.0, max(base_poll, 0.5)) if elapsed >= 5.0 else base_poll
        remaining = deadline - now
        time.sleep(max(0.01, min(step, remaining)))


def _execute_worker_job(job_id: str, *, no_cache: Optional[bool] = None) -> int:
    """Internal detached worker entrypoint: executes a queued job via bridge.cmd_run."""
    job_path = _job_file_path(job_id)
    t0 = time.monotonic()

    def _mark_running(rec: Dict[str, Any]) -> None:
        if _is_terminal_job_status(rec.get("status")):
            return
        rec["status"] = "running"
        rec["pid"] = os.getpid()
        rec["started_at"] = _utc_now_iso()

    try:
        job = _mutate_job(job_path, _mark_running)
    except (FileNotFoundError, OSError):
        return 1
    if _is_terminal_job_status(job.get("status")):
        return 0

    with _scoped_worker_env(job, job_path):
        try:
            # Optional test hook for fast deterministic worker verification without network/browser
            mock_reply = os.environ.get("AGY_BRIDGE_MOCK_WORKER_REPLY", "").strip()
            if mock_reply:
                mock_delay = float(os.environ.get("AGY_BRIDGE_MOCK_WORKER_DELAY_S", "0") or "0")
                if mock_delay > 0:
                    time.sleep(min(5.0, mock_delay))
                elapsed_ms = int(round((time.monotonic() - t0) * 1000))

                def _mark_mock_done(rec: Dict[str, Any]) -> None:
                    if _is_terminal_job_status(rec.get("status")):
                        return
                    rec["status"] = "done"
                    rec["channel"] = "mock-warm-pool"
                    rec["task_id"] = f"mock-{job_id}"
                    rec["result_text"] = mock_reply[:MAX_RESULT_STORED_CHARS]
                    rec["result_preview"] = mock_reply[:300]
                    rec["elapsed_ms"] = elapsed_ms
                    rec["usage_tokens"] = {
                        "input_est": max(1, len(str(rec.get("prompt") or "")) // 4),
                        "output_est": max(1, len(mock_reply) // 4),
                    }
                    rec["finished_at"] = _utc_now_iso()
                    rec["finished_at_ts"] = time.time()
                    _populate_chat_url_from_sidecar(rec, job_path)

                job = _mutate_job(job_path, _mark_mock_done, fallback_record=job)
                if job.get("status") != "done":
                    return 0
                _emit_worker_correlation(job, status="complete", elapsed_ms=elapsed_ms)
                return 0

            repo_str = str(_repo_root())
            if repo_str not in sys.path:
                sys.path.insert(0, repo_str)
            import bridge  # noqa: E402

            cfg = load_autopilot_config()
            policy_no_launch = effective_no_launch(cfg=cfg)
            eff_no_launch = bool(job.get("no_launch", False)) or policy_no_launch
            eff_reuse_existing = bool(job.get("reuse_existing", False)) or eff_no_launch
            files_arg = _flatten_files_list(job.get("files"))
            eff_model, eff_thinking, default_timeout_s = resolve_model_routing(
                cfg,
                task_type=str(job.get("task_type") or "research"),
                files=files_arg,
                diff=bool(job.get("diff", False)),
                model=job.get("model"),
                thinking=job.get("thinking"),
                source=str(job.get("source") or "mcp_background"),
            )
            computed_timeout_s = compute_volume_aware_timeout(
                default_timeout_s,
                files=files_arg,
                project=job.get("project"),
            )
            raw_timeout = job.get("timeout_seconds")
            parsed_raw_timeout: Optional[int] = None
            if raw_timeout is not None:
                try:
                    parsed_raw_timeout = int(raw_timeout)
                except (TypeError, ValueError):
                    parsed_raw_timeout = None
            timeout_source = str(job.get("timeout_source") or "").strip().lower()
            if parsed_raw_timeout is not None and (
                timeout_source == "explicit" or parsed_raw_timeout > computed_timeout_s
            ):
                eff_timeout = max(10, min(MAX_JOB_TIMEOUT_SECONDS, parsed_raw_timeout))
            else:
                eff_timeout = max(10, min(MAX_JOB_TIMEOUT_SECONDS, computed_timeout_s))

            ns = argparse.Namespace(
                bridge_root=job.get("bridge_root"),
                remote=None,
                no_sync=True,
                type=job.get("task_type") or "research",
                title=job.get("title") or "Background Bridge Task",
                project=job.get("project"),
                files=files_arg,
                diff=bool(job.get("diff", False)),
                extra_context=None,
                from_brain=job.get("from_brain"),
                brain_max_kb=16,
                brain_turns=6,
                max_snapshot_kb=512,
                model=eff_model,
                thinking=eff_thinking,
                instructions=job.get("prompt") or "",
                mode=job.get("mode") or "auto",
                transport=job.get("transport") or "auto",
                writeback="dom",
                git_remote=None,
                sync_repo=None,
                allow_dirty=False,
                attach=None,
                tool_mode="",
                timeout=eff_timeout,
                cdp_url=bridge.DEFAULT_CDP_URL,
                llm_url=str(cfg.get("local_llm_url") or bridge.DEFAULT_LLM_URL),
                llm_model=str(cfg.get("local_llm_model") or bridge.DEFAULT_LLM_MODEL),
                gem_url=job.get("account_url") or None,
                account_url=job.get("account_url") or None,
                preset=job.get("preset") or None,
                compact=(
                    bool(job.get("compact"))
                    if job.get("compact") is not None
                    else bool(cfg.get("compact_output_default", True))
                ),
                full_stdout=False,
                reuse_existing=eff_reuse_existing,
                no_launch=eff_no_launch,
                attach_existing=False,
                wait_allow=bridge.DEFAULT_WAIT_ALLOW_SECONDS,
                devtools_active_port_file=None,
                upload_timeout=bridge.DEFAULT_UPLOAD_TIMEOUT_SECONDS,
                debug_upload=False,
                gem_slots=False,
                async_sync=True,
                cold=False,
                strict_warm_pool=False,
                pool_size=None,
                no_cache=(bool(no_cache) or bool(job.get("no_cache", False))),
                synthetic=bool(job.get("synthetic", False)),
            )
            res = bridge.cmd_run(ns)
            elapsed_ms = int(round((time.monotonic() - t0) * 1000))
            result_path = (
                res.get("archived_result")
                or res.get("result_path")
                or res.get("outbox_result")
            )
            result_text = ""
            if isinstance(result_path, str) and os.path.isfile(result_path):
                try:
                    result_text = Path(result_path).read_text(encoding="utf-8", errors="replace")
                except OSError:
                    result_text = ""
            if not result_text and isinstance(res.get("result_md"), str):
                result_text = res["result_md"]
            if not result_text and isinstance(res.get("reply_preview"), str):
                result_text = res["reply_preview"]
            if not result_text and isinstance(res.get("bundle_instructions"), str):
                result_text = res["bundle_instructions"]

            def _mark_done(rec: Dict[str, Any]) -> None:
                if _is_terminal_job_status(rec.get("status")):
                    return
                rec["status"] = "done"
                rec["task_id"] = res.get("task_id") or res.get("taskId")
                rec["channel"] = res.get("channel") or res.get("mode")
                rec["result_path"] = result_path
                rec["result_text"] = result_text[:MAX_RESULT_STORED_CHARS]
                rec["result_preview"] = result_text[:300]
                rec["elapsed_ms"] = elapsed_ms
                res_chat_url = str(res.get("chat_url") or "").strip()
                if res_chat_url and not _is_bare_or_missing_chat_url(res_chat_url):
                    rec["chat_url"] = res_chat_url
                _populate_chat_url_from_sidecar(rec, job_path)
                rec["usage_tokens"] = {
                    "input_est": res.get("input_tokens_est") or res.get("estimated_input_tokens"),
                    "output_est": res.get("output_tokens_est") or res.get("estimated_output_tokens"),
                    "saved_est": res.get("estimated_saved_tokens"),
                    "prompt_tokens_est": res.get("prompt_tokens_est"),
                    "bundle_tokens_est": res.get("bundle_tokens_est"),
                    "input_scope": res.get("input_scope"),
                }
                rec["finished_at"] = _utc_now_iso()
                rec["finished_at_ts"] = time.time()
                if res.get("slot_id") is not None:
                    try:
                        rec["slot_id"] = int(res["slot_id"])
                    except (TypeError, ValueError):
                        pass
                if res.get("queue_wait_ms") is not None:
                    try:
                        rec["queue_wait_ms"] = int(round(float(res["queue_wait_ms"])))
                    except (TypeError, ValueError):
                        pass
                if res.get("pool") is not None:
                    rec["pool"] = str(res["pool"])
                if res.get("account_index") is not None:
                    try:
                        rec["account_index"] = int(res["account_index"])
                    except (TypeError, ValueError):
                        pass
                if res.get("cascade_hops") is not None:
                    try:
                        rec["cascade_hops"] = int(res["cascade_hops"])
                    except (TypeError, ValueError):
                        pass
                if res.get("preset") is not None and not rec.get("preset"):
                    rec["preset"] = str(res["preset"])
                if res.get("reingest_saved_tokens_est") is not None:
                    try:
                        rec["reingest_saved_tokens_est"] = int(res["reingest_saved_tokens_est"])
                    except (TypeError, ValueError):
                        pass
                if "response_cache_hit" in res and res.get("response_cache_hit") is not None:
                    rec["response_cache_hit"] = bool(res.get("response_cache_hit"))

            job = _mutate_job(job_path, _mark_done, fallback_record=job)
            if job.get("status") != "done":
                return 0
            raw_st = str(res.get("status") or "OK").strip().upper()
            corr_st = "partial" if "PARTIAL" in raw_st else ("error" if raw_st in ("ERROR", "FAIL", "FAILED") or res.get("error") else "complete")
            _emit_worker_correlation(job, status=corr_st, elapsed_ms=elapsed_ms)
            return 0
        except BaseException as exc:
            elapsed_ms = int(round((time.monotonic() - t0) * 1000))
            raw_exc_str = str(exc)
            err_msg = f"{type(exc).__name__}: {raw_exc_str[:600]}"
            exc_chat_url = str(getattr(exc, "chat_url", "") or "").strip()
            exc_slot_id = getattr(exc, "slot_id", None)
            exc_queue_wait_ms = getattr(exc, "queue_wait_ms", None)
            exc_task_id = str(getattr(exc, "task_id", "") or "").strip()
            exc_partial_md = str(getattr(exc, "partial_md", "") or "")
            raw_partial_chars = getattr(exc, "partial_chars", None)
            if raw_partial_chars is not None:
                try:
                    exc_partial_chars = int(raw_partial_chars)
                except (TypeError, ValueError):
                    exc_partial_chars = len(exc_partial_md)
            else:
                exc_partial_chars = len(exc_partial_md)
            exc_partial_preview = exc_partial_md[:4000]
            exc_partial_path = str(getattr(exc, "partial_path", "") or "").strip()
            if not exc_partial_path:
                m_partial = re.search(
                    r"Partial sanitized output saved to:\s*([^\r\n]+)",
                    raw_exc_str,
                )
                if m_partial:
                    exc_partial_path = m_partial.group(1).strip()
            if not exc_partial_path and exc_task_id:
                try:
                    b_root = _resolve_bridge_root_path(job.get("bridge_root"))
                    candidate_partial = b_root / "02_OUTBOX" / f"{exc_task_id}.partial.md"
                    if candidate_partial.is_file():
                        exc_partial_path = str(candidate_partial)
                except OSError:
                    pass

            def _mark_error(rec: Dict[str, Any]) -> None:
                if _is_terminal_job_status(rec.get("status")):
                    return
                rec["status"] = "error"
                rec["elapsed_ms"] = elapsed_ms
                rec["finished_at"] = _utc_now_iso()
                rec["finished_at_ts"] = time.time()
                if exc_task_id and not rec.get("task_id"):
                    rec["task_id"] = exc_task_id
                if exc_slot_id is not None:
                    try:
                        rec["slot_id"] = int(exc_slot_id)
                    except (TypeError, ValueError):
                        pass
                if exc_queue_wait_ms is not None:
                    try:
                        rec["queue_wait_ms"] = int(round(float(exc_queue_wait_ms)))
                    except (TypeError, ValueError):
                        pass
                if exc_partial_chars > 0 or exc_partial_preview:
                    rec["partial_chars"] = exc_partial_chars
                if exc_partial_preview:
                    rec["partial_preview"] = exc_partial_preview
                if exc_partial_path:
                    rec["partial_path"] = exc_partial_path
                if exc_chat_url and not _is_bare_or_missing_chat_url(exc_chat_url):
                    rec["chat_url"] = exc_chat_url
                _populate_chat_url_from_sidecar(rec, job_path)
                final_err = err_msg
                rec_chat_url = str(rec.get("chat_url") or "").strip()
                if rec_chat_url and rec_chat_url not in final_err:
                    final_err = f"{final_err} (chat_url={rec_chat_url})"
                rec["error"] = final_err

            job = _mutate_job(job_path, _mark_error, fallback_record=job)
            _emit_worker_correlation(job, status="error", elapsed_ms=elapsed_ms, note=job.get("error") or err_msg)
            return 1


def _emit_worker_correlation(
    job: Mapping[str, Any],
    *,
    status: str,
    elapsed_ms: Optional[int] = None,
    note: str = "",
) -> None:
    if not (job.get("trigger_id") or job.get("decision_id")):
        return
    try:
        repo_str = str(_repo_root())
        if repo_str not in sys.path:
            sys.path.insert(0, repo_str)
        import analytics  # noqa: E402

        raw_root = job.get("bridge_root")
        b_root = Path(str(raw_root)).expanduser().resolve() if raw_root else None
        call_kwargs: Dict[str, Any] = {
            "status": status,
            "role": str(job.get("role") or job.get("model") or ""),
            "model": str(job.get("model") or ""),
            "thinking": str(job.get("thinking") or ""),
            "task_type": str(job.get("task_type") or ""),
            "task_id": str(job.get("task_id") or "") or None,
            "channel": str(job.get("channel") or "") or None,
            "trigger_id": str(job.get("trigger_id") or "") or None,
            "decision_id": str(job.get("decision_id") or "") or None,
            "elapsed_ms": elapsed_ms,
            "synthetic": bool(job.get("synthetic", False)) or (_env_bool("AGY_BRIDGE_SYNTHETIC") is True),
            "note": note,
        }
        try:
            sig = inspect.signature(analytics.record_bridge_run_event)
            params = sig.parameters
            accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            if job.get("slot_id") is not None and (accepts_var_kw or "slot_id" in params):
                call_kwargs["slot_id"] = int(job["slot_id"])
            if job.get("queue_wait_ms") is not None and (accepts_var_kw or "queue_wait_ms" in params):
                call_kwargs["queue_wait_ms"] = int(round(float(job["queue_wait_ms"])))
            for opt_key in ("pool", "preset"):
                if job.get(opt_key) is not None and (accepts_var_kw or opt_key in params):
                    call_kwargs[opt_key] = str(job[opt_key])
            for int_key in ("account_index", "cascade_hops", "reingest_saved_tokens_est"):
                if job.get(int_key) is not None and (accepts_var_kw or int_key in params):
                    call_kwargs[int_key] = int(job[int_key])
        except (TypeError, ValueError):
            pass
        analytics.record_bridge_run_event(b_root, **call_kwargs)
    except Exception:
        pass


def autopilot_enable(
    *,
    mode: str = "advisory",
    everyday: bool = True,
    background_dispatch: bool = True,
    warm_daemon: Optional[bool] = None,
    browser_policy: Optional[str] = None,
    trigger_sensitivity: Optional[str] = None,
    existing_attached_bg_dispatch: Optional[bool] = None,
    bridge_root: Optional[str] = None,
) -> Dict[str, Any]:
    """Enable persistent background Bridge Autopilot (equivalent to `/bridge on`)."""
    eff_mode = mode if mode in ("advisory", "hybrid", "enforce", "shadow") else "advisory"
    raw_cfg = _read_guard_json_dict()
    if browser_policy is not None:
        persisted_policy = normalize_browser_policy(browser_policy)
    else:
        persisted_policy = normalize_browser_policy(raw_cfg.get("browser_policy"))

    if trigger_sensitivity is not None:
        persisted_sensitivity = normalize_trigger_sensitivity(trigger_sensitivity)
    else:
        persisted_sensitivity = normalize_trigger_sensitivity(raw_cfg.get("trigger_sensitivity"))

    if persisted_policy == "existing-only":
        persisted_warm = False
    elif warm_daemon is not None:
        persisted_warm = bool(warm_daemon)
    else:
        persisted_warm = persisted_policy == "warm-pool"

    if existing_attached_bg_dispatch is not None:
        persisted_attached_bg = bool(existing_attached_bg_dispatch)
    else:
        persisted_attached_bg = bool(raw_cfg.get("existing_attached_bg_dispatch", False))

    patch: Dict[str, Any] = {
        "autopilot": True,
        "mode": eff_mode,
        "browser_policy": persisted_policy,
        "trigger_sensitivity": persisted_sensitivity,
        "everyday_auto": bool(everyday),
        "background_dispatch": bool(background_dispatch),
        "auto_warm_daemon": bool(persisted_warm),
    }
    if existing_attached_bg_dispatch is not None:
        patch["existing_attached_bg_dispatch"] = persisted_attached_bg
    saved = save_guard_config_patch(patch)
    runtime_policy = resolve_browser_policy(cfg=saved, env=os.environ)
    runtime_sensitivity = resolve_trigger_sensitivity(cfg=saved, env=os.environ)
    env_attached_bg = _env_bool("AGY_BRIDGE_EXISTING_ATTACHED_BG_DISPATCH")
    runtime_attached_bg = (
        env_attached_bg
        if env_attached_bg is not None
        else bool(saved.get("existing_attached_bg_dispatch", persisted_attached_bg))
    )
    eff_warm = (
        bool(persisted_warm)
        and runtime_policy != "existing-only"
        and _env_bool("AGY_BRIDGE_AUTO_WARM") is not False
    )

    warm_res: Dict[str, Any] = {"skipped": True}
    daemon_alive = False
    daemon_info: Dict[str, Any] = {}
    if eff_warm:
        warm_res = trigger_background_warm_daemon(bridge_root=bridge_root)
        if warm_res.get("already_running") and isinstance(warm_res.get("daemon"), dict):
            daemon_alive = True
            daemon_info = dict(warm_res["daemon"])
    elif warm_daemon is True and runtime_policy == "existing-only":
        warm_res = {"started": False, "skipped": True, "reason": "browser_policy_existing_only"}
    if not daemon_alive and not warm_res.get("started"):
        daemon_alive, daemon_info = probe_warm_daemon(want_status=False, timeout_s=0.10)
    return {
        "ok": True,
        "autopilot": True,
        "mode": eff_mode,
        "browser_policy": runtime_policy,
        "trigger_sensitivity": runtime_sensitivity,
        "no_launch": effective_no_launch(cfg=saved),
        "everyday_auto": bool(everyday),
        "background_dispatch": bool(background_dispatch),
        "auto_warm_daemon": eff_warm,
        "existing_attached_bg_dispatch": runtime_attached_bg,
        "guard_config_path": str(guard_config_path()),
        "saved_config": saved,
        "warm_launch": warm_res,
        "warm_daemon": daemon_info if daemon_alive else {"running": False, "warming": bool(warm_res.get("started"))},
        "active_jobs": [j for j in list_jobs(limit=10) if j.get("status") in ("queued", "running")],
    }


def autopilot_disable(
    *,
    stop_daemon: bool = False,
    keep_mode: Optional[str] = None,
) -> Dict[str, Any]:
    """Disable persistent background Bridge Autopilot (equivalent to `/bridge off`)."""
    target_mode = keep_mode if keep_mode in ("off", "shadow", "advisory", "hybrid") else "off"
    patch = {
        "autopilot": False,
        "background_dispatch": False,
        "mode": target_mode,
    }
    saved = save_guard_config_patch(patch)
    stop_res: Dict[str, Any] = {"skipped": True}
    if stop_daemon:
        try:
            repo_str = str(_repo_root())
            if repo_str not in sys.path:
                sys.path.insert(0, repo_str)
            import relay_daemon  # noqa: E402

            stop_res = relay_daemon.daemon_stop()
        except Exception as exc:
            stop_res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    return {
        "ok": True,
        "autopilot": False,
        "mode": target_mode,
        "background_dispatch": False,
        "guard_config_path": str(guard_config_path()),
        "saved_config": saved,
        "daemon_stop": stop_res,
    }


def autopilot_status(*, bridge_root: Optional[str] = None) -> Dict[str, Any]:
    """Return live status of Autopilot config, Warm Pool Daemon, background jobs, and today's usage."""
    cfg = load_autopilot_config()
    daemon_alive, daemon_info = probe_warm_daemon(want_status=True, timeout_s=0.60)
    recent_jobs = list_jobs(limit=10)
    active_jobs = [j for j in recent_jobs if j.get("status") in ("queued", "running")]

    today_summary: Dict[str, Any] = {}
    try:
        repo_str = str(_repo_root())
        if repo_str not in sys.path:
            sys.path.insert(0, repo_str)
        import usage_report  # noqa: E402

        canon = bridge_root or os.environ.get("AGY_GEMINI_BRIDGE_ROOT", "").strip() or str(
            _home_dir() / ".local" / "share" / "agy-gemini-bridge" / "bridge_work"
        )
        rep = usage_report.build_usage_report(Path(canon).expanduser().resolve(), today_only=True)
        today_summary = {
            "completed_tasks": rep["invocations"]["completed_tasks"],
            "bridge_input_tokens": rep["bridge_tokens"]["input_tokens_est"],
            "bridge_output_tokens": rep["bridge_tokens"]["output_tokens_est"],
            "bridge_tokens_total": rep["bridge_tokens"]["total_tokens_est"],
            "direct_tokens_saved_1x": rep["agy_savings"].get("direct_tokens_saved_est", 0),
            "api_equiv_cost_usd": rep["agy_savings"].get("api_equiv_cost_usd", 0.0),
            "auto_triggers": rep["auto_triggers"]["total_triggers"],
            "everyday_triggers": rep["auto_triggers"]["everyday_triggers"],
            "heavy_triggers": rep["auto_triggers"]["heavy_triggers"],
            "background_dispatched_triggers": rep["auto_triggers"].get("background_dispatched_triggers", 0),
            "conversion_rate_pct": rep["auto_triggers"]["conversion_rate_pct"],
        }
    except Exception:
        today_summary = {}

    return {
        "ok": True,
        "version": AUTOPILOT_VERSION,
        "autopilot": bool(cfg.get("autopilot", False)),
        "mode": cfg.get("mode", "shadow"),
        "browser_policy": cfg.get("browser_policy", DEFAULT_BROWSER_POLICY),
        "trigger_sensitivity": cfg.get("trigger_sensitivity", DEFAULT_TRIGGER_SENSITIVITY),
        "no_launch": effective_no_launch(cfg=cfg),
        "everyday_auto": bool(cfg.get("everyday_auto", True)),
        "background_dispatch": bool(cfg.get("background_dispatch", True)),
        "auto_warm_daemon": bool(cfg.get("auto_warm_daemon", False)),
        "existing_attached_bg_dispatch": bool(cfg.get("existing_attached_bg_dispatch", False)),
        "max_parallel_tabs": int(cfg.get("max_parallel_tabs", DEFAULT_MAX_PARALLEL_TABS)),
        "max_concurrent_bg_jobs": int(cfg.get("max_concurrent_bg_jobs", DEFAULT_MAX_CONCURRENT_BG_JOBS)),
        "max_heavy_tabs": int(cfg.get("max_heavy_tabs", DEFAULT_MAX_HEAVY_TABS)),
        "launch_pace_seconds": float(cfg.get("launch_pace_seconds", DEFAULT_LAUNCH_PACE_SECONDS)),
        "browser_slot_pool": get_browser_slot_pool_status(
            bridge_root=Path(bridge_root) if bridge_root else None,
            max_slots=cfg.get("max_parallel_tabs"),
            max_heavy_slots=cfg.get("max_heavy_tabs"),
        ),
        "default_everyday_model": cfg.get("default_everyday_model"),
        "default_everyday_thinking": cfg.get("default_everyday_thinking"),
        "default_execution_model": cfg.get("default_execution_model"),
        "default_execution_thinking": cfg.get("default_execution_thinking"),
        "default_heavy_model": cfg.get("default_heavy_model"),
        "default_heavy_thinking": cfg.get("default_heavy_thinking"),
        "guard_config_path": str(guard_config_path()),
        "warm_daemon": daemon_info if daemon_alive else {"running": False, "socket_path": str(resolve_relay_socket_path())},
        "active_jobs_count": len(active_jobs),
        "active_jobs": active_jobs,
        "recent_jobs_count": len(recent_jobs),
        "today": today_summary,
        "local_llm_auto": bool(cfg.get("local_llm_auto", True)),
        "compact_output_default": bool(cfg.get("compact_output_default", True)),
        "reingest_mode": cfg.get("reingest_mode", "structured_digest"),
        "reingest_max_chars": int(cfg.get("reingest_max_chars", 6000)),
        "predispatch_tiers": list(cfg.get("predispatch_tiers", list(VALID_PREDISPATCH_TIERS))),
    }


def autopilot_pools(*, bridge_root: Optional[str] = None, allow_live_probe: bool = True) -> Dict[str, Any]:
    """Return live multi-pool readiness: Local :11435, Web Gemini accounts, HTTP API, Warm Pool."""
    cfg = load_autopilot_config()
    b_root = _resolve_bridge_root_path(Path(bridge_root) if bridge_root else None)
    pr = _try_import_pool_router()

    llm_url = str(cfg.get("local_llm_url") or DEFAULT_AUTOPILOT_CONFIG["local_llm_url"]).strip()
    ttl_s = float(cfg.get("local_llm_health_ttl_s", 30) or 30)
    if pr is not None and hasattr(pr, "probe_local_llm_cached"):
        try:
            local_ok, local_info = pr.probe_local_llm_cached(
                llm_url=llm_url,
                ttl_s=ttl_s,
                allow_live_probe=allow_live_probe,
            )
        except Exception as exc:
            local_ok, local_info = False, {"healthy": False, "error": type(exc).__name__}
    else:
        local_ok, local_info = read_local_llm_health_cached(cfg=cfg)
        if not local_ok and allow_live_probe:
            # Pure-stdlib loopback TCP check if pool_router not yet merged
            m_port = re.match(r"^https?://(?:127\.0\.0\.1|localhost):(\d+)", llm_url, re.I)
            if m_port:
                local_ok = _tcp_connect_loopback_fast(int(m_port.group(1)), 0.15)
                local_info = dict(local_info)
                local_info["healthy"] = local_ok
                local_info["tcp_reachable"] = local_ok

    if pr is not None and hasattr(pr, "get_account_pool_status"):
        try:
            accounts_info = pr.get_account_pool_status(b_root, cfg=cfg)
        except Exception as exc:
            accounts_info = {"error": type(exc).__name__, "accounts": []}
    else:
        raw_urls = list(cfg.get("gemini_account_urls") or [])
        for idx in cfg.get("gemini_account_indices") or []:
            u = f"https://gemini.google.com/u/{idx}/app"
            if u not in raw_urls:
                raw_urls.append(u)
        if not raw_urls:
            raw_urls = ["https://gemini.google.com/app"]
        accounts_info = {
            "configured_urls": raw_urls,
            "account_count": len(raw_urls),
            "per_account_max_tabs": int(cfg.get("per_account_max_tabs", 3)),
            "per_account_max_heavy_tabs": int(cfg.get("per_account_max_heavy_tabs", 2)),
            "cooldown_s": int(cfg.get("account_rate_limit_cooldown_s", 900)),
            "slots": get_browser_slot_pool_status(
                bridge_root=b_root,
                max_slots=cfg.get("max_parallel_tabs"),
                max_heavy_slots=cfg.get("max_heavy_tabs"),
            ),
        }

    if pr is not None and hasattr(pr, "check_http_api_available"):
        try:
            api_ok, api_info = pr.check_http_api_available(cfg=cfg)
        except Exception as exc:
            api_ok, api_info = False, {"available": False, "error": type(exc).__name__}
    else:
        key_env = str(cfg.get("api_pool_key_env") or "AGY_GEMINI_API_KEY").strip() or "AGY_GEMINI_API_KEY"
        fallback_envs = cfg.get("api_pool_key_env_fallbacks") or DEFAULT_AUTOPILOT_CONFIG["api_pool_key_env_fallbacks"]
        candidate_envs: List[str] = [key_env]
        if isinstance(fallback_envs, (list, tuple)):
            for item in fallback_envs:
                env_name = str(item or "").strip()
                if env_name and env_name not in candidate_envs:
                    candidate_envs.append(env_name)
        resolved_env = next((e for e in candidate_envs if os.environ.get(e, "").strip()), "")
        has_key = bool(resolved_env)
        api_enabled = bool(cfg.get("api_pool_enabled", False))
        api_ok = api_enabled and has_key
        api_info = {
            "enabled": api_enabled,
            "available": api_ok,
            "key_env": resolved_env or key_env,
            "key_present": has_key,
            "model": str(cfg.get("api_pool_model") or "gemini-2.5-pro"),
            "base_url": str(cfg.get("api_pool_base_url") or ""),
        }

    daemon_alive, daemon_info = probe_warm_daemon(want_status=True, timeout_s=0.30)
    chrome_ready, chrome_info = probe_existing_chrome_ready(timeout_s=0.05, cfg=cfg, bridge_root=b_root)

    return {
        "ok": True,
        "version": AUTOPILOT_VERSION,
        "bridge_root": str(b_root),
        "local_llm": {
            "auto": bool(cfg.get("local_llm_auto", True)),
            "healthy": bool(local_ok),
            "url": llm_url,
            "model": str(cfg.get("local_llm_model") or DEFAULT_AUTOPILOT_CONFIG["local_llm_model"]),
            "max_chars": int(cfg.get("local_llm_max_chars", 6000)),
            "detail": local_info,
        },
        "web_gemini": {
            "browser_policy": cfg.get("browser_policy", DEFAULT_BROWSER_POLICY),
            "chrome_ready": bool(chrome_ready),
            "chrome_detail": chrome_info,
            "model_cascade_enabled": bool(cfg.get("model_cascade_enabled", True)),
            "allow_local_heavy_fallback": bool(cfg.get("allow_local_heavy_fallback", False)),
            "accounts": accounts_info,
        },
        "http_api": {
            "available": bool(api_ok),
            **{k: v for k, v in api_info.items() if k != "api_key"},
        },
        "warm_pool": daemon_info if daemon_alive else {"running": False, "socket_path": str(resolve_relay_socket_path())},
    }


def _main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="autopilot.py")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_worker = sub.add_parser("_worker")
    p_worker.add_argument("--job-id", required=True)
    p_worker.add_argument("--no-cache", action="store_true", default=False)
    args = parser.parse_args(argv)
    if args.cmd == "_worker":
        return _execute_worker_job(args.job_id, no_cache=bool(args.no_cache))
    return 1


if __name__ == "__main__":
    raise SystemExit(_main())
