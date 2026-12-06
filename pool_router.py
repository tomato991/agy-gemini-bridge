#!/usr/bin/env python3
"""Pure-stdlib Multi-Pool Gemini Router for agy-gemini-bridge v3.1.0.

Routes prompts across three execution pools without eager heavy imports (<5ms):
  1. Local LLM (:11435 OpenAI-compatible endpoint) via TTL-cached health probes
  2. Web Gemini multi-account pool (/u/{i}/app) with flock-safe lease & cooldowns
  3. Opt-in HTTP API pool (Gemini REST or OpenAI-compatible)
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple, Union

DEFAULT_LOCAL_LLM_URL = "http://127.0.0.1:11435/v1/chat/completions"
DEFAULT_LOCAL_LLM_MODEL = "Qwen3.5-4B-RLVR-v3.2.2-Soup-Q4_K_M"
DEFAULT_LOCAL_LLM_MAX_CHARS = 6000
DEFAULT_LOCAL_SHORT_QA_MAX_CHARS = 2500
DEFAULT_LOCAL_HEALTH_TTL_S = 30.0
DEFAULT_GEMINI_URL = "https://gemini.google.com/app"
DEFAULT_INLINE_PAYLOAD_MAX_BYTES = 49152
DEFAULT_REINGEST_MAX_CHARS = 6000
DEFAULT_ACCOUNT_COOLDOWN_S = 900
DEFAULT_AUTH_QUARANTINE_S = 3600
DEFAULT_UPLOAD_DEGRADED_S = 300
DEFAULT_TIMEOUT_COOLDOWN_S = 180
DEFAULT_LEASE_TTL_S = 1800.0
DEFAULT_API_KEY_ENV_FALLBACKS: Tuple[str, ...] = (
    "AGY_GEMINI_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
)
DEFAULT_RESPONSE_CACHE_TTL_S = 900.0
DEFAULT_RESPONSE_CACHE_MAX_ENTRIES = 64

LOCAL_FAST_TASK_TYPES = (
    "everyday",
    "summarize",
    "translate",
    "commit-msg",
    "boilerplate",
    "read-digest",
    "wish-compress",
)

_EXPLICIT_LOCAL_MODELS = frozenset({"local", "local-llm", "qwen3.5-4b"})
_EXPLICIT_WEB_MODELS = frozenset(
    {
        "4 neon",
        "4 hydrogen",
        "4 carbon",
        "pro",
        "thinking",
        "fast",
        "neon",
        "hydrogen",
        "carbon",
    }
)
_HEAVY_TASK_TYPES = frozenset({"architecture", "blind-audit"})
_EXECUTION_TASK_TYPES = frozenset({"content-draft", "design-canvas", "data-analysis"})
_CASCADE_WEB_MODELS: Tuple[Tuple[str, str], ...] = (
    ("4 Neon", "XHigh"),
    ("4 Carbon", "High"),
    ("4 Hydrogen", "High"),
    ("Pro", "High"),
    ("Thinking", "High"),
    ("Fast", "Low"),
)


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


import functools as _functools
from _bridge_util import _atomic_write_json as _shared_atomic_write_json

_atomic_write_json = _functools.partial(_shared_atomic_write_json, sort_keys=True, ensure_ascii=True)


def _resolve_health_cache_path(cache_dir: Optional[Union[str, Path]] = None) -> Path:
    env_override = os.environ.get("AGY_BRIDGE_LOCAL_HEALTH_CACHE", "").strip()
    if env_override:
        return Path(env_override)
    base_dir = Path(cache_dir) if cache_dir is not None else Path.home() / ".cache" / "agy-gemini-bridge"
    return base_dir / "local_llm_health.json"


def _derive_models_url(llm_url: str) -> str:
    stripped = (llm_url or DEFAULT_LOCAL_LLM_URL).strip().rstrip("/")
    if stripped.endswith("/v1/chat/completions"):
        return stripped[: -len("/v1/chat/completions")] + "/v1/models"
    if stripped.endswith("/v1"):
        return stripped + "/models"
    return stripped + "/v1/models"


from _bridge_util import _loopback_opener


def _with_health_cache_lock(cache_path: Path, fn: Any) -> Any:
    import fcntl

    cache_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = cache_path.parent / ".local_llm_health.lock"
    with open(lock_path, "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            return fn()
        finally:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass


def probe_local_llm_with_fallbacks(
    primary_url: str = DEFAULT_LOCAL_LLM_URL,
    *,
    fallback_urls: Optional[Sequence[str]] = None,
    api_key_env: Optional[str] = None,
    api_key: Optional[str] = None,
    ttl_s: float = DEFAULT_LOCAL_HEALTH_TTL_S,
    allow_live_probe: bool = True,
    probe_timeout_s: float = 0.5,
    cache_dir: Optional[Union[str, Path]] = None,
) -> Tuple[bool, Dict[str, Any]]:
    """Probe primary local OpenAI-compatible endpoint, then fallback URLs in order."""
    candidates: List[str] = []
    for raw_u in [primary_url, *(fallback_urls or ())]:
        u = str(raw_u or "").strip().rstrip("/")
        if u and u not in candidates:
            candidates.append(u)
    if not candidates:
        candidates.append(DEFAULT_LOCAL_LLM_URL)
    last_info: Dict[str, Any] = {"healthy": False, "llm_url": candidates[0], "reason": "unreachable"}
    attempts: List[Dict[str, Any]] = []
    for idx, cand in enumerate(candidates):
        ok, info = probe_local_llm_cached(
            cand,
            ttl_s=ttl_s,
            allow_live_probe=allow_live_probe,
            probe_timeout_s=probe_timeout_s,
            cache_dir=cache_dir,
            api_key_env=api_key_env,
            api_key=api_key,
        )
        attempts.append({"llm_url": cand, "healthy": ok, "reason": info.get("reason")})
        last_info = dict(info)
        if ok:
            last_info["fallback_index"] = idx
            last_info["attempts"] = attempts
            return True, last_info
    last_info["attempts"] = attempts
    return False, last_info


def probe_local_llm_cached(
    llm_url: str = DEFAULT_LOCAL_LLM_URL,
    *,
    ttl_s: float = DEFAULT_LOCAL_HEALTH_TTL_S,
    allow_live_probe: bool = True,
    probe_timeout_s: float = 0.5,
    cache_dir: Optional[Union[str, Path]] = None,
    api_key_env: Optional[str] = None,
    api_key: Optional[str] = None,
) -> Tuple[bool, Dict[str, Any]]:
    """Return local LLM health using TTL cache first, probing /v1/models only if stale."""
    cache_path = _resolve_health_cache_path(cache_dir)
    now = time.time()
    norm_url = (llm_url or DEFAULT_LOCAL_LLM_URL).strip().rstrip("/")
    ttl_val = max(0.0, float(ttl_s))

    try:
        if cache_path.is_file():
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cached_url = str(raw.get("llm_url", "")).strip().rstrip("/")
                checked_at = float(raw.get("checked_at", 0.0))
                expires_at_raw = raw.get("expires_at")
                age_s = now - checked_at
                not_expired = True
                if expires_at_raw is not None:
                    try:
                        not_expired = now <= float(expires_at_raw)
                    except (TypeError, ValueError):
                        not_expired = False
                if cached_url == norm_url and 0.0 <= age_s <= ttl_val and not_expired:
                    healthy = bool(raw.get("healthy", False))
                    info = dict(raw)
                    info["cached"] = True
                    info["age_s"] = round(age_s, 4)
                    info["cache_path"] = str(cache_path)
                    return healthy, info
    except (OSError, ValueError, TypeError):
        pass

    if not allow_live_probe:
        return False, {
            "healthy": False,
            "cached": False,
            "llm_url": norm_url,
            "reason": "cache_stale_live_probe_disabled",
            "cache_path": str(cache_path),
        }

    import urllib.error
    import urllib.request

    models_url = _derive_models_url(norm_url)
    healthy = False
    reason = "unreachable"
    models: List[str] = []
    probe_started_at = time.time()
    from _bridge_util import build_local_llm_headers

    probe_headers = build_local_llm_headers(api_key_env, api_key=api_key, content_type_json=False)
    req = urllib.request.Request(models_url, headers=probe_headers, method="GET")
    try:
        with _loopback_opener().open(req, timeout=float(probe_timeout_s)) as resp:
            status = getattr(resp, "status", 200)
            healthy = 200 <= int(status) < 300
            reason = "ok" if healthy else f"http_{status}"
            body = resp.read().decode("utf-8", errors="replace")
            if body.strip():
                try:
                    parsed = json.loads(body)
                    if isinstance(parsed, dict) and isinstance(parsed.get("data"), list):
                        models = [
                            str(item.get("id"))
                            for item in parsed["data"]
                            if isinstance(item, dict) and item.get("id")
                        ]
                except ValueError:
                    pass
    except urllib.error.HTTPError as exc:
        healthy = False
        reason = f"http_{exc.code}"
    except Exception as exc:
        healthy = False
        reason = f"probe_error:{type(exc).__name__}"

    write_ts = time.time()
    record: Dict[str, Any] = {
        "healthy": healthy,
        "llm_url": norm_url,
        "models_url": models_url,
        "checked_at": write_ts,
        "expires_at": write_ts + ttl_val,
        "ttl_s": ttl_val,
        "reason": reason,
        "models": models,
    }
    fresher_disk: Optional[Dict[str, Any]] = None

    def _commit() -> Optional[Dict[str, Any]]:
        if cache_path.is_file():
            try:
                disk_raw = json.loads(cache_path.read_text(encoding="utf-8"))
                if isinstance(disk_raw, dict):
                    disk_checked = float(disk_raw.get("checked_at", 0.0) or 0.0)
                    if disk_checked > probe_started_at:
                        return disk_raw
            except (OSError, ValueError, TypeError):
                pass
        _atomic_write_json(cache_path, record)
        return None

    try:
        fresher_disk = _with_health_cache_lock(cache_path, _commit)
    except OSError:
        pass

    if isinstance(fresher_disk, dict):
        fresher_url = str(fresher_disk.get("llm_url", "")).strip().rstrip("/")
        if fresher_url == norm_url or not fresher_url:
            f_checked = float(fresher_disk.get("checked_at", 0.0) or 0.0)
            out_disk = dict(fresher_disk)
            out_disk["cached"] = True
            out_disk["age_s"] = round(max(0.0, time.time() - f_checked), 4)
            out_disk["cache_path"] = str(cache_path)
            return bool(fresher_disk.get("healthy", False)), out_disk

    out = dict(record)
    out["cached"] = False
    out["age_s"] = 0.0
    out["cache_path"] = str(cache_path)
    return healthy, out


def mark_local_llm_unhealthy(
    llm_url: str = DEFAULT_LOCAL_LLM_URL,
    *,
    reason: str = "error",
    ttl_s: float = DEFAULT_LOCAL_HEALTH_TTL_S,
    cache_dir: Optional[Union[str, Path]] = None,
) -> None:
    """Persist an immediate unhealthy marker for local LLM until ttl_s expires."""
    cache_path = _resolve_health_cache_path(cache_dir)
    ttl_val = max(0.0, float(ttl_s))
    norm_url = (llm_url or DEFAULT_LOCAL_LLM_URL).strip().rstrip("/")

    def _write() -> None:
        now = time.time()
        record = {
            "healthy": False,
            "llm_url": norm_url,
            "models_url": _derive_models_url(norm_url),
            "checked_at": now,
            "expires_at": now + ttl_val,
            "ttl_s": ttl_val,
            "reason": str(reason or "error"),
            "models": [],
        }
        _atomic_write_json(cache_path, record)

    try:
        _with_health_cache_lock(cache_path, _write)
    except OSError:
        pass


def is_local_llm_eligible(
    prompt: str,
    *,
    task_type: str = "research",
    files: Optional[Sequence[str]] = None,
    diff: bool = False,
    has_attachments: bool = False,
    total_attachment_bytes: int = 0,
    explicit_model: Optional[str] = None,
    cfg: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str]:
    """Determine whether a request is eligible for the local :11435 LLM pool."""
    config = cfg or {}
    prompt_text = prompt or ""
    explicit_norm = (explicit_model or "").strip().lower()
    cfg_local_model = str(config.get("local_llm_model", DEFAULT_LOCAL_LLM_MODEL) or "").strip().lower()
    is_explicit_local = bool(
        explicit_norm
        and (
            explicit_norm in _EXPLICIT_LOCAL_MODELS
            or (cfg_local_model and explicit_norm == cfg_local_model)
        )
    )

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
        if len(prompt_text) <= short_qa_max:
            return True, "short_research_qa"
        return False, f"research_exceeds_short_qa:{len(prompt_text)}>{short_qa_max}"

    return False, f"task_type_not_local:{task_norm}"


from _bridge_util import _extract_account_index


def resolve_account_urls(cfg: Optional[Dict[str, Any]] = None) -> List[Tuple[Optional[int], str]]:
    """Resolve ordered deduplicated (account_index, url) pairs from config."""
    config = cfg or {}
    results: List[Tuple[Optional[int], str]] = []
    seen: Set[str] = set()

    raw_urls = config.get("gemini_account_urls") or []
    if isinstance(raw_urls, str):
        raw_urls = [part.strip() for part in raw_urls.split(",") if part.strip()]
    for raw in raw_urls:
        url = str(raw).strip().rstrip("/")
        if not url or url in seen:
            continue
        seen.add(url)
        results.append((_extract_account_index(url), url))

    raw_indices = config.get("gemini_account_indices") or []
    if isinstance(raw_indices, str):
        raw_indices = [part.strip() for part in raw_indices.split(",") if part.strip()]
    for raw_idx in raw_indices:
        try:
            idx = int(raw_idx)
        except (TypeError, ValueError):
            continue
        if idx < 0:
            continue
        url = f"https://gemini.google.com/u/{idx}/app"
        if url in seen:
            continue
        seen.add(url)
        results.append((idx, url))

    if not results:
        return [(None, DEFAULT_GEMINI_URL)]
    return results


def _default_account_entry(account_index: Optional[int], account_url: str) -> Dict[str, Any]:
    return {
        "account_index": account_index,
        "account_url": account_url,
        "active_leases": 0,
        "active_heavy_leases": 0,
        "total_leases": 0,
        "total_successes": 0,
        "total_errors": 0,
        "consecutive_errors": 0,
        "cooldown_until_ts": 0.0,
        "auth_quarantine_until_ts": 0.0,
        "upload_degraded_until_ts": 0.0,
        "last_outcome": "none",
        "last_outcome_ts": 0.0,
        "leases": {},
        "model_cooldowns": {},
    }


def _pid_is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True


def _recompute_lease_counts(entry: Dict[str, Any]) -> Tuple[int, int]:
    leases = entry.get("leases")
    if isinstance(leases, dict):
        active = len(leases)
        heavy = sum(1 for v in leases.values() if isinstance(v, dict) and v.get("heavy"))
        entry["active_leases"] = active
        entry["active_heavy_leases"] = heavy
        return active, heavy
    active = max(0, int(entry.get("active_leases", 0)))
    heavy = max(0, int(entry.get("active_heavy_leases", 0)))
    entry["active_leases"] = active
    entry["active_heavy_leases"] = heavy
    return active, heavy


def _reap_account_entry(
    entry: Dict[str, Any],
    now: float,
    lease_ttl_s: float = DEFAULT_LEASE_TTL_S,
) -> bool:
    """Reap dead-PID/expired leases and expired model_cooldowns; return True if mutated."""
    dirty = False
    leases = entry.get("leases")
    if isinstance(leases, dict):
        to_remove: List[str] = []
        for lid, info in leases.items():
            if not isinstance(info, dict):
                to_remove.append(lid)
                continue
            try:
                ts = float(info.get("ts", 0.0))
            except (TypeError, ValueError):
                to_remove.append(lid)
                continue
            if (now - ts) > lease_ttl_s:
                to_remove.append(lid)
                continue
            pid = info.get("pid")
            if isinstance(pid, int) and pid > 0 and not _pid_is_alive(pid):
                to_remove.append(lid)
        if to_remove:
            for lid in to_remove:
                leases.pop(lid, None)
            dirty = True
        prev_active = entry.get("active_leases")
        prev_heavy = entry.get("active_heavy_leases")
        new_active, new_heavy = _recompute_lease_counts(entry)
        if prev_active != new_active or prev_heavy != new_heavy:
            dirty = True
    else:
        entry["leases"] = {}
        if int(entry.get("active_leases", 0)) != 0 or int(entry.get("active_heavy_leases", 0)) != 0:
            entry["active_leases"] = 0
            entry["active_heavy_leases"] = 0
            dirty = True

    mc = entry.get("model_cooldowns")
    if isinstance(mc, dict):
        expired_models = []
        for m_key, exp_ts in mc.items():
            try:
                if float(exp_ts or 0.0) <= now:
                    expired_models.append(m_key)
            except (TypeError, ValueError):
                expired_models.append(m_key)
        if expired_models:
            for m_key in expired_models:
                mc.pop(m_key, None)
            dirty = True
    elif mc is not None:
        entry["model_cooldowns"] = {}
        dirty = True

    return dirty


def _load_pool_state_unlocked(state_path: Path) -> Dict[str, Any]:
    try:
        if state_path.is_file():
            data = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("accounts"), dict):
                return data
    except (OSError, ValueError, TypeError):
        pass
    return {"version": 1, "updated_at": 0.0, "accounts": {}}


def _with_account_state_lock(bridge_root: Union[str, Path], fn: Any) -> Any:
    import fcntl

    root = Path(bridge_root)
    state_dir = root / "00_STATE"
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / ".account_pool.lock"
    state_path = state_dir / "account_pool_state.json"
    with open(lock_path, "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            state = _load_pool_state_unlocked(state_path)
            result, dirty = fn(state)
            if dirty:
                state["updated_at"] = time.time()
                _atomic_write_json(state_path, state)
            return result
        finally:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass


def acquire_web_account_lease(
    bridge_root: Optional[Union[str, Path]],
    *,
    is_heavy: bool = False,
    has_attachments: bool = False,
    model: Optional[str] = None,
    cfg: Optional[Dict[str, Any]] = None,
    exclude_urls: Iterable[str] = (),
) -> Optional[Dict[str, Any]]:
    """Acquire least-loaded healthy Web Gemini account lease under flock."""
    config = cfg or {}
    candidates = resolve_account_urls(config)
    excluded = {str(u).strip().rstrip("/") for u in (exclude_urls or ()) if str(u).strip()}
    max_tabs = int(config.get("per_account_max_tabs", 3))
    max_heavy = int(config.get("per_account_max_heavy_tabs", 2))
    lease_ttl_s = max(1.0, float(config.get("account_lease_ttl_s", DEFAULT_LEASE_TTL_S)))
    model_norm = (model or "").strip().lower()

    if bridge_root is None:
        for idx, url in candidates:
            if url not in excluded:
                return {
                    "account_index": idx,
                    "account_url": url,
                    "lease_id": f"ephemeral_{os.urandom(4).hex()}",
                }
        return None

    def _mutate(state: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], bool]:
        now = time.time()
        accounts = state.setdefault("accounts", {})
        reaped_dirty = False
        for existing_entry in accounts.values():
            if isinstance(existing_entry, dict):
                if _reap_account_entry(existing_entry, now, lease_ttl_s=lease_ttl_s):
                    reaped_dirty = True

        eligible_clean: List[Tuple[Tuple[int, int, int, int, int], Optional[int], str]] = []
        eligible_upload_degraded: List[Tuple[Tuple[int, int, int, int, int], Optional[int], str]] = []

        for order_idx, (idx, url) in enumerate(candidates):
            if url in excluded:
                continue
            entry = accounts.get(url)
            if not isinstance(entry, dict):
                entry = _default_account_entry(idx, url)
                accounts[url] = entry
            if float(entry.get("auth_quarantine_until_ts", 0.0)) > now:
                continue
            if float(entry.get("cooldown_until_ts", 0.0)) > now:
                continue
            mc = entry.get("model_cooldowns")
            if model_norm and isinstance(mc, dict) and float(mc.get(model_norm, 0.0) or 0.0) > now:
                continue

            active = int(entry.get("active_leases", 0))
            active_heavy = int(entry.get("active_heavy_leases", 0))
            total = int(entry.get("total_leases", 0))
            over_cap = 1 if (active >= max_tabs or (is_heavy and active_heavy >= max_heavy)) else 0
            sort_key = (over_cap, active, active_heavy, total, order_idx)

            if has_attachments and float(entry.get("upload_degraded_until_ts", 0.0)) > now:
                eligible_upload_degraded.append((sort_key, idx, url))
            else:
                eligible_clean.append((sort_key, idx, url))

        pool = eligible_clean if eligible_clean else eligible_upload_degraded
        if not pool:
            return None, reaped_dirty

        pool.sort(key=lambda item: item[0])
        _, chosen_idx, chosen_url = pool[0]
        chosen_entry = accounts.setdefault(chosen_url, _default_account_entry(chosen_idx, chosen_url))
        chosen_entry["account_index"] = chosen_idx
        chosen_entry["account_url"] = chosen_url
        lease_id = f"lease_{int(now * 1000)}_{os.urandom(4).hex()}"
        leases = chosen_entry.setdefault("leases", {})
        if not isinstance(leases, dict):
            leases = {}
            chosen_entry["leases"] = leases
        leases[lease_id] = {
            "pid": os.getpid(),
            "ts": now,
            "heavy": bool(is_heavy),
        }
        _recompute_lease_counts(chosen_entry)
        chosen_entry["total_leases"] = int(chosen_entry.get("total_leases", 0)) + 1
        return {
            "account_index": chosen_idx,
            "account_url": chosen_url,
            "lease_id": lease_id,
        }, True

    try:
        return _with_account_state_lock(bridge_root, _mutate)
    except OSError:
        for idx, url in candidates:
            if url not in excluded:
                return {
                    "account_index": idx,
                    "account_url": url,
                    "lease_id": f"fallback_{os.urandom(4).hex()}",
                }
        return None


def release_web_account_lease(
    bridge_root: Optional[Union[str, Path]],
    account_url: str,
    *,
    is_heavy: bool = False,
    lease_id: Optional[str] = None,
) -> None:
    """Release an active Web Gemini account lease under flock."""
    if bridge_root is None or not account_url:
        return
    if lease_id is not None:
        lid = str(lease_id).strip()
        if not lid or lid.startswith(("fallback_", "ephemeral_")):
            return
    else:
        lid = ""
    norm_url = account_url.strip().rstrip("/")

    def _mutate(state: Dict[str, Any]) -> Tuple[None, bool]:
        accounts = state.get("accounts")
        if not isinstance(accounts, dict):
            return None, False
        entry = accounts.get(norm_url)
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
            matching = [
                (float((info or {}).get("ts", 0.0)), k)
                for k, info in leases.items()
                if isinstance(info, dict) and bool(info.get("heavy", False)) == bool(is_heavy)
            ]
            if not matching:
                matching = [
                    (float((info or {}).get("ts", 0.0)) if isinstance(info, dict) else 0.0, k)
                    for k, info in leases.items()
                ]
            matching.sort(key=lambda item: item[0])
            leases.pop(matching[0][1], None)
            _recompute_lease_counts(entry)
            return None, True

        entry["active_leases"] = max(0, int(entry.get("active_leases", 0)) - 1)
        if is_heavy:
            entry["active_heavy_leases"] = max(0, int(entry.get("active_heavy_leases", 0)) - 1)
        return None, True

    try:
        _with_account_state_lock(bridge_root, _mutate)
    except OSError:
        pass


def record_account_outcome(
    bridge_root: Optional[Union[str, Path]],
    account_url: str,
    *,
    outcome: str = "ok",
    model: Optional[str] = None,
    cooldown_s: Optional[float] = None,
    cfg: Optional[Dict[str, Any]] = None,
    leased: Optional[bool] = None,
) -> Dict[str, Any]:
    """Record account execution outcome and apply cooldown/quarantine transitions."""
    config = cfg or {}
    norm_url = (account_url or DEFAULT_GEMINI_URL).strip().rstrip("/")
    idx = _extract_account_index(norm_url)
    now = time.time()
    outcome_norm = (outcome or "ok").strip().lower()
    model_norm = (model or "").strip().lower()

    def _apply(entry: Dict[str, Any]) -> Dict[str, Any]:
        if leased is False or (
            leased is None
            and int(entry.get("active_leases", 0) or 0) == 0
            and not entry.get("leases")
        ):
            entry["total_leases"] = int(entry.get("total_leases", 0)) + 1
        if outcome_norm == "ok":
            entry["consecutive_errors"] = 0
            entry["cooldown_until_ts"] = 0.0
            entry["auth_quarantine_until_ts"] = 0.0
            entry["upload_degraded_until_ts"] = 0.0
            entry["total_successes"] = int(entry.get("total_successes", 0)) + 1
            if model_norm:
                mc = entry.get("model_cooldowns")
                if isinstance(mc, dict):
                    mc.pop(model_norm, None)
            else:
                entry["model_cooldowns"] = {}
        elif outcome_norm == "rate_limit":
            cd = float(
                cooldown_s
                if cooldown_s is not None
                else config.get("account_rate_limit_cooldown_s", DEFAULT_ACCOUNT_COOLDOWN_S)
            )
            entry["consecutive_errors"] = int(entry.get("consecutive_errors", 0)) + 1
            entry["total_errors"] = int(entry.get("total_errors", 0)) + 1
            if model_norm:
                mc = entry.setdefault("model_cooldowns", {})
                if not isinstance(mc, dict):
                    mc = {}
                    entry["model_cooldowns"] = mc
                mc[model_norm] = max(float(mc.get(model_norm, 0.0) or 0.0), now + cd)
            else:
                entry["cooldown_until_ts"] = max(float(entry.get("cooldown_until_ts", 0.0)), now + cd)
        elif outcome_norm == "auth_missing":
            q_s = float(cooldown_s if cooldown_s is not None else DEFAULT_AUTH_QUARANTINE_S)
            entry["consecutive_errors"] = int(entry.get("consecutive_errors", 0)) + 1
            entry["total_errors"] = int(entry.get("total_errors", 0)) + 1
            entry["auth_quarantine_until_ts"] = max(
                float(entry.get("auth_quarantine_until_ts", 0.0)), now + q_s
            )
        elif outcome_norm == "upload_stall":
            u_s = float(cooldown_s if cooldown_s is not None else DEFAULT_UPLOAD_DEGRADED_S)
            entry["consecutive_errors"] = int(entry.get("consecutive_errors", 0)) + 1
            entry["total_errors"] = int(entry.get("total_errors", 0)) + 1
            entry["upload_degraded_until_ts"] = max(
                float(entry.get("upload_degraded_until_ts", 0.0)), now + u_s
            )
        elif outcome_norm == "timeout":
            errs = int(entry.get("consecutive_errors", 0)) + 1
            entry["consecutive_errors"] = errs
            entry["total_errors"] = int(entry.get("total_errors", 0)) + 1
            if errs >= 2:
                t_cd = float(cooldown_s if cooldown_s is not None else DEFAULT_TIMEOUT_COOLDOWN_S)
                entry["cooldown_until_ts"] = max(float(entry.get("cooldown_until_ts", 0.0)), now + t_cd)
        else:
            entry["consecutive_errors"] = int(entry.get("consecutive_errors", 0)) + 1
            entry["total_errors"] = int(entry.get("total_errors", 0)) + 1
        entry["last_outcome"] = outcome_norm
        entry["last_outcome_ts"] = now
        return dict(entry)

    if bridge_root is None:
        return _apply(_default_account_entry(idx, norm_url))

    def _mutate(state: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
        accounts = state.setdefault("accounts", {})
        entry = accounts.get(norm_url)
        if not isinstance(entry, dict):
            entry = _default_account_entry(idx, norm_url)
            accounts[norm_url] = entry
        result = _apply(entry)
        return result, True

    try:
        return _with_account_state_lock(bridge_root, _mutate)
    except OSError:
        return _apply(_default_account_entry(idx, norm_url))


def get_account_pool_status(
    bridge_root: Optional[Union[str, Path]],
    *,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Return non-mutating snapshot of all configured Web Gemini account slots."""
    config = cfg or {}
    candidates = resolve_account_urls(config)
    now = time.time()
    lease_ttl_s = max(1.0, float(config.get("account_lease_ttl_s", DEFAULT_LEASE_TTL_S)))
    state: Dict[str, Any] = {"accounts": {}}

    if bridge_root is not None:
        state_path = Path(bridge_root) / "00_STATE" / "account_pool_state.json"
        if state_path.is_file():
            try:
                state = _with_account_state_lock(bridge_root, lambda s: (s, False))
            except OSError:
                state = _load_pool_state_unlocked(state_path)

    raw_accounts = state.get("accounts", {}) if isinstance(state, dict) else {}
    rows: List[Dict[str, Any]] = []
    healthy_count = 0
    total_active = 0
    total_heavy = 0

    for idx, url in candidates:
        saved = raw_accounts.get(url)
        entry = dict(saved) if isinstance(saved, dict) else _default_account_entry(idx, url)
        if isinstance(entry.get("leases"), dict):
            entry["leases"] = dict(entry["leases"])
        if isinstance(entry.get("model_cooldowns"), dict):
            entry["model_cooldowns"] = dict(entry["model_cooldowns"])
        _reap_account_entry(entry, now, lease_ttl_s=lease_ttl_s)

        cd_rem = max(0.0, float(entry.get("cooldown_until_ts", 0.0)) - now)
        auth_rem = max(0.0, float(entry.get("auth_quarantine_until_ts", 0.0)) - now)
        up_rem = max(0.0, float(entry.get("upload_degraded_until_ts", 0.0)) - now)
        if auth_rem > 0:
            status = "auth_quarantined"
        elif cd_rem > 0:
            status = "cooldown"
        elif up_rem > 0:
            status = "upload_degraded"
            healthy_count += 1
        else:
            status = "healthy"
            healthy_count += 1
        active = int(entry.get("active_leases", 0))
        heavy = int(entry.get("active_heavy_leases", 0))
        total_active += active
        total_heavy += heavy
        entry["status"] = status
        entry["cooldown_remaining_s"] = round(cd_rem, 1)
        entry["auth_quarantine_remaining_s"] = round(auth_rem, 1)
        entry["upload_degraded_remaining_s"] = round(up_rem, 1)
        entry["total_leases"] = int(entry.get("total_leases", 0))
        entry["total_successes"] = int(entry.get("total_successes", 0))
        entry["total_errors"] = int(entry.get("total_errors", 0))
        rows.append(entry)

    return {
        "total_accounts": len(rows),
        "healthy_accounts": healthy_count,
        "active_leases": total_active,
        "active_heavy_leases": total_heavy,
        "accounts": rows,
    }


