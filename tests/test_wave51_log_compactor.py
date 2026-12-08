#!/usr/bin/env python3
"""Offline tests for Wave 5.1 log_compactor and Swarm Sidecar production fixes."""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

import autopilot
import log_compactor
import pool_router
import swarm_sidecar


def _base_cfg(**overrides: Any) -> Dict[str, Any]:
    cfg: Dict[str, Any] = {
        "mode": "advisory",
        "autopilot": True,
        "sidecar_enabled": True,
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


def _patch_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    chrome_ok: bool = True,
    local_ok: bool = True,
    spawn_log: List[Dict[str, Any]] = None,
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
        lambda timeout=0.10, check_cdp_port=True: {"reachable": chrome_ok, "state": "tcp_ok" if chrome_ok else "unreachable"},
    )
    monkeypatch.setattr(
        autopilot,
        "get_browser_slot_summary",
        lambda bridge_root=None, max_slots=4, max_heavy_slots=2: {
            "max_slots": max_slots,
            "busy_slots": 0,
            "free_slots": max_slots,
            "legacy_lock_held": False,
            "all_busy": False,
            "heavy_busy_slots": 0,
        },
    )
    monkeypatch.setattr(pool_router, "get_account_pool_status", lambda bridge_root, cfg=None: _healthy_pool(1))
    monkeypatch.setattr(
        pool_router,
        "probe_local_llm_cached",
        lambda **kw: (local_ok, {"healthy": local_ok, "reason": "ok" if local_ok else "unreachable"}),
    )
    monkeypatch.setattr(autopilot, "list_jobs", lambda *, limit=20, status_filter=None, prefix=None: [dict(v) for v in store.values()][:limit])
    monkeypatch.setattr(autopilot, "get_job", lambda jid, *, include_result=True: dict(store[jid]) if jid in store else None)

    def _fake_spawn(**kwargs: Any) -> Dict[str, Any]:
        counter["n"] += 1
        jid = f"bg-w51-{counter['n']}"
        calls.append(dict(kwargs))
        store[jid] = {
            "job_id": jid,
            "status": "running",
            "source": kwargs.get("source"),
            "caller_kind": kwargs.get("caller_kind"),
            "mode": kwargs.get("mode"),
            "model": kwargs.get("model"),
        }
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

    monkeypatch.setattr(autopilot, "spawn_background_job", _fake_spawn)
    return store


def _make_git_repo(repo: Path, files: Dict[str, str]) -> None:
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


def test_strip_ansi_and_pure_sleep_command() -> None:
    raw = "\x1b[31mError\x1b[0m\r\n10%\r50%\r100% done\x1b]0;title\x07\r"
    cleaned = log_compactor.strip_ansi(raw)
    assert "\x1b" not in cleaned
    assert "\r" not in cleaned
    assert cleaned == "Error\n100% done"

    assert log_compactor.is_pure_sleep_command("sleep 5") is True
    assert log_compactor.is_pure_sleep_command("Start-Sleep -Seconds 2") is True
    assert log_compactor.is_pure_sleep_command("timeout /t 10 /nobreak > nul") is True
    assert log_compactor.is_pure_sleep_command("ping -c 1 127.0.0.1 >/dev/null") is True
    assert log_compactor.is_pure_sleep_command('python3 -c "import time; time.sleep(1.5)"') is True

    assert log_compactor.is_pure_sleep_command("") is False
    assert log_compactor.is_pure_sleep_command("sleep 1 && pytest -q") is False
    assert log_compactor.is_pure_sleep_command("pytest -q && sleep 1") is False
    assert log_compactor.is_pure_sleep_command("sleep 1; echo hi") is False


