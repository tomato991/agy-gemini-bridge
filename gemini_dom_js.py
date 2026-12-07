#!/usr/bin/env python3
"""Clean-room MIT ES2020 DOM primitives for Gemini Web Composer Send/Stop controls."""

from __future__ import annotations

import argparse
import functools
import json
import sys
from typing import Any, Dict, Optional, Sequence, Tuple

DROPZONE_MAX_BYTES = 4 * 1024 * 1024
DROPZONE_CHUNK_B64_CHARS = 524_288
_COMPOSER_CONTAINERS = ("input-area-v2", ".input-area-container", '[data-test-id="input-area"]', "form")

SCOPED_SEND_SELECTORS: Tuple[str, ...] = (
    'input-area-v2 button[data-test-id="send-button"]',
    '.input-area-container button[data-test-id="send-button"]',
    '[data-test-id="input-area"] button[data-test-id="send-button"]',
    'rich-textarea ~ * button[data-test-id="send-button"]',
    'form button[data-test-id="send-button"]',
    *(f"{c} button.send-button" for c in _COMPOSER_CONTAINERS),
    'input-area-v2 button[aria-label*="Send message" i]',
    '.input-area-container button[aria-label*="Send message" i]',
    '[data-test-id="input-area"] button[aria-label*="Send" i]',
    'form button[aria-label*="Send" i]',
)

SCOPED_STOP_SELECTORS: Tuple[str, ...] = (
    *(f'{c} button[data-test-id="stop-button"]' for c in _COMPOSER_CONTAINERS),
    *(f"{c} .stop-generating-button" for c in _COMPOSER_CONTAINERS),
    *(f'{c} button[aria-label*="Stop" i]' for c in _COMPOSER_CONTAINERS),
)

