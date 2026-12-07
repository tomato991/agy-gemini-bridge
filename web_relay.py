#!/usr/bin/env python3
"""Isolated Chrome CDP lifecycle and Web Gemini relay for agy-gemini-bridge."""

from __future__ import annotations

import base64
import contextlib
import errno
try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]
import inspect
import json
import math
import mimetypes
import os
import random
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple, Union

_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

import gemini_dom_js  # noqa: E402
import network_profile  # noqa: E402
import _bridge_util  # noqa: E402

DEFAULT_CDP_PORT = 9222
DEFAULT_CDP_URL = f"http://127.0.0.1:{DEFAULT_CDP_PORT}"
DEFAULT_GEMINI_URL = "https://gemini.google.com/app"
DEFAULT_CHROME_PROFILE_DIR = Path.home() / ".config" / "agy-gemini-bridge" / "chrome-profile"
HOST_DEVTOOLS_ACTIVE_PORT = (
    Path.home() / "Library" / "Application Support" / "Google" / "Chrome" / "DevToolsActivePort"
    if sys.platform == "darwin"
    else Path.home() / ".config" / "google-chrome" / "DevToolsActivePort"
)
DEFAULT_DEVTOOLS_ACTIVE_PORT_FILE = HOST_DEVTOOLS_ACTIVE_PORT
_ORIG_HOST_DEVTOOLS_ACTIVE_PORT = HOST_DEVTOOLS_ACTIVE_PORT
DEFAULT_ALLOW_WAIT_SECONDS = 60.0
DEFAULT_CDP_CONNECT_TIMEOUT_SECONDS = 10.0
DEFAULT_STATUS_PROBE_TIMEOUT_SECONDS = 2.0
BROWSER_HARNESS_PATH = Path.home() / ".local" / "share" / "jev-ultrafast" / ".venv" / "bin" / "browser-harness"
EGO_BROWSER_PATH = Path.home() / ".local" / "bin" / "ego-browser"
DEFAULT_MAX_PARALLEL_TABS = 6
MIN_PARALLEL_TABS = 1
MAX_PARALLEL_TABS = 8
DEFAULT_MAX_HEAVY_TABS = 4
DEFAULT_LAUNCH_PACE_SECONDS = 1.5
MIN_LAUNCH_PACE_SECONDS = 0.0
MAX_LAUNCH_PACE_SECONDS = 10.0
DEFAULT_STREAM_IDLE_SECONDS = 60.0
MIN_STREAM_GRACE_TIMEOUT_SECONDS = 30
MAX_STREAM_GRACE_SECONDS = 720
DEFAULT_UPLOAD_STALL_FAST_FAIL_S = network_profile.UPLOAD_READY_FALLBACK_SECONDS
MIN_UPLOAD_STALL_FAST_FAIL_S = 0.5
MAX_UPLOAD_STALL_FAST_FAIL_S = 120.0
DEFAULT_PASTE_CHUNK_BYTES = 16384
DROPZONE_MAX_BYTES = gemini_dom_js.DROPZONE_MAX_BYTES
DROPZONE_CHUNK_B64_CHARS = gemini_dom_js.DROPZONE_CHUNK_B64_CHARS


