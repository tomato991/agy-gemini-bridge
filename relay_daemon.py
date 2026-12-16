#!/usr/bin/env python3
"""Persistent Warm Ego Lite Tab Pool daemon and UDS IPC client for agy-gemini-bridge."""

from __future__ import annotations

import argparse, contextlib, json, os, queue, signal, socket, subprocess, sys, tempfile, threading, time, weakref
try:
    import fcntl  # type: ignore[import-not-found]
except ImportError:
    fcntl = None  # type: ignore[assignment]
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Union

_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

import _bridge_util  # noqa: E402
import network_profile  # noqa: E402
import web_relay  # noqa: E402
from _bridge_util import _pid_alive, _utc_now_iso, make_atomic_text_writer as _make_atomic_text_writer, uuid4_hex  # noqa: E402
from web_relay import STREAM_SETTLE_TRACKER_JS, StreamSettleTracker  # noqa: E402

DAEMON_VERSION = "3.5.0"
TASK_SPACE_NAME = "agy-bridge-warm-pool"
DEFAULT_RUNTIME_DIR = Path("~/.local/share/agy-gemini-bridge")
DEFAULT_RELAY_SOCK = DEFAULT_RUNTIME_DIR / "relay.sock"
DEFAULT_POOL_SIZE, MIN_POOL_SIZE, MAX_POOL_SIZE = 2, 1, 8
DEFAULT_IDLE_TTL_SECONDS, MIN_IDLE_TTL_SECONDS, MAX_IDLE_TTL_SECONDS = 1800.0, 0.0, 86400.0
DEFAULT_START_TIMEOUT_SECONDS, DEFAULT_IPC_TIMEOUT_SECONDS = 35.0, 10.0
STREAM_READER_LIMIT_BYTES = web_relay.STREAM_READER_LIMIT_BYTES
MAX_IPC_LINE_BYTES = 16 * 1024 * 1024

NEW_CHAT_SELECTORS = (
    'gem-nav-list-item[data-test-id="new-chat-button"] a', '[data-test-id="new-chat-button"] a[href]', 'a[aria-label*="New chat" i][href*="/app"]',
    'a[data-test-id="side-nav-sparkle-button"]', 'side-nav-action-button[data-test-id="new-chat-button"] button', 'button[data-test-id="expanded-new-chat-button"]',
    '[data-test-id="start-new-conversation-button"]', 'button[aria-label*="New chat" i]', 'a[aria-label*="New chat" i]',
    'button[aria-label*="新对话"]', 'a[aria-label*="新对话"]', '[data-test-id="new-chat-button"]',
)

_atomic_write_text = _make_atomic_text_writer(0o600, fsync=True)
_SOCK_LEFTOVERS: "weakref.WeakKeyDictionary[Any, bytearray]" = weakref.WeakKeyDictionary()
_FALLBACK_LEFTOVERS: Dict[int, bytearray] = {}

class RelayDaemonError(web_relay.WebRelayError):
    """Base error raised by warm relay daemon operations."""
    def __init__(self, message: str, *, error_code: str = "RELAY_ERROR", payload: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.payload = dict(payload) if isinstance(payload, dict) else {}

class RelayDaemonAuthError(RelayDaemonError, web_relay.WebRelayAuthError):
    """Fail-closed authentication or anti-bot error from a warm pool tab."""
    def __init__(self, message: str, *, payload: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message, error_code="AUTH_ERROR", payload=payload)

class RelayDaemonUploadError(RelayDaemonError, web_relay.WebRelayUploadError):
    """Fail-closed attachment upload error raised before prompt submission."""
    def __init__(self, message: str, *, payload: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message, error_code="UPLOAD_ERROR", payload=payload)

class RelayDaemonTimeoutError(RelayDaemonError, web_relay.WebRelayTimeoutError):
    """Timeout error raised by warm pool relay, preserving partial Markdown and chat_url."""
    def __init__(self, message: str, *, partial_md: str = "", partial_chars: Optional[int] = None, chat_url: str = "", timeout_s: Optional[int] = None, task_id: str = "", payload: Optional[Dict[str, Any]] = None) -> None:
        RelayDaemonError.__init__(self, message, error_code="TIMEOUT_ERROR", payload=payload)
        self.partial_md = str(partial_md or "")
        self.partial_chars = int(partial_chars) if partial_chars is not None else len(self.partial_md)
        self.chat_url, self.timeout_s, self.task_id = str(chat_url or ""), (int(timeout_s) if timeout_s is not None else None), str(task_id or "")

def resolve_socket_path(sock_path: Optional[Union[str, Path]] = None) -> Path: return (Path(raw) if (raw := (str(sock_path).strip() if sock_path is not None else "") or os.environ.get("AGY_BRIDGE_RELAY_SOCK", "").strip()) else DEFAULT_RELAY_SOCK).expanduser().resolve()
def resolve_pid_path(sock_path: Optional[Union[str, Path]] = None) -> Path: return Path(ep).expanduser().resolve() if sock_path is None and (ep := os.environ.get("AGY_BRIDGE_RELAY_PID", "").strip()) else resolve_socket_path(sock_path).with_suffix(".pid")
def resolve_log_path(sock_path: Optional[Union[str, Path]] = None) -> Path: return resolve_socket_path(sock_path).with_suffix(".log")

def _resolve_bounded_num(val: Optional[float], env_var: str, default: float, min_v: float, max_v: float, cast: Any, label: str) -> Any:
    raw: Any = val
    if raw is None:
        if ev := os.environ.get(env_var, "").strip():
            try:
                raw = cast(ev)
            except ValueError as exc:
                raise RelayDaemonError(f"Invalid {env_var}: {ev!r}") from exc
        else:
            raw = default
    out = cast(raw)
    if out != out or not (min_v <= out <= max_v):
        raise RelayDaemonError(f"Invalid {label} {out}: must be within [{min_v}, {max_v}]")
    return out

def _resolve_pool_size(pool_size: Optional[int] = None) -> int:
    default_size = DEFAULT_POOL_SIZE
    if pool_size is None and not os.environ.get("AGY_BRIDGE_RELAY_POOL_SIZE", "").strip():
        with contextlib.suppress(Exception):
            cfg_raw = _bridge_util.load_guard_config_file()
            if (cfg_val := _bridge_util._clamp(cfg_raw.get("relay_pool_size"), int, MIN_POOL_SIZE, MAX_POOL_SIZE)) is not None:
                default_size = cfg_val
    return int(_resolve_bounded_num(pool_size, "AGY_BRIDGE_RELAY_POOL_SIZE", default_size, MIN_POOL_SIZE, MAX_POOL_SIZE, int, "pool_size"))
def _resolve_idle_ttl(idle_ttl_s: Optional[float] = None) -> float: return float(_resolve_bounded_num(idle_ttl_s, "AGY_BRIDGE_RELAY_IDLE_TTL", DEFAULT_IDLE_TTL_SECONDS, MIN_IDLE_TTL_SECONDS, MAX_IDLE_TTL_SECONDS, float, "idle_ttl_s"))

def _make_worker_socket_path(public_sock: Path) -> Path:
    cand = public_sock.with_name(f".{public_sock.stem}.{os.getpid()}.w.sock")
    return cand if len(str(cand).encode("utf-8")) <= 92 else (Path(tempfile.gettempdir()) / f"agy-rw-{os.getpid()}-{uuid4_hex()[:8]}.sock")

def _pid_matches_relay_daemon(pid: int) -> bool:
    if (pc := Path(f"/proc/{pid}/cmdline")).is_file():
        with contextlib.suppress(OSError):
            return "relay_daemon.py" in pc.read_bytes().decode("utf-8", errors="replace")
        return False
    with contextlib.suppress(Exception):
        proc = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True, timeout=2.0, check=False)
        return proc.returncode == 0 and "relay_daemon.py" in (proc.stdout or "")
    return False

def _read_pid_metadata(pid_path: Path) -> Optional[Dict[str, Any]]:
    if not pid_path.is_file():
        return None
    with contextlib.suppress(Exception):
        if not (raw := pid_path.read_text(encoding="utf-8", errors="replace").strip()):
            return None
        if raw.isdigit():
            return {"pid": int(raw)}
        if isinstance(parsed := json.loads(raw), dict) and isinstance(parsed.get("pid"), int):
            return parsed
    return None

def _sock_leftover_buf(sock: Any) -> bytearray:
    try:
        if (buf := _SOCK_LEFTOVERS.get(sock)) is None:
            _SOCK_LEFTOVERS[sock] = (buf := bytearray())
        return buf
    except TypeError:
        return _FALLBACK_LEFTOVERS.setdefault(id(sock), bytearray())

