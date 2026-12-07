#!/usr/bin/env python3
"""Telemetry, Before/After AGY token-saving attribution, and X/HTML exporters.

All persisted telemetry, frozen baselines, reports, X thread drafts, and HTML
dashboards strip personal emails and local host paths and contain zero emojis.
"""
from __future__ import annotations

import base64
import contextlib
import functools
import html
import json
import os
import re
import stat
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Set, Tuple, Union

try:
    import fcntl  # type: ignore[import-not-found]
except ImportError:
    fcntl = None  # type: ignore[assignment]

from _bridge_util import (
    _atomic_write_json, _atomic_write_text, _fmt_int, _local_today_str,
    _resolve_funnel_max_archives, _resolve_funnel_max_bytes, _rotate_funnel_if_needed,
    _utc_now_iso, classify_task_scenario as _classify_analytics_scenario,
    iter_jsonl as _iter_jsonl_stream, uuid4_str,
)

ANALYTICS_VERSION = "1.0.0"
DEFAULT_BRIDGE_ROOT = Path("~/.local/share/agy-gemini-bridge/bridge_work")
DEFAULT_USAGE_JSON_PATH = Path("~/.gemini/antigravity-cli/usage_stats_latest.json")
DEFAULT_USAGE_BY_DAY_MD_PATH = Path("~/.gemini/antigravity-cli/usage_stats_by_day_latest.md")
DEFAULT_USAGE_PRICING_PATH = Path("~/.gemini/antigravity-cli/usage_pricing.json")
DEFAULT_HTML_OUT_PATH = Path("~/.gemini/antigravity-cli/delivery_reports/agy_bridge_analytics_latest.html")

PRICING_RATES_PER_1M: Dict[str, Dict[str, float]] = {
    "hydrogen": {"uncached_input": 1.5, "cache_read_input": 0.075, "output": 7.5},
    "carbon": {"uncached_input": 2.0, "cache_read_input": 0.10, "output": 10.0},
    "neon": {"uncached_input": 3.0, "cache_read_input": 0.15, "output": 15.0},
    "opus_5_5": {"uncached_input": 4.0, "cache_read_input": 0.20, "output": 20.0},
}
_PRICING_KEY_ALIASES = {"gemini-4-hydrogen": "hydrogen", "gemini-4-carbon": "carbon", "gemini-4-neon": "neon", "claude-opus-5-5": "opus_5_5", "opus-5-5": "opus_5_5"}

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_HOST_PATH_PREFIXES = r"(?:/home|/public|/tmp|/Users|/root|/var|/opt|/mnt|/run/user)"
_HOST_PATH_RE = re.compile(rf"(?:{_HOST_PATH_PREFIXES}|~)(?:/[^\s\"'`<>|;,)\]]*)+/?|{_HOST_PATH_PREFIXES}/?")
_REPO_HOST_PREFIX_RE = re.compile(r"^(?:/home/[^/]+|/Users/[^/]+|/run/user/[^/]+|/root|/public|/tmp|/var|/opt|/mnt|~)(?:/|$)")
_CJK_CHAR_RE = re.compile(r"[\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]")
_EMOJI_RE = re.compile("[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF\U0000FE0F]", flags=re.UNICODE)
_SUBTOTAL_MARKER = "当日小计"
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_UTC_Z_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

_LIFECYCLE_STAGE_PRIORITY = {"collect": 4, "submit": 3, "relay": 2, "pack": 1}
_BRIDGE_RUN_STATUS_PRIORITY = {"complete": 4, "ok": 4, "partial": 3, "error": 2, "start": 1, "queued": 1}

READINESS_MIN_COVERAGE_DAYS, READINESS_MIN_ACTIVE_DAYS, READINESS_MIN_ELIGIBLE, READINESS_MIN_WOULD_DENY = 14, 7, 100, 30
READINESS_MAX_UNKNOWN_WIDTH_RATE, READINESS_MIN_MATURED_EPISODES, READINESS_MIN_COLLECTION_RATE = 0.01, 30, 0.98
READINESS_MIN_APPLICABLE_AUDITS, READINESS_MAX_UNCOLLECTED_RATE, BRIDGE_MATURE_SECONDS = 30, 0.02, 120.0
DEFAULT_FUNNEL_MAX_BYTES, DEFAULT_FUNNEL_MAX_ARCHIVES = 15 * 1024 * 1024, 5

_LINE_SANITIZE_TRIGGERS = ("@", "/home", "/Users", "/public", "/tmp", "/root", "/var", "/opt", "/mnt", "/run/user", "~/", "\\u", "\\/")
_JSON_DECODE = json.JSONDecoder().decode
_CANONICAL_REASONS = ("read-budget", "heavy", "everyday", "near_miss")
_CANONICAL_ROLES = ("4 Neon", "4 Hydrogen", "4 Carbon")
_READ_BUDGET_REASONS = frozenset({"large_file_budget_reached", "cumulative_budget_soft", "cumulative_budget_reached", "read-budget", "read_budget"})
_USAGE_READ_BUDGET_REASONS = frozenset({"large_file_budget_reached", "cumulative_budget_soft", "cumulative_budget_reached"})
_TRIGGER_ACTIONS = frozenset({"nudge", "would_deny", "deny"})

_FUNNEL_CACHE_FILENAME, _FUNNEL_BUCKETS_CACHE_FILENAME, _FUNNEL_ROWS_CACHE_FILENAME = ".guard_funnel_cache.v1.json", ".guard_funnel_cache.v1.buckets.json", ".guard_funnel_cache.v1.rows.json"
_FUNNEL_CACHE_VERSION, _FUNNEL_SNAPSHOT_LIMIT, _BLOOM_K = 3, 16, 5
_FUNNEL_SNAP_MEM: Dict[Tuple[str, str], Tuple[Any, Any, Optional[float], bool, str, Dict[str, Any]]] = {}
_VALID_DATES_CACHE: Set[str] = set()


def _is_valid_date_str(s: Any) -> bool:
    if type(s) is not str or len(s) != 10: return False
    if s in _VALID_DATES_CACHE: return True
    if _DATE_RE.match(s):
        if len(_VALID_DATES_CACHE) < 1024: _VALID_DATES_CACHE.add(s)
        return True
    return False


def _strip_emojis(text: str) -> str:
    return _EMOJI_RE.sub("", text)


def sanitize_telemetry_text(text: str) -> str:
    """Strip personal emails, host paths, and emojis."""
    if not text:
        return ""
    return _strip_emojis(_HOST_PATH_RE.sub("[REDACTED_PATH]", _EMAIL_RE.sub("[REDACTED_EMAIL]", str(text))))


@functools.lru_cache(maxsize=256)
def sanitize_repo_name(repo_name: str) -> str:
    """Return an anonymized basename-only repository identifier."""
    if not repo_name:
        return ""
    raw = _strip_emojis(_EMAIL_RE.sub("", str(repo_name).strip().replace("\\", "/"))).strip()
    if not raw:
        return ""
    m = _REPO_HOST_PREFIX_RE.match(raw)
    rem = raw[m.end() :] if m else _HOST_PATH_RE.sub("", raw)
    parts = [p for p in _HOST_PATH_RE.sub("", rem).split("/") if p and p not in (".", "..")]
    base = _strip_emojis(_EMAIL_RE.sub("", parts[-1] if parts else "")).strip()
    return "unknown" if (not base or base.lower() in {"home", "users", "public", "tmp", "root", "var", "opt", "mnt", "run", "~"}) else base


def _sanitize_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return sanitize_telemetry_text(obj)
    if isinstance(obj, list):
        return [_sanitize_obj(item) for item in obj]
    if isinstance(obj, dict):
        return {sanitize_telemetry_text(str(k)): _sanitize_obj(v) for k, v in obj.items()}
    return obj


def _needs_line_sanitize(raw_line: str) -> bool:
    """Return True only when a raw JSONL line may contain emails, host paths, or emojis."""
    return any(t in raw_line for t in _LINE_SANITIZE_TRIGGERS) or (not raw_line.isascii() and _EMOJI_RE.search(raw_line) is not None)


def estimate_tokens(text: str) -> int:
    """Estimate token count for mixed CJK (~1.5/char) + non-CJK (~1/3.6 chars)."""
    if not text:
        return 0
    cjk = len(_CJK_CHAR_RE.findall(text))
    return max(1, int(round(cjk * 1.5 + (len(text) - cjk) / 3.6)))


def resolve_canonical_bridge_root(cli_root: Optional[Union[str, Path]] = None) -> Path:
    """Resolve canonical bridge_work root: cli_root > AGY_GEMINI_BRIDGE_ROOT > AGY_BRIDGE_ROOT > default."""
    if cli_root is not None and str(cli_root).strip():
        return Path(str(cli_root).strip()).expanduser().resolve()
    for env_key in ("AGY_GEMINI_BRIDGE_ROOT", "AGY_BRIDGE_ROOT"):
        if (val := os.environ.get(env_key, "").strip()):
            return Path(val).expanduser().resolve()
    return DEFAULT_BRIDGE_ROOT.expanduser().resolve()


def resolve_telemetry_dir(bridge_root: Path) -> Path:
    """Resolve the telemetry directory from AGY_BRIDGE_TELEMETRY_DIR or bridge_root."""
    if (env_val := os.environ.get("AGY_BRIDGE_TELEMETRY_DIR", "").strip()):
        return Path(env_val).expanduser().resolve()
    root_path = Path(bridge_root).expanduser().resolve()
    if root_path == DEFAULT_BRIDGE_ROOT.expanduser().resolve() and (def_env := os.environ.get("AGY_BRIDGE_DEFAULT_TELEMETRY_DIR", "").strip()):
        return Path(def_env).expanduser().resolve()
    return root_path.parent / "telemetry"


def _guard_pytest_prod_telemetry_write(target_path: Path) -> None:
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        return
    prod_dir = (Path.home() / ".local" / "share" / "agy-gemini-bridge" / "telemetry").resolve()
    resolved = Path(target_path).expanduser().resolve()
    if resolved == prod_dir or prod_dir in resolved.parents:
        raise RuntimeError("Refusing to write production telemetry during pytest; redirect via tmp_path or AGY_BRIDGE_TELEMETRY_DIR")


def load_pricing_rates(pricing_path: Optional[Path] = None) -> Dict[str, Dict[str, float]]:
    """Load default AGY pricing rates with fail-safe override from usage_pricing.json."""
    rates = {k: dict(v) for k, v in PRICING_RATES_PER_1M.items()}
    target = Path(pricing_path).expanduser() if pricing_path is not None else DEFAULT_USAGE_PRICING_PATH.expanduser()
    if not isinstance((raw := _read_json_dict_safe(target)), dict): return rates
    for raw_key, val in raw.items():
        k_norm = str(raw_key).strip().lower()
        canon, parsed = _PRICING_KEY_ALIASES.get(k_norm, k_norm), None
        try:
            if isinstance(val, (list, tuple)) and len(val) == 3:
                parsed = {"uncached_input": float(val[0]), "cache_read_input": float(val[1]), "output": float(val[2])}
            elif isinstance(val, dict) and "uncached_input" in val and "output" in val:
                parsed = {"uncached_input": float(val["uncached_input"]), "cache_read_input": float(val.get("cache_read_input", val.get("cache_read", 0.0))), "output": float(val["output"])}
        except (TypeError, ValueError): parsed = None
        if parsed is not None:
            rates[canon] = parsed
            if k_norm != canon: rates[k_norm] = dict(parsed)
    return rates


def _match_model_pricing_key(web_model: str, channel: str = "", pool: str = "", pricing_rates: Optional[Dict[str, Dict[str, float]]] = None) -> Optional[str]:
    ch_l, pool_l, wm_l = str(channel or "").strip().lower(), str(pool or "").strip().lower(), str(web_model or "").strip().lower()
    if ch_l in ("local-llm", "local_llm") or pool_l == "local-llm" or not wm_l or wm_l in ("auto", "unspecified") or "local" in wm_l or "qwen" in wm_l:
        return None
    rates = pricing_rates if pricing_rates is not None else PRICING_RATES_PER_1M
    if wm_l in rates:
        return wm_l
    if wm_l in _PRICING_KEY_ALIASES and _PRICING_KEY_ALIASES[wm_l] in rates:
        return _PRICING_KEY_ALIASES[wm_l]
    for tok, key in (("neon", "neon"), ("hydrogen", "hydrogen"), ("carbon", "carbon"), ("opus", "opus_5_5")):
        if tok in wm_l and key in rates:
            return key
    return next((c for c in sorted(rates, key=len, reverse=True) if wm_l.startswith(c)), None)


def _compute_cost_equivalents(
    direct_tokens_saved: int, *, raw_input_tokens: int = 0, condensed_result_tokens: int = 0,
    web_model: str = "", channel: str = "", pool: str = "", pricing_rates: Optional[Dict[str, Dict[str, float]]] = None,
) -> Dict[str, float]:
    rates = pricing_rates if pricing_rates is not None else load_pricing_rates()
    tokens_m = max(0, int(direct_tokens_saved)) / 1e6
    mkey = _match_model_pricing_key(web_model, channel=channel, pool=pool, pricing_rates=rates)
    mr = rates.get(mkey) if mkey else None
    api_cost = round(max(0, int(raw_input_tokens)) / 1e6 * mr["uncached_input"] + max(0, int(condensed_result_tokens)) / 1e6 * mr["output"], 6) if mr else 0.0
    return {"api_equiv_cost_usd": api_cost, **{f"{k}_equiv_usd_1x": round(tokens_m * rates[f]["uncached_input"], 6) for k, f in (("hydrogen", "hydrogen"), ("carbon", "carbon"), ("neon", "neon"), ("opus", "opus_5_5"))}}


_WEB_MODEL_CANONICAL_MAP = {
    "neon\n\u9ad8": "4 Neon", "neon": "4 Neon", "4 neon": "4 Neon",
    "hydrogen\n\u9ad8": "4 Hydrogen", "hydrogen": "4 Hydrogen", "4 hydrogen": "4 Hydrogen",
    "carbon\n\u4f4e": "4 Carbon", "carbon": "4 Carbon", "4 carbon": "4 Carbon",
    "\u81ea\u52a8": "auto", "auto": "auto",
}


def canonicalize_web_model(raw: Any) -> Tuple[str, Optional[str]]:
    """Normalize web_model strings to canonical labels and preserve differing raw value."""
    raw_clean = sanitize_telemetry_text(str(raw if raw is not None else "").strip())
    if not raw_clean:
        return "", None
    lines = [p.strip() for p in raw_clean.replace("\r\n", "\n").splitlines() if p.strip()]
    canon = _WEB_MODEL_CANONICAL_MAP.get("\n".join(lines).lower()) or (lines and _WEB_MODEL_CANONICAL_MAP.get(lines[0].lower())) or (" ".join(lines) if lines else " ".join(raw_clean.split()))
    return canon, (raw_clean if canon != raw_clean else None)


def _sanitize_md_table_cell(value: Any, *, code: bool = False) -> str:
    text = " ".join(str(value if value is not None else "").replace("\r\n", "\n").replace("\r", "\n").split())
    return (text.replace("`", "'") if code else text).replace("|", r"\|")


def normalize_role_label(model_or_role: Any) -> str:
    """Normalize model or role label to canonical 3-tier role name when recognizable."""
    raw = sanitize_telemetry_text(str(model_or_role or "").strip())
    if not raw:
        return "unspecified"
    low = raw.lower()
    if low in ("auto", "\u81ea\u52a8"):
        return "auto"
    return next((lbl for tok, lbl in (("neon", "4 Neon"), ("hydrogen", "4 Hydrogen"), ("carbon", "4 Carbon")) if tok in low), raw)


def _append_telemetry_record(
    telemetry_dir: Path, filename: str, event: Dict[str, Any],
    str_fields: Sequence[Tuple[str, Optional[str]]], int_fields: Sequence[Tuple[str, Optional[int]]],
    *, rotate_funnel: bool = False,
) -> Dict[str, Any]:
    for key, val in str_fields:
        if val is not None and str(val).strip():
            event[key] = sanitize_telemetry_text(str(val).strip())
    for key, val in int_fields:
        if val is not None and not isinstance(val, bool):
            with contextlib.suppress(TypeError, ValueError):
                event[key] = max(0, int(val))
    target = telemetry_dir / filename
    _guard_pytest_prod_telemetry_write(target)
    telemetry_dir.mkdir(parents=True, exist_ok=True)
    line = json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n"
    if rotate_funnel:
        lock_fd = os.open(str(telemetry_dir / ".guard_funnel.lock"), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try: os.chmod(telemetry_dir / ".guard_funnel.lock", 0o600)
            except OSError: return event
            if fcntl is not None: fcntl.flock(lock_fd, fcntl.LOCK_EX)
            try:
                _rotate_funnel_if_needed(target, _resolve_funnel_max_bytes(), _resolve_funnel_max_archives())
                with open(target, "a", encoding="utf-8") as fh:
                    fh.write(line); fh.flush(); os.fsync(fh.fileno())
            finally:
                if fcntl is not None: fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)
    else:
        with open(target, "a", encoding="utf-8") as fh:
            if fcntl is not None: fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                fh.write(line); fh.flush(); os.fsync(fh.fileno())
            finally:
                if fcntl is not None: fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    return event


def record_bridge_run_event(
    bridge_root: Optional[Path] = None, *, status: str, role: str = "", model: str = "", thinking: str = "",
    task_type: str = "", task_id: Optional[str] = None, channel: Optional[str] = None, trigger_id: Optional[str] = None,
    decision_id: Optional[str] = None, elapsed_ms: Optional[int] = None, slot_id: Optional[int] = None,
    queue_wait_ms: Optional[int] = None, local_llm_tokens_est: Optional[int] = None, pool: Optional[str] = None,
    account_index: Optional[int] = None, cascade_hops: Optional[int] = None, reingest_saved_tokens_est: Optional[int] = None,
    preset: Optional[str] = None, synthetic: bool = False, note: str = "",
) -> Dict[str, Any]:
    """Append a Schema v2 bridge_run correlation event atomically to guard_funnel.jsonl."""
    t_dir = resolve_telemetry_dir(bridge_root if bridge_root is not None else resolve_canonical_bridge_root())
    now_iso = _utc_now_iso()
    event: Dict[str, Any] = {
        "schema_version": 2, "event_id": uuid4_str(), "ts": now_iso, "ts_utc": now_iso, "date_local": _local_today_str(),
        "event": "bridge_run", "event_type": "bridge_run",
        "status": sanitize_telemetry_text(str(status or "start").strip().lower()) or "start",
        "role": normalize_role_label(role or model), "model": sanitize_telemetry_text(str(model or "").strip()),
        "thinking": sanitize_telemetry_text(str(thinking or "").strip()), "task_type": sanitize_telemetry_text(str(task_type or "").strip()),
        "synthetic": bool(synthetic),
    }
    return _append_telemetry_record(
        t_dir, "guard_funnel.jsonl", event,
        (("trigger_id", trigger_id), ("decision_id", decision_id), ("last_decision_id", decision_id), ("task_id", task_id), ("channel", channel), ("note", note), ("pool", pool), ("preset", preset)),
        (("elapsed_ms", elapsed_ms), ("local_llm_tokens_est", local_llm_tokens_est), ("account_index", account_index), ("cascade_hops", cascade_hops), ("reingest_saved_tokens_est", reingest_saved_tokens_est), ("slot_id", slot_id), ("queue_wait_ms", queue_wait_ms)),
        rotate_funnel=True,
    )


def record_event(
    bridge_root: Path, *, event_type: str, task_id: str, task_type: str = "", repo_name: str = "", channel: str = "",
    web_model: str = "", thinking_level: str = "", raw_input_bytes: int = 0, raw_input_tokens_est: int = 0,
    condensed_result_bytes: int = 0, condensed_result_tokens_est: int = 0, latency_s: float = 0.0, status: str = "ok",
    synthetic: bool = False, note: str = "", trigger_id: Optional[str] = None, decision_id: Optional[str] = None,
    role: Optional[str] = None, input_scope: str = "", prompt_tokens_est: int = 0, bundle_tokens_est: int = 0,
    session_hash: Optional[str] = None, offload_id: Optional[str] = None, attempt_id: Optional[str] = None,
    slot_id: Optional[int] = None, queue_wait_ms: Optional[int] = None, local_llm_tokens_est: Optional[int] = None,
    pool: Optional[str] = None, account_index: Optional[int] = None, cascade_hops: Optional[int] = None,
    reingest_saved_tokens_est: Optional[int] = None, preset: Optional[str] = None,
) -> Dict[str, Any]:
    """Append an anonymized offload telemetry event atomically to offload_events.jsonl."""
    raw_b, raw_t = max(0, int(raw_input_bytes)), max(0, int(raw_input_tokens_est))
    cond_b, cond_t = max(0, int(condensed_result_bytes)), max(0, int(condensed_result_tokens_est))
    prompt_t, bundle_t = max(0, int(prompt_tokens_est)), max(0, int(bundle_tokens_est))
    direct_saved = max(0, raw_t - cond_t)
    canon_model, raw_model = canonicalize_web_model(web_model)
    clean_ch = sanitize_telemetry_text(str(channel).strip())
    clean_pool = sanitize_telemetry_text(str(pool).strip()) if pool is not None else ""
    cost_eq = _compute_cost_equivalents(direct_saved, raw_input_tokens=raw_t, condensed_result_tokens=cond_t, web_model=canon_model, channel=clean_ch, pool=clean_pool)
    event: Dict[str, Any] = {
        "schema_version": ANALYTICS_VERSION, "ts_utc": _utc_now_iso(), "date_local": _local_today_str(),
        "event_type": sanitize_telemetry_text(str(event_type).strip()), "task_id": sanitize_telemetry_text(str(task_id).strip()),
        "task_type": sanitize_telemetry_text(str(task_type).strip()), "repo_name": sanitize_repo_name(repo_name),
        "channel": clean_ch, "web_model": canon_model, "thinking_level": sanitize_telemetry_text(str(thinking_level).strip()),
        "raw_input_bytes": raw_b, "raw_input_tokens_est": raw_t, "condensed_result_bytes": cond_b, "condensed_result_tokens_est": cond_t,
        "compression_ratio": round(raw_t / max(1, cond_t), 2) if cond_t > 0 else 0.0,
        "direct_tokens_saved_est": direct_saved, **cost_eq, "latency_s": round(max(0.0, float(latency_s)), 3),
        "status": sanitize_telemetry_text(str(status).strip() or "ok"), "synthetic": bool(synthetic), "note": sanitize_telemetry_text(str(note).strip()),
        "telemetry_mismatch": bool((raw_b > 0 and raw_t == 0) or (raw_b > 4096 and raw_b > max(1, raw_t) * 20)),
    }
    if raw_model: event["web_model_raw"] = raw_model
    if input_scope: event["input_scope"] = sanitize_telemetry_text(str(input_scope).strip())
    if prompt_t > 0: event["prompt_tokens_est"] = prompt_t
    if bundle_t > 0: event["bundle_tokens_est"] = bundle_t
    if role is not None and str(role).strip(): event["role"] = normalize_role_label(role)
    env_res = tuple((fn, os.environ.get(ek) if rv is None else rv) for fn, rv, ek in (("trigger_id", trigger_id, "AGY_BRIDGE_TRIGGER_ID"), ("decision_id", decision_id, "AGY_BRIDGE_DECISION_ID"), ("session_hash", session_hash, "AGY_BRIDGE_SESSION_HASH"), ("offload_id", offload_id, "AGY_BRIDGE_OFFLOAD_ID"), ("attempt_id", attempt_id, "AGY_BRIDGE_ATTEMPT_ID")))
    return _append_telemetry_record(
        resolve_telemetry_dir(bridge_root), "offload_events.jsonl", event, env_res + (("pool", pool), ("preset", preset)),
        (("local_llm_tokens_est", local_llm_tokens_est), ("account_index", account_index), ("cascade_hops", cascade_hops), ("reingest_saved_tokens_est", reingest_saved_tokens_est), ("slot_id", slot_id), ("queue_wait_ms", queue_wait_ms)),
    )