_SENSITIVE_QUERY_KEYS = frozenset(
    {"key", "api_key", "apikey", "token", "access_token", "secret", "password", "auth", "x-goog-api-key"}
)


def _scrub_url_credentials(url: str) -> str:
    """Strip URL userinfo (://user:pass@) and sensitive query params (?key=..., token=...)."""
    raw = (url or "").strip()
    if not raw:
        return ""
    import urllib.parse

    try:
        parts = urllib.parse.urlsplit(raw)
        if parts.scheme and parts.netloc:
            host = parts.hostname or ""
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            netloc = f"{host}:{parts.port}" if parts.port is not None else host
            kept_q = [
                (k, v)
                for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
                if k.strip().lower() not in _SENSITIVE_QUERY_KEYS
            ]
            query = urllib.parse.urlencode(kept_q)
            return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))
    except Exception:
        pass
    cleaned = re.sub(r"(https?://)[^\s/@]+@", r"\1", raw, flags=re.IGNORECASE)
    cleaned = re.sub(
        r"([?&](?:api_?key|key|token|access_token|secret|password|auth|x-goog-api-key)=)[^&\s]*",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    return cleaned.rstrip("?&")


DEFAULT_HTTP_API_BILLING_COOLDOWN_SECONDS = 21600.0
_BILLING_EXHAUSTED_TOKENS = (
    "prepayment credits",
    "credits are depleted",
    "credit is depleted",
    "insufficient credit",
    "billing disabled",
    "billing account",
    "payment required",
)


class HttpApiBillingError(RuntimeError):
    """Raised when the HTTP API pool rejects a call due to depleted credits / HTTP 402."""


def is_http_api_billing_error(status_code: Optional[int], detail: str = "") -> bool:
    """Return True when an HTTP API error indicates depleted prepayment/billing (e.g. HTTP 402)."""
    try:
        if status_code is not None and int(status_code) == 402:
            return True
    except (TypeError, ValueError):
        pass
    low = str(detail or "").lower()
    if not low:
        return False
    if "http api error 402" in low or '"code": 402' in low or '"code":402' in low:
        return True
    return any(tok in low for tok in _BILLING_EXHAUSTED_TOKENS)


def _api_key_fingerprint(api_key: str) -> str:
    secret = (api_key or "").strip()
    if not secret:
        return ""
    import hashlib

    return hashlib.sha256(secret.encode("utf-8")).hexdigest()[:12]


def _resolve_http_api_billing_state_path(cfg: Optional[Dict[str, Any]] = None) -> Path:
    env_override = os.environ.get("AGY_BRIDGE_HTTP_API_STATE", "").strip()
    if env_override:
        return Path(env_override)
    config = cfg if isinstance(cfg, dict) else {}
    cfg_path = str(config.get("api_pool_billing_state_path") or "").strip()
    if cfg_path:
        return Path(cfg_path).expanduser()
    return Path.home() / ".cache" / "agy-gemini-bridge" / "http_api_billing_state.json"


def _resolve_billing_cooldown_seconds(cfg: Optional[Dict[str, Any]] = None) -> float:
    raw_env = os.environ.get("AGY_BRIDGE_API_BILLING_COOLDOWN_S", "").strip()
    config = cfg if isinstance(cfg, dict) else {}
    raw = raw_env or config.get("api_pool_billing_cooldown_seconds")
    if raw is None or raw == "":
        return DEFAULT_HTTP_API_BILLING_COOLDOWN_SECONDS
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return DEFAULT_HTTP_API_BILLING_COOLDOWN_SECONDS


def get_http_api_billing_cooldown(
    cfg: Optional[Dict[str, Any]] = None,
    *,
    api_key: str = "",
    now_ts: Optional[float] = None,
) -> Tuple[bool, float, float]:
    """Return (active, remaining_s, until_ts). Auto-clears on expiry or API key rotation."""
    path = _resolve_http_api_billing_state_path(cfg)
    if not path.is_file():
        return False, 0.0, 0.0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return False, 0.0, 0.0
    if not isinstance(data, dict):
        return False, 0.0, 0.0
    try:
        until_ts = float(data.get("cooldown_until_ts") or 0.0)
    except (TypeError, ValueError):
        return False, 0.0, 0.0
    now = time.time() if now_ts is None else float(now_ts)
    if until_ts <= now:
        return False, 0.0, 0.0
    stored_fp = str(data.get("key_fingerprint") or "")
    cur_fp = _api_key_fingerprint(api_key)
    if stored_fp and cur_fp and stored_fp != cur_fp:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return False, 0.0, 0.0
    return True, max(0.0, until_ts - now), until_ts


def trip_http_api_billing_cooldown(
    cfg: Optional[Dict[str, Any]] = None,
    *,
    api_key: str = "",
    detail: str = "",
    status_code: int = 402,
) -> float:
    """Persist a billing cooldown for the current API key fingerprint (never stores raw key)."""
    cooldown_s = _resolve_billing_cooldown_seconds(cfg)
    if cooldown_s <= 0.0:
        return 0.0
    now = time.time()
    until_ts = now + cooldown_s
    path = _resolve_http_api_billing_state_path(cfg)
    payload = {
        "status_code": int(status_code),
        "tripped_at_ts": round(now, 3),
        "cooldown_until_ts": round(until_ts, 3),
        "cooldown_seconds": round(cooldown_s, 1),
        "key_fingerprint": _api_key_fingerprint(api_key),
        "reason": _redact_error_text(str(detail or ""), api_key)[:240],
    }
    try:
        _atomic_write_json(path, payload)
    except Exception:
        pass
    return until_ts


def clear_http_api_billing_cooldown(cfg: Optional[Dict[str, Any]] = None) -> None:
    """Remove any persisted HTTP API billing cooldown file."""
    try:
        _resolve_http_api_billing_state_path(cfg).unlink(missing_ok=True)
    except OSError:
        pass


def check_http_api_available(cfg: Optional[Dict[str, Any]] = None) -> Tuple[bool, Dict[str, Any]]:
    """Return True only when api_pool_enabled is truthy and a configured key env var is non-empty."""
    config = cfg or {}
    enabled = bool(config.get("api_pool_enabled", False))
    primary_key_env = str(config.get("api_pool_key_env", "AGY_GEMINI_API_KEY") or "AGY_GEMINI_API_KEY").strip()
    raw_fallbacks = config.get("api_pool_key_env_fallbacks")
    if isinstance(raw_fallbacks, str):
        fallback_list = [part.strip() for part in raw_fallbacks.split(",") if part.strip()]
    elif isinstance(raw_fallbacks, (list, tuple)):
        fallback_list = [str(part).strip() for part in raw_fallbacks if str(part).strip()]
    else:
        fallback_list = list(DEFAULT_API_KEY_ENV_FALLBACKS)
    if not fallback_list:
        fallback_list = list(DEFAULT_API_KEY_ENV_FALLBACKS)

    env_candidates: List[str] = []
    for env_name in [primary_key_env] + fallback_list:
        if env_name and env_name not in env_candidates:
            env_candidates.append(env_name)

    resolved_key_env = primary_key_env
    resolved_key_val = ""
    key_present = False
    for env_name in env_candidates:
        cand_val = os.environ.get(env_name, "").strip()
        if cand_val:
            resolved_key_env = env_name
            resolved_key_val = cand_val
            key_present = True
            break

    model = str(config.get("api_pool_model", "gemini-2.5-pro") or "gemini-2.5-pro").strip()
    raw_base_url = str(config.get("api_pool_base_url", "") or "").strip()
    if not raw_base_url and model.lower().startswith("gemini"):
        raw_base_url = "https://generativelanguage.googleapis.com/v1beta"
    base_url = _scrub_url_credentials(raw_base_url)

    billing_active = False
    billing_rem_s = 0.0
    billing_until_ts = 0.0
    if enabled and key_present:
        billing_active, billing_rem_s, billing_until_ts = get_http_api_billing_cooldown(
            config, api_key=resolved_key_val
        )

    available = enabled and key_present and not billing_active
    if not enabled:
        reason = "api_pool_disabled"
    elif not key_present:
        reason = f"missing_env:{','.join(env_candidates)}"
    elif billing_active:
        reason = f"billing_cooldown_402:{int(round(billing_rem_s))}s"
    else:
        reason = "ready"
    return available, {
        "available": available,
        "enabled": enabled,
        "key_env": resolved_key_env,
        "checked_envs": env_candidates,
        "key_present": key_present,
        "base_url": base_url,
        "model": model,
        "reason": reason,
        "billing_cooldown_remaining_s": round(billing_rem_s, 1) if billing_active else 0.0,
        "billing_cooldown_until_ts": round(billing_until_ts, 3) if billing_active else 0.0,
    }


def _redact_secret(text: str, secret: str) -> str:
    if not text or not secret:
        return text
    import urllib.parse

    redacted = text.replace(secret, "[REDACTED]")
    quoted = urllib.parse.quote(secret, safe="")
    if quoted and quoted != secret:
        redacted = redacted.replace(quoted, "[REDACTED]")
    return redacted


def _redact_error_text(text: str, secret: str) -> str:
    """Redact API secret, URL userinfo, and sensitive query parameters from error text."""
    redacted = _redact_secret(text, secret)
    if not redacted:
        return redacted
    redacted = re.sub(r"(https?://)[^\s/@]+@", r"\1[REDACTED]@", redacted, flags=re.IGNORECASE)
    redacted = re.sub(
        r"([?&](?:api_?key|key|token|access_token|secret|password|auth|x-goog-api-key)=)[^&\s\"']+",
        r"\1[REDACTED]",
        redacted,
        flags=re.IGNORECASE,
    )
    return redacted


def relay_via_http_api(
    prompt: str,
    *,
    base_url: str,
    api_key: str,
    model: str,
    timeout_s: float = 120.0,
    cfg: Optional[Dict[str, Any]] = None,
) -> str:
    """Execute prompt via Gemini REST or OpenAI-compatible HTTP API with key redaction."""
    import urllib.error
    import urllib.request

    secret = (api_key or "").strip()
    if not secret:
        raise RuntimeError("HTTP API relay requires a non-empty api_key")

    target_base = (base_url or "https://generativelanguage.googleapis.com/v1beta").strip().rstrip("/")
    is_gemini_rest = (
        "generativelanguage.googleapis.com" in target_base.lower()
        or ":generatecontent" in target_base.lower()
    )

    if is_gemini_rest:
        if ":generatecontent" in target_base.lower():
            endpoint = target_base
        elif "/v1beta" in target_base or "/v1" in target_base:
            endpoint = f"{target_base}/models/{model}:generateContent"
        else:
            endpoint = f"{target_base}/v1beta/models/{model}:generateContent"
        payload = {"contents": [{"parts": [{"text": prompt}]}]}
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": secret,
        }
    else:
        if target_base.endswith("/chat/completions"):
            endpoint = target_base
        elif target_base.endswith("/v1"):
            endpoint = f"{target_base}/chat/completions"
        else:
            endpoint = f"{target_base}/v1/chat/completions"
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
        }
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {secret}",
        }

    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=float(timeout_s)) as resp:
            raw_body = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        err_detail = ""
        try:
            full_err = exc.read().decode("utf-8", errors="replace")
            err_detail = _redact_error_text(full_err, secret)[:300]
        except Exception:
            pass
        safe_reason = _redact_error_text(str(exc.reason or ""), secret)
        msg = _redact_error_text(f"HTTP API error {exc.code}: {err_detail or safe_reason}", secret)
        if is_http_api_billing_error(exc.code, err_detail or safe_reason):
            trip_http_api_billing_cooldown(
                cfg,
                api_key=secret,
                detail=err_detail or safe_reason,
                status_code=int(getattr(exc, "code", 402) or 402),
            )
            raise HttpApiBillingError(msg) from None
        raise RuntimeError(msg) from None
    except Exception as exc:
        msg = _redact_error_text(f"HTTP API request failed ({type(exc).__name__}): {exc}", secret)
        raise RuntimeError(msg) from None

    try:
        parsed = json.loads(raw_body)
    except ValueError as exc:
        raise RuntimeError(_redact_error_text(f"HTTP API returned invalid JSON: {exc}", secret)) from None

    if is_gemini_rest:
        candidates = parsed.get("candidates") or []
        if not candidates:
            raise RuntimeError("Gemini HTTP API returned no candidates")
        parts = ((candidates[0].get("content") or {}).get("parts")) or []
        text = "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict)).strip()
    else:
        choices = parsed.get("choices") or []
        if not choices:
            raise RuntimeError("OpenAI-compatible HTTP API returned no choices")
        msg_obj = choices[0].get("message") or {}
        text = str(msg_obj.get("content", "")).strip()

    if not text:
        raise RuntimeError("HTTP API returned empty text response")
    return text


