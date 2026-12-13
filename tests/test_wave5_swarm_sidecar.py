#!/usr/bin/env python3
"""Offline tests for Wave 5 Out-of-Band Swarm Sidecar (Governor, Producers, Harvester, CLI)."""
from __future__ import annotations

import hashlib
import json
import os
import random
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

import autopilot
import pool_router
import swarm_sidecar


def _base_cfg(**overrides: Any) -> Dict[str, Any]:
    cfg: Dict[str, Any] = {
        "mode": "advisory",
        "autopilot": True,
        "sidecar_enabled": True,
        "sidecar_idle_prefetch": True,  # Exercise the opt-in P1.5/P2 scheduler.
        "local_llm_auto": True,
        "local_llm_url": "http://127.0.0.1:11435/v1/chat/completions",
        "local_llm_model": "Qwen3.5-4B-RLVR-v3.2.2-Soup-Q4_K_M",
        "local_llm_health_ttl_s": 180,
        "max_parallel_tabs": 4,
        "max_heavy_tabs": 2,
        "launch_pace_seconds": 3.0,
    }
    cfg.update(overrides)
    return cfg


def _healthy_pool(n: int = 1) -> Dict[str, Any]:
    return {
        "total_accounts": n,
        "healthy_accounts": n,
        "active_leases": 0,
        "active_heavy_leases": 0,
        "accounts": [
            {
                "account_index": i,
                "account_url": f"https://gemini.google.com/u/{i}/app",
                "status": "healthy",
                "consecutive_errors": 0,
                "cooldown_remaining_s": 0.0,
                "auth_quarantine_remaining_s": 0.0,
            }
            for i in range(n)
        ],
    }


def _make_git_repo(repo: Path, *, files: Dict[str, str], commit: bool = True) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=str(repo), check=True, capture_output=True)
    for rel, content in files.items():
        fp = repo / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    if commit:
        subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)


def _patch_clean_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    chrome_ok: bool = True,
    local_ok: bool = True,
    free_slots: int = 4,
    max_slots: int = 4,
    pool: Dict[str, Any] = None,
    jobs_store: Dict[str, Dict[str, Any]] = None,
    spawn_log: List[Dict[str, Any]] = None,
) -> Dict[str, Dict[str, Any]]:
    store = jobs_store if jobs_store is not None else {}
    calls = spawn_log if spawn_log is not None else []
    counter = {"n": 0}

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AGY_BRIDGE_NO_LAUNCH", "1")
    monkeypatch.setenv("AGY_BRIDGE_DISABLE_HEALTH_KEEPWARM", "1")
    monkeypatch.setattr(
        swarm_sidecar,
        "probe_chrome_devtools_fast",
        lambda timeout=0.10, check_cdp_port=True: {"reachable": chrome_ok, "state": "tcp_ok" if chrome_ok else "unreachable"},
    )
    monkeypatch.setattr(
        autopilot,
        "get_browser_slot_summary",
        lambda bridge_root=None, max_slots=max_slots, max_heavy_slots=2: {
            "max_slots": max_slots,
            "busy_slots": max(0, max_slots - free_slots),
            "free_slots": free_slots,
            "legacy_lock_held": False,
            "all_busy": free_slots == 0,
            "heavy_busy_slots": 0,
        },
    )
    monkeypatch.setattr(
        pool_router,
        "get_account_pool_status",
        lambda bridge_root, cfg=None: pool if pool is not None else _healthy_pool(1),
    )
    monkeypatch.setattr(
        pool_router,
        "probe_local_llm_cached",
        lambda **kw: (local_ok, {"healthy": local_ok, "reason": "ok" if local_ok else "unreachable"}),
    )

    def _fake_list_jobs(*, limit: int = 20, status_filter=None, prefix=None):
        out = [dict(v) for v in store.values()]
        if status_filter:
            out = [j for j in out if j.get("status") == status_filter]
        return out[:limit]

    def _fake_get_job(job_id: str, *, include_result: bool = True):
        rec = store.get(job_id)
        return dict(rec) if rec else None

    def _fake_spawn(**kwargs: Any):
        assert "AGY_BRIDGE_COLD" not in os.environ
        counter["n"] += 1
        jid = f"bg-sidecar-{counter['n']}"
        calls.append(dict(kwargs))
        rec = {
            "job_id": jid,
            "status": "running",
            "source": kwargs.get("source"),
            "caller_kind": kwargs.get("caller_kind"),
            "mode": kwargs.get("mode"),
            "model": kwargs.get("model"),
            "thinking": kwargs.get("thinking"),
            "project": kwargs.get("project"),
            "reuse_existing": kwargs.get("reuse_existing"),
            "no_launch": kwargs.get("no_launch"),
        }
        store[jid] = rec
        return {
            "dispatched": True,
            "deduplicated": False,
            "job_id": jid,
            "status": "running",
            "model": kwargs.get("model"),
            "thinking": kwargs.get("thinking"),
            "mode": kwargs.get("mode"),
            "source": kwargs.get("source"),
        }

    monkeypatch.setattr(autopilot, "list_jobs", _fake_list_jobs)
    monkeypatch.setattr(autopilot, "get_job", _fake_get_job)
    monkeypatch.setattr(autopilot, "spawn_background_job", _fake_spawn)
    return store


