#!/usr/bin/env python3
"""Offline unit tests for plugins/agy-gemini-bridge (agy_guard.py)."""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent
PLUGIN_DIR = REPO_ROOT / "plugins" / "agy-gemini-bridge"
GUARD_SCRIPT = PLUGIN_DIR / "scripts" / "agy_guard.py"

sys.path.insert(0, str(GUARD_SCRIPT.parent))
import agy_guard  # noqa: E402


def _choose_non_tmp_parent() -> Path:
    for cand in (Path("/dev/shm"), Path("/var/tmp"), REPO_ROOT):
        if cand.is_dir() and os.access(cand, os.W_OK):
            return cand
    return Path(tempfile.gettempdir())


def _write_lines_file(path: Path, num_lines: int, trailing_newline: bool = True) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = "\n".join(f"line_{i} = {i}" for i in range(1, num_lines + 1))
    if trailing_newline and num_lines > 0:
        content += "\n"
    path.write_text(content, encoding="utf-8")
    return path


class GuardBaseTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_env = os.environ.copy()
        self.home_dir = Path(tempfile.mkdtemp(prefix="agy_guard_home_"))
        self.telem_dir = Path(tempfile.mkdtemp(prefix="agy_guard_telem_"))
        self.jobs_dir = Path(tempfile.mkdtemp(prefix="agy_guard_jobs_"))
        non_tmp_parent = _choose_non_tmp_parent()
        self.work_dir = Path(
            tempfile.mkdtemp(prefix="agy_guard_repo_", dir=str(non_tmp_parent))
        )
        self.relay_sock = self.home_dir / ".cache" / "agy-guard" / "test_relay.sock"
        os.environ["HOME"] = str(self.home_dir)
        os.environ["AGY_BRIDGE_TELEMETRY_DIR"] = str(self.telem_dir)
        os.environ["AGY_BRIDGE_AUTO_WARM"] = "0"
        os.environ["AGY_BRIDGE_BROWSER_POLICY"] = "existing-only"
        os.environ["AGY_BRIDGE_RELAY_SOCK"] = str(self.relay_sock)
        os.environ["AGY_BRIDGE_JOBS_DIR"] = str(self.jobs_dir)
        os.environ.pop("AGY_BRIDGE_NO_LAUNCH", None)
        os.environ.pop("AGY_BRIDGE_GUARD_MODE", None)
        os.environ.pop("AGY_GEMINI_BRIDGE_ROOT", None)
        os.environ.pop("AGY_BRIDGE_ROOT", None)
        os.environ.pop("AGY_BRIDGE_SYNTHETIC", None)
        os.environ.pop("AGY_GUARD_FUNNEL_MAX_BYTES", None)
        for exempt_var in agy_guard.EXEMPT_ENV_VARS:
            os.environ.pop(exempt_var, None)
        os.environ.pop("AGY_GUARD_ROOT_SESSION", None)
        os.environ.pop("ANTIGRAVITY_SOURCE_METADATA", None)
        os.environ.pop("ANTIGRAVITY_CONVERSATION_ID", None)

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._orig_env)
        for path in (self.home_dir, self.telem_dir, self.jobs_dir, self.work_dir):
            shutil.rmtree(path, ignore_errors=True)

    def _funnel_events(self) -> list[dict]:
        path = self.telem_dir / "guard_funnel.jsonl"
        if not path.is_file():
            return []
        return [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]


class TestPluginMetadataAndContracts(GuardBaseTestCase):
    def test_plugin_and_hooks_json_schema(self) -> None:
        plugin_meta = json.loads((PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(plugin_meta["name"], "agy-gemini-bridge")
        self.assertIn(plugin_meta["version"], ("2.9.1", "3.0.0", "3.1.0", agy_guard.GUARD_VERSION))
        self.assertTrue(plugin_meta["description"])

        hooks_cfg = json.loads((PLUGIN_DIR / "hooks.json").read_text(encoding="utf-8"))
        self.assertIn("agy-gemini-bridge-guard", hooks_cfg)
        spec = hooks_cfg["agy-gemini-bridge-guard"]
        self.assertEqual(spec["SessionStart"][0]["timeout"], 3)
        self.assertEqual(spec["PreInvocation"][0]["timeout"], 3)
        self.assertEqual(spec["Stop"][0]["timeout"], 4)
        self.assertEqual(
            spec["PreToolUse"][0]["matcher"],
            "read_file|mcp_agy-fast_fast_read_slices|view_file|call_mcp_tool",
        )
        names = {"call_mcp_tool", "mcp_bridge_run", "mcp_agy-gemini-bridge_run",
                 "mcp_agy-gemini-bridge_bridge_run", "bridge_run"}
        for phase in ("PreToolUse", "PostToolUse"):
            matchers = {name for entry in spec[phase] for name in entry["matcher"].split("|")}
            self.assertTrue(names <= matchers, matchers)
        self.assertIn("--platform agy --event PreToolUse", spec["PreToolUse"][0]["hooks"][0]["command"])


class TestReadGatingAndPlatformIsolation(GuardBaseTestCase):
    def test_small_slices_and_gray_zone_allowed_across_many_large_files(self) -> None:
        os.environ["AGY_BRIDGE_GUARD_MODE"] = "enforce"
        files = [_write_lines_file(self.work_dir / f"big_{i}.py", 350) for i in range(5)]

        # AGY <=150 slices
        for idx, fpath in enumerate(files):
            end_line = 100 if idx < 2 else (130 if idx == 2 else 150)
            res = agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {
                    "conversationId": "conv-slice",
                    "cwd": str(self.work_dir),
                    "toolCall": {
                        "name": "read_file",
                        "args": {"Path": str(fpath), "StartLine": 1, "EndLine": end_line},
                    },
                },
            )
            self.assertEqual(res, {"decision": "allow"})

        # Claude Read with offset/limit <= 150
        res_c = agy_guard.evaluate_hook(
            "claude",
            "PreToolUse",
            {
                "session_id": "claude-slice",
                "cwd": str(self.work_dir),
                "tool_name": "Read",
                "tool_input": {"file_path": str(files[0]), "offset": 1, "limit": 150},
            },
        )
        self.assertEqual(res_c, {})  # Leave native file permissions to Claude.

        # mcp_agy-fast_fast_read_slices batch of <=150-line slices in fresh session (5 * 150 = 750 < 900)
        res_fast = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                "conversationId": "conv-slice-batch",
                "cwd": str(self.work_dir),
                "toolCall": {
                    "name": "mcp_agy-fast_fast_read_slices",
                    "args": {
                        "slices": [
                            {"path": str(f), "start_line": 1, "end_line": 150}
                            for f in files
                        ]
                    },
                },
            },
        )
        self.assertEqual(res_fast, {"decision": "allow"})

    def test_files_at_or_below_300_lines_and_missing_files_allowed(self) -> None:
        os.environ["AGY_BRIDGE_GUARD_MODE"] = "enforce"
        f300 = _write_lines_file(self.work_dir / "exact300.py", 300, trailing_newline=True)
        f300_notrail = _write_lines_file(self.work_dir / "exact300_nt.py", 300, trailing_newline=False)
        f250 = _write_lines_file(self.work_dir / "small250.py", 250)
        missing = self.work_dir / "does_not_exist.py"

        for target in (f300, f300_notrail, f250, missing):
            res = agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {
                    "conversationId": "conv-300",
                    "cwd": str(self.work_dir),
                    "toolCall": {"name": "read_file", "args": {"Path": str(target)}},
                },
            )
            self.assertEqual(res, {"decision": "allow"})

    def test_same_large_file_reopened_does_not_duplicate_count(self) -> None:
        os.environ["AGY_BRIDGE_GUARD_MODE"] = "enforce"
        f1 = _write_lines_file(self.work_dir / "dup1.py", 320)
        f2 = _write_lines_file(self.work_dir / "dup2.py", 320)

        for _ in range(4):
            res = agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {
                    "conversationId": "conv-dup",
                    "cwd": str(self.work_dir),
                    "toolCall": {"name": "read_file", "args": {"Path": str(f1)}},
                },
            )
            self.assertEqual(res, {"decision": "allow"})
        res2 = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                "conversationId": "conv-dup",
                "cwd": str(self.work_dir),
                "toolCall": {"name": "read_file", "args": {"Path": str(f2)}},
            },
        )
        self.assertEqual(res2.get("decision"), "allow")
        self.assertIn("quick_outline", json.dumps(res2))

    def test_third_large_file_shadow_vs_enforce_strict_platform_contracts(self) -> None:
        f1 = _write_lines_file(self.work_dir / "m1.py", 320)
        f2 = _write_lines_file(self.work_dir / "m2.py", 320)

        # 1) Default shadow mode -> logs would_deny on #2, still returns allow
        for fpath in (f1, f2):
            res = agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {
                    "conversationId": "conv-shadow",
                    "cwd": str(self.work_dir),
                    "toolCall": {"name": "read_file", "args": {"Path": str(fpath)}},
                },
            )
            self.assertEqual(res, {"decision": "allow"})

        events = self._funnel_events()
        decision_events = [e for e in events if e.get("event") == "guard_decision"]
        would_deny_events = [e for e in events if e.get("event") == "would_deny"]
        self.assertEqual(len(decision_events), 2)
        self.assertEqual(len(would_deny_events), 1)
        self.assertEqual(would_deny_events[0]["decision"], "would_deny")
        self.assertEqual(would_deny_events[0]["mode"], "shadow")
        self.assertFalse(would_deny_events[0]["synthetic"])
        self.assertEqual(would_deny_events[0]["decision_id"], decision_events[1]["decision_id"])
        serialized = "\n".join(json.dumps(e) for e in events)
        self.assertNotIn(str(self.work_dir), serialized)
        self.assertNotIn(str(self.home_dir), serialized)

        # 2) Even enforce mode gives AGY an advisory, not a permission denial.
        cfg_dir = self.home_dir / ".config" / "agy-gemini-bridge"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "guard.json").write_text('{"mode": "enforce"}\n', encoding="utf-8")

        self.assertEqual(
            agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {
                    "conversationId": "conv-enforce-agy",
                    "cwd": str(self.work_dir),
                    "toolCall": {"name": "read_file", "args": {"Path": str(f1)}},
                },
            ),
            {"decision": "allow"},
        )
        hint_agy = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                "conversationId": "conv-enforce-agy",
                "cwd": str(self.work_dir),
                "toolCall": {"name": "read_file", "args": {"Path": str(f2), "StartLine": 1, "EndLine": 151}},
            },
        )
        self.assertEqual(hint_agy["decision"], "allow")
        self.assertIn("read_slices", json.dumps(hint_agy))
        self.assertNotIn("hookSpecificOutput", hint_agy)

        # Retrying a wide read or switching to a slice never blocks the read.
        retry_read = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                "conversationId": "conv-enforce-agy",
                "cwd": str(self.work_dir),
                "toolCall": {"name": "read_file", "args": {"Path": str(f2)}},
            },
        )
        self.assertEqual(retry_read["decision"], "allow")
        slice_allow = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                "conversationId": "conv-enforce-agy",
                "cwd": str(self.work_dir),
                "toolCall": {"name": "read_file", "args": {"Path": str(f2), "StartLine": 1, "EndLine": 150}},
            },
        )
        self.assertEqual(slice_allow["decision"], "allow")

        # 3) Enforce mode -> Claude strict hookSpecificOutput schema
        res_c = agy_guard.evaluate_hook(
            "claude",
            "PreToolUse",
            {
                "session_id": "claude-enforce",
                "cwd": str(self.work_dir),
                "tool_name": "Read",
                "tool_input": {"file_path": str(f1)},
            },
        )
        self.assertEqual(res_c, {})
        hint_claude = agy_guard.evaluate_hook(
            "claude",
            "PreToolUse",
            {
                "session_id": "claude-enforce",
                "cwd": str(self.work_dir),
                "tool_name": "Read",
                "tool_input": {"file_path": str(f2), "offset": 1, "limit": 250},
            },
        )
        self.assertNotIn("decision", hint_claude)
        self.assertEqual(hint_claude["hookSpecificOutput"]["hookEventName"], "PreToolUse")
        self.assertNotIn("permissionDecision", hint_claude["hookSpecificOutput"])
        self.assertIn("quick_outline", hint_claude["hookSpecificOutput"]["additionalContext"])

    def test_whitelist_paths_and_bridge_state_transitions(self) -> None:
        os.environ["AGY_BRIDGE_GUARD_MODE"] = "enforce"
        whitelisted_paths = [
            self.work_dir / ".gemini" / "config" / "cfg.md",
            self.work_dir / "skills" / "s1" / "SKILL.md",
            self.work_dir / "artifacts" / "rep.md",
            self.work_dir / "brain" / "notes.md",
            self.work_dir / "telemetry" / "guard_funnel.jsonl",
            self.work_dir / "telemetry" / "offload_events.jsonl",
            self.work_dir / "telemetry" / "latest_report.md",
            self.work_dir / "telemetry" / "latest_report.json",
            self.work_dir / "telemetry" / "x_publish_draft.md",
            self.work_dir / "telemetry" / "baseline_before_bridge.json",
            self.work_dir / "02_OUTBOX" / "out.md",
            self.work_dir / "transcript_full.jsonl",
            Path(tempfile.gettempdir()) / f"agy_guard_wl_{os.getpid()}.py",
        ]
        try:
            for wp in whitelisted_paths:
                _write_lines_file(wp, 350)
                res = agy_guard.evaluate_hook(
                    "agy",
                    "PreToolUse",
                    {
                        "conversationId": "conv-wl",
                        "cwd": str(self.work_dir),
                        "toolCall": {"name": "read_file", "args": {"Path": str(wp)}},
                    },
                )
                self.assertEqual(res, {"decision": "allow"}, msg=f"Failed whitelist for {wp}")
        finally:
            whitelisted_paths[-1].unlink(missing_ok=True)

        # Narrowed telemetry whitelist: arbitrary files under telemetry/ or backup names are NOT whitelisted
        non_wl_1 = _write_lines_file(self.work_dir / "telemetry" / "x.jsonl", 350)
        non_wl_2 = _write_lines_file(self.work_dir / "guard_funnel_backup.jsonl", 350)
        for idx, nwp in enumerate((non_wl_1, non_wl_2)):
            res = agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {
                    "conversationId": "conv-non-wl",
                    "cwd": str(self.work_dir),
                    "toolCall": {"name": "read_file", "args": {"Path": str(nwp)}},
                },
            )
            self.assertEqual(res["decision"], "allow")
            self.assertEqual("injectSteps" in res, idx == 1)

        # Bridge pack -> collect resets episode budget cleanly (no permanent bypass)
        f1 = _write_lines_file(self.work_dir / "t1.py", 330)
        f2 = _write_lines_file(self.work_dir / "t2.py", 330)
        conv = {"conversationId": "conv-bridge", "cwd": str(self.work_dir)}

        agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {**conv, "toolCall": {"name": "read_file", "args": {"Path": str(f1)}}},
        )

        self.assertEqual(
            agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {**conv, "toolCall": {"name": "run_command", "args": {"CommandLine": "agy-bridge pack --task x"}}},
            ),
            {"decision": "allow"},
        )
        # Failed PostToolUse must not unlock
        agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {
                **conv,
                "error": "exit status 1",
                "toolCall": {"name": "run_command", "args": {"CommandLine": "agy-bridge pack --task x"}},
            },
        )
        self.assertEqual(
            agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {**conv, "toolCall": {"name": "read_file", "args": {"Path": str(f2)}}},
            )["decision"],
            "allow",
        )
        self.assertEqual([e for e in self._funnel_events() if e["event"] == "guard_decision"][-1]["action"], "nudge")
        # Successful pack -> unlocks while bridge_status == "in_progress"
        agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {
                **conv,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "agy-bridge pack --task x"}},
            },
        )
        self.assertEqual(
            agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {**conv, "toolCall": {"name": "read_file", "args": {"Path": str(f2)}}},
            ),
            {"decision": "allow"},
        )
        # Collect resets large_files, sets bridge_status="idle", increments episode_id
        agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {
                **conv,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "agy-bridge collect --task x"}},
            },
        )
        # Stop should NOT emit pack_or_relay_uncollected when idle after collect
        agy_guard.evaluate_hook("agy", "Stop", conv)
        stop_events = [e for e in self._funnel_events() if e.get("status") == "pack_or_relay_uncollected"]
        self.assertEqual(stop_events, [])

        # A fresh episode still gives a budget hint on its second large file.
        n1 = _write_lines_file(self.work_dir / "ep2_1.py", 330)
        n2 = _write_lines_file(self.work_dir / "ep2_2.py", 330)
        self.assertEqual(
            agy_guard.evaluate_hook("agy", "PreToolUse", {**conv, "toolCall": {"name": "read_file", "args": {"Path": str(n1)}}}),
            {"decision": "allow"},
        )
        self.assertEqual(
            agy_guard.evaluate_hook("agy", "PreToolUse", {**conv, "toolCall": {"name": "read_file", "args": {"Path": str(n2)}}})["decision"],
            "allow",
        )
        self.assertEqual([e for e in self._funnel_events() if e["event"] == "guard_decision"][-1]["action"], "nudge")

        # Confirmed archive reads reset the episode budget and stay whitelisted.
        os.environ["AGY_GEMINI_BRIDGE_ROOT"] = str(self.work_dir)
        f4 = _write_lines_file(self.work_dir / "t4.py", 330)
        f5 = _write_lines_file(self.work_dir / "t5.py", 330)
        res_file = _write_lines_file(self.work_dir / "03_ARCHIVE" / "t_1" / "t_1.result.md", 350)
        conv2 = {"conversationId": "conv-arch", "cwd": str(self.work_dir)}
        agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {**conv2, "toolCall": {"name": "read_file", "args": {"Path": str(f1)}}},
        )
        self.assertEqual(
            agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {**conv2, "toolCall": {"name": "read_file", "args": {"Path": str(res_file)}}},
            ),
            {"decision": "allow"},
        )
        agy_guard.evaluate_hook(
            "agy", "PostToolUse",
            {**conv2, "toolCall": {"name": "read_file", "args": {"Path": str(res_file)}},
             "toolResponse": {"output": res_file.read_text()}},
        )
        # f4 within budget in the new episode, f5 triggers a route hint.
        self.assertEqual(
            agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {**conv2, "toolCall": {"name": "read_file", "args": {"Path": str(f4)}}},
            ),
            {"decision": "allow"},
        )
        self.assertEqual(
            agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {**conv2, "toolCall": {"name": "read_file", "args": {"Path": str(f5)}}},
            )["decision"],
            "allow",
        )
        self.assertEqual([e for e in self._funnel_events() if e["event"] == "guard_decision"][-1]["action"], "nudge")