def build_model_cascade(
    primary_model: str,
    primary_thinking: str,
    *,
    task_type: str = "research",
    has_files_or_diff: bool = False,
    has_attachments: bool = False,
    prompt_chars: int = 0,
    local_healthy: bool = False,
    api_available: bool = False,
    primary_pool: Optional[str] = None,
    cfg: Optional[Dict[str, Any]] = None,
) -> List[Tuple[str, str, str]]:
    """Build deduplicated ordered fallback cascade of (pool, model, thinking)."""
    config = cfg or {}
    cascade_enabled = bool(config.get("model_cascade_enabled", True))
    allow_local_heavy = bool(config.get("allow_local_heavy_fallback", False))
    local_model = str(config.get("local_llm_model", DEFAULT_LOCAL_LLM_MODEL) or DEFAULT_LOCAL_LLM_MODEL)
    local_max_chars = int(config.get("local_llm_max_chars", DEFAULT_LOCAL_LLM_MAX_CHARS))
    api_model = str(config.get("api_pool_model", "gemini-2.5-pro") or "gemini-2.5-pro")
    task_norm = (task_type or "research").strip().lower()
    has_attach = bool(has_files_or_diff or has_attachments)

    pm_norm = (primary_model or "4 Hydrogen").strip()
    pm_low = pm_norm.lower()
    pt_norm = (primary_thinking or "High").strip()

    pool_override = (primary_pool or "").strip().lower()
    if pool_override in ("local-llm", "http-api", "web-gemini"):
        eff_primary_pool = pool_override
    elif pm_low in _EXPLICIT_LOCAL_MODELS or pm_low == local_model.lower():
        eff_primary_pool = "local-llm"
    elif pm_low.startswith("gemini-") and api_available:
        eff_primary_pool = "http-api"
    else:
        eff_primary_pool = "web-gemini"

    if eff_primary_pool == "local-llm":
        primary_entry = (
            "local-llm",
            local_model if pm_low in ("local", "local-llm") else pm_norm,
            pt_norm or "Low",
        )
    elif eff_primary_pool == "http-api":
        primary_entry = ("http-api", pm_norm, pt_norm)
    else:
        primary_entry = ("web-gemini", pm_norm, pt_norm)

    raw_cascade: List[Tuple[str, str, str]] = [primary_entry]
    if not cascade_enabled:
        return raw_cascade

    local_ok_for_fallback = (
        local_healthy
        and not has_attach
        and prompt_chars <= local_max_chars
        and (allow_local_heavy or task_norm not in _HEAVY_TASK_TYPES)
    )

    if eff_primary_pool == "local-llm":
        raw_cascade.extend(
            [
                ("web-gemini", str(config.get("default_everyday_model", "4 Hydrogen")), str(config.get("default_everyday_thinking", "High"))),
                ("web-gemini", "4 Carbon", "High"),
                ("web-gemini", "Pro", "High"),
                ("web-gemini", "Fast", "Low"),
            ]
        )
        if api_available:
            raw_cascade.append(("http-api", api_model, "High"))
    elif eff_primary_pool == "http-api":
        raw_cascade.extend(
            [
                ("web-gemini", "4 Hydrogen", "High"),
                ("web-gemini", "4 Carbon", "High"),
                ("web-gemini", "Pro", "High"),
            ]
        )
        if local_ok_for_fallback:
            raw_cascade.append(("local-llm", local_model, "Low"))
    else:
        web_order = list(_CASCADE_WEB_MODELS)
        start_idx = next(
            (i for i, (m_name, _) in enumerate(web_order) if m_name.lower() == pm_low),
            None,
        )
        if start_idx is not None:
            for m_name, m_think in web_order[start_idx + 1 :]:
                raw_cascade.append(("web-gemini", m_name, m_think))
        else:
            for m_name, m_think in web_order:
                raw_cascade.append(("web-gemini", m_name, m_think))
        if api_available:
            raw_cascade.append(("http-api", api_model, "High"))
        if local_ok_for_fallback:
            raw_cascade.append(("local-llm", local_model, "Low"))

    deduped: List[Tuple[str, str, str]] = []
    seen: Set[Tuple[str, str]] = set()
    for pool_name, m_name, t_level in raw_cascade:
        key = (pool_name, m_name.strip().lower())
        if key in seen:
            continue
        seen.add(key)
        deduped.append((pool_name, m_name, t_level))
    return deduped


