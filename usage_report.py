#!/usr/bin/env python3
"""CLI usage, token accounting, and AGY auto-trigger reporting (`bridge-usage` / `agy-bridge usage`)."""
from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import analytics
from _bridge_util import _fmt_int, _parse_iso_epoch, classify_task_scenario as _classify_task_scenario

LOCAL_LLM_CHANNELS = frozenset({"local-llm", "local_llm"})
TRIGGER_ACTIONS = frozenset({"nudge", "would_deny", "deny"})
READ_BUDGET_REASONS = frozenset({"large_file_budget_reached", "cumulative_budget_soft", "cumulative_budget_reached"})
_OFFLOAD_WIN_CACHE: Dict[Any, Dict[str, Any]] = {}


def _stat_sig(path: Path) -> Any:
    try:
        st = path.stat()
        return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
    except OSError:
        return None


def _fmt_tokens(val: int) -> str:
    n = int(val)
    return f"{n / 1e6:.2f}M" if n >= 1_000_000 else (f"{n / 1e3:.1f}K" if n >= 1_000 else str(n))


def _percentile(sorted_vals: Sequence[float], pct: float) -> float:
    if not sorted_vals: return 0.0
    if len(sorted_vals) == 1: return round(float(sorted_vals[0]), 3)
    k = (len(sorted_vals) - 1) * (pct / 100.0)
    f, c = math.floor(k), math.ceil(k)
    return round(float(sorted_vals[int(k)] if f == c else sorted_vals[f] * (c - k) + sorted_vals[c] * (k - f)), 3)


def _event_ts_epoch(ev: Dict[str, Any]) -> Optional[float]:
    return next((ep for k in ("ts_utc", "ts") if (v := ev.get(k)) and (ep := _parse_iso_epoch(str(v))) is not None), None)


def _event_date_str(ev: Dict[str, Any], fallback: str) -> str:
    return next((v[:10] for k in ("date_local", "ts_utc") if len(v := str(ev.get(k) or "").strip()) >= 10), fallback)


def _date_in_window(date_str: str, *, since_date: Optional[str], today_only: bool, today_str: str) -> bool:
    if not date_str: return True
    return (date_str == today_str) if today_only else (date_str >= since_date if since_date else True)


def _event_in_window(ev: Dict[str, Any], *, since_ts: Optional[float], until_ts: Optional[float], since_date: Optional[str], today_only: bool, today_str: str) -> bool:
    if since_ts is not None or until_ts is not None:
        ep = _event_ts_epoch(ev)
        return ep is not None and (since_ts is None or ep >= since_ts) and (until_ts is None or ep < until_ts)
    return _date_in_window(_event_date_str(ev, today_str), since_date=since_date, today_only=today_only, today_str=today_str)


def _summarize_auto_triggers(
    telemetry_dir: Path, *, days: int, today_only: bool, today_str: str, since_date: Optional[str],
    include_synthetic: bool, since_ts: Optional[float] = None, until_ts: Optional[float] = None,
) -> Dict[str, Any]:
    if since_ts is None and until_ts is None:
        return analytics.summarize_guard_funnel_auto_triggers(telemetry_dir, today_only=today_only, today_str=today_str, since_date=since_date, include_synthetic=include_synthetic)
    raw_events, _meta = analytics._read_guard_funnel_files(telemetry_dir)
    filtered = [ev for ev in raw_events if (include_synthetic or not bool(ev.get("synthetic"))) and _event_in_window(ev, since_ts=since_ts, until_ts=until_ts, since_date=since_date, today_only=today_only, today_str=today_str)]
    return analytics._aggregate_auto_trigger_events(filtered, today_str=today_str)


