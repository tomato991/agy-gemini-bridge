"""Wave 10 zero-step read guard, model-switch guard, 180K handoff, hook diet, and holdout tests."""
from __future__ import annotations

import importlib.util
import json
import hashlib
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


def test_legacy_zero_step_never_substitutes_unknown_native_reads(monkeypatch, tmp_path):
    _setup_env(monkeypatch, tmp_path, {})
    g = _load_guard()
    monkeypatch.setattr(g, "_is_whitelisted_path", lambda p, extra=(): False)
    big_py = tmp_path / "src_mod.py"
    lines = ["def helper_%d(x):\n    return x + %d\n" % (i, i) for i in range(520)]
    raw_txt = "".join(lines)
    big_py.write_text(raw_txt, encoding="utf-8")
    assert len(raw_txt) > 16384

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
    assert post_res == {}
    assert g.evaluate_hook("agy", "PostToolUse", post_payload) == {}

    # A second raw read is not a digest reread if no digest was consumed.
    post_payload2 = {
        "conversationId": "conv_zs_1",
        "cwd": str(tmp_path),
        "toolCall": {"id": "tc_2", "name": "read_file", "args": {"Path": str(big_py)}},
        "toolResponse": {"output": raw_txt},
    }
    post_res2 = g.evaluate_hook("agy", "PostToolUse", post_payload2)
    assert "overwriteResult" not in post_res2
    funnel_txt = (tmp_path / "telemetry" / "guard_funnel.jsonl").read_text(encoding="utf-8")
    assert "zero_step_read_overwritten" not in funnel_txt
    assert "bridge_result_consumed" not in funnel_txt
    assert "zero_step_read_reread" not in funnel_txt
    rows = [json.loads(line) for line in funnel_txt.splitlines()]
    reads = [r for r in rows if r["event"] == "read_observed"]
    assert len(reads) == 2
    assert reads[0]["read_range"] == "full"
    assert reads[0]["raw_bytes"] == len(raw_txt.encode())
    assert reads[0]["file_hash"] == g._sha256_short(str(big_py.resolve()), 12)
    assert reads[0]["artifact_content_sha256"] == hashlib.sha256(big_py.read_bytes()).hexdigest()
    assert str(big_py) not in funnel_txt and "helper_0" not in funnel_txt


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


