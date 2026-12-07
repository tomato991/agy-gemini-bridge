#!/usr/bin/env python3
"""Pure-stdlib Multi-Pool Gemini Router for agy-gemini-bridge v3.2.0.

Routes prompts across Local LLM (:11435), Web Gemini multi-account pool, and
opt-in HTTP API without eager heavy imports (<5ms).
"""
from __future__ import annotations

import _thread
import functools as _functools
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple, Union

DEFAULT_LOCAL_LLM_URL = "http://127.0.0.1:11435/v1/chat/completions"
DEFAULT_LOCAL_LLM_MODEL = "Qwen3.5-4B-RLVR-v3.2.2-Soup-Q4_K_M"
DEFAULT_LOCAL_LLM_MAX_CHARS, DEFAULT_LOCAL_SHORT_QA_MAX_CHARS, DEFAULT_LOCAL_HEALTH_TTL_S = 6000, 2500, 30.0
DEFAULT_GEMINI_URL = "https://gemini.google.com/app"
DEFAULT_INLINE_PAYLOAD_MAX_BYTES, DEFAULT_REINGEST_MAX_CHARS = 49152, 6000
DEFAULT_ACCOUNT_COOLDOWN_S, DEFAULT_AUTH_QUARANTINE_S, DEFAULT_UPLOAD_DEGRADED_S, DEFAULT_TIMEOUT_COOLDOWN_S, DEFAULT_LEASE_TTL_S = 900, 3600, 300, 180, 1800.0
DEFAULT_API_KEY_ENV_FALLBACKS: Tuple[str, ...] = ("AGY_GEMINI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY")
DEFAULT_RESPONSE_CACHE_TTL_S, DEFAULT_RESPONSE_CACHE_MAX_ENTRIES, DEFAULT_HTTP_API_BILLING_COOLDOWN_SECONDS = 900.0, 64, 21600.0
LOCAL_FAST_TASK_TYPES = ("everyday", "summarize", "translate", "commit-msg", "boilerplate", "read-digest", "wish-compress")

_EXPLICIT_LOCAL_MODELS = frozenset({"local", "local-llm", "qwen3.5-4b"})
_HEAVY_TASK_TYPES, _EXECUTION_TASK_TYPES = frozenset({"architecture", "blind-audit"}), frozenset({"content-draft", "design-canvas", "data-analysis"})
_CASCADE_WEB_MODELS: Tuple[Tuple[str, str], ...] = (("4 Neon", "XHigh"), ("4 Carbon", "High"), ("4 Hydrogen", "High"), ("Pro", "High"), ("Thinking", "High"), ("Fast", "Low"))
_SENSITIVE_QUERY_KEYS = frozenset({"key", "api_key", "apikey", "token", "access_token", "secret", "password", "auth", "x-goog-api-key"})
_BILLING_EXHAUSTED_TOKENS = ("prepayment credits", "credits are depleted", "credit is depleted", "insufficient credit", "billing disabled", "billing account", "payment required")
_SAFE_CACHE_KEY_RE = re.compile(r"^[a-f0-9]{16,128}$")
_URL_USERINFO_RE = re.compile(r"(https?://)[^\s/@]+@", re.IGNORECASE)
_URL_SECRET_QP_RE = re.compile(r"([?&](?:api_?key|key|token|access_token|secret|password|auth|x-goog-api-key)=)[^&\s\"']+", re.IGNORECASE)
_ERROR_TEXT_PREFIXES = ("Error:", "ERROR:", "BridgeError:", "RuntimeError:", "WebRelayError:", "HTTP API error ", "HTTP API request failed")
_EXPLICIT_WEB_CHANNELS = frozenset({"browser-harness", "cdp", "ego-browser", "bundle"})
_OUTCOME_COOLDOWN_FIELD = {"auth_missing": ("auth_quarantine_until_ts", float(DEFAULT_AUTH_QUARANTINE_S)), "upload_stall": ("upload_degraded_until_ts", float(DEFAULT_UPLOAD_DEGRADED_S))}

_JSON_STAT_CACHE_LOCK = _thread.allocate_lock()
_JSON_STAT_CACHE: Dict[str, Tuple[Tuple[int, int, int], Dict[str, Any]]] = {}

def _bu():
    import _bridge_util
    return _bridge_util

def __getattr__(name: str) -> Any:
    if name == "_loopback_opener":
        return _bu()._loopback_opener
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

@dataclass
class RouteTarget:
    """Single executable target in a multi-pool route plan."""
    pool: str
    channel: str
    model: str
    thinking: str
    account_url: Optional[str]
    account_index: Optional[int]
    timeout_s: int
    inline_max_bytes: int

@dataclass
class ExecutionPlan:
    """Primary route target plus ordered fallbacks and payload policy."""
    primary: RouteTarget
    fallbacks: Tuple[RouteTarget, ...]
    attachment_mode: str
    reingest_max_chars: int
    reason: str

class HttpApiBillingError(RuntimeError):
    """Raised when the HTTP API pool rejects a call due to depleted credits / HTTP 402."""

def _csv_or_seq(raw: Any) -> List[str]:
    if isinstance(raw, str):
        return [p.strip() for p in raw.split(",") if p.strip()]
    return [str(p).strip() for p in raw if str(p).strip()] if isinstance(raw, (list, tuple)) else []

def _unlink_quiet(path_str: Union[str, Path]) -> None:
    try:
        os.unlink(str(path_str))
    except OSError:
        pass

def _read_json_dict(path_str: Union[str, Path]) -> Optional[Dict[str, Any]]:
    try:
        with open(str(path_str), "r", encoding="utf-8") as fh:
            raw = fh.read()
        data = json.loads(raw) if raw.strip() else None
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, TypeError):
        return None

def _invalidate_stat_cache(path_str: Union[str, Path]) -> None:
    with _JSON_STAT_CACHE_LOCK:
        _JSON_STAT_CACHE.pop(str(path_str), None)

