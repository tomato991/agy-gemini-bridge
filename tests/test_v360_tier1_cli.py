#!/usr/bin/env python3
"""Tests for v3.6.0 Tier 1 CLI capabilities: --skill, --tool-mode deep_research, --tool-mode canvas."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import bridge
import gemini_dom_js
import relay_daemon
import web_relay


def _run_node(code: str) -> Dict[str, Any]:
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node binary not available")
    proc = subprocess.run(
        [node_bin, "-e", code],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, f"node failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    assert lines, "node produced no JSON output"
    return json.loads(lines[-1])


def test_generated_node_scripts_pass_syntax_check(tmp_path: Path) -> None:
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node binary not available")

    worker_js = relay_daemon._build_warm_pool_worker_script(
        worker_sock_path=str(tmp_path / "worker.sock"),
        task_space_name="test-space",
        pool_size=2,
        default_gemini_url=web_relay.DEFAULT_GEMINI_URL,
    )
    cold_js = web_relay._build_ego_browser_relay_script(
        task_id="research_20261215_test",
        task_text="Hello world",
        attachments=[],
        assets_out_dir=str(tmp_path / "assets"),
        gemini_url=web_relay.DEFAULT_GEMINI_URL,
        candidates=["4 Neon", "4 Hydrogen"],
        thinking="XHigh",
        timeout=600,
        tool_mode="deep_research",
        skill_name="agy-bridge-auditor",
    )
    for label, src in (("worker.mjs", worker_js), ("cold.mjs", cold_js)):
        fp = tmp_path / label
        fp.write_text(src, encoding="utf-8")
        proc = subprocess.run([node_bin, "--check", str(fp)], capture_output=True, text=True, timeout=15)
        assert proc.returncode == 0, f"node --check failed for {label}:\n{proc.stderr}"

    assert "SKILL_NAME" in cold_js
    assert "activateSkillInComposer" in cold_js
    assert "appendCitedSourcesIfNeeded" in cold_js
    assert "saveCanvasArtifactIfNeeded" in cold_js
    assert "SKILL_NOT_FOUND" in worker_js
    assert "confirmResearchPlan" in worker_js


def test_agy_dom_v5_helpers_behavior_in_node() -> None:
    harness = r"""
const domSrc = __DOM_SRC__;
class MockEl {
  constructor(tag, opts = {}) {
    this.nodeType = 1;
    this.tagName = String(tag || "div").toUpperCase();
    this.attrs = Object.assign({}, opts.attrs || {});
    this.className = opts.className || "";
    this.classList = {
      contains: (c) => this.className.split(/\s+/).includes(c),
    };
    this.innerText = opts.text || "";
    this.textContent = opts.text || "";
    this.value = opts.value || "";
    this.disabled = Boolean(opts.disabled);
    this.visible = opts.visible !== false;
    this.children = [];
    this.childNodes = [];
    this.parentNode = null;
    this.parentElement = null;
    this.clicked = 0;
    this.focused = false;
    this._matches = new Set(opts.matches || []);
    this._closest = opts.closest || {};
    this._qs = opts.qs || {};
    if (opts.href) {
      this.attrs.href = opts.href;
      this.href = opts.href;
    }
    for (const ch of (opts.children || [])) this.appendChild(ch);
  }
  appendChild(ch) {
    ch.parentNode = this;
    ch.parentElement = this;
    this.children.push(ch);
    this.childNodes.push(ch);
    this._syncText();
    return ch;
  }
  replaceChildren(...nodes) {
    this.children = [];
    this.childNodes = [];
    for (const n of nodes) this.appendChild(n);
  }
  _syncText() {
    if (this.children.length) {
      const joined = this.children.map((c) => c.innerText || c.textContent || "").filter(Boolean).join("\n");
      if (joined) {
        this.innerText = joined;
        this.textContent = joined;
      }
    }
  }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getBoundingClientRect() { return this.visible ? { width: 120, height: 32 } : { width: 0, height: 0 }; }
  click() { this.clicked += 1; }
  focus() { this.focused = true; }
  dispatchEvent() { return true; }
  matches(sel) { return this._matches.has(sel); }
  closest(sel) {
    for (const [k, v] of Object.entries(this._closest)) {
      if (sel.includes(k)) return v;
    }
    return null;
  }
  querySelectorAll(sel) {
    if (this._qs[sel]) return this._qs[sel];
    const out = [];
    const walk = (n) => {
      for (const c of n.children) {
        if (sel === "a[href]" && c.tagName === "A" && c.getAttribute("href")) out.push(c);
        if (sel === ".cm-line" && c.classList.contains("cm-line")) out.push(c);
        if (sel === ".cm-content" && c.classList.contains("cm-content")) out.push(c);
        if (sel === "pre code" && c.tagName === "CODE") out.push(c);
        if (sel === "pre" && c.tagName === "PRE") out.push(c);
        if (sel.includes("research-progress") && (c.getAttribute("data-test-id") || "").includes("research-progress")) out.push(c);
        if (sel.includes("mat-progress-bar") && c.tagName === "MAT-PROGRESS-BAR") out.push(c);
        walk(c);
      }
    };
    walk(this);
    return out;
  }
  querySelector(sel) {
    const arr = this.querySelectorAll(sel);
    return arr.length ? arr[0] : null;
  }
}

