#!/usr/bin/env python3
"""Telemetry, Before/After AGY token-saving attribution, and X/HTML exporters.

All persisted telemetry, frozen baselines, reports, X thread drafts, and HTML
dashboards strictly strip personal emails and local host paths (/home/, /public/,
/tmp/) and contain zero emojis.
"""

from __future__ import annotations

import fcntl
import html
import json
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

ANALYTICS_VERSION = "1.0.0"

DEFAULT_BRIDGE_ROOT = Path("~/.local/share/agy-gemini-bridge/bridge_work")
DEFAULT_USAGE_JSON_PATH = Path("~/.gemini/antigravity-cli/usage_stats_latest.json")
DEFAULT_USAGE_BY_DAY_MD_PATH = Path("~/.gemini/antigravity-cli/usage_stats_by_day_latest.md")
DEFAULT_HTML_OUT_PATH = Path(
    "~/.gemini/antigravity-cli/delivery_reports/agy_bridge_analytics_latest.html"
)

# Local agy-usage-stats pricing rates (USD per 1M tokens):
# (uncached_input, cache_read_input, output)
PRICING_RATES_PER_1M: Dict[str, Dict[str, float]] = {
    "hydrogen": {
        "uncached_input": 1.5,
        "cache_read_input": 0.075,
        "output": 7.5,
    },
    "neon": {
        "uncached_input": 3.0,
        "cache_read_input": 0.15,
        "output": 15.0,
    },
}

MULTI_TURN_REUSE_FACTOR = 4.0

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


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _local_today_str() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d")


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


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise


def _atomic_write_json(path: Path, payload: Any) -> None:
    _atomic_write_text(path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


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


def resolve_telemetry_dir(bridge_root: Path) -> Path:
    """Resolve the telemetry directory from AGY_BRIDGE_TELEMETRY_DIR or bridge_root."""
    env_val = os.environ.get("AGY_BRIDGE_TELEMETRY_DIR", "").strip()
    if env_val:
        return Path(env_val).expanduser().resolve()
    root_path = Path(bridge_root).expanduser().resolve()
    return root_path.parent / "telemetry"


def _compute_cost_equivalents(direct_tokens_saved: int) -> Dict[str, float]:
    """Compute 1x (direct uncached) and 4x (1 uncached + 3 cache_read turns) USD equivalents."""
    tokens_m = max(0, int(direct_tokens_saved)) / 1_000_000.0
    h_rates = PRICING_RATES_PER_1M["hydrogen"]
    n_rates = PRICING_RATES_PER_1M["neon"]
    return {
        "hydrogen_equiv_usd_1x": round(tokens_m * h_rates["uncached_input"], 6),
        "hydrogen_equiv_usd_4x": round(
            tokens_m * (h_rates["uncached_input"] + 3.0 * h_rates["cache_read_input"]),
            6,
        ),
        "neon_equiv_usd_1x": round(tokens_m * n_rates["uncached_input"], 6),
        "neon_equiv_usd_4x": round(
            tokens_m * (n_rates["uncached_input"] + 3.0 * n_rates["cache_read_input"]),
            6,
        ),
    }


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
) -> Dict[str, Any]:
    """Append an anonymized offload telemetry event atomically to offload_events.jsonl."""
    telemetry_dir = resolve_telemetry_dir(bridge_root)
    telemetry_dir.mkdir(parents=True, exist_ok=True)
    events_path = telemetry_dir / "offload_events.jsonl"

    raw_bytes = max(0, int(raw_input_bytes))
    raw_tokens = max(0, int(raw_input_tokens_est))
    condensed_bytes = max(0, int(condensed_result_bytes))
    condensed_tokens = max(0, int(condensed_result_tokens_est))
    lat_s = round(max(0.0, float(latency_s)), 3)

    compression_ratio = (
        round(raw_tokens / max(1, condensed_tokens), 2) if condensed_tokens > 0 else 0.0
    )
    direct_saved = max(0, raw_tokens - condensed_tokens)
    compounded_saved = int(direct_saved * MULTI_TURN_REUSE_FACTOR)
    cost_eq = _compute_cost_equivalents(direct_saved)

    event: Dict[str, Any] = {
        "schema_version": ANALYTICS_VERSION,
        "ts_utc": _utc_now_iso(),
        "date_local": _local_today_str(),
        "event_type": sanitize_telemetry_text(str(event_type).strip()),
        "task_id": sanitize_telemetry_text(str(task_id).strip()),
        "task_type": sanitize_telemetry_text(str(task_type).strip()),
        "repo_name": sanitize_repo_name(repo_name),
        "channel": sanitize_telemetry_text(str(channel).strip()),
        "web_model": sanitize_telemetry_text(str(web_model).strip()),
        "thinking_level": sanitize_telemetry_text(str(thinking_level).strip()),
        "raw_input_bytes": raw_bytes,
        "raw_input_tokens_est": raw_tokens,
        "condensed_result_bytes": condensed_bytes,
        "condensed_result_tokens_est": condensed_tokens,
        "compression_ratio": compression_ratio,
        "direct_tokens_saved_est": direct_saved,
        "compounded_tokens_saved_est": compounded_saved,
        "reuse_multiplier": MULTI_TURN_REUSE_FACTOR,
        "hydrogen_equiv_usd_1x": cost_eq["hydrogen_equiv_usd_1x"],
        "hydrogen_equiv_usd_4x": cost_eq["hydrogen_equiv_usd_4x"],
        "neon_equiv_usd_1x": cost_eq["neon_equiv_usd_1x"],
        "neon_equiv_usd_4x": cost_eq["neon_equiv_usd_4x"],
        "latency_s": lat_s,
        "status": sanitize_telemetry_text(str(status).strip() or "ok"),
        "synthetic": bool(synthetic),
        "note": sanitize_telemetry_text(str(note).strip()),
    }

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