_SHARED_STOP_CORE_JS = r"""
  const EDITOR_SELECTORS = ['rich-textarea [contenteditable="true"]', 'div.ql-editor[contenteditable="true"]', 'div[contenteditable="true"][role="textbox"]', 'textarea'];
  const SIDEBAR_SEL = 'nav, aside, bard-sidenav, mat-sidenav, conversation-list, .sidenav-with-history-container, [data-test-id="sidenav"], [class*="sidebar"]';
  const BARRIER_SEL = 'main, chat-window, [role="main"], body, html, ' + SIDEBAR_SEL;
  const PREFERRED_COMPOSER_SEL = 'input-area-v2, .input-area-container, [data-test-id="input-area"], .input-area, .text-input-field, form';
  const FALLBACK_COMPOSER_SEL = 'input-area-v2, .input-area-container, [data-test-id="input-area"], rich-textarea, form';
  const STRUCTURAL_STOP_SEL = '[data-test-id="stop-button"], .stop-generating-button';
  const MORE_OPTIONS_RE = /more\s*options|\u66f4\u591a\u9009\u9879|\u66f4\u591a\u9078\u9805/i;
  const STOP_LABEL_RE = /\b(stop|cancel)\b|\u505c\u6b62|\u4e2d\u6b62/i;
  const BARRIER_TAGS = new Set(["MAIN", "BODY", "HTML", "NAV", "ASIDE", "BARD-SIDENAV", "MAT-SIDENAV"]);

  function isButtonEnabled(el) {
    if (!el || el.isConnected === false || el.disabled === true) return false;
    if (el.hasAttribute && el.hasAttribute("disabled")) return false;
    if (el.getAttribute && String(el.getAttribute("aria-disabled") || "").trim().toLowerCase() === "true") return false;
    if (el.classList && (el.classList.contains("disabled") || el.classList.contains("mat-mdc-button-disabled"))) return false;
    const r = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
    if (!r || r.width <= 0 || r.height <= 0) return false;
    const st = typeof getComputedStyle === "function" ? getComputedStyle(el) : null;
    if (st && (st.display === "none" || st.visibility === "hidden" || st.opacity === "0" || st.pointerEvents === "none")) return false;
    return !(el.style && el.style.pointerEvents === "none");
  }

  function isVisibleElement(el) {
    if (!el || el.isConnected === false) return false;
    const r = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
    if (!r || r.width <= 0 || r.height <= 0) return false;
    const st = typeof getComputedStyle === "function" ? getComputedStyle(el) : null;
    return !(st && (st.display === "none" || st.visibility === "hidden"));
  }

  function isBarrierNode(node) {
    if (!node) return true;
    if (BARRIER_TAGS.has(String(node.tagName || "").toUpperCase())) return true;
    if (node.matches && node.matches(BARRIER_SEL)) return true;
    return Boolean(node.querySelector && node.querySelector("model-response, user-query"));
  }

  function inSidebar(el) { return Boolean(el && el.closest && el.closest(SIDEBAR_SEL)); }

  function findActiveEditor() {
    for (const sel of EDITOR_SELECTORS) {
      for (const el of document.querySelectorAll(sel)) {
        if (el.classList && el.classList.contains("ql-clipboard")) continue;
        if (!inSidebar(el) && isVisibleElement(el)) return el;
      }
    }
    return null;
  }

  function resolveComposerRoot(editor) {
    if (!editor || editor.isConnected === false || inSidebar(editor)) return null;
    let lowestWithBtn = null;
    for (let hop = 0, cur = editor.parentElement; cur && hop < 10; hop += 1, cur = cur.parentElement) {
      if (isBarrierNode(cur)) break;
      const hasBtns = Boolean(cur.querySelector && cur.querySelector('button, [role="button"]'));
      if (cur.matches && cur.matches(PREFERRED_COMPOSER_SEL) && hasBtns) return cur;
      if (!lowestWithBtn && hasBtns) lowestWithBtn = cur;
    }
    return lowestWithBtn;
  }

  function attrBlob(el) {
    if (!el || !el.getAttribute) return "";
    const parts = [];
    for (const a of ["aria-label", "mattooltip", "data-tooltip", "title"]) {
      const v = el.getAttribute(a);
      if (v) parts.push(String(v).trim());
    }
    return parts.join(" ").replace(/\s+/g, " ").trim();
  }

  function btnLabelBlob(el) {
    if (!el) return "";
    const parts = [];
    const attrs = attrBlob(el);
    if (attrs) parts.push(attrs);
    const txt = String((el.innerText !== undefined ? el.innerText : el.textContent) || "").trim();
    if (txt) parts.push(txt);
    return parts.join(" ").replace(/\s+/g, " ").trim();
  }

  function collectScopedStopCandidates(root) {
    if (root) return inSidebar(root) ? [] : Array.from(root.querySelectorAll('button, [role="button"], ' + STRUCTURAL_STOP_SEL));
    const out = [], seen = new Set();
    for (const container of document.querySelectorAll(FALLBACK_COMPOSER_SEL)) {
      if (inSidebar(container) || (container.querySelector && container.querySelector("model-response, user-query"))) continue;
      for (const el of container.querySelectorAll('button, [role="button"], ' + STRUCTURAL_STOP_SEL)) {
        if (!seen.has(el)) { seen.add(el); out.push(el); }
      }
    }
    return out;
  }

  function findStopButton(root) {
    const scope = root || resolveComposerRoot(findActiveEditor());
    for (const el of collectScopedStopCandidates(scope)) {
      if (inSidebar(el) || !isButtonEnabled(el) || MORE_OPTIONS_RE.test(btnLabelBlob(el))) continue;
      if (el.matches && el.matches(STRUCTURAL_STOP_SEL)) return el;
      const stopAttrs = attrBlob(el);
      if (stopAttrs && !MORE_OPTIONS_RE.test(stopAttrs) && STOP_LABEL_RE.test(stopAttrs)) return el;
    }
    return null;
  }

  function clickStopButton(root) { const btn = findStopButton(root); if (!btn) return false; btn.click(); return true; }
  function isStopActive(root) { return findStopButton(root) !== null; }
"""

