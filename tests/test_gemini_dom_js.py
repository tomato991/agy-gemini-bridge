#!/usr/bin/env python3
"""Clean-room unit & Node.js DOM tests for gemini_dom_js.py and Send/Stop scoping."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import bridge_lint  # noqa: E402
import gemini_dom_js  # noqa: E402
import relay_daemon  # noqa: E402
import web_relay  # noqa: E402

_NODE_HARNESS_JS = r"""
const fs = require("node:fs");
const input = JSON.parse(fs.readFileSync(0, "utf8"));
const modFn = eval("(" + input.fnSrc + ")");

function makeEl(spec, parent) {
  const attrs = Object.assign({}, spec.attrs || {});
  const classes = new Set(spec.classes || []);
  const style = Object.assign({}, spec.style || {});
  const rect = spec.rect || { width: 32, height: 32 };
  const el = {
    tagName: String(spec.tag || "div").toUpperCase(),
    id: spec.id || "",
    disabled: Boolean(spec.disabled),
    isConnected: spec.isConnected !== false,
    innerText: spec.innerText !== undefined ? spec.innerText : "",
    textContent: spec.textContent !== undefined ? spec.textContent : (spec.innerText || ""),
    value: spec.value !== undefined ? spec.value : "",
    style,
    parentElement: parent || null,
    children: [],
    clicked: 0,
    classList: {
      contains: (c) => classes.has(c),
    },
    getAttribute: (k) => (Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null),
    hasAttribute: (k) => Object.prototype.hasOwnProperty.call(attrs, k) && attrs[k] !== null && attrs[k] !== undefined,
    getBoundingClientRect: () => rect,
    click: () => { el.clicked += 1; },
    matches: (selStr) => matchesAny(el, selStr),
    closest: (selStr) => {
      let cur = el;
      while (cur) {
        if (matchesAny(cur, selStr)) return cur;
        cur = cur.parentElement;
      }
      return null;
    },
    querySelectorAll: (selStr) => {
      const out = [];
      const walk = (node) => {
        for (const ch of node.children || []) {
          if (matchesAny(ch, selStr)) out.push(ch);
          walk(ch);
        }
      };
      walk(el);
      return out;
    },
    querySelector: (selStr) => {
      const list = el.querySelectorAll(selStr);
      return list.length ? list[0] : null;
    },
  };
  el._computedStyle = Object.assign(
    { display: "block", visibility: "visible", opacity: "1", pointerEvents: "auto" },
    spec.computedStyle || {}
  );
  for (const chSpec of spec.children || []) {
    el.children.push(makeEl(chSpec, el));
  }
  return el;
}

function matchSimple(el, sel) {
  const s = sel.trim();
  if (!s) return false;
  if (s === "button" || s === "textarea" || s === "form" || s === "main" || s === "body" || s === "html" || s === "nav" || s === "aside") {
    return el.tagName === s.toUpperCase();
  }
  if (s === "bard-sidenav" || s === "mat-sidenav" || s === "mat-sidenav-container" || s === "mat-sidenav-content" || s === "conversation-list" || s === "input-area-v2" || s === "rich-textarea" || s === "chat-window" || s === "model-response" || s === "user-query") {
    return el.tagName === s.toUpperCase();
  }
  if (s === ".input-area-container") return el.classList.contains("input-area-container");
  if (s === ".input-area") return el.classList.contains("input-area");
  if (s === ".text-input-field") return el.classList.contains("text-input-field");
  if (s === ".sidenav-with-history-container") return el.classList.contains("sidenav-with-history-container");
  if (s === ".stop-generating-button") return el.classList.contains("stop-generating-button");
  if (s === "button.send-button") return el.tagName === "BUTTON" && el.classList.contains("send-button");
  if (s === '[role="button"]') return el.getAttribute("role") === "button";
  if (s === '[role="main"]') return el.getAttribute("role") === "main";
  if (s === '[data-test-id="input-area"]') return el.getAttribute("data-test-id") === "input-area";
  if (s === '[data-test-id="sidenav"]') return el.getAttribute("data-test-id") === "sidenav";
  if (s === '[data-test-id="send-button"]') return el.getAttribute("data-test-id") === "send-button";
  if (s === 'button[data-node-type="send-button"]') return el.tagName === "BUTTON" && el.getAttribute("data-node-type") === "send-button";
  if (s === '[data-test-id="stop-button"]') return el.getAttribute("data-test-id") === "stop-button";
  if (s === '[class*="sidenav"]') return Array.from(el._classes || []).some((c) => c.includes("sidenav")) || Boolean(el.getAttribute("class") && el.getAttribute("class").includes("sidenav"));
  if (s === '[class*="sidebar"]') return Boolean(el.getAttribute("class") && el.getAttribute("class").includes("sidebar"));
  if (s === 'rich-textarea [contenteditable="true"]') {
    return el.getAttribute("contenteditable") === "true" && Boolean(el.closest("rich-textarea"));
  }
  if (s === 'div.ql-editor[contenteditable="true"]') {
    return el.tagName === "DIV" && el.classList.contains("ql-editor") && el.getAttribute("contenteditable") === "true";
  }
  if (s === 'div[contenteditable="true"][role="textbox"]') {
    return el.tagName === "DIV" && el.getAttribute("contenteditable") === "true" && el.getAttribute("role") === "textbox";
  }
  return false;
}