def _pick_healthy_accounts(
    bridge_root: Optional[Union[str, Path]],
    cfg: Dict[str, Any],
    *,
    has_attachments: bool,
    model: Optional[str] = None,
) -> List[Tuple[Optional[int], str]]:
    """Select healthy accounts ordered by lowest active load without mutating leases."""
    status = get_account_pool_status(bridge_root, cfg=cfg)
    rows = status.get("accounts") or []
    model_norm = (model or "").strip().lower()
    now = time.time()
    clean: List[Tuple[Tuple[int, int, int, int], Optional[int], str]] = []
    degraded: List[Tuple[Tuple[int, int, int, int], Optional[int], str]] = []
    for order_idx, row in enumerate(rows):
        st = row.get("status", "healthy")
        if st in ("auth_quarantined", "cooldown"):
            continue
        mc = row.get("model_cooldowns")
        if model_norm and isinstance(mc, dict) and float(mc.get(model_norm, 0.0) or 0.0) > now:
            continue
        key = (
            int(row.get("active_leases", 0)),
            int(row.get("active_heavy_leases", 0)),
            int(row.get("total_leases", 0)),
            order_idx,
        )
        pair = (row.get("account_index"), str(row.get("account_url", DEFAULT_GEMINI_URL)))
        if has_attachments and st == "upload_degraded":
            degraded.append((key, pair[0], pair[1]))
        else:
            clean.append((key, pair[0], pair[1]))
    chosen = clean if clean else degraded
    if not chosen:
        return resolve_account_urls(cfg)
    chosen.sort(key=lambda item: item[0])
    return [(item[1], item[2]) for item in chosen]


