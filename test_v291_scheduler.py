#!/usr/bin/env python3
"""Deterministic unit and concurrency tests for v2.9.1 adaptive browser slot scheduler."""

from __future__ import annotations

import json
import multiprocessing
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import List, Tuple
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import web_relay  # noqa: E402


def _mp_hold_slot(
    bridge_root_str: str,
    is_heavy: bool,
    hold_seconds: float,
    pace_seconds: float,
    out_queue: multiprocessing.Queue,
) -> None:
    """Subprocess worker: hold a browser slot and report slot id and timings."""
    t0 = time.monotonic()
    try:
        with web_relay._browser_harness_slot_pool(
            bridge_root=bridge_root_str,
            is_heavy=is_heavy,
            pace_seconds=pace_seconds,
            wait_timeout=5.0,
        ) as (slot_idx, wait_ms):
            acquired_ts = time.monotonic()
            out_queue.put(("ok", slot_idx, wait_ms, acquired_ts - t0))
            time.sleep(hold_seconds)
    except Exception as exc:
        out_queue.put(("err", type(exc).__name__, str(exc), time.monotonic() - t0))


def _mp_pacer_worker(
    slots_dir_str: str,
    pace_seconds: float,
    out_queue: multiprocessing.Queue,
) -> None:
    """Subprocess worker: measure staggered completion timestamps from _acquire_launch_pace."""
    t0 = time.monotonic()
    slept = web_relay._acquire_launch_pace(
        Path(slots_dir_str), pace_seconds=pace_seconds, max_jitter=0.0
    )
    done_ts = time.monotonic()
    out_queue.put((t0, done_ts, slept))


def test_config_precedence_clamping_and_heavy_model_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    guard_dir = fake_home / ".config" / "agy-gemini-bridge"
    guard_dir.mkdir(parents=True)
    guard_file = guard_dir / "guard.json"

    monkeypatch.setenv("HOME", str(fake_home))
    for var in (
        "AGY_BRIDGE_MAX_PARALLEL_TABS",
        "AGY_BRIDGE_MAX_HEAVY_TABS",
        "AGY_BRIDGE_LAUNCH_PACE_SECONDS",
    ):
        monkeypatch.delenv(var, raising=False)

    assert web_relay.DEFAULT_MAX_PARALLEL_TABS == 4
    assert web_relay.DEFAULT_MAX_HEAVY_TABS == 2
    assert web_relay.DEFAULT_LAUNCH_PACE_SECONDS == 3.0
    assert web_relay.MIN_LAUNCH_PACE_SECONDS == 0.0
    assert web_relay.MAX_LAUNCH_PACE_SECONDS == 10.0

    assert web_relay.resolve_max_parallel_tabs() == 4
    assert web_relay.resolve_max_heavy_tabs() == 2
    assert web_relay.resolve_launch_pace_seconds() == 3.0

    # guard.json fallback + malformed safety
    guard_file.write_text("{bad-json", encoding="utf-8")
    assert web_relay.resolve_max_parallel_tabs() == 4
    assert web_relay.resolve_max_heavy_tabs() == 2
    assert web_relay.resolve_launch_pace_seconds() == 3.0

    guard_file.write_text(
        json.dumps(
            {
                "max_parallel_tabs": 5,
                "max_heavy_tabs": 3,
                "launch_pace_seconds": 2.5,
            }
        ),
        encoding="utf-8",
    )
    assert web_relay.resolve_max_parallel_tabs() == 5
    assert web_relay.resolve_max_heavy_tabs() == 3
    assert web_relay.resolve_launch_pace_seconds() == 2.5

    # Env overrides guard.json and clamps
    monkeypatch.setenv("AGY_BRIDGE_MAX_PARALLEL_TABS", "20")
    monkeypatch.setenv("AGY_BRIDGE_MAX_HEAVY_TABS", "15")
    monkeypatch.setenv("AGY_BRIDGE_LAUNCH_PACE_SECONDS", "0.8")
    assert web_relay.resolve_max_parallel_tabs() == 12
    assert web_relay.resolve_max_heavy_tabs() == 12
    assert web_relay.resolve_launch_pace_seconds() == 0.8

    # Heavy cap clamps to max_parallel_tabs when lower
    assert web_relay.resolve_max_heavy_tabs(explicit=None, max_parallel_tabs=2) == 2
    assert web_relay.resolve_max_heavy_tabs(explicit=0, max_parallel_tabs=6) == 1
    assert web_relay.resolve_max_heavy_tabs(explicit=9, max_parallel_tabs=6) == 6

    # Pace clamps [0.0, 10.0] and rejects NaN / bad values
    assert web_relay.resolve_launch_pace_seconds(explicit=-1.0) == 0.0
    assert web_relay.resolve_launch_pace_seconds(explicit=25.0) == 10.0
    monkeypatch.setenv("AGY_BRIDGE_LAUNCH_PACE_SECONDS", "nan")
    assert web_relay.resolve_launch_pace_seconds() == 2.5

    # Heavy model / thinking detection
    assert web_relay.is_heavy_model_request("4 Neon", "Medium") is True
    assert web_relay.is_heavy_model_request("gemini-neon-pro", None) is True
    assert web_relay.is_heavy_model_request("4 Hydrogen", "XHigh") is True
    assert web_relay.is_heavy_model_request("4 Hydrogen", "  xhigh ") is True
    assert web_relay.is_heavy_model_request("4 Hydrogen", "High") is False
    assert web_relay.is_heavy_model_request("4 Carbon", "Medium") is False
    assert web_relay.is_heavy_model_request("auto", None) is False
    assert web_relay.is_heavy_model_request(None, None) is False