def test_compact_command_output_all_seven_frameworks() -> None:
    empty = log_compactor.compact_command_output("", "")
    assert empty["compacted"] is False
    assert empty["summary"] == ""
    assert empty["framework"] == "generic"

    pytest_out = (
        "=== test session starts ===\n"
        + "\n".join(f"collecting ... item_{i}" for i in range(40))
        + "\n/usr/lib/python3/site-packages/pkg/helper.py:12: in call\n"
        + "/usr/lib/python3/_pytest/runner.py:45: in run\n"
        + "src/app.py:42: AssertionError\n"
        + "E   assert 1 == 2\n"
        + "=== short test summary info ===\n"
        + "FAILED tests/test_app.py::test_val - AssertionError: assert 1 == 2\n"
        + "=== 1 failed, 39 passed in 1.20s ===\n"
    )
    res_py = log_compactor.compact_command_output(pytest_out, exit_code=1)
    assert res_py["framework"] == "pytest"
    assert res_py["compacted"] is True
    assert res_py["saved_pct"] > 50.0
    assert "collecting ..." not in res_py["summary"]
    assert "site-packages" not in res_py["summary"]
    assert "_pytest" not in res_py["summary"]
    assert "FAILED tests/test_app.py::test_val" in res_py["summary"]
    assert "src/app.py:42" in res_py["summary"]

    unittest_out = (
        "....F\n"
        '  File "/usr/lib/python3.8/unittest/case.py", line 60, in run\n'
        '  File "src/calc.py", line 18, in test_add\n'
        "AssertionError: 3 != 4\n"
        "Ran 12 tests in 0.14s\n"
        "FAILED (failures=1)\n"
    )
    res_ut = log_compactor.compact_command_output(unittest_out, exit_code=1)
    assert res_ut["framework"] == "unittest"
    assert "unittest/case.py" not in res_ut["summary"]
    assert 'File "src/calc.py"' in res_ut["summary"]
    assert "AssertionError: 3 != 4" in res_ut["summary"]

    go_out = (
        "=== RUN   TestAlpha\n"
        "--- PASS: TestAlpha (0.00s)\n"
        "=== RUN   TestBeta\n"
        "    beta_test.go:27: expected 200 got 500\n"
        "--- FAIL: TestBeta (0.01s)\n"
        "FAIL\texample.com/pkg\t0.02s\n"
    )
    res_go = log_compactor.compact_command_output(go_out, exit_code=1)
    assert res_go["framework"] == "go_test"
    assert "--- FAIL: TestBeta" in res_go["summary"]
    assert "beta_test.go:27:" in res_go["summary"]
    assert "TestAlpha" not in res_go["summary"]

    cargo_out = (
        "\n".join(f"   Compiling crate_{i} v0.1.0" for i in range(25))
        + "\nerror[E0308]: mismatched types\n"
        + " --> src/main.rs:14:9\n"
        + "14 |     let x: u32 = \"bad\";\n"
        + "error: could not compile `app`\n"
    )
    res_cargo = log_compactor.compact_command_output(cargo_out, exit_code=1)
    assert res_cargo["framework"] == "cargo"
    assert "Compiling crate_0" not in res_cargo["summary"]
    assert "error[E0308]: mismatched types" in res_cargo["summary"]
    assert "src/main.rs:14:9" in res_cargo["summary"]

    tsc_out = (
        "> build\n"
        "npm warn deprecated pkg@1.0.0\n"
        "src/index.ts(19,5): error TS2322: Type 'string' is not assignable to type 'number'.\n"
    )
    res_tsc = log_compactor.compact_command_output(tsc_out, exit_code=1)
    assert res_tsc["framework"] == "tsc"
    assert "npm warn" not in res_tsc["summary"]
    assert "error TS2322" in res_tsc["summary"]

    npm_out = (
        "> vitest run\n"
        "npm warn config global\n"
        "PASS tests/ok.test.ts\n"
        "FAIL tests/bad.test.ts\n"
        "AssertionError: expected 1 to equal 2\n"
        "src/bad.ts:11:3\n"
    )
    res_npm = log_compactor.compact_command_output(npm_out, exit_code=1)
    assert res_npm["framework"] == "npm"
    assert "npm warn" not in res_npm["summary"]
    assert "FAIL tests/bad.test.ts" in res_npm["summary"]

    generic_out = (
        "\n".join(f"noise line {i}" for i in range(60))
        + "\nFATAL: connection refused on port 5432\n"
        + "Command exited with code 1\n"
    )
    res_gen = log_compactor.compact_command_output(generic_out, exit_code=1, max_chars=500)
    assert res_gen["framework"] == "generic"
    assert "FATAL: connection refused" in res_gen["summary"]
    assert len(res_gen["summary"]) <= 500

    single_huge = "HEAD_START " + ("x" * 6000) + " TAIL_END"
    res_single = log_compactor.compact_command_output(single_huge, exit_code=1, max_chars=4000)
    assert res_single["compacted"] is True
    assert res_single["compacted_chars"] <= 4000
    assert "HEAD_START" in res_single["summary"]
    assert "TAIL_END" in res_single["summary"]
    assert "[compacted]" in res_single["summary"]


