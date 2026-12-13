"""Tests for 2-level priority FCFS browser slot queue and sidecar priority demotion."""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import autopilot  # noqa: E402
import web_relay  # noqa: E402


def test_resolve_slot_priority_explicit_env_and_caller_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGY_BRIDGE_SLOT_PRIORITY", raising=False)
    monkeypatch.delenv("AGY_BRIDGE_CALLER_KIND", raising=False)
    assert web_relay.resolve_slot_priority() == web_relay.SLOT_PRIORITY_HIGH
    assert web_relay.resolve_slot_priority(1) == web_relay.SLOT_PRIORITY_LOW
    assert web_relay.resolve_slot_priority(0) == web_relay.SLOT_PRIORITY_HIGH

    monkeypatch.setenv("AGY_BRIDGE_CALLER_KIND", "swarm_sidecar")
    assert web_relay.resolve_slot_priority() == web_relay.SLOT_PRIORITY_LOW
    assert web_relay.resolve_slot_priority(0) == web_relay.SLOT_PRIORITY_HIGH

    monkeypatch.setenv("AGY_BRIDGE_SLOT_PRIORITY", "high")
    assert web_relay.resolve_slot_priority() == web_relay.SLOT_PRIORITY_HIGH
    monkeypatch.setenv("AGY_BRIDGE_SLOT_PRIORITY", "low")
    assert web_relay.resolve_slot_priority() == web_relay.SLOT_PRIORITY_LOW