function matchesAny(el, selStr) {
  return String(selStr || "").split(",").some((part) => matchSimple(el, part));
}

global.getComputedStyle = (el) => (el && el._computedStyle) || { display: "block", visibility: "visible", opacity: "1", pointerEvents: "auto" };
const rootDoc = makeEl(input.dom, null);
global.document = rootDoc;

const api = modFn();
const ed = api.findActiveEditor();
const compRoot = api.resolveComposerRoot(ed);
const sendBtn = typeof api.findSendButton === "function" ? api.findSendButton() : null;
const stopBtn = api.findStopButton();
const stopActive = api.isStopActive();
const canEnter = typeof api.canDispatchEnter === "function" ? api.canDispatchEnter() : null;
const clickedSend = typeof api.clickSendButton === "function" ? api.clickSendButton() : null;

console.log(JSON.stringify({
  hasEditor: Boolean(ed),
  compRootTag: compRoot ? compRoot.tagName : null,
  sendId: sendBtn ? (sendBtn.id || sendBtn.getAttribute("aria-label") || sendBtn.innerText) : null,
  stopId: stopBtn ? (stopBtn.id || stopBtn.getAttribute("aria-label") || stopBtn.innerText) : null,
  stopActive,
  canEnter,
  clickedSend,
  sendClickedCount: sendBtn ? sendBtn.clicked : 0
}));
"""


def _run_dom_sim(dom_spec: Dict[str, Any], *, fn_src: str = gemini_dom_js.COMPOSER_CONTROLS_JS) -> Dict[str, Any]:
    proc = subprocess.run(
        ["node", "-e", _NODE_HARNESS_JS],
        input=json.dumps({"fnSrc": fn_src, "dom": dom_spec}, ensure_ascii=False),
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    return json.loads(proc.stdout.strip())


def test_exports_node_syntax_cli_and_bind_js() -> None:
    bundle_proc = subprocess.run(
        [sys.executable, "-B", str(REPO_ROOT / "gemini_dom_js.py"), "--json"],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    bundle = json.loads(bundle_proc.stdout)
    assert set(bundle.keys()) == set(gemini_dom_js.EXPORTS.keys())
    node_check = (
        'const d=JSON.parse(require("fs").readFileSync(0,"utf8"));'
        'for(const [k,v] of Object.entries(d)){new Function("return ("+v+")");}'
        'console.log("OK:" + Object.keys(d).length);'
    )
    res = subprocess.run(
        ["node", "-e", node_check],
        input=bundle_proc.stdout,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    assert res.stdout.strip() == f"OK:{len(gemini_dom_js.EXPORTS)}"
    bound = gemini_dom_js.bind_js(gemini_dom_js.FIND_STOP_BUTTON_JS, {"root": None})
    assert bound.startswith("((")
    assert '{"root": null}' in bound


def test_sidebar_more_options_stop_trap_and_disabled_buttons_rejected() -> None:
    # Live production bug: sidebar conversation titled "Gemini Composer Send/Stop Policy"
    # renders <button aria-label="More options for Gemini Composer Send/Stop Policy" style="pointer-events: none">
    dom_sidebar_trap = {
        "tag": "body",
        "children": [
            {
                "tag": "bard-sidenav",
                "children": [
                    {
                        "tag": "button",
                        "id": "sidebar_more_opts",
                        "attrs": {"aria-label": "More options for Gemini Composer Send/Stop Policy"},
                        "style": {"pointerEvents": "none"},
                        "computedStyle": {"pointerEvents": "none"},
                        "rect": {"width": 24, "height": 24},
                    },
                    {
                        "tag": "button",
                        "id": "sidebar_stop_word",
                        "attrs": {"aria-label": "Stop Policy"},
                        "rect": {"width": 24, "height": 24},
                    },
                ],
            },
            {
                "tag": "main",
                "children": [
                    {"tag": "model-response", "innerText": "Previous reply"},
                    {
                        "tag": "input-area-v2",
                        "children": [
                            {
                                "tag": "rich-textarea",
                                "children": [
                                    {
                                        "tag": "div",
                                        "attrs": {"contenteditable": "true", "role": "textbox"},
                                        "innerText": "Audit this diff",
                                    }
                                ],
                            },
                            {
                                "tag": "button",
                                "id": "feedback_btn",
                                "attrs": {"aria-label": "Send feedback"},
                            },
                            {
                                "tag": "button",
                                "id": "disabled_send",
                                "classes": ["send-button", "mat-mdc-button-disabled"],
                                "attrs": {"data-test-id": "send-button", "aria-disabled": "true"},
                            },
                            {
                                "tag": "button",
                                "id": "real_send",
                                "classes": ["send-button"],
                                "attrs": {"data-test-id": "send-button", "aria-label": "Send message"},
                            },
                        ],
                    },
                ],
            },
        ],
    }
    out = _run_dom_sim(dom_sidebar_trap)
    assert out["stopActive"] is False
    assert out["stopId"] is None
    assert out["sendId"] == "real_send"
    assert out["clickedSend"] is True
    assert out["sendClickedCount"] == 1
    assert out["canEnter"] is True

    # Also verify STOP_CONTROLS_JS standalone returns stopActive=False
    out_stop_only = _run_dom_sim(
        {
            "tag": "body",
            "children": [
                dom_sidebar_trap["children"][0],
                {
                    "tag": "main",
                    "children": [
                        {
                            "tag": "input-area-v2",
                            "children": [
                                {
                                    "tag": "rich-textarea",
                                    "children": [{"tag": "div", "attrs": {"contenteditable": "true"}, "innerText": "hi"}],
                                }
                            ],
                        }
                    ],
                },
            ],
        },
        fn_src=gemini_dom_js.STOP_CONTROLS_JS,
    )
    assert out_stop_only["stopActive"] is False
    assert out_stop_only["stopId"] is None


def test_zh_tw_positive_send_and_stop_active_suppresses_enter_and_morphed_send() -> None:
    # zh-TW "Send prompt" (\u50b3\u9001\u63d0\u793a) matches while "Send feedback" is rejected
    dom_zhtw = {
        "tag": "body",
        "children": [
            {
                "tag": "div",
                "classes": ["input-area-container"],
                "children": [
                    {
                        "tag": "div",
                        "classes": ["ql-editor"],
                        "attrs": {"contenteditable": "true"},
                        "innerText": "Review code",
                    },
                    {"tag": "button", "id": "fb_btn", "attrs": {"aria-label": "Send feedback"}},
                    {
                        "tag": "button",
                        "id": "zhtw_send",
                        "attrs": {"aria-label": "\u50b3\u9001\u63d0\u793a"},
                    },
                ],
            }
        ],
    }
    out_tw = _run_dom_sim(dom_zhtw)
    assert out_tw["sendId"] == "zhtw_send"
    assert out_tw["clickedSend"] is True
    assert out_tw["canEnter"] is True

    # Stop-morphed send-button rejects findSendButton, activates findStopButton, and blocks Enter
    dom_generating = {
        "tag": "body",
        "children": [
            {
                "tag": "form",
                "children": [
                    {
                        "tag": "textarea",
                        "value": "Follow-up while generating",
                    },
                    {
                        "tag": "button",
                        "id": "morphed_stop",
                        "classes": ["send-button"],
                        "attrs": {"data-test-id": "stop-button", "aria-label": "Stop response"},
                    },
                ],
            }
        ],
    }
    out_gen = _run_dom_sim(dom_generating)
    assert out_gen["stopActive"] is True
    assert out_gen["stopId"] == "morphed_stop"
    assert out_gen["sendId"] is None
    assert out_gen["clickedSend"] is False
    assert out_gen["canEnter"] is False


def test_upstream_hard_time_fulfilling_and_lint_duplication_guard(tmp_path: Path) -> None:
    harness_js = web_relay._build_browser_harness_relay_script(
        task_id="t_dom_check",
        task_text="Hello",
        candidates=["4 Carbon"],
    )
    ego_js = web_relay._build_ego_browser_relay_script(
        task_id="t_ego_dom",
        task_text="Hello",
        attachments=[],
        assets_out_dir="",
        gemini_url="https://gemini.google.com/app",
        candidates=["4 Carbon"],
        thinking="High",
        timeout=120,
    )
    daemon_js = relay_daemon._build_warm_pool_worker_script(
        worker_sock_path="/tmp/fake.sock",
        task_space_name="test",
        pool_size=1,
        default_gemini_url="https://gemini.google.com/app",
        prewarm_on_start=False,
    )
    for script in (harness_js, ego_js, daemon_js):
        assert "i'm having a hard time fulfilling your request" in script
        assert "MORE_OPTIONS_RE" in script
        assert "isStopActive" in script

    # bridge_lint catches unscoped selector leakage and passes on live repo
    live_chk = bridge_lint.check_no_unscoped_send_stop_selectors(REPO_ROOT)
    assert live_chk["ok"] is True

    bad_repo = tmp_path / "bad_repo"
    bad_repo.mkdir()
    (bad_repo / "gemini_dom_js.py").write_text("COMPOSER_CONTROLS_JS = '() => ({})'\n", encoding="utf-8")
    (bad_repo / "web_relay.py").write_text(
        'q = document.querySelectorAll(\'button[aria-label*="Stop" i]\')\n', encoding="utf-8"
    )
    bad_chk = bridge_lint.check_no_unscoped_send_stop_selectors(bad_repo)
    assert bad_chk["ok"] is False
    assert bad_chk["details"]["hits"]["web_relay.py"] == [1]


def test_mat_sidenav_container_9_hop_composer_and_ql_clipboard_ignored() -> None:
    dom_real_gemini = {
        "tag": "body",
        "children": [
            {
                "tag": "mat-sidenav-container",
                "classes": ["mat-sidenav-container"],
                "children": [
                    {
                        "tag": "bard-sidenav",
                        "children": [
                            {
                                "tag": "div",
                                "classes": ["sidenav-with-history-container"],
                                "children": [
                                    {
                                        "tag": "button",
                                        "id": "sidebar_more_opts",
                                        "attrs": {"aria-label": "More options for Gemini Composer Send/Stop Policy"},
                                        "style": {"pointerEvents": "none"},
                                        "computedStyle": {"pointerEvents": "none"},
                                        "rect": {"width": 24, "height": 24},
                                    },
                                    {
                                        "tag": "button",
                                        "id": "sidebar_stop_active_style",
                                        "attrs": {"aria-label": "Stop Policy"},
                                        "rect": {"width": 24, "height": 24},
                                    },
                                ],
                            }
                        ],
                    },
                    {
                        "tag": "mat-sidenav-content",
                        "classes": ["mat-sidenav-content"],
                        "children": [
                            {
                                "tag": "input-area-v2",
                                "children": [
                                    {
                                        "tag": "div",
                                        "classes": ["input-area"],
                                        "children": [
                                            {
                                                "tag": "fieldset",
                                                "classes": ["input-area-fieldset"],
                                                "children": [
                                                    {
                                                        "tag": "div",
                                                        "classes": ["text-input-field"],
                                                        "children": [
                                                            {
                                                                "tag": "div",
                                                                "classes": ["pre-fullscreen"],
                                                                "children": [
                                                                    {
                                                                        "tag": "div",
                                                                        "classes": ["text-input-field-main-area"],
                                                                        "children": [
                                                                            {
                                                                                "tag": "div",
                                                                                "classes": ["text-input-field_textarea-inner"],
                                                                                "children": [
                                                                                    {
                                                                                        "tag": "div",
                                                                                        "classes": ["textarea-wrapper"],
                                                                                        "children": [
                                                                                            {
                                                                                                "tag": "rich-textarea",
                                                                                                "children": [
                                                                                                    {
                                                                                                        "tag": "div",
                                                                                                        "classes": ["ql-clipboard"],
                                                                                                        "attrs": {"contenteditable": "true"},
                                                                                                        "innerText": "",
                                                                                                    },
                                                                                                    {
                                                                                                        "tag": "div",
                                                                                                        "classes": ["ql-editor"],
                                                                                                        "attrs": {"contenteditable": "true", "role": "textbox"},
                                                                                                        "innerText": "Live 9-hop prompt",
                                                                                                    },
                                                                                                ],
                                                                                            }
                                                                                        ],
                                                                                    }
                                                                                ],
                                                                            }
                                                                        ],
                                                                    }
                                                                ],
                                                            },
                                                            {
                                                                "tag": "button",
                                                                "id": "real_send_9hop",
                                                                "classes": ["send-button"],
                                                                "attrs": {"data-test-id": "send-button", "aria-label": "Send message"},
                                                            },
                                                        ],
                                                    }
                                                ],
                                            }
                                        ],
                                    }
                                ],
                            }
                        ],
                    },
                ],
            }
        ],
    }

    out = _run_dom_sim(dom_real_gemini)
    assert out["hasEditor"] is True
    assert out["compRootTag"] is not None
    assert out["sendId"] == "real_send_9hop"
    assert out["clickedSend"] is True
    assert out["sendClickedCount"] == 1
    assert out["stopActive"] is False
    assert out["stopId"] is None
    assert out["canEnter"] is True

    # Also test when the send button lives outside .text-input-field (in .input-area / input-area-v2 at hop 8-9)
    dom_outer_send = json.loads(json.dumps(dom_real_gemini))
    input_area_outer = dom_outer_send["children"][0]["children"][1]["children"][0]["children"][0]
    ti_field = input_area_outer["children"][0]["children"][0]
    outer_btn = ti_field["children"].pop()
    outer_btn["id"] = "outer_input_area_send"
    input_area_outer["children"].append(outer_btn)
    out2 = _run_dom_sim(dom_outer_send)
    assert out2["hasEditor"] is True
    assert out2["compRootTag"] == "DIV"
    assert out2["sendId"] == "outer_input_area_send"
    assert out2["stopActive"] is False

    # And verify buttonless .text-input-field still climbs to input-area-v2 at hop 9
    dom_9hop = json.loads(json.dumps(dom_real_gemini))
    input_area_v2 = dom_9hop["children"][0]["children"][1]["children"][0]
    input_area_div = input_area_v2["children"][0]
    ti_field2 = input_area_div["children"][0]["children"][0]
    btn9 = ti_field2["children"].pop()
    btn9["id"] = "v2_9hop_send"
    input_area_v2["children"].append(btn9)
    out3 = _run_dom_sim(dom_9hop)
    assert out3["hasEditor"] is True
    assert out3["compRootTag"] == "INPUT-AREA-V2"
    assert out3["sendId"] == "v2_9hop_send"
    assert out3["stopActive"] is False
