#!/usr/bin/env python3
"""Telemetry, Before/After AGY token-saving attribution, and X/HTML exporters.

All persisted telemetry, frozen baselines, reports, X thread drafts, and HTML
dashboards strip personal emails and local host paths and contain zero emojis.
"""
from __future__ import annotations

import base64, collections, contextlib, functools, hashlib, html, json, math, os, re, stat, zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

fcntl = None  # type: ignore[assignment]
with contextlib.suppress(ImportError):
    import fcntl  # type: ignore[no-redef]

from _bridge_util import (
    _atomic_write_json, _atomic_write_text, _fmt_int, _local_today_str, _parse_iso_epoch,
    _resolve_funnel_max_archives, _resolve_funnel_max_bytes, _rotate_funnel_if_needed,
    _utc_now_iso, classify_task_scenario as _classify_analytics_scenario, uuid4_str,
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
_M4 = ("hydrogen", "carbon", "neon", "opus_5_5")
_PRICING_ALIASES = {"gemini-4-hydrogen": "hydrogen", "gemini-4-carbon": "carbon", "gemini-4-neon": "neon", "claude-opus-5-5": "opus_5_5", "opus-5-5": "opus_5_5"}
_EQUIV_KEYS = ("api_equiv_cost_usd", "hydrogen_equiv_usd_1x", "carbon_equiv_usd_1x", "neon_equiv_usd_1x", "opus_equiv_usd_1x")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_HOST_PFX = r"(?:/home|/public|/tmp|/Users|/root|/var|/opt|/mnt|/run/user)"
_HOST_PATH_RE = re.compile(rf"(?:{_HOST_PFX}|~)(?:/[^\s\"'`<>|;,)\]]*)+/?|{_HOST_PFX}/?")
_REPO_PFX_RE = re.compile(r"^(?:/home/[^/]+|/Users/[^/]+|/run/user/[^/]+|/root|/public|/tmp|/var|/opt|/mnt|~)(?:/|$)")
_CJK_RE = re.compile(r"[\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]")
_EMOJI_RE = re.compile("[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF\U0000FE0F]", flags=re.UNICODE)
_DATE_RE, _JSON_DECODE = re.compile(r"^\d{4}-\d{2}-\d{2}$"), json.JSONDecoder().decode

_STAGE_PRIO = {"consume": 5, "collect": 4, "submit": 3, "relay": 2, "pack": 1}
_RUN_PRIO = {"complete": 4, "ok": 4, "partial": 3, "error": 2, "start": 1, "queued": 1}
READINESS_MIN_COVERAGE_DAYS, READINESS_MIN_ACTIVE_DAYS, READINESS_MIN_ELIGIBLE, READINESS_MIN_WOULD_DENY = 14, 7, 100, 30
READINESS_MAX_UNKNOWN_WIDTH_RATE, READINESS_MIN_MATURED_EPISODES, READINESS_MIN_COLLECTION_RATE = 0.01, 30, 0.98
READINESS_MIN_APPLICABLE_AUDITS, READINESS_MAX_UNCOLLECTED_RATE, BRIDGE_MATURE_SECONDS = 30, 0.02, 120.0
DEFAULT_FUNNEL_MAX_BYTES, DEFAULT_FUNNEL_MAX_ARCHIVES = 15 * 1024 * 1024, 5

_SAN_TRIGS = ("@", "/home", "/Users", "/public", "/tmp", "/root", "/var", "/opt", "/mnt", "/run/user", "~/", "\\u", "\\/")
_SAN_TRIG_RE = re.compile(r"@|/home|/Users|/public|/tmp|/root|/var|/opt|/mnt|/run/user|~/|\\u|\\/")
_CANON_REASONS, _CANON_ROLES = ("read-budget", "heavy", "everyday", "near_miss"), ("4 Neon", "4 Hydrogen", "4 Carbon")
_RB_REASONS = frozenset({"large_file_budget_reached", "cumulative_budget_soft", "cumulative_budget_reached", "read-budget", "read_budget"})
_USAGE_RB_REASONS = frozenset({"large_file_budget_reached", "cumulative_budget_soft", "cumulative_budget_reached"})
_TRIG_ACTS, _LOCAL_CH = frozenset({"nudge", "would_deny", "deny"}), frozenset({"local-llm", "local_llm"})
_WEB_MAP = {"neon\n\u9ad8": "4 Neon", "neon": "4 Neon", "4 neon": "4 Neon", "hydrogen\n\u9ad8": "4 Hydrogen", "hydrogen": "4 Hydrogen", "4 hydrogen": "4 Hydrogen", "carbon\n\u4f4e": "4 Carbon", "carbon": "4 Carbon", "4 carbon": "4 Carbon", "\u81ea\u52a8": "auto", "auto": "auto"}
_SP_RAW_EVS = frozenset(("unknown_width", "prompt_nudge", "would_deny", "deny", "bridge_started", "bridge_collected", "bridge_run", "guard_decision", "soft_nudge", "stop_audit"))
_SP_UETS = frozenset(("guard_decision", "bridge_started", "bridge_collected", "stop_audit"))
_SP_KEEP = frozenset(("event", "event_type", "ts", "ts_utc", "event_id", "decision_id", "last_decision_id", "trigger_id", "task_id", "audit_id", "episode_id", "mode", "policy_version", "date_local", "session_hash", "session_key", "conversation_hash", "candidate", "eligible", "unknown_width", "action", "reason", "intent_tier", "intent_score", "bg_skip_reason", "role", "role_label", "recommended_model", "model", "web_model", "status", "result", "suppressed_count", "background_dispatched", "schema_version", "agy_session_id", "cache_epoch_id", "job_id", "file_sha", "file_shas", "artifact_content_sha256", "digest_key", "digest_keys", "source_kind", "result_path", "result_paths", "task_ids", "tier0_count", "cached_count", "cached", "tier", "digest_tier", "source", "kind"))
_SA_RES_IDX = {"collected": 0, "pack_or_relay_uncollected": 1, "background_in_flight": 2, "not_applicable": 3}
_SW_EV_IDX = {"swarm_s1_injected": 0, "swarm_digest_predispatched": 3, "readonly_role_redirected": 4, "m1_failopen_retry": 5, "subagent_denied_to_bridge": 6, "b8_stale_reset": 7}
_INT_OPT = frozenset(("elapsed_ms", "local_llm_tokens_est", "account_index", "cascade_hops", "reingest_saved_tokens_est", "slot_id", "queue_wait_ms"))
_BR_OPT = ("trigger_id", "decision_id", "task_id", "channel", "note", "pool", "preset", "caller_kind", "source", "root_session_hash", "worker_session_hash", "elapsed_ms", "local_llm_tokens_est", "account_index", "cascade_hops", "reingest_saved_tokens_est", "slot_id", "queue_wait_ms")
_EV_OPT = ("pool", "preset", "caller_kind", "source", "root_session_hash", "worker_session_hash", "local_llm_tokens_est", "account_index", "cascade_hops", "reingest_saved_tokens_est", "slot_id", "queue_wait_ms", "digest_cache_hit", "coalesced_waiter", "via_uds_cli", "warm_pool", "consumed_by_agy", "agy_session_id", "cache_epoch_id", "artifact_content_sha256", "consumed_ts_utc", "digest_key")
_TASK_STR = ("web_model", "thinking_level", "task_type", "date_local", "pool", "preset", "caller_kind", "source", "session_hash", "root_session_hash", "worker_session_hash", "agy_session_id", "cache_epoch_id", "artifact_content_sha256", "consumed_ts_utc", "digest_key")
# Keep these optional on legacy rows; read_range is structured, never stringified.
_READ_KEYS = ("trace_id", "attempt_id", "file_hash", "episode_id", "read_range", "raw_bytes", "total_lines", "event_id")
_READ_EVENTS = frozenset(("zero_step_read_overwritten", "zero_step_read_reread", "read_observed"))
_READ_CACHE_REV = 4  # Rebuild day projections with bridge_run decision_id episode correlation.
_WAVE15A_EVENTS = frozenset({
    "worker_cli_canary_served", "worker_cli_canary_queued", "worker_cli_canary_started",
    "worker_cli_canary_completed", "worker_cli_canary_failed", "worker_cli_canary_evaluation",
    "scope_violation", "false_truncation", "worker_cli_canary_reread",
    "bridge_run", "bridge_started", "bridge_collected", "bridge_queued", "bridge_completed",
    "sidecar_queued", "sidecar_started", "sidecar_completed", "digest_expired", "digest_redo",
    "queue_wait", "generation_incomplete", "completed_unconsumed", "expired_redo",
})
_WAVE15A_KEYS = (
    "via_worker_cli", "permission_scope", "file_sha256", "is_wide", "synthetic",
    "planned", "planned_reread", "intent", "false_truncation", "scope_violation",
    "read_input_tokens_before", "read_input_tokens_after", "edit_accepted_before",
    "edit_accepted_after", "queue_wait_ms", "latency_s", "consumed_ts_utc",
)
_TASK_INT, _TASK_BOOL = ("cascade_hops", "reingest_saved_tokens_est", "local_llm_tokens_est"), ("digest_cache_hit", "coalesced_waiter", "via_uds_cli", "warm_pool")
_ZERO_BDAY = {"tasks": 0, "bridge_input_tokens_est": 0, "bridge_output_tokens_est": 0, "bridge_total_tokens_est": 0, "direct_tokens_saved_est": 0, "avg_input_per_task": 0.0, "compression_ratio": 0.0, "api_equiv_cost_usd": 0.0, "triggers": 0, "followed": 0}
_ZERO_BKT = {"n": 0, "leg": 0, "gd_n": 0, "cand": 0, "elig": 0, "inelig": 0, "nm": 0, "ov": 0, "leg_gd": 0, "leg_ov": 0, "sn": 0, "sa": [0, 0, 0, 0, 0], "ts0": "", "ts1": "", "rts1": ""}
_PRICING_NOTE = "1x API-equivalent reference uses agy-usage-stats rates (Hydrogen $1.5/$0.075/$7.5, Carbon $2.0/$0.10/$10.0, Neon $3.0/$0.15/$15.0, Opus 5.5 $4.0/$0.20/$20.0 per 1M; $0 for local-llm; reference weight only)."
_HTML_CSS = ":root{--bg:#f1f5f9;--card:#fff;--ink:#0f172a;--muted:#475569;--bd:#cbd5e1}*{box-sizing:border-box}body{margin:0;padding:24px;background:var(--bg);color:var(--ink);font-family:system-ui,sans-serif}.wrap{max-width:1120px;margin:0 auto}.banner{padding:12px 16px;border-radius:8px;border-left:4px solid #d97706;background:#fef3c7;margin-bottom:20px}.banner-ok{border-color:#16a34a;background:#dcfce7}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:14px;margin-bottom:20px}.card{background:var(--card);border:1px solid var(--bd);border-radius:10px;padding:16px;margin-bottom:18px}.kpi-val{font-size:1.5rem;font-weight:700;font-family:monospace}table{width:100%;border-collapse:collapse;font-size:.88rem}th,td{padding:8px 10px;border-bottom:1px solid #e2e8f0;text-align:left}.num{text-align:right;font-family:monospace}.muted{color:var(--muted);text-align:center}"
_MD_TPL = "# AGY <-> Gemini Bridge Report (v{ver})\n\n- **Generated**: `{gen}` | **Baseline**: `{b_date}` (frozen={b_frozen}) | **Window**: `{cutoff}..{anchor}` ({w_days}d)\n- **Status**: `{st_code}` -- {banner}\n\n## 1. Frozen Pre-Bridge AGY Baseline\n\n{base_tbl}\n\n## 2. Before vs After AGY Comparison\n\n{ba_tbl}\n\n## 3. Offloaded Task Attribution (Pure Tokens)\n\n{off_bullets}{cost_line}\n\n### By Channel\n\n{ch_tbl}\n\n### By Task Type & Web Model\n\n{dim_tbl}{caller_sec}\n\n## 4. Guard Funnel & Readiness\n\n- **Readiness**: `{gf_st}` (policy=`{gf_pv}`, cov=`{gf_cov}d`, active=`{gf_act}d`, phys={gf_phys}, uniq={gf_uniq})\n\n{gf_tbl}\n\n- **Reasons**: {reasons} | **Roles**: {roles}\n- **Background Skip Reasons**: {skips}{chk_sec}\n\n## 5. Methodology & Privacy\n\n- **Accounting**: {meth} Synthetic excluded; PII/paths/emojis stripped.\n"
_X_TPL = "# X / Twitter Thread (CN & EN)\n\n- Generated: `{gen}` | `{sample}`\n> {ban}\n\n## 中文版 Thread\n1/5 {t1}\n2/5 脱敏总线卸载至隔离网页池、云端与本地4B。\n3/5 {t3}\n4/5 {ch}\n5/5 {ba}\n\n## English Thread\n1/5 {t1}\n2/5 Offload heavy reads via secret-redacted relay + local 4B (0 cloud tokens).\n3/5 {t3}\n4/5 Channels: {ch}. synthetic=True isolated.\n5/5 {ba}\n"
_HTML_TPL = '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8" /><title>AGY-Gemini Bridge v{ver}</title><style>{css}</style></head><body><div class="wrap"><h1>AGY &lt;-&gt; Gemini Bridge Dashboard (v{ver})</h1><div class="banner {ban_cls}"><strong>[{st_code}]:</strong> {banner}</div>{kpis}{sec_in}{sec_cost}{sec_ch}{sec_ba}{sec_ch_t}<section class="card"><h2>Guard Funnel &amp; Readiness</h2><div class="banner {gf_cls}"><strong>Readiness [{gf_st}]:</strong> Policy <code>{gf_pv}</code></div>{gf_kpis}{md_t}<br />{ck_t}</section><section class="card"><h2>Methodology</h2>{meth}</section></div></body></html>'
_METH_BASE = {"token_estimator": "CJK ~1.5 tok/char; ASCII ~1 tok/3.6 chars.", "primary_metric": "Pure Tokens: AGY (U+O)/1k steps + Bridge diverted.", "synthetic_exclusion": "synthetic=True excluded.", "deduplication": "Multi-stage lifecycle events consolidated per task_id."}

_FUNNEL_CACHE_FILE, _FUNNEL_BUCKETS_FILE, _FUNNEL_ROWS_FILE = ".guard_funnel_cache.v1.json", ".guard_funnel_cache.v1.buckets.json", ".guard_funnel_cache.v1.rows.json"
_FUNNEL_CACHE_VERSION, _FUNNEL_SNAPSHOT_LIMIT = 8, 16
_CACHES: dict = {k: {} for k in ("snap", "uday", "ev", "off", "json", "price", "md")}
_VALID_DATES: set = set()
_DEFAULT_TOMBSTONES: set = {"handoff_conv-test-1234"}

_s = lambda d, k, default="": str(d.get(k) or default).strip()
_gi = lambda d, k: int(d.get(k) or 0)
_stext = lambda v: sanitize_telemetry_text(str(v or "").strip())
_ev_ep = lambda ev: next((ep for k in ("ts_utc", "ts") if (v := ev.get(k)) and (ep := _parse_iso_epoch(str(v))) is not None), None)
def _udate(ev):
    if _is_date(d := _s(ev, "date_local")):
        return d
    if (dt := _parse_ts(_s(ev, "ts_utc") or _s(ev, "ts"))) is not None:
        return dt.astimezone().strftime("%Y-%m-%d")
    return next((v[:10] for k in ("date_local", "ts_utc", "ts") if len(v := _s(ev, k)) >= 10), "")
def _role(ev):
    for k in ("role", "role_label", "recommended_model", "model", "web_model"):
        v = ev.get(k)
        if v:
            vs = v.strip() if type(v) is str else str(v).strip()
            if vs:
                return normalize_role_label(vs)
    return None

def _to_int(v):
    if v is None or isinstance(v, bool): return None
    with contextlib.suppress(TypeError, ValueError): return int(v)
    return None

def _cset(name, key, val, cap=32):
    c = _CACHES[name]
    if len(c) >= cap: c.clear()
    c[key] = val
    return val

def _stat_sig(path: Path):
    with contextlib.suppress(OSError):
        st = path.stat()
        return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
    return None

def _is_date(s):
    if type(s) is not str or len(s) != 10: return False
    if s in _VALID_DATES: return True
    if _DATE_RE.match(s):
        if len(_VALID_DATES) < 1024: _VALID_DATES.add(s)
        return True
    return False

def _is_pytest_prod(target: Path):
    if not os.environ.get("PYTEST_CURRENT_TEST"): return False
    with contextlib.suppress(OSError):
        prod = (Path.home() / ".local" / "share" / "agy-gemini-bridge" / "telemetry").resolve()
        res = target.expanduser().resolve()
        return res == prod or prod in res.parents
    return False

def _window_bounds(dates, days, fallback=None):
    fb, ds = fallback or _local_today_str(), [d for d in dates if d]
    anc, w_days = (max(ds) if ds else fb), max(1, int(days))
    try: dt = datetime.strptime(anc, "%Y-%m-%d").date()
    except ValueError: dt, anc = (d := datetime.strptime(fb, "%Y-%m-%d").date()), d.strftime("%Y-%m-%d")
    return anc, (dt - timedelta(days=w_days - 1)).strftime("%Y-%m-%d"), w_days

def sanitize_telemetry_text(text: str) -> str:
    """Strip personal emails, host paths, and emojis."""
    return _EMOJI_RE.sub("", _HOST_PATH_RE.sub("[REDACTED_PATH]", _EMAIL_RE.sub("[REDACTED_EMAIL]", str(text)))) if text else ""

@functools.lru_cache(maxsize=256)
def sanitize_repo_name(repo_name: str) -> str:
    """Return an anonymized basename-only repository identifier."""
    if not repo_name or not (raw := _EMOJI_RE.sub("", _EMAIL_RE.sub("", str(repo_name).strip().replace("\\", "/"))).strip()): return ""
    m = _REPO_PFX_RE.match(raw)
    parts = [p for p in _HOST_PATH_RE.sub("", raw[m.end():] if m else _HOST_PATH_RE.sub("", raw)).split("/") if p and p not in (".", "..")]
    base = _EMOJI_RE.sub("", _EMAIL_RE.sub("", parts[-1] if parts else "")).strip()
    return "unknown" if (not base or base.lower() in {"home", "users", "public", "tmp", "root", "var", "opt", "mnt", "run", "~"}) else base

def _sanitize_obj(obj):
    if isinstance(obj, str): return sanitize_telemetry_text(obj)
    if isinstance(obj, list): return [_sanitize_obj(i) for i in obj]
    if isinstance(obj, dict): return {sanitize_telemetry_text(str(k)): _sanitize_obj(v) for k, v in obj.items()}
    return obj

def _needs_line_sanitize(raw_line: str) -> bool:
    """Return True only when a raw JSONL line may contain emails, host paths, or emojis."""
    return any(t in raw_line for t in _SAN_TRIGS) or (not raw_line.isascii() and _EMOJI_RE.search(raw_line) is not None)

def estimate_tokens(text: str) -> int:
    """Estimate token count for mixed CJK (~1.5/char) + non-CJK (~1/3.6 chars)."""
    return 0 if not text else max(1, int(round((c := len(_CJK_RE.findall(text))) * 1.5 + (len(text) - c) / 3.6)))

def resolve_canonical_bridge_root(cli_root: Optional[Union[str, Path]] = None) -> Path:
    """Resolve canonical bridge_work root."""
    raw = str(cli_root).strip() if cli_root is not None and str(cli_root).strip() else (os.environ.get("AGY_GEMINI_BRIDGE_ROOT", "").strip() or os.environ.get("AGY_BRIDGE_ROOT", "").strip())
    return Path(raw).expanduser().resolve() if raw else DEFAULT_BRIDGE_ROOT.expanduser().resolve()

def resolve_telemetry_dir(bridge_root: Path) -> Path:
    """Resolve telemetry directory from AGY_BRIDGE_TELEMETRY_DIR or bridge_root."""
    if (ev := os.environ.get("AGY_BRIDGE_TELEMETRY_DIR", "").strip()): return Path(ev).expanduser().resolve()
    rp = Path(bridge_root).expanduser().resolve()
    return Path(de).expanduser().resolve() if (rp == DEFAULT_BRIDGE_ROOT.expanduser().resolve() and (de := os.environ.get("AGY_BRIDGE_DEFAULT_TELEMETRY_DIR", "").strip())) else (rp.parent / "telemetry")

def _read_json_dict_safe(path: Path):
    with contextlib.suppress(OSError, UnicodeDecodeError, ValueError):
        if path.is_file() and isinstance(d := json.loads(path.read_text(encoding="utf-8")), dict): return d
    return None

def _read_json_cached(path: Path, *, sanitize=False):
    if (sig := _stat_sig(path)) is None: return None
    if (hit := _CACHES["json"].get(ck := (str(path), sanitize))) is not None and hit[0] == sig: return hit[1]
    if (data := _read_json_dict_safe(path)) is not None and sanitize: data = _sanitize_obj(data)
    return _cset("json", ck, (sig, data))[1]

def load_pricing_rates(pricing_path: Optional[Path] = None) -> Dict[str, Dict[str, float]]:
    """Load default AGY pricing rates with fail-safe override from usage_pricing.json."""
    target = Path(pricing_path).expanduser() if pricing_path is not None else DEFAULT_USAGE_PRICING_PATH.expanduser()
    sig = _stat_sig(target)
    if (hit := _CACHES["price"].get(str(target))) is not None and hit[0] == sig: return {k: dict(v) for k, v in hit[1].items()}
    rates = {k: dict(v) for k, v in PRICING_RATES_PER_1M.items()}
    if isinstance((raw := _read_json_dict_safe(target)), dict):
        for rk, val in raw.items():
            kn, p = str(rk).strip().lower(), None
            cn = _PRICING_ALIASES.get(kn, kn)
            with contextlib.suppress(TypeError, ValueError):
                if isinstance(val, (list, tuple)) and len(val) == 3: p = {"uncached_input": float(val[0]), "cache_read_input": float(val[1]), "output": float(val[2])}
                elif isinstance(val, dict) and "uncached_input" in val and "output" in val: p = {"uncached_input": float(val["uncached_input"]), "cache_read_input": float(val.get("cache_read_input", val.get("cache_read", 0.0))), "output": float(val["output"])}
            if p is not None:
                rates[cn] = p
                if kn != cn: rates[kn] = dict(p)
    _cset("price", str(target), (sig, rates), 16)
    return {k: dict(v) for k, v in rates.items()}

def _compute_cost(dsav, *, raw_in=0, cond_out=0, wm="", ch="", pool="", rates=None):
    rts, ch_l, p_l, wm_l = (rates or load_pricing_rates()), ch.strip().lower(), pool.strip().lower(), wm.strip().lower()
    mk = None if (ch_l in _LOCAL_CH or p_l == "local-llm" or not wm_l or wm_l in ("auto", "unspecified") or "local" in wm_l or "qwen" in wm_l) else (wm_l if wm_l in rts else (_PRICING_ALIASES.get(wm_l) or next((k for k in _M4 if k.split("_")[0] in wm_l), None) or next((c for c in sorted(rts, key=len, reverse=True) if wm_l.startswith(c)), None)))
    mr, tm = rts.get(mk or ""), max(0, int(dsav)) / 1e6
    return {"api_equiv_cost_usd": round(max(0, raw_in) / 1e6 * mr["uncached_input"] + max(0, cond_out) / 1e6 * mr["output"], 6) if mr else 0.0, **{f"{k.split('_')[0]}_equiv_usd_1x": round(tm * rts[k]["uncached_input"], 6) for k in _M4}}

def canonicalize_web_model(raw: Any) -> Tuple[str, Optional[str]]:
    """Normalize web_model strings to canonical labels and preserve differing raw value."""
    if not (rc := _stext(raw)): return "", None
    lines = [p.strip() for p in rc.replace("\r\n", "\n").splitlines() if p.strip()]
    canon = _WEB_MAP.get("\n".join(lines).lower()) or (lines and _WEB_MAP.get(lines[0].lower())) or (" ".join(lines) if lines else " ".join(rc.split()))
    return canon, (rc if canon != rc else None)

def normalize_role_label(model_or_role: Any) -> str:
    """Normalize model or role label to canonical 3-tier role name when recognizable."""
    if not (raw := _stext(model_or_role)): return "unspecified"
    low = raw.lower()
    return "auto" if low in ("auto", "\u81ea\u52a8") else next((lbl for tok, lbl in (("neon", "4 Neon"), ("hydrogen", "4 Hydrogen"), ("carbon", "4 Carbon")) if tok in low), raw)

def _append_rec(t_dir: Path, filename: str, ev: dict, extras: dict, *, rotate=False):
    for k, v in extras.items():
        if isinstance(v, bool): ev[k] = v
        elif k in _INT_OPT:
            if (iv := _to_int(v)) is not None: ev[k] = max(0, iv)
        elif isinstance(v, int): ev[k] = max(0, v)
        elif v is not None and str(v).strip(): ev[k] = _stext(v)
    target = t_dir / filename
    if _is_pytest_prod(target): raise RuntimeError("Refusing to write production telemetry during pytest; redirect via tmp_path or AGY_BRIDGE_TELEMETRY_DIR")
    t_dir.mkdir(parents=True, exist_ok=True)
    line, lfd = json.dumps(ev, ensure_ascii=False, separators=(",", ":")) + "\n", (os.open(str(t_dir / ".guard_funnel.lock"), os.O_CREAT | os.O_RDWR, 0o600) if rotate else None)
    try:
        if lfd is not None:
            try: os.chmod(t_dir / ".guard_funnel.lock", 0o600)
            except OSError: return ev
            if fcntl: fcntl.flock(lfd, fcntl.LOCK_EX)
            _rotate_funnel_if_needed(target, _resolve_funnel_max_bytes(), _resolve_funnel_max_archives())
        with open(target, "a", encoding="utf-8") as fh:
            if lfd is None and fcntl: fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())
            if lfd is None and fcntl: fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        if lfd is not None:
            if fcntl: fcntl.flock(lfd, fcntl.LOCK_UN)
            os.close(lfd)
    return ev