def _dropzone_upload_enabled() -> bool:
    return os.environ.get("AGY_ENABLE_DROPZONE_UPLOAD", "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )

CIRCUIT_BREAKER_COOLDOWN_SECONDS = 30.0
CIRCUIT_BREAKER_DECAY_SECONDS = 900.0
CIRCUIT_BREAKER_RECOVERY_STREAK = 5
CIRCUIT_BREAKER_MIN_TABS = 2

_RATE_LIMIT_PATTERNS = (
    re.compile(r"\b429\b"),
    re.compile(r"too\s+many\s+requests", re.IGNORECASE),
    re.compile(r"\bcaptcha\b", re.IGNORECASE),
    re.compile(r"verify\s+you\s+are\s+human", re.IGNORECASE),
    re.compile(r"unusual\s+traffic", re.IGNORECASE),
    re.compile(r"something\s+went\s+wrong", re.IGNORECASE),
)

UPLOAD_PREVIEW_SELECTORS = (
    "uploader-file-preview",
    "[data-test-id*='file-preview']",
    "[data-test-id*='attachment']",
    "[class*='file-preview']",
    "[class*='attachment-chip']",
)
UPLOAD_ERROR_SELECTORS = (
    "[role='alert']",
    "[data-test-id*='upload-error']",
    "[class*='upload-error']",
)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_DEVTOOLS_WS_RE = re.compile(r"^/devtools/browser/[A-Za-z0-9._-]+$")
_DEVTOOLS_REDACT_RE = re.compile(r"(/devtools/browser/)[^/?#\s]+")
_GEMINI_APP_PATH_RE = re.compile(r"^(?P<prefix>/u/\d+)?/app(?:/.*)?$")
_GEMINI_USER_PREFIX_RE = re.compile(r"^(/u/\d+)(?:/|$)")
_IMAGE_ONLY_TOKENS = frozenset({
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg", ".heic", ".avif", ".ico", ".tiff",
})
_TEXT_OR_DOC_TOKENS = frozenset({
    ".txt", "text/plain", "text/*", ".md", ".csv", ".json", ".pdf", "application/*",
})

MODEL_FALLBACK_CHAIN = (
    "4 Neon",
    "4 Carbon",
    "4 Hydrogen",
    "Pro",
    "Thinking",
    "Fast",
)

CHROME_BINARY_CANDIDATES = (
    "/opt/google/chrome/chrome",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "brave-browser",
)

_JS_THINKING_CORE = r"""
  const THINKING_LINE_RE = /^(?:show|hide)\s+thinking(?:\s*(?:process|steps))?(?:\s*[⌄^▾▴▼▲›»]+)?$/i;
  const BARE_SENTINEL_RE = /^(?:svg|code|show\s+thinking|hide\s+thinking|thinking|loading)\.?$/i;
  function normalizeTextLines(raw) {
    if (!raw) return "";
    const kept = [];
    for (const ln of String(raw).replace(/\r\n/g, "\n").replace(/\r/g, "\n").split("\n")) {
      if (!THINKING_LINE_RE.test(ln.trim())) kept.push(ln.replace(/\s+$/, ""));
    }
    return kept.join("\n").replace(/\n{3,}/g, "\n\n").trim();
  }
  function isBareSentinel(txt) { const t = normalizeTextLines(txt); return !t || BARE_SENTINEL_RE.test(t); }
  function isExplicitlyHidden(node) {
    if (!node || node.nodeType !== 1) return false;
    if (node.hidden === true || (node.hasAttribute && node.hasAttribute("hidden"))) return true;
    if (node.getAttribute && String(node.getAttribute("aria-hidden") || "").trim().toLowerCase() === "true") return true;
    if (typeof node.matches === "function" && node.matches('.cdk-visually-hidden, [class*="screen-reader"]')) return true;
    const cs = typeof getComputedStyle === "function" ? getComputedStyle(node) : null;
    if (cs && (cs.display === "none" || cs.visibility === "hidden" || cs.visibility === "collapse")) return true;
    return Boolean(node.style && (node.style.display === "none" || node.style.visibility === "hidden" || node.style.visibility === "collapse"));
  }
  const CHROME_TAGS = new Set(["script", "style", "button", "uploader-file-preview", "sources-list", "model-response-disclaimers", "tts-control-v2", "message-actions", "model-thoughts", "mat-icon"]);
  const CHROME_CLASSES = ["code-block-decoration", "buttons", "thoughts-container", "thoughts-wrapper", "thinking-toggle", "mat-icon"];
  function isChromeNode(node) {
    if (!node || node.nodeType !== 1) return false;
    if (isExplicitlyHidden(node)) return true;
    const tag = node.tagName ? node.tagName.toLowerCase() : "";
    if (CHROME_TAGS.has(tag)) return true;
    if (node.classList && CHROME_CLASSES.some((c) => node.classList.contains(c))) return true;
    const dtid = (node.getAttribute && (node.getAttribute("data-test-id") || "")).toLowerCase();
    if (dtid.includes("thought")) return true;
    const aria = (node.getAttribute && (node.getAttribute("aria-label") || "")).toLowerCase();
    return aria === "show thinking" || aria === "hide thinking";
  }
"""

EXTRACT_RESPONSE_MARKDOWN_JS = "(arg) => {\n  const selectors = Array.isArray(arg) ? arg : ((arg && arg.selectors) || []);\n  const minIndex = (!Array.isArray(arg) && arg && typeof arg.minIndex === \"number\") ? arg.minIndex : 0;\n  let root = null;\n  for (const sel of selectors) { const nodes = document.querySelectorAll(sel); if (nodes && nodes.length > minIndex) { root = nodes[nodes.length - 1]; break; } }\n  if (!root) return \"\";\n" + _JS_THINKING_CORE + r"""
  const isThinkingOrChrome = isChromeNode;
  function isCardContainer(node) {
    if (!node || node.nodeType !== 1) return false;
    const tag = node.tagName.toLowerCase(), dtid = (node.getAttribute("data-test-id") || "").toLowerCase(), cards = ["immersive-entry-chip", "design-canvas", "content-draft"];
    return cards.includes(tag) || (node.classList && cards.some((c) => node.classList.contains(c))) || cards.some((c) => dtid.includes(c));
  }
  function isContentSvg(svgEl) {
    if (!svgEl || svgEl.nodeType !== 1 || svgEl.tagName.toLowerCase() !== "svg" || !svgEl.hasAttribute("viewBox") || !(svgEl.getAttribute("viewBox") || "").trim()) return false;
    if (svgEl.closest("button, [role='button'], mat-icon, .mat-icon, message-actions, tts-control-v2, model-thoughts, .thoughts-container, .code-block-decoration, .buttons, mat-spinner, .spinner")) return false;
    if (!((svgEl.children && svgEl.children.length > 0) || Boolean((svgEl.innerHTML || "").trim()))) return false;
    try { const r = svgEl.getBoundingClientRect(); if (r && r.width > 0 && r.height > 0 && r.width <= 24 && r.height <= 24 && (svgEl.getAttribute("aria-hidden") === "true" || svgEl.closest(".icon, [class*='icon']"))) return false; } catch (_e) {}
    return true;
  }
  function serializeSvg(svgEl) {
    try { const xml = new XMLSerializer().serializeToString(svgEl).trim(); return xml ? "\n```svg\n" + xml + "\n```\n\n" : ""; } catch (_e) { return ""; }
  }
  function extractCodeLang(preEl, codeEl) {
    const m = (((codeEl && codeEl.className) || (preEl && preEl.className) || "").toString()).match(/language-([a-zA-Z0-9_+-]+)/);
    if (m) return m[1];
    const block = preEl ? preEl.closest("code-block") : null, header = block ? block.querySelector(".code-block-decoration span, [data-test-id='code-lang']") : null;
    const cand = header && header.innerText ? header.innerText.trim().split(/\s+/)[0].toLowerCase() : "";
    return (cand && /^[a-z0-9_+-]+$/.test(cand) && cand !== "copy" && cand !== "code") ? cand : "";
  }
  function renderCodeBlock(preEl, codeEl) {
    const targetCode = codeEl || preEl; if (!targetCode) return "";
    const lang = extractCodeLang(preEl || targetCode, codeEl || preEl);
    const codeText = ((targetCode.innerText !== undefined ? targetCode.innerText : targetCode.textContent) || "").replace(/\r\n/g, "\n").replace(/\n+$/, "");
    return codeText.trim() ? "\n```" + lang + "\n" + codeText + "\n```\n\n" : "";
  }
  function renderInline(node) {
    if (!node) return "";
    if (node.nodeType === 3) return node.nodeValue || "";
    if (node.nodeType !== 1 || isThinkingOrChrome(node)) return "";
    const tag = node.tagName.toLowerCase();
    if (tag === "br") return "\n";
    if (tag === "svg") return isContentSvg(node) ? serializeSvg(node) : "";
    if (tag === "code" && !node.closest("pre")) return "`" + (node.textContent || "").replace(/`/g, "\\`") + "`";
    const children = () => Array.from(node.childNodes).map(renderInline).join("");
    if (tag === "strong" || tag === "b") { const inner = children(); return inner ? "**" + inner + "**" : ""; }
    if (tag === "em" || tag === "i") { const inner = children(); return inner ? "*" + inner + "*" : ""; }
    if (tag === "a") { const href = node.getAttribute("href") || "", inner = children().trim(); return href ? "[" + (inner || href) + "](" + href + ")" : inner; }
    return children();
  }
  function renderCard(cardNode, listDepth) {
    const titleEl = cardNode.querySelector(".title, .card-title, .chip-title, [data-test-id*='title'], h1, h2, h3, h4");
    let title = titleEl ? normalizeTextLines(titleEl.innerText || titleEl.textContent || "") : "";
    if (isBareSentinel(title) || /^open$/i.test(title)) title = "";
    const parts = [];
    for (const child of cardNode.childNodes) {
      if (titleEl && child === titleEl) continue;
      const chunk = renderBlock(child, listDepth); if (chunk && chunk.trim()) parts.push(chunk);
    }
    let body = normalizeTextLines(parts.join("")) || normalizeTextLines(cardNode.getAttribute("data-content") || cardNode.getAttribute("data-markdown") || "");
    if (isBareSentinel(body)) body = "";
    if (!body) return title && !isBareSentinel(title) ? "\n### " + title + "\n\n" : "";
    return title ? "\n### " + title + "\n\n" + body + "\n\n" : "\n" + body + "\n\n";
  }
  function renderBlock(node, listDepth) {
    if (!node) return "";
    if (node.nodeType === 3) return node.nodeValue || "";
    if (node.nodeType !== 1 || isThinkingOrChrome(node)) return "";
    const tag = node.tagName.toLowerCase();
    if (tag === "code-block") { const preEl = node.querySelector("pre"), codeEl = node.querySelector("pre code") || preEl; if (codeEl) return renderCodeBlock(preEl || node, codeEl); }
    if (tag === "pre") return renderCodeBlock(node, node.querySelector("code") || node);
    if (tag === "svg") return isContentSvg(node) ? serializeSvg(node) : "";
    if (isCardContainer(node)) return renderCard(node, listDepth);
    if (/^h[1-6]$/.test(tag)) { const txt = Array.from(node.childNodes).map(renderInline).join("").trim(); return txt ? "\n" + "#".repeat(parseInt(tag.slice(1), 10)) + " " + txt + "\n\n" : ""; }
    if (tag === "p") { const txt = Array.from(node.childNodes).map(renderInline).join("").trim(); return txt ? txt + "\n\n" : ""; }
    if (tag === "blockquote") { const inner = Array.from(node.childNodes).map((c) => renderBlock(c, listDepth)).join("").trim(); return inner ? inner.split("\n").map((l) => "> " + l).join("\n") + "\n\n" : ""; }
    if (tag === "ul" || tag === "ol") {
      const items = []; let idx = 1;
      for (const child of node.children) {
        if (child.tagName && child.tagName.toLowerCase() === "li") {
          const prefix = tag === "ol" ? (idx++) + ". " : "- ", indent = "  ".repeat(listDepth), itemParts = [];
          for (const gc of child.childNodes) {
            const gtag = gc.nodeType === 1 ? gc.tagName.toLowerCase() : "";
            if (gtag === "ul" || gtag === "ol") itemParts.push("\n" + renderBlock(gc, listDepth + 1).replace(/\n+$/, ""));
            else if (gtag === "pre" || gtag === "p" || gtag === "code-block" || gtag === "svg") itemParts.push(renderBlock(gc, listDepth).trim());
            else itemParts.push(renderInline(gc));
          }
          const body = itemParts.join("").trim(); if (body) items.push(indent + prefix + body);
        }
      }
      return items.length ? items.join("\n") + "\n\n" : "";
    }
    if (tag === "table") {
      const rows = Array.from(node.querySelectorAll("tr")); if (!rows.length) return "";
      const lines = [];
      rows.forEach((tr, rIdx) => {
        const cells = Array.from(tr.querySelectorAll("th, td")).map((td) => (td.innerText || td.textContent || "").replace(/\s+/g, " ").trim().replace(/\|/g, "\\|"));
        if (cells.length) { lines.push("| " + cells.join(" | ") + " |"); if (rIdx === 0) lines.push("| " + cells.map(() => "---").join(" | ") + " |"); }
      });
      return lines.length ? "\n" + lines.join("\n") + "\n\n" : "";
    }
    if (tag === "hr") return "\n---\n\n";
    return Array.from(node.childNodes).map((c) => renderBlock(c, listDepth)).join("");
  }
  function extractCleanFallbackText(node) { return !node ? "" : (node.nodeType === 3 ? (node.nodeValue || "") : (node.nodeType !== 1 || isThinkingOrChrome(node) ? "" : Array.from(node.childNodes).map(extractCleanFallbackText).join(" "))); }
  let out = normalizeTextLines(renderBlock(root, 0));
  if (!out) out = normalizeTextLines(extractCleanFallbackText(root)) || normalizeTextLines(root.innerText !== undefined ? root.innerText : (root.textContent || ""));
  return isBareSentinel(out) ? "" : out;
}
"""

DEFAULT_EDITOR_SELECTORS = (
    "rich-textarea .ql-editor", ".ql-editor", 'rich-textarea div[role="textbox"]',
    'rich-textarea div[contenteditable="true"]', 'div[contenteditable="true"][role="textbox"]',
    'div[contenteditable="true"]', "textarea",
)

def _build_paste_js(with_fallback: bool) -> str:
    fb = (
        '    let cur = el.innerText !== undefined ? el.innerText : (el.textContent || "");\n'
        '    if (!cur.trim()) {\n'
        '      let inserted = false;\n'
        '      try { inserted = document.execCommand("insertText", false, text); } catch (_eExec) {}\n'
        '      cur = el.innerText !== undefined ? el.innerText : (el.textContent || "");\n'
        '      if (inserted && cur.trim()) methodUsed = "execCommand";\n'
        '      else if (!cur.trim()) {\n'
        '        el.textContent = text;\n'
        '        el.dispatchEvent(new InputEvent("input", {bubbles: true, inputType: "insertText", data: text}));\n'
        '        cur = el.innerText !== undefined ? el.innerText : (el.textContent || "");\n'
        '        methodUsed = "dom_fallback";\n'
        '      }\n'
        '    }\n'
        if with_fallback
        else '    const cur = el.innerText !== undefined ? el.innerText : (el.textContent || "");\n'
    )
    return (
        '({selectors, text}) => {\n'
        '  const ordered = ["rich-textarea .ql-editor", ".ql-editor"].concat(Array.isArray(selectors) ? selectors : []);\n'
        '  let el = null;\n'
        '  for (const sel of ordered) { const found = document.querySelector(sel); if (found) { el = found; break; } }\n'
        '  if (!el) return {ok: false, reason: "no_element", text: ""};\n'
        '  el.focus();\n'
        '  let methodUsed = "synthetic_paste";\n'
        '  try {\n'
        '    if (el.tagName && el.tagName.toLowerCase() === "textarea") {\n'
        '      const proto = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value");\n'
        '      if (proto && proto.set) proto.set.call(el, text); else el.value = text;\n'
        '      el.dispatchEvent(new Event("input", {bubbles: true})); el.dispatchEvent(new Event("change", {bubbles: true}));\n'
        '      const val = el.value || "";\n'
        '      return {ok: Boolean(val.trim()), method: "textarea_value", length: val.length, text: val};\n'
        '    }\n'
        '    const sel = window.getSelection();\n'
        '    if (sel) { const r = document.createRange(); r.selectNodeContents(el); sel.removeAllRanges(); sel.addRange(r); }\n'
        '    try { document.execCommand("delete", false, null); } catch (_eDel) {}\n'
        '    try { const dt = new DataTransfer(); dt.setData("text/plain", text); el.dispatchEvent(new ClipboardEvent("paste", {bubbles: true, cancelable: true, clipboardData: dt})); } catch (_ePaste) {}\n'
        + fb +
        '    return {ok: Boolean(cur.trim()), method: methodUsed, length: cur.length, text: cur};\n'
        '  } catch (err) { return {ok: false, reason: String(err), text: ""}; }\n'
        '}\n'
    )

SYNTHETIC_PASTE_JS = _build_paste_js(False)
INSERT_TEXT_JS = _build_paste_js(True)

CLEAR_EDITOR_JS = r"""
({selectors}) => {
  for (const sel of ["rich-textarea .ql-editor", ".ql-editor"].concat(Array.isArray(selectors) ? selectors : [])) {
    const el = document.querySelector(sel); if (!el) continue; el.focus();
    if (el.tagName && el.tagName.toLowerCase() === "textarea") { el.value = ""; el.dispatchEvent(new Event("input", {bubbles: true})); return true; }
    const winSel = window.getSelection(); if (winSel) { const range = document.createRange(); range.selectNodeContents(el); winSel.removeAllRanges(); winSel.addRange(range); }
    try { document.execCommand("delete", false, null); } catch (_eDel) {}
    if ((el.innerText || el.textContent || "").length > 0) { el.textContent = ""; el.dispatchEvent(new InputEvent("input", {bubbles: true, inputType: "deleteContentBackward", data: ""})); }
    return true;
  }
  return false;
}
"""

READ_EDITOR_TEXT_JS = r"""
({selectors}) => {
  for (const sel of ["rich-textarea .ql-editor", ".ql-editor"].concat(Array.isArray(selectors) ? selectors : [])) {
    const el = document.querySelector(sel); if (!el) continue;
    return {found: true, text: (el.tagName && el.tagName.toLowerCase() === "textarea") ? (el.value || "") : (el.innerText !== undefined ? el.innerText : (el.textContent || ""))};
  }
  return {found: false, text: ""};
}
"""

OPEN_UPLOAD_MENU_JS = r"""
() => {
  const vis = Array.from(document.querySelectorAll('button, [role="button"]')).filter((el) => { const r = el.getBoundingClientRect(), st = getComputedStyle(el); return r.width > 0 && r.height > 0 && st.display !== "none" && st.visibility !== "hidden" && !el.disabled; });
  const label = (el) => (el.getAttribute("aria-label") || "") + " " + (el.innerText || "");
  const btn = vis.find((el) => /upload\s*&\s*tools/i.test(label(el))) || vis.find((el) => /upload|add files|\u4e0a\u4f20|\u6dfb\u52a0/i.test(label(el))) || document.querySelector('[data-test-id*="upload"] button, button[data-test-id*="upload"]');
  if (btn) { btn.click(); return true; }
  return false;
}
"""

CLICK_UPLOAD_FILES_MENU_ITEM_JS = r"""
() => {
  for (const el of document.querySelectorAll('.cdk-overlay-pane [role="menuitem"], .cdk-overlay-pane button, .cdk-overlay-pane [role="option"]')) {
    const r = el.getBoundingClientRect(), st = getComputedStyle(el);
    if (r.width <= 0 || r.height <= 0 || st.display === "none" || st.visibility === "hidden") continue;
    const txt = (el.innerText || el.getAttribute("aria-label") || "").trim();
    if (/upload files?|from computer|upload from computer|\u4e0a\u4f20\u6587\u4ef6|\u4ece\u8ba1\u7b97\u673a\u4e0a\u4f20/i.test(txt)) { el.click(); return txt || "clicked"; }
  }
  return "";
}
"""

SCORE_AND_MARK_FILE_INPUT_JS = r"""
() => {
  const inputs = [], seen = new Set();
  const collectInputs = (rootNode) => {
    if (!rootNode || seen.has(rootNode)) return;
    seen.add(rootNode);
    if (rootNode.querySelectorAll) {
      rootNode.querySelectorAll("input[data-agy-idx]").forEach((el) => el.removeAttribute("data-agy-idx"));
      rootNode.querySelectorAll('input[type="file"]').forEach((el) => inputs.push(el));
      rootNode.querySelectorAll("*").forEach((el) => { if (el.shadowRoot) collectInputs(el.shadowRoot); });
    }
  };
  collectInputs(document);
  const hasComposerAncestor = (node) => { for (let cur = node; cur; cur = (cur.getRootNode && cur.getRootNode().host) || null) if (cur.closest && cur.closest("rich-textarea, chat-window, .input-area, .input-area-container, [data-test-id*='composer'], form")) return true; return false; };
  const imageTokens = new Set([".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg", ".heic", ".avif", ".ico", ".tiff"]), textTokens = new Set([".txt", "text/plain", "text/*", ".md", ".csv", ".json", ".pdf", "application/*"]);
  let best = null, validCount = 0; const summary = [];
  inputs.forEach((el, idx) => {
    const acceptRaw = (el.getAttribute("accept") || "").trim(), tokens = acceptRaw.toLowerCase().split(",").map((s) => s.trim()).filter(Boolean);
    const isGeneric = tokens.length === 0 || tokens.includes("*/*"), hasText = tokens.some((t) => textTokens.has(t) || t.startsWith("text/"));
    const isImageOnly = tokens.length > 0 && !isGeneric && !hasText && tokens.every((t) => t.startsWith("image/") || imageTokens.has(t)), inComposer = hasComposerAncestor(el);
    let score = -1;
    if (!el.disabled && !isImageOnly) {
      score = 10 + (tokens.includes(".txt") || tokens.includes("text/plain") || tokens.includes("text/*") ? 50 : (isGeneric ? 30 : 0));
      if (inComposer) score += 25; if (((el.className || "").toString()).includes("hidden-file-input")) score += 10; if (el.multiple) score += 5;
    }
    summary.push({ idx, accept: acceptRaw, disabled: Boolean(el.disabled), multiple: Boolean(el.multiple), inComposer, score });
    if (score >= 0) { validCount += 1; if (!best || score > best.score) best = { el, score, accept: acceptRaw, inComposer }; }
  });
  if (best) best.el.setAttribute("data-agy-idx", "0");
  return { found: Boolean(best), count: inputs.length, validCount, selectedAccept: best ? best.accept : "", selectedInComposer: best ? best.inComposer : false, selectedMultiple: best ? Boolean(best.el.multiple) : false, candidatesSummary: summary.slice(0, 6) };
}
"""

PROBE_UPLOAD_STATE_JS = r"""
(arg) => {
  const previewSelectors = (arg && arg.previewSelectors) || ["uploader-file-preview"], errorSelectors = (arg && arg.errorSelectors) || ["[role='alert']"], expectedNames = ((arg && arg.expectedNames) || []).map((n) => String(n || "").toLowerCase()).filter(Boolean), u = (location.href || "").toLowerCase();
  let authError = "";
  if (u.includes("accounts.google.com") || u.includes("/servicelogin") || u.includes("/signin") || u.includes("sorry/index")) authError = "redirect:" + (location.pathname || "/");
  else if (document.querySelector('input[type="password"], iframe[src*="recaptcha"], iframe[src*="turnstile"], .g-recaptcha, #captcha-form')) authError = "auth_gate:" + (location.pathname || "/");
  const vis = (el) => { const r = el.getBoundingClientRect(), st = getComputedStyle(el); return r.width > 0 && r.height > 0 && st.display !== "none" && st.visibility !== "hidden"; };
  const box = document.querySelector('rich-textarea div[role="textbox"], rich-textarea div[contenteditable="true"], div[contenteditable="true"][role="textbox"], textarea');
  const hasComposer = Boolean(box && box.getBoundingClientRect().width > 0 && box.getBoundingClientRect().height > 0);
  let errorText = "";
  for (const esel of errorSelectors) {
    for (const el of document.querySelectorAll(esel)) { if (vis(el)) { const t = (el.innerText || el.textContent || "").trim(); if (t) { errorText = t.slice(0, 200); break; } } }
    if (errorText) break;
  }
  const chipSet = new Set();
  for (const sel of previewSelectors) { try { document.querySelectorAll(sel).forEach((el) => { if (vis(el)) chipSet.add(el); }); } catch (_e) {} }
  const chips = Array.from(chipSet), chipTexts = chips.map((el) => (el.innerText || el.textContent || el.getAttribute("aria-label") || "").toLowerCase());
  const matchedCount = expectedNames.filter((name) => chipTexts.some((t) => t.includes(name))).length;
  const spinSels = "mat-spinner, mat-progress-spinner, [role='progressbar'], .spinner", spinSet = new Set();
  for (const chip of chips) chip.querySelectorAll(spinSels).forEach((s) => spinSet.add(s));
  document.querySelectorAll("uploader-file-preview mat-spinner, uploader-file-preview mat-progress-spinner, uploader-file-preview [role='progressbar'], uploader-file-preview .spinner").forEach((s) => spinSet.add(s));
  const visSpins = Array.from(spinSet).filter((el) => vis(el) && getComputedStyle(el).opacity !== "0").length;
  return { count: chips.length, matchedCount, visSpins, errorText, authError, hasComposer, urlPath: location.pathname || "/" };
}
"""


_THINKING_TOGGLE_LINE_RE = re.compile(
    r"^(?:show|hide)\s+thinking(?:\s*(?:process|steps))?(?:\s*[⌄^▾▴▼▲›»]+)?$",
    re.IGNORECASE,
)
_BARE_SENTINEL_RE = re.compile(
    r"^(?:svg|code|show\s+thinking|hide\s+thinking|thinking|loading)\.?$",
    re.IGNORECASE,
)
_MULTI_NL_RE = re.compile(r"\n{3,}")
_FENCE_RE = re.compile(r"(?m)^[ \t]*`{3,}")


def normalize_stream_text(text: Optional[str]) -> str:
    """Normalize streamed response text by stripping thinking-toggle collapse chrome."""
    if not text:
        return ""
    raw = str(text)
    if "\r" in raw:
        raw = raw.replace("\r\n", "\n").replace("\r", "\n")
    if (
        " \n" not in raw
        and "\t\n" not in raw
        and "hink" not in raw
        and "HINK" not in raw
        and "\x0b" not in raw
        and "\x0c" not in raw
        and raw.isascii()
    ):
        collapsed = raw.strip()
    else:
        has_think = "thinking" in raw.lower()
        if has_think:
            kept = [
                line.rstrip()
                for line in raw.split("\n")
                if not (line.lstrip()[:1] in "sShH" and _THINKING_TOGGLE_LINE_RE.match(line.strip()))
            ]
            collapsed = "\n".join(kept).strip()
        else:
            collapsed = "\n".join(map(str.rstrip, raw.split("\n"))).strip()
    return _MULTI_NL_RE.sub("\n\n", collapsed) if "\n\n\n" in collapsed else collapsed


def is_bare_extraction_sentinel(text: Optional[str], *, _already_normalized: bool = False) -> bool:
    """Return True if text is only a bare UI placeholder label such as 'SVG' or 'Code'."""
    norm = str(text or "").strip() if _already_normalized else normalize_stream_text(text).strip()
    if not norm or len(norm) > 48:
        return False
    return bool(_BARE_SENTINEL_RE.match(norm))


def _has_odd_fence(text: str) -> bool:
    """Return True if text has an odd number of Markdown code-fence delimiters."""
    pos = text.find("```")
    if pos < 0:
        return False
    count, n = 0, len(text)
    while pos >= 0:
        ls = text.rfind("\n", 0, pos) + 1
        if pos == ls or text[ls:pos].strip(" \t") == "":
            count += 1
        end = pos + 3
        while end < n and text[end] == "`":
            end += 1
        pos = text.find("```", end)
    return (count % 2) == 1


class StreamSettleSnapshot:
    """Immutable-style snapshot returned by StreamSettleTracker.update()."""

    def __init__(self, *, ack: bool, settled: bool, stable_hits: int, stable_span_s: float, has_content: bool, normalized_text: str, last_growth_at: Optional[float], grace_entered: bool, grace_stop_gone_at: Optional[float], possible_truncation: bool = False, stall_recovered: int = 0) -> None:
        self.ack, self.settled, self.stable_hits, self.stable_span_s = ack, settled, stable_hits, stable_span_s
        self.has_content, self.normalized_text, self.last_growth_at = has_content, normalized_text, last_growth_at
        self.grace_entered, self.grace_stop_gone_at = grace_entered, grace_stop_gone_at
        self.possible_truncation, self.stall_recovered = possible_truncation, stall_recovered

    def __repr__(self) -> str:
        return f"StreamSettleSnapshot(ack={self.ack!r}, settled={self.settled!r}, stable_hits={self.stable_hits!r}, stable_span_s={self.stable_span_s!r}, has_content={self.has_content!r}, possible_truncation={self.possible_truncation!r}, stall_recovered={self.stall_recovered!r})"

    def __eq__(self, other: object) -> bool:
        return self.__dict__ == other.__dict__ if isinstance(other, StreamSettleSnapshot) else NotImplemented


class StreamSettleTracker:
    """Unified stream acknowledgement and settle tracker across CDP, harness, and warm pool."""

    def __init__(
        self,
        *,
        baseline_count: int = 0,
        min_stable_hits: int = 3,
        min_stable_span_s: float = 2.0,
        fence_stall_span_s: float = 8.0,
    ) -> None:
        self.baseline_count = max(0, int(baseline_count))
        self.min_stable_hits = max(1, int(min_stable_hits))
        self.min_stable_span_s = max(0.0, float(min_stable_span_s))
        self.fence_stall_span_s = max(self.min_stable_span_s, float(fence_stall_span_s))
        self.ack = False
        self.settled = False
        self.stable_hits = 0
        self.stable_span_s = 0.0
        self.normalized_text = ""
        self.max_len = 0
        self.max_img_count = 0
        self.last_growth_at: Optional[float] = None
        self.grace_entered = False
        self.grace_stop_gone_at: Optional[float] = None
        self._stable_since: Optional[float] = None
        self._last_sig: Any = ""
        self._last_raw_text: Optional[str] = None
        self._last_clean_text: str = ""
        self._last_odd_fence: Optional[bool] = None
        self._fence_stall_open = False
        self.stall_recovered = 0
        self.possible_truncation = False

    def update(
        self,
        *,
        text: str = "",
        response_count: int = 0,
        stop_visible: bool = False,
        has_spinner: bool = False,
        img_count: int = 0,
        now: Optional[float] = None,
        require_img: bool = False,
        sig_override: Optional[str] = None,
        unclosed_fence: Optional[bool] = None,
    ) -> StreamSettleSnapshot:
        t_now = time.monotonic() if now is None else float(now)
        if type(text) is str and text == self._last_raw_text:
            clean_text = self._last_clean_text
            cached_odd_fence = self._last_odd_fence
        else:
            norm = normalize_stream_text(text)
            clean_text = "" if (len(norm) <= 48 and is_bare_extraction_sentinel(norm, _already_normalized=True)) else norm
            cached_odd_fence = None
            if type(text) is str:
                self._last_raw_text = text
                self._last_clean_text = clean_text
                self._last_odd_fence = None
        self.normalized_text = clean_text

        cnt = int(response_count or 0)
        imgs = max(0, int(img_count or 0))
        if cnt > self.baseline_count or stop_visible:
            self.ack = True

        has_content = (imgs > 0) if require_img else (bool(clean_text) or imgs > 0)

        cur_len = len(clean_text)
        if cur_len > self.max_len or imgs > self.max_img_count:
            self.max_len = max(self.max_len, cur_len)
            self.max_img_count = max(self.max_img_count, imgs)
            self.last_growth_at = t_now

        if stop_visible or has_spinner:
            if self.max_len > 0 or self.max_img_count > 0 or self.last_growth_at is not None:
                self.grace_entered = True
            self.grace_stop_gone_at = None
        elif self.grace_entered and self.grace_stop_gone_at is None:
            self.grace_stop_gone_at = t_now

        in_settle_phase = self.ack and not stop_visible and not has_spinner and has_content
        if unclosed_fence is not None:
            odd_fence = bool(unclosed_fence)
        elif in_settle_phase or (self._fence_stall_open and has_content):
            if cached_odd_fence is None:
                cached_odd_fence = _has_odd_fence(clean_text)
                if type(text) is str and text == self._last_raw_text:
                    self._last_odd_fence = cached_odd_fence
            odd_fence = cached_odd_fence
        else:
            odd_fence = False

        if in_settle_phase:
            if odd_fence:
                self._fence_stall_open = True
            else:
                if self._fence_stall_open:
                    self.stall_recovered += 1
                    self._fence_stall_open = False
                self.possible_truncation = False
            sig: Any = sig_override if sig_override is not None else (cur_len, imgs, clean_text)
            if sig == self._last_sig and self._stable_since is not None:
                self.stable_hits += 1
                self.stable_span_s = max(0.0, t_now - self._stable_since)
            else:
                self._last_sig = sig
                self.stable_hits = 1
                self._stable_since = t_now
                self.stable_span_s = 0.0
            eff_span_s = self.fence_stall_span_s if odd_fence else self.min_stable_span_s
            self.settled = (
                self.stable_hits >= self.min_stable_hits
                and self.stable_span_s >= eff_span_s
            )
            if self.settled and odd_fence:
                self.possible_truncation = True
        else:
            if not odd_fence and has_content and self._fence_stall_open:
                self.stall_recovered += 1
                self._fence_stall_open = False
                self.possible_truncation = False
            self._last_sig = ""
            self.stable_hits = 0
            self._stable_since = None
            self.stable_span_s = 0.0
            self.settled = False

        return StreamSettleSnapshot(
            ack=self.ack,
            settled=self.settled,
            stable_hits=self.stable_hits,
            stable_span_s=self.stable_span_s,
            has_content=has_content,
            normalized_text=self.normalized_text,
            last_growth_at=self.last_growth_at,
            grace_entered=self.grace_entered,
            grace_stop_gone_at=self.grace_stop_gone_at,
            possible_truncation=self.possible_truncation,
            stall_recovered=self.stall_recovered,
        )


STREAM_SETTLE_TRACKER_JS = "() => {\n" + _JS_THINKING_CORE + r"""
  const normalizeThinkingText = normalizeTextLines;
  function hasUnclosedCodeFence(cleanText) {
    const matches = String(cleanText || "").match(/^[ \t]*`{3,}/gm);
    return Boolean(matches && (matches.length % 2 === 1));
  }
  function extractCleanResponseText(root) {
    if (!root) return "";
    function walk(node) {
      if (!node) return "";
      if (node.nodeType === 3) return node.nodeValue || "";
      if (node.nodeType !== 1 || isChromeNode(node)) return "";
      const tag = node.tagName ? node.tagName.toLowerCase() : "";
      if (tag === "svg" && node.hasAttribute && node.hasAttribute("viewBox")) return "[svg:" + (node.innerHTML ? node.innerHTML.length : 0) + "]";
      return Array.from(node.childNodes).map(walk).join((tag === "p" || tag === "div" || tag === "li" || tag === "pre") ? "\n" : "");
    }
    const walked = normalizeThinkingText(walk(root));
    if (walked) return BARE_SENTINEL_RE.test(walked) ? "" : walked;
    const raw = normalizeThinkingText(root.innerText !== undefined ? root.innerText : (root.textContent || ""));
    return (!raw || BARE_SENTINEL_RE.test(raw)) ? "" : raw;
  }
  function createStreamSettleTracker(opts) {
    const o = opts || {}, baselineCount = Math.max(0, Number(o.baselineCount || 0));
    const minStableHits = Math.max(1, Number(o.minStableHits || 3));
    const minStableSpanMs = Math.max(0, Number(o.minStableSpanMs !== undefined ? o.minStableSpanMs : 2000));
    const fenceStallSpanMs = Math.max(minStableSpanMs, Number(o.fenceStallSpanMs !== undefined ? o.fenceStallSpanMs : 8000));
    const tracker = {
      ack: false, settled: false, stableHits: 0, stableSpanMs: 0, stableSince: 0, lastSig: "",
      maxLen: 0, maxImgCnt: 0, lastGrowthAt: 0, graceEntered: false, graceStopGoneAt: 0,
      fenceStallOpen: false, stallRecovered: 0, possibleTruncation: false,
      update: function (sample) {
        const p = sample || {}, now = Number(p.now !== undefined ? p.now : Date.now());
        const count = Number(p.count || 0), stopVisible = Boolean(p.stopActive || p.stopVisible), hasSpinner = Boolean(p.hasSpinner);
        const imgCnt = Math.max(0, Number(p.imgCnt || p.imgCount || 0)), svgCnt = Math.max(0, Number(p.svgCnt || 0));
        const normText = normalizeThinkingText(p.text || ""), sentinel = normText ? BARE_SENTINEL_RE.test(normText) : false;
        const cleanText = sentinel ? "" : normText, curLen = cleanText ? cleanText.length : (sentinel ? 0 : Number(p.len || 0));
        if (count > baselineCount || stopVisible) tracker.ack = true;
        const hasContent = p.requireImg ? (imgCnt > 0) : (curLen > 0 || imgCnt > 0 || svgCnt > 0);
        if (curLen > tracker.maxLen || imgCnt > tracker.maxImgCnt) {
          tracker.maxLen = Math.max(tracker.maxLen, curLen); tracker.maxImgCnt = Math.max(tracker.maxImgCnt, imgCnt); tracker.lastGrowthAt = now;
        }
        if (stopVisible || hasSpinner) {
          if (tracker.maxLen > 0 || tracker.maxImgCnt > 0 || tracker.lastGrowthAt > 0) tracker.graceEntered = true;
          tracker.graceStopGoneAt = 0;
        } else if (tracker.graceEntered && !tracker.graceStopGoneAt) tracker.graceStopGoneAt = now;
        const oddFence = p.unclosedFence !== undefined ? Boolean(p.unclosedFence) : hasUnclosedCodeFence(cleanText);
        if (tracker.ack && !stopVisible && !hasSpinner && hasContent) {
          if (oddFence) tracker.fenceStallOpen = true;
          else { if (tracker.fenceStallOpen) { tracker.stallRecovered += 1; tracker.fenceStallOpen = false; } tracker.possibleTruncation = false; }
          const sig = p.sig !== undefined ? String(p.sig) : (curLen + ":" + imgCnt + ":" + svgCnt + ":" + cleanText);
          if (sig === tracker.lastSig && tracker.stableSince > 0) {
            tracker.stableHits += 1; tracker.stableSpanMs = Math.max(0, now - tracker.stableSince);
          } else { tracker.lastSig = sig; tracker.stableHits = 1; tracker.stableSince = now; tracker.stableSpanMs = 0; }
          tracker.settled = tracker.stableHits >= minStableHits && tracker.stableSpanMs >= (oddFence ? fenceStallSpanMs : minStableSpanMs);
          if (tracker.settled && oddFence) tracker.possibleTruncation = true;
        } else {
          if (!oddFence && hasContent && tracker.fenceStallOpen) { tracker.stallRecovered += 1; tracker.fenceStallOpen = false; tracker.possibleTruncation = false; }
          tracker.lastSig = ""; tracker.stableHits = 0; tracker.stableSince = 0; tracker.stableSpanMs = 0; tracker.settled = false;
        }
        return {
          ack: tracker.ack, settled: tracker.settled, stableHits: tracker.stableHits, stableSpanMs: tracker.stableSpanMs,
          hasContent, normalizedText: cleanText, lastGrowthAt: tracker.lastGrowthAt, graceEntered: tracker.graceEntered,
          graceStopGoneAt: tracker.graceStopGoneAt, possibleTruncation: tracker.possibleTruncation, stallRecovered: tracker.stallRecovered,
        };
      },
    };
    return tracker;
  }
  return { normalizeThinkingText, isBareSentinel, isExplicitlyHidden, hasUnclosedCodeFence, extractCleanResponseText, createStreamSettleTracker };
}
"""


class WebRelayError(RuntimeError):
    """Base error for Web Gemini CDP browser lifecycle and relay operations."""


class WebRelayAuthError(WebRelayError):
    """Raised when Google authentication, login wall, or anti-bot gate is detected."""


class WebRelayUploadError(WebRelayError):
    """Raised when attachment preparation, file input selection, or preview settle fails."""


class WebRelayTimeoutError(WebRelayError):
    """Raised when a Web Gemini relay times out (optionally carrying partial generated Markdown)."""

    def __init__(self, message: str, *, partial_md: str = "", partial_chars: Optional[int] = None, chat_url: str = "", timeout_s: Optional[int] = None, task_id: str = "") -> None:
        super().__init__(message)
        self.partial_md = str(partial_md or "")
        self.partial_chars = int(partial_chars) if partial_chars is not None else len(self.partial_md)
        self.chat_url = str(chat_url or "")
        self.timeout_s = int(timeout_s) if timeout_s is not None else None
        self.task_id = str(task_id or "")


def suggested_retry_timeout(current_timeout_s: float) -> int:
    """Return a monotonic retry --timeout suggestion (>= 300s, never smaller than current)."""
    try:
        cur = max(0, int(round(float(current_timeout_s))))
    except (TypeError, ValueError):
        return 300
    if cur < 300:
        return 300
    return min(900, ((cur + 179) // 60) * 60) if cur < 900 else cur


def resolve_cdp_connect_timeout_ms(wait_allow_seconds: float, *, allow_pending: bool = False, connect_timeout_s: Optional[float] = None) -> int:
    """Bound Playwright connect_over_cdp timeout unless an interactive Allow popup is pending."""
    if connect_timeout_s is not None:
        return max(1000, int(float(connect_timeout_s) * 1000.0))
    wait_s = max(1.0, float(wait_allow_seconds))
    return max(1000, int((wait_s if allow_pending else min(wait_s, DEFAULT_CDP_CONNECT_TIMEOUT_SECONDS)) * 1000.0))


def _format_timeout_recovery_hint(*, base_msg: str, task_id: str, timeout_s: int, chat_url: str = "", partial_chars: int = 0) -> str:
    parts = [base_msg.rstrip(".")]
    if partial_chars > 0:
        parts.append(f"Captured {partial_chars} chars of partial Markdown")
    safe_url = redact_ws_url(chat_url) if chat_url else ""
    parts.extend([
        f"chat_url={safe_url or '<unavailable>'}",
        f"Retry with --timeout {suggested_retry_timeout(timeout_s)} (current {int(timeout_s)}s)",
        f"or recover without rerunning via `agy-bridge pull-doc --task-id {task_id} --latest --collect` or Copy + `agy-bridge submit --task-id {task_id} --clipboard && agy-bridge collect --task-id {task_id}`",
    ])
    return ". ".join(parts) + "."


@dataclass(frozen=True)
class DevToolsActivePort:
    """Validated Chrome DevToolsActivePort descriptor."""
    port: int
    ws_path: str

    @property
    def browser_ws_url(self) -> str:
        return f"ws://127.0.0.1:{self.port}{self.ws_path}"

    @property
    def redacted_ws_url(self) -> str:
        return redact_ws_url(self.browser_ws_url) or ""


def redact_ws_url(url: Optional[str]) -> Optional[str]:
    """Mask browser WebSocket capability UUIDs so they never appear in logs or status JSON."""
    return None if url is None else _DEVTOOLS_REDACT_RE.sub(r"\1<redacted>", str(url))


def _is_wsl_env() -> bool:
    if os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"):
        return True
    try:
        proc_ver = Path("/proc/version")
        return proc_ver.is_file() and "microsoft" in proc_ver.read_text(encoding="utf-8", errors="replace").lower()
    except OSError:
        return False


from _bridge_util import _devtools_active_port_candidates as _shared_devtools_cands


def _devtools_active_port_candidates(*, platform: Optional[str] = None, home_dir: Optional[Path] = None, wsl_users_root: Optional[Path] = None) -> List[Path]:
    eff_wsl = wsl_users_root if (wsl_users_root is not None or _is_wsl_env()) else Path("/nonexistent_wsl_root")
    return [Path(p) for p in _shared_devtools_cands(platform=platform, home_dir=home_dir, wsl_users_root=eff_wsl, include_override=False)]


def _resolve_active_port_file(active_port_file: Optional[Union[str, Path]] = None) -> Path:
    if active_port_file is not None:
        return Path(active_port_file).expanduser()
    if DEFAULT_DEVTOOLS_ACTIVE_PORT_FILE != _ORIG_HOST_DEVTOOLS_ACTIVE_PORT:
        return Path(DEFAULT_DEVTOOLS_ACTIVE_PORT_FILE).expanduser()
    if HOST_DEVTOOLS_ACTIVE_PORT != _ORIG_HOST_DEVTOOLS_ACTIVE_PORT:
        return Path(HOST_DEVTOOLS_ACTIVE_PORT).expanduser()
    primary = Path(HOST_DEVTOOLS_ACTIVE_PORT).expanduser()
    if primary.is_file():
        return primary
    return next((c for c in _devtools_active_port_candidates() if c.is_file()), primary)


def read_devtools_active_port(path: Optional[Union[str, Path]] = None) -> Optional[DevToolsActivePort]:
    """Parse and strictly validate Chrome's DevToolsActivePort file."""
    target = _resolve_active_port_file(path)
    try:
        if not target.is_file():
            return None
        raw_bytes = target.read_bytes()
        if not raw_bytes or len(raw_bytes) > 4096 or b"\r" in raw_bytes or b"\x00" in raw_bytes:
            return None
        raw = raw_bytes.decode("utf-8", errors="strict")
    except (OSError, UnicodeDecodeError):
        return None
    lines = raw.split("\n")
    if lines and lines[-1] == "":
        lines = lines[:-1]
    if len(lines) != 2:
        return None
    port_str, ws_path = lines
    if not port_str or port_str != port_str.strip() or not port_str.isdigit():
        return None
    port = int(port_str)
    if not (1 <= port <= 65535) or not ws_path or ws_path != ws_path.strip() or any(ch.isspace() for ch in ws_path):
        return None
    if not ws_path.startswith("/devtools/browser/") or not _DEVTOOLS_WS_RE.match(ws_path):
        return None
    return DevToolsActivePort(port=port, ws_path=ws_path)


def _is_loopback_port_listening(port: int, timeout: float = 0.8) -> bool:
    try:
        port_i = int(port)
    except (TypeError, ValueError):
        return False
    if not (1 <= port_i <= 65535):
        return False
    try:
        with socket.create_connection(("127.0.0.1", port_i), timeout=max(0.05, float(timeout))):
            return True
    except OSError:
        return False


def _probe_cdp_target_tcp(target_url: str, timeout: float = 1.0) -> Tuple[bool, str]:
    """Fast-fail TCP pre-probe for loopback CDP URLs (ws:// or http://) before Playwright connect."""
    raw = str(target_url or "").strip()
    if not raw:
        return False, "empty CDP target URL"
    try:
        parsed = urllib.parse.urlparse(raw)
    except Exception:
        return True, "unparsed_target"
    host, port = (parsed.hostname or "").strip().lower(), parsed.port
    if host in ("127.0.0.1", "localhost", "::1") and port is not None:
        return (True, f"loopback port {port} listening") if _is_loopback_port_listening(port, timeout=timeout) else (False, f"loopback port {port} is closed/unreachable")
    return True, "non_loopback_or_no_port"


def _probe_cdp_http_status(cdp_url: str, timeout: float = DEFAULT_STATUS_PROBE_TIMEOUT_SECONDS) -> Tuple[Optional[int], Optional[Dict[str, Any]], str]:
    url = cdp_url.rstrip("/") + "/json/version"
    try:
        with _loopback_opener().open(urllib.request.Request(url, method="GET"), timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if not (200 <= status < 300):
                return status, None, f"HTTP {status} from {url}"
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return status, (data if isinstance(data, dict) else {"raw": data}), ""
    except urllib.error.HTTPError as exc:
        return exc.code, None, f"HTTP {exc.code}: {exc.reason}"
    except Exception as exc:
        return None, None, str(exc)


def _fetch_cdp_version(cdp_url: str, timeout: float = 2.0) -> Optional[Dict[str, Any]]:
    status, data, _ = _probe_cdp_http_status(cdp_url, timeout=timeout)
    return data if (status is not None and 200 <= status < 300) else None


_ORIG_FETCH_CDP_VERSION = _fetch_cdp_version


def _cdp_disc_res(state: str, *, reachable: bool = False, ws_url: Optional[str] = None, redacted: Optional[str] = None, source: Optional[str] = None, port: Optional[int] = None, detail: str = "", ver: Optional[Dict[str, Any]] = None) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    return ({"state": state, "reachable": reachable, "browser_ws_url": ws_url, "redacted_ws_url": redacted, "source": source, "port": port, "detail": detail}, ver)


def _discover_cdp_endpoint_with_version(cdp_url: str = DEFAULT_CDP_URL, active_port_file: Optional[Path] = None, timeout: float = DEFAULT_STATUS_PROBE_TIMEOUT_SECONDS, allow_remote: bool = False) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    try:
        parsed = urllib.parse.urlsplit((cdp_url or "").strip())
    except ValueError as exc:
        return _cdp_disc_res("invalid_endpoint", detail=f"Invalid CDP URL: {exc}")
    scheme, host = (parsed.scheme or "").lower(), (parsed.hostname or "").lower()
    if scheme not in ("http", "https", "ws", "wss") or not host:
        return _cdp_disc_res("invalid_endpoint", detail=f"Unsupported or malformed CDP URL scheme: {redact_ws_url(cdp_url)}")
    if not allow_remote and host not in _LOOPBACK_HOSTS:
        return _cdp_disc_res("invalid_endpoint", port=parsed.port, detail=f"Refusing non-loopback CDP endpoint host: {host}")

    if scheme in ("ws", "wss"):
        ws_port = parsed.port
        if ws_port is None or not (1 <= ws_port <= 65535):
            return _cdp_disc_res("invalid_endpoint", redacted=redact_ws_url(cdp_url), source="explicit_ws", port=ws_port, detail="Explicit WebSocket CDP URL must specify a valid port")
        listening = True if (allow_remote and host not in _LOOPBACK_HOSTS) else _is_loopback_port_listening(ws_port, timeout=min(0.8, max(0.2, float(timeout))))
        clean_cdp = cdp_url.strip()
        if listening:
            return _cdp_disc_res("ws_available", reachable=True, ws_url=clean_cdp, redacted=redact_ws_url(clean_cdp), source="explicit_ws", port=ws_port)
        return _cdp_disc_res("unreachable", redacted=redact_ws_url(clean_cdp), source="explicit_ws", port=ws_port, detail=f"Explicit WebSocket port {ws_port} is not listening")

    http_port = parsed.port or (443 if scheme == "https" else 80)
    if _fetch_cdp_version is not _ORIG_FETCH_CDP_VERSION:
        http_data = _fetch_cdp_version(cdp_url, timeout=timeout)
        http_status: Optional[int] = 200 if http_data is not None else None
        http_err = "" if http_data is not None else "CDP HTTP endpoint unavailable"
    else:
        http_status, http_data, http_err = _probe_cdp_http_status(cdp_url, timeout=timeout)

    if http_status is not None and 200 <= http_status < 300:
        raw_ws = http_data.get("webSocketDebuggerUrl") if isinstance(http_data, dict) else None
        clean_ws: Optional[str] = None
        if isinstance(raw_ws, str) and raw_ws.strip():
            cand_ws = raw_ws.strip()
            try:
                ws_parsed = urllib.parse.urlsplit(cand_ws)
            except ValueError:
                ws_parsed = None
            if ws_parsed is None or ws_parsed.scheme.lower() not in ("ws", "wss") or not ws_parsed.hostname or (not allow_remote and ws_parsed.hostname.lower() not in _LOOPBACK_HOSTS):
                return _cdp_disc_res("invalid_endpoint", source="http_json_version", port=http_port, detail="Refusing non-loopback or invalid webSocketDebuggerUrl from /json/version")
            clean_ws = cand_ws
        return _cdp_disc_res("http_ok", reachable=True, ws_url=clean_ws, redacted=redact_ws_url(clean_ws), source="http_json_version", port=http_port, ver=http_data)

    if http_status == 403:
        return _cdp_disc_res("permission_blocked", source="http_json_version", port=http_port, detail="permission_blocked: Chrome Allow popup pending")

    dtp_path = _resolve_active_port_file(active_port_file)
    dtp = read_devtools_active_port(dtp_path)
    if dtp is not None:
        if _is_loopback_port_listening(dtp.port, timeout=min(0.8, max(0.2, float(timeout)))):
            msg = "HTTP /json/version returned 404; discovered live DevToolsActivePort" if http_status == 404 else "Discovered live DevToolsActivePort"
            return _cdp_disc_res("ws_available", reachable=True, ws_url=dtp.browser_ws_url, redacted=dtp.redacted_ws_url, source="DevToolsActivePort", port=dtp.port, detail=msg)
        return _cdp_disc_res("stale", redacted=dtp.redacted_ws_url, source="DevToolsActivePort", port=dtp.port, detail=f"DevToolsActivePort port {dtp.port} is not listening (stale)")
    if dtp_path.exists():
        return _cdp_disc_res("invalid_endpoint", source="DevToolsActivePort", port=http_port, detail="DevToolsActivePort exists but failed validation")
    detail = f"HTTP 404 at {cdp_url}/json/version and no DevToolsActivePort" if http_status == 404 else (http_err or f"CDP endpoint {cdp_url} unreachable")
    return _cdp_disc_res("unreachable", port=http_port, detail=detail)


def discover_cdp_endpoint(cdp_url: str = DEFAULT_CDP_URL, active_port_file: Optional[Path] = None, timeout: float = DEFAULT_STATUS_PROBE_TIMEOUT_SECONDS, allow_remote: bool = False) -> Dict[str, Any]:
    """Discover an existing Chrome CDP HTTP or DevToolsActivePort WebSocket endpoint safely."""
    return _discover_cdp_endpoint_with_version(cdp_url=cdp_url, active_port_file=active_port_file, timeout=timeout, allow_remote=allow_remote)[0]


_GEMINI_EXCLUDED_USAGE_RE = re.compile(r"^/(?:u/\d+/)?usage/?$", re.IGNORECASE)
_GEMINI_ROUTE_CID_RE = re.compile(r"/app/([A-Za-z0-9_-]+)(?:/|$)")


def _parse_gemini_route_parts(url: str) -> Tuple[str, str, Optional[str]]:
    """Extract (path, canonical_account_id, conversation_id) ignoring query & hash."""
    try:
        path = urllib.parse.urlsplit(str(url or "").strip()).path or "/"
    except ValueError:
        path = "/"
    m_acct, m_cid = _GEMINI_USER_PREFIX_RE.match(path), _GEMINI_ROUTE_CID_RE.search(path)
    return path, (m_acct.group(1).split("/")[-1] if m_acct else "0"), (m_cid.group(1) if m_cid else None)


def classify_gemini_url_transition(start_url: str, current_url: str) -> str:
    """Classify URL transition as EXCLUDED_ROUTE | ACCOUNT_SWITCH | SAME_CONVERSATION | NAV_HIJACK."""
    cur_path, cur_acct, cur_cid = _parse_gemini_route_parts(current_url)
    if _GEMINI_EXCLUDED_USAGE_RE.match(cur_path):
        return "EXCLUDED_ROUTE"
    _, start_acct, start_cid = _parse_gemini_route_parts(start_url)
    if start_acct != cur_acct:
        return "ACCOUNT_SWITCH"
    return "SAME_CONVERSATION" if (start_cid is None or start_cid == cur_cid) else "NAV_HIJACK"


def infer_gemini_route(tab_urls: Sequence[str], explicit_url: Optional[str] = None) -> Dict[str, Any]:
    """Infer clean Gemini app URL and /u/<n> account prefix without copying conversation IDs."""
    if explicit_url is not None and str(explicit_url).strip() and str(explicit_url).strip().upper() != "AUTO":
        raw_explicit = str(explicit_url).strip()
        try:
            parsed = urllib.parse.urlsplit(raw_explicit)
        except ValueError as exc:
            raise WebRelayError(f"Invalid explicit Gemini URL: {exc}") from exc
        if parsed.scheme.lower() != "https" or (parsed.hostname or "").lower() != "gemini.google.com":
            raise WebRelayError(f"Explicit Gemini URL must use https://gemini.google.com (got: {raw_explicit})")
        path = parsed.path or "/app"
        if _GEMINI_EXCLUDED_USAGE_RE.match(path):
            raise WebRelayError(f"Explicit Gemini URL points to excluded route: {raw_explicit}")
        m_prefix = _GEMINI_USER_PREFIX_RE.match(path)
        prefix = m_prefix.group(1) if m_prefix else ""
        clean_url = f"https://gemini.google.com{path}" if "/gem/" in path else f"https://gemini.google.com{prefix}/app"
        return {"origin": "https://gemini.google.com", "account_prefix": prefix, "clean_url": clean_url, "source": "explicit"}

    for raw_url in tab_urls:
        if not isinstance(raw_url, str) or not raw_url.strip():
            continue
        try:
            parsed = urllib.parse.urlsplit(raw_url.strip())
        except ValueError:
            continue
        if parsed.scheme.lower() != "https" or (parsed.hostname or "").lower() != "gemini.google.com" or _GEMINI_EXCLUDED_USAGE_RE.match(parsed.path or ""):
            continue
        m = _GEMINI_APP_PATH_RE.match(parsed.path or "")
        if m:
            prefix = m.group("prefix") or ""
            return {"origin": "https://gemini.google.com", "account_prefix": prefix, "clean_url": f"https://gemini.google.com{prefix}/app", "source": "existing_tab"}
    return {"origin": "https://gemini.google.com", "account_prefix": "", "clean_url": DEFAULT_GEMINI_URL, "source": "generic_app"}


def prepare_upload_spec(source_path: Path, staging_dir: Path) -> Dict[str, Any]:
    """Prepare a Gemini-compatible upload spec, staging .md/.markdown files as UTF-8 .txt copies."""
    src, stg = Path(source_path).expanduser().resolve(), Path(staging_dir).expanduser().resolve()
    if not src.is_file() or src.stat().st_size <= 0:
        raise WebRelayUploadError(f"Attachment file missing or empty: {src.name}")
    stg.mkdir(parents=True, exist_ok=True)
    if src.suffix.lower() in {".md", ".markdown"}:
        base_name = "agy-code-snapshot" if (src.stem.upper() == "SNAPSHOT" or "code_snapshot" in src.stem.lower()) else (re.sub(r"[^A-Za-z0-9._-]+", "-", src.stem).strip("-") or "agy-attachment")
        dest, counter = (stg / f"{base_name}.txt").resolve(), 2
        while dest.exists():
            dest, counter = (stg / f"{base_name}-{counter}.txt").resolve(), counter + 1
        try:
            dest.relative_to(stg)
        except ValueError as exc:
            raise WebRelayUploadError("Staged upload path escaped staging directory") from exc
        dest.write_text(src.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
        return {"source_path": str(src), "upload_path": str(dest), "display_name": dest.name, "mime_type": "text/plain", "is_temp_copy": True}
    return {"source_path": str(src), "upload_path": str(src), "display_name": src.name, "mime_type": mimetypes.guess_type(src.name)[0] or "text/plain", "is_temp_copy": False}


_BUNDLE_BINARY_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".ico", ".tiff", ".svg", ".heic", ".avif",
    ".pdf", ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".glb", ".gltf", ".usdc", ".usda",
    ".bin", ".exe", ".dll", ".so", ".dylib", ".pyc", ".whl", ".mp3", ".mp4", ".wav", ".ogg", ".woff", ".woff2", ".ttf", ".otf",
})
_BUNDLE_TEXT_EXTS = frozenset({
    ".txt", ".md", ".markdown", ".py", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".json", ".jsonl", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".csv", ".tsv",
    ".xml", ".html", ".htm", ".css", ".scss", ".sh", ".bash", ".zsh", ".sql", ".rs", ".go",
    ".java", ".kt", ".c", ".cc", ".cpp", ".cxx", ".h", ".hpp", ".log", ".diff", ".patch", ".rst", ".tex",
})


def _is_text_attachment(path: Path) -> bool:
    ext = path.suffix.lower()
    if ext in _BUNDLE_BINARY_EXTS:
        return False
    if ext in _BUNDLE_TEXT_EXTS:
        return True
    try:
        sample = path.read_bytes()[:4096]
        if b"\x00" in sample:
            return False
        sample.decode("utf-8")
        return True
    except (OSError, UnicodeDecodeError):
        return False


def prepare_upload_specs(file_paths: Sequence[Path], staging_dir: Path, *, skip_missing: bool = True) -> Tuple[List[Dict[str, Any]], int]:
    """Stage attachments and aggregate multiple text files into a single agy_context_bundle.txt."""
    stg = Path(staging_dir).expanduser().resolve()
    stg.mkdir(parents=True, exist_ok=True)
    unique_paths, seen, attach_chars = [], set(), 0
    for raw_p in file_paths:
        if raw_p is None:
            continue
        resolved = Path(raw_p).expanduser().resolve()
        key = str(resolved)
        if key in seen:
            continue
        if not resolved.is_file() or resolved.stat().st_size <= 0:
            if skip_missing:
                continue
            raise WebRelayUploadError(f"Attachment file missing or empty: {resolved.name}")
        seen.add(key); unique_paths.append(resolved)
        try:
            attach_chars += len(resolved.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            attach_chars += resolved.stat().st_size
    if not unique_paths:
        return [], 0
    text_paths = [p for p in unique_paths if _is_text_attachment(p)]
    non_text_paths = [p for p in unique_paths if not _is_text_attachment(p)]
    specs: List[Dict[str, Any]] = []
    if len(text_paths) > 1:
        try:
            bundle_path = network_profile.build_single_txt_bundle(text_paths, stg)
            specs.append({"source_path": str(text_paths[0]), "source_paths": [str(p) for p in text_paths], "upload_path": str(bundle_path), "display_name": bundle_path.name, "mime_type": "text/plain", "is_temp_copy": True, "is_bundle": True})
            text_paths = []
        except ValueError:
            pass
    specs.extend(prepare_upload_spec(tp, stg) for tp in (*text_paths, *non_text_paths))
    return specs, attach_chars


def cleanup_upload_specs(specs: Sequence[Dict[str, Any]]) -> None:
    """Remove any temporary staged upload copies without modifying original source files."""
    for spec in specs:
        if isinstance(spec, dict) and spec.get("is_temp_copy") and spec.get("upload_path"):
            with contextlib.suppress(OSError):
                Path(str(spec["upload_path"])).unlink(missing_ok=True)


def score_file_input(attrs: Dict[str, Any]) -> int:
    """Score a DOM file <input> candidate; returns < 0 for disabled or image-only inputs."""
    if not isinstance(attrs, dict) or attrs.get("disabled"):
        return -1
    input_type = str(attrs.get("type") or "file").strip().lower()
    if input_type and input_type != "file":
        return -1
    tokens = [tok.strip() for tok in str(attrs.get("accept") or "").strip().lower().split(",") if tok.strip()]
    is_generic = (not tokens) or ("*/*" in tokens)
    has_text = any(tok in _TEXT_OR_DOC_TOKENS or tok.startswith("text/") for tok in tokens)
    if tokens and not is_generic and not has_text and all(tok.startswith("image/") or tok in _IMAGE_ONLY_TOKENS for tok in tokens):
        return -1
    score = 10 + (50 if any(tok in {".txt", "text/plain", "text/*"} for tok in tokens) else (30 if is_generic else 0))
    if attrs.get("in_composer") or attrs.get("inside_composer"):
        score += 25
    if "hidden-file-input" in str(attrs.get("class_name") or attrs.get("class") or ""):
        score += 10
    return score + (5 if attrs.get("multiple") else 0)


def choose_file_input(candidates: Sequence[Dict[str, Any]]) -> int:
    """Return index of best compatible file input candidate, or -1 if none qualify."""
    best_idx, best_score = -1, -1
    for idx, cand in enumerate(candidates):
        sc = score_file_input(cand)
        if sc > best_score:
            best_score, best_idx = sc, idx
    return best_idx


from _bridge_util import _loopback_opener, _playwright_available


@contextlib.contextmanager
def _loopback_no_proxy_env() -> Iterator[None]:
    """Ensure 127.0.0.1 and localhost bypass proxy during Playwright CDP connect."""
    saved = {k: os.environ.get(k) for k in ("NO_PROXY", "no_proxy")}
    for k, orig in saved.items():
        existing = [p.strip() for p in (orig or "").split(",") if p.strip()]
        for host in ("127.0.0.1", "localhost"):
            if host not in existing:
                existing.append(host)
        os.environ[k] = ",".join(existing)
    try:
        yield
    finally:
        for k, orig in saved.items():
            if orig is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = orig


def detect_display_env() -> Dict[str, str]:
    """Return an env dict preserving os.environ with local X11 DISPLAY/Xauthority auto-detection."""
    env = os.environ.copy()
    if not env.get("DISPLAY"):
        x11_dir = Path("/tmp/.X11-unix")
        if (x11_dir / "X1").exists():
            env["DISPLAY"] = ":1"
        elif x11_dir.is_dir():
            try:
                sockets = sorted((int(e.name[1:]) for e in x11_dir.iterdir() if e.name.startswith("X") and e.name[1:].isdigit()))
                if sockets:
                    env["DISPLAY"] = f":{sockets[0]}"
            except OSError:
                pass
    if not env.get("XAUTHORITY"):
        cands: List[Path] = [Path(f"/run/user/{os.getuid()}/gdm/Xauthority")] if hasattr(os, "getuid") else []
        with contextlib.suppress(RuntimeError):
            cands.append(Path.home() / ".Xauthority")
        for cand in cands:
            try:
                if cand.is_file():
                    env["XAUTHORITY"] = str(cand)
                    break
            except OSError:
                continue
    return env


def _ensure_profile_dir(profile_dir: Optional[Union[str, Path]] = None) -> Path:
    prof = (Path(profile_dir) if profile_dir is not None else DEFAULT_CHROME_PROFILE_DIR).expanduser().resolve()
    prof.mkdir(parents=True, exist_ok=True)
    os.chmod(prof, 0o700)
    return prof


def _find_chrome_binary() -> str:
    for cand in CHROME_BINARY_CANDIDATES:
        if os.path.isabs(cand):
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                return cand
        elif (found := shutil.which(cand)):
            return found
    raise WebRelayError("Google Chrome binary not found (checked /opt/google/chrome/chrome and google-chrome in PATH).")


def _iter_chrome_processes() -> List[Tuple[int, List[str]]]:
    results: List[Tuple[int, List[str]]] = []
    proc_root = Path("/proc")
    if proc_root.is_dir():
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                raw = (entry / "cmdline").read_bytes()
            except OSError:
                continue
            args = [part.decode("utf-8", errors="replace") for part in raw.split(b"\x00") if part]
            if args and any(tok in os.path.basename(args[0]).lower() for tok in ("chrome", "chromium")):
                results.append((int(entry.name), args))
        return results
    try:
        proc = subprocess.run(["ps", "-ax", "-o", "pid=,command="], capture_output=True, text=True, timeout=3.0, check=False)
        if proc.returncode != 0:
            return results
        for line in (proc.stdout or "").splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) != 2 or not parts[0].isdigit():
                continue
            try:
                args = shlex.split(parts[1].strip())
            except ValueError:
                args = parts[1].strip().split()
            if args and any(tok in os.path.basename(args[0]).lower() for tok in ("chrome", "chromium")):
                results.append((int(parts[0]), args))
    except Exception:
        return results
    return results


def _find_dedicated_chrome_pids(profile_dir: Path, port: Optional[int] = None, root_only: bool = False) -> List[int]:
    target_prof = str(profile_dir.expanduser().resolve())
    matched: List[int] = []
    for pid, args in _iter_chrome_processes():
        if root_only and any(a.startswith("--type=") for a in args):
            continue
        arg_profile, arg_port = None, None
        for idx, arg in enumerate(args):
            if arg.startswith("--user-data-dir="):
                arg_profile = arg.split("=", 1)[1]
            elif arg == "--user-data-dir" and idx + 1 < len(args):
                arg_profile = args[idx + 1]
            elif arg.startswith("--remote-debugging-port="):
                with contextlib.suppress(ValueError):
                    arg_port = int(arg.split("=", 1)[1])
        if not arg_profile:
            continue
        try:
            norm_arg_prof = str(Path(arg_profile).expanduser().resolve())
        except OSError:
            norm_arg_prof = arg_profile
        if norm_arg_prof != target_prof:
            continue
        if port is not None and not any(a.startswith("--type=") for a in args) and arg_port is not None and arg_port != port:
            continue
        matched.append(pid)
    return sorted(matched)


from _bridge_util import _is_flock_held, _pid_alive


def browser_start(port: int = DEFAULT_CDP_PORT, profile_dir: Optional[Union[str, Path]] = None, url: str = DEFAULT_GEMINI_URL, headless: bool = False) -> Dict[str, Any]:
    """Launch isolated Google Chrome detached on 127.0.0.1:<port> or reuse idempotently."""
    prof = _ensure_profile_dir(profile_dir)
    cdp_url = f"http://127.0.0.1:{int(port)}"
    if (existing_version := _fetch_cdp_version(cdp_url, timeout=1.5)) is not None:
        pids = _find_dedicated_chrome_pids(prof, port=port, root_only=True)
        return {"status": "OK", "command": "browser_start", "action": "reused", "already_running": True, "pid": pids[0] if pids else None, "cdp_url": cdp_url, "port": int(port), "profile_dir": str(prof), "headless": headless, "version": existing_version}
    chrome_bin, env = _find_chrome_binary(), detect_display_env()
    if sys.platform != "darwin" and not headless and not env.get("DISPLAY") and not env.get("WAYLAND_DISPLAY"):
        raise WebRelayError("No DISPLAY or WAYLAND_DISPLAY detected (and /tmp/.X11-unix/X* absent). Pass --headless or start an X11 desktop session first.")
    base_flags = [f"--remote-debugging-port={int(port)}", "--remote-debugging-address=127.0.0.1", f"--user-data-dir={prof}", "--no-first-run", "--no-default-browser-check"]
    if headless:
        base_flags.append("--headless=new")
    cmd = [chrome_bin, *network_profile.build_chromium_launch_args(base_flags, env=env)] + ([url] if url else [])
    log_path = prof / "chrome_cdp.log"
    with open(log_path, "ab") as log_fh:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log_fh, stderr=subprocess.STDOUT, env=env, start_new_session=True, close_fds=True)
    deadline, version_info = time.monotonic() + 8.0, None
    while time.monotonic() < deadline:
        if (version_info := _fetch_cdp_version(cdp_url, timeout=1.0)) is not None:
            break
        if (rc := proc.poll()) is not None:
            tail = ""
            with contextlib.suppress(OSError):
                tail = log_path.read_text(encoding="utf-8", errors="replace")[-500:].strip()
            raise WebRelayError(f"Chrome exited prematurely (code {rc}) before CDP opened on {cdp_url}: {tail}")
        time.sleep(0.25)
    if version_info is None:
        raise WebRelayError(f"Timed out after 8s waiting for Chrome CDP endpoint at {cdp_url} (see {log_path}).")
    return {"status": "OK", "command": "browser_start", "action": "started", "already_running": False, "pid": proc.pid, "cdp_url": cdp_url, "port": int(port), "profile_dir": str(prof), "headless": headless, "display": env.get("DISPLAY"), "version": version_info}


def browser_stop(port: int = DEFAULT_CDP_PORT, profile_dir: Optional[Union[str, Path]] = None) -> Dict[str, Any]:
    """Terminate ONLY the dedicated agy-gemini-bridge Chrome profile process."""
    prof = (Path(profile_dir) if profile_dir is not None else DEFAULT_CHROME_PROFILE_DIR).expanduser().resolve()
    if prof == (Path.home() / ".config" / "google-chrome").resolve():
        raise WebRelayError("Refusing to stop user's main Chrome profile (~/.config/google-chrome).")
    target_pids = _find_dedicated_chrome_pids(prof, port=port, root_only=True) or _find_dedicated_chrome_pids(prof, port=None, root_only=False)
    if not target_pids:
        return {"status": "OK", "command": "browser_stop", "was_running": False, "stopped_pids": [], "port": int(port), "profile_dir": str(prof)}
    stopped: List[int] = []
    for pid in target_pids:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGTERM)
            stopped.append(pid)
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and _find_dedicated_chrome_pids(prof, port=None, root_only=False):
        time.sleep(0.2)
    for pid in _find_dedicated_chrome_pids(prof, port=None, root_only=False):
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)
            if pid not in stopped:
                stopped.append(pid)
    return {"status": "OK", "command": "browser_stop", "was_running": True, "stopped_pids": sorted(stopped), "port": int(port), "profile_dir": str(prof)}