def test_heavy_lane_isolation_leaves_fast_slots_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "fake_home"))
    for var in (
        "AGY_BRIDGE_MAX_PARALLEL_TABS",
        "AGY_BRIDGE_MAX_HEAVY_TABS",
        "AGY_BRIDGE_LEGACY_SINGLE_TAB",
    ):
        monkeypatch.delenv(var, raising=False)

    ctx = multiprocessing.get_context("spawn")
    q: multiprocessing.Queue = ctx.Queue()
    workers: List[multiprocessing.Process] = []

    for _ in range(2):
        p = ctx.Process(target=_mp_hold_slot, args=(str(tmp_path), True, 0.8, 0.0, q))
        p.start()
        workers.append(p)

    try:
        acquired_heavy = [q.get(timeout=5.0) for _ in range(2)]
        assert all(item[0] == "ok" for item in acquired_heavy), acquired_heavy

        status = web_relay.get_browser_slot_pool_status(tmp_path)
        assert status["max_slots"] == 4
        assert status["busy_slots"] == 2
        assert status["free_slots"] == 2
        assert status["max_heavy_slots"] == 2
        assert status["heavy_busy_slots"] == 2
        assert status["heavy_free_slots"] == 0
        assert status["heavy_busy_slot_ids"] == [0, 1]
        assert status["heavy_all_busy"] is True
        assert status["all_busy"] is False
        assert status["effective_max_slots"] == 4
        assert status["cooldown_remaining_s"] == 0.0

        # 3rd heavy request times out quickly with WebRelayError (never steals the 2 fast slots)
        with pytest.raises(web_relay.WebRelayError):
            with web_relay._browser_harness_slot_pool(
                bridge_root=tmp_path,
                is_heavy=True,
                pace_seconds=0.0,
                wait_timeout=0.15,
            ):
                pass

        # Light requests immediately acquire the remaining 2 fast slots
        with web_relay._browser_harness_slot_pool(
            bridge_root=tmp_path,
            is_heavy=False,
            pace_seconds=0.0,
            wait_timeout=0.5,
        ) as (slot_3, _):
            assert slot_3 in (2, 3)
            with web_relay._browser_harness_slot_pool(
                bridge_root=tmp_path,
                is_heavy=False,
                pace_seconds=0.0,
                wait_timeout=0.5,
            ) as (slot_4, _):
                assert slot_4 in (2, 3)
                assert slot_4 != slot_3
    finally:
        for p in workers:
            p.join(timeout=5.0)


def test_heavy_releases_heavy_lock_immediately_when_slot_busy_no_deadlock(
    tmp_path: Path,
) -> None:
    # Fill all 2 standard slots with light requests while heavy_0 remains free
    with web_relay._browser_harness_slot_pool(
        bridge_root=tmp_path,
        max_slots=2,
        max_heavy_slots=1,
        is_heavy=False,
        pace_seconds=0.0,
    ):
        with web_relay._browser_harness_slot_pool(
            bridge_root=tmp_path,
            max_slots=2,
            max_heavy_slots=1,
            is_heavy=False,
            pace_seconds=0.0,
        ):
            with pytest.raises(web_relay.WebRelayError):
                with web_relay._browser_harness_slot_pool(
                    bridge_root=tmp_path,
                    max_slots=2,
                    max_heavy_slots=1,
                    is_heavy=True,
                    pace_seconds=0.0,
                    wait_timeout=0.12,
                ):
                    pass

            status = web_relay.get_browser_slot_pool_status(
                tmp_path, max_slots=2, max_heavy_slots=1
            )
            assert status["heavy_busy_slots"] == 0
            assert status["heavy_free_slots"] == 1
            assert status["heavy_busy_slot_ids"] == []