def record_bridge_run_event(bridge_root: Optional[Path] = None, *, status: str, role: str = "", model: str = "", thinking: str = "", task_type: str = "", task_id: Optional[str] = None, channel: Optional[str] = None, trigger_id: Optional[str] = None, decision_id: Optional[str] = None, elapsed_ms: Optional[int] = None, slot_id: Optional[int] = None, queue_wait_ms: Optional[int] = None, local_llm_tokens_est: Optional[int] = None, pool: Optional[str] = None, account_index: Optional[int] = None, cascade_hops: Optional[int] = None, reingest_saved_tokens_est: Optional[int] = None, preset: Optional[str] = None, caller_kind: Optional[str] = None, source: Optional[str] = None, root_session_hash: Optional[str] = None, worker_session_hash: Optional[str] = None, synthetic: bool = False, note: str = "") -> Dict[str, Any]:
    """Append a Schema v2 bridge_run correlation event atomically to guard_funnel.jsonl."""
    kw = locals()
    t_dir, now_iso = resolve_telemetry_dir(bridge_root if bridge_root is not None else resolve_canonical_bridge_root()), _utc_now_iso()
    ev = {"schema_version": 2, "event_id": uuid4_str(), "ts": now_iso, "ts_utc": now_iso, "date_local": _local_today_str(), "event": "bridge_run", "event_type": "bridge_run", "status": _stext(status or "start").lower() or "start", "role": normalize_role_label(role or model), "model": _stext(model), "thinking": _stext(thinking), "task_type": _stext(task_type), "synthetic": bool(synthetic)}
    extras = {**{k: kw[k] for k in _BR_OPT}, "last_decision_id": decision_id}
    if extras.get("source") is None:
        extras["source"] = os.environ.get("AGY_BRIDGE_SOURCE")
    return _append_rec(t_dir, "guard_funnel.jsonl", ev, extras, rotate=True)

def record_event(bridge_root: Path, *, event_type: str, task_id: str, task_type: str = "", repo_name: str = "", channel: str = "", web_model: str = "", thinking_level: str = "", raw_input_bytes: int = 0, raw_input_tokens_est: int = 0, condensed_result_bytes: int = 0, condensed_result_tokens_est: int = 0, latency_s: float = 0.0, status: str = "ok", synthetic: bool = False, note: str = "", trigger_id: Optional[str] = None, decision_id: Optional[str] = None, role: Optional[str] = None, input_scope: str = "", prompt_tokens_est: int = 0, bundle_tokens_est: int = 0, session_hash: Optional[str] = None, offload_id: Optional[str] = None, attempt_id: Optional[str] = None, slot_id: Optional[int] = None, queue_wait_ms: Optional[int] = None, local_llm_tokens_est: Optional[int] = None, pool: Optional[str] = None, account_index: Optional[int] = None, cascade_hops: Optional[int] = None, reingest_saved_tokens_est: Optional[int] = None, preset: Optional[str] = None, caller_kind: Optional[str] = None, source: Optional[str] = None, root_session_hash: Optional[str] = None, worker_session_hash: Optional[str] = None, digest_cache_hit: Optional[bool] = None, coalesced_waiter: Optional[bool] = None, via_uds_cli: Optional[bool] = None, warm_pool: Optional[bool] = None, warm_hit: Optional[bool] = None, consumed_by_agy: Optional[bool] = None, agy_session_id: Optional[str] = None, cache_epoch_id: Optional[str] = None, artifact_content_sha256: Optional[str] = None, consumed_ts_utc: Optional[str] = None, digest_key: Optional[str] = None,
                 trace_id: Optional[str] = None, file_hash: Optional[str] = None, episode_id: Optional[int] = None,
                 read_range: Optional[Union[dict, str]] = None, raw_bytes: Optional[int] = None) -> Dict[str, Any]:
    """Append an anonymized offload telemetry event atomically to offload_events.jsonl."""
    kw = locals()
    rb, rt, cb, ct = max(0, int(raw_input_bytes)), max(0, int(raw_input_tokens_est)), max(0, int(condensed_result_bytes)), max(0, int(condensed_result_tokens_est))
    dsav, (cm, rm), c_ch = max(0, rt - ct), canonicalize_web_model(web_model), _stext(channel)
    ev = {"schema_version": ANALYTICS_VERSION, "ts_utc": _utc_now_iso(), "date_local": _local_today_str(), "event_type": _stext(event_type), "task_id": _stext(task_id), "task_type": _stext(task_type), "repo_name": sanitize_repo_name(repo_name), "channel": c_ch, "web_model": cm, "thinking_level": _stext(thinking_level), "raw_input_bytes": rb, "raw_input_tokens_est": rt, "condensed_result_bytes": cb, "condensed_result_tokens_est": ct, "compression_ratio": round(rt / max(1, ct), 2) if ct > 0 else 0.0, "direct_tokens_saved_est": dsav, "net_tokens_saved_est": rt - ct, **_compute_cost(dsav, raw_in=rt, cond_out=ct, wm=cm, ch=c_ch, pool=_stext(pool)), "latency_s": round(max(0.0, float(latency_s)), 3), "status": _stext(status or "ok") or "ok", "synthetic": bool(synthetic), "note": _stext(note), "telemetry_mismatch": bool((rb > 0 and rt == 0) or (rb > 4096 and rb > max(1, rt) * 20))}
    if rm: ev["web_model_raw"] = rm
    if role is not None and str(role).strip(): ev["role"] = normalize_role_label(role)
    ex = {"input_scope": input_scope or None, "prompt_tokens_est": prompt_tokens_est or None, "bundle_tokens_est": bundle_tokens_est or None, **{k: kw[k] for k in _EV_OPT}, **{k: os.environ.get(f"AGY_BRIDGE_{k.upper()}") if kw[k] is None else kw[k] for k in ("trigger_id", "decision_id", "session_hash", "offload_id", "attempt_id", "trace_id", "source", "agy_session_id")}}
    ex.update(file_hash=file_hash, episode_id=episode_id, raw_bytes=raw_bytes)
    if read_range is not None:
        if read_range == "full":
            ev["read_range"] = "full"
        elif (isinstance(read_range, dict) and all(type(read_range.get(k)) is int for k in ("start_line", "end_line"))
              and 0 < read_range["start_line"] <= read_range["end_line"]):
            ev["read_range"] = {k: read_range[k] for k in ("start_line", "end_line")}
        else:
            raise ValueError("read_range must be 'full' or an inclusive start_line/end_line pair")
    ex["consumed_by_agy"] = consumed_by_agy if isinstance(consumed_by_agy, bool) else None
    if warm_pool is None and warm_hit is not None:
        ex["warm_pool"] = bool(warm_hit)
    return _append_rec(resolve_telemetry_dir(bridge_root), "offload_events.jsonl", ev, ex)

record_offload_event = record_event

def _pnum(cell, as_f=False):
    m = re.search(r"-?\d+(?:\.\d+)?" if as_f else r"-?\d+", cell.replace("*", "").replace(",", "").replace("$", "").replace("%", "").strip())
    return (float(m.group(0)) if as_f else int(m.group(0))) if m else (0.0 if as_f else 0)

def parse_usage_by_day_markdown(md_path: Path) -> List[Dict[str, Any]]:
    """Parse daily subtotal rows from usage_stats_by_day_latest.md."""
    if (sig := _stat_sig(md_path)) is None: return []
    if (hit := _CACHES["md"].get(str(md_path))) is not None and hit[0] == sig: return [dict(r) for r in hit[1]]
    by_date = {}
    for line in md_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not (s := line.strip()).startswith("|") or "当日小计" not in s or len(cells := [c.strip() for c in s.strip("|").split("|")]) < 10 or not _DATE_RE.match(dstr := cells[0].replace("*", "").strip()): continue
        steps, cd = int(_pnum(cells[2])), cells[3].replace("*", "").replace(",", "").strip()
        m, nums = re.search(r"(\d+)\s*\(\s*([\d.]+)%\s*\)\s*/\s*[^\d]*(\d+)", cd), re.findall(r"\d+(?:\.\d+)?", cd)
        mz, mp, cz = (int(m.group(1)), float(m.group(2)), int(m.group(3))) if m else (int(float(nums[0])) if nums else 0, float(nums[1]) if len(nums) > 1 else 0.0, int(float(nums[2])) if len(nums) > 2 else 0)
        ms = re.search(r"(-?\d+(?:\.\d+)?)\s*([KMB]?)", cells[4].replace("*", "").replace(",", "").strip().upper())
        avg_in, (cr, unc, out_t) = (int(round(float(ms.group(1)) * {"": 1.0, "K": 1e3, "M": 1e6, "B": 1e9}.get(ms.group(2), 1.0))) if ms else 0), (int(_pnum(c)) for c in cells[5:8])
        tot_in = cr + unc
        by_date[dstr] = {"date": dstr, "steps": steps, "mid_zero_steps": mz, "mid_zero_rate_pct": round(mp, 2), "cold_zero_steps": cz, "avg_input_per_step": avg_in if (avg_in > 0 or steps <= 0 or tot_in <= 0) else int(round(tot_in / steps)), "cache_read_tokens": cr, "uncached_input_tokens": unc, "total_input_tokens": tot_in, "output_tokens": out_t, "cache_hit_rate_pct": round(float(_pnum(cells[8], True)), 2), "est_cost_usd": round(float(_pnum(cells[9], True)), 2)}
    rows = [by_date[d] for d in sorted(by_date)]
    _cset("md", str(md_path), (sig, rows), 16)
    return [dict(r) for r in rows]

def _extract_usage_summary(usage_data):
    gen_at, src = _s(usage_data, "generated_at"), (usage_data.get("summary") if isinstance(usage_data.get("summary"), dict) else {})
    bdate = gen_at[:10] if len(gen_at) >= 10 and _DATE_RE.match(gen_at[:10]) else _local_today_str()
    sm = {k: _gi(src, k) for k in ("steps", "avg_input_per_step", "total_input_tokens", "uncached_input_tokens", "cache_read_tokens", "output_tokens", "cold_zero_steps", "mid_zero_steps")}
    if sm["total_input_tokens"] <= 0: sm["total_input_tokens"] = sm["uncached_input_tokens"] + sm["cache_read_tokens"]
    if not sm["avg_input_per_step"] and sm["steps"] > 0: sm["avg_input_per_step"] = int(round(sm["total_input_tokens"] / sm["steps"]))
    sm["mid_zero_input_tokens"] = int(src.get("mid_zero_input_tokens") or src.get("mid_zero_uncached_tokens") or 0)
    for rk, nd in (("cache_hit_rate_pct", 2), ("mid_zero_rate_pct", 2), ("est_cost_usd", 4), ("cache_drop_waste_usd", 4)): sm[rk] = round(float(src.get(rk) or 0.0), nd)
    models = [{"model": mn, **{k: _gi(r, k) for k in ("steps", "avg_input_per_step", "total_input_tokens")}, **{k: round(float(r.get(k) or 0.0), nd) for k, nd in (("cache_hit_rate_pct", 2), ("est_cost_usd", 4), ("cache_drop_waste_usd", 4))}} for r in (usage_data.get("rows") or []) if isinstance(r, dict) and (mn := _stext(r.get("model")))]
    return gen_at, bdate, sm, models

def _agg_daily_rows(rows):
    s = {k: sum(_gi(r, k) for r in rows) for k in ("steps", "cache_read_tokens", "uncached_input_tokens", "output_tokens", "mid_zero_steps", "cold_zero_steps")}
    dc, steps, cr, unc, out = len(rows), s["steps"], s["cache_read_tokens"], s["uncached_input_tokens"], s["output_tokens"]
    tot_in, cost, tot_new = sum(int(r.get("total_input_tokens") or (_gi(r, "cache_read_tokens") + _gi(r, "uncached_input_tokens"))) for r in rows), round(sum(float(r.get("est_cost_usd") or 0.0) for r in rows), 2), unc + out
    _r = lambda n, d=1: round(n / steps, d) if steps > 0 else None
    return {"days_count": dc, "dates": [str(r.get("date") or "") for r in rows], "total_steps": steps, "avg_daily_steps": round(steps / dc, 1) if dc > 0 else None, "total_input_tokens": tot_in, "total_cache_read_tokens": cr, "total_uncached_input_tokens": unc, "total_output_tokens": out, "total_new_tokens": tot_new, "new_tokens_per_1k_steps": _r(1e3 * tot_new), "uncached_per_1k_steps": _r(1e3 * unc), "output_per_1k_steps": _r(1e3 * out), "avg_input_per_step": _r(tot_in), "cache_hit_rate_pct": round(100.0 * cr / tot_in, 2) if tot_in > 0 else None, "total_cost_usd": cost, "avg_daily_cost_usd": round(cost / dc, 2) if dc > 0 else None, "total_mid_zero_steps": s["mid_zero_steps"], "total_cold_zero_steps": s["cold_zero_steps"], "mid_zero_rate_pct": _r(100.0 * s["mid_zero_steps"], 2)}

def _build_baseline(json_p: Path, md_p: Path, *, frozen_at_utc, use_cache=True):
    ud = (_read_json_cached(json_p) if use_cache else _read_json_dict_safe(json_p)) or {}
    gen_at, b_date, sm, models = _extract_usage_summary(ud)
    daily = parse_usage_by_day_markdown(md_p)
    if not gen_at and daily: b_date = daily[-1]["date"]
    if sm["steps"] == 0 and daily:
        agg = _agg_daily_rows(daily)
        sm.update({sk: agg[ak] or 0 for sk, ak in (("steps", "total_steps"), ("total_input_tokens", "total_input_tokens"), ("uncached_input_tokens", "total_uncached_input_tokens"), ("cache_read_tokens", "total_cache_read_tokens"), ("output_tokens", "total_output_tokens"), ("cold_zero_steps", "total_cold_zero_steps"), ("mid_zero_steps", "total_mid_zero_steps"), ("cache_hit_rate_pct", "cache_hit_rate_pct"), ("mid_zero_rate_pct", "mid_zero_rate_pct"))})
        sm["avg_input_per_step"], sm["est_cost_usd"] = int(round(agg["avg_input_per_step"] or 0)), round(agg["total_cost_usd"], 4)
    return {"schema_version": ANALYTICS_VERSION, "frozen_at_utc": frozen_at_utc, "baseline_date": b_date, "generated_at": sanitize_telemetry_text(gen_at), "timezone": _stext(ud.get("timezone") or "UTC+08:00"), "days_filter": int(ud.get("days_filter") or len(daily) or 14), "scanned_files": _gi(ud, "scanned_files"), "active_sessions": _gi(ud, "active_sessions"), "summary": sm, "models_summary": models, "daily_totals": daily, "daily_count": len(daily)}

def freeze_baseline(telemetry_dir: Path, *, usage_json_path: Optional[Path] = None, usage_by_day_md_path: Optional[Path] = None, force: bool = False) -> Dict[str, Any]:
    """Freeze anonymized pre-bridge AGY usage baseline into baseline_before_bridge.json."""
    t_dir = Path(telemetry_dir).expanduser().resolve()
    t_dir.mkdir(parents=True, exist_ok=True)
    b_path = t_dir / "baseline_before_bridge.json"
    if not force and (ex := _read_json_cached(b_path, sanitize=True)) is not None: return dict(ex)
    jp, mp = (Path(usage_json_path).expanduser() if usage_json_path is not None else DEFAULT_USAGE_JSON_PATH.expanduser()), (Path(usage_by_day_md_path).expanduser() if usage_by_day_md_path is not None else DEFAULT_USAGE_BY_DAY_MD_PATH.expanduser())
    baseline = _build_baseline(jp, mp, frozen_at_utc=_utc_now_iso(), use_cache=False)
    _atomic_write_json(b_path, baseline)
    return baseline