const toolDr = new MockEl("button", { text: "Deep Research" });
const toolCanvas = new MockEl("button", { text: "Canvas" });
const skillOpt1 = new MockEl("div", { text: "agy-bridge-auditor\nRead-only engineering auditor" });
const skillOpt2 = new MockEl("div", { text: "paper-anatomy-extractor\nExtract paper anatomy" });
const startResearchBtn = new MockEl("button", { text: "Start research", attrs: { "data-test-id": "start-research-btn" } });
const editorChip = new MockEl("span", { text: "/agy-bridge-auditor" });
const editor = new MockEl("div", { className: "ql-editor", children: [editorChip] });

const link1 = new MockEl("a", { text: "ArXiv Paper", href: "https://arxiv.org/abs/2501.00001" });
const linkDup = new MockEl("a", { text: "ArXiv Dup", href: "https://arxiv.org/abs/2501.00001" });
const linkChrome = new MockEl("a", { text: "Gemini Help", href: "https://support.google.com/gemini" });
const link2 = new MockEl("a", { text: "GitHub Repo", href: "https://github.com/example/repo" });
const progressBar = new MockEl("mat-progress-bar", { attrs: { "data-test-id": "research-progress-bar" } });
const modelResp = new MockEl("model-response", { text: "Research report body with sufficient length for check.", children: [link1, linkDup, linkChrome, link2, progressBar] });

const cmLine1 = new MockEl("div", { className: "cm-line", text: "<!DOCTYPE html>" });
const cmLine2 = new MockEl("div", { className: "cm-line", text: "<html><body><h1>Demo</h1></body></html>" });
const cmContent = new MockEl("div", { className: "cm-content", children: [cmLine1, cmLine2] });
const canvasTitle = new MockEl("h2", { className: "panel-title", text: "demo.html" });
const canvasPanel = new MockEl("immersive-editor", {
  children: [canvasTitle, cmContent],
  qs: { ".panel-title": [canvasTitle], ".cm-content": [cmContent] },
});

global.window = {
  HTMLTextAreaElement: { prototype: {} },
  getSelection: () => null,
};
global.location = { href: "https://gemini.google.com/app", pathname: "/app" };
global.getComputedStyle = () => ({ display: "block", visibility: "visible", opacity: "1" });
global.InputEvent = class InputEvent { constructor(t, o) { this.type = t; Object.assign(this, o); } };
global.Event = class Event { constructor(t, o) { this.type = t; Object.assign(this, o); } };