def _read_json_stat_cached(path_str: Union[str, Path]) -> Optional[Dict[str, Any]]:
    """Stat-cached read-only JSON dict loader keyed by (st_ino, st_mtime_ns, st_size)."""
    key = str(path_str)
    try:
        st = os.stat(key)
        sig = (st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        _invalidate_stat_cache(key)
        return None
    if sig[2] == 0:
        _invalidate_stat_cache(key)
        return None
    with _JSON_STAT_CACHE_LOCK:
        hit = _JSON_STAT_CACHE.get(key)
        if hit is not None and hit[0] == sig:
            return hit[1]
    data = _read_json_dict(key)
    with _JSON_STAT_CACHE_LOCK:
        if data is None:
            _JSON_STAT_CACHE.pop(key, None)
        else:
            if len(_JSON_STAT_CACHE) > 256:
                _JSON_STAT_CACHE.clear()
            _JSON_STAT_CACHE[key] = (sig, data)
    return data

def _with_file_lock(lock_path: str, fn: Callable[[], Any]) -> Any:
    bu = _bu()
    try:
        lock_fh = open(lock_path, "a+", encoding="utf-8")
    except FileNotFoundError:
        os.makedirs(os.path.dirname(lock_path) or ".", exist_ok=True)
        lock_fh = open(lock_path, "a+", encoding="utf-8")
    with lock_fh:
        bu.flock_exclusive(lock_fh.fileno())
        try:
            return fn()
        finally:
            bu.flock_unlock(lock_fh.fileno())

def _resolve_cache_file(env_key: str, filename: str, *, base_dir: Optional[Union[str, Path]] = None, cfg_path: str = "") -> str:
    env_override = os.environ.get(env_key, "").strip()
    if env_override:
        return env_override
    if cfg_path:
        return os.path.expanduser(cfg_path)
    return os.path.join(str(base_dir) if base_dir is not None else os.path.join(os.path.expanduser("~"), ".cache", "agy-gemini-bridge"), filename)

def _derive_models_url(llm_url: str) -> str:
    stripped = (llm_url or DEFAULT_LOCAL_LLM_URL).strip().rstrip("/")
    if stripped.endswith("/v1/chat/completions"):
        return stripped[: -len("/v1/chat/completions")] + "/v1/models"
    return stripped + ("/models" if stripped.endswith("/v1") else "/v1/models")

def _health_record(norm_url: str, *, healthy: bool, reason: str, ttl_val: float, models: List[str]) -> Dict[str, Any]:
    ts = time.time()
    return {"healthy": healthy, "llm_url": norm_url, "models_url": _derive_models_url(norm_url), "checked_at": ts, "expires_at": ts + ttl_val, "ttl_s": ttl_val, "reason": reason, "models": models}

def probe_local_llm_with_fallbacks(
    primary_url: str = DEFAULT_LOCAL_LLM_URL, *, fallback_urls: Optional[Sequence[str]] = None,
    api_key_env: Optional[str] = None, api_key: Optional[str] = None, ttl_s: float = DEFAULT_LOCAL_HEALTH_TTL_S,
    allow_live_probe: bool = True, probe_timeout_s: float = 0.5, cache_dir: Optional[Union[str, Path]] = None,
) -> Tuple[bool, Dict[str, Any]]:
    """Probe primary local OpenAI-compatible endpoint, then fallback URLs in order."""
    candidates = list(dict.fromkeys(u for u in (str(r or "").strip().rstrip("/") for r in [primary_url, *(fallback_urls or ())]) if u)) or [DEFAULT_LOCAL_LLM_URL]
    last_info: Dict[str, Any] = {"healthy": False, "llm_url": candidates[0], "reason": "unreachable"}
    attempts: List[Dict[str, Any]] = []
    for idx, cand in enumerate(candidates):
        ok, info = probe_local_llm_cached(cand, ttl_s=ttl_s, allow_live_probe=allow_live_probe, probe_timeout_s=probe_timeout_s, cache_dir=cache_dir, api_key_env=api_key_env, api_key=api_key)
        attempts.append({"llm_url": cand, "healthy": ok, "reason": info.get("reason")})
        last_info = dict(info)
        if ok:
            return True, {**last_info, "fallback_index": idx, "attempts": attempts}
    last_info["attempts"] = attempts
    return False, last_info

def _write_health_record(cache_path: str, record: Dict[str, Any], probe_started_at: Optional[float] = None) -> Optional[Dict[str, Any]]:
    def _commit() -> Optional[Dict[str, Any]]:
        if probe_started_at is not None:
            disk_raw = _read_json_dict(cache_path)
            if disk_raw is not None:
                try:
                    if float(disk_raw.get("checked_at", 0.0) or 0.0) > probe_started_at:
                        return disk_raw
                except (TypeError, ValueError):
                    pass
        _bu()._atomic_write_json(cache_path, record, sort_keys=True, ensure_ascii=True)
        _invalidate_stat_cache(cache_path)
        return None
    try:
        return _with_file_lock(os.path.join(os.path.dirname(cache_path) or ".", ".local_llm_health.lock"), _commit)
    except OSError:
        return None

def probe_local_llm_cached(
    llm_url: str = DEFAULT_LOCAL_LLM_URL, *, ttl_s: float = DEFAULT_LOCAL_HEALTH_TTL_S,
    allow_live_probe: bool = True, probe_timeout_s: float = 0.5, cache_dir: Optional[Union[str, Path]] = None,
    api_key_env: Optional[str] = None, api_key: Optional[str] = None,
) -> Tuple[bool, Dict[str, Any]]:
    """Return local LLM health using TTL cache first, probing /v1/models only if stale."""
    cache_path = _resolve_cache_file("AGY_BRIDGE_LOCAL_HEALTH_CACHE", "local_llm_health.json", base_dir=cache_dir)
    now, norm_url, ttl_val = time.time(), (llm_url or DEFAULT_LOCAL_LLM_URL).strip().rstrip("/"), max(0.0, float(ttl_s))
    raw = _read_json_stat_cached(cache_path)
    if raw is not None:
        try:
            age_s, exp = now - float(raw.get("checked_at", 0.0)), raw.get("expires_at")
            if str(raw.get("llm_url", "")).strip().rstrip("/") == norm_url and 0.0 <= age_s <= ttl_val and (exp is None or now <= float(exp)):
                return bool(raw.get("healthy", False)), {**raw, "cached": True, "age_s": round(age_s, 4), "cache_path": cache_path}
        except (TypeError, ValueError):
            pass
    if not allow_live_probe:
        return False, {"healthy": False, "cached": False, "llm_url": norm_url, "reason": "cache_stale_live_probe_disabled", "cache_path": cache_path}

    import urllib.error
    import urllib.request

    healthy, reason, models, probe_started_at = False, "unreachable", [], time.time()
    req = urllib.request.Request(_derive_models_url(norm_url), headers=_bu().build_local_llm_headers(api_key_env, api_key=api_key, content_type_json=False), method="GET")
    try:
        opener = globals().get("_loopback_opener") or _bu()._loopback_opener
        with opener().open(req, timeout=float(probe_timeout_s)) as resp:
            status = getattr(resp, "status", 200)
            healthy, reason = 200 <= int(status) < 300, ("ok" if 200 <= int(status) < 300 else f"http_{status}")
            body = resp.read().decode("utf-8", errors="replace")
            if body.strip():
                try:
                    parsed = json.loads(body)
                    if isinstance(parsed, dict) and isinstance(parsed.get("data"), list):
                        models = [str(it.get("id")) for it in parsed["data"] if isinstance(it, dict) and it.get("id")]
                except ValueError:
                    pass
    except urllib.error.HTTPError as exc:
        reason = f"http_{exc.code}"
    except Exception as exc:
        reason = f"probe_error:{type(exc).__name__}"

    record = _health_record(norm_url, healthy=healthy, reason=reason, ttl_val=ttl_val, models=models)
    fresher_disk = _write_health_record(cache_path, record, probe_started_at=probe_started_at)
    if isinstance(fresher_disk, dict) and str(fresher_disk.get("llm_url", "")).strip().rstrip("/") in (norm_url, ""):
        f_checked = float(fresher_disk.get("checked_at", 0.0) or 0.0)
        return bool(fresher_disk.get("healthy", False)), {**fresher_disk, "cached": True, "age_s": round(max(0.0, time.time() - f_checked), 4), "cache_path": cache_path}
    return healthy, {**record, "cached": False, "age_s": 0.0, "cache_path": cache_path}

def mark_local_llm_unhealthy(llm_url: str = DEFAULT_LOCAL_LLM_URL, *, reason: str = "error", ttl_s: float = DEFAULT_LOCAL_HEALTH_TTL_S, cache_dir: Optional[Union[str, Path]] = None) -> None:
    """Persist an immediate unhealthy marker for local LLM until ttl_s expires."""
    cache_path = _resolve_cache_file("AGY_BRIDGE_LOCAL_HEALTH_CACHE", "local_llm_health.json", base_dir=cache_dir)
    _write_health_record(cache_path, _health_record((llm_url or DEFAULT_LOCAL_LLM_URL).strip().rstrip("/"), healthy=False, reason=str(reason or "error"), ttl_val=max(0.0, float(ttl_s)), models=[]))

def is_local_llm_eligible(
    prompt: str, *, task_type: str = "research", files: Optional[Sequence[str]] = None,
    diff: bool = False, has_attachments: bool = False, total_attachment_bytes: int = 0,
    explicit_model: Optional[str] = None, cfg: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str]:
    """Determine whether a request is eligible for the local :11435 LLM pool."""
    config, prompt_text = cfg or {}, prompt or ""
    explicit_norm = (explicit_model or "").strip().lower()
    cfg_local = str(config.get("local_llm_model", DEFAULT_LOCAL_LLM_MODEL) or "").strip().lower()
    is_explicit_local = bool(explicit_norm and (explicit_norm in _EXPLICIT_LOCAL_MODELS or (cfg_local and explicit_norm == cfg_local)))
    if explicit_norm and not is_explicit_local:
        return False, f"explicit_non_local_model:{explicit_model}"
    if files:
        return False, "has_files"
    if diff:
        return False, "has_diff"
    if has_attachments or int(total_attachment_bytes or 0) > 0:
        return False, "has_attachments"
    max_chars = int(config.get("local_llm_max_chars", DEFAULT_LOCAL_LLM_MAX_CHARS))
    if len(prompt_text) > max_chars:
        return False, f"prompt_too_long:{len(prompt_text)}>{max_chars}"
    if not bool(config.get("local_llm_auto", True)) and not is_explicit_local:
        return False, "local_llm_auto_disabled"
    task_norm = (task_type or "research").strip().lower()
    if task_norm in _HEAVY_TASK_TYPES and not is_explicit_local:
        return False, f"heavy_task_rejected:{task_norm}"
    if is_explicit_local:
        return True, "explicit_local_model"
    if task_norm in LOCAL_FAST_TASK_TYPES:
        return True, f"local_fast_task:{task_norm}"
    short_qa_max = int(config.get("local_llm_short_qa_max_chars", DEFAULT_LOCAL_SHORT_QA_MAX_CHARS))
    if task_norm == "research":
        return (True, "short_research_qa") if len(prompt_text) <= short_qa_max else (False, f"research_exceeds_short_qa:{len(prompt_text)}>{short_qa_max}")
    return False, f"task_type_not_local:{task_norm}"

def resolve_account_urls(cfg: Optional[Dict[str, Any]] = None) -> List[Tuple[Optional[int], str]]:
    """Resolve ordered deduplicated (account_index, url) pairs from config."""
    config, results, seen, extract_idx = cfg or {}, [], set(), None
    for raw in _csv_or_seq(config.get("gemini_account_urls")):
        url = raw.rstrip("/")
        if url and url not in seen:
            seen.add(url)
            extract_idx = extract_idx or _bu()._extract_account_index
            results.append((extract_idx(url), url))
    for raw_idx in _csv_or_seq(config.get("gemini_account_indices")):
        try:
            idx = int(raw_idx)
        except (TypeError, ValueError):
            continue
        if idx >= 0:
            url = f"https://gemini.google.com/u/{idx}/app"
            if url not in seen:
                seen.add(url)
                results.append((idx, url))
    return results or [(None, DEFAULT_GEMINI_URL)]

def _default_account_entry(account_index: Optional[int], account_url: str) -> Dict[str, Any]:
    return {
        "account_index": account_index, "account_url": account_url, "active_leases": 0, "active_heavy_leases": 0,
        "total_leases": 0, "total_successes": 0, "total_errors": 0, "consecutive_errors": 0,
        "cooldown_until_ts": 0.0, "auth_quarantine_until_ts": 0.0, "upload_degraded_until_ts": 0.0,
        "last_outcome": "none", "last_outcome_ts": 0.0, "leases": {}, "model_cooldowns": {},
    }

def _recompute_lease_counts(entry: Dict[str, Any]) -> Tuple[int, int]:
    leases = entry.get("leases")
    active = len(leases) if isinstance(leases, dict) else max(0, int(entry.get("active_leases", 0)))
    heavy = sum(1 for v in leases.values() if isinstance(v, dict) and v.get("heavy")) if isinstance(leases, dict) else max(0, int(entry.get("active_heavy_leases", 0)))
    entry["active_leases"], entry["active_heavy_leases"] = active, heavy
    return active, heavy

def _is_expired_ts(raw_ts: Any, cutoff: float) -> bool:
    try:
        return float(raw_ts or 0.0) <= cutoff
    except (TypeError, ValueError):
        return True

def _reap_account_entry(entry: Dict[str, Any], now: float, lease_ttl_s: float = DEFAULT_LEASE_TTL_S) -> bool:
    """Reap dead-PID/expired leases and expired model_cooldowns; return True if mutated."""
    dirty, leases, pid_alive = False, entry.get("leases"), _bu()._pid_alive
    if isinstance(leases, dict):
        prev = (entry.get("active_leases"), entry.get("active_heavy_leases"))
        dead = [lid for lid, info in leases.items() if not isinstance(info, dict) or _is_expired_ts(info.get("ts"), now - lease_ttl_s) or (isinstance(info.get("pid"), int) and info["pid"] > 0 and not pid_alive(info["pid"]))]
        for lid in dead:
            leases.pop(lid, None)
        counts_changed = _recompute_lease_counts(entry) != prev
        dirty = bool(dead) or counts_changed
    else:
        entry["leases"] = {}
        if int(entry.get("active_leases", 0)) or int(entry.get("active_heavy_leases", 0)):
            entry["active_leases"] = entry["active_heavy_leases"] = 0
            dirty = True
    mc = entry.get("model_cooldowns")
    if isinstance(mc, dict):
        expired = [k for k, v in mc.items() if _is_expired_ts(v, now)]
        for k in expired:
            mc.pop(k, None)
        dirty = dirty or bool(expired)
    elif mc is not None:
        entry["model_cooldowns"] = {}
        dirty = True
    return dirty

def _with_account_state_lock(bridge_root: Union[str, Path], fn: Any, *, fsync: bool = True) -> Any:
    state_dir = os.path.join(str(bridge_root), "00_STATE")
    state_path = os.path.join(state_dir, "account_pool_state.json")

    def _run() -> Any:
        raw = _read_json_dict(state_path)
        state = raw if (raw is not None and isinstance(raw.get("accounts"), dict)) else {"version": 1, "updated_at": 0.0, "accounts": {}}
        result, dirty = fn(state)
        if dirty:
            state["updated_at"] = time.time()
            # SAFETY: Ephemeral PID-keyed leases skip fsync for 22x faster acquire/release; dead PIDs are reaped.
            _bu()._atomic_write_json(state_path, state, indent=(2 if fsync else None), sort_keys=fsync, ensure_ascii=True, fsync=fsync)
            _invalidate_stat_cache(state_path)
        return result

    return _with_file_lock(os.path.join(state_dir, ".account_pool.lock"), _run)

def _synthetic_lease(candidates: List[Tuple[Optional[int], str]], excluded: Set[str], prefix: str) -> Optional[Dict[str, Any]]:
    return next(({"account_index": idx, "account_url": url, "lease_id": f"{prefix}_{os.urandom(4).hex()}"} for idx, url in candidates if url not in excluded), None)

def _account_blocked(entry: Dict[str, Any], now: float, model_norm: str) -> bool:
    if float(entry.get("auth_quarantine_until_ts", 0.0)) > now or float(entry.get("cooldown_until_ts", 0.0)) > now:
        return True
    mc = entry.get("model_cooldowns")
    return bool(model_norm and isinstance(mc, dict) and float(mc.get(model_norm, 0.0) or 0.0) > now)

def acquire_web_account_lease(
    bridge_root: Optional[Union[str, Path]], *, is_heavy: bool = False, has_attachments: bool = False,
    model: Optional[str] = None, cfg: Optional[Dict[str, Any]] = None, exclude_urls: Iterable[str] = (),
) -> Optional[Dict[str, Any]]:
    """Acquire least-loaded healthy Web Gemini account lease under flock."""
    config, candidates = cfg or {}, resolve_account_urls(cfg)
    excluded = {str(u).strip().rstrip("/") for u in (exclude_urls or ()) if str(u).strip()}
    if bridge_root is None:
        return _synthetic_lease(candidates, excluded, "ephemeral")
    max_tabs, max_heavy = int(config.get("per_account_max_tabs", 3)), int(config.get("per_account_max_heavy_tabs", 2))
    lease_ttl_s, model_norm = max(1.0, float(config.get("account_lease_ttl_s", DEFAULT_LEASE_TTL_S))), (model or "").strip().lower()

    def _mutate(state: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], bool]:
        now, accounts = time.time(), state.setdefault("accounts", {})
        reaped_dirty = any(_reap_account_entry(e, now, lease_ttl_s=lease_ttl_s) for e in accounts.values() if isinstance(e, dict))
        clean, degraded = [], []
        for order_idx, (idx, url) in enumerate(candidates):
            if url in excluded:
                continue
            entry = accounts.get(url)
            if not isinstance(entry, dict):
                entry = accounts[url] = _default_account_entry(idx, url)
            if _account_blocked(entry, now, model_norm):
                continue
            active, active_heavy = int(entry.get("active_leases", 0)), int(entry.get("active_heavy_leases", 0))
            sort_key = (1 if (active >= max_tabs or (is_heavy and active_heavy >= max_heavy)) else 0, active, active_heavy, int(entry.get("total_leases", 0)), order_idx)
            (degraded if (has_attachments and float(entry.get("upload_degraded_until_ts", 0.0)) > now) else clean).append((sort_key, idx, url))

        pool = clean or degraded
        if not pool:
            return None, reaped_dirty
        _, chosen_idx, chosen_url = min(pool, key=lambda item: item[0])
        chosen = accounts.setdefault(chosen_url, _default_account_entry(chosen_idx, chosen_url))
        chosen["account_index"], chosen["account_url"] = chosen_idx, chosen_url
        lease_id = f"lease_{int(now * 1000)}_{os.urandom(4).hex()}"
        leases = chosen["leases"] if isinstance(chosen.get("leases"), dict) else {}
        chosen["leases"] = leases
        leases[lease_id] = {"pid": os.getpid(), "ts": now, "heavy": bool(is_heavy)}
        _recompute_lease_counts(chosen)
        chosen["total_leases"] = int(chosen.get("total_leases", 0)) + 1
        return {"account_index": chosen_idx, "account_url": chosen_url, "lease_id": lease_id}, True

    try:
        return _with_account_state_lock(bridge_root, _mutate, fsync=False)
    except OSError:
        return _synthetic_lease(candidates, excluded, "fallback")

