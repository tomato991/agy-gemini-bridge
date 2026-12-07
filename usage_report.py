#!/usr/bin/env python3
"""CLI usage, token accounting, and AGY auto-trigger reporting (`bridge-usage` / `agy-bridge usage`)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional

import analytics
from _bridge_util import _fmt_int, _parse_iso_epoch, classify_task_scenario as _classify_task_scenario

LOCAL_LLM_CHANNELS = frozenset({"local-llm", "local_llm"})
TRIGGER_ACTIONS = frozenset({"nudge", "would_deny", "deny"})
READ_BUDGET_REASONS = frozenset({"large_file_budget_reached", "cumulative_budget_soft", "cumulative_budget_reached"})


def _fmt_tokens(val: Any) -> str:
    n = int(val or 0)
    return f"{n / 1e6:.2f}M" if n >= 1_000_000 else (f"{n / 1e3:.1f}K" if n >= 1_000 else str(n))


def _ug(grp: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    return {
        k: {
            "tasks": s["tasks"], "bridge_input_tokens_est": s["raw_input_tokens_est"], "bridge_output_tokens_est": s["condensed_result_tokens_est"],
            "bridge_total_tokens_est": s["total_tokens_est"], "direct_tokens_saved_est": s["direct_tokens_saved_est"],
            "avg_input_per_task": s["avg_input_per_task"], "compression_ratio": s["weighted_compression_ratio"],
            "api_equiv_cost_usd": s["api_equiv_cost_usd"], "avg_latency_s": s["avg_latency_s"],
        }
        for k, s in sorted(grp.items(), key=lambda kv: (-kv[1]["tasks"], kv[0]))
    }


def _load_official_agy_snapshot(usage_json_path: Optional[Path] = None, *, direct_saved: int = 0) -> Optional[Dict[str, Any]]:
    path = Path(usage_json_path).expanduser() if usage_json_path is not None else analytics.DEFAULT_USAGE_JSON_PATH.expanduser()
    raw = analytics._read_json_cached(path)
    if not isinstance(raw, dict) or not isinstance(raw.get("summary"), dict):
        return None
    _ga, _bd, s, _m = analytics._extract_usage_summary(raw)
    unc, out_t = int(s.get("uncached_input_tokens") or 0), int(s.get("output_tokens") or 0)
    tot_fresh, mid_z_in = unc + out_t, int(s.get("mid_zero_input_tokens") or 0)
    snap: Dict[str, Any] = {
        **{k: int(s.get(k) or 0) for k in ("steps", "avg_input_per_step", "total_input_tokens", "uncached_input_tokens", "cache_read_tokens", "output_tokens", "mid_zero_steps")},
        **{k: round(float(s.get(k) or 0.0), d) for k, d in (("cache_hit_rate_pct", 2), ("mid_zero_rate_pct", 2), ("est_cost_usd", 4))},
    }
    if tot_fresh > 0:
        snap["total_fresh_tokens"] = tot_fresh
        snap["direct_saved_share_of_total_fresh_pct"] = round(100.0 * direct_saved / tot_fresh, 3)
        if mid_z_in > 0:
            non_mid = max(0, tot_fresh - mid_z_in)
            snap["mid_zero_input_tokens"], snap["non_mid_zero_fresh_tokens"] = mid_z_in, non_mid
            if non_mid > 0:
                snap["direct_saved_share_of_non_mid_zero_fresh_pct"] = round(100.0 * direct_saved / non_mid, 3)
    return snap


def build_usage_report(
    bridge_root: Path, *, days: int = 14, today_only: bool = False, since_iso: Optional[str] = None, until_iso: Optional[str] = None,
    hours: Optional[float] = None, include_synthetic: bool = False, model_filter: Optional[str] = None, channel_filter: Optional[str] = None,
    task_type_filter: Optional[str] = None, include_uncollected: bool = False, usage_json_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Build consolidated bridge invocation, token consumption, AGY savings, and auto-trigger report."""
    t_dir, today_str = analytics.resolve_telemetry_dir(bridge_root), analytics._local_today_str()
    since_ts, until_ts = _parse_iso_epoch(since_iso), _parse_iso_epoch(until_iso)
    hrs = None
    if hours is not None:
        if (hrs := float(hours)) <= 0.0:
            raise ValueError("hours must be > 0")
        if since_ts is None:
            since_ts = (until_ts if until_ts is not None else datetime.now(timezone.utc).timestamp()) - hrs * 3600.0
    since_date = datetime.fromtimestamp(since_ts).astimezone().strftime("%Y-%m-%d") if since_ts is not None else (today_str if today_only else ((datetime.now(timezone.utc) - timedelta(days=max(1, int(days)) - 1)).strftime("%Y-%m-%d") if days > 0 else None))
    until_date = datetime.fromtimestamp(until_ts).astimezone().strftime("%Y-%m-%d") if until_ts is not None else today_str
    off = analytics._summarize_offload_shared(
        t_dir / "offload_events.jsonl", days=days, today_only=today_only, today_str=today_str, since_date=since_date,
        since_ts=since_ts, until_ts=until_ts, include_synthetic=include_synthetic, include_uncollected=include_uncollected,
        model_filter=model_filter, channel_filter=channel_filter, task_type_filter=task_type_filter, with_scenarios=True, usage_mode=True,
    )
    auto_trig = analytics.summarize_guard_funnel_auto_triggers(t_dir, today_only=today_only, today_str=today_str, since_date=since_date, include_synthetic=include_synthetic, since_ts=since_ts, until_ts=until_ts)
    by_day_map = {k: dict(v) for k, v in off["base_day"].items()}
    for d, cnt in auto_trig["triggers_by_day"].items():
        by_day_map.setdefault(d, {"date": d, "tasks": 0, "bridge_input_tokens_est": 0, "bridge_output_tokens_est": 0, "bridge_total_tokens_est": 0, "direct_tokens_saved_est": 0, "avg_input_per_task": 0.0, "compression_ratio": 0.0, "api_equiv_cost_usd": 0.0, "triggers": 0, "followed": 0})["triggers"] += cnt
    for d, cnt in auto_trig["followed_by_day"].items():
        if d in by_day_map:
            by_day_map[d]["followed"] += cnt
    for row in by_day_map.values():
        nt, bin_t, bout_t = row["tasks"], row["bridge_input_tokens_est"], row["bridge_output_tokens_est"]
        row["avg_input_per_task"], row["compression_ratio"], row["api_equiv_cost_usd"] = (round(bin_t / nt, 1) if nt > 0 else 0.0), (round(bin_t / max(1, bout_t), 2) if bout_t > 0 else 0.0), round(float(row["api_equiv_cost_usd"]), 4)
    grps, pc, sav = off["groups"], dict(off["pools_and_compression"]), off["agy_savings"]
    pc["by_pool"] = _ug(pc["by_pool"])
    win_h = hrs if hrs is not None else (max(1e-6, ((until_ts if until_ts is not None else datetime.now(timezone.utc).timestamp()) - since_ts) / 3600.0) if since_ts is not None else (24.0 if today_only else (float(days) * 24.0 if days > 0 else float(max(1, len(by_day_map))) * 24.0)))
    gcfg = analytics._read_json_cached(Path("~/.config/agy-gemini-bridge/guard.json").expanduser()) or {}
    accts = max(len(gcfg.get("gemini_account_urls") or ()), len(gcfg.get("gemini_account_indices") or ()), len(pc.get("by_account") or ()), 1)
    web_t, loc_t = int(pc.get("web_gemini_tasks") or 0), int(pc.get("local_llm_tasks") or 0)
    web_cap, loc_cap, sw_a = 100.0 * accts * win_h, 600.0 * win_h, auto_trig.get("swarm_adoption") or {}
    utilization = {
        "window_hours": round(win_h, 3), "accounts": accts,
        "web_gemini_tasks": web_t, "web_pool_capacity_tasks": round(web_cap, 1), "web_pool_utilization_pct": round(100.0 * web_t / max(1e-6, web_cap), 3),
        "local4b_tasks": loc_t, "local4b_capacity_tasks": round(loc_cap, 1), "local4b_utilization_pct": round(100.0 * loc_t / max(1e-6, loc_cap), 3),
        "bridge_error_rate_pct": float(auto_trig.get("bridge_error_rate_pct") or 0.0),
        "bridge_runs_completed": int(auto_trig.get("bridge_runs_completed") or 0), "bridge_runs_errored": int(auto_trig.get("bridge_runs_errored") or 0),
        "m1_readonly_redirected": int(sw_a.get("readonly_role_redirected") or 0), "m1_failopen_retry": int(sw_a.get("m1_failopen_retry") or 0),
        "m2_digest_inlined": int(sw_a.get("swarm_digest_inlined") or 0), "m2_digest_inlined_tier0_map": int(sw_a.get("swarm_digest_inlined_tier0_map") or 0),
        "m2_digest_inlined_cached": int(sw_a.get("swarm_digest_inlined_cached") or 0), "m2_digest_predispatched": int(sw_a.get("swarm_digest_predispatched") or 0),
        "m3_subagent_denied": int(sw_a.get("subagent_denied_to_bridge") or 0), "swarm_s1_injected": int(sw_a.get("swarm_s1_injected") or 0),
        "b8_stale_reset": int(sw_a.get("b8_stale_reset") or 0), "worker_cli_offloads": int((grps["by_caller_kind"].get("swarm_worker") or {}).get("tasks") or 0),
        "direct_web_saved_tokens": int(sav.get("direct_web_saved_tokens") or 0), "digest_reuse_saved_tokens": int(sav.get("digest_reuse_saved_tokens") or 0),
    }
    return {
        "status": "OK", "command": "usage", "telemetry_dir": str(t_dir),
        "window": {"days": 1 if today_only else int(days), "hours": hrs, "today_only": bool(today_only), "since_date": since_date, "until_date": until_date, "since_iso": since_iso, "until_iso": until_iso, "include_synthetic": bool(include_synthetic), "synthetic_events_excluded": off["synth_excl"]},
        "invocations": off["invocations"], "bridge_tokens": off["bridge_tokens"], "pools_and_compression": pc,
        "agy_savings": sav, "official_agy_snapshot": _load_official_agy_snapshot(usage_json_path, direct_saved=int(sav["direct_tokens_saved_est"])),
        "latency": off["latency"], "auto_triggers": {k: v for k, v in auto_trig.items() if k not in ("triggers_by_day", "followed_by_day")},
        "utilization": utilization,
        "by_scenario": _ug(grps["by_scenario"]), "by_channel": _ug(grps["by_channel"]), "by_model": _ug(grps["by_web_model"]),
        "by_task_type": _ug(grps["by_task_type"]), "by_caller_kind": _ug(grps["by_caller_kind"]),
        "by_day": [by_day_map[k] for k in sorted(by_day_map)],
    }


