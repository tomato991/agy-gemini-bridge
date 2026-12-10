"""Wave 10 zero-step read guard, model-switch guard, 180K handoff, hook diet, and holdout tests."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
GUARD_PATH = REPO_ROOT / "plugins" / "agy-gemini-bridge" / "scripts" / "agy_guard.py"


def _load_guard():
    spec = importlib.util.spec_from_file_location("agy_guard_w10_test", GUARD_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _setup_env(monkeypatch, tmp_path: Path, cfg_updates: dict):
    cfg_dir = tmp_path / "home" / ".config" / "agy-gemini-bridge"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cache_dir = tmp_path / "home" / ".cache" / "agy-guard"
    cache_dir.mkdir(parents=True, exist_ok=True)
    b_root = tmp_path / "bridge_work"
    b_root.mkdir(parents=True, exist_ok=True)
    tel_dir = tmp_path / "telemetry"
    tel_dir.mkdir(parents=True, exist_ok=True)
    cfg = {
        "mode": "hybrid",
        "autopilot": True,
        "zero_step_read_guard": True,
        "zero_step_extreme_deny_bytes": 122880,
        "zero_step_minified_avg_line_chars": 400,
        "context_handoff_soft_cap_tokens": 180000,
        "model_switch_guard": True,
        "compact_hook_nudges": True,
        "wave10_holdout_pct": 0,
        "sync_max_wait_s": 45.0,
    }
    cfg.update(cfg_updates)
    (cfg_dir / "guard.json").write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AGY_GEMINI_BRIDGE_ROOT", str(b_root))
    monkeypatch.setenv("AGY_BRIDGE_TELEMETRY_DIR", str(tel_dir))
    monkeypatch.delenv("AGY_DISABLE_BRIDGE_GUARD_HOOK", raising=False)
    monkeypatch.delenv("AGY_BRIDGE_GUARD_MODE", raising=False)
    return cfg_dir, tel_dir, b_root


def test_w10_7_zero_step_allows_pre_and_overwrites_post_once(monkeypatch, tmp_path):
    _setup_env(monkeypatch, tmp_path, {})
    g = _load_guard()
    monkeypatch.setattr(g, "_is_whitelisted_path", lambda p, extra=(): False)
    big_py = tmp_path / "src_mod.py"
    lines = ["def helper_%d(x):\n    return x + %d\n" % (i, i) for i in range(320)]
    raw_txt = "".join(lines)
    big_py.write_text(raw_txt, encoding="utf-8")
    assert len(raw_txt) > 10000

    pre_payload = {
        "conversationId": "conv_zs_1",
        "cwd": str(tmp_path),
        "toolCall": {"id": "tc_1", "name": "read_file", "args": {"Path": str(big_py)}},
    }
    pre_res = g.evaluate_hook("agy", "PreToolUse", pre_payload)
    assert pre_res.get("decision") == "allow"

    post_payload = {
        "conversationId": "conv_zs_1",
        "cwd": str(tmp_path),
        "toolCall": {"id": "tc_1", "name": "read_file", "args": {"Path": str(big_py)}},
        "toolResponse": {"output": raw_txt},
    }
    post_res = g.evaluate_hook("agy", "PostToolUse", post_payload)
    assert "overwriteResult" in post_res
    assert "[Digest View:" in post_res["overwriteResult"]
    assert "replaced in-place" in post_res["overwriteResult"]
    assert len(post_res["overwriteResult"]) < len(raw_txt)

    # Second read of same file passes verbatim (1-shot digest safety) and logs zero_step_read_reread
    post_payload2 = {
        "conversationId": "conv_zs_1",
        "cwd": str(tmp_path),
        "toolCall": {"id": "tc_2", "name": "read_file", "args": {"Path": str(big_py)}},
        "toolResponse": {"output": raw_txt},
    }
    post_res2 = g.evaluate_hook("agy", "PostToolUse", post_payload2)
    assert "overwriteResult" not in post_res2
    funnel_txt = (tmp_path / "telemetry" / "guard_funnel.jsonl").read_text(encoding="utf-8")
    assert "zero_step_read_overwritten" in funnel_txt
    assert "zero_step_read_reread" in funnel_txt


def test_w10_6_suppresses_180k_handoff_mid_edit_unless_emergency(monkeypatch, tmp_path):
    _setup_env(monkeypatch, tmp_path, {})
    g = _load_guard()
    tx = tmp_path / "tx_edit.jsonl"
    tx.write_text(
        json.dumps({"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-xhigh", "input_tokens": 5000, "cache_read_tokens": 182000}) + "\n",
        encoding="utf-8",
    )
    res_mid = g.evaluate_hook(
        "agy",
        "PreInvocation",
        {"conversationId": "conv_edit_ctx", "cwd": str(tmp_path), "transcriptPath": str(tx), "lastUserInput": "please edit and fix the bug in line 42"},
    )
    assert "hand off" not in json.dumps(res_mid).lower()

    # Emergency >=240K still alerts even during edit
    with tx.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-xhigh", "input_tokens": 5000, "cache_read_tokens": 245000}) + "\n")
    res_emg = g.evaluate_hook(
        "agy",
        "PreInvocation",
        {"conversationId": "conv_edit_ctx", "cwd": str(tmp_path), "transcriptPath": str(tx), "lastUserInput": "please edit line 45"},
    )
    assert "250K" in json.dumps(res_emg)


def test_w10_7_edit_intent_and_narrow_slice_pass_verbatim(monkeypatch, tmp_path):
    _setup_env(monkeypatch, tmp_path, {})
    g = _load_guard()
    monkeypatch.setattr(g, "_is_whitelisted_path", lambda p, extra=(): False)
    big_py = tmp_path / "edit_target.py"
    raw_txt = "".join("def fn_%d(a):\n    return a * %d\n" % (i, i) for i in range(320))
    big_py.write_text(raw_txt, encoding="utf-8")

    # Narrow <=150L slice must never be overwritten
    narrow_post = {
        "conversationId": "conv_narrow",
        "cwd": str(tmp_path),
        "toolCall": {
            "id": "tc_n1",
            "name": "read_file",
            "args": {"Path": str(big_py), "StartLine": 1, "EndLine": 120},
        },
        "toolResponse": {"output": raw_txt},
    }
    assert "overwriteResult" not in g.evaluate_hook("agy", "PostToolUse", narrow_post)

    # Mutation intent prompt sets mutation_intent_active -> wide read passes verbatim
    g.evaluate_hook(
        "agy",
        "PreInvocation",
        {"conversationId": "conv_mut", "cwd": str(tmp_path), "lastUserInput": "please edit and fix edit_target.py"},
    )
    mut_post = {
        "conversationId": "conv_mut",
        "cwd": str(tmp_path),
        "toolCall": {"id": "tc_m1", "name": "read_file", "args": {"Path": str(big_py)}},
        "toolResponse": {"output": raw_txt},
    }
    assert "overwriteResult" not in g.evaluate_hook("agy", "PostToolUse", mut_post)


def test_w10_7_extreme_and_minified_still_hard_deny(monkeypatch, tmp_path):
    _setup_env(monkeypatch, tmp_path, {"zero_step_extreme_deny_bytes": 40000})
    g = _load_guard()
    monkeypatch.setattr(g, "_is_whitelisted_path", lambda p, extra=(): False)
    huge_py = tmp_path / "huge.py"
    huge_py.write_text("x = 1234567890\n" * 3500, encoding="utf-8")
    res_huge = g.evaluate_hook(
        "agy",
        "PreToolUse",
        {"conversationId": "conv_ext", "cwd": str(tmp_path), "toolCall": {"id": "tc_e1", "name": "read_file", "args": {"Path": str(huge_py)}}},
    )
    assert res_huge.get("decision") == "deny"
    assert "Extreme unbounded read" in res_huge.get("reason", "")

    min_js = tmp_path / "bundle.min.js"
    min_js.write_text(("var a=1;function f(){return a+1;}" * 100 + "\n") * 10, encoding="utf-8")
    res_min = g.evaluate_hook(
        "agy",
        "PreToolUse",
        {"conversationId": "conv_min", "cwd": str(tmp_path), "toolCall": {"id": "tc_m1", "name": "read_file", "args": {"Path": str(min_js)}}},
    )
    assert res_min.get("decision") == "deny"
    assert "minified" in res_min.get("reason", "").lower()


def test_w10_5_model_switch_and_w10_6_180k_handoff_and_w10_8_compact_nudge(monkeypatch, tmp_path):
    _, tel_dir, _ = _setup_env(monkeypatch, tmp_path, {})
    g = _load_guard()

    # Build fake transcript showing 185K context & model switch medium -> xhigh
    tx = tmp_path / "transcript.jsonl"
    tx.write_text(
        json.dumps({"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-medium", "input_tokens": 5000, "cache_read_tokens": 180000}) + "\n",
        encoding="utf-8",
    )
    res1 = g.evaluate_hook(
        "agy",
        "PreInvocation",
        {"conversationId": "conv_sw", "cwd": str(tmp_path), "transcriptPath": str(tx), "lastUserInput": "explain status"},
    )
    injected1 = json.dumps(res1)
    assert "185K" in injected1
    assert ">=180K" in injected1
    assert "not mid-edit" in injected1

    # Switch thinking level to xhigh -> triggers mid_session_model_switch warning
    with tx.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-xhigh", "input_tokens": 5000, "cache_read_tokens": 182000}) + "\n")
    res2 = g.evaluate_hook(
        "agy",
        "PreInvocation",
        {"conversationId": "conv_sw", "cwd": str(tmp_path), "transcriptPath": str(tx), "lastUserInput": "next step"},
    )
    injected2 = json.dumps(res2)
    assert "Model/thinking switch" in injected2
    assert "gemini-4-neon-medium -> gemini-4-neon-xhigh" in injected2

    # W10-8 compact nudge is significantly shorter than legacy verbose nudge
    st = g._normalize_state({}, "agy")
    cfg_v = {"cum_lines_hard": 2000, "compact_hook_nudges": False}
    cfg_c = {"cum_lines_hard": 2000, "compact_hook_nudges": True}
    m_verbose = g._pre_nudge_msg("warn_soft", 1, 2, 1200, 61440, cfg_v, "12345678-aaaa", "cum", st, [], str(tmp_path))
    m_compact = g._pre_nudge_msg("warn_soft", 1, 2, 1200, 61440, cfg_c, "12345678-aaaa", "cum", st, [], str(tmp_path))
    assert len(m_compact) < len(m_verbose) * 0.65


def test_w10_9_holdout_bucketing_is_deterministic():
    g = _load_guard()
    arms = [g._resolve_wave10_arm(f"sess_{i}", 15) for i in range(200)]
    arms_again = [g._resolve_wave10_arm(f"sess_{i}", 15) for i in range(200)]
    assert arms == arms_again
    holdouts = sum(1 for a in arms if a == "control_holdout")
    assert 15 <= holdouts <= 45
    assert g._resolve_wave10_arm("sess_0", 0) == "treatment"
