"""Radar fixed-slot scheduling: cadence grace, account pin, and deploy template regression tests."""
from __future__ import annotations

import plistlib
import sys
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import radar_gate
import radar_ops
import radar_registry

HALF_DAY = radar_ops.CADENCE_SECONDS["12h"]


def test_cadence_grace_runs_when_fixed_slot_lands_just_before_interval() -> None:
    """The production defect: slot fired 11 minutes short of 12h after the last finish and skipped every topic."""
    elapsed = HALF_DAY - 11 * 60
    assert radar_ops.cadence_remaining_s(HALF_DAY, elapsed) <= 0.0


def test_cadence_still_skips_a_truly_recent_run() -> None:
    assert radar_ops.cadence_remaining_s(HALF_DAY, 3600.0) > 0.0
    assert radar_ops.cadence_remaining_s(HALF_DAY, HALF_DAY - 3600.0 - 1.0) > 0.0


def test_cadence_remaining_clamps_negative_inputs() -> None:
    assert radar_ops.cadence_remaining_s(-5.0, -5.0) == 0.0


def test_cadence_grace_is_capped_at_one_hour() -> None:
    weekly = radar_ops.CADENCE_SECONDS["weekly"]
    assert radar_ops.cadence_remaining_s(weekly, weekly - 3601.0) > 0.0
    assert radar_ops.cadence_remaining_s(weekly, weekly - 3600.0) <= 0.0


def test_account_pin_is_off_by_default_and_env_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(radar_ops.ACCOUNT_URL_ENV, raising=False)
    assert radar_ops.resolve_account_url({}) == ""
    reg = {"defaults": {"account_url": "https://gemini.google.com/u/2/app"}}
    assert radar_ops.resolve_account_url(reg) == "https://gemini.google.com/u/2/app"
    monkeypatch.setenv(radar_ops.ACCOUNT_URL_ENV, "https://gemini.google.com/u/1/app")
    assert radar_ops.resolve_account_url(reg) == "https://gemini.google.com/u/1/app"


@pytest.mark.parametrize(
    "bad",
    [
        "https://evil.example/app",
        "http://gemini.google.com/app",
        "https://gemini.google.com.evil.example/app",
        "https://gemini.google.com/app?authuser=2",
        "https://gemini.google.com/u/2/other",
    ],
)
def test_account_pin_rejects_non_gemini_urls(monkeypatch: pytest.MonkeyPatch, bad: str) -> None:
    monkeypatch.setenv(radar_ops.ACCOUNT_URL_ENV, bad)
    assert radar_ops.resolve_account_url({}) == ""


def _registry_one_topic(tmp_path: Path):
    radar_root = tmp_path / "radar_work"
    reg = radar_registry.default_registry_template()
    reg["topics"] = [dict(t, cadence="12h") for t in reg["topics"] if t["topic_id"] == "gpu-physics-sim"][:1]
    return radar_root, reg


def test_sync_topics_dispatches_inside_grace_and_passes_account(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    radar_root, reg = _registry_one_topic(tmp_path)
    radar_gate.ensure_radar_layout(radar_root)
    radar_gate.record_run_status(
        radar_root,
        run_id="topic-gpu-physics-sim-prev",
        topic_id="gpu-physics-sim",
        source_kind="web_radar",
        source_key="web_radar:gpu-physics-sim",
        status="OK",
        now_iso="2026-12-20T18:20:00Z",
    )
    monkeypatch.setenv(radar_ops.ACCOUNT_URL_ENV, "https://gemini.google.com/u/2/app")
    seen: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        seen.append(list(cmd))
        return mock.Mock(returncode=1, stdout="", stderr="stub")

    with mock.patch.object(radar_ops.subprocess, "run", side_effect=fake_run):
        out = radar_ops.sync_topics(
            tmp_path,
            radar_root,
            reg,
            respect_p3_gate=False,
            now_iso="2026-12-21T06:05:00Z",  # 11h45m after previous finish
        )
    assert out["topics"][0].get("action") != "skipped_cadence"
    assert seen, "topic scan must be dispatched inside the grace window"
    assert "--no-sync" in seen[0] and seen[0].index("--no-sync") < seen[0].index("run")
    assert "--account-url" in seen[0]
    assert seen[0][seen[0].index("--account-url") + 1] == "https://gemini.google.com/u/2/app"


def test_sync_topics_skips_recent_run_and_omits_account_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    radar_root, reg = _registry_one_topic(tmp_path)
    monkeypatch.delenv(radar_ops.ACCOUNT_URL_ENV, raising=False)
    radar_gate.ensure_radar_layout(radar_root)
    radar_gate.record_run_status(
        radar_root,
        run_id="topic-gpu-physics-sim-prev",
        topic_id="gpu-physics-sim",
        source_kind="web_radar",
        source_key="web_radar:gpu-physics-sim",
        status="OK",
        now_iso="2026-12-21T02:00:00Z",
    )
    with mock.patch.object(radar_ops.subprocess, "run") as run_mock:
        out = radar_ops.sync_topics(
            tmp_path,
            radar_root,
            reg,
            respect_p3_gate=False,
            now_iso="2026-12-21T06:05:00Z",
        )
    assert out["topics"][0]["action"] == "skipped_cadence"
    run_mock.assert_not_called()


def test_launchd_template_uses_fixed_calendar_slots() -> None:
    raw = (REPO_ROOT / "deploy/launchd/com.agy-bridge.radar.plist.tmpl").read_text(encoding="utf-8")
    data = plistlib.loads(raw.encode("utf-8"))
    assert "StartInterval" not in data
    slots = [(d["Hour"], d["Minute"]) for d in data["StartCalendarInterval"]]
    assert slots == [(8, 5), (20, 5)]


def test_systemd_timer_matches_launchd_slots() -> None:
    raw = (REPO_ROOT / "deploy/agy-bridge-radar.timer").read_text(encoding="utf-8")
    assert "OnCalendar=*-*-* 08,20:05:00" in raw
    assert "Persistent=true" in raw


def test_snr_fails_closed_on_out_of_range_scores() -> None:
    """Web Gemini returning 0-10 scale scores (e.g. 9.0) must NOT silently clamp to 1.0."""
    bad = {"primary_evidence": 9.0, "quantitative_delta": 8.0, "domain_match": 9.5}
    assert radar_gate._compute_snr(bad, has_anchor=True, evidence="10x", topic_matched=True) == 0.0
    assert radar_gate._compute_snr({"snr": 1.5}, has_anchor=True, evidence="10x", topic_matched=True) == 0.0
    good = {"primary_evidence": 0.9, "quantitative_delta": 0.8, "domain_match": 0.9}
    assert radar_gate._compute_snr(good, has_anchor=True, evidence="10x", topic_matched=True) == pytest.approx(0.87)


def test_topic_prompt_specifies_unit_score_range() -> None:
    prompt = radar_ops._build_public_topic_prompt({"topic_id": "coding-agents-mcp", "public_queries": ["q"], "sources": ["arxiv:cs.SE"]})
    assert "0.0-1.0" in prompt and "NOT 0-10" in prompt