def test_governor_property_invariants_randomized(tmp_path: Path) -> None:
    rng = random.Random(20261208)
    b_root = tmp_path / "bridge_work"
    b_root.mkdir(parents=True, exist_ok=True)

    for _ in range(250):
        mode = rng.choice(["off", "shadow", "advisory", "hybrid", "enforce"])
        auto_on = rng.choice([True, True, True, False])
        sc_on = rng.choice([True, True, True, False])
        loc_auto = rng.choice([True, False])
        loc_healthy = rng.choice([True, False])
        chrome_ok = rng.choice([True, True, False])
        legacy_held = rng.choice([False, False, False, True])
        max_tabs = rng.randint(1, 8)
        busy_slots = rng.randint(0, max_tabs)
        free_slots = 0 if legacy_held else max(0, max_tabs - busy_slots)

        sc_active = rng.randint(0, 3)
        p0_bg = rng.randint(0, 2)
        active_jobs: List[Dict[str, Any]] = [
            {"job_id": f"sc-{i}", "status": "running", "caller_kind": "swarm_sidecar", "mode": "auto"}
            for i in range(sc_active)
        ] + [
            {"job_id": f"p0-{i}", "status": "queued", "caller_kind": "root", "mode": "auto"}
            for i in range(p0_bg)
        ]

        healthy_accts = rng.choice([0, 1, 2])
        consec_err = rng.choice([0, 0, 1, 2])
        cooldown_s = rng.choice([0.0, 0.0, 60.0])
        auth_q_s = rng.choice([0.0, 0.0, 120.0])
        accts = [
            {
                "account_index": i,
                "status": "healthy" if (i < healthy_accts and cooldown_s == 0 and auth_q_s == 0) else "cooldown",
                "consecutive_errors": consec_err if i == 0 else 0,
                "cooldown_remaining_s": cooldown_s if i == 0 else 0.0,
                "auth_quarantine_remaining_s": auth_q_s if i == 0 else 0.0,
            }
            for i in range(max(1, healthy_accts))
        ]

        now_ts = 1700000000.0
        pace_cfg = rng.choice([1.0, 3.0, 10.0])
        last_p1 = rng.choice([None, now_ts - 2.0, now_ts - 15.0])
        last_p2 = rng.choice([None, now_ts - 5.0, now_ts - 25.0])

        cfg = _base_cfg(
            mode=mode,
            autopilot=auto_on,
            sidecar_enabled=sc_on,
            local_llm_auto=loc_auto,
            max_parallel_tabs=max_tabs,
            launch_pace_seconds=pace_cfg,
        )
        gov = swarm_sidecar.evaluate_governor(
            b_root,
            cfg,
            now=now_ts,
            state={"last_p1_at": last_p1, "last_p2_at": last_p2},
            chrome_probe={"reachable": chrome_ok, "state": "tcp_ok" if chrome_ok else "unreachable"},
            slot_summary={
                "max_slots": max_tabs,
                "busy_slots": busy_slots,
                "free_slots": free_slots,
                "legacy_lock_held": legacy_held,
                "all_busy": legacy_held or free_slots == 0,
                "heavy_busy_slots": 0,
            },
            account_pool={"total_accounts": len(accts), "healthy_accounts": healthy_accts, "accounts": accts},
            local_health=(loc_healthy, {"healthy": loc_healthy, "reason": "ok" if loc_healthy else "down"}),
            active_jobs_list=active_jobs,
            proxy_audit={"split_brain": False},
        )

        global_paused = (mode == "off") or (not auto_on) or (not sc_on)
        if global_paused:
            assert gov["web_allowed"] is False
            assert gov["local_allowed"] is False

        if gov["local_allowed"]:
            assert not global_paused
            assert loc_auto is True
            assert loc_healthy is True

        sidecar_cap = min(2, max(1, max_tabs - 1))
        # INV-W9-4: Single-account error/cooldown/quarantine is isolated while healthy_accounts >= 1.
        all_accts_unhealthy = healthy_accts == 0
        must_pause_web = (
            global_paused
            or (not chrome_ok)
            or legacy_held
            or (free_slots < 2)
            or (sc_active >= sidecar_cap)
            or all_accts_unhealthy
        )
        if must_pause_web:
            assert gov["web_allowed"] is False
        else:
            assert gov["web_allowed"] is True
            # At most 1 dispatch per tick always leaves >= 1 free slot for P0.
            assert gov["free_slots"] - 1 >= 1