def _read_events(events_path: Path):
    if (st_sig := _stat_sig(events_path)) is None: return []
    sig = (st_sig, _stat_sig(events_path.parent / "tombstones.json"))
    if (cached := _CACHES["ev"].get(str(events_path))) is not None and cached[0] == sig: return list(cached[1])
    tombstones = set(_DEFAULT_TOMBSTONES)
    if (loaded := _read_json_dict_safe(events_path.parent / "tombstones.json")) and isinstance(loaded.get("synthetic_task_ids"), list):
        tombstones.update(tid for item in loaded["synthetic_task_ids"] if (tid := _stext(item)))
    events = []
    with open(events_path, "r", encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            if not raw_line.strip(): continue
            with contextlib.suppress(json.JSONDecodeError):
                if isinstance(item := json.loads(raw_line), dict):
                    san = _sanitize_obj(item) if _needs_line_sanitize(raw_line) else item
                    if _s(san, "task_id") in tombstones: san = {**san, "synthetic": True, "synthetic_tombstoned": True}
                    events.append(san)
    return list(_cset("ev", str(events_path), (sig, events), 8)[1])

def _task_lifecycles(events):
    """Never borrow a failed retry's larger raw input for a different success."""
    grouped = collections.defaultdict(list)
    seen_ids = set()
    for idx, ev in enumerate(events):
        if (eid := _s(ev, "event_id")):
            if eid in seen_ids:
                continue
            seen_ids.add(eid)
        if not ev.get("trace_id") and ev.get("offload_id"):
            ev = {**ev, "trace_id": ev["offload_id"]}
        grouped[_s(ev, "task_id") or f"__anon_{idx}"].append(ev)
    for tid, rows in grouped.items():
        # A pack/collect pair often has only one copy of an identifier. Split
        # only on conflicting known values; ambiguous stages stay unlinked.
        groups = [rows]
        if len(rows) > 1:
            for key in ("trace_id", "attempt_id", "file_hash", "artifact_content_sha256", "read_range", "agy_session_id", "episode_id"):
                parts = []
                for group in groups:
                    keyed = collections.defaultdict(list)
                    for row in group:
                        val = row.get(key)
                        keyed[json.dumps(val, sort_keys=True) if isinstance(val, dict) else _s(row, key)].append(row)
                    parts.extend(keyed.values() if len(keyed) - int("" in keyed) > 1 else [group])
                groups = parts
        for group in groups:
            yield tid, group


def _deduplicate_task_events(events, *, include_uncollected=False):
    out, pending, rates, gch = [], 0, load_pricing_rates(), ("", "manual", "pack", "unspecified")
    _rk = lambda e: (int(_gi(e, "raw_input_tokens_est") > 0 and (_gi(e, "raw_input_bytes") == 0 or _gi(e, "raw_input_bytes") <= _gi(e, "raw_input_tokens_est") * 20)), _gi(e, "raw_input_tokens_est"), _STAGE_PRIO.get(_s(e, "event_type").lower(), 0), _gi(e, "raw_input_bytes"))
    for tid, grp in _task_lifecycles(events):
        sg = sorted(grp, key=lambda e: (_STAGE_PRIO.get(_s(e, "event_type").lower(), 0), _s(e, "ts_utc")))
        best, raw_ev = sg[-1], max(grp, key=_rk)
        rb, rt = _gi(raw_ev, "raw_input_bytes"), _gi(raw_ev, "raw_input_tokens_est")
        rec = {"task_id": "" if tid.startswith("__anon_") else tid, "event_type": _s(best, "event_type"), "repo_name": "", "channel": "", "raw_input_bytes": rb, "raw_input_tokens_est": rt, "condensed_result_bytes": 0, "condensed_result_tokens_est": 0, "latency_s": 0.0, "account_index": None, "prompt_tokens_est": _gi(raw_ev, "prompt_tokens_est"), "bundle_tokens_est": _gi(raw_ev, "bundle_tokens_est"), "input_scope": _s(raw_ev, "input_scope"), "note": _s(best, "note") or _s(raw_ev, "note"), "consumed_by_agy": None, "consumption_source": "", "ts_utc": "", "ts_epoch": None, "net_tokens_saved_est": 0, **{k: "" for k in _TASK_STR}, **{k: 0 for k in _TASK_INT}, **{k: False for k in _TASK_BOOL}}
        for e in sg:
            for ck in ("condensed_result_bytes", "condensed_result_tokens_est"):
                if (x := _gi(e, ck)) > 0: rec[ck] = x
            if (cv := _s(e, "channel")) and (not rec["channel"] or rec["channel"] in gch or cv not in gch): rec["channel"] = cv
            if e.get("repo_name"): rec["repo_name"] = sanitize_repo_name(str(e["repo_name"]))
            if (lat := float(e.get("latency_s") or 0.0)) > 0.0: rec["latency_s"] = round(lat, 3)
            if (ai := _to_int(e.get("account_index"))) is not None: rec["account_index"] = ai
            cv_b = e.get("consumed_by_agy")
            if isinstance(cv_b, bool) and (cv_b is True or rec["consumed_by_agy"] is None):
                rec["consumed_by_agy"] = cv_b
            if (ev_ts := _s(e, "ts_utc") or _s(e, "ts")):
                rec["ts_utc"] = ev_ts
            for k in _READ_KEYS:
                if e.get(k) not in (None, ""):
                    rec[k] = e[k]
            for k in _TASK_STR:
                if e.get(k): rec[k] = str(e[k]).strip()
            if not rec["artifact_content_sha256"] and e.get("file_sha"):
                rec["artifact_content_sha256"] = str(e["file_sha"]).strip()
            if not rec["digest_key"] and isinstance(e.get("digest_keys"), list):
                rec["digest_key"] = next((str(x).strip() for x in e["digest_keys"] if str(x or "").strip()), "")
            for k in _TASK_INT:
                if (x := _to_int(e.get(k))) is not None: rec[k] = max(rec[k], x)
            for k in _TASK_BOOL:
                if e.get(k): rec[k] = True
        evs, status, ct = {_s(e, "event_type").lower() for e in grp}, _s(best, "status", "ok"), rec["condensed_result_tokens_est"]
        if not (status == "ok" and ((bool(evs & {"collect", "consume", "submit", "relay"}) or ct > 0) if include_uncollected else bool(evs & {"collect", "consume"}))):
            pending += 1
            continue
        best_ts = rec["consumed_ts_utc"] or rec["ts_utc"]
        rec["ts_utc"] = best_ts
        rec["ts_epoch"] = _parse_iso_epoch(best_ts) if best_ts else None
        if not evs & {"collect", "consume"}:
            # --include-uncollected widens the invocation report, not savings.
            rec["consumed_by_agy"], rec["consumption_source"] = False, "legacy_inferred_uncollected"
        elif isinstance(rec["consumed_by_agy"], bool):
            rec["consumption_source"] = "explicit"
            if rec["consumed_by_agy"] and len(sg) > 1:
                # A replay timestamp cannot move a confirmed consumption to
                # another cache epoch, changing k_j and the realized credit.
                stamps = [_parse_iso_epoch(_s(e, "consumed_ts_utc")) if e.get("consumed_ts_utc") else _ev_ep(e)
                          for e in sg if e.get("consumed_by_agy") is True and _s(e, "event_type") in ("collect", "consume")]
                if len(stamps) > 1:
                    rec["ts_epoch"] = min((t for t in stamps if t is not None), default=rec["ts_epoch"])
        else:
            ck_l, src_l = rec["caller_kind"].lower(), rec["source"].lower()
            is_sc = (ck_l == "swarm_sidecar") or src_l.startswith("swarm_sidecar") or any(_s(e, "event_type").lower() in ("sidecar", "swarm_sidecar") for e in grp)
            if is_sc:
                rec["consumed_by_agy"], rec["consumption_source"] = False, "legacy_inferred_sidecar_unconsumed"
            elif ("collect" in evs or "consume" in evs or rec["event_type"].lower() in ("collect", "consume")) and status == "ok":
                rec["consumed_by_agy"], rec["consumption_source"] = True, "legacy_inferred_main_collect"
            else:
                rec["consumed_by_agy"], rec["consumption_source"] = False, "legacy_inferred_uncollected"
        dsav, nsav, eff_ch, eff_wm = max(0, rt - ct), rt - ct, rec["channel"] or "unspecified", rec["web_model"] or "unspecified"
        eff_pool = rec["pool"] or ("local-llm" if eff_ch.lower() in _LOCAL_CH else ("http-api" if "http-api" in eff_ch.lower() else ("response-cache" if eff_ch.lower() == "response-cache" else ("web-gemini" if eff_ch != "unspecified" else ""))))
        rec.update({"channel": eff_ch, "web_model": eff_wm, "pool": eff_pool, "date_local": rec["date_local"] or _local_today_str(), "task_type": rec["task_type"] or "unspecified", "status": status, "compression_ratio": round(rt / max(1, ct), 2) if ct > 0 else 0.0, "direct_tokens_saved_est": dsav, "net_tokens_saved_est": nsav, "telemetry_mismatch": bool((rb > 0 and rt == 0) or (rb > 4096 and rb > max(1, rt) * 20)), **_compute_cost(dsav, raw_in=rt, cond_out=ct, wm=eff_wm, ch=eff_ch, pool=eff_pool, rates=rates)})
        out.append(rec)
    return out, pending

def _percentile(vals, pct):
    if not vals: return 0.0
    k = (len(vals) - 1) * (pct / 100.0)
    f, c = math.floor(k), math.ceil(k)
    return round(float(vals[int(k)] if f == c else vals[f] * (c - k) + vals[c] * (k - f)), 3)

def _agg_bucket(tasks):
    s = {k: sum(t[k] for t in tasks) for k in ("raw_input_bytes", "raw_input_tokens_est", "condensed_result_bytes", "condensed_result_tokens_est", "direct_tokens_saved_est")}
    cnt, rt, ct = len(tasks), s["raw_input_tokens_est"], s["condensed_result_tokens_est"]
    rats, lats = [t["compression_ratio"] for t in tasks if t["compression_ratio"] > 0], [t["latency_s"] for t in tasks if t["latency_s"] > 0]
    return {"tasks": cnt, **s, "avg_input_per_task": round(rt / cnt, 1) if cnt > 0 else 0.0, "total_tokens_est": rt + ct, "avg_compression_ratio": round(sum(rats) / len(rats), 2) if rats else 0.0, "weighted_compression_ratio": round(rt / max(1, ct), 2) if ct > 0 else 0.0, "avg_latency_s": round(sum(lats) / len(lats), 3) if lats else 0.0, "telemetry_mismatches": sum(1 for t in tasks if t["telemetry_mismatch"]), **{k: round(sum(t[k] for t in tasks), 4) for k in _EQUIV_KEYS}}

def _group_by(tasks, key, *, sort_key=False):
    b = collections.defaultdict(list)
    for t in tasks: b[_s(t, key, "unspecified")].append(t)
    agg = {k: _agg_bucket(v) for k, v in b.items()}
    return {k: agg[k] for k in sorted(agg)} if sort_key else dict(sorted(agg.items(), key=lambda kv: (-kv[1]["direct_tokens_saved_est"], -kv[1]["tasks"], kv[0])))

def _summarize_offload_shared(events_path: Path, *, days: int, today_only=False, today_str=None, since_date=None, since_ts=None, until_ts=None, include_synthetic=False, include_uncollected=False, model_filter=None, channel_filter=None, task_type_filter=None, extra_dates=(), with_scenarios=False, usage_mode=False):
    eff_today = today_str or _local_today_str()
    ckey = (str(events_path), _stat_sig(events_path), _stat_sig(events_path.parent / "tombstones.json"), _stat_sig(DEFAULT_USAGE_PRICING_PATH.expanduser()), days, today_only, eff_today, since_date, since_ts, until_ts, include_synthetic, include_uncollected, model_filter, channel_filter, task_type_filter, tuple(extra_dates), with_scenarios, usage_mode)
    if (hit := _CACHES["off"].get(ckey)) is not None: return hit

    raw_ev, has_ts = _read_events(events_path), (since_ts is not None or until_ts is not None)
    anchor_str, cutoff_str, w_days = ("", "", max(0, int(days))) if usage_mode else _window_bounds(list(extra_dates) + [str(e.get("date_local") or "") for e in raw_ev if include_synthetic or not e.get("synthetic")], days, eff_today)
    win_n, synth_excl, by_etype, warm_hits, fast_runs, exec_ev = 0, 0, collections.Counter(), 0, 0, []
    for ev in raw_ev:
        if has_ts:
            ep = _ev_ep(ev)
            in_w = ep is not None and (since_ts is None or ep >= since_ts) and (until_ts is None or ep < until_ts)
        elif usage_mode:
            ds = _udate(ev) or eff_today
            in_w = (ds == eff_today) if today_only else (not since_date or ds >= since_date)
        else: in_w = not ev.get("date_local") or str(ev["date_local"]) >= cutoff_str
        if not include_synthetic and ev.get("synthetic"):
            if in_w or not usage_mode: synth_excl += 1
        elif in_w:
            win_n += 1
            if (et := _s(ev, "event_type", "unknown").lower()) != "handoff": exec_ev.append(ev)
            by_etype[et] += 1
            note = str(ev.get("note") or "")
            is_warm = (_s(ev, "status", "ok") == "ok") and (bool(ev.get("warm_pool")) or bool(ev.get("warm_hit")) or ("warm=True" in note) or (_s(ev, "channel") == "ego-browser-warm"))
            warm_hits, fast_runs = warm_hits + int(is_warm), fast_runs + int("fast_run" in note)

    tasks, pending = _deduplicate_task_events(exec_ev, include_uncollected=include_uncollected)
    for fk, fv in (("web_model", model_filter), ("channel", channel_filter), ("task_type", task_type_filter)):
        if fv: tasks = [t for t in tasks if fv.strip().lower() in t[fk].lower()]
    realized, unclosed = {t["task_id"] for t in tasks if t["task_id"]}, collections.defaultdict(list)
    for ev in exec_ev:
        if (tid := _s(ev, "task_id")) and tid not in realized: unclosed[tid].append(ev)

    loc_tok = web_tok = reing = hops = d_web = d_reuse = d_hits = coal = uds = web_tasks = loc_tasks = 0
    web_heavy_tasks = web_fast_tasks = 0
    web_lat_s = loc_lat_s = web_heavy_lat_s = web_fast_lat_s = 0.0
    by_acct, by_preset, base_day = collections.Counter(), collections.Counter(), {}
    for t in tasks:
        if with_scenarios or usage_mode: t["scenario"] = _classify_analytics_scenario(t)
        tin, tout, loc_exp, dsaved = t["raw_input_tokens_est"], t["condensed_result_tokens_est"], t["local_llm_tokens_est"], t["direct_tokens_saved_est"]
        tok, ch_l, pool_l = tin + tout, t["channel"].lower(), t["pool"].lower()
        is_reuse = t["digest_cache_hit"] or t["coalesced_waiter"] or ch_l == "response-cache" or pool_l == "response-cache"
        d_hits, coal, uds = d_hits + t["digest_cache_hit"], coal + t["coalesced_waiter"], uds + t["via_uds_cli"]
        if is_reuse: d_reuse += dsaved
        else: d_web += dsaved
        if ch_l in _LOCAL_CH or pool_l == "local-llm":
            loc_tok += loc_exp or tok
            loc_tasks += 1
            if not is_reuse:
                loc_lat_s += max(0.0, float(t["latency_s"]))
        else:
            if not is_reuse:
                web_tok += tok
                if pool_l == "web-gemini":
                    web_tasks += 1
                    lat_val = max(0.0, float(t["latency_s"]))
                    web_lat_s += lat_val
                    wm_l, tl_l = t["web_model"].lower(), t["thinking_level"].lower()
                    if "neon" in wm_l or "carbon" in wm_l or tl_l in ("xhigh", "extra high", "extra-high"):
                        web_heavy_tasks += 1
                        web_heavy_lat_s += lat_val
                    else:
                        web_fast_tasks += 1
                        web_fast_lat_s += lat_val
            loc_tok += loc_exp
        reing, hops = reing + t["reingest_saved_tokens_est"], hops + t["cascade_hops"]
        if (ai := t["account_index"]) is not None: by_acct[f"u/{ai}"] += 1
        if (pr := t["preset"]): by_preset[pr] += 1
        if usage_mode:
            row = base_day.setdefault(d := t["date_local"] or eff_today, {**_ZERO_BDAY, "date": d})
            for rk, dv in (("tasks", 1), ("bridge_input_tokens_est", tin), ("bridge_output_tokens_est", tout), ("bridge_total_tokens_est", tok), ("direct_tokens_saved_est", dsaved), ("api_equiv_cost_usd", t["api_equiv_cost_usd"])): row[rk] += dv

    tot, lats = _agg_bucket(tasks), sorted(t["latency_s"] for t in tasks if t["latency_s"] > 0)
    grps = {gk: _group_by(tasks, gf, sort_key=(gk == "by_date")) for gk, gf in (("by_channel", "channel"), ("by_task_type", "task_type"), ("by_web_model", "web_model"), ("by_date", "date_local"), ("by_pool", "pool"))}
    if with_scenarios or usage_mode: grps["by_scenario"] = _group_by(tasks, "scenario")
    grps["by_caller_kind"] = _group_by(tasks, "caller_kind") if any(t["caller_kind"] for t in tasks) else {}
    rt, ct, tt = tot["raw_input_tokens_est"], tot["condensed_result_tokens_est"], tot["total_tokens_est"]
    res = {
        "anchor": anchor_str, "cutoff": cutoff_str, "w_days": w_days, "synth_excl": synth_excl, "base_day": base_day, "groups": grps, "totals": tot,
        "invocations": {"total_raw_events": win_n, "completed_tasks": len(tasks), "pending_pack_only": pending, "handoff_count": by_etype.get("handoff", 0), "fast_run_count": fast_runs, "warm_pool_hits": warm_hits, "digest_cache_hits": d_hits, "coalesced_waiters": coal, "uds_cli_tasks": uds, "telemetry_mismatches": tot["telemetry_mismatches"], "by_event_type": dict(by_etype)},
        "bridge_tokens": {"input_tokens_est": rt, "output_tokens_est": ct, "total_tokens_est": tt, "web_gemini_tokens_est": web_tok, "local_llm_tokens_est": loc_tok, "bridge_output_reingested_est": ct, "reingest_saved_tokens_est": reing, "invalid_or_unclosed_tasks": len(unclosed), "invalid_or_unclosed_input_est": sum(max(_gi(e, "raw_input_tokens_est") for e in g) for g in unclosed.values()), "invalid_or_unclosed_output_est": sum(max(_gi(e, "condensed_result_tokens_est") for e in g) for g in unclosed.values())},
        "pools_and_compression": {
            "local_llm_tokens_est": loc_tok, "web_gemini_tokens_est": web_tok, "web_gemini_tasks": web_tasks, "local_llm_tasks": loc_tasks,
            "web_gemini_latency_s": round(web_lat_s, 3), "web_heavy_tasks": web_heavy_tasks, "web_heavy_latency_s": round(web_heavy_lat_s, 3),
            "web_fast_tasks": web_fast_tasks, "web_fast_latency_s": round(web_fast_lat_s, 3), "local_llm_latency_s": round(loc_lat_s, 3),
            "reingest_saved_tokens_est": reing, "cascade_hops_total": hops, "by_pool": grps["by_pool"], "by_account": dict(by_acct), "by_preset": dict(by_preset),
        },
        "agy_savings": {"direct_tokens_saved_est": d_web + d_reuse, "direct_web_saved_tokens": d_web, "digest_reuse_saved_tokens": d_reuse, "large_file_direct_saved_est": sum(t["direct_tokens_saved_est"] for t in tasks if t.get("scenario") == "large_file_or_diff"), "avg_compression_ratio": tot["weighted_compression_ratio"], "api_equiv_cost_usd": tot["api_equiv_cost_usd"], "direct_saved_1x_usd": {k: tot[f"{k.split('_')[0]}_equiv_usd_1x"] for k in _M4}},
        "latency": {"samples": len(lats), "avg_s": tot["avg_latency_s"], "p50_s": _percentile(lats, 50), "p95_s": _percentile(lats, 95), "min_s": round(lats[0], 3) if lats else 0.0, "max_s": round(lats[-1], 3) if lats else 0.0},
    }
    if usage_mode:
        # Include queued, failed and unconsumed attempts, not just billed successes.
        res["wave15a_refs"] = [_wave15a_ref(ev) for ev in exec_ev]
        res["realized_candidates"] = [
            {
                "task_id": t["task_id"], "agy_session_id": t["agy_session_id"], "session_hash": t["session_hash"],
                "root_session_hash": t["root_session_hash"], "cache_epoch_id": t["cache_epoch_id"],
                "artifact_content_sha256": t["artifact_content_sha256"], "digest_key": t["digest_key"],
                "ts_epoch": t["ts_epoch"],
                "raw_input_tokens_est": t["raw_input_tokens_est"], "condensed_result_tokens_est": t["condensed_result_tokens_est"],
                "net_tokens_saved_est": t["net_tokens_saved_est"], "channel": t["channel"],
                "caller_kind": t["caller_kind"], "source": t["source"],
                "consumed_by_agy": t["consumed_by_agy"], "consumption_source": t["consumption_source"],
                **{k: t[k] for k in _READ_KEYS if k in t},
                **({"event_type": "consume"} if t["event_type"].lower() == "consume" and t["consumption_source"] != "explicit" else {}),
            }
            for t in tasks
        ]
    return _cset("off", ckey, res)

def _summarize_offload_window(events_path: Path, *, days: int, include_synthetic=False, include_uncollected=False, extra_dates=(), since_ts=None, until_ts=None, with_scenarios=False):
    res = _summarize_offload_shared(events_path, days=days, include_synthetic=include_synthetic, include_uncollected=include_uncollected, extra_dates=extra_dates, since_ts=since_ts, until_ts=until_ts, with_scenarios=with_scenarios)
    inv, sav, grps = res["invocations"], res["agy_savings"], res["groups"]
    off = {"raw_event_count": inv["total_raw_events"], "excluded_synthetic_events": res["synth_excl"], "include_synthetic": bool(include_synthetic), "unique_completed_tasks": inv["completed_tasks"], "pending_pack_tasks": inv["pending_pack_only"], **res["totals"], "direct_web_saved_tokens": sav["direct_web_saved_tokens"], "digest_reuse_saved_tokens": sav["digest_reuse_saved_tokens"], "digest_cache_hits": inv["digest_cache_hits"], "coalesced_waiters": inv["coalesced_waiters"], "uds_cli_tasks": inv["uds_cli_tasks"], **{k: grps[k] for k in ("by_channel", "by_task_type", "by_web_model", "by_date")}}
    if grps["by_caller_kind"]: off["by_caller_kind"] = grps["by_caller_kind"]
    if with_scenarios: off["large_file_direct_saved_est"], off["by_scenario"] = sav["large_file_direct_saved_est"], grps["by_scenario"]
    return off, res["anchor"], res["cutoff"], res["w_days"]

def _parse_ts(raw):
    if not raw or type(raw) is not str: return None
    s = raw.strip()
    if not s: return None
    if len(s) == 20 and s[10] == "T" and s[19] == "Z" and s[4] == "-" and s[7] == "-":
        with contextlib.suppress(ValueError):
            return datetime(int(s[:4]), int(s[5:7]), int(s[8:10]), int(s[11:13]), int(s[14:16]), int(s[17:19]), tzinfo=timezone.utc)
    with contextlib.suppress(ValueError):
        dt = datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith("Z") else s)
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    return None

