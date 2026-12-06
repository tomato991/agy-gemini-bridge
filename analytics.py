#!/usr/bin/env python3
"""Telemetry, Before/After AGY token-saving attribution, and X/HTML exporters.

All persisted telemetry, frozen baselines, reports, X thread drafts, and HTML
dashboards strictly strip personal emails and local host paths (/home/, /public/,
/tmp/) and contain zero emojis.
"""

from __future__ import annotations

try:
    import fcntl  # type: ignore[import-not-found]
except ImportError:
    fcntl = None  # type: ignore[assignment]
import html
import json
import os
import re
import stat
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple, Union

ANALYTICS_VERSION = "1.0.0"

DEFAULT_BRIDGE_ROOT = Path("~/.local/share/agy-gemini-bridge/bridge_work")
DEFAULT_USAGE_JSON_PATH = Path("~/.gemini/antigravity-cli/usage_stats_latest.json")
DEFAULT_USAGE_BY_DAY_MD_PATH = Path("~/.gemini/antigravity-cli/usage_stats_by_day_latest.md")
DEFAULT_USAGE_PRICING_PATH = Path("~/.gemini/antigravity-cli/usage_pricing.json")
DEFAULT_HTML_OUT_PATH = Path(
    "~/.gemini/antigravity-cli/delivery_reports/agy_bridge_analytics_latest.html"
)

# Official agy-usage-stats pricing rates (USD per 1M tokens):
# (uncached_input, cache_read_input, output)
PRICING_RATES_PER_1M: Dict[str, Dict[str, float]] = {
    "hydrogen": {
        "uncached_input": 1.5,
        "cache_read_input": 0.075,
        "output": 7.5,
    },
    "carbon": {
        "uncached_input": 2.0,
        "cache_read_input": 0.10,
        "output": 10.0,
    },
    "neon": {
        "uncached_input": 3.0,
        "cache_read_input": 0.15,
        "output": 15.0,
    },
    "opus_5_5": {
        "uncached_input": 4.0,
        "cache_read_input": 0.20,
        "output": 20.0,
    },
}

_PRICING_KEY_ALIASES: Dict[str, str] = {
    "gemini-4-hydrogen": "hydrogen",
    "gemini-4-carbon": "carbon",
    "gemini-4-neon": "neon",
    "claude-opus-5-5": "opus_5_5",
    "opus-5-5": "opus_5_5",
}

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_HOST_PATH_PREFIXES = r"(?:/home|/public|/tmp|/Users|/root|/var|/opt|/mnt|/run/user)"
_HOST_PATH_RE = re.compile(
    rf"(?:{_HOST_PATH_PREFIXES}|~)(?:/[^\s\"'`<>|;,)\]]*)+/?|{_HOST_PATH_PREFIXES}/?"
)
_REPO_HOST_PREFIX_RE = re.compile(
    r"^(?:/home/[^/]+|/Users/[^/]+|/run/user/[^/]+|/root|/public|/tmp|/var|/opt|/mnt|~)(?:/|$)"
)
_CJK_CHAR_RE = re.compile(
    r"[\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]"
)
_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0001F1E6-\U0001F1FF"
    "\U0000FE0F"
    "]",
    flags=re.UNICODE,
)

# Subtotal row regex for usage_stats_by_day_latest.md:
# | **2026-12-02** | **当日小计** | **7,437** | **190 (2.6%) / 冷233** | **223.0K** | ... |
_SUBTOTAL_MARKER = "当日小计"
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_LIFECYCLE_STAGE_PRIORITY: Dict[str, int] = {
    "collect": 4,
    "submit": 3,
    "relay": 2,
    "pack": 1,
}

READINESS_MIN_COVERAGE_DAYS = 14
READINESS_MIN_ACTIVE_DAYS = 7
READINESS_MIN_ELIGIBLE = 100
READINESS_MIN_WOULD_DENY = 30
READINESS_MAX_UNKNOWN_WIDTH_RATE = 0.01
READINESS_MIN_MATURED_EPISODES = 30
READINESS_MIN_COLLECTION_RATE = 0.98
READINESS_MIN_APPLICABLE_AUDITS = 30
READINESS_MAX_UNCOLLECTED_RATE = 0.02
BRIDGE_MATURE_SECONDS = 120.0
DEFAULT_FUNNEL_MAX_BYTES = 15 * 1024 * 1024
DEFAULT_FUNNEL_MAX_ARCHIVES = 5

_UTC_Z_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_LINE_SANITIZE_TRIGGERS = (
    "@",
    "/home",
    "/Users",
    "/public",
    "/tmp",
    "/root",
    "/var",
    "/opt",
    "/mnt",
    "/run/user",
    "~/",
    "\\u",
    "\\/",
)


from _bridge_util import (
    _atomic_write_json,
    _atomic_write_text,
    _fmt_int,
    _local_today_str,
    _resolve_funnel_max_archives,
    _resolve_funnel_max_bytes,
    _rotate_funnel_if_needed,
    _utc_now_iso,
    iter_jsonl as _iter_jsonl_stream,
)


def _strip_emojis(text: str) -> str:
    return _EMOJI_RE.sub("", text)


def sanitize_telemetry_text(text: str) -> str:
    """Strip personal emails, host paths (/home/, /public/, /tmp/), and emojis."""
    if not text:
        return ""
    cleaned = _EMAIL_RE.sub("[REDACTED_EMAIL]", str(text))
    cleaned = _HOST_PATH_RE.sub("[REDACTED_PATH]", cleaned)
    cleaned = _strip_emojis(cleaned)
    return cleaned


def sanitize_repo_name(repo_name: str) -> str:
    """Return an anonymized basename-only repository identifier."""
    if not repo_name:
        return ""
    raw = str(repo_name).strip().replace("\\", "/")
    raw = _EMAIL_RE.sub("", raw)
    raw = _strip_emojis(raw).strip()
    if not raw:
        return ""
    prefix_match = _REPO_HOST_PREFIX_RE.match(raw)
    if prefix_match:
        remainder = raw[prefix_match.end() :]
    else:
        remainder = _HOST_PATH_RE.sub("", raw)
    remainder = _HOST_PATH_RE.sub("", remainder)
    parts = [p for p in remainder.split("/") if p and p not in (".", "..")]
    base = parts[-1] if parts else ""
    base = _EMAIL_RE.sub("", base)
    base = _strip_emojis(base).strip()
    if not base or base.lower() in {
        "home",
        "users",
        "public",
        "tmp",
        "root",
        "var",
        "opt",
        "mnt",
        "run",
        "~",
    }:
        return "unknown"
    return base


def _sanitize_obj(obj: Any) -> Any:
    """Recursively sanitize all strings in a JSON-compatible structure."""
    if isinstance(obj, str):
        return sanitize_telemetry_text(obj)
    if isinstance(obj, list):
        return [_sanitize_obj(item) for item in obj]
    if isinstance(obj, dict):
        return {
            sanitize_telemetry_text(str(k)): _sanitize_obj(v)
            for k, v in obj.items()
        }
    return obj


def _needs_line_sanitize(raw_line: str) -> bool:
    """Return True only when a raw JSONL line may contain emails, host paths, or emojis."""
    for token in _LINE_SANITIZE_TRIGGERS:
        if token in raw_line:
            return True
    if not raw_line.isascii() and _EMOJI_RE.search(raw_line) is not None:
        return True
    return False




def estimate_tokens(text: str) -> int:
    """Estimate token count for mixed CJK + ASCII/code text.

    CJK characters average ~1.5 tokens/char; non-CJK characters average ~1 token
    per 3.6 chars. Non-empty input always returns at least 1.
    """
    if not text:
        return 0
    cjk_count = len(_CJK_CHAR_RE.findall(text))
    non_cjk_count = len(text) - cjk_count
    est = int(round(cjk_count * 1.5 + non_cjk_count / 3.6))
    return max(1, est)


def resolve_canonical_bridge_root(cli_root: Optional[Union[str, Path]] = None) -> Path:
    """Resolve canonical bridge_work root: cli_root > AGY_GEMINI_BRIDGE_ROOT > AGY_BRIDGE_ROOT > default."""
    if cli_root is not None and str(cli_root).strip():
        return Path(str(cli_root).strip()).expanduser().resolve()
    for env_key in ("AGY_GEMINI_BRIDGE_ROOT", "AGY_BRIDGE_ROOT"):
        env_val = os.environ.get(env_key, "").strip()
        if env_val:
            return Path(env_val).expanduser().resolve()
    return DEFAULT_BRIDGE_ROOT.expanduser().resolve()


def resolve_telemetry_dir(bridge_root: Path) -> Path:
    """Resolve the telemetry directory from AGY_BRIDGE_TELEMETRY_DIR or bridge_root."""
    env_val = os.environ.get("AGY_BRIDGE_TELEMETRY_DIR", "").strip()
    if env_val:
        return Path(env_val).expanduser().resolve()
    root_path = Path(bridge_root).expanduser().resolve()
    default_root = DEFAULT_BRIDGE_ROOT.expanduser().resolve()
    if root_path == default_root:
        default_env = os.environ.get("AGY_BRIDGE_DEFAULT_TELEMETRY_DIR", "").strip()
        if default_env:
            return Path(default_env).expanduser().resolve()
    return root_path.parent / "telemetry"


def _guard_pytest_prod_telemetry_write(target_path: Path) -> None:
    """Fail closed if pytest attempts to write inside the production telemetry directory."""
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        return
    prod_telemetry_dir = (
        Path.home() / ".local" / "share" / "agy-gemini-bridge" / "telemetry"
    ).resolve()
    resolved_target = Path(target_path).expanduser().resolve()
    if resolved_target == prod_telemetry_dir or prod_telemetry_dir in resolved_target.parents:
        raise RuntimeError(
            "Refusing to write production telemetry during pytest; redirect via tmp_path or AGY_BRIDGE_TELEMETRY_DIR"
        )


def load_pricing_rates(pricing_path: Optional[Path] = None) -> Dict[str, Dict[str, float]]:
    """Load default AGY pricing rates with fail-safe override from usage_pricing.json."""
    rates: Dict[str, Dict[str, float]] = {k: dict(v) for k, v in PRICING_RATES_PER_1M.items()}
    target = (
        Path(pricing_path).expanduser()
        if pricing_path is not None
        else DEFAULT_USAGE_PRICING_PATH.expanduser()
    )
    if not target.is_file():
        return rates
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return rates
    if not isinstance(raw, dict):
        return rates
    for raw_key, val in raw.items():
        k_norm = str(raw_key).strip().lower()
        canonical_key = _PRICING_KEY_ALIASES.get(k_norm, k_norm)
        parsed: Optional[Dict[str, float]] = None
        if isinstance(val, (list, tuple)) and len(val) == 3:
            try:
                parsed = {
                    "uncached_input": float(val[0]),
                    "cache_read_input": float(val[1]),
                    "output": float(val[2]),
                }
            except (TypeError, ValueError):
                parsed = None
        elif isinstance(val, dict) and "uncached_input" in val and "output" in val:
            try:
                parsed = {
                    "uncached_input": float(val["uncached_input"]),
                    "cache_read_input": float(val.get("cache_read_input", val.get("cache_read", 0.0))),
                    "output": float(val["output"]),
                }
            except (TypeError, ValueError):
                parsed = None
        if parsed is not None:
            rates[canonical_key] = parsed
            if k_norm != canonical_key:
                rates[k_norm] = dict(parsed)
    return rates


def _match_model_pricing_key(
    web_model: str,
    channel: str = "",
    pool: str = "",
    pricing_rates: Optional[Dict[str, Dict[str, float]]] = None,
) -> Optional[str]:
    ch_low = str(channel or "").strip().lower()
    pool_low = str(pool or "").strip().lower()
    wm_low = str(web_model or "").strip().lower()
    if ch_low in ("local-llm", "local_llm") or pool_low == "local-llm":
        return None
    if not wm_low or wm_low in ("auto", "unspecified"):
        return None
    if "local" in wm_low or "qwen" in wm_low:
        return None
    rates = pricing_rates if pricing_rates is not None else PRICING_RATES_PER_1M
    if wm_low in rates:
        return wm_low
    if wm_low in _PRICING_KEY_ALIASES and _PRICING_KEY_ALIASES[wm_low] in rates:
        return _PRICING_KEY_ALIASES[wm_low]
    for token, key in (
        ("neon", "neon"),
        ("hydrogen", "hydrogen"),
        ("carbon", "carbon"),
        ("opus", "opus_5_5"),
    ):
        if token in wm_low and key in rates:
            return key
    for candidate in sorted(rates.keys(), key=len, reverse=True):
        if wm_low.startswith(candidate):
            return candidate
    return None


def _compute_cost_equivalents(
    direct_tokens_saved: int,
    *,
    raw_input_tokens: int = 0,
    condensed_result_tokens: int = 0,
    web_model: str = "",
    channel: str = "",
    pool: str = "",
    pricing_rates: Optional[Dict[str, Dict[str, float]]] = None,
) -> Dict[str, float]:
    """Compute 1x direct-input reference equivalents and model-matched API-equiv cost."""
    rates = pricing_rates if pricing_rates is not None else load_pricing_rates()
    tokens_m = max(0, int(direct_tokens_saved)) / 1_000_000.0
    h_rates = rates["hydrogen"]
    c_rates = rates["carbon"]
    n_rates = rates["neon"]
    o_rates = rates["opus_5_5"]

    matched_key = _match_model_pricing_key(
        web_model,
        channel=channel,
        pool=pool,
        pricing_rates=rates,
    )
    if matched_key is None or matched_key not in rates:
        api_equiv_cost = 0.0
    else:
        m_rates = rates[matched_key]
        raw_m = max(0, int(raw_input_tokens)) / 1_000_000.0
        out_m = max(0, int(condensed_result_tokens)) / 1_000_000.0
        api_equiv_cost = round(
            raw_m * m_rates["uncached_input"] + out_m * m_rates["output"],
            6,
        )

    return {
        "api_equiv_cost_usd": api_equiv_cost,
        "hydrogen_equiv_usd_1x": round(tokens_m * h_rates["uncached_input"], 6),
        "carbon_equiv_usd_1x": round(tokens_m * c_rates["uncached_input"], 6),
        "neon_equiv_usd_1x": round(tokens_m * n_rates["uncached_input"], 6),
        "opus_equiv_usd_1x": round(tokens_m * o_rates["uncached_input"], 6),
    }


_WEB_MODEL_CANONICAL_MAP: Dict[str, str] = {
    "neon\n\u9ad8": "4 Neon",
    "neon": "4 Neon",
    "4 neon": "4 Neon",
    "hydrogen\n\u9ad8": "4 Hydrogen",
    "hydrogen": "4 Hydrogen",
    "4 hydrogen": "4 Hydrogen",
    "carbon\n\u4f4e": "4 Carbon",
    "carbon": "4 Carbon",
    "4 carbon": "4 Carbon",
    "\u81ea\u52a8": "auto",
    "auto": "auto",
}


def canonicalize_web_model(raw: Any) -> Tuple[str, Optional[str]]:
    """Normalize web_model strings to canonical labels and preserve differing raw value."""
    raw_clean = sanitize_telemetry_text(str(raw if raw is not None else "").strip())
    if not raw_clean:
        return "", None
    lines = [part.strip() for part in raw_clean.replace("\r\n", "\n").splitlines() if part.strip()]
    norm_key = "\n".join(lines).lower()
    canonical = _WEB_MODEL_CANONICAL_MAP.get(norm_key)
    if canonical is None and lines:
        first_line = lines[0].lower()
        if first_line in ("neon", "4 neon"):
            canonical = "4 Neon"
        elif first_line in ("hydrogen", "4 hydrogen"):
            canonical = "4 Hydrogen"
        elif first_line in ("carbon", "4 carbon"):
            canonical = "4 Carbon"
    if canonical is None:
        canonical = " ".join(lines) if lines else " ".join(raw_clean.split())
    raw_if_different: Optional[str] = raw_clean if canonical != raw_clean else None
    return canonical, raw_if_different


def _sanitize_md_table_cell(value: Any, *, code: bool = False) -> str:
    """Collapse newlines/tabs and escape pipes so Markdown table rows never split."""
    text = " ".join(str(value if value is not None else "").replace("\r\n", "\n").replace("\r", "\n").split())
    if code:
        text = text.replace("`", "'")
    return text.replace("|", r"\|")


def normalize_role_label(model_or_role: Any) -> str:
    """Normalize model or role label to canonical 3-tier role name when recognizable."""
    raw = sanitize_telemetry_text(str(model_or_role or "").strip())
    if not raw:
        return "unspecified"
    low = raw.lower()
    if low in ("auto", "\u81ea\u52a8"):
        return "auto"
    if "neon" in low:
        return "4 Neon"
    if "hydrogen" in low:
        return "4 Hydrogen"
    if "carbon" in low:
        return "4 Carbon"
    return raw


def _attach_slot_telemetry(
    event: Dict[str, Any],
    *,
    slot_id: Optional[int] = None,
    queue_wait_ms: Optional[int] = None,
) -> None:
    """Attach optional non-negative slot_id and queue_wait_ms fields when provided."""
    for key, val in (("slot_id", slot_id), ("queue_wait_ms", queue_wait_ms)):
        if val is not None and not isinstance(val, bool):
            try:
                event[key] = max(0, int(val))
            except (TypeError, ValueError):
                pass


def record_bridge_run_event(
    bridge_root: Optional[Path] = None,
    *,
    status: str,
    role: str = "",
    model: str = "",
    thinking: str = "",
    task_type: str = "",
    task_id: Optional[str] = None,
    channel: Optional[str] = None,
    trigger_id: Optional[str] = None,
    decision_id: Optional[str] = None,
    elapsed_ms: Optional[int] = None,
    slot_id: Optional[int] = None,
    queue_wait_ms: Optional[int] = None,
    local_llm_tokens_est: Optional[int] = None,
    pool: Optional[str] = None,
    account_index: Optional[int] = None,
    cascade_hops: Optional[int] = None,
    reingest_saved_tokens_est: Optional[int] = None,
    preset: Optional[str] = None,
    synthetic: bool = False,
    note: str = "",
) -> Dict[str, Any]:
    """Append a Schema v2 bridge_run correlation event atomically to guard_funnel.jsonl."""
    root = bridge_root if bridge_root is not None else resolve_canonical_bridge_root()
    telemetry_dir = resolve_telemetry_dir(root)
    funnel_path = telemetry_dir / "guard_funnel.jsonl"
    _guard_pytest_prod_telemetry_write(funnel_path)
    telemetry_dir.mkdir(parents=True, exist_ok=True)
    now_iso = _utc_now_iso()
    norm_role = normalize_role_label(role or model)
    clean_status = sanitize_telemetry_text(str(status or "start").strip().lower()) or "start"

    event: Dict[str, Any] = {
        "schema_version": 2,
        "event_id": str(uuid.uuid4()),
        "ts": now_iso,
        "ts_utc": now_iso,
        "date_local": _local_today_str(),
        "event": "bridge_run",
        "event_type": "bridge_run",
        "status": clean_status,
        "role": norm_role,
        "model": sanitize_telemetry_text(str(model or "").strip()),
        "thinking": sanitize_telemetry_text(str(thinking or "").strip()),
        "task_type": sanitize_telemetry_text(str(task_type or "").strip()),
        "synthetic": bool(synthetic),
    }
    if trigger_id is not None and str(trigger_id).strip():
        event["trigger_id"] = sanitize_telemetry_text(str(trigger_id).strip())
    if decision_id is not None and str(decision_id).strip():
        clean_did = sanitize_telemetry_text(str(decision_id).strip())
        event["decision_id"] = clean_did
        event["last_decision_id"] = clean_did
    if task_id is not None and str(task_id).strip():
        event["task_id"] = sanitize_telemetry_text(str(task_id).strip())
    if channel is not None and str(channel).strip():
        event["channel"] = sanitize_telemetry_text(str(channel).strip())
    if elapsed_ms is not None:
        try:
            event["elapsed_ms"] = max(0, int(elapsed_ms))
        except (TypeError, ValueError):
            pass
    if note and str(note).strip():
        event["note"] = sanitize_telemetry_text(str(note).strip())
    if pool is not None and str(pool).strip():
        event["pool"] = sanitize_telemetry_text(str(pool).strip())
    if preset is not None and str(preset).strip():
        event["preset"] = sanitize_telemetry_text(str(preset).strip())
    for opt_int_key, opt_int_val in (
        ("local_llm_tokens_est", local_llm_tokens_est),
        ("account_index", account_index),
        ("cascade_hops", cascade_hops),
        ("reingest_saved_tokens_est", reingest_saved_tokens_est),
    ):
        if opt_int_val is not None:
            try:
                event[opt_int_key] = max(0, int(opt_int_val))
            except (TypeError, ValueError):
                pass
    _attach_slot_telemetry(event, slot_id=slot_id, queue_wait_ms=queue_wait_ms)

    line = json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n"
    lock_path = telemetry_dir / ".guard_funnel.lock"
    max_bytes = _resolve_funnel_max_bytes()
    max_archives = _resolve_funnel_max_archives()
    lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            os.chmod(lock_path, 0o600)
        except OSError:
            return sanitized_result
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        try:
            _rotate_funnel_if_needed(funnel_path, max_bytes, max_archives)
            with open(funnel_path, "a", encoding="utf-8") as fh:
                fh.write(line)
                fh.flush()
                os.fsync(fh.fileno())
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        os.close(lock_fd)
    return event


