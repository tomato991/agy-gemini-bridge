#!/usr/bin/env python3
"""Offline unit and CLI integration tests for dx_ops.py and install.sh."""

from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from email.message import Message
from pathlib import Path
from typing import Any, Dict
from unittest import mock

_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

import dx_ops  # noqa: E402
import guard_ops  # noqa: E402
import web_relay  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent


def _fake_browser_status(
    *,
    existing_state: str = "none",
    cdp_reachable: bool = False,
    harness_installed: bool = False,
    harness_alive: bool = False,
    harness_ready: bool = False,
    needs_connect: bool = False,
    auth_required: bool = False,
    dtp_exists: bool = False,
    pw_avail: bool = True,
    ego_exec: bool = False,
) -> Dict[str, Any]:
    return {
        "status": "OK",
        "command": "browser_status",
        "cdp_url": "http://127.0.0.1:9222",
        "cdp_reachable": cdp_reachable,
        "cdp_version": {"Browser": "Chrome/147.0"} if cdp_reachable else None,
        "profile_dir": "~/.config/agy-gemini-bridge/chrome-profile",
        "dedicated_pids": [],
        "host_devtools_active_port": {"path": "~/.config/google-chrome/DevToolsActivePort", "exists": dtp_exists},
        "existing_chrome": {
            "state": existing_state,
            "reachable": existing_state in ("http_ok", "ws_available"),
            "redacted_ws_url": None,
            "source": "devtools_active_port" if dtp_exists else None,
            "port": 9222 if dtp_exists else None,
            "detail": existing_state,
        },
        "browser_harness": {
            "path": "~/.local/bin/browser-harness",
            "exists": harness_installed,
            "executable": harness_installed,
        },
        "browser_harness_status": {
            "installed": harness_installed,
            "daemon_alive": harness_alive,
            "browser_ready": harness_ready,
            "ready_for_relay": harness_ready,
            "chrome_running": existing_state != "none" or harness_alive,
            "permission_blocked": auth_required,
            "usable": harness_alive or existing_state != "none",
            "needs_connect": needs_connect,
            "detail": "mocked",
        },
        "ego_browser": {
            "path": "~/.local/bin/ego-browser",
            "exists": ego_exec,
            "executable": ego_exec,
        },
        "playwright_available": pw_avail,
        "gemini_logged_in": False,
        "login_required": False,
        "authorization_required": auth_required,
        "check_error": None,
        "next_action": "mock",
        "recommended_action": "mock",
    }


class _FakeHTTPResponse:
    def __init__(self, status: int = 200) -> None:
        self.status = status

    def getcode(self) -> int:
        return self.status

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return False


class DxOpsTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name).resolve()
        self.home_dir = self.tmp_path / "home"
        self.home_dir.mkdir(parents=True, exist_ok=True)
        self.bridge_root = self.tmp_path / "bridge_work"
        self.prefix_dir = self.tmp_path / "prefix"
        self.ws_dir = self.tmp_path / "workspace"
        self.ws_dir.mkdir(parents=True, exist_ok=True)

        strip_keys = {
            "HTTP_PROXY",
            "http_proxy",
            "HTTPS_PROXY",
            "https_proxy",
            "ALL_PROXY",
            "all_proxy",
            "AGY_BRIDGE_GUARD_MODE",
            "AGY_BRIDGE_BROWSER_POLICY",
            "AGY_BRIDGE_TRIGGER_SENSITIVITY",
            "AGY_BRIDGE_AUTOPILOT",
            "AGY_BRIDGE_EVERYDAY_AUTO",
            "AGY_BRIDGE_BG_DISPATCH",
            "AGY_GEMINI_BRIDGE_ROOT",
            "AGY_BRIDGE_ROOT",
            "AGY_BRIDGE_TELEMETRY_DIR",
        }
        clean_env = {k: v for k, v in os.environ.items() if k not in strip_keys}
        clean_env["HOME"] = str(self.home_dir)
        clean_env["AGY_BRIDGE_AUTO_WARM"] = "0"
        clean_env["AGY_BRIDGE_NO_LAUNCH"] = "1"
        clean_env["AGY_BRIDGE_RELAY_SOCK"] = str(self.tmp_path / "relay.sock")
        clean_env["AGY_BRIDGE_JOBS_DIR"] = str(self.tmp_path / "jobs")
        clean_env["AGY_GEMINI_BRIDGE_ROOT"] = str(self.bridge_root)

        self._env_patch = mock.patch.dict(os.environ, clean_env, clear=True)
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_register_dx_subparsers_and_dispatch(self) -> None:
        common = argparse.ArgumentParser(add_help=False)
        common.add_argument("--bridge-root", default=argparse.SUPPRESS)
        common.add_argument("--remote", default=argparse.SUPPRESS)
        common.add_argument("--no-sync", action="store_true", default=argparse.SUPPRESS)

        parser = argparse.ArgumentParser(prog="agy-bridge")
        parser.add_argument("--bridge-root", default=None)
        sub = parser.add_subparsers(dest="subcommand", required=True)
        dx_ops.register_dx_subparsers(sub, parents=[common])

        args_human = parser.parse_args(["doctor", "--offline", "--workspace", str(self.ws_dir)])
        args_json = parser.parse_args(["doctor", "--offline", "--json"])
        args_setup = parser.parse_args(["setup", "--offline", "--dry-run", "--browser-policy", "existing-only"])
        self.assertEqual(args_setup.subcommand, "setup")
        self.assertTrue(args_setup.dry_run)
        self.assertEqual(args_setup.trigger_sensitivity, "balanced")
        args_setup_pro = parser.parse_args(
            ["setup", "--offline", "--dry-run", "--trigger-sensitivity", "proactive"]
        )
        self.assertEqual(args_setup_pro.trigger_sensitivity, "proactive")

        with mock.patch.object(web_relay, "browser_status", return_value=_fake_browser_status()):
            with mock.patch.object(dx_ops, "_probe_tcp_loopback", return_value=False):
                res_human = dx_ops.dispatch_dx_args(args_human)
                res_json = dx_ops.dispatch_dx_args(args_json)

        self.assertIn("human_summary", res_human)
        self.assertIn("[SKIP]", res_human["human_summary"])
        self.assertNotIn("human_summary", res_json)
        self.assertEqual(res_json["command"], "doctor")

    def test_doctor_offline_checks_and_missing_config(self) -> None:
        with mock.patch.object(
            web_relay,
            "browser_status",
            return_value=_fake_browser_status(
                existing_state="ws_available",
                harness_installed=True,
                harness_alive=True,
                harness_ready=True,
                dtp_exists=True,
            ),
        ):
            with mock.patch.object(dx_ops, "_probe_tcp_loopback", return_value=False):
                with mock.patch.object(dx_ops, "_probe_rclone", return_value=None):
                    rep = dx_ops.run_doctor(
                        offline=True,
                        workspace=str(self.ws_dir),
                        repo_root=REPO_ROOT,
                    )

        self.assertEqual(rep["checks_by_id"]["python"]["status"], "PASS")
        self.assertEqual(rep["checks_by_id"]["gemini_network"]["status"], "SKIP")
        self.assertEqual(rep["checks_by_id"]["browser_channels"]["status"], "PASS")
        self.assertEqual(rep["checks_by_id"]["guard_config"]["status"], "WARN")
        self.assertTrue(rep["next_steps"])

    def test_doctor_live_http_200_ok(self) -> None:
        fake_opener = mock.MagicMock()
        fake_opener.open.return_value = _FakeHTTPResponse(200)

        with mock.patch.object(web_relay, "browser_status", return_value=_fake_browser_status()):
            with mock.patch.object(dx_ops, "_probe_tcp_loopback", return_value=False):
                with mock.patch("urllib.request.build_opener", return_value=fake_opener):
                    rep = dx_ops.run_doctor(offline=False, workspace=str(self.ws_dir), repo_root=REPO_ROOT)

        net = rep["checks_by_id"]["gemini_network"]
        self.assertEqual(net["status"], "PASS")
        self.assertEqual(net["data"]["http_status"], 200)
        self.assertFalse(net["data"]["captcha_detected"])

    def test_doctor_live_http_302_accounts_vs_sorry_captcha(self) -> None:
        def _make_302(location: str) -> urllib.error.HTTPError:
            headers = Message()
            headers["Location"] = location
            return urllib.error.HTTPError(
                "https://gemini.google.com/app",
                302,
                "Found",
                headers,
                io.BytesIO(b""),
            )

        opener_accounts = mock.MagicMock()
        opener_accounts.open.side_effect = _make_302("https://accounts.google.com/ServiceLogin?continue=https://gemini.google.com/app")

        with mock.patch.object(web_relay, "browser_status", return_value=_fake_browser_status()):
            with mock.patch.object(dx_ops, "_probe_tcp_loopback", return_value=False):
                with mock.patch("urllib.request.build_opener", return_value=opener_accounts):
                    rep_ok = dx_ops.run_doctor(offline=False, workspace=str(self.ws_dir), repo_root=REPO_ROOT)

        self.assertEqual(rep_ok["checks_by_id"]["gemini_network"]["status"], "PASS")
        self.assertFalse(rep_ok["checks_by_id"]["gemini_network"]["data"]["captcha_detected"])

        opener_sorry = mock.MagicMock()
        opener_sorry.open.side_effect = _make_302("https://www.google.com/sorry/index?continue=https://gemini.google.com/app")

        with mock.patch.object(web_relay, "browser_status", return_value=_fake_browser_status()):
            with mock.patch.object(dx_ops, "_probe_tcp_loopback", return_value=False):
                with mock.patch("urllib.request.build_opener", return_value=opener_sorry):
                    rep_sorry = dx_ops.run_doctor(offline=False, workspace=str(self.ws_dir), repo_root=REPO_ROOT)

        net_sorry = rep_sorry["checks_by_id"]["gemini_network"]
        self.assertEqual(net_sorry["status"], "FAIL")
        self.assertTrue(net_sorry["data"]["captcha_detected"])
        self.assertIn("/sorry/index", net_sorry["remediation"])
        self.assertIn("Stop automation", net_sorry["remediation"])
        self.assertFalse(rep_sorry["ok"])

    def test_doctor_live_http_429_flagged(self) -> None:
        headers = Message()
        err_429 = urllib.error.HTTPError(
            "https://gemini.google.com/app",
            429,
            "Too Many Requests",
            headers,
            io.BytesIO(b""),
        )
        opener = mock.MagicMock()
        opener.open.side_effect = err_429

        with mock.patch.object(web_relay, "browser_status", return_value=_fake_browser_status()):
            with mock.patch.object(dx_ops, "_probe_tcp_loopback", return_value=False):
                with mock.patch("urllib.request.build_opener", return_value=opener):
                    rep = dx_ops.run_doctor(offline=False, workspace=str(self.ws_dir), repo_root=REPO_ROOT)

        net = rep["checks_by_id"]["gemini_network"]
        self.assertEqual(net["status"], "FAIL")
        self.assertTrue(net["data"]["rate_limited"])
        self.assertEqual(net["data"]["http_status"], 429)
        self.assertIn("Wait before retrying", net["remediation"])

    def test_doctor_proxy_credential_redaction(self) -> None:
        secret_https = "http://alice_user:s3cr3tPassw0rd!@proxy.example.internal:8443"
        secret_all = "socks5h://bob_user:topSecretToken99@127.0.0.1:7890"
        opener = mock.MagicMock()
        opener.open.side_effect = urllib.error.URLError(
            f"tunnel failed via {secret_https} and {secret_all}"
        )

        with mock.patch.dict(
            os.environ,
            {"HTTPS_PROXY": secret_https, "ALL_PROXY": secret_all},
        ):
            with mock.patch.object(web_relay, "browser_status", return_value=_fake_browser_status()):
                with mock.patch.object(dx_ops, "_probe_tcp_loopback", return_value=False):
                    with mock.patch("urllib.request.build_opener", return_value=opener):
                        rep = dx_ops.run_doctor(offline=False, workspace=str(self.ws_dir), repo_root=REPO_ROOT)

        human = dx_ops.format_doctor_human_summary(rep)
        dumped = json.dumps(rep)
        for leak in ("alice_user", "s3cr3tPassw0rd!", "bob_user", "topSecretToken99"):
            self.assertNotIn(leak, dumped)
            self.assertNotIn(leak, human)
        self.assertIn("***:***", dumped)

    def test_setup_auto_selects_existing_only_when_chrome_present(self) -> None:
        os.environ.pop("AGY_BRIDGE_NO_LAUNCH", None)
        fake_st = _fake_browser_status(
            existing_state="ws_available",
            harness_installed=True,
            harness_alive=True,
            harness_ready=True,
            dtp_exists=True,
        )
        with mock.patch.object(web_relay, "browser_status", return_value=fake_st):
            with mock.patch.object(dx_ops, "_probe_tcp_loopback", return_value=False):
                with mock.patch("subprocess.Popen", side_effect=AssertionError("must never spawn Popen")):
                    res = dx_ops.run_setup(
                        mode="advisory",
                        browser_policy="auto",
                        offline=True,
                        workspace=str(self.ws_dir),
                        cli_root=str(self.bridge_root),
                        repo_root=REPO_ROOT,
                    )

        self.assertEqual(res["status"], "OK")
        self.assertEqual(res["browser_policy"], "existing-only")
        self.assertFalse(res["auto_warm_daemon"])

        cfg_path = guard_ops.guard_config_path()
        self.assertTrue(cfg_path.is_file())
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(cfg["mode"], "advisory")
        self.assertEqual(cfg["browser_policy"], "existing-only")
        self.assertFalse(cfg["auto_warm_daemon"])
        self.assertTrue((self.bridge_root / "00_STATE" / "LEASE.json").is_file())
        self.assertTrue((self.home_dir / guard_ops.PLUGIN_INSTALL_REL / "plugin.json").is_file())
        self.assertTrue((self.home_dir / guard_ops.SKILL_INSTALL_MODERN_REL / "SKILL.md").is_file())
        self.assertEqual(
            res["next_smoke_command"],
            'agy-bridge run "Reply with exactly: BRIDGE_OK"',
        )

    def test_setup_auto_selects_existing_first_when_no_chrome(self) -> None:
        os.environ.pop("AGY_BRIDGE_NO_LAUNCH", None)
        fake_st = _fake_browser_status(existing_state="none", harness_installed=False)
        with mock.patch.object(web_relay, "browser_status", return_value=fake_st):
            with mock.patch.object(dx_ops, "_probe_tcp_loopback", return_value=False):
                with mock.patch("subprocess.Popen", side_effect=AssertionError("must never spawn Popen")):
                    res = dx_ops.run_setup(
                        mode="advisory",
                        browser_policy="auto",
                        offline=True,
                        workspace=str(self.ws_dir),
                        cli_root=str(self.bridge_root),
                        repo_root=REPO_ROOT,
                    )

        self.assertEqual(res["browser_policy"], "existing-first")
        self.assertFalse(res["auto_warm_daemon"])
        cfg = json.loads(guard_ops.guard_config_path().read_text(encoding="utf-8"))
        self.assertEqual(cfg["browser_policy"], "existing-first")
        self.assertFalse(cfg["auto_warm_daemon"])

    def test_setup_auto_darwin_ego_is_a_fallback_not_an_existing_browser(self) -> None:
        os.environ.pop("AGY_BRIDGE_NO_LAUNCH", None)
        with mock.patch.object(dx_ops.autopilot, "DEFAULT_BROWSER_POLICY", "existing-only"), \
             mock.patch.object(web_relay, "is_ego_browser_available", return_value=True), \
             mock.patch.object(dx_ops, "_probe_tcp_loopback", return_value=False), \
             mock.patch.object(web_relay, "browser_status") as status:
            for chrome, policy in ((False, "existing-first"), (True, "existing-only")):
                with self.subTest(chrome=chrome):
                    status.return_value = _fake_browser_status(ego_exec=True, cdp_reachable=chrome)
                    res = dx_ops.run_setup(platform_name="darwin", browser_policy="auto", offline=True,
                                           dry_run=True, hosts="agy", repo_root=REPO_ROOT)
                    self.assertEqual(res["browser_policy"], policy)
                    self.assertIn("ego-browser fallback", res["browser_policy_reason"])
                    self.assertFalse(res["auto_warm_daemon"])

    def test_setup_auto_respects_explicit_no_launch_without_chrome(self) -> None:
        with mock.patch.dict(os.environ, {"AGY_BRIDGE_NO_LAUNCH": "1"}), \
             mock.patch.object(web_relay, "browser_status", return_value=_fake_browser_status(ego_exec=True)), \
             mock.patch.object(dx_ops, "_probe_tcp_loopback", return_value=False), \
             mock.patch.object(dx_ops, "_detect_existing_chrome_or_harness", side_effect=AssertionError):
            for platform in ("darwin", "linux"):
                with self.subTest(platform=platform):
                    res = dx_ops.run_setup(platform_name=platform, offline=True, dry_run=True,
                                           hosts="agy", repo_root=REPO_ROOT)
                    self.assertEqual(res["browser_policy"], "existing-only")
                    self.assertFalse(res["auto_warm_daemon"])

    def test_setup_auto_respects_saved_policy_and_environment(self) -> None:
        os.environ.pop("AGY_BRIDGE_NO_LAUNCH", None)
        cfg = guard_ops.guard_config_path()
        cfg.parent.mkdir(parents=True, exist_ok=True)
        with mock.patch.object(web_relay, "browser_status", return_value=_fake_browser_status(ego_exec=True)), \
             mock.patch.object(dx_ops, "_probe_tcp_loopback", return_value=False), \
             mock.patch.object(dx_ops, "_detect_existing_chrome_or_harness", side_effect=AssertionError):
            for saved, env, policy in (({"browser_policy": "warm-pool"}, "", "warm-pool"),
                                       ({"browser_policy": "warm-pool"}, "existing-first", "existing-first"),
                                       ({"no_launch": True}, "", "existing-only"),
                                       ({"reuse_existing_only": True}, "", "existing-only")):
                with self.subTest(saved=saved, env=env):
                    cfg.write_text(json.dumps(saved), encoding="utf-8")
                    os.environ["AGY_BRIDGE_BROWSER_POLICY"] = env
                    res = dx_ops.run_setup(platform_name="darwin", offline=True, dry_run=True,
                                           hosts="agy", repo_root=REPO_ROOT)
                    self.assertEqual(res["browser_policy"], policy)

    def test_setup_dry_run_and_idempotency(self) -> None:
        fake_st = _fake_browser_status(existing_state="ws_available", dtp_exists=True)
        with mock.patch.object(web_relay, "browser_status", return_value=fake_st):
            with mock.patch.object(dx_ops, "_probe_tcp_loopback", return_value=False):
                dry_res = dx_ops.run_setup(
                    browser_policy="auto",
                    offline=True,
                    dry_run=True,
                    workspace=str(self.ws_dir),
                    cli_root=str(self.bridge_root),
                    repo_root=REPO_ROOT,
                )
                self.assertEqual(dry_res["status"], "DRY_RUN")
                self.assertFalse(guard_ops.guard_config_path().exists())
                self.assertFalse(self.bridge_root.exists())

                first = dx_ops.run_setup(
                    browser_policy="existing-only",
                    offline=True,
                    workspace=str(self.ws_dir),
                    cli_root=str(self.bridge_root),
                    repo_root=REPO_ROOT,
                )
                second = dx_ops.run_setup(
                    browser_policy="existing-only",
                    offline=True,
                    workspace=str(self.ws_dir),
                    cli_root=str(self.bridge_root),
                    repo_root=REPO_ROOT,
                )

        self.assertEqual(first["status"], "OK")
        self.assertEqual(second["status"], "OK")
        actions = [item["action"] for item in second["guard_install"]["links"]]
        self.assertTrue(all(a == "already_linked" for a in actions))

    def test_install_sh_syntax(self) -> None:
        install_sh = REPO_ROOT / "install.sh"
        self.assertTrue(install_sh.is_file())
        proc = subprocess.run(
            ["bash", "-n", str(install_sh)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)

    def test_install_sh_isolated_roundtrip_and_uninstall(self) -> None:
        install_sh = REPO_ROOT / "install.sh"
        sub_env = dict(os.environ)
        sub_env["HOME"] = str(self.home_dir)
        sub_env["AGY_BRIDGE_AUTO_WARM"] = "0"
        sub_env["AGY_BRIDGE_NO_LAUNCH"] = "1"
        sub_env["AGY_GEMINI_BRIDGE_ROOT"] = str(self.bridge_root)

        proc_in = subprocess.run(
            [
                str(install_sh),
                "--prefix",
                str(self.prefix_dir),
                "--offline",
                "--browser-policy",
                "existing-only",
            ],
            env=sub_env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(
            proc_in.returncode,
            0,
            msg=f"stdout:\n{proc_in.stdout}\nstderr:\n{proc_in.stderr}",
        )
        self.assertIn("export PATH=", proc_in.stdout)

        agy_bin = self.prefix_dir / "bin" / "agy-bridge"
        usage_bin = self.prefix_dir / "bin" / "bridge-usage"
        self.assertTrue(agy_bin.is_symlink())
        self.assertTrue(usage_bin.is_symlink())
        self.assertEqual(agy_bin.resolve(), (REPO_ROOT / "bin" / "agy-bridge").resolve())
        self.assertEqual(usage_bin.resolve(), (REPO_ROOT / "bin" / "bridge-usage").resolve())

        cfg_path = self.home_dir / ".config" / "agy-gemini-bridge" / "guard.json"
        self.assertTrue(cfg_path.is_file())
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(cfg["browser_policy"], "existing-only")
        self.assertFalse(cfg["auto_warm_daemon"])

        plugin_dst = self.home_dir / guard_ops.PLUGIN_INSTALL_REL
        skill_dst = self.home_dir / guard_ops.SKILL_INSTALL_MODERN_REL
        self.assertTrue(plugin_dst.is_symlink())
        self.assertTrue(skill_dst.is_symlink())

        # Create user archive file that MUST be preserved by --uninstall.
        archive_keep = self.bridge_root / "03_ARCHIVE" / "keep_me.txt"
        archive_keep.parent.mkdir(parents=True, exist_ok=True)
        archive_keep.write_text("user archive data\n", encoding="utf-8")

        proc_un = subprocess.run(
            [
                str(install_sh),
                "--prefix",
                str(self.prefix_dir),
                "--uninstall",
            ],
            env=sub_env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(
            proc_un.returncode,
            0,
            msg=f"stdout:\n{proc_un.stdout}\nstderr:\n{proc_un.stderr}",
        )
        self.assertFalse(os.path.lexists(agy_bin))
        self.assertFalse(os.path.lexists(usage_bin))
        self.assertFalse(os.path.lexists(plugin_dst))
        self.assertFalse(os.path.lexists(skill_dst))
        self.assertTrue(archive_keep.is_file())
        self.assertTrue(cfg_path.is_file())

    def test_dx_ops_cli_entrypoint_and_with_drive_flag(self) -> None:
        sub_env = dict(os.environ)
        sub_env["HOME"] = str(self.home_dir)
        sub_env["AGY_BRIDGE_AUTO_WARM"] = "0"
        sub_env["AGY_BRIDGE_NO_LAUNCH"] = "1"
        sub_env["AGY_GEMINI_BRIDGE_ROOT"] = str(self.bridge_root)

        proc_json = subprocess.run(
            [sys.executable, "-B", str(REPO_ROOT / "dx_ops.py"), "doctor", "--offline", "--json"],
            env=sub_env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc_json.returncode, 0, msg=proc_json.stderr)
        parsed = json.loads(proc_json.stdout)
        self.assertEqual(parsed["command"], "doctor")
        self.assertTrue(parsed["offline"])

        proc_human = subprocess.run(
            [sys.executable, "-B", str(REPO_ROOT / "dx_ops.py"), "doctor", "--offline"],
            env=sub_env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc_human.returncode, 0, msg=proc_human.stderr)
        self.assertIn("agy-bridge doctor", proc_human.stdout)
        self.assertIn("Next Steps:", proc_human.stdout)

        import bridge  # noqa: E402

        fake_st = _fake_browser_status(existing_state="none", harness_installed=False)
        with mock.patch.object(web_relay, "browser_status", return_value=fake_st):
            with mock.patch.object(dx_ops, "_probe_tcp_loopback", return_value=False):
                with mock.patch.object(bridge, "cmd_init", return_value={"status": "OK"}) as mock_init:
                    dx_ops.run_setup(
                        with_drive=False,
                        offline=True,
                        workspace=str(self.ws_dir),
                        cli_root=str(self.bridge_root),
                        repo_root=REPO_ROOT,
                    )
                    self.assertTrue(mock_init.call_args.args[0].no_sync)
                    mock_init.reset_mock()
                    dx_ops.run_setup(
                        with_drive=True,
                        offline=True,
                        workspace=str(self.ws_dir),
                        cli_root=str(self.bridge_root),
                        repo_root=REPO_ROOT,
                    )
                    self.assertFalse(mock_init.call_args.args[0].no_sync)

    def test_doctor_plugin_version_mismatch_warns(self) -> None:
        plugin_dir = self.home_dir / guard_ops.PLUGIN_INSTALL_REL
        scripts_dir = plugin_dir / "scripts"
        scripts_dir.mkdir(parents=True, exist_ok=True)
        (plugin_dir / "plugin.json").write_text(
            json.dumps({"name": "agy-gemini-bridge", "version": "2.5.0"}),
            encoding="utf-8",
        )
        (plugin_dir / "mcp_config.json").write_text(
            json.dumps({"mcpServers": {"bridge": {"command": "python3"}}}),
            encoding="utf-8",
        )
        (plugin_dir / "hooks.json").write_text(
            json.dumps({"agy-gemini-bridge-guard": {}}),
            encoding="utf-8",
        )
        (scripts_dir / "mcp_server.py").write_text(
            "TOOL_DEFINITIONS = [{'name': n} for n in ('autopilot','run','jobs','usage')]\n",
            encoding="utf-8",
        )

        with mock.patch.object(web_relay, "browser_status", return_value=_fake_browser_status()):
            with mock.patch.object(dx_ops, "_probe_tcp_loopback", return_value=False):
                rep = dx_ops.run_doctor(
                    offline=True,
                    workspace=str(self.ws_dir),
                    repo_root=REPO_ROOT,
                )

        plug = rep["checks_by_id"]["agy_plugin"]
        self.assertEqual(plug["status"], "WARN")
        self.assertTrue(plug["data"]["version_mismatch"])
        self.assertIn("2.5.0", plug["detail"])
        self.assertEqual(plug["remediation"], "./install.sh --force")

    def test_doctor_strictly_read_only_no_cache_or_funnel_writes(self) -> None:
        guard_ops.guard_set_mode("advisory")
        cache_dir = self.home_dir / ".cache" / "agy-guard"
        telem_dir = self.bridge_root.parent / "telemetry"
        self.assertFalse(cache_dir.exists())
        self.assertFalse((telem_dir / "guard_funnel.jsonl").exists())

        with mock.patch.object(web_relay, "browser_status", return_value=_fake_browser_status()):
            with mock.patch.object(dx_ops, "_probe_tcp_loopback", return_value=False):
                rep = dx_ops.run_doctor(
                    offline=True,
                    workspace=str(self.ws_dir),
                    cli_root=str(self.bridge_root),
                    repo_root=REPO_ROOT,
                )

        self.assertEqual(rep["checks_by_id"]["guard_config"]["status"], "PASS")
        self.assertFalse(cache_dir.exists())
        self.assertFalse((telem_dir / "guard_funnel.jsonl").exists())

    def test_setup_dry_run_existing_conflicting_symlink_no_error(self) -> None:
        foreign_dir = self.tmp_path / "foreign_plugin"
        foreign_dir.mkdir(parents=True, exist_ok=True)
        plugin_dst = self.home_dir / guard_ops.PLUGIN_INSTALL_REL
        plugin_dst.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(str(foreign_dir), str(plugin_dst))

        fake_st = _fake_browser_status(existing_state="none", harness_installed=False)
        with mock.patch.object(web_relay, "browser_status", return_value=fake_st):
            with mock.patch.object(dx_ops, "_probe_tcp_loopback", return_value=False):
                res = dx_ops.run_setup(
                    browser_policy="existing-first",
                    offline=True,
                    dry_run=True,
                    force=False,
                    workspace=str(self.ws_dir),
                    cli_root=str(self.bridge_root),
                    repo_root=REPO_ROOT,
                )

        self.assertEqual(res["status"], "OK")
        self.assertTrue(res["dry_run"])
        self.assertTrue(res["would_require_force"])
        self.assertIn("--force", res["force_hint"])
        summary = dx_ops.format_setup_human_summary(res)
        self.assertIn("dry_run_links", summary)
        self.assertIn("backup_and_relink", summary)
        self.assertIn("--force", summary)
        # Ensure dry-run did not overwrite the foreign symlink on disk.
        self.assertEqual(plugin_dst.resolve(), foreign_dir.resolve())

    def test_doctor_next_steps_no_playwright_no_harness(self) -> None:
        fake_st = _fake_browser_status(
            existing_state="none",
            harness_installed=False,
            pw_avail=False,
        )
        with mock.patch.object(web_relay, "browser_status", return_value=fake_st):
            with mock.patch.object(dx_ops, "_probe_tcp_loopback", return_value=False):
                rep = dx_ops.run_doctor(
                    offline=True,
                    workspace=str(self.ws_dir),
                    repo_root=REPO_ROOT,
                )

        rem = rep["checks_by_id"]["browser_channels"]["remediation"]
        self.assertIn("pip install playwright", rem)
        self.assertIn("chrome://inspect/#remote-debugging", rem)
        self.assertIn("agy-bridge browser start", rem)
        self.assertLess(rem.index("pip install playwright"), rem.index("agy-bridge browser start"))

    def test_setup_proactive_sensitivity_and_doctor_reporting(self) -> None:
        fake_st = _fake_browser_status(existing_state="ws_available", dtp_exists=True)
        with mock.patch.object(web_relay, "browser_status", return_value=fake_st):
            with mock.patch.object(dx_ops, "_probe_tcp_loopback", return_value=False):
                res = dx_ops.run_setup(
                    mode="advisory",
                    browser_policy="existing-only",
                    trigger_sensitivity="proactive",
                    offline=True,
                    workspace=str(self.ws_dir),
                    cli_root=str(self.bridge_root),
                    repo_root=REPO_ROOT,
                )

        self.assertEqual(res["version"], "3.5.0")
        self.assertEqual(res["trigger_sensitivity"], "proactive")
        cfg = json.loads(guard_ops.guard_config_path().read_text(encoding="utf-8"))
        self.assertEqual(cfg["trigger_sensitivity"], "proactive")

        setup_human = dx_ops.format_setup_human_summary(res)
        self.assertIn("v3.5.0", setup_human)
        self.assertIn("sensitivity    : proactive", setup_human)
        self.assertIn("sensitivity=proactive", setup_human)

        guard_chk = res["doctor"]["checks_by_id"]["guard_config"]
        self.assertEqual(guard_chk["status"], "PASS")
        self.assertEqual(guard_chk["data"]["trigger_sensitivity"], "proactive")
        self.assertTrue(guard_chk["data"]["trigger_classifier_ready"])
        self.assertIn("sensitivity=proactive", guard_chk["detail"])

        with mock.patch.dict(os.environ, {"AGY_BRIDGE_TRIGGER_SENSITIVITY": "conservative"}):
            with mock.patch.object(web_relay, "browser_status", return_value=fake_st):
                with mock.patch.object(dx_ops, "_probe_tcp_loopback", return_value=False):
                    rep_env = dx_ops.run_doctor(
                        offline=True,
                        workspace=str(self.ws_dir),
                        cli_root=str(self.bridge_root),
                        repo_root=REPO_ROOT,
                    )
        self.assertEqual(rep_env["checks_by_id"]["guard_config"]["data"]["trigger_sensitivity"], "conservative")
        self.assertIn("sensitivity=conservative", rep_env["checks_by_id"]["guard_config"]["detail"])

        with self.assertRaises(dx_ops.DxOpsError):
            dx_ops.run_setup(trigger_sensitivity="ultra-aggressive", offline=True, repo_root=REPO_ROOT)

    def test_no_emoji_or_personal_host_paths_or_cjk_in_dx_deliverables(self) -> None:
        import re

        targets = (
            "dx_ops.py",
            "install.sh",
            "test_dx_ops.py",
            "README.md",
            "CHANGELOG.md",
            "skills/agy-gemini-bridge/SKILL.md",
            "skills/agy-gemini-bridge/references/MANUAL.md",
        )
        home_re = re.compile(r"/(?:home|Users)/[A-Za-z0-9_.-]+")
        pub_re = re.compile(r"/public/[A-Za-z0-9_.-]+")
        for rel in targets:
            text = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertIsNone(home_re.search(text), msg=f"host path leak in {rel}")
            self.assertIsNone(pub_re.search(text), msg=f"host path leak in {rel}")
            for ch in text:
                cp = ord(ch)
                is_emoji = (
                    0x1F300 <= cp <= 0x1FAFF
                    or 0x2600 <= cp <= 0x27BF
                )
                self.assertFalse(is_emoji, msg=f"emoji char {ch!r} in {rel}")
                is_cjk = 0x4E00 <= cp <= 0x9FFF
                self.assertFalse(is_cjk, msg=f"CJK char {ch!r} in English deliverable {rel}")

        self.assertEqual(dx_ops.DX_OPS_VERSION, "3.5.0")
        self.assertRegex((REPO_ROOT / "README.md").read_text(encoding="utf-8"), r"v3\.[0-9]+\.0")
        self.assertRegex((REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8"), r"## \[3\.[0-9]+\.0\] - ")
        self.assertRegex((REPO_ROOT / "skills/agy-gemini-bridge/SKILL.md").read_text(encoding="utf-8"), r"v3\.5\.0")
        self.assertRegex((REPO_ROOT / "skills/agy-gemini-bridge/references/MANUAL.md").read_text(encoding="utf-8"), r"v3\.5\.0")

    def test_setup_and_doctor_support_hybrid_mode(self) -> None:
        fake_st = _fake_browser_status(existing_state="ws_available", dtp_exists=True)
        with mock.patch.object(web_relay, "browser_status", return_value=fake_st):
            with mock.patch.object(dx_ops, "_probe_tcp_loopback", return_value=False):
                res = dx_ops.run_setup(
                    mode="hybrid",
                    browser_policy="existing-only",
                    offline=True,
                    force=True,
                    workspace=str(self.ws_dir),
                    cli_root=str(self.bridge_root),
                    repo_root=REPO_ROOT,
                )

        self.assertEqual(res["status"], "OK")
        self.assertEqual(res["mode"], "hybrid")
        guard_chk = res["doctor"]["checks_by_id"]["guard_config"]
        self.assertEqual(guard_chk["status"], "PASS")
        self.assertEqual(guard_chk["data"]["mode"], "hybrid")
        self.assertTrue(guard_chk["data"]["valid"])
        self.assertFalse(guard_chk["data"]["existing_attached_bg_dispatch"])
        self.assertIn("mode=hybrid", guard_chk["detail"])

    def test_macos_gui_path_and_dual_skill_drift_detection(self) -> None:
        with mock.patch.object(dx_ops.sys, "platform", "darwin"):
            entry = dx_ops._mcp_server_entry(REPO_ROOT)
            self.assertIn("PATH", entry["env"])
            self.assertIn("/opt/homebrew/bin", entry["env"]["PATH"])
            self.assertIn(str(self.home_dir / ".local/bin"), entry["env"]["PATH"])
            hermes_blk = dx_ops._render_hermes_mcp_block(REPO_ROOT)
            self.assertIn("AGY_BRIDGE_REPO_ROOT:", hermes_blk)
            self.assertIn("PATH:", hermes_blk)

        modern = self.home_dir / ".agents/skills/agy-gemini-bridge"
        legacy = self.home_dir / ".gemini/config/skills/agy-gemini-bridge"
        modern.mkdir(parents=True)
        legacy.mkdir(parents=True)
        (modern / "SKILL.md").write_text("# v3.5.0 modern\n", encoding="utf-8")
        (legacy / "SKILL.md").write_text("# v2.9.0 stale\n", encoding="utf-8")
        _, skill_chk, _ = dx_ops._check_plugin_and_skills(REPO_ROOT)
        self.assertEqual(skill_chk["status"], "WARN")
        self.assertTrue(skill_chk["data"]["dual_skill_mount"])
        self.assertTrue(skill_chk["data"]["skill_drift"])

        (legacy / "SKILL.md").write_text("# v3.5.0 modern\n", encoding="utf-8")
        _, skill_chk_ok, _ = dx_ops._check_plugin_and_skills(REPO_ROOT)
        self.assertEqual(skill_chk_ok["status"], "PASS")
        self.assertFalse(skill_chk_ok["data"]["skill_drift"])


if __name__ == "__main__":
    unittest.main()
