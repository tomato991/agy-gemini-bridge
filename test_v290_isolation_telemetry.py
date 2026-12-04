#!/usr/bin/env python3
"""Deterministic pytest suite for v2.9.0 per-task snapshot isolation and slot telemetry."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import threading
from pathlib import Path
from unittest import mock

import pytest

import analytics
import bridge


def _run_bridge_cli(argv: list[str]) -> dict:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = bridge.main(argv)
    assert rc == 0
    return json.loads(buf.getvalue())


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.email", "ci@example.invalid"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.name", "CI"], cwd=str(repo_dir), check=True)
    (repo_dir / "alpha.py").write_text("ALPHA_UNIQUE_TOKEN_111 = 'alpha'\n", encoding="utf-8")
    (repo_dir / "beta.py").write_text("BETA_UNIQUE_TOKEN_222 = 'beta'\n", encoding="utf-8")
    subprocess.run(["git", "add", "alpha.py", "beta.py"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo_dir), check=True)
    (repo_dir / "alpha.py").write_text("ALPHA_UNIQUE_TOKEN_111 = 'alpha_dirty'\n", encoding="utf-8")
    (repo_dir / "beta.py").write_text("BETA_UNIQUE_TOKEN_222 = 'beta_dirty'\n", encoding="utf-8")


class TestPerTaskSnapshotIsolation:
    def test_concurrent_fast_run_isolates_same_repo_different_files_and_cleans_up(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path / "bridge_work"
        repo = tmp_path / "sample_repo"
        telem_dir = tmp_path / "telemetry"
        _init_git_repo(repo)
        _run_bridge_cli(["init", "--bridge-root", str(root), "--no-sync"])

        # Seed a shared repo snapshot to prove fast_run neither reads nor overwrites it
        shared_snap = root / "04_SNAPSHOTS" / "sample_repo" / "SNAPSHOT.md"
        shared_snap.parent.mkdir(parents=True, exist_ok=True)
        shared_snap.write_text("STALE_SHARED_SNAPSHOT_999\n", encoding="utf-8")

        barrier = threading.Barrier(2, timeout=5.0)
        captured: dict[str, dict] = {}
        capture_lock = threading.Lock()
        errors: list[BaseException] = []

        def fake_harness(**kwargs):
            barrier.wait()
            snap_path = kwargs.get("snapshot_path")
            assert snap_path is not None
            snap_file = Path(snap_path)
            content = snap_file.read_text(encoding="utf-8")
            tid = kwargs["task_id"]
            is_alpha = "ALPHA_UNIQUE_TOKEN_111" in content
            slot_id = 0 if is_alpha else 1
            queue_wait_ms = 12 if is_alpha else 34
            with capture_lock:
                captured[tid] = {
                    "snapshot_path": snap_file,
                    "content": content,
                    "slot_id": slot_id,
                    "queue_wait_ms": queue_wait_ms,
                }
            return {
                "result_md": f"# Result: {tid}\n\nIsolated ok.\n",
                "selected_model": "4 Neon",
                "fallback_used": False,
                "latency_s": 0.15,
                "slot_id": slot_id,
                "queue_wait_ms": queue_wait_ms,
            }

        def worker(file_name: str, title: str, out_holder: dict) -> None:
            try:
                out_holder["res"] = bridge._execute_fast_run_spec(
                    root=root,
                    remote="gdrive:TEST",
                    sync=False,
                    async_sync=False,
                    task_type="blind-audit",
                    title=title,
                    instructions=f"Audit {file_name}.",
                    project=str(repo),
                    files=[file_name],
                    diff=True,
                    mode="browser-harness",
                    transport="bundle",
                    synthetic=True,
                )
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        res_a: dict = {}
        res_b: dict = {}
        with mock.patch.dict(
            "os.environ", {"AGY_BRIDGE_TELEMETRY_DIR": str(telem_dir)}
        ), mock.patch.object(
            bridge.web_relay, "relay_via_browser_harness", side_effect=fake_harness
        ):
            t_a = threading.Thread(target=worker, args=("alpha.py", "Audit Alpha", res_a))
            t_b = threading.Thread(target=worker, args=("beta.py", "Audit Beta", res_b))
            t_a.start()
            t_b.start()
            t_a.join(timeout=10.0)
            t_b.join(timeout=10.0)

        assert errors == []
        tid_a = res_a["res"]["task_id"]
        tid_b = res_b["res"]["task_id"]
        assert tid_a != tid_b

        cap_a = captured[tid_a]
        cap_b = captured[tid_b]

        assert f"04_SNAPSHOTS/_tasks/{tid_a}/" in cap_a["snapshot_path"].as_posix()
        assert f"04_SNAPSHOTS/_tasks/{tid_b}/" in cap_b["snapshot_path"].as_posix()

        assert "ALPHA_UNIQUE_TOKEN_111" in cap_a["content"]
        assert "BETA_UNIQUE_TOKEN_222" not in cap_a["content"]
        assert "STALE_SHARED_SNAPSHOT_999" not in cap_a["content"]

        assert "BETA_UNIQUE_TOKEN_222" in cap_b["content"]
        assert "ALPHA_UNIQUE_TOKEN_111" not in cap_b["content"]
        assert "STALE_SHARED_SNAPSHOT_999" not in cap_b["content"]

        # Shared 04_SNAPSHOTS/<repo>/SNAPSHOT.md must remain completely untouched
        assert shared_snap.read_text(encoding="utf-8") == "STALE_SHARED_SNAPSHOT_999\n"

        # Per-task snapshot directories must be cleaned up in finally
        assert not (root / "04_SNAPSHOTS" / "_tasks" / tid_a).exists()
        assert not (root / "04_SNAPSHOTS" / "_tasks" / tid_b).exists()

        # Slot telemetry forwarded into returned dicts and offload_events.jsonl
        assert res_a["res"]["slot_id"] == 0
        assert res_a["res"]["queue_wait_ms"] == 12
        assert res_b["res"]["slot_id"] == 1
        assert res_b["res"]["queue_wait_ms"] == 34

        events = [
            json.loads(line)
            for line in (telem_dir / "offload_events.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        by_tid = {ev["task_id"]: ev for ev in events if ev.get("event_type") == "collect"}
        assert by_tid[tid_a]["slot_id"] == 0
        assert by_tid[tid_a]["queue_wait_ms"] == 12
        assert by_tid[tid_b]["slot_id"] == 1
        assert by_tid[tid_b]["queue_wait_ms"] == 34

    def test_fast_run_cleans_task_snapshot_on_timeout_error(self, tmp_path: Path) -> None:
        root = tmp_path / "bridge_work"
        repo = tmp_path / "sample_repo"
        _init_git_repo(repo)
        _run_bridge_cli(["init", "--bridge-root", str(root), "--no-sync"])

        timeout_err = bridge.web_relay.WebRelayTimeoutError(
            "Timed out",
            partial_md="partial",
            partial_chars=7,
            chat_url="",
            timeout_s=30,
            task_id="timeout_task",
        )
        with mock.patch.object(
            bridge.web_relay, "relay_via_browser_harness", side_effect=timeout_err
        ):
            with pytest.raises(bridge.BridgeTimeoutError):
                bridge._execute_fast_run_spec(
                    root=root,
                    remote="gdrive:TEST",
                    sync=False,
                    async_sync=False,
                    task_type="research",
                    title="Timeout cleanup",
                    instructions="Check cleanup on failure.",
                    project=str(repo),
                    files=["alpha.py"],
                    mode="browser-harness",
                    transport="bundle",
                    synthetic=True,
                )

        tasks_dir = root / "04_SNAPSHOTS" / "_tasks"
        assert not tasks_dir.exists() or list(tasks_dir.iterdir()) == []

    def test_fast_run_skips_shared_gem_slots_in_local_direct_mode(self, tmp_path: Path) -> None:
        root = tmp_path / "bridge_work"
        repo = tmp_path / "sample_repo"
        _init_git_repo(repo)
        _run_bridge_cli(["init", "--bridge-root", str(root), "--no-sync"])

        active_slot_path = root / "06_GEM_SLOTS" / "02_ACTIVE_TASK.txt"
        idle_before = active_slot_path.read_text(encoding="utf-8")

        def fake_harness(**kwargs):
            return {
                "result_md": f"# Result: {kwargs['task_id']}\n\nOk.\n",
                "selected_model": "4 Neon",
                "fallback_used": False,
                "latency_s": 0.1,
            }

        with mock.patch.object(
            bridge.web_relay, "relay_via_browser_harness", side_effect=fake_harness
        ):
            for tr in ("inline", "bundle"):
                bridge._execute_fast_run_spec(
                    root=root,
                    remote="gdrive:TEST",
                    sync=False,
                    async_sync=False,
                    task_type="research",
                    title=f"Local {tr}",
                    instructions="Skip global gem slots.",
                    project=str(repo),
                    files=["alpha.py"],
                    mode="browser-harness",
                    transport=tr,
                    gem_slots=True,
                    synthetic=True,
                )
                assert active_slot_path.read_text(encoding="utf-8") == idle_before

            # When sync=True, explicit gem_slots=True still updates 06_GEM_SLOTS
            with mock.patch.object(bridge, "_rclone_mkdir"), mock.patch.object(
                bridge, "_rclone_copy_dir"
            ), mock.patch.object(bridge, "_rclone_copyto"):
                res_sync = bridge._execute_fast_run_spec(
                    root=root,
                    remote="gdrive:TEST",
                    sync=True,
                    async_sync=False,
                    task_type="research",
                    title="Synced slots",
                    instructions="Write slots when synced.",
                    project=str(repo),
                    files=["alpha.py"],
                    mode="browser-harness",
                    transport="compat",
                    gem_slots=True,
                    synthetic=True,
                )
            assert res_sync["task_id"] in active_slot_path.read_text(encoding="utf-8")

    def test_cmd_relay_forwards_and_omits_slot_telemetry(self, tmp_path: Path) -> None:
        root = tmp_path / "bridge_work"
        telem_dir = tmp_path / "telemetry"
        _run_bridge_cli(["init", "--bridge-root", str(root), "--no-sync"])

        with mock.patch.dict("os.environ", {"AGY_BRIDGE_TELEMETRY_DIR": str(telem_dir)}):
            pack_with_slots = _run_bridge_cli([
                "pack", "--bridge-root", str(root), "--no-sync", "--synthetic",
                "--type", "research", "--title", "Relay slot test",
                "--instructions", "Relay with slots.",
            ])
            tid_slots = pack_with_slots["taskId"]

            def fake_harness_slots(**kwargs):
                return {
                    "result_md": f"# Result: {kwargs['task_id']}\n\nSlot 2 ok.\n",
                    "selected_model": "4 Neon",
                    "fallback_used": False,
                    "latency_s": 0.4,
                    "slot_id": 2,
                    "queue_wait_ms": 45,
                }

            with mock.patch.object(
                bridge.web_relay, "relay_via_browser_harness", side_effect=fake_harness_slots
            ):
                relay_res = _run_bridge_cli([
                    "relay", "--bridge-root", str(root), "--no-sync",
                    "--task-id", tid_slots, "--mode", "browser-harness",
                ])
            assert relay_res["slot_id"] == 2
            assert relay_res["queue_wait_ms"] == 45

            pack_no_slots = _run_bridge_cli([
                "pack", "--bridge-root", str(root), "--no-sync", "--force", "--synthetic",
                "--type", "research", "--title", "Relay no slot test",
                "--instructions", "Relay without slots.",
            ])
            tid_plain = pack_no_slots["taskId"]

            def fake_harness_plain(**kwargs):
                return {
                    "result_md": f"# Result: {kwargs['task_id']}\n\nPlain ok.\n",
                    "selected_model": "4 Neon",
                    "fallback_used": False,
                    "latency_s": 0.2,
                }

            with mock.patch.object(
                bridge.web_relay, "relay_via_browser_harness", side_effect=fake_harness_plain
            ):
                relay_plain = _run_bridge_cli([
                    "relay", "--bridge-root", str(root), "--no-sync",
                    "--task-id", tid_plain, "--mode", "browser-harness",
                ])
            assert "slot_id" not in relay_plain
            assert "queue_wait_ms" not in relay_plain

        events = [
            json.loads(line)
            for line in (telem_dir / "offload_events.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        relay_events = {ev["task_id"]: ev for ev in events if ev.get("event_type") == "relay"}
        assert relay_events[tid_slots]["slot_id"] == 2
        assert relay_events[tid_slots]["queue_wait_ms"] == 45
        assert "slot_id" not in relay_events[tid_plain]
        assert "queue_wait_ms" not in relay_events[tid_plain]


class TestSlotTelemetryAnalytics:
    def test_record_offload_and_bridge_run_events_optional_slot_fields(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bridge_root = tmp_path / "bridge_work"
        telem_dir = tmp_path / "telemetry"
        monkeypatch.setenv("AGY_BRIDGE_TELEMETRY_DIR", str(telem_dir))

        ev_with = analytics.record_offload_event(
            bridge_root,
            event_type="collect",
            task_id="slot_task_1",
            channel="browser-harness",
            raw_input_tokens_est=1000,
            condensed_result_tokens_est=100,
            slot_id=0,
            queue_wait_ms=0,
            synthetic=True,
        )
        ev_without = analytics.record_offload_event(
            bridge_root,
            event_type="collect",
            task_id="slot_task_2",
            channel="browser-harness",
            raw_input_tokens_est=1000,
            condensed_result_tokens_est=100,
            slot_id=None,
            queue_wait_ms=None,
            synthetic=True,
        )
        assert ev_with["slot_id"] == 0
        assert ev_with["queue_wait_ms"] == 0
        assert "slot_id" not in ev_without
        assert "queue_wait_ms" not in ev_without

        funnel_with = analytics.record_bridge_run_event(
            bridge_root,
            status="ok",
            role="4 Neon",
            task_id="slot_task_1",
            slot_id=3,
            queue_wait_ms=128,
            synthetic=True,
        )
        funnel_without = analytics.record_bridge_run_event(
            bridge_root,
            status="ok",
            role="4 Neon",
            task_id="slot_task_2",
            synthetic=True,
        )
        assert funnel_with["slot_id"] == 3
        assert funnel_with["queue_wait_ms"] == 128
        assert "slot_id" not in funnel_without
        assert "queue_wait_ms" not in funnel_without

        offload_lines = [
            json.loads(line)
            for line in (telem_dir / "offload_events.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert offload_lines[0]["slot_id"] == 0
        assert offload_lines[0]["queue_wait_ms"] == 0
        assert "slot_id" not in offload_lines[1]
        assert "queue_wait_ms" not in offload_lines[1]

        funnel_lines = [
            json.loads(line)
            for line in (telem_dir / "guard_funnel.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert funnel_lines[0]["slot_id"] == 3
        assert funnel_lines[0]["queue_wait_ms"] == 128
        assert "slot_id" not in funnel_lines[1]
        assert "queue_wait_ms" not in funnel_lines[1]