class TestPromptsSessionStartStopAndSafety(GuardBaseTestCase):
    def test_preinvocation_and_user_prompt_submit_dedup_and_override(self) -> None:
        # Swarm worker brief skipped
        self.assertEqual(
            agy_guard.evaluate_hook(
                "agy",
                "PreInvocation",
                {"conversationId": "p1", "cwd": str(self.work_dir), "lastUserInput": "你是 verifier Swarm 成员，请盲审"},
            ),
            {},
        )
        # Short agy-gemini-bridge self-debug skipped
        self.assertEqual(
            agy_guard.evaluate_hook(
                "agy",
                "PreInvocation",
                {"conversationId": "p1", "cwd": str(self.work_dir), "lastUserInput": "fix agy-gemini-bridge hook csv edge"},
            ),
            {},
        )
        # Heavy intent nudges once (AGY)
        agy_prompt = {"conversationId": "p2", "cwd": str(self.work_dir), "lastUserInput": "请做一次全库梳理并输出架构摸底"}
        res1 = agy_guard.evaluate_hook("agy", "PreInvocation", agy_prompt)
        self.assertIn("injectSteps", res1)
        self.assertIn("[agy-guard]", res1["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertEqual(agy_guard.evaluate_hook("agy", "PreInvocation", agy_prompt), {})

        # Claude UserPromptSubmit schema
        res_cl = agy_guard.evaluate_hook(
            "claude",
            "UserPromptSubmit",
            {"session_id": "c-prompt", "cwd": str(self.work_dir), "prompt": "Run a deep research and blind audit"},
        )
        self.assertEqual(res_cl["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        self.assertIn("[agy-guard]", res_cl["hookSpecificOutput"]["additionalContext"])

        # local-only override suppresses nudge and unlocks enforce mode
        os.environ["AGY_BRIDGE_GUARD_MODE"] = "enforce"
        self.assertEqual(
            agy_guard.evaluate_hook(
                "agy",
                "PreInvocation",
                {"conversationId": "p-ov", "cwd": str(self.work_dir), "lastUserInput": "请全库梳理 不走bridge local-only"},
            ),
            {},
        )
        files = [_write_lines_file(self.work_dir / f"ov_{i}.py", 320) for i in range(3)]
        for fp in files:
            self.assertEqual(
                agy_guard.evaluate_hook(
                    "agy",
                    "PreToolUse",
                    {"conversationId": "p-ov", "cwd": str(self.work_dir), "toolCall": {"name": "read_file", "args": {"Path": str(fp)}}},
                ),
                {"decision": "allow"},
            )

    def test_stop_uncollected_and_session_start_probes(self) -> None:
        conv = {"conversationId": "conv-stop", "cwd": str(self.work_dir)}
        agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {**conv, "toolCall": {"name": "run_command", "args": {"CommandLine": "agy-bridge relay --mode auto --task x"}}},
        )
        self.assertEqual(agy_guard.evaluate_hook("agy", "Stop", conv), {})
        events = self._funnel_events()
        self.assertTrue(any(e.get("status") == "pack_or_relay_uncollected" for e in events))

        # SessionStart with temporary loopback server & DevToolsActivePort
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        dtp = self.home_dir / ".config" / "google-chrome" / "DevToolsActivePort"
        dtp.parent.mkdir(parents=True, exist_ok=True)
        dtp.write_text(f"{port}\n/devtools/browser/test-id-123\n", encoding="utf-8")
        try:
            with mock.patch.dict(os.environ, {"AGY_BRIDGE_DEVTOOLS_ACTIVE_PORT": str(dtp)}):
                res = agy_guard.evaluate_hook("agy", "SessionStart", {"conversationId": "s1", "cwd": str(self.work_dir)})
                self.assertEqual(res, {})
        finally:
            srv.close()

        env_cache = Path(agy_guard._env_cache_path(str(self.work_dir)))
        self.assertTrue(env_cache.is_file())
        self.assertEqual(env_cache.parent, self.home_dir / ".cache" / "agy-guard")
        self.assertEqual(stat.S_IMODE(env_cache.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(env_cache.stat().st_mode), 0o600)
        cached = json.loads(env_cache.read_text(encoding="utf-8"))
        self.assertTrue(cached["devtools_active_port"]["reachable"])
        self.assertEqual(cached["devtools_active_port"]["port"], port)
        self.assertEqual(cached["ttl_s"], 120)
        env_cache.unlink(missing_ok=True)

    def test_invalid_json_exception_fails_closed_and_exempt_env_subprocess(self) -> None:
        env = dict(os.environ)
        # 1) Invalid JSON via subprocess -> deny + error log
        proc = subprocess.run(
            ["python3", "-B", str(GUARD_SCRIPT), "--platform", "claude", "--event", "PreToolUse"],
            input="{broken json",
            text=True,
            capture_output=True,
            env=env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0)
        out = json.loads(proc.stdout)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        err_log = self.home_dir / ".cache" / "agy-guard" / "guard_errors.log"
        self.assertTrue(err_log.is_file())

        # 2) Omitted --event parsed from stdin hookEventName
        env["AGY_BRIDGE_GUARD_MODE"] = "enforce"
        f1 = _write_lines_file(self.work_dir / "sub1.py", 320)
        f2 = _write_lines_file(self.work_dir / "sub2.py", 320)
        for idx, fp in enumerate((f1, f2)):
            p = subprocess.run(
                ["python3", "-B", str(GUARD_SCRIPT), "--platform", "agy"],
                input=json.dumps(
                    {
                        "hookEventName": "PreToolUse",
                        "conversationId": "sub-ev",
                        "cwd": str(self.work_dir),
                        "toolCall": {"name": "read_file", "args": {"Path": str(fp)}},
                    }
                ),
                text=True,
                capture_output=True,
                env=env,
                check=False,
            )
            self.assertEqual(p.returncode, 0)
            res = json.loads(p.stdout)
            self.assertEqual(res["decision"], "allow")
            self.assertEqual("injectSteps" in res, idx == 1)

        # 3) Exemption env var
        env_exempt = dict(env, AGY_DISABLE_BRIDGE_GUARD_HOOK="1")
        p_ex = subprocess.run(
            ["python3", "-B", str(GUARD_SCRIPT), "--platform", "agy", "--event", "PreToolUse"],
            input=json.dumps(
                {
                    "conversationId": "sub-ev",
                    "cwd": str(self.work_dir),
                    "toolCall": {"name": "read_file", "args": {"Path": str(f2)}},
                }
            ),
            text=True,
            capture_output=True,
            env=env_exempt,
            check=False,
        )
        self.assertEqual(json.loads(p_ex.stdout), {"decision": "allow"})

    def test_24h_cleanup_500_cap_and_flock_concurrency(self) -> None:
        sess_dir = self.home_dir / ".cache" / "agy-guard" / "sessions"
        sess_dir.mkdir(parents=True, exist_ok=True)

        # Create 1 stale >24h file and 505 fresh dummy session files + stale env cache
        old_file = sess_dir / "stale_old.json"
        old_file.write_text("{}", encoding="utf-8")
        stale_ts = 1000.0
        os.utime(old_file, (stale_ts, stale_ts))

        for idx in range(505):
            sf = sess_dir / f"agy_dummy_{idx}.json"
            sf.write_text("{}", encoding="utf-8")
            ts = 10_000_000_000.0 if False else (os.path.getmtime(sf) - (505 - idx))
            os.utime(sf, (ts, ts))

        env_cache = Path(agy_guard._env_cache_path())
        env_cache.write_text("{}", encoding="utf-8")
        os.utime(env_cache, (stale_ts, stale_ts))

        agy_guard._opportunistic_cleanup(os.path.getmtime(sess_dir / "agy_dummy_504.json") + 10)
        self.assertFalse(old_file.exists())
        self.assertFalse(env_cache.exists())
        remaining = [p for p in sess_dir.iterdir() if p.suffix == ".json"]
        self.assertLessEqual(len(remaining), 500)

        # Concurrent flock writes on the same session
        os.environ["AGY_BRIDGE_GUARD_MODE"] = "shadow"
        files = [_write_lines_file(self.work_dir / f"conc_{i}.py", 320) for i in range(8)]
        errors: list[BaseException] = []

        def _worker(fp: Path) -> None:
            try:
                agy_guard.evaluate_hook(
                    "agy",
                    "PreToolUse",
                    {
                        "conversationId": "conv-concurrent",
                        "cwd": str(self.work_dir),
                        "toolCall": {"name": "read_file", "args": {"Path": str(fp)}},
                    },
                )
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=_worker, args=(fp,)) for fp in files]
        for th in threads:
            th.start()
        for th in threads:
            th.join()

        self.assertEqual(errors, [])
        state_file = sess_dir / agy_guard._session_key_filename(
            "agy", {"conversationId": "conv-concurrent", "cwd": str(self.work_dir)}
        )
        self.assertTrue(state_file.is_file())
        self.assertEqual(stat.S_IMODE(sess_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(state_file.stat().st_mode), 0o600)
        self.assertLessEqual(state_file.stat().st_size, 64 * 1024)
        state = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertEqual(len(state["large_files"]), 8)


class TestKiroAuditGoldenFixtures(GuardBaseTestCase):
    def test_telemetry_dir_isolated_to_temp_directory(self) -> None:
        telem_path = Path(agy_guard._telemetry_file_path())
        tmp_root = Path(tempfile.gettempdir()).resolve()
        self.assertTrue(str(telem_path.resolve()).startswith(str(tmp_root)))
        self.assertEqual(telem_path.parent.resolve(), self.telem_dir.resolve())

    def test_fast_read_slices_ranges_merge_line_ranges_outlines_and_lazy_mcp(self) -> None:
        os.environ["AGY_BRIDGE_GUARD_MODE"] = "enforce"
        f1 = _write_lines_file(self.work_dir / "fs1.py", 350)
        f2 = _write_lines_file(self.work_dir / "fs2.py", 350)
        f3 = _write_lines_file(self.work_dir / "fs3.py", 350)
        f4 = _write_lines_file(self.work_dir / "fs4.py", 350)
        conv = {"conversationId": "conv-fast-real", "cwd": str(self.work_dir)}

        # 1) outlines on 4 large files always allowed and do NOT count against budget
        res_outlines = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                **conv,
                "toolCall": {
                    "name": "mcp_agy-fast_fast_read_slices",
                    "args": {"outlines": [str(f1), str(f2), str(f3), str(f4)]},
                },
            },
        )
        self.assertEqual(res_outlines, {"decision": "allow"})

        # 2) Overlapping ranges on same file merge: [1, 100] + [60, 140] -> [1, 140] (<=150) allowed
        res_overlap = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                **conv,
                "toolCall": {
                    "name": "mcp_agy-fast_fast_read_slices",
                    "args": {
                        "slices": [
                            {"path": str(f1), "ranges": [[1, 100], [60, 140]]},
                            {"path": str(f2), "ranges": [[1, 80]]},
                            {"path": str(f2), "ranges": [[50, 120]]},
                        ],
                        "lineRanges": [f"{f3}:1-70,80-150"],
                    },
                },
            },
        )
        self.assertEqual(res_overlap, {"decision": "allow"})

        # 3) Lazy call_mcp_tool unwrap (Arguments as JSON string) with wide merged_total > 150
        # f1: [1, 90] + [100, 180] -> merged_total=171 > 150 (counted as #1)
        # f2: lineRanges 1-90,100-180 -> merged_total=171 > 150 (counted as #2 -> DENIED!)
        res_lazy_allow = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                **conv,
                "toolCall": {
                    "name": "call_mcp_tool",
                    "args": {
                        "ToolName": "fast_read_slices",
                        "Arguments": json.dumps(
                            {
                                "slices": [
                                    {"path": str(f1), "ranges": [[1, 90], [100, 180]]},
                                    {"path": str(f1), "ranges": [[1, 50]]},
                                ],
                            }
                        ),
                    },
                },
            },
        )
        self.assertEqual(res_lazy_allow, {"decision": "allow"})

        res_lazy_hint = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                **conv,
                "toolCall": {
                    "name": "call_mcp_tool",
                    "args": {
                        "ToolName": "fast_read_slices",
                        "Arguments": {
                            "lineRanges": [f"{f2}:1-90,100-180"],
                        },
                    },
                },
            },
        )
        self.assertEqual(res_lazy_hint["decision"], "allow")
        self.assertIn("read_slices", json.dumps(res_lazy_hint))

        # 4) Empty or malformed ranges record unknown_width / parse_error in guard_funnel.jsonl
        conv_parse = {"conversationId": "conv-fast-parse", "cwd": str(self.work_dir)}
        agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                **conv_parse,
                "toolCall": {
                    "name": "mcp_agy-fast_fast_read_slices",
                    "args": {
                        "slices": [
                            {"path": str(f1), "ranges": []},
                        ],
                        "lineRanges": [f"{f2}:bad-range"],
                    },
                },
            },
        )
        events = self._funnel_events()
        statuses = {e.get("status") for e in events}
        self.assertIn("unknown_width", statuses)
        self.assertIn("parse_error", statuses)
        # Both files had unknown width; record it without revoking permission.
        self.assertTrue(any(e.get("event") == "read_route_hint" for e in events))
        self.assertFalse(any(e.get("decision") == "deny" for e in events))

    def test_post_tool_failure_signals_and_command_spoofing_protection(self) -> None:
        os.environ["AGY_BRIDGE_GUARD_MODE"] = "enforce"
        f1 = _write_lines_file(self.work_dir / "sp1.py", 330)
        f2 = _write_lines_file(self.work_dir / "sp2.py", 330)
        conv = {"conversationId": "conv-spoof", "cwd": str(self.work_dir)}

        agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {**conv, "toolCall": {"name": "read_file", "args": {"Path": str(f1)}}},
        )

        # Spoofed command strings must NOT transition state
        spoof_cmds = [
            'echo "agy-bridge pack --task x"',
            "# agy-bridge pack --task x",
            'echo "ok && agy-bridge relay --mode auto --task x"',
            'python3 -c "print(\'agy-bridge pack\')"',
            'agy-bridge status --note "agy-bridge collect"',
        ]
        for sc in spoof_cmds:
            agy_guard.evaluate_hook(
                "agy",
                "PostToolUse",
                {**conv, "toolCall": {"name": "run_command", "args": {"CommandLine": sc}}},
            )
        self.assertEqual(
            agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {**conv, "toolCall": {"name": "read_file", "args": {"Path": str(f2)}}},
            )["decision"],
            "allow",
        )
        self.assertEqual([e for e in self._funnel_events() if e["event"] == "guard_decision"][-1]["action"], "nudge")

        # Failed pack (various failure payloads) must NOT unlock
        failure_payloads = [
            {"is_error": True},
            {"tool_response": {"is_error": True}},
            {"tool_response": {"exitCode": 2}},
            {"tool_response": {"returncode": 1}},
            {"tool_response": {"output": "Command exited with code 1\nfailed"}},
            {"tool_response": {"text": "Error: rclone failed"}},
        ]
        for fp_extra in failure_payloads:
            agy_guard.evaluate_hook(
                "agy",
                "PostToolUse",
                {
                    **conv,
                    **fp_extra,
                    "toolCall": {"name": "run_command", "args": {"CommandLine": "agy-bridge pack --task x"}},
                },
            )
        self.assertEqual(
            agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {**conv, "toolCall": {"name": "read_file", "args": {"Path": str(f2)}}},
            )["decision"],
            "allow",
        )
        self.assertEqual([e for e in self._funnel_events() if e["event"] == "guard_decision"][-1]["cum_read_lines"], 660)
        self.assertFalse(any(e["event"] == "bridge_started" for e in self._funnel_events()))

        # Real prefixed env + python3 -B bridge.py pack unlocks
        agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {
                **conv,
                "tool_response": {"exit_code": 0, "output": "Command exited with code 0\npacked"},
                "toolCall": {
                    "name": "run_command",
                    "args": {"CommandLine": "AGY_TEST=1 python3 -B /opt/agy/bridge.py pack --task x"},
                },
            },
        )
        self.assertEqual(
            agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {**conv, "toolCall": {"name": "read_file", "args": {"Path": str(f2)}}},
            ),
            {"decision": "allow"},
        )

        # Failed collect and spoofed echo collect must NOT close episode
        agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {
                **conv,
                "tool_response": {"exitCode": 1, "output": "Error: lease mismatch"},
                "toolCall": {"name": "run_command", "args": {"CommandLine": "agy-bridge collect --task x"}},
            },
        )
        agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {**conv, "toolCall": {"name": "run_command", "args": {"CommandLine": 'echo "agy-bridge collect"'}}},
        )
        # Stop still sees in_progress uncollected
        agy_guard.evaluate_hook("agy", "Stop", conv)
        self.assertTrue(
            any(e.get("status") == "pack_or_relay_uncollected" for e in self._funnel_events())
        )

    def test_hardlink_symlink_dedup_and_tool_use_id_idempotency(self) -> None:
        os.environ["AGY_BRIDGE_GUARD_MODE"] = "enforce"
        real_f1 = _write_lines_file(self.work_dir / "hl_base.py", 340)
        sym_f1 = self.work_dir / "hl_sym.py"
        sym_f1.symlink_to(real_f1)
        hard_f1 = self.work_dir / "hl_hard.py"
        os.link(real_f1, hard_f1)
        f2 = _write_lines_file(self.work_dir / "hl_2.py", 340)
        f3 = _write_lines_file(self.work_dir / "hl_3.py", 340)

        conv = {"conversationId": "conv-inode", "cwd": str(self.work_dir)}
        # Relative path, symlink, and hardlink to same file count as 1 large file; f2 -> #2 hint
        for candidate in ("hl_base.py", str(sym_f1), str(hard_f1), str(real_f1)):
            self.assertEqual(
                agy_guard.evaluate_hook(
                    "agy",
                    "PreToolUse",
                    {**conv, "toolCall": {"name": "read_file", "args": {"Path": candidate}}},
                ),
                {"decision": "allow"},
            )
        self.assertEqual(
            agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {**conv, "toolCall": {"name": "read_file", "args": {"Path": str(f2)}}},
            )["decision"],
            "allow",
        )
        self.assertEqual([e for e in self._funnel_events() if e["event"] == "guard_decision"][-1]["action"], "nudge")

        # tool_use_id idempotency: PreToolUse + PostToolUse share same id without blocking PostToolUse,
        # and duplicate PostToolUse with same id does not double-increment episode_id
        conv_idem = {"conversationId": "conv-idem", "cwd": str(self.work_dir)}
        agy_guard.evaluate_hook(
            "claude",
            "PreToolUse",
            {
                "session_id": "conv-idem",
                "cwd": str(self.work_dir),
                "tool_use_id": "tu-1",
                "tool_name": "Read",
                "tool_input": {"file_path": str(real_f1)},
            },
        )
        # Duplicate PostToolUse with same tool_use_id for collect
        for _ in range(3):
            agy_guard.evaluate_hook(
                "claude",
                "PostToolUse",
                {
                    "session_id": "conv-idem",
                    "cwd": str(self.work_dir),
                    "tool_use_id": "tu-collect-1",
                    "tool_name": "Bash",
                    "tool_input": {"command": "agy-bridge collect --task x"},
                    "tool_response": {"exit_code": 0},
                },
            )
        collect_events = [e for e in self._funnel_events() if e.get("event_type") == "bridge_collected"]
        self.assertEqual(len(collect_events), 1)
        self.assertEqual(collect_events[0]["episode_id"], 1)

        # PreToolUse + PostToolUse with SAME toolCall.id on pack still transitions state
        agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                **conv_idem,
                "toolCall": {"id": "tc-pack-1", "name": "run_command", "args": {"CommandLine": "agy-bridge pack --task y"}},
            },
        )
        agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {
                **conv_idem,
                "toolCall": {"id": "tc-pack-1", "name": "run_command", "args": {"CommandLine": "agy-bridge pack --task y"}},
            },
        )
        state_path = (
            self.home_dir
            / ".cache"
            / "agy-guard"
            / "sessions"
            / agy_guard._session_key_filename("agy", conv_idem)
        )
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["bridge_status"], "in_progress")

    def test_user_request_extraction_negation_and_self_debug_budget_not_exempt(self) -> None:
        # 1) <CONTEXT_SUMMARY> mentioning blind audit / full-repo must NOT trigger when <USER_REQUEST> is small
        wrapped_small = (
            "<CONTEXT_SUMMARY>Earlier we did 全库梳理 and blind audit.</CONTEXT_SUMMARY>\n"
            "<USER_REQUEST>把 README 里的拼写改一下</USER_REQUEST>"
        )
        self.assertEqual(
            agy_guard.evaluate_hook(
                "agy",
                "PreInvocation",
                {"conversationId": "p-wrap-1", "cwd": str(self.work_dir), "lastUserInput": wrapped_small},
            ),
            {},
        )

        # 2) <USER_REQUEST> with heavy intent DOES trigger
        wrapped_heavy = (
            "<CONTEXT_SUMMARY>ok</CONTEXT_SUMMARY>\n"
            "<USER_REQUEST>请做全库梳理并做架构摸底</USER_REQUEST>"
        )
        res_heavy = agy_guard.evaluate_hook(
            "agy",
            "PreInvocation",
            {"conversationId": "p-wrap-2", "cwd": str(self.work_dir), "lastUserInput": wrapped_heavy},
        )
        self.assertIn("injectSteps", res_heavy)

        # 3) Explicit negations do NOT trigger heavy intent nudge
        for neg_prompt in (
            "不要 deep research，直接改这一行",
            "这次无需盲审",
            "不用盲审，只跑单测",
            "skip blind audit and fix typo",
        ):
            self.assertEqual(
                agy_guard.evaluate_hook(
                    "agy",
                    "PreInvocation",
                    {"conversationId": f"p-neg-{hash(neg_prompt)}", "cwd": str(self.work_dir), "lastUserInput": neg_prompt},
                ),
                {},
                msg=f"Unexpected nudge for negated prompt: {neg_prompt}",
            )

        # 4) _is_bridge_self_debug skips prompt nudge ONLY, NEVER exempts PreToolUse budget
        os.environ["AGY_BRIDGE_GUARD_MODE"] = "enforce"
        conv_dbg = {"conversationId": "p-self-dbg", "cwd": str(self.work_dir)}
        self.assertEqual(
            agy_guard.evaluate_hook(
                "agy",
                "PreInvocation",
                {**conv_dbg, "lastUserInput": "fix agy-gemini-bridge hook csv edge"},
            ),
            {},
        )
        files = [_write_lines_file(self.work_dir / f"dbg_{i}.py", 330) for i in range(2)]
        self.assertEqual(
            agy_guard.evaluate_hook("agy", "PreToolUse", {**conv_dbg, "toolCall": {"name": "read_file", "args": {"Path": str(files[0])}}}),
            {"decision": "allow"},
        )
        self.assertEqual(
            agy_guard.evaluate_hook("agy", "PreToolUse", {**conv_dbg, "toolCall": {"name": "read_file", "args": {"Path": str(files[1])}}})["decision"],
            "allow",
        )
        self.assertEqual([e for e in self._funnel_events() if e["event"] == "guard_decision"][-1]["action"], "nudge")


