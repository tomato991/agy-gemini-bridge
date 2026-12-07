#!/usr/bin/env python3
"""Tests for B24b unscoped snapshot walk guard and B24c worker watchdog/reaping."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import List, Tuple

import pytest

import autopilot
import bridge


def test_is_broad_unscoped_root_variants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home = tmp_path / "fake_user_home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    assert bridge._is_broad_unscoped_root(fake_home) is True
    assert bridge._is_broad_unscoped_root(Path("/")) is True
    for p in ("/tmp", "/var", "/var/tmp", "/usr", "/opt", "/etc", "/proc", "/sys", "/dev"):
        assert bridge._is_broad_unscoped_root(Path(p)) is True

    # Git-initialized home is scoped as a repository
    (fake_home / ".git").mkdir()
    assert bridge._is_broad_unscoped_root(fake_home) is False

    # Normal project subdirectories (with or without .git) are NOT broad roots
    sub_no_git = fake_home / "workspace" / "proj_a"
    sub_no_git.mkdir(parents=True)
    assert bridge._is_broad_unscoped_root(sub_no_git) is False

    sub_git = tmp_path / "repo_with_git"
    (sub_git / ".git").mkdir(parents=True)
    assert bridge._is_broad_unscoped_root(sub_git) is False


def test_load_context_bundle_inputs_skips_walk_on_broad_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home = tmp_path / "broad_home"
    fake_home.mkdir()
    (fake_home / "should_never_be_walked.py").write_text("X = 1\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(fake_home))

    def _boom(*_args, **_kwargs):
        raise AssertionError("os.walk must not be called on broad unscoped root")

    monkeypatch.setattr(os, "walk", _boom)

    bus_root = tmp_path / "bus"
    snaps = bus_root / "04_SNAPSHOTS"
    t0 = time.monotonic()
    ctx = bridge._load_context_bundle_inputs(
        bus_root,
        snaps,
        project=str(fake_home),
        files=[],
        diff=False,
        max_snapshot_kb=64,
        extra_context=None,
        from_brain=None,
        brain_max_kb=16,
        brain_turns=4,
    )
    elapsed = time.monotonic() - t0
    assert elapsed < 0.1
    assert ctx["snapshot_text"] == ""
    assert ctx["snapshot_bytes"] == 0
    assert ctx.get("snapshot_note")

    res = bridge._build_project_snapshot(project_dir=fake_home, snapshots_root=snaps)
    assert res.included_files == []
    assert res.snapshot_bytes == 0
    assert any(item.get("reason") == "broad_unscoped_root_skipped" for item in res.excluded_files)


def test_build_project_snapshot_caps_entries_time_and_prunes_cache_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    proj = tmp_path / "bounded_proj"
    snaps = tmp_path / "snaps"
    proj.mkdir()
    for i in range(15):
        (proj / f"f_{i:02d}.py").write_text(f"VAL = {i}\n", encoding="utf-8")
    for heavy_dir in (".cache", ".local", ".conda", ".cargo", ".npm", ".rustup", ".gradle", ".m2", "target"):
        d = proj / heavy_dir
        d.mkdir()
        (d / "noise.py").write_text(f"NOISE = '{heavy_dir}'\n", encoding="utf-8")

    monkeypatch.setenv("AGY_BRIDGE_SNAPSHOT_MAX_ENTRIES", "5")
    res_entries = bridge._build_project_snapshot(project_dir=proj, snapshots_root=snaps, max_snapshot_kb=64)
    assert len(res_entries.included_files) <= 5
    assert "walk_entry_cap" in res_entries.snapshot_text
    assert any("snapshot_walk_truncated:walk_entry_cap" in item.get("reason", "") for item in res_entries.excluded_files)
    assert "NOISE" not in res_entries.snapshot_text

    monkeypatch.delenv("AGY_BRIDGE_SNAPSHOT_MAX_ENTRIES", raising=False)
    monkeypatch.setenv("AGY_BRIDGE_SNAPSHOT_MAX_WALK_S", "0.0")
    res_time = bridge._build_project_snapshot(project_dir=proj, snapshots_root=snaps, max_snapshot_kb=64)
    assert res_time.included_files == []
    assert "walk_time_cap" in res_time.snapshot_text
    assert any("snapshot_walk_truncated:walk_time_cap" in item.get("reason", "") for item in res_time.excluded_files)


def test_compute_worker_watchdog_s_bounds_and_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGY_BRIDGE_WORKER_WATCHDOG_S", raising=False)
    assert autopilot.compute_worker_watchdog_s(10, "local-llm") == 90.0
    assert autopilot.compute_worker_watchdog_s(120, "local-llm") == 180.0
    assert autopilot.compute_worker_watchdog_s(180, "browser-harness") == 480.0
    assert autopilot.compute_worker_watchdog_s(900, "browser-harness") == 1140.0

    monkeypatch.setenv("AGY_BRIDGE_WORKER_WATCHDOG_S", "0.25")
    assert autopilot.compute_worker_watchdog_s(180, "browser-harness") == 0.25


def test_worker_watchdog_kills_stalled_worker_and_marks_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    jdir = tmp_path / "jobs"
    monkeypatch.setenv("AGY_BRIDGE_JOBS_DIR", str(jdir))
    monkeypatch.setenv("AGY_BRIDGE_MOCK_WORKER_REPLY", "late reply")
    monkeypatch.setenv("AGY_BRIDGE_MOCK_WORKER_DELAY_S", "4.0")
    monkeypatch.setenv("AGY_BRIDGE_WORKER_WATCHDOG_S", "0.2")

    job_id = "bg-watchdog-test-001"
    jdir.mkdir(parents=True, exist_ok=True)
    jpath = jdir / f"{job_id}.json"
    jpath.write_text(
        json.dumps(
            {
                "job_id": job_id,
                "status": "queued",
                "mode": "local-llm",
                "timeout_seconds": 60,
                "prompt": "test watchdog",
                "created_at_ts": time.time(),
            }
        ),
        encoding="utf-8",
    )

    proc = subprocess.run(
        [sys.executable, "-B", str(Path(autopilot.__file__).resolve()), "_worker", "--job-id", job_id],
        capture_output=True,
        text=True,
        timeout=10,
        env=os.environ.copy(),
    )
    assert proc.returncode == 124
    rec = json.loads(jpath.read_text(encoding="utf-8"))
    assert rec["status"] == "error"
    assert "worker_watchdog_timeout" in rec["error"]


def test_zombie_proc_stat_is_dead_and_reconciled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_proc = tmp_path / "proc"
    my_pid = os.getpid()
    stat_dir = fake_proc / str(my_pid)
    stat_dir.mkdir(parents=True)

    stat_dir.joinpath("stat").write_text(f"{my_pid} (python3) Z 1 1 1 0 -1 0 0 0 0 0 0 0 0 20 0 1 0 0 12345 0\n", encoding="utf-8")
    assert autopilot.pid_alive(my_pid, proc_root=str(fake_proc)) is False

    stat_dir.joinpath("stat").write_text(f"{my_pid} (python3) S 1 1 1 0 -1 0 0 0 0 0 0 0 0 20 0 1 0 0 12345 0\n", encoding="utf-8")
    assert autopilot.pid_alive(my_pid, "12345", proc_root=str(fake_proc)) is True

    # Real zombie process on Linux: child exits immediately and has not been waited on yet
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    try:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            raw = Path(f"/proc/{child.pid}/stat").read_text(encoding="utf-8", errors="replace")
            rp = raw.rfind(")")
            if rp >= 0 and raw[rp + 1 :].split()[0] == "Z":
                break
            time.sleep(0.01)
        assert autopilot.pid_alive(child.pid) is False

        jdir = tmp_path / "jobs_z"
        monkeypatch.setenv("AGY_BRIDGE_JOBS_DIR", str(jdir))
        jdir.mkdir(parents=True, exist_ok=True)
        jpath = jdir / "bg-zombie-001.json"
        rec = {
            "job_id": "bg-zombie-001",
            "status": "running",
            "pid": child.pid,
            "created_at_ts": time.time() - 10.0,
        }
        jpath.write_text(json.dumps(rec), encoding="utf-8")
        out = autopilot._reconcile_job_liveness(rec, jpath)
        assert out["status"] == "error"
    finally:
        child.wait(timeout=2.0)


def test_reap_spawned_workers_waits_only_tracked_pids(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: List[Tuple[int, int]] = []

    def _fake_waitpid(pid: int, flags: int) -> Tuple[int, int]:
        calls.append((pid, flags))
        if pid == 999991:
            return (0, 0)
        return (pid, 0)

    monkeypatch.setattr(os, "waitpid", _fake_waitpid)
    with autopilot._SPAWNED_WORKER_PIDS_LOCK:
        saved = set(autopilot._SPAWNED_WORKER_PIDS)
        autopilot._SPAWNED_WORKER_PIDS.clear()
        autopilot._SPAWNED_WORKER_PIDS.update({999991, 999992})

    try:
        reaped = autopilot._reap_spawned_workers()
        assert sorted(calls) == [(999991, os.WNOHANG), (999992, os.WNOHANG)]
        assert all(pid != -1 for pid, _ in calls)
        assert reaped == [999992]
        with autopilot._SPAWNED_WORKER_PIDS_LOCK:
            assert autopilot._SPAWNED_WORKER_PIDS == {999991}
    finally:
        with autopilot._SPAWNED_WORKER_PIDS_LOCK:
            autopilot._SPAWNED_WORKER_PIDS.clear()
            autopilot._SPAWNED_WORKER_PIDS.update(saved)
