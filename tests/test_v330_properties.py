#!/usr/bin/env python3
"""Deterministic property-based (P1..P18) and Swarm-Bridge (S1..S6, INV-1..9) tests for v3.3.0."""
from __future__ import annotations

import concurrent.futures
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import random
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "plugins" / "agy-gemini-bridge" / "scripts"
for _p in (REPO_ROOT, SCRIPTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import _bridge_util  # noqa: E402
import agy_guard  # noqa: E402
import analytics  # noqa: E402
import autopilot  # noqa: E402
import bridge  # noqa: E402
import bridge_lint  # noqa: E402
import fast_cli  # noqa: E402
import gemini_dom_js  # noqa: E402
import mcp_server  # noqa: E402
import mcp_shim  # noqa: E402
import network_profile  # noqa: E402
import pool_router  # noqa: E402
import relay_daemon  # noqa: E402
import sanitizer  # noqa: E402
import upgrade_ops  # noqa: E402
import usage_report  # noqa: E402
import web_relay  # noqa: E402


def _node_bin() -> str:
    nb = shutil.which("node")
    assert nb, "node binary is required for differential JS property tests"
    return nb


def _clear_analytics_caches() -> None:
    for bucket in analytics._CACHES.values():
        bucket.clear()


# ---------------------------------------------------------------------------
# P1..P18: Deterministic Bug-to-Property Tests (seeded random.Random)
# ---------------------------------------------------------------------------


def test_p1_snapshot_excluded_dirs_monotonicity(tmp_path: Path) -> None:
    """P1: SNAPSHOT_EXCLUDED_DIRS exclusion holds across arbitrary nested paths."""
    rng = random.Random(33001)
    excl_dirs = sorted(bridge.SNAPSHOT_EXCLUDED_DIRS)
    assert {"bridge_work", "telemetry", ".git", "node_modules", "__pycache__"}.issubset(
        set(excl_dirs)
    )
    safe_segs = ["src", "pkg", "core", "utils", "handlers", "api", "v3"]
    safe_files = ["main.py", "helper.ts", "readme.md", "spec.json", "worker.py"]

    for i in range(200):
        pre = [rng.choice(safe_segs) for _ in range(rng.randint(0, 3))]
        post = [rng.choice(safe_segs) for _ in range(rng.randint(0, 3))]
        ex = rng.choice(excl_dirs)
        fname = rng.choice(safe_files)
        rel = "/".join([*pre, ex, *post, fname])
        if i % 3 == 0:
            rel = "./" + rel
        if i % 5 == 0:
            rel = rel.replace("/", "\\")
        flagged, reason = bridge._is_snapshot_noise_rel_path(rel)
        assert flagged is True, f"Expected exclusion for {rel!r}"
        assert "excluded_dir:" in reason

        clean_rel = "/".join([*(rng.choice(safe_segs) for _ in range(rng.randint(1, 4))), f"f{i}.py"])
        c_flag, c_reason = bridge._is_snapshot_noise_rel_path(clean_rel)
        assert c_flag is False and c_reason == "", f"Unexpected noise flag for {clean_rel!r}"

    # Verify _build_project_snapshot never leaks bytes from excluded dirs
    proj = tmp_path / "proj"
    snaps = tmp_path / "snaps"
    (proj / "src").mkdir(parents=True)
    (proj / "src" / "keep_me.py").write_text("KEEP_MARKER = 1\n", encoding="utf-8")
    for d in ("bridge_work", "telemetry", ".git", "node_modules", "__pycache__"):
        (proj / d).mkdir(parents=True)
        (proj / d / "secret_noise.py").write_text(f"SECRET_LEAK_{d.upper()} = 999\n", encoding="utf-8")
    res = bridge._build_project_snapshot(project_dir=proj, snapshots_root=snaps)
    bundle_txt = res.snapshot_md_path.read_text(encoding="utf-8")
    assert "KEEP_MARKER = 1" in bundle_txt
    for d in ("bridge_work", "telemetry", ".git", "node_modules", "__pycache__"):
        assert f"SECRET_LEAK_{d.upper()}" not in bundle_txt


def test_p2_crash_safe_truncated_job_json_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """P2: Truncating a job JSON at every prefix 0..len-1 never raises or returns partial data."""
    monkeypatch.setenv("AGY_BRIDGE_JOBS_DIR", str(tmp_path / "jobs"))
    monkeypatch.setattr(autopilot.time, "sleep", lambda _s: None)
    jdir = autopilot.jobs_dir()
    jdir.mkdir(parents=True, exist_ok=True)

    sample = {
        "job_id": "job_p2_test_001",
        "status": "running",
        "pid": os.getpid(),
        "created_at_ts": time.time(),
        "title": "Unicode \u4e2d\u6587 job",
        "nested": {"tags": ["a", "b"], "counts": [1, 2, 3]},
    }
    raw = json.dumps(sample, ensure_ascii=False, indent=2)
    trunc_path = jdir / "job_p2_trunc.json"

    for cut in range(len(raw)):
        trunc_path.write_text(raw[:cut], encoding="utf-8")
        assert autopilot._read_job_file(trunc_path) is None, f"Prefix cut {cut} returned non-None"

    valid_path = jdir / "job_p2_valid.json"
    valid_path.write_text(raw, encoding="utf-8")
    loaded = autopilot._read_job_file(valid_path)
    assert isinstance(loaded, dict) and loaded["job_id"] == "job_p2_test_001"

    # list_jobs ignores truncated/0-byte files alongside valid ones
    (jdir / "job_p2_empty.json").write_text("", encoding="utf-8")
    trunc_path.write_text(raw[: max(1, len(raw) // 2)], encoding="utf-8")
    listed = autopilot.list_jobs(limit=10)
    assert [j["job_id"] for j in listed] == ["job_p2_test_001"]


def test_p3_bounded_clipboard_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """P3: Hanging xclip subprocess times out cleanly without leaking pipes or blocking."""
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setattr(bridge.shutil, "which", lambda cmd: "/usr/bin/xclip" if cmd == "xclip" else None)

    seen_calls: List[Dict[str, Any]] = []

    def _hanging_run(cmd: List[str], **kwargs: Any) -> Any:
        seen_calls.append({"cmd": list(cmd), **kwargs})
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 3))

    monkeypatch.setattr(bridge.subprocess, "run", _hanging_run)
    t0 = time.monotonic()
    ok, detail = bridge._try_copy_clipboard("payload text")
    dt = time.monotonic() - t0
    assert ok is False and detail == "clipboard_tool_unavailable"
    assert dt < 1.0
    assert len(seen_calls) == 1
    assert seen_calls[0]["timeout"] == 3
    assert seen_calls[0]["stdout"] is subprocess.DEVNULL
    assert seen_calls[0]["stderr"] is subprocess.DEVNULL

    with mock.patch.object(bridge._mod("web_relay"), "detect_display_env", return_value={"DISPLAY": ":0"}):
        with pytest.raises(bridge.BridgeError, match="Failed to read clipboard"):
            bridge._read_clipboard()


def test_p4_unknown_mcp_tool_and_error_surface() -> None:
    """P4: Unknown MCP tools list all 4 registered tools; tool exceptions emit isError=True."""
    expected_tools = ["autopilot", "run", "jobs", "usage"]
    assert [t["name"] for t in mcp_server.TOOL_DEFINITIONS] == expected_tools

    rng = random.Random(33004)
    probes = ["bridge_autopilot", "bridge_run", "bridge_jobs", "bridge_usage"]
    for i in range(40):
        probes.append("unknown_" + "".join(rng.choice("abcdef0123456789_") for _ in range(8)))

    for idx, tname in enumerate(probes):
        resp = mcp_server.handle_jsonrpc_message({
            "jsonrpc": "2.0",
            "id": 1000 + idx,
            "method": "tools/call",
            "params": {"name": tname, "arguments": {}},
        })
        assert resp is not None and "error" in resp
        assert resp["error"]["code"] == -32602
        msg = resp["error"]["message"]
        for reg in expected_tools:
            assert reg in msg

    # Registered tool failure returns MCP result with isError=True
    err_resp = mcp_server.handle_jsonrpc_message({
        "jsonrpc": "2.0",
        "id": 2001,
        "method": "tools/call",
        "params": {"name": "jobs", "arguments": {"action": "status", "job_id": "../bad"}},
    })
    assert err_resp is not None and err_resp["result"]["isError"] is True

    # Auth/billing error eligibility check
    elig_auth, tag_auth = bridge._is_failover_eligible_error(web_relay.WebRelayAuthError("signin_required"))
    assert elig_auth is True and tag_auth == "auth_missing"
    # Disabled HTTP API never enters cascade
    plan = pool_router.select_execution_plan(
        prompt="hello",
        task_type="research",
        cfg={"api_pool_enabled": False, "model_cascade_enabled": True},
        allow_live_probe=False,
    )
    assert all(fb.pool != "http-api" for fb in (plan.primary, *plan.fallbacks))


def test_p5_scoped_dom_composer_root_and_send_stop_via_node() -> None:
    """P5: Across 200 random DOM trees, resolveComposerRoot & Send/Stop never cross barriers or pick sidebar."""
    node_script = r"""
const fs = require("fs");
const fnSrc = JSON.parse(fs.readFileSync(0, "utf8")).fnSrc;

// Deterministic PRNG (Mulberry32)
function makeRng(seed) {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6D2B79F5) >>> 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

function makeDoc(rootSpec) {
  const all = [];
  function build(spec, parent) {
    const el = {
      nodeType: 1,
      tagName: (spec.tag || "div").toUpperCase(),
      id: spec.id || "",
      attrs: Object.assign({}, spec.attrs || {}),
      style: Object.assign({}, spec.style || {}),
      _cs: Object.assign({ display: "block", visibility: "visible", opacity: "1", pointerEvents: "auto" }, spec.cs || {}),
      rect: spec.rect || { width: 100, height: 32 },
      disabled: Boolean(spec.disabled),
      hidden: Boolean(spec.hidden),
      isConnected: true,
      parentElement: parent || null,
      children: [],
      innerText: spec.innerText || "",
      textContent: spec.innerText || "",
      classList: {
        _s: new Set(spec.classes || []),
        contains(c) { return this._s.has(c); },
      },
      getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; },
      hasAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k); },
      getBoundingClientRect() { return this.rect; },
      click() { this.clicked = (this.clicked || 0) + 1; },
      matches(sel) {
        return sel.split(",").map(s => s.trim()).filter(Boolean).some(part => {
          const tag = this.tagName.toLowerCase();
          if (part === tag) return true;
          if (part === 'button' || part === '[role="button"]') return tag === 'button' || this.getAttribute('role') === 'button';
          if (part === '[role="main"]') return this.getAttribute('role') === 'main';
          if (part === '[data-test-id="input-area"]') return this.getAttribute('data-test-id') === 'input-area';
          if (part === '[data-test-id="send-button"]') return this.getAttribute('data-test-id') === 'send-button';
          if (part === '[data-test-id="stop-button"]') return this.getAttribute('data-test-id') === 'stop-button';
          if (part === 'button.send-button') return tag === 'button' && this.classList.contains('send-button');
          if (part === '.stop-generating-button') return this.classList.contains('stop-generating-button');
          if (part === '.input-area-container') return this.classList.contains('input-area-container');
          if (part === '.input-area') return this.classList.contains('input-area');
          if (part === '.text-input-field') return this.classList.contains('text-input-field');
          if (part === '.cdk-visually-hidden') return this.classList.contains('cdk-visually-hidden');
          if (part === '[class*="sidebar"]') return Array.from(this.classList._s).some(c => c.includes('sidebar'));
          if (part === '[data-test-id="sidenav"]') return this.getAttribute('data-test-id') === 'sidenav';
          if (part === '.sidenav-with-history-container') return this.classList.contains('sidenav-with-history-container');
          if (part === 'rich-textarea [contenteditable="true"]') return tag === 'div' && this.getAttribute('contenteditable') === 'true' && this.parentElement && this.parentElement.tagName === 'RICH-TEXTAREA';
          if (part === 'div[contenteditable="true"][role="textbox"]') return tag === 'div' && this.getAttribute('contenteditable') === 'true' && this.getAttribute('role') === 'textbox';
          return false;
        });
      },
      closest(sel) {
        for (let c = this; c; c = c.parentElement) if (c.matches(sel)) return c;
        return null;
      },
      querySelectorAll(sel) {
        const res = [];
        const visit = (n) => {
          for (const ch of n.children) {
            if (ch.matches(sel)) res.push(ch);
            visit(ch);
          }
        };
        visit(this);
        return res;
      },
      querySelector(sel) { const a = this.querySelectorAll(sel); return a.length ? a[0] : null; },
    };
    all.push(el);
    for (const c of (spec.children || [])) el.children.push(build(c, el));
    return el;
  }
  const body = build(rootSpec, null);
  return {
    querySelectorAll(sel) { return body.querySelectorAll(sel); },
    querySelector(sel) { return body.querySelector(sel); },
  };
}

const rng = makeRng(33005);
const SIDEBAR_TAGS = ["bard-sidenav", "mat-sidenav", "nav", "aside", "conversation-list"];
const BARRIER_TAGS = ["main", "chat-window", "mat-sidenav"];
const COMPOSER_TAGS = ["input-area-v2", "form"];

for (let i = 0; i < 200; i += 1) {
  const depth = 1 + Math.floor(rng() * 8);
  const useComposerContainer = rng() > 0.25;
  const wantStop = rng() > 0.5;
  const barrierTag = BARRIER_TAGS[Math.floor(rng() * BARRIER_TAGS.length)];
  const sideTag = SIDEBAR_TAGS[Math.floor(rng() * SIDEBAR_TAGS.length)];

  // Build editor subtree nested at depth 1..8
  let inner = {
    tag: "div",
    id: "composer_box",
    children: [
      { tag: "rich-textarea", children: [{ tag: "div", id: "active_ed", attrs: { contenteditable: "true", role: "textbox" }, innerText: "hello" }] },
      wantStop
        ? { tag: "button", id: "real_stop", attrs: { "data-test-id": "stop-button", "aria-label": "Stop generating" } }
        : { tag: "button", id: "real_send", classes: ["send-button"], attrs: { "data-test-id": "send-button", "aria-label": "Send message" } }
    ]
  };
  if (useComposerContainer) {
    inner = { tag: COMPOSER_TAGS[i % 2], id: "comp_root", children: [inner] };
  }
  for (let d = 0; d < depth; d += 1) {
    inner = { tag: "div", id: "wrap_" + d, children: [inner] };
  }
  const tree = {
    tag: "body",
    children: [
      {
        tag: sideTag,
        id: "sidebar_root",
        children: [
          { tag: "button", id: "decoy_send", classes: ["send-button"], attrs: { "data-test-id": "send-button", "aria-label": "Send" } },
          { tag: "button", id: "decoy_stop", attrs: { "data-test-id": "stop-button", "aria-label": "Stop" } },
        ]
      },
      {
        tag: barrierTag === "mat-sidenav" ? "div" : barrierTag,
        id: "barrier_root",
        classes: barrierTag === "mat-sidenav" ? [] : [],
        attrs: barrierTag === "mat-sidenav" ? { role: "main" } : {},
        children: [
          { tag: "model-response", id: "turn_0", innerText: "prior turn" },
          { tag: "mat-sidenav-content", id: "sidenav_content", children: [inner] }
        ]
      }
    ]
  };
  global.document = makeDoc(tree);
  global.getComputedStyle = (el) => el._cs;
  const api = eval("(" + fnSrc + ")")();
  const ed = api.findActiveEditor();
  if (!ed || ed.id !== "active_ed") throw new Error("Case " + i + ": active editor missed");
  const root = api.resolveComposerRoot(ed);
  if (depth >= 10 && useComposerContainer) continue;
  if (!root) throw new Error("Case " + i + ": null composer root at depth " + depth);
  const rTag = root.tagName.toLowerCase();
  if (["body", "html", "main", "chat-window", "nav", "aside", "bard-sidenav", "mat-sidenav"].includes(rTag)) {
    throw new Error("Case " + i + ": crossed barrier into " + rTag);
  }
  if (root.querySelector("model-response, user-query")) {
    throw new Error("Case " + i + ": root contains model-response");
  }
  const sendBtn = api.findSendButton(root);
  const stopBtn = api.findStopButton(root);
  if (sendBtn && sendBtn.id === "decoy_send") throw new Error("Case " + i + ": picked sidebar decoy send");
  if (stopBtn && stopBtn.id === "decoy_stop") throw new Error("Case " + i + ": picked sidebar decoy stop");
  if (wantStop && (!stopBtn || stopBtn.id !== "real_stop")) throw new Error("Case " + i + ": missed real_stop");
  if (!wantStop && (!sendBtn || sendBtn.id !== "real_send")) throw new Error("Case " + i + ": missed real_send");
}
console.log(JSON.stringify({ ok: true, cases: 200 }));
"""
    proc = subprocess.run(
        [_node_bin(), "-e", node_script],
        input=json.dumps({"fnSrc": gemini_dom_js.COMPOSER_CONTROLS_JS}),
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert json.loads(proc.stdout.strip()) == {"ok": True, "cases": 200}


def test_p6_model_matches_label_determinism() -> None:
    """P6: _model_matches_label matches exact before word-boundary, rejects 'proton' for 'pro', preserves explicit model."""
    rng = random.Random(33006)
    models = ["4 Neon", "4 Carbon", "4 Hydrogen", "Pro", "Thinking", "Fast"]
    bad_lookalikes = {
        "Pro": ["proton", "proactive", "profile", "proxy", "4 Proton"],
        "Fast": ["fasten", "steadfast", "breakfast"],
        "Neon": ["neonate", "neonatal"],
        "Carbon": ["carbonate", "hydrocarbon"],
        "Hydrogen": ["hydrogenate", "dehydrogenase"],
        "Thinking": ["unthinking", "rethinking"],
    }
    for m in models:
        bare = m.replace("4 ", "")
        assert web_relay._model_matches_label(m, m) is True
        assert web_relay._model_matches_label(f"Gemini {m} (Experimental)", m) is True
        assert web_relay._model_matches_label(f"  {bare.upper()}  ", m, allow_bare=True) is True
        assert web_relay._model_matches_label(f"  {bare}  ", m, allow_bare=False) is (not m.startswith("4 "))
        for look in bad_lookalikes[bare]:
            assert web_relay._model_matches_label(look, m) is False, f"{look!r} falsely matched {m!r}"

    for _ in range(150):
        m = rng.choice(models)
        other = rng.choice([x for x in models if x != m])
        noise = rng.choice(["", " (Beta)", " - High", "\nUpdated"])
        assert web_relay._model_matches_label(f"{m}{noise}", m) is True
        assert web_relay._model_matches_label(f"{other}{noise}", m) is False

    # select_model never overwrites explicit model when pill displays "auto" / "default" or CJK auto pills
    for auto_pill in ("auto", "default", "\u81ea\u52a8", "\u81ea\u52d5"):
        class _AutoPillTransport(web_relay._BaseTransport):
            is_playwright = False
            def find_mode_switcher(self): return True, "4 Hydrogen"
            def open_mode_menu(self, _sw): return True
            def poll_menu_items(self, _w, primary_hint=""): return [(None, "4 Neon", False), (None, "4 Hydrogen", False)]
            def click_model_candidate(self, _items, cand): return cand == "4 Neon"
            def read_mode_label(self, _sw): return auto_pill
            def select_thinking(self, _sw, _cands): return True
            def escape(self): pass
            def sleep(self, _sec): pass

        idx, sel_m, fb, _ = web_relay.GeminiRelayDriver(_AutoPillTransport()).select_model(["4 Neon", "4 Hydrogen"], thinking="XHigh")
        assert (idx, sel_m, fb) == (0, "4 Neon", False)


def test_p7_predispatch_safety_conservation() -> None:
    """P7: Prompts mixing everyday triggers with mutation verbs or local paths are 100% unsafe across guard & autopilot."""
    rng = random.Random(33007)
    everyday = [
        "Explain how caching works",
        "Compare TCP vs UDP",
        "Summarize the tradeoffs of event sourcing",
        "What is the difference between mutex and semaphore",
    ]
    mutations = [
        "edit", "fix", "patch", "delete", "rm  -rf", "refactor", "rewrite",
        "\u4fee\u6539", "\u5220\u9664", "\u91cd\u6784", "\u7f16\u8f91", "\u4fee\u590d",
    ]
    local_refs = [
        "./bridge.py", "plugins/agy-gemini-bridge/scripts/agy_guard.py",
        "src/worker.ts", "/tmp/data.json", "this repo", "our codebase", "this project",
    ]
    targets = ["the file", "this module", "the code", "the function", "the bug", "the repo"]
    for i in range(200):
        base = rng.choice(everyday)
        if i % 2 == 0:
            prompt = f"{base} and {rng.choice(mutations)} {rng.choice(targets)}"
        else:
            prompt = f"{base} for {rng.choice(local_refs)}"

        ok_common, r_common = _bridge_util.is_safe_for_background_predispatch_common(prompt, tier="everyday")
        ok_ap, r_ap = autopilot.is_safe_for_background_predispatch(
            prompt, tier="everyday", browser_policy="warm-pool", daemon_alive=True
        )
        ok_guard, r_guard = agy_guard._check_bg_safety(prompt, _bridge_util.normalize_ws_lower(prompt), 4000)
        assert ok_common is False, f"common failed on {prompt!r}"
        assert ok_ap is False, f"autopilot failed on {prompt!r}"
        assert ok_guard is False, f"guard failed on {prompt!r}"
        assert r_common == r_ap == r_guard


def test_p8_http_402_cooldown_and_key_rotation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """P8: HTTP 402/billing errors trip cooldown and clear immediately upon API key rotation."""
    state_file = tmp_path / "billing_state.json"
    monkeypatch.setenv("AGY_BRIDGE_HTTP_API_STATE", str(state_file))
    cfg = {"api_pool_enabled": True, "api_pool_key_env": "AGY_TEST_API_KEY", "api_pool_billing_cooldown_seconds": 3600}

    assert pool_router.is_http_api_billing_error(402, "") is True
    assert pool_router.is_http_api_billing_error(500, "HTTP API error 402: billing disabled") is True
    assert pool_router.is_http_api_billing_error(400, '{"error":{"code":402}}') is True
    assert pool_router.is_http_api_billing_error(429, "rate limit exceeded") is False

    key_a = "sk-test-alpha-1111222233334444"
    key_b = "sk-test-beta-9999888877776666"
    monkeypatch.setenv("AGY_TEST_API_KEY", key_a)

    pool_router.trip_http_api_billing_cooldown(cfg, api_key=key_a, detail="prepayment credits are depleted", status_code=402)
    blocked, rem, until = pool_router.get_http_api_billing_cooldown(cfg, api_key=key_a)
    assert blocked is True and rem > 0 and until > time.time()
    avail_a, info_a = pool_router.check_http_api_available(cfg)
    assert avail_a is False and "billing_cooldown_402" in info_a["reason"]

    # Rotate key -> immediate reset
    monkeypatch.setenv("AGY_TEST_API_KEY", key_b)
    blocked_b, rem_b, _ = pool_router.get_http_api_billing_cooldown(cfg, api_key=key_b)
    assert (blocked_b, rem_b) == (False, 0.0)
    avail_b, info_b = pool_router.check_http_api_available(cfg)
    assert avail_b is True and info_b["reason"] == "ready"


def test_p9_safe_uds_sock_path_bound_and_collision_free() -> None:
    """P9: safe_uds_sock_path stays <= 103 UTF-8 bytes (< 104) with 0 collisions across 250 random inputs."""
    rng = random.Random(33009)
    alphabet = "abcdefghijklmnopqrstuvwxyz0123456789_-/\u4e2d\u6587 "
    seen_util, seen_shim = set(), set()

    for i in range(250):
        rt_dir = "/tmp/" + "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 220)))
        epoch_id = f"ep-{i}-" + "".join(rng.choice("abcdef0123456789!@#\u6d4b") for _ in range(rng.randint(1, 32)))
        p_util = _bridge_util.safe_uds_sock_path(rt_dir, epoch_id)
        p_shim = mcp_shim.safe_uds_sock_path(Path(rt_dir), epoch_id)
        assert len(str(p_util).encode("utf-8")) <= 103
        assert len(str(p_shim).encode("utf-8")) <= 103
        assert p_util.name == p_shim.name
        seen_util.add(p_util.name)
        seen_shim.add(p_shim.name)

    assert len(seen_util) == 250
    assert len(seen_shim) == 250


def test_p10_arbitrary_chunked_uds_framing_roundtrip() -> None:
    """P10: Splitting UDS frames into random 1..7-byte recv chunks preserves exact JSON roundtrip."""
    rng = random.Random(33010)

    class _ChunkedSock:
        def __init__(self, sock: socket.socket) -> None:
            self._sock = sock
        def recv(self, n: int) -> bytes:
            return self._sock.recv(min(n, rng.randint(1, 7)))

    s_w, s_r = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        chunked_r = _ChunkedSock(s_r)
        for i in range(50):
            payload = {
                "jsonrpc": "2.0",
                "id": i,
                "cjk": "\u4e2d\u6587\u6d4b\u8bd5",
                "emoji": "\U0001f680\U0001f9ea",
                "items": [rng.randint(-1000, 1000) for _ in range(rng.randint(1, 8))],
            }
            _bridge_util.uds_write_frame(s_w, payload)
            decoded = _bridge_util.uds_read_frame(chunked_r)
            assert decoded == payload
    finally:
        s_w.close()
        s_r.close()


def test_p11_utf16_surrogate_pair_length_exactness() -> None:
    """P11: utf16_len matches len(s.encode('utf-16-le')) // 2 across BMP, CJK, and astral code points."""
    rng = random.Random(33011)
    pool_chars = [
        "a", "Z", "\n", " ", "\u00e9", "\u2603", "\u4e2d", "\u6587",
        "\U0001f680", "\U0001d11e", "\U0001f9ea", "\U00020000", "\U0010ffff",
    ]
    assert network_profile.utf16_len("") == 0
    assert network_profile.utf16_len("\U0001f680") == 2
    assert network_profile.utf16_len("\u4e2d") == 1

    for _ in range(200):
        s = "".join(rng.choice(pool_chars) for _ in range(rng.randint(0, 64)))
        assert network_profile.utf16_len(s) == len(s.encode("utf-16-le")) // 2


def test_p12_stream_settle_tracker_py_js_differential_parity() -> None:
    """P12: Python StreamSettleTracker and JS STREAM_SETTLE_TRACKER_JS agree across 200 randomized traces."""
    rng = random.Random(33012)
    texts = [
        "",
        "SVG",
        "Code",
        "Show thinking",
        "Show thinking\n\nAnswer alpha",
        "Hide thinking\n\nAnswer alpha",
        "Answer alpha",
        "Intro\n```python\nx = 1",
        "Intro\n```python\nx = 1\n```\nDone.",
        "Stream growth step 1 with more details",
    ]
    traces: List[List[Dict[str, Any]]] = []
    for _ in range(200):
        t_ms = 1000
        steps: List[Dict[str, Any]] = []
        txt_idx = 0
        cnt = 1
        for s_idx in range(rng.randint(5, 10)):
            t_ms += rng.choice([300, 800, 1200, 2500, 4500])
            if s_idx == 1 or rng.random() < 0.3:
                cnt = 2
            if rng.random() < 0.45 and txt_idx < len(texts) - 1:
                txt_idx = rng.randint(0, len(texts) - 1)
            stop_active = rng.random() < 0.25 if s_idx < 4 else False
            has_spin = rng.random() < 0.15 if s_idx < 4 else False
            steps.append({
                "now": t_ms,
                "text": texts[txt_idx],
                "count": cnt,
                "stopActive": stop_active,
                "hasSpinner": has_spin,
            })
        traces.append(steps)

    js_driver = r"""
const fs = require("fs");
const payload = JSON.parse(fs.readFileSync(0, "utf8"));
const mod = eval("(" + payload.jsSrc + ")")();
const out = payload.traces.map(steps => {
  const tr = mod.createStreamSettleTracker({ baselineCount: 1, minStableHits: 3, minStableSpanMs: 2000, fenceStallSpanMs: 8000 });
  return steps.map(s => {
    const r = tr.update(s);
    return {
      ack: Boolean(r.ack),
      settled: Boolean(r.settled),
      stableHits: r.stableHits,
      hasContent: Boolean(r.hasContent),
      possibleTruncation: Boolean(r.possibleTruncation),
      stallRecovered: r.stallRecovered,
      normalizedText: r.normalizedText,
    };
  });
});
console.log(JSON.stringify(out));
"""
    proc = subprocess.run(
        [_node_bin(), "-e", js_driver],
        input=json.dumps({"jsSrc": web_relay.STREAM_SETTLE_TRACKER_JS.strip(), "traces": traces}),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    js_results = json.loads(proc.stdout)
    assert len(js_results) == len(traces)

    for ti, steps in enumerate(traces):
        py_tr = web_relay.StreamSettleTracker(baseline_count=1, min_stable_hits=3, min_stable_span_s=2.0, fence_stall_span_s=8.0)
        for si, st in enumerate(steps):
            snap = py_tr.update(
                text=st["text"],
                response_count=st["count"],
                stop_visible=st["stopActive"],
                has_spinner=st["hasSpinner"],
                now=st["now"] / 1000.0,
            )
            jr = js_results[ti][si]
            assert (snap.ack, snap.settled, snap.stable_hits, snap.has_content, snap.possible_truncation, snap.stall_recovered, snap.normalized_text) == (
                jr["ack"], jr["settled"], jr["stableHits"], jr["hasContent"], jr["possibleTruncation"], jr["stallRecovered"], jr["normalizedText"]
            ), f"Trace {ti} step {si} mismatch: py={snap} js={jr}"


def test_p13_response_cache_key_injectivity() -> None:
    """P13: Response cache keys are injective across (prompt, files_digest, task_type, model_tier, preset)."""
    rng = random.Random(33013)
    seen = set()
    base = ("Inspect module A", "sha256:0000", "research", "4 neon", "wish-audit")
    seen.add(pool_router.compute_response_cache_key(base[0], files_digest=base[1], task_type=base[2], model_tier=base[3], preset=base[4]))

    for i in range(200):
        dim = i % 5
        vals = list(base)
        vals[dim] = f"{vals[dim]}_{i}_{rng.randint(10, 99)}"
        k = pool_router.compute_response_cache_key(vals[0], files_digest=vals[1], task_type=vals[2], model_tier=vals[3], preset=vals[4])
        assert len(k) == 64 and k not in seen
        seen.add(k)

    # Whitespace/case normalization contract
    k1 = pool_router.compute_response_cache_key("  Prompt X  ", files_digest="abc", task_type="Research", model_tier="4 Neon", preset="Wish-Audit")
    k2 = pool_router.compute_response_cache_key("Prompt X", files_digest="abc", task_type="research", model_tier="4 neon", preset="wish-audit")
    assert k1 == k2


def test_p14_guard_funnel_incremental_vs_cold_equivalence(tmp_path: Path) -> None:
    """P14: Incremental funnel cache matches cold full-scan across appends, dupes, rotated archives, partial tails, tombstones."""
    _clear_analytics_caches()
    tdir = tmp_path / "telemetry"
    tdir.mkdir(parents=True)
    rng = random.Random(33014)
    day = "2026-12-07"

    def _ev(eid: str, *, action: str = "nudge", reason: str = "everyday_intent_prompt", ep: int = 1, tid: str = ""):
        return {
            "schema_version": 2,
            "event_id": eid,
            "event": "guard_decision",
            "ts": f"{day}T10:00:00Z",
            "date_local": day,
            "mode": "hybrid",
            "policy_version": 2,
            "workspace_hash": "ws_p14",
            "episode_id": ep,
            "decision_id": f"dec_{eid}",
            "candidate": True,
            "eligible": True,
            "action": action,
            "reason": reason,
            "synthetic": False,
            **({"task_id": tid} if tid else {}),
        }

    # Write rotated .1 archive + active file with duplicate event_id and partial tail
    (tdir / "guard_funnel.jsonl.1").write_text(
        "\n".join([
            json.dumps(_ev("e1", ep=1)),
            json.dumps(_ev("e2", action="none", reason="below_threshold", ep=1)),
        ]) + "\n",
        encoding="utf-8",
    )
    active = tdir / "guard_funnel.jsonl"
    active.write_text(
        json.dumps(_ev("e2", action="none", reason="below_threshold", ep=1)) + "\n"  # cross-file dup
        + json.dumps(_ev("e3", action="would_deny", reason="large_file_budget_reached", ep=2, tid="t_tomb")) + "\n"
        + '{"schema_version": 2, "event_id": "partial_tail"',  # incomplete line without trailing \n
        encoding="utf-8",
    )
    (tdir / "tombstones.json").write_text(json.dumps({"synthetic_task_ids": ["t_tomb"]}), encoding="utf-8")

    # Pass 1: warm cache
    inc1 = analytics.summarize_guard_funnel(tdir, days=14, include_synthetic=True)
    # Pass 2: complete the partial line and append more randomized events
    tail_complete = ',"event":"guard_decision","ts":"2026-12-07T10:01:00Z","date_local":"2026-12-07","mode":"hybrid","policy_version":2,"workspace_hash":"ws_p14","episode_id":2,"decision_id":"dec_pt","candidate":true,"eligible":true,"action":"nudge","reason":"heavy_intent_prompt","synthetic":false}\n'
    extra = "".join(
        json.dumps(_ev(f"e_extra_{i}", action=rng.choice(["nudge", "none", "would_deny"]), ep=3 + (i % 2))) + "\n"
        for i in range(6)
    )
    with active.open("a", encoding="utf-8") as fh:
        fh.write(tail_complete + extra)

    inc2 = analytics.summarize_guard_funnel(tdir, days=14, include_synthetic=True)

    # Cold full-scan comparison (wipe caches + cache files)
    _clear_analytics_caches()
    for cf in (tdir / analytics._FUNNEL_CACHE_FILE, tdir / analytics._FUNNEL_BUCKETS_FILE):
        cf.unlink(missing_ok=True)
    cold2 = analytics.summarize_guard_funnel(tdir, days=14, include_synthetic=True)

    assert inc2["decisions"] == cold2["decisions"]
    assert inc2["ingestion"] == cold2["ingestion"]
    assert inc2["readiness"] == cold2["readiness"]
    assert inc1["ingestion"]["partial_tail"] is True
    assert cold2["ingestion"]["partial_tail"] is False
    assert cold2["ingestion"]["duplicate_event_ids"] >= 1


def test_p15_heavy_vs_fast_slot_lane_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """P15: Acquiring H heavy slots leaves K - H fast slots immediately acquirable and cleanly restores count 0."""
    broot = tmp_path / "bridge_p15"
    broot.mkdir()
    monkeypatch.setenv("AGY_BRIDGE_MAX_PARALLEL_TABS", "6")
    monkeypatch.setenv("AGY_BRIDGE_MAX_HEAVY_TABS", "4")
    K, H = 6, 4

    with contextlib.ExitStack() as stack:
        for _ in range(H):
            stack.enter_context(
                web_relay._browser_harness_slot_pool(
                    bridge_root=broot, max_slots=K, max_heavy_slots=H, is_heavy=True, pace_seconds=0.0, wait_timeout=0.5
                )
            )
        st = web_relay.get_browser_slot_pool_status(bridge_root=broot, max_slots=K, max_heavy_slots=H)
        assert st["heavy_busy_slots"] == H
        assert st["heavy_free_slots"] == 0
        assert st["heavy_all_busy"] is True
        assert st["free_slots"] == K - H

        # Additional heavy request is blocked
        with pytest.raises(web_relay.WebRelayError, match="heavy slots are busy"):
            with web_relay._browser_harness_slot_pool(
                bridge_root=broot, max_slots=K, max_heavy_slots=H, is_heavy=True, pace_seconds=0.0, wait_timeout=0.05
            ):
                pass

        # K - H fast slots remain immediately acquirable
        for _ in range(K - H):
            stack.enter_context(
                web_relay._browser_harness_slot_pool(
                    bridge_root=broot, max_slots=K, max_heavy_slots=H, is_heavy=False, pace_seconds=0.0, wait_timeout=0.5
                )
            )
        st_full = web_relay.get_browser_slot_pool_status(bridge_root=broot, max_slots=K, max_heavy_slots=H)
        assert st_full["busy_slots"] == K and st_full["free_slots"] == 0

    st_after = web_relay.get_browser_slot_pool_status(bridge_root=broot, max_slots=K, max_heavy_slots=H)
    assert st_after["busy_slots"] == 0 and st_after["heavy_busy_slots"] == 0


def test_p16_compact_tool_stdout_utf8_budget_and_validity() -> None:
    """P16: compact_tool_stdout never exceeds max_bytes and always produces valid UTF-8."""
    rng = random.Random(33016)
    frags = [
        "INFO compiling module\n",
        "\x1b[31mERROR: failure at foo.py:42\x1b[0m\n",
        "progress 42%\rprogress 99%\n",
        "\u4e2d\u6587\u65e5\u5fd7\u8f93\u51fa \U0001f680\n",
        "X" * 300 + "\n",
    ]
    for _ in range(200):
        txt = "".join(rng.choice(frags) for _ in range(rng.randint(10, 60)))
        budget = rng.choice([256, 384, 512, 1024, 2048, 4096])
        out = sanitizer.compact_tool_stdout(txt, max_bytes=budget)
        raw_out = out.encode("utf-8")
        assert len(raw_out) <= budget, f"Exceeded budget {len(raw_out)} > {budget}"
        assert raw_out.decode("utf-8") == out


def test_p17_inv2_copytruncate_same_inode_forces_rebuild(tmp_path: Path) -> None:
    """P17 (INV-2): Copytruncate in-place rewrite with new_size >= old_size forces funnel cache rebuild."""
    _clear_analytics_caches()
    tdir = tmp_path / "telemetry_inv2"
    tdir.mkdir()
    fpath = tdir / "guard_funnel.jsonl"

    def _mk(eid: str, act: str) -> str:
        return json.dumps({
            "schema_version": 2,
            "event_id": eid,
            "event": "guard_decision",
            "ts": "2026-12-07T11:00:00Z",
            "date_local": "2026-12-07",
            "mode": "hybrid",
            "policy_version": 2,
            "workspace_hash": "ws_inv2",
            "episode_id": 1,
            "decision_id": f"d_{eid}",
            "candidate": True,
            "eligible": True,
            "action": act,
            "reason": "everyday_intent_prompt" if act == "nudge" else "below_threshold",
            "synthetic": False,
        })

    old_payload = _mk("old_1", "nudge") + "\n" + _mk("old_2", "nudge") + "\n"
    fpath.write_text(old_payload, encoding="utf-8")
    st1 = fpath.stat()
    s1 = analytics.summarize_guard_funnel(tdir, days=14)
    assert s1["decisions"]["nudge"] == 2

    # In-place copytruncate keeping exact same dev:ino and larger byte size
    new_payload = _mk("new_1", "none") + "\n" + _mk("new_2", "none") + "\n" + _mk("new_3", "none") + "\n"
    assert len(new_payload.encode("utf-8")) >= len(old_payload.encode("utf-8"))
    with fpath.open("r+", encoding="utf-8") as fh:
        fh.seek(0)
        fh.write(new_payload)
        fh.truncate()
    st2 = fpath.stat()
    assert (st2.st_dev, st2.st_ino) == (st1.st_dev, st1.st_ino)

    s2 = analytics.summarize_guard_funnel(tdir, days=14)
    assert s2["decisions"]["nudge"] == 0
    assert s2["decisions"]["total_guard_decisions"] == 3


def test_p18_inv3_4_6_mcp_shim_malformed_framing_resilience(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """P18 (INV-3/4/6): Malformed Content-Length, reordered headers, and truncated EOF never crash or OOM mcp_shim."""
    monkeypatch.setenv("AGY_MCP_EPOCH_POLL_SEC", "60.0")
    monkeypatch.setenv("AGY_MCP_ACTIVE_EPOCH_FILE", str(tmp_path / "missing_epoch.json"))
    bad_streams = [
        b"Content-Length: abc\r\n\r\n{}",
        b"Content-Length: -1\r\n\r\n{}",
        b"Content-Length: 1000000000000\r\n\r\n{}",
        b"Content-Length: 50\r\n\r\n{}",  # truncated EOF
    ]
    for raw in bad_streams:
        res = mcp_shim._read_msg(io.BytesIO(raw))
        assert res == (mcp_shim._BAD, True), f"Unexpected parse for {raw!r}: {res}"

    # Content-Type before Content-Length parses cleanly
    body = b'{"jsonrpc":"2.0","id":1,"method":"ping"}'
    reordered = f"Content-Type: application/vscode-jsonrpc; charset=utf-8\r\nContent-Length: {len(body)}\r\n\r\n".encode("ascii") + body
    msg, use_cl = mcp_shim._read_msg(io.BytesIO(reordered))
    assert use_cl is True and msg == {"jsonrpc": "2.0", "id": 1, "method": "ping"}

    # Full mcp_shim.main loop handles initialize + malformed framing + EOF cleanly
    init_req = b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25"}}\n'
    stdin_buf = io.BytesIO(init_req + b"Content-Length: abc\r\n\r\n")
    stdout_buf = io.BytesIO()
    fake_in = type("_In", (), {"buffer": stdin_buf})()
    fake_out = type("_Out", (), {"buffer": stdout_buf})()
    with mock.patch.object(mcp_shim.sys, "stdin", fake_in), mock.patch.object(mcp_shim.sys, "stdout", fake_out):
        rc = mcp_shim.main()
    assert rc in (0, None)
    out_raw = stdout_buf.getvalue().decode("utf-8")
    assert '"protocolVersion":"2025-11-25"' in out_raw
    assert '"code":-32700' in out_raw


# ---------------------------------------------------------------------------
# Swarm-Bridge S1..S6 & INV-1/7/8/9 Verification Tests
# ---------------------------------------------------------------------------


def test_s1_pretooluse_swarm_overwrite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """S1: PreToolUse overwrite injects <=360B footer on swarm(add), respects exemptions, idempotency, and invoke_subagent."""
    broot = tmp_path / "bridge_work"
    rcid = "root-coord-s1-uuid"
    rhash = hashlib.sha256(rcid.encode("utf-8")).hexdigest()[:16]
    sdir = broot / "00_STATE" / "swarm_digests"
    sdir.mkdir(parents=True)
    (sdir / f"{rhash}.json").write_text(
        json.dumps({
            "files": {
                "bridge.py": {"digest_rel_path": "04_SNAPSHOTS/digests/bridge_1234.md"},
                "evil.py": {"digest_rel_path": "/etc/passwd"},
                "escape.py": {"digest_rel_path": "../secret.md"},
            }
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGY_BRIDGE_ROOT", str(broot))
    monkeypatch.setenv("AGY_SOURCE_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("AGY_SOURCE_UNUSED", "1")
    monkeypatch.setenv("ANTIGRAVITY_SOURCE_METADATA", json.dumps({"conversationId": rcid, "rootConversationId": rcid}))

    # 1. swarm(action="add") injects bounded footer + repo-relative digest only
    brief = "Inspect bridge.py and _bridge_util.py for wave 3."
    res = agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {"tool_name": "swarm", "tool_input": {"action": "add", "name": "w1-core", "brief": brief}},
    )
    assert res.get("decision") == "allow"
    new_brief = res["overwrite"]["brief"]
    assert new_brief.startswith(brief)
    footer = new_brief[len(brief):]
    assert "[agy-bridge-worker]" in footer
    assert len(footer.encode("utf-8")) <= 360
    assert "04_SNAPSHOTS/digests/bridge_1234.md" in footer
    assert "/etc/passwd" not in footer and "../secret.md" not in footer

    # 2. Idempotent on retry
    res_retry = agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {"tool_name": "swarm", "tool_input": {"action": "add", "name": "w1-core", "brief": new_brief}},
    )
    assert "overwrite" not in res_retry

    # 3. Exempt roles & non-add actions skipped
    for skip_args in (
        {"action": "add", "name": "monitor", "brief": brief},
        {"action": "add", "name": "narrator", "brief": brief},
        {"action": "add", "name": "w1-monitor", "brief": brief},
        {"action": "status", "name": "w1-core", "brief": brief},
        {"action": "kill", "name": "w1-core"},
    ):
        r_skip = agy_guard.evaluate_hook("agy", "PreToolUse", {"tool_name": "swarm", "tool_input": skip_args})
        assert "overwrite" not in r_skip, f"Unexpected overwrite for {skip_args}"

    # 4. invoke_subagent skips flash/flash_lite, injects on heavy non-flash prompt
    for fm in ("flash", "flash_lite", "flash-lite"):
        r_fl = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {"tool_name": "invoke_subagent", "tool_input": {"Model": fm, "Prompt": "Review bridge.py and web_relay.py " + ("x" * 900)}},
        )
        assert "overwrite" not in r_fl
    r_sub = agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {"tool_name": "invoke_subagent", "tool_input": {"Model": "gemini-4-hydrogen-high", "Prompt": "Audit bridge.py and web_relay.py"}},
    )
    assert "[agy-bridge-worker]" in r_sub["overwrite"]["Prompt"]


def test_s2_fast_cli_uds_and_stdin_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """S2: fast_cli guards /dev/null stdin, routes <=6K pipe to local LLM, hashes digest files, and forwards SOURCE_METADATA."""
    # 1. Detached /dev/null stdin produces ""
    with open(os.devnull, "r", encoding="utf-8") as devnull:
        monkeypatch.setattr(fast_cli.sys, "stdin", devnull)
        assert fast_cli._read_piped_stdin() == ""

    # 2. <=6000-char piped stdin routes ask with prefer_local_llm=True
    calls: List[Any] = []
    def _fake_uds(op: str, params: dict, **_kw: Any):
        calls.append((op, dict(params)))
        return True, {"jsonrpc": "2.0", "id": 1, "result": {"ok": True, "text": f"ok:{op}"}}

    monkeypatch.setattr(fast_cli, "_uds_call", _fake_uds)
    monkeypatch.setattr(fast_cli.sys, "stdin", io.StringIO("AssertionError: failed in test_x"))
    assert fast_cli.main(["ask", "summarize failure"]) == 0
    assert calls[-1][0] == "bridge_ask"
    assert calls[-1][1]["prefer_local_llm"] is True
    assert "AssertionError" in calls[-1][1]["stdin_text"]

    # 3. digest computes local worktree sha256 before UDS call
    repo = tmp_path / "wt_s2"
    repo.mkdir()
    (repo / "alpha.py").write_text("ALPHA = 1\n", encoding="utf-8")
    expected_sha = hashlib.sha256(b"ALPHA = 1\n").hexdigest()
    monkeypatch.setattr(fast_cli.sys, "stdin", io.StringIO(""))
    assert fast_cli.main(["digest", "alpha.py", "--project", str(repo)]) == 0
    assert calls[-1][0] == "bridge_digest"
    assert calls[-1][1]["file_hashes"] == {"alpha.py": expected_sha}

    # 4. jobs & swarm-brief route via UDS + real _uds_call forwards ANTIGRAVITY_SOURCE_METADATA
    assert fast_cli.main(["jobs", "list"]) == 0
    assert calls[-1][0] == "bridge_jobs"
    assert fast_cli.main(["swarm-brief", "--files", "alpha.py", "--project", str(repo)]) == 0
    assert calls[-1][0] == "bridge_fanout"
    capsys.readouterr()

    # Verify _uds_call attaches ANTIGRAVITY_SOURCE_METADATA on wire
    sock_path = tmp_path / "s2.sock"
    ep_file = tmp_path / "epoch.json"
    ep_file.write_text(json.dumps({"sock_path": str(sock_path), "epoch_id": "ep-s2"}), encoding="utf-8")
    meta_json = json.dumps({"conversationId": "child-1", "rootConversationId": "root-1"})
    monkeypatch.setenv("AGY_MCP_ACTIVE_EPOCH_FILE", str(ep_file))
    monkeypatch.setenv("ANTIGRAVITY_SOURCE_METADATA", meta_json)

    received: List[Dict[str, Any]] = []
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(sock_path))
    srv.listen(1)

    def _serve_one() -> None:
        conn, _ = srv.accept()
        with conn:
            req = _bridge_util.uds_read_frame(conn)
            assert req is not None
            received.append(req)
            _bridge_util.uds_write_frame(conn, {"jsonrpc": "2.0", "id": 1, "result": {"ok": True, "text": "pong"}})

    t = threading.Thread(target=_serve_one, daemon=True)
    t.start()
    try:
        # Call unpatched _uds_call by reloading or invoking original function reference
        fast_mod = importlib.reload(fast_cli)
        hit, rep = fast_mod._uds_call("bridge_jobs", {"action": "list"})
        assert hit is True and rep["result"]["ok"] is True
        t.join(timeout=2.0)
        assert received[0]["context"]["env"]["ANTIGRAVITY_SOURCE_METADATA"] == meta_json
    finally:
        srv.close()


def test_s3_digest_cache_and_singleflight(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """S3: Tier-2 digest cache hits across distinct worktrees, invalidates on 1-byte edit, and coalesces 5 concurrent waiters."""
    broot = tmp_path / "bridge_s3"
    wt1, wt2 = tmp_path / "wt1", tmp_path / "wt2"
    for d in (broot, wt1, wt2):
        d.mkdir(parents=True)
    (wt1 / "mod.py").write_text("def f():\n    return 42\n", encoding="utf-8")
    (wt2 / "mod.py").write_text("def f():\n    return 42\n", encoding="utf-8")
    monkeypatch.setenv("AGY_BRIDGE_ROOT", str(broot))
    monkeypatch.setenv("AGY_BRIDGE_TELEMETRY_DIR", str(tmp_path / "telemetry_s3"))
    ctx = {"cwd": str(wt1), "env": {"AGY_BRIDGE_ROOT": str(broot), "AGY_BRIDGE_TELEMETRY_DIR": str(tmp_path / "telemetry_s3"), "ANTIGRAVITY_SOURCE_METADATA": json.dumps({"conversationId": "w1", "rootConversationId": "coord1"})}}

    run_calls = {"n": 0}
    def _fake_cmd_run(ns: Any):
        run_calls["n"] += 1
        return {"status": "OK", "task_id": f"t_s3_{run_calls['n']}", "channel": "browser-harness", "selected_model": "4 Neon", "result_md": f"Digest #{run_calls['n']} for {getattr(ns, 'files', [])}"}

    with mock.patch.object(bridge, "cmd_run", side_effect=_fake_cmd_run):
        r1 = mcp_server._handle_uds_op("bridge_digest", {"files": ["mod.py"], "project": str(wt1)}, ctx)
        assert r1["ok"] is True and r1["digest_cache_hit"] is False and run_calls["n"] == 1

        # Separate worktree with identical bytes -> Tier-2 cache hit
        r2 = mcp_server._handle_uds_op("bridge_digest", {"files": ["mod.py"], "project": str(wt2)}, {**ctx, "cwd": str(wt2)})
        assert r2["ok"] is True and r2["digest_cache_hit"] is True and run_calls["n"] == 1

        # 1-byte edit invalidates digest key
        (wt2 / "mod.py").write_text("def f():\n    return 43\n", encoding="utf-8")
        r3 = mcp_server._handle_uds_op("bridge_digest", {"files": ["mod.py"], "project": str(wt2)}, {**ctx, "cwd": str(wt2)})
        assert r3["ok"] is True and r3["digest_cache_hit"] is False and run_calls["n"] == 2

    # 5 concurrent single-flight callers on a fresh file coalesce onto 1 execution
    (wt1 / "shared.py").write_text("SHARED = 123\n", encoding="utf-8")
    sf_calls = {"n": 0}
    leader_entered = threading.Event()
    release_leader = threading.Event()

    def _slow_cmd_run(ns: Any):
        sf_calls["n"] += 1
        leader_entered.set()
        release_leader.wait(timeout=3.0)
        return {"status": "OK", "task_id": "t_sf_1", "channel": "browser-harness", "selected_model": "4 Neon", "result_md": "Shared structural digest"}

    with mock.patch.object(bridge, "cmd_run", side_effect=_slow_cmd_run):
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
            f1 = pool.submit(mcp_server._handle_uds_op, "bridge_digest", {"files": ["shared.py"], "project": str(wt1)}, ctx)
            assert leader_entered.wait(timeout=2.0)
            waiters = [
                pool.submit(mcp_server._handle_uds_op, "bridge_digest", {"files": ["shared.py"], "project": str(wt1)}, ctx)
                for _ in range(4)
            ]
            time.sleep(0.05)
            release_leader.set()
            results = [f1.result(timeout=3.0), *(w.result(timeout=3.0) for w in waiters)]

    assert sf_calls["n"] == 1
    assert all(r["ok"] is True for r in results)
    assert sum(1 for r in results if r.get("coalesced_waiter")) == 4


def test_b1_b2_attribution_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """B1/B2: mcp_shim & upgrade_ops scrub worker spawn env; concurrent RPC ctxs stay isolated."""
    assert {"ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_SOURCE_METADATA"}.issubset(mcp_shim._SCRUB)
    assert {"ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_SOURCE_METADATA"}.issubset(set(upgrade_ops._SCRUB_ENV))
    shim_src = (SCRIPTS_DIR / "mcp_shim.py").read_text(encoding="utf-8")
    assert "ANTIGRAVITY_SOURCE_METADATA" in shim_src

    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "leak-cid-999")
    monkeypatch.setenv("ANTIGRAVITY_SOURCE_METADATA", '{"conversationId":"leak-cid-999"}')

    # 1. upgrade_ops._stage_worker scrubs env
    staged_envs: List[Dict[str, str]] = []
    class _FakeProc:
        pid = 99999
        def poll(self): return None
    def _fake_popen(cmd, **kw):
        staged_envs.append(dict(kw.get("env") or {}))
        sock_p = Path(cmd[cmd.index("--sock") + 1])
        sock_p.write_text("", encoding="utf-8")
        return _FakeProc()

    rt_dir = tmp_path / "rt"
    ep_file = rt_dir / "active_epoch.json"
    with mock.patch.object(upgrade_ops.subprocess, "Popen", side_effect=_fake_popen), mock.patch.object(upgrade_ops, "ping_worker_sock", return_value=True):
        proc, _, err = upgrade_ops._stage_worker(REPO_ROOT, rt_dir, ep_file, "ep-b1", rt_dir / "e_b1.sock", None)
    assert proc is not None and err == ""
    assert "ANTIGRAVITY_CONVERSATION_ID" not in staged_envs[0]
    assert "ANTIGRAVITY_SOURCE_METADATA" not in staged_envs[0]

    # 2. mcp_shim._ensure_worker scrubs env
    shim_envs: List[Dict[str, str]] = []
    def _fake_shim_popen(cmd, **kw):
        shim_envs.append(dict(kw.get("env") or {}))
        sp = Path(cmd[cmd.index("--sock") + 1])
        sp.parent.mkdir(parents=True, exist_ok=True)
        sp.write_text("", encoding="utf-8")
        ep_file.write_text(json.dumps({"sock_path": str(sp), "epoch_id": "ep-shim"}), encoding="utf-8")
        return _FakeProc()

    ep_file.unlink(missing_ok=True)
    with mock.patch.object(mcp_shim.subprocess, "Popen", side_effect=_fake_shim_popen):
        ep_out = mcp_shim._ensure_worker(str(ep_file), str(rt_dir / "spawn.lock"), str(rt_dir))
    assert ep_out.get("epoch_id") == "ep-shim"
    assert "ANTIGRAVITY_CONVERSATION_ID" not in shim_envs[0]
    assert "ANTIGRAVITY_SOURCE_METADATA" not in shim_envs[0]

    # 3. Concurrent dispatch_rpc_request calls keep distinct caller attribution
    ctx_coord = {"env": {"ANTIGRAVITY_SOURCE_METADATA": json.dumps({"conversationId": "coord-aaa", "rootConversationId": "coord-aaa"})}}
    ctx_worker = {"env": {"ANTIGRAVITY_SOURCE_METADATA": json.dumps({"conversationId": "worker-bbb", "rootConversationId": "coord-aaa"})}}
    observed: Dict[str, Any] = {}
    barrier = threading.Barrier(2)

    def _run_stub(args: Dict[str, Any], ctx: Any = None):
        tag = str(args.get("prompt"))
        barrier.wait(timeout=2.0)
        trig, _, sh, _ = mcp_server._resolve_attribution_ids(None, None, ctx=ctx)
        meta = mcp_server._resolve_caller_meta(ctx)
        observed[tag] = (trig, sh, meta["caller_kind"], meta["root_session_hash"])
        return "ok", False

    with mock.patch.dict(mcp_server._TOOL_HANDLERS, {"run": _run_stub}):
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            fa = pool.submit(mcp_server.dispatch_rpc_request, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "run", "arguments": {"prompt": "c"}}}, ctx_coord)
            fb = pool.submit(mcp_server.dispatch_rpc_request, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "run", "arguments": {"prompt": "w"}}}, ctx_worker)
            assert fa.result(timeout=3.0)["result"]["isError"] is False
            assert fb.result(timeout=3.0)["result"]["isError"] is False

    assert observed["c"][0] == "agent:coord-aa" and observed["c"][2] == "coordinator"
    assert observed["w"][0] == "agent:worker-b" and observed["w"][2] == "swarm_worker"
    assert observed["c"][3] == observed["w"][3]
    assert observed["c"][1] != observed["w"][1]