record_offload_event = record_event


def _parse_num_cell(cell: str, as_float: bool = False) -> Union[int, float]:
    m = re.search(r"-?\d+(?:\.\d+)?" if as_float else r"-?\d+", cell.replace("*", "").replace(",", "").replace("$", "").replace("%", "").strip())
    return (float(m.group(0)) if as_float else int(m.group(0))) if m else (0.0 if as_float else 0)


def _parse_scaled_tokens(cell: str) -> int:
    m = re.search(r"(-?\d+(?:\.\d+)?)\s*([KMB]?)", cell.replace("*", "").replace(",", "").strip().upper())
    return int(round(float(m.group(1)) * {"": 1.0, "K": 1e3, "M": 1e6, "B": 1e9}.get(m.group(2), 1.0))) if m else 0


def parse_usage_by_day_markdown(md_path: Path) -> List[Dict[str, Any]]:
    """Parse daily subtotal rows from usage_stats_by_day_latest.md."""
    if not md_path.is_file(): return []
    by_date: Dict[str, Dict[str, Any]] = {}
    for raw_line in md_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line.startswith("|") or _SUBTOTAL_MARKER not in line or len(cells := [c.strip() for c in line.strip("|").split("|")]) < 10: continue
        if not _DATE_RE.match(dstr := cells[0].replace("*", "").strip()): continue
        steps, c_drop = int(_parse_num_cell(cells[2])), cells[3].replace("*", "").replace(",", "").strip()
        if (m := re.search(r"(\d+)\s*\(\s*([\d.]+)%\s*\)\s*/\s*[^\d]*(\d+)", c_drop)):
            mid_z, mid_pct, cold_z = int(m.group(1)), float(m.group(2)), int(m.group(3))
        else:
            nums = re.findall(r"\d+(?:\.\d+)?", c_drop)
            mid_z, mid_pct, cold_z = (int(float(nums[0])) if nums else 0), (float(nums[1]) if len(nums) > 1 else 0.0), (int(float(nums[2])) if len(nums) > 2 else 0)
        avg_in, cache_r, uncached, out_tok = _parse_scaled_tokens(cells[4]), int(_parse_num_cell(cells[5])), int(_parse_num_cell(cells[6])), int(_parse_num_cell(cells[7]))
        tot_in = cache_r + uncached
        if avg_in <= 0 and steps > 0 and tot_in > 0: avg_in = int(round(tot_in / steps))
        by_date[dstr] = {
            "date": dstr, "steps": steps, "mid_zero_steps": mid_z, "mid_zero_rate_pct": round(mid_pct, 2),
            "cold_zero_steps": cold_z, "avg_input_per_step": avg_in, "cache_read_tokens": cache_r,
            "uncached_input_tokens": uncached, "total_input_tokens": tot_in, "output_tokens": out_tok,
            "cache_hit_rate_pct": round(float(_parse_num_cell(cells[8], True)), 2), "est_cost_usd": round(float(_parse_num_cell(cells[9], True)), 2),
        }
    return [by_date[d] for d in sorted(by_date)]


def _extract_usage_summary(usage_data: Dict[str, Any]) -> Tuple[str, str, Dict[str, Any], List[Dict[str, Any]]]:
    gen_at = str(usage_data.get("generated_at") or "").strip()
    bdate = gen_at[:10] if len(gen_at) >= 10 and _DATE_RE.match(gen_at[:10]) else _local_today_str()
    src = usage_data.get("summary") if isinstance(usage_data.get("summary"), dict) else {}
    steps, tot_in, unc, cr = int(src.get("steps") or 0), int(src.get("total_input_tokens") or 0), int(src.get("uncached_input_tokens") or 0), int(src.get("cache_read_tokens") or 0)
    if tot_in <= 0 and (unc > 0 or cr > 0): tot_in = unc + cr
    summary = {"steps": steps, "avg_input_per_step": int(src.get("avg_input_per_step") or (round(tot_in / steps) if steps > 0 else 0)), "total_input_tokens": tot_in, "uncached_input_tokens": unc, "cache_read_tokens": cr, "output_tokens": int(src.get("output_tokens") or 0), "cache_hit_rate_pct": round(float(src.get("cache_hit_rate_pct") or 0.0), 2), "est_cost_usd": round(float(src.get("est_cost_usd") or 0.0), 4), "cache_drop_waste_usd": round(float(src.get("cache_drop_waste_usd") or 0.0), 4), "cold_zero_steps": int(src.get("cold_zero_steps") or 0), "mid_zero_steps": int(src.get("mid_zero_steps") or 0), "mid_zero_rate_pct": round(float(src.get("mid_zero_rate_pct") or 0.0), 2)}
    models = [{"model": mn, "steps": int(r.get("steps") or 0), "avg_input_per_step": int(r.get("avg_input_per_step") or 0), "total_input_tokens": int(r.get("total_input_tokens") or 0), "cache_hit_rate_pct": round(float(r.get("cache_hit_rate_pct") or 0.0), 2), "est_cost_usd": round(float(r.get("est_cost_usd") or 0.0), 4), "cache_drop_waste_usd": round(float(r.get("cache_drop_waste_usd") or 0.0), 4)} for r in (usage_data.get("rows") or []) if isinstance(r, dict) and (mn := sanitize_telemetry_text(str(r.get("model") or "").strip()))]
    return gen_at, bdate, summary, models


def _resolve_usage_paths(usage_json_path: Optional[Path], usage_by_day_md_path: Optional[Path]) -> Tuple[Path, Path]:
    return (Path(usage_json_path).expanduser() if usage_json_path is not None else DEFAULT_USAGE_JSON_PATH.expanduser(), Path(usage_by_day_md_path).expanduser() if usage_by_day_md_path is not None else DEFAULT_USAGE_BY_DAY_MD_PATH.expanduser())


def _read_json_dict_safe(path: Path) -> Optional[Dict[str, Any]]:
    try:
        if not path.is_file(): return None
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError): return None


def _build_baseline_dict(json_p: Path, md_p: Path, *, frozen_at_utc: Optional[str]) -> Dict[str, Any]:
    usage_data = _read_json_dict_safe(json_p) or {}
    gen_at, b_date, summary, models_summary = _extract_usage_summary(usage_data)
    daily_totals = parse_usage_by_day_markdown(md_p)
    if not gen_at and daily_totals: b_date = daily_totals[-1]["date"]
    if summary["steps"] == 0 and daily_totals:
        agg = _aggregate_daily_rows(daily_totals)
        summary.update({"steps": agg["total_steps"], "avg_input_per_step": int(round(agg["avg_input_per_step"] or 0)), "total_input_tokens": agg["total_input_tokens"], "uncached_input_tokens": agg["total_uncached_input_tokens"], "cache_read_tokens": agg["total_cache_read_tokens"], "output_tokens": agg["total_output_tokens"], "cache_hit_rate_pct": agg["cache_hit_rate_pct"] or 0.0, "est_cost_usd": round(agg["total_cost_usd"], 4), "cold_zero_steps": agg["total_cold_zero_steps"], "mid_zero_steps": agg["total_mid_zero_steps"], "mid_zero_rate_pct": agg["mid_zero_rate_pct"] or 0.0})
    return _sanitize_obj({"schema_version": ANALYTICS_VERSION, "frozen_at_utc": frozen_at_utc, "baseline_date": b_date, "generated_at": sanitize_telemetry_text(gen_at), "timezone": sanitize_telemetry_text(str(usage_data.get("timezone") or "UTC+08:00")), "days_filter": int(usage_data.get("days_filter") or len(daily_totals) or 14), "scanned_files": int(usage_data.get("scanned_files") or 0), "active_sessions": int(usage_data.get("active_sessions") or 0), "summary": summary, "models_summary": models_summary, "daily_totals": daily_totals, "daily_count": len(daily_totals)})


def freeze_baseline(telemetry_dir: Path, *, usage_json_path: Optional[Path] = None, usage_by_day_md_path: Optional[Path] = None, force: bool = False) -> Dict[str, Any]:
    """Freeze anonymized pre-bridge AGY usage baseline into baseline_before_bridge.json."""
    t_dir = Path(telemetry_dir).expanduser().resolve()
    t_dir.mkdir(parents=True, exist_ok=True)
    b_path = t_dir / "baseline_before_bridge.json"
    if not force and (existing := _read_json_dict_safe(b_path)) is not None: return _sanitize_obj(existing)
    baseline = _build_baseline_dict(*_resolve_usage_paths(usage_json_path, usage_by_day_md_path), frozen_at_utc=_utc_now_iso())
    _atomic_write_json(b_path, baseline)
    return baseline


_DEFAULT_TOMBSTONE_TASK_IDS: Set[str] = {"handoff_conv-test-1234"}
_EVENTS_READ_CACHE: Dict[str, Tuple[Tuple[int, ...], List[Dict[str, Any]]]] = {}


def _load_telemetry_tombstones(telemetry_dir: Path) -> Set[str]:
    tombstones = set(_DEFAULT_TOMBSTONE_TASK_IDS)
    loaded = _read_json_dict_safe(Path(telemetry_dir) / "tombstones.json")
    if loaded and isinstance(loaded.get("synthetic_task_ids"), list):
        tombstones.update(tid for item in loaded["synthetic_task_ids"] if (tid := sanitize_telemetry_text(str(item or "").strip())))
    return tombstones


