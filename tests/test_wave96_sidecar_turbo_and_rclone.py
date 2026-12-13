#!/usr/bin/env python3
"""Behavior tests for Wave 9.6 sidecar Web utilization turbo and non-fatal rclone degradation."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

import autopilot
import bridge
import pool_router
import swarm_sidecar


def _make_git_repo(repo: Path, *, files: Dict[str, str]) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=str(repo), check=True, capture_output=True)
    for rel, content in files.items():
        fp = repo / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)


def _lines_code(ext: str, count: int = 270) -> str:
    if ext in (".cpp", ".hpp", ".ts", ".tsx", ".go", ".rs"):
        return "\n".join(f"int fn_{i}(int x) {{ return x + {i}; }}" for i in range(count)) + "\n"
    return "\n".join(f"def fn_{i}(x):\n    return x + {i}" for i in range(count // 2 + 5)) + "\n"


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


def test_digest_skips_json_baselines_schemas_and_admits_single_read_source_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert swarm_sidecar.HOT_FILE_MIN_READS == 2
    assert swarm_sidecar.HOT_SINGLE_READ_MIN_LINES == 350
    assert swarm_sidecar.HOT_SINGLE_READ_RECENCY_S == 180.0
    assert ".json" not in swarm_sidecar._CODE_EXTS

    b_root = tmp_path / "bridge_work"
    brain_dir = tmp_path / "brain"
    monkeypatch.setenv("AGY_GUARD_SESSIONS_DIR", str(tmp_path / "empty_sessions"))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(brain_dir))

    repo = tmp_path / "turbo_repo"
    big_json = json.dumps({"rows": [f"item_{i}" for i in range(320)]}, indent=1) + "\n"
    _make_git_repo(
        repo,
        files={
            "benchmarks/baselines/foo.json": big_json,
            "schemas/bar.json": big_json,
            "package-lock.json": big_json,
            "pnpm-lock.yaml": "\n".join(f"pkg_{i}: 1.0" for i in range(300)) + "\n",
            "shrinkwrap.yaml": "\n".join(f"pkg_{i}: 1.0" for i in range(300)) + "\n",
            "uv.lock": "\n".join(f"pkg_{i} = '1.0'" for i in range(300)) + "\n",
            "benchmarks/baselines/helper.py": _lines_code(".py", 360),
            "schemas/model.ts": _lines_code(".ts", 360),
            "src/core.py": _lines_code(".py", 360),
            "src/engine.cpp": _lines_code(".cpp", 360),
            "web/app.ts": _lines_code(".ts", 360),
            "src/small_single.py": _lines_code(".py", 270),
            "config/settings.yaml": "\n".join(f"key_{i}: val_{i}" for i in range(360)) + "\n",
        },
    )

    t0 = time.time()
    for rel in (
        "benchmarks/baselines/foo.json",
        "schemas/bar.json",
        "package-lock.json",
        "pnpm-lock.yaml",
        "shrinkwrap.yaml",
        "uv.lock",
        "benchmarks/baselines/helper.py",
        "schemas/model.ts",
        "src/core.py",
        "src/engine.cpp",
        "web/app.ts",
        "src/small_single.py",
        "config/settings.yaml",
    ):
        os.utime(repo / rel, (t0 - 120.0, t0 - 120.0))

    # Direct candidate checks verify non-code/baseline/schema files are rejected and source files pass.
    dhist: Dict[str, Any] = {}
    for skip_rel in (
        "benchmarks/baselines/foo.json",
        "schemas/bar.json",
        "package-lock.json",
        "pnpm-lock.yaml",
        "shrinkwrap.yaml",
        "uv.lock",
        "benchmarks/baselines/helper.py",
        "schemas/model.ts",
    ):
        assert (
            swarm_sidecar._eval_digest_candidate(
                b_root, str(repo / skip_rel), t0, dhist, min_lines=250, debounce_s=60.0
            )
            is None
        )

    for src_rel in ("src/core.py", "src/engine.cpp", "web/app.ts"):
        cand = swarm_sidecar._eval_digest_candidate(
            b_root, str(repo / src_rel), t0, dhist, min_lines=250, debounce_s=60.0
        )
        assert cand is not None
        assert cand[3] == src_rel

    # End-to-end single-read transcript scan: >=350L recent .py/.cpp/.ts are queued on read #1;
    # .json baselines/schemas, <350L 1-read .py, and single-read .yaml are NOT queued.
    tx = brain_dir / "worker-single" / ".system_generated" / "logs" / "transcript.jsonl"
    tx.parent.mkdir(parents=True)
    tool_calls = [
        {"name": "read_file", "args": {"Path": str(repo / rel)}}
        for rel in (
            "benchmarks/baselines/foo.json",
            "schemas/bar.json",
            "package-lock.json",
            "src/core.py",
            "src/engine.cpp",
            "web/app.ts",
            "src/small_single.py",
            "config/settings.yaml",
        )
    ]
    tx.write_text(
        json.dumps({"type": "SYSTEM_MESSAGE", "content": "<swarm_worker>w</swarm_worker>"})
        + "\n"
        + json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": tool_calls})
        + "\n",
        encoding="utf-8",
    )

    spawn_log: List[Dict[str, Any]] = []
    monkeypatch.setenv("AGY_BRIDGE_NO_LAUNCH", "1")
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
        lambda bridge_root=None, max_slots=10, max_heavy_slots=2: {
            "max_slots": max_slots,
            "busy_slots": 0,
            "free_slots": max_slots,
            "legacy_lock_held": False,
            "all_busy": False,
            "heavy_busy_slots": 0,
        },
    )
    monkeypatch.setattr(pool_router, "get_account_pool_status", lambda bridge_root, cfg=None: _healthy_pool(2))
    monkeypatch.setattr(pool_router, "probe_local_llm_cached", lambda **kw: (True, {"healthy": True, "reason": "ok"}))
    monkeypatch.setattr(autopilot, "list_jobs", lambda **kw: [])
    monkeypatch.setattr(autopilot, "get_job", lambda jid, include_result=True: None)
    monkeypatch.setattr(
        autopilot,
        "spawn_background_job",
        lambda **kw: spawn_log.append(dict(kw)) or {"dispatched": True, "job_id": f"bg-{len(spawn_log)}", "status": "running"},
    )

    res = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0)
    assert res["produced"]["p2_digest"] == 3
    st = json.loads((b_root / "00_STATE" / "swarm_sidecar" / "state.json").read_text(encoding="utf-8"))
    queued_rel = {it["rel_path"] for it in st.get("queue", [])} | {c["files"][0] for c in spawn_log}
    assert queued_rel == {"src/core.py", "src/engine.cpp", "web/app.ts"}


def test_governor_dynamic_cap_and_idle_pacing_on_10_slot_pool(tmp_path: Path) -> None:
    b_root = tmp_path / "bridge_work"
    b_root.mkdir(parents=True, exist_ok=True)
    now_ts = 1700000100.0
    state = {"last_p1_at": now_ts - 16.0, "last_p2_at": now_ts - 16.0}

    # 8/10 free slots with 2 sidecar jobs active and 0 P0 -> eff_cap = 4, 15s pacing cleared!
    sc_jobs_2 = [
        {"job_id": f"sc-{i}", "status": "running", "caller_kind": "swarm_sidecar", "mode": "auto"}
        for i in range(2)
    ]
    gov_8_free = swarm_sidecar.evaluate_governor(
        b_root,
        _base_cfg(max_parallel_tabs=10),
        now=now_ts,
        state=state,
        chrome_probe={"reachable": True, "state": "tcp_ok"},
        slot_summary={"max_slots": 10, "busy_slots": 2, "free_slots": 8, "legacy_lock_held": False},
        account_pool=_healthy_pool(2),
        local_health=(True, {"healthy": True, "reason": "ok"}),
        active_jobs_list=sc_jobs_2,
        proxy_audit={"split_brain": False},
    )
    assert gov_8_free["sidecar_cap"] == 4
    assert gov_8_free["web_allowed"] is True
    assert gov_8_free["p1_pace_s"] == 15.0
    assert gov_8_free["p2_pace_s"] == 15.0
    assert gov_8_free["next_p1_in_s"] == 0.0
    assert gov_8_free["next_p2_in_s"] == 0.0

    # 3 active sidecar jobs on 10-slot pool (busy_slots=3, free_slots=7, p0_active=0) MUST yield cap=4 and allow the 4th!
    sc_jobs_3 = [
        {"job_id": f"sc-{i}", "status": "running", "caller_kind": "swarm_sidecar", "mode": "auto"}
        for i in range(3)
    ]
    gov_7_free_3_sc = swarm_sidecar.evaluate_governor(
        b_root,
        _base_cfg(max_parallel_tabs=10),
        now=now_ts,
        state=state,
        chrome_probe={"reachable": True, "state": "tcp_ok"},
        slot_summary={"max_slots": 10, "busy_slots": 3, "free_slots": 7, "legacy_lock_held": False},
        account_pool=_healthy_pool(2),
        local_health=(True, {"healthy": True, "reason": "ok"}),
        active_jobs_list=sc_jobs_3,
        proxy_audit={"split_brain": False},
    )
    assert gov_7_free_3_sc["p0_active"] == 0
    assert gov_7_free_3_sc["sidecar_cap"] == 4
    assert gov_7_free_3_sc["web_allowed"] is True

    # At 4 active sidecar jobs on 10-slot pool, cap=4 blocks the 5th.
    sc_jobs_4 = [
        {"job_id": f"sc-{i}", "status": "running", "caller_kind": "swarm_sidecar", "mode": "auto"}
        for i in range(4)
    ]
    gov_at_cap = swarm_sidecar.evaluate_governor(
        b_root,
        _base_cfg(max_parallel_tabs=10),
        now=now_ts,
        state=state,
        chrome_probe={"reachable": True, "state": "tcp_ok"},
        slot_summary={"max_slots": 10, "busy_slots": 4, "free_slots": 6, "legacy_lock_held": False},
        account_pool=_healthy_pool(2),
        local_health=(True, {"healthy": True, "reason": "ok"}),
        active_jobs_list=sc_jobs_4,
        proxy_audit={"split_brain": False},
    )
    assert gov_at_cap["web_allowed"] is False
    assert "sidecar_concurrency_cap" in gov_at_cap["web_reason"]

    # When free_slots <= 6 (with 2 sidecar active), cap stays <= 2 and blocks a 3rd.
    gov_6_free = swarm_sidecar.evaluate_governor(
        b_root,
        _base_cfg(max_parallel_tabs=10),
        now=now_ts,
        state=state,
        chrome_probe={"reachable": True, "state": "tcp_ok"},
        slot_summary={"max_slots": 10, "busy_slots": 4, "free_slots": 6, "legacy_lock_held": False},
        account_pool=_healthy_pool(2),
        local_health=(True, {"healthy": True, "reason": "ok"}),
        active_jobs_list=sc_jobs_2,
        proxy_audit={"split_brain": False},
    )
    assert gov_6_free["sidecar_cap"] == 2
    assert gov_6_free["web_allowed"] is False
    assert gov_6_free["web_reason"] == "sidecar_concurrency_cap:2>=2"

    # When free_slots <= 5, pacing falls back to 25s (P1) / 30s (P2).
    gov_5_free = swarm_sidecar.evaluate_governor(
        b_root,
        _base_cfg(max_parallel_tabs=10),
        now=now_ts,
        state=state,
        chrome_probe={"reachable": True, "state": "tcp_ok"},
        slot_summary={"max_slots": 10, "busy_slots": 5, "free_slots": 5, "legacy_lock_held": False},
        account_pool=_healthy_pool(2),
        local_health=(True, {"healthy": True, "reason": "ok"}),
        active_jobs_list=[],
        proxy_audit={"split_brain": False},
    )
    assert gov_5_free["sidecar_cap"] == 2
    assert gov_5_free["p1_pace_s"] == 25.0
    assert gov_5_free["p2_pace_s"] == 30.0
    assert gov_5_free["next_p2_in_s"] == pytest.approx(14.0, abs=0.01)

    # When p0_active > 0, cap stays <= 2 and pacing stays conservative (25s / 30s).
    gov_p0_busy = swarm_sidecar.evaluate_governor(
        b_root,
        _base_cfg(max_parallel_tabs=10),
        now=now_ts,
        state=state,
        chrome_probe={"reachable": True, "state": "tcp_ok"},
        slot_summary={"max_slots": 10, "busy_slots": 2, "free_slots": 8, "legacy_lock_held": False},
        account_pool=_healthy_pool(2),
        local_health=(True, {"healthy": True, "reason": "ok"}),
        active_jobs_list=[{"job_id": "p0-1", "status": "running", "caller_kind": "root", "mode": "auto"}],
        proxy_audit={"split_brain": False},
    )
    assert gov_p0_busy["p0_active"] >= 1
    assert gov_p0_busy["sidecar_cap"] <= 2
    assert gov_p0_busy["p1_pace_s"] == 25.0
    assert gov_p0_busy["p2_pace_s"] == 30.0

    # Explicit sidecar_max_concurrency in guard.json overrides the idle dynamic cap.
    gov_cfg_override = swarm_sidecar.evaluate_governor(
        b_root,
        _base_cfg(max_parallel_tabs=10, sidecar_max_concurrency=3),
        now=now_ts,
        state=state,
        chrome_probe={"reachable": True, "state": "tcp_ok"},
        slot_summary={"max_slots": 10, "busy_slots": 2, "free_slots": 8, "legacy_lock_held": False},
        account_pool=_healthy_pool(2),
        local_health=(True, {"healthy": True, "reason": "ok"}),
        active_jobs_list=sc_jobs_2,
        proxy_audit={"split_brain": False},
    )
    assert gov_cfg_override["sidecar_cap"] == 3
    assert gov_cfg_override["web_allowed"] is True


def test_startup_sha_backfill_hook_runs_once_and_fails_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b_root_1 = tmp_path / "bridge_work_1"
    b_root_2 = tmp_path / "bridge_work_2"
    monkeypatch.setenv("AGY_GUARD_SESSIONS_DIR", str(tmp_path / "empty_sessions"))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "empty_brain"))
    monkeypatch.setattr(swarm_sidecar, "_SHA_INDEX_BACKFILLED_ROOTS", set())
    calls: List[Path] = []
    fail_once = {"flag": True}

    def _fake_backfill(root: Path) -> None:
        if fail_once["flag"]:
            fail_once["flag"] = False
            raise RuntimeError("transient error")
        calls.append(Path(root))

    monkeypatch.setattr(pool_router, "backfill_digest_sha_index", _fake_backfill, raising=False)
    monkeypatch.setattr(
        swarm_sidecar,
        "probe_chrome_devtools_fast",
        lambda timeout=0.10, check_cdp_port=True: {"reachable": False, "state": "unreachable"},
    )
    monkeypatch.setattr(pool_router, "probe_local_llm_cached", lambda **kw: (False, {"reason": "down"}))
    monkeypatch.setattr(autopilot, "list_jobs", lambda **kw: [])

    swarm_sidecar.run_once(b_root_1, _base_cfg(max_parallel_tabs=4), dry_run=True, now=1700000200.0)
    assert calls == []

    # Transient failure does not mark root as backfilled; next tick retries and succeeds once per root.
    swarm_sidecar.run_once(b_root_1, _base_cfg(max_parallel_tabs=4), dry_run=False, now=1700000205.0)
    assert calls == []
    swarm_sidecar.run_once(b_root_1, _base_cfg(max_parallel_tabs=4), dry_run=False, now=1700000210.0)
    swarm_sidecar.run_once(b_root_1, _base_cfg(max_parallel_tabs=4), dry_run=False, now=1700000215.0)
    swarm_sidecar.run_once(b_root_2, _base_cfg(max_parallel_tabs=4), dry_run=False, now=1700000220.0)
    swarm_sidecar.run_once(b_root_2, _base_cfg(max_parallel_tabs=4), dry_run=False, now=1700000225.0)
    assert calls == [b_root_1.resolve(), b_root_2.resolve()]


def test_cmd_run_degrades_rclone_quota_error_gracefully_unless_explicit_remote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home_dir = tmp_path / "home"
    rclone_dir = home_dir / ".config" / "rclone"
    rclone_dir.mkdir(parents=True)
    (rclone_dir / "rclone.conf").write_text("[gdrive]\ntype = drive\n", encoding="utf-8")
    b_root = tmp_path / "bridge_work"

    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("AGY_BRIDGE_ROOT", str(b_root))
    monkeypatch.delenv("AGY_GEMINI_BRIDGE_REMOTE", raising=False)
    monkeypatch.delenv("RCLONE_CONFIG", raising=False)
    monkeypatch.setattr(shutil, "which", lambda cmd: "/usr/bin/rclone" if cmd == "rclone" else None)

    def _fake_relay(rcfg: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "bundle": False,
            "result_md": "# Result\nCollected Web Gemini answer ok.\n",
            "cdp_meta": {"warm_hit": True},
            "used_model": "4 Neon",
            "selected_mode": "browser-harness",
            "att_mode": "inline",
            "task_text": rcfg["prompt_text"],
            "transport": "inline",
            "latency_s": 0.42,
            "auto_hop": False,
            "auto_files": [],
            "auto_rej": [],
        }

    def _fake_run(cmd: List[str], **kw: Any) -> subprocess.CompletedProcess:
        if cmd and Path(cmd[0]).name == "rclone":
            if len(cmd) > 1 and cmd[1] == "mkdir":
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(
                cmd,
                1,
                stdout="",
                stderr="Failed to copy: googleapi: Error 403: The user's Drive storage quota has been exceeded., storageQuotaExceeded",
            )
        raise AssertionError(f"Unexpected subprocess command: {cmd}")

    monkeypatch.setattr(bridge, "_run_relay_pipeline", _fake_relay)
    monkeypatch.setattr(subprocess, "run", _fake_run)

    # Without --remote: local archive succeeds and rclone quota failure degrades to exit 0 + sync_warning.
    rc = bridge.main(["run", "Summarize module invariants", "--no-cache"])
    assert rc == 0
    out_ok = json.loads(capsys.readouterr().out)
    assert out_ok["status"] == "OK"
    assert out_ok["synced"] is False
    assert out_ok["sync_queued"] is True
    assert "storageQuotaExceeded" in out_ok["sync_warning"]
    assert out_ok["rclone_sync_status"] == "warn_skipped_local_ok"
    assert "Collected Web Gemini answer ok." in out_ok["result_md"]
    assert Path(out_ok["result_path"]).is_file()
    sync_q_path = b_root / "00_STATE" / "sync_queue.jsonl"
    assert sync_q_path.is_file()
    queued_lines = [ln for ln in sync_q_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(queued_lines) >= 1

    # With explicit --remote: preserve hard BridgeError / exit 1.
    with pytest.raises(bridge.BridgeError, match="storageQuotaExceeded"):
        bridge.cmd_run(
            argparse.Namespace(
                bridge_root=str(b_root),
                remote="gdrive:AGY_GEMINI_BRIDGE",
                no_sync=False,
                prompt="Summarize with explicit remote",
                instructions=None,
                type="research",
                title=None,
                files=None,
                diff=False,
                no_cache=True,
                model="4 Neon",
                thinking="XHigh",
            )
        )

    rc_explicit = bridge.main(["--remote", "gdrive:AGY_GEMINI_BRIDGE", "run", "Explicit remote fail", "--no-cache"])
    assert rc_explicit == 1
    capsys.readouterr()

    # Explicit Drive-only commands (mount / sync-worker) still fail fatally on rclone error.
    with pytest.raises(bridge.BridgeError, match="rclone mount failed"):
        bridge.cmd_mount(argparse.Namespace(remote="gdrive:AGY_GEMINI_BRIDGE", dir=str(tmp_path / "mnt")))

    # cmd_relay and cmd_collect without --remote also degrade rclone errors gracefully once local files exist.
    inbox_id = "20261209_064500_w96relay"
    (b_root / "01_INBOX").mkdir(parents=True, exist_ok=True)
    (b_root / "01_INBOX" / f"{inbox_id}.md").write_text("# Task: Relay Test\nBody\n", encoding="utf-8")
    rc_relay = bridge.main(["relay", "--task-id", inbox_id, "--mode", "auto"])
    assert rc_relay == 0
    relay_out = json.loads(capsys.readouterr().out)
    assert relay_out["synced"] is False
    assert "storageQuotaExceeded" in relay_out["sync_warning"]
    assert relay_out["rclone_sync_status"] == "warn_skipped_local_ok"

    rc_coll = bridge.main(["collect", "--task-id", inbox_id])
    assert rc_coll == 0
    coll_out = json.loads(capsys.readouterr().out)
    assert coll_out["synced"] is False
    assert "storageQuotaExceeded" in coll_out["sync_warning"]
    assert coll_out["rclone_sync_status"] == "warn_skipped_local_ok"
    assert Path(coll_out["result_path"]).is_file()

    # cmd_submit and cmd_pack degrade cleanly without --remote, and hard-fail with --remote.
    sub_src = tmp_path / "sub.md"
    sub_src.write_text("# Result: submit test\nAll good.\n", encoding="utf-8")
    submit_id = "20261209_064501_w96sub"
    rc_sub = bridge.main(["submit", "--task-id", submit_id, "--file", str(sub_src)])
    assert rc_sub == 0
    sub_out = json.loads(capsys.readouterr().out)
    assert sub_out["synced"] is False
    assert "storageQuotaExceeded" in sub_out["sync_warning"]
    assert sub_out["rclone_sync_status"] == "warn_skipped_local_ok"

    with pytest.raises(bridge.BridgeError, match="storageQuotaExceeded"):
        bridge.cmd_submit(
            argparse.Namespace(
                bridge_root=str(b_root),
                remote="gdrive:AGY_GEMINI_BRIDGE",
                no_sync=False,
                task_id=submit_id,
                file=str(sub_src),
                clipboard=False,
                synthetic=False,
            )
        )

    rc_pack = bridge.main(["pack", "--type", "research", "--title", "Pack Test", "--instructions", "Check pack"])
    assert rc_pack == 0
    pack_out = json.loads(capsys.readouterr().out)
    assert pack_out["synced"] is False
    assert "storageQuotaExceeded" in pack_out["sync_warning"]
    assert pack_out["rclone_sync_status"] == "warn_skipped_local_ok"

    # Explicit Drive-only cmd_pull_doc hard-fails even without --remote.
    with pytest.raises(bridge.BridgeError, match="rclone lsjson"):
        bridge.cmd_pull_doc(
            argparse.Namespace(
                bridge_root=str(b_root),
                remote=None,
                no_sync=False,
                task_id=submit_id,
                doc_name=None,
                latest=True,
                search_root=None,
                collect=False,
                allow_unmatched_header=False,
                synthetic=False,
            )
        )