def test_worker_env_vars_demotes_sidecar_slot_priority(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGY_BRIDGE_SLOT_PRIORITY", raising=False)
    job_p = tmp_path / "job.json"
    sc_env = autopilot._worker_env_vars({"caller_kind": "swarm_sidecar"}, job_p)
    assert sc_env.get("AGY_BRIDGE_SLOT_PRIORITY") == "1"
    fg_env = autopilot._worker_env_vars({"caller_kind": "coordinator"}, job_p)
    assert "AGY_BRIDGE_SLOT_PRIORITY" not in fg_env


@pytest.mark.skipif(web_relay.fcntl is None, reason="POSIX flock required")
def test_fair_slot_queue_high_priority_preempts_low_without_starvation(tmp_path: Path) -> None:
    broot = tmp_path / "bridge"
    order = []
    errors = []
    low_waiting = threading.Event()
    high_waiting = threading.Event()

    def _run(label: str, prio: int, ready_ev: threading.Event) -> None:
        try:
            ready_ev.set()
            with web_relay._browser_harness_slot_pool(
                bridge_root=broot, max_slots=1, wait_timeout=5.0, pace_seconds=0.0, use_circuit_breaker=False, priority=prio
            ):
                order.append(label)
                time.sleep(0.05)
        except Exception as exc:
            errors.append((label, exc))

    with web_relay._browser_harness_slot_pool(
        bridge_root=broot, max_slots=1, wait_timeout=2.0, pace_seconds=0.0, use_circuit_breaker=False, priority=0
    ):
        t_low = threading.Thread(target=_run, args=("low", web_relay.SLOT_PRIORITY_LOW, low_waiting))
        t_low.start()
        assert low_waiting.wait(2.0)
        qdir = broot / "00_STATE" / "browser_slots" / "queue"
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not list(qdir.glob("1_L_*.ticket")):
            time.sleep(0.01)
        assert list(qdir.glob("1_L_*.ticket")), "low waiter ticket should be queued"

        t_high = threading.Thread(target=_run, args=("high", web_relay.SLOT_PRIORITY_HIGH, high_waiting))
        t_high.start()
        assert high_waiting.wait(2.0)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not list(qdir.glob("0_L_*.ticket")):
            time.sleep(0.01)
        assert list(qdir.glob("0_L_*.ticket")), "high waiter ticket should be queued"

    t_low.join(timeout=5.0)
    t_high.join(timeout=5.0)
    assert not errors, f"unexpected worker errors: {errors}"
    assert order == ["high", "low"], f"HIGH must acquire before queued LOW, got {order}"
    assert not list((broot / "00_STATE" / "browser_slots" / "queue").glob("*.ticket"))


@pytest.mark.skipif(web_relay.fcntl is None, reason="POSIX flock required")
def test_fair_slot_queue_reaps_dead_pid_and_avoids_heavy_light_deadlock(tmp_path: Path) -> None:
    broot = tmp_path / "bridge"
    qdir = broot / "00_STATE" / "browser_slots" / "queue"
    qdir.mkdir(parents=True, exist_ok=True)
    stale = qdir / "0_L_00000000000000000001_99999999_00000001.ticket"
    stale.write_text("", encoding="utf-8")

    with web_relay._browser_harness_slot_pool(
        bridge_root=broot, max_slots=2, max_heavy_slots=1, wait_timeout=2.0, pace_seconds=0.0, use_circuit_breaker=False, is_heavy=True, priority=0
    ):
        assert not stale.exists(), "dead-PID ticket must be reaped automatically"
        heavy_done = threading.Event()
        light_acquired = threading.Event()
        errs = []

        def _heavy_waiter() -> None:
            try:
                with web_relay._browser_harness_slot_pool(
                    bridge_root=broot, max_slots=2, max_heavy_slots=1, wait_timeout=3.0, pace_seconds=0.0, use_circuit_breaker=False, is_heavy=True, priority=0
                ):
                    heavy_done.set()
            except Exception as exc:
                errs.append(("heavy", exc))

        t_h = threading.Thread(target=_heavy_waiter)
        t_h.start()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not list(qdir.glob("0_H_*.ticket")):
            time.sleep(0.01)
        assert list(qdir.glob("0_H_*.ticket"))

        with web_relay._browser_harness_slot_pool(
            bridge_root=broot, max_slots=2, max_heavy_slots=1, wait_timeout=2.0, pace_seconds=0.0, use_circuit_breaker=False, is_heavy=False, priority=1
        ):
            light_acquired.set()
        assert light_acquired.is_set()

    t_h.join(timeout=4.0)
    assert heavy_done.is_set()
    assert not errs


@pytest.mark.skipif(web_relay.fcntl is None, reason="POSIX flock required")
def test_fair_slot_queue_same_priority_fcfs_and_timeout_cleanup(tmp_path: Path) -> None:
    broot = tmp_path / "bridge"
    qdir = broot / "00_STATE" / "browser_slots" / "queue"
    order = []
    errs = []

    def _wait(label: str) -> None:
        try:
            with web_relay._browser_harness_slot_pool(
                bridge_root=broot, max_slots=1, wait_timeout=5.0, pace_seconds=0.0, use_circuit_breaker=False, priority=1
            ):
                order.append(label)
                time.sleep(0.03)
        except Exception as exc:
            errs.append((label, exc))

    with web_relay._browser_harness_slot_pool(
        bridge_root=broot, max_slots=1, wait_timeout=2.0, pace_seconds=0.0, use_circuit_breaker=False, priority=0
    ):
        with pytest.raises(web_relay.WebRelayError):
            with web_relay._browser_harness_slot_pool(
                bridge_root=broot, max_slots=1, wait_timeout=0.06, pace_seconds=0.0, use_circuit_breaker=False, priority=1
            ):
                pass
        assert not list(qdir.glob("*.ticket"))

        t1 = threading.Thread(target=_wait, args=("first",))
        t1.start()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and len(list(qdir.glob("1_L_*.ticket"))) < 1:
            time.sleep(0.01)
        t2 = threading.Thread(target=_wait, args=("second",))
        t2.start()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and len(list(qdir.glob("1_L_*.ticket"))) < 2:
            time.sleep(0.01)

    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    assert not errs
    assert order == ["first", "second"]
    assert not list(qdir.glob("*.ticket"))
