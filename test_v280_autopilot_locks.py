#!/usr/bin/env python3
"""Deterministic tests for v2.8.0 guard.json locks, jobs/job locks, monotonic state machine,
and correlation/chat_url passthrough.
"""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

import pytest

_REPO_DIR = str(Path(__file__).resolve().parent)
if _REPO_DIR not in sys.path:
    sys.path.insert(0, _REPO_DIR)

import autopilot  # noqa: E402
import bridge  # noqa: E402
import guard_ops  # noqa: E402


@pytest.fixture()
def isolated_guard_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    fake_home = tmp_path / "home"
    fake_home.mkdir(parents=True, exist_ok=True)
    jobs_root = tmp_path / "jobs"
    jobs_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("AGY_BRIDGE_JOBS_DIR", str(jobs_root))
    return fake_home


@pytest.mark.parametrize("bad_bytes", [b"{not valid json", b"[]", b'"scalar"', b""])
def test_save_guard_config_patch_fails_closed_on_corrupt_json(
    isolated_guard_env: Path,
    bad_bytes: bytes,
) -> None:
    cfg_path = autopilot.guard_config_path()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_bytes(bad_bytes)

    with pytest.raises(ValueError, match="Refusing to overwrite corrupted guard.json"):
        autopilot.save_guard_config_patch({"mode": "advisory", "autopilot": True})

    assert cfg_path.read_bytes() == bad_bytes

    with pytest.raises(guard_ops.GuardOpsError):
        guard_ops.guard_set_mode("advisory")

    assert cfg_path.read_bytes() == bad_bytes


def test_save_guard_config_patch_initializes_missing_and_updates_under_lock(
    isolated_guard_env: Path,
) -> None:
    cfg_path = autopilot.guard_config_path()
    assert not cfg_path.exists()

    saved = autopilot.save_guard_config_patch({"custom_key": "keep", "mode": "advisory"})
    assert saved == {"custom_key": "keep", "mode": "advisory"}
    assert cfg_path.is_file()
    assert cfg_path.with_name(cfg_path.name + ".lock").exists()

    res = guard_ops.guard_set_browser_policy("existing-only")
    assert res["browser_policy"] == "existing-only"

    saved2 = autopilot.save_guard_config_patch({"extra": 42})
    assert saved2["custom_key"] == "keep"
    assert saved2["browser_policy"] == "existing-only"
    assert saved2["extra"] == 42


def test_guard_config_concurrent_updates_preserve_all_keys(
    isolated_guard_env: Path,
) -> None:
    autopilot.save_guard_config_patch({"mode": "advisory", "seed": True})
    n_workers = 8
    barrier = threading.Barrier(n_workers + 1)
    errors: list[BaseException] = []

    def _patch_worker(idx: int) -> None:
        try:
            barrier.wait(timeout=5.0)
            autopilot.save_guard_config_patch({f"key_{idx}": idx})
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    def _guard_ops_worker() -> None:
        try:
            barrier.wait(timeout=5.0)
            guard_ops.guard_set_sensitivity("proactive")
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=_patch_worker, args=(i,)) for i in range(n_workers)]
    threads.append(threading.Thread(target=_guard_ops_worker))
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert not errors
    data = json.loads(autopilot.guard_config_path().read_text(encoding="utf-8"))
    assert data["seed"] is True
    assert data["trigger_sensitivity"] == "proactive"
    for i in range(n_workers):
        assert data[f"key_{i}"] == i


def test_jobs_lock_released_before_popen(
    isolated_guard_env: Path,
) -> None:
    autopilot.save_guard_config_patch({"max_concurrent_bg_jobs": 2})
    jdir = autopilot.jobs_dir()
    lock_free_during_popen: List[bool] = []

    def fake_popen(cmd: Any, *args: Any, **kwargs: Any) -> mock.MagicMock:
        lock_file = jdir / ".jobs.lock"
        fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                lock_free_during_popen.append(True)
                fcntl.flock(fd, fcntl.LOCK_UN)
            except BlockingIOError:
                lock_free_during_popen.append(False)
        finally:
            os.close(fd)
        proc = mock.MagicMock()
        proc.pid = 70001
        proc.poll.return_value = None
        return proc

    with mock.patch.object(subprocess, "Popen", side_effect=fake_popen):
        res = autopilot.spawn_background_job(prompt="single lock release check", dedup_window_s=0)

    assert res["dispatched"] is True
    assert lock_free_during_popen == [True]


