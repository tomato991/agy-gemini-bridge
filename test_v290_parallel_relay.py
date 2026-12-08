#!/usr/bin/env python3
"""Deterministic unit and concurrency tests for v2.9.0 multi-tab parallel relay (M1 + M2)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import web_relay  # noqa: E402


def test_resolve_max_parallel_tabs_priority_and_clamping(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home = tmp_path / "home"
    guard_dir = fake_home / ".config" / "agy-gemini-bridge"
    guard_dir.mkdir(parents=True)
    guard_file = guard_dir / "guard.json"

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("AGY_BRIDGE_MAX_PARALLEL_TABS", raising=False)

    # Default when neither explicit, env, nor guard.json exists
    assert web_relay.DEFAULT_MAX_PARALLEL_TABS == 4
    assert web_relay.MIN_PARALLEL_TABS == 1
    assert web_relay.MAX_PARALLEL_TABS == 12
    assert web_relay.resolve_max_parallel_tabs() == 4

    # guard.json fallback + malformed guard.json safety
    guard_file.write_text("{not-valid-json", encoding="utf-8")
    assert web_relay.resolve_max_parallel_tabs() == 4

    guard_file.write_text(json.dumps({"max_parallel_tabs": 5}), encoding="utf-8")
    assert web_relay.resolve_max_parallel_tabs() == 5

    # Env overrides guard.json and clamps [1, 12]
    monkeypatch.setenv("AGY_BRIDGE_MAX_PARALLEL_TABS", "3")
    assert web_relay.resolve_max_parallel_tabs() == 3

    monkeypatch.setenv("AGY_BRIDGE_MAX_PARALLEL_TABS", "99")
    assert web_relay.resolve_max_parallel_tabs() == 12

    monkeypatch.setenv("AGY_BRIDGE_MAX_PARALLEL_TABS", "0")
    assert web_relay.resolve_max_parallel_tabs() == 1

    # Explicit overrides env and clamps [1, 12]
    assert web_relay.resolve_max_parallel_tabs(explicit=5) == 5
    assert web_relay.resolve_max_parallel_tabs(explicit=0) == 1
    assert web_relay.resolve_max_parallel_tabs(explicit=20) == 12


def test_resolve_browser_slot_paths_layout(tmp_path: Path) -> None:
    bridge_root = tmp_path / "bridge"
    paths = web_relay._resolve_browser_slot_paths(bridge_root=bridge_root, max_slots=3)
    expected_dir = bridge_root.resolve() / "00_STATE" / "browser_slots"
    assert paths == [
        expected_dir / "slot_0.lock",
        expected_dir / "slot_1.lock",
        expected_dir / "slot_2.lock",
    ]


def test_slot_pool_three_way_parallelism_wall_time_proof(tmp_path: Path) -> None:
    bridge_root = tmp_path / "bridge"
    hold_s = 0.25
    barrier = threading.Barrier(3, timeout=1.5)
    acquired_slots: list[int] = []
    waits: list[int] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker() -> None:
        try:
            with web_relay._browser_harness_slot_pool(
                bridge_root=bridge_root,
                max_slots=3,
                wait_timeout=5.0,
                pace_seconds=0.0,
            ) as (slot_id, queue_wait_ms):
                with lock:
                    acquired_slots.append(slot_id)
                    waits.append(queue_wait_ms)
                # Proves all 3 threads hold distinct slots simultaneously
                barrier.wait()
                time.sleep(hold_s)
        except BaseException as exc:
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(3)]
    t0 = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)
    elapsed = time.monotonic() - t0

    assert errors == []
    assert sorted(acquired_slots) == [0, 1, 2]
    assert len(waits) == 3
    assert elapsed < 0.55, f"Expected 3-way parallel run < 0.55s, got {elapsed:.3f}s"


def test_slot_pool_saturation_queues_and_times_out(tmp_path: Path) -> None:
    bridge_root = tmp_path / "bridge"
    hold_s = 0.12
    active = 0
    max_active = 0
    results: list[tuple[int, int]] = []
    errors: list[BaseException] = []
    state_lock = threading.Lock()

    def worker() -> None:
        nonlocal active, max_active
        try:
            with web_relay._browser_harness_slot_pool(
                bridge_root=bridge_root,
                max_slots=2,
                wait_timeout=5.0,
                pace_seconds=0.0,
            ) as (slot_id, queue_wait_ms):
                with state_lock:
                    active += 1
                    max_active = max(max_active, active)
                time.sleep(hold_s)
                with state_lock:
                    active -= 1
                    results.append((slot_id, queue_wait_ms))
        except BaseException as exc:
            with state_lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert errors == []
    assert len(results) == 4
    assert max_active == 2
    assert all(sid in (0, 1) for sid, _ in results)
    queued_waits = [w for _, w in results if w > 0]
    assert len(queued_waits) >= 2, f"Expected >=2 queued threads with queue_wait_ms > 0, got {results}"

    # Verify timeout error message when all K slots remain occupied past wait_timeout
    with web_relay._browser_harness_slot_pool(bridge_root=bridge_root, max_slots=2, wait_timeout=2.0, pace_seconds=0.0):
        with web_relay._browser_harness_slot_pool(bridge_root=bridge_root, max_slots=2, wait_timeout=2.0, pace_seconds=0.0):
            with pytest.raises(web_relay.WebRelayError) as exc_info:
                with web_relay._browser_harness_slot_pool(
                    bridge_root=bridge_root, max_slots=2, wait_timeout=0.12, pace_seconds=0.0
                ):
                    pass
            assert "all 2 parallel slots are busy" in str(exc_info.value)


def test_get_browser_slot_pool_status_probes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "fake_home"))
    monkeypatch.delenv("AGY_BRIDGE_MAX_PARALLEL_TABS", raising=False)
    monkeypatch.delenv("AGY_BRIDGE_MAX_HEAVY_TABS", raising=False)
    bridge_root = tmp_path / "bridge"

    st0 = web_relay.get_browser_slot_pool_status(bridge_root=bridge_root, max_slots=3)
    assert st0 == {
        "max_slots": 3,
        "busy_slots": 0,
        "free_slots": 3,
        "busy_slot_ids": [],
        "legacy_lock_held": False,
        "all_busy": False,
        "max_heavy_slots": 2,
        "heavy_busy_slots": 0,
        "heavy_free_slots": 2,
        "heavy_busy_slot_ids": [],
        "heavy_all_busy": False,
        "effective_max_slots": 3,
        "cooldown_remaining_s": 0.0,
    }

    with web_relay._browser_harness_slot_pool(
        bridge_root=bridge_root, max_slots=3, wait_timeout=1.0, pace_seconds=0.0
    ) as (s0, _):
        st1 = web_relay.get_browser_slot_pool_status(bridge_root=bridge_root, max_slots=3)
        assert st1["max_slots"] == 3
        assert st1["busy_slots"] == 1
        assert st1["free_slots"] == 2
        assert st1["busy_slot_ids"] == [s0]
        assert st1["legacy_lock_held"] is False
        assert st1["all_busy"] is False

        with web_relay._browser_harness_slot_pool(
            bridge_root=bridge_root, max_slots=3, wait_timeout=1.0, pace_seconds=0.0
        ):
            with web_relay._browser_harness_slot_pool(
                bridge_root=bridge_root, max_slots=3, wait_timeout=1.0, pace_seconds=0.0
            ):
                st_full = web_relay.get_browser_slot_pool_status(bridge_root=bridge_root, max_slots=3)
                assert st_full["busy_slots"] == 3
                assert st_full["free_slots"] == 0
                assert st_full["busy_slot_ids"] == [0, 1, 2]
                assert st_full["all_busy"] is True

    # Holding legacy browser_harness.lock marks pool all_busy=True and free_slots=0
    legacy_lock = web_relay._resolve_browser_harness_lock_path(bridge_root)
    with web_relay._browser_harness_mutex(legacy_lock, wait_timeout=1.0):
        st_legacy = web_relay.get_browser_slot_pool_status(bridge_root=bridge_root, max_slots=4)
        assert st_legacy["legacy_lock_held"] is True
        assert st_legacy["free_slots"] == 0
        assert st_legacy["all_busy"] is True
        assert st_legacy["heavy_free_slots"] == 0
        assert st_legacy["heavy_all_busy"] is True


def test_generated_relay_script_explicit_session_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGY_BRIDGE_LEGACY_SINGLE_TAB", raising=False)
    script = web_relay._build_browser_harness_relay_script(
        task_id="t_v290_contract",
        task_text="Summarize module",
        gemini_url="https://gemini.google.com/app",
        candidates=["4 Neon"],
        thinking="High",
        timeout=45,
        slot_id=2,
    )
    compile(script, "<v290_parallel_relay_script>", "exec")

    for required in (
        "Target.attachToTarget",
        "flatten=True",
        "session_id=sid",
        "Emulation.setFocusEmulationEnabled",
        "Page.setWebLifecycleState",
        "Target.closeTarget",
        "_response_timeout=30.0",
        "AGY_BRIDGE_CHAT_URL_FILE",
        "SLOT_ID = 2",
    ):
        assert required in script, f"Missing required contract token: {required}"

    assert "switch_tab(" not in script
    assert "activate_tab(" not in script


def test_generated_relay_script_executes_focus_free_cdp_and_closes_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AGY_BRIDGE_LEGACY_SINGLE_TAB", raising=False)
    chat_url_file = tmp_path / "job.chat_url"
    monkeypatch.setenv("AGY_BRIDGE_CHAT_URL_FILE", str(chat_url_file))

    script = web_relay._build_browser_harness_relay_script(
        task_id="t_v290_exec",
        task_text="Hello parallel tab",
        gemini_url="AUTO",
        candidates=["4 Neon"],
        thinking="High",
        timeout=30,
        slot_id=1,
    )

    cdp_calls: list[tuple[str, dict]] = []
    switched: list[str] = []
    activated: list[str] = []

    def fake_eval(expr: str) -> object:
        if "authSel" in expr and "accounts.google.com" in expr and "return state" not in expr:
            return ""
        if "bard-mode-menu-button" in expr and "getBoundingClientRect" in expr:
            return True
        if "cur_label" in expr or "btn.innerText" in expr:
            return "4 Neon"
        if "execCommand" in expr:
            return True
        if expr.strip() == "document.querySelectorAll('model-response').length":
            return 0
        if "Send message" in expr:
            return True
        if "model-response" in expr and "empty ||" in expr:
            return True
        if "stopActive" in expr:
            return {
                "count": 1,
                "stopActive": False,
                "hasSpinner": False,
                "err": False,
                "len": 22,
                "imgCnt": 0,
                "sig": "22:0:ok",
                "href": "https://gemini.google.com/u/1/app/chatxyz789",
            }
        if "window.__agyResp =" in expr:
            return 22
        if "window.__agyResp.slice" in expr:
            return "# Result: t_v290_exec\nOK"
        if expr.strip() == "location.href":
            return "https://gemini.google.com/u/1/app/chatxyz789"
        return ""

    def fake_cdp(method: str, **params):
        cdp_calls.append((method, params))
        if method == "Target.createTarget":
            return {"targetId": "bg-tab-101"}
        if method == "Target.attachToTarget":
            return {"sessionId": "bg-sess-101"}
        if method == "Runtime.evaluate":
            return {"result": {"value": fake_eval(params.get("expression", ""))}}
        return {}

    clock = {"t": 100.0}
    out_buf = io.StringIO()
    ns = {
        "list_tabs": lambda include_chrome=False: [
            {"targetId": "user-tab", "url": "https://gemini.google.com/u/1/app/existing123"}
        ],
        "current_tab": lambda: {"targetId": "other-tab", "url": "https://example.com"},
        "cdp": fake_cdp,
        "switch_tab": lambda tid: switched.append(tid),
        "activate_tab": lambda tid: activated.append(tid),
        "wait": lambda s: clock.__setitem__("t", clock["t"] + float(s)),
    }

    with mock.patch("sys.stdout", out_buf), mock.patch("time.monotonic", side_effect=lambda: clock["t"]), mock.patch(
        "time.sleep", return_value=None
    ):
        exec(compile(script, "<v290_exec>", "exec"), ns, ns)

    parsed = web_relay._parse_harness_result_stdout(out_buf.getvalue())
    assert parsed is not None
    assert parsed["ok"] is True
    assert parsed["gemini_account_prefix"] == "/u/1"
    assert switched == []
    assert activated == []
    assert chat_url_file.read_text(encoding="utf-8").strip() == "https://gemini.google.com/u/1/app/chatxyz789"

    methods = [m for m, _ in cdp_calls]
    assert "Target.createTarget" in methods
    assert "Target.attachToTarget" in methods
    for dom in ("Page.enable", "DOM.enable", "Runtime.enable"):
        assert any(m == dom and p.get("session_id") == "bg-sess-101" for m, p in cdp_calls)
    assert any(
        m == "Emulation.setFocusEmulationEnabled" and p.get("session_id") == "bg-sess-101" and p.get("enabled") is True
        for m, p in cdp_calls
    )
    assert any(
        m == "Page.setWebLifecycleState" and p.get("session_id") == "bg-sess-101" and p.get("state") == "active"
        for m, p in cdp_calls
    )
    assert any(m == "Page.navigate" and p.get("session_id") == "bg-sess-101" for m, p in cdp_calls)
    assert any(m == "Target.detachFromTarget" and p.get("sessionId") == "bg-sess-101" for m, p in cdp_calls)
    assert any(m == "Target.closeTarget" and p.get("targetId") == "bg-tab-101" for m, p in cdp_calls)

    # Even if Runtime.evaluate raises mid-run, Target.closeTarget still runs in finally
    err_cdp_calls: list[tuple[str, dict]] = []

    def failing_cdp(method: str, **params):
        err_cdp_calls.append((method, params))
        if method == "Target.createTarget":
            return {"targetId": "bg-tab-err"}
        if method == "Target.attachToTarget":
            return {"sessionId": "bg-sess-err"}
        if method == "Runtime.evaluate":
            raise RuntimeError("boom_mid_run")
        return {}

    err_out = io.StringIO()
    err_ns = {
        "list_tabs": lambda include_chrome=False: [],
        "current_tab": lambda: {},
        "cdp": failing_cdp,
        "wait": lambda s: None,
    }
    with mock.patch("sys.stdout", err_out):
        exec(compile(script, "<v290_exec_err>", "exec"), err_ns, err_ns)
    err_parsed = web_relay._parse_harness_result_stdout(err_out.getvalue())
    assert err_parsed is not None and err_parsed["ok"] is False
    assert any(m == "Target.closeTarget" and p.get("targetId") == "bg-tab-err" for m, p in err_cdp_calls)


def test_relay_via_browser_harness_parallel_returns_slot_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "fake_home"))
    monkeypatch.setenv("AGY_BRIDGE_MAX_HEAVY_TABS", "3")
    bridge_root = tmp_path / "bridge"
    fake_harness = tmp_path / "browser-harness"
    fake_harness.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_harness.chmod(0o755)

    barrier = threading.Barrier(3, timeout=1.5)
    seen_scripts: list[str] = []
    lock = threading.Lock()

    def fake_run(cmd, **kwargs):
        with lock:
            seen_scripts.append(str(kwargs.get("input") or ""))
        barrier.wait()
        time.sleep(0.25)
        payload = {
            "ok": True,
            "result_md": "Parallel answer",
            "selected_model": "4 Neon",
            "fallback_used": False,
            "latency_s": 0.25,
        }
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout="AGY_RELAY_RESULT_JSON:" + json.dumps(payload) + "\n",
            stderr="",
        )

    results: list[dict] = []
    errors: list[BaseException] = []

    def worker(idx: int) -> None:
        try:
            res = web_relay.relay_via_browser_harness(
                f"t_par_{idx}",
                "Hello",
                bridge_root=bridge_root,
                max_parallel_tabs=3,
                lock_timeout=5.0,
                pace_seconds=0.0,
            )
            with lock:
                results.append(res)
        except BaseException as exc:
            with lock:
                errors.append(exc)

    with mock.patch.object(web_relay, "_resolve_browser_harness_bin", return_value=fake_harness), mock.patch.object(
        web_relay.subprocess, "run", side_effect=fake_run
    ):
        threads = [threading.Thread(target=worker, args=(i,)) for i in range(3)]
        t0 = time.monotonic()
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)
        elapsed = time.monotonic() - t0

    assert errors == []
    assert len(results) == 3
    assert elapsed < 0.55
    assert sorted(r["slot_id"] for r in results) == [0, 1, 2]
    assert all(isinstance(r["queue_wait_ms"], int) and r["queue_wait_ms"] >= 0 for r in results)
    assert any("SLOT_ID = 0" in s for s in seen_scripts)
    assert any("SLOT_ID = 1" in s for s in seen_scripts)
    assert any("SLOT_ID = 2" in s for s in seen_scripts)
