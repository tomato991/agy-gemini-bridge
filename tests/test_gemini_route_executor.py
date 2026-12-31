#!/usr/bin/env python3
"""Behavior tests for L4 route_executor and L3/L5/intent connector_guides SSOT."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
EXT_DIR = REPO_ROOT / "integrations" / "gemini_app_ext"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from integrations.gemini_app_ext import route_executor  # noqa: E402


def _completed(argv, returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(list(argv), returncode, stdout=stdout, stderr=stderr)


def _make_executable(directory, name):
    path = Path(directory) / name
    path.write_text("#!/bin/sh\nexit 0\n", encoding="ascii")
    path.chmod(0o755)
    return path


class RouteExecutorDryRunTests(unittest.TestCase):
    def setUp(self):
        self.env_patcher = mock.patch.dict(os.environ, {}, clear=True)
        self.env_patcher.start()
        self.addCleanup(self.env_patcher.stop)

    def test_image_defaults_to_gflow_cli_dry_run(self):
        with mock.patch("subprocess.run") as run_mock:
            res = route_executor.execute_route("image", prompt="a red cube", execute=False)
        self.assertTrue(res["ok"])
        self.assertEqual(res["owner"], "gflow-cli")
        self.assertTrue(res["dry_run"])
        self.assertFalse(res["executed"])
        self.assertIsInstance(res["argv"], list)
        self.assertTrue(all(isinstance(x, str) for x in res["argv"]))
        self.assertEqual(Path(res["argv"][0]).name, "gflow")
        self.assertIn("a red cube", res["argv"])
        run_mock.assert_not_called()

    def test_deep_research_defaults_to_web_relay_dry_run(self):
        with mock.patch("subprocess.run") as run_mock:
            res = route_executor.execute_route("deep-research", prompt="compare models")
        self.assertTrue(res["ok"])
        self.assertEqual(res["owner"], "web_relay")
        self.assertTrue(res["dry_run"])
        self.assertFalse(res["executed"])
        self.assertIsInstance(res["argv"], list)
        self.assertEqual(Path(res["argv"][0]).name, "agy-bridge")
        self.assertIn("deep_research", res["argv"])
        run_mock.assert_not_called()

    def test_gif_refused_gemini_app_owner_no_cross_exec(self):
        for execute_flag in (False, True):
            with self.subTest(execute=execute_flag):
                with mock.patch("subprocess.run") as run_mock:
                    res = route_executor.execute_route("gif", prompt="make a gif", execute=execute_flag)
                self.assertFalse(res["ok"])
                self.assertFalse(res["executed"])
                self.assertEqual(res["owner"], "gemini-app")
                self.assertTrue(res["code"])
                self.assertTrue(res["refused"])
                self.assertEqual(res["argv"], [])
                run_mock.assert_not_called()

    def test_screen_share_skip_blocked(self):
        with mock.patch("subprocess.run") as run_mock:
            res = route_executor.execute_route("screen-share", execute=True)
        self.assertFalse(res["ok"])
        self.assertFalse(res["executed"])
        self.assertEqual(res["owner"], "SKIP")
        self.assertIn("skip", res["code"])
        self.assertEqual(res["argv"], [])
        run_mock.assert_not_called()

    def test_unknown_feature_blocked(self):
        with mock.patch("subprocess.run") as run_mock:
            res = route_executor.execute_route("unknown-xyz", execute=True)
        self.assertFalse(res["ok"])
        self.assertFalse(res["executed"])
        self.assertEqual(res["owner"], "UNKNOWN")
        self.assertIn("unknown", res["code"])
        self.assertEqual(res["argv"], [])
        run_mock.assert_not_called()

    def test_blocked_owner_feature_refused(self):
        with mock.patch("subprocess.run") as run_mock:
            res = route_executor.execute_route("blocked", execute=True)
        self.assertFalse(res["ok"])
        self.assertEqual(res["owner"], "BLOCKED")
        self.assertIn("blocked", res["code"])
        run_mock.assert_not_called()

    def test_explicit_binary_path_allowlist(self):
        with tempfile.TemporaryDirectory() as tmp:
            good = _make_executable(tmp, "gflow")
            res = route_executor.plan_route("image", binary_path=str(Path(tmp) / "not-gflow"))
            self.assertFalse(res["ok"])
            self.assertEqual(res["code"], "binary_path_rejected")
            ok_res = route_executor.plan_route("image", binary_path=str(good))
            self.assertTrue(ok_res["ok"])
            self.assertEqual(ok_res["argv"][0], str(good))

    def test_explicit_binary_path_rejects_missing_nonexec_dir_and_broken_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "gflow"
            nonexec = Path(tmp) / "agy-bridge"
            nonexec.write_text("#!/bin/sh\n", encoding="ascii")
            nonexec.chmod(0o644)
            as_dir = Path(tmp) / "dir"
            (as_dir / "gflow").mkdir(parents=True)
            broken_dir = Path(tmp) / "broken"
            broken_dir.mkdir()
            broken = broken_dir / "gflow"
            broken.symlink_to(Path(tmp) / "does-not-exist")

            for candidate, feature in (
                (missing, "image"),
                (nonexec, "deep-research"),
                (as_dir / "gflow", "image"),
                (broken, "image"),
            ):
                with self.subTest(path=str(candidate)):
                    res = route_executor.plan_route(feature, binary_path=str(candidate))
                    self.assertFalse(res["ok"])
                    self.assertEqual(res["code"], "binary_path_rejected")
                    runner = mock.Mock()
                    exec_res = route_executor.execute_route(
                        feature, execute=True, binary_path=str(candidate), runner=runner
                    )
                    self.assertFalse(exec_res["ok"])
                    self.assertFalse(exec_res["executed"])
                    self.assertEqual(exec_res["attempts"], 0)
                    runner.assert_not_called()

    def test_refused_routes_report_not_executed_zero_attempts(self):
        for feature in ("gif", "screen-share", "unknown-xyz", "blocked"):
            for execute_flag in (False, True):
                with self.subTest(feature=feature, execute=execute_flag):
                    res = route_executor.execute_route(feature, execute=execute_flag)
                    self.assertFalse(res["ok"])
                    self.assertTrue(res["refused"])
                    self.assertFalse(res["executed"])
                    self.assertEqual(res["attempts"], 0)
                    self.assertEqual(res["dry_run"], not execute_flag)


class RouteExecutorExecTests(unittest.TestCase):
    def setUp(self):
        self.env_patcher = mock.patch.dict(os.environ, {}, clear=True)
        self.env_patcher.start()
        self.addCleanup(self.env_patcher.stop)

    def test_exec_with_airgap_flag_fails_closed(self):
        runner = mock.Mock()
        res = route_executor.execute_route("deep-research", prompt="hi", execute=True, airgap=True, runner=runner)
        self.assertFalse(res["ok"])
        self.assertFalse(res["executed"])
        self.assertIn("airgap", res["code"])
        runner.assert_not_called()

    def test_exec_with_airgap_env_fails_closed(self):
        runner = mock.Mock()
        with mock.patch.dict(os.environ, {"AGY_AIRGAP": "1"}, clear=False):
            res = route_executor.execute_route("image", prompt="hi", execute=True, runner=runner)
        self.assertFalse(res["ok"])
        self.assertFalse(res["executed"])
        self.assertIn("airgap", res["code"])
        runner.assert_not_called()

    def test_exec_invokes_runner_once_with_shell_false_no_fallback(self):
        cases = (
            ("image", "gflow"),
            ("deep-research", "agy-bridge"),
        )
        for feature, bin_name in cases:
            with self.subTest(feature=feature):
                runner = mock.Mock(return_value=_completed([], 0, stdout="ok"))
                res = route_executor.execute_route(
                    feature,
                    prompt="safe prompt",
                    execute=True,
                    runner=runner,
                    which=lambda name: None,
                )
                self.assertTrue(res["ok"])
                self.assertTrue(res["executed"])
                self.assertFalse(res["dry_run"])
                self.assertEqual(runner.call_count, 1)
                call_args, call_kwargs = runner.call_args
                self.assertIsInstance(call_args[0], list)
                self.assertEqual(call_args[0][0], bin_name)
                self.assertIs(call_kwargs["shell"], False)
                self.assertFalse(res["fallback"])
                self.assertEqual(res["attempts"], 1)

    def test_exec_failure_never_falls_back_to_other_channel(self):
        runner = mock.Mock(return_value=_completed([], 1, stderr="boom"))
        res = route_executor.execute_route(
            "deep-research", prompt="q", execute=True, runner=runner, which=lambda name: None
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "exec_failed")
        self.assertEqual(runner.call_count, 1)
        self.assertFalse(res["fallback"])

    def test_quota_signals_stop_cleanly_without_retry(self):
        signals = ("429 Too Many Requests", "quota exceeded", "Rate Limit hit", "credits exhausted")
        for text in signals:
            with self.subTest(signal=text):
                runner = mock.Mock(return_value=_completed([], 1, stderr=text))
                res = route_executor.execute_route(
                    "image", prompt="draw", execute=True, runner=runner, which=lambda name: None
                )
                self.assertFalse(res["ok"])
                self.assertEqual(res["code"], "quota_exhausted")
                self.assertTrue(res["quota_limited"])
                self.assertTrue(res["fail_closed"])
                self.assertFalse(res["retried"])
                self.assertFalse(res["fallback"])
                self.assertEqual(res["attempts"], 1)
                self.assertEqual(runner.call_count, 1)

    def test_runner_oserror_fails_closed_without_retry(self):
        runner = mock.Mock(side_effect=FileNotFoundError("no such binary"))
        res = route_executor.execute_route("image", prompt="x", execute=True, runner=runner)
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "exec_os_error")
        self.assertFalse(res["executed"])
        self.assertEqual(res["attempts"], 1)
        self.assertFalse(res["retried"])
        self.assertFalse(res["fallback"])
        self.assertEqual(runner.call_count, 1)

    def test_env_and_cwd_forwarded_to_runner(self):
        runner = mock.Mock(return_value=_completed([], 0, stdout="ok"))
        custom_env = {"PATH": "/usr/bin", "CUSTOM_FLAG": "1"}
        with tempfile.TemporaryDirectory() as tmp:
            res = route_executor.execute_route(
                "image",
                prompt="env check",
                execute=True,
                runner=runner,
                which=lambda name: None,
                env=custom_env,
                cwd=tmp,
            )
        self.assertTrue(res["ok"])
        self.assertEqual(runner.call_count, 1)
        kwargs = runner.call_args.kwargs
        self.assertEqual(kwargs["env"], custom_env)
        self.assertEqual(kwargs["cwd"], tmp)

    def test_runner_timeout_reports_attempts_and_no_retry(self):
        runner = mock.Mock(side_effect=subprocess.TimeoutExpired(["gflow"], 5))
        res = route_executor.execute_route(
            "image", prompt="slow", execute=True, runner=runner, timeout=5
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "exec_timeout")
        self.assertEqual(res["attempts"], 1)
        self.assertFalse(res["retried"])
        self.assertIsNone(res["returncode"])
        self.assertFalse(res["fallback"])
        self.assertEqual(runner.call_count, 1)


class RouteExecutorCliTests(unittest.TestCase):
    def setUp(self):
        self.env_patcher = mock.patch.dict(os.environ, {}, clear=True)
        self.env_patcher.start()
        self.addCleanup(self.env_patcher.stop)

    def _run_cli(self, argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = route_executor.main(argv)
        return rc, buf.getvalue()

    def test_cli_dry_run_json(self):
        with mock.patch("subprocess.run") as run_mock:
            rc, out = self._run_cli(["--feature", "image", "--prompt", "sunset", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertTrue(data["ok"])
        self.assertEqual(data["owner"], "gflow-cli")
        self.assertTrue(data["dry_run"])
        self.assertFalse(data["executed"])
        run_mock.assert_not_called()

    def test_cli_exec_json_with_mocked_subprocess(self):
        fake = _completed(["x"], 0, stdout="done")
        with mock.patch("shutil.which", return_value=None):
            with mock.patch("subprocess.run", return_value=fake) as run_mock:
                rc, out = self._run_cli(["--feature", "deep-research", "--prompt", "topic", "--exec", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertTrue(data["ok"])
        self.assertTrue(data["executed"])
        self.assertFalse(data["dry_run"])
        self.assertEqual(run_mock.call_count, 1)
        self.assertIs(run_mock.call_args.kwargs["shell"], False)

    def test_cli_airgap_exec_returns_nonzero_and_json_ok_false(self):
        with mock.patch("subprocess.run") as run_mock:
            rc, out = self._run_cli(["--feature", "image", "--exec", "--airgap", "--json"])
        self.assertNotEqual(rc, 0)
        data = json.loads(out)
        self.assertFalse(data["ok"])
        self.assertFalse(data["executed"])
        self.assertIn("airgap", data["code"])
        run_mock.assert_not_called()

    def test_cli_refusal_returns_nonzero(self):
        for feat in ("gif", "screen-share", "unknown-xyz"):
            with self.subTest(feature=feat):
                with mock.patch("subprocess.run") as run_mock:
                    rc, out = self._run_cli(["--feature", feat, "--exec", "--json"])
                self.assertEqual(rc, 1)
                self.assertFalse(json.loads(out)["ok"])
                run_mock.assert_not_called()


class RouteExecutorPr99FixTests(unittest.TestCase):
    def setUp(self):
        self.env_patcher = mock.patch.dict(os.environ, {}, clear=True)
        self.env_patcher.start()
        self.addCleanup(self.env_patcher.stop)
        self.home_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.home_tmp.cleanup)
        self.home = Path(self.home_tmp.name)
        self.env_patcher2 = mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=False)
        self.env_patcher2.start()
        self.addCleanup(self.env_patcher2.stop)

    def _write_guard(self, data):
        cfg_dir = self.home / ".config" / "agy-gemini-bridge"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        guard_file = cfg_dir / "guard.json"
        guard_file.write_text(json.dumps(data), encoding="utf-8")
        return guard_file

    def test_gem_and_gems_planner_only_without_valid_gem_url(self):
        for feature in ("gem", "gems"):
            for execute_flag in (False, True):
                with self.subTest(feature=feature, execute=execute_flag):
                    runner = mock.Mock()
                    res = route_executor.execute_route(
                        feature, prompt="review my code", execute=execute_flag, runner=runner
                    )
                    self.assertFalse(res["ok"])
                    self.assertEqual(res["code"], "planner_only_missing_gem_url")
                    self.assertFalse(res["executed"])
                    self.assertEqual(res["argv"], [])
                    self.assertEqual(res["attempts"], 0)
                    runner.assert_not_called()

    def test_gem_with_explicit_valid_gem_url_builds_canonical_argv(self):
        url = "https://gemini.google.com/gem/example123"
        runner = mock.Mock(return_value=_completed([], 0, stdout="gem reply"))
        res = route_executor.execute_route(
            "gem",
            prompt="review my code",
            execute=True,
            runner=runner,
            which=lambda name: None,
            gem_url=url,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["argv"], [
            "agy-bridge", "run", "--no-cache", "--mode", "ego-browser",
            "--gem-url", url, "review my code",
        ])
        self.assertNotIn("gems", res["argv"])
        self.assertEqual(runner.call_count, 1)

        bad = route_executor.execute_route(
            "gems", prompt="x", execute=True, gem_url="not-a-valid-url", runner=runner
        )
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["code"], "invalid_gem_url")
        self.assertEqual(runner.call_count, 1)

    def test_ordinary_chat_urls_rejected_before_spawning_bridge(self):
        bad_urls = (
            "https://gemini.google.com/app",
            "https://gemini.google.com/app/conv123",
            "https://gemini.google.com/u/3/app",
            "https://gemini.google.com/u/3/app/conv99",
            "https://gemini.google.com/",
            "https://gemini.google.com/gem/",
            "http://gemini.google.com/gem/example123",
            "https://evil.example.com/gem/example123",
            "https://gemini.google.com.evil.example.com/gem/example123",
            "https://www.gemini.google.com/gem/example123",
            "https://user@gemini.google.com/gem/example123",
            "https://gemini.google.com:443/gem/example123",
            "https://gemini.google.com/app?usp=sharing",
            "https://gemini.google.com/app#frag",
        )
        for feature in ("gem", "gems"):
            for bad_url in bad_urls:
                with self.subTest(feature=feature, gem_url=bad_url):
                    runner = mock.Mock(return_value=_completed([], 0, stdout="should not run"))
                    for execute_flag in (False, True):
                        res = route_executor.execute_route(
                            feature, prompt="hello", execute=execute_flag,
                            runner=runner, gem_url=bad_url,
                        )
                        self.assertFalse(res["ok"])
                        self.assertEqual(res["code"], "invalid_gem_url")
                        self.assertFalse(res["executed"])
                        self.assertEqual(res["argv"], [])
                        self.assertEqual(res["attempts"], 0)
                    runner.assert_not_called()

    def test_gem_requests_disable_cache_and_require_browser_mode_never_bundle(self):
        for feature in ("gem", "gems"):
            for url in (
                "https://gemini.google.com/gem/example123",
                "https://gemini.google.com/u/1/gem/mygem",
                "https://gemini.google.com/gem/AbC_9-0/edit",
            ):
                with self.subTest(feature=feature, gem_url=url):
                    runner = mock.Mock(return_value=_completed([], 0, stdout="gem reply"))
                    res = route_executor.execute_route(
                        feature, prompt="review", execute=True,
                        runner=runner, which=lambda name: None, gem_url=url,
                    )
                    self.assertTrue(res["ok"])
                    self.assertTrue(res["executed"])
                    argv = res["argv"]
                    self.assertIn("--no-cache", argv)
                    self.assertIn("--mode", argv)
                    self.assertEqual(argv[argv.index("--mode") + 1], "ego-browser")
                    self.assertNotIn("bundle", argv)
                    self.assertEqual(argv[argv.index("--gem-url") + 1], url)
                    called_argv = runner.call_args.args[0]
                    self.assertEqual(called_argv, argv)

    def test_gem_url_query_and_fragment_immediately_after_id_accepted(self):
        for url in (
            "https://gemini.google.com/gem/example123?usp=sharing",
            "https://gemini.google.com/gem/example123#frag",
            "https://gemini.google.com/gem/example123?usp=sharing#frag",
            "https://gemini.google.com/u/2/gem/AbC_9-0?usp=sharing",
            "https://gemini.google.com/gem/example123/edit?usp=sharing#frag",
        ):
            for feature in ("gem", "gems"):
                with self.subTest(feature=feature, gem_url=url):
                    res = route_executor.plan_route(feature, prompt="hello", gem_url=url)
                    self.assertTrue(res["ok"])
                    self.assertEqual(res["code"], "planned")
                    self.assertEqual(res["argv"][res["argv"].index("--gem-url") + 1], url)
                    self.assertEqual(
                        res["argv"][res["argv"].index("--mode") + 1], "ego-browser"
                    )

    def test_wrong_host_gem_links_rejected_even_with_query_or_fragment(self):
        for url in (
            "https://evil.example.com/gem/example123?usp=sharing",
            "https://gemini.google.com.evil.example.com/gem/example123?usp=sharing",
            "https://gemini.google.com.evil.example.com/gem/example123#frag",
            "http://gemini.google.com/gem/example123?usp=sharing",
        ):
            with self.subTest(gem_url=url):
                res = route_executor.plan_route("gem", prompt="hello", gem_url=url)
                self.assertFalse(res["ok"])
                self.assertEqual(res["code"], "invalid_gem_url")
                self.assertEqual(res["argv"], [])

    def test_gem_existing_only_browser_policy_selects_cdp_mode(self):
        guard_file = self._write_guard({"browser_policy": "existing-only"})
        before = guard_file.read_text(encoding="utf-8")
        for feature in ("gem", "gems"):
            with self.subTest(feature=feature):
                runner = mock.Mock(return_value=_completed([], 0, stdout="gem reply"))
                res = route_executor.execute_route(
                    feature, prompt="review", execute=True,
                    runner=runner, which=lambda name: None,
                    gem_url="https://gemini.google.com/gem/example123?usp=sharing",
                )
                self.assertTrue(res["ok"])
                argv = res["argv"]
                self.assertEqual(argv[argv.index("--mode") + 1], "cdp")
                self.assertIn("--no-cache", argv)
                self.assertNotIn("ego-browser", argv)
                self.assertNotIn("bundle", argv)
                self.assertNotIn("gems", argv)
                self.assertEqual(runner.call_args.args[0], argv)
        self.assertEqual(guard_file.read_text(encoding="utf-8"), before)

        # Explicit env mapping works for dry-run planning too.
        plan = route_executor.plan_route(
            "gem", prompt="x", gem_url="https://gemini.google.com/gem/abc",
            env={"HOME": str(self.home)},
        )
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["argv"][plan["argv"].index("--mode") + 1], "cdp")

        # Non-existing-only policies keep ego-browser.
        for policy in ("existing-first", "warm-pool"):
            self._write_guard({"browser_policy": policy})
            other = route_executor.plan_route(
                "gem", prompt="x", gem_url="https://gemini.google.com/gem/abc"
            )
            self.assertEqual(other["argv"][other["argv"].index("--mode") + 1], "ego-browser")

    def test_scheduled_planner_only_never_passes_prompt_as_action(self):
        for feature in ("scheduled", "schedule"):
            with self.subTest(feature=feature):
                runner = mock.Mock()
                res = route_executor.execute_route(
                    feature, prompt="run daily summary", execute=True, runner=runner
                )
                self.assertFalse(res["ok"])
                self.assertEqual(res["code"], "planner_only_structured_action_required")
                self.assertFalse(res["executed"])
                self.assertEqual(res["argv"], [])
                runner.assert_not_called()

    def test_tts_and_audio_planner_only_never_invoke_t2i(self):
        for feature in ("tts", "audio"):
            with self.subTest(feature=feature):
                runner = mock.Mock()
                res = route_executor.execute_route(
                    feature, prompt="read this aloud", execute=True, runner=runner
                )
                self.assertFalse(res["ok"])
                self.assertEqual(res["code"], "planner_only_tts_command")
                self.assertIn("gflow-cli TTS workflow", res["hint"])
                self.assertNotIn("t2i", res["argv"])
                self.assertEqual(res["argv"], [])
                runner.assert_not_called()

    def test_deep_research_660s_budget_default_and_overrides(self):
        runner = mock.Mock(return_value=_completed([], 0, stdout="done"))
        res_dr = route_executor.execute_route(
            "deep-research", prompt="topic", execute=True, runner=runner, which=lambda name: None
        )
        self.assertTrue(res_dr["ok"])
        self.assertEqual(runner.call_args.kwargs["timeout"], 660.0)
        self.assertEqual(res_dr["timeout_sec"], 660.0)

        res_img = route_executor.execute_route(
            "image", prompt="cube", execute=True, runner=runner, which=lambda name: None
        )
        self.assertTrue(res_img["ok"])
        self.assertEqual(runner.call_args.kwargs["timeout"], 300.0)

        res_ov = route_executor.execute_route(
            "deep-research", prompt="topic", execute=True, runner=runner, timeout_sec=42.0
        )
        self.assertTrue(res_ov["ok"])
        self.assertEqual(runner.call_args.kwargs["timeout"], 42.0)

        res_legacy = route_executor.execute_route(
            "deep-research", prompt="topic", execute=True, runner=runner, timeout=55.0
        )
        self.assertEqual(runner.call_args.kwargs["timeout"], 55.0)
        self.assertEqual(res_legacy["timeout_sec"], 55.0)

    def test_cli_timeout_and_gem_url_options_forwarded(self):
        fake = _completed(["x"], 0, stdout="ok")
        with mock.patch("shutil.which", return_value=None):
            with mock.patch("subprocess.run", return_value=fake) as run_mock:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = route_executor.main([
                        "--feature", "deep-research",
                        "--prompt", "topic",
                        "--timeout", "725",
                        "--exec",
                        "--json",
                    ])
        self.assertEqual(rc, 0)
        self.assertEqual(run_mock.call_args.kwargs["timeout"], 725.0)

        url = "https://gemini.google.com/gem/abc"
        with mock.patch("shutil.which", return_value=None):
            with mock.patch("subprocess.run", return_value=fake) as run_mock:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = route_executor.main([
                        "--feature", "gem",
                        "--prompt", "hello",
                        "--gem-url", url,
                        "--exec",
                        "--json",
                    ])
        self.assertEqual(rc, 0)
        self.assertIn("--gem-url", run_mock.call_args.args[0])
        self.assertIn(url, run_mock.call_args.args[0])

    def test_rc0_prose_mentioning_quota_succeeds_and_rc1_stdout_quota_flagged(self):
        ok_runner = mock.Mock(return_value=_completed(
            [], 0, stdout="Your API quota and 429 budget usage are healthy", stderr=""
        ))
        res = route_executor.execute_route("image", prompt="draw", execute=True, runner=ok_runner)
        self.assertTrue(res["ok"])
        self.assertEqual(res["code"], "executed")
        self.assertFalse(res.get("quota_limited", False))

        fail_runner = mock.Mock(return_value=_completed([], 1, stdout="quota exceeded on account", stderr=""))
        fail_res = route_executor.execute_route("image", prompt="draw", execute=True, runner=fail_runner)
        self.assertFalse(fail_res["ok"])
        self.assertEqual(fail_res["code"], "quota_exhausted")

    def test_web_relay_retry_telemetry_reports_bridge_failover_honestly(self):
        ok_runner = mock.Mock(return_value=_completed([], 0, stdout="answer"))
        res_ok = route_executor.execute_route("deep-research", prompt="q", execute=True, runner=ok_runner)
        self.assertTrue(res_ok["ok"])
        self.assertIsNone(res_ok["retried"])
        self.assertEqual(res_ok["child_retry_policy"], "bridge_account_failover")

        err_runner = mock.Mock(return_value=_completed([], 1, stderr="upstream error"))
        res_err = route_executor.execute_route("deep-research", prompt="q", execute=True, runner=err_runner)
        self.assertFalse(res_err["ok"])
        self.assertEqual(res_err["code"], "exec_failed")
        self.assertIsNone(res_err["retried"])
        self.assertEqual(res_err["child_retry_policy"], "bridge_account_failover")

        to_runner = mock.Mock(side_effect=subprocess.TimeoutExpired(["agy-bridge"], 660))
        res_to = route_executor.execute_route("deep-research", prompt="q", execute=True, runner=to_runner)
        self.assertEqual(res_to["code"], "exec_timeout")
        self.assertIsNone(res_to["retried"])
        self.assertEqual(res_to["child_retry_policy"], "bridge_account_failover")

        gflow_runner = mock.Mock(return_value=_completed([], 0, stdout="ok"))
        res_gf = route_executor.execute_route("image", prompt="x", execute=True, runner=gflow_runner)
        self.assertIs(res_gf["retried"], False)

        pre_block_runner = mock.Mock()
        res_block = route_executor.execute_route(
            "deep-research", prompt="q", execute=True, airgap=True, runner=pre_block_runner
        )
        self.assertIs(res_block["retried"], False)
        pre_block_runner.assert_not_called()

    def test_repo_airgap_true_policy_blocks_image_and_malformed_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            pol = Path(tmp) / ".agy-bridge-policy.toml"
            pol.write_text("airgap = true\n", encoding="utf-8")
            runner = mock.Mock()
            res = route_executor.execute_route(
                "image", prompt="draw", execute=True, cwd=tmp, runner=runner
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["code"], "airgap_blocked")
            self.assertTrue(res["airgap"])
            self.assertFalse(res["executed"])
            runner.assert_not_called()

            pol.write_text("airgap = false\n", encoding="utf-8")
            ok_runner = mock.Mock(return_value=_completed([], 0, stdout="ok"))
            ok_res = route_executor.execute_route(
                "image", prompt="draw", execute=True, cwd=tmp, runner=ok_runner
            )
            self.assertTrue(ok_res["ok"])
            self.assertFalse(ok_res["airgap"])
            self.assertEqual(ok_runner.call_count, 1)

            for bad_text in ("airgap = maybe\n", "airgap = 'yes'\n", "[[[unclosed\n"):
                with self.subTest(bad_text=bad_text):
                    pol.write_text(bad_text, encoding="utf-8")
                    bad_runner = mock.Mock()
                    bad_res = route_executor.execute_route(
                        "image", prompt="draw", execute=True, cwd=tmp, runner=bad_runner
                    )
                    self.assertFalse(bad_res["ok"])
                    self.assertEqual(bad_res["code"], "policy_invalid")
                    self.assertFalse(bad_res["executed"])
                    bad_runner.assert_not_called()

            pol.unlink()
            target = Path(tmp) / "external-policy.toml"
            target.write_text("airgap = false\n", encoding="utf-8")
            pol.symlink_to(target)
            link_runner = mock.Mock()
            link_res = route_executor.execute_route(
                "image", prompt="draw", execute=True, cwd=tmp, runner=link_runner
            )
            self.assertFalse(link_res["ok"])
            self.assertEqual(link_res["code"], "policy_invalid")
            link_runner.assert_not_called()


class ConnectorGuidesSsotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.caps = json.loads((EXT_DIR / "capabilities.json").read_text(encoding="utf-8"))
        cls.doc = json.loads((EXT_DIR / "connector_guides.json").read_text(encoding="utf-8"))
        cls.guides = cls.doc["guides"]
        cls.by_id = {g["id"]: g for g in cls.guides}

    def test_expected_entries_present_with_matching_status(self):
        cap_entries = {c["id"]: c for c in self.caps["capabilities"]}
        expected_ids = {
            c["id"]
            for c in self.caps["capabilities"]
            if c.get("layer") in (3, 5) or c.get("kind") == "app_intent"
        }
        self.assertEqual(len(self.guides), len(self.by_id), "duplicate guide IDs")
        self.assertEqual(set(self.by_id), expected_ids)
        for gid in sorted(expected_ids):
            with self.subTest(id=gid):
                cap = cap_entries[gid]
                guide = self.by_id[gid]
                self.assertEqual(guide["status"], cap["status"])
                self.assertIs(guide["auto_enable"], False)
                self.assertTrue(guide["setup_surface"])
                self.assertIsInstance(guide["consent_required"], bool)
                self.assertTrue(guide["security_notes"])
                self.assertIsInstance(guide["human_verification_steps"], list)
                self.assertTrue(guide["human_verification_steps"])

    def test_specific_counts_and_named_groups(self):
        l3_ids = [c["id"] for c in self.caps["capabilities"] if c.get("layer") == 3]
        self.assertEqual(len(l3_ids), 13)
        for cid in l3_ids:
            self.assertIn(cid, self.by_id)
        self.assertIn("mcp.inbound.pilot", self.by_id)
        self.assertEqual(len([g for g in self.guides if g.get("kind") == "google_pack"]), 3)
        self.assertEqual(len([g for g in self.guides if g.get("kind") == "mcp_connector"]), 9)

        intent_names = {g.get("intent_name") for g in self.guides if g.get("kind") == "app_intent"}
        self.assertEqual(
            intent_names,
            {"AskGeminiIntent", "ConversationsNeedingAttentionIntent", "OpenConversationIntent"},
        )

        l5 = [c for c in self.caps["capabilities"] if c.get("layer") == 5]
        unknown_l5 = [c["id"] for c in l5 if c["status"] == "UNKNOWN"]
        blocked_l5 = [c["id"] for c in l5 if c["status"] == "BLOCKED"]
        self.assertEqual(len(unknown_l5), 5)
        self.assertEqual(len(blocked_l5), 8)
        for gid in unknown_l5 + blocked_l5:
            self.assertTrue(self.by_id[gid].get("blocked_reason"))
            self.assertIs(self.by_id[gid]["auto_enable"], False)


if __name__ == "__main__":
    unittest.main()