def test_inv1_b5_relay_daemon_framing_and_grace(monkeypatch: pytest.MonkeyPatch) -> None:
    """INV-1/B5: _read_json_line preserves multi-frame leftover bytes and enforces max_bytes; 4MB limit; 6-tab default; adaptive grace."""
    class _FakeSock:
        def __init__(self, chunks: List[bytes]) -> None:
            self._chunks = list(chunks)
        def recv(self, _n: int) -> bytes:
            return self._chunks.pop(0) if self._chunks else b""

    # Multi-frame in single recv preserves trailing frame
    s_multi = _FakeSock([b'{"op":"ping"}\n{"op":"status"}\n'])
    assert relay_daemon._read_json_line(s_multi) == {"op": "ping"}
    assert relay_daemon._read_json_line(s_multi) == {"op": "status"}
    assert relay_daemon._read_json_line(s_multi) is None

    # Oversized frame with \n in chunk raises BEFORE returning
    s_big = _FakeSock([b'{"k":"' + (b"x" * 200) + b'"}\n'])
    with pytest.raises(relay_daemon.RelayDaemonError, match="exceeded max size"):
        relay_daemon._read_json_line(s_big, max_bytes=64)

    assert web_relay.STREAM_READER_LIMIT_BYTES == 4 * 1024 * 1024
    assert relay_daemon.STREAM_READER_LIMIT_BYTES == 4 * 1024 * 1024

    for k in ("AGY_BRIDGE_MAX_PARALLEL_TABS",):
        monkeypatch.delenv(k, raising=False)
    with mock.patch.object(_bridge_util, "load_guard_config_normalized", return_value=_bridge_util._GUARD_DEFAULTS):
        assert web_relay.resolve_max_parallel_tabs() == 4

    # Adaptive mid-stream grace
    tr = web_relay.StreamSettleTracker(baseline_count=0)
    tr.update(text="Generating", response_count=1, stop_visible=True, now=10.0)
    assert web_relay.GeminiRelayDriver.should_extend_grace(tr, 20.0, stream_idle_s=30.0) is True
    tr.update(text="Generating", response_count=1, stop_visible=False, now=22.0)
    assert web_relay.GeminiRelayDriver.should_extend_grace(tr, 30.0, stream_idle_s=30.0) is True
    assert web_relay.GeminiRelayDriver.should_extend_grace(tr, 45.0, stream_idle_s=30.0) is False