def _pw_any_visible(page: Any, selectors: Sequence[str], timeout_ms: int = 300) -> Optional[str]:
    for sel in selectors:
        try:
            if page.locator(sel).first.is_visible(timeout=timeout_ms) is True:
                return sel
        except Exception:
            continue
    return None


def _check_auth_or_captcha(page: Any) -> Optional[str]:
    """Return diagnostic reason if page shows login redirect or anti-bot gate, else None."""
    raw_url = getattr(page, "url", None)
    url = raw_url if isinstance(raw_url, str) else ""
    if any(tok in url.lower() for tok in ("accounts.google.com", "/servicelogin", "/signin", "sorry/index")):
        return f"redirected_to_auth:{url}"
    if (hit := _pw_any_visible(page, ('input[type="password"]', 'iframe[src*="recaptcha"]', 'iframe[src*="turnstile"]', ".g-recaptcha", "#captcha-form"))):
        return f"auth_or_captcha_selector:{hit}"
    if not _pw_any_visible(page, ('rich-textarea div[contenteditable="true"]', 'div[contenteditable="true"][role="textbox"]')):
        if (shit := _pw_any_visible(page, ('a[href*="accounts.google.com"]', 'button:has-text("Sign in")', 'a:has-text("Sign in")', 'button:has-text("登录")', 'a:has-text("登录")'))):
            return f"signin_button_visible:{shit}"
    return None


def browser_status(cdp_url: str = DEFAULT_CDP_URL, profile_dir: Optional[Union[str, Path]] = None, active_port_file: Optional[Path] = None) -> Dict[str, Any]:
    """Inspect CDP endpoint, DevToolsActivePort, browser-harness, and Gemini status without hanging."""
    prof = (Path(profile_dir) if profile_dir is not None else DEFAULT_CHROME_PROFILE_DIR).expanduser().resolve()
    host_dtp = _resolve_active_port_file(active_port_file)
    existing_chrome, cdp_version = _discover_cdp_endpoint_with_version(cdp_url=cdp_url, active_port_file=host_dtp, timeout=DEFAULT_STATUS_PROBE_TIMEOUT_SECONDS)
    cdp_reachable = bool(cdp_version is not None or existing_chrome.get("reachable"))
    harness_bin = _resolve_browser_harness_bin()
    harness = harness_bin or BROWSER_HARNESS_PATH.expanduser()
    harness_exists, harness_exec = harness.exists(), harness.is_file() and os.access(harness, os.X_OK)
    harness_status, pw_avail = get_browser_harness_status(require_existing_daemon=False), _playwright_available()
    dedicated_pids = _find_dedicated_chrome_pids(prof, root_only=True)
    gemini_logged_in = login_required = gemini_login_checked = False
    check_error: Optional[str] = None

    if existing_chrome.get("state") == "http_ok" and cdp_version is not None and pw_avail:
        try:
            from playwright.sync_api import sync_playwright
            with _loopback_no_proxy_env(), sync_playwright() as pw:
                browser = pw.chromium.connect_over_cdp(cdp_url, timeout=2000)
                try:
                    page = (browser.contexts[0] if browser.contexts else browser.new_context()).new_page()
                    try:
                        page.goto(DEFAULT_GEMINI_URL, wait_until="domcontentloaded", timeout=15000)
                        if (auth_reason := _check_auth_or_captcha(page)):
                            login_required, gemini_logged_in, gemini_login_checked, check_error = True, False, True, auth_reason
                        else:
                            editor_found = False
                            for sel in ('rich-textarea div[contenteditable="true"]', 'div[contenteditable="true"][role="textbox"]', 'div[contenteditable="true"]', "textarea"):
                                try:
                                    page.locator(sel).first.wait_for(state="visible", timeout=4000); editor_found = True; break
                                except Exception:
                                    continue
                            gemini_logged_in, login_required, gemini_login_checked = editor_found, not editor_found, True
                    finally:
                        with contextlib.suppress(Exception): page.close()
                finally:
                    with contextlib.suppress(Exception): browser.close()
        except Exception as exc:
            check_error = redact_ws_url(str(exc))

    gemini_login_state = ("logged_in" if gemini_logged_in else "login_required") if gemini_login_checked else "unprobed_existing_chrome"
    ego_bin = _resolve_ego_browser_bin()
    ego_exists, ego_exec = bool(ego_bin and ego_bin.exists()), bool(ego_bin and ego_bin.is_file() and os.access(ego_bin, os.X_OK))
    ready_for_relay = bool(harness_status.get("ready_for_relay") if "ready_for_relay" in harness_status else harness_status.get("browser_ready"))
    authorization_required = bool(not ready_for_relay and (existing_chrome.get("state") == "permission_blocked" or harness_status.get("permission_blocked") or (harness_status.get("installed") and existing_chrome.get("state") == "ws_available" and not harness_status.get("browser_ready"))))

    if authorization_required:
        next_action = recommended_action = "Run: agy-bridge browser connect --wait-allow 60"
    elif ready_for_relay:
        next_action = recommended_action = 'Ready for automated relay (existing Chrome): agy-bridge relay --task-id <taskId> --mode auto (or agy-bridge run "Smoke" --reuse-existing --no-launch)'
    elif not cdp_reachable:
        next_action = "Run: agy-bridge browser start (or use --mode ego-browser)" if ego_exec else "Run: agy-bridge browser start"
        recommended_action = "Run: agy-bridge browser connect --wait-allow 60" if harness_status.get("needs_connect") else ("Ready via Ego Lite: agy-bridge relay --task-id <taskId> --mode auto (or --mode ego-browser); or run agy-bridge browser start for Chrome CDP" if ego_exec else next_action)
    elif not pw_avail:
        next_action = recommended_action = "Install python playwright (`pip install playwright`) or use: agy-bridge relay --mode bundle"
    elif existing_chrome.get("state") == "ws_available" and not harness_status.get("installed"):
        next_action = recommended_action = 'Existing Chrome DevToolsActivePort detected (Playwright CDP mode): run `agy-bridge run "Hello" --reuse-existing` (click Allow in Chrome when prompted), or run `agy-bridge browser start` for an isolated :9222 Chrome profile'
    elif login_required or not gemini_logged_in:
        next_action = recommended_action = "Log into https://gemini.google.com/app once in the dedicated Chrome window (~/.config/agy-gemini-bridge/chrome-profile)"
    else:
        next_action = recommended_action = "Ready for automated relay: agy-bridge relay --task-id <taskId> --mode cdp"

    return {
        "status": "OK", "command": "browser_status", "cdp_url": cdp_url, "cdp_reachable": cdp_reachable, "cdp_version": cdp_version,
        "profile_dir": str(prof), "dedicated_pids": dedicated_pids,
        "host_devtools_active_port": {"path": str(host_dtp), "exists": host_dtp.exists()},
        "existing_chrome": {k: existing_chrome.get(k) for k in ("state", "reachable", "redacted_ws_url", "source", "port", "detail")},
        "browser_harness": {"path": str(harness), "exists": harness_exists, "executable": harness_exec},
        "browser_harness_status": harness_status,
        "ego_browser": {"path": str(ego_bin or EGO_BROWSER_PATH), "exists": ego_exists, "executable": ego_exec},
        "playwright_available": pw_avail, "gemini_logged_in": gemini_logged_in, "gemini_login_checked": gemini_login_checked,
        "gemini_login_state": gemini_login_state, "login_required": login_required, "authorization_required": authorization_required,
        "check_error": check_error, "next_action": next_action, "recommended_action": recommended_action,
    }


def _build_model_candidates(requested_model: str) -> List[str]:
    ordered: List[str] = []
    seen = set()
    for item in [requested_model] + list(MODEL_FALLBACK_CHAIN):
        norm = (item or "").strip()
        if not norm:
            continue
        key = norm.lower()
        if key not in seen:
            seen.add(key)
            ordered.append(norm)
    return ordered


def _build_thinking_candidates(thinking: str) -> List[str]:
    """Return ordered lowercase thinking-level candidates with XHigh -> High fallback."""
    want = (thinking or "").strip().lower()
    if not want:
        return []
    if want in ("xhigh", "extra high", "extra-high"):
        return ["xhigh", "extra high", "high"]
    return [want]


def _model_matches_label(label: str, cand: str, *, allow_bare: bool = True) -> bool:
    """Match a model pill/item label against cand (full match first, optional bare word-boundary)."""
    low = (label or "").strip().lower()
    target = (cand or "").strip().lower()
    if not low or not target:
        return False
    if target in low:
        return True
    if allow_bare:
        bare = re.sub(r"^4\s+", "", target).strip()
        if bare and re.search(rf"(?<![a-z0-9]){re.escape(bare)}(?![a-z0-9])", low):
            return True
    return False


_MODE_PILL_TEXT_RE = re.compile(
    r"^(?:(?:gemini\s*)?(?:4\s*)?(?:neon|carbon|hydrogen|pro|thinking|fast))(?:\s|\n|$)",
    re.IGNORECASE,
)
_MODEL_SELECT_DIAG_LOCAL = threading.local()


def _pw_is_visible(loc: Any, timeout_ms: int = 200) -> bool:
    try:
        return loc.is_visible(timeout=timeout_ms) is True
    except Exception:
        return False


def _pw_read_text(loc: Any) -> str:
    try:
        raw = loc.inner_text()
        return raw.strip() if isinstance(raw, str) else ""
    except Exception:
        return ""


def _pw_escape(page: Any) -> None:
    with contextlib.suppress(Exception):
        page.keyboard.press("Escape")


def _select_gemini_model(page: Any, requested_model: str, thinking: str = "") -> Tuple[str, bool]:
    """Attempt model selection with overlay polling, 2x primary retry, and post-Escape verify."""
    candidates = _build_model_candidates(requested_model)
    switcher_sel = ('button[data-test-id="bard-mode-menu-button"]', "bard-mode-switcher button", '[data-test-id*="model-selector"] button', 'button[aria-label*="mode" i]', 'button[aria-label*="model" i]')
    menu_item_sel = ('gem-menu-item[role="menuitemradio"]', '[role="menuitemradio"]', '[role="menuitem"]', '[role="option"]', "button.mat-mdc-menu-item", ".cdk-overlay-pane button")

    def _find_switcher() -> Tuple[Any, str]:
        for sel in switcher_sel:
            if _pw_is_visible(loc := page.locator(sel).first, 800):
                return loc, _pw_read_text(loc)
        with contextlib.suppress(Exception):
            btns = page.locator("button")
            if isinstance(cnt := btns.count(), int) and cnt > 0:
                for bidx in range(min(cnt, 40)):
                    b = btns.nth(bidx)
                    if _pw_is_visible(b, 150) and _MODE_PILL_TEXT_RE.search(lbl := _pw_read_text(b)):
                        return b, lbl
        return None, ""

    def _is_disabled(item: Any) -> bool:
        try:
            if item.is_disabled() is True:
                return True
            return str(item.get_attribute("aria-disabled") or "").strip().lower() == "true" or "mat-mdc-menu-item-disabled" in str(item.get_attribute("class") or "")
        except Exception:
            return False

    def _poll_visible_items(max_wait_s: float = 2.0) -> List[Tuple[Any, str, bool]]:
        dl = time.monotonic() + max_wait_s
        while True:
            found, seen = [], set()
            for msel in menu_item_sel:
                locs = page.locator(msel)
                try:
                    cnt = locs.count()
                except Exception:
                    continue
                if not isinstance(cnt, int) or cnt <= 0:
                    continue
                for idx in range(cnt):
                    item = locs.nth(idx)
                    if _pw_is_visible(item, 200) and (txt := _pw_read_text(item)) and txt not in seen:
                        seen.add(txt)
                        found.append((item, txt, _is_disabled(item)))
            if found or time.monotonic() >= dl:
                return found
            time.sleep(0.15)

    def _click_candidate(items: List[Tuple[Any, str, bool]], cand: str) -> bool:
        for allow_bare in (False, True):
            for item, norm_txt, disabled in items:
                if not disabled and _model_matches_label(norm_txt, cand, allow_bare=allow_bare):
                    try:
                        item.click()
                        return True
                    except Exception:
                        continue
        return False

    switcher, current_label = _find_switcher()
    if switcher is None:
        return (requested_model or "default", False) if requested_model == "default" else ("default", True)

    primary = candidates[0] if candidates else (requested_model or "default")
    model_ok = bool(candidates and current_label and _model_matches_label(current_label, primary))
    selected_model = primary if model_ok else (current_label or "default")
    fallback_used, picker_items_seen, model_select_attempts = False, [], 0
    pill_after_model, clicked_thinking = current_label, False
    _MODEL_SELECT_DIAG_LOCAL.last_diag = {}

    if not model_ok and candidates:
        primary_selected, last_items = False, []
        for try_round in range(2):
            model_select_attempts += 1
            if try_round > 0:
                _pw_escape(page)
                time.sleep(0.15)
            try:
                switcher.click()
            except Exception:
                continue
            if last_items := _poll_visible_items(2.0):
                picker_items_seen = [txt for _, txt, _ in last_items[:12]]
            if _click_candidate(last_items, primary):
                time.sleep(0.2)
                pill_after = _pw_read_text(switcher)
                if (not pill_after) or _model_matches_label(pill_after, primary) or pill_after.lower() in ("auto", "default"):
                    selected_model, pill_after_model, primary_selected = primary, (pill_after or primary), True
                    break
        if not primary_selected and last_items:
            if not any(_model_matches_label(t, primary) for _, t, _ in last_items) or any(d and _model_matches_label(t, primary) for _, t, d in last_items):
                for cand in candidates[1:]:
                    if _click_candidate(last_items, cand):
                        selected_model, fallback_used, primary_selected = cand, cand.lower() != primary.lower(), True
                        pill_after_model = _pw_read_text(switcher) or cand
                        break
        if not primary_selected:
            fallback_used = True

    if thinking_candidates := _build_thinking_candidates(thinking):
        with contextlib.suppress(Exception):
            sub_sel = '.cdk-overlay-pane [role="menuitem"], .cdk-overlay-pane gem-menu-item'
            sub_locs = page.locator(sub_sel)
            sub_cnt = sub_locs.count()
            if not (isinstance(sub_cnt, int) and any(_pw_is_visible(sub_locs.nth(i), 150) and "thinking" in _pw_read_text(sub_locs.nth(i)).lower() for i in range(max(0, sub_cnt)))):
                with contextlib.suppress(Exception):
                    switcher.click()
                    _poll_visible_items(1.2)
                sub_locs = page.locator(sub_sel)
                sub_cnt = sub_locs.count()
            if isinstance(sub_cnt, int):
                for idx in range(sub_cnt):
                    sub = sub_locs.nth(idx)
                    if _pw_is_visible(sub, 200) and "thinking" in _pw_read_text(sub).lower():
                        sub.click()
                        dl_sub = time.monotonic() + 1.2
                        t_locs = page.locator('.submenu-container gem-menu-item[role="menuitemradio"], .cdk-overlay-pane [role="menuitemradio"]')
                        t_cnt = t_locs.count()
                        while (not isinstance(t_cnt, int) or t_cnt <= 0) and time.monotonic() < dl_sub:
                            time.sleep(0.15)
                            t_cnt = t_locs.count()
                        if isinstance(t_cnt, int) and t_cnt > 0:
                            for cand_think in thinking_candidates:
                                for tidx in range(t_cnt):
                                    titem = t_locs.nth(tidx)
                                    if not _is_disabled(titem) and (lines := _pw_read_text(titem).splitlines()) and lines[0].strip().lower() == cand_think:
                                        titem.click()
                                        clicked_thinking = True
                                        break
                                if clicked_thinking:
                                    break
                        break

    _pw_escape(page)
    post_label = _pw_read_text(switcher)
    should_verify = bool(post_label and post_label.lower() not in ("auto", "default") and selected_model != "default" and (clicked_thinking or post_label != current_label or post_label != pill_after_model))
    if should_verify and not _model_matches_label(post_label, selected_model):
        with contextlib.suppress(Exception):
            switcher.click()
            if re_items := _poll_visible_items(1.5):
                picker_items_seen = [txt for _, txt, _ in re_items[:12]]
            model_select_attempts += 1
            _click_candidate(re_items, selected_model)
            time.sleep(0.2)
            _pw_escape(page)
            post_label = _pw_read_text(switcher)
        if post_label and post_label.lower() not in ("auto", "default") and not _model_matches_label(post_label, selected_model) and (fl := post_label.splitlines()[0].strip()):
            selected_model, fallback_used = fl, fl.lower() != primary.lower()

    diag_payload: Dict[str, Any] = {}
    if picker_items_seen:
        diag_payload["picker_items_seen"] = picker_items_seen
    if model_select_attempts:
        diag_payload["model_select_attempts"] = model_select_attempts
    _MODEL_SELECT_DIAG_LOCAL.last_diag = diag_payload
    return selected_model, fallback_used


from _bridge_util import _extract_account_index


def resolve_upload_stall_fast_fail_seconds(explicit: Optional[float] = None) -> float:
    """Resolve upload stall fast-fail budget: explicit > env > guard.json > default (12.0s)."""
    return _resolve_clamped_opt(explicit, "AGY_BRIDGE_UPLOAD_STALL_FAST_FAIL_S", "upload_stall_fast_fail_s", DEFAULT_UPLOAD_STALL_FAST_FAIL_S, _parse_float_opt, lambda v: max(MIN_UPLOAD_STALL_FAST_FAIL_S, min(MAX_UPLOAD_STALL_FAST_FAIL_S, float(v))))


def _pw_probe_upload(page: Any, expected_names: Sequence[str]) -> Any:
    return page.evaluate(PROBE_UPLOAD_STATE_JS, {"previewSelectors": list(UPLOAD_PREVIEW_SELECTORS), "errorSelectors": list(UPLOAD_ERROR_SELECTORS), "expectedNames": list(expected_names)})


def _check_pw_upload_probe(st: Any) -> None:
    if isinstance(st, dict):
        if st.get("authError"):
            raise WebRelayAuthError(f"Web Gemini auth redirect during upload ({st['authError']})")
        if st.get("errorText"):
            raise WebRelayUploadError(f"Gemini attachment upload failed: {st['errorText']}")


def _upload_playwright_attachments(page: Any, specs: Sequence[Dict[str, Any]], *, upload_timeout: float = 30.0, debug_upload: bool = False, upload_stall_fast_fail_s: Optional[float] = None) -> None:
    """Upload staged attachments via Playwright CDP with input scoring & preview settle state machine."""
    if not specs:
        return
    if auth_reason := _check_auth_or_captcha(page):
        raise WebRelayAuthError(f"Web Gemini auth redirect before upload ({auth_reason})")

    def _upload_via_file_chooser(upload_path: Path, *, allow_menu_open: bool = True) -> bool:
        expect_fc = getattr(page, "expect_file_chooser", None)
        if not callable(expect_fc):
            return False

        def _try_trigger(js_trigger: str, timeout_ms: int) -> bool:
            try:
                with expect_fc(timeout=timeout_ms) as fc_info:
                    if not page.evaluate(js_trigger):
                        return False
                fc_val = getattr(fc_info, "value", None)
                if fc_val is not None and callable(getattr(fc_val, "set_files", None)):
                    fc_val.set_files([str(upload_path)])
                    return True
            except Exception:
                return False
            return False

        if _try_trigger(CLICK_UPLOAD_FILES_MENU_ITEM_JS, 3500):
            return True
        if allow_menu_open:
            if _try_trigger(OPEN_UPLOAD_MENU_JS, 1500):
                return True
            time.sleep(0.35)
            return _try_trigger(CLICK_UPLOAD_FILES_MENU_ITEM_JS, 3500)
        return False

    def _try_dropzone_and_paste(file_idx: int, upload_path: Path, display_name: str, expected_so_far: List[str], baseline_cnt: int) -> Tuple[bool, Dict[str, Any]]:
        if not _dropzone_upload_enabled():
            return False, {"skipped": "disabled"}
        try:
            file_size = upload_path.stat().st_size
        except OSError as exc:
            return False, {"skipped": f"stat_error:{exc}"}
        if file_size > DROPZONE_MAX_BYTES:
            return False, {"skipped": "oversize", "size": file_size}
        b64_full = base64.b64encode(upload_path.read_bytes()).decode("ascii")
        mime_type = mimetypes.guess_type(display_name)[0] or "text/plain"
        upload_key, dz_src = f"pw_{file_idx}_{display_name}", gemini_dom_js.DROPZONE_UPLOAD_JS.strip()
        pre_st = _pw_probe_upload(page, expected_so_far)
        eff_baseline = max(baseline_cnt, int(pre_st.get("count") or 0) if isinstance(pre_st, dict) else 0)

        def _poll_dz_settle(budget_s: float) -> Tuple[bool, Dict[str, Any]]:
            dl, last_probe = time.monotonic() + budget_s, {}
            while time.monotonic() <= dl:
                st = _pw_probe_upload(page, expected_so_far)
                if isinstance(st, dict):
                    last_probe = st
                    _check_pw_upload_probe(st)
                    if int(st.get("count") or 0) > eff_baseline and int(st.get("visSpins") or 0) == 0:
                        return True, st
                time.sleep(0.15)
            return False, last_probe

        try:
            for off in range(0, max(1, len(b64_full)), DROPZONE_CHUNK_B64_CHARS):
                page.evaluate("(a) => (" + dz_src + ")().appendChunk(a.key, a.chunk, a.reset)", {"key": upload_key, "chunk": b64_full[off : off + DROPZONE_CHUNK_B64_CHARS], "reset": off == 0})
            res_map: Dict[str, Any] = {}
            for key_name, method, budget_s in (("drop", "dispatchDrop", 2.0), ("paste", "dispatchPaste", 1.5)):
                r = page.evaluate(f"(a) => ({dz_src})().{method}(a.key, a.name, a.mime)", {"key": upload_key, "name": display_name, "mime": mime_type})
                res_map[key_name] = r
                if isinstance(r, dict) and r.get("ok"):
                    ok_s, st_s = _poll_dz_settle(budget_s)
                    if ok_s:
                        return True, st_s
            return False, res_map
        finally:
            with contextlib.suppress(Exception):
                page.evaluate("(a) => (" + dz_src + ")().clearCache(a.key)", {"key": upload_key})

    def _ensure_upload_input(file_idx: int, cur_spec: Dict[str, Any], expected_so_far: List[str], baseline_cnt: int) -> Tuple[Dict[str, Any], bool, bool, Optional[Dict[str, Any]]]:
        step_menu, up_path = False, Path(cur_spec["upload_path"])
        inp = page.evaluate(SCORE_AND_MARK_FILE_INPUT_JS)
        if not isinstance(inp, dict) or not inp.get("found"):
            clicked = bool(page.evaluate(OPEN_UPLOAD_MENU_JS))
            if clicked:
                step_menu = True
                time.sleep(0.35)
                inp = page.evaluate(SCORE_AND_MARK_FILE_INPUT_JS)
            if not isinstance(inp, dict) or not inp.get("found"):
                if _upload_via_file_chooser(up_path, allow_menu_open=False):
                    return (inp if isinstance(inp, dict) else {"found": False, "count": 0}), True, True, None
                dl_inp = time.monotonic() + 3.0
                while time.monotonic() < dl_inp:
                    if page.evaluate(CLICK_UPLOAD_FILES_MENU_ITEM_JS):
                        step_menu = True
                    time.sleep(0.35)
                    inp = page.evaluate(SCORE_AND_MARK_FILE_INPUT_JS)
                    if isinstance(inp, dict) and inp.get("found"):
                        break
                if (not isinstance(inp, dict) or not inp.get("found")) and clicked and _upload_via_file_chooser(up_path, allow_menu_open=True):
                    return (inp if isinstance(inp, dict) else {"found": False, "count": 0}), True, True, None
        if not isinstance(inp, dict) or not inp.get("found"):
            dz_ok, dz_info = _try_dropzone_and_paste(file_idx, up_path, str(cur_spec["display_name"]), expected_so_far, baseline_cnt)
            if dz_ok:
                return (inp if isinstance(inp, dict) else {"found": False, "count": 0}), step_menu, False, dz_info
            cnt = inp.get("count", 0) if isinstance(inp, dict) else 0
            raise WebRelayUploadError(f"Could not locate compatible non-image file upload input (candidates={cnt}, menu_clicked={menu_clicked or step_menu}, dropzone={dz_info}). The task was not submitted.")
        return inp, step_menu, False, None

    menu_clicked, all_expected, settled_count = False, [str(s["display_name"]) for s in specs], 0
    eff_upload_timeout, stall_fast_fail_s = max(5.0, float(upload_timeout)), resolve_upload_stall_fast_fail_seconds(upload_stall_fast_fail_s)
    for file_idx, spec in enumerate(specs):
        expected_so_far = all_expected[: file_idx + 1]
        probe_inp, step_menu, via_chooser, dz_state = _ensure_upload_input(file_idx, spec, expected_so_far, settled_count)
        menu_clicked = menu_clicked or step_menu
        if dz_state is not None:
            settled_count = int(dz_state.get("count") or max(settled_count + 1, file_idx + 1))
            continue
        if not via_chooser:
            try:
                page.locator('input[type="file"][data-agy-idx="0"]').first.set_input_files([str(spec["upload_path"])])
            except Exception as exc_sf:
                if not _upload_via_file_chooser(Path(spec["upload_path"]), allow_menu_open=True):
                    raise WebRelayUploadError(f"Failed setting upload files and native file chooser fallback did not trigger: {exc_sf}") from exc_sf
        _pw_escape(page)
        target_count, now_start = max(settled_count + 1, file_idx + 1), time.monotonic()
        deadline, last_progress_at = now_start + eff_upload_timeout, now_start
        prev_cnt, prev_matched, stable_polls, last_st, file_settled, stalled_fast_fail = settled_count, 0, 0, {}, False, False
        while time.monotonic() < deadline:
            if isinstance(st := _pw_probe_upload(page, expected_so_far), dict):
                last_st = st
                _check_pw_upload_probe(st)
                cnt, matched, spins = int(st.get("count") or 0), int(st.get("matchedCount") or 0), int(st.get("visSpins") or 0)
                if cnt > prev_cnt or matched > prev_matched:
                    prev_cnt, prev_matched, last_progress_at = max(prev_cnt, cnt), max(prev_matched, matched), time.monotonic()
                enough = matched >= len(expected_so_far) or cnt >= target_count
                if enough and cnt > 0 and spins == 0:
                    stable_polls += 1
                    if stable_polls >= 2:
                        settled_count, file_settled = cnt, True
                        break
                else:
                    stable_polls = 0
                if not enough and stall_fast_fail_s < eff_upload_timeout and (time.monotonic() - last_progress_at) >= stall_fast_fail_s:
                    stalled_fast_fail = True
                    break
            time.sleep(0.4)
        if not file_settled:
            diag_parts = [f"path={last_st.get('urlPath', '/')}", f"accept={probe_inp.get('selectedAccept', '')!r}", f"multiple={bool(probe_inp.get('selectedMultiple'))}", f"file_index={file_idx + 1}/{len(specs)}", f"candidates={probe_inp.get('count', 0)}", f"menu_clicked={menu_clicked}", f"preview_count={last_st.get('count', 0)}", f"spinner_count={last_st.get('visSpins', 0)}"]
            if debug_upload and last_st.get("errorText"):
                diag_parts.append(f"alert={last_st['errorText']!r}")
            raise WebRelayUploadError(f"{'upload_stall: ' if stalled_fast_fail else ''}Timed out waiting for uploader-file-preview chip to settle ({', '.join(diag_parts)}). The task was not submitted.")