def test_p1_log_three_tier_routing_and_per_conv_web_cooldown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    b_root = tmp_path / "bridge_work"
    brain_dir = tmp_path / "brain"
    monkeypatch.setenv("AGY_GUARD_SESSIONS_DIR", str(tmp_path / "empty_sessions"))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(brain_dir))

    # Tier 0: >4KiB raw pytest log that compacts to <=1500 chars -> 0 LLM calls, archived offline!
    tx0 = brain_dir / "conv-tier0" / ".system_generated" / "logs" / "transcript.jsonl"
    tx0.parent.mkdir(parents=True)
    verbose_pytest = (
        "Command exited with code 1\n"
        "=== test session starts ===\n"
        + "\n".join(f"collecting ... test_item_{i}" for i in range(180))
        + "\n=== short test summary info ===\n"
        + "FAILED tests/test_auth.py::test_token - AssertionError: bad token\n"
        + "=== 1 failed, 179 passed in 2.1s ===\n"
    )
    assert len(verbose_pytest.encode("utf-8")) > 4096
    tx0.write_text(
        json.dumps({"type": "SYSTEM_MESSAGE", "content": "<swarm_worker>w0</swarm_worker>"}) + "\n"
        + json.dumps({"type": "GENERIC", "content": verbose_pytest}) + "\n",
        encoding="utf-8",
    )

    spawn_log: List[Dict[str, Any]] = []
    store = _patch_env(monkeypatch, tmp_path, chrome_ok=True, local_ok=True, spawn_log=spawn_log)
    t0 = time.time()

    r0 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0)
    assert r0["dispatched"] is None
    assert len(spawn_log) == 0
    assert r0["counts"]["p1_log_offline"] == 1
    assert r0["counts"]["p1_log"] == 0
    meta_files = list((b_root / "00_STATE" / "swarm_sidecar" / "logs").glob("*.meta.json"))
    assert len(meta_files) == 1
    m0 = json.loads(meta_files[0].read_text(encoding="utf-8"))
    assert m0["job_id"] == "offline-compact"
    assert m0["compacted_offline"] is True
    assert m0["framework"] == "pytest"
    assert Path(m0["result_path"]).is_file()

    # Tier 1: 1500 < compacted <= 6000 -> if local is DOWN, archive offline (do NOT escalate to Web!).
    tx1 = brain_dir / "conv-tier1" / ".system_generated" / "logs" / "transcript.jsonl"
    tx1.parent.mkdir(parents=True)
    med_fail = "Command exited with code 1\n" + "\n".join(
        f"FAILED tests/test_med_{i}.py::test_m_{i} - AssertionError: val {i}" for i in range(65)
    )
    assert len(med_fail.encode("utf-8")) > 4096
    assert 1500 < log_compactor.compact_command_output(med_fail, exit_code=1)["compacted_chars"] <= 6000
    tx1.write_text(
        json.dumps({"type": "SYSTEM_MESSAGE", "content": "<swarm_worker>w1</swarm_worker>"}) + "\n"
        + json.dumps({"type": "GENERIC", "content": med_fail}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(pool_router, "probe_local_llm_cached", lambda **kw: (False, {"healthy": False, "reason": "down"}))
    r1 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 5.0)
    assert r1["dispatched"] is None
    assert len(spawn_log) == 0
    assert r1["counts"]["p1_log_offline"] == 2

    # Tier 1 when local is UP: routes strictly to local-llm and obeys 5s local pacing.
    monkeypatch.setattr(pool_router, "probe_local_llm_cached", lambda **kw: (True, {"healthy": True, "reason": "ok"}))
    med_fail_2 = "Command exited with code 1\n" + "\n".join(
        f"FAILED tests/test_loc_{i}.py::test_l_{i} - AssertionError: val {i}" for i in range(66)
    )
    assert len(med_fail_2.encode("utf-8")) > 4096
    with tx1.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "GENERIC", "content": med_fail_2}) + "\n")
    r2 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 10.0)
    assert r2["dispatched"] is not None
    assert r2["dispatched"]["mode"] == "local-llm"
    store[r2["dispatched"]["job_id"]]["status"] = "done"

    med_fail_3 = "Command exited with code 1\n" + "\n".join(
        f"FAILED tests/test_loc2_{i}.py::test_l2_{i} - AssertionError: val {i}" for i in range(67)
    )
    assert len(med_fail_3.encode("utf-8")) > 4096
    with tx1.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "GENERIC", "content": med_fail_3}) + "\n")
    r2_paced = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 12.0)
    assert r2_paced["dispatched"] is None
    assert r2_paced["governor"]["next_p1_local_in_s"] == pytest.approx(3.0, abs=0.05)

    r2_ok = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 15.5)
    assert r2_ok["dispatched"] is not None
    assert r2_ok["dispatched"]["mode"] == "local-llm"
    store[r2_ok["dispatched"]["job_id"]]["status"] = "done"

    # Tier 2: >6000 compacted chars -> Web allowed once per 180s per conversation.
    tx2 = brain_dir / "conv-tier2" / ".system_generated" / "logs" / "transcript.jsonl"
    tx2.parent.mkdir(parents=True)
    massive_1 = "Command exited with code 1\n" + "\n".join(
        f"FAILED tests/test_big_a_{i}.py::test_case_{i} - AssertionError: got {i} expected {i + 1}"
        for i in range(110)
    )
    tx2.write_text(
        json.dumps({"type": "SYSTEM_MESSAGE", "content": "<swarm_worker>w2</swarm_worker>"}) + "\n"
        + json.dumps({"type": "GENERIC", "content": massive_1}) + "\n",
        encoding="utf-8",
    )
    r3 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 20.0)
    assert r3["dispatched"] is not None
    assert r3["dispatched"]["mode"] == "auto"
    assert r3["dispatched"]["model"] == "4 Hydrogen"
    store[r3["dispatched"]["job_id"]]["status"] = "done"

    # Second massive failure in SAME conv within 180s -> throttled & archived offline (no Web call!).
    massive_2 = "Command exited with code 1\n" + "\n".join(
        f"FAILED tests/test_big_b_{i}.py::test_case_{i} - AssertionError: got {i} expected {i + 2}"
        for i in range(110)
    )
    with tx2.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "GENERIC", "content": massive_2}) + "\n")
    r4 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 80.0)
    assert r4["dispatched"] is None
    assert r4["counts"]["p1_log_offline"] == 3

    # After 180s cooldown elapses, same conv can dispatch to Web again.
    massive_3 = "Command exited with code 1\n" + "\n".join(
        f"FAILED tests/test_big_c_{i}.py::test_case_{i} - AssertionError: got {i} expected {i + 3}"
        for i in range(110)
    )
    with tx2.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "GENERIC", "content": massive_3}) + "\n")
    r5 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 205.0)
    assert r5["dispatched"] is not None
    assert r5["dispatched"]["mode"] == "auto"