def test_concurrent_spawn_enforces_cap_and_releases_jobs_lock_before_popen(
    isolated_guard_env: Path,
) -> None:
    autopilot.save_guard_config_patch({"max_concurrent_bg_jobs": 1})
    popen_calls: List[Dict[str, Any]] = []
    other_threads_finished = threading.Event()
    finished_count = 0
    count_lock = threading.Lock()
    n_threads = 6

    def fake_popen(cmd: Any, *args: Any, **kwargs: Any) -> mock.MagicMock:
        # Other threads must be able to acquire .jobs.lock and return concurrency_cap
        # BEFORE Popen even finishes, proving .jobs.lock was released pre-Popen.
        assert other_threads_finished.wait(timeout=5.0)
        popen_calls.append({"cmd": cmd, "env": kwargs.get("env")})
        proc = mock.MagicMock()
        proc.pid = 70000 + len(popen_calls)
        proc.poll.return_value = None
        return proc

    barrier = threading.Barrier(n_threads)
    results: List[Dict[str, Any]] = []
    res_lock = threading.Lock()

    def _spawn(idx: int) -> None:
        nonlocal finished_count
        barrier.wait(timeout=5.0)
        out = autopilot.spawn_background_job(
            prompt=f"unique prompt {idx}",
            dedup_window_s=0,
        )
        with res_lock:
            results.append(out)
        if not out.get("dispatched"):
            with count_lock:
                finished_count += 1
                if finished_count == n_threads - 1:
                    other_threads_finished.set()

    with mock.patch.object(subprocess, "Popen", side_effect=fake_popen):
        threads = [threading.Thread(target=_spawn, args=(i,)) for i in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)

    dispatched = [r for r in results if r.get("dispatched")]
    capped = [r for r in results if r.get("reason") == "concurrency_cap"]
    assert len(dispatched) == 1
    assert len(capped) == n_threads - 1
    assert len(popen_calls) == 1
    assert other_threads_finished.is_set()


def test_concurrent_spawn_dedup_with_identical_prompt(
    isolated_guard_env: Path,
) -> None:
    autopilot.save_guard_config_patch({"max_concurrent_bg_jobs": 4})
    popen_count = 0
    popen_lock = threading.Lock()

    def fake_popen(cmd: Any, *args: Any, **kwargs: Any) -> mock.MagicMock:
        nonlocal popen_count
        with popen_lock:
            popen_count += 1
        proc = mock.MagicMock()
        proc.pid = 71000 + popen_count
        proc.poll.return_value = None
        return proc

    n_threads = 6
    barrier = threading.Barrier(n_threads)
    results: List[Dict[str, Any]] = []
    res_lock = threading.Lock()

    def _spawn() -> None:
        barrier.wait(timeout=5.0)
        out = autopilot.spawn_background_job(
            prompt="identical concurrent prompt",
            dedup_window_s=60.0,
        )
        with res_lock:
            results.append(out)

    with mock.patch.object(subprocess, "Popen", side_effect=fake_popen):
        threads = [threading.Thread(target=_spawn) for _ in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)

    assert len(results) == n_threads
    assert all(r.get("dispatched") for r in results)
    job_ids = {r["job_id"] for r in results}
    assert len(job_ids) == 1
    assert popen_count == 1
    assert sum(1 for r in results if not r.get("deduplicated")) == 1
    assert sum(1 for r in results if r.get("deduplicated")) == n_threads - 1


def test_monotonic_state_guard_via_mutate_job(isolated_guard_env: Path) -> None:
    job_id = "bg-monotonic-test"
    job_path = autopilot._job_file_path(job_id)
    autopilot._atomic_write_json(
        job_path,
        {
            "job_id": job_id,
            "status": "done",
            "result_text": "final answer",
            "pid": None,
            "error": None,
        },
    )

    for bad_status in ("queued", "running", "cancelled", "error", "failed"):
        out = autopilot._mutate_job(
            job_path,
            lambda rec, s=bad_status: rec.update({"status": s, "error": "clobber"}),
        )
        assert out["status"] == "done"
        assert out["result_text"] == "final answer"
        assert out["error"] is None

    # Attaching pid while preserving terminal done status succeeds
    attached = autopilot._mutate_job(
        job_path,
        lambda rec: rec.update({"pid": 54321}),
    )
    assert attached["status"] == "done"
    assert attached["result_text"] == "final answer"
    assert attached["pid"] == 54321

    # cancel_job must not overwrite done
    cancel_res = autopilot.cancel_job(job_id)
    assert cancel_res["ok"] is True
    assert cancel_res["status"] == "done"
    assert cancel_res.get("already_terminal") is True

    # error cannot regress to running or queued
    err_id = "bg-monotonic-error"
    err_path = autopilot._job_file_path(err_id)
    autopilot._atomic_write_json(
        err_path,
        {"job_id": err_id, "status": "error", "error": "boom"},
    )
    for bad_status in ("running", "queued"):
        out_err = autopilot._mutate_job(
            err_path,
            lambda rec, s=bad_status: rec.update({"status": s}),
        )
        assert out_err["status"] == "error"
        assert out_err["error"] == "boom"