def release_web_account_lease(bridge_root: Optional[Union[str, Path]], account_url: str, *, is_heavy: bool = False, lease_id: Optional[str] = None) -> None:
    """Release an active Web Gemini account lease under flock."""
    if bridge_root is None or not account_url:
        return
    lid = str(lease_id).strip() if lease_id is not None else ""
    if lease_id is not None and (not lid or lid.startswith(("fallback_", "ephemeral_"))):
        return
    norm_url = account_url.strip().rstrip("/")

    def _mutate(state: Dict[str, Any]) -> Tuple[None, bool]:
        accounts = state.get("accounts")
        entry = accounts.get(norm_url) if isinstance(accounts, dict) else None
        if not isinstance(entry, dict):
            return None, False
        leases = entry.get("leases")
        if lease_id is not None:
            if not isinstance(leases, dict) or lid not in leases:
                return None, False
            leases.pop(lid, None)
            _recompute_lease_counts(entry)
            return None, True
        if isinstance(leases, dict) and leases:
            matching = [(float(info.get("ts", 0.0)), k) for k, info in leases.items() if isinstance(info, dict) and bool(info.get("heavy", False)) == bool(is_heavy)] or [(float(info.get("ts", 0.0)) if isinstance(info, dict) else 0.0, k) for k, info in leases.items()]
            leases.pop(min(matching, key=lambda item: item[0])[1], None)
            _recompute_lease_counts(entry)
            return None, True
        entry["active_leases"] = max(0, int(entry.get("active_leases", 0)) - 1)
        if is_heavy:
            entry["active_heavy_leases"] = max(0, int(entry.get("active_heavy_leases", 0)) - 1)
        return None, True

    try:
        _with_account_state_lock(bridge_root, _mutate, fsync=False)
    except OSError:
        pass

