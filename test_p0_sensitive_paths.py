"""Regression checks for the Python hook and outbound file policy."""

import io
import json
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock

from test_guard import agy_guard
import bridge
from sanitizer import build_clean_snapshot


class P0SensitivePathsTests(unittest.TestCase):
    def test_browser_gets_private_staged_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "safe.png"
            source.write_bytes(b"\x00fixture")
            copied = []

            def send(**kwargs):
                path, = kwargs["extra_attachments"]
                copied.append(path)
                self.assertNotEqual(path, source)
                self.assertEqual(path.name, source.name)
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                source.unlink()
                self.assertEqual(path.read_bytes(), b"\x00fixture")
                return "ok"

            with mock.patch.object(bridge, "_execute_staged_web_relay", side_effect=send):
                self.assertEqual(bridge._execute_web_relay_with_failover(
                    snapshot_path=None, extra_attachments=[source]), "ok")
                self.assertFalse(copied[0].exists())

    def test_sensitive_paths_are_denied_before_hook_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".env").write_text("fixture", encoding="utf-8")
            (root / "alias").symlink_to(".env")
            (root / "broken").symlink_to("missing")
            (root / "loop").symlink_to("loop")
            (root / ".env.d").mkdir()
            (root / ".env.d" / "file.txt").touch()
            (root / "parent_alias").symlink_to(".env.d")
            for name in ("alias", "broken", "loop", "parent_alias/file.txt"):
                with self.subTest(name=name):
                    payload = {"cwd": tmp, "toolCall": {
                        "name": "mcp_agy-gemini-bridge_run", "args": {"files": [name]}}}
                    self.assertEqual(agy_guard.evaluate_hook("agy", "PreToolUse", payload)["decision"], "deny")
                    with self.assertRaises(bridge.BridgeError):
                        bridge._read_safe_text(root / name, (name,))
            (root / "safe.txt").write_text("safe content", encoding="utf-8")
            self.assertEqual(bridge._read_safe_text(root / "safe.txt", ("safe.txt",))[0], "safe content")
            # Benign ancestor directory names (token-service, build) must NOT false-deny.
            for rel_ok, cand_name in (("token-service/main.py", "token-service/main.py"), ("build/notes.md", "notes.md")):
                p_ok = root / rel_ok
                p_ok.parent.mkdir(parents=True, exist_ok=True)
                p_ok.write_text("ok content", encoding="utf-8")
                self.assertEqual(bridge._read_safe_text(p_ok, (cand_name,))[0], "ok content")
                payload_ok = {"cwd": tmp, "toolCall": {"name": "read_file", "args": {"Path": str(p_ok)}}}
                self.assertEqual(agy_guard.evaluate_hook("agy", "PreToolUse", payload_ok)["decision"], "allow")
            # Missing path beneath a symlinked parent dir (like macOS /var -> /private/var) is allowed.
            real_sub = root / "real_sub"
            real_sub.mkdir()
            sym_sub = root / "sym_sub"
            sym_sub.symlink_to(real_sub)
            payload_miss = {"cwd": tmp, "toolCall": {"name": "read_file", "args": {"Path": str(sym_sub / "not_yet.py")}}}
            self.assertEqual(agy_guard.evaluate_hook("agy", "PreToolUse", payload_miss)["decision"], "allow")
            # Missing path beneath a symlink targeting .env.d is still denied.
            payload_env_miss = {"cwd": tmp, "toolCall": {"name": "read_file", "args": {"Path": str(root / "parent_alias" / "future.txt")}}}
            self.assertEqual(agy_guard.evaluate_hook("agy", "PreToolUse", payload_env_miss)["decision"], "deny")
            with tempfile.TemporaryDirectory() as snapshots:
                snapshot = build_clean_snapshot(
                    project_dir=root, snapshots_root=Path(snapshots),
                    file_specs=["safe.txt", "alias", "broken", "loop", "parent_alias/file.txt"])
                self.assertEqual(snapshot.included_files, ["safe.txt"])
                self.assertNotIn("fixture", snapshot.snapshot_text)

    def test_internal_failure_still_denies_when_error_logger_fails(self):
        for platform in ("agy", "claude"):
            stdin = io.StringIO(json.dumps({"tool_name": "Read", "tool_input": {"file_path": "/tmp/safe.txt"}}))
            stdout = io.StringIO()
            with mock.patch.object(agy_guard.sys, "stdin", stdin), mock.patch.object(agy_guard.sys, "stdout", stdout), \
                 mock.patch.object(agy_guard, "evaluate_hook", side_effect=RuntimeError), \
                 mock.patch.object(agy_guard, "_log_guard_error", side_effect=RuntimeError):
                self.assertEqual(agy_guard.main(["--platform", platform, "--event", "PreToolUse"]), 0)
            decision = json.loads(stdout.getvalue())
            self.assertEqual(decision.get("decision") or decision["hookSpecificOutput"]["permissionDecision"], "deny")
