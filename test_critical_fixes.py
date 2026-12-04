#!/usr/bin/env python3
"""Regression tests for the three critical bridge/autopilot/sync-queue fixes."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_BRIDGE_DIR = str(Path(__file__).resolve().parent)
if _BRIDGE_DIR not in sys.path:
    sys.path.insert(0, _BRIDGE_DIR)

import autopilot  # noqa: E402
import bridge  # noqa: E402


def _mk_tmp(prefix: str) -> tempfile.TemporaryDirectory:
    return tempfile.TemporaryDirectory(prefix=prefix)


# --------------------------------------------------------------------------- #
# B1: _effective_synthetic must be side-effect free
# --------------------------------------------------------------------------- #
class EffectiveSyntheticPureTests(unittest.TestCase):
    def setUp(self) -> None:
        self._saved = os.environ.get("AGY_BRIDGE_SYNTHETIC")

    def tearDown(self) -> None:
        if self._saved is None:
            os.environ.pop("AGY_BRIDGE_SYNTHETIC", None)
        else:
            os.environ["AGY_BRIDGE_SYNTHETIC"] = self._saved

    def test_truth_table(self) -> None:
        # env unset
        os.environ.pop("AGY_BRIDGE_SYNTHETIC", None)
        self.assertTrue(bridge._effective_synthetic(True))
        self.assertFalse(bridge._effective_synthetic(False))
        # env "0"
        os.environ["AGY_BRIDGE_SYNTHETIC"] = "0"
        self.assertTrue(bridge._effective_synthetic(True))
        self.assertFalse(bridge._effective_synthetic(False))
        # env "1"
        os.environ["AGY_BRIDGE_SYNTHETIC"] = "1"
        self.assertTrue(bridge._effective_synthetic(True))
        self.assertTrue(bridge._effective_synthetic(False))
        # flag wins over env in all cases
        os.environ["AGY_BRIDGE_SYNTHETIC"] = "0"
        self.assertTrue(bridge._effective_synthetic(True))

    def test_alternating_calls_do_not_pollute_env(self) -> None:
        os.environ.pop("AGY_BRIDGE_SYNTHETIC", None)
        env_before = dict(os.environ)
        results = [
            bridge._effective_synthetic(True),   # synthetic
            bridge._effective_synthetic(False),  # real
            bridge._effective_synthetic(True),   # synthetic
            bridge._effective_synthetic(False),  # real
        ]
        self.assertEqual(results, [True, False, True, False])
        self.assertNotIn("AGY_BRIDGE_SYNTHETIC", os.environ)
        self.assertEqual(dict(os.environ), env_before)


# --------------------------------------------------------------------------- #
# B2: autopilot lost-update race on post-spawn write
# --------------------------------------------------------------------------- #
class _IsolatedJobsEnv:
    def __enter__(self):
        self._tmp = _mk_tmp("agy_ap_b2_")
        root = Path(self._tmp.name)
        self.jobs_dir = root / "jobs"
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self._saved = os.environ.get("AGY_BRIDGE_JOBS_DIR")
        os.environ["AGY_BRIDGE_JOBS_DIR"] = str(self.jobs_dir)
        return self

    def __exit__(self, *exc):
        if self._saved is None:
            os.environ.pop("AGY_BRIDGE_JOBS_DIR", None)
        else:
            os.environ["AGY_BRIDGE_JOBS_DIR"] = self._saved
        self._tmp.cleanup()
        return False


class AutopilotSpawnRaceTests(unittest.TestCase):
    def _write_terminal_job(self, job_id: str, status: str = "done") -> Path:
        path = autopilot._job_file_path(job_id)
        path.write_text(
            json.dumps({
                "job_id": job_id,
                "status": status,
                "result_text": "worker already finished",
                "pid": None,
            }) + "\n",
            encoding="utf-8",
        )
        return path

    def test_post_spawn_reread_preserves_terminal_state(self) -> None:
        with _IsolatedJobsEnv() as env:
            seen_job_id = {}

            def fake_popen(cmd, *a, **kw):
                # Simulate the worker finishing BEFORE the parent writes pid.
                # The real job_id is embedded in the worker command line.
                jid = cmd[cmd.index("--job-id") + 1]
                seen_job_id["id"] = jid
                self._write_terminal_job(jid, "done")
                return mock.Mock(pid=424242, poll=lambda: 0)

            with mock.patch.object(subprocess, "Popen", fake_popen):
                result = autopilot.spawn_background_job(prompt="p1", title="t1")

            self.assertTrue(result["dispatched"])
            job_id = seen_job_id["id"]
            self.assertEqual(result["job_id"], job_id)
            data = json.loads(autopilot._job_file_path(job_id).read_text(encoding="utf-8"))
            self.assertEqual(data["status"], "done")
            self.assertEqual(data["result_text"], "worker already finished")
            self.assertEqual(data["pid"], 424242)
            # parent return must reflect the freshest record, not stale queued
            self.assertEqual(result["status"], "done")

    def test_post_spawn_reread_does_not_rollback_running(self) -> None:
        with _IsolatedJobsEnv():
            seen_job_id = {}

            def fake_popen(cmd, *a, **kw):
                jid = cmd[cmd.index("--job-id") + 1]
                seen_job_id["id"] = jid
                self._write_terminal_job(jid, "running")
                return mock.Mock(pid=424243, poll=lambda: None)

            with mock.patch.object(subprocess, "Popen", fake_popen):
                autopilot.spawn_background_job(prompt="p2", title="t2")

            data = json.loads(autopilot._job_file_path(seen_job_id["id"]).read_text(encoding="utf-8"))
            self.assertEqual(data["status"], "running")
            self.assertEqual(data["pid"], 424243)

    def test_spawn_error_preserves_existing_terminal_record(self) -> None:
        with _IsolatedJobsEnv():
            seen_job_id = {}

            def boom_popen(cmd, *a, **kw):
                jid = cmd[cmd.index("--job-id") + 1]
                seen_job_id["id"] = jid
                self._write_terminal_job(jid, "done")
                raise OSError("simulated spawn failure")

            with mock.patch.object(subprocess, "Popen", boom_popen):
                result = autopilot.spawn_background_job(prompt="p3", title="t3")

            self.assertFalse(result["dispatched"])
            self.assertEqual(result["reason"], "spawn_error")
            data = json.loads(autopilot._job_file_path(seen_job_id["id"]).read_text(encoding="utf-8"))
            self.assertEqual(data["status"], "done")
            self.assertEqual(data["result_text"], "worker already finished")


# --------------------------------------------------------------------------- #
# B3: _flush_sync_queue WAL crash safety
# --------------------------------------------------------------------------- #
class _IsolatedBridgeRoot:
    def __enter__(self):
        self._tmp = _mk_tmp("agy_sync_b3_")
        self.root = Path(self._tmp.name) / "bridge_work"
        (self.root / "00_STATE").mkdir(parents=True, exist_ok=True)
        return self

    def __exit__(self, *exc):
        self._tmp.cleanup()
        return False


def _q_record(rid: str) -> str:
    return json.dumps({"id": rid, "remote": "r:bucket", "ops": []}, ensure_ascii=False)


class SyncQueueWalTests(unittest.TestCase):
    def test_empty_queue_fast_path(self) -> None:
        with _IsolatedBridgeRoot() as env:
            res = bridge._flush_sync_queue(env.root, "r:bucket")
            self.assertEqual(res, {"processed": 0, "remaining": 0, "errors": []})

    def test_successful_flush_consumes_all_lines(self) -> None:
        with _IsolatedBridgeRoot() as env:
            qpath = bridge._sync_queue_path(env.root)
            qpath.write_text("\n".join(_q_record(f"j{i}") for i in range(3)) + "\n", encoding="utf-8")
            with mock.patch.object(bridge, "resolve_remote", lambda r=None: r or "r:bucket"):
                res = bridge._flush_sync_queue(env.root, "r:bucket")
            self.assertEqual(res["processed"], 3)
            self.assertEqual(res["remaining"], 0)
            self.assertEqual(res["errors"], [])
            inflight = bridge._sync_queue_inflight_path(env.root)
            ack = bridge._sync_queue_ack_path(env.root)
            self.assertFalse(inflight.exists())
            self.assertFalse(ack.exists())
            self.assertEqual(qpath.read_text(encoding="utf-8").strip(), "")

    def test_crash_mid_loop_requeues_unacked_and_recovers(self) -> None:
        with _IsolatedBridgeRoot() as env:
            qpath = bridge._sync_queue_path(env.root)
            inflight = bridge._sync_queue_inflight_path(env.root)
            ack = bridge._sync_queue_ack_path(env.root)

            # Simulate crash: process 2 lines then hard-crash (bypasses the
            # per-job except Exception) so un-acked lines are left inflight.
            class _Crash(BaseException):
                pass

            calls = {"n": 0}

            def flaky_mkdir(dst):
                calls["n"] += 1
                if calls["n"] == 3:
                    raise _Crash("simulated crash after 2 lines")

            # give each job one mkdir op so the crash fires mid-loop
            qpath.write_text(
                "\n".join(json.dumps({"id": f"j{i}", "remote": "r:bucket", "ops": [{"kind": "mkdir", "dst": f"d{i}"}]}, ensure_ascii=False) for i in range(5)) + "\n",
                encoding="utf-8",
            )
            with mock.patch.object(bridge, "_rclone_mkdir", flaky_mkdir):
                with self.assertRaises(_Crash):
                    bridge._flush_sync_queue(env.root, "r:bucket")

            # inflight/ack must survive the crash for recovery
            self.assertTrue(inflight.exists())
            self.assertTrue(ack.exists())
            acked = bridge._sync_queue_acked_lines(ack)
            self.assertEqual(acked, {0, 1})
            # queue must be empty (claim happened) until recovery
            self.assertEqual(qpath.read_text(encoding="utf-8").strip(), "")

            # Next flush recovers the un-acked lines and processes them.
            seen = {"n": 0}

            def ok_mkdir(dst):
                seen["n"] += 1

            with mock.patch.object(bridge, "_rclone_mkdir", ok_mkdir):
                res = bridge._flush_sync_queue(env.root, "r:bucket")
            self.assertEqual(res["processed"], 3)  # j2,j3,j4 recovered; j0,j1 acked skipped
            self.assertEqual(res["remaining"], 0)
            self.assertEqual(seen["n"], 3)
            self.assertFalse(inflight.exists())
            self.assertFalse(ack.exists())

    def test_leftover_inflight_without_ack_reprocessed_fully(self) -> None:
        with _IsolatedBridgeRoot() as env:
            inflight = bridge._sync_queue_inflight_path(env.root)
            inflight.write_text("\n".join(_q_record(f"j{i}") for i in range(2)) + "\n", encoding="utf-8")
            seen = {"n": 0}

            def ok_mkdir(dst):
                seen["n"] += 1

            with mock.patch.object(bridge, "_rclone_mkdir", ok_mkdir):
                res = bridge._flush_sync_queue(env.root, "r:bucket")
            self.assertEqual(res["processed"], 2)
            self.assertFalse(inflight.exists())

    def test_ordinary_failure_requeues_to_front(self) -> None:
        with _IsolatedBridgeRoot() as env:
            qpath = bridge._sync_queue_path(env.root)
            jobs = [
                json.dumps({"id": "bad", "remote": "r:bucket", "ops": [{"kind": "mkdir", "dst": "x"}]}, ensure_ascii=False),
                _q_record("good1"),
                _q_record("good2"),
            ]
            qpath.write_text("\n".join(jobs) + "\n", encoding="utf-8")

            def bad_mkdir(dst):
                raise RuntimeError("rclone down")

            with mock.patch.object(bridge, "_rclone_mkdir", bad_mkdir):
                res = bridge._flush_sync_queue(env.root, "r:bucket")
            self.assertEqual(res["processed"], 2)
            self.assertEqual(res["remaining"], 1)
            self.assertEqual(len(res["errors"]), 1)
            remaining_lines = [ln for ln in qpath.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(remaining_lines), 1)
            self.assertIn('"id": "bad"', remaining_lines[0])


if __name__ == "__main__":
    unittest.main()
