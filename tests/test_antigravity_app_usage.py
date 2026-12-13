"""Tests for unified Antigravity Desktop App + CLI transcript monitoring."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import fast_cli  # noqa: E402
import usage_report  # noqa: E402


def _write_tx(brain_dir: Path, sess_id: str, rows: list) -> None:
    p = brain_dir / sess_id / ".system_generated" / "logs" / "transcript.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def _step(ts: str, inp: int, cr: int, out: int = 50, model: str = "gemini-4-neon-xhigh") -> dict:
    return {
        "type": "PLANNER_RESPONSE",
        "model": model,
        "created_at": ts,
        "input_tokens": inp,
        "cache_read_tokens": cr,
        "output_tokens": out,
        "tool_calls": [],
    }


def test_unified_app_and_cli_discovery_merging_and_dedup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    broot = tmp_path / "bridge"
    broot.mkdir()
    app_brain = tmp_path / ".gemini" / "antigravity" / "brain"
    cli_brain = tmp_path / ".gemini" / "antigravity-cli" / "brain"

    _write_tx(app_brain, "app-sess-1", [
        _step("2026-12-12T10:00:00Z", 10000, 0),
        _step("2026-12-12T10:01:00Z", 2000, 10000),
    ])
    _write_tx(cli_brain, "cli-sess-1", [
        _step("2026-12-12T10:02:00Z", 5000, 0),
    ])
    # Duplicate session ID present in both dirs must be counted once, never doubled.
    _write_tx(app_brain, "dup-sess", [_step("2026-12-12T10:03:00Z", 3000, 0)])
    _write_tx(cli_brain, "dup-sess", [_step("2026-12-12T10:03:00Z", 3000, 0)])

    rep_all = usage_report.build_usage_report(broot, days=0, since_iso="2026-12-12T00:00:00Z", agy_source="all")
    snap_all = rep_all["official_agy_snapshot"]
    assert snap_all["agy_source"] == "all"
    assert snap_all["steps"] == 4
    assert snap_all["uncached_input_tokens"] == 20000
    assert snap_all["cache_read_tokens"] == 10000
    assert snap_all["by_client_source"]["app"]["steps"] == 2
    assert snap_all["by_client_source"]["cli"]["steps"] == 2
    assert rep_all["wave10_cpt"]["window_steps"] == 4
    term = usage_report.render_usage_terminal(rep_all)
    assert "AGY Clients" in term and "app=" in term and "cli=" in term

    rep_app = usage_report.build_usage_report(broot, days=0, since_iso="2026-12-12T00:00:00Z", agy_source="app")
    assert rep_app["official_agy_snapshot"]["steps"] == 3
    assert set(rep_app["official_agy_snapshot"]["by_client_source"]) == {"app"}

    rep_cli = usage_report.build_usage_report(broot, days=0, since_iso="2026-12-12T00:00:00Z", agy_source="cli")
    assert rep_cli["official_agy_snapshot"]["steps"] == 2
    assert set(rep_cli["official_agy_snapshot"]["by_client_source"]) == {"cli"}


def test_app_only_host_bypasses_stale_cli_usage_json_and_cli_flags_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    broot = tmp_path / "bridge"
    broot.mkdir()
    # Stale CLI usage.json present, while Desktop App has live transcripts
    cli_json = tmp_path / ".gemini" / "antigravity-cli" / "usage.json"
    cli_json.parent.mkdir(parents=True, exist_ok=True)
    cli_json.write_text(json.dumps({
        "days_filter": 14, "since_ts": None, "until_ts": None,
        "summary": {"steps": 1, "uncached_input_tokens": 111, "cache_read_tokens": 0, "output_tokens": 10},
    }), encoding="utf-8")
    app_brain = tmp_path / ".gemini" / "antigravity" / "brain"
    _write_tx(app_brain, "desktop-live", [_step("2026-12-12T10:00:00Z", 7777, 2223)])

    # Default (source=all, days=14) must scan Desktop App rather than returning stale CLI-only usage.json
    rep = usage_report.build_usage_report(broot, days=14)
    assert rep["official_agy_snapshot"]["total_input_tokens"] == 10000
    assert set(rep["official_agy_snapshot"]["by_client_source"]) == {"app"}

    # fast_cli exposes --source app and --brain-dir cleanly
    rc = fast_cli.main(["usage", "--bridge-root", str(broot), "--days", "0", "--source", "app", "--json"])
    assert rc == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["official_agy_snapshot"]["total_input_tokens"] == 10000

    rc_custom = fast_cli.main(["usage", "--bridge-root", str(broot), "--days", "0", "--brain-dir", str(app_brain), "--json"])
    assert rc_custom == 0
    parsed_custom = json.loads(capsys.readouterr().out)
    assert parsed_custom["official_agy_snapshot"]["total_input_tokens"] == 10000
