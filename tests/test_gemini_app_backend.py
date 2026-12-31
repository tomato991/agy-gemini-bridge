#!/usr/bin/env python3
"""Unit and negative-control tests for gemini_app_backend (PR-1 foundation)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import fast_cli  # noqa: E402
import gemini_app_backend as gab  # noqa: E402


def _init_git_repo(repo_dir: Path, remote_url: str = "https://github.com/example/toy.git") -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", str(repo_dir)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "remote", "add", "origin", remote_url], check=True)


class TestGeminiAppBackend(unittest.TestCase):
    def test_vendor_checksums_pass(self) -> None:
        res = gab.verify_vendor_checksums()
        self.assertTrue(res["ok"], res)
        self.assertEqual(set(res["files"].keys()), set(gab.VENDOR_SHA256.keys()))

    def test_non_macos_health_skips_import_and_reports_unsupported(self) -> None:
        res = gab.get_gemini_app_health(platform_name="linux")
        self.assertFalse(res["available"])
        self.assertEqual(res["reason"], "unsupported_platform")
        self.assertFalse(res["live_send_enabled"])
        res_win = gab.get_gemini_app_health(platform_name="win32")
        self.assertEqual(res_win["reason"], "unsupported_platform")

    def test_recursion_guard_blocks_depth_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "toy"
            proj.mkdir()
            with self.assertRaises(gab.GeminiAppPolicyError) as ctx:
                gab.validate_project_dir(proj, env={"AGY_BRIDGE_DEPTH": "1"}, home_dir=Path("/nonexistent-home"))
            self.assertEqual(ctx.exception.code, "recursion_blocked")

    def test_airgap_and_invalid_policy_hard_block(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "toy"
            proj.mkdir()
            (proj / ".agy-bridge-policy.toml").write_text("airgap = true\n", encoding="utf-8")
            with self.assertRaises(gab.GeminiAppPolicyError) as ctx:
                gab.validate_project_dir(proj, env={}, home_dir=Path("/nonexistent-home"))
            self.assertEqual(ctx.exception.code, "airgap_blocked")

            (proj / ".agy-bridge-policy.toml").write_text("airgap = maybe\n", encoding="utf-8")
            with self.assertRaises(gab.GeminiAppPolicyError) as ctx2:
                gab.validate_project_dir(proj, env={}, home_dir=Path("/nonexistent-home"))
            self.assertEqual(ctx2.exception.code, "policy_invalid")

    def test_denied_roots_company_paths_and_remotes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / "fakehome"
            home.mkdir()
            with self.assertRaises(gab.GeminiAppPolicyError) as c_home:
                gab.validate_project_dir(home, env={}, home_dir=home)
            self.assertEqual(c_home.exception.code, "denied_root")

            office = base / "office" / "proj"
            office.mkdir(parents=True)
            with self.assertRaises(gab.GeminiAppPolicyError) as c_off:
                gab.validate_project_dir(office, env={}, home_dir=home)
            self.assertEqual(c_off.exception.code, "company_path_blocked")

            sym = base / "link_proj"
            normal = base / "normal"
            normal.mkdir()
            os.symlink(str(normal), str(sym))
            with self.assertRaises(gab.GeminiAppPolicyError) as c_sym:
                gab.validate_project_dir(sym, env={}, home_dir=home)
            self.assertEqual(c_sym.exception.code, "symlink_root_blocked")

            with self.assertRaises(gab.GeminiAppPolicyError) as c_rem:
                gab.validate_project_dir(
                    normal,
                    env={},
                    home_dir=home,
                    remotes_override=["origin\thttps://gitlab.wd.in/pnc/domagv.x2.git (fetch)"],
                )
            self.assertEqual(c_rem.exception.code, "company_remote_blocked")

    def test_snapshot_strips_secrets_redacts_text_and_detects_readonly_violation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            proj = base / "repo"
            _init_git_repo(proj)
            canary_env = "CANARY_SECRET_TOKEN_98765"
            fake_gh = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
            (proj / "app.py").write_text(f"TOKEN = '{fake_gh}'\nprint('hello')\n", encoding="utf-8")
            (proj / ".env").write_text(f"API_KEY={canary_env}\n", encoding="utf-8")
            (proj / "id_rsa").write_text("PRIVATE KEY DATA\n", encoding="utf-8")
            (proj / "link_out.txt").symlink_to(proj / "app.py")
            subprocess.run(["git", "-C", str(proj), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(proj), "commit", "-m", "init"], check=True, capture_output=True)

            snap = gab.build_sanitized_snapshot(
                proj,
                "task-test-01",
                mounts_root=base / "mounts",
                manifests_root=base / "manifests",
                env={},
                home_dir=base / "fakehome",
            )
            self.assertTrue(snap["ok"])
            sdir = Path(snap["snapshot_dir"])
            self.assertTrue((sdir / "app.py").is_file())
            self.assertFalse((sdir / ".env").exists())
            self.assertFalse((sdir / "id_rsa").exists())
            self.assertFalse((sdir / "link_out.txt").exists())
            redacted_app = (sdir / "app.py").read_text(encoding="utf-8")
            self.assertNotIn(fake_gh, redacted_app)
            self.assertGreaterEqual(snap["redaction_count"], 1)

            ok_check = gab.verify_snapshot_readonly(sdir, Path(snap["manifest_path"]))
            self.assertTrue(ok_check["ok"])

            # Mutate snapshot and verify fail-closed readonly_violation
            extra = sdir / "created_by_agent.txt"
            extra.write_text("tamper\n", encoding="utf-8")
            bad_check = gab.verify_snapshot_readonly(sdir, Path(snap["manifest_path"]))
            self.assertFalse(bad_check["ok"])
            self.assertEqual(bad_check["status"], "readonly_violation")
            self.assertEqual(bad_check["violations"][0]["reason"], "unexpected_file")

    def test_allow_edit_requires_opt_in_and_clean_tree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            proj = base / "repo"
            _init_git_repo(proj)
            (proj / "a.txt").write_text("ok\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(proj), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(proj), "commit", "-m", "init"], check=True, capture_output=True)

            with self.assertRaises(gab.GeminiAppPolicyError) as c1:
                gab.validate_edit_mode_preconditions(proj, allow_edit=False, env={}, home_dir=base / "h")
            self.assertEqual(c1.exception.code, "edit_not_allowed")

            ok = gab.validate_edit_mode_preconditions(proj, allow_edit=True, env={}, home_dir=base / "h")
            self.assertTrue(ok["ok"])

            (proj / "a.txt").write_text("dirty\n", encoding="utf-8")
            with self.assertRaises(gab.GeminiAppPolicyError) as c2:
                gab.validate_edit_mode_preconditions(proj, allow_edit=True, env={}, home_dir=base / "h")
            self.assertEqual(c2.exception.code, "dirty_worktree")

    def test_cli_run_gates_on_platform_and_airgap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "toy"
            proj.mkdir()
            (proj / ".agy-bridge-policy.toml").write_text("airgap = true\n", encoding="utf-8")
            with mock.patch.object(sys, "platform", "linux"), mock.patch("sys.stdout") as fake_out:
                rc = fast_cli.main(["gemini-app", "run", "--dir", str(proj), "--prompt", "hi"])
            self.assertEqual(rc, 2)
            payload = json.loads("".join(call.args[0] for call in fake_out.write.call_args_list))
            self.assertEqual(payload["code"], "unsupported_platform")
            self.assertFalse(payload["auto_retried"])

            res = gab.run_gemini_app_task(
                proj, "hi", platform_name="darwin", env={}, is_running_fn=lambda: True,
                mounts_root=Path(tmp) / "m", manifests_root=Path(tmp) / "o", state_dir=Path(tmp) / "s",
                helper_bin=Path(tmp) / "h",
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["code"], "airgap_blocked")
            self.assertFalse(res["auto_retried"])

    def test_dist_files_lookup_and_fast_cli_bridge_root_forwarding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            vendor = base / "share" / "agy-gemini-bridge" / "integrations" / "geminidock"
            vendor.mkdir(parents=True)
            swift_fp = vendor / "ax_helper.swift"
            swift_fp.write_text("// stub\n", encoding="utf-8")

            class _FakeRec:
                parts = ("share", "agy-gemini-bridge", "integrations", "geminidock", "ax_helper.swift")

            class _FakeDist:
                files = [_FakeRec()]
                def locate_file(self, _rec):
                    return swift_fp

            with mock.patch.object(gab, "REPO_ROOT", base / "no_checkout"), \
                 mock.patch("importlib.metadata.distribution", return_value=_FakeDist()):
                self.assertEqual(gab._default_vendor_dir(), vendor)

            proj = base / "repo"
            _init_git_repo(proj)
            (proj / "a.txt").write_text("ok\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(proj), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(proj), "commit", "-m", "init"], check=True, capture_output=True)
            br = base / "fc-bridge"
            with mock.patch("sys.stdout") as fake_out:
                rc = fast_cli.main([
                    "--bridge-root", str(br), "gemini-app", "snapshot-preview", "--dir", str(proj), "--task-id", "fc-01",
                ])
            self.assertEqual(rc, 0)
            payload = json.loads("".join(call.args[0] for call in fake_out.write.call_args_list))
            Path(payload["snapshot_dir"]).resolve().relative_to(br.resolve())

    def test_pr2_readonly_handoff_and_tamper_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            proj = base / "repo"
            _init_git_repo(proj)
            (proj / "a.txt").write_text("clean\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(proj), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(proj), "commit", "-m", "init"], check=True, capture_output=True)
            snap = gab.build_sanitized_snapshot(
                proj, "ro-01", mounts_root=base / "m", manifests_root=base / "o", env={}, home_dir=base / "h",
            )
            sdir = Path(snap["snapshot_dir"])
            handoff = sdir / ".gemini-task" / "20261231-070000-0123456789abcdef0123456789abcdef"
            handoff.mkdir(parents=True)
            (handoff / "brief.md").write_text("b\n", encoding="utf-8")
            (handoff / "result.md").write_text("ok\nDONE\n", encoding="utf-8")
            (handoff / ".alive").write_text("1.0\n", encoding="utf-8")
            self.assertTrue(gab.verify_snapshot_readonly(sdir, Path(snap["manifest_path"]), allowed_handoff_dirs=(".gemini-task",))["ok"])
            (handoff / "extra.sh").write_text("rm -rf /\n", encoding="utf-8")
            bad = gab.verify_snapshot_readonly(sdir, Path(snap["manifest_path"]), allowed_handoff_dirs=(".gemini-task",))
            self.assertEqual(bad["status"], "readonly_violation")

    def test_pr2_build_helper_and_mocked_run_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_app = base / "Gemini.app" / "Contents"
            fake_app.mkdir(parents=True)
            (fake_app / "Info.plist").write_bytes(
                b'<?xml version="1.0" encoding="UTF-8"?><plist version="1.0"><dict>'
                b'<key>CFBundleShortVersionString</key><string>1.159.5.1849</string></dict></plist>'
            )
            h_bin = base / "bin" / "gemini-ax-helper"

            def _fake_runner(cmd, **_kw):
                exe = Path(cmd[0]).name
                if exe == "swiftc":
                    Path(cmd[cmd.index("-o") + 1]).write_text("#!/bin/sh\n", encoding="utf-8")
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if exe == "lipo":
                    return subprocess.CompletedProcess(cmd, 0, "arm64\n", "")
                if exe == "codesign":
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if Path(cmd[0]) == h_bin:
                    sub = cmd[1]
                    if sub == "check":
                        return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True, "gemini_running": True, "connected_folders": [str(base / "m")]}), "")
                    if sub == "composer-ready":
                        return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True, "composer_ready": False, "gemini_running": True}), "")
                    if sub == "read-model":
                        return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True, "model_readable": False, "model_tier": ""}), "")
                    if sub == "resolve-mount":
                        return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True, "folder_mode": "exact"}), "")
                return subprocess.CompletedProcess(cmd, 1, "", "unexpected")

            built = gab.build_ax_helper(helper_bin=h_bin, platform_name="darwin", runner=_fake_runner)
            self.assertTrue(built["ok"])
            self.assertTrue(h_bin.is_file())

            proj = base / "repo"
            _init_git_repo(proj)
            (proj / "a.txt").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(proj), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(proj), "commit", "-m", "init"], check=True, capture_output=True)

            # Closed Gemini.app fails fast with zero retry.
            closed = gab.run_gemini_app_task(
                proj, "hi", task_id="closed-01", platform_name="darwin", env={}, home_dir=base / "h",
                app_path=base / "Gemini.app", helper_bin=h_bin, mounts_root=base / "m",
                manifests_root=base / "o", state_dir=base / "s", is_running_fn=lambda: False, runner=_fake_runner,
            )
            self.assertEqual(closed["code"], "gemini_app_not_running")
            self.assertFalse(closed["auto_retried"])

            # Untested version with missing AX controls fails closed.
            bad_ax = gab.run_gemini_app_task(
                proj, "hi", task_id="badax-01", platform_name="darwin", env={}, home_dir=base / "h",
                app_path=base / "Gemini.app", helper_bin=h_bin, mounts_root=base / "m",
                manifests_root=base / "o", state_dir=base / "s", is_running_fn=lambda: True, runner=_fake_runner,
            )
            self.assertEqual(bad_ax["code"], "gemini_app_unsupported_version")
            self.assertFalse(bad_ax["auto_retried"])

    def test_pr2_allow_edit_returns_unified_diff_without_touching_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_app = base / "Gemini.app" / "Contents"
            fake_app.mkdir(parents=True)
            (fake_app / "Info.plist").write_bytes(
                b'<?xml version="1.0" encoding="UTF-8"?><plist version="1.0"><dict>'
                b'<key>CFBundleShortVersionString</key><string>1.153.4</string></dict></plist>'
            )
            h_bin = base / "bin" / "gemini-ax-helper"
            h_bin.parent.mkdir(parents=True)
            h_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            os.chmod(str(h_bin), 0o700)
            proj = base / "repo"
            _init_git_repo(proj)
            (proj / "a.txt").write_text("line1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(proj), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(proj), "commit", "-m", "init"], check=True, capture_output=True)

            def _runner(cmd, **_kw):
                if Path(cmd[0]) == h_bin:
                    sub = cmd[1]
                    if sub == "check":
                        return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True, "gemini_running": True}), "")
                    if sub == "composer-ready":
                        return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True, "composer_ready": True}), "")
                    if sub == "read-model":
                        return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True, "model_readable": True, "model_tier": "Neon"}), "")
                    if sub == "resolve-mount":
                        return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True, "folder_mode": "exact"}), "")
                # Simulate gemini-app-run editing the snapshot copy and writing result.md.
                sdir = Path(cmd[cmd.index("--dir") + 1])
                (sdir / "a.txt").write_text("line1\nline2\n", encoding="utf-8")
                hd = sdir / ".gemini-task" / "20261231_070100"
                hd.mkdir(parents=True)
                (hd / "result.md").write_text("edited\nDONE\n", encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, "ok", "")

            res = gab.run_gemini_app_task(
                proj, "add line2", task_id="edit-01", allow_edit=True, platform_name="darwin", env={},
                home_dir=base / "h", app_path=base / "Gemini.app", helper_bin=h_bin,
                mounts_root=base / "m", manifests_root=base / "o", state_dir=base / "s",
                is_running_fn=lambda: True, runner=_runner,
            )
            self.assertTrue(res["ok"], res)
            self.assertIn("+line2", res["unified_diff"])
            self.assertEqual((proj / "a.txt").read_text(encoding="utf-8"), "line1\n")
            self.assertFalse(res["auto_retried"])

    def test_pr2_watchdog_aborts_sleeping_child_on_app_exit(self) -> None:
        calls = {"n": 0}

        def _flip_running() -> bool:
            calls["n"] += 1
            return calls["n"] < 2

        rc, _out, _err, closed = gab._run_supervised_upstream(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            env=dict(os.environ),
            timeout_sec=15.0,
            is_running_fn=_flip_running,
            poll_sec=0.1,
        )
        self.assertTrue(closed)
        self.assertEqual(rc, 130)

    def test_pr2_handoff_dir_regex_and_malformed_depth_and_pool_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            proj = base / "repo"
            _init_git_repo(proj)
            (proj / "a.txt").write_text("clean\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(proj), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(proj), "commit", "-m", "init"], check=True, capture_output=True)
            snap = gab.build_sanitized_snapshot(
                proj, "ro-regex", mounts_root=base / "m", manifests_root=base / "o", env={}, home_dir=base / "h",
            )
            bad_dir = Path(snap["snapshot_dir"]) / ".gemini-task" / "not-a-valid-ts"
            bad_dir.mkdir(parents=True)
            (bad_dir / "result.md").write_text("spoof\n", encoding="utf-8")
            chk = gab.verify_snapshot_readonly(
                Path(snap["snapshot_dir"]), Path(snap["manifest_path"]), allowed_handoff_dirs=(".gemini-task",),
            )
            self.assertEqual(chk["status"], "readonly_violation")

            with self.assertRaises(gab.GeminiAppPolicyError) as ctx:
                gab._upstream_env(
                    helper_bin=base / "h", state_dir=base / "s", mounts_root=base / "m",
                    base_env={"AGY_BRIDGE_DEPTH": "abc"},
                )
            self.assertEqual(ctx.exception.code, "recursion_blocked")

            pool_err = gab.run_pool_command(
                "prepare-pool",
                mounts_root=base / "m",
                helper_bin=base / "missing-helper",
                state_dir=base / "s",
                vendor_dir=base / "bad-vendor",
                platform_name="darwin",
            )
            self.assertFalse(pool_err["ok"])
            self.assertEqual(pool_err["code"], "vendor_checksum_mismatch")

            # Verify codesign fallback path in build_ax_helper.
            h_bin = base / "bin" / "gemini-ax-helper"
            cs_calls = {"n": 0}

            def _cs_runner(cmd, **_kw):
                exe = Path(cmd[0]).name
                if exe == "swiftc":
                    Path(cmd[cmd.index("-o") + 1]).write_text("#!/bin/sh\n", encoding="utf-8")
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if exe == "lipo":
                    return subprocess.CompletedProcess(cmd, 0, "arm64\n", "")
                if exe == "codesign":
                    cs_calls["n"] += 1
                    return subprocess.CompletedProcess(cmd, 1 if cs_calls["n"] == 1 else 0, "", "")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            built = gab.build_ax_helper(helper_bin=h_bin, platform_name="darwin", runner=_cs_runner)
            self.assertTrue(built["ok"])
            self.assertEqual(cs_calls["n"], 3)

    def test_pr2_doctor_check_skips_on_non_macos(self) -> None:
        import dx_ops  # noqa: E402

        chk = dx_ops._check_gemini_app_optional(platform_name="linux")
        self.assertEqual(chk["status"], "SKIP")
        self.assertEqual(chk["id"], "gemini_app")

    def test_snapshot_preserves_tracked_dotfiles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            proj = base / "repo"
            _init_git_repo(proj)
            (proj / ".gitignore").write_text("*.log\n", encoding="utf-8")
            wf = proj / ".github" / "workflows"
            wf.mkdir(parents=True)
            (wf / "ci.yml").write_text("name: ci\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(proj), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(proj), "commit", "-m", "dotfiles"], check=True, capture_output=True)

            snap = gab.build_sanitized_snapshot(
                proj,
                "task-dotfiles-01",
                mounts_root=base / "mounts",
                manifests_root=base / "manifests",
                env={},
                home_dir=base / "fakehome",
            )
            sdir = Path(snap["snapshot_dir"])
            self.assertTrue((sdir / ".gitignore").is_file())
            self.assertTrue((sdir / ".github" / "workflows" / "ci.yml").is_file())
            self.assertFalse((sdir / "gitignore").exists())
            self.assertFalse((sdir / "github").exists())

    def test_snapshot_refuses_manifest_overwrite_across_mount_roots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            proj = base / "repo"
            _init_git_repo(proj)
            (proj / "a.txt").write_text("v1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(proj), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(proj), "commit", "-m", "init"], check=True, capture_output=True)

            shared_manifests = base / "manifests"
            first = gab.build_sanitized_snapshot(
                proj,
                "same-id",
                mounts_root=base / "mounts-a",
                manifests_root=shared_manifests,
                env={},
                home_dir=base / "fakehome",
            )
            orig_manifest = Path(first["manifest_path"]).read_text(encoding="utf-8")

            with self.assertRaises(gab.GeminiAppPolicyError) as ctx:
                gab.build_sanitized_snapshot(
                    proj,
                    "same-id",
                    mounts_root=base / "mounts-b",
                    manifests_root=shared_manifests,
                    env={},
                    home_dir=base / "fakehome",
                )
            self.assertEqual(ctx.exception.code, "manifest_exists")
            self.assertEqual(Path(first["manifest_path"]).read_text(encoding="utf-8"), orig_manifest)
            self.assertFalse((base / "mounts-b" / "same-id").exists())

    def test_bridge_main_routes_gemini_app(self) -> None:
        import bridge  # noqa: E402

        args = bridge.build_parser().parse_args(["gemini-app", "check"])
        self.assertEqual(args.subcommand, "gemini-app")
        with mock.patch("sys.stdout") as fake_out:
            rc = bridge.cmd_gemini_app(args)
        self.assertEqual(rc, 0)
        payload = json.loads("".join(call.args[0] for call in fake_out.write.call_args_list))
        self.assertEqual(payload["command"], "gemini-app check")

    def test_snapshot_preview_honors_bridge_root(self) -> None:
        import bridge  # noqa: E402

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            proj = base / "repo"
            _init_git_repo(proj)
            (proj / "a.txt").write_text("ok\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(proj), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(proj), "commit", "-m", "init"], check=True, capture_output=True)

            br = base / "custom-bridge"
            args = bridge.build_parser().parse_args(
                ["--bridge-root", str(br), "gemini-app", "snapshot-preview", "--dir", str(proj), "--task-id", "br-01"]
            )
            with mock.patch("sys.stdout") as fake_out:
                rc = bridge.cmd_gemini_app(args)
            self.assertEqual(rc, 0)
            payload = json.loads("".join(call.args[0] for call in fake_out.write.call_args_list))
            Path(payload["snapshot_dir"]).resolve().relative_to(br.resolve())
            Path(payload["manifest_path"]).resolve().relative_to(br.resolve())

            # Missing --bridge-root value must fail via argparse instead of consuming --json.
            with mock.patch("sys.stderr"), self.assertRaises(SystemExit) as bad_exit:
                gab.cli_main(["snapshot-preview", "--dir", str(proj), "--bridge-root", "--json"])
            self.assertEqual(bad_exit.exception.code, 2)

            # Last override wins across full and abbreviated spellings.
            br2 = base / "custom-bridge-2"
            with mock.patch("sys.stdout") as fake_out2:
                rc2 = gab.cli_main([
                    "snapshot-preview", "--dir", str(proj), "--task-id", "br-02",
                    "--bridge-root", str(br), "--bridge-r", str(br2),
                ])
            self.assertEqual(rc2, 0)
            payload2 = json.loads("".join(call.args[0] for call in fake_out2.write.call_args_list))
            Path(payload2["snapshot_dir"]).resolve().relative_to(br2.resolve())

    def test_default_vendor_dir_checks_user_base_and_dist_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            vendor = base / "share" / "agy-gemini-bridge" / "integrations" / "geminidock"
            vendor.mkdir(parents=True)
            (vendor / "ax_helper.swift").write_text("// stub\n", encoding="utf-8")
            with mock.patch.object(gab, "REPO_ROOT", base / "no_checkout"), \
                 mock.patch("sysconfig.get_path", return_value=str(base / "no_prefix")), \
                 mock.patch("site.USER_BASE", str(base)), \
                 mock.patch("importlib.metadata.distribution", side_effect=FileNotFoundError("no dist")):
                self.assertEqual(gab._default_vendor_dir(), vendor)

    def test_python38_ast_compile_clean(self) -> None:
        src = (REPO_ROOT / "gemini_app_backend.py").read_text(encoding="utf-8")
        compile(src, "gemini_app_backend.py", "exec")


if __name__ == "__main__":
    unittest.main()
