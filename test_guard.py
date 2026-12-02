#!/usr/bin/env python3
"""Offline unit tests for plugins/agy-gemini-bridge (agy_guard.py)."""

from __future__ import annotations

import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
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
        non_tmp_parent = _choose_non_tmp_parent()
        self.work_dir = Path(
            tempfile.mkdtemp(prefix="agy_guard_repo_", dir=str(non_tmp_parent))
        )
        os.environ["HOME"] = str(self.home_dir)
        os.environ["AGY_BRIDGE_TELEMETRY_DIR"] = str(self.telem_dir)
        os.environ.pop("AGY_BRIDGE_GUARD_MODE", None)
        for exempt_var in agy_guard.EXEMPT_ENV_VARS:
            os.environ.pop(exempt_var, None)
        os.environ.pop("AGY_GUARD_ROOT_SESSION", None)

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._orig_env)
        for path in (self.home_dir, self.telem_dir, self.work_dir):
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
        self.assertEqual(plugin_meta["version"], "2.3.1")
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
        self.assertEqual(
            spec["PostToolUse"][0]["matcher"],
            "run_command|read_file|mcp_agy-fast_fast_read_slices|call_mcp_tool",
        )
        self.assertIn("--platform agy --event PreToolUse", spec["PreToolUse"][0]["hooks"][0]["command"])