class TestObservabilitySchemaV2Contracts(GuardBaseTestCase):
    _RFC3339_Z_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

    def _assert_common_v2_fields(self, ev: dict) -> None:
        self.assertEqual(ev["schema_version"], 2)
        self.assertEqual(uuid.UUID(ev["event_id"]).version, 4)
        self.assertRegex(ev["ts"], self._RFC3339_Z_RE)
        self.assertEqual(ev["ts"], ev["ts_utc"])
        self.assertRegex(ev["date_local"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertIsInstance(ev["event"], str)
        self.assertRegex(ev["workspace_hash"], r"^[0-9a-f]{12}$")
        self.assertTrue(ev["episode_id"] is None or isinstance(ev["episode_id"], int))
        self.assertIn(ev["mode"], agy_guard.VALID_MODES)
        self.assertIsInstance(ev["synthetic"], bool)
        self.assertEqual(ev["guard_version"], agy_guard.GUARD_VERSION)
        self.assertEqual(ev["policy_version"], agy_guard.POLICY_VERSION)

    def test_contract_a_path_resolution_four_env_combos_and_clean_stdout(self) -> None:
        # 1) Default: neither AGY_BRIDGE_TELEMETRY_DIR nor root env vars set
        with mock.patch.dict(os.environ, {"HOME": str(self.home_dir)}, clear=False):
            for key in ("AGY_BRIDGE_TELEMETRY_DIR", "AGY_GEMINI_BRIDGE_ROOT", "AGY_BRIDGE_ROOT"):
                os.environ.pop(key, None)
            expected_default = (
                self.home_dir / ".local" / "share" / "agy-gemini-bridge" / "telemetry" / "guard_funnel.jsonl"
            ).resolve()
            self.assertEqual(Path(agy_guard._telemetry_file_path()).resolve(), expected_default)

        # 2) Compat alias AGY_BRIDGE_ROOT only -> <resolved_root>.parent / telemetry
        alias_root = self.work_dir / "alias_area" / "bridge_work"
        with mock.patch.dict(
            os.environ,
            {"HOME": str(self.home_dir), "AGY_BRIDGE_ROOT": str(alias_root)},
            clear=False,
        ):
            os.environ.pop("AGY_BRIDGE_TELEMETRY_DIR", None)
            os.environ.pop("AGY_GEMINI_BRIDGE_ROOT", None)
            self.assertEqual(
                Path(agy_guard._telemetry_file_path()).resolve(),
                (alias_root.parent / "telemetry" / "guard_funnel.jsonl").resolve(),
            )

        # 3) Canonical AGY_GEMINI_BRIDGE_ROOT beats differing AGY_BRIDGE_ROOT, and stdout stays clean
        canon_root = self.work_dir / "canon_area" / "bridge_work"
        with mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home_dir),
                "AGY_GEMINI_BRIDGE_ROOT": str(canon_root),
                "AGY_BRIDGE_ROOT": str(alias_root),
            },
            clear=False,
        ):
            os.environ.pop("AGY_BRIDGE_TELEMETRY_DIR", None)
            self.assertEqual(
                Path(agy_guard._telemetry_file_path()).resolve(),
                (canon_root.parent / "telemetry" / "guard_funnel.jsonl").resolve(),
            )
            env_sub = dict(os.environ)
            proc = subprocess.run(
                ["python3", "-B", str(GUARD_SCRIPT), "--platform", "agy", "--event", "PreInvocation"],
                input=json.dumps({"conversationId": "c-env", "cwd": str(self.work_dir), "lastUserInput": "short task"}),
                text=True,
                capture_output=True,
                env=env_sub,
                check=False,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(json.loads(proc.stdout.strip()), {})
            self.assertEqual(len(proc.stdout.strip().splitlines()), 1)

        # 4) Explicit AGY_BRIDGE_TELEMETRY_DIR overrides both root vars
        override_dir = self.work_dir / "explicit_telem"
        with mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home_dir),
                "AGY_BRIDGE_TELEMETRY_DIR": str(override_dir),
                "AGY_GEMINI_BRIDGE_ROOT": str(canon_root),
                "AGY_BRIDGE_ROOT": str(alias_root),
            },
            clear=False,
        ):
            self.assertEqual(
                Path(agy_guard._telemetry_file_path()).resolve(),
                (override_dir / "guard_funnel.jsonl").resolve(),
            )

    def test_contract_b_schema_v2_decision_id_cross_link_and_zero_leakage(self) -> None:
        self.assertEqual(agy_guard.POLICY_VERSION, "3.5.0-autopilot")
        self.assertEqual(agy_guard.DEFAULT_FUNNEL_MAX_BYTES, 15 * 1024 * 1024)
        self.assertEqual(agy_guard.DEFAULT_FUNNEL_MAX_ARCHIVES, 5)
        os.environ["AGY_BRIDGE_GUARD_MODE"] = "enforce"
        conv = {"conversationId": "conv-v2-e2e", "cwd": str(self.work_dir)}

        secret_prompt_token = "SECRET_PROMPT_BODY_9911"
        secret_cmd_token = "SECRET_CMD_ARG_8822"
        f_small = _write_lines_file(self.work_dir / "small_v2.py", 120)
        f1 = _write_lines_file(self.work_dir / "v2_1.py", 330)
        f2 = _write_lines_file(self.work_dir / "v2_2.py", 330)
        f3 = _write_lines_file(self.work_dir / "v2_3.py", 330)
        wl_skill = _write_lines_file(self.work_dir / "skills" / "demo" / "SKILL.md", 350)

        # 1) Normal prompt -> guard_decision(below_threshold, candidate=False, eligible=False)
        agy_guard.evaluate_hook("agy", "PreInvocation", {**conv, "lastUserInput": f"edit typo {secret_prompt_token}"})

        # 2) Heavy intent prompt -> guard_decision(nudge) + prompt_nudge sharing decision_id; repeat deduped
        heavy_input = f"请做全库梳理 {secret_prompt_token}"
        agy_guard.evaluate_hook("agy", "PreInvocation", {**conv, "lastUserInput": heavy_input})
        agy_guard.evaluate_hook("agy", "PreInvocation", {**conv, "lastUserInput": heavy_input})

        # 3) Whitelisted PreToolUse -> produces ZERO guard_decision events
        count_before_wl = len(self._funnel_events())
        agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {**conv, "toolCall": {"name": "read_file", "args": {"Path": str(wl_skill)}}},
        )
        self.assertEqual(len(self._funnel_events()), count_before_wl)

        # 4) Sliced read & <=300-line file -> sliced_within_budget & below_threshold (eligible=False)
        agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {**conv, "toolCall": {"name": "read_file", "args": {"Path": str(f1), "StartLine": 1, "EndLine": 100}}},
        )
        agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {**conv, "toolCall": {"name": "read_file", "args": {"Path": str(f_small)}}},
        )

        # 5) 2 large files + duplicate toolCall.id -> f1 (below_threshold, eligible=True), f2 (route hint + decision_id match)
        for idx, fp in enumerate((f1, f2)):
            tid = f"tc-v2-{idx}"
            agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {**conv, "toolCall": {"id": tid, "name": "read_file", "args": {"Path": str(fp)}}},
            )
            # Duplicate tool id must not emit duplicate guard_decision/read_route_hint
            agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {**conv, "toolCall": {"id": tid, "name": "read_file", "args": {"Path": str(fp)}}},
            )

        # 6) pack -> bridge_started (links last_decision_id), then in_progress wide read, then collect -> bridge_collected, then Stop
        agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {**conv, "toolCall": {"name": "run_command", "args": {"CommandLine": f"agy-bridge pack --note {secret_cmd_token}"}}},
        )
        agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {**conv, "toolCall": {"name": "read_file", "args": {"Path": str(f2)}}},
        )
        agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {**conv, "toolCall": {"name": "run_command", "args": {"CommandLine": f"agy-bridge collect --note {secret_cmd_token}"}}},
        )
        agy_guard.evaluate_hook("agy", "Stop", conv)
        # Second Stop on idle session -> not_applicable
        agy_guard.evaluate_hook("agy", "Stop", conv)

        # 7) Separate session with unknown_width sharing decision_id
        conv_unk = {"conversationId": "conv-v2-unk", "cwd": str(self.work_dir)}
        agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                **conv_unk,
                "toolCall": {
                    "name": "mcp_agy-fast_fast_read_slices",
                    "args": {"slices": [{"path": str(f_small), "ranges": []}], "lineRanges": [f"{f1}:bad"]},
                },
            },
        )

        events = self._funnel_events()
        self.assertGreaterEqual(len(events), 10)
        for ev in events:
            self._assert_common_v2_fields(ev)

        serialized = "\n".join(json.dumps(e, ensure_ascii=False) for e in events)
        self.assertNotIn(secret_prompt_token, serialized)
        self.assertNotIn(secret_cmd_token, serialized)
        self.assertNotIn(str(self.work_dir), serialized)
        self.assertNotIn(str(self.home_dir), serialized)

        decisions = [e for e in events if e["event"] == "guard_decision"]
        for dec in decisions:
            self.assertEqual(uuid.UUID(dec["decision_id"]).version, 4)
            self.assertIn(dec["action"], agy_guard.VALID_DECISION_ACTIONS)
            self.assertIn(dec["reason"], agy_guard.VALID_DECISION_REASONS)
            self.assertIsInstance(dec["candidate"], bool)
            self.assertIsInstance(dec["eligible"], bool)
            self.assertIsInstance(dec["unknown_width"], bool)

        # Cross-link prompt_nudge <-> guard_decision
        nudge_decs = [d for d in decisions if d["action"] == "nudge" and not d.get("tool")]
        nudge_obs = [e for e in events if e["event"] == "prompt_nudge"]
        self.assertEqual(len(nudge_decs), 1)
        self.assertEqual(len(nudge_obs), 1)
        self.assertEqual(nudge_obs[0]["decision_id"], nudge_decs[0]["decision_id"])

        # Cross-link route hint and decision, exactly once despite the retry.
        read_decs = [d for d in decisions if d["action"] == "nudge" and d.get("tool") == "read_file"]
        hints = [e for e in events if e["event"] == "read_route_hint"]
        self.assertEqual(len(read_decs), 1)
        self.assertEqual(len(hints), 1)
        self.assertEqual(hints[0]["decision_id"], read_decs[0]["decision_id"])
        self.assertEqual(read_decs[0]["reason"], "large_file_budget_reached")
        self.assertFalse(any(e["event"] == "deny" for e in events))

        # Bridge started / collected link episode and last route decision.
        started = [e for e in events if e["event"] == "bridge_started"]
        collected = [e for e in events if e["event"] == "bridge_collected"]
        self.assertEqual(len(started), 1)
        self.assertEqual(len(collected), 1)
        self.assertEqual(started[0]["episode_id"], 1)
        self.assertEqual(collected[0]["episode_id"], 1)
        self.assertEqual(started[0]["last_decision_id"], read_decs[0]["decision_id"])
        self.assertEqual(collected[0]["last_decision_id"], read_decs[0]["decision_id"])

        # Bridge in progress reason emitted once
        self.assertTrue(any(d["reason"] == "bridge_in_progress" and not d["eligible"] for d in decisions))

        # Stop audits have valid UUID4 audit_id and finite result
        stop_audits = [e for e in events if e["event"] == "stop_audit"]
        self.assertEqual([s["result"] for s in stop_audits], ["collected", "not_applicable"])
        for sa in stop_audits:
            self.assertEqual(uuid.UUID(sa["audit_id"]).version, 4)
            self.assertIn(sa["result"], agy_guard.VALID_STOP_AUDIT_RESULTS)
            self.assertEqual(sa["status"], sa["result"])

        # Unknown width observation shares decision_id with its guard_decision
        unk_decs = [d for d in decisions if d["unknown_width"]]
        unk_obs = [e for e in events if e["event"] == "unknown_width"]
        self.assertEqual(len(unk_decs), 1)
        self.assertEqual(len(unk_obs), 2)
        for uo in unk_obs:
            self.assertEqual(uo["decision_id"], unk_decs[0]["decision_id"])

    def test_contract_c_synthetic_atomic_rotation_concurrency_and_fail_open(self) -> None:
        # 1) AGY_BRIDGE_SYNTHETIC truthy values and payload marker
        for raw_val in ("1", "true", "YES", " on "):
            with mock.patch.dict(os.environ, {"AGY_BRIDGE_SYNTHETIC": raw_val}):
                agy_guard._record_funnel_event({"event": "guard_decision", "mode": "shadow"}, {"cwd": str(self.work_dir)})
        with mock.patch.dict(os.environ, {"AGY_BRIDGE_SYNTHETIC": "0"}):
            agy_guard._record_funnel_event(
                {"event": "guard_decision", "mode": "shadow"},
                {"cwd": str(self.work_dir), "synthetic": True},
            )
            agy_guard._record_funnel_event(
                {"event": "guard_decision", "mode": "shadow"},
                {"cwd": str(self.work_dir), "synthetic": False},
            )

        syn_events = self._funnel_events()
        self.assertEqual([e["synthetic"] for e in syn_events], [True, True, True, True, True, False])

        # 2) Small-threshold rotation (simulating 15 MiB) keeps active + .1..5 max and no .6
        (self.telem_dir / "guard_funnel.jsonl").unlink()
        with mock.patch.dict(os.environ, {"AGY_GUARD_FUNNEL_MAX_BYTES": "650", "AGY_BRIDGE_SYNTHETIC": "1"}):
            for idx in range(40):
                agy_guard._record_funnel_event(
                    {
                        "event": "guard_decision",
                        "mode": "shadow",
                        "episode_id": idx,
                        "decision_id": str(uuid.uuid4()),
                        "candidate": False,
                        "eligible": False,
                        "unknown_width": False,
                        "action": "none",
                        "reason": "below_threshold",
                    },
                    {"cwd": str(self.work_dir)},
                )

        active = self.telem_dir / "guard_funnel.jsonl"
        self.assertTrue(active.is_file())
        for k in range(1, 6):
            self.assertTrue((self.telem_dir / f"guard_funnel.jsonl.{k}").is_file())
        self.assertFalse((self.telem_dir / "guard_funnel.jsonl.6").exists())
        self.assertTrue((self.telem_dir / ".guard_funnel.lock").is_file())

        # 3) Concurrent writes across rotations produce zero torn lines and zero errors
        errors: list[BaseException] = []

        def _rot_worker(tid: int) -> None:
            try:
                for step in range(8):
                    agy_guard._record_funnel_event(
                        {
                            "event": "guard_decision",
                            "mode": "shadow",
                            "episode_id": tid * 100 + step,
                            "decision_id": str(uuid.uuid4()),
                            "candidate": False,
                            "eligible": False,
                            "unknown_width": False,
                            "action": "none",
                            "reason": "below_threshold",
                        },
                        {"cwd": str(self.work_dir)},
                    )
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        with mock.patch.dict(os.environ, {"AGY_GUARD_FUNNEL_MAX_BYTES": "650", "AGY_BRIDGE_SYNTHETIC": "1"}):
            threads = [threading.Thread(target=_rot_worker, args=(i,)) for i in range(6)]
            for th in threads:
                th.start()
            for th in threads:
                th.join()

        self.assertEqual(errors, [])
        all_ids: list[str] = []
        for suffix in ("", ".1", ".2", ".3", ".4", ".5"):
            fpath = self.telem_dir / f"guard_funnel.jsonl{suffix}"
            if fpath.is_file():
                for line in fpath.read_text(encoding="utf-8").splitlines():
                    parsed = json.loads(line)
                    self._assert_common_v2_fields(parsed)
                    self.assertTrue(parsed["synthetic"])
                    all_ids.append(parsed["event_id"])
        self.assertEqual(len(all_ids), len(set(all_ids)))

        # 4) Write/rotation failure is strictly fail-open and logged to guard_errors.log
        blocked_telem = self.work_dir / "not_a_dir"
        blocked_telem.write_text("file-blocking-mkdir", encoding="utf-8")
        with mock.patch.dict(os.environ, {"AGY_BRIDGE_TELEMETRY_DIR": str(blocked_telem)}):
            res = agy_guard.evaluate_hook(
                "agy",
                "PreInvocation",
                {"conversationId": "conv-err", "cwd": str(self.work_dir), "lastUserInput": "normal prompt"},
            )
            self.assertEqual(res, {})
        err_log = self.home_dir / ".cache" / "agy-guard" / "guard_errors.log"
        self.assertTrue(err_log.is_file())
        self.assertIn("guard_decision", err_log.read_text(encoding="utf-8"))