def _read_events(events_path: Path) -> List[Dict[str, Any]]:
    try: st = events_path.stat()
    except OSError: return []
    try: tomb_mtime = (events_path.parent / "tombstones.json").stat().st_mtime_ns
    except OSError: tomb_mtime = 0
    sig = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, tomb_mtime)
    if (cached := _EVENTS_READ_CACHE.get(str(events_path))) is not None and cached[0] == sig:
        return list(cached[1])
    tombstones, events = _load_telemetry_tombstones(events_path.parent), []
    with open(events_path, "r", encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            if not raw_line.strip(): continue
            try: item = json.loads(raw_line)
            except json.JSONDecodeError: continue
            if not isinstance(item, dict): continue
            san = _sanitize_obj(item) if _needs_line_sanitize(raw_line) else item
            if str(san.get("task_id") or "").strip() in tombstones:
                san = {**san, "synthetic": True, "synthetic_tombstoned": True}
            events.append(san)
    if len(_EVENTS_READ_CACHE) >= 8: _EVENTS_READ_CACHE.clear()
    _EVENTS_READ_CACHE[str(events_path)] = (sig, events)
    return list(events)


def _aggregate_daily_rows(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    dc, steps = len(rows), sum(int(r.get("steps") or 0) for r in rows)
    cr, unc = sum(int(r.get("cache_read_tokens") or 0) for r in rows), sum(int(r.get("uncached_input_tokens") or 0) for r in rows)
    tot_in = sum(int(r.get("total_input_tokens") or (int(r.get("cache_read_tokens") or 0) + int(r.get("uncached_input_tokens") or 0))) for r in rows)
    out, cost = sum(int(r.get("output_tokens") or 0) for r in rows), round(sum(float(r.get("est_cost_usd") or 0.0) for r in rows), 2)
    mid_z, cold_z, tot_new = sum(int(r.get("mid_zero_steps") or 0) for r in rows), sum(int(r.get("cold_zero_steps") or 0) for r in rows), unc + out
    return {"days_count": dc, "dates": [str(r.get("date") or "") for r in rows], "total_steps": steps, "avg_daily_steps": round(steps / dc, 1) if dc > 0 else None, "total_input_tokens": tot_in, "total_cache_read_tokens": cr, "total_uncached_input_tokens": unc, "total_output_tokens": out, "total_new_tokens": tot_new, "new_tokens_per_1k_steps": round(1e3 * tot_new / steps, 1) if steps > 0 else None, "uncached_per_1k_steps": round(1e3 * unc / steps, 1) if steps > 0 else None, "output_per_1k_steps": round(1e3 * out / steps, 1) if steps > 0 else None, "avg_input_per_step": round(tot_in / steps, 1) if steps > 0 else None, "cache_hit_rate_pct": round(100.0 * cr / tot_in, 2) if tot_in > 0 else None, "total_cost_usd": cost, "avg_daily_cost_usd": round(cost / dc, 2) if dc > 0 else None, "total_mid_zero_steps": mid_z, "total_cold_zero_steps": cold_z, "mid_zero_rate_pct": round(100.0 * mid_z / steps, 2) if steps > 0 else None}


def _to_int_opt(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool): return None
    try: return int(val)
    except (TypeError, ValueError): return None


def _deduplicate_task_events(events: Sequence[Dict[str, Any]], *, include_uncollected: bool = False) -> Tuple[List[Dict[str, Any]], int]:
    """Consolidate multi-stage events (pack->relay->submit->collect) per task_id."""
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    anon = 0
    for ev in events:
        grouped.setdefault(str(ev.get("task_id") or "").strip() or f"__anon_{(anon := anon + 1)}", []).append(ev)

    consolidated, pending, rates, generic_ch = [], 0, load_pricing_rates(), ("", "manual", "pack", "unspecified")
    def _rkey(e: Dict[str, Any]) -> Tuple[int, int, int, int]:
        rb, rt = int(e.get("raw_input_bytes") or 0), int(e.get("raw_input_tokens_est") or 0)
        return (1 if (rt > 0 and (rb == 0 or rb <= rt * 20)) else 0, rt, _LIFECYCLE_STAGE_PRIORITY.get(str(e.get("event_type") or "").lower(), 0), rb)

    for tid, group in grouped.items():
        sg = sorted(group, key=lambda e: (_LIFECYCLE_STAGE_PRIORITY.get(str(e.get("event_type") or "").lower(), 0), str(e.get("ts_utc") or "")))
        best, raw_ev = sg[-1], max(group, key=_rkey)
        raw_b, raw_t = int(raw_ev.get("raw_input_bytes") or 0), int(raw_ev.get("raw_input_tokens_est") or 0)
        cond_b = cond_t = casc_h = reing_s = loc_t = 0
        ch = wm = thk = tt = repo = dl = pool_v = preset_v = ""
        lat_s, acct_idx = 0.0, None
        for e in sg:
            if (cb := int(e.get("condensed_result_bytes") or 0)) > 0: cond_b = cb
            if (ct := int(e.get("condensed_result_tokens_est") or 0)) > 0: cond_t = ct
            if (cv := str(e.get("channel") or "").strip()) and (not ch or ch in generic_ch or cv not in generic_ch): ch = cv
            wm, thk, tt = str(e.get("web_model") or wm), str(e.get("thinking_level") or thk), str(e.get("task_type") or tt)
            if e.get("repo_name"): repo = sanitize_repo_name(str(e["repo_name"]))
            dl = str(e.get("date_local") or dl)
            if (lat := float(e.get("latency_s") or 0.0)) > 0.0: lat_s = lat
            pool_v, preset_v = str(e.get("pool") or pool_v).strip(), str(e.get("preset") or preset_v).strip()
            if (iv := _to_int_opt(e.get("account_index"))) is not None: acct_idx = iv
            if (iv := _to_int_opt(e.get("cascade_hops"))) is not None: casc_h = max(casc_h, iv)
            if (iv := _to_int_opt(e.get("reingest_saved_tokens_est"))) is not None: reing_s = max(reing_s, iv)
            if (iv := _to_int_opt(e.get("local_llm_tokens_est"))) is not None: loc_t = max(loc_t, iv)

        ev_types, status = {str(e.get("event_type") or "").lower() for e in group}, str(best.get("status") or "ok")
        has_stage = (bool(ev_types & {"collect", "submit", "relay"}) or cond_t > 0) if include_uncollected else ("collect" in ev_types)
        if not (status == "ok" and has_stage):
            pending += 1
            continue
        direct_saved, eff_ch, eff_wm = max(0, raw_t - cond_t), ch or "unspecified", wm or "unspecified"
        eff_pool = pool_v or ("local-llm" if eff_ch.lower() in ("local-llm", "local_llm") else ("http-api" if "http-api" in eff_ch.lower() else ("web-gemini" if eff_ch != "unspecified" else "")))
        cost_eq = _compute_cost_equivalents(direct_saved, raw_input_tokens=raw_t, condensed_result_tokens=cond_t, web_model=eff_wm, channel=eff_ch, pool=eff_pool, pricing_rates=rates)
        consolidated.append({
            "task_id": "" if tid.startswith("__anon_") else tid, "event_type": str(best.get("event_type") or ""),
            "date_local": dl or _local_today_str(), "task_type": tt or "unspecified", "repo_name": repo,
            "channel": eff_ch, "web_model": eff_wm, "thinking_level": thk,
            "raw_input_bytes": raw_b, "raw_input_tokens_est": raw_t, "condensed_result_bytes": cond_b, "condensed_result_tokens_est": cond_t,
            "compression_ratio": round(raw_t / max(1, cond_t), 2) if cond_t > 0 else 0.0,
            "direct_tokens_saved_est": direct_saved, **cost_eq, "latency_s": round(lat_s, 3), "status": status,
            "telemetry_mismatch": bool((raw_b > 0 and raw_t == 0) or (raw_b > 4096 and raw_b > max(1, raw_t) * 20)),
            "prompt_tokens_est": int(raw_ev.get("prompt_tokens_est") or 0), "bundle_tokens_est": int(raw_ev.get("bundle_tokens_est") or 0),
            "input_scope": str(raw_ev.get("input_scope") or "").strip(), "note": str(best.get("note") or raw_ev.get("note") or "").strip(),
            "pool": eff_pool, "account_index": acct_idx, "cascade_hops": casc_h, "reingest_saved_tokens_est": reing_s,
            "local_llm_tokens_est": loc_t, "preset": preset_v,
        })
    return consolidated, pending


def _aggregate_task_bucket(tasks: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    cnt, rb, rt = len(tasks), sum(int(t["raw_input_bytes"]) for t in tasks), sum(int(t["raw_input_tokens_est"]) for t in tasks)
    cb, ct = sum(int(t["condensed_result_bytes"]) for t in tasks), sum(int(t["condensed_result_tokens_est"]) for t in tasks)
    rats, lats = [float(t["compression_ratio"]) for t in tasks if float(t["compression_ratio"]) > 0], [float(t["latency_s"]) for t in tasks if float(t["latency_s"]) > 0]
    return {"tasks": cnt, "raw_input_bytes": rb, "raw_input_tokens_est": rt, "avg_input_per_task": round(rt / cnt, 1) if cnt > 0 else 0.0, "condensed_result_bytes": cb, "condensed_result_tokens_est": ct, "total_tokens_est": rt + ct, "direct_tokens_saved_est": sum(int(t["direct_tokens_saved_est"]) for t in tasks), "avg_compression_ratio": round(sum(rats) / len(rats), 2) if rats else 0.0, "weighted_compression_ratio": round(rt / max(1, ct), 2) if ct > 0 else 0.0, "avg_latency_s": round(sum(lats) / len(lats), 2) if lats else 0.0, "telemetry_mismatches": sum(1 for t in tasks if t.get("telemetry_mismatch")), **{k: round(sum(float(t.get(k) or 0.0) for t in tasks), 4) for k in ("api_equiv_cost_usd", "hydrogen_equiv_usd_1x", "carbon_equiv_usd_1x", "neon_equiv_usd_1x", "opus_equiv_usd_1x")}}


def _group_tasks_by(tasks: Sequence[Dict[str, Any]], key: str, sort_by_key: bool = False) -> Dict[str, Dict[str, Any]]:
    buckets: Dict[str, List[Dict[str, Any]]] = {}
    for t in tasks:
        buckets.setdefault(str(t.get(key) or "unspecified"), []).append(t)
    agg = {k: _aggregate_task_bucket(v) for k, v in buckets.items()}
    return {k: agg[k] for k in sorted(agg)} if sort_by_key else dict(sorted(agg.items(), key=lambda kv: (-kv[1]["direct_tokens_saved_est"], -kv[1]["tasks"], kv[0])))


def _parse_ts_utc(raw: Any) -> Optional[datetime]:
    if not raw or not isinstance(raw, str) or not (s := raw.strip()):
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _parse_schema_major(schema_ver: Any) -> int:
    if schema_ver is None or isinstance(schema_ver, bool):
        return 0
    if isinstance(schema_ver, (int, float)):
        return int(schema_ver)
    m = re.match(r"^\s*(\d+)", schema_ver) if isinstance(schema_ver, str) else None
    return int(m.group(1)) if m else 0


def _is_legacy_guard_event(ev: Dict[str, Any]) -> bool:
    sv = ev.get("schema_version")
    if sv == 2 or sv == "2":
        eid, ev_name = ev.get("event_id"), ev.get("event")
        if not eid or (type(eid) is str and not eid.strip()) or not ev_name or (type(ev_name) is str and not ev_name.strip()): return True
        if ev_name == "guard_decision":
            did = ev.get("decision_id")
            return (not did or (type(did) is str and not did.strip())) or type(ev.get("eligible")) is not bool or type(ev.get("candidate")) is not bool
        return False
    if _parse_schema_major(sv) < 2 or not str(ev.get("event_id") or "").strip() or not (ev_name := str(ev.get("event") or "").strip()): return True
    return ev_name == "guard_decision" and (not str(ev.get("decision_id") or "").strip() or not isinstance(ev.get("eligible"), bool) or not isinstance(ev.get("candidate"), bool))


def _extract_event_date_str(ev: Dict[str, Any], dt_utc: Optional[datetime]) -> str:
    raw_date = str(ev.get("date_local") or "").strip()
    return raw_date if _DATE_RE.match(raw_date) else (dt_utc.strftime("%Y-%m-%d") if dt_utc is not None else "")


def _policy_version_sort_key(ver: str) -> Tuple[Tuple[Tuple[int, Any], ...], str]:
    return tuple((0, int(t)) if t.isdigit() else (1, t.lower()) for t in re.findall(r"\d+|[A-Za-z]+", ver or "")), ver


def _extract_raw_date_from_line(raw_line: str, *, include_synthetic: bool = True) -> Optional[str]:
    if not (stripped := raw_line.strip()): return None
    try: obj = _JSON_DECODE(stripped)
    except json.JSONDecodeError: return None
    if type(obj) is not dict or (not include_synthetic and obj.get("synthetic") is True): return None
    if _is_valid_date_str(raw_d := obj.get("date_local")): return raw_d
    return dt_utc.strftime("%Y-%m-%d") if (dt_utc := _parse_ts_utc(obj.get("ts") or obj.get("ts_utc"))) is not None else None


def _sample_funnel_file_date_bounds(fpath: Path, *, include_synthetic: bool = True) -> Tuple[Optional[str], Optional[str]]:
    """Sample first and last valid event date from a JSONL file without reading the full file."""
    try: size = fpath.stat().st_size
    except OSError: return None, None
    if size <= 0: return None, None
    chunk = 8192
    try:
        with open(fpath, "rb") as fh:
            h_lines = fh.read(chunk).decode("utf-8", errors="replace").splitlines()
            if size > chunk and len(h_lines) > 1: h_lines = h_lines[:-1]
            first_d = next((d for ln in h_lines if (d := _extract_raw_date_from_line(ln, include_synthetic=include_synthetic)) is not None), None)
            if size <= chunk: t_lines = list(reversed(h_lines))
            else:
                off = max(0, size - chunk); fh.seek(off)
                t_lines = fh.read(chunk).decode("utf-8", errors="replace").splitlines()
                if off > 0 and len(t_lines) > 1: t_lines = t_lines[1:]
                t_lines.reverse()
            last_d = next((d for ln in t_lines if (d := _extract_raw_date_from_line(ln, include_synthetic=include_synthetic)) is not None), None)
    except OSError: return None, None
    return first_d, last_d


def _skip_before_from_cutoff(cutoff_date_str: Optional[str]) -> Optional[str]:
    if not cutoff_date_str or not _DATE_RE.match(cutoff_date_str): return None
    try: return (datetime.strptime(cutoff_date_str, "%Y-%m-%d").date() - timedelta(days=1)).strftime("%Y-%m-%d")
    except ValueError: return None


def _scan_funnel_bytes(fpath: Path, start_offset: int, *, is_active: bool) -> Iterator[Tuple[Optional[Dict[str, Any]], int, bool, bool]]:
    """Yield (clean_item_or_None, new_offset, is_malformed, is_partial_tail) up to last complete '\\n'."""
    offset, dec, emoji_re = start_offset, _JSON_DECODE, _EMOJI_RE
    with open(fpath, "rb") as fh:
        if offset > 0: fh.seek(offset)
        data = fh.read()
    if not data: return
    ptail = is_active and not data.endswith(b"\n")
    chunk = (data[: (nl + 1)] if (nl := data.rfind(b"\n")) >= 0 else b"") if ptail else data
    if chunk:
        txt = chunk.decode("utf-8", errors="replace")
        act_trigs = tuple(t for t in _LINE_SANITIZE_TRIGGERS if t in txt)
        has_nonascii = not txt.isascii() and emoji_re.search(txt) is not None
        if chunk.isascii() and b"\r" not in chunk:
            for raw_line in txt.splitlines():
                offset += len(raw_line) + 1
                if not raw_line or raw_line.isspace(): continue
                try: item = dec(raw_line)
                except json.JSONDecodeError: yield None, offset, True, False; continue
                if type(item) is not dict: yield None, offset, True, False; continue
                if (act_trigs and any(t in raw_line for t in act_trigs)) or (has_nonascii and not raw_line.isascii() and emoji_re.search(raw_line) is not None):
                    item = _sanitize_obj(item)
                yield item, offset, False, False
        else:
            for rb, raw_line in zip(chunk.splitlines(True), txt.splitlines()):
                offset += len(rb)
                if not raw_line or raw_line.isspace(): continue
                try: item = dec(raw_line)
                except json.JSONDecodeError: yield None, offset, True, False; continue
                if type(item) is not dict: yield None, offset, True, False; continue
                if (act_trigs and any(t in raw_line for t in act_trigs)) or (has_nonascii and not raw_line.isascii() and emoji_re.search(raw_line) is not None):
                    item = _sanitize_obj(item)
                yield item, offset, False, False
    if ptail: yield None, offset, False, True


def _read_guard_funnel_files(telemetry_dir: Path, *, cutoff_date_str: Optional[str] = None) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Read guard_funnel.jsonl and rotated archives .1..N with cross-file event_id dedup."""
    max_arch, skip_before = _resolve_funnel_max_archives(), _skip_before_from_cutoff(cutoff_date_str)
    arch_exists = {k: (telemetry_dir / f"guard_funnel.jsonl.{k}").is_file() for k in range(1, max_arch + 1)}
    seen_eids: Set[str] = set()
    deduped, files_read, skipped, earliest_skipped, phys, parsed, mal, dups, partial_tail = [], [], [], None, 0, 0, 0, 0, False
    for suf in [f".{k}" for k in range(max_arch, 0, -1)] + [""]:
        fname, fpath, is_act = f"guard_funnel.jsonl{suf}", telemetry_dir / f"guard_funnel.jsonl{suf}", (suf == "")
        if not fpath.is_file(): continue
        if not is_act and skip_before is not None:
            fd, ld = _sample_funnel_file_date_bounds(fpath)
            if fd is not None and ld is not None and max(fd, ld) < skip_before:
                skipped.append(fname)
                earliest_skipped = min(fd, ld) if (earliest_skipped is None or min(fd, ld) < earliest_skipped) else earliest_skipped
                continue
        files_read.append(fname)
        for clean, _off, is_mal, is_ptail in _scan_funnel_bytes(fpath, 0, is_active=is_act):
            phys += 1
            if is_ptail: partial_tail = True; break
            if is_mal or clean is None: mal += 1; continue
            parsed += 1
            if (eid := str(clean.get("event_id") or "").strip()):
                if eid in seen_eids: dups += 1; continue
                seen_eids.add(eid)
            deduped.append(clean)
    return deduped, {
        "files_read": files_read, "skipped_older_archives": skipped, "earliest_skipped_date": earliest_skipped,
        "physical_lines": phys, "parsed_events": parsed, "malformed_lines": mal, "duplicate_event_ids": dups,
        "partial_tail": partial_tail, "max_archives": max_arch, "has_archive_3": arch_exists.get(3, False),
        "has_oldest_archive": arch_exists[max_arch], "has_archive_gap": any(arch_exists[k] and not arch_exists[k - 1] for k in range(2, max_arch + 1)),
    }


def _parse_ep_tuple(ev: Dict[str, Any]) -> Optional[Tuple[str, int]]:
    raw_ep = ev.get("episode_id")
    if type(raw_ep) is int:
        ws = ev.get("workspace_hash")
        return (ws.strip() if isinstance(ws, str) else str(ws or "").strip(), raw_ep)
    if raw_ep is None or isinstance(raw_ep, bool): return None
    try: return (str(ev.get("workspace_hash") or "").strip(), int(raw_ep))
    except (TypeError, ValueError): return None


def _classify_trigger_reason(ev: Dict[str, Any]) -> Optional[str]:
    reason, action, tier = str(ev.get("reason") or "").strip().lower(), str(ev.get("action") or "").strip().lower(), str(ev.get("intent_tier") or "").strip().lower()
    if reason in _READ_BUDGET_REASONS: return "read-budget"
    if reason in ("heavy_intent_prompt", "heavy", "repo_planning"): return "heavy"
    if reason in ("everyday_intent_prompt", "everyday"): return "everyday"
    if action in ("nudge", "would_deny", "deny"): return "everyday" if tier == "everyday" else "heavy"
    if reason == "near_miss": return "near_miss"
    if action == "none" and reason in ("below_threshold", "unknown_width"):
        try: sc = int(ev["intent_score"]) if ev.get("intent_score") is not None and not isinstance(ev.get("intent_score"), bool) else 0
        except (TypeError, ValueError): sc = 0
        if sc > 0 or ev.get("candidate") is True or ev.get("eligible") is True: return "near_miss"
    return None


def _extract_decision_role(ev: Dict[str, Any]) -> Optional[str]:
    return next((normalize_role_label(v) for k in ("role", "role_label", "recommended_model", "model", "web_model") if (v := str(ev.get(k) or "").strip())), None)


def _summarize_decision_subset(v2_events: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    gd_by_id: Dict[str, Dict[str, Any]] = {}
    others: List[Tuple[str, str, Dict[str, Any]]] = []
    for ev in v2_events:
        en, did = str(ev.get("event") or "").strip(), str(ev.get("decision_id") or "").strip()
        if en == "guard_decision":
            if did and did not in gd_by_id:
                gd_by_id[did] = ev
        elif en in ("unknown_width", "prompt_nudge", "would_deny", "deny"):
            others.append((en, did, ev))

    cand = elig = inelig = 0
    inelig_r, by_reason, by_role, bg_skips = {}, {r: 0 for r in _CANONICAL_REASONS}, {r: 0 for r in _CANONICAL_ROLES}, {}
    act_sets: Dict[str, Set[str]] = {"unknown_width": set(), "nudge": set(), "would_deny": set(), "deny": set()}
    role_dids, skip_dids = set(), set()

    for did, ev in gd_by_id.items():
        if ev.get("candidate") is True: cand += 1
        if (el := ev.get("eligible")) is True: elig += 1
        elif el is False:
            inelig += 1
            r = str(ev.get("reason") or "unspecified").strip() or "unspecified"
            inelig_r[r] = inelig_r.get(r, 0) + 1
        if ev.get("unknown_width") is True: act_sets["unknown_width"].add(did)
        if (act := str(ev.get("action") or "").strip()) in ("nudge", "would_deny", "deny"):
            act_sets[act].add(did)
            if (role := _extract_decision_role(ev)):
                by_role[role] = by_role.get(role, 0) + 1; role_dids.add(did)
        if (rcat := _classify_trigger_reason(ev)) is not None:
            by_reason[rcat] = by_reason.get(rcat, 0) + 1
        if (sr := str(ev.get("bg_skip_reason") or "").strip()):
            bg_skips[sr] = bg_skips.get(sr, 0) + 1; skip_dids.add(did)

    for en, did, ev in others:
        okey = did if did else f"__eid:{ev.get('event_id')}"
        act_sets["nudge" if en == "prompt_nudge" else en].add(okey)
        if en == "prompt_nudge":
            if did not in skip_dids and (sr := str(ev.get("bg_skip_reason") or "").strip()):
                bg_skips[sr] = bg_skips.get(sr, 0) + 1; skip_dids.add(okey)
            if did not in role_dids and (role := _extract_decision_role(ev)):
                by_role[role] = by_role.get(role, 0) + 1; role_dids.add(okey)

    return {"total_guard_decisions": len(gd_by_id), "candidate": cand, "eligible": elig, "ineligible": inelig, "ineligible_by_reason": dict(sorted(inelig_r.items())), **{k: len(s) for k, s in act_sets.items()}, "by_reason": by_reason, "by_role": by_role, "bg_skip_reasons": dict(sorted(bg_skips.items())), "_role_counted_dids": sorted(role_dids)}


def _compute_conversion(dec: Dict[str, Any]) -> Dict[str, Optional[float]]:
    el, ca = int(dec.get("eligible") or 0), int(dec.get("candidate") or 0)
    return {
        "would_deny_rate": round(int(dec.get("would_deny") or 0) / el, 6) if el > 0 else None,
        "deny_rate": round(int(dec.get("deny") or 0) / el, 6) if el > 0 else None,
        "unknown_width_rate": round(int(dec.get("unknown_width") or 0) / ca, 6) if ca > 0 else None,
        "nudge_rate": round(int(dec.get("nudge") or 0) / el, 6) if el > 0 else None,
    }


def _summarize_bridge_episodes(v2_events: Sequence[Dict[str, Any]], now_utc: datetime, *, cross_version_events: Optional[Sequence[Dict[str, Any]]] = None) -> Dict[str, Any]:
    started_ts, started_sess, collected, stop_cands = {}, {}, set(), []
    for ev in v2_events:
        if (ek := _parse_ep_tuple(ev)) is None:
            continue
        en = str(ev.get("event") or "").strip()
        if en == "bridge_started":
            ts, prev = _parse_ts_utc(ev.get("ts") or ev.get("ts_utc")), started_ts.get(ek)
            if ek not in started_ts or (ts is not None and (prev is None or ts < prev)):
                started_ts[ek] = ts
                if (sh := str(ev.get("session_hash") or "").strip()):
                    started_sess[ek] = sh
        elif en == "bridge_collected":
            collected.add(ek)
        elif en == "stop_audit" and str(ev.get("result") or ev.get("status") or "").strip().lower() == "collected":
            stop_cands.append((ek, _parse_ts_utc(ev.get("ts") or ev.get("ts_utc")), str(ev.get("session_hash") or "").strip()))

    def _matches(ek: Tuple[str, int], ets: Optional[datetime], esess: str) -> bool:
        if ek not in started_ts: return False
        if (ss := started_sess.get(ek, "")) and esess and ss != esess: return False
        sts = started_ts[ek]
        return not (sts is not None and ets is not None and ets < sts - timedelta(seconds=5))

    for ek, ets, esess in stop_cands:
        if _matches(ek, ets, esess): collected.add(ek)
    if cross_version_events is not None and started_ts:
        for ev in cross_version_events:
            en = str(ev.get("event") or "").strip()
            if (en == "bridge_collected" or (en == "stop_audit" and str(ev.get("result") or ev.get("status") or "").strip().lower() == "collected")) and (ek := _parse_ep_tuple(ev)) is not None and ek not in collected:
                if _matches(ek, _parse_ts_utc(ev.get("ts") or ev.get("ts_utc")), str(ev.get("session_hash") or "").strip()):
                    collected.add(ek)

    matured = {ek for ek, sts in started_ts.items() if ek in collected or (sts is not None and (now_utc - sts).total_seconds() >= BRIDGE_MATURE_SECONDS)}
    mc = len(matured)
    return {"started_episodes": len(started_ts), "matured_started_episodes": mc, "collected_episodes": len(collected), "collection_rate": round(len(matured & collected) / mc, 6) if mc > 0 else None}


def _summarize_bridge_runs(v2_events: Sequence[Dict[str, Any]], decisions_all: Dict[str, Any]) -> Dict[str, Any]:
    trig_dids, trig_id_to_did, ep_to_dids, raw_runs, conv_keys = set(), {}, {}, [], set()
    for ev in v2_events:
        en, act = str(ev.get("event") or "").strip(), str(ev.get("action") or "").strip()
        if (en == "guard_decision" and act in ("nudge", "would_deny", "deny")) or en == "prompt_nudge":
            did = str(ev.get("decision_id") or "").strip()
            nkey = did if did else f"__eid:{ev.get('event_id')}"
            trig_dids.add(nkey)
            if (tid := str(ev.get("trigger_id") or "").strip()): trig_id_to_did[tid] = nkey
            if (ek := _parse_ep_tuple(ev)) is not None: ep_to_dids.setdefault(ek, set()).add(nkey)
    for ev in v2_events:
        en = str(ev.get("event") or ev.get("event_type") or "").strip()
        if en not in ("bridge_run", "bridge_started", "bridge_collected"): continue
        did, tid = str(ev.get("decision_id") or ev.get("last_decision_id") or "").strip(), str(ev.get("trigger_id") or "").strip()
        if did and did in trig_dids: conv_keys.add(did)
        elif tid and tid in trig_id_to_did: conv_keys.add(trig_id_to_did[tid])
        elif (ek := _parse_ep_tuple(ev)) is not None and ek in ep_to_dids: conv_keys.update(ep_to_dids[ek])
        if en == "bridge_run": raw_runs.append(ev)
    run_groups, dec_starts = {}, {}
    for ev in raw_runs:
        tid, task_id, did, eid = str(ev.get("trigger_id") or "").strip(), str(ev.get("task_id") or "").strip(), str(ev.get("decision_id") or ev.get("last_decision_id") or "").strip(), str(ev.get("event_id") or "").strip()
        st = str(ev.get("status") or "start").strip().lower() or "start"
        rkey = f"trig:{tid}" if tid else (f"task:{task_id}" if task_id else (f"dec:{did}" if did else f"ev:{eid}"))
        if did and rkey.startswith(("task:", "trig:")) and did in dec_starts:
            if (old := run_groups.pop(dec_starts.pop(did), None)) is not None and rkey not in run_groups: run_groups[rkey] = old
        cur = run_groups.get(rkey)
        if cur is None:
            run_groups[rkey] = dict(ev)
            if did and rkey.startswith("dec:") and st in ("start", "queued"): dec_starts[did] = rkey
        elif _BRIDGE_RUN_STATUS_PRIORITY.get(st, 0) >= _BRIDGE_RUN_STATUS_PRIORITY.get(str(cur.get("status") or "start").strip().lower(), 0):
            run_groups[rkey] = {**cur, **{k: v for k, v in ev.items() if v not in (None, "")}}
        else:
            for k in ("role", "model", "task_id", "channel", "trigger_id", "decision_id"):
                if not cur.get(k) and ev.get(k): cur[k] = ev[k]
    by_status, runs_by_role = {}, {r: 0 for r in _CANONICAL_ROLES}
    role_dids, comb_role = set(decisions_all.get("_role_counted_dids") or ()), dict(decisions_all.get("by_role") or {r: 0 for r in _CANONICAL_ROLES})
    for ev in run_groups.values():
        st = str(ev.get("status") or "start").strip().lower() or "start"
        by_status[st] = by_status.get(st, 0) + 1
        if (role := _extract_decision_role(ev)):
            runs_by_role[role] = runs_by_role.get(role, 0) + 1
            did = str(ev.get("decision_id") or ev.get("last_decision_id") or "").strip()
            if not did or did not in role_dids:
                comb_role[role] = comb_role.get(role, 0) + 1
                if did: role_dids.add(did)
    nt, cn = len(trig_dids), min(len(trig_dids), len(conv_keys)) if trig_dids else 0
    return {"total_runs": len(run_groups), "by_status": dict(sorted(by_status.items())), "by_role": runs_by_role, "combined_by_role": comb_role, "nudges_total": nt, "converted_nudges": cn, "conversion_rate_pct": round(100.0 * cn / nt, 1) if nt > 0 else 0.0}


def _summarize_stop_audits(v2_events: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    sets: Dict[str, Set[str]] = {"collected": set(), "pack_or_relay_uncollected": set(), "background_in_flight": set(), "not_applicable": set()}
    for ev in v2_events:
        if str(ev.get("event") or "").strip() == "stop_audit" and (aid := str(ev.get("audit_id") or ev.get("event_id") or "").strip()) and (res := str(ev.get("result") or ev.get("status") or "").strip().lower()) in sets:
            sets[res].add(aid)
    app_ids = sets["collected"] | sets["pack_or_relay_uncollected"]
    app_n, unc_n = len(app_ids), len(sets["pack_or_relay_uncollected"])
    return {"applicable_audits": app_n, "pack_or_relay_uncollected": unc_n, "background_in_flight_audits": len(sets["background_in_flight"] - app_ids), "not_applicable_audits": len(sets["not_applicable"]), "uncollected_rate": round(unc_n / app_n, 6) if app_n > 0 else None}


def _build_rate_readiness_check(*, sample_n: int, min_sample: int, rate: Optional[float], threshold: float, op: str) -> Dict[str, Any]:
    """Build a readiness rate check preserving passed=False when sample < min_sample."""
    rate_ok, enough = rate is not None and ((rate >= threshold) if op == ">=" else (rate <= threshold)), int(sample_n) >= int(min_sample)
    passed = enough and rate_ok
    return {"passed": passed, "status": "PASS" if passed else ("INSUFFICIENT_SAMPLE" if (not enough and (rate is None or rate_ok)) else "FAIL"), "sample_count": int(sample_n), "min_sample": int(min_sample), "actual": rate, "required": f"{op} {threshold}"}


def _evaluate_guard_readiness_from_parts(
    pv_dec: Dict[str, Any], pv_bridge: Dict[str, Any], pv_stop: Dict[str, Any],
    *, active_pv: Optional[str], pv_dates: Set[str], soft_nudges: int, malformed_lines: int, window_incomplete_due_to_rotation: bool,
) -> Dict[str, Any]:
    pv_conv = _compute_conversion(pv_dec)
    d_objs = sorted(datetime.strptime(d, "%Y-%m-%d").date() for d in pv_dates if _DATE_RE.match(d))
    cov_days = (d_objs[-1] - d_objs[0]).days + 1 if d_objs else 0
    act_days, el_n, eff_deny, cand_n = len(pv_dates), pv_dec["eligible"], pv_dec["would_deny"] + int(pv_dec.get("deny", 0)), pv_dec["candidate"]
    uw_rate, mat_n, app_aud = pv_conv["unknown_width_rate"], pv_bridge["matured_started_episodes"], pv_stop["applicable_audits"]
    checks = {
        "coverage_days": {"passed": cov_days >= READINESS_MIN_COVERAGE_DAYS, "actual": cov_days, "required": f">= {READINESS_MIN_COVERAGE_DAYS}"},
        "rotation_window_complete": {"passed": not window_incomplete_due_to_rotation, "actual": not window_incomplete_due_to_rotation, "required": "True"},
        "active_days": {"passed": act_days >= READINESS_MIN_ACTIVE_DAYS, "actual": act_days, "required": f">= {READINESS_MIN_ACTIVE_DAYS}"},
        "eligible_decisions": {"passed": el_n >= READINESS_MIN_ELIGIBLE, "actual": el_n, "required": f">= {READINESS_MIN_ELIGIBLE}"},
        "would_deny_decisions": {"passed": eff_deny >= READINESS_MIN_WOULD_DENY, "actual": eff_deny, "required": f">= {READINESS_MIN_WOULD_DENY}"},
        "unknown_width_rate": {"passed": cand_n > 0 and uw_rate is not None and uw_rate <= READINESS_MAX_UNKNOWN_WIDTH_RATE, "actual": uw_rate, "required": f"<= {READINESS_MAX_UNKNOWN_WIDTH_RATE}"},
        "malformed_lines": {"passed": malformed_lines == 0, "actual": malformed_lines, "required": "== 0"},
        "matured_started_episodes": {"passed": mat_n >= READINESS_MIN_MATURED_EPISODES, "actual": mat_n, "required": f">= {READINESS_MIN_MATURED_EPISODES}"},
        "bridge_collection_rate": _build_rate_readiness_check(sample_n=mat_n, min_sample=READINESS_MIN_MATURED_EPISODES, rate=pv_bridge["collection_rate"], threshold=READINESS_MIN_COLLECTION_RATE, op=">="),
        "applicable_stop_audits": {"passed": app_aud >= READINESS_MIN_APPLICABLE_AUDITS, "actual": app_aud, "required": f">= {READINESS_MIN_APPLICABLE_AUDITS}"},
        "stop_audit_uncollected_rate": _build_rate_readiness_check(sample_n=app_aud, min_sample=READINESS_MIN_APPLICABLE_AUDITS, rate=pv_stop["uncollected_rate"], threshold=READINESS_MAX_UNCOLLECTED_RATE, op="<="),
    }
    failed = [k for k, v in checks.items() if not v["passed"]]
    prag = {
        "active_days_gte_5": {"passed": act_days >= 5, "actual": act_days, "required": ">= 5"},
        "eligible_gte_20": {"passed": el_n >= 20, "actual": el_n, "required": ">= 20"},
        "signal_hits_gte_5": {"passed": (eff_deny + soft_nudges) >= 5, "actual": eff_deny + soft_nudges, "required": ">= 5"},
        "collected_episodes_gte_3": {"passed": pv_bridge["collected_episodes"] >= 3, "actual": pv_bridge["collected_episodes"], "required": ">= 3"},
        "unknown_width_lte_0_15": {"passed": uw_rate is None or uw_rate <= 0.15, "actual": uw_rate, "required": "<= 0.15"},
        "malformed_lines_eq_0": {"passed": malformed_lines == 0, "actual": malformed_lines, "required": "== 0"},
    }
    prag_failed = [k for k, v in prag.items() if not v["passed"]]
    return {"status": "READY_FOR_REVIEW" if (active_pv is not None and not failed) else "INSUFFICIENT_DATA", "human_review_required": True, "auto_enforce_allowed": False, "policy_version": active_pv, "coverage_days": cov_days, "active_days": act_days, "checks": checks, "failed_checks": failed, "advisory_readiness": {"shadow_to_advisory": "READY_FOR_ADVISORY", "advisory_to_enforce": "READY_FOR_PRAGMATIC_ENFORCE" if not prag_failed else "COLLECTING", "checks": prag, "failed_checks": prag_failed}}


def _can_write_funnel_cache(t_dir: Path) -> bool:
    if not os.environ.get("PYTEST_CURRENT_TEST"): return True
    try:
        prod, res = (Path.home() / ".local" / "share" / "agy-gemini-bridge" / "telemetry").resolve(), t_dir.expanduser().resolve()
        return res != prod and prod not in res.parents
    except OSError: return False


def _bloom_load(raw: Any) -> Tuple[int, bytearray]:
    if isinstance(raw, list) and len(raw) == 2 and isinstance(raw[0], int) and isinstance(raw[1], str) and raw[0] >= 1024 and (raw[0] & (raw[0] - 1)) == 0:
        with contextlib.suppress(zlib.error, ValueError, TypeError):
            data = zlib.decompress(base64.b64decode(raw[1]))
            if len(data) == raw[0] // 8: return raw[0], bytearray(data)
    return 65536, bytearray(8192)


def _bloom_fill(m_bits: int, keys: Sequence[str]) -> bytearray:
    buf, mask, crc = bytearray(m_bits // 8), m_bits - 1, zlib.crc32
    for key in keys:
        h1 = crc(key.encode("utf-8", errors="replace"))
        h2 = ((h1 * 0x9E3779B1) ^ (h1 >> 15)) | 1
        p0, p1, p2, p3 = h1 & mask, (h1 + h2) & mask, (h1 + 2 * h2) & mask, (h1 + 3 * h2) & mask
        buf[p0 >> 3] |= 1 << (p0 & 7); buf[p1 >> 3] |= 1 << (p1 & 7); buf[p2 >> 3] |= 1 << (p2 & 7); buf[p3 >> 3] |= 1 << (p3 & 7)
    return buf


def _bloom_op(buf: bytearray, m_bits: int, key: str, add: bool = False) -> bool:
    mask, h1 = m_bits - 1, zlib.crc32(key.encode("utf-8", errors="replace"))
    h2 = ((h1 * 0x9E3779B1) ^ (h1 >> 15)) | 1
    p0, p1, p2, p3 = h1 & mask, (h1 + h2) & mask, (h1 + 2 * h2) & mask, (h1 + 3 * h2) & mask
    if add:
        buf[p0 >> 3] |= 1 << (p0 & 7); buf[p1 >> 3] |= 1 << (p1 & 7); buf[p2 >> 3] |= 1 << (p2 & 7); buf[p3 >> 3] |= 1 << (p3 & 7)
        return True
    return bool(((buf[p0 >> 3] >> (p0 & 7)) & 1) and ((buf[p1 >> 3] >> (p1 & 7)) & 1) and ((buf[p2 >> 3] >> (p2 & 7)) & 1) and ((buf[p3 >> 3] >> (p3 & 7)) & 1))


def _collect_funnel_file_stamps(t_dir: Path, max_archives: int) -> Tuple[List[Tuple[str, str, int, int, int, int, int]], Dict[int, bool]]:
    arch_exists, stamps = {k: False for k in range(1, max_archives + 1)}, []
    for suf in [f".{k}" for k in range(max_archives, 0, -1)] + [""]:
        fname = f"guard_funnel.jsonl{suf}"
        try:
            st = (t_dir / fname).stat()
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode): continue
        if suf: arch_exists[int(suf[1:])] = True
        stamps.append((fname, suf, int(st.st_dev), int(st.st_ino), int(st.st_size), int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))), 0 if suf else 1))
    return stamps, arch_exists


_SP_SPECIAL_EVENTS = frozenset({"unknown_width", "prompt_nudge", "would_deny", "deny", "bridge_started", "bridge_collected", "bridge_run"})
_SP_KEEP_KEYS = ("event", "event_type", "ts", "ts_utc", "event_id", "decision_id", "last_decision_id", "trigger_id", "task_id", "audit_id", "episode_id", "session_hash", "session_key", "conversation_hash", "candidate", "eligible", "unknown_width", "action", "reason", "intent_tier", "intent_score", "bg_skip_reason", "role", "role_label", "recommended_model", "model", "web_model", "status", "result", "suppressed_count", "background_dispatched", "schema_version")
_SP_KEEP_SET = frozenset(_SP_KEEP_KEYS)
_USAGE_DAILY_MEM: Dict[str, Tuple[Any, Dict[str, Any]]] = {}


def _usage_date_str_raw(ev: Dict[str, Any]) -> str:
    for k in ("date_local", "ts_utc"):
        if len(v := str(ev.get(k) or "").strip()) >= 10:
            return v[:10]
    return ""


def _ingest_event_into_buckets(buckets: Dict[str, Dict[str, Any]], sp_map: Dict[str, List[Dict[str, Any]]], ev: Dict[str, Any], *, bulk_sa: bool = True, leg: Optional[bool] = None, raw_ev_n: Optional[str] = None) -> Tuple[str, int]:
    ev_get = ev.get
    syn = 1 if ev_get("synthetic") is True else 0
    ws_r, mode_r, pv_r = ev_get("workspace_hash"), ev_get("mode"), ev_get("policy_version")
    ws = ws_r.strip() if type(ws_r) is str else str(ws_r or "").strip()
    mode = (mode_r.strip() if type(mode_r) is str else str(mode_r or "unknown").strip()) or "unknown"
    pv = pv_r.strip() if type(pv_r) is str else str(pv_r or "").strip()
    raw_d, raw_ts_in = ev_get("date_local"), (ev_get("ts") or ev_get("ts_utc"))
    if type(raw_ts_in) is str and len(raw_ts_in) == 20 and raw_ts_in[10] == "T" and raw_ts_in[19] == "Z" and _is_valid_date_str(raw_ts_in[:10]) and raw_ts_in[11:13].isdigit() and raw_ts_in[14:16].isdigit() and raw_ts_in[17:19].isdigit():
        norm_ts = raw_ts_in
        if _is_valid_date_str(raw_d): d_str = udate = raw_d
        else: d_str, udate = raw_ts_in[:10], (_usage_date_str_raw(ev) or raw_ts_in[:10])
    elif _is_valid_date_str(raw_d):
        dt_utc = _parse_ts_utc(raw_ts_in)
        d_str, udate = raw_d, raw_d
        norm_ts = dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ") if dt_utc is not None else str(raw_ts_in or d_str or "").strip()
    else:
        dt_utc = _parse_ts_utc(raw_ts_in)
        d_str = _extract_event_date_str(ev, dt_utc)
        norm_ts = dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ") if dt_utc is not None else str(raw_ts_in or d_str or "").strip()
        udate = _usage_date_str_raw(ev)
    bkey = f"{d_str}\x1f{syn}\x1f{ws}\x1f{mode}\x1f{pv}"
    if (b := buckets.get(bkey)) is None:
        b = buckets[bkey] = {"n": 0, "leg": 0, "ts0": "", "ts1": "", "rts1": "", "ev": {}, "ep": {}, "gd_n": 0, "cand": 0, "elig": 0, "inelig": 0, "inelig_r": {}, "nm": 0, "ov": 0, "leg_gd": 0, "leg_ov": 0, "sn": 0, "sa": [0, 0, 0, 0, 0]}
    b["n"] += 1
    if leg is None: leg = _is_legacy_guard_event(ev)
    if leg: b["leg"] += 1
    elif (rts := (raw_ts_in if type(raw_ts_in) is str else str(raw_ts_in or d_str or ""))) > b["rts1"]: b["rts1"] = rts
    if norm_ts:
        if not b["ts0"] or norm_ts < b["ts0"]: b["ts0"] = norm_ts
        if norm_ts > b["ts1"]: b["ts1"] = norm_ts
    raw_ev_obj, raw_et_obj = ev_get("event"), ev_get("event_type")
    if raw_ev_n is None: raw_ev_n = raw_ev_obj.strip() if type(raw_ev_obj) is str else str(raw_ev_obj or "").strip()
    ev_name = raw_ev_n or (raw_et_obj.strip() if type(raw_et_obj) is str else str(raw_et_obj or "unknown").strip()) or "unknown"
    b_ev = b["ev"]
    b_ev[ev_name] = b_ev.get(ev_name, 0) + 1
    raw_ep = ev_get("episode_id")
    ep_t: Optional[Tuple[str, int]] = (ws, raw_ep) if type(raw_ep) is int else _parse_ep_tuple(ev)
    if ep_t is not None:
        ep_l = b["ep"].setdefault(ev_name, [])
        if not (ep_l and ep_l[-1][1] == ep_t[1] and ep_l[-1][0] == ep_t[0]):
            ep_pair = [ep_t[0], ep_t[1]]
            if ep_pair not in ep_l: ep_l.append(ep_pair)

    u_et = ev_name.lower() if (raw_et_obj is raw_ev_obj or raw_et_obj is None) else (raw_et_obj.strip().lower() if type(raw_et_obj) is str else str(raw_et_obj or "").strip().lower())
    act_o, rsn_o, did_o = ev_get("action"), ev_get("reason"), ev_get("decision_id")
    act = act_o.strip() if type(act_o) is str else str(act_o or "").strip()
    rsn_l = (rsn_o.strip().lower() if type(rsn_o) is str else str(rsn_o or "below_threshold").strip().lower()) or "below_threshold"
    did = did_o.strip() if type(did_o) is str else str(did_o or "").strip()
    if not leg and raw_ev_n == "guard_decision" and act not in ("nudge", "would_deny", "deny") and ev_get("unknown_width") is not True and not (ev_get("bg_skip_reason") or "").strip():
        b["gd_n"] += 1
        cand_b, el_b = ev_get("candidate"), ev_get("eligible")
        if cand_b is True: b["cand"] += 1
        if el_b is True: b["elig"] += 1
        elif el_b is False:
            b["inelig"] += 1
            ir = (rsn_o.strip() if type(rsn_o) is str else str(rsn_o or "unspecified").strip()) or "unspecified"
            b["inelig_r"][ir] = b["inelig_r"].get(ir, 0) + 1
        if act == "none" and rsn_l in ("below_threshold", "unknown_width"):
            if cand_b is True or el_b is True or (type(ev_get("intent_score")) is int and ev["intent_score"] > 0): b["nm"] += 1
        elif _classify_trigger_reason(ev) == "near_miss":
            b["nm"] += 1
        if rsn_l == "override_local_only": b["ov"] += 1
        return d_str, syn
    if leg and u_et == "guard_decision" and act.lower() not in _TRIGGER_ACTIONS and not did:
        b["leg_gd"] += 1
        if rsn_l == "override_local_only": b["leg_ov"] += 1
        return d_str, syn
    if not leg and raw_ev_n == "soft_nudge" and u_et == "soft_nudge" and not did:
        b["sn"] += 1
        return d_str, syn
    if bulk_sa and not leg and raw_ev_n == "stop_audit" and not did:
        res_l = str(ev_get("result") or ev_get("status") or "").strip().lower()
        sa_idx = {"collected": 0, "pack_or_relay_uncollected": 1, "background_in_flight": 2, "not_applicable": 3}.get(res_l)
        if sa_idx is not None: b["sa"][sa_idx] += 1
        if u_et == "stop_audit" and ev_get("status") == "pack_or_relay_uncollected": b["sa"][4] += 1
        if not (res_l == "collected" and ep_t is not None):
            return d_str, syn
    if raw_ev_n in _SP_SPECIAL_EVENTS or raw_ev_n in ("guard_decision", "soft_nudge", "stop_audit") or u_et in ("guard_decision", "bridge_started", "bridge_collected", "stop_audit") or did:
        ts_v, keep = ev_get("ts"), _SP_KEEP_SET
        sp = {k: v for k, v in ev.items() if k in keep and v is not None and v != "" and not (k in ("unknown_width", "background_dispatched") and v is False) and not (k == "schema_version" and not leg) and not (k == "ts_utc" and v == ts_v) and not (k == "event_type" and v == raw_ev_obj)}
        if udate and udate != d_str: sp["_ud"] = udate
        sp_map.setdefault(bkey, []).append(sp)
    return d_str, syn


def _encode_inodes_for_disk(inodes: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for ik, e in inodes.items():
        ne = {k: v for k, v in e.items() if k != "sp_map"}
        if (sp_map := e.get("sp_map")):
            ne["sp_z"] = base64.b64encode(zlib.compress(json.dumps(sp_map, separators=(",", ":"), ensure_ascii=False).encode("utf-8"), 1)).decode("ascii")
        out[ik] = ne
    return out


def _decode_inode_buckets(entry: Dict[str, Any]) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, List[Dict[str, Any]]]]:
    sp_map = json.loads(zlib.decompress(base64.b64decode(entry["sp_z"])).decode("utf-8")) if entry.get("sp_z") else (dict(entry.get("sp_map") or {}))
    return {bk: {**b, "ev": dict(b["ev"]), "ep": {ek: [list(p) for p in ep] for ek, ep in b["ep"].items()}, "inelig_r": dict(b["inelig_r"]), "sa": list(b["sa"])} for bk, b in entry["buckets"].items()}, {bk: list(v) for bk, v in sp_map.items()}


def _build_inode_entry(
    fpath: Path, dev: int, ino: int, size: int, mtime_ns: int, is_active: bool, *,
    start_offset: int = 0, base_entry: Optional[Dict[str, Any]] = None,
    seen_eids: Optional[Set[str]] = None, seen_dids: Optional[Set[str]] = None, seen_aids: Optional[Dict[str, Set[str]]] = None,
    prev_eb: Sequence[Tuple[int, bytearray]] = (), prev_db: Sequence[Tuple[int, bytearray]] = (), prev_ab: Sequence[Tuple[int, bytearray]] = (),
) -> Tuple[Optional[Dict[str, Any]], int, bool]:
    """Scan bytes from start_offset up to last complete '\\n'; returns (entry, dup_eids, need_exact)."""
    exact = seen_eids is not None
    buckets, sp_map = _decode_inode_buckets(base_entry) if base_entry else ({}, {})
    phys, parsed, mal, n_eids, dups, offset, ptail = (int(base_entry["phys"]), int(base_entry["parsed"]), int(base_entry["mal"]), int(base_entry.get("n_eids", 0)), 0, start_offset, False) if base_entry else (0, 0, 0, 0, 0, 0, False)
    raw_bits = max(32768 if is_active else 2048, (max(64, size // 200) * 16))
    m_bits = min(262144, 1 << (raw_bits - 1).bit_length())
    if exact:
        m_eb = m_db = m_ab = m_bits
        f_eids: List[str] = []; f_dids: List[str] = []; f_aids: List[str] = []
    else:
        m_eb, eb_buf = _bloom_load(base_entry.get("eid_bloom")) if base_entry else (m_bits, bytearray(m_bits // 8))
        m_db, db_buf = _bloom_load(base_entry.get("did_bloom")) if base_entry else (m_bits, bytearray(m_bits // 8))
        m_ab, ab_buf = _bloom_load(base_entry.get("aid_bloom")) if base_entry else (m_bits, bytearray(m_bits // 8))
    fa, la = (tuple(base_entry["b_all"]) if base_entry and len(base_entry.get("b_all", ())) == 2 else (None, None))
    fns, lns = (tuple(base_entry["b_ns"]) if base_entry and len(base_entry.get("b_ns", ())) == 2 else (None, None))

    with open(fpath, "rb") as fh:
        if offset > 0: fh.seek(offset)
        data = fh.read()
    if data:
        ptail = is_active and not data.endswith(b"\n")
        chunk = (data[: (nl + 1)] if (nl := data.rfind(b"\n")) >= 0 else b"") if ptail else data
        if chunk:
            txt = chunk.decode("utf-8", errors="replace")
            act_trigs = tuple(t for t in _LINE_SANITIZE_TRIGGERS if t in txt)
            has_nonascii = not txt.isascii() and _EMOJI_RE.search(txt) is not None
            fast_off = chunk.isascii() and b"\r" not in chunk
            dec, emoji_re = _JSON_DECODE, _EMOJI_RE
            lines_iter: Any = txt.splitlines() if fast_off else zip(chunk.splitlines(True), txt.splitlines())
            for item_ln in lines_iter:
                if fast_off:
                    raw_line = item_ln
                    offset += len(raw_line) + 1
                else:
                    rb, raw_line = item_ln
                    offset += len(rb)
                if not raw_line or raw_line.isspace(): continue
                phys += 1
                try: clean = dec(raw_line)
                except json.JSONDecodeError: mal += 1; continue
                if type(clean) is not dict: mal += 1; continue
                if (act_trigs and any(t in raw_line for t in act_trigs)) or (has_nonascii and not raw_line.isascii() and emoji_re.search(raw_line) is not None):
                    clean = _sanitize_obj(clean)
                parsed += 1
                eid_o = clean.get("event_id")
                eid = eid_o.strip() if type(eid_o) is str else str(eid_o or "").strip()
                if eid:
                    if exact:
                        if eid in seen_eids: dups += 1; continue  # type: ignore[operator]
                        seen_eids.add(eid); f_eids.append(eid)  # type: ignore[union-attr]
                    else:
                        if _bloom_op(eb_buf, m_eb, eid) or any(_bloom_op(pb, pm, eid) for pm, pb in prev_eb) or (n_eids + 1 > m_eb // 10 and m_eb < 262144):
                            return None, 0, True
                        _bloom_op(eb_buf, m_eb, eid, add=True)
                    n_eids += 1
                ev_o = clean.get("event")
                ev_raw = ev_o.strip() if type(ev_o) is str else str(ev_o or "").strip()
                leg = _is_legacy_guard_event(clean)
                bulk_sa = True
                if ev_raw == "guard_decision" and not leg:
                    did_o = clean.get("decision_id")
                    if (did := did_o.strip() if type(did_o) is str else str(did_o or "").strip()):
                        if exact: seen_dids.add(did); f_dids.append(did)  # type: ignore[union-attr]
                        elif _bloom_op(db_buf, m_db, did) or any(_bloom_op(pb, pm, did) for pm, pb in prev_db): return None, 0, True
                        else: _bloom_op(db_buf, m_db, did, add=True)
                elif ev_raw == "stop_audit" and not leg:
                    aid_o = clean.get("audit_id") or clean.get("event_id")
                    if (aid := aid_o.strip() if type(aid_o) is str else str(aid_o or "").strip()):
                        if exact:
                            if aid in seen_aids["dup"]: bulk_sa = False  # type: ignore[index]
                            elif aid in seen_aids["all"]: seen_aids["dup"].add(aid); bulk_sa = False  # type: ignore[index]
                            else: seen_aids["all"].add(aid)  # type: ignore[index]
                            f_aids.append(aid)
                        elif _bloom_op(ab_buf, m_ab, aid) or any(_bloom_op(pb, pm, aid) for pm, pb in prev_ab):
                            return None, 0, True
                        else: _bloom_op(ab_buf, m_ab, aid, add=True)
                d_str, syn = _ingest_event_into_buckets(buckets, sp_map, clean, bulk_sa=bulk_sa, leg=leg, raw_ev_n=ev_raw)
                if d_str:
                    if fa is None: fa = d_str
                    la = d_str
                    if not syn:
                        if fns is None: fns = d_str
                        lns = d_str

    if exact:
        eb_buf, db_buf, ab_buf = _bloom_fill(m_eb, f_eids), _bloom_fill(m_db, f_dids), _bloom_fill(m_ab, f_aids)
    entry: Dict[str, Any] = {
        "dev": dev, "ino": ino, "size": size, "mtime_ns": mtime_ns, "offset": offset, "partial_tail": ptail,
        "phys": phys, "parsed": parsed, "mal": mal, "n_eids": n_eids, "b_all": [fa, la],
        "eid_bloom": [m_eb, base64.b64encode(zlib.compress(bytes(eb_buf), 1)).decode("ascii")],
        "did_bloom": [m_db, base64.b64encode(zlib.compress(bytes(db_buf), 1)).decode("ascii")],
        "aid_bloom": [m_ab, base64.b64encode(zlib.compress(bytes(ab_buf), 1)).decode("ascii")],
        "buckets": buckets, "sp_map": sp_map,
    }
    if is_active: entry["b_ns"] = [fns, lns]
    return entry, dups, False


def _load_or_update_funnel_inodes(
    t_dir: Path, stamps: Sequence[Tuple[str, str, int, int, int, int, int]],
    archive_exists: Dict[int, bool], max_archives: int, buckets_cache: Optional[Dict[str, Any]],
    *, window_days: int, include_synthetic: bool, ws_filter: Optional[str], apply_skip_older: bool = True,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any], Dict[str, Dict[str, Any]], bool]:
    valid = isinstance(buckets_cache, dict) and buckets_cache.get("version") == _FUNNEL_CACHE_VERSION and isinstance(buckets_cache.get("inodes"), dict)
    c_inodes: Dict[str, Dict[str, Any]] = buckets_cache["inodes"] if valid else {}
    skip_before: Optional[str] = None
    if apply_skip_older and ws_filter is None and any(archive_exists.values()):
        for fname, suf, dev, ino, _sz, _mt, _ia in stamps:
            if suf == "":
                cand, bk = c_inodes.get(f"{dev}:{ino}"), ("b_all" if include_synthetic else "b_ns")
                fd, ld = (cand[bk][0], cand[bk][1]) if (isinstance(cand, dict) and isinstance(cand.get(bk), list) and len(cand[bk]) == 2) else _sample_funnel_file_date_bounds(t_dir / fname, include_synthetic=include_synthetic)
                if (anchor := max(d for d in (fd, ld) if d) if (fd or ld) else None):
                    with contextlib.suppress(ValueError):
                        skip_before = _skip_before_from_cutoff((datetime.strptime(anchor, "%Y-%m-%d").date() - timedelta(days=window_days - 1)).strftime("%Y-%m-%d"))
                break

    read_stamps, skipped, earliest_skipped, new_inodes, dirty = [], [], None, {}, not valid
    for sr in stamps:
        fname, _s, dev, ino, _sz, _mt, is_act_i = sr
        ikey = f"{dev}:{ino}"
        if not is_act_i and skip_before is not None:
            cand = c_inodes.get(ikey)
            fd, ld = (cand["b_all"][0], cand["b_all"][1]) if (isinstance(cand, dict) and isinstance(cand.get("b_all"), list) and len(cand["b_all"]) == 2) else _sample_funnel_file_date_bounds(t_dir / fname, include_synthetic=True)
            if fd is not None and ld is not None and max(fd, ld) < skip_before:
                skipped.append(fname)
                earliest_skipped = min(fd, ld) if (earliest_skipped is None or min(fd, ld) < earliest_skipped) else earliest_skipped
                if ikey in c_inodes: new_inodes[ikey] = c_inodes[ikey]
                continue
        read_stamps.append(sr)

    prev_eb, prev_db, prev_ab, prev_sig, ordered, need_exact = [], [], [], [], [], (not valid)
    dup_eids = int(buckets_cache.get("last_dup_eids", 0)) if valid else 0
    if valid:
        for fname, _s, dev, ino, sz, mt, is_act_i in read_stamps:
            ikey, is_act, ce = f"{dev}:{ino}", bool(is_act_i), c_inodes.get(f"{dev}:{ino}")
            if isinstance(ce, dict) and ce.get("dev") == dev and ce.get("ino") == ino and ce.get("size") == sz and ce.get("mtime_ns") == mt and not (not is_act and ce.get("partial_tail")) and ce.get("prev_sig") == prev_sig:
                entry = ce
            else:
                can_app = isinstance(ce, dict) and ce.get("dev") == dev and ce.get("ino") == ino and isinstance(ce.get("offset"), int) and isinstance(ce.get("size"), int) and sz >= ce["offset"] and sz >= ce["size"] and (sz > ce["size"] or mt == ce.get("mtime_ns", -1) or (not is_act and ce.get("partial_tail"))) and ce.get("prev_sig") == prev_sig
                if not can_app: need_exact = True; break
                entry, _, need_exact = _build_inode_entry(t_dir / fname, dev, ino, sz, mt, is_act, start_offset=int(ce["offset"]), base_entry=ce, prev_eb=prev_eb, prev_db=prev_db, prev_ab=prev_ab)
                if need_exact or entry is None: need_exact = True; break
                entry["prev_sig"] = [list(x) for x in prev_sig]
                dirty = True
            new_inodes[ikey] = entry; ordered.append(entry)
            prev_eb.append(_bloom_load(entry.get("eid_bloom"))); prev_db.append(_bloom_load(entry.get("did_bloom"))); prev_ab.append(_bloom_load(entry.get("aid_bloom")))
            prev_sig.append([dev, ino, int(entry["offset"])])

    if need_exact:
        seen_eids, seen_dids, seen_aids = set(), set(), {"all": set(), "dup": set()}
        ordered, dup_eids, p_sig = [], 0, []
        for fname, _s, dev, ino, sz, mt, is_act_i in read_stamps:
            entry, d_inc, _ = _build_inode_entry(t_dir / fname, dev, ino, sz, mt, bool(is_act_i), seen_eids=seen_eids, seen_dids=seen_dids, seen_aids=seen_aids)
            assert entry is not None
            entry["prev_sig"] = [list(x) for x in p_sig]
            new_inodes[f"{dev}:{ino}"] = entry; ordered.append(entry); dup_eids += d_inc; p_sig.append([dev, ino, int(entry["offset"])])
        dirty = True
        if seen_aids["dup"]:
            seen_eids2, seen_dids2, ordered2, p_sig2 = set(), set(), [], []
            for fname, _s, dev, ino, sz, mt, is_act_i in read_stamps:
                e2, _, _ = _build_inode_entry(t_dir / fname, dev, ino, sz, mt, bool(is_act_i), seen_eids=seen_eids2, seen_dids=seen_dids2, seen_aids={"all": set(), "dup": seen_aids["all"]})
                assert e2 is not None
                e2["prev_sig"] = [list(x) for x in p_sig2]
                new_inodes[f"{dev}:{ino}"] = e2; ordered2.append(e2); p_sig2.append([dev, ino, int(e2["offset"])])
            ordered = ordered2

    if set(new_inodes) != set(c_inodes): dirty = True
    return ordered, {
        "files_read": [r[0] for r in read_stamps], "skipped_older_archives": skipped, "earliest_skipped_date": earliest_skipped,
        "physical_lines": sum(int(e["phys"]) + (1 if e.get("partial_tail") else 0) for e in ordered),
        "parsed_events": sum(int(e["parsed"]) for e in ordered), "malformed_lines": sum(int(e["mal"]) for e in ordered),
        "duplicate_event_ids": dup_eids, "partial_tail": any(bool(e.get("partial_tail")) for e in ordered),
        "max_archives": max_archives, "has_archive_3": archive_exists.get(3, False), "has_oldest_archive": archive_exists[max_archives],
        "has_archive_gap": any(archive_exists[k] and not archive_exists[k - 1] for k in range(2, max_archives + 1)), "last_dup_eids": dup_eids,
    }, new_inodes, dirty


def _reconstruct_sp_event(sp: Dict[str, Any], dstr: str, syn: int, ws: str, mode: str, pv: str) -> Dict[str, Any]:
    ev = {k: v for k, v in sp.items() if k != "_ud"}
    ev.setdefault("synthetic", bool(syn))
    for k, val in (("workspace_hash", ws), ("mode", mode), ("policy_version", pv), ("date_local", dstr)):
        if val and k not in ev: ev[k] = val
    ev.setdefault("schema_version", 2)
    if "ts_utc" not in ev and "ts" in ev: ev["ts_utc"] = ev["ts"]
    if "event_type" not in ev and "event" in ev: ev["event_type"] = ev["event"]
    return ev


def _merge_decision_subset_from_buckets(buckets: Sequence[Tuple[str, int, str, str, str, Dict[str, Any], List[Dict[str, Any]]]], *, pre_sp_v2: Optional[Sequence[Dict[str, Any]]] = None) -> Dict[str, Any]:
    gd_n = cand = elig = inelig = nm = 0
    inelig_r: Dict[str, int] = {}
    sp_v2: List[Dict[str, Any]] = [] if pre_sp_v2 is None else list(pre_sp_v2)
    for dstr, syn, ws, mode, pv, b, sp_list in buckets:
        gd_n += b["gd_n"]; cand += b["cand"]; elig += b["elig"]; inelig += b["inelig"]; nm += b["nm"]
        for r, c in b["inelig_r"].items(): inelig_r[r] = inelig_r.get(r, 0) + c
        if pre_sp_v2 is None:
            for sp in sp_list:
                if ("schema_version" not in sp or _parse_schema_major(sp.get("schema_version")) >= 2) and not _is_legacy_guard_event(rev := _reconstruct_sp_event(sp, dstr, syn, ws, mode, pv)):
                    sp_v2.append(rev)
    sub = _summarize_decision_subset(sp_v2)
    sub["total_guard_decisions"] += gd_n; sub["candidate"] += cand; sub["eligible"] += elig; sub["ineligible"] += inelig
    sub["by_reason"]["near_miss"] = sub["by_reason"].get("near_miss", 0) + nm
    for r, c in inelig_r.items(): sub["ineligible_by_reason"][r] = sub["ineligible_by_reason"].get(r, 0) + c
    sub["ineligible_by_reason"] = dict(sorted(sub["ineligible_by_reason"].items()))
    return sub


def _build_usage_daily_map(ordered_entries: Sequence[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    days: Dict[str, Dict[str, Any]] = {}
    for entry in ordered_entries:
        sp_map = entry.get("sp_map") if entry.get("sp_map") is not None else (json.loads(zlib.decompress(base64.b64decode(entry["sp_z"])).decode("utf-8")) if entry.get("sp_z") else {})
        for bkey, b in entry["buckets"].items():
            dstr, syn_s, ws, mode, pv = bkey.split("\x1f", 4)
            dk = f"{dstr}|{syn_s}"
            d = days.setdefault(dk, {"checks": 0, "ov": 0, "stop_unc": 0, "tot": 0, "ev": 0, "hv": 0, "rb": 0, "bg": 0, "by_r": {}, "by_a": {}, "st": {}, "co": {}, "td": {}, "te": {}})
            d["checks"] += b["gd_n"] + b["leg_gd"]; d["ov"] += b["ov"] + b["leg_ov"]; d["stop_unc"] += b["sa"][4]
            for sp in (sp_map.get(bkey) or ()):
                et = str(sp.get("event_type") or sp.get("event") or "").strip().lower()
                ud = str(sp.get("_ud") or "") or dstr
                ep_k = f"{str(sp.get('session_hash') or sp.get('session_key') or sp.get('conversation_hash') or ws or '')}\x1f{int(sp.get('episode_id') or 1)}"
                if et == "guard_decision":
                    d["checks"] += 1
                    act, rsn = str(sp.get("action") or "none").strip().lower(), str(sp.get("reason") or "below_threshold").strip().lower()
                    if rsn == "override_local_only": d["ov"] += 1
                    if act in _TRIGGER_ACTIONS:
                        w = 1 + max(0, int(sp.get("suppressed_count") or 0))
                        d["tot"] += w; d["by_a"][act] = d["by_a"].get(act, 0) + w; d["by_r"][rsn] = d["by_r"].get(rsn, 0) + w
                        if bool(sp.get("background_dispatched")): d["bg"] += w
                        if rsn == "everyday_intent_prompt": d["ev"] += w
                        elif rsn == "heavy_intent_prompt": d["hv"] += w
                        elif rsn in _USAGE_READ_BUDGET_REASONS: d["rb"] += w
                        if (did := str(sp.get("decision_id") or "").strip()): d["td"][did] = ud
                        d["te"][ep_k] = ud
                elif et == "bridge_started": d["st"][ep_k] = str(sp.get("last_decision_id") or "").strip()
                elif et == "bridge_collected": d["co"][ep_k] = str(sp.get("last_decision_id") or "").strip()
                elif et == "stop_audit" and str(sp.get("status") or "") == "pack_or_relay_uncollected": d["stop_unc"] += 1
    return days


def _save_funnel_caches(t_dir: Path, max_archives: int, snaps: Dict[str, Any], usage_daily: Optional[Dict[str, Any]], new_inodes: Optional[Dict[str, Dict[str, Any]]] = None, dup_eids: int = 0) -> None:
    if not _can_write_funnel_cache(t_dir): return
    with contextlib.suppress(OSError):
        if (old_rows := t_dir / _FUNNEL_ROWS_CACHE_FILENAME).is_file(): old_rows.unlink()
        meta_obj: Dict[str, Any] = {"version": _FUNNEL_CACHE_VERSION, "max_archives": max_archives, "snapshots": snaps}
        if usage_daily is not None: meta_obj["usage_daily"] = usage_daily
        _atomic_write_text(t_dir / _FUNNEL_CACHE_FILENAME, json.dumps(meta_obj, separators=(",", ":"), ensure_ascii=False), fsync=False)
        if new_inodes is not None:
            _atomic_write_text(t_dir / _FUNNEL_BUCKETS_CACHE_FILENAME, json.dumps({"version": _FUNNEL_CACHE_VERSION, "last_dup_eids": dup_eids, "inodes": _encode_inodes_for_disk(new_inodes)}, separators=(",", ":"), ensure_ascii=False), fsync=False)


def _merge_stop_audits_from_buckets(buckets: Sequence[Tuple[str, int, str, str, str, Dict[str, Any], List[Dict[str, Any]]]], sp_v2: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    res = _summarize_stop_audits(sp_v2)
    c, u, bg, na = sum(b["sa"][0] for _, _, _, _, _, b, _ in buckets if b["n"] > b["leg"]), sum(b["sa"][1] for _, _, _, _, _, b, _ in buckets if b["n"] > b["leg"]), sum(b["sa"][2] for _, _, _, _, _, b, _ in buckets if b["n"] > b["leg"]), sum(b["sa"][3] for _, _, _, _, _, b, _ in buckets if b["n"] > b["leg"])
    if c == 0 and u == 0 and bg == 0 and na == 0:
        return res
    app_n = res["applicable_audits"] + c + u
    unc_n = res["pack_or_relay_uncollected"] + u
    return {"applicable_audits": app_n, "pack_or_relay_uncollected": unc_n, "background_in_flight_audits": res["background_in_flight_audits"] + bg, "not_applicable_audits": res["not_applicable_audits"] + na, "uncollected_rate": round(unc_n / app_n, 6) if app_n > 0 else None}


def summarize_guard_funnel(telemetry_dir: Path, *, days: int = 14, include_synthetic: bool = False, workspace_hash: Optional[str] = None) -> Dict[str, Any]:
    """Read, deduplicate, aggregate, and evaluate readiness for guard_funnel.jsonl (+ .1..5)."""
    t_dir, window_days = Path(telemetry_dir).expanduser().resolve(), max(1, int(days))
    ws_filter = workspace_hash.strip() if isinstance(workspace_hash, str) and workspace_hash.strip() else None
    now_utc = datetime.now(timezone.utc)
    now_ep, max_arch = now_utc.timestamp(), _resolve_funnel_max_archives()
    stamps, arch_exists = _collect_funnel_file_stamps(t_dir, max_arch)
    stamp_list, q_key = [[fn, ino, sz, mt] for fn, _s, _dv, ino, sz, mt, _ia in stamps], f"{window_days}|{1 if include_synthetic else 0}|{ws_filter or ''}"
    cache_path = t_dir / _FUNNEL_CACHE_FILENAME
    try:
        cst = cache_path.stat()
        meta_sig = (cst.st_dev, cst.st_ino, cst.st_size, cst.st_mtime_ns)
    except OSError:
        meta_sig = None
    if stamps and meta_sig is not None and (mem := _FUNNEL_SNAP_MEM.get((str(t_dir), q_key))) is not None:
        m_stamps, m_sig, m_nmat, m_ut, m_today, m_res = mem
        if m_sig == meta_sig and m_stamps == stamp_list and (m_nmat is None or now_ep < m_nmat) and ((not m_ut) or m_today == _local_today_str()):
            return m_res

    meta_cache = _read_json_dict_safe(cache_path) if stamps else None
    if stamps and isinstance(meta_cache, dict) and meta_cache.get("version") == _FUNNEL_CACHE_VERSION and meta_cache.get("max_archives") == max_arch:
        snap = (meta_cache.get("snapshots") or {}).get(q_key)
        if isinstance(snap, dict) and snap.get("file_stamps") == stamp_list and isinstance(snap.get("summary"), dict):
            nmat = snap.get("next_maturity_epoch")
            if (nmat is None or now_ep < float(nmat)) and ((not snap.get("uses_local_today")) or snap.get("local_today") == _local_today_str()):
                if len(_FUNNEL_SNAP_MEM) >= 32: _FUNNEL_SNAP_MEM.clear()
                _FUNNEL_SNAP_MEM[(str(t_dir), q_key)] = (stamp_list, meta_sig, float(nmat) if nmat is not None else None, bool(snap.get("uses_local_today")), str(snap.get("local_today") or ""), snap["summary"])
                return snap["summary"]

    buckets_cache = _read_json_dict_safe(t_dir / _FUNNEL_BUCKETS_CACHE_FILENAME) if stamps else None
    ordered_entries, read_meta, new_inodes, dirty = _load_or_update_funnel_inodes(t_dir, stamps, arch_exists, max_arch, buckets_cache, window_days=window_days, include_synthetic=include_synthetic, ws_filter=ws_filter)
    all_buckets, synth_excluded, file_dates, scoped_dates, cov_start, cov_end = [], 0, [], [], None, None
    for entry in ordered_entries:
        sp_map = entry.get("sp_map") if entry.get("sp_map") is not None else (json.loads(zlib.decompress(base64.b64decode(entry["sp_z"])).decode("utf-8")) if entry.get("sp_z") else {})
        for bkey, b in entry["buckets"].items():
            dstr, syn_s, ws, mode, pv = bkey.split("\x1f", 4)
            syn = int(syn_s)
            if syn and not include_synthetic: synth_excluded += b["n"]; continue
            if dstr: file_dates.append(dstr)
            if ws_filter is not None and ws != ws_filter: continue
            all_buckets.append((dstr, syn, ws, mode, pv, b, sp_map.get(bkey) or ()))
            if dstr: scoped_dates.append(dstr)
            if b["ts0"] and (cov_start is None or b["ts0"] < cov_start): cov_start = b["ts0"]
            if b["ts1"] and (cov_end is None or b["ts1"] > cov_end): cov_end = b["ts1"]

    anchor_str = max(scoped_dates or file_dates) if (scoped_dates or file_dates) else _local_today_str()
    try: anchor_dt = datetime.strptime(anchor_str, "%Y-%m-%d").date()
    except ValueError:
        anchor_dt = datetime.strptime(_local_today_str(), "%Y-%m-%d").date()
        anchor_str = anchor_dt.strftime("%Y-%m-%d")
    cutoff_str = (anchor_dt - timedelta(days=window_days - 1)).strftime("%Y-%m-%d")
    earliest_list = file_dates + ([str(read_meta["earliest_skipped_date"])] if read_meta.get("earliest_skipped_date") else [])
    file_earliest = min(earliest_list) if earliest_list else None
    win_incomplete = bool(read_meta["has_archive_gap"]) or (bool(read_meta["has_oldest_archive"]) and (file_earliest is None or file_earliest > cutoff_str))
    win_buckets = [bt for bt in all_buckets if not bt[0] or bt[0] >= cutoff_str]

    obs_cnt, obs_gd_dids, obs_dids, obs_eps, sp_v2_all, by_mode_b, by_pv_b = {}, 0, {}, {}, [], {}, {}
    for bt in win_buckets:
        dstr, syn, ws, mode, pv, b, sp_list = bt
        for en, c in b["ev"].items(): obs_cnt[en] = obs_cnt.get(en, 0) + c
        for en, ep_l in b["ep"].items(): obs_eps.setdefault(en, set()).update((p[0], int(p[1])) for p in ep_l)
        obs_gd_dids += b["gd_n"]
        for sp in sp_list:
            rev = _reconstruct_sp_event(sp, dstr, syn, ws, mode, pv)
            en = str(rev.get("event") or rev.get("event_type") or "unknown").strip() or "unknown"
            if (did := str(rev.get("decision_id") or "").strip()): obs_dids.setdefault(en, set()).add(did)
            if not _is_legacy_guard_event(rev): sp_v2_all.append(rev)
        if b["n"] > b["leg"]:
            by_mode_b.setdefault(mode, []).append(bt)
            by_pv_b.setdefault(pv or "unknown", []).append(bt)

    dec_all = _merge_decision_subset_from_buckets(win_buckets, pre_sp_v2=sp_v2_all)
    runs_summary = _summarize_bridge_runs(sp_v2_all, dec_all)
    dec_all.pop("_role_counted_dids", None)
    by_mode_sp: Dict[str, List[Dict[str, Any]]] = {}
    by_pv_sp: Dict[str, List[Dict[str, Any]]] = {}
    for rev in sp_v2_all:
        by_mode_sp.setdefault(str(rev.get("mode") or "unknown").strip() or "unknown", []).append(rev)
        by_pv_sp.setdefault(str(rev.get("policy_version") or "").strip() or "unknown", []).append(rev)
    dec_by_mode = {m: {k: v for k, v in _merge_decision_subset_from_buckets(bts, pre_sp_v2=by_mode_sp.get(m, ())).items() if k != "_role_counted_dids"} for m, bts in sorted(by_mode_b.items())}
    dec_by_pv = {p: {k: v for k, v in _merge_decision_subset_from_buckets(bts, pre_sp_v2=by_pv_sp.get(p, ())).items() if k != "_role_counted_dids"} for p, bts in sorted(by_pv_b.items())}

    pv_latest_ts: Dict[str, str] = {}
    for _d, _s, _w, _m, pv, b, _sp in win_buckets:
        if pv and b["n"] > b["leg"] and (pv not in pv_latest_ts or b["rts1"] > pv_latest_ts[pv]): pv_latest_ts[pv] = b["rts1"]
    active_pv = max(pv_latest_ts, key=lambda pv: (_policy_version_sort_key(pv), pv_latest_ts[pv])) if pv_latest_ts else None
    pv_bts = by_pv_b.get(active_pv, []) if active_pv is not None else []
    pv_sp_v2 = [ev for ev in sp_v2_all if str(ev.get("policy_version") or "").strip() == active_pv] if active_pv is not None else []
    pv_soft = sum(b["sn"] for _, _, _, _, _, b, _ in pv_bts) + sum(1 for ev in pv_sp_v2 if str(ev.get("event") or "") == "soft_nudge" or (str(ev.get("event") or "") == "guard_decision" and str(ev.get("action") or "") == "nudge"))

    result = _sanitize_obj({
        "schema_version": 2, "window_days": window_days, "cutoff_date": cutoff_str, "anchor_date": anchor_str, "workspace_hash": ws_filter, "include_synthetic": bool(include_synthetic), "synthetic_included": bool(include_synthetic),
        "ingestion": {"files_read": read_meta["files_read"], "physical_lines": read_meta["physical_lines"], "parsed_events": read_meta["parsed_events"], "malformed_lines": read_meta["malformed_lines"], "legacy_events": sum(b["leg"] for _, _, _, _, _, b, _ in win_buckets), "synthetic_excluded": synth_excluded, "synthetic_included": bool(include_synthetic), "duplicate_event_ids": read_meta["duplicate_event_ids"], "unique_events": sum(b["n"] for _, _, _, _, _, b, _ in win_buckets), "partial_tail": read_meta["partial_tail"], "coverage_start": cov_start, "coverage_end": cov_end, "window_incomplete_due_to_rotation": win_incomplete},
        "observations": {en: {"events": cnt, "distinct_decision_id": len(obs_dids.get(en, ())) + (obs_gd_dids if en == "guard_decision" else 0), "distinct_episode_id": len(obs_eps.get(en, ()))} for en, cnt in sorted(obs_cnt.items())},
        "decisions": {**dec_all, "by_mode": dec_by_mode, "by_policy_version": dec_by_pv},
        "conversion": {**_compute_conversion(dec_all), "conversion_rate_pct": runs_summary["conversion_rate_pct"]},
        "by_reason": dict(dec_all["by_reason"]), "by_role": dict(runs_summary["combined_by_role"]), "bg_skip_reasons": dict(dec_all["bg_skip_reasons"]), "conversion_rate_pct": runs_summary["conversion_rate_pct"],
        "bridge_runs": {k: runs_summary[k] for k in ("total_runs", "by_status", "by_role", "nudges_total", "converted_nudges", "conversion_rate_pct")},
        "bridge": _summarize_bridge_episodes(sp_v2_all, now_utc), "stop_audit": _merge_stop_audits_from_buckets(win_buckets, sp_v2_all),
        "readiness": _evaluate_guard_readiness_from_parts(dec_by_pv.get(active_pv, _summarize_decision_subset([])) if active_pv else _summarize_decision_subset([]), _summarize_bridge_episodes(pv_sp_v2, now_utc, cross_version_events=sp_v2_all), _merge_stop_audits_from_buckets(pv_bts, pv_sp_v2), active_pv=active_pv, pv_dates={d for d, _, _, _, _, b, _ in pv_bts if d and b["n"] > b["leg"]}, soft_nudges=pv_soft, malformed_lines=read_meta["malformed_lines"], window_incomplete_due_to_rotation=win_incomplete),
    })

    if stamps and _can_write_funnel_cache(t_dir):
        snaps = dict(meta_cache.get("snapshots") or {}) if (isinstance(meta_cache, dict) and meta_cache.get("version") == _FUNNEL_CACHE_VERSION and meta_cache.get("max_archives") == max_arch and isinstance(meta_cache.get("snapshots"), dict)) else {}
        started_ep: Dict[Tuple[str, int], Optional[float]] = {}
        coll_ep: Set[Tuple[str, int]] = set()
        for ev in sp_v2_all:
            if (ek := _parse_ep_tuple(ev)) is None: continue
            if (en := str(ev.get("event") or "").strip()) == "bridge_collected" or (en == "stop_audit" and str(ev.get("result") or ev.get("status") or "").strip().lower() == "collected"):
                coll_ep.add(ek)
            elif en == "bridge_started":
                tep = dt.timestamp() if (dt := _parse_ts_utc(ev.get("ts") or ev.get("ts_utc"))) is not None else None
                if ek not in started_ep or (tep is not None and (started_ep[ek] is None or tep < started_ep[ek])): started_ep[ek] = tep  # type: ignore[operator]
        next_mat: Optional[float] = None
        for ek, st_ep in started_ep.items():
            if ek not in coll_ep and st_ep is not None and (m := st_ep + BRIDGE_MATURE_SECONDS) > now_ep:
                next_mat = m if (next_mat is None or m < next_mat) else next_mat
        snaps[q_key] = {"file_stamps": stamp_list, "next_maturity_epoch": next_mat, "uses_local_today": not bool(scoped_dates or file_dates), "local_today": _local_today_str(), "summary": result}
        while len(snaps) > _FUNNEL_SNAPSHOT_LIMIT and (k0 := next(iter(snaps))) != q_key: snaps.pop(k0, None)
        usage_daily = (meta_cache.get("usage_daily") if isinstance(meta_cache, dict) else None)
        if not read_meta["skipped_older_archives"] and (dirty or not isinstance(usage_daily, dict) or usage_daily.get("file_stamps") != stamp_list):
            usage_daily = {"file_stamps": stamp_list, "days": _build_usage_daily_map(ordered_entries)}
            _USAGE_DAILY_MEM[str(t_dir)] = (stamp_list, usage_daily)
        _save_funnel_caches(t_dir, max_arch, snaps, usage_daily, new_inodes if dirty else None, read_meta["duplicate_event_ids"])
        try:
            cst2 = cache_path.stat()
            if len(_FUNNEL_SNAP_MEM) >= 32: _FUNNEL_SNAP_MEM.clear()
            _FUNNEL_SNAP_MEM[(str(t_dir), q_key)] = (stamp_list, (cst2.st_dev, cst2.st_ino, cst2.st_size, cst2.st_mtime_ns), next_mat, not bool(scoped_dates or file_dates), _local_today_str(), result)
        except OSError: pass
    return result


def _aggregate_auto_trigger_events(sp_events: Sequence[Dict[str, Any]], *, today_str: str, bulk_checks: int = 0, bulk_overrides: int = 0, bulk_stop_unc: int = 0) -> Dict[str, Any]:
    """Aggregate auto-trigger conversion metrics from filtered special/lifecycle events + bulk counters."""
    started_eps, collected_eps, stop_unc, by_reason, by_action, trig_dids, trig_eps, trig_day, foll_day = {}, {}, bulk_stop_unc, {}, {}, {}, {}, {}, {}
    tot_checks, tot_trig, everyday, heavy, rb, bg_disp, ov_cnt = bulk_checks, 0, 0, 0, 0, 0, bulk_overrides
    for ev in sp_events:
        etype = str(ev.get("event_type") or ev.get("event") or "").strip().lower()
        ep_key = (str(ev.get("session_hash") or ev.get("session_key") or ev.get("conversation_hash") or ev.get("workspace_hash") or ""), int(ev.get("episode_id") or 1))
        dstr = str(ev.get("_ud") or "") or _usage_date_str_raw(ev) or today_str
        if etype == "guard_decision":
            tot_checks += 1
            act, rsn = str(ev.get("action") or "none").strip().lower(), str(ev.get("reason") or "below_threshold").strip().lower()
            if rsn == "override_local_only": ov_cnt += 1
            if act in _TRIGGER_ACTIONS:
                w = 1 + max(0, int(ev.get("suppressed_count") or 0))
                tot_trig += w; by_action[act] = by_action.get(act, 0) + w; by_reason[rsn] = by_reason.get(rsn, 0) + w; trig_day[dstr] = trig_day.get(dstr, 0) + w
                if bool(ev.get("background_dispatched")): bg_disp += w
                if rsn == "everyday_intent_prompt": everyday += w
                elif rsn == "heavy_intent_prompt": heavy += w
                elif rsn in _USAGE_READ_BUDGET_REASONS: rb += w
                if (did := str(ev.get("decision_id") or "").strip()): trig_dids[did] = dstr
                trig_eps[ep_key] = dstr
        elif etype == "bridge_started": started_eps[ep_key] = ev
        elif etype == "bridge_collected": collected_eps[ep_key] = ev
        elif etype == "stop_audit" and str(ev.get("status") or "") == "pack_or_relay_uncollected": stop_unc += 1

    followed_eps: Set[Tuple[str, int]] = set()
    for ep_key, ev in list(started_eps.items()) + list(collected_eps.items()):
        if ep_key in followed_eps: continue
        ldid = str(ev.get("last_decision_id") or "").strip()
        target_d = trig_dids.get(ldid) if (ldid and ldid in trig_dids) else trig_eps.get(ep_key)
        if target_d is not None:
            followed_eps.add(ep_key); foll_day[target_d] = foll_day.get(target_d, 0) + 1
    dist_ep, foll_n = len(trig_eps), len(followed_eps)
    denom = dist_ep if dist_ep > 0 else tot_trig
    return {
        "total_guard_checks": tot_checks, "total_triggers": tot_trig, "distinct_triggered_episodes": dist_ep,
        "everyday_triggers": everyday, "heavy_triggers": heavy, "read_budget_triggers": rb, "background_dispatched_triggers": bg_disp,
        "override_local_only_count": ov_cnt, "by_reason": by_reason, "by_action": by_action,
        "episodes_started": len(started_eps), "episodes_collected": len(collected_eps), "triggers_followed": foll_n,
        "conversion_rate_pct": min(100.0, round(100.0 * foll_n / denom, 1) if denom > 0 else 0.0),
        "stop_uncollected_count": stop_unc, "triggers_by_day": trig_day, "followed_by_day": foll_day,
    }


def summarize_guard_funnel_auto_triggers(telemetry_dir: Path, *, today_only: bool, today_str: str, since_date: Optional[str], include_synthetic: bool) -> Dict[str, Any]:
    """Day-granularity auto-trigger summary reading directly from the (st_dev, st_ino) bucket cache."""
    t_dir, max_arch = Path(telemetry_dir).expanduser().resolve(), _resolve_funnel_max_archives()
    stamps, arch_exists = _collect_funnel_file_stamps(t_dir, max_arch)
    if not stamps:
        return _aggregate_auto_trigger_events((), today_str=today_str)
    stamp_list = [[fn, ino, sz, mt] for fn, _s, _dv, ino, sz, mt, _ia in stamps]
    mem = _USAGE_DAILY_MEM.get(str(t_dir))
    usage_daily = mem[1] if (mem is not None and mem[0] == stamp_list) else None
    meta_cache: Optional[Dict[str, Any]] = None
    if usage_daily is None:
        meta_cache = _read_json_dict_safe(t_dir / _FUNNEL_CACHE_FILENAME)
        if isinstance(meta_cache, dict) and meta_cache.get("version") == _FUNNEL_CACHE_VERSION and isinstance(ud := meta_cache.get("usage_daily"), dict) and ud.get("file_stamps") == stamp_list:
            usage_daily = ud
            _USAGE_DAILY_MEM[str(t_dir)] = (stamp_list, usage_daily)

    if usage_daily is None:
        buckets_cache = _read_json_dict_safe(t_dir / _FUNNEL_BUCKETS_CACHE_FILENAME)
        ordered_entries, read_meta, new_inodes, dirty = _load_or_update_funnel_inodes(t_dir, stamps, arch_exists, max_arch, buckets_cache, window_days=36500, include_synthetic=include_synthetic, ws_filter=None, apply_skip_older=False)
        usage_daily = {"file_stamps": stamp_list, "days": _build_usage_daily_map(ordered_entries)}
        _USAGE_DAILY_MEM[str(t_dir)] = (stamp_list, usage_daily)
        snaps = dict(meta_cache.get("snapshots") or {}) if (isinstance(meta_cache, dict) and meta_cache.get("version") == _FUNNEL_CACHE_VERSION and isinstance(meta_cache.get("snapshots"), dict)) else {}
        _save_funnel_caches(t_dir, max_arch, snaps, usage_daily, new_inodes if dirty else None, read_meta["duplicate_event_ids"])

    tot_checks = tot_trig = ev_t = hv_t = rb_t = bg_t = ov_cnt = stop_unc = 0
    by_r, by_a, st_eps, co_eps, tr_dids, tr_eps, trig_day, foll_day = {}, {}, {}, {}, {}, {}, {}, {}
    for dk, d in usage_daily["days"].items():
        dstr, syn_s = dk.split("|", 1)
        if int(syn_s) and not include_synthetic: continue
        eff_d = dstr or today_str
        if (today_only and eff_d != today_str) or (not today_only and since_date and eff_d < since_date): continue
        tot_checks += d["checks"]; ov_cnt += d["ov"]; stop_unc += d["stop_unc"]; tot_trig += d["tot"]
        ev_t += d["ev"]; hv_t += d["hv"]; rb_t += d["rb"]; bg_t += d["bg"]
        for k, v in d["by_r"].items(): by_r[k] = by_r.get(k, 0) + v
        for k, v in d["by_a"].items(): by_a[k] = by_a.get(k, 0) + v
        if d["tot"]: trig_day[eff_d] = trig_day.get(eff_d, 0) + d["tot"]
        st_eps.update(d["st"]); co_eps.update(d["co"])
        for did, ud in d["td"].items(): tr_dids[did] = ud or eff_d
        for ek, ud in d["te"].items(): tr_eps[ek] = ud or eff_d
    followed: Set[str] = set()
    for ep_k, ldid in list(st_eps.items()) + list(co_eps.items()):
        if ep_k in followed: continue
        td = tr_dids.get(ldid) if (ldid and ldid in tr_dids) else tr_eps.get(ep_k)
        if td is not None:
            followed.add(ep_k); foll_day[td] = foll_day.get(td, 0) + 1
    dist_ep, foll_n = len(tr_eps), len(followed)
    denom = dist_ep if dist_ep > 0 else tot_trig
    return {
        "total_guard_checks": tot_checks, "total_triggers": tot_trig, "distinct_triggered_episodes": dist_ep,
        "everyday_triggers": ev_t, "heavy_triggers": hv_t, "read_budget_triggers": rb_t, "background_dispatched_triggers": bg_t,
        "override_local_only_count": ov_cnt, "by_reason": by_r, "by_action": by_a,
        "episodes_started": len(st_eps), "episodes_collected": len(co_eps), "triggers_followed": foll_n,
        "conversion_rate_pct": min(100.0, round(100.0 * foll_n / denom, 1) if denom > 0 else 0.0),
        "stop_uncollected_count": stop_unc, "triggers_by_day": trig_day, "followed_by_day": foll_day,
    }


def _parse_iso_epoch_analytics(val: Optional[str]) -> Optional[float]:
    if not val or not (s := str(val).strip()): return None
    if s.endswith("Z"): s = s[:-1] + "+00:00"
    try: dt = datetime.fromisoformat(s)
    except ValueError: return None
    return (dt.replace(tzinfo=datetime.now().astimezone().tzinfo) if dt.tzinfo is None else dt).timestamp()


def _summarize_offload_window(events_path: Path, *, days: int, include_synthetic: bool, include_uncollected: bool, extra_dates: Sequence[str] = (), since_ts: Optional[float] = None, until_ts: Optional[float] = None, with_scenarios: bool = False) -> Tuple[Dict[str, Any], str, str, int]:
    raw_ev = _read_events(events_path)
    synth_cnt = sum(1 for e in raw_ev if e.get("synthetic") is True)
    filt_ev = list(raw_ev) if include_synthetic else [e for e in raw_ev if not e.get("synthetic")]
    obs_dates = list(extra_dates) + [str(e.get("date_local") or "") for e in filt_ev if e.get("date_local")]
    anchor_str = max(obs_dates) if obs_dates else _local_today_str()
    try: anchor_dt = datetime.strptime(anchor_str, "%Y-%m-%d").date()
    except ValueError: anchor_dt = datetime.strptime(_local_today_str(), "%Y-%m-%d").date()
    w_days = max(1, int(days))
    cutoff_str = (anchor_dt - timedelta(days=w_days - 1)).strftime("%Y-%m-%d")
    if since_ts is not None or until_ts is not None:
        win_ev = [e for e in filt_ev if (ep := _parse_iso_epoch_analytics(str(e.get("ts_utc") or e.get("ts") or ""))) is not None and (since_ts is None or ep >= since_ts) and (until_ts is None or ep < until_ts)]
    else:
        win_ev = [e for e in filt_ev if not e.get("date_local") or str(e["date_local"]) >= cutoff_str]
    tasks, pending = _deduplicate_task_events(win_ev, include_uncollected=include_uncollected)
    if with_scenarios:
        for t in tasks: t["scenario"] = _classify_analytics_scenario(t)
    totals = _aggregate_task_bucket(tasks)
    offload: Dict[str, Any] = {"raw_event_count": len(win_ev), "excluded_synthetic_events": 0 if include_synthetic else synth_cnt, "include_synthetic": bool(include_synthetic), "unique_completed_tasks": totals["tasks"], "pending_pack_tasks": pending, **totals, "by_channel": _group_tasks_by(tasks, "channel"), "by_task_type": _group_tasks_by(tasks, "task_type"), "by_web_model": _group_tasks_by(tasks, "web_model"), "by_date": _group_tasks_by(tasks, "date_local", sort_by_key=True)}
    if with_scenarios:
        offload["large_file_direct_saved_est"] = sum(int(t.get("direct_tokens_saved_est") or 0) for t in tasks if t.get("scenario") == "large_file_or_diff")
        offload["by_scenario"] = _group_tasks_by(tasks, "scenario")
    return offload, anchor_str, cutoff_str, w_days


def compute_usage_report(telemetry_dir: Path, *, days: int = 14, include_synthetic: bool = False, include_uncollected: bool = False, workspace_hash: Optional[str] = None) -> Dict[str, Any]:
    """Compute unified trigger-observability and offload usage summary from telemetry_dir or bridge_root."""
    cand = Path(telemetry_dir).expanduser().resolve()
    t_dir = (cand / "telemetry").resolve() if (not (cand / "guard_funnel.jsonl").is_file() and not (cand / "offload_events.jsonl").is_file() and (cand / "telemetry").is_dir()) else cand
    w_days = max(1, int(days))
    gf = summarize_guard_funnel(t_dir, days=w_days, include_synthetic=include_synthetic, workspace_hash=workspace_hash)
    offload, anchor_str, cutoff_str, _ = _summarize_offload_window(t_dir / "offload_events.jsonl", days=w_days, include_synthetic=include_synthetic, include_uncollected=include_uncollected)
    by_role = dict(gf.get("by_role") or {r: 0 for r in _CANONICAL_ROLES})
    if sum(by_role.values()) == 0:
        for mn, st in offload["by_web_model"].items():
            if mn and mn != "unspecified":
                nr = normalize_role_label(mn); by_role[nr] = by_role.get(nr, 0) + int(st.get("tasks") or 0)
    return _sanitize_obj({"schema_version": ANALYTICS_VERSION, "window_days": w_days, "cutoff_date": cutoff_str, "anchor_date": anchor_str, "include_synthetic": bool(include_synthetic), "by_reason": dict(gf["by_reason"]), "by_role": by_role, "bg_skip_reasons": dict(gf["bg_skip_reasons"]), "conversion_rate_pct": gf["conversion_rate_pct"], "bridge_runs": dict(gf["bridge_runs"]), "guard_funnel": gf, "offload_summary": offload})


def build_analytics_report(
    telemetry_dir: Path, *, days: int = 14, since_iso: Optional[str] = None, until_iso: Optional[str] = None,
    complete_days_only: bool = False, include_synthetic: bool = False, include_uncollected: bool = False,
    usage_json_path: Optional[Path] = None, usage_by_day_md_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Build Before/After AGY + offload attribution report dictionary."""
    t_dir = Path(telemetry_dir).expanduser().resolve()
    json_p, md_p = _resolve_usage_paths(usage_json_path, usage_by_day_md_path)
    loaded_b = _read_json_dict_safe(t_dir / "baseline_before_bridge.json")
    baseline_frozen, baseline = (loaded_b is not None), (_sanitize_obj(loaded_b) if loaded_b is not None else _build_baseline_dict(json_p, md_p, frozen_at_utc=None))
    b_date = str(baseline.get("baseline_date") or _local_today_str())

    daily_map = {str(r["date"]): r for r in (baseline.get("daily_totals") or []) if isinstance(r, dict) and r.get("date")}
    for r in parse_usage_by_day_markdown(md_p):
        if not (baseline_frozen and str(r["date"]) <= b_date): daily_map[str(r["date"])] = r
    all_daily = [daily_map[d] for d in sorted(daily_map)]

    offload, anchor_str, cutoff_str, w_days = _summarize_offload_window(
        t_dir / "offload_events.jsonl", days=days, include_synthetic=include_synthetic, include_uncollected=include_uncollected,
        extra_dates=[r["date"] for r in all_daily], since_ts=_parse_iso_epoch_analytics(since_iso), until_ts=_parse_iso_epoch_analytics(until_iso), with_scenarios=True,
    )
    today_str = _local_today_str()
    win_daily = [r for r in all_daily if str(r["date"]) >= cutoff_str]
    incomplete_excl = [str(r["date"]) for r in win_daily if complete_days_only and str(r.get("date") or "") == today_str]
    if complete_days_only: win_daily = [r for r in win_daily if str(r.get("date") or "") != today_str]

    pre_rows, post_rows = [r for r in win_daily if str(r["date"]) <= b_date], [r for r in win_daily if str(r["date"]) > b_date]
    pre_agg, post_agg = _aggregate_daily_rows(pre_rows), _aggregate_daily_rows(post_rows)
    if (post_n := post_agg["days_count"]) == 0:
        comp_st, samp_ok, banner = "baseline_only", False, f"BASELINE ONLY (0 post-bridge days after {b_date}; >=3 days required for before/after claims). No post-bridge daily averages or deltas are fabricated."
    elif post_n < 3:
        comp_st, samp_ok, banner = "early_post_bridge", False, f"EARLY SAMPLE ({post_n} post-bridge day(s) after {b_date}; <3 days minimum). Treat post-bridge daily deltas as preliminary."
    else:
        comp_st, samp_ok, banner = "comparable", True, f"COMPARABLE WINDOW ({pre_agg['days_count']} pre-bridge days vs {post_n} post-bridge days after {b_date})."

    _abs = lambda a, b, d=2: None if (a is None or b is None) else round(a - b, d)
    _pct = lambda a, b: None if (a is None or b is None or b == 0) else round(100.0 * (a - b) / b, 2)
    deltas = {"avg_input_per_step_delta": _abs(post_agg["avg_input_per_step"], pre_agg["avg_input_per_step"], 1), "avg_input_per_step_pct_change": _pct(post_agg["avg_input_per_step"], pre_agg["avg_input_per_step"]), "new_tokens_per_1k_steps_delta": _abs(post_agg["new_tokens_per_1k_steps"], pre_agg["new_tokens_per_1k_steps"], 1), "new_tokens_per_1k_steps_pct_change": _pct(post_agg["new_tokens_per_1k_steps"], pre_agg["new_tokens_per_1k_steps"]), "avg_daily_cost_delta_usd": _abs(post_agg["avg_daily_cost_usd"], pre_agg["avg_daily_cost_usd"], 2), "avg_daily_cost_pct_change": _pct(post_agg["avg_daily_cost_usd"], pre_agg["avg_daily_cost_usd"]), "cache_hit_rate_delta_pct_pts": _abs(post_agg["cache_hit_rate_pct"], pre_agg["cache_hit_rate_pct"], 2), "mid_zero_rate_delta_pct_pts": _abs(post_agg["mid_zero_rate_pct"], pre_agg["mid_zero_rate_pct"], 2)}
    gf = summarize_guard_funnel(t_dir, days=w_days, include_synthetic=include_synthetic)
    return _sanitize_obj({"schema_version": ANALYTICS_VERSION, "generated_at_utc": _utc_now_iso(), "window_days": w_days, "since_iso": since_iso, "until_iso": until_iso, "complete_days_only": bool(complete_days_only), "incomplete_days_excluded": incomplete_excl, "cutoff_date": cutoff_str, "anchor_date": anchor_str, "baseline_frozen": baseline_frozen, "baseline_date": b_date, "baseline_summary": baseline.get("summary") or {}, "comparison_status": comp_st, "sample_sufficient": samp_ok, "honest_status_banner": banner, "before_after": {"pre_bridge_days": pre_rows, "post_bridge_days": post_rows, "pre_bridge_summary": pre_agg, "post_bridge_summary": post_agg, "deltas": deltas, "window_daily_series": [{**r, "phase": "post" if str(r["date"]) > b_date else "pre"} for r in win_daily]}, "offload_summary": offload, "guard_funnel": gf, "trigger_observability": {k: dict(gf.get(k) or {}) if isinstance(gf.get(k), dict) else gf.get(k, 0.0) for k in ("by_reason", "by_role", "bg_skip_reasons", "conversion_rate_pct", "bridge_runs")}, "methodology": {"token_estimator": "CJK chars ~1.5 tokens/char; non-CJK ~1 token per 3.6 chars (min 1 if non-empty).", "primary_metric": "Pure Tokens: AGY new tokens per 1,000 steps ((Uncached + Output) / 1k steps) + Bridge diverted in/out tokens.", "pricing_rates_per_1m_usd": load_pricing_rates(), "synthetic_exclusion": "synthetic=True events are excluded by default.", "deduplication": "Multi-stage lifecycle events (pack/relay/submit/collect) are consolidated per task_id with paired bytes/tokens."}})


def _fmt_tokens_compact(val: Optional[float]) -> str:
    if val is None: return "N/A"
    v = float(val)
    for thresh, suf in ((1e9, "B"), (1e6, "M")):
        if abs(v) >= thresh: return f"{v / thresh:.2f}{suf}"
    return f"{v / 1e3:.1f}K" if abs(v) >= 1e3 else f"{int(round(v))}"


def _fn(val: Optional[float], spec: str = ".2f", mul: float = 1.0, pre: str = "", suf: str = "") -> str: return "N/A" if val is None else f"{pre}{float(val) * mul:{spec}}{suf}"
def _html_esc(val: Any) -> str: return "N/A" if val is None else html.escape(str(val), quote=True)
def _stat_tot_tokens(st: Dict[str, Any]) -> int: return int(st["total_tokens_est"]) if st.get("total_tokens_est") is not None else int(st.get("raw_input_tokens_est") or 0) + int(st.get("condensed_result_tokens_est") or 0)


def render_markdown(report: Dict[str, Any], *, show_cost: bool = False) -> str:
    """Render an anonymized, emoji-free Markdown analytics report (pure-Tokens default)."""
    r = _sanitize_obj(report)
    b_sum, ba, off = r.get("baseline_summary") or {}, r.get("before_after") or {}, r.get("offload_summary") or {}
    pre, post, deltas = ba.get("pre_bridge_summary") or {}, ba.get("post_bridge_summary") or {}, ba.get("deltas") or {}
    ch_rows = [f"| `{_sanitize_md_table_cell(ch, code=True)}` | {st.get('tasks', 0)} | {_fmt_tokens_compact(st.get('raw_input_tokens_est'))} | {_fmt_tokens_compact(st.get('condensed_result_tokens_est'))} | {_fmt_tokens_compact(st.get('direct_tokens_saved_est'))} | {_fmt_tokens_compact(_stat_tot_tokens(st))} | {float(st.get('weighted_compression_ratio') or 0.0):.2f}x |" for ch, st in (off.get("by_channel") or {}).items()] or ["| `(none yet)` | 0 | 0 | 0 | 0 | 0 | 0.00x |"]
    dim_rows = [f"| {dim} | `{_sanitize_md_table_cell(nm, code=True)}` | {st.get('tasks', 0)} | {_fmt_tokens_compact(st.get('direct_tokens_saved_est'))} | {_fmt_tokens_compact(_stat_tot_tokens(st))} | {float(st.get('weighted_compression_ratio') or 0.0):.2f}x | {float(st.get('avg_latency_s') or 0.0):.2f}s |" for dim, grp in (("task_type", off.get("by_task_type") or {}), ("web_model", off.get("by_web_model") or {})) for nm, st in grp.items()] or ["| task_type | `(none yet)` | 0 | 0 | 0 | 0.00x | 0.00s |"]
    gf = r.get("guard_funnel") or {}
    gf_ing, gf_dec, gf_conv, gf_br, gf_sa, gf_rd = (gf.get(k) or {} for k in ("ingestion", "decisions", "conversion", "bridge", "stop_audit", "readiness"))
    lines: List[str] = [
        f"# AGY <-> Gemini Bridge Token-Saving & Telemetry Report (v{r.get('schema_version', ANALYTICS_VERSION)})", "",
        f"- **Generated (UTC)**: `{r.get('generated_at_utc', '')}`", f"- **Baseline Freeze Date**: `{r.get('baseline_date', '')}` (frozen={r.get('baseline_frozen', False)})",
        f"- **Analysis Window**: `{r.get('cutoff_date', '')}` to `{r.get('anchor_date', '')}` ({r.get('window_days', 14)} days)",
        f"- **Status**: `{r.get('comparison_status', 'baseline_only')}` -- {r.get('honest_status_banner', '')}", "",
        "## 1. Frozen Pre-Bridge AGY Baseline", "", "| Metric | Value |", "| :--- | ---: |",
        f"| Total AGY Steps | {_fmt_int(b_sum.get('steps'))} |",
        f"| Avg Input Tokens / Step | {_fmt_tokens_compact(b_sum.get('avg_input_per_step'))} ({_fmt_int(b_sum.get('avg_input_per_step'))}) |",
        f"| Total Input Tokens | {_fmt_tokens_compact(b_sum.get('total_input_tokens'))} |",
        f"| Uncached Input Tokens | {_fmt_tokens_compact(b_sum.get('uncached_input_tokens'))} |",
        f"| Cache Read Tokens | {_fmt_tokens_compact(b_sum.get('cache_read_tokens'))} |",
        f"| Output Tokens | {_fmt_tokens_compact(b_sum.get('output_tokens'))} |",
        f"| Prompt Cache Hit Rate | {_fn(b_sum.get('cache_hit_rate_pct'), '.2f', suf='%')} |",
        *([f"| API Equiv Cost (Baseline Window) | {_fn(b_sum.get('est_cost_usd'), ',.2f', pre='$')} |", f"| Cache-Drop Waste (API Equiv) | {_fn(b_sum.get('cache_drop_waste_usd'), ',.2f', pre='$')} |"] if show_cost else []),
        "", "## 2. Before vs After AGY Comparison (Pure Tokens)", "",
        "| Metric | Pre-Bridge (`<= baseline_date`) | Post-Bridge (`> baseline_date`) | Delta |", "| :--- | ---: | ---: | ---: |",
        f"| Measured Days | {_fmt_int(pre.get('days_count'))} | {_fmt_int(post.get('days_count'))} | -- |",
        f"| Total Steps | {_fmt_int(pre.get('total_steps'))} | {_fmt_int(post.get('total_steps'))} | -- |",
        f"| Avg Input / Step | {_fmt_tokens_compact(pre.get('avg_input_per_step'))} | {_fmt_tokens_compact(post.get('avg_input_per_step'))} | {_fn(deltas.get('avg_input_per_step_pct_change'), '+.2f', suf='%')} |",
        f"| New Tokens / 1K Steps `(U+O)` | {_fmt_tokens_compact(pre.get('new_tokens_per_1k_steps'))} | {_fmt_tokens_compact(post.get('new_tokens_per_1k_steps'))} | {_fn(deltas.get('new_tokens_per_1k_steps_pct_change'), '+.2f', suf='%')} |",
        *([f"| Avg Daily API-Equiv Cost | {_fn(pre.get('avg_daily_cost_usd'), ',.2f', pre='$')} | {_fn(post.get('avg_daily_cost_usd'), ',.2f', pre='$')} | {_fn(deltas.get('avg_daily_cost_pct_change'), '+.2f', suf='%')} |"] if show_cost else []),
        f"| Cache Hit Rate | {_fn(pre.get('cache_hit_rate_pct'), '.2f', suf='%')} | {_fn(post.get('cache_hit_rate_pct'), '.2f', suf='%')} | {_fn(deltas.get('cache_hit_rate_delta_pct_pts'), '+.2f', suf='pp')} |",
        f"| Mid-Session Cache-Drop Rate | {_fn(pre.get('mid_zero_rate_pct'), '.2f', suf='%')} | {_fn(post.get('mid_zero_rate_pct'), '.2f', suf='%')} | {_fn(deltas.get('mid_zero_rate_delta_pct_pts'), '+.2f', suf='pp')} |",
        "", "## 3. Offloaded Task Attribution (Non-Synthetic, Pure Tokens)", "",
        f"- **Completed Unique Tasks**: `{off.get('unique_completed_tasks', 0)}` (Pending pack-only: `{off.get('pending_pack_tasks', 0)}`, Raw events: `{off.get('raw_event_count', 0)}`, Excluded synthetic events: `{off.get('excluded_synthetic_events', 0)}`, Telemetry mismatches: `{off.get('telemetry_mismatches', 0)}`)",
        f"- **Raw Context Offloaded**: `{_fmt_int(off.get('raw_input_tokens_est'))}` tokens ({_fmt_tokens_compact(off.get('raw_input_tokens_est'))})",
        f"- **Condensed Summary Returned -> AGY**: `{_fmt_int(off.get('condensed_result_tokens_est'))}` tokens ({_fmt_tokens_compact(off.get('condensed_result_tokens_est'))})",
        f"- **Large-File Offload Direct Proxy (1x)**: `{_fmt_int(off.get('large_file_direct_saved_est', 0))}` tokens ({_fmt_tokens_compact(off.get('large_file_direct_saved_est', 0))})",
        f"- **Direct Tokens Saved (1x)**: `{_fmt_int(off.get('direct_tokens_saved_est'))}` tokens ({_fmt_tokens_compact(off.get('direct_tokens_saved_est'))})",
        f"- **Weighted Compression Ratio**: `{off.get('weighted_compression_ratio', 0.0):.2f}x` (Mean per-task: `{off.get('avg_compression_ratio', 0.0):.2f}x`)",
        *([f"- **API Equiv Cost (Matched 1x Reference)**: `{_fn(off.get('api_equiv_cost_usd'), ',.4f', pre='$')}` (reference weight only; `0.0` for `local-llm`)", f"- **1x Uncached Reference**: Hydrogen `{_fn(off.get('hydrogen_equiv_usd_1x'), ',.4f', pre='$')}` | Carbon `{_fn(off.get('carbon_equiv_usd_1x'), ',.4f', pre='$')}` | Neon `{_fn(off.get('neon_equiv_usd_1x'), ',.4f', pre='$')}` | Opus 5.5 `{_fn(off.get('opus_equiv_usd_1x'), ',.4f', pre='$')}`"] if show_cost else []),
        "", "### Breakdown by Channel", "", "| Channel | Tasks | Raw Tokens | Condensed | Direct Saved | Total Tokens | Ratio |", "| :--- | ---: | ---: | ---: | ---: | ---: | ---: |", *ch_rows,
        "", "### Breakdown by Task Type & Web Model", "", "| Dimension | Name | Tasks | Direct Saved | Total Tokens | Ratio | Avg Latency |", "| :--- | :--- | ---: | ---: | ---: | ---: | ---: |", *dim_rows,
        "", "## 4. Guard Funnel & Readiness", "",
        f"- **Readiness Status**: `{gf_rd.get('status') or 'INSUFFICIENT_DATA'}` (policy_version=`{gf_rd.get('policy_version') if gf_rd.get('policy_version') is not None else 'N/A'}`, human_review_required=`{bool(gf_rd.get('human_review_required', True))}`, auto_enforce_allowed=`{bool(gf_rd.get('auto_enforce_allowed', False))}`)",
        f"- **Coverage Window**: `{gf_ing.get('coverage_start') or 'N/A'}` to `{gf_ing.get('coverage_end') or 'N/A'}` (coverage_days=`{gf_rd.get('coverage_days', 0)}`, active_days=`{gf_rd.get('active_days', 0)}`, rotation_incomplete=`{bool(gf_ing.get('window_incomplete_due_to_rotation', False))}`)",
        f"- **Ingestion**: physical=`{gf_ing.get('physical_lines', 0)}`, parsed=`{gf_ing.get('parsed_events', 0)}`, unique=`{gf_ing.get('unique_events', 0)}`, legacy=`{gf_ing.get('legacy_events', 0)}`, malformed=`{gf_ing.get('malformed_lines', 0)}`, duplicate_event_ids=`{gf_ing.get('duplicate_event_ids', 0)}`, synthetic_excluded=`{gf_ing.get('synthetic_excluded', 0)}`, partial_tail=`{bool(gf_ing.get('partial_tail', False))}`",
        "", "| Funnel Metric | Count | Rate |", "| :--- | ---: | ---: |",
        f"| Candidate Decisions | {_fmt_int(gf_dec.get('candidate', 0))} | -- |", f"| Eligible Decisions (v2 guard_decision) | {_fmt_int(gf_dec.get('eligible', 0))} | -- |",
        f"| Unknown Width | {_fmt_int(gf_dec.get('unknown_width', 0))} | {_fn(gf_conv.get('unknown_width_rate'), '.2f', 100.0, suf='%')} |",
        f"| Prompt Nudge | {_fmt_int(gf_dec.get('nudge', 0))} | {_fn(gf_conv.get('nudge_rate'), '.2f', 100.0, suf='%')} |",
        f"| Would Deny (Shadow) | {_fmt_int(gf_dec.get('would_deny', 0))} | {_fn(gf_conv.get('would_deny_rate'), '.2f', 100.0, suf='%')} |",
        f"| Deny (Enforce) | {_fmt_int(gf_dec.get('deny', 0))} | {_fn(gf_conv.get('deny_rate'), '.2f', 100.0, suf='%')} |",
        f"| Bridge Episodes (collected / matured / started) | {int(gf_br.get('collected_episodes') or 0)} / {int(gf_br.get('matured_started_episodes') or 0)} / {int(gf_br.get('started_episodes') or 0)} | {_fn(gf_br.get('collection_rate'), '.2f', 100.0, suf='%')} |",
        f"| Stop Audits (uncollected / applicable) | {int(gf_sa.get('pack_or_relay_uncollected') or 0)} / {int(gf_sa.get('applicable_audits') or 0)} | {_fn(gf_sa.get('uncollected_rate'), '.2f', 100.0, suf='%')} |",
        f"| Nudge -> bridge_run Conversion | {int((gf.get('bridge_runs') or {}).get('converted_nudges') or 0)} / {int((gf.get('bridge_runs') or {}).get('nudges_total') or 0)} | {float(gf.get('conversion_rate_pct') or 0.0):.1f}% |", "",
        "- **Trigger Reasons**: " + ", ".join(f"`{k}={_fmt_int((gf.get('by_reason') or {}).get(k, 0))}`" for k in _CANONICAL_REASONS),
        "- **Role Distribution**: " + ", ".join(f"`{k}={_fmt_int((gf.get('by_role') or {}).get(k, 0))}`" for k in _CANONICAL_ROLES),
        "- **Background Skip Reasons**: " + (", ".join(f"`{k}={v}`" for k, v in sorted((gf.get("bg_skip_reasons") or {}).items())) or "`(none)`"),
    ]
    if (gf_checks := gf_rd.get("checks") or {}):
        lines.extend(["", "### Readiness Gate Checks", "", "| Check | Pass | Actual | Required |", "| :--- | :---: | ---: | ---: |"])
        for cname, ci in gf_checks.items():
            rst = str(ci.get("status") or ("PASS" if ci.get("passed") else "FAIL"))
            st_d = f"INSUFFICIENT_SAMPLE (n={int(ci['sample_count'])}/{int(ci['min_sample'])})" if (rst == "INSUFFICIENT_SAMPLE" and ci.get("sample_count") is not None and ci.get("min_sample") is not None) else _sanitize_md_table_cell(rst)
            lines.append(f"| `{_sanitize_md_table_cell(cname, code=True)}` | {st_d} | {'N/A' if ci.get('actual') is None else _sanitize_md_table_cell(ci.get('actual'))} | {_sanitize_md_table_cell(ci.get('required', ''))} |")
    lines.extend([
        "", "## 5. Transparent Methodology & Privacy", "",
        "- **Token Estimator**: Mixed CJK + code estimator (`~1.5` tokens/CJK char, `~1` token per `3.6` non-CJK chars).",
        "- **1x Attribution & Pricing Reference**: Direct savings `1x = max(0, raw_tokens - condensed_tokens)`; `api_equiv_cost_usd` uses `agy-usage-stats` 1x rates (`hydrogen` `$1.5/$0.075/$7.5`, `carbon` `$2.0/$0.10/$10.0`, `neon` `$3.0/$0.15/$15.0`, `opus_5_5` `$4.0/$0.20/$20.0` per 1M, `$0` for `local-llm`, reference weight only)." if show_cost else "- **Pure-Token Accounting**: Primary window comparisons use raw tokens (`(U+O)/1K steps`, Bridge in/out tokens, and `large_file_or_diff` 1x proxy); no USD pricing estimates are shown unless `--show-cost` is enabled.",
        "- **Synthetic Isolation**: Smoke tests (`synthetic=True`) are excluded from all publication metrics.",
        "- **Anonymization**: Personal emails, local host filesystem paths, and emojis are stripped prior to persistence and export.", "",
    ])
    return sanitize_telemetry_text("\n".join(lines))


def render_x_thread(report: Dict[str, Any]) -> str:
    """Render CN & EN X/Twitter publishable thread drafts (0 emojis, 0 PII/paths)."""
    r = _sanitize_obj(report)
    b_sum, ba, off = r.get("baseline_summary") or {}, r.get("before_after") or {}, r.get("offload_summary") or {}
    pre, post, deltas = ba.get("pre_bridge_summary") or {}, ba.get("post_bridge_summary") or {}, ba.get("deltas") or {}
    post_d, suff, b_date = int(post.get("days_count") or 0), bool(r.get("sample_sufficient")), r.get("baseline_date", "")
    b_steps, b_avg, b_hit, b_cost, b_waste = _fmt_int(b_sum.get("steps")), _fmt_tokens_compact(b_sum.get("avg_input_per_step")), _fn(b_sum.get("cache_hit_rate_pct"), ".2f", suf="%"), _fn(b_sum.get("est_cost_usd"), ",.2f", pre="$"), _fn(b_sum.get("cache_drop_waste_usd"), ",.2f", pre="$")
    tasks_n, raw_t, cond_t, dir_t = int(off.get("unique_completed_tasks") or 0), _fmt_tokens_compact(off.get("raw_input_tokens_est")), _fmt_tokens_compact(off.get("condensed_result_tokens_est")), _fmt_tokens_compact(off.get("direct_tokens_saved_est"))
    ratio, api_c, h1, n1 = f"{float(off.get('weighted_compression_ratio') or 0.0):.1f}x", _fn(off.get("api_equiv_cost_usd"), ",.2f", pre="$"), _fn(off.get("hydrogen_equiv_usd_1x"), ",.2f", pre="$"), _fn(off.get("neon_equiv_usd_1x"), ",.2f", pre="$")
    by_ch = list((off.get("by_channel") or {}).items())[:4]
    ch_en = "; ".join(f"{c}: {s['tasks']} tasks ({_fmt_tokens_compact(s['direct_tokens_saved_est'])} direct)" for c, s in by_ch) or "no non-synthetic offload tasks recorded yet"
    ch_cn = "; ".join(f"{c}: {s['tasks']}次 ({_fmt_tokens_compact(s['direct_tokens_saved_est'])}直省)" for c, s in by_ch) or "暂未记录非合成卸载任务"
    if not suff:
        ban_en = f"[HONEST STATUS BANNER] Post-bridge sample = {post_d} day(s) (< 3 days minimum after {b_date}). Publish ONLY measured pre-bridge baseline and per-task offload compression; do NOT claim post-bridge daily average reductions yet."
        ban_cn = f"[诚实状态横幅] Bridge 上线后实测天数 = {post_d} 天（不足 3 天样本门槛，基线冻结日 {b_date}）。当前仅可发布真实基线与已实测卸载压缩比，严禁提前宣称日均输入降幅。"
        ba_en = f"Before/After status ({b_date}): Pre-bridge baseline spans {pre.get('days_count', 0)} days ({_fmt_tokens_compact(pre.get('avg_input_per_step'))}/step, {_fn(pre.get('avg_daily_cost_usd'), ',.2f', pre='$')}/day). Post-bridge window currently has {post_d} day(s) -- waiting for >=3 days of live telemetry before claiming daily delta."
        ba_cn = f"Before/After 进度（基线日 {b_date}）：上线前 {pre.get('days_count', 0)} 天均输入 {_fmt_tokens_compact(pre.get('avg_input_per_step'))}/步、日均等效 {_fn(pre.get('avg_daily_cost_usd'), ',.2f', pre='$')}。上线后目前仅积累 {post_d} 天（需 >=3 天才给出前后对比降幅，绝不编造数据）。"
    else:
        ban_en, ban_cn = f"[STATUS: COMPARABLE] {pre.get('days_count', 0)} pre-bridge days vs {post_d} post-bridge days after {b_date}.", f"[状态：可对比] 上线前 {pre.get('days_count', 0)} 天 vs 上线后 {post_d} 天（基线日 {b_date}）。"
        ba_en = f"Measured Before/After ({pre.get('days_count', 0)}d vs {post_d}d): avg input/step {_fmt_tokens_compact(pre.get('avg_input_per_step'))} -> {_fmt_tokens_compact(post.get('avg_input_per_step'))} ({_fn(deltas.get('avg_input_per_step_pct_change'), '+.2f', suf='%')}); daily API-equiv cost {_fn(pre.get('avg_daily_cost_usd'), ',.2f', pre='$')} -> {_fn(post.get('avg_daily_cost_usd'), ',.2f', pre='$')} ({_fn(deltas.get('avg_daily_cost_pct_change'), '+.2f', suf='%')})."
        ba_cn = f"Before/After 实测（前 {pre.get('days_count', 0)} 天 vs 后 {post_d} 天）：均输入/步 {_fmt_tokens_compact(pre.get('avg_input_per_step'))} -> {_fmt_tokens_compact(post.get('avg_input_per_step'))}（{_fn(deltas.get('avg_input_per_step_pct_change'), '+.2f', suf='%')}）；日均等效花销 {_fn(pre.get('avg_daily_cost_usd'), ',.2f', pre='$')} -> {_fn(post.get('avg_daily_cost_usd'), ',.2f', pre='$')}（{_fn(deltas.get('avg_daily_cost_pct_change'), '+.2f', suf='%')}）。"
    return sanitize_telemetry_text("\n".join([
        "# X / Twitter Publishable Thread Draft (CN & EN)", "", f"- **Generated (UTC)**: `{r.get('generated_at_utc', '')}`",
        f"- **Sample Sufficiency**: `{'OK' if suff else 'WAIT (<3 post-bridge days)'}`", "", "## Honest Status Banner", "", f"> {ban_cn}", ">", f"> {ban_en}", "", "---", "",
        "## 中文版 Thread（可直接发布）", "",
        f"1/5 我们统计了近 {r.get('window_days', 14)} 天本地 Coding Agent CLI 的真实日志：共 {b_steps} 步，步均输入高达 {b_avg} Tokens，虽然缓存命中率 {b_hit}，但 API 等效花销仍达 {b_cost}（其中冷启/中途掉缓存浪费 {b_waste}）。上下文膨胀才是隐形吞金兽。", "",
        "2/5 解法不是硬砍推理深度，而是把“重阅读、全库摸底、盲审、每日情报”从主编程代理剥离：通过脱敏打包总线（自动剔除 .git/.env/密钥）卸载到独立网页池、云端定时任务和本地零云端消耗 4B 哨兵，只把精炼摘要回收到主会话。", "",
        f"3/5 已完成 {tasks_n} 次真实卸载任务：原始注入 {raw_t} Tokens，回流精炼结论仅 {cond_t}（加权压缩比 {ratio}）。单轮直接节省 {dir_t} Tokens（1x API 等效参考花销 {api_c}；1x 等效参考 Hydrogen {h1} / Neon {n1}）。", "",
        f"4/5 通道分布与透明口径：{ch_cn}。估算器按 CJK ~1.5 tok/字、代码/ASCII ~3.6 字符/tok 计算，全部烟雾测试（synthetic=True）严格隔离，绝不污染实测统计。", "",
        f"5/5 {ba_cn}", "", "---", "", "## English Thread (Publish-Ready)", "",
        f"1/5 Audited {r.get('window_days', 14)} days of local coding-agent CLI logs: {b_steps} steps averaging {b_avg} input tokens/step. Even at {b_hit} prompt-cache hit rate, API-equiv spend reached {b_cost} ({b_waste} from cache drops/cold starts). Context bloat is the real tax.", "",
        "2/5 Fix: offload heavy repo exploration, >=3-doc deep reads, blind audits, and daily digests out of the main agent loop via a secret-redacted relay bus to isolated web quota, cloud scheduled runs, and a local 4B GPU sentinel (0 cloud tokens). Return only condensed conclusions.", "",
        f"3/5 Measured offload attribution across {tasks_n} real task(s): {raw_t} raw tokens -> {cond_t} condensed ({ratio} compression). Direct 1x savings: {dir_t} tokens (matched 1x API-equiv ref {api_c}; 1x Hydrogen {h1} / Neon {n1}).", "",
        f"4/5 Channel mix & methodology: {ch_en}. Mixed CJK/code estimator (~1.5 tok/CJK char, ~3.6 chars/tok non-CJK), official AGY 1x API-equiv reference pricing ($0 for local-llm), and synthetic smoke tests are excluded by default.", "",
        f"5/5 {ba_en}", "",
    ]))


def _svg_chart(kind: str, data: Any, baseline_date: str = "") -> str:
    """Unified inline SVG chart renderer ('input' bar+line, 'cost' bar, 'channel' horizontal bars)."""
    width = 760
    if kind == "channel":
        if not (items := list((data or {}).items())):
            return f'<svg viewBox="0 0 {width} 120" width="100%" height="120" role="img" aria-label="Offload channel savings empty chart"><rect x="0" y="0" width="{width}" height="120" rx="10" fill="#f8fafc" stroke="#e2e8f0"/><text x="380" y="60" text-anchor="middle" fill="#64748b" font-size="13" font-family="system-ui,sans-serif">No non-synthetic offload events recorded yet</text></svg>'
        pad_l, pad_r, pad_t, row_h = 120, 175, 22, 42
        height, plot_w, max_raw = pad_t + 18 + row_h * len(items), width - pad_l - pad_r, max(max(int(st.get("raw_input_tokens_est") or 0) for _, st in items), 1)
        parts = [f'<svg viewBox="0 0 {width} {height}" width="100%" height="{height}" role="img" aria-label="Offload token savings by channel chart"><rect x="0" y="0" width="{width}" height="{height}" rx="10" fill="#ffffff" stroke="#e2e8f0"/>']
        for i, (ch, st) in enumerate(items):
            y, raw_t, direct = pad_t + i * row_h, int(st.get("raw_input_tokens_est") or 0), int(st.get("direct_tokens_saved_est") or 0)
            w_raw, w_dir = (raw_t / max_raw) * plot_w, (direct / max_raw) * plot_w
            ch_lbl = f"{_fmt_tokens_compact(direct)} saved / {_fmt_tokens_compact(raw_t)} raw ({st.get('tasks', 0)}t)"
            parts.append(f'<text x="{pad_l - 10}" y="{y + 18}" text-anchor="end" fill="#0f172a" font-size="12" font-weight="600" font-family="ui-monospace,monospace">{html.escape(ch)}</text><rect x="{pad_l}" y="{y + 5}" width="{max(2.0, w_raw):.1f}" height="20" rx="4" fill="#bae6fd"><title>Raw offloaded tokens</title></rect><rect x="{pad_l}" y="{y + 5}" width="{max(2.0, w_dir):.1f}" height="20" rx="4" fill="#0284c7"><title>Direct 1x saved</title></rect><text x="{pad_l + max(2.0, w_raw) + 8:.1f}" y="{y + 19}" fill="#334155" font-size="11" font-family="ui-monospace,monospace">{html.escape(ch_lbl)}</text>')
        return "".join(parts) + "</svg>"

    is_in = kind == "input"
    height, pad_t, pad_b, pad_l, pad_r = ((260, 28, 48, 58, 24) if is_in else (230, 24, 46, 58, 24))
    if not (rows := data or ()):
        return f'<svg viewBox="0 0 {width} {height}" width="100%" height="{height}" role="img" aria-label="{"Daily avg input per step empty chart" if is_in else "Daily API-equivalent cost empty chart"}"><rect x="0" y="0" width="{width}" height="{height}" rx="10" fill="#f8fafc" stroke="#e2e8f0"/><text x="380" y="{height // 2}" text-anchor="middle" fill="#64748b" font-size="13" font-family="system-ui,sans-serif">{"No daily usage rows available yet" if is_in else "No daily cost rows available yet"}</text></svg>'
    plot_w, plot_h, n = width - pad_l - pad_r, height - pad_t - pad_b, len(rows)
    vals = [(float(r.get("avg_input_per_step") or 0) / 1e3) if is_in else float(r.get("est_cost_usd") or 0.0) for r in rows]
    max_val, step_x, bar_w = max(max(vals), 50.0 if is_in else 10.0) * 1.15, plot_w / max(1, n), max(10.0, min(34.0, (plot_w / max(1, n)) * 0.62))
    parts = [f'<svg viewBox="0 0 {width} {height}" width="100%" height="{height}" role="img" aria-label="{"Daily avg input tokens per step chart" if is_in else "Daily API-equivalent cost chart"}"><rect x="0" y="0" width="{width}" height="{height}" rx="10" fill="#ffffff" stroke="#e2e8f0"/>']
    for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
        y = pad_t + plot_h * (1.0 - frac)
        parts.append(f'<line x1="{pad_l}" y1="{y:.1f}" x2="{width - pad_r}" y2="{y:.1f}" stroke="#e2e8f0" stroke-width="1"/><text x="{pad_l - 8}" y="{y + 4:.1f}" text-anchor="end" fill="#64748b" font-size="11" font-family="ui-monospace,monospace">{f"{max_val * frac:.0f}K" if is_in else f"${max_val * frac:.0f}"}</text>')
    pts, cutoff_drawn = [], False
    for idx, r in enumerate(rows):
        cx, bh = pad_l + step_x * (idx + 0.5), (vals[idx] / max_val) * plot_h if max_val > 0 else 0.0
        bx, by, is_post = cx - bar_w / 2.0, pad_t + plot_h - bh, str(r.get("date") or "") > baseline_date
        fill, op = ("#059669" if is_post else "#3b82f6", "0.82") if is_in else ("#10b981" if is_post else "#6366f1", "0.86")
        tip = html.escape(f"{r.get('date')}: {vals[idx]:.1f}K/step, {int(r.get('steps') or 0):,} steps ({'post' if is_post else 'pre'})" if is_in else f"{r.get('date')}: ${vals[idx]:,.2f}")
        parts.append(f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bar_w:.1f}" height="{max(1.0, bh):.1f}" rx="3" fill="{fill}" fill-opacity="{op}"><title>{tip}</title></rect>')
        pts.append(f"{cx:.1f},{by:.1f}")
        if is_in and is_post and not cutoff_drawn and idx > 0:
            cx_cut = pad_l + step_x * idx
            parts.append(f'<line x1="{cx_cut:.1f}" y1="{pad_t}" x2="{cx_cut:.1f}" y2="{pad_t + plot_h}" stroke="#dc2626" stroke-width="1.5" stroke-dasharray="4 3"/><text x="{cx_cut + 4:.1f}" y="{pad_t + 12}" fill="#dc2626" font-size="10" font-family="system-ui,sans-serif">Bridge Cutoff</text>')
            cutoff_drawn = True
        if n <= 16 or idx % 2 == 0 or idx == n - 1:
            parts.append(f'<text x="{cx:.1f}" y="{pad_t + plot_h + 18}" text-anchor="middle" fill="#475569" font-size="10" font-family="ui-monospace,monospace">{html.escape(str(r.get("date") or "")[-5:])}</text>')
    if is_in and len(pts) >= 2: parts.append(f'<polyline fill="none" stroke="#1e293b" stroke-width="2" points="{" ".join(pts)}"/>')
    if is_in: parts.append(f'<rect x="{pad_l}" y="8" width="10" height="10" rx="2" fill="#3b82f6"/><text x="{pad_l + 14}" y="17" fill="#334155" font-size="11" font-family="system-ui,sans-serif">Pre-Bridge</text><rect x="{pad_l + 92}" y="8" width="10" height="10" rx="2" fill="#059669"/><text x="{pad_l + 106}" y="17" fill="#334155" font-size="11" font-family="system-ui,sans-serif">Post-Bridge</text>')
    return "".join(parts) + "</svg>"


def render_html_dashboard(report: Dict[str, Any], *, show_cost: bool = False) -> str:
    """Render a self-contained Zero-CDN HTML dashboard with inline SVG charts (pure-Tokens default)."""
    r = _sanitize_obj(report)
    ver, b_sum, ba, off = str(r.get("schema_version") or ANALYTICS_VERSION), r.get("baseline_summary") or {}, r.get("before_after") or {}, r.get("offload_summary") or {}
    pre, post, deltas, series, b_date = ba.get("pre_bridge_summary") or {}, ba.get("post_bridge_summary") or {}, ba.get("deltas") or {}, ba.get("window_daily_series") or [], str(r.get("baseline_date") or "")
    st_code, svg_in, svg_cost, svg_ch = str(r.get("comparison_status") or "baseline_only"), _svg_chart("input", series, b_date), (_svg_chart("cost", series, b_date) if show_cost else ""), _svg_chart("channel", off.get("by_channel") or {})
    cost_td = lambda s: f"<td class='num'>{_fn(s.get('api_equiv_cost_usd'), ',.4f', pre='$')}</td><td class='num'>{_fn(s.get('neon_equiv_usd_1x'), ',.4f', pre='$')}</td>" if show_cost else ""
    ch_rows = [f"<tr><td><code>{html.escape(ch)}</code></td><td class='num'>{st.get('tasks', 0)}</td><td class='num'>{_fmt_tokens_compact(st.get('raw_input_tokens_est'))}</td><td class='num'>{_fmt_tokens_compact(st.get('condensed_result_tokens_est'))}</td><td class='num'>{_fmt_tokens_compact(st.get('direct_tokens_saved_est'))}</td><td class='num'>{_fmt_tokens_compact(_stat_tot_tokens(st))}</td><td class='num'>{float(st.get('weighted_compression_ratio') or 0.0):.2f}x</td>{cost_td(st)}</tr>" for ch, st in (off.get("by_channel") or {}).items()] or [f"<tr><td colspan='{9 if show_cost else 7}' class='muted'>No non-synthetic offload events recorded yet.</td></tr>"]

    gf = r.get("guard_funnel") or {}
    gf_ing, gf_dec, gf_conv, gf_br, gf_sa, gf_rd = (gf.get(k) or {} for k in ("ingestion", "decisions", "conversion", "bridge", "stop_audit", "readiness"))
    gf_st = str(gf_rd.get("status") or "INSUFFICIENT_DATA")
    chk_rows = [f"<tr><td><code>{_html_esc(cn)}</code></td><td>{'PASS' if ci.get('passed') else 'FAIL'}</td><td class='num'>{_html_esc(ci.get('actual'))}</td><td class='num'>{_html_esc(ci.get('required'))}</td></tr>" for cn, ci in (gf_rd.get("checks") or {}).items()] or ["<tr><td colspan='4' class='muted'>No guard_funnel.jsonl telemetry ingested yet.</td></tr>"]
    mode_rows = [f"<tr><td><code>{_html_esc(mn)}</code></td>" + "".join(f"<td class='num'>{int(ms.get(k) or 0)}</td>" for k in ("candidate", "eligible", "unknown_width", "nudge", "would_deny", "deny")) + "</tr>" for mn, ms in (gf_dec.get("by_mode") or {}).items()] or ["<tr><td colspan='7' class='muted'>No Schema v2 guard decisions recorded yet.</td></tr>"]
    post_avg = _fmt_tokens_compact(post.get("avg_input_per_step")) if int(post.get("days_count") or 0) > 0 else "Pending (&gt;=1d)"
    kpi4_lbl = "API-Equiv Reference (Matched 1x)" if show_cost else "Post New Tokens / 1K Steps (U+O)"
    kpi4_val = html.escape(_fn(off.get("api_equiv_cost_usd"), ",.2f", pre="$")) if show_cost else html.escape(_fmt_tokens_compact(post.get("new_tokens_per_1k_steps")))
    kpi4_sub = ("1x uncached: H " + html.escape(_fn(off.get("hydrogen_equiv_usd_1x"), ",.2f", pre="$")) + " / C " + html.escape(_fn(off.get("carbon_equiv_usd_1x"), ",.2f", pre="$")) + " / N " + html.escape(_fn(off.get("neon_equiv_usd_1x"), ",.2f", pre="$"))) if show_cost else ("Pre: " + html.escape(_fmt_tokens_compact(pre.get("new_tokens_per_1k_steps"))) + " | Delta: " + html.escape(_fn(deltas.get("new_tokens_per_1k_steps_pct_change"), "+.2f", suf="%")))
    meth_cost = "1x API-equivalent reference applies local agy-usage-stats rates (Hydrogen $1.5/$0.075/$7.5, Carbon $2.0/$0.10/$10.0, Neon $3.0/$0.15/$15.0, Opus 5.5 $4.0/$0.20/$20.0 per 1M; $0 for local-llm; reference weight only)." if show_cost else "Pure-Token accounting: compares AGY (U+O)/1K steps and Bridge in/out tokens directly without USD price estimates."

    return sanitize_telemetry_text(f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>AGY-Gemini Bridge Analytics v{html.escape(ver)} ({html.escape(b_date)})</title>
<style>:root{{--bg:#f1f5f9;--card:#fff;--ink:#0f172a;--muted:#475569;--border:#cbd5e1;--warn-bg:#fef3c7;--warn-bd:#d97706;--warn-ink:#78350f;--ok-bg:#dcfce7;--ok-bd:#16a34a;--ok-ink:#14532d}}*{{box-sizing:border-box}}body{{margin:0;padding:24px;background:var(--bg);color:var(--ink);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;line-height:1.5}}.wrap{{max-width:1120px;margin:0 auto}}header{{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:baseline;gap:12px;margin-bottom:16px}}h1{{margin:0;font-size:1.5rem;letter-spacing:-.01em}}.meta{{color:var(--muted);font-size:.875rem;font-family:ui-monospace,monospace}}.banner{{padding:12px 16px;border-radius:8px;border-left:4px solid;margin-bottom:20px;font-size:.92rem}}.banner-warn{{background:var(--warn-bg);border-color:var(--warn-bd);color:var(--warn-ink)}}.banner-ok{{background:var(--ok-bg);border-color:var(--ok-bd);color:var(--ok-ink)}}.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:14px;margin-bottom:20px}}.card{{background:var(--card);border:1px solid var(--border);border-radius:10px;padding:16px}}.kpi-label{{font-size:.8rem;color:var(--muted);text-transform:uppercase;letter-spacing:.04em}}.kpi-val{{font-size:1.55rem;font-weight:700;margin:4px 0;font-family:ui-monospace,monospace}}.kpi-sub{{font-size:.82rem;color:var(--muted)}}h2{{font-size:1.08rem;margin:0 0 10px 0}}.chart-card{{margin-bottom:18px}}table{{width:100%;border-collapse:collapse;font-size:.88rem}}th,td{{padding:8px 10px;border-bottom:1px solid #e2e8f0;text-align:left}}th{{background:#f8fafc;color:var(--muted);font-weight:600}}.num{{text-align:right;font-family:ui-monospace,monospace}}.muted{{color:var(--muted);text-align:center}}code{{background:#f1f5f9;padding:2px 5px;border-radius:4px;font-size:.84rem}}ul.notes{{margin:8px 0 0 18px;color:var(--muted);font-size:.87rem}}</style></head>
<body><div class="wrap">
<header><h1>AGY &lt;-&gt; Gemini Bridge Token-Saving Dashboard (v{html.escape(ver)})</h1><div class="meta">Baseline: {html.escape(b_date)} | Generated: {html.escape(str(r.get('generated_at_utc', '')))}</div></header>
<div class="banner {'banner-ok' if st_code == 'comparable' else 'banner-warn'}"><strong>Status [{html.escape(st_code)}]:</strong> {html.escape(str(r.get('honest_status_banner', '')))}</div>
<section class="grid">
<div class="card"><div class="kpi-label">Frozen Baseline Avg Input / Step</div><div class="kpi-val">{html.escape(_fmt_tokens_compact(b_sum.get('avg_input_per_step')))}</div><div class="kpi-sub">{html.escape(_fmt_int(b_sum.get('steps')))} steps | Cache hit {html.escape(_fn(b_sum.get('cache_hit_rate_pct'), '.2f', suf='%'))}</div></div>
<div class="card"><div class="kpi-label">Post-Bridge Avg Input / Step</div><div class="kpi-val">{post_avg}</div><div class="kpi-sub">{int(post.get('days_count') or 0)} post-bridge day(s) | Delta: {html.escape(_fn(deltas.get('avg_input_per_step_pct_change'), '+.2f', suf='%'))}</div></div>
<div class="card"><div class="kpi-label">Direct 1x Offload Saved</div><div class="kpi-val">{html.escape(_fmt_tokens_compact(off.get('direct_tokens_saved_est')))}</div><div class="kpi-sub">{int(off.get('unique_completed_tasks') or 0)} real task(s) | Raw {html.escape(_fmt_tokens_compact(off.get('raw_input_tokens_est')))} | Ratio {float(off.get('weighted_compression_ratio') or 0.0):.2f}x</div></div>
<div class="card"><div class="kpi-label">{kpi4_lbl}</div><div class="kpi-val">{kpi4_val}</div><div class="kpi-sub">{kpi4_sub}</div></div>
</section>
<section class="card chart-card"><h2>Daily Avg Input Tokens / Step (Pre-Bridge vs Post-Bridge)</h2>{svg_in}</section>
{f'<section class="card chart-card"><h2>Daily AGY API-Equivalent Cost (USD)</h2>{svg_cost}</section>' if show_cost else ''}
<section class="card chart-card"><h2>Offload Token Savings by Channel (Raw Offloaded vs Direct 1x Saved)</h2>{svg_ch}</section>
<section class="card chart-card"><h2>Before vs After AGY Comparison</h2><table><thead><tr><th>Metric</th><th class="num">Pre-Bridge</th><th class="num">Post-Bridge</th><th class="num">Delta</th></tr></thead><tbody>
<tr><td>Measured Days</td><td class="num">{int(pre.get('days_count') or 0)}</td><td class="num">{int(post.get('days_count') or 0)}</td><td class="num">--</td></tr>
<tr><td>Total Steps</td><td class="num">{html.escape(_fmt_int(pre.get('total_steps')))}</td><td class="num">{html.escape(_fmt_int(post.get('total_steps')))}</td><td class="num">--</td></tr>
<tr><td>Avg Input / Step</td><td class="num">{html.escape(_fmt_tokens_compact(pre.get('avg_input_per_step')))}</td><td class="num">{html.escape(_fmt_tokens_compact(post.get('avg_input_per_step')))}</td><td class="num">{html.escape(_fn(deltas.get('avg_input_per_step_pct_change'), '+.2f', suf='%'))}</td></tr>
<tr><td>New Tokens / 1K Steps (U+O)</td><td class="num">{html.escape(_fmt_tokens_compact(pre.get('new_tokens_per_1k_steps')))}</td><td class="num">{html.escape(_fmt_tokens_compact(post.get('new_tokens_per_1k_steps')))}</td><td class="num">{html.escape(_fn(deltas.get('new_tokens_per_1k_steps_pct_change'), '+.2f', suf='%'))}</td></tr>
{f"<tr><td>Avg Daily Cost</td><td class='num'>{html.escape(_fn(pre.get('avg_daily_cost_usd'), ',.2f', pre='$'))}</td><td class='num'>{html.escape(_fn(post.get('avg_daily_cost_usd'), ',.2f', pre='$'))}</td><td class='num'>{html.escape(_fn(deltas.get('avg_daily_cost_pct_change'), '+.2f', suf='%'))}</td></tr>" if show_cost else ''}
<tr><td>Cache Hit Rate</td><td class="num">{html.escape(_fn(pre.get('cache_hit_rate_pct'), '.2f', suf='%'))}</td><td class="num">{html.escape(_fn(post.get('cache_hit_rate_pct'), '.2f', suf='%'))}</td><td class="num">{html.escape(_fn(deltas.get('cache_hit_rate_delta_pct_pts'), '+.2f', suf='pp'))}</td></tr>
</tbody></table></section>
<section class="card chart-card"><h2>Offload Attribution by Channel (Non-Synthetic)</h2><table><thead><tr><th>Channel</th><th class="num">Tasks</th><th class="num">Raw</th><th class="num">Condensed</th><th class="num">Direct 1x</th><th class="num">Total Tokens</th><th class="num">Ratio</th>{"<th class='num'>API Equiv 1x</th><th class='num'>Neon 1x Ref</th>" if show_cost else ""}</tr></thead><tbody>{"".join(ch_rows)}</tbody></table></section>
<section class="card chart-card"><h2>Guard Funnel &amp; Readiness</h2>
<div class="banner {'banner-ok' if gf_st == 'READY_FOR_REVIEW' else 'banner-warn'}"><strong>Readiness [{_html_esc(gf_st)}]:</strong> Policy <code>{_html_esc(gf_rd.get('policy_version'))}</code> | Coverage: {int(gf_rd.get('coverage_days') or 0)}d ({int(gf_rd.get('active_days') or 0)} active) | Human review required: {_html_esc(bool(gf_rd.get('human_review_required', True)))} | Auto enforce allowed: {_html_esc(bool(gf_rd.get('auto_enforce_allowed', False)))}</div>
<div class="grid">
<div class="card"><div class="kpi-label">Eligible / Candidate (v2)</div><div class="kpi-val">{_html_esc(_fmt_int(gf_dec.get('eligible', 0)))} / {_html_esc(_fmt_int(gf_dec.get('candidate', 0)))}</div><div class="kpi-sub">Legacy events: {int(gf_ing.get('legacy_events') or 0)} | Malformed: {int(gf_ing.get('malformed_lines') or 0)}</div></div>
<div class="card"><div class="kpi-label">Would-Deny / Deny Rate</div><div class="kpi-val">{_html_esc(_fn(gf_conv.get('would_deny_rate'), '.2f', 100.0, suf='%'))} / {_html_esc(_fn(gf_conv.get('deny_rate'), '.2f', 100.0, suf='%'))}</div><div class="kpi-sub">would_deny={int(gf_dec.get('would_deny') or 0)} | deny={int(gf_dec.get('deny') or 0)} | unknown_width={_html_esc(_fn(gf_conv.get('unknown_width_rate'), '.2f', 100.0, suf='%'))}</div></div>
<div class="card"><div class="kpi-label">Bridge Collection Rate</div><div class="kpi-val">{_html_esc(_fn(gf_br.get('collection_rate'), '.2f', 100.0, suf='%'))}</div><div class="kpi-sub">{int(gf_br.get('collected_episodes') or 0)} collected / {int(gf_br.get('matured_started_episodes') or 0)} matured ({int(gf_br.get('started_episodes') or 0)} started)</div></div>
<div class="card"><div class="kpi-label">Stop-Audit Uncollected Rate</div><div class="kpi-val">{_html_esc(_fn(gf_sa.get('uncollected_rate'), '.2f', 100.0, suf='%'))}</div><div class="kpi-sub">{int(gf_sa.get('pack_or_relay_uncollected') or 0)} uncollected / {int(gf_sa.get('applicable_audits') or 0)} applicable (bg_in_flight={int(gf_sa.get('background_in_flight_audits') or 0)})</div></div>
</div>
<table><thead><tr><th>Mode</th><th class="num">Candidate</th><th class="num">Eligible</th><th class="num">Unknown Width</th><th class="num">Nudge</th><th class="num">Would Deny</th><th class="num">Deny</th></tr></thead><tbody>{"".join(mode_rows)}</tbody></table><br />
<table><thead><tr><th>Readiness Check</th><th>Result</th><th class="num">Actual</th><th class="num">Required</th></tr></thead><tbody>{"".join(chk_rows)}</tbody></table>
<ul class="notes"><li>Ingestion: physical={int(gf_ing.get('physical_lines') or 0)}, parsed={int(gf_ing.get('parsed_events') or 0)}, unique={int(gf_ing.get('unique_events') or 0)}, duplicate_event_ids={int(gf_ing.get('duplicate_event_ids') or 0)}, synthetic_excluded={int(gf_ing.get('synthetic_excluded') or 0)}, partial_tail={_html_esc(bool(gf_ing.get('partial_tail', False)))}, rotation_incomplete={_html_esc(bool(gf_ing.get('window_incomplete_due_to_rotation', False)))}.</li><li>Coverage: <code>{_html_esc(gf_ing.get('coverage_start'))}</code> to <code>{_html_esc(gf_ing.get('coverage_end'))}</code>.</li></ul></section>
<section class="card"><h2>Methodology &amp; Privacy Guarantees</h2><ul class="notes"><li>Mixed token estimator: CJK ~1.5 tokens/char; non-CJK ~1 token per 3.6 chars.</li><li>{meth_cost}</li><li>Synthetic smoke-test events (<code>synthetic=True</code>) are excluded ({int(off.get('excluded_synthetic_events') or 0)} excluded).</li><li>Zero-CDN self-contained HTML; personal emails, host paths, and emojis are stripped from all telemetry and outputs.</li></ul></section>
</div></body></html>""")


def refresh_analytics_outputs(telemetry_dir: Path, *, days: int = 14, html_out_path: Optional[Path] = None, usage_json_path: Optional[Path] = None, usage_by_day_md_path: Optional[Path] = None) -> Dict[str, Any]:
    """Freeze baseline if absent, build report, and atomically write all outputs."""
    t_dir = Path(telemetry_dir).expanduser().resolve()
    t_dir.mkdir(parents=True, exist_ok=True)
    freeze_baseline(t_dir, usage_json_path=usage_json_path, usage_by_day_md_path=usage_by_day_md_path, force=False)
    report = build_analytics_report(t_dir, days=days, include_synthetic=False, usage_json_path=usage_json_path, usage_by_day_md_path=usage_by_day_md_path)
    json_out, md_out, x_out = t_dir / "latest_report.json", t_dir / "latest_report.md", t_dir / "x_publish_draft.md"
    html_target = Path(html_out_path).expanduser().resolve() if html_out_path is not None else DEFAULT_HTML_OUT_PATH.expanduser().resolve()
    _atomic_write_json(json_out, report); _atomic_write_text(md_out, render_markdown(report)); _atomic_write_text(x_out, render_x_thread(report)); _atomic_write_text(html_target, render_html_dashboard(report))
    return {"ok": True, "baseline_date": report.get("baseline_date"), "comparison_status": report.get("comparison_status"), "outputs": {"latest_report_json": str(json_out), "latest_report_md": str(md_out), "x_publish_draft_md": str(x_out), "html_dashboard": str(html_target)}, "report": report}
