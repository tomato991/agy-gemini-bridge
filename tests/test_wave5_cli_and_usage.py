#!/usr/bin/env python3
"""Behavior-only offline tests for Wave 5 CLI wiring, systemd unit, pyproject registration, and usage_report sidecar observability."""
from __future__ import annotations

import http.server
import json
import os
import re
import socketserver
import subprocess
import sys
import threading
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
    assert '"log_compactor"' in pyproject_text


class _MockLocalLlmHandler(http.server.BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        _ = self.rfile.read(length) if length > 0 else b""
        body = json.dumps({
            "choices": [{"message": {"content": "Compact summary: all checks passed."}}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 24},
        }).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        return None


def test_analytics_record_event_persists_source_and_usage_report_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_isolated_usage_env(tmp_path, monkeypatch)
    monkeypatch.delenv("AGY_BRIDGE_SOURCE", raising=False)

    ev_plain = analytics.record_event(
        env["bridge_root"],
        event_type="collect",
        task_id="t_plain_src",
        channel="browser-harness",
        web_model="4 Hydrogen",
        raw_input_tokens_est=500,
        condensed_result_tokens_est=100,
    )
    assert "source" not in ev_plain

    for tid, src in (
        ("t_kw_audit", "swarm_sidecar_audit"),
        ("t_kw_log", "swarm_sidecar_log"),
        ("t_kw_digest", "swarm_sidecar_digest"),
    ):
        ev = analytics.record_event(
            env["bridge_root"],
            event_type="collect",
            task_id=tid,
            channel="browser-harness",
            web_model="4 Hydrogen",
            caller_kind="swarm_sidecar",
            source=src,
            raw_input_tokens_est=1000,
            condensed_result_tokens_est=120,
        )
        assert ev["source"] == src

    monkeypatch.setenv("AGY_BRIDGE_SOURCE", "stop_blind_audit")
    ev_env = analytics.record_event(
        env["bridge_root"],
        event_type="collect",
        task_id="t_env_src",
        channel="browser-harness",
        web_model="4 Hydrogen",
        raw_input_tokens_est=800,
        condensed_result_tokens_est=100,
    )
    assert ev_env["source"] == "stop_blind_audit"

    monkeypatch.setitem(sys.modules, "swarm_sidecar", None)  # type: ignore[arg-type]
    rep = usage_report.build_usage_report(
        env["bridge_root"], days=1, usage_json_path=tmp_path / "missing.json"
    )
    assert rep["sidecar"]["by_source"] == {
        "swarm_sidecar_audit": 1,
        "swarm_sidecar_log": 1,
        "swarm_sidecar_digest": 1,
    }
    assert rep["sidecar"]["audit_events"] == 1
    assert rep["sidecar"]["log_events"] == 1
    assert rep["sidecar"]["digest_events"] == 1
    assert rep["sidecar"]["counts_source"] == "offload_events"


def test_bridge_and_autopilot_worker_propagate_source_to_offload_and_funnel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import autopilot

    env = _setup_isolated_usage_env(tmp_path, monkeypatch)
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AGY_BRIDGE_JOBS_DIR", str(jobs_dir))
    monkeypatch.setenv("AGY_BRIDGE_DISABLE_HEALTH_KEEPWARM", "1")
    monkeypatch.setenv("AGY_BRIDGE_SYNTHETIC", "0")

    class _ReusableTCPServer(socketserver.TCPServer):
        allow_reuse_address = True

    with _ReusableTCPServer(("127.0.0.1", 0), _MockLocalLlmHandler) as srv:
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            llm_url = f"http://127.0.0.1:{port}/v1/chat/completions"
            (env["home"] / ".config" / "agy-gemini-bridge" / "guard.json").write_text(
                json.dumps({
                    "gemini_account_indices": [0],
                    "local_llm_auto": True,
                    "local_llm_url": llm_url,
                }),
                encoding="utf-8",
            )

            assert bridge.main([
                "--bridge-root", str(env["bridge_root"]),
                "--no-sync",
                "run", "Summarize log line",
                "--mode", "local-llm",
                "--llm-url", llm_url,
                "--source", "swarm_sidecar_log",
                "--caller-kind", "swarm_sidecar",
                "--no-cache",
            ]) == 0

            spawn_res = autopilot.spawn_background_job(
                prompt="Audit diff summary",
                title="Sidecar audit test",
                task_type="everyday",
                mode="local-llm",
                source="swarm_sidecar_audit",
                caller_kind="swarm_sidecar",
                trigger_id="trig_sc_1",
                decision_id="dec_sc_1",
                bridge_root=str(env["bridge_root"]),
                no_launch=True,
                no_cache=True,
                synthetic=False,
            )
            assert spawn_res["dispatched"] is True
            assert spawn_res["source"] == "swarm_sidecar_audit"
            done_res = autopilot.wait_job(spawn_res["job_id"], timeout_s=20.0, poll_interval=0.05)
            assert done_res["ok"] is True, done_res
        finally:
            srv.shutdown()

    off_rows = [
        json.loads(line)
        for line in (env["telemetry"] / "offload_events.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    sources = {r.get("source") for r in off_rows}
    assert {"swarm_sidecar_log", "swarm_sidecar_audit"}.issubset(sources)
    assert all(r.get("caller_kind") == "swarm_sidecar" for r in off_rows)

    funnel_rows = [
        json.loads(line)
        for line in (env["telemetry"] / "guard_funnel.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert any(r.get("source") == "swarm_sidecar_audit" for r in funnel_rows)

    monkeypatch.setenv("AGY_BRIDGE_SOURCE", "m2_hook")
    assert bridge.main([
        "--bridge-root", str(env["bridge_root"]),
        "--no-sync",
        "pack",
        "--type", "research",
        "--title", "Env source pack",
        "--instructions", "Verify env source fallback",
    ]) == 0
    off_rows_after = [
        json.loads(line)
        for line in (env["telemetry"] / "offload_events.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert any(r.get("event_type") == "pack" and r.get("source") == "m2_hook" for r in off_rows_after)

    monkeypatch.setitem(sys.modules, "swarm_sidecar", None)  # type: ignore[arg-type]
    rep = usage_report.build_usage_report(
        env["bridge_root"], days=1, usage_json_path=tmp_path / "missing.json"
    )
    assert rep["sidecar"]["audit_events"] == 1
    assert rep["sidecar"]["log_events"] == 1
    assert rep["sidecar"]["digest_events"] == 0


def test_usage_report_sidecar_state_counts_fallback_and_offline_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_isolated_usage_env(tmp_path, monkeypatch)

    fake_sidecar = types.ModuleType("swarm_sidecar")
    fake_sidecar.get_sidecar_status = lambda _br=None: {  # type: ignore[attr-defined]
        "running": True,
        "pid": 12345,
        "enabled": True,
        "state_path": str(env["bridge_root"] / "00_STATE" / "swarm_sidecar" / "state.json"),
        "last_tick_at": "2026-12-08T12:00:00Z",
        "governor": {"web_allowed": True, "local_allowed": True},
        "counts": {"p1_audit": 2, "p1_log": 3, "p1_log_offline": 4, "p2_digest": 5, "skipped": 1},
        "recent_audits_count": 2,
        "recent_logs_count": 3,
    }
    monkeypatch.setitem(sys.modules, "swarm_sidecar", fake_sidecar)

    rep = usage_report.build_usage_report(
        env["bridge_root"], days=1, usage_json_path=tmp_path / "missing.json"
    )
    sc = rep["sidecar"]
    assert sc["counts_source"] == "state_counts"
    assert sc["audit_events"] == 2
    assert sc["log_events"] == 3
    assert sc["offline_log_events"] == 4
    assert sc["digest_events"] == 5
    assert sc["state_counts"]["p1_log_offline"] == 4
    assert sc["lifetime_counts"] == {"audit": 2, "log": 3, "offline_log": 4, "digest": 5, "skipped": 1}
    rendered = usage_report.render_usage_terminal(rep)
    assert "audit=2 log=3 digest=5 offline_log=4 (lifetime; paused_reason=none)" in rendered


def test_patch_apply_verify_flags_forwarded_and_backward_compat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    parser = bridge.build_parser()
    ns = parser.parse_args([
        "patch-apply", "my.patch",
        "--repo", str(tmp_path),
        "--verify", "pytest -q",
        "--verify-timeout", "45",
        "--no-rollback",
        "--no-compact-verify",
        "--json",
    ])
    assert ns.verify == "pytest -q"
    assert ns.verify_timeout == 45.0
    assert ns.no_rollback is True
    assert ns.no_compact_verify is True

    patch_file = tmp_path / "sample.patch"
    patch_file.write_text("dummy", encoding="utf-8")

    captured_direct: List[Dict[str, Any]] = []
    fake_mod_direct = types.ModuleType("patch_applier")
    fake_mod_direct.PatchError = RuntimeError  # type: ignore[attr-defined]
    fake_mod_direct.parse_patch_v1 = lambda txt: {"raw": txt}  # type: ignore[attr-defined]

    def _apply_direct(
        env_obj: Any,
        root_dir: Path,
        *,
        base_commit: Any = None,
        dry_run: bool = False,
        verify: Any = None,
        verify_timeout: Any = None,
        no_rollback: bool = False,
        no_compact_verify: bool = False,
    ) -> Dict[str, Any]:
        captured_direct.append({
            "env": env_obj,
            "root": root_dir,
            "base_commit": base_commit,
            "dry_run": dry_run,
            "verify": verify,
            "verify_timeout": verify_timeout,
            "no_rollback": no_rollback,
            "no_compact_verify": no_compact_verify,
        })
        return {"ok": True, "applied_files": ["a.py"], "net_loc": 1, "dry_run": dry_run}

    fake_mod_direct.apply_patch_v1 = _apply_direct  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "patch_applier", fake_mod_direct)

    rc = bridge.main([
        "patch-apply", str(patch_file),
        "--repo", str(tmp_path),
        "--verify", "pytest -q",
        "--verify-timeout", "45",
        "--no-rollback",
        "--no-compact-verify",
        "--json",
    ])
    assert rc == 0
    out_json = json.loads(capsys.readouterr().out)
    assert out_json["ok"] is True
    assert captured_direct[-1]["verify"] == "pytest -q"
    assert captured_direct[-1]["verify_timeout"] == 45.0
    assert captured_direct[-1]["no_rollback"] is True
    assert captured_direct[-1]["no_compact_verify"] is True

    captured_alt: List[Dict[str, Any]] = []
    fake_mod_alt = types.ModuleType("patch_applier")
    fake_mod_alt.PatchError = RuntimeError  # type: ignore[attr-defined]
    fake_mod_alt.parse_patch_v1 = lambda txt: {"raw": txt}  # type: ignore[attr-defined]

    def _apply_alt(
        env_obj: Any,
        root_dir: Path,
        *,
        base_commit: Any = None,
        dry_run: bool = False,
        verify_cmd: Any = None,
        verify_timeout_s: Any = None,
        rollback_on_fail: bool = True,
        compact_verify: bool = True,
    ) -> Dict[str, Any]:
        captured_alt.append({
            "verify_cmd": verify_cmd,
            "verify_timeout_s": verify_timeout_s,
            "rollback_on_fail": rollback_on_fail,
            "compact_verify": compact_verify,
        })
        return {"ok": False, "applied_files": [], "net_loc": 0, "dry_run": dry_run, "error": "verify failed"}

    fake_mod_alt.apply_patch_v1 = _apply_alt  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "patch_applier", fake_mod_alt)

    rc_fail = bridge.main([
        "patch-apply", str(patch_file),
        "--repo", str(tmp_path),
        "--verify", "pytest -q",
        "--verify-timeout", "30",
        "--no-rollback",
        "--no-compact-verify",
        "--json",
    ])
    assert rc_fail == 1
    out_fail = json.loads(capsys.readouterr().out)
    assert out_fail["ok"] is False
    assert captured_alt[-1] == {
        "verify_cmd": "pytest -q",
        "verify_timeout_s": 30.0,
        "rollback_on_fail": False,
        "compact_verify": False,
    }

    monkeypatch.delitem(sys.modules, "patch_applier", raising=False)
    real_repo = tmp_path / "real_repo"
    real_repo.mkdir()
    real_patch = tmp_path / "real.patch"
    real_patch.write_text(
        "@@AGY_PATCH_V1\n"
        "@@FILE: hello.py OP=CREATE\n"
        "print('ok')\n"
        "@@END_AGY_PATCH_V1\n",
        encoding="utf-8",
    )
    assert bridge.main([
        "patch-apply", str(real_patch),
        "--repo", str(real_repo),
        "--verify", "python3 -m py_compile hello.py",
        "--json",
    ]) == 0
    assert (real_repo / "hello.py").read_text(encoding="utf-8").strip() == "print('ok')"