def _aggregate_group(tasks: Sequence[Dict[str, Any]], key: str) -> Dict[str, Dict[str, Any]]:
    buckets: Dict[str, List[Dict[str, Any]]] = {}
    for t in tasks:
        buckets.setdefault(str(t.get(key) or "unspecified").strip() or "unspecified", []).append(t)
    out: Dict[str, Dict[str, Any]] = {}
    for name, items in sorted(buckets.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        cnt = len(items)
        in_t, out_t = sum(int(x.get("raw_input_tokens_est") or 0) for x in items), sum(int(x.get("condensed_result_tokens_est") or 0) for x in items)
        saved = sum(int(x["direct_tokens_saved_est"]) if x.get("direct_tokens_saved_est") is not None else max(0, int(x.get("raw_input_tokens_est") or 0) - int(x.get("condensed_result_tokens_est") or 0)) for x in items)
        lats = [float(x.get("latency_s") or 0.0) for x in items if float(x.get("latency_s") or 0.0) > 0]
        out[name] = {
            "tasks": cnt, "bridge_input_tokens_est": in_t, "bridge_output_tokens_est": out_t, "bridge_total_tokens_est": in_t + out_t,
            "direct_tokens_saved_est": saved, "avg_input_per_task": round(in_t / cnt, 1) if cnt > 0 else 0.0,
            "compression_ratio": round(in_t / max(1, out_t), 2) if out_t > 0 else 0.0,
            "api_equiv_cost_usd": round(sum(float(x.get("api_equiv_cost_usd") or 0.0) for x in items), 4),
            "avg_latency_s": round(sum(lats) / len(lats), 3) if lats else 0.0,
        }
    return out


def _load_official_agy_snapshot(usage_json_path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    path = Path(usage_json_path).expanduser() if usage_json_path is not None else analytics.DEFAULT_USAGE_JSON_PATH.expanduser()
    raw = analytics._read_json_dict_safe(path)
    if not isinstance(raw, dict) or not isinstance(raw.get("summary"), dict):
        return None
    _ga, _bd, s, _m = analytics._extract_usage_summary(raw)
    return {
        "steps": int(s.get("steps") or 0), "avg_input_per_step": int(s.get("avg_input_per_step") or 0),
        "total_input_tokens": int(s.get("total_input_tokens") or 0), "uncached_input_tokens": int(s.get("uncached_input_tokens") or 0),
        "cache_read_tokens": int(s.get("cache_read_tokens") or 0), "output_tokens": int(s.get("output_tokens") or 0),
        "cache_hit_rate_pct": round(float(s.get("cache_hit_rate_pct") or 0.0), 2),
        "mid_zero_steps": int(s.get("mid_zero_steps") or 0), "mid_zero_rate_pct": round(float(s.get("mid_zero_rate_pct") or 0.0), 2),
        "est_cost_usd": round(float(s.get("est_cost_usd") or 0.0), 4),
    }


def _new_day_row(d: str) -> Dict[str, Any]:
    return {"date": d, "tasks": 0, "bridge_input_tokens_est": 0, "bridge_output_tokens_est": 0, "bridge_total_tokens_est": 0, "direct_tokens_saved_est": 0, "avg_input_per_task": 0.0, "compression_ratio": 0.0, "api_equiv_cost_usd": 0.0, "triggers": 0, "followed": 0}


def _load_offload_agg(
    t_dir: Path, *, days: int, today_only: bool, today_str: str, since_date: Optional[str],
    since_ts: Optional[float], until_ts: Optional[float], include_synthetic: bool, include_uncollected: bool,
    model_filter: Optional[str], channel_filter: Optional[str], task_type_filter: Optional[str],
) -> Dict[str, Any]:
    ev_path = t_dir / "offload_events.jsonl"
    ckey = (
        str(t_dir), _stat_sig(ev_path), _stat_sig(t_dir / "tombstones.json"), _stat_sig(analytics.DEFAULT_USAGE_PRICING_PATH.expanduser()),
        int(days), bool(today_only), today_str, since_ts, until_ts, bool(include_synthetic), bool(include_uncollected),
        (model_filter or "").strip().lower(), (channel_filter or "").strip().lower(), (task_type_filter or "").strip().lower(),
    )
    if (hit := _OFFLOAD_WIN_CACHE.get(ckey)) is not None:
        return hit
    raw_events = analytics._read_events(ev_path)
    synth_excl, win_events, by_etype, warm_hits, fast_runs = 0, [], {}, 0, 0
    for ev in raw_events:
        if not _event_in_window(ev, since_ts=since_ts, until_ts=until_ts, since_date=since_date, today_only=today_only, today_str=today_str): continue
        if bool(ev.get("synthetic")) and not include_synthetic: synth_excl += 1; continue
        win_events.append(ev)
        et = str(ev.get("event_type") or "unknown").strip().lower()
        by_etype[et] = by_etype.get(et, 0) + 1
        note = str(ev.get("note") or "")
        if "warm=True" in note or str(ev.get("channel") or "") == "ego-browser-warm": warm_hits += 1
        if "fast_run" in note: fast_runs += 1
    exec_events = [e for e in win_events if str(e.get("event_type") or "").lower() != "handoff"]
    tasks, pending_pack = analytics._deduplicate_task_events(exec_events, include_uncollected=include_uncollected)
    for fk, fv in (("web_model", model_filter), ("channel", channel_filter), ("task_type", task_type_filter)):
        if fv: tasks = [t for t in tasks if fv.strip().lower() in str(t.get(fk) or "").lower()]
    for t in tasks: t["scenario"] = _classify_task_scenario(t)
    realized_ids = {str(t.get("task_id") or "") for t in tasks if t.get("task_id")}
    unclosed: Dict[str, List[Dict[str, Any]]] = {}
    for ev in exec_events:
        if (tid := str(ev.get("task_id") or "").strip()) and tid not in realized_ids: unclosed.setdefault(tid, []).append(ev)
    inv_in = sum(max(int(e.get("raw_input_tokens_est") or 0) for e in g) for g in unclosed.values())
    inv_out = sum(max(int(e.get("condensed_result_tokens_est") or 0) for e in g) for g in unclosed.values())
    in_tok, out_tok = sum(int(t.get("raw_input_tokens_est") or 0) for t in tasks), sum(int(t.get("condensed_result_tokens_est") or 0) for t in tasks)
    local_tok = web_tok = reingest_saved = cascade_hops = 0
    by_acct, by_preset, base_day = {}, {}, {}
    for t in tasks:
        tin, tout = int(t.get("raw_input_tokens_est") or 0), int(t.get("condensed_result_tokens_est") or 0)
        tok, loc_exp = tin + tout, int(t.get("local_llm_tokens_est") or 0)
        if str(t.get("channel") or "").strip().lower() in LOCAL_LLM_CHANNELS or str(t.get("pool") or "").strip().lower() == "local-llm":
            local_tok += loc_exp if loc_exp > 0 else tok
        else:
            web_tok += tok
            if loc_exp > 0: local_tok += loc_exp
        reingest_saved += int(t.get("reingest_saved_tokens_est") or 0)
        cascade_hops += int(t.get("cascade_hops") or 0)
        if (ai := t.get("account_index")) is not None: by_acct[f"u/{ai}"] = by_acct.get(f"u/{ai}", 0) + 1
        if (pr := str(t.get("preset") or "").strip()): by_preset[pr] = by_preset.get(pr, 0) + 1
        row = base_day.setdefault(d := str(t.get("date_local") or today_str), _new_day_row(d))
        row["tasks"] += 1; row["bridge_input_tokens_est"] += tin; row["bridge_output_tokens_est"] += tout; row["bridge_total_tokens_est"] += tok
        row["direct_tokens_saved_est"] += int(t.get("direct_tokens_saved_est") or 0); row["api_equiv_cost_usd"] += float(t.get("api_equiv_cost_usd") or 0.0)
    lats = sorted(float(t.get("latency_s") or 0.0) for t in tasks if float(t.get("latency_s") or 0.0) > 0)
    res = {
        "synth_excl": synth_excl, "base_day": base_day,
        "invocations": {"total_raw_events": len(win_events), "completed_tasks": len(tasks), "pending_pack_only": pending_pack, "handoff_count": by_etype.get("handoff", 0), "fast_run_count": fast_runs, "warm_pool_hits": warm_hits, "telemetry_mismatches": sum(1 for t in tasks if t.get("telemetry_mismatch")), "by_event_type": by_etype},
        "bridge_tokens": {"input_tokens_est": in_tok, "output_tokens_est": out_tok, "total_tokens_est": in_tok + out_tok, "web_gemini_tokens_est": web_tok, "local_llm_tokens_est": local_tok, "bridge_output_reingested_est": out_tok, "reingest_saved_tokens_est": reingest_saved, "invalid_or_unclosed_tasks": len(unclosed), "invalid_or_unclosed_input_est": inv_in, "invalid_or_unclosed_output_est": inv_out},
        "pools_and_compression": {"local_llm_tokens_est": local_tok, "web_gemini_tokens_est": web_tok, "reingest_saved_tokens_est": reingest_saved, "cascade_hops_total": cascade_hops, "by_pool": _aggregate_group(tasks, "pool"), "by_account": by_acct, "by_preset": by_preset},
        "agy_savings": {"direct_tokens_saved_est": sum(int(t.get("direct_tokens_saved_est") or 0) for t in tasks), "large_file_direct_saved_est": sum(int(t.get("direct_tokens_saved_est") or 0) for t in tasks if t.get("scenario") == "large_file_or_diff"), "avg_compression_ratio": round(in_tok / max(1, out_tok), 2) if out_tok > 0 else 0.0, "api_equiv_cost_usd": round(sum(float(t.get("api_equiv_cost_usd") or 0.0) for t in tasks), 4), "direct_saved_1x_usd": {k: round(sum(float(t.get(f) or 0.0) for t in tasks), 4) for k, f in (("hydrogen", "hydrogen_equiv_usd_1x"), ("carbon", "carbon_equiv_usd_1x"), ("neon", "neon_equiv_usd_1x"), ("opus_5_5", "opus_equiv_usd_1x"))}},
        "latency": {"samples": len(lats), "avg_s": round(sum(lats) / len(lats), 3) if lats else 0.0, "p50_s": _percentile(lats, 50), "p95_s": _percentile(lats, 95), "min_s": round(lats[0], 3) if lats else 0.0, "max_s": round(lats[-1], 3) if lats else 0.0},
        "by_scenario": _aggregate_group(tasks, "scenario"), "by_channel": _aggregate_group(tasks, "channel"), "by_model": _aggregate_group(tasks, "web_model"), "by_task_type": _aggregate_group(tasks, "task_type"),
    }
    if len(_OFFLOAD_WIN_CACHE) >= 16: _OFFLOAD_WIN_CACHE.clear()
    _OFFLOAD_WIN_CACHE[ckey] = res
    return res


def build_usage_report(
    bridge_root: Path, *, days: int = 14, today_only: bool = False, since_iso: Optional[str] = None, until_iso: Optional[str] = None,
    include_synthetic: bool = False, model_filter: Optional[str] = None, channel_filter: Optional[str] = None,
    task_type_filter: Optional[str] = None, include_uncollected: bool = False, usage_json_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Build consolidated bridge invocation, token consumption, AGY savings, and auto-trigger report."""
    t_dir, today_str = analytics.resolve_telemetry_dir(bridge_root), analytics._local_today_str()
    since_ts, until_ts = _parse_iso_epoch(since_iso), _parse_iso_epoch(until_iso)
    since_date = datetime.fromtimestamp(since_ts).astimezone().strftime("%Y-%m-%d") if since_ts is not None else (today_str if today_only else ((datetime.now(timezone.utc) - timedelta(days=max(1, int(days)) - 1)).strftime("%Y-%m-%d") if days > 0 else None))
    until_date = datetime.fromtimestamp(until_ts).astimezone().strftime("%Y-%m-%d") if until_ts is not None else today_str
    off = _load_offload_agg(t_dir, days=days, today_only=today_only, today_str=today_str, since_date=since_date, since_ts=since_ts, until_ts=until_ts, include_synthetic=include_synthetic, include_uncollected=include_uncollected, model_filter=model_filter, channel_filter=channel_filter, task_type_filter=task_type_filter)
    auto_trig = _summarize_auto_triggers(t_dir, days=days, today_only=today_only, today_str=today_str, since_date=since_date, include_synthetic=include_synthetic, since_ts=since_ts, until_ts=until_ts)
    by_day_map = {k: dict(v) for k, v in off["base_day"].items()}
    for d, cnt in auto_trig["triggers_by_day"].items(): by_day_map.setdefault(d, _new_day_row(d))["triggers"] += cnt
    for d, cnt in auto_trig["followed_by_day"].items():
        if d in by_day_map: by_day_map[d]["followed"] += cnt
    for row in by_day_map.values():
        nt, bin_t, bout_t = int(row["tasks"]), int(row["bridge_input_tokens_est"]), int(row["bridge_output_tokens_est"])
        row["avg_input_per_task"] = round(bin_t / nt, 1) if nt > 0 else 0.0
        row["compression_ratio"] = round(bin_t / max(1, bout_t), 2) if bout_t > 0 else 0.0
        row["api_equiv_cost_usd"] = round(float(row["api_equiv_cost_usd"]), 4)
    return {
        "status": "OK", "command": "usage", "telemetry_dir": str(t_dir),
        "window": {"days": 1 if today_only else int(days), "today_only": bool(today_only), "since_date": since_date, "until_date": until_date, "since_iso": since_iso, "until_iso": until_iso, "include_synthetic": bool(include_synthetic), "synthetic_events_excluded": off["synth_excl"]},
        "invocations": dict(off["invocations"]), "bridge_tokens": dict(off["bridge_tokens"]),
        "pools_and_compression": dict(off["pools_and_compression"]), "agy_savings": dict(off["agy_savings"]),
        "official_agy_snapshot": _load_official_agy_snapshot(usage_json_path), "latency": dict(off["latency"]),
        "auto_triggers": {k: v for k, v in auto_trig.items() if k not in ("triggers_by_day", "followed_by_day")},
        "by_scenario": dict(off["by_scenario"]), "by_channel": dict(off["by_channel"]),
        "by_model": dict(off["by_model"]), "by_task_type": dict(off["by_task_type"]),
        "by_day": [by_day_map[k] for k in sorted(by_day_map)],
    }


def render_usage_terminal(report: Dict[str, Any], *, show_cost: bool = False) -> str:
    """Render a concise, zero-emoji pure-Tokens terminal usage report."""
    win, inv, bt, sav, lat, trig = (report[k] for k in ("window", "invocations", "bridge_tokens", "agy_savings", "latency", "auto_triggers"))
    scope = f"{win.get('since_iso') or '*'} .. {win.get('until_iso') or 'now'}" if (win.get("since_iso") or win.get("until_iso")) else (f"today ({win['until_date']})" if win["today_only"] else (f"last {win['days']}d ({win['since_date']}..{win['until_date']})" if win["days"] > 0 else "all-time"))
    syn_lbl = "including synthetic" if win["include_synthetic"] else f"real only ({win['synthetic_events_excluded']} synthetic excluded)"
    lines = [
        f"AGY <-> Gemini Bridge Usage ({scope} | {syn_lbl})", "=" * 74, "1. Invocations & Latency",
        f"   Completed Tasks : {_fmt_int(inv['completed_tasks'])}  (raw events: {_fmt_int(inv['total_raw_events'])}, fast-run: {_fmt_int(inv['fast_run_count'])}, warm hits: {_fmt_int(inv['warm_pool_hits'])}, handoffs: {_fmt_int(inv['handoff_count'])})",
        f"   Latency (s)     : avg={lat['avg_s']}s  p50={lat['p50_s']}s  p95={lat['p95_s']}s  (n={lat['samples']})", "",
        "2. Bridge Token Consumption vs. AGY Offload Proxy (Pure Tokens)",
        f"   Bridge Consumed : {_fmt_tokens(bt['total_tokens_est'])} ({_fmt_int(bt['total_tokens_est'])})  [in: {_fmt_tokens(bt['input_tokens_est'])}, out->AGY: {_fmt_tokens(bt['output_tokens_est'])}]",
        f"   Quota Split     : Web Gemini {_fmt_tokens(bt['web_gemini_tokens_est'])} | Local :11435 (0 cloud) {_fmt_tokens(bt['local_llm_tokens_est'])}",
        f"   Direct Offloaded: 1x {_fmt_tokens(sav['direct_tokens_saved_est'])} | large-file 1x {_fmt_tokens(sav.get('large_file_direct_saved_est', 0))} (compression {sav['avg_compression_ratio']}x)",
        f"   Unclosed/Invalid: {bt.get('invalid_or_unclosed_tasks', 0)} tasks  [in: {_fmt_tokens(bt.get('invalid_or_unclosed_input_est', 0))}, out: {_fmt_tokens(bt.get('invalid_or_unclosed_output_est', 0))}] | mismatches: {inv.get('telemetry_mismatches', 0)}",
    ]
    if isinstance((snap := report.get("official_agy_snapshot")), dict):
        lines.append(f"   AGY Official    : {_fmt_int(snap.get('steps', 0))} steps | avg_in={_fmt_tokens(int(snap.get('avg_input_per_step', 0)))}/step | cache_hit={float(snap.get('cache_hit_rate_pct', 0.0)):.2f}% | mid_zero={_fmt_int(snap.get('mid_zero_steps', 0))} ({float(snap.get('mid_zero_rate_pct', 0.0)):.2f}%)" + (f" | ApiEquiv ~${float(snap.get('est_cost_usd', 0.0)):.2f} (ref only)" if show_cost else ""))
    if show_cost:
        d1x = sav.get("direct_saved_1x_usd") or {}
        lines.append(f"   API-Equiv (Ref) : Matched ~${float(sav.get('api_equiv_cost_usd') or 0.0):.4f} | 1x Ref H ~${float(d1x.get('hydrogen') or 0.0):.2f} / C ~${float(d1x.get('carbon') or 0.0):.2f} / N ~${float(d1x.get('neon') or 0.0):.2f} / O ~${float(d1x.get('opus_5_5') or 0.0):.2f} (API-equiv cost is reference weight only)")
    lines.extend([
        "", "3. AGY Auto-Trigger Funnel (Guard Hooks)",
        f"   Guard Checks    : {_fmt_int(trig['total_guard_checks'])}  | Auto-Triggers: {_fmt_int(trig['total_triggers'])} (everyday={trig['everyday_triggers']}, heavy={trig['heavy_triggers']}, read-budget={trig['read_budget_triggers']}, bg-dispatched={trig.get('background_dispatched_triggers', 0)})",
        f"   Auto-Offloads   : followed={trig['triggers_followed']} / {trig['distinct_triggered_episodes']} episodes ({trig['conversion_rate_pct']}%) | started={trig['episodes_started']} collected={trig['episodes_collected']} | overrides={trig['override_local_only_count']}",
    ])
    if (pc := report.get("pools_and_compression") or {}):
        accts, presets = ", ".join(f"{k}:{v}" for k, v in sorted((pc.get("by_account") or {}).items())) or "default", ", ".join(f"{k}:{v}" for k, v in sorted((pc.get("by_preset") or {}).items())) or "none"
        lines.extend(["", "3c. Pools & Compression", f"   Pools           : Web Gemini {_fmt_tokens(pc.get('web_gemini_tokens_est', 0))} | Local :11435 {_fmt_tokens(pc.get('local_llm_tokens_est', 0))} | Cascade Hops={_fmt_int(int(pc.get('cascade_hops_total') or 0))}", f"   Compression     : Re-ingest Saved {_fmt_tokens(int(pc.get('reingest_saved_tokens_est') or 0))} | Accounts={accts} | Presets={presets}"])
    if report.get("by_scenario"):
        lines.extend(["", "3b. By Scenario (Matched Pure-Tokens)", f"   {'Scenario':<30} {'Tasks':>6} {'BridgeIn':>10} {'Out->AGY':>10} {'AvgLat':>8}"])
        lines.extend(f"   {nm:<30} {r['tasks']:>6} {_fmt_tokens(r['bridge_input_tokens_est']):>10} {_fmt_tokens(r['bridge_output_tokens_est']):>10} {r['avg_latency_s']:>7.2f}s" for nm, r in report["by_scenario"].items())

    cost_hdr = f" {'ApiEquiv$':>10}" if show_cost else ""
    _cc = lambda r: f" ${float(r.get('api_equiv_cost_usd') or 0.0):>8.4f}" if show_cost else ""
    for sec_title, col_lbl, field in (("4. By Channel", "Channel", "by_channel"), ("5. By Model", "Model", "by_model")):
        if report[field]:
            lines.extend(["", sec_title, f"   {col_lbl:<20} {'Tasks':>6} {'In':>9} {'Out':>8} {'Total':>9} {'Direct1x':>10} {'Ratio':>7} {'AvgLat':>8}{cost_hdr}"])
            lines.extend(f"   {nm:<20} {r['tasks']:>6} {_fmt_tokens(r['bridge_input_tokens_est']):>9} {_fmt_tokens(r['bridge_output_tokens_est']):>8} {_fmt_tokens(r['bridge_total_tokens_est']):>9} {_fmt_tokens(r['direct_tokens_saved_est']):>10} {float(r.get('compression_ratio') or 0.0):>6.2f}x {float(r.get('avg_latency_s') or 0.0):>7.2f}s{_cc(r)}" for nm, r in report[field].items())
    if report["by_day"]:
        lines.extend(["", "6. Daily Trend (Recent)", f"   {'Date':<12} {'Tasks':>6} {'In':>9} {'Out':>8} {'Total':>9} {'Direct1x':>10} {'Ratio':>7} {'Triggers':>9} {'Followed':>9}{cost_hdr}"])
        lines.extend(f"   {r['date']:<12} {r['tasks']:>6} {_fmt_tokens(r['bridge_input_tokens_est']):>9} {_fmt_tokens(r['bridge_output_tokens_est']):>8} {_fmt_tokens(r['bridge_total_tokens_est']):>9} {_fmt_tokens(r['direct_tokens_saved_est']):>10} {float(r.get('compression_ratio') or 0.0):>6.2f}x {r['triggers']:>9} {r['followed']:>9}{_cc(r)}" for r in report["by_day"][-14:])
    if show_cost:
        lines.extend(["", "Note: ApiEquiv$ is API-equivalent reference weight only (0.0 for local-llm)."])
    return "\n".join(lines) + "\n"