def record_account_outcome(
    bridge_root: Optional[Union[str, Path]], account_url: str, *, outcome: str = "ok",
    model: Optional[str] = None, cooldown_s: Optional[float] = None, cfg: Optional[Dict[str, Any]] = None, leased: Optional[bool] = None,
) -> Dict[str, Any]:
    """Record account execution outcome and apply durable cooldown/quarantine transitions."""
    config, norm_url = cfg or {}, (account_url or DEFAULT_GEMINI_URL).strip().rstrip("/")
    idx, now, outcome_norm, model_norm = _bu()._extract_account_index(norm_url), time.time(), (outcome or "ok").strip().lower(), (model or "").strip().lower()

    def _apply(entry: Dict[str, Any]) -> Dict[str, Any]:
        if leased is False or (leased is None and int(entry.get("active_leases", 0) or 0) == 0 and not entry.get("leases")):
            entry["total_leases"] = int(entry.get("total_leases", 0)) + 1
        if outcome_norm == "ok":
            entry["consecutive_errors"] = 0
            entry["cooldown_until_ts"] = entry["auth_quarantine_until_ts"] = entry["upload_degraded_until_ts"] = 0.0
            entry["total_successes"] = int(entry.get("total_successes", 0)) + 1
            if model_norm and isinstance(entry.get("model_cooldowns"), dict):
                entry["model_cooldowns"].pop(model_norm, None)
            elif not model_norm:
                entry["model_cooldowns"] = {}
        else:
            errs = int(entry.get("consecutive_errors", 0)) + 1
            entry["consecutive_errors"], entry["total_errors"] = errs, int(entry.get("total_errors", 0)) + 1
            if outcome_norm == "rate_limit":
                cd = float(cooldown_s if cooldown_s is not None else config.get("account_rate_limit_cooldown_s", DEFAULT_ACCOUNT_COOLDOWN_S))
                if model_norm:
                    mc = entry["model_cooldowns"] if isinstance(entry.get("model_cooldowns"), dict) else {}
                    entry["model_cooldowns"] = mc
                    mc[model_norm] = max(float(mc.get(model_norm, 0.0) or 0.0), now + cd)
                else:
                    entry["cooldown_until_ts"] = max(float(entry.get("cooldown_until_ts", 0.0)), now + cd)
            elif outcome_norm in _OUTCOME_COOLDOWN_FIELD:
                field, default_dur = _OUTCOME_COOLDOWN_FIELD[outcome_norm]
                entry[field] = max(float(entry.get(field, 0.0)), now + float(cooldown_s if cooldown_s is not None else default_dur))
            elif outcome_norm == "timeout" and errs >= 2:
                entry["cooldown_until_ts"] = max(float(entry.get("cooldown_until_ts", 0.0)), now + float(cooldown_s if cooldown_s is not None else DEFAULT_TIMEOUT_COOLDOWN_S))
        entry["last_outcome"], entry["last_outcome_ts"] = outcome_norm, now
        return dict(entry)

    if bridge_root is None:
        return _apply(_default_account_entry(idx, norm_url))
    try:
        return _with_account_state_lock(bridge_root, lambda s: (_apply(s.setdefault("accounts", {}).setdefault(norm_url, _default_account_entry(idx, norm_url))), True), fsync=True)
    except OSError:
        return _apply(_default_account_entry(idx, norm_url))

