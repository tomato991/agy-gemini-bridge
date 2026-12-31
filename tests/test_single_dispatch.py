"""Mocked unit tests for zero-retry single-dispatch Task Mode driver."""
from __future__ import annotations

import concurrent.futures
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from integrations.gemini_app_ext import single_dispatch as sd  # noqa: E402


class _FakeRunner:
    """Deterministic gemini-ax-helper stand-in that never launches processes."""

    def __init__(self, on_dispatch=None, on_conv_status=None):
        self.on_dispatch = on_dispatch
        self.on_conv_status = on_conv_status
        self.calls = []

    def __call__(self, cmd, **kwargs):
        self.calls.append(list(cmd))
        subcmd = cmd[1] if len(cmd) > 1 else ""
        if subcmd == "dispatch":
            assert kwargs.get("check") is False
            assert kwargs.get("timeout") is not None
            if self.on_dispatch is not None:
                return self.on_dispatch(cmd, kwargs)
            return _completed({"ok": True, "code": 0, "conv_id": "c_0123456789abcdef"})
        if subcmd == "conv-status":
            if self.on_conv_status is not None:
                return self.on_conv_status(cmd, kwargs)
            return _completed(
                {
                    "ok": True,
                    "code": 0,
                    "conv_found": True,
                    "in_progress": True,
                    "needs_attention": False,
                }
            )
        raise AssertionError("unexpected helper subcommand: {}".format(subcmd))

    @property
    def dispatch_count(self):
        return sum(1 for cmd in self.calls if len(cmd) > 1 and cmd[1] == "dispatch")

    @property
    def subcommands(self):
        return [cmd[1] for cmd in self.calls if len(cmd) > 1]


def _completed(payload, returncode=0):
    return subprocess.CompletedProcess(
        args=["fake-helper"],
        returncode=returncode,
        stdout=json.dumps(payload) + "\n",
        stderr="",
    )


class SingleDispatchTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="sd-unit-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.snap = self.base / "snapshot"
        self.snap.mkdir()
        self.state_dir = self.base / "state"
        self.brief = self.base / "brief.md"
        self.brief.write_text("# Task\nDo the assigned work safely.\n", encoding="utf-8")
        self.helper_bin = self.base / "gemini-ax-helper"

    def _state_on_disk(self):
        raw = (self.state_dir / sd.STATE_FILENAME).read_text(encoding="utf-8")
        return json.loads(raw)

    def _write_result(self, text):
        result_path = Path(self.snap) / ".gemini-task"
        dirs = [p for p in result_path.iterdir() if p.is_dir() and not p.is_symlink()]
        self.assertTrue(dirs)
        rfile = dirs[0] / "result.md"
        rfile.write_text(text, encoding="utf-8")
        return rfile

    def test_happy_path_full_transition_and_single_dispatch(self):
        seen_statuses = []

        def on_dispatch(_cmd, _kw):
            seen_statuses.append(self._state_on_disk()["status"])
            return _completed({"ok": True, "code": 0, "conv_id": "c_0123456789abcdef"})

        runner = _FakeRunner(on_dispatch=on_dispatch)
        sent = sd.dispatch_task(
            snapshot_dir=self.snap,
            brief_path=self.brief,
            state_dir=self.state_dir,
            helper_bin=self.helper_bin,
            runner=runner,
        )
        self.assertEqual(seen_statuses, ["PREPARED"])
        self.assertEqual(sent["status"], "RUNNING")
        self.assertEqual(sent["dispatch_attempts"], 1)
        self.assertEqual(sent["history"], ["PREPARED", "SENT", "RUNNING"])
        self.assertTrue(Path(sent["brief_copy"]).is_file())
        self.assertRegex(sent["task_id"], sd._HANDOFF_DIR_RE)
        self.assertEqual(runner.dispatch_count, 1)

        self._write_result("Progress\n\nAll finished\nDONE\n")
        final = sd.poll_until_terminal(
            state_dir=self.state_dir,
            deadline_sec=1.0,
            poll_interval_sec=0.01,
            helper_bin=self.helper_bin,
            runner=runner,
        )
        self.assertEqual(final["status"], "SUCCEEDED")
        self.assertTrue(final["ok"])
        self.assertEqual(final["code"], "ok")
        self.assertEqual(final["dispatch_attempts"], 1)
        self.assertEqual(runner.dispatch_count, 1)
        self.assertEqual(final["history"], ["PREPARED", "SENT", "RUNNING", "SUCCEEDED"])
        persisted = self._state_on_disk()
        self.assertEqual(persisted["status"], "SUCCEEDED")
        self.assertEqual(persisted["history"], final["history"])
        for cmd in runner.calls:
            self.assertEqual(cmd[0], str(self.helper_bin))
            self.assertNotIn("gemini-app-run", " ".join(cmd))

    def test_stopped_without_done_fails_once_without_continuation(self):
        def on_conv_status(_cmd, _kw):
            return _completed(
                {
                    "ok": True,
                    "code": 0,
                    "conv_found": True,
                    "in_progress": False,
                    "needs_attention": False,
                }
            )

        runner = _FakeRunner(on_conv_status=on_conv_status)
        sent = sd.dispatch_task(
            self.snap,
            self.brief,
            self.state_dir,
            helper_bin=self.helper_bin,
            runner=runner,
        )
        self.assertEqual(sent["status"], "RUNNING")
        self._write_result("Halfway through the checklist, no completion marker.\n")

        result = sd.poll_until_terminal(
            state_dir=self.state_dir,
            deadline_sec=2.0,
            poll_interval_sec=0.01,
            helper_bin=self.helper_bin,
            runner=runner,
        )
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(result["code"], "stopped_without_done")
        self.assertFalse(result["ok"])
        self.assertEqual(result["dispatch_attempts"], 1)
        self.assertEqual(runner.dispatch_count, 1)
        self.assertIn("conv-status", runner.subcommands)
        for forbidden in ("stop-conv", "click-stop", "continue-conv", "steer-conv"):
            self.assertNotIn(forbidden, runner.subcommands)
        self.assertEqual(self._state_on_disk()["code"], "stopped_without_done")

    def test_timeout_and_ambiguous_dispatch_become_maybe_sent_once(self):
        cases = []

        def raise_timeout(_cmd, _kw):
            raise subprocess.TimeoutExpired(cmd=["fake-helper"], timeout=1)

        def raise_runtime(_cmd, _kw):
            raise RuntimeError("simulated AX bridge crash after launch")

        cases.append(("timeout_exception", raise_timeout))
        cases.append(("generic_exception", raise_runtime))
        cases.append(
            (
                "maybe_sent_marker",
                lambda _c, _k: _completed(
                    {"ok": False, "code": 14, "error": "send unconfirmed (MAYBE_SENT)"},
                    returncode=14,
                ),
            )
        )
        cases.append(
            (
                "timeout_payload",
                lambda _c, _k: _completed(
                    {"ok": False, "code": 13, "timeout": True, "error": "helper timed out"},
                    returncode=13,
                ),
            )
        )
        cases.append(
            (
                "clean_exit_without_conv_id",
                lambda _c, _k: _completed({"ok": True, "code": 0}, returncode=0),
            )
        )

        for label, behavior in cases:
            with self.subTest(case=label):
                case_root = self.base / label
                snap = case_root / "snapshot"
                snap.mkdir(parents=True)
                brief = case_root / "brief.md"
                brief.write_text("task\n", encoding="utf-8")
                sdir = case_root / "state"
                runner = _FakeRunner(on_dispatch=behavior)

                first = sd.dispatch_task(
                    snapshot_dir=snap,
                    brief_path=brief,
                    state_dir=sdir,
                    helper_bin=self.helper_bin,
                    runner=runner,
                )
                self.assertEqual(first["status"], "MAYBE_SENT")
                self.assertEqual(first["dispatch_attempts"], 1)
                self.assertEqual(runner.dispatch_count, 1)
                self.assertEqual(self._read_json_at(sdir)["status"], "MAYBE_SENT")

                polled = sd.poll_until_terminal(
                    state_dir=sdir,
                    deadline_sec=0.03,
                    poll_interval_sec=0.005,
                    helper_bin=self.helper_bin,
                    runner=runner,
                )
                self.assertEqual(polled["status"], "MAYBE_SENT")
                self.assertEqual(polled["dispatch_attempts"], 1)
                self.assertEqual(runner.dispatch_count, 1)

    def test_recovery_on_persisted_sent_and_maybe_sent_never_dispatches(self):
        for initial_status in ("SENT", "MAYBE_SENT"):
            with self.subTest(initial=initial_status):
                case_root = self.base / ("recover_" + initial_status)
                snap = case_root / "snapshot"
                task_dir = snap / ".gemini-task" / "20261231-120000-0123456789abcdef0123456789abcdef"
                task_dir.mkdir(parents=True)
                sdir = case_root / "state"
                sdir.mkdir()
                state_file = sdir / sd.STATE_FILENAME
                manual = {
                    "status": initial_status,
                    "snapshot_dir": str(snap),
                    "state_dir": str(sdir),
                    "task_id": task_dir.name,
                    "result_path": str(task_dir / "result.md"),
                    "conv_id": "c_abcdef0123456789",
                    "dispatch_attempts": 1,
                    "history": [initial_status],
                }
                state_file.write_text(json.dumps(manual), encoding="utf-8")
                os.chmod(str(state_file), 0o600)

                def active_cs(_cmd, _kw):
                    return _completed(
                        {
                            "ok": True,
                            "conv_found": True,
                            "in_progress": True,
                            "needs_attention": False,
                        }
                    )

                runner = _FakeRunner(on_conv_status=active_cs)
                observed = sd.observe_task(
                    state_dir=sdir,
                    helper_bin=self.helper_bin,
                    runner=runner,
                )
                self.assertIn(observed["status"], (initial_status, "RUNNING"))
                self.assertEqual(observed["dispatch_attempts"], 1)
                self.assertEqual(runner.dispatch_count, 0)
                for cmd in runner.calls:
                    self.assertNotEqual(cmd[1], "dispatch")

                if initial_status == "MAYBE_SENT":
                    still = sd.poll_until_terminal(
                        state_dir=sdir,
                        deadline_sec=0.02,
                        poll_interval_sec=0.005,
                        helper_bin=self.helper_bin,
                        runner=runner,
                    )
                    self.assertEqual(still["status"], "MAYBE_SENT")
                    self.assertEqual(runner.dispatch_count, 0)

                (task_dir / "result.md").write_text("Recovered result\nDONE\n", encoding="utf-8")
                done = sd.observe_task(
                    state_dir=sdir,
                    helper_bin=self.helper_bin,
                    runner=runner,
                )
                self.assertEqual(done["status"], "SUCCEEDED")
                self.assertEqual(done["dispatch_attempts"], 1)
                self.assertEqual(runner.dispatch_count, 0)

        # Re-invoking dispatch_task on an already-attempted state_dir must not redispatch.
        runner = _FakeRunner()
        first = sd.dispatch_task(
            self.snap,
            self.brief,
            self.state_dir,
            helper_bin=self.helper_bin,
            runner=runner,
        )
        self.assertEqual(first["status"], "RUNNING")
        again = sd.dispatch_task(
            self.snap,
            self.brief,
            self.state_dir,
            helper_bin=self.helper_bin,
            runner=runner,
        )
        self.assertNotEqual(again["status"], "BLOCKED")
        self.assertEqual(runner.dispatch_count, 1)

    def test_pre_dispatch_rejections_never_call_helper(self):
        runner = _FakeRunner()

        blocked_airgap = sd.dispatch_task(
            self.snap,
            self.brief,
            self.state_dir / "airgap",
            airgap=True,
            helper_bin=self.helper_bin,
            runner=runner,
        )
        self.assertFalse(blocked_airgap["ok"])
        self.assertEqual(blocked_airgap["code"], "airgap_blocked")
        self.assertEqual(blocked_airgap["dispatch_attempts"], 0)
        self.assertFalse((self.state_dir / "airgap").exists())

        outside_target = self.base / "real-brief.md"
        outside_target.write_text("real brief\n", encoding="utf-8")
        link_brief = self.base / "link-brief.md"
        link_brief.symlink_to(outside_target)
        blocked_link = sd.dispatch_task(
            self.snap,
            link_brief,
            self.state_dir / "link",
            helper_bin=self.helper_bin,
            runner=runner,
        )
        self.assertFalse(blocked_link["ok"])
        self.assertEqual(blocked_link["code"], "unsafe_brief_file")
        self.assertEqual(blocked_link["dispatch_attempts"], 0)

        huge_brief = self.base / "huge-brief.md"
        huge_brief.write_bytes(b"x" * (sd.MAX_BRIEF_BYTES + 1))
        blocked_huge = sd.dispatch_task(
            self.snap,
            huge_brief,
            self.state_dir / "huge",
            helper_bin=self.helper_bin,
            runner=runner,
        )
        self.assertFalse(blocked_huge["ok"])
        self.assertEqual(blocked_huge["code"], "unsafe_brief_file")
        self.assertEqual(blocked_huge["dispatch_attempts"], 0)

        snap_link = self.base / "snap-link"
        snap_link.symlink_to(self.snap, target_is_directory=True)
        blocked_snap = sd.dispatch_task(
            snap_link,
            self.brief,
            self.state_dir / "snaplink",
            helper_bin=self.helper_bin,
            runner=runner,
        )
        self.assertFalse(blocked_snap["ok"])
        self.assertEqual(blocked_snap["code"], "invalid_snapshot_dir")
        self.assertEqual(runner.calls, [])
        self.assertEqual(runner.dispatch_count, 0)

    def test_safe_result_rejects_symlink_oversize_and_hardlink(self):
        scenarios = ("symlink", "oversize", "hardlink")
        for kind in scenarios:
            with self.subTest(kind=kind):
                case_root = self.base / ("result_" + kind)
                snap = case_root / "snapshot"
                task_dir = snap / ".gemini-task" / "20261231-120001-fedcba9876543210fedcba9876543210"
                task_dir.mkdir(parents=True)
                sdir = case_root / "state"
                sdir.mkdir()
                state_file = sdir / sd.STATE_FILENAME
                manual = {
                    "status": "RUNNING",
                    "code": "running",
                    "snapshot_dir": str(snap),
                    "state_dir": str(sdir),
                    "task_id": task_dir.name,
                    "result_path": str(task_dir / "result.md"),
                    "conv_id": "c_abcdef0123456789",
                    "dispatch_attempts": 1,
                    "history": ["PREPARED", "SENT", "RUNNING"],
                }
                state_file.write_text(json.dumps(manual), encoding="utf-8")
                os.chmod(str(state_file), 0o600)
                result_path = task_dir / "result.md"
                decoy = case_root / "decoy.md"
                if kind == "symlink":
                    decoy.write_text("DONE\n", encoding="utf-8")
                    result_path.symlink_to(decoy)
                elif kind == "hardlink":
                    decoy.write_text("DONE\n", encoding="utf-8")
                    os.link(str(decoy), str(result_path))
                else:
                    payload = bytearray(b"y" * (sd.MAX_RESULT_BYTES + 16))
                    payload[-5:] = b"DONE\n"
                    result_path.write_bytes(bytes(payload))

                runner = _FakeRunner()
                observed = sd.observe_task(
                    state_dir=sdir,
                    helper_bin=self.helper_bin,
                    runner=runner,
                )
                self.assertNotEqual(observed["status"], "SUCCEEDED")
                self.assertEqual(observed["status"], "FAILED")
                self.assertEqual(observed["code"], "unsafe_result_file")
                self.assertEqual(observed["dispatch_attempts"], 1)
                self.assertEqual(runner.dispatch_count, 0)
                self.assertEqual(runner.calls, [])
                if kind in ("symlink", "hardlink"):
                    self.assertEqual(decoy.read_text(encoding="utf-8"), "DONE\n")

    def test_brief_already_in_handoff_dir_reuses_task_folder(self):
        handoff_id = "20261231-123045-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        task_dir = self.snap / ".gemini-task" / handoff_id
        task_dir.mkdir(parents=True)
        inner_brief = task_dir / "brief.md"
        inner_brief.write_text("in place brief\n", encoding="utf-8")
        runner = _FakeRunner()
        out = sd.dispatch_task(
            self.snap,
            inner_brief,
            self.state_dir,
            helper_bin=self.helper_bin,
            runner=runner,
        )
        self.assertEqual(out["task_id"], handoff_id)
        self.assertEqual(out["result_path"], str(task_dir / "result.md"))
        children = list((self.snap / ".gemini-task").iterdir())
        self.assertEqual(children, [task_dir])
        self.assertEqual(runner.dispatch_count, 1)
        dispatch_cmd = [c for c in runner.calls if c[1] == "dispatch"][0]
        self.assertIn("--dir", dispatch_cmd)
        self.assertEqual(dispatch_cmd[dispatch_cmd.index("--dir") + 1], str(self.snap))
        self.assertIn("--prompt", dispatch_cmd)
        self.assertIn(handoff_id, dispatch_cmd[dispatch_cmd.index("--prompt") + 1])

    def test_deadline_returns_running_when_conv_active(self):
        runner = _FakeRunner()
        sd.dispatch_task(
            self.snap,
            self.brief,
            self.state_dir,
            helper_bin=self.helper_bin,
            runner=runner,
        )
        out = sd.poll_until_terminal(
            state_dir=self.state_dir,
            deadline_sec=0.02,
            poll_interval_sec=0.005,
            helper_bin=self.helper_bin,
            runner=runner,
        )
        self.assertEqual(out["status"], "RUNNING")
        self.assertEqual(out["dispatch_attempts"], 1)
        self.assertTrue(out.get("deadline_expired"))
        self.assertEqual(runner.dispatch_count, 1)
        self.assertEqual(self._state_on_disk()["status"], "RUNNING")

    def test_load_state_public_helper(self):
        self.assertIsNone(sd.load_state(self.state_dir))
        runner = _FakeRunner()
        sd.dispatch_task(
            self.snap,
            self.brief,
            self.state_dir,
            helper_bin=self.helper_bin,
            runner=runner,
        )
        loaded = sd.load_state(self.state_dir)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["status"], "RUNNING")

    @unittest.skipUnless(os.name == "posix", "POSIX permission bits required")
    def test_state_file_0600_and_state_dir_0700(self):
        os.chmod(str(self.base), 0o700)
        runner = _FakeRunner()
        out = sd.dispatch_task(
            self.snap,
            self.brief,
            self.state_dir,
            helper_bin=self.helper_bin,
            runner=runner,
        )
        sdir_mode = stat.S_IMODE(os.lstat(str(self.state_dir)).st_mode)
        self.assertEqual(sdir_mode, 0o700)
        sfile = Path(out["state_file"])
        for _ in range(2):
            fmode = stat.S_IMODE(os.lstat(str(sfile)).st_mode)
            self.assertEqual(fmode, 0o600)
        self._write_result("Done marker\nDONE\n")
        done = sd.observe_task(state_dir=self.state_dir, helper_bin=self.helper_bin, runner=runner)
        self.assertEqual(done["status"], "SUCCEEDED")
        self.assertEqual(stat.S_IMODE(os.lstat(str(sfile)).st_mode), 0o600)
        leftovers = [p.name for p in self.state_dir.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_strict_ascii_and_py38_grammar_and_no_semicolons(self):
        module_path = Path(sd.__file__)
        raw = module_path.read_bytes()
        self.assertTrue(raw.decode("utf-8").isascii())
        self.assertNotIn(bytes([59]), raw)
        import ast

        ast.parse(raw.decode("utf-8"), filename=str(module_path), feature_version=(3, 8))

    def test_concurrent_dispatch_calls_invoke_helper_once(self):
        workers = 8
        barrier = threading.Barrier(workers)
        call_lock = threading.Lock()
        dispatch_call_count = 0

        def on_dispatch(_cmd, _kw):
            nonlocal dispatch_call_count
            with call_lock:
                dispatch_call_count += 1
            time.sleep(0.05)
            return _completed({"ok": True, "code": 0, "conv_id": "c_concurrent01"})

        runner = _FakeRunner(on_dispatch=on_dispatch)

        def worker():
            barrier.wait(timeout=10)
            return sd.dispatch_task(
                snapshot_dir=self.snap,
                brief_path=self.brief,
                state_dir=self.state_dir,
                helper_bin=self.helper_bin,
                runner=runner,
                check_conv_status=False,
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(lambda _i: worker(), range(workers)))

        self.assertEqual(dispatch_call_count, 1)
        self.assertEqual(runner.dispatch_count, 1)
        for res in results:
            self.assertNotEqual(res.get("status"), "BLOCKED")
            self.assertEqual(res.get("dispatch_attempts"), 1)
        self.assertEqual(self._state_on_disk()["status"], "RUNNING")
        lock_file = self.state_dir / sd.LOCK_FILENAME
        self.assertTrue(lock_file.is_file())
        self.assertEqual(stat.S_IMODE(os.lstat(str(lock_file)).st_mode), 0o600)

    def test_handoff_dir_fileexists_race_rechecks_lstat_and_fails_closed(self):
        real_mkdir = os.mkdir

        def make_race(setup_kind):
            def fake_mkdir(path, mode=0o777):
                if os.path.basename(str(path)) == "racecase1":
                    p = str(path)
                    if setup_kind == "symlink":
                        real_dir = self.base / "real-target"
                        real_dir.mkdir(exist_ok=True)
                        os.symlink(str(real_dir), p)
                    elif setup_kind == "world_writable":
                        real_mkdir(p, 0o700)
                        os.chmod(p, 0o777)
                    elif setup_kind == "group_writable":
                        real_mkdir(p, 0o700)
                        os.chmod(p, 0o770)
                    else:
                        with open(p, "w", encoding="utf-8") as fh:
                            fh.write("not a dir")
                    raise FileExistsError(17, "File exists", p)
                return real_mkdir(path, mode)

            return fake_mkdir

        for kind in ("symlink", "world_writable", "group_writable", "regular_file"):
            with self.subTest(kind=kind):
                snap_dir = self.base / ("race_snap_" + kind)
                snap_dir.mkdir()
                sdir = self.state_dir / kind
                runner = _FakeRunner()
                with mock.patch("os.mkdir", side_effect=make_race(kind)):
                    out = sd.dispatch_task(
                        snapshot_dir=snap_dir,
                        brief_path=self.brief,
                        state_dir=sdir,
                        helper_bin=self.helper_bin,
                        runner=runner,
                        task_id="racecase1",
                    )
                self.assertEqual(out["status"], "BLOCKED")
                self.assertEqual(out["code"], "invalid_task_dir")
                self.assertFalse(out["ok"])
                self.assertEqual(out["dispatch_attempts"], 0)
                self.assertEqual(runner.dispatch_count, 0)

    @unittest.skipUnless(os.name == "posix", "POSIX permission bits required")
    def test_handoff_dir_fileexists_race_accepts_safe_dir(self):
        real_mkdir = os.mkdir

        def fake_mkdir(path, mode=0o777):
            if os.path.basename(str(path)) == "racecase2":
                real_mkdir(path, 0o700)
                os.chmod(path, 0o700)
                raise FileExistsError(17, "File exists", str(path))
            return real_mkdir(path, mode)

        with mock.patch("os.mkdir", side_effect=fake_mkdir):
            tid, task_dir, result_path, err = sd._prepare_handoff_dir(
                str(self.snap),
                str(self.brief),
                "brief text\n",
                task_id="racecase2",
            )
        self.assertIsNone(err)
        self.assertEqual(tid, "racecase2")
        self.assertTrue(Path(task_dir, "brief.md").is_file())
        self.assertEqual(Path(result_path).name, "result.md")

    def test_public_result_cancelled_shape(self):
        direct = sd._public_result({"status": "CANCELLED", "dispatch_attempts": 1})
        self.assertEqual(direct["status"], "CANCELLED")
        self.assertFalse(direct["ok"])
        self.assertEqual(direct["code"], "cancelled")
        self.assertEqual(direct["dispatch_attempts"], 1)
        self.assertFalse(direct["auto_retried"])

        self.state_dir.mkdir(mode=0o700)
        state_file = self.state_dir / sd.STATE_FILENAME
        state_file.write_text(
            json.dumps(
                {
                    "status": "CANCELLED",
                    "snapshot_dir": str(self.snap),
                    "state_dir": str(self.state_dir),
                    "task_id": "cancelled-task",
                    "dispatch_attempts": 1,
                    "history": ["PREPARED", "SENT", "CANCELLED"],
                }
            ),
            encoding="utf-8",
        )
        os.chmod(str(state_file), 0o600)
        runner = _FakeRunner()
        observed = sd.observe_task(
            state_dir=self.state_dir,
            helper_bin=self.helper_bin,
            runner=runner,
        )
        self.assertEqual(observed["status"], "CANCELLED")
        self.assertFalse(observed["ok"])
        self.assertEqual(observed["code"], "cancelled")
        self.assertEqual(observed["dispatch_attempts"], 1)
        self.assertFalse(observed["auto_retried"])
        self.assertEqual(runner.calls, [])

    def test_corrupt_state_json_blocks_redispatch_fail_closed(self):
        inner_runner = _FakeRunner()
        dispatch_call_count = 0

        def wrapped_runner(cmd, **kwargs):
            nonlocal dispatch_call_count
            if len(cmd) > 1 and cmd[1] == "dispatch":
                dispatch_call_count += 1
            return inner_runner(cmd, **kwargs)

        for label, raw_payload in (
            ("bad_json", b'{"status": "RUNNING", broken'),
            ("non_object_json", b"[1, 2, 3]\n"),
        ):
            with self.subTest(case=label):
                sdir = self.state_dir / label
                sdir.mkdir(parents=True, mode=0o700)
                state_file = sdir / sd.STATE_FILENAME
                state_file.write_bytes(raw_payload)
                os.chmod(str(state_file), 0o600)

                out = sd.dispatch_task(
                    snapshot_dir=self.snap,
                    brief_path=self.brief,
                    state_dir=sdir,
                    helper_bin=self.helper_bin,
                    runner=wrapped_runner,
                )
                self.assertFalse(out["ok"])
                self.assertEqual(out["status"], "MAYBE_SENT")
                self.assertEqual(out["code"], "corrupt_state")
                self.assertEqual(out["dispatch_attempts"], 0)
                self.assertEqual(dispatch_call_count, 0)
                self.assertEqual(inner_runner.dispatch_count, 0)
                self.assertEqual(state_file.read_bytes(), raw_payload)

        # Existing symlink at state.json is unreadable as a safe state file: fail closed too.
        link_sdir = self.state_dir / "symlink_state"
        link_sdir.mkdir(parents=True, mode=0o700)
        decoy = self.base / "decoy-state.json"
        decoy.write_text('{"status": "RUNNING"}', encoding="utf-8")
        os.symlink(str(decoy), str(link_sdir / sd.STATE_FILENAME))
        out_link = sd.dispatch_task(
            snapshot_dir=self.snap,
            brief_path=self.brief,
            state_dir=link_sdir,
            helper_bin=self.helper_bin,
            runner=wrapped_runner,
        )
        self.assertEqual(out_link["status"], "MAYBE_SENT")
        self.assertEqual(out_link["code"], "corrupt_state")
        self.assertEqual(out_link["dispatch_attempts"], 0)
        self.assertEqual(dispatch_call_count, 0)

    def test_lockfile_open_uses_o_cloexec_and_lock_is_reentrant(self):
        real_open = os.open
        seen_flags = []

        def recording_open(path, flags, *args, **kwargs):
            if os.path.basename(str(path)) == sd.LOCK_FILENAME:
                seen_flags.append(flags)
            return real_open(path, flags, *args, **kwargs)

        with mock.patch("os.open", side_effect=recording_open):
            self.state_dir.mkdir(mode=0o700)
            sdir = str(self.state_dir)
            with sd._exclusive_state_lock(sdir):
                with sd._exclusive_state_lock(sdir):
                    pass
                lock_path = os.path.join(sdir, sd.LOCK_FILENAME)
                # Direct write inside the lock must not deadlock either.
                sd._persist_state(
                    {"status": "PREPARED", "history": []}, Path(sdir) / sd.STATE_FILENAME
                )

        self.assertTrue(seen_flags)
        cloexec = getattr(os, "O_CLOEXEC", 0)
        if cloexec:
            for fl in seen_flags:
                self.assertTrue(fl & cloexec)
        self.assertTrue(os.path.isfile(os.path.join(sdir, sd.LOCK_FILENAME)))

    def test_concurrent_transitions_and_observers_keep_valid_locked_state(self):
        runner = _FakeRunner()
        first = sd.dispatch_task(
            snapshot_dir=self.snap,
            brief_path=self.brief,
            state_dir=self.state_dir,
            helper_bin=self.helper_bin,
            runner=runner,
            check_conv_status=False,
        )
        self.assertEqual(first["status"], "RUNNING")
        path = self.state_dir / sd.STATE_FILENAME
        sdir = str(self.state_dir)

        def transition_worker(idx):
            with sd._exclusive_state_lock(sdir):
                cur = sd.load_state(state_dir=sdir)
                self.assertIsNotNone(cur)
                if cur.get("code") == "running":
                    sd._transition(
                        cur,
                        "RUNNING",
                        path,
                        code="running",
                        extra={"worker_marker": idx},
                    )
            return True

        def observe_worker(_idx):
            out = sd.observe_task(
                state_dir=sdir,
                helper_bin=self.helper_bin,
                runner=runner,
                check_conv_status=False,
            )
            return out.get("status") in sd.ALL_STATUSES

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            futs = [pool.submit(transition_worker, i) for i in range(24)]
            futs += [pool.submit(observe_worker, i) for i in range(12)]
            for fut in futs:
                self.assertTrue(fut.result(timeout=15))

        on_disk = self._state_on_disk()
        self.assertEqual(on_disk["status"], "RUNNING")
        self.assertIsInstance(on_disk["history"], list)
        self.assertEqual(on_disk["history"], ["PREPARED", "SENT", "RUNNING"])
        self.assertEqual(runner.dispatch_count, 1)

    @staticmethod
    def _read_json_at(directory):
        return json.loads((Path(directory) / sd.STATE_FILENAME).read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
