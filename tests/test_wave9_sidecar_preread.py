#!/usr/bin/env python3
"""Behavior & property tests for Wave 9 Sidecar P1.5 pre-digest, INV-W9-4 governor, and canonical helpers."""
from __future__ import annotations

import hashlib
import json
import os
import random
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

import _bridge_util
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


def _healthy_pool(n: int = 2) -> Dict[str, Any]:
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


def _make_git_repo(repo: Path, *, files: Dict[str, str], commit: bool = True, commit_age_s: float = 3600.0) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=str(repo), check=True, capture_output=True)
    for rel, content in files.items():
        fp = repo / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    if commit:
        old_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - commit_age_s))
        env = {**os.environ, "GIT_AUTHOR_DATE": old_iso, "GIT_COMMITTER_DATE": old_iso}
        subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), env=env, check=True, capture_output=True)


def _lines_py(lines: int, prefix: str = "x") -> str:
    return "\n".join(f"{prefix}_{i} = {i}" for i in range(lines)) + "\n"


def _patch_clean_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    chrome_ok: bool = True,
    local_ok: bool = True,
    free_slots: int = 4,
    max_slots: int = 4,
    pool: Optional[Dict[str, Any]] = None,
    jobs_store: Optional[Dict[str, Dict[str, Any]]] = None,
    spawn_log: Optional[List[Dict[str, Any]]] = None,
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
        swarm_sidecar,
        "audit_chrome_proxy_split_brain",
        lambda *a, **kw: {"split_brain": False, "reason": "ok", "chrome_pid": 1234, "actual_port": 7897, "expected_port": None, "listener_7897": None},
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
        lambda bridge_root, cfg=None: pool if pool is not None else _healthy_pool(2),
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
        counter["n"] += 1
        jid = f"bg-w9-{counter['n']}"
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
            "files": list(kwargs.get("files") or ()),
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


