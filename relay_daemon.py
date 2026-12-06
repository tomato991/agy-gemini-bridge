#!/usr/bin/env python3
"""Persistent Warm Ego Lite Tab Pool daemon and UDS IPC client for agy-gemini-bridge.

Maintains a long-lived `ego-browser nodejs` worker holding `taskSpace('agy-bridge-warm-pool')`
and pages `p1..pN` over a private worker socket while exposing JSON-line IPC commands
(`ping`, `status`, `relay`, `reset`, `shutdown`) on a Unix Domain Socket.
"""

from __future__ import annotations

import argparse
import errno
try:
    import fcntl  # type: ignore[import-not-found]
except ImportError:
    fcntl = None  # type: ignore[assignment]
import json
import os
import queue
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

import gemini_dom_js  # noqa: E402
import network_profile  # noqa: E402
import web_relay  # noqa: E402
from web_relay import STREAM_SETTLE_TRACKER_JS, StreamSettleTracker  # noqa: E402

DAEMON_VERSION = "3.2.0"
TASK_SPACE_NAME = "agy-bridge-warm-pool"
DEFAULT_RUNTIME_DIR = Path("~/.local/share/agy-gemini-bridge")
DEFAULT_RELAY_SOCK = DEFAULT_RUNTIME_DIR / "relay.sock"
DEFAULT_POOL_SIZE = 1
MIN_POOL_SIZE = 1
MAX_POOL_SIZE = 8
DEFAULT_IDLE_TTL_SECONDS = 1800.0
MIN_IDLE_TTL_SECONDS = 0.0
MAX_IDLE_TTL_SECONDS = 86400.0
DEFAULT_START_TIMEOUT_SECONDS = 35.0
DEFAULT_IPC_TIMEOUT_SECONDS = 10.0
MAX_IPC_LINE_BYTES = 16 * 1024 * 1024

NEW_CHAT_SELECTORS = (
    'gem-nav-list-item[data-test-id="new-chat-button"] a',
    '[data-test-id="new-chat-button"] a[href]',
    'a[aria-label*="New chat" i][href*="/app"]',
    'a[data-test-id="side-nav-sparkle-button"]',
    'side-nav-action-button[data-test-id="new-chat-button"] button',
    'button[data-test-id="expanded-new-chat-button"]',
    '[data-test-id="start-new-conversation-button"]',
    'button[aria-label*="New chat" i]',
    'a[aria-label*="New chat" i]',
    'button[aria-label*="新对话"]',
    'a[aria-label*="新对话"]',
    '[data-test-id="new-chat-button"]',
)

class RelayDaemonError(web_relay.WebRelayError):
    """Base error raised by warm relay daemon operations."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "RELAY_ERROR",
        payload: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.payload = dict(payload) if isinstance(payload, dict) else {}

class RelayDaemonAuthError(RelayDaemonError, web_relay.WebRelayAuthError):
    """Fail-closed authentication or anti-bot error from a warm pool tab."""

    def __init__(
        self,
        message: str,
        *,
        payload: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message, error_code="AUTH_ERROR", payload=payload)

class RelayDaemonUploadError(RelayDaemonError, web_relay.WebRelayUploadError):
    """Fail-closed attachment upload error raised before prompt submission."""

    def __init__(
        self,
        message: str,
        *,
        payload: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message, error_code="UPLOAD_ERROR", payload=payload)


class RelayDaemonTimeoutError(RelayDaemonError, web_relay.WebRelayTimeoutError):
    """Timeout error raised by warm pool relay, preserving partial Markdown and chat_url."""

    def __init__(
        self,
        message: str,
        *,
        partial_md: str = "",
        partial_chars: Optional[int] = None,
        chat_url: str = "",
        timeout_s: Optional[int] = None,
        task_id: str = "",
        payload: Optional[Dict[str, Any]] = None,
    ) -> None:
        RelayDaemonError.__init__(
            self, message, error_code="TIMEOUT_ERROR", payload=payload
        )
        self.partial_md = str(partial_md or "")
        self.partial_chars = (
            int(partial_chars) if partial_chars is not None else len(self.partial_md)
        )
        self.chat_url = str(chat_url or "")
        self.timeout_s = int(timeout_s) if timeout_s is not None else None
        self.task_id = str(task_id or "")

from _bridge_util import _pid_alive, _utc_now_iso, make_atomic_text_writer as _make_atomic_text_writer

_atomic_write_text = _make_atomic_text_writer(0o600, fsync=True)

def resolve_socket_path(sock_path: Optional[Union[str, Path]] = None) -> Path:
    """Resolve the relay daemon Unix Domain Socket path."""
    if sock_path is not None and str(sock_path).strip():
        return Path(sock_path).expanduser().resolve()
    env_sock = os.environ.get("AGY_BRIDGE_RELAY_SOCK", "").strip()
    if env_sock:
        return Path(env_sock).expanduser().resolve()
    return DEFAULT_RELAY_SOCK.expanduser().resolve()

def resolve_pid_path(sock_path: Optional[Union[str, Path]] = None) -> Path:
    """Resolve the daemon PID file path paired with sock_path."""
    env_pid = os.environ.get("AGY_BRIDGE_RELAY_PID", "").strip()
    if env_pid and sock_path is None:
        return Path(env_pid).expanduser().resolve()
    sp = resolve_socket_path(sock_path)
    return sp.with_suffix(".pid")

def resolve_log_path(sock_path: Optional[Union[str, Path]] = None) -> Path:
    """Resolve the daemon log file path paired with sock_path."""
    sp = resolve_socket_path(sock_path)
    return sp.with_suffix(".log")

def _resolve_pool_size(pool_size: Optional[int] = None) -> int:
    raw = pool_size
    if raw is None:
        env_val = os.environ.get("AGY_BRIDGE_RELAY_POOL_SIZE", "").strip()
        if env_val:
            try:
                raw = int(env_val)
            except ValueError as exc:
                raise RelayDaemonError(f"Invalid AGY_BRIDGE_RELAY_POOL_SIZE: {env_val!r}") from exc
        else:
            raw = DEFAULT_POOL_SIZE
    val = int(raw)
    if not (MIN_POOL_SIZE <= val <= MAX_POOL_SIZE):
        raise RelayDaemonError(
            f"Invalid pool_size {val}: must be within [{MIN_POOL_SIZE}, {MAX_POOL_SIZE}]"
        )
    return val

def _resolve_idle_ttl(idle_ttl_s: Optional[float] = None) -> float:
    raw = idle_ttl_s
    if raw is None:
        env_val = os.environ.get("AGY_BRIDGE_RELAY_IDLE_TTL", "").strip()
        if env_val:
            try:
                raw = float(env_val)
            except ValueError as exc:
                raise RelayDaemonError(f"Invalid AGY_BRIDGE_RELAY_IDLE_TTL: {env_val!r}") from exc
        else:
            raw = DEFAULT_IDLE_TTL_SECONDS
    val = float(raw)
    if val != val or not (MIN_IDLE_TTL_SECONDS <= val <= MAX_IDLE_TTL_SECONDS):
        raise RelayDaemonError(
            f"Invalid idle_ttl_s {val}: must be within [{MIN_IDLE_TTL_SECONDS}, {MAX_IDLE_TTL_SECONDS}]"
        )
    return val

def _make_worker_socket_path(public_sock: Path) -> Path:
    """Create a short private worker Unix socket path staying safely under sun_path limits."""
    candidate = public_sock.with_name(f".{public_sock.stem}.{os.getpid()}.w.sock")
    if len(str(candidate).encode("utf-8")) <= 92:
        return candidate
    tmp_dir = Path(tempfile.gettempdir())
    return tmp_dir / f"agy-rw-{os.getpid()}-{uuid.uuid4().hex[:8]}.sock"


def _pid_matches_relay_daemon(pid: int) -> bool:
    """Verify a PID belongs to relay_daemon.py before sending termination signals."""
    proc_cmd = Path(f"/proc/{pid}/cmdline")
    if proc_cmd.is_file():
        try:
            raw = proc_cmd.read_bytes().decode("utf-8", errors="replace")
            return "relay_daemon.py" in raw
        except OSError:
            return False
    try:
        proc = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        return proc.returncode == 0 and "relay_daemon.py" in (proc.stdout or "")
    except Exception:
        return False

def _read_pid_metadata(pid_path: Path) -> Optional[Dict[str, Any]]:
    if not pid_path.is_file():
        return None
    try:
        raw = pid_path.read_text(encoding="utf-8", errors="replace").strip()
        if not raw:
            return None
        if raw.isdigit():
            return {"pid": int(raw)}
        parsed = json.loads(raw)
        if isinstance(parsed, dict) and isinstance(parsed.get("pid"), int):
            return parsed
    except Exception:
        return None
    return None

def _read_json_line(sock: socket.socket, max_bytes: int = MAX_IPC_LINE_BYTES) -> Optional[Dict[str, Any]]:
    buf = bytearray()
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            if not buf:
                return None
            break
        nl_idx = chunk.find(b"\n")
        if nl_idx >= 0:
            buf.extend(chunk[:nl_idx])
            break
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise RelayDaemonError(f"IPC message exceeded max size ({max_bytes} bytes)")
    text = buf.decode("utf-8", errors="replace").strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RelayDaemonError(f"Malformed IPC JSON frame: {exc}") from exc
    if not isinstance(obj, dict):
        raise RelayDaemonError("IPC JSON frame must be a JSON object")
    return obj

def _write_json_line(sock: socket.socket, payload: Dict[str, Any]) -> None:
    raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    sock.sendall(raw)

def _send_ipc_request(
    sock_path: Path,
    payload: Dict[str, Any],
    *,
    timeout: float = DEFAULT_IPC_TIMEOUT_SECONDS,
) -> Dict[str, Any]:
    if not sock_path.exists():
        raise RelayDaemonError(
            f"Warm relay daemon socket not found: {sock_path}",
            error_code="DAEMON_UNAVAILABLE",
        )
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(max(0.5, float(timeout)))
    try:
        sock.connect(str(sock_path))
        _write_json_line(sock, payload)
        resp = _read_json_line(sock)
        if resp is None:
            raise RelayDaemonError(
                "Warm relay daemon closed IPC connection without a response",
                error_code="DAEMON_EOF",
            )
        return resp
    except socket.timeout as exc:
        raise RelayDaemonError(
            f"Warm relay daemon IPC timed out after {timeout:.1f}s",
            error_code="IPC_TIMEOUT",
        ) from exc
    except OSError as exc:
        raise RelayDaemonError(
            f"Failed to communicate with warm relay daemon at {sock_path}: {exc}",
            error_code="DAEMON_UNAVAILABLE",
        ) from exc
    finally:
        try:
            sock.close()
        except OSError:
            pass

def _build_warm_pool_worker_script(
    *,
    worker_sock_path: str,
    task_space_name: str,
    pool_size: int,
    default_gemini_url: str,
    prewarm_on_start: bool = True,
) -> str:
    """Build the long-lived Node.js worker script for `ego-browser nodejs`.

    Every `page.evaluate(...)` invocation strictly uses the single-argument
    contract (`() => ...` or `({ ... }) => ..., { ... }`) required by Ego Lite.
    """
    template = r"""const fs = await import("node:fs");
const net = await import("node:net");
const path = await import("node:path");

const WORKER_SOCK_PATH = __WORKER_SOCK_PATH__;
const TASK_SPACE_NAME = __TASK_SPACE_NAME__;
const POOL_SIZE = __POOL_SIZE__;
const DEFAULT_GEMINI_URL = __DEFAULT_GEMINI_URL__;
const PREWARM_ON_START = __PREWARM_ON_START__;
const ENABLE_DROPZONE_UPLOAD = __ENABLE_DROPZONE_UPLOAD__;
const DROPZONE_MAX_BYTES = __DROPZONE_MAX_BYTES__;
const DROPZONE_CHUNK_B64_CHARS = __DROPZONE_CHUNK_B64_CHARS__;
const EXTRACT_JS_SRC = __EXTRACT_JS_SRC__;
const STREAM_SETTLE_JS_SRC = __STREAM_SETTLE_JS_SRC__;
const COMPOSER_DOM_JS_SRC = __COMPOSER_DOM_JS_SRC__;
const DROPZONE_JS_SRC = __DROPZONE_JS_SRC__;
const TAG_BASELINE_TURNS_JS_SRC = __TAG_BASELINE_TURNS_JS_SRC__;
const FIND_ACTIVE_TURN_JS_SRC = __FIND_ACTIVE_TURN_JS_SRC__;
const INSERT_JS_SRC = __INSERT_JS_SRC__;
const OPEN_MENU_JS_SRC = __OPEN_MENU_JS_SRC__;
const CLICK_ITEM_JS_SRC = __CLICK_ITEM_JS_SRC__;
const SCORE_INPUT_JS_SRC = __SCORE_INPUT_JS_SRC__;
const PROBE_UPLOAD_JS_SRC = __PROBE_UPLOAD_JS_SRC__;
const UPLOAD_PREVIEW_SELECTORS = __UPLOAD_PREVIEW_SELECTORS__;
const UPLOAD_ERROR_SELECTORS = __UPLOAD_ERROR_SELECTORS__;
const NEW_CHAT_SELECTORS = __NEW_CHAT_SELECTORS__;

const RESPONSE_SELECTORS = [
  "model-response .markdown",
  "message-content .markdown",
  "model-response",
  '[data-message-author-role="model"]',
];
const EDITOR_SELECTORS = [
  'rich-textarea div[role="textbox"]',
  'rich-textarea div[contenteditable="true"]',
  'div[contenteditable="true"][role="textbox"]',
  "textarea",
];

const pageNames = [];
for (let i = 1; i <= POOL_SIZE; i += 1) {
  pageNames.push("p" + String(i));
}

let task = null;
const pages = new Map();
const tabStates = new Map();

function initTabState(tabId) {
  const state = {
    tab_id: tabId,
    warm: false,
    healthy: true,
    active_model: "",
    active_thinking: "",
    gemini_url: DEFAULT_GEMINI_URL,
    chat_url: "",
    uses: 0,
    last_error: "",
    last_used_at: null,
  };
  tabStates.set(tabId, state);
  return state;
}

function invalidateTabState(tabId, errMsg) {
  const st = tabStates.get(tabId) || initTabState(tabId);
  st.warm = false;
  st.healthy = false;
  st.active_model = "";
  st.active_thinking = "";
  st.last_error = String(errMsg || "");
  return st;
}

async function checkAuth(page) {
  return await page.evaluate(() => {
    const u = (location.href || "").toLowerCase();
    if (
      u.includes("accounts.google.com") ||
      u.includes("/servicelogin") ||
      u.includes("/signin") ||
      u.includes("sorry/index")
    ) {
      return "redirect:" + location.href;
    }
    const authSel =
      'input[type="password"], iframe[src*="recaptcha"], iframe[src*="turnstile"], .g-recaptcha, #captcha-form';
    if (document.querySelector(authSel)) {
      return "auth_gate:" + location.href;
    }
    return "";
  });
}

