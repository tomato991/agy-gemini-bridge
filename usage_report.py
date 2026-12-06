#!/usr/bin/env python3
"""CLI usage, token accounting, and AGY auto-trigger reporting (`bridge-usage` / `agy-bridge usage`)."""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import analytics

LOCAL_LLM_CHANNELS = frozenset({"local-llm", "local_llm"})
TRIGGER_ACTIONS = frozenset({"nudge", "would_deny", "deny"})
READ_BUDGET_REASONS = frozenset({
    "large_file_budget_reached",
    "cumulative_budget_soft",
    "cumulative_budget_reached",
})


from _bridge_util import _fmt_int


def _fmt_tokens(val: int) -> str:
    n = int(val)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def _percentile(sorted_vals: Sequence[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return round(float(sorted_vals[0]), 3)
    k = (len(sorted_vals) - 1) * (pct / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return round(float(sorted_vals[int(k)]), 3)
    d0 = sorted_vals[f] * (c - k)
    d1 = sorted_vals[c] * (k - f)
    return round(float(d0 + d1), 3)


from _bridge_util import _parse_iso_epoch, classify_task_scenario as _classify_task_scenario


def _event_ts_epoch(ev: Dict[str, Any]) -> Optional[float]:
    for key in ("ts_utc", "ts"):
        val = ev.get(key)
        if val:
            ep = _parse_iso_epoch(str(val))
            if ep is not None:
                return ep
    return None


def _event_in_window(
    ev: Dict[str, Any],
    *,
    since_ts: Optional[float],
    until_ts: Optional[float],
    since_date: Optional[str],
    today_only: bool,
    today_str: str,
) -> bool:
    if since_ts is not None or until_ts is not None:
        ep = _event_ts_epoch(ev)
        if ep is None:
            return False
        if since_ts is not None and ep < since_ts:
            return False
        if until_ts is not None and ep >= until_ts:
            return False
        return True
    dstr = _event_date_str(ev, today_str)
    return _date_in_window(dstr, since_date=since_date, today_only=today_only, today_str=today_str)


def _date_in_window(date_str: str, *, since_date: Optional[str], today_only: bool, today_str: str) -> bool:
    if not date_str:
        return True
    if today_only:
        return date_str == today_str
    if since_date:
        return date_str >= since_date
    return True


def _event_date_str(ev: Dict[str, Any], fallback: str) -> str:
    dl = str(ev.get("date_local") or "").strip()
    if len(dl) >= 10:
        return dl[:10]
    ts = str(ev.get("ts_utc") or "").strip()
    if len(ts) >= 10:
        return ts[:10]
    return fallback


def _summarize_auto_triggers(
    telemetry_dir: Path,
    *,
    days: int,
    today_only: bool,
    today_str: str,
    since_date: Optional[str],
    include_synthetic: bool,
    since_ts: Optional[float] = None,
    until_ts: Optional[float] = None,
) -> Dict[str, Any]:
    raw_events, _meta = analytics._read_guard_funnel_files(telemetry_dir)

    decisions: List[Dict[str, Any]] = []
    started_eps: Dict[Tuple[str, int], Dict[str, Any]] = {}
    collected_eps: Dict[Tuple[str, int], Dict[str, Any]] = {}
    stop_uncollected = 0
    triggers_by_day: Dict[str, int] = {}
    followed_by_day: Dict[str, int] = {}

    for ev in raw_events:
        if bool(ev.get("synthetic")) and not include_synthetic:
            continue
        dstr = _event_date_str(ev, today_str)
        if not _event_in_window(
            ev,
            since_ts=since_ts,
            until_ts=until_ts,
            since_date=since_date,
            today_only=today_only,
            today_str=today_str,
        ):
            continue
        etype = str(ev.get("event_type") or ev.get("event") or "").strip().lower()
        sess = str(ev.get("session_hash") or ev.get("session_key") or ev.get("conversation_hash") or ev.get("workspace_hash") or "")
        ep = int(ev.get("episode_id") or 1)
        ep_key = (sess, ep)

        if etype == "guard_decision":
            decisions.append(ev)
        elif etype == "bridge_started":
            started_eps[ep_key] = ev
        elif etype == "bridge_collected":
            collected_eps[ep_key] = ev
        elif etype == "stop_audit" and str(ev.get("status") or "") == "pack_or_relay_uncollected":
            stop_uncollected += 1

    by_reason: Dict[str, int] = {}
    by_action: Dict[str, int] = {}
    triggered_decision_ids: Dict[str, str] = {}
    triggered_episodes: Dict[Tuple[str, int], str] = {}
    total_triggers = 0
    everyday_triggers = 0
    heavy_triggers = 0
    read_budget_triggers = 0
    background_dispatched_triggers = 0
    override_count = 0

    for dec in decisions:
        action = str(dec.get("action") or "none").strip().lower()
        reason = str(dec.get("reason") or "below_threshold").strip().lower()
        dstr = _event_date_str(dec, today_str)
        if reason == "override_local_only":
            override_count += 1
        if action in TRIGGER_ACTIONS:
            w = 1 + max(0, int(dec.get("suppressed_count") or 0))
            total_triggers += w
            by_action[action] = by_action.get(action, 0) + w
            by_reason[reason] = by_reason.get(reason, 0) + w
            triggers_by_day[dstr] = triggers_by_day.get(dstr, 0) + w
            if bool(dec.get("background_dispatched")):
                background_dispatched_triggers += w
            if reason == "everyday_intent_prompt":
                everyday_triggers += w
            elif reason == "heavy_intent_prompt":
                heavy_triggers += w
            elif reason in READ_BUDGET_REASONS:
                read_budget_triggers += w
            did = str(dec.get("decision_id") or "").strip()
            if did:
                triggered_decision_ids[did] = dstr
            sess = str(dec.get("session_hash") or dec.get("session_key") or dec.get("conversation_hash") or dec.get("workspace_hash") or "")
            ep = int(dec.get("episode_id") or 1)
            triggered_episodes[(sess, ep)] = dstr

    followed_episodes: set[Tuple[str, int]] = set()
    for ep_key, ev in list(started_eps.items()) + list(collected_eps.items()):
        last_did = str(ev.get("last_decision_id") or "").strip()
        if last_did and last_did in triggered_decision_ids:
            if ep_key not in followed_episodes:
                followed_episodes.add(ep_key)
                dstr = triggered_decision_ids[last_did]
                followed_by_day[dstr] = followed_by_day.get(dstr, 0) + 1
        elif ep_key in triggered_episodes:
            if ep_key not in followed_episodes:
                followed_episodes.add(ep_key)
                dstr = triggered_episodes[ep_key]
                followed_by_day[dstr] = followed_by_day.get(dstr, 0) + 1

    triggers_followed = len(followed_episodes)
    # Cap denominator on distinct triggered episodes when multiple nudges occur in one episode,
    # while also exposing raw trigger_events vs episode conversion cleanly.
    distinct_triggered_episodes = len(triggered_episodes)
    conv_denom = distinct_triggered_episodes if distinct_triggered_episodes > 0 else total_triggers
    conversion_pct = round(100.0 * triggers_followed / conv_denom, 1) if conv_denom > 0 else 0.0

    return {
        "total_guard_checks": len(decisions),
        "total_triggers": total_triggers,
        "distinct_triggered_episodes": distinct_triggered_episodes,
        "everyday_triggers": everyday_triggers,
        "heavy_triggers": heavy_triggers,
        "read_budget_triggers": read_budget_triggers,
        "background_dispatched_triggers": background_dispatched_triggers,
        "override_local_only_count": override_count,
        "by_reason": by_reason,
        "by_action": by_action,
        "episodes_started": len(started_eps),
        "episodes_collected": len(collected_eps),
        "triggers_followed": triggers_followed,
        "conversion_rate_pct": min(100.0, conversion_pct),
        "stop_uncollected_count": stop_uncollected,
        "triggers_by_day": triggers_by_day,
        "followed_by_day": followed_by_day,
    }


def _aggregate_group(tasks: Sequence[Dict[str, Any]], key: str) -> Dict[str, Dict[str, Any]]:
    buckets: Dict[str, List[Dict[str, Any]]] = {}
    for t in tasks:
        val = str(t.get(key) or "unspecified").strip() or "unspecified"
        buckets.setdefault(val, []).append(t)

    out: Dict[str, Dict[str, Any]] = {}
    for name, items in sorted(buckets.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        cnt = len(items)
        in_tok = sum(int(x.get("raw_input_tokens_est") or 0) for x in items)
        out_tok = sum(int(x.get("condensed_result_tokens_est") or 0) for x in items)
        direct_saved = sum(
            int(
                x.get("direct_tokens_saved_est")
                if x.get("direct_tokens_saved_est") is not None
                else max(0, int(x.get("raw_input_tokens_est") or 0) - int(x.get("condensed_result_tokens_est") or 0))
            )
            for x in items
        )
        avg_in = round(in_tok / cnt, 1) if cnt > 0 else 0.0
        comp_ratio = round(in_tok / max(1, out_tok), 2) if out_tok > 0 else 0.0
        api_cost = round(sum(float(x.get("api_equiv_cost_usd") or 0.0) for x in items), 4)
        lats = [float(x.get("latency_s") or 0.0) for x in items if float(x.get("latency_s") or 0.0) > 0]
        out[name] = {
            "tasks": cnt,
            "bridge_input_tokens_est": in_tok,
            "bridge_output_tokens_est": out_tok,
            "bridge_total_tokens_est": in_tok + out_tok,
            "direct_tokens_saved_est": direct_saved,
            "avg_input_per_task": avg_in,
            "compression_ratio": comp_ratio,
            "api_equiv_cost_usd": api_cost,
            "avg_latency_s": round(sum(lats) / len(lats), 3) if lats else 0.0,
        }
    return out


def _load_official_agy_snapshot(usage_json_path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    path = (
        Path(usage_json_path).expanduser()
        if usage_json_path is not None
        else analytics.DEFAULT_USAGE_JSON_PATH.expanduser()
    )
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(raw, dict) or not isinstance(raw.get("summary"), dict):
        return None
    _gen_at, _bdate, summary, _models = analytics._extract_usage_summary(raw)
    return {
        "steps": int(summary.get("steps") or 0),
        "avg_input_per_step": int(summary.get("avg_input_per_step") or 0),
        "total_input_tokens": int(summary.get("total_input_tokens") or 0),
        "uncached_input_tokens": int(summary.get("uncached_input_tokens") or 0),
        "cache_read_tokens": int(summary.get("cache_read_tokens") or 0),
        "output_tokens": int(summary.get("output_tokens") or 0),
        "cache_hit_rate_pct": round(float(summary.get("cache_hit_rate_pct") or 0.0), 2),
        "mid_zero_steps": int(summary.get("mid_zero_steps") or 0),
        "mid_zero_rate_pct": round(float(summary.get("mid_zero_rate_pct") or 0.0), 2),
        "est_cost_usd": round(float(summary.get("est_cost_usd") or 0.0), 4),
    }


def build_usage_report(
    bridge_root: Path,
    *,
    days: int = 14,
    today_only: bool = False,
    since_iso: Optional[str] = None,
    until_iso: Optional[str] = None,
    include_synthetic: bool = False,
    model_filter: Optional[str] = None,
    channel_filter: Optional[str] = None,
    task_type_filter: Optional[str] = None,
    include_uncollected: bool = False,
    usage_json_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Build consolidated bridge invocation, token consumption, AGY savings, and auto-trigger report."""
    telemetry_dir = analytics.resolve_telemetry_dir(bridge_root)
    today_str = analytics._local_today_str()
    since_ts = _parse_iso_epoch(since_iso)
    until_ts = _parse_iso_epoch(until_iso)
    since_date: Optional[str] = None
    if since_ts is not None:
        since_date = datetime.fromtimestamp(since_ts).astimezone().strftime("%Y-%m-%d")
    elif today_only:
        since_date = today_str
    elif days > 0:
        since_dt = datetime.now(timezone.utc) - timedelta(days=max(1, int(days)) - 1)
        since_date = since_dt.strftime("%Y-%m-%d")
    until_date = (
        datetime.fromtimestamp(until_ts).astimezone().strftime("%Y-%m-%d")
        if until_ts is not None
        else today_str
    )

    events_path = telemetry_dir / "offload_events.jsonl"
    all_raw_events = analytics._read_events(events_path)

    synthetic_excluded = 0
    window_events: List[Dict[str, Any]] = []
    by_event_type: Dict[str, int] = {}
    warm_pool_events = 0
    fast_run_events = 0

    for ev in all_raw_events:
        is_syn = bool(ev.get("synthetic"))
        if not _event_in_window(
            ev,
            since_ts=since_ts,
            until_ts=until_ts,
            since_date=since_date,
            today_only=today_only,
            today_str=today_str,
        ):
            continue
        if is_syn and not include_synthetic:
            synthetic_excluded += 1
            continue
        window_events.append(ev)
        et = str(ev.get("event_type") or "unknown").strip().lower()
        by_event_type[et] = by_event_type.get(et, 0) + 1
        note = str(ev.get("note") or "")
        if "warm=True" in note or str(ev.get("channel") or "") == "ego-browser-warm":
            warm_pool_events += 1
        if "fast_run" in note:
            fast_run_events += 1

    # Exclude non-execution metadata events (like standalone handoff) from Gemini task dedup
    exec_events = [e for e in window_events if str(e.get("event_type") or "").lower() != "handoff"]
    tasks, pending_pack_only = analytics._deduplicate_task_events(
        exec_events,
        include_uncollected=include_uncollected,
    )

    if model_filter:
        mf = model_filter.strip().lower()
        tasks = [t for t in tasks if mf in str(t.get("web_model") or "").lower()]
    if channel_filter:
        cf = channel_filter.strip().lower()
        tasks = [t for t in tasks if cf in str(t.get("channel") or "").lower()]
    if task_type_filter:
        tf = task_type_filter.strip().lower()
        tasks = [t for t in tasks if tf in str(t.get("task_type") or "").lower()]

    for t in tasks:
        t["scenario"] = _classify_task_scenario(t)

    realized_ids = {str(t.get("task_id") or "") for t in tasks if t.get("task_id")}
    unclosed_groups: Dict[str, List[Dict[str, Any]]] = {}
    for ev in exec_events:
        tid = str(ev.get("task_id") or "").strip()
        if tid and tid not in realized_ids:
            unclosed_groups.setdefault(tid, []).append(ev)
    invalid_in_tok = 0
    invalid_out_tok = 0
    for grp in unclosed_groups.values():
        invalid_in_tok += max(int(e.get("raw_input_tokens_est") or 0) for e in grp)
        invalid_out_tok += max(int(e.get("condensed_result_tokens_est") or 0) for e in grp)

    in_tokens = sum(int(t.get("raw_input_tokens_est") or 0) for t in tasks)
    out_tokens = sum(int(t.get("condensed_result_tokens_est") or 0) for t in tasks)
    total_bridge_tokens = in_tokens + out_tokens

    local_tokens = 0
    web_tokens = 0
    reingest_saved_tokens = 0
    cascade_hops_total = 0
    by_account: Dict[str, int] = {}
    by_preset: Dict[str, int] = {}
    for t in tasks:
        tok = int(t.get("raw_input_tokens_est") or 0) + int(t.get("condensed_result_tokens_est") or 0)
        ch = str(t.get("channel") or "").strip().lower()
        explicit_local_tok = int(t.get("local_llm_tokens_est") or 0)
        if ch in LOCAL_LLM_CHANNELS or str(t.get("pool") or "").strip().lower() == "local-llm":
            local_tokens += explicit_local_tok if explicit_local_tok > 0 else tok
        else:
            web_tokens += tok
            if explicit_local_tok > 0:
                local_tokens += explicit_local_tok
        reingest_saved_tokens += int(t.get("reingest_saved_tokens_est") or 0)
        cascade_hops_total += int(t.get("cascade_hops") or 0)
        acct_idx = t.get("account_index")
        if acct_idx is not None:
            acct_key = f"u/{acct_idx}"
            by_account[acct_key] = by_account.get(acct_key, 0) + 1
        preset_name = str(t.get("preset") or "").strip()
        if preset_name:
            by_preset[preset_name] = by_preset.get(preset_name, 0) + 1

    direct_saved = sum(int(t.get("direct_tokens_saved_est") or 0) for t in tasks)
    large_file_tasks = [t for t in tasks if t.get("scenario") == "large_file_or_diff"]
    large_file_direct_saved = sum(int(t.get("direct_tokens_saved_est") or 0) for t in large_file_tasks)
    telemetry_mismatches = sum(1 for t in tasks if t.get("telemetry_mismatch"))
    api_equiv_cost_usd = round(sum(float(t.get("api_equiv_cost_usd") or 0.0) for t in tasks), 4)
    direct_saved_1x_usd = {
        "hydrogen": round(sum(float(t.get("hydrogen_equiv_usd_1x") or 0.0) for t in tasks), 4),
        "carbon": round(sum(float(t.get("carbon_equiv_usd_1x") or 0.0) for t in tasks), 4),
        "neon": round(sum(float(t.get("neon_equiv_usd_1x") or 0.0) for t in tasks), 4),
        "opus_5_5": round(sum(float(t.get("opus_equiv_usd_1x") or 0.0) for t in tasks), 4),
    }
    avg_ratio = round(in_tokens / max(1, out_tokens), 2) if out_tokens > 0 else 0.0

    lats = sorted(float(t.get("latency_s") or 0.0) for t in tasks if float(t.get("latency_s") or 0.0) > 0)
    latency_stats = {
        "samples": len(lats),
        "avg_s": round(sum(lats) / len(lats), 3) if lats else 0.0,
        "p50_s": _percentile(lats, 50),
        "p95_s": _percentile(lats, 95),
        "min_s": round(lats[0], 3) if lats else 0.0,
        "max_s": round(lats[-1], 3) if lats else 0.0,
    }

    auto_triggers = _summarize_auto_triggers(
        telemetry_dir,
        days=days,
        today_only=today_only,
        today_str=today_str,
        since_date=since_date,
        include_synthetic=include_synthetic,
        since_ts=since_ts,
        until_ts=until_ts,
    )

    by_day_map: Dict[str, Dict[str, Any]] = {}
    for t in tasks:
        d = str(t.get("date_local") or today_str)
        row = by_day_map.setdefault(
            d,
            {
                "date": d,
                "tasks": 0,
                "bridge_input_tokens_est": 0,
                "bridge_output_tokens_est": 0,
                "bridge_total_tokens_est": 0,
                "direct_tokens_saved_est": 0,
                "avg_input_per_task": 0.0,
                "compression_ratio": 0.0,
                "api_equiv_cost_usd": 0.0,
                "triggers": 0,
                "followed": 0,
            },
        )
        t_in = int(t.get("raw_input_tokens_est") or 0)
        t_out = int(t.get("condensed_result_tokens_est") or 0)
        row["tasks"] += 1
        row["bridge_input_tokens_est"] += t_in
        row["bridge_output_tokens_est"] += t_out
        row["bridge_total_tokens_est"] += t_in + t_out
        row["direct_tokens_saved_est"] += int(t.get("direct_tokens_saved_est") or 0)
        row["api_equiv_cost_usd"] += float(t.get("api_equiv_cost_usd") or 0.0)

    for d, cnt in auto_triggers["triggers_by_day"].items():
        row = by_day_map.setdefault(
            d,
            {
                "date": d,
                "tasks": 0,
                "bridge_input_tokens_est": 0,
                "bridge_output_tokens_est": 0,
                "bridge_total_tokens_est": 0,
                "direct_tokens_saved_est": 0,
                "avg_input_per_task": 0.0,
                "compression_ratio": 0.0,
                "api_equiv_cost_usd": 0.0,
                "triggers": 0,
                "followed": 0,
            },
        )
        row["triggers"] += cnt
    for d, cnt in auto_triggers["followed_by_day"].items():
        if d in by_day_map:
            by_day_map[d]["followed"] += cnt

    for row in by_day_map.values():
        n_tasks = int(row["tasks"])
        b_in = int(row["bridge_input_tokens_est"])
        b_out = int(row["bridge_output_tokens_est"])
        row["avg_input_per_task"] = round(b_in / n_tasks, 1) if n_tasks > 0 else 0.0
        row["compression_ratio"] = round(b_in / max(1, b_out), 2) if b_out > 0 else 0.0
        row["api_equiv_cost_usd"] = round(float(row["api_equiv_cost_usd"]), 4)

    by_day = [by_day_map[k] for k in sorted(by_day_map.keys())]
    official_snapshot = _load_official_agy_snapshot(usage_json_path)

    return {
        "status": "OK",
        "command": "usage",
        "telemetry_dir": str(telemetry_dir),
        "window": {
            "days": 1 if today_only else int(days),
            "today_only": bool(today_only),
            "since_date": since_date,
            "until_date": until_date,
            "since_iso": since_iso,
            "until_iso": until_iso,
            "include_synthetic": bool(include_synthetic),
            "synthetic_events_excluded": synthetic_excluded,
        },
        "invocations": {
            "total_raw_events": len(window_events),
            "completed_tasks": len(tasks),
            "pending_pack_only": pending_pack_only,
            "handoff_count": by_event_type.get("handoff", 0),
            "fast_run_count": fast_run_events,
            "warm_pool_hits": warm_pool_events,
            "telemetry_mismatches": telemetry_mismatches,
            "by_event_type": by_event_type,
        },
        "bridge_tokens": {
            "input_tokens_est": in_tokens,
            "output_tokens_est": out_tokens,
            "total_tokens_est": total_bridge_tokens,
            "web_gemini_tokens_est": web_tokens,
            "local_llm_tokens_est": local_tokens,
            "bridge_output_reingested_est": out_tokens,
            "reingest_saved_tokens_est": reingest_saved_tokens,
            "invalid_or_unclosed_tasks": len(unclosed_groups),
            "invalid_or_unclosed_input_est": invalid_in_tok,
            "invalid_or_unclosed_output_est": invalid_out_tok,
        },
        "pools_and_compression": {
            "local_llm_tokens_est": local_tokens,
            "web_gemini_tokens_est": web_tokens,
            "reingest_saved_tokens_est": reingest_saved_tokens,
            "cascade_hops_total": cascade_hops_total,
            "by_pool": _aggregate_group(tasks, "pool"),
            "by_account": by_account,
            "by_preset": by_preset,
        },
        "agy_savings": {
            "direct_tokens_saved_est": direct_saved,
            "large_file_direct_saved_est": large_file_direct_saved,
            "avg_compression_ratio": avg_ratio,
            "api_equiv_cost_usd": api_equiv_cost_usd,
            "direct_saved_1x_usd": direct_saved_1x_usd,
        },
        "official_agy_snapshot": official_snapshot,
        "latency": latency_stats,
        "auto_triggers": {
            k: v for k, v in auto_triggers.items() if k not in ("triggers_by_day", "followed_by_day")
        },
        "by_scenario": _aggregate_group(tasks, "scenario"),
        "by_channel": _aggregate_group(tasks, "channel"),
        "by_model": _aggregate_group(tasks, "web_model"),
        "by_task_type": _aggregate_group(tasks, "task_type"),
        "by_day": by_day,
    }


def render_usage_terminal(report: Dict[str, Any], *, show_cost: bool = False) -> str:
    """Render a concise, zero-emoji pure-Tokens terminal usage report (ccusage-style)."""
    win = report["window"]
    inv = report["invocations"]
    bt = report["bridge_tokens"]
    sav = report["agy_savings"]
    lat = report["latency"]
    trig = report["auto_triggers"]

    if win.get("since_iso") or win.get("until_iso"):
        scope_label = f"{win.get('since_iso') or '*'} .. {win.get('until_iso') or 'now'}"
    elif win["today_only"]:
        scope_label = f"today ({win['until_date']})"
    elif win["days"] > 0:
        scope_label = f"last {win['days']}d ({win['since_date']}..{win['until_date']})"
    else:
        scope_label = "all-time"
    syn_label = "including synthetic" if win["include_synthetic"] else f"real only ({win['synthetic_events_excluded']} synthetic excluded)"

    lines: List[str] = [
        f"AGY <-> Gemini Bridge Usage ({scope_label} | {syn_label})",
        "=" * 74,
        "1. Invocations & Latency",
        f"   Completed Tasks : {_fmt_int(inv['completed_tasks'])}  (raw events: {_fmt_int(inv['total_raw_events'])}, fast-run: {_fmt_int(inv['fast_run_count'])}, warm hits: {_fmt_int(inv['warm_pool_hits'])}, handoffs: {_fmt_int(inv['handoff_count'])})",
        f"   Latency (s)     : avg={lat['avg_s']}s  p50={lat['p50_s']}s  p95={lat['p95_s']}s  (n={lat['samples']})",
        "",
        "2. Bridge Token Consumption vs. AGY Offload Proxy (Pure Tokens)",
        f"   Bridge Consumed : {_fmt_tokens(bt['total_tokens_est'])} ({_fmt_int(bt['total_tokens_est'])})  [in: {_fmt_tokens(bt['input_tokens_est'])}, out->AGY: {_fmt_tokens(bt['output_tokens_est'])}]",
        f"   Quota Split     : Web Gemini {_fmt_tokens(bt['web_gemini_tokens_est'])} | Local :11435 (0 cloud) {_fmt_tokens(bt['local_llm_tokens_est'])}",
        f"   Direct Offloaded: 1x {_fmt_tokens(sav['direct_tokens_saved_est'])} | large-file 1x {_fmt_tokens(sav.get('large_file_direct_saved_est', 0))} (compression {sav['avg_compression_ratio']}x)",
        f"   Unclosed/Invalid: {bt.get('invalid_or_unclosed_tasks', 0)} tasks  [in: {_fmt_tokens(bt.get('invalid_or_unclosed_input_est', 0))}, out: {_fmt_tokens(bt.get('invalid_or_unclosed_output_est', 0))}] | mismatches: {inv.get('telemetry_mismatches', 0)}",
    ]
    snap = report.get("official_agy_snapshot")
    if isinstance(snap, dict):
        snap_line = (
            f"   AGY Official    : {_fmt_int(snap.get('steps', 0))} steps | "
            f"avg_in={_fmt_tokens(int(snap.get('avg_input_per_step', 0)))}/step | "
            f"cache_hit={float(snap.get('cache_hit_rate_pct', 0.0)):.2f}% | "
            f"mid_zero={_fmt_int(snap.get('mid_zero_steps', 0))} ({float(snap.get('mid_zero_rate_pct', 0.0)):.2f}%)"
        )
        if show_cost:
            snap_line += f" | ApiEquiv ~${float(snap.get('est_cost_usd', 0.0)):.2f} (ref only)"
        lines.append(snap_line)
    if show_cost:
        d1x = sav.get("direct_saved_1x_usd") or {}
        lines.append(
            f"   API-Equiv (Ref) : Matched ~${float(sav.get('api_equiv_cost_usd') or 0.0):.4f} "
            f"| 1x Ref H ~${float(d1x.get('hydrogen') or 0.0):.2f} / C ~${float(d1x.get('carbon') or 0.0):.2f} "
            f"/ N ~${float(d1x.get('neon') or 0.0):.2f} / O ~${float(d1x.get('opus_5_5') or 0.0):.2f} "
            "(API-equiv cost is reference weight only)"
        )
    lines.extend([
        "",
        "3. AGY Auto-Trigger Funnel (Guard Hooks)",
        f"   Guard Checks    : {_fmt_int(trig['total_guard_checks'])}  | Auto-Triggers: {_fmt_int(trig['total_triggers'])} (everyday={trig['everyday_triggers']}, heavy={trig['heavy_triggers']}, read-budget={trig['read_budget_triggers']}, bg-dispatched={trig.get('background_dispatched_triggers', 0)})",
        f"   Auto-Offloads   : followed={trig['triggers_followed']} / {trig['distinct_triggered_episodes']} episodes ({trig['conversion_rate_pct']}%) | started={trig['episodes_started']} collected={trig['episodes_collected']} | overrides={trig['override_local_only_count']}",
    ])

    pc = report.get("pools_and_compression") or {}
    if pc:
        reingest_sav = int(pc.get("reingest_saved_tokens_est") or 0)
        casc_hops = int(pc.get("cascade_hops_total") or 0)
        acct_str = ", ".join(f"{k}:{v}" for k, v in sorted((pc.get("by_account") or {}).items())) or "default"
        preset_str = ", ".join(f"{k}:{v}" for k, v in sorted((pc.get("by_preset") or {}).items())) or "none"
        lines.extend([
            "",
            "3c. Pools & Compression",
            f"   Pools           : Web Gemini {_fmt_tokens(pc.get('web_gemini_tokens_est', 0))} | Local :11435 {_fmt_tokens(pc.get('local_llm_tokens_est', 0))} | Cascade Hops={_fmt_int(casc_hops)}",
            f"   Compression     : Re-ingest Saved {_fmt_tokens(reingest_sav)} | Accounts={acct_str} | Presets={preset_str}",
        ])

    if report.get("by_scenario"):
        lines.extend(["", "3b. By Scenario (Matched Pure-Tokens)", f"   {'Scenario':<30} {'Tasks':>6} {'BridgeIn':>10} {'Out->AGY':>10} {'AvgLat':>8}"])
        for name, row in report["by_scenario"].items():
            lines.append(
                f"   {name:<30} {row['tasks']:>6} {_fmt_tokens(row['bridge_input_tokens_est']):>10} {_fmt_tokens(row['bridge_output_tokens_est']):>10} {row['avg_latency_s']:>7.2f}s"
            )

    cost_hdr = f" {'ApiEquiv$':>10}" if show_cost else ""

    if report["by_channel"]:
        lines.extend([
            "",
            "4. By Channel",
            f"   {'Channel':<20} {'Tasks':>6} {'In':>9} {'Out':>8} {'Total':>9} {'Direct1x':>10} {'Ratio':>7} {'AvgLat':>8}{cost_hdr}",
        ])
        for name, row in report["by_channel"].items():
            cost_col = f" ${float(row.get('api_equiv_cost_usd') or 0.0):>8.4f}" if show_cost else ""
            lines.append(
                f"   {name:<20} {row['tasks']:>6} {_fmt_tokens(row['bridge_input_tokens_est']):>9} "
                f"{_fmt_tokens(row['bridge_output_tokens_est']):>8} {_fmt_tokens(row['bridge_total_tokens_est']):>9} "
                f"{_fmt_tokens(row['direct_tokens_saved_est']):>10} {float(row.get('compression_ratio') or 0.0):>6.2f}x "
                f"{float(row.get('avg_latency_s') or 0.0):>7.2f}s{cost_col}"
            )

    if report["by_model"]:
        lines.extend([
            "",
            "5. By Model",
            f"   {'Model':<20} {'Tasks':>6} {'In':>9} {'Out':>8} {'Total':>9} {'Direct1x':>10} {'Ratio':>7} {'AvgLat':>8}{cost_hdr}",
        ])
        for name, row in report["by_model"].items():
            cost_col = f" ${float(row.get('api_equiv_cost_usd') or 0.0):>8.4f}" if show_cost else ""
            lines.append(
                f"   {name:<20} {row['tasks']:>6} {_fmt_tokens(row['bridge_input_tokens_est']):>9} "
                f"{_fmt_tokens(row['bridge_output_tokens_est']):>8} {_fmt_tokens(row['bridge_total_tokens_est']):>9} "
                f"{_fmt_tokens(row['direct_tokens_saved_est']):>10} {float(row.get('compression_ratio') or 0.0):>6.2f}x "
                f"{float(row.get('avg_latency_s') or 0.0):>7.2f}s{cost_col}"
            )

    if report["by_day"]:
        lines.extend([
            "",
            "6. Daily Trend (Recent)",
            f"   {'Date':<12} {'Tasks':>6} {'In':>9} {'Out':>8} {'Total':>9} {'Direct1x':>10} {'Ratio':>7} {'Triggers':>9} {'Followed':>9}{cost_hdr}",
        ])
        for row in report["by_day"][-14:]:
            cost_col = f" ${float(row.get('api_equiv_cost_usd') or 0.0):>8.4f}" if show_cost else ""
            lines.append(
                f"   {row['date']:<12} {row['tasks']:>6} {_fmt_tokens(row['bridge_input_tokens_est']):>9} "
                f"{_fmt_tokens(row['bridge_output_tokens_est']):>8} {_fmt_tokens(row['bridge_total_tokens_est']):>9} "
                f"{_fmt_tokens(row['direct_tokens_saved_est']):>10} {float(row.get('compression_ratio') or 0.0):>6.2f}x "
                f"{row['triggers']:>9} {row['followed']:>9}{cost_col}"
            )

    if show_cost:
        lines.append("")
        lines.append("Note: ApiEquiv$ is API-equivalent reference weight only (0.0 for local-llm).")

    return "\n".join(lines) + "\n"
