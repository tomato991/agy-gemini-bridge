#!/usr/bin/env python3
"""Behavior-only unit tests for v3.1.0 CLI wiring, wish-patch preset, version lockstep, and docs hygiene."""

from __future__ import annotations

import json
import re
import sys
import types
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import autopilot  # noqa: E402
import bridge  # noqa: E402
import guard_ops  # noqa: E402
import prompt_presets  # noqa: E402

PLUGIN_DIR = REPO_ROOT / "plugins" / "agy-gemini-bridge"
sys.path.insert(0, str(PLUGIN_DIR / "scripts"))
import agy_guard  # noqa: E402


def test_v300_version_lockstep_and_inline_constants() -> None:
    assert bridge.BRIDGE_VERSION == "3.1.0"
    assert autopilot.AUTOPILOT_VERSION == "3.1.0"
    assert guard_ops.GUARD_OPS_VERSION in ("3.0.0", "3.1.0")
    assert agy_guard.GUARD_VERSION in ("3.0.0", "3.1.0")
    assert agy_guard.POLICY_VERSION in ("3.0.0-autopilot", "3.1.0-autopilot")
    assert "v3.1.0" in bridge.PROTOCOL_MD

    plugin_meta = json.loads((PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
    assert plugin_meta["version"] == "3.1.0"

    assert bridge.DEFAULT_INLINE_TRANSPORT_BYTES == 49152
    assert bridge.INLINE_PASTE_MAX_UTF16_CHARS == 85000
    assert bridge.INLINE_PASTE_MAX_UTF8_BYTES == 96 * 1024


def test_wish_patch_preset_contract_and_fallback_list(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    presets = prompt_presets.list_presets()
    names = [item["name"] for item in presets]
    assert "wish-patch" in names

    rendered = prompt_presets.apply_poteto_preset(
        "Fix empty input handling in foo.py.",
        preset="wish-patch",
        compact=True,
    )
    assert "[POTETO PRESET: wish-patch]" in rendered
    assert "@@AGY_PATCH_V1 base=<sha_or_HEAD>" in rendered
    assert "@@FILE: <rel_path> OP=CREATE|MODIFY|DELETE" in rendered
    assert "<<<<SEARCH [symbol=<qualname>]" in rendered
    assert "====REPLACE" in rendered
    assert ">>>>END" in rendered
    assert "@@END_AGY_PATCH_V1" in rendered
    assert "# ... existing code" in rendered
    assert prompt_presets.apply_poteto_preset(rendered, preset="wish-patch", compact=True) == rendered

    lint_ok = prompt_presets.lint_evidence_output(
        "@@AGY_PATCH_V1 base=HEAD\n@@FILE: a.py OP=MODIFY\n<<<<SEARCH\nx=1\n====REPLACE\nx=2\n>>>>END\n@@END_AGY_PATCH_V1\n",
        preset="wish-patch",
    )
    assert lint_ok["passed"] is True

    lint_bad = prompt_presets.lint_evidence_output("prose without patch envelope", preset="wish-patch")
    assert lint_bad["passed"] is False

    assert bridge.main(["presets", "--json"]) == 0
    cli_presets = json.loads(capsys.readouterr().out)
    assert any(item["name"] == "wish-patch" for item in cli_presets["presets"])

    monkeypatch.setattr(bridge, "prompt_presets", None)
    assert bridge.main(["presets", "--json"]) == 0
    fb_presets = json.loads(capsys.readouterr().out)
    assert any(item["name"] == "wish-patch" for item in fb_presets["presets"])


def test_cli_subparsers_and_lazy_handlers(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    parser = bridge.build_parser()

    ns_run = parser.parse_args(["run", "--preset", "wish-patch", "Patch module"])
    assert ns_run.preset == "wish-patch"

    ns_relay = parser.parse_args(["relay", "--task-id", "t1", "--preset", "wish-patch"])
    assert ns_relay.preset == "wish-patch"

    ns_up = parser.parse_args(["upgrade", "--dry-run", "--skip-pull", "--json"])
    assert ns_up.subcommand == "upgrade"
    assert ns_up.dry_run is True
    assert ns_up.skip_pull is True
    assert ns_up.json is True

    ns_pa = parser.parse_args(["patch-apply", "-", "--repo", "/tmp/demo", "--base", "abc123", "--dry-run", "--json"])
    assert ns_pa.subcommand == "patch-apply"
    assert ns_pa.patch_file == "-"
    assert ns_pa.repo == "/tmp/demo"
    assert ns_pa.base == "abc123"
    assert ns_pa.dry_run is True
    assert ns_pa.json is True

    ns_fac = parser.parse_args(["factory", "--spec", "spec.json", "--repo", ".", "--dry-run", "--json"])
    assert ns_fac.subcommand == "factory"
    assert ns_fac.spec == "spec.json"
    assert ns_fac.dry_run is True
    assert ns_fac.json is True

    ns_land = parser.parse_args(["land", "t1", "t2", "--repo", ".", "--verify-cmd", "pytest -q", "--dry-run", "--json"])
    assert ns_land.subcommand == "land"
    assert ns_land.task_ids == ["t1", "t2"]
    assert ns_land.verify_cmd == "pytest -q"
    assert ns_land.dry_run is True
    assert ns_land.json is True

    ns_lint = parser.parse_args(["lint", "--repo", ".", "--skip-version-lockstep", "--json"])
    assert ns_lint.subcommand == "lint"
    assert ns_lint.skip_version_lockstep is True
    assert ns_lint.json is True

    ns_eval = parser.parse_args(["eval-context", "--repo", ".", "--replicates", "3", "--prune-delta", "2.0", "--json"])
    assert ns_eval.subcommand == "eval-context"
    assert ns_eval.replicates == 3
    assert ns_eval.prune_delta == 2.0
    assert ns_eval.json is True

    calls: list[tuple[str, object]] = []

    fake_upgrade = types.ModuleType("upgrade_ops")
    fake_upgrade.cmd_upgrade = lambda args: (calls.append(("upgrade", args.skip_pull)), {"ok": True, "dry_run": args.dry_run})[1]

    fake_applier = types.ModuleType("patch_applier")
    fake_applier.cmd_patch_apply = lambda args: (calls.append(("patch-apply", args.patch_file)), 0)[1]

    fake_factory = types.ModuleType("patch_factory")
    fake_factory.cmd_factory = lambda args: (calls.append(("factory", args.spec)), 0)[1]
    fake_factory.cmd_land = lambda args: (calls.append(("land", list(args.task_ids))), 2)[1]

    fake_lint = types.ModuleType("bridge_lint")
    fake_lint.cmd_lint = lambda args: (calls.append(("lint", args.skip_version_lockstep)), 0)[1]

    fake_eval = types.ModuleType("eval_context_ablation")
    fake_eval.cmd_eval_context = lambda args: (calls.append(("eval-context", args.replicates)), 0)[1]

    monkeypatch.setitem(sys.modules, "upgrade_ops", fake_upgrade)
    monkeypatch.setitem(sys.modules, "patch_applier", fake_applier)
    monkeypatch.setitem(sys.modules, "patch_factory", fake_factory)
    monkeypatch.setitem(sys.modules, "bridge_lint", fake_lint)
    monkeypatch.setitem(sys.modules, "eval_context_ablation", fake_eval)

    assert bridge.main(["upgrade", "--dry-run", "--skip-pull", "--json"]) == 0
    captured_up = json.loads(capsys.readouterr().out)
    assert captured_up == {"ok": True, "dry_run": True}

    assert bridge.main(["patch-apply", "-", "--dry-run"]) == 0
    assert capsys.readouterr().out == ""

    assert bridge.main(["factory", "--spec", "spec.json", "--dry-run"]) == 0
    assert capsys.readouterr().out == ""

    assert bridge.main(["land", "t1", "t2", "--dry-run"]) == 2
    assert capsys.readouterr().out == ""

    assert bridge.main(["lint", "--skip-version-lockstep"]) == 0
    assert capsys.readouterr().out == ""

    assert bridge.main(["eval-context", "--replicates", "2"]) == 0
    assert capsys.readouterr().out == ""

    assert calls == [
        ("upgrade", True),
        ("patch-apply", "-"),
        ("factory", "spec.json"),
        ("land", ["t1", "t2"]),
        ("lint", True),
        ("eval-context", 2),
    ]


def test_v300_docs_lockstep_and_public_hygiene() -> None:
    doc_paths = [
        PLUGIN_DIR / "rules" / "AGENTS.md",
        PLUGIN_DIR / "skills" / "bridge" / "SKILL.md",
        REPO_ROOT / "skills" / "agy-gemini-bridge" / "SKILL.md",
        REPO_ROOT / "skills" / "agy-gemini-bridge" / "references" / "MANUAL.md",
        REPO_ROOT / "README.md",
        REPO_ROOT / "CHANGELOG.md",
    ]
    cjk_re = re.compile(r"[\u4e00-\u9fff]")
    host_re = re.compile(
        r"(?:/ho" + r"me/[A-Za-z0-9._-]+|/Use" + r"rs/[A-Za-z0-9._-]+|/tm" + r"p/wt-|192\.1" + r"68\.\d+\.\d+)"
    )
    for doc in doc_paths:
        text = doc.read_text(encoding="utf-8")
        assert "3.1.0" in text, f"Missing 3.1.0 in {doc}"
        assert cjk_re.search(text) is None, f"CJK character found in {doc}"
        assert host_re.search(text) is None, f"Host path/IP found in {doc}"
