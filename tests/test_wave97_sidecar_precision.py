#!/usr/bin/env python3
"""Behavior tests for Wave 9.7 Sidecar digest precision and governor hardening."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

import _bridge_util
import autopilot
import pool_router
import swarm_sidecar


def _make_git_repo(repo: Path, *, files: Dict[str, str], commit_age_s: float = 3600.0) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=str(repo), check=True, capture_output=True)
    for rel, content in files.items():
        fp = repo / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    old_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - commit_age_s))
    env = {**os.environ, "GIT_AUTHOR_DATE": old_iso, "GIT_COMMITTER_DATE": old_iso}
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), env=env, check=True, capture_output=True)


def _lines_py(count: int, prefix: str = "x") -> str:
    return "\n".join(f"{prefix}_{i} = {i}" for i in range(count)) + "\n"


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
        "max_parallel_tabs": 10,
        "max_heavy_tabs": 2,
        "launch_pace_seconds": 3.0,
    }
    cfg.update(overrides)
    return cfg


def _healthy_pool(n: int = 2) -> Dict[str, Any]:
    return {
        "total_accounts": n,
        "healthy_accounts": n,
        "active_leases": 0,
        "active_heavy_leases": 0,
        "accounts": [
            {
                "account_index": i,
                "status": "healthy",
                "consecutive_errors": 0,
                "cooldown_remaining_s": 0.0,
                "auth_quarantine_remaining_s": 0.0,
            }
            for i in range(n)
        ],
    }


def _patch_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    spawn_log: Optional[List[Dict[str, Any]]] = None,
    spawn_result_fn: Optional[Any] = None,
    local_ok: bool = True,
    max_slots: int = 10,
    free_slots: int = 10,
) -> Dict[str, Dict[str, Any]]:
    store: Dict[str, Dict[str, Any]] = {}
    calls = spawn_log if spawn_log is not None else []
    counter = {"n": 0}

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AGY_BRIDGE_NO_LAUNCH", "1")
    monkeypatch.setenv("AGY_BRIDGE_DISABLE_HEALTH_KEEPWARM", "1")
    monkeypatch.setattr(
        swarm_sidecar,
        "probe_chrome_devtools_fast",
        lambda timeout=0.10, check_cdp_port=True: {"reachable": True, "state": "tcp_ok"},
    )
    monkeypatch.setattr(
        swarm_sidecar,
        "audit_chrome_proxy_split_brain",
        lambda *a, **kw: {"split_brain": False, "reason": "ok"},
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
    monkeypatch.setattr(pool_router, "get_account_pool_status", lambda bridge_root, cfg=None: _healthy_pool(2))
    monkeypatch.setattr(
        pool_router,
        "probe_local_llm_cached",
        lambda **kw: (local_ok, {"healthy": local_ok, "reason": "ok" if local_ok else "down"}),
    )
    monkeypatch.setattr(autopilot, "list_jobs", lambda **kw: [dict(v) for v in store.values()])
    monkeypatch.setattr(autopilot, "get_job", lambda jid, include_result=True: dict(store[jid]) if jid in store else None)

    def _fake_spawn(**kwargs: Any) -> Dict[str, Any]:
        calls.append(dict(kwargs))
        if spawn_result_fn is not None:
            return spawn_result_fn(kwargs)
        counter["n"] += 1
        jid = f"bg-w97-{counter['n']}"
        store[jid] = {
            "job_id": jid,
            "status": "running",
            "source": kwargs.get("source"),
            "caller_kind": kwargs.get("caller_kind"),
            "mode": kwargs.get("mode"),
            "files": list(kwargs.get("files") or ()),
        }
        return {
            "dispatched": True,
            "deduplicated": False,
            "job_id": jid,
            "status": "running",
            "mode": kwargs.get("mode"),
            "model": kwargs.get("model"),
            "thinking": kwargs.get("thinking"),
            "source": kwargs.get("source"),
        }

    monkeypatch.setattr(autopilot, "spawn_background_job", _fake_spawn)
    return store


def test_p15_dirty_precision_skips_small_and_committed_and_caps_3_newest_per_repo(
    tmp_path: Path,
) -> None:
    b_root = tmp_path / "bridge_work"
    repo = tmp_path / "dirty_prec_repo"
    _make_git_repo(
        repo,
        files={
            "src/committed_hist.py": _lines_py(320, "hist"),
            "src/tiny_249.py": _lines_py(248, "t249"),
            "src/edge_250.py": _lines_py(249, "e250"),
            "src/d_old_1.py": _lines_py(260, "d1"),
            "src/d_old_2.py": _lines_py(260, "d2"),
            "src/d_mid_3.py": _lines_py(260, "d3"),
            "src/d_new_4.py": _lines_py(260, "d4"),
        },
    )
    # Create a recent commit touching committed_hist.py; working tree stays clean for it.
    with (repo / "src" / "committed_hist.py").open("a", encoding="utf-8") as fh:
        fh.write("hist_extra = 1\n")
    subprocess.run(["git", "add", "src/committed_hist.py"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "hist commit"], cwd=str(repo), check=True, capture_output=True)

    # Make 6 files dirty/untracked: 2 below/at 250L, 4 dirty >250L + 1 untracked >250L.
    for rel in ("src/tiny_249.py", "src/edge_250.py", "src/d_old_1.py", "src/d_old_2.py", "src/d_mid_3.py", "src/d_new_4.py"):
        with (repo / rel).open("a", encoding="utf-8") as fh:
            fh.write("dirty_mark = 1\n")
    (repo / "src" / "untracked_newest.py").write_text(_lines_py(260, "untr"), encoding="utf-8")

    t0 = time.time()
    mtimes = {
        "src/committed_hist.py": t0 - 15.0,
        "src/tiny_249.py": t0 - 11.0,
        "src/edge_250.py": t0 - 11.0,
        "src/d_old_1.py": t0 - 60.0,
        "src/d_old_2.py": t0 - 50.0,
        "src/d_mid_3.py": t0 - 30.0,
        "src/d_new_4.py": t0 - 20.0,
        "src/untracked_newest.py": t0 - 12.0,
    }
    for rel, mt in mtimes.items():
        os.utime(repo / rel, (mt, mt))

    assert swarm_sidecar.DIRTY_FILE_MIN_LINES == 250
    assert swarm_sidecar.DIRTY_FILES_PER_REPO_CAP == 3

    items = swarm_sidecar._produce_dirty_file_digests(
        b_root,
        t0,
        digest_history={},
        worktrees=[os.path.realpath(str(repo))],
    )
    rels = [it["rel_path"] for it in items]
    assert len(rels) == 3
    assert set(rels) == {"src/untracked_newest.py", "src/d_new_4.py", "src/d_mid_3.py"}
    assert "src/committed_hist.py" not in rels
    assert "src/tiny_249.py" not in rels
    assert "src/edge_250.py" not in rels


def test_p2_hot_reads_single_read_precision_and_stale_transcript_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert swarm_sidecar.HOT_FILE_MIN_READS == 2
    assert swarm_sidecar.HOT_SINGLE_READ_MIN_LINES == 350
    assert swarm_sidecar.HOT_SINGLE_READ_RECENCY_S == 180.0

    b_root = tmp_path / "bridge_work"
    brain_dir = tmp_path / "brain"
    sess_dir = tmp_path / "empty_sessions"
    sess_dir.mkdir(parents=True)
    monkeypatch.setenv("AGY_GUARD_SESSIONS_DIR", str(sess_dir))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(brain_dir))

    repo = tmp_path / "hot_prec_repo"
    _make_git_repo(
        repo,
        files={
            "src/big_350.py": _lines_py(350, "b350"),
            "src/med_349.py": _lines_py(349, "m349"),
            "src/cfg_400.yaml": "\n".join(f"k_{i}: {i}" for i in range(400)) + "\n",
            "src/stale_400.py": _lines_py(400, "st400"),
            "src/two_read_260.py": _lines_py(260, "tr260"),
        },
    )
    t0 = time.time()
    for rel in ("src/big_350.py", "src/med_349.py", "src/cfg_400.yaml", "src/stale_400.py", "src/two_read_260.py"):
        os.utime(repo / rel, (t0 - 120.0, t0 - 120.0))

    # Active transcript (recent): 1 read each of big_350.py, med_349.py, cfg_400.yaml; 2 reads of two_read_260.py.
    tx_live = brain_dir / "worker-live" / ".system_generated" / "logs" / "transcript.jsonl"
    tx_live.parent.mkdir(parents=True)
    tx_live.write_text(
        json.dumps({"type": "SYSTEM_MESSAGE", "content": "<swarm_worker>w</swarm_worker>"})
        + "\n"
        + json.dumps({
            "type": "PLANNER_RESPONSE",
            "tool_calls": [
                {"name": "read_file", "args": {"Path": str(repo / "src/big_350.py")}},
                {"name": "read_file", "args": {"Path": str(repo / "src/med_349.py")}},
                {"name": "read_file", "args": {"Path": str(repo / "src/cfg_400.yaml")}},
                {"name": "read_file", "args": {"Path": str(repo / "src/two_read_260.py")}},
                {"name": "read_file", "args": {"Path": str(repo / "src/two_read_260.py")}},
            ],
        })
        + "\n",
        encoding="utf-8",
    )
    os.utime(tx_live, (t0 - 10.0, t0 - 10.0))

    # Stale transcript from 10 minutes ago: 1 read of stale_400.py MUST NOT trigger 1-read admission.
    tx_stale = brain_dir / "worker-stale" / ".system_generated" / "logs" / "transcript.jsonl"
    tx_stale.parent.mkdir(parents=True)
    tx_stale.write_text(
        json.dumps({"type": "SYSTEM_MESSAGE", "content": "<swarm_worker>w</swarm_worker>"})
        + "\n"
        + json.dumps({
            "type": "PLANNER_RESPONSE",
            "tool_calls": [{"name": "read_file", "args": {"Path": str(repo / "src/stale_400.py")}}],
        })
        + "\n",
        encoding="utf-8",
    )
    os.utime(tx_stale, (t0 - 600.0, t0 - 600.0))

    _patch_env(monkeypatch, tmp_path)
    res = swarm_sidecar.run_once(b_root, _base_cfg(), dry_run=True, now=t0)
    assert res["produced"]["p2_digest"] == 2

    st: Dict[str, Any] = {}
    _, hot = swarm_sidecar._scan_transcripts(st, t0, dry_run=True)
    items = swarm_sidecar._produce_hot_digests(b_root, hot, t0, digest_history={}, dry_run=True)
    produced_rels = {it["rel_path"] for it in items}
    assert produced_rels == {"src/big_350.py", "src/two_read_260.py"}


def test_hourly_digest_budget_caps_speculative_digests_without_capping_p1_audits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert swarm_sidecar.MAX_DIGESTS_PER_HOUR == 24
    b_root = tmp_path / "bridge_work"
    sdir = b_root / "00_STATE" / "swarm_sidecar"
    sdir.mkdir(parents=True)
    sess_dir = tmp_path / "sessions"
    sess_dir.mkdir(parents=True)
    monkeypatch.setenv("AGY_GUARD_SESSIONS_DIR", str(sess_dir))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "empty_brain"))

    repo = tmp_path / "budget_repo"
    _make_git_repo(repo, files={"src/big_dirty.py": _lines_py(270, "bd"), "src/audit_mod.py": "x = 1\n"})
    with (repo / "src" / "big_dirty.py").open("a", encoding="utf-8") as fh:
        fh.write("dirty_bd = 1\n")
    t0 = time.time()
    os.utime(repo / "src" / "big_dirty.py", (t0 - 30.0, t0 - 30.0))
    (sess_dir / "s1.json").write_text(json.dumps({"last_git_cwd": str(repo)}), encoding="utf-8")

    # 24 recent digest dispatches within 3600s -> P1.5/P2 digests blocked by hourly budget.
    recent_24 = [t0 - 3500.0 + i * 100.0 for i in range(24)]
    (sdir / "state.json").write_text(
        json.dumps({"version": 1, "digest_dispatches_ts": recent_24}),
        encoding="utf-8",
    )

    spawn_log: List[Dict[str, Any]] = []
    _patch_env(monkeypatch, tmp_path, spawn_log=spawn_log)
    r_capped = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0)
    assert r_capped["dispatched"] is None
    assert r_capped["skipped_reason"] == "digest_hourly_budget_exhausted"
    assert len(spawn_log) == 0

    # Add >=60 changed lines so a P1 blind-audit triggers; P1 audit MUST bypass the digest budget!
    (repo / "src" / "audit_mod.py").write_text(_lines_py(70, "aud"), encoding="utf-8")
    r_p1 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 5.0)
    assert r_p1["dispatched"] is not None
    assert r_p1["dispatched"]["priority"] == "P1"
    assert r_p1["dispatched"]["kind"] == "audit"

    # When 1 timestamp ages past 3600s, 1 digest slot opens and dispatches cleanly.
    st_pre = json.loads((sdir / "state.json").read_text(encoding="utf-8"))
    st_pre["digest_dispatches_ts"] = [t0 - 3605.0, *[t0 - 100.0 + i for i in range(23)]]
    st_pre["active_jobs"] = {}
    st_pre["queue"] = []
    (sdir / "state.json").write_text(json.dumps(st_pre), encoding="utf-8")
    r_open = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 10.0)
    assert r_open["dispatched"] is not None
    assert r_open["dispatched"]["kind"] == "digest"
    st_post = json.loads((sdir / "state.json").read_text(encoding="utf-8"))
    assert len(st_post["digest_dispatches_ts"]) == 24


def test_governor_queued_sidecar_does_not_mask_p0_and_base_cap_uses_max_slots(tmp_path: Path) -> None:
    b_root = tmp_path / "bridge_work"
    b_root.mkdir(parents=True, exist_ok=True)
    now_ts = 1700000100.0

    # 1 queued sidecar job + 1 foreground P0 slot lock (busy_slots=1) -> p0_active MUST be >= 1!
    gov_queued = swarm_sidecar.evaluate_governor(
        b_root,
        _base_cfg(max_parallel_tabs=10),
        now=now_ts,
        state={},
        chrome_probe={"reachable": True, "state": "tcp_ok"},
        slot_summary={"max_slots": 10, "busy_slots": 1, "free_slots": 9, "legacy_lock_held": False},
        account_pool=_healthy_pool(2),
        local_health=(True, {"healthy": True, "reason": "ok"}),
        active_jobs_list=[{"job_id": "sc-q", "status": "queued", "caller_kind": "swarm_sidecar", "mode": "auto"}],
        proxy_audit={"split_brain": False},
    )
    assert gov_queued["p0_active"] == 1
    assert gov_queued["sidecar_cap"] <= 2
    assert gov_queued["p1_pace_s"] == 25.0
    assert gov_queued["p2_pace_s"] == 30.0

    # max_slots == 1 clamps base_cap == 1 even when cfg max_parallel_tabs == 10.
    gov_1_slot = swarm_sidecar.evaluate_governor(
        b_root,
        _base_cfg(max_parallel_tabs=10),
        now=now_ts,
        state={},
        chrome_probe={"reachable": True, "state": "tcp_ok"},
        slot_summary={"effective_max_slots": 1, "max_slots": 1, "busy_slots": 0, "free_slots": 1, "legacy_lock_held": False},
        account_pool=_healthy_pool(2),
        local_health=(True, {"healthy": True, "reason": "ok"}),
        active_jobs_list=[],
        proxy_audit={"split_brain": False},
    )
    assert gov_1_slot["max_slots"] == 1
    assert gov_1_slot["sidecar_cap"] == 1


def test_stale_p1_audit_purged_before_p2_preempt_and_skipped_not_double_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b_root = tmp_path / "bridge_work"
    sdir = b_root / "00_STATE" / "swarm_sidecar"
    sdir.mkdir(parents=True)
    monkeypatch.setenv("AGY_GUARD_SESSIONS_DIR", str(tmp_path / "empty_sessions"))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "empty_brain"))

    repo = tmp_path / "valid_repo"
    _make_git_repo(repo, files={"src/valid.py": _lines_py(260, "v")})
    valid_p = repo / "src" / "valid.py"
    valid_sha = swarm_sidecar.hashlib.sha256(valid_p.read_bytes()).hexdigest()
    dead_wt = tmp_path / "gone_wt"
    t0 = time.time()

    # Stale P1 audit for deleted worktree + valid P2 digest; P1 pacing active (last_p1_at = t0 - 5s).
    # Before fix, stale P1 kept p1_queued=1 and starved P2 for 30 min; after fix, P2 dispatches!
    (sdir / "state.json").write_text(
        json.dumps({
            "version": 1,
            "last_p1_at": t0 - 5.0,
            "queue": [
                {
                    "priority": 1,
                    "kind": "audit",
                    "dedupe_key": f"audit:{dead_wt}:dead1",
                    "worktree": str(dead_wt),
                    "diff_sha": "dead1",
                    "files": ["x.py"],
                    "prompt": "audit",
                    "title": "Sidecar Blind-Audit: gone_wt",
                    "created_at_ts": t0 - 20.0,
                },
                {
                    "priority": 2,
                    "kind": "digest",
                    "dedupe_key": f"digest:src/valid.py:{valid_sha}",
                    "project": str(repo),
                    "rel_path": "src/valid.py",
                    "full_path": str(valid_p),
                    "file_sha256": valid_sha,
                    "root_cid": "worker-1",
                    "files": ["src/valid.py"],
                    "prompt": "digest",
                    "title": "Sidecar Digest: valid.py",
                    "created_at_ts": t0 - 10.0,
                },
            ],
        }),
        encoding="utf-8",
    )

    spawn_log: List[Dict[str, Any]] = []
    _patch_env(monkeypatch, tmp_path, spawn_log=spawn_log)
    res = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0)
    assert res["dispatched"] is not None
    assert res["dispatched"]["kind"] == "digest"
    assert res["p1_queued"] == 0
    assert res["counts"]["skipped"] == 1

    # Dispatch failure when nothing else dispatches MUST increment skipped exactly once (not twice!).
    (sdir / "state.json").write_text(
        json.dumps({
            "version": 1,
            "counts": {"p1_audit": 0, "p1_log": 0, "p1_log_offline": 0, "p2_digest": 0, "skipped": 0},
            "queue": [
                {
                    "priority": 2,
                    "kind": "digest",
                    "dedupe_key": f"digest:src/valid.py:{valid_sha}",
                    "project": str(repo),
                    "rel_path": "src/valid.py",
                    "full_path": str(valid_p),
                    "file_sha256": valid_sha,
                    "root_cid": "worker-1",
                    "files": ["src/valid.py"],
                    "prompt": "digest",
                    "title": "Sidecar Digest: valid.py",
                    "created_at_ts": t0 - 10.0,
                }
            ],
        }),
        encoding="utf-8",
    )
    _patch_env(
        monkeypatch,
        tmp_path,
        spawn_result_fn=lambda _kw: {"dispatched": False, "dropped": False, "reason": "rate_limited"},
    )
    r_fail = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 40.0)
    assert r_fail["dispatched"] is None
    assert r_fail["skipped_reason"] == "rate_limited"
    assert r_fail["counts"]["skipped"] == 1


def test_scan_transcripts_merges_relative_and_absolute_reads_and_avoids_daemon_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b_root = tmp_path / "bridge_work"
    brain_dir = tmp_path / "brain"
    sess_dir = tmp_path / "sessions"
    sess_dir.mkdir(parents=True)
    daemon_cwd = tmp_path / "daemon_cwd"
    daemon_cwd.mkdir(parents=True)
    (daemon_cwd / "local_only.py").write_text(_lines_py(260, "dc"), encoding="utf-8")

    monkeypatch.setenv("AGY_GUARD_SESSIONS_DIR", str(sess_dir))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(brain_dir))
    monkeypatch.chdir(daemon_cwd)

    repo = tmp_path / "rel_repo"
    _make_git_repo(repo, files={"src/rel_abs.py": _lines_py(260, "ra")})
    t0 = time.time()
    os.utime(repo / "src" / "rel_abs.py", (t0 - 120.0, t0 - 120.0))

    conv_id = "conv-rel-merge-01"
    (sess_dir / f"agy_{conv_id[:32]}_abcd_1234.json").write_text(
        json.dumps({"last_git_cwd": str(repo)}),
        encoding="utf-8",
    )
    tx = brain_dir / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    tx.parent.mkdir(parents=True)
    tx.write_text(
        json.dumps({"type": "SYSTEM_MESSAGE", "content": "<swarm_worker>w</swarm_worker>"})
        + "\n"
        + json.dumps({
            "type": "PLANNER_RESPONSE",
            "tool_calls": [
                {"name": "read_file", "args": {"Path": "src/rel_abs.py"}},
                {"name": "read_file", "args": {"Path": str(repo / "src/rel_abs.py")}},
                {"name": "read_file", "args": {"Path": "local_only.py"}},
            ],
        })
        + "\n",
        encoding="utf-8",
    )

    spawn_log: List[Dict[str, Any]] = []
    _patch_env(monkeypatch, tmp_path, spawn_log=spawn_log)
    res = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0)
    assert res["dispatched"] is not None
    assert res["dispatched"]["kind"] == "digest"
    assert spawn_log[0]["files"] == ["src/rel_abs.py"]

    st = json.loads((b_root / "00_STATE" / "swarm_sidecar" / "state.json").read_text(encoding="utf-8"))
    canon_key = os.path.normpath(str(repo / "src" / "rel_abs.py"))
    assert st["hot_reads"][canon_key]["count"] == 2
    assert "local_only.py" not in st["hot_reads"]
    assert str(daemon_cwd / "local_only.py") not in st["hot_reads"]


def test_load_sidecar_config_preserves_overlay_and_sha_backfill_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home_dir = tmp_path / "home"
    cfg_dir = home_dir / ".config" / "agy-gemini-bridge"
    cfg_dir.mkdir(parents=True)
    gp = cfg_dir / "guard.json"
    gp.write_text(json.dumps({"max_parallel_tabs": 10, "sidecar_max_concurrency": 3}), encoding="utf-8")
    monkeypatch.setenv("HOME", str(home_dir))

    pre_norm = _bridge_util.load_guard_config_normalized(gp, env=os.environ)
    assert "sidecar_max_concurrency" not in pre_norm

    b_root = tmp_path / "bridge_work"
    b_root.mkdir(parents=True)
    gov_overlay = swarm_sidecar.evaluate_governor(
        b_root,
        pre_norm,
        now=1700000100.0,
        state={},
        chrome_probe={"reachable": True, "state": "tcp_ok"},
        slot_summary={"max_slots": 10, "busy_slots": 0, "free_slots": 10, "legacy_lock_held": False},
        account_pool=_healthy_pool(2),
        local_health=(True, {"healthy": True, "reason": "ok"}),
        active_jobs_list=[],
        proxy_audit={"split_brain": False},
    )
    assert gov_overlay["sidecar_cap"] == 3

    gov_explicit = swarm_sidecar.evaluate_governor(
        b_root,
        _base_cfg(max_parallel_tabs=10, sidecar_max_concurrency=2),
        now=1700000100.0,
        state={},
        chrome_probe={"reachable": True, "state": "tcp_ok"},
        slot_summary={"max_slots": 10, "busy_slots": 0, "free_slots": 10, "legacy_lock_held": False},
        account_pool=_healthy_pool(2),
        local_health=(True, {"healthy": True, "reason": "ok"}),
        active_jobs_list=[],
        proxy_audit={"split_brain": False},
    )
    assert gov_explicit["sidecar_cap"] == 2

    # Concurrent _maybe_backfill_digest_sha_index executes once per root under lock.
    assert hasattr(swarm_sidecar._SHA_INDEX_BACKFILLED_LOCK, "acquire")
    monkeypatch.setattr(swarm_sidecar, "_SHA_INDEX_BACKFILLED_ROOTS", set())
    calls: List[Path] = []
    call_lock = threading.Lock()

    def _slow_backfill(root: Path) -> None:
        time.sleep(0.02)
        with call_lock:
            calls.append(Path(root))

    monkeypatch.setattr(pool_router, "backfill_digest_sha_index", _slow_backfill, raising=False)
    threads = [
        threading.Thread(target=swarm_sidecar._maybe_backfill_digest_sha_index, args=(b_root,))
        for _ in range(6)
    ]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=5.0)
    assert len(calls) == 1
