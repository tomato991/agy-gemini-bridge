#!/usr/bin/env python3
"""Comprehensive offline unit tests for agy-gemini-bridge."""

from __future__ import annotations

import io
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

import bridge  # noqa: E402
import sanitizer  # noqa: E402
import web_relay  # noqa: E402


class SanitizerTests(unittest.TestCase):
    def test_redact_text_covers_all_secret_classes(self) -> None:
        tok_bearer = "superSecretBearer" + "Token123456"
        tok_google = "AIza" + "SyDummyKeyValue1234567890abcdef"
        tok_oauth = "ya29." + "a0AfH6SMDummyAccessTokenValue12345"
        tok_gsec = "GOCSPX-" + "DummyClientSecret12345"
        tok_gh = "ghp_" + "1234567890abcdef1234567890abcdef1234"
        tok_sk = "sk-" + "proj1234567890abcdef1234567890"
        tok_aws = "AKIA" + "1234567890ABCDEF"
        tok_hf = "hf_" + "abcdefghijklmnopqrstuvwxyz123456"
        tok_ref = "1//0g" + "DummyRefreshTokenValue1234567890"
        tok_pwd = "my_secret_pass_value"
        tok_jwt = "eyJhbGciOiJIUzI1NiJ9." + "eyJzdWIiOiIxMjM0NTY3ODkwIn0." + "signature12345"
        pem_hdr = "-----BEGIN RSA " + "PRIVATE KEY-----"
        pem_ftr = "-----END RSA " + "PRIVATE KEY-----"

        raw = "\n".join([
            f"Authorization: Bearer {tok_bearer}",
            f"GOOGLE_API_KEY={tok_google}",
            f"OAUTH={tok_oauth}",
            f"CLIENT_SEC={tok_gsec}",
            f"GH={tok_gh}",
            f"OPENAI={tok_sk}",
            f"AWS={tok_aws}",
            f"HF={tok_hf}",
            json.dumps({"refresh_token": tok_ref}),
            f"password = {tok_pwd}",
            f"jwt={tok_jwt}",
            f"{pem_hdr}\nMIIEowIBAAKCAQEAtest\n{pem_ftr}",
        ])
        redacted, count = sanitizer.redact_text(raw)
        self.assertGreaterEqual(count, 11)
        for leaked in (
            tok_bearer,
            tok_google,
            tok_oauth,
            tok_gsec,
            tok_gh,
            tok_sk,
            tok_aws,
            tok_hf,
            tok_ref,
            tok_pwd,
            "signature12345",
            "MIIEowIBAAKCAQEAtest",
        ):
            self.assertNotIn(leaked, redacted)

    def test_hard_exclusions_and_binary_filtering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "sample_repo"
            snaps = Path(tmp) / "snapshots"
            repo.mkdir()

            # Allowed text source files (with one accidental inline secret).
            inline_sk = "sk-" + "shouldbeRedacted1234567890"
            (repo / "src").mkdir()
            (repo / "src" / "main.py").write_text(
                f'def hello():\n    api_key = "{inline_sk}"\n    return "ok"\n',
                encoding="utf-8",
            )
            (repo / "README.md").write_text("# Sample Repo\n", encoding="utf-8")

            # Hard-excluded directories and sensitive/binary files.
            for rel in (
                ".git/objects/pack/pack-123.idx",
                "node_modules/pkg/index.js",
                ".venv/lib/python.py",
                "__pycache__/main.cpython-38.pyc",
                "build/out.txt",
                "dist/pkg.whl",
                ".env",
                ".env.production",
                "certs/server.pem",
                "certs/private.key",
                "creds/tomato_adc.json",
                "config/rclone.conf.bak",
                "auth/oauth_token.json",
                "auth/my_token.txt",
                "models/weights.gguf",
                "models/weights.safetensors",
                "models/ckpt.pt",
                "firmware/image.bin",
            ):
                fpath = repo / rel
                fpath.parent.mkdir(parents=True, exist_ok=True)
                fpath.write_text("SECRET_CONTENT_DO_NOT_LEAK", encoding="utf-8")

            # Binary file without excluded extension.
            (repo / "src" / "raw.dat").write_bytes(b"\x00\x01\x02\xff\xfe")
            (repo / "src" / "blob_noext").write_bytes(b"ELF\x00\x00\x01\x02")

            res = sanitizer.build_clean_snapshot(repo, snaps, max_snapshot_kb=128)
            self.assertEqual(sorted(res.included_files), ["README.md", "src/main.py"])
            self.assertNotIn("SECRET_CONTENT_DO_NOT_LEAK", res.snapshot_text)
            self.assertNotIn(inline_sk, res.snapshot_text)
            self.assertIn("[REDACTED_API_KEY]", res.snapshot_text)
            self.assertGreaterEqual(res.redaction_count, 1)
            self.assertTrue(res.snapshot_md_path.is_file())
            self.assertTrue(res.meta_path.is_file())

    def test_explicit_files_cannot_bypass_exclusions_or_escape_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            snaps = root / "snaps"
            repo.mkdir()
            (repo / "a.py").write_text("print('a')\n", encoding="utf-8")
            (repo / "b.py").write_text("print('b')\n", encoding="utf-8")
            (repo / ".env").write_text("API_KEY=secret123456\n", encoding="utf-8")
            (root / "outside.txt").write_text("OUTSIDE_SECRET", encoding="utf-8")

            res = sanitizer.build_clean_snapshot(
                repo,
                snaps,
                file_specs=["a.py,.env", "../outside.txt", "b.py"],
                max_snapshot_kb=64,
            )
            self.assertEqual(res.included_files, ["a.py", "b.py"])
            self.assertNotIn("OUTSIDE_SECRET", res.snapshot_text)
            self.assertNotIn("secret123456", res.snapshot_text)
            reasons = {item["path"]: item["reason"] for item in res.excluded_files}
            self.assertIn(".env", reasons)
            self.assertIn("../outside.txt", reasons)

    def test_snapshot_skips_bridge_work_dir_inside_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "agy-gemini-bridge"
            project.mkdir()
            (project / "bridge.py").write_text("print('bridge')\n", encoding="utf-8")
            bridge_work = project / "bridge_work"
            snaps = bridge_work / "04_SNAPSHOTS"
            (bridge_work / "00_STATE").mkdir(parents=True)
            (bridge_work / "00_STATE" / "LEASE.json").write_text('{"holder":"idle"}\n', encoding="utf-8")
            res = sanitizer.build_clean_snapshot(project, snaps, max_snapshot_kb=64)
            self.assertEqual(res.included_files, ["bridge.py"])
            self.assertNotIn("LEASE.json", res.snapshot_text)

    def test_git_diff_and_max_snapshot_kb_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "gitrepo"
            snaps = Path(tmp) / "snaps"
            repo.mkdir()
            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "ci@example.invalid"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "CI"], check=True)

            (repo / "tracked.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "tracked.py"], check=True)
            subprocess.run(
                ["git", "-C", str(repo), "commit", "--no-gpg-sign", "-m", "init"],
                check=True,
                capture_output=True,
            )

            # Modify tracked file with an accidental bearer token and add large extra files.
            (repo / "tracked.py").write_text(
                'x = 2\nheader = "Bearer accidentalDiffToken123456"\n',
                encoding="utf-8",
            )
            (repo / "z_large.txt").write_text("A" * 16000, encoding="utf-8")

            res = sanitizer.build_clean_snapshot(
                repo,
                snaps,
                include_diff=True,
                max_snapshot_kb=8,
            )
            self.assertTrue(res.diff_path is not None and res.diff_path.is_file())
            self.assertNotIn("accidentalDiffToken123456", res.diff_text)
            self.assertIn("[REDACTED_BEARER_TOKEN]", res.diff_text)
            self.assertIn("z_large.txt", res.omitted_budget_files)


class BridgeLifecycleTests(unittest.TestCase):
    def _run_cli(self, argv: list) -> dict:
        buf = io.StringIO()
        with mock.patch.object(sys, "stdout", buf):
            rc = bridge.main(argv)
        self.assertEqual(rc, 0)
        return json.loads(buf.getvalue())

    def test_init_pack_submit_collect_stats_offline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bridge_work"
            repo = Path(tmp) / "demo_repo"
            repo.mkdir()
            (repo / "app.py").write_text("def run():\n    return 42\n", encoding="utf-8")

            # Global --no-sync before subcommand works identically to after subcommand.
            init_res = self._run_cli(["--bridge-root", str(root), "--no-sync", "init"])
            self.assertEqual(init_res["status"], "OK")
            for sub in bridge.BUS_DIRS:
                self.assertTrue((root / sub).is_dir(), f"Missing bus folder {sub}")
            self.assertTrue((root / "00_STATE" / "PROTOCOL.md").is_file())
            self.assertTrue((root / "00_STATE" / "LEASE.json").is_file())
            self.assertTrue((root / "00_STATE" / "MANIFEST.json").is_file())
            templates = (root / "05_SCHEDULED" / "SCHEDULED_TEMPLATES.md").read_text(encoding="utf-8")
            self.assertIn("Template 1", templates)
            self.assertIn("Template 2", templates)
            self.assertIn("Template 3", templates)

            pack_res = self._run_cli([
                "pack",
                "--bridge-root", str(root),
                "--no-sync",
                "--type", "blind-audit",
                "--title", "Audit demo repo",
                "--project", str(repo),
                "--model", "4 Neon",
                "--thinking", "High",
                "--instructions", "Review app.py and check edge cases.",
            ])
            task_id = pack_res["taskId"]
            self.assertTrue(task_id.startswith("blind_audit_"))
            self.assertGreaterEqual(pack_res["estimated_saved_tokens"], 500)
            self.assertTrue((root / "01_INBOX" / f"{task_id}.md").is_file())

            # Second pack fails while lease is held by gemini.
            err_buf = io.StringIO()
            with mock.patch.object(sys, "stderr", err_buf):
                rc_locked = bridge.main([
                    "pack",
                    "--bridge-root", str(root),
                    "--no-sync",
                    "--type", "research",
                    "--title", "Should fail on lock",
                    "--instructions", "Test lock",
                ])
            self.assertEqual(rc_locked, 1)
            self.assertIn("Lease is currently held", err_buf.getvalue())

            # Submit external result via stdin.
            with mock.patch.object(sys, "stdin", io.StringIO("## Findings\n- app.py looks solid.\n")):
                submit_res = self._run_cli([
                    "submit",
                    "--bridge-root", str(root),
                    "--no-sync",
                    "--task-id", task_id,
                    "--file", "-",
                ])
            self.assertEqual(submit_res["status"], "OK")
            self.assertTrue((root / "02_OUTBOX" / f"{task_id}.result.md").is_file())

            # Collect archives inbox/outbox, updates manifest, and resets lease to idle.
            collect_res = self._run_cli([
                "collect",
                "--bridge-root", str(root),
                "--no-sync",
                "--task-id", task_id,
            ])
            self.assertEqual(collect_res["lease"]["holder"], "idle")
            self.assertFalse((root / "01_INBOX" / f"{task_id}.md").exists())
            self.assertFalse((root / "02_OUTBOX" / f"{task_id}.result.md").exists())
            self.assertTrue((root / "03_ARCHIVE" / task_id / f"{task_id}.md").is_file())
            self.assertTrue((root / "03_ARCHIVE" / task_id / f"{task_id}.result.md").is_file())

            stats_res = self._run_cli(["stats", "--bridge-root", str(root), "--no-sync"])
            self.assertEqual(stats_res["total_tasks"], 1)
            self.assertEqual(stats_res["completed_tasks"], 1)
            self.assertEqual(
                stats_res["cumulative_estimated_saved_tokens"],
                pack_res["estimated_saved_tokens"],
            )

    def test_status_and_unlock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bridge_work"
            self._run_cli(["init", "--bridge-root", str(root), "--no-sync"])
            self._run_cli([
                "pack",
                "--bridge-root", str(root),
                "--no-sync",
                "--type", "research",
                "--title", "Locked task",
                "--instructions", "Investigate X",
            ])
            status_res = self._run_cli(["status", "--bridge-root", str(root), "--no-sync"])
            self.assertEqual(status_res["lease"]["holder"], "gemini")

            unlock_res = self._run_cli([
                "unlock",
                "--bridge-root", str(root),
                "--no-sync",
                "--reason", "unit_test_reset",
            ])
            self.assertEqual(unlock_res["lease"]["holder"], "idle")
            self.assertEqual(unlock_res["lease"]["previous_holder"], "gemini")
            self.assertEqual(unlock_res["lease"]["unlock_reason"], "unit_test_reset")

    def test_env_bridge_root_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            custom_root = Path(tmp) / "env_root"
            with mock.patch.dict(os.environ, {"AGY_GEMINI_BRIDGE_ROOT": str(custom_root)}):
                res = self._run_cli(["init", "--no-sync"])
            self.assertEqual(Path(res["bridge_root"]), custom_root.resolve())
            self.assertTrue((custom_root / "00_STATE" / "LEASE.json").is_file())


class RelayAndSyncTests(unittest.TestCase):
    def _run_cli(self, argv: list) -> dict:
        buf = io.StringIO()
        with mock.patch.object(sys, "stdout", buf):
            rc = bridge.main(argv)
        self.assertEqual(rc, 0)
        return json.loads(buf.getvalue())

    def test_relay_bundle_headless_without_display(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bridge"
            self._run_cli(["init", "--bridge-root", str(root), "--no-sync"])
            pack_res = self._run_cli([
                "pack",
                "--bridge-root", str(root),
                "--no-sync",
                "--type", "content-draft",
                "--title", "Headless bundle test",
                "--instructions", "Draft release summary.",
            ])
            task_id = pack_res["taskId"]
            clean_env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("DISPLAY", "WAYLAND_DISPLAY", "AGY_BRIDGE_NO_LAUNCH", "AGY_BRIDGE_BROWSER_POLICY")
            }
            clean_env["HOME"] = str(Path(tmp) / "fake_home")
            with mock.patch.dict(os.environ, clean_env, clear=True), mock.patch.object(
                bridge.sys, "platform", "linux"
            ), mock.patch.object(
                bridge, "_is_cdp_reachable", return_value=False
            ), mock.patch.object(
                bridge.web_relay, "is_browser_harness_available", return_value=False, create=True
            ), mock.patch.object(
                bridge.web_relay, "is_ego_browser_available", return_value=False, create=True
            ), mock.patch.object(bridge, "_is_local_llm_reachable", return_value=False):
                relay_res = self._run_cli([
                    "relay",
                    "--bridge-root", str(root),
                    "--no-sync",
                    "--task-id", task_id,
                    "--mode", "auto",
                ])
            self.assertEqual(relay_res["mode"], "bundle")
            self.assertFalse(relay_res["clipboard_copied"])
            self.assertIn("Draft release summary.", relay_res["bundle_text"])

    def test_relay_local_llm_writes_atomic_outbox(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bridge"
            self._run_cli(["init", "--bridge-root", str(root), "--no-sync"])
            pack_res = self._run_cli([
                "pack",
                "--bridge-root", str(root),
                "--no-sync",
                "--type", "architecture",
                "--title", "Local 4B offload",
                "--instructions", "Summarize component boundaries.",
            ])
            task_id = pack_res["taskId"]

            class FakeResp:
                def __init__(self, body: bytes, status: int = 200) -> None:
                    self._body = body
                    self.status = status

                def read(self) -> bytes:
                    return self._body

                def __enter__(self):
                    return self

                def __exit__(self, exc_type, exc, tb) -> bool:
                    return False

            mock_opener = mock.MagicMock()
            mock_opener.open.return_value = FakeResp(
                json.dumps({
                    "choices": [{"message": {"content": "## Summary\nBoundary verified."}}]
                }).encode("utf-8")
            )

            with mock.patch.object(bridge, "_loopback_opener", return_value=mock_opener):
                relay_res = self._run_cli([
                    "relay",
                    "--bridge-root", str(root),
                    "--no-sync",
                    "--task-id", task_id,
                    "--mode", "local-llm",
                ])

            self.assertEqual(relay_res["mode"], "local-llm")
            outbox_file = root / "02_OUTBOX" / f"{task_id}.result.md"
            self.assertTrue(outbox_file.is_file())
            text = outbox_file.read_text(encoding="utf-8")
            self.assertIn("**Cloud Tokens Used**: `0`", text)
            self.assertIn("Boundary verified.", text)

    def test_relay_cdp_mocked_playwright(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bridge"
            self._run_cli(["init", "--bridge-root", str(root), "--no-sync"])
            pack_res = self._run_cli([
                "pack",
                "--bridge-root", str(root),
                "--no-sync",
                "--type", "research",
                "--title", "CDP relay test",
                "--instructions", "Compare local inference engines.",
            ])
            task_id = pack_res["taskId"]

            send_clicked = {"done": False}
            other_loc = mock.MagicMock()
            other_loc.first = other_loc

            send_loc = mock.MagicMock()
            send_loc.first = send_loc
            send_loc.click.side_effect = lambda *a, **kw: send_clicked.__setitem__("done", True)

            resp_loc = mock.MagicMock()
            resp_loc.count.side_effect = lambda: 1 if send_clicked["done"] else 0
            resp_loc.nth.return_value.inner_text.return_value = "Gemini CDP synthetic reply."
            resp_loc.first = resp_loc

            def _cdp_locator(sel: str):
                if "model-response" in sel or "message-content" in sel or "data-message-author-role" in sel:
                    return resp_loc
                if "Send" in sel or "发送" in sel or "send-button" in sel:
                    return send_loc
                return other_loc

            fake_page = mock.MagicMock()
            fake_page.locator.side_effect = _cdp_locator
            fake_page.evaluate.side_effect = lambda script, arg=None: (
                {"ok": True, "method": "synthetic_paste", "text": arg["text"]}
                if isinstance(arg, dict) and "text" in arg
                else ("Gemini CDP synthetic reply." if "querySelectorAll" in script else None)
            )
            fake_ctx = mock.MagicMock()
            fake_ctx.new_page.return_value = fake_page
            fake_browser = mock.MagicMock()
            fake_browser.contexts = [fake_ctx]
            fake_pw = mock.MagicMock()
            fake_pw.chromium.connect_over_cdp.return_value = fake_browser
            fake_cm = mock.MagicMock()
            fake_cm.__enter__.return_value = fake_pw
            fake_cm.__exit__.return_value = False

            fake_sync_api = mock.MagicMock()
            fake_sync_api.sync_playwright.return_value = fake_cm
            fake_pw_pkg = mock.MagicMock()
            fake_pw_pkg.sync_api = fake_sync_api

            with mock.patch.dict(
                sys.modules,
                {"playwright": fake_pw_pkg, "playwright.sync_api": fake_sync_api},
            ), mock.patch.object(bridge, "_is_cdp_reachable", return_value=True), mock.patch.object(
                bridge.time, "sleep", return_value=None
            ):
                relay_res = self._run_cli([
                    "relay",
                    "--bridge-root", str(root),
                    "--no-sync",
                    "--task-id", task_id,
                    "--mode", "cdp",
                ])

            self.assertEqual(relay_res["mode"], "cdp")
            outbox_file = root / "02_OUTBOX" / f"{task_id}.result.md"
            self.assertIn("Gemini CDP synthetic reply.", outbox_file.read_text(encoding="utf-8"))

    def test_rclone_preserves_proxy_env_and_mount_umount(self) -> None:
        recorded_envs = []
        recorded_cmds = []

        def fake_run(cmd, **kwargs):
            recorded_cmds.append(cmd)
            recorded_envs.append(dict(kwargs.get("env") or {}))
            if len(cmd) >= 2 and cmd[1] == "lsjson":
                return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bridge"
            mnt = Path(tmp) / "mnt"
            test_env = {
                "http_proxy": "http://127.0.0.1:7890",
                "https_proxy": "http://127.0.0.1:7890",
                "all_proxy": "socks5h://127.0.0.1:7890",
                "PATH": os.environ.get("PATH", ""),
            }
            with mock.patch.dict(os.environ, test_env), mock.patch.object(
                bridge.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"
            ), mock.patch.object(bridge.subprocess, "run", side_effect=fake_run):
                self._run_cli([
                    "init",
                    "--bridge-root", str(root),
                    "--remote", "gdrive:TEST_BRIDGE",
                ])
                self._run_cli(["mount", "--remote", "gdrive:TEST_BRIDGE", "--dir", str(mnt)])
                self._run_cli(["umount", "--dir", str(mnt)])

        self.assertTrue(len(recorded_envs) >= 4)
        for env_snap in recorded_envs:
            self.assertEqual(env_snap.get("http_proxy"), "http://127.0.0.1:7890")
            self.assertEqual(env_snap.get("https_proxy"), "http://127.0.0.1:7890")
            self.assertEqual(env_snap.get("all_proxy"), "socks5h://127.0.0.1:7890")

        mount_cmds = [c for c in recorded_cmds if "mount" in c]
        self.assertEqual(len(mount_cmds), 1)
        self.assertIn("--vfs-cache-mode", mount_cmds[0])
        self.assertIn("writes", mount_cmds[0])
        self.assertIn("--daemon", mount_cmds[0])


class AutoModeContextGuardTests(unittest.TestCase):
    def _run_cli(self, argv: list) -> dict:
        buf = io.StringIO()
        with mock.patch.object(sys, "stdout", buf):
            rc = bridge.main(argv)
        self.assertEqual(rc, 0)
        return json.loads(buf.getvalue())

    def test_auto_mode_skips_local_llm_when_prompt_exceeds_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bridge"
            self._run_cli(["init", "--bridge-root", str(root), "--no-sync"])
            large_instr = "X" * (bridge.MAX_LOCAL_LLM_PROMPT_CHARS + 1500)
            pack_res = self._run_cli([
                "pack",
                "--bridge-root", str(root),
                "--no-sync",
                "--type", "blind-audit",
                "--title", "Large prompt context guard",
                "--instructions", large_instr,
            ])
            task_id = pack_res["taskId"]

            clean_env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("DISPLAY", "WAYLAND_DISPLAY", "AGY_BRIDGE_NO_LAUNCH", "AGY_BRIDGE_BROWSER_POLICY")
            }
            clean_env["HOME"] = str(Path(tmp) / "fake_home")
            with mock.patch.dict(os.environ, clean_env, clear=True), mock.patch.object(
                bridge.sys, "platform", "linux"
            ), mock.patch.object(
                bridge, "_playwright_available", return_value=False
            ), mock.patch.object(
                bridge, "_is_cdp_reachable", return_value=False
            ), mock.patch.object(
                bridge.web_relay, "is_browser_harness_available", return_value=False, create=True
            ), mock.patch.object(
                bridge.web_relay, "is_ego_browser_available", return_value=False, create=True
            ), mock.patch.object(
                bridge, "_is_local_llm_reachable", return_value=True
            ), mock.patch.object(
                bridge, "_relay_via_local_llm", side_effect=AssertionError("Must not call local-llm for >10K chars")
            ):
                relay_res = self._run_cli([
                    "relay",
                    "--bridge-root", str(root),
                    "--no-sync",
                    "--task-id", task_id,
                    "--mode", "auto",
                ])

            self.assertEqual(relay_res["mode"], "bundle")
            self.assertGreater(relay_res["prompt_chars"], bridge.MAX_LOCAL_LLM_PROMPT_CHARS)
            self.assertIn("exceeds_max_local_llm_chars", relay_res["auto_reason"])
            self.assertIn("@Google Drive", relay_res["drive_quick_prompt"])
            self.assertIn(task_id, relay_res["drive_quick_prompt"])

    def test_auto_mode_uses_local_llm_for_compact_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bridge"
            self._run_cli(["init", "--bridge-root", str(root), "--no-sync"])
            pack_res = self._run_cli([
                "pack",
                "--bridge-root", str(root),
                "--no-sync",
                "--type", "research",
                "--title", "Compact prompt",
                "--instructions", "Summarize briefly.",
            ])
            task_id = pack_res["taskId"]

            clean_env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("DISPLAY", "WAYLAND_DISPLAY", "AGY_BRIDGE_NO_LAUNCH", "AGY_BRIDGE_BROWSER_POLICY")
            }
            clean_env["HOME"] = str(Path(tmp) / "fake_home")
            with mock.patch.dict(os.environ, clean_env, clear=True), mock.patch.object(
                bridge, "_is_cdp_reachable", return_value=False
            ), mock.patch.object(
                bridge.web_relay, "is_browser_harness_available", return_value=False, create=True
            ), mock.patch.object(
                bridge.web_relay, "is_ego_browser_available", return_value=False, create=True
            ), mock.patch.object(
                bridge, "_is_local_llm_reachable", return_value=True
            ), mock.patch.object(
                bridge, "_relay_via_local_llm", return_value=f"# Result: {task_id}\n\nCompact OK\n"
            ) as mock_llm:
                relay_res = self._run_cli([
                    "relay",
                    "--bridge-root", str(root),
                    "--no-sync",
                    "--task-id", task_id,
                    "--mode", "auto",
                ])

            self.assertEqual(relay_res["mode"], "local-llm")
            mock_llm.assert_called_once()

    def test_auto_mode_prefers_cdp_for_large_prompt_when_reachable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bridge"
            self._run_cli(["init", "--bridge-root", str(root), "--no-sync"])
            large_instr = "Y" * (bridge.MAX_LOCAL_LLM_PROMPT_CHARS + 500)
            pack_res = self._run_cli([
                "pack",
                "--bridge-root", str(root),
                "--no-sync",
                "--type", "architecture",
                "--title", "Large CDP prompt",
                "--instructions", large_instr,
            ])
            task_id = pack_res["taskId"]

            with mock.patch.object(bridge, "_playwright_available", return_value=True), mock.patch.object(
                bridge.web_relay, "is_browser_harness_available", return_value=False, create=True
            ), mock.patch.object(
                bridge, "_is_cdp_reachable", return_value=True
            ), mock.patch.object(
                bridge,
                "_relay_via_cdp",
                return_value=(
                    f"# Result: {task_id}\n\nCDP handled large prompt.\n",
                    {"selected_model": "4 Neon", "fallback_used": False, "latency_s": 2.5},
                ),
            ) as mock_cdp:
                relay_res = self._run_cli([
                    "relay",
                    "--bridge-root", str(root),
                    "--no-sync",
                    "--task-id", task_id,
                    "--mode", "auto",
                ])

            self.assertEqual(relay_res["mode"], "cdp")
            self.assertEqual(relay_res["selected_model"], "4 Neon")
            self.assertFalse(relay_res["fallback_used"])
            mock_cdp.assert_called_once()


class WebRelayTests(unittest.TestCase):
    def test_detect_display_env_preserves_vars_and_detects_x1(self) -> None:
        base_env = {"PATH": "/usr/bin", "http_proxy": "http://127.0.0.1:7890"}
        orig_exists = Path.exists
        orig_is_file = Path.is_file

        def fake_exists(path_obj: Path) -> bool:
            if str(path_obj) == "/tmp/.X11-unix/X1":
                return True
            return orig_exists(path_obj)

        def fake_is_file(path_obj: Path) -> bool:
            if str(path_obj) == "/run/user/1000/gdm/Xauthority":
                return True
            return orig_is_file(path_obj)

        with mock.patch.dict(os.environ, base_env, clear=True), mock.patch.object(
            os, "getuid", return_value=1000
        ), mock.patch.object(Path, "exists", fake_exists), mock.patch.object(Path, "is_file", fake_is_file):
            detected = web_relay.detect_display_env()

        self.assertEqual(detected.get("DISPLAY"), ":1")
        self.assertEqual(detected.get("XAUTHORITY"), "/run/user/1000/gdm/Xauthority")
        self.assertEqual(detected.get("http_proxy"), "http://127.0.0.1:7890")

    def test_browser_start_idempotent_and_isolated_launch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prof = Path(tmp) / "chrome-profile"
            # Case 1: Already running -> reuse idempotently
            with mock.patch.object(
                web_relay, "_fetch_cdp_version", return_value={"Browser": "Chrome/130.0"}
            ), mock.patch.object(
                web_relay, "_find_dedicated_chrome_pids", return_value=[4242]
            ), mock.patch.object(web_relay.subprocess, "Popen") as mock_popen:
                reused = web_relay.browser_start(port=9222, profile_dir=prof)

            self.assertEqual(reused["action"], "reused")
            self.assertTrue(reused["already_running"])
            self.assertEqual(reused["pid"], 4242)
            mock_popen.assert_not_called()
            self.assertEqual(oct(prof.stat().st_mode & 0o777), "0o700")

            # Case 2: Cold launch -> spawns detached Chrome and waits for CDP
            fake_proc = mock.MagicMock()
            fake_proc.pid = 9988
            fake_proc.poll.return_value = None
            probe_results = iter([None, None, {"Browser": "Chrome/130.0"}])

            with mock.patch.object(
                web_relay, "_fetch_cdp_version", side_effect=lambda *a, **kw: next(probe_results)
            ), mock.patch.object(
                web_relay, "_find_chrome_binary", return_value="/opt/google/chrome/chrome"
            ), mock.patch.object(
                web_relay, "detect_display_env", return_value={"DISPLAY": ":1", "PATH": "/usr/bin"}
            ), mock.patch.object(
                web_relay.subprocess, "Popen", return_value=fake_proc
            ) as mock_popen, mock.patch.object(web_relay.time, "sleep", return_value=None):
                started = web_relay.browser_start(port=9222, profile_dir=prof)

            self.assertEqual(started["action"], "started")
            self.assertFalse(started["already_running"])
            self.assertEqual(started["pid"], 9988)
            call_args = mock_popen.call_args
            cmd = call_args[0][0]
            self.assertIn("--remote-debugging-port=9222", cmd)
            self.assertIn("--remote-debugging-address=127.0.0.1", cmd)
            self.assertIn(f"--user-data-dir={prof.resolve()}", cmd)
            self.assertTrue(call_args[1]["start_new_session"])

    def test_browser_stop_never_touches_main_chrome(self) -> None:
        main_prof = Path.home() / ".config" / "google-chrome"
        with self.assertRaises(web_relay.WebRelayError):
            web_relay.browser_stop(profile_dir=main_prof)

        with tempfile.TemporaryDirectory() as tmp:
            ded_prof = Path(tmp) / "agy-gemini-bridge" / "chrome-profile"
            ded_prof.mkdir(parents=True)
            fake_procs = [
                (101, ["/opt/google/chrome/chrome", f"--user-data-dir={main_prof}"]),
                (202, ["/opt/google/chrome/chrome", "--remote-debugging-port=9222", f"--user-data-dir={ded_prof}"]),
                (203, ["/opt/google/chrome/chrome", "--type=renderer", f"--user-data-dir={ded_prof}"]),
            ]
            killed = []
            # Second _find_dedicated_chrome_pids poll sees empty list (clean exit)
            iter_calls = iter([fake_procs, []])

            def fake_kill(pid: int, sig: int) -> None:
                killed.append((pid, sig))

            with mock.patch.object(
                web_relay, "_iter_chrome_processes", side_effect=lambda: next(iter_calls, [])
            ), mock.patch.object(web_relay.os, "kill", side_effect=fake_kill), mock.patch.object(
                web_relay.time, "sleep", return_value=None
            ):
                res = web_relay.browser_stop(port=9222, profile_dir=ded_prof)

            self.assertTrue(res["was_running"])
            self.assertEqual(res["stopped_pids"], [202])
            self.assertEqual(len(killed), 1)
            self.assertEqual(killed[0][0], 202)
            self.assertNotIn(101, [p for p, _ in killed])

    def test_browser_status_mocked_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            host_dtp = Path(tmp) / "DevToolsActivePort"
            host_dtp.write_text("9222\n/devtools/browser/abc\n", encoding="utf-8")
            harness = Path(tmp) / "browser-harness"
            harness.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            harness.chmod(0o755)

            with mock.patch.object(web_relay, "HOST_DEVTOOLS_ACTIVE_PORT", host_dtp), mock.patch.object(
                web_relay, "BROWSER_HARNESS_PATH", harness
            ), mock.patch.object(web_relay, "_fetch_cdp_version", return_value=None):
                offline_st = web_relay.browser_status()

            self.assertFalse(offline_st["cdp_reachable"])
            self.assertTrue(offline_st["host_devtools_active_port"]["exists"])
            self.assertTrue(offline_st["browser_harness"]["executable"])
            self.assertIn("browser start", offline_st["next_action"])

            # Online + Playwright logged-in check
            fake_loc = mock.MagicMock()
            fake_loc.first = fake_loc
            fake_loc.is_visible.return_value = False
            fake_loc.wait_for.return_value = None

            fake_page = mock.MagicMock()
            fake_page.url = "https://gemini.google.com/app"
            fake_page.locator.return_value = fake_loc

            fake_ctx = mock.MagicMock()
            fake_ctx.new_page.return_value = fake_page
            fake_browser = mock.MagicMock()
            fake_browser.contexts = [fake_ctx]
            fake_pw = mock.MagicMock()
            fake_pw.chromium.connect_over_cdp.return_value = fake_browser
            fake_cm = mock.MagicMock()
            fake_cm.__enter__.return_value = fake_pw
            fake_cm.__exit__.return_value = False
            fake_sync_api = mock.MagicMock()
            fake_sync_api.sync_playwright.return_value = fake_cm
            fake_pw_pkg = mock.MagicMock()
            fake_pw_pkg.sync_api = fake_sync_api

            with mock.patch.dict(
                sys.modules,
                {"playwright": fake_pw_pkg, "playwright.sync_api": fake_sync_api},
            ), mock.patch.object(
                web_relay, "_fetch_cdp_version", return_value={"Browser": "Chrome/130.0"}
            ), mock.patch.object(
                web_relay, "_find_dedicated_chrome_pids", return_value=[3344]
            ):
                online_st = web_relay.browser_status()

            self.assertTrue(online_st["cdp_reachable"])
            self.assertTrue(online_st["gemini_logged_in"])
            self.assertFalse(online_st["login_required"])
            fake_page.close.assert_called_once()

    def test_relay_via_web_gemini_auth_redirect_and_tab_cleanup(self) -> None:
        fake_page = mock.MagicMock()
        fake_page.url = "https://accounts.google.com/v3/signin/identifier"
        fake_ctx = mock.MagicMock()
        fake_ctx.new_page.return_value = fake_page
        fake_browser = mock.MagicMock()
        fake_browser.contexts = [fake_ctx]
        fake_pw = mock.MagicMock()
        fake_pw.chromium.connect_over_cdp.return_value = fake_browser
        fake_cm = mock.MagicMock()
        fake_cm.__enter__.return_value = fake_pw
        fake_cm.__exit__.return_value = False
        fake_sync_api = mock.MagicMock()
        fake_sync_api.sync_playwright.return_value = fake_cm
        fake_pw_pkg = mock.MagicMock()
        fake_pw_pkg.sync_api = fake_sync_api

        with mock.patch.dict(
            sys.modules,
            {"playwright": fake_pw_pkg, "playwright.sync_api": fake_sync_api},
        ), mock.patch.object(web_relay, "_fetch_cdp_version", return_value={"Browser": "Chrome"}):
            with self.assertRaises(web_relay.WebRelayAuthError):
                web_relay.relay_via_web_gemini("task_auth_1", "Hello")

        fake_page.close.assert_called_once()

    def test_relay_via_web_gemini_model_fallback_and_markdown_extraction(self) -> None:
        switcher_loc = mock.MagicMock()
        switcher_loc.is_visible.return_value = True
        switcher_loc.inner_text.return_value = "Fast"

        menu_item_hydrogen = mock.MagicMock()
        menu_item_hydrogen.is_visible.return_value = True
        menu_item_hydrogen.inner_text.return_value = "4 Hydrogen"

        menu_locs = mock.MagicMock()
        menu_locs.count.return_value = 1
        menu_locs.nth.return_value = menu_item_hydrogen

        editor_loc = mock.MagicMock()
        editor_loc.wait_for.return_value = None

        send_loc = mock.MagicMock()
        send_loc.is_visible.return_value = True
        send_loc.is_enabled.return_value = True

        stop_loc = mock.MagicMock()
        stop_loc.is_visible.return_value = False

        def locator_dispatch(selector: str):
            m = mock.MagicMock()
            if "bard-mode-menu-button" in selector:
                m.first = switcher_loc
            elif selector == '[role="menuitem"]':
                return menu_locs
            elif "contenteditable" in selector:
                m.first = editor_loc
            elif "Send" in selector:
                m.first = send_loc
            elif "Stop" in selector or "停止" in selector or "stop-button" in selector:
                m.first = stop_loc
            else:
                m.first = mock.MagicMock()
                m.first.is_visible.return_value = False
                m.count.return_value = 0
            return m

        expected_md = "## Audit\n\n```python\ndef safe():\n    return True\n```"

        def fake_evaluate(script: str, arg=None):
            if "ClipboardEvent" in script or "execCommand" in script:
                return {
                    "ok": True,
                    "method": "synthetic_paste",
                    "length": len(arg["text"]),
                    "text": arg["text"],
                }
            if "querySelectorAll" in script:
                return expected_md
            return None

        fake_page = mock.MagicMock()
        fake_page.url = "https://gemini.google.com/app"
        fake_page.locator.side_effect = locator_dispatch
        fake_page.evaluate.side_effect = fake_evaluate

        fake_ctx = mock.MagicMock()
        fake_ctx.new_page.return_value = fake_page
        fake_browser = mock.MagicMock()
        fake_browser.contexts = [fake_ctx]
        fake_pw = mock.MagicMock()
        fake_pw.chromium.connect_over_cdp.return_value = fake_browser
        fake_cm = mock.MagicMock()
        fake_cm.__enter__.return_value = fake_pw
        fake_cm.__exit__.return_value = False
        fake_sync_api = mock.MagicMock()
        fake_sync_api.sync_playwright.return_value = fake_cm
        fake_pw_pkg = mock.MagicMock()
        fake_pw_pkg.sync_api = fake_sync_api

        with mock.patch.dict(
            sys.modules,
            {"playwright": fake_pw_pkg, "playwright.sync_api": fake_sync_api},
        ), mock.patch.object(
            web_relay, "_fetch_cdp_version", return_value={"Browser": "Chrome"}
        ), mock.patch.object(web_relay.time, "sleep", return_value=None):
            res = web_relay.relay_via_web_gemini(
                "task_md_1",
                "Long prompt " * 500,
                model="4 Neon",
                thinking="High",
            )

        self.assertEqual(res["selected_model"], "4 Hydrogen")
        self.assertTrue(res["fallback_used"])
        self.assertIn("```python\ndef safe():", res["result_md"])
        menu_item_hydrogen.click.assert_called_once()
        send_loc.click.assert_called_once()
        fake_page.close.assert_called_once()


class WatchAndAnalyticsCliTests(unittest.TestCase):
    def _run_cli(self, argv: list) -> dict:
        buf = io.StringIO()
        with mock.patch.object(sys, "stdout", buf):
            rc = bridge.main(argv)
        self.assertEqual(rc, 0)
        return json.loads(buf.getvalue())

    def test_watch_once_auto_collects_remote_outbox(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bridge"
            self._run_cli(["init", "--bridge-root", str(root), "--no-sync"])
            pack_res = self._run_cli([
                "pack",
                "--bridge-root", str(root),
                "--no-sync",
                "--synthetic",
                "--type", "research",
                "--title", "Remote Mac Gemini result",
                "--instructions", "Analyze module X.",
            ])
            task_id = pack_res["taskId"]
            outbox_name = f"{task_id}.result.md"
            remote_content = f"# Result: {task_id}\n\n- **Channel**: `drive-outbox`\n\nCompleted on remote machine.\n"

            def fake_run(cmd, **kwargs):
                subcmd = cmd[1] if len(cmd) > 1 else ""
                if subcmd == "lsjson":
                    target = cmd[2]
                    if target.endswith("/02_OUTBOX"):
                        return subprocess.CompletedProcess(
                            cmd,
                            0,
                            stdout=json.dumps([
                                {"Name": outbox_name, "Path": outbox_name, "IsDir": False, "ModTime": "2026-12-02T03:00:00Z"}
                            ]),
                            stderr="",
                        )
                    if target.endswith(outbox_name):
                        return subprocess.CompletedProcess(
                            cmd,
                            0,
                            stdout=json.dumps([
                                {"Name": outbox_name, "Path": outbox_name, "IsDir": False, "ModTime": "2026-12-02T03:00:00Z"}
                            ]),
                            stderr="",
                        )
                    return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
                if subcmd == "copyto":
                    src, dst = cmd[2], cmd[3]
                    if src.endswith(outbox_name) and not Path(src).exists():
                        Path(dst).write_text(remote_content, encoding="utf-8")
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with mock.patch.object(
                bridge.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"
            ), mock.patch.object(bridge.subprocess, "run", side_effect=fake_run):
                watch_res = self._run_cli([
                    "watch",
                    "--bridge-root", str(root),
                    "--remote", "gdrive:TEST_BRIDGE",
                    "--once",
                    "--synthetic",
                ])

            self.assertEqual(watch_res["collected_count"], 1)
            self.assertEqual(watch_res["collected"][0]["taskId"], task_id)
            self.assertTrue((root / "03_ARCHIVE" / task_id / outbox_name).is_file())
            lease = json.loads((root / "00_STATE" / "LEASE.json").read_text(encoding="utf-8"))
            self.assertEqual(lease["holder"], "idle")

    def test_synthetic_events_and_analytics_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bridge"
            self._run_cli(["init", "--bridge-root", str(root), "--no-sync"])
            pack_res = self._run_cli([
                "pack",
                "--bridge-root", str(root),
                "--no-sync",
                "--synthetic",
                "--type", "blind-audit",
                "--title", "Synthetic smoke",
                "--instructions", "Check synthetic telemetry flag.",
            ])
            task_id = pack_res["taskId"]
            with mock.patch.object(sys, "stdin", io.StringIO("Synthetic result ok.")):
                self._run_cli([
                    "submit",
                    "--bridge-root", str(root),
                    "--no-sync",
                    "--synthetic",
                    "--task-id", task_id,
                    "--file", "-",
                ])
            self._run_cli([
                "collect",
                "--bridge-root", str(root),
                "--no-sync",
                "--task-id", task_id,
            ])

            # Check telemetry jsonl exists when analytics.py is available and marks synthetic=True
            events_file = Path(tmp) / "telemetry" / "offload_events.jsonl"
            self.assertTrue(events_file.is_file())
            events = [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertTrue(all(ev["synthetic"] is True for ev in events))
            self.assertEqual([ev["event_type"] for ev in events], ["pack", "submit", "collect"])

            # Default analytics excludes synthetic; --include-synthetic includes it.
            rep_default = self._run_cli(["analytics", "--bridge-root", str(root), "--days", "14", "--format", "json"])
            rep_with_syn = self._run_cli([
                "analytics", "--bridge-root", str(root), "--days", "14", "--format", "json", "--include-synthetic"
            ])
            self.assertEqual(rep_default["offload_summary"]["unique_completed_tasks"], 0)
            self.assertEqual(rep_default["offload_summary"]["excluded_synthetic_events"], 3)
            self.assertEqual(rep_with_syn["offload_summary"]["unique_completed_tasks"], 1)

            # Refresh writes HTML dashboard to --html-out and --format all returns combined bundle
            html_out = Path(tmp) / "dashboard.html"
            all_res = self._run_cli([
                "analytics",
                "--bridge-root", str(root),
                "--days", "14",
                "--refresh",
                "--html-out", str(html_out),
                "--format", "all",
            ])
            self.assertEqual(all_res["status"], "OK")
            self.assertTrue(html_out.is_file())
            self.assertGreater(all_res["html_chars"], 100)

            # Markdown and X thread formats output raw text cleanly
            buf_md = io.StringIO()
            with mock.patch.object(sys, "stdout", buf_md):
                rc_md = bridge.main(["analytics", "--bridge-root", str(root), "--format", "md"])
            self.assertEqual(rc_md, 0)
            self.assertIn("# ", buf_md.getvalue())

            buf_x = io.StringIO()
            with mock.patch.object(sys, "stdout", buf_x):
                rc_x = bridge.main(["analytics", "--bridge-root", str(root), "--format", "x-thread"])
            self.assertEqual(rc_x, 0)
            self.assertTrue(len(buf_x.getvalue().strip()) > 20)


class GemSlotsPullDocAndClipboardTests(unittest.TestCase):
    def _run_cli(self, argv: list) -> dict:
        buf = io.StringIO()
        with mock.patch.object(sys, "stdout", buf):
            rc = bridge.main(argv)
        self.assertEqual(rc, 0)
        return json.loads(buf.getvalue())

    def test_gem_slots_init_and_inplace_pack_updates_with_extra_context(self) -> None:
        recorded_copyto = []

        def fake_run(cmd, **kwargs):
            subcmd = cmd[1] if len(cmd) > 1 else ""
            if subcmd == "lsjson":
                return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
            if subcmd == "copyto":
                recorded_copyto.append((cmd[2], cmd[3]))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bridge"
            repo = Path(tmp) / "sample_proj"
            repo.mkdir()
            (repo / "solver.py").write_text("def solve():\n    return 1\n", encoding="utf-8")

            extra_file = Path(tmp) / "extra_notes.md"
            secret_tok = "sk-" + "extraContextSecret1234567890"
            extra_file.write_text(f"Dataset summary\nAPI={secret_tok}\n", encoding="utf-8")

            with mock.patch.object(
                bridge.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"
            ), mock.patch.object(bridge.subprocess, "run", side_effect=fake_run):
                init_res = self._run_cli([
                    "init",
                    "--bridge-root", str(root),
                    "--remote", "gdrive:TEST_BRIDGE",
                ])

            self.assertIn(str(root.resolve() / "06_GEM_SLOTS"), init_res["folders"])
            for slot_name in bridge.GEM_SLOT_FILES:
                self.assertTrue((root / "06_GEM_SLOTS" / slot_name).is_file())
            proto_txt = (root / "06_GEM_SLOTS" / "01_PROTOCOL.txt").read_text(encoding="utf-8")
            self.assertIn("Export to Docs", proto_txt)
            self.assertIn("06_GEM_SLOTS", proto_txt)

            init_targets = [dst for _, dst in recorded_copyto]
            for slot_name in bridge.GEM_SLOT_FILES:
                self.assertIn(f"gdrive:TEST_BRIDGE/06_GEM_SLOTS/{slot_name}", init_targets)

            recorded_copyto.clear()
            with mock.patch.object(
                bridge.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"
            ), mock.patch.object(bridge.subprocess, "run", side_effect=fake_run):
                pack_1 = self._run_cli([
                    "pack",
                    "--bridge-root", str(root),
                    "--remote", "gdrive:TEST_BRIDGE",
                    "--type", "data-analysis",
                    "--title", "Analyze telemetry CSV",
                    "--project", str(repo),
                    "--extra-context", str(extra_file),
                    "--instructions", "Correlate metrics in solver.py and extra context.",
                ])

            tid1 = pack_1["taskId"]
            self.assertTrue(tid1.startswith("data_analysis_"))
            self.assertEqual(len(pack_1["gem_slots_updated"]), 4)
            self.assertNotIn("\n", pack_1["web_gemini_prompt"])
            self.assertIn(tid1, pack_1["web_gemini_prompt"])
            self.assertIn("05_CONTEXT_EXTRA.txt", pack_1["web_gemini_prompt"])

            slot_02 = (root / "06_GEM_SLOTS" / "02_ACTIVE_TASK.txt").read_text(encoding="utf-8")
            slot_03 = (root / "06_GEM_SLOTS" / "03_CODE_SNAPSHOT.txt").read_text(encoding="utf-8")
            slot_04 = (root / "06_GEM_SLOTS" / "04_LATEST_DIFF.txt").read_text(encoding="utf-8")
            slot_05 = (root / "06_GEM_SLOTS" / "05_CONTEXT_EXTRA.txt").read_text(encoding="utf-8")

            self.assertIn(tid1, slot_02)
            self.assertIn("solver.py", slot_03)
            self.assertEqual(slot_04.strip(), "(no diff requested)")
            self.assertIn("Dataset summary", slot_05)
            self.assertNotIn(secret_tok, slot_05)
            self.assertIn("[REDACTED_API_KEY]", slot_05)

            pack_targets = [dst for _, dst in recorded_copyto]
            for slot_name in bridge.GEM_DYNAMIC_SLOT_FILES:
                self.assertIn(f"gdrive:TEST_BRIDGE/06_GEM_SLOTS/{slot_name}", pack_targets)

            # Second pack without --extra-context resets 05_CONTEXT_EXTRA.txt to idle and accepts design-canvas.
            self._run_cli(["unlock", "--bridge-root", str(root), "--no-sync"])
            pack_2 = self._run_cli([
                "pack",
                "--bridge-root", str(root),
                "--no-sync",
                "--type", "design-canvas",
                "--title", "Canvas wireframe",
                "--instructions", "Draft component layout.",
            ])
            self.assertTrue(pack_2["taskId"].startswith("design_canvas_"))
            slot_05_after = (root / "06_GEM_SLOTS" / "05_CONTEXT_EXTRA.txt").read_text(encoding="utf-8")
            self.assertIn("idle", slot_05_after)
            self.assertNotIn("Dataset summary", slot_05_after)

    def test_pull_doc_mocked_lsf_copyto_and_collect_e2e(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bridge"
            self._run_cli(["init", "--bridge-root", str(root), "--no-sync"])
            pack_res = self._run_cli([
                "pack",
                "--bridge-root", str(root),
                "--no-sync",
                "--synthetic",
                "--type", "research",
                "--title", "Export to Docs roundtrip",
                "--instructions", "Research topic Y and export to Docs.",
            ])
            task_id = pack_res["taskId"]

            exported_md = f"# Result: {task_id}\n\n## Findings\n- Verified via Export to Docs.\n"
            rclone_calls = []

            def fake_run(cmd, **kwargs):
                rclone_calls.append(list(cmd))
                subcmd = cmd[1] if len(cmd) > 1 else ""
                if subcmd == "copyto":
                    src, dst = cmd[2], cmd[3]
                    if src == "gdrive:Gemini Export Report.md":
                        self.assertIn("--drive-export-formats", cmd)
                        self.assertIn("md", cmd)
                        Path(dst).write_text(exported_md, encoding="utf-8")
                    elif src.endswith(f"{task_id}.result.md") and not Path(src).exists():
                        Path(dst).write_text(exported_md, encoding="utf-8")
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                if subcmd == "lsjson":
                    target = cmd[2]
                    if target == "gdrive:TEST_BRIDGE/02_OUTBOX":
                        return subprocess.CompletedProcess(
                            cmd,
                            0,
                            stdout=json.dumps([
                                {
                                    "Name": "unrelated_old.result.md",
                                    "Path": "unrelated_old.result.md",
                                    "MimeType": "text/markdown",
                                    "IsDir": False,
                                    "ModTime": "2026-12-02T09:00:00Z",
                                }
                            ]),
                            stderr="",
                        )
                    if target == "gdrive:":
                        return subprocess.CompletedProcess(
                            cmd,
                            0,
                            stdout=json.dumps([
                                {
                                    "Name": "PlainUploaded.md",
                                    "Path": "PlainUploaded.md",
                                    "MimeType": "text/markdown",
                                    "IsDir": False,
                                    "ModTime": "2026-12-02T11:00:00Z",
                                },
                                {
                                    "Name": "Older Note.md",
                                    "Path": "Older Note.md",
                                    "MimeType": "application/vnd.google-apps.document",
                                    "IsDir": False,
                                    "ModTime": "2026-12-01T08:00:00Z",
                                },
                                {
                                    "Name": "Gemini Export Report.md",
                                    "Path": "Gemini Export Report.md",
                                    "MimeType": "application/vnd.google-apps.document",
                                    "IsDir": False,
                                    "ModTime": "2026-12-02T10:15:30Z",
                                },
                                {
                                    "Name": "diagram.png",
                                    "Path": "diagram.png",
                                    "MimeType": "image/png",
                                    "IsDir": False,
                                    "ModTime": "2026-12-02T10:20:00Z",
                                },
                            ]),
                            stderr="",
                        )
                    if target.endswith(f"{task_id}.result.md"):
                        return subprocess.CompletedProcess(
                            cmd,
                            0,
                            stdout=json.dumps([
                                {
                                    "Name": f"{task_id}.result.md",
                                    "IsDir": False,
                                    "ModTime": "2026-12-02T00:00:00Z",
                                }
                            ]),
                            stderr="",
                        )
                    return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with mock.patch.object(
                bridge.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"
            ), mock.patch.object(bridge.subprocess, "run", side_effect=fake_run):
                pull_res = self._run_cli([
                    "pull-doc",
                    "--bridge-root", str(root),
                    "--remote", "gdrive:TEST_BRIDGE",
                    "--task-id", task_id,
                    "--latest",
                    "--collect",
                    "--synthetic",
                ])

            self.assertEqual(pull_res["status"], "OK")
            self.assertEqual(pull_res["command"], "pull-doc")
            self.assertEqual(pull_res["source_doc"], "gdrive:Gemini Export Report.md")
            self.assertEqual(pull_res["channel"], "web-gemini-export-doc")
            self.assertTrue(pull_res["collected"])
            self.assertEqual(pull_res["lease"]["holder"], "idle")

            archived = root / "03_ARCHIVE" / task_id / f"{task_id}.result.md"
            self.assertTrue(archived.is_file())
            self.assertIn("Verified via Export to Docs.", archived.read_text(encoding="utf-8"))

            events_file = Path(tmp) / "telemetry" / "offload_events.jsonl"
            events = [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines() if line.strip()]
            channels = [ev["channel"] for ev in events if ev["task_id"] == task_id]
            self.assertIn("web-gemini-export-doc", channels)

            lsjson_doc_cmds = [
                c for c in rclone_calls if len(c) > 1 and c[1] == "lsjson" and "--files-only" in c
            ]
            self.assertEqual(len(lsjson_doc_cmds), 2)
            self.assertIn("--max-depth", lsjson_doc_cmds[0])
            self.assertIn("--drive-export-formats", lsjson_doc_cmds[0])

    def test_submit_clipboard_uses_detect_display_env_and_handles_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bridge"
            self._run_cli(["init", "--bridge-root", str(root), "--no-sync"])
            pack_res = self._run_cli([
                "pack",
                "--bridge-root", str(root),
                "--no-sync",
                "--synthetic",
                "--type", "research",
                "--title", "Clipboard submit test",
                "--instructions", "Return summary.",
            ])
            task_id = pack_res["taskId"]

            captured_envs = []
            captured_cmds = []

            def fake_clip_run(cmd, **kwargs):
                captured_cmds.append(list(cmd))
                captured_envs.append(dict(kwargs.get("env") or {}))
                if cmd[0].endswith("xclip"):
                    return subprocess.CompletedProcess(
                        cmd, 0, stdout=f"# Result: {task_id}\n\nCopied from Gemini.\n", stderr=""
                    )
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="no clip")

            fake_env = {"DISPLAY": ":1", "XAUTHORITY": "/run/user/1000/gdm/Xauthority", "PATH": "/usr/bin"}
            with mock.patch.object(
                bridge.web_relay, "detect_display_env", return_value=fake_env
            ), mock.patch.object(
                bridge.shutil, "which", side_effect=lambda name: "/usr/bin/xclip" if name == "xclip" else None
            ), mock.patch.object(bridge.subprocess, "run", side_effect=fake_clip_run):
                sub_res = self._run_cli([
                    "submit",
                    "--bridge-root", str(root),
                    "--no-sync",
                    "--task-id", task_id,
                    "--clipboard",
                ])

            self.assertEqual(sub_res["status"], "OK")
            self.assertEqual(sub_res["source"], "clipboard")
            self.assertEqual(sub_res["clipboard_tool"], "xclip")
            self.assertEqual(captured_cmds[0], ["/usr/bin/xclip", "-o", "-selection", "clipboard"])
            self.assertEqual(captured_envs[0].get("DISPLAY"), ":1")
            out_txt = (root / "02_OUTBOX" / f"{task_id}.result.md").read_text(encoding="utf-8")
            self.assertIn("Copied from Gemini.", out_txt)

            # Empty clipboard fails cleanly
            err_buf = io.StringIO()
            with mock.patch.object(
                bridge.web_relay, "detect_display_env", return_value=fake_env
            ), mock.patch.object(
                bridge.shutil, "which", side_effect=lambda name: "/usr/bin/xsel" if name == "xsel" else None
            ), mock.patch.object(
                bridge.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(["xsel", "-ob"], 0, stdout="   \n", stderr=""),
            ), mock.patch.object(sys, "stderr", err_buf):
                rc_empty = bridge.main([
                    "submit",
                    "--bridge-root", str(root),
                    "--no-sync",
                    "--task-id", task_id,
                    "--clipboard",
                ])
            self.assertEqual(rc_empty, 1)
            self.assertIn("Clipboard is empty", err_buf.getvalue())


class SecurityAndReliabilityRegressionTests(unittest.TestCase):
    def _run_cli(self, argv: list) -> dict:
        buf = io.StringIO()
        with mock.patch.object(sys, "stdout", buf):
            rc = bridge.main(argv)
        self.assertEqual(rc, 0)
        return json.loads(buf.getvalue())

    def _run_cli_err(self, argv: list) -> str:
        err_buf = io.StringIO()
        with mock.patch.object(sys, "stderr", err_buf):
            rc = bridge.main(argv)
        self.assertEqual(rc, 1)
        return err_buf.getvalue()

    def test_p0_1_task_id_traversal_and_ensure_within(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bridge"
            self._run_cli(["init", "--bridge-root", str(root), "--no-sync"])

            bad_ids = [
                "../escape",
                "../../etc/passwd",
                "foo/bar",
                "foo\\bar",
                "..",
                ".hidden_dot",
                "-leading_dash",
                "a" * 129,
            ]
            for bad_id in bad_ids:
                with self.assertRaises(bridge.BridgeError):
                    bridge._validate_task_id(bad_id)

                with mock.patch.object(sys, "stdin", io.StringIO("# Result: x\nok\n")):
                    err_submit = self._run_cli_err([
                        "submit", "--bridge-root", str(root), "--no-sync", f"--task-id={bad_id}", "--file", "-"
                    ])
                self.assertIn("Invalid task_id", err_submit)

                err_relay = self._run_cli_err([
                    "relay", "--bridge-root", str(root), "--no-sync", f"--task-id={bad_id}", "--mode", "bundle"
                ])
                self.assertIn("Invalid task_id", err_relay)

                err_pull = self._run_cli_err([
                    "pull-doc", "--bridge-root", str(root), "--no-sync", f"--task-id={bad_id}", "--latest"
                ])
                self.assertIn("Invalid task_id", err_pull)

                err_collect = self._run_cli_err([
                    "collect", "--bridge-root", str(root), "--no-sync", f"--task-id={bad_id}"
                ])
                self.assertIn("Invalid task_id", err_collect)

            # _ensure_within rejects paths escaping base (including via symlinks)
            base_dir = root / "02_OUTBOX"
            outside = Path(tmp) / "outside_secret.txt"
            outside.write_text("secret", encoding="utf-8")
            with self.assertRaises(bridge.BridgeError):
                bridge._ensure_within(base_dir, outside)

            symlink_target = base_dir / "bad_link.result.md"
            symlink_target.symlink_to(outside)
            with self.assertRaises(bridge.BridgeError):
                bridge._ensure_within(base_dir, symlink_target)

            # watch rejects malicious remote filename without writing outside bridge
            def fake_watch_lsjson(remote_dir: str):
                if remote_dir.endswith("/02_OUTBOX"):
                    return [{"Name": "sub/evil.result.md", "Path": "sub/evil.result.md", "IsDir": False}]
                return []

            with mock.patch.object(bridge, "_rclone_lsjson_dir", side_effect=fake_watch_lsjson):
                watch_res = self._run_cli(["watch", "--bridge-root", str(root), "--once"])
            self.assertEqual(watch_res["collected_count"], 0)
            errors_by_id = {e["taskId"]: e["error"] for e in watch_res["errors"]}
            self.assertIn("sub/evil", errors_by_id)
            self.assertIn("Invalid task_id", errors_by_id["sub/evil"])
            self.assertIn("bad_link", errors_by_id)
            self.assertIn("escapes bridge directory", errors_by_id["bad_link"])

    def test_p0_2_collecting_non_active_task_preserves_active_lease_and_slots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bridge"
            self._run_cli(["init", "--bridge-root", str(root), "--no-sync"])

            # Pack task 1, then override with task 2 (task 2 holds active lease and slots)
            pack_1 = self._run_cli([
                "pack", "--bridge-root", str(root), "--no-sync",
                "--type", "research", "--title", "Older task", "--instructions", "Old task work.",
            ])
            tid_1 = pack_1["taskId"]

            pack_2 = self._run_cli([
                "pack", "--bridge-root", str(root), "--no-sync", "--force",
                "--type", "architecture", "--title", "Active task", "--instructions", "Active task work.",
            ])
            tid_2 = pack_2["taskId"]

            # Submit & collect tid_1 while tid_2 holds the lease
            with mock.patch.object(sys, "stdin", io.StringIO(f"# Result: {tid_1}\nOld done.\n")):
                self._run_cli(["submit", "--bridge-root", str(root), "--no-sync", "--task-id", tid_1, "--file", "-"])
            collect_1 = self._run_cli(["collect", "--bridge-root", str(root), "--no-sync", "--task-id", tid_1])

            self.assertFalse(collect_1["lease_released"])
            self.assertEqual(collect_1["lease"]["holder"], "gemini")
            self.assertEqual(collect_1["lease"]["task_id"], tid_2)
            active_slot = (root / "06_GEM_SLOTS" / "02_ACTIVE_TASK.txt").read_text(encoding="utf-8")
            self.assertIn(tid_2, active_slot)

            # Now collect active task tid_2 -> lease resets to idle AND slots reset to idle
            with mock.patch.object(sys, "stdin", io.StringIO(f"# Result: {tid_2}\nActive done.\n")):
                self._run_cli(["submit", "--bridge-root", str(root), "--no-sync", "--task-id", tid_2, "--file", "-"])
            collect_2 = self._run_cli(["collect", "--bridge-root", str(root), "--no-sync", "--task-id", tid_2])

            self.assertTrue(collect_2["lease_released"])
            self.assertEqual(collect_2["lease"]["holder"], "idle")
            for slot_name in bridge.GEM_DYNAMIC_SLOT_FILES:
                slot_txt = (root / "06_GEM_SLOTS" / slot_name).read_text(encoding="utf-8")
                self.assertEqual(slot_txt, bridge.GEM_IDLE_PLACEHOLDERS[slot_name])

    def test_p1_1_prefixed_env_vars_refresh_token_extra_context_and_telemetry_note(self) -> None:
        raw_refresh = "1//0g" + "StandaloneGoogleRefreshToken1234567890"
        sample = "\n".join([
            "GEMINI_API_KEY=secret_gemini_value_123",
            "DEEPSEEK_API_KEY='secret_deepseek_value_456'",
            'GOOGLE_CLIENT_SECRET="secret_google_client_789"',
            "DB_PASSWORD=super_secret_db_pass",
            "BYBIT_SECRET_KEY=bybit_secret_key_abcdef",
            json.dumps({"GEMINI_API_KEY": "json_gemini_secret_999", "refresh_token": raw_refresh}),
            f"token={raw_refresh}",
        ])
        redacted, count = sanitizer.redact_text(sample)
        self.assertGreaterEqual(count, 8)
        for leaked in (
            "secret_gemini_value_123",
            "secret_deepseek_value_456",
            "secret_google_client_789",
            "super_secret_db_pass",
            "bybit_secret_key_abcdef",
            "json_gemini_secret_999",
            raw_refresh,
        ):
            self.assertNotIn(leaked, redacted)
        self.assertIn("<REDACTED_GOOGLE_REFRESH_TOKEN>", redacted)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bridge"
            self._run_cli(["init", "--bridge-root", str(root), "--no-sync"])

            # --extra-context rejects excluded filenames and binary content
            for bad_name in (".env", "rclone.conf", "server.pem", "private.key"):
                bad_file = Path(tmp) / bad_name
                bad_file.write_text("SECRET=12345678\n", encoding="utf-8")
                err = self._run_cli_err([
                    "pack", "--bridge-root", str(root), "--no-sync",
                    "--type", "research", "--title", "Bad extra",
                    "--extra-context", str(bad_file),
                    "--instructions", "Test",
                ])
                self.assertIn("rejected by sanitizer", err)

            bin_file = Path(tmp) / "notes.txt"
            bin_file.write_bytes(b"HEADER\x00\xff\xfeBINARY")
            err_bin = self._run_cli_err([
                "pack", "--bridge-root", str(root), "--no-sync",
                "--type", "research", "--title", "Binary extra",
                "--extra-context", str(bin_file),
                "--instructions", "Test",
            ])
            self.assertIn("rejected by sanitizer", err_bin)

            # Telemetry note is redacted via sanitizer.redact_text() before analytics.record_event
            leaked_key = "AIza" + "SyTelemetrySecretValue1234567890"
            self._run_cli([
                "pack", "--bridge-root", str(root), "--no-sync", "--synthetic",
                "--type", "research",
                "--title", f"Audit GEMINI_API_KEY={leaked_key}",
                "--instructions", "Check telemetry redaction.",
            ])
            events_file = Path(tmp) / "telemetry" / "offload_events.jsonl"
            events_raw = events_file.read_text(encoding="utf-8")
            self.assertNotIn(leaked_key, events_raw)
            self.assertIn("[REDACTED_GOOGLE_API_KEY]", events_raw)

    def test_p1_2_lsjson_mime_filter_and_result_header_verification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bridge"
            self._run_cli(["init", "--bridge-root", str(root), "--no-sync"])
            pack_res = self._run_cli([
                "pack", "--bridge-root", str(root), "--no-sync", "--synthetic",
                "--type", "research", "--title", "Header check", "--instructions", "Check header.",
            ])
            task_id = pack_res["taskId"]

            # lsjson strictly skips plain text/markdown files and selects Google Doc MIME only
            def fake_lsjson_mixed(cmd, **kwargs):
                subcmd = cmd[1] if len(cmd) > 1 else ""
                if subcmd == "lsjson":
                    target = cmd[2]
                    if target == "gdrive:":
                        return subprocess.CompletedProcess(
                            cmd,
                            0,
                            stdout=json.dumps([
                                {
                                    "Name": "UploadedPlain.md",
                                    "Path": "UploadedPlain.md",
                                    "MimeType": "text/markdown",
                                    "IsDir": False,
                                    "ModTime": "2026-12-02T12:00:00Z",
                                },
                                {
                                    "Name": "ExportedGoogleDoc.md",
                                    "Path": "ExportedGoogleDoc.md",
                                    "MimeType": "application/vnd.google-apps.document",
                                    "IsDir": False,
                                    "ModTime": "2026-12-02T11:00:00Z",
                                },
                            ]),
                            stderr="",
                        )
                    return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
                if subcmd == "copyto":
                    src, dst = cmd[2], cmd[3]
                    if src == "gdrive:ExportedGoogleDoc.md":
                        Path(dst).write_text("# Wrong Doc\n\nNo matching result header here.\n", encoding="utf-8")
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with mock.patch.object(
                bridge.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"
            ), mock.patch.object(bridge.subprocess, "run", side_effect=fake_lsjson_mixed):
                err_hdr = self._run_cli_err([
                    "pull-doc", "--bridge-root", str(root), "--remote", "gdrive:TEST_BRIDGE",
                    "--task-id", task_id, "--latest",
                ])
            self.assertIn("missing '# Result:", err_hdr)
            self.assertFalse((root / "02_OUTBOX" / f"{task_id}.result.md").exists())

            # With --allow-unmatched-header, pull-doc succeeds
            with mock.patch.object(
                bridge.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"
            ), mock.patch.object(bridge.subprocess, "run", side_effect=fake_lsjson_mixed):
                ok_override = self._run_cli([
                    "pull-doc", "--bridge-root", str(root), "--remote", "gdrive:TEST_BRIDGE",
                    "--task-id", task_id, "--latest", "--allow-unmatched-header",
                ])
            self.assertEqual(ok_override["source_doc"], "gdrive:ExportedGoogleDoc.md")
            self.assertTrue((root / "02_OUTBOX" / f"{task_id}.result.md").is_file())

    def test_p1_3_flock_mtime_zero_tolerance_and_unlock_resets_slots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bridge"
            self._run_cli(["init", "--bridge-root", str(root), "--no-sync"])
            repo = Path(tmp) / "proj"
            repo.mkdir()
            (repo / "m.py").write_text("x = 1\n", encoding="utf-8")

            flock_calls = []
            orig_flock = bridge.fcntl.flock

            def spy_flock(fd, op):
                flock_calls.append(op)
                return orig_flock(fd, op)

            with mock.patch.object(bridge.fcntl, "flock", side_effect=spy_flock):
                pack_res = self._run_cli([
                    "pack", "--bridge-root", str(root), "--no-sync",
                    "--type", "research", "--title", "Lock test", "--project", str(repo),
                    "--instructions", "Test flock.",
                ])
                tid = pack_res["taskId"]
                self.assertIn(bridge.fcntl.LOCK_EX, flock_calls)
                self.assertTrue((root / "00_STATE" / ".bridge.lock").is_file())

                # Verify unlock resets 06_GEM_SLOTS and syncs them via rclone copyto
                copyto_dsts = []

                def fake_unlock_run(cmd, **kwargs):
                    if len(cmd) > 3 and cmd[1] == "copyto":
                        copyto_dsts.append(cmd[3])
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

                with mock.patch.object(
                    bridge.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"
                ), mock.patch.object(bridge.subprocess, "run", side_effect=fake_unlock_run):
                    self._run_cli(["unlock", "--bridge-root", str(root), "--remote", "gdrive:TEST_BRIDGE"])

                for slot_name in bridge.GEM_DYNAMIC_SLOT_FILES:
                    self.assertEqual(
                        (root / "06_GEM_SLOTS" / slot_name).read_text(encoding="utf-8"),
                        bridge.GEM_IDLE_PLACEHOLDERS[slot_name],
                    )
                    self.assertIn(f"gdrive:TEST_BRIDGE/06_GEM_SLOTS/{slot_name}", copyto_dsts)

                # Verify watch --once also acquires flock and does not deadlock when calling _collect_task
                with mock.patch.object(sys, "stdin", io.StringIO(f"# Result: {tid}\nDone.\n")):
                    self._run_cli(["submit", "--bridge-root", str(root), "--no-sync", "--task-id", tid, "--file", "-"])
                watch_res = self._run_cli(["watch", "--bridge-root", str(root), "--no-sync", "--once"])
                self.assertEqual(watch_res["collected_count"], 1)

            # Verify _rclone_pull_if_newer pulls within <0.5s mtime difference and on size mismatch
            local_lease = root / "00_STATE" / "LEASE.json"
            os.utime(local_lease, (1700000000.0, 1700000000.0))
            local_size = local_lease.stat().st_size

            # 0.1s newer (previously skipped due to + 0.5 guard!)
            remote_item_01s = {
                "Name": "LEASE.json",
                "Size": local_size,
                "ModTime": "2023-11-14T22:13:20.100000Z",  # 1700000000.1
            }
            with mock.patch.object(bridge, "_rclone_lsjson_item", return_value=remote_item_01s), mock.patch.object(
                bridge, "_rclone_copyto", side_effect=lambda s, d: Path(d).write_text('{"holder":"idle"}\n', encoding="utf-8")
            ) as mock_ct:
                pulled = bridge._rclone_pull_if_newer("gdrive:TEST/00_STATE/LEASE.json", local_lease)
            self.assertTrue(pulled)
            mock_ct.assert_called_once()

            # Older timestamp but different Size still pulls
            os.utime(local_lease, (1700000010.0, 1700000010.0))
            remote_item_diff_size = {
                "Name": "LEASE.json",
                "Size": local_lease.stat().st_size + 15,
                "ModTime": "2023-11-14T22:13:20Z",
            }
            with mock.patch.object(bridge, "_rclone_lsjson_item", return_value=remote_item_diff_size), mock.patch.object(
                bridge, "_rclone_copyto", side_effect=lambda s, d: Path(d).write_text('{"holder":"gemini"}\n', encoding="utf-8")
            ) as mock_ct2:
                pulled2 = bridge._rclone_pull_if_newer("gdrive:TEST/00_STATE/LEASE.json", local_lease)
            self.assertTrue(pulled2)
            mock_ct2.assert_called_once()

    def test_p2_2_rclone_argument_injection_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bridge"
            self._run_cli(["init", "--bridge-root", str(root), "--no-sync"])

            err_remote = self._run_cli_err(["status", "--bridge-root", str(root), "--remote=--config=/tmp/evil"])
            self.assertIn("must not start with '-'", err_remote)

            err_search = self._run_cli_err([
                "pull-doc", "--bridge-root", str(root), "--task-id", "valid_1", "--search-root=-o"
            ])
            self.assertIn("must not start with '-'", err_search)

            err_mount = self._run_cli_err(["mount", "--dir=-o"])
            self.assertIn("must not start with '-'", err_mount)

            for fn, args in (
                (bridge._rclone_mkdir, ("-evil",)),
                (bridge._rclone_copyto, ("--help", "dst")),
                (bridge._rclone_copyto, ("src", "-dst")),
                (bridge._rclone_lsjson_dir, ("-x",)),
                (bridge._rclone_delete_if_exists, ("-del",)),
            ):
                with self.assertRaises(bridge.BridgeError):
                    fn(*args)

    def test_browser_harness_auto_routing_and_token_estimator_alignment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bridge"
            repo = Path(tmp) / "sample_repo"
            repo.mkdir()
            (repo / "core.py").write_text("def compute():\n    return 123\n", encoding="utf-8")

            self._run_cli(["init", "--bridge-root", str(root), "--no-sync"])
            pack_res = self._run_cli([
                "pack", "--bridge-root", str(root), "--no-sync", "--synthetic",
                "--type", "architecture", "--title", "Harness routing test",
                "--project", str(repo),
                "--instructions", "Review core.py via browser-harness.",
            ])
            task_id = pack_res["taskId"]

            harness_calls = []

            def fake_harness(**kwargs):
                harness_calls.append(kwargs)
                return {
                    "result_md": f"# Result: {task_id}\n\nHarness output ok.\n",
                    "selected_model": "4 Neon",
                    "fallback_used": False,
                    "latency_s": 4.2,
                    "raw_chars": len(kwargs.get("task_text", "")),
                    "result_chars": 40,
                }

            with mock.patch.object(bridge, "_playwright_available", return_value=False), mock.patch.object(
                bridge, "_is_cdp_reachable", return_value=False
            ), mock.patch.object(
                bridge.web_relay, "is_browser_harness_available", return_value=True, create=True
            ), mock.patch.object(
                bridge.web_relay, "relay_via_browser_harness", side_effect=fake_harness, create=True
            ):
                relay_res = self._run_cli([
                    "relay", "--bridge-root", str(root), "--no-sync",
                    "--task-id", task_id, "--mode", "auto",
                ])

            self.assertEqual(relay_res["mode"], "browser-harness")
            self.assertEqual(len(harness_calls), 1)
            call_kw = harness_calls[0]
            self.assertEqual(call_kw["task_id"], task_id)
            self.assertEqual(call_kw["gemini_url"], bridge.DEFAULT_GEMINI_APP_URL)
            self.assertEqual(call_kw["snapshot_path"].name, "03_CODE_SNAPSHOT.txt")
            self.assertNotEqual(call_kw["snapshot_path"], root.resolve() / "06_GEM_SLOTS" / "03_CODE_SNAPSHOT.txt")
            self.assertNotIn("def compute():", call_kw["task_text"])
            self.assertTrue((root / "02_OUTBOX" / f"{task_id}.result.md").is_file())

            # Token estimator aligns with analytics.estimate_tokens when analytics is importable
            cjk_text = "测试中文上下文卸载估算" * 100
            est_bridge = bridge._estimate_saved_tokens(
                snapshot_bytes=0,
                diff_bytes=0,
                inbox_bytes=len(cjk_text.encode("utf-8")),
                task_type="blind-audit",
                context_text=cjk_text,
            )
            import analytics
            expected = max(500, analytics.estimate_tokens(cjk_text))
            self.assertEqual(est_bridge, expected)

    def test_ego_browser_auto_routing_assets_and_macos_clipboard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "bridge"
            self._run_cli(["init", "--bridge-root", str(root), "--no-sync"])
            extra_csv = Path(tmp).resolve() / "metrics.csv"
            extra_csv.write_text("col1,col2\n1,2\n", encoding="utf-8")

            pack_res = self._run_cli([
                "pack", "--bridge-root", str(root), "--no-sync", "--synthetic",
                "--type", "content-draft", "--title", "Ego browser relay test",
                "--instructions", "Draft report and plot chart.",
            ])
            task_id = pack_res["taskId"]

            ego_calls = []

            def fake_ego(**kwargs):
                ego_calls.append(kwargs)
                assets_dir = Path(kwargs["assets_out_dir"])
                assets_dir.mkdir(parents=True, exist_ok=True)
                img_path = assets_dir / "gemini_asset_01.png"
                img_path.write_bytes(b"\x89PNG\r\n\x1a\nfake")
                return {
                    "result_md": f"# Result: {task_id}\n\nEgo browser output ok.\n",
                    "selected_model": "4 Neon",
                    "fallback_used": False,
                    "latency_s": 5.1,
                    "raw_chars": 200,
                    "result_chars": 40,
                    "saved_assets": [str(img_path)],
                    "chat_url": "https://gemini.google.com/app/test123",
                }

            with mock.patch.object(
                bridge, "_effective_no_launch_from_policy", return_value=False
            ), mock.patch.object(bridge, "_playwright_available", return_value=False), mock.patch.object(
                bridge, "_is_cdp_reachable", return_value=False
            ), mock.patch.object(
                bridge.web_relay, "is_browser_harness_available", return_value=False, create=True
            ), mock.patch.object(
                bridge.web_relay, "is_ego_browser_available", return_value=True, create=True
            ), mock.patch.object(
                bridge.web_relay, "relay_via_ego_browser", side_effect=fake_ego, create=True
            ):
                relay_res = self._run_cli([
                    "relay", "--bridge-root", str(root), "--no-sync",
                    "--task-id", task_id, "--mode", "auto",
                    "--attach", str(extra_csv),
                ])

            self.assertEqual(relay_res["mode"], "ego-browser")
            self.assertEqual(len(ego_calls), 1)
            staged, = ego_calls[0]["extra_attachments"]
            self.assertEqual(staged.name, extra_csv.name)
            self.assertNotEqual(staged, extra_csv)
            self.assertEqual(len(relay_res["saved_assets"]), 1)

            collect_res = self._run_cli([
                "collect", "--bridge-root", str(root), "--no-sync", "--synthetic",
                "--task-id", task_id,
            ])
            self.assertEqual(collect_res["status"], "OK")
            self.assertTrue((root / "03_ARCHIVE" / task_id / "assets" / "gemini_asset_01.png").is_file())
            self.assertFalse((root / "02_OUTBOX" / f"{task_id}_assets").exists())

            # macOS pbpaste clipboard support without X11/Wayland
            with mock.patch.object(bridge.sys, "platform", "darwin"), mock.patch.object(
                bridge.web_relay, "detect_display_env", return_value={"PATH": "/usr/bin"}
            ), mock.patch.object(
                bridge.shutil, "which", side_effect=lambda name: "/usr/bin/pbpaste" if name == "pbpaste" else None
            ), mock.patch.object(
                bridge.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(["/usr/bin/pbpaste"], 0, stdout="macOS clip ok\n", stderr=""),
            ):
                txt, tool = bridge._read_clipboard()
            self.assertEqual(tool, "pbpaste")
            self.assertIn("macOS clip ok", txt)

            # Verify ego-browser script generator includes live gem-menu-item[role="menuitemradio"] selector
            script = web_relay._build_ego_browser_relay_script(
                task_id=task_id,
                task_text="hello",
                attachments=[],
                assets_out_dir="",
                gemini_url="https://gemini.google.com/app",
                candidates=["4 Neon", "4 Carbon", "4 Hydrogen"],
                thinking="High",
                timeout=120,
                tool_mode="create_image",
            )
            self.assertIn('gem-menu-item[role="menuitemradio"]', script)
            self.assertIn("saveGeneratedAssets", script)
            self.assertIn("create_image", script)
            self.assertIn("i encountered an error doing what you asked", script)

            # Verify ego-browser relay parses AGY_RELAY_RESULT_JSON emitted on stderr
            fake_proc = subprocess.CompletedProcess(
                ["/usr/local/bin/ego-browser", "nodejs"],
                0,
                stdout="",
                stderr='AGY_RELAY_RESULT_JSON:{"ok":true,"result_md":"# Result: t1\\n\\nFrom stderr ok.","selected_model":"4 Neon","fallback_used":false,"latency_s":3.2,"saved_assets":[],"chat_url":"https://gemini.google.com/app/abc"}\n',
            )
            with mock.patch.object(
                web_relay, "_resolve_ego_browser_bin", return_value=Path("/usr/local/bin/ego-browser")
            ), mock.patch.object(web_relay.subprocess, "run", return_value=fake_proc):
                stderr_res = web_relay.relay_via_ego_browser("t1", "hi")
            self.assertIn("From stderr ok.", stderr_res["result_md"])


class DevToolsActivePortTests(unittest.TestCase):
    def test_read_devtools_active_port_builds_ws_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dtp = Path(tmp) / "DevToolsActivePort"
            dtp.write_text("35781\n/devtools/browser/309c1176-1234-4abc-9999-deadbeef0001\n", encoding="utf-8")
            parsed = web_relay.read_devtools_active_port(dtp)
            self.assertIsNotNone(parsed)
            assert parsed is not None
            self.assertEqual(parsed.port, 35781)
            self.assertEqual(parsed.ws_path, "/devtools/browser/309c1176-1234-4abc-9999-deadbeef0001")
            self.assertEqual(
                parsed.browser_ws_url,
                "ws://127.0.0.1:35781/devtools/browser/309c1176-1234-4abc-9999-deadbeef0001",
            )
            self.assertEqual(
                parsed.redacted_ws_url,
                "ws://127.0.0.1:35781/devtools/browser/<redacted>",
            )

    def test_read_devtools_active_port_missing_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(web_relay.read_devtools_active_port(Path(tmp) / "missing_DevToolsActivePort"))

    def test_read_devtools_active_port_rejects_non_loopback_and_crlf_injection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_payloads = [
                b"35781\r\n/devtools/browser/abc\r\n",
                b"35781\n/devtools/browser/abc\x00def\n",
                b"35781\nws://evil.example:9222/devtools/browser/abc\n",
                b"evil.example:35781\n/devtools/browser/abc\n",
                b"35781\n/devtools/browser/abc extra\n",
                b" 35781\n/devtools/browser/abc\n",
                b"35781\n",
                b"",
                b"35781\n/devtools/browser/abc\nextra_line\n",
            ]
            for idx, payload in enumerate(bad_payloads):
                dtp = Path(tmp) / f"dtp_{idx}"
                dtp.write_bytes(payload)
                self.assertIsNone(
                    web_relay.read_devtools_active_port(dtp),
                    f"Expected None for payload #{idx}: {payload!r}",
                )

    def test_read_devtools_active_port_rejects_bad_ws_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_paths = [
                "/devtools/page/1234",
                "/devtools/browser/",
                "/devtools/browser/uuid?inject=1",
                "/devtools/browser/uuid#frag",
                "/devtools/browser/uuid/sub",
                "devtools/browser/uuid",
            ]
            for idx, ws_path in enumerate(bad_paths):
                dtp = Path(tmp) / f"bad_ws_{idx}"
                dtp.write_text(f"35781\n{ws_path}\n", encoding="utf-8")
                self.assertIsNone(web_relay.read_devtools_active_port(dtp), f"Rejected ws_path: {ws_path}")

    def test_read_devtools_active_port_rejects_invalid_port(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for idx, bad_port in enumerate(("0", "-1", "65536", "99999", "notaport", "127.0.0.1:9222")):
                dtp = Path(tmp) / f"bad_port_{idx}"
                dtp.write_text(f"{bad_port}\n/devtools/browser/uuid-1\n", encoding="utf-8")
                self.assertIsNone(web_relay.read_devtools_active_port(dtp), f"Rejected port: {bad_port}")

    def test_stale_active_port_is_not_reported_ready(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dtp = Path(tmp) / "DevToolsActivePort"
            dtp.write_text("35781\n/devtools/browser/stale-uuid-9999\n", encoding="utf-8")

            with mock.patch.object(
                web_relay, "_probe_cdp_http_status", return_value=(None, None, "Connection refused")
            ), mock.patch.object(
                web_relay.socket, "create_connection", side_effect=OSError("Connection refused")
            ):
                disc = web_relay.discover_cdp_endpoint(
                    cdp_url="http://127.0.0.1:9222",
                    active_port_file=dtp,
                )

            self.assertEqual(disc["state"], "stale")
            self.assertFalse(disc["reachable"])
            self.assertIsNone(disc["browser_ws_url"])
            self.assertEqual(disc["source"], "DevToolsActivePort")
            self.assertEqual(disc["port"], 35781)
            self.assertNotIn("stale-uuid-9999", disc["redacted_ws_url"])


class CdpDiscoveryAndAllowLifecycleTests(unittest.TestCase):
    def _run_cli(self, argv: list) -> dict:
        buf = io.StringIO()
        with mock.patch.object(sys, "stdout", buf):
            rc = bridge.main(argv)
        self.assertEqual(rc, 0)
        return json.loads(buf.getvalue())

    def test_json_version_404_falls_back_to_active_port_ws(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dtp = Path(tmp) / "DevToolsActivePort"
            uuid_secret = "309c1176-5555-4444-8888-abcdef123456"
            dtp.write_text(f"35781\n/devtools/browser/{uuid_secret}\n", encoding="utf-8")

            fake_sock = mock.MagicMock()
            fake_sock.__enter__.return_value = fake_sock
            fake_sock.__exit__.return_value = False

            with mock.patch.object(
                web_relay, "_probe_cdp_http_status", return_value=(404, None, "HTTP 404: Not Found")
            ), mock.patch.object(
                web_relay.socket, "create_connection", return_value=fake_sock
            ) as mock_conn:
                disc = web_relay.discover_cdp_endpoint(
                    cdp_url="http://127.0.0.1:35781",
                    active_port_file=dtp,
                )

            mock_conn.assert_called_once()
            self.assertEqual(mock_conn.call_args[0][0], ("127.0.0.1", 35781))
            self.assertEqual(disc["state"], "ws_available")
            self.assertTrue(disc["reachable"])
            self.assertEqual(disc["source"], "DevToolsActivePort")
            self.assertEqual(disc["browser_ws_url"], f"ws://127.0.0.1:35781/devtools/browser/{uuid_secret}")
            self.assertEqual(disc["redacted_ws_url"], "ws://127.0.0.1:35781/devtools/browser/<redacted>")

            # HTTP 404 without DevToolsActivePort must NOT guess a browser UUID
            missing_dtp = Path(tmp) / "missing_dtp"
            with mock.patch.object(
                web_relay, "_probe_cdp_http_status", return_value=(404, None, "HTTP 404: Not Found")
            ):
                disc_missing = web_relay.discover_cdp_endpoint(
                    cdp_url="http://127.0.0.1:35781",
                    active_port_file=missing_dtp,
                )
            self.assertEqual(disc_missing["state"], "unreachable")
            self.assertFalse(disc_missing["reachable"])
            self.assertIsNone(disc_missing["browser_ws_url"])

    def test_json_version_200_uses_websocket_debugger_url(self) -> None:
        ws_url = "ws://127.0.0.1:9222/devtools/browser/live-uuid-0001"
        with mock.patch.object(
            web_relay,
            "_probe_cdp_http_status",
            return_value=(200, {"Browser": "Chrome/130.0", "webSocketDebuggerUrl": ws_url}, ""),
        ):
            disc = web_relay.discover_cdp_endpoint(cdp_url="http://127.0.0.1:9222")

        self.assertEqual(disc["state"], "http_ok")
        self.assertTrue(disc["reachable"])
        self.assertEqual(disc["browser_ws_url"], ws_url)
        self.assertEqual(disc["redacted_ws_url"], "ws://127.0.0.1:9222/devtools/browser/<redacted>")

        # Reject non-loopback webSocketDebuggerUrl from /json/version
        with mock.patch.object(
            web_relay,
            "_probe_cdp_http_status",
            return_value=(
                200,
                {"Browser": "Chrome/130.0", "webSocketDebuggerUrl": "ws://evil.example:9222/devtools/browser/x"},
                "",
            ),
        ):
            bad_disc = web_relay.discover_cdp_endpoint(cdp_url="http://127.0.0.1:9222")
        self.assertEqual(bad_disc["state"], "invalid_endpoint")
        self.assertFalse(bad_disc["reachable"])
        self.assertIsNone(bad_disc["browser_ws_url"])

    def test_http_403_maps_to_permission_blocked(self) -> None:
        with mock.patch.object(
            web_relay, "_probe_cdp_http_status", return_value=(403, None, "HTTP 403: Forbidden")
        ):
            disc = web_relay.discover_cdp_endpoint(cdp_url="http://127.0.0.1:35781")
            bridge_st = bridge._discover_cdp_status("http://127.0.0.1:35781")

        self.assertEqual(disc["state"], "permission_blocked")
        self.assertFalse(disc["reachable"])
        self.assertIn("permission_blocked", disc["detail"])
        self.assertEqual(bridge_st["state"], "permission_blocked")
        self.assertFalse(bridge_st["reachable"])

    def test_short_status_probe_does_not_wait_for_allow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dtp = Path(tmp) / "DevToolsActivePort"
            dtp.write_text("35781\n/devtools/browser/secret-browser-uuid\n", encoding="utf-8")

            fake_sock = mock.MagicMock()
            fake_sock.__enter__.return_value = fake_sock
            fake_sock.__exit__.return_value = False

            seen_timeouts = []

            def fake_probe(cdp_url: str, timeout: float = 2.0):
                seen_timeouts.append(timeout)
                return (404, None, "HTTP 404")

            fake_harness_st = {
                "installed": True,
                "daemon_alive": True,
                "browser_ready": False,
                "chrome_running": True,
                "permission_blocked": False,
                "usable": True,
                "needs_connect": True,
                "detail": "awaiting first connect",
            }
            with mock.patch.object(
                web_relay, "_probe_cdp_http_status", side_effect=fake_probe
            ), mock.patch.object(
                web_relay.socket, "create_connection", return_value=fake_sock
            ), mock.patch.object(
                web_relay, "get_browser_harness_status", return_value=fake_harness_st
            ), mock.patch.object(
                web_relay, "_playwright_available", return_value=True
            ), mock.patch.object(
                web_relay.subprocess, "Popen", side_effect=AssertionError("Must not launch Chrome")
            ):
                # Also verify playwright connect_over_cdp is never called on ws_available status check
                fake_pw_pkg = mock.MagicMock()
                fake_pw_pkg.sync_api.sync_playwright.side_effect = AssertionError(
                    "browser status must not open Playwright WS probe on default Chrome"
                )
                with mock.patch.dict(
                    sys.modules, {"playwright": fake_pw_pkg, "playwright.sync_api": fake_pw_pkg.sync_api}
                ):
                    st = web_relay.browser_status(
                        cdp_url="http://127.0.0.1:35781",
                        active_port_file=dtp,
                    )

            self.assertEqual(seen_timeouts, [web_relay.DEFAULT_STATUS_PROBE_TIMEOUT_SECONDS])
            self.assertLessEqual(seen_timeouts[0], 2.0)
            self.assertTrue(st["cdp_reachable"])
            self.assertTrue(st["authorization_required"])
            self.assertIn("browser connect", st["recommended_action"])
            self.assertEqual(st["existing_chrome"]["state"], "ws_available")
            self.assertNotIn("secret-browser-uuid", json.dumps(st))

            # CLI browser status passes --devtools-active-port-file without waiting
            with mock.patch.object(web_relay, "browser_status", return_value=st) as mock_bs:
                cli_res = self._run_cli([
                    "browser", "status", "--devtools-active-port-file", str(dtp),
                ])
            self.assertEqual(cli_res["existing_chrome"]["state"], "ws_available")
            self.assertEqual(mock_bs.call_args.kwargs["active_port_file"], dtp)

    def test_browser_connect_harness_passes_wait_allow_and_sanitizes_tabs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dtp = Path(tmp) / "DevToolsActivePort"
            uuid_tok = "11223344-aaaa-bbbb-cccc-556677889900"
            dtp.write_text(f"35781\n/devtools/browser/{uuid_tok}\n", encoding="utf-8")
            fake_harness = Path(tmp) / "browser-harness"
            fake_harness.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_harness.chmod(0o755)

            recorded_runs = []

            def fake_run(cmd, **kwargs):
                recorded_runs.append((cmd, kwargs))
                if len(cmd) >= 2 and cmd[1] == "doctor":
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps({
                            "daemon": {"alive": True, "browser_ready": True},
                            "chrome_running": True,
                        }),
                        stderr="",
                    )
                tabs_payload = [
                    "https://gemini.google.com/u/0/app/conv999?hl=en",
                    "https://git.example.invalid/org/repo/-/merge_requests/1",
                    "https://gemini.google.com/app",
                ]
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=f"AGY_CONNECT_TABS:{json.dumps(tabs_payload)}\n",
                    stderr="",
                )

            fake_sock = mock.MagicMock()
            fake_sock.__enter__.return_value = fake_sock
            fake_sock.__exit__.return_value = False

            with mock.patch.object(
                web_relay, "BROWSER_HARNESS_PATH", fake_harness
            ), mock.patch.object(
                web_relay, "_resolve_browser_harness_bin", return_value=fake_harness
            ), mock.patch.object(
                web_relay, "_probe_cdp_http_status", return_value=(404, None, "HTTP 404")
            ), mock.patch.object(
                web_relay.socket, "create_connection", return_value=fake_sock
            ), mock.patch.object(
                web_relay.subprocess, "run", side_effect=fake_run
            ), mock.patch.object(
                web_relay.subprocess, "Popen", side_effect=AssertionError("Must not launch Chrome")
            ):
                err_buf = io.StringIO()
                with mock.patch.object(sys, "stderr", err_buf):
                    res = self._run_cli([
                        "browser", "connect", "--wait-allow", "45",
                        "--devtools-active-port-file", str(dtp),
                    ])

            self.assertEqual(res["status"], "OK")
            self.assertEqual(res["channel"], "browser-harness")
            self.assertTrue(res["browser_ready"])
            self.assertEqual(res["tab_count"], 3)
            self.assertEqual(
                res["gemini_tabs"],
                ["https://gemini.google.com/u/0/app/conv999", "https://gemini.google.com/app"],
            )
            self.assertNotIn("git.example.invalid", json.dumps(res["gemini_tabs"]))
            self.assertNotIn(uuid_tok, json.dumps(res))
            self.assertIn("<redacted>", res["endpoint"])
            connect_calls = [kw for cmd, kw in recorded_runs if len(cmd) == 1]
            self.assertEqual(len(connect_calls), 1)
            self.assertEqual(connect_calls[0]["timeout"], 60.0)

            # Timeout raises WebRelayAuthError / CLI error cleanly
            with mock.patch.object(
                web_relay, "_resolve_browser_harness_bin", return_value=fake_harness
            ), mock.patch.object(
                web_relay, "_probe_cdp_http_status", return_value=(404, None, "HTTP 404")
            ), mock.patch.object(
                web_relay.socket, "create_connection", return_value=fake_sock
            ), mock.patch.object(
                web_relay.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired(cmd=[str(fake_harness)], timeout=60.0),
            ), mock.patch.object(sys, "stderr", io.StringIO()):
                with self.assertRaises(web_relay.WebRelayAuthError):
                    web_relay.browser_connect(wait_allow_seconds=45.0, active_port_file=dtp)

            # Invalid --wait-allow bounds rejected
            for bad_wait in ("0", "301"):
                err = io.StringIO()
                with mock.patch.object(sys, "stderr", err):
                    rc = bridge.main(["browser", "connect", "--wait-allow", bad_wait])
                self.assertEqual(rc, 1)
                self.assertIn("--wait-allow", err.getvalue())

    def test_browser_connect_direct_cdp_fallback_respects_wait_allow_and_keeps_tabs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dtp = Path(tmp) / "DevToolsActivePort"
            uuid_tok = "deadbeef-0000-1111-2222-333344445555"
            dtp.write_text(f"35781\n/devtools/browser/{uuid_tok}\n", encoding="utf-8")

            user_gemini_page = mock.MagicMock()
            user_gemini_page.url = "https://gemini.google.com/u/2/app/conv123?hl=en"
            user_gitlab_page = mock.MagicMock()
            user_gitlab_page.url = "https://git.example.invalid/team/proj"

            fake_ctx = mock.MagicMock()
            fake_ctx.pages = [user_gemini_page, user_gitlab_page]
            fake_browser = mock.MagicMock()
            fake_browser.contexts = [fake_ctx]
            fake_pw = mock.MagicMock()
            fake_pw.chromium.connect_over_cdp.return_value = fake_browser
            fake_cm = mock.MagicMock()
            fake_cm.__enter__.return_value = fake_pw
            fake_cm.__exit__.return_value = False
            fake_sync_api = mock.MagicMock()
            fake_sync_api.sync_playwright.return_value = fake_cm
            fake_pw_pkg = mock.MagicMock()
            fake_pw_pkg.sync_api = fake_sync_api

            fake_sock = mock.MagicMock()
            fake_sock.__enter__.return_value = fake_sock
            fake_sock.__exit__.return_value = False

            with mock.patch.dict(
                sys.modules, {"playwright": fake_pw_pkg, "playwright.sync_api": fake_sync_api}
            ), mock.patch.object(
                web_relay, "_resolve_browser_harness_bin", return_value=None
            ), mock.patch.object(
                web_relay, "_playwright_available", return_value=True
            ), mock.patch.object(
                web_relay, "_probe_cdp_http_status", return_value=(404, None, "HTTP 404")
            ), mock.patch.object(
                web_relay.socket, "create_connection", return_value=fake_sock
            ), mock.patch.object(
                web_relay.subprocess, "Popen", side_effect=AssertionError("Must not launch Chrome")
            ):
                err_buf = io.StringIO()
                with mock.patch.object(sys, "stderr", err_buf):
                    res = web_relay.browser_connect(wait_allow_seconds=50.0, active_port_file=dtp)

            fake_pw.chromium.connect_over_cdp.assert_called_once_with(
                f"ws://127.0.0.1:35781/devtools/browser/{uuid_tok}",
                timeout=50000.0,
            )
            user_gemini_page.close.assert_not_called()
            user_gitlab_page.close.assert_not_called()
            fake_browser.close.assert_called_once()
            self.assertEqual(res["channel"], "cdp")
            self.assertEqual(res["gemini_tabs"], ["https://gemini.google.com/u/2/app/conv123"])
            self.assertNotIn(uuid_tok, json.dumps(res))

            # Timeout on direct CDP raises WebRelayAuthError with redacted WS URL
            fake_pw.chromium.connect_over_cdp.side_effect = RuntimeError(
                f"Timeout 50000ms connecting to ws://127.0.0.1:35781/devtools/browser/{uuid_tok}"
            )
            with mock.patch.dict(
                sys.modules, {"playwright": fake_pw_pkg, "playwright.sync_api": fake_sync_api}
            ), mock.patch.object(
                web_relay, "_resolve_browser_harness_bin", return_value=None
            ), mock.patch.object(
                web_relay, "_playwright_available", return_value=True
            ), mock.patch.object(
                web_relay, "_probe_cdp_http_status", return_value=(404, None, "HTTP 404")
            ), mock.patch.object(
                web_relay.socket, "create_connection", return_value=fake_sock
            ), mock.patch.object(sys, "stderr", io.StringIO()):
                with self.assertRaises(web_relay.WebRelayAuthError) as ctx_err:
                    web_relay.browser_connect(wait_allow_seconds=50.0, active_port_file=dtp)
            self.assertNotIn(uuid_tok, str(ctx_err.exception))
            self.assertIn("<redacted>", str(ctx_err.exception))


class AutoRoutingAndNoLaunchTests(unittest.TestCase):
    def _run_cli(self, argv: list) -> dict:
        buf = io.StringIO()
        with mock.patch.object(sys, "stdout", buf):
            rc = bridge.main(argv)
        self.assertEqual(rc, 0)
        return json.loads(buf.getvalue())

    def _run_cli_err(self, argv: list) -> str:
        err_buf = io.StringIO()
        with mock.patch.object(sys, "stderr", err_buf):
            rc = bridge.main(argv)
        self.assertEqual(rc, 1)
        return err_buf.getvalue()

    def test_harness_alive_browser_not_ready_is_connectable_and_selected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_harness = Path(tmp) / "browser-harness"
            fake_harness.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_harness.chmod(0o755)

            doctor_proc = subprocess.CompletedProcess(
                [str(fake_harness), "doctor", "--json"],
                0,
                stdout=json.dumps({
                    "daemon": {"alive": True, "browser_ready": False},
                    "chrome_running": True,
                    "detail": "awaiting first connect",
                }),
                stderr="",
            )
            with mock.patch.object(
                web_relay, "_resolve_browser_harness_bin", return_value=fake_harness
            ), mock.patch.object(
                web_relay.subprocess, "run", return_value=doctor_proc
            ):
                st = web_relay.get_browser_harness_status()
                avail = web_relay.is_browser_harness_available()
                mode, reason = bridge.select_auto_mode(prompt_chars=500)

            self.assertTrue(st["installed"])
            self.assertTrue(st["daemon_alive"])
            self.assertFalse(st["tab_attached"])
            self.assertFalse(st["ready_for_relay"])
            self.assertFalse(st["browser_ready"])
            self.assertTrue(st["usable"])
            self.assertTrue(st["needs_connect"])
            self.assertTrue(avail)
            self.assertEqual(mode, "browser-harness")
            self.assertEqual(reason, "browser_harness_available")

    def test_auto_prefers_harness_when_chrome_running_even_before_daemon(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_harness = Path(tmp) / "browser-harness"
            fake_harness.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_harness.chmod(0o755)

            doctor_proc = subprocess.CompletedProcess(
                [str(fake_harness), "doctor", "--json"],
                0,
                stdout=json.dumps({
                    "daemon": {"alive": False, "browser_ready": False},
                    "chrome_running": True,
                }),
                stderr="",
            )
            with mock.patch.object(
                web_relay, "_resolve_browser_harness_bin", return_value=fake_harness
            ), mock.patch.object(
                web_relay.subprocess, "run", return_value=doctor_proc
            ), mock.patch.object(
                web_relay, "is_ego_browser_available", return_value=True
            ):
                mode, _ = bridge.select_auto_mode(prompt_chars=500)
            self.assertEqual(mode, "browser-harness")

    def test_reuse_existing_and_no_launch_refuse_ego_and_never_launch_chrome(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bridge"
            self._run_cli(["init", "--bridge-root", str(root), "--no-sync"])
            pack_res = self._run_cli([
                "pack", "--bridge-root", str(root), "--no-sync", "--synthetic",
                "--type", "research", "--title", "Reuse existing guard",
                "--instructions", "Verify no fallback to ego-browser.",
            ])
            task_id = pack_res["taskId"]

            harness_st = {
                "installed": False,
                "daemon_alive": False,
                "browser_ready": False,
                "chrome_running": False,
                "permission_blocked": False,
                "usable": False,
                "needs_connect": False,
                "detail": "browser-harness binary not found",
            }
            for flag in ("--reuse-existing", "--no-launch", "--attach-existing"):
                with mock.patch.object(
                    bridge.web_relay, "is_browser_harness_available", return_value=False
                ), mock.patch.object(
                    bridge.web_relay, "get_browser_harness_status", return_value=harness_st
                ), mock.patch.object(
                    bridge, "_is_cdp_reachable", return_value=False
                ), mock.patch.object(
                    bridge.web_relay, "is_ego_browser_available", return_value=True
                ), mock.patch.object(
                    bridge.web_relay,
                    "relay_via_ego_browser",
                    side_effect=AssertionError("Must never fall back to ego-browser"),
                ), mock.patch.object(
                    web_relay.subprocess,
                    "Popen",
                    side_effect=AssertionError("Must never invoke Chrome launcher"),
                ):
                    err = self._run_cli_err([
                        "relay", "--bridge-root", str(root), "--no-sync",
                        "--task-id", task_id, "--mode", "auto", flag,
                    ])
                self.assertIn("browser connect", err)
                self.assertIn("--reuse-existing / --no-launch", err)

    def test_explicit_ego_with_no_launch_or_reuse_existing_is_argument_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bridge"
            self._run_cli(["init", "--bridge-root", str(root), "--no-sync"])
            pack_res = self._run_cli([
                "pack", "--bridge-root", str(root), "--no-sync", "--synthetic",
                "--type", "research", "--title", "Conflict check", "--instructions", "Check.",
            ])
            task_id = pack_res["taskId"]

            for flag in ("--no-launch", "--reuse-existing", "--attach-existing"):
                with mock.patch.object(
                    bridge.web_relay,
                    "relay_via_ego_browser",
                    side_effect=AssertionError("Must fail before ego-browser"),
                ):
                    err = self._run_cli_err([
                        "relay", "--bridge-root", str(root), "--no-sync",
                        "--task-id", task_id, "--mode", "ego-browser", flag,
                    ])
                self.assertIn("Argument conflict", err)


class GeminiRouteAndTabOwnershipTests(unittest.TestCase):
    def test_default_gemini_url_has_no_u2_prefix(self) -> None:
        self.assertEqual(bridge.DEFAULT_GEMINI_APP_URL, "https://gemini.google.com/app")
        self.assertEqual(web_relay.DEFAULT_GEMINI_URL, "https://gemini.google.com/app")
        self.assertNotIn("/u/2", bridge.DEFAULT_GEMINI_APP_URL)
        self.assertNotIn("/u/2", web_relay.DEFAULT_GEMINI_URL)

    def test_infer_gemini_route_inherits_u0_u2_app_and_strips_conv_and_ignores_non_gemini(self) -> None:
        non_gemini = [
            "chrome://settings",
            "about:blank",
            "https://git.example.invalid/org/repo/-/issues/10",
            "https://accounts.google.com/signin/v2",
        ]
        # Inherit /u/0 and strip conversation ID & query string
        r0 = web_relay.infer_gemini_route(
            non_gemini + ["https://gemini.google.com/u/0/app/conv123456?hl=en#frag"]
        )
        self.assertEqual(r0["source"], "existing_tab")
        self.assertEqual(r0["account_prefix"], "/u/0")
        self.assertEqual(r0["clean_url"], "https://gemini.google.com/u/0/app")

        # Inherit /u/2 when user actually has /u/2 open
        r2 = web_relay.infer_gemini_route(
            non_gemini + ["https://gemini.google.com/u/2/app/abc999"]
        )
        self.assertEqual(r2["source"], "existing_tab")
        self.assertEqual(r2["account_prefix"], "/u/2")
        self.assertEqual(r2["clean_url"], "https://gemini.google.com/u/2/app")

        # Inherit plain /app
        rapp = web_relay.infer_gemini_route(
            non_gemini + ["https://gemini.google.com/app/conv789"]
        )
        self.assertEqual(rapp["source"], "existing_tab")
        self.assertEqual(rapp["account_prefix"], "")
        self.assertEqual(rapp["clean_url"], "https://gemini.google.com/app")

        # Fallback to generic /app when only non-Gemini tabs exist
        rgen = web_relay.infer_gemini_route(non_gemini)
        self.assertEqual(rgen["source"], "generic_app")
        self.assertEqual(rgen["account_prefix"], "")
        self.assertEqual(rgen["clean_url"], "https://gemini.google.com/app")

    def test_explicit_gemini_url_wins_and_rejects_unsafe_schemes(self) -> None:
        tabs = ["https://gemini.google.com/u/0/app/conv1"]
        r_gem = web_relay.infer_gemini_route(tabs, explicit_url="https://gemini.google.com/u/1/gem/mygem")
        self.assertEqual(r_gem["source"], "explicit")
        self.assertEqual(r_gem["account_prefix"], "/u/1")
        self.assertEqual(r_gem["clean_url"], "https://gemini.google.com/u/1/gem/mygem")

        r_app = web_relay.infer_gemini_route(tabs, explicit_url="https://gemini.google.com/u/3/app/conv99")
        self.assertEqual(r_app["source"], "explicit")
        self.assertEqual(r_app["clean_url"], "https://gemini.google.com/u/3/app")

        for bad_url in (
            "http://gemini.google.com/app",
            "https://evil.example.com/u/0/app",
            "javascript:alert(1)",
        ):
            with self.assertRaises(web_relay.WebRelayError):
                web_relay.infer_gemini_route(tabs, explicit_url=bad_url)

    def test_browser_harness_script_only_closes_owned_tab_and_inherits_route(self) -> None:
        script = web_relay._build_browser_harness_relay_script(
            task_id="t_tab_own_1",
            task_text="Analyze code",
            attachments=[],
            gemini_url=web_relay.DEFAULT_GEMINI_URL,
            candidates=["4 Neon"],
            thinking="High",
            timeout=30,
        )

        # Execute generated script in an isolated fake browser-harness environment
        def _run_generated(upload_should_fail: bool = False) -> Tuple[dict, list, list, list]:
            created = []
            closed = []
            navigated = []
            switched = []
            activated = []

            def fake_current_tab():
                return {"targetId": "user-gitlab-1", "url": "https://git.example.invalid/team/proj"}

            def fake_list_tabs(include_chrome: bool = False):
                return [
                    {"targetId": "user-gitlab-1", "url": "https://git.example.invalid/team/proj"},
                    {"targetId": "user-gemini-1", "url": "https://gemini.google.com/u/0/app/oldconv777"},
                ]

            def fake_cdp(method: str, **params):
                if method == "Target.createTarget":
                    created.append(params)
                    return {"targetId": "owned-tab-42"}
                if method == "Target.attachToTarget":
                    return {"sessionId": "owned-sess-42"}
                if method == "Page.navigate":
                    navigated.append(params.get("url"))
                    return {}
                if method == "Runtime.evaluate":
                    return {"result": {"value": fake_js(params.get("expression", ""))}}
                if method == "DOM.getDocument":
                    return {"root": {"nodeId": 1}}
                if method == "DOM.querySelector":
                    return {"nodeId": 2}
                if method == "DOM.setFileInputFiles":
                    probe_calls["n"] += 1
                    return {}
                if method == "Target.closeTarget":
                    closed.append(params.get("targetId"))
                    return {}
                return {}

            def fake_switch_tab(tid: str):
                switched.append(tid)

            def fake_activate_tab(tid: str):
                activated.append(tid)

            def fake_goto_url(url: str):
                navigated.append(url)

            def fake_close_tab(tid: str):
                closed.append(tid)

            probe_calls = {"n": 0}

            def fake_js(expr: str):
                if "authSel" in expr and "accounts.google.com" in expr and "return state" not in expr:
                    return ""
                if "bard-mode-menu-button" in expr and "getBoundingClientRect" in expr:
                    return True
                if "cur_label" in expr or "btn.innerText" in expr:
                    return "4 Neon"
                if "btn.click()" in expr and "bard-mode-menu-button" in expr:
                    return True
                if "candidatesSummary" in expr:
                    return {"found": True, "count": 1, "validCount": 1, "selectedAccept": ".txt"}
                if "previewSelectors" in expr and "matchedCount" in expr:
                    if upload_should_fail:
                        return {"count": 0, "matchedCount": 0, "visSpins": 0, "errorText": "Unsupported file type", "authError": "", "urlPath": "/u/0/app"}
                    return {"count": 1, "matchedCount": 1, "visSpins": 0, "errorText": "", "authError": "", "urlPath": "/u/0/app"}
                if "execCommand" in expr:
                    return True
                if expr.strip() == "document.querySelectorAll('model-response').length":
                    return 0
                if "Send message" in expr:
                    return True
                if "model-response" in expr and "empty ||" in expr:
                    return True
                if "stopActive" in expr:
                    return {"count": 1, "stopActive": False, "err": False, "len": 25, "sig": "25:ok"}
                if "window.__agyResp =" in expr:
                    return 18
                if "window.__agyResp.slice" in expr:
                    return "# Result: t_tab_own_1\nOK"
                return ""

            clock = {"t": 100.0}

            def fake_wait(sec: float):
                clock["t"] += float(sec)

            captured_out = io.StringIO()
            script_to_run = _build_script_with_test_attachments(script, upload_should_fail)
            ns = {
                "current_tab": fake_current_tab,
                "list_tabs": fake_list_tabs,
                "cdp": fake_cdp,
                "switch_tab": fake_switch_tab,
                "activate_tab": fake_activate_tab,
                "goto_url": fake_goto_url,
                "close_tab": fake_close_tab,
                "js": fake_js,
                "wait": fake_wait,
                "upload_file": lambda sel, files: probe_calls.__setitem__("n", probe_calls["n"] + 1),
                "dispatch_key": lambda *a, **kw: None,
            }
            with mock.patch("builtins.print", side_effect=lambda *a, **kw: captured_out.write(" ".join(str(x) for x in a) + "\n")), mock.patch(
                "time.monotonic", side_effect=lambda: clock["t"]
            ):
                exec(compile(script_to_run, "<harness_script>", "exec"), ns)

            parsed = web_relay._parse_harness_result_stdout(captured_out.getvalue())
            assert parsed is not None
            return parsed, created, navigated, closed

        def _build_script_with_test_attachments(src: str, with_attach: bool) -> str:
            if not with_attach:
                return src
            return src.replace("ATTACHMENTS = []", 'ATTACHMENTS = ["/tmp/agy-code-snapshot.txt"]', 1)

        ok_res, created_ok, nav_ok, closed_ok = _run_generated(upload_should_fail=False)
        self.assertTrue(ok_res["ok"])
        self.assertEqual(ok_res["gemini_account_prefix"], "/u/0")
        self.assertEqual(created_ok, [{"url": "about:blank", "background": True, "_response_timeout": 15.0}])
        self.assertEqual(nav_ok, ["https://gemini.google.com/u/0/app"])
        self.assertEqual(closed_ok, ["owned-tab-42"])

        fail_res, _, nav_fail, closed_fail = _run_generated(upload_should_fail=True)
        self.assertFalse(fail_res["ok"])
        self.assertTrue(fail_res["upload_error"])
        self.assertEqual(nav_fail, ["https://gemini.google.com/u/0/app"])
        self.assertEqual(closed_fail, ["owned-tab-42"])


class AttachmentUploadAndFailClosedTests(unittest.TestCase):
    def _run_cli(self, argv: list) -> dict:
        buf = io.StringIO()
        with mock.patch.object(sys, "stdout", buf):
            rc = bridge.main(argv)
        self.assertEqual(rc, 0)
        return json.loads(buf.getvalue())

    def _run_cli_err(self, argv: list) -> str:
        err_buf = io.StringIO()
        with mock.patch.object(sys, "stderr", err_buf):
            rc = bridge.main(argv)
        self.assertEqual(rc, 1)
        return err_buf.getvalue()

    def test_prepare_upload_spec_converts_md_to_txt_preserving_snapshot_and_cleans_up(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snap = root / "SNAPSHOT.md"
            snap_content = "# Snapshot\nprint('hello')\n"
            snap.write_text(snap_content, encoding="utf-8")

            notes_md = root / "notes.markdown"
            notes_md.write_text("# Notes\nLine 2\n", encoding="utf-8")

            plain_csv = root / "metrics.csv"
            plain_csv.write_text("a,b\n1,2\n", encoding="utf-8")

            staging = root / "staging"
            spec_snap = web_relay.prepare_upload_spec(snap, staging)
            spec_notes = web_relay.prepare_upload_spec(notes_md, staging)
            spec_csv = web_relay.prepare_upload_spec(plain_csv, staging)

            self.assertEqual(spec_snap["display_name"], "agy-code-snapshot.txt")
            self.assertEqual(spec_snap["mime_type"], "text/plain")
            self.assertTrue(spec_snap["is_temp_copy"])
            staged_snap = Path(spec_snap["upload_path"])
            self.assertTrue(staged_snap.is_file())
            self.assertEqual(staged_snap.read_text(encoding="utf-8"), snap_content)
            self.assertTrue(snap.is_file())
            self.assertEqual(snap.read_text(encoding="utf-8"), snap_content)

            self.assertEqual(spec_notes["display_name"], "notes.txt")
            self.assertTrue(spec_notes["is_temp_copy"])
            self.assertFalse(spec_csv["is_temp_copy"])
            self.assertEqual(spec_csv["upload_path"], str(plain_csv.resolve()))

            web_relay.cleanup_upload_specs([spec_snap, spec_notes, spec_csv])
            self.assertFalse(staged_snap.exists())
            self.assertFalse(Path(spec_notes["upload_path"]).exists())
            self.assertTrue(snap.is_file())
            self.assertTrue(plain_csv.is_file())

    def test_score_file_input_rejects_image_only_and_prefers_txt_in_composer(self) -> None:
        self.assertLess(web_relay.score_file_input({"disabled": True, "accept": ".txt"}), 0)
        self.assertLess(web_relay.score_file_input({"accept": "image/*"}), 0)
        self.assertLess(web_relay.score_file_input({"accept": ".png,.jpg,.jpeg,.webp"}), 0)
        self.assertLess(web_relay.score_file_input({"type": "text", "accept": ".txt"}), 0)

        s_hidden_generic = web_relay.score_file_input(
            {"accept": "*/*", "in_composer": True, "class_name": "hidden-file-input"}
        )
        s_txt_composer = web_relay.score_file_input(
            {"accept": ".txt,text/plain,.md", "in_composer": True, "multiple": True}
        )
        s_txt_outside = web_relay.score_file_input(
            {"accept": ".txt", "in_composer": False}
        )
        self.assertGreater(s_hidden_generic, 0)
        self.assertGreater(s_txt_composer, s_hidden_generic)
        self.assertGreater(s_txt_composer, s_txt_outside)

        candidates = [
            {"accept": "image/png,image/jpeg", "in_composer": True},
            {"accept": ".txt", "in_composer": False},
            {"accept": "*/*", "in_composer": True},
            {"accept": "text/plain,.txt", "in_composer": True, "class_name": "hidden-file-input"},
        ]
        self.assertEqual(web_relay.choose_file_input(candidates), 3)
        self.assertEqual(web_relay.choose_file_input([{"accept": "image/*"}, {"disabled": True}]), -1)

    def test_upload_scripts_include_menu_selectors_and_fail_fast_checks(self) -> None:
        harness_script = web_relay._build_browser_harness_relay_script(
            task_id="t_script_1",
            task_text="Prompt",
            snapshot_path_str="/tmp/agy-code-snapshot.txt",
        )
        ego_script = web_relay._build_ego_browser_relay_script(
            task_id="t_script_1",
            task_text="Prompt",
            attachments=["/tmp/agy-code-snapshot.txt"],
            assets_out_dir="",
            gemini_url=web_relay.DEFAULT_GEMINI_URL,
            candidates=["4 Neon"],
            thinking="High",
            timeout=120,
        )
        for script in (harness_script, ego_script):
            self.assertIn("upload files", script.lower())
            self.assertIn("from computer", script.lower())
            for sel in web_relay.UPLOAD_PREVIEW_SELECTORS:
                self.assertIn(sel, script)
            for err_sel in web_relay.UPLOAD_ERROR_SELECTORS:
                self.assertIn(err_sel, script)
            self.assertIn("authError", script)
            self.assertIn("The task was not submitted.", script)

    def test_upload_playwright_fail_fast_on_error_auth_and_timeout_without_submitting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            attach = Path(tmp) / "SNAPSHOT.md"
            attach.write_text("# Snap\nx = 1\n", encoding="utf-8")

            def _run_cdp_with_probe(probe_results: list, *, auth_url: str = "https://gemini.google.com/app"):
                editor_loc = mock.MagicMock()
                editor_loc.wait_for.return_value = None
                send_loc = mock.MagicMock()
                send_loc.is_visible.return_value = True
                send_loc.is_enabled.return_value = True
                switcher_loc = mock.MagicMock()
                switcher_loc.is_visible.return_value = True
                switcher_loc.inner_text.return_value = "4 Neon"
                file_inp_loc = mock.MagicMock()
                file_inp_loc.first = file_inp_loc

                def locator_dispatch(sel: str):
                    m = mock.MagicMock()
                    if "bard-mode-menu-button" in sel:
                        m.first = switcher_loc
                    elif "contenteditable" in sel:
                        m.first = editor_loc
                    elif 'input[type="file"]' in sel:
                        return file_inp_loc
                    elif "Send" in sel:
                        m.first = send_loc
                    else:
                        m.first = mock.MagicMock()
                        m.first.is_visible.return_value = False
                    return m

                probe_iter = iter(probe_results)
                last_probe = probe_results[-1]

                def fake_evaluate(script: str, arg=None):
                    if "candidatesSummary" in script:
                        return {"found": True, "count": 2, "validCount": 1, "selectedAccept": ".txt"}
                    if "matchedCount" in script and "visSpins" in script:
                        return next(probe_iter, last_probe)
                    return None

                fake_page = mock.MagicMock()
                fake_page.url = auth_url
                fake_page.locator.side_effect = locator_dispatch
                fake_page.evaluate.side_effect = fake_evaluate

                fake_ctx = mock.MagicMock()
                fake_ctx.new_page.return_value = fake_page
                fake_browser = mock.MagicMock()
                fake_browser.contexts = [fake_ctx]
                fake_pw = mock.MagicMock()
                fake_pw.chromium.connect_over_cdp.return_value = fake_browser
                fake_cm = mock.MagicMock()
                fake_cm.__enter__.return_value = fake_pw
                fake_cm.__exit__.return_value = False
                fake_sync_api = mock.MagicMock()
                fake_sync_api.sync_playwright.return_value = fake_cm
                fake_pw_pkg = mock.MagicMock()
                fake_pw_pkg.sync_api = fake_sync_api

                clock = {"t": 100.0}

                def fake_sleep(sec: float) -> None:
                    clock["t"] += float(sec)

                with mock.patch.dict(
                    sys.modules, {"playwright": fake_pw_pkg, "playwright.sync_api": fake_sync_api}
                ), mock.patch.object(
                    web_relay.time, "monotonic", side_effect=lambda: clock["t"]
                ), mock.patch.object(
                    web_relay.time, "sleep", side_effect=fake_sleep
                ):
                    try:
                        web_relay.relay_via_web_gemini(
                            "t_upload_fail",
                            "Review attached",
                            skip_cdp_probe=True,
                            attachments=[attach],
                            upload_timeout=5.0,
                            debug_upload=True,
                        )
                    finally:
                        send_loc.click.assert_not_called()
                        enter_calls = [
                            c for c in fake_page.keyboard.press.call_args_list if c.args and c.args[0] == "Enter"
                        ]
                        self.assertEqual(enter_calls, [])
                        fake_page.close.assert_called_once()
                return send_loc, file_inp_loc, fake_page

            # 1) Visible upload error fails fast without submitting
            with self.assertRaises(web_relay.WebRelayUploadError) as err_vis:
                _run_cdp_with_probe([
                    {"count": 0, "matchedCount": 0, "visSpins": 0, "errorText": "File type not supported", "authError": "", "urlPath": "/app"}
                ])
            self.assertIn("File type not supported", str(err_vis.exception))

            # 2) Auth redirect during upload fails fast with WebRelayAuthError
            with self.assertRaises(web_relay.WebRelayAuthError) as err_auth:
                _run_cdp_with_probe([
                    {"count": 0, "matchedCount": 0, "visSpins": 0, "errorText": "", "authError": "redirect:/signin", "urlPath": "/signin"}
                ])
            self.assertIn("redirect:/signin", str(err_auth.exception))

            # 3) Preview timeout raises WebRelayUploadError and NEVER submits prompt in relay_via_web_gemini
            with self.assertRaises(web_relay.WebRelayUploadError) as err_to:
                _run_cdp_with_probe([
                    {"count": 0, "matchedCount": 0, "visSpins": 1, "errorText": "", "authError": "", "urlPath": "/app"}
                ])
            self.assertIn("Timed out waiting for uploader-file-preview chip to settle", str(err_to.exception))
            self.assertIn("The task was not submitted.", str(err_to.exception))
            self.assertIn("spinner_count=1", str(err_to.exception))

    def test_sequential_multifile_upload_harness_and_playwright(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            f1 = root / "first.txt"
            f2 = root / "second.txt"
            f1.write_text("file one", encoding="utf-8")
            f2.write_text("file two", encoding="utf-8")

            # 1) Browser-harness generated script uploads each file sequentially via explicit session CDP without stealing focus
            script = web_relay._build_browser_harness_relay_script(
                task_id="t_seq_upload",
                task_text="Compare both",
                snapshot_path_str=str(f1),
                attachments=[str(f2)],
                gemini_url=web_relay.DEFAULT_GEMINI_URL,
                candidates=["4 Hydrogen"],
                thinking="Medium",
                timeout=30,
                upload_timeout=5.0,
            )
            upload_calls = []
            activated = []
            switched = []
            chip_state = {"count": 0}

            def fake_js(expr: str):
                if "authSel" in expr and "accounts.google.com" in expr and "return state" not in expr:
                    return ""
                if "bard-mode-menu-button" in expr and "getBoundingClientRect" in expr:
                    return True
                if "cur_label" in expr or "btn.innerText" in expr:
                    return "4 Hydrogen"
                if "CANDIDATES" in expr and "btn.click()" in expr:
                    return True
                if "selectedMultiple" in expr or "candidatesSummary" in expr:
                    return {"found": True, "count": 3, "validCount": 1, "selectedAccept": ".txt,.md", "selectedMultiple": False}
                if "matchedCount" in expr and "visSpins" in expr:
                    c = chip_state["count"]
                    return {"count": c, "matchedCount": c, "visSpins": 0, "errorText": "", "authError": "", "urlPath": "/u/2/app"}
                if "rich-textarea" in expr and "insertText" in expr:
                    return True
                if "document.querySelectorAll('model-response" in expr and expr.strip().endswith(".length"):
                    return 0
                if "document.querySelectorAll('user-query" in expr and expr.strip().endswith(".length"):
                    return 0
                if "model-response" in expr and "stopActive" in expr:
                    return {"count": 1, "stopActive": False, "err": False, "len": 25, "sig": "25:ok"}
                if "__agyResp" in expr and "md.length" in expr:
                    return len("# Result: t_seq_upload\nok")
                if "__agyResp.slice" in expr:
                    return "# Result: t_seq_upload\nok"
                return True

            def fake_cdp(method: str, **kw):
                if method == "Target.createTarget":
                    return {"targetId": "owned-seq-tab"}
                if method == "Target.attachToTarget":
                    return {"sessionId": "owned-seq-sess"}
                if method == "Runtime.evaluate":
                    return {"result": {"value": fake_js(kw.get("expression", ""))}}
                if method == "DOM.getDocument":
                    return {"root": {"nodeId": 10}}
                if method == "DOM.querySelector":
                    return {"nodeId": 20}
                if method == "DOM.setFileInputFiles":
                    upload_calls.append((kw.get("session_id"), kw.get("nodeId"), list(kw.get("files") or [])))
                    chip_state["count"] += 1
                    return {}
                return {}

            out_buf = io.StringIO()
            ns = {
                "current_tab": lambda: {"targetId": "user-tab-1", "url": "https://gemini.google.com/u/2/app"},
                "list_tabs": lambda include_chrome=False: [{"targetId": "user-tab-1", "url": "https://gemini.google.com/u/2/app"}],
                "cdp": fake_cdp,
                "switch_tab": lambda tid: switched.append(tid),
                "activate_tab": lambda tid: activated.append(tid),
                "goto_url": lambda url: None,
                "close_tab": lambda tid: None,
                "js": fake_js,
                "wait": lambda s: None,
                "upload_file": lambda *a, **kw: None,
                "dispatch_key": lambda *a, **kw: None,
            }
            with mock.patch("sys.stdout", out_buf):
                exec(compile(script, "<harness_seq_test>", "exec"), ns, ns)
            parsed = web_relay._parse_harness_result_stdout(out_buf.getvalue())
            self.assertIsNotNone(parsed)
            self.assertTrue(parsed["ok"])
            self.assertEqual(activated, [])
            self.assertEqual(switched, [])
            self.assertEqual(
                upload_calls,
                [
                    ("owned-seq-sess", 20, [str(f1)]),
                    ("owned-seq-sess", 20, [str(f2)]),
                ],
            )

            # 2) Playwright uploader sequentially uploads single files and surfaces file_index on partial timeout
            pw_uploads = []
            file_inp_loc = mock.MagicMock()
            file_inp_loc.first = file_inp_loc
            file_inp_loc.set_input_files.side_effect = lambda files: pw_uploads.append(list(files))
            fake_page = mock.MagicMock()
            fake_page.url = "https://gemini.google.com/u/2/app"
            fake_page.locator.return_value = file_inp_loc

            pw_probes = iter([
                {"count": 1, "matchedCount": 1, "visSpins": 0, "errorText": "", "authError": "", "urlPath": "/u/2/app"},
                {"count": 1, "matchedCount": 1, "visSpins": 0, "errorText": "", "authError": "", "urlPath": "/u/2/app"},
            ])

            def pw_eval(js_src: str, arg=None):
                if "candidatesSummary" in js_src:
                    return {"found": True, "count": 3, "validCount": 1, "selectedAccept": ".txt", "selectedMultiple": False}
                if "matchedCount" in js_src:
                    # Wait on file 2 stays stuck at count=1 after file 1 settles
                    if len(pw_uploads) <= 1:
                        return {"count": 1, "matchedCount": 1, "visSpins": 0, "errorText": "", "authError": "", "urlPath": "/u/2/app"}
                    return next(pw_probes, {"count": 1, "matchedCount": 1, "visSpins": 0, "errorText": "", "authError": "", "urlPath": "/u/2/app"})
                return None

            fake_page.evaluate.side_effect = pw_eval
            clock = {"t": 100.0}
            specs = [
                {"upload_path": f1, "display_name": "first.txt"},
                {"upload_path": f2, "display_name": "second.txt"},
            ]
            with mock.patch.object(web_relay.time, "monotonic", side_effect=lambda: clock["t"]), mock.patch.object(
                web_relay.time, "sleep", side_effect=lambda s: clock.__setitem__("t", clock["t"] + float(s))
            ):
                with self.assertRaises(web_relay.WebRelayUploadError) as err_pw:
                    web_relay._upload_playwright_attachments(fake_page, specs, upload_timeout=2.0)
            self.assertEqual(pw_uploads, [[str(f1)], [str(f2)]])
            self.assertIn("file_index=2/2", str(err_pw.exception))
            self.assertIn("multiple=False", str(err_pw.exception))

    def test_inline_small_attachment_fallback_default_false_and_security_gates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bridge"
            self._run_cli(["init", "--bridge-root", str(root), "--no-sync"])
            small_txt = Path(tmp) / "notes.txt"
            leaked_tok = "sk-" + "InlineFallbackSecret1234567890"
            small_txt.write_text(
                f"See /home/alice/secret_repo/file.py and token={leaked_tok}\n",
                encoding="utf-8",
            )

            # Default flag is False
            args_default = bridge.build_parser().parse_args(["relay", "--task-id", "t1"])
            self.assertFalse(args_default.inline_small_attachment_fallback)

            # Rejects multi-file, binary, oversized, and excluded (.env)
            env_file = Path(tmp) / ".env"
            env_file.write_text("SECRET=1\n", encoding="utf-8")
            with self.assertRaises(bridge.BridgeError):
                bridge.build_inline_attachment_fallback([env_file])

            bin_file = Path(tmp) / "blob.txt"
            bin_file.write_bytes(b"abc\x00\xff\xfe")
            with self.assertRaises(bridge.BridgeError):
                bridge.build_inline_attachment_fallback([bin_file])

            big_file = Path(tmp) / "big.txt"
            big_file.write_text("A" * (bridge.MAX_INLINE_FALLBACK_BYTES + 1), encoding="utf-8")
            with self.assertRaises(bridge.BridgeError):
                bridge.build_inline_attachment_fallback([big_file])

            with self.assertRaises(bridge.BridgeError):
                bridge.build_inline_attachment_fallback([small_txt, small_txt])

            block, safe_name = bridge.build_inline_attachment_fallback([small_txt])
            self.assertEqual(safe_name, "notes.txt")
            self.assertIn("[BEGIN INLINE ATTACHMENT: notes.txt]", block)
            self.assertNotIn(leaked_tok, block)
            self.assertNotIn("/home/alice", block)
            self.assertIn("<REDACTED_HOST_PATH>", block)

            # Pack task and test default-off vs explicit --inline-small-attachment-fallback
            pack_res = self._run_cli([
                "pack", "--bridge-root", str(root), "--no-sync", "--synthetic",
                "--type", "research", "--title", "Inline fallback test",
                "--instructions", "Review attached notes.",
            ])
            task_id = pack_res["taskId"]

            # Without flag: WebRelayUploadError aborts without retry
            with mock.patch.object(
                bridge.web_relay,
                "relay_via_browser_harness",
                side_effect=web_relay.WebRelayUploadError("preview timeout"),
            ) as mock_h:
                err = self._run_cli_err([
                    "relay", "--bridge-root", str(root), "--no-sync",
                    "--task-id", task_id, "--mode", "browser-harness",
                    "--attach", str(small_txt),
                ])
            self.assertIn("preview timeout", err)
            self.assertEqual(mock_h.call_count, 1)

            # With explicit --inline-small-attachment-fallback: retries once inline without host path
            calls = []

            def fake_harness(**kwargs):
                calls.append(kwargs)
                if len(calls) == 1:
                    raise web_relay.WebRelayUploadError("preview timeout")
                return {
                    "result_md": f"# Result: {task_id}\n\nInline fallback succeeded.\n",
                    "selected_model": "4 Neon",
                    "fallback_used": False,
                    "latency_s": 1.2,
                }

            with mock.patch.object(
                bridge.web_relay, "relay_via_browser_harness", side_effect=fake_harness
            ):
                ok_res = self._run_cli([
                    "relay", "--bridge-root", str(root), "--no-sync",
                    "--task-id", task_id, "--mode", "browser-harness",
                    "--attach", str(small_txt), "--inline-small-attachment-fallback",
                ])

            self.assertEqual(len(calls), 2)
            self.assertEqual(ok_res["attachment_mode"], "inline_fallback")
            self.assertNotIn("/home/alice", calls[1]["task_text"])
            self.assertIn("[BEGIN INLINE ATTACHMENT: notes.txt]", calls[1]["task_text"])
            outbox_txt = Path(ok_res["outbox_path"]).read_text(encoding="utf-8")
            self.assertIn("inline_fallback", outbox_txt)


class CdpParityAndSecurityRegressionTests(unittest.TestCase):
    def _run_cli(self, argv: list) -> dict:
        buf = io.StringIO()
        with mock.patch.object(sys, "stdout", buf):
            rc = bridge.main(argv)
        self.assertEqual(rc, 0)
        return json.loads(buf.getvalue())

    def _run_cli_err(self, argv: list) -> str:
        err_buf = io.StringIO()
        with mock.patch.object(sys, "stderr", err_buf):
            rc = bridge.main(argv)
        self.assertEqual(rc, 1)
        return err_buf.getvalue()

    def test_cdp_mode_forwards_attach_and_thinking_and_closes_only_page(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bridge"
            self._run_cli(["init", "--bridge-root", str(root), "--no-sync"])
            extra = Path(tmp) / "data.csv"
            extra.write_text("k,v\n1,2\n", encoding="utf-8")

            pack_res = self._run_cli([
                "pack", "--bridge-root", str(root), "--no-sync", "--synthetic",
                "--type", "research", "--title", "CDP parity",
                "--instructions", "Analyze attached data.",
            ])
            task_id = pack_res["taskId"]

            captured_cdp_kwargs = {}

            def fake_cdp(**kwargs):
                captured_cdp_kwargs.update(kwargs)
                return {
                    "result_md": f"# Result: {task_id}\n\nCDP parity ok.\n",
                    "selected_model": "4 Neon",
                    "fallback_used": False,
                    "latency_s": 2.0,
                    "gemini_account_prefix": "/u/0",
                    "browser_reused": True,
                }

            with mock.patch.object(
                bridge, "_playwright_available", return_value=True
            ), mock.patch.object(
                bridge, "_is_cdp_reachable", return_value=True
            ), mock.patch.object(
                bridge.web_relay, "relay_via_web_gemini", side_effect=fake_cdp
            ):
                res = self._run_cli([
                    "relay", "--bridge-root", str(root), "--no-sync",
                    "--task-id", task_id, "--mode", "cdp",
                    "--attach", str(extra), "--thinking", "Low",
                ])

            self.assertEqual(res["mode"], "cdp")
            self.assertEqual(res["attachment_mode"], "file")
            self.assertTrue(res["browser_reused"])
            self.assertEqual(res["gemini_account_prefix"], "/u/0")
            self.assertEqual(captured_cdp_kwargs["thinking"], "Low")
            staged, = captured_cdp_kwargs["attachments"]
            self.assertEqual(staged.name, extra.name)
            self.assertNotEqual(staged, extra.resolve())

            # Also verify relay_via_web_gemini executes _upload_playwright_attachments, passes thinking,
            # closes created page, and never closes browser context
            fake_page = mock.MagicMock()
            fake_page.url = "https://gemini.google.com/app"
            editor_loc = mock.MagicMock()
            editor_loc.wait_for.return_value = None
            send_loc = mock.MagicMock()
            send_loc.is_visible.return_value = True
            send_loc.is_enabled.return_value = True
            stop_loc = mock.MagicMock()
            stop_loc.is_visible.return_value = False
            resp_loc = mock.MagicMock()
            resp_loc.count.return_value = 1
            resp_loc.nth.return_value.inner_text.return_value = "Reply OK"

            def loc_disp(sel: str):
                m = mock.MagicMock()
                if "contenteditable" in sel:
                    m.first = editor_loc
                elif "Send" in sel:
                    m.first = send_loc
                elif "Stop" in sel or "停止" in sel or "stop-button" in sel:
                    m.first = stop_loc
                elif "model-response" in sel or "message-content" in sel:
                    return resp_loc
                else:
                    m.first = mock.MagicMock()
                    m.first.is_visible.return_value = False
                return m

            fake_page.locator.side_effect = loc_disp
            fake_page.evaluate.side_effect = lambda script, arg=None: (
                {"ok": True, "method": "synthetic_paste", "text": arg["text"]}
                if ("ClipboardEvent" in script or "execCommand" in script) and isinstance(arg, dict)
                else ("## Done" if "querySelectorAll" in script else None)
            )
            fake_ctx = mock.MagicMock()
            fake_ctx.new_page.return_value = fake_page
            fake_ctx.pages = []
            fake_browser = mock.MagicMock()
            fake_browser.contexts = [fake_ctx]
            fake_pw = mock.MagicMock()
            fake_pw.chromium.connect_over_cdp.return_value = fake_browser
            fake_cm = mock.MagicMock()
            fake_cm.__enter__.return_value = fake_pw
            fake_cm.__exit__.return_value = False
            fake_sync_api = mock.MagicMock()
            fake_sync_api.sync_playwright.return_value = fake_cm
            fake_pw_pkg = mock.MagicMock()
            fake_pw_pkg.sync_api = fake_sync_api

            with mock.patch.dict(
                sys.modules, {"playwright": fake_pw_pkg, "playwright.sync_api": fake_sync_api}
            ), mock.patch.object(
                web_relay, "_select_gemini_model", return_value=("4 Neon", False)
            ) as mock_sel_model, mock.patch.object(
                web_relay, "_upload_playwright_attachments"
            ) as mock_up_pw, mock.patch.object(
                web_relay.time, "sleep", return_value=None
            ):
                pw_res = web_relay.relay_via_web_gemini(
                    task_id,
                    "Test",
                    skip_cdp_probe=True,
                    attachments=[extra],
                    thinking="Low",
                )

            self.assertEqual(pw_res["result_md"], "## Done")
            mock_sel_model.assert_called_once_with(fake_page, "4 Neon", thinking="Low")
            mock_up_pw.assert_called_once()
            fake_page.close.assert_called_once()
            fake_ctx.close.assert_not_called()

    def test_browser_uuid_redacted_in_status_and_logs(self) -> None:
        raw_uuid = "9a8b7c6d-1234-5678-9abc-def012345678"
        raw_ws = f"ws://127.0.0.1:35781/devtools/browser/{raw_uuid}"
        self.assertEqual(
            web_relay.redact_ws_url(raw_ws),
            "ws://127.0.0.1:35781/devtools/browser/<redacted>",
        )
        self.assertNotIn(raw_uuid, web_relay.redact_ws_url(f"Error connecting {raw_ws}") or "")

    def test_task_id_and_exclusion_gates_intact_with_new_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bridge"
            self._run_cli(["init", "--bridge-root", str(root), "--no-sync"])
            pack_res = self._run_cli([
                "pack", "--bridge-root", str(root), "--no-sync", "--synthetic",
                "--type", "research", "--title", "Security gate test", "--instructions", "Check.",
            ])
            task_id = pack_res["taskId"]

            err_tid = self._run_cli_err([
                "relay", "--bridge-root", str(root), "--no-sync",
                "--task-id", "../evil", "--mode", "auto", "--no-launch",
            ])
            self.assertIn("Invalid task_id", err_tid)

            env_file = Path(tmp) / ".env"
            env_file.write_text("TOKEN=secret123\n", encoding="utf-8")
            err_env = self._run_cli_err([
                "relay", "--bridge-root", str(root), "--no-sync",
                "--task-id", task_id, "--mode", "cdp", "--attach", str(env_file),
            ])
            self.assertIn("blocked by security exclusion", err_env)

    def test_cdp_mode_unmocked_devtools_active_port_connects_ws_and_redacts_outbox(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bridge"
            self._run_cli(["init", "--bridge-root", str(root), "--no-sync"])
            pack_res = self._run_cli([
                "pack", "--bridge-root", str(root), "--no-sync", "--synthetic",
                "--type", "research", "--title", "Unmocked DevToolsActivePort CDP",
                "--instructions", "Verify ws:// target forwarding and outbox redaction.",
            ])
            task_id = pack_res["taskId"]

            dtp = Path(tmp) / "DevToolsActivePort"
            uuid_tok = "cafe1234-5678-90ab-cdef-112233445566"
            expected_ws = f"ws://127.0.0.1:35781/devtools/browser/{uuid_tok}"
            dtp.write_text(f"35781\n/devtools/browser/{uuid_tok}\n", encoding="utf-8")

            fake_sock = mock.MagicMock()
            fake_sock.__enter__.return_value = fake_sock
            fake_sock.__exit__.return_value = False

            fake_page = mock.MagicMock()
            fake_page.url = "https://gemini.google.com/app"
            editor_loc = mock.MagicMock()
            editor_loc.wait_for.return_value = None
            send_loc = mock.MagicMock()
            send_loc.is_visible.return_value = True
            send_loc.is_enabled.return_value = True
            stop_loc = mock.MagicMock()
            stop_loc.is_visible.return_value = False
            resp_loc = mock.MagicMock()
            resp_loc.count.return_value = 1
            resp_loc.nth.return_value.inner_text.return_value = "Unmocked CDP ok."

            def loc_disp(sel: str):
                m = mock.MagicMock()
                if "contenteditable" in sel:
                    m.first = editor_loc
                elif "Send" in sel:
                    m.first = send_loc
                elif "Stop" in sel or "停止" in sel or "stop-button" in sel:
                    m.first = stop_loc
                elif "model-response" in sel or "message-content" in sel:
                    return resp_loc
                else:
                    m.first = mock.MagicMock()
                    m.first.is_visible.return_value = False
                return m

            fake_page.locator.side_effect = loc_disp
            fake_page.evaluate.side_effect = lambda script, arg=None: (
                {"ok": True, "method": "synthetic_paste", "text": arg["text"]}
                if ("ClipboardEvent" in script or "execCommand" in script) and isinstance(arg, dict)
                else ("Unmocked CDP ok." if "querySelectorAll" in script else None)
            )
            fake_ctx = mock.MagicMock()
            fake_ctx.new_page.return_value = fake_page
            fake_ctx.pages = []
            fake_browser = mock.MagicMock()
            fake_browser.contexts = [fake_ctx]
            fake_pw = mock.MagicMock()
            fake_pw.chromium.connect_over_cdp.return_value = fake_browser
            fake_cm = mock.MagicMock()
            fake_cm.__enter__.return_value = fake_pw
            fake_cm.__exit__.return_value = False
            fake_sync_api = mock.MagicMock()
            fake_sync_api.sync_playwright.return_value = fake_cm
            fake_pw_pkg = mock.MagicMock()
            fake_pw_pkg.sync_api = fake_sync_api

            with mock.patch.dict(
                sys.modules, {"playwright": fake_pw_pkg, "playwright.sync_api": fake_sync_api}
            ), mock.patch.object(
                web_relay, "_probe_cdp_http_status", return_value=(404, None, "HTTP 404")
            ), mock.patch.object(
                web_relay.socket, "create_connection", return_value=fake_sock
            ), mock.patch.object(
                web_relay, "_select_gemini_model", return_value=("4 Neon", False)
            ), mock.patch.object(
                web_relay.time, "sleep", return_value=None
            ):
                res = self._run_cli([
                    "relay", "--bridge-root", str(root), "--no-sync",
                    "--task-id", task_id, "--mode", "cdp",
                    "--devtools-active-port-file", str(dtp),
                ])

            fake_pw.chromium.connect_over_cdp.assert_called_once()
            self.assertEqual(fake_pw.chromium.connect_over_cdp.call_args[0][0], expected_ws)
            self.assertTrue(res["browser_reused"])
            outbox_txt = Path(res["outbox_path"]).read_text(encoding="utf-8")
            self.assertIn("ws://127.0.0.1:35781/devtools/browser/<redacted>", outbox_txt)
            self.assertNotIn(uuid_tok, outbox_txt)
            self.assertNotIn(uuid_tok, json.dumps(res))

    def test_cross_component_env_resolution_synthetic_and_guard_cli(self) -> None:
        import analytics
        import guard_ops

        guard_dir = str(Path(__file__).resolve().parent / "plugins" / "agy-gemini-bridge" / "scripts")
        if guard_dir not in sys.path:
            sys.path.insert(0, guard_dir)
        import agy_guard

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            canonical_root = base / "canon" / "bridge_work"
            legacy_root = base / "legacy" / "bridge_work"
            explicit_telem = base / "explicit_telem"
            fake_home = base / "home"
            ws_dir = base / "ws"
            fake_home.mkdir(parents=True)
            ws_dir.mkdir(parents=True)

            # 1) Canonical root only
            env1 = {"HOME": str(fake_home), "AGY_GEMINI_BRIDGE_ROOT": str(canonical_root)}
            with mock.patch.dict(os.environ, env1, clear=True):
                b_root = bridge.resolve_bridge_root()
                self.assertEqual(b_root, canonical_root.resolve())
                self.assertEqual(analytics.resolve_canonical_bridge_root(), canonical_root.resolve())
                self.assertEqual(Path(agy_guard._telemetry_file_path()).parent, canonical_root.parent / "telemetry")
                self.assertEqual(guard_ops.inspect_bridge_paths()["telemetry_dir"], str(canonical_root.parent / "telemetry"))

            # 2) Legacy AGY_BRIDGE_ROOT only
            env2 = {"HOME": str(fake_home), "AGY_BRIDGE_ROOT": str(legacy_root)}
            with mock.patch.dict(os.environ, env2, clear=True):
                self.assertEqual(bridge.resolve_bridge_root(), legacy_root.resolve())
                self.assertEqual(analytics.resolve_canonical_bridge_root(), legacy_root.resolve())
                self.assertEqual(Path(agy_guard._telemetry_file_path()).parent, legacy_root.parent / "telemetry")
                self.assertEqual(guard_ops.inspect_bridge_paths()["telemetry_dir"], str(legacy_root.parent / "telemetry"))

            # 3) Dual conflicting roots -> canonical AGY_GEMINI_BRIDGE_ROOT wins + guard status warns
            env3 = {
                "HOME": str(fake_home),
                "AGY_GEMINI_BRIDGE_ROOT": str(canonical_root),
                "AGY_BRIDGE_ROOT": str(legacy_root),
            }
            with mock.patch.dict(os.environ, env3, clear=True):
                self.assertEqual(bridge.resolve_bridge_root(), canonical_root.resolve())
                self.assertEqual(Path(agy_guard._telemetry_file_path()).parent, canonical_root.parent / "telemetry")
                st = self._run_cli(["guard", "status", "--workspace", str(ws_dir)])
                self.assertEqual(st["status"], "OK")
                self.assertEqual(st["telemetry_dir"], str(canonical_root.parent / "telemetry"))
                self.assertTrue(st["env_conflict_warning"])

            # 4) Explicit AGY_BRIDGE_TELEMETRY_DIR overrides both roots across all modules
            env4 = {
                "HOME": str(fake_home),
                "AGY_GEMINI_BRIDGE_ROOT": str(canonical_root),
                "AGY_BRIDGE_ROOT": str(legacy_root),
                "AGY_BRIDGE_TELEMETRY_DIR": str(explicit_telem),
            }
            with mock.patch.dict(os.environ, env4, clear=True):
                self.assertEqual(analytics.resolve_telemetry_dir(bridge.resolve_bridge_root()), explicit_telem.resolve())
                self.assertEqual(Path(agy_guard._telemetry_file_path()).parent, explicit_telem.resolve())
                self.assertEqual(guard_ops.inspect_bridge_paths()["telemetry_dir"], str(explicit_telem.resolve()))

            # 5) AGY_BRIDGE_SYNTHETIC propagates from CLI --synthetic and env, and guard CLI enforces --yes
            with mock.patch.dict(os.environ, {"HOME": str(fake_home), "AGY_BRIDGE_TELEMETRY_DIR": str(explicit_telem)}, clear=True):
                self.assertFalse(bridge._effective_synthetic(False))
                self.assertTrue(bridge._effective_synthetic(True))
                # _effective_synthetic is side-effect free: it must NOT mutate
                # the process env (a synthetic request must not pollute later
                # real offloads handled by this long-lived process).
                self.assertIsNone(os.environ.get("AGY_BRIDGE_SYNTHETIC"))
                self.assertFalse(agy_guard._is_synthetic({}))
                # Inherited env still wins when no explicit flag is given.
                os.environ["AGY_BRIDGE_SYNTHETIC"] = "1"
                self.assertTrue(bridge._effective_synthetic(False))
                self.assertTrue(agy_guard._is_synthetic({}))
                os.environ.pop("AGY_BRIDGE_SYNTHETIC", None)

                # guard funnel returns JSON with readiness status INSUFFICIENT_DATA
                funnel_out = self._run_cli(["guard", "funnel", "--since", "14d"])
                self.assertEqual(funnel_out["readiness"]["status"], "INSUFFICIENT_DATA")

                # guard mode enforce requires --yes
                err_txt = self._run_cli_err(["guard", "mode", "enforce"])
                self.assertIn("--yes", err_txt)
                ok_mode = self._run_cli(["guard", "mode", "enforce", "--yes"])
                self.assertEqual(ok_mode["mode"], "enforce")
                ok_back = self._run_cli(["guard", "mode", "shadow"])
                self.assertEqual(ok_back["mode"], "shadow")

    def test_chrome_and_ego_lite_cross_platform_compatibility(self) -> None:
        # 1) _iter_chrome_processes falls back cleanly to `ps` when /proc is absent (macOS)
        fake_ps = subprocess.CompletedProcess(
            args=["ps"],
            returncode=0,
            stdout=(
                '4321 "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" '
                '--user-data-dir=/tmp/prof-test --remote-debugging-port=9222\n'
                '9999 /usr/bin/python3 worker.py\n'
            ),
            stderr="",
        )
        orig_is_dir = Path.is_dir

        def _fake_is_dir(p: Path) -> bool:
            if str(p) == "/proc":
                return False
            return orig_is_dir(p)

        with mock.patch.object(Path, "is_dir", _fake_is_dir), mock.patch.object(
            web_relay.subprocess, "run", return_value=fake_ps
        ):
            procs = web_relay._iter_chrome_processes()
        self.assertEqual(len(procs), 1)
        self.assertEqual(procs[0][0], 4321)

        # 2) Ego Lite relay JS passes single argument objects to page.evaluate and parses cleanly
        script = web_relay._build_ego_browser_relay_script(
            task_id="research_compat_01",
            task_text="test prompt",
            attachments=[],
            assets_out_dir="/tmp/assets",
            gemini_url="https://gemini.google.com/app",
            candidates=["4 Carbon"],
            thinking="Low",
            timeout=60,
        )
        self.assertIn("page.evaluate(({ minIdx, tid })", script)
        self.assertNotIn("page.evaluate((minIdx, tid)", script)
        self.assertIn("async function enableToolMode", script)

        # 3) browser_status surfaces Ego Lite readiness cleanly when CDP is offline
        with tempfile.TemporaryDirectory() as tmp:
            fake_ego = Path(tmp) / "ego-browser"
            fake_ego.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_ego.chmod(0o755)
            with mock.patch.object(web_relay, "EGO_BROWSER_PATH", fake_ego), mock.patch.object(
                web_relay, "BROWSER_HARNESS_PATH", Path(tmp) / "missing-harness"
            ), mock.patch.object(
                web_relay, "_resolve_ego_browser_bin", return_value=fake_ego
            ), mock.patch.object(
                web_relay, "_fetch_cdp_version", return_value=None
            ), mock.patch.object(
                web_relay, "_discover_cdp_endpoint_with_version",
                return_value=({"state": "unreachable", "reachable": False, "redacted_ws_url": None, "source": None, "port": 9222, "detail": "offline"}, None),
            ):
                st = web_relay.browser_status(cdp_url="http://127.0.0.1:9222")
            self.assertTrue(st["ego_browser"]["executable"])
            self.assertIn("Ego Lite", st["recommended_action"])
            self.assertIn("browser start", st["next_action"])


class BridgeDxV260RelayPolicyRegressionTests(unittest.TestCase):
    def _run_cli_raw(self, argv: list) -> tuple[int, str, str]:
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with mock.patch.object(sys, "stdout", out_buf), mock.patch.object(sys, "stderr", err_buf):
            rc = bridge.main(argv)
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def _run_cli(self, argv: list) -> dict:
        rc, out, err = self._run_cli_raw(argv)
        self.assertEqual(rc, 0, f"Unexpected stderr: {err}")
        return json.loads(out)

    def _run_cli_err(self, argv: list) -> str:
        rc, _, err = self._run_cli_raw(argv)
        self.assertEqual(rc, 1)
        return err

    def test_version_constants_bumped_to_2_7_0(self) -> None:
        import relay_daemon

        self.assertEqual(bridge.BRIDGE_VERSION, "3.5.0")
        self.assertIn(relay_daemon.DAEMON_VERSION, ("3.0.0", "3.1.0", "3.5.0"))
        parsed_guard = bridge.build_parser().parse_args(["guard", "status", "--json"])
        self.assertEqual(parsed_guard.subcommand, "guard")
        self.assertEqual(parsed_guard.guard_action, "status")

    def test_idle_authorized_harness_daemon_browser_status_not_false_negative(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            custom_bin_dir = Path(tmp) / "custom_bin"
            custom_bin_dir.mkdir(parents=True)
            custom_harness = custom_bin_dir / "browser-harness"
            custom_harness.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            custom_harness.chmod(0o755)
            dtp = Path(tmp) / "DevToolsActivePort"
            dtp.write_text("41234\n/devtools/browser/uuid-idle-auth\n", encoding="utf-8")

            fake_sock = mock.MagicMock()
            fake_sock.__enter__.return_value = fake_sock
            fake_sock.__exit__.return_value = False

            # Idle authorized daemon (daemon.alive=True, daemon.browser_ready=False after close_tab, chrome_running=True)
            doctor_proc = subprocess.CompletedProcess(
                [str(custom_harness), "doctor", "--json"],
                0,
                stdout=json.dumps({
                    "daemon": {"alive": True, "browser_ready": False},
                    "chrome_running": True,
                }),
                stderr="",
            )
            env_patch = {"AGY_BRIDGE_BROWSER_HARNESS": str(custom_harness)}
            with mock.patch.dict(os.environ, env_patch), mock.patch.object(
                web_relay.subprocess, "run", return_value=doctor_proc
            ), mock.patch.object(
                web_relay, "_probe_cdp_http_status", return_value=(404, None, "HTTP 404")
            ), mock.patch.object(
                web_relay.socket, "create_connection", return_value=fake_sock
            ), mock.patch.object(
                web_relay, "_playwright_available", return_value=True
            ), mock.patch.object(
                web_relay.subprocess, "Popen", side_effect=AssertionError("Must not launch Chrome")
            ):
                harness_st = web_relay.get_browser_harness_status()
                st = web_relay.browser_status(
                    cdp_url="http://127.0.0.1:41234",
                    active_port_file=dtp,
                )

            self.assertFalse(harness_st["tab_attached"])
            self.assertTrue(harness_st["ready_for_relay"])
            self.assertTrue(harness_st["browser_ready"])
            self.assertFalse(harness_st["needs_connect"])

            self.assertEqual(st["browser_harness"]["path"], str(custom_harness))
            self.assertTrue(st["browser_harness"]["executable"])
            self.assertTrue(st["browser_harness_status"]["ready_for_relay"])
            self.assertFalse(st["browser_harness_status"]["needs_connect"])
            self.assertFalse(st["authorization_required"])
            self.assertFalse(st["gemini_login_checked"])
            self.assertEqual(st["gemini_login_state"], "unprobed_existing_chrome")
            self.assertFalse(st["gemini_logged_in"])
            self.assertIn("Ready for automated relay", st["recommended_action"])
            self.assertIn("Ready for automated relay", st["next_action"])

    def test_fast_run_spec_emits_task_id_channel_and_elapsed_ms(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bridge"
            self._run_cli(["init", "--bridge-root", str(root), "--no-sync"])

            def fake_harness(**kwargs):
                return {
                    "result_md": f"# Result: {kwargs['task_id']}\n\nHarness output.\n",
                    "selected_model": "4 Neon",
                    "fallback_used": False,
                    "latency_s": 0.25,
                }

            with mock.patch.object(
                bridge.web_relay, "relay_via_browser_harness", side_effect=fake_harness
            ):
                res = bridge._execute_fast_run_spec(
                    root=root,
                    remote="gdrive:TEST",
                    sync=False,
                    async_sync=False,
                    task_type="research",
                    title="Fast run fields",
                    instructions="Check output fields.",
                    mode="browser-harness",
                    synthetic=True,
                )
            self.assertEqual(res["task_id"], res["taskId"])
            self.assertTrue(res["task_id"].startswith("research_"))
            self.assertEqual(res["channel"], "browser-harness")
            self.assertIsInstance(res["elapsed_ms"], int)
            self.assertGreaterEqual(res["elapsed_ms"], 0)

            bundle_res = bridge._execute_fast_run_spec(
                root=root,
                remote="gdrive:TEST",
                sync=False,
                async_sync=False,
                task_type="research",
                title="Bundle run fields",
                instructions="Check bundle output fields.",
                mode="bundle",
                synthetic=True,
            )
            self.assertEqual(bundle_res["task_id"], bundle_res["taskId"])
            self.assertEqual(bundle_res["channel"], "bundle")
            self.assertIsInstance(bundle_res["elapsed_ms"], int)
            self.assertGreaterEqual(bundle_res["elapsed_ms"], 0)

    def test_fast_run_collect_telemetry_uses_full_inbox_token_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bridge"
            repo = Path(tmp) / "repo"
            repo.mkdir()
            payload_text = "def payload():\n    return 'ok'\n" * 4000
            (repo / "payload.py").write_text(payload_text, encoding="utf-8")
            telemetry_dir = Path(tmp) / "telemetry"
            self.assertGreater(len(payload_text.encode("utf-8")), 100_000)

            self._run_cli(["init", "--bridge-root", str(root), "--no-sync"])
            inbox_docs: list[str] = []
            real_build_inbox = bridge._build_inbox_document

            def _capture_inbox_document(**kwargs):
                doc = real_build_inbox(**kwargs)
                inbox_docs.append(doc)
                return doc

            def fake_harness(**kwargs):
                return {
                    "result_md": f"# Result: {kwargs['task_id']}\n\nBundle telemetry output.\n",
                    "selected_model": "4 Neon",
                    "fallback_used": False,
                    "latency_s": 0.1,
                }

            with mock.patch.dict(os.environ, {"AGY_BRIDGE_TELEMETRY_DIR": str(telemetry_dir)}), mock.patch.object(
                bridge, "_build_inbox_document", side_effect=_capture_inbox_document
            ), mock.patch.object(
                bridge.web_relay, "relay_via_browser_harness", side_effect=fake_harness
            ):
                res = self._run_cli([
                    "run",
                    "--bridge-root", str(root),
                    "--no-sync",
                    "--synthetic",
                    "--type", "blind-audit",
                    "--title", "Full inbox token accounting",
                    "--instructions", "Review the attached payload.",
                    "--project", str(repo),
                    "--files", "payload.py",
                    "--mode", "browser-harness",
                    "--transport", "bundle",
                ])

            self.assertEqual(res["transport"], "bundle")
            self.assertEqual(res["input_scope"], "full_inbox")
            self.assertTrue(inbox_docs)
            full_inbox_text = inbox_docs[-1]
            expected_raw_bytes = len(full_inbox_text.encode("utf-8"))
            expected_input_tokens = bridge._estimate_text_tokens(full_inbox_text)
            expected_prompt_tokens = bridge._estimate_text_tokens("Review the attached payload.")
            self.assertGreater(expected_raw_bytes, 100_000)
            self.assertGreater(expected_input_tokens, 20_000)
            self.assertEqual(res["input_tokens_est"], expected_input_tokens)
            self.assertGreater(res["output_tokens_est"], 0)
            self.assertEqual(res["prompt_tokens_est"], expected_prompt_tokens)
            self.assertEqual(
                res["bundle_tokens_est"],
                max(0, expected_input_tokens - expected_prompt_tokens),
            )

            events_file = telemetry_dir / "offload_events.jsonl"
            self.assertTrue(events_file.is_file())
            events = [
                json.loads(line)
                for line in events_file.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            collect_events = [
                ev for ev in events
                if ev.get("event_type") == "collect" and ev.get("task_id") == res["task_id"]
            ]
            self.assertEqual(len(collect_events), 1)
            collect = collect_events[0]
            self.assertEqual(collect["raw_input_bytes"], expected_raw_bytes)
            self.assertEqual(collect["raw_input_tokens_est"], expected_input_tokens)
            self.assertEqual(collect["raw_input_tokens_est"], res["input_tokens_est"])

    def test_browser_policy_existing_only_blocks_ego_fallback_in_run_relay_fanout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home_dir = Path(tmp) / "home"
            cfg_dir = home_dir / ".config" / "agy-gemini-bridge"
            cfg_dir.mkdir(parents=True)
            guard_file = cfg_dir / "guard.json"

            root = Path(tmp) / "bridge"
            self._run_cli(["init", "--bridge-root", str(root), "--no-sync"])
            pack_res = self._run_cli([
                "pack", "--bridge-root", str(root), "--no-sync", "--synthetic",
                "--type", "research", "--title", "Policy existing-only",
                "--instructions", "Verify ego fallback blocked.",
            ])
            task_id = pack_res["taskId"]

            specs_file = Path(tmp) / "specs.json"
            specs_file.write_text(json.dumps([
                {"type": "research", "title": "Fanout 1", "instructions": "Task 1", "synthetic": True},
            ]), encoding="utf-8")

            for policy_val in ("existing-only", "reuse-existing", "no-launch"):
                guard_file.write_text(json.dumps({"mode": "advisory", "browser_policy": policy_val}), encoding="utf-8")
                clean_env = {
                    k: v
                    for k, v in os.environ.items()
                    if k not in ("AGY_BRIDGE_NO_LAUNCH", "AGY_BRIDGE_BROWSER_POLICY")
                }
                clean_env["HOME"] = str(home_dir)
                with mock.patch.dict(os.environ, clean_env, clear=True), mock.patch.object(
                    bridge.web_relay, "is_browser_harness_available", return_value=False
                ), mock.patch.object(
                    bridge.web_relay,
                    "get_browser_harness_status",
                    return_value={"usable": False, "detail": "no daemon"},
                ), mock.patch.object(
                    bridge, "_is_cdp_reachable", return_value=False
                ), mock.patch.object(
                    bridge.web_relay, "is_ego_browser_available", return_value=True
                ), mock.patch.object(
                    bridge.web_relay,
                    "relay_via_ego_browser",
                    side_effect=AssertionError("Must never fall back to ego-browser"),
                ), mock.patch.object(
                    bridge.relay_daemon,
                    "relay_via_warm_pool",
                    side_effect=AssertionError("Must never invoke warm pool"),
                ), mock.patch.object(
                    web_relay.subprocess,
                    "Popen",
                    side_effect=AssertionError("Must never launch Chrome"),
                ):
                    self.assertTrue(bridge._effective_no_launch_from_policy())

                    relay_err = self._run_cli_err([
                        "relay", "--bridge-root", str(root), "--no-sync",
                        "--task-id", task_id, "--mode", "auto",
                    ])
                    self.assertIn("--reuse-existing / --no-launch", relay_err)

                    run_err = self._run_cli_err([
                        "run", "--bridge-root", str(root), "--no-sync", "--synthetic",
                        "--title", "Blocked run", "--instructions", "Should not launch.",
                    ])
                    self.assertIn("--reuse-existing / --no-launch", run_err)

                    fan_res = self._run_cli([
                        "fanout", "--bridge-root", str(root), "--no-sync", "--synthetic",
                        "--specs", str(specs_file), "--concurrency", "1",
                    ])
                    self.assertEqual(fan_res["status"], "PARTIAL_ERROR")
                    self.assertEqual(fan_res["succeeded"], 0)
                    self.assertEqual(fan_res["failed"], 1)
                    self.assertIn("--reuse-existing / --no-launch", fan_res["errors"][0]["error"])

            # Also verify --reuse-existing / --no-launch flags on fanout CLI even under existing-first policy
            guard_file.write_text(json.dumps({"mode": "advisory", "browser_policy": "existing-first"}), encoding="utf-8")
            clean_env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("AGY_BRIDGE_NO_LAUNCH", "AGY_BRIDGE_BROWSER_POLICY")
            }
            clean_env["HOME"] = str(home_dir)
            with mock.patch.dict(os.environ, clean_env, clear=True), mock.patch.object(
                bridge.web_relay, "is_browser_harness_available", return_value=False
            ), mock.patch.object(
                bridge.web_relay,
                "get_browser_harness_status",
                return_value={"usable": False, "detail": "no daemon"},
            ), mock.patch.object(
                bridge, "_is_cdp_reachable", return_value=False
            ), mock.patch.object(
                bridge.web_relay, "is_ego_browser_available", return_value=True
            ), mock.patch.object(
                bridge.web_relay,
                "relay_via_ego_browser",
                side_effect=AssertionError("Must never fall back to ego-browser"),
            ):
                for flag in ("--reuse-existing", "--no-launch"):
                    fan_flag_res = self._run_cli([
                        "fanout", "--bridge-root", str(root), "--no-sync", "--synthetic",
                        "--specs", str(specs_file), "--concurrency", "1", flag,
                    ])
                    self.assertEqual(fan_flag_res["status"], "PARTIAL_ERROR")
                    self.assertEqual(fan_flag_res["failed"], 1)
                    self.assertIn("--reuse-existing / --no-launch", fan_flag_res["errors"][0]["error"])

    def test_dx_ops_lazy_hook_and_human_summary_output(self) -> None:
        import types

        fake_dx = types.ModuleType("dx_ops")

        def register_dx_subparsers(subparsers, parents):
            p_doc = subparsers.add_parser("doctor", parents=parents, help="Fake doctor")
            p_doc.add_argument("--json", action="store_true", default=False)

        def dispatch_dx_args(args):
            return {
                "status": "OK",
                "command": "doctor",
                "human_summary": "[PASS] Python >= 3.8\nNext Steps: ready\n",
            }

        fake_dx.register_dx_subparsers = register_dx_subparsers
        fake_dx.dispatch_dx_args = dispatch_dx_args

        with mock.patch.dict(sys.modules, {"dx_ops": fake_dx}):
            rc1, out1, err1 = self._run_cli_raw(["doctor"])
            self.assertEqual(rc1, 0, err1)
            self.assertIn("[PASS] Python >= 3.8", out1)
            self.assertNotIn('"human_summary"', out1)

            rc2, out2, err2 = self._run_cli_raw(["doctor", "--json"])
            self.assertEqual(rc2, 0, err2)
            parsed = json.loads(out2)
            self.assertEqual(parsed["command"], "doctor")
            self.assertIn("human_summary", parsed)

    def test_mid_stream_timeout_captures_partial_md_and_recovery_hints(self) -> None:
        # 1) CDP relay_via_web_gemini extracts partial Markdown + chat_url and raises WebRelayTimeoutError
        fake_page = mock.MagicMock()
        fake_page.url = "https://gemini.google.com/app/conv_cdp_partial"
        editor_loc = mock.MagicMock()
        editor_loc.wait_for.return_value = None
        send_loc = mock.MagicMock()
        send_loc.is_visible.return_value = True
        send_loc.is_enabled.return_value = True

        def loc_disp(sel: str):
            m = mock.MagicMock()
            if "contenteditable" in sel:
                m.first = editor_loc
            elif "Send" in sel:
                m.first = send_loc
            else:
                m.first = mock.MagicMock()
                m.first.is_visible.return_value = False
            return m

        fake_page.locator.side_effect = loc_disp
        fake_ctx = mock.MagicMock()
        fake_ctx.new_page.return_value = fake_page
        fake_browser = mock.MagicMock()
        fake_browser.contexts = [fake_ctx]
        fake_pw = mock.MagicMock()
        fake_pw.chromium.connect_over_cdp.return_value = fake_browser
        fake_cm = mock.MagicMock()
        fake_cm.__enter__.return_value = fake_pw
        fake_cm.__exit__.return_value = False
        fake_sync_api = mock.MagicMock()
        fake_sync_api.sync_playwright.return_value = fake_cm
        fake_pw_pkg = mock.MagicMock()
        fake_pw_pkg.sync_api = fake_sync_api

        mono_vals = iter([0.0, 0.0, 20.0, 20.0])
        with mock.patch.dict(
            sys.modules, {"playwright": fake_pw_pkg, "playwright.sync_api": fake_sync_api}
        ), mock.patch.object(
            web_relay, "_fetch_cdp_version", return_value={"Browser": "Chrome/130.0"}
        ), mock.patch.object(
            web_relay, "_select_gemini_model", return_value=("4 Neon", False)
        ), mock.patch.object(
            web_relay, "_insert_prompt_fast", return_value=None
        ), mock.patch.object(
            web_relay, "_count_response_elements", return_value=0
        ), mock.patch.object(
            web_relay, "_is_stop_button_visible", return_value=True
        ), mock.patch.object(
            web_relay,
            "_extract_latest_response_markdown",
            return_value="## Partial Analysis\nHalf-streamed CDP answer.",
        ), mock.patch.object(
            web_relay.time, "monotonic", side_effect=lambda: next(mono_vals, 25.0)
        ), mock.patch.object(
            web_relay.time, "sleep", return_value=None
        ):
            with self.assertRaises(web_relay.WebRelayTimeoutError) as ctx:
                web_relay.relay_via_web_gemini("task_cdp_partial", "Analyze", timeout=15)

        self.assertEqual(ctx.exception.partial_md, "## Partial Analysis\nHalf-streamed CDP answer.")
        self.assertEqual(ctx.exception.partial_chars, len("## Partial Analysis\nHalf-streamed CDP answer."))
        self.assertEqual(ctx.exception.chat_url, "https://gemini.google.com/app/conv_cdp_partial")
        self.assertEqual(ctx.exception.timeout_s, 15)
        self.assertEqual(ctx.exception.task_id, "task_cdp_partial")
        for hint in ("--timeout 300", "conv_cdp_partial", "pull-doc", "submit --task-id task_cdp_partial --clipboard"):
            self.assertIn(hint, str(ctx.exception))

        # 2) Script templates & warm pool IPC raise WebRelayTimeoutError / RelayDaemonTimeoutError with partial_md
        harness_script = web_relay._build_browser_harness_relay_script(
            task_id="t_h",
            task_text="hello",
            gemini_url="https://gemini.google.com/app",
            candidates=["4 Neon"],
            timeout=30,
        )
        self.assertIn('"timeout_error": True', harness_script)
        self.assertIn('"partial_md": partial_md', harness_script)
        self.assertIn("--timeout 300", harness_script)
        self.assertIn("pull-doc", harness_script)
        self.assertIn("--clipboard", harness_script)

        ego_script = web_relay._build_ego_browser_relay_script(
            task_id="t_e",
            task_text="hello",
            attachments=[],
            assets_out_dir="",
            gemini_url="https://gemini.google.com/app",
            candidates=["4 Neon"],
            thinking="High",
            timeout=30,
        )
        self.assertIn("timeout_error: true", ego_script)
        self.assertIn("partial_md: partialMd", ego_script)
        self.assertIn("--timeout 300", ego_script)

        import relay_daemon

        with mock.patch.object(
            relay_daemon, "ensure_daemon_started", return_value={"sock_path": "/tmp/fake.sock"}
        ), mock.patch.object(
            relay_daemon,
            "_send_ipc_request",
            return_value={
                "ok": False,
                "error_code": "TIMEOUT_ERROR",
                "timeout_error": True,
                "partial_md": "Warm pool partial text",
                "partial_chars": 22,
                "chat_url": "https://gemini.google.com/app/warm_99",
                "error": "Timed out mid-stream while Gemini was still generating (t_warm_to)",
            },
        ):
            with self.assertRaises(relay_daemon.RelayDaemonTimeoutError) as w_ctx:
                relay_daemon.relay_via_warm_pool("t_warm_to", "hello", timeout=45)
        self.assertIsInstance(w_ctx.exception, web_relay.WebRelayTimeoutError)
        self.assertEqual(w_ctx.exception.partial_md, "Warm pool partial text")
        self.assertEqual(w_ctx.exception.chat_url, "https://gemini.google.com/app/warm_99")
        for hint in ("--timeout 300", "warm_99", "pull-doc", "submit --task-id t_warm_to --clipboard"):
            self.assertIn(hint, str(w_ctx.exception))

        # 3) bridge.py saves non-empty sanitized partial output to 02_OUTBOX/<taskId>.partial.md on cmd_relay & cmd_run
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bridge"
            self._run_cli(["init", "--bridge-root", str(root), "--no-sync"])
            pack_res = self._run_cli([
                "pack", "--bridge-root", str(root), "--no-sync", "--synthetic",
                "--type", "research", "--title", "Partial capture test",
                "--instructions", "Generate long report.",
            ])
            task_id = pack_res["taskId"]
            secret_tok = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
            timeout_exc = web_relay.WebRelayTimeoutError(
                f"Timed out mid-stream ({task_id}). Retry with --timeout 300; chat_url=https://gemini.google.com/app/c1; pull-doc; submit --clipboard",
                partial_md=f"## Partial Draft\nToken leaked in response: {secret_tok}\n",
                partial_chars=65,
                chat_url="https://gemini.google.com/app/c1",
                timeout_s=180,
                task_id=task_id,
            )

            with mock.patch.object(
                bridge.web_relay, "relay_via_browser_harness", side_effect=timeout_exc
            ):
                err_relay = self._run_cli_err([
                    "relay", "--bridge-root", str(root), "--no-sync",
                    "--task-id", task_id, "--mode", "browser-harness",
                ])

            partial_file = root / "02_OUTBOX" / f"{task_id}.partial.md"
            self.assertTrue(partial_file.is_file())
            partial_txt = partial_file.read_text(encoding="utf-8")
            self.assertIn("## Partial Draft", partial_txt)
            self.assertNotIn(secret_tok, partial_txt)
            self.assertIn("https://gemini.google.com/app/c1", partial_txt)
            self.assertIn(".partial.md", err_relay)
            self.assertIn("--timeout 300", err_relay)

            # Empty partial_md must NOT create an empty .partial.md file
            empty_timeout = web_relay.WebRelayTimeoutError(
                "Timed out empty",
                partial_md="   ",
                partial_chars=0,
                chat_url="https://gemini.google.com/app/c2",
                timeout_s=180,
                task_id="empty_case",
            )
            with mock.patch.object(
                bridge.web_relay, "relay_via_browser_harness", side_effect=empty_timeout
            ):
                with self.assertRaises(bridge.BridgeTimeoutError):
                    bridge._execute_fast_run_spec(
                        root=root,
                        remote="gdrive:TEST",
                        sync=False,
                        async_sync=False,
                        task_type="research",
                        title="Empty partial",
                        instructions="Hello",
                        mode="browser-harness",
                        synthetic=True,
                    )
            self.assertEqual(list((root / "02_OUTBOX").glob("*.partial.md")), [partial_file])

    def test_browser_harness_concurrency_mutex_serializes_and_times_out(self) -> None:
        import threading
        import time

        with tempfile.TemporaryDirectory() as tmp:
            bridge_root = Path(tmp) / "bridge"
            fake_harness = Path(tmp) / "browser-harness"
            fake_harness.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_harness.chmod(0o755)

            active_count = 0
            max_active = 0
            state_lock = threading.Lock()

            def fake_run(cmd, **kwargs):
                nonlocal active_count, max_active
                with state_lock:
                    active_count += 1
                    max_active = max(max_active, active_count)
                time.sleep(0.08)
                with state_lock:
                    active_count -= 1
                payload = {
                    "ok": True,
                    "result_md": "Serialized harness reply",
                    "selected_model": "4 Carbon",
                    "fallback_used": False,
                    "latency_s": 0.08,
                }
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout="AGY_RELAY_RESULT_JSON:" + json.dumps(payload) + "\n",
                    stderr="",
                )

            results = []
            errors = []

            def worker(tid: str) -> None:
                try:
                    results.append(
                        web_relay.relay_via_browser_harness(
                            tid,
                            "hello",
                            model="4 Carbon",
                            thinking="Low",
                            timeout=30,
                            bridge_root=bridge_root,
                            lock_timeout=5.0,
                            max_parallel_tabs=1,
                        )
                    )
                except Exception as exc:
                    errors.append(exc)

            with mock.patch.object(
                web_relay, "_resolve_browser_harness_bin", return_value=fake_harness
            ), mock.patch.object(
                web_relay.subprocess, "run", side_effect=fake_run
            ):
                t1 = threading.Thread(target=worker, args=("t_serial_1",))
                t2 = threading.Thread(target=worker, args=("t_serial_2",))
                t1.start()
                t2.start()
                t1.join(timeout=5.0)
                t2.join(timeout=5.0)

            self.assertEqual(errors, [])
            self.assertEqual(len(results), 2)
            self.assertEqual(max_active, 1)
            self.assertTrue((bridge_root / "00_STATE" / "browser_harness.lock").is_file())

            # Verify finite lock timeout raises clear WebRelayError when another holder owns flock
            lock_path = web_relay._resolve_browser_harness_lock_path(bridge_root)
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                web_relay.fcntl.flock(fd, web_relay.fcntl.LOCK_EX | web_relay.fcntl.LOCK_NB)
                with self.assertRaises(web_relay.WebRelayError) as lock_ctx:
                    with web_relay._browser_harness_mutex(lock_path, wait_timeout=0.15):
                        pass
                self.assertIn("concurrency lock", str(lock_ctx.exception))
            finally:
                web_relay.fcntl.flock(fd, web_relay.fcntl.LOCK_UN)
                os.close(fd)

    def test_no_rclone_local_fallback_and_ergonomic_run_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bridge"
            repo = Path(tmp) / "repo"
            repo.mkdir(parents=True)
            (repo / "main.py").write_text("print('hi')\n", encoding="utf-8")

            clean_env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("AGY_GEMINI_BRIDGE_REMOTE", "AGY_BRIDGE_NO_LAUNCH", "AGY_BRIDGE_BROWSER_POLICY")
            }
            clean_env["HOME"] = str(Path(tmp) / "empty_home")

            with mock.patch.dict(os.environ, clean_env, clear=True), mock.patch.object(
                bridge.shutil, "which", return_value=None
            ), mock.patch.object(
                bridge.subprocess,
                "run",
                side_effect=AssertionError("Must never invoke rclone when absent and no --remote passed"),
            ):
                init_res = self._run_cli(["init", "--bridge-root", str(root)])
                self.assertFalse(init_res["synced"])
                self.assertEqual(init_res["sync_skipped_reason"], "rclone_not_installed")

                pack_res = self._run_cli([
                    "pack", "--bridge-root", str(root), "--synthetic",
                    "--type", "research", "--title", "No rclone pack", "--instructions", "Check.",
                ])
                self.assertFalse(pack_res["synced"])
                self.assertEqual(pack_res["sync_skipped_reason"], "rclone_not_installed")
                tid = pack_res["taskId"]

                with mock.patch.object(bridge, "_playwright_available", return_value=False), mock.patch.object(
                    bridge, "_is_cdp_reachable", return_value=False
                ), mock.patch.object(
                    bridge.web_relay, "is_browser_harness_available", return_value=False
                ), mock.patch.object(
                    bridge.web_relay, "is_ego_browser_available", return_value=False
                ), mock.patch.object(
                    bridge, "_is_local_llm_reachable", return_value=False
                ):
                    relay_res = self._run_cli([
                        "relay", "--bridge-root", str(root), "--task-id", tid, "--mode", "auto",
                    ])
                self.assertEqual(relay_res["mode"], "bundle")
                self.assertFalse(relay_res["synced"])
                self.assertEqual(relay_res["sync_skipped_reason"], "rclone_not_installed")
                self.assertIn("--no-sync", relay_res["next_step"])

                with mock.patch.object(sys, "stdin", io.StringIO(f"# Result: {tid}\nLocal ok.\n")):
                    sub_res = self._run_cli([
                        "submit", "--bridge-root", str(root), "--synthetic", "--task-id", tid, "--file", "-",
                    ])
                self.assertFalse(sub_res["synced"])
                self.assertEqual(sub_res["sync_skipped_reason"], "rclone_not_installed")

                col_res = self._run_cli([
                    "collect", "--bridge-root", str(root), "--synthetic", "--task-id", tid,
                ])
                self.assertFalse(col_res["synced"])
                self.assertEqual(col_res["sync_skipped_reason"], "rclone_not_installed")

                # Ergonomic 1-line `run "prompt"` without --title or --instructions
                long_prompt = "Explain this repository architecture and highlight the key entrypoints clearly"
                run_res = self._run_cli([
                    "run", long_prompt, "--bridge-root", str(root), "--project", str(repo),
                    "--mode", "bundle", "--synthetic",
                ])
                self.assertEqual(run_res["status"], "OK")
                self.assertEqual(run_res["mode"], "bundle")
                self.assertFalse(run_res["synced"])
                self.assertEqual(run_res["sync_skipped_reason"], "rclone_not_installed")
                self.assertIn("--no-sync", run_res["next_step"])
                inbox_txt = Path(run_res["inbox_path"]).read_text(encoding="utf-8")
                self.assertIn(long_prompt, inbox_txt)

                # Explicit --remote or pull-doc without rclone MUST fail clearly
                err_remote = self._run_cli_err([
                    "pack", "--bridge-root", str(root), "--remote", "gdrive:CUSTOM",
                    "--type", "research", "--title", "Needs rclone", "--instructions", "Check.",
                ])
                self.assertIn("rclone binary not found", err_remote)

                err_pulldoc = self._run_cli_err([
                    "pull-doc", "--bridge-root", str(root), "--task-id", tid, "--latest",
                ])
                self.assertIn("rclone binary not found", err_pulldoc)

            # When rclone binary exists in PATH but remote [gdrive] is not configured -> graceful local fallback
            with mock.patch.dict(os.environ, clean_env, clear=True), mock.patch.object(
                bridge.shutil, "which", side_effect=lambda name: "/usr/bin/rclone" if name == "rclone" else None
            ):
                init_unconf = self._run_cli(["init", "--bridge-root", str(root)])
                self.assertFalse(init_unconf["synced"])
                self.assertEqual(init_unconf["sync_skipped_reason"], "rclone_remote_not_configured")

    def test_cross_platform_chrome_discovery_playwright_only_and_english_copy(self) -> None:
        self.assertIn("v3.5.0", bridge.PROTOCOL_MD)
        self.assertIn("Cross-platform (macOS/Linux)", bridge.build_parser().description or "")
        self.assertIn("/Applications/Chromium.app/Contents/MacOS/Chromium", web_relay.CHROME_BINARY_CANDIDATES)
        self.assertIn("/Applications/Brave Browser.app/Contents/MacOS/Brave Browser", web_relay.CHROME_BINARY_CANDIDATES)

        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            wsl_users = Path(tmp) / "wsl_users"
            (wsl_users / "alice" / "AppData" / "Local" / "Google" / "Chrome" / "User Data").mkdir(parents=True)
            (wsl_users / "Public").mkdir(parents=True)

            darwin_cands = web_relay._devtools_active_port_candidates(platform="darwin", home_dir=fake_home)
            self.assertTrue(any("Google/Chrome Canary/DevToolsActivePort" in str(p) for p in darwin_cands))
            self.assertTrue(any("Chromium/DevToolsActivePort" in str(p) for p in darwin_cands))
            self.assertTrue(any("Brave-Browser/DevToolsActivePort" in str(p) for p in darwin_cands))

            linux_cands = web_relay._devtools_active_port_candidates(
                platform="linux", home_dir=fake_home, wsl_users_root=wsl_users
            )
            self.assertTrue(any("snap/chromium/common/chromium/DevToolsActivePort" in str(p) for p in linux_cands))
            self.assertTrue(any("alice/AppData/Local/Google/Chrome/User Data/DevToolsActivePort" in str(p) for p in linux_cands))
            self.assertFalse(any("Public/AppData" in str(p) for p in linux_cands))

            # Playwright-only (no browser-harness) with ws_available must NOT trap user in authorization_required=True
            dtp = Path(tmp) / "DevToolsActivePort"
            dtp.write_text("41235\n/devtools/browser/pw-only-uuid\n", encoding="utf-8")
            fake_sock = mock.MagicMock()
            fake_sock.__enter__.return_value = fake_sock
            fake_sock.__exit__.return_value = False
            no_harness_st = {
                "installed": False,
                "daemon_alive": False,
                "tab_attached": False,
                "ready_for_relay": False,
                "browser_ready": False,
                "chrome_running": False,
                "permission_blocked": False,
                "usable": False,
                "needs_connect": False,
                "detail": "browser-harness binary not found",
            }
            with mock.patch.object(
                web_relay, "_resolve_browser_harness_bin", return_value=None
            ), mock.patch.object(
                web_relay, "get_browser_harness_status", return_value=no_harness_st
            ), mock.patch.object(
                web_relay, "_probe_cdp_http_status", return_value=(404, None, "HTTP 404")
            ), mock.patch.object(
                web_relay.socket, "create_connection", return_value=fake_sock
            ), mock.patch.object(
                web_relay, "_playwright_available", return_value=True
            ):
                pw_st = web_relay.browser_status(cdp_url="http://127.0.0.1:41235", active_port_file=dtp)
            self.assertFalse(pw_st["authorization_required"])
            self.assertIn("Playwright CDP mode", pw_st["recommended_action"])
            self.assertIn("browser start", pw_st["recommended_action"])

    def test_thinking_xhigh_ordered_fallback_cdp_and_harness_script(self) -> None:
        self.assertEqual(web_relay._build_thinking_candidates("XHigh"), ["xhigh", "extra high", "high"])
        self.assertEqual(web_relay._build_thinking_candidates("Extra High"), ["xhigh", "extra high", "high"])
        self.assertEqual(web_relay._build_thinking_candidates("Low"), ["low"])

        def _run_select(menu_labels: list[str], thinking: str) -> list[str]:
            clicked: list[str] = []

            switcher_loc = mock.MagicMock()
            switcher_loc.is_visible.return_value = True
            switcher_loc.inner_text.return_value = "4 Neon"

            sub_item = mock.MagicMock()
            sub_item.is_visible.return_value = True
            sub_item.inner_text.return_value = "Thinking level"
            sub_locs = mock.MagicMock()
            sub_locs.count.return_value = 1
            sub_locs.nth.return_value = sub_item

            t_items = []
            for lbl in menu_labels:
                it = mock.MagicMock()
                it.inner_text.return_value = lbl
                it.click.side_effect = lambda label=lbl: clicked.append(label)
                t_items.append(it)
            t_locs = mock.MagicMock()
            t_locs.count.return_value = len(t_items)
            t_locs.nth.side_effect = lambda idx: t_items[idx]

            def loc_disp(sel: str):
                m = mock.MagicMock()
                if "bard-mode-menu-button" in sel:
                    m.first = switcher_loc
                elif '.cdk-overlay-pane [role="menuitem"]' in sel:
                    return sub_locs
                elif "submenu-container" in sel:
                    return t_locs
                else:
                    m.first = mock.MagicMock()
                    m.first.is_visible.return_value = False
                return m

            fake_page = mock.MagicMock()
            fake_page.locator.side_effect = loc_disp
            with mock.patch.object(web_relay.time, "sleep", return_value=None):
                web_relay._select_gemini_model(fake_page, "4 Neon", thinking=thinking)
            return clicked

        # Prefers XHigh over High even when High appears earlier in the menu
        self.assertEqual(_run_select(["Low", "Medium", "High", "XHigh"], "XHigh"), ["XHigh"])
        # Prefers Extra High over High when XHigh is labeled Extra High
        self.assertEqual(_run_select(["Low", "High", "Extra High"], "XHigh"), ["Extra High"])
        # Falls back cleanly to High when XHigh is absent from the Web Gemini UI
        self.assertEqual(_run_select(["Low", "Medium", "High"], "XHigh"), ["High"])

        # Harness script embeds ordered XHigh -> Extra High -> High fallback and compiles cleanly
        harness_script = web_relay._build_browser_harness_relay_script(
            task_id="t_xhigh_1",
            task_text="Plan architecture",
            candidates=["4 Neon"],
            thinking="XHigh",
        )
        compile(harness_script, "<harness_xhigh>", "exec")
        self.assertIn('["xhigh", "extra high", "high"]', harness_script)

        # Execute _select_model extracted from harness_script with fake js() bridge
        captured_js: list[str] = []
        ns_exec: dict = {
            "js": lambda expr: (captured_js.append(expr) or ("4 Neon" if "bard-mode-menu-button" in expr else True)),
            "wait": lambda _s: None,
        }
        # Only define helper functions from the template up through _select_model
        prefix_src = harness_script.split("def _upload_attachments", 1)[0]
        exec(prefix_src, ns_exec)
        ns_exec["_select_model"](["4 Neon"], "XHigh")
        thinking_js = [s for s in captured_js if "submenu-container" in s]
        self.assertEqual(len(thinking_js), 1)
        self.assertIn('const wants = ["xhigh", "extra high", "high"];', thinking_js[0])

    def test_browser_harness_create_image_tool_mode_and_asset_capture(self) -> None:
        import base64

        png_bytes = b"\x89PNG\r\n\x1a\n" + (b"\x00" * 64)
        png_b64 = base64.b64encode(png_bytes).decode("ascii")
        data_url = f"data:image/png;base64,{png_b64}"

        with tempfile.TemporaryDirectory() as tmp:
            assets_dir = Path(tmp) / "out_assets"
            script = web_relay._build_browser_harness_relay_script(
                task_id="t_img_1",
                task_text="Generate a minimal diagram",
                gemini_url="https://gemini.google.com/app",
                candidates=["4 Neon"],
                thinking="High",
                timeout=180,
                tool_mode="create_image",
                assets_out_dir=assets_dir,
            )
            compile(script, "<harness_create_image>", "exec")
            self.assertIn("def _enable_tool_mode", script)
            self.assertIn("imgCnt", script)
            self.assertIn("hasSpinner", script)
            self.assertIn("def _save_generated_assets", script)
            self.assertIn("create image|生成图片", script)
            self.assertIn("Page.captureScreenshot", script)

            clock = {"t": 100.0}
            probe_step = {"n": 0}
            cdp_calls: list[tuple[str, dict]] = []
            tool_clicks: list[str] = []

            def fake_js(expr: str):
                if "__agyDomChunks" in expr:
                    return 1
                if "authSel" in expr and "accounts.google.com" in expr and "return state" not in expr:
                    return ""
                if "bard-mode-menu-button" in expr and "getBoundingClientRect" in expr:
                    return True
                if "cur_label" in expr or "btn.innerText" in expr:
                    return "4 Neon"
                if "Upload & tools" in expr:
                    tool_clicks.append("open")
                    return True
                if "create image|" in expr and ".cdk-overlay-pane" in expr:
                    tool_clicks.append("select_create_image")
                    return True
                if "execCommand" in expr:
                    return True
                if expr.strip() == "document.querySelectorAll('model-response').length":
                    return 0
                if "Send message" in expr:
                    return True
                if "model-response" in expr and "empty ||" in expr:
                    return True
                if "stopActive" in expr and "imgCnt" in expr:
                    probe_step["n"] += 1
                    # First poll has text only (imgCnt=0); must wait until imgCnt > 0
                    if probe_step["n"] == 1:
                        return {
                            "count": 1,
                            "stopActive": False,
                            "hasSpinner": False,
                            "err": False,
                            "len": 20,
                            "imgCnt": 0,
                            "sig": "20:0:Generating...",
                        }
                    return {
                        "count": 1,
                        "stopActive": False,
                        "hasSpinner": False,
                        "err": False,
                        "len": 0,
                        "imgCnt": 4,
                        "sig": "0:4:",
                    }
                if "window.__agyResp =" in expr:
                    return 0
                if "seen.has(src)" in expr:
                    return [
                        {"src": data_url, "alt": "img1", "w": 512, "h": 512},
                        {"src": "https://lh3.googleusercontent.com/gen/img2", "alt": "img2", "w": 512, "h": 512},
                        {"src": "blob:https://gemini.google.com/img3", "alt": "img3", "w": 512, "h": 512},
                        {"src": "https://lh3.googleusercontent.com/gen/img4", "alt": "img4", "w": 512, "h": 512},
                    ]
                if "toDataURL('image/png')" in expr:
                    if "img3" in expr:
                        return data_url
                    return ""
                if "scrollIntoView" in expr:
                    return {"x": 10, "y": 20, "width": 300, "height": 200}
                if expr.strip() == "location.href":
                    return "https://gemini.google.com/u/0/app/imgchat1"
                return ""

            def fake_cdp(method: str, **params):
                cdp_calls.append((method, params))
                if method == "Target.createTarget":
                    return {"targetId": "owned-img-tab"}
                if method == "Target.attachToTarget":
                    return {"sessionId": "owned-img-sess"}
                if method == "Runtime.evaluate":
                    expr = params.get("expression", "")
                    if "await fetch(" in expr:
                        if "img2" in expr:
                            return {"result": {"type": "string", "value": data_url}}
                        return {"result": {"type": "string", "value": ""}}
                    return {"result": {"value": fake_js(expr)}}
                if method == "Page.captureScreenshot":
                    return {"data": png_b64}
                return {}

            def fake_wait(sec: float):
                clock["t"] += float(sec)

            captured_out = io.StringIO()
            ns = {
                "current_tab": lambda: {"targetId": "t0", "url": "https://gemini.google.com/u/0/app"},
                "list_tabs": lambda include_chrome=False: [],
                "cdp": fake_cdp,
                "switch_tab": lambda tid: None,
                "activate_tab": lambda tid: None,
                "goto_url": lambda url: None,
                "close_tab": lambda tid: None,
                "js": fake_js,
                "wait": fake_wait,
                "upload_file": lambda *a, **kw: None,
                "dispatch_key": lambda *a, **kw: None,
            }
            with mock.patch("builtins.print", side_effect=lambda *a, **kw: captured_out.write(" ".join(str(x) for x in a) + "\n")), mock.patch(
                "time.monotonic", side_effect=lambda: clock["t"]
            ):
                exec(compile(script, "<harness_create_image>", "exec"), ns)

            parsed = web_relay._parse_harness_result_stdout(captured_out.getvalue())
            self.assertIsNotNone(parsed)
            assert parsed is not None
            self.assertTrue(parsed["ok"])
            self.assertEqual(tool_clicks, ["open", "select_create_image"])
            self.assertGreaterEqual(probe_step["n"], 4)
            self.assertEqual(len(parsed["saved_assets"]), 4)
            for idx_num, asset_path_str in enumerate(parsed["saved_assets"], start=1):
                ap = Path(asset_path_str)
                self.assertTrue(ap.is_file())
                self.assertEqual(ap.name, f"gemini_asset_{idx_num:02d}.png")
                self.assertEqual(ap.read_bytes(), png_bytes)
            self.assertIn("Generated 4 visual asset(s).", parsed["result_md"])
            self.assertTrue(any(m == "Runtime.evaluate" and kw.get("awaitPromise") for m, kw in cdp_calls))
            self.assertTrue(any(m == "Page.captureScreenshot" and kw.get("clip", {}).get("scale") == 1 for m, kw in cdp_calls))

            # Verify relay_via_browser_harness returns saved_assets and allows empty result_md when saved_assets is non-empty
            fake_harness_bin = Path(tmp) / "browser-harness"
            fake_harness_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_harness_bin.chmod(0o755)
            fake_asset = assets_dir / "gemini_asset_01.png"
            fake_proc = subprocess.CompletedProcess(
                [str(fake_harness_bin)],
                0,
                stdout="AGY_RELAY_RESULT_JSON:" + json.dumps({
                    "ok": True,
                    "result_md": "",
                    "selected_model": "4 Neon",
                    "fallback_used": False,
                    "latency_s": 1.5,
                    "saved_assets": [str(fake_asset)],
                }) + "\n",
                stderr="",
            )
            with mock.patch.object(
                web_relay, "_resolve_browser_harness_bin", return_value=fake_harness_bin
            ), mock.patch.object(
                web_relay.subprocess, "run", return_value=fake_proc
            ) as mock_sub:
                h_res = web_relay.relay_via_browser_harness(
                    "t_img_wrap",
                    "Draw diagram",
                    bridge_root=Path(tmp),
                    tool_mode="create_image",
                    assets_out_dir=assets_dir,
                )
            self.assertEqual(h_res["saved_assets"], [str(fake_asset)])
            self.assertIn("Generated 1 visual asset(s).", h_res["result_md"])
            sent_script = mock_sub.call_args.kwargs["input"]
            self.assertIn('TOOL_MODE = "create_image"', sent_script)
            self.assertIn(str(assets_dir.resolve()), sent_script)

    def test_cmd_run_browser_harness_create_image_archives_saved_assets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "bridge"
            buf = io.StringIO()
            with mock.patch.object(sys, "stdout", buf):
                self.assertEqual(bridge.main(["init", "--bridge-root", str(root), "--no-sync"]), 0)

            harness_calls: list[dict] = []

            def fake_harness(**kwargs):
                harness_calls.append(kwargs)
                assets_dir = Path(kwargs["assets_out_dir"])
                assets_dir.mkdir(parents=True, exist_ok=True)
                img_path = assets_dir / "gemini_asset_01.png"
                img_path.write_bytes(b"\x89PNG\r\n\x1a\nfakeimg")
                return {
                    "result_md": f"# Result: {kwargs['task_id']}\n\nGenerated 1 visual asset(s).\n",
                    "selected_model": "4 Neon",
                    "fallback_used": False,
                    "latency_s": 2.1,
                    "saved_assets": [str(img_path)],
                    "chat_url": "https://gemini.google.com/app/img123",
                }

            out_buf = io.StringIO()
            with mock.patch.object(
                bridge.web_relay, "is_browser_harness_available", return_value=True, create=True
            ), mock.patch.object(
                bridge.web_relay, "relay_via_browser_harness", side_effect=fake_harness, create=True
            ), mock.patch.object(sys, "stdout", out_buf):
                rc = bridge.main([
                    "run", "--bridge-root", str(root), "--no-sync", "--synthetic",
                    "--mode", "browser-harness", "--tool-mode", "create_image",
                    "--type", "content-draft", "--title", "Create image via harness",
                    "--instructions", "Draw a clean system architecture diagram.",
                ])
            self.assertEqual(rc, 0)
            res = json.loads(out_buf.getvalue())
            task_id = res["task_id"]
            self.assertEqual(res["mode"], "browser-harness")
            self.assertEqual(len(harness_calls), 1)
            self.assertEqual(harness_calls[0]["tool_mode"], "create_image")
            self.assertEqual(Path(harness_calls[0]["assets_out_dir"]), root / "02_OUTBOX" / f"{task_id}_assets")

            archived_img = root / "03_ARCHIVE" / task_id / "assets" / "gemini_asset_01.png"
            self.assertTrue(archived_img.is_file())
            self.assertFalse((root / "02_OUTBOX" / f"{task_id}_assets").exists())
            self.assertEqual(res["saved_assets"], [str(archived_img)])

            # Also verify cmd_relay with empty tool_mode preserves old call signature (no tool_mode/assets_out_dir keys)
            legacy_calls: list[dict] = []

            def fake_legacy_harness(
                *,
                task_id,
                task_text,
                snapshot_path,
                gemini_url,
                model,
                thinking,
                timeout,
                extra_attachments,
                wait_allow_seconds,
                upload_timeout,
                debug_upload,
                bridge_root=None,
            ):
                legacy_calls.append({"task_id": task_id})
                return {
                    "result_md": f"# Result: {task_id}\n\nLegacy ok.\n",
                    "selected_model": "4 Neon",
                    "fallback_used": False,
                    "latency_s": 1.0,
                }

            pack_buf = io.StringIO()
            with mock.patch.object(sys, "stdout", pack_buf):
                self.assertEqual(
                    bridge.main([
                        "pack", "--bridge-root", str(root), "--no-sync", "--synthetic",
                        "--type", "research", "--title", "Legacy sig", "--instructions", "Check.",
                    ]),
                    0,
                )
            legacy_tid = json.loads(pack_buf.getvalue())["taskId"]
            relay_buf = io.StringIO()
            with mock.patch.object(
                bridge.web_relay, "relay_via_browser_harness", side_effect=fake_legacy_harness, create=True
            ), mock.patch.object(sys, "stdout", relay_buf):
                self.assertEqual(
                    bridge.main([
                        "relay", "--bridge-root", str(root), "--no-sync",
                        "--task-id", legacy_tid, "--mode", "browser-harness",
                    ]),
                    0,
                )
            self.assertEqual(len(legacy_calls), 1)

    def test_harness_model_selection_drift_and_upload_mount_hardening(self) -> None:
        import time as _time

        harness_script = web_relay._build_browser_harness_relay_script(
            task_id="t_carbon_drift",
            task_text="Check model drift hardening",
            candidates=["4 Carbon", "4 Hydrogen"],
            thinking="High",
        )
        compile(harness_script, "<harness_carbon_drift>", "exec")
        prefix_src = harness_script.split("def _upload_attachments", 1)[0]

        # 1) Delayed overlay mount (empty first 2 polls, mounts Carbon on 3rd poll) -> selects 4 Carbon, no drift
        poll_cnt = {"n": 0}
        pill_state = {"val": "4 Hydrogen"}
        clicked_models: list[str] = []

        def fake_js_delayed(expr: str):
            if "findModeBtn" in expr and "btn.click()" in expr:
                return True
            if "findModeBtn" in expr:
                return pill_state["val"]
            if "open: vis.length > 0" in expr:
                poll_cnt["n"] += 1
                if poll_cnt["n"] < 3:
                    return {"open": False, "count": 0, "items": []}
                return {
                    "open": True,
                    "count": 2,
                    "items": [{"txt": "4 Carbon", "disabled": False}, {"txt": "4 Hydrogen", "disabled": False}],
                }
            if "const allowBare" in expr:
                if "4 carbon" in expr:
                    clicked_models.append("4 Carbon")
                    pill_state["val"] = "4 Carbon"
                    return "4 Carbon"
                return ""
            if "thinking\\s*level" in expr and "sub.click()" in expr:
                return True
            if "thinking\\s*level" in expr:
                return True
            if "submenu-container" in expr:
                return True
            if "menuitemradio" in expr:
                return True
            return True

        ns1: dict = {"js": fake_js_delayed, "wait": lambda _s: None}
        exec(prefix_src, ns1)
        diag1: dict = {}
        idx1, model1 = ns1["_select_model"](["4 Carbon", "4 Hydrogen"], "High", diag_out=diag1)
        self.assertEqual((idx1, model1), (0, "4 Carbon"))
        self.assertEqual(clicked_models, ["4 Carbon"])
        self.assertGreaterEqual(poll_cnt["n"], 3)

        # 2) Already-selected 4 Carbon + High thinking -> never clicks model candidates (no downgrade)
        clicked_models2: list[str] = []
        opened_sub_menu = {"reopened": 0}

        def fake_js_already(expr: str):
            if "findModeBtn" in expr and "btn.click()" in expr:
                opened_sub_menu["reopened"] += 1
                return True
            if "findModeBtn" in expr:
                return "4 Carbon"
            if "const allowBare" in expr:
                clicked_models2.append(expr)
                return ""
            if "open: vis.length > 0" in expr:
                return {"open": True, "count": 1, "items": [{"txt": "Thinking level", "disabled": False}]}
            if "thinking\\s*level" in expr and "sub.click()" in expr:
                return True
            if "thinking\\s*level" in expr:
                return False
            if "submenu-container" in expr:
                return True
            if "menuitemradio" in expr:
                return True
            return True

        ns2: dict = {"js": fake_js_already, "wait": lambda _s: None}
        exec(prefix_src, ns2)
        idx2, model2 = ns2["_select_model"](["4 Carbon", "4 Hydrogen"], "High")
        self.assertEqual((idx2, model2), (0, "4 Carbon"))
        self.assertEqual(clicked_models2, [])
        self.assertEqual(opened_sub_menu["reopened"], 1)

        # 3) Empty overlay twice -> retries 4 Carbon 2x, NEVER falls back to 4 Hydrogen, reports truthful pill + diag
        menu_opens = {"n": 0}
        fallback_clicks: list[str] = []

        def fake_js_empty_overlay(expr: str):
            if "findModeBtn" in expr and "btn.click()" in expr:
                menu_opens["n"] += 1
                return True
            if "findModeBtn" in expr:
                return "4 Hydrogen"
            if "open: vis.length > 0" in expr:
                return {"open": False, "count": 0, "items": []}
            if "const allowBare" in expr:
                fallback_clicks.append(expr)
                return ""
            return True

        clock3 = {"t": 100.0}
        ns3: dict = {
            "js": fake_js_empty_overlay,
            "wait": lambda s: clock3.__setitem__("t", clock3["t"] + float(s)),
        }
        exec(prefix_src, ns3)
        diag3: dict = {}
        with mock.patch.object(_time, "monotonic", side_effect=lambda: clock3["t"]):
            idx3, model3 = ns3["_select_model"](["4 Carbon", "4 Hydrogen"], "", diag_out=diag3)
        self.assertEqual(model3, "4 Hydrogen")
        self.assertEqual(menu_opens["n"], 2)
        self.assertEqual(diag3.get("model_select_attempts"), 2)
        self.assertFalse(any("4 hydrogen" in c for c in fallback_clicks))

        # 4) Disabled 4 Carbon with visible 4 Hydrogen -> fallback allowed, picks 4 Hydrogen with picker_items_seen
        def fake_js_disabled(expr: str):
            if "findModeBtn" in expr and "btn.click()" in expr:
                return True
            if "findModeBtn" in expr:
                return "4 Hydrogen"
            if "open: vis.length > 0" in expr:
                return {
                    "open": True,
                    "count": 2,
                    "items": [
                        {"txt": "4 Carbon (Unavailable)", "disabled": True},
                        {"txt": "4 Hydrogen", "disabled": False},
                    ],
                }
            if "const allowBare" in expr:
                if "4 hydrogen" in expr:
                    return "4 Hydrogen"
                return ""
            return True

        ns4: dict = {"js": fake_js_disabled, "wait": lambda _s: None}
        exec(prefix_src, ns4)
        diag4: dict = {}
        idx4, model4 = ns4["_select_model"](["4 Carbon", "4 Hydrogen"], "", diag_out=diag4)
        self.assertEqual((idx4, model4), (1, "4 Hydrogen"))
        self.assertEqual(diag4.get("picker_items_seen"), ["4 Carbon (Unavailable)", "4 Hydrogen"])

        # 5) SCORE_AND_MARK_FILE_INPUT_JS shadowRoot traversal + _ensure_upload_input hook install/restore
        self.assertIn("shadowRoot", web_relay.SCORE_AND_MARK_FILE_INPUT_JS)
        upload_src = harness_script.split("def _insert_and_send", 1)[0]
        hook_events: list[str] = []
        open_attempts = {"n": 0}

        def fake_js_upload(expr: str):
            if "accounts.google.com" in expr and "authSel" in expr:
                return ""
            if "matchedCount" in expr:
                return {"count": 1, "matchedCount": 1, "visSpins": 0, "errorText": "", "authError": "", "urlPath": "/app"}
            if "__agyOrigInputClick" in expr and "delete window.__agyOrigInputClick" in expr:
                hook_events.append("restore")
                return True
            if "__agyOrigInputClick" in expr:
                hook_events.append("install")
                return True
            if "candidatesSummary" in expr:
                if open_attempts["n"] >= 2:
                    return {"found": True, "count": 1, "validCount": 1, "selectedAccept": ".txt", "selectedMultiple": False}
                return {"found": False, "count": 0, "validCount": 0}
            if "upload\\s*&\\s*tools" in expr or ("upload" in expr.lower() and "getBoundingClientRect" in expr):
                open_attempts["n"] += 1
                return True
            if "upload files?" in expr.lower():
                return "Upload files" if open_attempts["n"] >= 2 else ""
            if ".cdk-overlay-pane" in expr:
                return open_attempts["n"] >= 2
            return ""

        clock_u = {"t": 200.0}
        ns_u: dict = {
            "js": fake_js_upload,
            "wait": lambda s: clock_u.__setitem__("t", clock_u["t"] + float(s)),
            "cdp": lambda method, **kw: (
                {"root": {"nodeId": 1}} if method == "DOM.getDocument" else {"nodeId": 2}
            ),
        }
        exec(upload_src, ns_u)
        with mock.patch.object(_time, "monotonic", side_effect=lambda: clock_u["t"]):
            ns_u["_upload_attachments"](["/tmp/demo.txt"])
        self.assertEqual(hook_events, ["install", "restore"])
        self.assertEqual(open_attempts["n"], 2)

        # 6) ego-browser script mirrors modelMatchesLabel word-boundary, 2x retry, and detached click hook
        ego_js = web_relay._build_ego_browser_relay_script(
            task_id="t_ego_1",
            task_text="hi",
            attachments=[],
            assets_out_dir="",
            gemini_url="https://gemini.google.com/app",
            candidates=["4 Carbon", "4 Hydrogen"],
            thinking="High",
            timeout=120,
        )
        self.assertIn("__agyOrigInputClick", ego_js)
        self.assertIn("pickerItemsSeen", ego_js)
        self.assertIn("modelSelectAttempts", ego_js)

    def test_c8_structured_failover_guard_and_status_429(self) -> None:
        class _CodedErr(Exception):
            def __init__(self, msg: str, code: int) -> None:
                super().__init__(msg)
                self.code = code

        # Structured caller/validation faults NEVER trigger failover or cooldown
        for exc in (
            bridge.BridgeError("Error -32602: quota_limit exceeded"),
            ValueError("rate_limit quota HTTP 429"),
            TypeError("invalid argument type"),
            KeyError("missing_key"),
            _CodedErr("quota exceeded", -32602),
            _CodedErr("rate_limit", -32601),
            bridge.BridgeError("Invalid params: arguments for 'run' must be an object"),
            bridge.BridgeError("Unknown tool: bridge_run"),
        ):
            self.assertEqual(
                bridge._is_failover_eligible_error(exc),
                (False, ""),
                f"Expected non-failover for structured fault {exc!r}",
            )

        # Bare "429" inside compacted logs/byte counts NEVER triggers false rate_limit
        self.assertEqual(
            bridge._is_failover_eligible_error(
                bridge.BridgeError("Relay error while reading compacted log containing 429 bytes")
            ),
            (False, ""),
        )

        # Status-prefixed 429 and explicit rate_limit contexts DO trigger rate_limit failover
        for exc in (
            bridge.BridgeError("HTTP 429 Too Many Requests"),
            bridge.BridgeError("Upstream failed with status=429"),
            bridge.BridgeError("429 Too Many Requests from Gemini"),
        ):
            self.assertEqual(
                bridge._is_failover_eligible_error(exc),
                (True, "rate_limit"),
                f"Expected rate_limit failover for {exc!r}",
            )


class Wave2PerfAndIsolationTests(unittest.TestCase):
    def test_lazy_import_skips_heavy_modules(self) -> None:
        code = (
            "import sys, bridge; "
            "heavy = ('web_relay', 'autopilot', 'brain_handoff', 'github_mcp', 'guard_ops', "
            "'relay_daemon', 'usage_report', 'pool_router', 'prompt_presets', 'sanitizer'); "
            "loaded = [m for m in heavy if m in sys.modules]; "
            "assert not loaded, loaded"
        )
        proc = subprocess.run(
            [sys.executable, "-B", "-c", code],
            cwd=str(Path(__file__).resolve().parent),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_fast_cli_help_and_offline_status_skip_bridge_import(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            code = (
                "import sys, fast_cli; "
                f"assert fast_cli.main(['--help']) == 0; "
                f"assert fast_cli.main(['--bridge-root', {tmp!r}, '--no-sync', 'status']) == 0; "
                "assert 'bridge' not in sys.modules"
            )
            proc = subprocess.run(
                [sys.executable, "-B", "-c", code],
                cwd=str(Path(__file__).resolve().parent),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_try_copy_clipboard_ignores_child_holding_pipes(self) -> None:
        import time

        with tempfile.TemporaryDirectory() as tmp:
            fake_bin = Path(tmp) / "bin"
            fake_bin.mkdir()
            fake_xclip = fake_bin / "xclip"
            fake_xclip.write_text(
                "#!/bin/sh\n"
                "cat >/dev/null\n"
                "(sleep 2) &\n"
                "exit 0\n",
                encoding="utf-8",
            )
            fake_xclip.chmod(0o755)
            t0 = time.monotonic()
            with mock.patch.dict(os.environ, {"DISPLAY": ":99", "PATH": f"{fake_bin}:/usr/bin:/bin"}), mock.patch.object(
                sys, "platform", "linux"
            ):
                ok, tool = bridge._try_copy_clipboard("payload")
            elapsed = time.monotonic() - t0
            self.assertTrue(ok)
            self.assertEqual(tool, "xclip")
            self.assertLess(elapsed, 1.0)

    def test_neon_xhigh_defaults_and_no_carbon_in_cascades(self) -> None:
        import autopilot  # noqa: E402
        import guard_ops  # noqa: E402
        import relay_daemon  # noqa: E402

        parser = bridge.build_parser()
        for argv in (
            ["run", "Explain TCP"],
            ["ask", "Explain TCP"],
            ["pack", "--type", "research", "--title", "T", "--instructions", "Check"],
            ["fanout", "--specs", "specs.json"],
        ):
            ns = parser.parse_args(argv)
            self.assertEqual((ns.model, ns.thinking), ("4 Neon", "XHigh"), argv)

        self.assertEqual(bridge.resolve_default_timeout_s("4 Neon"), 420)
        self.assertEqual(bridge.resolve_default_timeout_s("4 Hydrogen"), 240)
        self.assertNotIn("4 Carbon", web_relay.MODEL_FALLBACK_CHAIN)
        self.assertEqual(web_relay.MODEL_FALLBACK_CHAIN, ("4 Neon", "4 Hydrogen", "Pro", "Thinking", "Fast"))
        self.assertEqual(web_relay._build_harness_model_candidates("4 Neon"), ["4 Neon", "4 Hydrogen"])

        rd_src = Path(relay_daemon.__file__).read_text(encoding="utf-8")
        self.assertIn('["4 Neon", "4 Hydrogen"]', rd_src)
        self.assertNotIn('["4 Neon", "4 Carbon", "4 Hydrogen"]', rd_src)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bridge_work"
            src_file = Path(tmp) / "sample.py"
            src_file.write_text("def x():\n    return 1\n", encoding="utf-8")
            with mock.patch.object(autopilot, "spawn_background_job", return_value={"dispatched": True}) as spy_bg:
                bridge.main(["run", "--bridge-root", str(root), "--no-sync", "--bg", "Quick check"])
                self.assertEqual((spy_bg.call_args.kwargs["model"], spy_bg.call_args.kwargs["thinking"]), ("4 Neon", "XHigh"))
                bridge.main(["run", "--bridge-root", str(root), "--no-sync", "--bg", "--model", "4 Hydrogen", "Quick check"])
                self.assertEqual((spy_bg.call_args.kwargs["model"], spy_bg.call_args.kwargs["thinking"]), ("4 Hydrogen", "High"))

            seen_models: List[Tuple[str, str]] = []

            def fake_harness(**kw):
                seen_models.append((kw["model"], kw["thinking"]))
                if kw["model"] == "4 Neon":
                    raise web_relay.WebRelayTimeoutError("timeout", task_id=kw["task_id"])
                return {"result_md": "# Result\n\nok\n", "selected_model": kw["model"], "latency_s": 0.1}

            pr_no_casc = type("PRNoCasc", (), {
                "compute_digest_key": staticmethod(bridge.pool_router.compute_digest_key),
                "read_file_digest": staticmethod(bridge.pool_router.read_file_digest),
                "write_file_digest": staticmethod(bridge.pool_router.write_file_digest),
                "resolve_account_urls": staticmethod(lambda _c=None: [(None, web_relay.DEFAULT_GEMINI_URL)]),
            })()
            with mock.patch.object(web_relay, "is_browser_harness_available", return_value=True), mock.patch.object(
                web_relay, "relay_via_browser_harness", side_effect=fake_harness
            ), mock.patch.object(bridge, "pool_router", pr_no_casc):
                rc = bridge.main([
                    "digest", "--bridge-root", str(root), "--no-sync", "--refresh",
                    "--project", str(tmp), "sample.py",
                ])
            self.assertEqual(rc, 0)
            self.assertEqual(seen_models, [("4 Neon", "XHigh"), ("4 Hydrogen", "XHigh")])
            self.assertTrue(all(m != "4 Carbon" for m, _ in seen_models))

            fake_guard_repo = Path(tmp) / "fake_guard_repo"
            fake_scripts = fake_guard_repo / "plugins" / "agy-gemini-bridge" / "scripts"
            fake_scripts.mkdir(parents=True)
            (fake_scripts / "agy_guard.py").write_text(
                "def classify_prompt_intent(_prompt, **_kw):\n"
                "    return {'would_nudge': True, 'tier': 'everyday', 'signals': []}\n",
                encoding="utf-8",
            )
            with mock.patch.object(
                guard_ops, "load_guard_config_normalized", return_value={"trigger_sensitivity": "balanced"}
            ):
                res = guard_ops.guard_test_prompt("Explain TCP", repo_root=fake_guard_repo)
        self.assertEqual((res["recommended_model"], res["recommended_thinking"]), ("4 Neon", "XHigh"))


if __name__ == "__main__":
    unittest.main()
