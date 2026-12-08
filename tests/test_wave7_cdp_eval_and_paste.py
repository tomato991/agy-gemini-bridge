#!/usr/bin/env python3
"""Offline unit and regression tests for Wave 7 Quill paste, local CDP timeout isolation, and harness hardening."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import gemini_dom_js  # noqa: E402
import web_relay  # noqa: E402


def _run_node_json(js_script: str, payload: Dict[str, Any]) -> Any:
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node binary not available")
    proc = subprocess.run(
        [node_bin, "-e", js_script],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"node failed: {proc.stderr or proc.stdout}"
    return json.loads(proc.stdout.strip())


_PASTE_AND_CLEAR_NODE_HARNESS = r"""
const fs = require("node:fs");
const cfg = JSON.parse(fs.readFileSync(0, "utf8"));
const execCalls = [];
const dispatched = [];

function makeEl(kind) {
  let _text = cfg.initialText || "";
  let _html = cfg.initialHtml || "";
  let _val = cfg.initialValue || "";
  const classes = new Set(kind === "ql" ? ["ql-editor"] : []);
  const el = {
    tagName: kind === "textarea" ? "TEXTAREA" : "DIV",
    classList: { contains: (c) => classes.has(c) },
    focus: () => {},
    dispatchEvent: (ev) => {
      dispatched.push({ type: ev.type, inputType: ev.inputType || "", bubbles: Boolean(ev.bubbles) });
      if (ev.type === "paste" && !cfg.rejectPaste && ev.clipboardData) {
        _text = ev.clipboardData.getData("text/plain");
      }
      return true;
    },
  };
  Object.defineProperty(el, "textContent", {
    get: () => _text,
    set: (v) => { _text = String(v); },
  });
  Object.defineProperty(el, "innerText", {
    get: () => _text,
    set: (v) => { _text = String(v); },
  });
  Object.defineProperty(el, "innerHTML", {
    get: () => _html,
    set: (v) => { _html = String(v); _text = ""; },
  });
  Object.defineProperty(el, "value", {
    get: () => _val,
    set: (v) => { _val = String(v); },
  });
  return el;
}

const el = makeEl(cfg.kind);
global.window = {
  HTMLTextAreaElement: { prototype: {} },
  getSelection: () => ({ removeAllRanges: () => {}, addRange: () => {} }),
};
global.document = {
  querySelector: (sel) => {
    if (cfg.kind === "ql" && sel === ".ql-editor") return el;
    if (cfg.kind === "plain" && sel === 'div[contenteditable="true"]') return el;
    if (cfg.kind === "textarea" && sel === "textarea") return el;
    return null;
  },
  createRange: () => ({ selectNodeContents: () => {} }),
  execCommand: (cmd, _ui, val) => {
    execCalls.push({ cmd, val });
    if (cmd === "delete") { el.textContent = ""; return true; }
    if (cmd === "insertText" && !cfg.rejectExec) { el.textContent = String(val || ""); return true; }
    return false;
  },
};
global.Event = class Event { constructor(t, o) { this.type = t; Object.assign(this, o || {}); } };
global.InputEvent = class InputEvent extends global.Event {};
global.DataTransfer = class DataTransfer {
  constructor() { this.m = {}; }
  setData(k, v) { this.m[k] = v; }
  getData(k) { return this.m[k] || ""; }
};
global.ClipboardEvent = class ClipboardEvent extends global.Event {};