def _read_json_line(sock: socket.socket, max_bytes: int = MAX_IPC_LINE_BYTES) -> Optional[Dict[str, Any]]:
    rem, buf = _sock_leftover_buf(sock), bytearray()
    while True:
        if (nl := rem.find(b"\n")) >= 0:
            if len(buf) + nl > max_bytes:
                rem.clear()
                raise RelayDaemonError(f"IPC message exceeded max size ({max_bytes} bytes)")
            buf.extend(rem[:nl])
            del rem[: nl + 1]
            break
        if rem:
            if len(buf) + len(rem) > max_bytes:
                rem.clear()
                raise RelayDaemonError(f"IPC message exceeded max size ({max_bytes} bytes)")
            buf.extend(rem)
            rem.clear()
        if not (chunk := sock.recv(65536)):
            if not buf:
                return None
            break
        if (nl_idx := chunk.find(b"\n")) >= 0:
            if len(buf) + nl_idx > max_bytes:
                raise RelayDaemonError(f"IPC message exceeded max size ({max_bytes} bytes)")
            buf.extend(chunk[:nl_idx])
            if nl_idx + 1 < len(chunk):
                rem.extend(chunk[nl_idx + 1 :])
            break
        if len(buf) + len(chunk) > max_bytes:
            raise RelayDaemonError(f"IPC message exceeded max size ({max_bytes} bytes)")
        buf.extend(chunk)
    if not (text := buf.decode("utf-8", errors="replace").strip()):
        return None
    try:
        obj = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RelayDaemonError(f"Malformed IPC JSON frame: {exc}") from exc
    if not isinstance(obj, dict):
        raise RelayDaemonError("IPC JSON frame must be a JSON object")
    return obj

def _write_json_line(sock: socket.socket, payload: Dict[str, Any]) -> None:
    sock.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))

def _send_ipc_request(sock_path: Path, payload: Dict[str, Any], *, timeout: float = DEFAULT_IPC_TIMEOUT_SECONDS) -> Dict[str, Any]:
    if not sock_path.exists():
        raise RelayDaemonError(f"Warm relay daemon socket not found: {sock_path}", error_code="DAEMON_UNAVAILABLE")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(max(0.5, float(timeout)))
    try:
        sock.connect(str(sock_path))
        _write_json_line(sock, payload)
        if (resp := _read_json_line(sock)) is None:
            raise RelayDaemonError("Warm relay daemon closed IPC connection without a response", error_code="DAEMON_EOF")
        return resp
    except socket.timeout as exc:
        raise RelayDaemonError(f"Warm relay daemon IPC timed out after {timeout:.1f}s", error_code="IPC_TIMEOUT") from exc
    except OSError as exc:
        raise RelayDaemonError(f"Failed to communicate with warm relay daemon at {sock_path}: {exc}", error_code="DAEMON_UNAVAILABLE") from exc
    finally:
        with contextlib.suppress(OSError):
            sock.close()

def _resolve_tab_recycle_turns() -> int:
    raw = str(os.environ.get("AGY_BRIDGE_TAB_RECYCLE_TURNS") or "").strip()
    if raw:
        with contextlib.suppress(ValueError):
            val = int(raw)
            return 0 if val <= 0 else max(5, min(200, val))
    return 25


def _is_background_relay_request(params: Dict[str, Any]) -> bool:
    prio = params.get("priority")
    if isinstance(prio, int) and not isinstance(prio, bool):
        if prio > 0:
            return True
    elif isinstance(prio, str) and prio.strip().lower() in ("1", "low", "background", "sidecar"):
        return True
    for k in ("caller_kind", "source"):
        v = str(params.get(k) or "").strip().lower()
        if v.startswith("swarm_sidecar") or v in ("sidecar", "background"):
            return True
    return False