def get_account_pool_status(bridge_root: Optional[Union[str, Path]], *, cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Return non-mutating snapshot of all configured Web Gemini account slots."""
    config, candidates, now = cfg or {}, resolve_account_urls(cfg), time.time()
    lease_ttl_s = max(1.0, float(config.get("account_lease_ttl_s", DEFAULT_LEASE_TTL_S)))
    disk = _read_json_stat_cached(os.path.join(str(bridge_root), "00_STATE", "account_pool_state.json")) if bridge_root is not None else None
    raw_accounts = disk.get("accounts", {}) if (isinstance(disk, dict) and isinstance(disk.get("accounts"), dict)) else {}

    rows, healthy_count, total_active, total_heavy = [], 0, 0, 0
    for idx, url in candidates:
        saved = raw_accounts.get(url)
        entry = dict(saved) if isinstance(saved, dict) else _default_account_entry(idx, url)
        if isinstance(entry.get("leases"), dict) and entry["leases"]:
            entry["leases"] = dict(entry["leases"])
        if isinstance(entry.get("model_cooldowns"), dict) and entry["model_cooldowns"]:
            entry["model_cooldowns"] = dict(entry["model_cooldowns"])
        if entry.get("leases") or entry.get("model_cooldowns") or not isinstance(entry.get("leases"), dict):
            _reap_account_entry(entry, now, lease_ttl_s=lease_ttl_s)
        cd_rem, auth_rem, up_rem = max(0.0, float(entry.get("cooldown_until_ts", 0.0)) - now), max(0.0, float(entry.get("auth_quarantine_until_ts", 0.0)) - now), max(0.0, float(entry.get("upload_degraded_until_ts", 0.0)) - now)
        status = "auth_quarantined" if auth_rem > 0 else ("cooldown" if cd_rem > 0 else ("upload_degraded" if up_rem > 0 else "healthy"))
        healthy_count += int(status in ("healthy", "upload_degraded"))
        total_active += int(entry.get("active_leases", 0))
        total_heavy += int(entry.get("active_heavy_leases", 0))
        entry.update({"status": status, "cooldown_remaining_s": round(cd_rem, 1), "auth_quarantine_remaining_s": round(auth_rem, 1), "upload_degraded_remaining_s": round(up_rem, 1), "total_leases": int(entry.get("total_leases", 0)), "total_successes": int(entry.get("total_successes", 0)), "total_errors": int(entry.get("total_errors", 0))})
        rows.append(entry)
    return {"total_accounts": len(rows), "healthy_accounts": healthy_count, "active_leases": total_active, "active_heavy_leases": total_heavy, "accounts": rows}

@_functools.lru_cache(maxsize=64)
def _scrub_url_credentials(url: str) -> str:
    """Strip URL userinfo (://user:pass@) and sensitive query params (?key=..., token=...)."""
    raw = (url or "").strip()
    if not raw:
        return ""
    import urllib.parse
    try:
        parts = urllib.parse.urlsplit(raw)
        if parts.scheme and parts.netloc:
            host = f"[{parts.hostname}]" if (parts.hostname and ":" in parts.hostname and not parts.hostname.startswith("[")) else (parts.hostname or "")
            netloc = f"{host}:{parts.port}" if parts.port is not None else host
            kept_q = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True) if k.strip().lower() not in _SENSITIVE_QUERY_KEYS]
            return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, urllib.parse.urlencode(kept_q), parts.fragment))
    except Exception:
        pass
    return _URL_SECRET_QP_RE.sub("", _URL_USERINFO_RE.sub(r"\1", raw)).rstrip("?&")

def is_http_api_billing_error(status_code: Optional[int], detail: str = "") -> bool:
    """Return True when an HTTP API error indicates depleted prepayment/billing (e.g. HTTP 402)."""
    try:
        if status_code is not None and int(status_code) == 402:
            return True
    except (TypeError, ValueError):
        pass
    low = str(detail or "").lower()
    return bool(low) and ("http api error 402" in low or '"code": 402' in low or '"code":402' in low or any(t in low for t in _BILLING_EXHAUSTED_TOKENS))

def _api_key_fingerprint(api_key: str) -> str:
    secret = (api_key or "").strip()
    if not secret:
        return ""
    import hashlib
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()[:12]

def _billing_state_path(cfg: Optional[Dict[str, Any]] = None) -> str:
    return _resolve_cache_file("AGY_BRIDGE_HTTP_API_STATE", "http_api_billing_state.json", cfg_path=str((cfg or {}).get("api_pool_billing_state_path") or "").strip())

def get_http_api_billing_cooldown(cfg: Optional[Dict[str, Any]] = None, *, api_key: str = "", now_ts: Optional[float] = None) -> Tuple[bool, float, float]:
    """Return (active, remaining_s, until_ts). Auto-clears on expiry or API key rotation."""
    data = _read_json_stat_cached(_billing_state_path(cfg))
    if data is None:
        return False, 0.0, 0.0
    try:
        until_ts = float(data.get("cooldown_until_ts") or 0.0)
    except (TypeError, ValueError):
        return False, 0.0, 0.0
    now = time.time() if now_ts is None else float(now_ts)
    if until_ts <= now:
        return False, 0.0, 0.0
    stored_fp, cur_fp = str(data.get("key_fingerprint") or ""), _api_key_fingerprint(api_key)
    if stored_fp and cur_fp and stored_fp != cur_fp:
        clear_http_api_billing_cooldown(cfg)
        return False, 0.0, 0.0
    return True, max(0.0, until_ts - now), until_ts

def trip_http_api_billing_cooldown(cfg: Optional[Dict[str, Any]] = None, *, api_key: str = "", detail: str = "", status_code: int = 402) -> float:
    """Persist a billing cooldown for the current API key fingerprint (never stores raw key)."""
    raw_cd = os.environ.get("AGY_BRIDGE_API_BILLING_COOLDOWN_S", "").strip() or (cfg or {}).get("api_pool_billing_cooldown_seconds")
    try:
        cooldown_s = DEFAULT_HTTP_API_BILLING_COOLDOWN_SECONDS if (raw_cd is None or raw_cd == "") else max(0.0, float(raw_cd))
    except (TypeError, ValueError):
        cooldown_s = DEFAULT_HTTP_API_BILLING_COOLDOWN_SECONDS
    if cooldown_s <= 0.0:
        return 0.0
    now, path = time.time(), _billing_state_path(cfg)
    until_ts = now + cooldown_s
    try:
        _bu()._atomic_write_json(path, {"status_code": int(status_code), "tripped_at_ts": round(now, 3), "cooldown_until_ts": round(until_ts, 3), "cooldown_seconds": round(cooldown_s, 1), "key_fingerprint": _api_key_fingerprint(api_key), "reason": _redact_error_text(str(detail or ""), api_key)[:240]}, sort_keys=True, ensure_ascii=True)
        _invalidate_stat_cache(path)
    except Exception:
        pass
    return until_ts