class TestGuardV240Upgrades(GuardBaseTestCase):
    def test_intent_recall_12_heavy_and_zero_false_positives(self) -> None:
        heavy_prompts = [
            "帮我做一次全库梳理和深度调研",
            "帮我写一篇关于 OpenClaw 的英文 X 长文，配架构图",
            "帮我起草一篇关于 Antigravity 新条款的英文 Thread 推文",
            "帮我全面审查一下这个项目的代码和架构设计",
            "帮我调研一下 GitHub Trending 上最近爆火的几个 CLI 项目",
            "帮我写一份完整的技术方案和设计文档",
            "帮我分析一下这些日志为什么额度掉这么快",
            "请深入阅读这几个文档并总结核心要点",
            "Run a repo-wide blind audit and deep research on this stack",
            "Draft a 2500-word X article comparing CLI-Anything and stitch-skills",
            "Review the entire architecture and write a refactor proposal",
            "Analyze these telemetry logs to see why 429 spikes happened",
        ]
        light_or_neg = [
            "把 package.json 第 12 行的版本号改成 0.8.1",
            "Fix the typo on line 42 of src/cli.mjs",
            "帮我做全库梳理，但是不用 bridge",
            "今天不要做深度调研，直接改这一个函数就行",
            "不要做代码审查，帮我把 src/cli.mjs 第 10 行改一下",
            "排查一下 agy_guard.py 第 50 行报错",
        ]
        for idx, text in enumerate(heavy_prompts):
            res = agy_guard.evaluate_hook(
                "agy",
                "PreInvocation",
                {"conversationId": f"h-{idx}", "cwd": str(self.work_dir), "lastUserInput": text},
            )
            self.assertTrue(res.get("injectSteps"), f"Missed heavy prompt: {text}")
        for idx, text in enumerate(light_or_neg):
            res = agy_guard.evaluate_hook(
                "agy",
                "PreInvocation",
                {"conversationId": f"l-{idx}", "cwd": str(self.work_dir), "lastUserInput": text},
            )
            self.assertEqual(res, {}, f"False positive on light/negated prompt: {text}")

    def test_advisory_mode_gradual_nudge_and_warn_once_deny(self) -> None:
        os.environ["AGY_BRIDGE_GUARD_MODE"] = "advisory"
        files = [_write_lines_file(self.work_dir / f"adv_{i}.py", 320) for i in range(2)]
        conv = {"conversationId": "conv-adv", "cwd": str(self.work_dir)}

        # File #1: PreToolUse allows and queues carryover_nudge_msg (AGY PostToolUse strips injectSteps)
        self.assertEqual(
            agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {**conv, "toolCall": {"id": "t1", "name": "read_file", "args": {"Path": str(files[0])}}},
            ),
            {"decision": "allow"},
        )
        post1 = agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {**conv, "toolCall": {"id": "t1", "name": "read_file", "args": {"Path": str(files[0])}}},
        )
        self.assertEqual(post1, {})

        # File #2 allows, suggests exploration, and retains the soft carryover.
        pre2 = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {**conv, "toolCall": {"id": "t2", "name": "read_file", "args": {"Path": str(files[1])}}},
        )
        self.assertEqual(pre2["decision"], "allow")
        self.assertIn("read_slices", json.dumps(pre2))
        next_turn = agy_guard.evaluate_hook(
            "agy",
            "PreInvocation",
            {**conv, "lastUserInput": "continue checking"},
        )
        self.assertIn("injectSteps", next_turn)

    def test_cumulative_budget_medium_files_slices_and_minified_json(self) -> None:
        os.environ["AGY_BRIDGE_GUARD_MODE"] = "enforce"

        # 1) 4 medium 250-line files = 1000 lines -> hits 900-line cumulative hard limit on #4
        med_files = [_write_lines_file(self.work_dir / f"med_{i}.py", 250) for i in range(4)]
        for idx, fp in enumerate(med_files):
            res = agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {
                    "conversationId": "conv-med",
                    "cwd": str(self.work_dir),
                    "toolCall": {"id": f"m{idx}", "name": "read_file", "args": {"Path": str(fp)}},
                },
            )
            if idx < 3:
                self.assertEqual(res, {"decision": "allow"})
            else:
                self.assertEqual(res.get("decision"), "allow")
                self.assertIn("Cumulative context budget", json.dumps(res))

        # 2) Repeated <=150-line slices on one 800-line file (>= 220 lines) promotes into large_files
        big_single = _write_lines_file(self.work_dir / "big_single.py", 800)
        for idx, (s, e) in enumerate(((1, 150), (151, 300))):
            self.assertEqual(
                agy_guard.evaluate_hook(
                    "agy",
                    "PreToolUse",
                    {
                        "conversationId": "conv-promote",
                        "cwd": str(self.work_dir),
                        "toolCall": {
                            "id": f"sp{idx}",
                            "name": "read_file",
                            "args": {"Path": str(big_single), "StartLine": s, "EndLine": e},
                        },
                    },
                ),
                {"decision": "allow"},
            )
        # Next distinct wide >300-line file triggers #2 hint because big_single promoted
        other1 = _write_lines_file(self.work_dir / "other1.py", 320)
        res_hint = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                "conversationId": "conv-promote",
                "cwd": str(self.work_dir),
                "toolCall": {"id": "sp3", "name": "read_file", "args": {"Path": str(other1)}},
            },
        )
        self.assertEqual(res_hint.get("decision"), "allow")
        self.assertIn("quick_outline", json.dumps(res_hint))

        # 3) Minified 60KB single-line JSON triggers 45 KiB CUM_BYTES_HARD_LIMIT
        big_json = self.work_dir / "minified_60k.json"
        big_json.write_text('{"data":"' + ("x" * (60 * 1024)) + '"}', encoding="utf-8")
        res_json = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                "conversationId": "conv-json",
                "cwd": str(self.work_dir),
                "toolCall": {"id": "js1", "name": "read_file", "args": {"Path": str(big_json)}},
            },
        )
        self.assertEqual(res_json.get("decision"), "allow")
        self.assertIn("Minified", json.dumps(res_json))

    def test_macos_ego_browser_probe_in_session_start(self) -> None:
        fake_ego = self.home_dir / ".local" / "bin" / "ego-browser"
        fake_ego.parent.mkdir(parents=True, exist_ok=True)
        fake_ego.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_ego.chmod(0o755)
        with mock.patch.dict(os.environ, {"AGY_BRIDGE_EGO_BROWSER": str(fake_ego)}):
            agy_guard.evaluate_hook(
                "agy", "SessionStart", {"conversationId": "ego-s1", "cwd": str(self.work_dir)}
            )
        cached = json.loads(Path(agy_guard._env_cache_path(str(self.work_dir))).read_text(encoding="utf-8"))
        self.assertTrue(cached["ego_browser"]["installed"])
        self.assertTrue(cached["ego_browser"]["executable"])
        self.assertNotIn(str(self.home_dir), json.dumps(cached))

    def test_session_start_and_preinvocation_zero_daemon_spawn_regression(self) -> None:
        cfg_dir = self.home_dir / ".config" / "agy-gemini-bridge"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_path = cfg_dir / "guard.json"
        conv = {"conversationId": "no-spawn-conv", "cwd": str(self.work_dir)}

        cases = [
            # Case 1: explicit existing-only even if AUTO_WARM is unset and auto_warm_daemon=True in file
            (
                {"mode": "advisory", "autopilot": True, "browser_policy": "existing-only", "auto_warm_daemon": True},
                {"AGY_BRIDGE_AUTO_WARM": "", "AGY_BRIDGE_BROWSER_POLICY": ""},
            ),
            # Case 2: warm-pool in config, but AGY_BRIDGE_AUTO_WARM=0 blocks spawn
            (
                {"mode": "advisory", "autopilot": True, "browser_policy": "warm-pool", "auto_warm_daemon": True},
                {"AGY_BRIDGE_AUTO_WARM": "0", "AGY_BRIDGE_BROWSER_POLICY": ""},
            ),
            # Case 3: default existing-first with auto_warm_daemon omitted -> safe default False, zero spawn
            (
                {"mode": "advisory", "autopilot": True},
                {"AGY_BRIDGE_AUTO_WARM": "", "AGY_BRIDGE_BROWSER_POLICY": ""},
            ),
        ]
        for idx, (cfg_data, env_overrides) in enumerate(cases):
            cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")
            with mock.patch.dict(os.environ, env_overrides, clear=False):
                if env_overrides.get("AGY_BRIDGE_AUTO_WARM") == "":
                    os.environ.pop("AGY_BRIDGE_AUTO_WARM", None)
                if env_overrides.get("AGY_BRIDGE_BROWSER_POLICY") == "":
                    os.environ.pop("AGY_BRIDGE_BROWSER_POLICY", None)
                with mock.patch("subprocess.Popen") as spy_popen:
                    agy_guard.evaluate_hook("agy", "SessionStart", {**conv, "conversationId": f"ns-s-{idx}"})
                    agy_guard.evaluate_hook(
                        "agy",
                        "PreInvocation",
                        {
                            "conversationId": f"ns-p-{idx}",
                            "cwd": str(self.work_dir),
                            "lastUserInput": "请做全库梳理并给出架构评审",
                        },
                    )
                    self.assertEqual(spy_popen.call_count, 0, f"Unexpected Popen calls in case {idx}: {spy_popen.call_args_list}")


