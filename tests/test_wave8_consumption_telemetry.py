#!/usr/bin/env python3
"""Behavior tests for Wave 8 realized consumption attribution & funnel cache v8."""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "plugins" / "agy-gemini-bridge" / "scripts"
for _p in (str(_ROOT), str(_SCRIPTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import analytics  # noqa: E402
import autopilot  # noqa: E402
import bridge  # noqa: E402
import pool_router  # noqa: E402
import agy_guard  # noqa: E402
import mcp_server  # noqa: E402


def _setup_isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Path]:
    home = tmp_path / "home"
    broot = tmp_path / "bridge_work"
    tdir = tmp_path / "telemetry"
    cdir = tmp_path / "guard_cache"
    jdir = cdir / "jobs"
    for d in (home, broot, tdir, cdir, jdir):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AGY_BRIDGE_ROOT", str(broot))
    monkeypatch.setenv("AGY_GEMINI_BRIDGE_ROOT", str(broot))
    monkeypatch.setenv("AGY_BRIDGE_TELEMETRY_DIR", str(tdir))
    monkeypatch.setenv("AGY_BRIDGE_CACHE_DIR", str(cdir))
    monkeypatch.setenv("AGY_GUARD_CACHE_DIR", str(cdir))
    monkeypatch.setenv("AGY_BRIDGE_JOBS_DIR", str(jdir))
    monkeypatch.setenv("AGY_BRIDGE_GUARD_MODE", "hybrid")
    monkeypatch.setenv("AGY_BRIDGE_SYNTHETIC", "0")
    analytics._CACHES.update({k: {} for k in analytics._CACHES})
    return {"home": home, "bridge_root": broot, "telemetry": tdir, "cache": cdir, "jobs": jdir}


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.is_file():
        return []
    out: List[Dict[str, Any]] = []
    for ln in path.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            out.append(json.loads(ln))
    return out


def test_tristate_consumption_merge_signed_savings_and_legacy_classification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_isolated_env(tmp_path, monkeypatch)
    broot, tdir = env["bridge_root"], env["telemetry"]

    # 1. Explicit True > False > None across lifecycle events for the same task_id
    analytics.record_event(
        broot,
        event_type="collect",
        task_id="t_merge_true_over_false",
        channel="web-gemini",
        web_model="4 Neon",
        raw_input_tokens_est=4000,
        condensed_result_tokens_est=500,
        status="ok",
        consumed_by_agy=False,
        agy_session_id="conv-merge-1",
        cache_epoch_id="e2",
        artifact_content_sha256="sha_merge_1",
    )
    analytics.record_event(
        broot,
        event_type="consume",
        task_id="t_merge_true_over_false",
        channel="web-gemini",
        web_model="4 Neon",
        status="ok",
        consumed_by_agy=True,
        agy_session_id="conv-merge-1",
        consumed_ts_utc="2026-12-08T10:05:00Z",
    )

    # Reverse stage order: collect has True, relay has False -> True still wins
    analytics.record_event(
        broot,
        event_type="relay",
        task_id="t_merge_keep_true",
        channel="web-gemini",
        raw_input_tokens_est=2000,
        condensed_result_tokens_est=400,
        status="ok",
        consumed_by_agy=False,
    )
    analytics.record_event(
        broot,
        event_type="collect",
        task_id="t_merge_keep_true",
        channel="web-gemini",
        raw_input_tokens_est=2000,
        condensed_result_tokens_est=400,
        status="ok",
        consumed_by_agy=True,
        agy_session_id="conv-merge-2",
    )

    # 2. Signed negative net savings (B_out > B_in) + explicit False sidecar
    analytics.record_event(
        broot,
        event_type="collect",
        task_id="t_negative_net",
        channel="local-llm",
        raw_input_tokens_est=300,
        condensed_result_tokens_est=900,
        status="ok",
        consumed_by_agy=True,
        agy_session_id="conv-neg",
    )
    analytics.record_event(
        broot,
        event_type="collect",
        task_id="t_explicit_false_sc",
        channel="local-llm",
        raw_input_tokens_est=5000,
        condensed_result_tokens_est=500,
        status="ok",
        caller_kind="swarm_sidecar",
        source="swarm_sidecar_digest",
        consumed_by_agy=False,
    )
    # Unspecified consumed_by_agy (None) should NOT persist key into JSONL
    analytics.record_event(
        broot,
        event_type="collect",
        task_id="t_legacy_main",
        channel="web-gemini",
        raw_input_tokens_est=3000,
        condensed_result_tokens_est=300,
        status="ok",
        session_hash="sess_hash_main",
    )

    # Inject raw legacy rows lacking consumed_by_agy
    ev_path = tdir / "offload_events.jsonl"
    legacy_rows = [
        {
            "schema_version": "1.0.0",
            "ts_utc": "2026-12-08T08:00:00Z",
            "date_local": "2026-12-08",
            "event_type": "collect",
            "task_id": "t_legacy_sidecar_src",
            "channel": "local-llm",
            "raw_input_tokens_est": 6000,
            "condensed_result_tokens_est": 600,
            "direct_tokens_saved_est": 5400,
            "status": "ok",
            "source": "swarm_sidecar_audit",
            "synthetic": False,
        },
        {
            "schema_version": "1.0.0",
            "ts_utc": "2026-12-08T08:05:00Z",
            "date_local": "2026-12-08",
            "event_type": "submit",
            "task_id": "t_legacy_submit_only",
            "channel": "web-gemini",
            "raw_input_tokens_est": 2500,
            "condensed_result_tokens_est": 500,
            "direct_tokens_saved_est": 2000,
            "status": "ok",
            "synthetic": False,
        },
    ]
    with open(ev_path, "a", encoding="utf-8") as fh:
        for row in legacy_rows:
            fh.write(json.dumps(row) + "\n")

    raw_written = _read_jsonl(ev_path)
    neg_ev = [r for r in raw_written if r.get("task_id") == "t_negative_net"][0]
    assert neg_ev["net_tokens_saved_est"] == -600
    assert neg_ev["direct_tokens_saved_est"] == 0
    leg_main_ev = [r for r in raw_written if r.get("task_id") == "t_legacy_main"][0]
    assert "consumed_by_agy" not in leg_main_ev

    summary = analytics._summarize_offload_shared(
        ev_path, days=30, usage_mode=True, include_uncollected=True
    )
    cands = {c["task_id"]: c for c in summary["realized_candidates"]}
    expected_keys = {
        "task_id", "agy_session_id", "session_hash", "root_session_hash",
        "cache_epoch_id", "artifact_content_sha256", "digest_key", "ts_epoch",
        "raw_input_tokens_est", "condensed_result_tokens_est",
        "net_tokens_saved_est", "channel", "caller_kind", "source",
        "consumed_by_agy", "consumption_source",
    }
    for cand in cands.values():
        assert set(cand.keys()) == expected_keys

    m1 = cands["t_merge_true_over_false"]
    assert m1["consumed_by_agy"] is True
    assert m1["consumption_source"] == "explicit"
    assert m1["raw_input_tokens_est"] == 4000
    assert m1["condensed_result_tokens_est"] == 500
    assert m1["net_tokens_saved_est"] == 3500
    assert m1["cache_epoch_id"] == "e2"
    assert m1["artifact_content_sha256"] == "sha_merge_1"
    assert m1["ts_epoch"] == pytest.approx(
        datetime(2026, 12, 8, 10, 5, 0, tzinfo=timezone.utc).timestamp()
    )

    assert cands["t_merge_keep_true"]["consumed_by_agy"] is True
    assert cands["t_merge_keep_true"]["consumption_source"] == "explicit"

    assert cands["t_negative_net"]["consumed_by_agy"] is True
    assert cands["t_negative_net"]["net_tokens_saved_est"] == -600

    assert cands["t_explicit_false_sc"]["consumed_by_agy"] is False
    assert cands["t_explicit_false_sc"]["consumption_source"] == "explicit"

    assert cands["t_legacy_main"]["consumed_by_agy"] is True
    assert cands["t_legacy_main"]["consumption_source"] == "legacy_inferred_main_collect"
    assert cands["t_legacy_main"]["session_hash"] == "sess_hash_main"

    assert cands["t_legacy_sidecar_src"]["consumed_by_agy"] is False
    assert cands["t_legacy_sidecar_src"]["consumption_source"] == "legacy_inferred_sidecar_unconsumed"

    assert cands["t_legacy_submit_only"]["consumed_by_agy"] is False
    assert cands["t_legacy_submit_only"]["consumption_source"] == "legacy_inferred_uncollected"


def test_funnel_cache_v7_to_v8_migration_and_consumed_refs_consistency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_isolated_env(tmp_path, monkeypatch)
    tdir = env["telemetry"]
    today_local = datetime.now().astimezone().strftime("%Y-%m-%d")

    # Pre-seed stale v7 caches (including partial day entry) to verify atomic migration to v8
    (tdir / analytics._FUNNEL_CACHE_FILE).write_text(
        json.dumps({"version": 7, "max_archives": 5, "snapshots": {}, "usage_daily": {"file_stamps": [], "days": {}}}),
        encoding="utf-8",
    )
    (tdir / analytics._FUNNEL_BUCKETS_FILE).write_text(
        json.dumps({"version": 7, "last_dup_eids": 0, "inodes": {}}),
        encoding="utf-8",
    )

    rows = [
        {
            "schema_version": 2, "event_id": "e_gd_nudge",
            "ts": "2026-12-08T09:00:00Z", "ts_utc": "2026-12-08T09:00:00Z",
            "date_local": today_local, "event": "guard_decision", "event_type": "guard_decision",
            "decision_id": "dec_1", "episode_id": 1, "session_hash": "sh_a",
            "workspace_hash": "ws_1", "mode": "hybrid", "policy_version": "v3",
            "candidate": True, "eligible": True, "action": "nudge",
            "reason": "heavy_intent_prompt", "synthetic": False,
        },
        {
            "schema_version": 2, "event_id": "e_gd_ov",
            "ts": "2026-12-08T09:01:00Z", "ts_utc": "2026-12-08T09:01:00Z",
            "date_local": today_local, "event": "guard_decision", "event_type": "guard_decision",
            "decision_id": "dec_ov", "episode_id": 1, "session_hash": "sh_a",
            "workspace_hash": "ws_1", "mode": "hybrid", "policy_version": "v3",
            "candidate": True, "eligible": False, "action": "none",
            "reason": "override_local_only", "synthetic": False,
        },
        {
            "schema_version": 2, "event_id": "e_br_start",
            "ts": "2026-12-08T09:01:10Z", "ts_utc": "2026-12-08T09:01:10Z",
            "date_local": today_local, "event": "bridge_started", "event_type": "bridge_started",
            "last_decision_id": "dec_1", "episode_id": 1, "session_hash": "sh_a",
            "workspace_hash": "ws_1", "mode": "hybrid", "policy_version": "v3", "synthetic": False,
        },
        {
            "schema_version": 2, "event_id": "e_br_run",
            "ts": "2026-12-08T09:01:30Z", "ts_utc": "2026-12-08T09:01:30Z",
            "date_local": today_local, "event": "bridge_run", "event_type": "bridge_run",
            "decision_id": "dec_1", "episode_id": 1, "session_hash": "sh_a",
            "workspace_hash": "ws_1", "mode": "hybrid", "policy_version": "v3",
            "status": "complete", "synthetic": False,
        },
        {
            "schema_version": 2, "event_id": "e_sa_coll",
            "ts": "2026-12-08T09:02:00Z", "ts_utc": "2026-12-08T09:02:00Z",
            "date_local": today_local, "event": "stop_audit", "event_type": "stop_audit",
            "audit_id": "aud_1", "episode_id": 1, "session_hash": "sh_a",
            "agy_session_id": "conv-a", "task_id": "t_stop_1", "job_id": "bg-stop-1",
            "file_sha": "sha_stop_1", "workspace_hash": "ws_1", "mode": "hybrid",
            "policy_version": "v3", "result": "collected", "status": "collected", "synthetic": False,
        },
        {
            "schema_version": 2, "event_id": "e_sw_inl",
            "ts": "2026-12-08T09:03:00Z", "ts_utc": "2026-12-08T09:03:00Z",
            "date_local": today_local, "event": "swarm_digest_inlined", "event_type": "swarm_digest_inlined",
            "episode_id": 2, "session_hash": "sh_a", "agy_session_id": "conv-a",
            "tier": "cached", "cached_count": 1, "tier0_count": 0,
            "digest_keys": ["dk_1"], "file_shas": ["fsha_1"], "task_ids": ["t_dig_1"],
            "workspace_hash": "ws_1", "mode": "hybrid", "policy_version": "v3", "status": "ok", "synthetic": False,
        },
        {
            "schema_version": 2, "event_id": "e_brc",
            "ts": "2026-12-08T09:04:00Z", "ts_utc": "2026-12-08T09:04:00Z",
            "date_local": today_local, "event": "bridge_result_consumed", "event_type": "bridge_result_consumed",
            "episode_id": 2, "session_hash": "sh_a", "agy_session_id": "conv-a",
            "task_id": "t_sc_1", "job_id": "bg-sc-1", "file_sha": "fsha_sc_1",
            "source_kind": "sidecar_audit", "workspace_hash": "ws_1", "mode": "hybrid",
            "policy_version": "v3", "status": "ok", "synthetic": False,
        },
    ]
    (tdir / "guard_funnel.jsonl").write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8"
    )

    cold = analytics.summarize_guard_funnel_auto_triggers(tdir, today_only=True, today_str=today_local)
    analytics._CACHES["uday"].clear()
    warm = analytics.summarize_guard_funnel_auto_triggers(tdir, today_only=True, today_str=today_local)
    raw = analytics.summarize_guard_funnel_auto_triggers(
        tdir,
        since_ts=datetime(2026, 12, 8, 0, 0, 0, tzinfo=timezone.utc).timestamp(),
        until_ts=datetime(2026, 12, 9, 0, 0, 0, tzinfo=timezone.utc).timestamp(),
    )

    assert cold == warm == raw
    meta = json.loads((tdir / analytics._FUNNEL_CACHE_FILE).read_text(encoding="utf-8"))
    assert meta["version"] == 8
    assert analytics._FUNNEL_CACHE_VERSION == 8

    assert warm["override_local_only_count"] == 1
    assert len(warm["trigger_events_ts"]) == 2
    assert {x[2] for x in warm["trigger_events_ts"]} == {"dec_1", "dec_ov"}
    assert len(warm["adoption_events_ts"]) == 4
    assert warm["swarm_adoption"]["swarm_digest_inlined_cached"] == 1

    refs = {r["source_kind"]: r for r in warm["consumed_refs"]}
    assert set(refs.keys()) == {"stop_audit", "swarm_digest_inlined", "sidecar_audit"}
    assert refs["stop_audit"]["task_id"] == "t_stop_1"
    assert refs["stop_audit"]["agy_session_id"] == "conv-a"
    assert refs["swarm_digest_inlined"]["digest_key"] == "dk_1"
    assert refs["swarm_digest_inlined"]["file_sha"] == "fsha_1"
    assert refs["swarm_digest_inlined"]["task_id"] == "t_dig_1"
    assert refs["sidecar_audit"]["job_id"] == "bg-sc-1"
    assert refs["sidecar_audit"]["file_sha"] == "fsha_sc_1"


