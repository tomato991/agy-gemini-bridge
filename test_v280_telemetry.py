#!/usr/bin/env python3
"""Deterministic pytest suite for v2.8.0 telemetry isolation, tombstones, and correlation."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
from unittest import mock

import pytest

import analytics
import bridge
import usage_report


def _run_bridge_cli(argv: list[str]) -> dict:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = bridge.main(argv)
    assert rc == 0
    return json.loads(buf.getvalue())


class TestPytestTelemetryIsolation:
    def test_conftest_redirects_default_telemetry_dir_to_tmp_path(self, tmp_path: Path) -> None:
        default_root = analytics.DEFAULT_BRIDGE_ROOT.expanduser().resolve()
        resolved = analytics.resolve_telemetry_dir(default_root)
        assert resolved == (tmp_path / "_pytest_telemetry").resolve()

    def test_fail_closed_guard_blocks_prod_offload_and_funnel_writes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        prod_root = (Path.home() / ".local" / "share" / "agy-gemini-bridge" / "bridge_work").resolve()
        prod_telem = (Path.home() / ".local" / "share" / "agy-gemini-bridge" / "telemetry").resolve()
        monkeypatch.delenv("AGY_BRIDGE_TELEMETRY_DIR", raising=False)
        monkeypatch.delenv("AGY_BRIDGE_DEFAULT_TELEMETRY_DIR", raising=False)
        monkeypatch.setenv("PYTEST_CURRENT_TEST", "test_v280_telemetry.py::fail_closed")

        assert analytics.resolve_telemetry_dir(prod_root) == prod_telem

        with pytest.raises(RuntimeError, match="Refusing to write production telemetry during pytest"):
            analytics.record_event(
                prod_root,
                event_type="pack",
                task_id="blocked_task_1",
            )

        with pytest.raises(RuntimeError, match="Refusing to write production telemetry during pytest"):
            analytics.record_bridge_run_event(
                prod_root,
                status="start",
                role="4 Neon",
            )

        # Succeeds when redirected to tmp_path
        tmp_root = tmp_path / "bridge_work"
        ev = analytics.record_event(
            tmp_root,
            event_type="pack",
            task_id="safe_task_1",
            synthetic=True,
        )
        assert ev["task_id"] == "safe_task_1"
        assert (tmp_path / "telemetry" / "offload_events.jsonl").is_file()

        funnel_ev = analytics.record_bridge_run_event(
            tmp_root,
            status="start",
            role="4 Neon",
            synthetic=True,
        )
        assert funnel_ev["role"] == "4 Neon"
        assert (tmp_path / "telemetry" / "guard_funnel.jsonl").is_file()


class TestSidecarTombstoneFilter:
    def test_builtin_and_custom_tombstones_mark_synthetic_in_memory_without_mutating_disk(
        self, tmp_path: Path
    ) -> None:
        telem_dir = tmp_path / "telemetry"
        telem_dir.mkdir(parents=True)
        events_path = telem_dir / "offload_events.jsonl"

        rows = [
            {
                "schema_version": "1.0.0",
                "ts_utc": "2026-12-04T10:00:00Z",
                "date_local": "2026-12-04",
                "event_type": "handoff",
                "task_id": "handoff_conv-test-1234",
                "channel": "brain-handoff",
                "raw_input_bytes": 500,
                "raw_input_tokens_est": 140,
                "condensed_result_bytes": 500,
                "condensed_result_tokens_est": 140,
                "status": "ok",
                "synthetic": False,
            },
            {
                "schema_version": "1.0.0",
                "ts_utc": "2026-12-04T10:01:00Z",
                "date_local": "2026-12-04",
                "event_type": "collect",
                "task_id": "custom_leaked_smoke_99",
                "channel": "browser-harness",
                "web_model": "4 Neon",
                "raw_input_bytes": 10000,
                "raw_input_tokens_est": 3000,
                "condensed_result_bytes": 1000,
                "condensed_result_tokens_est": 300,
                "status": "ok",
                "synthetic": False,
            },
            {
                "schema_version": "1.0.0",
                "ts_utc": "2026-12-04T10:02:00Z",
                "date_local": "2026-12-04",
                "event_type": "collect",
                "task_id": "real_prod_task_01",
                "channel": "browser-harness",
                "web_model": "4 Hydrogen",
                "raw_input_bytes": 8000,
                "raw_input_tokens_est": 2200,
                "condensed_result_bytes": 800,
                "condensed_result_tokens_est": 200,
                "status": "ok",
                "synthetic": False,
            },
        ]
        raw_content = "\n".join(json.dumps(r) for r in rows) + "\n"
        events_path.write_text(raw_content, encoding="utf-8")
        (telem_dir / "tombstones.json").write_text(
            json.dumps({"synthetic_task_ids": ["custom_leaked_smoke_99"]}),
            encoding="utf-8",
        )
        before_bytes = events_path.read_bytes()
        before_sha = hashlib.sha256(before_bytes).hexdigest()

        read_back = analytics._read_events(events_path)
        by_id = {e["task_id"]: e for e in read_back}

        assert by_id["handoff_conv-test-1234"]["synthetic"] is True
        assert by_id["handoff_conv-test-1234"]["synthetic_tombstoned"] is True
        assert by_id["custom_leaked_smoke_99"]["synthetic"] is True
        assert by_id["custom_leaked_smoke_99"]["synthetic_tombstoned"] is True
        assert by_id["real_prod_task_01"]["synthetic"] is False
        assert "synthetic_tombstoned" not in by_id["real_prod_task_01"]

        # Default reports exclude tombstoned rows
        summary_default = analytics.compute_usage_report(telem_dir, days=14, include_synthetic=False)
        assert summary_default["offload_summary"]["unique_completed_tasks"] == 1
        assert summary_default["offload_summary"]["excluded_synthetic_events"] == 2

        usage_default = usage_report.build_usage_report(tmp_path / "bridge_work", days=14, include_synthetic=False)
        assert usage_default["invocations"]["completed_tasks"] == 1
        assert usage_default["window"]["synthetic_events_excluded"] == 2

        # include_synthetic=True surfaces them
        summary_inc = analytics.compute_usage_report(telem_dir, days=14, include_synthetic=True)
        assert summary_inc["offload_summary"]["unique_completed_tasks"] == 2

        # File on disk must remain byte-for-byte untouched
        after_bytes = events_path.read_bytes()
        assert after_bytes == before_bytes
        assert hashlib.sha256(after_bytes).hexdigest() == before_sha


class TestWebModelCanonicalizationAndCorrelation:
    @pytest.mark.parametrize(
        ("raw_val", "expected_canon", "expected_raw"),
        [
            ("Neon\n\u9ad8", "4 Neon", "Neon\n\u9ad8"),
            ("Neon", "4 Neon", "Neon"),
            ("4 Neon", "4 Neon", None),
            ("Hydrogen\n\u9ad8", "4 Hydrogen", "Hydrogen\n\u9ad8"),
            ("Hydrogen", "4 Hydrogen", "Hydrogen"),
            ("4 Hydrogen", "4 Hydrogen", None),
            ("Carbon\n\u4f4e", "4 Carbon", "Carbon\n\u4f4e"),
            ("Carbon", "4 Carbon", "Carbon"),
            ("4 Carbon", "4 Carbon", None),
            ("\u81ea\u52a8", "auto", "\u81ea\u52a8"),
            ("Auto", "auto", "Auto"),
            ("auto", "auto", None),
            ("", "", None),
            (None, "", None),
            ("Qwen3.5-4B", "Qwen3.5-4B", None),
        ],
    )
    def test_canonicalize_web_model_variants(
        self, raw_val: object, expected_canon: str, expected_raw: object
    ) -> None:
        canon, raw_if_diff = analytics.canonicalize_web_model(raw_val)
        assert canon == expected_canon
        assert raw_if_diff == expected_raw

    def test_normalize_role_label_auto_is_safe(self) -> None:
        assert analytics.normalize_role_label("auto") == "auto"
        assert analytics.normalize_role_label("Auto") == "auto"
        assert analytics.normalize_role_label("\u81ea\u52a8") == "auto"

    def test_record_event_canonicalizes_and_writes_correlation_kwargs_and_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bridge_root = tmp_path / "bridge_work"
        for env_key in (
            "AGY_BRIDGE_TRIGGER_ID",
            "AGY_BRIDGE_DECISION_ID",
            "AGY_BRIDGE_SESSION_HASH",
            "AGY_BRIDGE_OFFLOAD_ID",
            "AGY_BRIDGE_ATTEMPT_ID",
        ):
            monkeypatch.delenv(env_key, raising=False)

        # 1) Unset correlation fields are omitted; canonical model omits web_model_raw
        ev_plain = analytics.record_event(
            bridge_root,
            event_type="collect",
            task_id="t_plain",
            web_model="4 Hydrogen",
            raw_input_tokens_est=1000,
            condensed_result_tokens_est=200,
        )
        assert ev_plain["web_model"] == "4 Hydrogen"
        assert "web_model_raw" not in ev_plain
        for field in ("trigger_id", "decision_id", "session_hash", "offload_id", "attempt_id"):
            assert field not in ev_plain

        # 2) Non-canonical model stores web_model + web_model_raw; kwargs emit correlation IDs
        ev_kwargs = analytics.record_event(
            bridge_root,
            event_type="collect",
            task_id="t_kwargs",
            web_model="Neon\n\u9ad8",
            raw_input_tokens_est=1000,
            condensed_result_tokens_est=200,
            trigger_id="trig_kw_1",
            decision_id="dec_kw_1",
            session_hash="sess_kw_1",
            offload_id="off_kw_1",
            attempt_id="att_kw_1",
        )
        assert ev_kwargs["web_model"] == "4 Neon"
        assert ev_kwargs["web_model_raw"] == "Neon\n\u9ad8"
        assert ev_kwargs["trigger_id"] == "trig_kw_1"
        assert ev_kwargs["decision_id"] == "dec_kw_1"
        assert ev_kwargs["session_hash"] == "sess_kw_1"
        assert ev_kwargs["offload_id"] == "off_kw_1"
        assert ev_kwargs["attempt_id"] == "att_kw_1"

        # 3) Env fallback works when kwargs are None
        monkeypatch.setenv("AGY_BRIDGE_TRIGGER_ID", "trig_env_2")
        monkeypatch.setenv("AGY_BRIDGE_DECISION_ID", "dec_env_2")
        monkeypatch.setenv("AGY_BRIDGE_SESSION_HASH", "sess_env_2")
        monkeypatch.setenv("AGY_BRIDGE_OFFLOAD_ID", "off_env_2")
        monkeypatch.setenv("AGY_BRIDGE_ATTEMPT_ID", "att_env_2")
        ev_env = analytics.record_event(
            bridge_root,
            event_type="collect",
            task_id="t_env",
            web_model="\u81ea\u52a8",
            raw_input_tokens_est=1000,
            condensed_result_tokens_est=200,
        )
        assert ev_env["web_model"] == "auto"
        assert ev_env["web_model_raw"] == "\u81ea\u52a8"
        assert ev_env["trigger_id"] == "trig_env_2"
        assert ev_env["decision_id"] == "dec_env_2"
        assert ev_env["session_hash"] == "sess_env_2"
        assert ev_env["offload_id"] == "off_env_2"
        assert ev_env["attempt_id"] == "att_env_2"

    def test_bridge_cli_forwards_correlation_flags_for_pack_collect_run_ask(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bridge_root = tmp_path / "bridge_work"
        _run_bridge_cli(["init", "--bridge-root", str(bridge_root), "--no-sync"])

        # pack + collect
        pack_res = _run_bridge_cli([
            "pack",
            "--bridge-root", str(bridge_root),
            "--no-sync",
            "--synthetic",
            "--type", "research",
            "--title", "Correlation pack test",
            "--model", "Neon",
            "--instructions", "Verify correlation propagation.",
            "--trigger-id", "trig_pack",
            "--decision-id", "dec_pack",
            "--session-hash", "sess_pack",
            "--offload-id", "off_pack",
            "--attempt-id", "att_pack",
        ])
        task_id = pack_res["taskId"]
        result_file = tmp_path / "res.md"
        result_file.write_text(f"# Result: {task_id}\n\nDone.\n", encoding="utf-8")
        _run_bridge_cli([
            "submit", "--bridge-root", str(bridge_root), "--no-sync", "--synthetic",
            "--task-id", task_id, "--file", str(result_file),
        ])
        _run_bridge_cli([
            "collect", "--bridge-root", str(bridge_root), "--no-sync", "--synthetic",
            "--task-id", task_id,
            "--trigger-id", "trig_col",
            "--decision-id", "dec_col",
            "--session-hash", "sess_col",
            "--offload-id", "off_col",
            "--attempt-id", "att_col",
        ])

        # run and ask (mocked browser-harness relay for deterministic execution)
        fake_meta = {"selected_model": "Hydrogen\n\u9ad8", "latency_s": 0.25, "warm_pool": False}
        with mock.patch.object(
            bridge, "_relay_via_browser_harness", return_value=("# Result\n\nFast output.\n", fake_meta)
        ):
            _run_bridge_cli([
                "run",
                "--bridge-root", str(bridge_root),
                "--no-sync",
                "--synthetic",
                "--mode", "browser-harness",
                "--instructions", "Run correlation test",
                "--trigger-id", "trig_run",
                "--decision-id", "dec_run",
                "--session-hash", "sess_run",
                "--offload-id", "off_run",
                "--attempt-id", "att_run",
            ])
            _run_bridge_cli([
                "ask",
                "--bridge-root", str(bridge_root),
                "--no-sync",
                "--synthetic",
                "--mode", "browser-harness",
                "--instructions", "Ask correlation test",
                "--trigger-id", "trig_ask",
                "--decision-id", "dec_ask",
                "--session-hash", "sess_ask",
                "--offload-id", "off_ask",
                "--attempt-id", "att_ask",
            ])

        events_path = tmp_path / "telemetry" / "offload_events.jsonl"
        events = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        by_trigger = {e.get("trigger_id"): e for e in events if e.get("trigger_id")}

        assert by_trigger["trig_pack"]["web_model"] == "4 Neon"
        assert by_trigger["trig_pack"]["web_model_raw"] == "Neon"
        assert by_trigger["trig_pack"]["offload_id"] == "off_pack"

        assert by_trigger["trig_col"]["decision_id"] == "dec_col"
        assert by_trigger["trig_col"]["attempt_id"] == "att_col"

        assert by_trigger["trig_run"]["web_model"] == "4 Hydrogen"
        assert by_trigger["trig_run"]["web_model_raw"] == "Hydrogen\n\u9ad8"
        assert by_trigger["trig_run"]["session_hash"] == "sess_run"

        assert by_trigger["trig_ask"]["offload_id"] == "off_ask"
        assert by_trigger["trig_ask"]["attempt_id"] == "att_ask"