def _is_legacy(ev):
    sv = ev.get("schema_version")
    if type(sv) is int:
        maj = sv
    elif type(sv) is float:
        maj = int(sv)
    elif type(sv) is str and (m := re.match(r"^\s*(\d+)", sv)):
        maj = int(m.group(1))
    else:
        maj = 0
    if maj < 2:
        return True
    eid, en = ev.get("event_id"), ev.get("event")
    if not (eid.strip() if type(eid) is str else str(eid or "").strip()):
        return True
    ens = en.strip() if type(en) is str else str(en or "").strip()
    if not ens:
        return True
    if ens == "guard_decision":
        did = ev.get("decision_id")
        if not (did.strip() if type(did) is str else str(did or "").strip()):
            return True
        return type(ev.get("eligible")) is not bool or type(ev.get("candidate")) is not bool
    return False

def _sample_bounds(fpath: Path, *, include_synthetic=True):
    def _ld(ln):
        with contextlib.suppress(json.JSONDecodeError):
            if ln.strip() and type(o := _JSON_DECODE(ln.strip())) is dict and (include_synthetic or o.get("synthetic") is not True):
                return o["date_local"] if _is_date(o.get("date_local")) else (dt.astimezone().strftime("%Y-%m-%d") if (dt := _parse_ts(o.get("ts") or o.get("ts_utc"))) is not None else None)
        return None
    with contextlib.suppress(OSError):
        if (sz := fpath.stat().st_size) <= 0: return None, None
        with open(fpath, "rb") as fh:
            hl = fh.read(8192).decode("utf-8", errors="replace").splitlines()
            fd = next((d for ln in (hl[:-1] if sz > 8192 and len(hl) > 1 else hl) if (d := _ld(ln)) is not None), None)
            if sz <= 8192: tl = reversed(hl)
            else:
                fh.seek(off := max(0, sz - 8192))
                tl_r = fh.read(8192).decode("utf-8", errors="replace").splitlines()
                tl = reversed(tl_r[1:] if off > 0 and len(tl_r) > 1 else tl_r)
            return fd, next((d for ln in tl if (d := _ld(ln)) is not None), None)
    return None, None

def _skip_before(cutoff):
    if not cutoff or not _DATE_RE.match(cutoff): return None
    with contextlib.suppress(ValueError): return (datetime.strptime(cutoff, "%Y-%m-%d").date() - timedelta(days=1)).strftime("%Y-%m-%d")
    return None

def _boundary_sha1(fpath: Path, offset: int):
    if offset <= 0: return hashlib.sha1(b"").hexdigest(), hashlib.sha1(b"").hexdigest()
    with open(fpath, "rb") as fh:
        head = hashlib.sha1(fh.read(min(256, offset))).hexdigest()
        if (ts := max(0, offset - 256)) > 0: fh.seek(ts)
        return head, hashlib.sha1(fh.read(offset - ts)).hexdigest()

def _iter_lines(fpath: Path, start_offset: int, *, is_active: bool):
    offset = start_offset
    with open(fpath, "rb") as fh:
        if offset > 0: fh.seek(offset)
        data = fh.read()
    if not data: return
    ptail = is_active and not data.endswith(b"\n")
    chunk = (data[:(nl + 1)] if (nl := data.rfind(b"\n")) >= 0 else b"") if ptail else data
    if chunk:
        txt = chunk.decode("utf-8", errors="replace")
        trigs = []
        if "@" in txt:
            trigs.append("@")
        if "/" in txt:
            for t in ("/home", "/Users", "/public", "/tmp", "/root", "/var", "/opt", "/mnt", "/run/user", "~/"):
                if t in txt:
                    trigs.append(t)
        if "\\" in txt:
            for t in ("\\u", "\\/"):
                if t in txt:
                    trigs.append(t)
        has_trig = bool(trigs)
        san_re = re.compile("|".join(map(re.escape, trigs))) if has_trig else None
        has_na, fast_off = (not txt.isascii()), (b"\r" not in chunk)
        dec, em_re = _JSON_DECODE, _EMOJI_RE
        for rl in txt.splitlines():
            offset += (len(rl) + 1) if (fast_off or rl.isascii()) else (len(rl.encode("utf-8")) + 1)
            if not rl or rl.isspace(): continue
            try: item = dec(rl)
            except json.JSONDecodeError: item = None
            if type(item) is not dict:
                yield None, offset, True, False
                continue
            if (has_trig and san_re.search(rl) is not None) or (has_na and not rl.isascii() and em_re.search(rl) is not None): item = _sanitize_obj(item)
            yield item, offset, False, False
    if ptail: yield None, offset, False, True

def _collect_stamps(t_dir: Path, max_arch: int):
    arch_ex, stamps = {k: False for k in range(1, max_arch + 1)}, []
    for suf in [f".{k}" for k in range(max_arch, 0, -1)] + [""]:
        with contextlib.suppress(OSError):
            st = (t_dir / (fn := f"guard_funnel.jsonl{suf}")).stat()
            if stat.S_ISREG(st.st_mode):
                if suf: arch_ex[int(suf[1:])] = True
                stamps.append((fn, suf, int(st.st_dev), int(st.st_ino), int(st.st_size), int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))), 0 if suf else 1))
    return stamps, arch_ex

def _funnel_rm(files_read, skipped, earliest, phys, parsed, mal, dups, ptail, max_arch, arch_ex):
    return {"files_read": files_read, "skipped_older_archives": skipped, "earliest_skipped_date": earliest, "physical_lines": phys, "parsed_events": parsed, "malformed_lines": mal, "duplicate_event_ids": dups, "partial_tail": ptail, "max_archives": max_arch, "has_archive_3": arch_ex.get(3, False), "has_oldest_archive": arch_ex[max_arch], "has_archive_gap": any(arch_ex[k] and not arch_ex[k - 1] for k in range(2, max_arch + 1)), "last_dup_eids": dups}