let activeDocMode = "normal";
global.document = {
  readyState: "complete",
  body: new MockEl("body"),
  createElement: (tag) => new MockEl(tag),
  execCommand: () => false,
  querySelectorAll: (sel) => {
    if (sel.includes("toolbox") || sel.includes(".cdk-overlay-pane button")) return [toolDr, toolCanvas];
    if (sel.includes('[role="listbox"] [role="option"]')) return [skillOpt1, skillOpt2];
    if (sel.includes("start-research")) return [startResearchBtn];
    if (sel.includes("model-response")) return [modelResp];
    if (sel.includes("immersive-editor")) {
      if (activeDocMode === "oversize_canvas") {
        const bigText = "x".repeat(600000);
        const bigPre = new MockEl("pre", { text: bigText });
        const bigPanel = new MockEl("immersive-editor", { children: [bigPre], qs: { "pre": [bigPre] } });
        return [bigPanel];
      }
      return [canvasPanel];
    }
    return [];
  },
  querySelector: (sel) => {
    if (sel.includes("ql-editor")) return editor;
    const all = global.document.querySelectorAll(sel);
    return all.length ? all[0] : null;
  },
};

const api = eval("(" + domSrc + ")")(null);
const drToolOk = api.enableToolMode({ mode: "deep_research" });
const canvasToolOk = api.enableToolMode({ mode: "canvas" });
const skillFound = api.selectSkillSlash({ skillName: "agy-bridge-auditor" });
const skillMissing = api.selectSkillSlash({ skillName: "nonexistent-skill" });
const drConfirm1 = api.confirmResearchPlan();
const drConfirm2 = api.confirmResearchPlan();
const sources = api.extractCitedSources({ minIndex: 0 });
const canvasArt = api.extractCanvasArtifact({});
activeDocMode = "oversize_canvas";
const canvasTrunc = api.extractCanvasArtifact({ maxBytes: 4096 });
activeDocMode = "normal";
const pasteAppend = api.pasteText({ selectors: [], text: "Audit this repo", fallback: true, append: true });
const chipPreserved = editor.children.length === 2 && editor.children[0] === editorChip;
const settle = api.settleCheck({ minIndex: 0 });

