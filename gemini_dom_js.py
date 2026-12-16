#!/usr/bin/env python3
"""Clean-room MIT ES2020 DOM primitives and window.__agyDom SSOT for Gemini Web."""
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
    'input-area-v2 button[data-test-id="send-button"]', '.input-area-container button[data-test-id="send-button"]',
    '[data-test-id="input-area"] button[data-test-id="send-button"]', 'rich-textarea ~ * button[data-test-id="send-button"]',
    'form button[data-test-id="send-button"]', *(f"{c} button.send-button" for c in _COMPOSER_CONTAINERS),
    'input-area-v2 button[aria-label*="Send message" i]', '.input-area-container button[aria-label*="Send message" i]',
    '[data-test-id="input-area"] button[aria-label*="Send" i]', 'form button[aria-label*="Send" i]',
)
SCOPED_STOP_SELECTORS: Tuple[str, ...] = (
    *(f'{c} button[data-test-id="stop-button"]' for c in _COMPOSER_CONTAINERS),
    *(f"{c} .stop-generating-button" for c in _COMPOSER_CONTAINERS),
    *(f'{c} button[aria-label*="Stop" i]' for c in _COMPOSER_CONTAINERS),
)
DEFAULT_EDITOR_SELECTORS = (
    "rich-textarea .ql-editor", ".ql-editor", 'rich-textarea div[role="textbox"]',
    'rich-textarea div[contenteditable="true"]', 'div[contenteditable="true"][role="textbox"]',
    '[data-test-id="prompt-input"][contenteditable="true"]', 'div[contenteditable="true"]', "textarea",
)