def _build_warm_pool_worker_script(*, worker_sock_path: str, task_space_name: str, pool_size: int, default_gemini_url: str, prewarm_on_start: bool = True) -> str:
    """Build the long-lived Node.js worker script for `ego-browser nodejs`."""
    recycle_turns = _resolve_tab_recycle_turns()
    state_js = 'const pageNames = Array.from({ length: POOL_SIZE }, (_, i) => "p" + String(i + 1)), pages = new Map(), tabStates = new Map();\nlet task = null;\nfunction initTabState(tabId) { const st = { tab_id: tabId, warm: false, healthy: true, active_model: "", active_thinking: "", gemini_url: DEFAULT_GEMINI_URL, chat_url: "", uses: 0, recycles: 0, needs_recycle: false, renderer_hung: false, last_recycled_at: 0, last_error: "", last_used_at: null }; tabStates.set(tabId, st); return st; }\nfunction invalidateTabState(tabId, errMsg) { const st = tabStates.get(tabId) || initTabState(tabId); st.warm = false; st.healthy = false; st.active_model = ""; st.active_thinking = ""; st.last_error = String(errMsg || ""); return st; }\n'
    cfg_defs = "\n".join([
        'const fs = await import("node:fs"); const net = await import("node:net"); const path = await import("node:path");',
        f"const WORKER_SOCK_PATH = {json.dumps(worker_sock_path)}, TASK_SPACE_NAME = {json.dumps(task_space_name)}, POOL_SIZE = {int(pool_size)}, DEFAULT_GEMINI_URL = {json.dumps(default_gemini_url)}, PREWARM_ON_START = {'true' if prewarm_on_start else 'false'}, TAB_RECYCLE_TURNS = {int(recycle_turns)}, TAB_RECYCLE_COOLDOWN_MS = 30000, NEW_CHAT_SELECTORS = {json.dumps(list(NEW_CHAT_SELECTORS))};",
        state_js,
        web_relay._build_ego_shared_js_defs(),
    ])
    daemon_tail = r"""
function isCustomGemUrl(url) { return String(url || "").includes("/gem/"); }
function accountPrefix(pathname) { const m = String(pathname || "").match(/^(\/u\/\d+)(?:\/|$)/); return m ? m[1] : ""; }
function sameGeminiRoute(curUrl, targetUrl) { try { const a = new URL(curUrl), b = new URL(targetUrl); if (a.origin !== b.origin) return false; if (isCustomGemUrl(targetUrl)) return a.pathname === b.pathname; return /^(\/u\/\d+)?\/app(\/|$)/.test(a.pathname) && accountPrefix(a.pathname) === accountPrefix(b.pathname); } catch (_e) { return false; } }
function isRendererHangError(msg) { return /page\.evaluate timed out|renderer stopped responding|target closed|execution context was destroyed/i.test(String(msg || "")); }
async function resetTabForNewChat(page, tabState, targetUrl) {
  const nowMs = Date.now(), turnHit = TAB_RECYCLE_TURNS > 0 && Number(tabState.uses || 0) >= TAB_RECYCLE_TURNS && (nowMs - Number(tabState.last_recycled_at || 0)) >= TAB_RECYCLE_COOLDOWN_MS, mustRecycle = Boolean(tabState.renderer_hung || tabState.needs_recycle || turnHit);
  if (mustRecycle) {
    const strategy = tabState.renderer_hung ? "hang_quarantine_recycle" : (tabState.needs_recycle ? "stalled_recycle" : "turn_watermark_recycle");
    let activePage = page;
    if (tabState.renderer_hung && task && typeof task.newPage === "function") {
      try {
        const fresh = await task.newPage();
        if (fresh) {
          pages.set(tabState.tab_id, fresh);
          activePage = fresh;
          tabState.page_label = fresh.label ? String(fresh.label) : "";
          if (page && page !== fresh && typeof page.close === "function") {
            let closeTimer;
            try {
              await Promise.race([
                Promise.resolve().then(() => page.close()),
                new Promise((resolve) => { closeTimer = setTimeout(resolve, 2000); }),
              ]).catch(() => {});
            } finally {
              clearTimeout(closeTimer);
            }
          }
        }
      } catch (_eReplace) {}
    }
    await gotoGemini(activePage, targetUrl);
    tabState.uses = 0; tabState.active_model = ""; tabState.active_thinking = ""; tabState.needs_recycle = false; tabState.renderer_hung = false; tabState.last_recycled_at = nowMs; tabState.recycles = Number(tabState.recycles || 0) + 1;
    return { spaResetUsed: false, strategy, page: activePage };
  }
  const curUrl = await page.url().catch(() => ""), canTrySpa = Boolean(tabState.warm && tabState.healthy && !isCustomGemUrl(targetUrl) && sameGeminiRoute(curUrl, targetUrl));
  if (canTrySpa) {
    const preCheck = await page.evaluate(({ previewSelectors }) => {
      const box = document.querySelector('rich-textarea div[role="textbox"], rich-textarea div[contenteditable="true"], div[contenteditable="true"][role="textbox"], [data-test-id="prompt-input"][contenteditable="true"]'), boxVis = Boolean(box && box.getBoundingClientRect().width > 0 && box.getBoundingClientRect().height > 0), boxEmpty = !box || !((box.innerText || box.textContent || "").trim()), responses = document.querySelectorAll('model-response, [data-test-id="model-response"]').length;
      let previews = 0; for (const sel of previewSelectors) try { document.querySelectorAll(sel).forEach((el) => { const r = el.getBoundingClientRect(), st = getComputedStyle(el); if (r.width > 0 && r.height > 0 && st.display !== "none" && st.visibility !== "hidden") previews += 1; }); } catch (_e) {}
      return { boxVis, boxEmpty, responses, previews, isBaseApp: /^(\/u\/\d+)?\/app\/?$/.test(location.pathname || "") };
    }, { previewSelectors: UPLOAD_PREVIEW_SELECTORS });
    if (preCheck && preCheck.boxVis && preCheck.boxEmpty && preCheck.responses === 0 && preCheck.previews === 0 && preCheck.isBaseApp) return { spaResetUsed: true, strategy: "already_clean", page };
    const clickedNewChat = await page.evaluate(({ selectors }) => { for (const sel of selectors) for (const el of Array.from(document.querySelectorAll(sel))) { const r = el.getBoundingClientRect(), st = getComputedStyle(el), dis = Boolean(el.disabled) || el.getAttribute("aria-disabled") === "true" || el.classList.contains("mat-mdc-button-disabled"); if (r.width > 0 && r.height > 0 && st.display !== "none" && st.visibility !== "hidden" && !dis) { el.click(); return { clicked: true, selector: sel }; } } return { clicked: false, selector: "" }; }, { selectors: NEW_CHAT_SELECTORS });
    if (clickedNewChat && clickedNewChat.clicked) {
      try {
        await page.waitForFunction(({ previewSelectors }) => { if (document.querySelectorAll('model-response, [data-test-id="model-response"]').length !== 0) return false; const box = document.querySelector('rich-textarea div[role="textbox"], rich-textarea div[contenteditable="true"], div[contenteditable="true"][role="textbox"], [data-test-id="prompt-input"][contenteditable="true"]'), r = box ? box.getBoundingClientRect() : null; if (!r || r.width <= 0 || r.height <= 0) return false; for (const sel of previewSelectors) try { if (Array.from(document.querySelectorAll(sel)).some((el) => { const pr = el.getBoundingClientRect(), ps = getComputedStyle(el); return pr.width > 0 && pr.height > 0 && ps.display !== "none" && ps.visibility !== "hidden"; })) return false; } catch (_e) {} return true; }, { previewSelectors: UPLOAD_PREVIEW_SELECTORS }, { timeout: 4000, polling: 50 });
        return { spaResetUsed: true, strategy: "spa_new_chat", page };
      } catch (_eSpaTimeout) {}
    }
  }
  await gotoGemini(page, targetUrl); tabState.active_model = ""; tabState.active_thinking = ""; return { spaResetUsed: false, strategy: canTrySpa ? "goto_fallback" : "cold_goto", page };
}
function failTab(tabId, tabState, code, msg, extra = {}) { const inv = extra.invalidate !== false; if (inv) invalidateTabState(tabId, extra.stateErr || msg); return { ok: false, error_code: code, auth_error: Boolean(extra.auth_error), upload_error: Boolean(extra.upload_error), tab_id: tabId, tab_invalidated: inv, error: String(msg || ""), ...(extra.timeout_error ? { timeout_error: true } : {}), ...(extra.partial_md !== undefined ? { partial_md: extra.partial_md, partial_chars: extra.partial_md.length } : {}), ...(extra.chat_url !== undefined ? { chat_url: extra.chat_url } : {}), ...(extra.surface_guard ? { surface_guard: extra.surface_guard } : {}), ...(tabState ? { tab_state: tabState } : {}) }; }
async function extractMd(page, minIdx) { return await page.evaluate(({ fnSrc, selectors, minIdx: m }) => (eval("(" + fnSrc + ")")({ selectors, minIndex: m }) || "").trim(), { fnSrc: EXTRACT_JS_SRC, selectors: RESPONSE_SELECTORS, minIdx }); }
function timeoutHintMsg(prefix, taskId, retryTimeoutS, chatUrl, extra) { return prefix + " (" + taskId + "). Retry with --timeout " + retryTimeoutS + "; chat_url=" + (chatUrl || "<unavailable>") + ". " + extra + " `agy-bridge pull-doc --task-id " + taskId + " --latest --collect` or " + (extra.includes("If Web") ? "Copy + " : "") + "`agy-bridge submit --task-id " + taskId + " --clipboard && agy-bridge collect --task-id " + taskId + "`."; }
async function handleRelay(params) {
  const started = Date.now(), tabId = String(params.tab_id || "p1"), taskId = String(params.task_id || ""), taskText = String(params.task_text || ""), targetUrl = String(params.gemini_url || DEFAULT_GEMINI_URL), candidates = Array.isArray(params.candidates) && params.candidates.length ? params.candidates : ["4 Neon", "4 Hydrogen"], thinking = String(params.thinking || "XHigh"), timeoutS = Math.max(15, Number(params.timeout) || 240), retryTimeoutS = timeoutS < 300 ? 300 : (timeoutS < 900 ? Math.min(900, Math.ceil((timeoutS + 120) / 60) * 60) : timeoutS), uploadTimeoutS = Math.max(5, Number(params.upload_timeout) || 30), uploadStallFastFailS = Math.max(0.5, Number(params.upload_stall_fast_fail_s) || 12), debugUpload = Boolean(params.debug_upload), toolMode = String(params.tool_mode || ""), skillName = String(params.skill_name || ""), attachments = Array.isArray(params.attachments) ? params.attachments : [], assetsOutDir = String(params.assets_out_dir || "");
  const tabState = tabStates.get(tabId) || initTabState(tabId);
  let page = pages.get(tabId);
  if (!page && task && typeof task.newPage === "function") {
    try { page = await task.newPage(); pages.set(tabId, page); if (page && page.label) tabState.page_label = String(page.label); } catch (_eNew) {}
  }
  if (!page) return failTab(tabId, null, "TAB_NOT_FOUND", "Warm pool tab not initialized: " + tabId, { invalidate: false });
  page.__agyLastSurfaceGuard = null;
  try {
    const tNewChatStart = Date.now(), resetInfo = await resetTabForNewChat(page, tabState, targetUrl);
    if (resetInfo && resetInfo.page) page = resetInfo.page;
    const tNewChatEnd = Date.now(), tReadyStart = Date.now(), r0 = await waitReady(page, 45000), tReadyEnd = Date.now();
    if (!r0.ok) { const isAuth = ["redirect:", "auth_gate:", "signin_required"].some((k) => r0.reason.includes(k)); return failTab(tabId, tabState, isAuth ? "AUTH_ERROR" : "READY_TIMEOUT", r0.reason, { auth_error: isAuth }); }
    tabState.warm = true; tabState.healthy = true; tabState.gemini_url = targetUrl; let idx = 0, lastErr = "", newChatMs = Math.max(0, tNewChatEnd - tNewChatStart), readyMs = Math.max(0, tReadyEnd - tReadyStart);
    while (idx < candidates.length) {
      page.__agyLastSurfaceGuard = null;
      if (idx > 0) { const tRR = Date.now(); await gotoGemini(page, targetUrl); newChatMs += Math.max(0, Date.now() - tRR); const tR2 = Date.now(), rNext = await waitReady(page, 45000); readyMs += Math.max(0, Date.now() - tR2); if (!rNext.ok) { const isAuth = ["redirect:", "auth_gate:", "signin_required"].some((k) => rNext.reason.includes(k)); return failTab(tabId, tabState, isAuth ? "AUTH_ERROR" : "READY_TIMEOUT", rNext.reason, { auth_error: isAuth }); } tabState.active_model = ""; tabState.active_thinking = ""; }
      const cachedState = tabState.active_model ? { model: tabState.active_model, thinking: tabState.active_thinking } : null, tModelStart = Date.now(), { pickedIdx, pickedName, skipped } = await selectModel(page, candidates.slice(idx), thinking, cachedState), tModelEnd = Date.now();
      tabState.active_model = pickedName; tabState.active_thinking = thinking; const actualIdx = idx + pickedIdx, fallbackUsed = actualIdx > 0 || pickedName.toLowerCase() !== candidates[0].toLowerCase(); if (toolMode) await enableToolMode(page, toolMode);
      const tUploadStart = Date.now(); if (attachments.length) await uploadAttachments(page, attachments, uploadTimeoutS, debugUpload, uploadStallFastFailS, "wp_", "locate");
      const tUploadEnd = Date.now(), tSendStart = Date.now(), initialCount = await insertAndSend(page, taskText, skillName), tSendEnd = Date.now(), attemptStart = Date.now(), deadline = attemptStart + timeoutS * 1000, hasFallback = actualIdx + 1 < candidates.length, firstTokenLimitMs = (/xhigh/i.test(thinking || "") || /neon/i.test(pickedName || candidates[0] || "")) ? Math.max(150000, Math.floor(timeoutS * 600)) : Math.min(60000, Math.floor(timeoutS * 450));
      const waitOut = await waitResponseEventDriven(page, initialCount, taskId, deadline, attemptStart + firstTokenLimitMs, hasFallback, toolMode, timeoutS, true), tLlmEnd = Date.now();
      if (waitOut.status === "upstream_error" || waitOut.status === "first_token_stall") { if (waitOut.status === "first_token_stall") { await page.evaluate(({ domSrc }) => { eval("(" + domSrc + ")")().clickStopButton(); }, { domSrc: COMPOSER_DOM_JS_SRC }); lastErr = "First-token stall on model " + pickedName + ", cascading to fallback"; } else lastErr = "Upstream Gemini error on model " + pickedName; idx = actualIdx + 1; continue; }
      if (waitOut.status === "mid_stream_timeout") { let partialMd = ""; try { partialMd = await extractMd(page, initialCount); } catch (_e) {} const chatUrl = await Promise.resolve(page.url()).catch(() => ""); return failTab(tabId, tabState, "TIMEOUT_ERROR", timeoutHintMsg("Timed out mid-stream while Gemini was still generating", taskId, retryTimeoutS, chatUrl, "If Web Gemini finished in Chrome, recover via"), { stateErr: "mid_stream_timeout", timeout_error: true, partial_md: partialMd, chat_url: chatUrl, surface_guard: page.__agyLastSurfaceGuard || null }); }
      const extractMinIdx = (waitOut.probe && typeof waitOut.probe.activeIdx === "number" && waitOut.probe.activeIdx >= 0) ? waitOut.probe.activeIdx : initialCount, tExtractStart = Date.now(), rawResultMd = await extractMd(page, extractMinIdx), resultMd = await appendCitedSourcesIfNeeded(page, rawResultMd, extractMinIdx, toolMode), imgAssets = await saveGeneratedAssets(page, extractMinIdx, assetsOutDir), canvasAssets = await saveCanvasArtifactIfNeeded(page, assetsOutDir, toolMode), savedAssets = imgAssets.concat(canvasAssets), tExtractEnd = Date.now();
      if (!resultMd && !savedAssets.length) { const chatUrl = await Promise.resolve(page.url()).catch(() => ""); return failTab(tabId, tabState, "TIMEOUT_ERROR", timeoutHintMsg("Timed out waiting for Gemini response via warm pool", taskId, retryTimeoutS, chatUrl, "Recover via"), { stateErr: "empty_response", timeout_error: true, partial_md: "", chat_url: chatUrl, surface_guard: page.__agyLastSurfaceGuard || null }); }
      const chatUrl = await page.url().catch(() => ""), totalMs = Math.max(0, tExtractEnd - started); tabState.uses += 1; tabState.chat_url = chatUrl; tabState.last_error = ""; tabState.last_used_at = new Date().toISOString(); if (page.__agyLastSurfaceGuard && page.__agyLastSurfaceGuard.renderer_stalled) tabState.needs_recycle = true;
      return { ok: true, tab_id: tabId, spa_reset_used: Boolean(resetInfo.spaResetUsed), reset_strategy: String(resetInfo.strategy || ""), result_md: resultMd || ("# Result: " + taskId + "\n\nGenerated " + savedAssets.length + " visual asset(s).\n"), selected_model: pickedName, fallback_used: fallbackUsed, model_skipped: Boolean(skipped), wait_reason: String(waitOut.reason || ""), recovered_on_quiescence: Boolean(waitOut.quiescenceRecovered), possible_truncation: Boolean(waitOut.possibleTruncation), stall_recovered: Number(waitOut.stallRecovered || 0), latency_s: Math.round((totalMs / 1000) * 1000) / 1000, timing_ms: { new_chat_ms: newChatMs, ready_ms: readyMs, model_ms: Math.max(0, tModelEnd - tModelStart), upload_ms: Math.max(0, tUploadEnd - tUploadStart), send_ms: Math.max(0, tSendEnd - tSendStart), llm_and_wait_ms: Math.max(0, tLlmEnd - attemptStart), extract_ms: Math.max(0, tExtractEnd - tExtractStart), total_ms: totalMs }, saved_assets: savedAssets, chat_url: chatUrl, surface_guard: page.__agyLastSurfaceGuard || null, tab_state: tabState };
    }
    return failTab(tabId, tabState, "RELAY_ERROR", lastErr || "All Gemini model candidates failed", { stateErr: lastErr || "all_model_candidates_failed" });
  } catch (err) { const msg = String(err && err.message ? err.message : err); const sg = (err && err.surfaceGuard) || page.__agyLastSurfaceGuard || null; if (isRendererHangError(msg) || (sg && sg.renderer_stalled)) { tabState.renderer_hung = isRendererHangError(msg); tabState.needs_recycle = true; } if (msg.startsWith("AUTH_ERROR:")) return failTab(tabId, tabState, "AUTH_ERROR", msg.slice(11), { auth_error: true, surface_guard: sg }); if (msg.startsWith("SKILL_NOT_FOUND:")) return failTab(tabId, tabState, "SKILL_NOT_FOUND", msg.slice(16), { invalidate: false, surface_guard: sg }); if (msg.startsWith("UPLOAD_ERROR:")) { try { await gotoGemini(page, targetUrl); } catch (_eReset) {} return failTab(tabId, tabState, "UPLOAD_ERROR", msg.slice(13), { upload_error: true, surface_guard: sg }); } return failTab(tabId, tabState, "RELAY_ERROR", msg, { surface_guard: sg }); }
}
async function handleReset(params) {
  const targetTab = params && params.tab_id ? String(params.tab_id) : "", targetUrl = String((params && params.gemini_url) || DEFAULT_GEMINI_URL), ids = targetTab ? [targetTab] : pageNames.slice(), results = {};
  for (const tid of ids) {
    const page = pages.get(tid), st = tabStates.get(tid) || initTabState(tid); if (!page) { results[tid] = { ok: false, error: "tab_missing" }; continue; }
    st.active_model = ""; st.active_thinking = ""; st.last_error = "";
    try { await gotoGemini(page, targetUrl); const r = await waitReady(page, 45000); if (!r.ok) { const isAuth = ["redirect:", "auth_gate:", "signin_required"].some((k) => r.reason.includes(k)); invalidateTabState(tid, r.reason); results[tid] = { ok: false, auth_error: isAuth, error: r.reason }; } else { st.warm = true; st.healthy = true; st.gemini_url = targetUrl; st.chat_url = await page.url().catch(() => ""); results[tid] = { ok: true, chat_url: st.chat_url }; } } catch (err) { const msg = String(err && err.message ? err.message : err); invalidateTabState(tid, msg); results[tid] = { ok: false, error: msg }; }
  }
  return { ok: true, reset: results, tabs: Object.fromEntries(tabStates.entries()) };
}
function sendFrame(conn, frame) { if (conn && !conn.destroyed) conn.write(JSON.stringify(frame) + "\n"); }
let keepTabsOnFinish = [], shuttingDown = false, resolveExit = null; const exitPromise = new Promise((resolve) => { resolveExit = resolve; });
function triggerExit(keepList) { if (shuttingDown) return; shuttingDown = true; if (Array.isArray(keepList)) keepTabsOnFinish = keepList.slice(); if (resolveExit) resolveExit(); }
process.on("SIGTERM", () => triggerExit([])); process.on("SIGINT", () => triggerExit([]));
try {
  task = await taskSpace(TASK_SPACE_NAME);
  const existingPages = (typeof task.pages === "function") ? await task.pages().catch(() => []) : [];
  const existingByLabel = new Map(Array.isArray(existingPages) ? existingPages.filter((pg) => pg && pg.label).map((pg) => [String(pg.label), pg]) : []);
  const unclaimedPages = Array.isArray(existingPages) ? existingPages.filter((pg) => pg && !pageNames.includes(String(pg.label || ""))) : [];
  for (let i = 0; i < pageNames.length; i += 1) {
    const tabId = pageNames[i], st = initTabState(tabId);
    let p = null;
    try {
      p = existingByLabel.has(tabId) ? task.page(tabId) : (tabId === "p1" || typeof task.newPage !== "function") ? task.page(tabId) : (unclaimedPages.shift() || await task.newPage());
    } catch (err) {
      invalidateTabState(tabId, err && err.message ? err.message : String(err));
      continue;
    }
    if (p && p.label) st.page_label = String(p.label);
    pages.set(tabId, p);
    if (PREWARM_ON_START && i === 0) { try { await gotoGemini(p, DEFAULT_GEMINI_URL); const ready = await waitReady(p, 45000); if (ready.ok) { st.warm = true; st.healthy = true; st.chat_url = await p.url().catch(() => ""); } else invalidateTabState(tabId, ready.reason); } catch (err) { invalidateTabState(tabId, err && err.message ? err.message : String(err)); } }
  }
  const conn = await new Promise((resolve, reject) => { const s = net.createConnection(WORKER_SOCK_PATH); s.once("connect", () => resolve(s)); s.once("error", reject); });
  sendFrame(conn, { event: "ready", worker_pid: process.pid, task_space: TASK_SPACE_NAME, tabs: Object.fromEntries(tabStates.entries()) });
  let recvBuf = "";
  conn.on("data", (chunk) => {
    recvBuf += chunk.toString("utf8"); let nl;
    while ((nl = recvBuf.indexOf("\n")) >= 0) {
      const line = recvBuf.slice(0, nl).trim(); recvBuf = recvBuf.slice(nl + 1); if (!line) continue;
      let req; try { req = JSON.parse(line); } catch (_e) { continue; }
      const reqId = req.req_id || "", op = String(req.op || ""), params = req.params || {};
      if (op === "ping") sendFrame(conn, { req_id: reqId, ok: true, worker_pid: process.pid, tabs: Object.fromEntries(tabStates.entries()) });
      else if (op === "status") sendFrame(conn, { req_id: reqId, ok: true, worker_pid: process.pid, task_space: TASK_SPACE_NAME, tabs: Object.fromEntries(tabStates.entries()) });
      else if (op === "relay") handleRelay(params).then((res) => sendFrame(conn, { req_id: reqId, ...res })).catch((err) => sendFrame(conn, { req_id: reqId, ok: false, error_code: "RELAY_ERROR", auth_error: false, upload_error: false, tab_id: String(params.tab_id || "p1"), tab_invalidated: true, error: String(err && err.message ? err.message : err) }));
      else if (op === "reset") handleReset(params).then((res) => sendFrame(conn, { req_id: reqId, ...res })).catch((err) => sendFrame(conn, { req_id: reqId, ok: false, error: String(err && err.message ? err.message : err) }));
      else if (op === "shutdown") { const keepList = params.keep_tabs ? pageNames.filter((n) => Boolean((tabStates.get(n) || {}).healthy)).map((n) => String(((pages.get(n) && pages.get(n).label) || (tabStates.get(n) && tabStates.get(n).page_label) || n))) : []; keepTabsOnFinish = keepList.slice(); sendFrame(conn, { req_id: reqId, ok: true, keep: keepList }); setTimeout(() => { try { conn.end(); conn.destroy(); } catch (_e) {} triggerExit(keepList); }, 30); }
      else sendFrame(conn, { req_id: reqId, ok: false, error: "Unsupported worker op: " + op });
    }
  });
  conn.on("close", () => triggerExit(null)); conn.on("error", () => triggerExit(null)); await exitPromise;
} finally { if (task) { try { await task.finish({ keep: keepTabsOnFinish }); } catch (_e) {} } }
"""
    return cfg_defs + daemon_tail

