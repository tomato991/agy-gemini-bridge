#!/usr/bin/env python3
"""Isolated unit tests for prompt_presets.py (agy-gemini-bridge v3.0.0)."""

from __future__ import annotations

import pytest

import prompt_presets


def test_presets_metadata_and_footer_hygiene() -> None:
    presets = prompt_presets.list_presets()
    names = [p["name"] for p in presets]
    assert names == [
        "wish-plan",
        "wish-audit",
        "wish-implement",
        "wish-debug",
        "wish-compress",
        "wish-patch",
    ]
    for item in presets:
        assert item["description"]
        assert item["default_task_type"]

    footer = prompt_presets.COMPACT_OUTPUT_FOOTER
    assert "file:line" in footer
    assert "symbol" in footer
    assert "VERIFY:" in footer
    assert len(footer.split()) <= 85


def test_apply_poteto_preset_idempotent_and_design_canvas_rule() -> None:
    base = "Audit pool_router.py for race conditions."
    once = prompt_presets.apply_poteto_preset(base, preset="wish-audit", compact=True)
    assert "[POTETO PRESET: wish-audit]" in once
    assert "End-State Wish:" in once
    assert "Anti-Job Constraints:" in once
    assert "Adversarial P0-P2 Proof:" in once
    assert "Mechanical Verification Gate:" in once
    assert prompt_presets.COMPACT_OUTPUT_FOOTER in once

    twice = prompt_presets.apply_poteto_preset(once, preset="wish-audit", compact=True)
    assert twice == once

    # design-canvas skips compact footer when preset is None
    creative = prompt_presets.apply_poteto_preset(
        "Create a minimalist geometric poster.",
        preset=None,
        compact=True,
        task_type="design-canvas",
    )
    assert prompt_presets.COMPACT_OUTPUT_FOOTER not in creative
    assert creative == "Create a minimalist geometric poster."

    # design-canvas WITH explicit preset still honors compact=True
    creative_preset = prompt_presets.apply_poteto_preset(
        "Design modular canvas pipeline.",
        preset="wish-plan",
        compact=True,
        task_type="design-canvas",
    )
    assert prompt_presets.COMPACT_OUTPUT_FOOTER in creative_preset

    # Compact footer on research prompt is idempotent
    r1 = prompt_presets.apply_poteto_preset("Explain flock.", compact=True, task_type="research")
    r2 = prompt_presets.apply_poteto_preset(r1, compact=True, task_type="research")
    assert r1 == r2
    assert r1.count("OUTPUT CONTRACT (STRICT):") == 1

    with pytest.raises(ValueError):
        prompt_presets.apply_poteto_preset("hello", preset="nonexistent-preset")


def test_strip_conversational_filler_preserves_code_blocks() -> None:
    sample = (
        "Sure! Here is the solution:\n\n"
        "```python\n"
        "# Sure! Hope this helps!\n"
        "def keep_me():\n"
        "    return 'Let me know if you have any questions.'\n"
        "```\n\n"
        "Hope this helps! Let me know if you need anything else."
    )
    cleaned, removed = prompt_presets.strip_conversational_filler(sample)
    assert removed > 0
    assert "Sure! Here is the solution:" not in cleaned
    assert "Hope this helps! Let me know" not in cleaned
    assert "# Sure! Hope this helps!" in cleaned
    assert "return 'Let me know if you have any questions.'" in cleaned

    # Pure fenced code block must remain untouched
    fenced_only = "```bash\necho 'Sure!'\n```"
    cleaned2, removed2 = prompt_presets.strip_conversational_filler(fenced_only)
    assert cleaned2 == fenced_only
    assert removed2 == 0


def test_compact_for_agy_reingest_modes_and_headings() -> None:
    head_block = "# Findings\n\n## Critical Path\n" + ("alpha " * 600)
    middle_block = (
        "\n\n```python\n# fake comment heading inside fence\nx = 1\n```\n\n"
        "## Middle Detail\n" + ("beta " * 1500)
    )
    tail_block = "\n\n## Verification\n" + ("gamma " * 350) + "\nVERIFY: pytest -q\n"
    full_text = "Certainly! Below is the audit:\n\n" + head_block + middle_block + tail_block + "\nHope this helps!"

    # Mode full returns uncompacted after filler strip
    res_full = prompt_presets.compact_for_agy_reingest(
        full_text, result_path="02_OUTBOX/task1.result.md", max_chars=6000, mode="full"
    )
    assert res_full["compacted"] is False
    assert res_full["filler_chars_removed"] > 0
    assert "# fake comment heading inside fence" not in res_full["headings"]
    assert res_full["headings"] == ["# Findings", "## Critical Path", "## Middle Detail", "## Verification"]

    # Mode structured_digest compacts large output preserving headings + head + tail + archive footer
    res_digest = prompt_presets.compact_for_agy_reingest(
        full_text,
        result_path="02_OUTBOX/task1.result.md",
        max_chars=6000,
        mode="structured_digest",
    )
    assert res_digest["compacted"] is True
    assert res_digest["saved_chars"] > 4000
    assert "[HEADINGS INDEX]" in res_digest["text"]
    assert "- ## Middle Detail" in res_digest["text"]
    assert "VERIFY: pytest -q" in res_digest["text"]
    assert "[Full output archived at 02_OUTBOX/task1.result.md]" in res_digest["text"]

    # Short output under max_chars is not compacted
    short = "# Quick\n\nAll green.\nVERIFY: pytest -q"
    res_short = prompt_presets.compact_for_agy_reingest(short, max_chars=6000)
    assert res_short["compacted"] is False
    assert res_short["text"] == short