async function waitOverlayChange(page, wantOpen, maxMs = 1500) {
  try {
    await page.waitForFunction(
      ({ open }) => {
        const pane = document.querySelector(
          '.cdk-overlay-pane [role="menuitemradio"], .cdk-overlay-pane [role="menuitem"], .cdk-overlay-pane button'
        );
        return open ? Boolean(pane) : !document.querySelector(".cdk-overlay-pane");
      },
      { open: Boolean(wantOpen) },
      { timeout: maxMs, polling: 50 }
    );
  } catch (_e) {}
}

async function gotoGemini(page, url) {
  try {
    await page.goto(url, { waitUntil: "commit", timeout: 45000 });
  } catch (err) {
    const msg = String(err && err.message ? err.message : err);
    if (!msg.includes("navigation committed")) {
      throw err;
    }
  }
}

async function waitReady(page, maxWaitMs = 35000) {
  const envTimeoutSec = Number(process.env.AGY_BRIDGE_READY_TIMEOUT_S || "");
  const effectiveWaitMs = Number.isFinite(envTimeoutSec) && envTimeoutSec > 0 ? envTimeoutSec * 1000 : maxWaitMs;
  const waitStartedAt = Date.now();
  const deadline = waitStartedAt + effectiveWaitMs;
  let boxFirstSeenAt = 0;
  let reloaded = false;
  while (Date.now() < deadline) {
    const auth = await checkAuth(page);
    if (auth) return { ok: false, reason: auth };
    const state = await page.evaluate(() => {
      const box = document.querySelector(
        'rich-textarea div[role="textbox"], rich-textarea div[contenteditable="true"], div[contenteditable="true"][role="textbox"]'
      );
      let modeBtn = document.querySelector('[data-test-id="bard-mode-menu-button"], button[aria-label*="mode" i]');
      if (!modeBtn) {
        const btns = Array.from(document.querySelectorAll("button"));
        modeBtn =
          btns.find((b) => {
            const r = b.getBoundingClientRect();
            if (r.width <= 0 || r.height <= 0) return false;
            const t = (b.innerText || "").trim();
            return /^(?:(?:gemini\s*)?(?:4\s*)?(?:neon|carbon|hydrogen|pro|thinking|fast))(?:\s|\n|$)/i.test(t);
          }) || null;
      }
      const boxVis = Boolean(box && box.getBoundingClientRect().width > 0 && box.getBoundingClientRect().height > 0);
      const modeVis = Boolean(
        modeBtn && modeBtn.getBoundingClientRect().width > 0 && modeBtn.getBoundingClientRect().height > 0
      );
      return {
        boxVis,
        modeVis,
        readyState: document.readyState || "",
        textLen: ((document.body && document.body.innerText) || "").trim().length,
      };
    });
    if (state.boxVis && state.modeVis) return { ok: true, reason: "" };
    if (state.boxVis) {
      if (!boxFirstSeenAt) boxFirstSeenAt = Date.now();
      else if (Date.now() - boxFirstSeenAt >= 2000) {
        return { ok: true, reason: "box_ready_mode_picker_deferred" };
      }
    } else {
      boxFirstSeenAt = 0;
      if (
        !reloaded &&
        Date.now() - waitStartedAt >= 15000 &&
        (state.readyState !== "complete" || state.textLen < 40)
      ) {
        reloaded = true;
        await page.reload({ waitUntil: "commit", timeout: 15000 }).catch(() =>
          page.evaluate(() => location.reload()).catch(() => {})
        );
        await page.waitForTimeout(500);
        continue;
      }
    }
    await page.waitForTimeout(150);
  }
  const auth = await checkAuth(page);
  if (auth) return { ok: false, reason: auth };
  const diag = await page.evaluate(() => {
    const els = Array.from(document.querySelectorAll('a[href*="accounts.google.com"], button, a'));
    const signinVis = els.some((el) => {
      const t = (el.innerText || "").trim().toLowerCase();
      const r = el.getBoundingClientRect();
      return r.width > 0 && r.height > 0 && (t === "sign in" || t === "登录");
    });
    const box = document.querySelector(
      'rich-textarea div[role="textbox"], rich-textarea div[contenteditable="true"], div[contenteditable="true"][role="textbox"]'
    );
    const modeBtn = document.querySelector('[data-test-id="bard-mode-menu-button"], button[aria-label*="mode" i]');
    return {
      signinVis,
      url: (location.href || "").slice(0, 120),
      readyState: document.readyState || "unknown",
      hasBox: Boolean(box),
      hasModeBtn: Boolean(modeBtn),
    };
  });
  if (diag.signinVis) return { ok: false, reason: "signin_required" };
  return {
    ok: false,
    reason: `timeout_waiting_for_gemini_ready(url=${diag.url},readyState=${diag.readyState},hasBox=${diag.hasBox},hasModeBtn=${diag.hasModeBtn})`,
  };
}

function isCustomGemUrl(url) {
  return String(url || "").includes("/gem/");
}

function accountPrefix(pathname) {
  const m = String(pathname || "").match(/^(\/u\/\d+)(?:\/|$)/);
  return m ? m[1] : "";
}

function sameGeminiRoute(curUrl, targetUrl) {
  try {
    const a = new URL(curUrl);
    const b = new URL(targetUrl);
    if (a.origin !== b.origin) return false;
    if (isCustomGemUrl(targetUrl)) {
      return a.pathname === b.pathname;
    }
    if (!/^(\/u\/\d+)?\/app(\/|$)/.test(a.pathname)) return false;
    return accountPrefix(a.pathname) === accountPrefix(b.pathname);
  } catch (_e) {
    return false;
  }
}

async function resetTabForNewChat(page, tabState, targetUrl) {
  const curUrl = await page.url().catch(() => "");
  const canTrySpa =
    Boolean(tabState.warm) &&
    Boolean(tabState.healthy) &&
    !isCustomGemUrl(targetUrl) &&
    sameGeminiRoute(curUrl, targetUrl);

  if (canTrySpa) {
    const preCheck = await page.evaluate(({ previewSelectors }) => {
      const box = document.querySelector(
        'rich-textarea div[role="textbox"], rich-textarea div[contenteditable="true"], div[contenteditable="true"][role="textbox"]'
      );
      const boxVis = Boolean(box && box.getBoundingClientRect().width > 0 && box.getBoundingClientRect().height > 0);
      const boxEmpty = !box || !((box.innerText || box.textContent || "").trim());
      const responses = document.querySelectorAll("model-response").length;
      let previews = 0;
      for (const sel of previewSelectors) {
        try {
          document.querySelectorAll(sel).forEach((el) => {
            const r = el.getBoundingClientRect();
            const st = getComputedStyle(el);
            if (r.width > 0 && r.height > 0 && st.display !== "none" && st.visibility !== "hidden") {
              previews += 1;
            }
          });
        } catch (_e) {}
      }
      const isBaseApp = /^(\/u\/\d+)?\/app\/?$/.test(location.pathname || "");
      return { boxVis, boxEmpty, responses, previews, isBaseApp };
    }, { previewSelectors: UPLOAD_PREVIEW_SELECTORS });

    if (preCheck && preCheck.boxVis && preCheck.boxEmpty && preCheck.responses === 0 && preCheck.previews === 0 && preCheck.isBaseApp) {
      return { spaResetUsed: true, strategy: "already_clean" };
    }

    const clickedNewChat = await page.evaluate(({ selectors }) => {
      for (const sel of selectors) {
        const nodes = Array.from(document.querySelectorAll(sel));
        for (const el of nodes) {
          const r = el.getBoundingClientRect();
          const st = getComputedStyle(el);
          const disabled =
            Boolean(el.disabled) ||
            el.getAttribute("aria-disabled") === "true" ||
            el.classList.contains("mat-mdc-button-disabled");
          if (r.width > 0 && r.height > 0 && st.display !== "none" && st.visibility !== "hidden" && !disabled) {
            el.click();
            return { clicked: true, selector: sel };
          }
        }
      }
      return { clicked: false, selector: "" };
    }, { selectors: NEW_CHAT_SELECTORS });

    if (clickedNewChat && clickedNewChat.clicked) {
      try {
        await page.waitForFunction(
          ({ previewSelectors }) => {
            const responses = document.querySelectorAll("model-response").length;
            if (responses !== 0) return false;
            const box = document.querySelector(
              'rich-textarea div[role="textbox"], rich-textarea div[contenteditable="true"], div[contenteditable="true"][role="textbox"]'
            );
            if (!box) return false;
            const r = box.getBoundingClientRect();
            if (r.width <= 0 || r.height <= 0) return false;
            for (const sel of previewSelectors) {
              try {
                const els = Array.from(document.querySelectorAll(sel));
                if (
                  els.some((el) => {
                    const pr = el.getBoundingClientRect();
                    const ps = getComputedStyle(el);
                    return pr.width > 0 && pr.height > 0 && ps.display !== "none" && ps.visibility !== "hidden";
                  })
                ) {
                  return false;
                }
              } catch (_e) {}
            }
            return true;
          },
          { previewSelectors: UPLOAD_PREVIEW_SELECTORS },
          { timeout: 4000, polling: 50 }
        );
        return { spaResetUsed: true, strategy: "spa_new_chat" };
      } catch (_eSpaTimeout) {
        // Fall through cleanly to gotoGemini
      }
    }
  }

  await gotoGemini(page, targetUrl);
  tabState.active_model = "";
  tabState.active_thinking = "";
  return {
    spaResetUsed: false,
    strategy: canTrySpa ? "goto_fallback" : "cold_goto",
  };
}

function modelMatchesLabel(curLabel, targetCand) {
  if (!curLabel || !targetCand) return false;
  const low = curLabel.toLowerCase();
  const bare = targetCand.toLowerCase().replace(/^4\s+/, "").trim();
  return low.includes(targetCand.toLowerCase()) || (bare.length > 0 && low.includes(bare));
}

async function selectModel(page, candList, thinkingLvl, cachedState) {
  const curLabel = await page.evaluate(() => {
    let btn = document.querySelector('[data-test-id="bard-mode-menu-button"]');
    if (!btn) {
      btn =
        Array.from(document.querySelectorAll("button")).find((b) => {
          const r = b.getBoundingClientRect();
          return (
            r.width > 0 &&
            r.height > 0 &&
            /^(?:(?:gemini\s*)?(?:4\s*)?(?:neon|carbon|hydrogen|pro|thinking|fast))(?:\s|\n|$)/i.test(
              (b.innerText || "").trim()
            )
          );
        }) || null;
    }
    return btn ? (btn.innerText || "").trim() : "";
  });

  const wantModel = candList[0] || "";
  const wantThink = (thinkingLvl || "").trim().toLowerCase();
  const modelAlreadyOk = modelMatchesLabel(curLabel, wantModel);
  const thinkAlreadyInLabel = !wantThink || new RegExp("\\b" + wantThink + "\\b", "i").test(curLabel || "");
  const cachedOk = Boolean(
    cachedState &&
      cachedState.model &&
      modelMatchesLabel(cachedState.model, wantModel) &&
      (!wantThink || (cachedState.thinking || "").toLowerCase() === wantThink)
  );
  if ((modelAlreadyOk && thinkAlreadyInLabel) || (modelAlreadyOk && cachedOk)) {
    return { pickedIdx: 0, pickedName: wantModel || curLabel, skipped: true };
  }

  const opened = await page.evaluate(() => {
    let btn = document.querySelector('[data-test-id="bard-mode-menu-button"]');
    if (!btn) {
      btn =
        Array.from(document.querySelectorAll("button")).find((b) => {
          const r = b.getBoundingClientRect();
          return (
            r.width > 0 &&
            r.height > 0 &&
            /^(?:(?:gemini\s*)?(?:4\s*)?(?:neon|carbon|hydrogen|pro|thinking|fast))(?:\s|\n|$)/i.test(
              (b.innerText || "").trim()
            )
          );
        }) || null;
    }
    if (!btn) return false;
    btn.click();
    return true;
  });
  if (!opened) {
    return { pickedIdx: 0, pickedName: curLabel || wantModel || "default", skipped: false };
  }
  await waitOverlayChange(page, true, 1200);

  let pickedIdx = 0;
  let pickedName = curLabel || wantModel || "default";
  if (!modelAlreadyOk) {
    for (let i = 0; i < candList.length; i += 1) {
      const cand = candList[i];
      const matched = await page.evaluate(({ target }) => {
        const items = Array.from(
          document.querySelectorAll(
            'gem-menu-item[role="menuitemradio"], [role="menuitemradio"], [role="menuitem"], [role="option"], button.mat-mdc-menu-item, .cdk-overlay-pane button'
          )
        );
        for (const el of items) {
          const r = el.getBoundingClientRect();
          const st = getComputedStyle(el);
          if (r.width <= 0 || r.height <= 0 || st.display === "none" || st.visibility === "hidden") continue;
          const txt = (el.innerText || el.textContent || "").trim().toLowerCase();
          if (txt.includes(target)) {
            el.click();
            return (el.innerText || el.textContent || "").trim();
          }
        }
        return "";
      }, { target: cand.toLowerCase() });
      if (matched) {
        pickedIdx = i;
        pickedName = cand;
        break;
      }
    }
  } else if (wantModel) {
    pickedName = wantModel;
  }

  if (wantThink) {
    const stillOpen = await page.evaluate(() =>
      Boolean(document.querySelector('.cdk-overlay-pane [role="menuitem"], .cdk-overlay-pane gem-menu-item'))
    );
    if (!stillOpen) {
      await page.evaluate(() => {
        const btn = document.querySelector('[data-test-id="bard-mode-menu-button"]');
        if (btn) btn.click();
      });
      await waitOverlayChange(page, true, 1000);
    }
    const openedSub = await page.evaluate(() => {
      const items = Array.from(
        document.querySelectorAll('.cdk-overlay-pane [role="menuitem"], .cdk-overlay-pane gem-menu-item')
      );
      const sub = items.find((el) => /thinking\s*level/i.test((el.innerText || "").trim()));
      if (sub) {
        sub.click();
        return true;
      }
      return false;
    });
    if (openedSub) {
      try {
        await page.waitForFunction(
          () =>
            Boolean(
              document.querySelector(
                '.submenu-container gem-menu-item[role="menuitemradio"], .cdk-overlay-pane [role="menuitemradio"]'
              )
            ),
          null,
          { timeout: 1000, polling: 40 }
        );
      } catch (_e) {}
      await page.evaluate(({ want }) => {
        const items = Array.from(
          document.querySelectorAll(
            '.submenu-container gem-menu-item[role="menuitemradio"], .cdk-overlay-pane [role="menuitemradio"], .cdk-overlay-pane [role="radio"], .cdk-overlay-pane button'
          )
        );
        for (const el of items) {
          const r = el.getBoundingClientRect();
          if (r.width <= 0 || r.height <= 0) continue;
          const firstLine = (el.innerText || el.textContent || "").trim().split("\n")[0].trim().toLowerCase();
          if (firstLine === want || new RegExp("\\b" + want + "\\b").test(firstLine)) {
            if (el.getAttribute("aria-checked") !== "true") el.click();
            return true;
          }
        }
        return false;
      }, { want: wantThink });
    }
  }

  await page.keyboard.press("Escape").catch(() => {});
  await waitOverlayChange(page, false, 600);
  return { pickedIdx, pickedName, skipped: false };
}