def test_governor_local_remains_independent_when_web_paused(tmp_path: Path) -> None:
    b_root = tmp_path / "bridge_work"
    b_root.mkdir(parents=True, exist_ok=True)
    gov = swarm_sidecar.evaluate_governor(
        b_root,
        _base_cfg(),
        now=1700000000.0,
        state={},
        chrome_probe={"reachable": False, "state": "unreachable"},
        slot_summary={"max_slots": 4, "busy_slots": 3, "free_slots": 1, "legacy_lock_held": False},
        account_pool=_healthy_pool(1),
        local_health=(True, {"healthy": True, "reason": "ok"}),
        active_jobs_list=[],
    )
    assert gov["web_allowed"] is False
    assert gov["local_allowed"] is True
    assert gov["local_reason"] == "ok"


def test_p1_preemption_pacing_and_zero_cold_storm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    b_root = tmp_path / "bridge_work"
    sess_dir = tmp_path / "sessions"
    brain_dir = tmp_path / "brain"
    sess_dir.mkdir(parents=True)
    brain_dir.mkdir(parents=True)
    monkeypatch.setenv("AGY_GUARD_SESSIONS_DIR", str(sess_dir))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(brain_dir))

    # Create two repos with >= 60 changed lines so Producer 1 emits two P1 audits.
    for idx in (1, 2):
        repo = tmp_path / f"repo{idx}"
        _make_git_repo(repo, files={"mod.py": "x = 1\n"})
        (repo / "mod.py").write_text("\n".join(f"v_{i} = {i}" for i in range(70)) + "\n", encoding="utf-8")
        (sess_dir / f"s{idx}.json").write_text(json.dumps({"last_git_cwd": str(repo)}), encoding="utf-8")

    # Create a >250L hot file read twice for Producer 3 (P2).
    hot_repo = tmp_path / "hot_repo"
    _make_git_repo(hot_repo, files={"big_module.py": "\n".join(f"def fn_{i}():\n    return {i}" for i in range(140)) + "\n"})
    hot_file = hot_repo / "big_module.py"
    old_ts = time.time() - 120.0
    os.utime(hot_file, (old_ts, old_ts))
    tx = brain_dir / "worker-p1p2" / ".system_generated" / "logs" / "transcript.jsonl"
    tx.parent.mkdir(parents=True)
    tx.write_text(
        json.dumps({"type": "SYSTEM_MESSAGE", "content": "<swarm_worker>worker</swarm_worker>"}) + "\n"
        + json.dumps({
            "type": "PLANNER_RESPONSE",
            "tool_calls": [
                {"name": "read_file", "args": {"Path": json.dumps(str(hot_file))}},
                {"name": "read_file", "args": {"Path": json.dumps(str(hot_file))}},
            ],
        }) + "\n",
        encoding="utf-8",
    )

    spawn_log: List[Dict[str, Any]] = []
    store = _patch_clean_env(monkeypatch, tmp_path, spawn_log=spawn_log)

    t0 = time.time()
    monkeypatch.setenv("AGY_BRIDGE_COLD", "1")
    r1 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0)
    assert "AGY_BRIDGE_COLD" not in os.environ
    assert r1["dispatched"] is not None
    assert r1["dispatched"]["priority"] == "P1"
    assert r1["dispatched"]["kind"] == "audit"
    assert r1["p1_queued"] == 1
    assert r1["p2_queued"] == 1
    assert len(spawn_log) == 1
    assert spawn_log[0]["reuse_existing"] is True
    assert spawn_log[0]["no_launch"] is True
    assert spawn_log[0]["model"] == "4 Hydrogen"
    assert spawn_log[0]["thinking"] == "High"
    assert spawn_log[0]["caller_kind"] == "swarm_sidecar"

    # Tick at t0 + 4.0s: P1 Web pacing (<25s) blocks second P1, AND P1 queued blocks P2.
    r2 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 4.0)
    assert r2["dispatched"] is None
    assert r2["governor"]["next_p1_in_s"] == pytest.approx(21.0, abs=0.05)
    assert "next_p1_local_in_s" in r2["governor"]

    # Mark first P1 job done and tick at t0 + 26.0s (>=25s Web pacing): second P1 dispatches, P2 still waits.
    store[r1["dispatched"]["job_id"]]["status"] = "done"
    store[r1["dispatched"]["job_id"]]["result_text"] = "Audit findings: clean."
    r3 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 26.0)
    assert r3["dispatched"] is not None
    assert r3["dispatched"]["priority"] == "P1"
    assert r3["dispatched"]["kind"] == "audit"
    assert r3["p1_queued"] == 0

    # While second P1 is still running (p1_inflight == 1), P2 must NOT dispatch.
    r4 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 52.0)
    assert r4["dispatched"] is None
    assert r4["skipped_reason"] == "p1_preempts_p2"

    # Once second P1 finishes and p0_active == 0, P2 dispatches.
    store[r3["dispatched"]["job_id"]]["status"] = "done"
    store[r3["dispatched"]["job_id"]]["result_text"] = "Audit 2 clean."
    r5 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 53.0)
    assert r5["dispatched"] is not None
    assert r5["dispatched"]["priority"] == "P2"
    assert r5["dispatched"]["kind"] == "digest"
    assert r5["dispatched"]["source"] == "swarm_sidecar_digest"

    # Add another >250L hot file; verify P2 pacing (>= 30s since last_p2_at = t0 + 53.0).
    hot2 = hot_repo / "big_two.py"
    hot2.write_text("\n".join(f"def other_{i}():\n    return {i}" for i in range(140)) + "\n", encoding="utf-8")
    with tx.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps({
                "type": "PLANNER_RESPONSE",
                "tool_calls": [
                    {"name": "read_file", "args": {"Path": json.dumps(str(hot2))}},
                    {"name": "read_file", "args": {"Path": json.dumps(str(hot2))}},
                ],
            }) + "\n"
        )
    store[r5["dispatched"]["job_id"]]["status"] = "done"
    store[r5["dispatched"]["job_id"]]["result_text"] = "# Digest big_module.py\nSymbols: fn_0..fn_139"

    r6 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 68.0)
    assert r6["dispatched"] is None
    assert r6["skipped_reason"] == "p2_pacing"

    r7 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 84.0)
    assert r7["dispatched"] is not None
    assert r7["dispatched"]["priority"] == "P2"