def render_usage_terminal(report: Dict[str, Any], *, show_cost: bool = False) -> str:
    """Render a concise, zero-emoji pure-Tokens terminal usage report."""
    win, inv, bt, sav, lat, trig = (report[k] for k in ("window", "invocations", "bridge_tokens", "agy_savings", "latency", "auto_triggers"))
    scope = f"last {float(win['hours']):g}h ({win.get('since_date')}..{win.get('until_date')})" if win.get("hours") is not None else (f"{win.get('since_iso') or '*'} .. {win.get('until_iso') or 'now'}" if (win.get("since_iso") or win.get("until_iso")) else (f"today ({win['until_date']})" if win["today_only"] else (f"last {win['days']}d ({win['since_date']}..{win['until_date']})" if win["days"] > 0 else "all-time")))
    syn_lbl = "including synthetic" if win["include_synthetic"] else f"real only ({win['synthetic_events_excluded']} synthetic excluded)"
    _ft = _fmt_tokens
    reuse_tok, web_dir = int(sav.get("digest_reuse_saved_tokens") or 0), int(sav.get("direct_web_saved_tokens") if sav.get("direct_web_saved_tokens") is not None else sav["direct_tokens_saved_est"])
    reuse_sfx = f" | web-direct {_ft(web_dir)}, digest-reuse {_ft(reuse_tok)}" if reuse_tok > 0 else ""
    lines = [
        f"AGY <-> Gemini Bridge Usage ({scope} | {syn_lbl})", "=" * 74, "1. Invocations & Latency",
        f"   Completed Tasks : {_fmt_int(inv['completed_tasks'])}  (raw events: {_fmt_int(inv['total_raw_events'])}, fast-run: {_fmt_int(inv['fast_run_count'])}, warm hits: {_fmt_int(inv['warm_pool_hits'])}, handoffs: {_fmt_int(inv['handoff_count'])})",
        f"   Latency (s)     : avg={lat['avg_s']}s  p50={lat['p50_s']}s  p95={lat['p95_s']}s  (n={lat['samples']})", "",
        "2. Bridge Token Consumption vs. AGY Offload Proxy (Pure Tokens)",
        f"   Bridge Consumed : {_ft(bt['total_tokens_est'])} ({_fmt_int(bt['total_tokens_est'])})  [in: {_ft(bt['input_tokens_est'])}, out->AGY: {_ft(bt['output_tokens_est'])}]",
        f"   Quota Split     : Web Gemini {_ft(bt['web_gemini_tokens_est'])} | Local :11435 (0 cloud) {_ft(bt['local_llm_tokens_est'])}",
        f"   Direct Offloaded: 1x {_ft(sav['direct_tokens_saved_est'])}{reuse_sfx} | large-file 1x {_ft(sav.get('large_file_direct_saved_est', 0))} (compression {sav['avg_compression_ratio']}x)",
        f"   Unclosed/Invalid: {bt.get('invalid_or_unclosed_tasks', 0)} tasks  [in: {_ft(bt.get('invalid_or_unclosed_input_est', 0))}, out: {_ft(bt.get('invalid_or_unclosed_output_est', 0))}] | mismatches: {inv.get('telemetry_mismatches', 0)}",
    ]
    if isinstance((snap := report.get("official_agy_snapshot")), dict):
        ex = "".join([
            *(f" | {lbl}={float(snap[k]):.3f}%" for lbl, k in (("saved/fresh", "direct_saved_share_of_total_fresh_pct"), ("saved/non_mid_z", "direct_saved_share_of_non_mid_zero_fresh_pct")) if snap.get(k) is not None),
            *([f" | ApiEquiv ~${float(snap.get('est_cost_usd', 0.0)):.2f} (ref only)"] if show_cost else []),
        ])
        lines.append(f"   AGY Official    : {_fmt_int(snap.get('steps', 0))} steps | avg_in={_ft(snap.get('avg_input_per_step'))}/step | cache_hit={float(snap.get('cache_hit_rate_pct', 0.0)):.2f}% | mid_zero={_fmt_int(snap.get('mid_zero_steps', 0))} ({float(snap.get('mid_zero_rate_pct', 0.0)):.2f}%){ex}")
    if show_cost and (d1x := sav.get("direct_saved_1x_usd") or {}):
        lines.append(f"   API-Equiv (Ref) : Matched ~${float(sav.get('api_equiv_cost_usd') or 0.0):.4f} | 1x Ref H ~${float(d1x.get('hydrogen') or 0.0):.2f} / C ~${float(d1x.get('carbon') or 0.0):.2f} / N ~${float(d1x.get('neon') or 0.0):.2f} / O ~${float(d1x.get('opus_5_5') or 0.0):.2f} (API-equiv cost is reference weight only)")
    lines.extend(["", "3. AGY Auto-Trigger Funnel (Guard Hooks)", f"   Guard Checks    : {_fmt_int(trig['total_guard_checks'])}  | Auto-Triggers: {_fmt_int(trig['total_triggers'])} (everyday={trig['everyday_triggers']}, heavy={trig['heavy_triggers']}, read-budget={trig['read_budget_triggers']}, bg-dispatched={trig.get('background_dispatched_triggers', 0)})", f"   Auto-Offloads   : followed={trig['triggers_followed']} / {trig['distinct_triggered_episodes']} episodes ({trig['conversion_rate_pct']}%) | started={trig['episodes_started']} collected={trig['episodes_collected']} | overrides={trig['override_local_only_count']}"])
    if (pc := report.get("pools_and_compression") or {}):
        accts, presets = ", ".join(f"{k}:{v}" for k, v in sorted((pc.get("by_account") or {}).items())) or "default", ", ".join(f"{k}:{v}" for k, v in sorted((pc.get("by_preset") or {}).items())) or "none"
        lines.extend(["", "3c. Pools & Compression", f"   Pools           : Web Gemini {_ft(pc.get('web_gemini_tokens_est'))} | Local :11435 {_ft(pc.get('local_llm_tokens_est'))} | Cascade Hops={_fmt_int(int(pc.get('cascade_hops_total') or 0))}", f"   Compression     : Re-ingest Saved {_ft(pc.get('reingest_saved_tokens_est'))} | Accounts={accts} | Presets={presets}"])
    if (ut := report.get("utilization")):
        lines.extend([
            "", "3d. Utilization & Swarm Adoption",
            f"   Pool Utilization: Web Gemini {float(ut.get('web_pool_utilization_pct') or 0.0):.3f}% ({ut.get('web_gemini_tasks', 0)}/{ut.get('web_pool_capacity_tasks', 0)} tasks, accounts={ut.get('accounts', 1)}, window={ut.get('window_hours', 0)}h) | Local :11435 {float(ut.get('local4b_utilization_pct') or 0.0):.3f}% ({ut.get('local4b_tasks', 0)}/{ut.get('local4b_capacity_tasks', 0)} tasks) | err_rate={float(ut.get('bridge_error_rate_pct') or 0.0):.2f}%",
            f"   Swarm Adoption  : S1={ut.get('swarm_s1_injected', 0)} | M1 redir={ut.get('m1_readonly_redirected', 0)} failopen={ut.get('m1_failopen_retry', 0)} | M2 inlined={ut.get('m2_digest_inlined', 0)} (tier0={ut.get('m2_digest_inlined_tier0_map', 0)}, cached={ut.get('m2_digest_inlined_cached', 0)}) predisp={ut.get('m2_digest_predispatched', 0)} | M3 subagent_deny={ut.get('m3_subagent_denied', 0)} | B8 reset={ut.get('b8_stale_reset', 0)} | worker_cli={ut.get('worker_cli_offloads', 0)}",
            f"   Direct vs Reuse : web-direct {_ft(ut.get('direct_web_saved_tokens', 0))} | digest-reuse {_ft(ut.get('digest_reuse_saved_tokens', 0))} | m2-inlined={ut.get('m2_digest_inlined', 0)}",
        ])
    if report.get("by_scenario"):
        lines.extend(["", "3b. By Scenario (Matched Pure-Tokens)", f"   {'Scenario':<30} {'Tasks':>6} {'BridgeIn':>10} {'Out->AGY':>10} {'AvgLat':>8}", *(f"   {nm:<30} {r['tasks']:>6} {_ft(r['bridge_input_tokens_est']):>10} {_ft(r['bridge_output_tokens_est']):>10} {r['avg_latency_s']:>7.2f}s" for nm, r in report["by_scenario"].items())])
    cost_hdr = f" {'ApiEquiv$':>10}" if show_cost else ""
    _row = lambda lbl, w, r, tail: f"   {lbl:<{w}} {r['tasks']:>6} {_ft(r['bridge_input_tokens_est']):>9} {_ft(r['bridge_output_tokens_est']):>8} {_ft(r['bridge_total_tokens_est']):>9} {_ft(r['direct_tokens_saved_est']):>10} {float(r.get('compression_ratio') or 0.0):>6.2f}x {tail}" + (f" ${float(r.get('api_equiv_cost_usd') or 0.0):>8.4f}" if show_cost else "")
    for sec_title, col_lbl, field in (("4. By Channel", "Channel", "by_channel"), ("5. By Model", "Model", "by_model"), ("5b. By Caller Kind", "CallerKind", "by_caller_kind")):
        if report.get(field):
            lines.extend(["", sec_title, f"   {col_lbl:<20} {'Tasks':>6} {'In':>9} {'Out':>8} {'Total':>9} {'Direct1x':>10} {'Ratio':>7} {'AvgLat':>8}{cost_hdr}", *(_row(nm, 20, r, f"{float(r.get('avg_latency_s') or 0.0):>7.2f}s") for nm, r in report[field].items())])
    if report["by_day"]:
        lines.extend(["", "6. Daily Trend (Recent)", f"   {'Date':<12} {'Tasks':>6} {'In':>9} {'Out':>8} {'Total':>9} {'Direct1x':>10} {'Ratio':>7} {'Triggers':>9} {'Followed':>9}{cost_hdr}", *(_row(r["date"], 12, r, f"{r['triggers']:>9} {r['followed']:>9}") for r in report["by_day"][-14:])])
    if show_cost:
        lines.extend(["", "Note: ApiEquiv$ is API-equivalent reference weight only (0.0 for local-llm)."])
    return "\n".join(lines) + "\n"