class TestGuardV270Upgrades(GuardBaseTestCase):
    def test_whole_prompt_normalization_repo_planning_mixed_anchor_and_worker_exempt(self) -> None:
        # 1) Chinese blockquote + multi-clause repo_planning -> heavy + 4 Neon / XHigh
        p_cn = "> 批准合并，然后请你阅读最新的roadmap以及排期矩阵文档，给出本对话接下去的执行规划"
        res_cn = agy_guard.classify_prompt_intent(p_cn)
        self.assertTrue(res_cn["would_nudge"])
        self.assertEqual(res_cn["tier"], "heavy")
        self.assertEqual(res_cn["reason"], "heavy_intent_prompt")
        self.assertTrue(res_cn["repo_planning"])
        self.assertFalse(res_cn["execution_writing"])
        self.assertEqual(res_cn["recommended_model"], "4 Neon")
        self.assertEqual(res_cn["recommended_thinking"], "XHigh")
        self.assertEqual(res_cn["role_label"], "4 Neon / XHigh")
        self.assertFalse(res_cn["normalized_text"].startswith(">"))
        self.assertGreaterEqual(len(res_cn["clauses"]), 2)
        self.assertIn('bridge_run(project=".", files=[...], model="4 Neon", thinking="XHigh", background=True)', res_cn["rendered_nudge"])
        self.assertIn("reuses attached Chrome when invoked; no warm pool", res_cn["rendered_nudge"])
        self.assertNotIn("fast warm pool", res_cn["rendered_nudge"])

        # 2) <USER_REQUEST> + blockquote English roadmap planning -> heavy + 4 Neon / XHigh
        p_en = (
            "<CONTEXT_SUMMARY>ignore this</CONTEXT_SUMMARY>\n"
            "<USER_REQUEST>\n> Read the latest roadmap and schedule matrix docs and provide an execution plan\n</USER_REQUEST>"
        )
        res_en = agy_guard.classify_prompt_intent(p_en)
        self.assertTrue(res_en["would_nudge"])
        self.assertEqual(res_en["tier"], "heavy")
        self.assertTrue(res_en["repo_planning"])
        self.assertEqual(res_en["recommended_model"], "4 Neon")
        self.assertEqual(res_en["recommended_thinking"], "XHigh")
        self.assertFalse(res_en["normalized_text"].startswith(">"))

        # 3) Mixed light anchor + strong heavy stays heavy; pure light anchor stays none
        res_mix = agy_guard.classify_prompt_intent("fix line 10 AND audit the entire architecture")
        self.assertTrue(res_mix["would_nudge"])
        self.assertEqual(res_mix["tier"], "heavy")
        self.assertEqual(res_mix["recommended_model"], "4 Neon")
        self.assertNotIn("light_edit_anchor", res_mix["penalties"])

        res_pure_light = agy_guard.classify_prompt_intent("fix typo on line 10")
        self.assertFalse(res_pure_light["would_nudge"])
        self.assertEqual(res_pure_light["tier"], "none")
        self.assertIn("light_edit_anchor", res_pure_light["penalties"])

        # 4) Explicit negative override -> override=True, no nudge
        res_ov = agy_guard.classify_prompt_intent("不要用 bridge，直接阅读 roadmap.md")
        self.assertFalse(res_ov["would_nudge"])
        self.assertTrue(res_ov["override"])
        self.assertEqual(res_ov["reason"], "override_local_only")

        # 5) Chinese and English Swarm briefs -> worker_exempt=True and hook returns {}
        worker_briefs = [
            "你是 verifier Swarm 成员，请盲审",
            "[Stage 3 Guard Engine Author] Work STRICTLY inside /tmp/wt",
            "Role: Swarm Worker\nRead roadmap.md and plan",
            "You are this swarm's verifier. Audit the architecture.",
            "You are author-guard, a worker in a swarm. Review docs.",
        ]
        for idx, wb in enumerate(worker_briefs):
            c_wb = agy_guard.classify_prompt_intent(wb)
            self.assertTrue(c_wb["worker_exempt"], f"Expected worker_exempt for: {wb}")
            self.assertFalse(c_wb["would_nudge"])
            hook_out = agy_guard.evaluate_hook(
                "agy",
                "PreInvocation",
                {"conversationId": f"wb-{idx}", "cwd": str(self.work_dir), "lastUserInput": wb},
            )
            self.assertEqual(hook_out, {})

    def test_trigger_sensitivity_presets_and_role_routing(self) -> None:
        # Role routing check
        c_write = agy_guard.classify_prompt_intent("帮我润色一下这段产品发布文案")
        self.assertTrue(c_write["would_nudge"])
        self.assertEqual(c_write["tier"], "everyday")
        self.assertTrue(c_write["execution_writing"])
        self.assertEqual(c_write["recommended_model"], "4 Neon")
        self.assertEqual(c_write["recommended_thinking"], "XHigh")
        self.assertIn("4 Neon", c_write["rendered_nudge"])

        c_qa = agy_guard.classify_prompt_intent("Compare SQLite vs DuckDB for local analytics workloads")
        self.assertTrue(c_qa["would_nudge"])
        self.assertEqual(c_qa["tier"], "everyday")
        self.assertFalse(c_qa["execution_writing"])
        self.assertEqual(c_qa["recommended_model"], "4 Neon")
        self.assertEqual(c_qa["recommended_thinking"], "XHigh")
        self.assertIn("4 Neon", c_qa["rendered_nudge"])
        self.assertIn("XHigh", c_qa["rendered_nudge"])

        # Conservative: raises heavy threshold to >=4 and disables inferred everyday triggers
        c_cons_ev = agy_guard.classify_prompt_intent("Compare SQLite vs DuckDB", sensitivity="conservative")
        self.assertFalse(c_cons_ev["would_nudge"])
        c_cons_med = agy_guard.classify_prompt_intent(
            "帮我分析一下这些日志为什么额度掉这么快", sensitivity="conservative"
        )
        self.assertFalse(c_cons_med["would_nudge"])
        c_cons_strong = agy_guard.classify_prompt_intent(
            "阅读最新的roadmap以及排期矩阵文档，给出本对话接下去的执行规划",
            sensitivity="conservative",
        )
        self.assertTrue(c_cons_strong["would_nudge"])
        self.assertEqual(c_cons_strong["tier"], "heavy")

        # Proactive: promotes score >= 2 action+object to heavy, never triggers on trivial/override/light-anchor
        c_pro_ao = agy_guard.classify_prompt_intent("Review architecture", sensitivity="proactive")
        self.assertTrue(c_pro_ao["would_nudge"])
        self.assertEqual(c_pro_ao["tier"], "heavy")
        for ctrl in ("你好", "git status", "不要用 bridge", "fix typo on line 10", "[Stage 3] worker"):
            self.assertFalse(
                agy_guard.classify_prompt_intent(ctrl, sensitivity="proactive")["would_nudge"],
                f"Proactive false positive on {ctrl!r}",
            )

        # Env / guard.json config integration
        with mock.patch.dict(os.environ, {"AGY_BRIDGE_TRIGGER_SENSITIVITY": "conservative"}):
            self.assertFalse(agy_guard.classify_prompt_intent("Compare SQLite vs DuckDB")["would_nudge"])

    def test_existing_only_and_existing_first_never_bg_dispatch_and_funnel_fields(self) -> None:
        os.environ["AGY_BRIDGE_GUARD_MODE"] = "advisory"
        import sys as _sys
        repo_root = str(Path(__file__).resolve().parent)
        if repo_root not in _sys.path:
            _sys.path.insert(0, repo_root)
        import autopilot  # noqa: E402

        for policy in ("existing-only", "existing-first"):
            with mock.patch.dict(
                os.environ,
                {"AGY_BRIDGE_BROWSER_POLICY": policy, "AGY_BRIDGE_FORCE_BG_DISPATCH": "1"},
            ):
                with mock.patch.object(autopilot, "probe_warm_daemon", return_value=(True, {"running": True})) as spy_probe:
                    with mock.patch.object(autopilot, "spawn_background_job") as spy_spawn:
                        res = agy_guard.evaluate_hook(
                            "agy",
                            "PreInvocation",
                            {
                                "conversationId": f"pol-{policy}",
                                "cwd": str(self.work_dir),
                                "lastUserInput": "Compare SQLite vs DuckDB for local analytics workloads",
                            },
                        )
                        self.assertEqual(spy_probe.call_count, 0)
                        self.assertEqual(spy_spawn.call_count, 0)
                        msg = res["injectSteps"][0]["systemMessage"]["systemMessage"]
                        self.assertNotIn("fast warm pool", msg)
                        if policy == "existing-only":
                            self.assertIn("reuses attached Chrome when invoked; no warm pool", msg)

        # Verify warm-pool + force_bg still enforces local-context safety
        with mock.patch.dict(
            os.environ,
            {"AGY_BRIDGE_BROWSER_POLICY": "warm-pool", "AGY_BRIDGE_FORCE_BG_DISPATCH": "1"},
        ):
            with mock.patch.object(autopilot, "probe_warm_daemon", return_value=(False, {"running": False})):
                with mock.patch.object(autopilot, "spawn_background_job") as spy_spawn_local:
                    agy_guard.evaluate_hook(
                        "agy",
                        "PreInvocation",
                        {
                            "conversationId": "pol-wp-local",
                            "cwd": str(self.work_dir),
                            "lastUserInput": "帮我分析一下 bridge.py 的优缺点",
                        },
                    )
                    self.assertEqual(spy_spawn_local.call_count, 0)

        # Verify warm-pool + daemon_not_running records bg_skip_reason="daemon_not_running"
        with mock.patch.dict(
            os.environ,
            {"AGY_BRIDGE_BROWSER_POLICY": "warm-pool", "AGY_BRIDGE_FORCE_BG_DISPATCH": "0"},
        ):
            with mock.patch.object(autopilot, "probe_warm_daemon", return_value=(False, {"running": False})):
                with mock.patch.object(autopilot, "spawn_background_job") as spy_spawn_down:
                    agy_guard.evaluate_hook(
                        "agy",
                        "PreInvocation",
                        {
                            "conversationId": "pol-wp-down",
                            "cwd": str(self.work_dir),
                            "lastUserInput": "Compare SQLite vs DuckDB for local analytics workloads",
                        },
                    )
                    self.assertEqual(spy_spawn_down.call_count, 0)

        decisions = [e for e in self._funnel_events() if e.get("event") == "guard_decision"]
        self.assertGreaterEqual(len(decisions), 4)
        for dec in decisions:
            self.assertIn("recommended_model", dec)
            self.assertIn("recommended_thinking", dec)
            self.assertIn("trigger_sensitivity", dec)
            self.assertIn("browser_policy", dec)
            self.assertIn("bg_skip_reason", dec)
        skip_reasons = [d["bg_skip_reason"] for d in decisions]
        self.assertIn("existing_chrome_policy", skip_reasons)
        self.assertIn("local_repo_context", skip_reasons)
        self.assertIn("daemon_not_running", skip_reasons)

    def test_pretooluse_dedup_single_file_and_repo_planning_two_doc_budget(self) -> None:
        os.environ["AGY_BRIDGE_GUARD_MODE"] = "enforce"

        # 1) Repeated reads of the exact same 700-line file 3 times do not trigger multi-file or cumulative budget
        single_big = _write_lines_file(self.work_dir / "single_700.md", 700)
        conv_single = {"conversationId": "conv-single-dedup", "cwd": str(self.work_dir)}
        for idx in range(3):
            res = agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {
                    **conv_single,
                    "toolCall": {"id": f"sd-{idx}", "name": "read_file", "args": {"Path": str(single_big)}},
                },
            )
            self.assertEqual(res, {"decision": "allow"}, f"Unexpected block on repeat #{idx + 1} of same file")

        # 2) Under repo_planning episode (tightened 600-line limit), 2 substantial docs (450 lines each) trip on doc #2
        doc1 = _write_lines_file(self.work_dir / "roadmap.md", 450)
        doc2 = _write_lines_file(self.work_dir / "schedule_matrix.md", 450)
        conv_rp = {"conversationId": "conv-repo-plan", "cwd": str(self.work_dir)}
        pre_res = agy_guard.evaluate_hook(
            "agy",
            "PreInvocation",
            {
                **conv_rp,
                "lastUserInput": "> 批准合并，然后请你阅读最新的roadmap以及排期矩阵文档，给出本对话接下去的执行规划",
            },
        )
        self.assertIn("injectSteps", pre_res)

        allow_doc1 = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {**conv_rp, "toolCall": {"id": "rp-1", "name": "read_file", "args": {"Path": str(doc1)}}},
        )
        self.assertEqual(allow_doc1, {"decision": "allow"})

        # Re-reading doc1 is still deduplicated and allowed
        allow_doc1_again = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {**conv_rp, "toolCall": {"id": "rp-1b", "name": "read_file", "args": {"Path": str(doc1)}}},
        )
        self.assertEqual(allow_doc1_again, {"decision": "allow"})

        hint_doc2 = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {**conv_rp, "toolCall": {"id": "rp-2", "name": "read_file", "args": {"Path": str(doc2)}}},
        )
        self.assertEqual(hint_doc2.get("decision"), "allow")
        self.assertIn("read_slices", json.dumps(hint_doc2))

        # Collecting resets episode budget and repo_planning_active
        agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {
                **conv_rp,
                "toolCall": {
                    "id": "rp-collect",
                    "name": "mcp_agy-gemini-bridge_bridge_run",
                    "args": {"project": ".", "files": [str(doc1), str(doc2)], "model": "4 Neon", "thinking": "XHigh"},
                },
            },
        )
        small_a = _write_lines_file(self.work_dir / "post_a.py", 320)
        small_b = _write_lines_file(self.work_dir / "post_b.py", 320)
        self.assertEqual(
            agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {**conv_rp, "toolCall": {"id": "rp-post-1", "name": "read_file", "args": {"Path": str(small_a)}}},
            ),
            {"decision": "allow"},
        )
        self.assertEqual(
            agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {**conv_rp, "toolCall": {"id": "rp-post-2", "name": "read_file", "args": {"Path": str(small_b)}}},
            ).get("decision"),
            "allow",
        )
        self.assertEqual([e for e in self._funnel_events() if e["event"] == "guard_decision"][-1]["action"], "nudge")

        # 3) silent_heavy tightens effective CUM_LINES_HARD_LIMIT from 900 -> 600 in hybrid/enforce mode
        conv_hv = {"conversationId": "conv-silent-heavy-600", "cwd": str(self.work_dir)}
        agy_guard.evaluate_hook(
            "agy",
            "PreInvocation",
            {**conv_hv, "lastUserInput": "Perform a comprehensive architecture audit across this codebase"},
        )
        med_hv = [_write_lines_file(self.work_dir / f"hv_med_{i}.py", 250) for i in range(3)]
        self.assertEqual(agy_guard.evaluate_hook("agy", "PreToolUse", {**conv_hv, "toolCall": {"id": "hv-0", "name": "read_file", "args": {"Path": str(med_hv[0])}}}), {"decision": "allow"})
        self.assertEqual(agy_guard.evaluate_hook("agy", "PreToolUse", {**conv_hv, "toolCall": {"id": "hv-1", "name": "read_file", "args": {"Path": str(med_hv[1])}}}), {"decision": "allow"})
        hint = agy_guard.evaluate_hook("agy", "PreToolUse", {**conv_hv, "toolCall": {"id": "hv-2", "name": "read_file", "args": {"Path": str(med_hv[2])}}})
        self.assertEqual(hint["decision"], "allow")
        self.assertIn("Cumulative context budget", json.dumps(hint))

    def test_rules_agents_md_v270_english_hygiene(self) -> None:
        rules_text = (PLUGIN_DIR / "rules" / "AGENTS.md").read_text(encoding="utf-8")
        self.assertTrue(any(v in rules_text for v in ("v3.0.0", "v3.1.0", "v3.5.0")))
        self.assertIn("trigger_sensitivity", rules_text)
        self.assertIn("repo_planning", rules_text)
        self.assertIsNone(re.search(r"[\u4e00-\u9fff]", rules_text))
        self.assertNotIn("/home/", rules_text)
        self.assertNotIn("/Users/", rules_text)

    def test_trigger_engine_20_layer0_weak_strong_structural_open_consult_and_session_ctx(self) -> None:
        # 1) CLAUSE_SPLIT_RE keeps "直接" intact & LOCAL_GIT_ONLY_RE zeros pure git merge clauses
        c_git_only = agy_guard.classify_prompt_intent("直接合并进入main分支")
        self.assertFalse(c_git_only["would_nudge"])
        self.assertEqual(c_git_only["score"], 0)
        self.assertEqual(c_git_only["tier"], "none")
        self.assertIn("trivial_local", c_git_only["signals"])

        c_git_plus_doc = agy_guard.classify_prompt_intent("合并进入main分支，记得更新roadmap文档")
        self.assertTrue(c_git_plus_doc["would_nudge"])
        self.assertEqual(c_git_plus_doc["tier"], "heavy")
        self.assertTrue(c_git_plus_doc["repo_planning"])
        self.assertEqual(c_git_plus_doc["recommended_model"], "4 Neon")
        self.assertIn("planning_doc_mutation", c_git_plus_doc["signals"])

        c_integrate = agy_guard.classify_prompt_intent("直接整合到现有渲染管线")
        self.assertTrue(c_integrate["would_nudge"])
        self.assertEqual(c_integrate["tier"], "heavy")
        self.assertEqual(len(c_integrate["clauses"]), 1)

        # 2) Expanded WORKER_BRIEF_RE exemptions
        extra_worker_briefs = [
            "[Worker-2] Audit architecture",
            "[Subagent] Inspect codebase",
            "[Daemon] Sync pipeline",
            "You are this subagent. Review docs.",
            "<!-- AGY_BRIDGE_META -->\nReview entire architecture",
            "# Task: Deep research on telemetry",
        ]
        for wb in extra_worker_briefs:
            res_wb = agy_guard.classify_prompt_intent(wb)
            self.assertTrue(res_wb["worker_exempt"], wb)
            self.assertFalse(res_wb["would_nudge"], wb)

        # 3) Expanded TRIVIAL_LOCAL_RE (acks + standalone shell commands) & negative control
        for triv in (
            "继续吧",
            "重试",
            "再试一次",
            "好了",
            "重启了",
            "跑通了",
            "done",
            "lgtm",
            "proceed",
            "ship it",
            "确认",
            "明白",
            "了解",
            "知道了",
            "赞",
            "厉害",
            "棒",
            "ls -la /tmp",
            "cat foo.py",
            "head -n 20 app.log",
            "tail -f app.log",
            "pwd",
            "cd /tmp",
            "mkdir -p /tmp/demo",
            "chmod +x install.sh",
            "pkill -f demo",
            "ps aux | grep python",
            "nvidia-smi",
            "docker ps",
            "rg pattern src/",
        ):
            r_triv = agy_guard.classify_prompt_intent(triv)
            self.assertFalse(r_triv["would_nudge"], f"False positive on trivial: {triv!r}")
            self.assertIn("trivial_local", r_triv["signals"], triv)

        r_shell_heavy = agy_guard.classify_prompt_intent("cat a.py b.py and audit the entire architecture")
        self.assertTrue(r_shell_heavy["would_nudge"])
        self.assertEqual(r_shell_heavy["tier"], "heavy")

        # 4) Expanded LIGHT_EDIT_ANCHOR_RE (line ranges, file:lines, small-fix phrasing)
        for light in (
            "agy_guard.py:120-135",
            "把第 12 行改一下",
            "将第 8 行删掉",
            "只改这一处",
            "只改1个文件",
            "小改一下",
            "lines 10-20",
            "one-liner",
            "quick fix",
            "hotfix line",
        ):
            r_light = agy_guard.classify_prompt_intent(light)
            self.assertFalse(r_light["would_nudge"], f"False positive on light anchor: {light!r}")
            self.assertIn("light_edit_anchor", r_light["penalties"], light)

        r_mixed_fileline = agy_guard.classify_prompt_intent(
            "Inspect agy_guard.py:120-135 and audit the entire architecture"
        )
        self.assertTrue(r_mixed_fileline["would_nudge"])
        self.assertEqual(r_mixed_fileline["tier"], "heavy")

        # 5) Weak-pair cap (stays score=1 without strong action/object) & weak+strong below heavy threshold
        for weak_p in ("检查一下接口", "看一下进度", "更新一下模块", "check status", "update progress"):
            r_w = agy_guard.classify_prompt_intent(weak_p)
            self.assertFalse(r_w["would_nudge"], weak_p)
            self.assertEqual(r_w["score"], 1, f"Expected score=1 for {weak_p!r}, got {r_w}")
            self.assertIn("weak_action_object", r_w["signals"], weak_p)

        r_dep = agy_guard.classify_prompt_intent("更新模块依赖")
        self.assertFalse(r_dep["would_nudge"])
        self.assertEqual(r_dep["tier"], "none")

        # 6) Strong heavy, visual QA, and planning doc mutation
        for strong_p in (
            "深度复盘这个项目",
            "深入底层源码排查",
            "进行一次契合度分析",
            "Inspect the 3D rendered visual plate",
            "Audit the rendered screenshot",
            "更新权威文档中的策略",
            "批准并行启动，下一步应该怎么推进roadmap排期",
        ):
            r_s = agy_guard.classify_prompt_intent(strong_p)
            self.assertTrue(r_s["would_nudge"], strong_p)
            self.assertEqual(r_s["tier"], "heavy", strong_p)
            self.assertEqual(r_s["recommended_model"], "4 Neon", strong_p)
            self.assertEqual(r_s["recommended_thinking"], "XHigh", strong_p)

        # 7) Structural bonus & open_consult_everyday (routes base=1 to 4 Neon / XHigh; promotes base=2 -> 3)
        r_consult = agy_guard.classify_prompt_intent(
            "这套触发器策略在精度和召回率上应该怎么取舍比较好？"
        )
        self.assertTrue(r_consult["would_nudge"])
        self.assertEqual(r_consult["tier"], "everyday")
        self.assertEqual(r_consult["score"], 2)
        self.assertEqual(r_consult["recommended_model"], "4 Neon")
        self.assertEqual(r_consult["recommended_thinking"], "XHigh")
        self.assertIn("structural_bonus", r_consult["signals"])
        self.assertIn("open_consult_everyday", r_consult["signals"])

        r_two_syms = agy_guard.classify_prompt_intent(
            "对比 `classify_prompt_intent` 和 `_score_prompt_unit` 的职责边界"
        )
        self.assertTrue(r_two_syms["would_nudge"])
        self.assertEqual(r_two_syms["tier"], "heavy")
        self.assertEqual(r_two_syms["score"], 3)
        self.assertIn("structural_bonus", r_two_syms["signals"])

        r_two_files = agy_guard.classify_prompt_intent(
            "对比 `agy_guard.py` 和 `guard_ops.py` 的职责边界"
        )
        self.assertTrue(r_two_files["would_nudge"])
        self.assertEqual(r_two_files["tier"], "heavy")
        self.assertGreaterEqual(r_two_files["score"], 3)

        r_three_clauses = agy_guard.classify_prompt_intent(
            "我们先核对一下当前模块的接口细节，再看看具体的依赖关系变化，最后确认一下本次发布的节奏与顺序"
        )
        self.assertTrue(r_three_clauses["would_nudge"])
        self.assertEqual(r_three_clauses["tier"], "heavy")
        self.assertIn("structural_bonus", r_three_clauses["signals"])

        self.assertFalse(agy_guard.classify_prompt_intent("今天天气怎么样？")["would_nudge"])

        # 8) session_ctx pressure bonuses (read pressure, planning carry, base=1 cap, light-anchor block)
        self.assertFalse(agy_guard.classify_prompt_intent("Check the pipeline")["would_nudge"])
        r_read_p = agy_guard.classify_prompt_intent(
            "Check the pipeline",
            session_ctx={"cum_read_lines": 650, "cum_read_bytes": 1024, "large_files_count": 0, "repo_planning_active": False},
        )
        self.assertTrue(r_read_p["would_nudge"])
        self.assertEqual(r_read_p["tier"], "heavy")
        self.assertEqual(r_read_p["score"], 3)
        self.assertIn("session_read_pressure", r_read_p["signals"])

        r_review_ev = agy_guard.classify_prompt_intent("Review the pipeline")
        self.assertTrue(r_review_ev["would_nudge"])
        self.assertEqual(r_review_ev["tier"], "everyday")
        r_review_p = agy_guard.classify_prompt_intent(
            "Review the pipeline",
            session_ctx={"cum_read_lines": 650, "cum_read_bytes": 1024, "large_files_count": 0, "repo_planning_active": False},
        )
        self.assertTrue(r_review_p["would_nudge"])
        self.assertEqual(r_review_p["tier"], "heavy")

        r_plan_p = agy_guard.classify_prompt_intent(
            "Analyze this module",
            session_ctx={"cum_read_lines": 100, "cum_read_bytes": 1024, "large_files_count": 0, "repo_planning_active": True},
        )
        self.assertTrue(r_plan_p["would_nudge"])
        self.assertEqual(r_plan_p["tier"], "heavy")
        self.assertEqual(r_plan_p["score"], 3)
        self.assertIn("session_planning_carry", r_plan_p["signals"])

        r_cap_one = agy_guard.classify_prompt_intent(
            "看一下当前的模块进度如何？",
            session_ctx={"cum_read_lines": 800, "cum_read_bytes": 40000, "large_files_count": 2, "repo_planning_active": True},
        )
        self.assertEqual(r_cap_one["score"], 2)
        self.assertFalse(r_cap_one["would_nudge"])

        # Short status-check questions must NOT get promoted to heavy_intent_prompt by session_read_pressure
        r_short_status = agy_guard.classify_prompt_intent(
            "所有任务都执行完成了吗？指标达到了吗",
            session_ctx={"cum_read_lines": 1200, "cum_read_bytes": 50000, "large_files_count": 3, "repo_planning_active": True},
        )
        self.assertFalse(r_short_status["would_nudge"])
        self.assertEqual(r_short_status["tier"], "none")
        self.assertNotIn("session_read_pressure", r_short_status["signals"])

        # Advisory nudge remains intact for substantive prompts while background pre-dispatch is skipped
        r_adv_keep = agy_guard.classify_prompt_intent(
            "请深入阅读这几个文档并总结核心要点",
        )
        self.assertTrue(r_adv_keep["would_nudge"])
        self.assertEqual(r_adv_keep["tier"], "heavy")
        self.assertEqual(r_adv_keep["dispatch_decision"], "nudge_only")
        self.assertIn(r_adv_keep["bg_skip_reason"], ("session_referential", "existing_chrome_policy"))

        r_light_sess = agy_guard.classify_prompt_intent(
            "Fix the typo on line 12 of agy_guard.py",
            session_ctx={"cum_read_lines": 1000, "cum_read_bytes": 50000, "large_files_count": 2, "repo_planning_active": True},
        )
        self.assertFalse(r_light_sess["would_nudge"])

        # 9) End-to-end _handle_prompt_submit reads session_ctx from PreToolUse state with zero extra setup
        os.environ["AGY_BRIDGE_GUARD_MODE"] = "advisory"
        conv_ctx = {"conversationId": "conv-sess-ctx", "cwd": str(self.work_dir)}
        big_ctx = _write_lines_file(self.work_dir / "ctx_big.py", 650)
        agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {**conv_ctx, "toolCall": {"id": "ctx-r1", "name": "read_file", "args": {"Path": str(big_ctx)}}},
        )
        res_ctx_hook = agy_guard.evaluate_hook(
            "agy",
            "PreInvocation",
            {**conv_ctx, "lastUserInput": "Check the pipeline"},
        )
        self.assertIn("injectSteps", res_ctx_hook)
        self.assertIn("4 Neon", res_ctx_hook["injectSteps"][0]["systemMessage"]["systemMessage"])

    def test_trigger_engine_20_banner_structural_status_lookup_and_everyday_consult_refinements(self) -> None:
        # 1) Automated CI/deputy push banners exempted
        for idx, banner in enumerate((
            "[agyd CI 秒推通告] 审查架构文档并更新roadmap",
            "【副手裁决】批准合并，全面审查代码并更新roadmap",
        )):
            res_b = agy_guard.classify_prompt_intent(banner)
            self.assertFalse(res_b["would_nudge"], banner)
            self.assertEqual(res_b["score"], 0, banner)
            self.assertEqual(res_b["signals"], ["automated_banner"], banner)
            self.assertEqual(
                agy_guard.evaluate_hook(
                    "agy",
                    "PreInvocation",
                    {"conversationId": f"banner-{idx}", "cwd": str(self.work_dir), "lastUserInput": banner},
                ),
                {},
            )

        # 2) Tightened _compute_structural_bonus stops short selection/path replies from hitting heavy
        for short_sel in (
            "方案a，pilot-auto. x2/src/whale_components/目录下",
            "方案a，src/a.py 和 src/b.py",
        ):
            r_sel = agy_guard.classify_prompt_intent(short_sel)
            self.assertFalse(r_sel["would_nudge"], short_sel)
            self.assertNotIn("structural_bonus", r_sel["signals"], short_sel)

        # 3) Past-tense status/phase lookups excluded from planning_doc_mutation & repo_planning
        for status_q in (
            "设计文档更新了吗",
            "刚才更新了roadmap，我们现在在哪个版本阶段",
            "刚才更新了roadmap，我们现在在哪个版本阶段？",
        ):
            r_sq = agy_guard.classify_prompt_intent(status_q)
            self.assertFalse(r_sq["would_nudge"], status_q)
            self.assertFalse(r_sq["repo_planning"], status_q)
            self.assertNotIn("planning_doc_mutation", r_sq["signals"], status_q)

        # Active planning imperative alongside status check still triggers heavy + repo_planning
        r_active = agy_guard.classify_prompt_intent("设计文档更新了吗，帮我制定下一步规划")
        self.assertTrue(r_active["would_nudge"])
        self.assertEqual(r_active["tier"], "heavy")
        self.assertTrue(r_active["repo_planning"])

        # 4) Unlocked everyday consulting levers -> 4 Neon / XHigh
        for ev_q in (
            "有没有办法大致计算一下当前单次调用的上下文开销？",
            "根因是什么？怎么定位？",
            "如果改成端到端方案，另外前提是兼容旧接口，怎么继续优化？",
            "为什么能做到 15x 压缩？列出具体清单",
        ):
            r_ev = agy_guard.classify_prompt_intent(ev_q)
            self.assertTrue(r_ev["would_nudge"], f"Missed everyday consult: {ev_q}")
            self.assertEqual(r_ev["tier"], "everyday", ev_q)
            self.assertEqual(r_ev["recommended_model"], "4 Neon", ev_q)
            self.assertEqual(r_ev["recommended_thinking"], "XHigh", ev_q)

    def test_fast_exit_non_read_pretool_uuid_and_hooks_no_dash_b(self) -> None:
        hooks_cfg = json.loads((PLUGIN_DIR / "hooks.json").read_text(encoding="utf-8"))["agy-gemini-bridge-guard"]
        for ev_name, entries in hooks_cfg.items():
            for entry in entries:
                cmd = entry.get("command") or entry["hooks"][0]["command"]
                self.assertNotIn(" -B ", cmd, f"Unexpected -B in hooks.json {ev_name}")

        env = dict(os.environ, AGY_BRIDGE_GUARD_MODE="enforce")
        # Empty / {} fast-exit for PreInvocation and PreToolUse on both platforms
        for plat, ev, expected in (
            ("agy", "PreInvocation", {}),
            ("claude", "PreInvocation", {}),
            ("agy", "PreToolUse", agy_guard._deny_response("agy", "Sensitive or invalid protected input")),
            ("claude", "PreToolUse", agy_guard._deny_response("claude", "Sensitive or invalid protected input")),
        ):
            p = subprocess.run(
                ["python3", str(GUARD_SCRIPT), "--platform", plat, "--event", ev],
                input="{}", text=True, capture_output=True, env=env, check=False,
            )
            self.assertEqual(p.returncode, 0)
            self.assertEqual(json.loads(p.stdout), expected)

        # PreToolUse non-read tools fast-allow, including call_mcp_tool wrapping non-read tool
        for payload in (
            {"toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}},
            {"toolCall": {"name": "call_mcp_tool", "args": {"ToolName": "grep_search", "Arguments": "{}"}}},
        ):
            p = subprocess.run(
                ["python3", str(GUARD_SCRIPT), "--platform", "agy", "--event", "PreToolUse"],
                input=json.dumps(payload), text=True, capture_output=True, env=env, check=False,
            )
            self.assertEqual(p.returncode, 0)
            self.assertEqual(json.loads(p.stdout), {"decision": "allow"})

        # call_mcp_tool wrapping read_file must not fast-allow past advisory accounting
        files = [_write_lines_file(self.work_dir / f"mcp_big_{i}.py", 320) for i in range(2)]
        for idx, fp in enumerate(files):
            p = subprocess.run(
                ["python3", str(GUARD_SCRIPT), "--platform", "agy", "--event", "PreToolUse"],
                input=json.dumps({
                    "conversationId": "mcp-read-fast-check",
                    "cwd": str(self.work_dir),
                    "toolCall": {"name": "call_mcp_tool", "args": {"ToolName": "read_file", "Arguments": json.dumps({"Path": str(fp)})}},
                }),
                text=True, capture_output=True, env=env, check=False,
            )
            self.assertEqual(p.returncode, 0)
            self.assertEqual(json.loads(p.stdout)["decision"], "allow")
            self.assertEqual("injectSteps" in json.loads(p.stdout), idx == 1)

        # Generated UUIDs in guard_funnel.jsonl strictly conform to RFC-4122 v4
        agy_guard.evaluate_hook("agy", "Stop", {"conversationId": "uuid-check", "cwd": str(self.work_dir)})
        rows = self._funnel_events()
        self.assertTrue(rows)
        uuid_v4_re = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
        for r in rows:
            self.assertRegex(r["event_id"], uuid_v4_re)

    def test_default_neon_xhigh_guard_recommendations_and_mcp_schema(self) -> None:
        opts = agy_guard._load_guard_config_options()
        for prefix in ("everyday", "execution", "heavy"):
            self.assertEqual(opts[f"default_{prefix}_model"], "4 Neon")
            self.assertEqual(opts[f"default_{prefix}_thinking"], "XHigh")

        for prompt in (
            "Compare Redis vs SQLite for ephemeral rate limiting",
            "Draft a concise changelog note for this release",
            "Audit architecture across the whole repository",
        ):
            res = agy_guard.classify_prompt_intent(prompt)
            self.assertTrue(res["would_nudge"], prompt)
            self.assertEqual(res["recommended_model"], "4 Neon", prompt)
            self.assertEqual(res["recommended_thinking"], "XHigh", prompt)
            self.assertNotIn("4 Carbon", res["rendered_nudge"])

        os.environ["AGY_BRIDGE_GUARD_MODE"] = "hybrid"
        ws_res = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                "conversationId": "conv-web-search-neon",
                "cwd": str(self.work_dir),
                "toolCall": {
                    "id": "ws-1",
                    "name": "search_web",
                    "args": {"query": "WebSocket backpressure benchmarks across Linux epoll and io_uring"},
                },
            },
        )
        self.assertIn("injectSteps", ws_res)
        ws_msg = ws_res["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn('model="4 Neon", thinking="XHigh"', ws_msg)

        import mcp_server  # noqa: E402

        run_tool = next(t for t in mcp_server.TOOL_DEFINITIONS if t["name"] == "run")
        run_props = run_tool["inputSchema"]["properties"]
        self.assertIn("4 Neon", run_props["model"]["description"])
        self.assertNotIn("4 Carbon", run_props["model"]["description"])
        self.assertNotIn("4 Carbon", run_props["timeout_seconds"]["description"])


if __name__ == "__main__":
    unittest.main()