def test_lint_evidence_output() -> None:
    good = (
        "VERDICT: PASS\n"
        "- Fixed lock release in pool_router.py:345 (`release_web_account_lease`).\n"
        "VERIFY: pytest -q test_v211_pool_router.py"
    )
    res_good = prompt_presets.lint_evidence_output(good, preset="wish-audit")
    assert res_good["has_file_line"] is True
    assert res_good["has_verify_line"] is True
    assert res_good["is_pass_verdict"] is True
    assert res_good["passed"] is True
    assert res_good["warnings"] == []

    bad = "Everything looks fine overall."
    res_bad = prompt_presets.lint_evidence_output(bad, preset="wish-audit")
    assert res_bad["has_file_line"] is False
    assert res_bad["has_verify_line"] is False
    assert res_bad["is_pass_verdict"] is False
    assert res_bad["passed"] is False
    assert len(res_bad["warnings"]) >= 2

    plan_only = "Plan: split modules.\nVERIFY: pytest -q"
    res_plan = prompt_presets.lint_evidence_output(plan_only, preset="wish-plan")
    assert res_plan["has_verify_line"] is True
    assert res_plan["passed"] is True


def test_p0_p1_filler_diff_fences_idempotency_and_compaction_bounds() -> None:
    # P0-2: leading space on unfenced unified diff lines is preserved
    diff_text = " ctx\n-old\n+new\n"
    cleaned_diff, _ = prompt_presets.strip_conversational_filler(diff_text)
    assert cleaned_diff == " ctx\n-old\n+new"

    wrapped_diff = "Sure! Here is the patch:\n\n ctx\n-old\n+new\n\nHope this helps!\n"
    cleaned_wrapped, removed_w = prompt_presets.strip_conversational_filler(wrapped_diff)
    assert removed_w > 0
    assert cleaned_wrapped == " ctx\n-old\n+new"

    # P1-9: 4-backtick outer fence is NOT closed by 3-backtick inner fence or trailing-text fence
    nested_fences = (
        "````markdown\n"
        "Sure!\n"
        "```python\n"
        "x = 1\n"
        "```\n"
        "```` not-closing\n"
        "Hope this helps!\n"
        "````"
    )
    tagged = prompt_presets._tag_fence_lines(nested_fences.splitlines())
    assert all(tagged)
    cleaned_nested, removed_nested = prompt_presets.strip_conversational_filler(nested_fences)
    assert cleaned_nested == nested_fences
    assert removed_nested == 0

    # P1-9: apply_poteto_preset anchors idempotency at start, not mid-body quote
    quoted_body = "Please audit this prompt snippet:\n\n[POTETO PRESET: wish-audit]\nEnd-State Wish:\n..."
    wrapped_q = prompt_presets.apply_poteto_preset(quoted_body, preset="wish-audit", compact=True)
    assert wrapped_q.lstrip().startswith("[POTETO PRESET: wish-audit]\n\nEnd-State Wish:")
    assert wrapped_q.count("OUTPUT CONTRACT (STRICT):") == 1
    assert prompt_presets.apply_poteto_preset(wrapped_q, preset="wish-audit", compact=True) == wrapped_q

    # P1-8: compact_for_agy_reingest enforces max_chars and balances split code fences
    code_heavy = (
        "# Code Block\n\n```python\n"
        + ("value = 42  # line\n" * 120)
        + "```\n\n## Tail\nVERIFY: pytest -q\n"
    )
    for limit in (120, 220, 400, 1200):
        res = prompt_presets.compact_for_agy_reingest(
            code_heavy,
            result_path="02_OUTBOX/t.result.md" if limit >= 220 else None,
            max_chars=limit,
            mode="structured_digest",
        )
        assert res["compacted"] is True
        assert res["compacted_chars"] <= limit
        assert res["text"].count("```") % 2 == 0
