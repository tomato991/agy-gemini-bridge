#!/usr/bin/env python3
"""Behavior-only unit tests for v3.1.0 bridge_lint and eval_context_ablation."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import Dict

import pytest

REPO_ROOT = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import bridge  # noqa: E402
import bridge_lint  # noqa: E402
import eval_context_ablation  # noqa: E402


def _create_minimal_clean_repo(root: Path) -> None:
    (root / "plugins/agy-gemini-bridge/rules").mkdir(parents=True)
    (root / "plugins/agy-gemini-bridge/skills/bridge").mkdir(parents=True)
    (root / "plugins/agy-gemini-bridge/scripts").mkdir(parents=True)
    (root / "skills/agy-gemini-bridge").mkdir(parents=True)
    (root / "assets").mkdir(parents=True)

    (root / "plugins/agy-gemini-bridge/rules/AGENTS.md").write_text(
        "# Rules (v3.2.0)\nHonor running jobs.\n", encoding="utf-8"
    )
    (root / "skills/agy-gemini-bridge/SKILL.md").write_text(
        "# Skill (v3.2.0)\nUse bridge_run.\n", encoding="utf-8"
    )
    (root / "plugins/agy-gemini-bridge/skills/bridge/SKILL.md").write_text(
        "# /bridge (v3.2.0)\nSingle MCP call.\n", encoding="utf-8"
    )
    (root / "plugins/agy-gemini-bridge/scripts/mcp_shim.py").write_text(
        "import json, sys\nprint(json.dumps({'ok': True}))\n", encoding="utf-8"
    )
    (root / "plugins/agy-gemini-bridge/scripts/agy_guard.py").write_text(
        'GUARD_VERSION = "3.2.0"\n', encoding="utf-8"
    )
    (root / "plugins/agy-gemini-bridge/scripts/mcp_server.py").write_text(
        'SERVER_VERSION = "3.2.0"\nTOOL_DEFINITIONS = [{"name": "run"}]\n', encoding="utf-8"
    )
    (root / "plugins/agy-gemini-bridge/plugin.json").write_text(
        json.dumps({
            "name": "agy-gemini-bridge",
            "displayName": "AGY Gemini Bridge",
            "version": "3.2.0",
            "description": "Bridge plugin",
            "logo": "assets/logo.svg",
            "suggestedPrompts": ["/bridge on"],
        }),
        encoding="utf-8",
    )
    (root / "plugins/agy-gemini-bridge/mcp_config.json").write_text(
        json.dumps({"mcpServers": {"bridge": {"command": "python3", "args": ["-B", "shim.py"]}}}),
        encoding="utf-8",
    )
    (root / "plugins/agy-gemini-bridge/hooks.json").write_text(
        json.dumps({
            "agy-gemini-bridge-guard": {
                "SessionStart": [{"type": "command", "command": "true"}],
                "PreInvocation": [{"type": "command", "command": "true"}],
                "PreToolUse": [{"matcher": "read_file", "hooks": []}],
                "PostToolUse": [{"matcher": "read_file", "hooks": []}],
                "Stop": [{"type": "command", "command": "true"}],
            }
        }),
        encoding="utf-8",
    )
    for mod, const in (
        ("bridge.py", "BRIDGE_VERSION"),
        ("autopilot.py", "AUTOPILOT_VERSION"),
        ("guard_ops.py", "GUARD_OPS_VERSION"),
        ("dx_ops.py", "DX_OPS_VERSION"),
        ("relay_daemon.py", "DAEMON_VERSION"),
    ):
        (root / mod).write_text(f'{const} = "3.2.0"\n', encoding="utf-8")
    (root / "web_relay.py").write_text('EXTRACT_RESPONSE_MARKDOWN_JS = "() => 1"\n', encoding="utf-8")
    (root / "gemini_dom_js.py").write_text('COMPOSER_CONTROLS_JS = "() => ({})"\n', encoding="utf-8")
    (root / "pool_router.py").write_text("import json\n", encoding="utf-8")
    (root / "patch_factory.py").write_text(
        "def load_repo_policy(): return '.agy-bridge-policy.toml', 'airgap'\n", encoding="utf-8"
    )
    (root / "github_mcp.py").write_text(
        "def gate(): return load_repo_policy() or '.agy-bridge-policy.toml' or 'airgap'\n", encoding="utf-8"
    )
    (root / "pyproject.toml").write_text('[project]\nversion = "3.2.0"\n', encoding="utf-8")
    (root / "README.md").write_text("release-v3.2.0\n", encoding="utf-8")
    (root / "CHANGELOG.md").write_text("## [3.2.0] - 2026-12-05\n", encoding="utf-8")
    for svg in ("architecture.svg", "parallel_streaming_flow.svg", "trigger_hybrid_guard.svg"):
        (root / "assets" / svg).write_text("<svg><text>v3.2.0</text></svg>\n", encoding="utf-8")


def test_bridge_lint_passes_on_live_repo_skip_lockstep(capsys: pytest.CaptureFixture[str]) -> None:
    rc = bridge_lint.main(["--repo", str(REPO_ROOT), "--skip-version-lockstep", "--json"])
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True
    assert report["summary"]["total_checks"] == 9
    assert report["failures"] == []

    rc_cli = bridge.main(["lint", "--repo", str(REPO_ROOT), "--skip-version-lockstep", "--json"])
    assert rc_cli == 0
    cli_report = json.loads(capsys.readouterr().out)
    assert cli_report["ok"] is True


def test_bridge_lint_catches_each_invariant_violation(tmp_path: Path) -> None:
    clean = tmp_path / "clean"
    _create_minimal_clean_repo(clean)
    assert bridge_lint.run_lint(clean, check_version_lockstep=True)["ok"] is True

    # 1. Oversized AGENTS.md
    oversized = tmp_path / "oversized"
    shutil.copytree(clean, oversized)
    (oversized / "plugins/agy-gemini-bridge/rules/AGENTS.md").write_text("x" * 1900, encoding="utf-8")
    rep_size = bridge_lint.run_lint(oversized, check_version_lockstep=False)
    assert rep_size["ok"] is False
    assert any("prose_byte_budgets" in f for f in rep_size["failures"])
    assert bridge_lint.main(["--repo", str(oversized), "--skip-version-lockstep"]) == 2

    # 2. CJK / Emoji / Host path leak
    for label, payload in (
        ("cjk", "# Rules (v3.1.0)\n\u4f60\u597d\u4e16\u754c\n"),
        ("emoji", "# Rules (v3.1.0)\nShip it \U0001F680\n"),
        ("host", "# Rules (v3.1.0)\nSee /ho" + "me/jdoe/secret.txt\n"),
    ):
        bad_hygiene = tmp_path / f"hygiene_{label}"
        shutil.copytree(clean, bad_hygiene)
        (bad_hygiene / "plugins/agy-gemini-bridge/rules/AGENTS.md").write_text(payload, encoding="utf-8")
        rep_h = bridge_lint.run_lint(bad_hygiene, check_version_lockstep=False)
        assert rep_h["ok"] is False, label
        assert any("public_repo_hygiene" in f for f in rep_h["failures"])

    # 3. >120-line mcp_shim.py or forbidden import
    bad_shim = tmp_path / "bad_shim"
    shutil.copytree(clean, bad_shim)
    (bad_shim / "plugins/agy-gemini-bridge/scripts/mcp_shim.py").write_text(
        "import bridge\n" + ("x = 1\n" * 125), encoding="utf-8"
    )
    rep_s = bridge_lint.run_lint(bad_shim, check_version_lockstep=False)
    assert rep_s["ok"] is False
    assert any("mcp_shim_cap" in f for f in rep_s["failures"])

    # 4. Top-level eager import in pool_router.py
    bad_import = tmp_path / "bad_import"
    shutil.copytree(clean, bad_import)
    (bad_import / "pool_router.py").write_text("import web_relay\n", encoding="utf-8")
    rep_i = bridge_lint.run_lint(bad_import, check_version_lockstep=False)
    assert rep_i["ok"] is False
    assert any("fast_import_hygiene" in f for f in rep_i["failures"])

    # 5. Version lockstep mismatch
    bad_ver = tmp_path / "bad_ver"
    shutil.copytree(clean, bad_ver)
    (bad_ver / "autopilot.py").write_text('AUTOPILOT_VERSION = "3.0.0"\n', encoding="utf-8")
    rep_v = bridge_lint.run_lint(bad_ver, check_version_lockstep=True)
    assert rep_v["ok"] is False
    assert any("version_lockstep" in f for f in rep_v["failures"])


def test_eval_context_inventory_and_transcript_leak_audit(tmp_path: Path) -> None:
    inv = eval_context_ablation.inventory_agent_text(REPO_ROOT)
    assert inv["total_files"] >= 6
    assert inv["resident_bytes"] < 7000
    assert inv["category_counts"]["irreducible_judgment"] >= 1
    assert inv["category_counts"]["mechanically_enforceable"] >= 1

    by_path: Dict[str, dict] = {item["path"]: item for item in inv["files"]}
    assert by_path["plugins/agy-gemini-bridge/rules/AGENTS.md"]["bytes"] <= 1500
    assert by_path["skills/agy-gemini-bridge/SKILL.md"]["bytes"] <= 3200
    assert by_path["plugins/agy-gemini-bridge/skills/bridge/SKILL.md"]["bytes"] <= 1600
    assert by_path["skills/agy-gemini-bridge/references/MANUAL.md"]["bytes"] <= 13500
    assert by_path["WEB_GEMINI_SETUP_AND_PLAYBOOK.md"]["bytes"] <= 11500

    t1 = tmp_path / "session.jsonl"
    t1.write_text(
        "\n".join([
            json.dumps({"toolCall": {"name": "read_file", "args": {"Path": "skills/agy-gemini-bridge/references/MANUAL.md"}}}),
            json.dumps({"toolCall": {"name": "mcp_agy-fast_fast_read_slices", "args": {"path": "skills/agy-gemini-bridge/SKILL.md"}}}),
        ])
        + "\n",
        encoding="utf-8",
    )
    known = [
        "plugins/agy-gemini-bridge/rules/AGENTS.md",
        "skills/agy-gemini-bridge/SKILL.md",
        "skills/agy-gemini-bridge/references/MANUAL.md",
    ]
    leak_rep = eval_context_ablation.audit_transcript_leaks([t1], known)
    assert leak_rep["transcripts_scanned"] == 1
    assert leak_rep["opened_docs"] == [
        "skills/agy-gemini-bridge/SKILL.md",
        "skills/agy-gemini-bridge/references/MANUAL.md",
    ]
    assert leak_rep["unopened_docs"] == ["plugins/agy-gemini-bridge/rules/AGENTS.md"]
    assert leak_rep["resident_unopened_ratio"] > 0.0


def test_eval_context_blinded_ablation_and_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    report = eval_context_ablation.run_blinded_ablation(
        REPO_ROOT,
        replicates=3,
        prune_delta=2.0,
        baseline_ref="9b3c2da",
        seed=42,
    )
    assert report["ok"] is True
    assert report["blind_count"] == 9
    assert len(report["blind_runs"]) == 9
    assert all(r["identifier_blinded"] for r in report["blind_runs"])

    conds = report["conditions"]
    assert conds["B_pruned_domain"]["leak_free"] is True
    assert conds["B_pruned_domain"]["total_prose_bytes"] <= 0.40 * conds["A_full"]["total_prose_bytes"]
    assert conds["B_pruned_domain"]["median_score"] > conds["A_full"]["median_score"]
    assert conds["B_pruned_domain"]["median_score"] >= conds["C_minimal_root"]["median_score"] + 2.0
    assert report["verdict"] == "KEEP B_pruned_domain"
    assert "Poteto 4-Step Context Ablation Scorecard" in report["scorecard_md"]

    out_md = tmp_path / "scorecard.md"
    out_json = tmp_path / "ablation.json"
    rc = bridge.main([
        "eval-context",
        "--repo",
        str(REPO_ROOT),
        "--replicates",
        "2",
        "--out-md",
        str(out_md),
        "--out-json",
        str(out_json),
        "--json",
    ])
    assert rc == 0
    cli_payload = json.loads(capsys.readouterr().out)
    assert cli_payload["ablation"]["verdict"] == "KEEP B_pruned_domain"
    assert out_md.is_file() and "KEEP B_pruned_domain" in out_md.read_text(encoding="utf-8")
    assert out_json.is_file()