async function enableToolMode(page, modeName) {
  if (!modeName) return;
  const pattern = modeName === "create_image" ? "create image|生成图片" : modeName;
  const openedTools = await page.evaluate(() => {
    const btn = document.querySelector(
      'button[aria-label*="Upload & tools" i], button[aria-label*="上传和工具"], button[aria-label*="Tools" i]'
    );
    if (!btn) return false;
    btn.click();
    return true;
  });
  if (!openedTools) {
    try {
      await page.click('button[aria-label="Upload & tools"]', { label: "Open Upload & tools menu" });
    } catch (_e) {}
  }
  await page.waitForTimeout(500);
  const clicked = await page.evaluate(({ pat }) => {
    const re = new RegExp(pat, "i");
    const items = Array.from(
      document.querySelectorAll('.cdk-overlay-pane button, .cdk-overlay-pane [role="menuitem"], .cdk-overlay-pane [role="option"]')
    );
    for (const el of items) {
      const r = el.getBoundingClientRect();
      if (r.width <= 0 || r.height <= 0) continue;
      if (re.test((el.innerText || el.getAttribute("aria-label") || "").trim())) {
        el.click();
        return true;
      }
    }
    return false;
  }, { pat: pattern });
  if (!clicked) {
    await page.keyboard.press("Escape").catch(() => {});
  }
  await page.waitForTimeout(400);
}

async function uploadAttachments(page, filePaths, uploadTimeoutS, debugUpload, uploadStallFastFailS) {
  if (!filePaths || !filePaths.length) return;
  const auth0 = await checkAuth(page);
  if (auth0) throw new Error("AUTH_ERROR:" + auth0);

  let menuClicked = false;
  async function ensureUploadInput() {
    let probeInp = await page.evaluate(({ fnSrc }) => eval("(" + fnSrc + ")")(), { fnSrc: SCORE_INPUT_JS_SRC });
    if (!probeInp || !probeInp.found) {
      const opened = await page.evaluate(({ fnSrc }) => eval("(" + fnSrc + ")")(), { fnSrc: OPEN_MENU_JS_SRC });
      if (opened) {
        menuClicked = true;
        await waitOverlayChange(page, true, 1000);
        probeInp = await page.evaluate(({ fnSrc }) => eval("(" + fnSrc + ")")(), { fnSrc: SCORE_INPUT_JS_SRC });
      }
      if (!probeInp || !probeInp.found) {
        const dlInp = Date.now() + 5000;
        while (Date.now() < dlInp) {
          const clickedItem = await page.evaluate(({ fnSrc }) => eval("(" + fnSrc + ")")(), { fnSrc: CLICK_ITEM_JS_SRC });
          if (clickedItem) menuClicked = true;
          await page.waitForTimeout(120);
          probeInp = await page.evaluate(({ fnSrc }) => eval("(" + fnSrc + ")")(), { fnSrc: SCORE_INPUT_JS_SRC });
          if (probeInp && probeInp.found) break;
        }
      }
    }
    if (!probeInp || !probeInp.found) {
      throw new Error(
        `UPLOAD_ERROR:Could not locate compatible non-image file upload input (candidates=${probeInp ? probeInp.count : 0}, menu_clicked=${menuClicked}). The task was not submitted.`
      );
    }
    return probeInp;
  }

  async function waitUploadChipSettle(expectedSoFar, targetCount, deadlineMs) {
    await page.evaluate(
      ({ fnSrc, previewSelectors, errorSelectors, expected, wantCnt }) => {
        if (window.__agyUpState && typeof window.__agyUpState.cleanup === "function") {
          window.__agyUpState.cleanup();
        }
        const probe = eval("(" + fnSrc + ")");
        const state = {
          result: null,
          notify: null,
          lastSt: {},
          settleTimer: null,
          heartbeat: null,
          obs: null,
          cleanup: () => {
            if (state.settleTimer) clearTimeout(state.settleTimer);
            if (state.heartbeat) clearInterval(state.heartbeat);
            if (state.obs) state.obs.disconnect();
            state.settleTimer = null;
            state.heartbeat = null;
            state.obs = null;
          },
        };
        const finish = (ok) => {
          if (state.result) return;
          state.result = { settled: ok, state: state.lastSt };
          state.cleanup();
          if (typeof state.notify === "function") {
            const cb = state.notify;
            state.notify = null;
            cb(state.result);
          }
        };
        const check = () => {
          if (state.result) return;
          const st = probe({ previewSelectors, errorSelectors, expectedNames: expected });
          if (st && typeof st === "object") {
            state.lastSt = st;
            if (st.authError || st.errorText) {
              finish(false);
              return;
            }
            const cnt = Number(st.count || 0);
            const matched = Number(st.matchedCount || 0);
            const spins = Number(st.visSpins || 0);
            const enough = matched >= expected.length || cnt >= wantCnt;
            if (enough && cnt > 0 && spins === 0) {
              if (!state.settleTimer) state.settleTimer = setTimeout(() => finish(true), 120);
            } else if (state.settleTimer) {
              clearTimeout(state.settleTimer);
              state.settleTimer = null;
            }
          }
        };
        state.obs = new MutationObserver(() => check());
        state.obs.observe(document.body, { childList: true, subtree: true, attributes: true });
        state.heartbeat = setInterval(check, 200);
        window.__agyUpState = state;
        check();
      },
      {
        fnSrc: PROBE_UPLOAD_JS_SRC,
        previewSelectors: UPLOAD_PREVIEW_SELECTORS,
        errorSelectors: UPLOAD_ERROR_SELECTORS,
        expected: expectedSoFar,
        wantCnt: targetCount,
      }
    );

    let lastRes = { settled: false, state: {} };
    let lastProgressAt = Date.now();
    let prevCount = -1;
    let prevMatched = -1;
    let stalledFastFail = false;
    const stallMs = Math.max(500, (Number(uploadStallFastFailS) || 12) * 1000);
    const totalBudgetMs = Math.max(5, Number(uploadTimeoutS) || 30) * 1000;
    while (Date.now() < deadlineMs) {
      const remTotalMs = Math.max(100, deadlineMs - Date.now());
      const remStallMs = stallMs < totalBudgetMs ? Math.max(100, lastProgressAt + stallMs - Date.now()) : remTotalMs;
      const sliceMs = Math.min(8000, remTotalMs, remStallMs);
      const step = await page.evaluate(
        ({ maxSliceMs }) =>
          new Promise((resolve) => {
            const s = window.__agyUpState;
            if (!s) return resolve({ settled: false, state: {} });
            if (s.result) return resolve(s.result);
            const t = setTimeout(() => {
              if (s.notify === done) s.notify = null;
              resolve({ pending: true, state: s.lastSt });
            }, maxSliceMs);
            const done = (payload) => {
              clearTimeout(t);
              resolve(payload);
            };
            s.notify = done;
          }),
        { maxSliceMs: sliceMs }
      );
      if (step && step.state) {
        lastRes.state = step.state;
        const cNow = Number(step.state.count || 0);
        const mNow = Number(step.state.matchedCount || 0);
        if (cNow > prevCount || mNow > prevMatched) {
          prevCount = cNow;
          prevMatched = mNow;
          lastProgressAt = Date.now();
        }
      }
      if (step && !step.pending) {
        lastRes = step;
        break;
      }
      const stNow = lastRes.state || {};
      const enoughNow = Number(stNow.matchedCount || 0) >= expectedSoFar.length || Number(stNow.count || 0) >= targetCount;
      if (!enoughNow && stallMs < totalBudgetMs && Date.now() - lastProgressAt >= stallMs) {
        stalledFastFail = true;
        break;
      }
    }
    await page.evaluate(() => {
      if (window.__agyUpState && typeof window.__agyUpState.cleanup === "function") {
        window.__agyUpState.cleanup();
      }
      window.__agyUpState = null;
    }).catch(() => {});
    const st = lastRes.state || {};
    if (st.authError) throw new Error("AUTH_ERROR:" + st.authError);
    if (st.errorText) throw new Error("UPLOAD_ERROR:Gemini attachment upload failed: " + st.errorText);
    return { settled: Boolean(lastRes.settled), stalled: stalledFastFail, state: st };
  }

  async function tryDropzoneAndPaste(fileIdx, fp, expectedSoFar, baselineCount) {
    if (!ENABLE_DROPZONE_UPLOAD) return { ok: false, info: { skipped: "disabled" } };
    let fileSize = 0;
    try {
      fileSize = fs.statSync(fp).size;
    } catch (e) {
      return { ok: false, info: { skipped: "stat_error:" + String(e) } };
    }
    if (fileSize > DROPZONE_MAX_BYTES) {
      return { ok: false, info: { skipped: "oversize", size: fileSize } };
    }
    const b64Full = fs.readFileSync(fp).toString("base64");
    const displayName = path.basename(String(fp));
    const ext = path.extname(displayName).toLowerCase();
    const mimeMap = {
      ".txt": "text/plain",
      ".md": "text/markdown",
      ".json": "application/json",
      ".py": "text/x-python",
      ".js": "application/javascript",
      ".ts": "text/plain",
      ".csv": "text/csv",
      ".pdf": "application/pdf",
      ".png": "image/png",
      ".jpg": "image/jpeg",
      ".jpeg": "image/jpeg",
      ".webp": "image/webp",
    };
    const mimeType = mimeMap[ext] || "text/plain";
    const uploadKey = "wp_" + fileIdx + "_" + displayName;

    const probeOnce = async () =>
      await page.evaluate(
        ({ fnSrc, previewSelectors, errorSelectors, expected }) => {
          const fn = eval("(" + fnSrc + ")");
          return fn({ previewSelectors, errorSelectors, expectedNames: expected });
        },
        {
          fnSrc: PROBE_UPLOAD_JS_SRC,
          previewSelectors: UPLOAD_PREVIEW_SELECTORS,
          errorSelectors: UPLOAD_ERROR_SELECTORS,
          expected: expectedSoFar,
        }
      );

    const preSt = await probeOnce();
    let effBaseline = baselineCount;
    if (preSt && typeof preSt === "object") {
      effBaseline = Math.max(effBaseline, Number(preSt.count || 0));
    }

    const pollDz = async (budgetMs) => {
      const dl = Date.now() + budgetMs;
      let lastSt = {};
      while (Date.now() <= dl) {
        const st = await probeOnce();
        if (st && typeof st === "object") {
          lastSt = st;
          if (st.authError) throw new Error("AUTH_ERROR:" + st.authError);
          if (st.errorText) throw new Error("UPLOAD_ERROR:Gemini attachment upload failed: " + st.errorText);
          const cnt = Number(st.count || 0);
          const spins = Number(st.visSpins || 0);
          if (cnt > effBaseline && spins === 0) {
            return { settled: true, state: st };
          }
        }
        await page.waitForTimeout(150);
      }
      return { settled: false, state: lastSt };
    };

    try {
      for (let off = 0; off === 0 || off < b64Full.length; off += DROPZONE_CHUNK_B64_CHARS) {
        const chunk = b64Full.slice(off, off + DROPZONE_CHUNK_B64_CHARS);
        await page.evaluate(
          ({ fnSrc, key, chunkStr, reset }) => {
            const dz = eval("(" + fnSrc + ")")();
            return dz.appendChunk(key, chunkStr, reset);
          },
          { fnSrc: DROPZONE_JS_SRC, key: uploadKey, chunkStr: chunk, reset: off === 0 }
        );
      }
      const dropRes = await page.evaluate(
        ({ fnSrc, key, name, mime }) => {
          const dz = eval("(" + fnSrc + ")")();
          return dz.dispatchDrop(key, name, mime);
        },
        { fnSrc: DROPZONE_JS_SRC, key: uploadKey, name: displayName, mime: mimeType }
      );
      if (dropRes && dropRes.ok) {
        const dSettle = await pollDz(2000);
        if (dSettle.settled) return { ok: true, state: dSettle.state };
      }
      const pasteRes = await page.evaluate(
        ({ fnSrc, key, name, mime }) => {
          const dz = eval("(" + fnSrc + ")")();
          return dz.dispatchPaste(key, name, mime);
        },
        { fnSrc: DROPZONE_JS_SRC, key: uploadKey, name: displayName, mime: mimeType }
      );
      if (pasteRes && pasteRes.ok) {
        const pSettle = await pollDz(1500);
        if (pSettle.settled) return { ok: true, state: pSettle.state };
      }
      return { ok: false, info: { drop: dropRes, paste: pasteRes } };
    } finally {
      await page.evaluate(
        ({ fnSrc, key }) => {
          const dz = eval("(" + fnSrc + ")")();
          return dz.clearCache(key);
        },
        { fnSrc: DROPZONE_JS_SRC, key: uploadKey }
      ).catch(() => {});
    }
  }

  const allExpected = filePaths.map((p) => path.basename(String(p)));
  let settledCount = 0;
  let firstProbe = null;
  let firstHandledByDz = false;
  try {
    firstProbe = await ensureUploadInput();
  } catch (errFirst) {
    const msgFirst = String(errFirst && errFirst.message ? errFirst.message : errFirst);
    if (!msgFirst.startsWith("UPLOAD_ERROR:Could not locate compatible")) throw errFirst;
    const dz0 = await tryDropzoneAndPaste(0, filePaths[0], allExpected.slice(0, 1), 0);
    if (!dz0.ok) {
      throw new Error(msgFirst + " [dropzone=" + JSON.stringify(dz0.info || {}) + "]");
    }
    settledCount = Number((dz0.state && dz0.state.count) || 1);
    firstHandledByDz = true;
  }
  if (filePaths.length > 1 && firstProbe && firstProbe.selectedMultiple) {
    await page.setInputFiles('input[type="file"][data-agy-idx="0"]', filePaths);
    await page.keyboard.press("Escape").catch(() => {});
    const deadline = Date.now() + Math.max(5, Number(uploadTimeoutS) || 30) * 1000;
    const res = await waitUploadChipSettle(allExpected, allExpected.length, deadline);
    if (!res.settled) {
      const diag = [
        `path=${res.state.urlPath || "/"}`,
        `accept=${JSON.stringify(firstProbe.selectedAccept || "")}`,
        `multiple=true`,
        `file_index=batch/${filePaths.length}`,
        `candidates=${firstProbe.count || 0}`,
        `menu_clicked=${menuClicked}`,
        `preview_count=${res.state.count || 0}`,
        `spinner_count=${res.state.visSpins || 0}`,
      ];
      if (debugUpload && res.state.errorText) {
        diag.push(`alert=${JSON.stringify(res.state.errorText)}`);
      }
      const prefix = res.stalled ? "upload_stall: " : "";
      throw new Error(
        `UPLOAD_ERROR:${prefix}Timed out waiting for uploader-file-preview chip to settle (${diag.join(", ")}). The task was not submitted.`
      );
    }
    return;
  }

  if (!firstHandledByDz) {
    settledCount = 0;
  }
  for (let fileIdx = firstHandledByDz ? 1 : 0; fileIdx < filePaths.length; fileIdx += 1) {
    const expectedSoFar = allExpected.slice(0, fileIdx + 1);
    let probeInp = null;
    if (fileIdx === 0 && firstProbe) {
      probeInp = firstProbe;
    } else {
      try {
        probeInp = await ensureUploadInput();
      } catch (errStep) {
        const msgStep = String(errStep && errStep.message ? errStep.message : errStep);
        if (!msgStep.startsWith("UPLOAD_ERROR:Could not locate compatible")) throw errStep;
        const dzStep = await tryDropzoneAndPaste(fileIdx, filePaths[fileIdx], expectedSoFar, settledCount);
        if (!dzStep.ok) {
          throw new Error(msgStep + " [dropzone=" + JSON.stringify(dzStep.info || {}) + "]");
        }
        settledCount = Number((dzStep.state && dzStep.state.count) || Math.max(settledCount + 1, fileIdx + 1));
        continue;
      }
    }
    await page.setInputFiles('input[type="file"][data-agy-idx="0"]', [filePaths[fileIdx]]);
    await page.keyboard.press("Escape").catch(() => {});

    const targetCount = Math.max(settledCount + 1, fileIdx + 1);
    const deadline = Date.now() + Math.max(5, Number(uploadTimeoutS) || 30) * 1000;
    const res = await waitUploadChipSettle(expectedSoFar, targetCount, deadline);
    if (!res.settled) {
      const diag = [
        `path=${res.state.urlPath || "/"}`,
        `accept=${JSON.stringify(probeInp.selectedAccept || "")}`,
        `multiple=${Boolean(probeInp.selectedMultiple)}`,
        `file_index=${fileIdx + 1}/${filePaths.length}`,
        `candidates=${probeInp.count || 0}`,
        `menu_clicked=${menuClicked}`,
        `preview_count=${res.state.count || 0}`,
        `spinner_count=${res.state.visSpins || 0}`,
      ];
      if (debugUpload && res.state.errorText) {
        diag.push(`alert=${JSON.stringify(res.state.errorText)}`);
      }
      const prefix = res.stalled ? "upload_stall: " : "";
      throw new Error(
        `UPLOAD_ERROR:${prefix}Timed out waiting for uploader-file-preview chip to settle (${diag.join(", ")}). The task was not submitted.`
      );
    }
    settledCount = Number(res.state.count || targetCount);
  }
}