def test_inv7_inv8_inv9_and_s5_usage(tmp_path: Path) -> None:
    """INV-7/8/9 & S5: pid_alive_exact, _split_shell_segments, tombstone size sig, and S5 usage accounting."""
    # INV-7: pid_alive_exact checks proc_start_ticks
    proc_root = tmp_path / "proc"
    pdir = proc_root / str(os.getpid())
    pdir.mkdir(parents=True)
    fields = ["S", "1", "1", "1", "0", "-1", "0", "0", "0", "0", "0", "0", "0", "0", "0", "20", "0", "1", "0", "424242"]
    (pdir / "stat").write_text(f"{os.getpid()} (python3) {' '.join(fields)}\n", encoding="utf-8")
    assert _bridge_util.pid_alive_exact(os.getpid(), "424242", proc_root=str(proc_root)) is True
    assert _bridge_util.pid_alive_exact(os.getpid(), "999999", proc_root=str(proc_root)) is False

    # INV-8: _split_shell_segments splits single | and & without breaking 2>&1 / || / &&
    segs = agy_guard._split_shell_segments("echo ok & agy-bridge run --files a.py 2>&1 | head -n 5 && echo done || true")
    assert segs == ["echo ok", "agy-bridge run --files a.py 2>&1", "head -n 5", "echo done", "true"]
    assert agy_guard._classify_bridge_command("echo ok & agy-bridge ask 'hi' | head") == "run_collect"

    # INV-9: tombstone same-mtime size change invalidates _read_events cache
    _clear_analytics_caches()
    tdir = tmp_path / "telemetry_s5"
    tdir.mkdir()
    ev_path = tdir / "offload_events.jsonl"
    tomb_path = tdir / "tombstones.json"
    rows = [
        {"event_type": "collect", "task_id": "t_web", "ts_utc": "2026-12-07T01:00:00Z", "date_local": "2026-12-07", "channel": "browser-harness", "web_model": "4 Neon", "raw_input_tokens_est": 10000, "condensed_result_tokens_est": 500, "caller_kind": "coordinator", "status": "ok", "synthetic": False},
        {"event_type": "collect", "task_id": "t_reuse", "ts_utc": "2026-12-07T02:00:00Z", "date_local": "2026-12-07", "channel": "browser-harness", "web_model": "4 Neon", "raw_input_tokens_est": 8000, "condensed_result_tokens_est": 400, "digest_cache_hit": True, "caller_kind": "swarm_worker", "status": "ok", "synthetic": False},
        {"event_type": "collect", "task_id": "t_tomb2", "ts_utc": "2026-12-07T03:00:00Z", "date_local": "2026-12-07", "channel": "local-llm", "web_model": "Qwen3.5-4B", "raw_input_tokens_est": 1000, "condensed_result_tokens_est": 100, "caller_kind": "swarm_worker", "status": "ok", "synthetic": False},
    ]
    ev_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    tomb_path.write_text(json.dumps({"synthetic_task_ids": []}), encoding="utf-8")
    st_tomb = tomb_path.stat()

    evs1 = analytics._read_events(ev_path)
    assert all(not e.get("synthetic_tombstoned") for e in evs1)

    tomb_path.write_text(json.dumps({"synthetic_task_ids": ["t_tomb2"]}), encoding="utf-8")
    os.utime(tomb_path, ns=(st_tomb.st_atime_ns, st_tomb.st_mtime_ns))  # restore exact mtime_ns!
    evs2 = analytics._read_events(ev_path)
    by_tid = {e["task_id"]: e for e in evs2}
    assert by_tid["t_tomb2"].get("synthetic_tombstoned") is True

    # S5: usage_report separates direct_web_saved_tokens vs digest_reuse_saved_tokens & by_caller_kind without "4x"
    broot = tmp_path / "bridge_work"
    broot.mkdir()
    with mock.patch.dict(os.environ, {"AGY_BRIDGE_TELEMETRY_DIR": str(tdir)}):
        rep = usage_report.build_usage_report(broot, days=14, usage_json_path=tmp_path / "no_usage.json")
    sav = rep["agy_savings"]
    assert sav["direct_web_saved_tokens"] == 9500
    assert sav["digest_reuse_saved_tokens"] == 7600
    assert sav["direct_tokens_saved_est"] == 9500 + 7600
    assert set(rep["by_caller_kind"].keys()) == {"coordinator", "swarm_worker"}
    rendered = usage_report.render_usage_terminal(rep)
    assert "web-direct 9.5K, digest-reuse 7.6K" in rendered
    assert "By Caller Kind" in rendered
    assert "4x" not in rendered


def test_bridge_lint_default_11_checks_enforced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Permanent 11/11 anti-golf lint: no_python_semicolons is enforced by default without env var."""
    monkeypatch.delenv("AGY_LINT_NO_SEMICOLONS", raising=False)
    rep = bridge_lint.run_lint(REPO_ROOT)
    assert rep["ok"] is True
    assert rep["summary"]["total_checks"] == 11
    assert rep["summary"]["passed"] == 11
    assert rep["summary"]["semicolons_enforced"] is True
    assert any(c["name"] == "no_python_semicolons" and c["details"]["total_semicolons"] == 0 for c in rep["checks"])

    # Rejects Python semicolon injection in isolated minimal repo
    from test_v310_lint_and_ablation import _create_minimal_clean_repo
    bad_repo = tmp_path / "semi_repo"
    _create_minimal_clean_repo(bad_repo)
    (bad_repo / "pool_router.py").write_text("x = 1; y = 2\n", encoding="utf-8")
    bad_rep = bridge_lint.run_lint(bad_repo, check_version_lockstep=True)
    assert bad_rep["ok"] is False
    assert any("no_python_semicolons" in f for f in bad_rep["failures"])