def test_agy_guard_emits_bridge_result_consumed_and_digest_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_isolated_env(tmp_path, monkeypatch)
    home, broot, tdir, jdir = env["home"], env["bridge_root"], env["telemetry"], env["jobs"]
    proj = tmp_path / "repo"
    proj.mkdir()

    sa_res = broot / "03_ARCHIVE" / "sa_task_1" / "sa_task_1.result.md"
    sa_res.parent.mkdir(parents=True, exist_ok=True)
    sa_res.write_text("# Result: sa_task_1\nStop audit: zero defects.\n", encoding="utf-8")
    cid = "conv-guard-wave8"

    # First prompt creates session state cleanly
    agy_guard.evaluate_hook("agy", "UserPromptSubmit", {"conversationId": cid, "cwd": str(proj), "prompt": "check status"})
    sess_files = sorted((env["cache"] / "sessions").glob("*.json"))
    assert len(sess_files) == 1
    sess_file = sess_files[0]
    st_data = json.loads(sess_file.read_text(encoding="utf-8"))
    st_data["last_stop_audit_diff_hash"] = "diffsha_sa_1"
    st_data["last_stop_audit_at"] = time.time() - 1.0
    st_data["last_stop_audit_cwd"] = os.path.realpath(str(proj))
    sess_file.write_text(json.dumps(st_data), encoding="utf-8")

    # Create a completed sidecar audit meta + result after turn 1
    audits_dir = broot / "00_STATE" / "swarm_sidecar" / "audits"
    audits_dir.mkdir(parents=True, exist_ok=True)
    sc_res = broot / "03_ARCHIVE" / "sc_task_1" / "sc_task_1.result.md"
    sc_res.parent.mkdir(parents=True, exist_ok=True)
    sc_res.write_text("# Result: sc_task_1\nSidecar finding: all invariants hold.\n", encoding="utf-8")
    (audits_dir / "sc_audit_1.meta.json").write_text(
        json.dumps({
            "id": "sc_audit_1",
            "trace_id": "trace_sc_1", "attempt_id": "attempt_sc_1", "file_hash": "path_sc_1",
            "read_range": {"start_line": 15, "end_line": 30},
            "job_id": "bg-sc-aud-1",
            "task_id": "sc_task_1",
            "worktree": str(proj),
            "diff_sha": "diffsha_sc_1",
            "result_path": str(sc_res),
        }),
        encoding="utf-8",
    )

    (jdir / "bg-sa-1.json").write_text(
        json.dumps({
            "job_id": "bg-sa-1",
            "task_id": "sa_task_1",
            "status": "done",
            "task_type": "blind-audit",
            "source": "stop_audit",
            "project": str(proj),
            "created_at_ts": time.time(),
            "result_path": str(sa_res),
            "artifact_content_sha256": "art_sha_sa_1",
        }),
        encoding="utf-8",
    )

    t0 = time.monotonic()
    resp = agy_guard.evaluate_hook(
        "agy",
        "UserPromptSubmit",
        {"conversationId": cid, "cwd": str(proj), "prompt": "continue with next check"},
    )
    elapsed = time.monotonic() - t0
    assert elapsed < 0.25
    assert "Sidecar incremental blind-audit completed" in json.dumps(resp)
    assert "Async blind-audit completed" in json.dumps(resp)

    # Subsequent UserPromptSubmit must NOT re-emit already-claimed hints
    agy_guard.evaluate_hook(
        "agy",
        "UserPromptSubmit",
        {"conversationId": cid, "cwd": str(proj), "prompt": "another turn"},
    )

    # Archive read via successful PostToolUse on 03_ARCHIVE/arch_123/arch_123.result.md
    arch_file = broot / "03_ARCHIVE" / "arch_123" / "arch_123.result.md"
    arch_file.parent.mkdir(parents=True, exist_ok=True)
    arch_file.write_text("# Result: arch_123\nArchived output.\n", encoding="utf-8")
    # Seed a tracked large file to check the subsequent episode reset.
    big_src = proj / "big_mod.py"
    big_src.write_text("\n".join(f"def fn_{i}():\n    return {i}" for i in range(160)) + "\n", encoding="utf-8")
    agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {"conversationId": cid, "cwd": str(proj), "toolCall": {"id": "rd-big-1", "name": "read_file", "args": {"Path": str(big_src)}}},
    )
    allow_resp = agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {"conversationId": cid, "cwd": str(proj), "toolCall": {"id": "rd-arch-1", "name": "read_file", "args": {"Path": str(arch_file)}}},
    )
    assert allow_resp == {"decision": "allow"}

    agy_guard.evaluate_hook(
        "agy", "PostToolUse",
        {"conversationId": cid, "cwd": str(proj), "toolCall": {"id": "rd-arch-1", "name": "read_file", "args": {"Path": str(arch_file)}},
         "toolResponse": {"output": arch_file.read_text()}},
    )
    # M2 swarm_digest_inlined metadata attachment
    big_sha = hashlib.sha256(big_src.read_bytes()).hexdigest()
    dkey = pool_router.compute_digest_key({"big_mod.py": big_sha}, schema_ver="v1")
    dig = pool_router.write_file_digest(
        dkey,
        "Module big_mod.py defines fn_0..fn_159 returning integers.",
        meta={"task_id": "t_dig_m2", "files": ["big_mod.py"], "file_hashes": {"big_mod.py": big_sha}},
        root=broot, workspace_hash=pool_router.digest_workspace_hash(proj),
    )
    sw_resp = agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {
            "conversationId": cid,
            "cwd": str(proj),
            "toolCall": {
                "id": "sw-1",
                "name": "swarm",
                "args": {"action": "add", "name": "worker-a", "brief": "Audit big_mod.py carefully."},
            },
        },
    )
    assert sw_resp.get("decision") == "allow"

    funnel = _read_jsonl(tdir / "guard_funnel.jsonl")
    consumed_evs = [e for e in funnel if e.get("event") == "bridge_result_consumed"]
    by_kind = {e.get("source_kind"): e for e in consumed_evs}
    assert len(consumed_evs) == 3
    assert set(by_kind.keys()) == {"sidecar_audit", "stop_audit", "archive_read"}
    assert by_kind["sidecar_audit"]["task_id"] == "sc_task_1"
    assert by_kind["sidecar_audit"]["trace_id"] == "trace_sc_1"
    assert by_kind["sidecar_audit"]["attempt_id"] == "attempt_sc_1"
    assert by_kind["sidecar_audit"]["file_hash"] == "path_sc_1"
    assert by_kind["sidecar_audit"]["read_range"] == {"start_line": 15, "end_line": 30}
    assert by_kind["sidecar_audit"]["job_id"] == "bg-sc-aud-1"
    assert by_kind["sidecar_audit"]["agy_session_id"] == cid
    assert by_kind["sidecar_audit"]["result_path"] == "03_ARCHIVE/sc_task_1/sc_task_1.result.md"
    assert by_kind["stop_audit"]["job_id"] == "bg-sa-1"
    assert by_kind["stop_audit"]["file_sha"] == "art_sha_sa_1"
    assert by_kind["stop_audit"]["agy_session_id"] == cid
    assert by_kind["archive_read"]["task_id"] == "arch_123"
    assert by_kind["archive_read"]["result_path"] == "03_ARCHIVE/arch_123/arch_123.result.md"
    assert by_kind["archive_read"]["agy_session_id"] == cid

    inlined_evs = [e for e in funnel if e.get("event") == "swarm_digest_inlined"]
    assert len(inlined_evs) == 1
    inl = inlined_evs[0]
    assert inl["digest_keys"] == [dkey]
    assert inl["result_paths"] == [dig.relative_to(broot).as_posix()]
    assert inl["file_shas"] == [big_sha]
    assert inl["task_ids"] == ["t_dig_m2"]
    assert inl["agy_session_id"] == cid