async function insertAndSend(page, text) {
  const canary = "<!-- AGY_EOF_" + Math.random().toString(16).slice(2, 10) + Date.now().toString(16).slice(-4) + " -->";
  const payload = text ? (String(text).trimEnd().endsWith(canary) ? String(text) : String(text) + "\n\n" + canary) : canary;
  const insRes = await page.evaluate(
    ({ fnSrc, selectors, txt }) => {
      const fn = eval("(" + fnSrc + ")");
      return fn({ selectors, text: txt });
    },
    { fnSrc: INSERT_JS_SRC, selectors: EDITOR_SELECTORS, txt: payload }
  );
  const pastedText = insRes && typeof insRes.text === "string" ? insRes.text : "";
  if (!insRes || !insRes.ok || !pastedText.trimEnd().endsWith(canary)) {
    await page.evaluate(({ selectors }) => {
      const ordered = ["rich-textarea .ql-editor", ".ql-editor"].concat(selectors || []);
      for (const s of ordered) {
        const el = document.querySelector(s);
        if (!el) continue;
        el.focus();
        if (el.tagName && el.tagName.toLowerCase() === "textarea") {
          el.value = "";
        } else {
          el.textContent = "";
        }
        break;
      }
    }, { selectors: EDITOR_SELECTORS }).catch(() => {});
    const encoder = new TextEncoder();
    let chunk = "";
    let chunkBytes = 0;
    for (const ch of payload) {
      const cb = encoder.encode(ch).length;
      if (chunk && chunkBytes + cb > 16384) {
        await page.keyboard.insertText(chunk);
        chunk = ch;
        chunkBytes = cb;
      } else {
        chunk += ch;
        chunkBytes += cb;
      }
    }
    if (chunk) {
      await page.keyboard.insertText(chunk);
    }
    const readBack = await page.evaluate(({ selectors }) => {
      const ordered = ["rich-textarea .ql-editor", ".ql-editor"].concat(selectors || []);
      for (const s of ordered) {
        const el = document.querySelector(s);
        if (!el) continue;
        if (el.tagName && el.tagName.toLowerCase() === "textarea") return el.value || "";
        return el.innerText !== undefined ? el.innerText : (el.textContent || "");
      }
      return "";
    }, { selectors: EDITOR_SELECTORS });
    if (!String(readBack || "").trimEnd().endsWith(canary)) {
      throw new Error("Prompt injection truncated or missing EOF canary (" + canary + "); refusing to click Send.");
    }
  }
  try {
    await page.waitForFunction(
      ({ domSrc }) => {
        const domMod = eval("(" + domSrc + ")")();
        return Boolean(domMod.findSendButton());
      },
      { domSrc: COMPOSER_DOM_JS_SRC },
      { timeout: 800, polling: 30 }
    );
  } catch (_e) {}
  const initialCount = await page.evaluate(() => document.querySelectorAll("model-response").length);
  await page.evaluate(
    ({ fnSrc, selectors }) => {
      const fn = eval("(" + fnSrc + ")");
      return fn({ selectors });
    },
    { fnSrc: TAG_BASELINE_TURNS_JS_SRC, selectors: RESPONSE_SELECTORS }
  ).catch(() => {});
  const clicked = await page.evaluate(
    ({ domSrc }) => {
      const domMod = eval("(" + domSrc + ")")();
      return domMod.clickSendButton();
    },
    { domSrc: COMPOSER_DOM_JS_SRC }
  );
  if (!clicked) {
    const canEnter = await page.evaluate(
      ({ domSrc }) => {
        const domMod = eval("(" + domSrc + ")")();
        return domMod.canDispatchEnter();
      },
      { domSrc: COMPOSER_DOM_JS_SRC }
    );
    if (canEnter) {
      await page.keyboard.press("Enter");
    }
  }
  return initialCount;
}

async function saveGeneratedAssets(page, minIndex, outDir) {
  if (!outDir) return [];
  const imgs = await page.evaluate(({ idx }) => {
    const nodes = document.querySelectorAll("model-response");
    if (!nodes || nodes.length <= idx) return [];
    const latest = nodes[nodes.length - 1];
    const found = [];
    const seen = new Set();
    for (const img of latest.querySelectorAll("img")) {
      const src = img.currentSrc || img.src || "";
      if (!src || seen.has(src)) continue;
      const w = img.naturalWidth || img.getBoundingClientRect().width || 0;
      const h = img.naturalHeight || img.getBoundingClientRect().height || 0;
      if (w < 150 || h < 100) continue;
      seen.add(src);
      found.push({ src, alt: img.alt || "", w, h });
    }
    return found;
  }, { idx: minIndex });

  if (!imgs.length) return [];
  fs.mkdirSync(outDir, { recursive: true });
  const saved = [];
  for (let i = 0; i < imgs.length; i += 1) {
    const item = imgs[i];
    const num = String(i + 1).padStart(2, "0");
    let ext = ".png";
    if (item.src.startsWith("data:image/jpeg")) ext = ".jpg";
    else if (item.src.startsWith("data:image/webp")) ext = ".webp";
    const dest = path.join(outDir, `gemini_asset_${num}${ext}`);
    try {
      if (item.src.startsWith("data:image/")) {
        const b64 = item.src.split(",")[1] || "";
        fs.writeFileSync(dest, Buffer.from(b64, "base64"));
        saved.push(dest);
      } else {
        let fetched = false;
        if (!item.src.startsWith("blob:")) {
          try {
            const resp = await page.fetch(item.src, { saveAs: dest, timeout: 25000 });
            if (resp && resp.ok && fs.existsSync(dest) && fs.statSync(dest).size > 200) {
              saved.push(dest);
              fetched = true;
            }
          } catch (_e) {}
        }
        if (!fetched && item.src.startsWith("blob:")) {
          try {
            const cUrl = await page.evaluate(({ imgUrl }) => {
              const im = Array.from(document.querySelectorAll("model-response img")).find(
                (x) => (x.currentSrc || x.src || "") === imgUrl
              );
              if (!im || !im.naturalWidth || !im.naturalHeight) return "";
              const c = document.createElement("canvas");
              c.width = im.naturalWidth;
              c.height = im.naturalHeight;
              c.getContext("2d").drawImage(im, 0, 0);
              return c.toDataURL("image/png");
            }, { imgUrl: item.src });
            if (cUrl && cUrl.includes(",")) {
              fs.writeFileSync(dest, Buffer.from(cUrl.split(",")[1], "base64"));
              if (fs.statSync(dest).size > 200) {
                saved.push(dest);
                fetched = true;
              }
            }
          } catch (_eCanvas) {}
        }
        if (!fetched) {
          try {
            const dlBtn = await page.evaluate(() =>
              Boolean(document.querySelector('model-response button[aria-label="Download full size image"]'))
            );
            if (dlBtn && i === 0) {
              const dlPromise = page.waitForEvent("download", { timeout: 20000 });
              await page.click('model-response button[aria-label="Download full size image"]', {
                label: "Download full size generated image",
              });
              const dl = await dlPromise;
              await dl.saveAs(dest);
              if (fs.existsSync(dest) && fs.statSync(dest).size > 200) {
                saved.push(dest);
                fetched = true;
              }
            }
          } catch (_eDl) {}
        }
        if (!fetched) {
          const dataUrl = await page.evaluate(async ({ imgUrl }) => {
            try {
              const r = await fetch(imgUrl, imgUrl.startsWith("blob:") ? {} : { credentials: "include" });
              if (!r.ok) return "";
              const blob = await r.blob();
              return await new Promise((resolve) => {
                const fr = new FileReader();
                fr.onloadend = () => resolve(typeof fr.result === "string" ? fr.result : "");
                fr.readAsDataURL(blob);
              });
            } catch (_e) {
              return "";
            }
          }, { imgUrl: item.src });
          if (dataUrl && dataUrl.includes(",")) {
            const b64 = dataUrl.split(",")[1];
            fs.writeFileSync(dest, Buffer.from(b64, "base64"));
            if (fs.statSync(dest).size > 200) saved.push(dest);
          }
        }
      }
    } catch (_err) {}
  }
  return saved;
}