def select_execution_plan(
    *,
    prompt: str,
    task_type: str = "research",
    files: Optional[Sequence[str]] = None,
    diff: bool = False,
    total_attachment_bytes: int = 0,
    model: Optional[str] = None,
    thinking: Optional[str] = None,
    mode: str = "auto",
    source: str = "cli",
    bridge_root: Optional[Union[str, Path]] = None,
    cfg: Optional[Dict[str, Any]] = None,
    allow_live_probe: bool = True,
) -> ExecutionPlan:
    """Select primary RouteTarget, fallback cascade, and payload policies."""
    config = cfg or {}
    files_list = list(files) if files else []
    has_attachments = bool(files_list or diff or total_attachment_bytes > 0)
    prompt_text = prompt or ""
    prompt_chars = len(prompt_text)
    task_norm = (task_type or "research").strip().lower()
    mode_norm = (mode or "auto").strip().lower()

    inline_max_bytes = int(config.get("inline_payload_max_bytes", DEFAULT_INLINE_PAYLOAD_MAX_BYTES))
    reingest_max_chars = int(config.get("reingest_max_chars", DEFAULT_REINGEST_MAX_CHARS))
    local_model = str(config.get("local_llm_model", DEFAULT_LOCAL_LLM_MODEL) or DEFAULT_LOCAL_LLM_MODEL)
    local_url = str(config.get("local_llm_url", DEFAULT_LOCAL_LLM_URL) or DEFAULT_LOCAL_LLM_URL)
    local_ttl = float(config.get("local_llm_health_ttl_s", DEFAULT_LOCAL_HEALTH_TTL_S))

    if not has_attachments:
        attachment_mode = "none"
    elif total_attachment_bytes <= inline_max_bytes:
        attachment_mode = "all-inline"
    else:
        attachment_mode = "hybrid-single-bundle"

    if task_norm in _HEAVY_TASK_TYPES:
        default_model = str(config.get("default_heavy_model", "4 Neon"))
        default_thinking = str(config.get("default_heavy_thinking", "XHigh"))
    elif task_norm in _EXECUTION_TASK_TYPES:
        default_model = str(config.get("default_execution_model", "4 Hydrogen"))
        default_thinking = str(config.get("default_execution_thinking", "High"))
    else:
        default_model = str(config.get("default_everyday_model", "4 Hydrogen"))
        default_thinking = str(config.get("default_everyday_thinking", "High"))

    chosen_model = (model or default_model).strip()
    chosen_thinking = (thinking or default_thinking).strip()

    eligible_local, elig_reason = is_local_llm_eligible(
        prompt_text,
        task_type=task_norm,
        files=files_list,
        diff=diff,
        has_attachments=has_attachments,
        total_attachment_bytes=total_attachment_bytes,
        explicit_model=model,
        cfg=config,
    )
    need_local_probe = (
        mode_norm == "local-llm"
        or eligible_local
        or bool(config.get("model_cascade_enabled", True))
    )
    local_healthy = False
    local_fallbacks = config.get("local_llm_fallback_urls") or []
    local_key_env = str(config.get("local_llm_api_key_env") or "").strip() or None
    if need_local_probe:
        if local_fallbacks or local_key_env:
            local_healthy, local_info = probe_local_llm_with_fallbacks(
                local_url,
                fallback_urls=local_fallbacks if isinstance(local_fallbacks, (list, tuple)) else [],
                api_key_env=local_key_env,
                ttl_s=local_ttl,
                allow_live_probe=allow_live_probe,
            )
            if local_healthy and local_info.get("llm_url"):
                local_url = str(local_info["llm_url"])
        else:
            local_healthy, _ = probe_local_llm_cached(
                local_url,
                ttl_s=local_ttl,
                allow_live_probe=allow_live_probe,
            )

    api_available, api_info = check_http_api_available(config)
    healthy_accounts = _pick_healthy_accounts(
        bridge_root,
        config,
        has_attachments=(attachment_mode == "hybrid-single-bundle"),
        model=chosen_model,
    )
    primary_acct_idx, primary_acct_url = healthy_accounts[0]

    def _timeout_for(pool_name: str) -> int:
        if pool_name == "local-llm":
            return 30
        if pool_name == "http-api":
            return 120
        return 240 if task_norm in _HEAVY_TASK_TYPES else 180

    is_explicit_gemini_rest = bool(model and model.strip().lower().startswith("gemini-"))

    if mode_norm == "local-llm":
        eff_model = local_model if chosen_model.lower() in ("", "local", "local-llm", default_model.lower()) else chosen_model
        primary = RouteTarget(
            pool="local-llm",
            channel="local-llm",
            model=eff_model,
            thinking="Low",
            account_url=None,
            account_index=None,
            timeout_s=_timeout_for("local-llm"),
            inline_max_bytes=inline_max_bytes,
        )
        reason = f"explicit_mode_local_llm:{source}"
    elif mode_norm == "http-api":
        eff_model = model.strip() if model else str(api_info.get("model", "gemini-2.5-pro"))
        primary = RouteTarget(
            pool="http-api",
            channel="http-api",
            model=eff_model,
            thinking=chosen_thinking,
            account_url=None,
            account_index=None,
            timeout_s=_timeout_for("http-api"),
            inline_max_bytes=inline_max_bytes,
        )
        reason = f"explicit_mode_http_api:{source}"
    elif mode_norm in ("browser-harness", "cdp", "ego-browser", "bundle"):
        primary = RouteTarget(
            pool="web-gemini",
            channel=mode_norm,
            model=chosen_model,
            thinking=chosen_thinking,
            account_url=primary_acct_url,
            account_index=primary_acct_idx,
            timeout_s=_timeout_for("web-gemini"),
            inline_max_bytes=inline_max_bytes,
        )
        reason = f"explicit_mode_{mode_norm}:{source}"
    elif eligible_local and local_healthy:
        eff_model = local_model if (not model or model.strip().lower() in _EXPLICIT_LOCAL_MODELS) else model.strip()
        primary = RouteTarget(
            pool="local-llm",
            channel="local-llm",
            model=eff_model,
            thinking="Low",
            account_url=None,
            account_index=None,
            timeout_s=_timeout_for("local-llm"),
            inline_max_bytes=inline_max_bytes,
        )
        reason = f"auto_local_llm:{elig_reason}"
    elif api_available and (bool(config.get("prefer_http_api", False)) or is_explicit_gemini_rest):
        eff_model = model.strip() if model else str(api_info.get("model", "gemini-2.5-pro"))
        primary = RouteTarget(
            pool="http-api",
            channel="http-api",
            model=eff_model,
            thinking=chosen_thinking,
            account_url=None,
            account_index=None,
            timeout_s=_timeout_for("http-api"),
            inline_max_bytes=inline_max_bytes,
        )
        reason = f"auto_http_api:{source}"
    else:
        primary = RouteTarget(
            pool="web-gemini",
            channel="auto",
            model=chosen_model,
            thinking=chosen_thinking,
            account_url=primary_acct_url,
            account_index=primary_acct_idx,
            timeout_s=_timeout_for("web-gemini"),
            inline_max_bytes=inline_max_bytes,
        )
        reason = f"auto_web_gemini:{elig_reason}"

    cascade = build_model_cascade(
        primary.model,
        primary.thinking,
        task_type=task_norm,
        has_files_or_diff=has_attachments,
        has_attachments=has_attachments,
        prompt_chars=prompt_chars,
        local_healthy=local_healthy,
        api_available=api_available,
        primary_pool=primary.pool,
        cfg=config,
    )

    fallbacks: List[RouteTarget] = []
    if primary.pool == "web-gemini" and len(healthy_accounts) > 1:
        for alt_idx, alt_url in healthy_accounts[1:]:
            fallbacks.append(
                RouteTarget(
                    pool="web-gemini",
                    channel=primary.channel,
                    model=primary.model,
                    thinking=primary.thinking,
                    account_url=alt_url,
                    account_index=alt_idx,
                    timeout_s=_timeout_for("web-gemini"),
                    inline_max_bytes=inline_max_bytes,
                )
            )

    for c_pool, c_model, c_thinking in cascade[1:]:
        if c_pool == "web-gemini":
            acct_idx, acct_url = primary_acct_idx, primary_acct_url
            ch = mode_norm if mode_norm in ("browser-harness", "cdp", "ego-browser", "bundle") else "auto"
        else:
            acct_idx, acct_url = None, None
            ch = c_pool
        fallbacks.append(
            RouteTarget(
                pool=c_pool,
                channel=ch,
                model=c_model,
                thinking=c_thinking,
                account_url=acct_url,
                account_index=acct_idx,
                timeout_s=_timeout_for(c_pool),
                inline_max_bytes=inline_max_bytes,
            )
        )

    return ExecutionPlan(
        primary=primary,
        fallbacks=tuple(fallbacks),
        attachment_mode=attachment_mode,
        reingest_max_chars=reingest_max_chars,
        reason=reason,
    )