const fn = eval("(" + cfg.fnSrc + ")");
const res = fn({ selectors: cfg.selectors || ['div[contenteditable="true"]', "textarea"], text: cfg.text });
process.stdout.write(JSON.stringify({
  res,
  execCalls,
  dispatched,
  finalText: el.textContent,
  finalHtml: el.innerHTML,
  finalValue: el.value,
}));
"""


def test_wave7_paste_and_clear_js_fast_quill_and_legacy_contracts() -> None:
    assert "ClipboardEvent" in gemini_dom_js.INSERT_TEXT_JS
    assert "DataTransfer" in gemini_dom_js.INSERT_TEXT_JS
    assert "execCommand" in gemini_dom_js.INSERT_TEXT_JS
    assert "ClipboardEvent" in gemini_dom_js.SYNTHETIC_PASTE_JS
    assert "DataTransfer" in gemini_dom_js.SYNTHETIC_PASTE_JS
    assert "deleteContentBackward" in gemini_dom_js.CLEAR_EDITOR_JS

    # .ql-editor single-line and multiline use O(1) dom_text_fast and skip execCommand/ClipboardEvent
    for sample in ("short line", "line1\nline2", "x" * 700):
        for fn_src in (gemini_dom_js.INSERT_TEXT_JS, gemini_dom_js.SYNTHETIC_PASTE_JS):
            out = _run_node_json(
                _PASTE_AND_CLEAR_NODE_HARNESS,
                {"kind": "ql", "fnSrc": fn_src, "text": sample},
            )
            assert out["res"]["ok"] is True
            assert out["res"]["method"] == "dom_text_fast"
            assert out["res"]["text"] == sample
            assert out["execCalls"] == []
            assert any(ev["type"] == "input" and ev["inputType"] == "insertText" for ev in out["dispatched"])

    # Non-Quill short single-line preserves synthetic_paste -> execCommand fallback contract
    out_plain = _run_node_json(
        _PASTE_AND_CLEAR_NODE_HARNESS,
        {"kind": "plain", "fnSrc": gemini_dom_js.INSERT_TEXT_JS, "text": "hello"},
    )
    assert out_plain["res"] == {"ok": True, "method": "synthetic_paste", "length": 5, "text": "hello"}

    out_exec = _run_node_json(
        _PASTE_AND_CLEAR_NODE_HARNESS,
        {"kind": "plain", "fnSrc": gemini_dom_js.INSERT_TEXT_JS, "text": "hello", "rejectPaste": True},
    )
    assert out_exec["res"] == {"ok": True, "method": "execCommand", "length": 5, "text": "hello"}
    assert out_exec["execCalls"][-1] == {"cmd": "insertText", "val": "hello"}

    # Non-Quill multiline/long also routes to dom_text_fast
    out_plain_ml = _run_node_json(
        _PASTE_AND_CLEAR_NODE_HARNESS,
        {"kind": "plain", "fnSrc": gemini_dom_js.INSERT_TEXT_JS, "text": "a\nb"},
    )
    assert out_plain_ml["res"]["method"] == "dom_text_fast"

    # Textarea branch remains intact
    out_ta = _run_node_json(
        _PASTE_AND_CLEAR_NODE_HARNESS,
        {"kind": "textarea", "fnSrc": gemini_dom_js.INSERT_TEXT_JS, "text": "ta-text"},
    )
    assert out_ta["res"] == {"ok": True, "method": "textarea_value", "length": 7, "text": "ta-text"}

    # CLEAR_EDITOR_JS fast-clears .ql-editor without execCommand("delete")
    out_clr_ql = _run_node_json(
        _PASTE_AND_CLEAR_NODE_HARNESS,
        {"kind": "ql", "fnSrc": gemini_dom_js.CLEAR_EDITOR_JS, "initialText": "stale"},
    )
    assert out_clr_ql["res"] is True
    assert out_clr_ql["finalHtml"] == "<p><br></p>"
    assert out_clr_ql["execCalls"] == []
    assert any(ev["inputType"] == "deleteContentBackward" for ev in out_clr_ql["dispatched"])

    # CLEAR_EDITOR_JS keeps execCommand("delete") fallback for non-Quill editors
    out_clr_plain = _run_node_json(
        _PASTE_AND_CLEAR_NODE_HARNESS,
        {"kind": "plain", "fnSrc": gemini_dom_js.CLEAR_EDITOR_JS, "initialText": "stale"},
    )
    assert out_clr_plain["res"] is True
    assert out_clr_plain["execCalls"] == [{"cmd": "delete", "val": None}]


class _FakeInsertTransport:
    """Public transport double for GeminiRelayDriver.insert_and_send_harness."""

    def __init__(self, *, primary_ok: bool = False, read_text: Optional[str] = None) -> None:
        self.primary_ok = primary_ok
        self.read_text = read_text
        self.editor_text = ""
        self.cdp_calls: List[tuple] = []
        self.eval_calls: List[str] = []
        self.chunks: List[str] = []
        self.chunks_deleted = False
        self.send_clicked = False

    def sleep(self, _s: float) -> None:
        return None

    def poll_until(self, pred: Any, _max_s: float = 5.0, _iv: float = 0.3) -> Any:
        return pred()

    def dispatch_key(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def cdp(self, method: str, _response_timeout: float = 30.0, **params: Any) -> Any:
        self.cdp_calls.append((method, params))
        if method == "Input.insertText":
            self.editor_text += str(params.get("text") or "")
        return {}

    def call_js(self, expr: str, arg: Any = None, timeout_s: float = 30.0) -> Any:
        return self.eval_js(expr, arg=arg, timeout_s=timeout_s)

    def eval_js(self, expr: str, arg: Any = None, timeout_s: float = 30.0) -> Any:
        self.eval_calls.append(expr)
        if expr == gemini_dom_js.INSERT_TEXT_JS:
            txt = str((arg or {}).get("text") or "")
            if self.primary_ok:
                self.editor_text = txt
                return {"ok": True, "method": "dom_text_fast", "length": len(txt), "text": txt}
            return {"ok": False, "reason": "forced_fail", "text": ""}
        if expr == gemini_dom_js.CLEAR_EDITOR_JS:
            self.editor_text = ""
            return True
        if expr == "window.__agyPromptChunks = []":
            self.chunks = []
            self.chunks_deleted = False
            return []
        if "window.__agyPromptChunks || []).push" in expr:
            self.chunks.append(str(arg or ""))
            return len(self.chunks)
        if expr == "delete window.__agyPromptChunks":
            self.chunks = []
            self.chunks_deleted = True
            return True
        if "window.__agyPromptChunks" in expr and "INSERT_TEXT_JS" not in expr and "createElement(\"p\")" not in expr:
            joined = "".join(self.chunks)
            self.chunks = []
            self.chunks_deleted = True
            if self.primary_ok:
                self.editor_text = joined
                return {"ok": True, "method": "dom_text_fast", "length": len(joined), "tail": joined[-256:]}
            return {"ok": False, "method": "dom_text_fast", "length": 0, "tail": ""}
        if 'document.createElement("p")' in expr and "insertFromPaste" in expr:
            if "window.__agyPromptChunks" in expr:
                txt = "".join(self.chunks)
                self.chunks = []
                self.chunks_deleted = True
            else:
                txt = str((arg or {}).get("text") or "")
            self.editor_text = txt
            return True
        if expr == gemini_dom_js.READ_EDITOR_TEXT_JS or "READ_EDITOR_TEXT_JS" in expr or "found:" in expr:
            out_txt = self.editor_text if self.read_text is None else self.read_text
            if "tail:" in expr:
                return {"found": True, "length": len(out_txt), "tail": out_txt[-256:]}
            return {"found": True, "text": out_txt}
        if expr == gemini_dom_js.TAG_BASELINE_TURNS_JS:
            return {"count": 0, "fp": ""}
        if "querySelectorAll('model-response').length" in expr:
            return 0
        if "clickSendButton()" in expr:
            self.send_clicked = True
            return True
        if "isStopActive()" in expr:
            return True
        return None


def test_wave7_insert_and_send_harness_avoids_input_insert_text_for_multiline_or_long() -> None:
    # 1) Multiline fallback avoids Input.insertText and retries single-<p> DOM insertion
    tr_ml = _FakeInsertTransport(primary_ok=False)
    drv_ml = web_relay.GeminiRelayDriver(tr_ml)
    drv_ml.insert_and_send_harness("hello\nworld")
    assert not any(m == "Input.insertText" for m, _ in tr_ml.cdp_calls)
    assert any('document.createElement("p")' in e and "insertFromPaste" in e for e in tr_ml.eval_calls)
    assert tr_ml.send_clicked is True

    # 2) Large >24KB payload fallback stages via __agyPromptChunks, uses single-<p> DOM, cleans up chunks, never calls Input.insertText
    big_text = ("A" * 100 + "\n") * 300
    tr_big = _FakeInsertTransport(primary_ok=False)
    drv_big = web_relay.GeminiRelayDriver(tr_big)
    drv_big.insert_and_send_harness(big_text)
    assert not any(m == "Input.insertText" for m, _ in tr_big.cdp_calls)
    assert any('document.createElement("p")' in e and "window.__agyPromptChunks" in e for e in tr_big.eval_calls)
    assert tr_big.chunks_deleted is True
    assert tr_big.send_clicked is True

    # 3) Tiny single-line fallback (empty text -> payload is single-line canary <= 2048 chars) still uses Input.insertText
    tr_tiny = _FakeInsertTransport(primary_ok=False)
    drv_tiny = web_relay.GeminiRelayDriver(tr_tiny)
    drv_tiny.insert_and_send_harness("")
    assert any(m == "Input.insertText" for m, _ in tr_tiny.cdp_calls)
    assert tr_tiny.send_clicked is True

    # 4) Fail-closed when EOF canary is missing after fallback
    tr_trunc = _FakeInsertTransport(primary_ok=False, read_text="truncated without canary")
    drv_trunc = web_relay.GeminiRelayDriver(tr_trunc)
    with pytest.raises(RuntimeError, match="missing EOF canary"):
        drv_trunc.insert_and_send_harness("line1\nline2")
    assert tr_trunc.send_clicked is False


def test_wave7_local_cdp_error_and_rate_limit_circuit_breaker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local_msgs = (
        "Runtime.evaluate timed out after 30s waiting for the daemon",
        "Input.insertText timed out after 15s",
        "Execution context was destroyed",
        "Cannot find context with specified id",
        "Target closed",
        "Session closed",
        "timeout_waiting_for_gemini_ready(url=https://gemini.google.com/app)",
    )
    for msg in local_msgs:
        assert web_relay.is_local_cdp_error(msg) is True
        assert web_relay.is_rate_limit_or_challenge_error(msg) is False

    challenge_msgs = (
        "redirect:https://www.google.com/sorry/index?continue=https://gemini.google.com",
        "HTTP 302 to /sorry?q=abc",
        "429 Too Many Requests",
        "auth_gate:captcha detected",
    )
    for msg in challenge_msgs:
        assert web_relay.is_rate_limit_or_challenge_error(msg) is True
        assert web_relay.is_local_cdp_error(msg) is False

    assert web_relay.is_rate_limit_or_challenge_error("sorry_not_a_match") is False
    assert "submit_not_accepted" in web_relay._CB_EXCLUDED_ERROR_TOKENS

    broot = tmp_path / "cb_bus"
    for _ in range(5):
        web_relay.record_browser_slot_failure(broot, 6, "Runtime.evaluate timed out after 30s waiting for the daemon")
    assert web_relay.get_effective_parallel_tabs(broot, 6) == (6, 0.0)

    fake_harness = tmp_path / "browser-harness"
    fake_harness.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_harness.chmod(0o755)
    monkeypatch.setenv("AGY_BRIDGE_BROWSER_HARNESS", str(fake_harness))

    def _cp(payload: Dict[str, Any]) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(
            [str(fake_harness)],
            0,
            stdout="AGY_RELAY_RESULT_JSON:" + json.dumps(payload) + "\n",
            stderr="",
        )

    for _ in range(4):
        with mock.patch.object(
            web_relay.subprocess,
            "run",
            return_value=_cp({"ok": False, "timeout_error": True, "error": "Runtime.evaluate timed out after 30s waiting for the daemon"}),
        ):
            with pytest.raises(web_relay.WebRelayTimeoutError):
                web_relay.relay_via_browser_harness("t_w7_local", "hi", bridge_root=broot, max_parallel_tabs=6, pace_seconds=0.0)
    assert web_relay.get_effective_parallel_tabs(broot, 6) == (6, 0.0)

    with mock.patch.object(
        web_relay.subprocess,
        "run",
        return_value=_cp({"ok": False, "error": "redirect:https://www.google.com/sorry/index"}),
    ):
        with pytest.raises(web_relay.WebRelayError):
            web_relay.relay_via_browser_harness("t_w7_sorry", "hi", bridge_root=broot, max_parallel_tabs=6, pace_seconds=0.0)
    eff, cd = web_relay.get_effective_parallel_tabs(broot, 6)
    assert eff == 3
    assert cd > 0.0


def test_wave7_loopback_no_proxy_env_strips_and_restores(monkeypatch: pytest.MonkeyPatch) -> None:
    proxy_keys = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
    for idx, key in enumerate(proxy_keys):
        if idx % 2 == 0:
            monkeypatch.setenv(key, f"http://127.0.0.1:{7890 + idx}")
        else:
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("NO_PROXY", "corp.internal")
    monkeypatch.delenv("no_proxy", raising=False)

    with web_relay._loopback_no_proxy_env():
        for key in proxy_keys:
            assert key not in os.environ
        assert os.environ["NO_PROXY"] == "corp.internal,127.0.0.1,localhost,::1"
        assert os.environ["no_proxy"] == "127.0.0.1,localhost,::1"

    assert os.environ["NO_PROXY"] == "corp.internal"
    assert "no_proxy" not in os.environ
    for idx, key in enumerate(proxy_keys):
        if idx % 2 == 0:
            assert os.environ[key] == f"http://127.0.0.1:{7890 + idx}"
        else:
            assert key not in os.environ

    with pytest.raises(RuntimeError, match="boom"):
        with web_relay._loopback_no_proxy_env():
            assert "HTTP_PROXY" not in os.environ
            raise RuntimeError("boom")

    assert os.environ["HTTP_PROXY"] == "http://127.0.0.1:7890"
    assert "HTTPS_PROXY" not in os.environ


def test_wave7_detached_hook_and_harness_script_invariants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hook_check_js = r"""
const fs = require("node:fs");
const cfg = JSON.parse(fs.readFileSync(0, "utf8"));
const origInputClick = function() { return "orig_input_click"; };
const origHtmlClick = function() { return "orig_html_click"; };
const origShowPicker = function() { return "orig_show_picker"; };
const origShowOpen = async function() { return ["orig_handle"]; };