STOP_CONTROLS_JS = (
    "() => {\n"
    + _SHARED_STOP_CORE_JS
    + "\n  return { isButtonEnabled, resolveComposerRoot, findActiveEditor, findStopButton, clickStopButton, isStopActive };\n}\n"
)

_SEND_EXTRAS_JS = r"""
  const STRUCTURAL_SEND_SEL = 'button.send-button, [data-test-id="send-button"], button[data-node-type="send-button"]';
  // Matches Send message / submit labels while excluding non-send UI controls.
  const POSITIVE_SEND_RE = /(?:send message|\bsend\b|\bsubmit\b|\u53d1\u9001|\u63d0\u4ea4|\u50b3\u9001|\u9001\u51fa|\u9001\u4fe1|\ubcf4\ub0b4\uae30|\uc804\uc1a1|\benviar\b|\benvoyer\b|\bsenden\b)/i;
  const NEGATIVE_SEND_BTN_RE = new RegExp([
    "feedback", "more\\s*options", "\\bstop\\b", "\\bpause\\b", "\\bcancel\\b", "\\babort\\b", "\\bmic(?:rophone)?\\b",
    "\\bvoice\\b", "dictat", "attach", "upload", "\\bfiles?\\b", "\\bimage\\b", "\\bphoto\\b", "\\bcamera\\b",
    "\\bmenu\\b", "\\bsettings?\\b", "\\bmodel\\b", "\\bcanvas\\b", "\\bresearch\\b", "\\bdelete\\b", "\\bclear\\b",
    "\\bedit\\b", "\\bcopy\\b", "thumbs", "\\u53cd\\u9988", "\\u66f4\\u591a\\u9009\\u9879", "\\u505c\\u6b62",
    "\\u6682\\u505c", "\\u53d6\\u6d88", "\\u4e2d\\u6b62", "\\u9ea6\\u514b\\u98ce", "\\u8bed\\u97f3", "\\u9644\\u4ef6",
    "\\u4e0a\\u4f20", "\\u6587\\u4ef6", "\\u56fe\\u7247", "\\u76f8\\u673a", "\\u83dc\\u5355", "\\u8bbe\\u7f6e",
    "\\u6a21\\u578b", "\\u753b\\u5e03", "\\u7814\\u7a76", "\\u5220\\u9664", "\\u6e05\\u9664", "\\u7f16\\u8f91",
    "\\u590d\\u5236", "\\u70b9\\u8d5e", "\\u70b9\\u8e29", "\\u610f\\u898b\\u53cd\\u61c9", "\\u66f4\\u591a\\u9078\\u9805",
    "\\u66ab\\u505c", "\\u9ea5\\u514b\\u98a8", "\\u8a9e\\u97f3", "\\u4e0a\\u50b3", "\\u6a94\\u6848", "\\u5716\\u7247",
    "\\u76f8\\u6a5f", "\\u9078\\u55ae", "\\u8a2d\\u5b9a", "\\u756b\\u5e03", "\\u522a\\u9664", "\\u7de8\\u8f2f",
    "\\u8907\\u88fd", "\\u8b9a"
  ].join("|"), "i");

  function findSendButton(root) {
    const scope = root || resolveComposerRoot(findActiveEditor());
    if (!scope || inSidebar(scope)) return null;
    for (const el of scope.querySelectorAll(STRUCTURAL_SEND_SEL)) {
      if (!inSidebar(el) && isButtonEnabled(el) && !NEGATIVE_SEND_BTN_RE.test(btnLabelBlob(el))) return el;
    }
    for (const el of scope.querySelectorAll('button, [role="button"]')) {
      if (inSidebar(el) || !isButtonEnabled(el)) continue;
      const blob = btnLabelBlob(el);
      if (blob && !NEGATIVE_SEND_BTN_RE.test(blob) && POSITIVE_SEND_RE.test(blob)) return el;
    }
    return null;
  }

  function clickSendButton(root) { const btn = findSendButton(root); if (!btn) return false; btn.click(); return true; }

  function canDispatchEnter() {
    const ed = findActiveEditor();
    if (!ed || ed.isConnected === false) return false;
    const raw = ed.tagName && ed.tagName.toLowerCase() === "textarea" ? (ed.value || "") : (ed.innerText !== undefined ? ed.innerText : (ed.textContent || ""));
    return Boolean(String(raw).trim()) && findStopButton(resolveComposerRoot(ed)) === null;
  }
"""

