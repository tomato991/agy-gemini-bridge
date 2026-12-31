#!/usr/bin/env python3
"""Unit and negative-control tests for gemini_app_backend (PR-1 foundation)."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import time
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
            self.assertIsNone(res["auto_retried"])
            self.assertEqual(res["retry_status"], "UNKNOWN")
            self.assertEqual(res["upstream_retry_policy"], "upstream_auto_continue")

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

    def test_capabilities_registry_route_mcp_and_open_guards(self) -> None:
        reg = gab.load_capabilities_registry()
        self.assertEqual(reg["counts"]["first_party_tools"], 59)
        self.assertEqual(reg["counts"]["bundled_mcp_connectors"], 9)
        self.assertEqual(reg["counts"]["total_entries"], 120)
        q_mcp = gab.query_capabilities(layer=3)
        self.assertGreaterEqual(q_mcp["matched_count"], 10)
        mcp_info = gab.list_bundled_mcp_connectors()
        self.assertTrue(mcp_info["ok"])
        self.assertEqual(gab.route_gemini_feature("image")["owner"], "gflow-cli")
        self.assertEqual(gab.route_gemini_feature("deep-research")["owner"], "web_relay")
        self.assertEqual(gab.route_gemini_feature("gif")["owner"], "gemini-app")
        self.assertEqual(gab.route_gemini_feature("screen-share")["owner"], "SKIP")
        # Focus opt-in and strict ID validation.
        self.assertEqual(gab.open_gemini_view("videos", allow_focus=False, platform_name="darwin")["code"], "focus_opt_in_required")
        self.assertEqual(gab.open_gemini_view("bad", allow_focus=True, platform_name="darwin")["code"], "invalid_view")
        self.assertEqual(gab.open_gemini_conversation("../../etc", allow_focus=True, platform_name="darwin")["code"], "invalid_conv_id")
        seen_cmds = []
        ok_open = gab.open_gemini_conversation(
            "sidebar.conversation.c_0123456789abcdef",
            allow_focus=True,
            platform_name="darwin",
            runner=lambda cmd, **_kw: (seen_cmds.append(cmd), subprocess.CompletedProcess(cmd, 0, "", ""))[1],
        )
        self.assertTrue(ok_open["ok"])
        self.assertEqual(seen_cmds[0][-1], "googlegemini://conversation/c_0123456789abcdef")

    def test_preset_high_risk_gate_brief_guard_and_snap_toctou(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            proj = base / "repo"
            _init_git_repo(proj)
            (proj / "a.txt").write_text("ok\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(proj), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(proj), "commit", "-m", "init"], check=True, capture_output=True)

            # High-risk preset blocked without --allow-high-risk.
            blk = gab.run_gemini_app_preset("macos-script", proj, "say hi", allow_high_risk=False)
            self.assertEqual(blk["code"], "high_risk_opt_in_required")
            self.assertFalse(blk["auto_retried"])

            # Existing snapshot dir fails closed without leaving orphan manifest.
            m_root = base / "mounts"
            o_root = base / "manifests"
            (m_root / "dup-dir").mkdir(parents=True)
            with self.assertRaises(gab.GeminiAppPolicyError) as ctx:
                gab.build_sanitized_snapshot(proj, "dup-dir", mounts_root=m_root, manifests_root=o_root, env={}, home_dir=base / "h")
            self.assertEqual(ctx.exception.code, "snapshot_exists")
            self.assertFalse((o_root / "dup-dir.json").exists())

            # CLI --brief symlink rejected fail-closed.
            real_b = base / "real_brief.md"
            real_b.write_text("hello\n", encoding="utf-8")
            sym_b = base / "sym_brief.md"
            sym_b.symlink_to(real_b)
            with mock.patch("sys.stdout") as fake_out:
                rc = gab.cli_main(["chat", "--brief", str(sym_b)])
            self.assertEqual(rc, 2)
            payload = json.loads("".join(call.args[0] for call in fake_out.write.call_args_list))
            self.assertEqual(payload["code"], "unsafe_brief_file")

            with mock.patch("sys.stdout") as fake_out2:
                rc2 = gab.cli_main(["run", "--dir", str(proj), "--brief", str(sym_b)])
            self.assertEqual(rc2, 2)
            payload2 = json.loads("".join(call.args[0] for call in fake_out2.write.call_args_list))
            self.assertEqual(payload2["code"], "unsafe_brief_file")

    def test_followup_manifest_fail_closed_and_readonly_mcp_negative_controls(self) -> None:
        import importlib.util

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            proj = base / "repo"
            _init_git_repo(proj)
            (proj / "a.txt").write_text("ok\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(proj), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(proj), "commit", "-m", "init"], check=True, capture_output=True)
            fake_app = base / "Gemini.app" / "Contents"
            fake_app.mkdir(parents=True)
            (fake_app / "Info.plist").write_bytes(
                b'<?xml version="1.0" encoding="UTF-8"?><plist version="1.0"><dict>'
                b'<key>CFBundleShortVersionString</key><string>1.153.4</string></dict></plist>'
            )

            # Followup rejects missing/empty source_dir and mismatched task_id.
            m_root = base / "mounts"
            o_root = base / "manifests"
            (m_root / "fu-01").mkdir(parents=True)
            o_root.mkdir(parents=True)
            mp = o_root / "fu-01.json"
            mp.write_text(json.dumps({"task_id": "fu-01", "source_dir": "", "files": {}}), encoding="utf-8")
            r1 = gab.run_gemini_app_task(
                None, "hi", task_id="fu-01", conv_id="c_1", platform_name="darwin", env={},
                home_dir=base / "h", app_path=base / "Gemini.app", mounts_root=m_root,
                manifests_root=o_root, state_dir=base / "s", helper_bin=base / "hbin",
                is_running_fn=lambda: True,
            )
            self.assertEqual(r1["code"], "missing_source_dir")

            mp.write_text(json.dumps({"task_id": "other", "source_dir": str(proj), "files": {}}), encoding="utf-8")
            r2 = gab.run_gemini_app_task(
                None, "hi", task_id="fu-01", conv_id="c_1", platform_name="darwin", env={},
                home_dir=base / "h", app_path=base / "Gemini.app", mounts_root=m_root,
                manifests_root=o_root, state_dir=base / "s", helper_bin=base / "hbin",
                is_running_fn=lambda: True,
            )
            self.assertEqual(r2["code"], "unsafe_manifest")

            # Load gemini_readonly_mcp.py and exercise protocol + security negative controls.
            mcp_path = REPO_ROOT / "integrations" / "gemini_app_ext" / "gemini_readonly_mcp.py"
            spec = importlib.util.spec_from_file_location("gemini_readonly_mcp", str(mcp_path))
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)

            rec_dir = base / "receipts"
            rec_dir.mkdir(mode=0o700)
            srv = mod.ReadOnlyMCPServer(
                registry_path=REPO_ROOT / "integrations" / "gemini_app_ext" / "capabilities.json",
                receipts_dir=rec_dir,
            )
            # Uninitialized call rejected.
            uninit = srv.handle_line(b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}')
            self.assertEqual(uninit["error"]["code"], -32002)
            # Duplicate key, NaN, and batch rejected.
            self.assertEqual(srv.handle_line(b'{"jsonrpc":"2.0","id":1,"id":2,"method":"initialize"}')["error"]["code"], -32700)
            self.assertEqual(srv.handle_line(b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"x":NaN}}')["error"]["code"], -32700)
            self.assertEqual(srv.handle_line(b'[]')["error"]["code"], -32600)
            # Initialize + initialized + tools/list (exactly 3).
            self.assertIn("protocolVersion", srv.handle_line(b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}')["result"])
            self.assertIsNone(srv.handle_line(b'{"jsonrpc":"2.0","method":"notifications/initialized"}'))
            tools = srv.handle_line(b'{"jsonrpc":"2.0","id":2,"method":"tools/list"}')["result"]["tools"]
            self.assertEqual([t["name"] for t in tools], ["ping", "get_capabilities", "read_public_receipt"])
            # ping & get_capabilities cap <= 50.
            caps_resp = srv.handle_line(b'{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"get_capabilities","arguments":{}}}')
            caps_obj = json.loads(caps_resp["result"]["content"][0]["text"])
            self.assertLessEqual(caps_obj["count"], 50)
            # read_public_receipt valid 0600 + filters sensitive fields.
            good = rec_dir / "rec-01.json"
            good.write_text(json.dumps({"status": "ok", "count": 3, "secret_path": "/etc/passwd", "url": "https://x.invalid"}), encoding="utf-8")
            os.chmod(str(good), 0o600)
            r_ok = srv.handle_line(b'{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"read_public_receipt","arguments":{"receipt_id":"rec-01"}}}')
            parsed_ok = json.loads(r_ok["result"]["content"][0]["text"])
            self.assertTrue(parsed_ok["ok"])
            self.assertNotIn("secret_path", parsed_ok["receipt"])
            self.assertNotIn("url", parsed_ok["receipt"])
            # Bad mode (0644), traversal, symlink rejected.
            bad_mode = rec_dir / "rec-mode.json"
            bad_mode.write_text('{"status":"ok"}', encoding="utf-8")
            os.chmod(str(bad_mode), 0o644)
            r_mode = srv.handle_line(b'{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"read_public_receipt","arguments":{"receipt_id":"rec-mode"}}}')
            self.assertTrue(r_mode["result"]["isError"])
            r_trav = srv.handle_line(b'{"jsonrpc":"2.0","id":6,"method":"tools/call","params":{"name":"read_public_receipt","arguments":{"receipt_id":"../etc/passwd"}}}')
            self.assertEqual(r_trav["error"]["code"], -32602)
            sym = rec_dir / "rec-sym.json"
            sym.symlink_to(good)
            r_sym = srv.handle_line(b'{"jsonrpc":"2.0","id":7,"method":"tools/call","params":{"name":"read_public_receipt","arguments":{"receipt_id":"rec-sym"}}}')
            self.assertTrue(r_sym["result"]["isError"])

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

    def test_default_ext_vendor_dir_checks_dist_files_and_user_base(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            vendor = base / "share" / "agy-gemini-bridge" / "integrations" / "gemini_app_ext"
            vendor.mkdir(parents=True)
            swift_fp = vendor / "gemini_app_controls.swift"
            swift_fp.write_text("// stub\n", encoding="utf-8")

            class _FakeRec:
                parts = ("share", "agy-gemini-bridge", "integrations", "gemini_app_ext", "gemini_app_controls.swift")

            class _FakeDist:
                files = [_FakeRec()]

                def locate_file(self, _rec):
                    return swift_fp

            with mock.patch.object(gab, "REPO_ROOT", base / "no_checkout"), \
                 mock.patch("importlib.metadata.distribution", return_value=_FakeDist()):
                self.assertEqual(gab._default_ext_vendor_dir(), vendor)

            with mock.patch.object(gab, "REPO_ROOT", base / "no_checkout"), \
                 mock.patch("sysconfig.get_path", return_value=str(base / "no_prefix")), \
                 mock.patch("site.USER_BASE", str(base)), \
                 mock.patch("importlib.metadata.distribution", side_effect=FileNotFoundError("no dist")):
                self.assertEqual(gab._default_ext_vendor_dir(), vendor)

    def test_safe_read_handoff_file_rejects_symlink_hardlink_and_oversize_in_edit_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            target = base / "secret.txt"
            target.write_text("SECRET\n", encoding="utf-8")
            sym = base / "result_sym.md"
            os.symlink(str(target), str(sym))
            txt, err = gab._safe_read_handoff_file(sym)
            self.assertIsNone(txt)
            self.assertEqual(err["reason"], "symlink_handoff_file")

            hl = base / "result_hl.md"
            os.link(str(target), str(hl))
            txt, err = gab._safe_read_handoff_file(hl)
            self.assertIsNone(txt)
            self.assertEqual(err["reason"], "hardlink_handoff_file")

            big = base / "result_big.md"
            big.write_bytes(b"a" * 32)
            txt, err = gab._safe_read_handoff_file(big, max_bytes=16)
            self.assertIsNone(txt)
            self.assertEqual(err["reason"], "oversize_handoff_file")

            ok_file = base / "result_ok.md"
            ok_file.write_text("ok\nDONE\n", encoding="utf-8")
            txt, err = gab._safe_read_handoff_file(ok_file, max_bytes=16)
            self.assertIsNone(err)
            self.assertEqual(txt, "ok\nDONE\n")

            # Verify run_gemini_app_task rejects symlink and oversize result.md in allow_edit mode.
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

            def _make_edit_runner(mode: str):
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
                    sdir = Path(cmd[cmd.index("--dir") + 1])
                    hd = sdir / ".gemini-task" / "20261231-070100-0123456789abcdef0123456789abcdef"
                    hd.mkdir(parents=True)
                    if mode == "symlink":
                        os.symlink(str(target), str(hd / "result.md"))
                    else:
                        (hd / "result.md").write_bytes(b"x" * (gab.MAX_HANDOFF_BYTES + 1))
                    return subprocess.CompletedProcess(cmd, 0, "ok", "")
                return _runner

            sym_res = gab.run_gemini_app_task(
                proj, "edit", task_id="sym-edit-01", allow_edit=True, platform_name="darwin", env={},
                home_dir=base / "h", app_path=base / "Gemini.app", helper_bin=h_bin,
                mounts_root=base / "m", manifests_root=base / "o", state_dir=base / "s",
                is_running_fn=lambda: True, runner=_make_edit_runner("symlink"),
            )
            self.assertFalse(sym_res["ok"])
            self.assertEqual(sym_res["status"], "readonly_violation")
            self.assertEqual(sym_res["code"], "unsafe_handoff_file")
            self.assertIn("foreground_before", sym_res)
            self.assertIn("foreground_after", sym_res)
            self.assertFalse(sym_res["auto_retried"])

            big_res = gab.run_gemini_app_task(
                proj, "edit", task_id="big-edit-01", allow_edit=True, platform_name="darwin", env={},
                home_dir=base / "h", app_path=base / "Gemini.app", helper_bin=h_bin,
                mounts_root=base / "m", manifests_root=base / "o", state_dir=base / "s",
                is_running_fn=lambda: True, runner=_make_edit_runner("oversize"),
            )
            self.assertFalse(big_res["ok"])
            self.assertEqual(big_res["status"], "readonly_violation")
            self.assertEqual(big_res["code"], "unsafe_handoff_file")
            self.assertFalse(big_res["auto_retried"])

    def test_health_reads_real_slots_free_from_conv_pool(self) -> None:
        import time

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            state_dir = base / "state"
            state_dir.mkdir()
            mounts_a = base / "mounts_a"
            mounts_b = base / "mounts_b"
            mounts_a.mkdir()
            mounts_b.mkdir()
            fake_app = base / "Gemini.app" / "Contents"
            fake_app.mkdir(parents=True)
            (fake_app / "Info.plist").write_bytes(
                b'<?xml version="1.0" encoding="UTF-8"?><plist version="1.0"><dict>'
                b'<key>CFBundleShortVersionString</key><string>1.153.4</string></dict></plist>'
            )

            # Missing conv_pool.json -> 0
            st0 = gab.get_gemini_app_health(
                platform_name="darwin", app_path=base / "Gemini.app",
                mounts_root=mounts_a, state_dir=state_dir,
            )
            self.assertEqual(st0["slots_free"], 0)

            # Corrupt conv_pool.json -> 0
            pool_file = state_dir / "conv_pool.json"
            pool_file.write_text("{not-json", encoding="utf-8")
            st_bad = gab.get_gemini_app_health(
                platform_name="darwin", app_path=base / "Gemini.app",
                mounts_root=mounts_a, state_dir=state_dir,
            )
            self.assertEqual(st_bad["slots_free"], 0)

            # Valid pool: only c_free matches idle + unreserved + mounts_a.
            pool_file.write_text(json.dumps({
                "conversations": {
                    "c_free": {"status": "idle", "mount_dir": str(mounts_a), "reserved_until": 0},
                    "c_busy": {"status": "busy", "mount_dir": str(mounts_a), "reserved_until": 0},
                    "c_other": {"status": "idle", "mount_dir": str(mounts_b), "reserved_until": 0},
                    "c_reserved": {"status": "idle", "mount_dir": str(mounts_a), "reserved_until": time.time() + 300},
                }
            }), encoding="utf-8")
            st1 = gab.get_gemini_app_health(
                platform_name="darwin", app_path=base / "Gemini.app",
                mounts_root=mounts_a, state_dir=state_dir,
            )
            self.assertEqual(st1["slots_free"], 1)

    def test_prepare_pool_retries_axmenu_once_and_no_retry_post_submit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            h_bin = base / "bin" / "gemini-ax-helper"
            h_bin.parent.mkdir(parents=True)
            h_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            os.chmod(str(h_bin), 0o700)
            s_dir = base / "state"
            m_root = base / "mounts"

            calls = {"n": 0}

            def _flaky_axmenu(cmd, **_kw):
                calls["n"] += 1
                if calls["n"] == 1:
                    return subprocess.CompletedProcess(cmd, 1, "", "AXMenu error opening folder menu")
                return subprocess.CompletedProcess(cmd, 0, "ok", "")

            with mock.patch("time.sleep") as mock_sleep:
                res = gab.run_pool_command(
                    "prepare-pool", mounts_root=m_root, helper_bin=h_bin, state_dir=s_dir,
                    platform_name="darwin", runner=_flaky_axmenu,
                )
            self.assertTrue(res["ok"], res)
            self.assertEqual(calls["n"], 2)
            self.assertEqual(res["attempts"], 2)
            mock_sleep.assert_called_once_with(0.4)
            self.assertTrue((s_dir / "ax_ui.lock").exists())

            # Persistent folder menu error stops after exactly 1 retry (2 total calls).
            calls_persist = {"n": 0}

            def _persist_menu(cmd, **_kw):
                calls_persist["n"] += 1
                return subprocess.CompletedProcess(cmd, 1, "folder menu timeout", "")

            with mock.patch("time.sleep") as mock_sleep2:
                res2 = gab.run_pool_command(
                    "prepare-pool", mounts_root=m_root, helper_bin=h_bin, state_dir=s_dir,
                    platform_name="darwin", runner=_persist_menu,
                )
            self.assertFalse(res2["ok"])
            self.assertEqual(calls_persist["n"], 2)
            self.assertEqual([c for c in mock_sleep2.call_args_list if c == mock.call(0.4)], [mock.call(0.4)])

            # Post-submit run_gemini_app_task must NEVER retry even on AXMenu/maybe_sent text.
            fake_app = base / "Gemini.app" / "Contents"
            fake_app.mkdir(parents=True)
            (fake_app / "Info.plist").write_bytes(
                b'<?xml version="1.0" encoding="UTF-8"?><plist version="1.0"><dict>'
                b'<key>CFBundleShortVersionString</key><string>1.153.4</string></dict></plist>'
            )
            proj = base / "repo"
            _init_git_repo(proj)
            (proj / "a.txt").write_text("clean\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(proj), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(proj), "commit", "-m", "init"], check=True, capture_output=True)
            submit_calls = {"n": 0}

            def _post_submit_fail(cmd, **_kw):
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
                submit_calls["n"] += 1
                return subprocess.CompletedProcess(cmd, 1, "", "AXMenu maybe_sent after submit")

            run_res = gab.run_gemini_app_task(
                proj, "hi", task_id="no-retry-01", platform_name="darwin", env={}, home_dir=base / "h",
                app_path=base / "Gemini.app", helper_bin=h_bin, mounts_root=m_root,
                manifests_root=base / "o", state_dir=s_dir, is_running_fn=lambda: True, runner=_post_submit_fail,
            )
            self.assertFalse(run_res["ok"])
            self.assertEqual(run_res["status"], "maybe_sent")
            self.assertEqual(submit_calls["n"], 1)
            self.assertFalse(run_res["auto_retried"])

    def test_run_gemini_app_chat_redaction_airgap_and_zero_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            h_bin = base / "bin" / "gemini-app-controls"
            h_bin.parent.mkdir(parents=True)
            h_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            os.chmod(str(h_bin), 0o700)
            s_dir = base / "state"
            fake_gh = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"

            # Airgap in explicit project_dir blocks before calling helper.
            ag_proj = base / "ag_proj"
            ag_proj.mkdir()
            (ag_proj / ".agy-bridge-policy.toml").write_text("airgap = true\n", encoding="utf-8")
            called = {"n": 0}

            def _should_not_run(cmd, **_kw):
                called["n"] += 1
                return subprocess.CompletedProcess(cmd, 0, "{}", "")

            blocked_dir = gab.run_gemini_app_chat(
                "hello", project_dir=ag_proj, helper_bin=h_bin, state_dir=s_dir,
                platform_name="darwin", env={}, runner=_should_not_run,
            )
            self.assertFalse(blocked_dir["ok"])
            self.assertEqual(blocked_dir["code"], "airgap_blocked")
            self.assertEqual(called["n"], 0)
            self.assertFalse(blocked_dir["auto_retried"])

            # Airgap in cwd policy blocks even when project_dir is omitted.
            old_cwd = os.getcwd()
            try:
                os.chdir(str(ag_proj))
                blocked_cwd = gab.run_gemini_app_chat(
                    "hello", helper_bin=h_bin, state_dir=s_dir,
                    platform_name="darwin", env={}, runner=_should_not_run,
                )
            finally:
                os.chdir(old_cwd)
            self.assertEqual(blocked_cwd["code"], "airgap_blocked")
            self.assertEqual(called["n"], 0)

            # Successful ask-mode temp-chat redacts secret, uses 0600 temp file, deletes it after.
            seen = {"content": "", "mode": 0, "pf": None, "calls": 0}

            def _ok_chat(cmd, **_kw):
                seen["calls"] += 1
                pf = Path(cmd[cmd.index("--prompt-file") + 1])
                seen["pf"] = pf
                seen["content"] = pf.read_text(encoding="utf-8")
                seen["mode"] = pf.stat().st_mode & 0o777
                self.assertIn("--temp-chat", cmd)
                return subprocess.CompletedProcess(cmd, 0, json.dumps({
                    "ok": True,
                    "status": "ok",
                    "requested_mode": "ask",
                    "observed_mode": "ask",
                    "model_label": "Gemini 3 Pro",
                    "temp_chat": True,
                    "text": "EXT_CHAT_OK",
                    "frontmost_before": {"name": "Terminal", "pid": 111},
                    "frontmost_after": {"name": "Terminal", "pid": 111},
                }), "")

            ok_res = gab.run_gemini_app_chat(
                f"check token {fake_gh}", temp_chat=True, timeout_sec=45.0,
                helper_bin=h_bin, state_dir=s_dir, platform_name="darwin", env={}, runner=_ok_chat,
            )
            self.assertTrue(ok_res["ok"], ok_res)
            self.assertEqual(ok_res["status"], "ok")
            self.assertEqual(ok_res["requested_mode"], "ask")
            self.assertEqual(ok_res["observed_mode"], "ask")
            self.assertEqual(ok_res["observed_model_label"], "Gemini 3 Pro")
            self.assertTrue(ok_res["temp_chat"])
            self.assertGreaterEqual(ok_res["redaction_count"], 1)
            self.assertEqual(ok_res["text"], "EXT_CHAT_OK")
            self.assertEqual(ok_res["foreground_before"], {"name": "Terminal", "pid": 111})
            self.assertEqual(ok_res["foreground_after"], {"name": "Terminal", "pid": 111})
            self.assertFalse(ok_res["auto_retried"])
            self.assertNotIn(fake_gh, seen["content"])
            self.assertEqual(seen["mode"], 0o600)
            self.assertFalse(seen["pf"].exists())

            # maybe_sent, output_unverified, and TimeoutExpired do zero auto-retry.
            for expected_status in ("maybe_sent", "output_unverified"):
                c = {"n": 0}

                def _status_runner(cmd, _st=expected_status, _c=c, **_kw):
                    _c["n"] += 1
                    return subprocess.CompletedProcess(cmd, 1, json.dumps({
                        "ok": False, "status": _st, "observed_mode": "ask", "text": "",
                    }), "")

                r = gab.run_gemini_app_chat(
                    "ping", helper_bin=h_bin, state_dir=s_dir,
                    platform_name="darwin", env={}, runner=_status_runner,
                )
                self.assertFalse(r["ok"])
                self.assertEqual(r["status"], expected_status)
                self.assertEqual(c["n"], 1)
                self.assertFalse(r["auto_retried"])

            tc = {"n": 0}

            def _timeout_runner(cmd, **_kw):
                tc["n"] += 1
                raise subprocess.TimeoutExpired(cmd, timeout=1.0)

            tr = gab.run_gemini_app_chat(
                "ping", timeout_sec=5.0, helper_bin=h_bin, state_dir=s_dir,
                platform_name="darwin", env={}, runner=_timeout_runner,
            )
            self.assertFalse(tr["ok"])
            self.assertEqual(tr["status"], "maybe_sent")
            self.assertEqual(tc["n"], 1)
            self.assertFalse(tr["auto_retried"])

    def test_build_ext_helper_atomic_and_codesign_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            vdir = base / "ext"
            vdir.mkdir()
            (vdir / "gemini_app_controls.swift").write_text("print(\"ok\")\n", encoding="utf-8")
            target = base / "bin" / "gemini-app-controls"
            cs_calls = {"n": 0}

            def _runner(cmd, **_kw):
                exe = Path(cmd[0]).name
                if exe == "swiftc":
                    self.assertIn("-warnings-as-errors", cmd)
                    Path(cmd[cmd.index("-o") + 1]).write_text("#!/bin/sh\n", encoding="utf-8")
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if exe == "lipo":
                    return subprocess.CompletedProcess(cmd, 0, "arm64\n", "")
                if exe == "codesign":
                    cs_calls["n"] += 1
                    return subprocess.CompletedProcess(cmd, 1 if cs_calls["n"] == 1 else 0, "", "")
                return subprocess.CompletedProcess(cmd, 1, "", "unexpected")

            built = gab.build_ext_helper(
                ext_vendor_dir=vdir, helper_bin=target, platform_name="darwin", runner=_runner,
            )
            self.assertTrue(built["ok"])
            self.assertEqual(built["archs"], "arm64")
            self.assertEqual(cs_calls["n"], 3)
            self.assertEqual(target.stat().st_mode & 0o777, 0o700)

            with self.assertRaises(gab.GeminiAppPolicyError) as ctx:
                gab.build_ext_helper(
                    ext_vendor_dir=vdir, helper_bin=target, platform_name="linux", runner=_runner,
                )
            self.assertEqual(ctx.exception.code, "unsupported_platform")

    def test_ext_cli_routing_mode_conversations_models_probe_view_chat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            stub = base / "gemini-app-controls"
            stub.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "args = sys.argv[1:]\n"
                "sub = args[0] if args else ''\n"
                "if sub == 'mode-status':\n"
                "    print(json.dumps({'ok': True, 'observed_mode': 'ask', 'model_label': 'Pro'}))\n"
                "elif sub == 'sidebar-list':\n"
                "    print(json.dumps({'ok': True, 'nav_items': [], 'notebooks': [], 'conversations': [{'id': 'c_1', 'desc': 't', 'pinned': False, 'ready': True}]}))\n"
                "elif sub == 'model-read':\n"
                "    print(json.dumps({'ok': True, 'model_label': 'Pro'}))\n"
                "elif sub == 'model-next':\n"
                "    print(json.dumps({'ok': True, 'before_label': 'Pro', 'after_label': 'Flash', 'changed': True}))\n"
                "elif sub == 'view-probe':\n"
                "    print(json.dumps({'ok': True, 'view': args[args.index('--view') + 1], 'restore': '--restore' in args, 'controls': []}))\n"
                "elif sub == 'chat-send':\n"
                "    print(json.dumps({'ok': True, 'status': 'ok', 'observed_mode': 'ask', 'model_label': 'Flash', 'temp_chat': '--temp-chat' in args, 'text': 'HI'}))\n"
                "else:\n"
                "    sys.exit(2)\n",
                encoding="utf-8",
            )
            os.chmod(str(stub), 0o700)
            s_dir = base / "state"

            def _call(argv):
                with mock.patch.object(sys, "platform", "darwin"), mock.patch("sys.stdout") as out:
                    rc = gab.cli_main(argv)
                return rc, json.loads("".join(call.args[0] for call in out.write.call_args_list))

            rc1, p1 = _call(["mode-status", "--ext-helper-bin", str(stub)])
            self.assertEqual(rc1, 0)
            self.assertEqual(p1["observed_mode"], "ask")

            rc2, p2 = _call(["conversations", "--ext-helper-bin", str(stub)])
            self.assertEqual(rc2, 0)
            self.assertEqual(len(p2["conversations"]), 1)

            rc3, p3 = _call(["models", "--ext-helper-bin", str(stub), "--state-dir", str(s_dir)])
            self.assertEqual(rc3, 0)
            self.assertEqual(p3["model_label"], "Pro")

            rc4, p4 = _call(["models", "--next", "--ext-helper-bin", str(stub), "--state-dir", str(s_dir)])
            self.assertEqual(rc4, 0)
            self.assertTrue(p4["changed"])

            rc5, p5 = _call(["probe-view", "--view", "images", "--restore", "--ext-helper-bin", str(stub), "--state-dir", str(s_dir)])
            self.assertEqual(rc5, 0)
            self.assertEqual(p5["view"], "images")
            self.assertTrue(p5["restore"])

            rc6, p6 = _call(["chat", "--prompt", "hello", "--temp-chat", "--ext-helper-bin", str(stub), "--state-dir", str(s_dir)])
            self.assertEqual(rc6, 0)
            self.assertEqual(p6["text"], "HI")
            self.assertTrue(p6["temp_chat"])
            self.assertFalse(p6["auto_retried"])

            # Invalid view must be rejected by argparse.
            with mock.patch("sys.stderr"), self.assertRaises(SystemExit) as bad_view:
                gab.cli_main(["probe-view", "--view", "invalid-view"])
            self.assertEqual(bad_view.exception.code, 2)

    def test_followup_revalidates_airgap_and_company_remote(self) -> None:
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
            (proj / "a.txt").write_text("clean\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(proj), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(proj), "commit", "-m", "init"], check=True, capture_output=True)

            m_root = base / "m"
            o_root = base / "o"
            s_dir = base / "s"
            gab.build_sanitized_snapshot(
                proj, "fu-01", mounts_root=m_root, manifests_root=o_root, env={}, home_dir=base / "h",
            )

            called = {"n": 0}

            def _never_run(cmd, **_kw):
                called["n"] += 1
                return subprocess.CompletedProcess(cmd, 0, "ok", "")

            # Post-snapshot company remote must block followup.
            rem_res = gab.run_gemini_app_task(
                proj, "follow up", task_id="fu-01", conv_id="c_123",
                platform_name="darwin", env={}, home_dir=base / "h", app_path=base / "Gemini.app",
                helper_bin=h_bin, mounts_root=m_root, manifests_root=o_root, state_dir=s_dir,
                remotes_override=["origin\thttps://gitlab.wd.in/pnc/domagv.x2.git (fetch)"],
                is_running_fn=lambda: True, runner=_never_run,
            )
            self.assertFalse(rem_res["ok"])
            self.assertEqual(rem_res["code"], "company_remote_blocked")
            self.assertEqual(called["n"], 0)
            self.assertFalse(rem_res["auto_retried"])

            # Post-snapshot airgap = true must block followup.
            (proj / ".agy-bridge-policy.toml").write_text("airgap = true\n", encoding="utf-8")
            ag_res = gab.run_gemini_app_task(
                proj, "follow up", task_id="fu-01", conv_id="c_123",
                platform_name="darwin", env={}, home_dir=base / "h", app_path=base / "Gemini.app",
                helper_bin=h_bin, mounts_root=m_root, manifests_root=o_root, state_dir=s_dir,
                is_running_fn=lambda: True, runner=_never_run,
            )
            self.assertFalse(ag_res["ok"])
            self.assertEqual(ag_res["code"], "airgap_blocked")
            self.assertEqual(called["n"], 0)
            self.assertFalse(ag_res["auto_retried"])

    def test_supervised_upstream_uses_monotonic_clock(self) -> None:
        with mock.patch("time.time", return_value=0.0):
            rc, _out, _err, closed = gab._run_supervised_upstream(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                env=dict(os.environ),
                timeout_sec=0.25,
                is_running_fn=lambda: True,
                poll_sec=0.05,
            )
        self.assertFalse(closed)
        self.assertEqual(rc, 124)

    def test_require_single_dispatch_and_retry_telemetry_disclosure(self) -> None:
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
            (proj / "a.txt").write_text("ok\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(proj), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(proj), "commit", "-m", "init"], check=True, capture_output=True)
            m_root = base / "m"
            o_root = base / "o"
            s_dir = base / "s"

            # --require-single-dispatch must fail closed before snapshot or dispatch.
            called = {"n": 0}

            def _never_run(cmd, **_kw):
                called["n"] += 1
                return subprocess.CompletedProcess(cmd, 0, "", "")

            blk = gab.run_gemini_app_task(
                proj, "hi", task_id="sd-01", require_single_dispatch=True,
                platform_name="darwin", env={}, home_dir=base / "h", app_path=base / "Gemini.app",
                helper_bin=h_bin, mounts_root=m_root, manifests_root=o_root, state_dir=s_dir,
                is_running_fn=lambda: True, runner=_never_run,
            )
            self.assertFalse(blk["ok"])
            self.assertEqual(blk["status"], "BLOCKED")
            self.assertEqual(blk["code"], "single_dispatch_unavailable")
            self.assertFalse(blk["auto_retried"])
            self.assertEqual(blk["upstream_retry_policy"], "not_dispatched")
            self.assertEqual(called["n"], 0)
            self.assertFalse((m_root / "sd-01").exists())
            self.assertFalse((o_root / "sd-01.json").exists())

            # CLI flag propagates to BLOCKED receipt.
            buf = io.StringIO()
            with mock.patch("sys.stdout", buf), mock.patch("sys.platform", "darwin"):
                rc_cli = gab.cli_main([
                    "run", "--dir", str(proj), "--prompt", "hi", "--require-single-dispatch",
                    "--mounts-root", str(m_root), "--manifests-root", str(o_root),
                    "--state-dir", str(s_dir), "--helper-bin", str(h_bin),
                ])
            self.assertEqual(rc_cli, 2)
            self.assertEqual(json.loads(buf.getvalue())["code"], "single_dispatch_unavailable")

            def _make_runner(state_payload):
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
                    sdir = Path(cmd[cmd.index("--dir") + 1])
                    hd = sdir / ".gemini-task" / ("20261231-080100-" + ("0" * 32))
                    hd.mkdir(parents=True)
                    (hd / "result.md").write_text("ok\nDONE\n", encoding="utf-8")
                    if state_payload is not None:
                        tdir = s_dir / "tasks"
                        tdir.mkdir(parents=True, exist_ok=True)
                        rec = dict(state_payload)
                        rec["dir"] = str(sdir.resolve())
                        (tdir / "{}.json".format(sdir.name)).write_text(json.dumps(rec), encoding="utf-8")
                    return subprocess.CompletedProcess(cmd, 0, "ok", "")
                return _runner

            # Observed auto-continue retry (continue_count > 0).
            r_retried = gab.run_gemini_app_task(
                proj, "hi", task_id="rt-yes", platform_name="darwin", env={}, home_dir=base / "h",
                app_path=base / "Gemini.app", helper_bin=h_bin, mounts_root=m_root,
                manifests_root=o_root, state_dir=s_dir, is_running_fn=lambda: True,
                runner=_make_runner({"continue_count": 2, "redispatch_count": 0, "quality_followups": 0}),
            )
            self.assertTrue(r_retried["ok"])
            self.assertTrue(r_retried["auto_retried"])
            self.assertEqual(r_retried["retry_status"], "observed")
            self.assertEqual(r_retried["continue_count"], 2)
            self.assertEqual(r_retried["upstream_retry_policy"], "upstream_auto_continue")

            # Observed zero retries.
            r_clean = gab.run_gemini_app_task(
                proj, "hi", task_id="rt-no", platform_name="darwin", env={}, home_dir=base / "h",
                app_path=base / "Gemini.app", helper_bin=h_bin, mounts_root=m_root,
                manifests_root=o_root, state_dir=s_dir, is_running_fn=lambda: True,
                runner=_make_runner({"continue_count": 0, "redispatch_count": 0, "quality_followups": 0}),
            )
            self.assertTrue(r_clean["ok"])
            self.assertFalse(r_clean["auto_retried"])
            self.assertEqual(r_clean["retry_status"], "observed")

            # Missing or bool/invalid field -> UNKNOWN / None (never silently False).
            for idx, payload in enumerate((
                None,
                {"continue_count": 0, "redispatch_count": False, "quality_followups": 0},
                {"continue_count": 0},
            )):
                r_unk = gab.run_gemini_app_task(
                    proj, "hi", task_id="rt-unk-{}".format(idx), platform_name="darwin", env={},
                    home_dir=base / "h", app_path=base / "Gemini.app", helper_bin=h_bin,
                    mounts_root=m_root, manifests_root=o_root, state_dir=s_dir,
                    is_running_fn=lambda: True, runner=_make_runner(payload),
                )
                self.assertIsNone(r_unk["auto_retried"])
                self.assertEqual(r_unk["retry_status"], "UNKNOWN")
                self.assertEqual(r_unk["upstream_retry_policy"], "upstream_auto_continue")

    def test_compute_unified_diff_git_apply_empty_eof_and_fifo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            b_dir = base / "baseline"
            e_dir = base / "edited"
            b_dir.mkdir()
            e_dir.mkdir()

            # 1. Create empty file.
            (e_dir / "new_empty.txt").write_bytes(b"")
            # 2. Delete empty file.
            (b_dir / "del_empty.txt").write_bytes(b"")
            # 3. Create non-empty file without trailing newline.
            (e_dir / "new_noeol.txt").write_bytes(b"hello")
            # 4. Modify file losing/gaining trailing newline.
            (b_dir / "mod_eof.txt").write_bytes(b"line1")
            (e_dir / "mod_eof.txt").write_bytes(b"line1\nline2")
            # 5. FIFO must emit marker and never hang.
            if hasattr(os, "mkfifo"):
                os.mkfifo(str(e_dir / "pipe_node"))

            patch = gab._compute_unified_diff(b_dir, e_dir)
            self.assertIn("new file mode 100644", patch)
            self.assertIn("+++ b/new_empty.txt", patch)
            self.assertIn("deleted file mode 100644", patch)
            self.assertIn("--- a/del_empty.txt", patch)
            self.assertIn("\\ No newline at end of file", patch)
            if hasattr(os, "mkfifo"):
                self.assertIn("Special file created/modified at b/pipe_node", patch)

            # Strip only the non-git special-file marker before git apply --check.
            git_patch_lines = [
                ln for ln in patch.splitlines(keepends=True)
                if not ln.startswith("Special file ")
            ]
            patch_file = base / "changes.patch"
            patch_file.write_text("".join(git_patch_lines), encoding="utf-8")

            # Prepare a real git repo matching baseline state.
            repo = base / "apply_repo"
            _init_git_repo(repo)
            (repo / "del_empty.txt").write_bytes(b"")
            (repo / "mod_eof.txt").write_bytes(b"line1")
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "base"], check=True, capture_output=True)

            chk = subprocess.run(
                ["git", "-C", str(repo), "apply", "--check", str(patch_file)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(chk.returncode, 0, chk.stderr + "\nPATCH:\n" + "".join(git_patch_lines))
            app = subprocess.run(
                ["git", "-C", str(repo), "apply", str(patch_file)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(app.returncode, 0, app.stderr)
            self.assertTrue((repo / "new_empty.txt").is_file())
            self.assertEqual((repo / "new_empty.txt").read_bytes(), b"")
            self.assertFalse((repo / "del_empty.txt").exists())
            self.assertEqual((repo / "new_noeol.txt").read_bytes(), b"hello")
            self.assertEqual((repo / "mod_eof.txt").read_bytes(), b"line1\nline2")

    def test_prereq_failure_leaves_task_id_clean_and_prompt_secret_redacted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_app = base / "Gemini.app" / "Contents"
            fake_app.mkdir(parents=True)
            (fake_app / "Info.plist").write_bytes(
                b'<?xml version="1.0" encoding="UTF-8"?><plist version="1.0"><dict>'
                b'<key>CFBundleShortVersionString</key><string>1.153.4</string></dict></plist>'
            )
            proj = base / "repo"
            _init_git_repo(proj)
            (proj / "a.txt").write_text("clean\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(proj), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(proj), "commit", "-m", "init"], check=True, capture_output=True)
            m_root = base / "m"
            o_root = base / "o"
            s_dir = base / "s"
            h_bin = base / "bin" / "gemini-ax-helper"

            # Missing helper with auto_build_helper=False must leave zero snapshot/manifest/baseline.
            r_no_helper = gab.run_gemini_app_task(
                proj, "hi", task_id="prereq-01", allow_edit=True, auto_build_helper=False,
                platform_name="darwin", env={}, home_dir=base / "h", app_path=base / "Gemini.app",
                helper_bin=h_bin, mounts_root=m_root, manifests_root=o_root, state_dir=s_dir,
                is_running_fn=lambda: True,
            )
            self.assertEqual(r_no_helper["code"], "helper_not_built")
            self.assertEqual(r_no_helper["upstream_retry_policy"], "not_dispatched")
            self.assertFalse((m_root / "prereq-01").exists())
            self.assertFalse((o_root / "prereq-01.json").exists())
            self.assertFalse((s_dir / "baselines" / "prereq-01").exists())

            # Failed AX probe must also leave zero snapshot/manifest/baseline.
            h_bin.parent.mkdir(parents=True)
            h_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            os.chmod(str(h_bin), 0o700)

            def _ax_fail(cmd, **_kw):
                return subprocess.CompletedProcess(cmd, 1, json.dumps({"ok": False, "error": "not trusted"}), "")

            r_no_ax = gab.run_gemini_app_task(
                proj, "hi", task_id="prereq-02", allow_edit=True,
                platform_name="darwin", env={}, home_dir=base / "h", app_path=base / "Gemini.app",
                helper_bin=h_bin, mounts_root=m_root, manifests_root=o_root, state_dir=s_dir,
                is_running_fn=lambda: True, runner=_ax_fail,
            )
            self.assertEqual(r_no_ax["code"], "ax_not_trusted")
            self.assertFalse((m_root / "prereq-02").exists())
            self.assertFalse((o_root / "prereq-02.json").exists())
            self.assertFalse((s_dir / "baselines" / "prereq-02").exists())

            # Secret in --prompt must be redacted in brief.md and counted in brief_redactions.
            secret = "sk-proj-" + "A1B2C3D4E5F6G7H8I9J0K1L2M3N4O5P6"
            captured_brief = {"text": ""}

            def _ok_runner(cmd, **_kw):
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
                brief_p = Path(cmd[cmd.index("--brief") + 1])
                captured_brief["text"] = brief_p.read_text(encoding="utf-8")
                sdir = Path(cmd[cmd.index("--dir") + 1])
                hd = sdir / ".gemini-task" / ("20261231-080200-" + ("0" * 32))
                hd.mkdir(parents=True)
                (hd / "result.md").write_text("ok\nDONE\n", encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, "ok", "")

            r_red = gab.run_gemini_app_task(
                proj, "Check key " + secret, task_id="redact-01",
                platform_name="darwin", env={}, home_dir=base / "h", app_path=base / "Gemini.app",
                helper_bin=h_bin, mounts_root=m_root, manifests_root=o_root, state_dir=s_dir,
                is_running_fn=lambda: True, runner=_ok_runner,
            )
            self.assertTrue(r_red["ok"], r_red)
            self.assertGreaterEqual(r_red["brief_redactions"], 1)
            self.assertNotIn(secret, captured_brief["text"])

    def test_mcp_ping_missing_dir_symlink_registry_and_line_too_large(self) -> None:
        import importlib.util

        mcp_path = REPO_ROOT / "integrations" / "gemini_app_ext" / "gemini_readonly_mcp.py"
        spec = importlib.util.spec_from_file_location("gemini_readonly_mcp_fix", str(mcp_path))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            real_reg = base / "caps.json"
            real_reg.write_text('{"capabilities":[]}', encoding="utf-8")
            sym_reg = base / "sym_caps.json"
            sym_reg.symlink_to(real_reg)
            srv = mod.ReadOnlyMCPServer(
                registry_path=sym_reg,
                receipts_dir=base / "does_not_exist",
            )
            # Standard MCP ping works both pre-init and post-init; notification returns None.
            pre_ping = srv.handle_line(b'{"jsonrpc":"2.0","id":10,"method":"ping"}')
            self.assertEqual(pre_ping, {"jsonrpc": "2.0", "id": 10, "result": {}})
            self.assertIsNone(srv.handle_line(b'{"jsonrpc":"2.0","method":"ping"}'))
            srv.handle_line(b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}')
            srv.handle_line(b'{"jsonrpc":"2.0","method":"notifications/initialized"}')
            post_ping = srv.handle_line(b'{"jsonrpc":"2.0","id":11,"method":"ping"}')
            self.assertEqual(post_ping, {"jsonrpc": "2.0", "id": 11, "result": {}})

            # Missing receipts_dir returns clean error without UnboundLocalError.
            r_miss = srv.handle_line(b'{"jsonrpc":"2.0","id":12,"method":"tools/call","params":{"name":"read_public_receipt","arguments":{"receipt_id":"rec-01"}}}')
            self.assertTrue(r_miss["result"]["isError"])
            self.assertIn("receipt_dir_unavailable", r_miss["result"]["content"][0]["text"])

            # Symlinked capabilities.json must be rejected via O_NOFOLLOW.
            r_sym = srv.handle_line(b'{"jsonrpc":"2.0","id":13,"method":"tools/call","params":{"name":"get_capabilities","arguments":{}}}')
            self.assertEqual(r_sym["error"]["code"], -32000)
            self.assertEqual(r_sym["error"]["message"], "registry_unavailable")

            # Oversized stdin line with newline drains and keeps serving; unterminated flood exits 2.
            oversized = b'{"jsonrpc":"2.0","id":1,"method":"ping","pad":"' + (b"x" * (mod.MAX_LINE_BYTES + 100)) + b'"}\n'
            proc = subprocess.run(
                [sys.executable, "-I", "-B", str(mcp_path)],
                input=oversized + b'{"jsonrpc":"2.0","id":2,"method":"ping"}\n',
                capture_output=True,
                timeout=5.0,
                check=False,
            )
            self.assertEqual(proc.returncode, 0)
            frames = [json.loads(ln) for ln in proc.stdout.decode("utf-8").splitlines()]
            self.assertEqual(len(frames), 2)
            self.assertIsNone(frames[0]["id"])
            self.assertEqual(frames[0]["error"], {"code": -32600, "message": "line_too_large"})
            self.assertEqual(frames[1], {"jsonrpc": "2.0", "id": 2, "result": {}})

            proc_flood = subprocess.run(
                [sys.executable, "-I", "-B", str(mcp_path)],
                input=b"x" * (mod.MAX_DRAIN_BYTES + 4096),
                capture_output=True,
                timeout=5.0,
                check=False,
            )
            self.assertEqual(proc_flood.returncode, 2)
            frame = json.loads(proc_flood.stdout.decode("utf-8").strip())
            self.assertIsNone(frame["id"])
            self.assertEqual(frame["error"], {"code": -32600, "message": "line_too_large"})

            # mcp registration-guide CLI payload check.
            buf = io.StringIO()
            with mock.patch("sys.stdout", buf):
                rc_g = gab.cli_main(["mcp", "registration-guide"])
            self.assertEqual(rc_g, 0)
            guide = json.loads(buf.getvalue())
            self.assertEqual(guide["name"], "agy-public-readonly")
            self.assertFalse(guide["allow_full_file_access"])
            self.assertEqual(guide["approval"], "HUMAN_REQUIRED")

    def test_pool_free_slots_excludes_unfinished_and_bad_outcomes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            mounts = base / "mounts"
            mounts.mkdir()
            s_dir = base / "state"
            t_dir = s_dir / "tasks"
            t_dir.mkdir(parents=True)
            m_real = os.path.realpath(str(mounts))
            pool = {
                "conversations": {
                    "c_ok_done": {"status": "idle", "reserved_until": 0, "mount_dir": m_real, "last_done": True, "last_outcome": "done"},
                    "c_bad_flag": {"status": "idle", "reserved_until": 0, "mount_dir": m_real, "last_done": False, "last_outcome": "done"},
                    "c_int_zero": {"status": "idle", "reserved_until": 0, "mount_dir": m_real, "last_done": 0, "last_outcome": "done"},
                    "c_str_false": {"status": "idle", "reserved_until": 0, "mount_dir": m_real, "last_done": "false", "last_outcome": "done"},
                    "c_timeout": {"status": "idle", "reserved_until": 0, "mount_dir": m_real, "last_done": True, "last_outcome": "timeout"},
                    "c_needs_attn": {"status": "idle", "reserved_until": 0, "mount_dir": m_real, "last_done": None, "last_outcome": "needs_attention"},
                    "c_unfinished_task": {"status": "idle", "reserved_until": 0, "mount_dir": m_real},
                    "c_busy": {"status": "busy", "reserved_until": 0, "mount_dir": m_real, "last_done": True, "last_outcome": "done"},
                    "c_reserved": {"status": "idle", "reserved_until": time.time() + 300, "mount_dir": m_real, "last_done": True, "last_outcome": "done"},
                    "c_other_mount": {"status": "idle", "reserved_until": 0, "mount_dir": str(base / "other"), "last_done": True, "last_outcome": "done"},
                }
            }
            (s_dir / "conv_pool.json").write_text(json.dumps(pool), encoding="utf-8")
            (t_dir / "t1.json").write_text(
                json.dumps({"conv_id": "c_unfinished_task", "started_ts": 100.0, "status": "failed", "app_state": "failed"}),
                encoding="utf-8",
            )
            self.assertEqual(gab._count_free_pool_slots(s_dir, mounts), 1)

    def test_route_gemini_feature_argv_parses_cleanly_and_l1_wrappers(self) -> None:
        features = ("chat", "ask", "temp-chat", "code-review", "code-edit", "task", "conversations", "models", "mcp", "gif", "library")
        for feat in features:
            r = gab.route_gemini_feature(feat)
            self.assertTrue(r["ok"], feat)
            self.assertEqual(r["owner"], "gemini-app", feat)
            argv = r["argv"]
            self.assertEqual(argv[:2], ["agy-bridge", "gemini-app"], feat)
            self.assertEqual(r["command_hint"], " ".join(argv), feat)
            # Parse sub-args cleanly against cli_main parser without executing mutating paths.
            with mock.patch.object(gab, "run_gemini_app_chat", return_value={"ok": True}), \
                 mock.patch.object(gab, "run_gemini_app_preset", return_value={"ok": True}), \
                 mock.patch.object(gab, "list_gemini_app_conversations", return_value={"ok": True}), \
                 mock.patch.object(gab, "get_or_cycle_gemini_app_model", return_value={"ok": True}), \
                 mock.patch.object(gab, "list_bundled_mcp_connectors", return_value={"ok": True}), \
                 mock.patch.object(gab, "open_gemini_view", return_value={"ok": True}), \
                 mock.patch("sys.stdout", io.StringIO()):
                rc = gab.cli_main(argv[2:])
                self.assertEqual(rc, 0, feat)

        # Exercise new L1 Python wrappers via stub helper binary.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            stub = base / "gemini-app-controls"
            stub.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "cmd = sys.argv[1]\n"
                "if cmd == 'sidebar-filter':\n"
                "    print(json.dumps({'ok': True, 'filter_label': sys.argv[2], 'changed': sys.argv[2] != 'status'}))\n"
                "elif cmd == 'model-prev':\n"
                "    print(json.dumps({'ok': True, 'before_label': 'Pro', 'after_label': 'Flash', 'changed': True}))\n"
                "elif cmd == 'sidebar-toggle':\n"
                "    print(json.dumps({'ok': True, 'sidebar_before': True, 'sidebar_after': False, 'changed': True}))\n"
                "else:\n"
                "    print(json.dumps({'ok': False, 'error': cmd}))\n",
                encoding="utf-8",
            )
            os.chmod(str(stub), 0o700)
            s_dir = base / "state"
            with mock.patch("sys.platform", "darwin"):
                for args, check in (
                    (["sidebar-filter", "status", "--ext-helper-bin", str(stub), "--state-dir", str(s_dir)], lambda p: p["filter_label"] == "status"),
                    (["sidebar-filter", "needs-attention", "--ext-helper-bin", str(stub), "--state-dir", str(s_dir)], lambda p: p["changed"]),
                    (["sidebar-filter", "ready", "--ext-helper-bin", str(stub), "--state-dir", str(s_dir)], lambda p: p["filter_label"] == "ready"),
                    (["sidebar-filter", "in-progress", "--ext-helper-bin", str(stub), "--state-dir", str(s_dir)], lambda p: p["filter_label"] == "in-progress"),
                    (["models", "--prev", "--ext-helper-bin", str(stub), "--state-dir", str(s_dir)], lambda p: p["after_label"] == "Flash"),
                    (["sidebar-toggle", "--ext-helper-bin", str(stub), "--state-dir", str(s_dir)], lambda p: p["sidebar_after"] is False),
                ):
                    buf = io.StringIO()
                    with mock.patch("sys.stdout", buf):
                        rc = gab.cli_main(args)
                    self.assertEqual(rc, 0, args)
                    self.assertTrue(check(json.loads(buf.getvalue())), args)

                # Airgap blocks mutating L1 wrapper calls.
                ag_dir = base / "ag_repo"
                ag_dir.mkdir()
                (ag_dir / ".agy-bridge-policy.toml").write_text("airgap = true\n", encoding="utf-8")
                res_ag = gab.filter_gemini_app_sidebar("all", project_dir=ag_dir, helper_bin=stub, state_dir=s_dir, platform_name="darwin")
                self.assertEqual(res_ag["code"], "airgap_blocked")

    def test_capabilities_ssot_all_first_party_tools_mapped_to_presets(self) -> None:
        reg_path = REPO_ROOT / "integrations" / "gemini_app_ext" / "capabilities.json"
        reg = json.loads(reg_path.read_text(encoding="utf-8"))
        fp_entries = [c for c in reg["capabilities"] if c.get("kind") == "first_party_tool"]
        self.assertEqual(len(fp_entries), 59)
        fp_by_name = {c["target"]: c for c in fp_entries}
        preset_tools = set()
        for pname, spec in reg["presets"].items():
            for tool in spec.get("tools") or ():
                self.assertIn(tool, fp_by_name, "preset {} references unknown tool {}".format(pname, tool))
                self.assertNotEqual(fp_by_name[tool].get("status"), "BLOCKED", "preset {} references BLOCKED tool {}".format(pname, tool))
                preset_tools.add(tool)
        unmapped = set(fp_by_name.keys()) - preset_tools
        for tool in unmapped:
            self.assertEqual(fp_by_name[tool].get("status"), "BLOCKED", "unmapped tool {} must be BLOCKED".format(tool))
            self.assertEqual(fp_by_name[tool].get("risk"), "BLOCKED", "unmapped tool {} must be BLOCKED risk".format(tool))


    def _load_mcp_module(self):
        import importlib.util

        mcp_path = REPO_ROOT / "integrations" / "gemini_app_ext" / "gemini_readonly_mcp.py"
        spec = importlib.util.spec_from_file_location("gemini_readonly_mcp_regress", str(mcp_path))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_mcp_receipt_trailing_newline_and_direct_oversize_handle_line(self) -> None:
        mod = self._load_mcp_module()
        with tempfile.TemporaryDirectory() as tmp:
            rec_dir = Path(tmp)
            good = rec_dir / "abc.json"
            good.write_text('{"status":"ok","count":2}', encoding="utf-8")
            os.chmod(str(good), 0o600)
            srv = mod.ReadOnlyMCPServer(receipts_dir=rec_dir)
            srv.handle_line(b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}')
            srv.handle_line(b'{"jsonrpc":"2.0","method":"notifications/initialized"}')

            ok_resp = srv.handle_line(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": "read_public_receipt", "arguments": {"receipt_id": "abc"}},
                    }
                ).encode("utf-8")
            )
            self.assertNotIn("error", ok_resp)

            for bad_rid in ("abc\n", "abc\r\n", "abc\nxyz"):
                raw = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "read_public_receipt", "arguments": {"receipt_id": bad_rid}},
                    }
                ).encode("utf-8")
                resp = srv.handle_line(raw)
                self.assertEqual(resp["error"]["code"], -32602, bad_rid)
                self.assertEqual(resp["error"]["message"], "invalid_receipt_id")
                with self.assertRaises(ValueError):
                    mod._safe_open_receipt_bytes(bad_rid, rec_dir)

            oversize = b'{"jsonrpc":"2.0","id":9,"method":"ping","pad":"' + (b"a" * mod.MAX_LINE_BYTES) + b'"}\n'
            self.assertGreater(len(oversize), mod.MAX_LINE_BYTES)
            direct = srv.handle_line(oversize)
            self.assertIsInstance(direct, dict)
            self.assertEqual(direct["jsonrpc"], "2.0")
            self.assertIsNone(direct["id"])
            self.assertEqual(direct["error"], {"code": -32600, "message": "line_too_large"})

    def test_mcp_registration_guide_missing_and_symlink_fail_closed(self) -> None:
        def run_guide(case: str, mode: str):
            root = Path(tmp) / case
            ext_dir = root / "integrations" / "gemini_app_ext"
            ext_dir.mkdir(parents=True)
            script_copy = root / "gemini_app_backend.py"
            script_copy.write_bytes((REPO_ROOT / "gemini_app_backend.py").read_bytes())
            srv_link = ext_dir / "gemini_readonly_mcp.py"
            if mode == "regular" or mode == "cap_0664" or mode == "cap_missing":
                srv_link.write_text("# server\n", encoding="utf-8")
                os.chmod(str(srv_link), 0o644)
            elif mode == "symlink":
                target = ext_dir / "real_server.py"
                target.write_text("# target\n", encoding="utf-8")
                srv_link.symlink_to(target)
            if mode == "cap_0664":
                cap_path = ext_dir / "capabilities.json"
                cap_path.write_text('{"capabilities": []}\n', encoding="utf-8")
                os.chmod(str(cap_path), 0o664)
            elif mode != "cap_missing":
                cap_path = ext_dir / "capabilities.json"
                cap_path.write_text('{"capabilities": []}\n', encoding="utf-8")
                os.chmod(str(cap_path), 0o644)
            proc = subprocess.run(
                [sys.executable, str(script_copy), "mcp", "registration-guide"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            return proc.returncode, json.loads(proc.stdout)

        with tempfile.TemporaryDirectory() as tmp:
            rc_missing, p_missing = run_guide("missing", "missing")
            self.assertEqual(rc_missing, 2)
            self.assertFalse(p_missing["ok"])
            self.assertEqual(p_missing["status"], "BLOCKED")
            self.assertEqual(p_missing["code"], "mcp_server_missing")
            self.assertNotIn("arguments", p_missing)

            rc_sym, p_sym = run_guide("symlink", "symlink")
            self.assertEqual(rc_sym, 2)
            self.assertFalse(p_sym["ok"])
            self.assertEqual(p_sym["code"], "mcp_server_missing")

            rc_ok, p_ok = run_guide("regular", "regular")
            self.assertEqual(rc_ok, 0)
            self.assertTrue(p_ok["ok"])
            self.assertTrue(p_ok["arguments"][-1].endswith("gemini_readonly_mcp.py"))

            rc_664, p_664 = run_guide("cap_0664", "cap_0664")
            self.assertEqual(rc_664, 2)
            self.assertFalse(p_664["ok"])
            self.assertEqual(p_664["status"], "BLOCKED")
            self.assertEqual(p_664["code"], "registry_mode_rejected")
            self.assertIn("chmod go-w", p_664["error"])
            self.assertNotIn("arguments", p_664)

            rc_missing_reg, p_missing_reg = run_guide("cap_missing", "cap_missing")
            self.assertEqual(rc_missing_reg, 2)
            self.assertEqual(p_missing_reg["status"], "BLOCKED")
            self.assertEqual(p_missing_reg["code"], "registry_mode_rejected")

    def test_pool_slots_fail_closed_on_corrupt_and_concurrent_writes(self) -> None:
        import threading

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            mounts = base / "mounts"
            mounts.mkdir()
            s_dir = base / "state"
            (s_dir / "tasks").mkdir(parents=True)
            m_real = os.path.realpath(str(mounts))
            payload = json.dumps(
                {
                    "conversations": {
                        "c_free": {
                            "status": "idle",
                            "reserved_until": 0,
                            "mount_dir": m_real,
                            "last_done": True,
                            "last_outcome": "done",
                        }
                    }
                }
            )
            pool_file = s_dir / "conv_pool.json"
            pool_file.write_text(payload, encoding="utf-8")
            self.assertEqual(gab._count_free_pool_slots(s_dir, mounts), 1)

            pool_file.write_text('{"conversations": {"c_free":', encoding="utf-8")
            self.assertEqual(gab._count_free_pool_slots(s_dir, mounts), 0)
            pool_file.write_text("", encoding="utf-8")
            self.assertEqual(gab._count_free_pool_slots(s_dir, mounts), 0)

            pool_file.write_text(payload, encoding="utf-8")
            stop = {"done": False}
            errors = []

            def _writer() -> None:
                try:
                    for i in range(40):
                        tmp_p = s_dir / ("conv_pool.json.tmp.%d" % i)
                        tmp_p.write_text(payload, encoding="utf-8")
                        os.replace(str(tmp_p), str(pool_file))
                        time.sleep(0.001)
                except Exception as exc:
                    errors.append(exc)
                finally:
                    stop["done"] = True

            wt = threading.Thread(target=_writer, daemon=True)
            wt.start()
            observed = []
            while not stop["done"]:
                observed.append(gab._count_free_pool_slots(s_dir, mounts))
            wt.join(timeout=5)
            self.assertEqual(errors, [])
            self.assertTrue(all(v == 1 for v in observed), observed)
            self.assertEqual(gab._count_free_pool_slots(s_dir, mounts), 1)

            (s_dir / "tasks" / "broken.json").write_text("{truncated", encoding="utf-8")
            self.assertEqual(gab._count_free_pool_slots(s_dir, mounts), 0)

    def test_compute_unified_diff_special_files_and_symlinks_nonblocking(self) -> None:
        import socket

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            b_dir = base / "b"
            e_dir = base / "e"
            b_dir.mkdir()
            e_dir.mkdir()
            (b_dir / "keep.txt").write_text("old\n", encoding="utf-8")
            (e_dir / "keep.txt").write_text("new\n", encoding="utf-8")
            (e_dir / "link_to_fifo").symlink_to(e_dir / "fifo_created")
            sock_path = e_dir / "sock_node"
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.bind(str(sock_path))
                if hasattr(os, "mkfifo"):
                    os.mkfifo(str(e_dir / "fifo_created"))
                start = time.monotonic()
                patch = gab._compute_unified_diff(b_dir, e_dir)
                elapsed = time.monotonic() - start
            finally:
                sock.close()
            self.assertLess(elapsed, 2.0)
            self.assertIn("-old", patch)
            self.assertIn("+new", patch)
            self.assertIn("Symlink modified/created at b/link_to_fifo", patch)
            self.assertIn("Special file created/modified at b/sock_node", patch)
            if hasattr(os, "mkfifo"):
                self.assertIn("Special file created/modified at b/fifo_created", patch)

    def test_ui_mutation_cli_gated_by_allow_ui_mutate_and_airgap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            stub = base / "gemini-app-controls"
            calls_log = base / "calls.log"
            stub.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "from pathlib import Path\n"
                "log = Path(%r)\n"
                "with log.open('a', encoding='utf-8') as fh:\n"
                "    fh.write(sys.argv[1] + '\\n')\n"
                "print(json.dumps({'ok': True, 'action': sys.argv[1]}))\n" % str(calls_log),
                encoding="utf-8",
            )
            os.chmod(str(stub), 0o700)
            s_dir = base / "state"
            proj = base / "proj"
            proj.mkdir()

            with mock.patch("sys.platform", "darwin"):
                for action in ("mini-chat-toggle", "search-open", "settings-open"):
                    before = calls_log.read_text(encoding="utf-8") if calls_log.exists() else ""
                    buf = io.StringIO()
                    with mock.patch("sys.stdout", buf):
                        rc = gab.cli_main(
                            [
                                action,
                                "--ext-helper-bin",
                                str(stub),
                                "--state-dir",
                                str(s_dir),
                                "--dir",
                                str(proj),
                            ]
                        )
                    self.assertEqual(rc, 2, action)
                    denied = json.loads(buf.getvalue())
                    self.assertFalse(denied["ok"])
                    self.assertEqual(denied["status"], "BLOCKED")
                    self.assertNotEqual(denied.get("code"), "")
                    after_deny = calls_log.read_text(encoding="utf-8") if calls_log.exists() else ""
                    self.assertEqual(after_deny, before, "helper invoked without --allow-ui-mutate")

                    buf_ok = io.StringIO()
                    with mock.patch("sys.stdout", buf_ok):
                        rc_ok = gab.cli_main(
                            [
                                action,
                                "--allow-ui-mutate",
                                "--ext-helper-bin",
                                str(stub),
                                "--state-dir",
                                str(s_dir),
                                "--dir",
                                str(proj),
                            ]
                        )
                    self.assertEqual(rc_ok, 0, action)
                    ok_payload = json.loads(buf_ok.getvalue())
                    self.assertTrue(ok_payload["ok"])
                    self.assertEqual(ok_payload["action"], action)

            ag_dir = base / "airgapped"
            ag_dir.mkdir()
            (ag_dir / ".agy-bridge-policy.toml").write_text("airgap = true\n", encoding="utf-8")
            ag_res = gab.open_gemini_app_search(
                allow_ui_mutate=True,
                project_dir=ag_dir,
                helper_bin=stub,
                state_dir=s_dir,
                platform_name="darwin",
            )
            self.assertFalse(ag_res["ok"])
            self.assertEqual(ag_res["code"], "airgap_blocked")
            self.assertFalse(gab.toggle_gemini_app_mini_chat()["ok"])
            self.assertFalse(gab.open_gemini_app_settings()["ok"])

    def _ready_mcp(self, mod, **kwargs):
        srv = mod.ReadOnlyMCPServer(**kwargs)
        init = srv.handle_line(b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05"}}')
        srv.handle_line(b'{"jsonrpc":"2.0","method":"notifications/initialized"}')
        return srv, init

    def test_k2_system_root_canonical_and_git_remote_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / "home"
            home.mkdir()
            real_etc = Path(os.path.realpath("/etc"))
            with self.assertRaises(gab.GeminiAppPolicyError) as c_etc:
                gab.validate_project_dir(real_etc, env={}, home_dir=home)
            self.assertEqual(c_etc.exception.code, "denied_root")
            with self.assertRaises(gab.GeminiAppPolicyError):
                gab.validate_project_dir(Path("/etc"), env={}, home_dir=home)

            plain = base / "plain"
            plain.mkdir()
            repo = base / "repo"
            (repo / ".git").mkdir(parents=True)
            for boom in (subprocess.TimeoutExpired(["git"], 5), OSError("git spawn failed")):
                with mock.patch.object(gab.subprocess, "run", side_effect=boom):
                    self.assertEqual(gab._git_remotes(plain), [])
                    with self.assertRaises(gab.GeminiAppPolicyError) as c_git:
                        gab.validate_project_dir(repo, env={}, home_dir=home)
                    self.assertEqual(c_git.exception.code, "git_remote_check_failed")

    def test_k2_diff_dir_symlink_nested_task_dir_and_exact_lf_lines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            snap = base / "snap"
            b_dir = base / "baseline"
            e_dir = base / "edited"
            (snap / "sub" / ".gemini-task").mkdir(parents=True)
            (snap / ".gemini-task" / "run1").mkdir(parents=True)
            (snap / "sub" / ".gemini-task" / "keep.txt").write_bytes(b"one\rtwo\x0cend")
            (snap / ".gemini-task" / "run1" / "brief.md").write_text("root handoff\n", encoding="utf-8")
            gab._copy_baseline_tree(snap, b_dir)
            self.assertFalse((b_dir / ".gemini-task").exists())
            self.assertTrue((b_dir / "sub" / ".gemini-task" / "keep.txt").is_file())

            (e_dir / "sub" / ".gemini-task").mkdir(parents=True)
            (e_dir / ".gemini-task").mkdir()
            (e_dir / "sub" / ".gemini-task" / "keep.txt").write_bytes(b"one\rtwo\x0cEND")
            (e_dir / ".gemini-task" / "brief.md").write_text("edited handoff\n", encoding="utf-8")
            outside_target = base / "outside_target"
            outside_target.mkdir()
            (e_dir / "dir_link").symlink_to(outside_target, target_is_directory=True)

            patch = gab._compute_unified_diff(b_dir, e_dir)
            self.assertIn("sub/.gemini-task/keep.txt", patch)
            self.assertNotIn(".gemini-task/brief.md", patch)
            self.assertIn("Symlink modified/created at b/dir_link", patch)
            self.assertEqual(patch.count("\\ No newline at end of file"), 2)
            self.assertNotIn("\ufffd", patch)

            b_sql = base / "b_sql"
            e_sql = base / "e_sql"
            b_sql.mkdir()
            e_sql.mkdir()
            (b_sql / "q.sql").write_bytes(b"-- end")
            (e_sql / "q.sql").write_bytes(b"-- end\n")
            sql_patch = gab._compute_unified_diff(b_sql, e_sql)
            self.assertIn("--- end\n\\ No newline at end of file\n", sql_patch)

            (b_sql / "q.sql").write_bytes(b"\xff\xfe\x80")
            (e_sql / "q.sql").write_bytes(b"\xff\xfe\x81")
            bin_patch = gab._compute_unified_diff(b_sql, e_sql)
            self.assertIn("Binary files a/q.sql and b/q.sql differ", bin_patch)
            self.assertNotIn("\ufffd", bin_patch)

    def test_k2_followup_snap_symlink_and_edit_preconditions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_app = base / "Gemini.app" / "Contents"
            fake_app.mkdir(parents=True)
            (fake_app / "Info.plist").write_bytes(
                b'<?xml version="1.0" encoding="UTF-8"?><plist version="1.0"><dict>'
                b'<key>CFBundleShortVersionString</key><string>1.153.4</string></dict></plist>'
            )
            proj = base / "repo"
            _init_git_repo(proj)
            (proj / "a.txt").write_text("clean\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(proj), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(proj), "commit", "-m", "init"], check=True, capture_output=True)

            m_root = base / "m"
            o_root = base / "o"
            s_dir = base / "s"
            m_root.mkdir()
            o_root.mkdir()
            outside = base / "outside_snap"
            outside.mkdir()
            (m_root / "fu-sym").symlink_to(outside, target_is_directory=True)
            (o_root / "fu-sym.json").write_text(
                json.dumps({"task_id": "fu-sym", "source_dir": str(proj), "files": {}}), encoding="utf-8"
            )
            calls = []

            def _runner(cmd, **kw):
                calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, "ok", "")

            r_sym = gab.run_gemini_app_task(
                None, "follow up", task_id="fu-sym", conv_id="c_1", platform_name="darwin", env={},
                home_dir=base / "h", app_path=base / "Gemini.app", mounts_root=m_root,
                manifests_root=o_root, state_dir=s_dir, helper_bin=base / "hbin",
                is_running_fn=lambda: True, runner=_runner,
            )
            self.assertFalse(r_sym["ok"])
            self.assertEqual(r_sym["code"], "unsafe_snapshot")
            self.assertEqual(calls, [])

            tid = "fu-edit"
            gab.build_sanitized_snapshot(proj, tid, mounts_root=m_root, manifests_root=o_root, env={}, home_dir=base / "h")
            snap_dir = m_root / tid
            gab._copy_baseline_tree(snap_dir, s_dir / "baselines" / tid)
            (proj / "a.txt").write_text("dirty uncommitted\n", encoding="utf-8")
            r_edit = gab.run_gemini_app_task(
                proj, "edit", task_id=tid, conv_id="c_edit", allow_edit=True, platform_name="darwin", env={},
                home_dir=base / "h", app_path=base / "Gemini.app", mounts_root=m_root,
                manifests_root=o_root, state_dir=s_dir, helper_bin=base / "hbin",
                is_running_fn=lambda: True, runner=_runner,
            )
            self.assertFalse(r_edit["ok"])
            self.assertEqual(r_edit["code"], "dirty_worktree")
            self.assertEqual(calls, [])

    def test_k2_task_state_in_place_mtime_and_conv_match(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            s_dir = base / "state"
            t_dir = s_dir / "tasks"
            t_dir.mkdir(parents=True)
            snap = base / "mounts" / "tid1"
            snap.mkdir(parents=True)
            fp = t_dir / "t1.json"
            payload = {"dir": str(snap.resolve()), "conv_id": "c1", "continue_count": 2}
            fp.write_text(json.dumps(payload), encoding="utf-8")
            os.utime(str(fp), (1000.0, 1000.0))
            self.assertEqual(gab._find_task_state_metadata(s_dir, snap, {"t1.json"}, since=2000.0, conv_id="c1"), {})
            now = time.time()
            os.utime(str(fp), (now, now))
            got = gab._find_task_state_metadata(s_dir, snap, {"t1.json"}, since=now - 5.0, conv_id="c1")
            self.assertEqual(got["continue_count"], 2)
            fallback = gab._find_task_state_metadata(s_dir, snap, {"t1.json"}, since=now - 5.0, conv_id="other")
            self.assertEqual(fallback.get("conv_id"), "c1")

    def test_find_task_state_metadata_redispatch_and_whitespace_conv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            s_dir = base / "state"
            t_dir = s_dir / "tasks"
            t_dir.mkdir(parents=True)
            snap = base / "mounts" / "tid-redispatch"
            snap.mkdir(parents=True)
            now = time.time()

            old_fp = t_dir / "t1.json"
            old_fp.write_text(
                json.dumps({"dir": str(snap.resolve()), "conv_id": "orig-conv", "continue_count": 0}),
                encoding="utf-8",
            )
            os.utime(str(old_fp), (now - 100.0, now - 100.0))

            # Upstream redispatched into a new conversation ID, retry counters must survive.
            new_fp = t_dir / "t2.json"
            new_fp.write_text(
                json.dumps({
                    "dir": str(snap.resolve()),
                    "conv_id": "  redispatched-conv  ",
                    "continue_count": 3,
                    "redispatch_count": 1,
                    "quality_followups": 1,
                }),
                encoding="utf-8",
            )
            os.utime(str(new_fp), (now, now))
            since = now - 5.0
            got = gab._find_task_state_metadata(
                s_dir, snap, {"t1.json"}, since=since, conv_id="  orig-conv  "
            )
            self.assertEqual(got.get("conv_id"), "  redispatched-conv  ")
            retry = gab._extract_retry_telemetry(got)
            self.assertEqual(retry["continue_count"], 3)
            self.assertEqual(retry["redispatch_count"], 1)
            self.assertTrue(retry["auto_retried"])

            # Normalized conv_id.strip() matches exact record when multiple candidates exist.
            exact_fp = t_dir / "t3.json"
            exact_fp.write_text(
                json.dumps({"dir": str(snap.resolve()), "conv_id": " redispatched-conv\n", "continue_count": 4}),
                encoding="utf-8",
            )
            os.utime(str(exact_fp), (now - 1.0, now - 1.0))
            preferred = gab._find_task_state_metadata(
                s_dir, snap, set(), since=since, conv_id="redispatched-conv"
            )
            # Both t2 and t3 normalize to redispatched-conv, newest wins among exact matches.
            self.assertIn(preferred.get("continue_count"), (3, 4))
            other_fp = t_dir / "t4.json"
            other_fp.write_text(
                json.dumps({"dir": str(snap.resolve()), "conv_id": "unrelated", "continue_count": 9}),
                encoding="utf-8",
            )
            os.utime(str(other_fp), (now + 10.0, now + 10.0))
            chosen = gab._find_task_state_metadata(
                s_dir, snap, set(), since=since, conv_id="\tredispatched-conv  "
            )
            self.assertEqual(str(chosen.get("conv_id")).strip(), "redispatched-conv")

    def test_compute_unified_diff_empty_then_binary_standalone_header(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            b_dir = base / "baseline"
            e_dir = base / "edited"
            b_dir.mkdir()
            e_dir.mkdir()

            (b_dir / "a.txt").write_bytes(b"")
            (e_dir / "a.txt").write_bytes(b"")
            (b_dir / "b_empty.txt").write_bytes(b"")
            (e_dir / "b_new_empty.txt").write_bytes(b"")
            (b_dir / "z.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00old")
            (e_dir / "z.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00new")

            patch = gab._compute_unified_diff(b_dir, e_dir)
            self.assertIn("diff --git a/z.png b/z.png\nBinary files a/z.png and b/z.png differ\n", patch)
            bin_idx = patch.index("Binary files a/z.png and b/z.png differ")
            self.assertTrue(patch[:bin_idx].endswith("diff --git a/z.png b/z.png\n"))

            # Exclude binary hunk cleanly and verify empty create/delete apply cleanly.
            text_lines = [
                ln for ln in patch.splitlines(keepends=True)
                if not ln.startswith("diff --git a/z.png ")
                and not ln.startswith("Binary files a/z.png ")
            ]
            repo = base / "apply_repo"
            _init_git_repo(repo)
            (repo / "a.txt").write_bytes(b"")
            (repo / "b_empty.txt").write_bytes(b"")
            (repo / "z.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00old")
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "base"], check=True, capture_output=True)

            patch_file = base / "text_only.patch"
            patch_file.write_text("".join(text_lines), encoding="utf-8")
            chk = subprocess.run(
                ["git", "-C", str(repo), "apply", "--check", str(patch_file)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(chk.returncode, 0, chk.stderr + "\nPATCH:\n" + "".join(text_lines))
            # Full patch including binary header must pass git apply --check on clean baseline.
            full_patch_file = base / "full.patch"
            full_patch_file.write_text(patch, encoding="utf-8")
            full_chk = subprocess.run(
                ["git", "-C", str(repo), "apply", "--check", str(full_patch_file)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(full_chk.returncode, 0, full_chk.stderr)
            app = subprocess.run(
                ["git", "-C", str(repo), "apply", str(patch_file)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(app.returncode, 0, app.stderr)
            self.assertTrue((repo / "b_new_empty.txt").is_file())
            self.assertFalse((repo / "b_empty.txt").exists())

    def test_sidebar_filter_ready_in_progress_and_invalid_choice(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            helper = base / "helper"
            helper.write_text("", encoding="utf-8")
            s_dir = base / "state"
            s_dir.mkdir()
            calls = []

            def fake_runner(cmd: list, **kwargs: object) -> subprocess.CompletedProcess:
                calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True}), "")

            for action in ("ready", "in-progress"):
                res = gab.filter_gemini_app_sidebar(
                    action, helper_bin=helper, state_dir=s_dir, platform_name="darwin", runner=fake_runner
                )
                self.assertTrue(res["ok"], res)
                self.assertEqual(calls[-1], [str(helper), "sidebar-filter", action])
        rejected = gab.filter_gemini_app_sidebar("not-a-filter", platform_name="darwin")
        self.assertFalse(rejected["ok"])
        self.assertEqual(rejected["code"], "invalid_filter_action")
        with mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit) as ctx:
            gab.cli_main(["sidebar-filter", "not-a-filter"])
        self.assertEqual(ctx.exception.code, 2)

    def test_find_task_state_metadata_skips_corrupt_and_unreadable_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            s_dir = base / "state"
            t_dir = s_dir / "tasks"
            t_dir.mkdir(parents=True)
            snap = base / "snap"
            snap.mkdir()
            (t_dir / "corrupt.json").write_text('{"dir": "unterminated', encoding="utf-8")
            (t_dir / "unreadable.json").mkdir()
            good = {"dir": str(snap.resolve()), "conv_id": "c_good", "continue_count": 1}
            (t_dir / "good.json").write_text(json.dumps(good), encoding="utf-8")
            got = gab._find_task_state_metadata(s_dir, snap, set(), conv_id=None)
            self.assertEqual(got, good)

    def test_mcp_recursion_registry_shape_and_query_oracle_closed(self) -> None:
        mod = self._load_mcp_module()
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            reg_path = base / "caps.json"
            reg_path.write_text(
                json.dumps(
                    {
                        "capabilities": [
                            {
                                "id": "visible_cap",
                                "layer": 1,
                                "kind": "ax_chat",
                                "risk": "LOW",
                                "status": "SCHEMA_ONLY",
                                "owner": "publicteam",
                                "target": "HiddenTargetXYZ",
                                "description": "HiddenDescXYZ",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            os.chmod(str(reg_path), 0o600)
            srv, _ = self._ready_mcp(mod, registry_path=reg_path, receipts_dir=base / "rec")

            rec = srv.handle_line(b"[" * 40000)
            self.assertEqual(rec["error"]["code"], -32700)
            ping = srv.handle_line(b'{"jsonrpc":"2.0","id":5,"method":"ping"}')
            self.assertEqual(ping["result"], {})

            def _query(q):
                raw = json.dumps(
                    {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "get_capabilities", "arguments": {"query": q}}}
                ).encode("utf-8")
                resp = srv.handle_line(raw)
                return json.loads(resp["result"]["content"][0]["text"])

            self.assertEqual(_query("HiddenTargetXYZ")["count"], 0)
            self.assertEqual(_query("HiddenDescXYZ")["count"], 0)
            self.assertEqual(_query("visible_cap")["count"], 1)
            self.assertEqual(_query("publicteam")["count"], 1)

            canary = "CANARY_LAYER_778899"
            bad_regs = (
                [],
                {"capabilities": {}},
                {"capabilities": ["not_dict"]},
                {"capabilities": [{"id": "x", "layer": canary}]},
                {"capabilities": [{"id": "x", "layer": True}]},
            )
            for bad in bad_regs:
                reg_path.write_text(json.dumps(bad), encoding="utf-8")
                os.chmod(str(reg_path), 0o600)
                resp = srv.handle_line(
                    b'{"jsonrpc":"2.0","id":7,"method":"tools/call","params":{"name":"get_capabilities","arguments":{}}}'
                )
                self.assertEqual(resp["error"]["code"], -32000)
                self.assertEqual(resp["error"]["message"], "registry_unavailable")
                self.assertNotIn(canary, json.dumps(resp))

    def test_mcp_protocol_ids_init_order_unknown_tool_and_blank_lines(self) -> None:
        mod = self._load_mcp_module()
        srv = mod.ReadOnlyMCPServer()

        for bad_id in ("true", "null", "[]", "1.5", "{}"):
            raw = ('{"jsonrpc":"2.0","id":' + bad_id + ',"method":"ping"}').encode("utf-8")
            resp = srv.handle_line(raw)
            self.assertEqual(resp["error"]["code"], -32600, bad_id)
            self.assertIsNone(resp["id"])
        self.assertIsNone(srv.handle_line(b"   \n\t"))
        self.assertIsNone(srv.handle_line(b'{"jsonrpc":"2.0","method":"initialize","params":{}}'))
        self.assertEqual(srv.handle_line(b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}')["error"]["code"], -32002)

        init1 = srv.handle_line(b'{"jsonrpc":"2.0","id":"init-1","method":"initialize","params":{"protocolVersion":"2024-11-05"}}')
        self.assertEqual(init1["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual(srv.handle_line(b'{"jsonrpc":"2.0","id":2,"method":"tools/list"}')["error"]["code"], -32002)
        self.assertEqual(
            srv.handle_line(b'{"jsonrpc":"2.0","id":3,"method":"notifications/initialized"}')["error"]["code"], -32600
        )
        self.assertIsNone(srv.handle_line(b'{"jsonrpc":"2.0","method":"notifications/initialized"}'))
        dup = srv.handle_line(b'{"jsonrpc":"2.0","id":4,"method":"initialize","params":{}}')
        self.assertEqual(dup["error"]["code"], -32600)
        unknown_tool = srv.handle_line(
            b'{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"nope","arguments":{}}}'
        )
        self.assertEqual(unknown_tool["error"]["code"], -32602)
        init_fresh = mod.ReadOnlyMCPServer().handle_line(
            b'{"jsonrpc":"2.0","id":9,"method":"initialize","params":{"protocolVersion":"2099-01-01"}}'
        )
        self.assertEqual(init_fresh["result"]["protocolVersion"], mod.PROTOCOL_VERSION)

        blank_proc = subprocess.run(
            [sys.executable, "-I", "-B", str(REPO_ROOT / "integrations" / "gemini_app_ext" / "gemini_readonly_mcp.py")],
            input=b"\n  \t\n" + b"[" * 40000 + b"\n" + b'{"jsonrpc":"2.0","id":7,"method":"ping"}\n',
            capture_output=True,
            timeout=5.0,
            check=False,
        )
        self.assertEqual(blank_proc.returncode, 0)
        self.assertEqual(blank_proc.stderr, b"")
        frames = [json.loads(ln) for ln in blank_proc.stdout.decode("utf-8").splitlines()]
        self.assertEqual([f.get("error", {}).get("code") for f in frames], [-32700, None])
        self.assertEqual(frames[1]["result"], {})

    def test_mcp_dir_mode_and_strict_receipt_schema_filtering(self) -> None:
        mod = self._load_mcp_module()
        with tempfile.TemporaryDirectory() as tmp:
            rec_dir = Path(tmp) / "rec"
            rec_dir.mkdir(mode=0o700)
            good_sha = "a" * 64
            receipt_path = rec_dir / "r-strict.json"
            receipt_path.write_text(
                json.dumps(
                    {
                        "receipt_id": "r-strict",
                        "status": "LIVE_VERIFIED",
                        "sha256": good_sha,
                        "timestamp": "2026-12-31T12:34:56Z",
                        "value": 1.25,
                        "count": True,
                        "metric": "bad\nINJECT_CANARY",
                        "model_label": "evil; $(id)",
                        "extra_key": "should_not_leak",
                    }
                )
                .replace('"count": true', '"count": true, "elapsed_sec": 1e999'),
                encoding="utf-8",
            )
            os.chmod(str(receipt_path), 0o600)
            srv, _ = self._ready_mcp(mod, receipts_dir=rec_dir)
            ok = srv.handle_line(
                b'{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"read_public_receipt","arguments":{"receipt_id":"r-strict"}}}'
            )
            body = json.loads(ok["result"]["content"][0]["text"])
            self.assertTrue(body["ok"])
            rec = body["receipt"]
            self.assertEqual(rec["sha256"], good_sha)
            self.assertEqual(rec["timestamp"], "2026-12-31T12:34:56Z")
            self.assertEqual(rec["value"], 1.25)
            self.assertEqual(rec["status"], "LIVE_VERIFIED")
            self.assertEqual(rec["receipt_id"], "r-strict")
            for dropped in ("count", "elapsed_sec", "metric", "model_label", "extra_key"):
                self.assertNotIn(dropped, rec)
            self.assertNotIn("INJECT_CANARY", json.dumps(ok))

            mismatch = rec_dir / "r-mismatch.json"
            mismatch.write_text('{"receipt_id":"other-id","status":"LIVE_VERIFIED"}', encoding="utf-8")
            os.chmod(str(mismatch), 0o600)
            r_mm = srv.handle_line(
                b'{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"read_public_receipt","arguments":{"receipt_id":"r-mismatch"}}}'
            )
            self.assertTrue(r_mm["result"]["isError"])
            self.assertIn("receipt_id_mismatch", r_mm["result"]["content"][0]["text"])

            deep = rec_dir / "r-deep.json"
            deep.write_text('{"metric":' + "[" * 3000 + "]" * 3000 + "}", encoding="utf-8")
            os.chmod(str(deep), 0o600)
            r_deep = srv.handle_line(
                b'{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"read_public_receipt","arguments":{"receipt_id":"r-deep"}}}'
            )
            self.assertTrue(r_deep["result"]["isError"])
            self.assertIn("receipt_invalid_json", r_deep["result"]["content"][0]["text"])

            os.chmod(str(rec_dir), 0o777)
            try:
                with self.assertRaises(ValueError):
                    mod._safe_open_receipt_bytes("r-strict", rec_dir)
                r_mode = srv.handle_line(
                    b'{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"read_public_receipt","arguments":{"receipt_id":"r-strict"}}}'
                )
                self.assertTrue(r_mode["result"]["isError"])
                self.assertIn("receipt_dir_untrusted", r_mode["result"]["content"][0]["text"])
            finally:
                os.chmod(str(rec_dir), 0o700)


if __name__ == "__main__":
    unittest.main()