_SAFE_CACHE_KEY_RE = re.compile(r"^[a-f0-9]{16,128}$")
_ERROR_TEXT_PREFIXES = (
    "Error:",
    "ERROR:",
    "BridgeError:",
    "RuntimeError:",
    "WebRelayError:",
    "HTTP API error ",
    "HTTP API request failed",
)


def compute_response_cache_key(
    prompt: str,
    *,
    files_digest: str = "",
    task_type: str = "research",
    model_tier: str = "",
    preset: str = "",
) -> str:
    """Compute deterministic SHA-256 hex cache key for a prompt invocation."""
    import hashlib

    payload = {
        "v": 1,
        "prompt": (prompt or "").strip(),
        "files_digest": str(files_digest or "").strip(),
        "task_type": (task_type or "research").strip().lower(),
        "model_tier": (model_tier or "").strip().lower(),
        "preset": (preset or "").strip().lower(),
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _with_response_cache_lock(cache_dir: Path, fn: Any) -> Any:
    import fcntl

    cache_dir.mkdir(parents=True, exist_ok=True)
    lock_path = cache_dir / ".cache.lock"
    with open(lock_path, "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            return fn()
        finally:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass


def _is_cacheable_response(result_md: str, meta: Optional[Dict[str, Any]]) -> bool:
    text = str(result_md or "")
    if not text.strip():
        return False
    if text.lstrip().startswith(_ERROR_TEXT_PREFIXES):
        return False
    if isinstance(meta, dict):
        if meta.get("error") or meta.get("ok") is False:
            return False
        status = meta.get("status")
        if status is not None and str(status).strip().upper() not in ("", "OK", "SUCCESS", "CACHED"):
            return False
    return True


def lookup_response_cache(
    bridge_root: Optional[Union[str, Path]],
    cache_key: str,
    *,
    ttl_s: float = DEFAULT_RESPONSE_CACHE_TTL_S,
) -> Optional[Dict[str, Any]]:
    """Lookup cached response JSON under <bridge_root>/00_STATE/response_cache/<key>.json."""
    if bridge_root is None or float(ttl_s) <= 0:
        return None
    key = (cache_key or "").strip().lower()
    if not _SAFE_CACHE_KEY_RE.fullmatch(key):
        return None
    cache_dir = Path(bridge_root) / "00_STATE" / "response_cache"
    entry_path = cache_dir / f"{key}.json"
    if not entry_path.is_file():
        return None

    def _read() -> Optional[Dict[str, Any]]:
        if not entry_path.is_file():
            return None
        try:
            raw = json.loads(entry_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            try:
                entry_path.unlink()
            except OSError:
                pass
            return None
        if not isinstance(raw, dict):
            return None
        result_md = str(raw.get("result_md") or "")
        if not result_md.strip():
            return None
        now = time.time()
        try:
            created_at = float(raw.get("created_at", 0.0))
            expires_at = float(raw.get("expires_at", created_at + float(ttl_s)))
        except (TypeError, ValueError):
            return None
        if now > expires_at or (now - created_at) > float(ttl_s):
            try:
                entry_path.unlink()
            except OSError:
                pass
            return None
        out = dict(raw)
        out["cache_hit"] = True
        out["age_s"] = round(max(0.0, now - created_at), 3)
        out["cache_path"] = str(entry_path)
        return out

    try:
        return _with_response_cache_lock(cache_dir, _read)
    except OSError:
        return None


def store_response_cache(
    bridge_root: Optional[Union[str, Path]],
    cache_key: str,
    *,
    result_md: str,
    meta: Optional[Dict[str, Any]] = None,
    ttl_s: float = DEFAULT_RESPONSE_CACHE_TTL_S,
    max_entries: int = DEFAULT_RESPONSE_CACHE_MAX_ENTRIES,
) -> Optional[Path]:
    """Store non-empty, non-error response in TTL cache and prune expired/oldest entries."""
    if bridge_root is None or float(ttl_s) <= 0:
        return None
    key = (cache_key or "").strip().lower()
    if not _SAFE_CACHE_KEY_RE.fullmatch(key):
        return None
    if not _is_cacheable_response(result_md, meta):
        return None

    ttl_val = float(ttl_s)
    cap = max(1, int(max_entries))
    cache_dir = Path(bridge_root) / "00_STATE" / "response_cache"
    entry_path = cache_dir / f"{key}.json"

    def _write_and_prune() -> Path:
        now = time.time()
        payload: Dict[str, Any] = {
            "version": 1,
            "cache_key": key,
            "created_at": now,
            "expires_at": now + ttl_val,
            "ttl_s": ttl_val,
            "result_md": str(result_md),
            "meta": dict(meta) if isinstance(meta, dict) else {},
        }
        _atomic_write_json(entry_path, payload)

        live: List[Tuple[float, Path]] = []
        for cand in cache_dir.glob("*.json"):
            try:
                raw = json.loads(cand.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    cand.unlink()
                    continue
                c_at = float(raw.get("created_at", 0.0))
                e_at = float(raw.get("expires_at", c_at + ttl_val))
                if now > e_at:
                    cand.unlink()
                    continue
                live.append((c_at, cand))
            except (OSError, ValueError, TypeError):
                try:
                    cand.unlink()
                except OSError:
                    pass

        if len(live) > cap:
            live.sort(key=lambda item: item[0])
            excess = len(live) - cap
            removed = 0
            for _, old_path in live:
                if removed >= excess:
                    break
                if old_path == entry_path:
                    continue
                try:
                    old_path.unlink()
                    removed += 1
                except OSError:
                    pass
        return entry_path

    try:
        return _with_response_cache_lock(cache_dir, _write_and_prune)
    except OSError:
        return None