def record_event(
    bridge_root: Path,
    *,
    event_type: str,
    task_id: str,
    task_type: str = "",
    repo_name: str = "",
    channel: str = "",
    web_model: str = "",
    thinking_level: str = "",
    raw_input_bytes: int = 0,
    raw_input_tokens_est: int = 0,
    condensed_result_bytes: int = 0,
    condensed_result_tokens_est: int = 0,
    latency_s: float = 0.0,
    status: str = "ok",
    synthetic: bool = False,
    note: str = "",
    trigger_id: Optional[str] = None,
    decision_id: Optional[str] = None,
    role: Optional[str] = None,
    input_scope: str = "",
    prompt_tokens_est: int = 0,
    bundle_tokens_est: int = 0,
    session_hash: Optional[str] = None,
    offload_id: Optional[str] = None,
    attempt_id: Optional[str] = None,
    slot_id: Optional[int] = None,
    queue_wait_ms: Optional[int] = None,
    local_llm_tokens_est: Optional[int] = None,
    pool: Optional[str] = None,
    account_index: Optional[int] = None,
    cascade_hops: Optional[int] = None,
    reingest_saved_tokens_est: Optional[int] = None,
    preset: Optional[str] = None,
) -> Dict[str, Any]:
    """Append an anonymized offload telemetry event atomically to offload_events.jsonl."""
    telemetry_dir = resolve_telemetry_dir(bridge_root)
    events_path = telemetry_dir / "offload_events.jsonl"
    _guard_pytest_prod_telemetry_write(events_path)
    telemetry_dir.mkdir(parents=True, exist_ok=True)

    raw_bytes = max(0, int(raw_input_bytes))
    raw_tokens = max(0, int(raw_input_tokens_est))
    condensed_bytes = max(0, int(condensed_result_bytes))
    condensed_tokens = max(0, int(condensed_result_tokens_est))
    prompt_tok = max(0, int(prompt_tokens_est))
    bundle_tok = max(0, int(bundle_tokens_est))
    lat_s = round(max(0.0, float(latency_s)), 3)
    telemetry_mismatch = bool(
        (raw_bytes > 0 and raw_tokens == 0)
        or (raw_bytes > 4096 and raw_bytes > max(1, raw_tokens) * 20)
    )

    compression_ratio = (
        round(raw_tokens / max(1, condensed_tokens), 2) if condensed_tokens > 0 else 0.0
    )
    direct_saved = max(0, raw_tokens - condensed_tokens)
    canon_web_model, raw_web_model = canonicalize_web_model(web_model)
    clean_channel = sanitize_telemetry_text(str(channel).strip())
    clean_pool = sanitize_telemetry_text(str(pool).strip()) if pool is not None else ""
    cost_eq = _compute_cost_equivalents(
        direct_saved,
        raw_input_tokens=raw_tokens,
        condensed_result_tokens=condensed_tokens,
        web_model=canon_web_model,
        channel=clean_channel,
        pool=clean_pool,
    )

    event: Dict[str, Any] = {
        "schema_version": ANALYTICS_VERSION,
        "ts_utc": _utc_now_iso(),
        "date_local": _local_today_str(),
        "event_type": sanitize_telemetry_text(str(event_type).strip()),
        "task_id": sanitize_telemetry_text(str(task_id).strip()),
        "task_type": sanitize_telemetry_text(str(task_type).strip()),
        "repo_name": sanitize_repo_name(repo_name),
        "channel": clean_channel,
        "web_model": canon_web_model,
        "thinking_level": sanitize_telemetry_text(str(thinking_level).strip()),
        "raw_input_bytes": raw_bytes,
        "raw_input_tokens_est": raw_tokens,
        "condensed_result_bytes": condensed_bytes,
        "condensed_result_tokens_est": condensed_tokens,
        "compression_ratio": compression_ratio,
        "direct_tokens_saved_est": direct_saved,
        "api_equiv_cost_usd": cost_eq["api_equiv_cost_usd"],
        "hydrogen_equiv_usd_1x": cost_eq["hydrogen_equiv_usd_1x"],
        "carbon_equiv_usd_1x": cost_eq["carbon_equiv_usd_1x"],
        "neon_equiv_usd_1x": cost_eq["neon_equiv_usd_1x"],
        "opus_equiv_usd_1x": cost_eq["opus_equiv_usd_1x"],
        "latency_s": lat_s,
        "status": sanitize_telemetry_text(str(status).strip() or "ok"),
        "synthetic": bool(synthetic),
        "note": sanitize_telemetry_text(str(note).strip()),
        "telemetry_mismatch": telemetry_mismatch,
    }
    if raw_web_model:
        event["web_model_raw"] = raw_web_model
    if input_scope:
        event["input_scope"] = sanitize_telemetry_text(str(input_scope).strip())
    if prompt_tok > 0:
        event["prompt_tokens_est"] = prompt_tok
    if bundle_tok > 0:
        event["bundle_tokens_est"] = bundle_tok
    for field_name, raw_val, env_name in (
        ("trigger_id", trigger_id, "AGY_BRIDGE_TRIGGER_ID"),
        ("decision_id", decision_id, "AGY_BRIDGE_DECISION_ID"),
        ("session_hash", session_hash, "AGY_BRIDGE_SESSION_HASH"),
        ("offload_id", offload_id, "AGY_BRIDGE_OFFLOAD_ID"),
        ("attempt_id", attempt_id, "AGY_BRIDGE_ATTEMPT_ID"),
    ):
        resolved_val = os.environ.get(env_name) if raw_val is None else raw_val
        if resolved_val is not None:
            cleaned_val = sanitize_telemetry_text(str(resolved_val).strip())
            if cleaned_val:
                event[field_name] = cleaned_val
    if role is not None and str(role).strip():
        event["role"] = normalize_role_label(role)
    if pool is not None and str(pool).strip():
        event["pool"] = sanitize_telemetry_text(str(pool).strip())
    if preset is not None and str(preset).strip():
        event["preset"] = sanitize_telemetry_text(str(preset).strip())
    for opt_int_key, opt_int_val in (
        ("local_llm_tokens_est", local_llm_tokens_est),
        ("account_index", account_index),
        ("cascade_hops", cascade_hops),
        ("reingest_saved_tokens_est", reingest_saved_tokens_est),
    ):
        if opt_int_val is not None:
            try:
                event[opt_int_key] = max(0, int(opt_int_val))
            except (TypeError, ValueError):
                pass
    _attach_slot_telemetry(event, slot_id=slot_id, queue_wait_ms=queue_wait_ms)

    line = json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n"
    with open(events_path, "a", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    return event


record_offload_event = record_event


def _parse_int_cell(cell: str) -> int:
    cleaned = cell.replace("*", "").replace(",", "").strip()
    m = re.search(r"-?\d+", cleaned)
    return int(m.group(0)) if m else 0


def _parse_float_cell(cell: str) -> float:
    cleaned = cell.replace("*", "").replace(",", "").replace("$", "").replace("%", "").strip()
    m = re.search(r"-?\d+(?:\.\d+)?", cleaned)
    return float(m.group(0)) if m else 0.0


def _parse_scaled_tokens(cell: str) -> int:
    cleaned = cell.replace("*", "").replace(",", "").strip().upper()
    m = re.search(r"(-?\d+(?:\.\d+)?)\s*([KMB]?)", cleaned)
    if not m:
        return 0
    val = float(m.group(1))
    unit = m.group(2)
    scale = {"": 1.0, "K": 1_000.0, "M": 1_000_000.0, "B": 1_000_000_000.0}.get(unit, 1.0)
    return int(round(val * scale))


def _parse_cache_drop_cell(cell: str) -> Tuple[int, float, int]:
    """Parse cell like '**190 (2.6%) / 冷233**' -> (mid_zero, mid_rate_pct, cold_zero)."""
    cleaned = cell.replace("*", "").replace(",", "").strip()
    m = re.search(
        r"(\d+)\s*\(\s*([\d.]+)%\s*\)\s*/\s*[^\d]*(\d+)",
        cleaned,
    )
    if m:
        return int(m.group(1)), float(m.group(2)), int(m.group(3))
    nums = re.findall(r"\d+(?:\.\d+)?", cleaned)
    mid_zero = int(float(nums[0])) if len(nums) >= 1 else 0
    mid_rate = float(nums[1]) if len(nums) >= 2 else 0.0
    cold_zero = int(float(nums[2])) if len(nums) >= 3 else 0
    return mid_zero, mid_rate, cold_zero


def parse_usage_by_day_markdown(md_path: Path) -> List[Dict[str, Any]]:
    """Parse daily subtotal rows ('当日小计') from usage_stats_by_day_latest.md."""
    if not md_path.is_file():
        return []
    text = md_path.read_text(encoding="utf-8", errors="replace")
    rows: List[Dict[str, Any]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line.startswith("|") or _SUBTOTAL_MARKER not in line:
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) < 10:
            continue
        date_str = cells[0].replace("*", "").strip()
        if not _DATE_RE.match(date_str):
            continue
        steps = _parse_int_cell(cells[2])
        mid_zero_steps, mid_zero_rate_pct, cold_zero_steps = _parse_cache_drop_cell(cells[3])
        avg_input_per_step = _parse_scaled_tokens(cells[4])
        cache_read_tokens = _parse_int_cell(cells[5])
        uncached_input_tokens = _parse_int_cell(cells[6])
        output_tokens = _parse_int_cell(cells[7])
        cache_hit_rate_pct = _parse_float_cell(cells[8])
        est_cost_usd = round(_parse_float_cell(cells[9]), 2)
        total_input_tokens = cache_read_tokens + uncached_input_tokens
        if avg_input_per_step <= 0 and steps > 0 and total_input_tokens > 0:
            avg_input_per_step = int(round(total_input_tokens / steps))
        rows.append(
            {
                "date": date_str,
                "steps": steps,
                "mid_zero_steps": mid_zero_steps,
                "mid_zero_rate_pct": round(mid_zero_rate_pct, 2),
                "cold_zero_steps": cold_zero_steps,
                "avg_input_per_step": avg_input_per_step,
                "cache_read_tokens": cache_read_tokens,
                "uncached_input_tokens": uncached_input_tokens,
                "total_input_tokens": total_input_tokens,
                "output_tokens": output_tokens,
                "cache_hit_rate_pct": round(cache_hit_rate_pct, 2),
                "est_cost_usd": est_cost_usd,
            }
        )
    by_date: Dict[str, Dict[str, Any]] = {r["date"]: r for r in rows}
    return [by_date[d] for d in sorted(by_date.keys())]


def _extract_usage_summary(usage_data: Dict[str, Any]) -> Tuple[str, str, Dict[str, Any], List[Dict[str, Any]]]:
    """Extract anonymized summary and model rows from usage_stats_latest.json."""
    generated_at = str(usage_data.get("generated_at") or "").strip()
    baseline_date = generated_at[:10] if len(generated_at) >= 10 and _DATE_RE.match(generated_at[:10]) else _local_today_str()
    raw_summary = usage_data.get("summary")
    summary_src = raw_summary if isinstance(raw_summary, dict) else {}

    steps = int(summary_src.get("steps") or 0)
    total_input = int(summary_src.get("total_input_tokens") or 0)
    uncached_input = int(summary_src.get("uncached_input_tokens") or 0)
    cache_read = int(summary_src.get("cache_read_tokens") or 0)
    if total_input <= 0 and (uncached_input > 0 or cache_read > 0):
        total_input = uncached_input + cache_read
    avg_input = int(summary_src.get("avg_input_per_step") or (round(total_input / steps) if steps > 0 else 0))

    summary: Dict[str, Any] = {
        "steps": steps,
        "avg_input_per_step": avg_input,
        "total_input_tokens": total_input,
        "uncached_input_tokens": uncached_input,
        "cache_read_tokens": cache_read,
        "output_tokens": int(summary_src.get("output_tokens") or 0),
        "cache_hit_rate_pct": round(float(summary_src.get("cache_hit_rate_pct") or 0.0), 2),
        "est_cost_usd": round(float(summary_src.get("est_cost_usd") or 0.0), 4),
        "cache_drop_waste_usd": round(float(summary_src.get("cache_drop_waste_usd") or 0.0), 4),
        "cold_zero_steps": int(summary_src.get("cold_zero_steps") or 0),
        "mid_zero_steps": int(summary_src.get("mid_zero_steps") or 0),
        "mid_zero_rate_pct": round(float(summary_src.get("mid_zero_rate_pct") or 0.0), 2),
    }

    models_summary: List[Dict[str, Any]] = []
    for row in usage_data.get("rows") or []:
        if not isinstance(row, dict):
            continue
        model_name = sanitize_telemetry_text(str(row.get("model") or "").strip())
        if not model_name:
            continue
        models_summary.append(
            {
                "model": model_name,
                "steps": int(row.get("steps") or 0),
                "avg_input_per_step": int(row.get("avg_input_per_step") or 0),
                "total_input_tokens": int(row.get("total_input_tokens") or 0),
                "cache_hit_rate_pct": round(float(row.get("cache_hit_rate_pct") or 0.0), 2),
                "est_cost_usd": round(float(row.get("est_cost_usd") or 0.0), 4),
                "cache_drop_waste_usd": round(float(row.get("cache_drop_waste_usd") or 0.0), 4),
            }
        )

    return generated_at, baseline_date, summary, models_summary


def _resolve_usage_paths(
    usage_json_path: Optional[Path],
    usage_by_day_md_path: Optional[Path],
) -> Tuple[Path, Path]:
    json_p = (
        Path(usage_json_path).expanduser()
        if usage_json_path is not None
        else DEFAULT_USAGE_JSON_PATH.expanduser()
    )
    md_p = (
        Path(usage_by_day_md_path).expanduser()
        if usage_by_day_md_path is not None
        else DEFAULT_USAGE_BY_DAY_MD_PATH.expanduser()
    )
    return json_p, md_p


def freeze_baseline(
    telemetry_dir: Path,
    *,
    usage_json_path: Optional[Path] = None,
    usage_by_day_md_path: Optional[Path] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """Freeze anonymized pre-bridge AGY usage baseline into baseline_before_bridge.json."""
    t_dir = Path(telemetry_dir).expanduser().resolve()
    t_dir.mkdir(parents=True, exist_ok=True)
    baseline_path = t_dir / "baseline_before_bridge.json"

    if baseline_path.is_file() and not force:
        with open(baseline_path, "r", encoding="utf-8") as fh:
            existing = json.load(fh)
        if isinstance(existing, dict):
            return _sanitize_obj(existing)

    json_p, md_p = _resolve_usage_paths(usage_json_path, usage_by_day_md_path)

    usage_data: Dict[str, Any] = {}
    if json_p.is_file():
        with open(json_p, "r", encoding="utf-8") as fh:
            loaded = json.load(fh)
            if isinstance(loaded, dict):
                usage_data = loaded

    generated_at, baseline_date, summary, models_summary = _extract_usage_summary(usage_data)
    daily_totals = parse_usage_by_day_markdown(md_p)
    if not generated_at and daily_totals:
        baseline_date = daily_totals[-1]["date"]

    # If summary wasn't populated from JSON, derive it from daily_totals
    if summary["steps"] == 0 and daily_totals:
        agg = _aggregate_daily_rows(daily_totals)
        summary.update(
            {
                "steps": agg["total_steps"],
                "avg_input_per_step": int(round(agg["avg_input_per_step"] or 0)),
                "total_input_tokens": agg["total_input_tokens"],
                "uncached_input_tokens": agg["total_uncached_input_tokens"],
                "cache_read_tokens": agg["total_cache_read_tokens"],
                "output_tokens": agg["total_output_tokens"],
                "cache_hit_rate_pct": agg["cache_hit_rate_pct"] or 0.0,
                "est_cost_usd": round(agg["total_cost_usd"], 4),
                "cold_zero_steps": agg["total_cold_zero_steps"],
                "mid_zero_steps": agg["total_mid_zero_steps"],
                "mid_zero_rate_pct": agg["mid_zero_rate_pct"] or 0.0,
            }
        )

    baseline: Dict[str, Any] = {
        "schema_version": ANALYTICS_VERSION,
        "frozen_at_utc": _utc_now_iso(),
        "baseline_date": baseline_date,
        "generated_at": sanitize_telemetry_text(generated_at),
        "timezone": sanitize_telemetry_text(str(usage_data.get("timezone") or "UTC+08:00")),
        "days_filter": int(usage_data.get("days_filter") or len(daily_totals) or 14),
        "scanned_files": int(usage_data.get("scanned_files") or 0),
        "active_sessions": int(usage_data.get("active_sessions") or 0),
        "summary": summary,
        "models_summary": models_summary,
        "daily_totals": daily_totals,
        "daily_count": len(daily_totals),
    }
    baseline = _sanitize_obj(baseline)
    _atomic_write_json(baseline_path, baseline)
    return baseline


_DEFAULT_TOMBSTONE_TASK_IDS: Set[str] = {"handoff_conv-test-1234"}


def _load_telemetry_tombstones(telemetry_dir: Path) -> Set[str]:
    """Load built-in and sidecar tombstones.json synthetic task_id exclusions."""
    tombstones: Set[str] = set(_DEFAULT_TOMBSTONE_TASK_IDS)
    tomb_path = Path(telemetry_dir) / "tombstones.json"
    if not tomb_path.is_file():
        return tombstones
    try:
        loaded = json.loads(tomb_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return tombstones
    if isinstance(loaded, dict):
        raw_ids = loaded.get("synthetic_task_ids")
        if isinstance(raw_ids, list):
            for item in raw_ids:
                tid = sanitize_telemetry_text(str(item or "").strip())
                if tid:
                    tombstones.add(tid)
    return tombstones


_EVENTS_READ_CACHE: Dict[str, Tuple[Tuple[int, int, int, int], List[Dict[str, Any]]]] = {}
_EVENTS_CACHE_MAX_ENTRIES = 8


def _read_events(events_path: Path) -> List[Dict[str, Any]]:
    try:
        st = events_path.stat()
    except OSError:
        return []
    tomb_path = events_path.parent / "synthetic_tombstones.json"
    try:
        tomb_mtime = tomb_path.stat().st_mtime_ns
    except OSError:
        tomb_mtime = 0
    sig = (st.st_ino, st.st_size, st.st_mtime_ns, tomb_mtime)
    cache_key = str(events_path)
    cached = _EVENTS_READ_CACHE.get(cache_key)
    if cached is not None and cached[0] == sig:
        return list(cached[1])
    tombstones = _load_telemetry_tombstones(events_path.parent)
    events: List[Dict[str, Any]] = []
    for item in _iter_jsonl_stream(events_path):
        sanitized = _sanitize_obj(item)
        tid = str(sanitized.get("task_id") or "").strip()
        if tid and tid in tombstones:
            sanitized = dict(sanitized)
            sanitized["synthetic"] = True
            sanitized["synthetic_tombstoned"] = True
        events.append(sanitized)
    if len(_EVENTS_READ_CACHE) >= _EVENTS_CACHE_MAX_ENTRIES:
        _EVENTS_READ_CACHE.clear()
    _EVENTS_READ_CACHE[cache_key] = (sig, events)
    return list(events)


def _aggregate_daily_rows(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    days_count = len(rows)
    total_steps = sum(int(r.get("steps") or 0) for r in rows)
    total_cache_read = sum(int(r.get("cache_read_tokens") or 0) for r in rows)
    total_uncached = sum(int(r.get("uncached_input_tokens") or 0) for r in rows)
    total_input = sum(
        int(r.get("total_input_tokens") or (int(r.get("cache_read_tokens") or 0) + int(r.get("uncached_input_tokens") or 0)))
        for r in rows
    )
    total_output = sum(int(r.get("output_tokens") or 0) for r in rows)
    total_cost = round(sum(float(r.get("est_cost_usd") or 0.0) for r in rows), 2)
    total_mid_zero = sum(int(r.get("mid_zero_steps") or 0) for r in rows)
    total_cold_zero = sum(int(r.get("cold_zero_steps") or 0) for r in rows)

    total_new_tokens = total_uncached + total_output
    avg_input = round(total_input / total_steps, 1) if total_steps > 0 else None
    new_tokens_per_1k_steps = round(1000.0 * total_new_tokens / total_steps, 1) if total_steps > 0 else None
    uncached_per_1k_steps = round(1000.0 * total_uncached / total_steps, 1) if total_steps > 0 else None
    output_per_1k_steps = round(1000.0 * total_output / total_steps, 1) if total_steps > 0 else None
    avg_daily_cost = round(total_cost / days_count, 2) if days_count > 0 else None
    avg_daily_steps = round(total_steps / days_count, 1) if days_count > 0 else None
    cache_hit = round(100.0 * total_cache_read / total_input, 2) if total_input > 0 else None
    mid_zero_rate = round(100.0 * total_mid_zero / total_steps, 2) if total_steps > 0 else None

    return {
        "days_count": days_count,
        "dates": [str(r.get("date") or "") for r in rows],
        "total_steps": total_steps,
        "avg_daily_steps": avg_daily_steps,
        "total_input_tokens": total_input,
        "total_cache_read_tokens": total_cache_read,
        "total_uncached_input_tokens": total_uncached,
        "total_output_tokens": total_output,
        "total_new_tokens": total_new_tokens,
        "new_tokens_per_1k_steps": new_tokens_per_1k_steps,
        "uncached_per_1k_steps": uncached_per_1k_steps,
        "output_per_1k_steps": output_per_1k_steps,
        "avg_input_per_step": avg_input,
        "cache_hit_rate_pct": cache_hit,
        "total_cost_usd": total_cost,
        "avg_daily_cost_usd": avg_daily_cost,
        "total_mid_zero_steps": total_mid_zero,
        "total_cold_zero_steps": total_cold_zero,
        "mid_zero_rate_pct": mid_zero_rate,
    }


def _deduplicate_task_events(
    events: Sequence[Dict[str, Any]],
    *,
    include_uncollected: bool = False,
) -> Tuple[List[Dict[str, Any]], int]:
    """Consolidate multi-stage events (pack->relay->submit->collect) per task_id.

    Prevents double-counting token savings when multiple lifecycle stages emit
    events for the same task_id.
    """
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    anonymous_idx = 0
    for ev in events:
        tid = str(ev.get("task_id") or "").strip()
        if not tid:
            anonymous_idx += 1
            tid = f"__anon_{anonymous_idx}"
        grouped.setdefault(tid, []).append(ev)

    consolidated: List[Dict[str, Any]] = []
    pending_pack_only = 0
    pricing_rates = load_pricing_rates()
    for tid, group in grouped.items():
        # Sort by stage priority then timestamp so higher lifecycle stage wins metadata.
        sorted_group = sorted(
            group,
            key=lambda e: (
                _LIFECYCLE_STAGE_PRIORITY.get(str(e.get("event_type") or "").lower(), 0),
                str(e.get("ts_utc") or ""),
            ),
        )
        best = sorted_group[-1]

        # Pair raw_bytes & raw_tokens from the stage with consistent/largest valid input scope
        # rather than taking disconnected maxes across stages.
        def _raw_pair_key(e: Dict[str, Any]) -> Tuple[int, int, int, int]:
            rb = int(e.get("raw_input_bytes") or 0)
            rt = int(e.get("raw_input_tokens_est") or 0)
            consistent = 1 if (rt > 0 and (rb == 0 or rb <= rt * 20)) else 0
            st_prio = _LIFECYCLE_STAGE_PRIORITY.get(str(e.get("event_type") or "").lower(), 0)
            return (consistent, rt, st_prio, rb)

        raw_ev = max(group, key=_raw_pair_key)
        raw_bytes = int(raw_ev.get("raw_input_bytes") or 0)
        raw_tokens = int(raw_ev.get("raw_input_tokens_est") or 0)
        telemetry_mismatch = bool(
            (raw_bytes > 0 and raw_tokens == 0)
            or (raw_bytes > 4096 and raw_bytes > max(1, raw_tokens) * 20)
        )
        prompt_tok = int(raw_ev.get("prompt_tokens_est") or 0)
        bundle_tok = int(raw_ev.get("bundle_tokens_est") or 0)
        input_scope = str(raw_ev.get("input_scope") or "").strip()
        best_note = str(best.get("note") or raw_ev.get("note") or "").strip()

        # Prefer latest non-zero condensed result from highest stage
        condensed_bytes = 0
        condensed_tokens = 0
        for e in sorted_group:
            cb = int(e.get("condensed_result_bytes") or 0)
            ct = int(e.get("condensed_result_tokens_est") or 0)
            if cb > 0:
                condensed_bytes = cb
            if ct > 0:
                condensed_tokens = ct

        channel = ""
        web_model = ""
        thinking_level = ""
        task_type = ""
        repo_name = ""
        date_local = ""
        latency_s = 0.0
        pool_val = ""
        preset_val = ""
        account_idx_val: Optional[int] = None
        cascade_hops_val = 0
        reingest_saved_val = 0
        local_llm_tok_val = 0
        generic_channels = ("", "manual", "pack", "unspecified")
        for e in sorted_group:
            ch_val = str(e.get("channel") or "").strip()
            if ch_val and (not channel or channel in generic_channels or ch_val not in generic_channels):
                channel = ch_val
            if e.get("web_model"):
                web_model = str(e["web_model"])
            if e.get("thinking_level"):
                thinking_level = str(e["thinking_level"])
            if e.get("task_type"):
                task_type = str(e["task_type"])
            if e.get("repo_name"):
                repo_name = sanitize_repo_name(str(e["repo_name"]))
            if e.get("date_local"):
                date_local = str(e["date_local"])
            lat = float(e.get("latency_s") or 0.0)
            if lat > 0.0:
                latency_s = lat
            if e.get("pool"):
                pool_val = str(e["pool"]).strip()
            if e.get("preset"):
                preset_val = str(e["preset"]).strip()
            if e.get("account_index") is not None:
                try:
                    account_idx_val = int(e["account_index"])
                except (TypeError, ValueError):
                    pass
            if e.get("cascade_hops") is not None:
                try:
                    cascade_hops_val = max(cascade_hops_val, int(e["cascade_hops"]))
                except (TypeError, ValueError):
                    pass
            if e.get("reingest_saved_tokens_est") is not None:
                try:
                    reingest_saved_val = max(reingest_saved_val, int(e["reingest_saved_tokens_est"]))
                except (TypeError, ValueError):
                    pass
            if e.get("local_llm_tokens_est") is not None:
                try:
                    local_llm_tok_val = max(local_llm_tok_val, int(e["local_llm_tokens_est"]))
                except (TypeError, ValueError):
                    pass

        event_types_seen = {str(e.get("event_type") or "").lower() for e in group}
        status = str(best.get("status") or "ok")
        if include_uncollected:
            has_realized_stage = (
                bool(event_types_seen & {"collect", "submit", "relay"})
                or condensed_tokens > 0
            )
        else:
            has_realized_stage = "collect" in event_types_seen
        is_realized = status == "ok" and has_realized_stage
        if not is_realized:
            pending_pack_only += 1
            continue

        direct_saved = max(0, raw_tokens - condensed_tokens)
        compression_ratio = (
            round(raw_tokens / max(1, condensed_tokens), 2) if condensed_tokens > 0 else 0.0
        )
        eff_channel = channel or "unspecified"
        eff_model = web_model or "unspecified"
        eff_pool = pool_val or (
            "local-llm" if eff_channel.lower() in ("local-llm", "local_llm")
            else ("http-api" if "http-api" in eff_channel.lower() else ("web-gemini" if eff_channel != "unspecified" else ""))
        )
        cost_eq = _compute_cost_equivalents(
            direct_saved,
            raw_input_tokens=raw_tokens,
            condensed_result_tokens=condensed_tokens,
            web_model=eff_model,
            channel=eff_channel,
            pool=eff_pool,
            pricing_rates=pricing_rates,
        )

        consolidated.append(
            {
                "task_id": "" if tid.startswith("__anon_") else tid,
                "event_type": str(best.get("event_type") or ""),
                "date_local": date_local or _local_today_str(),
                "task_type": task_type or "unspecified",
                "repo_name": repo_name,
                "channel": eff_channel,
                "web_model": eff_model,
                "thinking_level": thinking_level,
                "raw_input_bytes": raw_bytes,
                "raw_input_tokens_est": raw_tokens,
                "condensed_result_bytes": condensed_bytes,
                "condensed_result_tokens_est": condensed_tokens,
                "compression_ratio": compression_ratio,
                "direct_tokens_saved_est": direct_saved,
                "api_equiv_cost_usd": cost_eq["api_equiv_cost_usd"],
                "hydrogen_equiv_usd_1x": cost_eq["hydrogen_equiv_usd_1x"],
                "carbon_equiv_usd_1x": cost_eq["carbon_equiv_usd_1x"],
                "neon_equiv_usd_1x": cost_eq["neon_equiv_usd_1x"],
                "opus_equiv_usd_1x": cost_eq["opus_equiv_usd_1x"],
                "latency_s": round(latency_s, 3),
                "status": status,
                "telemetry_mismatch": telemetry_mismatch,
                "prompt_tokens_est": prompt_tok,
                "bundle_tokens_est": bundle_tok,
                "input_scope": input_scope,
                "note": best_note,
                "pool": eff_pool,
                "account_index": account_idx_val,
                "cascade_hops": cascade_hops_val,
                "reingest_saved_tokens_est": reingest_saved_val,
                "local_llm_tokens_est": local_llm_tok_val,
                "preset": preset_val,
            }
        )

    return consolidated, pending_pack_only


def _aggregate_task_bucket(tasks: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    count = len(tasks)
    raw_bytes = sum(int(t["raw_input_bytes"]) for t in tasks)
    raw_tokens = sum(int(t["raw_input_tokens_est"]) for t in tasks)
    condensed_bytes = sum(int(t["condensed_result_bytes"]) for t in tasks)
    condensed_tokens = sum(int(t["condensed_result_tokens_est"]) for t in tasks)
    direct_saved = sum(int(t["direct_tokens_saved_est"]) for t in tasks)
    avg_input_per_task = round(raw_tokens / count, 1) if count > 0 else 0.0
    ratios = [float(t["compression_ratio"]) for t in tasks if float(t["compression_ratio"]) > 0]
    avg_ratio = round(sum(ratios) / len(ratios), 2) if ratios else 0.0
    weighted_ratio = (
        round(raw_tokens / max(1, condensed_tokens), 2) if condensed_tokens > 0 else 0.0
    )
    latencies = [float(t["latency_s"]) for t in tasks if float(t["latency_s"]) > 0]
    avg_latency = round(sum(latencies) / len(latencies), 2) if latencies else 0.0
    api_equiv_cost = round(sum(float(t.get("api_equiv_cost_usd") or 0.0) for t in tasks), 4)
    h_1x = round(sum(float(t.get("hydrogen_equiv_usd_1x") or 0.0) for t in tasks), 4)
    c_1x = round(sum(float(t.get("carbon_equiv_usd_1x") or 0.0) for t in tasks), 4)
    n_1x = round(sum(float(t.get("neon_equiv_usd_1x") or 0.0) for t in tasks), 4)
    o_1x = round(sum(float(t.get("opus_equiv_usd_1x") or 0.0) for t in tasks), 4)
    telemetry_mismatches = sum(1 for t in tasks if t.get("telemetry_mismatch"))
    return {
        "tasks": count,
        "raw_input_bytes": raw_bytes,
        "raw_input_tokens_est": raw_tokens,
        "avg_input_per_task": avg_input_per_task,
        "condensed_result_bytes": condensed_bytes,
        "condensed_result_tokens_est": condensed_tokens,
        "total_tokens_est": raw_tokens + condensed_tokens,
        "direct_tokens_saved_est": direct_saved,
        "avg_compression_ratio": avg_ratio,
        "weighted_compression_ratio": weighted_ratio,
        "avg_latency_s": avg_latency,
        "telemetry_mismatches": telemetry_mismatches,
        "api_equiv_cost_usd": api_equiv_cost,
        "hydrogen_equiv_usd_1x": h_1x,
        "carbon_equiv_usd_1x": c_1x,
        "neon_equiv_usd_1x": n_1x,
        "opus_equiv_usd_1x": o_1x,
    }


def _group_tasks_by(tasks: Sequence[Dict[str, Any]], key: str, sort_by_key: bool = False) -> Dict[str, Dict[str, Any]]:
    buckets: Dict[str, List[Dict[str, Any]]] = {}
    for t in tasks:
        val = str(t.get(key) or "unspecified")
        buckets.setdefault(val, []).append(t)
    aggregated = {k: _aggregate_task_bucket(v) for k, v in buckets.items()}
    if sort_by_key:
        return {k: aggregated[k] for k in sorted(aggregated.keys())}
    return dict(
        sorted(
            aggregated.items(),
            key=lambda kv: (-kv[1]["direct_tokens_saved_est"], -kv[1]["tasks"], kv[0]),
        )
    )


def _pct_delta(after: Optional[float], before: Optional[float]) -> Optional[float]:
    if after is None or before is None or before == 0:
        return None
    return round(100.0 * (after - before) / before, 2)


def _abs_delta(after: Optional[float], before: Optional[float], digits: int = 2) -> Optional[float]:
    if after is None or before is None:
        return None
    return round(after - before, digits)


def _utc_now_dt() -> datetime:
    return datetime.now(timezone.utc)


def _parse_ts_utc(raw: Any) -> Optional[datetime]:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt


def _parse_schema_major(schema_ver: Any) -> int:
    if schema_ver is None or isinstance(schema_ver, bool):
        return 0
    if isinstance(schema_ver, (int, float)):
        return int(schema_ver)
    if isinstance(schema_ver, str):
        m = re.match(r"^\s*(\d+)", schema_ver)
        if m:
            return int(m.group(1))
    return 0


def _is_legacy_guard_event(ev: Dict[str, Any]) -> bool:
    """Return True if event predates Schema v2 or violates v2 event_id/guard_decision contract."""
    if _parse_schema_major(ev.get("schema_version")) < 2:
        return True
    if not str(ev.get("event_id") or "").strip():
        return True
    ev_name = str(ev.get("event") or "").strip()
    if not ev_name:
        return True
    if ev_name == "guard_decision":
        if not str(ev.get("decision_id") or "").strip():
            return True
        if not isinstance(ev.get("eligible"), bool):
            return True
        if not isinstance(ev.get("candidate"), bool):
            return True
    return False


def _extract_event_date_str(ev: Dict[str, Any], dt_utc: Optional[datetime]) -> str:
    raw_date = str(ev.get("date_local") or "").strip()
    if _DATE_RE.match(raw_date):
        return raw_date
    if dt_utc is not None:
        return dt_utc.strftime("%Y-%m-%d")
    return ""


def _policy_version_sort_key(ver: str) -> Tuple[Tuple[Tuple[int, Any], ...], str]:
    tokens = re.findall(r"\d+|[A-Za-z]+", ver or "")
    parsed = tuple((0, int(t)) if t.isdigit() else (1, t.lower()) for t in tokens)
    return parsed, ver


def _extract_raw_date_from_line(
    raw_line: str,
    *,
    include_synthetic: bool = True,
) -> Optional[str]:
    stripped = raw_line.strip()
    if not stripped:
        return None
    try:
        obj = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict):
        return None
    if not include_synthetic and obj.get("synthetic") is True:
        return None
    raw_d = str(obj.get("date_local") or "").strip()
    if _DATE_RE.match(raw_d):
        return raw_d
    dt_utc = _parse_ts_utc(obj.get("ts") or obj.get("ts_utc"))
    if dt_utc is not None:
        return dt_utc.strftime("%Y-%m-%d")
    return None


def _sample_funnel_file_date_bounds(
    fpath: Path,
    *,
    include_synthetic: bool = True,
) -> Tuple[Optional[str], Optional[str]]:
    """Sample first and last valid event date from a JSONL file without reading the full file."""
    try:
        size = fpath.stat().st_size
    except OSError:
        return None, None
    if size <= 0:
        return None, None
    chunk_bytes = 8192
    first_date: Optional[str] = None
    last_date: Optional[str] = None
    try:
        with open(fpath, "rb") as fh:
            head_raw = fh.read(chunk_bytes).decode("utf-8", errors="replace")
            head_lines = head_raw.splitlines()
            if size > chunk_bytes and len(head_lines) > 1:
                head_lines = head_lines[:-1]
            for line in head_lines:
                d = _extract_raw_date_from_line(line, include_synthetic=include_synthetic)
                if d is not None:
                    first_date = d
                    break

            if size <= chunk_bytes:
                for line in reversed(head_lines):
                    d = _extract_raw_date_from_line(line, include_synthetic=include_synthetic)
                    if d is not None:
                        last_date = d
                        break
            else:
                offset = max(0, size - chunk_bytes)
                fh.seek(offset)
                tail_raw = fh.read(chunk_bytes).decode("utf-8", errors="replace")
                tail_lines = tail_raw.splitlines()
                if offset > 0 and len(tail_lines) > 1:
                    tail_lines = tail_lines[1:]
                for line in reversed(tail_lines):
                    d = _extract_raw_date_from_line(line, include_synthetic=include_synthetic)
                    if d is not None:
                        last_date = d
                        break
    except OSError:
        return None, None
    return first_date, last_date


def _read_guard_funnel_files(
    telemetry_dir: Path,
    *,
    cutoff_date_str: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Read guard_funnel.jsonl and rotated archives .1..N with cross-file event_id dedup."""
    max_archives = _resolve_funnel_max_archives()
    suffixes = [f".{k}" for k in range(max_archives, 0, -1)] + [""]
    archive_exists = {
        k: (telemetry_dir / f"guard_funnel.jsonl.{k}").is_file()
        for k in range(1, max_archives + 1)
    }
    has_archive_gap = any(
        archive_exists[k] and not archive_exists[k - 1]
        for k in range(2, max_archives + 1)
    )

    skip_before_date: Optional[str] = None
    if cutoff_date_str and _DATE_RE.match(cutoff_date_str):
        try:
            c_dt = datetime.strptime(cutoff_date_str, "%Y-%m-%d").date()
            skip_before_date = (c_dt - timedelta(days=1)).strftime("%Y-%m-%d")
        except ValueError:
            skip_before_date = None

    seen_event_ids: Set[str] = set()
    deduped_events: List[Dict[str, Any]] = []
    files_read: List[str] = []
    skipped_older_archives: List[str] = []
    earliest_skipped_date: Optional[str] = None
    physical_lines = 0
    parsed_events = 0
    malformed_lines = 0
    duplicate_event_ids = 0
    partial_tail = False

    for suffix in suffixes:
        fname = f"guard_funnel.jsonl{suffix}"
        fpath = telemetry_dir / fname
        if not fpath.is_file():
            continue
        is_active = suffix == ""
        if not is_active and skip_before_date is not None:
            first_d, last_d = _sample_funnel_file_date_bounds(fpath)
            if first_d is not None and last_d is not None and max(first_d, last_d) < skip_before_date:
                skipped_older_archives.append(fname)
                cand_min = min(first_d, last_d)
                if earliest_skipped_date is None or cand_min < earliest_skipped_date:
                    earliest_skipped_date = cand_min
                continue
        files_read.append(fname)
        with open(fpath, "r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                if not raw_line.strip():
                    continue
                physical_lines += 1
                try:
                    item = json.loads(raw_line)
                except json.JSONDecodeError:
                    if is_active and not raw_line.endswith("\n"):
                        partial_tail = True
                    else:
                        malformed_lines += 1
                    continue
                if not isinstance(item, dict):
                    malformed_lines += 1
                    continue
                parsed_events += 1
                clean_item = _sanitize_obj(item) if _needs_line_sanitize(raw_line) else item
                eid = str(clean_item.get("event_id") or "").strip()
                if eid:
                    if eid in seen_event_ids:
                        duplicate_event_ids += 1
                        continue
                    seen_event_ids.add(eid)
                deduped_events.append(clean_item)

    meta = {
        "files_read": files_read,
        "skipped_older_archives": skipped_older_archives,
        "earliest_skipped_date": earliest_skipped_date,
        "physical_lines": physical_lines,
        "parsed_events": parsed_events,
        "malformed_lines": malformed_lines,
        "duplicate_event_ids": duplicate_event_ids,
        "partial_tail": partial_tail,
        "max_archives": max_archives,
        "has_archive_3": archive_exists.get(3, False),
        "has_oldest_archive": archive_exists[max_archives],
        "has_archive_gap": has_archive_gap,
    }
    return deduped_events, meta


def _summarize_observations(events: Sequence[Dict[str, Any]]) -> Dict[str, Dict[str, int]]:
    obs_buckets: Dict[str, Dict[str, Any]] = {}
    for ev in events:
        ev_name = str(ev.get("event") or ev.get("event_type") or "unknown").strip() or "unknown"
        bucket = obs_buckets.setdefault(
            ev_name,
            {"events": 0, "decision_ids": set(), "episode_keys": set()},
        )
        bucket["events"] += 1
        did = str(ev.get("decision_id") or "").strip()
        if did:
            bucket["decision_ids"].add(did)
        raw_ep = ev.get("episode_id")
        if raw_ep is not None and not isinstance(raw_ep, bool):
            try:
                ep_id = int(raw_ep)
                ws_h = str(ev.get("workspace_hash") or "").strip()
                bucket["episode_keys"].add((ws_h, ep_id))
            except (TypeError, ValueError):
                pass
    return {
        k: {
            "events": v["events"],
            "distinct_decision_id": len(v["decision_ids"]),
            "distinct_episode_id": len(v["episode_keys"]),
        }
        for k, v in sorted(obs_buckets.items())
    }


_CANONICAL_REASONS = ("read-budget", "heavy", "everyday", "near_miss")
_CANONICAL_ROLES = ("4 Neon", "4 Hydrogen", "4 Carbon")
_READ_BUDGET_REASONS = frozenset({
    "large_file_budget_reached",
    "cumulative_budget_soft",
    "cumulative_budget_reached",
    "read-budget",
    "read_budget",
})
_BRIDGE_RUN_STATUS_PRIORITY = {
    "complete": 4,
    "ok": 4,
    "partial": 3,
    "error": 2,
    "start": 1,
    "queued": 1,
}


def _classify_trigger_reason(ev: Dict[str, Any]) -> Optional[str]:
    reason = str(ev.get("reason") or "").strip().lower()
    action = str(ev.get("action") or "").strip().lower()
    tier = str(ev.get("intent_tier") or "").strip().lower()
    if reason in _READ_BUDGET_REASONS:
        return "read-budget"
    if reason in ("heavy_intent_prompt", "heavy", "repo_planning"):
        return "heavy"
    if reason in ("everyday_intent_prompt", "everyday"):
        return "everyday"
    if action in ("nudge", "would_deny", "deny"):
        return "everyday" if tier == "everyday" else "heavy"
    if reason == "near_miss":
        return "near_miss"
    if action == "none" and reason in ("below_threshold", "unknown_width"):
        raw_score = ev.get("intent_score")
        try:
            score_val = (
                int(raw_score)
                if raw_score is not None and not isinstance(raw_score, bool)
                else 0
            )
        except (TypeError, ValueError):
            score_val = 0
        if score_val > 0 or ev.get("candidate") is True or ev.get("eligible") is True:
            return "near_miss"
    return None


def _extract_decision_role(ev: Dict[str, Any]) -> Optional[str]:
    for key in ("role", "role_label", "recommended_model", "model", "web_model"):
        val = str(ev.get(key) or "").strip()
        if val:
            return normalize_role_label(val)
    return None


def _summarize_decision_subset(v2_events: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Aggregate Schema v2 guard_decision & observation counts deduplicated by decision_id."""
    gd_by_id: Dict[str, Dict[str, Any]] = {}
    other_events: List[Tuple[str, str, Dict[str, Any]]] = []
    for ev in v2_events:
        ev_name = str(ev.get("event") or "").strip()
        if ev_name == "guard_decision":
            did = str(ev.get("decision_id") or "").strip()
            if did and did not in gd_by_id:
                gd_by_id[did] = ev
        elif ev_name in ("unknown_width", "prompt_nudge", "would_deny", "deny"):
            did = str(ev.get("decision_id") or "").strip()
            other_events.append((ev_name, did, ev))

    candidate_count = 0
    eligible_count = 0
    ineligible_count = 0
    ineligible_by_reason: Dict[str, int] = {}
    unknown_width_ids: Set[str] = set()
    nudge_ids: Set[str] = set()
    would_deny_ids: Set[str] = set()
    deny_ids: Set[str] = set()
    by_reason: Dict[str, int] = {r: 0 for r in _CANONICAL_REASONS}
    by_role: Dict[str, int] = {r: 0 for r in _CANONICAL_ROLES}
    bg_skip_reasons: Dict[str, int] = {}
    role_counted_dids: Set[str] = set()
    skip_counted_dids: Set[str] = set()

    for did, ev in gd_by_id.items():
        if ev.get("candidate") is True:
            candidate_count += 1
        elig = ev.get("eligible")
        if elig is True:
            eligible_count += 1
        elif elig is False:
            ineligible_count += 1
            reason = str(ev.get("reason") or "unspecified").strip() or "unspecified"
            ineligible_by_reason[reason] = ineligible_by_reason.get(reason, 0) + 1
        if ev.get("unknown_width") is True:
            unknown_width_ids.add(did)
        act = str(ev.get("action") or "").strip()
        if act == "nudge":
            nudge_ids.add(did)
        elif act == "would_deny":
            would_deny_ids.add(did)
        elif act == "deny":
            deny_ids.add(did)

        r_cat = _classify_trigger_reason(ev)
        if r_cat is not None:
            by_reason[r_cat] = by_reason.get(r_cat, 0) + 1
        if act in ("nudge", "would_deny", "deny"):
            role = _extract_decision_role(ev)
            if role:
                by_role[role] = by_role.get(role, 0) + 1
                role_counted_dids.add(did)
        skip_r = str(ev.get("bg_skip_reason") or "").strip()
        if skip_r:
            bg_skip_reasons[skip_r] = bg_skip_reasons.get(skip_r, 0) + 1
            skip_counted_dids.add(did)

    for ev_name, did, ev in other_events:
        obs_key = did if did else f"__eid:{ev.get('event_id')}"
        if ev_name == "unknown_width":
            unknown_width_ids.add(obs_key)
        elif ev_name == "prompt_nudge":
            nudge_ids.add(obs_key)
            if did not in skip_counted_dids:
                skip_r = str(ev.get("bg_skip_reason") or "").strip()
                if skip_r:
                    bg_skip_reasons[skip_r] = bg_skip_reasons.get(skip_r, 0) + 1
                    skip_counted_dids.add(obs_key)
            if did not in role_counted_dids:
                role = _extract_decision_role(ev)
                if role:
                    by_role[role] = by_role.get(role, 0) + 1
                    role_counted_dids.add(obs_key)
        elif ev_name == "would_deny":
            would_deny_ids.add(obs_key)
        elif ev_name == "deny":
            deny_ids.add(obs_key)

    return {
        "total_guard_decisions": len(gd_by_id),
        "candidate": candidate_count,
        "eligible": eligible_count,
        "ineligible": ineligible_count,
        "ineligible_by_reason": dict(sorted(ineligible_by_reason.items())),
        "unknown_width": len(unknown_width_ids),
        "nudge": len(nudge_ids),
        "would_deny": len(would_deny_ids),
        "deny": len(deny_ids),
        "by_reason": by_reason,
        "by_role": by_role,
        "bg_skip_reasons": dict(sorted(bg_skip_reasons.items())),
        "_role_counted_dids": sorted(role_counted_dids),
    }


def _compute_conversion(dec: Dict[str, Any]) -> Dict[str, Optional[float]]:
    eligible = int(dec.get("eligible") or 0)
    candidate = int(dec.get("candidate") or 0)
    return {
        "would_deny_rate": round(int(dec.get("would_deny") or 0) / eligible, 6) if eligible > 0 else None,
        "deny_rate": round(int(dec.get("deny") or 0) / eligible, 6) if eligible > 0 else None,
        "unknown_width_rate": round(int(dec.get("unknown_width") or 0) / candidate, 6) if candidate > 0 else None,
        "nudge_rate": round(int(dec.get("nudge") or 0) / eligible, 6) if eligible > 0 else None,
    }


def _summarize_bridge_episodes(
    v2_events: Sequence[Dict[str, Any]],
    now_utc: datetime,
    *,
    cross_version_events: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    started_ts_by_ep: Dict[Tuple[str, int], Optional[datetime]] = {}
    started_sess_by_ep: Dict[Tuple[str, int], str] = {}
    collected_eps: Set[Tuple[str, int]] = set()
    stop_collected_candidates: List[Tuple[Tuple[str, int], Optional[datetime], str]] = []

    def _parse_ep_key(ev: Dict[str, Any]) -> Optional[Tuple[str, int]]:
        raw_ep = ev.get("episode_id")
        if raw_ep is None or isinstance(raw_ep, bool):
            return None
        try:
            ep_id = int(raw_ep)
        except (TypeError, ValueError):
            return None
        ws_h = str(ev.get("workspace_hash") or "").strip()
        return (ws_h, ep_id)

    for ev in v2_events:
        ev_name = str(ev.get("event") or "").strip()
        if ev_name == "bridge_started":
            ep_key = _parse_ep_key(ev)
            if ep_key is None:
                continue
            ts = _parse_ts_utc(ev.get("ts") or ev.get("ts_utc"))
            prev = started_ts_by_ep.get(ep_key)
            if ep_key not in started_ts_by_ep or (ts is not None and (prev is None or ts < prev)):
                started_ts_by_ep[ep_key] = ts
                sess_h = str(ev.get("session_hash") or "").strip()
                if sess_h:
                    started_sess_by_ep[ep_key] = sess_h
        elif ev_name == "bridge_collected":
            ep_key = _parse_ep_key(ev)
            if ep_key is not None:
                collected_eps.add(ep_key)
        elif ev_name == "stop_audit":
            result = str(ev.get("result") or ev.get("status") or "").strip().lower()
            if result == "collected":
                ep_key = _parse_ep_key(ev)
                if ep_key is not None:
                    ev_ts = _parse_ts_utc(ev.get("ts") or ev.get("ts_utc"))
                    ev_sess = str(ev.get("session_hash") or "").strip()
                    stop_collected_candidates.append((ep_key, ev_ts, ev_sess))

    def _matches_started(ep_key: Tuple[str, int], ev_ts: Optional[datetime], ev_sess: str) -> bool:
        if ep_key not in started_ts_by_ep:
            return False
        st_sess = started_sess_by_ep.get(ep_key, "")
        if st_sess and ev_sess and st_sess != ev_sess:
            return False
        st_ts = started_ts_by_ep[ep_key]
        if st_ts is not None and ev_ts is not None and ev_ts < st_ts - timedelta(seconds=5):
            return False
        return True

    for ep_key, ev_ts, ev_sess in stop_collected_candidates:
        if _matches_started(ep_key, ev_ts, ev_sess):
            collected_eps.add(ep_key)

    if cross_version_events is not None and started_ts_by_ep:
        for ev in cross_version_events:
            ev_name = str(ev.get("event") or "").strip()
            if ev_name == "bridge_collected":
                pass
            elif ev_name == "stop_audit":
                if str(ev.get("result") or ev.get("status") or "").strip().lower() != "collected":
                    continue
            else:
                continue
            ep_key = _parse_ep_key(ev)
            if ep_key is None or ep_key in collected_eps:
                continue
            ev_ts = _parse_ts_utc(ev.get("ts") or ev.get("ts_utc"))
            ev_sess = str(ev.get("session_hash") or "").strip()
            if _matches_started(ep_key, ev_ts, ev_sess):
                collected_eps.add(ep_key)

    matured_eps: Set[Tuple[str, int]] = set()
    for ep_key, st_ts in started_ts_by_ep.items():
        if ep_key in collected_eps:
            matured_eps.add(ep_key)
        elif st_ts is not None and (now_utc - st_ts).total_seconds() >= BRIDGE_MATURE_SECONDS:
            matured_eps.add(ep_key)

    matured_count = len(matured_eps)
    collected_matured = len(matured_eps & collected_eps)
    return {
        "started_episodes": len(started_ts_by_ep),
        "matured_started_episodes": matured_count,
        "collected_episodes": len(collected_eps),
        "collection_rate": round(collected_matured / matured_count, 6) if matured_count > 0 else None,
    }


def _summarize_bridge_runs(
    v2_events: Sequence[Dict[str, Any]],
    decisions_all: Dict[str, Any],
) -> Dict[str, Any]:
    """Summarize correlated bridge_run lifecycle events and nudge -> bridge_run conversion."""
    triggered_dids: Set[str] = set()
    trigger_id_to_did: Dict[str, str] = {}
    ep_to_dids: Dict[Tuple[str, int], Set[str]] = {}
    for ev in v2_events:
        ev_name = str(ev.get("event") or "").strip()
        action = str(ev.get("action") or "").strip()
        is_nudge_ev = (
            (ev_name == "guard_decision" and action in ("nudge", "would_deny", "deny"))
            or ev_name == "prompt_nudge"
        )
        if not is_nudge_ev:
            continue
        did = str(ev.get("decision_id") or "").strip()
        nudge_key = did if did else f"__eid:{ev.get('event_id')}"
        triggered_dids.add(nudge_key)
        trig_id = str(ev.get("trigger_id") or "").strip()
        if trig_id:
            trigger_id_to_did[trig_id] = nudge_key
        raw_ep = ev.get("episode_id")
        if raw_ep is not None and not isinstance(raw_ep, bool):
            try:
                ep_key = (str(ev.get("workspace_hash") or "").strip(), int(raw_ep))
                ep_to_dids.setdefault(ep_key, set()).add(nudge_key)
            except (TypeError, ValueError):
                pass

    raw_runs: List[Dict[str, Any]] = []
    converted_nudge_keys: Set[str] = set()
    for ev in v2_events:
        ev_name = str(ev.get("event") or ev.get("event_type") or "").strip()
        if ev_name not in ("bridge_run", "bridge_started", "bridge_collected"):
            continue
        did = str(ev.get("decision_id") or ev.get("last_decision_id") or "").strip()
        trig_id = str(ev.get("trigger_id") or "").strip()
        if did and did in triggered_dids:
            converted_nudge_keys.add(did)
        elif trig_id and trig_id in trigger_id_to_did:
            converted_nudge_keys.add(trigger_id_to_did[trig_id])
        else:
            raw_ep = ev.get("episode_id")
            if raw_ep is not None and not isinstance(raw_ep, bool):
                try:
                    ep_key = (str(ev.get("workspace_hash") or "").strip(), int(raw_ep))
                    if ep_key in ep_to_dids:
                        converted_nudge_keys.update(ep_to_dids[ep_key])
                except (TypeError, ValueError):
                    pass
        if ev_name == "bridge_run":
            raw_runs.append(ev)

    # Deduplicate bridge_run lifecycle events belonging to one logical run
    # (e.g., start -> complete/partial/error sharing task_id, trigger_id, or decision_id).
    run_groups: Dict[str, Dict[str, Any]] = {}
    dec_only_start_keys: Dict[str, str] = {}
    for ev in raw_runs:
        trig_id = str(ev.get("trigger_id") or "").strip()
        task_id = str(ev.get("task_id") or "").strip()
        did = str(ev.get("decision_id") or ev.get("last_decision_id") or "").strip()
        eid = str(ev.get("event_id") or "").strip()
        status = str(ev.get("status") or "start").strip().lower() or "start"

        if trig_id:
            rkey = f"trig:{trig_id}"
        elif task_id:
            rkey = f"task:{task_id}"
        elif did:
            rkey = f"dec:{did}"
        else:
            rkey = f"ev:{eid}"

        if did and rkey.startswith(("task:", "trig:")) and did in dec_only_start_keys:
            old_key = dec_only_start_keys.pop(did)
            existing = run_groups.pop(old_key, None)
            if existing is not None and rkey not in run_groups:
                run_groups[rkey] = existing

        cur = run_groups.get(rkey)
        if cur is None:
            run_groups[rkey] = dict(ev)
            if did and rkey.startswith("dec:") and status in ("start", "queued"):
                dec_only_start_keys[did] = rkey
        else:
            cur_st = str(cur.get("status") or "start").strip().lower()
            cur_p = _BRIDGE_RUN_STATUS_PRIORITY.get(cur_st, 0)
            new_p = _BRIDGE_RUN_STATUS_PRIORITY.get(status, 0)
            if new_p >= cur_p:
                merged = dict(cur)
                merged.update({k: v for k, v in ev.items() if v not in (None, "")})
                run_groups[rkey] = merged
            else:
                for k in ("role", "model", "task_id", "channel", "trigger_id", "decision_id"):
                    if not cur.get(k) and ev.get(k):
                        cur[k] = ev[k]

    by_status: Dict[str, int] = {}
    runs_by_role: Dict[str, int] = {r: 0 for r in _CANONICAL_ROLES}
    role_counted_dids = set(decisions_all.get("_role_counted_dids") or [])
    combined_by_role: Dict[str, int] = dict(decisions_all.get("by_role") or {r: 0 for r in _CANONICAL_ROLES})

    for ev in run_groups.values():
        st = str(ev.get("status") or "start").strip().lower() or "start"
        by_status[st] = by_status.get(st, 0) + 1
        role = _extract_decision_role(ev)
        if role:
            runs_by_role[role] = runs_by_role.get(role, 0) + 1
            did = str(ev.get("decision_id") or ev.get("last_decision_id") or "").strip()
            if not did or did not in role_counted_dids:
                combined_by_role[role] = combined_by_role.get(role, 0) + 1
                if did:
                    role_counted_dids.add(did)

    nudges_total = len(triggered_dids)
    converted_nudges = min(nudges_total, len(converted_nudge_keys)) if nudges_total > 0 else 0
    conversion_rate_pct = round(100.0 * converted_nudges / nudges_total, 1) if nudges_total > 0 else 0.0

    return {
        "total_runs": len(run_groups),
        "by_status": dict(sorted(by_status.items())),
        "by_role": runs_by_role,
        "combined_by_role": combined_by_role,
        "nudges_total": nudges_total,
        "converted_nudges": converted_nudges,
        "conversion_rate_pct": conversion_rate_pct,
    }


def _summarize_stop_audits(v2_events: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    collected_ids: Set[str] = set()
    uncollected_ids: Set[str] = set()
    in_flight_ids: Set[str] = set()
    not_applicable_ids: Set[str] = set()
    for ev in v2_events:
        if str(ev.get("event") or "").strip() != "stop_audit":
            continue
        aid = str(ev.get("audit_id") or ev.get("event_id") or "").strip()
        if not aid:
            continue
        result = str(ev.get("result") or ev.get("status") or "").strip().lower()
        if result == "collected":
            collected_ids.add(aid)
        elif result == "pack_or_relay_uncollected":
            uncollected_ids.add(aid)
        elif result == "background_in_flight":
            in_flight_ids.add(aid)
        elif result == "not_applicable":
            not_applicable_ids.add(aid)

    applicable_ids = collected_ids | uncollected_ids
    applicable_count = len(applicable_ids)
    uncollected_count = len(uncollected_ids)
    in_flight_only_ids = in_flight_ids - applicable_ids
    return {
        "applicable_audits": applicable_count,
        "pack_or_relay_uncollected": uncollected_count,
        "background_in_flight_audits": len(in_flight_only_ids),
        "not_applicable_audits": len(not_applicable_ids),
        "uncollected_rate": round(uncollected_count / applicable_count, 6) if applicable_count > 0 else None,
    }


def _build_rate_readiness_check(
    *,
    sample_n: int,
    min_sample: int,
    rate: Optional[float],
    threshold: float,
    op: str,
) -> Dict[str, Any]:
    """Build a readiness rate check preserving passed=False when sample < min_sample."""
    rate_ok = rate is not None and ((rate >= threshold) if op == ">=" else (rate <= threshold))
    enough = int(sample_n) >= int(min_sample)
    passed = enough and rate_ok
    if passed:
        status = "PASS"
    elif not enough and (rate is None or rate_ok):
        status = "INSUFFICIENT_SAMPLE"
    else:
        status = "FAIL"
    return {
        "passed": passed,
        "status": status,
        "sample_count": int(sample_n),
        "min_sample": int(min_sample),
        "actual": rate,
        "required": f"{op} {threshold}",
    }


def _evaluate_guard_readiness(
    v2_events: Sequence[Dict[str, Any]],
    *,
    malformed_lines: int,
    window_incomplete_due_to_rotation: bool,
    now_utc: datetime,
) -> Dict[str, Any]:
    """Evaluate readiness on the latest compatible policy_version (never auto-enforces)."""
    version_latest_ts: Dict[str, str] = {}
    for ev in v2_events:
        pv = str(ev.get("policy_version") or "").strip()
        if not pv:
            continue
        ts_val = str(ev.get("ts") or ev.get("ts_utc") or ev.get("date_local") or "")
        if pv not in version_latest_ts or ts_val > version_latest_ts[pv]:
            version_latest_ts[pv] = ts_val

    active_pv: Optional[str] = None
    if version_latest_ts:
        active_pv = max(
            version_latest_ts.keys(),
            key=lambda pv: (_policy_version_sort_key(pv), version_latest_ts[pv]),
        )

    pv_events = (
        [ev for ev in v2_events if str(ev.get("policy_version") or "").strip() == active_pv]
        if active_pv is not None
        else []
    )

    pv_dates: Set[str] = set()
    for ev in pv_events:
        dt_utc = _parse_ts_utc(ev.get("ts") or ev.get("ts_utc"))
        d_str = _extract_event_date_str(ev, dt_utc)
        if d_str:
            pv_dates.add(d_str)

    if pv_dates:
        min_d = datetime.strptime(min(pv_dates), "%Y-%m-%d").date()
        max_d = datetime.strptime(max(pv_dates), "%Y-%m-%d").date()
        coverage_days = (max_d - min_d).days + 1
    else:
        coverage_days = 0
    active_days = len(pv_dates)

    pv_dec = _summarize_decision_subset(pv_events)
    pv_conv = _compute_conversion(pv_dec)
    pv_bridge = _summarize_bridge_episodes(
        pv_events,
        now_utc,
        cross_version_events=v2_events,
    )
    pv_stop = _summarize_stop_audits(pv_events)

    eligible_n = pv_dec["eligible"]
    would_deny_n = pv_dec["would_deny"]
    deny_n = int(pv_dec.get("deny", 0))
    effective_deny_n = would_deny_n + deny_n
    candidate_n = pv_dec["candidate"]
    uw_rate = pv_conv["unknown_width_rate"]
    matured_n = pv_bridge["matured_started_episodes"]
    coll_rate = pv_bridge["collection_rate"]
    app_audits = pv_stop["applicable_audits"]
    uncoll_rate = pv_stop["uncollected_rate"]

    checks: Dict[str, Dict[str, Any]] = {
        "coverage_days": {
            "passed": coverage_days >= READINESS_MIN_COVERAGE_DAYS,
            "actual": coverage_days,
            "required": f">= {READINESS_MIN_COVERAGE_DAYS}",
        },
        "rotation_window_complete": {
            "passed": not window_incomplete_due_to_rotation,
            "actual": not window_incomplete_due_to_rotation,
            "required": "True",
        },
        "active_days": {
            "passed": active_days >= READINESS_MIN_ACTIVE_DAYS,
            "actual": active_days,
            "required": f">= {READINESS_MIN_ACTIVE_DAYS}",
        },
        "eligible_decisions": {
            "passed": eligible_n >= READINESS_MIN_ELIGIBLE,
            "actual": eligible_n,
            "required": f">= {READINESS_MIN_ELIGIBLE}",
        },
        "would_deny_decisions": {
            "passed": effective_deny_n >= READINESS_MIN_WOULD_DENY,
            "actual": effective_deny_n,
            "required": f">= {READINESS_MIN_WOULD_DENY}",
        },
        "unknown_width_rate": {
            "passed": (
                candidate_n > 0
                and uw_rate is not None
                and uw_rate <= READINESS_MAX_UNKNOWN_WIDTH_RATE
            ),
            "actual": uw_rate,
            "required": f"<= {READINESS_MAX_UNKNOWN_WIDTH_RATE}",
        },
        "malformed_lines": {
            "passed": malformed_lines == 0,
            "actual": malformed_lines,
            "required": "== 0",
        },
        "matured_started_episodes": {
            "passed": matured_n >= READINESS_MIN_MATURED_EPISODES,
            "actual": matured_n,
            "required": f">= {READINESS_MIN_MATURED_EPISODES}",
        },
        "bridge_collection_rate": _build_rate_readiness_check(
            sample_n=matured_n,
            min_sample=READINESS_MIN_MATURED_EPISODES,
            rate=coll_rate,
            threshold=READINESS_MIN_COLLECTION_RATE,
            op=">=",
        ),
        "applicable_stop_audits": {
            "passed": app_audits >= READINESS_MIN_APPLICABLE_AUDITS,
            "actual": app_audits,
            "required": f">= {READINESS_MIN_APPLICABLE_AUDITS}",
        },
        "stop_audit_uncollected_rate": _build_rate_readiness_check(
            sample_n=app_audits,
            min_sample=READINESS_MIN_APPLICABLE_AUDITS,
            rate=uncoll_rate,
            threshold=READINESS_MAX_UNCOLLECTED_RATE,
            op="<=",
        ),
    }

    failed_checks = [k for k, v in checks.items() if not v["passed"]]
    all_passed = active_pv is not None and not failed_checks

    soft_nudges = sum(
        1
        for ev in pv_events
        if str(ev.get("event") or "") == "soft_nudge"
        or (
            str(ev.get("event") or "") == "guard_decision"
            and str(ev.get("action") or "") == "nudge"
        )
    )
    pragmatic_checks = {
        "active_days_gte_5": {"passed": active_days >= 5, "actual": active_days, "required": ">= 5"},
        "eligible_gte_20": {"passed": eligible_n >= 20, "actual": eligible_n, "required": ">= 20"},
        "signal_hits_gte_5": {
            "passed": (effective_deny_n + soft_nudges) >= 5,
            "actual": effective_deny_n + soft_nudges,
            "required": ">= 5",
        },
        "collected_episodes_gte_3": {
            "passed": pv_bridge["collected_episodes"] >= 3,
            "actual": pv_bridge["collected_episodes"],
            "required": ">= 3",
        },
        "unknown_width_lte_0_15": {
            "passed": (uw_rate is None) or (uw_rate <= 0.15),
            "actual": uw_rate,
            "required": "<= 0.15",
        },
        "malformed_lines_eq_0": {"passed": malformed_lines == 0, "actual": malformed_lines, "required": "== 0"},
    }
    pragmatic_failed = [k for k, v in pragmatic_checks.items() if not v["passed"]]
    advisory_readiness = {
        "shadow_to_advisory": "READY_FOR_ADVISORY",
        "advisory_to_enforce": (
            "READY_FOR_PRAGMATIC_ENFORCE" if not pragmatic_failed else "COLLECTING"
        ),
        "checks": pragmatic_checks,
        "failed_checks": pragmatic_failed,
    }

    return {
        "status": "READY_FOR_REVIEW" if all_passed else "INSUFFICIENT_DATA",
        "human_review_required": True,
        "auto_enforce_allowed": False,
        "policy_version": active_pv,
        "coverage_days": coverage_days,
        "active_days": active_days,
        "checks": checks,
        "failed_checks": failed_checks,
        "advisory_readiness": advisory_readiness,
    }


_FUNNEL_CACHE_FILENAME = ".guard_funnel_cache.v1.json"
_FUNNEL_ROWS_CACHE_FILENAME = ".guard_funnel_cache.v1.rows.json"
_FUNNEL_CACHE_VERSION = 1
_FUNNEL_SNAPSHOT_LIMIT = 16
_FUNNEL_SLIM_KEYS: Tuple[str, ...] = (
    "schema_version",
    "event_id",
    "event",
    "event_type",
    "ts",
    "ts_utc",
    "date_local",
    "synthetic",
    "workspace_hash",
    "session_hash",
    "episode_id",
    "decision_id",
    "last_decision_id",
    "trigger_id",
    "task_id",
    "audit_id",
    "candidate",
    "eligible",
    "unknown_width",
    "action",
    "reason",
    "intent_tier",
    "intent_score",
    "bg_skip_reason",
    "role",
    "role_label",
    "recommended_model",
    "model",
    "web_model",
    "channel",
    "status",
    "result",
    "policy_version",
    "mode",
)


def _can_write_funnel_cache(t_dir: Path) -> bool:
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    try:
        prod_dir = (
            Path.home() / ".local" / "share" / "agy-gemini-bridge" / "telemetry"
        ).resolve()
        resolved = t_dir.expanduser().resolve()
        return resolved != prod_dir and prod_dir not in resolved.parents
    except OSError:
        return False


def _read_json_dict_safe(path: Path) -> Optional[Dict[str, Any]]:
    try:
        if not path.is_file():
            return None
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None


def _collect_funnel_file_stamps(
    t_dir: Path, max_archives: int
) -> Tuple[List[Tuple[str, str, int, int, int]], Dict[int, bool]]:
    suffixes = [f".{k}" for k in range(max_archives, 0, -1)] + [""]
    archive_exists = {k: False for k in range(1, max_archives + 1)}
    stamps: List[Tuple[str, str, int, int, int]] = []
    for suffix in suffixes:
        fname = f"guard_funnel.jsonl{suffix}"
        fpath = t_dir / fname
        try:
            st = fpath.stat()
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        if suffix:
            archive_exists[int(suffix[1:])] = True
        mtime_ns = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000)))
        stamps.append((fname, suffix, int(st.st_ino), int(st.st_size), mtime_ns))
    return stamps, archive_exists


def _parse_funnel_bytes_range(
    fpath: Path,
    start_offset: int,
    *,
    is_active: bool,
) -> Tuple[List[Dict[str, Any]], int, bool, int, int, int]:
    rows: List[Dict[str, Any]] = []
    offset = start_offset
    partial_tail = False
    physical_complete = 0
    parsed_events = 0
    malformed_lines = 0
    slim_keys = _FUNNEL_SLIM_KEYS
    with open(fpath, "rb") as fh:
        if start_offset > 0:
            fh.seek(start_offset)
        for raw_bytes in fh:
            if not raw_bytes.strip():
                if raw_bytes.endswith(b"\n"):
                    offset += len(raw_bytes)
                continue
            raw_line = raw_bytes.decode("utf-8", errors="replace")
            try:
                item = json.loads(raw_line)
            except json.JSONDecodeError:
                if is_active and not raw_bytes.endswith(b"\n"):
                    partial_tail = True
                    break
                physical_complete += 1
                malformed_lines += 1
                offset += len(raw_bytes)
                continue
            if not isinstance(item, dict):
                physical_complete += 1
                malformed_lines += 1
                offset += len(raw_bytes)
                continue
            physical_complete += 1
            parsed_events += 1
            clean_item = _sanitize_obj(item) if _needs_line_sanitize(raw_line) else item
            rows.append({k: clean_item[k] for k in slim_keys if k in clean_item})
            offset += len(raw_bytes)
    return rows, offset, partial_tail, physical_complete, parsed_events, malformed_lines


def _build_file_partial_summary(rows: Sequence[Dict[str, Any]]) -> Dict[str, int]:
    gd = 0
    elig = 0
    nudge = 0
    would_deny = 0
    deny = 0
    for ev in rows:
        if ev.get("event") == "guard_decision":
            gd += 1
            if ev.get("eligible") is True:
                elig += 1
            act = ev.get("action")
            w = 1 + max(0, int(ev.get("suppressed_count") or 0))
            if act == "nudge":
                nudge += w
            elif act == "would_deny":
                would_deny += w
            elif act == "deny":
                deny += w
    return {
        "events": len(rows),
        "guard_decisions": gd,
        "eligible": elig,
        "nudges": nudge,
        "would_deny": would_deny,
        "deny": deny,
    }


def _next_episode_maturity_epoch(
    v2_events: Sequence[Dict[str, Any]], now_epoch: float
) -> Optional[float]:
    started: Dict[Tuple[str, int], Optional[float]] = {}
    collected: Set[Tuple[str, int]] = set()
    for ev in v2_events:
        ev_name = str(ev.get("event") or "").strip()
        if ev_name not in ("bridge_started", "bridge_collected", "stop_audit"):
            continue
        raw_ep = ev.get("episode_id")
        if raw_ep is None or isinstance(raw_ep, bool):
            continue
        try:
            ep_key = (str(ev.get("workspace_hash") or "").strip(), int(raw_ep))
        except (TypeError, ValueError):
            continue
        if ev_name == "bridge_collected":
            collected.add(ep_key)
        elif ev_name == "stop_audit":
            if str(ev.get("result") or ev.get("status") or "").strip().lower() == "collected":
                collected.add(ep_key)
        elif ev_name == "bridge_started":
            dt = _parse_ts_utc(ev.get("ts") or ev.get("ts_utc"))
            ts_ep = dt.timestamp() if dt is not None else None
            prev = started.get(ep_key)
            if ep_key not in started or (ts_ep is not None and (prev is None or ts_ep < prev)):
                started[ep_key] = ts_ep
    earliest: Optional[float] = None
    for ep_key, st_ep in started.items():
        if ep_key in collected or st_ep is None:
            continue
        mat_ep = st_ep + BRIDGE_MATURE_SECONDS
        if mat_ep > now_epoch and (earliest is None or mat_ep < earliest):
            earliest = mat_ep
    return earliest


def _read_guard_funnel_cached(
    t_dir: Path,
    stamps: Sequence[Tuple[str, str, int, int, int]],
    archive_exists: Dict[int, bool],
    max_archives: int,
    *,
    window_days: int,
    include_synthetic: bool,
    ws_filter: Optional[str],
) -> Tuple[List[Dict[str, Any]], Dict[str, Any], Dict[str, Any], bool]:
    rows_cache_path = t_dir / _FUNNEL_ROWS_CACHE_FILENAME
    rows_cache = _read_json_dict_safe(rows_cache_path) if stamps else None
    rows_files_raw = (
        rows_cache.get("files")
        if isinstance(rows_cache, dict)
        and rows_cache.get("version") == _FUNNEL_CACHE_VERSION
        and isinstance(rows_cache.get("files"), dict)
        else {}
    )
    by_identity: Dict[Tuple[int, int, int], Dict[str, Any]] = {}
    for entry in rows_files_raw.values():
        if (
            isinstance(entry, dict)
            and isinstance(entry.get("ino"), int)
            and isinstance(entry.get("size"), int)
            and isinstance(entry.get("mtime_ns"), int)
            and isinstance(entry.get("offset"), int)
            and isinstance(entry.get("rows"), list)
        ):
            ident = (entry["ino"], entry["size"], entry["mtime_ns"])
            by_identity[ident] = entry

    rows_dirty = False
    new_rows_files: Dict[str, Dict[str, Any]] = {}
    meta_files_summary: Dict[str, Dict[str, Any]] = {}

    def _get_bounds(
        fname: str,
        fpath: Path,
        ident: Tuple[int, int, int],
        *,
        incl_synth: bool,
    ) -> Tuple[Optional[str], Optional[str]]:
        key = "sample_bounds_all" if incl_synth else "sample_bounds_nonsynth"
        cand = new_rows_files.get(fname) or by_identity.get(ident)
        if isinstance(cand, dict):
            cached_b = cand.get(key)
            if isinstance(cached_b, list) and len(cached_b) == 2:
                return cached_b[0], cached_b[1]
        b0, b1 = _sample_funnel_file_date_bounds(fpath, include_synthetic=incl_synth)
        if isinstance(cand, dict):
            cand[key] = [b0, b1]
        return b0, b1

    hint_cutoff: Optional[str] = None
    if ws_filter is None and any(archive_exists.values()):
        for fname, suffix, ino, size, mtime_ns in stamps:
            if suffix == "":
                first_d, last_d = _get_bounds(
                    fname,
                    t_dir / fname,
                    (ino, size, mtime_ns),
                    incl_synth=include_synthetic,
                )
                hint_anchor_str = (
                    max(d for d in (first_d, last_d) if d)
                    if (first_d or last_d)
                    else None
                )
                if hint_anchor_str:
                    try:
                        hint_dt = datetime.strptime(hint_anchor_str, "%Y-%m-%d").date()
                        hint_cutoff = (
                            hint_dt - timedelta(days=window_days - 1)
                        ).strftime("%Y-%m-%d")
                    except ValueError:
                        hint_cutoff = None
                break

    skip_before_date: Optional[str] = None
    if hint_cutoff and _DATE_RE.match(hint_cutoff):
        try:
            c_dt = datetime.strptime(hint_cutoff, "%Y-%m-%d").date()
            skip_before_date = (c_dt - timedelta(days=1)).strftime("%Y-%m-%d")
        except ValueError:
            skip_before_date = None

    has_archive_gap = any(
        archive_exists[k] and not archive_exists[k - 1]
        for k in range(2, max_archives + 1)
    )

    seen_event_ids: Set[str] = set()
    deduped_events: List[Dict[str, Any]] = []
    files_read: List[str] = []
    skipped_older_archives: List[str] = []
    earliest_skipped_date: Optional[str] = None
    physical_lines = 0
    parsed_events = 0
    malformed_lines = 0
    duplicate_event_ids = 0
    partial_tail = False

    for fname, suffix, ino, size, mtime_ns in stamps:
        fpath = t_dir / fname
        is_active = suffix == ""
        ident = (ino, size, mtime_ns)

        if not is_active and skip_before_date is not None:
            first_d, last_d = _get_bounds(fname, fpath, ident, incl_synth=True)
            if (
                first_d is not None
                and last_d is not None
                and max(first_d, last_d) < skip_before_date
            ):
                skipped_older_archives.append(fname)
                cand_min = min(first_d, last_d)
                if earliest_skipped_date is None or cand_min < earliest_skipped_date:
                    earliest_skipped_date = cand_min
                cached_skip = by_identity.get(ident)
                if cached_skip is not None:
                    new_rows_files[fname] = cached_skip
                continue

        cached_exact = by_identity.get(ident)
        if cached_exact is not None:
            entry = cached_exact
        else:
            cached_name = rows_files_raw.get(fname)
            can_append = (
                isinstance(cached_name, dict)
                and cached_name.get("ino") == ino
                and isinstance(cached_name.get("offset"), int)
                and isinstance(cached_name.get("size"), int)
                and isinstance(cached_name.get("rows"), list)
                and size >= int(cached_name["offset"])
                and size >= int(cached_name["size"])
                and (
                    size > int(cached_name["size"])
                    or mtime_ns == int(cached_name.get("mtime_ns", -1))
                )
            )
            if can_append:
                start_offset = int(cached_name["offset"])
                (
                    delta_rows,
                    new_offset,
                    new_ptail,
                    delta_phys,
                    delta_parsed,
                    delta_malformed,
                ) = _parse_funnel_bytes_range(fpath, start_offset, is_active=is_active)
                file_rows = list(cached_name["rows"]) + delta_rows
                phys_complete = int(cached_name.get("physical_lines_complete", 0)) + delta_phys
                parsed_cnt = int(cached_name.get("parsed_events", 0)) + delta_parsed
                malformed_cnt = int(cached_name.get("malformed_lines", 0)) + delta_malformed
            else:
                # SAFETY: Inode changed, truncated, or modified in-place -> rebuild from offset 0.
                (
                    file_rows,
                    new_offset,
                    new_ptail,
                    phys_complete,
                    parsed_cnt,
                    malformed_cnt,
                ) = _parse_funnel_bytes_range(fpath, 0, is_active=is_active)

            b_all_0, b_all_1 = _sample_funnel_file_date_bounds(fpath, include_synthetic=True)
            entry = {
                "ino": ino,
                "size": size,
                "mtime_ns": mtime_ns,
                "offset": new_offset,
                "partial_tail": new_ptail,
                "physical_lines_complete": phys_complete,
                "parsed_events": parsed_cnt,
                "malformed_lines": malformed_cnt,
                "sample_bounds_all": [b_all_0, b_all_1],
                "rows": file_rows,
            }
            if is_active:
                b_ns_0, b_ns_1 = _sample_funnel_file_date_bounds(fpath, include_synthetic=False)
                entry["sample_bounds_nonsynth"] = [b_ns_0, b_ns_1]
            rows_dirty = True

        new_rows_files[fname] = entry
        file_ptail = bool(entry.get("partial_tail", False))
        file_phys = int(entry.get("physical_lines_complete", 0)) + (1 if file_ptail else 0)
        file_parsed = int(entry.get("parsed_events", 0))
        file_malformed = int(entry.get("malformed_lines", 0))
        bounds_all = entry.get("sample_bounds_all") or [None, None]
        meta_files_summary[fname] = {
            "ino": ino,
            "size": size,
            "mtime_ns": mtime_ns,
            "offset": int(entry.get("offset", 0)),
            "partial_tail": file_ptail,
            "physical_lines": file_phys,
            "parsed_events": file_parsed,
            "malformed_lines": file_malformed,
            "first_date": bounds_all[0],
            "last_date": bounds_all[1],
            "partial_summary": _build_file_partial_summary(entry["rows"]),
        }

        files_read.append(fname)
        physical_lines += file_phys
        parsed_events += file_parsed
        malformed_lines += file_malformed
        if file_ptail:
            partial_tail = True

        for ev in entry["rows"]:
            eid = str(ev.get("event_id") or "").strip()
            if eid:
                if eid in seen_event_ids:
                    duplicate_event_ids += 1
                    continue
                seen_event_ids.add(eid)
            deduped_events.append(ev)

    if set(new_rows_files.keys()) != set(rows_files_raw.keys()):
        rows_dirty = True

    read_meta = {
        "files_read": files_read,
        "skipped_older_archives": skipped_older_archives,
        "earliest_skipped_date": earliest_skipped_date,
        "physical_lines": physical_lines,
        "parsed_events": parsed_events,
        "malformed_lines": malformed_lines,
        "duplicate_event_ids": duplicate_event_ids,
        "partial_tail": partial_tail,
        "max_archives": max_archives,
        "has_archive_3": archive_exists.get(3, False),
        "has_oldest_archive": archive_exists[max_archives],
        "has_archive_gap": has_archive_gap,
    }
    return deduped_events, read_meta, {"files": new_rows_files, "meta_files": meta_files_summary}, rows_dirty


def summarize_guard_funnel(
    telemetry_dir: Path,
    *,
    days: int = 14,
    include_synthetic: bool = False,
    workspace_hash: Optional[str] = None,
) -> Dict[str, Any]:
    """Read, deduplicate, aggregate, and evaluate readiness for guard_funnel.jsonl (+ .1..5)."""
    t_dir = Path(telemetry_dir).expanduser().resolve()
    window_days = max(1, int(days))
    ws_filter = workspace_hash.strip() if isinstance(workspace_hash, str) and workspace_hash.strip() else None
    now_utc = _utc_now_dt()
    now_epoch = now_utc.timestamp()

    max_archives = _resolve_funnel_max_archives()
    stamps, archive_exists = _collect_funnel_file_stamps(t_dir, max_archives)
    stamp_list = [[fn, ino, sz, mt] for fn, _suf, ino, sz, mt in stamps]
    q_key = f"{window_days}|{1 if include_synthetic else 0}|{ws_filter or ''}"
    meta_cache_path = t_dir / _FUNNEL_CACHE_FILENAME
    meta_cache: Optional[Dict[str, Any]] = _read_json_dict_safe(meta_cache_path) if stamps else None

    if (
        stamps
        and isinstance(meta_cache, dict)
        and meta_cache.get("version") == _FUNNEL_CACHE_VERSION
        and meta_cache.get("max_archives") == max_archives
    ):
        snap = (meta_cache.get("snapshots") or {}).get(q_key)
        if (
            isinstance(snap, dict)
            and snap.get("file_stamps") == stamp_list
            and isinstance(snap.get("summary"), dict)
        ):
            next_mat = snap.get("next_maturity_epoch")
            mat_valid = next_mat is None or now_epoch < float(next_mat)
            today_valid = (not snap.get("uses_local_today")) or (
                snap.get("local_today") == _local_today_str()
            )
            if mat_valid and today_valid:
                return snap["summary"]

    deduped_events, read_meta, cache_bundle, rows_dirty = _read_guard_funnel_cached(
        t_dir,
        stamps,
        archive_exists,
        max_archives,
        window_days=window_days,
        include_synthetic=include_synthetic,
        ws_filter=ws_filter,
    )

    non_synth_events: List[Dict[str, Any]] = []
    synthetic_excluded = 0
    for ev in deduped_events:
        if ev.get("synthetic") is True and not include_synthetic:
            synthetic_excluded += 1
            continue
        non_synth_events.append(ev)

    file_dates: List[str] = []
    for ev in non_synth_events:
        raw_d = ev.get("date_local")
        if isinstance(raw_d, str) and len(raw_d) == 10 and _DATE_RE.match(raw_d):
            file_dates.append(raw_d)
        else:
            dt_utc = _parse_ts_utc(ev.get("ts") or ev.get("ts_utc"))
            d_str = _extract_event_date_str(ev, dt_utc)
            if d_str:
                file_dates.append(d_str)

    if ws_filter is not None:
        scoped_events = [
            ev for ev in non_synth_events
            if str(ev.get("workspace_hash") or "").strip() == ws_filter
        ]
    else:
        scoped_events = non_synth_events

    scoped_dates: List[str] = []
    scoped_ts_strs: List[str] = []
    parsed_scoped: List[Tuple[Dict[str, Any], Optional[datetime], str]] = []
    for ev in scoped_events:
        raw_d = ev.get("date_local")
        raw_ts_in = ev.get("ts") or ev.get("ts_utc")
        if (
            isinstance(raw_d, str)
            and len(raw_d) == 10
            and _DATE_RE.match(raw_d)
            and isinstance(raw_ts_in, str)
            and _UTC_Z_TS_RE.match(raw_ts_in)
        ):
            d_str = raw_d
            dt_utc = None
            raw_ts = raw_ts_in
        else:
            dt_utc = _parse_ts_utc(raw_ts_in)
            d_str = _extract_event_date_str(ev, dt_utc)
            raw_ts = (
                dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
                if dt_utc is not None
                else str(raw_ts_in or d_str or "").strip()
            )
        if d_str:
            scoped_dates.append(d_str)
        if raw_ts:
            scoped_ts_strs.append(raw_ts)
        parsed_scoped.append((ev, dt_utc, d_str))

    anchor_candidates = scoped_dates or file_dates
    anchor_date_str = max(anchor_candidates) if anchor_candidates else _local_today_str()
    try:
        anchor_dt = datetime.strptime(anchor_date_str, "%Y-%m-%d").date()
    except ValueError:
        anchor_dt = datetime.strptime(_local_today_str(), "%Y-%m-%d").date()
        anchor_date_str = anchor_dt.strftime("%Y-%m-%d")
    cutoff_date_str = (anchor_dt - timedelta(days=window_days - 1)).strftime("%Y-%m-%d")

    earliest_dates = list(file_dates)
    if read_meta.get("earliest_skipped_date"):
        earliest_dates.append(str(read_meta["earliest_skipped_date"]))
    file_earliest_date = min(earliest_dates) if earliest_dates else None
    window_incomplete_due_to_rotation = bool(read_meta["has_archive_gap"]) or (
        bool(read_meta["has_oldest_archive"])
        and (file_earliest_date is None or file_earliest_date > cutoff_date_str)
    )

    window_events: List[Dict[str, Any]] = []
    for ev, _dt_utc, d_str in parsed_scoped:
        if not d_str or d_str >= cutoff_date_str:
            window_events.append(ev)

    legacy_events = 0
    v2_events: List[Dict[str, Any]] = []
    for ev in window_events:
        if _is_legacy_guard_event(ev):
            legacy_events += 1
        else:
            v2_events.append(ev)

    decisions_all = _summarize_decision_subset(v2_events)
    bridge_runs_summary = _summarize_bridge_runs(v2_events, decisions_all)
    decisions_all.pop("_role_counted_dids", None)

    by_mode_buckets: Dict[str, List[Dict[str, Any]]] = {}
    by_pv_buckets: Dict[str, List[Dict[str, Any]]] = {}
    for ev in v2_events:
        mode_k = str(ev.get("mode") or "unknown").strip() or "unknown"
        pv_k = str(ev.get("policy_version") or "unknown").strip() or "unknown"
        by_mode_buckets.setdefault(mode_k, []).append(ev)
        by_pv_buckets.setdefault(pv_k, []).append(ev)

    decisions_by_mode: Dict[str, Dict[str, Any]] = {}
    for m, evs in sorted(by_mode_buckets.items()):
        sub = _summarize_decision_subset(evs)
        sub.pop("_role_counted_dids", None)
        decisions_by_mode[m] = sub
    decisions_by_pv: Dict[str, Dict[str, Any]] = {}
    for pv, evs in sorted(by_pv_buckets.items()):
        sub = _summarize_decision_subset(evs)
        sub.pop("_role_counted_dids", None)
        decisions_by_pv[pv] = sub

    coverage_start = min(scoped_ts_strs) if scoped_ts_strs else None
    coverage_end = max(scoped_ts_strs) if scoped_ts_strs else None
    conversion_dict = _compute_conversion(decisions_all)
    conversion_dict["conversion_rate_pct"] = bridge_runs_summary["conversion_rate_pct"]

    result: Dict[str, Any] = {
        "schema_version": 2,
        "window_days": window_days,
        "cutoff_date": cutoff_date_str,
        "anchor_date": anchor_date_str,
        "workspace_hash": ws_filter,
        "include_synthetic": bool(include_synthetic),
        "synthetic_included": bool(include_synthetic),
        "ingestion": {
            "files_read": read_meta["files_read"],
            "physical_lines": read_meta["physical_lines"],
            "parsed_events": read_meta["parsed_events"],
            "malformed_lines": read_meta["malformed_lines"],
            "legacy_events": legacy_events,
            "synthetic_excluded": synthetic_excluded,
            "synthetic_included": bool(include_synthetic),
            "duplicate_event_ids": read_meta["duplicate_event_ids"],
            "unique_events": len(window_events),
            "partial_tail": read_meta["partial_tail"],
            "coverage_start": coverage_start,
            "coverage_end": coverage_end,
            "window_incomplete_due_to_rotation": window_incomplete_due_to_rotation,
        },
        "observations": _summarize_observations(window_events),
        "decisions": {
            **decisions_all,
            "by_mode": decisions_by_mode,
            "by_policy_version": decisions_by_pv,
        },
        "conversion": conversion_dict,
        "by_reason": dict(decisions_all["by_reason"]),
        "by_role": dict(bridge_runs_summary["combined_by_role"]),
        "bg_skip_reasons": dict(decisions_all["bg_skip_reasons"]),
        "conversion_rate_pct": bridge_runs_summary["conversion_rate_pct"],
        "bridge_runs": {
            "total_runs": bridge_runs_summary["total_runs"],
            "by_status": bridge_runs_summary["by_status"],
            "by_role": bridge_runs_summary["by_role"],
            "nudges_total": bridge_runs_summary["nudges_total"],
            "converted_nudges": bridge_runs_summary["converted_nudges"],
            "conversion_rate_pct": bridge_runs_summary["conversion_rate_pct"],
        },
        "bridge": _summarize_bridge_episodes(v2_events, now_utc),
        "stop_audit": _summarize_stop_audits(v2_events),
        "readiness": _evaluate_guard_readiness(
            v2_events,
            malformed_lines=read_meta["malformed_lines"],
            window_incomplete_due_to_rotation=window_incomplete_due_to_rotation,
            now_utc=now_utc,
        ),
    }
    sanitized_result = _sanitize_obj(result)

    if stamps and _can_write_funnel_cache(t_dir):
        try:
            if rows_dirty or not (t_dir / _FUNNEL_ROWS_CACHE_FILENAME).is_file():
                _atomic_write_text(
                    t_dir / _FUNNEL_ROWS_CACHE_FILENAME,
                    json.dumps(
                        {
                            "version": _FUNNEL_CACHE_VERSION,
                            "files": cache_bundle["files"],
                        },
                        separators=(",", ":"),
                        ensure_ascii=False,
                    ),
                )
            existing_snaps = (
                dict(meta_cache.get("snapshots") or {})
                if isinstance(meta_cache, dict)
                and meta_cache.get("version") == _FUNNEL_CACHE_VERSION
                and meta_cache.get("max_archives") == max_archives
                and isinstance(meta_cache.get("snapshots"), dict)
                else {}
            )
            existing_snaps[q_key] = {
                "file_stamps": stamp_list,
                "next_maturity_epoch": _next_episode_maturity_epoch(v2_events, now_epoch),
                "uses_local_today": not bool(scoped_dates or file_dates),
                "local_today": _local_today_str(),
                "summary": sanitized_result,
            }
            while len(existing_snaps) > _FUNNEL_SNAPSHOT_LIMIT:
                oldest_key = next(iter(existing_snaps))
                if oldest_key != q_key:
                    existing_snaps.pop(oldest_key, None)
                else:
                    break
            _atomic_write_json(
                meta_cache_path,
                {
                    "version": _FUNNEL_CACHE_VERSION,
                    "max_archives": max_archives,
                    "files": cache_bundle["meta_files"],
                    "snapshots": existing_snaps,
                },
            )
        except OSError:
            return sanitized_result

    return sanitized_result


def compute_usage_report(
    telemetry_dir: Path,
    *,
    days: int = 14,
    include_synthetic: bool = False,
    include_uncollected: bool = False,
    workspace_hash: Optional[str] = None,
) -> Dict[str, Any]:
    """Compute unified trigger-observability and offload usage summary from telemetry_dir or bridge_root."""
    candidate = Path(telemetry_dir).expanduser().resolve()
    if (
        not (candidate / "guard_funnel.jsonl").is_file()
        and not (candidate / "offload_events.jsonl").is_file()
        and (candidate / "telemetry").is_dir()
    ):
        t_dir = (candidate / "telemetry").resolve()
    else:
        t_dir = candidate

    window_days = max(1, int(days))
    guard_funnel = summarize_guard_funnel(
        t_dir,
        days=window_days,
        include_synthetic=include_synthetic,
        workspace_hash=workspace_hash,
    )

    events_path = t_dir / "offload_events.jsonl"
    raw_events = _read_events(events_path)
    synthetic_excluded = sum(1 for e in raw_events if e.get("synthetic") is True) if not include_synthetic else 0
    filtered_events = (
        list(raw_events)
        if include_synthetic
        else [e for e in raw_events if not e.get("synthetic")]
    )
    observed_dates = [str(e.get("date_local") or "") for e in filtered_events if e.get("date_local")]
    anchor_str = max(observed_dates) if observed_dates else _local_today_str()
    try:
        anchor_dt = datetime.strptime(anchor_str, "%Y-%m-%d").date()
    except ValueError:
        anchor_dt = datetime.strptime(_local_today_str(), "%Y-%m-%d").date()
    cutoff_str = (anchor_dt - timedelta(days=window_days - 1)).strftime("%Y-%m-%d")
    window_events = [
        e for e in filtered_events
        if not e.get("date_local") or str(e["date_local"]) >= cutoff_str
    ]
    realized_tasks, pending_pack_only = _deduplicate_task_events(
        window_events,
        include_uncollected=include_uncollected,
    )
    offload_totals = _aggregate_task_bucket(realized_tasks)
    offload_summary: Dict[str, Any] = {
        "raw_event_count": len(window_events),
        "excluded_synthetic_events": synthetic_excluded,
        "include_synthetic": bool(include_synthetic),
        "unique_completed_tasks": offload_totals["tasks"],
        "pending_pack_tasks": pending_pack_only,
        **offload_totals,
        "by_channel": _group_tasks_by(realized_tasks, "channel"),
        "by_task_type": _group_tasks_by(realized_tasks, "task_type"),
        "by_web_model": _group_tasks_by(realized_tasks, "web_model"),
        "by_date": _group_tasks_by(realized_tasks, "date_local", sort_by_key=True),
    }

    by_role = dict(guard_funnel.get("by_role") or {r: 0 for r in _CANONICAL_ROLES})
    if sum(by_role.values()) == 0:
        for model_name, stats in offload_summary["by_web_model"].items():
            if model_name and model_name != "unspecified":
                norm_r = normalize_role_label(model_name)
                by_role[norm_r] = by_role.get(norm_r, 0) + int(stats.get("tasks") or 0)

    return _sanitize_obj({
        "schema_version": ANALYTICS_VERSION,
        "window_days": window_days,
        "cutoff_date": cutoff_str,
        "anchor_date": anchor_str,
        "include_synthetic": bool(include_synthetic),
        "by_reason": dict(guard_funnel["by_reason"]),
        "by_role": by_role,
        "bg_skip_reasons": dict(guard_funnel["bg_skip_reasons"]),
        "conversion_rate_pct": guard_funnel["conversion_rate_pct"],
        "bridge_runs": dict(guard_funnel["bridge_runs"]),
        "guard_funnel": guard_funnel,
        "offload_summary": offload_summary,
    })


def _parse_iso_epoch_analytics(val: Optional[str]) -> Optional[float]:
    if not val:
        return None
    s = str(val).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return dt.timestamp()


from _bridge_util import classify_task_scenario as _classify_analytics_scenario


def build_analytics_report(
    telemetry_dir: Path,
    *,
    days: int = 14,
    since_iso: Optional[str] = None,
    until_iso: Optional[str] = None,
    complete_days_only: bool = False,
    include_synthetic: bool = False,
    include_uncollected: bool = False,
    usage_json_path: Optional[Path] = None,
    usage_by_day_md_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Build Before/After AGY + offload attribution report dictionary."""
    t_dir = Path(telemetry_dir).expanduser().resolve()
    baseline_path = t_dir / "baseline_before_bridge.json"
    events_path = t_dir / "offload_events.jsonl"

    json_p, md_p = _resolve_usage_paths(usage_json_path, usage_by_day_md_path)

    # Load frozen baseline if present, otherwise read usage stats in memory (read-only)
    baseline: Dict[str, Any] = {}
    baseline_frozen = False
    if baseline_path.is_file():
        with open(baseline_path, "r", encoding="utf-8") as fh:
            loaded = json.load(fh)
            if isinstance(loaded, dict):
                baseline = _sanitize_obj(loaded)
                baseline_frozen = True
    if not baseline:
        usage_data: Dict[str, Any] = {}
        if json_p.is_file():
            with open(json_p, "r", encoding="utf-8") as fh:
                loaded_u = json.load(fh)
                if isinstance(loaded_u, dict):
                    usage_data = loaded_u
        gen_at, b_date, summary, models_summary = _extract_usage_summary(usage_data)
        daily_from_md = parse_usage_by_day_markdown(md_p)
        if not gen_at and daily_from_md:
            b_date = daily_from_md[-1]["date"]
        if summary["steps"] == 0 and daily_from_md:
            agg = _aggregate_daily_rows(daily_from_md)
            summary.update(
                {
                    "steps": agg["total_steps"],
                    "avg_input_per_step": int(round(agg["avg_input_per_step"] or 0)),
                    "total_input_tokens": agg["total_input_tokens"],
                    "uncached_input_tokens": agg["total_uncached_input_tokens"],
                    "cache_read_tokens": agg["total_cache_read_tokens"],
                    "output_tokens": agg["total_output_tokens"],
                    "cache_hit_rate_pct": agg["cache_hit_rate_pct"] or 0.0,
                    "est_cost_usd": round(agg["total_cost_usd"], 4),
                    "cold_zero_steps": agg["total_cold_zero_steps"],
                    "mid_zero_steps": agg["total_mid_zero_steps"],
                    "mid_zero_rate_pct": agg["mid_zero_rate_pct"] or 0.0,
                }
            )
        baseline = _sanitize_obj(
            {
                "schema_version": ANALYTICS_VERSION,
                "frozen_at_utc": None,
                "baseline_date": b_date,
                "generated_at": gen_at,
                "timezone": str(usage_data.get("timezone") or "UTC+08:00"),
                "days_filter": int(usage_data.get("days_filter") or len(daily_from_md) or 14),
                "summary": summary,
                "models_summary": models_summary,
                "daily_totals": daily_from_md,
                "daily_count": len(daily_from_md),
            }
        )

    baseline_date = str(baseline.get("baseline_date") or _local_today_str())

    # Merge baseline daily totals with live usage_stats_by_day_latest.md.
    # When baseline_frozen is True, rows with date <= baseline_date remain immutable.
    daily_map: Dict[str, Dict[str, Any]] = {}
    for row in baseline.get("daily_totals") or []:
        if isinstance(row, dict) and row.get("date"):
            daily_map[str(row["date"])] = row
    live_daily = parse_usage_by_day_markdown(md_p)
    for row in live_daily:
        row_date = str(row["date"])
        if baseline_frozen and row_date <= baseline_date:
            continue
        daily_map[row_date] = row

    all_daily_rows = [daily_map[d] for d in sorted(daily_map.keys())]

    # Read and filter offload events
    raw_events = _read_events(events_path)
    synthetic_count = sum(1 for e in raw_events if e.get("synthetic") is True)
    filtered_events = (
        list(raw_events)
        if include_synthetic
        else [e for e in raw_events if not e.get("synthetic")]
    )

    # Determine window cutoff anchored on latest observed date
    observed_dates = [r["date"] for r in all_daily_rows] + [
        str(e.get("date_local") or "") for e in filtered_events if e.get("date_local")
    ]
    anchor_date_str = max(observed_dates) if observed_dates else _local_today_str()
    try:
        anchor_dt = datetime.strptime(anchor_date_str, "%Y-%m-%d").date()
    except ValueError:
        anchor_dt = datetime.strptime(_local_today_str(), "%Y-%m-%d").date()

    window_days = max(1, int(days))
    cutoff_date_str = (anchor_dt - timedelta(days=window_days - 1)).strftime("%Y-%m-%d")
    since_ts = _parse_iso_epoch_analytics(since_iso)
    until_ts = _parse_iso_epoch_analytics(until_iso)
    today_local_str = _local_today_str()

    window_daily_rows = [r for r in all_daily_rows if str(r["date"]) >= cutoff_date_str]
    incomplete_days_excluded: List[str] = []
    if complete_days_only:
        filtered_daily: List[Dict[str, Any]] = []
        for r in window_daily_rows:
            d = str(r.get("date") or "")
            if d == today_local_str:
                incomplete_days_excluded.append(d)
            else:
                filtered_daily.append(r)
        window_daily_rows = filtered_daily

    if since_ts is not None or until_ts is not None:
        window_events = []
        for e in filtered_events:
            ep = _parse_iso_epoch_analytics(str(e.get("ts_utc") or e.get("ts") or ""))
            if ep is None:
                continue
            if since_ts is not None and ep < since_ts:
                continue
            if until_ts is not None and ep >= until_ts:
                continue
            window_events.append(e)
    else:
        window_events = [
            e for e in filtered_events
            if not e.get("date_local") or str(e["date_local"]) >= cutoff_date_str
        ]

    realized_tasks, pending_pack_only = _deduplicate_task_events(
        window_events,
        include_uncollected=include_uncollected,
    )
    for t in realized_tasks:
        t["scenario"] = _classify_analytics_scenario(t)
    offload_totals = _aggregate_task_bucket(realized_tasks)
    large_file_tasks = [t for t in realized_tasks if t.get("scenario") == "large_file_or_diff"]
    large_file_direct_saved = sum(int(t.get("direct_tokens_saved_est") or 0) for t in large_file_tasks)
    offload_summary: Dict[str, Any] = {
        "raw_event_count": len(window_events),
        "excluded_synthetic_events": 0 if include_synthetic else synthetic_count,
        "include_synthetic": bool(include_synthetic),
        "unique_completed_tasks": offload_totals["tasks"],
        "pending_pack_tasks": pending_pack_only,
        "large_file_direct_saved_est": large_file_direct_saved,
        **offload_totals,
        "by_scenario": _group_tasks_by(realized_tasks, "scenario"),
        "by_channel": _group_tasks_by(realized_tasks, "channel"),
        "by_task_type": _group_tasks_by(realized_tasks, "task_type"),
        "by_web_model": _group_tasks_by(realized_tasks, "web_model"),
        "by_date": _group_tasks_by(realized_tasks, "date_local", sort_by_key=True),
    }

    pre_bridge_rows = [r for r in window_daily_rows if str(r["date"]) <= baseline_date]
    post_bridge_rows = [r for r in window_daily_rows if str(r["date"]) > baseline_date]
    # Also retain window-scoped daily series for chart rendering
    pre_agg = _aggregate_daily_rows(pre_bridge_rows)
    post_agg = _aggregate_daily_rows(post_bridge_rows)

    post_days_count = post_agg["days_count"]
    if post_days_count == 0:
        comparison_status = "baseline_only"
        sample_sufficient = False
        honest_banner = (
            f"BASELINE ONLY (0 post-bridge days after {baseline_date}; >=3 days required for before/after claims). "
            "No post-bridge daily averages or deltas are fabricated."
        )
    elif post_days_count < 3:
        comparison_status = "early_post_bridge"
        sample_sufficient = False
        honest_banner = (
            f"EARLY SAMPLE ({post_days_count} post-bridge day(s) after {baseline_date}; <3 days minimum). "
            "Treat post-bridge daily deltas as preliminary."
        )
    else:
        comparison_status = "comparable"
        sample_sufficient = True
        honest_banner = (
            f"COMPARABLE WINDOW ({pre_agg['days_count']} pre-bridge days vs {post_days_count} post-bridge days after {baseline_date})."
        )

    deltas: Dict[str, Optional[float]] = {
        "avg_input_per_step_delta": _abs_delta(
            post_agg["avg_input_per_step"], pre_agg["avg_input_per_step"], 1
        ),
        "avg_input_per_step_pct_change": _pct_delta(
            post_agg["avg_input_per_step"], pre_agg["avg_input_per_step"]
        ),
        "new_tokens_per_1k_steps_delta": _abs_delta(
            post_agg["new_tokens_per_1k_steps"], pre_agg["new_tokens_per_1k_steps"], 1
        ),
        "new_tokens_per_1k_steps_pct_change": _pct_delta(
            post_agg["new_tokens_per_1k_steps"], pre_agg["new_tokens_per_1k_steps"]
        ),
        "avg_daily_cost_delta_usd": _abs_delta(
            post_agg["avg_daily_cost_usd"], pre_agg["avg_daily_cost_usd"], 2
        ),
        "avg_daily_cost_pct_change": _pct_delta(
            post_agg["avg_daily_cost_usd"], pre_agg["avg_daily_cost_usd"]
        ),
        "cache_hit_rate_delta_pct_pts": _abs_delta(
            post_agg["cache_hit_rate_pct"], pre_agg["cache_hit_rate_pct"], 2
        ),
        "mid_zero_rate_delta_pct_pts": _abs_delta(
            post_agg["mid_zero_rate_pct"], pre_agg["mid_zero_rate_pct"], 2
        ),
    }

    guard_funnel = summarize_guard_funnel(
        t_dir,
        days=window_days,
        include_synthetic=include_synthetic,
    )

    report: Dict[str, Any] = {
        "schema_version": ANALYTICS_VERSION,
        "generated_at_utc": _utc_now_iso(),
        "window_days": window_days,
        "since_iso": since_iso,
        "until_iso": until_iso,
        "complete_days_only": bool(complete_days_only),
        "incomplete_days_excluded": incomplete_days_excluded,
        "cutoff_date": cutoff_date_str,
        "anchor_date": anchor_date_str,
        "baseline_frozen": baseline_frozen,
        "baseline_date": baseline_date,
        "baseline_summary": baseline.get("summary") or {},
        "comparison_status": comparison_status,
        "sample_sufficient": sample_sufficient,
        "honest_status_banner": honest_banner,
        "before_after": {
            "pre_bridge_days": pre_bridge_rows,
            "post_bridge_days": post_bridge_rows,
            "pre_bridge_summary": pre_agg,
            "post_bridge_summary": post_agg,
            "deltas": deltas,
            "window_daily_series": [
                {
                    **row,
                    "phase": "post" if str(row["date"]) > baseline_date else "pre",
                }
                for row in window_daily_rows
            ],
        },
        "offload_summary": offload_summary,
        "guard_funnel": guard_funnel,
        "trigger_observability": {
            "by_reason": dict(guard_funnel.get("by_reason") or {}),
            "by_role": dict(guard_funnel.get("by_role") or {}),
            "bg_skip_reasons": dict(guard_funnel.get("bg_skip_reasons") or {}),
            "conversion_rate_pct": guard_funnel.get("conversion_rate_pct", 0.0),
            "bridge_runs": dict(guard_funnel.get("bridge_runs") or {}),
        },
        "methodology": {
            "token_estimator": "CJK chars ~1.5 tokens/char; non-CJK ~1 token per 3.6 chars (min 1 if non-empty).",
            "primary_metric": "Pure Tokens: AGY new tokens per 1,000 steps ((Uncached + Output) / 1k steps) + Bridge diverted in/out tokens.",
            "pricing_rates_per_1m_usd": load_pricing_rates(),
            "synthetic_exclusion": "synthetic=True events are excluded by default.",
            "deduplication": "Multi-stage lifecycle events (pack/relay/submit/collect) are consolidated per task_id with paired bytes/tokens.",
        },
    }
    return _sanitize_obj(report)




def _fmt_tokens_compact(val: Optional[float]) -> str:
    if val is None:
        return "N/A"
    v = float(val)
    if abs(v) >= 1_000_000_000:
        return f"{v / 1_000_000_000:.2f}B"
    if abs(v) >= 1_000_000:
        return f"{v / 1_000_000:.2f}M"
    if abs(v) >= 1_000:
        return f"{v / 1_000:.1f}K"
    return f"{int(round(v))}"


def _fmt_usd(val: Optional[float], digits: int = 2) -> str:
    if val is None:
        return "N/A"
    return f"${float(val):,.{digits}f}"


def _fmt_pct(val: Optional[float]) -> str:
    if val is None:
        return "N/A"
    return f"{float(val):.2f}%"


def _fmt_signed_pct(val: Optional[float]) -> str:
    if val is None:
        return "N/A"
    return f"{float(val):+.2f}%"


def _fmt_signed_pp(val: Optional[float]) -> str:
    if val is None:
        return "N/A"
    return f"{float(val):+.2f}pp"


def _fmt_rate_pct(val: Optional[float]) -> str:
    if val is None:
        return "N/A"
    return f"{float(val) * 100.0:.2f}%"


def _html_esc(val: Any) -> str:
    if val is None:
        return "N/A"
    return html.escape(str(val), quote=True)


def render_markdown(report: Dict[str, Any], *, show_cost: bool = False) -> str:
    """Render an anonymized, emoji-free Markdown analytics report (pure-Tokens default)."""
    r = _sanitize_obj(report)
    b_sum = r.get("baseline_summary") or {}
    ba = r.get("before_after") or {}
    pre = ba.get("pre_bridge_summary") or {}
    post = ba.get("post_bridge_summary") or {}
    deltas = ba.get("deltas") or {}
    off = r.get("offload_summary") or {}

    lines: List[str] = [
        f"# AGY <-> Gemini Bridge Token-Saving & Telemetry Report (v{r.get('schema_version', ANALYTICS_VERSION)})",
        "",
        f"- **Generated (UTC)**: `{r.get('generated_at_utc', '')}`",
        f"- **Baseline Freeze Date**: `{r.get('baseline_date', '')}` (frozen={r.get('baseline_frozen', False)})",
        f"- **Analysis Window**: `{r.get('cutoff_date', '')}` to `{r.get('anchor_date', '')}` ({r.get('window_days', 14)} days)",
        f"- **Status**: `{r.get('comparison_status', 'baseline_only')}` -- {r.get('honest_status_banner', '')}",
        "",
        "## 1. Frozen Pre-Bridge AGY Baseline",
        "",
        "| Metric | Value |",
        "| :--- | ---: |",
        f"| Total AGY Steps | {_fmt_int(b_sum.get('steps'))} |",
        f"| Avg Input Tokens / Step | {_fmt_tokens_compact(b_sum.get('avg_input_per_step'))} ({_fmt_int(b_sum.get('avg_input_per_step'))}) |",
        f"| Total Input Tokens | {_fmt_tokens_compact(b_sum.get('total_input_tokens'))} |",
        f"| Uncached Input Tokens | {_fmt_tokens_compact(b_sum.get('uncached_input_tokens'))} |",
        f"| Cache Read Tokens | {_fmt_tokens_compact(b_sum.get('cache_read_tokens'))} |",
        f"| Output Tokens | {_fmt_tokens_compact(b_sum.get('output_tokens'))} |",
        f"| Prompt Cache Hit Rate | {_fmt_pct(b_sum.get('cache_hit_rate_pct'))} |",
    ]
    if show_cost:
        lines.extend([
            f"| API Equiv Cost (Baseline Window) | {_fmt_usd(b_sum.get('est_cost_usd'))} |",
            f"| Cache-Drop Waste (API Equiv) | {_fmt_usd(b_sum.get('cache_drop_waste_usd'))} |",
        ])

    lines.extend([
        "",
        "## 2. Before vs After AGY Comparison (Pure Tokens)",
        "",
        "| Metric | Pre-Bridge (`<= baseline_date`) | Post-Bridge (`> baseline_date`) | Delta |",
        "| :--- | ---: | ---: | ---: |",
        f"| Measured Days | {_fmt_int(pre.get('days_count'))} | {_fmt_int(post.get('days_count'))} | -- |",
        f"| Total Steps | {_fmt_int(pre.get('total_steps'))} | {_fmt_int(post.get('total_steps'))} | -- |",
        f"| Avg Input / Step | {_fmt_tokens_compact(pre.get('avg_input_per_step'))} | {_fmt_tokens_compact(post.get('avg_input_per_step'))} | {_fmt_signed_pct(deltas.get('avg_input_per_step_pct_change'))} |",
        f"| New Tokens / 1K Steps `(U+O)` | {_fmt_tokens_compact(pre.get('new_tokens_per_1k_steps'))} | {_fmt_tokens_compact(post.get('new_tokens_per_1k_steps'))} | {_fmt_signed_pct(deltas.get('new_tokens_per_1k_steps_pct_change'))} |",
    ])
    if show_cost:
        lines.append(
            f"| Avg Daily API-Equiv Cost | {_fmt_usd(pre.get('avg_daily_cost_usd'))} | {_fmt_usd(post.get('avg_daily_cost_usd'))} | {_fmt_signed_pct(deltas.get('avg_daily_cost_pct_change'))} |"
        )
    lines.extend([
        f"| Cache Hit Rate | {_fmt_pct(pre.get('cache_hit_rate_pct'))} | {_fmt_pct(post.get('cache_hit_rate_pct'))} | {_fmt_signed_pp(deltas.get('cache_hit_rate_delta_pct_pts'))} |",
        f"| Mid-Session Cache-Drop Rate | {_fmt_pct(pre.get('mid_zero_rate_pct'))} | {_fmt_pct(post.get('mid_zero_rate_pct'))} | {_fmt_signed_pp(deltas.get('mid_zero_rate_delta_pct_pts'))} |",
        "",
        "## 3. Offloaded Task Attribution (Non-Synthetic, Pure Tokens)",
        "",
        f"- **Completed Unique Tasks**: `{off.get('unique_completed_tasks', 0)}` (Pending pack-only: `{off.get('pending_pack_tasks', 0)}`, Raw events: `{off.get('raw_event_count', 0)}`, Excluded synthetic events: `{off.get('excluded_synthetic_events', 0)}`, Telemetry mismatches: `{off.get('telemetry_mismatches', 0)}`)",
        f"- **Raw Context Offloaded**: `{_fmt_int(off.get('raw_input_tokens_est'))}` tokens ({_fmt_tokens_compact(off.get('raw_input_tokens_est'))})",
        f"- **Condensed Summary Returned -> AGY**: `{_fmt_int(off.get('condensed_result_tokens_est'))}` tokens ({_fmt_tokens_compact(off.get('condensed_result_tokens_est'))})",
        f"- **Large-File Offload Direct Proxy (1x)**: `{_fmt_int(off.get('large_file_direct_saved_est', 0))}` tokens ({_fmt_tokens_compact(off.get('large_file_direct_saved_est', 0))})",
        f"- **Direct Tokens Saved (1x)**: `{_fmt_int(off.get('direct_tokens_saved_est'))}` tokens ({_fmt_tokens_compact(off.get('direct_tokens_saved_est'))})",
        f"- **Weighted Compression Ratio**: `{off.get('weighted_compression_ratio', 0.0):.2f}x` (Mean per-task: `{off.get('avg_compression_ratio', 0.0):.2f}x`)",
    ])
    if show_cost:
        lines.extend([
            f"- **API Equiv Cost (Matched 1x Reference)**: `{_fmt_usd(off.get('api_equiv_cost_usd'), 4)}` (reference weight only; `0.0` for `local-llm`)",
            (
                f"- **1x Uncached Reference**: Hydrogen `{_fmt_usd(off.get('hydrogen_equiv_usd_1x'), 4)}` | "
                f"Carbon `{_fmt_usd(off.get('carbon_equiv_usd_1x'), 4)}` | "
                f"Neon `{_fmt_usd(off.get('neon_equiv_usd_1x'), 4)}` | "
                f"Opus 5.5 `{_fmt_usd(off.get('opus_equiv_usd_1x'), 4)}`"
            ),
        ])
    lines.extend([
        "",
        "### Breakdown by Channel",
        "",
        "| Channel | Tasks | Raw Tokens | Condensed | Direct Saved | Total Tokens | Ratio |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])

    by_channel = off.get("by_channel") or {}
    if by_channel:
        for ch, stats in by_channel.items():
            ch_disp = _sanitize_md_table_cell(ch, code=True)
            tot_tok = (
                int(stats["total_tokens_est"])
                if stats.get("total_tokens_est") is not None
                else int(stats.get("raw_input_tokens_est") or 0) + int(stats.get("condensed_result_tokens_est") or 0)
            )
            lines.append(
                f"| `{ch_disp}` | {stats.get('tasks', 0)} | {_fmt_tokens_compact(stats.get('raw_input_tokens_est'))} | "
                f"{_fmt_tokens_compact(stats.get('condensed_result_tokens_est'))} | "
                f"{_fmt_tokens_compact(stats.get('direct_tokens_saved_est'))} | "
                f"{_fmt_tokens_compact(tot_tok)} | "
                f"{float(stats.get('weighted_compression_ratio') or 0.0):.2f}x |"
            )
    else:
        lines.append("| `(none yet)` | 0 | 0 | 0 | 0 | 0 | 0.00x |")

    lines.extend(
        [
            "",
            "### Breakdown by Task Type & Web Model",
            "",
            "| Dimension | Name | Tasks | Direct Saved | Total Tokens | Ratio | Avg Latency |",
            "| :--- | :--- | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    by_type = off.get("by_task_type") or {}
    by_model = off.get("by_web_model") or {}
    if not by_type and not by_model:
        lines.append("| task_type | `(none yet)` | 0 | 0 | 0 | 0.00x | 0.00s |")
    else:
        for tname, stats in by_type.items():
            t_disp = _sanitize_md_table_cell(tname, code=True)
            tot_tok = (
                int(stats["total_tokens_est"])
                if stats.get("total_tokens_est") is not None
                else int(stats.get("raw_input_tokens_est") or 0) + int(stats.get("condensed_result_tokens_est") or 0)
            )
            lines.append(
                f"| task_type | `{t_disp}` | {stats.get('tasks', 0)} | {_fmt_tokens_compact(stats.get('direct_tokens_saved_est'))} | "
                f"{_fmt_tokens_compact(tot_tok)} | "
                f"{float(stats.get('weighted_compression_ratio') or 0.0):.2f}x | {float(stats.get('avg_latency_s') or 0.0):.2f}s |"
            )
        for mname, stats in by_model.items():
            m_disp = _sanitize_md_table_cell(mname, code=True)
            tot_tok = (
                int(stats["total_tokens_est"])
                if stats.get("total_tokens_est") is not None
                else int(stats.get("raw_input_tokens_est") or 0) + int(stats.get("condensed_result_tokens_est") or 0)
            )
            lines.append(
                f"| web_model | `{m_disp}` | {stats.get('tasks', 0)} | {_fmt_tokens_compact(stats.get('direct_tokens_saved_est'))} | "
                f"{_fmt_tokens_compact(tot_tok)} | "
                f"{float(stats.get('weighted_compression_ratio') or 0.0):.2f}x | {float(stats.get('avg_latency_s') or 0.0):.2f}s |"
            )

    gf = r.get("guard_funnel") or {}
    gf_ing = gf.get("ingestion") or {}
    gf_dec = gf.get("decisions") or {}
    gf_conv = gf.get("conversion") or {}
    gf_br = gf.get("bridge") or {}
    gf_sa = gf.get("stop_audit") or {}
    gf_rd = gf.get("readiness") or {}
    gf_checks = gf_rd.get("checks") or {}

    lines.extend(
        [
            "",
            "## 4. Guard Funnel & Readiness",
            "",
            f"- **Readiness Status**: `{gf_rd.get('status') or 'INSUFFICIENT_DATA'}` (policy_version=`{gf_rd.get('policy_version') if gf_rd.get('policy_version') is not None else 'N/A'}`, human_review_required=`{bool(gf_rd.get('human_review_required', True))}`, auto_enforce_allowed=`{bool(gf_rd.get('auto_enforce_allowed', False))}`)",
            f"- **Coverage Window**: `{gf_ing.get('coverage_start') or 'N/A'}` to `{gf_ing.get('coverage_end') or 'N/A'}` (coverage_days=`{gf_rd.get('coverage_days', 0)}`, active_days=`{gf_rd.get('active_days', 0)}`, rotation_incomplete=`{bool(gf_ing.get('window_incomplete_due_to_rotation', False))}`)",
            f"- **Ingestion**: physical=`{gf_ing.get('physical_lines', 0)}`, parsed=`{gf_ing.get('parsed_events', 0)}`, unique=`{gf_ing.get('unique_events', 0)}`, legacy=`{gf_ing.get('legacy_events', 0)}`, malformed=`{gf_ing.get('malformed_lines', 0)}`, duplicate_event_ids=`{gf_ing.get('duplicate_event_ids', 0)}`, synthetic_excluded=`{gf_ing.get('synthetic_excluded', 0)}`, partial_tail=`{bool(gf_ing.get('partial_tail', False))}`",
            "",
            "| Funnel Metric | Count | Rate |",
            "| :--- | ---: | ---: |",
            f"| Candidate Decisions | {_fmt_int(gf_dec.get('candidate', 0))} | -- |",
            f"| Eligible Decisions (v2 guard_decision) | {_fmt_int(gf_dec.get('eligible', 0))} | -- |",
            f"| Unknown Width | {_fmt_int(gf_dec.get('unknown_width', 0))} | {_fmt_rate_pct(gf_conv.get('unknown_width_rate'))} |",
            f"| Prompt Nudge | {_fmt_int(gf_dec.get('nudge', 0))} | {_fmt_rate_pct(gf_conv.get('nudge_rate'))} |",
            f"| Would Deny (Shadow) | {_fmt_int(gf_dec.get('would_deny', 0))} | {_fmt_rate_pct(gf_conv.get('would_deny_rate'))} |",
            f"| Deny (Enforce) | {_fmt_int(gf_dec.get('deny', 0))} | {_fmt_rate_pct(gf_conv.get('deny_rate'))} |",
            f"| Bridge Episodes (collected / matured / started) | {int(gf_br.get('collected_episodes') or 0)} / {int(gf_br.get('matured_started_episodes') or 0)} / {int(gf_br.get('started_episodes') or 0)} | {_fmt_rate_pct(gf_br.get('collection_rate'))} |",
            f"| Stop Audits (uncollected / applicable) | {int(gf_sa.get('pack_or_relay_uncollected') or 0)} / {int(gf_sa.get('applicable_audits') or 0)} | {_fmt_rate_pct(gf_sa.get('uncollected_rate'))} |",
            f"| Nudge -> bridge_run Conversion | {int((gf.get('bridge_runs') or {}).get('converted_nudges') or 0)} / {int((gf.get('bridge_runs') or {}).get('nudges_total') or 0)} | {float(gf.get('conversion_rate_pct') or 0.0):.1f}% |",
        ]
    )

    gf_reasons = gf.get("by_reason") or {}
    gf_roles = gf.get("by_role") or {}
    gf_skips = gf.get("bg_skip_reasons") or {}
    lines.extend(
        [
            "",
            f"- **Trigger Reasons**: `read-budget={_fmt_int(gf_reasons.get('read-budget', 0))}`, `heavy={_fmt_int(gf_reasons.get('heavy', 0))}`, `everyday={_fmt_int(gf_reasons.get('everyday', 0))}`, `near_miss={_fmt_int(gf_reasons.get('near_miss', 0))}`",
            f"- **Role Distribution**: `4 Neon={_fmt_int(gf_roles.get('4 Neon', 0))}`, `4 Hydrogen={_fmt_int(gf_roles.get('4 Hydrogen', 0))}`, `4 Carbon={_fmt_int(gf_roles.get('4 Carbon', 0))}`",
            "- **Background Skip Reasons**: "
            + (
                ", ".join(f"`{k}={v}`" for k, v in sorted(gf_skips.items()))
                if gf_skips
                else "`(none)`"
            ),
        ]
    )

    if gf_checks:
        lines.extend(
            [
                "",
                "### Readiness Gate Checks",
                "",
                "| Check | Pass | Actual | Required |",
                "| :--- | :---: | ---: | ---: |",
            ]
        )
        for cname, cinfo in gf_checks.items():
            actual_val = cinfo.get("actual")
            actual_disp = "N/A" if actual_val is None else _sanitize_md_table_cell(actual_val)
            raw_status = str(cinfo.get("status") or ("PASS" if cinfo.get("passed") else "FAIL"))
            if raw_status == "INSUFFICIENT_SAMPLE" and cinfo.get("sample_count") is not None and cinfo.get("min_sample") is not None:
                status_disp = f"INSUFFICIENT_SAMPLE (n={int(cinfo['sample_count'])}/{int(cinfo['min_sample'])})"
            else:
                status_disp = _sanitize_md_table_cell(raw_status)
            req_disp = _sanitize_md_table_cell(cinfo.get("required", ""))
            c_disp = _sanitize_md_table_cell(cname, code=True)
            lines.append(
                f"| `{c_disp}` | {status_disp} | {actual_disp} | {req_disp} |"
            )

    lines.extend(
        [
            "",
            "## 5. Transparent Methodology & Privacy",
            "",
            "- **Token Estimator**: Mixed CJK + code estimator (`~1.5` tokens/CJK char, `~1` token per `3.6` non-CJK chars).",
            (
                "- **1x Attribution & Pricing Reference**: Direct savings `1x = max(0, raw_tokens - condensed_tokens)`; `api_equiv_cost_usd` uses `agy-usage-stats` 1x rates (`hydrogen` `$1.5/$0.075/$7.5`, `carbon` `$2.0/$0.10/$10.0`, `neon` `$3.0/$0.15/$15.0`, `opus_5_5` `$4.0/$0.20/$20.0` per 1M, `$0` for `local-llm`, reference weight only)."
                if show_cost
                else "- **Pure-Token Accounting**: Primary window comparisons use raw tokens (`(U+O)/1K steps`, Bridge in/out tokens, and `large_file_or_diff` 1x proxy); no USD pricing estimates are shown unless `--show-cost` is enabled."
            ),
            "- **Synthetic Isolation**: Smoke tests (`synthetic=True`) are excluded from all publication metrics.",
            "- **Anonymization**: Personal emails, local host filesystem paths, and emojis are stripped prior to persistence and export.",
            "",
        ]
    )
    return sanitize_telemetry_text("\n".join(lines))


def render_x_thread(report: Dict[str, Any]) -> str:
    """Render CN & EN X/Twitter publishable thread drafts (0 emojis, 0 PII/paths)."""
    r = _sanitize_obj(report)
    b_sum = r.get("baseline_summary") or {}
    ba = r.get("before_after") or {}
    pre = ba.get("pre_bridge_summary") or {}
    post = ba.get("post_bridge_summary") or {}
    deltas = ba.get("deltas") or {}
    off = r.get("offload_summary") or {}

    post_days = int(post.get("days_count") or 0)
    sample_sufficient = bool(r.get("sample_sufficient"))
    baseline_date = r.get("baseline_date", "")

    b_steps = _fmt_int(b_sum.get("steps"))
    b_avg = _fmt_tokens_compact(b_sum.get("avg_input_per_step"))
    b_hit = _fmt_pct(b_sum.get("cache_hit_rate_pct"))
    b_cost = _fmt_usd(b_sum.get("est_cost_usd"))
    b_waste = _fmt_usd(b_sum.get("cache_drop_waste_usd"))

    tasks_n = int(off.get("unique_completed_tasks") or 0)
    raw_tok = _fmt_tokens_compact(off.get("raw_input_tokens_est"))
    cond_tok = _fmt_tokens_compact(off.get("condensed_result_tokens_est"))
    direct_tok = _fmt_tokens_compact(off.get("direct_tokens_saved_est"))
    ratio = f"{float(off.get('weighted_compression_ratio') or 0.0):.1f}x"
    api_cost = _fmt_usd(off.get("api_equiv_cost_usd"), 2)
    h1 = _fmt_usd(off.get("hydrogen_equiv_usd_1x"), 2)
    n1 = _fmt_usd(off.get("neon_equiv_usd_1x"), 2)

    by_channel = off.get("by_channel") or {}
    ch_parts_en = [
        f"{ch}: {st['tasks']} tasks ({_fmt_tokens_compact(st['direct_tokens_saved_est'])} direct)"
        for ch, st in list(by_channel.items())[:4]
    ]
    ch_line_en = "; ".join(ch_parts_en) if ch_parts_en else "no non-synthetic offload tasks recorded yet"
    ch_parts_cn = [
        f"{ch}: {st['tasks']}次 ({_fmt_tokens_compact(st['direct_tokens_saved_est'])}直省)"
        for ch, st in list(by_channel.items())[:4]
    ]
    ch_line_cn = "; ".join(ch_parts_cn) if ch_parts_cn else "暂未记录非合成卸载任务"

    if not sample_sufficient:
        banner_en = (
            f"[HONEST STATUS BANNER] Post-bridge sample = {post_days} day(s) (< 3 days minimum after {baseline_date}). "
            "Publish ONLY measured pre-bridge baseline and per-task offload compression; do NOT claim post-bridge daily average reductions yet."
        )
        banner_cn = (
            f"[诚实状态横幅] Bridge 上线后实测天数 = {post_days} 天（不足 3 天样本门槛，基线冻结日 {baseline_date}）。"
            "当前仅可发布真实基线与已实测卸载压缩比，严禁提前宣称日均输入降幅。"
        )
        ba_tweet_en = (
            f"Before/After status ({baseline_date}): Pre-bridge baseline spans {pre.get('days_count', 0)} days "
            f"({_fmt_tokens_compact(pre.get('avg_input_per_step'))}/step, {_fmt_usd(pre.get('avg_daily_cost_usd'))}/day). "
            f"Post-bridge window currently has {post_days} day(s) -- waiting for >=3 days of live telemetry before claiming daily delta."
        )
        ba_tweet_cn = (
            f"Before/After 进度（基线日 {baseline_date}）：上线前 {pre.get('days_count', 0)} 天均输入 "
            f"{_fmt_tokens_compact(pre.get('avg_input_per_step'))}/步、日均等效 {_fmt_usd(pre.get('avg_daily_cost_usd'))}。"
            f"上线后目前仅积累 {post_days} 天（需 >=3 天才给出前后对比降幅，绝不编造数据）。"
        )
    else:
        banner_en = (
            f"[STATUS: COMPARABLE] {pre.get('days_count', 0)} pre-bridge days vs {post_days} post-bridge days after {baseline_date}."
        )
        banner_cn = (
            f"[状态：可对比] 上线前 {pre.get('days_count', 0)} 天 vs 上线后 {post_days} 天（基线日 {baseline_date}）。"
        )
        ba_tweet_en = (
            f"Measured Before/After ({pre.get('days_count', 0)}d vs {post_days}d): "
            f"avg input/step {_fmt_tokens_compact(pre.get('avg_input_per_step'))} -> {_fmt_tokens_compact(post.get('avg_input_per_step'))} "
            f"({_fmt_signed_pct(deltas.get('avg_input_per_step_pct_change'))}); "
            f"daily API-equiv cost {_fmt_usd(pre.get('avg_daily_cost_usd'))} -> {_fmt_usd(post.get('avg_daily_cost_usd'))} "
            f"({_fmt_signed_pct(deltas.get('avg_daily_cost_pct_change'))})."
        )
        ba_tweet_cn = (
            f"Before/After 实测（前 {pre.get('days_count', 0)} 天 vs 后 {post_days} 天）："
            f"均输入/步 {_fmt_tokens_compact(pre.get('avg_input_per_step'))} -> {_fmt_tokens_compact(post.get('avg_input_per_step'))}"
            f"（{_fmt_signed_pct(deltas.get('avg_input_per_step_pct_change'))}）；"
            f"日均等效花销 {_fmt_usd(pre.get('avg_daily_cost_usd'))} -> {_fmt_usd(post.get('avg_daily_cost_usd'))}"
            f"（{_fmt_signed_pct(deltas.get('avg_daily_cost_pct_change'))}）。"
        )

    lines = [
        "# X / Twitter Publishable Thread Draft (CN & EN)",
        "",
        f"- **Generated (UTC)**: `{r.get('generated_at_utc', '')}`",
        f"- **Sample Sufficiency**: `{'OK' if sample_sufficient else 'WAIT (<3 post-bridge days)'}`",
        "",
        "## Honest Status Banner",
        "",
        f"> {banner_cn}",
        ">",
        f"> {banner_en}",
        "",
        "---",
        "",
        "## 中文版 Thread（可直接发布）",
        "",
        f"1/5 我们统计了近 {r.get('window_days', 14)} 天本地 Coding Agent CLI 的真实日志：共 {b_steps} 步，步均输入高达 {b_avg} Tokens，虽然缓存命中率 {b_hit}，但 API 等效花销仍达 {b_cost}（其中冷启/中途掉缓存浪费 {b_waste}）。上下文膨胀才是隐形吞金兽。",
        "",
        f"2/5 解法不是硬砍推理深度，而是把“重阅读、全库摸底、盲审、每日情报”从主编程代理剥离：通过脱敏打包总线（自动剔除 .git/.env/密钥）卸载到独立网页池、云端定时任务和本地零云端消耗 4B 哨兵，只把精炼摘要回收到主会话。",
        "",
        f"3/5 已完成 {tasks_n} 次真实卸载任务：原始注入 {raw_tok} Tokens，回流精炼结论仅 {cond_tok}（加权压缩比 {ratio}）。单轮直接节省 {direct_tok} Tokens（1x API 等效参考花销 {api_cost}；1x 等效参考 Hydrogen {h1} / Neon {n1}）。",
        "",
        f"4/5 通道分布与透明口径：{ch_line_cn}。估算器按 CJK ~1.5 tok/字、代码/ASCII ~3.6 字符/tok 计算，全部烟雾测试（synthetic=True）严格隔离，绝不污染实测统计。",
        "",
        f"5/5 {ba_tweet_cn}",
        "",
        "---",
        "",
        "## English Thread (Publish-Ready)",
        "",
        f"1/5 Audited {r.get('window_days', 14)} days of local coding-agent CLI logs: {b_steps} steps averaging {b_avg} input tokens/step. Even at {b_hit} prompt-cache hit rate, API-equiv spend reached {b_cost} ({b_waste} from cache drops/cold starts). Context bloat is the real tax.",
        "",
        "2/5 Fix: offload heavy repo exploration, >=3-doc deep reads, blind audits, and daily digests out of the main agent loop via a secret-redacted relay bus to isolated web quota, cloud scheduled runs, and a local 4B GPU sentinel (0 cloud tokens). Return only condensed conclusions.",
        "",
        f"3/5 Measured offload attribution across {tasks_n} real task(s): {raw_tok} raw tokens -> {cond_tok} condensed ({ratio} compression). Direct 1x savings: {direct_tok} tokens (matched 1x API-equiv ref {api_cost}; 1x Hydrogen {h1} / Neon {n1}).",
        "",
        f"4/5 Channel mix & methodology: {ch_line_en}. Mixed CJK/code estimator (~1.5 tok/CJK char, ~3.6 chars/tok non-CJK), official AGY 1x API-equiv reference pricing ($0 for local-llm), and synthetic smoke tests are excluded by default.",
        "",
        f"5/5 {ba_tweet_en}",
        "",
    ]
    return sanitize_telemetry_text("\n".join(lines))


def _svg_bar_line_chart(
    rows: Sequence[Dict[str, Any]],
    baseline_date: str,
) -> str:
    """Render inline SVG bar+trendline chart for daily avg_input_per_step (K tokens)."""
    width, height = 760, 260
    pad_l, pad_r, pad_t, pad_b = 58, 24, 28, 48
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b

    if not rows:
        return (
            f'<svg viewBox="0 0 {width} {height}" width="100%" height="{height}" '
            'role="img" aria-label="Daily avg input per step empty chart">'
            f'<rect x="0" y="0" width="{width}" height="{height}" rx="10" fill="#f8fafc" stroke="#e2e8f0"/>'
            f'<text x="{width // 2}" y="{height // 2}" text-anchor="middle" fill="#64748b" '
            'font-size="13" font-family="system-ui,sans-serif">No daily usage rows available yet</text>'
            "</svg>"
        )

    vals_k = [float(r.get("avg_input_per_step") or 0) / 1000.0 for r in rows]
    max_val = max(max(vals_k), 50.0) * 1.15
    n = len(rows)
    step_x = plot_w / max(1, n)
    bar_w = max(10.0, min(34.0, step_x * 0.62))

    parts: List[str] = [
        f'<svg viewBox="0 0 {width} {height}" width="100%" height="{height}" '
        'role="img" aria-label="Daily avg input tokens per step chart">',
        f'<rect x="0" y="0" width="{width}" height="{height}" rx="10" fill="#ffffff" stroke="#e2e8f0"/>',
    ]

    # Horizontal gridlines
    for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
        y = pad_t + plot_h * (1.0 - frac)
        val_label = f"{max_val * frac:.0f}K"
        parts.append(
            f'<line x1="{pad_l}" y1="{y:.1f}" x2="{width - pad_r}" y2="{y:.1f}" '
            'stroke="#e2e8f0" stroke-width="1"/>'
        )
        parts.append(
            f'<text x="{pad_l - 8}" y="{y + 4:.1f}" text-anchor="end" fill="#64748b" '
            f'font-size="11" font-family="ui-monospace,monospace">{val_label}</text>'
        )

    line_points: List[str] = []
    cutoff_drawn = False
    for idx, r in enumerate(rows):
        v_k = vals_k[idx]
        cx = pad_l + step_x * (idx + 0.5)
        bar_h = (v_k / max_val) * plot_h if max_val > 0 else 0.0
        bx = cx - bar_w / 2.0
        by = pad_t + plot_h - bar_h
        is_post = str(r.get("date") or "") > baseline_date
        fill = "#059669" if is_post else "#3b82f6"
        date_lbl = str(r.get("date") or "")[-5:]
        tip = html.escape(
            f"{r.get('date')}: {v_k:.1f}K/step, {int(r.get('steps') or 0):,} steps ({'post' if is_post else 'pre'})"
        )
        parts.append(
            f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bar_w:.1f}" height="{max(1.0, bar_h):.1f}" '
            f'rx="3" fill="{fill}" fill-opacity="0.82"><title>{tip}</title></rect>'
        )
        line_points.append(f"{cx:.1f},{by:.1f}")

        if is_post and not cutoff_drawn and idx > 0:
            cutoff_x = pad_l + step_x * idx
            parts.append(
                f'<line x1="{cutoff_x:.1f}" y1="{pad_t}" x2="{cutoff_x:.1f}" y2="{pad_t + plot_h}" '
                'stroke="#dc2626" stroke-width="1.5" stroke-dasharray="4 3"/>'
            )
            parts.append(
                f'<text x="{cutoff_x + 4:.1f}" y="{pad_t + 12}" fill="#dc2626" '
                'font-size="10" font-family="system-ui,sans-serif">Bridge Cutoff</text>'
            )
            cutoff_drawn = True

        if n <= 16 or idx % 2 == 0 or idx == n - 1:
            parts.append(
                f'<text x="{cx:.1f}" y="{pad_t + plot_h + 18}" text-anchor="middle" fill="#475569" '
                f'font-size="10" font-family="ui-monospace,monospace">{html.escape(date_lbl)}</text>'
            )

    if len(line_points) >= 2:
        parts.append(
            f'<polyline fill="none" stroke="#1e293b" stroke-width="2" points="{" ".join(line_points)}"/>'
        )

    # Legend
    parts.append(
        f'<rect x="{pad_l}" y="8" width="10" height="10" rx="2" fill="#3b82f6"/>'
        f'<text x="{pad_l + 14}" y="17" fill="#334155" font-size="11" font-family="system-ui,sans-serif">Pre-Bridge</text>'
        f'<rect x="{pad_l + 92}" y="8" width="10" height="10" rx="2" fill="#059669"/>'
        f'<text x="{pad_l + 106}" y="17" fill="#334155" font-size="11" font-family="system-ui,sans-serif">Post-Bridge</text>'
    )
    parts.append("</svg>")
    return "".join(parts)


def _svg_daily_cost_chart(rows: Sequence[Dict[str, Any]], baseline_date: str) -> str:
    """Render inline SVG bar chart for daily API-equivalent cost (USD)."""
    width, height = 760, 230
    pad_l, pad_r, pad_t, pad_b = 58, 24, 24, 46
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b

    if not rows:
        return (
            f'<svg viewBox="0 0 {width} {height}" width="100%" height="{height}" '
            'role="img" aria-label="Daily API-equivalent cost empty chart">'
            f'<rect x="0" y="0" width="{width}" height="{height}" rx="10" fill="#f8fafc" stroke="#e2e8f0"/>'
            f'<text x="{width // 2}" y="{height // 2}" text-anchor="middle" fill="#64748b" '
            'font-size="13" font-family="system-ui,sans-serif">No daily cost rows available yet</text>'
            "</svg>"
        )

    costs = [float(r.get("est_cost_usd") or 0.0) for r in rows]
    max_val = max(max(costs), 10.0) * 1.15
    n = len(rows)
    step_x = plot_w / max(1, n)
    bar_w = max(10.0, min(34.0, step_x * 0.62))

    parts: List[str] = [
        f'<svg viewBox="0 0 {width} {height}" width="100%" height="{height}" '
        'role="img" aria-label="Daily API-equivalent cost chart">',
        f'<rect x="0" y="0" width="{width}" height="{height}" rx="10" fill="#ffffff" stroke="#e2e8f0"/>',
    ]

    for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
        y = pad_t + plot_h * (1.0 - frac)
        parts.append(
            f'<line x1="{pad_l}" y1="{y:.1f}" x2="{width - pad_r}" y2="{y:.1f}" stroke="#e2e8f0" stroke-width="1"/>'
        )
        parts.append(
            f'<text x="{pad_l - 8}" y="{y + 4:.1f}" text-anchor="end" fill="#64748b" '
            f'font-size="11" font-family="ui-monospace,monospace">${max_val * frac:.0f}</text>'
        )

    for idx, r in enumerate(rows):
        c = costs[idx]
        cx = pad_l + step_x * (idx + 0.5)
        bar_h = (c / max_val) * plot_h if max_val > 0 else 0.0
        bx = cx - bar_w / 2.0
        by = pad_t + plot_h - bar_h
        is_post = str(r.get("date") or "") > baseline_date
        fill = "#10b981" if is_post else "#6366f1"
        tip = html.escape(f"{r.get('date')}: ${c:,.2f}")
        parts.append(
            f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bar_w:.1f}" height="{max(1.0, bar_h):.1f}" '
            f'rx="3" fill="{fill}" fill-opacity="0.86"><title>{tip}</title></rect>'
        )
        if n <= 16 or idx % 2 == 0 or idx == n - 1:
            lbl = str(r.get("date") or "")[-5:]
            parts.append(
                f'<text x="{cx:.1f}" y="{pad_t + plot_h + 18}" text-anchor="middle" fill="#475569" '
                f'font-size="10" font-family="ui-monospace,monospace">{html.escape(lbl)}</text>'
            )

    parts.append("</svg>")
    return "".join(parts)


def _svg_channel_savings_chart(by_channel: Dict[str, Dict[str, Any]]) -> str:
    """Render horizontal inline SVG bar chart for offload savings by channel."""
    width = 760
    if not by_channel:
        height = 120
        return (
            f'<svg viewBox="0 0 {width} {height}" width="100%" height="{height}" '
            'role="img" aria-label="Offload channel savings empty chart">'
            f'<rect x="0" y="0" width="{width}" height="{height}" rx="10" fill="#f8fafc" stroke="#e2e8f0"/>'
            f'<text x="{width // 2}" y="{height // 2}" text-anchor="middle" fill="#64748b" '
            'font-size="13" font-family="system-ui,sans-serif">No non-synthetic offload events recorded yet</text>'
            "</svg>"
        )

    items = list(by_channel.items())
    row_h = 42
    pad_l, pad_r, pad_t, pad_b = 120, 175, 22, 18
    height = pad_t + pad_b + row_h * len(items)
    plot_w = width - pad_l - pad_r
    max_raw = max(max(int(st.get("raw_input_tokens_est") or 0) for _, st in items), 1)

    parts: List[str] = [
        f'<svg viewBox="0 0 {width} {height}" width="100%" height="{height}" '
        'role="img" aria-label="Offload token savings by channel chart">',
        f'<rect x="0" y="0" width="{width}" height="{height}" rx="10" fill="#ffffff" stroke="#e2e8f0"/>',
    ]

    for idx, (ch, st) in enumerate(items):
        y = pad_t + idx * row_h
        raw_tok = int(st.get("raw_input_tokens_est") or 0)
        direct = int(st.get("direct_tokens_saved_est") or 0)
        w_raw = (raw_tok / max_raw) * plot_w
        w_dir = (direct / max_raw) * plot_w
        parts.append(
            f'<text x="{pad_l - 10}" y="{y + 18}" text-anchor="end" fill="#0f172a" '
            f'font-size="12" font-weight="600" font-family="ui-monospace,monospace">{html.escape(ch)}</text>'
        )
        parts.append(
            f'<rect x="{pad_l}" y="{y + 5}" width="{max(2.0, w_raw):.1f}" height="20" rx="4" '
            'fill="#bae6fd"><title>Raw offloaded tokens</title></rect>'
        )
        parts.append(
            f'<rect x="{pad_l}" y="{y + 5}" width="{max(2.0, w_dir):.1f}" height="20" rx="4" '
            'fill="#0284c7"><title>Direct 1x saved</title></rect>'
        )
        label_txt = f"{_fmt_tokens_compact(direct)} saved / {_fmt_tokens_compact(raw_tok)} raw ({st.get('tasks', 0)}t)"
        parts.append(
            f'<text x="{pad_l + max(2.0, w_raw) + 8:.1f}" y="{y + 19}" fill="#334155" '
            f'font-size="11" font-family="ui-monospace,monospace">{html.escape(label_txt)}</text>'
        )

    parts.append("</svg>")
    return "".join(parts)


def render_html_dashboard(report: Dict[str, Any], *, show_cost: bool = False) -> str:
    """Render a self-contained Zero-CDN HTML dashboard with inline SVG charts (pure-Tokens default)."""
    r = _sanitize_obj(report)
    ver = str(r.get("schema_version") or ANALYTICS_VERSION)
    b_sum = r.get("baseline_summary") or {}
    ba = r.get("before_after") or {}
    pre = ba.get("pre_bridge_summary") or {}
    post = ba.get("post_bridge_summary") or {}
    deltas = ba.get("deltas") or {}
    off = r.get("offload_summary") or {}
    series = ba.get("window_daily_series") or []
    baseline_date = str(r.get("baseline_date") or "")

    status_code = str(r.get("comparison_status") or "baseline_only")
    banner_class = "banner-ok" if status_code == "comparable" else "banner-warn"

    svg_input = _svg_bar_line_chart(series, baseline_date)
    svg_cost = _svg_daily_cost_chart(series, baseline_date) if show_cost else ""
    svg_channel = _svg_channel_savings_chart(off.get("by_channel") or {})

    channel_rows_html: List[str] = []
    for ch, st in (off.get("by_channel") or {}).items():
        usd_cells = (
            f"<td class='num'>{_fmt_usd(st.get('api_equiv_cost_usd'), 4)}</td>"
            f"<td class='num'>{_fmt_usd(st.get('neon_equiv_usd_1x'), 4)}</td>"
            if show_cost
            else ""
        )
        tot_tok = (
            int(st["total_tokens_est"])
            if st.get("total_tokens_est") is not None
            else int(st.get("raw_input_tokens_est") or 0) + int(st.get("condensed_result_tokens_est") or 0)
        )
        channel_rows_html.append(
            "<tr>"
            f"<td><code>{html.escape(ch)}</code></td>"
            f"<td class='num'>{st.get('tasks', 0)}</td>"
            f"<td class='num'>{_fmt_tokens_compact(st.get('raw_input_tokens_est'))}</td>"
            f"<td class='num'>{_fmt_tokens_compact(st.get('condensed_result_tokens_est'))}</td>"
            f"<td class='num'>{_fmt_tokens_compact(st.get('direct_tokens_saved_est'))}</td>"
            f"<td class='num'>{_fmt_tokens_compact(tot_tok)}</td>"
            f"<td class='num'>{float(st.get('weighted_compression_ratio') or 0.0):.2f}x</td>"
            f"{usd_cells}"
            "</tr>"
        )
    if not channel_rows_html:
        colspan = 9 if show_cost else 7
        channel_rows_html.append(
            f"<tr><td colspan='{colspan}' class='muted'>No non-synthetic offload events recorded yet.</td></tr>"
        )

    post_avg_display = (
        _fmt_tokens_compact(post.get("avg_input_per_step"))
        if int(post.get("days_count") or 0) > 0
        else "Pending (&gt;=1d)"
    )

    gf = r.get("guard_funnel") or {}
    gf_ing = gf.get("ingestion") or {}
    gf_dec = gf.get("decisions") or {}
    gf_conv = gf.get("conversion") or {}
    gf_br = gf.get("bridge") or {}
    gf_sa = gf.get("stop_audit") or {}
    gf_rd = gf.get("readiness") or {}
    gf_checks = gf_rd.get("checks") or {}
    gf_status = str(gf_rd.get("status") or "INSUFFICIENT_DATA")
    gf_badge_class = "banner-ok" if gf_status == "READY_FOR_REVIEW" else "banner-warn"

    gf_check_rows_html: List[str] = []
    for cname, cinfo in gf_checks.items():
        passed = bool(cinfo.get("passed"))
        actual_val = cinfo.get("actual")
        gf_check_rows_html.append(
            "<tr>"
            f"<td><code>{_html_esc(cname)}</code></td>"
            f"<td>{'PASS' if passed else 'FAIL'}</td>"
            f"<td class='num'>{_html_esc(actual_val)}</td>"
            f"<td class='num'>{_html_esc(cinfo.get('required'))}</td>"
            "</tr>"
        )
    if not gf_check_rows_html:
        gf_check_rows_html.append(
            "<tr><td colspan='4' class='muted'>No guard_funnel.jsonl telemetry ingested yet.</td></tr>"
        )

    gf_mode_rows_html: List[str] = []
    for m_name, m_stats in (gf_dec.get("by_mode") or {}).items():
        gf_mode_rows_html.append(
            "<tr>"
            f"<td><code>{_html_esc(m_name)}</code></td>"
            f"<td class='num'>{int(m_stats.get('candidate') or 0)}</td>"
            f"<td class='num'>{int(m_stats.get('eligible') or 0)}</td>"
            f"<td class='num'>{int(m_stats.get('unknown_width') or 0)}</td>"
            f"<td class='num'>{int(m_stats.get('nudge') or 0)}</td>"
            f"<td class='num'>{int(m_stats.get('would_deny') or 0)}</td>"
            f"<td class='num'>{int(m_stats.get('deny') or 0)}</td>"
            "</tr>"
        )
    if not gf_mode_rows_html:
        gf_mode_rows_html.append(
            "<tr><td colspan='7' class='muted'>No Schema v2 guard decisions recorded yet.</td></tr>"
        )

    page = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>AGY-Gemini Bridge Analytics v{html.escape(ver)} ({html.escape(baseline_date)})</title>
  <style>
    :root {{
      --bg: #f1f5f9;
      --card: #ffffff;
      --ink: #0f172a;
      --muted: #475569;
      --border: #cbd5e1;
      --accent: #0284c7;
      --warn-bg: #fef3c7;
      --warn-bd: #d97706;
      --warn-ink: #78350f;
      --ok-bg: #dcfce7;
      --ok-bd: #16a34a;
      --ok-ink: #14532d;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      padding: 24px;
      background: var(--bg);
      color: var(--ink);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
      line-height: 1.5;
    }}
    .wrap {{ max-width: 1120px; margin: 0 auto; }}
    header {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: baseline;
      gap: 12px;
      margin-bottom: 16px;
    }}
    h1 {{ margin: 0; font-size: 1.5rem; letter-spacing: -0.01em; }}
    .meta {{ color: var(--muted); font-size: 0.875rem; font-family: ui-monospace, monospace; }}
    .banner {{
      padding: 12px 16px;
      border-radius: 8px;
      border-left: 4px solid;
      margin-bottom: 20px;
      font-size: 0.92rem;
    }}
    .banner-warn {{ background: var(--warn-bg); border-color: var(--warn-bd); color: var(--warn-ink); }}
    .banner-ok {{ background: var(--ok-bg); border-color: var(--ok-bd); color: var(--ok-ink); }}
    .grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
      gap: 14px;
      margin-bottom: 20px;
    }}
    .card {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 16px;
    }}
    .kpi-label {{ font-size: 0.8rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; }}
    .kpi-val {{ font-size: 1.55rem; font-weight: 700; margin: 4px 0; font-family: ui-monospace, monospace; }}
    .kpi-sub {{ font-size: 0.82rem; color: var(--muted); }}
    h2 {{ font-size: 1.08rem; margin: 0 0 10px 0; }}
    .chart-card {{ margin-bottom: 18px; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 0.88rem; }}
    th, td {{ padding: 8px 10px; border-bottom: 1px solid #e2e8f0; text-align: left; }}
    th {{ background: #f8fafc; color: var(--muted); font-weight: 600; }}
    .num {{ text-align: right; font-family: ui-monospace, monospace; }}
    .muted {{ color: var(--muted); text-align: center; }}
    code {{ background: #f1f5f9; padding: 2px 5px; border-radius: 4px; font-size: 0.84rem; }}
    ul.notes {{ margin: 8px 0 0 18px; color: var(--muted); font-size: 0.87rem; }}
  </style>
</head>
<body>
  <div class="wrap">
    <header>
      <h1>AGY &lt;-&gt; Gemini Bridge Token-Saving Dashboard (v{html.escape(ver)})</h1>
      <div class="meta">Baseline: {html.escape(baseline_date)} | Generated: {html.escape(str(r.get('generated_at_utc', '')))}</div>
    </header>

    <div class="banner {banner_class}">
      <strong>Status [{html.escape(status_code)}]:</strong> {html.escape(str(r.get('honest_status_banner', '')))}
    </div>

    <section class="grid">
      <div class="card">
        <div class="kpi-label">Frozen Baseline Avg Input / Step</div>
        <div class="kpi-val">{html.escape(_fmt_tokens_compact(b_sum.get('avg_input_per_step')))}</div>
        <div class="kpi-sub">{html.escape(_fmt_int(b_sum.get('steps')))} steps | Cache hit {html.escape(_fmt_pct(b_sum.get('cache_hit_rate_pct')))}</div>
      </div>
      <div class="card">
        <div class="kpi-label">Post-Bridge Avg Input / Step</div>
        <div class="kpi-val">{post_avg_display}</div>
        <div class="kpi-sub">{int(post.get('days_count') or 0)} post-bridge day(s) | Delta: {html.escape(_fmt_signed_pct(deltas.get('avg_input_per_step_pct_change')))}</div>
      </div>
      <div class="card">
        <div class="kpi-label">Direct 1x Offload Saved</div>
        <div class="kpi-val">{html.escape(_fmt_tokens_compact(off.get('direct_tokens_saved_est')))}</div>
        <div class="kpi-sub">{int(off.get('unique_completed_tasks') or 0)} real task(s) | Raw {html.escape(_fmt_tokens_compact(off.get('raw_input_tokens_est')))} | Ratio {float(off.get('weighted_compression_ratio') or 0.0):.2f}x</div>
      </div>
      <div class="card">
        <div class="kpi-label">{"API-Equiv Reference (Matched 1x)" if show_cost else "Post New Tokens / 1K Steps (U+O)"}</div>
        <div class="kpi-val">{html.escape(_fmt_usd(off.get('api_equiv_cost_usd'), 2)) if show_cost else html.escape(_fmt_tokens_compact(post.get('new_tokens_per_1k_steps')))}</div>
        <div class="kpi-sub">{"1x uncached: H " + html.escape(_fmt_usd(off.get('hydrogen_equiv_usd_1x'), 2)) + " / C " + html.escape(_fmt_usd(off.get('carbon_equiv_usd_1x'), 2)) + " / N " + html.escape(_fmt_usd(off.get('neon_equiv_usd_1x'), 2)) if show_cost else "Pre: " + html.escape(_fmt_tokens_compact(pre.get('new_tokens_per_1k_steps'))) + " | Delta: " + html.escape(_fmt_signed_pct(deltas.get('new_tokens_per_1k_steps_pct_change')))}</div>
      </div>
    </section>

    <section class="card chart-card">
      <h2>Daily Avg Input Tokens / Step (Pre-Bridge vs Post-Bridge)</h2>
      {svg_input}
    </section>

    {"" if not show_cost else f'<section class="card chart-card"><h2>Daily AGY API-Equivalent Cost (USD)</h2>{svg_cost}</section>'}

    <section class="card chart-card">
      <h2>Offload Token Savings by Channel (Raw Offloaded vs Direct 1x Saved)</h2>
      {svg_channel}
    </section>

    <section class="card chart-card">
      <h2>Before vs After AGY Comparison</h2>
      <table>
        <thead>
          <tr><th>Metric</th><th class="num">Pre-Bridge</th><th class="num">Post-Bridge</th><th class="num">Delta</th></tr>
        </thead>
        <tbody>
          <tr><td>Measured Days</td><td class="num">{int(pre.get('days_count') or 0)}</td><td class="num">{int(post.get('days_count') or 0)}</td><td class="num">--</td></tr>
          <tr><td>Total Steps</td><td class="num">{html.escape(_fmt_int(pre.get('total_steps')))}</td><td class="num">{html.escape(_fmt_int(post.get('total_steps')))}</td><td class="num">--</td></tr>
          <tr><td>Avg Input / Step</td><td class="num">{html.escape(_fmt_tokens_compact(pre.get('avg_input_per_step')))}</td><td class="num">{html.escape(_fmt_tokens_compact(post.get('avg_input_per_step')))}</td><td class="num">{html.escape(_fmt_signed_pct(deltas.get('avg_input_per_step_pct_change')))}</td></tr>
          <tr><td>New Tokens / 1K Steps (U+O)</td><td class="num">{html.escape(_fmt_tokens_compact(pre.get('new_tokens_per_1k_steps')))}</td><td class="num">{html.escape(_fmt_tokens_compact(post.get('new_tokens_per_1k_steps')))}</td><td class="num">{html.escape(_fmt_signed_pct(deltas.get('new_tokens_per_1k_steps_pct_change')))}</td></tr>
          {"" if not show_cost else f"<tr><td>Avg Daily Cost</td><td class='num'>{html.escape(_fmt_usd(pre.get('avg_daily_cost_usd')))}</td><td class='num'>{html.escape(_fmt_usd(post.get('avg_daily_cost_usd')))}</td><td class='num'>{html.escape(_fmt_signed_pct(deltas.get('avg_daily_cost_pct_change')))}</td></tr>"}
          <tr><td>Cache Hit Rate</td><td class="num">{html.escape(_fmt_pct(pre.get('cache_hit_rate_pct')))}</td><td class="num">{html.escape(_fmt_pct(post.get('cache_hit_rate_pct')))}</td><td class="num">{html.escape(_fmt_signed_pp(deltas.get('cache_hit_rate_delta_pct_pts')))}</td></tr>
        </tbody>
      </table>
    </section>

    <section class="card chart-card">
      <h2>Offload Attribution by Channel (Non-Synthetic)</h2>
      <table>
        <thead>
          <tr>
            <th>Channel</th><th class="num">Tasks</th><th class="num">Raw</th><th class="num">Condensed</th>
            <th class="num">Direct 1x</th><th class="num">Total Tokens</th><th class="num">Ratio</th>
            {"" if not show_cost else "<th class='num'>API Equiv 1x</th><th class='num'>Neon 1x Ref</th>"}
          </tr>
        </thead>
        <tbody>
          {"".join(channel_rows_html)}
        </tbody>
      </table>
    </section>

    <section class="card chart-card">
      <h2>Guard Funnel &amp; Readiness</h2>
      <div class="banner {gf_badge_class}">
        <strong>Readiness [{_html_esc(gf_status)}]:</strong>
        Policy <code>{_html_esc(gf_rd.get('policy_version'))}</code> |
        Coverage: {int(gf_rd.get('coverage_days') or 0)}d ({int(gf_rd.get('active_days') or 0)} active) |
        Human review required: {_html_esc(bool(gf_rd.get('human_review_required', True)))} |
        Auto enforce allowed: {_html_esc(bool(gf_rd.get('auto_enforce_allowed', False)))}
      </div>
      <div class="grid">
        <div class="card">
          <div class="kpi-label">Eligible / Candidate (v2)</div>
          <div class="kpi-val">{_html_esc(_fmt_int(gf_dec.get('eligible', 0)))} / {_html_esc(_fmt_int(gf_dec.get('candidate', 0)))}</div>
          <div class="kpi-sub">Legacy events: {int(gf_ing.get('legacy_events') or 0)} | Malformed: {int(gf_ing.get('malformed_lines') or 0)}</div>
        </div>
        <div class="card">
          <div class="kpi-label">Would-Deny / Deny Rate</div>
          <div class="kpi-val">{_html_esc(_fmt_rate_pct(gf_conv.get('would_deny_rate')))} / {_html_esc(_fmt_rate_pct(gf_conv.get('deny_rate')))}</div>
          <div class="kpi-sub">would_deny={int(gf_dec.get('would_deny') or 0)} | deny={int(gf_dec.get('deny') or 0)} | unknown_width={_html_esc(_fmt_rate_pct(gf_conv.get('unknown_width_rate')))}</div>
        </div>
        <div class="card">
          <div class="kpi-label">Bridge Collection Rate</div>
          <div class="kpi-val">{_html_esc(_fmt_rate_pct(gf_br.get('collection_rate')))}</div>
          <div class="kpi-sub">{int(gf_br.get('collected_episodes') or 0)} collected / {int(gf_br.get('matured_started_episodes') or 0)} matured ({int(gf_br.get('started_episodes') or 0)} started)</div>
        </div>
        <div class="card">
          <div class="kpi-label">Stop-Audit Uncollected Rate</div>
          <div class="kpi-val">{_html_esc(_fmt_rate_pct(gf_sa.get('uncollected_rate')))}</div>
          <div class="kpi-sub">{int(gf_sa.get('pack_or_relay_uncollected') or 0)} uncollected / {int(gf_sa.get('applicable_audits') or 0)} applicable (bg_in_flight={int(gf_sa.get('background_in_flight_audits') or 0)})</div>
        </div>
      </div>
      <table>
        <thead>
          <tr><th>Mode</th><th class="num">Candidate</th><th class="num">Eligible</th><th class="num">Unknown Width</th><th class="num">Nudge</th><th class="num">Would Deny</th><th class="num">Deny</th></tr>
        </thead>
        <tbody>
          {"".join(gf_mode_rows_html)}
        </tbody>
      </table>
      <br />
      <table>
        <thead>
          <tr><th>Readiness Check</th><th>Result</th><th class="num">Actual</th><th class="num">Required</th></tr>
        </thead>
        <tbody>
          {"".join(gf_check_rows_html)}
        </tbody>
      </table>
      <ul class="notes">
        <li>Ingestion: physical={int(gf_ing.get('physical_lines') or 0)}, parsed={int(gf_ing.get('parsed_events') or 0)}, unique={int(gf_ing.get('unique_events') or 0)}, duplicate_event_ids={int(gf_ing.get('duplicate_event_ids') or 0)}, synthetic_excluded={int(gf_ing.get('synthetic_excluded') or 0)}, partial_tail={_html_esc(bool(gf_ing.get('partial_tail', False)))}, rotation_incomplete={_html_esc(bool(gf_ing.get('window_incomplete_due_to_rotation', False)))}.</li>
        <li>Coverage: <code>{_html_esc(gf_ing.get('coverage_start'))}</code> to <code>{_html_esc(gf_ing.get('coverage_end'))}</code>.</li>
      </ul>
    </section>

    <section class="card">
      <h2>Methodology &amp; Privacy Guarantees</h2>
      <ul class="notes">
        <li>Mixed token estimator: CJK ~1.5 tokens/char; non-CJK ~1 token per 3.6 chars.</li>
        <li>{"1x API-equivalent reference applies local agy-usage-stats rates (Hydrogen $1.5/$0.075/$7.5, Carbon $2.0/$0.10/$10.0, Neon $3.0/$0.15/$15.0, Opus 5.5 $4.0/$0.20/$20.0 per 1M; $0 for local-llm; reference weight only)." if show_cost else "Pure-Token accounting: compares AGY (U+O)/1K steps and Bridge in/out tokens directly without USD price estimates."}</li>
        <li>Synthetic smoke-test events (<code>synthetic=True</code>) are excluded ({int(off.get('excluded_synthetic_events') or 0)} excluded).</li>
        <li>Zero-CDN self-contained HTML; personal emails, host paths, and emojis are stripped from all telemetry and outputs.</li>
      </ul>
    </section>
  </div>
</body>
</html>
"""
    return sanitize_telemetry_text(page)


def refresh_analytics_outputs(
    telemetry_dir: Path,
    *,
    days: int = 14,
    html_out_path: Optional[Path] = None,
    usage_json_path: Optional[Path] = None,
    usage_by_day_md_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Freeze baseline if absent, build report, and atomically write all outputs."""
    t_dir = Path(telemetry_dir).expanduser().resolve()
    t_dir.mkdir(parents=True, exist_ok=True)
    freeze_baseline(
        t_dir,
        usage_json_path=usage_json_path,
        usage_by_day_md_path=usage_by_day_md_path,
        force=False,
    )
    report = build_analytics_report(
        t_dir,
        days=days,
        include_synthetic=False,
        usage_json_path=usage_json_path,
        usage_by_day_md_path=usage_by_day_md_path,
    )

    json_out = t_dir / "latest_report.json"
    md_out = t_dir / "latest_report.md"
    x_out = t_dir / "x_publish_draft.md"
    html_target = (
        Path(html_out_path).expanduser().resolve()
        if html_out_path is not None
        else DEFAULT_HTML_OUT_PATH.expanduser().resolve()
    )

    _atomic_write_json(json_out, report)
    _atomic_write_text(md_out, render_markdown(report))
    _atomic_write_text(x_out, render_x_thread(report))
    _atomic_write_text(html_target, render_html_dashboard(report))

    return {
        "ok": True,
        "baseline_date": report.get("baseline_date"),
        "comparison_status": report.get("comparison_status"),
        "outputs": {
            "latest_report_json": str(json_out),
            "latest_report_md": str(md_out),
            "x_publish_draft_md": str(x_out),
            "html_dashboard": str(html_target),
        },
        "report": report,
    }