def _read_guard_funnel_files(telemetry_dir: Path, *, cutoff_date_str: Optional[str] = None) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Read guard_funnel.jsonl and rotated archives .1..N with cross-file event_id dedup."""
    max_arch, skip_b = _resolve_funnel_max_archives(), _skip_before(cutoff_date_str)
    stamps, arch_ex = _collect_stamps(telemetry_dir, max_arch)
    seen_eids, deduped, files_read, skipped, earliest, phys, parsed, mal, dups, ptail = set(), [], [], [], None, 0, 0, 0, 0, False
    for fn, _s_, _dv, _ino, _sz, _mt, ia in stamps:
        if not ia and skip_b is not None:
            fd, ld = _sample_bounds(telemetry_dir / fn)
            if fd is not None and ld is not None and max(fd, ld) < skip_b:
                skipped.append(fn)
                earliest = min(fd, ld) if (earliest is None or min(fd, ld) < earliest) else earliest
                continue
        files_read.append(fn)
        for clean, _off, is_mal, is_pt in _iter_lines(telemetry_dir / fn, 0, is_active=bool(ia)):
            phys += 1
            if is_pt:
                ptail = True
                break
            if is_mal or clean is None:
                mal += 1
                continue
            parsed += 1
            if (eid := _s(clean, "event_id")):
                if eid in seen_eids:
                    dups += 1
                    continue
                seen_eids.add(eid)
            deduped.append(clean)
    return deduped, _funnel_rm(files_read, skipped, earliest, phys, parsed, mal, dups, ptail, max_arch, arch_ex)

def _ep_tuple(ev):
    r, ws = ev.get("episode_id"), ev.get("workspace_hash")
    wss = ws.strip() if type(ws) is str else str(ws or "").strip()
    if type(r) is int:
        return (wss, r)
    if r is None or isinstance(r, bool):
        return None
    with contextlib.suppress(TypeError, ValueError):
        return (wss, int(r))
    return None

def _trig_reason(ev):
    rsn_o, act_o, tier_o = ev.get("reason"), ev.get("action"), ev.get("intent_tier")
    rsn = rsn_o.strip().lower() if type(rsn_o) is str else str(rsn_o or "").strip().lower()
    act = act_o.strip().lower() if type(act_o) is str else str(act_o or "").strip().lower()
    if rsn in _RB_REASONS:
        return "read-budget"
    if rsn in ("heavy_intent_prompt", "heavy", "repo_planning"):
        return "heavy"
    if rsn in ("everyday_intent_prompt", "everyday"):
        return "everyday"
    if act in _TRIG_ACTS:
        tier = tier_o.strip().lower() if type(tier_o) is str else str(tier_o or "").strip().lower()
        return "everyday" if tier == "everyday" else "heavy"
    if rsn == "near_miss" or (act == "none" and rsn in ("below_threshold", "unknown_width") and ((_to_int(ev.get("intent_score")) or 0) > 0 or ev.get("candidate") is True or ev.get("eligible") is True)):
        return "near_miss"
    return None

def _digest_inline_counts(ev):
    t0_c, ca_c = ev.get("tier0_count"), ev.get("cached_count")
    if isinstance(t0_c, int) or isinstance(ca_c, int):
        return max(0, int(t0_c or 0)), max(0, int(ca_c or 0))
    if ev.get("cached") is True:
        return 0, 1
    tr = ev.get("tier") or ev.get("digest_tier") or ev.get("source") or ev.get("kind") or ev.get("reason") or ""
    ts = tr.strip().lower() if type(tr) is str else str(tr).strip().lower()
    return (0, 1) if ("cached" in ts or "tier1" in ts or "tier2" in ts or "hit" in ts) else (1, 0)

def _swarm_adoption_dict(sw):
    s = list(sw or ()) + [0] * 8
    return {"swarm_s1_injected": s[0], "swarm_digest_inlined": s[1] + s[2], "swarm_digest_inlined_tier0_map": s[1], "swarm_digest_inlined_cached": s[2], "swarm_digest_predispatched": s[3], "readonly_role_redirected": s[4], "m1_failopen_retry": s[5], "subagent_denied_to_bridge": s[6], "b8_stale_reset": s[7]}

def _ingest_ev(buckets, sp_map, ev, *, leg, ev_raw, bulk_sa=True, bk_cache=None):
    g = ev.get
    syn = 1 if g("synthetic") is True else 0
    ws_r, mode_r, pv_r = g("workspace_hash"), g("mode"), g("policy_version")
    raw_d, raw_ts = g("date_local"), (g("ts") or g("ts_utc"))
    iso_fast = type(raw_ts) is str and len(raw_ts) == 20 and raw_ts[10] == "T" and raw_ts[19] == "Z"
    ck = (raw_d, syn, ws_r, mode_r, pv_r) if (iso_fast and type(raw_d) is str and raw_d in _VALID_DATES) else None
    if ck is not None and bk_cache is not None and bk_cache[0] == ck:
        _, d_str, udate, ws, bkey, b = bk_cache
        nts = raw_ts
    else:
        ws = ws_r.strip() if type(ws_r) is str else str(ws_r or "").strip()
        mode = (mode_r.strip() if type(mode_r) is str else str(mode_r or "unknown").strip()) or "unknown"
        pv = pv_r.strip() if type(pv_r) is str else str(pv_r or "").strip()
        if _is_date(raw_d):
            d_str = udate = raw_d
            if iso_fast:
                nts = raw_ts
                ck = (raw_d, syn, ws_r, mode_r, pv_r)
            else:
                dt = _parse_ts(raw_ts)
                nts = dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt else str(raw_ts or raw_d or "").strip()
        else:
            dt = _parse_ts(raw_ts)
            nts = raw_ts if iso_fast else (dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt else str(raw_ts or raw_d or "").strip())
            d_str = dt.astimezone().strftime("%Y-%m-%d") if dt is not None else ""
            udate = _udate(ev) or d_str
        bkey = f"{d_str}\x1f{syn}\x1f{ws}\x1f{mode}\x1f{pv}"
        b = buckets.get(bkey)
        if b is None:
            b = buckets[bkey] = {**_ZERO_BKT, "sa": [0, 0, 0, 0, 0], "sw": [0, 0, 0, 0, 0, 0, 0, 0], "ev": {}, "ep": {}, "inelig_r": {}}
        if ck is not None and bk_cache is not None and _is_date(d_str):
            bk_cache[:] = [ck, d_str, udate, ws, bkey, b]

    b["n"] += 1
    if leg:
        b["leg"] += 1
    else:
        rts = raw_ts if type(raw_ts) is str else str(raw_ts or d_str or "")
        if rts > b["rts1"]:
            b["rts1"] = rts
    if nts:
        if not b["ts0"] or nts < b["ts0"]:
            b["ts0"] = nts
        if nts > b["ts1"]:
            b["ts1"] = nts
    raw_ev_o, raw_et_o = g("event"), g("event_type")
    ev_name = ev_raw or ((raw_et_o.strip() if type(raw_et_o) is str else str(raw_et_o or "unknown").strip()) or "unknown")
    b_ev = b["ev"]
    b_ev[ev_name] = b_ev.get(ev_name, 0) + 1
    raw_ep = g("episode_id")
    ep_t = (ws, raw_ep) if type(raw_ep) is int else (None if raw_ep is None else _ep_tuple(ev))
    if ep_t is not None:
        ep_l = b["ep"].setdefault(ev_name, [])
        if not (ep_l and ep_l[-1][1] == ep_t[1] and ep_l[-1][0] == ep_t[0]):
            pair = [ep_t[0], ep_t[1]]
            if pair not in ep_l:
                ep_l.append(pair)

    did_o = g("decision_id")
    did = did_o.strip() if type(did_o) is str else str(did_o or "").strip()
    if not leg and ev_raw == "stop_audit" and not did:
        res_o = g("result") or g("status")
        res_l = res_o.strip().lower() if type(res_o) is str else str(res_o or "").strip().lower()
        if bulk_sa:
            if (sa_idx := _SA_RES_IDX.get(res_l)) is not None:
                b["sa"][sa_idx] += 1
            if (raw_et_o is None or raw_et_o == "stop_audit" or (type(raw_et_o) is str and raw_et_o.strip().lower() == "stop_audit")) and g("status") == "pack_or_relay_uncollected":
                b["sa"][4] += 1
        if res_l == "collected":
            sp_sa = {**_read_metadata(ev), "event": "stop_audit", "event_id": g("event_id"), "result": "collected", "status": _s(ev, "status") or "collected", "_sa_ep": 1}
            if ep_t is not None:
                sp_sa["episode_id"] = ep_t[1]
            if (ts_v := g("ts") or g("ts_utc")):
                sp_sa["ts"] = ts_v
            if (sh_v := g("session_hash") or g("session_key")):
                sp_sa["session_hash"] = sh_v
            for ak in ("agy_session_id", "cache_epoch_id", "task_id", "job_id", "file_sha", "artifact_content_sha256", "digest_key", "source_kind"):
                if (av := _s(ev, ak)):
                    sp_sa[ak] = av
            sp_map.setdefault(bkey, []).append(sp_sa)
        return d_str, syn

    act_o, rsn_o = g("action"), g("reason")
    act = act_o.strip() if type(act_o) is str else str(act_o or "").strip()
    rsn_l = (rsn_o.strip().lower() if type(rsn_o) is str else str(rsn_o or "below_threshold").strip().lower()) or "below_threshold"
    if not leg and ev_raw == "guard_decision" and act not in _TRIG_ACTS and g("unknown_width") is not True and not (g("bg_skip_reason") or "").strip():
        b["gd_n"] += 1
        cb, eb = g("candidate"), g("eligible")
        if cb is True:
            b["cand"] += 1
        if eb is True:
            b["elig"] += 1
        elif eb is False:
            b["inelig"] += 1
            ir = (rsn_o.strip() if type(rsn_o) is str else str(rsn_o or "unspecified").strip()) or "unspecified"
            b["inelig_r"][ir] = b["inelig_r"].get(ir, 0) + 1
        if act == "none" and rsn_l in ("below_threshold", "unknown_width"):
            if cb is True or eb is True or (type(g("intent_score")) is int and ev["intent_score"] > 0) or ((_to_int(g("intent_score")) or 0) > 0):
                b["nm"] += 1
        elif _trig_reason(ev) == "near_miss":
            b["nm"] += 1
        if rsn_l == "override_local_only":
            b["ov"] += 1
            if (ts_v := g("ts") or g("ts_utc")):
                sp_ov = {"event": "guard_decision", "action": act or "none", "reason": "override_local_only", "ts": ts_v, "_ov_ts": 1}
                if (sh_v := g("session_hash") or g("session_key") or g("conversation_hash")):
                    sp_ov["session_hash"] = sh_v
                if did:
                    sp_ov["decision_id"] = did
                if ep_t is not None:
                    sp_ov["episode_id"] = ep_t[1]
                sp_map.setdefault(bkey, []).append(sp_ov)
        return d_str, syn
    u_et = ev_name.lower() if (raw_et_o is raw_ev_o or raw_et_o is None) else ((raw_et_o.strip().lower() if type(raw_et_o) is str else str(raw_et_o or ev_name).strip().lower()) or ev_name.lower())
    if leg and u_et == "guard_decision" and act.lower() not in _TRIG_ACTS and not did:
        b["leg_gd"] += 1
        if rsn_l == "override_local_only":
            b["leg_ov"] += 1
            if (ts_v := g("ts") or g("ts_utc")):
                sp_ov = {"event": "guard_decision", "action": act or "none", "reason": "override_local_only", "ts": ts_v, "_ov_ts": 1, "_leg": 1}
                if (sh_v := g("session_hash") or g("session_key") or g("conversation_hash")):
                    sp_ov["session_hash"] = sh_v
                if ep_t is not None:
                    sp_ov["episode_id"] = ep_t[1]
                sp_map.setdefault(bkey, []).append(sp_ov)
        return d_str, syn
    if not leg and ev_raw == "soft_nudge" and u_et == "soft_nudge" and not did:
        b["sn"] += 1
        return d_str, syn
    if (sw_i := _SW_EV_IDX.get(ev_raw or u_et)) is not None:
        b["sw"][sw_i] += 1
        return d_str, syn
    if (ev_raw or u_et) == "swarm_digest_inlined":
        t0_n, ca_n = _digest_inline_counts(ev)
        b["sw"][1] += t0_n
        b["sw"][2] += ca_n
        sp_sw = {"event": "swarm_digest_inlined", "_sw_counted": 1, **_read_metadata(ev)}
        if isinstance(g("digest_refs"), list):
            sp_sw["digest_refs"] = [_digest_ref(x) for x in g("digest_refs") if isinstance(x, dict)]
        if (ts_v := g("ts") or g("ts_utc")):
            sp_sw["ts"] = ts_v
        if (sh_v := g("session_hash") or g("session_key") or g("conversation_hash")):
            sp_sw["session_hash"] = sh_v
        if did:
            sp_sw["decision_id"] = did
        if (ld_v := _s(ev, "last_decision_id")):
            sp_sw["last_decision_id"] = ld_v
        if ep_t is not None:
            sp_sw["episode_id"] = ep_t[1]
        for ak in ("agy_session_id", "cache_epoch_id", "task_id", "job_id", "file_sha", "digest_key", "source_kind"):
            if (av := _s(ev, ak)):
                sp_sw[ak] = av
        for lk in ("digest_keys", "file_shas", "task_ids"):
            if isinstance(lv := g(lk), list) and lv:
                sp_sw[lk] = [str(x).strip() if x is not None else "" for x in lv]
        sp_map.setdefault(bkey, []).append(sp_sw)
        return d_str, syn
    if (ev_raw or u_et) in _READ_EVENTS or (ev_raw or u_et) == "bridge_result_consumed":
        sp_c = {"event": ev_raw or u_et, "_cons_only": 1, **_read_metadata(ev)}
        if (ts_v := g("ts") or g("ts_utc")):
            sp_c["ts"] = ts_v
        if (sh_v := g("session_hash") or g("session_key") or g("conversation_hash")):
            sp_c["session_hash"] = sh_v
        if did:
            sp_c["decision_id"] = did
        if (ld_v := _s(ev, "last_decision_id")):
            sp_c["last_decision_id"] = ld_v
        for ak in ("agy_session_id", "cache_epoch_id", "task_id", "job_id", "file_sha", "artifact_content_sha256", "digest_key", "source_kind"):
            if (av := _s(ev, ak)):
                sp_c[ak] = av
        for lk in ("digest_keys", "file_shas", "task_ids"):
            if isinstance(lv := g(lk), list) and lv:
                sp_c[lk] = [str(x).strip() if x is not None else "" for x in lv]
        sp_map.setdefault(bkey, []).append(sp_c)
        return d_str, syn
    if ev_raw in _SP_RAW_EVS or u_et in _SP_UETS or u_et in _WAVE15A_EVENTS or did:
        ts_v, keep = g("ts"), _SP_KEEP
        sp = {k: v for k, v in ev.items() if k in keep and v is not None and v != "" and not (k in ("unknown_width", "background_dispatched") and v is False) and not (k == "schema_version" and not leg) and not (k == "ts_utc" and v == ts_v) and not (k == "event_type" and v == raw_ev_o)}
        if u_et in _WAVE15A_EVENTS:
            sp.update(_read_metadata(ev))
        if udate and udate != d_str:
            sp["_ud"] = udate
        if leg:
            sp["_leg"] = 1
        sp_map.setdefault(bkey, []).append(sp)
    return d_str, syn

def _unpack(raw, is_json=False):
    if not raw: return {} if is_json else set()
    dec = zlib.decompress(base64.b64decode(raw)).decode("utf-8")
    return json.loads(dec) if is_json else set(dec.splitlines())

_pack = lambda obj, is_json=False: base64.b64encode(zlib.compress((json.dumps(obj, separators=(",", ":"), ensure_ascii=False) if is_json else "\n".join(obj)).encode("utf-8"), 1)).decode("ascii")

def _reconstruct_sp(sp, dstr, syn, ws, mode, pv):
    res = sp.copy()
    if ws and "workspace_hash" not in res:
        res["workspace_hash"] = ws
    if "synthetic" not in res:
        res["synthetic"] = bool(syn)
    if "schema_version" not in res:
        res["schema_version"] = 2
    if dstr and "date_local" not in res:
        res["date_local"] = dstr
    if mode and "mode" not in res:
        res["mode"] = mode
    if pv and "policy_version" not in res:
        res["policy_version"] = pv
    if "ts" in res and "ts_utc" not in res:
        res["ts_utc"] = res["ts"]
    if "event" in res and "event_type" not in res:
        res["event_type"] = res["event"]
    return res

def _scan_inode(fpath: Path, dev: int, ino: int, size: int, mtime_ns: int, is_active: bool, *, seen_eids, seen_aids, base=None):
    buckets = {bk: {**b, "sa": list(b["sa"]), "sw": list(b.get("sw") or [0] * 8), "ev": dict(b["ev"]), "ep": {ek: [list(p) for p in ep] for ek, ep in b["ep"].items()}, "inelig_r": dict(b["inelig_r"])} for bk, b in base["buckets"].items()} if base else {}
    sp_map = ({bk: list(v) for bk, v in (base["sp_map"] if base.get("sp_map") is not None else _unpack(base.get("sp_z"), True)).items()}) if base else {}
    own_eids = _unpack(base.get("eids_z")) if base else set()
    own_aids = _unpack(base.get("aids_z")) if base else set()
    phys, parsed, mal, dups, offset, ptail = (base["phys"], base["parsed"], base["mal"], 0, base["offset"], False) if base else (0, 0, 0, 0, 0, False)
    (fa, la), (fns, lns) = (base["b_all"] if base else (None, None)), (base.get("b_ns") or (None, None) if base else (None, None))
    bk_cache: list = [None]
    with open(fpath, "rb") as fh:
        if offset > 0:
            fh.seek(offset)
        data = fh.read()
    if data:
        ptail = is_active and not data.endswith(b"\n")
        chunk = (data[:(nl + 1)] if (nl := data.rfind(b"\n")) >= 0 else b"") if ptail else data
        if chunk:
            txt = chunk.decode("utf-8", errors="replace")
            trigs = []
            if "@" in txt:
                trigs.append("@")
            if "/" in txt:
                for t in ("/home", "/Users", "/public", "/tmp", "/root", "/var", "/opt", "/mnt", "/run/user", "~/"):
                    if t in txt:
                        trigs.append(t)
            if "\\" in txt:
                for t in ("\\u", "\\/"):
                    if t in txt:
                        trigs.append(t)
            has_trig = bool(trigs)
            san_re = re.compile("|".join(map(re.escape, trigs))) if has_trig else None
            has_na, fast_off = (not txt.isascii()), (b"\r" not in chunk)
            dec, em_re = _JSON_DECODE, _EMOJI_RE
            for rl in txt.splitlines():
                offset += (len(rl) + 1) if (fast_off or rl.isascii()) else (len(rl.encode("utf-8")) + 1)
                if not rl or rl.isspace():
                    continue
                phys += 1
                try:
                    clean = dec(rl)
                except json.JSONDecodeError:
                    mal += 1
                    continue
                if type(clean) is not dict:
                    mal += 1
                    continue
                if (has_trig and san_re.search(rl) is not None) or (has_na and not rl.isascii() and em_re.search(rl) is not None):
                    clean = _sanitize_obj(clean)
                parsed += 1
                eid_o = clean.get("event_id")
                eid = eid_o.strip() if type(eid_o) is str else str(eid_o or "").strip()
                if eid:
                    if eid in seen_eids:
                        dups += 1
                        continue
                    seen_eids.add(eid)
                    own_eids.add(eid)
                ev_o = clean.get("event")
                ev_raw = ev_o.strip() if type(ev_o) is str else str(ev_o or "").strip()
                sv = clean.get("schema_version")
                maj = sv if type(sv) is int else (int(sv) if type(sv) is float else (int(m.group(1)) if type(sv) is str and (m := re.match(r"^\s*(\d+)", sv)) else 0))
                if maj < 2 or not eid or not ev_raw:
                    leg = True
                elif ev_raw == "guard_decision":
                    did_c = clean.get("decision_id")
                    leg = (not (did_c.strip() if type(did_c) is str else str(did_c or "").strip())) or (type(clean.get("eligible")) is not bool) or (type(clean.get("candidate")) is not bool)
                else:
                    leg = False
                bulk_sa = True
                if not leg and ev_raw == "stop_audit" and not clean.get("decision_id"):
                    aid_o = clean.get("audit_id") or eid
                    aid = aid_o.strip() if type(aid_o) is str else str(aid_o or "").strip()
                    if aid:
                        if aid in seen_aids:
                            bulk_sa = False
                        else:
                            seen_aids.add(aid)
                            own_aids.add(aid)
                d_str, syn = _ingest_ev(buckets, sp_map, clean, leg=leg, ev_raw=ev_raw, bulk_sa=bulk_sa, bk_cache=bk_cache)
                if d_str:
                    fa, la = (fa or d_str), d_str
                    if not syn:
                        fns, lns = (fns or d_str), d_str
    h_sha, t_sha = _boundary_sha1(fpath, offset)
    entry = {"dev": dev, "ino": ino, "size": size, "mtime_ns": mtime_ns, "offset": offset, "partial_tail": ptail, "head_sha1": h_sha, "tail_sha1": t_sha, "phys": phys, "parsed": parsed, "mal": mal, "b_all": [fa, la], "eids_z": _pack(own_eids), "aids_z": _pack(own_aids) if own_aids else "", "buckets": buckets, "sp_map": sp_map}
    if is_active:
        entry["b_ns"] = [fns, lns]
    return entry, dups

def _load_or_update_inodes(t_dir: Path, stamps, arch_ex, max_arch: int, b_cache, *, window_days: int, include_synthetic: bool, ws_filter, apply_skip_older=True):
    _bnds = lambda c, bk, fp, inc_s: tuple(c[bk]) if (isinstance(c, dict) and isinstance(c.get(bk), list) and len(c[bk]) == 2) else _sample_bounds(fp, include_synthetic=inc_s)
    valid = isinstance(b_cache, dict) and b_cache.get("version") == _FUNNEL_CACHE_VERSION and b_cache.get("read_cache_rev") == _READ_CACHE_REV and isinstance(b_cache.get("inodes"), dict)
    c_inodes, skip_b = (b_cache["inodes"] if valid else {}), None
    if apply_skip_older and ws_filter is None and any(arch_ex.values()):
        for fn, suf, dev, ino, _sz, _mt, _ia in stamps:
            if suf == "":
                fd, ld = _bnds(c_inodes.get(f"{dev}:{ino}"), "b_all" if include_synthetic else "b_ns", t_dir / fn, include_synthetic)
                if (anc := max(d for d in (fd, ld) if d) if (fd or ld) else None): skip_b = _skip_before((datetime.strptime(anc, "%Y-%m-%d").date() - timedelta(days=window_days - 1)).strftime("%Y-%m-%d")) if _is_date(anc) else None
                break
    read_stamps, skipped, earliest, new_inodes, dirty = [], [], None, {}, not valid
    for sr in stamps:
        fn, _s_, dev, ino, _sz, _mt, ia = sr
        ik = f"{dev}:{ino}"
        if not ia and skip_b is not None:
            fd, ld = _bnds(c_inodes.get(ik), "b_all", t_dir / fn, True)
            if fd and ld and max(fd, ld) < skip_b:
                skipped.append(fn)
                earliest = min(fd, ld) if (earliest is None or min(fd, ld) < earliest) else earliest
                if ik in c_inodes: new_inodes[ik] = c_inodes[ik]
                continue
        read_stamps.append(sr)

    def _run_pass(use_cache):
        se, sa, ps, ord_e, dups = set(), set(), [], [], (int(b_cache.get("last_dup_eids", 0)) if use_cache else 0)
        for fn, _s_, dev, ino, sz, mt, ia in read_stamps:
            ik, is_act, ce = f"{dev}:{ino}", bool(ia), (c_inodes.get(f"{dev}:{ino}") if use_cache else None)
            same_id = isinstance(ce, dict) and (ce.get("dev"), ce.get("ino"), ce.get("prev_sig")) == (dev, ino, ps)
            if same_id and (ce.get("size"), ce.get("mtime_ns")) == (sz, mt) and (is_act or not ce.get("partial_tail")):
                ent = ce
                se.update(_unpack(ce.get("eids_z")))
                if ce.get("aids_z"):
                    sa.update(_unpack(ce["aids_z"]))
            else:
                if use_cache:
                    if not (same_id and isinstance(ce.get("offset"), int) and isinstance(ce.get("size"), int) and sz >= ce["offset"] and sz >= ce["size"] and (sz > ce["size"] or mt == ce.get("mtime_ns", -1) or (not is_act and ce.get("partial_tail"))) and ce.get("head_sha1") and ce.get("tail_sha1") and _boundary_sha1(t_dir / fn, ce["offset"]) == (ce["head_sha1"], ce["tail_sha1"])): return [], 0, True
                    se.update(_unpack(ce.get("eids_z")))
                    if ce.get("aids_z"):
                        sa.update(_unpack(ce["aids_z"]))
                ent, d_add = _scan_inode(t_dir / fn, dev, ino, sz, mt, is_act, seen_eids=se, seen_aids=sa, base=ce if use_cache else None)
                ent["prev_sig"], dups = [list(x) for x in ps], dups + d_add
            new_inodes[ik] = ent
            ord_e.append(ent)
            ps.append([dev, ino, ent["offset"]])
        return ord_e, dups, False

    ordered, dup_eids, need_rb = _run_pass(valid)
    if need_rb:
        new_inodes.clear()
        ordered, dup_eids, _ = _run_pass(False)
        dirty = True
    if set(new_inodes) != set(c_inodes) or any(e is not c_inodes.get(ik) for ik, e in new_inodes.items()): dirty = True
    rm = _funnel_rm([r[0] for r in read_stamps], skipped, earliest, sum(e["phys"] + int(e["partial_tail"]) for e in ordered), sum(e["parsed"] for e in ordered), sum(e["mal"] for e in ordered), dup_eids, any(e["partial_tail"] for e in ordered), max_arch, arch_ex)
    return ordered, rm, new_inodes, dirty

def _summarize_slice(bkts, sp_v2, now_utc, *, cross_ev=(), need_ops=True, need_runs=False):
    seen_gd, started_ts, started_sess, collected, stop_cands, raw_runs = set(), {}, {}, set(), [], []
    sets, act_sets = collections.defaultdict(set), collections.defaultdict(set)
    trig_dids, trig_id_to_did, ep_to_dids, conv_keys, role_dids, skip_dids = set(), {}, collections.defaultdict(set), set(), set(), set()
    cand = elig = inelig = gd_cnt = 0
    inelig_r, by_reason, by_role, bg_skips = collections.Counter(), {r: 0 for r in _CANON_REASONS}, {r: 0 for r in _CANON_ROLES}, collections.Counter()

    for ev in sp_v2:
        g = ev.get
        en_o, did_o, act_o = g("event"), g("decision_id"), g("action")
        en = en_o.strip() if type(en_o) is str else str(en_o or "").strip()
        did = did_o.strip() if type(did_o) is str else str(did_o or "").strip()
        act = act_o.strip() if type(act_o) is str else str(act_o or "").strip()
        ok, is_trig = did or f"__eid:{g('event_id')}", (en == "guard_decision" and act in _TRIG_ACTS)
        if en == "guard_decision" and did and did not in seen_gd:
            seen_gd.add(did)
            gd_cnt += 1
            if g("candidate") is True:
                cand += 1
            if (el := g("eligible")) is True:
                elig += 1
            elif el is False:
                inelig += 1
                ir_o = g("reason")
                ir = (ir_o.strip() if type(ir_o) is str else str(ir_o or "unspecified").strip()) or "unspecified"
                inelig_r[ir] += 1
            if g("unknown_width") is True:
                act_sets["unknown_width"].add(did)
            if (rc := _trig_reason(ev)) is not None:
                by_reason[rc] += 1
        elif en in ("unknown_width", "would_deny", "deny"):
            act_sets[en].add(ok)
        if is_trig or en == "prompt_nudge":
            act_sets[act if is_trig else "nudge"].add(ok)
            if (role := _role(ev)) and (is_trig or did not in role_dids):
                by_role[role] = by_role.get(role, 0) + 1
                role_dids.add(did if is_trig else ok)
        sr_o = g("bg_skip_reason")
        if (sr := sr_o.strip() if type(sr_o) is str else str(sr_o or "").strip()) and ((is_trig or en == "prompt_nudge") and did not in skip_dids or (en == "guard_decision" and did)):
            bg_skips[sr] += 1
            skip_dids.add((did if is_trig else ok) if (is_trig or en == "prompt_nudge") else did)
        if not need_ops:
            continue

        ek = _ep_tuple(ev)
        res_o = g("result") or g("status")
        res_s = res_o.strip().lower() if type(res_o) is str else str(res_o or "").strip().lower()
        if en == "stop_audit" and not g("_sa_ep") and res_s in ("collected", "pack_or_relay_uncollected", "background_in_flight", "not_applicable"):
            aid_o = g("audit_id") or g("event_id")
            if (aid := aid_o.strip() if type(aid_o) is str else str(aid_o or "").strip()):
                sets[res_s].add(aid)
        if ek is not None:
            ts_e = _parse_ts(g("ts") or g("ts_utc"))
            sh_o = g("session_hash")
            sh = sh_o.strip() if type(sh_o) is str else str(sh_o or "").strip()
            if en == "bridge_started" and (ek not in started_ts or (ts_e is not None and (started_ts[ek] is None or ts_e < started_ts[ek]))):
                started_ts[ek] = ts_e
                if sh:
                    started_sess[ek] = sh
            elif en == "bridge_collected":
                collected.add(ek)
            elif en == "stop_audit" and res_s == "collected":
                stop_cands.append((ek, ts_e, sh))
        if need_runs:
            if is_trig or en == "prompt_nudge":
                trig_dids.add(ok)
                tid_o = g("trigger_id")
                if (tid := tid_o.strip() if type(tid_o) is str else str(tid_o or "").strip()):
                    trig_id_to_did[tid] = ok
                if ek is not None:
                    ep_to_dids[ek].add(ok)
            elif en in ("bridge_run", "bridge_started", "bridge_collected"):
                ld_o, tid_o = g("last_decision_id"), g("trigger_id")
                d_id = did or (ld_o.strip() if type(ld_o) is str else str(ld_o or "").strip())
                t_id = tid_o.strip() if type(tid_o) is str else str(tid_o or "").strip()
                if d_id in trig_dids:
                    conv_keys.add(d_id)
                elif t_id in trig_id_to_did:
                    conv_keys.add(trig_id_to_did[t_id])
                elif ek in ep_to_dids:
                    conv_keys.update(ep_to_dids[ek])
                if en == "bridge_run":
                    raw_runs.append(ev)

    gd_n = nm = sa_c = sa_u = sa_bg = sa_na = 0
    for b in bkts:
        gd_n, cand, elig, inelig, nm = gd_n + b["gd_n"], cand + b["cand"], elig + b["elig"], inelig + b["inelig"], nm + b["nm"]
        sa = b["sa"]
        sa_c, sa_u, sa_bg, sa_na = sa_c + sa[0], sa_u + sa[1], sa_bg + sa[2], sa_na + sa[3]
        inelig_r.update(b["inelig_r"])
    by_reason["near_miss"] += nm
    dec = {"total_guard_decisions": gd_cnt + gd_n, "candidate": cand, "eligible": elig, "ineligible": inelig, "ineligible_by_reason": dict(sorted(inelig_r.items())), **{k: len(act_sets[k]) for k in ("unknown_width", "nudge", "would_deny", "deny")}, "by_reason": by_reason, "by_role": by_role, "bg_skip_reasons": dict(sorted(bg_skips.items()))}
    if not need_ops: return dec, None, None, None, None

    if started_ts:
        for ev in cross_ev:
            en = _s(ev, "event")
            if (en == "bridge_collected" or (en == "stop_audit" and (_s(ev, "result") or _s(ev, "status")).lower() == "collected")) and (ek := _ep_tuple(ev)) is not None and ek not in collected:
                stop_cands.append((ek, _parse_ts(ev.get("ts") or ev.get("ts_utc")), _s(ev, "session_hash")))
        for ek, ets, esess in stop_cands:
            if ek in started_ts and ek not in collected and not ((ss := started_sess.get(ek, "")) and esess and ss != esess) and not (started_ts[ek] is not None and ets is not None and ets < started_ts[ek] - timedelta(seconds=5)): collected.add(ek)
    matured = {ek for ek, sts in started_ts.items() if ek in collected or (sts is not None and (now_utc - sts).total_seconds() >= BRIDGE_MATURE_SECONDS)}
    mc, now_ep = len(matured), now_utc.timestamp()
    next_mat = min((m for ek, st in started_ts.items() if ek not in collected and st is not None and (m := st.timestamp() + BRIDGE_MATURE_SECONDS) > now_ep), default=None)
    br = {"started_episodes": len(started_ts), "matured_started_episodes": mc, "collected_episodes": len(collected), "collection_rate": round(len(matured & collected) / mc, 6) if mc > 0 else None}
    app_ids = sets["collected"] | sets["pack_or_relay_uncollected"]
    app_n, unc_n = len(app_ids) + sa_c + sa_u, len(sets["pack_or_relay_uncollected"]) + sa_u
    sa = {"applicable_audits": app_n, "pack_or_relay_uncollected": unc_n, "background_in_flight_audits": len(sets["background_in_flight"] - app_ids) + sa_bg, "not_applicable_audits": len(sets["not_applicable"]) + sa_na, "uncollected_rate": round(unc_n / app_n, 6) if app_n > 0 else None}

    runs_out = None
    if need_runs:
        rg, ds = {}, {}
        for ev in raw_runs:
            tid, task_id, did, st = _s(ev, "trigger_id"), _s(ev, "task_id"), _s(ev, "decision_id") or _s(ev, "last_decision_id"), _s(ev, "status", "start").lower()
            rkey = f"trig:{tid}" if tid else (f"task:{task_id}" if task_id else (f"dec:{did}" if did else f"ev:{_s(ev, 'event_id')}"))
            if did and rkey.startswith(("task:", "trig:")) and did in ds and (old := rg.pop(ds.pop(did), None)) is not None and rkey not in rg: rg[rkey] = old
            if (cur := rg.get(rkey)) is None:
                rg[rkey] = dict(ev)
                if did and rkey[:4] == "dec:" and st in ("start", "queued"): ds[did] = rkey
            else:
                keep_new = _RUN_PRIO.get(st, 0) >= _RUN_PRIO.get(_s(cur, "status", "start").lower(), 0)
                for k, v in ev.items():
                    if v not in (None, "") and (keep_new or k not in cur or cur[k] in (None, "")): cur[k] = v
        byst, rbr, crole = collections.Counter(), {r: 0 for r in _CANON_ROLES}, dict(by_role)
        for ev in rg.values():
            byst[_s(ev, "status", "start").lower()] += 1
            if (role := _role(ev)):
                rbr[role] = rbr.get(role, 0) + 1
                if not (did := _s(ev, "decision_id") or _s(ev, "last_decision_id")) or did not in role_dids:
                    crole[role] = crole.get(role, 0) + 1
                    if did: role_dids.add(did)
        nt, cn = len(trig_dids), min(len(trig_dids), len(conv_keys)) if trig_dids else 0
        runs_out = {"total_runs": len(rg), "by_status": dict(sorted(byst.items())), "by_role": rbr, "combined_by_role": crole, "nudges_total": nt, "converted_nudges": cn, "conversion_rate_pct": round(100.0 * cn / nt, 1) if nt > 0 else 0.0}
    return dec, br, sa, runs_out, next_mat

def _build_rate_readiness_check(*, sample_n: int, min_sample: int, rate: Optional[float], threshold: float, op: str) -> Dict[str, Any]:
    """Build a readiness rate check preserving passed=False when sample < min_sample."""
    rate_ok, enough = rate is not None and ((rate >= threshold) if op == ">=" else (rate <= threshold)), int(sample_n) >= int(min_sample)
    passed = enough and rate_ok
    return {"passed": passed, "status": "PASS" if passed else ("INSUFFICIENT_SAMPLE" if (not enough and (rate is None or rate_ok)) else "FAIL"), "sample_count": int(sample_n), "min_sample": int(min_sample), "actual": rate, "required": f"{op} {threshold}"}

def _evaluate_readiness(pv_dec, pv_br, pv_sa, *, active_pv, pv_dates, soft_nudges, malformed_lines, win_inc):
    el_n, cand_n, eff_deny = pv_dec["eligible"], pv_dec["candidate"], pv_dec["would_deny"] + int(pv_dec.get("deny", 0))
    uw_rate, mat_n, app_aud = (round(int(pv_dec.get("unknown_width") or 0) / cand_n, 6) if cand_n > 0 else None), pv_br["matured_started_episodes"], pv_sa["applicable_audits"]
    d_objs = sorted(datetime.strptime(d, "%Y-%m-%d").date() for d in pv_dates if _DATE_RE.match(d))
    cov_days, act_days = ((d_objs[-1] - d_objs[0]).days + 1 if d_objs else 0), len(pv_dates)
    _ge = lambda sp: {k: {"passed": v >= thr, "actual": v, "required": f">= {thr}"} for k, v, thr in sp}
    checks = _ge((("coverage_days", cov_days, READINESS_MIN_COVERAGE_DAYS), ("active_days", act_days, READINESS_MIN_ACTIVE_DAYS), ("eligible_decisions", el_n, READINESS_MIN_ELIGIBLE), ("would_deny_decisions", eff_deny, READINESS_MIN_WOULD_DENY), ("matured_started_episodes", mat_n, READINESS_MIN_MATURED_EPISODES), ("applicable_stop_audits", app_aud, READINESS_MIN_APPLICABLE_AUDITS)))
    checks["rotation_window_complete"] = {"passed": not win_inc, "actual": not win_inc, "required": "True"}
    checks["unknown_width_rate"] = {"passed": cand_n > 0 and uw_rate is not None and uw_rate <= READINESS_MAX_UNKNOWN_WIDTH_RATE, "actual": uw_rate, "required": f"<= {READINESS_MAX_UNKNOWN_WIDTH_RATE}"}
    checks["malformed_lines"] = {"passed": malformed_lines == 0, "actual": malformed_lines, "required": "== 0"}
    checks["bridge_collection_rate"] = _build_rate_readiness_check(sample_n=mat_n, min_sample=READINESS_MIN_MATURED_EPISODES, rate=pv_br["collection_rate"], threshold=READINESS_MIN_COLLECTION_RATE, op=">=")
    checks["stop_audit_uncollected_rate"] = _build_rate_readiness_check(sample_n=app_aud, min_sample=READINESS_MIN_APPLICABLE_AUDITS, rate=pv_sa["uncollected_rate"], threshold=READINESS_MAX_UNCOLLECTED_RATE, op="<=")
    prag = _ge((("active_days_gte_5", act_days, 5), ("eligible_gte_20", el_n, 20), ("signal_hits_gte_5", eff_deny + soft_nudges, 5), ("collected_episodes_gte_3", pv_br["collected_episodes"], 3)))
    prag["unknown_width_lte_0_15"] = {"passed": uw_rate is None or uw_rate <= 0.15, "actual": uw_rate, "required": "<= 0.15"}
    prag["malformed_lines_eq_0"] = {"passed": malformed_lines == 0, "actual": malformed_lines, "required": "== 0"}
    failed, pf = [k for k, v in checks.items() if not v["passed"]], [k for k, v in prag.items() if not v["passed"]]
    return {"status": "READY_FOR_REVIEW" if (active_pv is not None and not failed) else "INSUFFICIENT_DATA", "human_review_required": True, "auto_enforce_allowed": False, "policy_version": active_pv, "coverage_days": cov_days, "active_days": act_days, "checks": checks, "failed_checks": failed, "advisory_readiness": {"shadow_to_advisory": "READY_FOR_ADVISORY", "advisory_to_enforce": "READY_FOR_PRAGMATIC_ENFORCE" if not pf else "COLLECTING", "checks": prag, "failed_checks": pf}}

_NON_USER_BRIDGE_RUN_SOURCES = frozenset(("log_compress", "swarm_sidecar", "swarm_sidecar_audit", "swarm_sidecar_log", "swarm_sidecar_digest"))
_new_aday = lambda: {**dict.fromkeys(("checks", "ov", "stop_unc", "tot", "ev", "hv", "rb", "bg", "br_ok", "br_err"), 0), "sw": [0] * 8, "by_r": {}, "by_a": {}, "st": {}, "co": {}, "td": {}, "td_ep": {}, "br_co": {}, "te": {}, "tr_ts": [], "ad_ts": [], "consumed_refs": [], "read_refs": [], "wave15a_refs": []}

def _read_metadata(ev):
    keys = _READ_KEYS + _WAVE15A_KEYS + ("artifact_content_sha256", "status", "consumed_by_agy", "raw_input_tokens_est",
                         "condensed_result_tokens_est", "raw_in", "cond_out")
    meta = {k: ev[k] for k in keys if ev.get(k) not in (None, "")}
    if not meta.get("trace_id") and ev.get("offload_id"):
        meta["trace_id"] = ev["offload_id"]
    return meta


def _wave15a_ref(ev):
    # Project timestamps/identifiers, not file names, prompts, responses or notes.
    return {
        **_read_metadata(ev),
        "event": (_s(ev, "event_type") or _s(ev, "event")).lower(),
        "ts_epoch": _ev_ep(ev),
        "session_hash": (_s(ev, "session_hash") or _s(ev, "session_key")
                         or _s(ev, "conversation_hash") or _s(ev, "root_session_hash")),
        "task_id": _s(ev, "task_id") or _s(ev, "job_id"),
        "agy_session_id": _s(ev, "agy_session_id"),
        "file_sha": _s(ev, "file_sha"),
    }


def _digest_ref(row):
    return {**_read_metadata(row), **{k: _s(row, k) for k in ("file_sha", "task_id", "digest_key")}}


def _append_consumed_ref(d, sp, ep_ts, *, source_kind, file_sha="", task_id="", digest_key=""):
    d["consumed_refs"].append({
        **_read_metadata(sp),
        "event": _s(sp, "event") or _s(sp, "event_type"),
        "ts_epoch": float(ep_ts) if ep_ts is not None else 0.0,
        "agy_session_id": _s(sp, "agy_session_id"),
        "cache_epoch_id": _s(sp, "cache_epoch_id"),
        "session_hash": _s(sp, "session_hash") or _s(sp, "session_key"),
        "task_id": task_id,
        "job_id": _s(sp, "job_id"),
        "file_sha": file_sha,
        "digest_key": digest_key,
        "source_kind": source_kind,
    })

def _expand_consumed_refs(d, sp, ep_ts, sess_key, ep_k, *, source_kind):
    if isinstance(sp.get("digest_refs"), list) and sp["digest_refs"]:
        # Rich references preserve each file's own attempt and range, without
        # cross-joining independent parallel arrays or counting both formats.
        for item in sp["digest_refs"]:
            if not isinstance(item, dict):
                continue
            row = {**sp, **_digest_ref(item)}
            if not any(row.get(k) for k in ("task_id", "digest_key", "artifact_content_sha256", "file_sha")):
                continue
            if ep_ts is not None:
                d["ad_ts"].append([ep_ts, sess_key, _s(sp, "last_decision_id") or _s(sp, "decision_id"), ep_k])
            _append_consumed_ref(d, row, ep_ts, source_kind=source_kind,
                                 file_sha=_s(row, "file_sha") or _s(row, "artifact_content_sha256"),
                                 task_id=_s(row, "task_id"), digest_key=_s(row, "digest_key"))
        return True
    dks = [str(x).strip() if x is not None else "" for x in sp["digest_keys"]] if (isinstance(sp.get("digest_keys"), list) and sp["digest_keys"]) else ([_s(sp, "digest_key")] if _s(sp, "digest_key") else [])
    fshas = [str(x).strip() if x is not None else "" for x in sp["file_shas"]] if (isinstance(sp.get("file_shas"), list) and sp["file_shas"]) else ([fsh] if (fsh := _s(sp, "file_sha") or _s(sp, "artifact_content_sha256")) else [])
    tids = [str(x).strip() if x is not None else "" for x in sp["task_ids"]] if (isinstance(sp.get("task_ids"), list) and sp["task_ids"]) else ([_s(sp, "task_id")] if _s(sp, "task_id") else [])
    n_refs = max(len(dks), len(fshas), len(tids))
    if n_refs <= 0 or not (any(dks) or any(fshas) or any(tids)):
        return False
    if ep_ts is not None:
        d["ad_ts"].append([ep_ts, sess_key, _s(sp, "last_decision_id") or _s(sp, "decision_id"), ep_k])
    for idx_r in range(n_refs):
        _append_consumed_ref(d, sp, ep_ts, source_kind=source_kind, file_sha=fshas[idx_r] if idx_r < len(fshas) else "", task_id=tids[idx_r] if idx_r < len(tids) else "", digest_key=dks[idx_r] if idx_r < len(dks) else "")
    return True

def _fold_auto_sp(d, sp, eff_d, ws=""):
    et, ud = (_s(sp, "event_type") or _s(sp, "event")).lower(), _s(sp, "_ud") or _udate(sp) or eff_d
    sess_key = _s(sp, "session_hash") or _s(sp, "session_key") or _s(sp, "conversation_hash") or _s(sp, "workspace_hash") or ws
    ep_k = f"{sess_key}\x1f{sp.get('episode_id') or 1}"
    ep_ts = _ev_ep(sp)
    if et in _WAVE15A_EVENTS:
        d["wave15a_refs"].append(_wave15a_ref(sp))
    if et in _READ_EVENTS or et == "bridge_result_consumed":
        if _s(sp, "status", "ok").lower() not in ("ok", "success", "complete", "done"):
            return
        if et in _READ_EVENTS:
            d["read_refs"].append({
                **_read_metadata(sp), "event": et, "ts_epoch": ep_ts,
                "session_hash": _s(sp, "session_hash") or _s(sp, "session_key"),
                **{k: _s(sp, k) for k in ("agy_session_id", "task_id", "cache_epoch_id", "file_sha", "digest_key")},
            })
            return
        if sp.get("consumed_by_agy") is False:
            return
    if sp.get("_ov_ts"):
        if ep_ts is not None:
            d["tr_ts"].append([ep_ts, sess_key, _s(sp, "decision_id"), ep_k])
        return
    if et == "guard_decision":
        d["checks"] += 1
        act, rsn = _s(sp, "action", "none").lower(), _s(sp, "reason", "below_threshold").lower()
        d["ov"] += int(rsn == "override_local_only")
        if rsn == "override_local_only" and act not in _TRIG_ACTS and ep_ts is not None:
            d["tr_ts"].append([ep_ts, sess_key, _s(sp, "decision_id"), ep_k])
        if act in _TRIG_ACTS:
            w = 1 + max(0, _gi(sp, "suppressed_count"))
            d["tot"], d["by_a"][act], d["by_r"][rsn] = d["tot"] + w, d["by_a"].get(act, 0) + w, d["by_r"].get(rsn, 0) + w
            if sp.get("background_dispatched"): d["bg"] += w
            rk = "ev" if rsn == "everyday_intent_prompt" else ("hv" if rsn == "heavy_intent_prompt" else ("rb" if rsn in _USAGE_RB_REASONS else ""))
            if rk: d[rk] += w
            if (did := _s(sp, "decision_id")):
                d["td"][did] = ud
                d["td_ep"][did] = ep_k
            d["te"][ep_k] = ud
            if ep_ts is not None:
                d["tr_ts"].append([ep_ts, sess_key, did, ep_k])
    elif et in ("bridge_started", "bridge_collected"):
        ldid = _s(sp, "last_decision_id")
        d["st" if et == "bridge_started" else "co"][ep_k] = ldid
        if ep_ts is not None:
            d["ad_ts"].append([ep_ts, sess_key, ldid or _s(sp, "decision_id"), ep_k])
    elif et == "stop_audit":
        st_sa, res_sa = _s(sp, "status").lower(), _s(sp, "result").lower()
        if st_sa == "pack_or_relay_uncollected": d["stop_unc"] += 1
        if st_sa == "collected" or (not st_sa and res_sa == "collected"):
            fsha_sa, tid_sa, dk_sa = _s(sp, "file_sha") or _s(sp, "artifact_content_sha256"), _s(sp, "task_id"), _s(sp, "digest_key")
            if any((tid_sa, _s(sp, "job_id"), fsha_sa, dk_sa)):
                _append_consumed_ref(d, sp, ep_ts, source_kind=_s(sp, "source_kind") or "stop_audit", file_sha=fsha_sa, task_id=tid_sa, digest_key=dk_sa)
    elif et == "bridge_run":
        st = _s(sp, "status", "start").lower()
        if st in ("complete", "ok"):
            d["br_ok"] += 1
            did_br = _s(sp, "last_decision_id") or _s(sp, "decision_id")
            if did_br and _s(sp, "source").lower() not in _NON_USER_BRIDGE_RUN_SOURCES:
                d["br_co"][did_br] = ep_k
            if ep_ts is not None:
                d["ad_ts"].append([ep_ts, sess_key, _s(sp, "decision_id") or _s(sp, "last_decision_id"), ep_k])
        elif st == "error": d["br_err"] += 1
    elif (sw_i := _SW_EV_IDX.get(et)) is not None: d["sw"][sw_i] += 1
    elif et == "swarm_digest_inlined":
        if not sp.get("_sw_counted"):
            t0_n, ca_n = _digest_inline_counts(sp)
            d["sw"][1] += t0_n
            d["sw"][2] += ca_n
        _expand_consumed_refs(d, sp, ep_ts, sess_key, ep_k, source_kind=_s(sp, "source_kind") or "swarm_digest_inlined")
    elif et == "bridge_result_consumed":
        sk_c = _s(sp, "source_kind") or "bridge_result_consumed"
        if not _expand_consumed_refs(d, sp, ep_ts, sess_key, ep_k, source_kind=sk_c):
            fsha_c, tid_c, dk_c = _s(sp, "file_sha") or _s(sp, "artifact_content_sha256"), _s(sp, "task_id"), _s(sp, "digest_key")
            if any((tid_c, _s(sp, "job_id"), fsha_c, dk_c, _s(sp, "file_hash"))):
                if ep_ts is not None:
                    d["ad_ts"].append([ep_ts, sess_key, _s(sp, "last_decision_id") or _s(sp, "decision_id"), ep_k])
                _append_consumed_ref(d, sp, ep_ts, source_kind=sk_c, file_sha=fsha_c, task_id=tid_c, digest_key=dk_c)

def _build_usage_daily(ordered_entries):
    days = {}
    for entry in ordered_entries:
        sp_map = entry["sp_map"] if entry.get("sp_map") is not None else _unpack(entry.get("sp_z"), True)
        for bkey, b in entry["buckets"].items():
            dstr, syn_s, ws, _m, _pv = bkey.split("\x1f", 4)
            d = days.setdefault(f"{dstr}|{syn_s}", _new_aday())
            d["checks"], d["ov"], d["stop_unc"] = d["checks"] + b["gd_n"] + b["leg_gd"], d["ov"] + b["ov"] + b["leg_ov"], d["stop_unc"] + b["sa"][4]
            bsw, dsw = b.get("sw") or (), d["sw"]
            for i in range(min(len(bsw), 8)): dsw[i] += bsw[i]
            for sp in (sp_map.get(bkey) or ()):
                _fold_auto_sp(d, sp, dstr, ws)
    return days

def _load_funnel_meta(t_dir: Path, max_arch: int):
    cp = t_dir / _FUNNEL_CACHE_FILE
    mc = _read_json_dict_safe(cp)
    return (mc if (isinstance(mc, dict) and mc.get("version") == _FUNNEL_CACHE_VERSION and mc.get("read_cache_rev") == _READ_CACHE_REV and mc.get("max_archives") == max_arch) else None), _stat_sig(cp)

def _save_funnel_caches(t_dir: Path, max_arch: int, snaps, usage_daily, new_inodes=None, dup_eids=0):
    if _is_pytest_prod(t_dir): return
    with contextlib.suppress(OSError):
        if (old_r := t_dir / _FUNNEL_ROWS_FILE).is_file(): old_r.unlink()
        _atomic_write_text(t_dir / _FUNNEL_CACHE_FILE, json.dumps({"version": _FUNNEL_CACHE_VERSION, "read_cache_rev": _READ_CACHE_REV, "max_archives": max_arch, "snapshots": snaps, **({"usage_daily": usage_daily} if usage_daily is not None else {})}, separators=(",", ":"), ensure_ascii=False), fsync=False)
        if new_inodes is not None:
            di = {ik: {**{k: v for k, v in e.items() if k != "sp_map"}, **({"sp_z": _pack(e["sp_map"], True)} if e.get("sp_map") else {})} for ik, e in new_inodes.items()}
            _atomic_write_text(t_dir / _FUNNEL_BUCKETS_FILE, json.dumps({"version": _FUNNEL_CACHE_VERSION, "read_cache_rev": _READ_CACHE_REV, "last_dup_eids": dup_eids, "inodes": di}, separators=(",", ":"), ensure_ascii=False), fsync=False)

def summarize_guard_funnel(telemetry_dir: Path, *, days: int = 14, include_synthetic: bool = False, workspace_hash: Optional[str] = None) -> Dict[str, Any]:
    """Read, deduplicate, aggregate, and evaluate readiness for guard_funnel.jsonl (+ .1..5)."""
    t_dir, window_days = Path(telemetry_dir).expanduser().resolve(), max(1, int(days))
    ws_filter = _stext(workspace_hash) if isinstance(workspace_hash, str) and workspace_hash.strip() else None
    now_utc, max_arch = datetime.now(timezone.utc), _resolve_funnel_max_archives()
    now_ep, (stamps, arch_ex) = now_utc.timestamp(), _collect_stamps(t_dir, max_arch)
    stamp_list, q_key = [[fn, ino, sz, mt] for fn, _s_, _dv, ino, sz, mt, _ia in stamps], f"{window_days}|{1 if include_synthetic else 0}|{ws_filter or ''}"
    _fresh = lambda nmat, ut, lt: (nmat is None or now_ep < float(nmat)) and ((not ut) or lt == _local_today_str())
    meta_sig = _stat_sig(t_dir / _FUNNEL_CACHE_FILE) if stamps else None
    if stamps and meta_sig is not None and (mem := _CACHES["snap"].get((str(t_dir), q_key))) is not None and mem[1] == meta_sig and mem[0] == stamp_list and _fresh(mem[2], mem[3], mem[4]): return mem[5]
    meta_cache, meta_sig = _load_funnel_meta(t_dir, max_arch) if stamps else (None, None)
    if meta_cache and isinstance(snap := (meta_cache.get("snapshots") or {}).get(q_key), dict) and snap.get("file_stamps") == stamp_list and isinstance(snap.get("summary"), dict) and _fresh(nmat := snap.get("next_maturity_epoch"), snap.get("uses_local_today"), snap.get("local_today")):
        return _cset("snap", (str(t_dir), q_key), (stamp_list, meta_sig, float(nmat) if nmat is not None else None, bool(snap.get("uses_local_today")), str(snap.get("local_today") or ""), snap["summary"]))[5]

    ordered_entries, rm, new_inodes, dirty = _load_or_update_inodes(t_dir, stamps, arch_ex, max_arch, _read_json_dict_safe(t_dir / _FUNNEL_BUCKETS_FILE) if stamps else None, window_days=window_days, include_synthetic=include_synthetic, ws_filter=ws_filter)
    fdates, sdates = [], []
    for e in ordered_entries:
        for bk in e["buckets"]:
            dstr, syn_s, ws, _, _ = bk.split("\x1f", 4)
            if dstr and (include_synthetic or not int(syn_s)):
                fdates.append(dstr)
                if ws_filter is None or ws == ws_filter: sdates.append(dstr)
    anchor_str, cutoff_str, window_days = _window_bounds(sdates or fdates, window_days)
    earliest_list = fdates + ([str(rm["earliest_skipped_date"])] if rm.get("earliest_skipped_date") else [])
    win_inc = bool(rm["has_archive_gap"]) or (bool(rm["has_oldest_archive"]) and ((not earliest_list) or min(earliest_list) > cutoff_str))

    win_b, synth_excl, cov0, cov1 = [], 0, None, None
    obs_cnt, obs_dids, obs_eps, obs_gd, sp_v2, by_m, by_p, by_m_dec, by_p_dec, pv_lat = collections.Counter(), collections.defaultdict(set), collections.defaultdict(set), 0, [], {}, {}, {}, {}, {}
    for entry in ordered_entries:
        sp_map = entry["sp_map"] if entry.get("sp_map") is not None else _unpack(entry.get("sp_z"), True)
        for bkey, b in entry["buckets"].items():
            dstr, syn_s, ws, mode, pv = bkey.split("\x1f", 4)
            if int(syn_s) and not include_synthetic: synth_excl += b["n"]
            elif ws_filter is None or ws == ws_filter:
                if b["ts0"] and (cov0 is None or b["ts0"] < cov0): cov0 = b["ts0"]
                if b["ts1"] and (cov1 is None or b["ts1"] > cov1): cov1 = b["ts1"]
                if dstr and dstr < cutoff_str: continue
                win_b.append(b)
                obs_cnt.update(b["ev"])
                for en, ep_l in b["ep"].items(): obs_eps[en].update(map(tuple, ep_l))
                obs_gd += b["gd_n"]
                b_sps, b_dec = [], []
                for sp in (sp_map.get(bkey) or ()):
                    if sp.get("_ov_ts") or sp.get("_sw_counted") or sp.get("_cons_only"):
                        continue
                    en = (sp.get("event") or sp.get("event_type") or "unknown")
                    if not sp.get("_sa_ep") and (did := sp.get("decision_id")):
                        obs_dids[en].add(str(did).strip())
                    if not sp.get("_leg") and ("schema_version" not in sp or not _is_legacy(sp)):
                        rev = _reconstruct_sp(sp, dstr, int(syn_s), ws, mode, pv)
                        sp_v2.append(rev)
                        b_sps.append(rev)
                        if en in ("guard_decision", "unknown_width", "would_deny", "deny", "prompt_nudge"):
                            b_dec.append(rev)
                if b_sps:
                    by_p.setdefault(pv or "unknown", []).extend(b_sps)
                if b_dec:
                    by_m_dec.setdefault(mode, ([], []))[1].extend(b_dec)
                    by_p_dec.setdefault(pv or "unknown", ([], []))[1].extend(b_dec)
                if b["n"] > b["leg"]:
                    by_m_dec.setdefault(mode, ([], []))[0].append((dstr, b))
                    by_p_dec.setdefault(pv or "unknown", ([], []))[0].append((dstr, b))
                    if pv and (pv not in pv_lat or b["rts1"] > pv_lat[pv]): pv_lat[pv] = b["rts1"]

    dec_all, br_all, sa_all, runs_sum, next_mat = _summarize_slice(win_b, sp_v2, now_utc, need_runs=True)
    dec_by_m, dec_by_p = {m: _summarize_slice([x[1] for x in bts], sps, now_utc, need_ops=False)[0] for m, (bts, sps) in sorted(by_m_dec.items())}, {p: _summarize_slice([x[1] for x in bts], sps, now_utc, need_ops=False)[0] for p, (bts, sps) in sorted(by_p_dec.items())}
    apv = max(pv_lat, key=lambda pv: (tuple((0, int(t)) if t.isdigit() else (1, t.lower()) for t in re.findall(r"\d+|[A-Za-z]+", pv or "")), pv, pv_lat[pv])) if pv_lat else None
    pv_bts, pv_sp = (by_p_dec.get(apv, ((), ()))[0], by_p.get(apv, ())) if apv is not None else ((), ())
    pv_soft = sum(b["sn"] for _, b in pv_bts) + sum(1 for ev in pv_sp if _s(ev, "event") == "soft_nudge" or (_s(ev, "event") == "guard_decision" and _s(ev, "action") == "nudge"))
    _, br_pv, sa_pv, _, _ = _summarize_slice([x[1] for x in pv_bts], pv_sp, now_utc, cross_ev=sp_v2)
    el, ca = dec_all["eligible"], dec_all["candidate"]
    sw_tot = [0] * 8
    for b in win_b:
        bsw = b.get("sw") or ()
        for i in range(min(len(bsw), 8)): sw_tot[i] += bsw[i]
    byst = runs_sum["by_status"]
    br_ok, br_err = int(byst.get("complete", 0)) + int(byst.get("ok", 0)), int(byst.get("error", 0))
    err_rate = round(100.0 * br_err / max(1, br_ok + br_err), 2) if (br_ok + br_err) > 0 else 0.0
    result = {
        "schema_version": 2, "window_days": window_days, "cutoff_date": cutoff_str, "anchor_date": anchor_str, "workspace_hash": ws_filter, "include_synthetic": bool(include_synthetic), "synthetic_included": bool(include_synthetic),
        "ingestion": {**{k: rm[k] for k in ("files_read", "physical_lines", "parsed_events", "malformed_lines", "duplicate_event_ids", "partial_tail")}, "legacy_events": sum(b["leg"] for b in win_b), "synthetic_excluded": synth_excl, "synthetic_included": bool(include_synthetic), "unique_events": sum(b["n"] for b in win_b), "coverage_start": cov0, "coverage_end": cov1, "window_incomplete_due_to_rotation": win_inc},
        "observations": {en: {"events": cnt, "distinct_decision_id": len(obs_dids.get(en, ())) + (obs_gd if en == "guard_decision" else 0), "distinct_episode_id": len(obs_eps.get(en, ()))} for en, cnt in sorted(obs_cnt.items())},
        "decisions": {**dec_all, "by_mode": dec_by_m, "by_policy_version": dec_by_p},
        "conversion": {**{f"{k}_rate": round(dec_all[k] / d, 6) if d > 0 else None for k, d in (("would_deny", el), ("deny", el), ("unknown_width", ca), ("nudge", el))}, "conversion_rate_pct": runs_sum["conversion_rate_pct"]},
        "by_reason": dict(dec_all["by_reason"]), "by_role": dict(runs_sum["combined_by_role"]), "bg_skip_reasons": dict(dec_all["bg_skip_reasons"]), "conversion_rate_pct": runs_sum["conversion_rate_pct"],
        "bridge_runs": {k: runs_sum[k] for k in ("total_runs", "by_status", "by_role", "nudges_total", "converted_nudges", "conversion_rate_pct")}, "bridge": br_all, "stop_audit": sa_all,
        "swarm_adoption": _swarm_adoption_dict(sw_tot), "bridge_error_rate_pct": err_rate,
        "readiness": _evaluate_readiness(dec_by_p.get(apv) or _summarize_slice((), (), now_utc, need_ops=False)[0], br_pv, sa_pv, active_pv=apv, pv_dates={d for d, b in pv_bts if d and b["n"] > b["leg"]}, soft_nudges=pv_soft, malformed_lines=rm["malformed_lines"], win_inc=win_inc),
    }
    if stamps:
        snaps = dict(meta_cache.get("snapshots") or {}) if (meta_cache and isinstance(meta_cache.get("snapshots"), dict)) else {}
        snaps[q_key] = {"file_stamps": stamp_list, "next_maturity_epoch": next_mat, "uses_local_today": not bool(sdates or fdates), "local_today": _local_today_str(), "summary": result}
        while len(snaps) > _FUNNEL_SNAPSHOT_LIMIT and (k0 := next(iter(snaps))) != q_key: snaps.pop(k0, None)
        usage_daily = meta_cache.get("usage_daily") if meta_cache else None
        if not rm["skipped_older_archives"] and (dirty or not isinstance(usage_daily, dict) or usage_daily.get("file_stamps") != stamp_list):
            usage_daily = _cset("uday", str(t_dir), (stamp_list, {"file_stamps": stamp_list, "days": _build_usage_daily(ordered_entries)}))[1]
        _save_funnel_caches(t_dir, max_arch, snaps, usage_daily, new_inodes if dirty else None, rm["duplicate_event_ids"])
        if (cst2 := _stat_sig(t_dir / _FUNNEL_CACHE_FILE)) is not None: _cset("snap", (str(t_dir), q_key), (stamp_list, cst2, next_mat, not bool(sdates or fdates), _local_today_str(), result))
    return result

def summarize_guard_funnel_auto_triggers(telemetry_dir: Path, *, today_only: bool = False, today_str: str = "", since_date: Optional[str] = None, include_synthetic: bool = False, since_ts: Optional[float] = None, until_ts: Optional[float] = None) -> Dict[str, Any]:
    """Day-granularity (or [since_ts, until_ts) exact) auto-trigger summary over the unified funnel bucket cache."""
    t_dir, eff_today, day_entries = Path(telemetry_dir).expanduser().resolve(), today_str or _local_today_str(), []
    if since_ts is not None or until_ts is not None:
        by_day = {}
        for ev in _read_guard_funnel_files(t_dir, cutoff_date_str=since_date)[0]:
            if (not include_synthetic and bool(ev.get("synthetic"))) or (ep := _ev_ep(ev)) is None or (since_ts is not None and ep < since_ts) or (until_ts is not None and ep >= until_ts): continue
            _fold_auto_sp(by_day.setdefault(ed := _udate(ev) or eff_today, _new_aday()), ev, ed)
        day_entries = list(by_day.items())
    elif (stamps_res := _collect_stamps(t_dir, max_arch := _resolve_funnel_max_archives()))[0]:
        stamps, arch_ex = stamps_res
        stamp_list, mem = [[fn, ino, sz, mt] for fn, _s_, _dv, ino, sz, mt, _ia in stamps], _CACHES["uday"].get(str(t_dir))
        usage_daily = mem[1] if (mem is not None and mem[0] == stamp_list) else None
        meta_cache = _load_funnel_meta(t_dir, max_arch)[0] if usage_daily is None else None
        if usage_daily is None and meta_cache and isinstance(ud := meta_cache.get("usage_daily"), dict) and ud.get("file_stamps") == stamp_list:
            usage_daily = _cset("uday", str(t_dir), (stamp_list, ud))[1]
        if usage_daily is None:
            ordered, rm, new_inodes, dirty = _load_or_update_inodes(t_dir, stamps, arch_ex, max_arch, _read_json_dict_safe(t_dir / _FUNNEL_BUCKETS_FILE), window_days=36500, include_synthetic=include_synthetic, ws_filter=None, apply_skip_older=False)
            usage_daily = _cset("uday", str(t_dir), (stamp_list, {"file_stamps": stamp_list, "days": _build_usage_daily(ordered)}))[1]
            _save_funnel_caches(t_dir, max_arch, dict(meta_cache.get("snapshots") or {}) if (meta_cache and isinstance(meta_cache.get("snapshots"), dict)) else {}, usage_daily, new_inodes if dirty else None, rm["duplicate_event_ids"])
        day_entries = [(dstr or eff_today, d) for dk, d in usage_daily["days"].items() for dstr, syn_s in (dk.split("|", 1),) if not ((int(syn_s) and not include_synthetic) or (today_only and (dstr or eff_today) != eff_today) or (not today_only and since_date and (dstr or eff_today) < since_date))]

    acc, trig_day, foll_day = _new_aday(), {}, {}
    for eff_d, d in day_entries:
        for k in ("checks", "tot", "ev", "hv", "rb", "bg", "ov", "stop_unc", "br_ok", "br_err"): acc[k] += d.get(k, 0)
        dsw = d.get("sw") or ()
        for i in range(min(len(dsw), 8)): acc["sw"][i] += dsw[i]
        for k in ("by_r", "by_a"):
            for sk, sv in (d.get(k) or {}).items(): acc[k][sk] = acc[k].get(sk, 0) + sv
        for k in ("st", "co", "td_ep", "br_co"): acc[k].update(d.get(k) or {})
        if d.get("tot"): trig_day[eff_d] = trig_day.get(eff_d, 0) + d["tot"]
        for did, ud in (d.get("td") or {}).items(): acc["td"][did] = ud or eff_d
        for ek, ud in (d.get("te") or {}).items(): acc["te"][ek] = ud or eff_d
        for k in ("tr_ts", "ad_ts", "consumed_refs", "read_refs", "wave15a_refs"):
            if (v_l := d.get(k)): acc[k].extend(v_l)
    followed = set()
    started_eps, collected_eps = set(acc["st"].keys()), set(acc["co"].keys())
    for ep_k, ldid in list(acc["st"].items()) + list(acc["co"].items()):
        canon_ep = acc["td_ep"].get(ldid) if (ldid and ldid in acc["td_ep"]) else ep_k
        if canon_ep not in followed and (td := (acc["td"].get(ldid) if (ldid and ldid in acc["td"]) else acc["te"].get(ep_k))) is not None:
            followed.add(canon_ep)
            foll_day[td] = foll_day.get(td, 0) + 1
    for did_br, raw_ep in acc["br_co"].items():
        if did_br in acc["td"]:
            canon_ep = acc["td_ep"].get(did_br) or raw_ep
            started_eps.add(canon_ep)
            collected_eps.add(canon_ep)
            if canon_ep not in followed:
                followed.add(canon_ep)
                td = acc["td"][did_br]
                foll_day[td] = foll_day.get(td, 0) + 1
    dist_ep, foll_n, br_ok, br_err = len(acc["te"]), len(followed), acc["br_ok"], acc["br_err"]
    denom = dist_ep if dist_ep > 0 else acc["tot"]
    err_rate = round(100.0 * br_err / max(1, br_ok + br_err), 2) if (br_ok + br_err) > 0 else 0.0
    return {"total_guard_checks": acc["checks"], "total_triggers": acc["tot"], "distinct_triggered_episodes": dist_ep, "everyday_triggers": acc["ev"], "heavy_triggers": acc["hv"], "read_budget_triggers": acc["rb"], "background_dispatched_triggers": acc["bg"], "override_local_only_count": acc["ov"], "by_reason": acc["by_r"], "by_action": acc["by_a"], "episodes_started": len(started_eps), "episodes_collected": len(collected_eps), "triggers_followed": foll_n, "conversion_rate_pct": min(100.0, round(100.0 * foll_n / denom, 1) if denom > 0 else 0.0), "stop_uncollected_count": acc["stop_unc"], "triggers_by_day": trig_day, "followed_by_day": foll_day, "swarm_adoption": _swarm_adoption_dict(acc["sw"]), "bridge_runs_completed": br_ok, "bridge_runs_errored": br_err, "bridge_error_rate_pct": err_rate, "trigger_events_ts": acc["tr_ts"], "adoption_events_ts": acc["ad_ts"], "consumed_refs": acc["consumed_refs"], "read_refs": acc["read_refs"], "wave15a_refs": acc["wave15a_refs"]}

def compute_usage_report(telemetry_dir: Path, *, days: int = 14, include_synthetic: bool = False, include_uncollected: bool = False, workspace_hash: Optional[str] = None) -> Dict[str, Any]:
    """Compute unified trigger-observability and offload usage summary from telemetry_dir or bridge_root."""
    cand, w_days = Path(telemetry_dir).expanduser().resolve(), max(1, int(days))
    t_dir = (cand / "telemetry").resolve() if (not (cand / "guard_funnel.jsonl").is_file() and not (cand / "offload_events.jsonl").is_file() and (cand / "telemetry").is_dir()) else cand
    gf = summarize_guard_funnel(t_dir, days=w_days, include_synthetic=include_synthetic, workspace_hash=workspace_hash)
    offload, anchor_str, cutoff_str, _ = _summarize_offload_window(t_dir / "offload_events.jsonl", days=w_days, include_synthetic=include_synthetic, include_uncollected=include_uncollected)
    by_role = dict(gf.get("by_role") or {r: 0 for r in _CANON_ROLES})
    if sum(by_role.values()) == 0:
        for mn, st in offload["by_web_model"].items():
            if mn and mn != "unspecified":
                nr = normalize_role_label(mn)
                by_role[nr] = by_role.get(nr, 0) + _gi(st, "tasks")
    return {"schema_version": ANALYTICS_VERSION, "window_days": w_days, "cutoff_date": cutoff_str, "anchor_date": anchor_str, "include_synthetic": bool(include_synthetic), "by_reason": dict(gf["by_reason"]), "by_role": by_role, "bg_skip_reasons": dict(gf["bg_skip_reasons"]), "conversion_rate_pct": gf["conversion_rate_pct"], "bridge_runs": dict(gf["bridge_runs"]), "guard_funnel": gf, "offload_summary": offload}

def build_analytics_report(telemetry_dir: Path, *, days: int = 14, since_iso: Optional[str] = None, until_iso: Optional[str] = None, complete_days_only: bool = False, include_synthetic: bool = False, include_uncollected: bool = False, usage_json_path: Optional[Path] = None, usage_by_day_md_path: Optional[Path] = None) -> Dict[str, Any]:
    """Build Before/After AGY + offload attribution report dictionary."""
    t_dir = Path(telemetry_dir).expanduser().resolve()
    json_p, md_p = (Path(usage_json_path).expanduser() if usage_json_path is not None else DEFAULT_USAGE_JSON_PATH.expanduser()), (Path(usage_by_day_md_path).expanduser() if usage_by_day_md_path is not None else DEFAULT_USAGE_BY_DAY_MD_PATH.expanduser())
    loaded_b = _read_json_cached(t_dir / "baseline_before_bridge.json", sanitize=True)
    baseline_frozen, baseline = (loaded_b is not None), (loaded_b if loaded_b is not None else _build_baseline(json_p, md_p, frozen_at_utc=None))
    b_date = _stext(baseline.get("baseline_date") or _local_today_str())
    daily_map = {str(r["date"]): r for r in (baseline.get("daily_totals") or []) if isinstance(r, dict) and r.get("date")}
    for r in parse_usage_by_day_markdown(md_p):
        if not (baseline_frozen and str(r["date"]) <= b_date): daily_map[str(r["date"])] = r
    all_daily = [daily_map[d] for d in sorted(daily_map)]
    offload, anchor_str, cutoff_str, w_days = _summarize_offload_window(t_dir / "offload_events.jsonl", days=days, include_synthetic=include_synthetic, include_uncollected=include_uncollected, extra_dates=[r["date"] for r in all_daily], since_ts=_parse_iso_epoch(since_iso), until_ts=_parse_iso_epoch(until_iso), with_scenarios=True)
    today_str = _local_today_str()
    win_daily = [r for r in all_daily if str(r["date"]) >= cutoff_str]
    inc_excl = [str(r["date"]) for r in win_daily if complete_days_only and str(r.get("date") or "") == today_str]
    if complete_days_only: win_daily = [r for r in win_daily if str(r.get("date") or "") != today_str]
    pre_rows, post_rows = [r for r in win_daily if str(r["date"]) <= b_date], [r for r in win_daily if str(r["date"]) > b_date]
    pre_agg, post_agg = _agg_daily_rows(pre_rows), _agg_daily_rows(post_rows)
    post_n = post_agg["days_count"]
    comp_st, samp_ok, banner = ("baseline_only", False, f"BASELINE ONLY (0 post-bridge days after {b_date}; >=3 days required).") if post_n == 0 else (("early_post_bridge", False, f"EARLY SAMPLE ({post_n} post-bridge day(s) after {b_date}; <3 days minimum).") if post_n < 3 else ("comparable", True, f"COMPARABLE WINDOW ({pre_agg['days_count']} pre-bridge vs {post_n} post-bridge days after {b_date})."))
    deltas = {ok: (None if ((a := post_agg[sk]) is None or (b := pre_agg[sk]) is None or (ip and b == 0)) else round((100.0 * (a - b) / b) if ip else (a - b), nd)) for ok, sk, nd, ip in (("avg_input_per_step_delta", "avg_input_per_step", 1, False), ("avg_input_per_step_pct_change", "avg_input_per_step", 2, True), ("new_tokens_per_1k_steps_delta", "new_tokens_per_1k_steps", 1, False), ("new_tokens_per_1k_steps_pct_change", "new_tokens_per_1k_steps", 2, True), ("avg_daily_cost_delta_usd", "avg_daily_cost_usd", 2, False), ("avg_daily_cost_pct_change", "avg_daily_cost_usd", 2, True), ("cache_hit_rate_delta_pct_pts", "cache_hit_rate_pct", 2, False), ("mid_zero_rate_delta_pct_pts", "mid_zero_rate_pct", 2, False))}
    gf = summarize_guard_funnel(t_dir, days=w_days, include_synthetic=include_synthetic)
    return {"schema_version": ANALYTICS_VERSION, "generated_at_utc": _utc_now_iso(), "window_days": w_days, "since_iso": sanitize_telemetry_text(since_iso) if since_iso else None, "until_iso": sanitize_telemetry_text(until_iso) if until_iso else None, "complete_days_only": bool(complete_days_only), "incomplete_days_excluded": inc_excl, "cutoff_date": cutoff_str, "anchor_date": anchor_str, "baseline_frozen": baseline_frozen, "baseline_date": b_date, "baseline_summary": baseline.get("summary") or {}, "comparison_status": comp_st, "sample_sufficient": samp_ok, "honest_status_banner": banner, "before_after": {"pre_bridge_days": pre_rows, "post_bridge_days": post_rows, "pre_bridge_summary": pre_agg, "post_bridge_summary": post_agg, "deltas": deltas, "window_daily_series": [{**r, "phase": "post" if str(r["date"]) > b_date else "pre"} for r in win_daily]}, "offload_summary": offload, "guard_funnel": gf, "trigger_observability": {k: dict(gf.get(k) or {}) if isinstance(gf.get(k), dict) else gf.get(k, 0.0) for k in ("by_reason", "by_role", "bg_skip_reasons", "conversion_rate_pct", "bridge_runs")}, "methodology": {**_METH_BASE, "pricing_rates_per_1m_usd": load_pricing_rates()}}

def _ftok(val):
    if val is None: return "N/A"
    v = float(val)
    for th, sf in ((1e9, "B"), (1e6, "M")):
        if abs(v) >= th: return f"{v / th:.2f}{sf}"
    return f"{v / 1e3:.1f}K" if abs(v) >= 1e3 else f"{int(round(v))}"

def _fv(val, code):
    if val is None: return "N/A"
    if code in ("i", "t"): return _fmt_int(val) if code == "i" else _ftok(val)
    v = float(val)
    return {"$": f"${v:,.2f}", "$4": f"${v:,.4f}", "%": f"{v:.2f}%", "p": f"{v * 100.0:.2f}%", "+%": f"{v:+.2f}%", "+p": f"{v:+.2f}pp"}[code]

_he = lambda val: "N/A" if val is None else html.escape(str(val), quote=True)
_cell = lambda val, code=False: (" ".join(str(val or "").split()).replace("`", "'") if code else " ".join(str(val or "").split())).replace("|", r"\|")

def _tbl(headers, rows, *, md=True, num_from=1, empty_msg=""):
    if md: return "\n".join(["| " + " | ".join(headers) + " |", "| " + " | ".join([":---"] + ["---:" for _ in headers[1:]]) + " |", *("| " + " | ".join(r) + " |" for r in rows)])
    if not rows: return f"<table><tbody><tr><td colspan='{len(headers)}' class='muted'>{empty_msg}</td></tr></tbody></table>"
    cls = ' class="num"'
    th = "".join(f"<th{cls if i >= num_from else ''}>{h}</th>" for i, h in enumerate(headers))
    body = "".join("<tr>" + "".join(f"<td{cls if i >= num_from else ''}>{f'<code>{_he(c)}</code>' if i == 0 else _he(c)}</td>" for i, c in enumerate(r)) + "</tr>" for r in rows)
    return f"<table><thead><tr>{th}</tr></thead><tbody>{body}</tbody></table>"

def _svg_chart(kind, data, baseline_date=""):
    _w = lambda h, b: f'<svg viewBox="0 0 760 {h}" width="100%" height="{h}" role="img"><rect width="760" height="{h}" rx="10" fill="#fff" stroke="#e2e8f0"/>{b}</svg>'
    if kind == "channel":
        if not (items := list((data or {}).items())): return _w(120, '<text x="380" y="60" text-anchor="middle" fill="#64748b">No offload events</text>')
        mx = max(max(_gi(s, "raw_input_tokens_est") for _, s in items), 1)
        return _w(40 + 42 * len(items), "".join(f'<text x="110" y="{(y := 22 + i * 42) + 18}" text-anchor="end" font-size="12">{html.escape(ch)}</text><rect x="120" y="{y + 5}" width="{(wr := max(2.0, (_gi(s, "raw_input_tokens_est") / mx) * 465)):.1f}" height="20" rx="4" fill="#bae6fd"/><rect x="120" y="{y + 5}" width="{max(2.0, (_gi(s, "direct_tokens_saved_est") / mx) * 465):.1f}" height="20" rx="4" fill="#0284c7"/><text x="{128 + wr:.1f}" y="{y + 19}" font-size="11">{html.escape(_ftok(s.get("direct_tokens_saved_est")) + "/" + _ftok(s.get("raw_input_tokens_est")))}</text>' for i, (ch, s) in enumerate(items)))
    is_in, h = (kind == "input"), (260 if kind == "input" else 230)
    if not (rows := data or ()): return _w(h, f'<text x="380" y="{h // 2}" text-anchor="middle" fill="#64748b">No daily rows</text>')
    pw, ph, n = 678, h - 72, len(rows)
    vals = [(float(r.get("avg_input_per_step") or 0) / 1e3) if is_in else float(r.get("est_cost_usd") or 0.0) for r in rows]
    mv, sx, bw = max(max(vals), 50.0 if is_in else 10.0) * 1.15, pw / max(1, n), max(10.0, min(34.0, (pw / max(1, n)) * 0.62))
    parts, pts = [f'<line x1="58" y1="{(y := 26 + ph * (1.0 - f)):.1f}" x2="736" y2="{y:.1f}" stroke="#e2e8f0"/><text x="50" y="{y + 4:.1f}" text-anchor="end" font-size="11">{f"{mv * f:.0f}K" if is_in else f"${mv * f:.0f}"}</text>' for f in (0.0, 0.25, 0.5, 0.75, 1.0)], []
    for idx, r in enumerate(rows):
        cx, bh, post = 58 + sx * (idx + 0.5), (vals[idx] / mv) * ph if mv > 0 else 0.0, str(r.get("date") or "") > baseline_date
        by, fill = 26 + ph - bh, ("#059669" if post else "#3b82f6") if is_in else ("#10b981" if post else "#6366f1")
        parts.append(f'<rect x="{cx - bw / 2.0:.1f}" y="{by:.1f}" width="{bw:.1f}" height="{max(1.0, bh):.1f}" rx="3" fill="{fill}"><title>{html.escape(str(r.get("date")))}</title></rect>')
        pts.append(f"{cx:.1f},{by:.1f}")
        if n <= 16 or idx % 2 == 0 or idx == n - 1: parts.append(f'<text x="{cx:.1f}" y="{44 + ph}" text-anchor="middle" font-size="10">{html.escape(str(r.get("date") or "")[-5:])}</text>')
    if is_in and len(pts) >= 2: parts.append(f'<polyline fill="none" stroke="#1e293b" stroke-width="2" points="{" ".join(pts)}"/>')
    return _w(h, "".join(parts))

def _report_view_model(report, *, show_cost=False):
    r = _sanitize_obj(report)
    bs, ba, off, gf = r.get("baseline_summary") or {}, r.get("before_after") or {}, r.get("offload_summary") or {}, r.get("guard_funnel") or {}
    pre, post, dlt = ba.get("pre_bridge_summary") or {}, ba.get("post_bridge_summary") or {}, ba.get("deltas") or {}
    gi, gd, gc, gb, gs, gr, br_r = (gf.get(k) or {} for k in ("ingestion", "decisions", "conversion", "bridge", "stop_audit", "readiness", "bridge_runs"))
    _st = lambda d: int(d["total_tokens_est"]) if d.get("total_tokens_est") is not None else _gi(d, "raw_input_tokens_est") + _gi(d, "condensed_result_tokens_est")
    _ratio = lambda d: f"{float(d.get('weighted_compression_ratio') or 0.0):.2f}x"
    ch_rows = [[k, str(st.get("tasks", 0)), _ftok(st.get("raw_input_tokens_est")), _ftok(st.get("condensed_result_tokens_est")), _ftok(st.get("direct_tokens_saved_est")), _ftok(_st(st)), _ratio(st), *([_fv(st.get("api_equiv_cost_usd"), "$4"), _fv(st.get("neon_equiv_usd_1x"), "$4")] if show_cost else [])] for k, st in (off.get("by_channel") or {}).items()]
    dim_rows = [[pfx, f"`{_cell(k, True)}`", str(st.get("tasks", 0)), _ftok(st.get("direct_tokens_saved_est")), _ftok(_st(st)), _ratio(st), f"{float(st.get('avg_latency_s') or 0.0):.2f}s"] for pfx, kf in (("task_type", "by_task_type"), ("web_model", "by_web_model")) for k, st in (off.get(kf) or {}).items()] or [["task_type", "`(none yet)`", "0", "0", "0", "0.00x", "0.00s"]]
    ba_spec = (("Measured Days", "days_count", "i", "", ""), ("Total Steps", "total_steps", "i", "", ""), ("Avg Input / Step", "avg_input_per_step", "t", "avg_input_per_step_pct_change", "+%"), ("New Tokens / 1K Steps (U+O)", "new_tokens_per_1k_steps", "t", "new_tokens_per_1k_steps_pct_change", "+%"), *(("Avg Daily Cost", "avg_daily_cost_usd", "$", "avg_daily_cost_pct_change", "+%"),) * int(show_cost), ("Cache Hit Rate", "cache_hit_rate_pct", "%", "cache_hit_rate_delta_pct_pts", "+p"), ("Mid-Session Cache-Drop Rate", "mid_zero_rate_pct", "%", "mid_zero_rate_delta_pct_pts", "+p"))
    bs_spec = (("Total AGY Steps", "steps", "i"), ("Avg Input / Step", "avg_input_per_step", "t"), ("Total Input", "total_input_tokens", "t"), ("Uncached Input", "uncached_input_tokens", "t"), ("Cache Read", "cache_read_tokens", "t"), ("Output", "output_tokens", "t"), ("Cache Hit Rate", "cache_hit_rate_pct", "%"), *(("Baseline Cost", "est_cost_usd", "$"), ("Cache-Drop Waste", "cache_drop_waste_usd", "$")) * int(show_cost))
    chk_items = [(cn, f"INSUFFICIENT_SAMPLE (n={int(ci['sample_count'])}/{int(ci['min_sample'])})" if (str(ci.get("status") or ("PASS" if ci.get("passed") else "FAIL")) == "INSUFFICIENT_SAMPLE" and ci.get("sample_count") is not None and ci.get("min_sample") is not None) else str(ci.get("status") or ("PASS" if ci.get("passed") else "FAIL")), bool(ci.get("passed")), "N/A" if ci.get("actual") is None else str(ci.get("actual")), str(ci.get("required") or "")) for cn, ci in (gr.get("checks") or {}).items()]
    uw_p, wd_p, dn_p, br_p, sa_p = _fv(gc.get("unknown_width_rate"), "p"), _fv(gc.get("would_deny_rate"), "p"), _fv(gc.get("deny_rate"), "p"), _fv(gb.get("collection_rate"), "p"), _fv(gs.get("uncollected_rate"), "p")
    gf_rows = [*((lbl, _fmt_int(gd.get(k, 0)), "--" if rk is None else _fv(gc.get(rk), "p")) for lbl, k, rk in (("Candidate", "candidate", None), ("Eligible", "eligible", None), ("Unknown Width", "unknown_width", "unknown_width_rate"), ("Prompt Nudge", "nudge", "nudge_rate"), ("Would Deny", "would_deny", "would_deny_rate"), ("Deny", "deny", "deny_rate"))), ("Bridge Episodes", f"{_gi(gb, 'collected_episodes')} / {_gi(gb, 'matured_started_episodes')} / {_gi(gb, 'started_episodes')}", br_p), ("Stop Audits", f"{_gi(gs, 'pack_or_relay_uncollected')} / {_gi(gs, 'applicable_audits')}", sa_p), ("Nudge -> bridge_run Conversion", f"{_gi(br_r, 'converted_nudges')} / {_gi(br_r, 'nudges_total')}", f"{float(gf.get('conversion_rate_pct') or 0.0):.1f}%")]
    kpis = [("Baseline Input/Step", _ftok(bs.get("avg_input_per_step")), f"{_fmt_int(bs.get('steps'))} steps"), ("Post Input/Step", _ftok(post.get("avg_input_per_step")) if _gi(post, "days_count") > 0 else "Pending", _fv(dlt.get("avg_input_per_step_pct_change"), "+%")), ("Direct 1x Saved", _ftok(off.get("direct_tokens_saved_est")), f"{_gi(off, 'unique_completed_tasks')} tasks"), ("API-Equiv (1x)", _fv(off.get("api_equiv_cost_usd"), "$"), _fv(off.get("neon_equiv_usd_1x"), "$")) if show_cost else ("Post New/1K (U+O)", _ftok(post.get("new_tokens_per_1k_steps")), _fv(dlt.get("new_tokens_per_1k_steps_pct_change"), "+%"))]
    gf_kpis = [("Eligible / Candidate", f"{_fmt_int(gd.get('eligible', 0))} / {_fmt_int(gd.get('candidate', 0))}", f"uw={uw_p}"), ("Would-Deny / Deny", f"{wd_p} / {dn_p}", f"deny={_gi(gd, 'deny')}"), ("Bridge Collection", br_p, f"{_gi(gb, 'collected_episodes')}/{_gi(gb, 'matured_started_episodes')}"), ("Stop-Audit Uncollected", sa_p, f"{_gi(gs, 'pack_or_relay_uncollected')}/{_gi(gs, 'applicable_audits')}")]
    return {"ver": str(r.get("schema_version") or ANALYTICS_VERSION), "gen": str(r.get("generated_at_utc") or ""), "b_date": str(r.get("baseline_date") or ""), "b_frozen": bool(r.get("baseline_frozen", False)), "cutoff": str(r.get("cutoff_date") or ""), "anchor": str(r.get("anchor_date") or ""), "w_days": int(r.get("window_days") or 14), "st_code": str(r.get("comparison_status") or "baseline_only"), "suff": bool(r.get("sample_sufficient")), "banner": str(r.get("honest_status_banner") or ""), "bs": bs, "pre": pre, "post": post, "dlt": dlt, "series": ba.get("window_daily_series") or [], "off": off, "gf": gf, "gd": gd, "gf_st": gr.get("status") or "INSUFFICIENT_DATA", "gf_pv": gr.get("policy_version") or "N/A", "gf_cov": gr.get("coverage_days", 0), "gf_act": gr.get("active_days", 0), "gf_phys": gi.get("physical_lines", 0), "gf_uniq": gi.get("unique_events", 0), "kpis": kpis, "gf_kpis": gf_kpis, "base_rows": [(l, _fv(bs.get(k), kd)) for l, k, kd in bs_spec], "ba_rows": [(l, _fv(pre.get(k), kd), _fv(post.get(k), kd), _fv(dlt.get(dk), dc) if dk else "--") for l, k, kd, dk, dc in ba_spec], "ch_rows": ch_rows, "chk_items": chk_items, "gf_rows": gf_rows, "dim_rows": dim_rows, "caller_rows": [[f"`{_cell(ck, True)}`", str(st.get("tasks", 0)), _ftok(st.get("direct_tokens_saved_est")), _ftok(_st(st)), _ratio(st)] for ck, st in (off.get("by_caller_kind") or {}).items()]}

def render_markdown(report: Dict[str, Any], *, show_cost: bool = False) -> str:
    """Render an anonymized, emoji-free Markdown analytics report (pure-Tokens default)."""
    v = _report_view_model(report, show_cost=show_cost)
    off, gf = v["off"], v["gf"]
    ch_md = [[f"`{_cell(r[0], True)}`", *r[1:7]] for r in v["ch_rows"]] or [["`(none yet)`", "0", "0", "0", "0", "0", "0.00x"]]
    bullets = "\n".join([f"- **Tasks**: `{off.get('unique_completed_tasks', 0)}` (Pending: `{off.get('pending_pack_tasks', 0)}`, Raw: `{off.get('raw_event_count', 0)}`, SynthExcl: `{off.get('excluded_synthetic_events', 0)}`)", *(f"- **{lbl}**: `{_fmt_int(off.get(k, 0))}` ({_ftok(off.get(k, 0))})" for lbl, k in (("Raw Offloaded", "raw_input_tokens_est"), ("Condensed -> AGY", "condensed_result_tokens_est"), ("Large-File 1x", "large_file_direct_saved_est"))), f"- **Direct Saved (1x)**: `{_fmt_int(off.get('direct_tokens_saved_est'))}` ({_ftok(off.get('direct_tokens_saved_est'))}; web_direct={_ftok(off.get('direct_web_saved_tokens', off.get('direct_tokens_saved_est')))}, digest_reuse={_ftok(off.get('digest_reuse_saved_tokens', 0))}) | Ratio `{off.get('weighted_compression_ratio', 0.0):.2f}x`"])
    cost_line = f"\n- **API Equiv (1x Ref)**: `{_fv(off.get('api_equiv_cost_usd'), '$4')}` | H `{_fv(off.get('hydrogen_equiv_usd_1x'), '$4')}` N `{_fv(off.get('neon_equiv_usd_1x'), '$4')}`" if show_cost else ""
    caller_sec = ("\n\n### By Caller Kind\n\n" + _tbl(("CallerKind", "Tasks", "Direct1x", "Total", "Ratio"), v["caller_rows"])) if v["caller_rows"] else ""
    chk_sec = ("\n\n### Readiness Gate Checks\n\n" + _tbl(("Check", "Pass", "Actual", "Required"), [[f"`{_cell(cn, True)}`", _cell(rd), _cell(ac), _cell(rq)] for cn, rd, _p, ac, rq in v["chk_items"]])) if v["chk_items"] else ""
    return sanitize_telemetry_text(_MD_TPL.format_map({**v, "base_tbl": _tbl(("Metric", "Value"), v["base_rows"]), "ba_tbl": _tbl(("Metric", "Pre", "Post", "Delta"), v["ba_rows"]), "off_bullets": bullets, "cost_line": cost_line, "ch_tbl": _tbl(("Channel", "Tasks", "Raw", "Cond", "Direct1x", "Total", "Ratio"), ch_md), "dim_tbl": _tbl(("Dim", "Name", "Tasks", "Direct1x", "Total", "Ratio", "Lat"), v["dim_rows"]), "caller_sec": caller_sec, "gf_tbl": _tbl(("Metric", "Count", "Rate"), v["gf_rows"]), "reasons": ", ".join(f"`{k}={_fmt_int((gf.get('by_reason') or {}).get(k, 0))}`" for k in _CANON_REASONS), "roles": ", ".join(f"`{k}={_fmt_int((gf.get('by_role') or {}).get(k, 0))}`" for k in _CANON_ROLES), "skips": ", ".join(f"`{k}={val}`" for k, val in sorted((gf.get("bg_skip_reasons") or {}).items())) or "`(none)`", "chk_sec": chk_sec, "meth": _PRICING_NOTE if show_cost else "Pure Tokens ((U+O)/1K steps and Bridge in/out); no USD estimates without --show-cost."}))

def render_x_thread(report: Dict[str, Any]) -> str:
    """Render CN & EN X/Twitter publishable thread drafts (0 emojis, 0 PII/paths)."""
    v = _report_view_model(report)
    bs, pre, post, dlt, off, pd, suff, bd = v["bs"], v["pre"], v["post"], v["dlt"], v["off"], _gi(v["post"], "days_count"), v["suff"], v["b_date"]
    ch = "; ".join(f"{c}: {s['tasks']} ({_ftok(s['direct_tokens_saved_est'])})" for c, s in list((off.get("by_channel") or {}).items())[:4]) or "none"
    pa, qa, pc, qc = _ftok(pre.get("avg_input_per_step")), _ftok(post.get("avg_input_per_step")), _fv(pre.get("avg_daily_cost_usd"), "$"), _fv(post.get("avg_daily_cost_usd"), "$")
    ban = f"[STATUS: COMPARABLE] {pre.get('days_count', 0)}d vs {pd}d after {bd}." if suff else f"[HONEST STATUS BANNER] Post-bridge={pd}d (<3d after {bd}); baseline & offload compression only."
    ba = f"Before/After: {pa}->{qa}/step ({_fv(dlt.get('avg_input_per_step_pct_change'), '+%')}); {pc}->{qc}/day." if suff else f"Before/After ({bd}): pre {pre.get('days_count', 0)}d ({pa}/step); post {pd}d (<3d)."
    t1 = f"{v['w_days']}d CLI: {_fmt_int(bs.get('steps'))} steps @ {_ftok(bs.get('avg_input_per_step'))}/step, {_fv(bs.get('cache_hit_rate_pct'), '%')} hit, {_fv(bs.get('est_cost_usd'), '$')}"
    t3 = f"{_gi(off, 'unique_completed_tasks')} tasks: {_ftok(off.get('raw_input_tokens_est'))}->{_ftok(off.get('condensed_result_tokens_est'))} ({float(off.get('weighted_compression_ratio') or 0.0):.1f}x), saved {_ftok(off.get('direct_tokens_saved_est'))} (ref {_fv(off.get('api_equiv_cost_usd'), '$')})"
    return sanitize_telemetry_text(_X_TPL.format_map({"gen": v["gen"], "sample": "OK" if suff else "WAIT", "ban": ban, "t1": t1, "t3": t3, "ch": ch, "ba": ba}))

def render_html_dashboard(report: Dict[str, Any], *, show_cost: bool = False) -> str:
    """Render a self-contained Zero-CDN HTML dashboard with inline SVG charts (pure-Tokens default)."""
    v = _report_view_model(report, show_cost=show_cost)
    ch_h = ("Channel", "Tasks", "Raw", "Condensed", "Direct 1x", "Total", "Ratio", *(("API1x", "Neon1x") if show_cost else ()))
    _cards = lambda items: '<section class="grid">' + "".join(f'<div class="card"><div>{l}</div><div class="kpi-val">{_he(val)}</div><div>{_he(s)}</div></div>' for l, val, s in items) + "</section>"
    _sec = lambda t, b: f'<section class="card"><h2>{t}</h2>{b}</section>'
    ctx = {"ver": _he(v["ver"]), "css": _HTML_CSS, "ban_cls": "banner-ok" if v["st_code"] == "comparable" else "", "st_code": _he(v["st_code"]), "banner": _he(v["banner"]), "kpis": _cards(v["kpis"]), "sec_in": _sec("Daily Avg Input / Step", _svg_chart("input", v["series"], v["b_date"])), "sec_cost": _sec("Daily Cost (USD)", _svg_chart("cost", v["series"], v["b_date"])) if show_cost else "", "sec_ch": _sec("Offload by Channel", _svg_chart("channel", v["off"].get("by_channel") or {})), "sec_ba": _sec("Before vs After", _tbl(("Metric", "Pre", "Post", "Delta"), [r for r in v["ba_rows"] if r[0] != "Mid-Session Cache-Drop Rate"], md=False)), "sec_ch_t": _sec("Channel Attribution", _tbl(ch_h, v["ch_rows"], md=False, empty_msg="No offload events.")), "gf_cls": "banner-ok" if v["gf_st"] == "READY_FOR_REVIEW" else "", "gf_st": _he(v["gf_st"]), "gf_pv": _he(v["gf_pv"]), "gf_kpis": _cards(v["gf_kpis"]), "md_t": _tbl(("Mode", "Candidate", "Eligible", "UnknownWidth", "Nudge", "WouldDeny", "Deny"), [[mn, *(str(_gi(ms, k)) for k in ("candidate", "eligible", "unknown_width", "nudge", "would_deny", "deny"))] for mn, ms in (v["gd"].get("by_mode") or {}).items()], md=False, empty_msg="No guard decisions."), "ck_t": _tbl(("Check", "Result", "Actual", "Required"), [[cn, "PASS" if p else "FAIL", None if ac == "N/A" else ac, rq] for cn, _rd, p, ac, rq in v["chk_items"]], md=False, num_from=2, empty_msg="No readiness checks."), "meth": _PRICING_NOTE if show_cost else "Pure-Token accounting; synthetic=True excluded; PII/paths/emojis stripped."}
    return sanitize_telemetry_text(_HTML_TPL.format_map(ctx))

def refresh_analytics_outputs(telemetry_dir: Path, *, days: int = 14, html_out_path: Optional[Path] = None, usage_json_path: Optional[Path] = None, usage_by_day_md_path: Optional[Path] = None) -> Dict[str, Any]:
    """Freeze baseline if absent, build report, and atomically write all outputs."""
    t_dir = Path(telemetry_dir).expanduser().resolve()
    t_dir.mkdir(parents=True, exist_ok=True)
    freeze_baseline(t_dir, usage_json_path=usage_json_path, usage_by_day_md_path=usage_by_day_md_path, force=False)
    report = build_analytics_report(t_dir, days=days, include_synthetic=False, usage_json_path=usage_json_path, usage_by_day_md_path=usage_by_day_md_path)
    html_t = Path(html_out_path).expanduser().resolve() if html_out_path is not None else DEFAULT_HTML_OUT_PATH.expanduser().resolve()
    outs = {"latest_report_json": (t_dir / "latest_report.json", None), "latest_report_md": (t_dir / "latest_report.md", render_markdown), "x_publish_draft_md": (t_dir / "x_publish_draft.md", render_x_thread), "html_dashboard": (html_t, render_html_dashboard)}
    for p, fn in outs.values(): _atomic_write_json(p, report) if fn is None else _atomic_write_text(p, fn(report))
    return {"ok": True, "baseline_date": report.get("baseline_date"), "comparison_status": report.get("comparison_status"), "outputs": {k: str(p) for k, (p, _) in outs.items()}, "report": report}