COMPOSER_CONTROLS_JS = (
    "() => {\n"
    + _SHARED_STOP_CORE_JS
    + _SEND_EXTRAS_JS
    + "\n  return { isButtonEnabled, resolveComposerRoot, findActiveEditor, btnLabelBlob, findSendButton, findStopButton, clickSendButton, clickStopButton, isStopActive, canDispatchEnter };\n}\n"
)

FIND_SEND_BUTTON_JS = f"() => ({COMPOSER_CONTROLS_JS.strip()})().findSendButton()"
FIND_STOP_BUTTON_JS = f"(arg) => ({STOP_CONTROLS_JS.strip()})().findStopButton(arg && arg.root)"
CHECK_STOP_ACTIVE_JS = f"() => ({STOP_CONTROLS_JS.strip()})().isStopActive()"
CLICK_SEND_BUTTON_JS = f"() => ({COMPOSER_CONTROLS_JS.strip()})().clickSendButton()"
CLICK_STOP_BUTTON_JS = f"() => ({STOP_CONTROLS_JS.strip()})().clickStopButton()"
CAN_DISPATCH_ENTER_JS = f"() => ({COMPOSER_CONTROLS_JS.strip()})().canDispatchEnter()"

IS_EXPLICITLY_HIDDEN_JS = r"""
(el) => {
  if (!el || el.nodeType !== 1) return false;
  if (el.hidden === true || (el.hasAttribute && el.hasAttribute("hidden"))) return true;
  if (el.getAttribute && String(el.getAttribute("aria-hidden") || "").trim().toLowerCase() === "true") return true;
  if (typeof el.matches === "function" && el.matches('.cdk-visually-hidden, [class*="screen-reader"]')) return true;
  const cs = typeof getComputedStyle === "function" ? getComputedStyle(el) : null;
  if (cs && (cs.display === "none" || cs.visibility === "hidden" || cs.visibility === "collapse")) return true;
  return Boolean(el.style && (el.style.display === "none" || el.style.visibility === "hidden" || el.style.visibility === "collapse"));
}
""".strip()