def test_canonical_bridge_util_helpers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    b_root = tmp_path / "bridge_work"
    bdir = b_root / "00_STATE" / "browser_slots"
    bdir.mkdir(parents=True)

    # 1. probe_slot_locks_fast
    s0 = bdir / "slot_0.lock"
    h0 = bdir / "heavy_0.lock"
    s0.write_text("", encoding="utf-8")
    h0.write_text("", encoding="utf-8")
    fd_s = os.open(str(s0), os.O_RDWR)
    fd_h = os.open(str(h0), os.O_RDWR)
    try:
        _bridge_util.flock_exclusive(fd_s, nonblocking=True)
        _bridge_util.flock_exclusive(fd_h, nonblocking=True)
        probe = _bridge_util.probe_slot_locks_fast(b_root, max_parallel=4, max_heavy=2)
        assert probe["busy_slots"] == 1
        assert probe["free_slots"] == 3
        assert probe["heavy_busy_slots"] == 1
        assert probe["heavy_free_slots"] == 1
    finally:
        _bridge_util.flock_unlock(fd_s)
        _bridge_util.flock_unlock(fd_h)
        os.close(fd_s)
        os.close(fd_h)

    # 2. resolve_git_common_dir (repo + linked worktree + non-git)
    repo = tmp_path / "main_repo"
    _make_git_repo(repo, files={"a.py": "x = 1\n"})
    wt_dir = tmp_path / "wt_linked"
    subprocess.run(["git", "worktree", "add", "-b", "wt/test", str(wt_dir)], cwd=str(repo), check=True, capture_output=True)
    common_main = _bridge_util.resolve_git_common_dir(repo)
    common_wt = _bridge_util.resolve_git_common_dir(wt_dir)
    assert common_main is not None and common_main == common_wt
    assert _bridge_util.resolve_git_common_dir(tmp_path / "not_a_repo") is None

    # 3. is_digest_cached_on_disk
    fsha = hashlib.sha256(b"sample").hexdigest()
    dkey = pool_router.compute_digest_key({"a.py": fsha}, schema_ver="v1")
    assert _bridge_util.is_digest_cached_on_disk(b_root, dkey, expected_sha_prefix=fsha[:12]) is False
    pool_router.write_file_digest(dkey, "# Digest\nsymbols", meta={"file_sha256": fsha}, root=b_root)
    assert _bridge_util.is_digest_cached_on_disk(b_root, dkey) is True
    assert _bridge_util.is_digest_cached_on_disk(b_root, dkey, expected_sha_prefix=fsha[:12]) is True
    assert _bridge_util.is_digest_cached_on_disk(b_root, dkey, expected_sha_prefix=fsha[:4]) is False
    assert _bridge_util.is_digest_cached_on_disk(b_root, dkey, expected_sha_prefix="deadbeef0000") is False

    # Multi-file file_hashes entry must not match a single expected_sha_prefix.
    dkey_multi = pool_router.compute_digest_key({"a.py": fsha, "b.py": "1" * 64}, schema_ver="v1")
    pool_router.write_file_digest(dkey_multi, "# Multi\nsymbols", meta={"file_hashes": {"a.py": fsha, "b.py": "1" * 64}}, root=b_root)
    assert _bridge_util.is_digest_cached_on_disk(b_root, dkey_multi, expected_sha_prefix=fsha[:12]) is False

    # 4. read_web_circuit_breaker
    bp = b_root / "00_STATE" / "web_circuit_breaker.json"
    bp.write_text(json.dumps({"reason": "google_sorry_captcha", "expires_at_ts": time.time() - 5.0}), encoding="utf-8")
    assert _bridge_util.read_web_circuit_breaker(b_root) is None
    bp.write_text(json.dumps({"reason": "google_sorry_captcha", "expires_at_ts": time.time() + 120.0}), encoding="utf-8")
    wb = _bridge_util.read_web_circuit_breaker(b_root)
    assert wb is not None and wb["reason"] == "google_sorry_captcha"

    # 5. audit_chrome_proxy_split_brain (< 2ms with pid)
    proc_root = tmp_path / "proc"
    pdir = proc_root / "4242"
    pdir.mkdir(parents=True)
    (pdir / "cmdline").write_bytes(b"/opt/google/chrome/chrome\x00--proxy-server=http://127.0.0.1:7890\x00--remote-debugging-port=9222\x00")
    monkeypatch.delenv("AGY_BRIDGE_EXPECTED_PROXY_PORT", raising=False)

    t0 = time.perf_counter()
    ok_res = _bridge_util.audit_chrome_proxy_split_brain(
        chrome_pid=4242, expected_port=None, check_7897_listener=True, proc_root=str(proc_root), port_probe=lambda _p: False
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 2.0
    assert ok_res["split_brain"] is False
    assert ok_res["actual_port"] == 7890

    sb_7897 = _bridge_util.audit_chrome_proxy_split_brain(
        chrome_pid=4242, expected_port=None, check_7897_listener=True, proc_root=str(proc_root), port_probe=lambda p: p == 7897
    )
    assert sb_7897["split_brain"] is True

    sb_exp = _bridge_util.audit_chrome_proxy_split_brain(
        chrome_pid=4242, expected_port=7897, check_7897_listener=False, proc_root=str(proc_root)
    )
    assert sb_exp["split_brain"] is True

    # Multi-scheme rule parsing, system-proxy actual_port=None safety, and --remote-debugging-port=0 exclusion.
    pdir_multi = proc_root / "4243"
    pdir_multi.mkdir(parents=True)
    (pdir_multi / "cmdline").write_bytes(b'/opt/google/chrome/chrome\x00--proxy-server="http=127.0.0.1:7897;https=127.0.0.1:7897"\x00--remote-debugging-port=9222\x00')
    multi_res = _bridge_util.audit_chrome_proxy_split_brain(
        chrome_pid=4243, expected_port=7897, check_7897_listener=True, proc_root=str(proc_root), port_probe=lambda _p: True
    )
    assert multi_res["actual_port"] == 7897
    assert multi_res["split_brain"] is False

    pdir_sys = proc_root / "4244"
    pdir_sys.mkdir(parents=True)
    (pdir_sys / "cmdline").write_bytes(b"/opt/google/chrome/chrome\x00--remote-debugging-port=9222\x00")
    sys_res = _bridge_util.audit_chrome_proxy_split_brain(
        chrome_pid=4244, expected_port=7897, check_7897_listener=True, proc_root=str(proc_root)
    )
    assert sys_res["actual_port"] is None
    assert sys_res["split_brain"] is False

    proc_disc = tmp_path / "proc_disc"
    (proc_disc / "101").mkdir(parents=True)
    (proc_disc / "101" / "cmdline").write_bytes(b"/opt/google/chrome/chrome\x00--remote-debugging-port=0\x00--proxy-server=http://127.0.0.1:7890\x00")
    (proc_disc / "202").mkdir(parents=True)
    (proc_disc / "202" / "cmdline").write_bytes(b"/opt/google/chrome/chrome\x00--remote-debugging-port=9222\x00--proxy-server=http://127.0.0.1:7897\x00")
    disc_res = _bridge_util.audit_chrome_proxy_split_brain(
        chrome_pid=None, expected_port=7897, check_7897_listener=False, proc_root=str(proc_disc)
    )
    assert disc_res["chrome_pid"] == 202
    assert disc_res["actual_port"] == 7897
    assert disc_res["split_brain"] is False


def test_inv_w9_4_per_account_isolation_and_host_proxy_fail_closed(tmp_path: Path) -> None:
    rng = random.Random(20261209)
    b_root = tmp_path / "bridge_work"
    (b_root / "00_STATE").mkdir(parents=True, exist_ok=True)
    bp = b_root / "00_STATE" / "web_circuit_breaker.json"
    now_ts = 1700000000.0

    for _ in range(250):
        mode = rng.choice(["advisory", "hybrid", "off"])
        healthy_accts = rng.choice([0, 1, 2, 3])
        free_slots = rng.choice([0, 1, 2, 3, 4])
        max_tabs = max(free_slots, 4)
        breaker_open = rng.choice([False, False, True])
        split_brain = rng.choice([False, False, True])
        loc_healthy = rng.choice([True, False])

        if breaker_open:
            bp.write_text(json.dumps({"reason": "google_sorry_captcha", "expires_at_ts": now_ts + 300.0}), encoding="utf-8")
        elif bp.exists():
            bp.unlink()

        accts = []
        for idx in range(max(1, healthy_accts + 1)):
            bad = (idx == 0) and rng.choice([True, False])
            accts.append(
                {
                    "account_index": idx,
                    "status": "cooldown" if bad else ("healthy" if idx < healthy_accts else "cooldown"),
                    "consecutive_errors": rng.choice([1, 3]) if bad else 0,
                    "cooldown_remaining_s": 120.0 if bad else 0.0,
                    "auth_quarantine_remaining_s": 300.0 if (bad and rng.choice([True, False])) else 0.0,
                }
            )

        gov = swarm_sidecar.evaluate_governor(
            b_root,
            _base_cfg(mode=mode, max_parallel_tabs=max_tabs),
            now=now_ts,
            state={},
            chrome_probe={"reachable": True, "state": "tcp_ok"},
            slot_summary={"max_slots": max_tabs, "busy_slots": max_tabs - free_slots, "free_slots": free_slots, "legacy_lock_held": False},
            account_pool={"total_accounts": len(accts), "healthy_accounts": healthy_accts, "accounts": accts},
            local_health=(loc_healthy, {"healthy": loc_healthy, "reason": "ok" if loc_healthy else "down"}),
            active_jobs_list=[],
            proxy_audit={"split_brain": split_brain, "reason": "proxy_split_brain:7890!=7897" if split_brain else "ok"},
        )

        expected_web = (mode != "off") and (not breaker_open) and (not split_brain) and (healthy_accts >= 1) and (free_slots >= 2)
        assert gov["web_allowed"] is expected_web
        if mode != "off":
            assert gov["local_allowed"] is loc_healthy
            if breaker_open:
                assert gov["web_reason"] == "web_circuit_breaker"
            elif split_brain:
                assert gov["web_reason"] == "proxy_split_brain"


def test_p15_dirty_preread_threshold_debounce_cooldown_and_dynamic_exclusion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b_root = tmp_path / "bridge_work"
    sess_dir = tmp_path / "sessions"
    sess_dir.mkdir(parents=True)
    monkeypatch.setenv("AGY_GUARD_SESSIONS_DIR", str(sess_dir))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "empty_brain"))

    repo = tmp_path / "dirty_repo"
    _make_git_repo(
        repo,
        files={
            "src/small_dirty.py": _lines_py(260, "s"),
            "src/tiny_dirty.py": _lines_py(220, "t"),
            "src/committed_recent.py": _lines_py(260, "c"),
            "00_STATE/state.json": "{\"x\": 1}\n" * 260,
        },
    )
    # Untouched recent commit touching src/committed_recent.py must NOT trigger P1.5 pre-digest.
    with (repo / "src" / "committed_recent.py").open("a", encoding="utf-8") as fh:
        fh.write("c_recent_extra = 42\n")
    subprocess.run(["git", "add", "src/committed_recent.py"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "feat: touch committed_recent"], cwd=str(repo), check=True, capture_output=True)

    # Dirty edits + untracked file (<60 lines changed so P1 worktree audit won't trigger, only P1.5 pre-digest!)
    with (repo / "src" / "small_dirty.py").open("a", encoding="utf-8") as fh:
        fh.write("extra_dirty_line = 999\n")
    with (repo / "src" / "tiny_dirty.py").open("a", encoding="utf-8") as fh:
        fh.write("tiny_extra = 1\n")
    with (repo / "00_STATE" / "state.json").open("a", encoding="utf-8") as fh:
        fh.write("{}\n")
    (repo / "src" / "untracked_dirty.py").write_text(_lines_py(260, "u"), encoding="utf-8")

    t0 = time.time()
    os.utime(repo / "src" / "small_dirty.py", (t0 - 2.0, t0 - 2.0))
    os.utime(repo / "src" / "untracked_dirty.py", (t0 - 3.0, t0 - 3.0))
    os.utime(repo / "src" / "committed_recent.py", (t0 - 20.0, t0 - 20.0))
    (sess_dir / "s1.json").write_text(json.dumps({"last_git_cwd": str(repo)}), encoding="utf-8")

    spawn_log: List[Dict[str, Any]] = []
    store = _patch_clean_env(monkeypatch, tmp_path, spawn_log=spawn_log)

    # At t0 (mtime only 2s/3s old < 10s debounce): deferred, and untouched committed_recent.py is ignored!
    r0 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0)
    assert r0["dispatched"] is None
    assert r0["produced"]["p15_digest"] == 0

    # At t0 + 11s (>= 10s debounce): small_dirty.py dispatches to local-llm!
    r1 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 11.0)
    assert r1["dispatched"] is not None
    assert r1["dispatched"]["kind"] == "digest"
    assert r1["dispatched"]["mode"] == "local-llm"
    assert r1["dispatched"]["priority"] == "P1.5"
    dispatched_files = [c["files"][0] for c in spawn_log]
    assert "src/small_dirty.py" in dispatched_files
    assert "src/tiny_dirty.py" not in dispatched_files
    assert "src/committed_recent.py" not in dispatched_files
    assert "00_STATE/state.json" not in dispatched_files

    # Complete first digest, then advance to t0 + 20s (>= 5s local pacing): untracked_dirty.py dispatches too!
    store[r1["dispatched"]["job_id"]]["status"] = "done"
    r2 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 20.0)
    assert r2["dispatched"] is not None
    assert spawn_log[-1]["files"] == ["src/untracked_dirty.py"]
    assert all(c["files"] != ["src/committed_recent.py"] for c in spawn_log)

    # Mutate small_dirty.py inside 1800s cooldown: MUST NOT re-dispatch until 1800s expires.
    (repo / "src" / "small_dirty.py").write_text(_lines_py(275, "s_new"), encoding="utf-8")
    os.utime(repo / "src" / "small_dirty.py", (t0 + 100.0, t0 + 100.0))
    r_cool = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 200.0)
    assert all(c["files"] != ["src/small_dirty.py"] for c in spawn_log[2:])
    assert r_cool["produced"]["p15_digest"] == 0