console.log(JSON.stringify({
  version: api.__v,
  drToolOk,
  drClicks: toolDr.clicked,
  canvasToolOk,
  canvasClicks: toolCanvas.clicked,
  skillFound,
  skillOpt1Clicks: skillOpt1.clicked,
  skillMissing,
  drConfirm1,
  drConfirm2,
  startResearchClicks: startResearchBtn.clicked,
  sources,
  canvasArt,
  canvasTrunc: { found: canvasTrunc.found, bytes: canvasTrunc.bytes, truncated: canvasTrunc.truncated },
  pasteAppend,
  chipPreserved,
  hasSpinner: settle.hasSpinner,
}));
""".replace("__DOM_SRC__", json.dumps(gemini_dom_js.AGY_DOM_JS))

    res = _run_node(harness)
    assert res["version"] == 5
    assert res["drToolOk"] is True and res["drClicks"] == 1
    assert res["canvasToolOk"] is True and res["canvasClicks"] == 1
    assert res["skillFound"]["ok"] is True and res["skillOpt1Clicks"] == 1
    assert res["skillMissing"]["ok"] is False and res["skillMissing"]["reason"] == "skill_not_found"
    assert res["drConfirm1"]["clicked"] is True
    assert res["drConfirm2"]["clicked"] is False and res["drConfirm2"]["alreadyConfirmed"] is True
    assert res["startResearchClicks"] == 1
    assert [s["url"] for s in res["sources"]] == [
        "https://arxiv.org/abs/2501.00001",
        "https://github.com/example/repo",
    ]
    assert res["canvasArt"]["found"] is True
    assert res["canvasArt"]["ext"] == ".html"
    assert "<h1>Demo</h1>" in res["canvasArt"]["content"]
    assert res["canvasArt"]["truncated"] is False
    assert res["canvasTrunc"]["found"] is True
    assert res["canvasTrunc"]["truncated"] is True
    assert res["canvasTrunc"]["bytes"] <= 4096
    assert res["pasteAppend"]["ok"] is True
    assert res["pasteAppend"]["method"] == "dom_text_append"
    assert res["chipPreserved"] is True
    assert res["hasSpinner"] is True


def test_cli_parser_and_timeout_floor() -> None:
    parser = bridge.build_parser()
    ns_dr = parser.parse_args(["run", "--tool-mode", "deep_research", "Research topic"])
    assert ns_dr.tool_mode == "deep_research"
    assert getattr(ns_dr, "timeout_explicit", False) is False

    ns_canvas = parser.parse_args(["run", "--tool-mode", "canvas", "--skill", "agy-bridge-auditor", "Build widget"])
    assert ns_canvas.tool_mode == "canvas"
    assert ns_canvas.skill == "agy-bridge-auditor"

    with pytest.raises(SystemExit):
        parser.parse_args(["run", "--tool-mode", "invalid_mode", "Nope"])

    assert bridge.resolve_default_timeout_s("4 Hydrogen", "High", tool_mode="deep_research") >= 600
    assert bridge.resolve_default_timeout_s("4 Neon", "XHigh", tool_mode="deep_research") >= 600
    assert bridge.resolve_default_timeout_s("4 Hydrogen", "High", tool_mode="canvas") < 600


def test_resolve_pinned_web_skill_fail_closed(tmp_path: Path) -> None:
    ok_item = bridge.resolve_pinned_web_skill("agy-bridge-auditor", repo_root=REPO_ROOT)
    assert ok_item["skill_name"] == "agy-bridge-auditor"
    assert ok_item["read_only"] is True

    ok_slash = bridge.resolve_pinned_web_skill("/agy-bridge-auditor", repo_root=REPO_ROOT)
    assert ok_slash["skill_name"] == "agy-bridge-auditor"

    ok_at = bridge.resolve_pinned_web_skill("@agy-bridge-auditor", repo_root=REPO_ROOT)
    assert ok_at["skill_name"] == "agy-bridge-auditor"

    for bad in ("", "../secret", "foo/bar", "UPPER_CASE", "unpinned-evil-skill"):
        with pytest.raises(bridge.BridgeError):
            bridge.resolve_pinned_web_skill(bad, repo_root=REPO_ROOT)

    fake_skill_dir = tmp_path / "skills" / "web" / "tampered-skill"
    fake_skill_dir.mkdir(parents=True)
    (fake_skill_dir / "SKILL.md").write_text("---\nname: tampered-skill\ndescription: x\n---\n# Result:\n", encoding="utf-8")
    (fake_skill_dir / "manifest.json").write_text(json.dumps({
        "skill_name": "tampered-skill",
        "skill_version": "1.0.0",
        "template_file": "SKILL.md",
        "template_sha256": "0" * 64,
        "slot_allowlist": ["02_ACTIVE_TASK.txt"],
        "result_schema_version": "1",
        "read_only": True,
        "install_mode": "manual_ui_only",
    }), encoding="utf-8")
    with pytest.raises(bridge.BridgeError, match="verification failed"):
        bridge.resolve_pinned_web_skill("tampered-skill", repo_root=tmp_path)


def test_select_auto_mode_never_routes_skill_or_tool_mode_to_local_llm() -> None:
    with mock.patch.object(bridge, "_local_llm_probe_ok", return_value=True), \
         mock.patch.object(bridge, "_is_local_llm_reachable", return_value=True), \
         mock.patch.object(web_relay, "is_browser_harness_available", return_value=False), \
         mock.patch.object(bridge, "_playwright_available", return_value=False), \
         mock.patch.object(web_relay, "is_ego_browser_available", return_value=True):
        mode_plain, _ = bridge.select_auto_mode(prompt_chars=50, local_llm_auto=True)
        assert mode_plain == "local-llm"

        mode_dr, _ = bridge.select_auto_mode(prompt_chars=50, local_llm_auto=True, tool_mode="deep_research")
        assert mode_dr == "ego-browser"

        mode_skill, _ = bridge.select_auto_mode(prompt_chars=50, local_llm_auto=True, skill_name="agy-bridge-auditor")
        assert mode_skill == "ego-browser"


def test_preview_includes_tool_mode_and_skill_and_fails_closed() -> None:
    parser = bridge.build_parser()
    ns = parser.parse_args(["run", "--preview", "--skill", "agy-bridge-auditor", "--tool-mode", "canvas", "Inspect module"])
    receipt = bridge.cmd_run(ns)
    assert receipt["verdict"] == "PREVIEW_OK"
    assert receipt["network_io"] is False
    assert receipt["target"]["tool_mode"] == "canvas"
    assert receipt["target"]["skill"] == "agy-bridge-auditor"
    assert "tool_mode=canvas" in receipt["human_summary"]
    assert "skill=/agy-bridge-auditor" in receipt["human_summary"]

    ns_bad = parser.parse_args(["run", "--preview", "--skill", "not-a-pinned-skill", "Inspect module"])
    with pytest.raises(bridge.BridgeError, match="Unknown or unpinned --skill"):
        bridge.cmd_run(ns_bad)


def test_fast_run_threads_skill_and_archives_canvas_artifact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGY_BRIDGE_NO_LAUNCH", raising=False)
    captured: Dict[str, Any] = {}

    def fake_warm_pool(**kw: Any) -> Dict[str, Any]:
        captured.update(kw)
        aod = Path(kw["assets_out_dir"])
        aod.mkdir(parents=True, exist_ok=True)
        art = aod / "canvas_artifact.html"
        art.write_text("<!DOCTYPE html><html><body>OK</body></html>", encoding="utf-8")
        return {
            "result_md": f"# Result: {kw['task_id']}\n\nCanvas artifact generated.",
            "selected_model": kw["model"],
            "fallback_used": False,
            "warm_pool": True,
            "latency_s": 1.2,
            "saved_assets": [str(art)],
            "chat_url": "https://gemini.google.com/app/test",
        }

    with mock.patch.object(bridge, "_effective_no_launch_from_policy", return_value=False), \
         mock.patch.object(bridge, "_should_use_warm_pool", return_value=True), \
         mock.patch.object(relay_daemon, "relay_via_warm_pool", side_effect=fake_warm_pool), \
         mock.patch.object(web_relay, "is_browser_harness_available", return_value=False), \
         mock.patch.object(bridge, "_playwright_available", return_value=False), \
         mock.patch.object(web_relay, "is_ego_browser_available", return_value=True):
        out = bridge._execute_fast_run_spec(
            root=tmp_path,
            remote="gdrive:TEST",
            sync=False,
            async_sync=False,
            title="Canvas Skill Test",
            instructions="Generate demo HTML",
            task_type="research",
            model="4 Neon",
            thinking="XHigh",
            mode="ego-browser",
            transport="auto",
            writeback="dom",
            tool_mode="canvas",
            skill="agy-bridge-auditor",
            timeout=180,
            cdp_url=bridge.DEFAULT_CDP_URL,
            llm_url=bridge.DEFAULT_LLM_URL,
            llm_model=bridge.DEFAULT_LLM_MODEL,
            wait_allow_seconds=5.0,
            upload_timeout=30.0,
            debug_upload=False,
            synthetic=True,
            gem_slots=False,
            cold=False,
            strict_warm_pool=True,
            pool_size=2,
            preset=None,
            compact=None,
            full_stdout=True,
            model_explicit=True,
            no_cache=False,
            prefer_local_llm=False,
            reuse_existing=False,
            no_launch=False,
            active_port_file=None,
            sync_skipped_reason="no_sync",
        )

    assert captured["tool_mode"] == "canvas"
    assert captured["skill_name"] == "agy-bridge-auditor"
    assert out["status"] == "OK"
    assert out["tool_mode"] == "canvas"
    assert out["skill"] == "agy-bridge-auditor"
    assert out["response_cache_hit"] is False
    saved = out.get("saved_assets") or []
    assert len(saved) == 1
    assert saved[0].endswith("/assets/canvas_artifact.html")
    assert Path(saved[0]).is_file()
    assert "<html><body>OK</body></html>" in Path(saved[0]).read_text(encoding="utf-8")


def test_explicit_non_web_mode_rejects_skill_and_tool_mode(tmp_path: Path) -> None:
    parser = bridge.build_parser()
    for bad_mode in ("local-llm", "http-api", "cdp", "bundle"):
        ns = parser.parse_args(["--bridge-root", str(tmp_path), "--no-sync", "run", "--mode", bad_mode, "--tool-mode", "canvas", "Build widget"])
        with pytest.raises(bridge.BridgeError, match="cannot be combined with --skill or --tool-mode"):
            bridge.cmd_run(ns)


def test_dom_v5_regression_guards_monaco_and_reverse_confirm() -> None:
    harness = r"""