def test_producer1_diff_ranking_redaction_cooldown_postcommit_and_harvest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    b_root = tmp_path / "bridge_work"
    sess_dir = tmp_path / "sessions"
    sess_dir.mkdir(parents=True)
    monkeypatch.setenv("AGY_GUARD_SESSIONS_DIR", str(sess_dir))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "empty_brain"))

    repo = tmp_path / "app_repo"
    _make_git_repo(
        repo,
        files={
            "README.md": "# Docs\n",
            "tests/test_core.py": "def test_ok():\n    assert True\n",
            "src/core.py": "def run():\n    return 1\n",
            ".env": "API_KEY=old\n",
        },
    )
    (repo / "README.md").write_text("\n".join(f"doc line {i}" for i in range(40)) + "\n", encoding="utf-8")
    (repo / "tests/test_core.py").write_text("\n".join(f"def test_{i}():\n    assert {i} == {i}" for i in range(25)) + "\n", encoding="utf-8")
    (repo / "src/core.py").write_text(
        'SECRET = "sk-test1234567890abcdef123456"\n' + "\n".join(f"val_{i} = {i}" for i in range(65)) + "\n",
        encoding="utf-8",
    )
    (repo / ".env").write_text("API_KEY=supersecretvalue123456\n" * 40, encoding="utf-8")
    (sess_dir / "sess1.json").write_text(json.dumps({"last_git_cwd": str(repo)}), encoding="utf-8")

    spawn_log: List[Dict[str, Any]] = []
    store = _patch_clean_env(monkeypatch, tmp_path, spawn_log=spawn_log)
    t0 = time.time()
    r1 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0)
    assert r1["dispatched"] is not None
    assert r1["dispatched"]["kind"] == "audit"
    call0 = spawn_log[0]
    assert call0["files"][0] == "src/core.py"
    assert ".env" not in call0["files"]
    assert call0["diff"] is True
    assert "sk-test1234567890abcdef123456" not in call0["prompt"]
    assert "[REDACTED_API_KEY]" in call0["prompt"]

    # Same diff or within 300s cooldown must not re-dispatch.
    (repo / "src/core.py").write_text(
        "\n".join(f"changed_{i} = {i}" for i in range(70)) + "\n",
        encoding="utf-8",
    )
    r_cool = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 120.0)
    assert r_cool["dispatched"] is None

    # Harvest completed audit into 00_STATE/swarm_sidecar/audits/*.meta.json.
    jid = r1["dispatched"]["job_id"]
    store[jid]["status"] = "done"
    store[jid]["result_path"] = str(b_root / "03_ARCHIVE" / f"{jid}.md")
    store[jid]["result_text"] = "# Result: Blind-Audit\nFound potential edge case in core.py."
    r_harv = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 305.0)
    assert len(r_harv["harvested"]["audits"]) == 1

    audit_metas = list((b_root / "00_STATE" / "swarm_sidecar" / "audits").glob("*.meta.json"))
    assert len(audit_metas) == 1
    meta = json.loads(audit_metas[0].read_text(encoding="utf-8"))
    for req_k in ("id", "job_id", "worktree", "git_common_dir", "diff_sha", "result_path", "summary", "created_at", "created_at_ts"):
        assert req_k in meta
    assert meta["job_id"] == jid
    assert "Found potential edge case" in meta["summary"]

    # Commit the clean worktree changes and check post-commit HEAD audit after cooldown.
    subprocess.run(["git", "add", "src/core.py"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "checkout", "--", "README.md", "tests/test_core.py", ".env"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "feat: update core"], cwd=str(repo), check=True, capture_output=True)

    r_pc = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 620.0)
    assert r_pc["dispatched"] is not None
    assert r_pc["dispatched"]["kind"] == "audit"
    assert spawn_log[-1]["diff"] is False

    status = swarm_sidecar.get_sidecar_status(b_root)
    assert status["recent_audits_count"] == 1