def test_bridge_autopilot_and_mcp_wire_consumption_attribution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_isolated_env(tmp_path, monkeypatch)
    broot, tdir, jdir = env["bridge_root"], env["telemetry"], env["jobs"]
    for sub in ("01_INBOX", "02_OUTBOX", "03_ARCHIVE", "00_STATE"):
        (broot / sub).mkdir(parents=True, exist_ok=True)

    # 1. bridge._collect_task: non-sidecar -> consumed_by_agy=True; sidecar -> consumed_by_agy=False
    (broot / "01_INBOX" / "task_main_1.md").write_text("Prompt content for main collect", encoding="utf-8")
    (broot / "02_OUTBOX" / "task_main_1.result.md").write_text("# Result: task_main_1\nConcise answer.\n", encoding="utf-8")
    bridge._collect_task(
        broot, "", False, "task_main_1",
        agy_session_id="conv-cli-main",
        session_hash="sh_cli",
        caller_kind="coordinator",
        source="cli_collect",
    )

    (broot / "01_INBOX" / "task_sc_1.md").write_text("Prompt content for sidecar", encoding="utf-8")
    (broot / "02_OUTBOX" / "task_sc_1.result.md").write_text("# Result: task_sc_1\nSidecar digest.\n", encoding="utf-8")
    bridge._collect_task(
        broot, "", False, "task_sc_1",
        agy_session_id="conv-cli-sc",
        caller_kind="swarm_sidecar",
        source="swarm_sidecar_audit",
    )

    # 2. autopilot.spawn_background_job + mcp_server bridge_jobs(action="wait") consume emission
    monkeypatch.setenv("AGY_BRIDGE_AGY_SESSION_ID", "conv-mcp-bg")
    (jdir / "bg-mcp-done-1.json").write_text(
        json.dumps({
            "job_id": "bg-mcp-done-1",
            "task_id": "task_bg_wait_1",
            "status": "done",
            "channel": "web-gemini",
            "model": "4 Neon",
            "thinking": "XHigh",
            "task_type": "research",
            "source": "mcp_background",
            "caller_kind": "coordinator",
            "agy_session_id": "conv-mcp-bg",
            "artifact_content_sha256": "art_sha_bg_1",
            "bridge_root": str(broot),
            "result_text": "# Result: task_bg_wait_1\nDone output from background job.",
        }),
        encoding="utf-8",
    )
    txt, is_err = mcp_server._handle_jobs_tool({"action": "wait", "job_id": "bg-mcp-done-1", "timeout_seconds": 2})
    assert not is_err
    assert "task_bg_wait_1" in txt

    evs = {e["task_id"]: e for e in _read_jsonl(tdir / "offload_events.jsonl")}
    assert evs["task_main_1"]["consumed_by_agy"] is True
    assert evs["task_main_1"]["agy_session_id"] == "conv-cli-main"
    assert evs["task_main_1"]["artifact_content_sha256"]
    assert evs["task_main_1"]["consumed_ts_utc"]

    assert evs["task_sc_1"]["consumed_by_agy"] is False

    assert evs["task_bg_wait_1"]["event_type"] == "consume"
    assert evs["task_bg_wait_1"]["consumed_by_agy"] is True
    assert evs["task_bg_wait_1"]["agy_session_id"] == "conv-mcp-bg"
    assert evs["task_bg_wait_1"]["artifact_content_sha256"] == "art_sha_bg_1"


