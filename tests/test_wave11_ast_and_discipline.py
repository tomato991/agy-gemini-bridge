"""Wave 11 W11-1 (AST symbol-to-line-range index + edit-file protection) and W11-4 (output discipline) tests."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
GUARD_PATH = REPO_ROOT / "plugins" / "agy-gemini-bridge" / "scripts" / "agy_guard.py"


def _load_guard():
    spec = importlib.util.spec_from_file_location("agy_guard_w11_test", GUARD_PATH)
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
        "output_discipline_guard": True,
        "compact_hook_nudges": True,
        "wave10_holdout_pct": 0,
    }
    cfg.update(cfg_updates)
    (cfg_dir / "guard.json").write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AGY_GEMINI_BRIDGE_ROOT", str(b_root))
    monkeypatch.setenv("AGY_BRIDGE_TELEMETRY_DIR", str(tel_dir))
    monkeypatch.delenv("AGY_DISABLE_BRIDGE_GUARD_HOOK", raising=False)
    monkeypatch.delenv("AGY_BRIDGE_GUARD_MODE", raising=False)


def test_w11_1_symbol_line_range_index_python_and_ts(tmp_path):
    g = _load_guard()
    py_f = tmp_path / "engine.py"
    py_f.write_text(
        "class Engine:\n"
        "    def start(self):\n"
        "        return 1\n\n"
        "    def stop(self):\n"
        "        return 0\n\n"
        "def run_loop(x):\n"
        "    return x + 1\n",
        encoding="utf-8",
    )
    idx_py = g.build_symbol_line_range_index(str(py_f))
    assert "class Engine: L1-L6" in idx_py
    assert ".start: L2-L3" in idx_py
    assert "def run_loop: L8-L9" in idx_py

    ts_f = tmp_path / "plugin.ts"
    ts_f.write_text(
        "export class Compactor {\n"
        "  run() { return 1 }\n"
        "}\n"
        "export async function compactOutput(s: string) {\n"
        "  return s.slice(0, 10)\n"
        "}\n",
        encoding="utf-8",
    )
    idx_ts = g.build_symbol_line_range_index(str(ts_f))
    assert "Compactor: L1-L3" in idx_ts
    assert "compactOutput: L4-L6" in idx_ts


def test_w11_1_post_overwrite_includes_ranges_and_respects_recent_edited_file(monkeypatch, tmp_path):
    _setup_env(monkeypatch, tmp_path, {})
    g = _load_guard()
    monkeypatch.setattr(g, "_is_whitelisted_path", lambda p, extra=(): False)
    f1 = tmp_path / "alpha.py"
    f2 = tmp_path / "beta.py"
    raw = "".join("def sym_%d(v):\n    return v + %d\n" % (i, i) for i in range(520))
    f1.write_text(raw, encoding="utf-8")
    f2.write_text(raw, encoding="utf-8")

    # f1 untouched -> PostToolUse replaces in-place with Symbol Line Ranges
    res1 = g.evaluate_hook(
        "agy",
        "PostToolUse",
        {"conversationId": "c_w11_1", "cwd": str(tmp_path), "toolCall": {"id": "t1", "name": "read_file", "args": {"Path": str(f1)}}, "toolResponse": {"output": raw}},
    )
    assert "overwriteResult" in res1
    assert "Symbol Line Ranges:" in res1["overwriteResult"]
    assert "def sym_0: L1-L2" in res1["overwriteResult"]

    # f2 edited via edit_file -> subsequent read of f2 must pass verbatim!
    g.evaluate_hook(
        "agy",
        "PostToolUse",
        {"conversationId": "c_w11_1", "cwd": str(tmp_path), "toolCall": {"id": "t2", "name": "edit_file", "args": {"Path": str(f2)}}, "toolResponse": {"output": "ok"}},
    )
    res2 = g.evaluate_hook(
        "agy",
        "PostToolUse",
        {"conversationId": "c_w11_1", "cwd": str(tmp_path), "toolCall": {"id": "t3", "name": "read_file", "args": {"Path": str(f2)}}, "toolResponse": {"output": raw}},
    )
    assert "overwriteResult" not in res2


def test_w11_4_output_discipline_emits_once_per_episode_on_routine_prompt(monkeypatch, tmp_path):
    _setup_env(monkeypatch, tmp_path, {})
    g = _load_guard()
    res1 = g.evaluate_hook(
        "agy",
        "PreInvocation",
        {"conversationId": "c_w11_od", "cwd": str(tmp_path), "lastUserInput": "check git status"},
    )
    assert "Output discipline:" in json.dumps(res1)
    # Second routine prompt in same episode does not repeat
    res2 = g.evaluate_hook(
        "agy",
        "PreInvocation",
        {"conversationId": "c_w11_od", "cwd": str(tmp_path), "lastUserInput": "run pytest"},
    )
    assert "Output discipline:" not in json.dumps(res2)
