#!/usr/bin/env python3
"""Unit tests for guard_ops.py (Route C: observability & operations)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

import analytics  # noqa: E402
import guard_ops  # noqa: E402


class GuardOpsTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name).resolve()
        self.home_dir = self.tmp_path / "home"
        self.home_dir.mkdir(parents=True, exist_ok=True)
        self.ws_one = self.tmp_path / "ws_one"
        self.ws_two = self.tmp_path / "ws_two"
        self.ws_one.mkdir(parents=True, exist_ok=True)
        self.ws_two.mkdir(parents=True, exist_ok=True)

        self._clean_env = {
            k: v
            for k, v in os.environ.items()
            if k
            not in (
                "AGY_GEMINI_BRIDGE_ROOT",
                "AGY_BRIDGE_ROOT",
                "AGY_BRIDGE_TELEMETRY_DIR",
                "AGY_BRIDGE_GUARD_MODE",
                "AGY_GUARD_FUNNEL_MAX_BYTES",
                "AGY_BRIDGE_AUTO_WARM",
                "AGY_BRIDGE_BROWSER_POLICY",
                "AGY_BRIDGE_NO_LAUNCH",
                "AGY_BRIDGE_RELAY_SOCK",
                "AGY_BRIDGE_JOBS_DIR",
            )
        }
        self._clean_env["HOME"] = str(self.home_dir)
        self._clean_env["AGY_BRIDGE_AUTO_WARM"] = "0"
        self._clean_env["AGY_BRIDGE_BROWSER_POLICY"] = "existing-only"
        self._clean_env["AGY_BRIDGE_RELAY_SOCK"] = str(self.tmp_path / "relay.sock")
        self._clean_env["AGY_BRIDGE_JOBS_DIR"] = str(self.tmp_path / "jobs")
        self._env_patch = mock.patch.dict(os.environ, self._clean_env, clear=True)
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_inspect_bridge_paths_priority_and_conflict(self) -> None:
        # 1. Default
        p_default = guard_ops.inspect_bridge_paths()
        expected_default_root = (
            self.home_dir / ".local" / "share" / "agy-gemini-bridge" / "bridge_work"
        ).resolve()
        self.assertEqual(p_default["resolved_root"], str(expected_default_root))
        self.assertEqual(p_default["root_source"], "default")
        self.assertEqual(
            p_default["telemetry_dir"],
            str(expected_default_root.parent / "telemetry"),
        )
        self.assertIsNone(p_default["conflict_warning"])

        # 2. Legacy AGY_BRIDGE_ROOT
        legacy_root = self.tmp_path / "legacy_wrap" / "bridge_work"
        with mock.patch.dict(os.environ, {"AGY_BRIDGE_ROOT": str(legacy_root)}):
            p_leg = guard_ops.inspect_bridge_paths()
            self.assertEqual(p_leg["resolved_root"], str(legacy_root.resolve()))
            self.assertEqual(p_leg["root_source"], "env:AGY_BRIDGE_ROOT")
            self.assertEqual(
                p_leg["telemetry_dir"],
                str(legacy_root.resolve().parent / "telemetry"),
            )
            self.assertEqual(
                Path(p_leg["telemetry_dir"]),
                analytics.resolve_telemetry_dir(Path(p_leg["resolved_root"])),
            )
            self.assertIsNone(p_leg["conflict_warning"])

        # 3. Conflict when AGY_GEMINI_BRIDGE_ROOT != AGY_BRIDGE_ROOT
        canon_root = self.tmp_path / "canon_wrap" / "bridge_work"
        with mock.patch.dict(
            os.environ,
            {
                "AGY_GEMINI_BRIDGE_ROOT": str(canon_root),
                "AGY_BRIDGE_ROOT": str(legacy_root),
            },
        ):
            p_conf = guard_ops.inspect_bridge_paths()
            self.assertEqual(p_conf["resolved_root"], str(canon_root.resolve()))
            self.assertEqual(p_conf["root_source"], "env:AGY_GEMINI_BRIDGE_ROOT")
            self.assertEqual(
                p_conf["telemetry_dir"],
                str(canon_root.resolve().parent / "telemetry"),
            )
            self.assertIsNotNone(p_conf["conflict_warning"])

        # 4. No conflict when both resolve to the same path
        link_root = self.tmp_path / "canon_link"
        link_root.symlink_to(canon_root)
        with mock.patch.dict(
            os.environ,
            {
                "AGY_GEMINI_BRIDGE_ROOT": str(canon_root),
                "AGY_BRIDGE_ROOT": str(link_root),
            },
        ):
            p_same = guard_ops.inspect_bridge_paths()
            self.assertIsNone(p_same["conflict_warning"])

        # 5. CLI root + AGY_BRIDGE_TELEMETRY_DIR override
        cli_root = self.tmp_path / "cli_wrap" / "bridge_work"
        custom_telem = self.tmp_path / "override_telemetry"
        with mock.patch.dict(
            os.environ,
            {
                "AGY_GEMINI_BRIDGE_ROOT": str(canon_root),
                "AGY_BRIDGE_TELEMETRY_DIR": str(custom_telem),
            },
        ):
            p_cli = guard_ops.inspect_bridge_paths(cli_root=str(cli_root))
            self.assertEqual(p_cli["resolved_root"], str(cli_root.resolve()))
            self.assertEqual(p_cli["root_source"], "cli")
            self.assertEqual(p_cli["telemetry_dir"], str(custom_telem.resolve()))
            self.assertEqual(p_cli["telemetry_source"], "env:AGY_BRIDGE_TELEMETRY_DIR")

    def test_compute_workspace_hash_matches_agy_guard_contract(self) -> None:
        ws_link = self.tmp_path / "ws_one_link"
        ws_link.symlink_to(self.ws_one)
        expected = hashlib.sha256(
            os.path.realpath(str(self.ws_one)).encode("utf-8")
        ).hexdigest()[:12]
        self.assertEqual(guard_ops.compute_workspace_hash(str(self.ws_one)), expected)
        self.assertEqual(guard_ops.compute_workspace_hash(str(ws_link)), expected)

    def test_guard_status_snapshots_rotation_and_corrupted_config(self) -> None:
        custom_root = self.tmp_path / "custom" / "bridge_work"
        telem_dir = custom_root.parent / "telemetry"
        telem_dir.mkdir(parents=True, exist_ok=True)

        # Create active + .1 + .2 funnel files
        (telem_dir / "guard_funnel.jsonl").write_bytes(b'{"a":1}\n')
        (telem_dir / "guard_funnel.jsonl.1").write_bytes(b"12345")
        (telem_dir / "guard_funnel.jsonl.2").write_bytes(b"123")

        # Create fresh snapshot for ws_one and expired snapshot for ws_two
        cache_dir = self.home_dir / ".cache" / "agy-guard"
        cache_dir.mkdir(parents=True, exist_ok=True)
        h1 = guard_ops.compute_workspace_hash(str(self.ws_one))
        h2 = guard_ops.compute_workspace_hash(str(self.ws_two))
        now = time.time()
        (cache_dir / f"env_{h1}.json").write_text(
            json.dumps(
                {
                    "created_at": now - 10,
                    "ttl_s": 120,
                    "ts_utc": "2026-12-02T12:00:00Z",
                    "platform": "agy",
                    "devtools_active_port": {
                        "present": True,
                        "valid": True,
                        "reachable": True,
                        "port": 9222,
                    },
                    "browser_harness": {
                        "installed": True,
                        "running": True,
                        "ipc_present": True,
                    },
                    "rclone_available": True,
                    "local_llm_11435": False,
                }
            ),
            encoding="utf-8",
        )
        (cache_dir / f"env_{h2}.json").write_text(
            json.dumps(
                {
                    "created_at": now - 500,
                    "ttl_s": 120,
                    "ts_utc": "2026-12-02T11:50:00Z",
                    "platform": "claude",
                    "devtools_active_port": {
                        "present": False,
                        "valid": False,
                        "reachable": False,
                        "port": None,
                    },
                    "browser_harness": {
                        "installed": False,
                        "running": False,
                        "ipc_present": False,
                    },
                    "rclone_available": False,
                    "local_llm_11435": True,
                }
            ),
            encoding="utf-8",
        )

        # Corrupted guard.json must report guard_config_valid=False and NOT be overwritten
        cfg_path = self.home_dir / ".config" / "agy-gemini-bridge" / "guard.json"
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        raw_corrupt = "{not valid json"
        cfg_path.write_text(raw_corrupt, encoding="utf-8")

        with mock.patch.dict(
            os.environ,
            {
                "AGY_GEMINI_BRIDGE_ROOT": str(custom_root),
                "AGY_BRIDGE_ROOT": str(self.tmp_path / "other" / "bridge_work"),
                "AGY_GUARD_FUNNEL_MAX_BYTES": "100",
            },
        ):
            st_all = guard_ops.guard_status()
            self.assertEqual(st_all["status"], "DEGRADED")
            self.assertFalse(st_all["guard_config_valid"])
            self.assertIsNotNone(st_all["guard_config_error"])
            self.assertEqual(st_all["effective_mode"], "shadow")
            self.assertEqual(st_all["config_source"], "default")
            self.assertIsNotNone(st_all["env_conflict_warning"])
            self.assertEqual(cfg_path.read_text(encoding="utf-8"), raw_corrupt)

            self.assertEqual(len(st_all["env_snapshots"]), 2)
            by_hash = {s["workspace_hash"]: s for s in st_all["env_snapshots"]}
            self.assertFalse(by_hash[h1]["expired"])
            self.assertTrue(by_hash[h1]["rclone_available"])
            self.assertTrue(by_hash[h1]["devtools_active_port"]["reachable"])
            self.assertTrue(by_hash[h2]["expired"])
            self.assertTrue(by_hash[h2]["local_llm_11435"])

            ff = st_all["funnel_files"]
            self.assertEqual(ff["active_bytes"], 8)
            self.assertEqual(ff["total_bytes"], 16)
            self.assertEqual(ff["archive_count"], 2)
            self.assertTrue(ff["rotated"])
            self.assertFalse(ff["rotation_needed"])

            # Single workspace filter + env mode override
            with mock.patch.dict(os.environ, {"AGY_BRIDGE_GUARD_MODE": "off"}):
                st_one = guard_ops.guard_status(workspace=str(self.ws_one))
                self.assertEqual(st_one["effective_mode"], "off")
                self.assertEqual(st_one["config_source"], "env")
                self.assertEqual(st_one["workspace_hash"], h1)
                self.assertEqual(len(st_one["env_snapshots"]), 1)
                self.assertFalse(st_one["env_snapshot"]["expired"])

    def test_guard_funnel_parses_since_and_calls_analytics_without_raw_lines(self) -> None:
        custom_root = self.tmp_path / "bus" / "bridge_work"
        expected_telem = (custom_root.parent / "telemetry").resolve()
        ws_hash = guard_ops.compute_workspace_hash(str(self.ws_one))

        fake_summary = {
            "ingestion": {"unique_events": 12, "malformed_lines": 0},
            "decisions": {"eligible": 10, "would_deny": 2},
            "readiness": {"status": "INSUFFICIENT_DATA", "human_review_required": True},
        }
        with mock.patch.dict(os.environ, {"AGY_GEMINI_BRIDGE_ROOT": str(custom_root)}):
            with mock.patch.object(
                analytics,
                "summarize_guard_funnel",
                return_value=fake_summary,
                create=True,
            ) as m_sum:
                res = guard_ops.guard_funnel(
                    since="7d",
                    workspace=str(self.ws_one),
                    include_synthetic=True,
                )
        m_sum.assert_called_once_with(
            expected_telem,
            days=7,
            include_synthetic=True,
            workspace_hash=ws_hash,
        )
        self.assertEqual(res["readiness"]["status"], "INSUFFICIENT_DATA")
        self.assertEqual(res["days"], 7)
        self.assertEqual(res["workspace_hash"], ws_hash)
        self.assertNotIn("raw_lines", res)

        # Invalid --since / --days rejected
        with self.assertRaises(guard_ops.GuardOpsError):
            guard_ops.guard_funnel(since="0d")
        with self.assertRaises(guard_ops.GuardOpsError):
            guard_ops.guard_funnel(since="invalid")
        with self.assertRaises(guard_ops.GuardOpsError):
            guard_ops.guard_funnel(days=0)

    def test_guard_set_mode_enforce_gate_preserve_fields_and_corrupt_protection(self) -> None:
        cfg_path = self.home_dir / ".config" / "agy-gemini-bridge" / "guard.json"

        # 1. enforce without --yes must fail and not create guard.json
        with self.assertRaises(guard_ops.GuardOpsError) as ctx:
            guard_ops.guard_set_mode("enforce", yes=False)
        self.assertIn("--yes", str(ctx.exception))
        self.assertFalse(cfg_path.exists())

        # 2. Create guard.json with extra fields, then update mode to off
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(
            json.dumps({"mode": "shadow", "custom_owner": "team", "notes": [1, 2]}),
            encoding="utf-8",
        )
        res_off = guard_ops.guard_set_mode("off")
        self.assertEqual(res_off["mode"], "off")
        self.assertEqual(res_off["previous_mode"], "shadow")
        written = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(written["mode"], "off")
        self.assertEqual(written["custom_owner"], "team")
        self.assertEqual(written["notes"], [1, 2])
        self.assertEqual(stat.S_IMODE(cfg_path.stat().st_mode), 0o600)

        # 3. enforce with yes=True succeeds
        res_enf = guard_ops.guard_set_mode("enforce", yes=True)
        self.assertEqual(res_enf["mode"], "enforce")
        self.assertEqual(
            json.loads(cfg_path.read_text(encoding="utf-8"))["mode"], "enforce"
        )

        # 4. Corrupted JSON or non-dict JSON refuses silent overwrite
        for bad_payload in ("{broken", '["shadow"]', '"shadow"'):
            cfg_path.write_text(bad_payload, encoding="utf-8")
            with self.assertRaises(guard_ops.GuardOpsError):
                guard_ops.guard_set_mode("shadow", yes=True)
            self.assertEqual(cfg_path.read_text(encoding="utf-8"), bad_payload)

    def test_guard_reset_env_dry_run_and_exact_isolation(self) -> None:
        cache_dir = self.home_dir / ".cache" / "agy-guard"
        cache_dir.mkdir(parents=True, exist_ok=True)
        telem_dir = self.home_dir / ".local" / "share" / "agy-gemini-bridge" / "telemetry"
        telem_dir.mkdir(parents=True, exist_ok=True)
        funnel_file = telem_dir / "guard_funnel.jsonl"
        funnel_file.write_text('{"keep":true}\n', encoding="utf-8")

        h1 = guard_ops.compute_workspace_hash(str(self.ws_one))
        h2 = guard_ops.compute_workspace_hash(str(self.ws_two))
        snap1 = cache_dir / f"env_{h1}.json"
        snap2 = cache_dir / f"env_{h2}.json"
        snap1.write_text('{"ws":1}\n', encoding="utf-8")
        snap2.write_text('{"ws":2}\n', encoding="utf-8")

        # Dry-run by default: returns planned_delete and does NOT delete
        dry = guard_ops.guard_reset_env(str(self.ws_one))
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["planned_delete"], str(snap1))
        self.assertFalse(dry["deleted"])
        self.assertTrue(snap1.exists())
        self.assertTrue(snap2.exists())
        self.assertTrue(funnel_file.exists())

        # yes=True: deletes ONLY snap1
        real = guard_ops.guard_reset_env(str(self.ws_one), yes=True)
        self.assertFalse(real["dry_run"])
        self.assertTrue(real["deleted"])
        self.assertEqual(real["deleted_path"], str(snap1))
        self.assertFalse(snap1.exists())
        self.assertTrue(snap2.exists())
        self.assertTrue(funnel_file.exists())

        # Second call when missing: idempotent, deleted=False
        again = guard_ops.guard_reset_env(str(self.ws_one), yes=True)
        self.assertFalse(again["existed"])
        self.assertFalse(again["deleted"])

    def test_cli_subparser_and_dispatch(self) -> None:
        parser = argparse.ArgumentParser(prog="agy-bridge")
        sub = parser.add_subparsers(dest="subcommand", required=True)
        guard_ops.register_guard_subparser(sub)

        args_status = parser.parse_args(["guard", "status", "--workspace", str(self.ws_one), "--json"])
        out_status = guard_ops.dispatch_guard_args(args_status)
        self.assertEqual(out_status["effective_mode"], "shadow")

        args_mode_fail = parser.parse_args(["guard", "mode", "enforce"])
        with self.assertRaises(guard_ops.GuardOpsError):
            guard_ops.dispatch_guard_args(args_mode_fail)

        args_mode_ok = parser.parse_args(["guard", "mode", "enforce", "--yes"])
        out_mode = guard_ops.dispatch_guard_args(args_mode_ok)
        self.assertEqual(out_mode["mode"], "enforce")

        args_reset = parser.parse_args(["guard", "reset-env", "--workspace", str(self.ws_one)])
        out_reset = guard_ops.dispatch_guard_args(args_reset)
        self.assertTrue(out_reset["dry_run"])

    def test_error_edges_corrupt_snapshot_invalid_mode_and_missing_analytics_fn(self) -> None:
        # 1. Corrupted env_<hash>.json snapshot does not crash guard_status
        cache_dir = self.home_dir / ".cache" / "agy-guard"
        cache_dir.mkdir(parents=True, exist_ok=True)
        h1 = guard_ops.compute_workspace_hash(str(self.ws_one))
        (cache_dir / f"env_{h1}.json").write_text("{bad snapshot", encoding="utf-8")

        # Invalid mode in guard.json + invalid env mode var
        cfg_path = self.home_dir / ".config" / "agy-gemini-bridge" / "guard.json"
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text('{"mode": "bogus"}', encoding="utf-8")
        with mock.patch.dict(os.environ, {"AGY_BRIDGE_GUARD_MODE": "bogus_env"}):
            st = guard_ops.guard_status(workspace=str(self.ws_one))
        self.assertFalse(st["guard_config_valid"])
        self.assertIsNotNone(st["env_mode_warning"])
        self.assertEqual(st["effective_mode"], "shadow")
        self.assertEqual(st["config_source"], "default")
        self.assertFalse(st["env_snapshot"]["valid"])
        self.assertTrue(st["env_snapshot"]["expired"])
        self.assertIsNotNone(st["env_snapshot"]["error"])

        # 2. Invalid mode and empty workspace errors
        with self.assertRaises(guard_ops.GuardOpsError):
            guard_ops.guard_set_mode("invalid_mode")
        with self.assertRaises(guard_ops.GuardOpsError):
            guard_ops.guard_reset_env("   ")

        # 3. Missing analytics.summarize_guard_funnel raises controlled GuardOpsError
        with mock.patch.object(analytics, "summarize_guard_funnel", None, create=True):
            with self.assertRaises(guard_ops.GuardOpsError):
                guard_ops.guard_funnel(days=14)

    def test_install_uninstall_doctor_and_test_prompt(self) -> None:
        # 1. Before install: guard_status surfaces missing plugin/skill + remediation
        st0 = guard_ops.guard_status(workspace=str(self.ws_one))
        self.assertFalse(st0["installation"]["installed"])
        self.assertEqual(st0["remediation"], "agy-bridge guard install")

        # 2. Dry-run install does not create files
        dry = guard_ops.guard_install(dry_run=True, workspace=str(self.ws_one))
        self.assertEqual(dry["status"], "DRY_RUN")
        self.assertFalse((self.home_dir / guard_ops.PLUGIN_INSTALL_REL).exists())

        # 3. Real install is idempotent, initializes advisory guard.json, and doctor passes
        inst1 = guard_ops.guard_install(workspace=str(self.ws_one))
        self.assertEqual(inst1["status"], "OK")
        self.assertEqual(inst1["guard_config_action"], "initialized:advisory")
        inst2 = guard_ops.guard_install(workspace=str(self.ws_one))
        self.assertEqual(inst2["links"][0]["action"], "already_linked")

        doc = guard_ops.guard_doctor(workspace=str(self.ws_one))
        self.assertEqual(doc["status"], "OK")
        self.assertEqual(doc["effective_mode"], "advisory")
        self.assertTrue(doc["checks"]["plugin_linked"])
        self.assertTrue(doc["checks"]["skill_linked"])
        self.assertTrue(doc["checks"]["hooks_valid"])

        # 4. Uninstall removes symlinks cleanly and preserves guard.json by default
        un = guard_ops.guard_uninstall()
        self.assertEqual(un["status"], "OK")
        self.assertEqual(un["guard_config_action"], "preserved")
        self.assertTrue(guard_ops.guard_config_path().is_file())

        # 5. Fail-closed if non-symlink dir occupies target without --force
        occ = self.home_dir / guard_ops.PLUGIN_INSTALL_REL
        occ.mkdir(parents=True, exist_ok=True)
        with self.assertRaises(guard_ops.GuardOpsError):
            guard_ops.guard_install(workspace=str(self.ws_one))

        # 6. test-prompt helper reports score and signals cleanly
        tp_heavy = guard_ops.guard_test_prompt("帮我写一篇关于 OpenClaw 的英文 X 长文")
        self.assertTrue(tp_heavy["would_nudge"])
        self.assertGreaterEqual(tp_heavy["score"], 3)
        tp_light = guard_ops.guard_test_prompt("Fix typo on line 12 of src/cli.mjs")
        self.assertFalse(tp_light["would_nudge"])

    def test_browser_policy_cli_and_guard_install_zero_popen_regression(self) -> None:
        self.assertEqual(guard_ops.GUARD_OPS_VERSION, "2.10.1")
        self.assertEqual(guard_ops.DEFAULT_FUNNEL_MAX_BYTES, 15 * 1024 * 1024)
        self.assertEqual(guard_ops.DEFAULT_FUNNEL_MAX_ARCHIVES, 5)

        parser = argparse.ArgumentParser(prog="agy-bridge")
        sub = parser.add_subparsers(dest="subcommand", required=True)
        guard_ops.register_guard_subparser(sub)

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGY_BRIDGE_AUTO_WARM", None)
            os.environ.pop("AGY_BRIDGE_BROWSER_POLICY", None)
            os.environ.pop("AGY_BRIDGE_NO_LAUNCH", None)

            # Even if browser_policy="warm-pool" and AGY_BRIDGE_AUTO_WARM is unset,
            # guard_install() MUST run its SessionStart warmup with AGY_BRIDGE_AUTO_WARM=0
            # and spawn ZERO daemon/ego-browser subprocesses.
            with mock.patch("subprocess.Popen") as spy_popen:
                inst = guard_ops.guard_install(
                    mode="advisory",
                    browser_policy="warm-pool",
                    workspace=str(self.ws_one),
                )
                self.assertEqual(inst["status"], "OK")
                self.assertEqual(spy_popen.call_count, 0, f"guard_install spawned subprocesses: {spy_popen.call_args_list}")

            # CLI: agy-bridge guard browser-policy <existing-only|existing-first|warm-pool>
            for policy, expected_warm, expected_no_launch in (
                ("existing-only", False, True),
                ("existing-first", False, False),
                ("warm-pool", True, False),
            ):
                args_bp = parser.parse_args(["guard", "browser-policy", policy])
                res_bp = guard_ops.dispatch_guard_args(args_bp)
                self.assertEqual(res_bp["status"], "OK")
                self.assertEqual(res_bp["browser_policy"], policy)
                self.assertEqual(res_bp["auto_warm_daemon"], expected_warm)
                self.assertEqual(res_bp["no_launch"], expected_no_launch)

                st = guard_ops.guard_status(workspace=str(self.ws_one))
                self.assertEqual(st["browser_policy"], policy)
                self.assertEqual(st["auto_warm_daemon"], expected_warm)
                self.assertEqual(st["no_launch"], expected_no_launch)

            with self.assertRaises(guard_ops.GuardOpsError):
                guard_ops.guard_set_browser_policy("not-a-valid-policy")

    def test_trigger_sensitivity_cli_install_status_and_readonly_rich_test_prompt(self) -> None:
        parser = argparse.ArgumentParser(prog="agy-bridge")
        sub = parser.add_subparsers(dest="subcommand", required=True)
        guard_ops.register_guard_subparser(sub)

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGY_BRIDGE_TRIGGER_SENSITIVITY", None)

            # 1. guard_install supports --trigger-sensitivity and exposes trigger_sensitivity
            inst = guard_ops.guard_install(
                mode="advisory",
                trigger_sensitivity="proactive",
                workspace=str(self.ws_one),
            )
            self.assertEqual(inst["status"], "OK")
            self.assertEqual(inst["trigger_sensitivity"], "proactive")
            st0 = guard_ops.guard_status(workspace=str(self.ws_one))
            self.assertEqual(st0["trigger_sensitivity"], "proactive")

            # 2. CLI `agy-bridge guard sensitivity <conservative|balanced|proactive>` preserves unrelated keys
            import autopilot  # noqa: E402
            autopilot.save_guard_config_patch({"custom_keep": 42})

            for sens in ("conservative", "balanced", "proactive"):
                args_s = parser.parse_args(["guard", "sensitivity", sens])
                res_s = guard_ops.dispatch_guard_args(args_s)
                self.assertEqual(res_s["status"], "OK")
                self.assertEqual(res_s["trigger_sensitivity"], sens)
                self.assertEqual(res_s["effective_trigger_sensitivity"], sens)
                st = guard_ops.guard_status(workspace=str(self.ws_one))
                self.assertEqual(st["trigger_sensitivity"], sens)

            disk = json.loads(guard_ops.guard_config_path().read_text(encoding="utf-8"))
            self.assertEqual(disk["custom_keep"], 42)

            with self.assertRaises(guard_ops.GuardOpsError):
                guard_ops.guard_set_sensitivity("hyper-aggressive")

            # 3. guard_test_prompt is strictly read-only and surfaces rich v2.7.0 breakdown
            funnel_path = Path(guard_ops.inspect_bridge_paths()["telemetry_dir"]) / "guard_funnel.jsonl"
            if funnel_path.exists():
                funnel_path.unlink()
            cfg_before = guard_ops.guard_config_path().read_text(encoding="utf-8")

            fake_rich = {
                "would_nudge": True,
                "score": 5,
                "tier": "heavy",
                "reason": "heavy_intent_prompt",
                "override": False,
                "signals": ["deep_action", "object", "deliverable", "repo_planning"],
                "normalized_text": "Read roadmap and schedule matrix and plan next steps",
                "clauses": ["Read roadmap and schedule matrix", "plan next steps"],
                "penalties": [],
                "worker_exempt": False,
                "repo_planning": True,
                "execution_writing": False,
                "recommended_model": "4 Neon",
                "recommended_thinking": "XHigh",
                "dispatch_decision": "nudge",
                "bg_skip_reason": "existing_chrome_policy",
                "rendered_nudge": "[agy-guard] Use bridge_run(files=[...], model='4 Neon', thinking='XHigh').",
            }
            fake_mod = mock.MagicMock()

            def _fake_classify(text: str, *, everyday: Optional[bool] = None, sensitivity: Optional[str] = None) -> Dict[str, Any]:
                self.assertEqual(sensitivity, "conservative")
                return dict(fake_rich)

            fake_mod.classify_prompt_intent = _fake_classify

            with mock.patch.object(guard_ops, "_load_guard_module", return_value=fake_mod):
                with mock.patch("subprocess.Popen") as spy_popen:
                    args_tp = parser.parse_args(["guard", "test-prompt", "--sensitivity", "conservative", "> Read roadmap"])
                    tp = guard_ops.dispatch_guard_args(args_tp)
                    self.assertEqual(spy_popen.call_count, 0)

            self.assertEqual(tp["status"], "OK")
            self.assertEqual(tp["trigger_sensitivity"], "conservative")
            self.assertTrue(tp["would_nudge"])
            self.assertEqual(tp["normalized_text"], fake_rich["normalized_text"])
            self.assertEqual(tp["clauses"], fake_rich["clauses"])
            self.assertEqual(tp["signals"], fake_rich["signals"])
            self.assertEqual(tp["penalties"], [])
            self.assertFalse(tp["worker_exempt"])
            self.assertTrue(tp["repo_planning"])
            self.assertEqual(tp["recommended_model"], "4 Neon")
            self.assertEqual(tp["recommended_thinking"], "XHigh")
            self.assertEqual(tp["dispatch_decision"], "nudge")
            self.assertEqual(tp["dispatch_action"], "nudge")
            self.assertEqual(tp["rendered_nudge"], fake_rich["rendered_nudge"])
            self.assertFalse(funnel_path.exists())
            self.assertEqual(guard_ops.guard_config_path().read_text(encoding="utf-8"), cfg_before)

    def test_hybrid_mode_and_status_engineering_and_attached_bg_fields(self) -> None:
        self.assertIn("hybrid", guard_ops.VALID_MODES)

        parser = argparse.ArgumentParser(prog="agy-bridge")
        sub = parser.add_subparsers(dest="subcommand", required=True)
        guard_ops.register_guard_subparser(sub)

        # guard_set_mode("hybrid") succeeds without yes=True
        res_direct = guard_ops.guard_set_mode("hybrid")
        self.assertEqual(res_direct["status"], "OK")
        self.assertEqual(res_direct["mode"], "hybrid")
        self.assertEqual(res_direct["effective_mode"], "hybrid")

        # CLI supports both `guard mode hybrid` and `guard set-mode hybrid`
        for cmd_name in ("mode", "set-mode"):
            args_m = parser.parse_args(["guard", cmd_name, "hybrid"])
            out_m = guard_ops.dispatch_guard_args(args_m)
            self.assertEqual(out_m["status"], "OK")
            self.assertEqual(out_m["mode"], "hybrid")

        st_default = guard_ops.guard_status(workspace=str(self.ws_one))
        self.assertEqual(st_default["effective_mode"], "hybrid")
        self.assertFalse(st_default["existing_attached_bg_dispatch"])
        self.assertIsNone(st_default["default_engineering_model"])
        self.assertIsNone(st_default["default_engineering_thinking"])

        import autopilot  # noqa: E402

        autopilot.save_guard_config_patch({
            "existing_attached_bg_dispatch": True,
            "default_engineering_model": "4 Neon",
            "default_engineering_thinking": "XHigh",
        })
        st_cfg = guard_ops.guard_status(workspace=str(self.ws_one))
        self.assertTrue(st_cfg["existing_attached_bg_dispatch"])
        self.assertEqual(st_cfg["default_engineering_model"], "4 Neon")
        self.assertEqual(st_cfg["default_engineering_thinking"], "XHigh")

        with mock.patch.dict(os.environ, {"AGY_BRIDGE_EXISTING_ATTACHED_BG_DISPATCH": "0"}):
            st_env = guard_ops.guard_status(workspace=str(self.ws_one))
            self.assertFalse(st_env["existing_attached_bg_dispatch"])

    def test_funnel_archives_1_to_5_and_stray_bak_warning_and_dispatch_action(self) -> None:
        custom_root = self.tmp_path / "bak_bus" / "bridge_work"
        telem_dir = custom_root.parent / "telemetry"
        telem_dir.mkdir(parents=True, exist_ok=True)
        (telem_dir / "guard_funnel.jsonl").write_bytes(b"{}\n")
        for idx in range(1, 6):
            (telem_dir / f"guard_funnel.jsonl.{idx}").write_bytes(b"abc")

        with mock.patch.dict(os.environ, {"AGY_GEMINI_BRIDGE_ROOT": str(custom_root)}):
            st_clean = guard_ops.guard_status(workspace=str(self.ws_one))
            self.assertEqual(st_clean["funnel_files"]["archive_count"], 5)
            self.assertEqual(st_clean["funnel_files"]["max_archives"], 5)
            self.assertEqual(st_clean["funnel_files"]["total_bytes"], 3 + 5 * 3)
            self.assertFalse(any(".bak" in w for w in st_clean["warnings"]))

            (telem_dir / "guard_funnel.jsonl.bak-stale").write_text("bak", encoding="utf-8")
            st_bak = guard_ops.guard_status(workspace=str(self.ws_one))
            self.assertTrue(any("Stray backup files detected" in w and "guard_funnel.jsonl.bak-stale" in w for w in st_bak["warnings"]))
            doc_bak = guard_ops.guard_doctor(workspace=str(self.ws_one))
            self.assertTrue(any("guard_funnel.jsonl.bak-stale" in w for w in doc_bak["warnings"]))

        tp = guard_ops.guard_test_prompt("Fix typo on line 12 of src/cli.mjs")
        self.assertEqual(tp["dispatch_decision"], tp["dispatch_action"])


if __name__ == "__main__":
    unittest.main()