function HTMLInputElement() {}
HTMLInputElement.prototype.click = origInputClick;
HTMLInputElement.prototype.showPicker = origShowPicker;
function HTMLElement() {}
HTMLElement.prototype.click = origHtmlClick;

const bodyChildren = [];
const hostAppended = [];
const document = {
  body: { appendChild: (n) => { bodyChildren.push(n); } },
  getElementById: (id) => bodyChildren.find((n) => n.id === id) || null,
  createElement: (tag) => ({
    tagName: tag.toUpperCase(),
    id: "",
    style: {},
    setAttribute: () => {},
    appendChild: (c) => { hostAppended.push(c); },
    querySelector: () => null,
    remove: () => {
      const idx = bodyChildren.findIndex((n) => n.id === "__agy_detached_upload_host");
      if (idx >= 0) bodyChildren.splice(idx, 1);
    },
  }),
};

global.HTMLInputElement = HTMLInputElement;
global.HTMLElement = HTMLElement;
global.document = document;
global.window = { showOpenFilePicker: origShowOpen };

eval(cfg.hook);
const detachedFileInput = { tagName: "INPUT", type: "file", isConnected: false, setAttribute: () => {} };
HTMLInputElement.prototype.click.call(detachedFileInput);
const capturedAfterInputClick = global.window.__agyCapturedFileInput === detachedFileInput;
global.window.__agyCapturedFileInput = null;
HTMLElement.prototype.click.call(detachedFileInput);
const capturedAfterHtmlClick = global.window.__agyCapturedFileInput === detachedFileInput;
global.window.__agyCapturedFileInput = null;
HTMLInputElement.prototype.showPicker.call(detachedFileInput);
const capturedAfterShowPicker = global.window.__agyCapturedFileInput === detachedFileInput;
const openRes = global.window.showOpenFilePicker();

