#!/usr/bin/env python3
"""Unit tests for v2.10.1 mid-stream grace, heavy model routing, and snapshot exclusions."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import bridge  # noqa: E402
import web_relay  # noqa: E402


def _make_fake_playwright_env(chat_url: str = "https://gemini.google.com/app/v2101_grace"):
    fake_page = mock.MagicMock()
    fake_page.url = chat_url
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
    return fake_pw_pkg, fake_sync_api


class TestPythonPlaywrightMidStreamGrace:
    def test_mid_stream_grace_extends_when_growing_and_completes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("AGY_BRIDGE_FORCE_STREAM_GRACE", "1")
        monkeypatch.setenv("AGY_BRIDGE_STREAM_GRACE_SECONDS", "60")
        fake_pw_pkg, fake_sync_api = _make_fake_playwright_env()

        clock = {"t": 0.0}

        def fake_sleep(sec: float) -> None:
            clock["t"] += float(sec)

        def fake_stop(_page: Any) -> bool:
            # Actively generating past base_deadline (15s) until t=20s, then stops
            return clock["t"] < 20.0

        def fake_extract(_page: Any, _selectors: Any, min_index: int = 0) -> str:
            t = int(clock["t"])
            if t < 18:
                return f"Chunk up to t={t}: " + ("x" * (t * 10 + 10))
            return "Final completed Gemini response after grace extension."

        with mock.patch.dict(
            sys.modules, {"playwright": fake_pw_pkg, "playwright.sync_api": fake_sync_api}
        ), mock.patch.object(
            web_relay, "_fetch_cdp_version", return_value={"Browser": "Chrome/131.0"}
        ), mock.patch.object(
            web_relay, "_select_gemini_model", return_value=("4 Carbon", False)
        ), mock.patch.object(
            web_relay, "_insert_prompt_fast", return_value=None
        ), mock.patch.object(
            web_relay, "_count_response_elements", return_value=0
        ), mock.patch.object(
            web_relay, "_is_stop_button_visible", side_effect=fake_stop
        ), mock.patch.object(
            web_relay, "_extract_latest_response_markdown", side_effect=fake_extract
        ), mock.patch.object(
            web_relay.time, "monotonic", side_effect=lambda: clock["t"]
        ), mock.patch.object(
            web_relay.time, "sleep", side_effect=fake_sleep
        ):
            res = web_relay.relay_via_web_gemini(
                "task_grace_ok", "Analyze architecture", model="4 Carbon", thinking="High", timeout=15
            )

        assert res["result_md"] == "Final completed Gemini response after grace extension."
        assert res["selected_model"] == "4 Carbon"
        assert clock["t"] >= 20.0

    def test_mid_stream_grace_stalled_fails_promptly_with_partial_md(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("AGY_BRIDGE_FORCE_STREAM_GRACE", "1")
        monkeypatch.setenv("AGY_BRIDGE_STREAM_GRACE_SECONDS", "300")
        fake_pw_pkg, fake_sync_api = _make_fake_playwright_env(
            "https://gemini.google.com/app/v2101_stalled"
        )

        clock = {"t": 0.0}

        def fake_sleep(sec: float) -> None:
            clock["t"] += float(sec)

        def fake_extract(_page: Any, _selectors: Any, min_index: int = 0) -> str:
            # Grows once at t=0 then stalls permanently
            return "## Partial Stalled Draft\nStopped mid-sentence."

        with mock.patch.dict(
            sys.modules, {"playwright": fake_pw_pkg, "playwright.sync_api": fake_sync_api}
        ), mock.patch.object(
            web_relay, "_fetch_cdp_version", return_value={"Browser": "Chrome/131.0"}
        ), mock.patch.object(
            web_relay, "_select_gemini_model", return_value=("4 Neon", False)
        ), mock.patch.object(
            web_relay, "_insert_prompt_fast", return_value=None
        ), mock.patch.object(
            web_relay, "_count_response_elements", return_value=0
        ), mock.patch.object(
            web_relay, "_is_stop_button_visible", return_value=True
        ), mock.patch.object(
            web_relay, "_extract_latest_response_markdown", side_effect=fake_extract
        ), mock.patch.object(
            web_relay.time, "monotonic", side_effect=lambda: clock["t"]
        ), mock.patch.object(
            web_relay.time, "sleep", side_effect=fake_sleep
        ):
            with pytest.raises(web_relay.WebRelayTimeoutError) as exc_info:
                web_relay.relay_via_web_gemini(
                    "task_grace_stall", "Analyze", model="4 Neon", thinking="High", timeout=15
                )

        # Must fail right after stream_idle_s (90s), well before hard_deadline (15 + 300 = 315s)
        assert 90.0 <= clock["t"] < 100.0
        assert exc_info.value.partial_md == "## Partial Stalled Draft\nStopped mid-sentence."
        assert exc_info.value.chat_url == "https://gemini.google.com/app/v2101_stalled"

    def test_empty_mock_does_not_activate_grace(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("AGY_BRIDGE_FORCE_STREAM_GRACE", "1")
        fake_pw_pkg, fake_sync_api = _make_fake_playwright_env()
        clock = {"t": 0.0}

        with mock.patch.dict(
            sys.modules, {"playwright": fake_pw_pkg, "playwright.sync_api": fake_sync_api}
        ), mock.patch.object(
            web_relay, "_fetch_cdp_version", return_value={"Browser": "Chrome/131.0"}
        ), mock.patch.object(
            web_relay, "_select_gemini_model", return_value=("4 Hydrogen", False)
        ), mock.patch.object(
            web_relay, "_insert_prompt_fast", return_value=None
        ), mock.patch.object(
            web_relay, "_count_response_elements", return_value=0
        ), mock.patch.object(
            web_relay, "_is_stop_button_visible", return_value=False
        ), mock.patch.object(
            web_relay, "_extract_latest_response_markdown", return_value=""
        ), mock.patch.object(
            web_relay.time, "monotonic", side_effect=lambda: clock["t"]
        ), mock.patch.object(
            web_relay.time, "sleep", side_effect=lambda sec: clock.__setitem__("t", clock["t"] + float(sec))
        ):
            with pytest.raises(web_relay.WebRelayTimeoutError) as exc_info:
                web_relay.relay_via_web_gemini("task_empty", "Analyze", timeout=15)

        assert clock["t"] == 15.0
        assert exc_info.value.partial_md == ""

        # When stop_visible=True with empty text (extended thinking), B11 grace extends up to hard_dl (15 + 120 = 135s)
        clock["t"] = 0.0
        with mock.patch.dict(
            sys.modules, {"playwright": fake_pw_pkg, "playwright.sync_api": fake_sync_api}
        ), mock.patch.object(
            web_relay, "_fetch_cdp_version", return_value={"Browser": "Chrome/131.0"}
        ), mock.patch.object(
            web_relay, "_select_gemini_model", return_value=("4 Carbon", False)
        ), mock.patch.object(
            web_relay, "_insert_prompt_fast", return_value=None
        ), mock.patch.object(
            web_relay, "_count_response_elements", return_value=0
        ), mock.patch.object(
            web_relay, "_is_stop_button_visible", return_value=True
        ), mock.patch.object(
            web_relay, "_extract_latest_response_markdown", return_value=""
        ), mock.patch.object(
            web_relay.time, "monotonic", side_effect=lambda: clock["t"]
        ), mock.patch.object(
            web_relay.time, "sleep", side_effect=lambda sec: clock.__setitem__("t", clock["t"] + float(sec))
        ):
            with pytest.raises(web_relay.WebRelayTimeoutError):
                web_relay.relay_via_web_gemini("task_thinking_empty", "Analyze", timeout=15)

        assert clock["t"] == 135.0

    def test_unsettled_partial_with_stop_false_raises_timeout_not_ok(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("AGY_BRIDGE_FORCE_STREAM_GRACE", raising=False)
        fake_pw_pkg, fake_sync_api = _make_fake_playwright_env(
            "https://gemini.google.com/app/v2101_unsettled"
        )
        clock = {"t": 0.0}
        tick = {"n": 0}

        def fake_extract(_page: Any, _selectors: Any, min_index: int = 0) -> str:
            tick["n"] += 1
            return f"Truncated partial chunk #{tick['n']}"

        with mock.patch.dict(
            sys.modules, {"playwright": fake_pw_pkg, "playwright.sync_api": fake_sync_api}
        ), mock.patch.object(
            web_relay, "_fetch_cdp_version", return_value={"Browser": "Chrome/131.0"}
        ), mock.patch.object(
            web_relay, "_select_gemini_model", return_value=("4 Carbon", False)
        ), mock.patch.object(
            web_relay, "_insert_prompt_fast", return_value=None
        ), mock.patch.object(
            web_relay, "_count_response_elements", return_value=0
        ), mock.patch.object(
            web_relay, "_is_stop_button_visible", return_value=False
        ), mock.patch.object(
            web_relay, "_extract_latest_response_markdown", side_effect=fake_extract
        ), mock.patch.object(
            web_relay.time, "monotonic", side_effect=lambda: clock["t"]
        ), mock.patch.object(
            web_relay.time, "sleep", side_effect=lambda sec: clock.__setitem__("t", clock["t"] + float(sec))
        ):
            with pytest.raises(web_relay.WebRelayTimeoutError) as exc_info:
                web_relay.relay_via_web_gemini("task_unsettled", "Analyze", timeout=15)

        assert "Truncated partial chunk #" in exc_info.value.partial_md
        assert exc_info.value.chat_url == "https://gemini.google.com/app/v2101_unsettled"

    def test_oscillating_shorter_or_equal_text_does_not_refresh_growth(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("AGY_BRIDGE_FORCE_STREAM_GRACE", "1")
        monkeypatch.setenv("AGY_BRIDGE_STREAM_GRACE_SECONDS", "300")
        fake_pw_pkg, fake_sync_api = _make_fake_playwright_env()
        clock = {"t": 0.0}
        tick = {"n": 0}

        def fake_extract(_page: Any, _selectors: Any, min_index: int = 0) -> str:
            tick["n"] += 1
            # Same length oscillation after initial text at t=0
            return "Partial body A!" if (tick["n"] % 2 == 0) else "Partial body B!"

        with mock.patch.dict(
            sys.modules, {"playwright": fake_pw_pkg, "playwright.sync_api": fake_sync_api}
        ), mock.patch.object(
            web_relay, "_fetch_cdp_version", return_value={"Browser": "Chrome/131.0"}
        ), mock.patch.object(
            web_relay, "_select_gemini_model", return_value=("4 Neon", False)
        ), mock.patch.object(
            web_relay, "_insert_prompt_fast", return_value=None
        ), mock.patch.object(
            web_relay, "_count_response_elements", return_value=0
        ), mock.patch.object(
            web_relay, "_is_stop_button_visible", return_value=True
        ), mock.patch.object(
            web_relay, "_extract_latest_response_markdown", side_effect=fake_extract
        ), mock.patch.object(
            web_relay.time, "monotonic", side_effect=lambda: clock["t"]
        ), mock.patch.object(
            web_relay.time, "sleep", side_effect=lambda sec: clock.__setitem__("t", clock["t"] + float(sec))
        ):
            with pytest.raises(web_relay.WebRelayTimeoutError) as exc_info:
                web_relay.relay_via_web_gemini("task_oscillate", "Analyze", timeout=15)

        # Must time out at ~90s idle from t=0 rather than extending to 315s hard_deadline
        assert 90.0 <= clock["t"] < 100.0
        assert "Partial body " in exc_info.value.partial_md


class TestHarnessAndEgoMidStreamGrace:
    def _run_harness_script_sim(
        self,
        *,
        timeout: int,
        probe_fn: Any,
        extract_text: str,
        monkeypatch: pytest.MonkeyPatch,
        force_grace: str = "1",
        grace_seconds: str = "120",
    ) -> tuple[Dict[str, Any], float]:
        monkeypatch.setenv("AGY_BRIDGE_FORCE_STREAM_GRACE", force_grace)
        monkeypatch.setenv("AGY_BRIDGE_STREAM_GRACE_SECONDS", grace_seconds)
        script = web_relay._build_browser_harness_relay_script(
            task_id="t_harness_grace",
            task_text="Deep analysis",
            gemini_url="https://gemini.google.com/app",
            candidates=["4 Carbon"],
            thinking="High",
            timeout=timeout,
        )
        compile(script, "<harness_grace_sim>", "exec")

        clock = {"t": 0.0}

        def fake_js(expr: str) -> Any:
            if "authSel" in expr and "accounts.google.com" in expr and "return state" not in expr:
                return ""
            if "bard-mode-menu-button" in expr and "getBoundingClientRect" in expr:
                return True
            if "cur_label" in expr or "btn.innerText" in expr:
                return "4 Carbon"
            if "execCommand" in expr:
                return True
            if expr.strip() == "document.querySelectorAll('model-response').length":
                return 0
            if "Send message" in expr:
                return True
            if "model-response" in expr and "empty ||" in expr:
                return True
            if "stopActive" in expr and "imgCnt" in expr:
                return probe_fn(clock["t"])
            if "isStopActive" in expr and "stopActive" not in expr:
                return bool(probe_fn(clock["t"]).get("stopActive"))
            if "window.__agyResp =" in expr:
                return len(extract_text)
            if "window.__agyResp.slice(" in expr:
                return extract_text
            if expr.strip() == "location.href":
                return "https://gemini.google.com/app/harness_conv"
            return ""

        def fake_cdp(method: str, **params: Any) -> Dict[str, Any]:
            if method == "Target.createTarget":
                return {"targetId": "tab_1"}
            if method == "Target.attachToTarget":
                return {"sessionId": "sess_1"}
            if method == "Runtime.evaluate":
                return {"result": {"value": fake_js(params.get("expression", ""))}}
            return {}

        captured = io.StringIO()
        ns: Dict[str, Any] = {
            "current_tab": lambda: {"targetId": "t0", "url": "https://gemini.google.com/app"},
            "list_tabs": lambda include_chrome=False: [],
            "cdp": fake_cdp,
            "switch_tab": lambda tid: None,
            "activate_tab": lambda tid: None,
            "goto_url": lambda url: None,
            "close_tab": lambda tid: None,
            "js": fake_js,
            "wait": lambda sec: clock.__setitem__("t", clock["t"] + float(sec)),
            "upload_file": lambda *a, **kw: None,
            "dispatch_key": lambda *a, **kw: None,
        }
        with mock.patch(
            "builtins.print",
            side_effect=lambda *a, **kw: captured.write(" ".join(str(x) for x in a) + "\n"),
        ), mock.patch("time.monotonic", side_effect=lambda: clock["t"]):
            exec(compile(script, "<harness_grace_sim>", "exec"), ns)

        parsed = web_relay._parse_harness_result_stdout(captured.getvalue())
        assert parsed is not None
        return parsed, clock["t"]

    def test_harness_cdp_loop_extends_while_growing_and_succeeds(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        final_md = "# Result: t_harness_grace\n\nComplete response after streaming past 15s."

        def probe(t: float) -> Dict[str, Any]:
            if t < 20.0:
                txt = "Streaming chunk " + ("a" * int(t * 5 + 5))
                return {
                    "count": 1,
                    "stopActive": True,
                    "hasSpinner": False,
                    "err": False,
                    "len": len(txt),
                    "imgCnt": 0,
                    "sig": f"{len(txt)}:0:{txt[-40:]}",
                    "href": "https://gemini.google.com/app/harness_conv",
                }
            return {
                "count": 1,
                "stopActive": False,
                "hasSpinner": False,
                "err": False,
                "len": len(final_md),
                "imgCnt": 0,
                "sig": f"{len(final_md)}:0:{final_md[-40:]}",
                "href": "https://gemini.google.com/app/harness_conv",
            }

        parsed, elapsed = self._run_harness_script_sim(
            timeout=15,
            probe_fn=probe,
            extract_text=final_md,
            monkeypatch=monkeypatch,
        )
        assert parsed["ok"] is True
        assert parsed["result_md"] == final_md
        assert elapsed > 20.0

    def test_harness_cdp_loop_stalled_fails_with_partial_md(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        partial = "Partial harness response before stall."

        def probe(_t: float) -> Dict[str, Any]:
            return {
                "count": 1,
                "stopActive": True,
                "hasSpinner": False,
                "err": False,
                "len": len(partial),
                "imgCnt": 0,
                "sig": f"{len(partial)}:0:{partial}",
                "href": "https://gemini.google.com/app/harness_conv",
            }

        parsed, elapsed = self._run_harness_script_sim(
            timeout=15,
            probe_fn=probe,
            extract_text=partial,
            monkeypatch=monkeypatch,
            grace_seconds="300",
        )
        assert parsed["ok"] is False
        assert parsed["timeout_error"] is True
        assert parsed["partial_md"] == partial
        assert 90.0 <= elapsed < 100.0

    def test_harness_cdp_loop_unsettled_with_stop_false_emits_timeout_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        partial = "Truncated harness output without settle."
        step = {"n": 0}

        def probe(_t: float) -> Dict[str, Any]:
            step["n"] += 1
            txt = f"{partial} #{step['n']}"
            return {
                "count": 1,
                "stopActive": False,
                "hasSpinner": False,
                "err": False,
                "len": len(txt),
                "imgCnt": 0,
                "sig": f"{len(txt)}:0:{txt}",
                "href": "https://gemini.google.com/app/harness_unsettled",
            }

        parsed, _elapsed = self._run_harness_script_sim(
            timeout=15,
            probe_fn=probe,
            extract_text=partial,
            monkeypatch=monkeypatch,
            force_grace="0",
        )
        assert parsed["ok"] is False
        assert parsed["timeout_error"] is True
        assert parsed["partial_md"] == partial

    def test_ego_script_contains_grace_contract_and_valid_js_syntax(
        self, tmp_path: Path
    ) -> None:
        script = web_relay._build_ego_browser_relay_script(
            task_id="t_ego_grace",
            task_text="Audit repo",
            attachments=[],
            assets_out_dir="",
            gemini_url="https://gemini.google.com/app",
            candidates=["4 Carbon"],
            thinking="High",
            timeout=360,
        )
        for token in (
            "lastGrowthAt",
            "graceEntered",
            "hardDeadline",
            "effectiveDeadline",
            "AGY_BRIDGE_STREAM_GRACE_SECONDS",
            "AGY_BRIDGE_FORCE_STREAM_GRACE",
            "mid_stream_timeout",
            'waitOut.status === "timeout"',
            "Math.max(50, effectiveDeadline - Date.now())",
        ):
            assert token in script

        node_bin = shutil.which("node")
        if node_bin:
            js_file = tmp_path / "ego_check.mjs"
            js_file.write_text(script, encoding="utf-8")
            proc = subprocess.run(
                [node_bin, "--check", str(js_file)],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            assert proc.returncode == 0, proc.stderr

    def test_subprocess_timeouts_accommodate_stream_grace(self, tmp_path: Path) -> None:
        fake_harness = tmp_path / "browser-harness"
        fake_harness.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_harness.chmod(0o755)

        fake_proc = subprocess.CompletedProcess(
            [str(fake_harness)],
            0,
            stdout="AGY_RELAY_RESULT_JSON:" + json.dumps({
                "ok": True,
                "result_md": "# Result: t_sub\n\nOK",
                "selected_model": "4 Carbon",
                "fallback_used": False,
                "latency_s": 1.0,
            }) + "\n",
            stderr="",
        )
        snap = tmp_path / "snap.md"
        snap.write_text("# Snapshot\n", encoding="utf-8")
        att = tmp_path / "extra.txt"
        att.write_text("extra context\n", encoding="utf-8")

        with mock.patch.object(
            web_relay, "_resolve_browser_harness_bin", return_value=fake_harness
        ), mock.patch.object(
            web_relay.subprocess, "run", return_value=fake_proc
        ) as mock_sub:
            web_relay.relay_via_browser_harness(
                "t_sub",
                "hello",
                snapshot_path=snap,
                extra_attachments=[att],
                model="4 Neon",
                thinking="High",
                timeout=240,
                upload_timeout=30.0,
                wait_allow_seconds=60.0,
                bridge_root=tmp_path / "bridge",
            )
        candidates_count = len(web_relay._build_harness_model_candidates("4 Neon"))
        # v3.2.0 caps sub_timeout to compute_cascade_budget_s(timeout) + 60 (420 + 60 = 480)
        raw_expected = 240 * candidates_count + 240 + 30 + 60 + 60
        expected_cap = web_relay.compute_cascade_budget_s(240) + 60
        assert mock_sub.call_args.kwargs["timeout"] == min(raw_expected, expected_cap)


class TestHeavyModelClassification:
    def test_heavy_model_request_unification(self) -> None:
        assert web_relay.is_heavy_model_request("4 Carbon", "High") is True
        assert web_relay.is_heavy_model_request("4 Carbon", "XHigh") is True
        assert web_relay.is_heavy_model_request("4 Carbon", "Extra High") is True
        assert web_relay.is_heavy_model_request("4 Carbon", "extra-high") is True
        assert web_relay.is_heavy_model_request("4 Carbon", "Medium") is False
        assert web_relay.is_heavy_model_request("4 Carbon", "Low") is False
        assert web_relay.is_heavy_model_request("4 Carbon", None) is False
        assert web_relay.is_heavy_model_request("4 Hydrogen", "High") is False
        assert web_relay.is_heavy_model_request("4 Hydrogen", "XHigh") is True
        assert web_relay.is_heavy_model_request("4 Hydrogen", "Extra High") is True
        assert web_relay.is_heavy_model_request("4 Hydrogen", "extra-high") is True
        assert web_relay.is_heavy_model_request("4 Neon", "Low") is True
        assert web_relay.is_heavy_model_request("4 Neon", None) is True
        assert web_relay.is_heavy_model_request("auto", "Medium") is False


class TestSnapshotCacheAndNoiseExclusions:
    def test_pack_excludes_cache_backup_and_runtime_noise(self, tmp_path: Path) -> None:
        root = tmp_path / "isolated_bridge"
        repo = tmp_path / "sample_repo"
        (repo / "src").mkdir(parents=True)
        (repo / "src" / "app.py").write_text("def run():\n    return 42\n", encoding="utf-8")
        (repo / "README.md").write_text("# Sample\n", encoding="utf-8")

        noise_files = [
            ".pytest_cache/v/cache/nodeids",
            ".mypy_cache/3.8/app.meta.json",
            "__pycache__/app.cpython-38.pyc",
            "src/app.py.bak",
            "src/app.py.bak-20261204",
            "bridge_work/00_STATE/LEASE.json",
            "telemetry/guard_funnel.jsonl",
            "node_modules/pkg/index.js",
            "relay.log",
            "relay.start.lock",
            "extra.pyc",
        ]
        for rel in noise_files:
            fpath = repo / rel
            fpath.parent.mkdir(parents=True, exist_ok=True)
            fpath.write_text(f"NOISE_MARKER_{rel}\n", encoding="utf-8")

        init_buf = io.StringIO()
        with mock.patch.object(sys, "stdout", init_buf):
            assert bridge.main(["init", "--bridge-root", str(root), "--no-sync"]) == 0

        pack_buf = io.StringIO()
        with mock.patch.object(sys, "stdout", pack_buf):
            rc = bridge.main([
                "pack",
                "--bridge-root",
                str(root),
                "--no-sync",
                "--synthetic",
                "--type",
                "research",
                "--title",
                "Snapshot exclusion test",
                "--project",
                str(repo),
                "--instructions",
                "Review sample repo.",
            ])
        assert rc == 0
        pack_res = json.loads(pack_buf.getvalue())
        assert pack_res["included_files"] == 2

        snap_md = Path(pack_res["snapshot_dir"]) / "SNAPSHOT.md"
        snap_txt = snap_md.read_text(encoding="utf-8")
        assert "src/app.py" in snap_txt
        assert "README.md" in snap_txt
        for marker in (
            "NOISE_MARKER_",
            ".pytest_cache",
            ".mypy_cache",
            "__pycache__",
            ".bak",
            "bridge_work",
            "telemetry",
            "node_modules",
            "relay.log",
            "relay.start.lock",
            "extra.pyc",
        ):
            assert marker not in snap_txt

    def test_explicit_files_also_skip_noise_and_all_noise_repo_stays_empty(
        self, tmp_path: Path
    ) -> None:
        snaps = tmp_path / "snaps"
        repo = tmp_path / "noise_only_repo"
        repo.mkdir(parents=True)
        (repo / ".pytest_cache" / "v").mkdir(parents=True)
        (repo / ".pytest_cache" / "v" / "state.json").write_text("{}", encoding="utf-8")
        (repo / "temp.py.bak-1").write_text("old backup", encoding="utf-8")
        (repo / "relay.log").write_text("log line", encoding="utf-8")

        res_empty = bridge._build_project_snapshot(
            project_dir=repo,
            snapshots_root=snaps,
            max_snapshot_kb=64,
        )
        assert res_empty.included_files == []
        assert "old backup" not in res_empty.snapshot_text
        assert "log line" not in res_empty.snapshot_text

        (repo / "clean.py").write_text("x = 1\n", encoding="utf-8")
        res_explicit = bridge._build_project_snapshot(
            project_dir=repo,
            snapshots_root=snaps,
            file_specs=["clean.py", "temp.py.bak-1", ".pytest_cache/v/state.json"],
            max_snapshot_kb=64,
        )
        assert res_explicit.included_files == ["clean.py"]
        assert "old backup" not in res_explicit.snapshot_text