def _chunk_text_utf8(text: str, max_bytes: int = DEFAULT_PASTE_CHUNK_BYTES) -> List[str]:
    """Split text into chunks strictly <= max_bytes in UTF-8 without breaking codepoints."""
    budget = max(256, int(max_bytes))
    if not text or len(text.encode("utf-8")) <= budget:
        return [text] if text else [""]
    chunks: List[str] = []
    buf: List[str] = []
    cur_bytes = 0
    for ch in text:
        cb = len(ch.encode("utf-8"))
        if buf and cur_bytes + cb > budget:
            chunks.append("".join(buf))
            buf, cur_bytes = [ch], cb
        else:
            buf.append(ch)
            cur_bytes += cb
    if buf:
        chunks.append("".join(buf))
    return chunks


def _extract_editor_text(page: Any, editor_selectors: Sequence[str]) -> str:
    res = page.evaluate(READ_EDITOR_TEXT_JS, {"selectors": list(editor_selectors)})
    if isinstance(res, dict):
        return "" if not res.get("found", True) else str(res.get("text") or "")
    return res if isinstance(res, str) else ""


def inject_prompt_paste(
    page: Any,
    prompt_text: str,
    *,
    editor_selectors: Sequence[str] = DEFAULT_EDITOR_SELECTORS,
    canary_nonce: Optional[str] = None,
    chunk_bytes: int = DEFAULT_PASTE_CHUNK_BYTES,
) -> Dict[str, Any]:
    """Inject prompt via isolated page-context synthetic paste with 16KB insertText fallback and EOF canary."""
    canary = network_profile.make_eof_canary(canary_nonce)
    raw_prompt = str(prompt_text or "")
    payload = raw_prompt if raw_prompt.rstrip().endswith(canary) else (f"{raw_prompt}\n\n{canary}" if raw_prompt else canary)
    selectors_list = list(editor_selectors)
    paste_res: Any = None
    with contextlib.suppress(Exception):
        paste_res = page.evaluate(SYNTHETIC_PASTE_JS, {"selectors": selectors_list, "text": payload})
    if isinstance(paste_res, dict) and paste_res.get("ok") is True:
        ed_txt = paste_res.get("text") if isinstance(paste_res.get("text"), str) else _extract_editor_text(page, selectors_list)
        if network_profile.verify_eof_canary(ed_txt, canary):
            return {"ok": True, "method": str(paste_res.get("method") or "synthetic_paste"), "canary": canary, "canary_verified": True, "chunks": 1, "utf16_chars": network_profile.utf16_len(payload), "utf8_bytes": len(payload.encode("utf-8"))}

    with contextlib.suppress(Exception):
        page.evaluate(CLEAR_EDITOR_JS, {"selectors": selectors_list})
    keyboard = getattr(page, "keyboard", None)
    if keyboard is None:
        raise WebRelayError(f"Prompt injection failed synthetic paste and page exposes no keyboard for chunked Input.insertText ({canary}).")
    insert_fn = getattr(keyboard, "insert_text", None) or getattr(keyboard, "insertText", None)
    if not callable(insert_fn):
        raise WebRelayError(f"Prompt injection failed synthetic paste and keyboard exposes no insert_text ({canary}).")
    chunks = _chunk_text_utf8(payload, max_bytes=chunk_bytes)
    for chunk in chunks:
        insert_fn(chunk)
    if not network_profile.verify_eof_canary(_extract_editor_text(page, selectors_list), canary):
        raise WebRelayError(f"Prompt injection truncated or missing EOF canary ({canary}); refusing to click Send.")
    return {"ok": True, "method": "chunked_insert_text", "canary": canary, "canary_verified": True, "chunks": len(chunks), "utf16_chars": network_profile.utf16_len(payload), "utf8_bytes": len(payload.encode("utf-8"))}


def _insert_prompt_fast(page: Any, editor: Any, editor_selectors: Sequence[str], prompt_text: str) -> None:
    """Insert prompt via isolated synthetic paste + 16KB chunked fallback + EOF canary verification."""
    editor.click()
    inject_prompt_paste(page, prompt_text, editor_selectors=editor_selectors)


def _is_stop_button_visible(page: Any) -> bool:
    with contextlib.suppress(Exception):
        if isinstance(dom_res := page.evaluate(gemini_dom_js.CHECK_STOP_ACTIVE_JS), bool):
            return dom_res
    return any(_pw_is_visible(page.locator(sel).first, 150) for sel in gemini_dom_js.SCOPED_STOP_SELECTORS)


def _count_response_elements(page: Any, response_selectors: Sequence[str]) -> int:
    counts: List[int] = []
    for sel in response_selectors:
        with contextlib.suppress(Exception):
            cnt = page.locator(sel).count()
            if isinstance(cnt, int) and cnt > 0:
                counts.append(cnt)
    return max(counts) if counts else 0


def _extract_latest_response_markdown(page: Any, response_selectors: Sequence[str], min_index: int = 0) -> str:
    with contextlib.suppress(Exception):
        md = page.evaluate(EXTRACT_RESPONSE_MARKDOWN_JS, {"selectors": list(response_selectors), "minIndex": int(min_index)})
        if isinstance(md, str) and (norm := normalize_stream_text(md)) and not is_bare_extraction_sentinel(norm, _already_normalized=True):
            return norm
    for sel in response_selectors:
        with contextlib.suppress(Exception):
            locs = page.locator(sel)
            cnt = locs.count()
            if isinstance(cnt, int) and cnt > min_index:
                txt = locs.nth(cnt - 1).inner_text()
                if isinstance(txt, str) and (norm := normalize_stream_text(txt)) and not is_bare_extraction_sentinel(norm, _already_normalized=True):
                    return norm
    return ""


def _pw_collect_tab_urls(browser: Any) -> List[str]:
    urls: List[str] = []
    with contextlib.suppress(Exception):
        for ctx in getattr(browser, "contexts", []) or []:
            for pg in getattr(ctx, "pages", []) or []:
                u = getattr(pg, "url", None)
                if isinstance(u, str) and u:
                    urls.append(u)
    return urls


def _raise_cdp_timeout(task_id: str, timeout: int, page: Any, base_msg: str, partial_md: str = "") -> None:
    chat_url = ""
    with contextlib.suppress(Exception):
        chat_url = redact_ws_url(str(getattr(page, "url", "") or "").strip()) or ""
    err_msg = _format_timeout_recovery_hint(base_msg=base_msg, task_id=task_id, timeout_s=int(timeout), chat_url=chat_url, partial_chars=len(partial_md))
    raise WebRelayTimeoutError(err_msg, partial_md=partial_md, partial_chars=len(partial_md), chat_url=chat_url, timeout_s=int(timeout), task_id=task_id)


def relay_via_web_gemini(
    task_id: str,
    prompt_text: str,
    *,
    cdp_url: str = DEFAULT_CDP_URL,
    model: str = "4 Neon",
    thinking: str = "High",
    timeout: int = 180,
    gem_url: Optional[str] = None,
    skip_cdp_probe: bool = False,
    attachments: Sequence[Path] = (),
    wait_allow_seconds: float = DEFAULT_ALLOW_WAIT_SECONDS,
    upload_timeout: float = 30.0,
    debug_upload: bool = False,
    reuse_existing: bool = True,
    active_port_file: Optional[Path] = None,
    upload_stall_fast_fail_s: Optional[float] = None,
) -> Dict[str, Any]:
    """Send prompt_text (+ optional attachments) to Gemini Web via Playwright CDP."""
    del reuse_existing
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise WebRelayError("Playwright is not installed; install playwright or use --mode bundle") from exc

    connect_target = cdp_url
    browser_reused = str(connect_target).strip().lower().startswith(("ws://", "wss://"))
    if not skip_cdp_probe:
        disc = discover_cdp_endpoint(cdp_url=cdp_url, active_port_file=active_port_file, timeout=DEFAULT_STATUS_PROBE_TIMEOUT_SECONDS)
        if disc.get("state") == "permission_blocked":
            raise WebRelayAuthError(f"Chrome remote-debugging Allow popup is pending ({disc.get('detail')}). Run `agy-bridge browser connect --wait-allow {int(max(1.0, wait_allow_seconds))}` and click Allow.")
        if not disc.get("reachable"):
            raise WebRelayError(f"CDP endpoint {cdp_url} is not reachable ({disc.get('detail')}). Run `agy-bridge browser start` or `agy-bridge browser connect` first.")
        connect_target = disc.get("browser_ws_url") or cdp_url
        browser_reused = disc.get("source") in ("DevToolsActivePort", "explicit_ws")

    started_at = time.monotonic()
    editor_selectors = ('rich-textarea div[contenteditable="true"]', 'div[contenteditable="true"][role="textbox"]', 'div[contenteditable="true"]', "textarea")
    response_selectors = ("model-response .markdown", "message-content .markdown", "model-response", '[data-message-author-role="model"]')
    raw_attachments = [Path(p) for p in attachments if p is not None]
    with _stage_relay_attachments("agy_cdp_upload_", None, raw_attachments, skip_missing=False) as (specs, attach_chars):
        with _loopback_no_proxy_env(), sync_playwright() as pw:
            connect_timeout_ms = resolve_cdp_connect_timeout_ms(wait_allow_seconds, allow_pending=False)
            try:
                browser = pw.chromium.connect_over_cdp(connect_target, timeout=connect_timeout_ms)
            except TypeError:
                browser = pw.chromium.connect_over_cdp(connect_target)
            try:
                explicit_route = None if (gem_url is not None and gem_url.strip().rstrip("/") == DEFAULT_GEMINI_URL) else gem_url
                route = infer_gemini_route(_pw_collect_tab_urls(browser), explicit_url=explicit_route)
                target_url = route["clean_url"]
                page = (browser.contexts[0] if browser.contexts else browser.new_context()).new_page()
                try:
                    page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
                    if auth_reason := _check_auth_or_captcha(page):
                        raise WebRelayAuthError(f"Web Gemini requires manual login or verification ({auth_reason}). Log into https://gemini.google.com/app in Chrome once.")
                    editor = None
                    for sel in editor_selectors:
                        loc = page.locator(sel).first
                        with contextlib.suppress(Exception):
                            loc.wait_for(state="visible", timeout=5000)
                            editor = loc
                            break
                    if editor is None:
                        if post_auth := _check_auth_or_captcha(page):
                            raise WebRelayAuthError(f"Web Gemini login/CAPTCHA gate detected ({post_auth}).")
                        raise WebRelayError(f"Could not locate Gemini prompt input on {target_url} for task {task_id}")

                    _MODEL_SELECT_DIAG_LOCAL.last_diag = {}
                    selected_model, fallback_used = _select_gemini_model(page, model, thinking=thinking)
                    cdp_model_diag = dict(getattr(_MODEL_SELECT_DIAG_LOCAL, "last_diag", None) or {})
                    if specs:
                        up_kwargs: Dict[str, Any] = {"upload_timeout": upload_timeout, "debug_upload": debug_upload}
                        if upload_stall_fast_fail_s is not None:
                            up_kwargs["upload_stall_fast_fail_s"] = upload_stall_fast_fail_s
                        _upload_playwright_attachments(page, specs, **up_kwargs)
                    _insert_prompt_fast(page, editor, editor_selectors, prompt_text)
                    initial_count = _count_response_elements(page, response_selectors)

                    sent, dom_click_res = False, None
                    with contextlib.suppress(Exception):
                        dom_click_res = page.evaluate(gemini_dom_js.CLICK_SEND_BUTTON_JS)
                    if dom_click_res is True:
                        sent = True
                    elif not isinstance(dom_click_res, bool):
                        for strict in (True, False):
                            for sel in gemini_dom_js.SCOPED_SEND_SELECTORS:
                                btn = page.locator(sel).first
                                with contextlib.suppress(Exception):
                                    vis, en = btn.is_visible(timeout=800 if strict else 500), btn.is_enabled(timeout=800 if strict else 500)
                                    if (vis is True and en is True) if strict else (bool(vis) and bool(en)):
                                        btn.click(); sent = True; break
                            if sent:
                                break
                    if not sent:
                        can_enter: Any = None
                        with contextlib.suppress(Exception):
                            can_enter = page.evaluate(gemini_dom_js.CAN_DISPATCH_ENTER_JS)
                        if can_enter is True or (not isinstance(can_enter, bool) and not _is_stop_button_visible(page)):
                            page.keyboard.press("Enter")

                    base_deadline = time.monotonic() + max(15, int(timeout))
                    grace_eligible = int(timeout) >= MIN_STREAM_GRACE_TIMEOUT_SECONDS or _force_stream_grace_enabled()
                    grace_cap_s = resolve_stream_grace_seconds(int(timeout)) if grace_eligible else 0
                    hard_deadline, stream_idle_s = base_deadline + grace_cap_s, DEFAULT_STREAM_IDLE_SECONDS
                    tracker = StreamSettleTracker(baseline_count=initial_count, min_stable_hits=3, min_stable_span_s=2.0)
                    last_md, virtual_sleep_offset, timed_out = "", 0.0, True
                    while True:
                        now = time.monotonic(); eff_now = now + virtual_sleep_offset
                        if now >= base_deadline:
                            if not grace_eligible or grace_cap_s <= 0 or now >= hard_deadline: break
                            if tracker.max_len <= 0 or tracker.last_growth_at is None or (eff_now - tracker.last_growth_at) > stream_idle_s: break
                            if not tracker.grace_entered or (tracker.grace_stop_gone_at is not None and (eff_now - tracker.grace_stop_gone_at) > 15.0): break
                        stop_active = _is_stop_button_visible(page)
                        current_md = _extract_latest_response_markdown(page, response_selectors, min_index=initial_count)
                        obs_count = _count_response_elements(page, response_selectors)
                        if current_md and obs_count <= initial_count:
                            obs_count = initial_count + 1
                        snap = tracker.update(text=current_md, response_count=obs_count, stop_visible=stop_active, now=eff_now)
                        if snap.normalized_text: last_md = snap.normalized_text
                        elif not current_md: last_md = ""
                        if snap.settled: timed_out = False; break
                        t_before = time.monotonic()
                        time.sleep(1.0)
                        if (time.monotonic() - t_before) < 0.1:
                            virtual_sleep_offset += 1.0

                    if timed_out:
                        stop_still_active = _is_stop_button_visible(page)
                        partial_md = (_extract_latest_response_markdown(page, response_selectors, min_index=initial_count) or last_md or "").strip()
                        base_msg = f"Timed out mid-stream while Gemini was still generating ({task_id})" if stop_still_active else (f"Timed out before Gemini response settled ({task_id})" if partial_md else f"Timed out after {timeout}s waiting for Gemini web response over CDP ({task_id})")
                        _raise_cdp_timeout(task_id, timeout, page, base_msg, partial_md)

                    if not last_md:
                        if not (last_md := (_extract_latest_response_markdown(page, response_selectors, min_index=initial_count) or "").strip()):
                            _raise_cdp_timeout(task_id, timeout, page, f"Timed out after {timeout}s waiting for Gemini web response over CDP ({task_id})")

                    return _finalize_relay_meta({
                        "result_md": last_md, "selected_model": selected_model, "fallback_used": fallback_used,
                        "latency_s": round(max(0.0, time.monotonic() - started_at), 3),
                        "raw_chars": len(prompt_text) + attach_chars, "result_chars": len(last_md),
                        "gemini_account_prefix": route["account_prefix"], "gemini_url": target_url, "browser_reused": browser_reused,
                    }, cdp_model_diag, target_url)
                finally:
                    with contextlib.suppress(Exception):
                        page.close()
            finally:
                with contextlib.suppress(Exception):
                    browser.close()


_ORIG_BROWSER_HARNESS_PATH = BROWSER_HARNESS_PATH


def _resolve_tool_bin(env_var: str, configured_path: Path, orig_path: Path, cmd_name: str) -> Optional[Path]:
    env_bin = os.environ.get(env_var, "").strip()
    if env_bin:
        cand = Path(env_bin).expanduser()
        return cand if cand.is_file() and os.access(cand, os.X_OK) else None
    if configured_path != orig_path:
        cand = configured_path.expanduser()
        return cand if cand.is_file() and os.access(cand, os.X_OK) else None
    if which_bin := shutil.which(cmd_name):
        cand = Path(which_bin)
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand
    cand = configured_path.expanduser()
    return cand if cand.is_file() and os.access(cand, os.X_OK) else None


def _resolve_browser_harness_bin() -> Optional[Path]:
    return _resolve_tool_bin("AGY_BRIDGE_BROWSER_HARNESS", BROWSER_HARNESS_PATH, _ORIG_BROWSER_HARNESS_PATH, "browser-harness")


def _harness_status_payload(*, installed: bool, daemon_alive: bool = False, tab_attached: bool = False, ready_for_relay: bool = False, chrome_running: bool = False, permission_blocked: bool = False, usable: bool = False, needs_connect: bool = False, detail: str = "") -> Dict[str, Any]:
    return {
        "installed": installed, "daemon_alive": daemon_alive, "tab_attached": tab_attached,
        "ready_for_relay": ready_for_relay, "browser_ready": ready_for_relay, "chrome_running": chrome_running,
        "permission_blocked": permission_blocked, "usable": usable, "needs_connect": needs_connect, "detail": detail,
    }


def get_browser_harness_status(require_existing_daemon: bool = False) -> Dict[str, Any]:
    """Return 3-state status for browser-harness (installed/daemon/browser_ready/chrome_running)."""
    harness_bin = _resolve_browser_harness_bin()
    if harness_bin is None:
        return _harness_status_payload(installed=False, detail="browser-harness binary not found")
    cmd = [str(harness_bin), "doctor", "--json"] + (["--require-existing-daemon"] if require_existing_daemon else [])
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=4.0, check=False)
    except Exception as exc:
        return _harness_status_payload(installed=True, detail=str(exc)[:300])

    data: Optional[Dict[str, Any]] = None
    if raw_out := (proc.stdout or "").strip():
        with contextlib.suppress(Exception):
            if isinstance(parsed := json.loads(raw_out), dict):
                data = parsed
    if data is None:
        detail = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()[:300]
        return _harness_status_payload(installed=True, detail=detail or "browser-harness doctor produced no JSON")

    daemon_info = data.get("daemon") if isinstance(data.get("daemon"), dict) else {}
    daemon_alive, tab_attached, chrome_running = bool(daemon_info.get("alive")), bool(daemon_info.get("browser_ready")), bool(data.get("chrome_running"))
    detail = str(data.get("detail") or (proc.stderr or "").strip() or "")[:300]
    permission_blocked = bool(data.get("permission_blocked") or ("403" in detail) or ("allow" in detail.lower() and "permission" in detail.lower()))
    ready_for_relay = bool(tab_attached or (daemon_alive and chrome_running and not permission_blocked and "awaiting" not in detail.lower()))
    usable = bool(daemon_alive or chrome_running)
    if not detail:
        detail = f"daemon_alive={daemon_alive}, tab_attached={tab_attached}, ready_for_relay={ready_for_relay}, chrome_running={chrome_running}"
    return _harness_status_payload(installed=True, daemon_alive=daemon_alive, tab_attached=tab_attached, ready_for_relay=ready_for_relay, chrome_running=chrome_running, permission_blocked=permission_blocked, usable=usable, needs_connect=bool(usable and not ready_for_relay), detail=detail)


def is_browser_harness_available() -> bool:
    """Return True if browser-harness is usable (daemon_alive or chrome_running), even before first Allow."""
    return bool(get_browser_harness_status(require_existing_daemon=False).get("usable"))


def _sanitize_tab_url_for_output(raw_url: str) -> str:
    try:
        parsed = urllib.parse.urlsplit((raw_url or "").strip())
    except ValueError:
        return ""
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}" if (parsed.scheme and parsed.netloc) else ""


