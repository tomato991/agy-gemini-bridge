#!/usr/bin/env python3
"""Isolated Chrome CDP lifecycle and Web Gemini relay for agy-gemini-bridge."""
from __future__ import annotations

import base64, contextlib, errno, inspect, json, math, mimetypes, os, random, re, shlex, shutil, signal, socket, stat, subprocess, sys, tempfile, threading, time, urllib.error, urllib.parse, urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple, Union

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

import _bridge_util, gemini_dom_js, network_profile  # noqa: E402
from _bridge_util import _atomic_write_json, _clamp, _devtools_active_port_candidates as _shared_devtools_cands, _extract_account_index, _is_flock_held, _loopback_opener, _pid_alive, _playwright_available, _probe_tcp_loopback  # noqa: E402
from gemini_dom_js import CLEAR_EDITOR_JS, CLICK_UPLOAD_FILES_MENU_ITEM_JS, DEFAULT_EDITOR_SELECTORS, DROPZONE_CHUNK_B64_CHARS, DROPZONE_MAX_BYTES, INSERT_TEXT_JS, OPEN_UPLOAD_MENU_JS, PROBE_UPLOAD_STATE_JS, READ_EDITOR_TEXT_JS, SCORE_AND_MARK_FILE_INPUT_JS, SYNTHETIC_PASTE_JS  # noqa: E402

DEFAULT_CDP_PORT, DEFAULT_CDP_URL, DEFAULT_GEMINI_URL = 9222, "http://127.0.0.1:9222", "https://gemini.google.com/app"
DEFAULT_CHROME_PROFILE_DIR = Path.home() / ".config/agy-gemini-bridge/chrome-profile"
HOST_DEVTOOLS_ACTIVE_PORT = Path.home() / ("Library/Application Support/Google/Chrome/DevToolsActivePort" if sys.platform == "darwin" else ".config/google-chrome/DevToolsActivePort")
DEFAULT_DEVTOOLS_ACTIVE_PORT_FILE = _ORIG_HOST_DEVTOOLS_ACTIVE_PORT = HOST_DEVTOOLS_ACTIVE_PORT
DEFAULT_ALLOW_WAIT_SECONDS, DEFAULT_CDP_CONNECT_TIMEOUT_SECONDS, DEFAULT_STATUS_PROBE_TIMEOUT_SECONDS = 60.0, 10.0, 2.0
BROWSER_HARNESS_PATH = _ORIG_BROWSER_HARNESS_PATH = Path.home() / ".local/share/jev-ultrafast/.venv/bin/browser-harness"
EGO_BROWSER_PATH = Path.home() / ".local/bin/ego-browser"
DEFAULT_MAX_PARALLEL_TABS, MIN_PARALLEL_TABS, MAX_PARALLEL_TABS, DEFAULT_MAX_HEAVY_TABS = 4, 1, 12, 2
DEFAULT_LAUNCH_PACE_SECONDS, MIN_LAUNCH_PACE_SECONDS, MAX_LAUNCH_PACE_SECONDS = 3.0, 0.0, 10.0
DEFAULT_STREAM_IDLE_SECONDS, MIN_STREAM_GRACE_TIMEOUT_SECONDS, MAX_STREAM_GRACE_SECONDS = 90.0, 30, 720
DEFAULT_THINKING_GRACE_SECONDS = 180.0
DEFAULT_WARM_TABS_MAX, MIN_WARM_TABS_MAX, MAX_WARM_TABS_MAX, DEFAULT_WARM_TAB_TTL_S = 4, 0, 12, 1800.0
BLOCKED_TELEMETRY_URL_PATTERNS = (
    "*://www.googletagmanager.com/gtm.js*",
    "*://www.googletagmanager.com/gtag/js*",
    "*://play.google.com/log*",
)
STREAM_READER_LIMIT_BYTES, DEFAULT_PASTE_CHUNK_BYTES = 4 * 1024 * 1024, 16384
HARNESS_MAX_EVAL_JSON_BYTES = 28672
HARNESS_DOM_CHUNK_CHARS = 16384
HARNESS_PASTE_CHUNK_CHARS = 12288
HARNESS_DROPZONE_CHUNK_B64_CHARS = 24576
HARNESS_EXTRACT_CHUNK_U16 = 24576
RELAY_IPC_SWEEP_MAX_AGE_S = 600.0
DEFAULT_UPLOAD_STALL_FAST_FAIL_S = network_profile.UPLOAD_READY_FALLBACK_SECONDS
MIN_UPLOAD_STALL_FAST_FAIL_S, MAX_UPLOAD_STALL_FAST_FAIL_S = 0.5, 120.0
CIRCUIT_BREAKER_COOLDOWN_SECONDS, CIRCUIT_BREAKER_DECAY_SECONDS, CIRCUIT_BREAKER_RECOVERY_STREAK, CIRCUIT_BREAKER_MIN_TABS = 30.0, 900.0, 5, 2
WEB_CIRCUIT_BREAKER_TTL_S = 300.0
DEFAULT_CHROME_NETWORK_BREAKER_TTL_S = 150.0
DEFAULT_CHROME_NETWORK_BACKOFF_S: Tuple[float, ...] = (150.0, 300.0, 600.0, 900.0)
CHROME_NETWORK_BACKOFF_RESET_WINDOW_S = 600.0
_CHROME_NETWORK_ERROR_CODES: Tuple[str, ...] = (
    "ERR_PROXY_CONNECTION_FAILED",
    "ERR_CONNECTION_REFUSED",
    "ERR_TUNNEL_CONNECTION_FAILED",
    "ERR_INTERNET_DISCONNECTED",
    "ERR_NAME_NOT_RESOLVED",
    "ERR_CONNECTION_RESET",
    "ERR_CONNECTION_TIMED_OUT",
    "ERR_TIMED_OUT",
    "ERR_EMPTY_RESPONSE",
    "ERR_SSL_PROTOCOL_ERROR",
    "ERR_NETWORK_CHANGED",
    "ERR_SOCKS_CONNECTION_FAILED",
)
_CHROME_NETWORK_ERROR_CODE_RE = re.compile(
    r"\b(?:net::)?(" + "|".join(_CHROME_NETWORK_ERROR_CODES) + r")\b",
    re.I,
)
_CHROME_ERROR_URL_RE = re.compile(r"chrome-error://[^\s,)\"'>]+", re.I)

def _detect_chrome_network_error(url: Any = "", body_text: Any = "", err_text: Any = "") -> Optional[str]:
    """Return a diagnostic detail string if inputs indicate a Chrome network/proxy error."""
    url_s = str(url or "").strip()
    body_s = str(body_text or "").strip()
    err_s = str(err_text or "").strip()
    url_match = _CHROME_ERROR_URL_RE.search(url_s) or _CHROME_ERROR_URL_RE.search(err_s) or _CHROME_ERROR_URL_RE.search(body_s)
    code_match = _CHROME_NETWORK_ERROR_CODE_RE.search(body_s) or _CHROME_NETWORK_ERROR_CODE_RE.search(err_s) or _CHROME_NETWORK_ERROR_CODE_RE.search(url_s)
    if code_match and url_match:
        return f"{code_match.group(1).upper()}:{url_match.group(0)[:120]}"
    if code_match:
        return code_match.group(1).upper()
    if url_match:
        return url_match.group(0)[:160]
    if "chrome-error://" in url_s.lower() or "chrome-error://" in err_s.lower():
        return "chrome-error://"
    if "chrome_network_error" in err_s.lower():
        m_det = re.search(r"chrome_network_error:([^\s,;)]+)", err_s, re.I)
        return m_det.group(1)[:160] if m_det else "chrome_network_error"
    return None
DEFAULT_TTFT_LIGHT_S, DEFAULT_TTFT_HEAVY_S = 25.0, 45.0
DEFAULT_WATCHDOG_IDLE_S, DEFAULT_WATCHDOG_THINKING_IDLE_S, DEFAULT_WATCHDOG_NEON_THINKING_IDLE_S = 30.0, 120.0, 180.0
DEFAULT_THINKING_HEALTH_PROBE_INTERVAL_S, DEFAULT_THINKING_ZERO_STOPPED_FAIL_S = 5.0, 10.0
_DOM_HEALTH_BANNER_PHRASES: Tuple[str, ...] = (
    "network error",
    "something went wrong",
    "disconnected",
    "unusual traffic",
    "you're offline",
    "connection lost",
)
DEFAULT_MAX_WALL_LIGHT_S, DEFAULT_MAX_WALL_HEAVY_S = 150.0, 240.0
DEFAULT_TAB_PREFLIGHT_BUDGET_S = 1.0
_SORRY_OR_429_OR_CAPTCHA_RE = re.compile(
    r"(?:(?:^|[^a-z0-9])(?:http(?:/[0-9.]+)?|(?:http_)?status(?:\s*code|_code)?|code|rate[\s_-]*limit|error)\s*[:=\s]\s*|^\s*|:\s*)429(?:\b|\s*$)"
    r"|\b429\s+(?:too\s+many|rate[\s_-]*limit|error)\b"
    r"|too\s+many\s+requests|\bcaptcha\b|recaptcha|turnstile|verify\s+you\s+are\s+human|unusual\s+traffic|sorry/index|/sorry\b",
    re.I,
)

_RATE_LIMIT_RE = re.compile(
    r"(?:(?:^|[^a-z0-9])(?:http(?:/[0-9.]+)?|(?:http_)?status(?:\s*code|_code)?|code|rate[\s_-]*limit|error)\s*[:=\s]\s*|^\s*|:\s*)429(?:\b|\s*$)"
    r"|\b429\s+(?:too\s+many|rate[\s_-]*limit|error)\b"
    r"|too\s+many\s+requests|\bcaptcha\b|verify\s+you\s+are\s+human|unusual\s+traffic|something\s+went\s+wrong|sorry/index|/sorry\b",
    re.I,
)
UPLOAD_PREVIEW_SELECTORS = ("uploader-file-preview", "ul[aria-label='Attached files'] li", "[aria-label*='Attached files' i] li", "[data-test-id*='file-preview']", "[data-test-id*='attachment']", "[class*='file-preview']", "[class*='attachment-chip']")
UPLOAD_ERROR_SELECTORS = ("[role='alert']", "[data-test-id*='upload-error']", "[class*='upload-error']")
_LOOPBACK_HOSTS = frozenset(("127.0.0.1", "localhost", "::1"))
_DEVTOOLS_REDACT_RE = re.compile(r"(/devtools/browser/)[^/?#\s]+")
_GEMINI_APP_PATH_RE = re.compile(r"^(?P<prefix>/u/\d+)?/app(?:/.*)?$")
_GEMINI_USER_PREFIX_RE = re.compile(r"^(/u/\d+)(?:/|$)")
_GEMINI_EXCLUDED_USAGE_RE = re.compile(r"^/(?:u/\d+/)?usage/?$", re.I)
_GEMINI_ROUTE_CID_RE = re.compile(r"/app/([A-Za-z0-9_-]+)(?:/|$)")
_IMAGE_ONLY_TOKENS = frozenset(".png .jpg .jpeg .webp .gif .bmp .svg .heic .avif .ico .tiff".split())
_TEXT_OR_DOC_TOKENS = frozenset(".txt text/plain text/* .md .csv .json .pdf application/*".split())
MODEL_FALLBACK_CHAIN = ("4 Neon", "4 Hydrogen", "Pro", "Thinking", "Fast")
CHROME_BINARY_CANDIDATES = ("/opt/google/chrome/chrome", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary", "/Applications/Chromium.app/Contents/MacOS/Chromium", "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser", "google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "brave-browser")
_RESPONSE_SELECTORS = ("model-response .markdown", "message-content .markdown", "model-response", '[data-test-id="model-response"]', '[data-message-author-role="model"]')
_EDITOR_SELECTORS = ('rich-textarea div[contenteditable="true"]', 'div[contenteditable="true"][role="textbox"]', '[data-test-id="prompt-input"][contenteditable="true"]', 'div[contenteditable="true"]', "textarea")
_BUNDLE_BINARY_EXTS = frozenset(".png .jpg .jpeg .webp .gif .bmp .ico .tiff .svg .heic .avif .pdf .zip .tar .gz .bz2 .xz .7z .glb .gltf .usdc .usda .bin .exe .dll .so .dylib .pyc .whl .mp3 .mp4 .wav .ogg .woff .woff2 .ttf .otf".split())
_BUNDLE_TEXT_EXTS = frozenset(".txt .md .markdown .py .pyi .js .jsx .ts .tsx .mjs .cjs .json .jsonl .yaml .yml .toml .ini .cfg .conf .csv .tsv .xml .html .htm .css .scss .sh .bash .zsh .sql .rs .go .java .kt .c .cc .cpp .cxx .h .hpp .log .diff .patch .rst .tex".split())
_MODE_SWITCHER_SELS = ('button[data-test-id="bard-mode-menu-button"]', "bard-mode-switcher button", '[data-test-id*="model-selector"] button', 'button[aria-label*="mode" i]', 'button[aria-label*="model" i]')
_OVERLAY_MENU_SELS = ('gem-menu-item[role="menuitemradio"]', '[role="menuitemradio"]', '[role="menuitem"]', '[role="option"]', "button.mat-mdc-menu-item", ".cdk-overlay-pane button")
_MODE_PILL_TEXT_RE = re.compile(r"^(?:(?:gemini\s*)?(?:4\s*)?(?:neon|carbon|hydrogen|pro|thinking|fast))(?:\s|\n|$)", re.I)
_MODEL_SELECT_DIAG_LOCAL = threading.local()

_JS_SNIPPETS = {
    "auth": "(() => { const rawHref = String(location.href || ''), u = rawHref.toLowerCase(), authSel = 'input[type=\"password\"], iframe[src*=\"recaptcha\"], iframe[src*=\"turnstile\"], .g-recaptcha, #captcha-form'; if (u.startsWith('chrome-error://')) { const body = String((document.body && (document.body.innerText || document.body.textContent)) || '').slice(0, 600); const m = body.match(/\\b(?:net::)?(ERR_[A-Z0-9_]+)\\b/i); return 'chrome_network_error:' + (m ? (m[1].toUpperCase() + ':' + rawHref) : rawHref); } if (u.includes('accounts.google.com') || u.includes('/servicelogin') || u.includes('/signin') || u.includes('sorry/index')) return 'redirect:' + rawHref; return document.querySelector(authSel) ? ('auth_gate:' + rawHref) : ''; })()",
    "ready_state": "(() => { const href = String(location.href || ''); if (href.toLowerCase().startsWith('chrome-error://')) { const errorText = String((document.body && (document.body.innerText || document.body.textContent)) || '').slice(0, 600); return { chromeError: true, href, errorText, boxVis: false, modeVis: false, readyState: document.readyState || '', textLen: errorText.trim().length, bodyLen: errorText.length, scripts: 0, pendingBoq: 0 }; } const b = document.querySelector('rich-textarea div[role=\"textbox\"], rich-textarea div[contenteditable=\"true\"], div[contenteditable=\"true\"][role=\"textbox\"]'), m = document.querySelector('[data-test-id=\"bard-mode-menu-button\"], button[aria-label*=\"mode\" i]'), v = el => { const r = el ? el.getBoundingClientRect() : null; return Boolean(r && r.width > 0 && r.height > 0); }; let pendingBoq = 0; try { const done = new Set(performance.getEntriesByType('resource').map(r => r.name || '')); pendingBoq = Array.from(document.scripts || []).filter(s => s && s.src && s.src.includes('boq-gemini-web-uiserver') && !done.has(s.src)).length; } catch (_e) {} return { chromeError: false, href, boxVis: v(b), modeVis: v(m), readyState: document.readyState || '', textLen: ((document.body && document.body.innerText) || '').trim().length, bodyLen: (document.body && document.body.innerHTML) ? document.body.innerHTML.length : 0, scripts: document.scripts ? document.scripts.length : 0, pendingBoq }; })()",
    "ready_diag": "(() => { const signinVis = Array.from(document.querySelectorAll('a[href*=\"accounts.google.com\"], button, a')).some(el => { const t = (el.innerText || '').trim().toLowerCase(), r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0 && (t === 'sign in' || t === '\\u767b\\u5f55'); }); let pendingBoq = 0; try { const done = new Set(performance.getEntriesByType('resource').map(r => r.name || '')); pendingBoq = Array.from(document.scripts || []).filter(s => s && s.src && s.src.includes('boq-gemini-web-uiserver') && !done.has(s.src)).length; } catch (_e) {} return { signinVis, url: (location.href || '').slice(0, 120), readyState: document.readyState || 'unknown', hasBox: Boolean(document.querySelector('rich-textarea div[role=\"textbox\"], rich-textarea div[contenteditable=\"true\"], div[contenteditable=\"true\"][role=\"textbox\"]')), hasModeBtn: Boolean(document.querySelector('[data-test-id=\"bard-mode-menu-button\"], button[aria-label*=\"mode\" i]')), bodyLen: (document.body && document.body.innerHTML) ? document.body.innerHTML.length : 0, scripts: document.scripts ? document.scripts.length : 0, pendingBoq }; })()",
    "click_new_chat": "(() => { for (const s of ['[data-test-id=\"new-chat-button\"] a', '[data-test-id=\"new-chat-button\"] button', 'a[href$=\"/app\"]', 'a[aria-label*=\"New chat\" i]', 'a[aria-label*=\"\\u65b0\\u5bf9\\u8bdd\" i]', 'a[aria-label*=\"\\u53d1\\u8d77\\u65b0\\u5bf9\\u8bdd\" i]', 'button[aria-label*=\"New chat\" i]', 'button[aria-label*=\"\\u65b0\\u5bf9\\u8bdd\" i]', 'button[aria-label*=\"\\u53d1\\u8d77\\u65b0\\u5bf9\\u8bdd\" i]', '[data-test-id=\"new-chat-button\"]']) { for (const el of document.querySelectorAll(s)) { const tgt = el.matches('a, button') ? el : (el.querySelector('a, button') || el); const r = tgt.getBoundingClientRect(), st = getComputedStyle(tgt); if (r.width > 0 && r.height > 0 && st.display !== 'none' && st.visibility !== 'hidden' && !tgt.disabled && tgt.getAttribute('aria-disabled') !== 'true') { tgt.click(); return true; } } } return false; })()",
    "escape": "(() => { if (document.querySelector('.cdk-overlay-backdrop, .cdk-overlay-pane [role=\"menu\"], [role=\"menu\"], [role=\"listbox\"]')) document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', keyCode: 27, bubbles: true})); })()",
    "overlay_vis": "(() => Array.from(document.querySelectorAll('.cdk-overlay-pane [role=\"menuitem\"], .cdk-overlay-pane button, .cdk-overlay-pane [role=\"option\"], [role=\"menu\"] [role=\"menuitem\"], [role=\"menu\"] button, [role=\"listbox\"] [role=\"option\"], [data-base-ui-portal] [role=\"menuitem\"], [data-base-ui-portal] button')).some(el => { const r = el.getBoundingClientRect(), st = getComputedStyle(el); return r.width > 0 && r.height > 0 && st.display !== 'none' && st.visibility !== 'hidden'; }))()",
    "detached_hook": "(() => { if (window.__agyOrigInputClick) return true; window.__agyOrigInputClick = HTMLInputElement.prototype.click; window.__agyOrigHtmlElClick = HTMLElement.prototype.click; if (typeof HTMLInputElement.prototype.showPicker === 'function') window.__agyOrigShowPicker = HTMLInputElement.prototype.showPicker; if (typeof window.showOpenFilePicker === 'function') window.__agyOrigShowOpenFilePicker = window.showOpenFilePicker; const ensureHost = () => { let host = document.getElementById('__agy_detached_upload_host'); if (!host && document.body) { host = document.createElement('div'); host.id = '__agy_detached_upload_host'; host.style.cssText = 'display:none!important;position:fixed;left:-9999px;width:0;height:0;overflow:hidden;'; document.body.appendChild(host); } return host; }; ensureHost(); const cap = (el) => { if (el && String(el.tagName || '').toLowerCase() === 'input' && String(el.type || '').toLowerCase() === 'file') { const host = ensureHost(); if (!el.isConnected && host) { el.setAttribute('data-agy-detached', '1'); host.appendChild(el); } window.__agyCapturedFileInput = el; return true; } return false; }; HTMLInputElement.prototype.click = function() { try { if (cap(this)) return; } catch (_e) {} return window.__agyOrigInputClick.apply(this, arguments); }; HTMLElement.prototype.click = function() { try { if (cap(this)) return; } catch (_e) {} return window.__agyOrigHtmlElClick.apply(this, arguments); }; if (window.__agyOrigShowPicker) { HTMLInputElement.prototype.showPicker = function() { try { if (cap(this)) return; } catch (_e) {} return window.__agyOrigShowPicker.apply(this, arguments); }; } if (window.__agyOrigShowOpenFilePicker) { window.showOpenFilePicker = async function() { throw new DOMException('Blocked by bridge', 'AbortError'); }; } return true; })()",
    "detached_restore": "(() => { try { if (window.__agyOrigInputClick) { HTMLInputElement.prototype.click = window.__agyOrigInputClick; delete window.__agyOrigInputClick; } if (window.__agyOrigHtmlElClick) { HTMLElement.prototype.click = window.__agyOrigHtmlElClick; delete window.__agyOrigHtmlElClick; } if (window.__agyOrigShowPicker) { HTMLInputElement.prototype.showPicker = window.__agyOrigShowPicker; delete window.__agyOrigShowPicker; } if (window.__agyOrigShowOpenFilePicker) { window.showOpenFilePicker = window.__agyOrigShowOpenFilePicker; delete window.__agyOrigShowOpenFilePicker; } const h = document.getElementById('__agy_detached_upload_host'); if (h && !h.querySelector('input[data-agy-idx]')) h.remove(); delete window.__agyCapturedFileInput; } catch (_e) {} return true; })()",
    "read_pill": "(() => { const findModeBtn = () => { for (const s of ['[data-test-id=\"bard-mode-menu-button\"]', 'bard-mode-switcher button', '[data-test-id*=\"model-selector\"] button', 'button[aria-label*=\"mode\" i]', 'button[aria-label*=\"model\" i]']) { const b = document.querySelector(s); if (b && b.getBoundingClientRect().width > 0) return b; } for (const b of document.querySelectorAll('button')) { const t = (b.innerText || '').trim(); if (b.getBoundingClientRect().width > 0 && /^(?:(?:gemini\\s*)?(?:4\\s*)?(?:neon|carbon|hydrogen|pro|thinking|fast))(?:\\s|\\n|$)/i.test(t)) return b; } return document.querySelector('[data-test-id=\"bard-mode-menu-button\"]'); }; const btn = findModeBtn(); return btn ? (btn.innerText || '').trim() : ''; })()",
    "open_mode": "(() => { const findModeBtn = () => { for (const s of ['[data-test-id=\"bard-mode-menu-button\"]', 'bard-mode-switcher button', '[data-test-id*=\"model-selector\"] button', 'button[aria-label*=\"mode\" i]', 'button[aria-label*=\"model\" i]']) { const b = document.querySelector(s); if (b && b.getBoundingClientRect().width > 0) return b; } for (const b of document.querySelectorAll('button')) { if (b.getBoundingClientRect().width > 0 && /^(?:(?:gemini\\s*)?(?:4\\s*)?(?:neon|carbon|hydrogen|pro|thinking|fast))(?:\\s|\\n|$)/i.test((b.innerText || '').trim())) return b; } return document.querySelector('[data-test-id=\"bard-mode-menu-button\"]'); }; const btn = findModeBtn(); if (!btn) return false; btn.click(); return true; })()",
    "poll_menu": "(() => { const vis = [], seen = new Set(); for (const el of document.querySelectorAll('gem-menu-item[role=\"menuitemradio\"], [role=\"menuitemradio\"], [role=\"menuitem\"], [role=\"option\"], button.mat-mdc-menu-item, .cdk-overlay-pane button')) { const r = el.getBoundingClientRect(), st = getComputedStyle(el), txt = (el.innerText || el.textContent || '').trim(); if (r.width <= 0 || r.height <= 0 || st.display === 'none' || st.visibility === 'hidden' || !txt || seen.has(txt)) continue; seen.add(txt); vis.push({txt, disabled: Boolean(el.disabled || el.getAttribute('aria-disabled') === 'true' || el.classList.contains('mat-mdc-menu-item-disabled'))}); } return {open: vis.length > 0, count: vis.length, items: vis.slice(0, 12)}; })()",
    "click_model": "(() => { const target = __TARGET__, bare = target.replace(/^4\\s+/, '').trim(), bareRe = bare ? new RegExp('(?:^|[^a-z0-9])' + bare.replace(/[.*+?^${}()|[\\]\\\\]/g, '\\\\$&') + '(?:$|[^a-z0-9])', 'i') : null; const vis = Array.from(document.querySelectorAll('gem-menu-item[role=\"menuitemradio\"], [role=\"menuitemradio\"], [role=\"menuitem\"], [role=\"option\"], button.mat-mdc-menu-item, .cdk-overlay-pane button')).filter(el => { const r = el.getBoundingClientRect(), st = getComputedStyle(el); return r.width > 0 && r.height > 0 && st.display !== 'none' && st.visibility !== 'hidden' && !el.disabled && el.getAttribute('aria-disabled') !== 'true' && !el.classList.contains('mat-mdc-menu-item-disabled'); }); for (const allowBare of [false, true]) for (const el of vis) { const rawTxt = (el.innerText || el.textContent || '').trim(), low = rawTxt.toLowerCase(); if (allowBare ? (bareRe && bareRe.test(low)) : low.includes(target)) { el.click(); return rawTxt; } } return ''; })()",
    "has_thinking_item": "(() => Array.from(document.querySelectorAll('.cdk-overlay-pane [role=\"menuitem\"], .cdk-overlay-pane gem-menu-item, [role=\"menu\"] [role=\"menuitem\"], [role=\"menuitem\"], [data-base-ui-portal] [role=\"menuitem\"]')).some(el => el.getBoundingClientRect().width > 0 && /thinking\\s*level/i.test((el.innerText || '').trim())))()",
    "open_thinking_sub": "(() => { const sub = Array.from(document.querySelectorAll('.cdk-overlay-pane [role=\"menuitem\"], .cdk-overlay-pane gem-menu-item, [role=\"menu\"] [role=\"menuitem\"], [role=\"menuitem\"], [data-base-ui-portal] [role=\"menuitem\"]')).find(el => el.getBoundingClientRect().width > 0 && /thinking\\s*level/i.test((el.innerText || '').trim())); if (sub) { sub.click(); return true; } return false; })()",
    "has_thinking_radio": "(() => Array.from(document.querySelectorAll('.cdk-overlay-pane [role=\"menuitemradio\"], .cdk-overlay-pane [role=\"radio\"], [role=\"menu\"] [role=\"menuitemradio\"], [role=\"menuitemradio\"], [data-base-ui-portal] [role=\"menuitemradio\"]')).some(el => el.getBoundingClientRect().width > 0))()",
    "pick_thinking": "(() => { const wants = __WANTS__; if (!wants.length || !wants[0]) return false; for (const want of wants) for (const el of document.querySelectorAll('.submenu-container gem-menu-item[role=\"menuitemradio\"], .cdk-overlay-pane [role=\"menuitemradio\"], .cdk-overlay-pane [role=\"menuitem\"], .cdk-overlay-pane [role=\"radio\"], .cdk-overlay-pane button, [role=\"menu\"] [role=\"menuitemradio\"], [role=\"menu\"] [role=\"menuitem\"], [role=\"menuitemradio\"], [data-base-ui-portal] [role=\"menuitemradio\"], [data-base-ui-portal] button, [data-test-id*=\"thinking\"] button')) { const r = el.getBoundingClientRect(); if (r.width <= 0 || r.height <= 0 || el.disabled || el.getAttribute('aria-disabled') === 'true') continue; const fl = (el.innerText || el.textContent || '').trim().split('\\n')[0].trim().toLowerCase(), txt = (el.innerText || el.textContent || '').trim().toLowerCase(); if (fl === want || txt === want || new RegExp('\\\\b' + want + '\\\\b').test(fl)) { el.click(); return true; } } return false; })()",
    "open_tools": "(() => { const btn = document.querySelector('button[aria-label*=\"Upload & tools\" i], button[aria-label*=\"Open input menu\" i], button[aria-label*=\"upload types\" i], button[aria-label*=\"上传和工具\"], button[aria-label*=\"Tools\" i]'); if (!btn) return false; btn.click(); return true; })()",
    "pick_tool": "(() => { const re = new RegExp(__PAT__, 'i'); for (const el of document.querySelectorAll('.cdk-overlay-pane button, .cdk-overlay-pane [role=\"menuitem\"], .cdk-overlay-pane [role=\"option\"], [role=\"menu\"] [role=\"menuitem\"], [role=\"menu\"] button, [role=\"listbox\"] [role=\"option\"], [data-base-ui-portal] [role=\"menuitem\"], [data-base-ui-portal] button')) { const r = el.getBoundingClientRect(), st = getComputedStyle(el); if (r.width > 0 && r.height > 0 && st.display !== 'none' && st.visibility !== 'hidden' && re.test((el.innerText || el.getAttribute('aria-label') || '').trim())) { el.click(); return true; } } return false; })()",
    "esc_key": "(() => { document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', keyCode: 27, bubbles: true})); })()",
    "shadow_input": "(() => { const sel = __SEL__, walk = (root, seen) => { if (!root || seen.has(root)) return null; seen.add(root); if (root.querySelector) { const h = root.querySelector(sel); if (h) return h; } if (root.querySelectorAll) for (const el of root.querySelectorAll('*')) if (el.shadowRoot) { const sub = walk(el.shadowRoot, seen); if (sub) return sub; } return null; }; return walk(document, new Set()); })()",
    "collect_assets": "(minIdx) => { const nodes = document.querySelectorAll('model-response, [data-test-id=\"model-response\"]'); if (!nodes || nodes.length <= minIdx) return []; const found = [], seen = new Set(); for (const img of nodes[nodes.length - 1].querySelectorAll('img')) { const src = img.currentSrc || img.src || ''; if (!src || seen.has(src)) continue; const r = img.getBoundingClientRect(), w = img.naturalWidth || r.width || 0, h = img.naturalHeight || r.height || 0; if (w >= 150 && h >= 100) { seen.add(src); found.push({src, alt: img.alt || '', w, h}); } } return found; }",
    "fetch_b64": "(async () => { try { const u = __URL__, r = await fetch(u, u.startsWith('blob:') ? {} : {credentials: 'include'}); if (!r.ok) return ''; const blob = await r.blob(); return await new Promise(res => { const fr = new FileReader(); fr.onloadend = () => res(typeof fr.result === 'string' ? fr.result : ''); fr.onerror = () => res(''); fr.readAsDataURL(blob); }); } catch (_e) { return ''; } })()",
    "canvas_b64": "(() => { try { const u = __URL__, im = Array.from(document.querySelectorAll('model-response img, [data-test-id=\"model-response\"] img')).find(x => (x.currentSrc || x.src || '') === u); if (!im || !im.naturalWidth || !im.naturalHeight) return ''; const c = document.createElement('canvas'); c.width = im.naturalWidth; c.height = im.naturalHeight; c.getContext('2d').drawImage(im, 0, 0); return c.toDataURL('image/png'); } catch (_e) { return ''; } })()",
    "img_rect": "(() => { const u = __URL__, im = Array.from(document.querySelectorAll('model-response img, [data-test-id=\"model-response\"] img')).find(x => (x.currentSrc || x.src || '') === u); if (!im) return null; im.scrollIntoView({block: 'center', inline: 'center'}); const r = im.getBoundingClientRect(); return (!r || r.width < 10 || r.height < 10) ? null : {x: Math.max(0, r.x), y: Math.max(0, r.y), width: r.width, height: r.height}; })()",
    "preflight_tab": "(() => { const href = String(location.href || ''), host = String(location.hostname || '').toLowerCase(), path = String(location.pathname || '').toLowerCase(), rs = String(document.readyState || ''), box = document.querySelector('rich-textarea div[role=\"textbox\"], rich-textarea div[contenteditable=\"true\"], div[contenteditable=\"true\"][role=\"textbox\"], textarea'); let boxInteractable = false; if (box) { const r = box.getBoundingClientRect(), st = getComputedStyle(box), dis = Boolean(box.disabled || box.getAttribute('aria-disabled') === 'true' || box.getAttribute('contenteditable') === 'false'); boxInteractable = r.width > 0 && r.height > 0 && st.display !== 'none' && st.visibility !== 'hidden' && !dis; } const hasAuthGate = Boolean(document.querySelector('input[type=\"password\"], iframe[src*=\"recaptcha\"], iframe[src*=\"turnstile\"], .g-recaptcha, #captcha-form')); const signinVis = Array.from(document.querySelectorAll('a[href*=\"accounts.google.com\"], button, a')).some(el => { const t = (el.innerText || '').trim().toLowerCase(), r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0 && (t === 'sign in' || t === '\\u767b\\u5f55'); }); const errEl = document.querySelector('#main-frame-error, .error-code'); const bodyText = href.toLowerCase().startsWith('chrome-error://') ? String((document.body && (document.body.innerText || document.body.textContent)) || '').slice(0, 600) : (errEl ? String(errEl.innerText || errEl.textContent || '').slice(0, 600) : ''); return { href, url: href, host, path, readyState: rs, boxInteractable, hasBox: Boolean(box), hasAuthGate, signinVis, bodyText }; })()",
    "thinking_health": "(() => { const href = String(location.href || ''), low = href.toLowerCase(); let auth = ''; if (low.includes('sorry/index') || /\\/sorry(?:\\/|$|[?#])/.test(low)) auth = 'sorry:' + href; else if (low.includes('accounts.google.com') || low.includes('/servicelogin') || low.includes('/signin')) auth = 'redirect:' + href; else if (document.querySelector('input[type=\"password\"], iframe[src*=\"recaptcha\"], iframe[src*=\"turnstile\"], .g-recaptcha, #captcha-form')) auth = 'auth_gate:' + href; let banner = ''; const phrases = ['network error', 'something went wrong', 'disconnected', 'unusual traffic', \"you're offline\", 'connection lost']; for (const el of document.querySelectorAll('[role=\"alert\"], .error-message, snack-bar-container, simple-snack-bar, .mat-mdc-snack-bar-label, [data-test-id*=\"error\" i], [aria-live=\"assertive\"]')) { const r = el.getBoundingClientRect ? el.getBoundingClientRect() : {width: 1, height: 1}; const txt = (el.innerText || el.textContent || '').trim(), tlow = txt.toLowerCase(); if (r.width > 0 && txt.length > 0 && txt.length < 320 && phrases.some(p => tlow.includes(p))) { banner = txt.slice(0, 200); break; } } const bodyText = low.startsWith('chrome-error://') ? String((document.body && (document.body.innerText || document.body.textContent)) || '').slice(0, 600) : ''; return {href, auth, banner, bodyText}; })()",
}

_JS_THINKING_CORE = r"""
  const THINKING_LINE_RE = /^(?:show|hide)\s+thinking(?:\s*(?:process|steps))?(?:\s*[⌄^▾▴▼▲›»]+)?$/i, BARE_SENTINEL_RE = /^(?:svg|code|gemini\s+said|show\s+thinking|hide\s+thinking|thinking|loading)\.?$/i;
  function normalizeTextLines(raw) { if (!raw) return ""; const kept = []; for (const ln of String(raw).replace(/\r\n/g, "\n").replace(/\r/g, "\n").split("\n")) if (!THINKING_LINE_RE.test(ln.trim())) kept.push(ln.replace(/\s+$/, "")); return kept.join("\n").replace(/\n{3,}/g, "\n\n").trim(); }
  function isBareSentinel(txt) { const t = normalizeTextLines(txt); return !t || BARE_SENTINEL_RE.test(t); }
  function readStrippedInnerText(node) { if (!node) return ""; if (typeof node.matches === "function" && node.matches('.cdk-visually-hidden')) return ""; if (typeof node.querySelector === "function" && node.querySelector('.cdk-visually-hidden') && typeof node.cloneNode === "function") { const cl = node.cloneNode(true); if (cl && typeof cl.querySelectorAll === "function") cl.querySelectorAll('.cdk-visually-hidden').forEach((el) => { if (el.parentNode && el.parentNode.removeChild) el.parentNode.removeChild(el); else if (el.remove) el.remove(); }); return cl.innerText !== undefined ? cl.innerText : (cl.textContent || ""); } return node.innerText !== undefined ? node.innerText : (node.textContent || ""); }
  function isExplicitlyHidden(node) { if (!node || node.nodeType !== 1) return false; if (node.hidden === true || (node.hasAttribute && node.hasAttribute("hidden")) || (node.getAttribute && String(node.getAttribute("aria-hidden") || "").trim().toLowerCase() === "true")) return true; if (typeof node.matches === "function" && node.matches('.cdk-visually-hidden, [class*="screen-reader"]')) return true; const cs = typeof getComputedStyle === "function" ? getComputedStyle(node) : null; if (cs && (cs.display === "none" || cs.visibility === "hidden" || cs.visibility === "collapse")) return true; return Boolean(node.style && (node.style.display === "none" || node.style.visibility === "hidden" || node.style.visibility === "collapse")); }
  const CHROME_TAGS = new Set(["script", "style", "button", "uploader-file-preview", "sources-list", "model-response-disclaimers", "tts-control-v2", "message-actions", "model-thoughts", "mat-icon"]), CHROME_CLASSES = ["code-block-decoration", "buttons", "thoughts-container", "thoughts-wrapper", "thinking-toggle", "thinking-block", "mat-icon"];
  function isChromeNode(node) { if (!node || node.nodeType !== 1) return false; if (isExplicitlyHidden(node)) return true; const tag = node.tagName ? node.tagName.toLowerCase() : ""; if (CHROME_TAGS.has(tag) || (node.classList && CHROME_CLASSES.some((c) => node.classList.contains(c)))) return true; const dtid = (node.getAttribute && (node.getAttribute("data-test-id") || "")).toLowerCase(), aria = (node.getAttribute && (node.getAttribute("aria-label") || "")).toLowerCase(); return dtid.includes("thought") || aria === "show thinking" || aria === "hide thinking"; }
"""

EXTRACT_RESPONSE_MARKDOWN_JS = "(arg) => {\n  const selectors = Array.isArray(arg) ? arg : ((arg && arg.selectors) || []), minIndex = (!Array.isArray(arg) && arg && typeof arg.minIndex === \"number\") ? arg.minIndex : 0;\n  let root = null; for (const sel of selectors) { const nodes = document.querySelectorAll(sel); if (nodes && nodes.length > minIndex) { root = nodes[nodes.length - 1]; break; } } if (!root) return \"\";\n" + _JS_THINKING_CORE + r"""
  const isThinkingOrChrome = isChromeNode;
  function isCardContainer(node) { if (!node || node.nodeType !== 1) return false; const tag = node.tagName.toLowerCase(), dtid = (node.getAttribute("data-test-id") || "").toLowerCase(), cards = ["immersive-entry-chip", "design-canvas", "content-draft"]; return cards.includes(tag) || (node.classList && cards.some((c) => node.classList.contains(c))) || cards.some((c) => dtid.includes(c)); }
  function isContentSvg(svgEl) { if (!svgEl || svgEl.nodeType !== 1 || svgEl.tagName.toLowerCase() !== "svg" || !svgEl.hasAttribute("viewBox") || !(svgEl.getAttribute("viewBox") || "").trim()) return false; if (svgEl.closest("button, [role='button'], mat-icon, .mat-icon, message-actions, tts-control-v2, model-thoughts, .thoughts-container, .code-block-decoration, .buttons, mat-spinner, .spinner")) return false; if (!((svgEl.children && svgEl.children.length > 0) || Boolean((svgEl.innerHTML || "").trim()))) return false; try { const r = svgEl.getBoundingClientRect(); if (r && r.width > 0 && r.height > 0 && r.width <= 24 && r.height <= 24 && (svgEl.getAttribute("aria-hidden") === "true" || svgEl.closest(".icon, [class*='icon']"))) return false; } catch (_e) {} return true; }
  function serializeSvg(svgEl) { try { const xml = new XMLSerializer().serializeToString(svgEl).trim(); return xml ? "\n```svg\n" + xml + "\n```\n\n" : ""; } catch (_e) { return ""; } }
  function extractCodeLang(preEl, codeEl) { const m = (((codeEl && codeEl.className) || (preEl && preEl.className) || "").toString()).match(/language-([a-zA-Z0-9_+-]+)/); if (m) return m[1]; const block = preEl ? preEl.closest("code-block") : null, header = block ? block.querySelector(".code-block-decoration span, [data-test-id='code-lang']") : null, cand = header && header.innerText ? header.innerText.trim().split(/\s+/)[0].toLowerCase() : ""; return (cand && /^[a-z0-9_+-]+$/.test(cand) && cand !== "copy" && cand !== "code") ? cand : ""; }
  function renderCodeBlock(preEl, codeEl) { const tc = codeEl || preEl; if (!tc) return ""; const lang = extractCodeLang(preEl || tc, codeEl || preEl), ct = ((tc.innerText !== undefined ? tc.innerText : tc.textContent) || "").replace(/\r\n/g, "\n").replace(/\n+$/, ""); return ct.trim() ? "\n```" + lang + "\n" + ct + "\n```\n\n" : ""; }
  function renderInline(node) { if (!node) return ""; if (node.nodeType === 3) return node.nodeValue || ""; if (node.nodeType !== 1 || isThinkingOrChrome(node)) return ""; const tag = node.tagName.toLowerCase(); if (tag === "br") return "\n"; if (tag === "svg") return isContentSvg(node) ? serializeSvg(node) : ""; if (tag === "code" && !node.closest("pre")) return "`" + (node.textContent || "").replace(/`/g, "\\`") + "`"; const ch = () => Array.from(node.childNodes).map(renderInline).join(""); if (tag === "strong" || tag === "b") { const x = ch(); return x ? "**" + x + "**" : ""; } if (tag === "em" || tag === "i") { const x = ch(); return x ? "*" + x + "*" : ""; } if (tag === "a") { const h = node.getAttribute("href") || "", x = ch().trim(); return h ? "[" + (x || h) + "](" + h + ")" : x; } return ch(); }
  function renderCard(cardNode, listDepth) { const titleEl = cardNode.querySelector(".title, .card-title, .chip-title, [data-test-id*='title'], h1, h2, h3, h4"); let title = titleEl ? normalizeTextLines(titleEl.innerText || titleEl.textContent || "") : ""; if (isBareSentinel(title) || /^open$/i.test(title)) title = ""; const parts = []; for (const child of cardNode.childNodes) { if (titleEl && child === titleEl) continue; const chunk = renderBlock(child, listDepth); if (chunk && chunk.trim()) parts.push(chunk); } let body = normalizeTextLines(parts.join("")) || normalizeTextLines(cardNode.getAttribute("data-content") || cardNode.getAttribute("data-markdown") || ""); if (isBareSentinel(body)) body = ""; if (!body) return title && !isBareSentinel(title) ? "\n### " + title + "\n\n" : ""; return title ? "\n### " + title + "\n\n" + body + "\n\n" : "\n" + body + "\n\n"; }
  function renderBlock(node, listDepth) {
    if (!node) return ""; if (node.nodeType === 3) return node.nodeValue || ""; if (node.nodeType !== 1 || isThinkingOrChrome(node)) return ""; const tag = node.tagName.toLowerCase();
    if (tag === "code-block") { const pre = node.querySelector("pre"), code = node.querySelector("pre code") || pre; if (code) return renderCodeBlock(pre || node, code); }
    if (tag === "pre") return renderCodeBlock(node, node.querySelector("code") || node); if (tag === "svg") return isContentSvg(node) ? serializeSvg(node) : "";
    if (isCardContainer(node)) return renderCard(node, listDepth);
    if (/^h[1-6]$/.test(tag)) { const t = Array.from(node.childNodes).map(renderInline).join("").trim(); return t ? "\n" + "#".repeat(parseInt(tag.slice(1), 10)) + " " + t + "\n\n" : ""; }
    if (tag === "p") { const t = Array.from(node.childNodes).map(renderInline).join("").trim(); return t ? t + "\n\n" : ""; }
    if (tag === "blockquote") { const i = Array.from(node.childNodes).map((c) => renderBlock(c, listDepth)).join("").trim(); return i ? i.split("\n").map((l) => "> " + l).join("\n") + "\n\n" : ""; }
    if (tag === "ul" || tag === "ol") { const items = []; let idx = 1; for (const child of node.children) if (child.tagName && child.tagName.toLowerCase() === "li") { const prefix = tag === "ol" ? (idx++) + ". " : "- ", indent = "  ".repeat(listDepth), itemParts = []; for (const gc of child.childNodes) { const gt = gc.nodeType === 1 ? gc.tagName.toLowerCase() : ""; if (gt === "ul" || gt === "ol") itemParts.push("\n" + renderBlock(gc, listDepth + 1).replace(/\n+$/, "")); else if (gt === "pre" || gt === "p" || gt === "code-block" || gt === "svg") itemParts.push(renderBlock(gc, listDepth).trim()); else itemParts.push(renderInline(gc)); } const body = itemParts.join("").trim(); if (body) items.push(indent + prefix + body); } return items.length ? items.join("\n") + "\n\n" : ""; }
    if (tag === "table") { const rows = Array.from(node.querySelectorAll("tr")); if (!rows.length) return ""; const lines = []; rows.forEach((tr, ri) => { const cs = Array.from(tr.querySelectorAll("th, td")).map((td) => (td.innerText || td.textContent || "").replace(/\s+/g, " ").trim().replace(/\|/g, "\\|")); if (cs.length) { lines.push("| " + cs.join(" | ") + " |"); if (ri === 0) lines.push("| " + cs.map(() => "---").join(" | ") + " |"); } }); return lines.length ? "\n" + lines.join("\n") + "\n\n" : ""; }
    return tag === "hr" ? "\n---\n\n" : Array.from(node.childNodes).map((c) => renderBlock(c, listDepth)).join("");
  }
  function extractCleanFallbackText(node) { return !node ? "" : (node.nodeType === 3 ? (node.nodeValue || "") : (node.nodeType !== 1 || isThinkingOrChrome(node) ? "" : Array.from(node.childNodes).map(extractCleanFallbackText).join(" "))); }
  let out = normalizeTextLines(renderBlock(root, 0)); if (!out) out = normalizeTextLines(extractCleanFallbackText(root)) || normalizeTextLines(readStrippedInnerText(root));
  return isBareSentinel(out) ? "" : out;
}
"""

_THINKING_TOGGLE_LINE_RE = re.compile(r"^(?:show|hide)\s+thinking(?:\s*(?:process|steps))?(?:\s*[⌄^▾▴▼▲›»]+)?$", re.I)
_BARE_SENTINEL_RE = re.compile(r"^(?:svg|code|gemini\s+said|show\s+thinking|hide\s+thinking|thinking|loading)\.?$", re.I)
_MULTI_NL_RE = re.compile(r"\n{3,}")
_FENCE_RE = re.compile(r"(?m)^[ \t]*`{3,}")

def normalize_stream_text(text: Optional[str]) -> str:
    if not text:
        return ""
    raw = str(text)
    if "\r" in raw:
        raw = raw.replace("\r\n", "\n").replace("\r", "\n")
    if " \n" not in raw and "\t\n" not in raw and "hink" not in raw and "HINK" not in raw and "\x0b" not in raw and "\x0c" not in raw and raw.isascii():
        s = raw.strip()
    elif "thinking" in raw.lower():
        s = "\n".join(ln.rstrip() for ln in raw.split("\n") if not (ln.lstrip()[:1] in "sShH" and _THINKING_TOGGLE_LINE_RE.match(ln.strip()))).strip()
    else:
        s = "\n".join(map(str.rstrip, raw.split("\n"))).strip()
    return _MULTI_NL_RE.sub("\n\n", s) if "\n\n\n" in s else s

def is_bare_extraction_sentinel(text: Optional[str], *, _already_normalized: bool = False) -> bool:
    norm = str(text or "").strip() if _already_normalized else normalize_stream_text(text).strip()
    return bool(norm and len(norm) <= 48 and _BARE_SENTINEL_RE.match(norm))

def _has_odd_fence(text: str) -> bool:
    pos, count, n = text.find("```"), 0, len(text)
    while pos >= 0:
        ls = text.rfind("\n", 0, pos) + 1
        if pos == ls or text[ls:pos].strip(" \t") == "":
            count += 1
        end = pos + 3
        while end < n and text[end] == "`":
            end += 1
        pos = text.find("```", end)
    return (count % 2) == 1

@dataclass
class StreamSettleSnapshot:
    ack: bool
    settled: bool
    stable_hits: int
    stable_span_s: float
    has_content: bool
    normalized_text: str
    last_growth_at: Optional[float]
    grace_entered: bool
    grace_stop_gone_at: Optional[float]
    possible_truncation: bool = False
    stall_recovered: int = 0

class StreamSettleTracker:
    """Unified stream acknowledgement and settle tracker."""
    def __init__(self, *, baseline_count: int = 0, min_stable_hits: int = 3, min_stable_span_s: float = 2.0, fence_stall_span_s: float = 8.0, ttft_s: Optional[float] = None, stream_idle_s: Optional[float] = None, thinking_idle_s: Optional[float] = None, max_wall_s: Optional[float] = None, started_at: Optional[float] = None) -> None:
        self.baseline_count, self.min_stable_hits = max(0, int(baseline_count)), max(1, int(min_stable_hits))
        self.min_stable_span_s = max(0.0, float(min_stable_span_s))
        self.fence_stall_span_s = max(self.min_stable_span_s, float(fence_stall_span_s))
        self.ttft_s = max(0.01, float(ttft_s)) if ttft_s is not None else None
        self.stream_idle_s = max(0.01, float(stream_idle_s)) if stream_idle_s is not None else None
        self.thinking_idle_s = max(0.01, float(thinking_idle_s)) if thinking_idle_s is not None else None
        self.max_wall_s = max(0.01, float(max_wall_s)) if max_wall_s is not None else None
        self.ack = self.settled = self.grace_entered = self._fence_stall_open = self.possible_truncation = self.last_stop_visible = False
        self.stable_hits = self.max_len = self.max_img_count = self.stall_recovered = self.max_response_count = self.max_thoughts_len = 0
        self.stable_span_s, self.normalized_text, self._last_clean_text, self._last_sig, self.last_href = 0.0, "", "", "", ""
        self.started_at = float(started_at) if started_at is not None else None
        self.first_progress_at = self.last_spinner_at = self.last_thoughts_growth_at = None
        self.last_growth_at = self.grace_stop_gone_at = self.last_stop_visible_at = self.thinking_grace_start_at = self._stable_since = self._last_raw_text = self._last_odd_fence = None

    def update(self, *, text: str = "", response_count: int = 0, stop_visible: bool = False, has_spinner: bool = False, img_count: int = 0, now: Optional[float] = None, require_img: bool = False, sig_override: Optional[str] = None, unclosed_fence: Optional[bool] = None, text_len_override: Optional[int] = None, href_or_path: str = "", thoughts_len: int = 0) -> StreamSettleSnapshot:
        t_now = time.monotonic() if now is None else float(now)
        if self.started_at is None:
            self.started_at = t_now
        if type(text) is str and text == self._last_raw_text:
            clean, odd_cached = self._last_clean_text, self._last_odd_fence
        else:
            norm = normalize_stream_text(text)
            clean, odd_cached = ("" if (len(norm) <= 48 and is_bare_extraction_sentinel(norm, _already_normalized=True)) else norm), None
            if type(text) is str:
                self._last_raw_text, self._last_clean_text, self._last_odd_fence = text, clean, None
        self.normalized_text, cnt, imgs = clean, int(response_count or 0), max(0, int(img_count or 0))
        if cnt > self.max_response_count:
            self.max_response_count = cnt
        if isinstance(href_or_path, str) and href_or_path.strip():
            self.last_href = href_or_path.strip()
        self.ack = self.ack or cnt > self.baseline_count or stop_visible
        self.last_stop_visible = bool(stop_visible)
        if stop_visible:
            self.last_stop_visible_at = t_now
        if has_spinner:
            self.last_spinner_at = t_now
        eff_len = max(0, int(text_len_override)) if text_len_override is not None else len(clean)
        has_content = (imgs > 0) if require_img else (eff_len > 0 or bool(clean) or imgs > 0)
        if eff_len > self.max_len or imgs > self.max_img_count:
            self.max_len, self.max_img_count, self.last_growth_at = max(self.max_len, eff_len), max(self.max_img_count, imgs), t_now
            self.thinking_grace_start_at = None
        th_len = max(0, int(thoughts_len or 0))
        if th_len > self.max_thoughts_len:
            self.max_thoughts_len, self.last_thoughts_growth_at = th_len, t_now
        if self.first_progress_at is None and (self.ack or bool(has_spinner) or th_len > 0 or self.max_len > 0 or self.max_img_count > 0):
            self.first_progress_at = t_now
        if stop_visible or has_spinner:
            self.grace_entered = self.grace_entered or self.max_len > 0 or self.max_img_count > 0 or self.last_growth_at is not None
            self.grace_stop_gone_at = None
        elif self.grace_entered and self.grace_stop_gone_at is None:
            self.grace_stop_gone_at = t_now
        in_settle = self.ack and not stop_visible and not has_spinner and has_content
        if unclosed_fence is not None:
            odd = bool(unclosed_fence)
        elif in_settle or (self._fence_stall_open and has_content):
            if odd_cached is None:
                odd_cached = _has_odd_fence(clean)
                if type(text) is str and text == self._last_raw_text:
                    self._last_odd_fence = odd_cached
            odd = odd_cached
        else:
            odd = False
        if not odd and has_content and self._fence_stall_open:
            self.stall_recovered += 1
            self._fence_stall_open = self.possible_truncation = False
        if in_settle:
            if odd:
                self._fence_stall_open = True
            else:
                self.possible_truncation = False
            sig = sig_override if sig_override is not None else (eff_len, imgs, clean)
            if sig == self._last_sig and self._stable_since is not None:
                self.stable_hits, self.stable_span_s = self.stable_hits + 1, max(0.0, t_now - self._stable_since)
            else:
                self._last_sig, self.stable_hits, self._stable_since, self.stable_span_s = sig, 1, t_now, 0.0
            self.settled = self.stable_hits >= self.min_stable_hits and self.stable_span_s >= (self.fence_stall_span_s if odd else self.min_stable_span_s)
            if self.settled and odd:
                self.possible_truncation = True
        else:
            self._last_sig, self.stable_hits, self._stable_since, self.stable_span_s, self.settled = "", 0, None, 0.0, False
        return StreamSettleSnapshot(self.ack, self.settled, self.stable_hits, self.stable_span_s, has_content, self.normalized_text, self.last_growth_at, self.grace_entered, self.grace_stop_gone_at, self.possible_truncation, self.stall_recovered)

    def check_watchdog(self, now: float, *, has_spinner: bool = False, thinking_active: Optional[bool] = None) -> Optional[Dict[str, Any]]:
        """Evaluate 3-tier streaming watchdog (max_wall, ttft, stream_idle)."""
        if self.settled:
            return None
        t_now = float(now)
        t0 = t_now if self.started_at is None else self.started_at
        if self.max_wall_s is not None and (t_now - t0) >= self.max_wall_s:
            return {"phase": "max_wall", "reason": "max_wall_timeout", "elapsed_s": round(t_now - t0, 3), "limit_s": self.max_wall_s}
        if self.ttft_s is not None and self.first_progress_at is None and (t_now - t0) >= self.ttft_s:
            return {"phase": "ttft", "reason": "ttft_timeout", "elapsed_s": round(t_now - t0, 3), "limit_s": self.ttft_s}
        if self.stream_idle_s is not None and self.last_growth_at is not None:
            eff_thinking = bool(thinking_active) if thinking_active is not None else (bool(has_spinner) or (self.last_thoughts_growth_at is not None and (t_now - self.last_thoughts_growth_at) <= 15.0))
            eff_idle = (self.thinking_idle_s if self.thinking_idle_s is not None else self.stream_idle_s * 1.5) if eff_thinking else self.stream_idle_s
            idle_s = t_now - self.last_growth_at
            if idle_s >= eff_idle:
                return {"phase": "stream_idle", "reason": "thinking_idle_timeout" if eff_thinking else "stream_idle_timeout", "elapsed_s": round(idle_s, 3), "limit_s": eff_idle}
        return None

STREAM_SETTLE_TRACKER_JS = "() => {\n" + _JS_THINKING_CORE + r"""
  const normalizeThinkingText = normalizeTextLines;
  function hasUnclosedCodeFence(cleanText) { const m = String(cleanText || "").match(/^[ \t]*`{3,}/gm); return Boolean(m && (m.length % 2 === 1)); }
  function extractCleanResponseText(root) {
    if (!root) return "";
    function walk(node) { if (!node) return ""; if (node.nodeType === 3) return node.nodeValue || ""; if (node.nodeType !== 1 || isChromeNode(node)) return ""; const tag = node.tagName ? node.tagName.toLowerCase() : ""; if (tag === "svg" && node.hasAttribute && node.hasAttribute("viewBox")) return "[svg:" + (node.innerHTML ? node.innerHTML.length : 0) + "]"; return Array.from(node.childNodes).map(walk).join((tag === "p" || tag === "div" || tag === "li" || tag === "pre") ? "\n" : ""); }
    const walked = normalizeThinkingText(walk(root)); if (walked) return BARE_SENTINEL_RE.test(walked) ? "" : walked;
    const raw = normalizeThinkingText(readStrippedInnerText(root)); return (!raw || BARE_SENTINEL_RE.test(raw)) ? "" : raw;
  }
  function createStreamSettleTracker(opts) {
    const o = opts || {}, baselineCount = Math.max(0, Number(o.baselineCount || 0)), minStableHits = Math.max(1, Number(o.minStableHits || 3)), minStableSpanMs = Math.max(0, Number(o.minStableSpanMs !== undefined ? o.minStableSpanMs : 2000)), fenceStallSpanMs = Math.max(minStableSpanMs, Number(o.fenceStallSpanMs !== undefined ? o.fenceStallSpanMs : 8000));
    const tracker = {
      ack: false, settled: false, stableHits: 0, stableSpanMs: 0, stableSince: 0, lastSig: "", maxLen: 0, maxImgCnt: 0, lastGrowthAt: 0, graceEntered: false, graceStopGoneAt: 0, fenceStallOpen: false, stallRecovered: 0, possibleTruncation: false,
      update: function (sample) {
        const p = sample || {}, now = Number(p.now !== undefined ? p.now : Date.now()), count = Number(p.count || 0), stopVisible = Boolean(p.stopActive || p.stopVisible), hasSpinner = Boolean(p.hasSpinner), imgCnt = Math.max(0, Number(p.imgCnt || p.imgCount || 0)), svgCnt = Math.max(0, Number(p.svgCnt || 0));
        const normText = normalizeThinkingText(p.text || ""), sentinel = normText ? BARE_SENTINEL_RE.test(normText) : false, cleanText = sentinel ? "" : normText, curLen = cleanText ? cleanText.length : (sentinel ? 0 : Number(p.len || 0));
        if (count > baselineCount || stopVisible) tracker.ack = true;
        const hasContent = p.requireImg ? (imgCnt > 0) : (curLen > 0 || imgCnt > 0 || svgCnt > 0);
        if (curLen > tracker.maxLen || imgCnt > tracker.maxImgCnt) { tracker.maxLen = Math.max(tracker.maxLen, curLen); tracker.maxImgCnt = Math.max(tracker.maxImgCnt, imgCnt); tracker.lastGrowthAt = now; }
        if (stopVisible || hasSpinner) { if (tracker.maxLen > 0 || tracker.maxImgCnt > 0 || tracker.lastGrowthAt > 0) tracker.graceEntered = true; tracker.graceStopGoneAt = 0; } else if (tracker.graceEntered && !tracker.graceStopGoneAt) tracker.graceStopGoneAt = now;
        const oddFence = p.unclosedFence !== undefined ? Boolean(p.unclosedFence) : hasUnclosedCodeFence(cleanText);
        if (tracker.ack && !stopVisible && !hasSpinner && hasContent) {
          if (oddFence) tracker.fenceStallOpen = true; else { if (tracker.fenceStallOpen) { tracker.stallRecovered += 1; tracker.fenceStallOpen = false; } tracker.possibleTruncation = false; }
          const sig = p.sig !== undefined ? String(p.sig) : (curLen + ":" + imgCnt + ":" + svgCnt + ":" + cleanText);
          if (sig === tracker.lastSig && tracker.stableSince > 0) { tracker.stableHits += 1; tracker.stableSpanMs = Math.max(0, now - tracker.stableSince); } else { tracker.lastSig = sig; tracker.stableHits = 1; tracker.stableSince = now; tracker.stableSpanMs = 0; }
          tracker.settled = tracker.stableHits >= minStableHits && tracker.stableSpanMs >= (oddFence ? fenceStallSpanMs : minStableSpanMs);
          if (tracker.settled && oddFence) tracker.possibleTruncation = true;
        } else {
          if (!oddFence && hasContent && tracker.fenceStallOpen) { tracker.stallRecovered += 1; tracker.fenceStallOpen = false; tracker.possibleTruncation = false; }
          tracker.lastSig = ""; tracker.stableHits = 0; tracker.stableSince = 0; tracker.stableSpanMs = 0; tracker.settled = false;
        }
        return { ack: tracker.ack, settled: tracker.settled, stableHits: tracker.stableHits, stableSpanMs: tracker.stableSpanMs, hasContent, normalizedText: cleanText, lastGrowthAt: tracker.lastGrowthAt, graceEntered: tracker.graceEntered, graceStopGoneAt: tracker.graceStopGoneAt, possibleTruncation: tracker.possibleTruncation, stallRecovered: tracker.stallRecovered };
      },
    };
    return tracker;
  }
  return { normalizeThinkingText, isBareSentinel, isExplicitlyHidden, hasUnclosedCodeFence, extractCleanResponseText, createStreamSettleTracker };
}
"""

class WebRelayError(RuntimeError):
    pass

class WebRelayCircuitOpenError(WebRelayError):
    def __init__(self, message: str, *, reason: str = "", remaining_s: float = 0.0, remediation: str = "", audit: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.reason = str(reason or "")
        self.remaining_s = float(remaining_s or 0.0)
        self.remediation = str(remediation or "")
        self.audit = dict(audit) if isinstance(audit, dict) else {}

class WebRelayAuthError(WebRelayError):
    pass

class WebRelayUploadError(WebRelayError):
    pass

class WebRelayTimeoutError(WebRelayError):
    def __init__(self, message: str, *, partial_md: str = "", partial_chars: Optional[int] = None, chat_url: str = "", timeout_s: Optional[int] = None, task_id: str = "", phase: str = "") -> None:
        super().__init__(message)
        self.partial_md = str(partial_md or "")
        self.partial_chars = int(partial_chars) if partial_chars is not None else len(self.partial_md)
        self.chat_url, self.timeout_s, self.task_id = str(chat_url or ""), (int(timeout_s) if timeout_s is not None else None), str(task_id or "")
        self.phase = str(phase or "")

def _parse_pos_float_env(env: Mapping[str, str], name: str) -> Optional[float]:
    raw = str(env.get(name) or "").strip()
    if not raw:
        return None
    with contextlib.suppress(TypeError, ValueError):
        val = float(raw)
        if math.isfinite(val) and val > 0.0:
            return max(0.01, val)
    return None

def resolve_stream_watchdog_budgets(model: Optional[str] = None, thinking: Optional[str] = None, timeout_seconds: Optional[float] = None, *, env: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    """Compute 3-tier streaming watchdog budgets (ttft_s, stream_idle_s, thinking_idle_s, max_wall_s)."""
    se = os.environ if env is None else env
    heavy = is_heavy_model_request(model, thinking)
    ml, tl = str(model or "").strip().lower(), str(thinking or "").strip().lower()
    neon_or_xhigh = ("neon" in ml) or tl in ("xhigh", "extra high", "extra-high")
    ttft_s = _parse_pos_float_env(se, "AGY_BRIDGE_TTFT_S") or (DEFAULT_TTFT_HEAVY_S if heavy else DEFAULT_TTFT_LIGHT_S)
    env_idle = _parse_pos_float_env(se, "AGY_BRIDGE_STREAM_IDLE_S")
    stream_idle_s = env_idle if env_idle is not None else DEFAULT_WATCHDOG_IDLE_S
    env_think = _parse_pos_float_env(se, "AGY_BRIDGE_THINKING_IDLE_S")
    base_think_idle = DEFAULT_WATCHDOG_NEON_THINKING_IDLE_S if neon_or_xhigh else DEFAULT_WATCHDOG_THINKING_IDLE_S
    thinking_idle_s = env_think if env_think is not None else (round(stream_idle_s * 1.5, 3) if env_idle is not None else base_think_idle)
    env_wall = _parse_pos_float_env(se, "AGY_BRIDGE_MAX_WALL_S")
    base_wall = DEFAULT_MAX_WALL_HEAVY_S if heavy else DEFAULT_MAX_WALL_LIGHT_S
    if env_wall is not None:
        max_wall_s, max_wall_strict = float(env_wall), True
    elif timeout_seconds is not None and float(timeout_seconds) > 0.0:
        max_wall_s, max_wall_strict = float(timeout_seconds), False
    else:
        max_wall_s, max_wall_strict = float(base_wall), False
    return {"ttft_s": float(ttft_s), "stream_idle_s": float(stream_idle_s), "thinking_idle_s": float(thinking_idle_s), "max_wall_s": float(max_wall_s), "max_wall_strict": bool(max_wall_strict), "is_heavy": bool(heavy)}


def classify_thinking_dom_health(*, href: str = "", dom_health: Any = None, banner_text: str = "") -> Optional[Dict[str, Any]]:
    """Classify terminal DOM/URL health anomalies during streaming or thinking."""
    dh = dom_health if isinstance(dom_health, Mapping) else {}
    eff_href = str(dh.get("href") if isinstance(dh.get("href"), str) and dh.get("href") else href or "").strip()
    href_low = eff_href.lower()
    auth_raw = str(dh.get("auth") or "").strip() if isinstance(dh.get("auth"), str) else ""
    has_auth_gate = bool(dh.get("authGate")) if isinstance(dh.get("authGate"), bool) else False
    raw_banner = str(dh.get("banner") if isinstance(dh.get("banner"), str) and dh.get("banner") else banner_text or "").strip()
    raw_body = str(dh.get("bodyText") or dh.get("body_text") or dh.get("errorText") or "").strip()
    if net_err := _detect_chrome_network_error(url=eff_href, body_text=raw_body or raw_banner, err_text=auth_raw):
        return {
            "status": "chrome_network_error",
            "auth_error": False,
            "trip_breaker": True,
            "circuit_open": True,
            "ttl_s": DEFAULT_CHROME_NETWORK_BREAKER_TTL_S,
            "reason": f"chrome_network_error:{net_err}",
            "detail": (eff_href or raw_body or raw_banner or net_err)[:240],
        }
    banner_low = raw_banner.lower()
    if "sorry/index" in href_low or bool(re.search(r"/sorry(?:/|$|[?#])", href_low)) or auth_raw.startswith("sorry:"):
        return {"status": "auth_error", "auth_error": True, "trip_breaker": True, "reason": "google_sorry_captcha", "detail": f"sorry_redirect:{eff_href[:240]}"}
    if any(tok in href_low for tok in ("accounts.google.com", "/servicelogin", "/signin")) or auth_raw.startswith(("redirect:", "auth_gate:")) or has_auth_gate:
        return {"status": "auth_error", "auth_error": True, "trip_breaker": False, "reason": "auth_redirect_or_gate", "detail": auth_raw or f"redirected_to_auth:{eff_href[:240]}"}
    if raw_banner and any(p in banner_low for p in _DOM_HEALTH_BANNER_PHRASES):
        is_unusual = "unusual traffic" in banner_low
        return {"status": "dom_error_banner", "auth_error": is_unusual, "trip_breaker": is_unusual, "reason": "google_sorry_captcha" if is_unusual else "dom_error_banner", "detail": raw_banner[:240]}
    return None


class ThinkingHealthMonitor:
    """Tracks <=10s DOM health probes and 0-token stopped-tab fast-fail during thinking/streaming."""

    def __init__(self, *, probe_interval_s: float = DEFAULT_THINKING_HEALTH_PROBE_INTERVAL_S, zero_stopped_fail_s: float = DEFAULT_THINKING_ZERO_STOPPED_FAIL_S, min_zero_checks: int = 2) -> None:
        self.probe_interval_s = max(0.5, float(probe_interval_s))
        self.zero_stopped_fail_s = max(1.0, float(zero_stopped_fail_s))
        self.min_zero_checks = max(1, int(min_zero_checks))
        self.last_probe_at: Optional[float] = None
        self.zero_stopped_since: Optional[float] = None
        self.zero_stopped_checks: int = 0
        self._last_thoughts_len: int = 0
        self.last_thoughts_growth_at: Optional[float] = None

    def should_probe(self, eff_now: float) -> bool:
        return self.last_probe_at is None or (float(eff_now) - self.last_probe_at) >= self.probe_interval_s

    def record_probe(self, eff_now: float) -> None:
        self.last_probe_at = float(eff_now)

    def update(self, *, eff_now: float, tracker: StreamSettleTracker, stop_active: bool, has_spinner: bool, thoughts_len: int = 0, extra_output_count: int = 0, probed_this_tick: bool = False) -> Tuple[bool, Optional[Dict[str, Any]]]:
        t_now = float(eff_now)
        th_len = max(0, int(thoughts_len or 0))
        thoughts_grew_now = th_len > self._last_thoughts_len and (self._last_thoughts_len > 0 or bool(stop_active) or bool(has_spinner))
        if th_len > self._last_thoughts_len:
            self._last_thoughts_len = th_len
            if thoughts_grew_now:
                self.last_thoughts_growth_at = t_now
        has_output = tracker.max_len > 0 or tracker.max_img_count > 0 or int(extra_output_count or 0) > 0
        thinking_active = bool(has_spinner) or thoughts_grew_now or (bool(stop_active) and not has_output)
        is_stopped_zero = (not stop_active) and (not thinking_active) and (not has_output) and (tracker.first_progress_at is not None)
        if is_stopped_zero:
            if self.zero_stopped_since is None:
                self.zero_stopped_since = t_now
                self.zero_stopped_checks = 1
            elif probed_this_tick:
                self.zero_stopped_checks += 1
            elapsed = t_now - self.zero_stopped_since
            if self.zero_stopped_checks >= self.min_zero_checks and elapsed >= self.zero_stopped_fail_s:
                return thinking_active, {"phase": "thinking_dead_tab", "reason": "zero_token_stopped_tab", "elapsed_s": round(elapsed, 3), "limit_s": self.zero_stopped_fail_s, "checks": self.zero_stopped_checks}
        else:
            self.zero_stopped_since = None
            self.zero_stopped_checks = 0
        return thinking_active, None

def suggested_retry_timeout(current_timeout_s: float) -> int:
    with contextlib.suppress(TypeError, ValueError):
        cur = max(0, int(round(float(current_timeout_s))))
        return 300 if cur < 300 else (min(900, ((cur + 179) // 60) * 60) if cur < 900 else cur)
    return 300

def resolve_cdp_connect_timeout_ms(wait_allow_seconds: float, *, allow_pending: bool = False, connect_timeout_s: Optional[float] = None) -> int:
    eff = float(connect_timeout_s) if connect_timeout_s is not None else (max(1.0, float(wait_allow_seconds)) if allow_pending else min(max(1.0, float(wait_allow_seconds)), DEFAULT_CDP_CONNECT_TIMEOUT_SECONDS))
    return max(1000, int(eff * 1000.0))

def _format_timeout_recovery_hint(*, base_msg, task_id, timeout_s, chat_url="", partial_chars=0):
    mid = [f"Captured {partial_chars} chars of partial Markdown"] if partial_chars > 0 else []
    return ". ".join([base_msg.rstrip("."), *mid, f"chat_url={redact_ws_url(chat_url) or '<unavailable>'}", f"Retry with --timeout {suggested_retry_timeout(timeout_s)} (current {int(timeout_s)}s)", f"or recover without rerunning via `agy-bridge pull-doc --task-id {task_id} --latest --collect` or Copy + `agy-bridge submit --task-id {task_id} --clipboard && agy-bridge collect --task-id {task_id}`"]) + "."

@dataclass(frozen=True)
class DevToolsActivePort:
    port: int
    ws_path: str
    @property
    def browser_ws_url(self) -> str:
        return f"ws://127.0.0.1:{self.port}{self.ws_path}"
    @property
    def redacted_ws_url(self) -> str:
        return redact_ws_url(self.browser_ws_url) or ""

def redact_ws_url(url: Optional[str]) -> Optional[str]:
    return None if url is None else _DEVTOOLS_REDACT_RE.sub(r"\1<redacted>", str(url))

def _devtools_active_port_candidates(*, platform=None, home_dir=None, wsl_users_root=None):
    is_wsl = bool(os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"))
    if not is_wsl:
        with contextlib.suppress(OSError):
            is_wsl = "microsoft" in Path("/proc/version").read_text(encoding="utf-8", errors="replace").lower()
    return [Path(p) for p in _shared_devtools_cands(platform=platform, home_dir=home_dir, wsl_users_root=wsl_users_root if (wsl_users_root is not None or is_wsl) else Path("/nonexistent_wsl_root"), include_override=False)]

def _resolve_active_port_file(active_port_file=None):
    if active_port_file is not None:
        return Path(active_port_file).expanduser()
    for cur in (DEFAULT_DEVTOOLS_ACTIVE_PORT_FILE, HOST_DEVTOOLS_ACTIVE_PORT):
        if cur != _ORIG_HOST_DEVTOOLS_ACTIVE_PORT:
            return Path(cur).expanduser()
    primary = Path(HOST_DEVTOOLS_ACTIVE_PORT).expanduser()
    return primary if primary.is_file() else next((c for c in _devtools_active_port_candidates() if c.is_file()), primary)

def read_devtools_active_port(path: Optional[Union[str, Path]] = None) -> Optional[DevToolsActivePort]:
    p = _bridge_util.parse_devtools_active_port(_resolve_active_port_file(path))
    return DevToolsActivePort(p[0], p[1]) if p is not None else None

def _probe_cdp_target_tcp(target_url, timeout=1.0):
    if not (raw := str(target_url or "").strip()):
        return False, "empty CDP target URL"
    try:
        p = urllib.parse.urlparse(raw)
    except Exception:
        return True, "unparsed_target"
    if (p.hostname or "").lower() in _LOOPBACK_HOSTS and p.port is not None:
        ok = _probe_tcp_loopback(p.port, max(0.05, float(timeout)))
        return ok, f"loopback port {p.port} {'listening' if ok else 'is closed/unreachable'}"
    return True, "non_loopback_or_no_port"

def _probe_cdp_http_status(cdp_url, timeout=DEFAULT_STATUS_PROBE_TIMEOUT_SECONDS):
    url = cdp_url.rstrip("/") + "/json/version"
    try:
        with _loopback_opener().open(urllib.request.Request(url, method="GET"), timeout=timeout) as resp:
            if not (200 <= (st := getattr(resp, "status", 200)) < 300):
                return st, None, f"HTTP {st} from {url}"
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return st, (data if isinstance(data, dict) else {"raw": data}), ""
    except urllib.error.HTTPError as exc:
        return exc.code, None, f"HTTP {exc.code}: {exc.reason}"
    except Exception as exc:
        return None, None, str(exc)

def _fetch_cdp_version(cdp_url, timeout=2.0):
    st, data, _ = _probe_cdp_http_status(cdp_url, timeout)
    return data if (st is not None and 200 <= st < 300) else None

_ORIG_FETCH_CDP_VERSION = _fetch_cdp_version

def _discover_cdp_endpoint_with_version(cdp_url=DEFAULT_CDP_URL, active_port_file=None, timeout=DEFAULT_STATUS_PROBE_TIMEOUT_SECONDS, allow_remote=False):
    def _r(state="unreachable", ok=False, ws=None, rws=None, src=None, port=None, det="", ver=None):
        return {"state": state, "reachable": ok, "browser_ws_url": ws, "redacted_ws_url": rws, "source": src, "port": port, "detail": det}, ver
    try:
        parsed = urllib.parse.urlsplit((cdp_url or "").strip())
    except ValueError as exc:
        return _r("invalid_endpoint", det=f"Invalid CDP URL: {exc}")
    scheme, host, tcp_to = parsed.scheme.lower(), (parsed.hostname or "").lower(), min(0.8, max(0.2, float(timeout)))
    if scheme not in ("http", "https", "ws", "wss") or not host:
        return _r("invalid_endpoint", det=f"Unsupported or malformed CDP URL scheme: {redact_ws_url(cdp_url)}")
    if not allow_remote and host not in _LOOPBACK_HOSTS:
        return _r("invalid_endpoint", port=parsed.port, det=f"Refusing non-loopback CDP endpoint host: {host}")
    if scheme in ("ws", "wss"):
        if (wp := parsed.port) is None or not (1 <= wp <= 65535):
            return _r("invalid_endpoint", rws=redact_ws_url(cdp_url), src="explicit_ws", port=wp, det="Explicit WebSocket CDP URL must specify a valid port")
        ok = (allow_remote and host not in _LOOPBACK_HOSTS) or _probe_tcp_loopback(wp, tcp_to)
        return _r("ws_available" if ok else "unreachable", ok, cdp_url.strip() if ok else None, redact_ws_url(cdp_url.strip()), "explicit_ws", wp, "" if ok else f"Explicit WebSocket port {wp} is not listening")
    hp = parsed.port or (443 if scheme == "https" else 80)
    if _fetch_cdp_version is not _ORIG_FETCH_CDP_VERSION:
        http_data = _fetch_cdp_version(cdp_url, timeout=timeout)
        st, err = (200 if http_data is not None else None), ("" if http_data is not None else "CDP HTTP endpoint unavailable")
    else:
        st, http_data, err = _probe_cdp_http_status(cdp_url, timeout)
    if st is not None and 200 <= st < 300:
        cws = None
        if isinstance(raw_ws := (http_data.get("webSocketDebuggerUrl") if isinstance(http_data, dict) else None), str) and raw_ws.strip():
            with contextlib.suppress(ValueError):
                wp = urllib.parse.urlsplit(cand := raw_ws.strip())
                if wp.scheme.lower() in ("ws", "wss") and wp.hostname and (allow_remote or wp.hostname.lower() in _LOOPBACK_HOSTS):
                    cws = cand
            if cws is None:
                return _r("invalid_endpoint", src="http_json_version", port=hp, det="Refusing non-loopback or invalid webSocketDebuggerUrl from /json/version")
        return _r("http_ok", True, cws, redact_ws_url(cws), "http_json_version", hp, ver=http_data)
    if st == 403:
        return _r("permission_blocked", src="http_json_version", port=hp, det="permission_blocked: Chrome Allow popup pending")
    dtp_p = _resolve_active_port_file(active_port_file)
    if (dtp := read_devtools_active_port(dtp_p)) is not None:
        ok = _probe_tcp_loopback(dtp.port, tcp_to)
        return _r("ws_available" if ok else "stale", ok, dtp.browser_ws_url if ok else None, dtp.redacted_ws_url, "DevToolsActivePort", dtp.port, ("HTTP /json/version returned 404; discovered live DevToolsActivePort" if st == 404 else "Discovered live DevToolsActivePort") if ok else f"DevToolsActivePort port {dtp.port} is not listening (stale)")
    return _r("invalid_endpoint" if dtp_p.exists() else "unreachable", src="DevToolsActivePort" if dtp_p.exists() else None, port=hp, det="DevToolsActivePort exists but failed validation" if dtp_p.exists() else (f"HTTP 404 at {cdp_url}/json/version and no DevToolsActivePort" if st == 404 else (err or f"CDP endpoint {cdp_url} unreachable")))

def discover_cdp_endpoint(cdp_url: str = DEFAULT_CDP_URL, active_port_file: Optional[Path] = None, timeout: float = DEFAULT_STATUS_PROBE_TIMEOUT_SECONDS, allow_remote: bool = False) -> Dict[str, Any]:
    return _discover_cdp_endpoint_with_version(cdp_url, active_port_file, timeout, allow_remote)[0]

def _parse_gemini_route_parts(url):
    path = "/"
    with contextlib.suppress(ValueError):
        path = urllib.parse.urlsplit(str(url or "").strip()).path or "/"
    ma, mc = _GEMINI_USER_PREFIX_RE.match(path), _GEMINI_ROUTE_CID_RE.search(path)
    return path, (ma.group(1).split("/")[-1] if ma else "0"), (mc.group(1) if mc else None)

def classify_gemini_url_transition(start_url: str, current_url: str) -> str:
    cur_path, cur_acct, cur_cid = _parse_gemini_route_parts(current_url)
    if _GEMINI_EXCLUDED_USAGE_RE.match(cur_path):
        return "EXCLUDED_ROUTE"
    _, start_acct, start_cid = _parse_gemini_route_parts(start_url)
    return "ACCOUNT_SWITCH" if start_acct != cur_acct else ("SAME_CONVERSATION" if (start_cid is None or start_cid == cur_cid) else "NAV_HIJACK")

def infer_gemini_route(tab_urls: Sequence[str], explicit_url: Optional[str] = None) -> Dict[str, Any]:
    def _route(prefix, src, clean=None):
        return {"origin": "https://gemini.google.com", "account_prefix": prefix, "clean_url": clean or f"https://gemini.google.com{prefix}/app", "source": src}
    if explicit_url is not None and (raw := str(explicit_url).strip()) and raw.upper() != "AUTO":
        try:
            p = urllib.parse.urlsplit(raw)
        except ValueError as exc:
            raise WebRelayError(f"Invalid explicit Gemini URL: {exc}") from exc
        if p.scheme.lower() != "https" or (p.hostname or "").lower() != "gemini.google.com":
            raise WebRelayError(f"Explicit Gemini URL must use https://gemini.google.com (got: {raw})")
        if _GEMINI_EXCLUDED_USAGE_RE.match(path := p.path or "/app"):
            raise WebRelayError(f"Explicit Gemini URL points to excluded route: {raw}")
        prefix = m.group(1) if (m := _GEMINI_USER_PREFIX_RE.match(path)) else ""
        return _route(prefix, "explicit", f"https://gemini.google.com{path}" if "/gem/" in path else None)
    for raw_url in tab_urls:
        if isinstance(raw_url, str) and raw_url.strip():
            with contextlib.suppress(ValueError):
                p = urllib.parse.urlsplit(raw_url.strip())
                if p.scheme.lower() == "https" and (p.hostname or "").lower() == "gemini.google.com" and not _GEMINI_EXCLUDED_USAGE_RE.match(p.path or "") and (m := _GEMINI_APP_PATH_RE.match(p.path or "")):
                    return _route(m.group("prefix") or "", "existing_tab")
    return _route("", "generic_app", DEFAULT_GEMINI_URL)

def prepare_upload_spec(source_path: Path, staging_dir: Path) -> Dict[str, Any]:
    src, stg = Path(source_path).expanduser().resolve(), Path(staging_dir).expanduser().resolve()
    if not src.is_file() or src.stat().st_size <= 0:
        raise WebRelayUploadError(f"Attachment file missing or empty: {src.name}")
    stg.mkdir(parents=True, exist_ok=True)
    if src.suffix.lower() not in {".md", ".markdown"}:
        return {"source_path": str(src), "upload_path": str(src), "display_name": src.name, "mime_type": mimetypes.guess_type(src.name)[0] or "text/plain", "is_temp_copy": False}
    base = "agy-code-snapshot" if (src.stem.upper() == "SNAPSHOT" or "code_snapshot" in src.stem.lower()) else (re.sub(r"[^A-Za-z0-9._-]+", "-", src.stem).strip("-") or "agy-attachment")
    dest, n = (stg / f"{base}.txt").resolve(), 2
    while dest.exists():
        dest, n = (stg / f"{base}-{n}.txt").resolve(), n + 1
    try:
        dest.relative_to(stg)
    except ValueError as exc:
        raise WebRelayUploadError("Staged upload path escaped staging directory") from exc
    dest.write_text(src.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
    return {"source_path": str(src), "upload_path": str(dest), "display_name": dest.name, "mime_type": "text/plain", "is_temp_copy": True}

def _is_text_attachment(path):
    if (ext := path.suffix.lower()) in _BUNDLE_BINARY_EXTS:
        return False
    if ext in _BUNDLE_TEXT_EXTS:
        return True
    with contextlib.suppress(OSError, UnicodeDecodeError):
        if b"\x00" not in (sample := path.read_bytes()[:4096]):
            sample.decode("utf-8")
            return True
    return False

def prepare_upload_specs(file_paths: Sequence[Path], staging_dir: Path, *, skip_missing: bool = True) -> Tuple[List[Dict[str, Any]], int]:
    (stg := Path(staging_dir).expanduser().resolve()).mkdir(parents=True, exist_ok=True)
    uniq, seen, chars = [], set(), 0
    for rp in file_paths:
        if rp is None or (k := str(res := Path(rp).expanduser().resolve())) in seen:
            continue
        if not res.is_file() or res.stat().st_size <= 0:
            if not skip_missing:
                raise WebRelayUploadError(f"Attachment file missing or empty: {res.name}")
            continue
        seen.add(k)
        uniq.append(res)
        with contextlib.suppress(OSError):
            chars += len(res.read_text(encoding="utf-8", errors="replace"))
    if not uniq:
        return [], 0
    txts, rest, specs = [p for p in uniq if _is_text_attachment(p)], [p for p in uniq if not _is_text_attachment(p)], []
    if len(txts) > 1:
        with contextlib.suppress(ValueError):
            bp = network_profile.build_single_txt_bundle(txts, stg)
            specs.append({"source_path": str(txts[0]), "source_paths": [str(p) for p in txts], "upload_path": str(bp), "display_name": bp.name, "mime_type": "text/plain", "is_temp_copy": True, "is_bundle": True})
            txts = []
    return [*specs, *(prepare_upload_spec(tp, stg) for tp in (*txts, *rest))], chars

def cleanup_upload_specs(specs: Sequence[Dict[str, Any]]) -> None:
    for spec in specs:
        if isinstance(spec, dict) and spec.get("is_temp_copy") and spec.get("upload_path"):
            with contextlib.suppress(OSError):
                Path(str(spec["upload_path"])).unlink(missing_ok=True)

def score_file_input(attrs: Dict[str, Any]) -> int:
    if not isinstance(attrs, dict) or attrs.get("disabled") or str(attrs.get("type") or "file").strip().lower() not in ("", "file"):
        return -1
    toks = [t.strip() for t in str(attrs.get("accept") or "").strip().lower().split(",") if t.strip()]
    is_gen = (not toks) or ("*/*" in toks)
    if toks and not is_gen and not any(t in _TEXT_OR_DOC_TOKENS or t.startswith("text/") for t in toks) and all(t.startswith("image/") or t in _IMAGE_ONLY_TOKENS for t in toks):
        return -1
    return 10 + (50 if any(t in {".txt", "text/plain", "text/*"} for t in toks) else (30 if is_gen else 0)) + (25 if (attrs.get("in_composer") or attrs.get("inside_composer")) else 0) + (10 if "hidden-file-input" in str(attrs.get("class_name") or attrs.get("class") or "") else 0) + (5 if attrs.get("multiple") else 0)

def choose_file_input(candidates: Sequence[Dict[str, Any]]) -> int:
    best = (-1, 0, -1)
    for i, c in enumerate(candidates):
        if (s := score_file_input(c)) > best[0]:
            best = (s, -i, i)
    return best[2]

_LOOPBACK_NO_PROXY_LOCK = threading.Lock()
_LOOPBACK_NO_PROXY_DEPTH = 0
_LOOPBACK_NO_PROXY_SAVED: Dict[str, Optional[str]] = {}

@contextlib.contextmanager
def _loopback_no_proxy_env():
    global _LOOPBACK_NO_PROXY_DEPTH, _LOOPBACK_NO_PROXY_SAVED
    proxy_keys = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
    no_proxy_keys = ("NO_PROXY", "no_proxy")
    with _LOOPBACK_NO_PROXY_LOCK:
        if _LOOPBACK_NO_PROXY_DEPTH == 0:
            _LOOPBACK_NO_PROXY_SAVED = {k: os.environ.get(k) for k in (*no_proxy_keys, *proxy_keys)}
            for k in proxy_keys:
                os.environ.pop(k, None)
            for k in no_proxy_keys:
                orig = _LOOPBACK_NO_PROXY_SAVED[k]
                os.environ[k] = ",".join(dict.fromkeys([*(p.strip() for p in (orig or "").split(",") if p.strip()), "127.0.0.1", "localhost", "::1"]))
        _LOOPBACK_NO_PROXY_DEPTH += 1
    try:
        yield
    finally:
        with _LOOPBACK_NO_PROXY_LOCK:
            _LOOPBACK_NO_PROXY_DEPTH = max(0, _LOOPBACK_NO_PROXY_DEPTH - 1)
            if _LOOPBACK_NO_PROXY_DEPTH == 0:
                saved = _LOOPBACK_NO_PROXY_SAVED
                _LOOPBACK_NO_PROXY_SAVED = {}
                for k, orig in saved.items():
                    if orig is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = orig

def detect_display_env() -> Dict[str, str]:
    env = os.environ.copy()
    if not env.get("DISPLAY") and (x11 := Path("/tmp/.X11-unix")).is_dir():
        with contextlib.suppress(OSError):
            if (x11 / "X1").exists():
                env["DISPLAY"] = ":1"
            elif socks := sorted(int(e.name[1:]) for e in x11.iterdir() if e.name.startswith("X") and e.name[1:].isdigit()):
                env["DISPLAY"] = f":{socks[0]}"
    if not env.get("XAUTHORITY"):
        for c in ([Path(f"/run/user/{os.getuid()}/gdm/Xauthority")] if hasattr(os, "getuid") else []) + [Path.home() / ".Xauthority"]:
            with contextlib.suppress(OSError):
                if c.is_file():
                    env["XAUTHORITY"] = str(c)
                    break
    return env

def _find_chrome_binary():
    for c in CHROME_BINARY_CANDIDATES:
        p = c if os.path.isabs(c) else shutil.which(c)
        if p and os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    raise WebRelayError("Google Chrome binary not found (checked /opt/google/chrome/chrome and google-chrome in PATH).")

def _iter_chrome_processes(proc_root: Union[str, Path] = "/proc"):
    out = []
    def _add(pid, args):
        if args and any(t in os.path.basename(args[0]).lower() for t in ("chrome", "chromium")):
            out.append((pid, args))
    pr = Path(proc_root)
    if pr.is_dir():
        with contextlib.suppress(OSError), os.scandir(str(pr)) as it:
            for e in it:
                if e.name.isdigit():
                    with contextlib.suppress(OSError):
                        _add(int(e.name), [p.decode("utf-8", errors="replace") for p in Path(e.path, "cmdline").read_bytes().split(b"\x00") if p])
        return out
    with contextlib.suppress(Exception):
        proc = subprocess.run(["ps", "-ax", "-o", "pid=,command="], capture_output=True, text=True, timeout=3.0, check=False)
        for ln in (proc.stdout or "").splitlines() if proc.returncode == 0 else ():
            if len(parts := ln.strip().split(None, 1)) == 2 and parts[0].isdigit():
                _add(int(parts[0]), shlex.split(parts[1]) if ('"' in parts[1] or "'" in parts[1]) else parts[1].split())
    return out

def _extract_proxy_server_port(args: Sequence[str]) -> Optional[int]:
    raw_val = ""
    for idx, a in enumerate(args):
        s = str(a or "")
        if s.startswith("--proxy-server="):
            raw_val = s.split("=", 1)[1].strip()
            break
        if s == "--proxy-server" and idx + 1 < len(args):
            raw_val = str(args[idx + 1] or "").strip()
            break
    raw_val = raw_val.strip("\"'")
    if not raw_val:
        return None
    parts = [p.strip().strip("\"'") for p in re.split(r"[;,]", raw_val) if p.strip()]
    ordered = sorted(parts, key=lambda p: (0 if p.lower().startswith("https=") else 1))
    for item in ordered:
        cand = item.split("=", 1)[1].strip() if "=" in item and "://" not in item.split("=", 1)[0] else item
        m = re.search(r":(\d{2,5})(?:[/?#\s]|$)", cand)
        if m:
            port = int(m.group(1))
            if 1 <= port <= 65535:
                return port
    return None

def _has_cdp_port_zero(args: Sequence[str]) -> bool:
    for i, a in enumerate(args):
        if a.startswith("--remote-debugging-port=") and a.split("=", 1)[1].strip() in ("", "0"):
            return True
        if a == "--remote-debugging-port" and i + 1 < len(args) and str(args[i + 1]).strip() in ("", "0"):
            return True
    return False

def _has_nonzero_cdp_port(args: Sequence[str]) -> bool:
    for i, a in enumerate(args):
        if a.startswith("--remote-debugging-port="):
            v = a.split("=", 1)[1].strip()
            if v.isdigit() and int(v) > 0:
                return True
        if a == "--remote-debugging-port" and i + 1 < len(args):
            v = str(args[i + 1]).strip()
            if v.isdigit() and int(v) > 0:
                return True
    return False

def audit_chrome_proxy_split_brain(*, chrome_pid: Optional[int] = None, cdp_port: Optional[int] = None, expected_proxy_port: Optional[int] = None, residential_port: int = 7897, pinned_proxy_port: int = 7890, proc_root: Union[str, Path] = "/proc", tcp_probe_fn: Optional[Any] = None, probe_timeout_s: float = 0.008, cfg: Optional[Mapping[str, Any]] = None, env: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    """Fast (<20ms) /proc cmdline audit detecting Chrome proxy split-brain without false-tripping :7890 users."""
    t0 = time.monotonic()
    se = os.environ if env is None else env
    eff_expected = _clamp(expected_proxy_port, int, 1, 65535)
    if eff_expected is None:
        eff_expected = _clamp(se.get("AGY_BRIDGE_EXPECTED_PROXY_PORT"), int, 1, 65535)
    if eff_expected is None:
        eff_cfg = cfg if isinstance(cfg, Mapping) else (_read_user_guard_config() if _read_user_guard_config is not _ORIG_READ_USER_GUARD_CONFIG else _bridge_util.load_guard_config_file())
        eff_expected = _clamp(eff_cfg.get("expected_proxy_port"), int, 1, 65535)
    procs: List[Tuple[int, List[str]]] = []
    if chrome_pid is not None:
        with contextlib.suppress(OSError):
            raw_b = Path(proc_root, str(int(chrome_pid)), "cmdline").read_bytes()
            args = [p.decode("utf-8", errors="replace") for p in raw_b.split(b"\x00") if p]
            if args:
                procs = [(int(chrome_pid), args)]
    else:
        procs = _iter_chrome_processes() if str(proc_root) == "/proc" else _iter_chrome_processes(proc_root=proc_root)
    roots = [(pid, args) for pid, args in procs if not any(a.startswith("--type=") for a in args)] or procs
    matched_pid, actual_port, checked_pids = None, None, []
    if cdp_port is not None:
        want_flag = f"--remote-debugging-port={int(cdp_port)}"
        cdp_roots = [(pid, args) for pid, args in roots if want_flag in args or any(args[i] == "--remote-debugging-port" and i + 1 < len(args) and args[i + 1] == str(int(cdp_port)) for i in range(len(args)))]
        if cdp_roots:
            roots = cdp_roots
    else:
        non_ephemeral = [r for r in roots if not _has_cdp_port_zero(r[1])]
        if non_ephemeral:
            roots = sorted(non_ephemeral, key=lambda r: (0 if _has_nonzero_cdp_port(r[1]) else 1))
    for pid, args in roots:
        checked_pids.append(pid)
        p_port = _extract_proxy_server_port(args)
        if p_port is not None:
            matched_pid, actual_port = pid, p_port
            if eff_expected is not None and p_port != eff_expected:
                break
            if eff_expected is None and p_port == int(pinned_proxy_port):
                break
    if matched_pid is None and roots:
        matched_pid = roots[0][0]
    split_brain, reason, res_listening = False, "", False
    if eff_expected is not None:
        if actual_port is not None and actual_port != eff_expected:
            split_brain = True
            reason = f"proxy_split_brain:{actual_port}!={eff_expected}"
    elif actual_port is not None and actual_port == int(pinned_proxy_port):
        eff_to = min(0.009, max(0.001, float(probe_timeout_s)))
        probe_call = tcp_probe_fn if callable(tcp_probe_fn) else _probe_tcp_loopback
        with contextlib.suppress(Exception):
            res_listening = bool(probe_call(int(residential_port), eff_to))
        if res_listening:
            split_brain = True
            reason = f"proxy_split_brain:{actual_port}!={int(residential_port)}"
    return {
        "split_brain": split_brain,
        "reason": reason,
        "actual_proxy_port": actual_port,
        "expected_proxy_port": eff_expected,
        "residential_port_listening": res_listening,
        "chrome_pid": matched_pid,
        "checked_pids": checked_pids,
        "elapsed_ms": round(max(0.0, (time.monotonic() - t0) * 1000.0), 3),
    }

def _web_circuit_breaker_path(bridge_root: Optional[Union[str, Path]] = None) -> Path:
    return _bridge_util.resolve_bridge_root(bridge_root) / "00_STATE" / "web_circuit_breaker.json"

def _safe_cb_float(val: Any, default: float = 0.0) -> float:
    if isinstance(val, bool) or val is None:
        return default
    try:
        out = float(val)
        return out if math.isfinite(out) else default
    except (TypeError, ValueError):
        return default

def _safe_cb_int(val: Any, default: int = 0) -> int:
    if isinstance(val, bool) or val is None:
        return default
    try:
        return max(0, int(val))
    except (TypeError, ValueError):
        return default

def read_web_circuit_breaker(bridge_root: Optional[Union[str, Path]] = None, *, now: Optional[float] = None) -> Dict[str, Any]:
    """Read persistent Web Gemini circuit breaker state (<bridge_root>/00_STATE/web_circuit_breaker.json)."""
    path = _web_circuit_breaker_path(bridge_root)
    cur = time.time() if now is None else float(now)
    raw = _read_json_safe(path)
    if not raw or not bool(raw.get("open", True)):
        return {"open": False, "reason": "", "detail": "", "remaining_s": 0.0, "tripped_at": 0.0, "expires_at_ts": 0.0, "until_ts": 0.0, "consecutive_network_trips": 0, "path": str(path)}
    exp_ts = _safe_cb_float(raw.get("expires_at_ts") or raw.get("until_ts") or raw.get("cooldown_until_ts"))
    tripped_at = _safe_cb_float(raw.get("tripped_at"))
    trips = _safe_cb_int(raw.get("consecutive_network_trips"))
    rem = max(0.0, exp_ts - cur) if math.isfinite(exp_ts) else 0.0
    if rem <= 0.0:
        return {"open": False, "reason": str(raw.get("reason") or ""), "detail": str(raw.get("detail") or ""), "remaining_s": 0.0, "tripped_at": tripped_at, "expires_at_ts": exp_ts, "until_ts": exp_ts, "consecutive_network_trips": trips, "expired": True, "path": str(path)}
    ttl_val = _safe_cb_float(raw.get("ttl_s"), rem) or rem
    return {
        "open": True,
        "reason": str(raw.get("reason") or "web_circuit_open"),
        "detail": str(raw.get("detail") or ""),
        "remaining_s": round(rem, 3),
        "tripped_at": tripped_at,
        "expires_at_ts": exp_ts,
        "until_ts": exp_ts,
        "ttl_s": ttl_val,
        "consecutive_network_trips": trips,
        "path": str(path),
    }

def trip_web_circuit_breaker(bridge_root: Optional[Union[str, Path]] = None, reason: str = "web_circuit_open", ttl_s: float = WEB_CIRCUIT_BREAKER_TTL_S, *, detail: str = "", now: Optional[float] = None) -> Dict[str, Any]:
    """Atomically trip persistent Web Gemini circuit breaker (0600 JSON) with exponential network backoff."""
    path = _web_circuit_breaker_path(bridge_root)
    cur = time.time() if now is None else float(now)
    req_ttl = max(1.0, float(ttl_s))
    eff_ttl = req_ttl
    eff_reason = str(reason or "web_circuit_open")
    eff_detail = str(detail or "")[:500]
    with _exclusive_file_lock(path.parent / "web_circuit_breaker.lock"):
        prev_raw = _read_json_safe(path)
        existing = read_web_circuit_breaker(bridge_root, now=cur)
        trips = 0
        if eff_reason.startswith("chrome_network_error"):
            prev_reason = str(prev_raw.get("reason") or "")
            prev_exp = _safe_cb_float(prev_raw.get("expires_at_ts") or prev_raw.get("until_ts") or prev_raw.get("cooldown_until_ts"))
            prev_trips = _safe_cb_int(prev_raw.get("consecutive_network_trips"))
            use_backoff = math.isclose(req_ttl, DEFAULT_CHROME_NETWORK_BREAKER_TTL_S, rel_tol=0.0, abs_tol=1e-6)
            if existing.get("open"):
                trips = max(1, min(prev_trips or 1, len(DEFAULT_CHROME_NETWORK_BACKOFF_S))) if prev_reason.startswith("chrome_network_error") else 1
                if use_backoff and prev_reason.startswith("chrome_network_error"):
                    eff_ttl = DEFAULT_CHROME_NETWORK_BACKOFF_S[trips - 1]
            elif use_backoff and prev_reason.startswith("chrome_network_error") and prev_exp > 0.0 and (cur - prev_exp) <= CHROME_NETWORK_BACKOFF_RESET_WINDOW_S:
                trips = min((prev_trips if prev_trips > 0 else 1) + 1, len(DEFAULT_CHROME_NETWORK_BACKOFF_S))
                eff_ttl = DEFAULT_CHROME_NETWORK_BACKOFF_S[trips - 1]
            else:
                trips = 1
                if use_backoff:
                    eff_ttl = DEFAULT_CHROME_NETWORK_BACKOFF_S[0]
        exp_ts = cur + eff_ttl
        if existing.get("open"):
            ex_exp = _safe_cb_float(existing.get("expires_at_ts"))
            if math.isfinite(ex_exp) and ex_exp >= exp_ts:
                return {**existing, "path": str(path)}
        payload = {
            "open": True,
            "reason": eff_reason,
            "detail": eff_detail,
            "ttl_s": eff_ttl,
            "tripped_at": cur,
            "tripped_at_iso": _bridge_util._utc_now_iso(),
            "expires_at_ts": exp_ts,
            "until_ts": exp_ts,
            "consecutive_network_trips": trips,
        }
        _atomic_write_json(path, payload, indent=2, sort_keys=True, ensure_ascii=True, mode=0o600, dir_mode=0o700, fsync=False)
        return {**payload, "remaining_s": round(eff_ttl, 3), "path": str(path)}

def reset_web_circuit_breaker(bridge_root: Optional[Union[str, Path]] = None) -> None:
    """Reset persistent Web Gemini circuit breaker and consecutive network trip count under file lock."""
    path = _web_circuit_breaker_path(bridge_root)
    with _exclusive_file_lock(path.parent / "web_circuit_breaker.lock"):
        payload = {
            "open": False,
            "consecutive_network_trips": 0,
            "reason": "",
            "detail": "",
            "expires_at_ts": 0.0,
            "until_ts": 0.0,
            "reset_at": time.time(),
        }
        _atomic_write_json(path, payload, indent=2, sort_keys=True, ensure_ascii=True, mode=0o600, dir_mode=0o700, fsync=False)

def clear_web_circuit_breaker(bridge_root: Optional[Union[str, Path]] = None) -> bool:
    """Clear persistent Web Gemini circuit breaker file if present."""
    path = _web_circuit_breaker_path(bridge_root)
    with _exclusive_file_lock(path.parent / "web_circuit_breaker.lock"):
        existed = path.exists()
        with contextlib.suppress(OSError):
            path.unlink()
        return existed

def check_web_circuit_breaker(bridge_root: Optional[Union[str, Path]] = None, *, now: Optional[float] = None) -> Dict[str, Any]:
    """Check persistent Web Gemini circuit breaker state (<bridge_root>/00_STATE/web_circuit_breaker.json)."""
    return read_web_circuit_breaker(bridge_root, now=now)

def _resolve_probe_proxy_url(proxy_url: Optional[str] = None) -> str:
    raw = str(proxy_url or "").strip()
    if not raw:
        for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
            if val := os.environ.get(key, "").strip():
                raw = val
                break
    if not raw:
        for port in (7897, 7890):
            if _probe_tcp_loopback(port, timeout=0.05):
                return f"http://127.0.0.1:{port}"
        return ""
    if raw.lower() in ("direct", "none", "off"):
        return ""
    return raw if "://" in raw else f"http://{raw}"

def _probe_tcp_connect_only(host: str, port: int, timeout_s: float, *, refused_reason: str, error_prefix: str) -> Optional[str]:
    sock: Optional[socket.socket] = None
    try:
        sock = socket.create_connection((host, port), timeout=timeout_s)
        return None
    except ConnectionRefusedError:
        return refused_reason
    except (socket.timeout, TimeoutError):
        return "tunnel_timeout"
    except socket.gaierror:
        return f"{error_prefix}_dns_failed"
    except OSError as exc:
        return f"{error_prefix}_error:{type(exc).__name__}"
    finally:
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.close()

def probe_gemini_proxy_reachability(timeout_s: float = 2.5, proxy_url: Optional[str] = None) -> Dict[str, Any]:
    """Lightweight raw-TCP / HTTP-CONNECT tunnel probe to Gemini proxy without touching Web pages."""
    t0 = time.monotonic()
    eff_to = max(0.1, float(timeout_s))
    eff_proxy = _resolve_probe_proxy_url(proxy_url)
    proxy_label = network_profile.redact_proxy_url(eff_proxy) if eff_proxy else "direct"
    def _done(ok: bool, reason: str) -> Dict[str, Any]:
        return {"ok": ok, "reason": reason, "elapsed_ms": round(max(0.0, (time.monotonic() - t0) * 1000.0), 3), "proxy": proxy_label}
    if not eff_proxy:
        err = _probe_tcp_connect_only("gemini.google.com", 443, eff_to, refused_reason="direct_connect_refused", error_prefix="direct_connect")
        return _done(err is None, "ok" if err is None else err)
    try:
        parsed = urllib.parse.urlsplit(eff_proxy)
    except ValueError:
        return _done(False, "invalid_proxy_url")
    scheme = (parsed.scheme or "http").lower()
    host = parsed.hostname or ""
    if not host:
        return _done(False, "invalid_proxy_url")
    if scheme.startswith("socks"):
        port = parsed.port or 1080
        err = _probe_tcp_connect_only(host, port, eff_to, refused_reason="proxy_connect_refused", error_prefix="proxy_connect")
        return _done(err is None, "ok" if err is None else err)
    port = parsed.port or (443 if scheme == "https" else 80)
    sock: Optional[socket.socket] = None
    try:
        sock = socket.create_connection((host, port), timeout=eff_to)
        sock.settimeout(eff_to)
        req_lines = ["CONNECT gemini.google.com:443 HTTP/1.1", "Host: gemini.google.com:443"]
        if parsed.username is not None:
            creds = f"{urllib.parse.unquote(parsed.username)}:{urllib.parse.unquote(parsed.password or '')}".encode("utf-8")
            req_lines.append("Proxy-Authorization: Basic " + base64.b64encode(creds).decode("ascii"))
        req_bytes = ("\r\n".join(req_lines) + "\r\n\r\n").encode("ascii")
        sock.sendall(req_bytes)
        buf = b""
        while b"\n" not in buf and len(buf) < 2048:
            chunk = sock.recv(1024)
            if not chunk:
                break
            buf += chunk
        status_line = buf.split(b"\r\n", 1)[0].split(b"\n", 1)[0].decode("latin-1", errors="replace").strip()
        if not status_line:
            return _done(False, "tunnel_empty_response")
        if " 200 " in status_line or status_line.rstrip().endswith(" 200"):
            return _done(True, "ok")
        return _done(False, f"tunnel_connect_failed:{status_line[:120]}")
    except ConnectionRefusedError:
        return _done(False, "proxy_connect_refused")
    except (socket.timeout, TimeoutError):
        return _done(False, "tunnel_timeout")
    except socket.gaierror:
        return _done(False, "proxy_dns_failed")
    except OSError as exc:
        return _done(False, f"tunnel_io_error:{type(exc).__name__}")
    finally:
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.close()

def _is_sorry_or_429_or_captcha(text: Any) -> bool:
    return bool(_SORRY_OR_429_OR_CAPTCHA_RE.search(str(text or "")))

def _preflight_web_circuit_and_proxy(*, bridge_root: Optional[Union[str, Path]] = None, cdp_port: Optional[int] = None, check_proxy: bool = True) -> None:
    brk = check_web_circuit_breaker(bridge_root)
    if brk.get("open"):
        rsn = str(brk.get("reason") or "web_circuit_open")
        rem = float(brk.get("remaining_s") or 0.0)
        if "proxy_split_brain" in rsn:
            rem_hint = "Restart Chrome with the active residential proxy port or fail over eligible <=6K tasks to local :11435."
        elif "chrome_network_error" in rsn:
            rem_hint = "Check residential proxy/network connectivity, then run `agy-bridge browser status`; eligible <=6K tasks can fail over to local :11435."
        else:
            rem_hint = "Wait for cooldown or solve verification in Chrome, then run `agy-bridge browser status`; eligible <=6K tasks can fail over to local :11435."
        raise WebRelayCircuitOpenError(f"Web Gemini circuit breaker is open ({rsn}, {rem:.0f}s remaining). {rem_hint}", reason=rsn, remaining_s=rem, remediation=rem_hint)
    if check_proxy:
        audit = audit_chrome_proxy_split_brain(cdp_port=cdp_port)
        if audit.get("split_brain"):
            rsn = str(audit.get("reason") or "proxy_split_brain")
            trip_web_circuit_breaker(bridge_root, reason=rsn, ttl_s=WEB_CIRCUIT_BREAKER_TTL_S, detail=json.dumps(audit, sort_keys=True))
            rem_hint = f"Chrome --proxy-server=:{audit.get('actual_proxy_port')} mismatches residential relay; restart Chrome on the matching proxy or fail over eligible <=6K tasks to local :11435."
            raise WebRelayCircuitOpenError(f"Web Gemini circuit tripped ({rsn}). {rem_hint}", reason=rsn, remaining_s=WEB_CIRCUIT_BREAKER_TTL_S, remediation=rem_hint, audit=audit)

def _find_dedicated_chrome_pids(profile_dir, port=None, root_only=False):
    target_prof, matched = str(profile_dir.expanduser().resolve()), []
    for pid, args in _iter_chrome_processes():
        if root_only and any(a.startswith("--type=") for a in args):
            continue
        arg_prof = next((a.split("=", 1)[1] for a in args if a.startswith("--user-data-dir=")), next((args[i + 1] for i, a in enumerate(args[:-1]) if a == "--user-data-dir"), None))
        arg_port = next((int(a.split("=", 1)[1]) for a in args if a.startswith("--remote-debugging-port=") and a.split("=", 1)[1].isdigit()), None)
        if arg_prof:
            with contextlib.suppress(OSError):
                arg_prof = str(Path(arg_prof).expanduser().resolve())
            if arg_prof == target_prof and not (port is not None and not any(a.startswith("--type=") for a in args) and arg_port is not None and arg_port != port):
                matched.append(pid)
    return sorted(matched)

def browser_start(port: int = DEFAULT_CDP_PORT, profile_dir: Optional[Union[str, Path]] = None, url: str = DEFAULT_GEMINI_URL, headless: bool = False) -> Dict[str, Any]:
    prof, cdp_url = (Path(profile_dir) if profile_dir is not None else DEFAULT_CHROME_PROFILE_DIR).expanduser().resolve(), f"http://127.0.0.1:{int(port)}"
    prof.mkdir(parents=True, exist_ok=True)
    os.chmod(prof, 0o700)
    if (ver := _fetch_cdp_version(cdp_url, timeout=1.5)) is not None:
        pids = _find_dedicated_chrome_pids(prof, port=port, root_only=True)
        return {"status": "OK", "command": "browser_start", "action": "reused", "already_running": True, "pid": pids[0] if pids else None, "cdp_url": cdp_url, "port": int(port), "profile_dir": str(prof), "headless": headless, "version": ver}
    chrome_bin, env = _find_chrome_binary(), detect_display_env()
    if sys.platform != "darwin" and not headless and not env.get("DISPLAY") and not env.get("WAYLAND_DISPLAY"):
        raise WebRelayError("No DISPLAY or WAYLAND_DISPLAY detected (and /tmp/.X11-unix/X* absent). Pass --headless or start an X11 desktop session first.")
    cmd = [chrome_bin, *network_profile.build_chromium_launch_args([f"--remote-debugging-port={int(port)}", "--remote-debugging-address=127.0.0.1", f"--user-data-dir={prof}", "--no-first-run", "--no-default-browser-check"] + (["--headless=new"] if headless else []), env=env)] + ([url] if url else [])
    with open(log_path := prof / "chrome_cdp.log", "ab") as log_fh:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log_fh, stderr=subprocess.STDOUT, env=env, start_new_session=True, close_fds=True)
    dl, ver_info = time.monotonic() + 8.0, None
    while time.monotonic() < dl and (ver_info := _fetch_cdp_version(cdp_url, timeout=1.0)) is None:
        if (rc := proc.poll()) is not None:
            raise WebRelayError(f"Chrome exited prematurely (code {rc}) before CDP opened on {cdp_url}: {log_path.read_text(encoding='utf-8', errors='replace')[-500:].strip() if log_path.is_file() else ''}")
        time.sleep(0.25)
    if ver_info is None:
        raise WebRelayError(f"Timed out after 8s waiting for Chrome CDP endpoint at {cdp_url} (see {log_path}).")
    return {"status": "OK", "command": "browser_start", "action": "started", "already_running": False, "pid": proc.pid, "cdp_url": cdp_url, "port": int(port), "profile_dir": str(prof), "headless": headless, "display": env.get("DISPLAY"), "version": ver_info}

def browser_stop(port: int = DEFAULT_CDP_PORT, profile_dir: Optional[Union[str, Path]] = None) -> Dict[str, Any]:
    prof = (Path(profile_dir) if profile_dir is not None else DEFAULT_CHROME_PROFILE_DIR).expanduser().resolve()
    if prof == (Path.home() / ".config/google-chrome").resolve():
        raise WebRelayError("Refusing to stop user's main Chrome profile (~/.config/google-chrome).")
    if not (pids := _find_dedicated_chrome_pids(prof, port=port, root_only=True) or _find_dedicated_chrome_pids(prof)):
        return {"status": "OK", "command": "browser_stop", "was_running": False, "stopped_pids": [], "port": int(port), "profile_dir": str(prof)}
    stopped = set()
    for sig, wait_s in ((signal.SIGTERM, 5.0), (signal.SIGKILL, 0.0)):
        for pid in (pids if sig == signal.SIGTERM else _find_dedicated_chrome_pids(prof)):
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, sig)
                stopped.add(pid)
        dl = time.monotonic() + wait_s
        while wait_s > 0 and time.monotonic() < dl and _find_dedicated_chrome_pids(prof):
            time.sleep(0.2)
    return {"status": "OK", "command": "browser_stop", "was_running": True, "stopped_pids": sorted(stopped), "port": int(port), "profile_dir": str(prof)}

@contextlib.contextmanager
def _open_cdp_browser(target, timeout_ms):
    from playwright.sync_api import sync_playwright
    with _loopback_no_proxy_env(), sync_playwright() as pw:
        try:
            browser = pw.chromium.connect_over_cdp(target, timeout=timeout_ms)
        except TypeError:
            browser = pw.chromium.connect_over_cdp(target)
        try:
            yield browser
        finally:
            with contextlib.suppress(Exception):
                browser.close()

def _pw_is_visible(loc, timeout_ms=200):
    with contextlib.suppress(Exception):
        return loc.is_visible(timeout=timeout_ms) is True
    return False

def _pw_read_text(loc):
    with contextlib.suppress(Exception):
        return raw.strip() if isinstance(raw := loc.inner_text(), str) else ""
    return ""

def _check_auth_or_captcha(page, *, bridge_root: Optional[Union[str, Path]] = None, trip_breaker: bool = True):
    url = raw_url if isinstance(raw_url := getattr(page, "url", None), str) else ""
    url_low = url.lower()
    net_err = _detect_chrome_network_error(url=url)
    has_editor = any(_pw_is_visible(page.locator(s).first, 150) for s in _EDITOR_SELECTORS[:2])
    if net_err or not has_editor:
        err_body = _pw_read_text(page.locator("#main-frame-error, .error-code").first)
        if not err_body and url_low.startswith("chrome-error://"):
            err_body = _pw_read_text(page.locator("body").first)[:1500]
        if enriched := _detect_chrome_network_error(url=url, body_text=err_body):
            net_err = enriched
    if net_err:
        reason = f"chrome_network_error:{net_err}"
        if trip_breaker:
            with contextlib.suppress(Exception):
                trip_web_circuit_breaker(bridge_root, reason=reason, ttl_s=DEFAULT_CHROME_NETWORK_BREAKER_TTL_S, detail=(url or net_err)[:240])
        raise WebRelayCircuitOpenError(
            f"Web Gemini circuit tripped ({reason}). Chrome network/proxy error detected.",
            reason=reason,
            remaining_s=DEFAULT_CHROME_NETWORK_BREAKER_TTL_S,
        )
    if any(t in url_low for t in ("accounts.google.com", "/servicelogin", "/signin", "sorry/index")):
        if trip_breaker and ("sorry/index" in url_low or "/sorry" in url_low):
            with contextlib.suppress(Exception):
                trip_web_circuit_breaker(bridge_root, reason="google_sorry_captcha", ttl_s=WEB_CIRCUIT_BREAKER_TTL_S, detail=f"url:{url[:240]}")
        return f"redirected_to_auth:{url}"
    for s in ('input[type="password"]', 'iframe[src*="recaptcha"]', 'iframe[src*="turnstile"]', ".g-recaptcha", "#captcha-form"):
        if _pw_is_visible(page.locator(s).first, 300):
            if trip_breaker and s != 'input[type="password"]':
                with contextlib.suppress(Exception):
                    trip_web_circuit_breaker(bridge_root, reason="google_sorry_captcha", ttl_s=WEB_CIRCUIT_BREAKER_TTL_S, detail=f"selector:{s}")
            return f"auth_or_captcha_selector:{s}"
    if not has_editor:
        for s in ('a[href*="accounts.google.com"]', 'button:has-text("Sign in")', 'a:has-text("Sign in")', 'button:has-text("登录")', 'a:has-text("登录")'):
            if _pw_is_visible(page.locator(s).first, 300):
                return f"signin_button_visible:{s}"
    return None

def preflight_cdp_tab(probe_target: Any, *, budget_s: float = DEFAULT_TAB_PREFLIGHT_BUDGET_S, bridge_root: Optional[Union[str, Path]] = None) -> Dict[str, Any]:
    """Bounded (<1s, target <200ms) CDP pre-flight probe on a reused/acquired Gemini tab."""
    t0 = time.monotonic()
    eff_budget = min(1.0, max(0.05, float(budget_s)))
    def _eval_preflight() -> Any:
        if callable(probe_target):
            try:
                return probe_target(_JS_SNIPPETS["preflight_tab"], timeout_s=eff_budget)
            except TypeError:
                return probe_target(_JS_SNIPPETS["preflight_tab"])
        if hasattr(probe_target, "t") and hasattr(probe_target.t, "eval_js"):
            return probe_target.t.eval_js(_JS_SNIPPETS["preflight_tab"], timeout_s=eff_budget)
        if hasattr(probe_target, "eval_js"):
            return probe_target.eval_js(_JS_SNIPPETS["preflight_tab"], timeout_s=eff_budget)
        if hasattr(probe_target, "evaluate"):
            return probe_target.evaluate(_JS_SNIPPETS["preflight_tab"])
        raise TypeError(f"Unsupported preflight probe target: {type(probe_target).__name__}")
    try:
        raw = _eval_preflight()
    except Exception as exc:
        if net_err := _detect_chrome_network_error(err_text=str(exc)):
            reason = f"chrome_network_error:{net_err}"
            with contextlib.suppress(Exception):
                trip_web_circuit_breaker(bridge_root, reason=reason, ttl_s=DEFAULT_CHROME_NETWORK_BREAKER_TTL_S, detail=f"preflight_exc:{str(exc)[:220]}")
            raise WebRelayCircuitOpenError(
                f"Web Gemini circuit tripped ({reason}). Chrome network/proxy error during tab preflight.",
                reason=reason,
                remaining_s=DEFAULT_CHROME_NETWORK_BREAKER_TTL_S,
            ) from exc
        return {"ok": False, "action": "rotate", "reason": f"preflight_eval_error:{exc}", "url": "", "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 3)}
    if not isinstance(raw, dict):
        return {"ok": False, "action": "rotate", "reason": "preflight_invalid_probe_result", "url": "", "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 3)}
    href = str(raw.get("href") or raw.get("url") or "").strip()
    body_text = str(raw.get("bodyText") or raw.get("body_text") or raw.get("errorText") or "").strip()
    if net_err := _detect_chrome_network_error(url=href, body_text=body_text):
        reason = f"chrome_network_error:{net_err}"
        with contextlib.suppress(Exception):
            trip_web_circuit_breaker(bridge_root, reason=reason, ttl_s=DEFAULT_CHROME_NETWORK_BREAKER_TTL_S, detail=f"preflight:{(href or net_err)[:240]}")
        raise WebRelayCircuitOpenError(
            f"Web Gemini circuit tripped ({reason}). Chrome network/proxy error detected during tab preflight.",
            reason=reason,
            remaining_s=DEFAULT_CHROME_NETWORK_BREAKER_TTL_S,
        )
    href_low = href.lower()
    host = str(raw.get("host") or "").strip().lower()
    path = str(raw.get("path") or "").strip().lower()
    if href and not host:
        with contextlib.suppress(ValueError):
            parsed = urllib.parse.urlsplit(href)
            host = (parsed.hostname or "").lower()
            path = (parsed.path or "").lower()
    if "sorry/index" in href_low or path.startswith("/sorry") or bool(raw.get("hasAuthGate")):
        with contextlib.suppress(Exception):
            trip_web_circuit_breaker(bridge_root, reason="google_sorry_captcha", ttl_s=WEB_CIRCUIT_BREAKER_TTL_S, detail=f"preflight:{href[:240]}")
        return {"ok": False, "action": "trip_breaker", "reason": f"google_sorry_captcha:{href}", "url": href, "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 3)}
    if host != "gemini.google.com" or "accounts.google.com" in href_low or "/servicelogin" in path or "/signin" in path or bool(raw.get("signinVis")):
        return {"ok": False, "action": "rotate", "reason": f"unexpected_host_or_auth:{href}", "url": href, "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 3)}
    rs = str(raw.get("readyState") or "").strip().lower()
    if rs != "complete":
        return {"ok": False, "action": "rotate", "reason": f"ready_state_not_complete:{rs or 'unknown'}", "url": href, "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 3)}
    box_ok = bool(raw["boxInteractable"]) if "boxInteractable" in raw else bool(raw.get("hasBox") or raw.get("boxVis"))
    if not box_ok:
        return {"ok": False, "action": "rotate", "reason": "composer_missing_or_not_interactable", "url": href, "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 3)}
    return {"ok": True, "action": "proceed", "reason": "ok", "url": href, "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 3)}

def _probe_cdp_gemini_login(cdp_url):
    try:
        with _open_cdp_browser(cdp_url, 2000) as browser:
            page = (browser.contexts[0] if browser.contexts else browser.new_context()).new_page()
            try:
                page.goto(DEFAULT_GEMINI_URL, wait_until="domcontentloaded", timeout=15000)
                if ar := _check_auth_or_captcha(page, trip_breaker=False):
                    return False, True, True, ar
                for s in _EDITOR_SELECTORS:
                    with contextlib.suppress(Exception):
                        page.locator(s).first.wait_for(state="visible", timeout=4000)
                        return True, False, True, None
                return False, True, True, None
            finally:
                with contextlib.suppress(Exception):
                    page.close()
    except Exception as exc:
        return False, False, False, redact_ws_url(str(exc))

def browser_status(cdp_url: str = DEFAULT_CDP_URL, profile_dir: Optional[Union[str, Path]] = None, active_port_file: Optional[Path] = None) -> Dict[str, Any]:
    prof, host_dtp = (Path(profile_dir) if profile_dir is not None else DEFAULT_CHROME_PROFILE_DIR).expanduser().resolve(), _resolve_active_port_file(active_port_file)
    existing, cdp_ver = _discover_cdp_endpoint_with_version(cdp_url, host_dtp, DEFAULT_STATUS_PROBE_TIMEOUT_SECONDS)
    cdp_reach, harness, hs, pw_avail = bool(cdp_ver is not None or existing.get("reachable")), _resolve_browser_harness_bin() or BROWSER_HARNESS_PATH.expanduser(), get_browser_harness_status(False), _playwright_available()
    logged_in, login_req, checked, check_err = _probe_cdp_gemini_login(cdp_url) if (existing.get("state") == "http_ok" and cdp_ver is not None and pw_avail) else (False, False, False, None)
    ego_bin = _resolve_ego_browser_bin()
    ego_ex, ego_ok = bool(ego_bin and ego_bin.exists()), bool(ego_bin and ego_bin.is_file() and os.access(ego_bin, os.X_OK))
    ready = bool(hs.get("ready_for_relay") if "ready_for_relay" in hs else hs.get("browser_ready"))
    auth_req = bool(not ready and (existing.get("state") == "permission_blocked" or hs.get("permission_blocked") or (hs.get("installed") and existing.get("state") == "ws_available" and not hs.get("browser_ready"))))
    next_act = (
        "Run: agy-bridge browser connect --wait-allow 60" if auth_req else
        'Ready for automated relay (existing Chrome): agy-bridge relay --task-id <taskId> --mode auto (or agy-bridge run "Smoke" --reuse-existing --no-launch)' if ready else
        ("Run: agy-bridge browser start (or use --mode ego-browser)" if ego_ok else "Run: agy-bridge browser start") if not cdp_reach else
        "Install python playwright (`pip install playwright`) or use: agy-bridge relay --mode bundle" if not pw_avail else
        'Existing Chrome DevToolsActivePort detected (Playwright CDP mode): run `agy-bridge run "Hello" --reuse-existing` (click Allow in Chrome when prompted), or run `agy-bridge browser start` for an isolated :9222 Chrome profile' if (existing.get("state") == "ws_available" and not hs.get("installed")) else
        "Log into https://gemini.google.com/app once in the dedicated Chrome window (~/.config/agy-gemini-bridge/chrome-profile)" if (login_req or not logged_in) else
        "Ready for automated relay: agy-bridge relay --task-id <taskId> --mode cdp"
    )
    rec_act = ("Run: agy-bridge browser connect --wait-allow 60" if hs.get("needs_connect") else ("Ready via Ego Lite: agy-bridge relay --task-id <taskId> --mode auto (or --mode ego-browser); or run agy-bridge browser start for Chrome CDP" if ego_ok else next_act)) if (not auth_req and not ready and not cdp_reach) else next_act
    return {
        "status": "OK", "command": "browser_status", "cdp_url": cdp_url, "cdp_reachable": cdp_reach, "cdp_version": cdp_ver, "profile_dir": str(prof),
        "dedicated_pids": _find_dedicated_chrome_pids(prof, root_only=True), "host_devtools_active_port": {"path": str(host_dtp), "exists": host_dtp.exists()},
        "existing_chrome": {k: existing.get(k) for k in ("state", "reachable", "redacted_ws_url", "source", "port", "detail")},
        "browser_harness": {"path": str(harness), "exists": harness.exists(), "executable": harness.is_file() and os.access(harness, os.X_OK)},
        "browser_harness_status": hs, "ego_browser": {"path": str(ego_bin or EGO_BROWSER_PATH), "exists": ego_ex, "executable": ego_ok},
        "playwright_available": pw_avail, "gemini_logged_in": logged_in, "gemini_login_checked": checked,
        "gemini_login_state": ("logged_in" if logged_in else "login_required") if checked else "unprobed_existing_chrome",
        "login_required": login_req, "authorization_required": auth_req, "check_error": check_err, "next_action": next_act, "recommended_action": rec_act,
    }

def _build_model_candidates(req):
    return list(dict.fromkeys(norm for item in [req, *MODEL_FALLBACK_CHAIN] if (norm := (item or "").strip())))

def _build_thinking_candidates(t):
    return [] if not (w := (t or "").strip().lower()) else (["xhigh", "extra high", "high"] if w in ("xhigh", "extra high", "extra-high") else [w])

_AUTO_PILL_LABELS = frozenset(("", "auto", "default", "\u81ea\u52a8", "\u81ea\u52d5"))


def _model_matches_label(label, cand, *, allow_bare=True):
    low, target = (label or "").strip().lower(), (cand or "").strip().lower()
    if not low or not target:
        return False
    if low == target or re.search(rf"(?<![a-z0-9]){re.escape(target)}(?![a-z0-9])", low):
        return True
    if not allow_bare:
        return False
    bare = re.sub(r"^4\s+", "", target).strip()
    return bool(bare and re.search(rf"(?<![a-z0-9]){re.escape(bare)}(?![a-z0-9])", low))

def _split_safe_eval_chunks(text: str, max_json_bytes: int = HARNESS_MAX_EVAL_JSON_BYTES) -> List[str]:
    """Split text into JSON-escaped byte-budgeted chunks without splitting UTF-16 surrogate pairs."""
    if not text:
        return [""]
    budget = max(32, int(max_json_bytes))
    if len(text) * 12 + 2 <= budget or len(json.dumps(text)) <= budget:
        return [text]
    chunks, buf, cur, i, n = [], [], 2, 0, len(text)
    while i < n:
        ch = text[i]
        o = ord(ch)
        if 0xD800 <= o <= 0xDBFF and i + 1 < n and 0xDC00 <= ord(text[i + 1]) <= 0xDFFF:
            unit = text[i : i + 2]
            ulen = len(json.dumps(unit)) - 2
            step = 2
        else:
            unit = ch
            ulen = 1 if (32 <= o <= 126 and o not in (34, 92)) else (len(json.dumps(unit)) - 2)
            step = 1
        if buf and cur + ulen > budget:
            chunks.append("".join(buf))
            buf, cur = [unit], 2 + ulen
        else:
            buf.append(unit)
            cur += ulen
        i += step
    if buf:
        chunks.append("".join(buf))
    return chunks or [""]

def _resolve_relay_ipc_dir(*, create: bool = True) -> Path:
    """Return user-private directory for browser-harness temp IPC files (mode 0o700)."""
    uid = os.getuid() if hasattr(os, "getuid") else None
    run_user = Path(f"/run/user/{uid}") if uid is not None else None
    if run_user is not None and run_user.is_dir() and os.access(run_user, os.W_OK | os.X_OK):
        ipc_dir = run_user / "agy-bridge"
    else:
        ipc_dir = Path(tempfile.gettempdir()) / (f"agy-bridge-{uid}" if uid is not None else "agy-bridge")
    if create:
        ipc_dir.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(ipc_dir, 0o700)
    return ipc_dir

def _sweep_stale_relay_ipc_files(max_age_s: float = RELAY_IPC_SWEEP_MAX_AGE_S, ipc_dir: Optional[Path] = None) -> int:
    """Lazily remove stale relay IPC temp files older than max_age_s."""
    target_dir = ipc_dir if ipc_dir is not None else _resolve_relay_ipc_dir(create=False)
    if not target_dir.is_dir():
        return 0
    cutoff, removed = time.time() - max(0.0, float(max_age_s)), 0
    with contextlib.suppress(OSError):
        for entry in target_dir.iterdir():
            if not entry.name.startswith(("agy_relay_req_", "agy_relay_res_", ".agy_relay_")):
                continue
            with contextlib.suppress(OSError):
                st = entry.lstat()
                if stat.S_ISREG(st.st_mode) and st.st_mtime < cutoff:
                    entry.unlink()
                    removed += 1
    return removed

def _create_private_ipc_file(prefix: str, suffix: str = ".json", ipc_dir: Optional[Path] = None) -> Path:
    """Create a unique 0o600 temp file using O_CREAT|O_EXCL semantics via mkstemp."""
    target_dir = ipc_dir if ipc_dir is not None else _resolve_relay_ipc_dir(create=True)
    fd, path_str = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=str(target_dir))
    os.close(fd)
    with contextlib.suppress(OSError):
        os.chmod(path_str, 0o600)
    return Path(path_str)

def _atomic_write_private_json(target: Path, payload: Any) -> None:
    """Atomically write JSON with 0o600 permissions, fsync, and os.replace."""
    raw = json.dumps(payload, ensure_ascii=False)
    fd, tmp_str = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with contextlib.suppress(OSError):
            os.chmod(tmp_str, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_str, target)
        with contextlib.suppress(OSError):
            os.chmod(target, 0o600)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_str)
        raise

@contextlib.contextmanager
def _relay_ipc_session(req_payload: Dict[str, Any]) -> Iterator[Tuple[Dict[str, str], Optional[Path]]]:
    """Manage per-call 0o600 request and result temp files when file IPC mode is active."""
    if os.environ.get("AGY_RELAY_IPC_MODE", "file").strip().lower() == "stdio":
        yield {}, None
        return
    with contextlib.suppress(Exception):
        _sweep_stale_relay_ipc_files()
    req_path = _create_private_ipc_file("agy_relay_req_")
    res_path = _create_private_ipc_file("agy_relay_res_")
    try:
        _atomic_write_private_json(req_path, req_payload)
        yield {"AGY_RELAY_REQ_FILE": str(req_path), "AGY_RELAY_RESULT_FILE": str(res_path)}, req_path
    finally:
        for p in (req_path, res_path):
            with contextlib.suppress(OSError):
                p.unlink()

def resolve_warm_tabs_max(explicit: Optional[int] = None) -> int:
    """Resolve max bridge-owned warm tabs to retain in the reuse pool (0 disables)."""
    return _resolve_clamped_opt(explicit, "AGY_BRIDGE_WARM_TABS_MAX", "warm_tabs_max", DEFAULT_WARM_TABS_MAX, int, MIN_WARM_TABS_MAX, MAX_WARM_TABS_MAX)

def _warm_tabs_pool_paths(ipc_dir: Optional[Path] = None) -> Tuple[Path, Path]:
    d = ipc_dir if ipc_dir is not None else _resolve_relay_ipc_dir(create=True)
    d.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(d, 0o700)
    return d / "warm_tabs.json", d / "warm_tabs.lock"

def _filter_warm_tabs(raw_tabs: Any, *, live_target_ids: Optional[Sequence[str]] = None, ttl_s: float = DEFAULT_WARM_TAB_TTL_S, now: Optional[float] = None) -> List[Dict[str, Any]]:
    cur_ts = time.time() if now is None else float(now)
    live_set = {str(x) for x in live_target_ids if x} if live_target_ids is not None else None
    out: List[Dict[str, Any]] = []
    seen: set = set()
    if not isinstance(raw_tabs, list):
        return out
    for item in raw_tabs:
        if not isinstance(item, dict) or item.get("owned_by_bridge") is not True:
            continue
        tid = str(item.get("targetId") or "").strip()
        if not tid or tid in seen:
            continue
        if live_set is not None and tid not in live_set:
            continue
        try:
            lu = float(item.get("last_used_at") or 0.0)
        except (TypeError, ValueError):
            continue
        if lu <= 0.0 or (cur_ts - lu) > float(ttl_s) or lu > cur_ts + 60.0:
            continue
        seen.add(tid)
        acct = item.get("account_idx")
        acct_val = int(acct) if isinstance(acct, int) and not isinstance(acct, bool) else None
        out.append({"targetId": tid, "url": str(item.get("url") or ""), "account_idx": acct_val, "last_used_at": lu, "owned_by_bridge": True})
    return out

def _filter_in_use_tabs(raw_in_use: Any) -> List[Dict[str, Any]]:
    if not isinstance(raw_in_use, list):
        return []
    out: List[Dict[str, Any]] = []
    seen: set = set()
    for item in raw_in_use:
        if not isinstance(item, dict):
            continue
        tid = str(item.get("targetId") or "").strip()
        if not tid or tid in seen:
            continue
        seen.add(tid)
        out.append(dict(item, targetId=tid))
    return out

def _write_warm_pool(pool_path: Path, tabs: List[Dict[str, Any]], in_use: List[Dict[str, Any]]) -> None:
    payload: Dict[str, Any] = {"version": 1, "tabs": tabs}
    if in_use:
        payload["in_use"] = in_use
    _atomic_write_private_json(pool_path, payload)

def _is_recorded_pid_dead(pid: Any, is_pid_alive: Optional[Any] = None) -> bool:
    # INVARIANT: only confirm dead when pid is a valid positive int and definitively not alive.
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if is_pid_alive is not None:
        try:
            return not bool(is_pid_alive(pid))
        except ProcessLookupError:
            return True
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return False
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    except OSError:
        return False

def mark_warm_tab_in_use(target_id: str, *, pid: Optional[int] = None, ipc_dir: Optional[Path] = None, now: Optional[float] = None) -> bool:
    """Record a bridge-owned tab targetId as actively in use by pid in warm_tabs.json."""
    tid = str(target_id or "").strip()
    if not tid or isinstance(pid, bool):
        return False
    try:
        eff_pid = os.getpid() if pid is None else int(pid)
    except (TypeError, ValueError):
        return False
    if eff_pid <= 0:
        return False
    cur_ts = time.time() if now is None else float(now)
    pool_path, lock_path = _warm_tabs_pool_paths(ipc_dir)
    with _exclusive_file_lock(lock_path):
        existing = _read_json_safe(pool_path)
        tabs = existing.get("tabs") if isinstance(existing.get("tabs"), list) else []
        in_use = [e for e in _filter_in_use_tabs(existing.get("in_use")) if e["targetId"] != tid]
        in_use.append({"targetId": tid, "pid": eff_pid, "started_at": cur_ts, "owned_by_bridge": True})
        _write_warm_pool(pool_path, tabs, in_use)
        return True

def unmark_warm_tab_in_use(target_id: str, *, ipc_dir: Optional[Path] = None) -> bool:
    """Remove a targetId from warm_tabs.json in_use tracking."""
    tid = str(target_id or "").strip()
    if not tid:
        return False
    pool_path, lock_path = _warm_tabs_pool_paths(ipc_dir)
    if not pool_path.is_file():
        return False
    with _exclusive_file_lock(lock_path):
        existing = _read_json_safe(pool_path)
        raw_in_use = existing.get("in_use")
        if not isinstance(raw_in_use, list):
            return False
        kept = [e for e in raw_in_use if isinstance(e, dict) and str(e.get("targetId") or "").strip() != tid]
        if len(kept) == len(raw_in_use):
            return False
        tabs = existing.get("tabs") if isinstance(existing.get("tabs"), list) else []
        _write_warm_pool(pool_path, tabs, kept)
        return True

def collect_dead_bridge_orphan_tabs(*, live_target_ids: Optional[Sequence[str]], ipc_dir: Optional[Path] = None, is_pid_alive: Optional[Any] = None) -> List[str]:
    """Return live bridge-owned in-use targetIds whose owning PID is confirmed dead and not in active tabs."""
    if live_target_ids is None:
        return []
    live_set = {str(x) for x in live_target_ids if x}
    pool_path, lock_path = _warm_tabs_pool_paths(ipc_dir)
    if not pool_path.is_file():
        return []
    with _exclusive_file_lock(lock_path):
        existing = _read_json_safe(pool_path)
        raw_in_use = existing.get("in_use")
        if not isinstance(raw_in_use, list) or not raw_in_use:
            return []
        raw_tabs = existing.get("tabs") if isinstance(existing.get("tabs"), list) else []
        active_tab_ids = {str(t.get("targetId") or "").strip() for t in raw_tabs if isinstance(t, dict) and t.get("targetId")}
        orphans: List[str] = []
        kept_in_use: List[Dict[str, Any]] = []
        changed = False
        for item in raw_in_use:
            if not isinstance(item, dict):
                changed = True
                continue
            tid = str(item.get("targetId") or "").strip()
            if not tid:
                changed = True
                continue
            owned = item.get("owned_by_bridge") is True
            dead = _is_recorded_pid_dead(item.get("pid"), is_pid_alive=is_pid_alive)
            if owned and tid not in active_tab_ids and dead:
                changed = True
                if tid in live_set and tid not in orphans:
                    orphans.append(tid)
                continue
            kept_in_use.append(item)
        if changed:
            _write_warm_pool(pool_path, raw_tabs, kept_in_use)
        return orphans

def register_warm_tab(target_id: str, *, url: str = DEFAULT_GEMINI_URL, account_idx: Optional[int] = None, live_target_ids: Optional[Sequence[str]] = None, max_tabs: Optional[int] = None, ttl_s: float = DEFAULT_WARM_TAB_TTL_S, ipc_dir: Optional[Path] = None, now: Optional[float] = None, owned_by_bridge: bool = True) -> bool:
    """Register a bridge-owned clean idle Gemini tab in warm_tabs.json if pool capacity allows."""
    if not owned_by_bridge or not str(target_id or "").strip():
        return False
    cap = resolve_warm_tabs_max(max_tabs)
    if cap <= 0:
        return False
    tid = str(target_id).strip()
    cur_ts = time.time() if now is None else float(now)
    pool_path, lock_path = _warm_tabs_pool_paths(ipc_dir)
    with _exclusive_file_lock(lock_path):
        existing = _read_json_safe(pool_path)
        tabs = [t for t in _filter_warm_tabs(existing.get("tabs"), live_target_ids=live_target_ids, ttl_s=ttl_s, now=cur_ts) if t["targetId"] != tid]
        in_use = _filter_in_use_tabs(existing.get("in_use"))
        if len(tabs) >= cap:
            _write_warm_pool(pool_path, tabs, in_use)
            return False
        eff_acct = account_idx if account_idx is not None else _extract_account_index(url)
        tabs.append({"targetId": tid, "url": str(url or DEFAULT_GEMINI_URL), "account_idx": eff_acct, "last_used_at": cur_ts, "owned_by_bridge": True})
        in_use = [e for e in in_use if e["targetId"] != tid]
        _write_warm_pool(pool_path, tabs, in_use)
        return True

def acquire_warm_tab(*, account_idx: Optional[int] = None, live_target_ids: Optional[Sequence[str]] = None, max_tabs: Optional[int] = None, ttl_s: float = DEFAULT_WARM_TAB_TTL_S, ipc_dir: Optional[Path] = None, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Pop the newest live, unexpired, matching-account bridge-owned warm tab from warm_tabs.json."""
    if resolve_warm_tabs_max(max_tabs) <= 0:
        return None
    cur_ts = time.time() if now is None else float(now)
    pool_path, lock_path = _warm_tabs_pool_paths(ipc_dir)
    if not pool_path.is_file():
        return None
    with _exclusive_file_lock(lock_path):
        existing = _read_json_safe(pool_path)
        raw_tabs = existing.get("tabs") if isinstance(existing.get("tabs"), list) else []
        tabs = _filter_warm_tabs(raw_tabs, live_target_ids=live_target_ids, ttl_s=ttl_s, now=cur_ts)
        in_use = _filter_in_use_tabs(existing.get("in_use"))
        match_idx = None
        best_ts = -1.0
        for idx, item in enumerate(tabs):
            if item.get("account_idx") == account_idx and float(item.get("last_used_at") or 0.0) >= best_ts:
                best_ts = float(item.get("last_used_at") or 0.0)
                match_idx = idx
        picked = tabs.pop(match_idx) if match_idx is not None else None
        if picked is not None or len(tabs) != len(raw_tabs):
            _write_warm_pool(pool_path, tabs, in_use)
        return picked

def prune_warm_tabs(*, live_target_ids: Optional[Sequence[str]] = None, ttl_s: float = DEFAULT_WARM_TAB_TTL_S, ipc_dir: Optional[Path] = None, now: Optional[float] = None) -> int:
    """Prune expired or dead tab entries from warm_tabs.json and return removed count."""
    cur_ts = time.time() if now is None else float(now)
    pool_path, lock_path = _warm_tabs_pool_paths(ipc_dir)
    if not pool_path.is_file():
        return 0
    with _exclusive_file_lock(lock_path):
        existing = _read_json_safe(pool_path)
        raw_tabs = existing.get("tabs")
        if not isinstance(raw_tabs, list):
            return 0
        kept = _filter_warm_tabs(raw_tabs, live_target_ids=live_target_ids, ttl_s=ttl_s, now=cur_ts)
        removed = max(0, len(raw_tabs) - len(kept))
        if removed:
            _write_warm_pool(pool_path, kept, _filter_in_use_tabs(existing.get("in_use")))
        return removed

def should_reload_stalled_tab(state: Optional[Mapping[str, Any]], unchanged_s: float = 0.0, stall_threshold_s: float = 15.0) -> bool:
    """Return True only when an unhydrated page is genuinely stalled rather than actively loading."""
    if not isinstance(state, Mapping):
        return False
    if bool(state.get("hasBox") or state.get("boxVis")):
        return False
    ready_state = str(state.get("readyState") or "").strip().lower()
    if ready_state not in ("interactive", "loading"):
        return False
    try:
        scripts = int(state.get("scripts") if state.get("scripts") is not None else (state.get("scriptCount") or 0))
    except (TypeError, ValueError):
        scripts = 0
    try:
        raw_bl = state.get("bodyLen") if state.get("bodyLen") is not None else state.get("bl")
        body_len = int(raw_bl if raw_bl is not None else 0)
    except (TypeError, ValueError):
        body_len = 0
    if scripts > 12 or body_len > 30000:
        return False
    return float(unchanged_s) >= float(stall_threshold_s)

def _chunk_text_utf8(text, max_bytes=DEFAULT_PASTE_CHUNK_BYTES):
    budget = max(256, int(max_bytes))
    if not text or len(text.encode("utf-8")) <= budget:
        return [text] if text else [""]
    chunks, buf, cur = [], [], 0
    for ch in text:
        cb = len(ch.encode("utf-8"))
        if buf and cur + cb > budget:
            chunks.append("".join(buf))
            buf, cur = [ch], cb
        else:
            buf.append(ch)
            cur += cb
    return [*chunks, "".join(buf)] if buf else chunks

def _extract_editor_text(page, editor_selectors):
    res = page.evaluate(READ_EDITOR_TEXT_JS, {"selectors": list(editor_selectors)})
    return ("" if not res.get("found", True) else str(res.get("text") or "")) if isinstance(res, dict) else (res if isinstance(res, str) else "")

def resolve_upload_stall_fast_fail_seconds(explicit: Optional[float] = None) -> float:
    return _resolve_clamped_opt(explicit, "AGY_BRIDGE_UPLOAD_STALL_FAST_FAIL_S", "upload_stall_fast_fail_s", DEFAULT_UPLOAD_STALL_FAST_FAIL_S, float, MIN_UPLOAD_STALL_FAST_FAIL_S, MAX_UPLOAD_STALL_FAST_FAIL_S)

class _BaseTransport:
    is_playwright = False
    def sleep(self, sec):
        time.sleep(sec)
    def call_js(self, fn_src, arg=None, timeout_s=30.0):
        src = str(fn_src).strip()
        if arg is None:
            expr = src if (src.startswith("(") and src.endswith("()")) else f"({src})()"
            return self.eval_js(expr, timeout_s=timeout_s)
        return self.eval_js(f"({src})({json.dumps(arg)})", timeout_s=timeout_s)
    def eval_dropzone(self, method, arg):
        call = f"appendChunk({json.dumps(arg['key'])},{json.dumps(arg['chunk'])},{'true' if arg['reset'] else 'false'})" if method == "appendChunk" else (f"clearCache({json.dumps(arg['key'])})" if method == "clearCache" else f"{method}({json.dumps(arg['key'])},{json.dumps(arg['name'])},{json.dumps(arg['mime'])})")
        return self.eval_js(f"({gemini_dom_js.DROPZONE_UPLOAD_JS.strip()})().{call}")
    def reload(self, *, ignore_cache: bool = False) -> None:
        del ignore_cache
        self.eval_js("location.reload()")
    def poll_until(self, fn, max_s, interval_s=0.15):
        dl = time.monotonic() + max_s
        while True:
            if (val := fn()) or time.monotonic() >= dl:
                return val
            self.sleep(interval_s)

class _PlaywrightTransport(_BaseTransport):
    is_playwright = True
    def __init__(self, page, *, bridge_root: Optional[Union[str, Path]] = None):
        self.page = page
        self.bridge_root = bridge_root
    def eval_js(self, expr, arg=None, timeout_s=30.0):
        return self.page.evaluate(expr) if arg is None else self.page.evaluate(expr, arg)
    def reload(self, *, ignore_cache: bool = False) -> None:
        del ignore_cache
        with contextlib.suppress(Exception):
            self.page.reload(wait_until="domcontentloaded", timeout=15000)
            return
        self.eval_js("location.reload()")
    call_js = eval_js
    def escape(self):
        with contextlib.suppress(Exception):
            self.page.keyboard.press("Escape")
    def check_auth(self):
        return _check_auth_or_captcha(self.page, bridge_root=self.bridge_root) or ""
    read_mode_label = staticmethod(_pw_read_text)
    def open_mode_menu(self, sw):
        with contextlib.suppress(Exception):
            sw.click()
            return True
        return False
    def _dis(self, loc):
        with contextlib.suppress(Exception):
            return (loc.is_disabled() is True) or str(loc.get_attribute("aria-disabled") or "").strip().lower() == "true" or "mat-mdc-menu-item-disabled" in str(loc.get_attribute("class") or "")
        return False
    def _vis(self, sel, ms=200):
        locs = self.page.locator(sel)
        with contextlib.suppress(Exception):
            for i in range(locs.count() if isinstance(locs.count(), int) else 0):
                if _pw_is_visible(it := locs.nth(i), ms):
                    yield it
    def find_mode_switcher(self):
        for sel in _MODE_SWITCHER_SELS:
            if _pw_is_visible(loc := self.page.locator(sel).first, 800):
                return loc, _pw_read_text(loc)
        for i, b in enumerate(self._vis("button", 150)):
            if i < 40 and _MODE_PILL_TEXT_RE.search(lbl := _pw_read_text(b)):
                return b, lbl
            if i >= 39:
                break
        return None, ""
    def poll_menu_items(self, max_wait_s=2.0, primary_hint=""):
        def _scan():
            out, seen = [], set()
            for msel in _OVERLAY_MENU_SELS:
                for it in self._vis(msel, 200):
                    if (t := _pw_read_text(it)) and t not in seen:
                        seen.add(t)
                        out.append((it, t, self._dis(it)))
            return out
        return self.poll_until(_scan, max_wait_s) or []
    def click_model_candidate(self, items, cand):
        for bare in (False, True):
            for it, txt, dis in items:
                if not dis and _model_matches_label(txt, cand, allow_bare=bare):
                    with contextlib.suppress(Exception):
                        it.click()
                        return True
        return False
    def select_thinking(self, sw, cands):
        sub_sel = '.cdk-overlay-pane [role="menuitem"], .cdk-overlay-pane gem-menu-item, [role="menu"] [role="menuitem"], [role="menuitem"]'
        with contextlib.suppress(Exception):
            if not any("thinking" in _pw_read_text(x).lower() for x in self._vis(sub_sel, 150)):
                self.open_mode_menu(sw) and self.poll_menu_items(1.2)
            for sub in self._vis(sub_sel, 200):
                if "thinking" in _pw_read_text(sub).lower():
                    sub.click()
                    tl = self.page.locator('.submenu-container gem-menu-item[role="menuitemradio"], .cdk-overlay-pane [role="menuitemradio"], [role="menu"] [role="menuitemradio"], [role="menuitemradio"]')
                    tc = self.poll_until(lambda: tc if isinstance(tc := tl.count(), int) and tc > 0 else 0, 1.2) or 0
                    for ct in cands:
                        for j in range(tc):
                            if not self._dis(ti := tl.nth(j)) and (lines := _pw_read_text(ti).splitlines()) and lines[0].strip().lower() == ct:
                                ti.click()
                                return True
                    break
        return False
    def try_file_chooser(self, trigger_js, up_path, timeout_ms):
        if callable(efc := getattr(self.page, "expect_file_chooser", None)):
            with contextlib.suppress(Exception):
                with efc(timeout=timeout_ms) as fc_info:
                    if not self.page.evaluate(trigger_js):
                        return False
                if (fc := getattr(fc_info, "value", None)) is not None and callable(getattr(fc, "set_files", None)):
                    fc.set_files([str(up_path)])
                    return True
        return False
    def mount_upload_input(self, up_path):
        mc = bool(self.call_js(OPEN_UPLOAD_MENU_JS))
        if mc:
            self.sleep(0.35)
        if isinstance(inp := self.call_js(SCORE_AND_MARK_FILE_INPUT_JS), dict) and inp.get("found"):
            return inp, mc, False
        if self.try_file_chooser(CLICK_UPLOAD_FILES_MENU_ITEM_JS, up_path, 3500) or self.try_file_chooser(OPEN_UPLOAD_MENU_JS, up_path, 1500) or (self.sleep(0.35) is None and self.try_file_chooser(CLICK_UPLOAD_FILES_MENU_ITEM_JS, up_path, 3500)):
            return (inp if isinstance(inp, dict) else {"found": False, "count": 0}), True, True
        dl = time.monotonic() + 3.0
        while time.monotonic() < dl:
            mc = bool(self.call_js(CLICK_UPLOAD_FILES_MENU_ITEM_JS)) or mc
            self.sleep(0.35)
            if isinstance(inp := self.call_js(SCORE_AND_MARK_FILE_INPUT_JS), dict) and inp.get("found"):
                break
        return (inp if isinstance(inp, dict) else {"found": False, "count": 0}), mc, False
    def _install_agy_dom_chunked(self, dom_js_src: Optional[str] = None, *, chunk_chars: int = HARNESS_DOM_CHUNK_CHARS) -> bool:
        if self.eval_js("Boolean(window.__agyDom && window.__agyDom.__v === 4)"):
            return True
        src = (dom_js_src if dom_js_src is not None else gemini_dom_js.AGY_DOM_JS).strip()
        if not src:
            return False
        if len(json.dumps(src)) <= 24576:
            return bool(self.eval_js("({ s }) => (window.__agyDom && window.__agyDom.__v === 4) ? true : Boolean(eval('(' + s + ')')(null))", {"s": src}))
        chunks = _split_safe_eval_chunks(src, max_json_bytes=min(HARNESS_DOM_CHUNK_CHARS, max(256, int(chunk_chars))))
        try:
            self.eval_js("window.__agyDomChunks = []")
            for ch in chunks:
                self.eval_js("(c) => { (window.__agyDomChunks = window.__agyDomChunks || []).push(c); return window.__agyDomChunks.length; }", ch)
            return bool(self.eval_js("(() => { if (window.__agyDom && window.__agyDom.__v === 4) return true; const src = (window.__agyDomChunks || []).join(''); delete window.__agyDomChunks; return src ? Boolean(eval('(' + src + ')')(null)) : false; })()"))
        finally:
            with contextlib.suppress(Exception):
                self.eval_js("delete window.__agyDomChunks")
    def extract_markdown_chunked(self, extract_js_fn: str, selectors: Sequence[str], min_index: int = 0, *, timeout_s: float = 30.0, chunk_u16: int = HARNESS_EXTRACT_CHUNK_U16, eval_fn: Optional[Any] = None) -> Dict[str, Any]:
        ev = eval_fn or (lambda expr: self.eval_js(expr, timeout_s=timeout_s))
        init_expr = "(() => { const md = (" + extract_js_fn + ")(" + json.dumps({"selectors": list(selectors), "minIndex": int(min_index)}) + ") || ''; window.__agyExtractBuf = window.__agyResp = md; return md.length; })()"
        try:
            raw_tot = ev(init_expr)
            total = int(raw_tot.get("total") or 0) if isinstance(raw_tot, dict) else int(raw_tot or 0)
            if total <= 0:
                return {"total": 0, "chunks": [], "text": ""}
            chunks, off, step_u16 = [], 0, max(2, int(chunk_u16))
            while off < total:
                slice_expr = (
                    f"(() => {{ const b = window.__agyExtractBuf || window.__agyResp || ''; const off = {off}, maxU16 = {step_u16}, maxJson = 40960; "
                    "let e = off, jb = 2; "
                    "while (e < b.length && (e - off) < maxU16) { const c = b.charCodeAt(e); const st = (c >= 0xD800 && c <= 0xDBFF) ? 2 : 1; "
                    "const add = (c < 0x20 || c === 0x22 || c === 0x5C) ? 6 : (c >= 0x80 ? (st === 2 ? 12 : 6) : 1); "
                    "if (e > off && jb + add > maxJson) break; jb += add; e += st; } "
                    "if (e < b.length) { const prev = b.charCodeAt(e - 1); if (prev >= 0xD800 && prev <= 0xDBFF) e -= 1; } "
                    "if (e <= off && off < b.length) { const c0 = b.charCodeAt(off); e = Math.min(b.length, off + ((c0 >= 0xD800 && c0 <= 0xDBFF) ? 2 : 1)); } "
                    "return {total: b.length, text: window.__agyResp.slice(off, e), next: e}; })()"
                )
                res = self.eval_js(slice_expr, timeout_s=timeout_s)
                if isinstance(res, dict):
                    chunk = str(res.get("text") or "")
                    nxt = int(res.get("next") or 0)
                else:
                    chunk = str(res or "")
                    nxt = off + step_u16
                chunks.append(chunk)
                off = nxt if nxt > off else (off + max(1, len(chunk)))
            return {"total": total, "chunks": chunks, "text": "".join(chunks)}
        finally:
            with contextlib.suppress(Exception):
                self.eval_js("delete window.__agyExtractBuf; delete window.__agyResp")
    def set_input_files(self, paths, selector='input[type="file"][data-agy-idx="0"]'):
        self.page.locator(selector).first.set_input_files(list(paths))
    def eval_dropzone(self, method, arg):
        call = "appendChunk(a.key, a.chunk, a.reset)" if method == "appendChunk" else ("clearCache(a.key)" if method == "clearCache" else f"{method}(a.key, a.name, a.mime)")
        return self.page.evaluate(f"(a) => ({gemini_dom_js.DROPZONE_UPLOAD_JS.strip()})().{call}", arg)

class _HarnessTransport(_BaseTransport):
    def __init__(self, *, cdp_fn=None, js_fn=None, goto_fn=None, wait_fn=None, upload_fn=None, key_fn=None, sid_getter=None, legacy_single_tab=False):
        self._cdp, self._js, self._goto, self._wait, self._upload_fn, self._key_fn, self._sid_getter, self.legacy_single_tab = cdp_fn, js_fn, goto_fn, wait_fn or time.sleep, upload_fn, key_fn, sid_getter or (lambda: None), bool(legacy_single_tab)
    def sleep(self, sec):
        self._wait(sec)
    def _j(self, key, **rep):
        expr = _JS_SNIPPETS[key]
        for k, v in rep.items():
            expr = expr.replace(k, json.dumps(v))
        return self.eval_js(expr)
    def escape(self):
        self._j("escape")
    def check_auth(self):
        return self._j("auth") or ""
    def find_mode_switcher(self):
        return True, self.read_mode_label(True)
    def open_mode_menu(self, sw):
        return bool(self._j("open_mode"))
    def read_mode_label(self, sw):
        return raw.strip() if isinstance(raw := self._j("read_pill"), str) else ""
    def click_model_candidate(self, items, cand):
        return bool(self._j("click_model", __TARGET__=cand.lower()))
    def goto(self, url, timeout_s=30.0):
        return self._goto(url) if self.legacy_single_tab else self.cdp("Page.navigate", url=url, _response_timeout=timeout_s)
    def reload(self, *, ignore_cache: bool = False) -> None:
        if not self.legacy_single_tab and callable(self._cdp) and self._sid_getter() is not None:
            with contextlib.suppress(Exception):
                self.cdp("Page.reload", ignoreCache=bool(ignore_cache), _response_timeout=15.0)
                return
        self.eval_js("location.reload()")
    def cdp(self, method, _response_timeout=30.0, **params):
        return self._cdp(method, **params) if self.legacy_single_tab else self._cdp(method, session_id=self._sid_getter(), _response_timeout=_response_timeout, **params)
    def eval_js(self, expr, arg=None, timeout_s=30.0):
        full = expr if arg is None else f"({expr})({json.dumps(arg)})"
        if self.legacy_single_tab or (self._sid_getter() is None and callable(self._js)):
            return self._js(full)
        res = self.cdp("Runtime.evaluate", expression=full, returnByValue=True, awaitPromise=True, _response_timeout=timeout_s)
        if not isinstance(res, dict):
            return res
        det, inner = res.get("exceptionDetails"), res.get("result")
        if det or (isinstance(inner, dict) and inner.get("subtype") == "error"):
            exc = det.get("exception") if isinstance(det, dict) else None
            desc = (inner.get("description") if isinstance(inner, dict) else "") or ((exc.get("description") or exc.get("value") or "") if isinstance(exc, dict) else "") or (str(det.get("text") or "") if isinstance(det, dict) else "")
            raise RuntimeError(f"JavaScript evaluation failed: {desc or 'Runtime.evaluate error'}")
        return inner.get("value", inner.get("unserializableValue")) if isinstance(inner, dict) else res.get("value", res)
    def dispatch_key(self, selector, key="Enter", event="keydown"):
        if self.legacy_single_tab and callable(self._key_fn):
            self._key_fn(selector, key, event)
        else:
            self.eval_js("(a)=>{const e=document.querySelector(a.sel);if(e){e.focus();e.dispatchEvent(new KeyboardEvent(a.ev,{key:a.k,code:a.k,keyCode:a.kc,which:a.kc,bubbles:true}));}}", {"sel": selector, "ev": event, "k": key, "kc": {"Enter": 13, "Tab": 9, "Escape": 27, "Backspace": 8, " ": 32}.get(key, ord(key) if len(key) == 1 else 0)})
    def poll_menu_items(self, max_wait_s=2.0, primary_hint=""):
        def _scan():
            if (res := self._j("poll_menu")) is True:
                return [(None, primary_hint, False)] if primary_hint else []
            return [(None, str(it.get("txt") or ""), bool(it.get("disabled"))) for it in res["items"] if isinstance(it, dict)] if isinstance(res, dict) and res.get("items") else None
        return self.poll_until(_scan, max_wait_s) or []
    def select_thinking(self, sw, cands):
        if not self._j("has_thinking_item") and self.open_mode_menu(None):
            self.poll_menu_items(1.2)
        if not self._j("open_thinking_sub"):
            return False
        self.poll_until(lambda: self._j("has_thinking_radio"), 1.2)
        return bool(self._j("pick_thinking", __WANTS__=cands))
    def mount_upload_input(self, up_path):
        inp, mc = {}, False
        self._j("detached_hook")
        try:
            for r in range(2):
                if r > 0:
                    self.escape()
                    self.sleep(0.2)
                if self.call_js(OPEN_UPLOAD_MENU_JS):
                    mc = True
                    if isinstance(rp := self.poll_until(lambda: (r0 if isinstance(r0 := self.call_js(SCORE_AND_MARK_FILE_INPUT_JS), dict) and r0.get("found") else ("ov" if self._j("overlay_vis") else None)), 1.5), dict):
                        return rp, mc, False
                dl, clicked = time.monotonic() + 2.5, False
                while time.monotonic() < dl:
                    if self.call_js(CLICK_UPLOAD_FILES_MENU_ITEM_JS):
                        mc = clicked = True
                    self.sleep(0.25)
                    if isinstance(rp := self.call_js(SCORE_AND_MARK_FILE_INPUT_JS), dict) and rp.get("found"):
                        return rp, mc, False
                    if clicked and not self._j("overlay_vis"):
                        break
        finally:
            with contextlib.suppress(Exception):
                self._j("detached_restore")
        return inp, mc, False
    def eval_dropzone(self, method, arg):
        if method == "appendChunk":
            chunk = str(arg.get("chunk") or "")
            if len(chunk) > HARNESS_DROPZONE_CHUNK_B64_CHARS:
                res = None
                for off in range(0, len(chunk), HARNESS_DROPZONE_CHUNK_B64_CHARS):
                    res = super().eval_dropzone("appendChunk", {"key": arg["key"], "chunk": chunk[off : off + HARNESS_DROPZONE_CHUNK_B64_CHARS], "reset": bool(arg.get("reset")) and off == 0})
                return res
        return super().eval_dropzone(method, arg)
    def _install_agy_dom_chunked(self, dom_js_src: Optional[str] = None, *, chunk_chars: int = HARNESS_DOM_CHUNK_CHARS) -> bool:
        if self.eval_js("Boolean(window.__agyDom && window.__agyDom.__v === 4)"):
            return True
        src = (dom_js_src if dom_js_src is not None else gemini_dom_js.AGY_DOM_JS).strip()
        if not src:
            return False
        if len(json.dumps(src)) <= 24576:
            return bool(self.eval_js("({ s }) => (window.__agyDom && window.__agyDom.__v === 4) ? true : Boolean(eval('(' + s + ')')(null))", {"s": src}))
        chunks = _split_safe_eval_chunks(src, max_json_bytes=min(HARNESS_DOM_CHUNK_CHARS, max(256, int(chunk_chars))))
        try:
            self.eval_js("window.__agyDomChunks = []")
            for ch in chunks:
                self.eval_js("(c) => { (window.__agyDomChunks = window.__agyDomChunks || []).push(c); return window.__agyDomChunks.length; }", ch)
            return bool(self.eval_js("(() => { if (window.__agyDom && window.__agyDom.__v === 4) return true; const src = (window.__agyDomChunks || []).join(''); delete window.__agyDomChunks; return src ? Boolean(eval('(' + src + ')')(null)) : false; })()"))
        finally:
            with contextlib.suppress(Exception):
                self.eval_js("delete window.__agyDomChunks")
    def extract_markdown_chunked(self, extract_js_fn: str, selectors: Sequence[str], min_index: int = 0, *, timeout_s: float = 30.0, chunk_u16: int = HARNESS_EXTRACT_CHUNK_U16, eval_fn: Optional[Any] = None) -> Dict[str, Any]:
        ev = eval_fn or (lambda expr: self.eval_js(expr, timeout_s=timeout_s))
        init_expr = "(() => { const md = (" + extract_js_fn + ")(" + json.dumps({"selectors": list(selectors), "minIndex": int(min_index)}) + ") || ''; window.__agyExtractBuf = window.__agyResp = md; return md.length; })()"
        try:
            raw_tot = ev(init_expr)
            total = int(raw_tot.get("total") or 0) if isinstance(raw_tot, dict) else int(raw_tot or 0)
            if total <= 0:
                return {"total": 0, "chunks": [], "text": ""}
            chunks, off, step_u16 = [], 0, max(2, int(chunk_u16))
            while off < total:
                slice_expr = (
                    f"(() => {{ const b = window.__agyExtractBuf || window.__agyResp || ''; const off = {off}, maxU16 = {step_u16}, maxJson = 40960; "
                    "let e = off, jb = 2; "
                    "while (e < b.length && (e - off) < maxU16) { const c = b.charCodeAt(e); const st = (c >= 0xD800 && c <= 0xDBFF) ? 2 : 1; "
                    "const add = (c < 0x20 || c === 0x22 || c === 0x5C) ? 6 : (c >= 0x80 ? (st === 2 ? 12 : 6) : 1); "
                    "if (e > off && jb + add > maxJson) break; jb += add; e += st; } "
                    "if (e < b.length) { const prev = b.charCodeAt(e - 1); if (prev >= 0xD800 && prev <= 0xDBFF) e -= 1; } "
                    "if (e <= off && off < b.length) { const c0 = b.charCodeAt(off); e = Math.min(b.length, off + ((c0 >= 0xD800 && c0 <= 0xDBFF) ? 2 : 1)); } "
                    "return {total: b.length, text: window.__agyResp.slice(off, e), next: e}; })()"
                )
                res = self.eval_js(slice_expr, timeout_s=timeout_s)
                if isinstance(res, dict):
                    chunk = str(res.get("text") or "")
                    nxt = int(res.get("next") or 0)
                else:
                    chunk = str(res or "")
                    nxt = off + step_u16
                chunks.append(chunk)
                off = nxt if nxt > off else (off + max(1, len(chunk)))
            return {"total": total, "chunks": chunks, "text": "".join(chunks)}
        finally:
            with contextlib.suppress(Exception):
                self.eval_js("delete window.__agyExtractBuf; delete window.__agyResp")
    def set_input_files(self, paths, selector='input[type="file"][data-agy-idx="0"]'):
        items = [paths] if isinstance(paths, str) else list(paths)
        if self.legacy_single_tab and callable(self._upload_fn):
            for fp in items:
                self._upload_fn(selector, fp)
            return
        doc = self.cdp("DOM.getDocument", depth=-1)
        root_id = (doc.get("root") or {}).get("nodeId") if isinstance(doc, dict) else None
        if not root_id:
            raise RuntimeError("UPLOAD_ERROR:DOM.getDocument returned no root nodeId")
        q = self.cdp("DOM.querySelector", nodeId=root_id, selector=selector)
        input_id = q.get("nodeId") if isinstance(q, dict) else None
        if not input_id:
            ev = self.cdp("Runtime.evaluate", expression=_JS_SNIPPETS["shadow_input"].replace("__SEL__", json.dumps(selector)), returnByValue=False)
            if oid := ((ev or {}).get("result") or {}).get("objectId"):
                input_id = (self.cdp("DOM.requestNode", objectId=oid) or {}).get("nodeId")
        if not input_id:
            raise RuntimeError(f"UPLOAD_ERROR:DOM.querySelector found no node for {selector}")
        self.cdp("DOM.setFileInputFiles", nodeId=input_id, files=items)

class GeminiRelayDriver:
    """Unified Gemini Web UI automation driver shared by Playwright CDP and browser-harness."""
    def __init__(self, transport):
        self.t = transport

    def preflight_tab(self, *, budget_s: float = DEFAULT_TAB_PREFLIGHT_BUDGET_S, bridge_root: Optional[Union[str, Path]] = None) -> Dict[str, Any]:
        return preflight_cdp_tab(self.t, budget_s=budget_s, bridge_root=bridge_root)

    @staticmethod
    def _normalize_auth_error(auth: str) -> str:
        if net_err := _detect_chrome_network_error(err_text=auth):
            return f"chrome_network_error:{net_err}"
        return auth

    def wait_ready(self, max_wait=35.0, *, timeout_s: Optional[float] = None, ready_timeout_s: Optional[float] = None, on_respawn_tab: Optional[Any] = None):
        eff_max_wait = float(max_wait)
        short_override = False
        if ready_timeout_s is not None:
            eff_max_wait = max(0.05, float(ready_timeout_s))
            short_override = eff_max_wait < 5.0
        else:
            with contextlib.suppress(Exception):
                if float(os.environ.get("AGY_BRIDGE_READY_TIMEOUT_S", "").strip()) > 0:
                    eff_max_wait = float(os.environ["AGY_BRIDGE_READY_TIMEOUT_S"])
                    short_override = eff_max_wait < 5.0
        if eff_max_wait < 5.0:
            short_override = True
        started, reloads, respawns = time.monotonic(), 0, 0
        sleep_step = min(0.4, max(0.02, eff_max_wait / 5.0)) if eff_max_wait < 2.0 else 0.4
        box_dwell_s = min(2.0, eff_max_wait * 0.5) if eff_max_wait < 4.0 else 2.0
        def _do_reload() -> None:
            nonlocal reloads
            reloads += 1
            with contextlib.suppress(Exception):
                self.t.reload(ignore_cache=False)
        def _poll_until(deadline_ts: float, *, allow_stall_reload: bool, allow_respawn: bool) -> Optional[Tuple[bool, str]]:
            box_seen_at = None
            last_sig = None
            last_progress_at = time.monotonic()
            while time.monotonic() < deadline_ts:
                if auth := self.t.check_auth():
                    return False, self._normalize_auth_error(auth)
                st = self.t.eval_js(_JS_SNIPPETS["ready_state"])
                if isinstance(st, dict):
                    st_net = _detect_chrome_network_error(url=st.get("href"), body_text=st.get("errorText") or st.get("bodyText"))
                    if st.get("chromeError") or st_net:
                        return False, f"chrome_network_error:{st_net or str(st.get('href') or 'chrome-error://')[:160]}"
                if st is True or (isinstance(st, dict) and st.get("boxVis") and st.get("modeVis")):
                    return True, ""
                if isinstance(st, dict) and st.get("boxVis"):
                    if (time.monotonic() - (box_seen_at := box_seen_at or time.monotonic())) >= box_dwell_s:
                        return True, ""
                else:
                    box_seen_at = None
                    now_ts = time.monotonic()
                    if isinstance(st, dict):
                        cur_sig = (int(st.get("bodyLen") or 0), int(st.get("scripts") or 0), str(st.get("readyState") or ""))
                        if cur_sig != last_sig:
                            last_sig, last_progress_at = cur_sig, now_ts
                        unchanged_s = now_ts - last_progress_at
                        blank_complete = (now_ts - started) >= 15.0 and st.get("readyState") == "complete" and int(st.get("textLen") or 0) < 40
                        if allow_stall_reload and reloads == 0 and (blank_complete or should_reload_stalled_tab(st, unchanged_s=unchanged_s, stall_threshold_s=15.0)):
                            _do_reload()
                            last_sig, last_progress_at = None, time.monotonic()
                            self.t.sleep(1.0)
                            continue
                        if allow_respawn and callable(on_respawn_tab) and not short_override and reloads >= 1 and respawns == 0 and (now_ts - started) >= 34.0 and should_reload_stalled_tab(st, unchanged_s=unchanged_s, stall_threshold_s=15.0):
                            return None
                self.t.sleep(sleep_step)
            return None
        if (early := _poll_until(started + eff_max_wait, allow_stall_reload=True, allow_respawn=True)) is not None:
            return early
        if auth := self.t.check_auth():
            return False, self._normalize_auth_error(auth)
        d = self.t.eval_js(_JS_SNIPPETS["ready_diag"])
        if isinstance(d, dict) and (net_err := _detect_chrome_network_error(url=d.get("url") or d.get("href"), body_text=d.get("errorText") or d.get("bodyText"))):
            return False, f"chrome_network_error:{net_err}"
        if isinstance(d, dict) and d.get("signinVis"):
            return False, "signin_required"
        base_to = float(timeout_s) if timeout_s is not None else eff_max_wait
        extra_s = min(25.0, max(12.0, base_to * 0.15))
        if short_override:
            extra_s = min(extra_s, max(0.05, eff_max_wait))
        if reloads == 0 and isinstance(d, dict) and str(d.get("readyState") or "").lower() in ("loading", "interactive", "complete") and not d.get("hasBox") and not d.get("signinVis"):
            _do_reload()
            reload_dl = time.monotonic() + extra_s
            self.t.sleep(min(1.0, extra_s * 0.25) if extra_s < 5.0 else 1.0)
            if (retry_res := _poll_until(reload_dl, allow_stall_reload=False, allow_respawn=False)) is not None:
                return retry_res
            if auth := self.t.check_auth():
                return False, self._normalize_auth_error(auth)
            d = self.t.eval_js(_JS_SNIPPETS["ready_diag"])
            if isinstance(d, dict) and (net_err := _detect_chrome_network_error(url=d.get("url") or d.get("href"), body_text=d.get("errorText") or d.get("bodyText"))):
                return False, f"chrome_network_error:{net_err}"
        if callable(on_respawn_tab) and not short_override and respawns == 0 and isinstance(d, dict) and str(d.get("readyState") or "").lower() in ("loading", "interactive", "complete") and not d.get("hasBox") and not d.get("signinVis"):
            respawns += 1
            with contextlib.suppress(Exception):
                on_respawn_tab()
            respawn_dl = time.monotonic() + max(18.0, extra_s)
            self.t.sleep(1.0)
            if (retry2 := _poll_until(respawn_dl, allow_stall_reload=False, allow_respawn=False)) is not None:
                return retry2
            if auth := self.t.check_auth():
                return False, self._normalize_auth_error(auth)
            d = self.t.eval_js(_JS_SNIPPETS["ready_diag"])
            if isinstance(d, dict) and (net_err := _detect_chrome_network_error(url=d.get("url") or d.get("href"), body_text=d.get("errorText") or d.get("bodyText"))):
                return False, f"chrome_network_error:{net_err}"
        if isinstance(d, dict):
            if d.get("signinVis"):
                return False, "signin_required"
            diag_tail = f",bodyLen={int(d.get('bodyLen') or 0)},scripts={int(d.get('scripts') or 0)},pendingBoq={int(d.get('pendingBoq') or 0)},reloads={reloads},respawns={respawns}" if ("bodyLen" in d or reloads or respawns) else ""
            return False, f"timeout_waiting_for_gemini_ready(url={d.get('url', '')},readyState={d.get('readyState', 'unknown')},hasBox={str(bool(d.get('hasBox'))).lower()},hasModeBtn={str(bool(d.get('hasModeBtn'))).lower()}{diag_tail})"
        return False, "timeout_waiting_for_gemini_ready(url=,readyState=unknown,hasBox=false,hasModeBtn=false)"

    def select_model(self, cand_list, thinking="", diag_out=None):
        sw, cur_lbl = self.t.find_mode_switcher()
        if sw is None:
            return 0, (cand_list[0] if cand_list and cand_list[0] == "default" else "default"), not (cand_list and cand_list[0] == "default"), {}
        primary = cand_list[0] if cand_list else "default"
        model_ok = bool(cand_list and cur_lbl and _model_matches_label(cur_lbl, primary))
        picked_idx, sel_model, fallback_used, seen_items, attempts, pill_after, clicked_think = 0, (primary if model_ok else (cur_lbl or (primary if not self.t.is_playwright else "default"))), False, [], 0, cur_lbl, False
        def _open_poll(hint, wait_s):
            nonlocal seen_items
            if not self.t.open_mode_menu(sw):
                return None
            if (its := self.t.poll_menu_items(wait_s, primary_hint=hint)):
                seen_items = [t for _, t, _ in its[:12]]
            return its
        if not model_ok and cand_list:
            primary_sel, last_items = False, []
            for r in range(2):
                attempts += 1
                if r > 0:
                    self.t.escape()
                    self.t.sleep(0.15)
                if (last_items := _open_poll(primary, 2.0)) is None:
                    if self.t.is_playwright:
                        continue
                    break
                if self.t.click_model_candidate(last_items, primary):
                    self.t.sleep(0.2)
                    pa = self.t.read_mode_label(sw)
                    if (not pa) or _model_matches_label(pa, primary) or pa.strip().lower() in _AUTO_PILL_LABELS:
                        sel_model, pill_after, primary_sel = primary, (pa or primary), True
                        break
            if not primary_sel and last_items and (not any(_model_matches_label(t, primary) for _, t, _ in last_items) or any(d and _model_matches_label(t, primary) for _, t, d in last_items)):
                for idx, cand in enumerate(cand_list[1:], start=1):
                    if self.t.click_model_candidate(last_items, cand):
                        picked_idx, sel_model, fallback_used, primary_sel, pill_after = idx, cand, cand.lower() != primary.lower(), True, self.t.read_mode_label(sw) or cand
                        break
            fallback_used = fallback_used or not primary_sel
        if (think_cands := _build_thinking_candidates(thinking)):
            with contextlib.suppress(Exception):
                clicked_think = self.t.select_thinking(sw, think_cands)
        self.t.escape()
        if not self.t.is_playwright:
            self.t.sleep(0.2)
        post = self.t.read_mode_label(sw)
        if post and post.strip().lower() not in _AUTO_PILL_LABELS and sel_model != "default" and (not self.t.is_playwright or clicked_think or post != cur_lbl or post != pill_after) and not _model_matches_label(post, sel_model):
            with contextlib.suppress(Exception):
                if (re_items := _open_poll(sel_model, 1.5)) is not None:
                    attempts += 1
                    self.t.click_model_candidate(re_items, sel_model)
                    self.t.sleep(0.2)
                    self.t.escape()
                    if not self.t.is_playwright:
                        self.t.sleep(0.2)
                    post = self.t.read_mode_label(sw)
            if post and post.strip().lower() not in _AUTO_PILL_LABELS and not _model_matches_label(post, sel_model) and (fl := post.splitlines()[0].strip()):
                sel_model, fallback_used, picked_idx = fl, fl.lower() != primary.lower(), 0
                for idx, cand in enumerate(cand_list):
                    if _model_matches_label(fl, cand):
                        picked_idx, sel_model = idx, cand
                        break
        diag = {k: v for k, v in (("picker_items_seen", seen_items), ("model_select_attempts", attempts)) if v}
        if isinstance(diag_out, dict):
            diag_out.update(diag)
        return picked_idx, sel_model, fallback_used, diag

    def enable_tool_mode(self, mode_name):
        if mode_name and self.t.eval_js(_JS_SNIPPETS["open_tools"]):
            self.t.sleep(0.4)
            mode_pats = {
                "create_image": "create image|\u751f\u6210\u56fe\u7247",
                "deep_research": "deep\\s+research|\u6df1\u5ea6\u7814\u7a76",
                "canvas": "(?:^|\\b)canvas(?:\\b|$)|\u753b\u5e03",
            }
            pat = mode_pats.get(str(mode_name).strip().lower(), str(mode_name))
            if not self.t.eval_js(_JS_SNIPPETS["pick_tool"].replace("__PAT__", json.dumps(pat))):
                self.t.eval_js(_JS_SNIPPETS["esc_key"])
            self.t.sleep(0.3)

    def _probe_upload(self, exp):
        return self.t.call_js(PROBE_UPLOAD_STATE_JS, {"previewSelectors": list(UPLOAD_PREVIEW_SELECTORS), "errorSelectors": list(UPLOAD_ERROR_SELECTORS), "expectedNames": list(exp)})

    def _raise_err(self, kind, msg):
        raise (WebRelayAuthError(msg) if kind == "auth" else WebRelayUploadError(msg)) if self.t.is_playwright else RuntimeError(("AUTH_ERROR:" if kind == "auth" else "UPLOAD_ERROR:") + msg)

    def _check_upload_probe(self, st):
        if isinstance(st, dict):
            if st.get("authError"):
                self._raise_err("auth", f"Web Gemini auth redirect during upload ({st['authError']})" if self.t.is_playwright else str(st["authError"]))
            if st.get("errorText"):
                self._raise_err("upload", f"Gemini attachment upload failed: {st['errorText']}")

    def _try_dropzone_and_paste(self, file_idx, up_path, display_name, expected, base_cnt):
        if os.environ.get("AGY_ENABLE_DROPZONE_UPLOAD", "1").strip().lower() in ("0", "false", "no", "off"):
            return False, {"skipped": "disabled"}
        try:
            fsize = up_path.stat().st_size
        except OSError as exc:
            return False, {"skipped": f"stat_error:{exc}"}
        if fsize > DROPZONE_MAX_BYTES:
            return False, {"skipped": "oversize", "size": fsize}
        b64, mime = base64.b64encode(up_path.read_bytes()).decode("ascii"), mimetypes.guess_type(display_name)[0] or "text/plain"
        ukey, pre = f"{'pw' if self.t.is_playwright else 'bh'}_{file_idx}_{display_name}", self._probe_upload(expected)
        eff_base = max(base_cnt, int(pre.get("count") or 0) if isinstance(pre, dict) else 0)
        dz_chunk_chars = DROPZONE_CHUNK_B64_CHARS if self.t.is_playwright else min(DROPZONE_CHUNK_B64_CHARS, HARNESS_DROPZONE_CHUNK_B64_CHARS)
        try:
            for off in range(0, max(1, len(b64)), dz_chunk_chars):
                self.t.eval_dropzone("appendChunk", {"key": ukey, "chunk": b64[off : off + dz_chunk_chars], "reset": off == 0})
            res_map = {}
            for kname, meth, bud in (("drop", "dispatchDrop", 2.0), ("paste", "dispatchPaste", 1.5)):
                res_map[kname] = r = self.t.eval_dropzone(meth, {"key": ukey, "name": display_name, "mime": mime})
                if isinstance(r, dict) and r.get("ok"):
                    dl = time.monotonic() + bud
                    while time.monotonic() <= dl:
                        if isinstance(st := self._probe_upload(expected), dict):
                            self._check_upload_probe(st)
                            if int(st.get("count") or 0) > eff_base and int(st.get("visSpins") or 0) == 0:
                                return True, st
                        self.t.sleep(0.15)
            return False, res_map
        finally:
            with contextlib.suppress(Exception):
                self.t.eval_dropzone("clearCache", {"key": ukey})

    def upload_attachments(self, specs, *, upload_timeout=30.0, debug_upload=False, upload_stall_fast_fail_s=None):
        if not specs:
            return
        if auth := self.t.check_auth():
            if net_err := _detect_chrome_network_error(err_text=auth):
                if self.t.is_playwright:
                    raise WebRelayCircuitOpenError(
                        f"Web Gemini circuit tripped (chrome_network_error:{net_err}): {auth}",
                        reason=f"chrome_network_error:{net_err}",
                        remaining_s=DEFAULT_CHROME_NETWORK_BREAKER_TTL_S,
                    )
                raise RuntimeError(f"chrome_network_error:{net_err}")
            self._raise_err("auth", f"Web Gemini auth redirect before upload ({auth})" if self.t.is_playwright else auth)
        mc, all_exp, settled_cnt, eff_ut, stall_s = False, [str(s["display_name"]) for s in specs], 0, max(5.0, float(upload_timeout)), resolve_upload_stall_fast_fail_seconds(upload_stall_fast_fail_s)
        try:
            for fi, spec in enumerate(specs):
                expected, up_path, via_fc = all_exp[: fi + 1], Path(spec["upload_path"]), False
                if not (isinstance(inp := self.t.call_js(SCORE_AND_MARK_FILE_INPUT_JS), dict) and inp.get("found")):
                    inp, step_m, via_fc = self.t.mount_upload_input(up_path)
                    mc = mc or step_m
                    if not via_fc and not (isinstance(inp, dict) and inp.get("found")):
                        dz_ok, dz_info = self._try_dropzone_and_paste(fi, up_path, str(spec["display_name"]), expected, settled_cnt)
                        if dz_ok:
                            settled_cnt = int(dz_info.get("count") or max(settled_cnt + 1, fi + 1))
                            continue
                        self._raise_err("upload", f"Could not locate compatible non-image file upload input (candidates={inp.get('count', 0) if isinstance(inp, dict) else 0}, menu_clicked={mc}, dropzone={dz_info}). The task was not submitted.")
                if not via_fc:
                    try:
                        self.t.set_input_files([str(up_path)])
                    except Exception as exc_sf:
                        if not (self.t.is_playwright and (self.t.try_file_chooser(OPEN_UPLOAD_MENU_JS, up_path, 1500) or (self.t.sleep(0.35) is None and self.t.try_file_chooser(CLICK_UPLOAD_FILES_MENU_ITEM_JS, up_path, 3500)))):
                            self._raise_err("upload", f"Failed setting upload files and native file chooser fallback did not trigger: {exc_sf}")
                self.t.escape()
                target_cnt, now0 = max(settled_cnt + 1, fi + 1), time.monotonic()
                dl, last_prog, prev_c, prev_m, stable, last_st, ok_settle, stalled = now0 + eff_ut, now0, settled_cnt, 0, 0, {}, False, False
                while time.monotonic() < dl:
                    if isinstance(st := self._probe_upload(expected), dict):
                        last_st = st
                        self._check_upload_probe(st)
                        cnt, matched, spins = int(st.get("count") or 0), int(st.get("matchedCount") or 0), int(st.get("visSpins") or 0)
                        if cnt > prev_c or matched > prev_m:
                            prev_c, prev_m, last_prog = max(prev_c, cnt), max(prev_m, matched), time.monotonic()
                        if (enough := matched >= len(expected) or cnt >= target_cnt) and cnt > 0 and spins == 0:
                            if (stable := stable + 1) >= 2:
                                settled_cnt, ok_settle = cnt, True
                                break
                        else:
                            stable = 0
                        if not enough and stall_s < eff_ut and (time.monotonic() - last_prog) >= stall_s:
                            stalled = True
                            break
                    self.t.sleep(0.4)
                if not ok_settle:
                    diag = f"path={last_st.get('urlPath', '/')}, accept={inp.get('selectedAccept', '')!r}, multiple={bool(inp.get('selectedMultiple'))}, file_index={fi + 1}/{len(specs)}, candidates={inp.get('count', 0)}, menu_clicked={mc}, preview_count={last_st.get('count', 0)}, spinner_count={last_st.get('visSpins', 0)}" + (f", alert={last_st['errorText']!r}" if debug_upload and last_st.get("errorText") else "")
                    self._raise_err("upload", f"{'upload_stall: ' if stalled else ''}Timed out waiting for uploader-file-preview chip to settle ({diag}). The task was not submitted.")
        finally:
            with contextlib.suppress(Exception):
                self.t.eval_js("(() => { try { const h = document.getElementById('__agy_detached_upload_host'); if (h) h.remove(); delete window.__agyCapturedFileInput; } catch (_e) {} return true; })()")

    def insert_and_send_harness(self, text):
        _sg_t0 = time.monotonic()
        surf_snap = None
        try:
            surf_snap = self.t.eval_js("window.__agyDom && window.__agyDom.__v === 4 && window.__agyDom.probeSurfaceGuard ? window.__agyDom.probeSurfaceGuard() : null")
            if not isinstance(surf_snap, dict):
                if hasattr(self.t, "_install_agy_dom_chunked"):
                    self.t._install_agy_dom_chunked(gemini_dom_js.AGY_DOM_JS.strip())
                else:
                    self.t.eval_js("Boolean((" + gemini_dom_js.AGY_DOM_JS.strip() + ")(null))")
                surf_snap = self.t.eval_js("window.__agyDom && window.__agyDom.probeSurfaceGuard ? window.__agyDom.probeSurfaceGuard() : null")
        except Exception:
            surf_snap = None
        if isinstance(surf_snap, dict):
            _sg_initial = str(surf_snap.get("active_surface") or "unknown")
            _sg_recovered = False
            try:
                import agent_guard as _ag  # noqa: E402
                verdict = _ag.evaluate_surface_preflight(surf_snap, requested_surface="chat", allow_task_surface=False)
                if not verdict.get("ok") and verdict.get("action") == "switch_to_chat":
                    clicked = bool(self.t.eval_js("window.__agyDom && window.__agyDom.clickChatSurface ? window.__agyDom.clickChatSurface() : false"))
                    if clicked:
                        for _ in range(8):
                            self.t.sleep(0.15)
                            cur_snap = self.t.eval_js("window.__agyDom && window.__agyDom.probeSurfaceGuard ? window.__agyDom.probeSurfaceGuard() : null")
                            if isinstance(cur_snap, dict):
                                surf_snap = cur_snap
                                if str(cur_snap.get("active_surface") or "").lower() in ("chat", "none"):
                                    _sg_recovered = True
                                    break
                    verdict = _ag.evaluate_surface_preflight(surf_snap, requested_surface="chat", allow_task_surface=False, already_switched=True)
                try:
                    _ag.record_surface_guard_event(
                        None,
                        requested_surface="chat",
                        initial_surface=_sg_initial,
                        active_surface=str(surf_snap.get("active_surface") or "unknown"),
                        verdict=verdict,
                        recovered=_sg_recovered,
                        guard_overhead_ms=round((time.monotonic() - _sg_t0) * 1000.0, 2),
                        channel=str(getattr(self.t, "channel_name", None) or "browser-harness"),
                    )
                except Exception:
                    pass
            except Exception as exc:
                raise WebRelayError(f"SURFACE_GUARD_ERROR: {exc}") from exc
            if not verdict.get("ok"):
                raise WebRelayError(f"{verdict.get('error_code') or 'SURFACE_GUARD_BLOCKED'}: {verdict.get('error') or 'Surface preflight blocked submit'}")
        canary = f"<!-- AGY_EOF_{int(time.time() * 1000) & 0xffffffff:08x} -->"
        payload = text if text.rstrip().endswith(canary) else (f"{text}\n\n{canary}" if text else canary)
        if len(json.dumps(payload)) <= 24576:
            ins = self.t.call_js(INSERT_TEXT_JS, {"selectors": list(DEFAULT_EDITOR_SELECTORS), "text": payload})
        else:
            ins = None
            try:
                self.t.eval_js("window.__agyPromptChunks = []")
                for ch in _split_safe_eval_chunks(payload, max_json_bytes=HARNESS_MAX_EVAL_JSON_BYTES):
                    self.t.eval_js("(c) => { (window.__agyPromptChunks = window.__agyPromptChunks || []).push(c); return window.__agyPromptChunks.length; }", ch)
                ins = self.t.eval_js(
                    "(a) => { const txt = (window.__agyPromptChunks || []).join(''); delete window.__agyPromptChunks; "
                    f"const r = ({INSERT_TEXT_JS.strip()})({{selectors: a.selectors, text: txt}}); "
                    "const t = (r && typeof r.text === 'string') ? r.text : ''; "
                    "return r && typeof r === 'object' ? {ok: Boolean(r.ok), method: r.method || '', length: t.length, tail: t.slice(-256)} : r; }",
                    {"selectors": list(DEFAULT_EDITOR_SELECTORS)},
                )
            finally:
                with contextlib.suppress(Exception):
                    self.t.eval_js("delete window.__agyPromptChunks")
        ins_tail = str((ins.get("tail") if isinstance(ins, dict) and "tail" in ins else ins.get("text")) or "") if isinstance(ins, dict) else ""
        if ins is not True and not (isinstance(ins, dict) and ins.get("ok") and ins_tail.rstrip().endswith(canary)):
            self.t.call_js(CLEAR_EDITOR_JS, {"selectors": list(DEFAULT_EDITOR_SELECTORS)})
            if len(payload) > 2048 or "\n" in payload:
                p_insert_body = (
                    'for (const sel of ["rich-textarea .ql-editor", ".ql-editor"].concat(Array.isArray(a.selectors) ? a.selectors : [])) {'
                    ' const el = document.querySelector(sel); if (!el) continue; el.focus();'
                    ' if (el.tagName && el.tagName.toLowerCase() === "textarea") { el.value = txt; el.dispatchEvent(new Event("input", {bubbles: true})); return true; }'
                    ' const p = document.createElement("p"); p.textContent = txt; el.replaceChildren(p);'
                    ' el.dispatchEvent(new InputEvent("input", {bubbles: true, inputType: "insertFromPaste"})); return true; } return false;'
                )
                if len(json.dumps(payload)) <= 24576:
                    self.t.eval_js(
                        f"(a) => {{ const txt = a.text; {p_insert_body} }}",
                        {"selectors": list(DEFAULT_EDITOR_SELECTORS), "text": payload},
                    )
                else:
                    try:
                        self.t.eval_js("window.__agyPromptChunks = []")
                        for ch in _split_safe_eval_chunks(payload, max_json_bytes=HARNESS_MAX_EVAL_JSON_BYTES):
                            self.t.eval_js("(c) => { (window.__agyPromptChunks = window.__agyPromptChunks || []).push(c); return window.__agyPromptChunks.length; }", ch)
                        self.t.eval_js(
                            f"(a) => {{ const txt = (window.__agyPromptChunks || []).join(''); delete window.__agyPromptChunks; {p_insert_body} }}",
                            {"selectors": list(DEFAULT_EDITOR_SELECTORS)},
                        )
                    finally:
                        with contextlib.suppress(Exception):
                            self.t.eval_js("delete window.__agyPromptChunks")
            else:
                for ch in _split_safe_eval_chunks(payload, max_json_bytes=16384):
                    self.t.cdp("Input.insertText", text=ch)
            if len(json.dumps(payload)) <= 24576:
                read_res = self.t.call_js(READ_EDITOR_TEXT_JS, {"selectors": list(DEFAULT_EDITOR_SELECTORS)})
                read_tail = str((read_res.get("text") if isinstance(read_res, dict) else read_res) or "")
            else:
                read_res = self.t.eval_js(
                    f"(a) => {{ const r = ({READ_EDITOR_TEXT_JS.strip()})(a); "
                    "const t = (r && typeof r.text === 'string') ? r.text : (typeof r === 'string' ? r : ''); "
                    "return {found: Boolean(r && r.found !== false), length: t.length, tail: t.slice(-256)}; }",
                    {"selectors": list(DEFAULT_EDITOR_SELECTORS)},
                )
                read_tail = str((read_res.get("tail") if isinstance(read_res, dict) else read_res) or "")
            if not read_tail.rstrip().endswith(canary):
                raise RuntimeError(f"Prompt injection truncated or missing EOF canary ({canary}); refusing to click Send.")
        self.t.sleep(0.2)
        initial_count = int(self.t.eval_js("document.querySelectorAll('model-response, [data-test-id=\"model-response\"]').length") or 0)
        initial_user_count = int(self.t.eval_js("document.querySelectorAll('user-query, [data-test-id=\"user-query\"]').length") or 0)
        with contextlib.suppress(Exception):
            self.t.call_js(gemini_dom_js.TAG_BASELINE_TURNS_JS, {"selectors": ["model-response", '[data-test-id="model-response"]']})
        self.t.eval_js("(" + gemini_dom_js.COMPOSER_CONTROLS_JS.strip() + ")().clickSendButton()")
        sub_expr = "(() => { const box = document.querySelector('rich-textarea div[role=\"textbox\"], rich-textarea div[contenteditable=\"true\"], div[contenteditable=\"true\"][role=\"textbox\"], [data-test-id=\"prompt-input\"][contenteditable=\"true\"], textarea'); return !box || !((box.innerText || box.value || '').trim()) || document.querySelectorAll('model-response, [data-test-id=\"model-response\"]').length > " + str(initial_count) + " || document.querySelectorAll('user-query, [data-test-id=\"user-query\"]').length > " + str(initial_user_count) + " || Boolean((" + gemini_dom_js.STOP_CONTROLS_JS.strip() + ")().isStopActive()); })()"
        if not self.t.poll_until(lambda: self.t.eval_js(sub_expr), 5.0, 0.3) and self.t.eval_js("(" + gemini_dom_js.COMPOSER_CONTROLS_JS.strip() + ")().canDispatchEnter()"):
            self.t.dispatch_key('rich-textarea div[role="textbox"], div[contenteditable="true"][role="textbox"], [data-test-id="prompt-input"][contenteditable="true"]', "Enter", "keydown")
            self.t.sleep(0.5)
        return initial_count

    def save_generated_assets_harness(self, min_idx, out_dir):
        if not out_dir or not (imgs := self.t.call_js(_JS_SNIPPETS["collect_assets"], int(min_idx)) or []):
            return []
        os.makedirs(out_dir, exist_ok=True)
        saved = []
        for i, item in enumerate(imgs):
            if not (src := str(item.get("src") or "") if isinstance(item, dict) else ""):
                continue
            dest, ujs = os.path.join(out_dir, f"gemini_asset_{i + 1:02d}{'.jpg' if src.startswith('data:image/jpeg') else ('.webp' if src.startswith('data:image/webp') else '.png')}"), json.dumps(src)
            for fn in (
                lambda s=src: s if s.startswith("data:image/") else "",
                lambda u=ujs: ((er := self.t.cdp("Runtime.evaluate", expression=_JS_SNIPPETS["fetch_b64"].replace("__URL__", u), awaitPromise=True, returnByValue=True)).get("result") or {}).get("value", "") if isinstance(er, dict) else "",
                lambda u=ujs: self.t.eval_js(_JS_SNIPPETS["canvas_b64"].replace("__URL__", u)) or "",
            ):
                with contextlib.suppress(Exception):
                    if isinstance(du := fn(), str) and "," in du and (raw := base64.b64decode(du.split(",", 1)[1].strip())):
                        Path(dest).write_bytes(raw)
                        saved.append(dest)
                        break
            else:
                with contextlib.suppress(Exception):
                    if isinstance(r := self.t.eval_js(_JS_SNIPPETS["img_rect"].replace("__URL__", ujs)), dict) and float(r.get("width") or 0) > 0:
                        self.t.sleep(0.15)
                        if isinstance(shot := self.t.cdp("Page.captureScreenshot", format="png", clip={"x": r["x"], "y": r["y"], "width": r["width"], "height": r["height"], "scale": 1}), dict) and shot.get("data"):
                            Path(dest).write_bytes(base64.b64decode(shot["data"]))
                            saved.append(dest)
        return saved

    @staticmethod
    def should_extend_grace(tracker: StreamSettleTracker, eff_now: float, stream_idle_s: float, *, thinking_grace_s: float = DEFAULT_THINKING_GRACE_SECONDS, href_or_path: Optional[str] = None) -> bool:
        if tracker.max_len <= 0 and tracker.max_img_count <= 0:
            has_turn_count = int(getattr(tracker, "max_response_count", 0) or 0) > int(getattr(tracker, "baseline_count", 0) or 0)
            raw_href = str(href_or_path if href_or_path is not None else (getattr(tracker, "last_href", "") or "")).strip()
            path = urllib.parse.urlsplit(raw_href).path if "://" in raw_href else raw_href.split("?", 1)[0].split("#", 1)[0]
            has_chat_id = bool(re.search(r"/app/[A-Za-z0-9_-]+", path))
            if not (has_turn_count or has_chat_id):
                return False
            stop_active = bool(getattr(tracker, "last_stop_visible", False))
            last_stop_at = getattr(tracker, "last_stop_visible_at", None)
            stop_recent = stop_active or (last_stop_at is not None and (eff_now - last_stop_at) <= 15.0)
            if not stop_recent:
                return False
            start_at = getattr(tracker, "thinking_grace_start_at", None)
            if start_at is None:
                start_at = float(eff_now)
                tracker.thinking_grace_start_at = start_at
                tracker.grace_entered = True
            return (eff_now - start_at) <= float(thinking_grace_s)
        if tracker.last_growth_at is None or (eff_now - tracker.last_growth_at) > stream_idle_s:
            return False
        if tracker.grace_entered:
            return tracker.grace_stop_gone_at is None or (eff_now - tracker.grace_stop_gone_at) <= 15.0
        return True

def _select_gemini_model(page, requested_model, thinking=""):
    _MODEL_SELECT_DIAG_LOCAL.last_diag = {}
    _, sel, fb, diag = GeminiRelayDriver(_PlaywrightTransport(page)).select_model(_build_model_candidates(requested_model), thinking=thinking)
    _MODEL_SELECT_DIAG_LOCAL.last_diag = diag
    return sel, fb

def _upload_playwright_attachments(page, specs, *, upload_timeout=30.0, debug_upload=False, upload_stall_fast_fail_s=None, bridge_root=None):
    GeminiRelayDriver(_PlaywrightTransport(page, bridge_root=bridge_root)).upload_attachments(specs, upload_timeout=upload_timeout, debug_upload=debug_upload, upload_stall_fast_fail_s=upload_stall_fast_fail_s)

def inject_prompt_paste(page: Any, prompt_text: str, *, editor_selectors: Sequence[str] = DEFAULT_EDITOR_SELECTORS, canary_nonce: Optional[str] = None, chunk_bytes: int = DEFAULT_PASTE_CHUNK_BYTES) -> Dict[str, Any]:
    canary, raw = network_profile.make_eof_canary(canary_nonce), str(prompt_text or "")
    payload, sels = (raw if raw.rstrip().endswith(canary) else (f"{raw}\n\n{canary}" if raw else canary)), list(editor_selectors)
    pr = None
    with contextlib.suppress(Exception):
        pr = page.evaluate(SYNTHETIC_PASTE_JS, {"selectors": sels, "text": payload})
    if isinstance(pr, dict) and pr.get("ok") is True and network_profile.verify_eof_canary(pr.get("text") if isinstance(pr.get("text"), str) else _extract_editor_text(page, sels), canary):
        return {"ok": True, "method": str(pr.get("method") or "synthetic_paste"), "canary": canary, "canary_verified": True, "chunks": 1, "utf16_chars": network_profile.utf16_len(payload), "utf8_bytes": len(payload.encode("utf-8"))}
    with contextlib.suppress(Exception):
        page.evaluate(CLEAR_EDITOR_JS, {"selectors": sels})
    kb = getattr(page, "keyboard", None)
    if not callable(ins := (getattr(kb, "insert_text", None) or getattr(kb, "insertText", None)) if kb is not None else None):
        raise WebRelayError(f"Prompt injection failed synthetic paste and page exposes no keyboard.insert_text ({canary}).")
    for ch in (chunks := _chunk_text_utf8(payload, max_bytes=chunk_bytes)):
        ins(ch)
    if not network_profile.verify_eof_canary(_extract_editor_text(page, sels), canary):
        raise WebRelayError(f"Prompt injection truncated or missing EOF canary ({canary}); refusing to click Send.")
    return {"ok": True, "method": "chunked_insert_text", "canary": canary, "canary_verified": True, "chunks": len(chunks), "utf16_chars": network_profile.utf16_len(payload), "utf8_bytes": len(payload.encode("utf-8"))}

def _insert_prompt_fast(page, editor, editor_selectors, prompt_text):
    editor.click()
    inject_prompt_paste(page, prompt_text, editor_selectors=editor_selectors)

def _is_stop_button_visible(page):
    with contextlib.suppress(Exception):
        if isinstance(res := page.evaluate(gemini_dom_js.CHECK_STOP_ACTIVE_JS), bool):
            return res
    return any(_pw_is_visible(page.locator(sel).first, 150) for sel in gemini_dom_js.SCOPED_STOP_SELECTORS)

def _count_response_elements(page, response_selectors):
    best = 0
    for sel in response_selectors:
        with contextlib.suppress(Exception):
            if isinstance(cnt := page.locator(sel).count(), int) and cnt > best:
                best = cnt
    return best

def _extract_latest_response_markdown(page, response_selectors, min_index=0):
    with contextlib.suppress(Exception):
        if isinstance(md := page.evaluate(EXTRACT_RESPONSE_MARKDOWN_JS, {"selectors": list(response_selectors), "minIndex": int(min_index)}), str) and (norm := normalize_stream_text(md)) and not is_bare_extraction_sentinel(norm, _already_normalized=True):
            return norm
    for sel in response_selectors:
        with contextlib.suppress(Exception):
            locs = page.locator(sel)
            if isinstance(cnt := locs.count(), int) and cnt > min_index and isinstance(txt := locs.nth(cnt - 1).inner_text(), str) and (norm := normalize_stream_text(txt)) and not is_bare_extraction_sentinel(norm, _already_normalized=True):
                return norm
    return ""

def _pw_collect_tab_urls(browser):
    urls = []
    with contextlib.suppress(Exception):
        for ctx in getattr(browser, "contexts", []) or []:
            for pg in getattr(ctx, "pages", []) or []:
                if isinstance(u := getattr(pg, "url", None), str) and u:
                    urls.append(u)
    return urls

def _raise_cdp_timeout(task_id, timeout, page, base_msg, partial_md="", *, phase=""):
    chat_url = redact_ws_url(str(getattr(page, "url", "") or "").strip()) or ""
    raise WebRelayTimeoutError(_format_timeout_recovery_hint(base_msg=base_msg, task_id=task_id, timeout_s=int(timeout), chat_url=chat_url, partial_chars=len(partial_md)), partial_md=partial_md, partial_chars=len(partial_md), chat_url=chat_url, timeout_s=int(timeout), task_id=task_id, phase=phase)

def _eff_grace_cap(timeout):
    return resolve_stream_grace_seconds(int(timeout)) if (int(timeout) >= MIN_STREAM_GRACE_TIMEOUT_SECONDS or os.environ.get("AGY_BRIDGE_FORCE_STREAM_GRACE", "").strip().lower() in ("1", "true", "yes", "on")) else 0

def _pw_click_send(page):
    with contextlib.suppress(Exception):
        if (dc := page.evaluate(gemini_dom_js.CLICK_SEND_BUTTON_JS)) is True:
            return
        if isinstance(dc, bool):
            ce = page.evaluate(gemini_dom_js.CAN_DISPATCH_ENTER_JS)
            if ce is True or (not isinstance(ce, bool) and not _is_stop_button_visible(page)):
                page.keyboard.press("Enter")
            return
    for strict in (True, False):
        for sel in gemini_dom_js.SCOPED_SEND_SELECTORS:
            with contextlib.suppress(Exception):
                btn, ms = page.locator(sel).first, 800 if strict else 500
                v, e = btn.is_visible(timeout=ms), btn.is_enabled(timeout=ms)
                if (v is True and e is True) if strict else (bool(v) and bool(e)):
                    btn.click()
                    return
    ce = None
    with contextlib.suppress(Exception):
        ce = page.evaluate(gemini_dom_js.CAN_DISPATCH_ENTER_JS)
    if ce is True or (not isinstance(ce, bool) and not _is_stop_button_visible(page)):
        page.keyboard.press("Enter")

def _has_spinner_visible(page) -> bool:
    with contextlib.suppress(Exception):
        res = page.evaluate("(() => Array.from(document.querySelectorAll('mat-progress-spinner, [role=\"progressbar\"], .loading-indicator')).some(sp => { if (sp.closest && sp.closest('uploader-file-preview, nav, header, bard-sidenav, mat-sidenav, [role=\"navigation\"], [role=\"banner\"], .sidenav-with-history-container')) return false; const r = sp.getBoundingClientRect(), s = getComputedStyle(sp); return r.width > 0 && r.height > 0 && s.display !== 'none' && s.visibility !== 'hidden'; }))()")
        if isinstance(res, bool):
            return res
    return False

def _extract_cdp_port_from_url(cdp_url: Optional[str]) -> Optional[int]:
    with contextlib.suppress(ValueError):
        return urllib.parse.urlsplit(str(cdp_url or "").strip()).port
    return None

def relay_via_web_gemini(task_id: str, prompt_text: str, *, cdp_url: str = DEFAULT_CDP_URL, model: str = "4 Neon", thinking: str = "XHigh", timeout: int = 180, gem_url: Optional[str] = None, skip_cdp_probe: bool = False, attachments: Sequence[Path] = (), wait_allow_seconds: float = DEFAULT_ALLOW_WAIT_SECONDS, upload_timeout: float = 30.0, debug_upload: bool = False, reuse_existing: bool = True, active_port_file: Optional[Path] = None, upload_stall_fast_fail_s: Optional[float] = None, bridge_root: Optional[Union[str, Path]] = None) -> Dict[str, Any]:
    del reuse_existing
    _preflight_web_circuit_and_proxy(bridge_root=bridge_root, cdp_port=_extract_cdp_port_from_url(cdp_url))
    if not _playwright_available():
        raise WebRelayError("Playwright is not installed; install playwright or use --mode bundle")
    connect_target, browser_reused = cdp_url, str(cdp_url).strip().lower().startswith(("ws://", "wss://"))
    if not skip_cdp_probe:
        disc = discover_cdp_endpoint(cdp_url, active_port_file, DEFAULT_STATUS_PROBE_TIMEOUT_SECONDS)
        if disc.get("state") == "permission_blocked":
            raise WebRelayAuthError(f"Chrome remote-debugging Allow popup is pending ({disc.get('detail')}). Run `agy-bridge browser connect --wait-allow {int(max(1.0, wait_allow_seconds))}` and click Allow.")
        if not disc.get("reachable"):
            raise WebRelayError(f"CDP endpoint {cdp_url} is not reachable ({disc.get('detail')}). Run `agy-bridge browser start` or `agy-bridge browser connect` first.")
        connect_target, browser_reused = (disc.get("browser_ws_url") or cdp_url), (disc.get("source") in ("DevToolsActivePort", "explicit_ws"))
    started_at = time.monotonic()
    with _stage_relay_attachments("agy_cdp_upload_", None, [Path(p) for p in attachments if p is not None], skip_missing=False) as (specs, attach_chars):
        with _open_cdp_browser(connect_target, resolve_cdp_connect_timeout_ms(wait_allow_seconds)) as browser:
            route = infer_gemini_route(_pw_collect_tab_urls(browser), None if (gem_url is not None and gem_url.strip().rstrip("/") == DEFAULT_GEMINI_URL) else gem_url)
            ctx = browser.contexts[0] if browser.contexts else browser.new_context()
            page = ctx.new_page()
            try:
                page.goto(target_url := route["clean_url"], wait_until="domcontentloaded", timeout=30000)
                if ar := _check_auth_or_captcha(page, bridge_root=bridge_root):
                    raise WebRelayAuthError(f"Web Gemini requires manual login or verification ({ar}). Log into https://gemini.google.com/app in Chrome once.")
                editor = None
                for sel in _EDITOR_SELECTORS:
                    with contextlib.suppress(Exception):
                        (loc := page.locator(sel).first).wait_for(state="visible", timeout=5000)
                        editor = loc
                        break
                if editor is None:
                    if pa := _check_auth_or_captcha(page, bridge_root=bridge_root):
                        raise WebRelayAuthError(f"Web Gemini login/CAPTCHA gate detected ({pa}).")
                    raise WebRelayError(f"Could not locate Gemini prompt input on {target_url} for task {task_id}")
                pf = preflight_cdp_tab(page, budget_s=DEFAULT_TAB_PREFLIGHT_BUDGET_S, bridge_root=bridge_root)
                if pf.get("action") == "trip_breaker":
                    raise WebRelayAuthError(f"Web Gemini verification gate detected ({pf.get('reason')}).")
                if not pf.get("ok") and pf.get("reason") != "preflight_invalid_probe_result":
                    with contextlib.suppress(Exception):
                        page.close()
                    page = ctx.new_page()
                    page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
                    if ar2 := _check_auth_or_captcha(page, bridge_root=bridge_root):
                        raise WebRelayAuthError(f"Web Gemini requires manual login or verification ({ar2}).")
                    editor = None
                    for sel in _EDITOR_SELECTORS:
                        with contextlib.suppress(Exception):
                            (loc := page.locator(sel).first).wait_for(state="visible", timeout=5000)
                            editor = loc
                            break
                    if editor is None:
                        if pa2 := _check_auth_or_captcha(page, bridge_root=bridge_root):
                            raise WebRelayAuthError(f"Web Gemini login/CAPTCHA gate detected ({pa2}).")
                        raise WebRelayError(f"Could not locate Gemini prompt input on {target_url} after tab rotation for task {task_id}")
                _MODEL_SELECT_DIAG_LOCAL.last_diag = {}
                selected_model, fallback_used = _select_gemini_model(page, model, thinking=thinking)
                cdp_model_diag = dict(getattr(_MODEL_SELECT_DIAG_LOCAL, "last_diag", None) or {})
                if specs:
                    _upload_playwright_attachments(page, specs, upload_timeout=upload_timeout, debug_upload=debug_upload, bridge_root=bridge_root, **({"upload_stall_fast_fail_s": upload_stall_fast_fail_s} if upload_stall_fast_fail_s is not None else {}))
                _insert_prompt_fast(page, editor, _EDITOR_SELECTORS, prompt_text)
                initial_count = _count_response_elements(page, _RESPONSE_SELECTORS)
                _pw_click_send(page)
                wd_cfg = resolve_stream_watchdog_budgets(selected_model or model, thinking, timeout)
                force_legacy_grace = os.environ.get("AGY_BRIDGE_FORCE_STREAM_GRACE", "").strip().lower() in ("1", "true", "yes", "on") and not any(os.environ.get(k, "").strip() for k in ("AGY_BRIDGE_TTFT_S", "AGY_BRIDGE_STREAM_IDLE_S", "AGY_BRIDGE_MAX_WALL_S"))
                eff_wall_cap = float(timeout) if force_legacy_grace else wd_cfg["max_wall_s"]
                send_t0 = time.monotonic()
                eff_wall_span = max(1.0 if not force_legacy_grace else 15.0, eff_wall_cap)
                grace_cap = (_eff_grace_cap(timeout) if (force_legacy_grace or not wd_cfg.get("max_wall_strict")) else 0)
                base_dl, hard_dl = send_t0 + eff_wall_span, send_t0 + eff_wall_span + grace_cap
                hard_wall_span = eff_wall_span + grace_cap
                tracker = StreamSettleTracker(
                    baseline_count=initial_count,
                    min_stable_hits=3,
                    min_stable_span_s=2.0,
                    ttft_s=None if force_legacy_grace else wd_cfg["ttft_s"],
                    stream_idle_s=None if force_legacy_grace else wd_cfg["stream_idle_s"],
                    thinking_idle_s=None if force_legacy_grace else wd_cfg["thinking_idle_s"],
                    max_wall_s=None if force_legacy_grace else eff_wall_span,
                    started_at=send_t0,
                )
                last_md, v_off, timed_out, wd_hit = "", 0.0, True, None
                health_mon = ThinkingHealthMonitor()
                while True:
                    now = time.monotonic()
                    eff_now = now + v_off
                    if force_legacy_grace and now >= base_dl and (grace_cap <= 0 or now >= hard_dl or not GeminiRelayDriver.should_extend_grace(tracker, eff_now, DEFAULT_STREAM_IDLE_SECONDS)):
                        break
                    stop_act, cur_md, obs_cnt = _is_stop_button_visible(page), _extract_latest_response_markdown(page, _RESPONSE_SELECTORS, min_index=initial_count), _count_response_elements(page, _RESPONSE_SELECTORS)
                    spin_act = _has_spinner_visible(page)
                    page_href = pg_u if isinstance(pg_u := getattr(page, "url", None), str) else ""
                    probed_health = False
                    dom_health = None
                    if health_mon.should_probe(eff_now):
                        probed_health = True
                        health_mon.record_probe(eff_now)
                        with contextlib.suppress(Exception):
                            raw_h = page.evaluate(_JS_SNIPPETS["thinking_health"])
                            if isinstance(raw_h, Mapping):
                                dom_health = raw_h
                    if (h_issue := classify_thinking_dom_health(href=page_href, dom_health=dom_health)) is not None:
                        if h_issue.get("trip_breaker"):
                            with contextlib.suppress(Exception):
                                trip_web_circuit_breaker(bridge_root, reason=str(h_issue.get("reason") or "google_sorry_captcha"), ttl_s=float(h_issue.get("ttl_s") or WEB_CIRCUIT_BREAKER_TTL_S), detail=str(h_issue.get("detail") or "")[:240])
                        if h_issue.get("circuit_open"):
                            raise WebRelayCircuitOpenError(
                                f"Web Gemini {h_issue['reason']} during thinking/streaming ({task_id}): {h_issue['detail']}",
                                reason=str(h_issue["reason"]),
                                remaining_s=float(h_issue.get("ttl_s") or DEFAULT_CHROME_NETWORK_BREAKER_TTL_S),
                            )
                        if h_issue.get("auth_error"):
                            raise WebRelayAuthError(f"Web Gemini {h_issue['reason']} during thinking/streaming ({task_id}): {h_issue['detail']}")
                        raise WebRelayError(f"Web Gemini {h_issue['reason']} during thinking/streaming ({task_id}): {h_issue['detail']}")
                    snap = tracker.update(text=cur_md, response_count=(initial_count + 1 if cur_md and obs_cnt <= initial_count else obs_cnt), stop_visible=stop_act, has_spinner=spin_act, now=eff_now, href_or_path=page_href)
                    last_md = snap.normalized_text if snap.normalized_text else ("" if not cur_md else last_md)
                    if snap.settled:
                        timed_out = False
                        break
                    if not force_legacy_grace:
                        thinking_active, dead_hit = health_mon.update(eff_now=eff_now, tracker=tracker, stop_active=stop_act, has_spinner=spin_act, probed_this_tick=probed_health)
                        if dead_hit is not None:
                            wd_hit = dead_hit
                            break
                        if not wd_cfg.get("max_wall_strict") and grace_cap > 0 and (eff_now - send_t0) >= eff_wall_span:
                            eff_grace_idle = wd_cfg["thinking_idle_s"] if thinking_active else wd_cfg["stream_idle_s"]
                            tracker.max_wall_s = hard_wall_span if GeminiRelayDriver.should_extend_grace(tracker, eff_now, eff_grace_idle) else eff_wall_span
                        if (wd_hit := tracker.check_watchdog(eff_now, has_spinner=spin_act, thinking_active=thinking_active)) is not None:
                            break
                    t0 = time.monotonic()
                    time.sleep(1.0)
                    if (time.monotonic() - t0) < 0.1:
                        v_off += 1.0
                if timed_out:
                    if wd_hit is not None:
                        wd_phase = str(wd_hit.get("phase") or "")
                        partial = "" if wd_phase in ("ttft", "thinking_dead_tab") else (_extract_latest_response_markdown(page, _RESPONSE_SELECTORS, min_index=initial_count) or last_md or "").strip()
                        _raise_cdp_timeout(task_id, timeout, page, f"Timed out in streaming watchdog (phase={wd_phase}, {wd_hit['elapsed_s']:.1f}s/{wd_hit['limit_s']:.1f}s) ({task_id})", partial, phase=wd_phase)
                    partial = (_extract_latest_response_markdown(page, _RESPONSE_SELECTORS, min_index=initial_count) or last_md or "").strip()
                    _raise_cdp_timeout(task_id, timeout, page, f"Timed out mid-stream while Gemini was still generating ({task_id})" if _is_stop_button_visible(page) else (f"Timed out before Gemini response settled ({task_id})" if partial else f"Timed out after {timeout}s waiting for Gemini web response over CDP ({task_id})"), partial)
                if not last_md and not (last_md := (_extract_latest_response_markdown(page, _RESPONSE_SELECTORS, min_index=initial_count) or "").strip()):
                    _raise_cdp_timeout(task_id, timeout, page, f"Timed out after {timeout}s waiting for Gemini web response over CDP ({task_id})")
                if _is_sorry_or_429_or_captcha(last_md):
                    trip_web_circuit_breaker(bridge_root, reason="google_sorry_captcha", ttl_s=WEB_CIRCUIT_BREAKER_TTL_S, detail=last_md[:240])
                    raise WebRelayAuthError(f"Web Gemini rate-limit/challenge detected via cdp ({task_id}): {last_md[:200]}")
                if is_upstream_soft_error_text(last_md, prompt_text=prompt_text):
                    raise WebRelayError(f"Upstream Gemini soft error via cdp ({task_id}): {last_md[:200]}")
                if _web_circuit_breaker_path(bridge_root).is_file():
                    with contextlib.suppress(Exception):
                        reset_web_circuit_breaker(bridge_root)
                return _finalize_relay_meta({"result_md": last_md, "selected_model": selected_model, "fallback_used": fallback_used, "latency_s": round(max(0.0, time.monotonic() - started_at), 3), "raw_chars": len(prompt_text) + attach_chars, "result_chars": len(last_md), "gemini_account_prefix": route["account_prefix"], "gemini_url": target_url, "browser_reused": browser_reused}, cdp_model_diag, target_url)
            except WebRelayCircuitOpenError:
                raise
            except Exception as exc:
                cur_u = raw_u if isinstance(raw_u := getattr(page, "url", None), str) else ""
                if net_err := _detect_chrome_network_error(url=cur_u, err_text=str(exc)):
                    reason = f"chrome_network_error:{net_err}"
                    with contextlib.suppress(Exception):
                        trip_web_circuit_breaker(bridge_root, reason=reason, ttl_s=DEFAULT_CHROME_NETWORK_BREAKER_TTL_S, detail=str(exc)[:240])
                    raise WebRelayCircuitOpenError(
                        f"Web Gemini circuit tripped ({reason}): {exc}",
                        reason=reason,
                        remaining_s=DEFAULT_CHROME_NETWORK_BREAKER_TTL_S,
                    ) from exc
                raise
            finally:
                with contextlib.suppress(Exception):
                    page.close()

def _resolve_tool_bin(env_var, cfg_path, orig_path, cmd_name):
    for raw in ([os.environ.get(env_var, "").strip()] if os.environ.get(env_var, "").strip() else []) + ([cfg_path] if cfg_path != orig_path else []):
        return c if (c := Path(raw).expanduser()).is_file() and os.access(c, os.X_OK) else None
    c = Path(wb) if (wb := shutil.which(cmd_name)) else cfg_path.expanduser()
    return c if c.is_file() and os.access(c, os.X_OK) else None

def _resolve_browser_harness_bin():
    return _resolve_tool_bin("AGY_BRIDGE_BROWSER_HARNESS", BROWSER_HARNESS_PATH, _ORIG_BROWSER_HARNESS_PATH, "browser-harness")

def get_browser_harness_status(require_existing_daemon: bool = False) -> Dict[str, Any]:
    def _pl(inst, da=False, ta=False, rdy=False, cr=False, perm=False, use=False, need=False, det=""):
        return {"installed": inst, "daemon_alive": da, "tab_attached": ta, "ready_for_relay": rdy, "browser_ready": rdy, "chrome_running": cr, "permission_blocked": perm, "usable": use, "needs_connect": need, "detail": det}
    if (hbin := _resolve_browser_harness_bin()) is None:
        return _pl(False, det="browser-harness binary not found")
    try:
        proc = subprocess.run([str(hbin), "doctor", "--json"] + (["--require-existing-daemon"] if require_existing_daemon else []), capture_output=True, text=True, timeout=4.0, check=False)
    except Exception as exc:
        return _pl(True, det=str(exc)[:300])
    data = None
    with contextlib.suppress(Exception):
        if isinstance(p := json.loads((proc.stdout or "").strip()), dict):
            data = p
    if data is None:
        return _pl(True, det=(proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()[:300] or "browser-harness doctor produced no JSON")
    di = data.get("daemon") if isinstance(data.get("daemon"), dict) else {}
    da, ta, cr, det = bool(di.get("alive")), bool(di.get("browser_ready")), bool(data.get("chrome_running")), str(data.get("detail") or (proc.stderr or "").strip() or "")[:300]
    perm = bool(data.get("permission_blocked") or "403" in det or ("allow" in det.lower() and "permission" in det.lower()))
    ready = bool(ta or (da and cr and not perm and "awaiting" not in det.lower()))
    return _pl(True, da, ta, ready, cr, perm, bool(da or cr), bool((da or cr) and not ready), det or f"daemon_alive={da}, tab_attached={ta}, ready_for_relay={ready}, chrome_running={cr}")

def is_browser_harness_available() -> bool:
    return bool(get_browser_harness_status(False).get("usable"))

def _clean_urls(urls):
    out = []
    for u in urls:
        if infer_gemini_route([u])["source"] == "existing_tab":
            with contextlib.suppress(ValueError):
                if (p := urllib.parse.urlsplit((u or "").strip())).scheme and p.netloc:
                    out.append(f"{p.scheme}://{p.netloc}{p.path}")
    return out

def browser_connect(wait_allow_seconds: float = DEFAULT_ALLOW_WAIT_SECONDS, cdp_url: Optional[str] = None, active_port_file: Optional[Path] = None) -> Dict[str, Any]:
    wait_s, probe_url = max(1.0, float(wait_allow_seconds)), cdp_url or DEFAULT_CDP_URL
    disc = discover_cdp_endpoint(probe_url, active_port_file, DEFAULT_STATUS_PROBE_TIMEOUT_SECONDS)
    print(f"Chrome may show an 'Allow remote debugging?' popup.\nKeep running and click Allow in Chrome; daemon will retain persistent connection.\nWaiting up to {int(wait_s)}s...", file=sys.stderr, flush=True)
    if (hbin := _resolve_browser_harness_bin()) is not None:
        try:
            proc = subprocess.run([str(hbin)], input='import json\nt = list_tabs(include_chrome=False)\nprint("AGY_CONNECT_TABS:" + json.dumps([x.get("url", "") for x in t], ensure_ascii=False), flush=True)\n', capture_output=True, text=True, timeout=wait_s + 15.0, check=False, env=detect_display_env())
        except subprocess.TimeoutExpired as exc:
            raise WebRelayAuthError(f"Timed out after {int(wait_s)}s waiting for Chrome Allow authorization via browser-harness. Re-run `agy-bridge browser connect --wait-allow {int(wait_s)}` and click Allow in Chrome.") from exc
        except OSError as exc:
            raise WebRelayError(f"Failed to run browser-harness connect: {exc}") from exc
        tabs_raw = _extract_json_marker(proc.stdout, "AGY_CONNECT_TABS:", list)
        if tabs_raw is None or proc.returncode != 0:
            err_msg = redact_ws_url((proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()) or ""
            if any(tok in err_msg.lower() for tok in ("403", "allow", "permission", "timeout", "timed out", "unauthorized")):
                raise WebRelayAuthError(f"Chrome authorization pending or denied ({err_msg[-300:]}). Re-run `agy-bridge browser connect --wait-allow {int(wait_s)}` and click Allow.")
            raise WebRelayError(f"browser-harness connect failed: {err_msg[-300:]}")
        tab_urls, st = [str(u) for u in tabs_raw], get_browser_harness_status(False)
        return {"status": "OK", "command": "browser_connect", "channel": "browser-harness", "browser_ready": bool(st.get("browser_ready", True) or tab_urls is not None), "endpoint": disc.get("redacted_ws_url") or redact_ws_url(probe_url), "gemini_tabs": _clean_urls(tab_urls), "tab_count": len(tab_urls), "recommended_action": "Ready for automated relay: agy-bridge relay --task-id <taskId> --mode auto"}
    if not (ws_target := disc.get("browser_ws_url") or (probe_url if (disc.get("reachable") or disc.get("state") == "permission_blocked") else None)):
        raise WebRelayError(f"No existing Chrome CDP endpoint found ({disc.get('detail')}). Start Chrome or run `agy-bridge browser start`.")
    if not _playwright_available():
        raise WebRelayError("Neither browser-harness nor Playwright is installed; cannot connect to Chrome.")
    try:
        with _open_cdp_browser(ws_target, wait_s * 1000.0) as browser:
            tabs = _pw_collect_tab_urls(browser)
    except Exception as exc:
        raise WebRelayAuthError(f"Failed or timed out waiting {int(wait_s)}s for Chrome CDP authorization ({redact_ws_url(str(exc)) or exc}). Re-run `agy-bridge browser connect --wait-allow {int(wait_s)}` and click Allow in Chrome.") from exc
    return {"status": "OK", "command": "browser_connect", "channel": "cdp", "browser_ready": True, "endpoint": disc.get("redacted_ws_url") or redact_ws_url(ws_target), "gemini_tabs": _clean_urls(tabs), "tab_count": len(tabs), "recommended_action": "Ready for automated relay: agy-bridge relay --task-id <taskId> --mode cdp --reuse-existing"}

_UPSTREAM_SOFT_ERROR_PHRASES: Tuple[str, ...] = (
    "sorry, something went wrong",
    "i encountered an error doing what you asked",
    "could you try again",
    "i'm having a hard time fulfilling your request",
    "i seem to be encountering an error",
    "can i try something else for you",
    "there was an error generating",
    "an error occurred while generating",
    "i'm not able to help with that right now",
    "unable to process your request",
)
_UPSTREAM_ALERT_ERROR_PHRASES: Tuple[str, ...] = (
    "sorry, something went wrong",
    "something went wrong",
    "encountered an error",
    "encountering an error",
    "hard time fulfilling",
    "error generating",
    "unable to process your request",
    "not able to help with that",
)
_SOFT_ERROR_HEADER_LINE_RE = re.compile(r"(?m)^\s{0,3}#{1,6}(?:\s+[^\n]*)?$")


def is_upstream_soft_error_text(text: str, *, prompt_text: str = "") -> bool:
    """Return True iff short response text matches a known Gemini upstream soft-error refusal (exempting literal prompt quotes)."""
    if not isinstance(text, str) or not text.strip():
        return False
    stripped = _SOFT_ERROR_HEADER_LINE_RE.sub("", text)
    stripped = re.sub(r"(?m)^\s*>\s?", "", stripped).strip()
    if not (0 < len(stripped) < 280):
        return False
    low = " ".join(stripped.lower().split())
    matched = [p for p in _UPSTREAM_SOFT_ERROR_PHRASES if p in low]
    if not matched:
        return False
    if isinstance(prompt_text, str) and prompt_text.strip():
        prompt_low = " ".join(prompt_text.lower().split())
        if all(p in prompt_low for p in matched):
            return False
    return True


def should_retry_unsubmitted_blank(
    *,
    elapsed_since_send_s: float,
    href_or_path: str,
    response_count: int,
    initial_count: int,
    stop_active: bool,
    has_spinner: bool,
    response_len: int,
    submit_retry_used: bool,
    editor_has_text: Optional[bool] = None,
    retry_at_s: float = 75.0,
    fast_fail_at_s: float = 95.0,
) -> str:
    """Return 'retry_send', 'fast_fail', or 'none' for a bare /app turn stuck after Send."""
    if int(response_count) > int(initial_count) or int(response_len) > 0:
        return "none"
    raw = str(href_or_path or "").strip()
    path = urllib.parse.urlsplit(raw).path if "://" in raw else raw.split("?", 1)[0].split("#", 1)[0]
    if not path.rstrip("/").endswith("/app"):
        return "none"
    elapsed = float(elapsed_since_send_s)
    if elapsed < float(retry_at_s):
        return "none"
    if stop_active or has_spinner:
        return "none" if elapsed < 95.0 else "fast_fail"
    if submit_retry_used:
        return "fast_fail" if elapsed >= float(fast_fail_at_s) else "none"
    if editor_has_text is False:
        return "fast_fail"
    return "retry_send"


def _build_harness_model_candidates(req):
    return list(dict.fromkeys(n for it in (req, "4 Hydrogen") if (n := (it or "").strip())))

def _shared_js_const_pairs(*, js_mode):
    s, dz_on = ("_SRC" if js_mode else "_FN"), os.environ.get("AGY_ENABLE_DROPZONE_UPLOAD", "1").strip().lower() not in ("0", "false", "no", "off")
    raw = [
        ("ENABLE_DROPZONE_UPLOAD", ("true" if js_mode else "True") if dz_on else ("false" if js_mode else "False")),
        ("DROPZONE_MAX_BYTES", str(DROPZONE_MAX_BYTES)), ("DROPZONE_CHUNK_B64_CHARS", str(DROPZONE_CHUNK_B64_CHARS if js_mode else min(DROPZONE_CHUNK_B64_CHARS, HARNESS_DROPZONE_CHUNK_B64_CHARS))),
        ("EXTRACT_JS" + s, EXTRACT_RESPONSE_MARKDOWN_JS.strip()), ("STREAM_SETTLE_JS" + s, STREAM_SETTLE_TRACKER_JS.strip()),
        ("COMPOSER_DOM_JS" + s, gemini_dom_js.COMPOSER_CONTROLS_JS.strip()), ("DROPZONE_JS_SRC" if js_mode else "DROPZONE_UPLOAD_JS_FN", gemini_dom_js.DROPZONE_UPLOAD_JS.strip()),
        ("TAG_BASELINE_TURNS_JS" + s, gemini_dom_js.TAG_BASELINE_TURNS_JS.strip()), ("FIND_ACTIVE_TURN_JS" + s, gemini_dom_js.FIND_ACTIVE_TURN_JS.strip()),
        ("INSERT_JS" + s, INSERT_TEXT_JS.strip()), ("OPEN_MENU_JS" + s, OPEN_UPLOAD_MENU_JS.strip()),
        ("CLICK_ITEM_JS" + s, CLICK_UPLOAD_FILES_MENU_ITEM_JS.strip()), ("SCORE_INPUT_JS" + s, SCORE_AND_MARK_FILE_INPUT_JS.strip()),
        ("PROBE_UPLOAD_JS" + s, PROBE_UPLOAD_STATE_JS.strip()),
        ("SOFT_ERROR_PHRASES", list(_UPSTREAM_SOFT_ERROR_PHRASES)), ("ALERT_ERROR_PHRASES", list(_UPSTREAM_ALERT_ERROR_PHRASES)),
        ("UPLOAD_PREVIEW_SELECTORS", list(UPLOAD_PREVIEW_SELECTORS)), ("UPLOAD_ERROR_SELECTORS", list(UPLOAD_ERROR_SELECTORS)),
        ("RESPONSE_SELECTORS", list(_RESPONSE_SELECTORS)), ("EDITOR_SELECTORS", list(DEFAULT_EDITOR_SELECTORS)),
    ] + ([("AGY_DOM_JS_SRC", gemini_dom_js.AGY_DOM_JS.strip())] if js_mode else [("STOP_DOM_JS_FN", gemini_dom_js.STOP_CONTROLS_JS.strip()), ("CLEAR_EDITOR_JS_FN", CLEAR_EDITOR_JS.strip()), ("READ_EDITOR_JS_FN", READ_EDITOR_TEXT_JS.strip())])
    return [(k, v if k in ("ENABLE_DROPZONE_UPLOAD", "DROPZONE_MAX_BYTES", "DROPZONE_CHUNK_B64_CHARS") else json.dumps(v)) for k, v in raw]

def _build_ego_shared_js_defs() -> str:
    return "\n".join(f"const {k} = {v};" for k, v in _shared_js_const_pairs(js_mode=True)) + "\n" + _EGO_GEMINI_CORE_JS

def compute_cascade_budget_s(timeout_s: int) -> int:
    """Compute bounded cumulative cascade wall-clock budget across all fallback hops."""
    t = max(15, int(timeout_s))
    if t <= 420:
        return min(max(t + 180, int(t * 1.6)), 600)
    return t + 180

def _build_browser_harness_relay_script(*, task_id: str, task_text: str, snapshot_path_str: str = "", attachments: Sequence[str] = (), gemini_url: Optional[str] = DEFAULT_GEMINI_URL, candidates: Optional[List[str]] = None, thinking: str = "XHigh", timeout: int = 240, upload_timeout: float = 30.0, debug_upload: bool = False, tool_mode: str = "", assets_out_dir: Optional[Union[str, Path]] = None, slot_id: int = 0, upload_stall_fast_fail_s: Optional[float] = None, req_file: Optional[Union[str, Path]] = None, bridge_root: Optional[Union[str, Path]] = None) -> str:
    combined = list(dict.fromkeys(s for item in (snapshot_path_str, *list(attachments)) if (s := (item or "").strip())))
    cand_list, target_gemini = (list(candidates) if candidates else _build_harness_model_candidates("4 Neon")), ((gemini_url or "").strip() or DEFAULT_GEMINI_URL)
    assets_dir_str = str(Path(assets_out_dir).expanduser().resolve()) if assets_out_dir is not None and str(assets_out_dir).strip() else ""
    bridge_root_str = str(Path(bridge_root).expanduser().resolve()) if bridge_root is not None and str(bridge_root).strip() else ""
    legacy_single_tab = os.environ.get("AGY_BRIDGE_LEGACY_SINGLE_TAB") == "1"
    spill_req = req_file is not None
    spill_att = spill_req and len(json.dumps(combined)) > 4096
    snap_src = inspect.getsource(StreamSettleSnapshot)
    if not snap_src.lstrip().startswith("@dataclass"):
        snap_src = "@dataclass\n" + snap_src
    stream_settle_py_src = "\n".join([f"_THINKING_TOGGLE_LINE_RE = re.compile({json.dumps(_THINKING_TOGGLE_LINE_RE.pattern)}, re.I)", f"_BARE_SENTINEL_RE = re.compile({json.dumps(_BARE_SENTINEL_RE.pattern)}, re.I)", f"_MULTI_NL_RE = re.compile({json.dumps(_MULTI_NL_RE.pattern)})", f"_FENCE_RE = re.compile({json.dumps(_FENCE_RE.pattern)})", *(inspect.getsource(o) for o in (normalize_stream_text, is_bare_extraction_sentinel, _has_odd_fence)), snap_src, inspect.getsource(StreamSettleTracker)])
    scalars = [
        ("LEGACY_SINGLE_TAB", repr(legacy_single_tab)), ("GEMINI_URL", json.dumps(target_gemini)), ("TASK_ID", json.dumps(task_id)), ("TASK_TEXT", json.dumps("" if spill_req else task_text)),
        ("ATTACHMENTS", json.dumps([] if spill_att else combined)), ("ASSETS_OUT_DIR", json.dumps(assets_dir_str)), ("BRIDGE_ROOT", repr(bridge_root_str or None)), ("CANDIDATES", json.dumps([] if spill_req else cand_list)), ("THINKING", json.dumps(thinking)),
        ("THINKING_CANDIDATES", json.dumps(_build_thinking_candidates(thinking))), ("TOOL_MODE", json.dumps(tool_mode or "")), ("TIMEOUT_S", str(int(max(15, int(timeout))))),
        ("CASCADE_BUDGET_S", str(compute_cascade_budget_s(timeout))), ("STREAM_IDLE_S", str(float(DEFAULT_STREAM_IDLE_SECONDS))),
        ("UPLOAD_TIMEOUT_S", str(float(max(5.0, float(upload_timeout))))), ("RETRY_TIMEOUT_S", str(suggested_retry_timeout(timeout))),
        ("EXTRACT_EVAL_TIMEOUT_S", "max(30.0, min(90.0, float(TIMEOUT_S) * 0.25))"), ("UPLOAD_STALL_FAST_FAIL_S", str(float(resolve_upload_stall_fast_fail_seconds(upload_stall_fast_fail_s)))),
        ("DEBUG_UPLOAD", repr(bool(debug_upload))), ("SLOT_ID", str(int(max(0, int(slot_id))))), ("CHUNK_SIZE", str(HARNESS_PASTE_CHUNK_CHARS)), ("RESULT_PREFIX", "'AGY_RELAY_RESULT_JSON:'"),
        ("RESULT_FILE_PREFIX", "'AGY_RELAY_RESULT_FILE:'"), ("AGY_DOM_JS_SRC", "''"), ("_REPO_DIR", json.dumps(_THIS_DIR)), ("_CHAT_URL_PATH_RE", "re.compile(r'/app/[A-Za-z0-9_-]{6,}')"),
    ] + _shared_js_const_pairs(js_mode=False)
    header = "\n".join(["import json, os, re, sys, time", "from dataclasses import dataclass", "from pathlib import Path", "from typing import Any, Dict, Optional", stream_settle_py_src] + [f"{k} = {v}" for k, v in scalars] + ["if _REPO_DIR not in sys.path:\n    sys.path.insert(0, _REPO_DIR)", "from web_relay import BLOCKED_TELEMETRY_URL_PATTERNS, DEFAULT_CHROME_NETWORK_BREAKER_TTL_S, GeminiRelayDriver, ThinkingHealthMonitor, WEB_CIRCUIT_BREAKER_TTL_S, WebRelayCircuitOpenError, _DOM_HEALTH_BANNER_PHRASES, _HarnessTransport, _JS_SNIPPETS, _detect_chrome_network_error, _extract_account_index, acquire_warm_tab, classify_thinking_dom_health, collect_dead_bridge_orphan_tabs, is_upstream_soft_error_text, mark_warm_tab_in_use, preflight_cdp_tab, register_warm_tab, resolve_stream_watchdog_budgets, resolve_warm_tabs_max, should_retry_unsubmitted_blank, trip_web_circuit_breaker, unmark_warm_tab_in_use"])
    body = r"""
_REQ_FILE = (os.environ.get("AGY_RELAY_REQ_FILE") or "").strip()
if _REQ_FILE and (os.environ.get("AGY_RELAY_IPC_MODE") or "file").strip().lower() != "stdio" and os.path.isfile(_REQ_FILE):
    _req_data = json.loads(Path(_REQ_FILE).read_text(encoding="utf-8"))
    TASK_TEXT = str(_req_data.get("task_text", TASK_TEXT))
    ATTACHMENTS = list(_req_data.get("attachments", ATTACHMENTS))
    CANDIDATES = list(_req_data.get("candidates", CANDIDATES))
    AGY_DOM_JS_SRC = str(_req_data.get("agy_dom_js", AGY_DOM_JS_SRC))
def _persist_chat_url(url_val):
    target = (os.environ.get("AGY_BRIDGE_CHAT_URL_FILE") or "").strip()
    if not target or not url_val: return
    tmp_p = f"{target}.{os.getpid()}.tmp"
    try:
        if os.path.dirname(target): os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(tmp_p, "w", encoding="utf-8") as fh: fh.write(str(url_val).strip() + "\n"); fh.flush(); os.fsync(fh.fileno())
        os.replace(tmp_p, target)
    except Exception:
        if os.path.exists(tmp_p): os.unlink(tmp_p)
def _emit(payload):
    raw_json = json.dumps(payload, ensure_ascii=False)
    ipc_mode = (os.environ.get("AGY_RELAY_IPC_MODE") or "file").strip().lower()
    rf = (os.environ.get("AGY_RELAY_RESULT_FILE") or os.environ.get("AGY_BRIDGE_RESULT_FILE") or "").strip()
    if rf and ipc_mode != "stdio":
        tmp_p = f"{rf}.{os.getpid()}.tmp"
        try:
            if os.path.dirname(rf): os.makedirs(os.path.dirname(rf), exist_ok=True)
            fd = os.open(tmp_p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(raw_json)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_p, rf)
            try: os.chmod(rf, 0o600)
            except Exception: pass
            print(RESULT_FILE_PREFIX + rf, flush=True)
            return
        except Exception:
            try:
                if os.path.exists(tmp_p): os.unlink(tmp_p)
            except Exception: pass
    print(RESULT_PREFIX + raw_json, flush=True)
def _emit_timeout(err_prefix, chat_url, partial_md="", phase=""): _emit({"ok": False, "auth_error": False, "upload_error": False, "timeout_error": True, "phase": phase, "partial_md": partial_md, "partial_chars": len(partial_md), "chat_url": chat_url, "error": f"{err_prefix}Retry with --timeout __RETRY_TIMEOUT_S__; chat_url={chat_url or '<unavailable>'}. Recover via `agy-bridge pull-doc --task-id {TASK_ID} --latest --collect` or Copy + `agy-bridge submit --task-id {TASK_ID} --clipboard && agy-bridge collect --task-id {TASK_ID}`."})
def _infer_target_url(raw_url):
    req = (raw_url or "").strip()
    if req and req.upper() != "AUTO" and req.rstrip("/") != "https://gemini.google.com/app":
        m_p = re.match(r"^https://gemini\.google\.com(/u/\d+)?(?:/|$)", req); return req, ((m_p.group(1) or "") if m_p else "")
    for getter in (lambda: [t.get("url") for t in list_tabs(include_chrome=False) if isinstance(t, dict)], lambda: [(current_tab() or {}).get("url")]):
        try:
            for u in getter():
                if u and (m := re.match(r"^https://gemini\.google\.com(?P<prefix>/u/\d+)?/app(?:/.*)?$", str(u).split("?", 1)[0].split("#", 1)[0])): return f"https://gemini.google.com{m.group('prefix') or ''}/app", m.group("prefix") or ""
        except Exception: pass
    return "https://gemini.google.com/app", ""
sid = None
if BRIDGE_ROOT and not (os.environ.get("AGY_BRIDGE_ROOT") or "").strip():
    os.environ["AGY_BRIDGE_ROOT"] = str(BRIDGE_ROOT)
def _driver(): return GeminiRelayDriver(_HarnessTransport(cdp_fn=globals().get("cdp"), js_fn=globals().get("js"), goto_fn=globals().get("goto_url"), wait_fn=globals().get("wait") or time.sleep, upload_fn=globals().get("upload_file"), key_fn=globals().get("dispatch_key"), sid_getter=lambda: sid, legacy_single_tab=LEGACY_SINGLE_TAB))
def _s_cdp(m, _response_timeout=30.0, **p): return _driver().t.cdp(m, _response_timeout=_response_timeout, **p)
def _s_js(e, _response_timeout=30.0): return _driver().t.eval_js(e, timeout_s=_response_timeout)
def _s_goto(u, _response_timeout=30.0): return _driver().t.goto(u, timeout_s=_response_timeout)
# AGY_EOF_ AGY_BRIDGE_READY_TIMEOUT_S location.reload() button[aria-label*="mode" i] timeout_waiting_for_gemini_ready(url= readyState= hasBox= hasModeBtn= create image|生成图片 Page.captureScreenshot upload_stall: The task was not submitted.
def _wait_ready(max_wait=35.0): return _driver().wait_ready(max_wait=max_wait, timeout_s=TIMEOUT_S, on_respawn_tab=globals().get("_harness_respawn_tab"))
def _select_model(cand_list, thinking_lvl, diag_out=None): pi, pn, _, _ = _driver().select_model(cand_list, thinking=thinking_lvl, diag_out=diag_out); return pi, pn
def _enable_tool_mode(mode_name): return _driver().enable_tool_mode(mode_name)
def _upload_attachments(file_paths): return _driver().upload_attachments([{"upload_path": str(fp), "display_name": os.path.basename(str(fp))} for fp in file_paths], upload_timeout=UPLOAD_TIMEOUT_S, debug_upload=DEBUG_UPLOAD, upload_stall_fast_fail_s=UPLOAD_STALL_FAST_FAIL_S)
def _insert_and_send(text): return _driver().insert_and_send_harness(text)
def _save_generated_assets(min_idx, out_dir): return _driver().save_generated_assets_harness(min_idx, out_dir)
def _harden_session():
    for _dom in ("Page.enable", "DOM.enable", "Runtime.enable"): _s_cdp(_dom, _response_timeout=15.0)
    for _m, _kw in (("Emulation.setFocusEmulationEnabled", {"enabled": True}), ("Page.setWebLifecycleState", {"state": "active"}), ("Page.setInterceptFileChooserDialog", {"enabled": True}), ("Network.enable", {}), ("Network.setBlockedURLs", {"urls": list(BLOCKED_TELEMETRY_URL_PATTERNS)})):
        try: cdp(_m, session_id=sid, _response_timeout=10.0, **_kw)
        except Exception: pass
def _live_target_ids():
    try:
        res = cdp("Target.getTargets", _response_timeout=10.0)
        if isinstance(res, dict) and isinstance(res.get("targetInfos"), list): return [str(t.get("targetId")) for t in res["targetInfos"] if isinstance(t, dict) and t.get("targetId")]
    except Exception: pass
    return None
def _close_tab_now():
    global tid, sid
    _closed_tid, _close_ok = tid, False
    if sid is not None:
        try: cdp("Target.detachFromTarget", sessionId=sid, _response_timeout=10.0)
        except Exception: pass
    if tid is not None:
        try:
            _cr = cdp("Target.closeTarget", targetId=tid, _response_timeout=10.0)
            _close_ok = isinstance(_cr, dict) and _cr.get("success") is not False
        except Exception: _close_ok = False
    if _closed_tid is not None:
        _can_unmark = _close_ok
        if not _can_unmark:
            _live_now = _live_target_ids()
            _can_unmark = isinstance(_live_now, list) and str(_closed_tid) not in _live_now
        if _can_unmark:
            try: unmark_warm_tab_in_use(_closed_tid)
            except Exception: pass
    sid = None
    tid = None
def _open_fresh_tab():
    global tid, sid, tab_owned_by_bridge
    tid = cdp("Target.createTarget", url="about:blank", background=True, _response_timeout=15.0)["targetId"]
    try: mark_warm_tab_in_use(tid)
    except Exception: pass
    sid = cdp("Target.attachToTarget", targetId=tid, flatten=True, _response_timeout=15.0)["sessionId"]
    tab_owned_by_bridge = True
    _harden_session()
def _is_clean_chat_ready(want_acct_idx):
    try:
        if _driver().t.check_auth(): return False
        st = _s_js(_JS_SNIPPETS["ready_diag"])
        if not isinstance(st, dict) or st.get("signinVis") or not st.get("hasBox") or not st.get("hasModeBtn"): return False
        if bool(_s_js("(" + STOP_DOM_JS_FN + ")().isStopActive()")): return False
        cur_u = str(st.get("url") or "")
        if want_acct_idx is not None and _extract_account_index(cur_u) != want_acct_idx: return False
        return True
    except Exception: return False
def _reset_to_new_chat(max_wait_s=4.0):
    try:
        _s_js("(() => { try { const h = document.getElementById('__agy_detached_upload_host'); if (h) h.remove(); delete window.__agyCapturedFileInput; if (window.__agyOrigInputClick) { HTMLInputElement.prototype.click = window.__agyOrigInputClick; delete window.__agyOrigInputClick; } if (window.__agyOrigHtmlElClick) { HTMLElement.prototype.click = window.__agyOrigHtmlElClick; delete window.__agyOrigHtmlElClick; } if (window.__agyOrigShowPicker) { HTMLInputElement.prototype.showPicker = window.__agyOrigShowPicker; delete window.__agyOrigShowPicker; } if (window.__agyOrigShowOpenFilePicker) { window.showOpenFilePicker = window.__agyOrigShowOpenFilePicker; delete window.__agyOrigShowOpenFilePicker; } } catch (_e) {} return true; })()")
        def _is_empty_ready():
            st = _s_js(_JS_SNIPPETS["ready_state"])
            cnt = _s_js("document.querySelectorAll('model-response, [data-test-id=\"model-response\"]').length")
            stop_act = bool(_s_js("(" + STOP_DOM_JS_FN + ")().isStopActive()"))
            return isinstance(st, dict) and st.get("boxVis") and st.get("modeVis") and not stop_act and int(cnt or 0) == 0
        cur_path = str(_s_js("location.pathname || ''") or "").rstrip("/")
        if cur_path.endswith("/app") and _is_empty_ready(): return True
        if not _s_js(_JS_SNIPPETS["click_new_chat"]): return False
        dl = time.monotonic() + float(max_wait_s)
        while time.monotonic() < dl:
            if _is_empty_ready(): return True
            wait(0.2)
    except Exception: pass
    return False
tid, started, tab_owned_by_bridge, reused_warm_tab, final_result, captured_chat_url, _preflight_aborted = None, time.monotonic(), False, False, None, "", False
KEEP_OPEN = os.environ.get("AGY_BRIDGE_KEEP_TAB_OPEN", "").strip() == "1"
try:
    target_url, account_prefix = _infer_target_url(GEMINI_URL)
    target_acct_idx = _extract_account_index(target_url)
    def _respawn_tab():
        _close_tab_now(); _open_fresh_tab(); _s_goto(target_url)
    globals()["_harness_respawn_tab"] = None if LEGACY_SINGLE_TAB else _respawn_tab
__TAB_OPEN_BLOCK__
    if _preflight_aborted:
        ok_ready, reason = False, ""
    elif not reused_warm_tab:
        _s_goto(target_url); ok_ready, reason = _wait_ready()
    else:
        ok_ready, reason = True, ""
    if _preflight_aborted:
        pass
    elif not ok_ready:
        if _net_err := _detect_chrome_network_error(err_text=reason):
            _cb_reason = f"chrome_network_error:{_net_err}"
            try: trip_web_circuit_breaker(BRIDGE_ROOT, reason=_cb_reason, ttl_s=DEFAULT_CHROME_NETWORK_BREAKER_TTL_S, detail=str(reason)[:240])
            except Exception as _cb_e: _ = _cb_e
            _err_out = str(reason) if "chrome_network_error" in str(reason) else f"{_cb_reason}: {reason}"
            _emit({"ok": False, "auth_error": False, "circuit_open": True, "circuit_reason": _cb_reason, "circuit_ttl_s": DEFAULT_CHROME_NETWORK_BREAKER_TTL_S, "ttl_s": DEFAULT_CHROME_NETWORK_BREAKER_TTL_S, "upload_error": False, "error": _err_out})
        else:
            _emit({"ok": False, "auth_error": any(k in reason for k in ("redirect:", "auth_gate:", "signin_required")), "upload_error": False, "error": reason})
    else:
        if AGY_DOM_JS_SRC:
            try: _driver().t._install_agy_dom_chunked(AGY_DOM_JS_SRC)
            except Exception: pass
        idx, final_result, last_err, hop_attempts, cascade_deadline = 0, None, "", 0, started + float(CASCADE_BUDGET_S)
        while idx < len(CANDIDATES):
            if idx > 0:
                rem_budget = cascade_deadline - time.monotonic()
                if rem_budget < 90.0:
                    last_err = f"{last_err} [cascade_budget_exhausted: remaining={rem_budget:.1f}s < 90.0s, elapsed={time.monotonic() - started:.1f}s/{CASCADE_BUDGET_S}s, hops={hop_attempts}]"
                    final_result = None; break
                _s_goto(target_url); ok_r2, r2 = _wait_ready()
                if not ok_r2:
                    if _net_err2 := _detect_chrome_network_error(err_text=r2):
                        _cb_r2 = f"chrome_network_error:{_net_err2}"
                        try: trip_web_circuit_breaker(BRIDGE_ROOT, reason=_cb_r2, ttl_s=DEFAULT_CHROME_NETWORK_BREAKER_TTL_S, detail=str(r2)[:240])
                        except Exception as _cb_e2: _ = _cb_e2
                        _err_out2 = str(r2) if "chrome_network_error" in str(r2) else f"{_cb_r2}: {r2}"
                        _emit({"ok": False, "auth_error": False, "circuit_open": True, "circuit_reason": _cb_r2, "circuit_ttl_s": DEFAULT_CHROME_NETWORK_BREAKER_TTL_S, "ttl_s": DEFAULT_CHROME_NETWORK_BREAKER_TTL_S, "upload_error": False, "error": _err_out2})
                    else:
                        _emit({"ok": False, "auth_error": any(k in r2 for k in ("redirect:", "auth_gate:", "signin_required")), "upload_error": False, "error": r2})
                    final_result = None; break
                if AGY_DOM_JS_SRC:
                    try: _driver().t._install_agy_dom_chunked(AGY_DOM_JS_SRC)
                    except Exception: pass
            hop_attempts += 1
            hop_timeout_s = int(TIMEOUT_S) if idx == 0 else max(90, min(int(TIMEOUT_S), int(cascade_deadline - time.monotonic())))
            model_diag = {}; picked_offset, selected_model = _select_model(CANDIDATES[idx:], THINKING, diag_out=model_diag)
            actual_idx, fallback_used = idx + picked_offset, (idx + picked_offset) > 0 or (selected_model.lower() != CANDIDATES[0].lower())
            if TOOL_MODE: _enable_tool_mode(TOOL_MODE)
            if ATTACHMENTS: _upload_attachments(ATTACHMENTS)
            initial_count = _insert_and_send(TASK_TEXT)
            send_started_at = time.monotonic()
            submit_retry_used = False
            _wd_cfg = resolve_stream_watchdog_budgets(selected_model, THINKING, hop_timeout_s)
            _force_legacy_grace = os.environ.get("AGY_BRIDGE_FORCE_STREAM_GRACE", "").strip().lower() in ("1", "true", "yes", "on") and not any(os.environ.get(k, "").strip() for k in ("AGY_BRIDGE_TTFT_S", "AGY_BRIDGE_STREAM_IDLE_S", "AGY_BRIDGE_MAX_WALL_S"))
            _eff_hop_wall = float(hop_timeout_s) if _force_legacy_grace else float(_wd_cfg["max_wall_s"])
            _allow_wall_grace = _force_legacy_grace or (not _wd_cfg.get("max_wall_strict"))
            base_deadline, _env_grace = send_started_at + _eff_hop_wall, os.environ.get("AGY_BRIDGE_STREAM_GRACE_SECONDS", "").strip()
            try: grace_cap_s = max(0, min(720, int(float(_env_grace)))) if _env_grace else min(360, max(120, int(hop_timeout_s)))
            except Exception: grace_cap_s = min(360, max(120, int(hop_timeout_s)))
            if not _allow_wall_grace: grace_cap_s = 0
            elif not (int(TIMEOUT_S) >= 30 or _force_legacy_grace): grace_cap_s = 0
            hard_deadline, img_wait_dl = min(cascade_deadline, base_deadline + grace_cap_s), time.monotonic() + min(float(hop_timeout_s), 90.0)
            _hard_wall_span = max(_eff_hop_wall, min(max(_eff_hop_wall, cascade_deadline - send_started_at), _eff_hop_wall + grace_cap_s))
            _blank_retry_s = 75.0 if _force_legacy_grace else min(75.0, max(12.0, round(float(_wd_cfg["ttft_s"]) * 0.6, 2)))
            _blank_fast_fail_s = 95.0 if _force_legacy_grace else min(95.0, max(_blank_retry_s + 5.0, float(_wd_cfg["ttft_s"]) - 1.0))
            tracker = StreamSettleTracker(
                baseline_count=initial_count,
                min_stable_hits=3,
                min_stable_span_s=2.0,
                ttft_s=None if _force_legacy_grace else _wd_cfg["ttft_s"],
                stream_idle_s=None if _force_legacy_grace else _wd_cfg["stream_idle_s"],
                thinking_idle_s=None if _force_legacy_grace else _wd_cfg["thinking_idle_s"],
                max_wall_s=None if _force_legacy_grace else _wd_cfg["max_wall_s"],
                started_at=send_started_at,
            )
            v_off, settled, upstream_error, captured_chat_url, consecutive_eval_timeouts, active_turn_idx, last_snap, dead_spinner_since, wd_hit = 0.0, False, False, "", 0, None, None, None, None
            health_mon, _health_aborted = ThinkingHealthMonitor(), False
            while True:
                now = time.monotonic(); eff_now = now + v_off
                if _force_legacy_grace and now >= base_deadline and (grace_cap_s <= 0 or now >= hard_deadline or not GeminiRelayDriver.should_extend_grace(tracker, eff_now, STREAM_IDLE_S)): break
                probe_expr = ("(() => {const settleMod = (" + STREAM_SETTLE_JS_FN + ")(), domMod = (" + STOP_DOM_JS_FN + ")(), findTurnFn = (" + FIND_ACTIVE_TURN_JS_FN + "), nodes = document.querySelectorAll('model-response, [data-test-id=\"model-response\"]'), stopActive = Boolean(domMod.isStopActive());const activeTurn = findTurnFn({selectors: ['model-response', '[data-test-id=\"model-response\"]']}), hasTaggedTurn = Boolean(activeTurn && activeTurn.found && activeTurn.mode !== 'no_baseline'), latest = hasTaggedTurn ? nodes[activeTurn.index] : (nodes.length > " + str(initial_count) + " ? nodes[nodes.length - 1] : null), activeIdx = latest ? (hasTaggedTurn ? activeTurn.index : (nodes.length - 1)) : -1, effCount = latest ? Math.max(nodes.length, " + str(initial_count) + " + 1) : nodes.length;const _spinScope = latest || document.querySelector('chat-window, [data-test-id=\"chat-container\"], .conversation-container, infinite-scroller, main') || document, hasSpinner = Array.from(_spinScope.querySelectorAll('mat-progress-spinner, [role=\"progressbar\"], .loading-indicator')).some(sp => { if (sp.closest && sp.closest('uploader-file-preview, nav, header, bard-sidenav, mat-sidenav, [role=\"navigation\"], [role=\"banner\"], .sidenav-with-history-container')) return false; const r = sp.getBoundingClientRect(), s = getComputedStyle(sp); return r.width > 0 && r.height > 0 && s.display !== 'none' && s.visibility !== 'hidden'; });const _errP = " + json.dumps(SOFT_ERROR_PHRASES) + ", _alertP = " + json.dumps(ALERT_ERROR_PHRASES) + ", _healthP = " + json.dumps(list(_DOM_HEALTH_BANNER_PHRASES)) + ";let err = false, banner = '', sig = '', len = 0, thoughtsLen = 0, imgCnt = 0, svgCnt = 0, unclosedFence = false;if (latest) { const cleanText = settleMod.extractCleanResponseText(latest); len = cleanText.length; thoughtsLen = Array.from(latest.querySelectorAll('model-thoughts, .thoughts-container, [data-test-id*=\"thought\"]')).reduce((acc, el) => acc + ((el.innerText || el.textContent || '').trim().length), 0); unclosedFence = settleMod.hasUnclosedCodeFence(cleanText); imgCnt = Array.from(latest.querySelectorAll('img')).filter(im => { const r = im.getBoundingClientRect(); return (im.naturalWidth || r.width || 0) >= 150 && (im.naturalHeight || r.height || 0) >= 100; }).length; svgCnt = Array.from(latest.querySelectorAll('svg[viewBox]')).filter(sv => !sv.closest('button, mat-icon, model-thoughts, .thoughts-container')).length; sig = len + ':' + imgCnt + ':' + svgCnt + ':' + cleanText.slice(-80); const _tc = (latest.textContent || ''), rawT = _tc.length < 600 ? _tc.trim() : '', _isSoft = (s) => s.length > 0 && s.length < 280 && _errP.some(p => s.includes(p)); if (_isSoft(cleanText.trim().toLowerCase()) || _isSoft(rawT.toLowerCase())) err = true; }for (const a of document.querySelectorAll('[role=\"alert\"], .error-message, snack-bar-container, simple-snack-bar, .mat-mdc-snack-bar-label, [data-test-id*=\"error\" i], [aria-live=\"assertive\"]')) { const r = a.getBoundingClientRect ? a.getBoundingClientRect() : {width: 1, height: 1}, rawAt = (a.innerText || a.textContent || '').trim(), at = rawAt.toLowerCase(); if (r.width > 0 && at.length > 0 && at.length < 320) { if (!banner && _healthP.some(p => at.includes(p))) banner = rawAt.slice(0, 200); if (at.length < 280 && _alertP.some(p => at.includes(p))) err = true; } }const authGate = Boolean(document.querySelector('input[type=\"password\"], iframe[src*=\"recaptcha\"], iframe[src*=\"turnstile\"], .g-recaptcha, #captcha-form'));return {count: effCount, activeIdx, stopActive, hasSpinner, err, len, thoughtsLen, imgCnt, svgCnt, sig, unclosedFence, authGate, banner, bodyText: (String(location.href || '').toLowerCase().startsWith('chrome-error://') ? String((document.body && (document.body.innerText || document.body.textContent)) || '').slice(0, 600) : ''), href: (location.href || '')};})()")
                try: probe = _s_js(probe_expr) or {}; consecutive_eval_timeouts = 0
                except Exception as _pe:
                    if "timed out" in str(_pe).lower() and "daemon" in str(_pe).lower() and consecutive_eval_timeouts < 2 and time.monotonic() < hard_deadline: consecutive_eval_timeouts += 1; time.sleep(1.0); continue
                    raise
                if not captured_chat_url and _CHAT_URL_PATH_RE.search(_cur_href := str(probe.get("href") or "").strip()): captured_chat_url = _cur_href; _persist_chat_url(captured_chat_url)
                probed_health = False
                if health_mon.should_probe(eff_now):
                    probed_health = True
                    health_mon.record_probe(eff_now)
                    _dom_h = probe if ("banner" in probe or "authGate" in probe or "bodyText" in probe) else None
                    if _dom_h is None:
                        try:
                            _raw_h = _s_js(_JS_SNIPPETS["thinking_health"])
                            if isinstance(_raw_h, dict):
                                _dom_h = _raw_h
                        except Exception:
                            _dom_h = None
                else:
                    _dom_h = probe if (probe.get("banner") or probe.get("authGate") or probe.get("bodyText")) else None
                if (_h_issue := classify_thinking_dom_health(href=str(probe.get("href") or ""), dom_health=_dom_h)) is not None:
                    if _h_issue.get("trip_breaker"):
                        try:
                            trip_web_circuit_breaker(BRIDGE_ROOT, reason=str(_h_issue.get("reason") or "google_sorry_captcha"), ttl_s=float(_h_issue.get("ttl_s") or WEB_CIRCUIT_BREAKER_TTL_S), detail=str(_h_issue.get("detail") or "")[:240])
                        except Exception as _cb_exc:
                            _ = _cb_exc
                    _emit({"ok": False, "auth_error": bool(_h_issue.get("auth_error")), "circuit_open": bool(_h_issue.get("trip_breaker")), "circuit_reason": str(_h_issue.get("reason") or ""), "circuit_ttl_s": float(_h_issue.get("ttl_s") or WEB_CIRCUIT_BREAKER_TTL_S), "ttl_s": float(_h_issue.get("ttl_s") or WEB_CIRCUIT_BREAKER_TTL_S), "upload_error": False, "chat_url": str(probe.get("href") or captured_chat_url or ""), "error": f"Web Gemini {_h_issue['reason']} during thinking/streaming ({TASK_ID}): {_h_issue['detail']}"})
                    final_result = None
                    _health_aborted = True
                    break
                if probe.get("err"): upstream_error, last_err = True, "Upstream Gemini error on model " + str(selected_model); break
                cur_len, cur_img_cnt, cur_svg_cnt, cur_sig = int(probe.get("len") or 0), int(probe.get("imgCnt") or 0), int(probe.get("svgCnt") or 0), str(probe.get("sig") or "")
                if isinstance(probe.get("activeIdx"), int) and probe["activeIdx"] >= 0: active_turn_idx = probe["activeIdx"]
                cur_norm = probe.get("normText")
                if isinstance(cur_norm, str):
                    tracker_text = cur_norm or ("[svg]" if cur_svg_cnt > 0 else "")
                    len_ovr = None
                    sig_ovr = cur_sig or None
                else:
                    tracker_text = "[svg]" if (cur_len == 0 and cur_svg_cnt > 0) else ""
                    len_ovr = cur_len
                    sig_ovr = cur_sig if (cur_len > 0 or cur_img_cnt > 0 or cur_svg_cnt > 0) else None
                last_snap = tracker.update(text=tracker_text, response_count=int(probe.get("count") or 0), stop_visible=bool(probe.get("stopActive")), has_spinner=bool(probe.get("hasSpinner")), img_count=cur_img_cnt, now=eff_now, require_img=(TOOL_MODE == "create_image" and time.monotonic() < img_wait_dl), sig_override=sig_ovr, unclosed_fence=bool(probe["unclosedFence"]) if "unclosedFence" in probe else (None if isinstance(cur_norm, str) else False), text_len_override=len_ovr, href_or_path=str(probe.get("href") or ""), thoughts_len=int(probe.get("thoughtsLen") or 0))
                if last_snap.settled: settled = True; break
                _blank_act = should_retry_unsubmitted_blank(elapsed_since_send_s=eff_now - send_started_at, href_or_path=str(probe.get("href") or ""), response_count=int(probe.get("count") or 0), initial_count=initial_count, stop_active=bool(probe.get("stopActive")), has_spinner=bool(probe.get("hasSpinner")), response_len=cur_len, submit_retry_used=submit_retry_used, retry_at_s=_blank_retry_s, fast_fail_at_s=_blank_fast_fail_s)
                if _blank_act == "retry_send":
                    _ed_has = False
                    try:
                        _ed_res = _s_js(f"(() => {{ const r = ({READ_EDITOR_JS_FN})({{selectors: {json.dumps(list(EDITOR_SELECTORS))}}}); const t = (r && typeof r.text === 'string') ? r.text : (typeof r === 'string' ? r : ''); return {{found: Boolean(r && r.found !== false), hasText: Boolean(t.trim())}}; }})()")
                        if isinstance(_ed_res, dict):
                            _ed_has = bool(_ed_res.get("hasText")) if "hasText" in _ed_res else bool(str(_ed_res.get("text") or "").strip())
                        elif isinstance(_ed_res, str):
                            _ed_has = bool(_ed_res.strip())
                    except Exception:
                        _ed_has = False
                    _blank_act = should_retry_unsubmitted_blank(elapsed_since_send_s=eff_now - send_started_at, href_or_path=str(probe.get("href") or ""), response_count=int(probe.get("count") or 0), initial_count=initial_count, stop_active=bool(probe.get("stopActive")), has_spinner=bool(probe.get("hasSpinner")), response_len=cur_len, submit_retry_used=submit_retry_used, editor_has_text=_ed_has, retry_at_s=_blank_retry_s, fast_fail_at_s=_blank_fast_fail_s)
                    if _blank_act == "retry_send":
                        try:
                            _clicked = bool(_s_js("(" + COMPOSER_DOM_JS_FN + ")().clickSendButton()"))
                            if not _clicked and _s_js("(" + COMPOSER_DOM_JS_FN + ")().canDispatchEnter()"):
                                _driver().t.dispatch_key('rich-textarea div[role="textbox"], div[contenteditable="true"][role="textbox"], [data-test-id="prompt-input"][contenteditable="true"]', "Enter", "keydown")
                        except Exception:
                            pass
                        submit_retry_used = True
                        base_deadline = min(hard_deadline, max(base_deadline, send_started_at + 96.0))
                if _blank_act == "fast_fail":
                    upstream_error = True
                    last_err = f"submit_not_accepted on model {selected_model} (stuck on bare /app after {eff_now - send_started_at:.1f}s)"
                    break
                if not _force_legacy_grace:
                    _th_active, _dead_hit = health_mon.update(eff_now=eff_now, tracker=tracker, stop_active=bool(probe.get("stopActive")), has_spinner=bool(probe.get("hasSpinner")), thoughts_len=int(probe.get("thoughtsLen") or 0), extra_output_count=cur_svg_cnt, probed_this_tick=probed_health)
                    if _dead_hit is not None:
                        wd_hit = _dead_hit
                        break
                    if not _wd_cfg.get("max_wall_strict") and grace_cap_s > 0 and (eff_now - send_started_at) >= _eff_hop_wall:
                        _eff_grace_idle = _wd_cfg["thinking_idle_s"] if _th_active else _wd_cfg["stream_idle_s"]
                        tracker.max_wall_s = _hard_wall_span if GeminiRelayDriver.should_extend_grace(tracker, eff_now, _eff_grace_idle) else _eff_hop_wall
                    if (wd_hit := tracker.check_watchdog(eff_now, has_spinner=bool(probe.get("hasSpinner")), thinking_active=_th_active)) is not None: break
                if "thoughtsLen" in probe:
                    _th_len = int(probe.get("thoughtsLen") or 0)
                    if cur_len == 0 and cur_img_cnt == 0 and cur_svg_cnt == 0 and bool(probe.get("stopActive")) and _th_len == 0:
                        if dead_spinner_since is None: dead_spinner_since = eff_now
                        elif (eff_now - dead_spinner_since) >= 120.0:
                            upstream_error = True
                            last_err = f"Upstream Gemini dead_empty_spinner on model {selected_model} (len=0, thoughtsLen=0, stopActive=True for {eff_now - dead_spinner_since:.1f}s)"
                            break
                    else:
                        dead_spinner_since = None
                t0 = time.monotonic(); wait(0.8)
                if (time.monotonic() - t0) < 0.05: v_off += 0.8
            if _health_aborted:
                final_result = None
                break
            mid_timeout, mid_stop = (not upstream_error and not settled), False
            if mid_timeout:
                try: mid_stop = bool(_s_js("(" + STOP_DOM_JS_FN + ")().isStopActive()", _response_timeout=10.0))
                except Exception: mid_stop = bool(getattr(tracker, "last_stop_visible", False))
            def _extract_current_md():
                eff_min = active_turn_idx if (isinstance(active_turn_idx, int) and active_turn_idx >= 0) else initial_count
                res = _driver().t.extract_markdown_chunked(EXTRACT_JS_FN, RESPONSE_SELECTORS, eff_min, timeout_s=EXTRACT_EVAL_TIMEOUT_S, eval_fn=lambda expr: _s_js(expr, _response_timeout=EXTRACT_EVAL_TIMEOUT_S))
                return str(res.get("text") or "").strip()
            def _current_chat_url():
                try: _u = str(_s_js("location.href") or "").strip()
                except Exception: _u = ""
                if _CHAT_URL_PATH_RE.search(_u):
                    if not captured_chat_url: _persist_chat_url(_u)
                    return _u
                return captured_chat_url or _u
            if upstream_error: idx = actual_idx + 1; continue
            if wd_hit is not None:
                _wd_phase = str(wd_hit.get("phase") or "")
                try: partial_md = "" if _wd_phase in ("ttft", "thinking_dead_tab") else _extract_current_md()
                except Exception: partial_md = ""
                _wd_pfx = (f"Timed out mid-stream while Gemini was still generating ({TASK_ID}) [phase={_wd_phase}]. " if mid_stop else (f"Timed out before Gemini response settled ({TASK_ID}) [phase={_wd_phase}]. " if partial_md else f"Timed out in streaming watchdog (phase={_wd_phase}, {wd_hit['elapsed_s']:.1f}s/{wd_hit['limit_s']:.1f}s) ({TASK_ID}). "))
                _emit_timeout(_wd_pfx, _current_chat_url(), partial_md, phase=_wd_phase); final_result = None; break
            if mid_timeout:
                try: partial_md = _extract_current_md()
                except Exception: partial_md = ""
                _emit_timeout(f"Timed out mid-stream while Gemini was still generating ({TASK_ID}). " if mid_stop else (f"Timed out before Gemini response settled ({TASK_ID}). " if partial_md else f"Timed out waiting for Gemini response via browser-harness ({TASK_ID}). "), _current_chat_url(), partial_md); final_result = None; break
            result_md, saved_assets, chat_url = _extract_current_md(), _save_generated_assets(initial_count, ASSETS_OUT_DIR) if ASSETS_OUT_DIR else [], _current_chat_url()
            if not result_md and not saved_assets: _emit_timeout(f"Timed out waiting for Gemini response via browser-harness ({TASK_ID}). ", chat_url); final_result = None; break
            if not saved_assets and is_upstream_soft_error_text(result_md, prompt_text=TASK_TEXT):
                last_err = "Upstream Gemini error on model " + str(selected_model)
                idx = actual_idx + 1
                continue
            final_result = {"ok": True, "result_md": result_md or f"# Result: {TASK_ID}\n\nGenerated {len(saved_assets)} visual asset(s).\n", "selected_model": selected_model, "fallback_used": fallback_used, "warm_pool": reused_warm_tab, "spa_reset_used": reused_warm_tab, "latency_s": round(max(0.0, time.monotonic() - started), 3), "gemini_account_prefix": account_prefix, "chat_url": chat_url, "saved_assets": saved_assets, "possible_truncation": bool(getattr(last_snap, "possible_truncation", False)), "stall_recovered": int(getattr(last_snap, "stall_recovered", 0)), **{k: model_diag[k] for k in ("picker_items_seen", "model_select_attempts") if model_diag.get(k) not in (None, [])}}
            break
        if final_result is not None: _emit(final_result)
        elif last_err and (idx >= len(CANDIDATES) or "cascade_budget_exhausted" in last_err): _emit({"ok": False, "auth_error": False, "upload_error": False, "error": last_err})
except Exception as exc:
    msg = str(exc)
    if _net_err := _detect_chrome_network_error(err_text=msg):
        _cb_reason = f"chrome_network_error:{_net_err}"
        try: trip_web_circuit_breaker(BRIDGE_ROOT, reason=_cb_reason, ttl_s=DEFAULT_CHROME_NETWORK_BREAKER_TTL_S, detail=msg[:240])
        except Exception as _cb_exc: _ = _cb_exc
        _emit({"ok": False, "auth_error": False, "circuit_open": True, "circuit_reason": _cb_reason, "circuit_ttl_s": DEFAULT_CHROME_NETWORK_BREAKER_TTL_S, "ttl_s": DEFAULT_CHROME_NETWORK_BREAKER_TTL_S, "upload_error": False, "chat_url": captured_chat_url, "error": f"{_cb_reason}: {msg}"})
    else:
        _emit({"ok": False, "auth_error": msg.startswith("AUTH_ERROR:"), "upload_error": msg.startswith("UPLOAD_ERROR:"), "chat_url": captured_chat_url, "error": msg.split(":", 1)[1] if msg.startswith(("AUTH_ERROR:", "UPLOAD_ERROR:")) else msg})
finally:
__TAB_CLOSE_BLOCK__
"""
    tab_open_multi = (
        '    _live0 = _live_target_ids()\n'
        '    if _live0 is not None:\n'
        '        try:\n'
        '            for _orphan_tid in collect_dead_bridge_orphan_tabs(live_target_ids=_live0):\n'
        '                try: cdp("Target.closeTarget", targetId=_orphan_tid, _response_timeout=10.0)\n'
        '                except Exception: pass\n'
        '        except Exception: pass\n'
        '        _live0 = _live_target_ids() or _live0\n'
        '    if resolve_warm_tabs_max() > 0 and os.environ.get("AGY_BRIDGE_COLD", "").strip() != "1":\n'
        '        while _live0 is not None and (_warm_rec := acquire_warm_tab(account_idx=target_acct_idx, live_target_ids=_live0)) is not None:\n'
        '            try:\n'
        '                tid = _warm_rec["targetId"]\n'
        '                try: mark_warm_tab_in_use(tid)\n'
        '                except Exception: pass\n'
        '                sid = cdp("Target.attachToTarget", targetId=tid, flatten=True, _response_timeout=15.0)["sessionId"]\n'
        '                tab_owned_by_bridge = True\n'
        '                _harden_session()\n'
        '                _pf = preflight_cdp_tab(_driver().t, budget_s=1.0, bridge_root=BRIDGE_ROOT)\n'
        '                if _pf.get("action") == "trip_breaker":\n'
        '                    _close_tab_now()\n'
        '                    _emit({"ok": False, "auth_error": True, "circuit_open": True, "error": _pf.get("reason") or "google_sorry_captcha"})\n'
        '                    _preflight_aborted = True\n'
        '                    break\n'
        '                if _pf.get("ok") and _is_clean_chat_ready(target_acct_idx) and _reset_to_new_chat(4.0):\n'
        '                    reused_warm_tab = True\n'
        '                    break\n'
        '            except WebRelayCircuitOpenError as _cb_err:\n'
        '                _close_tab_now()\n'
        '                _emit({"ok": False, "auth_error": False, "circuit_open": True, "circuit_reason": _cb_err.reason, "circuit_ttl_s": _cb_err.remaining_s, "ttl_s": _cb_err.remaining_s, "error": str(_cb_err)})\n'
        '                _preflight_aborted = True\n'
        '                break\n'
        '            except Exception: pass\n'
        '            _close_tab_now()\n'
        '    if not reused_warm_tab and not _preflight_aborted: _open_fresh_tab()'
    )
    tab_close_multi = (
        '    _pooled_back = False\n'
        '    if final_result is not None and final_result.get("ok") is True and tab_owned_by_bridge and not KEEP_OPEN and os.environ.get("AGY_BRIDGE_COLD", "").strip() != "1" and resolve_warm_tabs_max() > 0 and tid is not None and sid is not None:\n'
        '        _live1 = _live_target_ids()\n'
        '        if _live1 is not None and tid in _live1 and _reset_to_new_chat(4.0):\n'
        '            if register_warm_tab(tid, url=target_url, account_idx=target_acct_idx, live_target_ids=_live1, owned_by_bridge=True):\n'
        '                try: unmark_warm_tab_in_use(tid)\n'
        '                except Exception: pass\n'
        '                try: cdp("Target.detachFromTarget", sessionId=sid, _response_timeout=10.0)\n'
        '                except Exception: pass\n'
        '                _pooled_back = True\n'
        '    if not _pooled_back: _close_tab_now()'
    )
    tab_open = '    tid = cdp("Target.createTarget", url="about:blank", background=True)["targetId"]; switch_tab(tid); activate_tab(tid)' if legacy_single_tab else tab_open_multi
    tab_close = '    if tid is not None:\n        try: close_tab(tid)\n        except Exception: pass' if legacy_single_tab else tab_close_multi
    return header + body.replace("__TAB_OPEN_BLOCK__", tab_open).replace("__TAB_CLOSE_BLOCK__", tab_close).replace("__RETRY_TIMEOUT_S__", str(suggested_retry_timeout(timeout)))

def _extract_json_marker(text, marker, expect_type):
    for line in reversed((text or "").splitlines()):
        if (idx := (st := line.strip()).find(marker)) >= 0:
            with contextlib.suppress(json.JSONDecodeError):
                if isinstance(parsed := json.loads(st[idx + len(marker) :].strip()), expect_type):
                    return parsed
    return None

def _parse_harness_result_stdout(stdout):
    for line in reversed((stdout or "").splitlines()):
        st = line.strip()
        if (idx := st.find("AGY_RELAY_RESULT_FILE:")) >= 0:
            rf = st[idx + len("AGY_RELAY_RESULT_FILE:") :].strip()
            with contextlib.suppress(json.JSONDecodeError, OSError):
                if rf and os.path.isfile(rf) and isinstance(full := json.loads(Path(rf).read_text(encoding="utf-8", errors="replace")), dict):
                    return full
        if (idx := st.find("AGY_RELAY_RESULT_JSON:")) >= 0:
            with contextlib.suppress(json.JSONDecodeError):
                if isinstance(parsed := json.loads(st[idx + len("AGY_RELAY_RESULT_JSON:") :].strip()), dict):
                    with contextlib.suppress(json.JSONDecodeError, OSError):
                        if isinstance(rf := parsed.get("result_file"), str) and os.path.isfile(rf) and isinstance(full := json.loads(Path(rf).read_text(encoding="utf-8", errors="replace")), dict):
                            return full
                    return parsed
    return None

def _read_user_guard_config():
    return _bridge_util.load_guard_config_file()

_ORIG_READ_USER_GUARD_CONFIG = _read_user_guard_config

def _resolve_clamped_opt(explicit, env_var, cfg_key, default_val, conv, lo, hi):
    for raw in (explicit, os.environ.get(env_var), _read_user_guard_config().get(cfg_key)):
        if (val := _clamp(raw, conv, -1e18, 1e18)) is not None:
            return conv(max(lo, min(hi, float(val))))
    return default_val

def resolve_max_parallel_tabs(explicit: Optional[int] = None) -> int:
    cfg = _read_user_guard_config() if _read_user_guard_config is not _ORIG_READ_USER_GUARD_CONFIG else _bridge_util.load_guard_config_normalized()
    return _bridge_util.resolve_max_parallel_tabs(explicit, cfg=cfg)

def resolve_max_heavy_tabs(explicit: Optional[int] = None, max_parallel_tabs: Optional[int] = None) -> int:
    mk = resolve_max_parallel_tabs(max_parallel_tabs)
    return _resolve_clamped_opt(explicit, "AGY_BRIDGE_MAX_HEAVY_TABS", "max_heavy_tabs", min(DEFAULT_MAX_HEAVY_TABS, mk), int, MIN_PARALLEL_TABS, mk)

def resolve_launch_pace_seconds(explicit: Optional[float] = None) -> float:
    return _resolve_clamped_opt(explicit, "AGY_BRIDGE_LAUNCH_PACE_SECONDS", "launch_pace_seconds", DEFAULT_LAUNCH_PACE_SECONDS, float, MIN_LAUNCH_PACE_SECONDS, MAX_LAUNCH_PACE_SECONDS)

def resolve_stream_grace_seconds(timeout: int) -> int:
    return int(v) if (v := _clamp(os.environ.get("AGY_BRIDGE_STREAM_GRACE_SECONDS"), float, 0, MAX_STREAM_GRACE_SECONDS)) is not None else min(360, max(120, int(timeout)))

def is_heavy_model_request(model: Optional[str], thinking: Optional[str] = None) -> bool:
    ml, tl = str(model or "").strip().lower(), str(thinking or "").strip().lower()
    return ("neon" in ml) or tl in ("xhigh", "extra high", "extra-high") or ("carbon" in ml and tl == "high")

def _resolve_browser_harness_lock_path(bridge_root=None):
    base = (str(bridge_root).strip() if bridge_root is not None else "") or os.environ.get("AGY_GEMINI_BRIDGE_ROOT", "").strip() or os.environ.get("AGY_BRIDGE_ROOT", "").strip()
    return (Path(base).expanduser().resolve() / "00_STATE" / "browser_harness.lock") if base else (Path(os.path.expanduser("~")) / ".local/state/agy-gemini-bridge/browser_harness.lock")

def _slots_dir(bridge_root=None, *, create=True):
    sd, fb = _resolve_browser_harness_lock_path(bridge_root).parent / "browser_slots", Path(tempfile.gettempdir()) / f"agy_browser_slots_{os.getuid() if hasattr(os, 'getuid') else 'user'}"
    if not create:
        return sd if sd.is_dir() else (fb if (fb.is_dir() and sd.parent.exists() and not os.access(sd.parent, os.W_OK)) else None)
    try:
        sd.mkdir(parents=True, exist_ok=True)
        return sd
    except OSError:
        fb.mkdir(parents=True, exist_ok=True)
        return fb

def _ensure_browser_slots_dir(bridge_root=None):
    return _slots_dir(bridge_root, create=True)

def _slot_lock_name(idx, account_index=None, kind="slot"):
    return f"acct_{int(account_index)}_{kind}_{int(idx)}.lock" if account_index is not None else f"{kind}_{int(idx)}.lock"

def _resolve_browser_slot_paths(bridge_root=None, max_slots=None, account_index=None):
    sd = _resolve_browser_harness_lock_path(bridge_root).parent / "browser_slots"
    return [sd / _slot_lock_name(i, account_index) for i in range(resolve_max_parallel_tabs(max_slots))]

def _open_flock(lock_path, *, nonblock=False):
    if fcntl is None:
        return -1
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        _bridge_util.flock_exclusive(fd, nonblocking=nonblock)
        return fd
    except OSError as exc:
        with contextlib.suppress(OSError):
            os.close(fd)
        if nonblock and (isinstance(exc, BlockingIOError) or exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK)):
            return None
        raise
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(fd)
        raise

def _release_fd_lock(fd):
    if fd is not None and fd >= 0:
        if fcntl is not None:
            _bridge_util.flock_unlock(fd)
        with contextlib.suppress(OSError):
            os.close(fd)

@contextlib.contextmanager
def _exclusive_file_lock(lock_path):
    fd = _open_flock(lock_path)
    try:
        yield fd
    finally:
        _release_fd_lock(fd)

def _read_json_safe(path):
    with contextlib.suppress(Exception):
        if path.is_file() and isinstance(d := json.loads(path.read_text(encoding="utf-8", errors="replace")), dict):
            return d
    return {}

def is_rate_limit_or_challenge_error(error_msg: str) -> bool:
    return bool(_RATE_LIMIT_RE.search(str(error_msg or "")))

def get_effective_parallel_tabs(bridge_root: Optional[Union[str, Path]], configured_max: int) -> Tuple[int, float]:
    cfg = max(MIN_PARALLEL_TABS, int(configured_max))
    with contextlib.suppress(Exception):
        if (sd := _slots_dir(bridge_root, create=False)) is not None and (sp := sd / "circuit_breaker.json").is_file():
            with _exclusive_file_lock(sd / "circuit_breaker.lock"):
                if (st := _read_json_safe(sp)):
                    cd = float(st.get("cooldown_until_ts") or 0.0)
                    return (cfg if (rv := st.get("effective_max_tabs")) is None else max(MIN_PARALLEL_TABS, min(cfg, int(rv)))), max(0.0, (cd if math.isfinite(cd) else 0.0) - time.time())
    return cfg, 0.0

_LOCAL_CDP_ERROR_TOKENS = (
    "waiting for the daemon",
    "runtime.evaluate timed out",
    "input.inserttext timed out",
    "execution context was destroyed",
    "cannot find context",
    "target closed",
    "session closed",
    "timeout_waiting_for_gemini_ready",
)

def is_local_cdp_error(error_msg: str) -> bool:
    low = str(error_msg or "").lower()
    return any(tok in low for tok in _LOCAL_CDP_ERROR_TOKENS)

_CB_EXCLUDED_ERROR_TOKENS = (
    "upload_stall",
    "could not locate compatible",
    "could not mount compatible",
    "submit_not_accepted",
    "timed out waiting for gemini response",
    "timed out mid-stream",
    "timed out before gemini response settled",
)

def _is_cb_excluded_error(error_msg: str) -> bool:
    low = str(error_msg or "").lower()
    return any(tok in low for tok in _CB_EXCLUDED_ERROR_TOKENS) or is_local_cdp_error(low)

def _mutate_cb_state(bridge_root, configured_max, is_failure, error_msg=""):
    cfg, sd = max(MIN_PARALLEL_TABS, int(configured_max)), _slots_dir(bridge_root)
    sp = sd / "circuit_breaker.json"
    with _exclusive_file_lock(sd / "circuit_breaker.lock"):
        state, now = {"effective_max_tabs": None, "cooldown_until_ts": 0.0, "consecutive_errors": 0, "consecutive_successes": 0, "last_trip_ts": 0.0, "last_error": "", **_read_json_safe(sp)}, time.time()
        if is_failure:
            if _is_cb_excluded_error(error_msg) and not is_rate_limit_or_challenge_error(error_msg):
                return dict(state)
            ce = int(_clamp(state.get("consecutive_errors"), int, 0, 10**6) or 0) + 1
            state.update({"consecutive_errors": ce, "consecutive_successes": 0, "last_error": str(error_msg or "")[:500]})
            if is_rate_limit_or_challenge_error(error_msg) or ce >= 2:
                cur = cfg if (rc := _clamp(state.get("effective_max_tabs"), int, MIN_PARALLEL_TABS, MAX_PARALLEL_TABS)) is None else min(cfg, int(rc))
                state.update({"effective_max_tabs": min(cfg, max(CIRCUIT_BREAKER_MIN_TABS, cur // 2)), "cooldown_until_ts": now + CIRCUIT_BREAKER_COOLDOWN_SECONDS, "last_trip_ts": now})
        else:
            co = int(_clamp(state.get("consecutive_successes"), int, 0, 10**6) or 0) + 1
            state.update({"consecutive_errors": 0, "consecutive_successes": co})
            if (raw_eff := state.get("effective_max_tabs")) is not None:
                cur_eff = max(MIN_PARALLEL_TABS, min(cfg, int(_clamp(raw_eff, int, 1, MAX_PARALLEL_TABS) or cfg)))
                lt = float(_clamp(state.get("last_trip_ts"), float, 0.0, 1e12) or 0.0)
                if co >= CIRCUIT_BREAKER_RECOVERY_STREAK or ((now - lt) if lt > 0.0 else 0.0) >= CIRCUIT_BREAKER_DECAY_SECONDS:
                    nx = min(cfg, cur_eff + 1)
                    state["consecutive_successes"] = 0
                    state.update({"effective_max_tabs": None, "cooldown_until_ts": 0.0} if nx >= cfg else {"effective_max_tabs": nx})
        _atomic_write_json(sp, state, indent=2, sort_keys=True, ensure_ascii=True, fsync=False)
        return dict(state)

def record_browser_slot_failure(bridge_root: Optional[Union[str, Path]], configured_max: int, error_msg: str = "") -> Dict[str, Any]:
    return _mutate_cb_state(bridge_root, configured_max, True, error_msg)

def record_browser_slot_success(bridge_root: Optional[Union[str, Path]], configured_max: int) -> Dict[str, Any]:
    return _mutate_cb_state(bridge_root, configured_max, False)

def _acquire_launch_pace(slots_dir, pace_seconds, max_jitter=0.3):
    if pace_seconds <= 0.0:
        return 0.0
    sp = slots_dir / "launch_pacer.json"
    with _exclusive_file_lock(slots_dir / "launch_pacer.lock"):
        now, last_ts = time.time(), float(_clamp(_read_json_safe(sp).get("last_launch_ts"), float, 0.0, 1e12) or 0.0)
        bw, br = (0.0, now) if (last_ts <= 0.0 or last_ts > now + MAX_LAUNCH_PACE_SECONDS * 8) else (max(0.0, last_ts + pace_seconds - now), max(now, last_ts + pace_seconds))
        jitter = random.uniform(0.0, jc) if (jc := max(0.0, min(float(max_jitter), float(pace_seconds) * 0.25))) > 0.0 else 0.0
        _atomic_write_json(sp, {"last_launch_ts": br + jitter}, indent=2, sort_keys=True, ensure_ascii=True, fsync=False)
    if (ws := bw + jitter) > 0.0:
        time.sleep(ws)
    return ws

def get_browser_slot_pool_status(bridge_root: Optional[Union[str, Path]] = None, max_slots: Optional[int] = None, max_heavy_slots: Optional[int] = None, account_index: Optional[int] = None) -> Dict[str, Any]:
    cfg_k = resolve_max_parallel_tabs(max_slots)
    eff_k, cd_rem = get_effective_parallel_tabs(bridge_root, cfg_k)
    eff_hk = min(resolve_max_heavy_tabs(max_heavy_slots, cfg_k), eff_k)
    leg, sd = _is_flock_held(_resolve_browser_harness_lock_path(bridge_root)), _slots_dir(bridge_root, create=False)
    busy = [i for i in range(cfg_k) if _is_flock_held(sd / _slot_lock_name(i, account_index))] if sd else []
    hb = [h for h in range(eff_hk) if _is_flock_held(sd / _slot_lock_name(h, account_index, "heavy"))] if sd else []
    nb, nh = len(busy), len(hb)
    return {"max_slots": cfg_k, "busy_slots": nb, "free_slots": 0 if leg else max(0, eff_k - nb), "busy_slot_ids": busy, "legacy_lock_held": leg, "all_busy": leg or nb >= eff_k, "max_heavy_slots": eff_hk, "heavy_busy_slots": nh, "heavy_free_slots": 0 if leg else max(0, eff_hk - nh), "heavy_busy_slot_ids": hb, "heavy_all_busy": leg or nh >= eff_hk, "effective_max_slots": eff_k, "cooldown_remaining_s": round(cd_rem, 3)}

SLOT_PRIORITY_HIGH = 0
SLOT_PRIORITY_LOW = 1
_SLOT_TICKET_STALE_S = 600.0
_SLOT_TICKET_LOCK = threading.Lock()
_SLOT_TICKET_SEQ = 0
_SLOT_TICKET_RE = re.compile(r"^([01])_([HL])_(\d{20})_(\d+)_(\d+)\.ticket$")
_SLOT_LOW_CALLER_KINDS = frozenset({"swarm_sidecar", "sidecar", "background", "batch", "prefetch"})


def resolve_slot_priority(priority: Optional[int] = None) -> int:
    """Resolve 2-level slot queue priority (0=HIGH interactive, 1=LOW background/sidecar)."""
    if priority is not None:
        return SLOT_PRIORITY_LOW if int(priority) > 0 else SLOT_PRIORITY_HIGH
    raw_env = str(os.environ.get("AGY_BRIDGE_SLOT_PRIORITY") or "").strip().lower()
    if raw_env in ("1", "low", "background", "bg", "sidecar"):
        return SLOT_PRIORITY_LOW
    if raw_env in ("0", "high", "foreground", "fg", "interactive"):
        return SLOT_PRIORITY_HIGH
    caller = str(os.environ.get("AGY_BRIDGE_CALLER_KIND") or "").strip().lower()
    if caller in _SLOT_LOW_CALLER_KINDS:
        return SLOT_PRIORITY_LOW
    return SLOT_PRIORITY_HIGH


def _next_slot_ticket_seq() -> int:
    global _SLOT_TICKET_SEQ
    with _SLOT_TICKET_LOCK:
        _SLOT_TICKET_SEQ += 1
        return _SLOT_TICKET_SEQ


def _slot_queue_dir(sd: Optional[Path], account_index: Optional[int]) -> Optional[Path]:
    if sd is None:
        return None
    return sd / (f"queue_acct{int(account_index)}" if account_index is not None else "queue")


def _create_slot_ticket(qdir: Path, priority: int, lane: str) -> Tuple[Path, Tuple[int, int, int, int]]:
    qdir.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(qdir, 0o700)
    ts_ns, pid, seq = time.time_ns(), os.getpid(), _next_slot_ticket_seq()
    p = qdir / f"{int(priority)}_{lane}_{ts_ns:020d}_{pid}_{seq:08d}.ticket"
    fd = os.open(str(p), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    return p, (int(priority), ts_ns, pid, seq)


def _remove_slot_ticket(ticket_path: Optional[Path]) -> None:
    if ticket_path is not None:
        with contextlib.suppress(OSError):
            ticket_path.unlink()


def _scan_live_slot_tickets(qdir: Path, now_wall: Optional[float] = None) -> List[Tuple[int, int, int, int, str]]:
    if not qdir.is_dir():
        return []
    now_s, my_pid = (time.time() if now_wall is None else float(now_wall)), os.getpid()
    live: List[Tuple[int, int, int, int, str]] = []
    with contextlib.suppress(OSError):
        for ent in os.scandir(qdir):
            m = _SLOT_TICKET_RE.match(ent.name)
            if not m:
                continue
            prio, lane, ts_ns, pid, seq = int(m.group(1)), m.group(2), int(m.group(3)), int(m.group(4)), int(m.group(5))
            age_s = now_s - (ts_ns / 1_000_000_000.0)
            if (pid != my_pid and not _pid_alive(pid)) or age_s > _SLOT_TICKET_STALE_S:
                with contextlib.suppress(OSError):
                    os.unlink(ent.path)
                continue
            live.append((prio, ts_ns, pid, seq, lane))
    return live


def _slot_ticket_eligible(my_key: Tuple[int, int, int, int], my_lane: str, live: Sequence[Tuple[int, int, int, int, str]], *, heavy_free: bool) -> bool:
    """Deadlock-free 2-level priority FCFS gate: strict lane order + HIGH beats LOW across lanes."""
    my_prio = my_key[0]
    for prio, ts_ns, pid, seq, lane in live:
        other_key = (prio, ts_ns, pid, seq)
        if lane == my_lane and other_key < my_key:
            return False
        if my_prio > SLOT_PRIORITY_HIGH and prio == SLOT_PRIORITY_HIGH:
            if lane == "L" or (lane == "H" and heavy_free):
                return False
    return True


@contextlib.contextmanager
def _browser_harness_slot_pool(bridge_root: Optional[Union[str, Path]] = None, max_slots: Optional[int] = None, wait_timeout: float = 120.0, *, is_heavy: bool = False, max_heavy_slots: Optional[int] = None, pace_seconds: Optional[float] = None, use_circuit_breaker: bool = True, account_index: Optional[int] = None, priority: Optional[int] = None, _lock_path_override: Optional[Path] = None) -> Iterator[Tuple[int, int]]:
    if fcntl is None:
        yield (0, 0)
        return
    cfg_k, res_pace = resolve_max_parallel_tabs(max_slots), resolve_launch_pace_seconds(pace_seconds)
    cfg_hk, legacy_single = resolve_max_heavy_tabs(max_heavy_slots, cfg_k), (_lock_path_override is not None) or (cfg_k == 1) or (os.environ.get("AGY_BRIDGE_LEGACY_SINGLE_TAB") == "1")
    prio_eff = resolve_slot_priority(priority)
    t0, slot_fd, heavy_fd, deadline = time.monotonic(), None, None, time.monotonic() + max(0.0, float(wait_timeout))
    chosen_leg = _lock_path_override or _resolve_browser_harness_lock_path(bridge_root)
    sd = None if legacy_single else _slots_dir(bridge_root)
    qdir = _slot_queue_dir(sd if sd is not None else (_slots_dir(bridge_root) if _lock_path_override is None else None), account_index)
    ticket_path: Optional[Path] = None
    ticket_key: Optional[Tuple[int, int, int, int]] = None
    ticket_lane = "L"
    try:
        while True:
            eff_k, cd_s = get_effective_parallel_tabs(bridge_root, cfg_k) if use_circuit_breaker else (cfg_k, 0.0)
            if cd_s > 0.0:
                if (rem := deadline - time.monotonic()) <= 0.0:
                    raise WebRelayError(f"Timed out after {float(wait_timeout):.1f}s waiting for circuit breaker cooldown ({cd_s:.1f}s remaining)")
                time.sleep(min(0.25, cd_s, rem))
                continue
            hk = min(cfg_hk, eff_k)
            cur_lane = "H" if (not legacy_single and bool(is_heavy) and hk < eff_k) else "L"
            if qdir is not None and ticket_path is None and qdir.is_dir():
                existing_q = _scan_live_slot_tickets(qdir)
                if existing_q:
                    ticket_lane = cur_lane
                    ticket_path, ticket_key = _create_slot_ticket(qdir, prio_eff, ticket_lane)
            can_try = True
            if qdir is not None and ticket_path is not None and ticket_key is not None:
                live_q = _scan_live_slot_tickets(qdir)
                need_hf = (prio_eff > SLOT_PRIORITY_HIGH) and any(p == SLOT_PRIORITY_HIGH and ln == "H" for p, _, _, _, ln in live_q)
                heavy_free = (not legacy_single and sd is not None and any(not _is_flock_held(sd / _slot_lock_name(h, account_index, "heavy")) for h in range(hk))) if need_hf else False
                can_try = _slot_ticket_eligible(ticket_key, ticket_lane, live_q, heavy_free=heavy_free)
            if not can_try:
                err_to = f"Timed out after {float(wait_timeout):.1f}s waiting in fair slot queue (priority={prio_eff}, lane={ticket_lane})"
            elif legacy_single:
                try:
                    slot_fd = _open_flock(chosen_leg, nonblock=True)
                except OSError:
                    if _lock_path_override is not None:
                        raise
                    chosen_leg = Path(tempfile.gettempdir()) / f"agy_browser_harness_{os.getuid() if hasattr(os, 'getuid') else 'user'}.lock"
                    slot_fd = _open_flock(chosen_leg, nonblock=True)
                if slot_fd is not None:
                    slot_idx = 0
                    break
                err_to = f"Timed out after {float(wait_timeout):.1f}s waiting for browser-harness concurrency lock ({chosen_leg}); another relay is currently using Chrome. Wait for the active relay to finish or retry shortly."
            else:
                miss = None
                if bool(is_heavy) and hk < eff_k and (heavy_fd := next((c for h in range(hk) if (c := _open_flock(sd / _slot_lock_name(h, account_index, "heavy"), nonblock=True)) is not None), None)) is None:
                    miss = "heavy"
                else:
                    for s_idx in range(eff_k):
                        if (slot_fd := _open_flock(sd / _slot_lock_name(s_idx, account_index), nonblock=True)) is not None:
                            slot_idx = s_idx
                            break
                    if slot_fd is not None:
                        break
                    _release_fd_lock(heavy_fd)
                    heavy_fd, miss = None, "slot"
                err_to = f"Timed out after {float(wait_timeout):.1f}s waiting for heavy browser-harness slot pool: all {hk} heavy slots are busy (eff_k={eff_k}, {sd}); wait for an active heavy relay to finish or retry shortly." if miss == "heavy" else f"Timed out after {float(wait_timeout):.1f}s waiting for browser-harness slot pool: all {eff_k} parallel slots are busy ({sd}); wait for an active relay to finish or retry shortly."
            if qdir is not None and ticket_path is None:
                ticket_lane = cur_lane
                ticket_path, ticket_key = _create_slot_ticket(qdir, prio_eff, ticket_lane)
            if (rem := deadline - time.monotonic()) <= 0.0:
                raise WebRelayError(err_to)
            time.sleep(min(0.02 if ticket_path is not None else 0.05, rem))
        _remove_slot_ticket(ticket_path)
        ticket_path = None
        if _lock_path_override is None and res_pace > 0.0:
            _acquire_launch_pace(sd or _slots_dir(bridge_root), res_pace)
        yield (slot_idx, int(round(max(0.0, time.monotonic() - t0) * 1000.0)))
    finally:
        _remove_slot_ticket(ticket_path)
        _release_fd_lock(slot_fd)
        _release_fd_lock(heavy_fd)

@contextlib.contextmanager
def _browser_harness_mutex(lock_path, wait_timeout=120.0):
    with _browser_harness_slot_pool(max_slots=1, wait_timeout=wait_timeout, pace_seconds=0.0, use_circuit_breaker=False, _lock_path_override=lock_path):
        yield

@contextlib.contextmanager
def _stage_relay_attachments(prefix, snapshot_path, extra_attachments, *, skip_missing=True):
    raw_paths, staging_tmp, specs, attach_chars = ([Path(snapshot_path)] if snapshot_path is not None else []) + [Path(p) for p in extra_attachments if p is not None], None, [], 0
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

def _raise_parsed_relay_error(parsed, task_id, timeout, label, *, redact_err=False, bridge_root=None):
    raw = str(parsed.get("error") or f"{label} relay failed ({task_id})")
    err_msg = (redact_ws_url(raw) or "") if redact_err else raw
    if net_err := _detect_chrome_network_error(err_text=err_msg):
        cb_reason = str(parsed.get("circuit_reason") or f"chrome_network_error:{net_err}")
        try:
            cb_ttl = float(parsed.get("circuit_ttl_s") or parsed.get("ttl_s") or DEFAULT_CHROME_NETWORK_BREAKER_TTL_S)
        except (TypeError, ValueError):
            cb_ttl = DEFAULT_CHROME_NETWORK_BREAKER_TTL_S
        with contextlib.suppress(Exception):
            trip_web_circuit_breaker(bridge_root, reason=cb_reason, ttl_s=cb_ttl, detail=err_msg[:240])
        raise WebRelayCircuitOpenError(
            f"Web Gemini circuit tripped ({cb_reason}): {err_msg}",
            reason=cb_reason,
            remaining_s=cb_ttl,
        )
    if parsed.get("circuit_open"):
        cb_reason = str(parsed.get("circuit_reason") or ("google_sorry_captcha" if _is_sorry_or_429_or_captcha(err_msg) else "web_circuit_open"))
        try:
            cb_ttl = float(parsed.get("circuit_ttl_s") or parsed.get("ttl_s") or WEB_CIRCUIT_BREAKER_TTL_S)
        except (TypeError, ValueError):
            cb_ttl = WEB_CIRCUIT_BREAKER_TTL_S
        with contextlib.suppress(Exception):
            trip_web_circuit_breaker(bridge_root, reason=cb_reason, ttl_s=cb_ttl, detail=err_msg[:240])
        if parsed.get("auth_error"):
            raise WebRelayAuthError(err_msg)
        raise WebRelayCircuitOpenError(err_msg, reason=cb_reason, remaining_s=cb_ttl)
    if _is_sorry_or_429_or_captcha(err_msg):
        with contextlib.suppress(Exception):
            trip_web_circuit_breaker(bridge_root, reason="google_sorry_captcha", ttl_s=WEB_CIRCUIT_BREAKER_TTL_S, detail=err_msg[:240])
    if ("timeout_waiting_for_gemini_ready" in err_msg) and (not parsed.get("auth_error")) and (not os.environ.get("AGY_BRIDGE_DISABLE_READY_TIMEOUT_TUNNEL_PROBE")):
        eff_proxy = _resolve_probe_proxy_url()
        if eff_proxy:
            probe = probe_gemini_proxy_reachability(timeout_s=2.0, proxy_url=eff_proxy)
            if isinstance(probe, Mapping) and not probe.get("ok"):
                p_reason = str(probe.get("reason") or "tunnel_probe_failed")
                cb_reason = f"chrome_network_error:{p_reason}"
                eff_rem = DEFAULT_CHROME_NETWORK_BREAKER_TTL_S
                with contextlib.suppress(Exception):
                    tripped = trip_web_circuit_breaker(bridge_root, reason=cb_reason, ttl_s=DEFAULT_CHROME_NETWORK_BREAKER_TTL_S, detail=err_msg[:240])
                    if isinstance(tripped, Mapping):
                        eff_rem = float(tripped.get("remaining_s") or DEFAULT_CHROME_NETWORK_BREAKER_TTL_S)
                raise WebRelayCircuitOpenError(
                    f"Web Gemini circuit tripped ({cb_reason}): {err_msg}",
                    reason=cb_reason,
                    remaining_s=eff_rem,
                )
    if parsed.get("auth_error"):
        raise WebRelayAuthError(err_msg)
    if parsed.get("upload_error"):
        raise WebRelayUploadError(err_msg)
    if parsed.get("timeout_error") or "timed out" in err_msg.lower():
        partial_md, chat_url = str(parsed.get("partial_md") or "").strip(), redact_ws_url(str(parsed.get("chat_url") or "")) or ""
        partial_chars = int(parsed.get("partial_chars") or len(partial_md))
        phase = str(parsed.get("phase") or "")
        if "--timeout " not in err_msg or "pull-doc" not in err_msg or "submit --clipboard" not in err_msg:
            err_msg = _format_timeout_recovery_hint(base_msg=err_msg, task_id=task_id, timeout_s=int(timeout), chat_url=chat_url, partial_chars=partial_chars)
        raise WebRelayTimeoutError(err_msg, partial_md=partial_md, partial_chars=partial_chars, chat_url=chat_url, timeout_s=int(timeout), task_id=task_id, phase=phase)
    raise WebRelayError(err_msg)

def _finalize_relay_meta(out, parsed, target_url):
    if (acct_idx := _extract_account_index(target_url)) is not None:
        out["account_index"] = acct_idx
    for k, fn in (("possible_truncation", bool), ("stall_recovered", lambda v: int(v or 0)), ("spa_reset_used", bool)):
        if k in parsed:
            out[k] = fn(parsed[k])
    if "warm_pool" in parsed or "warm_hit" in parsed:
        warm_v = bool(parsed.get("warm_pool") if "warm_pool" in parsed else parsed.get("warm_hit"))
        out["warm_pool"] = warm_v
        out["warm_hit"] = warm_v
    if parsed.get("chat_url"):
        out["chat_url"] = str(parsed["chat_url"])
    for k in ("picker_items_seen", "model_select_attempts"):
        if parsed.get(k) not in (None, []):
            out[k] = parsed[k]
    return out

def _record_surface_guard_from_payload(parsed: Any, *, channel: str, bridge_root: Optional[Union[str, Path]] = None) -> None:
    if not isinstance(parsed, dict):
        return
    sg = parsed.get("surface_guard")
    if not isinstance(sg, dict):
        return
    try:
        import agent_guard as _ag  # noqa: E402
        broot = Path(bridge_root) if bridge_root is not None and str(bridge_root).strip() else None
        _ag.record_surface_guard_event(
            broot,
            requested_surface=str(sg.get("requested_surface") or "chat"),
            initial_surface=str(sg.get("initial_surface") or "unknown"),
            active_surface=str(sg.get("active_surface") or "unknown"),
            verdict={
                "ok": bool(sg.get("ok", True)),
                "action": str(sg.get("action") or ("proceed" if sg.get("ok", True) else "abort")),
                "error_code": str(sg.get("error_code") or ""),
            },
            recovered=bool(sg.get("recovered", False)),
            guard_overhead_ms=sg.get("guard_overhead_ms"),
            dom_ready_ms=sg.get("dom_ready_ms"),
            renderer_stalled=bool(sg.get("renderer_stalled", False)),
            channel=str(channel or "web"),
            silent_fallback=bool(sg.get("silent_fallback", False)),
            duplicate_send=bool(sg.get("duplicate_send", False)),
            unauthorized_write=bool(sg.get("unauthorized_write", False)),
        )
    except Exception:
        pass

def _run_subprocess_relay(runner, cmd, script_builder, sub_timeout, env, task_id, raw_text, attach_chars, model, target_url, timeout, *, scan_stderr=False, redact_err=False, bridge_root=None):
    started_at = time.monotonic()
    try:
        proc = subprocess.run(cmd, input=script_builder(), capture_output=True, text=True, timeout=sub_timeout, check=False, env=env)
    except subprocess.TimeoutExpired as exc:
        raise WebRelayTimeoutError(_format_timeout_recovery_hint(base_msg=f"{runner} subprocess timed out after {sub_timeout}s ({task_id})", task_id=task_id, timeout_s=int(timeout)), partial_md="", partial_chars=0, chat_url="", timeout_s=int(timeout), task_id=task_id) from exc
    except OSError as exc:
        raise WebRelayError(f"Failed to execute {runner}: {exc}") from exc
    if (parsed := _parse_harness_result_stdout("\n".join(p for p in (proc.stdout, proc.stderr) if p) if scan_stderr else proc.stdout)) is None:
        raw_err = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()
        if net_err := _detect_chrome_network_error(err_text=raw_err):
            reason = f"chrome_network_error:{net_err}"
            with contextlib.suppress(Exception):
                trip_web_circuit_breaker(bridge_root, reason=reason, ttl_s=DEFAULT_CHROME_NETWORK_BREAKER_TTL_S, detail=raw_err[:240])
            raise WebRelayCircuitOpenError(
                f"{runner} circuit tripped ({reason}) ({task_id}): {((redact_ws_url(raw_err) or '') if redact_err else raw_err)[-500:]}",
                reason=reason,
                remaining_s=DEFAULT_CHROME_NETWORK_BREAKER_TTL_S,
            )
        if _is_sorry_or_429_or_captcha(raw_err):
            with contextlib.suppress(Exception):
                trip_web_circuit_breaker(bridge_root, reason="google_sorry_captcha", ttl_s=WEB_CIRCUIT_BREAKER_TTL_S, detail=raw_err[:240])
        raise WebRelayError(f"{runner} relay failed ({task_id}): {((redact_ws_url(raw_err) or '') if redact_err else raw_err)[-500:]}")
    _record_surface_guard_from_payload(parsed, channel=str(runner or "web"), bridge_root=bridge_root)
    if not parsed.get("ok"):
        _raise_parsed_relay_error(parsed, task_id, timeout, runner, redact_err=redact_err, bridge_root=bridge_root)
    saved_assets, result_md = [str(p) for p in (parsed.get("saved_assets") or []) if str(p).strip()], str(parsed.get("result_md") or "").strip()
    if not result_md and not saved_assets:
        raise WebRelayError(f"{runner} returned empty result ({task_id})")
    if not saved_assets and is_upstream_soft_error_text(result_md, prompt_text=raw_text):
        if _is_sorry_or_429_or_captcha(result_md):
            with contextlib.suppress(Exception):
                trip_web_circuit_breaker(bridge_root, reason="google_sorry_captcha", ttl_s=WEB_CIRCUIT_BREAKER_TTL_S, detail=result_md[:240])
        raise WebRelayError(f"Upstream Gemini soft error via {runner} ({task_id}): {result_md[:200]}")
    eff_md = result_md or f"# Result: {task_id}\n\nGenerated {len(saved_assets)} visual asset(s)."
    lat = parsed.get("latency_s") if isinstance(parsed.get("latency_s"), (int, float)) else max(0.0, time.monotonic() - started_at)
    return _finalize_relay_meta({"result_md": eff_md, "selected_model": str(parsed.get("selected_model") or model), "fallback_used": bool(parsed.get("fallback_used", False)), "latency_s": round(float(lat), 3), "raw_chars": len(raw_text) + attach_chars, "result_chars": len(eff_md), "gemini_account_prefix": str(parsed.get("gemini_account_prefix") or ""), "gemini_url": target_url, "saved_assets": saved_assets}, parsed, target_url), parsed

def relay_via_browser_harness(task_id: str, task_text: str, *, snapshot_path: Optional[Path] = None, extra_attachments: Sequence[Path] = (), gemini_url: Optional[str] = None, model: str = "4 Neon", thinking: str = "XHigh", timeout: int = 240, wait_allow_seconds: float = DEFAULT_ALLOW_WAIT_SECONDS, upload_timeout: float = 30.0, debug_upload: bool = False, bridge_root: Optional[Union[str, Path]] = None, lock_timeout: Optional[float] = None, tool_mode: str = "", assets_out_dir: Optional[Union[str, Path]] = None, max_parallel_tabs: Optional[int] = None, pace_seconds: Optional[float] = None, upload_stall_fast_fail_s: Optional[float] = None, allow_model_cascade: bool = True, priority: Optional[int] = None) -> Dict[str, Any]:
    _preflight_web_circuit_and_proxy(bridge_root=bridge_root)
    if (hbin := _resolve_browser_harness_bin()) is None:
        raise WebRelayError("browser-harness binary is not installed or executable; check PATH or AGY_BRIDGE_BROWSER_HARNESS")
    if (target_url := (gemini_url or "").strip() or DEFAULT_GEMINI_URL).upper() != "AUTO":
        infer_gemini_route([], explicit_url=target_url)
    with _stage_relay_attachments("agy_harness_upload_", snapshot_path, extra_attachments) as (specs, attach_chars):
        upload_paths = [str(s["upload_path"]) for s in specs]
        candidates = _build_harness_model_candidates(model) if allow_model_cascade else [str(model or "").strip() or "4 Neon"]
        eff_lock_to = float(lock_timeout) if lock_timeout is not None else float(os.environ.get("AGY_BRIDGE_HARNESS_LOCK_TIMEOUT", "").strip() or max(30.0, min(float(timeout), 300.0)))
        raw_sub_timeout = max(60, int(timeout) * max(1, len(candidates)) + int(_eff_grace_cap(timeout)) + (int(math.ceil(max(5.0, float(upload_timeout)) * len(upload_paths))) if upload_paths else 0) + int(max(0.0, float(wait_allow_seconds))) + 60)
        sub_timeout = min(raw_sub_timeout, compute_cascade_budget_s(timeout) + 60)
        acct_idx, eff_tabs, eff_heavy = _extract_account_index(target_url if target_url.upper() != "AUTO" else None), max_parallel_tabs, None
        if acct_idx is not None and eff_tabs is None:
            ucfg = _read_user_guard_config()
            eff_tabs, eff_heavy = _clamp(ucfg.get("per_account_max_tabs"), int, MIN_PARALLEL_TABS, MAX_PARALLEL_TABS), _clamp(ucfg.get("per_account_max_heavy_tabs"), int, 1, MAX_PARALLEL_TABS)
        cfg_k, slot_acq = resolve_max_parallel_tabs(eff_tabs), False
        try:
            with _browser_harness_slot_pool(bridge_root=bridge_root, max_slots=eff_tabs, wait_timeout=eff_lock_to, is_heavy=is_heavy_model_request(model, thinking), pace_seconds=pace_seconds, **({"max_heavy_slots": eff_heavy} if eff_heavy is not None else {}), **({"account_index": acct_idx} if acct_idx is not None else {}), **({"priority": priority} if priority is not None else {})) as (slot_id, queue_wait_ms):
                slot_acq = True
                req_payload = {"task_id": task_id, "task_text": task_text, "attachments": upload_paths, "candidates": candidates, "agy_dom_js": gemini_dom_js.AGY_DOM_JS.strip()}
                with _relay_ipc_session(req_payload) as (ipc_env, req_path):
                    sc_kw = {"task_id": task_id, "task_text": task_text, "snapshot_path_str": upload_paths[0] if upload_paths else "", "attachments": upload_paths[1:], "gemini_url": target_url, "candidates": candidates, "thinking": thinking, "timeout": timeout, "upload_timeout": upload_timeout, "debug_upload": debug_upload, "tool_mode": tool_mode, "assets_out_dir": assets_out_dir, "slot_id": slot_id, "req_file": req_path, "bridge_root": bridge_root, **({"upload_stall_fast_fail_s": upload_stall_fast_fail_s} if upload_stall_fast_fail_s is not None else {})}
                    run_env = {**detect_display_env(), **ipc_env}
                    out, _ = _run_subprocess_relay("browser-harness", [str(hbin)], lambda: _build_browser_harness_relay_script(**sc_kw), sub_timeout, run_env, task_id, task_text, attach_chars, model, target_url, timeout, redact_err=True, bridge_root=bridge_root)
        except WebRelayCircuitOpenError:
            raise
        except WebRelayAuthError as exc:
            if slot_acq and is_rate_limit_or_challenge_error(str(exc)):
                with contextlib.suppress(Exception):
                    record_browser_slot_failure(bridge_root, cfg_k, str(exc))
            raise
        except WebRelayUploadError:
            raise
        except WebRelayError as exc:
            err_low = str(exc).lower()
            skip_cb = (_is_cb_excluded_error(err_low) or (isinstance(exc, WebRelayTimeoutError) and "subprocess timed out" not in err_low)) and not is_rate_limit_or_challenge_error(err_low)
            if slot_acq and not skip_cb:
                with contextlib.suppress(Exception):
                    record_browser_slot_failure(bridge_root, cfg_k, str(exc))
            raise
        with contextlib.suppress(Exception):
            record_browser_slot_success(bridge_root, cfg_k)
        if _web_circuit_breaker_path(bridge_root).is_file():
            with contextlib.suppress(Exception):
                reset_web_circuit_breaker(bridge_root)
        out.update({"browser_reused": True, "slot_id": slot_id, "queue_wait_ms": queue_wait_ms})
        return out

def _resolve_ego_browser_bin():
    with contextlib.suppress(RuntimeError):
        return _resolve_tool_bin("AGY_BRIDGE_EGO_BROWSER", EGO_BROWSER_PATH, EGO_BROWSER_PATH, "ego-browser")
    return None

def is_ego_browser_available() -> bool:
    return _resolve_ego_browser_bin() is not None

_EGO_GEMINI_CORE_JS = r"""
async function ensureAgyDom(page) { return await page.evaluate(({ s }) => (window.__agyDom && window.__agyDom.__v === 5) ? true : Boolean(eval("(" + s + ")")(null)), { s: AGY_DOM_JS_SRC }).catch(() => false); }
async function checkAuth(page) { return await page.evaluate(() => (window.__agyDom && window.__agyDom.checkAuth) ? window.__agyDom.checkAuth() : ((u) => (u.includes("accounts.google.com") || u.includes("/servicelogin") || u.includes("/signin") || u.includes("sorry/index")) ? "redirect:" + location.href : (document.querySelector('input[type="password"], iframe[src*="recaptcha"], iframe[src*="turnstile"], .g-recaptcha, #captcha-form') ? "auth_gate:" + location.href : ""))((location.href || "").toLowerCase())); }
async function waitOverlayChange(page, wantOpen, maxMs = 1500) { await page.waitForFunction(({ open }) => open ? Boolean(document.querySelector('.cdk-overlay-pane [role="menuitemradio"], .cdk-overlay-pane [role="menuitem"], .cdk-overlay-pane button, [role="menu"] [role="menuitem"], [role="menu"] [role="menuitemradio"], [role="listbox"] [role="option"], [data-base-ui-portal] [role="menuitem"]')) : !document.querySelector('.cdk-overlay-pane, [role="menu"], [role="listbox"]'), { open: Boolean(wantOpen) }, { timeout: maxMs, polling: 50 }).catch(() => {}); }
async function waitWindowSlice(page, stateKey, maxSliceMs, timeoutRes) { return await page.evaluate(({ k, ms, tRes }) => new Promise((resolve) => { const s = window[k]; if (!s) return resolve(tRes); if (s.result) return resolve(s.result); const done = (p) => { clearTimeout(t); resolve(p); }, t = setTimeout(() => { if (s.notify === done) s.notify = null; const p = s.lastProbe || s.lastSt || {}; resolve({ pending: true, state: s.lastSt || p, probe: p, stopActive: Boolean(p.stopActive), hasSpinner: Boolean(p.hasSpinner), lastGrowthAt: s.lastGrowthAt || 0, graceEntered: Boolean(s.graceEntered), graceStopGoneAt: s.graceStopGoneAt || 0 }); }, ms); s.notify = done; }), { k: stateKey, ms: maxSliceMs, tRes: timeoutRes }); }
async function gotoGemini(page, url) { try { await page.goto(url, { waitUntil: "commit", timeout: 45000 }); } catch (err) { if (!String(err && err.message ? err.message : err).includes("navigation committed")) throw err; } }
async function waitReady(page, maxWaitMs = 35000) {
  const envSec = Number(typeof process !== "undefined" && process && process.env && process.env.AGY_BRIDGE_READY_TIMEOUT_S || ""), startAt = Date.now(), deadline = startAt + (Number.isFinite(envSec) && envSec > 0 ? envSec * 1000 : maxWaitMs);
  let boxFirstSeenAt = 0, reloaded = false;
  while (Date.now() < deadline) {
    const auth = await checkAuth(page); if (auth) return { ok: false, reason: auth };
    const st = await page.evaluate(() => { const base = (window.__agyDom && window.__agyDom.isReady) ? window.__agyDom.isReady() : { boxVis: Boolean(document.querySelector('rich-textarea div[role="textbox"], rich-textarea div[contenteditable="true"], div[contenteditable="true"][role="textbox"]')), modeVis: Boolean(document.querySelector('[data-test-id="bard-mode-menu-button"], button[aria-label*="mode" i]')), readyState: document.readyState || "", textLen: ((document.body && document.body.innerText) || "").trim().length }; const href = String(location.href || ""); const bodyTxt = ((document.body && document.body.innerText) || "").slice(0, 600); const netHit = (href.toLowerCase().includes("chrome-error://") ? href.slice(0, 140) : "") || ((bodyTxt.match(/\b(?:net::)?(ERR_TUNNEL_CONNECTION_FAILED|ERR_PROXY_CONNECTION_FAILED|ERR_CONNECTION_TIMED_OUT|ERR_CONNECTION_RESET|ERR_NAME_NOT_RESOLVED|ERR_INTERNET_DISCONNECTED|ERR_EMPTY_RESPONSE)\b/i) || [])[1] || ""); return Object.assign({}, base, { netErr: netHit }); });
    if (st && st.netErr) return { ok: false, reason: "chrome_network_error:" + st.netErr };
    if (st && st.boxVis && st.modeVis) return { ok: true, reason: "" };
    if (st && st.boxVis) { if (!boxFirstSeenAt) boxFirstSeenAt = Date.now(); else if (Date.now() - boxFirstSeenAt >= 2000) return { ok: true, reason: "box_ready_mode_picker_deferred" }; }
    else { boxFirstSeenAt = 0; if (!reloaded && Date.now() - startAt >= 15000 && (!st || !st.boxVis)) { reloaded = true; await page.reload({ waitUntil: "commit", timeout: 15000 }).catch(() => page.evaluate(() => location.reload()).catch(() => {})); await page.waitForTimeout(500); continue; } }
    await page.waitForTimeout(150);
  }
  const auth = await checkAuth(page); if (auth) return { ok: false, reason: auth };
  const diag = await page.evaluate(() => { const href = String(location.href || ""); const bodyTxt = ((document.body && document.body.innerText) || "").slice(0, 600); const netHit = (href.toLowerCase().includes("chrome-error://") ? href.slice(0, 140) : "") || ((bodyTxt.match(/\b(?:net::)?(ERR_TUNNEL_CONNECTION_FAILED|ERR_PROXY_CONNECTION_FAILED|ERR_CONNECTION_TIMED_OUT|ERR_CONNECTION_RESET|ERR_NAME_NOT_RESOLVED|ERR_INTERNET_DISCONNECTED|ERR_EMPTY_RESPONSE)\b/i) || [])[1] || ""); return { signinVis: Array.from(document.querySelectorAll('a[href*="accounts.google.com"], button, a')).some((el) => { const t = (el.innerText || "").trim().toLowerCase(), r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0 && (t === "sign in" || t === "\u767b\u5f55"); }), url: href.slice(0, 120), readyState: document.readyState || "unknown", hasBox: Boolean(document.querySelector('rich-textarea div[role="textbox"], rich-textarea div[contenteditable="true"], div[contenteditable="true"][role="textbox"]')), hasModeBtn: Boolean(document.querySelector('[data-test-id="bard-mode-menu-button"], button[aria-label*="mode" i]')), netErr: netHit }; });
  if (diag.netErr) return { ok: false, reason: "chrome_network_error:" + diag.netErr };
  return diag.signinVis ? { ok: false, reason: "signin_required" } : { ok: false, reason: `timeout_waiting_for_gemini_ready(url=${diag.url},readyState=${diag.readyState},hasBox=${diag.hasBox},hasModeBtn=${diag.hasModeBtn})` };
}
function modelMatchesLabel(curLabel, targetCand, allowBare = true) { const low = String(curLabel || "").trim().toLowerCase(), target = String(targetCand || "").trim().toLowerCase(); if (!low || !target) return false; if (low.includes(target)) return true; const bare = allowBare ? target.replace(/^4\s+/, "").trim() : ""; return Boolean(bare && new RegExp("(?:^|[^a-z0-9])" + bare.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "(?:$|[^a-z0-9])", "i").test(low)); }
async function selectModel(page, candList, thinkingLvl, cachedState) {
  await ensureAgyDom(page);
  const readPill = () => page.evaluate(() => window.__agyDom.readPill()), openMenu = () => page.evaluate(() => window.__agyDom.openModeMenu()), clickCand = (t) => page.evaluate(({ t }) => window.__agyDom.clickModelCandidate({ targetRaw: t }), { t }), pollItems = async (maxMs = 2000) => { const dl = Date.now() + maxMs; while (true) { const res = await page.evaluate(() => window.__agyDom.pollOverlay()); if ((Array.isArray(res) && res.length) || Date.now() >= dl) return Array.isArray(res) ? res : []; await page.waitForTimeout(150); } };
  const curLabel = await readPill(), wantModel = candList[0] || "", wantThink = (thinkingLvl || "").trim().toLowerCase(), thinkCands = ["xhigh", "extra high", "extra-high"].includes(wantThink) ? ["xhigh", "extra high", "high"] : (wantThink ? [wantThink] : []), modelOk = modelMatchesLabel(curLabel, wantModel), thinkOk = !thinkCands.length || thinkCands.some((t) => new RegExp("\\b" + t + "\\b", "i").test(curLabel || "")), cachedOk = Boolean(cachedState && cachedState.model && modelMatchesLabel(cachedState.model, wantModel) && (!wantThink || (cachedState.thinking || "").toLowerCase() === wantThink));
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
    if (!(await page.evaluate(() => Array.from(document.querySelectorAll('.cdk-overlay-pane [role="menuitem"], .cdk-overlay-pane gem-menu-item, [role="menu"] [role="menuitem"], [role="menuitem"], [data-base-ui-portal] [role="menuitem"]')).some((el) => el.getBoundingClientRect().width > 0 && /thinking\s*level/i.test((el.innerText || "").trim())))) && (await openMenu())) await pollItems(1200);
    if (await page.evaluate(() => { const sub = Array.from(document.querySelectorAll('.cdk-overlay-pane [role="menuitem"], .cdk-overlay-pane gem-menu-item, [role="menu"] [role="menuitem"], [role="menuitem"], [data-base-ui-portal] [role="menuitem"]')).find((el) => el.getBoundingClientRect().width > 0 && /thinking\s*level/i.test((el.innerText || "").trim())); if (sub) { sub.click(); return true; } return false; })) {
      await page.waitForFunction(() => Boolean(document.querySelector('.submenu-container gem-menu-item[role="menuitemradio"], .cdk-overlay-pane [role="menuitemradio"], [role="menu"] [role="menuitemradio"], [role="menuitemradio"], [data-base-ui-portal] [role="menuitemradio"]')), {}, { timeout: 1200, polling: 60 }).catch(() => {});
      await page.evaluate(({ wants }) => { for (const want of wants) for (const el of document.querySelectorAll('.submenu-container gem-menu-item[role="menuitemradio"], .cdk-overlay-pane [role="menuitemradio"], .cdk-overlay-pane [role="radio"], .cdk-overlay-pane button, [role="menu"] [role="menuitemradio"], [role="menuitemradio"], [data-base-ui-portal] [role="menuitemradio"], [data-base-ui-portal] button')) { const r = el.getBoundingClientRect(), fl = (el.innerText || el.textContent || "").trim().split("\n")[0].trim().toLowerCase(); if (r.width > 0 && r.height > 0 && !el.disabled && el.getAttribute("aria-disabled") !== "true" && (fl === want || new RegExp("\\b" + want + "\\b").test(fl))) { if (el.getAttribute("aria-checked") !== "true") el.click(); return true; } } return false; }, { wants: thinkCands });
    }
  }
  await page.keyboard.press("Escape").catch(() => {}); await waitOverlayChange(page, false, 600); let postLabel = await readPill();
  if (postLabel && !["auto", "default"].includes(postLabel.toLowerCase()) && pickedName && pickedName !== "default") {
    if (!modelMatchesLabel(postLabel, pickedName) && (await openMenu())) { const reItems = await pollItems(1500); if (reItems.length) pickerItemsSeen = reItems.map((it) => it.txt); modelSelectAttempts += 1; await clickCand(pickedName); await page.waitForTimeout(200); await page.keyboard.press("Escape").catch(() => {}); await waitOverlayChange(page, false, 600); postLabel = await readPill(); }
    if (postLabel && !["auto", "default"].includes(postLabel.toLowerCase()) && !modelMatchesLabel(postLabel, pickedName)) { const fl = postLabel.split("\n")[0].trim(); if (fl) { pickedName = fl; pickedIdx = 0; for (let i = 0; i < candList.length; i += 1) if (modelMatchesLabel(fl, candList[i])) { pickedIdx = i; pickedName = candList[i]; break; } } }
  }
  return { pickedIdx, pickedName, skipped: false, pickerItemsSeen, modelSelectAttempts };
}
async function enableToolMode(page, modeName) {
  if (!modeName) return false;
  await ensureAgyDom(page);
  const openDedicatedTools = () => page.evaluate(() => {
    const root = (window.__agyDom && window.__agyDom.resolveComposerRoot) ? window.__agyDom.resolveComposerRoot() : document.body;
    const scope = (root && root.parentElement) || root || document.body;
    const vis = Array.from(scope.querySelectorAll('button, [role="button"]')).filter((el) => { const r = el.getBoundingClientRect(), st = getComputedStyle(el); return r.width > 0 && r.height > 0 && st.display !== "none" && st.visibility !== "hidden" && !el.disabled; });
    const btn = vis.find((el) => /^(?:tools|\u5de5\u5177)$/i.test((el.innerText || el.textContent || "").trim()) || /^(?:tools|toolbox|\u5de5\u5177)$/i.test((el.getAttribute("aria-label") || "").trim()) || /toolbox/i.test(String(el.getAttribute("data-test-id") || "")));
    if (btn) { btn.click(); return true; }
    return false;
  }).catch(() => false);
  if (await openDedicatedTools()) {
    await page.waitForTimeout(400);
    if (await page.evaluate(({ mode }) => window.__agyDom.enableToolMode({ mode }), { mode: modeName })) { await page.waitForTimeout(350); return true; }
    await page.keyboard.press("Escape").catch(() => {});
    await page.waitForTimeout(150);
  }
  if (!(await page.evaluate(() => window.__agyDom.openUploadMenu({})))) await page.click('button[aria-label="Upload & tools"], button[aria-label*="Open input menu" i]', { label: "Open Upload & tools menu" }).catch(() => {});
  await page.waitForTimeout(500);
  const picked = await page.evaluate(({ mode }) => window.__agyDom.enableToolMode({ mode }), { mode: modeName });
  if (!picked) await page.keyboard.press("Escape").catch(() => {});
  await page.waitForTimeout(400);
  return Boolean(picked);
}
async function uploadAttachments(page, filePaths, uploadTimeoutS = 30, debugUpload = false, uploadStallFastFailS = 12, uploadKeyPrefix = "ego_", mountErrVerb = "mount") {
  if (!filePaths || !filePaths.length) return; await ensureAgyDom(page); const auth0 = await checkAuth(page); if (auth0) throw new Error("AUTH_ERROR:" + auth0);
  let menuClicked = false; const mountErrPrefix = `UPLOAD_ERROR:Could not ${mountErrVerb} compatible`;
  async function ensureUploadInput() {
    let probeInp = await page.evaluate(() => window.__agyDom.scoreInputs()); if (probeInp && probeInp.found) return probeInp;
    await page.evaluate(() => { if (window.__agyOrigInputClick) return true; window.__agyOrigInputClick = HTMLInputElement.prototype.click; let host = document.getElementById("__agy_detached_upload_host"); if (!host && document.body) { host = document.createElement("div"); host.id = "__agy_detached_upload_host"; host.style.cssText = "display:none!important;position:fixed;left:-9999px;width:0;height:0;overflow:hidden;"; document.body.appendChild(host); } HTMLInputElement.prototype.click = function () { try { if (this && String(this.type || "").toLowerCase() === "file") { if (!this.isConnected && host) { this.setAttribute("data-agy-detached", "1"); host.appendChild(this); } window.__agyCapturedFileInput = this; return; } } catch (_e) {} return window.__agyOrigInputClick.apply(this, arguments); }; return true; });
    try {
      for (let r = 0; r < 2; r += 1) {
        if (r > 0) { await page.keyboard.press("Escape").catch(() => {}); await page.waitForTimeout(200); }
        if (await page.evaluate(() => window.__agyDom.openUploadMenu({}))) { menuClicked = true; await waitOverlayChange(page, true, 1500); probeInp = await page.evaluate(() => window.__agyDom.scoreInputs()); if (probeInp && probeInp.found) break; }
        const dlInp = Date.now() + 2500; let clickedItem = false;
        while (Date.now() < dlInp) { if (await page.evaluate(() => window.__agyDom.openUploadMenu({ clickItem: true }))) { menuClicked = true; clickedItem = true; } await page.waitForTimeout(180); probeInp = await page.evaluate(() => window.__agyDom.scoreInputs()); if (probeInp && probeInp.found) break; if (clickedItem && !(await page.evaluate(() => Array.from(document.querySelectorAll('.cdk-overlay-pane [role="menuitem"], .cdk-overlay-pane button, .cdk-overlay-pane [role="option"], [role="menu"] [role="menuitem"], [role="menu"] button, [role="listbox"] [role="option"], [data-base-ui-portal] [role="menuitem"], [data-base-ui-portal] button')).some((el) => { const rc = el.getBoundingClientRect(), st = getComputedStyle(el); return rc.width > 0 && rc.height > 0 && st.display !== "none" && st.visibility !== "hidden"; })))) break; }
        if (probeInp && probeInp.found) break;
      }
    } finally { await page.evaluate(() => { try { if (window.__agyOrigInputClick) { HTMLInputElement.prototype.click = window.__agyOrigInputClick; delete window.__agyOrigInputClick; } } catch (_e) {} }).catch(() => {}); }
    if (!probeInp || !probeInp.found) throw new Error(`${mountErrPrefix} non-image Gemini file upload input (candidates=${probeInp ? probeInp.count : 0}, menu_clicked=${menuClicked}). The task was not submitted.`);
    return probeInp;
  }
  async function waitUploadChipSettle(expectedSoFar, targetCount, deadlineMs) {
    await page.evaluate(({ fnSrc, previewSelectors, errorSelectors, expected, wantCnt }) => {
      if (window.__agyUpState && typeof window.__agyUpState.cleanup === "function") window.__agyUpState.cleanup();
      const probe = eval("(" + fnSrc + ")"), state = { result: null, notify: null, lastSt: {}, settleTimer: null, heartbeat: null, obs: null, cleanup: () => { if (state.settleTimer) clearTimeout(state.settleTimer); if (state.heartbeat) clearInterval(state.heartbeat); if (state.obs) state.obs.disconnect(); state.settleTimer = state.heartbeat = state.obs = null; } }, finish = (ok) => { if (state.result) return; state.result = { settled: ok, state: state.lastSt }; state.cleanup(); if (typeof state.notify === "function") { const cb = state.notify; state.notify = null; cb(state.result); } }, check = () => { if (state.result) return; const st = probe({ previewSelectors, errorSelectors, expectedNames: expected }); if (st && typeof st === "object") { state.lastSt = st; if (st.authError || st.errorText) { finish(false); return; } const cnt = Number(st.count || 0), matched = Number(st.matchedCount || 0), spins = Number(st.visSpins || 0); if ((matched >= expected.length || cnt >= wantCnt) && cnt > 0 && spins === 0) { if (!state.settleTimer) state.settleTimer = setTimeout(() => finish(true), 120); } else if (state.settleTimer) { clearTimeout(state.settleTimer); state.settleTimer = null; } } };
      state.obs = new MutationObserver(check); state.obs.observe(document.body, { childList: true, subtree: true, attributes: true }); state.heartbeat = setInterval(check, 200); window.__agyUpState = state; check();
    }, { fnSrc: PROBE_UPLOAD_JS_SRC, previewSelectors: UPLOAD_PREVIEW_SELECTORS, errorSelectors: UPLOAD_ERROR_SELECTORS, expected: expectedSoFar, wantCnt: targetCount });
    let lastRes = { settled: false, state: {} }, lastGrowth = Date.now(), prevC = -1, prevM = -1, stalled = false; const totalMs = Math.max(5000, Number(uploadTimeoutS) * 1000 || 30000), stallMs = Math.max(500, Number(uploadStallFastFailS) * 1000 || 12000);
    while (Date.now() < deadlineMs) {
      const step = await waitWindowSlice(page, "__agyUpState", Math.min(8000, Math.max(100, deadlineMs - Date.now()), stallMs < totalMs ? Math.max(100, lastGrowth + stallMs - Date.now()) : deadlineMs - Date.now()), { settled: false, state: {} });
      if (step && step.state) { lastRes.state = step.state; const cN = Number(step.state.count || 0), mN = Number(step.state.matchedCount || 0); if (cN > prevC || mN > prevM) { prevC = cN; prevM = mN; lastGrowth = Date.now(); } }
      if (step && !step.pending) { lastRes = step; break; }
      const sn = lastRes.state || {}; if (!(Number(sn.matchedCount || 0) >= expectedSoFar.length || Number(sn.count || 0) >= targetCount) && stallMs < totalMs && Date.now() - lastGrowth >= stallMs) { stalled = true; break; }
    }
    await page.evaluate(() => { if (window.__agyUpState && typeof window.__agyUpState.cleanup === "function") window.__agyUpState.cleanup(); window.__agyUpState = null; }).catch(() => {});
    const st = lastRes.state || {}; if (st.authError) throw new Error("AUTH_ERROR:" + st.authError); if (st.errorText) throw new Error("UPLOAD_ERROR:Gemini attachment upload failed: " + st.errorText); return { settled: Boolean(lastRes.settled), stalled, state: st };
  }
  async function tryDropzoneAndPaste(fileIdx, fp, expectedSoFar, baselineCount) {
    if (!ENABLE_DROPZONE_UPLOAD) return { ok: false, info: { skipped: "disabled" } };
    let fileSize = 0; try { fileSize = fs.statSync(fp).size; } catch (e) { return { ok: false, info: { skipped: "stat_error:" + String(e) } }; } if (fileSize > DROPZONE_MAX_BYTES) return { ok: false, info: { skipped: "oversize", size: fileSize } };
    const b64Full = fs.readFileSync(fp).toString("base64"), displayName = path.basename(String(fp)), ext = path.extname(displayName).toLowerCase(), mimeType = ({ ".txt": "text/plain", ".md": "text/markdown", ".json": "application/json", ".py": "text/x-python", ".js": "application/javascript", ".ts": "text/plain", ".csv": "text/csv", ".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp" })[ext] || "text/plain";
    const uploadKey = uploadKeyPrefix + fileIdx + "_" + displayName, probeOnce = () => page.evaluate(({ p, e, n }) => window.__agyDom.probeUpload({ previewSelectors: p, errorSelectors: e, expectedNames: n }), { p: UPLOAD_PREVIEW_SELECTORS, e: UPLOAD_ERROR_SELECTORS, n: expectedSoFar }), preSt = await probeOnce(), effBaseline = Math.max(baselineCount, Number((preSt && preSt.count) || 0)), dzCall = (op, extra) => page.evaluate(({ a }) => window.__agyDom.dropzoneUpload(a), { a: { op, key: uploadKey, name: displayName, mime: mimeType, ...extra } });
    const pollDz = async (budgetMs) => { const dl = Date.now() + budgetMs; let lastSt = {}; while (Date.now() <= dl) { const st = await probeOnce(); if (st && typeof st === "object") { lastSt = st; if (st.authError) throw new Error("AUTH_ERROR:" + st.authError); if (st.errorText) throw new Error("UPLOAD_ERROR:Gemini attachment upload failed: " + st.errorText); if (Number(st.count || 0) > effBaseline && Number(st.visSpins || 0) === 0) return { settled: true, state: st }; } await page.waitForTimeout(150); } return { settled: false, state: lastSt }; };
    try { for (let off = 0; off === 0 || off < b64Full.length; off += DROPZONE_CHUNK_B64_CHARS) await dzCall("appendChunk", { chunk: b64Full.slice(off, off + DROPZONE_CHUNK_B64_CHARS), reset: off === 0 }); for (const [meth, bud] of [["dispatchDrop", 2000], ["dispatchPaste", 1500]]) { const r = await dzCall(meth, {}); if (r && r.ok) { const s = await pollDz(bud); if (s.settled) return { ok: true, state: s.state }; } } return { ok: false, info: { skipped: "no_chip" } }; } finally { await dzCall("clearCache", {}).catch(() => {}); }
  }
  const throwChipTimeout = (probe, res, fileLabel, batchMode) => { const diag = [`path=${res.state.urlPath || "/"}`, `accept=${JSON.stringify((probe && probe.selectedAccept) || "")}`, `multiple=${batchMode ? "true" : Boolean(probe && probe.selectedMultiple)}`, `file_index=${fileLabel}`, `candidates=${(probe && probe.count) || 0}`, `menu_clicked=${menuClicked}`, `preview_count=${res.state.count || 0}`, `spinner_count=${res.state.visSpins || 0}`]; if (debugUpload && res.state.errorText) diag.push(`alert=${JSON.stringify(res.state.errorText)}`); throw new Error(`UPLOAD_ERROR:${res.stalled ? "upload_stall: " : ""}Timed out waiting for uploader-file-preview chip to settle (${diag.join(", ")}). The task was not submitted.`); };
  const allExpected = filePaths.map((p) => path.basename(String(p))); let settledCount = 0, firstProbe = null, firstHandledByDz = false;
  try {
    firstProbe = await ensureUploadInput();
  } catch (errFirst) { const msgFirst = String(errFirst && errFirst.message ? errFirst.message : errFirst); if (!msgFirst.startsWith(mountErrPrefix)) throw errFirst; const dz0 = await tryDropzoneAndPaste(0, filePaths[0], allExpected.slice(0, 1), 0); if (!dz0.ok) throw new Error(msgFirst + " [dropzone=" + JSON.stringify(dz0.info || {}) + "]"); settledCount = Number((dz0.state && dz0.state.count) || 1); firstHandledByDz = true; }
  const budgetMs = Math.max(5, Number(uploadTimeoutS) || 30) * 1000;
  try {
    if (filePaths.length > 1 && firstProbe && firstProbe.selectedMultiple) { await page.setInputFiles('input[type="file"][data-agy-idx="0"]', filePaths); await page.keyboard.press("Escape").catch(() => {}); const res = await waitUploadChipSettle(allExpected, allExpected.length, Date.now() + budgetMs); if (!res.settled) throwChipTimeout(firstProbe, res, `batch/${filePaths.length}`, true); return; }
    for (let fileIdx = firstHandledByDz ? 1 : 0; fileIdx < filePaths.length; fileIdx += 1) {
      const expectedSoFar = allExpected.slice(0, fileIdx + 1); let probeInp = (fileIdx === 0 && firstProbe) ? firstProbe : null;
      if (!probeInp) { try { probeInp = await ensureUploadInput(); } catch (errStep) { const msgStep = String(errStep && errStep.message ? errStep.message : errStep); if (!msgStep.startsWith(mountErrPrefix)) throw errStep; const dzStep = await tryDropzoneAndPaste(fileIdx, filePaths[fileIdx], expectedSoFar, settledCount); if (!dzStep.ok) throw new Error(msgStep + " [dropzone=" + JSON.stringify(dzStep.info || {}) + "]"); settledCount = Number((dzStep.state && dzStep.state.count) || Math.max(settledCount + 1, fileIdx + 1)); continue; } }
      await page.setInputFiles('input[type="file"][data-agy-idx="0"]', [filePaths[fileIdx]]); await page.keyboard.press("Escape").catch(() => {});
      const targetCount = Math.max(settledCount + 1, fileIdx + 1), res = await waitUploadChipSettle(expectedSoFar, targetCount, Date.now() + budgetMs); if (!res.settled) throwChipTimeout(probeInp, res, `${fileIdx + 1}/${filePaths.length}`, false); settledCount = Number(res.state.count || targetCount);
    }
  } finally { await page.evaluate(() => { try { const h = document.getElementById("__agy_detached_upload_host"); if (h) h.remove(); delete window.__agyCapturedFileInput; } catch (_e) {} }).catch(() => {}); }
}
async function ensureChatSurfaceGuard(page) {
  const tDom0 = Date.now();
  const hadDom = await page.evaluate(() => Boolean(window.__agyDom && window.__agyDom.__v === 5)).catch(() => false);
  const domOk = hadDom ? true : await ensureAgyDom(page);
  const domReadyMs = Math.max(0, Date.now() - tDom0);
  const rendererStalled = Boolean(!domOk || domReadyMs >= 5000);
  const t0 = Date.now();
  const probe = () => page.evaluate(() => (window.__agyDom && window.__agyDom.probeSurfaceGuard) ? window.__agyDom.probeSurfaceGuard() : null).catch(() => null);
  let st = await probe();
  if (!st || typeof st !== "object") return { requested_surface: "chat", initial_surface: "unknown", active_surface: "unknown", ok: true, action: "proceed", error_code: "", recovered: false, guard_overhead_ms: Math.max(0, Date.now() - t0), dom_ready_ms: domReadyMs, dom_reinjected: !hadDom, renderer_stalled: rendererStalled };
  const initS = String(st.active_surface || "unknown").toLowerCase();
  let recovered = false;
  const mkSg = (ok, action, code, activeS) => ({ requested_surface: "chat", initial_surface: initS, active_surface: String(activeS || "unknown").toLowerCase(), ok: Boolean(ok), action: String(action || "proceed"), error_code: String(code || ""), recovered: Boolean(recovered), guard_overhead_ms: Math.max(0, Date.now() - t0), dom_ready_ms: domReadyMs, dom_reinjected: !hadDom, renderer_stalled: rendererStalled });
  const failSg = (prefix, msg, code, activeS) => { const e = new Error(prefix + msg); e.surfaceGuard = mkSg(false, "abort", code, activeS); throw e; };
  if (st.auth_error) failSg("AUTH_ERROR:", st.auth_error, "AUTH_OR_CHECKPOINT_REQUIRED", st.active_surface);
  if (st.human_checkpoint) failSg("CHECKPOINT_REQUIRED:", "Blocked before submit due to human approval or checkout dialog.", "AUTH_OR_CHECKPOINT_REQUIRED", st.active_surface);
  if (st.active_surface === "task" && st.has_chat_toggle) {
    const clicked = await page.evaluate(() => (window.__agyDom && window.__agyDom.clickChatSurface) ? window.__agyDom.clickChatSurface() : false).catch(() => false);
    if (clicked) {
      const swDl = Date.now() + 1200;
      while (Date.now() < swDl) {
        await page.waitForTimeout(150);
        const nextSt = await probe();
        if (nextSt && typeof nextSt === "object") {
          st = nextSt;
          if (st.active_surface === "chat" || st.active_surface === "none") { recovered = true; break; }
        }
      }
    }
  }
  if (st.auth_error) failSg("AUTH_ERROR:", st.auth_error, "AUTH_OR_CHECKPOINT_REQUIRED", st.active_surface);
  if (st.human_checkpoint) failSg("CHECKPOINT_REQUIRED:", "Blocked before submit due to human approval or checkout dialog.", "AUTH_OR_CHECKPOINT_REQUIRED", st.active_surface);
  if (st.active_surface === "task" || st.active_surface === "unknown") failSg("SURFACE_MISMATCH:", "Composer remained on " + st.active_surface + " surface; refusing to submit a Chat request into Task.", "SURFACE_MISMATCH", st.active_surface);
  if (st.has_limit_banner || (st.composer_disabled && (st.has_upgrade_cta || st.has_usage_cta))) failSg("TASK_QUOTA_EXHAUSTED:", (st.limit_banner_text || "Gemini usage limit banner active; refusing silent fallback or retry."), "TASK_QUOTA_EXHAUSTED", st.active_surface);
  return mkSg(true, "proceed", "", st.active_surface);
}
async function activateSkillInComposer(page, skillName) {
  const clean = String(skillName || "").trim().replace(/^[@/]+/, "");
  if (!clean) return { ok: true, skipped: true };
  await ensureAgyDom(page);
  const clearAndFocus = () => page.evaluate(({ selectors }) => {
    for (const s of ["rich-textarea .ql-editor", ".ql-editor"].concat(selectors || [])) {
      const el = document.querySelector(s);
      if (el) { el.focus(); if (el.tagName && el.tagName.toLowerCase() === "textarea") el.value = ""; else el.textContent = ""; return true; }
    }
    return false;
  }, { selectors: EDITOR_SELECTORS }).catch(() => false);
  let lastRes = { ok: false, reason: "skill_not_found", seen: [] };
  for (const prefix of ["@", "/"]) {
    if (!(await clearAndFocus())) throw new Error("SKILL_NOT_FOUND:Could not focus Gemini composer to invoke skill " + prefix + clean);
    if (page.keyboard && typeof page.keyboard.type === "function") await page.keyboard.type(prefix + clean, { delay: 20 });
    else await page.evaluate(({ selectors, txt }) => window.__agyDom.pasteText({ selectors, text: txt, fallback: true }), { selectors: EDITOR_SELECTORS, txt: prefix + clean });
    const dl = Date.now() + 2000;
    while (Date.now() < dl) {
      lastRes = await page.evaluate(({ nm }) => (window.__agyDom && window.__agyDom.selectSkillSlash) ? window.__agyDom.selectSkillSlash({ skillName: nm }) : { ok: false, reason: "missing_helper", seen: [] }, { nm: clean }).catch(() => ({ ok: false, reason: "eval_error", seen: [] }));
      if (lastRes && lastRes.ok) { await page.waitForTimeout(250); return lastRes; }
      await page.waitForTimeout(150);
    }
    await page.keyboard.press("Escape").catch(() => {});
  }
  await clearAndFocus();
  throw new Error("SKILL_NOT_FOUND:Gemini Web Skill @" + clean + " (or /" + clean + ") was not found in autocomplete (seen=" + JSON.stringify((lastRes && lastRes.seen) || []) + "). Install it manually in gemini.google.com/customize/skills on the active Google profile first.");
}
async function appendCitedSourcesIfNeeded(page, resultMd, minIndex, toolMode) {
  if (String(toolMode || "").toLowerCase() !== "deep_research") return resultMd;
  if (!resultMd || /(?:^|\n)##\s+Cited Sources\b/i.test(resultMd)) return resultMd;
  await ensureAgyDom(page);
  const sources = await page.evaluate(({ idx }) => (window.__agyDom && window.__agyDom.extractCitedSources) ? window.__agyDom.extractCitedSources({ minIndex: idx }) : [], { idx: minIndex }).catch(() => []);
  if (!Array.isArray(sources) || !sources.length) return resultMd;
  const lines = sources.map((s) => "- [" + String(s.title || s.url || "").replace(/[\[\]]/g, "") + "](" + String(s.url || "") + ")");
  return resultMd.trimEnd() + "\n\n## Cited Sources\n" + lines.join("\n") + "\n";
}
async function saveCanvasArtifactIfNeeded(page, outDir, toolMode) {
  if (String(toolMode || "").toLowerCase() !== "canvas" || !outDir) return [];
  await ensureAgyDom(page);
  let art = await page.evaluate(() => (window.__agyDom && window.__agyDom.extractCanvasArtifact) ? window.__agyDom.extractCanvasArtifact({ maxBytes: 524288 }) : { found: false }).catch(() => ({ found: false }));
  if (!art || !art.found || !art.content) {
    const toggled = await page.evaluate(() => {
      const chips = Array.from(document.querySelectorAll("immersive-entry-chip, inline-preview"));
      const chip = chips.length ? chips[chips.length - 1] : null;
      if (!chip) return false;
      const btn = Array.from(chip.querySelectorAll("button")).find((b) => /^code$/i.test((b.innerText || "").trim()));
      if (btn) { btn.click(); return true; }
      return false;
    }).catch(() => false);
    if (toggled) {
      await page.waitForFunction(() => Boolean((window.monaco && window.monaco.editor && window.monaco.editor.getModels && window.monaco.editor.getModels().length) || document.querySelector(".xap-monaco-container .view-line, xap-code-editor .view-line, immersive-entry-chip pre")), {}, { timeout: 2500, polling: 100 }).catch(() => {});
      art = await page.evaluate(() => (window.__agyDom && window.__agyDom.extractCanvasArtifact) ? window.__agyDom.extractCanvasArtifact({ maxBytes: 524288 }) : { found: false }).catch(() => ({ found: false }));
    }
  }
  if (!art || !art.found || !art.content) return [];
  const allowedExts = new Set([".html", ".svg", ".tsx", ".ts", ".jsx", ".js", ".py", ".css", ".json", ".md", ".txt"]);
  const ext = allowedExts.has(String(art.ext || "").toLowerCase()) ? String(art.ext).toLowerCase() : ".txt";
  fs.mkdirSync(outDir, { recursive: true });
  const dest = path.join(outDir, "canvas_artifact" + ext);
  const buf = Buffer.from(String(art.content), "utf8");
  fs.writeFileSync(dest, buf.length > 524288 ? buf.subarray(0, 524288) : buf);
  return fs.existsSync(dest) && fs.statSync(dest).size > 0 ? [dest] : [];
}
async function insertAndSend(page, text, skillName = "") {
  page.__agyLastSurfaceGuard = await ensureChatSurfaceGuard(page);
  const hasSkill = Boolean(String(skillName || "").trim());
  if (hasSkill) await activateSkillInComposer(page, skillName);
  const canary = "<!-- AGY_EOF_" + Math.random().toString(16).slice(2, 10) + Date.now().toString(16).slice(-4) + " -->", payload = text ? (String(text).trimEnd().endsWith(canary) ? String(text) : String(text) + "\n\n" + canary) : canary;
  const insRes = await page.evaluate(({ selectors, txt, append }) => window.__agyDom.pasteText({ selectors, text: txt, fallback: true, append }), { selectors: EDITOR_SELECTORS, txt: payload, append: hasSkill });
  if (!insRes || !insRes.ok || !String(insRes.text || "").trimEnd().endsWith(canary)) {
    if (!hasSkill) await page.evaluate(({ selectors }) => { for (const s of ["rich-textarea .ql-editor", ".ql-editor"].concat(selectors || [])) { const el = document.querySelector(s); if (el) { el.focus(); if (el.tagName && el.tagName.toLowerCase() === "textarea") el.value = ""; else el.textContent = ""; break; } } }, { selectors: EDITOR_SELECTORS }).catch(() => {});
    const insPayload = hasSkill ? ("\n" + payload) : payload;
    const encoder = new TextEncoder(); let chunk = "", chunkBytes = 0; for (const ch of insPayload) { const cb = encoder.encode(ch).length; if (chunk && chunkBytes + cb > 16384) { await page.keyboard.insertText(chunk); chunk = ch; chunkBytes = cb; } else { chunk += ch; chunkBytes += cb; } } if (chunk) await page.keyboard.insertText(chunk);
    const readBack = await page.evaluate(({ selectors }) => { for (const s of ["rich-textarea .ql-editor", ".ql-editor"].concat(selectors || [])) { const el = document.querySelector(s); if (el) return (el.tagName && el.tagName.toLowerCase() === "textarea") ? (el.value || "") : (el.innerText !== undefined ? el.innerText : (el.textContent || "")); } return ""; }, { selectors: EDITOR_SELECTORS });
    if (!String(readBack || "").trimEnd().endsWith(canary)) throw new Error("Prompt injection truncated or missing EOF canary (" + canary + "); refusing to click Send.");
  }
  await page.waitForFunction(() => Boolean(window.__agyDom && window.__agyDom.findSendButton()), {}, { timeout: 800, polling: 30 }).catch(() => {});
  const initialCount = await page.evaluate(() => document.querySelectorAll('model-response, [data-test-id="model-response"]').length); await page.evaluate(({ selectors }) => window.__agyDom.tagBaselineTurns({ selectors }), { selectors: RESPONSE_SELECTORS }).catch(() => {});
  if (!(await page.evaluate(() => window.__agyDom.send())) && (await page.evaluate(() => window.__agyDom.canDispatchEnter()))) await page.keyboard.press("Enter");
  return initialCount;
}
async function saveGeneratedAssets(page, minIndex, outDir) {
  if (!outDir) return []; await ensureAgyDom(page); const imgs = await page.evaluate(({ idx }) => window.__agyDom.collectAssets({ minIndex: idx }), { idx: minIndex }); if (!imgs || !imgs.length) return []; fs.mkdirSync(outDir, { recursive: true });
  const saved = [], writeB64 = (dest, b64) => { fs.writeFileSync(dest, Buffer.from(b64, "base64")); return fs.existsSync(dest) && fs.statSync(dest).size > 200; };
  for (let i = 0; i < imgs.length; i += 1) {
    const item = imgs[i], dest = path.join(outDir, `gemini_asset_${String(i + 1).padStart(2, "0")}${item.src.startsWith("data:image/jpeg") ? ".jpg" : (item.src.startsWith("data:image/webp") ? ".webp" : ".png")}`);
    try {
      if (item.src.startsWith("data:image/")) { fs.writeFileSync(dest, Buffer.from(item.src.split(",")[1] || "", "base64")); saved.push(dest); continue; }
      let fetched = false;
      if (!item.src.startsWith("blob:")) try { const resp = await page.fetch(item.src, { saveAs: dest, timeout: 25000 }); if (resp && resp.ok && fs.existsSync(dest) && fs.statSync(dest).size > 200) { saved.push(dest); fetched = true; } } catch (_e) {}
      if (!fetched && item.src.startsWith("blob:")) try { const cUrl = await page.evaluate(({ imgUrl }) => { const im = Array.from(document.querySelectorAll('model-response img, [data-test-id="model-response"] img')).find((x) => (x.currentSrc || x.src || "") === imgUrl); if (!im || !im.naturalWidth || !im.naturalHeight) return ""; const c = document.createElement("canvas"); c.width = im.naturalWidth; c.height = im.naturalHeight; c.getContext("2d").drawImage(im, 0, 0); return c.toDataURL("image/png"); }, { imgUrl: item.src }); if (cUrl && cUrl.includes(",") && writeB64(dest, cUrl.split(",")[1])) { saved.push(dest); fetched = true; } } catch (_eC) {}
      if (!fetched && i === 0) try { if (await page.evaluate(() => Boolean(document.querySelector('model-response button[aria-label="Download full size image"], [data-test-id="model-response"] button[aria-label="Download full size image"]')))) { const dlP = page.waitForEvent("download", { timeout: 20000 }); await page.click('model-response button[aria-label="Download full size image"], [data-test-id="model-response"] button[aria-label="Download full size image"]', { label: "Download full size generated image" }); await (await dlP).saveAs(dest); if (fs.existsSync(dest) && fs.statSync(dest).size > 200) { saved.push(dest); fetched = true; } } } catch (_eD) {}
      if (!fetched) { const dataUrl = await page.evaluate(async ({ imgUrl }) => { try { const r = await fetch(imgUrl, imgUrl.startsWith("blob:") ? {} : { credentials: "include" }); if (!r.ok) return ""; const blob = await r.blob(); return await new Promise((resolve) => { const fr = new FileReader(); fr.onloadend = () => resolve(typeof fr.result === "string" ? fr.result : ""); fr.readAsDataURL(blob); }); } catch (_e) { return ""; } }, { imgUrl: item.src }); if (dataUrl && dataUrl.includes(",") && writeB64(dest, dataUrl.split(",")[1])) saved.push(dest); }
    } catch (_err) {}
  }
  return saved;
}
async function waitResponseEventDriven(page, initialCount, tid, deadline, firstTokenDeadline, hasFallback, toolMode, timeoutS = 240, enableGrace = true) {
  await page.evaluate(({ minIdx, tid: taskId, firstTokRemainingMs, canFallback, tMode, settleJsSrc, domJsSrc, findTurnJsSrc, softErrPhrases, alertErrPhrases }) => {
    if (window.__agyWaitState && typeof window.__agyWaitState.cleanup === "function") window.__agyWaitState.cleanup();
    const settleMod = eval("(" + settleJsSrc + ")")(), domMod = eval("(" + domJsSrc + ")")(), findTurnFn = eval("(" + findTurnJsSrc + ")");
    const tracker = settleMod.createStreamSettleTracker({ baselineCount: minIdx, minStableHits: 3, minStableSpanMs: 2000 }), headerRe = new RegExp("(?:^|\\n)(?:#\\s*)?Result:\\s*" + taskId.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "(?:\\s|\\n|$)"), firstTokElapsedDeadline = Date.now() + Math.max(5000, firstTokRemainingMs);
    const state = { result: null, notify: null, lastSig: "", lastLen: 0, lastImgCnt: 0, lastGrowthAt: 0, graceEntered: false, graceStopGoneAt: 0, lastChangedAt: Date.now(), lastProbe: {}, debounceTimer: null, heartbeat: null, obs: null, obsRoot: null, sample: null, cleanup: () => { if (state.debounceTimer) clearTimeout(state.debounceTimer); if (state.heartbeat) clearInterval(state.heartbeat); if (state.obs) state.obs.disconnect(); state.debounceTimer = state.heartbeat = state.obs = state.obsRoot = null; } };
    const sample = () => {
      const nodes = document.querySelectorAll('model-response, [data-test-id="model-response"]'), stopActive = Boolean(domMod.isStopActive()), activeTurn = findTurnFn({ selectors: ["model-response", '[data-test-id="model-response"]'] }), hasTaggedTurn = Boolean(activeTurn && activeTurn.found && activeTurn.mode !== "no_baseline"), latest = hasTaggedTurn ? nodes[activeTurn.index] : (nodes.length > minIdx ? nodes[nodes.length - 1] : null), activeIdx = latest ? (hasTaggedTurn ? activeTurn.index : (nodes.length - 1)) : -1, effCount = latest ? Math.max(nodes.length, minIdx + 1) : nodes.length, _spinScope = latest || document.querySelector('chat-window, [data-test-id="chat-container"], .conversation-container, infinite-scroller, main') || document, hasSpinner = Array.from(_spinScope.querySelectorAll('[role="progressbar"], .loading-indicator, mat-spinner, [data-test-id*="research-progress"], mat-progress-bar')).some((sp) => { if (sp.closest && sp.closest('uploader-file-preview, nav, header, bard-sidenav, mat-sidenav, [role="navigation"], [role="banner"], .sidenav-with-history-container')) return false; const r = sp.getBoundingClientRect(), s = getComputedStyle(sp); return r.width > 0 && r.height > 0 && s.display !== "none" && s.visibility !== "hidden"; });
      let err = false, len = 0, imgCnt = 0, svgCnt = 0, sig = "", unclosedFence = false, hasHeader = false, hasActions = false;
      if (latest) {
        const text = settleMod.extractCleanResponseText(latest), t = (latest.innerText || latest.textContent || "").trim(), low = t.toLowerCase(), cleanLow = text.trim().toLowerCase(); len = text.length; unclosedFence = settleMod.hasUnclosedCodeFence(text); imgCnt = Array.from(latest.querySelectorAll("img")).filter((im) => (im.naturalWidth || 0) >= 150).length; svgCnt = Array.from(latest.querySelectorAll("svg[viewBox]")).filter((sv) => !sv.closest("button, mat-icon, model-thoughts, .thoughts-container")).length; sig = len + ":" + imgCnt + ":" + svgCnt + ":" + text.slice(0, 64) + ":" + text.slice(-80); hasHeader = text.includes("# Result: " + taskId) || headerRe.test(text);
        hasActions = Array.from(latest.querySelectorAll('button[aria-label*="Copy" i], button[aria-label*="\u590d\u5236"], button[data-test-id="copy-button"], message-actions button, .response-footer button')).some((b) => { const r = b.getBoundingClientRect(), s = getComputedStyle(b); return r.width > 0 && r.height > 0 && s.display !== "none" && s.visibility !== "hidden"; });
        const isSoft = (s) => s.length > 0 && s.length < 280 && (softErrPhrases.some((p) => s.includes(p)) || s.includes("something went wrong"));
        if (isSoft(cleanLow) || isSoft(low)) err = true;
      }
      for (const a of document.querySelectorAll('[role="alert"], .error-message')) { const r = a.getBoundingClientRect(), at = (a.innerText || "").trim().toLowerCase(); if (r.width > 0 && at.length > 0 && at.length < 280 && alertErrPhrases.some((p) => at.includes(p))) err = true; }
      return { count: effCount, activeIdx, stopActive, err, len, imgCnt, svgCnt, sig, unclosedFence, hasHeader, hasSpinner, hasActions };
    };
    state.sample = sample; const finish = (p) => { if (state.result) return; state.result = p; state.cleanup(); if (typeof state.notify === "function") { const cb = state.notify; state.notify = null; cb(p); } };
    const attachObs = () => { if (state.obs) state.obs.disconnect(); if (!state.obsRoot || !state.obsRoot.isConnected) state.obsRoot = document.querySelector(".conversation-container, infinite-scroller, main") || document.body; if (state.obsRoot) { state.obs = new MutationObserver(schedule); state.obs.observe(state.obsRoot, { childList: true, subtree: true, characterData: true, attributes: false }); } };
    const evaluateNow = () => {
      if (state.result) return; if (!state.obsRoot || !state.obsRoot.isConnected) attachObs();
      if (tMode === "deep_research" && window.__agyDom && typeof window.__agyDom.confirmResearchPlan === "function") {
        const dr = window.__agyDom.confirmResearchPlan();
        if (dr && dr.clicked) { state.lastChangedAt = Date.now(); return; }
      }
      const p = sample(); state.lastProbe = p; const now = Date.now();
      if (p.err) { finish({ status: "upstream_error", probe: p }); return; } if (p.sig !== state.lastSig) { state.lastSig = p.sig; state.lastChangedAt = now; }
      const quietMs = now - state.lastChangedAt, snap = tracker.update({ count: p.count, stopActive: p.stopActive, hasSpinner: p.hasSpinner, imgCnt: p.imgCnt, svgCnt: p.svgCnt, len: p.len, sig: p.sig, unclosedFence: p.unclosedFence, now, requireImg: tMode === "create_image" });
      state.lastLen = tracker.maxLen; state.lastImgCnt = tracker.maxImgCnt; state.lastGrowthAt = tracker.lastGrowthAt; state.graceEntered = tracker.graceEntered; state.graceStopGoneAt = tracker.graceStopGoneAt;
      if (canFallback && p.count <= minIdx && now >= firstTokElapsedDeadline) { finish({ status: "first_token_stall", probe: p }); return; }
      if (snap.settled) { finish({ status: "done", reason: p.hasActions ? "action_bar" : "stream_settle", quiescenceRecovered: false, possibleTruncation: Boolean(snap.possibleTruncation), stallRecovered: Number(snap.stallRecovered || 0), probe: p }); return; }
      if (p.count > minIdx && !p.hasSpinner && snap.hasContent && (p.hasHeader || p.len >= 80) && quietMs >= (p.hasHeader ? 5000 : 10000)) finish({ status: "done", reason: "quiescence", quiescenceRecovered: true, possibleTruncation: Boolean(tracker.possibleTruncation), stallRecovered: Number(tracker.stallRecovered || 0), probe: p });
    };
    const schedule = () => { if (!state.result) { if (state.debounceTimer) clearTimeout(state.debounceTimer); state.debounceTimer = setTimeout(evaluateNow, 100); } };
    attachObs(); state.heartbeat = setInterval(evaluateNow, 250); window.__agyWaitState = state; evaluateNow();
  }, { minIdx: initialCount, tid, firstTokRemainingMs: Math.max(1000, firstTokenDeadline - Date.now()), canFallback: hasFallback, tMode: toolMode, settleJsSrc: STREAM_SETTLE_JS_SRC, domJsSrc: COMPOSER_DOM_JS_SRC, findTurnJsSrc: FIND_ACTIVE_TURN_JS_SRC, softErrPhrases: SOFT_ERROR_PHRASES, alertErrPhrases: ALERT_ERROR_PHRASES });
  let graceCapMs = 0, graceEligible = false;
  if (enableGrace) {
    const envG = typeof process !== "undefined" && process.env && process.env.AGY_BRIDGE_STREAM_GRACE_SECONDS ? String(process.env.AGY_BRIDGE_STREAM_GRACE_SECONDS).trim() : ""; graceCapMs = Math.min(360, Math.max(120, timeoutS)) * 1000;
    if (envG && Number.isFinite(Number(envG)) && Number(envG) >= 0) graceCapMs = Math.min(720, Math.floor(Number(envG))) * 1000;
    const fg = typeof process !== "undefined" && process.env && process.env.AGY_BRIDGE_FORCE_STREAM_GRACE ? String(process.env.AGY_BRIDGE_FORCE_STREAM_GRACE).trim().toLowerCase() : ""; graceEligible = timeoutS >= 30 || ["1", "true", "yes", "on"].includes(fg); if (!graceEligible) graceCapMs = 0;
  }
  const hardDeadline = deadline + graceCapMs, streamIdleMs = 90000; let waitRes = null, effectiveDeadline = deadline;
  while (Date.now() < effectiveDeadline) {
    const sliceMs = Math.min(8000, enableGrace ? Math.max(50, effectiveDeadline - Date.now()) : Math.max(400, effectiveDeadline - Date.now())), step = await waitWindowSlice(page, "__agyWaitState", sliceMs, { status: "timeout", probe: {} });
    if (step && !step.pending) { waitRes = step; break; }
    if (enableGrace && Date.now() >= deadline && graceEligible && graceCapMs > 0 && Date.now() < hardDeadline) {
      const now = Date.now(), p = (step && step.probe) || {}, lg = Number((step && step.lastGrowthAt) || 0), hasContent = toolMode === "create_image" ? Number(p.imgCnt || 0) > 0 : Number(p.len || 0) > 0 || Number(p.imgCnt || 0) > 0, settling = Boolean(step && step.graceEntered) && (!step.graceStopGoneAt || now - step.graceStopGoneAt <= 15000);
      if (hasContent && lg > 0 && now - lg <= streamIdleMs && (Boolean((step && step.stopActive) || p.stopActive) || Boolean((step && step.hasSpinner) || p.hasSpinner) || settling || now - lg <= 15000)) effectiveDeadline = Math.min(hardDeadline, now + 8000);
    }
  }
  if (!waitRes) waitRes = await page.evaluate(() => { const s = window.__agyWaitState; if (s && s.result) return s.result; const p = s && typeof s.sample === "function" ? s.sample() : {}, quietMs = s ? Date.now() - s.lastChangedAt : 0; if (s && p.count > 0 && p.hasHeader && !p.stopActive && !p.hasSpinner && quietMs >= 3000) return { status: "done", reason: "deadline_header_quiescent", quiescenceRecovered: true, probe: p }; return { status: p.stopActive ? "mid_stream_timeout" : "timeout", probe: p }; }).catch(() => ({ status: "timeout", probe: {} }));
  await page.evaluate(() => { if (window.__agyWaitState && typeof window.__agyWaitState.cleanup === "function") window.__agyWaitState.cleanup(); window.__agyWaitState = null; }).catch(() => {}); return waitRes || { status: "timeout", probe: {} };
}
"""

def _build_ego_browser_relay_script(*, task_id: str, task_text: str, attachments: Sequence[str], assets_out_dir: str, gemini_url: str, candidates: List[str], thinking: str, timeout: int, tool_mode: str = "", skill_name: str = "", upload_timeout: float = 30.0, debug_upload: bool = False, upload_stall_fast_fail_s: Optional[float] = None) -> str:
    cfg_defs = "\n".join([
        'const fs = await import("node:fs"); const path = await import("node:path"); const RESULT_PREFIX = "AGY_RELAY_RESULT_JSON:";',
        f"const GEMINI_URL = {json.dumps(gemini_url)}, TASK_ID = {json.dumps(task_id)}, TASK_TEXT = {json.dumps(task_text)}, ATTACHMENTS = {json.dumps(list(attachments))}, ASSETS_OUT_DIR = {json.dumps(assets_out_dir)}, CANDIDATES = {json.dumps(candidates)}, THINKING = {json.dumps(thinking)}, TOOL_MODE = {json.dumps(tool_mode or '')}, SKILL_NAME = {json.dumps(skill_name or '')};",
        f"const TIMEOUT_S = {int(max(15, int(timeout)))}, UPLOAD_TIMEOUT_S = {float(max(5.0, float(upload_timeout)))}, UPLOAD_STALL_FAST_FAIL_S = {float(resolve_upload_stall_fast_fail_seconds(upload_stall_fast_fail_s))}, DEBUG_UPLOAD = {'true' if debug_upload else 'false'};",
        _build_ego_shared_js_defs(),
    ])
    runner = r"""
function isSoftErrResult(md, promptTxt = "") {
  const s = String(md || "").replace(/^\s{0,3}#{1,6}(?:\s+[^\n]*)?$/gm, "").replace(/^\s*>\s?/gm, "").trim();
  if (!(s.length > 0 && s.length < 280)) return false;
  const low = s.toLowerCase().replace(/\s+/g, " ");
  const hits = SOFT_ERROR_PHRASES.filter((p) => low.includes(p));
  if (!hits.length) return false;
  if (promptTxt) {
    const plow = String(promptTxt).toLowerCase().replace(/\s+/g, " ");
    if (hits.every((p) => plow.includes(p))) return false;
  }
  return true;
}
function emit(payload) { console.log(RESULT_PREFIX + JSON.stringify(payload)); }
const started = Date.now(); let task = null;
try {
  task = await taskSpace("agy-bridge relay " + TASK_ID); const tOpenEnd = Date.now(), page = task.page("p1"), tGotoStart = Date.now(); await gotoGemini(page, GEMINI_URL); const tGotoEnd = Date.now(), r0 = await waitReady(page, 45000), tReadyEnd = Date.now();
  if (!r0.ok) emit({ ok: false, auth_error: ["redirect:", "auth_gate:", "signin_required"].some((k) => r0.reason.includes(k)), error: r0.reason });
  else {
    let idx = 0, finalResult = null, lastErr = "", cachedState = null;
    while (idx < CANDIDATES.length) {
      if (idx > 0) { await gotoGemini(page, GEMINI_URL); const rNext = await waitReady(page, 45000); if (!rNext.ok) { emit({ ok: false, auth_error: ["redirect:", "auth_gate:", "signin_required"].some((k) => rNext.reason.includes(k)), error: rNext.reason }); finalResult = null; break; } cachedState = null; }
      const tModelStart = Date.now(), { pickedIdx, pickedName, skipped, pickerItemsSeen, modelSelectAttempts } = await selectModel(page, CANDIDATES.slice(idx), THINKING, cachedState), tModelEnd = Date.now();
      cachedState = { model: pickedName, thinking: THINKING }; const actualIdx = idx + pickedIdx, fallbackUsed = actualIdx > 0 || pickedName.toLowerCase() !== CANDIDATES[0].toLowerCase();
      if (TOOL_MODE) await enableToolMode(page, TOOL_MODE); const tUploadStart = Date.now(); if (ATTACHMENTS.length) await uploadAttachments(page, ATTACHMENTS, UPLOAD_TIMEOUT_S, DEBUG_UPLOAD, UPLOAD_STALL_FAST_FAIL_S, "ego_", "mount");
      const tUploadEnd = Date.now(), initialCount = await insertAndSend(page, TASK_TEXT, SKILL_NAME); await page.evaluate(({ minIdx, tid }) => ({ minIdx, tid }), { minIdx: initialCount, tid: TASK_ID }).catch(() => {});
      const tSendEnd = Date.now(), attemptStart = Date.now(), deadline = attemptStart + TIMEOUT_S * 1000, hasFallback = actualIdx + 1 < CANDIDATES.length, firstTokenLimitMs = (/xhigh/i.test(THINKING || "") || /neon/i.test(pickedName || CANDIDATES[0] || "")) ? Math.max(150000, Math.floor(TIMEOUT_S * 600)) : Math.min(60000, Math.floor(TIMEOUT_S * 450));
      const waitOut = await waitResponseEventDriven(page, initialCount, TASK_ID, deadline, attemptStart + firstTokenLimitMs, hasFallback, TOOL_MODE, TIMEOUT_S, true), tLlmEnd = Date.now();
      if (waitOut.status === "upstream_error" || waitOut.status === "first_token_stall") {
        if (waitOut.status === "first_token_stall") { await page.evaluate(({ domSrc }) => eval("(" + domSrc + ")")().clickStopButton(), { domSrc: COMPOSER_DOM_JS_SRC }); lastErr = "First-token stall on model " + pickedName + ", cascading to fallback"; } else lastErr = "Upstream Gemini error on model " + pickedName;
        idx = actualIdx + 1; continue;
      }
      if (waitOut.status === "mid_stream_timeout" || waitOut.status === "timeout") {
        let partialMd = "", chatUrl = ""; try { partialMd = await page.evaluate(({ fnSrc, selectors, minIdx }) => (eval("(" + fnSrc + ")")({ selectors, minIndex: minIdx }) || "").trim(), { fnSrc: EXTRACT_JS_SRC, selectors: RESPONSE_SELECTORS, minIdx: initialCount }); } catch (_e) {} try { chatUrl = await Promise.resolve(page.url()).catch(() => ""); } catch (_e) {}
        const errPrefix = waitOut.status === "mid_stream_timeout" ? `Timed out mid-stream while Gemini was still generating (${TASK_ID}). ` : (partialMd ? `Timed out before Gemini response settled (${TASK_ID}). ` : `Timed out waiting for Gemini response via ego-browser (${TASK_ID}). `);
        emit({ ok: false, auth_error: false, timeout_error: true, partial_md: partialMd, partial_chars: partialMd.length, chat_url: chatUrl, error: `${errPrefix}Retry with --timeout __RETRY_TIMEOUT_S__; chat_url=${chatUrl || "<unavailable>"}. If Web Gemini finished in Chrome, recover without rerunning via \`agy-bridge pull-doc --task-id ${TASK_ID} --latest --collect\` or Copy + \`agy-bridge submit --task-id ${TASK_ID} --clipboard && agy-bridge collect --task-id ${TASK_ID}\`.` }); finalResult = null; break;
      }
      const extractMinIdx = (waitOut.probe && typeof waitOut.probe.activeIdx === "number" && waitOut.probe.activeIdx >= 0) ? waitOut.probe.activeIdx : initialCount, tExtractStart = Date.now(), rawResultMd = await page.evaluate(({ fnSrc, selectors, minIdx }) => (eval("(" + fnSrc + ")")({ selectors, minIndex: minIdx }) || "").trim(), { fnSrc: EXTRACT_JS_SRC, selectors: RESPONSE_SELECTORS, minIdx: extractMinIdx }), resultMd = await appendCitedSourcesIfNeeded(page, rawResultMd, extractMinIdx, TOOL_MODE), imgAssets = await saveGeneratedAssets(page, extractMinIdx, ASSETS_OUT_DIR), canvasAssets = await saveCanvasArtifactIfNeeded(page, ASSETS_OUT_DIR, TOOL_MODE), savedAssets = imgAssets.concat(canvasAssets), tExtractEnd = Date.now();
      if (!resultMd && !savedAssets.length) { let chatUrl = ""; try { chatUrl = await Promise.resolve(page.url()).catch(() => ""); } catch (_e) {} emit({ ok: false, auth_error: false, timeout_error: true, partial_md: "", partial_chars: 0, chat_url: chatUrl, error: `Timed out waiting for Gemini response via ego-browser (${TASK_ID}). Retry with --timeout __RETRY_TIMEOUT_S__; chat_url=${chatUrl || "<unavailable>"}. Recover via \`agy-bridge pull-doc --task-id ${TASK_ID} --latest --collect\` or \`agy-bridge submit --task-id ${TASK_ID} --clipboard && agy-bridge collect --task-id ${TASK_ID}\`.` }); finalResult = null; break; }
      if (!savedAssets.length && isSoftErrResult(resultMd, TASK_TEXT)) { lastErr = "Upstream Gemini error on model " + pickedName; idx = actualIdx + 1; continue; }
      finalResult = { ok: true, result_md: resultMd || ("# Result: " + TASK_ID + "\n\nGenerated " + savedAssets.length + " visual asset(s).\n"), selected_model: pickedName, fallback_used: fallbackUsed, model_skipped: Boolean(skipped), wait_reason: String(waitOut.reason || ""), recovered_on_quiescence: Boolean(waitOut.quiescenceRecovered), possible_truncation: Boolean(waitOut.possibleTruncation), stall_recovered: Number(waitOut.stallRecovered || 0), latency_s: Math.round(((Date.now() - started) / 1000) * 1000) / 1000, timing_ms: { task_open_ms: tOpenEnd - started, goto_ms: tGotoEnd - tGotoStart, ready_ms: tReadyEnd - tGotoEnd, model_ms: tModelEnd - tModelStart, upload_ms: tUploadEnd - tUploadStart, send_ms: tSendEnd - tUploadEnd, llm_and_wait_ms: tLlmEnd - attemptStart, extract_ms: tExtractEnd - tExtractStart, total_ms: tExtractEnd - started }, saved_assets: savedAssets, chat_url: await page.url(), surface_guard: page.__agyLastSurfaceGuard || null };
      if (Array.isArray(pickerItemsSeen) && pickerItemsSeen.length) finalResult.picker_items_seen = pickerItemsSeen; if (typeof modelSelectAttempts === "number" && modelSelectAttempts > 0) finalResult.model_select_attempts = modelSelectAttempts; break;
    }
    if (finalResult !== null) emit(finalResult); else if (lastErr && idx >= CANDIDATES.length) emit({ ok: false, auth_error: false, error: lastErr });
  }
} catch (err) { const msg = String(err && err.message ? err.message : err); emit({ ok: false, auth_error: msg.startsWith("AUTH_ERROR:"), upload_error: msg.startsWith("UPLOAD_ERROR:"), error: msg.startsWith("AUTH_ERROR:") ? msg.slice(11) : (msg.startsWith("UPLOAD_ERROR:") ? msg.slice(13) : msg), ...(err && err.surfaceGuard ? { surface_guard: err.surfaceGuard } : {}) }); }
finally { if (task) { try { await task.finish({ keep: [] }); } catch (_e) {} } }
""".replace("__RETRY_TIMEOUT_S__", str(suggested_retry_timeout(timeout)))
    return cfg_defs + runner

def relay_via_ego_browser(task_id: str, task_text: str, *, snapshot_path: Optional[Path] = None, extra_attachments: Sequence[Path] = (), assets_out_dir: Optional[Path] = None, gemini_url: str = DEFAULT_GEMINI_URL, model: str = "4 Neon", thinking: str = "XHigh", timeout: int = 240, tool_mode: str = "", skill_name: str = "", upload_timeout: float = 30.0, debug_upload: bool = False, upload_stall_fast_fail_s: Optional[float] = None, bridge_root: Optional[Union[str, Path]] = None) -> Dict[str, Any]:
    _preflight_web_circuit_and_proxy(bridge_root=bridge_root)
    if (ego_bin := _resolve_ego_browser_bin()) is None:
        raise WebRelayError("ego-browser binary is not installed or executable; check PATH or AGY_BRIDGE_EGO_BROWSER")
    target_url = (gemini_url or "").strip() or DEFAULT_GEMINI_URL
    with _stage_relay_attachments("agy_ego_upload_", snapshot_path, extra_attachments) as (specs, attach_chars):
        candidates = _build_harness_model_candidates(model)
        sc_kw = {"task_id": task_id, "task_text": task_text, "attachments": [str(s["upload_path"]) for s in specs], "assets_out_dir": str(Path(assets_out_dir).expanduser().resolve()) if assets_out_dir is not None else "", "gemini_url": target_url, "candidates": candidates, "thinking": thinking, "timeout": timeout, "tool_mode": tool_mode, "skill_name": skill_name, "upload_timeout": upload_timeout, "debug_upload": debug_upload, **({"upload_stall_fast_fail_s": upload_stall_fast_fail_s} if upload_stall_fast_fail_s is not None else {})}
        sub_to = max(90, int(timeout) * max(2, len(candidates)) + int(_eff_grace_cap(timeout)) + 60)
        ego_env, _ = network_profile.build_worker_subprocess_env(route="gemini")
        out, parsed = _run_subprocess_relay("ego-browser", [str(ego_bin), "nodejs"], lambda: _build_ego_browser_relay_script(**sc_kw), sub_to, ego_env, task_id, task_text, attach_chars, model, target_url, timeout, scan_stderr=True, bridge_root=bridge_root)
        if _web_circuit_breaker_path(bridge_root).is_file():
            with contextlib.suppress(Exception):
                reset_web_circuit_breaker(bridge_root)
        out.update({"model_skipped": bool(parsed.get("model_skipped", False)), "wait_reason": str(parsed.get("wait_reason") or ""), "recovered_on_quiescence": bool(parsed.get("recovered_on_quiescence", False)), "chat_url": str(parsed.get("chat_url") or "")})
        if isinstance(parsed.get("timing_ms"), dict):
            out["timing_ms"] = parsed["timing_ms"]
        return out