def test_parallel_local_and_web_dispatch_per_tick(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    b_root = tmp_path / "bridge_work"
    sess_dir = tmp_path / "sessions"
    sess_dir.mkdir(parents=True)
    monkeypatch.setenv("AGY_GUARD_SESSIONS_DIR", str(sess_dir))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "empty_brain"))

    repo = tmp_path / "parallel_repo"
    small_code = _lines_py(260, "local_sym")
    large_code = "\n".join(f"def big_symbol_with_long_body_{i}(arg_a, arg_b): return arg_a + arg_b + {i}" for i in range(260)) + "\n"
    assert len(small_code) <= 7200
    assert len(large_code) > 7200
    _make_git_repo(repo, files={"src/small_mod.py": small_code, "src/large_mod.py": large_code})
    with (repo / "src" / "small_mod.py").open("a", encoding="utf-8") as fh:
        fh.write("dirty_small = 1\n")
    with (repo / "src" / "large_mod.py").open("a", encoding="utf-8") as fh:
        fh.write("dirty_large = 1\n")

    t0 = time.time()
    for rel in ("src/small_mod.py", "src/large_mod.py"):
        os.utime(repo / rel, (t0 - 30.0, t0 - 30.0))
    (sess_dir / "s_par.json").write_text(json.dumps({"last_git_cwd": str(repo)}), encoding="utf-8")

    spawn_log: List[Dict[str, Any]] = []
    _patch_clean_env(monkeypatch, tmp_path, spawn_log=spawn_log)

    res = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0)
    assert len(res["dispatched_items"]) == 2
    modes = {d["mode"] for d in res["dispatched_items"]}
    assert modes == {"local-llm", "auto"}
    assert len(spawn_log) == 2