def test_producer2_transcript_tailer_truncation_step_output_and_coordinator_skip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    b_root = tmp_path / "bridge_work"
    brain_dir = tmp_path / "brain"
    monkeypatch.setenv("AGY_GUARD_SESSIONS_DIR", str(tmp_path / "empty_sessions"))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(brain_dir))

    # Coordinator transcript with "name": "swarm" tool call MUST be skipped.
    coord_tx = brain_dir / "coord-conv" / ".system_generated" / "logs" / "transcript.jsonl"
    coord_tx.parent.mkdir(parents=True)
    coord_tx.write_text(
        json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "swarm", "args": {"action": "status"}}]}) + "\n"
        + json.dumps({"type": "GENERIC", "content": "Command exited with code 1\n" + ("err line\n" * 600)}) + "\n",
        encoding="utf-8",
    )

    # Worker transcript with step_index + truncated_fields pointing to steps/5/output.txt (<=4500 chars, >4096 bytes).
    worker_dir = brain_dir / "worker-conv-001"
    worker_tx = worker_dir / ".system_generated" / "logs" / "transcript.jsonl"
    worker_tx.parent.mkdir(parents=True)
    step5_out = worker_dir / ".system_generated" / "steps" / "5" / "output.txt"
    step5_out.parent.mkdir(parents=True)
    step5_payload = "Traceback (most recent call last):\n" + ("E" * 4150) + "\nAssertionError: boom"
    assert len(step5_payload.encode("utf-8")) > 4096
    assert len(step5_payload) <= 4500
    step5_out.write_text(step5_payload, encoding="utf-8")

    worker_tx.write_text(
        json.dumps({"type": "SYSTEM_MESSAGE", "content": "<swarm_worker>w</swarm_worker>"}) + "\n"
        + json.dumps({
            "type": "GENERIC",
            "step_index": 5,
            "truncated_fields": ["output"],
            "content": "Command exited with code 1\n...truncated...",
        }) + "\n",
        encoding="utf-8",
    )

    spawn_log: List[Dict[str, Any]] = []
    # Even when Chrome is unreachable (web_allowed=False), <=4500 char log routes to local-llm!
    store = _patch_clean_env(monkeypatch, tmp_path, chrome_ok=False, local_ok=True, spawn_log=spawn_log)
    t0 = time.time()
    r1 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0)
    assert r1["dispatched"] is not None
    assert r1["dispatched"]["kind"] == "log"
    assert r1["dispatched"]["mode"] == "local-llm"
    assert r1["dispatched"]["source"] == "swarm_sidecar_log"
    assert "AssertionError: boom" in spawn_log[0]["prompt"]

    # Append non-failing exit 0 command: offset advances without triggering.
    with worker_tx.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "GENERIC", "content": "Command exited with code 0\n" + ("ok\n" * 4000)}) + "\n")
    r2 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 2.0)
    assert r2["dispatched"] is None

    # Truncate transcript file (< previous offset) and write a massive >6000c compacted failure -> resets offset and routes to Web!
    huge_fail = "[FAIL (exit 2)]\n" + "\n".join(
        f"FAILED tests/test_mod_{i}.py::test_case_{i} - AssertionError: mismatch {i} != {i + 1}"
        for i in range(110)
    )
    assert len(huge_fail) > 6500
    worker_tx.write_text(
        json.dumps({"type": "SYSTEM_MESSAGE", "content": "<swarm_worker>w</swarm_worker>"}) + "\n"
        + json.dumps({"type": "GENERIC", "content": huge_fail}) + "\n",
        encoding="utf-8",
    )
    # Re-enable chrome for Web log compression test and complete first job.
    store[r1["dispatched"]["job_id"]]["status"] = "done"
    store[r1["dispatched"]["job_id"]]["result_text"] = "Compressed summary: AssertionError in step 5."
    monkeypatch.setattr(
        swarm_sidecar,
        "probe_chrome_devtools_fast",
        lambda timeout=0.10, check_cdp_port=True: {"reachable": True, "state": "tcp_ok"},
    )
    r3 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 10.0)
    assert len(r3["harvested"]["logs"]) == 1
    assert r3["dispatched"] is not None
    assert r3["dispatched"]["kind"] == "log"
    assert r3["dispatched"]["mode"] == "auto"
    assert r3["dispatched"]["model"] == "4 Hydrogen"
    assert r3["dispatched"]["thinking"] == "High"

    log_metas = list((b_root / "00_STATE" / "swarm_sidecar" / "logs").glob("*.meta.json"))
    assert len(log_metas) == 1
    lmeta = json.loads(log_metas[0].read_text(encoding="utf-8"))
    for req_k in ("id", "job_id", "conv_id", "output_sha", "result_path", "summary", "created_at", "created_at_ts"):
        assert req_k in lmeta


