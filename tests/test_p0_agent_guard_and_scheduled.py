"""Tests for P0 Gemini Agent surface guard, 05_SCHEDULED validated ingest, pinned web skills, and Workspace compliance."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

import pytest

import agent_guard
import bridge
import bridge_lint
import dx_ops
import fast_cli
import gemini_dom_js
import web_relay

REPO_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# S1: Chat-surface guard & Task fail-closed adversarial preflight matrix
# ---------------------------------------------------------------------------

def test_surface_preflight_allows_clean_chat_and_legacy_ui() -> None:
    clean_chat = {
        "auth_error": "",
        "active_surface": "chat",
        "has_chat_toggle": True,
        "has_task_toggle": True,
        "composer_disabled": False,
        "has_upgrade_cta": False,
        "has_usage_cta": False,
        "has_limit_banner": False,
        "limit_banner_text": "",
        "human_checkpoint": False,
    }
    res = agent_guard.evaluate_surface_preflight(clean_chat, requested_surface="chat")
    assert res["ok"] is True
    assert res["action"] == "proceed"

    legacy_ui = {**clean_chat, "active_surface": "none", "has_chat_toggle": False, "has_task_toggle": False}
    res2 = agent_guard.evaluate_surface_preflight(legacy_ui, requested_surface="chat")
    assert res2["ok"] is True
    assert res2["action"] == "proceed"


def test_surface_preflight_switches_task_to_chat_once_then_fails_closed() -> None:
    on_task = {
        "active_surface": "task",
        "has_chat_toggle": True,
        "has_task_toggle": True,
        "composer_disabled": False,
        "has_limit_banner": False,
    }
    first = agent_guard.evaluate_surface_preflight(on_task, requested_surface="chat", already_switched=False)
    assert first["ok"] is False
    assert first["action"] == "switch_to_chat"
    assert first["error_code"] == "SURFACE_SWITCH_REQUIRED"

    second = agent_guard.evaluate_surface_preflight(on_task, requested_surface="chat", already_switched=True)
    assert second["ok"] is False
    assert second["action"] == "abort"
    assert second["error_code"] == "SURFACE_MISMATCH"
    assert second["fallback_allowed"] is False


def test_surface_preflight_blocks_100_adversarial_cases_with_zero_silent_fallback() -> None:
    """Gate: 100 adversarial preflight cases must all fail closed with 0 silent fallbacks or resends."""
    cases: List[Dict[str, Any]] = []
    # 20 invalid / disabled task surface requests (P0 default allow_task_surface=False)
    for idx in range(20):
        cases.append({
            "snap": {"active_surface": "task" if idx % 2 == 0 else "chat", "has_task_toggle": True},
            "req": "task" if idx < 15 else f"bad_{idx}",
            "allow_task": False,
            "switched": bool(idx % 3 == 0),
        })
    # 25 quota / limit banner / disabled composer variants
    banners = [
        "Limit reached. Resets 10:58 PM. Tasks will be available again on Dec 14 at 10:58 PM.",
        "You have reached your current usage limit. Upgrade for higher limits.",
        "Quota exceeded. Try again later.",
        "Too many requests right now.",
        "",
    ]
    for idx in range(25):
        banner = banners[idx % len(banners)]
        cases.append({
            "snap": {
                "active_surface": "chat" if idx % 2 == 0 else "task",
                "has_chat_toggle": True,
                "has_task_toggle": True,
                "has_limit_banner": bool(banner),
                "limit_banner_text": banner,
                "composer_disabled": not bool(banner),
                "has_upgrade_cta": not bool(banner),
                "has_usage_cta": True,
            },
            "req": "chat" if idx % 2 == 0 else "task",
            "allow_task": True,
            "switched": True,
        })
    # 20 auth / login change / human approval checkpoint cases
    for idx in range(20):
        cases.append({
            "snap": {
                "active_surface": "chat",
                "auth_error": "redirect:accounts.google.com" if idx % 3 == 0 else "",
                "login_changed": bool(idx % 3 == 1),
                "human_checkpoint": bool(idx % 3 == 2),
            },
            "req": "chat",
            "allow_task": False,
            "switched": False,
        })
    # 20 ambiguous / stuck surface mismatches
    for idx in range(20):
        cases.append({
            "snap": {
                "active_surface": "unknown" if idx % 2 == 0 else "task",
                "has_chat_toggle": bool(idx % 4 == 0),
                "has_task_toggle": True,
            },
            "req": "chat",
            "allow_task": False,
            "switched": True,
        })
    # 15 task concurrency saturation cases (inflight >= 1)
    for idx in range(15):
        cases.append({
            "snap": {
                "active_surface": "task",
                "has_task_toggle": True,
                "inflight_tasks": idx + 1,
            },
            "req": "task",
            "allow_task": True,
            "switched": True,
        })

    assert len(cases) == 100
    for idx, case in enumerate(cases):
        res = agent_guard.evaluate_surface_preflight(
            case["snap"],
            requested_surface=case["req"],
            allow_task_surface=case["allow_task"],
            already_switched=case["switched"],
        )
        assert res["ok"] is False, f"case {idx} unexpectedly passed: {res}"
        assert res["action"] == "abort", f"case {idx} did not abort: {res}"
        assert res["fallback_allowed"] is False, f"case {idx} allowed fallback: {res}"
        assert res["resend_allowed"] is False, f"case {idx} allowed resend: {res}"


def test_quota_reset_hint_parsed_best_effort_without_inventing_times() -> None:
    hit, hint, _ = agent_guard.detect_quota_limit_banner({
        "has_limit_banner": True,
        "limit_banner_text": "Limit reached. Resets 10:58 PM",
    })
    assert hit is True
    assert hint == "10:58 PM"

    hit2, hint2, _ = agent_guard.detect_quota_limit_banner({
        "composer_disabled": True,
        "has_upgrade_cta": True,
        "limit_banner_text": "",
    })
    assert hit2 is True
    assert hint2 is None


def test_insert_and_send_harness_blocks_task_quota_and_switches_to_chat() -> None:
    class FakeTransport:
        def __init__(self, snaps: List[Dict[str, Any]]) -> None:
            self.snaps = list(snaps)
            self.clicked_chat = 0
            self.sent_clicks = 0

        def eval_js(self, expr: str, *_args: Any) -> Any:
            if "probeSurfaceGuard" in expr:
                return self.snaps.pop(0) if len(self.snaps) > 1 else self.snaps[0]
            if "clickChatSurface" in expr:
                self.clicked_chat += 1
                return True
            if "clickSendButton" in expr:
                self.sent_clicks += 1
                return True
            return 0

        def call_js(self, *_args: Any) -> Any:
            return {"ok": True, "text": ""}

        def sleep(self, _s: float) -> None:
            return None

    # 1. Quota banner blocks submit with zero Send click
    tr_blocked = FakeTransport([{
        "active_surface": "chat",
        "has_limit_banner": True,
        "limit_banner_text": "Limit reached. Resets 10:58 PM",
    }])
    drv = web_relay.GeminiRelayDriver(tr_blocked)
    with pytest.raises(web_relay.WebRelayError, match="TASK_QUOTA_EXHAUSTED"):
        drv.insert_and_send_harness("hello")
    assert tr_blocked.sent_clicks == 0

    # 2. Task toggle still stuck after clickChatSurface aborts fail-closed with zero Send click
    tr_stuck = FakeTransport([
        {"active_surface": "task", "has_chat_toggle": True, "has_task_toggle": True},
        {"active_surface": "task", "has_chat_toggle": True, "has_task_toggle": True},
    ])
    drv2 = web_relay.GeminiRelayDriver(tr_stuck)
    with pytest.raises(web_relay.WebRelayError, match="SURFACE_MISMATCH"):
        drv2.insert_and_send_harness("hello")
    assert tr_stuck.clicked_chat == 1
    assert tr_stuck.sent_clicks == 0


def test_ego_browser_script_and_dom_js_valid_syntax() -> None:
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not available for JS syntax check")
    src = gemini_dom_js.AGY_DOM_JS
    assert "probeSurfaceGuard" in src
    assert "clickChatSurface" in src
    assert "__v: 2" in src
    script = web_relay._build_ego_browser_relay_script(
        task_id="test_guard_1",
        task_text="ping",
        attachments=(),
        assets_out_dir="",
        gemini_url="https://gemini.google.com/app",
        candidates=["4 Hydrogen"],
        thinking="High",
        timeout=60,
    )
    assert "ensureChatSurfaceGuard" in script
    assert "TASK_QUOTA_EXHAUSTED:" in script
    check = subprocess.run(
        [node_bin, "-e", "new Function('return (' + process.argv[1] + ')');", src],
        capture_output=True,
        text=True,
        check=False,
    )
    assert check.returncode == 0, check.stderr


# ---------------------------------------------------------------------------
# S2: 05_SCHEDULED validated importer, quarantine, replay & window ledger
# ---------------------------------------------------------------------------

def test_scheduled_ingest_accepts_allowlisted_and_is_idempotent_on_replay(tmp_path: Path) -> None:
    agent_guard.register_schedule_allowlist(
        tmp_path,
        "daily-ai-radar",
        allowed_source_ids=["drive-doc-radar-01"],
        expected_skill_version="1.0.0",
        max_bytes=4096,
    )
    body = "# Result: daily-ai-radar-2026-12-14\n\nSummary of verified findings.\n"
    r1 = agent_guard.ingest_scheduled_result(
        tmp_path,
        schedule_id="daily-ai-radar",
        source_id="drive-doc-radar-01",
        window_key="2026-12-14",
        content=body,
        produced_at="2026-12-14T20:00:00Z",
        skill_version="1.0.0",
        now_epoch=1797282000.0,
    )
    assert r1["ok"] is True
    assert r1["status"] == "RECEIVED"
    assert Path(r1["result_path"]).read_text(encoding="utf-8") == body

    # Exact replay -> idempotent, 0 duplicates
    r2 = agent_guard.ingest_scheduled_result(
        tmp_path,
        schedule_id="daily-ai-radar",
        source_id="drive-doc-radar-01",
        window_key="2026-12-14",
        content=body,
        produced_at="2026-12-14T20:00:00Z",
        skill_version="1.0.0",
        now_epoch=1797282100.0,
    )
    assert r2["ok"] is True
    assert r2["status"] == "DUPLICATE_IDEMPOTENT"

    # Conflicting content for same window -> quarantined, NEVER overwrites accepted result
    r3 = agent_guard.ingest_scheduled_result(
        tmp_path,
        schedule_id="daily-ai-radar",
        source_id="drive-doc-radar-01",
        window_key="2026-12-14",
        content="# Result: daily-ai-radar-2026-12-14\n\nTAMPERED CONTENT\n",
        produced_at="2026-12-14T20:05:00Z",
        skill_version="1.0.0",
        now_epoch=1797282400.0,
    )
    assert r3["ok"] is False
    assert r3["status"] == "QUARANTINED"
    assert r3["reason"] == "conflicting_duplicate"
    assert Path(r1["result_path"]).read_text(encoding="utf-8") == body


def test_scheduled_ingest_quarantines_untrusted_stale_oversized_drift_and_policy_payloads(tmp_path: Path) -> None:
    agent_guard.register_schedule_allowlist(
        tmp_path,
        "daily-ai-radar",
        allowed_source_ids=["trusted-src"],
        expected_skill_version="1.0.0",
        max_bytes=512,
        max_age_hours=24.0,
    )
    good = "# Result: daily-ai-radar-2026-12-14\n\nClean report.\n"

    # Untrusted source even with valid # Result: header
    q_src = agent_guard.ingest_scheduled_result(
        tmp_path, schedule_id="daily-ai-radar", source_id="rogue-src",
        window_key="2026-12-14", content=good, skill_version="1.0.0",
    )
    assert q_src["status"] == "QUARANTINED" and q_src["reason"] == "untrusted_source"

    # Skill version drift
    q_drift = agent_guard.ingest_scheduled_result(
        tmp_path, schedule_id="daily-ai-radar", source_id="trusted-src",
        window_key="2026-12-14", content=good, skill_version="2.0.0",
    )
    assert q_drift["status"] == "QUARANTINED" and q_drift["reason"] == "skill_version_drift"

    # Oversized payload
    q_big = agent_guard.ingest_scheduled_result(
        tmp_path, schedule_id="daily-ai-radar", source_id="trusted-src",
        window_key="2026-12-14", content=good + ("x" * 600), skill_version="1.0.0",
    )
    assert q_big["status"] == "QUARANTINED" and q_big["reason"] == "oversized_payload"

    # Stale payload (>24h)
    q_stale = agent_guard.ingest_scheduled_result(
        tmp_path, schedule_id="daily-ai-radar", source_id="trusted-src",
        window_key="2026-12-14", content=good, skill_version="1.0.0",
        produced_at="2026-12-10T00:00:00Z", now_epoch=1797282000.0,
    )
    assert q_stale["status"] == "QUARANTINED" and q_stale["reason"] == "stale_payload"

    # Secret or local policy override directive
    q_pol = agent_guard.ingest_scheduled_result(
        tmp_path, schedule_id="daily-ai-radar", source_id="trusted-src",
        window_key="2026-12-14", content=good + "\ngrant_local_tool(shell)\n", skill_version="1.0.0",
    )
    assert q_pol["status"] == "QUARANTINED" and q_pol["reason"] == "policy_or_secret_violation"

    # Path traversal attempt
    q_path = agent_guard.ingest_scheduled_result(
        tmp_path, schedule_id="../escape", source_id="trusted-src",
        window_key="2026-12-14", content=good, skill_version="1.0.0",
    )
    assert q_path["status"] == "QUARANTINED" and q_path["reason"] == "invalid_identifier"


def test_scheduled_reconcile_skip_and_readonly_digest_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    agent_guard.register_schedule_allowlist(
        tmp_path, "daily-radar", allowed_source_ids=["src-1"], grace_minutes=30,
    )
    agent_guard.record_scheduled_skip(tmp_path, schedule_id="daily-radar", window_key="2026-12-13", reason="quota")
    rec = agent_guard.reconcile_schedule_windows(
        tmp_path,
        expected_windows=[
            ("daily-radar", "2026-12-12", 1000.0),
            ("daily-radar", "2026-12-13", 2000.0),
            ("daily-radar", "2026-12-14", 9900.0),
        ],
        now_epoch=10000.0,
    )
    assert rec["accounted"]["daily-radar/2026-12-12"] == "MISSING"
    assert rec["accounted"]["daily-radar/2026-12-13"] == "SKIPPED_QUOTA"
    assert rec["accounted"]["daily-radar/2026-12-14"] == "PENDING"

    rc = fast_cli.main(["--bridge-root", str(tmp_path), "scheduled", "digest", "--json"])
    assert rc == 0
    digest = json.loads(capsys.readouterr().out)
    assert digest["read_only"] is True
    assert digest["trust_boundary"] == "untrusted_cloud_summary"
    assert digest["counts"]["MISSING"] == 1
    assert digest["counts"]["SKIPPED_QUOTA"] == 1

    # Also verify bridge.main route
    rc2 = bridge.main(["--bridge-root", str(tmp_path), "scheduled", "digest", "--json"])
    assert rc2 == 0


# ---------------------------------------------------------------------------
# S3 & S4: Pinned web skill manifest lint & Workspace compliance doctor audit
# ---------------------------------------------------------------------------

def test_pinned_web_skill_manifest_verifies_on_repo_and_catches_drift(tmp_path: Path) -> None:
    live = agent_guard.verify_pinned_web_skills(REPO_ROOT)
    assert live["ok"] is True, live["failures"]
    assert live["checked"] >= 1
    assert any(v["skill_name"] == "agy-bridge-auditor" for v in live["verified"])

    # Copy skills/web to tmp and mutate SKILL.md -> must fail sha256 verification
    dst = tmp_path / "skills" / "web" / "agy-bridge-auditor"
    shutil.copytree(REPO_ROOT / "skills" / "web" / "agy-bridge-auditor", dst)
    (dst / "SKILL.md").write_text("# Result: x\nTampered template\n", encoding="utf-8")
    drifted = agent_guard.verify_pinned_web_skills(tmp_path)
    assert drifted["ok"] is False
    assert any("template_sha256 mismatch" in f for f in drifted["failures"])


def test_workspace_transport_audit_rejects_remote_host_mcp_exposure(tmp_path: Path) -> None:
    ok_res = agent_guard.audit_workspace_transport(bridge_root=tmp_path, guard_cfg={}, repo_root=REPO_ROOT)
    assert ok_res["status"] == "PASS"
    assert ok_res["data"]["host_mcp_local_only"] is True
    assert ok_res["data"]["workspace_mcp_deadline"] == "2027-02-01"

    bad_res = agent_guard.audit_workspace_transport(
        bridge_root=tmp_path,
        guard_cfg={"remote_mcp_url": "https://tunnel.example.com/mcp"},
        repo_root=REPO_ROOT,
    )
    assert bad_res["status"] == "FAIL"
    assert bad_res["data"]["host_mcp_local_only"] is False


def test_bridge_lint_and_doctor_integrate_new_p0_gates() -> None:
    lint_rep = bridge_lint.run_lint(REPO_ROOT, check_version_lockstep=True)
    assert lint_rep["ok"] is True, lint_rep["failures"]

    with mock.patch("dx_ops._check_mcp_discovery", return_value={"id": "mcp_discovery", "label": "MCP Discovery", "status": "PASS", "detail": "mocked", "data": {}}):
        doc_rep = dx_ops.run_doctor(offline=True, repo_root=REPO_ROOT, cold_discovery=False)
    assert "workspace_transport" in doc_rep["checks_by_id"]
    assert doc_rep["checks_by_id"]["workspace_transport"]["status"] == "PASS"