def clear_http_api_billing_cooldown(cfg: Optional[Dict[str, Any]] = None) -> None:
    """Remove any persisted HTTP API billing cooldown file."""
    path = _billing_state_path(cfg)
    _unlink_quiet(path)
    _invalidate_stat_cache(path)

def check_http_api_available(cfg: Optional[Dict[str, Any]] = None) -> Tuple[bool, Dict[str, Any]]:
    """Return True only when api_pool_enabled is truthy and a configured key env var is non-empty."""
    config = cfg or {}
    enabled = bool(config.get("api_pool_enabled", False))
    primary_env = str(config.get("api_pool_key_env", "AGY_GEMINI_API_KEY") or "AGY_GEMINI_API_KEY").strip()
    env_candidates = list(dict.fromkeys(e for e in [primary_env, *(_csv_or_seq(config.get("api_pool_key_env_fallbacks")) or list(DEFAULT_API_KEY_ENV_FALLBACKS))] if e))
    resolved_env, resolved_val = next(((e, os.environ.get(e, "").strip()) for e in env_candidates if os.environ.get(e, "").strip()), (primary_env, ""))
    key_present = bool(resolved_val)
    model = str(config.get("api_pool_model", "gemini-2.5-pro") or "gemini-2.5-pro").strip()
    raw_base_url = str(config.get("api_pool_base_url", "") or "").strip() or ("https://generativelanguage.googleapis.com/v1beta" if model.lower().startswith("gemini") else "")
    billing_active, billing_rem_s, billing_until_ts = get_http_api_billing_cooldown(config, api_key=resolved_val) if (enabled and key_present) else (False, 0.0, 0.0)
    available = enabled and key_present and not billing_active
    reason = "ready" if available else ("api_pool_disabled" if not enabled else (f"missing_env:{','.join(env_candidates)}" if not key_present else f"billing_cooldown_402:{int(round(billing_rem_s))}s"))
    return available, {
        "available": available, "enabled": enabled, "key_env": resolved_env, "checked_envs": env_candidates,
        "key_present": key_present, "base_url": _scrub_url_credentials(raw_base_url), "model": model, "reason": reason,
        "billing_cooldown_remaining_s": round(billing_rem_s, 1) if billing_active else 0.0,
        "billing_cooldown_until_ts": round(billing_until_ts, 3) if billing_active else 0.0,
    }

def _redact_error_text(text: str, secret: str) -> str:
    """Redact API secret, URL userinfo, and sensitive query parameters from error text."""
    if not text:
        return text
    redacted = text
    if secret:
        import urllib.parse
        redacted = redacted.replace(secret, "[REDACTED]")
        quoted = urllib.parse.quote(secret, safe="")
        if quoted and quoted != secret:
            redacted = redacted.replace(quoted, "[REDACTED]")
    return _URL_SECRET_QP_RE.sub(r"\1[REDACTED]", _URL_USERINFO_RE.sub(r"\1[REDACTED]@", redacted))

def relay_via_http_api(prompt: str, *, base_url: str, api_key: str, model: str, timeout_s: float = 120.0, cfg: Optional[Dict[str, Any]] = None) -> str:
    """Execute prompt via Gemini REST or OpenAI-compatible HTTP API with key redaction."""
    import urllib.error
    import urllib.request

    secret = (api_key or "").strip()
    if not secret:
        raise RuntimeError("HTTP API relay requires a non-empty api_key")
    target_base = (base_url or "https://generativelanguage.googleapis.com/v1beta").strip().rstrip("/")
    is_gemini = "generativelanguage.googleapis.com" in target_base.lower() or ":generatecontent" in target_base.lower()
    if is_gemini:
        endpoint = target_base if ":generatecontent" in target_base.lower() else (f"{target_base}/models/{model}:generateContent" if ("/v1beta" in target_base or "/v1" in target_base) else f"{target_base}/v1beta/models/{model}:generateContent")
        payload, headers = {"contents": [{"parts": [{"text": prompt}]}]}, {"Content-Type": "application/json", "x-goog-api-key": secret}
    else:
        endpoint = target_base if target_base.endswith("/chat/completions") else (f"{target_base}/chat/completions" if target_base.endswith("/v1") else f"{target_base}/v1/chat/completions")
        payload, headers = {"model": model, "messages": [{"role": "user", "content": prompt}]}, {"Content-Type": "application/json", "Authorization": f"Bearer {secret}"}

    req = urllib.request.Request(endpoint, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=float(timeout_s)) as resp:
            raw_body = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        err_detail = ""
        try:
            err_detail = _redact_error_text(exc.read().decode("utf-8", errors="replace"), secret)[:300]
        except Exception:
            pass
        detail = err_detail or _redact_error_text(str(exc.reason or ""), secret)
        msg = _redact_error_text(f"HTTP API error {exc.code}: {detail}", secret)
        if is_http_api_billing_error(exc.code, detail):
            trip_http_api_billing_cooldown(cfg, api_key=secret, detail=detail, status_code=int(getattr(exc, "code", 402) or 402))
            raise HttpApiBillingError(msg) from None
        raise RuntimeError(msg) from None
    except Exception as exc:
        raise RuntimeError(_redact_error_text(f"HTTP API request failed ({type(exc).__name__}): {exc}", secret)) from None

    try:
        parsed = json.loads(raw_body)
    except ValueError as exc:
        raise RuntimeError(_redact_error_text(f"HTTP API returned invalid JSON: {exc}", secret)) from None
    if is_gemini:
        cands = parsed.get("candidates") or []
        if not cands:
            raise RuntimeError("Gemini HTTP API returned no candidates")
        text = "".join(str(p.get("text", "")) for p in (((cands[0].get("content") or {}).get("parts")) or []) if isinstance(p, dict)).strip()
    else:
        choices = parsed.get("choices") or []
        if not choices:
            raise RuntimeError("OpenAI-compatible HTTP API returned no choices")
        text = str((choices[0].get("message") or {}).get("content", "")).strip()
    if not text:
        raise RuntimeError("HTTP API returned empty text response")
    return text