def _read_events(events_path: Path) -> List[Dict[str, Any]]:
    if not events_path.is_file():
        return []
    events: List[Dict[str, Any]] = []
    with open(events_path, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                item = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                events.append(_sanitize_obj(item))
    return events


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

    avg_input = round(total_input / total_steps, 1) if total_steps > 0 else None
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

        raw_bytes = max(int(e.get("raw_input_bytes") or 0) for e in group)
        raw_tokens = max(int(e.get("raw_input_tokens_est") or 0) for e in group)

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
        for e in sorted_group:
            if e.get("channel"):
                channel = str(e["channel"])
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
        compounded_saved = int(direct_saved * MULTI_TURN_REUSE_FACTOR)
        compression_ratio = (
            round(raw_tokens / max(1, condensed_tokens), 2) if condensed_tokens > 0 else 0.0
        )
        cost_eq = _compute_cost_equivalents(direct_saved)

        consolidated.append(
            {
                "task_id": "" if tid.startswith("__anon_") else tid,
                "event_type": str(best.get("event_type") or ""),
                "date_local": date_local or _local_today_str(),
                "task_type": task_type or "unspecified",
                "repo_name": repo_name,
                "channel": channel or "unspecified",
                "web_model": web_model or "unspecified",
                "thinking_level": thinking_level,
                "raw_input_bytes": raw_bytes,
                "raw_input_tokens_est": raw_tokens,
                "condensed_result_bytes": condensed_bytes,
                "condensed_result_tokens_est": condensed_tokens,
                "compression_ratio": compression_ratio,
                "direct_tokens_saved_est": direct_saved,
                "compounded_tokens_saved_est": compounded_saved,
                "hydrogen_equiv_usd_1x": cost_eq["hydrogen_equiv_usd_1x"],
                "hydrogen_equiv_usd_4x": cost_eq["hydrogen_equiv_usd_4x"],
                "neon_equiv_usd_1x": cost_eq["neon_equiv_usd_1x"],
                "neon_equiv_usd_4x": cost_eq["neon_equiv_usd_4x"],
                "latency_s": round(latency_s, 3),
                "status": status,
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
    compounded_saved = sum(int(t["compounded_tokens_saved_est"]) for t in tasks)
    ratios = [float(t["compression_ratio"]) for t in tasks if float(t["compression_ratio"]) > 0]
    avg_ratio = round(sum(ratios) / len(ratios), 2) if ratios else 0.0
    weighted_ratio = (
        round(raw_tokens / max(1, condensed_tokens), 2) if condensed_tokens > 0 else 0.0
    )
    latencies = [float(t["latency_s"]) for t in tasks if float(t["latency_s"]) > 0]
    avg_latency = round(sum(latencies) / len(latencies), 2) if latencies else 0.0
    h_1x = round(sum(float(t["hydrogen_equiv_usd_1x"]) for t in tasks), 4)
    h_4x = round(sum(float(t["hydrogen_equiv_usd_4x"]) for t in tasks), 4)
    n_1x = round(sum(float(t["neon_equiv_usd_1x"]) for t in tasks), 4)
    n_4x = round(sum(float(t["neon_equiv_usd_4x"]) for t in tasks), 4)
    return {
        "tasks": count,
        "raw_input_bytes": raw_bytes,
        "raw_input_tokens_est": raw_tokens,
        "condensed_result_bytes": condensed_bytes,
        "condensed_result_tokens_est": condensed_tokens,
        "direct_tokens_saved_est": direct_saved,
        "compounded_tokens_saved_est": compounded_saved,
        "avg_compression_ratio": avg_ratio,
        "weighted_compression_ratio": weighted_ratio,
        "avg_latency_s": avg_latency,
        "hydrogen_equiv_usd_1x": h_1x,
        "hydrogen_equiv_usd_4x": h_4x,
        "neon_equiv_usd_1x": n_1x,
        "neon_equiv_usd_4x": n_4x,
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


def build_analytics_report(
    telemetry_dir: Path,
    *,
    days: int = 14,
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

    window_daily_rows = [r for r in all_daily_rows if str(r["date"]) >= cutoff_date_str]
    window_events = [
        e for e in filtered_events
        if not e.get("date_local") or str(e["date_local"]) >= cutoff_date_str
    ]

    realized_tasks, pending_pack_only = _deduplicate_task_events(
        window_events,
        include_uncollected=include_uncollected,
    )
    offload_totals = _aggregate_task_bucket(realized_tasks)
    offload_summary: Dict[str, Any] = {
        "raw_event_count": len(window_events),
        "excluded_synthetic_events": 0 if include_synthetic else synthetic_count,
        "include_synthetic": bool(include_synthetic),
        "unique_completed_tasks": offload_totals["tasks"],
        "pending_pack_tasks": pending_pack_only,
        **offload_totals,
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

    report: Dict[str, Any] = {
        "schema_version": ANALYTICS_VERSION,
        "generated_at_utc": _utc_now_iso(),
        "window_days": window_days,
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
        "methodology": {
            "token_estimator": "CJK chars ~1.5 tokens/char; non-CJK ~1 token per 3.6 chars (min 1 if non-empty).",
            "multi_turn_reuse_factor": MULTI_TURN_REUSE_FACTOR,
            "pricing_rates_per_1m_usd": PRICING_RATES_PER_1M,
            "cost_formula_1x": "direct_tokens_saved_est * uncached_input_rate / 1e6",
            "cost_formula_4x": "direct_tokens_saved_est * (uncached_input_rate + 3 * cache_read_input_rate) / 1e6",
            "synthetic_exclusion": "synthetic=True events are excluded by default.",
            "deduplication": "Multi-stage lifecycle events (pack/relay/submit/collect) are consolidated per task_id.",
        },
    }
    return _sanitize_obj(report)


def _fmt_int(val: Optional[float]) -> str:
    if val is None:
        return "N/A"
    return f"{int(round(val)):,}"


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


def render_markdown(report: Dict[str, Any]) -> str:
    """Render an anonymized, emoji-free Markdown analytics report."""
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
        f"| API Equiv Cost (Baseline Window) | {_fmt_usd(b_sum.get('est_cost_usd'))} |",
        f"| Cache-Drop Waste (API Equiv) | {_fmt_usd(b_sum.get('cache_drop_waste_usd'))} |",
        "",
        "## 2. Before vs After AGY Comparison",
        "",
        "| Metric | Pre-Bridge (`<= baseline_date`) | Post-Bridge (`> baseline_date`) | Delta |",
        "| :--- | ---: | ---: | ---: |",
        f"| Measured Days | {_fmt_int(pre.get('days_count'))} | {_fmt_int(post.get('days_count'))} | -- |",
        f"| Total Steps | {_fmt_int(pre.get('total_steps'))} | {_fmt_int(post.get('total_steps'))} | -- |",
        f"| Avg Input / Step | {_fmt_tokens_compact(pre.get('avg_input_per_step'))} | {_fmt_tokens_compact(post.get('avg_input_per_step'))} | {_fmt_signed_pct(deltas.get('avg_input_per_step_pct_change'))} |",
        f"| Avg Daily API-Equiv Cost | {_fmt_usd(pre.get('avg_daily_cost_usd'))} | {_fmt_usd(post.get('avg_daily_cost_usd'))} | {_fmt_signed_pct(deltas.get('avg_daily_cost_pct_change'))} |",
        f"| Cache Hit Rate | {_fmt_pct(pre.get('cache_hit_rate_pct'))} | {_fmt_pct(post.get('cache_hit_rate_pct'))} | {_fmt_signed_pp(deltas.get('cache_hit_rate_delta_pct_pts'))} |",
        f"| Mid-Session Cache-Drop Rate | {_fmt_pct(pre.get('mid_zero_rate_pct'))} | {_fmt_pct(post.get('mid_zero_rate_pct'))} | {_fmt_signed_pp(deltas.get('mid_zero_rate_delta_pct_pts'))} |",
        "",
        "## 3. Offloaded Task Attribution (Non-Synthetic)",
        "",
        f"- **Completed Unique Tasks**: `{off.get('unique_completed_tasks', 0)}` (Pending pack-only: `{off.get('pending_pack_tasks', 0)}`, Raw events: `{off.get('raw_event_count', 0)}`, Excluded synthetic events: `{off.get('excluded_synthetic_events', 0)}`)",
        f"- **Raw Context Offloaded**: `{_fmt_int(off.get('raw_input_tokens_est'))}` tokens ({_fmt_tokens_compact(off.get('raw_input_tokens_est'))})",
        f"- **Condensed Summary Returned**: `{_fmt_int(off.get('condensed_result_tokens_est'))}` tokens ({_fmt_tokens_compact(off.get('condensed_result_tokens_est'))})",
        f"- **Direct Tokens Saved (1x)**: `{_fmt_int(off.get('direct_tokens_saved_est'))}` tokens ({_fmt_tokens_compact(off.get('direct_tokens_saved_est'))})",
        f"- **Compounded Tokens Saved (4.0x multi-turn reuse)**: `{_fmt_int(off.get('compounded_tokens_saved_est'))}` tokens ({_fmt_tokens_compact(off.get('compounded_tokens_saved_est'))})",
        f"- **Weighted Compression Ratio**: `{off.get('weighted_compression_ratio', 0.0):.2f}x` (Mean per-task: `{off.get('avg_compression_ratio', 0.0):.2f}x`)",
        f"- **Hydrogen API Equiv Saved**: `{_fmt_usd(off.get('hydrogen_equiv_usd_1x'), 4)}` (1x uncached) / `{_fmt_usd(off.get('hydrogen_equiv_usd_4x'), 4)}` (4x: 1 uncached + 3 cache-read)",
        f"- **Neon API Equiv Saved**: `{_fmt_usd(off.get('neon_equiv_usd_1x'), 4)}` (1x uncached) / `{_fmt_usd(off.get('neon_equiv_usd_4x'), 4)}` (4x: 1 uncached + 3 cache-read)",
        "",
        "### Breakdown by Channel",
        "",
        "| Channel | Tasks | Raw Tokens | Condensed | Direct Saved | 4.0x Compounded | Ratio | Hydrogen 4x USD | Neon 4x USD |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]

    by_channel = off.get("by_channel") or {}
    if by_channel:
        for ch, stats in by_channel.items():
            lines.append(
                f"| `{ch}` | {stats['tasks']} | {_fmt_tokens_compact(stats['raw_input_tokens_est'])} | "
                f"{_fmt_tokens_compact(stats['condensed_result_tokens_est'])} | "
                f"{_fmt_tokens_compact(stats['direct_tokens_saved_est'])} | "
                f"{_fmt_tokens_compact(stats['compounded_tokens_saved_est'])} | "
                f"{stats['weighted_compression_ratio']:.2f}x | "
                f"{_fmt_usd(stats['hydrogen_equiv_usd_4x'], 4)} | "
                f"{_fmt_usd(stats['neon_equiv_usd_4x'], 4)} |"
            )
    else:
        lines.append("| `(none yet)` | 0 | 0 | 0 | 0 | 0 | 0.00x | $0.0000 | $0.0000 |")

    lines.extend(
        [
            "",
            "### Breakdown by Task Type & Web Model",
            "",
            "| Dimension | Name | Tasks | Direct Saved | 4.0x Compounded | Ratio | Avg Latency |",
            "| :--- | :--- | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    by_type = off.get("by_task_type") or {}
    by_model = off.get("by_web_model") or {}
    if not by_type and not by_model:
        lines.append("| task_type | `(none yet)` | 0 | 0 | 0 | 0.00x | 0.00s |")
    else:
        for tname, stats in by_type.items():
            lines.append(
                f"| task_type | `{tname}` | {stats['tasks']} | {_fmt_tokens_compact(stats['direct_tokens_saved_est'])} | "
                f"{_fmt_tokens_compact(stats['compounded_tokens_saved_est'])} | "
                f"{stats['weighted_compression_ratio']:.2f}x | {stats['avg_latency_s']:.2f}s |"
            )
        for mname, stats in by_model.items():
            lines.append(
                f"| web_model | `{mname}` | {stats['tasks']} | {_fmt_tokens_compact(stats['direct_tokens_saved_est'])} | "
                f"{_fmt_tokens_compact(stats['compounded_tokens_saved_est'])} | "
                f"{stats['weighted_compression_ratio']:.2f}x | {stats['avg_latency_s']:.2f}s |"
            )

    lines.extend(
        [
            "",
            "## 4. Transparent Methodology & Privacy",
            "",
            "- **Token Estimator**: Mixed CJK + code estimator (`~1.5` tokens/CJK char, `~1` token per `3.6` non-CJK chars).",
            "- **Multi-Turn Attribution**: Direct savings `1x = max(0, raw_tokens - condensed_tokens)`; `4.0x` compounded token reuse models 1 uncached prefill + 3 cached reads at `agy-usage-stats` rates (`hydrogen` `$1.5/$0.075/$7.5` per 1M, `neon` `$3.0/$0.15/$15.0` per 1M).",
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
    comp_tok = _fmt_tokens_compact(off.get("compounded_tokens_saved_est"))
    ratio = f"{float(off.get('weighted_compression_ratio') or 0.0):.1f}x"
    h4 = _fmt_usd(off.get("hydrogen_equiv_usd_4x"), 2)
    n4 = _fmt_usd(off.get("neon_equiv_usd_4x"), 2)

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
        f"3/5 已完成 {tasks_n} 次真实卸载任务：原始注入 {raw_tok} Tokens，回流精炼结论仅 {cond_tok}（加权压缩比 {ratio}）。单轮直接节省 {direct_tok}，按 4.0x 多轮复用（1 次未命中 + 3 次缓存读取）折算累计节省 {comp_tok} Tokens（等效 Hydrogen {h4} / Neon {n4}）。",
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
        f"3/5 Measured offload attribution across {tasks_n} real task(s): {raw_tok} raw tokens -> {cond_tok} condensed ({ratio} compression). Direct savings: {direct_tok} tokens; 4.0x multi-turn cache-aware reuse: {comp_tok} tokens ({h4} Hydrogen / {n4} Neon API-equiv).",
        "",
        f"4/5 Channel mix & methodology: {ch_line_en}. Mixed CJK/code estimator (~1.5 tok/CJK char, ~3.6 chars/tok non-CJK), 4x pricing = 1 uncached + 3 cache-read turns, and synthetic smoke tests are excluded by default.",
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
    pad_l, pad_r, pad_t, pad_b = 120, 140, 22, 18
    height = pad_t + pad_b + row_h * len(items)
    plot_w = width - pad_l - pad_r
    max_comp = max(max(int(st.get("compounded_tokens_saved_est") or 0) for _, st in items), 1)

    parts: List[str] = [
        f'<svg viewBox="0 0 {width} {height}" width="100%" height="{height}" '
        'role="img" aria-label="Offload token savings by channel chart">',
        f'<rect x="0" y="0" width="{width}" height="{height}" rx="10" fill="#ffffff" stroke="#e2e8f0"/>',
    ]

    for idx, (ch, st) in enumerate(items):
        y = pad_t + idx * row_h
        direct = int(st.get("direct_tokens_saved_est") or 0)
        comp = int(st.get("compounded_tokens_saved_est") or 0)
        w_comp = (comp / max_comp) * plot_w
        w_dir = (direct / max_comp) * plot_w
        parts.append(
            f'<text x="{pad_l - 10}" y="{y + 18}" text-anchor="end" fill="#0f172a" '
            f'font-size="12" font-weight="600" font-family="ui-monospace,monospace">{html.escape(ch)}</text>'
        )
        parts.append(
            f'<rect x="{pad_l}" y="{y + 5}" width="{max(2.0, w_comp):.1f}" height="20" rx="4" '
            'fill="#bae6fd"><title>4.0x compounded savings</title></rect>'
        )
        parts.append(
            f'<rect x="{pad_l}" y="{y + 5}" width="{max(2.0, w_dir):.1f}" height="20" rx="4" '
            'fill="#0284c7"><title>1x direct savings</title></rect>'
        )
        label_txt = f"{_fmt_tokens_compact(direct)} / 4x {_fmt_tokens_compact(comp)} ({st['tasks']}t)"
        parts.append(
            f'<text x="{pad_l + max(2.0, w_comp) + 8:.1f}" y="{y + 19}" fill="#334155" '
            f'font-size="11" font-family="ui-monospace,monospace">{html.escape(label_txt)}</text>'
        )

    parts.append("</svg>")
    return "".join(parts)


def render_html_dashboard(report: Dict[str, Any]) -> str:
    """Render a self-contained Zero-CDN HTML dashboard with inline SVG charts."""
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
    svg_cost = _svg_daily_cost_chart(series, baseline_date)
    svg_channel = _svg_channel_savings_chart(off.get("by_channel") or {})

    channel_rows_html: List[str] = []
    for ch, st in (off.get("by_channel") or {}).items():
        channel_rows_html.append(
            "<tr>"
            f"<td><code>{html.escape(ch)}</code></td>"
            f"<td class='num'>{st['tasks']}</td>"
            f"<td class='num'>{_fmt_tokens_compact(st['raw_input_tokens_est'])}</td>"
            f"<td class='num'>{_fmt_tokens_compact(st['condensed_result_tokens_est'])}</td>"
            f"<td class='num'>{_fmt_tokens_compact(st['direct_tokens_saved_est'])}</td>"
            f"<td class='num'>{_fmt_tokens_compact(st['compounded_tokens_saved_est'])}</td>"
            f"<td class='num'>{st['weighted_compression_ratio']:.2f}x</td>"
            f"<td class='num'>{_fmt_usd(st['hydrogen_equiv_usd_4x'], 4)}</td>"
            f"<td class='num'>{_fmt_usd(st['neon_equiv_usd_4x'], 4)}</td>"
            "</tr>"
        )
    if not channel_rows_html:
        channel_rows_html.append(
            "<tr><td colspan='9' class='muted'>No non-synthetic offload events recorded yet.</td></tr>"
        )

    post_avg_display = (
        _fmt_tokens_compact(post.get("avg_input_per_step"))
        if int(post.get("days_count") or 0) > 0
        else "Pending (&gt;=1d)"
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
        <div class="kpi-label">Offload Direct / 4.0x Saved</div>
        <div class="kpi-val">{html.escape(_fmt_tokens_compact(off.get('direct_tokens_saved_est')))} / {html.escape(_fmt_tokens_compact(off.get('compounded_tokens_saved_est')))}</div>
        <div class="kpi-sub">{int(off.get('unique_completed_tasks') or 0)} real task(s) | Ratio {float(off.get('weighted_compression_ratio') or 0.0):.2f}x</div>
      </div>
      <div class="card">
        <div class="kpi-label">API-Equiv Saved (4x H / N)</div>
        <div class="kpi-val">{html.escape(_fmt_usd(off.get('hydrogen_equiv_usd_4x'), 2))} / {html.escape(_fmt_usd(off.get('neon_equiv_usd_4x'), 2))}</div>
        <div class="kpi-sub">1x uncached: {html.escape(_fmt_usd(off.get('hydrogen_equiv_usd_1x'), 2))} H / {html.escape(_fmt_usd(off.get('neon_equiv_usd_1x'), 2))} N</div>
      </div>
    </section>

    <section class="card chart-card">
      <h2>Daily Avg Input Tokens / Step (Pre-Bridge vs Post-Bridge)</h2>
      {svg_input}
    </section>

    <section class="card chart-card">
      <h2>Daily AGY API-Equivalent Cost (USD)</h2>
      {svg_cost}
    </section>

    <section class="card chart-card">
      <h2>Offload Token Savings by Channel (Direct 1x vs 4.0x Multi-Turn)</h2>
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
          <tr><td>Avg Daily Cost</td><td class="num">{html.escape(_fmt_usd(pre.get('avg_daily_cost_usd')))}</td><td class="num">{html.escape(_fmt_usd(post.get('avg_daily_cost_usd')))}</td><td class="num">{html.escape(_fmt_signed_pct(deltas.get('avg_daily_cost_pct_change')))}</td></tr>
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
            <th class="num">Direct 1x</th><th class="num">Compounded 4x</th><th class="num">Ratio</th>
            <th class="num">Hydrogen 4x</th><th class="num">Neon 4x</th>
          </tr>
        </thead>
        <tbody>
          {"".join(channel_rows_html)}
        </tbody>
      </table>
    </section>

    <section class="card">
      <h2>Methodology &amp; Privacy Guarantees</h2>
      <ul class="notes">
        <li>Mixed token estimator: CJK ~1.5 tokens/char; non-CJK ~1 token per 3.6 chars.</li>
        <li>4.0x multi-turn attribution models 1 uncached prefill + 3 cached reads at local agy-usage-stats rates (Hydrogen $1.5/$0.075/$7.5, Neon $3.0/$0.15/$15.0 per 1M).</li>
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