eval(cfg.restore);
Promise.resolve(openRes).then((picked) => {
  process.stdout.write(JSON.stringify({
    capturedAfterInputClick,
    capturedAfterHtmlClick,
    capturedAfterShowPicker,
    picked,
    restoredInputClick: HTMLInputElement.prototype.click === origInputClick,
    restoredHtmlClick: HTMLElement.prototype.click === origHtmlClick,
    restoredShowPicker: HTMLInputElement.prototype.showPicker === origShowPicker,
    restoredShowOpen: global.window.showOpenFilePicker === origShowOpen,
    hostCountAfterRestore: bodyChildren.length,
  }));
});
"""
    js_out = _run_node_json(
        hook_check_js,
        {
            "hook": web_relay._JS_SNIPPETS["detached_hook"],
            "restore": web_relay._JS_SNIPPETS["detached_restore"],
        },
    )
    assert js_out == {
        "capturedAfterInputClick": True,
        "capturedAfterHtmlClick": True,
        "capturedAfterShowPicker": True,
        "picked": [],
        "restoredInputClick": True,
        "restoredHtmlClick": True,
        "restoredShowPicker": True,
        "restoredShowOpen": True,
        "hostCountAfterRestore": 0,
    }

    script = web_relay._build_browser_harness_relay_script(
        task_id="t_w7_script",
        task_text="hello",
        candidates=["4 Neon"],
        timeout=30,
    )
    assert "Page.setInterceptFileChooserDialog" in script
    reset_idx = script.index("def _reset_to_new_chat")
    reset_blk = script[reset_idx : reset_idx + 500]
    assert "__agy_detached_upload_host" in reset_blk
    assert "__agyCapturedFileInput" in reset_blk
    reset_end = script.index("\ntid, started", reset_idx)
    reset_full = script[reset_idx:reset_end]
    for sym in ("HTMLInputElement.prototype.click", "HTMLElement.prototype.click", "HTMLInputElement.prototype.showPicker", "window.showOpenFilePicker"):
        assert sym in reset_full

    # Behavioral execution of _close_tab_now, outer except chat_url, and mid_stop guard in generated harness script
    monkeypatch.setattr(web_relay.os, "getuid", lambda: 99999992)
    monkeypatch.setattr(web_relay.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path / "fake_home"))

    # Case 1: _close_tab_now does NOT unmark if closeTarget fails AND target is still live
    ipc_dir = web_relay._resolve_relay_ipc_dir(create=True)

    def _cdp_close_fail(method: str, **kw: Any) -> Any:
        if method == "Target.createTarget":
            return {"targetId": "tab-stuck"}
        if method == "Target.attachToTarget":
            return {"sessionId": "sid-1"}
        if method == "Target.closeTarget":
            raise RuntimeError("closeTarget failed")
        if method == "Target.getTargets":
            return {"targetInfos": [{"targetId": "tab-stuck"}]}
        if method == "Page.navigate":
            raise RuntimeError("boom_after_open")
        return {}

    emitted_1: List[str] = []
    ns_1: Dict[str, Any] = {
        "cdp": _cdp_close_fail,
        "list_tabs": lambda **kw: [],
        "current_tab": lambda: {},
        "switch_tab": lambda tid: None,
        "activate_tab": lambda tid: None,
        "goto_url": lambda u: None,
        "close_tab": lambda tid: None,
        "js": lambda e: None,
        "wait": lambda s: None,
        "upload_file": lambda *a, **kw: None,
        "dispatch_key": lambda *a, **kw: None,
    }
    monkeypatch.setenv("AGY_BRIDGE_COLD", "1")
    with mock.patch("builtins.print", side_effect=lambda *a, **kw: emitted_1.append(" ".join(str(x) for x in a))):
        exec(compile(script, "<harness_w7_case1>", "exec"), ns_1)
    parsed_1 = web_relay._parse_harness_result_stdout("\n".join(emitted_1))
    assert parsed_1 is not None and parsed_1["ok"] is False
    assert parsed_1["chat_url"] == ""
    assert ns_1["tid"] is None and ns_1["sid"] is None
    # Still marked in use because closeTarget failed and tab-stuck remained in Target.getTargets
    assert web_relay.unmark_warm_tab_in_use("tab-stuck", ipc_dir=ipc_dir) is True

    # Case 2: mid_stop RuntimeError guarded and outer except emits captured_chat_url
    clock = {"t": 0.0}
    emitted_2: List[str] = []

    def _cdp_mid_stop(method: str, **kw: Any) -> Any:
        if method == "Target.createTarget":
            return {"targetId": "tab-mid"}
        if method == "Target.attachToTarget":
            return {"sessionId": "sid-2"}
        if method == "Target.closeTarget":
            return {"success": True}
        if method == "Runtime.evaluate":
            expr = str(kw.get("expression") or "")
            if "activeIdx" in expr and "hasSpinner" in expr:
                clock["t"] += 200.0
                return {"result": {"value": {"count": 1, "activeIdx": 0, "stopActive": True, "hasSpinner": False, "err": False, "len": 12, "thoughtsLen": 0, "imgCnt": 0, "svgCnt": 0, "sig": "12:0:0:hello", "unclosedFence": False, "href": "https://gemini.google.com/app/chat123456"}}}
            if "authSel" in expr and "accounts.google.com" in expr:
                return {"result": {"value": ""}}
            if "dom_text_fast" in expr and "AGY_EOF_" in expr:
                import re as _re
                m_eof = _re.search(r"<!-- AGY_EOF_[0-9a-f]+ -->", expr)
                txt = "hello\n\n" + (m_eof.group(0) if m_eof else "")
                return {"result": {"value": {"ok": True, "method": "dom_text_fast", "length": len(txt), "text": txt}}}
            if "readyState" in expr and "boxVis" in expr:
                return {"result": {"value": {"boxVis": True, "modeVis": True, "readyState": "complete", "textLen": 200, "bodyLen": 5000, "scripts": 10, "pendingBoq": 0}}}
            if "findModeBtn" in expr or "btn.innerText" in expr:
                return {"result": {"value": "4 Neon\nXHigh"}}
            if expr.strip() == "document.querySelectorAll('model-response').length":
                return {"result": {"value": 0}}
            if "clickSendButton()" in expr:
                return {"result": {"value": True}}
            if "empty ||" in expr:
                return {"result": {"value": True}}
            if "isStopActive()" in expr and "box" in expr:
                return {"result": {"value": True}}
            if "isStopActive()" in expr:
                raise RuntimeError("isStopActive eval failed")
            if "window.__agyResp =" in expr:
                return {"result": {"value": 0}}
            if expr.strip() == "location.href":
                return {"result": {"value": "https://gemini.google.com/app/chat123456"}}
            return {"result": {"value": ""}}
        return {}

    ns_2: Dict[str, Any] = {
        "cdp": _cdp_mid_stop,
        "list_tabs": lambda **kw: [],
        "current_tab": lambda: {},
        "switch_tab": lambda tid: None,
        "activate_tab": lambda tid: None,
        "goto_url": lambda u: None,
        "close_tab": lambda tid: None,
        "js": lambda e: None,
        "wait": lambda s: clock.__setitem__("t", clock["t"] + float(s)),
        "upload_file": lambda *a, **kw: None,
        "dispatch_key": lambda *a, **kw: None,
    }
    with mock.patch("builtins.print", side_effect=lambda *a, **kw: emitted_2.append(" ".join(str(x) for x in a))), mock.patch(
        "time.monotonic", side_effect=lambda: clock["t"]
    ):
        exec(compile(script, "<harness_w7_case2>", "exec"), ns_2)
    parsed_2 = web_relay._parse_harness_result_stdout("\n".join(emitted_2))
    assert parsed_2 is not None
    assert parsed_2["timeout_error"] is True
    assert parsed_2["chat_url"] == "https://gemini.google.com/app/chat123456"

    # Case 3: Outer except emits captured_chat_url and _close_tab_now unmarks when _live_target_ids confirms target is gone
    emitted_3: List[str] = []
    probe_hits = {"n": 0}

    def _cdp_outer_exc(method: str, **kw: Any) -> Any:
        if method == "Target.createTarget":
            return {"targetId": "tab-gone"}
        if method == "Target.attachToTarget":
            return {"sessionId": "sid-3"}
        if method == "Target.closeTarget":
            raise RuntimeError("closeTarget timed out")
        if method == "Target.getTargets":
            return {"targetInfos": []}
        if method == "Runtime.evaluate":
            expr = str(kw.get("expression") or "")
            if "activeIdx" in expr and "hasSpinner" in expr:
                probe_hits["n"] += 1
                if probe_hits["n"] == 1:
                    return {"result": {"value": {"count": 1, "activeIdx": 0, "stopActive": True, "hasSpinner": False, "err": False, "len": 5, "thoughtsLen": 0, "imgCnt": 0, "svgCnt": 0, "sig": "5:0:0:hello", "unclosedFence": False, "href": "https://gemini.google.com/app/chat987654"}}}
                raise RuntimeError("unexpected_probe_crash")
            if "authSel" in expr and "accounts.google.com" in expr:
                return {"result": {"value": ""}}
            if "dom_text_fast" in expr and "AGY_EOF_" in expr:
                import re as _re
                m_eof = _re.search(r"<!-- AGY_EOF_[0-9a-f]+ -->", expr)
                txt = "hello\n\n" + (m_eof.group(0) if m_eof else "")
                return {"result": {"value": {"ok": True, "method": "dom_text_fast", "length": len(txt), "text": txt}}}
            if "readyState" in expr and "boxVis" in expr:
                return {"result": {"value": {"boxVis": True, "modeVis": True, "readyState": "complete", "textLen": 200, "bodyLen": 5000, "scripts": 10, "pendingBoq": 0}}}
            if "findModeBtn" in expr or "btn.innerText" in expr:
                return {"result": {"value": "4 Neon\nXHigh"}}
            if expr.strip() == "document.querySelectorAll('model-response').length":
                return {"result": {"value": 0}}
            if "clickSendButton()" in expr:
                return {"result": {"value": True}}
            if "empty ||" in expr or ("isStopActive()" in expr and "box" in expr):
                return {"result": {"value": True}}
            return {"result": {"value": ""}}
        return {}

    ns_3: Dict[str, Any] = {
        "cdp": _cdp_outer_exc,
        "list_tabs": lambda **kw: [],
        "current_tab": lambda: {},
        "switch_tab": lambda tid: None,
        "activate_tab": lambda tid: None,
        "goto_url": lambda u: None,
        "close_tab": lambda tid: None,
        "js": lambda e: None,
        "wait": lambda s: None,
        "upload_file": lambda *a, **kw: None,
        "dispatch_key": lambda *a, **kw: None,
    }
    with mock.patch("builtins.print", side_effect=lambda *a, **kw: emitted_3.append(" ".join(str(x) for x in a))):
        exec(compile(script, "<harness_w7_case3>", "exec"), ns_3)
    parsed_3 = web_relay._parse_harness_result_stdout("\n".join(emitted_3))
    assert parsed_3 is not None and parsed_3["ok"] is False
    assert parsed_3["chat_url"] == "https://gemini.google.com/app/chat987654"
    assert "unexpected_probe_crash" in parsed_3["error"]
    # Already unmarked because _live_target_ids returned [] confirming tab-gone is absent
    assert web_relay.unmark_warm_tab_in_use("tab-gone", ipc_dir=ipc_dir) is False