def test_producer3_digest_harvest_compatible_with_guard_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    b_root = tmp_path / "bridge_work"
    brain_dir = tmp_path / "brain"
    monkeypatch.setenv("AGY_GUARD_SESSIONS_DIR", str(tmp_path / "empty_sessions"))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(brain_dir))

    repo = tmp_path / "code_repo"
    big_content = "\n".join(f"def helper_{i}(x):\n    return x + {i}" for i in range(140)) + "\n"
    _make_git_repo(repo, files={"pkg/big.py": big_content})
    big_path = repo / "pkg/big.py"
    old_ts = time.time() - 120.0
    os.utime(big_path, (old_ts, old_ts))
    big_sha = hashlib.sha256(big_path.read_bytes()).hexdigest()

    tx = brain_dir / "worker-digest" / ".system_generated" / "logs" / "transcript.jsonl"
    tx.parent.mkdir(parents=True)
    tx.write_text(
        json.dumps({"type": "SYSTEM_MESSAGE", "content": "<swarm_worker>w</swarm_worker>"}) + "\n"
        + json.dumps({
            "type": "PLANNER_RESPONSE",
            "tool_calls": [
                {"name": "read_file", "args": {"Path": json.dumps(str(big_path))}},
                {"name": "read_file", "args": {"Path": json.dumps(str(big_path))}},
            ],
        }) + "\n",
        encoding="utf-8",
    )

    store = _patch_clean_env(monkeypatch, tmp_path)
    t0 = time.time()
    r1 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0)
    assert r1["dispatched"] is not None
    assert r1["dispatched"]["priority"] == "P2"
    assert r1["dispatched"]["kind"] == "digest"

    jid = r1["dispatched"]["job_id"]
    store[jid]["status"] = "done"
    store[jid]["result_text"] = "# Structural Digest: pkg/big.py\nExports helper_0..helper_139."

    r2 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 25.0)
    assert "pkg/big.py" in r2["harvested"]["digests"]
    assert r2["dispatched"] is None

    # Verify agy_guard._read_cached_digest_summary recognizes the harvested digest.
    guard_scripts = Path(__file__).resolve().parent.parent / "plugins" / "agy-gemini-bridge" / "scripts"
    if str(guard_scripts) not in sys.path:
        sys.path.insert(0, str(guard_scripts))
    import agy_guard  # type: ignore

    dp_rel, summary = agy_guard._read_cached_digest_summary(
        b_root, "pkg/big.py", big_sha, workspace_hash=swarm_sidecar.digest_workspace_hash(repo))
    assert dp_rel is not None
    assert "helper_0" in summary