def test_launch_pacer_reservation_does_not_hold_lock_during_sleep(tmp_path: Path) -> None:
    slots_dir = web_relay._ensure_browser_slots_dir(tmp_path)
    ctx = multiprocessing.get_context("spawn")
    q: multiprocessing.Queue = ctx.Queue()

    pace = 0.25
    procs = [
        ctx.Process(target=_mp_pacer_worker, args=(str(slots_dir), pace, q))
        for _ in range(3)
    ]
    for p in procs:
        p.start()

    results: List[Tuple[float, float, float]] = [q.get(timeout=5.0) for _ in range(3)]
    for p in procs:
        p.join(timeout=5.0)

    results.sort(key=lambda r: r[1])
    done_times = [r[1] for r in results]
    assert done_times[1] - done_times[0] >= pace * 0.8
    assert done_times[2] - done_times[1] >= pace * 0.8

    # Direct verification that launch_pacer.lock is released BEFORE sleeping
    slept_events: List[float] = []
    # Prime last_launch_ts so the next caller must sleep
    web_relay._acquire_launch_pace(slots_dir, pace_seconds=0.35, max_jitter=0.0)
    t1 = threading.Thread(
        target=lambda: slept_events.append(
            web_relay._acquire_launch_pace(slots_dir, pace_seconds=0.35, max_jitter=0.0)
        )
    )
    t1.start()
    time.sleep(0.05)
    assert web_relay._is_flock_held(slots_dir / "launch_pacer.lock") is False
    t1.join(timeout=2.0)
    assert len(slept_events) == 1 and slept_events[0] > 0.2

    # Zero pace short-circuits immediately
    assert web_relay._acquire_launch_pace(slots_dir, pace_seconds=0.0) == 0.0


def test_circuit_breaker_trip_and_gradual_recovery(tmp_path: Path) -> None:
    configured = 6

    assert web_relay.is_rate_limit_or_challenge_error("HTTP 429 Too Many Requests") is True
    assert web_relay.is_rate_limit_or_challenge_error("Verify you are human") is True
    assert web_relay.is_rate_limit_or_challenge_error("CAPTCHA required") is True
    assert web_relay.is_rate_limit_or_challenge_error("Unusual traffic detected") is True
    assert web_relay.is_rate_limit_or_challenge_error("Something went wrong") is True
    assert web_relay.is_rate_limit_or_challenge_error("DOM selector timeout") is False

    eff, cd = web_relay.get_effective_parallel_tabs(tmp_path, configured)
    assert eff == 6 and cd == 0.0

    # Rate-limit immediately halves 6 -> 3 with 30s cooldown
    st = web_relay.record_browser_slot_failure(
        tmp_path, configured, error_msg="HTTP 429 Too Many Requests"
    )
    assert st["effective_max_tabs"] == 3
    eff, cd = web_relay.get_effective_parallel_tabs(tmp_path, configured)
    assert eff == 3
    assert 25.0 <= cd <= 30.0

    # Second trip clamps at floor 2 (3 -> 2)
    web_relay.record_browser_slot_failure(
        tmp_path, configured, error_msg="Please verify you are human (captcha)"
    )
    eff, _ = web_relay.get_effective_parallel_tabs(tmp_path, configured)
    assert eff == 2

    # 4 successes do not recover; 5th steps +1 (2 -> 3)
    for _ in range(4):
        web_relay.record_browser_slot_success(tmp_path, configured)
    assert web_relay.get_effective_parallel_tabs(tmp_path, configured)[0] == 2

    web_relay.record_browser_slot_success(tmp_path, configured)
    assert web_relay.get_effective_parallel_tabs(tmp_path, configured)[0] == 3

    # 15 more successes step 3 -> 4 -> 5 -> 6 (None)
    final_st = {}
    for _ in range(15):
        final_st = web_relay.record_browser_slot_success(tmp_path, configured)
    assert final_st["effective_max_tabs"] is None
    assert web_relay.get_effective_parallel_tabs(tmp_path, configured) == (6, 0.0)