def test_read_tools_multitool_tracking_and_60s_local_health_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b_root = tmp_path / "bridge_work"
    brain_dir = tmp_path / "brain"
    monkeypatch.setenv("AGY_GUARD_SESSIONS_DIR", str(tmp_path / "empty_sessions"))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(brain_dir))

    repo = tmp_path / "rt_repo"
    _make_git_repo(repo, files={"a.py": _lines_py(260, "a"), "b.py": _lines_py(260, "b")})
    t0 = time.time()
    for fn in ("a.py", "b.py"):
        os.utime(repo / fn, (t0 - 120.0, t0 - 120.0))

    tx = brain_dir / "worker-rt" / ".system_generated" / "logs" / "transcript.jsonl"
    tx.parent.mkdir(parents=True)
    tx.write_text(
        json.dumps({"type": "SYSTEM_MESSAGE", "content": "<swarm_worker>w</swarm_worker>"})
        + "\n"
        + json.dumps({
            "type": "PLANNER_RESPONSE",
            "tool_calls": [
                {"name": "Read", "args": {"file_path": str(repo / "a.py")}},
                {"name": "view_file", "args": {"AbsolutePath": str(repo / "a.py")}},
                {"name": "mcp_agy-fast_fast_read_slices", "args": {"requests": [{"path": str(repo / "b.py")}]}},
                {"name": "fast_read_slices", "args": {"path": str(repo / "b.py")}},
            ],
        })
        + "\n",
        encoding="utf-8",
    )

    probe_calls: List[Dict[str, Any]] = []
    _patch_clean_env(monkeypatch, tmp_path)
    monkeypatch.setattr(
        pool_router,
        "probe_local_llm_cached",
        lambda **kw: probe_calls.append(dict(kw)) or (True, {"healthy": True, "reason": "ok"}),
    )

    res = swarm_sidecar.run_once(b_root, _base_cfg(local_llm_health_ttl_s=180), now=t0)
    assert len(probe_calls) == 1
    assert probe_calls[0]["allow_live_probe"] is True
    assert float(probe_calls[0]["ttl_s"]) <= 60.0

    st = json.loads((b_root / "00_STATE" / "swarm_sidecar" / "state.json").read_text(encoding="utf-8"))
    assert st["hot_reads"][str(repo / "a.py")]["count"] == 2
    assert st["hot_reads"][str(repo / "b.py")]["count"] == 2
    assert res["dispatched"] is not None
    assert res["dispatched"]["kind"] == "digest"


