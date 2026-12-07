#!/usr/bin/env python3
"""TDD regression tests for B16 (cur_sig tracker bug), B23-tabs (dead-PID orphan reaper), B21 (telemetry source), and B23-wait (wait slice cap)."""
from __future__ import annotations

import ast
import io
import json
import os
import stat
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "plugins" / "agy-gemini-bridge" / "scripts"
for _p in (REPO_ROOT, SCRIPTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import autopilot  # noqa: E402
import mcp_server  # noqa: E402
import web_relay  # noqa: E402


def _make_harness_fake_js(
    *,
    probe_fn: Any,
    answer_md: str,
    stop_fn: Optional[Any] = None,
    chat_url: str = "https://gemini.google.com/app/b16chat",
) -> Any:
    def _fake_js(expr: str) -> Any:
        if "authSel" in expr and "accounts.google.com" in expr and "return state" not in expr:
            return ""
        if "signinVis" in expr:
            return {"signinVis": False, "url": "https://gemini.google.com/app", "readyState": "complete", "hasBox": True, "hasModeBtn": True}
        if "new-chat-button" in expr:
            return True
        if "location.pathname" in expr:
            return "/app/b23chat"
        if "boxVis" in expr and "modeVis" in expr:
            return {"boxVis": True, "modeVis": True, "readyState": "complete", "textLen": 100}
        if "bard-mode-menu-button" in expr and "getBoundingClientRect" in expr:
            return True
        if "cur_label" in expr or "btn.innerText" in expr:
            return "4 Neon"
        if "const allowBare" in expr:
            return "4 Neon"
        if expr.strip() == "document.querySelectorAll('model-response').length":
            return 0
        if "execCommand" in expr or "Send message" in expr or ("model-response" in expr and "empty ||" in expr):
            return True
        if "stopActive" in expr and "imgCnt" in expr:
            return probe_fn()
        if "isStopActive" in expr:
            return bool(stop_fn()) if stop_fn is not None else False
        if "window.__agyExtractBuf = window.__agyResp = md" in expr or "window.__agyResp =" in expr:
            return len(answer_md)
        if "window.__agyResp.slice(" in expr:
            return {"total": len(answer_md), "text": answer_md, "next": len(answer_md)}
        if expr.strip() == "location.href":
            return chat_url
        return ""

    return _fake_js


def test_b16_stream_settle_tracker_text_len_override_contract() -> None:
    tr = web_relay.StreamSettleTracker(baseline_count=0, min_stable_hits=3, min_stable_span_s=2.0)

    # Silent thinking with text_len_override=0 must NOT bump max_len or set last_growth_at.
    for t in (0.0, 5.0, 10.0):
        s = tr.update(text="", response_count=1, stop_visible=True, text_len_override=0, sig_override=None, now=t)
        assert s.has_content is False
        assert s.settled is False
        assert tr.max_len == 0
        assert tr.last_growth_at is None

    # Empty response with stop_visible=False must NEVER settle.
    for t in (12.0, 13.5, 15.0):
        s = tr.update(text="", response_count=1, stop_visible=False, text_len_override=0, sig_override=None, now=t)
        assert s.has_content is False
        assert s.settled is False

    # Streaming length 1000 -> 2500 -> 5000 -> 9500 with constant 89-char sig_override updates max_len & last_growth_at.
    const_tail = "x" * 80
    for idx, (t, cur_len) in enumerate(((20.0, 1000), (60.0, 2500), (105.0, 5000), (150.0, 9500))):
        sig = f"{cur_len:04d}:0:0:{const_tail}"  # constant 89 chars across 1000..9500
        assert len(sig) == 89
        s = tr.update(text="", response_count=1, stop_visible=True, text_len_override=cur_len, sig_override=sig, now=t)
        assert s.has_content is True
        assert tr.max_len == cur_len
        assert tr.last_growth_at == pytest.approx(t)
        assert web_relay.GeminiRelayDriver.should_extend_grace(tr, t + 1.0, 90.0) is True
        if idx > 0:
            assert s.settled is False


def test_b16_harness_real_dom_silent_thinking_survives_base_deadline_and_never_settles_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(web_relay.os, "getuid", lambda: 99999811)
    monkeypatch.setattr(web_relay.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setenv("AGY_BRIDGE_LEGACY_SINGLE_TAB", "0")

    # Part A: Silent thinking with real-DOM sig="0:0:0:" (no normText) survives past 420s into thinking grace.
    script = web_relay._build_browser_harness_relay_script(
        task_id="tid_b16_think",
        task_text="Deep analysis",
        candidates=["4 Neon"],
        thinking="XHigh",
        timeout=420,
    )
    ast.parse(script)

    clock = {"t": 1000.0}
    in_loop = {"active": False, "stop": True}
    answer_md = "Final answer after 450s silent thinking."

    def probe_think() -> Dict[str, Any]:
        in_loop["active"] = True
        elapsed = clock["t"] - 1000.0
        if elapsed < 450.0:
            in_loop["stop"] = True
            return {
                "count": 1,
                "activeIdx": 0,
                "stopActive": True,
                "hasSpinner": False,
                "err": False,
                "len": 0,
                "imgCnt": 0,
                "svgCnt": 0,
                "sig": "0:0:0:",
                "unclosedFence": False,
                "href": "https://gemini.google.com/app/b16think",
            }
        in_loop["stop"] = False
        return {
            "count": 1,
            "activeIdx": 0,
            "stopActive": False,
            "hasSpinner": False,
            "err": False,
            "len": len(answer_md),
            "imgCnt": 0,
            "svgCnt": 0,
            "sig": f"{len(answer_md)}:0:0:{answer_md}",
            "unclosedFence": False,
            "href": "https://gemini.google.com/app/b16think",
        }

    fake_js = _make_harness_fake_js(
        probe_fn=probe_think,
        answer_md=answer_md,
        stop_fn=lambda: in_loop["stop"],
        chat_url="https://gemini.google.com/app/b16think",
    )

    def fake_cdp(method: str, **params: Any) -> Any:
        if method == "Target.createTarget":
            return {"targetId": "tab-b16-think"}
        if method == "Target.attachToTarget":
            return {"sessionId": "sess-b16-think"}
        if method == "Runtime.evaluate":
            return {"result": {"value": fake_js(params.get("expression", ""))}}
        return {}

    def fake_wait(s: float) -> None:
        if in_loop["active"] and (clock["t"] - 1000.0) < 445.0:
            clock["t"] += 50.0
        else:
            clock["t"] += float(s)

    out = io.StringIO()
    ns = {"list_tabs": lambda include_chrome=False: [], "current_tab": lambda: {}, "cdp": fake_cdp, "wait": fake_wait}
    with mock.patch("sys.stdout", out), mock.patch("time.monotonic", side_effect=lambda: clock["t"]), mock.patch("time.sleep", return_value=None):
        exec(compile(script, "<b16_think>", "exec"), ns, ns)
    parsed = web_relay._parse_harness_result_stdout(out.getvalue())
    assert parsed is not None and parsed["ok"] is True, f"B16 silent thinking failed: {parsed}"
    assert parsed["result_md"] == answer_md

    # Part B: Empty response {len:0, imgCnt:0, svgCnt:0, sig:"0:0:0:", stopActive:False} must NEVER settle on "0:0:0:".
    script_empty = web_relay._build_browser_harness_relay_script(
        task_id="tid_b16_empty",
        task_text="Quick test",
        candidates=["4 Carbon"],
        timeout=15,
    )
    clock2 = {"t": 2000.0}
    polls = {"n": 0}

    def probe_empty() -> Dict[str, Any]:
        polls["n"] += 1
        return {
            "count": 1,
            "activeIdx": 0,
            "stopActive": False,
            "hasSpinner": False,
            "err": False,
            "len": 0,
            "imgCnt": 0,
            "svgCnt": 0,
            "sig": "0:0:0:",
            "unclosedFence": False,
            "href": "https://gemini.google.com/app/b16empty",
        }

    fake_js_empty = _make_harness_fake_js(
        probe_fn=probe_empty,
        answer_md="",
        stop_fn=lambda: False,
        chat_url="https://gemini.google.com/app/b16empty",
    )

    def fake_cdp_empty(method: str, **params: Any) -> Any:
        if method == "Target.createTarget":
            return {"targetId": "tab-b16-empty"}
        if method == "Target.attachToTarget":
            return {"sessionId": "sess-b16-empty"}
        if method == "Runtime.evaluate":
            return {"result": {"value": fake_js_empty(params.get("expression", ""))}}
        return {}

    out2 = io.StringIO()
    ns2 = {
        "list_tabs": lambda include_chrome=False: [],
        "current_tab": lambda: {},
        "cdp": fake_cdp_empty,
        "wait": lambda s: clock2.__setitem__("t", clock2["t"] + max(float(s), 1.0)),
    }
    with mock.patch("sys.stdout", out2), mock.patch("time.monotonic", side_effect=lambda: clock2["t"]), mock.patch("time.sleep", return_value=None):
        exec(compile(script_empty, "<b16_empty>", "exec"), ns2, ns2)
    parsed2 = web_relay._parse_harness_result_stdout(out2.getvalue())
    assert parsed2 is not None and parsed2["ok"] is False
    assert parsed2.get("timeout_error") is True
    assert polls["n"] >= 5


def test_b16_harness_long_streaming_constant_sig_len_survives_and_frozen_exits_at_90s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(web_relay.os, "getuid", lambda: 99999812)
    monkeypatch.setattr(web_relay.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setenv("AGY_BRIDGE_LEGACY_SINGLE_TAB", "0")

    # Part A: Streaming 1000 -> 2500 -> 5000 -> 9500 with constant 89-char sig stays alive past base_deadline + 90s.
    script = web_relay._build_browser_harness_relay_script(
        task_id="tid_b16_stream",
        task_text="Stream long response",
        candidates=["4 Neon"],
        timeout=120,
    )
    clock = {"t": 1000.0}
    in_loop = {"active": False, "stop": True}
    answer_md = "Long completed answer " + ("Z" * 9500)

    def probe_stream() -> Dict[str, Any]:
        in_loop["active"] = True
        elapsed = clock["t"] - 1000.0
        tail = "A" * 80
        if elapsed < 40.0:
            cur_len = 1000
        elif elapsed < 100.0:
            cur_len = 2500
        elif elapsed < 160.0:
            cur_len = 5000
        elif elapsed < 225.0:
            cur_len = 9500
        else:
            in_loop["stop"] = False
            return {
                "count": 1,
                "activeIdx": 0,
                "stopActive": False,
                "hasSpinner": False,
                "err": False,
                "len": len(answer_md),
                "imgCnt": 0,
                "svgCnt": 0,
                "sig": f"{len(answer_md)}:0:0:{answer_md[-80:]}",
                "unclosedFence": False,
                "href": "https://gemini.google.com/app/b16stream",
            }
        sig = f"{cur_len:04d}:0:0:{tail}"
        assert len(sig) == 89
        in_loop["stop"] = True
        return {
            "count": 1,
            "activeIdx": 0,
            "stopActive": True,
            "hasSpinner": False,
            "err": False,
            "len": cur_len,
            "imgCnt": 0,
            "svgCnt": 0,
            "sig": sig,
            "unclosedFence": False,
            "href": "https://gemini.google.com/app/b16stream",
        }

    fake_js = _make_harness_fake_js(
        probe_fn=probe_stream,
        answer_md=answer_md,
        stop_fn=lambda: in_loop["stop"],
        chat_url="https://gemini.google.com/app/b16stream",
    )

    def fake_cdp(method: str, **params: Any) -> Any:
        if method == "Target.createTarget":
            return {"targetId": "tab-b16-stream"}
        if method == "Target.attachToTarget":
            return {"sessionId": "sess-b16-stream"}
        if method == "Runtime.evaluate":
            return {"result": {"value": fake_js(params.get("expression", ""))}}
        return {}

    def fake_wait(s: float) -> None:
        if in_loop["active"] and (clock["t"] - 1000.0) < 220.0:
            clock["t"] += 20.0
        else:
            clock["t"] += float(s)

    out = io.StringIO()
    ns = {"list_tabs": lambda include_chrome=False: [], "current_tab": lambda: {}, "cdp": fake_cdp, "wait": fake_wait}
    with mock.patch("sys.stdout", out), mock.patch("time.monotonic", side_effect=lambda: clock["t"]), mock.patch("time.sleep", return_value=None):
        exec(compile(script, "<b16_stream>", "exec"), ns, ns)
    parsed = web_relay._parse_harness_result_stdout(out.getvalue())
    assert parsed is not None and parsed["ok"] is True, f"Expected streaming response past base_deadline+90s to succeed: {parsed}"
    assert parsed["result_md"] == answer_md

    # Part B: Truly frozen {len: 1500, same sig, stopActive: True} still exits at 90s idle.
    script_frozen = web_relay._build_browser_harness_relay_script(
        task_id="tid_b16_frozen",
        task_text="Frozen stream",
        candidates=["4 Neon"],
        timeout=60,
    )
    clock_f = {"t": 1000.0}
    in_loop_f = {"active": False}
    frozen_sig = "1500:0:0:" + ("B" * 80)

    def probe_frozen() -> Dict[str, Any]:
        in_loop_f["active"] = True
        return {
            "count": 1,
            "activeIdx": 0,
            "stopActive": True,
            "hasSpinner": False,
            "err": False,
            "len": 1500,
            "imgCnt": 0,
            "svgCnt": 0,
            "sig": frozen_sig,
            "unclosedFence": False,
            "href": "https://gemini.google.com/app/b16frozen",
        }

    fake_js_f = _make_harness_fake_js(
        probe_fn=probe_frozen,
        answer_md="partial frozen text",
        stop_fn=lambda: True,
        chat_url="https://gemini.google.com/app/b16frozen",
    )

    def fake_cdp_f(method: str, **params: Any) -> Any:
        if method == "Target.createTarget":
            return {"targetId": "tab-b16-frozen"}
        if method == "Target.attachToTarget":
            return {"sessionId": "sess-b16-frozen"}
        if method == "Runtime.evaluate":
            return {"result": {"value": fake_js_f(params.get("expression", ""))}}
        return {}

    def fake_wait_f(s: float) -> None:
        clock_f["t"] += 5.0 if in_loop_f["active"] else float(s)

    out_f = io.StringIO()
    ns_f = {"list_tabs": lambda include_chrome=False: [], "current_tab": lambda: {}, "cdp": fake_cdp_f, "wait": fake_wait_f}
    with mock.patch("sys.stdout", out_f), mock.patch("time.monotonic", side_effect=lambda: clock_f["t"]), mock.patch("time.sleep", return_value=None):
        exec(compile(script_frozen, "<b16_frozen>", "exec"), ns_f, ns_f)
    parsed_f = web_relay._parse_harness_result_stdout(out_f.getvalue())
    assert parsed_f is not None and parsed_f["ok"] is False
    assert parsed_f.get("timeout_error") is True
    # Growth occurred at ~1000s; timeout=60s -> base_deadline=1060s; 90s idle -> exits around 1090..1100s (well before hard_deadline 1180s).
    assert 1085.0 <= clock_f["t"] <= 1105.0


def test_b23_tabs_in_use_tracking_and_dead_pid_orphan_reaper_safety(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ipc_dir = tmp_path / "ipc_b23"
    ipc_dir.mkdir(parents=True)
    pool_file = ipc_dir / "warm_tabs.json"

    # Backward compatibility: warm_tabs.json without "in_use" key.
    pool_file.write_text(
        json.dumps(
            {
                "version": 1,
                "tabs": [
                    {
                        "targetId": "pooled-active-tab",
                        "url": "https://gemini.google.com/app",
                        "account_idx": None,
                        "last_used_at": 1000.0,
                        "owned_by_bridge": True,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    assert web_relay.collect_dead_bridge_orphan_tabs(
        live_target_ids=["pooled-active-tab", "user-tab"],
        ipc_dir=ipc_dir,
        is_pid_alive=lambda _pid: False,
    ) == []
    assert web_relay.unmark_warm_tab_in_use("pooled-active-tab", ipc_dir=ipc_dir) is False

    # Mark tabs in use with different PIDs and ownership flags.
    assert web_relay.mark_warm_tab_in_use("dead-bridge-tab", pid=424242, ipc_dir=ipc_dir, now=1010.0) is True
    assert web_relay.mark_warm_tab_in_use("live-bridge-tab", pid=525252, ipc_dir=ipc_dir, now=1011.0) is True
    assert web_relay.mark_warm_tab_in_use("eperm-bridge-tab", pid=626262, ipc_dir=ipc_dir, now=1012.0) is True
    assert stat.S_IMODE(pool_file.stat().st_mode) == 0o600

    # Inject a non-bridge-owned record and a dead-PID record whose targetId is still in active "tabs".
    raw = json.loads(pool_file.read_text(encoding="utf-8"))
    raw["in_use"].append({"targetId": "user-tab-hijack", "pid": 424242, "started_at": 1013.0, "owned_by_bridge": False})
    raw["in_use"].append({"targetId": "pooled-active-tab", "pid": 424242, "started_at": 1014.0, "owned_by_bridge": True})
    pool_file.write_text(json.dumps(raw), encoding="utf-8")

    # Preserve in_use across register_warm_tab / prune_warm_tabs.
    monkeypatch.setenv("AGY_BRIDGE_WARM_TABS_MAX", "2")
    assert web_relay.register_warm_tab(
        "pooled-active-tab-2",
        url="https://gemini.google.com/app",
        live_target_ids=["pooled-active-tab", "pooled-active-tab-2", "dead-bridge-tab", "live-bridge-tab", "eperm-bridge-tab", "user-tab-hijack", "unknown-user-tab"],
        ipc_dir=ipc_dir,
        now=1020.0,
    ) is True
    raw_after_reg = json.loads(pool_file.read_text(encoding="utf-8"))
    assert any(e.get("targetId") == "dead-bridge-tab" for e in raw_after_reg.get("in_use", []))

    # Real os.kill semantics: ProcessLookupError => dead, PermissionError => alive, None => alive.
    def _fake_os_kill(pid: int, sig: int) -> None:
        assert sig == 0
        if pid == 424242:
            raise ProcessLookupError(pid, "no such process")
        if pid == 626262:
            raise PermissionError(pid, "operation not permitted")
        return None

    with mock.patch.object(web_relay.os, "kill", side_effect=_fake_os_kill):
        reap = web_relay.collect_dead_bridge_orphan_tabs(
            live_target_ids=[
                "dead-bridge-tab",
                "live-bridge-tab",
                "eperm-bridge-tab",
                "user-tab-hijack",
                "unknown-user-tab",
                "pooled-active-tab",
            ],
            ipc_dir=ipc_dir,
        )
    assert reap == ["dead-bridge-tab"]

    # Calling again is idempotent (already cleaned from in_use), and live-bridge-tab can be unmarked cleanly.
    with mock.patch.object(web_relay.os, "kill", side_effect=_fake_os_kill):
        assert web_relay.collect_dead_bridge_orphan_tabs(live_target_ids=["dead-bridge-tab", "live-bridge-tab"], ipc_dir=ipc_dir) == []
    assert web_relay.unmark_warm_tab_in_use("live-bridge-tab", ipc_dir=ipc_dir) is True
    assert web_relay.unmark_warm_tab_in_use("live-bridge-tab", ipc_dir=ipc_dir) is False


def test_b23_tabs_harness_script_reaps_dead_orphan_and_tracks_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(web_relay.os, "getuid", lambda: 99999813)
    monkeypatch.setattr(web_relay.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setenv("AGY_BRIDGE_WARM_TABS_MAX", "2")

    for flag in ("0", "1"):
        monkeypatch.setenv("AGY_BRIDGE_LEGACY_SINGLE_TAB", flag)
        src = web_relay._build_browser_harness_relay_script(
            task_id=f"tid_b23_ast_{flag}",
            task_text="AST check",
            candidates=["4 Carbon"],
            timeout=30,
        )
        ast.parse(src)

    monkeypatch.setenv("AGY_BRIDGE_LEGACY_SINGLE_TAB", "0")
    assert web_relay.mark_warm_tab_in_use("dead-orphan-99", pid=987654321, now=1000.0) is True

    script = web_relay._build_browser_harness_relay_script(
        task_id="tid_b23_live",
        task_text="Run task",
        candidates=["4 Neon"],
        timeout=60,
    )
    answer_md = "B23 lifecycle ok."
    closed_targets: List[str] = []
    seen_in_use_during_run: List[bool] = []
    pool_path, _ = web_relay._warm_tabs_pool_paths()

    def probe_ok() -> Dict[str, Any]:
        snap = json.loads(pool_path.read_text(encoding="utf-8"))
        seen_in_use_during_run.append(any(e.get("targetId") == "new-bridge-tab" for e in snap.get("in_use", [])))
        return {
            "count": 1,
            "activeIdx": 0,
            "stopActive": False,
            "hasSpinner": False,
            "err": False,
            "len": len(answer_md),
            "imgCnt": 0,
            "svgCnt": 0,
            "sig": f"{len(answer_md)}:0:0:{answer_md}",
            "unclosedFence": False,
            "href": "https://gemini.google.com/app/b23chat",
        }

    fake_js = _make_harness_fake_js(
        probe_fn=probe_ok,
        answer_md=answer_md,
        stop_fn=lambda: False,
        chat_url="https://gemini.google.com/app/b23chat",
    )
    clock = {"t": 1000.0}

    def fake_cdp(method: str, **params: Any) -> Any:
        if method == "Target.getTargets":
            return {
                "targetInfos": [
                    {"targetId": "dead-orphan-99"},
                    {"targetId": "user-tab-safe"},
                    {"targetId": "new-bridge-tab"},
                ]
            }
        if method == "Target.closeTarget":
            closed_targets.append(str(params.get("targetId") or ""))
            return {}
        if method == "Target.createTarget":
            return {"targetId": "new-bridge-tab"}
        if method == "Target.attachToTarget":
            return {"sessionId": "sess-b23"}
        if method == "Runtime.evaluate":
            return {"result": {"value": fake_js(params.get("expression", ""))}}
        return {}

    orig_kill = os.kill

    def fake_kill(pid: int, sig: int) -> None:
        if pid == 987654321:
            raise ProcessLookupError(pid, "dead")
        return orig_kill(pid, sig)

    out = io.StringIO()
    ns = {
        "list_tabs": lambda include_chrome=False: [],
        "current_tab": lambda: {},
        "cdp": fake_cdp,
        "wait": lambda s: clock.__setitem__("t", clock["t"] + float(s)),
    }
    with mock.patch("sys.stdout", out), mock.patch.object(web_relay.os, "kill", side_effect=fake_kill), mock.patch(
        "time.monotonic", side_effect=lambda: clock["t"]
    ), mock.patch("time.sleep", return_value=None):
        exec(compile(script, "<b23_harness>", "exec"), ns, ns)

    parsed = web_relay._parse_harness_result_stdout(out.getvalue())
    assert parsed is not None and parsed["ok"] is True
    assert "dead-orphan-99" in closed_targets
    assert "user-tab-safe" not in closed_targets
    assert any(seen_in_use_during_run)
    # Pooled back at end -> unmarked from in_use and placed in tabs.
    final_pool = json.loads(pool_path.read_text(encoding="utf-8"))
    assert not any(e.get("targetId") == "new-bridge-tab" for e in final_pool.get("in_use", []))
    assert any(t.get("targetId") == "new-bridge-tab" for t in final_pool.get("tabs", []))


def test_b21_mcp_run_preserves_validated_caller_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGY_BRIDGE_ROOT", str(tmp_path / "broot_b21"))
    monkeypatch.setenv("AGY_BRIDGE_MCP_SYNC_AUTO_PROMOTE", "1")
    seen_sources: List[str] = []

    def _fake_spawn(**kwargs: Any) -> Dict[str, Any]:
        seen_sources.append(str(kwargs.get("source") or ""))
        return {"dispatched": True, "job_id": f"bg-b21-{len(seen_sources)}"}

    with mock.patch.object(autopilot, "spawn_background_job", side_effect=_fake_spawn):
        for valid_src in ("stop_blind_audit", "log_compress", "autopilot_hook", "v3.2-sub_agent"):
            txt, is_err = mcp_server._handle_run_tool(
                {"prompt": "Run background audit", "background": True, "source": valid_src}
            )
            assert is_err is False
            assert json.loads(txt)["dispatched"] is True

        for bad_src in ("../escape", "UPPER_CASE", "bad;rm", "a" * 41, "", "line\nbreak", 123, None):
            txt, is_err = mcp_server._handle_run_tool(
                {"prompt": "Run background fallback", "background": True, "source": bad_src}
            )
            assert is_err is False
            assert json.loads(txt)["dispatched"] is True

    assert seen_sources[:4] == ["stop_blind_audit", "log_compress", "autopilot_hook", "v3.2-sub_agent"]
    assert seen_sources[4:] == ["mcp_background"] * 8

    # Sync auto-promote also honors safe source and falls back to "mcp_run".
    seen_sources.clear()
    with mock.patch.object(autopilot, "spawn_background_job", side_effect=_fake_spawn), mock.patch.object(
        autopilot,
        "wait_job",
        return_value={"ok": False, "timed_out": True, "job_id": "bg-b21-1", "status": "running"},
    ):
        _, is_err_ok = mcp_server._handle_run_tool({"prompt": "Sync with source", "source": "stop_blind_audit", "no_cache": True})
        _, is_err_bad = mcp_server._handle_run_tool({"prompt": "Sync bad source", "source": "../bad", "no_cache": True})
    assert is_err_ok is False and is_err_bad is False
    assert seen_sources == ["stop_blind_audit", "mcp_run"]


def test_b23_wait_caps_mcp_jobs_wait_slice_and_preserves_small_timeouts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    single_calls: List[float] = []
    multi_calls: List[float] = []

    def _fake_wait_job(job_id: str, timeout_s: float = 120.0, **_kw: Any) -> Dict[str, Any]:
        single_calls.append(float(timeout_s))
        return {"ok": True, "timed_out": True, "job_id": job_id, "status": "running"}

    def _fake_wait_jobs(job_ids: List[str], *, wait_mode: str = "all", timeout_s: float = 120.0, **_kw: Any) -> Dict[str, Any]:
        multi_calls.append(float(timeout_s))
        return {"ok": True, "wait_mode": wait_mode, "timed_out": True, "completed_ids": [], "pending_ids": list(job_ids), "jobs": {}}

    monkeypatch.delenv("AGY_BRIDGE_MCP_WAIT_CAP_S", raising=False)
    with mock.patch.object(autopilot, "wait_job", side_effect=_fake_wait_job), mock.patch.object(
        autopilot, "wait_jobs", side_effect=_fake_wait_jobs
    ):
        # Default cap=120.0: small timeouts stay unchanged, large timeouts clamp to 120.0.
        for req in (0.1, 30.0, 120.0, 140.0, 300.0):
            txt, is_err = mcp_server._handle_jobs_tool({"action": "wait", "job_id": "bg-w-1", "timeout_seconds": req})
            assert is_err is False
            assert json.loads(txt)["status"] == "still_running"

            txt_m, is_err_m = mcp_server._handle_jobs_tool({"action": "wait", "job_ids": ["bg-w-1", "bg-w-2"], "timeout_seconds": req})
            assert is_err_m is False
            assert json.loads(txt_m)["timed_out"] is True

        assert single_calls == [0.1, 30.0, 120.0, 120.0, 120.0]
        assert multi_calls == [0.1, 30.0, 120.0, 120.0, 120.0]

        # Custom env cap AGY_BRIDGE_MCP_WAIT_CAP_S=45 and clamped bounds [0.05, 600.0].
        single_calls.clear()
        multi_calls.clear()
        monkeypatch.setenv("AGY_BRIDGE_MCP_WAIT_CAP_S", "45")
        mcp_server._handle_jobs_tool({"action": "wait", "job_id": "bg-w-2", "timeout_seconds": 140.0})
        mcp_server._handle_jobs_tool({"action": "wait", "job_ids": ["bg-w-2"], "timeout_seconds": 140.0})
        assert single_calls == [45.0]
        assert multi_calls == [45.0]

        single_calls.clear()
        monkeypatch.setenv("AGY_BRIDGE_MCP_WAIT_CAP_S", "0.001")
        mcp_server._handle_jobs_tool({"action": "wait", "job_id": "bg-w-3", "timeout_seconds": 5.0})
        assert single_calls == [pytest.approx(0.05)]

        single_calls.clear()
        monkeypatch.setenv("AGY_BRIDGE_MCP_WAIT_CAP_S", "9999")
        mcp_server._handle_jobs_tool({"action": "wait", "job_id": "bg-w-4", "timeout_seconds": 750.0})
        assert single_calls == [pytest.approx(600.0)]