def test_circuit_breaker_generic_errors_decay_configured_one_and_corrupt_json(
    tmp_path: Path,
) -> None:
    configured = 6

    # Single generic error does not trip
    web_relay.record_browser_slot_failure(
        tmp_path, configured, error_msg="DOM selector timeout"
    )
    assert web_relay.get_effective_parallel_tabs(tmp_path, configured) == (6, 0.0)

    # 2nd consecutive generic error trips: 6 -> 3
    web_relay.record_browser_slot_failure(
        tmp_path, configured, error_msg="Navigation aborted"
    )
    eff, cd = web_relay.get_effective_parallel_tabs(tmp_path, configured)
    assert eff == 3 and cd > 0.0

    # 900s decay allows single success to step up (+1)
    cb_file = tmp_path / "00_STATE" / "browser_slots" / "circuit_breaker.json"
    st = json.loads(cb_file.read_text(encoding="utf-8"))
    st["last_trip_ts"] = time.time() - 905.0
    cb_file.write_text(json.dumps(st), encoding="utf-8")
    after_decay = web_relay.record_browser_slot_success(tmp_path, configured)
    assert after_decay["effective_max_tabs"] == 4

    # Corrupt JSON fails safe to (configured, 0.0)
    cb_file.write_text("{corrupt_json:::", encoding="utf-8")
    assert web_relay.get_effective_parallel_tabs(tmp_path, configured) == (6, 0.0)

    # configured_max == 1 never yields effective_max_tabs > 1
    one_root = tmp_path / "single_slot"
    st_one = web_relay.record_browser_slot_failure(
        one_root, 1, error_msg="429 too many requests"
    )
    assert st_one["effective_max_tabs"] == 1
    eff_one, _ = web_relay.get_effective_parallel_tabs(one_root, 1)
    assert eff_one == 1


def test_slot_pool_respects_circuit_breaker_cooldown_and_effective_cap(
    tmp_path: Path,
) -> None:
    slots_dir = web_relay._ensure_browser_slots_dir(tmp_path)
    cb_file = slots_dir / "circuit_breaker.json"
    now = time.time()
    cb_file.write_text(
        json.dumps(
            {
                "effective_max_tabs": 2,
                "cooldown_until_ts": now + 0.25,
                "consecutive_errors": 2,
                "consecutive_successes": 0,
                "last_trip_ts": now,
            }
        ),
        encoding="utf-8",
    )

    t0 = time.monotonic()
    with web_relay._browser_harness_slot_pool(
        bridge_root=tmp_path,
        max_slots=6,
        pace_seconds=0.0,
        use_circuit_breaker=True,
        wait_timeout=2.0,
    ) as (slot_idx, wait_ms):
        elapsed = time.monotonic() - t0
        assert elapsed >= 0.20
        assert wait_ms >= 200
        assert slot_idx in (0, 1)

        with web_relay._browser_harness_slot_pool(
            bridge_root=tmp_path,
            max_slots=6,
            pace_seconds=0.0,
            use_circuit_breaker=True,
            wait_timeout=1.0,
        ) as (slot_idx_2, _):
            assert slot_idx_2 in (0, 1)
            assert slot_idx_2 != slot_idx
            with pytest.raises(web_relay.WebRelayError) as exc_info:
                with web_relay._browser_harness_slot_pool(
                    bridge_root=tmp_path,
                    max_slots=6,
                    pace_seconds=0.0,
                    use_circuit_breaker=True,
                    wait_timeout=0.1,
                ):
                    pass
            assert "all 2 parallel slots are busy" in str(exc_info.value)