class TestReadGatingAndPlatformIsolation(GuardBaseTestCase):
    def test_small_slices_and_gray_zone_allowed_across_many_large_files(self) -> None:
        os.environ["AGY_BRIDGE_GUARD_MODE"] = "enforce"
        files = [_write_lines_file(self.work_dir / f"big_{i}.py", 350) for i in range(5)]

        # AGY <=200 and 201..220 gray-zone slices
        for idx, fpath in enumerate(files):
            end_line = 150 if idx < 2 else (200 if idx == 2 else 220)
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

        # Claude Read with offset/limit <= 220
        res_c = agy_guard.evaluate_hook(
            "claude",
            "PreToolUse",
            {
                "session_id": "claude-slice",
                "cwd": str(self.work_dir),
                "tool_name": "Read",
                "tool_input": {"file_path": str(files[0]), "offset": 1, "limit": 220},
            },
        )
        self.assertEqual(
            res_c,
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "allow",
                }
            },
        )

        # mcp_agy-fast_fast_read_slices batch of <=150-line slices
        res_fast = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                "conversationId": "conv-slice",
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
            for target in (f1, f2):
                res = agy_guard.evaluate_hook(
                    "agy",
                    "PreToolUse",
                    {
                        "conversationId": "conv-dup",
                        "cwd": str(self.work_dir),
                        "toolCall": {"name": "read_file", "args": {"Path": str(target)}},
                    },
                )
                self.assertEqual(res, {"decision": "allow"})

    def test_third_large_file_shadow_vs_enforce_strict_platform_contracts(self) -> None:
        f1 = _write_lines_file(self.work_dir / "m1.py", 320)
        f2 = _write_lines_file(self.work_dir / "m2.py", 320)
        f3 = _write_lines_file(self.work_dir / "m3.py", 320)

        # 1) Default shadow mode -> logs would_deny, still returns allow
        for fpath in (f1, f2, f3):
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
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["decision"], "would_deny")
        self.assertEqual(events[0]["mode"], "shadow")
        self.assertFalse(events[0]["synthetic"])
        serialized = json.dumps(events[0])
        self.assertNotIn(str(self.work_dir), serialized)
        self.assertNotIn(str(self.home_dir), serialized)

        # 2) Enforce mode via guard.json -> AGY deny schema
        cfg_dir = self.home_dir / ".config" / "agy-gemini-bridge"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "guard.json").write_text('{"mode": "enforce"}\n', encoding="utf-8")

        for fpath in (f1, f2):
            self.assertEqual(
                agy_guard.evaluate_hook(
                    "agy",
                    "PreToolUse",
                    {
                        "conversationId": "conv-enforce-agy",
                        "cwd": str(self.work_dir),
                        "toolCall": {"name": "read_file", "args": {"Path": str(fpath)}},
                    },
                ),
                {"decision": "allow"},
            )
        deny_agy = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                "conversationId": "conv-enforce-agy",
                "cwd": str(self.work_dir),
                "toolCall": {"name": "read_file", "args": {"Path": str(f3), "StartLine": 1, "EndLine": 221}},
            },
        )
        self.assertEqual(deny_agy["decision"], "deny")
        self.assertIn("reason", deny_agy)
        self.assertNotIn("hookSpecificOutput", deny_agy)

        # Retrying blocked f3 wide-read stays denied; slicing <=150 is allowed
        retry_deny = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                "conversationId": "conv-enforce-agy",
                "cwd": str(self.work_dir),
                "toolCall": {"name": "read_file", "args": {"Path": str(f3)}},
            },
        )
        self.assertEqual(retry_deny["decision"], "deny")
        slice_allow = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                "conversationId": "conv-enforce-agy",
                "cwd": str(self.work_dir),
                "toolCall": {"name": "read_file", "args": {"Path": str(f3), "StartLine": 1, "EndLine": 150}},
            },
        )
        self.assertEqual(slice_allow, {"decision": "allow"})

        # 3) Enforce mode -> Claude strict hookSpecificOutput schema
        for fpath in (f1, f2):
            res_c = agy_guard.evaluate_hook(
                "claude",
                "PreToolUse",
                {
                    "session_id": "claude-enforce",
                    "cwd": str(self.work_dir),
                    "tool_name": "Read",
                    "tool_input": {"file_path": str(fpath)},
                },
            )
            self.assertEqual(res_c["hookSpecificOutput"]["permissionDecision"], "allow")
        deny_claude = agy_guard.evaluate_hook(
            "claude",
            "PreToolUse",
            {
                "session_id": "claude-enforce",
                "cwd": str(self.work_dir),
                "tool_name": "Read",
                "tool_input": {"file_path": str(f3), "offset": 1, "limit": 250},
            },
        )
        self.assertNotIn("decision", deny_claude)
        self.assertEqual(deny_claude["hookSpecificOutput"]["hookEventName"], "PreToolUse")
        self.assertEqual(deny_claude["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("permissionDecisionReason", deny_claude["hookSpecificOutput"])

    def test_whitelist_paths_and_bridge_state_transitions(self) -> None:
        os.environ["AGY_BRIDGE_GUARD_MODE"] = "enforce"
        whitelisted_paths = [
            self.work_dir / ".gemini" / "cfg.md",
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
        non_wl_3 = _write_lines_file(self.work_dir / "telemetry" / "other.py", 350)
        for idx, nwp in enumerate((non_wl_1, non_wl_2, non_wl_3)):
            res = agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {
                    "conversationId": "conv-non-wl",
                    "cwd": str(self.work_dir),
                    "toolCall": {"name": "read_file", "args": {"Path": str(nwp)}},
                },
            )
            self.assertEqual(res["decision"], "deny" if idx == 2 else "allow")

        # Bridge pack -> collect resets episode budget cleanly (no permanent bypass)
        f1 = _write_lines_file(self.work_dir / "t1.py", 330)
        f2 = _write_lines_file(self.work_dir / "t2.py", 330)
        f3 = _write_lines_file(self.work_dir / "t3.py", 330)
        conv = {"conversationId": "conv-bridge", "cwd": str(self.work_dir)}

        for fp in (f1, f2):
            agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {**conv, "toolCall": {"name": "read_file", "args": {"Path": str(fp)}}},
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
                {**conv, "toolCall": {"name": "read_file", "args": {"Path": str(f3)}}},
            )["decision"],
            "deny",
        )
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
                {**conv, "toolCall": {"name": "read_file", "args": {"Path": str(f3)}}},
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

        # Next episode still enforces the 2-large-file budget on 3 new large files
        n1 = _write_lines_file(self.work_dir / "ep2_1.py", 330)
        n2 = _write_lines_file(self.work_dir / "ep2_2.py", 330)
        n3 = _write_lines_file(self.work_dir / "ep2_3.py", 330)
        self.assertEqual(
            agy_guard.evaluate_hook("agy", "PreToolUse", {**conv, "toolCall": {"name": "read_file", "args": {"Path": str(n1)}}}),
            {"decision": "allow"},
        )
        self.assertEqual(
            agy_guard.evaluate_hook("agy", "PreToolUse", {**conv, "toolCall": {"name": "read_file", "args": {"Path": str(n2)}}}),
            {"decision": "allow"},
        )
        self.assertEqual(
            agy_guard.evaluate_hook("agy", "PreToolUse", {**conv, "toolCall": {"name": "read_file", "args": {"Path": str(n3)}}})["decision"],
            "deny",
        )

        # Reading 03_ARCHIVE/*.result.md also resets episode budget and stays whitelisted
        f4 = _write_lines_file(self.work_dir / "t4.py", 330)
        f5 = _write_lines_file(self.work_dir / "t5.py", 330)
        f6 = _write_lines_file(self.work_dir / "t6.py", 330)
        res_file = _write_lines_file(self.work_dir / "03_ARCHIVE" / "t_1" / "t_1.result.md", 350)
        conv2 = {"conversationId": "conv-arch", "cwd": str(self.work_dir)}
        for fp in (f1, f2):
            agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {**conv2, "toolCall": {"name": "read_file", "args": {"Path": str(fp)}}},
            )
        self.assertEqual(
            agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {**conv2, "toolCall": {"name": "read_file", "args": {"Path": str(res_file)}}},
            ),
            {"decision": "allow"},
        )
        # f4, f5 allowed in new episode, f6 denied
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
            ),
            {"decision": "allow"},
        )
        self.assertEqual(
            agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {**conv2, "toolCall": {"name": "read_file", "args": {"Path": str(f6)}}},
            )["decision"],
            "deny",
        )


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

    def test_invalid_json_exception_and_exempt_env_fail_open_subprocess(self) -> None:
        env = dict(os.environ)
        # 1) Invalid JSON via subprocess -> fail-open + error log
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
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "allow")
        err_log = self.home_dir / ".cache" / "agy-guard" / "guard_errors.log"
        self.assertTrue(err_log.is_file())

        # 2) Omitted --event parsed from stdin hookEventName
        env["AGY_BRIDGE_GUARD_MODE"] = "enforce"
        f1 = _write_lines_file(self.work_dir / "sub1.py", 320)
        f2 = _write_lines_file(self.work_dir / "sub2.py", 320)
        f3 = _write_lines_file(self.work_dir / "sub3.py", 320)
        for idx, fp in enumerate((f1, f2, f3)):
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
            self.assertEqual(res["decision"], "deny" if idx == 2 else "allow")

        # 3) Exemption env var
        env_exempt = dict(env, AGY_DISABLE_BRIDGE_GUARD_HOOK="1")
        p_ex = subprocess.run(
            ["python3", "-B", str(GUARD_SCRIPT), "--platform", "agy", "--event", "PreToolUse"],
            input=json.dumps(
                {
                    "conversationId": "sub-ev",
                    "cwd": str(self.work_dir),
                    "toolCall": {"name": "read_file", "args": {"Path": str(f3)}},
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

        # 2) Overlapping ranges on same file merge: [1, 120] + [80, 200] -> [1, 200] (<=220) allowed
        res_overlap = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                **conv,
                "toolCall": {
                    "name": "mcp_agy-fast_fast_read_slices",
                    "args": {
                        "slices": [
                            {"path": str(f1), "ranges": [[1, 120], [80, 200]]},
                            {"path": str(f2), "ranges": [[1, 100]]},
                            {"path": str(f2), "ranges": [[50, 150]]},
                        ],
                        "lineRanges": [f"{f3}:1-100,120-200"],
                    },
                },
            },
        )
        self.assertEqual(res_overlap, {"decision": "allow"})

        # 3) Lazy call_mcp_tool unwrap (Arguments as JSON string) with wide merged_total > 220
        # f1: [1, 130] + [140, 260] -> merged_total=251 > 220 (counted as #1)
        # f2: lineRanges 1-130,140-260 -> merged_total=251 > 220 (counted as #2)
        # f3: wide -> #3 -> DENIED!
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
                                    {"path": str(f1), "ranges": [[1, 130], [140, 260]]},
                                    {"path": str(f1), "ranges": [[1, 50]]},
                                ],
                                "lineRanges": [f"{f2}:1-130,140-260"],
                            }
                        ),
                    },
                },
            },
        )
        self.assertEqual(res_lazy_allow, {"decision": "allow"})

        res_lazy_deny = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                **conv,
                "toolCall": {
                    "name": "call_mcp_tool",
                    "args": {
                        "ToolName": "fast_read_slices",
                        "Arguments": {
                            "lineRanges": [f"{f3}:1-120,130-250"],
                        },
                    },
                },
            },
        )
        self.assertEqual(res_lazy_deny["decision"], "deny")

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
                            {"path": str(f2), "ranges": [[50, 10]]},
                        ],
                        "lineRanges": [f"{f3}:bad-range"],
                    },
                },
            },
        )
        events = self._funnel_events()
        statuses = {e.get("status") for e in events}
        self.assertIn("unknown_width", statuses)
        self.assertIn("parse_error", statuses)
        # All 3 files had unknown width (>300 lines), so 3rd triggered deny
        self.assertTrue(any(e.get("decision") == "deny" for e in events))

    def test_post_tool_failure_signals_and_command_spoofing_protection(self) -> None:
        os.environ["AGY_BRIDGE_GUARD_MODE"] = "enforce"
        f1 = _write_lines_file(self.work_dir / "sp1.py", 330)
        f2 = _write_lines_file(self.work_dir / "sp2.py", 330)
        f3 = _write_lines_file(self.work_dir / "sp3.py", 330)
        conv = {"conversationId": "conv-spoof", "cwd": str(self.work_dir)}

        for fp in (f1, f2):
            agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {**conv, "toolCall": {"name": "read_file", "args": {"Path": str(fp)}}},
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
                {**conv, "toolCall": {"name": "read_file", "args": {"Path": str(f3)}}},
            )["decision"],
            "deny",
        )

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
                {**conv, "toolCall": {"name": "read_file", "args": {"Path": str(f3)}}},
            )["decision"],
            "deny",
        )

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
                {**conv, "toolCall": {"name": "read_file", "args": {"Path": str(f3)}}},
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
        # Relative path, symlink, and hardlink to same file count as 1 large file
        for candidate in ("hl_base.py", str(sym_f1), str(hard_f1), str(real_f1)):
            self.assertEqual(
                agy_guard.evaluate_hook(
                    "agy",
                    "PreToolUse",
                    {**conv, "toolCall": {"name": "read_file", "args": {"Path": candidate}}},
                ),
                {"decision": "allow"},
            )
        # f2 -> 2nd large file (allowed), f3 -> 3rd large file (denied)
        self.assertEqual(
            agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {**conv, "toolCall": {"name": "read_file", "args": {"Path": str(f2)}}},
            ),
            {"decision": "allow"},
        )
        self.assertEqual(
            agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {**conv, "toolCall": {"name": "read_file", "args": {"Path": str(f3)}}},
            )["decision"],
            "deny",
        )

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
        files = [_write_lines_file(self.work_dir / f"dbg_{i}.py", 330) for i in range(3)]
        self.assertEqual(
            agy_guard.evaluate_hook("agy", "PreToolUse", {**conv_dbg, "toolCall": {"name": "read_file", "args": {"Path": str(files[0])}}}),
            {"decision": "allow"},
        )
        self.assertEqual(
            agy_guard.evaluate_hook("agy", "PreToolUse", {**conv_dbg, "toolCall": {"name": "read_file", "args": {"Path": str(files[1])}}}),
            {"decision": "allow"},
        )
        self.assertEqual(
            agy_guard.evaluate_hook("agy", "PreToolUse", {**conv_dbg, "toolCall": {"name": "read_file", "args": {"Path": str(files[2])}}})["decision"],
            "deny",
        )


if __name__ == "__main__":
    unittest.main()
