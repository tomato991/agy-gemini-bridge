#!/usr/bin/env python3
"""Behavior-only offline tests for Wave 5 CLI wiring, systemd unit, pyproject registration, and usage_report sidecar observability."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import types
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import analytics  # noqa: E402
import bridge  # noqa: E402
import fast_cli  # noqa: E402
import usage_report  # noqa: E402


def _setup_isolated_usage_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Path]:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    broot = tmp_path / "bridge_work"
    broot.mkdir(parents=True, exist_ok=True)
    tdir = tmp_path / "telemetry"
    tdir.mkdir(parents=True, exist_ok=True)
    cfg_dir = home / ".config" / "agy-gemini-bridge"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "guard.json").write_text(json.dumps({"gemini_account_indices": [0]}), encoding="utf-8")

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AGY_BRIDGE_ROOT", str(broot))
    monkeypatch.setenv("AGY_BRIDGE_TELEMETRY_DIR", str(tdir))
    monkeypatch.setenv("AGY_BRIDGE_NO_SYNC", "1")
    monkeypatch.setenv("AGY_BRIDGE_NO_LAUNCH", "1")

    for cache_dict in analytics._CACHES.values():
        cache_dict.clear()
    for mem_cache in (
        usage_report._MEM_TX_DISK_CACHE,
        usage_report._MEM_TX_DIR_CACHE,
        usage_report._MEM_TX_PARSED,
        usage_report._MEM_SETTLED_AGG_CACHE,
        usage_report._MEM_TL_CACHE,
        usage_report._MEM_PRICE_CACHE,
        usage_report._MEM_SNAP_CACHE,
    ):
        mem_cache.clear()
    return {"home": home, "bridge_root": broot, "telemetry": tdir}


def test_fast_cli_and_bridge_sidecar_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: List[List[str]] = []

    fake_sidecar = types.ModuleType("swarm_sidecar")

    def _fake_cli_main(argv: Any = None) -> int:
        args_list = list(argv or [])
        calls.append(args_list)
        if "--json" in args_list:
            print(json.dumps({"ok": True, "argv": args_list}))
        return 0

    fake_sidecar.cli_main = _fake_cli_main  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "swarm_sidecar", fake_sidecar)

    assert fast_cli.main(["sidecar", "status", "--json"]) == 0
    fast_out = json.loads(capsys.readouterr().out)
    assert fast_out == {"ok": True, "argv": ["status", "--json"]}

    assert fast_cli.main(["--bridge-root", str(tmp_path), "sidecar", "once", "--dry-run"]) == 0
    assert calls[-1] == ["once", "--dry-run", "--bridge-root", str(tmp_path)]

    assert bridge.main(["sidecar", "once", "--dry-run"]) == 0
    assert calls[-1] == ["once", "--dry-run"]

    assert bridge.main(["sidecar", "status", "--json"]) == 0
    bridge_out = json.loads(capsys.readouterr().out)
    assert bridge_out == {"ok": True, "argv": ["status", "--json"]}

    assert bridge.main(["sidecar", "start", "--foreground", "--interval", "5"]) == 0
    assert calls[-1] == ["start", "--foreground", "--interval", "5.0"]

    assert "sidecar" in bridge.build_parser().format_help()
    assert "sidecar" in fast_cli._HELP_TEXT

    bin_wrapper = (REPO_ROOT / "bin" / "agy-bridge").read_text(encoding="utf-8")
    assert "|sidecar)" in bin_wrapper or "|sidecar|" in bin_wrapper


def test_fast_cli_and_bridge_sidecar_missing_module_fails_cleanly(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setitem(sys.modules, "swarm_sidecar", None)  # type: ignore[arg-type]

    assert fast_cli.main(["sidecar", "status", "--json"]) == 1
    err_fast = json.loads(capsys.readouterr().err)
    assert err_fast["status"] == "ERROR"
    assert "swarm_sidecar" in err_fast["error"]

    assert bridge.main(["sidecar", "once", "--dry-run"]) == 1
    err_bridge = json.loads(capsys.readouterr().err)
    assert err_bridge["status"] == "ERROR"
    assert "swarm_sidecar" in err_bridge["error"]


def test_fast_cli_sidecar_preserves_zero_bridge_import(tmp_path: Path) -> None:
    stub_dir = tmp_path / "stub"
    stub_dir.mkdir()
    (stub_dir / "swarm_sidecar.py").write_text(
        "def cli_main(argv=None):\n    import sys\n    assert 'bridge' not in sys.modules\n    return 0\n",
        encoding="utf-8",
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = f"{stub_dir}{os.pathsep}{REPO_ROOT}"
    proc = subprocess.run(
        [sys.executable, "-S", "-B", str(REPO_ROOT / "fast_cli.py"), "sidecar", "status"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_usage_report_sidecar_observability_and_backward_compat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_isolated_usage_env(tmp_path, monkeypatch)
    now_ts = datetime.now(timezone.utc).timestamp()
    ts = datetime.fromtimestamp(now_ts - 120, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    d_local = datetime.fromtimestamp(now_ts).astimezone().strftime("%Y-%m-%d")

    rows = [
        {
            "task_id": "t_regular_web",
            "event_type": "collect",
            "status": "ok",
            "ts_utc": ts,
            "date_local": d_local,
            "pool": "web-gemini",
            "channel": "browser-harness",
            "web_model": "4 Neon",
            "thinking_level": "XHigh",
            "raw_input_tokens_est": 2000,
            "condensed_result_tokens_est": 200,
            "latency_s": 12.0,
            "synthetic": False,
        },
        {
            "task_id": "t_sc_audit",
            "event_type": "collect",
            "status": "ok",
            "ts_utc": ts,
            "date_local": d_local,
            "pool": "web-gemini",
            "channel": "browser-harness",
            "web_model": "4 Hydrogen",
            "thinking_level": "High",
            "caller_kind": "swarm_sidecar",
            "source": "swarm_sidecar_audit",
            "raw_input_tokens_est": 3000,
            "condensed_result_tokens_est": 300,
            "latency_s": 8.0,
            "synthetic": False,
        },
        {
            "task_id": "t_sc_log",
            "event_type": "collect",
            "status": "ok",
            "ts_utc": ts,
            "date_local": d_local,
            "pool": "local-llm",
            "channel": "local-llm",
            "web_model": "Qwen3.5-4B",
            "caller_kind": "swarm_sidecar",
            "source": "swarm_sidecar_log",
            "raw_input_tokens_est": 1200,
            "condensed_result_tokens_est": 150,
            "local_llm_tokens_est": 1350,
            "latency_s": 2.0,
            "synthetic": False,
        },
        {
            "task_id": "t_sc_digest",
            "event_type": "collect",
            "status": "ok",
            "ts_utc": ts,
            "date_local": d_local,
            "pool": "web-gemini",
            "channel": "browser-harness",
            "web_model": "4 Hydrogen",
            "thinking_level": "High",
            "caller_kind": "swarm_sidecar",
            "source": "swarm_sidecar_digest",
            "raw_input_tokens_est": 2500,
            "condensed_result_tokens_est": 250,
            "latency_s": 6.0,
            "synthetic": False,
        },
        {
            "task_id": "t_sc_synth",
            "event_type": "collect",
            "status": "ok",
            "ts_utc": ts,
            "date_local": d_local,
            "caller_kind": "swarm_sidecar",
            "source": "swarm_sidecar_audit",
            "raw_input_tokens_est": 500,
            "condensed_result_tokens_est": 50,
            "synthetic": True,
        },
    ]
    (env["telemetry"] / "offload_events.jsonl").write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8"
    )

    fake_sidecar = types.ModuleType("swarm_sidecar")
    fake_sidecar.get_sidecar_status = lambda _br=None: {  # type: ignore[attr-defined]
        "running": True,
        "pid": 43210,
        "enabled": True,
        "state_path": str(env["bridge_root"] / "00_STATE" / "swarm_sidecar" / "state.json"),
        "last_tick_at": ts,
        "governor": {
            "web_allowed": False,
            "web_reason": "free_slots<2",
            "local_allowed": True,
            "local_reason": "ok",
        },
        "counts": {"p1_audit": 1, "p1_log": 1, "p2_digest": 1, "skipped": 2},
        "recent_audits_count": 1,
        "recent_logs_count": 1,
    }
    monkeypatch.setitem(sys.modules, "swarm_sidecar", fake_sidecar)

    rep = usage_report.build_usage_report(
        env["bridge_root"], hours=1, usage_json_path=tmp_path / "missing.json"
    )

    expected_legacy_keys = {
        "status",
        "command",
        "telemetry_dir",
        "window",
        "invocations",
        "bridge_tokens",
        "pools_and_compression",
        "agy_savings",
        "official_agy_snapshot",
        "latency",
        "auto_triggers",
        "utilization",
        "by_scenario",
        "by_channel",
        "by_model",
        "by_task_type",
        "by_caller_kind",
        "by_day",
    }
    assert expected_legacy_keys.issubset(rep.keys())
    assert rep["invocations"]["completed_tasks"] == 4
    assert rep["by_caller_kind"]["swarm_sidecar"]["tasks"] == 3

    sc = rep["sidecar"]
    assert sc["running"] is True
    assert sc["state"] == "running"
    assert sc["pid"] == 43210
    assert sc["enabled"] is True
    assert sc["audit_events"] == 1
    assert sc["log_events"] == 1
    assert sc["digest_events"] == 1
    assert sc["caller_kind_tasks"] == 3
    assert sc["events_total"] == 3
    assert sc["paused_reason"] == "web:free_slots<2"
    assert sc["by_source"] == {
        "swarm_sidecar_audit": 1,
        "swarm_sidecar_log": 1,
        "swarm_sidecar_digest": 1,
    }

    rendered = usage_report.render_usage_terminal(rep)
    assert "3d. Utilization & Swarm Adoption" in rendered
    assert "Swarm Sidecar   : state=running | audit=1 log=1 digest=1 (paused_reason=web:free_slots<2)" in rendered


def test_usage_report_sidecar_fail_open_when_absent_or_raising(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_isolated_usage_env(tmp_path, monkeypatch)

    monkeypatch.setitem(sys.modules, "swarm_sidecar", None)  # type: ignore[arg-type]
    rep_missing = usage_report.build_usage_report(
        env["bridge_root"], days=1, usage_json_path=tmp_path / "missing.json"
    )
    assert rep_missing["status"] == "OK"
    assert rep_missing["sidecar"]["running"] is False
    assert rep_missing["sidecar"]["state"] == "stopped"
    assert rep_missing["sidecar"]["paused_reason"] == "none"

    broken = types.ModuleType("swarm_sidecar")

    def _boom(_br: Any = None) -> Dict[str, Any]:
        raise RuntimeError("corrupt sidecar state")

    broken.get_sidecar_status = _boom  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "swarm_sidecar", broken)
    rep_err = usage_report.build_usage_report(
        env["bridge_root"], days=1, usage_json_path=tmp_path / "missing.json"
    )
    assert rep_err["status"] == "OK"
    assert rep_err["sidecar"]["running"] is False
    assert "Swarm Sidecar   : state=stopped | audit=0 log=0 digest=0 (paused_reason=none)" in usage_report.render_usage_terminal(rep_err)


def test_systemd_unit_and_pyproject_registration() -> None:
    unit_path = REPO_ROOT / "deploy" / "agy-bridge-sidecar.service"
    assert unit_path.is_file()
    unit_text = unit_path.read_text(encoding="utf-8")
    assert unit_text.isascii()
    assert re.search(r"/ho" + r"me/|/Use" + r"rs/|/tm" + r"p/wt-|192\.1" + r"68\.", unit_text) is None
    for expected in (
        "[Unit]",
        "After=network.target",
        "[Service]",
        "Type=simple",
        "Environment=AGY_BRIDGE_NO_LAUNCH=1",
        "Environment=PYTHONUNBUFFERED=1",
        "ExecStart=%h/.local/bin/agy-bridge sidecar start --foreground --interval 5",
        "Restart=on-failure",
        "RestartSec=10",
        "[Install]",
        "WantedBy=default.target",
    ):
        assert expected in unit_text

    pyproject_text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'version = "3.2.0"' in pyproject_text
    assert '"swarm_sidecar"' in pyproject_text