@dataclass
class TabSlot:
    tab_id: str
    busy: bool = False
    warm: bool = False
    healthy: bool = True
    active_model: str = ""
    active_thinking: str = ""
    gemini_url: str = web_relay.DEFAULT_GEMINI_URL
    chat_url: str = ""
    uses: int = 0
    last_error: str = ""
    last_used_at: Optional[str] = None
    active_task_id: Optional[str] = None

    def update_from_worker(self, info: Optional[Dict[str, Any]]) -> None:
        if not isinstance(info, dict):
            return
        for k in ("warm", "healthy"):
            if k in info:
                setattr(self, k, bool(info[k]))
        for k in ("active_model", "active_thinking", "chat_url", "last_error"):
            if k in info:
                setattr(self, k, str(info.get(k) or ""))
        for k in ("gemini_url", "last_used_at"):
            if info.get(k):
                setattr(self, k, str(info[k]))
        if "uses" in info:
            with contextlib.suppress(TypeError, ValueError):
                self.uses = int(info["uses"])

    def to_dict(self) -> Dict[str, Any]:
        return dict(self.__dict__)

class WarmPoolWorkerClient:
    """Manages a single long-lived `ego-browser nodejs` worker process over private UDS."""
    def __init__(self, *, public_sock: Path, pool_size: int, default_gemini_url: str, prewarm_on_start: bool = True) -> None:
        self.public_sock, self.pool_size, self.default_gemini_url, self.prewarm_on_start = public_sock, pool_size, default_gemini_url, prewarm_on_start
        self._lock, self._write_lock = threading.Lock(), threading.Lock()
        self._proc: Optional[subprocess.Popen[str]] = None
        self._worker_sock_path: Optional[Path] = None
        self._server_sock: Optional[socket.socket] = None
        self._conn: Optional[socket.socket] = None
        self._reader_thread: Optional[threading.Thread] = None
        self._stderr_thread: Optional[threading.Thread] = None
        self._stderr_tail: List[str] = []
        self._pending: Dict[str, "queue.Queue[Dict[str, Any]]"] = {}
        self._ready_event = threading.Event()
        self._ready_payload: Optional[Dict[str, Any]] = None
        self._alive, self._worker_pid = False, None

    @property
    def worker_pid(self) -> Optional[int]:
        return self._worker_pid if self._worker_pid is not None else (self._proc.pid if self._proc is not None else None)

    def is_alive(self) -> bool:
        with self._lock:
            return bool(self._alive and self._proc is not None and self._proc.poll() is None and self._conn is not None)

    def start(self, startup_timeout: float = 60.0) -> Dict[str, Any]:
        if (ego_bin := web_relay._resolve_ego_browser_bin()) is None:
            raise RelayDaemonError("ego-browser binary is not installed or executable; check PATH or AGY_BRIDGE_EGO_BROWSER", error_code="EGO_UNAVAILABLE")
        self.stop(keep_tabs=False, timeout=5.0)
        worker_sock = _make_worker_socket_path(self.public_sock)
        worker_sock.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            worker_sock.unlink(missing_ok=True)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(worker_sock))
        os.chmod(worker_sock, 0o600)
        srv.listen(1)
        srv.settimeout(max(5.0, float(startup_timeout)))
        script = _build_warm_pool_worker_script(worker_sock_path=str(worker_sock), task_space_name=TASK_SPACE_NAME, pool_size=self.pool_size, default_gemini_url=self.default_gemini_url, prewarm_on_start=self.prewarm_on_start)
        self._stderr_tail, self._ready_payload = [], None
        self._ready_event.clear()
        worker_env, _ = network_profile.build_worker_subprocess_env(route="gemini")
        proc = subprocess.Popen([str(ego_bin), "nodejs"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", start_new_session=True, env=worker_env)
        assert proc.stdin is not None
        try:
            proc.stdin.write(script)
            proc.stdin.flush()
            proc.stdin.close()
        except OSError as exc:
            self._cleanup_failed_start(proc, srv, worker_sock)
            raise RelayDaemonError(f"Failed feeding script to ego-browser worker: {exc}") from exc
        self._stderr_thread = threading.Thread(target=self._drain_pipes, args=(proc,), name="agy-relay-worker-logs", daemon=True)
        self._stderr_thread.start()
        try:
            conn, _ = srv.accept()
        except (socket.timeout, OSError) as exc:
            tail = " | ".join(self._stderr_tail[-6:])
            self._cleanup_failed_start(proc, srv, worker_sock)
            raise RelayDaemonError(f"Timed out after {startup_timeout:.0f}s waiting for ego-browser warm worker connect ({tail})" if isinstance(exc, socket.timeout) else f"Failed accepting ego-browser warm worker connection: {exc}") from exc
        conn.settimeout(None)
        with self._lock:
            self._proc, self._worker_sock_path, self._server_sock, self._conn, self._alive, self._pending = proc, worker_sock, srv, conn, True, {}
        self._reader_thread = threading.Thread(target=self._reader_loop, args=(conn,), name="agy-relay-worker-reader", daemon=True)
        self._reader_thread.start()
        if not self._ready_event.wait(timeout=max(5.0, float(startup_timeout))) or not self.is_alive() or not isinstance(self._ready_payload, dict):
            tail = " | ".join(self._stderr_tail[-6:])
            msg = f"Warm worker connected but did not send ready handshake within {startup_timeout:.0f}s ({tail})" if not self._ready_event.is_set() else f"Warm worker exited during startup ({tail})"
            self.stop(keep_tabs=False, timeout=3.0)
            raise RelayDaemonError(msg)
        return dict(self._ready_payload)

    def _terminate_proc(self, proc: subprocess.Popen[str]) -> None:
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except Exception:
                with contextlib.suppress(Exception):
                    proc.kill()

    def _cleanup_failed_start(self, proc: subprocess.Popen[str], srv: socket.socket, worker_sock: Path) -> None:
        for fn in (lambda: srv.close(), lambda: worker_sock.unlink(missing_ok=True)):
            with contextlib.suppress(OSError):
                fn()
        self._terminate_proc(proc)

    def _drain_pipes(self, proc: subprocess.Popen[str]) -> None:
        def _consume(stream: Any, prefix: str) -> None:
            with contextlib.suppress(Exception):
                for line in (stream or ()):
                    if clean := line.strip():
                        self._stderr_tail = (self._stderr_tail + [f"{prefix}{clean[:300]}"])[-40:]
        ts = [threading.Thread(target=_consume, args=p, daemon=True) for p in ((proc.stdout, ""), (proc.stderr, "stderr: "))]
        for t in ts:
            t.start()
        for t in ts:
            t.join()

    def _reader_loop(self, conn: socket.socket) -> None:
        buf = bytearray()
        try:
            while chunk := conn.recv(65536):
                buf.extend(chunk)
                while (nl := buf.find(b"\n")) >= 0:
                    raw_line = bytes(buf[:nl]).decode("utf-8", errors="replace").strip()
                    del buf[: nl + 1]
                    if not raw_line:
                        continue
                    try:
                        msg = json.loads(raw_line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(msg, dict):
                        continue
                    if msg.get("event") == "ready":
                        if isinstance(wpid := msg.get("worker_pid"), int):
                            self._worker_pid = wpid
                        self._ready_payload = msg
                        self._ready_event.set()
                        continue
                    if req_id := str(msg.get("req_id") or ""):
                        with self._lock:
                            q = self._pending.pop(req_id, None)
                        if q is not None:
                            q.put(msg)
        except OSError:
            return
        finally:
            with self._lock:
                self._alive = False
                pending = list(self._pending.values())
                self._pending.clear()
            self._ready_event.set()
            tail = " | ".join(self._stderr_tail[-4:])
            err_msg = f"ego-browser warm worker disconnected unexpectedly ({tail})" if tail else "ego-browser warm worker disconnected unexpectedly"
            for q in pending:
                q.put({"ok": False, "error_code": "WORKER_EXITED", "error": err_msg})

    def rpc(self, op: str, params: Optional[Dict[str, Any]] = None, timeout: float = 30.0) -> Dict[str, Any]:
        req_id, q = uuid4_hex(), queue.Queue(maxsize=1)
        with self._lock:
            if not self._alive or self._conn is None:
                raise RelayDaemonError("Warm worker is not running", error_code="WORKER_UNAVAILABLE")
            conn = self._conn
            self._pending[req_id] = q
        try:
            with self._write_lock:
                _write_json_line(conn, {"req_id": req_id, "op": op, "params": params or {}})
        except OSError as exc:
            with self._lock:
                self._pending.pop(req_id, None)
            raise RelayDaemonError(f"Failed writing RPC '{op}' to warm worker: {exc}", error_code="WORKER_IO") from exc
        try:
            return q.get(timeout=max(1.0, float(timeout)))
        except queue.Empty as exc:
            with self._lock:
                self._pending.pop(req_id, None)
            raise RelayDaemonError(f"Timed out after {timeout:.1f}s waiting for warm worker op '{op}'", error_code="WORKER_TIMEOUT") from exc

    def stop(self, *, keep_tabs: bool = False, timeout: float = 8.0) -> Dict[str, Any]:
        kept: List[str] = []
        if self.is_alive():
            with contextlib.suppress(Exception):
                if isinstance((res := self.rpc("shutdown", {"keep_tabs": bool(keep_tabs)}, timeout=min(5.0, max(1.0, timeout)))).get("keep"), list):
                    kept = [str(x) for x in res["keep"]]
        with self._lock:
            proc, conn, srv, wsock = self._proc, self._conn, self._server_sock, self._worker_sock_path
            self._proc = self._conn = self._server_sock = self._worker_sock_path = self._worker_pid = None
            self._alive = False
        for s in (conn, srv):
            if s is not None:
                with contextlib.suppress(OSError):
                    s.close()
        if wsock is not None:
            with contextlib.suppress(OSError):
                wsock.unlink(missing_ok=True)
        if proc is not None and proc.poll() is None:
            try:
                proc.wait(timeout=max(1.0, float(timeout) / 2.0))
            except subprocess.TimeoutExpired:
                self._terminate_proc(proc)
        return {"stopped": True, "kept_tabs": kept}

class WarmPoolDaemon:
    """Unix Domain Socket server managing warm Gemini tabs, PID file, and idle TTL cleanup."""
    def __init__(self, *, sock_path: Path, pool_size: Optional[int] = None, idle_ttl_s: float = DEFAULT_IDLE_TTL_SECONDS, default_gemini_url: str = web_relay.DEFAULT_GEMINI_URL, prewarm_on_start: bool = True) -> None:
        self.sock_path, self.pid_path = sock_path, resolve_pid_path(sock_path)
        self.pool_size, self.idle_ttl_s = _resolve_pool_size(pool_size), _resolve_idle_ttl(idle_ttl_s)
        self.default_gemini_url, self.prewarm_on_start = (default_gemini_url or "").strip() or web_relay.DEFAULT_GEMINI_URL, bool(prewarm_on_start)
        self._started_monotonic, self._started_iso = time.monotonic(), _utc_now_iso()
        self._last_activity_monotonic, self._requests_served, self._active_relays = self._started_monotonic, 0, 0
        self._fg_waiters = 0
        self._cond, self._stop_event = threading.Condition(), threading.Event()
        self._worker_start_lock = threading.Lock()
        self._tabs = {f"p{i}": TabSlot(tab_id=f"p{i}", gemini_url=self.default_gemini_url) for i in range(1, self.pool_size + 1)}
        self._keep_tabs_on_exit, self._server_sock = False, None
        self._worker = WarmPoolWorkerClient(public_sock=self.sock_path, pool_size=self.pool_size, default_gemini_url=self.default_gemini_url, prewarm_on_start=self.prewarm_on_start)

    def _touch_activity(self) -> None:
        self._last_activity_monotonic = time.monotonic()

    def _sync_tabs_from_worker(self, tabs_map: Optional[Dict[str, Any]]) -> None:
        if not isinstance(tabs_map, dict):
            return
        with self._cond:
            for tid, info in tabs_map.items():
                if (slot := self._tabs.get(str(tid))) is not None:
                    slot.update_from_worker(info)

    def _write_pid_file(self) -> None:
        payload = {"version": DAEMON_VERSION, "pid": os.getpid(), "worker_pid": self._worker.worker_pid, "sock_path": str(self.sock_path), "task_space": TASK_SPACE_NAME, "pool_size": self.pool_size, "idle_ttl_s": self.idle_ttl_s, "started_at": self._started_iso}
        _atomic_write_text(self.pid_path, json.dumps(payload, indent=2) + "\n", mode=0o600)

    def _ensure_worker_alive(self) -> None:
        if self._worker.is_alive():
            return
        with self._worker_start_lock:
            if not self._worker.is_alive():
                self._sync_tabs_from_worker(self._worker.start(startup_timeout=60.0).get("tabs"))
                self._write_pid_file()

    def _acquire_tab(self, *, preferred_tab: Optional[str], model: str, thinking: str, gemini_url: str, task_id: str, wait_timeout: float = 30.0, is_background: bool = False) -> TabSlot:
        deadline, want_model, want_think = time.monotonic() + max(1.0, float(wait_timeout)), (model or "").strip().lower(), (thinking or "").strip().lower()
        with self._cond:
            if not is_background:
                self._fg_waiters += 1
            try:
                while not self._stop_event.is_set():
                    chosen: Optional[TabSlot] = None
                    free_slots = [s for s in self._tabs.values() if not s.busy]
                    free_count = len(free_slots)
                    # Reserve the only free seat, including on a one-tab pool.
                    bg_blocked = is_background and (self._fg_waiters > 0 or free_count <= 1)
                    if preferred_tab:
                        slot = self._tabs.get(preferred_tab)
                        if slot is None:
                            raise RelayDaemonError(f"Unknown tab_id {preferred_tab!r}", error_code="INVALID_TAB")
                        if not slot.busy and not bg_blocked:
                            chosen = slot
                    elif free_slots and not bg_blocked:
                        chosen = min(free_slots, key=lambda s: (0 if s.healthy else 1, 0 if s.warm else 1, 0 if s.gemini_url == gemini_url else 1, 0 if (s.active_model.lower() == want_model and (not want_think or s.active_thinking.lower() == want_think)) else 1, s.tab_id))
                    if chosen is not None:
                        chosen.busy = True
                        chosen.active_task_id = task_id
                        self._active_relays += 1
                        return chosen
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        if is_background and (free_count == 1 or self._fg_waiters > 0):
                            raise RelayDaemonError(f"Remaining warm pool tab reserved for P0 foreground traffic (pool_size={self.pool_size})", error_code="POOL_RESERVED_FOR_P0")
                        raise RelayDaemonError(f"All {self.pool_size} warm pool tab(s) are busy; timed out waiting for a free tab", error_code="POOL_BUSY")
                    self._cond.wait(timeout=min(0.5, remaining))
            finally:
                if not is_background:
                    self._fg_waiters = max(0, self._fg_waiters - 1)
                    self._cond.notify_all()
        raise RelayDaemonError("Warm relay daemon is shutting down", error_code="SHUTTING_DOWN")

    def _release_tab(self, slot: TabSlot, worker_tab_state: Optional[Dict[str, Any]] = None) -> None:
        with self._cond:
            if worker_tab_state:
                slot.update_from_worker(worker_tab_state)
            slot.busy, slot.active_task_id, self._active_relays = False, None, max(0, self._active_relays - 1)
            self._cond.notify_all()

    def status_snapshot(self) -> Dict[str, Any]:
        with self._cond:
            tabs, active, served = {tid: slot.to_dict() for tid, slot in sorted(self._tabs.items())}, self._active_relays, self._requests_served
            idle_s, uptime_s = round(max(0.0, time.monotonic() - self._last_activity_monotonic), 3), round(max(0.0, time.monotonic() - self._started_monotonic), 3)
        worker_alive = self._worker.is_alive()
        if worker_alive:
            with contextlib.suppress(Exception):
                if isinstance((w_st := self._worker.rpc("status", {}, timeout=5.0)).get("tabs"), dict):
                    self._sync_tabs_from_worker(w_st.get("tabs"))
                    with self._cond:
                        tabs = {tid: slot.to_dict() for tid, slot in sorted(self._tabs.items())}
        return {"ok": True, "running": not self._stop_event.is_set(), "version": DAEMON_VERSION, "pid": os.getpid(), "worker_pid": self._worker.worker_pid, "worker_alive": worker_alive, "sock_path": str(self.sock_path), "task_space": TASK_SPACE_NAME, "pool_size": self.pool_size, "idle_ttl_s": self.idle_ttl_s, "idle_for_s": idle_s, "uptime_s": uptime_s, "active_relays": active, "requests_served": served, "started_at": self._started_iso, "tabs": tabs}

    def handle_relay(self, params: Dict[str, Any]) -> Dict[str, Any]:
        self._touch_activity()
        self._ensure_worker_alive()
        task_id, model, thinking = str(params.get("task_id") or ""), str(params.get("model") or "4 Neon"), str(params.get("thinking") or "XHigh")
        gemini_url = str(params.get("gemini_url") or self.default_gemini_url).strip() or self.default_gemini_url
        preferred_tab, timeout_s, candidates = str(params.get("tab_id") or "").strip() or None, max(15, int(params.get("timeout") or 240)), web_relay._build_harness_model_candidates(model)
        default_wait = min(90.0, max(60.0, float(timeout_s) * 0.25))
        is_bg = _is_background_relay_request(params)
        requested_wait = params.get("acquire_timeout")
        if requested_wait is None:
            requested_wait = min(default_wait, 10.0) if is_bg else default_wait
        slot = self._acquire_tab(preferred_tab=preferred_tab, model=model, thinking=thinking, gemini_url=gemini_url, task_id=task_id, wait_timeout=max(5.0, float(requested_wait)), **({"is_background": True} if is_bg else {}))
        worker_tab_state: Optional[Dict[str, Any]] = None
        try:
            self._touch_activity()
            worker_timeout = max(90.0, float(timeout_s) * max(1, len(candidates)) + float(web_relay.resolve_stream_grace_seconds(timeout_s)) + 45.0)
            res = self._worker.rpc("relay", {"tab_id": slot.tab_id, "task_id": task_id, "task_text": str(params.get("task_text") or ""), "attachments": list(params.get("attachments") or []), "assets_out_dir": str(params.get("assets_out_dir") or ""), "gemini_url": gemini_url, "candidates": candidates, "thinking": thinking, "timeout": timeout_s, "upload_timeout": float(params.get("upload_timeout") or 30.0), "upload_stall_fast_fail_s": float(params.get("upload_stall_fast_fail_s") or web_relay.resolve_upload_stall_fast_fail_seconds()), "debug_upload": bool(params.get("debug_upload")), "tool_mode": str(params.get("tool_mode") or ""), "skill_name": str(params.get("skill_name") or "")}, timeout=worker_timeout)
            if isinstance(res.get("tab_state"), dict):
                worker_tab_state = res["tab_state"]
            with self._cond:
                self._requests_served += 1
            self._touch_activity()
            return res
        finally:
            self._release_tab(slot, worker_tab_state)

    def handle_reset(self, params: Dict[str, Any]) -> Dict[str, Any]:
        self._touch_activity()
        self._ensure_worker_alive()
        res = self._worker.rpc("reset", {"tab_id": str(params.get("tab_id") or ""), "gemini_url": str(params.get("gemini_url") or self.default_gemini_url)}, timeout=60.0)
        if isinstance(res.get("tabs"), dict):
            self._sync_tabs_from_worker(res.get("tabs"))
        self._touch_activity()
        return res

    def _dispatch_request(self, req: Dict[str, Any]) -> Dict[str, Any]:
        op, params = str(req.get("op") or "").strip().lower(), req.get("params") if isinstance(req.get("params"), dict) else {}
        if op == "ping":
            return {"ok": True, "pong": True, "version": DAEMON_VERSION, "pid": os.getpid(), "worker_alive": self._worker.is_alive(), "pool_size": self.pool_size}
        if op == "status":
            return self.status_snapshot()
        if op == "relay":
            return self.handle_relay(params)
        if op == "reset":
            return self.handle_reset(params)
        if op == "shutdown":
            self._keep_tabs_on_exit = bool(params.get("keep_tabs"))
            self._stop_event.set()
            return {"ok": True, "stopping": True, "keep_tabs": self._keep_tabs_on_exit}
        return {"ok": False, "error_code": "UNKNOWN_OP", "error": f"Unknown daemon op: {op!r}"}

    def _handle_client(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(30.0)
            if (req := _read_json_line(conn)) is None:
                return
            if str(req.get("op") or "").lower() == "relay":
                tmo = int((req.get("params") or {}).get("timeout") or 240)
                conn.settimeout(max(90.0, float(tmo) * 2 + float(web_relay.resolve_stream_grace_seconds(tmo)) + 60.0))
            _write_json_line(conn, self._dispatch_request(req))
        except Exception as exc:
            with contextlib.suppress(OSError):
                _write_json_line(conn, {"ok": False, "error_code": getattr(exc, "error_code", "DAEMON_ERROR"), "auth_error": isinstance(exc, RelayDaemonAuthError), "upload_error": isinstance(exc, RelayDaemonUploadError), "error": str(exc)})
        finally:
            with contextlib.suppress(OSError):
                conn.close()

    def _idle_watchdog(self) -> None:
        if self.idle_ttl_s <= 0:
            return
        while not self._stop_event.wait(timeout=min(15.0, max(1.0, self.idle_ttl_s / 4.0))):
            with self._cond:
                idle_ok = self._active_relays == 0 and (time.monotonic() - self._last_activity_monotonic) >= self.idle_ttl_s
            if idle_ok:
                self._stop_event.set()
                break

    def serve_forever(self) -> None:
        self.sock_path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            self.sock_path.unlink(missing_ok=True)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(self.sock_path))
        os.chmod(self.sock_path, 0o600)
        srv.listen(16)
        srv.settimeout(1.0)
        self._server_sock = srv
        try:
            self._ensure_worker_alive()
            self._write_pid_file()
            if self.idle_ttl_s > 0:
                threading.Thread(target=self._idle_watchdog, name="agy-relay-watchdog", daemon=True).start()
            while not self._stop_event.is_set():
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    if self._stop_event.is_set():
                        break
                    raise
                threading.Thread(target=self._handle_client, args=(conn,), name="agy-relay-client", daemon=True).start()
        finally:
            self.stop(keep_tabs=self._keep_tabs_on_exit)

    def stop(self, *, keep_tabs: bool = False) -> None:
        self._stop_event.set()
        srv, self._server_sock = self._server_sock, None
        if srv is not None:
            with contextlib.suppress(OSError):
                srv.close()
        with contextlib.suppress(Exception):
            self._worker.stop(keep_tabs=keep_tabs, timeout=6.0)
        with contextlib.suppress(OSError):
            self.sock_path.unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            meta = _read_pid_metadata(self.pid_path)
            if meta is None or meta.get("pid") == os.getpid():
                self.pid_path.unlink(missing_ok=True)
        with self._cond:
            self._cond.notify_all()

def _cleanup_stale_daemon_files(sock_path: Path, pid_path: Path) -> None:
    if (meta := _read_pid_metadata(pid_path)) and isinstance(pid := meta.get("pid"), int) and _pid_alive(pid) and _pid_matches_relay_daemon(pid):
        return
    for p in (sock_path, pid_path):
        with contextlib.suppress(OSError):
            p.unlink(missing_ok=True)

def daemon_status(sock_path: Optional[Union[str, Path]] = None, *, timeout: float = 3.0) -> Dict[str, Any]:
    sock, pid_path = resolve_socket_path(sock_path), resolve_pid_path(sock_path)
    with contextlib.suppress(RelayDaemonError):
        if isinstance(st := _send_ipc_request(sock, {"op": "status"}, timeout=timeout), dict) and st.get("ok"):
            return st
    return {"ok": False, "running": False, "sock_path": str(sock), "pid_file": str(pid_path), "pid_meta": _read_pid_metadata(pid_path)}

def _probe_daemon_ready(sock: Path, timeout: float = 2.0) -> Optional[Dict[str, Any]]:
    with contextlib.suppress(RelayDaemonError):
        return daemon_status(sock, timeout=3.0) if _send_ipc_request(sock, {"op": "ping"}, timeout=timeout).get("ok") else None
    return None

def ensure_daemon_started(*, sock_path: Optional[Union[str, Path]] = None, pool_size: Optional[int] = None, idle_ttl_s: Optional[float] = None, default_gemini_url: str = web_relay.DEFAULT_GEMINI_URL, start_timeout: float = DEFAULT_START_TIMEOUT_SECONDS) -> Dict[str, Any]:
    sock, p_size, ttl = resolve_socket_path(sock_path), _resolve_pool_size(pool_size), _resolve_idle_ttl(idle_ttl_s)
    pid_path, log_path = resolve_pid_path(sock), resolve_log_path(sock)
    if (ready := _probe_daemon_ready(sock, timeout=2.0)) is not None:
        return ready
    lock_path = sock.with_suffix(".start.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as lk:
        if fcntl is not None:
            _bridge_util.flock_exclusive(lk.fileno())
        try:
            if (ready := _probe_daemon_ready(sock, timeout=2.0)) is not None:
                return ready
            _cleanup_stale_daemon_files(sock, pid_path)
            if not web_relay.is_ego_browser_available():
                raise RelayDaemonError("ego-browser binary is not available for warm relay daemon", error_code="EGO_UNAVAILABLE")
            cmd = [sys.executable, str(Path(__file__).resolve()), "serve", "--sock", str(sock), "--pool-size", str(p_size), "--idle-ttl", str(ttl), "--gemini-url", (default_gemini_url or web_relay.DEFAULT_GEMINI_URL)]
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log_fd, stderr=log_fd, start_new_session=True, close_fds=True)
            finally:
                os.close(log_fd)
            deadline = time.monotonic() + max(5.0, float(start_timeout))
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise RelayDaemonError(f"Warm relay daemon exited early (code={proc.returncode}); check {log_path}", error_code="START_FAILED")
                if (ready := _probe_daemon_ready(sock, timeout=1.5)) is not None:
                    return ready
                time.sleep(0.15)
            raise RelayDaemonError(f"Timed out after {start_timeout:.0f}s waiting for warm relay daemon startup; check {log_path}", error_code="START_TIMEOUT")
        finally:
            if fcntl is not None:
                _bridge_util.flock_unlock(lk.fileno())

def daemon_reset(*, sock_path: Optional[Union[str, Path]] = None, tab_id: Optional[str] = None, gemini_url: Optional[str] = None, timeout: float = 45.0) -> Dict[str, Any]:
    return _send_ipc_request(resolve_socket_path(sock_path), {"op": "reset", "params": {"tab_id": tab_id or "", "gemini_url": gemini_url or web_relay.DEFAULT_GEMINI_URL}}, timeout=timeout)

def daemon_stop(*, sock_path: Optional[Union[str, Path]] = None, keep_tabs: bool = False, timeout: float = 8.0) -> Dict[str, Any]:
    sock, pid_path = resolve_socket_path(sock_path), resolve_pid_path(sock_path if sock_path is not None else None)
    try:
        res = _send_ipc_request(sock, {"op": "shutdown", "params": {"keep_tabs": bool(keep_tabs)}}, timeout=max(2.0, min(timeout, 5.0)))
        dl = time.monotonic() + max(1.0, float(timeout))
        while time.monotonic() < dl and sock.exists():
            time.sleep(0.05)
        return {"ok": True, "stopped": True, "response": res}
    except RelayDaemonError:
        meta = _read_pid_metadata(pid_path)
        if meta and isinstance(pid := meta.get("pid"), int) and _pid_alive(pid) and _pid_matches_relay_daemon(pid):
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGTERM)
                dl = time.monotonic() + 3.0
                while time.monotonic() < dl and _pid_alive(pid):
                    time.sleep(0.05)
        _cleanup_stale_daemon_files(sock, pid_path)
        return {"ok": True, "stopped": True, "stale_cleaned": True}

def relay_via_warm_pool(task_id: str, task_text: str, *, snapshot_path: Optional[Path] = None, extra_attachments: Sequence[Path] = (), assets_out_dir: Optional[Path] = None, gemini_url: str = web_relay.DEFAULT_GEMINI_URL, model: str = "4 Neon", thinking: str = "XHigh", timeout: int = 240, tool_mode: str = "", skill_name: str = "", upload_timeout: float = 30.0, debug_upload: bool = False, sock_path: Optional[Union[str, Path]] = None, auto_start: bool = True, pool_size: Optional[int] = None, tab_id: Optional[str] = None, upload_stall_fast_fail_s: Optional[float] = None, bridge_root: Optional[Union[str, Path]] = None, priority: Optional[Union[int, str]] = None, caller_kind: Optional[str] = None) -> Dict[str, Any]:
    """Send a task over the persistent Warm Ego Lite Tab Pool daemon with fail-closed staging."""
    sock, target_url = resolve_socket_path(sock_path), (gemini_url or "").strip() or web_relay.DEFAULT_GEMINI_URL
    if auto_start:
        ensure_daemon_started(sock_path=sock, pool_size=pool_size, default_gemini_url=target_url)
    eff_caller = str(caller_kind or os.environ.get("AGY_BRIDGE_CALLER_KIND") or os.environ.get("AGY_BRIDGE_SOURCE") or "").strip()
    eff_prio = priority if priority is not None else ("background" if eff_caller.lower().startswith("swarm_sidecar") else None)
    with web_relay._stage_relay_attachments("agy_warm_upload_", snapshot_path, extra_attachments) as (specs, attach_chars):
        candidates = web_relay._build_harness_model_candidates(model)
        ipc_timeout = max(90.0, float(timeout) * max(2, len(candidates)) + float(web_relay.resolve_stream_grace_seconds(timeout)) + 60.0)
        started_at = time.monotonic()
        resp = _send_ipc_request(sock, {"op": "relay", "params": {"tab_id": tab_id or "", "task_id": task_id, "task_text": task_text, "attachments": [str(s["upload_path"]) for s in specs], "assets_out_dir": str(Path(assets_out_dir).expanduser().resolve()) if assets_out_dir is not None else "", "gemini_url": target_url, "model": model, "thinking": thinking, "timeout": int(timeout), "tool_mode": tool_mode or "", "skill_name": skill_name or "", "upload_timeout": float(upload_timeout), "upload_stall_fast_fail_s": float(web_relay.resolve_upload_stall_fast_fail_seconds(upload_stall_fast_fail_s)), "debug_upload": bool(debug_upload), **({"priority": eff_prio} if eff_prio is not None else {}), **({"caller_kind": eff_caller} if eff_caller else {})}}, timeout=ipc_timeout)
        web_relay._record_surface_guard_from_payload(resp, channel="ego-browser-warm", bridge_root=bridge_root)
        if not resp.get("ok"):
            err_msg = str(resp.get("error") or f"Warm pool relay failed ({task_id})")
            if resp.get("auth_error") or resp.get("error_code") == "AUTH_ERROR":
                raise RelayDaemonAuthError(err_msg, payload=resp)
            if resp.get("upload_error") or resp.get("error_code") == "UPLOAD_ERROR":
                raise RelayDaemonUploadError(err_msg, payload=resp)
            if resp.get("timeout_error") or resp.get("error_code") == "TIMEOUT_ERROR" or "timed out" in err_msg.lower():
                partial_md, chat_url = str(resp.get("partial_md") or "").strip(), web_relay.redact_ws_url(str(resp.get("chat_url") or "")) or ""
                partial_chars = int(resp.get("partial_chars") or len(partial_md))
                if "--timeout 300" not in err_msg or "pull-doc" not in err_msg or "submit --clipboard" not in err_msg:
                    err_msg = web_relay._format_timeout_recovery_hint(base_msg=err_msg, task_id=task_id, timeout_s=int(timeout), chat_url=chat_url, partial_chars=partial_chars)
                raise RelayDaemonTimeoutError(err_msg, partial_md=partial_md, partial_chars=partial_chars, chat_url=chat_url, timeout_s=int(timeout), task_id=task_id, payload=resp)
            raise RelayDaemonError(err_msg, error_code=str(resp.get("error_code") or "RELAY_ERROR"), payload=resp)
        result_md, saved_assets = str(resp.get("result_md") or "").strip(), [str(p) for p in (resp.get("saved_assets") or []) if str(p).strip()]
        if not result_md and not saved_assets:
            raise RelayDaemonError(f"Warm pool returned empty result ({task_id})")
        lat = resp.get("latency_s") if isinstance(resp.get("latency_s"), (int, float)) else max(0.0, time.monotonic() - started_at)
        out: Dict[str, Any] = {"result_md": result_md, "selected_model": str(resp.get("selected_model") or model), "fallback_used": bool(resp.get("fallback_used", False)), "model_skipped": bool(resp.get("model_skipped", False)), "spa_reset_used": bool(resp.get("spa_reset_used", False)), "reset_strategy": str(resp.get("reset_strategy") or ""), "tab_id": str(resp.get("tab_id") or "p1"), "wait_reason": str(resp.get("wait_reason") or ""), "recovered_on_quiescence": bool(resp.get("recovered_on_quiescence", False)), "possible_truncation": bool(resp.get("possible_truncation", False)), "stall_recovered": int(resp.get("stall_recovered", 0) or 0), "latency_s": round(float(lat), 3), "raw_chars": len(task_text) + attach_chars, "result_chars": len(result_md), "saved_assets": saved_assets, "chat_url": str(resp.get("chat_url") or ""), "gemini_url": target_url, "warm_pool": True}
        if (acct_idx := web_relay._extract_account_index(target_url)) is not None:
            out["account_index"] = acct_idx
        if isinstance(resp.get("timing_ms"), dict):
            out["timing_ms"] = resp["timing_ms"]
        return out

def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="relay-daemon", description="Persistent Warm Ego Lite Tab Pool daemon")
    sub = parser.add_subparsers(dest="subcommand", required=True)
    for name in ("serve", "status", "ping", "reset", "stop"):
        p = sub.add_parser(name)
        p.add_argument("--sock", default=None, help=f"Unix socket path (default: {DEFAULT_RELAY_SOCK})")
        if name == "serve":
            p.add_argument("--pool-size", type=int, default=None)
            p.add_argument("--idle-ttl", type=float, default=DEFAULT_IDLE_TTL_SECONDS)
            p.add_argument("--gemini-url", default=web_relay.DEFAULT_GEMINI_URL)
            p.add_argument("--no-prewarm", action="store_true", default=False)
        elif name == "reset":
            p.add_argument("--tab-id", default=None)
            p.add_argument("--gemini-url", default=web_relay.DEFAULT_GEMINI_URL)
        elif name == "stop":
            p.add_argument("--keep-tabs", action="store_true", default=False)
    args = parser.parse_args(argv)
    if args.subcommand == "serve":
        daemon = WarmPoolDaemon(sock_path=resolve_socket_path(args.sock), pool_size=args.pool_size, idle_ttl_s=args.idle_ttl, default_gemini_url=args.gemini_url, prewarm_on_start=not args.no_prewarm)
        signal.signal(signal.SIGTERM, lambda _s, _f: daemon.stop(keep_tabs=False))
        daemon.serve_forever()
        return 0
    res = (
        _send_ipc_request(resolve_socket_path(args.sock), {"op": "ping"}, timeout=2.0) if args.subcommand == "ping" else
        daemon_status(args.sock) if args.subcommand == "status" else
        daemon_reset(sock_path=args.sock, tab_id=args.tab_id, gemini_url=args.gemini_url) if args.subcommand == "reset" else
        daemon_stop(sock_path=args.sock, keep_tabs=bool(args.keep_tabs))
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0

if __name__ == "__main__":
    sys.exit(main())