def test_correlation_env_passthrough_and_chat_url_sidecar(
    isolated_guard_env: Path,
) -> None:
    captured_popen_env: Dict[str, str] = {}

    def fake_popen(cmd: Any, *args: Any, **kwargs: Any) -> mock.MagicMock:
        captured_popen_env.update(kwargs.get("env") or {})
        proc = mock.MagicMock()
        proc.pid = 88888
        proc.poll.return_value = None
        return proc

    parent_env_before = dict(os.environ)
    with mock.patch.object(subprocess, "Popen", side_effect=fake_popen):
        res = autopilot.spawn_background_job(
            prompt="Analyze correlation",
            trigger_id="trig-111",
            decision_id="dec-222",
            session_hash="sess-333",
            offload_id="off-444",
            attempt_id="att-555",
            dedup_window_s=0,
        )

    assert dict(os.environ) == parent_env_before
    assert res["dispatched"] is True
    job_id = res["job_id"]
    job_path = autopilot._job_file_path(job_id)

    assert captured_popen_env["AGY_DISABLE_BRIDGE_GUARD_HOOK"] == "1"
    assert captured_popen_env["AGY_BRIDGE_TRIGGER_ID"] == "trig-111"
    assert captured_popen_env["AGY_BRIDGE_DECISION_ID"] == "dec-222"
    assert captured_popen_env["AGY_BRIDGE_SESSION_HASH"] == "sess-333"
    assert captured_popen_env["AGY_BRIDGE_OFFLOAD_ID"] == "off-444"
    assert captured_popen_env["AGY_BRIDGE_ATTEMPT_ID"] == "att-555"
    assert captured_popen_env["AGY_BRIDGE_CHAT_URL_FILE"] == str(job_path.with_suffix(".chat_url"))

    # Bare /app or missing chat_url is populated from .chat_url sidecar in get_job/get_job_status/wait_job
    autopilot._mutate_job(
        job_path,
        lambda rec: rec.update({"chat_url": "https://gemini.google.com/app", "pid": os.getpid()}),
    )
    sidecar = job_path.with_suffix(".chat_url")
    sidecar.write_text("https://gemini.google.com/app/earlychat999\n", encoding="utf-8")

    st1 = autopilot.get_job(job_id)
    st2 = autopilot.get_job_status(job_id)
    assert st1 is not None and st1["chat_url"] == "https://gemini.google.com/app/earlychat999"
    assert st2 is not None and st2["chat_url"] == "https://gemini.google.com/app/earlychat999"

    waited_timeout = autopilot.wait_job(job_id, timeout_s=0.1, poll_interval=0.05)
    assert waited_timeout["timed_out"] is True
    assert waited_timeout["chat_url"] == "https://gemini.google.com/app/earlychat999"

    # Worker execution passes correlation env into bridge.cmd_run without mutating parent os.environ
    seen_worker_env: Dict[str, str] = {}

    def fake_cmd_run(ns: Any) -> Dict[str, Any]:
        for k in (
            "AGY_BRIDGE_TRIGGER_ID",
            "AGY_BRIDGE_DECISION_ID",
            "AGY_BRIDGE_SESSION_HASH",
            "AGY_BRIDGE_OFFLOAD_ID",
            "AGY_BRIDGE_ATTEMPT_ID",
            "AGY_BRIDGE_CHAT_URL_FILE",
        ):
            seen_worker_env[k] = os.environ.get(k, "")
        return {"status": "OK", "task_id": "t-corr", "channel": "browser-harness", "result_md": "All good"}

    with mock.patch.object(bridge, "cmd_run", side_effect=fake_cmd_run):
        rc = autopilot._execute_worker_job(job_id)

    assert rc == 0
    assert dict(os.environ) == parent_env_before
    assert seen_worker_env["AGY_BRIDGE_TRIGGER_ID"] == "trig-111"
    assert seen_worker_env["AGY_BRIDGE_DECISION_ID"] == "dec-222"
    assert seen_worker_env["AGY_BRIDGE_SESSION_HASH"] == "sess-333"
    assert seen_worker_env["AGY_BRIDGE_OFFLOAD_ID"] == "off-444"
    assert seen_worker_env["AGY_BRIDGE_ATTEMPT_ID"] == "att-555"
    assert seen_worker_env["AGY_BRIDGE_CHAT_URL_FILE"] == str(sidecar)

    waited_done = autopilot.wait_job(job_id, timeout_s=1.0, poll_interval=0.05)
    assert waited_done["ok"] is True
    assert waited_done["chat_url"] == "https://gemini.google.com/app/earlychat999"


def test_is_browser_harness_lock_busy(tmp_path: Path) -> None:
    b_root = tmp_path / "bridge_work"
    assert autopilot.is_browser_harness_lock_busy(b_root) is False

    lock_path = b_root / "00_STATE" / "browser_harness.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert autopilot.is_browser_harness_lock_busy(b_root) is True
        fcntl.flock(fd, fcntl.LOCK_UN)
        assert autopilot.is_browser_harness_lock_busy(b_root) is False
    finally:
        os.close(fd)