def build_model_cascade(
    primary_model: str, primary_thinking: str, *, task_type: str = "research",
    has_files_or_diff: bool = False, has_attachments: bool = False, prompt_chars: int = 0,
    local_healthy: bool = False, api_available: bool = False, primary_pool: Optional[str] = None, cfg: Optional[Dict[str, Any]] = None,
) -> List[Tuple[str, str, str]]:
    """Build deduplicated ordered fallback cascade of (pool, model, thinking)."""
    config = cfg or {}
    local_model = str(config.get("local_llm_model", DEFAULT_LOCAL_LLM_MODEL) or DEFAULT_LOCAL_LLM_MODEL)
    api_model = str(config.get("api_pool_model", "gemini-2.5-pro") or "gemini-2.5-pro")
    task_norm, pm_norm, pt_norm = (task_type or "research").strip().lower(), (primary_model or "4 Hydrogen").strip(), (primary_thinking or "High").strip()
    pm_low, pool_override = pm_norm.lower(), (primary_pool or "").strip().lower()
    eff_pool = pool_override if pool_override in ("local-llm", "http-api", "web-gemini") else ("local-llm" if (pm_low in _EXPLICIT_LOCAL_MODELS or pm_low == local_model.lower()) else ("http-api" if (pm_low.startswith("gemini-") and api_available) else "web-gemini"))
    primary_entry = ("local-llm", local_model if pm_low in ("local", "local-llm") else pm_norm, pt_norm or "Low") if eff_pool == "local-llm" else (eff_pool, pm_norm, pt_norm)
    raw_cascade: List[Tuple[str, str, str]] = [primary_entry]
    if not bool(config.get("model_cascade_enabled", True)):
        return raw_cascade

    local_ok = local_healthy and not (has_files_or_diff or has_attachments) and prompt_chars <= int(config.get("local_llm_max_chars", DEFAULT_LOCAL_LLM_MAX_CHARS)) and (bool(config.get("allow_local_heavy_fallback", False)) or task_norm not in _HEAVY_TASK_TYPES)
    if eff_pool == "local-llm":
        raw_cascade.extend([("web-gemini", str(config.get("default_everyday_model", "4 Hydrogen")), str(config.get("default_everyday_thinking", "High"))), ("web-gemini", "4 Carbon", "High"), ("web-gemini", "Pro", "High"), ("web-gemini", "Fast", "Low")])
    elif eff_pool == "http-api":
        raw_cascade.extend([("web-gemini", "4 Hydrogen", "High"), ("web-gemini", "4 Carbon", "High"), ("web-gemini", "Pro", "High")])
    else:
        start_idx = next((i for i, (m, _) in enumerate(_CASCADE_WEB_MODELS) if m.lower() == pm_low), None)
        raw_cascade.extend(("web-gemini", m, t) for m, t in (_CASCADE_WEB_MODELS[start_idx + 1 :] if start_idx is not None else _CASCADE_WEB_MODELS))
    if eff_pool != "http-api" and api_available:
        raw_cascade.append(("http-api", api_model, "High"))
    if eff_pool != "local-llm" and local_ok:
        raw_cascade.append(("local-llm", local_model, "Low"))

    deduped, seen = [], set()
    for pool_name, m_name, t_level in raw_cascade:
        key = (pool_name, m_name.strip().lower())
        if key not in seen:
            seen.add(key)
            deduped.append((pool_name, m_name, t_level))
    return deduped

def _pick_healthy_accounts(bridge_root: Optional[Union[str, Path]], cfg: Dict[str, Any], *, has_attachments: bool, model: Optional[str] = None) -> List[Tuple[Optional[int], str]]:
    """Select healthy accounts ordered by lowest active load without mutating leases."""
    candidates = resolve_account_urls(cfg)
    disk = _read_json_stat_cached(os.path.join(str(bridge_root), "00_STATE", "account_pool_state.json")) if bridge_root is not None else None
    raw_accounts = disk.get("accounts", {}) if (isinstance(disk, dict) and isinstance(disk.get("accounts"), dict)) else {}
    if not raw_accounts:
        return candidates
    model_norm, now, clean, degraded = (model or "").strip().lower(), time.time(), [], []
    for order_idx, (idx, url) in enumerate(candidates):
        row = raw_accounts.get(url)
        if not isinstance(row, dict):
            clean.append(((0, 0, 0, order_idx), idx, url))
            continue
        if _account_blocked(row, now, model_norm):
            continue
        key = (int(row.get("active_leases", 0)), int(row.get("active_heavy_leases", 0)), int(row.get("total_leases", 0)), order_idx)
        (degraded if (has_attachments and float(row.get("upload_degraded_until_ts", 0.0)) > now) else clean).append((key, idx, url))
    chosen = clean or degraded
    return [(item[1], item[2]) for item in sorted(chosen, key=lambda item: item[0])] if chosen else candidates

def select_execution_plan(
    *, prompt: str, task_type: str = "research", files: Optional[Sequence[str]] = None,
    diff: bool = False, total_attachment_bytes: int = 0, model: Optional[str] = None,
    thinking: Optional[str] = None, mode: str = "auto", source: str = "cli",
    bridge_root: Optional[Union[str, Path]] = None, cfg: Optional[Dict[str, Any]] = None, allow_live_probe: bool = True,
) -> ExecutionPlan:
    """Select primary RouteTarget, fallback cascade, and payload policies."""
    config, files_list = cfg or {}, list(files) if files else []
    has_attachments = bool(files_list or diff or total_attachment_bytes > 0)
    prompt_text, task_norm, mode_norm = prompt or "", (task_type or "research").strip().lower(), (mode or "auto").strip().lower()
    inline_max_bytes = int(config.get("inline_payload_max_bytes", DEFAULT_INLINE_PAYLOAD_MAX_BYTES))
    reingest_max_chars = int(config.get("reingest_max_chars", DEFAULT_REINGEST_MAX_CHARS))
    local_model = str(config.get("local_llm_model", DEFAULT_LOCAL_LLM_MODEL) or DEFAULT_LOCAL_LLM_MODEL)
    local_url = str(config.get("local_llm_url", DEFAULT_LOCAL_LLM_URL) or DEFAULT_LOCAL_LLM_URL)
    local_ttl = float(config.get("local_llm_health_ttl_s", DEFAULT_LOCAL_HEALTH_TTL_S))

    attachment_mode = "none" if not has_attachments else ("all-inline" if total_attachment_bytes <= inline_max_bytes else "hybrid-single-bundle")
    tier_key = "heavy" if task_norm in _HEAVY_TASK_TYPES else ("execution" if task_norm in _EXECUTION_TASK_TYPES else "everyday")
    tier_defaults = {"heavy": ("4 Neon", "XHigh"), "execution": ("4 Hydrogen", "High"), "everyday": ("4 Hydrogen", "High")}[tier_key]
    default_model, default_thinking = str(config.get(f"default_{tier_key}_model", tier_defaults[0])), str(config.get(f"default_{tier_key}_thinking", tier_defaults[1]))
    chosen_model, chosen_thinking = (model or default_model).strip(), (thinking or default_thinking).strip()

    eligible_local, elig_reason = is_local_llm_eligible(prompt_text, task_type=task_norm, files=files_list, diff=diff, has_attachments=has_attachments, total_attachment_bytes=total_attachment_bytes, explicit_model=model, cfg=config)
    local_healthy = False
    if mode_norm == "local-llm" or eligible_local or bool(config.get("model_cascade_enabled", True)):
        local_fallbacks, local_key_env = config.get("local_llm_fallback_urls") or [], str(config.get("local_llm_api_key_env") or "").strip() or None
        if local_fallbacks or local_key_env:
            local_healthy, _ = probe_local_llm_with_fallbacks(local_url, fallback_urls=local_fallbacks if isinstance(local_fallbacks, (list, tuple)) else [], api_key_env=local_key_env, ttl_s=local_ttl, allow_live_probe=allow_live_probe)
        else:
            local_healthy, _ = probe_local_llm_cached(local_url, ttl_s=local_ttl, allow_live_probe=allow_live_probe)

    api_available, api_info = check_http_api_available(config)
    healthy_accounts = _pick_healthy_accounts(bridge_root, config, has_attachments=(attachment_mode == "hybrid-single-bundle"), model=chosen_model)
    primary_idx, primary_url = healthy_accounts[0]

    def _target(pool_name: str, channel: str, m_name: str, t_lvl: str, ai: Optional[int] = None, au: Optional[str] = None) -> RouteTarget:
        tmo = 30 if pool_name == "local-llm" else (120 if pool_name == "http-api" else (240 if task_norm in _HEAVY_TASK_TYPES else 180))
        return RouteTarget(pool=pool_name, channel=channel, model=m_name, thinking=t_lvl, account_url=au, account_index=ai, timeout_s=tmo, inline_max_bytes=inline_max_bytes)

    api_eff_model = model.strip() if model else str(api_info.get("model", "gemini-2.5-pro"))
    if mode_norm == "local-llm":
        primary, reason = _target("local-llm", "local-llm", local_model if chosen_model.lower() in ("", "local", "local-llm", default_model.lower()) else chosen_model, "Low"), f"explicit_mode_local_llm:{source}"
    elif mode_norm == "http-api":
        primary, reason = _target("http-api", "http-api", api_eff_model, chosen_thinking), f"explicit_mode_http_api:{source}"
    elif mode_norm in _EXPLICIT_WEB_CHANNELS:
        primary, reason = _target("web-gemini", mode_norm, chosen_model, chosen_thinking, primary_idx, primary_url), f"explicit_mode_{mode_norm}:{source}"
    elif eligible_local and local_healthy:
        primary, reason = _target("local-llm", "local-llm", local_model if (not model or model.strip().lower() in _EXPLICIT_LOCAL_MODELS) else model.strip(), "Low"), f"auto_local_llm:{elig_reason}"
    elif api_available and (bool(config.get("prefer_http_api", False)) or bool(model and model.strip().lower().startswith("gemini-"))):
        primary, reason = _target("http-api", "http-api", api_eff_model, chosen_thinking), f"auto_http_api:{source}"
    else:
        primary, reason = _target("web-gemini", "auto", chosen_model, chosen_thinking, primary_idx, primary_url), f"auto_web_gemini:{elig_reason}"

    cascade = build_model_cascade(primary.model, primary.thinking, task_type=task_norm, has_files_or_diff=has_attachments, has_attachments=has_attachments, prompt_chars=len(prompt_text), local_healthy=local_healthy, api_available=api_available, primary_pool=primary.pool, cfg=config)
    fallbacks = [_target("web-gemini", primary.channel, primary.model, primary.thinking, ai, au) for ai, au in healthy_accounts[1:]] if (primary.pool == "web-gemini" and len(healthy_accounts) > 1) else []
    web_ch = mode_norm if mode_norm in _EXPLICIT_WEB_CHANNELS else "auto"
    for c_pool, c_model, c_thinking in cascade[1:]:
        fallbacks.append(_target("web-gemini", web_ch, c_model, c_thinking, primary_idx, primary_url) if c_pool == "web-gemini" else _target(c_pool, c_pool, c_model, c_thinking))
    return ExecutionPlan(primary=primary, fallbacks=tuple(fallbacks), attachment_mode=attachment_mode, reingest_max_chars=reingest_max_chars, reason=reason)