DROPZONE_UPLOAD_JS = r"""
() => {
  function ensureChunks(key, reset) {
    if (!window.__agy_chunks || typeof window.__agy_chunks !== "object") window.__agy_chunks = {};
    if (reset || !Array.isArray(window.__agy_chunks[key])) window.__agy_chunks[key] = [];
    return window.__agy_chunks[key];
  }

  function appendChunk(uploadKey, b64Chunk, reset) {
    const arr = ensureChunks(String(uploadKey || "default"), Boolean(reset));
    if (b64Chunk) arr.push(String(b64Chunk));
    return { ok: true, chunks: arr.length };
  }

  function buildFile(uploadKey, fileName, mimeType) {
    const key = String(uploadKey || "default");
    if (!window.__agy_dt_cache || typeof window.__agy_dt_cache !== "object") window.__agy_dt_cache = {};
    if (window.__agy_dt_cache[key] && window.__agy_dt_cache[key].dt && window.__agy_dt_cache[key].file) return window.__agy_dt_cache[key];
    const chunks = (window.__agy_chunks && Array.isArray(window.__agy_chunks[key])) ? window.__agy_chunks[key] : [];
    const fullB64 = chunks.join("");
    if (!fullB64) return null;
    const bin = atob(fullB64), bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i += 1) bytes[i] = bin.charCodeAt(i);
    const resolvedType = mimeType || "text/plain";
    const file = new File([new Blob([bytes], { type: resolvedType })], fileName || "upload.txt", { type: resolvedType });
    const dt = new DataTransfer();
    dt.items.add(file);
    if (window.__agy_chunks) delete window.__agy_chunks[key];
    window.__agy_dt_cache[key] = { dt, file };
    return window.__agy_dt_cache[key];
  }

  function makeTransferEvent(type, ctorName, prop, dt) {
    try {
      const Ctor = ctorName === "DragEvent" ? (typeof DragEvent === "function" ? DragEvent : null) : (typeof ClipboardEvent === "function" ? ClipboardEvent : null);
      if (Ctor) return new Ctor(type, { bubbles: true, cancelable: true, [prop]: dt });
    } catch (_e) {}
    const ev = new Event(type, { bubbles: true, cancelable: true });
    try { Object.defineProperty(ev, prop, { value: dt, configurable: true }); } catch (_eDef) { ev[prop] = dt; }
    return ev;
  }

  function dispatchDrop(uploadKey, fileName, mimeType) {
    const built = buildFile(uploadKey, fileName, mimeType);
    if (!built) return { ok: false, reason: "missing_chunks" };
    const target = document.querySelector("div[xapfileselectordropzone]") || document.querySelector('.text-input-field, .input-area, input-area-v2');
    if (!target) return { ok: false, reason: "no_dropzone_target" };
    for (const t of ["dragenter", "dragover", "drop"]) target.dispatchEvent(makeTransferEvent(t, "DragEvent", "dataTransfer", built.dt));
    return { ok: true, stage: "dropzone", targetTag: String(target.tagName || "") };
  }

  function dispatchPaste(uploadKey, fileName, mimeType) {
    const built = buildFile(uploadKey, fileName, mimeType);
    if (!built) return { ok: false, reason: "missing_chunks" };
    const sels = ['rich-textarea [contenteditable="true"]', 'div.ql-editor[contenteditable="true"]', 'div[contenteditable="true"][role="textbox"]', 'textarea'];
    let editor = null;
    for (const s of sels) {
      for (const el of document.querySelectorAll(s)) {
        if ((el.classList && el.classList.contains("ql-clipboard")) || (el.closest && el.closest('nav, aside, bard-sidenav, mat-sidenav, conversation-list'))) continue;
        const r = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
        if (r && r.width > 0 && r.height > 0) { editor = el; break; }
      }
      if (editor) break;
    }
    if (!editor) return { ok: false, reason: "no_active_editor" };
    if (typeof editor.focus === "function") editor.focus();
    editor.dispatchEvent(makeTransferEvent("paste", "ClipboardEvent", "clipboardData", built.dt));
    return { ok: true, stage: "paste", targetTag: String(editor.tagName || "") };
  }

  function clearCache(uploadKey) {
    for (const store of ["__agy_chunks", "__agy_dt_cache"]) {
      if (uploadKey && window[store] && typeof window[store] === "object") delete window[store][String(uploadKey)];
      if (!uploadKey || (window[store] && Object.keys(window[store]).length === 0)) {
        try { delete window[store]; } catch (_e) { window[store] = undefined; }
      }
    }
    return true;
  }

  return { appendChunk, buildFile, dispatchDrop, dispatchPaste, clearCache };
}
""".strip()

TAG_BASELINE_TURNS_JS = r"""
(arg) => {
  const sels = (arg && arg.selectors) || ["model-response"];
  let nodes = [];
  for (const s of sels) { const found = Array.from(document.querySelectorAll(s)); if (found.length) { nodes = found; break; } }
  const fp = (el) => { if (!el) return ""; const t = String((el.innerText !== undefined ? el.innerText : el.textContent) || "").trim(); return t.length + ":" + t.slice(0, 48) + ":" + t.slice(-48); };
  const last = nodes.length ? nodes[nodes.length - 1] : null;
  window.__agyTurnBase = { set: new WeakSet(nodes), last, fp: fp(last), count: nodes.length };
  return { count: nodes.length, fp: window.__agyTurnBase.fp };
}
""".strip()