_SHARED_STOP_CORE_JS = r"""
  const MODEL_RESPONSE_SEL = 'model-response, [data-test-id="model-response"]';
  const TURN_PAIR_SEL = 'model-response, user-query, [data-test-id="model-response"], [data-test-id="user-query"]';
  const EDITOR_SELECTORS = ['rich-textarea [contenteditable="true"]', 'div.ql-editor[contenteditable="true"]', 'div[contenteditable="true"][role="textbox"]', '[data-test-id="prompt-input"][contenteditable="true"]', 'textarea'];
  const SIDEBAR_SEL = 'nav, aside, bard-sidenav, mat-sidenav, conversation-list, .sidenav-with-history-container, [data-test-id="sidenav"], [class*="sidebar"]';
  const BARRIER_SEL = 'main, chat-window, [role="main"], body, html, ' + SIDEBAR_SEL;
  const PREFERRED_COMPOSER_SEL = 'input-area-v2, .input-area-container, [data-test-id="input-area"], .input-area, .text-input-field, form';
  const FALLBACK_COMPOSER_SEL = 'input-area-v2, .input-area-container, [data-test-id="input-area"], rich-textarea, form';
  const STRUCTURAL_STOP_SEL = '[data-test-id="stop-button"], .stop-generating-button, mat-icon[fonticon="stop"]';
  const MORE_OPTIONS_RE = /more\s*options|\u66f4\u591a\u9009\u9879|\u66f4\u591a\u9078\u9805/i;
  const STOP_LABEL_RE = /\b(stop|cancel)\b|\u505c\u6b62|\u4e2d\u6b62/i;
  const BARRIER_TAGS = new Set(["MAIN", "BODY", "HTML", "NAV", "ASIDE", "BARD-SIDENAV", "MAT-SIDENAV"]);
  function isExplicitlyHidden(el) {
    if (!el || el.nodeType !== 1) return false;
    if (el.hidden === true || (el.hasAttribute && el.hasAttribute("hidden"))) return true;
    if (el.getAttribute && String(el.getAttribute("aria-hidden") || "").trim().toLowerCase() === "true") return true;
    if (typeof el.matches === "function" && el.matches('.cdk-visually-hidden, [class*="screen-reader"]')) return true;
    const cs = typeof getComputedStyle === "function" ? getComputedStyle(el) : null;
    if (cs && (cs.display === "none" || cs.visibility === "hidden" || cs.visibility === "collapse")) return true;
    return Boolean(el.style && (el.style.display === "none" || el.style.visibility === "hidden" || el.style.visibility === "collapse"));
  }
  function isVisibleElement(el) {
    if (!el || el.isConnected === false) return false;
    const r = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
    if (!r || r.width <= 0 || r.height <= 0) return false;
    const st = typeof getComputedStyle === "function" ? getComputedStyle(el) : null;
    return !(st && (st.display === "none" || st.visibility === "hidden"));
  }
  function isButtonEnabled(el) {
    if (!isVisibleElement(el) || el.disabled === true) return false;
    if ((el.hasAttribute && el.hasAttribute("disabled")) || (el.getAttribute && String(el.getAttribute("aria-disabled") || "").trim().toLowerCase() === "true")) return false;
    if (el.classList && (el.classList.contains("disabled") || el.classList.contains("mat-mdc-button-disabled"))) return false;
    const st = typeof getComputedStyle === "function" ? getComputedStyle(el) : null;
    return !(st && (st.opacity === "0" || st.pointerEvents === "none")) && !(el.style && el.style.pointerEvents === "none");
  }
  function isBarrierNode(node) {
    if (!node) return true;
    if (BARRIER_TAGS.has(String(node.tagName || "").toUpperCase()) || (node.matches && node.matches(BARRIER_SEL))) return true;
    return Boolean(node.querySelector && node.querySelector(TURN_PAIR_SEL));
  }
  function inSidebar(el) { return Boolean(el && el.closest && el.closest(SIDEBAR_SEL)); }
  function findActiveEditor() {
    for (const sel of EDITOR_SELECTORS) for (const el of document.querySelectorAll(sel)) {
      if (el.classList && el.classList.contains("ql-clipboard")) continue;
      if (!inSidebar(el) && isVisibleElement(el)) return el;
    }
    return null;
  }
  function resolveComposerRoot(editor) {
    if (!editor || editor.isConnected === false || inSidebar(editor)) return null;
    let lowest = null;
    for (let hop = 0, cur = editor.parentElement; cur && hop < 10; hop += 1, cur = cur.parentElement) {
      if (isBarrierNode(cur)) break;
      const hasBtns = Boolean(cur.querySelector && cur.querySelector('button, [role="button"]'));
      if (cur.matches && cur.matches(PREFERRED_COMPOSER_SEL) && hasBtns) return cur;
      if (!lowest && hasBtns) lowest = cur;
    }
    return lowest;
  }
  function attrBlob(el) {
    if (!el || !el.getAttribute) return "";
    const parts = [];
    for (const a of ["aria-label", "mattooltip", "data-tooltip", "title"]) { const v = el.getAttribute(a); if (v) parts.push(String(v).trim()); }
    return parts.join(" ").replace(/\s+/g, " ").trim();
  }
  function btnLabelBlob(el) {
    if (!el) return "";
    const parts = [], attrs = attrBlob(el), txt = String((el.innerText !== undefined ? el.innerText : el.textContent) || "").trim();
    if (attrs) parts.push(attrs); if (txt) parts.push(txt);
    return parts.join(" ").replace(/\s+/g, " ").trim();
  }
  function collectScopedStopCandidates(root) {
    if (root) return inSidebar(root) ? [] : Array.from(root.querySelectorAll('button, [role="button"], ' + STRUCTURAL_STOP_SEL));
    const out = [], seen = new Set(), containers = Array.from(document.querySelectorAll(FALLBACK_COMPOSER_SEL));
    const promptEl = document.querySelector('[data-test-id="prompt-input"]');
    if (promptEl && !inSidebar(promptEl)) { const pr = resolveComposerRoot(promptEl) || promptEl.parentElement; if (pr) containers.push(pr); }
    for (const c of containers) {
      if (inSidebar(c) || (c.querySelector && c.querySelector(TURN_PAIR_SEL))) continue;
      for (const el of c.querySelectorAll('button, [role="button"], ' + STRUCTURAL_STOP_SEL)) if (!seen.has(el)) { seen.add(el); out.push(el); }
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

_SEND_EXTRAS_JS = r"""
  const STRUCTURAL_SEND_SEL = 'button.send-button, [data-test-id="send-button"], button[data-node-type="send-button"]';
  const POSITIVE_SEND_RE = /(?:send message|\bsend\b|\bsubmit\b|\u53d1\u9001|\u63d0\u4ea4|\u50b3\u9001|\u9001\u51fa|\u9001\u4fe1|\ubcf4\ub0b4\uae30|\uc804\uc1a1|\benviar\b|\benvoyer\b|\bsenden\b)/i;
  const NEGATIVE_SEND_BTN_RE = new RegExp(["feedback", "more\\s*options", "\\bstop\\b", "\\bpause\\b", "\\bcancel\\b", "\\babort\\b", "\\bmic(?:rophone)?\\b", "\\bvoice\\b", "dictat", "attach", "upload", "\\bfiles?\\b", "\\bimage\\b", "\\bphoto\\b", "\\bcamera\\b", "\\bmenu\\b", "\\bsettings?\\b", "\\bmodel\\b", "\\bcanvas\\b", "\\bresearch\\b", "\\bdelete\\b", "\\bclear\\b", "\\bedit\\b", "\\bcopy\\b", "thumbs", "\\u53cd\\u9988", "\\u66f4\\u591a\\u9009\\u9879", "\\u505c\\u6b62", "\\u6682\\u505c", "\\u53d6\\u6d88", "\\u4e2d\\u6b62", "\\u9ea6\\u514b\\u98ce", "\\u8bed\\u97f3", "\\u9644\\u4ef6", "\\u4e0a\\u4f20", "\\u6587\\u4ef6", "\\u56fe\\u7247", "\\u76f8\\u673a", "\\u83dc\\u5355", "\\u8bbe\\u7f6e", "\\u6a21\\u578b", "\\u753b\\u5e03", "\\u7814\\u7a76", "\\u5220\\u9664", "\\u6e05\\u9664", "\\u7f16\\u8f91", "\\u590d\\u5236", "\\u70b9\\u8d5e", "\\u70b9\\u8e29", "\\u610f\\u898b\\u53cd\\u61c9", "\\u66f4\\u591a\\u9078\\u9805", "\\u66ab\\u505c", "\\u9ea5\\u514b\\u98a8", "\\u8a9e\\u97f3", "\\u4e0a\\u50b3", "\\u6a94\\u6848", "\\u5716\\u7247", "\\u76f8\\u6a5f", "\\u9078\\u55ae", "\\u8a2d\\u5b9a", "\\u756b\\u5e03", "\\u522a\\u9664", "\\u7de8\\u8f2f", "\\u8907\\u88fd", "\\u8b9a"].join("|"), "i");
  function findSendButton(root) {
    const scope = root || resolveComposerRoot(findActiveEditor());
    if (!scope || inSidebar(scope)) return null;
    for (const el of scope.querySelectorAll(STRUCTURAL_SEND_SEL)) if (!inSidebar(el) && isButtonEnabled(el) && !NEGATIVE_SEND_BTN_RE.test(btnLabelBlob(el))) return el;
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

STOP_CONTROLS_JS = "() => {\n" + _SHARED_STOP_CORE_JS + "\n  return { isButtonEnabled, resolveComposerRoot, findActiveEditor, findStopButton, clickStopButton, isStopActive };\n}"
COMPOSER_CONTROLS_JS = "() => {\n" + _SHARED_STOP_CORE_JS + _SEND_EXTRAS_JS + "\n  return { isButtonEnabled, resolveComposerRoot, findActiveEditor, btnLabelBlob, findSendButton, findStopButton, clickSendButton, clickStopButton, isStopActive, canDispatchEnter };\n}"
FIND_SEND_BUTTON_JS = f"() => ({COMPOSER_CONTROLS_JS})().findSendButton()"
FIND_STOP_BUTTON_JS = f"(arg) => ({STOP_CONTROLS_JS})().findStopButton(arg && arg.root)"
CHECK_STOP_ACTIVE_JS = f"() => ({STOP_CONTROLS_JS})().isStopActive()"
CLICK_SEND_BUTTON_JS = f"() => ({COMPOSER_CONTROLS_JS})().clickSendButton()"
CLICK_STOP_BUTTON_JS = f"() => ({STOP_CONTROLS_JS})().clickStopButton()"
CAN_DISPATCH_ENTER_JS = f"() => ({COMPOSER_CONTROLS_JS})().canDispatchEnter()"

IS_EXPLICITLY_HIDDEN_JS = r"""(el) => {
  if (!el || el.nodeType !== 1) return false;
  if (el.hidden === true || (el.hasAttribute && el.hasAttribute("hidden")) || (el.getAttribute && String(el.getAttribute("aria-hidden") || "").trim().toLowerCase() === "true")) return true;
  if (typeof el.matches === "function" && el.matches('.cdk-visually-hidden, [class*="screen-reader"]')) return true;
  const cs = typeof getComputedStyle === "function" ? getComputedStyle(el) : null;
  if (cs && (cs.display === "none" || cs.visibility === "hidden" || cs.visibility === "collapse")) return true;
  return Boolean(el.style && (el.style.display === "none" || el.style.visibility === "hidden" || el.style.visibility === "collapse"));
}"""

_DROPZONE_BODY_JS = r"""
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
    const chunks = (window.__agy_chunks && Array.isArray(window.__agy_chunks[key])) ? window.__agy_chunks[key] : [], fullB64 = chunks.join("");
    if (!fullB64) return null;
    const bin = atob(fullB64), bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i += 1) bytes[i] = bin.charCodeAt(i);
    const resolvedType = mimeType || "text/plain", file = new File([new Blob([bytes], { type: resolvedType })], fileName || "upload.txt", { type: resolvedType }), dt = new DataTransfer();
    dt.items.add(file);
    if (window.__agy_chunks) delete window.__agy_chunks[key];
    return (window.__agy_dt_cache[key] = { dt, file });
  }
  function makeTransferEvent(type, ctorName, prop, dt) {
    try { const Ctor = ctorName === "DragEvent" ? (typeof DragEvent === "function" ? DragEvent : null) : (typeof ClipboardEvent === "function" ? ClipboardEvent : null); if (Ctor) return new Ctor(type, { bubbles: true, cancelable: true, [prop]: dt }); } catch (_e) {}
    const ev = new Event(type, { bubbles: true, cancelable: true });
    try { Object.defineProperty(ev, prop, { value: dt, configurable: true }); } catch (_eDef) { ev[prop] = dt; }
    return ev;
  }
  function dispatchDrop(uploadKey, fileName, mimeType) {
    const built = buildFile(uploadKey, fileName, mimeType);
    if (!built) return { ok: false, reason: "missing_chunks" };
    const promptInput = document.querySelector('[data-test-id="prompt-input"]');
    const target = document.querySelector("div[xapfileselectordropzone]") || document.querySelector('.text-input-field, .input-area, input-area-v2') || (promptInput && (promptInput.parentElement || promptInput));
    if (!target) return { ok: false, reason: "no_dropzone_target" };
    for (const t of ["dragenter", "dragover", "drop"]) target.dispatchEvent(makeTransferEvent(t, "DragEvent", "dataTransfer", built.dt));
    return { ok: true, stage: "dropzone", targetTag: String(target.tagName || "") };
  }
  function dispatchPaste(uploadKey, fileName, mimeType) {
    const built = buildFile(uploadKey, fileName, mimeType);
    if (!built) return { ok: false, reason: "missing_chunks" };
    let editor = null;
    for (const s of ['rich-textarea [contenteditable="true"]', 'div.ql-editor[contenteditable="true"]', 'div[contenteditable="true"][role="textbox"]', '[data-test-id="prompt-input"][contenteditable="true"]', 'textarea']) {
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
      if (!uploadKey || (window[store] && Object.keys(window[store]).length === 0)) { try { delete window[store]; } catch (_e) { window[store] = undefined; } }
    }
    return true;
  }
"""
DROPZONE_UPLOAD_JS = "() => {\n" + _DROPZONE_BODY_JS + "\n  return { appendChunk, buildFile, dispatchDrop, dispatchPaste, clearCache };\n}"

_TURN_HELPERS_JS = r"""
  const turnNodes = (sels) => { for (const s of (sels || ["model-response", '[data-test-id="model-response"]'])) { const f = Array.from(document.querySelectorAll(s)); if (f.length) return f; } return []; };
  const turnFp = (el) => { if (!el) return ""; const t = String((el.innerText !== undefined ? el.innerText : el.textContent) || "").trim(); return t.length + ":" + t.slice(0, 48) + ":" + t.slice(-48); };
  function tagBaselineTurns(arg) {
    const nodes = turnNodes(arg && arg.selectors), last = nodes.length ? nodes[nodes.length - 1] : null;
    window.__agyTurnBase = { set: new WeakSet(nodes), last, fp: turnFp(last), count: nodes.length };
    return { count: nodes.length, fp: window.__agyTurnBase.fp };
  }
  function findActiveTurn(arg) {
    const nodes = turnNodes(arg && arg.selectors);
    if (!nodes.length) return { found: false, count: 0, index: -1, mode: "none", fp: "" };
    const base = window.__agyTurnBase;
    if (!base || !(base.set instanceof WeakSet)) { const li = nodes.length - 1; return { found: true, count: nodes.length, index: li, mode: "no_baseline", fp: turnFp(nodes[li]) }; }
    for (let i = nodes.length - 1; i >= 0; i -= 1) {
      const el = nodes[i];
      if (!base.set.has(el)) return { found: true, count: nodes.length, index: i, mode: "new_node", fp: turnFp(el) };
      if (el === base.last && turnFp(el) !== base.fp) return { found: true, count: nodes.length, index: i, mode: "inplace_regen", fp: turnFp(el) };
    }
    return { found: false, count: nodes.length, index: -1, mode: "unchanged", fp: "" };
  }
"""
TAG_BASELINE_TURNS_JS = "(arg) => {\n" + _TURN_HELPERS_JS + "\n  return tagBaselineTurns(arg);\n}"
FIND_ACTIVE_TURN_JS = "(arg) => {\n" + _TURN_HELPERS_JS + "\n  return findActiveTurn(arg);\n}"

def _build_paste_js(with_fallback: bool) -> str:
    fb = (
        '    let cur = el.innerText !== undefined ? el.innerText : (el.textContent || "");\n'
        '    if (!cur.trim() || (doAppend && !cur.includes(text.slice(0, 32)))) { let ins = false; try { ins = document.execCommand("insertText", false, doAppend ? ("\\n" + text) : text); } catch (_eExec) {}\n'
        '      cur = el.innerText !== undefined ? el.innerText : (el.textContent || "");\n'
        '      if (ins && cur.trim()) methodUsed = doAppend ? "execCommand_append" : "execCommand"; else if (!cur.trim() || (doAppend && !cur.includes(text.slice(0, 32)))) { if (doAppend) { const p = document.createElement("p"); p.textContent = text; el.appendChild(p); } else { el.textContent = text; } el.dispatchEvent(new InputEvent("input", {bubbles: true, inputType: "insertText", data: text})); cur = el.innerText !== undefined ? el.innerText : (el.textContent || ""); methodUsed = doAppend ? "dom_append_fallback" : "dom_fallback"; }\n    }\n'
        if with_fallback else '    const cur = el.innerText !== undefined ? el.innerText : (el.textContent || "");\n'
    )
    fast_quill = (
        '    if (el.classList && el.classList.contains("ql-editor")) { const p = document.createElement("p"); p.textContent = text; if (doAppend) el.appendChild(p); else el.replaceChildren(p); el.dispatchEvent(new InputEvent("input", {bubbles: true, inputType: "insertFromPaste"})); const fastCur = el.innerText !== undefined ? el.innerText : (el.textContent || ""); if (fastCur.trim()) return {ok: true, method: doAppend ? "dom_text_append" : "dom_text_fast", length: fastCur.length, text: fastCur}; }\n'
        if with_fallback else ""
    )
    return (
        '({selectors, text, append}) => {\n  const doAppend = Boolean(append), ordered = ["rich-textarea .ql-editor", ".ql-editor"].concat(Array.isArray(selectors) ? selectors : []);\n'
        '  let el = null; for (const sel of ordered) { const found = document.querySelector(sel); if (found) { el = found; break; } }\n'
        '  if (!el) return {ok: false, reason: "no_element", text: ""}; el.focus(); let methodUsed = doAppend ? "synthetic_paste_append" : "synthetic_paste";\n  try {\n'
        '    if (el.tagName && el.tagName.toLowerCase() === "textarea") { const nextVal = doAppend && el.value ? (el.value + "\\n" + text) : text; const proto = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value"); if (proto && proto.set) proto.set.call(el, nextVal); else el.value = nextVal; el.dispatchEvent(new Event("input", {bubbles: true})); el.dispatchEvent(new Event("change", {bubbles: true})); const val = el.value || ""; return {ok: Boolean(val.trim()), method: doAppend ? "textarea_append" : "textarea_value", length: val.length, text: val}; }\n'
        + fast_quill +
        '    const sel = window.getSelection(); if (sel) { const r = document.createRange(); r.selectNodeContents(el); if (doAppend) r.collapse(false); sel.removeAllRanges(); sel.addRange(r); }\n'
        '    if (!doAppend) { try { document.execCommand("delete", false, null); } catch (_eDel) {} }\n'
        '    try { const dt = new DataTransfer(); dt.setData("text/plain", doAppend ? ("\\n" + text) : text); el.dispatchEvent(new ClipboardEvent("paste", {bubbles: true, cancelable: true, clipboardData: dt})); } catch (_ePaste) {}\n'
        + fb + '    return {ok: Boolean(cur.trim()), method: methodUsed, length: cur.length, text: cur};\n  } catch (err) { return {ok: false, reason: String(err), text: ""}; }\n}'
    )

SYNTHETIC_PASTE_JS, INSERT_TEXT_JS = _build_paste_js(False), _build_paste_js(True)
CLEAR_EDITOR_JS = r"""({selectors}) => {
  for (const sel of ["rich-textarea .ql-editor", ".ql-editor"].concat(Array.isArray(selectors) ? selectors : [])) {
    const el = document.querySelector(sel); if (!el) continue; el.focus();
    if (el.tagName && el.tagName.toLowerCase() === "textarea") { el.value = ""; el.dispatchEvent(new Event("input", {bubbles: true})); return true; }
    if (el.classList && el.classList.contains("ql-editor")) { const p = document.createElement("p"); p.appendChild(document.createElement("br")); el.replaceChildren(p); el.dispatchEvent(new InputEvent("input", {bubbles: true, inputType: "deleteContentBackward", data: ""})); return true; }
    const ws = window.getSelection(); if (ws) { const r = document.createRange(); r.selectNodeContents(el); ws.removeAllRanges(); ws.addRange(r); }
    try { document.execCommand("delete", false, null); } catch (_eDel) {}
    if ((el.innerText || el.textContent || "").length > 0) { el.textContent = ""; el.dispatchEvent(new InputEvent("input", {bubbles: true, inputType: "deleteContentBackward", data: ""})); }
    return true;
  }
  return false;
}"""
READ_EDITOR_TEXT_JS = r"""({selectors}) => {
  for (const sel of ["rich-textarea .ql-editor", ".ql-editor"].concat(Array.isArray(selectors) ? selectors : [])) {
    const el = document.querySelector(sel); if (!el) continue;
    return {found: true, text: (el.tagName && el.tagName.toLowerCase() === "textarea") ? (el.value || "") : (el.innerText !== undefined ? el.innerText : (el.textContent || ""))};
  }
  return {found: false, text: ""};
}"""
OPEN_UPLOAD_MENU_JS = r"""() => {
  const vis = Array.from(document.querySelectorAll('button, [role="button"]')).filter((el) => { const r = el.getBoundingClientRect(), st = getComputedStyle(el); return r.width > 0 && r.height > 0 && st.display !== "none" && st.visibility !== "hidden" && !el.disabled; });
  const label = (el) => (el.getAttribute("aria-label") || "") + " " + (el.innerText || "");
  const btn = vis.find((el) => /upload\s*&\s*tools|open\s+input\s+menu|upload\s+types/i.test(label(el))) || vis.find((el) => /upload|add files|\u4e0a\u4f20|\u6dfb\u52a0/i.test(label(el))) || document.querySelector('[data-test-id*="upload"] button, button[data-test-id*="upload"]');
  if (btn) { btn.click(); return true; }
  return false;
}"""
CLICK_UPLOAD_FILES_MENU_ITEM_JS = r"""() => {
  const items = Array.from(document.querySelectorAll('.cdk-overlay-pane [role="menuitem"], .cdk-overlay-pane button, .cdk-overlay-pane [role="option"], [role="menu"] [role="menuitem"], [role="menu"] button, [role="listbox"] [role="option"], [data-base-ui-portal] [role="menuitem"], [data-base-ui-portal] button')).filter((el) => { const r = el.getBoundingClientRect(), st = getComputedStyle(el); return r.width > 0 && r.height > 0 && st.display !== "none" && st.visibility !== "hidden"; });
  for (const re of [/upload files?|from computer|upload from computer|add from computer|\u4e0a\u4f20\u6587\u4ef6|\u4ece\u8ba1\u7b97\u673a\u4e0a\u4f20/i, /upload\s+(?:document|pdf|code|file)|add\s+files?/i]) {
    for (const el of items) { const txt = (el.innerText || el.getAttribute("aria-label") || "").trim(); if (re.test(txt)) { el.click(); return txt || "clicked"; } }
  }
  return "";
}"""
SCORE_AND_MARK_FILE_INPUT_JS = r"""() => {
  const inputs = [], seen = new Set();
  const collectInputs = (rn) => { if (!rn || seen.has(rn)) return; seen.add(rn); if (rn.querySelectorAll) { rn.querySelectorAll("input[data-agy-idx]").forEach((el) => el.removeAttribute("data-agy-idx")); rn.querySelectorAll('input[type="file"]').forEach((el) => inputs.push(el)); rn.querySelectorAll("*").forEach((el) => { if (el.shadowRoot) collectInputs(el.shadowRoot); }); } };
  collectInputs(document);
  const hasComp = (n) => { for (let c = n; c; c = (c.getRootNode && c.getRootNode().host) || null) if (c.closest && c.closest("rich-textarea, chat-window, .input-area, .input-area-container, [data-test-id*='composer'], [data-test-id='input-area'], [data-test-id='prompt-input'], form")) return true; return false; };
  const imgTok = new Set([".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg", ".heic", ".avif", ".ico", ".tiff"]), txtTok = new Set([".txt", "text/plain", "text/*", ".md", ".csv", ".json", ".pdf", "application/*"]);
  let best = null, validCount = 0; const summary = [];
  inputs.forEach((el, idx) => {
    const acc = (el.getAttribute("accept") || "").trim(), toks = acc.toLowerCase().split(",").map((s) => s.trim()).filter(Boolean);
    const isGen = toks.length === 0 || toks.includes("*/*"), hasTxt = toks.some((t) => txtTok.has(t) || t.startsWith("text/"));
    const isImg = toks.length > 0 && !isGen && !hasTxt && toks.every((t) => t.startsWith("image/") || imgTok.has(t)), inComp = hasComp(el);
    let score = -1;
    if (!el.disabled && !isImg) { score = 10 + (toks.includes(".txt") || toks.includes("text/plain") || toks.includes("text/*") ? 50 : (isGen ? 30 : 0)) + (inComp ? 25 : 0) + (((el.className || "").toString()).includes("hidden-file-input") ? 10 : 0) + (el.multiple ? 5 : 0); }
    summary.push({ idx, accept: acc, disabled: Boolean(el.disabled), multiple: Boolean(el.multiple), inComposer: inComp, score });
    if (score >= 0) { validCount += 1; if (!best || score > best.score) best = { el, score, accept: acc, inComposer: inComp }; }
  });
  if (best) best.el.setAttribute("data-agy-idx", "0");
  return { found: Boolean(best), count: inputs.length, validCount, selectedAccept: best ? best.accept : "", selectedInComposer: best ? best.inComposer : false, selectedMultiple: best ? Boolean(best.el.multiple) : false, candidatesSummary: summary.slice(0, 6) };
}"""
PROBE_UPLOAD_STATE_JS = r"""(arg) => {
  const prevSels = (arg && arg.previewSelectors) || ["uploader-file-preview", 'ul[aria-label="Attached files"] li'], errSels = (arg && arg.errorSelectors) || ["[role='alert']"], expNames = ((arg && arg.expectedNames) || []).map((n) => String(n || "").toLowerCase()).filter(Boolean), u = (location.href || "").toLowerCase();
  let authError = "";
  if (u.includes("accounts.google.com") || u.includes("/servicelogin") || u.includes("/signin") || u.includes("sorry/index")) authError = "redirect:" + (location.pathname || "/");
  else if (document.querySelector('input[type="password"], iframe[src*="recaptcha"], iframe[src*="turnstile"], .g-recaptcha, #captcha-form')) authError = "auth_gate:" + (location.pathname || "/");
  const vis = (el) => { const r = el.getBoundingClientRect(), st = getComputedStyle(el); return r.width > 0 && r.height > 0 && st.display !== "none" && st.visibility !== "hidden"; };
  const box = document.querySelector('rich-textarea div[role="textbox"], rich-textarea div[contenteditable="true"], div[contenteditable="true"][role="textbox"], [data-test-id="prompt-input"][contenteditable="true"], textarea');
  const hasComposer = Boolean(box && box.getBoundingClientRect().width > 0 && box.getBoundingClientRect().height > 0);
  let errorText = "";
  for (const esel of errSels) { for (const el of document.querySelectorAll(esel)) if (vis(el)) { const t = (el.innerText || el.textContent || "").trim(); if (t) { errorText = t.slice(0, 200); break; } } if (errorText) break; }
  const chipSet = new Set();
  for (const sel of prevSels) { try { document.querySelectorAll(sel).forEach((el) => { if (vis(el)) chipSet.add(el); }); } catch (_e) {} }
  const chips = Array.from(chipSet), chipTexts = chips.map((el) => (el.innerText || el.textContent || el.getAttribute("aria-label") || "").toLowerCase());
  const matchedCount = expNames.filter((name) => chipTexts.some((t) => t.includes(name))).length, spinSet = new Set();
  for (const chip of chips) chip.querySelectorAll("mat-spinner, mat-progress-spinner, [role='progressbar'], .spinner").forEach((s) => spinSet.add(s));
  document.querySelectorAll('uploader-file-preview mat-spinner, uploader-file-preview mat-progress-spinner, uploader-file-preview [role="progressbar"], uploader-file-preview .spinner, ul[aria-label="Attached files"] [role="progressbar"], ul[aria-label="Attached files"] .spinner').forEach((s) => spinSet.add(s));
  const visSpins = Array.from(spinSet).filter((el) => vis(el) && getComputedStyle(el).opacity !== "0").length;
  return { count: chips.length, matchedCount, visSpins, errorText, authError, hasComposer, urlPath: location.pathname || "/" };
}"""

_AGY_DOM_EXTRAS_JS = r"""
  const THINKING_LINE_RE = /^(?:show|hide)\s+thinking(?:\s*(?:process|steps))?(?:\s*[⌄^▾▴▼▲›»]+)?$/i;
  const BARE_SENTINEL_RE = /^(?:svg|code|gemini\s+said|show\s+thinking|hide\s+thinking|thinking|loading)\.?$/i;
  const CHROME_TAGS = new Set(["script", "style", "button", "uploader-file-preview", "sources-list", "model-response-disclaimers", "tts-control-v2", "message-actions", "model-thoughts", "mat-icon"]);
  const CHROME_CLASSES = ["code-block-decoration", "buttons", "thoughts-container", "thoughts-wrapper", "thinking-toggle", "thinking-block", "mat-icon"];
  const MODE_BTN_SELS = ['[data-test-id="bard-mode-menu-button"]', "bard-mode-switcher button", '[data-test-id*="model-selector"] button', 'button[aria-label*="mode" i]', 'button[aria-label*="model" i]'];
  const OVERLAY_ITEM_SEL = 'gem-menu-item[role="menuitemradio"], [role="menuitemradio"], [role="menuitem"], [role="option"], button.mat-mdc-menu-item, .cdk-overlay-pane button';
  const MODE_PILL_RE = /^(?:(?:gemini\s*)?(?:4\s*)?(?:neon|carbon|hydrogen|pro|thinking|fast))(?:\s|\n|$)/i;
  const normalizeLines = (raw) => { if (!raw) return ""; const kept = []; for (const ln of String(raw).replace(/\r\n/g, "\n").replace(/\r/g, "\n").split("\n")) if (!THINKING_LINE_RE.test(ln.trim())) kept.push(ln.replace(/\s+$/, "")); return kept.join("\n").replace(/\n{3,}/g, "\n\n").trim(); };
  const isBareSentinel = (txt) => { const t = normalizeLines(txt); return !t || BARE_SENTINEL_RE.test(t); };
  const readStrippedInnerText = (node) => { if (!node) return ""; if (typeof node.matches === "function" && node.matches(".cdk-visually-hidden")) return ""; if (typeof node.querySelector === "function" && node.querySelector(".cdk-visually-hidden") && typeof node.cloneNode === "function") { const cl = node.cloneNode(true); if (cl && typeof cl.querySelectorAll === "function") cl.querySelectorAll(".cdk-visually-hidden").forEach((el) => { if (el.parentNode && el.parentNode.removeChild) el.parentNode.removeChild(el); else if (el.remove) el.remove(); }); return cl.innerText !== undefined ? cl.innerText : (cl.textContent || ""); } return node.innerText !== undefined ? node.innerText : (node.textContent || ""); };
  const isChromeNode = (node) => { if (!node || node.nodeType !== 1 || isExplicitlyHidden(node)) return Boolean(node && node.nodeType === 1); const tag = node.tagName ? node.tagName.toLowerCase() : ""; if (CHROME_TAGS.has(tag) || (node.classList && CHROME_CLASSES.some((c) => node.classList.contains(c)))) return true; const dtid = (node.getAttribute && (node.getAttribute("data-test-id") || "")).toLowerCase(), aria = (node.getAttribute && (node.getAttribute("aria-label") || "")).toLowerCase(); return dtid.includes("thought") || aria === "show thinking" || aria === "hide thinking"; };
  const checkAuth = () => { const u = (location.href || "").toLowerCase(); if (u.includes("accounts.google.com") || u.includes("/servicelogin") || u.includes("/signin") || u.includes("sorry/index")) return "redirect:" + location.href; return document.querySelector('input[type="password"], iframe[src*="recaptcha"], iframe[src*="turnstile"], .g-recaptcha, #captcha-form') ? "auth_gate:" + location.href : ""; };
  const findModeBtn = () => { for (const s of MODE_BTN_SELS) { const el = document.querySelector(s); if (el && isVisibleElement(el)) return el; } return Array.from(document.querySelectorAll("button")).find((b) => isVisibleElement(b) && MODE_PILL_RE.test((b.innerText || "").trim())) || document.querySelector('[data-test-id="bard-mode-menu-button"]'); };
  const readPill = () => { const b = findModeBtn(); return b ? String(b.innerText || "").trim() : ""; };
  const openModeMenu = () => { const b = findModeBtn(); if (!b) return false; b.click(); return true; };
  const isReady = () => {
    const box = document.querySelector('rich-textarea div[role="textbox"], rich-textarea div[contenteditable="true"], div[contenteditable="true"][role="textbox"], [data-test-id="prompt-input"][contenteditable="true"]');
    const signinVis = Array.from(document.querySelectorAll('a[href*="accounts.google.com"], button, a')).some((el) => { const t = (el.innerText || "").trim().toLowerCase(); return isVisibleElement(el) && (t === "sign in" || t === "\u767b\u5f55"); });
    return { boxVis: isVisibleElement(box), modeVis: isVisibleElement(findModeBtn()), readyState: document.readyState || "", textLen: ((document.body && document.body.innerText) || "").trim().length, signinVis, url: (location.href || "").slice(0, 120) };
  };
  const pollOverlay = () => {
    const vis = [], seen = new Set();
    for (const el of document.querySelectorAll(OVERLAY_ITEM_SEL)) { const txt = (el.innerText || el.textContent || "").trim(); if (!isVisibleElement(el) || !txt || seen.has(txt)) continue; seen.add(txt); vis.push({ txt, disabled: Boolean(el.disabled || el.getAttribute("aria-disabled") === "true" || (el.classList && el.classList.contains("mat-mdc-menu-item-disabled"))) }); }
    return vis.slice(0, 12);
  };
  const clickModelCandidate = (arg) => {
    const target = String((typeof arg === "string" ? arg : (arg && (arg.target || arg.targetRaw))) || "").trim().toLowerCase();
    if (!target) return "";
    const bare = target.replace(/^4\s+/, "").trim(), bareRe = bare ? new RegExp("(?:^|[^a-z0-9])" + bare.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "(?:$|[^a-z0-9])", "i") : null;
    const vis = Array.from(document.querySelectorAll(OVERLAY_ITEM_SEL)).filter((el) => isButtonEnabled(el) && !(el.classList && el.classList.contains("mat-mdc-menu-item-disabled")));
    for (const allowBare of [false, true]) for (const el of vis) { const rawTxt = (el.innerText || el.textContent || "").trim(), low = rawTxt.toLowerCase(); if (allowBare ? (bareRe && bareRe.test(low)) : low.includes(target)) { el.click(); return rawTxt; } }
    return "";
  };
  const enableToolMode = (arg) => {
    const pat = String((typeof arg === "string" ? arg : (arg && (arg.pattern || arg.mode))) || "").trim();
    if (!pat) return false;
    const modeMap = {
      create_image: "create\\s+image|\u751f\u6210\u56fe\u7247",
      deep_research: "deep\\s+research|\u6df1\u5ea6\u7814\u7a76",
      canvas: "(?:^|\\b)canvas(?:\\b|$)|\u753b\u5e03",
    };
    const re = new RegExp(modeMap[pat.toLowerCase()] || pat, "i");
    for (const el of document.querySelectorAll('.cdk-overlay-pane button, .cdk-overlay-pane [role="menuitem"], .cdk-overlay-pane [role="option"], [role="menu"] [role="menuitem"], [role="menu"] button, [role="listbox"] [role="option"], [data-base-ui-portal] [role="menuitem"], [data-base-ui-portal] button, [data-test-id*="toolbox"] button, [data-test-id*="tool"] [role="menuitem"]')) if (isVisibleElement(el) && isButtonEnabled(el) && re.test((el.innerText || el.getAttribute("aria-label") || "").trim())) { el.click(); return true; }
    return false;
  };
  const selectSkillSlash = (arg) => {
    const raw = String((typeof arg === "string" ? arg : (arg && (arg.skillName || arg.name))) || "").trim().replace(/^[@/]+/, "");
    if (!raw) return { ok: false, reason: "empty_skill_name", seen: [] };
    const esc = raw.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    const exactLineRe = new RegExp("^[@\\/]?" + esc + "$", "i");
    const tokenRe = new RegExp("(?:^|[\\s@/])" + esc + "(?:$|[\\s\\n])", "i");
    const sels = '[role="listbox"] [role="option"], .at-mentions-v2-panel [role="option"], .at-mentions-v2-panel [role="menuitem"], .at-mentions-v2-panel button, .at-mentions-v2-panel mat-list-item, .cdk-overlay-pane [role="option"], .cdk-overlay-pane [role="menuitem"], .cdk-overlay-pane mat-option, [data-test-id*="skill" i] [role="option"], [data-test-id*="slash" i] [role="option"], [data-base-ui-portal] [role="option"]';
    const items = Array.from(document.querySelectorAll(sels)).filter((el) => isVisibleElement(el) && isButtonEnabled(el));
    const seen = [];
    let bestEl = null, bestTxt = "";
    for (const el of items) {
      const txt = (el.innerText || el.textContent || el.getAttribute("aria-label") || "").trim();
      if (!txt) continue;
      if (seen.length < 10) seen.push(txt.slice(0, 80));
      const firstLine = txt.split("\n")[0].trim();
      if (exactLineRe.test(firstLine)) { el.click(); return { ok: true, matched: txt }; }
      if (!bestEl && tokenRe.test(firstLine)) { bestEl = el; bestTxt = txt; }
    }
    if (bestEl) { bestEl.click(); return { ok: true, matched: bestTxt }; }
    return { ok: false, reason: "skill_not_found", seen };
  };
  const confirmResearchPlan = () => {
    if (!window.__agyDrClickedBtns || !(window.__agyDrClickedBtns instanceof WeakSet)) window.__agyDrClickedBtns = new WeakSet();
    const labelRe = /^(?:start\s+research|begin\s+research|\u5f00\u59cb\u7814\u7a76)$/i;
    const cands = Array.from(document.querySelectorAll('button, [role="button"], button[data-test-id*="start-research" i], button[aria-label*="start research" i]'));
    for (let i = cands.length - 1; i >= 0; i -= 1) {
      const btn = cands[i];
      if (inSidebar(btn) || !isVisibleElement(btn) || !isButtonEnabled(btn)) continue;
      const txt = (btn.innerText || btn.textContent || "").replace(/\s+/g, " ").trim();
      const aria = (btn.getAttribute("aria-label") || "").replace(/\s+/g, " ").trim();
      const dtid = (btn.getAttribute("data-test-id") || "").toLowerCase();
      if (labelRe.test(txt) || labelRe.test(aria) || /^start-research(?:-btn|-button)?$/.test(dtid)) {
        if (window.__agyDrClickedBtns.has(btn)) return { clicked: false, alreadyConfirmed: true, visible: true, label: txt || aria };
        window.__agyDrClickedBtns.add(btn);
        btn.click();
        return { clicked: true, alreadyConfirmed: false, visible: true, label: txt || aria };
      }
    }
    return { clicked: false, alreadyConfirmed: false, visible: false, label: "" };
  };
  const extractCitedSources = (arg) => {
    const minIdx = Number((arg && arg.minIndex) || 0), nodes = document.querySelectorAll(MODEL_RESPONSE_SEL);
    const root = (nodes && nodes.length > minIdx) ? nodes[nodes.length - 1] : null;
    const scopes = [];
    if (root) scopes.push(root);
    document.querySelectorAll('sources-list, [data-test-id*="source-list" i], [data-test-id*="sources-panel" i], [data-test-id*="citation" i]').forEach((el) => { if (isVisibleElement(el)) scopes.push(el); });
    const skipHostRe = /(?:^|\.)(?:gemini|accounts|support|policies|myactivity)\.google\.com$/i;
    const seen = new Set(), out = [];
    for (const sc of scopes) {
      if (!sc || !sc.querySelectorAll) continue;
      for (const a of sc.querySelectorAll("a[href]")) {
        const href = String(a.getAttribute("href") || a.href || "").trim();
        if (!/^https?:\/\//i.test(href)) continue;
        let parsed = null;
        try { parsed = new URL(href); } catch (_eUrl) { continue; }
        if (skipHostRe.test(parsed.hostname || "")) continue;
        const normUrl = parsed.href;
        if (seen.has(normUrl)) continue;
        seen.add(normUrl);
        const rawTitle = (a.getAttribute("title") || a.innerText || a.textContent || a.getAttribute("aria-label") || "").replace(/\s+/g, " ").trim();
        out.push({ title: (rawTitle || parsed.hostname || normUrl).slice(0, 160), url: normUrl });
        if (out.length >= 50) return out;
      }
    }
    return out;
  };
  const extractCanvasArtifact = (arg) => {
    const maxBytes = Math.max(1024, Math.min(524288, Number((arg && arg.maxBytes) || 524288)));
    const panelSels = ['immersive-editor', 'code-immersive-panel', 'artifact-panel', 'extended-response-panel', '[data-test-id*="canvas" i]', '[data-test-id*="immersive" i]', '[data-test-id*="artifact" i]', '.canvas-container', '.immersive-panel'];
    let panel = null;
    for (const s of panelSels) {
      for (const el of document.querySelectorAll(s)) {
        if (isVisibleElement(el) && !(el.closest && el.closest("rich-textarea, model-response"))) { panel = el; break; }
      }
      if (panel) break;
    }
    if (!panel) {
      const inlineChips = Array.from(document.querySelectorAll("immersive-entry-chip, inline-preview, xap-code-editor")).filter((el) => isVisibleElement(el));
      if (inlineChips.length) panel = inlineChips[inlineChips.length - 1];
    }
    if (!panel) {
      for (const el of document.querySelectorAll(".monaco-editor, .cm-editor")) {
        if (isVisibleElement(el) && !(el.closest && el.closest("rich-textarea, model-response"))) { panel = el; break; }
      }
    }
    let title = "";
    if (panel) {
      for (const ts of ['[data-test-id*="title" i]', '.title.gds-body-l', '.title-wrapper', '.panel-title', '.header-title', 'header h1', 'header h2', 'header h3', '.title']) {
        const tn = panel.querySelector(ts);
        if (tn && isVisibleElement(tn)) { const tv = (tn.innerText || tn.textContent || "").replace(/\s+/g, " ").trim(); if (tv) { title = tv.slice(0, 140); break; } }
      }
    }
    if (!panel) return { found: false, title: "", ext: "", language: "", content: "", bytes: 0, truncated: false };
    let content = "", lang = "";
    const hasMonacoMount = Boolean(panel.querySelector && panel.querySelector(".monaco-editor, .xap-monaco-container"));
    if (hasMonacoMount && window.monaco && window.monaco.editor && typeof window.monaco.editor.getModels === "function") {
      try {
        const models = window.monaco.editor.getModels();
        if (Array.isArray(models) && models.length) {
          const m = models[models.length - 1];
          const val = (m && typeof m.getValue === "function") ? String(m.getValue() || "") : "";
          if (val.trim()) {
            content = val;
            if (m && typeof m.getLanguageId === "function") lang = String(m.getLanguageId() || "").toLowerCase();
          }
        }
      } catch (_eMon) {}
    }
    if (!content && panel) {
      const cm = panel.querySelector(".cm-content");
      const monaco = panel.querySelector(".monaco-editor .view-lines, .xap-monaco-container .view-lines");
      const preCode = panel.querySelector("pre code") || panel.querySelector("pre");
      const ta = panel.querySelector("textarea");
      const ce = Array.from(panel.querySelectorAll('[contenteditable="true"]')).find((el) => !(el.closest && el.closest("rich-textarea")));
      const iframe = panel.querySelector("iframe");
      if (cm) {
        const lines = Array.from(cm.querySelectorAll(".cm-line"));
        content = lines.length ? lines.map((l) => (l.innerText !== undefined ? l.innerText : (l.textContent || ""))).join("\n") : (cm.innerText !== undefined ? cm.innerText : (cm.textContent || ""));
      } else if (monaco) {
        const lines = Array.from(monaco.querySelectorAll(".view-line"));
        content = lines.length ? lines.map((l) => (l.innerText !== undefined ? l.innerText : (l.textContent || ""))).join("\n") : (monaco.innerText !== undefined ? monaco.innerText : (monaco.textContent || ""));
      } else if (preCode) {
        const lm = String(preCode.className || "").match(/language-([a-zA-Z0-9_+-]+)/);
        if (lm) lang = lm[1].toLowerCase();
        content = preCode.innerText !== undefined ? preCode.innerText : (preCode.textContent || "");
      } else if (ta && (ta.value || "").trim()) {
        content = ta.value || "";
      } else if (ce) {
        content = ce.innerText !== undefined ? ce.innerText : (ce.textContent || "");
      } else if (iframe && iframe.srcdoc && String(iframe.srcdoc).trim()) {
        content = String(iframe.srcdoc);
        lang = lang || "html";
      } else if (!/^(?:immersive-entry-chip|inline-preview|xap-code-editor)$/i.test(String(panel.tagName || ""))) {
        const docNode = panel.querySelector('.markdown, .document-content, [data-test-id*="document" i]') || panel;
        content = readStrippedInnerText(docNode);
      }
    }
    content = String(content || "").replace(/\r\n/g, "\n").replace(/\u00a0/g, " ").trimEnd();
    if (!content.trim()) return { found: false, title, ext: "", language: lang, content: "", bytes: 0, truncated: false };
    const extMap = { html: ".html", htm: ".html", svg: ".svg", tsx: ".tsx", ts: ".ts", typescript: ".ts", jsx: ".jsx", js: ".js", javascript: ".js", py: ".py", python: ".py", css: ".css", json: ".json", md: ".md", markdown: ".md", txt: ".txt" };
    let ext = "";
    const tm = title.match(/\.([a-zA-Z0-9]{1,8})(?:\s|$)/);
    if (tm && extMap[tm[1].toLowerCase()]) ext = extMap[tm[1].toLowerCase()];
    if (!ext && lang && extMap[lang]) ext = extMap[lang];
    if (!ext) {
      const head = content.trimStart().slice(0, 400);
      if (/^(?:<!doctype\s+html|<html\b)/i.test(head)) { ext = ".html"; lang = lang || "html"; }
      else if (/^<svg\b/i.test(head)) { ext = ".svg"; lang = lang || "svg"; }
      else if (/\bimport\s+React\b|:\s*React\.FC\b|<\w+[\s\S]*\/>/.test(head) && /\b(?:interface|type)\s+\w+/.test(head)) { ext = ".tsx"; lang = lang || "tsx"; }
      else if (/^(?:def\s+\w+\(|from\s+\w+\s+import\b|import\s+\w+|#!.*python)/m.test(head)) { ext = ".py"; lang = lang || "python"; }
      else if (/^(?:export\s+(?:default\s+)?|interface\s+\w+|type\s+\w+\s*=)/m.test(head)) { ext = ".ts"; lang = lang || "ts"; }
      else if (/^(?:function\s+\w+|const\s+\w+\s*=|let\s+\w+\s*=)/m.test(head)) { ext = ".js"; lang = lang || "js"; }
      else if (/^[\[{]/.test(head)) { try { JSON.parse(content); ext = ".json"; lang = lang || "json"; } catch (_eJson) {} }
      if (!ext) { ext = /^#{1,6}\s+/m.test(head) ? ".md" : ".txt"; lang = lang || (ext === ".md" ? "markdown" : "text"); }
    }
    let truncated = false;
    const enc = typeof TextEncoder === "function" ? new TextEncoder() : null;
    let byteLen = enc ? enc.encode(content).length : content.length;
    if (byteLen > maxBytes) {
      truncated = true;
      let lo = 0, hi = Math.min(content.length, maxBytes);
      if (enc) {
        while (lo < hi) { const mid = (lo + hi + 1) >> 1; if (enc.encode(content.slice(0, mid)).length <= maxBytes) lo = mid; else hi = mid - 1; }
        content = content.slice(0, lo);
        byteLen = enc.encode(content).length;
      } else {
        content = content.slice(0, maxBytes);
        byteLen = content.length;
      }
    }
    return { found: true, title, ext, language: lang, content, bytes: byteLen, truncated };
  };
  const openUploadMenu = (arg) => (arg && arg.clickItem) ? (""" + CLICK_UPLOAD_FILES_MENU_ITEM_JS + r""")() : (""" + OPEN_UPLOAD_MENU_JS + r""")();
  const _findSurfaceToggle = (labelLow) => {
    const root = resolveComposerRoot();
    const scopes = root ? [root, root.parentElement || document.body, document.body] : [document.body];
    for (const sc of scopes) {
      if (!sc || !sc.querySelectorAll) continue;
      for (const el of sc.querySelectorAll('button, [role="tab"], [role="radio"]')) {
        if (!isVisibleElement(el)) continue;
        const txt = (el.innerText || el.textContent || "").replace(/\s+/g, " ").trim().toLowerCase();
        const aria = (el.getAttribute("aria-label") || "").trim().toLowerCase();
        if (txt === labelLow || aria === labelLow) return el;
      }
    }
    return null;
  };
  const _isToggleActive = (el) => {
    if (!el) return false;
    if (el.getAttribute("aria-pressed") === "true" || el.getAttribute("aria-selected") === "true" || el.getAttribute("aria-checked") === "true") return true;
    const cur = (el.getAttribute("aria-current") || "").toLowerCase();
    if (cur && cur !== "false") return true;
    const cls = String(el.className || "").toLowerCase();
    return /\b(?:active|selected|is-active|is-selected|checked|mat-mdc-button-toggle-checked|mdc-tab--active)\b/.test(cls);
  };
  const probeSurfaceGuard = () => {
    const authError = checkAuth();
    const chatBtn = _findSurfaceToggle("chat");
    const taskBtn = _findSurfaceToggle("task");
    const hasChat = Boolean(chatBtn);
    const hasTask = Boolean(taskBtn);
    const chatOn = _isToggleActive(chatBtn);
    const taskOn = _isToggleActive(taskBtn);
    const ed = findActiveEditor();
    const composerDisabled = !ed || Boolean(ed.disabled || ed.getAttribute("aria-disabled") === "true" || ed.getAttribute("contenteditable") === "false");
    const root = resolveComposerRoot();
    const ctaScope = (root && root.parentElement) || document.querySelector("main") || document.body;
    const visBtns = ctaScope ? Array.from(ctaScope.querySelectorAll("button")).filter((el) => isVisibleElement(el)) : [];
    const hasUpgradeCta = visBtns.some((el) => /^(?:upgrade)$/i.test((el.innerText || "").trim()));
    const hasUsageCta = visBtns.some((el) => /^(?:see usage|view usage)$/i.test((el.innerText || "").trim()));
    let limitBannerText = "";
    const limRe = /(?:limit\s+reached|usage\s+limit|tasks?\s+will\s+be\s+available\s+again|reached\s+your\s+current\s+(?:usage\s+)?limit|upgrade\s+for\s+higher\s+limits)/i;
    const candNodes = [];
    if (root && root.parentElement) candNodes.push(root.parentElement);
    document.querySelectorAll('[role="alert"], [role="status"], [role="dialog"], mat-dialog-container').forEach((n) => candNodes.push(n));
    if (composerDisabled || taskOn) {
      const mainEl = document.querySelector("main");
      if (mainEl) candNodes.push(mainEl);
    }
    for (const n of candNodes) {
      if (!n || !isVisibleElement(n)) continue;
      const t = (n.innerText || "").replace(/\s+/g, " ").trim();
      if (t && t.length <= 4000 && limRe.test(t)) {
        const m = t.match(limRe);
        const start = m && typeof m.index === "number" ? Math.max(0, m.index - 20) : 0;
        limitBannerText = t.slice(start, start + 240);
        break;
      }
    }
    let humanCheckpoint = false;
    const cpRe = /(?:google pay|confirm\s+(?:purchase|payment|checkout|action)|password\s+manager|approve\s+(?:action|request|sending))/i;
    for (const d of document.querySelectorAll('[role="dialog"], mat-dialog-container, [role="alertdialog"]')) {
      if (!isVisibleElement(d)) continue;
      const dt = (d.innerText || "").replace(/\s+/g, " ").trim();
      if (dt && cpRe.test(dt)) { humanCheckpoint = true; break; }
    }
    let activeSurface = "none";
    if (hasChat || hasTask) {
      if (taskOn && !chatOn) activeSurface = "task";
      else if (chatOn && !taskOn) activeSurface = "chat";
      else if (limitBannerText && /tasks?\s+will\s+be\s+available/i.test(limitBannerText)) activeSurface = "task";
      else if (hasChat && !taskOn && !composerDisabled && !limitBannerText) activeSurface = "chat";
      else activeSurface = "unknown";
    }
    return {
      auth_error: authError,
      active_surface: activeSurface,
      has_chat_toggle: hasChat,
      has_task_toggle: hasTask,
      composer_disabled: composerDisabled,
      has_upgrade_cta: hasUpgradeCta,
      has_usage_cta: hasUsageCta,
      has_limit_banner: Boolean(limitBannerText),
      limit_banner_text: limitBannerText,
      human_checkpoint: humanCheckpoint,
    };
  };
  const clickChatSurface = () => {
    const b = _findSurfaceToggle("chat");
    if (!b || !isButtonEnabled(b)) return false;
    b.click();
    return true;
  };
  const scoreInputs = () => (""" + SCORE_AND_MARK_FILE_INPUT_JS + r""")();
  const probeUpload = (arg) => (""" + PROBE_UPLOAD_STATE_JS + r""")(arg || {});
  const pasteText = (arg) => (arg && arg.fallback === false ? (""" + SYNTHETIC_PASTE_JS + r""") : (""" + INSERT_TEXT_JS + r"""))(arg || {});
  const dzApi = (() => { """ + _DROPZONE_BODY_JS + r""" return { appendChunk, buildFile, dispatchDrop, dispatchPaste, clearCache }; })();
  const dropzoneUpload = Object.assign((arg) => { const a = arg || {}, op = a.op || "dispatchDrop"; if (op === "appendChunk") return dzApi.appendChunk(a.key || a.uploadKey, a.chunk || a.b64Chunk, a.reset); if (op === "clearCache") return dzApi.clearCache(a.key || a.uploadKey); return (dzApi[op] || dzApi.dispatchDrop)(a.key || a.uploadKey, a.name || a.fileName, a.mime || a.mimeType); }, dzApi);
  const send = (arg) => clickSendButton(arg && arg.root);
  const stop = (arg) => (arg && arg.checkOnly) ? isStopActive(arg && arg.root) : clickStopButton(arg && arg.root);
  const extractMarkdown = (arg) => {
    const sels = Array.isArray(arg) ? arg : ((arg && arg.selectors) || ["model-response", '[data-test-id="model-response"]']), minIdx = (!Array.isArray(arg) && arg && typeof arg.minIndex === "number") ? arg.minIndex : 0;
    let root = null; for (const s of sels) { const ns = document.querySelectorAll(s); if (ns && ns.length > minIdx) { root = ns[ns.length - 1]; break; } }
    if (!root) return "";
    const renderCode = (pre, code) => { const t = code || pre; if (!t) return ""; const m = (((code && code.className) || (pre && pre.className) || "").toString()).match(/language-([a-zA-Z0-9_+-]+)/), txt = ((t.innerText !== undefined ? t.innerText : t.textContent) || "").replace(/\r\n/g, "\n").replace(/\n+$/, ""); return txt.trim() ? "\n```" + (m ? m[1] : "") + "\n" + txt + "\n```\n\n" : ""; };
    const rInline = (n) => {
      if (!n) return ""; if (n.nodeType === 3) return n.nodeValue || ""; if (n.nodeType !== 1 || isChromeNode(n)) return "";
      const tag = n.tagName.toLowerCase(); if (tag === "br") return "\n"; if (tag === "code" && !n.closest("pre")) return "`" + (n.textContent || "").replace(/`/g, "\\`") + "`";
      const ch = () => Array.from(n.childNodes).map(rInline).join("");
      if (tag === "strong" || tag === "b") { const x = ch(); return x ? "**" + x + "**" : ""; }
      if (tag === "em" || tag === "i") { const x = ch(); return x ? "*" + x + "*" : ""; }
      if (tag === "a") { const h = n.getAttribute("href") || "", x = ch().trim(); return h ? "[" + (x || h) + "](" + h + ")" : x; }
      return ch();
    };
    const rBlock = (n, d) => {
      if (!n) return ""; if (n.nodeType === 3) return n.nodeValue || ""; if (n.nodeType !== 1 || isChromeNode(n)) return "";
      const tag = n.tagName.toLowerCase();
      if (tag === "code-block") { const pre = n.querySelector("pre"), code = n.querySelector("pre code") || pre; if (code) return renderCode(pre || n, code); }
      if (tag === "pre") return renderCode(n, n.querySelector("code") || n);
      if (/^h[1-6]$/.test(tag)) { const x = Array.from(n.childNodes).map(rInline).join("").trim(); return x ? "\n" + "#".repeat(parseInt(tag.slice(1), 10)) + " " + x + "\n\n" : ""; }
      if (tag === "p") { const x = Array.from(n.childNodes).map(rInline).join("").trim(); return x ? x + "\n\n" : ""; }
      if (tag === "blockquote") { const x = Array.from(n.childNodes).map((c) => rBlock(c, d)).join("").trim(); return x ? x.split("\n").map((l) => "> " + l).join("\n") + "\n\n" : ""; }
      if (tag === "ul" || tag === "ol") { const items = []; let idx = 1; for (const li of n.children) if (li.tagName && li.tagName.toLowerCase() === "li") { const b = Array.from(li.childNodes).map((c) => (c.nodeType === 1 && (c.tagName.toLowerCase() === "ul" || c.tagName.toLowerCase() === "ol")) ? "\n" + rBlock(c, d + 1).replace(/\n+$/, "") : rInline(c)).join("").trim(); if (b) items.push("  ".repeat(d) + (tag === "ol" ? (idx++) + ". " : "- ") + b); } return items.length ? items.join("\n") + "\n\n" : ""; }
      if (tag === "table") { const rows = Array.from(n.querySelectorAll("tr")), lines = []; rows.forEach((tr, ri) => { const cs = Array.from(tr.querySelectorAll("th, td")).map((td) => (td.innerText || td.textContent || "").replace(/\s+/g, " ").trim().replace(/\|/g, "\\|")); if (cs.length) { lines.push("| " + cs.join(" | ") + " |"); if (ri === 0) lines.push("| " + cs.map(() => "---").join(" | ") + " |"); } }); return lines.length ? "\n" + lines.join("\n") + "\n\n" : ""; }
      if (tag === "hr") return "\n---\n\n";
      return Array.from(n.childNodes).map((c) => rBlock(c, d)).join("");
    };
    let out = normalizeLines(rBlock(root, 0)) || normalizeLines(readStrippedInnerText(root));
    return isBareSentinel(out) ? "" : out;
  };
  const collectAssets = (arg) => {
    const minIdx = Number((arg && arg.minIndex) || 0), nodes = document.querySelectorAll(MODEL_RESPONSE_SEL), found = [], seen = new Set();
    if (!nodes || nodes.length <= minIdx) return [];
    for (const img of nodes[nodes.length - 1].querySelectorAll("img")) { const src = img.currentSrc || img.src || ""; if (!src || seen.has(src)) continue; const w = img.naturalWidth || (img.getBoundingClientRect ? img.getBoundingClientRect().width : 0) || 0, h = img.naturalHeight || (img.getBoundingClientRect ? img.getBoundingClientRect().height : 0) || 0; if (w >= 150 && h >= 100) { seen.add(src); found.push({ src, alt: img.alt || "", w, h }); } }
    return found;
  };
  const settleCheck = (arg) => {
    const a = arg || {}, minIdx = Number(a.minIndex || a.baselineCount || 0), tid = String(a.taskId || a.tid || ""), nodes = document.querySelectorAll(MODEL_RESPONSE_SEL), stopActive = isStopActive();
    const activeTurn = findActiveTurn({ selectors: ["model-response", '[data-test-id="model-response"]'] }), hasTag = Boolean(activeTurn && activeTurn.found && activeTurn.mode !== "no_baseline");
    const latest = hasTag ? nodes[activeTurn.index] : (nodes.length > minIdx ? nodes[nodes.length - 1] : null), activeIdx = latest ? (hasTag ? activeTurn.index : (nodes.length - 1)) : -1, count = latest ? Math.max(nodes.length, minIdx + 1) : nodes.length;
    const _spinScope = latest || document.querySelector('chat-window, [data-test-id="chat-container"], .conversation-container, infinite-scroller, main') || document;
    const _skipSpin = (sp) => Boolean(sp.closest && sp.closest('uploader-file-preview, nav, header, bard-sidenav, mat-sidenav, [role="navigation"], [role="banner"], .sidenav-with-history-container'));
    const _isActiveSpin = (sp) => !_skipSpin(sp) && isVisibleElement(sp) && String((sp.getAttribute && sp.getAttribute("aria-valuenow")) || "") !== "100";
    const hasSpinner = Array.from(_spinScope.querySelectorAll('[role="progressbar"], .loading-indicator, mat-spinner, [data-test-id*="research-progress"], mat-progress-bar')).some(_isActiveSpin) || ((!latest || stopActive) && Array.from(document.querySelectorAll('[data-test-id*="research-progress"], mat-progress-bar')).some(_isActiveSpin));
    let err = false, len = 0, imgCnt = 0, svgCnt = 0, sig = "", unclosedFence = false, hasHeader = false, hasActions = false, cleanText = "";
    if (latest) {
      cleanText = normalizeLines(readStrippedInnerText(latest)); if (BARE_SENTINEL_RE.test(cleanText)) cleanText = "";
      const low = cleanText.toLowerCase(), fm = cleanText.match(/^[ \t]*`{3,}/gm); len = cleanText.length; unclosedFence = Boolean(fm && (fm.length % 2 === 1));
      imgCnt = Array.from(latest.querySelectorAll("img")).filter((im) => (im.naturalWidth || 0) >= 150).length;
      svgCnt = Array.from(latest.querySelectorAll("svg[viewBox]")).filter((sv) => !sv.closest("button, mat-icon, model-thoughts, .thoughts-container")).length;
      sig = len + ":" + imgCnt + ":" + svgCnt + ":" + cleanText.slice(0, 64) + ":" + cleanText.slice(-80);
      hasHeader = Boolean(tid && (cleanText.includes("# Result: " + tid) || new RegExp("(?:^|\\n)(?:#\\s*)?Result:\\s*" + tid.replace(/[.*+?^${}()|[\\]\\\\]/g, "\\$&") + "(?:\\s|\\n|$)").test(cleanText)));
      hasActions = Array.from(latest.querySelectorAll('button[aria-label*="Copy" i], button[aria-label*="\u590d\u5236"], button[data-test-id="copy-button"], message-actions button, .response-footer button')).some((b) => isVisibleElement(b));
      if (low.length < 280 && (low.includes("something went wrong") || low.includes("encountered an error") || low.includes("could you try again") || low.includes("hard time fulfilling"))) err = true;
    }
    for (const al of document.querySelectorAll('[role="alert"], .error-message')) { const at = (al.innerText || "").toLowerCase(); if (isVisibleElement(al) && at.length < 280 && (at.includes("something went wrong") || at.includes("encountered an error") || at.includes("hard time fulfilling"))) err = true; }
    return { count, activeIdx, stopActive, err, len, imgCnt, svgCnt, sig, unclosedFence, hasHeader, hasSpinner, hasActions, text: cleanText };
  };
"""

AGY_DOM_JS = (
    "(arg) => {\n  if (window.__agyDom && window.__agyDom.__v === 5) return window.__agyDom;\n"
    + _SHARED_STOP_CORE_JS + _SEND_EXTRAS_JS + _TURN_HELPERS_JS + _AGY_DOM_EXTRAS_JS
    + "\n  const api = { __v: 5, checkAuth, isReady, probeSurfaceGuard, clickChatSurface, readPill, openModeMenu, pollOverlay, clickModelCandidate, enableToolMode, selectSkillSlash, confirmResearchPlan, extractCitedSources, extractCanvasArtifact, openUploadMenu, scoreInputs, probeUpload, dropzoneUpload, pasteText, send, stop, tagBaselineTurns, findActiveTurn, extractMarkdown, collectAssets, settleCheck, findActiveEditor, resolveComposerRoot, findSendButton, findStopButton, clickSendButton, clickStopButton, isStopActive, canDispatchEnter, isButtonEnabled, isExplicitlyHidden };\n"
    + "  return (window.__agyDom = api);\n}"
)

EXPORTS: Dict[str, str] = {
    "COMPOSER_CONTROLS_JS": COMPOSER_CONTROLS_JS, "STOP_CONTROLS_JS": STOP_CONTROLS_JS,
    "FIND_SEND_BUTTON_JS": FIND_SEND_BUTTON_JS, "FIND_STOP_BUTTON_JS": FIND_STOP_BUTTON_JS,
    "CHECK_STOP_ACTIVE_JS": CHECK_STOP_ACTIVE_JS, "CLICK_SEND_BUTTON_JS": CLICK_SEND_BUTTON_JS,
    "CLICK_STOP_BUTTON_JS": CLICK_STOP_BUTTON_JS, "CAN_DISPATCH_ENTER_JS": CAN_DISPATCH_ENTER_JS,
    "IS_EXPLICITLY_HIDDEN_JS": IS_EXPLICITLY_HIDDEN_JS, "DROPZONE_UPLOAD_JS": DROPZONE_UPLOAD_JS,
    "TAG_BASELINE_TURNS_JS": TAG_BASELINE_TURNS_JS, "FIND_ACTIVE_TURN_JS": FIND_ACTIVE_TURN_JS,
    "AGY_DOM_JS": AGY_DOM_JS,
}

def bind_js(fn_expr: str, *args: Any) -> str:
    """Bind a JS function expression with JSON-serialized arguments for immediate invocation."""
    src = fn_expr.strip()
    return f"({src})()" if not args else f"({src})({', '.join(json.dumps(a, ensure_ascii=False) for a in args)})"

@functools.lru_cache(maxsize=1)
def export_bundle_json() -> str:
    """Serialize all exported ES2020 primitives as JSON."""
    return json.dumps(EXPORTS, indent=2, sort_keys=True)

def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Export Gemini Composer Send/Stop DOM JS primitives")
    p.add_argument("--json", action="store_true", default=False, help="Print exported JS bundle as JSON")
    print(export_bundle_json() if p.parse_args(argv).json else ", ".join(sorted(EXPORTS.keys())))
    return 0

if __name__ == "__main__":
    sys.exit(main())