def test_tier0_no_false_adoption_truncation_safety_and_digest_key_propagation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_isolated_env(tmp_path, monkeypatch)
    home, broot, tdir = env["home"], env["bridge_root"], env["telemetry"]
    today_local = datetime.now().astimezone().strftime("%Y-%m-%d")

    # (a) tier0_map (cached_count=0, n_refs=0) and empty-identity stop_audit add 0 ad_ts / consumed_refs
    rows = [
        {
            "schema_version": 2, "event_id": "e_tier0_only",
            "ts": "2026-12-08T10:00:00Z", "ts_utc": "2026-12-08T10:00:00Z",
            "date_local": today_local, "event": "swarm_digest_inlined", "event_type": "swarm_digest_inlined",
            "episode_id": 1, "session_hash": "sh_t0", "agy_session_id": "conv-t0",
            "tier": "tier0_map", "cached_count": 0, "tier0_count": 2,
            "digest_keys": [], "file_shas": [], "task_ids": [],
            "workspace_hash": "ws_t0", "mode": "hybrid", "policy_version": "v3", "status": "ok", "synthetic": False,
        },
        {
            "schema_version": 2, "event_id": "e_sa_empty_id",
            "ts": "2026-12-08T10:01:00Z", "ts_utc": "2026-12-08T10:01:00Z",
            "date_local": today_local, "event": "stop_audit", "event_type": "stop_audit",
            "audit_id": "aud_empty", "episode_id": 1, "session_hash": "sh_t0",
            "workspace_hash": "ws_t0", "mode": "hybrid", "policy_version": "v3",
            "result": "collected", "status": "collected", "synthetic": False,
        },
    ]
    (tdir / "guard_funnel.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    cold = analytics.summarize_guard_funnel_auto_triggers(tdir, today_only=True, today_str=today_local)
    raw = analytics.summarize_guard_funnel_auto_triggers(
        tdir,
        since_ts=datetime(2026, 12, 8, 0, 0, 0, tzinfo=timezone.utc).timestamp(),
        until_ts=datetime(2026, 12, 9, 0, 0, 0, tzinfo=timezone.utc).timestamp(),
    )
    assert cold == raw
    assert cold["adoption_events_ts"] == []
    assert cold["consumed_refs"] == []
    assert cold["swarm_adoption"]["swarm_digest_inlined_tier0_map"] == 2

    # (b) m2_inline_max_chars truncation only records consumed digests that fit in body_lines
    cfg_dir = home / ".config" / "agy-gemini-bridge"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "guard.json").write_text(json.dumps({"m2_inline_max_chars": 800}), encoding="utf-8")

    proj = tmp_path / "proj_trunc"
    proj.mkdir()
    shas: Dict[str, str] = {}
    dkeys: Dict[str, str] = {}
    paths = {}
    for name in ("mod_alpha.py", "mod_beta.py"):
        fp = proj / name
        fp.write_text("\n".join(f"def sym_{name[:5]}_{i}():\n    return {i}" for i in range(150)) + "\n", encoding="utf-8")
        sha = hashlib.sha256(fp.read_bytes()).hexdigest()
        dk = pool_router.compute_digest_key({name: sha}, schema_ver="v1")
        shas[name] = sha
        dkeys[name] = dk
        dig = pool_router.write_file_digest(
            dk,
            f"Summary for {name}: " + ("detail " * 25),
            meta={"task_id": f"tid_{name}", "files": [name], "file_hashes": {name: sha}},
            root=broot, workspace_hash=pool_router.digest_workspace_hash(proj),
        )
        paths[name] = dig.relative_to(broot).as_posix()

    (tdir / "guard_funnel.jsonl").unlink()
    resp = agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {
            "conversationId": "conv-trunc",
            "cwd": str(proj),
            "toolCall": {
                "id": "sw-trunc-1",
                "name": "swarm",
                "args": {"action": "add", "name": "worker-b", "brief": "Inspect mod_alpha.py and mod_beta.py."},
            },
        },
    )
    brief_out = (resp.get("overwrite") or {}).get("brief") or ""
    assert paths["mod_alpha.py"] in brief_out
    assert paths["mod_beta.py"] not in brief_out

    inlined = [e for e in _read_jsonl(tdir / "guard_funnel.jsonl") if e.get("event") == "swarm_digest_inlined"]
    assert len(inlined) == 1
    assert inlined[0]["cached_count"] == 1
    assert inlined[0]["digest_keys"] == [dkeys["mod_alpha.py"]]
    assert inlined[0]["file_shas"] == [shas["mod_alpha.py"]]
    assert inlined[0]["task_ids"] == ["tid_mod_alpha.py"]

    # (c) digest_key propagates via record_event -> realized_candidates & "consume"-only legacy infers True
    analytics.record_event(
        broot,
        event_type="collect",
        task_id="t_with_dk",
        channel="local-llm",
        raw_input_tokens_est=1200,
        condensed_result_tokens_est=200,
        status="ok",
        consumed_by_agy=True,
        agy_session_id="conv-dk",
        digest_key="dk_prop_123",
    )
    ev_path = tdir / "offload_events.jsonl"
    with open(ev_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "schema_version": "1.0.0",
            "ts_utc": "2026-12-08T10:10:00Z",
            "date_local": today_local,
            "event_type": "consume",
            "task_id": "t_legacy_consume_only",
            "channel": "web-gemini",
            "raw_input_tokens_est": 2200,
            "condensed_result_tokens_est": 200,
            "direct_tokens_saved_est": 2000,
            "status": "ok",
            "synthetic": False,
        }) + "\n")
    summary = analytics._summarize_offload_shared(ev_path, days=30, usage_mode=True)
    cands = {c["task_id"]: c for c in summary["realized_candidates"]}
    assert cands["t_with_dk"]["digest_key"] == "dk_prop_123"
    assert cands["t_legacy_consume_only"]["consumed_by_agy"] is True
    assert cands["t_legacy_consume_only"]["consumption_source"] == "legacy_inferred_main_collect"