async function waitResponseEventDriven(page, initialCount, tid, deadline, firstTokenDeadline, hasFallback, toolMode) {
  await page.evaluate(
    ({ minIdx, tid: taskId, firstTokRemainingMs, canFallback, tMode, settleJsSrc, domJsSrc, findTurnJsSrc }) => {
      if (window.__agyWaitState && typeof window.__agyWaitState.cleanup === "function") {
        window.__agyWaitState.cleanup();
      }
      const settleMod = eval("(" + settleJsSrc + ")")();
      const domMod = eval("(" + domJsSrc + ")")();
      const findTurnFn = eval("(" + findTurnJsSrc + ")");
      const tracker = settleMod.createStreamSettleTracker({
        baselineCount: minIdx,
        minStableHits: 3,
        minStableSpanMs: 2000,
      });
      const headerRe = new RegExp(
        "(?:^|\\n)(?:#\\s*)?Result:\\s*" + taskId.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "(?:\\s|\\n|$)"
      );
      const firstTokElapsedDeadline = Date.now() + Math.max(5000, firstTokRemainingMs);
      const state = {
        result: null,
        notify: null,
        lastSig: "",
        lastChangedAt: Date.now(),
        lastProbe: {},
        debounceTimer: null,
        heartbeat: null,
        obs: null,
        obsRoot: null,
        sample: null,
        cleanup: () => {
          if (state.debounceTimer) clearTimeout(state.debounceTimer);
          if (state.heartbeat) clearInterval(state.heartbeat);
          if (state.obs) state.obs.disconnect();
          state.debounceTimer = null;
          state.heartbeat = null;
          state.obs = null;
          state.obsRoot = null;
        },
      };

      const sample = () => {
        const nodes = document.querySelectorAll("model-response");
        const stopActive = Boolean(domMod.isStopActive());
        const spinners = Array.from(
          document.querySelectorAll('[role="progressbar"], .loading-indicator, mat-spinner')
        );
        const hasSpinner = spinners.some((sp) => {
          const r = sp.getBoundingClientRect();
          const s = getComputedStyle(sp);
          return r.width > 0 && r.height > 0 && s.display !== "none" && s.visibility !== "hidden";
        });
        const activeTurn = findTurnFn({ selectors: ["model-response"] });
        const hasTaggedTurn = Boolean(activeTurn && activeTurn.found && activeTurn.mode !== "no_baseline");
        const latest = hasTaggedTurn ? nodes[activeTurn.index] : (nodes.length > minIdx ? nodes[nodes.length - 1] : null);
        const activeIdx = latest ? (hasTaggedTurn ? activeTurn.index : (nodes.length - 1)) : -1;
        const effCount = latest ? Math.max(nodes.length, minIdx + 1) : nodes.length;
        let err = false;
        let len = 0;
        let imgCnt = 0;
        let svgCnt = 0;
        let sig = "";
        let unclosedFence = false;
        let hasHeader = false;
        let hasActions = false;
        if (latest) {
          const text = settleMod.extractCleanResponseText(latest);
          const t = (latest.innerText || latest.textContent || "").trim();
          len = text.length;
          unclosedFence = settleMod.hasUnclosedCodeFence(text);
          imgCnt = Array.from(latest.querySelectorAll("img")).filter((im) => (im.naturalWidth || 0) >= 150).length;
          svgCnt = Array.from(latest.querySelectorAll("svg[viewBox]")).filter(
            (sv) => !sv.closest("button, mat-icon, model-thoughts, .thoughts-container")
          ).length;
          sig = len + ":" + imgCnt + ":" + svgCnt + ":" + text.slice(0, 64) + ":" + text.slice(-80);
          hasHeader = text.includes("# Result: " + taskId) || headerRe.test(text);
          const actBtns = Array.from(
            latest.querySelectorAll(
              'button[aria-label*="Copy" i], button[aria-label*="复制"], button[data-test-id="copy-button"], message-actions button, .response-footer button'
            )
          );
          hasActions = actBtns.some((b) => {
            const r = b.getBoundingClientRect();
            const s = getComputedStyle(b);
            return r.width > 0 && r.height > 0 && s.display !== "none" && s.visibility !== "hidden";
          });
          const low = t.toLowerCase();
          if (
            t.length < 280 &&
            (low.includes("sorry, something went wrong") ||
              low.includes("something went wrong") ||
              low.includes("i encountered an error doing what you asked") ||
              low.includes("could you try again") ||
              low.includes("i'm having a hard time fulfilling your request"))
          ) {
            err = true;
          }
        }
        const alerts = Array.from(document.querySelectorAll('[role="alert"], .error-message'));
        for (const a of alerts) {
          const r = a.getBoundingClientRect();
          const at = (a.innerText || "").toLowerCase();
          if (r.width > 0 && at.length < 280 && (at.includes("something went wrong") || at.includes("encountered an error") || at.includes("hard time fulfilling"))) {
            err = true;
          }
        }
        return { count: effCount, activeIdx, stopActive, err, len, imgCnt, svgCnt, sig, unclosedFence, hasHeader, hasSpinner, hasActions };
      };
      state.sample = sample;

      const finish = (payload) => {
        if (state.result) return;
        state.result = payload;
        state.cleanup();
        if (typeof state.notify === "function") {
          const cb = state.notify;
          state.notify = null;
          cb(payload);
        }
      };

      const resolveObsRoot = () =>
        document.querySelector(".conversation-container, infinite-scroller, main") || document.body;

      const attachObs = () => {
        if (state.obs) state.obs.disconnect();
        if (!state.obsRoot || !state.obsRoot.isConnected) {
          state.obsRoot = resolveObsRoot();
        }
        if (state.obsRoot) {
          state.obs = new MutationObserver(schedule);
          state.obs.observe(state.obsRoot, { childList: true, subtree: true, characterData: true, attributes: false });
        }
      };

      const evaluateNow = () => {
        if (state.result) return;
        if (!state.obsRoot || !state.obsRoot.isConnected) {
          attachObs();
        }
        const p = sample();
        state.lastProbe = p;
        const now = Date.now();
        if (p.err) {
          finish({ status: "upstream_error", probe: p });
          return;
        }
        if (p.sig !== state.lastSig) {
          state.lastSig = p.sig;
          state.lastChangedAt = now;
        }
        const quietMs = now - state.lastChangedAt;
        const snap = tracker.update({
          count: p.count,
          stopActive: p.stopActive,
          hasSpinner: p.hasSpinner,
          imgCnt: p.imgCnt,
          svgCnt: p.svgCnt,
          len: p.len,
          sig: p.sig,
          unclosedFence: p.unclosedFence,
          now,
          requireImg: tMode === "create_image",
        });
        if (canFallback && p.count <= minIdx && now >= firstTokElapsedDeadline) {
          finish({ status: "first_token_stall", probe: p });
          return;
        }
        if (snap.settled) {
          finish({
            status: "done",
            reason: p.hasActions ? "action_bar" : "stream_settle",
            quiescenceRecovered: false,
            possibleTruncation: Boolean(snap.possibleTruncation),
            stallRecovered: Number(snap.stallRecovered || 0),
            probe: p,
          });
          return;
        }
        if (p.count > minIdx && !p.hasSpinner && snap.hasContent && (p.hasHeader || p.len >= 80)) {
          const fallbackQuietMs = p.hasHeader ? 5000 : 10000;
          if (quietMs >= fallbackQuietMs) {
            finish({
              status: "done",
              reason: "quiescence",
              quiescenceRecovered: true,
              possibleTruncation: Boolean(tracker.possibleTruncation),
              stallRecovered: Number(tracker.stallRecovered || 0),
              probe: p,
            });
            return;
          }
        }
      };

      const schedule = () => {
        if (state.result) return;
        if (state.debounceTimer) clearTimeout(state.debounceTimer);
        state.debounceTimer = setTimeout(evaluateNow, 100);
      };

      attachObs();
      state.heartbeat = setInterval(evaluateNow, 250);
      window.__agyWaitState = state;
      evaluateNow();
    },
    {
      minIdx: initialCount,
      tid,
      firstTokRemainingMs: Math.max(1000, firstTokenDeadline - Date.now()),
      canFallback: hasFallback,
      tMode: toolMode,
      settleJsSrc: STREAM_SETTLE_JS_SRC,
      domJsSrc: COMPOSER_DOM_JS_SRC,
      findTurnJsSrc: FIND_ACTIVE_TURN_JS_SRC,
    }
  );

  let waitRes = null;
  while (Date.now() < deadline) {
    const sliceMs = Math.min(8000, Math.max(400, deadline - Date.now()));
    const step = await page.evaluate(
      ({ maxSliceMs }) =>
        new Promise((resolve) => {
          const s = window.__agyWaitState;
          if (!s) return resolve({ status: "timeout", probe: {} });
          if (s.result) return resolve(s.result);
          const t = setTimeout(() => {
            if (s.notify === done) s.notify = null;
            resolve({ pending: true, probe: s.lastProbe || {} });
          }, maxSliceMs);
          const done = (payload) => {
            clearTimeout(t);
            resolve(payload);
          };
          s.notify = done;
        }),
      { maxSliceMs: sliceMs }
    );
    if (step && !step.pending) {
      waitRes = step;
      break;
    }
  }

  if (!waitRes) {
    waitRes = await page.evaluate(() => {
      const s = window.__agyWaitState;
      if (s && s.result) return s.result;
      const p = s && typeof s.sample === "function" ? s.sample() : {};
      const quietMs = s ? Date.now() - s.lastChangedAt : 0;
      if (s && p.count > 0 && p.hasHeader && !p.stopActive && !p.hasSpinner && quietMs >= 3000) {
        return { status: "done", reason: "deadline_header_quiescent", quiescenceRecovered: true, probe: p };
      }
      return { status: p.stopActive ? "mid_stream_timeout" : "timeout", probe: p };
    }).catch(() => ({ status: "timeout", probe: {} }));
  }

  await page.evaluate(() => {
    if (window.__agyWaitState && typeof window.__agyWaitState.cleanup === "function") {
      window.__agyWaitState.cleanup();
    }
    window.__agyWaitState = null;
  }).catch(() => {});

  return waitRes || { status: "timeout", probe: {} };
}

async function handleRelay(params) {
  const started = Date.now();
  const tabId = String(params.tab_id || "p1");
  const taskId = String(params.task_id || "");
  const taskText = String(params.task_text || "");
  const targetUrl = String(params.gemini_url || DEFAULT_GEMINI_URL);
  const candidates = Array.isArray(params.candidates) && params.candidates.length ? params.candidates : ["4 Neon", "4 Carbon", "4 Hydrogen"];
  const thinking = String(params.thinking || "High");
  const timeoutS = Math.max(15, Number(params.timeout) || 240);
  const retryTimeoutS = timeoutS < 300 ? 300 : (timeoutS < 900 ? Math.min(900, Math.ceil((timeoutS + 120) / 60) * 60) : timeoutS);
  const uploadTimeoutS = Math.max(5, Number(params.upload_timeout) || 30);
  const uploadStallFastFailS = Math.max(0.5, Number(params.upload_stall_fast_fail_s) || 12);
  const debugUpload = Boolean(params.debug_upload);
  const toolMode = String(params.tool_mode || "");
  const attachments = Array.isArray(params.attachments) ? params.attachments : [];
  const assetsOutDir = String(params.assets_out_dir || "");

  const page = pages.get(tabId);
  if (!page) {
    return {
      ok: false,
      error_code: "TAB_NOT_FOUND",
      auth_error: false,
      upload_error: false,
      tab_id: tabId,
      tab_invalidated: false,
      error: "Warm pool tab not initialized: " + tabId,
    };
  }
  const tabState = tabStates.get(tabId) || initTabState(tabId);

  try {
    const tNewChatStart = Date.now();
    const resetInfo = await resetTabForNewChat(page, tabState, targetUrl);
    const tNewChatEnd = Date.now();

    const tReadyStart = Date.now();
    const r0 = await waitReady(page, 45000);
    const tReadyEnd = Date.now();
    if (!r0.ok) {
      const isAuth = ["redirect:", "auth_gate:", "signin_required"].some((k) => r0.reason.includes(k));
      invalidateTabState(tabId, r0.reason);
      return {
        ok: false,
        error_code: isAuth ? "AUTH_ERROR" : "READY_TIMEOUT",
        auth_error: isAuth,
        upload_error: false,
        tab_id: tabId,
        tab_invalidated: true,
        error: r0.reason,
        tab_state: tabState,
      };
    }

    tabState.warm = true;
    tabState.healthy = true;
    tabState.gemini_url = targetUrl;

    let idx = 0;
    let lastErr = "";
    let newChatMs = Math.max(0, tNewChatEnd - tNewChatStart);
    let readyMs = Math.max(0, tReadyEnd - tReadyStart);

    while (idx < candidates.length) {
      if (idx > 0) {
        const tRetryResetStart = Date.now();
        await gotoGemini(page, targetUrl);
        newChatMs += Math.max(0, Date.now() - tRetryResetStart);
        const tRetryReadyStart = Date.now();
        const rNext = await waitReady(page, 45000);
        readyMs += Math.max(0, Date.now() - tRetryReadyStart);
        if (!rNext.ok) {
          const isAuth = ["redirect:", "auth_gate:", "signin_required"].some((k) => rNext.reason.includes(k));
          invalidateTabState(tabId, rNext.reason);
          return {
            ok: false,
            error_code: isAuth ? "AUTH_ERROR" : "READY_TIMEOUT",
            auth_error: isAuth,
            upload_error: false,
            tab_id: tabId,
            tab_invalidated: true,
            error: rNext.reason,
            tab_state: tabState,
          };
        }
        tabState.active_model = "";
        tabState.active_thinking = "";
      }

      const cachedState = tabState.active_model
        ? { model: tabState.active_model, thinking: tabState.active_thinking }
        : null;

      const tModelStart = Date.now();
      const { pickedIdx, pickedName, skipped } = await selectModel(page, candidates.slice(idx), thinking, cachedState);
      const tModelEnd = Date.now();
      tabState.active_model = pickedName;
      tabState.active_thinking = thinking;

      const actualIdx = idx + pickedIdx;
      const fallbackUsed = actualIdx > 0 || pickedName.toLowerCase() !== candidates[0].toLowerCase();

      if (toolMode) {
        await enableToolMode(page, toolMode);
      }

      const tUploadStart = Date.now();
      if (attachments.length) {
        await uploadAttachments(page, attachments, uploadTimeoutS, debugUpload, uploadStallFastFailS);
      }
      const tUploadEnd = Date.now();

      const tSendStart = Date.now();
      const initialCount = await insertAndSend(page, taskText);
      const tSendEnd = Date.now();

      const attemptStart = Date.now();
      const deadline = attemptStart + timeoutS * 1000;
      const hasFallback = actualIdx + 1 < candidates.length;
      const isSlowTier = /xhigh/i.test(thinking || "") || /neon/i.test(pickedName || candidates[0] || "");
      const firstTokenLimitMs = isSlowTier
        ? Math.max(150000, Math.floor(timeoutS * 600))
        : Math.min(60000, Math.floor(timeoutS * 450));
      const firstTokenDeadline = attemptStart + firstTokenLimitMs;

      const waitOut = await waitResponseEventDriven(
        page,
        initialCount,
        taskId,
        deadline,
        firstTokenDeadline,
        hasFallback,
        toolMode
      );
      const tLlmEnd = Date.now();

      if (waitOut.status === "upstream_error") {
        lastErr = "Upstream Gemini error on model " + pickedName;
        idx = actualIdx + 1;
        continue;
      }
      if (waitOut.status === "first_token_stall") {
        await page.evaluate(
          ({ domSrc }) => {
            const domMod = eval("(" + domSrc + ")")();
            domMod.clickStopButton();
          },
          { domSrc: COMPOSER_DOM_JS_SRC }
        );
        lastErr = "First-token stall on model " + pickedName + ", cascading to fallback";
        idx = actualIdx + 1;
        continue;
      }
      if (waitOut.status === "mid_stream_timeout") {
        let partialMd = "";
        try {
          partialMd = await page.evaluate(
            ({ fnSrc, selectors, minIdx }) => {
              const fn = eval("(" + fnSrc + ")");
              return (fn({ selectors, minIndex: minIdx }) || "").trim();
            },
            { fnSrc: EXTRACT_JS_SRC, selectors: RESPONSE_SELECTORS, minIdx: initialCount }
          );
        } catch (_e) {}
        const chatUrl = await Promise.resolve(page.url()).catch(() => "");
        invalidateTabState(tabId, "mid_stream_timeout");
        return {
          ok: false,
          error_code: "TIMEOUT_ERROR",
          timeout_error: true,
          auth_error: false,
          upload_error: false,
          tab_id: tabId,
          tab_invalidated: true,
          partial_md: partialMd,
          partial_chars: partialMd.length,
          chat_url: chatUrl,
          error:
            "Timed out mid-stream while Gemini was still generating (" +
            taskId +
            "). Retry with --timeout " + retryTimeoutS + "; chat_url=" +
            (chatUrl || "<unavailable>") +
            ". If Web Gemini finished in Chrome, recover via `agy-bridge pull-doc --task-id " +
            taskId +
            " --latest --collect` or Copy + `agy-bridge submit --task-id " +
            taskId +
            " --clipboard && agy-bridge collect --task-id " +
            taskId +
            "`.",
          tab_state: tabState,
        };
      }

      const extractMinIdx = (waitOut.probe && typeof waitOut.probe.activeIdx === "number" && waitOut.probe.activeIdx >= 0) ? waitOut.probe.activeIdx : initialCount;
      const tExtractStart = Date.now();
      const resultMd = await page.evaluate(
        ({ fnSrc, selectors, minIdx }) => {
          const fn = eval("(" + fnSrc + ")");
          return (fn({ selectors, minIndex: minIdx }) || "").trim();
        },
        { fnSrc: EXTRACT_JS_SRC, selectors: RESPONSE_SELECTORS, minIdx: extractMinIdx }
      );
      const savedAssets = await saveGeneratedAssets(page, extractMinIdx, assetsOutDir);
      const tExtractEnd = Date.now();

      if (!resultMd && !savedAssets.length) {
        const chatUrl = await Promise.resolve(page.url()).catch(() => "");
        invalidateTabState(tabId, "empty_response");
        return {
          ok: false,
          error_code: "TIMEOUT_ERROR",
          timeout_error: true,
          auth_error: false,
          upload_error: false,
          tab_id: tabId,
          tab_invalidated: true,
          partial_md: "",
          partial_chars: 0,
          chat_url: chatUrl,
          error:
            "Timed out waiting for Gemini response via warm pool (" +
            taskId +
            "). Retry with --timeout " + retryTimeoutS + "; chat_url=" +
            (chatUrl || "<unavailable>") +
            ". Recover via `agy-bridge pull-doc --task-id " +
            taskId +
            " --latest --collect` or `agy-bridge submit --task-id " +
            taskId +
            " --clipboard && agy-bridge collect --task-id " +
            taskId +
            "`.",
          tab_state: tabState,
        };
      }

      const chatUrl = await page.url().catch(() => "");
      tabState.uses += 1;
      tabState.chat_url = chatUrl;
      tabState.last_error = "";
      tabState.last_used_at = new Date().toISOString();

      const totalMs = Math.max(0, tExtractEnd - started);
      return {
        ok: true,
        tab_id: tabId,
        spa_reset_used: Boolean(resetInfo.spaResetUsed),
        reset_strategy: String(resetInfo.strategy || ""),
        result_md: resultMd || ("# Result: " + taskId + "\n\nGenerated " + savedAssets.length + " visual asset(s).\n"),
        selected_model: pickedName,
        fallback_used: fallbackUsed,
        model_skipped: Boolean(skipped),
        wait_reason: String(waitOut.reason || ""),
        recovered_on_quiescence: Boolean(waitOut.quiescenceRecovered),
        possible_truncation: Boolean(waitOut.possibleTruncation),
        stall_recovered: Number(waitOut.stallRecovered || 0),
        latency_s: Math.round((totalMs / 1000) * 1000) / 1000,
        timing_ms: {
          new_chat_ms: newChatMs,
          ready_ms: readyMs,
          model_ms: Math.max(0, tModelEnd - tModelStart),
          upload_ms: Math.max(0, tUploadEnd - tUploadStart),
          send_ms: Math.max(0, tSendEnd - tSendStart),
          llm_and_wait_ms: Math.max(0, tLlmEnd - attemptStart),
          extract_ms: Math.max(0, tExtractEnd - tExtractStart),
          total_ms: totalMs,
        },
        saved_assets: savedAssets,
        chat_url: chatUrl,
        tab_state: tabState,
      };
    }

    invalidateTabState(tabId, lastErr || "all_model_candidates_failed");
    return {
      ok: false,
      error_code: "RELAY_ERROR",
      auth_error: false,
      upload_error: false,
      tab_id: tabId,
      tab_invalidated: true,
      error: lastErr || "All Gemini model candidates failed",
      tab_state: tabState,
    };
  } catch (err) {
    const msg = String(err && err.message ? err.message : err);
    if (msg.startsWith("AUTH_ERROR:")) {
      const clean = msg.slice("AUTH_ERROR:".length);
      invalidateTabState(tabId, clean);
      return {
        ok: false,
        error_code: "AUTH_ERROR",
        auth_error: true,
        upload_error: false,
        tab_id: tabId,
        tab_invalidated: true,
        error: clean,
        tab_state: tabState,
      };
    }
    if (msg.startsWith("UPLOAD_ERROR:")) {
      const clean = msg.slice("UPLOAD_ERROR:".length);
      invalidateTabState(tabId, clean);
      try {
        await gotoGemini(page, targetUrl);
      } catch (_eReset) {}
      return {
        ok: false,
        error_code: "UPLOAD_ERROR",
        auth_error: false,
        upload_error: true,
        tab_id: tabId,
        tab_invalidated: true,
        error: clean,
        tab_state: tabState,
      };
    }
    invalidateTabState(tabId, msg);
    return {
      ok: false,
      error_code: "RELAY_ERROR",
      auth_error: false,
      upload_error: false,
      tab_id: tabId,
      tab_invalidated: true,
      error: msg,
      tab_state: tabState,
    };
  }
}