const domSrc = __DOM_SRC__;
class MockEl {
  constructor(tag, opts = {}) {
    this.tagName = tag.toUpperCase();
    this.nodeType = 1;
    this.innerText = opts.text || "";
    this.textContent = opts.text || "";
    this.attrs = Object.assign({}, opts.attrs || {});
    this.clicked = 0;
    this.disabled = false;
    this._inSidebar = Boolean(opts.inSidebar);
  }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
  getBoundingClientRect() { return { width: 120, height: 32 }; }
  closest(sel) {
    if (this._inSidebar && sel.includes("sidenav")) return this;
    return null;
  }
  click() { this.clicked += 1; }
  querySelectorAll() { return []; }
  querySelector() { return null; }
}
global.window = {
  monaco: {
    editor: {
      getModels: () => [{ getValue: () => "<html>stale</html>", getLanguageId: () => "html" }],
    },
  },
};
global.location = { href: "https://gemini.google.com/app/test", pathname: "/app/test" };
global.getComputedStyle = () => ({ display: "block", visibility: "visible", opacity: "1", pointerEvents: "auto" });
const oldBtn = new MockEl("button", { text: "Start research" });
const newBtn = new MockEl("button", { text: "Start research" });
const otherSkill = new MockEl("div", { text: "other-skill\nRuns agy-bridge-auditor internally" });
const realSkill = new MockEl("div", { text: "agy-bridge-auditor\nAuditor skill" });
let showSecondBtn = false;
global.document = {
  readyState: "complete",
  body: new MockEl("body"),
  querySelectorAll: (sel) => {
    if (sel.includes("start-research")) return showSecondBtn ? [oldBtn, newBtn] : [oldBtn];
    if (sel.includes('[role="listbox"] [role="option"]')) return [otherSkill, realSkill];
    return [];
  },
  querySelector: () => null,
};
const api = eval("(" + domSrc + ")")(null);
const c1 = api.confirmResearchPlan();
showSecondBtn = true;
const c2 = api.confirmResearchPlan();
const canvasNoPanel = api.extractCanvasArtifact({});
const skillPick = api.selectSkillSlash({ skillName: "agy-bridge-auditor" });
console.log(JSON.stringify({
  c1Clicked: c1.clicked,
  c2Clicked: c2.clicked,
  oldClicks: oldBtn.clicked,
  newClicks: newBtn.clicked,
  canvasFound: canvasNoPanel.found,
  skillOk: skillPick.ok,
  otherClicks: otherSkill.clicked,
  realClicks: realSkill.clicked,
}));
""".replace("__DOM_SRC__", json.dumps(gemini_dom_js.AGY_DOM_JS))
    res = _run_node(harness)
    assert res["c1Clicked"] is True and res["oldClicks"] == 1
    assert res["c2Clicked"] is True and res["newClicks"] == 1
    assert res["canvasFound"] is False
    assert res["skillOk"] is True and res["otherClicks"] == 0 and res["realClicks"] == 1


def test_select_auto_mode_never_routes_skill_or_tool_mode_to_cdp() -> None:
    with mock.patch.object(bridge, "_local_llm_probe_ok", return_value=False), \
         mock.patch.object(web_relay, "is_browser_harness_available", return_value=False), \
         mock.patch.object(bridge, "_playwright_available", return_value=True), \
         mock.patch.object(bridge, "_probe_cdp_reachable", return_value=True), \
         mock.patch.object(web_relay, "is_ego_browser_available", return_value=True):
        m_plain, _ = bridge.select_auto_mode(prompt_chars=50, local_llm_auto=False)
        assert m_plain == "cdp"

        m_skill, _ = bridge.select_auto_mode(prompt_chars=50, local_llm_auto=False, skill_name="agy-bridge-auditor")
        assert m_skill == "ego-browser"

        m_tool, _ = bridge.select_auto_mode(prompt_chars=50, local_llm_auto=False, tool_mode="canvas")
        assert m_tool == "ego-browser"


def test_dom_v5_guards_cancel_dtid_non_monaco_canvas_and_stale_progress() -> None:
    harness = r"""