FIND_ACTIVE_TURN_JS = r"""
(arg) => {
  const sels = (arg && arg.selectors) || ["model-response"];
  let nodes = [];
  for (const s of sels) { const found = Array.from(document.querySelectorAll(s)); if (found.length) { nodes = found; break; } }
  if (!nodes.length) return { found: false, count: 0, index: -1, mode: "none", fp: "" };
  const fp = (el) => { if (!el) return ""; const t = String((el.innerText !== undefined ? el.innerText : el.textContent) || "").trim(); return t.length + ":" + t.slice(0, 48) + ":" + t.slice(-48); };
  const base = window.__agyTurnBase;
  if (!base || !(base.set instanceof WeakSet)) { const lastIdx = nodes.length - 1; return { found: true, count: nodes.length, index: lastIdx, mode: "no_baseline", fp: fp(nodes[lastIdx]) }; }
  for (let i = nodes.length - 1; i >= 0; i -= 1) {
    const el = nodes[i];
    if (!base.set.has(el)) return { found: true, count: nodes.length, index: i, mode: "new_node", fp: fp(el) };
    if (el === base.last && fp(el) !== base.fp) return { found: true, count: nodes.length, index: i, mode: "inplace_regen", fp: fp(el) };
  }
  return { found: false, count: nodes.length, index: -1, mode: "unchanged", fp: "" };
}
""".strip()

EXPORTS: Dict[str, str] = {
    "COMPOSER_CONTROLS_JS": COMPOSER_CONTROLS_JS.strip(),
    "STOP_CONTROLS_JS": STOP_CONTROLS_JS.strip(),
    "FIND_SEND_BUTTON_JS": FIND_SEND_BUTTON_JS,
    "FIND_STOP_BUTTON_JS": FIND_STOP_BUTTON_JS,
    "CHECK_STOP_ACTIVE_JS": CHECK_STOP_ACTIVE_JS,
    "CLICK_SEND_BUTTON_JS": CLICK_SEND_BUTTON_JS,
    "CLICK_STOP_BUTTON_JS": CLICK_STOP_BUTTON_JS,
    "CAN_DISPATCH_ENTER_JS": CAN_DISPATCH_ENTER_JS,
    "IS_EXPLICITLY_HIDDEN_JS": IS_EXPLICITLY_HIDDEN_JS,
    "DROPZONE_UPLOAD_JS": DROPZONE_UPLOAD_JS,
    "TAG_BASELINE_TURNS_JS": TAG_BASELINE_TURNS_JS,
    "FIND_ACTIVE_TURN_JS": FIND_ACTIVE_TURN_JS,
}


def bind_js(fn_expr: str, *args: Any) -> str:
    """Bind a JS function expression with JSON-serialized arguments for immediate invocation."""
    src = fn_expr.strip()
    if not args:
        return f"({src})()"
    encoded_args = ", ".join(json.dumps(arg, ensure_ascii=False) for arg in args)
    return f"({src})({encoded_args})"


@functools.lru_cache(maxsize=1)
def export_bundle_json() -> str:
    """Serialize all exported ES2020 primitives as JSON."""
    return json.dumps(EXPORTS, indent=2, sort_keys=True)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Export Gemini Composer Send/Stop DOM JS primitives")
    parser.add_argument("--json", action="store_true", default=False, help="Print exported JS bundle as JSON")
    args = parser.parse_args(argv)
    print(export_bundle_json() if args.json else ", ".join(sorted(EXPORTS.keys())))
    return 0


if __name__ == "__main__":
    sys.exit(main())