def test_relay_via_browser_harness_wiring_heavy_breaker_and_no_legacy_sleep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "fake_home"))
    monkeypatch.delenv("AGY_BRIDGE_LEGACY_SINGLE_TAB", raising=False)

    # Generated script keeps SLOT_ID constant and drops old hardcoded SLOT_ID sleep
    script = web_relay._build_browser_harness_relay_script(
        task_id="t_v291_script",
        task_text="Ping",
        gemini_url="https://gemini.google.com/app",
        candidates=["4 Neon"],
        thinking="High",
        timeout=30,
        slot_id=3,
    )
    assert "SLOT_ID = 3" in script
    assert "SLOT_ID * 0.15" not in script

    bridge_root = tmp_path / "bridge"
    fake_harness = tmp_path / "browser-harness"
    fake_harness.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_harness.chmod(0o755)

    def _cp(payload: dict) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(
            [str(fake_harness)],
            0,
            stdout="AGY_RELAY_RESULT_JSON:" + json.dumps(payload) + "\n",
            stderr="",
        )

    # 1) Auth error must NOT trip circuit breaker even if text mentions 429
    with mock.patch.object(
        web_relay, "_resolve_browser_harness_bin", return_value=fake_harness
    ), mock.patch.object(
        web_relay.subprocess,
        "run",
        return_value=_cp({"ok": False, "auth_error": True, "error": "Auth check 429"}),
    ):
        with pytest.raises(web_relay.WebRelayAuthError):
            web_relay.relay_via_browser_harness(
                "t_auth",
                "hi",
                bridge_root=bridge_root,
                max_parallel_tabs=6,
                pace_seconds=0.0,
            )
    assert web_relay.get_effective_parallel_tabs(bridge_root, 6) == (6, 0.0)

    # 2) Rate-limit WebRelayError MUST trip circuit breaker (6 -> 3)
    with mock.patch.object(
        web_relay, "_resolve_browser_harness_bin", return_value=fake_harness
    ), mock.patch.object(
        web_relay.subprocess,
        "run",
        return_value=_cp({"ok": False, "error": "HTTP 429 Too Many Requests"}),
    ):
        with pytest.raises(web_relay.WebRelayError):
            web_relay.relay_via_browser_harness(
                "t_429",
                "hi",
                bridge_root=bridge_root,
                max_parallel_tabs=6,
                pace_seconds=0.0,
            )
    eff, cd = web_relay.get_effective_parallel_tabs(bridge_root, 6)
    assert eff == 3 and cd > 0.0
    assert web_relay.read_web_circuit_breaker(bridge_root)["open"] is True

    # Clear cooldown and web circuit breaker for immediate success test, keep eff=3
    cb_file = bridge_root / "00_STATE" / "browser_slots" / "circuit_breaker.json"
    st = json.loads(cb_file.read_text(encoding="utf-8"))
    st["cooldown_until_ts"] = 0.0
    cb_file.write_text(json.dumps(st), encoding="utf-8")
    assert web_relay.clear_web_circuit_breaker(bridge_root) is True

    # 3) Success calls record_browser_slot_success and forwards is_heavy=True for Neon/XHigh
    seen_heavy_flags: List[bool] = []
    orig_pool = web_relay._browser_harness_slot_pool

    def spy_pool(*args, **kwargs):
        seen_heavy_flags.append(bool(kwargs.get("is_heavy")))
        return orig_pool(*args, **kwargs)

    with mock.patch.object(
        web_relay, "_resolve_browser_harness_bin", return_value=fake_harness
    ), mock.patch.object(
        web_relay, "_browser_harness_slot_pool", side_effect=spy_pool
    ), mock.patch.object(
        web_relay.subprocess,
        "run",
        return_value=_cp(
            {
                "ok": True,
                "result_md": "All good",
                "selected_model": "4 Neon",
                "fallback_used": False,
                "latency_s": 0.1,
            }
        ),
    ):
        res_heavy = web_relay.relay_via_browser_harness(
            "t_ok_heavy",
            "hi",
            model="4 Neon",
            thinking="High",
            bridge_root=bridge_root,
            max_parallel_tabs=6,
            pace_seconds=0.0,
        )
        res_light = web_relay.relay_via_browser_harness(
            "t_ok_light",
            "hi",
            model="4 Hydrogen",
            thinking="High",
            bridge_root=bridge_root,
            max_parallel_tabs=6,
            pace_seconds=0.0,
        )

    assert res_heavy["result_md"] == "All good"
    assert res_light["result_md"] == "All good"
    assert seen_heavy_flags == [True, False]
    cb_after = json.loads(cb_file.read_text(encoding="utf-8"))
    assert cb_after["consecutive_errors"] == 0
    assert cb_after["consecutive_successes"] == 2


def test_read_only_probes_do_not_create_bridge_root_or_slots_dir(tmp_path: Path) -> None:
    nonexistent_root = tmp_path / "uninitialized_bridge"
    assert not nonexistent_root.exists()

    assert web_relay.get_effective_parallel_tabs(nonexistent_root, 6) == (6, 0.0)
    assert not nonexistent_root.exists()

    status = web_relay.get_browser_slot_pool_status(nonexistent_root, max_slots=6)
    assert status["max_slots"] == 6
    assert status["free_slots"] == 6
    assert status["effective_max_slots"] == 6
    assert status["cooldown_remaining_s"] == 0.0
    assert not nonexistent_root.exists()

    # Even when slots_dir exists (e.g., from slot_0.lock), absent circuit_breaker.json creates no lock
    slots_dir = nonexistent_root / "00_STATE" / "browser_slots"
    slots_dir.mkdir(parents=True)
    assert web_relay.get_effective_parallel_tabs(nonexistent_root, 6) == (6, 0.0)
    assert not (slots_dir / "circuit_breaker.lock").exists()
    assert not (slots_dir / "circuit_breaker.json").exists()