async function handleReset(params) {
  const targetTab = params && params.tab_id ? String(params.tab_id) : "";
  const targetUrl = String((params && params.gemini_url) || DEFAULT_GEMINI_URL);
  const ids = targetTab ? [targetTab] : pageNames.slice();
  const results = {};

  for (const tid of ids) {
    const page = pages.get(tid);
    const st = tabStates.get(tid) || initTabState(tid);
    if (!page) {
      results[tid] = { ok: false, error: "tab_missing" };
      continue;
    }
    st.active_model = "";
    st.active_thinking = "";
    st.last_error = "";
    try {
      await gotoGemini(page, targetUrl);
      const r = await waitReady(page, 45000);
      if (!r.ok) {
        const isAuth = ["redirect:", "auth_gate:", "signin_required"].some((k) => r.reason.includes(k));
        invalidateTabState(tid, r.reason);
        results[tid] = { ok: false, auth_error: isAuth, error: r.reason };
      } else {
        st.warm = true;
        st.healthy = true;
        st.gemini_url = targetUrl;
        st.chat_url = await page.url().catch(() => "");
        results[tid] = { ok: true, chat_url: st.chat_url };
      }
    } catch (err) {
      const msg = String(err && err.message ? err.message : err);
      invalidateTabState(tid, msg);
      results[tid] = { ok: false, error: msg };
    }
  }
  return { ok: true, reset: results, tabs: Object.fromEntries(tabStates.entries()) };
}

function sendFrame(conn, frame) {
  if (!conn || conn.destroyed) return;
  conn.write(JSON.stringify(frame) + "\n");
}

let keepTabsOnFinish = [];
let shuttingDown = false;
let resolveExit = null;
const exitPromise = new Promise((resolve) => {
  resolveExit = resolve;
});

function triggerExit(keepList) {
  if (shuttingDown) return;
  shuttingDown = true;
  keepTabsOnFinish = Array.isArray(keepList) ? keepList.slice() : [];
  if (resolveExit) resolveExit();
}

process.on("SIGTERM", () => triggerExit([]));
process.on("SIGINT", () => triggerExit([]));