def test_archive_pruning_caps_at_60(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    b_root = tmp_path / "bridge_work"
    adir = b_root / "00_STATE" / "swarm_sidecar" / "audits"
    adir.mkdir(parents=True)
    for i in range(65):
        p = adir / f"repo_{i:04d}.meta.json"
        p.write_text(json.dumps({"id": f"repo_{i:04d}"}), encoding="utf-8")
        os.utime(p, (1700000000 + i, 1700000000 + i))

    store = _patch_clean_env(monkeypatch, tmp_path)
    monkeypatch.setenv("AGY_GUARD_SESSIONS_DIR", str(tmp_path / "empty_sessions"))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "empty_brain"))
    store["bg-old-1"] = {"job_id": "bg-old-1", "status": "done", "result_text": "Done."}
    st = {
        "version": 1,
        "active_jobs": {
            "bg-old-1": {
                "job_id": "bg-old-1",
                "kind": "audit",
                "source": "swarm_sidecar_audit",
                "worktree": str(tmp_path / "repo"),
                "diff_sha": "abcdef1234567890",
                "dispatched_at": time.time(),
            }
        },
    }
    (b_root / "00_STATE" / "swarm_sidecar" / "state.json").write_text(json.dumps(st), encoding="utf-8")
    swarm_sidecar.run_once(b_root, _base_cfg(), now=time.time())
    assert len(list(adir.glob("*.meta.json"))) == 60