def compute_response_cache_key(prompt: str, *, files_digest: str = "", task_type: str = "research", model_tier: str = "", preset: str = "") -> str:
    """Compute deterministic SHA-256 hex cache key for a prompt invocation."""
    import hashlib
    payload = {"v": 1, "prompt": (prompt or "").strip(), "files_digest": str(files_digest or "").strip(), "task_type": (task_type or "research").strip().lower(), "model_tier": (model_tier or "").strip().lower(), "preset": (preset or "").strip().lower()}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("utf-8")).hexdigest()

def _cache_paths(bridge_root: Optional[Union[str, Path]], cache_key: str, ttl_s: float) -> Optional[Tuple[str, str, str]]:
    if bridge_root is None or float(ttl_s) <= 0:
        return None
    key = (cache_key or "").strip().lower()
    if not _SAFE_CACHE_KEY_RE.fullmatch(key):
        return None
    cache_dir = os.path.join(str(bridge_root), "00_STATE", "response_cache")
    return cache_dir, os.path.join(cache_dir, f"{key}.json"), key

def _entry_timestamps(raw: Dict[str, Any], default_ttl: float) -> Optional[Tuple[float, float]]:
    try:
        c_at = float(raw.get("created_at", 0.0))
        return c_at, float(raw.get("expires_at", c_at + default_ttl))
    except (TypeError, ValueError):
        return None

def lookup_response_cache(bridge_root: Optional[Union[str, Path]], cache_key: str, *, ttl_s: float = DEFAULT_RESPONSE_CACHE_TTL_S) -> Optional[Dict[str, Any]]:
    """Lookup cached response JSON under <bridge_root>/00_STATE/response_cache/<key>.json."""
    parsed = _cache_paths(bridge_root, cache_key, ttl_s)
    if parsed is None or not os.path.isfile(parsed[1]):
        return None
    cache_dir, entry_path, _ = parsed

    def _read() -> Optional[Dict[str, Any]]:
        raw = _read_json_dict(entry_path) if os.path.isfile(entry_path) else None
        if raw is None or not str(raw.get("result_md") or "").strip():
            if raw is None:
                _unlink_quiet(entry_path)
            return None
        now, ts_pair = time.time(), _entry_timestamps(raw, float(ttl_s))
        if ts_pair is None:
            return None
        if now > ts_pair[1] or (now - ts_pair[0]) > float(ttl_s):
            _unlink_quiet(entry_path)
            return None
        return {**raw, "cache_hit": True, "age_s": round(max(0.0, now - ts_pair[0]), 3), "cache_path": entry_path}

    try:
        return _with_file_lock(os.path.join(cache_dir, ".cache.lock"), _read)
    except OSError:
        return None

def store_response_cache(
    bridge_root: Optional[Union[str, Path]], cache_key: str, *, result_md: str,
    meta: Optional[Dict[str, Any]] = None, ttl_s: float = DEFAULT_RESPONSE_CACHE_TTL_S, max_entries: int = DEFAULT_RESPONSE_CACHE_MAX_ENTRIES,
) -> Optional[Path]:
    """Store non-empty, non-error response in TTL cache and prune expired/oldest entries."""
    parsed, text = _cache_paths(bridge_root, cache_key, ttl_s), str(result_md or "")
    if parsed is None or not text.strip() or text.lstrip().startswith(_ERROR_TEXT_PREFIXES):
        return None
    if isinstance(meta, dict) and (meta.get("error") or meta.get("ok") is False or (meta.get("status") is not None and str(meta.get("status")).strip().upper() not in ("", "OK", "SUCCESS", "CACHED"))):
        return None
    cache_dir, entry_path, key = parsed
    ttl_val, cap = float(ttl_s), max(1, int(max_entries))

    def _write_and_prune() -> Path:
        now = time.time()
        _bu()._atomic_write_json(entry_path, {"version": 1, "cache_key": key, "created_at": now, "expires_at": now + ttl_val, "ttl_s": ttl_val, "result_md": text, "meta": dict(meta) if isinstance(meta, dict) else {}}, sort_keys=True, ensure_ascii=True)
        live: List[Tuple[float, str]] = []
        for cand in Path(cache_dir).glob("*.json"):
            raw = _read_json_dict(cand)
            ts_pair = _entry_timestamps(raw, ttl_val) if raw is not None else None
            if ts_pair is not None and now <= ts_pair[1]:
                live.append((ts_pair[0], str(cand)))
            else:
                _unlink_quiet(cand)
        if len(live) > cap:
            live.sort(key=lambda item: item[0])
            for _, old_path in [p for p in live if p[1] != entry_path][: max(0, len(live) - cap)]:
                _unlink_quiet(old_path)
        return Path(entry_path)

    try:
        return _with_file_lock(os.path.join(cache_dir, ".cache.lock"), _write_and_prune)
    except OSError:
        return None