try {
  task = await taskSpace(TASK_SPACE_NAME);
  for (const tabId of pageNames) {
    const p = task.page(tabId);
    pages.set(tabId, p);
    const st = initTabState(tabId);
    if (PREWARM_ON_START) {
      try {
        await gotoGemini(p, DEFAULT_GEMINI_URL);
        const ready = await waitReady(p, 45000);
        if (ready.ok) {
          st.warm = true;
          st.healthy = true;
          st.chat_url = await p.url().catch(() => "");
        } else {
          invalidateTabState(tabId, ready.reason);
        }
      } catch (err) {
        invalidateTabState(tabId, err && err.message ? err.message : String(err));
      }
    }
  }

  const conn = await new Promise((resolve, reject) => {
    const s = net.createConnection(WORKER_SOCK_PATH);
    s.once("connect", () => resolve(s));
    s.once("error", reject);
  });

  sendFrame(conn, {
    event: "ready",
    worker_pid: process.pid,
    task_space: TASK_SPACE_NAME,
    tabs: Object.fromEntries(tabStates.entries()),
  });

  let recvBuf = "";
  conn.on("data", (chunk) => {
    recvBuf += chunk.toString("utf8");
    let nl;
    while ((nl = recvBuf.indexOf("\n")) >= 0) {
      const line = recvBuf.slice(0, nl).trim();
      recvBuf = recvBuf.slice(nl + 1);
      if (!line) continue;
      let req;
      try {
        req = JSON.parse(line);
      } catch (_e) {
        continue;
      }
      const reqId = req.req_id || "";
      const op = String(req.op || "");
      const params = req.params || {};

      if (op === "ping") {
        sendFrame(conn, {
          req_id: reqId,
          ok: true,
          worker_pid: process.pid,
          tabs: Object.fromEntries(tabStates.entries()),
        });
      } else if (op === "status") {
        sendFrame(conn, {
          req_id: reqId,
          ok: true,
          worker_pid: process.pid,
          task_space: TASK_SPACE_NAME,
          tabs: Object.fromEntries(tabStates.entries()),
        });
      } else if (op === "relay") {
        handleRelay(params)
          .then((res) => sendFrame(conn, { req_id: reqId, ...res }))
          .catch((err) =>
            sendFrame(conn, {
              req_id: reqId,
              ok: false,
              error_code: "RELAY_ERROR",
              auth_error: false,
              upload_error: false,
              tab_id: String(params.tab_id || "p1"),
              tab_invalidated: true,
              error: String(err && err.message ? err.message : err),
            })
          );
      } else if (op === "reset") {
        handleReset(params)
          .then((res) => sendFrame(conn, { req_id: reqId, ...res }))
          .catch((err) =>
            sendFrame(conn, {
              req_id: reqId,
              ok: false,
              error: String(err && err.message ? err.message : err),
            })
          );
      } else if (op === "shutdown") {
        const keepRequested = Boolean(params.keep_tabs);
        const keepList = keepRequested
          ? pageNames.filter((name) => {
              const st = tabStates.get(name);
              return Boolean(st && st.healthy);
            })
          : [];
        sendFrame(conn, { req_id: reqId, ok: true, keep: keepList });
        setTimeout(() => {
          try {
            conn.end();
          } catch (_e) {}
          triggerExit(keepList);
        }, 30);
      } else {
        sendFrame(conn, { req_id: reqId, ok: false, error: "Unsupported worker op: " + op });
      }
    }
  });

  conn.on("close", () => triggerExit([]));
  conn.on("error", () => triggerExit([]));

  await exitPromise;
} finally {
  if (task) {
    try {
      await task.finish({ keep: keepTabsOnFinish });
    } catch (_e) {}
  }
}
"""
    replacements = {
        "__WORKER_SOCK_PATH__": json.dumps(worker_sock_path),
        "__TASK_SPACE_NAME__": json.dumps(task_space_name),
        "__POOL_SIZE__": str(int(pool_size)),
        "__DEFAULT_GEMINI_URL__": json.dumps(default_gemini_url),
        "__PREWARM_ON_START__": "true" if prewarm_on_start else "false",
        "__ENABLE_DROPZONE_UPLOAD__": "true" if web_relay._dropzone_upload_enabled() else "false",
        "__DROPZONE_MAX_BYTES__": str(web_relay.DROPZONE_MAX_BYTES),
        "__DROPZONE_CHUNK_B64_CHARS__": str(web_relay.DROPZONE_CHUNK_B64_CHARS),
        "__EXTRACT_JS_SRC__": json.dumps(web_relay.EXTRACT_RESPONSE_MARKDOWN_JS.strip()),
        "__STREAM_SETTLE_JS_SRC__": json.dumps(STREAM_SETTLE_TRACKER_JS.strip()),
        "__COMPOSER_DOM_JS_SRC__": json.dumps(gemini_dom_js.COMPOSER_CONTROLS_JS.strip()),
        "__DROPZONE_JS_SRC__": json.dumps(gemini_dom_js.DROPZONE_UPLOAD_JS.strip()),
        "__TAG_BASELINE_TURNS_JS_SRC__": json.dumps(gemini_dom_js.TAG_BASELINE_TURNS_JS.strip()),
        "__FIND_ACTIVE_TURN_JS_SRC__": json.dumps(gemini_dom_js.FIND_ACTIVE_TURN_JS.strip()),
        "__INSERT_JS_SRC__": json.dumps(web_relay.INSERT_TEXT_JS.strip()),
        "__OPEN_MENU_JS_SRC__": json.dumps(web_relay.OPEN_UPLOAD_MENU_JS.strip()),
        "__CLICK_ITEM_JS_SRC__": json.dumps(web_relay.CLICK_UPLOAD_FILES_MENU_ITEM_JS.strip()),
        "__SCORE_INPUT_JS_SRC__": json.dumps(web_relay.SCORE_AND_MARK_FILE_INPUT_JS.strip()),
        "__PROBE_UPLOAD_JS_SRC__": json.dumps(web_relay.PROBE_UPLOAD_STATE_JS.strip()),
        "__UPLOAD_PREVIEW_SELECTORS__": json.dumps(list(web_relay.UPLOAD_PREVIEW_SELECTORS)),
        "__UPLOAD_ERROR_SELECTORS__": json.dumps(list(web_relay.UPLOAD_ERROR_SELECTORS)),
        "__NEW_CHAT_SELECTORS__": json.dumps(list(NEW_CHAT_SELECTORS)),
    }
    for key, val in replacements.items():
        template = template.replace(key, val)
    return template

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
        if "warm" in info:
            self.warm = bool(info["warm"])
        if "healthy" in info:
            self.healthy = bool(info["healthy"])
        if "active_model" in info:
            self.active_model = str(info.get("active_model") or "")
        if "active_thinking" in info:
            self.active_thinking = str(info.get("active_thinking") or "")
        if "gemini_url" in info and info.get("gemini_url"):
            self.gemini_url = str(info["gemini_url"])
        if "chat_url" in info:
            self.chat_url = str(info.get("chat_url") or "")
        if "uses" in info:
            try:
                self.uses = int(info["uses"])
            except (TypeError, ValueError):
                pass
        if "last_error" in info:
            self.last_error = str(info.get("last_error") or "")
        if "last_used_at" in info and info.get("last_used_at"):
            self.last_used_at = str(info["last_used_at"])

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tab_id": self.tab_id,
            "busy": self.busy,
            "warm": self.warm,
            "healthy": self.healthy,
            "active_model": self.active_model,
            "active_thinking": self.active_thinking,
            "gemini_url": self.gemini_url,
            "chat_url": self.chat_url,
            "uses": self.uses,
            "last_error": self.last_error,
            "last_used_at": self.last_used_at,
            "active_task_id": self.active_task_id,
        }

class WarmPoolWorkerClient:
    """Manages a single long-lived `ego-browser nodejs` worker process over private UDS."""

    def __init__(
        self,
        *,
        public_sock: Path,
        pool_size: int,
        default_gemini_url: str,
        prewarm_on_start: bool = True,
    ) -> None:
        self.public_sock = public_sock
        self.pool_size = pool_size
        self.default_gemini_url = default_gemini_url
        self.prewarm_on_start = prewarm_on_start

        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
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
        self._alive = False
        self._worker_pid: Optional[int] = None

    @property
    def worker_pid(self) -> Optional[int]:
        if self._worker_pid is not None:
            return self._worker_pid
        return self._proc.pid if self._proc is not None else None

    def is_alive(self) -> bool:
        with self._lock:
            return bool(self._alive and self._proc is not None and self._proc.poll() is None and self._conn is not None)

    def start(self, startup_timeout: float = 60.0) -> Dict[str, Any]:
        ego_bin = web_relay._resolve_ego_browser_bin()
        if ego_bin is None:
            raise RelayDaemonError(
                "ego-browser binary is not installed or executable; check PATH or AGY_BRIDGE_EGO_BROWSER",
                error_code="EGO_UNAVAILABLE",
            )

        self.stop(keep_tabs=False, timeout=5.0)

        worker_sock = _make_worker_socket_path(self.public_sock)
        worker_sock.parent.mkdir(parents=True, exist_ok=True)
        try:
            worker_sock.unlink(missing_ok=True)
        except OSError:
            pass

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(worker_sock))
        os.chmod(worker_sock, 0o600)
        srv.listen(1)
        srv.settimeout(max(5.0, float(startup_timeout)))

        script = _build_warm_pool_worker_script(
            worker_sock_path=str(worker_sock),
            task_space_name=TASK_SPACE_NAME,
            pool_size=self.pool_size,
            default_gemini_url=self.default_gemini_url,
            prewarm_on_start=self.prewarm_on_start,
        )

        self._stderr_tail = []
        self._ready_event.clear()
        self._ready_payload = None

        worker_env, _ = network_profile.build_worker_subprocess_env(route="gemini")
        proc = subprocess.Popen(
            [str(ego_bin), "nodejs"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
            env=worker_env,
        )
        assert proc.stdin is not None
        try:
            proc.stdin.write(script)
            proc.stdin.flush()
            proc.stdin.close()
        except OSError as exc:
            self._cleanup_failed_start(proc, srv, worker_sock)
            raise RelayDaemonError(f"Failed feeding script to ego-browser worker: {exc}") from exc

        self._stderr_thread = threading.Thread(
            target=self._drain_pipes,
            args=(proc,),
            name="agy-relay-worker-logs",
            daemon=True,
        )
        self._stderr_thread.start()

        try:
            conn, _ = srv.accept()
        except socket.timeout as exc:
            tail = " | ".join(self._stderr_tail[-6:])
            self._cleanup_failed_start(proc, srv, worker_sock)
            raise RelayDaemonError(
                f"Timed out after {startup_timeout:.0f}s waiting for ego-browser warm worker connect ({tail})"
            ) from exc
        except OSError as exc:
            self._cleanup_failed_start(proc, srv, worker_sock)
            raise RelayDaemonError(f"Failed accepting ego-browser warm worker connection: {exc}") from exc

        conn.settimeout(None)
        with self._lock:
            self._proc = proc
            self._worker_sock_path = worker_sock
            self._server_sock = srv
            self._conn = conn
            self._alive = True
            self._pending = {}

        self._reader_thread = threading.Thread(
            target=self._reader_loop,
            args=(conn,),
            name="agy-relay-worker-reader",
            daemon=True,
        )
        self._reader_thread.start()

        if not self._ready_event.wait(timeout=max(5.0, float(startup_timeout))):
            tail = " | ".join(self._stderr_tail[-6:])
            self.stop(keep_tabs=False, timeout=3.0)
            raise RelayDaemonError(
                f"Warm worker connected but did not send ready handshake within {startup_timeout:.0f}s ({tail})"
            )

        if not self.is_alive() or not isinstance(self._ready_payload, dict):
            tail = " | ".join(self._stderr_tail[-6:])
            self.stop(keep_tabs=False, timeout=3.0)
            raise RelayDaemonError(f"Warm worker exited during startup ({tail})")

        return dict(self._ready_payload)

    def _cleanup_failed_start(
        self,
        proc: subprocess.Popen[str],
        srv: socket.socket,
        worker_sock: Path,
    ) -> None:
        try:
            srv.close()
        except OSError:
            pass
        try:
            worker_sock.unlink(missing_ok=True)
        except OSError:
            pass
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def _drain_pipes(self, proc: subprocess.Popen[str]) -> None:
        def _consume(stream: Any, prefix: str) -> None:
            if stream is None:
                return
            try:
                for line in stream:
                    clean = line.strip()
                    if clean:
                        self._stderr_tail.append(f"{prefix}{clean[:300]}")
                        if len(self._stderr_tail) > 40:
                            self._stderr_tail = self._stderr_tail[-40:]
            except Exception:
                pass

        t_out = threading.Thread(target=_consume, args=(proc.stdout, ""), daemon=True)
        t_err = threading.Thread(target=_consume, args=(proc.stderr, "stderr: "), daemon=True)
        t_out.start()
        t_err.start()
        t_out.join()
        t_err.join()

    def _reader_loop(self, conn: socket.socket) -> None:
        buf = bytearray()
        try:
            while True:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                buf.extend(chunk)
                while True:
                    nl = buf.find(b"\n")
                    if nl < 0:
                        break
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
                        wpid = msg.get("worker_pid")
                        if isinstance(wpid, int):
                            self._worker_pid = wpid
                        self._ready_payload = msg
                        self._ready_event.set()
                        continue
                    req_id = str(msg.get("req_id") or "")
                    if req_id:
                        with self._lock:
                            q = self._pending.pop(req_id, None)
                        if q is not None:
                            q.put(msg)
        except OSError:
            pass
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
        req_id = uuid.uuid4().hex
        q: "queue.Queue[Dict[str, Any]]" = queue.Queue(maxsize=1)
        with self._lock:
            if not self._alive or self._conn is None:
                raise RelayDaemonError("Warm worker is not running", error_code="WORKER_UNAVAILABLE")
            conn = self._conn
            self._pending[req_id] = q

        frame = {"req_id": req_id, "op": op, "params": params or {}}
        try:
            with self._write_lock:
                _write_json_line(conn, frame)
        except OSError as exc:
            with self._lock:
                self._pending.pop(req_id, None)
            raise RelayDaemonError(f"Failed writing RPC '{op}' to warm worker: {exc}", error_code="WORKER_IO") from exc

        try:
            return q.get(timeout=max(1.0, float(timeout)))
        except queue.Empty as exc:
            with self._lock:
                self._pending.pop(req_id, None)
            raise RelayDaemonError(
                f"Timed out after {timeout:.1f}s waiting for warm worker op '{op}'",
                error_code="WORKER_TIMEOUT",
            ) from exc

    def stop(self, *, keep_tabs: bool = False, timeout: float = 8.0) -> Dict[str, Any]:
        kept: List[str] = []
        if self.is_alive():
            try:
                res = self.rpc("shutdown", {"keep_tabs": bool(keep_tabs)}, timeout=min(5.0, max(1.0, timeout)))
                if isinstance(res.get("keep"), list):
                    kept = [str(x) for x in res["keep"]]
            except Exception:
                pass

        with self._lock:
            proc = self._proc
            conn = self._conn
            srv = self._server_sock
            wsock = self._worker_sock_path
            self._proc = None
            self._conn = None
            self._server_sock = None
            self._worker_sock_path = None
            self._alive = False
            self._worker_pid = None

        for s in (conn, srv):
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass
        if wsock is not None:
            try:
                wsock.unlink(missing_ok=True)
            except OSError:
                pass
        if proc is not None and proc.poll() is None:
            try:
                proc.wait(timeout=max(1.0, float(timeout) / 2.0))
            except subprocess.TimeoutExpired:
                try:
                    proc.terminate()
                    proc.wait(timeout=3.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
        return {"stopped": True, "kept_tabs": kept}

class WarmPoolDaemon:
    """Unix Domain Socket server managing warm Gemini tabs, PID file, and idle TTL cleanup."""

    def __init__(
        self,
        *,
        sock_path: Path,
        pool_size: int = DEFAULT_POOL_SIZE,
        idle_ttl_s: float = DEFAULT_IDLE_TTL_SECONDS,
        default_gemini_url: str = web_relay.DEFAULT_GEMINI_URL,
        prewarm_on_start: bool = True,
    ) -> None:
        self.sock_path = sock_path
        self.pid_path = resolve_pid_path(sock_path)
        self.pool_size = _resolve_pool_size(pool_size)
        self.idle_ttl_s = _resolve_idle_ttl(idle_ttl_s)
        self.default_gemini_url = (default_gemini_url or "").strip() or web_relay.DEFAULT_GEMINI_URL
        self.prewarm_on_start = bool(prewarm_on_start)

        self._started_monotonic = time.monotonic()
        self._started_iso = _utc_now_iso()
        self._last_activity_monotonic = self._started_monotonic
        self._requests_served = 0

        self._cond = threading.Condition()
        self._tabs: Dict[str, TabSlot] = {
            f"p{i}": TabSlot(tab_id=f"p{i}", gemini_url=self.default_gemini_url)
            for i in range(1, self.pool_size + 1)
        }
        self._active_relays = 0
        self._stop_event = threading.Event()
        self._keep_tabs_on_exit = False
        self._server_sock: Optional[socket.socket] = None
        self._worker = WarmPoolWorkerClient(
            public_sock=self.sock_path,
            pool_size=self.pool_size,
            default_gemini_url=self.default_gemini_url,
            prewarm_on_start=self.prewarm_on_start,
        )

    def _touch_activity(self) -> None:
        self._last_activity_monotonic = time.monotonic()

    def _sync_tabs_from_worker(self, tabs_map: Optional[Dict[str, Any]]) -> None:
        if not isinstance(tabs_map, dict):
            return
        with self._cond:
            for tid, info in tabs_map.items():
                slot = self._tabs.get(str(tid))
                if slot is not None:
                    slot.update_from_worker(info)

    def _write_pid_file(self) -> None:
        payload = {
            "version": DAEMON_VERSION,
            "pid": os.getpid(),
            "worker_pid": self._worker.worker_pid,
            "sock_path": str(self.sock_path),
            "task_space": TASK_SPACE_NAME,
            "pool_size": self.pool_size,
            "idle_ttl_s": self.idle_ttl_s,
            "started_at": self._started_iso,
        }
        _atomic_write_text(self.pid_path, json.dumps(payload, indent=2) + "\n", mode=0o600)

    def _ensure_worker_alive(self) -> None:
        if self._worker.is_alive():
            return
        ready = self._worker.start(startup_timeout=60.0)
        self._sync_tabs_from_worker(ready.get("tabs"))
        self._write_pid_file()

    def _acquire_tab(
        self,
        *,
        preferred_tab: Optional[str],
        model: str,
        thinking: str,
        gemini_url: str,
        task_id: str,
        wait_timeout: float = 30.0,
    ) -> TabSlot:
        deadline = time.monotonic() + max(1.0, float(wait_timeout))
        want_model = (model or "").strip().lower()
        want_think = (thinking or "").strip().lower()

        with self._cond:
            while not self._stop_event.is_set():
                if preferred_tab:
                    slot = self._tabs.get(preferred_tab)
                    if slot is None:
                        raise RelayDaemonError(f"Unknown tab_id {preferred_tab!r}", error_code="INVALID_TAB")
                    if not slot.busy:
                        slot.busy = True
                        slot.active_task_id = task_id
                        self._active_relays += 1
                        return slot
                else:
                    free_slots = [s for s in self._tabs.values() if not s.busy]
                    if free_slots:
                        def _rank(s: TabSlot) -> Tuple[int, int, int, int, str]:
                            healthy_rank = 0 if s.healthy else 1
                            warm_rank = 0 if s.warm else 1
                            route_rank = 0 if s.gemini_url == gemini_url else 1
                            model_rank = (
                                0
                                if (
                                    s.active_model.lower() == want_model
                                    and (not want_think or s.active_thinking.lower() == want_think)
                                )
                                else 1
                            )
                            return (healthy_rank, warm_rank, route_rank, model_rank, s.tab_id)

                        chosen = min(free_slots, key=_rank)
                        chosen.busy = True
                        chosen.active_task_id = task_id
                        self._active_relays += 1
                        return chosen

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RelayDaemonError(
                        f"All {self.pool_size} warm pool tab(s) are busy; timed out waiting for a free tab",
                        error_code="POOL_BUSY",
                    )
                self._cond.wait(timeout=min(0.5, remaining))

        raise RelayDaemonError("Warm relay daemon is shutting down", error_code="SHUTTING_DOWN")

    def _release_tab(self, slot: TabSlot, worker_tab_state: Optional[Dict[str, Any]] = None) -> None:
        with self._cond:
            if worker_tab_state:
                slot.update_from_worker(worker_tab_state)
            slot.busy = False
            slot.active_task_id = None
            self._active_relays = max(0, self._active_relays - 1)
            self._cond.notify_all()

    def status_snapshot(self) -> Dict[str, Any]:
        with self._cond:
            tabs = {tid: slot.to_dict() for tid, slot in sorted(self._tabs.items())}
            active = self._active_relays
            idle_s = round(max(0.0, time.monotonic() - self._last_activity_monotonic), 3)
            uptime_s = round(max(0.0, time.monotonic() - self._started_monotonic), 3)
            served = self._requests_served
        worker_alive = self._worker.is_alive()
        if worker_alive:
            try:
                w_st = self._worker.rpc("status", {}, timeout=5.0)
                if isinstance(w_st.get("tabs"), dict):
                    self._sync_tabs_from_worker(w_st.get("tabs"))
                    with self._cond:
                        tabs = {tid: slot.to_dict() for tid, slot in sorted(self._tabs.items())}
            except Exception:
                pass
        return {
            "ok": True,
            "running": not self._stop_event.is_set(),
            "version": DAEMON_VERSION,
            "pid": os.getpid(),
            "worker_pid": self._worker.worker_pid,
            "worker_alive": worker_alive,
            "sock_path": str(self.sock_path),
            "task_space": TASK_SPACE_NAME,
            "pool_size": self.pool_size,
            "idle_ttl_s": self.idle_ttl_s,
            "idle_for_s": idle_s,
            "uptime_s": uptime_s,
            "active_relays": active,
            "requests_served": served,
            "started_at": self._started_iso,
            "tabs": tabs,
        }

    def handle_relay(self, params: Dict[str, Any]) -> Dict[str, Any]:
        self._touch_activity()
        self._ensure_worker_alive()
        task_id = str(params.get("task_id") or "")
        model = str(params.get("model") or "4 Neon")
        thinking = str(params.get("thinking") or "High")
        gemini_url = str(params.get("gemini_url") or self.default_gemini_url).strip() or self.default_gemini_url
        preferred_tab = str(params.get("tab_id") or "").strip() or None
        timeout_s = max(15, int(params.get("timeout") or 240))
        candidates = web_relay._build_harness_model_candidates(model)

        slot = self._acquire_tab(
            preferred_tab=preferred_tab,
            model=model,
            thinking=thinking,
            gemini_url=gemini_url,
            task_id=task_id,
            wait_timeout=max(5.0, float(params.get("acquire_timeout") or 30.0)),
        )
        worker_tab_state: Optional[Dict[str, Any]] = None
        try:
            self._touch_activity()
            worker_timeout = max(90.0, float(timeout_s) * max(1, len(candidates)) + 45.0)
            res = self._worker.rpc(
                "relay",
                {
                    "tab_id": slot.tab_id,
                    "task_id": task_id,
                    "task_text": str(params.get("task_text") or ""),
                    "attachments": list(params.get("attachments") or []),
                    "assets_out_dir": str(params.get("assets_out_dir") or ""),
                    "gemini_url": gemini_url,
                    "candidates": candidates,
                    "thinking": thinking,
                    "timeout": timeout_s,
                    "upload_timeout": float(params.get("upload_timeout") or 30.0),
                    "upload_stall_fast_fail_s": float(
                        params.get("upload_stall_fast_fail_s")
                        or web_relay.resolve_upload_stall_fast_fail_seconds()
                    ),
                    "debug_upload": bool(params.get("debug_upload")),
                    "tool_mode": str(params.get("tool_mode") or ""),
                },
                timeout=worker_timeout,
            )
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
        res = self._worker.rpc(
            "reset",
            {
                "tab_id": str(params.get("tab_id") or ""),
                "gemini_url": str(params.get("gemini_url") or self.default_gemini_url),
            },
            timeout=60.0,
        )
        if isinstance(res.get("tabs"), dict):
            self._sync_tabs_from_worker(res.get("tabs"))
        self._touch_activity()
        return res

    def _dispatch_request(self, req: Dict[str, Any]) -> Dict[str, Any]:
        op = str(req.get("op") or "").strip().lower()
        params = req.get("params") if isinstance(req.get("params"), dict) else {}
        if op == "ping":
            return {
                "ok": True,
                "pong": True,
                "version": DAEMON_VERSION,
                "pid": os.getpid(),
                "worker_alive": self._worker.is_alive(),
                "pool_size": self.pool_size,
            }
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
            req = _read_json_line(conn)
            if req is None:
                return
            op = str(req.get("op") or "").lower()
            if op == "relay":
                tmo = max(90.0, float((req.get("params") or {}).get("timeout") or 240) * 2 + 60.0)
                conn.settimeout(tmo)
            resp = self._dispatch_request(req)
            _write_json_line(conn, resp)
        except Exception as exc:
            try:
                _write_json_line(
                    conn,
                    {
                        "ok": False,
                        "error_code": getattr(exc, "error_code", "DAEMON_ERROR"),
                        "auth_error": isinstance(exc, RelayDaemonAuthError),
                        "upload_error": isinstance(exc, RelayDaemonUploadError),
                        "error": str(exc),
                    },
                )
            except OSError:
                pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _idle_watchdog(self) -> None:
        if self.idle_ttl_s <= 0:
            return
        while not self._stop_event.wait(timeout=min(15.0, max(1.0, self.idle_ttl_s / 4.0))):
            with self._cond:
                active = self._active_relays
                idle_elapsed = time.monotonic() - self._last_activity_monotonic
            if active == 0 and idle_elapsed >= self.idle_ttl_s:
                self._stop_event.set()
                break

    def serve_forever(self) -> None:
        self.sock_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.sock_path.unlink(missing_ok=True)
        except OSError:
            pass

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
                t_wd = threading.Thread(target=self._idle_watchdog, name="agy-relay-watchdog", daemon=True)
                t_wd.start()

            while not self._stop_event.is_set():
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    if self._stop_event.is_set():
                        break
                    raise
                threading.Thread(
                    target=self._handle_client,
                    args=(conn,),
                    name="agy-relay-client",
                    daemon=True,
                ).start()
        finally:
            self.stop(keep_tabs=self._keep_tabs_on_exit)

    def stop(self, *, keep_tabs: bool = False) -> None:
        self._stop_event.set()
        srv = self._server_sock
        self._server_sock = None
        if srv is not None:
            try:
                srv.close()
            except OSError:
                pass
        try:
            self._worker.stop(keep_tabs=keep_tabs, timeout=6.0)
        except Exception:
            pass
        try:
            self.sock_path.unlink(missing_ok=True)
        except OSError:
            pass
        try:
            meta = _read_pid_metadata(self.pid_path)
            if meta is None or meta.get("pid") == os.getpid():
                self.pid_path.unlink(missing_ok=True)
        except OSError:
            pass
        with self._cond:
            self._cond.notify_all()


def _cleanup_stale_daemon_files(sock_path: Path, pid_path: Path) -> None:
    meta = _read_pid_metadata(pid_path)
    if meta and isinstance(meta.get("pid"), int):
        pid = meta["pid"]
        if _pid_alive(pid) and _pid_matches_relay_daemon(pid):
            return
    try:
        sock_path.unlink(missing_ok=True)
    except OSError:
        pass
    try:
        pid_path.unlink(missing_ok=True)
    except OSError:
        pass


def daemon_status(sock_path: Optional[Union[str, Path]] = None, *, timeout: float = 3.0) -> Dict[str, Any]:
    sock = resolve_socket_path(sock_path)
    pid_path = resolve_pid_path(sock)
    pid_meta = _read_pid_metadata(pid_path)
    try:
        st = _send_ipc_request(sock, {"op": "status"}, timeout=timeout)
        if isinstance(st, dict) and st.get("ok"):
            return st
    except RelayDaemonError:
        pass
    return {
        "ok": False,
        "running": False,
        "sock_path": str(sock),
        "pid_file": str(pid_path),
        "pid_meta": pid_meta,
    }


def ensure_daemon_started(
    *,
    sock_path: Optional[Union[str, Path]] = None,
    pool_size: Optional[int] = None,
    idle_ttl_s: Optional[float] = None,
    default_gemini_url: str = web_relay.DEFAULT_GEMINI_URL,
    start_timeout: float = DEFAULT_START_TIMEOUT_SECONDS,
) -> Dict[str, Any]:
    sock = resolve_socket_path(sock_path)
    pid_path = resolve_pid_path(sock)
    log_path = resolve_log_path(sock)
    p_size = _resolve_pool_size(pool_size)
    ttl = _resolve_idle_ttl(idle_ttl_s)

    try:
        pong = _send_ipc_request(sock, {"op": "ping"}, timeout=2.0)
        if pong.get("ok"):
            return daemon_status(sock, timeout=3.0)
    except RelayDaemonError:
        pass

    lock_path = sock.with_suffix(".start.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as lk:
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
        try:
            try:
                pong = _send_ipc_request(sock, {"op": "ping"}, timeout=2.0)
                if pong.get("ok"):
                    return daemon_status(sock, timeout=3.0)
            except RelayDaemonError:
                pass

            _cleanup_stale_daemon_files(sock, pid_path)
            if not web_relay.is_ego_browser_available():
                raise RelayDaemonError(
                    "ego-browser binary is not available for warm relay daemon",
                    error_code="EGO_UNAVAILABLE",
                )

            cmd = [
                sys.executable,
                str(Path(__file__).resolve()),
                "serve",
                "--sock",
                str(sock),
                "--pool-size",
                str(p_size),
                "--idle-ttl",
                str(ttl),
                "--gemini-url",
                (default_gemini_url or web_relay.DEFAULT_GEMINI_URL),
            ]
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=log_fd,
                    stderr=log_fd,
                    start_new_session=True,
                    close_fds=True,
                )
            finally:
                os.close(log_fd)

            deadline = time.monotonic() + max(5.0, float(start_timeout))
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise RelayDaemonError(
                        f"Warm relay daemon exited early (code={proc.returncode}); check {log_path}",
                        error_code="START_FAILED",
                    )
                try:
                    pong = _send_ipc_request(sock, {"op": "ping"}, timeout=1.5)
                    if pong.get("ok"):
                        return daemon_status(sock, timeout=3.0)
                except RelayDaemonError:
                    pass
                time.sleep(0.15)
            raise RelayDaemonError(
                f"Timed out after {start_timeout:.0f}s waiting for warm relay daemon startup; check {log_path}",
                error_code="START_TIMEOUT",
            )
        finally:
            fcntl.flock(lk.fileno(), fcntl.LOCK_UN)


def daemon_reset(
    *,
    sock_path: Optional[Union[str, Path]] = None,
    tab_id: Optional[str] = None,
    gemini_url: Optional[str] = None,
    timeout: float = 45.0,
) -> Dict[str, Any]:
    sock = resolve_socket_path(sock_path)
    return _send_ipc_request(
        sock,
        {"op": "reset", "params": {"tab_id": tab_id or "", "gemini_url": gemini_url or web_relay.DEFAULT_GEMINI_URL}},
        timeout=timeout,
    )


def daemon_stop(
    *,
    sock_path: Optional[Union[str, Path]] = None,
    keep_tabs: bool = False,
    timeout: float = 8.0,
) -> Dict[str, Any]:
    sock = resolve_socket_path(sock_path)
    pid_path = resolve_pid_path(sock)
    try:
        res = _send_ipc_request(
            sock,
            {"op": "shutdown", "params": {"keep_tabs": bool(keep_tabs)}},
            timeout=max(2.0, min(timeout, 5.0)),
        )
        deadline = time.monotonic() + max(1.0, float(timeout))
        while time.monotonic() < deadline and sock.exists():
            time.sleep(0.05)
        return {"ok": True, "stopped": True, "response": res}
    except RelayDaemonError:
        meta = _read_pid_metadata(pid_path)
        if meta and isinstance(meta.get("pid"), int) and _pid_alive(meta["pid"]) and _pid_matches_relay_daemon(meta["pid"]):
            try:
                os.kill(meta["pid"], signal.SIGTERM)
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and _pid_alive(meta["pid"]):
                    time.sleep(0.05)
            except OSError:
                pass
        _cleanup_stale_daemon_files(sock, pid_path)
        return {"ok": True, "stopped": True, "stale_cleaned": True}


def relay_via_warm_pool(
    task_id: str,
    task_text: str,
    *,
    snapshot_path: Optional[Path] = None,
    extra_attachments: Sequence[Path] = (),
    assets_out_dir: Optional[Path] = None,
    gemini_url: str = web_relay.DEFAULT_GEMINI_URL,
    model: str = "4 Neon",
    thinking: str = "High",
    timeout: int = 240,
    tool_mode: str = "",
    upload_timeout: float = 30.0,
    debug_upload: bool = False,
    sock_path: Optional[Union[str, Path]] = None,
    auto_start: bool = True,
    pool_size: Optional[int] = None,
    tab_id: Optional[str] = None,
    upload_stall_fast_fail_s: Optional[float] = None,
) -> Dict[str, Any]:
    """Send a task over the persistent Warm Ego Lite Tab Pool daemon with fail-closed staging."""
    sock = resolve_socket_path(sock_path)
    target_url = (gemini_url or "").strip() or web_relay.DEFAULT_GEMINI_URL
    if auto_start:
        ensure_daemon_started(sock_path=sock, pool_size=pool_size, default_gemini_url=target_url)

    raw_paths: List[Path] = []
    if snapshot_path is not None:
        raw_paths.append(Path(snapshot_path))
    for p in extra_attachments:
        if p is not None:
            raw_paths.append(Path(p))

    staging_tmp: Optional[tempfile.TemporaryDirectory[str]] = None
    specs: List[Dict[str, Any]] = []
    attach_chars = 0
    try:
        if raw_paths:
            staging_tmp = tempfile.TemporaryDirectory(prefix="agy_warm_upload_")
            stg_dir = Path(staging_tmp.name)
            specs, attach_chars = web_relay.prepare_upload_specs(raw_paths, stg_dir, skip_missing=True)

        attachments = [str(s["upload_path"]) for s in specs]
        assets_dir_str = str(Path(assets_out_dir).expanduser().resolve()) if assets_out_dir is not None else ""
        candidates = web_relay._build_harness_model_candidates(model)
        ipc_timeout = max(90.0, float(timeout) * max(2, len(candidates)) + 60.0)
        started_at = time.monotonic()

        resp = _send_ipc_request(
            sock,
            {
                "op": "relay",
                "params": {
                    "tab_id": tab_id or "",
                    "task_id": task_id,
                    "task_text": task_text,
                    "attachments": attachments,
                    "assets_out_dir": assets_dir_str,
                    "gemini_url": target_url,
                    "model": model,
                    "thinking": thinking,
                    "timeout": int(timeout),
                    "tool_mode": tool_mode or "",
                    "upload_timeout": float(upload_timeout),
                    "upload_stall_fast_fail_s": float(
                        web_relay.resolve_upload_stall_fast_fail_seconds(upload_stall_fast_fail_s)
                    ),
                    "debug_upload": bool(debug_upload),
                },
            },
            timeout=ipc_timeout,
        )
        if not resp.get("ok"):
            err_msg = str(resp.get("error") or f"Warm pool relay failed ({task_id})")
            if resp.get("auth_error") or resp.get("error_code") == "AUTH_ERROR":
                raise RelayDaemonAuthError(err_msg, payload=resp)
            if resp.get("upload_error") or resp.get("error_code") == "UPLOAD_ERROR":
                raise RelayDaemonUploadError(err_msg, payload=resp)
            if (
                resp.get("timeout_error")
                or resp.get("error_code") == "TIMEOUT_ERROR"
                or "timed out" in err_msg.lower()
            ):
                partial_md = str(resp.get("partial_md") or "").strip()
                partial_chars = int(resp.get("partial_chars") or len(partial_md))
                chat_url = web_relay.redact_ws_url(str(resp.get("chat_url") or "")) or ""
                if (
                    "--timeout 300" not in err_msg
                    or "pull-doc" not in err_msg
                    or "submit --clipboard" not in err_msg
                ):
                    err_msg = web_relay._format_timeout_recovery_hint(
                        base_msg=err_msg,
                        task_id=task_id,
                        timeout_s=int(timeout),
                        chat_url=chat_url,
                        partial_chars=partial_chars,
                    )
                raise RelayDaemonTimeoutError(
                    err_msg,
                    partial_md=partial_md,
                    partial_chars=partial_chars,
                    chat_url=chat_url,
                    timeout_s=int(timeout),
                    task_id=task_id,
                    payload=resp,
                )
            raise RelayDaemonError(
                err_msg,
                error_code=str(resp.get("error_code") or "RELAY_ERROR"),
                payload=resp,
            )

        result_md = str(resp.get("result_md") or "").strip()
        saved_assets = [str(p) for p in (resp.get("saved_assets") or []) if str(p).strip()]
        if not result_md and not saved_assets:
            raise RelayDaemonError(f"Warm pool returned empty result ({task_id})")

        latency_s = resp.get("latency_s")
        if not isinstance(latency_s, (int, float)):
            latency_s = max(0.0, time.monotonic() - started_at)

        out: Dict[str, Any] = {
            "result_md": result_md,
            "selected_model": str(resp.get("selected_model") or model),
            "fallback_used": bool(resp.get("fallback_used", False)),
            "model_skipped": bool(resp.get("model_skipped", False)),
            "spa_reset_used": bool(resp.get("spa_reset_used", False)),
            "reset_strategy": str(resp.get("reset_strategy") or ""),
            "tab_id": str(resp.get("tab_id") or "p1"),
            "wait_reason": str(resp.get("wait_reason") or ""),
            "recovered_on_quiescence": bool(resp.get("recovered_on_quiescence", False)),
            "possible_truncation": bool(resp.get("possible_truncation", False)),
            "stall_recovered": int(resp.get("stall_recovered", 0) or 0),
            "latency_s": round(float(latency_s), 3),
            "raw_chars": len(task_text) + attach_chars,
            "result_chars": len(result_md),
            "saved_assets": saved_assets,
            "chat_url": str(resp.get("chat_url") or ""),
            "gemini_url": target_url,
            "warm_pool": True,
        }
        acct_idx = web_relay._extract_account_index(target_url)
        if acct_idx is not None:
            out["account_index"] = acct_idx
        if isinstance(resp.get("timing_ms"), dict):
            out["timing_ms"] = resp["timing_ms"]
        return out
    finally:
        web_relay.cleanup_upload_specs(specs)
        if staging_tmp is not None:
            try:
                staging_tmp.cleanup()
            except Exception:
                pass


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="relay-daemon", description="Persistent Warm Ego Lite Tab Pool daemon")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    for name in ("serve", "status", "ping", "reset", "stop"):
        p = sub.add_parser(name)
        p.add_argument("--sock", default=None, help=f"Unix socket path (default: {DEFAULT_RELAY_SOCK})")
        if name == "serve":
            p.add_argument("--pool-size", type=int, default=DEFAULT_POOL_SIZE)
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
        daemon = WarmPoolDaemon(
            sock_path=resolve_socket_path(args.sock),
            pool_size=args.pool_size,
            idle_ttl_s=args.idle_ttl,
            default_gemini_url=args.gemini_url,
            prewarm_on_start=not args.no_prewarm,
        )
        signal.signal(signal.SIGTERM, lambda _s, _f: daemon.stop(keep_tabs=False))
        daemon.serve_forever()
        return 0
    if args.subcommand == "ping":
        res = _send_ipc_request(resolve_socket_path(args.sock), {"op": "ping"}, timeout=2.0)
    elif args.subcommand == "status":
        res = daemon_status(args.sock)
    elif args.subcommand == "reset":
        res = daemon_reset(sock_path=args.sock, tab_id=args.tab_id, gemini_url=args.gemini_url)
    else:
        res = daemon_stop(sock_path=args.sock, keep_tabs=bool(args.keep_tabs))
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