def browser_connect(wait_allow_seconds: float = DEFAULT_ALLOW_WAIT_SECONDS, cdp_url: Optional[str] = None, active_port_file: Optional[Path] = None) -> Dict[str, Any]:
    """Establish persistent connection to existing Chrome, waiting cleanly for user Allow click."""
    wait_s, probe_url = max(1.0, float(wait_allow_seconds)), cdp_url or DEFAULT_CDP_URL
    disc = discover_cdp_endpoint(cdp_url=probe_url, active_port_file=active_port_file, timeout=DEFAULT_STATUS_PROBE_TIMEOUT_SECONDS)
    print(f"Chrome may show an 'Allow remote debugging?' popup.\nKeep running and click Allow in Chrome; daemon will retain persistent connection.\nWaiting up to {int(wait_s)}s...", file=sys.stderr, flush=True)

    harness_bin = _resolve_browser_harness_bin()
    if harness_bin is not None:
        connect_script = "import json\nt = list_tabs(include_chrome=False)\nprint(\"AGY_CONNECT_TABS:\" + json.dumps([x.get(\"url\", \"\") for x in t], ensure_ascii=False), flush=True)\n"
        try:
            proc = subprocess.run([str(harness_bin)], input=connect_script, capture_output=True, text=True, timeout=wait_s + 15.0, check=False, env=detect_display_env())
        except subprocess.TimeoutExpired as exc:
            raise WebRelayAuthError(f"Timed out after {int(wait_s)}s waiting for Chrome Allow authorization via browser-harness. Re-run `agy-bridge browser connect --wait-allow {int(wait_s)}` and click Allow in Chrome.") from exc
        except OSError as exc:
            raise WebRelayError(f"Failed to run browser-harness connect: {exc}") from exc
        tab_urls: Optional[List[str]] = None
        for line in reversed((proc.stdout or "").splitlines()):
            s = line.strip()
            if (idx := s.find("AGY_CONNECT_TABS:")) >= 0:
                with contextlib.suppress(json.JSONDecodeError):
                    if isinstance(parsed := json.loads(s[idx + len("AGY_CONNECT_TABS:") :].strip()), list):
                        tab_urls = [str(u) for u in parsed]
                        break
        if tab_urls is None or proc.returncode != 0:
            err_msg = redact_ws_url((proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()) or ""
            if any(tok in err_msg.lower() for tok in ("403", "allow", "permission", "timeout", "timed out", "unauthorized")):
                raise WebRelayAuthError(f"Chrome authorization pending or denied ({err_msg[-300:]}). Re-run `agy-bridge browser connect --wait-allow {int(wait_s)}` and click Allow.")
            raise WebRelayError(f"browser-harness connect failed: {err_msg[-300:]}")
        gemini_tabs = [_sanitize_tab_url_for_output(u) for u in tab_urls if infer_gemini_route([u])["source"] == "existing_tab"]
        st = get_browser_harness_status(require_existing_daemon=False)
        return {"status": "OK", "command": "browser_connect", "channel": "browser-harness", "browser_ready": bool(st.get("browser_ready", True) or tab_urls is not None), "endpoint": disc.get("redacted_ws_url") or redact_ws_url(probe_url), "gemini_tabs": gemini_tabs, "tab_count": len(tab_urls), "recommended_action": "Ready for automated relay: agy-bridge relay --task-id <taskId> --mode auto"}

    ws_target = disc.get("browser_ws_url") or (probe_url if (disc.get("reachable") or disc.get("state") == "permission_blocked") else None)
    if not ws_target:
        raise WebRelayError(f"No existing Chrome CDP endpoint found ({disc.get('detail')}). Start Chrome or run `agy-bridge browser start`.")
    if not _playwright_available():
        raise WebRelayError("Neither browser-harness nor Playwright is installed; cannot connect to Chrome.")
    from playwright.sync_api import sync_playwright
    try:
        with _loopback_no_proxy_env(), sync_playwright() as pw:
            browser = pw.chromium.connect_over_cdp(ws_target, timeout=wait_s * 1000.0)
            try:
                tab_urls_pw = _pw_collect_tab_urls(browser)
            finally:
                with contextlib.suppress(Exception):
                    browser.close()
    except Exception as exc:
        err_clean = redact_ws_url(str(exc)) or str(exc)
        raise WebRelayAuthError(f"Failed or timed out waiting {int(wait_s)}s for Chrome CDP authorization ({err_clean}). Re-run `agy-bridge browser connect --wait-allow {int(wait_s)}` and click Allow in Chrome.") from exc
    gemini_tabs_pw = [_sanitize_tab_url_for_output(u) for u in tab_urls_pw if infer_gemini_route([u])["source"] == "existing_tab"]
    return {"status": "OK", "command": "browser_connect", "channel": "cdp", "browser_ready": True, "endpoint": disc.get("redacted_ws_url") or redact_ws_url(ws_target), "gemini_tabs": gemini_tabs_pw, "tab_count": len(tab_urls_pw), "recommended_action": "Ready for automated relay: agy-bridge relay --task-id <taskId> --mode cdp --reuse-existing"}


def _build_harness_model_candidates(requested_model: str) -> List[str]:
    ordered, seen = [], set()
    for item in (requested_model, "4 Carbon", "4 Hydrogen"):
        if (norm := (item or "").strip()) and norm.lower() not in seen:
            seen.add(norm.lower())
            ordered.append(norm)
    return ordered


def _shared_js_const_pairs(*, js_mode: bool) -> List[Tuple[str, str]]:
    """Return shared JS source snippets and selector lists formatted for Python harness or Node runner."""
    sfx = "_SRC" if js_mode else "_FN"
    dz_key = "DROPZONE_JS_SRC" if js_mode else "DROPZONE_UPLOAD_JS_FN"
    pairs = [
        ("ENABLE_DROPZONE_UPLOAD", ("true" if js_mode else "True") if _dropzone_upload_enabled() else ("false" if js_mode else "False")),
        ("DROPZONE_MAX_BYTES", str(DROPZONE_MAX_BYTES)),
        ("DROPZONE_CHUNK_B64_CHARS", str(DROPZONE_CHUNK_B64_CHARS)),
        ("EXTRACT_JS" + sfx, json.dumps(EXTRACT_RESPONSE_MARKDOWN_JS.strip())),
        ("STREAM_SETTLE_JS" + sfx, json.dumps(STREAM_SETTLE_TRACKER_JS.strip())),
        ("COMPOSER_DOM_JS" + sfx, json.dumps(gemini_dom_js.COMPOSER_CONTROLS_JS.strip())),
        (dz_key, json.dumps(gemini_dom_js.DROPZONE_UPLOAD_JS.strip())),
        ("TAG_BASELINE_TURNS_JS" + sfx, json.dumps(gemini_dom_js.TAG_BASELINE_TURNS_JS.strip())),
        ("FIND_ACTIVE_TURN_JS" + sfx, json.dumps(gemini_dom_js.FIND_ACTIVE_TURN_JS.strip())),
        ("INSERT_JS" + sfx, json.dumps(INSERT_TEXT_JS.strip())),
        ("OPEN_MENU_JS" + sfx, json.dumps(OPEN_UPLOAD_MENU_JS.strip())),
        ("CLICK_ITEM_JS" + sfx, json.dumps(CLICK_UPLOAD_FILES_MENU_ITEM_JS.strip())),
        ("SCORE_INPUT_JS" + sfx, json.dumps(SCORE_AND_MARK_FILE_INPUT_JS.strip())),
        ("PROBE_UPLOAD_JS" + sfx, json.dumps(PROBE_UPLOAD_STATE_JS.strip())),
        ("UPLOAD_PREVIEW_SELECTORS", json.dumps(list(UPLOAD_PREVIEW_SELECTORS))),
        ("UPLOAD_ERROR_SELECTORS", json.dumps(list(UPLOAD_ERROR_SELECTORS))),
        ("RESPONSE_SELECTORS", json.dumps(["model-response .markdown", "message-content .markdown", "model-response", '[data-message-author-role="model"]'])),
        ("EDITOR_SELECTORS", json.dumps(list(DEFAULT_EDITOR_SELECTORS))),
    ]
    if not js_mode:
        pairs.extend([
            ("STOP_DOM_JS_FN", json.dumps(gemini_dom_js.STOP_CONTROLS_JS.strip())),
            ("CLEAR_EDITOR_JS_FN", json.dumps(CLEAR_EDITOR_JS.strip())),
            ("READ_EDITOR_JS_FN", json.dumps(READ_EDITOR_TEXT_JS.strip())),
        ])
    return pairs


def _build_browser_harness_relay_script(
    *,
    task_id: str,
    task_text: str,
    snapshot_path_str: str = "",
    attachments: Sequence[str] = (),
    gemini_url: Optional[str] = DEFAULT_GEMINI_URL,
    candidates: Optional[List[str]] = None,
    thinking: str = "High",
    timeout: int = 240,
    upload_timeout: float = 30.0,
    debug_upload: bool = False,
    tool_mode: str = "",
    assets_out_dir: Optional[Union[str, Path]] = None,
    slot_id: int = 0,
    upload_stall_fast_fail_s: Optional[float] = None,
) -> str:
    combined_attachments: List[str] = []
    for item in (snapshot_path_str, *list(attachments)):
        if (s := (item or "").strip()) and s not in combined_attachments:
            combined_attachments.append(s)
    cand_list = list(candidates) if candidates else _build_harness_model_candidates("4 Neon")
    target_gemini = (gemini_url or "").strip() or DEFAULT_GEMINI_URL
    assets_dir_str = str(Path(assets_out_dir).expanduser().resolve()) if assets_out_dir is not None and str(assets_out_dir).strip() else ""
    legacy_single_tab = os.environ.get("AGY_BRIDGE_LEGACY_SINGLE_TAB") == "1"
    stream_settle_py_src = "\n".join([
        "_THINKING_TOGGLE_LINE_RE = re.compile(" + json.dumps(_THINKING_TOGGLE_LINE_RE.pattern) + ", re.IGNORECASE)",
        "_BARE_SENTINEL_RE = re.compile(" + json.dumps(_BARE_SENTINEL_RE.pattern) + ", re.IGNORECASE)",
        "_MULTI_NL_RE = re.compile(" + json.dumps(_MULTI_NL_RE.pattern) + ")",
        "_FENCE_RE = re.compile(" + json.dumps(_FENCE_RE.pattern) + ")",
        *(inspect.getsource(obj) for obj in (normalize_stream_text, is_bare_extraction_sentinel, _has_odd_fence, StreamSettleSnapshot, StreamSettleTracker)),
    ])
    scalars = [
        ("LEGACY_SINGLE_TAB", repr(legacy_single_tab)), ("GEMINI_URL", json.dumps(target_gemini)),
        ("TASK_ID", json.dumps(task_id)), ("TASK_TEXT", json.dumps(task_text)),
        ("ATTACHMENTS", json.dumps(combined_attachments)), ("ASSETS_OUT_DIR", json.dumps(assets_dir_str)),
        ("CANDIDATES", json.dumps(cand_list)), ("THINKING", json.dumps(thinking)), ("TOOL_MODE", json.dumps(tool_mode or "")),
        ("TIMEOUT_S", str(int(max(15, int(timeout))))), ("UPLOAD_TIMEOUT_S", str(float(max(5.0, float(upload_timeout))))),
        ("RETRY_TIMEOUT_S", str(suggested_retry_timeout(timeout))),
        ("EXTRACT_EVAL_TIMEOUT_S", "max(30.0, min(90.0, float(TIMEOUT_S) * 0.25))"),
        ("UPLOAD_STALL_FAST_FAIL_S", str(float(resolve_upload_stall_fast_fail_seconds(upload_stall_fast_fail_s)))),
        ("DEBUG_UPLOAD", repr(bool(debug_upload))), ("SLOT_ID", str(int(max(0, int(slot_id))))),
        ("CHUNK_SIZE", "20480"), ("RESULT_PREFIX", "'AGY_RELAY_RESULT_JSON:'"),
        ("_CHAT_URL_PATH_RE", "re.compile(r'/app/[A-Za-z0-9_-]{6,}')"),
    ] + _shared_js_const_pairs(js_mode=False)
    header = "\n".join(["import base64, json, mimetypes, os, re, time", "from typing import Optional", stream_settle_py_src] + [f"{k} = {v}" for k, v in scalars])
    body = r"""
def _persist_chat_url(url_val):
    target = (os.environ.get("AGY_BRIDGE_CHAT_URL_FILE") or "").strip()
    if not target or not url_val: return
    tmp_p = f"{target}.{os.getpid()}.tmp"
    try:
        if os.path.dirname(target): os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(tmp_p, "w", encoding="utf-8") as fh:
            fh.write(str(url_val).strip() + "\n"); fh.flush(); os.fsync(fh.fileno())
        os.replace(tmp_p, target)
    except Exception:
        try:
            if os.path.exists(tmp_p): os.unlink(tmp_p)
        except Exception: pass

def _emit(payload): print(RESULT_PREFIX + json.dumps(payload, ensure_ascii=False), flush=True)

def _emit_timeout(err_prefix, chat_url, partial_md=""):
    _emit({
        "ok": False, "auth_error": False, "upload_error": False, "timeout_error": True,
        "partial_md": partial_md, "partial_chars": len(partial_md), "chat_url": chat_url,
        "error": f"{err_prefix}Retry with --timeout __RETRY_TIMEOUT_S__; chat_url={chat_url or '<unavailable>'}. Recover via `agy-bridge pull-doc --task-id {TASK_ID} --latest --collect` or Copy + `agy-bridge submit --task-id {TASK_ID} --clipboard && agy-bridge collect --task-id {TASK_ID}`.",
    })

def _infer_target_url(raw_url):
    req = (raw_url or "").strip()
    if req and req.upper() != "AUTO" and req.rstrip("/") != "https://gemini.google.com/app":
        m_p = re.match(r"^https://gemini\.google\.com(/u/\d+)?(?:/|$)", req)
        return req, ((m_p.group(1) or "") if m_p else "")
    tab_urls = []
    for getter in (lambda: [t.get("url") for t in list_tabs(include_chrome=False) if isinstance(t, dict)], lambda: [(current_tab() or {}).get("url")]):
        try: tab_urls.extend(str(u) for u in getter() if u)
        except Exception: pass
    for u in tab_urls:
        if (m := re.match(r"^https://gemini\.google\.com(?P<prefix>/u/\d+)?/app(?:/.*)?$", u.split("?", 1)[0].split("#", 1)[0])):
            return f"https://gemini.google.com{m.group('prefix') or ''}/app", m.group("prefix") or ""
    return "https://gemini.google.com/app", ""

sid = None

def _s_cdp(method, _response_timeout=30.0, **params):
    return cdp(method, **params) if LEGACY_SINGLE_TAB else cdp(method, session_id=sid, _response_timeout=_response_timeout, **params)

def _s_js(expression, _response_timeout=30.0):
    if LEGACY_SINGLE_TAB: return js(expression)
    if sid is None and "js" in globals() and callable(globals()["js"]): return globals()["js"](expression)
    res = _s_cdp("Runtime.evaluate", expression=expression, returnByValue=True, awaitPromise=True, _response_timeout=_response_timeout)
    if isinstance(res, dict):
        details, inner = res.get("exceptionDetails"), res.get("result")
        if details or (isinstance(inner, dict) and inner.get("subtype") == "error"):
            exc = details.get("exception") if isinstance(details, dict) else None
            desc = (inner.get("description") if isinstance(inner, dict) else "") or ((exc.get("description") or exc.get("value") or exc.get("className") or "") if isinstance(exc, dict) else "") or (str(details.get("text") or "") if isinstance(details, dict) else "")
            raise RuntimeError(f"JavaScript evaluation failed: {desc or 'Runtime.evaluate error'}")
        if isinstance(inner, dict): return inner.get("value", inner.get("unserializableValue"))
        if "value" in res: return res["value"]
    return res

def _call_js(fn_src, arg=None, _response_timeout=30.0):
    return _s_js(f"({fn_src})({'' if arg is None else json.dumps(arg)})", _response_timeout=_response_timeout)

def _s_goto(url, _response_timeout=30.0):
    return goto_url(url) if LEGACY_SINGLE_TAB else _s_cdp("Page.navigate", url=url, _response_timeout=_response_timeout)

def _s_dispatch_key(selector, key="Enter", event="keydown"):
    if LEGACY_SINGLE_TAB: return dispatch_key(selector, key, event)
    kc = {"Enter": 13, "Tab": 9, "Escape": 27, "Backspace": 8, " ": 32}.get(key, ord(key) if len(key) == 1 else 0)
    _s_js(f"(()=>{{const e=document.querySelector({json.dumps(selector)});if(e){{e.focus();e.dispatchEvent(new KeyboardEvent({json.dumps(event)},{{key:{json.dumps(key)},code:{json.dumps(key)},keyCode:{kc},which:{kc},bubbles:true}}));}}}})()")

def _s_upload(file_paths, selector='input[type="file"][data-agy-idx="0"]'):
    items = [file_paths] if isinstance(file_paths, str) else list(file_paths)
    if LEGACY_SINGLE_TAB:
        for fp in items: upload_file(selector, fp)
        return
    doc = _s_cdp("DOM.getDocument", depth=-1)
    root_id = (doc.get("root") or {}).get("nodeId") if isinstance(doc, dict) else None
    if not root_id: raise RuntimeError("UPLOAD_ERROR:DOM.getDocument returned no root nodeId")
    qres = _s_cdp("DOM.querySelector", nodeId=root_id, selector=selector)
    input_id = qres.get("nodeId") if isinstance(qres, dict) else None
    if not input_id:
        sh = _s_cdp("Runtime.evaluate", expression=("(() => {const sel = " + json.dumps(selector) + ";const walk = (root, seen) => {if (!root || seen.has(root)) return null; seen.add(root); if (root.querySelector) { const hit = root.querySelector(sel); if (hit) return hit; } if (root.querySelectorAll) { for (const el of root.querySelectorAll('*')) { if (el.shadowRoot) { const sub = walk(el.shadowRoot, seen); if (sub) return sub; } } } return null;}; return walk(document, new Set());})()"), returnByValue=False)
        if (obj_id := (sh.get("result") or {}).get("objectId") if isinstance(sh, dict) else None):
            input_id = (_s_cdp("DOM.requestNode", objectId=obj_id) or {}).get("nodeId")
    if not input_id: raise RuntimeError(f"UPLOAD_ERROR:DOM.querySelector found no node for {selector}")
    return _s_cdp("DOM.setFileInputFiles", nodeId=input_id, files=items)

_ESCAPE_JS = '''(() => { const p = document.querySelector('.cdk-overlay-backdrop, .cdk-overlay-pane [role="menu"]'); if (p) document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', keyCode: 27, bubbles: true})); })()'''

def _check_auth():
    return _s_js('''(() => { const u = (location.href || '').toLowerCase(); if (u.includes('accounts.google.com') || u.includes('/servicelogin') || u.includes('/signin') || u.includes('sorry/index')) return 'redirect:' + location.href; const authSel = 'input[type="password"], iframe[src*="recaptcha"], iframe[src*="turnstile"], .g-recaptcha, #captcha-form'; return document.querySelector(authSel) ? ('auth_gate:' + location.href) : ''; })()''') or ""

def _wait_ready(max_wait=35.0):
    if (env_wait := (os.environ.get("AGY_BRIDGE_READY_TIMEOUT_S") or "").strip()):
        try:
            if float(env_wait) > 0: max_wait = float(env_wait)
        except Exception: pass
    started, reloaded, box_first_seen_at = time.monotonic(), False, None
    dl = started + max_wait
    while time.monotonic() < dl:
        if (auth := _check_auth()): return False, auth
        state = _s_js('''(() => { const box = document.querySelector('rich-textarea div[role="textbox"], rich-textarea div[contenteditable="true"], div[contenteditable="true"][role="textbox"]'), modeBtn = document.querySelector('[data-test-id="bard-mode-menu-button"], button[aria-label*="mode" i]'), vis = el => { const r = el ? el.getBoundingClientRect() : null; return Boolean(r && r.width > 0 && r.height > 0); }; return { boxVis: vis(box), modeVis: vis(modeBtn), readyState: document.readyState || '', textLen: ((document.body && document.body.innerText) || '').trim().length }; })()''')
        if state is True: return True, ""
        if isinstance(state, dict):
            if state.get("boxVis") and state.get("modeVis"): return True, ""
            if state.get("boxVis"):
                if box_first_seen_at is None: box_first_seen_at = time.monotonic()
                elif (time.monotonic() - box_first_seen_at) >= 2.0: return True, ""
            else:
                box_first_seen_at = None
                if not reloaded and (time.monotonic() - started) >= 15.0 and (state.get("readyState") != "complete" or int(state.get("textLen") or 0) < 40):
                    reloaded = True
                    try: _s_js("location.reload()")
                    except Exception: pass
                    wait(1.0); continue
        wait(0.4)
    if (auth := _check_auth()): return False, auth
    diag = _s_js('''(() => { const signinVis = Array.from(document.querySelectorAll('a[href*="accounts.google.com"], button, a')).some(el => { const t = (el.innerText || '').trim().toLowerCase(), r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0 && (t === 'sign in' || t === '登录'); }); return { signinVis, url: (location.href || '').slice(0, 120), readyState: document.readyState || 'unknown', hasBox: Boolean(document.querySelector('rich-textarea div[role="textbox"], rich-textarea div[contenteditable="true"], div[contenteditable="true"][role="textbox"]')), hasModeBtn: Boolean(document.querySelector('[data-test-id="bard-mode-menu-button"], button[aria-label*="mode" i]')) }; })()''')
    if isinstance(diag, dict): return (False, "signin_required") if diag.get("signinVis") else (False, f"timeout_waiting_for_gemini_ready(url={diag.get('url', '')},readyState={diag.get('readyState', 'unknown')},hasBox={str(bool(diag.get('hasBox'))).lower()},hasModeBtn={str(bool(diag.get('hasModeBtn'))).lower()})")
    return False, "timeout_waiting_for_gemini_ready(url=,readyState=unknown,hasBox=false,hasModeBtn=false)"

def _harness_model_matches(label, cand, allow_bare=True):
    low, target = (label or "").strip().lower(), (cand or "").strip().lower()
    if not low or not target: return False
    if target in low: return True
    bare = re.sub(r"^4\s+", "", target).strip() if allow_bare else ""
    return bool(bare and re.search(rf"(?<![a-z0-9]){re.escape(bare)}(?![a-z0-9])", low))

_MODE_BTN_FINDER_JS = r'''const findModeBtn = () => { for (const s of ['[data-test-id="bard-mode-menu-button"]', 'bard-mode-switcher button', '[data-test-id*="model-selector"] button', 'button[aria-label*="mode" i]', 'button[aria-label*="model" i]']) { const b = document.querySelector(s); if (b) { const r = b.getBoundingClientRect(); if (r.width > 0 && r.height > 0) return b; } } for (const b of document.querySelectorAll('button')) { const r = b.getBoundingClientRect(); if (r.width > 0 && r.height > 0 && /^(?:(?:gemini\s*)?(?:4\s*)?(?:neon|carbon|hydrogen|pro|thinking|fast))(?:\s|\n|$)/i.test((b.innerText || '').trim())) return b; } return document.querySelector('[data-test-id="bard-mode-menu-button"]'); };'''

def _select_model(cand_list, thinking_lvl, diag_out=None):
    def _read_pill():
        raw = _s_js("(() => { " + _MODE_BTN_FINDER_JS + " const btn = findModeBtn(); return btn ? (btn.innerText || '').trim() : ''; })()")
        return raw.strip() if isinstance(raw, str) else ""
    def _open_mode_menu():
        return bool(_s_js("(() => { " + _MODE_BTN_FINDER_JS + " const btn = findModeBtn(); if (!btn) return false; btn.click(); return true; })()"))
    def _poll_overlay_items(max_wait_s=2.0):
        poll_expr = '''(() => { const vis = [], seen = new Set(); for (const el of document.querySelectorAll('gem-menu-item[role="menuitemradio"], [role="menuitemradio"], [role="menuitem"], [role="option"], button.mat-mdc-menu-item, .cdk-overlay-pane button')) { const r = el.getBoundingClientRect(), st = getComputedStyle(el), txt = (el.innerText || el.textContent || '').trim(); if (r.width <= 0 || r.height <= 0 || st.display === 'none' || st.visibility === 'hidden' || !txt || seen.has(txt)) continue; seen.add(txt); vis.push({txt, disabled: Boolean(el.disabled || el.getAttribute('aria-disabled') === 'true' || el.classList.contains('mat-mdc-menu-item-disabled'))}); } return {open: vis.length > 0, count: vis.length, items: vis.slice(0, 12)}; })()'''
        dl = time.monotonic() + max_wait_s
        while True:
            res = _s_js(poll_expr)
            if res is True: return [{"txt": cand_list[0] if cand_list else "", "disabled": False}]
            if isinstance(res, dict) and res.get("items"): return list(res["items"])
            if time.monotonic() >= dl: return []
            wait(0.15)
    def _click_model_candidate(cand):
        return _s_js(r'''(() => { const target = ''' + json.dumps(cand.lower()) + r'''; const bare = target.replace(/^4\s+/, '').trim(), bareRe = bare ? new RegExp('(?:^|[^a-z0-9])' + bare.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + '(?:$|[^a-z0-9])', 'i') : null; const vis = Array.from(document.querySelectorAll('gem-menu-item[role="menuitemradio"], [role="menuitemradio"], [role="menuitem"], [role="option"], button.mat-mdc-menu-item, .cdk-overlay-pane button')).filter(el => { const r = el.getBoundingClientRect(), st = getComputedStyle(el); return r.width > 0 && r.height > 0 && st.display !== 'none' && st.visibility !== 'hidden' && !el.disabled && el.getAttribute('aria-disabled') !== 'true' && !el.classList.contains('mat-mdc-menu-item-disabled'); }); for (const allowBare of [false, true]) for (const el of vis) { const rawTxt = (el.innerText || el.textContent || '').trim(), low = rawTxt.toLowerCase(); if (allowBare ? (bareRe && bareRe.test(low)) : low.includes(target)) { el.click(); return rawTxt; } } return ''; })()''')

    cur_label, primary = _read_pill(), (cand_list[0] if cand_list else "")
    model_ok = bool(primary and cur_label and _harness_model_matches(cur_label, primary))
    picked_idx, picked_name, picker_items_seen, model_select_attempts = 0, (primary if model_ok else (cur_label or primary)), [], 0
    if not model_ok and cand_list:
        primary_selected, last_items = False, []
        for try_round in range(2):
            model_select_attempts += 1
            if try_round > 0: _s_js(_ESCAPE_JS); wait(0.15)
            if not _open_mode_menu(): break
            if (last_items := _poll_overlay_items(2.0)): picker_items_seen = [str(it.get("txt") or "") for it in last_items if isinstance(it, dict)]
            if _click_model_candidate(primary):
                wait(0.2); pill_after = _read_pill()
                if (not pill_after) or _harness_model_matches(pill_after, primary) or pill_after.lower() in ("auto", "default"): picked_idx, picked_name, primary_selected = 0, primary, True; break
        if not primary_selected and last_items:
            if not any(isinstance(it, dict) and _harness_model_matches(str(it.get("txt") or ""), primary) for it in last_items) or any(isinstance(it, dict) and bool(it.get("disabled")) and _harness_model_matches(str(it.get("txt") or ""), primary) for it in last_items):
                for idx, cand in enumerate(cand_list[1:], start=1):
                    if _click_model_candidate(cand): picked_idx, picked_name = idx, cand; break
    if thinking_lvl:
        if not _s_js(r'''(() => Array.from(document.querySelectorAll('.cdk-overlay-pane [role="menuitem"], .cdk-overlay-pane gem-menu-item')).some(el => el.getBoundingClientRect().width > 0 && /thinking\s*level/i.test((el.innerText || '').trim())))()'''):
            if _open_mode_menu(): _poll_overlay_items(1.2)
        if _s_js(r'''(() => { const sub = Array.from(document.querySelectorAll('.cdk-overlay-pane [role="menuitem"], .cdk-overlay-pane gem-menu-item')).find(el => /thinking\s*level/i.test((el.innerText || '').trim())); if (sub) { sub.click(); return true; } return false; })()'''):
            dl_sub = time.monotonic() + 1.2
            while time.monotonic() < dl_sub:
                if _s_js('''(() => Array.from(document.querySelectorAll('.cdk-overlay-pane [role="menuitemradio"], .cdk-overlay-pane [role="radio"]')).some(el => el.getBoundingClientRect().width > 0))()'''): break
                wait(0.15)
            want_t = thinking_lvl.strip().lower()
            t_cands = ["xhigh", "extra high", "high"] if want_t in ("xhigh", "extra high", "extra-high") else [want_t]
            _s_js('''(() => { const wants = ''' + json.dumps(t_cands) + '''; if (!wants.length || !wants[0]) return false; for (const want of wants) for (const el of document.querySelectorAll('.submenu-container gem-menu-item[role="menuitemradio"], .cdk-overlay-pane [role="menuitemradio"], .cdk-overlay-pane [role="menuitem"], .cdk-overlay-pane [role="radio"], .cdk-overlay-pane button, [data-test-id*="thinking"] button')) { const r = el.getBoundingClientRect(); if (r.width <= 0 || r.height <= 0 || el.disabled || el.getAttribute('aria-disabled') === 'true') continue; const fl = (el.innerText || el.textContent || '').trim().split('\\n')[0].trim().toLowerCase(), txt = (el.innerText || el.textContent || '').trim().toLowerCase(); if (fl === want || txt === want || new RegExp('\\\\b' + want + '\\\\b').test(fl)) { el.click(); return true; } } return false; })()''')
    _s_js(_ESCAPE_JS); wait(0.2); post_label = _read_pill()
    if post_label and post_label.lower() not in ("auto", "default") and picked_name:
        if not _harness_model_matches(post_label, picked_name) and _open_mode_menu():
            if (re_items := _poll_overlay_items(1.5)): picker_items_seen = [str(it.get("txt") or "") for it in re_items if isinstance(it, dict)]
            model_select_attempts += 1; _click_model_candidate(picked_name); wait(0.2); _s_js(_ESCAPE_JS); wait(0.2); post_label = _read_pill()
        if post_label and post_label.lower() not in ("auto", "default") and not _harness_model_matches(post_label, picked_name) and (first_line := post_label.splitlines()[0].strip()):
            picked_name, picked_idx = first_line, 0
            for idx, cand in enumerate(cand_list):
                if _harness_model_matches(first_line, cand): picked_idx, picked_name = idx, cand; break
    if isinstance(diag_out, dict):
        if picker_items_seen: diag_out["picker_items_seen"] = picker_items_seen
        if model_select_attempts: diag_out["model_select_attempts"] = model_select_attempts
    return picked_idx, picked_name

def _enable_tool_mode(mode_name):
    if not mode_name: return
    pat = "create image|生成图片" if mode_name == "create_image" else str(mode_name)
    if not _s_js('''(() => { const btn = document.querySelector('button[aria-label*="Upload & tools" i], button[aria-label*="上传和工具"], button[aria-label*="Tools" i]'); if (!btn) return false; btn.click(); return true; })()'''): return
    wait(0.4)
    if not _s_js('''(() => { const re = new RegExp(''' + json.dumps(pat) + ''', 'i'); for (const el of document.querySelectorAll('.cdk-overlay-pane button, .cdk-overlay-pane [role="menuitem"], .cdk-overlay-pane [role="option"]')) { const r = el.getBoundingClientRect(), st = getComputedStyle(el); if (r.width > 0 && r.height > 0 && st.display !== 'none' && st.visibility !== 'hidden' && re.test((el.innerText || el.getAttribute('aria-label') || '').trim())) { el.click(); return true; } } return false; })()'''):
        _s_js("(() => { document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', keyCode: 27, bubbles: true})); })()")
    wait(0.3)

def _upload_attachments(file_paths):
    if not file_paths: return
    if (auth0 := _check_auth()): raise RuntimeError("AUTH_ERROR:" + auth0)
    menu_clicked = False
    def _probe_up(expected): return _call_js(PROBE_UPLOAD_JS_FN, {"previewSelectors": UPLOAD_PREVIEW_SELECTORS, "errorSelectors": UPLOAD_ERROR_SELECTORS, "expectedNames": expected})

    def _ensure_upload_input():
        nonlocal menu_clicked
        raw_probe = _call_js(SCORE_INPUT_JS_FN)
        probe_inp = raw_probe if isinstance(raw_probe, dict) else {}
        if probe_inp.get("found"): return probe_inp
        _overlay_vis_js = '''(() => Array.from(document.querySelectorAll('.cdk-overlay-pane [role="menuitem"], .cdk-overlay-pane button, .cdk-overlay-pane [role="option"]')).some(el => { const r = el.getBoundingClientRect(), st = getComputedStyle(el); return r.width > 0 && r.height > 0 && st.display !== 'none' && st.visibility !== 'hidden'; }))()'''
        _s_js("(() => { if (window.__agyOrigInputClick) return true; window.__agyOrigInputClick = HTMLInputElement.prototype.click; let host = document.getElementById('__agy_detached_upload_host'); if (!host && document.body) { host = document.createElement('div'); host.id = '__agy_detached_upload_host'; host.style.cssText = 'display:none!important;position:fixed;left:-9999px;width:0;height:0;overflow:hidden;'; document.body.appendChild(host); } HTMLInputElement.prototype.click = function() { try { if (this && String(this.type || '').toLowerCase() === 'file') { if (!this.isConnected && host) { this.setAttribute('data-agy-detached', '1'); host.appendChild(this); } window.__agyCapturedFileInput = this; return; } } catch (_e) {} return window.__agyOrigInputClick.apply(this, arguments); }; return true; })()")
        try:
            for retry_idx in range(2):
                if retry_idx > 0: _s_js(_ESCAPE_JS); wait(0.2)
                if _call_js(OPEN_MENU_JS_FN):
                    menu_clicked = True; dl_ov = time.monotonic() + 1.5
                    while time.monotonic() < dl_ov:
                        raw_p = _call_js(SCORE_INPUT_JS_FN)
                        if isinstance(raw_p, dict) and raw_p.get("found"): probe_inp = raw_p; break
                        if _s_js(_overlay_vis_js): break
                        wait(0.15)
                if probe_inp.get("found"): break
                dl_inp, clicked_item_here = time.monotonic() + 2.5, False
                while time.monotonic() < dl_inp:
                    if _call_js(CLICK_ITEM_JS_FN): menu_clicked, clicked_item_here = True, True
                    wait(0.25)
                    raw_p = _call_js(SCORE_INPUT_JS_FN)
                    if isinstance(raw_p, dict) and raw_p.get("found"): probe_inp = raw_p; break
                    if clicked_item_here and not _s_js(_overlay_vis_js): break
                if probe_inp.get("found"): break
        finally:
            try: _s_js("(() => { try { if (window.__agyOrigInputClick) { HTMLInputElement.prototype.click = window.__agyOrigInputClick; delete window.__agyOrigInputClick; } } catch (_e) {} return true; })()")
            except Exception: pass
        if not probe_inp.get("found"):
            raise RuntimeError(f"UPLOAD_ERROR:Could not mount compatible non-image Gemini file upload input (candidates={probe_inp.get('count', 0)}, menu_clicked={menu_clicked}). The task was not submitted.")
        return probe_inp

    def _try_dropzone_and_paste(file_idx, fp, expected_so_far, baseline_cnt):
        if not ENABLE_DROPZONE_UPLOAD: return False, {"skipped": "disabled"}
        try: file_size = os.path.getsize(fp)
        except OSError as exc: return False, {"skipped": f"stat_error:{exc}"}
        if file_size > DROPZONE_MAX_BYTES: return False, {"skipped": "oversize", "size": file_size}
        with open(fp, "rb") as fh: b64_full = base64.b64encode(fh.read()).decode("ascii")
        display_name = os.path.basename(fp); mime_type = mimetypes.guess_type(display_name)[0] or "text/plain"; upload_key = f"bh_{file_idx}_{display_name}"
        pre_st = _probe_up(expected_so_far)
        eff_baseline = max(baseline_cnt, int(pre_st.get("count") or 0) if isinstance(pre_st, dict) else 0)
        def _poll_dz(budget_s):
            dl, last_probe = time.monotonic() + budget_s, {}
            while time.monotonic() <= dl:
                st = _probe_up(expected_so_far)
                if isinstance(st, dict):
                    last_probe = st
                    if st.get("authError"): raise RuntimeError("AUTH_ERROR:" + str(st.get("authError")))
                    if st.get("errorText"): raise RuntimeError("UPLOAD_ERROR:Gemini attachment upload failed: " + str(st.get("errorText")))
                    if int(st.get("count") or 0) > eff_baseline and int(st.get("visSpins") or 0) == 0: return True, st
                wait(0.15)
            return False, last_probe
        try:
            for offset in range(0, max(1, len(b64_full)), DROPZONE_CHUNK_B64_CHARS):
                _s_js(f"({DROPZONE_UPLOAD_JS_FN})().appendChunk({json.dumps(upload_key)},{json.dumps(b64_full[offset:offset+DROPZONE_CHUNK_B64_CHARS])},{'true' if offset == 0 else 'false'})")
            for method_name, wait_s in (("dispatchDrop", 2.0), ("dispatchPaste", 1.5)):
                res = _s_js(f"({DROPZONE_UPLOAD_JS_FN})().{method_name}({json.dumps(upload_key)},{json.dumps(display_name)},{json.dumps(mime_type)})")
                if method_name == "dispatchDrop": drop_res = res
                else: paste_res = res
                if isinstance(res, dict) and res.get("ok"):
                    ok_s, st_s = _poll_dz(wait_s)
                    if ok_s: return True, st_s
            return False, {"drop": drop_res, "paste": paste_res}
        finally:
            try: _s_js(f"({DROPZONE_UPLOAD_JS_FN})().clearCache({json.dumps(upload_key)})")
            except Exception: pass

    all_expected, settled_count = [p.rsplit("/", 1)[-1].rsplit("\\", 1)[-1] for p in file_paths], 0
    for file_idx, fp in enumerate(file_paths):
        expected_so_far = all_expected[: file_idx + 1]
        try: probe_inp = _ensure_upload_input()
        except RuntimeError as exc_mount:
            if "UPLOAD_ERROR:Could not mount compatible" not in str(exc_mount): raise
            dz_ok, dz_st = _try_dropzone_and_paste(file_idx, fp, expected_so_far, settled_count)
            if dz_ok: settled_count = int(dz_st.get("count") or max(settled_count + 1, file_idx + 1)); continue
            raise RuntimeError(f"{exc_mount} [dropzone={dz_st}]") from exc_mount
        _s_upload([fp]); _s_js(_ESCAPE_JS)
        target_count, eff_upload_s, stall_s = max(settled_count + 1, file_idx + 1), max(5.0, float(UPLOAD_TIMEOUT_S)), float(UPLOAD_STALL_FAST_FAIL_S)
        now_start = time.monotonic(); dl_chip, last_progress_at = now_start + eff_upload_s, now_start
        prev_cnt, prev_matched, stable_polls, last_st, file_settled, stalled_fast_fail = settled_count, 0, 0, {}, False, False
        while time.monotonic() < dl_chip:
            if isinstance(st := _probe_up(expected_so_far), dict):
                last_st = st
                if st.get("authError"): raise RuntimeError("AUTH_ERROR:" + str(st.get("authError")))
                if st.get("errorText"): raise RuntimeError("UPLOAD_ERROR:Gemini attachment upload failed: " + str(st.get("errorText")))
                cnt, matched, spins = int(st.get("count") or 0), int(st.get("matchedCount") or 0), int(st.get("visSpins") or 0)
                if cnt > prev_cnt or matched > prev_matched:
                    prev_cnt, prev_matched, last_progress_at = max(prev_cnt, cnt), max(prev_matched, matched), time.monotonic()
                enough = matched >= len(expected_so_far) or cnt >= target_count
                if enough and cnt > 0 and spins == 0:
                    stable_polls += 1
                    if stable_polls >= 2: settled_count, file_settled = cnt, True; break
                else: stable_polls = 0
                if not enough and stall_s < eff_upload_s and (time.monotonic() - last_progress_at) >= stall_s: stalled_fast_fail = True; break
            wait(0.4)
        if not file_settled:
            diag = [f"path={last_st.get('urlPath', '/')}", f"accept={probe_inp.get('selectedAccept', '')!r}", f"multiple={bool(probe_inp.get('selectedMultiple'))}", f"file_index={file_idx + 1}/{len(file_paths)}", f"candidates={probe_inp.get('count', 0)}", f"menu_clicked={menu_clicked}", f"preview_count={last_st.get('count', 0)}", f"spinner_count={last_st.get('visSpins', 0)}"]
            if DEBUG_UPLOAD and last_st.get("errorText"): diag.append(f"alert={last_st.get('errorText')!r}")
            raise RuntimeError(f"UPLOAD_ERROR:{'upload_stall: ' if stalled_fast_fail else ''}Timed out waiting for uploader-file-preview chip to settle ({', '.join(diag)}). The task was not submitted.")

def _insert_and_send(text):
    canary = f"<!-- AGY_EOF_{int(time.time() * 1000) & 0xffffffff:08x} -->"
    payload = text if text.rstrip().endswith(canary) else (f"{text}\n\n{canary}" if text else canary)
    ins_res = _call_js(INSERT_JS_FN, {"selectors": EDITOR_SELECTORS, "text": payload})
    if ins_res is not True:
        cur_txt = str(ins_res.get("text") or "") if isinstance(ins_res, dict) else ""
        if not (isinstance(ins_res, dict) and ins_res.get("ok") and cur_txt.rstrip().endswith(canary)):
            _call_js(CLEAR_EDITOR_JS_FN, {"selectors": EDITOR_SELECTORS})
            chunk_buf, chunk_bytes = [], 0
            for ch in payload:
                cb = len(ch.encode("utf-8"))
                if chunk_buf and chunk_bytes + cb > 16384: _s_cdp("Input.insertText", text="".join(chunk_buf)); chunk_buf, chunk_bytes = [ch], cb
                else: chunk_buf.append(ch); chunk_bytes += cb
            if chunk_buf: _s_cdp("Input.insertText", text="".join(chunk_buf))
            read_res = _call_js(READ_EDITOR_JS_FN, {"selectors": EDITOR_SELECTORS})
            if not str((read_res.get("text") if isinstance(read_res, dict) else read_res) or "").rstrip().endswith(canary):
                raise RuntimeError(f"Prompt injection truncated or missing EOF canary ({canary}); refusing to click Send.")
    wait(0.2)
    initial_count = int(_s_js("document.querySelectorAll('model-response').length") or 0)
    try: _call_js(TAG_BASELINE_TURNS_JS_FN, {"selectors": ["model-response"]})
    except Exception: pass
    _s_js("(" + COMPOSER_DOM_JS_FN + ")().clickSendButton()")
    dl_sub, submitted = time.monotonic() + 5.0, False
    sub_expr = '''(() => { const box = document.querySelector('rich-textarea div[role="textbox"], rich-textarea div[contenteditable="true"], textarea'); return !box || !((box.innerText || box.value || '').trim()) || document.querySelectorAll('model-response').length > ''' + str(initial_count) + ''' || Boolean((''' + STOP_DOM_JS_FN + ''')().isStopActive()); })()'''
    while time.monotonic() < dl_sub:
        if _s_js(sub_expr): submitted = True; break
        wait(0.3)
    if not submitted and _s_js("(" + COMPOSER_DOM_JS_FN + ")().canDispatchEnter()"):
        _s_dispatch_key('rich-textarea div[role="textbox"]', 'Enter', 'keydown'); wait(0.5)
    return initial_count

def _save_generated_assets(min_idx, out_dir):
    if not out_dir: return []
    imgs = _s_js(f"(() => {{ const nodes = document.querySelectorAll('model-response'); if (!nodes || nodes.length <= {int(min_idx)}) return []; const found = [], seen = new Set(); for (const img of nodes[nodes.length - 1].querySelectorAll('img')) {{ const src = img.currentSrc || img.src || ''; if (!src || seen.has(src)) continue; const r = img.getBoundingClientRect(), w = img.naturalWidth || r.width || 0, h = img.naturalHeight || r.height || 0; if (w >= 150 && h >= 100) {{ seen.add(src); found.push({{src, alt: img.alt || '', w, h}}); }} }} return found; }})()") or []
    if not imgs: return []
    os.makedirs(out_dir, exist_ok=True); saved = []
    def _write_data_url(data_url, dest_path):
        if isinstance(data_url, str) and "," in data_url and (b64 := data_url.split(",", 1)[1].strip()) and (raw := base64.b64decode(b64)):
            with open(dest_path, "wb") as fh: fh.write(raw)
            return True
        return False
    for i, item in enumerate(imgs):
        src = str(item.get("src") or "") if isinstance(item, dict) else ""
        if not src: continue
        dest = os.path.join(out_dir, f"gemini_asset_{i + 1:02d}{'.jpg' if src.startswith('data:image/jpeg') else ('.webp' if src.startswith('data:image/webp') else '.png')}")
        if src.startswith("data:image/"):
            try:
                if _write_data_url(src, dest): saved.append(dest); continue
            except Exception: pass
        try:
            er = _s_cdp("Runtime.evaluate", expression="(async () => { try { const u = " + json.dumps(src) + "; const r = await fetch(u, u.startsWith('blob:') ? {} : {credentials: 'include'}); if (!r.ok) return ''; const blob = await r.blob(); return await new Promise(res => { const fr = new FileReader(); fr.onloadend = () => res(typeof fr.result === 'string' ? fr.result : ''); fr.onerror = () => res(''); fr.readAsDataURL(blob); }); } catch (_e) { return ''; } })()", awaitPromise=True, returnByValue=True)
            du = ((er.get("result") or {}).get("value") if isinstance(er, dict) and isinstance(er.get("result"), dict) else (er.get("value") if isinstance(er, dict) else er)) or ""
            if _write_data_url(str(du), dest): saved.append(dest); continue
        except Exception: pass
        try:
            if _write_data_url(_s_js("(() => { try { const u = " + json.dumps(src) + "; const im = Array.from(document.querySelectorAll('model-response img')).find(x => (x.currentSrc || x.src || '') === u); if (!im || !im.naturalWidth || !im.naturalHeight) return ''; const c = document.createElement('canvas'); c.width = im.naturalWidth; c.height = im.naturalHeight; c.getContext('2d').drawImage(im, 0, 0); return c.toDataURL('image/png'); } catch (_e) { return ''; } })()") or "", dest):
                saved.append(dest); continue
        except Exception: pass
        try:
            r = _s_js("(() => { const u = " + json.dumps(src) + "; const im = Array.from(document.querySelectorAll('model-response img')).find(x => (x.currentSrc || x.src || '') === u); if (!im) return null; im.scrollIntoView({block: 'center', inline: 'center'}); const r = im.getBoundingClientRect(); return (!r || r.width < 10 || r.height < 10) ? null : {x: Math.max(0, r.x), y: Math.max(0, r.y), width: r.width, height: r.height}; })()")
            if isinstance(r, dict) and float(r.get("width") or 0) > 0 and float(r.get("height") or 0) > 0:
                wait(0.15)
                shot = _s_cdp("Page.captureScreenshot", format="png", clip={"x": r["x"], "y": r["y"], "width": r["width"], "height": r["height"], "scale": 1})
                if isinstance(shot, dict) and shot.get("data") and (raw_shot := base64.b64decode(shot.get("data", ""))):
                    with open(dest, "wb") as fh: fh.write(raw_shot)
                    saved.append(dest)
        except Exception: pass
    return saved

tid = None; started = time.monotonic()
try:
    target_url, account_prefix = _infer_target_url(GEMINI_URL)
__TAB_OPEN_BLOCK__
    _s_goto(target_url)
    ok_ready, reason = _wait_ready()
    if not ok_ready: _emit({"ok": False, "auth_error": any(k in reason for k in ("redirect:", "auth_gate:", "signin_required")), "upload_error": False, "error": reason})
    else:
        idx, final_result, last_err = 0, None, ""
        while idx < len(CANDIDATES):
            if idx > 0:
                _s_goto(target_url); ok_r2, r2 = _wait_ready()
                if not ok_r2: _emit({"ok": False, "auth_error": any(k in r2 for k in ("redirect:", "auth_gate:", "signin_required")), "upload_error": False, "error": r2}); final_result = None; break
            model_diag = {}; picked_offset, selected_model = _select_model(CANDIDATES[idx:], THINKING, diag_out=model_diag)
            actual_idx = idx + picked_offset; fallback_used = actual_idx > 0 or (selected_model.lower() != CANDIDATES[0].lower())
            if TOOL_MODE: _enable_tool_mode(TOOL_MODE)
            if ATTACHMENTS: _upload_attachments(ATTACHMENTS)
            initial_count = _insert_and_send(TASK_TEXT)

            base_deadline = time.monotonic() + TIMEOUT_S; _env_grace = os.environ.get("AGY_BRIDGE_STREAM_GRACE_SECONDS", "").strip()
            try: grace_cap_s = max(0, min(720, int(float(_env_grace)))) if _env_grace else min(360, max(120, int(TIMEOUT_S)))
            except Exception: grace_cap_s = min(360, max(120, int(TIMEOUT_S)))
            grace_eligible = int(TIMEOUT_S) >= 30 or os.environ.get("AGY_BRIDGE_FORCE_STREAM_GRACE", "").strip().lower() in ("1", "true", "yes", "on")
            if not grace_eligible: grace_cap_s = 0
            hard_deadline, stream_idle_s, img_wait_deadline = base_deadline + grace_cap_s, 60.0, time.monotonic() + min(float(TIMEOUT_S), 90.0)
            tracker = StreamSettleTracker(baseline_count=initial_count, min_stable_hits=3, min_stable_span_s=2.0)
            virtual_sleep_offset, settled, upstream_error, mid_stream_timeout = 0.0, False, False, False
            captured_chat_url, consecutive_eval_timeouts, active_turn_idx, last_snap = "", 0, None, None
            while True:
                now = time.monotonic(); eff_now = now + virtual_sleep_offset
                if now >= base_deadline:
                    if not grace_eligible or grace_cap_s <= 0 or now >= hard_deadline: break
                    if (tracker.max_len <= 0 and tracker.max_img_count <= 0) or tracker.last_growth_at is None or (eff_now - tracker.last_growth_at) > stream_idle_s: break
                    if not tracker.grace_entered or (tracker.grace_stop_gone_at is not None and (eff_now - tracker.grace_stop_gone_at) > 15.0): break
                probe_expr = (
                    "(() => {const settleMod = (" + STREAM_SETTLE_JS_FN + ")(), domMod = (" + STOP_DOM_JS_FN + ")(), findTurnFn = (" + FIND_ACTIVE_TURN_JS_FN + "), nodes = document.querySelectorAll('model-response'), stopActive = Boolean(domMod.isStopActive());"
                    "const hasSpinner = Array.from(document.querySelectorAll('mat-progress-spinner, [role=\"progressbar\"], .loading-indicator')).some(sp => { const r = sp.getBoundingClientRect(), s = getComputedStyle(sp); return r.width > 0 && r.height > 0 && s.display !== 'none' && s.visibility !== 'hidden'; });"
                    "const activeTurn = findTurnFn({selectors: ['model-response']}), hasTaggedTurn = Boolean(activeTurn && activeTurn.found && activeTurn.mode !== 'no_baseline'), latest = hasTaggedTurn ? nodes[activeTurn.index] : (nodes.length > " + str(initial_count) + " ? nodes[nodes.length - 1] : null), activeIdx = latest ? (hasTaggedTurn ? activeTurn.index : (nodes.length - 1)) : -1, effCount = latest ? Math.max(nodes.length, " + str(initial_count) + " + 1) : nodes.length;"
                    "let err = false, sig = '', len = 0, imgCnt = 0, svgCnt = 0, unclosedFence = false;"
                    '''if (latest) { const cleanText = settleMod.extractCleanResponseText(latest); len = cleanText.length; unclosedFence = settleMod.hasUnclosedCodeFence(cleanText); imgCnt = Array.from(latest.querySelectorAll('img')).filter(im => { const r = im.getBoundingClientRect(); return (im.naturalWidth || r.width || 0) >= 150 && (im.naturalHeight || r.height || 0) >= 100; }).length; svgCnt = Array.from(latest.querySelectorAll('svg[viewBox]')).filter(sv => !sv.closest('button, mat-icon, model-thoughts, .thoughts-container')).length; sig = len + ':' + imgCnt + ':' + svgCnt + ':' + cleanText.slice(-80); const _tc = (latest.textContent || ''), rawT = _tc.length < 600 ? _tc.trim() : '', low = rawT.toLowerCase(); if (rawT.length > 0 && rawT.length < 280 && (low.includes('sorry, something went wrong') || low.includes('i encountered an error doing what you asked') || low.includes('could you try again') || low.includes("i'm having a hard time fulfilling your request"))) err = true; }'''
                    '''for (const a of document.querySelectorAll('[role="alert"], .error-message')) { const r = a.getBoundingClientRect(), at = (a.innerText || '').toLowerCase(); if (r.width > 0 && at.length < 280 && (at.includes('sorry, something went wrong') || at.includes('encountered an error') || at.includes('hard time fulfilling'))) err = true; }'''
                    "return {count: effCount, activeIdx, stopActive, hasSpinner, err, len, imgCnt, svgCnt, sig, unclosedFence, href: (location.href || '')};})()"
                )
                try: probe = _s_js(probe_expr) or {}; consecutive_eval_timeouts = 0
                except Exception as _pe:
                    if "timed out" in str(_pe).lower() and "daemon" in str(_pe).lower() and consecutive_eval_timeouts < 2 and time.monotonic() < hard_deadline:
                        consecutive_eval_timeouts += 1; time.sleep(1.0); continue
                    raise
                if not captured_chat_url and _CHAT_URL_PATH_RE.search(_cur_href := str(probe.get("href") or "").strip()):
                    captured_chat_url = _cur_href; _persist_chat_url(captured_chat_url)
                if probe.get("err"): upstream_error, last_err = True, "Upstream Gemini error on model " + str(selected_model); break
                cur_len, cur_img_cnt, cur_svg_cnt, cur_sig = int(probe.get("len") or 0), int(probe.get("imgCnt") or 0), int(probe.get("svgCnt") or 0), str(probe.get("sig") or "")
                if isinstance(probe.get("activeIdx"), int) and probe["activeIdx"] >= 0: active_turn_idx = probe["activeIdx"]
                cur_norm = probe.get("normText")
                tracker_text = (cur_norm or ("[svg]" if cur_svg_cnt > 0 else "")) if isinstance(cur_norm, str) else (cur_sig or ("x" * cur_len if cur_len > 0 else ""))
                snap = tracker.update(text=tracker_text, response_count=int(probe.get("count") or 0), stop_visible=bool(probe.get("stopActive")), has_spinner=bool(probe.get("hasSpinner")), img_count=cur_img_cnt, now=eff_now, require_img=(TOOL_MODE == "create_image" and time.monotonic() < img_wait_deadline), sig_override=cur_sig or None, unclosed_fence=bool(probe["unclosedFence"]) if "unclosedFence" in probe else (None if isinstance(cur_norm, str) else False))
                last_snap = snap
                if snap.settled: settled = True; break
                t_before = time.monotonic(); wait(0.8)
                if (time.monotonic() - t_before) < 0.05: virtual_sleep_offset += 0.8
            mid_stream_timeout, mid_stream_stop_active = (True, bool(_s_js("(" + STOP_DOM_JS_FN + ")().isStopActive()"))) if (not upstream_error and not settled) else (False, False)

            def _extract_current_md():
                eff_min = active_turn_idx if (isinstance(active_turn_idx, int) and active_turn_idx >= 0) else initial_count
                total_len = int(_s_js("(() => { const md = (" + EXTRACT_JS_FN + ")(" + json.dumps({"selectors": RESPONSE_SELECTORS, "minIndex": eff_min}) + ") || ''; window.__agyResp = md; return md.length; })()", _response_timeout=EXTRACT_EVAL_TIMEOUT_S) or 0)
                if total_len <= 0: return ""
                chunks = [_s_js(f"window.__agyResp.slice({off}, {off + CHUNK_SIZE})") or "" for off in range(0, total_len, CHUNK_SIZE)]
                try: _s_js("delete window.__agyResp")
                except Exception: pass
                return "".join(chunks).strip()

            def _current_chat_url():
                try: _u = str(_s_js("location.href") or "").strip()
                except Exception: _u = ""
                if _CHAT_URL_PATH_RE.search(_u):
                    if not captured_chat_url: _persist_chat_url(_u)
                    return _u
                return captured_chat_url or _u

            if upstream_error: idx = actual_idx + 1; continue
            if mid_stream_timeout:
                try: partial_md = _extract_current_md()
                except Exception: partial_md = ""
                err_prefix = f"Timed out mid-stream while Gemini was still generating ({TASK_ID}). " if mid_stream_stop_active else (f"Timed out before Gemini response settled ({TASK_ID}). " if partial_md else f"Timed out waiting for Gemini response via browser-harness ({TASK_ID}). ")
                _emit_timeout(err_prefix, _current_chat_url(), partial_md); final_result = None; break

            result_md = _extract_current_md(); saved_assets = _save_generated_assets(initial_count, ASSETS_OUT_DIR) if ASSETS_OUT_DIR else []; chat_url = _current_chat_url()
            if not result_md and not saved_assets: _emit_timeout(f"Timed out waiting for Gemini response via browser-harness ({TASK_ID}). ", chat_url); final_result = None; break
            if not result_md and saved_assets: result_md = f"# Result: {TASK_ID}\n\nGenerated {len(saved_assets)} visual asset(s).\n"
            final_result = {"ok": True, "result_md": result_md, "selected_model": selected_model, "fallback_used": fallback_used, "latency_s": round(max(0.0, time.monotonic() - started), 3), "gemini_account_prefix": account_prefix, "chat_url": chat_url, "saved_assets": saved_assets, "possible_truncation": bool(getattr(last_snap, "possible_truncation", False)), "stall_recovered": int(getattr(last_snap, "stall_recovered", 0))}
            if model_diag.get("picker_items_seen"): final_result["picker_items_seen"] = model_diag["picker_items_seen"]
            if model_diag.get("model_select_attempts") is not None: final_result["model_select_attempts"] = model_diag["model_select_attempts"]
            break
        if final_result is not None: _emit(final_result)
        elif last_err and idx >= len(CANDIDATES): _emit({"ok": False, "auth_error": False, "upload_error": False, "error": last_err})
except Exception as exc:
    msg = str(exc)
    if msg.startswith("AUTH_ERROR:"): _emit({"ok": False, "auth_error": True, "upload_error": False, "error": msg[len("AUTH_ERROR:"):]})
    elif msg.startswith("UPLOAD_ERROR:"): _emit({"ok": False, "auth_error": False, "upload_error": True, "error": msg[len("UPLOAD_ERROR:"):]})
    else: _emit({"ok": False, "auth_error": False, "upload_error": False, "error": msg})
finally:
__TAB_CLOSE_BLOCK__
"""
    tab_open = (
        '    tid = cdp("Target.createTarget", url="about:blank", background=True)["targetId"]\n    switch_tab(tid); activate_tab(tid)'
        if legacy_single_tab
        else '    tid = cdp("Target.createTarget", url="about:blank", background=True, _response_timeout=15.0)["targetId"]\n    sid = cdp("Target.attachToTarget", targetId=tid, flatten=True, _response_timeout=15.0)["sessionId"]\n    for _dom in ("Page.enable", "DOM.enable", "Runtime.enable"): _s_cdp(_dom, _response_timeout=15.0)\n    for _m, _kw in (("Emulation.setFocusEmulationEnabled", {"enabled": True}), ("Page.setWebLifecycleState", {"state": "active"})):\n        try: cdp(_m, session_id=sid, _response_timeout=10.0, **_kw)\n        except Exception: pass'
    )
    tab_close = (
        '    if tid is not None:\n        try: close_tab(tid)\n        except Exception: pass'
        if legacy_single_tab
        else '    for _fn in (lambda: sid is not None and cdp("Target.detachFromTarget", sessionId=sid, _response_timeout=10.0), lambda: tid is not None and cdp("Target.closeTarget", targetId=tid, _response_timeout=10.0)):\n        try: _fn()\n        except Exception: pass'
    )
    return header + body.replace("__TAB_OPEN_BLOCK__", tab_open).replace("__TAB_CLOSE_BLOCK__", tab_close).replace("__RETRY_TIMEOUT_S__", str(suggested_retry_timeout(timeout)))


def _parse_harness_result_stdout(stdout: str) -> Optional[Dict[str, Any]]:
    prefix = "AGY_RELAY_RESULT_JSON:"
    for line in reversed((stdout or "").splitlines()):
        stripped = line.strip()
        idx = stripped.find(prefix)
        if idx >= 0:
            raw_json = stripped[idx + len(prefix) :].strip()
            try:
                parsed = json.loads(raw_json)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                continue
    return None


def _clamp_parallel_tabs(value: int) -> int:
    return max(MIN_PARALLEL_TABS, min(MAX_PARALLEL_TABS, value))


def _parse_int_opt(raw: Any) -> Optional[int]:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if not (s := str(raw).strip()):
        return None
    try:
        return int(s)
    except (TypeError, ValueError):
        return None


def _parse_float_opt(raw: Any) -> Optional[float]:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
    else:
        if not (s := str(raw).strip()):
            return None
        try:
            val = float(s)
        except (TypeError, ValueError):
            return None
    return val if math.isfinite(val) else None


def _clamp_launch_pace(value: float) -> float:
    return max(MIN_LAUNCH_PACE_SECONDS, min(MAX_LAUNCH_PACE_SECONDS, float(value)))


def _read_user_guard_config() -> Dict[str, Any]:
    return _bridge_util.load_guard_config_file()


def _resolve_clamped_opt(explicit: Any, env_var: str, cfg_key: str, default_val: Any, parse_fn: Any, clamp_fn: Any) -> Any:
    for raw in (explicit, os.environ.get(env_var), _read_user_guard_config().get(cfg_key)):
        if (val := parse_fn(raw)) is not None:
            return clamp_fn(val)
    return default_val


def resolve_max_parallel_tabs(explicit: Optional[int] = None) -> int:
    """Resolve max parallel browser tabs: explicit > env > guard.json > default (6), clamped [1, 8]."""
    return _resolve_clamped_opt(explicit, "AGY_BRIDGE_MAX_PARALLEL_TABS", "max_parallel_tabs", DEFAULT_MAX_PARALLEL_TABS, _parse_int_opt, _clamp_parallel_tabs)


def resolve_max_heavy_tabs(explicit: Optional[int] = None, max_parallel_tabs: Optional[int] = None) -> int:
    """Resolve max concurrent heavy tabs: explicit > env > guard.json > min(4, max_k), clamped [1, max_k]."""
    max_k = resolve_max_parallel_tabs(max_parallel_tabs)
    return _resolve_clamped_opt(explicit, "AGY_BRIDGE_MAX_HEAVY_TABS", "max_heavy_tabs", min(DEFAULT_MAX_HEAVY_TABS, max_k), _parse_int_opt, lambda v: max(MIN_PARALLEL_TABS, min(max_k, v)))


def resolve_launch_pace_seconds(explicit: Optional[float] = None) -> float:
    """Resolve global cross-process launch pace seconds: explicit > env > guard.json > 1.5, clamped [0.0, 10.0]."""
    return _resolve_clamped_opt(explicit, "AGY_BRIDGE_LAUNCH_PACE_SECONDS", "launch_pace_seconds", DEFAULT_LAUNCH_PACE_SECONDS, _parse_float_opt, _clamp_launch_pace)


def resolve_stream_grace_seconds(timeout: int) -> int:
    """Resolve max mid-stream grace extension seconds above base timeout."""
    if raw := os.environ.get("AGY_BRIDGE_STREAM_GRACE_SECONDS", "").strip():
        with contextlib.suppress(TypeError, ValueError):
            return max(0, min(MAX_STREAM_GRACE_SECONDS, int(float(raw))))
    return min(360, max(120, int(timeout)))


def _force_stream_grace_enabled() -> bool:
    return os.environ.get("AGY_BRIDGE_FORCE_STREAM_GRACE", "").strip().lower() in ("1", "true", "yes", "on")


def is_heavy_model_request(model: Optional[str], thinking: Optional[str] = None) -> bool:
    """Return True for heavy requests: Neon models, XHigh thinking, or Carbon High/XHigh."""
    model_low, think_low = str(model or "").strip().lower(), str(thinking or "").strip().lower()
    is_xhigh = think_low in ("xhigh", "extra high", "extra-high")
    return ("neon" in model_low) or is_xhigh or ("carbon" in model_low and think_low == "high")


def _resolve_browser_harness_lock_path(bridge_root: Optional[Union[str, Path]] = None) -> Path:
    root = str(bridge_root).strip() if bridge_root is not None else ""
    env_root = os.environ.get("AGY_GEMINI_BRIDGE_ROOT", "").strip() or os.environ.get("AGY_BRIDGE_ROOT", "").strip()
    base = root or env_root
    if base:
        return Path(base).expanduser().resolve() / "00_STATE" / "browser_harness.lock"
    return Path(os.path.expanduser("~")) / ".local" / "state" / "agy-gemini-bridge" / "browser_harness.lock"


def _ensure_browser_slots_dir(bridge_root: Optional[Union[str, Path]] = None) -> Path:
    slots_dir = _resolve_browser_harness_lock_path(bridge_root).parent / "browser_slots"
    try:
        slots_dir.mkdir(parents=True, exist_ok=True)
        return slots_dir
    except OSError:
        uid = os.getuid() if hasattr(os, "getuid") else "user"
        fallback_dir = Path(tempfile.gettempdir()) / f"agy_browser_slots_{uid}"
        fallback_dir.mkdir(parents=True, exist_ok=True)
        return fallback_dir


def _slot_lock_name(slot_idx: int, account_index: Optional[int] = None) -> str:
    return f"acct_{int(account_index)}_slot_{int(slot_idx)}.lock" if account_index is not None else f"slot_{int(slot_idx)}.lock"


def _heavy_lock_name(heavy_idx: int, account_index: Optional[int] = None) -> str:
    return f"acct_{int(account_index)}_heavy_{int(heavy_idx)}.lock" if account_index is not None else f"heavy_{int(heavy_idx)}.lock"


def _resolve_browser_slot_paths(bridge_root: Optional[Union[str, Path]] = None, max_slots: Optional[int] = None, account_index: Optional[int] = None) -> List[Path]:
    k = resolve_max_parallel_tabs(max_slots)
    slots_dir = _resolve_browser_harness_lock_path(bridge_root).parent / "browser_slots"
    return [slots_dir / _slot_lock_name(i, account_index=account_index) for i in range(k)]


@contextlib.contextmanager
def _exclusive_file_lock(lock_path: Path) -> Iterator[int]:
    if fcntl is None:
        yield -1
        return
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield fd
    finally:
        _release_fd_lock(fd)


def _try_acquire_nb_lock(lock_path: Path) -> Optional[int]:
    if fcntl is None:
        return -1
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except OSError as exc:
        with contextlib.suppress(OSError):
            os.close(fd)
        if isinstance(exc, BlockingIOError) or exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
            return None
        raise
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(fd)
        raise


def _release_fd_lock(fd: Optional[int]) -> None:
    if fd is None or fd < 0:
        return
    if fcntl is not None:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
    with contextlib.suppress(OSError):
        os.close(fd)


def _read_json_safe(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_json_atomic(path: Path, payload: Dict[str, Any]) -> None:
    _bridge_util._atomic_write_json(path, payload, indent=2, sort_keys=True, ensure_ascii=True, fsync=False)


def is_rate_limit_or_challenge_error(error_msg: str) -> bool:
    """Detect HTTP 429, rate-limit, or anti-bot challenge signatures in error text."""
    text = str(error_msg or "")
    return bool(text) and any(pat.search(text) for pat in _RATE_LIMIT_PATTERNS)


def _default_cb_state() -> Dict[str, Any]:
    return {"effective_max_tabs": None, "cooldown_until_ts": 0.0, "consecutive_errors": 0, "consecutive_successes": 0, "last_trip_ts": 0.0, "last_error": ""}


def _find_existing_browser_slots_dir(bridge_root: Optional[Union[str, Path]] = None) -> Optional[Path]:
    """Return existing browser_slots dir without creating any directories or lock files."""
    primary = _resolve_browser_harness_lock_path(bridge_root).parent / "browser_slots"
    if primary.is_dir():
        return primary
    uid = os.getuid() if hasattr(os, "getuid") else "user"
    fallback_dir = Path(tempfile.gettempdir()) / f"agy_browser_slots_{uid}"
    if fallback_dir.is_dir() and primary.parent.exists() and not os.access(primary.parent, os.W_OK):
        return fallback_dir
    return None


def get_effective_parallel_tabs(bridge_root: Optional[Union[str, Path]], configured_max: int) -> Tuple[int, float]:
    """Read adaptive effective tab cap and remaining cooldown seconds (fail-safe, read-only when absent)."""
    configured = max(MIN_PARALLEL_TABS, int(configured_max))
    try:
        slots_dir = _find_existing_browser_slots_dir(bridge_root)
        if slots_dir is None or not (state_path := slots_dir / "circuit_breaker.json").is_file():
            return configured, 0.0
        with _exclusive_file_lock(slots_dir / "circuit_breaker.lock"):
            if not (state := _read_json_safe(state_path)):
                return configured, 0.0
            cooldown_until = float(state.get("cooldown_until_ts") or 0.0)
            remaining = max(0.0, (cooldown_until if math.isfinite(cooldown_until) else 0.0) - time.time())
            raw_eff = state.get("effective_max_tabs")
            eff_k = configured if raw_eff is None else max(MIN_PARALLEL_TABS, min(configured, int(raw_eff)))
            return eff_k, remaining
    except Exception:
        return configured, 0.0


def record_browser_slot_failure(bridge_root: Optional[Union[str, Path]], configured_max: int, error_msg: str = "") -> Dict[str, Any]:
    """Record a browser relay failure; step down concurrency and set cooldown on trip."""
    configured = max(MIN_PARALLEL_TABS, int(configured_max))
    slots_dir = _ensure_browser_slots_dir(bridge_root)
    state_path = slots_dir / "circuit_breaker.json"
    with _exclusive_file_lock(slots_dir / "circuit_breaker.lock"):
        state = {**_default_cb_state(), **_read_json_safe(state_path)}
        now = time.time()
        consec_err = (_parse_int_opt(state.get("consecutive_errors")) or 0) + 1
        state.update({"consecutive_errors": consec_err, "consecutive_successes": 0, "last_error": str(error_msg or "")[:500]})
        if is_rate_limit_or_challenge_error(error_msg) or consec_err >= 2:
            raw_cur = _parse_int_opt(state.get("effective_max_tabs"))
            cur = configured if raw_cur is None else min(configured, max(MIN_PARALLEL_TABS, raw_cur))
            state.update({
                "effective_max_tabs": min(configured, max(CIRCUIT_BREAKER_MIN_TABS, cur // 2)),
                "cooldown_until_ts": now + CIRCUIT_BREAKER_COOLDOWN_SECONDS,
                "last_trip_ts": now,
            })
        _write_json_atomic(state_path, state)
        return dict(state)


def record_browser_slot_success(bridge_root: Optional[Union[str, Path]], configured_max: int) -> Dict[str, Any]:
    """Record a browser relay success; gradually step capacity back up to full."""
    configured = max(MIN_PARALLEL_TABS, int(configured_max))
    slots_dir = _ensure_browser_slots_dir(bridge_root)
    state_path = slots_dir / "circuit_breaker.json"
    with _exclusive_file_lock(slots_dir / "circuit_breaker.lock"):
        state = {**_default_cb_state(), **_read_json_safe(state_path)}
        now = time.time()
        consec_ok = (_parse_int_opt(state.get("consecutive_successes")) or 0) + 1
        state.update({"consecutive_errors": 0, "consecutive_successes": consec_ok})
        if (raw_eff := state.get("effective_max_tabs")) is not None:
            cur_eff = max(MIN_PARALLEL_TABS, min(configured, _parse_int_opt(raw_eff) or configured))
            last_trip = _parse_float_opt(state.get("last_trip_ts")) or 0.0
            elapsed = (now - last_trip) if last_trip > 0.0 else 0.0
            if consec_ok >= CIRCUIT_BREAKER_RECOVERY_STREAK or elapsed >= CIRCUIT_BREAKER_DECAY_SECONDS:
                next_eff = min(configured, cur_eff + 1)
                state["consecutive_successes"] = 0
                if next_eff >= configured:
                    state.update({"effective_max_tabs": None, "cooldown_until_ts": 0.0})
                else:
                    state["effective_max_tabs"] = next_eff
        _write_json_atomic(state_path, state)
        return dict(state)


def _acquire_launch_pace(slots_dir: Path, pace_seconds: float, max_jitter: float = 0.3) -> float:
    """Reserve next launch timestamp under lock, then sleep outside lock."""
    if pace_seconds <= 0.0:
        return 0.0
    state_path = slots_dir / "launch_pacer.json"
    with _exclusive_file_lock(slots_dir / "launch_pacer.lock"):
        now = time.time()
        last_launch_ts = _parse_float_opt(_read_json_safe(state_path).get("last_launch_ts")) or 0.0
        if last_launch_ts <= 0.0 or last_launch_ts > now + MAX_LAUNCH_PACE_SECONDS * 8:
            base_wait, base_reserved = 0.0, now
        else:
            base_wait, base_reserved = max(0.0, last_launch_ts + pace_seconds - now), max(now, last_launch_ts + pace_seconds)
        jitter_cap = max(0.0, min(float(max_jitter), float(pace_seconds) * 0.25))
        jitter = random.uniform(0.0, jitter_cap) if jitter_cap > 0.0 else 0.0
        wait_s = base_wait + jitter
        _write_json_atomic(state_path, {"last_launch_ts": base_reserved + jitter})
    if wait_s > 0.0:
        time.sleep(wait_s)
    return wait_s


def get_browser_slot_pool_status(
    bridge_root: Optional[Union[str, Path]] = None,
    max_slots: Optional[int] = None,
    max_heavy_slots: Optional[int] = None,
    account_index: Optional[int] = None,
) -> Dict[str, Any]:
    """Non-blocking probe of legacy lock, two-tier browser slot locks, and circuit breaker state."""
    configured_k = resolve_max_parallel_tabs(max_slots)
    eff_k, cooldown_remaining_s = get_effective_parallel_tabs(bridge_root, configured_k)
    eff_heavy_k = min(resolve_max_heavy_tabs(explicit=max_heavy_slots, max_parallel_tabs=configured_k), eff_k)
    legacy_held = _is_flock_held(_resolve_browser_harness_lock_path(bridge_root))
    slots_dir = _find_existing_browser_slots_dir(bridge_root)
    busy = [i for i in range(configured_k) if _is_flock_held(slots_dir / _slot_lock_name(i, account_index=account_index))] if slots_dir is not None else []
    heavy_busy = [h for h in range(eff_heavy_k) if _is_flock_held(slots_dir / _heavy_lock_name(h, account_index=account_index))] if slots_dir is not None else []
    return {
        "max_slots": configured_k, "busy_slots": len(busy), "free_slots": 0 if legacy_held else max(0, eff_k - len(busy)),
        "busy_slot_ids": busy, "legacy_lock_held": legacy_held, "all_busy": legacy_held or len(busy) >= eff_k,
        "max_heavy_slots": eff_heavy_k, "heavy_busy_slots": len(heavy_busy),
        "heavy_free_slots": 0 if legacy_held else max(0, eff_heavy_k - len(heavy_busy)),
        "heavy_busy_slot_ids": heavy_busy, "heavy_all_busy": legacy_held or len(heavy_busy) >= eff_heavy_k,
        "effective_max_slots": eff_k, "cooldown_remaining_s": round(cooldown_remaining_s, 3),
    }


def _acquire_pool_slot_nb(slots_dir: Path, eff_k: int, heavy_k: int, is_heavy: bool, account_index: Optional[int] = None) -> Tuple[Optional[Tuple[int, int, Optional[int]]], Optional[str]]:
    """Non-blocking two-tier slot acquire: heavy_0..heavy_{heavy_k-1} FIRST, then slot_0..slot_{eff_k-1}."""
    heavy_fd: Optional[int] = None
    if bool(is_heavy) and heavy_k < eff_k:
        for h_idx in range(heavy_k):
            if (cand := _try_acquire_nb_lock(slots_dir / _heavy_lock_name(h_idx, account_index=account_index))) is not None:
                heavy_fd = cand
                break
        if heavy_fd is None:
            return None, "heavy"
    try:
        for s_idx in range(eff_k):
            if (slot_fd := _try_acquire_nb_lock(slots_dir / _slot_lock_name(s_idx, account_index=account_index))) is not None:
                return (s_idx, slot_fd, heavy_fd), None
        _release_fd_lock(heavy_fd)
        return None, "slot"
    except BaseException:
        _release_fd_lock(heavy_fd)
        raise


@contextlib.contextmanager
def _browser_harness_slot_pool(
    bridge_root: Optional[Union[str, Path]] = None,
    max_slots: Optional[int] = None,
    wait_timeout: float = 120.0,
    *,
    is_heavy: bool = False,
    max_heavy_slots: Optional[int] = None,
    pace_seconds: Optional[float] = None,
    use_circuit_breaker: bool = True,
    account_index: Optional[int] = None,
) -> Iterator[Tuple[int, int]]:
    """Acquire one of K parallel browser slot locks with optional heavy-lane cap, pacer, and circuit breaker."""
    configured_k = resolve_max_parallel_tabs(max_slots)
    configured_heavy_k = resolve_max_heavy_tabs(explicit=max_heavy_slots, max_parallel_tabs=configured_k)
    resolved_pace = resolve_launch_pace_seconds(explicit=pace_seconds)
    legacy_single = (configured_k == 1) or (os.environ.get("AGY_BRIDGE_LEGACY_SINGLE_TAB") == "1")
    t0 = time.monotonic()
    deadline = t0 + max(0.0, float(wait_timeout))

    def _wait_cooldown() -> int:
        if not use_circuit_breaker:
            return configured_k
        while True:
            eff_k, cooldown_s = get_effective_parallel_tabs(bridge_root, configured_k)
            if cooldown_s <= 0.0:
                return eff_k
            if (rem := deadline - time.monotonic()) <= 0.0:
                raise WebRelayError(f"Timed out after {float(wait_timeout):.1f}s waiting for circuit breaker cooldown ({cooldown_s:.1f}s remaining)")
            time.sleep(min(0.25, cooldown_s, rem))

    if legacy_single:
        _wait_cooldown()
        with _browser_harness_mutex(_resolve_browser_harness_lock_path(bridge_root), wait_timeout=max(0.0, deadline - time.monotonic())):
            if resolved_pace > 0.0:
                _acquire_launch_pace(_ensure_browser_slots_dir(bridge_root), pace_seconds=resolved_pace)
            yield (0, int(round(max(0.0, time.monotonic() - t0) * 1000.0)))
        return
    if fcntl is None:
        yield (0, 0)
        return

    slots_dir = _ensure_browser_slots_dir(bridge_root)
    acquired_slot_fd: Optional[int] = None
    acquired_heavy_fd: Optional[int] = None
    try:
        while True:
            eff_k = _wait_cooldown()
            eff_heavy_k = min(configured_heavy_k, eff_k)
            acquired, miss_reason = _acquire_pool_slot_nb(slots_dir=slots_dir, eff_k=eff_k, heavy_k=eff_heavy_k, is_heavy=is_heavy, account_index=account_index)
            if acquired is not None:
                acquired_slot_idx, acquired_slot_fd, acquired_heavy_fd = acquired
                break
            if (rem := deadline - time.monotonic()) <= 0.0:
                if miss_reason == "heavy":
                    raise WebRelayError(f"Timed out after {float(wait_timeout):.1f}s waiting for heavy browser-harness slot pool: all {eff_heavy_k} heavy slots are busy (eff_k={eff_k}, {slots_dir}); wait for an active heavy relay to finish or retry shortly.")
                raise WebRelayError(f"Timed out after {float(wait_timeout):.1f}s waiting for browser-harness slot pool: all {eff_k} parallel slots are busy ({slots_dir}); wait for an active relay to finish or retry shortly.")
            time.sleep(min(0.05, rem))
        if resolved_pace > 0.0:
            _acquire_launch_pace(slots_dir, pace_seconds=resolved_pace)
        yield (acquired_slot_idx, int(round(max(0.0, time.monotonic() - t0) * 1000.0)))
    finally:
        _release_fd_lock(acquired_slot_fd)
        _release_fd_lock(acquired_heavy_fd)


@contextlib.contextmanager
def _browser_harness_mutex(lock_path: Path, wait_timeout: float = 120.0) -> Iterator[None]:
    """Serialize browser-harness invocations across processes and threads via fcntl.flock."""
    if fcntl is None:
        yield
        return
    chosen_path = lock_path
    try:
        chosen_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(chosen_path), os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        uid = os.getuid() if hasattr(os, "getuid") else "user"
        chosen_path = Path(tempfile.gettempdir()) / f"agy_browser_harness_{uid}.lock"
        chosen_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(chosen_path), os.O_CREAT | os.O_RDWR, 0o600)
    locked, deadline = False, time.monotonic() + max(0.0, float(wait_timeout))
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                    raise
                if time.monotonic() >= deadline:
                    raise WebRelayError(f"Timed out after {float(wait_timeout):.1f}s waiting for browser-harness concurrency lock ({chosen_path}); another relay is currently using Chrome. Wait for the active relay to finish or retry shortly.") from exc
                time.sleep(0.05)
        yield
    finally:
        if locked:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)


@contextlib.contextmanager
def _stage_relay_attachments(prefix: str, snapshot_path: Optional[Path], extra_attachments: Sequence[Path], *, skip_missing: bool = True) -> Iterator[Tuple[List[Dict[str, Any]], int]]:
    raw_paths = ([Path(snapshot_path)] if snapshot_path is not None else []) + [Path(p) for p in extra_attachments if p is not None]
    staging_tmp: Optional[tempfile.TemporaryDirectory[str]] = None
    specs: List[Dict[str, Any]] = []
    attach_chars = 0
    try:
        if raw_paths:
            staging_tmp = tempfile.TemporaryDirectory(prefix=prefix)
            specs, attach_chars = prepare_upload_specs(raw_paths, Path(staging_tmp.name), skip_missing=skip_missing)
        yield specs, attach_chars
    finally:
        cleanup_upload_specs(specs)
        if staging_tmp is not None:
            with contextlib.suppress(Exception):
                staging_tmp.cleanup()


def _raise_parsed_relay_error(parsed: Dict[str, Any], task_id: str, timeout: int, label: str, *, redact_err: bool = False) -> None:
    raw_err = str(parsed.get("error") or f"{label} relay failed ({task_id})")
    err_msg = (redact_ws_url(raw_err) or "") if redact_err else raw_err
    if parsed.get("auth_error"):
        raise WebRelayAuthError(err_msg)
    if parsed.get("upload_error"):
        raise WebRelayUploadError(err_msg)
    if parsed.get("timeout_error") or "timed out" in err_msg.lower():
        partial_md = str(parsed.get("partial_md") or "").strip()
        partial_chars = int(parsed.get("partial_chars") or len(partial_md))
        chat_url = redact_ws_url(str(parsed.get("chat_url") or "")) or ""
        if "--timeout 300" not in err_msg or "pull-doc" not in err_msg or "submit --clipboard" not in err_msg:
            err_msg = _format_timeout_recovery_hint(base_msg=err_msg, task_id=task_id, timeout_s=int(timeout), chat_url=chat_url, partial_chars=partial_chars)
        raise WebRelayTimeoutError(err_msg, partial_md=partial_md, partial_chars=partial_chars, chat_url=chat_url, timeout_s=int(timeout), task_id=task_id)
    raise WebRelayError(err_msg)


def _raise_subproc_timeout(exc: subprocess.TimeoutExpired, runner_name: str, sub_timeout: int, task_id: str, timeout: int) -> None:
    err_msg = _format_timeout_recovery_hint(base_msg=f"{runner_name} subprocess timed out after {sub_timeout}s ({task_id})", task_id=task_id, timeout_s=int(timeout))
    raise WebRelayTimeoutError(err_msg, partial_md="", partial_chars=0, chat_url="", timeout_s=int(timeout), task_id=task_id) from exc


def _finalize_relay_meta(out: Dict[str, Any], parsed: Dict[str, Any], target_url: str) -> Dict[str, Any]:
    if (acct_idx := _extract_account_index(target_url)) is not None:
        out["account_index"] = acct_idx
    for key, conv in (("possible_truncation", bool), ("stall_recovered", lambda v: int(v or 0))):
        if key in parsed:
            out[key] = conv(parsed[key])
    if parsed.get("picker_items_seen"):
        out["picker_items_seen"] = parsed["picker_items_seen"]
    if parsed.get("model_select_attempts") is not None:
        out["model_select_attempts"] = parsed["model_select_attempts"]
    return out


def relay_via_browser_harness(
    task_id: str,
    task_text: str,
    *,
    snapshot_path: Optional[Path] = None,
    extra_attachments: Sequence[Path] = (),
    gemini_url: Optional[str] = None,
    model: str = "4 Neon",
    thinking: str = "High",
    timeout: int = 240,
    wait_allow_seconds: float = DEFAULT_ALLOW_WAIT_SECONDS,
    upload_timeout: float = 30.0,
    debug_upload: bool = False,
    bridge_root: Optional[Union[str, Path]] = None,
    lock_timeout: Optional[float] = None,
    tool_mode: str = "",
    assets_out_dir: Optional[Union[str, Path]] = None,
    max_parallel_tabs: Optional[int] = None,
    pace_seconds: Optional[float] = None,
    upload_stall_fast_fail_s: Optional[float] = None,
) -> Dict[str, Any]:
    """Relay task_text + optional staged attachments via browser-harness persistent CDP daemon."""
    if (harness_bin := _resolve_browser_harness_bin()) is None:
        raise WebRelayError("browser-harness binary is not installed or executable; check PATH or AGY_BRIDGE_BROWSER_HARNESS")
    target_url = (gemini_url or "").strip() or DEFAULT_GEMINI_URL
    if target_url.upper() != "AUTO":
        infer_gemini_route([], explicit_url=target_url)

    with _stage_relay_attachments("agy_harness_upload_", snapshot_path, extra_attachments) as (specs, attach_chars):
        upload_paths = [str(s["upload_path"]) for s in specs]
        candidates = _build_harness_model_candidates(model)
        eff_lock_timeout = float(lock_timeout) if lock_timeout is not None else float(os.environ.get("AGY_BRIDGE_HARNESS_LOCK_TIMEOUT", "").strip() or max(30.0, min(float(timeout), 300.0)))
        grace_eligible = int(timeout) >= MIN_STREAM_GRACE_TIMEOUT_SECONDS or _force_stream_grace_enabled()
        grace_cap_s = resolve_stream_grace_seconds(int(timeout)) if grace_eligible else 0
        upload_budget_s = int(math.ceil(max(5.0, float(upload_timeout)) * max(1, len(upload_paths)))) if upload_paths else 0
        sub_timeout = max(60, int(timeout) * max(1, len(candidates)) + int(grace_cap_s) + upload_budget_s + int(max(0.0, float(wait_allow_seconds))) + 60)
        account_index = _extract_account_index(target_url if target_url.upper() != "AUTO" else None)
        eff_max_tabs, eff_max_heavy_tabs = max_parallel_tabs, None
        if account_index is not None and eff_max_tabs is None:
            user_cfg = _read_user_guard_config()
            if (acct_tabs := _parse_int_opt(user_cfg.get("per_account_max_tabs"))) is not None:
                eff_max_tabs = _clamp_parallel_tabs(acct_tabs)
            if (acct_heavy := _parse_int_opt(user_cfg.get("per_account_max_heavy_tabs"))) is not None:
                eff_max_heavy_tabs = max(1, acct_heavy)
        configured_k = resolve_max_parallel_tabs(eff_max_tabs)
        slot_acquired = False
        try:
            slot_ctx_kwargs: Dict[str, Any] = {"bridge_root": bridge_root, "max_slots": eff_max_tabs, "wait_timeout": eff_lock_timeout, "is_heavy": is_heavy_model_request(model, thinking), "pace_seconds": pace_seconds}
            if eff_max_heavy_tabs is not None:
                slot_ctx_kwargs["max_heavy_slots"] = eff_max_heavy_tabs
            if account_index is not None:
                slot_ctx_kwargs["account_index"] = account_index
            with _browser_harness_slot_pool(**slot_ctx_kwargs) as (slot_id, queue_wait_ms):
                slot_acquired = True
                script_kwargs: Dict[str, Any] = {
                    "task_id": task_id, "task_text": task_text, "snapshot_path_str": upload_paths[0] if upload_paths else "",
                    "attachments": upload_paths[1:] if len(upload_paths) > 1 else (), "gemini_url": target_url, "candidates": candidates,
                    "thinking": thinking, "timeout": timeout, "upload_timeout": upload_timeout, "debug_upload": debug_upload,
                    "tool_mode": tool_mode, "assets_out_dir": assets_out_dir, "slot_id": slot_id,
                }
                if upload_stall_fast_fail_s is not None:
                    script_kwargs["upload_stall_fast_fail_s"] = upload_stall_fast_fail_s
                started_at = time.monotonic()
                try:
                    proc = subprocess.run([str(harness_bin)], input=_build_browser_harness_relay_script(**script_kwargs), capture_output=True, text=True, timeout=sub_timeout, check=False, env=detect_display_env())
                except subprocess.TimeoutExpired as exc:
                    _raise_subproc_timeout(exc, "browser-harness", sub_timeout, task_id, timeout)
                except OSError as exc:
                    raise WebRelayError(f"Failed to execute browser-harness: {exc}") from exc

            parsed = _parse_harness_result_stdout(proc.stdout)
            if parsed is None:
                err_detail = redact_ws_url((proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()) or ""
                raise WebRelayError(f"browser-harness relay failed ({task_id}): {err_detail[-400:]}")
            if not parsed.get("ok"):
                _raise_parsed_relay_error(parsed, task_id, timeout, "browser-harness", redact_err=True)
            saved_assets = [str(p) for p in (parsed.get("saved_assets") or []) if str(p).strip()]
            result_md = str(parsed.get("result_md") or "").strip()
            if not result_md and not saved_assets:
                raise WebRelayError(f"browser-harness returned empty Markdown result ({task_id})")
            if not result_md and saved_assets:
                result_md = f"# Result: {task_id}\n\nGenerated {len(saved_assets)} visual asset(s)."
        except WebRelayAuthError:
            raise
        except WebRelayError as exc:
            if slot_acquired:
                with contextlib.suppress(Exception):
                    record_browser_slot_failure(bridge_root, configured_k, str(exc))
            raise
        with contextlib.suppress(Exception):
            record_browser_slot_success(bridge_root, configured_k)

        latency_s = parsed.get("latency_s") if isinstance(parsed.get("latency_s"), (int, float)) else max(0.0, time.monotonic() - started_at)
        out: Dict[str, Any] = {
            "result_md": result_md, "selected_model": str(parsed.get("selected_model") or model), "fallback_used": bool(parsed.get("fallback_used", False)),
            "latency_s": round(float(latency_s), 3), "raw_chars": len(task_text) + attach_chars, "result_chars": len(result_md),
            "gemini_account_prefix": str(parsed.get("gemini_account_prefix") or ""), "gemini_url": target_url,
            "browser_reused": True, "saved_assets": list(parsed.get("saved_assets") or []), "slot_id": slot_id, "queue_wait_ms": queue_wait_ms,
        }
        return _finalize_relay_meta(out, parsed, target_url)


def _resolve_ego_browser_bin() -> Optional[Path]:
    with contextlib.suppress(RuntimeError):
        return _resolve_tool_bin("AGY_BRIDGE_EGO_BROWSER", EGO_BROWSER_PATH, EGO_BROWSER_PATH, "ego-browser")
    return None


def is_ego_browser_available() -> bool:
    """Return True if ego-browser (ego-lite) CLI binary is installed and executable."""
    return _resolve_ego_browser_bin() is not None


_EGO_GEMINI_CORE_JS = r"""
async function checkAuth(page) {
  return await page.evaluate(() => {
    const u = (location.href || "").toLowerCase();
    if (u.includes("accounts.google.com") || u.includes("/servicelogin") || u.includes("/signin") || u.includes("sorry/index")) return "redirect:" + location.href;
    return document.querySelector('input[type="password"], iframe[src*="recaptcha"], iframe[src*="turnstile"], .g-recaptcha, #captcha-form') ? "auth_gate:" + location.href : "";
  });
}
async function waitOverlayChange(page, wantOpen, maxMs = 1500) {
  await page.waitForFunction(({ open }) => open ? Boolean(document.querySelector('.cdk-overlay-pane [role="menuitemradio"], .cdk-overlay-pane [role="menuitem"], .cdk-overlay-pane button')) : !document.querySelector(".cdk-overlay-pane"), { open: Boolean(wantOpen) }, { timeout: maxMs, polling: 50 }).catch(() => {});
}
async function waitWindowSlice(page, stateKey, maxSliceMs, timeoutRes) {
  return await page.evaluate(({ k, ms, tRes }) => new Promise((resolve) => {
    const s = window[k]; if (!s) return resolve(tRes); if (s.result) return resolve(s.result);
    const done = (p) => { clearTimeout(t); resolve(p); }, t = setTimeout(() => {
      if (s.notify === done) s.notify = null; const p = s.lastProbe || s.lastSt || {};
      resolve({ pending: true, state: s.lastSt || p, probe: p, stopActive: Boolean(p.stopActive), hasSpinner: Boolean(p.hasSpinner), lastGrowthAt: s.lastGrowthAt || 0, graceEntered: Boolean(s.graceEntered), graceStopGoneAt: s.graceStopGoneAt || 0 });
    }, ms);
    s.notify = done;
  }), { k: stateKey, ms: maxSliceMs, tRes: timeoutRes });
}
async function gotoGemini(page, url) {
  try { await page.goto(url, { waitUntil: "commit", timeout: 45000 }); }
  catch (err) { if (!String(err && err.message ? err.message : err).includes("navigation committed")) throw err; }
}
async function waitReady(page, maxWaitMs = 35000) {
  const envSec = Number(process.env.AGY_BRIDGE_READY_TIMEOUT_S || ""), startAt = Date.now(), deadline = startAt + (Number.isFinite(envSec) && envSec > 0 ? envSec * 1000 : maxWaitMs);
  let boxFirstSeenAt = 0, reloaded = false;
  while (Date.now() < deadline) {
    const auth = await checkAuth(page); if (auth) return { ok: false, reason: auth };
    const st = await page.evaluate(() => {
      const vis = (el) => { const r = el && el.getBoundingClientRect(); return Boolean(r && r.width > 0 && r.height > 0); };
      const box = document.querySelector('rich-textarea div[role="textbox"], rich-textarea div[contenteditable="true"], div[contenteditable="true"][role="textbox"]');
      const modeBtn = document.querySelector('[data-test-id="bard-mode-menu-button"], button[aria-label*="mode" i]') || Array.from(document.querySelectorAll("button")).find((b) => vis(b) && /^(?:(?:gemini\s*)?(?:4\s*)?(?:neon|carbon|hydrogen|pro|thinking|fast))(?:\s|\n|$)/i.test((b.innerText || "").trim())) || null;
      return { boxVis: vis(box), modeVis: vis(modeBtn), readyState: document.readyState || "", textLen: ((document.body && document.body.innerText) || "").trim().length };
    });
    if (st.boxVis && st.modeVis) return { ok: true, reason: "" };
    if (st.boxVis) { if (!boxFirstSeenAt) boxFirstSeenAt = Date.now(); else if (Date.now() - boxFirstSeenAt >= 2000) return { ok: true, reason: "box_ready_mode_picker_deferred" }; }
    else { boxFirstSeenAt = 0; if (!reloaded && Date.now() - startAt >= 15000 && (st.readyState !== "complete" || st.textLen < 40)) { reloaded = true; await page.reload({ waitUntil: "commit", timeout: 15000 }).catch(() => page.evaluate(() => location.reload()).catch(() => {})); await page.waitForTimeout(500); continue; } }
    await page.waitForTimeout(150);
  }
  const auth = await checkAuth(page); if (auth) return { ok: false, reason: auth };
  const diag = await page.evaluate(() => {
    const signinVis = Array.from(document.querySelectorAll('a[href*="accounts.google.com"], button, a')).some((el) => { const t = (el.innerText || "").trim().toLowerCase(), r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0 && (t === "sign in" || t === "\u767b\u5f55"); });
    return { signinVis, url: (location.href || "").slice(0, 120), readyState: document.readyState || "unknown", hasBox: Boolean(document.querySelector('rich-textarea div[role="textbox"], rich-textarea div[contenteditable="true"], div[contenteditable="true"][role="textbox"]')), hasModeBtn: Boolean(document.querySelector('[data-test-id="bard-mode-menu-button"], button[aria-label*="mode" i]')) };
  });
  return diag.signinVis ? { ok: false, reason: "signin_required" } : { ok: false, reason: `timeout_waiting_for_gemini_ready(url=${diag.url},readyState=${diag.readyState},hasBox=${diag.hasBox},hasModeBtn=${diag.hasModeBtn})` };
}
function modelMatchesLabel(curLabel, targetCand, allowBare = true) {
  const low = String(curLabel || "").trim().toLowerCase(), target = String(targetCand || "").trim().toLowerCase();
  if (!low || !target) return false; if (low.includes(target)) return true;
  const bare = allowBare ? target.replace(/^4\s+/, "").trim() : "";
  return Boolean(bare && new RegExp("(?:^|[^a-z0-9])" + bare.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "(?:$|[^a-z0-9])", "i").test(low));
}
async function selectModel(page, candList, thinkingLvl, cachedState) {
  const modeBtnAction = (click) => page.evaluate(({ click }) => {
    let btn = ['[data-test-id="bard-mode-menu-button"]', "bard-mode-switcher button", '[data-test-id*="model-selector"] button', 'button[aria-label*="mode" i]', 'button[aria-label*="model" i]'].map((s) => document.querySelector(s)).find((c) => c && c.getBoundingClientRect().width > 0 && c.getBoundingClientRect().height > 0) || null;
    if (!btn) btn = Array.from(document.querySelectorAll("button")).find((b) => { const r = b.getBoundingClientRect(); return r.width > 0 && r.height > 0 && /^(?:(?:gemini\s*)?(?:4\s*)?(?:neon|carbon|hydrogen|pro|thinking|fast))(?:\s|\n|$)/i.test((b.innerText || "").trim()); }) || document.querySelector('[data-test-id="bard-mode-menu-button"]');
    if (!btn) return click ? false : ""; if (click) { btn.click(); return true; } return (btn.innerText || "").trim();
  }, { click });
  const readPill = () => modeBtnAction(false), openMenu = () => modeBtnAction(true);
  const pollItems = async (maxWaitMs = 2000) => {
    const dl = Date.now() + maxWaitMs;
    while (true) {
      const res = await page.evaluate(() => {
        const vis = [], seen = new Set();
        for (const el of document.querySelectorAll('gem-menu-item[role="menuitemradio"], [role="menuitemradio"], [role="menuitem"], [role="option"], button.mat-mdc-menu-item, .cdk-overlay-pane button')) {
          const r = el.getBoundingClientRect(), st = getComputedStyle(el), txt = (el.innerText || el.textContent || "").trim();
          if (r.width <= 0 || r.height <= 0 || st.display === "none" || st.visibility === "hidden" || !txt || seen.has(txt)) continue;
          seen.add(txt); vis.push({ txt, disabled: Boolean(el.disabled || el.getAttribute("aria-disabled") === "true" || el.classList.contains("mat-mdc-menu-item-disabled")) });
        }
        return vis.slice(0, 12);
      });
      if ((Array.isArray(res) && res.length) || Date.now() >= dl) return Array.isArray(res) ? res : [];
      await page.waitForTimeout(150);
    }
  };
  const clickCand = (targetRaw) => page.evaluate(({ targetRaw }) => {
    const target = String(targetRaw || "").trim().toLowerCase(), bare = target.replace(/^4\s+/, "").trim(), bareRe = bare ? new RegExp("(?:^|[^a-z0-9])" + bare.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "(?:$|[^a-z0-9])", "i") : null;
    const vis = Array.from(document.querySelectorAll('gem-menu-item[role="menuitemradio"], [role="menuitemradio"], [role="menuitem"], [role="option"], button.mat-mdc-menu-item, .cdk-overlay-pane button')).filter((el) => { const r = el.getBoundingClientRect(), st = getComputedStyle(el); return r.width > 0 && r.height > 0 && st.display !== "none" && st.visibility !== "hidden" && !el.disabled && el.getAttribute("aria-disabled") !== "true" && !el.classList.contains("mat-mdc-menu-item-disabled"); });
    for (const allowBare of [false, true]) for (const el of vis) { const rawTxt = (el.innerText || el.textContent || "").trim(), low = rawTxt.toLowerCase(); if (allowBare ? (bareRe && bareRe.test(low)) : low.includes(target)) { el.click(); return rawTxt; } }
    return "";
  }, { targetRaw });
  const curLabel = await readPill(), wantModel = candList[0] || "", wantThink = (thinkingLvl || "").trim().toLowerCase(), thinkCands = ["xhigh", "extra high", "extra-high"].includes(wantThink) ? ["xhigh", "extra high", "high"] : (wantThink ? [wantThink] : []);
  const modelOk = modelMatchesLabel(curLabel, wantModel), thinkOk = !thinkCands.length || thinkCands.some((t) => new RegExp("\\b" + t + "\\b", "i").test(curLabel || "")), cachedOk = Boolean(cachedState && cachedState.model && modelMatchesLabel(cachedState.model, wantModel) && (!wantThink || (cachedState.thinking || "").toLowerCase() === wantThink));
  if (modelOk && (thinkOk || cachedOk)) return { pickedIdx: 0, pickedName: wantModel || curLabel, skipped: true, pickerItemsSeen: [], modelSelectAttempts: 0 };
  let pickedIdx = 0, pickedName = modelOk ? (wantModel || curLabel) : (curLabel || wantModel || "default"), pickerItemsSeen = [], modelSelectAttempts = 0;
  if (!modelOk && candList.length) {
    let primaryOk = false, lastItems = [];
    for (let r = 0; r < 2; r += 1) {
      modelSelectAttempts += 1; if (r > 0) { await page.keyboard.press("Escape").catch(() => {}); await page.waitForTimeout(150); }
      if (!(await openMenu())) { if (r === 0) return { pickedIdx: 0, pickedName: curLabel || wantModel || "default", skipped: false, pickerItemsSeen, modelSelectAttempts }; break; }
      lastItems = await pollItems(2000); if (lastItems.length) pickerItemsSeen = lastItems.map((it) => it.txt);
      if (await clickCand(wantModel)) { await page.waitForTimeout(200); const pa = await readPill(); if (!pa || modelMatchesLabel(pa, wantModel) || ["auto", "default"].includes(pa.toLowerCase())) { pickedIdx = 0; pickedName = wantModel; primaryOk = true; break; } }
    }
    if (!primaryOk && lastItems.length && (!lastItems.some((it) => modelMatchesLabel(it.txt, wantModel)) || lastItems.some((it) => it.disabled && modelMatchesLabel(it.txt, wantModel)))) for (let i = 1; i < candList.length; i += 1) if (await clickCand(candList[i])) { pickedIdx = i; pickedName = candList[i]; break; }
  } else if (wantModel && modelOk) pickedName = wantModel;
  if (wantThink) {
    if (!(await page.evaluate(() => Array.from(document.querySelectorAll('.cdk-overlay-pane [role="menuitem"], .cdk-overlay-pane gem-menu-item')).some((el) => el.getBoundingClientRect().width > 0 && /thinking\s*level/i.test((el.innerText || "").trim())))) && (await openMenu())) await pollItems(1200);
    if (await page.evaluate(() => { const sub = Array.from(document.querySelectorAll('.cdk-overlay-pane [role="menuitem"], .cdk-overlay-pane gem-menu-item')).find((el) => /thinking\s*level/i.test((el.innerText || "").trim())); if (sub) { sub.click(); return true; } return false; })) {
      await page.waitForFunction(() => Boolean(document.querySelector('.submenu-container gem-menu-item[role="menuitemradio"], .cdk-overlay-pane [role="menuitemradio"]')), {}, { timeout: 1200, polling: 60 }).catch(() => {});
      await page.evaluate(({ wants }) => {
        for (const want of wants) for (const el of document.querySelectorAll('.submenu-container gem-menu-item[role="menuitemradio"], .cdk-overlay-pane [role="menuitemradio"], .cdk-overlay-pane [role="radio"], .cdk-overlay-pane button')) {
          const r = el.getBoundingClientRect(), fl = (el.innerText || el.textContent || "").trim().split("\n")[0].trim().toLowerCase();
          if (r.width > 0 && r.height > 0 && !el.disabled && el.getAttribute("aria-disabled") !== "true" && (fl === want || new RegExp("\\b" + want + "\\b").test(fl))) { if (el.getAttribute("aria-checked") !== "true") el.click(); return true; }
        }
        return false;
      }, { wants: thinkCands });
    }
  }
  await page.keyboard.press("Escape").catch(() => {}); await waitOverlayChange(page, false, 600); let postLabel = await readPill();
  if (postLabel && !["auto", "default"].includes(postLabel.toLowerCase()) && pickedName && pickedName !== "default") {
    if (!modelMatchesLabel(postLabel, pickedName) && (await openMenu())) {
      const reItems = await pollItems(1500); if (reItems.length) pickerItemsSeen = reItems.map((it) => it.txt);
      modelSelectAttempts += 1; await clickCand(pickedName); await page.waitForTimeout(200); await page.keyboard.press("Escape").catch(() => {}); await waitOverlayChange(page, false, 600); postLabel = await readPill();
    }
    if (postLabel && !["auto", "default"].includes(postLabel.toLowerCase()) && !modelMatchesLabel(postLabel, pickedName)) {
      const fl = postLabel.split("\n")[0].trim(); if (fl) { pickedName = fl; pickedIdx = 0; for (let i = 0; i < candList.length; i += 1) if (modelMatchesLabel(fl, candList[i])) { pickedIdx = i; pickedName = candList[i]; break; } }
    }
  }
  return { pickedIdx, pickedName, skipped: false, pickerItemsSeen, modelSelectAttempts };
}
async function enableToolMode(page, modeName) {
  if (!modeName) return;
  const pattern = modeName === "create_image" ? "create image|\u751f\u6210\u56fe\u7247" : modeName;
  if (!(await page.evaluate(() => { const b = document.querySelector('button[aria-label*="Upload & tools" i], button[aria-label*="\u4e0a\u4f20\u548c\u5de5\u5177"], button[aria-label*="Tools" i]'); if (!b) return false; b.click(); return true; }))) await page.click('button[aria-label="Upload & tools"]', { label: "Open Upload & tools menu" }).catch(() => {});
  await page.waitForTimeout(500);
  if (!(await page.evaluate(({ pat }) => { const re = new RegExp(pat, "i"); for (const el of document.querySelectorAll('.cdk-overlay-pane button, .cdk-overlay-pane [role="menuitem"], .cdk-overlay-pane [role="option"]')) if (el.getBoundingClientRect().width > 0 && re.test((el.innerText || el.getAttribute("aria-label") || "").trim())) { el.click(); return true; } return false; }, { pat: pattern }))) await page.keyboard.press("Escape").catch(() => {});
  await page.waitForTimeout(400);
}
async function uploadAttachments(page, filePaths, uploadTimeoutS = 30, debugUpload = false, uploadStallFastFailS = 12, uploadKeyPrefix = "ego_", mountErrVerb = "mount") {
  if (!filePaths || !filePaths.length) return;
  const auth0 = await checkAuth(page); if (auth0) throw new Error("AUTH_ERROR:" + auth0);
  let menuClicked = false; const evalFn = (fnSrc, arg) => page.evaluate(({ s, a }) => eval("(" + s + ")")(a), { s: fnSrc, a: arg }), mountErrPrefix = `UPLOAD_ERROR:Could not ${mountErrVerb} compatible`;
  async function ensureUploadInput() {
    let probeInp = await evalFn(SCORE_INPUT_JS_SRC); if (probeInp && probeInp.found) return probeInp;
    await page.evaluate(() => {
      if (window.__agyOrigInputClick) return true; window.__agyOrigInputClick = HTMLInputElement.prototype.click;
      let host = document.getElementById("__agy_detached_upload_host");
      if (!host && document.body) { host = document.createElement("div"); host.id = "__agy_detached_upload_host"; host.style.cssText = "display:none!important;position:fixed;left:-9999px;width:0;height:0;overflow:hidden;"; document.body.appendChild(host); }
      HTMLInputElement.prototype.click = function () { try { if (this && String(this.type || "").toLowerCase() === "file") { if (!this.isConnected && host) { this.setAttribute("data-agy-detached", "1"); host.appendChild(this); } window.__agyCapturedFileInput = this; return; } } catch (_e) {} return window.__agyOrigInputClick.apply(this, arguments); };
      return true;
    });
    try {
      for (let r = 0; r < 2; r += 1) {
        if (r > 0) { await page.keyboard.press("Escape").catch(() => {}); await page.waitForTimeout(200); }
        if (await evalFn(OPEN_MENU_JS_SRC)) { menuClicked = true; await waitOverlayChange(page, true, 1500); probeInp = await evalFn(SCORE_INPUT_JS_SRC); if (probeInp && probeInp.found) break; }
        const dlInp = Date.now() + 2500; let clickedItem = false;
        while (Date.now() < dlInp) {
          if (await evalFn(CLICK_ITEM_JS_SRC)) { menuClicked = true; clickedItem = true; }
          await page.waitForTimeout(180); probeInp = await evalFn(SCORE_INPUT_JS_SRC); if (probeInp && probeInp.found) break;
          if (clickedItem && !(await page.evaluate(() => Array.from(document.querySelectorAll('.cdk-overlay-pane [role="menuitem"], .cdk-overlay-pane button, .cdk-overlay-pane [role="option"]')).some((el) => { const rc = el.getBoundingClientRect(), st = getComputedStyle(el); return rc.width > 0 && rc.height > 0 && st.display !== "none" && st.visibility !== "hidden"; })))) break;
        }
        if (probeInp && probeInp.found) break;
      }
    } finally { await page.evaluate(() => { try { if (window.__agyOrigInputClick) { HTMLInputElement.prototype.click = window.__agyOrigInputClick; delete window.__agyOrigInputClick; } } catch (_e) {} }).catch(() => {}); }
    if (!probeInp || !probeInp.found) throw new Error(`${mountErrPrefix} non-image Gemini file upload input (candidates=${probeInp ? probeInp.count : 0}, menu_clicked=${menuClicked}). The task was not submitted.`);
    return probeInp;
  }
  async function waitUploadChipSettle(expectedSoFar, targetCount, deadlineMs) {
    await page.evaluate(({ fnSrc, previewSelectors, errorSelectors, expected, wantCnt }) => {
      if (window.__agyUpState && typeof window.__agyUpState.cleanup === "function") window.__agyUpState.cleanup();
      const probe = eval("(" + fnSrc + ")"), state = { result: null, notify: null, lastSt: {}, settleTimer: null, heartbeat: null, obs: null, cleanup: () => { if (state.settleTimer) clearTimeout(state.settleTimer); if (state.heartbeat) clearInterval(state.heartbeat); if (state.obs) state.obs.disconnect(); state.settleTimer = state.heartbeat = state.obs = null; } };
      const finish = (ok) => { if (state.result) return; state.result = { settled: ok, state: state.lastSt }; state.cleanup(); if (typeof state.notify === "function") { const cb = state.notify; state.notify = null; cb(state.result); } };
      const check = () => {
        if (state.result) return; const st = probe({ previewSelectors, errorSelectors, expectedNames: expected });
        if (st && typeof st === "object") {
          state.lastSt = st; if (st.authError || st.errorText) { finish(false); return; }
          const cnt = Number(st.count || 0), matched = Number(st.matchedCount || 0), spins = Number(st.visSpins || 0);
          if ((matched >= expected.length || cnt >= wantCnt) && cnt > 0 && spins === 0) { if (!state.settleTimer) state.settleTimer = setTimeout(() => finish(true), 120); }
          else if (state.settleTimer) { clearTimeout(state.settleTimer); state.settleTimer = null; }
        }
      };
      state.obs = new MutationObserver(check); state.obs.observe(document.body, { childList: true, subtree: true, attributes: true });
      state.heartbeat = setInterval(check, 200); window.__agyUpState = state; check();
    }, { fnSrc: PROBE_UPLOAD_JS_SRC, previewSelectors: UPLOAD_PREVIEW_SELECTORS, errorSelectors: UPLOAD_ERROR_SELECTORS, expected: expectedSoFar, wantCnt: targetCount });
    let lastRes = { settled: false, state: {} }, lastGrowth = Date.now(), prevC = -1, prevM = -1, stalled = false;
    const stallMs = Math.max(500, Number(uploadStallFastFailS || 12) * 1000), totalMs = Math.max(5000, Number(uploadTimeoutS || 30) * 1000);
    while (Date.now() < deadlineMs) {
      const remTotal = Math.max(100, deadlineMs - Date.now()), remStall = stallMs < totalMs ? Math.max(100, lastGrowth + stallMs - Date.now()) : remTotal;
      const step = await waitWindowSlice(page, "__agyUpState", Math.min(8000, remTotal, remStall), { settled: false, state: {} });
      if (step && step.state) { lastRes.state = step.state; const cN = Number(step.state.count || 0), mN = Number(step.state.matchedCount || 0); if (cN > prevC || mN > prevM) { prevC = cN; prevM = mN; lastGrowth = Date.now(); } }
      if (step && !step.pending) { lastRes = step; break; }
      const sn = lastRes.state || {}; if (!(Number(sn.matchedCount || 0) >= expectedSoFar.length || Number(sn.count || 0) >= targetCount) && stallMs < totalMs && Date.now() - lastGrowth >= stallMs) { stalled = true; break; }
    }
    await page.evaluate(() => { if (window.__agyUpState && typeof window.__agyUpState.cleanup === "function") window.__agyUpState.cleanup(); window.__agyUpState = null; }).catch(() => {});
    const st = lastRes.state || {}; if (st.authError) throw new Error("AUTH_ERROR:" + st.authError); if (st.errorText) throw new Error("UPLOAD_ERROR:Gemini attachment upload failed: " + st.errorText);
    return { settled: Boolean(lastRes.settled), stalled, state: st };
  }
  async function tryDropzoneAndPaste(fileIdx, fp, expectedSoFar, baselineCount) {
    if (!ENABLE_DROPZONE_UPLOAD) return { ok: false, info: { skipped: "disabled" } };
    let fileSize = 0; try { fileSize = fs.statSync(fp).size; } catch (e) { return { ok: false, info: { skipped: "stat_error:" + String(e) } }; }
    if (fileSize > DROPZONE_MAX_BYTES) return { ok: false, info: { skipped: "oversize", size: fileSize } };
    const b64Full = fs.readFileSync(fp).toString("base64"), displayName = path.basename(String(fp)), ext = path.extname(displayName).toLowerCase();
    const mimeType = ({ ".txt": "text/plain", ".md": "text/markdown", ".json": "application/json", ".py": "text/x-python", ".js": "application/javascript", ".ts": "text/plain", ".csv": "text/csv", ".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp" })[ext] || "text/plain";
    const uploadKey = uploadKeyPrefix + fileIdx + "_" + displayName, probeOnce = () => evalFn(PROBE_UPLOAD_JS_SRC, { previewSelectors: UPLOAD_PREVIEW_SELECTORS, errorSelectors: UPLOAD_ERROR_SELECTORS, expectedNames: expectedSoFar });
    const preSt = await probeOnce(), effBaseline = Math.max(baselineCount, Number((preSt && typeof preSt === "object" && preSt.count) || 0)), dzCall = (m, args) => page.evaluate(({ fnSrc, m, args }) => eval("(" + fnSrc + ")")()[m](...args), { fnSrc: DROPZONE_JS_SRC, m, args });
    const pollDz = async (budgetMs) => {
      const dl = Date.now() + budgetMs; let lastSt = {};
      while (Date.now() <= dl) {
        const st = await probeOnce(); if (st && typeof st === "object") { lastSt = st; if (st.authError) throw new Error("AUTH_ERROR:" + st.authError); if (st.errorText) throw new Error("UPLOAD_ERROR:Gemini attachment upload failed: " + st.errorText); if (Number(st.count || 0) > effBaseline && Number(st.visSpins || 0) === 0) return { settled: true, state: st }; }
        await page.waitForTimeout(150);
      }
      return { settled: false, state: lastSt };
    };
    try {
      for (let off = 0; off === 0 || off < b64Full.length; off += DROPZONE_CHUNK_B64_CHARS) await dzCall("appendChunk", [uploadKey, b64Full.slice(off, off + DROPZONE_CHUNK_B64_CHARS), off === 0]);
      const dropRes = await dzCall("dispatchDrop", [uploadKey, displayName, mimeType]); if (dropRes && dropRes.ok) { const ds = await pollDz(2000); if (ds.settled) return { ok: true, state: ds.state }; }
      const pasteRes = await dzCall("dispatchPaste", [uploadKey, displayName, mimeType]); if (pasteRes && pasteRes.ok) { const ps = await pollDz(1500); if (ps.settled) return { ok: true, state: ps.state }; }
      return { ok: false, info: { drop: dropRes, paste: pasteRes } };
    } finally { await dzCall("clearCache", [uploadKey]).catch(() => {}); }
  }
  const throwChipTimeout = (probe, res, fileLabel, batchMode) => {
    const diag = [`path=${res.state.urlPath || "/"}`, `accept=${JSON.stringify((probe && probe.selectedAccept) || "")}`, `multiple=${batchMode ? "true" : Boolean(probe && probe.selectedMultiple)}`, `file_index=${fileLabel}`, `candidates=${(probe && probe.count) || 0}`, `menu_clicked=${menuClicked}`, `preview_count=${res.state.count || 0}`, `spinner_count=${res.state.visSpins || 0}`];
    if (debugUpload && res.state.errorText) diag.push(`alert=${JSON.stringify(res.state.errorText)}`);
    throw new Error(`UPLOAD_ERROR:${res.stalled ? "upload_stall: " : ""}Timed out waiting for uploader-file-preview chip to settle (${diag.join(", ")}). The task was not submitted.`);
  };
  const allExpected = filePaths.map((p) => path.basename(String(p))); let settledCount = 0, firstProbe = null, firstHandledByDz = false;
  try { firstProbe = await ensureUploadInput(); }
  catch (errFirst) {
    const msgFirst = String(errFirst && errFirst.message ? errFirst.message : errFirst); if (!msgFirst.startsWith(mountErrPrefix)) throw errFirst;
    const dz0 = await tryDropzoneAndPaste(0, filePaths[0], allExpected.slice(0, 1), 0); if (!dz0.ok) throw new Error(msgFirst + " [dropzone=" + JSON.stringify(dz0.info || {}) + "]");
    settledCount = Number((dz0.state && dz0.state.count) || 1); firstHandledByDz = true;
  }
  const budgetMs = Math.max(5, Number(uploadTimeoutS) || 30) * 1000;
  if (filePaths.length > 1 && firstProbe && firstProbe.selectedMultiple) {
    await page.setInputFiles('input[type="file"][data-agy-idx="0"]', filePaths); await page.keyboard.press("Escape").catch(() => {});
    const res = await waitUploadChipSettle(allExpected, allExpected.length, Date.now() + budgetMs); if (!res.settled) throwChipTimeout(firstProbe, res, `batch/${filePaths.length}`, true); return;
  }
  for (let fileIdx = firstHandledByDz ? 1 : 0; fileIdx < filePaths.length; fileIdx += 1) {
    const expectedSoFar = allExpected.slice(0, fileIdx + 1); let probeInp = (fileIdx === 0 && firstProbe) ? firstProbe : null;
    if (!probeInp) {
      try { probeInp = await ensureUploadInput(); }
      catch (errStep) {
        const msgStep = String(errStep && errStep.message ? errStep.message : errStep); if (!msgStep.startsWith(mountErrPrefix)) throw errStep;
        const dzStep = await tryDropzoneAndPaste(fileIdx, filePaths[fileIdx], expectedSoFar, settledCount); if (!dzStep.ok) throw new Error(msgStep + " [dropzone=" + JSON.stringify(dzStep.info || {}) + "]");
        settledCount = Number((dzStep.state && dzStep.state.count) || Math.max(settledCount + 1, fileIdx + 1)); continue;
      }
    }
    await page.setInputFiles('input[type="file"][data-agy-idx="0"]', [filePaths[fileIdx]]); await page.keyboard.press("Escape").catch(() => {});
    const targetCount = Math.max(settledCount + 1, fileIdx + 1), res = await waitUploadChipSettle(expectedSoFar, targetCount, Date.now() + budgetMs);
    if (!res.settled) throwChipTimeout(probeInp, res, `${fileIdx + 1}/${filePaths.length}`, false); settledCount = Number(res.state.count || targetCount);
  }
}
async function insertAndSend(page, text) {
  const canary = "<!-- AGY_EOF_" + Math.random().toString(16).slice(2, 10) + Date.now().toString(16).slice(-4) + " -->";
  const payload = text ? (String(text).trimEnd().endsWith(canary) ? String(text) : String(text) + "\n\n" + canary) : canary;
  const insRes = await page.evaluate(({ fnSrc, selectors, txt }) => eval("(" + fnSrc + ")")({ selectors, text: txt }), { fnSrc: INSERT_JS_SRC, selectors: EDITOR_SELECTORS, txt: payload });
  if (!insRes || !insRes.ok || !String(insRes.text || "").trimEnd().endsWith(canary)) {
    await page.evaluate(({ selectors }) => { for (const s of ["rich-textarea .ql-editor", ".ql-editor"].concat(selectors || [])) { const el = document.querySelector(s); if (el) { el.focus(); if (el.tagName && el.tagName.toLowerCase() === "textarea") el.value = ""; else el.textContent = ""; break; } } }, { selectors: EDITOR_SELECTORS }).catch(() => {});
    const encoder = new TextEncoder(); let chunk = "", chunkBytes = 0;
    for (const ch of payload) { const cb = encoder.encode(ch).length; if (chunk && chunkBytes + cb > 16384) { await page.keyboard.insertText(chunk); chunk = ch; chunkBytes = cb; } else { chunk += ch; chunkBytes += cb; } }
    if (chunk) await page.keyboard.insertText(chunk);
    const readBack = await page.evaluate(({ selectors }) => { for (const s of ["rich-textarea .ql-editor", ".ql-editor"].concat(selectors || [])) { const el = document.querySelector(s); if (el) return (el.tagName && el.tagName.toLowerCase() === "textarea") ? (el.value || "") : (el.innerText !== undefined ? el.innerText : (el.textContent || "")); } return ""; }, { selectors: EDITOR_SELECTORS });
    if (!String(readBack || "").trimEnd().endsWith(canary)) throw new Error("Prompt injection truncated or missing EOF canary (" + canary + "); refusing to click Send.");
  }
  await page.waitForFunction(({ domSrc }) => Boolean(eval("(" + domSrc + ")")().findSendButton()), { domSrc: COMPOSER_DOM_JS_SRC }, { timeout: 800, polling: 30 }).catch(() => {});
  const initialCount = await page.evaluate(() => document.querySelectorAll("model-response").length);
  await page.evaluate(({ fnSrc, selectors }) => eval("(" + fnSrc + ")")({ selectors }), { fnSrc: TAG_BASELINE_TURNS_JS_SRC, selectors: RESPONSE_SELECTORS }).catch(() => {});
  if (!(await page.evaluate(({ domSrc }) => eval("(" + domSrc + ")")().clickSendButton(), { domSrc: COMPOSER_DOM_JS_SRC }))) {
    if (await page.evaluate(({ domSrc }) => eval("(" + domSrc + ")")().canDispatchEnter(), { domSrc: COMPOSER_DOM_JS_SRC })) await page.keyboard.press("Enter");
  }
  return initialCount;
}
async function saveGeneratedAssets(page, minIndex, outDir) {
  if (!outDir) return [];
  const imgs = await page.evaluate(({ idx }) => {
    const nodes = document.querySelectorAll("model-response"), found = [], seen = new Set(); if (!nodes || nodes.length <= idx) return [];
    for (const img of nodes[nodes.length - 1].querySelectorAll("img")) { const src = img.currentSrc || img.src || ""; if (!src || seen.has(src)) continue; const w = img.naturalWidth || img.getBoundingClientRect().width || 0, h = img.naturalHeight || img.getBoundingClientRect().height || 0; if (w >= 150 && h >= 100) { seen.add(src); found.push({ src, alt: img.alt || "", w, h }); } }
    return found;
  }, { idx: minIndex });
  if (!imgs.length) return []; fs.mkdirSync(outDir, { recursive: true });
  const saved = [], writeB64 = (dest, b64) => { fs.writeFileSync(dest, Buffer.from(b64, "base64")); return fs.existsSync(dest) && fs.statSync(dest).size > 200; };
  for (let i = 0; i < imgs.length; i += 1) {
    const item = imgs[i], dest = path.join(outDir, `gemini_asset_${String(i + 1).padStart(2, "0")}${item.src.startsWith("data:image/jpeg") ? ".jpg" : (item.src.startsWith("data:image/webp") ? ".webp" : ".png")}`);
    try {
      if (item.src.startsWith("data:image/")) { fs.writeFileSync(dest, Buffer.from(item.src.split(",")[1] || "", "base64")); saved.push(dest); continue; }
      let fetched = false;
      if (!item.src.startsWith("blob:")) try { const resp = await page.fetch(item.src, { saveAs: dest, timeout: 25000 }); if (resp && resp.ok && fs.existsSync(dest) && fs.statSync(dest).size > 200) { saved.push(dest); fetched = true; } } catch (_e) {}
      if (!fetched && item.src.startsWith("blob:")) try { const cUrl = await page.evaluate(({ imgUrl }) => { const im = Array.from(document.querySelectorAll("model-response img")).find((x) => (x.currentSrc || x.src || "") === imgUrl); if (!im || !im.naturalWidth || !im.naturalHeight) return ""; const c = document.createElement("canvas"); c.width = im.naturalWidth; c.height = im.naturalHeight; c.getContext("2d").drawImage(im, 0, 0); return c.toDataURL("image/png"); }, { imgUrl: item.src }); if (cUrl && cUrl.includes(",") && writeB64(dest, cUrl.split(",")[1])) { saved.push(dest); fetched = true; } } catch (_eC) {}
      if (!fetched && i === 0) try { if (await page.evaluate(() => Boolean(document.querySelector('model-response button[aria-label="Download full size image"]')))) { const dlP = page.waitForEvent("download", { timeout: 20000 }); await page.click('model-response button[aria-label="Download full size image"]', { label: "Download full size generated image" }); await (await dlP).saveAs(dest); if (fs.existsSync(dest) && fs.statSync(dest).size > 200) { saved.push(dest); fetched = true; } } } catch (_eD) {}
      if (!fetched) { const dataUrl = await page.evaluate(async ({ imgUrl }) => { try { const r = await fetch(imgUrl, imgUrl.startsWith("blob:") ? {} : { credentials: "include" }); if (!r.ok) return ""; const blob = await r.blob(); return await new Promise((resolve) => { const fr = new FileReader(); fr.onloadend = () => resolve(typeof fr.result === "string" ? fr.result : ""); fr.readAsDataURL(blob); }); } catch (_e) { return ""; } }, { imgUrl: item.src }); if (dataUrl && dataUrl.includes(",") && writeB64(dest, dataUrl.split(",")[1])) saved.push(dest); }
    } catch (_err) {}
  }
  return saved;
}
async function waitResponseEventDriven(page, initialCount, tid, deadline, firstTokenDeadline, hasFallback, toolMode, timeoutS = 240, enableGrace = true) {
  await page.evaluate(({ minIdx, tid: taskId, firstTokRemainingMs, canFallback, tMode, settleJsSrc, domJsSrc, findTurnJsSrc }) => {
    if (window.__agyWaitState && typeof window.__agyWaitState.cleanup === "function") window.__agyWaitState.cleanup();
    const settleMod = eval("(" + settleJsSrc + ")")(), domMod = eval("(" + domJsSrc + ")")(), findTurnFn = eval("(" + findTurnJsSrc + ")");
    const tracker = settleMod.createStreamSettleTracker({ baselineCount: minIdx, minStableHits: 3, minStableSpanMs: 2000 }), headerRe = new RegExp("(?:^|\\n)(?:#\\s*)?Result:\\s*" + taskId.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "(?:\\s|\\n|$)"), firstTokElapsedDeadline = Date.now() + Math.max(5000, firstTokRemainingMs);
    const state = { result: null, notify: null, lastSig: "", lastLen: 0, lastImgCnt: 0, lastGrowthAt: 0, graceEntered: false, graceStopGoneAt: 0, lastChangedAt: Date.now(), lastProbe: {}, debounceTimer: null, heartbeat: null, obs: null, obsRoot: null, sample: null, cleanup: () => { if (state.debounceTimer) clearTimeout(state.debounceTimer); if (state.heartbeat) clearInterval(state.heartbeat); if (state.obs) state.obs.disconnect(); state.debounceTimer = state.heartbeat = state.obs = state.obsRoot = null; } };
    const sample = () => {
      const nodes = document.querySelectorAll("model-response"), stopActive = Boolean(domMod.isStopActive());
      const hasSpinner = Array.from(document.querySelectorAll('[role="progressbar"], .loading-indicator, mat-spinner')).some((sp) => { const r = sp.getBoundingClientRect(), s = getComputedStyle(sp); return r.width > 0 && r.height > 0 && s.display !== "none" && s.visibility !== "hidden"; });
      const activeTurn = findTurnFn({ selectors: ["model-response"] }), hasTaggedTurn = Boolean(activeTurn && activeTurn.found && activeTurn.mode !== "no_baseline");
      const latest = hasTaggedTurn ? nodes[activeTurn.index] : (nodes.length > minIdx ? nodes[nodes.length - 1] : null), activeIdx = latest ? (hasTaggedTurn ? activeTurn.index : (nodes.length - 1)) : -1, effCount = latest ? Math.max(nodes.length, minIdx + 1) : nodes.length;
      let err = false, len = 0, imgCnt = 0, svgCnt = 0, sig = "", unclosedFence = false, hasHeader = false, hasActions = false;
      if (latest) {
        const text = settleMod.extractCleanResponseText(latest), t = (latest.innerText || latest.textContent || "").trim(), low = t.toLowerCase();
        len = text.length; unclosedFence = settleMod.hasUnclosedCodeFence(text);
        imgCnt = Array.from(latest.querySelectorAll("img")).filter((im) => (im.naturalWidth || 0) >= 150).length;
        svgCnt = Array.from(latest.querySelectorAll("svg[viewBox]")).filter((sv) => !sv.closest("button, mat-icon, model-thoughts, .thoughts-container")).length;
        sig = len + ":" + imgCnt + ":" + svgCnt + ":" + text.slice(0, 64) + ":" + text.slice(-80);
        hasHeader = text.includes("# Result: " + taskId) || headerRe.test(text);
        hasActions = Array.from(latest.querySelectorAll('button[aria-label*="Copy" i], button[aria-label*="\u590d\u5236"], button[data-test-id="copy-button"], message-actions button, .response-footer button')).some((b) => { const r = b.getBoundingClientRect(), s = getComputedStyle(b); return r.width > 0 && r.height > 0 && s.display !== "none" && s.visibility !== "hidden"; });
        if (t.length < 280 && (low.includes("sorry, something went wrong") || low.includes("something went wrong") || low.includes("i encountered an error doing what you asked") || low.includes("could you try again") || low.includes("i'm having a hard time fulfilling your request"))) err = true;
      }
      for (const a of document.querySelectorAll('[role="alert"], .error-message')) { const r = a.getBoundingClientRect(), at = (a.innerText || "").toLowerCase(); if (r.width > 0 && at.length < 280 && (at.includes("something went wrong") || at.includes("encountered an error") || at.includes("hard time fulfilling"))) err = true; }
      return { count: effCount, activeIdx, stopActive, err, len, imgCnt, svgCnt, sig, unclosedFence, hasHeader, hasSpinner, hasActions };
    };
    state.sample = sample;
    const finish = (p) => { if (state.result) return; state.result = p; state.cleanup(); if (typeof state.notify === "function") { const cb = state.notify; state.notify = null; cb(p); } };
    const attachObs = () => { if (state.obs) state.obs.disconnect(); if (!state.obsRoot || !state.obsRoot.isConnected) state.obsRoot = document.querySelector(".conversation-container, infinite-scroller, main") || document.body; if (state.obsRoot) { state.obs = new MutationObserver(schedule); state.obs.observe(state.obsRoot, { childList: true, subtree: true, characterData: true, attributes: false }); } };
    const evaluateNow = () => {
      if (state.result) return; if (!state.obsRoot || !state.obsRoot.isConnected) attachObs();
      const p = sample(); state.lastProbe = p; const now = Date.now();
      if (p.err) { finish({ status: "upstream_error", probe: p }); return; }
      if (p.sig !== state.lastSig) { state.lastSig = p.sig; state.lastChangedAt = now; }
      const quietMs = now - state.lastChangedAt, snap = tracker.update({ count: p.count, stopActive: p.stopActive, hasSpinner: p.hasSpinner, imgCnt: p.imgCnt, svgCnt: p.svgCnt, len: p.len, sig: p.sig, unclosedFence: p.unclosedFence, now, requireImg: tMode === "create_image" });
      state.lastLen = tracker.maxLen; state.lastImgCnt = tracker.maxImgCnt; state.lastGrowthAt = tracker.lastGrowthAt; state.graceEntered = tracker.graceEntered; state.graceStopGoneAt = tracker.graceStopGoneAt;
      if (canFallback && p.count <= minIdx && now >= firstTokElapsedDeadline) { finish({ status: "first_token_stall", probe: p }); return; }
      if (snap.settled) { finish({ status: "done", reason: p.hasActions ? "action_bar" : "stream_settle", quiescenceRecovered: false, possibleTruncation: Boolean(snap.possibleTruncation), stallRecovered: Number(snap.stallRecovered || 0), probe: p }); return; }
      if (p.count > minIdx && !p.hasSpinner && snap.hasContent && (p.hasHeader || p.len >= 80) && quietMs >= (p.hasHeader ? 5000 : 10000)) finish({ status: "done", reason: "quiescence", quiescenceRecovered: true, possibleTruncation: Boolean(tracker.possibleTruncation), stallRecovered: Number(tracker.stallRecovered || 0), probe: p });
    };
    const schedule = () => { if (!state.result) { if (state.debounceTimer) clearTimeout(state.debounceTimer); state.debounceTimer = setTimeout(evaluateNow, 100); } };
    attachObs(); state.heartbeat = setInterval(evaluateNow, 250); window.__agyWaitState = state; evaluateNow();
  }, { minIdx: initialCount, tid, firstTokRemainingMs: Math.max(1000, firstTokenDeadline - Date.now()), canFallback: hasFallback, tMode: toolMode, settleJsSrc: STREAM_SETTLE_JS_SRC, domJsSrc: COMPOSER_DOM_JS_SRC, findTurnJsSrc: FIND_ACTIVE_TURN_JS_SRC });

  let graceCapMs = 0, graceEligible = false;
  if (enableGrace) {
    const envG = typeof process !== "undefined" && process.env && process.env.AGY_BRIDGE_STREAM_GRACE_SECONDS ? String(process.env.AGY_BRIDGE_STREAM_GRACE_SECONDS).trim() : "";
    graceCapMs = Math.min(360, Math.max(120, timeoutS)) * 1000;
    if (envG && Number.isFinite(Number(envG)) && Number(envG) >= 0) graceCapMs = Math.min(720, Math.floor(Number(envG))) * 1000;
    const fg = typeof process !== "undefined" && process.env && process.env.AGY_BRIDGE_FORCE_STREAM_GRACE ? String(process.env.AGY_BRIDGE_FORCE_STREAM_GRACE).trim().toLowerCase() : "";
    graceEligible = timeoutS >= 30 || ["1", "true", "yes", "on"].includes(fg); if (!graceEligible) graceCapMs = 0;
  }
  const hardDeadline = deadline + graceCapMs, streamIdleMs = 60000; let waitRes = null, effectiveDeadline = deadline;
  while (Date.now() < effectiveDeadline) {
    const sliceMs = Math.min(8000, enableGrace ? Math.max(50, effectiveDeadline - Date.now()) : Math.max(400, effectiveDeadline - Date.now()));
    const step = await waitWindowSlice(page, "__agyWaitState", sliceMs, { status: "timeout", probe: {} });
    if (step && !step.pending) { waitRes = step; break; }
    if (enableGrace && Date.now() >= deadline && graceEligible && graceCapMs > 0 && Date.now() < hardDeadline) {
      const now = Date.now(), p = (step && step.probe) || {}, lg = Number((step && step.lastGrowthAt) || 0), hasContent = toolMode === "create_image" ? Number(p.imgCnt || 0) > 0 : Number(p.len || 0) > 0 || Number(p.imgCnt || 0) > 0, settling = Boolean(step && step.graceEntered) && (!step.graceStopGoneAt || now - step.graceStopGoneAt <= 15000);
      if (hasContent && lg > 0 && now - lg <= streamIdleMs && (Boolean((step && step.stopActive) || p.stopActive) || Boolean((step && step.hasSpinner) || p.hasSpinner) || settling)) effectiveDeadline = Math.min(hardDeadline, now + 8000);
    }
  }
  if (!waitRes) waitRes = await page.evaluate(() => {
    const s = window.__agyWaitState; if (s && s.result) return s.result;
    const p = s && typeof s.sample === "function" ? s.sample() : {}, quietMs = s ? Date.now() - s.lastChangedAt : 0;
    if (s && p.count > 0 && p.hasHeader && !p.stopActive && !p.hasSpinner && quietMs >= 3000) return { status: "done", reason: "deadline_header_quiescent", quiescenceRecovered: true, probe: p };
    return { status: p.stopActive ? "mid_stream_timeout" : "timeout", probe: p };
  }).catch(() => ({ status: "timeout", probe: {} }));
  await page.evaluate(() => { if (window.__agyWaitState && typeof window.__agyWaitState.cleanup === "function") window.__agyWaitState.cleanup(); window.__agyWaitState = null; }).catch(() => {});
  return waitRes || { status: "timeout", probe: {} };
}
"""


def _build_ego_shared_js_defs() -> str:
    """Emit shared JS source constants and selector tables for Ego Node.js runners."""
    return "\n".join(f"const {k} = {v};" for k, v in _shared_js_const_pairs(js_mode=True))


def _build_ego_browser_relay_script(
    *,
    task_id: str,
    task_text: str,
    attachments: Sequence[str],
    assets_out_dir: str,
    gemini_url: str,
    candidates: List[str],
    thinking: str,
    timeout: int,
    tool_mode: str = "",
    upload_timeout: float = 30.0,
    debug_upload: bool = False,
    upload_stall_fast_fail_s: Optional[float] = None,
) -> str:
    cfg_defs = "\n".join([
        'const fs = await import("node:fs"); const path = await import("node:path");',
        f"const GEMINI_URL = {json.dumps(gemini_url)}, TASK_ID = {json.dumps(task_id)}, TASK_TEXT = {json.dumps(task_text)}, ATTACHMENTS = {json.dumps(list(attachments))};",
        f"const ASSETS_OUT_DIR = {json.dumps(assets_out_dir)}, CANDIDATES = {json.dumps(candidates)}, THINKING = {json.dumps(thinking)}, TOOL_MODE = {json.dumps(tool_mode or '')};",
        f"const TIMEOUT_S = {int(max(15, int(timeout)))}, UPLOAD_TIMEOUT_S = {float(max(5.0, float(upload_timeout)))}, UPLOAD_STALL_FAST_FAIL_S = {float(resolve_upload_stall_fast_fail_seconds(upload_stall_fast_fail_s))}, DEBUG_UPLOAD = {'true' if debug_upload else 'false'};",
        'const RESULT_PREFIX = "AGY_RELAY_RESULT_JSON:";',
        _build_ego_shared_js_defs(),
        _EGO_GEMINI_CORE_JS,
    ])
    runner = r"""
function emit(payload) { console.log(RESULT_PREFIX + JSON.stringify(payload)); }
const started = Date.now(); let task = null;
try {
  task = await taskSpace("agy-bridge relay " + TASK_ID);
  const tOpenEnd = Date.now(), page = task.page("p1"), tGotoStart = Date.now();
  await gotoGemini(page, GEMINI_URL);
  const tGotoEnd = Date.now(), r0 = await waitReady(page, 45000), tReadyEnd = Date.now();
  if (!r0.ok) emit({ ok: false, auth_error: ["redirect:", "auth_gate:", "signin_required"].some((k) => r0.reason.includes(k)), error: r0.reason });
  else {
    let idx = 0, finalResult = null, lastErr = "", cachedState = null;
    while (idx < CANDIDATES.length) {
      if (idx > 0) {
        await gotoGemini(page, GEMINI_URL); const rNext = await waitReady(page, 45000);
        if (!rNext.ok) { emit({ ok: false, auth_error: ["redirect:", "auth_gate:", "signin_required"].some((k) => rNext.reason.includes(k)), error: rNext.reason }); finalResult = null; break; }
        cachedState = null;
      }
      const tModelStart = Date.now(), { pickedIdx, pickedName, skipped, pickerItemsSeen, modelSelectAttempts } = await selectModel(page, CANDIDATES.slice(idx), THINKING, cachedState), tModelEnd = Date.now();
      cachedState = { model: pickedName, thinking: THINKING };
      const actualIdx = idx + pickedIdx, fallbackUsed = actualIdx > 0 || pickedName.toLowerCase() !== CANDIDATES[0].toLowerCase();
      if (TOOL_MODE) await enableToolMode(page, TOOL_MODE);
      const tUploadStart = Date.now(); if (ATTACHMENTS.length) await uploadAttachments(page, ATTACHMENTS, UPLOAD_TIMEOUT_S, DEBUG_UPLOAD, UPLOAD_STALL_FAST_FAIL_S, "ego_", "mount");
      const tUploadEnd = Date.now(), initialCount = await insertAndSend(page, TASK_TEXT);
      await page.evaluate(({ minIdx, tid }) => ({ minIdx, tid }), { minIdx: initialCount, tid: TASK_ID }).catch(() => {});
      const tSendEnd = Date.now(), attemptStart = Date.now(), deadline = attemptStart + TIMEOUT_S * 1000, hasFallback = actualIdx + 1 < CANDIDATES.length;
      const isSlowTier = /xhigh/i.test(THINKING || "") || /neon/i.test(pickedName || CANDIDATES[0] || "");
      const firstTokenLimitMs = isSlowTier ? Math.max(150000, Math.floor(TIMEOUT_S * 600)) : Math.min(60000, Math.floor(TIMEOUT_S * 450));
      const waitOut = await waitResponseEventDriven(page, initialCount, TASK_ID, deadline, attemptStart + firstTokenLimitMs, hasFallback, TOOL_MODE, TIMEOUT_S, true), tLlmEnd = Date.now();
      if (waitOut.status === "upstream_error" || waitOut.status === "first_token_stall") {
        if (waitOut.status === "first_token_stall") { await page.evaluate(({ domSrc }) => eval("(" + domSrc + ")")().clickStopButton(), { domSrc: COMPOSER_DOM_JS_SRC }); lastErr = "First-token stall on model " + pickedName + ", cascading to fallback"; }
        else lastErr = "Upstream Gemini error on model " + pickedName;
        idx = actualIdx + 1; continue;
      }
      if (waitOut.status === "mid_stream_timeout" || waitOut.status === "timeout") {
        let partialMd = "", chatUrl = "";
        try { partialMd = await page.evaluate(({ fnSrc, selectors, minIdx }) => (eval("(" + fnSrc + ")")({ selectors, minIndex: minIdx }) || "").trim(), { fnSrc: EXTRACT_JS_SRC, selectors: RESPONSE_SELECTORS, minIdx: initialCount }); } catch (_e) {}
        try { chatUrl = await Promise.resolve(page.url()).catch(() => ""); } catch (_e) {}
        const errPrefix = waitOut.status === "mid_stream_timeout" ? `Timed out mid-stream while Gemini was still generating (${TASK_ID}). ` : (partialMd ? `Timed out before Gemini response settled (${TASK_ID}). ` : `Timed out waiting for Gemini response via ego-browser (${TASK_ID}). `);
        emit({ ok: false, auth_error: false, timeout_error: true, partial_md: partialMd, partial_chars: partialMd.length, chat_url: chatUrl, error: `${errPrefix}Retry with --timeout __RETRY_TIMEOUT_S__; chat_url=${chatUrl || "<unavailable>"}. If Web Gemini finished in Chrome, recover without rerunning via \`agy-bridge pull-doc --task-id ${TASK_ID} --latest --collect\` or Copy + \`agy-bridge submit --task-id ${TASK_ID} --clipboard && agy-bridge collect --task-id ${TASK_ID}\`.` });
        finalResult = null; break;
      }
      const extractMinIdx = (waitOut.probe && typeof waitOut.probe.activeIdx === "number" && waitOut.probe.activeIdx >= 0) ? waitOut.probe.activeIdx : initialCount, tExtractStart = Date.now();
      const resultMd = await page.evaluate(({ fnSrc, selectors, minIdx }) => (eval("(" + fnSrc + ")")({ selectors, minIndex: minIdx }) || "").trim(), { fnSrc: EXTRACT_JS_SRC, selectors: RESPONSE_SELECTORS, minIdx: extractMinIdx });
      const savedAssets = await saveGeneratedAssets(page, extractMinIdx, ASSETS_OUT_DIR), tExtractEnd = Date.now();
      if (!resultMd && !savedAssets.length) {
        let chatUrl = ""; try { chatUrl = await Promise.resolve(page.url()).catch(() => ""); } catch (_e) {}
        emit({ ok: false, auth_error: false, timeout_error: true, partial_md: "", partial_chars: 0, chat_url: chatUrl, error: `Timed out waiting for Gemini response via ego-browser (${TASK_ID}). Retry with --timeout __RETRY_TIMEOUT_S__; chat_url=${chatUrl || "<unavailable>"}. Recover via \`agy-bridge pull-doc --task-id ${TASK_ID} --latest --collect\` or \`agy-bridge submit --task-id ${TASK_ID} --clipboard && agy-bridge collect --task-id ${TASK_ID}\`.` });
        finalResult = null; break;
      }
      finalResult = {
        ok: true, result_md: resultMd || ("# Result: " + TASK_ID + "\n\nGenerated " + savedAssets.length + " visual asset(s).\n"),
        selected_model: pickedName, fallback_used: fallbackUsed, model_skipped: Boolean(skipped),
        wait_reason: String(waitOut.reason || ""), recovered_on_quiescence: Boolean(waitOut.quiescenceRecovered),
        possible_truncation: Boolean(waitOut.possibleTruncation), stall_recovered: Number(waitOut.stallRecovered || 0),
        latency_s: Math.round(((Date.now() - started) / 1000) * 1000) / 1000,
        timing_ms: { task_open_ms: tOpenEnd - started, goto_ms: tGotoEnd - tGotoStart, ready_ms: tReadyEnd - tGotoEnd, model_ms: tModelEnd - tModelStart, upload_ms: tUploadEnd - tUploadStart, send_ms: tSendEnd - tUploadEnd, llm_and_wait_ms: tLlmEnd - attemptStart, extract_ms: tExtractEnd - tExtractStart, total_ms: tExtractEnd - started },
        saved_assets: savedAssets, chat_url: await page.url(),
      };
      if (Array.isArray(pickerItemsSeen) && pickerItemsSeen.length) finalResult.picker_items_seen = pickerItemsSeen;
      if (typeof modelSelectAttempts === "number" && modelSelectAttempts > 0) finalResult.model_select_attempts = modelSelectAttempts;
      break;
    }
    if (finalResult !== null) emit(finalResult);
    else if (lastErr && idx >= CANDIDATES.length) emit({ ok: false, auth_error: false, error: lastErr });
  }
} catch (err) {
  const msg = String(err && err.message ? err.message : err);
  if (msg.startsWith("AUTH_ERROR:")) emit({ ok: false, auth_error: true, upload_error: false, error: msg.slice("AUTH_ERROR:".length) });
  else if (msg.startsWith("UPLOAD_ERROR:")) emit({ ok: false, auth_error: false, upload_error: true, error: msg.slice("UPLOAD_ERROR:".length) });
  else emit({ ok: false, auth_error: false, upload_error: false, error: msg });
} finally {
  if (task) { try { await task.finish({ keep: [] }); } catch (_e) {} }
}
""".replace("__RETRY_TIMEOUT_S__", str(suggested_retry_timeout(timeout)))
    return cfg_defs + runner


def relay_via_ego_browser(
    task_id: str,
    task_text: str,
    *,
    snapshot_path: Optional[Path] = None,
    extra_attachments: Sequence[Path] = (),
    assets_out_dir: Optional[Path] = None,
    gemini_url: str = DEFAULT_GEMINI_URL,
    model: str = "4 Neon",
    thinking: str = "High",
    timeout: int = 240,
    tool_mode: str = "",
    upload_timeout: float = 30.0,
    debug_upload: bool = False,
    upload_stall_fast_fail_s: Optional[float] = None,
) -> Dict[str, Any]:
    """Relay task_text + optional sanitized attachments via ego-browser (ego-lite) Node.js runtime."""
    if (ego_bin := _resolve_ego_browser_bin()) is None:
        raise WebRelayError("ego-browser binary is not installed or executable; check PATH or AGY_BRIDGE_EGO_BROWSER")
    target_url = (gemini_url or "").strip() or DEFAULT_GEMINI_URL
    with _stage_relay_attachments("agy_ego_upload_", snapshot_path, extra_attachments) as (specs, attach_chars):
        attachments = [str(s["upload_path"]) for s in specs]
        candidates = _build_harness_model_candidates(model)
        script_kwargs: Dict[str, Any] = {
            "task_id": task_id, "task_text": task_text, "attachments": attachments,
            "assets_out_dir": str(Path(assets_out_dir).expanduser().resolve()) if assets_out_dir is not None else "",
            "gemini_url": target_url, "candidates": candidates, "thinking": thinking, "timeout": timeout,
            "tool_mode": tool_mode, "upload_timeout": upload_timeout, "debug_upload": debug_upload,
        }
        if upload_stall_fast_fail_s is not None:
            script_kwargs["upload_stall_fast_fail_s"] = upload_stall_fast_fail_s
        script = _build_ego_browser_relay_script(**script_kwargs)
        started_at = time.monotonic()
        grace_eligible = int(timeout) >= MIN_STREAM_GRACE_TIMEOUT_SECONDS or _force_stream_grace_enabled()
        grace_cap_s = resolve_stream_grace_seconds(int(timeout)) if grace_eligible else 0
        sub_timeout = max(90, int(timeout) * max(2, len(candidates)) + int(grace_cap_s) + 60)
        ego_env, _ = network_profile.build_worker_subprocess_env(route="gemini")
        try:
            proc = subprocess.run([str(ego_bin), "nodejs"], input=script, capture_output=True, text=True, timeout=sub_timeout, check=False, env=ego_env)
        except subprocess.TimeoutExpired as exc:
            _raise_subproc_timeout(exc, "ego-browser", sub_timeout, task_id, timeout)
        except OSError as exc:
            raise WebRelayError(f"Failed to execute ego-browser: {exc}") from exc

        parsed = _parse_harness_result_stdout("\n".join(part for part in (proc.stdout, proc.stderr) if part))
        if parsed is None:
            err_detail = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()
            raise WebRelayError(f"ego-browser relay failed ({task_id}): {err_detail[-500:]}")
        if not parsed.get("ok"):
            _raise_parsed_relay_error(parsed, task_id, timeout, "ego-browser")
        result_md = str(parsed.get("result_md") or "").strip()
        saved_assets = [str(p) for p in (parsed.get("saved_assets") or []) if str(p).strip()]
        if not result_md and not saved_assets:
            raise WebRelayError(f"ego-browser returned empty result ({task_id})")
        latency_s = parsed.get("latency_s") if isinstance(parsed.get("latency_s"), (int, float)) else max(0.0, time.monotonic() - started_at)
        result = _finalize_relay_meta({
            "result_md": result_md, "selected_model": str(parsed.get("selected_model") or model),
            "fallback_used": bool(parsed.get("fallback_used", False)), "model_skipped": bool(parsed.get("model_skipped", False)),
            "wait_reason": str(parsed.get("wait_reason") or ""), "recovered_on_quiescence": bool(parsed.get("recovered_on_quiescence", False)),
            "latency_s": round(float(latency_s), 3), "raw_chars": len(task_text) + attach_chars, "result_chars": len(result_md),
            "saved_assets": saved_assets, "chat_url": str(parsed.get("chat_url") or ""), "gemini_url": target_url,
        }, parsed, target_url)
        if isinstance(parsed.get("timing_ms"), dict):
            result["timing_ms"] = parsed["timing_ms"]
        return result