def test_p1_audit_caps_inline_diff_and_stages_large_diffs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    b_root = tmp_path / "bridge_work"
    sess_dir = tmp_path / "sessions"
    sess_dir.mkdir(parents=True)
    monkeypatch.setenv("AGY_GUARD_SESSIONS_DIR", str(sess_dir))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "empty_brain"))

    repo = tmp_path / "big_diff_repo"
    _make_git_repo(repo, {"src/big.py": "x = 0\n"})
    # Create a >40KiB diff.
    lines = [f"var_{i} = 'payload_chunk_0123456789abcdef_{i:04d}'" for i in range(900)]
    (repo / "src/big.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (sess_dir / "s1.json").write_text(json.dumps({"last_git_cwd": str(repo)}), encoding="utf-8")

    spawn_log: List[Dict[str, Any]] = []
    _patch_env(monkeypatch, tmp_path, spawn_log=spawn_log)
    res = swarm_sidecar.run_once(b_root, _base_cfg(), now=time.time())
    assert res["dispatched"] is not None
    assert res["dispatched"]["kind"] == "audit"
    assert len(spawn_log) == 1
    call = spawn_log[0]
    assert len(call["prompt"]) <= 12500
    assert call["diff"] is True
    assert "staged_diffs/" in call["prompt"]

    staged_files = list((b_root / "00_STATE" / "swarm_sidecar" / "staged_diffs").glob("*.diff"))
    assert len(staged_files) == 1
    assert staged_files[0].stat().st_size > 10240
    assert staged_files[0].stat().st_size <= 51200


def test_worktrees_dir_and_active_sessions_discovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    b_root = tmp_path / "bridge_work"
    sess_dir = tmp_path / "sessions"
    sess_dir.mkdir(parents=True)
    monkeypatch.setenv("AGY_GUARD_SESSIONS_DIR", str(sess_dir))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "empty_brain"))

    repo = tmp_path / "main_repo"
    _make_git_repo(repo, {"app.py": "x = 1\n"})
    (sess_dir / "s_main.json").write_text(json.dumps({"last_git_cwd": str(repo)}), encoding="utf-8")

    # 1) Create a real git worktree under <repo>/.worktrees/real_task AND a fake non-worktree subdir.
    wt_real = repo / ".worktrees" / "real_task"
    wt_real.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "worktree", "add", "-b", "wt/real_task", str(wt_real)], cwd=str(repo), check=True, capture_output=True)
    (wt_real / "app.py").write_text("\n".join(f"y_{i} = {i}" for i in range(70)) + "\n", encoding="utf-8")

    fake_sub = repo / ".worktrees" / "not_a_wt"
    fake_sub.mkdir(parents=True, exist_ok=True)
    (fake_sub / "noise.py").write_text("z = 1\n", encoding="utf-8")

    # 2) Create an external git worktree referenced ONLY in ACTIVE_SESSIONS.md ## Active.
    ext_repo = tmp_path / "ext_repo"
    _make_git_repo(ext_repo, {"ext.py": "a = 1\n"})
    ext_wt = tmp_path / "ext_wt_active"
    subprocess.run(["git", "worktree", "add", "-b", "wt/ext_active", str(ext_wt)], cwd=str(ext_repo), check=True, capture_output=True)
    (ext_wt / "ext.py").write_text("\n".join(f"e_{i} = {i}" for i in range(70)) + "\n", encoding="utf-8")

    archived_repo = tmp_path / "archived_repo"
    _make_git_repo(archived_repo, {"old.py": "b = 1\n"})
    (archived_repo / "old.py").write_text("\n".join(f"o_{i} = {i}" for i in range(70)) + "\n", encoding="utf-8")

    (repo / "ACTIVE_SESSIONS.md").write_text(
        "# Active Sessions\n\n"
        "## Active\n\n"
        "| session_id | Project | Branch / Worktree | Progress & Next Step | Last Actor | Updated |\n"
        "| :--- | :--- | :--- | :--- | :--- | :--- |\n"
        f"| `s1` | `{repo}` | `wt/ext_active`<br>`{ext_wt}` | working | agent | now |\n\n"
        "## Archived\n\n"
        "| session_id | Project | Final Summary | Completed |\n"
        "| :--- | :--- | :--- | :--- |\n"
        f"| `s0` | `{archived_repo}` | done | yesterday |\n",
        encoding="utf-8",
    )

    spawn_log: List[Dict[str, Any]] = []
    store = _patch_env(monkeypatch, tmp_path, spawn_log=spawn_log)
    t0 = time.time()
    r1 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0)
    assert r1["dispatched"] is not None
    assert r1["dispatched"]["kind"] == "audit"
    assert r1["p1_queued"] == 1
    store[r1["dispatched"]["job_id"]]["status"] = "done"

    r2 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 26.0)
    assert r2["dispatched"] is not None
    assert r2["dispatched"]["kind"] == "audit"
    assert r2["p1_queued"] == 0
    store[r2["dispatched"]["job_id"]]["status"] = "done"

    # Archived repo and fake non-git .worktrees/not_a_wt must NOT produce any further audit.
    r3 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 52.0)
    assert r3["dispatched"] is None

    audited_projects = {os.path.realpath(c["project"]) for c in spawn_log}
    assert audited_projects == {os.path.realpath(str(wt_real)), os.path.realpath(str(ext_wt))}