@pytest.mark.parametrize("mode", ["advisory", "hybrid", "enforce"])
@pytest.mark.parametrize("legacy", [False, True])
def test_extreme_and_minified_route_without_block_or_replacement(monkeypatch, tmp_path, mode, legacy):
    _setup_env(monkeypatch, tmp_path, {"mode": mode, "zero_step_read_guard": legacy, "warn_once_deny": True})
    g = _load_guard()
    monkeypatch.setattr(g, "_is_whitelisted_path", lambda p, extra=(): False)
    huge_py = tmp_path / "huge.py"
    huge_py.write_text("x = 1234567890\n" * 8192, encoding="utf-8")
    assert huge_py.stat().st_size == 120 * 1024
    res_huge = g.evaluate_hook(
        "agy",
        "PreToolUse",
        {"conversationId": "conv_ext", "cwd": str(tmp_path), "toolCall": {"id": "tc_e1", "name": "read_file", "args": {"Path": str(huge_py)}}},
    )
    assert res_huge["decision"] == "allow"
    assert "large unbounded read" in json.dumps(res_huge).lower()

    min_js = tmp_path / "bundle.min.js"
    min_js.write_text(("var a=1;function f(){return a+1;}" * 100 + "\n") * 10, encoding="utf-8")
    res_min = g.evaluate_hook(
        "agy",
        "PreToolUse",
        {"conversationId": "conv_min", "cwd": str(tmp_path), "toolCall": {"id": "tc_m1", "name": "read_file", "args": {"Path": str(min_js)}}},
    )
    assert res_min["decision"] == "allow"
    assert "minified" in json.dumps(res_min).lower()
    for file, res in ((huge_py, res_huge), (min_js, res_min)):
        context = res["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "quick_outline" in context and "read_slices" in context and "<=150L" in context
        assert "bridge_run" in context and "background=True" in context
        assert not {"overwrite", "overwriteResult", "reason"} & res.keys()
        assert g.evaluate_hook("agy", "PostToolUse", {
            "conversationId": "conv_post", "cwd": str(tmp_path),
            "toolCall": {"name": "read_file", "args": {"Path": str(file)}},
            "toolResponse": {"output": file.read_text()},
        }) == {}
    funnel = (tmp_path / "telemetry" / "guard_funnel.jsonl").read_text()
    assert '"deny"' not in funnel and "zero_step_read_overwritten" not in funnel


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
    m_verbose = g._read_hint("cumulative_budget_soft", 1200, 61440, {}, "12345678-aaaa")
    m_compact = g._read_hint("cumulative_budget_soft", 1200, 61440, {"compact_hook_nudges": True}, "12345678-aaaa")
    assert len(m_compact) < len(m_verbose) * 0.65


def test_w10_9_holdout_bucketing_is_deterministic():
    g = _load_guard()
    arms = [g._resolve_wave10_arm(f"sess_{i}", 15) for i in range(200)]
    arms_again = [g._resolve_wave10_arm(f"sess_{i}", 15) for i in range(200)]
    assert arms == arms_again
    holdouts = sum(1 for a in arms if a == "control_holdout")
    assert 15 <= holdouts <= 45
    assert g._resolve_wave10_arm("sess_0", 0) == "treatment"


def test_w12_zero_step_ast_16k_threshold_and_no_false_reread_on_targeted_or_parallel_slices(monkeypatch, tmp_path):
    _, tel_dir, _ = _setup_env(monkeypatch, tmp_path, {})
    g = _load_guard()
    monkeypatch.setattr(g, "_is_whitelisted_path", lambda p, extra=(): False)

    # 1. Medium ~10.5 KiB file without cached_digest passes verbatim under default 16 KiB AST floor
    med_py = tmp_path / "medium_mod.py"
    med_txt = "".join("def med_%d(x):\n    return x + %d\n" % (i, i) for i in range(320))
    med_py.write_text(med_txt, encoding="utf-8")
    assert 9000 < len(med_txt) < 15000
    res_med = g.evaluate_hook(
        "agy",
        "PostToolUse",
        {"conversationId": "conv_w12_zs", "cwd": str(tmp_path), "toolCall": {"id": "m1", "name": "read_file", "args": {"Path": str(med_py)}}, "toolResponse": {"output": med_txt}},
    )
    assert "overwriteResult" not in res_med

    # 2. Even a Sidecar cache hit cannot replace native source.
    monkeypatch.setattr(g, "_read_cached_digest_summary", lambda *a, **kw: ("03_ARCHIVE/med.md", "Cached Web Gemini digest summary for medium_mod.py"))
    res_cached = g.evaluate_hook(
        "agy",
        "PostToolUse",
        {"conversationId": "conv_w12_zs", "cwd": str(tmp_path), "toolCall": {"id": "m2", "name": "read_file", "args": {"Path": str(med_py)}}, "toolResponse": {"output": med_txt}},
    )
    assert res_cached == {}

    # 3. Follow-up targeted <=150L slice (>8 KiB) must NOT trigger zero_step_read_reread
    monkeypatch.setattr(g, "_read_cached_digest_summary", lambda *a, **kw: (None, None))
    big_py = tmp_path / "large_mod.py"
    big_txt = "".join("def large_%d(x):\n    return x + %d\n" % (i, i) for i in range(520))
    big_py.write_text(big_txt, encoding="utf-8")
    assert len(big_txt) > 16384
    r_ow = g.evaluate_hook(
        "agy",
        "PostToolUse",
        {"conversationId": "conv_w12_zs", "cwd": str(tmp_path), "toolCall": {"id": "b1", "name": "read_file", "args": {"Path": str(big_py)}}, "toolResponse": {"output": big_txt}},
    )
    assert r_ow == {}

    narrow_out = ("x" * 100 + "\n") * 100
    assert len(narrow_out) > 8192
    g.evaluate_hook(
        "agy",
        "PostToolUse",
        {"conversationId": "conv_w12_zs", "cwd": str(tmp_path), "toolCall": {"id": "b2", "name": "read_file", "args": {"Path": str(big_py), "StartLine": 1, "EndLine": 100}}, "toolResponse": {"output": narrow_out}},
    )

    # 4. Same-turn parallel sibling slice (different byte size within <=2.5s) must NOT trigger zero_step_read_reread
    sibling_out = big_txt[:12000]
    g.evaluate_hook(
        "agy",
        "PostToolUse",
        {"conversationId": "conv_w12_zs", "cwd": str(tmp_path), "toolCall": {"id": "b3", "name": "read_file", "args": {"Path": str(big_py), "StartLine": 250, "EndLine": 550}}, "toolResponse": {"output": sibling_out}},
    )

    funnel_txt = (tel_dir / "guard_funnel.jsonl").read_text(encoding="utf-8")
    assert "zero_step_read_overwritten" not in funnel_txt
    assert "zero_step_read_reread" not in funnel_txt

    observed = [r for r in map(json.loads, funnel_txt.splitlines()) if r["event"] == "read_observed"]
    assert observed[-2]["read_range"] == {"start_line": 1, "end_line": 100}
    assert observed[-1]["read_range"] == {"start_line": 250, "end_line": 550}
