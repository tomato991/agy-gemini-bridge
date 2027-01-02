#!/usr/bin/env python3
"""Unit and negative-control tests for gemini_app_backend media and agent contract.

All helper invocations are mocked via ``runner`` (or a local stub script for CLI
tests); no live Gemini.app side effects occur. Python 3.8+ compatible.
"""
from __future__ import annotations

import ast
import contextlib
import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import gemini_app_backend as gab  # noqa: E402

FAKE_SK_SECRET = "sk-" + "A1b2C3d4E5f6" * 4

GUARANTEED_RECEIPT_KEYS = (
    "ok",
    "status",
    "code",
    "error",
    "task_id",
    "backend",
    "capability",
    "submitted",
    "dry_run",
    "auto_retried",
    "redaction_count",
    "prompt_sha256",
    "nonce",
    "snapshot_id",
    "snapshot_manifest_sha256",
    "local_artifact_path",
    "artifact_sha256",
)


def _completed(cmd, payload, returncode=0):
    return subprocess.CompletedProcess(cmd, returncode, stdout=json.dumps(payload), stderr="")


def _flag_value(argv, flag):
    idx = argv.index(flag)
    return argv[idx + 1]


class TestGeminiMediaAndAgentContract(unittest.TestCase):
    def setUp(self):
        self._tmp_ctx = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp_ctx.name)
        self.state_dir = self.base / "state"
        self.mounts_root = self.base / "mounts"
        self.manifests_root = self.base / "manifests"
        self.helper_bin = self.base / "fake-gemini-helper"
        self.helper_bin.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
        os.chmod(str(self.helper_bin), 0o755)
        self.proj = self.base / "project"
        self.proj.mkdir()

    def tearDown(self):
        self._tmp_ctx.cleanup()

    def _receipt_path(self, task_id, state_dir=None):
        sdir = state_dir if state_dir is not None else self.state_dir
        return Path(sdir) / "media_agent_receipts" / "{}.json".format(task_id)

    def _assert_base_receipt(self, res):
        for key in GUARANTEED_RECEIPT_KEYS:
            self.assertIn(key, res, "missing receipt key {} in {}".format(key, res))
        self.assertEqual(res["backend"], "gemini_app_native")
        self.assertIs(res["auto_retried"], False)
        self.assertIsNone(res["local_artifact_path"])
        self.assertIsNone(res["artifact_sha256"])

    def test_image_dry_run_default_never_submits_or_writes_receipt(self):
        task_id = "img-dry-01"
        calls = []
        prompts = []

        def fake_runner(cmd, **kwargs):
            calls.append(list(cmd))
            pf = _flag_value(cmd, "--prompt-file")
            prompts.append(Path(pf).read_text(encoding="utf-8"))
            return _completed(cmd, {"ok": True, "status": "dry_run", "submitted": False})

        res = gab.run_gemini_app_image(
            "Draw a calm mountain lake at sunrise",
            submit=False,
            timeout_sec=45.0,
            project_dir=self.proj,
            task_id=task_id,
            helper_bin=self.helper_bin,
            state_dir=self.state_dir,
            platform_name="darwin",
            env={},
            runner=fake_runner,
        )
        self._assert_base_receipt(res)
        self.assertEqual(res["status"], "DRY_RUN")
        self.assertIs(res["submitted"], False)
        self.assertIs(res["dry_run"], True)
        for cmd in calls:
            self.assertEqual(cmd[0], str(self.helper_bin))
            self.assertEqual(cmd[1], "image-gen")
            self.assertIn("--prompt-file", cmd)
            self.assertNotIn("--submit", cmd)
            self.assertNotIn("--allow-focus", cmd)
            self.assertEqual(_flag_value(cmd, "--timeout"), str(float(45.0)))
        self.assertFalse(self._receipt_path(task_id).exists())

    def test_image_submit_redacts_secrets_and_writes_0600_receipt(self):
        task_id = "img-submit-01"
        calls = []
        prompts = []

        def fake_runner(cmd, **kwargs):
            calls.append(list(cmd))
            pf = _flag_value(cmd, "--prompt-file")
            prompts.append(Path(pf).read_text(encoding="utf-8"))
            return _completed(cmd, {"ok": True, "status": "submitted", "submitted": True})

        res = gab.run_gemini_app_image(
            "Create an icon with API key {} embedded nowhere".format(FAKE_SK_SECRET),
            submit=True,
            allow_focus=True,
            task_id=task_id,
            helper_bin=self.helper_bin,
            state_dir=self.state_dir,
            platform_name="darwin",
            env={},
            runner=fake_runner,
        )
        self._assert_base_receipt(res)
        self.assertEqual(res["status"], "SUBMITTED")
        self.assertIs(res["submitted"], True)
        self.assertGreaterEqual(res["redaction_count"], 1)
        self.assertEqual(len(calls), 1)
        cmd = calls[0]
        self.assertEqual(cmd[0], str(self.helper_bin))
        self.assertEqual(cmd[1], "image-gen")
        self.assertIn("--submit", cmd)
        self.assertIn("--allow-focus", cmd)
        self.assertNotIn(FAKE_SK_SECRET, prompts[0])
        self.assertEqual(_flag_value(cmd, "--prompt-file"), cmd[cmd.index("--prompt-file") + 1])

        rpath = self._receipt_path(task_id)
        self.assertTrue(rpath.is_file())
        self.assertFalse(rpath.is_symlink())
        self.assertEqual(stat.S_IMODE(os.lstat(str(rpath)).st_mode), 0o600)
        rdir = rpath.parent
        self.assertEqual(stat.S_IMODE(os.lstat(str(rdir)).st_mode), 0o700)
        on_disk = json.loads(rpath.read_text(encoding="utf-8"))
        self.assertEqual(on_disk["task_id"], task_id)
        self.assertEqual(on_disk["status"], "SUBMITTED")
        self.assertIsNone(on_disk["local_artifact_path"])
        self.assertIs(on_disk["auto_retried"], False)
        self.assertNotIn(FAKE_SK_SECRET, rpath.read_text(encoding="utf-8"))

    def test_image_timeout_post_submit_returns_maybe_sent_zero_retry(self):
        task_id = "img-timeout-01"
        calls = []

        def fake_runner(cmd, **kwargs):
            calls.append(list(cmd))
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout"))

        res = gab.run_gemini_app_image(
            "Render a poster",
            submit=True,
            task_id=task_id,
            helper_bin=self.helper_bin,
            state_dir=self.state_dir,
            platform_name="darwin",
            env={},
            runner=fake_runner,
        )
        self._assert_base_receipt(res)
        self.assertEqual(len(calls), 1)
        self.assertEqual(res["status"], "MAYBE_SENT")
        self.assertIs(res["submitted"], True)
        self.assertIs(res["auto_retried"], False)

        rpath = self._receipt_path(task_id)
        self.assertTrue(rpath.is_file())
        self.assertEqual(stat.S_IMODE(os.lstat(str(rpath)).st_mode), 0o600)
        on_disk = json.loads(rpath.read_text(encoding="utf-8"))
        self.assertEqual(on_disk["status"], "MAYBE_SENT")
        self.assertIs(on_disk["auto_retried"], False)

    def test_image_dialog_and_ambiguous_window_blocked(self):
        for idx, swift_status in enumerate(("blocked_by_dialog", "ambiguous_window")):
            with self.subTest(swift_status=swift_status):
                calls = []

                def fake_runner(cmd, **kwargs):
                    calls.append(list(cmd))
                    return _completed(
                        cmd,
                        {
                            "ok": False,
                            "status": swift_status,
                            "code": swift_status,
                            "error": "swift reported {}".format(swift_status),
                        },
                        returncode=2,
                    )

                res = gab.run_gemini_app_image(
                    "Draw a lighthouse",
                    submit=True,
                    task_id="img-blocked-{}".format(idx),
                    helper_bin=self.helper_bin,
                    state_dir=self.state_dir,
                    platform_name="darwin",
                    env={},
                    runner=fake_runner,
                )
                self._assert_base_receipt(res)
                self.assertIs(res["ok"], False)
                self.assertEqual(res["status"], "BLOCKED")
                self.assertEqual(res["code"], swift_status)
                self.assertEqual(len(calls), 1)

    def test_video_invalid_format_and_aspect_rejected(self):
        bad_cases = [
            {"video_format": "avi", "aspect": "16:9"},
            {"video_format": "mp4", "aspect": "16:9"},
            {"video_format": "video", "aspect": "4:3"},
            {"video_format": "video", "aspect": "1:1"},
        ]
        for idx, params in enumerate(bad_cases):
            with self.subTest(**params):
                calls = []

                def fake_runner(cmd, **kwargs):
                    calls.append(list(cmd))
                    return _completed(cmd, {"ok": True, "status": "submitted"})

                res = gab.run_gemini_app_video(
                    "Generate a short clip",
                    submit=True,
                    task_id="vid-bad-{}".format(idx),
                    helper_bin=self.helper_bin,
                    state_dir=self.state_dir,
                    platform_name="darwin",
                    env={},
                    runner=fake_runner,
                    **params
                )
                self.assertIs(res["ok"], False)
                self.assertEqual(res["status"], "BLOCKED")
                self.assertEqual(calls, [])

    def test_video_dry_run_and_submit_not_submittable_and_gif(self):
        calls = []

        def fake_runner(cmd, **kwargs):
            calls.append(list(cmd))
            return _completed(cmd, {"ok": True, "status": "dry_run", "submitted": False})

        dry = gab.run_gemini_app_video(
            "Animate a paper boat",
            video_format="gif",
            aspect="9:16",
            submit=False,
            task_id="vid-gif-dry",
            helper_bin=self.helper_bin,
            state_dir=self.state_dir,
            platform_name="darwin",
            env={},
            runner=fake_runner,
        )
        self.assertEqual(dry["status"], "DRY_RUN")
        self.assertEqual(len(calls), 1)
        cmd = calls[0]
        self.assertEqual(cmd[1], "video-gen")
        self.assertEqual(_flag_value(cmd, "--format"), "gif")
        self.assertEqual(_flag_value(cmd, "--aspect"), "9:16")
        self.assertNotIn("--submit", cmd)

        def not_submittable_runner(cmd, **kwargs):
            return _completed(
                cmd,
                {"ok": False, "status": "not_submittable", "code": "not_submittable", "error": "UI missing"},
                returncode=2,
            )

        ns = gab.run_gemini_app_video(
            "Animate a paper boat",
            video_format="gif",
            aspect="9:16",
            submit=True,
            task_id="vid-not-submittable",
            helper_bin=self.helper_bin,
            state_dir=self.state_dir,
            platform_name="darwin",
            env={},
            runner=not_submittable_runner,
        )
        self.assertIs(ns["ok"], False)
        self.assertEqual(ns["status"], "BLOCKED")
        self.assertIs(ns["auto_retried"], False)

        rendered_cmds = []

        def rendered_runner(cmd, **kwargs):
            rendered_cmds.append(list(cmd))
            return _completed(cmd, {"ok": True, "status": "rendered", "submitted": False})

        rend = gab.run_gemini_app_video(
            "Render a city timelapse",
            video_format="video",
            aspect="16:9",
            submit=True,
            task_id="vid-rendered",
            helper_bin=self.helper_bin,
            state_dir=self.state_dir,
            platform_name="darwin",
            env={},
            runner=rendered_runner,
        )
        self.assertEqual(rend["status"], "RENDERED")
        self.assertIsNone(rend["local_artifact_path"])
        self.assertIsNone(rend["artifact_sha256"])
        rcmd = rendered_cmds[0]
        self.assertEqual(_flag_value(rcmd, "--format"), "video")
        self.assertEqual(_flag_value(rcmd, "--aspect"), "16:9")

    def test_agent_blocks_airgap_and_non_readonly_and_at_mentions(self):
        (self.proj / ".agy-bridge-policy.toml").write_text("airgap = true\n", encoding="utf-8")
        (self.proj / "notes.txt").write_text("clean project notes\n", encoding="utf-8")

        calls = []

        def fake_runner(cmd, **kwargs):
            calls.append(list(cmd))
            return _completed(cmd, {"ok": True, "status": "submitted", "submitted": True})

        def run_agent(brief, **overrides):
            kwargs = dict(
                mode="readonly",
                submit=True,
                task_id="agent-neg-{}".format(len(calls)),
                mounts_root=self.mounts_root,
                manifests_root=self.manifests_root,
                helper_bin=self.helper_bin,
                state_dir=self.state_dir,
                platform_name="darwin",
                env={},
                runner=fake_runner,
            )
            kwargs.update(overrides)
            return gab.run_gemini_app_agent(brief, self.proj, **kwargs)

        r_airgap = run_agent("Summarize the repo")
        self.assertIs(r_airgap["ok"], False)
        self.assertEqual(r_airgap["status"], "BLOCKED")
        self.assertEqual(calls, [])

        # Remove airgap file for remaining negative checks.
        (self.proj / ".agy-bridge-policy.toml").unlink()

        r_mode = run_agent("Summarize the repo", mode="write")
        self.assertIs(r_mode["ok"], False)
        self.assertEqual(r_mode["status"], "BLOCKED")
        self.assertEqual(r_mode["code"], "unsupported_agent_mode")
        self.assertEqual(calls, [])

        for prompt, conns in (
            ("Please ask @google_drive for the doc", ()),
            ("Please ask ＠google_drive for the doc", ()),
            ("Check this bare @ symbol in text", ("google_drive",)),
        ):
            r_at = run_agent(prompt, connectors=conns)
            self.assertIs(r_at["ok"], False, prompt)
            self.assertEqual(r_at["status"], "BLOCKED", prompt)
            self.assertEqual(r_at["code"], "unauthorized_at_mention", prompt)
            self.assertEqual(calls, [])

        r_conn = run_agent("Summarize the repo", connectors=("bad connector!",))
        self.assertIs(r_conn["ok"], False)
        self.assertEqual(r_conn["status"], "BLOCKED")
        self.assertEqual(r_conn["code"], "invalid_connector")
        self.assertEqual(calls, [])

        ok_res = run_agent("Please summarize what @google_drive can access", connectors=("google_drive",))
        self._assert_base_receipt(ok_res)
        self.assertIs(ok_res["ok"], True)
        self.assertEqual(len(calls), 1)
        cmd = calls[0]
        self.assertEqual(cmd[1], "agent-send")
        self.assertIn("--connector", cmd)
        conn_values = [cmd[i + 1] for i, tok in enumerate(cmd[:-1]) if tok == "--connector"]
        self.assertIn("google_drive", conn_values)

    def test_agent_dry_run_creates_no_snapshot_and_submit_creates_sanitized_snapshot(self):
        (self.proj / "app.py").write_text("print('hello world')\n", encoding="utf-8")
        (self.proj / ".env").write_text("API_KEY={}\n".format(FAKE_SK_SECRET), encoding="utf-8")
        (self.proj / "leak.txt").write_text("token = {}\n".format(FAKE_SK_SECRET), encoding="utf-8")
        # Remove any @-mention ambiguity in brief text.
        brief = "Inspect this project in readonly mode"

        dry_calls = []

        def dry_runner(cmd, **kwargs):
            dry_calls.append(list(cmd))
            return _completed(cmd, {"ok": True, "status": "dry_run", "submitted": False})

        task_dry = "agent-dry-snap"
        dry = gab.run_gemini_app_agent(
            brief,
            self.proj,
            mode="readonly",
            submit=False,
            task_id=task_dry,
            mounts_root=self.mounts_root,
            manifests_root=self.manifests_root,
            helper_bin=self.helper_bin,
            state_dir=self.state_dir,
            platform_name="darwin",
            env={},
            runner=dry_runner,
        )
        self.assertEqual(dry["status"], "DRY_RUN")
        self.assertFalse(self.mounts_root.exists() and any(self.mounts_root.iterdir()))

        sub_calls = []
        sub_prompts = []

        def sub_runner(cmd, **kwargs):
            sub_calls.append(list(cmd))
            pf = _flag_value(cmd, "--prompt-file")
            sub_prompts.append(Path(pf).read_text(encoding="utf-8"))
            # Snapshot must already exist while helper is invoked, without .env.
            snap_files = list(self.mounts_root.rglob("*")) if self.mounts_root.exists() else []
            self.assertFalse(any(p.name == ".env" for p in snap_files), ".env leaked into snapshot")
            return _completed(cmd, {"ok": True, "status": "submitted", "submitted": True})

        task_sub = "agent-submit-snap"
        sub = gab.run_gemini_app_agent(
            brief,
            self.proj,
            mode="readonly",
            submit=True,
            task_id=task_sub,
            mounts_root=self.mounts_root,
            manifests_root=self.manifests_root,
            helper_bin=self.helper_bin,
            state_dir=self.state_dir,
            platform_name="darwin",
            env={},
            runner=sub_runner,
        )
        self._assert_base_receipt(sub)
        self.assertEqual(len(sub_calls), 1)
        cmd = sub_calls[0]
        self.assertEqual(cmd[0], str(self.helper_bin))
        self.assertEqual(cmd[1], "agent-send")
        self.assertIn("--submit", cmd)
        self.assertEqual(_flag_value(cmd, "--nonce"), sub["nonce"])

        self.assertTrue(sub["snapshot_id"])
        self.assertTrue(sub["snapshot_manifest_sha256"])
        self.assertTrue(self.mounts_root.is_dir())
        self.assertTrue(any(p.is_dir() for p in self.mounts_root.iterdir()))

        all_snap_files = [p for p in self.mounts_root.rglob("*") if p.is_file()]
        self.assertFalse(any(p.name == ".env" for p in all_snap_files))
        self.assertTrue(any(p.name == "app.py" for p in all_snap_files))
        for fp in all_snap_files:
            try:
                txt = fp.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            self.assertNotIn(FAKE_SK_SECRET, txt)
            self.assertNotIn("CANARY", txt)
        self.assertTrue(sub_prompts)
        self.assertIn("[agy-task:{}:{}]".format(task_sub, sub["nonce"]), sub_prompts[0])
        self.assertNotIn(FAKE_SK_SECRET, sub_prompts[0])

    def test_agent_status_correlated_ambiguous_not_found_and_unsafe_receipt(self):
        (self.proj / "readme.txt").write_text("status project\n", encoding="utf-8")
        task_id = "agent-status-01"

        def submit_runner(cmd, **kwargs):
            return _completed(cmd, {"ok": True, "status": "submitted", "submitted": True})

        created = gab.run_gemini_app_agent(
            "Inspect the repository",
            self.proj,
            mode="readonly",
            submit=True,
            task_id=task_id,
            mounts_root=self.mounts_root,
            manifests_root=self.manifests_root,
            helper_bin=self.helper_bin,
            state_dir=self.state_dir,
            platform_name="darwin",
            env={},
            runner=submit_runner,
        )
        self.assertIs(created["ok"], True)
        nonce = created["nonce"]
        rpath = self._receipt_path(task_id)
        self.assertTrue(rpath.is_file())

        def make_status_runner(payload, calls_list):
            def status_runner(cmd, **kwargs):
                calls_list.append(list(cmd))
                return _completed(cmd, payload)
            return status_runner

        # 1. matched
        m_calls = []
        m_res = gab.get_gemini_app_agent_status(
            task_id,
            helper_bin=self.helper_bin,
            state_dir=self.state_dir,
            platform_name="darwin",
            env={},
            runner=make_status_runner(
                {
                    "ok": True,
                    "status": "ok",
                    "nonce_match_state": "matched",
                    "presence": "\u5fd9",
                    "is_running": True,
                },
                m_calls,
            ),
        )
        self.assertIs(m_res["correlated"], True)
        self.assertEqual(m_res["live_presence"], "\u5fd9")
        self.assertIs(m_res["is_running"], True)
        self.assertEqual(len(m_calls), 1)
        m_cmd = m_calls[0]
        self.assertEqual(m_cmd[0], str(self.helper_bin))
        self.assertEqual(m_cmd[1], "agent-status")
        self.assertEqual(_flag_value(m_cmd, "--nonce"), nonce)

        # 2. ambiguous
        amb_calls = []
        amb = gab.get_gemini_app_agent_status(
            task_id,
            helper_bin=self.helper_bin,
            state_dir=self.state_dir,
            platform_name="darwin",
            env={},
            runner=make_status_runner(
                {"ok": True, "status": "ok", "nonce_match_state": "ambiguous", "code": "ambiguous_nonce_match"},
                amb_calls,
            ),
        )
        self.assertIs(amb["ok"], False)
        self.assertEqual(amb["status"], "UNKNOWN")
        self.assertIs(amb["correlated"], False)
        self.assertEqual(amb["code"], "ambiguous_nonce_match")
        self.assertEqual(len(amb_calls), 1)

        # 3. not_found
        nf_calls = []
        nf = gab.get_gemini_app_agent_status(
            task_id,
            helper_bin=self.helper_bin,
            state_dir=self.state_dir,
            platform_name="darwin",
            env={},
            runner=make_status_runner(
                {
                    "ok": True,
                    "status": "ok",
                    "nonce_match_state": "not_found",
                    "live_state": "not_visible_in_active_view",
                },
                nf_calls,
            ),
        )
        self.assertIs(nf["correlated"], False)
        self.assertEqual(nf["live_state"], "not_visible_in_active_view")
        self.assertEqual(len(nf_calls), 1)

        # 4a. symlink receipt -> never invokes runner
        symlink_calls = []
        backup = self.base / "receipt-backup.json"
        os.replace(str(rpath), str(backup))
        os.symlink(str(backup), str(rpath))
        try:
            s_res = gab.get_gemini_app_agent_status(
                task_id,
                helper_bin=self.helper_bin,
                state_dir=self.state_dir,
                platform_name="darwin",
                env={},
                runner=make_status_runner({"ok": True, "nonce_match_state": "matched"}, symlink_calls),
            )
            self.assertIs(s_res["ok"], False)
            self.assertEqual(s_res["status"], "UNKNOWN")
            self.assertEqual(symlink_calls, [])
        finally:
            rpath.unlink()
            os.replace(str(backup), str(rpath))

        # 4b. world-readable 0o644 receipt -> never invokes runner
        mode_calls = []
        os.chmod(str(rpath), 0o644)
        try:
            m_bad = gab.get_gemini_app_agent_status(
                task_id,
                helper_bin=self.helper_bin,
                state_dir=self.state_dir,
                platform_name="darwin",
                env={},
                runner=make_status_runner({"ok": True, "nonce_match_state": "matched"}, mode_calls),
            )
            self.assertIs(m_bad["ok"], False)
            self.assertEqual(m_bad["status"], "UNKNOWN")
            self.assertEqual(mode_calls, [])
        finally:
            os.chmod(str(rpath), 0o600)

        # 4c. missing receipt -> never invokes runner
        miss_calls = []
        missing_res = gab.get_gemini_app_agent_status(
            "nonexistent-task-id-999",
            helper_bin=self.helper_bin,
            state_dir=self.state_dir,
            platform_name="darwin",
            env={},
            runner=make_status_runner({"ok": True, "nonce_match_state": "matched"}, miss_calls),
        )
        self.assertIs(missing_res["ok"], False)
        self.assertEqual(missing_res["status"], "UNKNOWN")
        self.assertEqual(miss_calls, [])

    def test_agent_unverified_nonce_downgrades_rendered_and_wrong_task_negative_control(self):
        def run_agent(task_id, payload):
            def fake_runner(cmd, **kwargs):
                return _completed(cmd, payload)

            return gab.run_gemini_app_agent(
                "Inspect the repository",
                self.proj,
                mode="readonly",
                submit=True,
                task_id=task_id,
                mounts_root=self.mounts_root,
                manifests_root=self.manifests_root,
                helper_bin=self.helper_bin,
                state_dir=self.state_dir,
                platform_name="darwin",
                env={},
                runner=fake_runner,
            )

        res = run_agent(
            "agent-nonce-unverified",
            {"ok": True, "status": "rendered", "submitted": True, "nonce_found": False},
        )
        self.assertEqual(res["status"], "SUBMITTED")
        self.assertEqual(res["code"], "unverified_task_identity")
        self.assertIs(res["auto_retried"], False)
        self.assertIs(res["os_sandbox"], False)
        self.assertEqual(res["connectors_allowed"], [])

        verified = run_agent(
            "agent-nonce-verified",
            {"ok": True, "status": "rendered", "submitted": True, "nonce_found": True},
        )
        self.assertEqual(verified["status"], "RENDERED")

        seeded = run_agent("task-a", {"ok": True, "status": "submitted", "submitted": True})
        self.assertIs(seeded["ok"], True)
        self.assertTrue(self._receipt_path("task-a").is_file())

        def wrong_task_runner(cmd, **kwargs):
            return _completed(
                cmd,
                {"ok": True, "status": "ok", "nonce_match_state": "not_found", "is_running": True},
            )

        st = gab.get_gemini_app_agent_status(
            "task-a",
            helper_bin=self.helper_bin,
            state_dir=self.state_dir,
            platform_name="darwin",
            env={},
            runner=wrong_task_runner,
        )
        self.assertIs(st["correlated"], False)
        self.assertEqual(st["code"], "nonce_not_visible")

    def test_nested_helper_payload_redacts_secrets_and_forwards_policy(self):
        secret = "sk-abcdefghijklmnopqrstuvwxyz1234567890"
        task_id = "agent-nested-redact"

        def nested_runner(cmd, **kwargs):
            return _completed(
                cmd,
                {
                    "ok": True,
                    "status": "submitted",
                    "submitted": True,
                    "meta": {"nested": [secret]},
                },
            )

        res = gab.run_gemini_app_agent(
            "Inspect the repository",
            self.proj,
            mode="readonly",
            submit=True,
            task_id=task_id,
            mounts_root=self.mounts_root,
            manifests_root=self.manifests_root,
            helper_bin=self.helper_bin,
            state_dir=self.state_dir,
            platform_name="darwin",
            env={},
            runner=nested_runner,
        )
        self.assertIs(res["ok"], True)
        rpath = self._receipt_path(task_id)
        self.assertTrue(rpath.is_file())
        self.assertNotIn(secret, rpath.read_text(encoding="utf-8"))

        policy_calls = []

        def policy_runner(cmd, **kwargs):
            policy_calls.append(list(cmd))
            return _completed(cmd, {"ok": True, "status": "submitted", "submitted": True})

        blocked = gab.run_gemini_app_agent(
            "Inspect the repository",
            self.proj,
            mode="readonly",
            submit=True,
            task_id="agent-remote-blocked",
            mounts_root=self.mounts_root,
            manifests_root=self.manifests_root,
            helper_bin=self.helper_bin,
            state_dir=self.state_dir,
            platform_name="darwin",
            env={},
            remotes_override=("git@gitlab.wd.in:pnc/repo.git",),
            runner=policy_runner,
        )
        self.assertIs(blocked["ok"], False)
        self.assertEqual(blocked["status"], "BLOCKED")
        self.assertEqual(policy_calls, [])

    def test_reusing_task_id_preserves_original_receipt(self):
        task_id = "dup-1"
        (self.proj / "dup_notes.txt").write_text("duplicate task regression notes\n", encoding="utf-8")
        calls = []

        def submit_runner(cmd, **kwargs):
            calls.append(list(cmd))
            return _completed(cmd, {"ok": True, "status": "submitted", "submitted": True})

        first = gab.run_gemini_app_agent(
            "Inspect the repository for duplicate task_id regression",
            self.proj,
            mode="readonly",
            submit=True,
            task_id=task_id,
            mounts_root=self.mounts_root,
            manifests_root=self.manifests_root,
            helper_bin=self.helper_bin,
            state_dir=self.state_dir,
            platform_name="darwin",
            env={},
            runner=submit_runner,
        )
        self.assertIs(first["ok"], True)
        self.assertEqual(first["status"], "SUBMITTED")
        rpath = self._receipt_path(task_id)
        self.assertTrue(rpath.is_file())
        original_nonce = first["nonce"]
        original_bytes = rpath.read_bytes()
        self.assertEqual(json.loads(original_bytes.decode("utf-8"))["nonce"], original_nonce)

        # Different brief with the same task_id: blocked as task_id_exists, never re-dispatched.
        second = gab.run_gemini_app_agent(
            "A completely different brief that must never be dispatched",
            self.proj,
            mode="readonly",
            submit=True,
            task_id=task_id,
            mounts_root=self.mounts_root,
            manifests_root=self.manifests_root,
            helper_bin=self.helper_bin,
            state_dir=self.state_dir,
            platform_name="darwin",
            env={},
            runner=submit_runner,
        )
        self.assertIs(second["ok"], False)
        self.assertEqual(second["status"], "BLOCKED")
        self.assertEqual(second["code"], "task_id_exists")
        self.assertEqual(rpath.read_bytes(), original_bytes)
        self.assertEqual(len(calls), 1)

        # Duplicate task_id takes precedence over airgap blocking and still preserves receipt.
        airgap_proj = self.base / "airgap_project"
        airgap_proj.mkdir()
        (airgap_proj / ".agy-bridge-policy.toml").write_text("airgap = true\n", encoding="utf-8")
        airgap_dup = gab.run_gemini_app_image(
            "airgap duplicate attempt",
            submit=True,
            project_dir=airgap_proj,
            task_id=task_id,
            helper_bin=self.helper_bin,
            state_dir=self.state_dir,
            platform_name="darwin",
            env={},
            runner=submit_runner,
        )
        self.assertIs(airgap_dup["ok"], False)
        self.assertEqual(airgap_dup["status"], "BLOCKED")
        self.assertEqual(airgap_dup["code"], "task_id_exists")
        self.assertEqual(rpath.read_bytes(), original_bytes)
        self.assertEqual(len(calls), 1)

        # Snapshot manifest for task_id already exists: still task_id_exists, never manifest_exists overwrite.
        manifest_path = self.manifests_root / "{}.json".format(task_id)
        self.assertTrue(manifest_path.is_file())
        manifest_dup = gab.run_gemini_app_agent(
            "Retry after snapshot manifest exists",
            self.proj,
            mode="readonly",
            submit=True,
            task_id=task_id,
            mounts_root=self.mounts_root,
            manifests_root=self.manifests_root,
            helper_bin=self.helper_bin,
            state_dir=self.state_dir,
            platform_name="darwin",
            env={},
            runner=submit_runner,
        )
        self.assertIs(manifest_dup["ok"], False)
        self.assertEqual(manifest_dup["status"], "BLOCKED")
        self.assertEqual(manifest_dup["code"], "task_id_exists")
        self.assertEqual(rpath.read_bytes(), original_bytes)
        self.assertEqual(json.loads(rpath.read_text(encoding="utf-8"))["nonce"], original_nonce)
        self.assertEqual(len(calls), 1)

    def test_killed_helper_submit_returns_maybe_sent(self):
        task_id = "agent-killed-maybe-sent"
        calls = []

        def killed_runner(cmd, **kwargs):
            calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, -9, stdout="", stderr="killed")

        res = gab.run_gemini_app_agent(
            "Inspect repository before helper gets killed",
            self.proj,
            mode="readonly",
            submit=True,
            task_id=task_id,
            mounts_root=self.mounts_root,
            manifests_root=self.manifests_root,
            helper_bin=self.helper_bin,
            state_dir=self.state_dir,
            platform_name="darwin",
            env={},
            runner=killed_runner,
        )
        self.assertIs(res["ok"], False)
        self.assertEqual(res["status"], "MAYBE_SENT")
        self.assertIs(res["submitted"], True)
        self.assertIs(res["auto_retried"], False)
        self.assertEqual(len(calls), 1)
        rpath = self._receipt_path(task_id)
        self.assertTrue(rpath.is_file())
        persisted = json.loads(rpath.read_text(encoding="utf-8"))
        self.assertEqual(persisted["status"], "MAYBE_SENT")
        self.assertIs(persisted["submitted"], True)

    def test_non_macos_and_recursion_and_unsafe_brief_cli(self):
        calls = []

        def fake_runner(cmd, **kwargs):
            calls.append(list(cmd))
            return _completed(cmd, {"ok": True, "status": "submitted"})

        for res in (
            gab.run_gemini_app_image(
                "img", helper_bin=self.helper_bin, state_dir=self.state_dir, platform_name="linux", env={}, runner=fake_runner
            ),
            gab.run_gemini_app_video(
                "vid", helper_bin=self.helper_bin, state_dir=self.state_dir, platform_name="linux", env={}, runner=fake_runner
            ),
            gab.run_gemini_app_agent(
                "agt", self.proj, helper_bin=self.helper_bin, state_dir=self.state_dir,
                mounts_root=self.mounts_root, manifests_root=self.manifests_root,
                platform_name="linux", env={}, runner=fake_runner,
            ),
        ):
            self.assertIs(res["ok"], False)
            self.assertEqual(res["status"], "BLOCKED")
            self.assertEqual(res["code"], "unsupported_platform")
        st_linux = gab.get_gemini_app_agent_status(
            "any-task", helper_bin=self.helper_bin, state_dir=self.state_dir,
            platform_name="linux", env={}, runner=fake_runner,
        )
        self.assertIs(st_linux["ok"], False)
        self.assertEqual(st_linux["status"], "BLOCKED")
        self.assertEqual(calls, [])

        rec_calls = []

        def rec_runner(cmd, **kwargs):
            rec_calls.append(list(cmd))
            return _completed(cmd, {"ok": True, "status": "submitted"})

        rec_env = {"AGY_BRIDGE_DEPTH": "1"}
        for res in (
            gab.run_gemini_app_image(
                "img", submit=True, helper_bin=self.helper_bin, state_dir=self.state_dir,
                platform_name="darwin", env=rec_env, runner=rec_runner,
            ),
            gab.run_gemini_app_video(
                "vid", submit=True, helper_bin=self.helper_bin, state_dir=self.state_dir,
                platform_name="darwin", env=rec_env, runner=rec_runner,
            ),
            gab.run_gemini_app_agent(
                "agt", self.proj, submit=True, helper_bin=self.helper_bin, state_dir=self.state_dir,
                mounts_root=self.mounts_root, manifests_root=self.manifests_root,
                platform_name="darwin", env=rec_env, runner=rec_runner,
            ),
        ):
            self.assertIs(res["ok"], False)
            self.assertEqual(res["status"], "BLOCKED")
        self.assertEqual(rec_calls, [])

        # CLI symlink brief file -> rc 2 and unsafe_brief_file
        real_brief = self.base / "real_brief.txt"
        real_brief.write_text("legitimate brief", encoding="utf-8")
        sym_brief = self.base / "symlink_brief.txt"
        os.symlink(str(real_brief), str(sym_brief))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = gab.cli_main(
                [
                    "image",
                    "--brief", str(sym_brief),
                    "--ext-helper-bin", str(self.helper_bin),
                    "--state-dir", str(self.state_dir),
                ]
            )
        self.assertEqual(rc, 2)
        cli_out = json.loads(buf.getvalue())
        self.assertEqual(cli_out.get("code"), "unsafe_brief_file")

        # Static zero-implicit-gflow-fallback check on subprocess calls.
        src_path = REPO_ROOT / "gemini_app_backend.py"
        source = src_path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        subprocess_funcs = {"run", "Popen", "call", "check_call", "check_output"}
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            is_subprocess_call = (
                isinstance(fn, ast.Attribute)
                and fn.attr in subprocess_funcs
                and isinstance(fn.value, ast.Name)
                and fn.value.id == "subprocess"
            )
            if not is_subprocess_call:
                continue
            for sub in ast.walk(node):
                if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                    self.assertNotIn("gflow", sub.value.lower())
        self.assertIsNone(
            re.search(r"subprocess\.(?:run|Popen|call|check_call|check_output)\s*\([^\n]*gflow", source)
        )

    def test_cli_subcommands_image_video_agent_status(self):
        log_path = self.base / "stub-argv.jsonl"
        stub_bin = self.base / "stub-ext-helper.py"
        stub_src = (
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "with open({log!r}, 'a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps(sys.argv) + '\\n')\n"
            "sub = sys.argv[1] if len(sys.argv) > 1 else ''\n"
            "if sub == 'agent-status':\n"
            "    out = {{'ok': True, 'status': 'ok', 'nonce_match_state': 'matched', "
            "'presence': '\u5fd9', 'is_running': True}}\n"
            "elif '--submit' in sys.argv:\n"
            "    out = {{'ok': True, 'status': 'submitted', 'submitted': True}}\n"
            "else:\n"
            "    out = {{'ok': True, 'status': 'dry_run', 'submitted': False}}\n"
            "print(json.dumps(out))\n"
        ).format(log=str(log_path))
        stub_bin.write_text(stub_src, encoding="utf-8")
        os.chmod(str(stub_bin), 0o755)

        brief_file = self.base / "cli_brief.txt"
        brief_file.write_text("Create a clean geometric wallpaper\n", encoding="utf-8")
        agent_brief_file = self.base / "cli_agent_brief.txt"
        agent_brief_file.write_text("Summarize @google_drive context\n", encoding="utf-8")
        (self.proj / "cli.txt").write_text("hello\n", encoding="utf-8")

        def invoke(argv):
            out_buf = io.StringIO()
            with mock.patch.object(gab.sys, "platform", "darwin"):
                with contextlib.redirect_stdout(out_buf):
                    rc = gab.cli_main(argv)
            return rc, json.loads(out_buf.getvalue())

        rc_img, res_img = invoke(
            [
                "image",
                "--brief", str(brief_file),
                "--task-id", "cli-img-01",
                "--submit",
                "--timeout", "30",
                "--ext-helper-bin", str(stub_bin),
                "--state-dir", str(self.state_dir),
            ]
        )
        self.assertEqual(rc_img, 0, res_img)
        self.assertEqual(res_img["status"], "SUBMITTED")
        self.assertEqual(res_img["backend"], "gemini_app_native")
        self.assertTrue(self._receipt_path("cli-img-01").is_file())

        rc_vid, res_vid = invoke(
            [
                "video",
                "--brief", str(brief_file),
                "--format", "gif",
                "--aspect", "9:16",
                "--task-id", "cli-vid-01",
                "--ext-helper-bin", str(stub_bin),
                "--state-dir", str(self.state_dir),
            ]
        )
        self.assertEqual(rc_vid, 0, res_vid)
        self.assertEqual(res_vid["backend"], "gemini_app_native")

        rc_ag, res_ag = invoke(
            [
                "agent",
                "--brief", str(agent_brief_file),
                "--project", str(self.proj),
                "--mode", "readonly",
                "--connector", "google_drive",
                "--task-id", "cli-ag-01",
                "--ext-helper-bin", str(stub_bin),
                "--state-dir", str(self.state_dir),
            ]
        )
        self.assertEqual(rc_ag, 0, res_ag)
        self.assertEqual(res_ag["backend"], "gemini_app_native")

        # Seed a real 0600 receipt for agent-status using mocked runner + tmp mounts.
        def seed_runner(cmd, **kwargs):
            return _completed(cmd, {"ok": True, "status": "submitted", "submitted": True})

        seeded = gab.run_gemini_app_agent(
            "Inspect repository",
            self.proj,
            mode="readonly",
            submit=True,
            task_id="cli-status-01",
            mounts_root=self.mounts_root,
            manifests_root=self.manifests_root,
            helper_bin=stub_bin,
            state_dir=self.state_dir,
            platform_name="darwin",
            env={},
            runner=seed_runner,
        )
        self.assertIs(seeded["ok"], True)

        rc_st, res_st = invoke(
            [
                "agent-status",
                "--task-id", "cli-status-01",
                "--ext-helper-bin", str(stub_bin),
                "--state-dir", str(self.state_dir),
            ]
        )
        self.assertEqual(rc_st, 0, res_st)
        self.assertIs(res_st.get("correlated"), True)
        self.assertEqual(res_st["live_presence"], "\u5fd9")

        logged = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        subcommands = [entry[1] for entry in logged if len(entry) > 1]
        for expected in ("image-gen", "video-gen", "agent-send", "agent-status"):
            self.assertIn(expected, subcommands)

        vid_entry = next(e for e in logged if len(e) > 1 and e[1] == "video-gen")
        self.assertEqual(_flag_value(vid_entry, "--format"), "gif")
        self.assertEqual(_flag_value(vid_entry, "--aspect"), "9:16")
        ag_entry = next(e for e in logged if len(e) > 1 and e[1] == "agent-send")
        self.assertEqual(_flag_value(ag_entry, "--connector"), "google_drive")

    def test_agent_preflight_rejects_before_snapshot_and_blocks_disconnected_mounts(self):
        (self.proj / "preflight.txt").write_text("preflight regression\n", encoding="utf-8")
        calls = []

        def fake_runner(cmd, **kwargs):
            calls.append(list(cmd))
            return _completed(cmd, {"ok": True, "status": "submitted", "submitted": True})

        def run_agent(brief, **overrides):
            kwargs = dict(
                mode="readonly",
                submit=True,
                task_id="agent-preflight-default",
                mounts_root=self.mounts_root,
                manifests_root=self.manifests_root,
                helper_bin=self.helper_bin,
                state_dir=self.state_dir,
                platform_name="darwin",
                env={},
                runner=fake_runner,
            )
            kwargs.update(overrides)
            return gab.run_gemini_app_agent(brief, self.proj, **kwargs)

        missing_helper = self.base / "missing-ext-helper"
        cases = [
            ("", {}),
            ("   \n\t  ", {}),
            ("Inspect before snapshot", {"helper_bin": missing_helper}),
            ("   ", {"helper_bin": missing_helper}),
        ]
        for idx, (brief, overrides) in enumerate(cases):
            overrides = dict(overrides, task_id="agent-pf-{}".format(idx))
            res = run_agent(brief, **overrides)
            self.assertIs(res["ok"], False, res)
            self.assertEqual(res["status"], "BLOCKED", res)
            self.assertIsNone(res["snapshot_id"])
            self.assertFalse(
                self.mounts_root.exists() and any(self.mounts_root.iterdir()),
                "mounts_root leaked a snapshot on preflight failure: {}".format(overrides),
            )
        self.assertEqual(calls, [])

        disc = run_agent(
            "Inspect with disconnected mounts",
            mounts_connected=False,
            task_id="agent-pf-mounts-disconnected",
        )
        self.assertIs(disc["ok"], False)
        self.assertEqual(disc["status"], "BLOCKED")
        self.assertEqual(disc["code"], "mounts_not_connected")
        self.assertIsNone(disc["snapshot_id"])
        self.assertFalse(
            self.mounts_root.exists() and any(self.mounts_root.iterdir()),
            "mounts_root must stay empty when mounts are disconnected",
        )
        self.assertEqual(calls, [])

    def test_agent_missing_ax_helper_returns_ax_helper_not_built(self):
        missing_ax = self.base / "missing-ax-helper"
        with mock.patch.object(sys, "platform", "darwin"), mock.patch.object(gab, "DEFAULT_HELPER_BIN", missing_ax):
            res = gab.run_gemini_app_agent(
                "Inspect repository without AX helper",
                self.proj,
                mode="readonly",
                submit=True,
                task_id="agent-missing-ax-helper",
                mounts_root=self.mounts_root,
                manifests_root=self.manifests_root,
                helper_bin=self.helper_bin,
                state_dir=self.state_dir,
                env={},
                runner=None,
            )
        self.assertIs(res["ok"], False)
        self.assertEqual(res["status"], "BLOCKED")
        self.assertEqual(res["code"], "ax_helper_not_built")
        self.assertFalse(
            self.mounts_root.exists() and any(self.mounts_root.iterdir()),
            "mounts_root must stay empty when the AX helper is missing",
        )

    def test_agent_status_probe_failure_reports_probe_failed_not_nonce_not_visible(self):
        task_id = "agent-probe-fail-1"

        def submit_runner(cmd, **kwargs):
            return _completed(cmd, {"ok": True, "status": "submitted", "submitted": True})

        created = gab.run_gemini_app_agent(
            "Inspect repository for status probe regression",
            self.proj,
            mode="readonly",
            submit=True,
            task_id=task_id,
            mounts_root=self.mounts_root,
            manifests_root=self.manifests_root,
            helper_bin=self.helper_bin,
            state_dir=self.state_dir,
            platform_name="darwin",
            env={},
            runner=submit_runner,
        )
        self.assertIs(created["ok"], True)
        self.assertTrue(self._receipt_path(task_id).is_file())

        calls = []

        def probe_runner(cmd, **kwargs):
            calls.append(list(cmd))
            return _completed(
                cmd,
                {"ok": False, "status": "unknown", "error": "gemini_not_running"},
                returncode=1,
            )

        res = gab.get_gemini_app_agent_status(
            task_id,
            helper_bin=self.helper_bin,
            state_dir=self.state_dir,
            platform_name="darwin",
            env={},
            runner=probe_runner,
        )
        self.assertIs(res["ok"], False)
        self.assertEqual(res["status"], "UNKNOWN")
        self.assertIs(res["correlated"], False)
        self.assertEqual(res["code"], "gemini_not_running")
        self.assertEqual(res["live_state"], "probe_failed")
        self.assertNotEqual(res["code"], "nonce_not_visible")
        self.assertEqual(len(calls), 1)

    def test_cli_brief_from_airgapped_dir_blocked_without_dir_flag(self):
        air_dir = self.base / "airgapped-media"
        sub_dir = air_dir / "sub"
        sub_dir.mkdir(parents=True)
        (air_dir / ".agy-bridge-policy.toml").write_text("airgap = true\n", encoding="utf-8")
        root_brief = air_dir / "brief.txt"
        root_brief.write_text("Create an airgapped concept image\n", encoding="utf-8")
        sub_brief = sub_dir / "brief.txt"
        sub_brief.write_text("Create an airgapped concept from subdir\n", encoding="utf-8")

        def invoke(argv):
            buf = io.StringIO()
            with mock.patch.object(gab.sys, "platform", "darwin"):
                with contextlib.redirect_stdout(buf):
                    rc = gab.cli_main(argv)
            return rc, json.loads(buf.getvalue())

        cases = [
            ["image", "--brief", str(sub_brief)],
            ["image", "--brief", str(root_brief)],
            ["video", "--brief", str(sub_brief), "--format", "gif", "--aspect", "16:9"],
            ["video", "--brief", str(root_brief), "--format", "gif", "--aspect", "16:9"],
        ]
        for idx, extra in enumerate(cases):
            argv = list(extra) + [
                "--task-id", "cli-airgap-{}".format(idx),
                "--ext-helper-bin", str(self.helper_bin),
                "--state-dir", str(self.state_dir),
            ]
            self.assertNotIn("--dir", argv)
            rc, out = invoke(argv)
            self.assertEqual(rc, 2, out)
            self.assertEqual(out.get("status"), "BLOCKED", out)

    def test_duplicate_image_task_id_rejected_under_reservation(self):
        task_id = "img-dup-1"
        calls = []
        receipt_seen_during_run = []

        def fake_runner(cmd, **kwargs):
            calls.append(list(cmd))
            rpath = self._receipt_path(task_id)
            receipt_seen_during_run.append(
                json.loads(rpath.read_text(encoding="utf-8")) if rpath.is_file() else None
            )
            return _completed(cmd, {"ok": True, "status": "submitted", "submitted": True})

        kwargs = dict(
            submit=True,
            task_id=task_id,
            project_dir=self.proj,
            helper_bin=self.helper_bin,
            state_dir=self.state_dir,
            platform_name="darwin",
            env={},
            runner=fake_runner,
        )
        first = gab.run_gemini_app_image("Generate the original mountain icon", **kwargs)
        self.assertIs(first["ok"], True, first)
        self.assertEqual(first["status"], "SUBMITTED")
        self.assertEqual(len(calls), 1)
        self.assertTrue(self._receipt_path(task_id).is_file())
        if receipt_seen_during_run and receipt_seen_during_run[0] is not None:
            self.assertEqual(receipt_seen_during_run[0].get("status"), "MAYBE_SENT")

        original_bytes = self._receipt_path(task_id).read_bytes()
        second = gab.run_gemini_app_image("Generate a duplicate that must not dispatch", **kwargs)
        self.assertIs(second["ok"], False)
        self.assertEqual(second["status"], "BLOCKED")
        self.assertEqual(second["code"], "task_id_exists")
        self.assertEqual(len(calls), 1)
        self.assertEqual(self._receipt_path(task_id).read_bytes(), original_bytes)


if __name__ == "__main__":
    unittest.main()