def test_cli_once_dry_run_status_and_start_stop_lifecycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    b_root = tmp_path / "bridge_work"
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AGY_BRIDGE_NO_LAUNCH", "1")
    monkeypatch.setenv("AGY_BRIDGE_DISABLE_HEALTH_KEEPWARM", "1")
    monkeypatch.setenv("AGY_GUARD_SESSIONS_DIR", str(tmp_path / "empty_sessions"))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "empty_brain"))

    rc_dry = swarm_sidecar.cli_main(["once", "--dry-run", "--json", "--bridge-root", str(b_root)])
    assert rc_dry == 0
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["dry_run"] is True
    assert not (b_root / "00_STATE" / "swarm_sidecar" / "state.json").exists()

    rc_st = swarm_sidecar.cli_main(["status", "--json", "--bridge-root", str(b_root)])
    assert rc_st == 0
    st_out = json.loads(capsys.readouterr().out)
    for k in ("running", "pid", "enabled", "state_path", "last_tick_at", "governor", "counts", "recent_audits_count", "recent_logs_count"):
        assert k in st_out
    assert st_out["running"] is False

    # Check get_sidecar_status latency (< 5ms warm).
    t_s0 = time.monotonic()
    _ = swarm_sidecar.get_sidecar_status(b_root)
    assert (time.monotonic() - t_s0) < 0.05

    # Start detached sidecar, verify single-instance, then stop cleanly.
    res_start = swarm_sidecar.sidecar_start(b_root, foreground=False, interval_s=0.2)
    try:
        assert res_start["ok"] is True
        assert res_start["already_running"] is False
        pid1 = res_start["pid"]
        assert isinstance(pid1, int) and pid1 > 0

        res_dup = swarm_sidecar.sidecar_start(b_root, foreground=False, interval_s=0.2)
        assert res_dup["ok"] is True
        assert res_dup["already_running"] is True
        assert res_dup["pid"] == pid1

        st_live = swarm_sidecar.get_sidecar_status(b_root)
        assert st_live["running"] is True
        assert st_live["pid"] == pid1
    finally:
        res_stop = swarm_sidecar.sidecar_stop(b_root, timeout_s=4.0)

    assert res_stop["ok"] is True
    assert res_stop["stopped"] is True
    assert not (b_root / "00_STATE" / "swarm_sidecar" / "sidecar.pid").exists()
    st_after = swarm_sidecar.get_sidecar_status(b_root)
    assert st_after["running"] is False
    assert st_after["pid"] is None

    # Stale PID cleanup on sidecar_stop.
    sdir = b_root / "00_STATE" / "swarm_sidecar"
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "sidecar.pid").write_text(json.dumps({"pid": 9999999, "start_ticks": "1", "started_at": "2026-01-01T00:00:00Z"}), encoding="utf-8")
    res_stale = swarm_sidecar.sidecar_stop(b_root, timeout_s=1.0)
    assert res_stale["ok"] is True
    assert res_stale.get("stale_cleaned") is True
    assert not (sdir / "sidecar.pid").exists()