def test_dead_pid_orphan_reaper_and_wake_signal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    b_root = tmp_path / "bridge_work"
    sdir = b_root / "00_STATE" / "swarm_sidecar"
    sdir.mkdir(parents=True)
    monkeypatch.setenv("AGY_GUARD_SESSIONS_DIR", str(tmp_path / "empty_sessions"))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "empty_brain"))

    # Spawn a short-lived process and wait for exit to get a genuine dead PID.
    dead_proc = subprocess.Popen([sys.executable, "-c", "pass"])
    dead_proc.wait(timeout=5)
    dead_pid = dead_proc.pid

    jobs_store: Dict[str, Dict[str, Any]] = {
        "bg-running-dead": {
            "job_id": "bg-running-dead",
            "status": "running",
            "worker_pid": dead_pid,
            "started_at_ts": 1000.0,
        },
        "bg-running-young": {
            "job_id": "bg-running-young",
            "status": "running",
            "worker_pid": dead_pid,
            "started_at_ts": 1020.0,
        },
    }
    _patch_clean_env(monkeypatch, tmp_path, jobs_store=jobs_store)

    (sdir / "state.json").write_text(
        json.dumps({
            "version": 1,
            "active_jobs": {
                "bg-running-dead": {"job_id": "bg-running-dead", "kind": "audit", "worker_pid": dead_pid, "dispatched_at": 1000.0},
                "bg-missing-dead": {"job_id": "bg-missing-dead", "kind": "audit", "worker_pid": dead_pid, "dispatched_at": 1000.0},
                "bg-running-young": {"job_id": "bg-running-young", "kind": "audit", "worker_pid": dead_pid, "dispatched_at": 1020.0},
            },
        }),
        encoding="utf-8",
    )

    r_harv = swarm_sidecar.run_once(b_root, _base_cfg(), now=1035.0)
    assert set(r_harv["harvested"]["errors"]) == {"bg-running-dead", "bg-missing-dead"}
    st_after = json.loads((sdir / "state.json").read_text(encoding="utf-8"))
    assert list(st_after["active_jobs"].keys()) == ["bg-running-young"]

    # Verify wake.json wakes discovery for a worktree without any session file.
    wake_repo = tmp_path / "wake_repo"
    _make_git_repo(wake_repo, files={"src/wake_big.py": _lines_py(260, "w")})
    with (wake_repo / "src" / "wake_big.py").open("a", encoding="utf-8") as fh:
        fh.write("w_dirty = 1\n")
    t_now = time.time()
    os.utime(wake_repo / "src" / "wake_big.py", (t_now - 20.0, t_now - 20.0))

    wake_p = swarm_sidecar.wake_sidecar(b_root, worktree=str(wake_repo), reason="stop_hook")
    assert wake_p.is_file()
    r_wake = swarm_sidecar.run_once(b_root, _base_cfg(), now=t_now)
    assert r_wake["woke_from_signal"] is True
    assert not wake_p.exists()
    assert r_wake["dispatched"] is not None
    assert r_wake["dispatched"]["kind"] == "digest"