const domSrc = __DOM_SRC__;
class MockEl {
  constructor(tag, opts = {}) {
    this.tagName = tag.toUpperCase();
    this.nodeType = 1;
    this.innerText = opts.text || "";
    this.textContent = opts.text || "";
    this.attrs = Object.assign({}, opts.attrs || {});
    this.clicked = 0;
    this.disabled = false;
    this._inSidebar = Boolean(opts.inSidebar);
    this._qs = opts.qs || {};
  }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
  getBoundingClientRect() { return { width: 120, height: 32 }; }
  closest(sel) { return (this._inSidebar && sel.includes("sidenav")) ? this : null; }
  click() { this.clicked += 1; }
  querySelectorAll(sel) { return this._qs[sel] || []; }
  querySelector(sel) { const a = this.querySelectorAll(sel); return a.length ? a[0] : null; }
}
global.window = {
  monaco: { editor: { getModels: () => [{ getValue: () => "<html>STALE_MONACO</html>", getLanguageId: () => "html" }] } },
};
global.location = { href: "https://gemini.google.com/app/test", pathname: "/app/test" };
global.getComputedStyle = () => ({ display: "block", visibility: "visible", opacity: "1", pointerEvents: "auto" });
const cancelBtn = new MockEl("button", { text: "Cancel", attrs: { "data-test-id": "start-research-cancel" } });
const sidebarBtn = new MockEl("button", { text: "Start research", inSidebar: true });
const docNode = new MockEl("div", { text: "# Doc Canvas\nActual body" });
const mdPanel = new MockEl("immersive-editor", { text: "# Doc Canvas\nActual body", qs: { '.markdown, .document-content, [data-test-id*="document" i]': [docNode] } });
const doneBar = new MockEl("mat-progress-bar", { attrs: { "aria-valuenow": "100" } });
const resp = new MockEl("model-response", { text: "Done response" });
global.document = {
  readyState: "complete",
  body: new MockEl("body"),
  querySelectorAll: (sel) => {
    if (sel.includes("start-research")) return [sidebarBtn, cancelBtn];
    if (sel.includes("immersive-editor")) return [mdPanel];
    if (sel.includes("model-response")) return [resp];
    if (sel.includes("research-progress") || sel.includes("mat-progress-bar")) return [doneBar];
    return [];
  },
  querySelector: () => null,
};
const api = eval("(" + domSrc + ")")(null);
const c = api.confirmResearchPlan();
const art = api.extractCanvasArtifact({});
const st = api.settleCheck({ minIndex: 0 });
console.log(JSON.stringify({ clicked: c.clicked, cancelClicks: cancelBtn.clicked, sideClicks: sidebarBtn.clicked, artContent: art.content, hasSpinner: st.hasSpinner }));
""".replace("__DOM_SRC__", json.dumps(gemini_dom_js.AGY_DOM_JS))
    res = _run_node(harness)
    assert res["clicked"] is False and res["cancelClicks"] == 0 and res["sideClicks"] == 0
    assert "STALE_MONACO" not in res["artContent"] and "Actual body" in res["artContent"]
    assert res["hasSpinner"] is False