def test_zombie_and_pidless_queued_orphan_reaper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    b_root = tmp_path / "bridge_work"
    sdir = b_root / "00_STATE" / "swarm_sidecar"
    sdir.mkdir(parents=True)
    monkeypatch.setenv("AGY_GUARD_SESSIONS_DIR", str(tmp_path / "empty_sessions"))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "empty_brain"))

    # Create a real exited un-waited child so /proc/<pid>/stat reports state 'Z' (zombie).
    z_proc = subprocess.Popen([sys.executable, "-c", "pass"])
    try:
        dl = time.monotonic() + 3.0
        while time.monotonic() < dl:
            stat_p = Path(f"/proc/{z_proc.pid}/stat")
            if stat_p.is_file():
                txt = stat_p.read_text(encoding="utf-8", errors="replace")
                rp = txt.rfind(")")
                if rp >= 0 and txt[rp + 1 :].split()[:1] == ["Z"]:
                    break
            time.sleep(0.02)

        jobs_store: Dict[str, Dict[str, Any]] = {
            "bg-zombie": {"job_id": "bg-zombie", "status": "running", "worker_pid": z_proc.pid, "started_at_ts": 1000.0},
            "bg-queued-stuck": {"job_id": "bg-queued-stuck", "status": "queued", "started_at_ts": 1000.0},
            "bg-queued-young": {"job_id": "bg-queued-young", "status": "queued", "started_at_ts": 1020.0},
        }
        _patch_clean_env(monkeypatch, tmp_path, jobs_store=jobs_store)
        (sdir / "state.json").write_text(
            json.dumps({
                "version": 1,
                "active_jobs": {
                    "bg-zombie": {"job_id": "bg-zombie", "kind": "audit", "worker_pid": z_proc.pid, "dispatched_at": 1000.0},
                    "bg-queued-stuck": {"job_id": "bg-queued-stuck", "kind": "audit", "dispatched_at": 1000.0},
                    "bg-queued-young": {"job_id": "bg-queued-young", "kind": "audit", "dispatched_at": 1020.0},
                },
            }),
            encoding="utf-8",
        )

        r_harv = swarm_sidecar.run_once(b_root, _base_cfg(), now=1035.0)
        assert set(r_harv["harvested"]["errors"]) == {"bg-zombie", "bg-queued-stuck"}
        st_after = json.loads((sdir / "state.json").read_text(encoding="utf-8"))
        assert list(st_after["active_jobs"].keys()) == ["bg-queued-young"]
    finally:
        z_proc.wait(timeout=5)
