#!/usr/bin/env python3
"""Isolated Chrome CDP lifecycle and Web Gemini relay for agy-gemini-bridge."""

from __future__ import annotations

import base64
import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple, Union

DEFAULT_CDP_PORT = 9222
DEFAULT_CDP_URL = f"http://127.0.0.1:{DEFAULT_CDP_PORT}"
DEFAULT_GEMINI_URL = "https://gemini.google.com/app"
DEFAULT_CHROME_PROFILE_DIR = Path.home() / ".config" / "agy-gemini-bridge" / "chrome-profile"
HOST_DEVTOOLS_ACTIVE_PORT = Path.home() / ".config" / "google-chrome" / "DevToolsActivePort"
BROWSER_HARNESS_PATH = Path.home() / ".local" / "share" / "jev-ultrafast" / ".venv" / "bin" / "browser-harness"
EGO_BROWSER_PATH = Path.home() / ".local" / "bin" / "ego-browser"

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
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
)

EXTRACT_RESPONSE_MARKDOWN_JS = r"""
(arg) => {
  const selectors = Array.isArray(arg) ? arg : ((arg && arg.selectors) || []);
  const minIndex = (!Array.isArray(arg) && arg && typeof arg.minIndex === "number") ? arg.minIndex : 0;
  function findTarget(sels) {
    for (const sel of sels) {
      const nodes = document.querySelectorAll(sel);
      if (nodes && nodes.length > minIndex) {
        return nodes[nodes.length - 1];
      }
    }
    return null;
  }

  const root = findTarget(selectors);
  if (!root) return "";

  function extractCodeLang(preEl, codeEl) {
    const cls = ((codeEl && codeEl.className) || (preEl && preEl.className) || "").toString();
    const m = cls.match(/language-([a-zA-Z0-9_+-]+)/);
    if (m) return m[1];
    const block = preEl.closest("code-block");
    if (block) {
      const header = block.querySelector(".code-block-decoration span, [data-test-id='code-lang']");
      if (header && header.innerText) {
        const cand = header.innerText.trim().split(/\s+/)[0].toLowerCase();
        if (cand && /^[a-z0-9_+-]+$/.test(cand) && cand !== "copy" && cand !== "code") {
          return cand;
        }
      }
    }
    return "";
  }

  function renderInline(node) {
    if (!node) return "";
    if (node.nodeType === Node.TEXT_NODE) {
      return node.nodeValue || "";
    }
    if (node.nodeType !== Node.ELEMENT_NODE) {
      return "";
    }
    const tag = node.tagName.toLowerCase();
    if (tag === "br") return "\n";
    if (tag === "code" && !node.closest("pre")) {
      const txt = (node.textContent || "").replace(/`/g, "\\`");
      return "`" + txt + "`";
    }
    if (tag === "strong" || tag === "b") {
      const inner = Array.from(node.childNodes).map(renderInline).join("");
      return inner ? "**" + inner + "**" : "";
    }
    if (tag === "em" || tag === "i") {
      const inner = Array.from(node.childNodes).map(renderInline).join("");
      return inner ? "*" + inner + "*" : "";
    }
    if (tag === "a") {
      const href = node.getAttribute("href") || "";
      const inner = Array.from(node.childNodes).map(renderInline).join("").trim();
      return href ? "[" + (inner || href) + "](" + href + ")" : inner;
    }
    return Array.from(node.childNodes).map(renderInline).join("");
  }

  function renderBlock(node, listDepth) {
    if (!node) return "";
    if (node.nodeType === Node.TEXT_NODE) {
      return node.nodeValue || "";
    }
    if (node.nodeType !== Node.ELEMENT_NODE) {
      return "";
    }
    const tag = node.tagName.toLowerCase();
    if (
      tag === "script" ||
      tag === "style" ||
      tag === "button" ||
      tag === "uploader-file-preview" ||
      tag === "sources-list" ||
      tag === "model-response-disclaimers" ||
      tag === "tts-control-v2" ||
      tag === "message-actions"
    ) {
      return "";
    }
    if (node.classList && (node.classList.contains("code-block-decoration") || node.classList.contains("buttons"))) {
      return "";
    }
    if (tag === "pre") {
      const codeEl = node.querySelector("code") || node;
      const lang = extractCodeLang(node, codeEl);
      let codeText = (codeEl.innerText !== undefined ? codeEl.innerText : codeEl.textContent) || "";
      codeText = codeText.replace(/\r\n/g, "\n").replace(/\n+$/, "");
      return "\n```" + lang + "\n" + codeText + "\n```\n\n";
    }
    if (/^h[1-6]$/.test(tag)) {
      const level = parseInt(tag.slice(1), 10);
      const txt = Array.from(node.childNodes).map(renderInline).join("").trim();
      return txt ? "\n" + "#".repeat(level) + " " + txt + "\n\n" : "";
    }
    if (tag === "p") {
      const txt = Array.from(node.childNodes).map(renderInline).join("").trim();
      return txt ? txt + "\n\n" : "";
    }
    if (tag === "blockquote") {
      const inner = Array.from(node.childNodes).map((c) => renderBlock(c, listDepth)).join("").trim();
      if (!inner) return "";
      return inner.split("\n").map((line) => "> " + line).join("\n") + "\n\n";
    }
    if (tag === "ul" || tag === "ol") {
      const items = [];
      let idx = 1;
      for (const child of node.children) {
        if (child.tagName && child.tagName.toLowerCase() === "li") {
          const prefix = tag === "ol" ? (idx++) + ". " : "- ";
          const indent = "  ".repeat(listDepth);
          const itemParts = [];
          for (const gc of child.childNodes) {
            const gtag = gc.nodeType === Node.ELEMENT_NODE ? gc.tagName.toLowerCase() : "";
            if (gtag === "ul" || gtag === "ol") {
              itemParts.push("\n" + renderBlock(gc, listDepth + 1).replace(/\n+$/, ""));
            } else if (gtag === "pre" || gtag === "p") {
              itemParts.push(renderBlock(gc, listDepth).trim());
            } else {
              itemParts.push(renderInline(gc));
            }
          }
          const body = itemParts.join("").trim();
          if (body) items.push(indent + prefix + body);
        }
      }
      return items.length ? items.join("\n") + "\n\n" : "";
    }
    if (tag === "table") {
      const rows = Array.from(node.querySelectorAll("tr"));
      if (!rows.length) return "";
      const lines = [];
      rows.forEach((tr, rIdx) => {
        const cells = Array.from(tr.querySelectorAll("th, td")).map((td) =>
          (td.innerText || td.textContent || "").replace(/\s+/g, " ").trim().replace(/\|/g, "\\|")
        );
        if (cells.length) {
          lines.push("| " + cells.join(" | ") + " |");
          if (rIdx === 0) {
            lines.push("| " + cells.map(() => "---").join(" | ") + " |");
          }
        }
      });
      return lines.length ? "\n" + lines.join("\n") + "\n\n" : "";
    }
    if (tag === "hr") {
      return "\n---\n\n";
    }
    return Array.from(node.childNodes).map((c) => renderBlock(c, listDepth)).join("");
  }

  let out = renderBlock(root, 0);
  out = out.replace(/\n{3,}/g, "\n\n").trim();
  if (!out && root.innerText) {
    out = root.innerText.trim();
  }
  return out;
}
"""

INSERT_TEXT_JS = r"""
({selectors, text}) => {
  let el = null;
  for (const sel of selectors) {
    const found = document.querySelector(sel);
    if (found) {
      el = found;
      break;
    }
  }
  if (!el) return {ok: false, reason: "no_element"};
  el.focus();
  let inserted = false;
  try {
    if (el.tagName && el.tagName.toLowerCase() === "textarea") {
      const proto = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value");
      if (proto && proto.set) {
        proto.set.call(el, text);
      } else {
        el.value = text;
      }
      el.dispatchEvent(new Event("input", {bubbles: true}));
      el.dispatchEvent(new Event("change", {bubbles: true}));
      return {ok: true, method: "textarea_value", length: (el.value || "").length};
    }
    try {
      const sel = window.getSelection();
      if (sel) {
        const range = document.createRange();
        range.selectNodeContents(el);
        sel.removeAllRanges();
        sel.addRange(range);
      }
      inserted = document.execCommand("insertText", false, text);
    } catch (_e) {
      inserted = false;
    }
    if (!inserted || !(el.innerText || "").trim()) {
      try {
        const dt = new DataTransfer();
        dt.setData("text/plain", text);
        const pasteEvt = new ClipboardEvent("paste", {
          bubbles: true,
          cancelable: true,
          clipboardData: dt,
        });
        el.dispatchEvent(pasteEvt);
      } catch (_e2) {}
    }
    if (!(el.innerText || "").trim()) {
      el.textContent = text;
      el.dispatchEvent(new InputEvent("input", {
        bubbles: true,
        inputType: "insertText",
        data: text,
      }));
    }
    return {
      ok: Boolean((el.innerText || el.textContent || "").trim()),
      method: inserted ? "execCommand" : "dom_fallback",
      length: (el.innerText || el.textContent || "").length,
    };
  } catch (err) {
    return {ok: false, reason: String(err)};
  }
}
"""


class WebRelayError(RuntimeError):
    """Base error for Web Gemini CDP browser lifecycle and relay operations."""


class WebRelayAuthError(WebRelayError):
    """Raised when Google authentication, login wall, or anti-bot gate is detected."""


def _loopback_opener() -> urllib.request.OpenerDirector:
    """Build urllib opener bypassing http_proxy/https_proxy for localhost CDP checks."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


@contextlib.contextmanager
def _loopback_no_proxy_env() -> Iterator[None]:
    """Ensure 127.0.0.1 and localhost bypass proxy during Playwright CDP connect."""
    saved: Dict[str, Optional[str]] = {}
    for key in ("NO_PROXY", "no_proxy"):
        saved[key] = os.environ.get(key)
        existing = [p.strip() for p in (saved[key] or "").split(",") if p.strip()]
        for host in ("127.0.0.1", "localhost"):
            if host not in existing:
                existing.append(host)
        os.environ[key] = ",".join(existing)
    try:
        yield
    finally:
        for key, orig in saved.items():
            if orig is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = orig


def detect_display_env() -> Dict[str, str]:
    """Return an env dict preserving os.environ with local X11 DISPLAY/Xauthority auto-detection."""
    env = os.environ.copy()
    if not env.get("DISPLAY"):
        x11_dir = Path("/tmp/.X11-unix")
        x1_socket = x11_dir / "X1"
        if x1_socket.exists():
            env["DISPLAY"] = ":1"
        elif x11_dir.is_dir():
            sockets: List[Tuple[int, Path]] = []
            try:
                for entry in x11_dir.iterdir():
                    if entry.name.startswith("X") and entry.name[1:].isdigit():
                        sockets.append((int(entry.name[1:]), entry))
            except OSError:
                sockets = []
            if sockets:
                sockets.sort(key=lambda item: item[0])
                env["DISPLAY"] = f":{sockets[0][0]}"

    if not env.get("XAUTHORITY"):
        candidates: List[Path] = []
        if hasattr(os, "getuid"):
            candidates.append(Path(f"/run/user/{os.getuid()}/gdm/Xauthority"))
        try:
            candidates.append(Path.home() / ".Xauthority")
        except RuntimeError:
            pass
        for cand in candidates:
            try:
                if cand.is_file():
                    env["XAUTHORITY"] = str(cand)
                    break
            except OSError:
                continue
    return env


def _ensure_profile_dir(profile_dir: Optional[Union[str, Path]] = None) -> Path:
    prof = (
        Path(profile_dir).expanduser().resolve()
        if profile_dir is not None
        else DEFAULT_CHROME_PROFILE_DIR.expanduser().resolve()
    )
    prof.mkdir(parents=True, exist_ok=True)
    os.chmod(prof, 0o700)
    return prof


def _find_chrome_binary() -> str:
    for cand in CHROME_BINARY_CANDIDATES:
        if os.path.isabs(cand):
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                return cand
        else:
            found = shutil.which(cand)
            if found:
                return found
    raise WebRelayError(
        "Google Chrome binary not found (checked /opt/google/chrome/chrome and google-chrome in PATH)."
    )


def _fetch_cdp_version(cdp_url: str, timeout: float = 2.0) -> Optional[Dict[str, Any]]:
    url = cdp_url.rstrip("/") + "/json/version"
    req = urllib.request.Request(url, method="GET")
    try:
        with _loopback_opener().open(req, timeout=timeout) as resp:
            if not (200 <= resp.status < 300):
                return None
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
            return data if isinstance(data, dict) else {"raw": data}
    except Exception:
        return None


def _playwright_available() -> bool:
    try:
        import playwright.sync_api  # noqa: F401
        return True
    except ImportError:
        return False


def _iter_chrome_processes() -> List[Tuple[int, List[str]]]:
    results: List[Tuple[int, List[str]]] = []
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return results
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        cmdline_path = entry / "cmdline"
        try:
            raw = cmdline_path.read_bytes()
        except OSError:
            continue
        if not raw:
            continue
        args = [part.decode("utf-8", errors="replace") for part in raw.split(b"\x00") if part]
        if not args:
            continue
        exe_name = os.path.basename(args[0]).lower()
        if "chrome" in exe_name or "chromium" in exe_name:
            results.append((pid, args))
    return results


def _find_dedicated_chrome_pids(
    profile_dir: Path,
    port: Optional[int] = None,
    root_only: bool = False,
) -> List[int]:
    target_prof = str(profile_dir.expanduser().resolve())
    matched: List[int] = []
    for pid, args in _iter_chrome_processes():
        if root_only and any(a.startswith("--type=") for a in args):
            continue
        arg_profile: Optional[str] = None
        arg_port: Optional[int] = None
        for idx, arg in enumerate(args):
            if arg.startswith("--user-data-dir="):
                arg_profile = arg.split("=", 1)[1]
            elif arg == "--user-data-dir" and idx + 1 < len(args):
                arg_profile = args[idx + 1]
            elif arg.startswith("--remote-debugging-port="):
                try:
                    arg_port = int(arg.split("=", 1)[1])
                except ValueError:
                    pass
        if not arg_profile:
            continue
        try:
            norm_arg_prof = str(Path(arg_profile).expanduser().resolve())
        except OSError:
            norm_arg_prof = arg_profile
        if norm_arg_prof != target_prof:
            continue
        if port is not None and not any(a.startswith("--type=") for a in args):
            if arg_port is not None and arg_port != port:
                continue
        matched.append(pid)
    return sorted(matched)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def browser_start(
    port: int = DEFAULT_CDP_PORT,
    profile_dir: Optional[Union[str, Path]] = None,
    url: str = DEFAULT_GEMINI_URL,
    headless: bool = False,
) -> Dict[str, Any]:
    """Launch isolated Google Chrome detached on 127.0.0.1:<port> or reuse idempotently."""
    prof = _ensure_profile_dir(profile_dir)
    cdp_url = f"http://127.0.0.1:{int(port)}"
    existing_version = _fetch_cdp_version(cdp_url, timeout=1.5)
    if existing_version is not None:
        pids = _find_dedicated_chrome_pids(prof, port=port, root_only=True)
        return {
            "status": "OK",
            "command": "browser_start",
            "action": "reused",
            "already_running": True,
            "pid": pids[0] if pids else None,
            "cdp_url": cdp_url,
            "port": int(port),
            "profile_dir": str(prof),
            "headless": headless,
            "version": existing_version,
        }

    chrome_bin = _find_chrome_binary()
    env = detect_display_env()
    if sys.platform != "darwin" and not headless and not env.get("DISPLAY") and not env.get("WAYLAND_DISPLAY"):
        raise WebRelayError(
            "No DISPLAY or WAYLAND_DISPLAY detected (and /tmp/.X11-unix/X* absent). "
            "Pass --headless or start an X11 desktop session first."
        )

    cmd = [
        chrome_bin,
        f"--remote-debugging-port={int(port)}",
        "--remote-debugging-address=127.0.0.1",
        f"--user-data-dir={prof}",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if headless:
        cmd.append("--headless=new")
    if url:
        cmd.append(url)

    log_path = prof / "chrome_cdp.log"
    with open(log_path, "ab") as log_fh:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            env=env,
            start_new_session=True,
            close_fds=True,
        )

    deadline = time.monotonic() + 8.0
    version_info: Optional[Dict[str, Any]] = None
    while time.monotonic() < deadline:
        version_info = _fetch_cdp_version(cdp_url, timeout=1.0)
        if version_info is not None:
            break
        rc = proc.poll()
        if rc is not None:
            tail = ""
            try:
                tail = log_path.read_text(encoding="utf-8", errors="replace")[-500:].strip()
            except OSError:
                pass
            raise WebRelayError(
                f"Chrome exited prematurely (code {rc}) before CDP opened on {cdp_url}: {tail}"
            )
        time.sleep(0.25)

    if version_info is None:
        raise WebRelayError(
            f"Timed out after 8s waiting for Chrome CDP endpoint at {cdp_url} (see {log_path})."
        )

    return {
        "status": "OK",
        "command": "browser_start",
        "action": "started",
        "already_running": False,
        "pid": proc.pid,
        "cdp_url": cdp_url,
        "port": int(port),
        "profile_dir": str(prof),
        "headless": headless,
        "display": env.get("DISPLAY"),
        "version": version_info,
    }


def browser_stop(
    port: int = DEFAULT_CDP_PORT,
    profile_dir: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Terminate ONLY the dedicated agy-gemini-bridge Chrome profile process."""
    prof = (
        Path(profile_dir).expanduser().resolve()
        if profile_dir is not None
        else DEFAULT_CHROME_PROFILE_DIR.expanduser().resolve()
    )
    main_chrome_profile = (Path.home() / ".config" / "google-chrome").resolve()
    if prof == main_chrome_profile:
        raise WebRelayError("Refusing to stop user's main Chrome profile (~/.config/google-chrome).")

    root_pids = _find_dedicated_chrome_pids(prof, port=port, root_only=True)
    all_pids = _find_dedicated_chrome_pids(prof, port=None, root_only=False)
    target_pids = root_pids or all_pids
    if not target_pids:
        return {
            "status": "OK",
            "command": "browser_stop",
            "was_running": False,
            "stopped_pids": [],
            "port": int(port),
            "profile_dir": str(prof),
        }

    stopped: List[int] = []
    for pid in target_pids:
        try:
            os.kill(pid, signal.SIGTERM)
            stopped.append(pid)
        except ProcessLookupError:
            continue

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        remaining = _find_dedicated_chrome_pids(prof, port=None, root_only=False)
        if not remaining:
            break
        time.sleep(0.2)

    remaining = _find_dedicated_chrome_pids(prof, port=None, root_only=False)
    for pid in remaining:
        try:
            os.kill(pid, signal.SIGKILL)
            if pid not in stopped:
                stopped.append(pid)
        except ProcessLookupError:
            continue

    return {
        "status": "OK",
        "command": "browser_stop",
        "was_running": True,
        "stopped_pids": sorted(stopped),
        "port": int(port),
        "profile_dir": str(prof),
    }


def _check_auth_or_captcha(page: Any) -> Optional[str]:
    """Return diagnostic reason if page shows login redirect or anti-bot gate, else None."""
    raw_url = getattr(page, "url", None)
    url = raw_url if isinstance(raw_url, str) else ""
    lower_url = url.lower()
    if any(tok in lower_url for tok in ("accounts.google.com", "/servicelogin", "/signin", "sorry/index")):
        return f"redirected_to_auth:{url}"

    auth_selectors = (
        'input[type="password"]',
        'iframe[src*="recaptcha"]',
        'iframe[src*="turnstile"]',
        ".g-recaptcha",
        "#captcha-form",
    )
    for sel in auth_selectors:
        try:
            loc = page.locator(sel).first
            if loc.is_visible(timeout=300) is True:
                return f"auth_or_captcha_selector:{sel}"
        except Exception:
            continue

    signin_selectors = (
        'a[href*="accounts.google.com"]',
        'button:has-text("Sign in")',
        'a:has-text("Sign in")',
        'button:has-text("登录")',
        'a:has-text("登录")',
    )
    editor_visible = False
    for sel in ('rich-textarea div[contenteditable="true"]', 'div[contenteditable="true"][role="textbox"]'):
        try:
            if page.locator(sel).first.is_visible(timeout=300) is True:
                editor_visible = True
                break
        except Exception:
            continue
    if not editor_visible:
        for sel in signin_selectors:
            try:
                if page.locator(sel).first.is_visible(timeout=300) is True:
                    return f"signin_button_visible:{sel}"
            except Exception:
                continue
    return None


def browser_status(
    cdp_url: str = DEFAULT_CDP_URL,
    profile_dir: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Inspect dedicated CDP endpoint, host DevToolsActivePort, browser-harness, and Gemini login."""
    prof = (
        Path(profile_dir).expanduser().resolve()
        if profile_dir is not None
        else DEFAULT_CHROME_PROFILE_DIR.expanduser().resolve()
    )
    cdp_version = _fetch_cdp_version(cdp_url, timeout=2.0)
    cdp_reachable = cdp_version is not None
    host_dtp = HOST_DEVTOOLS_ACTIVE_PORT.expanduser()
    harness = BROWSER_HARNESS_PATH.expanduser()
    pw_avail = _playwright_available()
    dedicated_pids = _find_dedicated_chrome_pids(prof, root_only=True)

    gemini_logged_in = False
    login_required = False
    check_error: Optional[str] = None

    if cdp_reachable and pw_avail:
        try:
            from playwright.sync_api import sync_playwright

            with _loopback_no_proxy_env():
                with sync_playwright() as pw:
                    browser = pw.chromium.connect_over_cdp(cdp_url)
                    try:
                        context = browser.contexts[0] if browser.contexts else browser.new_context()
                        page = context.new_page()
                        try:
                            page.goto(DEFAULT_GEMINI_URL, wait_until="domcontentloaded", timeout=15000)
                            auth_reason = _check_auth_or_captcha(page)
                            if auth_reason:
                                login_required = True
                                gemini_logged_in = False
                                check_error = auth_reason
                            else:
                                editor_found = False
                                for sel in (
                                    'rich-textarea div[contenteditable="true"]',
                                    'div[contenteditable="true"][role="textbox"]',
                                    'div[contenteditable="true"]',
                                    "textarea",
                                ):
                                    try:
                                        page.locator(sel).first.wait_for(state="visible", timeout=4000)
                                        editor_found = True
                                        break
                                    except Exception:
                                        continue
                                gemini_logged_in = editor_found
                                login_required = not editor_found
                        finally:
                            try:
                                page.close()
                            except Exception:
                                pass
                    finally:
                        try:
                            browser.close()
                        except Exception:
                            pass
        except Exception as exc:
            check_error = str(exc)

    ego_bin = _resolve_ego_browser_bin()
    ego_exists = bool(ego_bin and ego_bin.exists())
    ego_exec = bool(ego_bin and ego_bin.is_file() and os.access(ego_bin, os.X_OK))

    if not cdp_reachable:
        next_action = (
            "Run: agy-bridge browser start (or use --mode ego-browser)"
            if ego_exec
            else "Run: agy-bridge browser start"
        )
    elif not pw_avail:
        next_action = "Install python playwright or use: agy-bridge relay --mode bundle"
    elif login_required or not gemini_logged_in:
        next_action = (
            "Log into https://gemini.google.com/app once in the dedicated Chrome window "
            "(~/.config/agy-gemini-bridge/chrome-profile)"
        )
    else:
        next_action = "Ready for automated relay: agy-bridge relay --task-id <taskId> --mode cdp"

    return {
        "status": "OK",
        "command": "browser_status",
        "cdp_url": cdp_url,
        "cdp_reachable": cdp_reachable,
        "cdp_version": cdp_version,
        "profile_dir": str(prof),
        "dedicated_pids": dedicated_pids,
        "host_devtools_active_port": {
            "path": str(host_dtp),
            "exists": host_dtp.exists(),
        },
        "browser_harness": {
            "path": str(harness),
            "exists": harness.exists(),
            "executable": harness.is_file() and os.access(harness, os.X_OK),
        },
        "ego_browser": {
            "path": str(ego_bin or EGO_BROWSER_PATH),
            "exists": ego_exists,
            "executable": ego_exec,
        },
        "playwright_available": pw_avail,
        "gemini_logged_in": gemini_logged_in,
        "login_required": login_required,
        "check_error": check_error,
        "next_action": next_action,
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


def _select_gemini_model(page: Any, requested_model: str) -> Tuple[str, bool]:
    """Attempt model selection with graceful fallback chain; returns (selected_model, fallback_used)."""
    candidates = _build_model_candidates(requested_model)
    switcher_selectors = (
        'button[data-test-id="bard-mode-menu-button"]',
        "bard-mode-switcher button",
        '[data-test-id*="model-selector"] button',
        'button[aria-label*="model" i]',
        'button[aria-label*="mode" i]',
    )
    switcher = None
    current_label = ""
    for sel in switcher_selectors:
        loc = page.locator(sel).first
        try:
            if loc.is_visible(timeout=800) is True:
                switcher = loc
                raw_lbl = loc.inner_text()
                if isinstance(raw_lbl, str):
                    current_label = raw_lbl.strip()
                break
        except Exception:
            continue

    if switcher is None:
        return (requested_model or "default", False) if requested_model == "default" else ("default", True)

    if current_label and requested_model.lower() in current_label.lower():
        return current_label, False

    try:
        switcher.click()
    except Exception:
        return (current_label or "default"), True

    menu_item_selectors = (
        'gem-menu-item[role="menuitemradio"]',
        '[role="menuitemradio"]',
        '[role="menuitem"]',
        '[role="option"]',
        "button.mat-mdc-menu-item",
        ".cdk-overlay-pane button",
    )
    for cand in candidates:
        for msel in menu_item_selectors:
            locs = page.locator(msel)
            try:
                cnt = locs.count()
            except Exception:
                continue
            if not isinstance(cnt, int) or cnt <= 0:
                continue
            for idx in range(cnt):
                item = locs.nth(idx)
                try:
                    if item.is_visible(timeout=300) is not True:
                        continue
                    txt = item.inner_text()
                    if not isinstance(txt, str):
                        continue
                    if cand.lower() in txt.lower():
                        item.click()
                        fallback_used = cand.lower() != requested_model.lower()
                        return cand, fallback_used
                except Exception:
                    continue

    try:
        page.keyboard.press("Escape")
    except Exception:
        pass
    return (current_label or "default"), True


def _insert_prompt_fast(page: Any, editor: Any, editor_selectors: Sequence[str], prompt_text: str) -> None:
    """Insert large prompt text cleanly without slow char-by-char typing."""
    editor.click()
    eval_ok = False
    try:
        res = page.evaluate(INSERT_TEXT_JS, {"selectors": list(editor_selectors), "text": prompt_text})
        if isinstance(res, dict) and res.get("ok") is True:
            eval_ok = True
    except Exception:
        eval_ok = False

    if eval_ok:
        return

    try:
        editor.fill(prompt_text)
        return
    except Exception:
        pass

    chunk_size = 8192
    for offset in range(0, len(prompt_text), chunk_size):
        page.keyboard.insert_text(prompt_text[offset : offset + chunk_size])


def _is_stop_button_visible(page: Any) -> bool:
    stop_selectors = (
        'button[aria-label*="Stop" i]',
        'button[aria-label*="停止"]',
        'button[data-test-id="stop-button"]',
        ".stop-generating-button",
    )
    for sel in stop_selectors:
        try:
            if page.locator(sel).first.is_visible(timeout=150) is True:
                return True
        except Exception:
            continue
    return False


def _count_response_elements(page: Any, response_selectors: Sequence[str]) -> int:
    counts: List[int] = []
    for sel in response_selectors:
        locs = page.locator(sel)
        try:
            cnt = locs.count()
            if isinstance(cnt, int) and cnt > 0:
                counts.append(cnt)
        except Exception:
            continue
    return max(counts) if counts else 0


def _extract_latest_response_markdown(
    page: Any,
    response_selectors: Sequence[str],
    min_index: int = 0,
) -> str:
    try:
        md = page.evaluate(
            EXTRACT_RESPONSE_MARKDOWN_JS,
            {"selectors": list(response_selectors), "minIndex": int(min_index)},
        )
        if isinstance(md, str) and md.strip():
            return md.strip()
    except Exception:
        pass

    for sel in response_selectors:
        locs = page.locator(sel)
        try:
            cnt = locs.count()
            if isinstance(cnt, int) and cnt > min_index:
                txt = locs.nth(cnt - 1).inner_text()
                if isinstance(txt, str) and txt.strip():
                    return txt.strip()
        except Exception:
            continue
    return ""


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
) -> Dict[str, Any]:
    """Send prompt_text to Gemini Web via Playwright CDP, extract clean Markdown, and close tab."""
    del thinking  # Reserved for UI thinking toggle extensions; model selection uses fallback chain.
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise WebRelayError("Playwright is not installed; install playwright or use --mode bundle") from exc

    if not skip_cdp_probe and _fetch_cdp_version(cdp_url, timeout=2.0) is None:
        raise WebRelayError(
            f"CDP endpoint {cdp_url} is not reachable. Run `agy-bridge browser start` first."
        )

    target_url = gem_url or DEFAULT_GEMINI_URL
    started_at = time.monotonic()

    editor_selectors = (
        'rich-textarea div[contenteditable="true"]',
        'div[contenteditable="true"][role="textbox"]',
        'div[contenteditable="true"]',
        "textarea",
    )
    send_selectors = (
        'button[aria-label*="Send" i]',
        'button[aria-label*="发送"]',
        'button[data-test-id="send-button"]',
        "button.send-button",
    )
    response_selectors = (
        "model-response .markdown",
        "message-content .markdown",
        "model-response",
        '[data-message-author-role="model"]',
    )

    with _loopback_no_proxy_env():
        with sync_playwright() as pw:
            browser = pw.chromium.connect_over_cdp(cdp_url)
            try:
                context = browser.contexts[0] if browser.contexts else browser.new_context()
                page = context.new_page()
                try:
                    page.goto(target_url, wait_until="domcontentloaded", timeout=30000)

                    auth_reason = _check_auth_or_captcha(page)
                    if auth_reason:
                        raise WebRelayAuthError(
                            f"Web Gemini requires manual login or verification ({auth_reason}). "
                            "Log into https://gemini.google.com/app in the dedicated Chrome window once."
                        )

                    editor = None
                    for sel in editor_selectors:
                        loc = page.locator(sel).first
                        try:
                            loc.wait_for(state="visible", timeout=5000)
                            editor = loc
                            break
                        except Exception:
                            continue
                    if editor is None:
                        post_auth = _check_auth_or_captcha(page)
                        if post_auth:
                            raise WebRelayAuthError(
                                f"Web Gemini login/CAPTCHA gate detected ({post_auth})."
                            )
                        raise WebRelayError(
                            f"Could not locate Gemini prompt input on {target_url} for task {task_id}"
                        )

                    selected_model, fallback_used = _select_gemini_model(page, model)
                    _insert_prompt_fast(page, editor, editor_selectors, prompt_text)

                    initial_count = _count_response_elements(page, response_selectors)

                    sent = False
                    for sel in send_selectors:
                        btn = page.locator(sel).first
                        try:
                            if btn.is_visible(timeout=800) is True and btn.is_enabled(timeout=800) is True:
                                btn.click()
                                sent = True
                                break
                        except Exception:
                            continue
                    if not sent:
                        # Also support standard mocks where is_visible/is_enabled aren't explicitly set to True
                        for sel in send_selectors:
                            btn = page.locator(sel).first
                            try:
                                if bool(btn.is_visible(timeout=500)) and bool(btn.is_enabled(timeout=500)):
                                    btn.click()
                                    sent = True
                                    break
                            except Exception:
                                continue
                    if not sent:
                        page.keyboard.press("Enter")

                    deadline = time.monotonic() + max(15, int(timeout))
                    last_md = ""
                    stable_ticks = 0
                    timed_out = True
                    while time.monotonic() < deadline:
                        stop_active = _is_stop_button_visible(page)
                        current_md = _extract_latest_response_markdown(
                            page,
                            response_selectors,
                            min_index=initial_count,
                        )
                        if not stop_active and current_md and current_md == last_md:
                            stable_ticks += 1
                            if stable_ticks >= 3:
                                timed_out = False
                                break
                        else:
                            last_md = current_md
                            stable_ticks = 0
                        time.sleep(1.0)

                    if timed_out and _is_stop_button_visible(page):
                        raise WebRelayError(
                            f"Timed out mid-stream while Gemini was still generating ({task_id})"
                        )

                    if not last_md:
                        raise WebRelayError(
                            f"Timed out after {timeout}s waiting for Gemini web response over CDP ({task_id})"
                        )

                    latency_s = max(0.0, time.monotonic() - started_at)
                    return {
                        "result_md": last_md,
                        "selected_model": selected_model,
                        "fallback_used": fallback_used,
                        "latency_s": round(latency_s, 3),
                        "raw_chars": len(prompt_text),
                        "result_chars": len(last_md),
                    }
                finally:
                    try:
                        page.close()
                    except Exception:
                        pass
            finally:
                try:
                    browser.close()
                except Exception:
                    pass


def _resolve_browser_harness_bin() -> Optional[Path]:
    env_bin = os.environ.get("AGY_BRIDGE_BROWSER_HARNESS", "").strip()
    if env_bin:
        cand = Path(env_bin).expanduser()
        return cand if cand.is_file() and os.access(cand, os.X_OK) else None
    which_bin = shutil.which("browser-harness")
    if which_bin:
        cand = Path(which_bin)
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand
    cand = BROWSER_HARNESS_PATH.expanduser()
    return cand if cand.is_file() and os.access(cand, os.X_OK) else None


def is_browser_harness_available() -> bool:
    """Return True only if browser-harness binary exists and its daemon has an active browser."""
    harness_bin = _resolve_browser_harness_bin()
    if harness_bin is None:
        return False
    try:
        proc = subprocess.run(
            [str(harness_bin), "doctor", "--json", "--require-existing-daemon"],
            capture_output=True,
            text=True,
            timeout=4.0,
            check=False,
        )
    except Exception:
        return False
    if proc.returncode != 0:
        return False
    try:
        data = json.loads((proc.stdout or "").strip() or "{}")
    except Exception:
        return False
    if not isinstance(data, dict) or data.get("healthy") is False:
        return False
    daemon_info = data.get("daemon")
    if isinstance(daemon_info, dict):
        return bool(daemon_info.get("alive")) and bool(daemon_info.get("browser_ready"))
    return bool(data.get("healthy"))


def _build_harness_model_candidates(requested_model: str) -> List[str]:
    ordered: List[str] = []
    seen = set()
    for item in (requested_model, "4 Carbon", "4 Hydrogen"):
        norm = (item or "").strip()
        if not norm:
            continue
        key = norm.lower()
        if key not in seen:
            seen.add(key)
            ordered.append(norm)
    return ordered


def _build_browser_harness_relay_script(
    *,
    task_id: str,
    task_text: str,
    snapshot_path_str: str,
    gemini_url: str,
    candidates: List[str],
    thinking: str,
    timeout: int,
) -> str:
    extract_fn_literal = json.dumps(EXTRACT_RESPONSE_MARKDOWN_JS.strip())
    template = r"""import json, time

GEMINI_URL = __GEMINI_URL__
TASK_ID = __TASK_ID__
TASK_TEXT = __TASK_TEXT__
SNAPSHOT_PATH = __SNAPSHOT_PATH__
CANDIDATES = __CANDIDATES__
THINKING = __THINKING__
TIMEOUT_S = __TIMEOUT_S__
EXTRACT_JS_FN = __EXTRACT_JS_FN__
RESPONSE_SELECTORS = [
    "model-response .markdown",
    "message-content .markdown",
    "model-response",
    '[data-message-author-role="model"]',
]
CHUNK_SIZE = 20480
RESULT_PREFIX = "AGY_RELAY_RESULT_JSON:"

def _emit(payload):
    print(RESULT_PREFIX + json.dumps(payload, ensure_ascii=False), flush=True)

def _check_auth():
    state = js('''(() => {
      const u = (location.href || '').toLowerCase();
      if (u.includes('accounts.google.com') || u.includes('/servicelogin') || u.includes('/signin') || u.includes('sorry/index')) {
        return 'redirect:' + location.href;
      }
      const authSel = 'input[type="password"], iframe[src*="recaptcha"], iframe[src*="turnstile"], .g-recaptcha, #captcha-form';
      if (document.querySelector(authSel)) {
        return 'auth_gate:' + location.href;
      }
      return '';
    })()''')
    return state or ""

def _wait_ready(max_wait=20.0):
    dl = time.monotonic() + max_wait
    while time.monotonic() < dl:
        auth = _check_auth()
        if auth:
            return False, auth
        ready = js('''(() => {
          const box = document.querySelector('rich-textarea div[role="textbox"], rich-textarea div[contenteditable="true"], div[contenteditable="true"][role="textbox"]');
          const modeBtn = document.querySelector('[data-test-id="bard-mode-menu-button"]');
          if (!box || !modeBtn) return false;
          const r1 = box.getBoundingClientRect();
          const r2 = modeBtn.getBoundingClientRect();
          return r1.width > 0 && r1.height > 0 && r2.width > 0 && r2.height > 0;
        })()''')
        if ready:
            return True, ""
        wait(0.4)
    auth = _check_auth()
    if auth:
        return False, auth
    signin_vis = js('''(() => {
      const els = Array.from(document.querySelectorAll('a[href*="accounts.google.com"], button, a'));
      return els.some(el => {
        const t = (el.innerText || '').trim().toLowerCase();
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0 && (t === 'sign in' || t === '登录');
      });
    })()''')
    if signin_vis:
        return False, "signin_required"
    return False, "timeout_waiting_for_gemini_ready"

def _select_model(cand_list, thinking_lvl):
    cur_label = js('''(() => {
      const btn = document.querySelector('[data-test-id="bard-mode-menu-button"]');
      return btn ? (btn.innerText || '').trim() : '';
    })()''') or ""
    if cand_list and cur_label and cand_list[0].lower() in cur_label.lower() and not thinking_lvl:
        return 0, cur_label
    clicked_btn = js('''(() => {
      const btn = document.querySelector('[data-test-id="bard-mode-menu-button"]');
      if (!btn) return false;
      btn.click();
      return true;
    })()''')
    if not clicked_btn:
        return 0, (cur_label or cand_list[0])
    wait(0.4)
    picked_idx = 0
    picked_name = cur_label or cand_list[0]
    for idx, cand in enumerate(cand_list):
        expr = (
            "(() => {"
            "const target = " + json.dumps(cand.lower()) + ";"
            "const items = Array.from(document.querySelectorAll('gem-menu-item[role=\"menuitemradio\"], [role=\"menuitemradio\"], [role=\"menuitem\"], [role=\"option\"], button.mat-mdc-menu-item, .cdk-overlay-pane button'));"
            "for (const el of items) {"
            "  const r = el.getBoundingClientRect();"
            "  const st = getComputedStyle(el);"
            "  if (r.width <= 0 || r.height <= 0 || st.display === 'none' || st.visibility === 'hidden') continue;"
            "  const txt = (el.innerText || el.textContent || '').trim().toLowerCase();"
            "  if (txt.includes(target)) { el.click(); return (el.innerText || el.textContent || '').trim(); }"
            "}"
            "return '';"
            "})()"
        )
        matched = js(expr)
        if matched:
            picked_idx = idx
            picked_name = cand
            break
    if thinking_lvl:
        wait(0.25)
        js('''(() => {
          const items = Array.from(document.querySelectorAll('.cdk-overlay-pane [role="menuitem"], .cdk-overlay-pane gem-menu-item'));
          const sub = items.find(el => /thinking\s*level/i.test((el.innerText || '').trim()));
          if (sub) { sub.click(); return true; }
          return false;
        })()''')
        wait(0.25)
        t_expr = (
            "(() => {"
            "const want = " + json.dumps(thinking_lvl.strip().lower()) + ";"
            "if (!want) return false;"
            "const items = Array.from(document.querySelectorAll('.submenu-container gem-menu-item[role=\"menuitemradio\"], .cdk-overlay-pane [role=\"menuitemradio\"], .cdk-overlay-pane [role=\"menuitem\"], .cdk-overlay-pane [role=\"radio\"], .cdk-overlay-pane button, [data-test-id*=\"thinking\"] button'));"
            "for (const el of items) {"
            "  const r = el.getBoundingClientRect();"
            "  if (r.width <= 0 || r.height <= 0) continue;"
            "  const firstLine = (el.innerText || el.textContent || '').trim().split('\\n')[0].trim().toLowerCase();"
            "  const txt = (el.innerText || el.textContent || '').trim().toLowerCase();"
            "  if (firstLine === want || txt === want || new RegExp('\\\\b' + want + '\\\\b').test(firstLine)) { el.click(); return true; }"
            "}"
            "return false;"
            "})()"
        )
        js(t_expr)
    js('''(() => {
      const pane = document.querySelector('.cdk-overlay-backdrop, .cdk-overlay-pane [role="menu"]');
      if (pane) document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', keyCode: 27, bubbles: true}));
    })()''')
    wait(0.2)
    return picked_idx, picked_name

def _upload_snapshot(snap_path):
    has_input = js('''(() => !!document.querySelector('input.hidden-file-input[accept*=".txt"], input.hidden-file-input'))()''')
    if not has_input:
        js('''(() => {
          const els = Array.from(document.querySelectorAll('button, [role="button"]'));
          const vis = els.filter(el => {
            const r = el.getBoundingClientRect();
            const st = getComputedStyle(el);
            return r.width > 0 && r.height > 0 && st.display !== 'none' && st.visibility !== 'hidden';
          });
          const btn = vis.find(el => /upload\\s*&\\s*tools/i.test((el.getAttribute('aria-label') || '') + ' ' + (el.innerText || '')))
            || vis.find(el => /upload|add files|上传/i.test((el.getAttribute('aria-label') || '') + ' ' + (el.innerText || '')))
            || document.querySelector('[data-test-id*="upload"] button, button[data-test-id*="upload"]');
          if (btn) { btn.click(); return true; }
          return false;
        })()''')
        dl_inp = time.monotonic() + 4.0
        while time.monotonic() < dl_inp:
            if js('''(() => !!document.querySelector('input.hidden-file-input[accept*=".txt"], input.hidden-file-input'))()'''):
                break
            js('''(() => {
              const items = Array.from(document.querySelectorAll('.cdk-overlay-pane [role="menuitem"], .cdk-overlay-pane button'));
              const hit = items.find(el => /upload files|upload from computer|上传文件/i.test((el.innerText || '').trim()));
              if (hit) hit.click();
            })()''')
            wait(0.3)
    count = int(js('''(() => {
      document.querySelectorAll('input[data-agy-idx]').forEach(el => el.removeAttribute('data-agy-idx'));
      let inputs = Array.from(document.querySelectorAll('input.hidden-file-input[accept*=".txt"]'));
      if (!inputs.length) inputs = Array.from(document.querySelectorAll('input.hidden-file-input'));
      inputs.forEach((el, idx) => el.setAttribute('data-agy-idx', String(idx)));
      return inputs.length;
    })()''') or 0)
    if count <= 0:
        raise RuntimeError("Could not mount Gemini file upload input")
    upload_file('input[data-agy-idx="0"]', snap_path)
    dl_chip = time.monotonic() + 20.0
    while time.monotonic() < dl_chip:
        st = js('''(() => {
          const chips = document.querySelectorAll('uploader-file-preview');
          if (!chips.length) return {ready: false};
          const spins = Array.from(document.querySelectorAll(
            'uploader-file-preview mat-spinner, uploader-file-preview mat-progress-spinner, uploader-file-preview [role="progressbar"], uploader-file-preview .spinner'
          ));
          const visSpins = spins.filter(el => {
            const s = getComputedStyle(el);
            const r = el.getBoundingClientRect();
            return s.display !== 'none' && s.visibility !== 'hidden' && s.opacity !== '0' && r.width > 0 && r.height > 0;
          }).length;
          return {ready: visSpins === 0};
        })()''')
        if isinstance(st, dict) and st.get("ready"):
            return
        wait(0.4)
    raise RuntimeError("Timed out waiting for uploader-file-preview chip to settle")

def _insert_and_send(text):
    ins_expr = (
        "(() => {"
        "const txt = " + json.dumps(text) + ";"
        "const sels = ['rich-textarea div[role=\"textbox\"]', 'rich-textarea div[contenteditable=\"true\"]', 'div[contenteditable=\"true\"][role=\"textbox\"]', 'textarea'];"
        "let el = null;"
        "for (const s of sels) { const f = document.querySelector(s); if (f) { el = f; break; } }"
        "if (!el) return false;"
        "el.focus();"
        "if (el.tagName.toLowerCase() === 'textarea') { el.value = txt; el.dispatchEvent(new Event('input', {bubbles: true})); return true; }"
        "const ok = document.execCommand('insertText', false, txt);"
        "if (!ok || !(el.innerText || '').trim()) { el.textContent = txt; el.dispatchEvent(new InputEvent('input', {bubbles: true, inputType: 'insertText', data: txt})); }"
        "return Boolean((el.innerText || el.textContent || '').trim());"
        "})()"
    )
    if not js(ins_expr):
        raise RuntimeError("Failed to insert task text into Gemini prompt editor")
    wait(0.2)
    initial_count = int(js("document.querySelectorAll('model-response').length") or 0)
    js('''(() => {
      const sels = ['button[aria-label*="Send message" i]', 'button[aria-label*="Send" i]', 'button[aria-label*="发送"]', 'button[data-test-id="send-button"]', 'button.send-button'];
      for (const s of sels) {
        const b = document.querySelector(s);
        if (b && !b.disabled) {
          const r = b.getBoundingClientRect();
          if (r.width > 0 && r.height > 0) { b.click(); return true; }
        }
      }
      return false;
    })()''')
    dl_sub = time.monotonic() + 5.0
    submitted = False
    while time.monotonic() < dl_sub:
        sub_expr = (
            "(() => {"
            "const box = document.querySelector('rich-textarea div[role=\"textbox\"], rich-textarea div[contenteditable=\"true\"], textarea');"
            "const empty = !box || !((box.innerText || box.value || '').trim());"
            "const cnt = document.querySelectorAll('model-response').length;"
            "const stop = !!document.querySelector('button[aria-label*=\"Stop\" i], button[aria-label*=\"停止\"], button[data-test-id=\"stop-button\"]');"
            "return empty || cnt > " + str(initial_count) + " || stop;"
            "})()"
        )
        if js(sub_expr):
            submitted = True
            break
        wait(0.3)
    if not submitted:
        dispatch_key('rich-textarea div[role="textbox"]', 'Enter', 'keydown')
        wait(0.5)
    return initial_count

tid = None
started = time.monotonic()
try:
    tid = new_tab(GEMINI_URL)
    activate_tab(tid)
    ok_ready, reason = _wait_ready(20.0)
    if not ok_ready:
        is_auth = any(k in reason for k in ("redirect:", "auth_gate:", "signin_required"))
        _emit({"ok": False, "auth_error": is_auth, "error": reason})
    else:
        idx = 0
        final_result = None
        last_err = ""
        while idx < len(CANDIDATES):
            if idx > 0:
                goto_url(GEMINI_URL)
                ok_r2, r2 = _wait_ready(20.0)
                if not ok_r2:
                    is_auth = any(k in r2 for k in ("redirect:", "auth_gate:", "signin_required"))
                    _emit({"ok": False, "auth_error": is_auth, "error": r2})
                    final_result = None
                    break
            picked_offset, selected_model = _select_model(CANDIDATES[idx:], THINKING)
            actual_idx = idx + picked_offset
            fallback_used = actual_idx > 0 or (selected_model.lower() != CANDIDATES[0].lower())
            if SNAPSHOT_PATH:
                _upload_snapshot(SNAPSHOT_PATH)
            initial_count = _insert_and_send(TASK_TEXT)

            deadline = time.monotonic() + TIMEOUT_S
            prev_sig = None
            stable = 0
            upstream_error = False
            mid_stream_timeout = False
            while time.monotonic() < deadline:
                probe_expr = (
                    "(() => {"
                    "const nodes = document.querySelectorAll('model-response');"
                    "const stopBtns = Array.from(document.querySelectorAll('button[aria-label*=\"Stop\" i], button[aria-label*=\"停止\"], button[data-test-id=\"stop-button\"], .stop-generating-button'));"
                    "const stopActive = stopBtns.some(b => { const r = b.getBoundingClientRect(); const s = getComputedStyle(b); return r.width > 0 && r.height > 0 && s.display !== 'none' && s.visibility !== 'hidden'; });"
                    "let err = false; let sig = ''; let len = 0;"
                    "if (nodes.length > " + str(initial_count) + ") {"
                    "  const latest = nodes[nodes.length - 1];"
                    "  const t = (latest.innerText || latest.textContent || '').trim();"
                    "  len = t.length;"
                    "  sig = len + ':' + t.slice(-80);"
                    "  const low = t.toLowerCase();"
                    "  if (low.includes('sorry, something went wrong') || (t.length < 220 && (low.includes('i encountered an error doing what you asked') || low.includes('could you try again')))) err = true;"
                    "}"
                    "const alerts = Array.from(document.querySelectorAll('[role=\"alert\"], .error-message'));"
                    "for (const a of alerts) { const r = a.getBoundingClientRect(); const at = (a.innerText || '').toLowerCase(); if (r.width > 0 && (at.includes('sorry, something went wrong') || at.includes('encountered an error'))) err = true; }"
                    "return {count: nodes.length, stopActive, err, len, sig};"
                    "})()"
                )
                probe = js(probe_expr) or {}
                if probe.get("err"):
                    upstream_error = True
                    last_err = "Upstream Gemini error on model " + str(selected_model)
                    break
                stop_active = bool(probe.get("stopActive"))
                cur_len = int(probe.get("len") or 0)
                cur_sig = probe.get("sig") or ""
                if not stop_active and cur_len > 0 and cur_sig == prev_sig:
                    stable += 1
                    if stable >= 3:
                        break
                else:
                    prev_sig = cur_sig
                    stable = 0
                wait(0.8)
            else:
                stop_now = js('''(() => {
                  const stopBtns = Array.from(document.querySelectorAll('button[aria-label*="Stop" i], button[aria-label*="停止"], button[data-test-id="stop-button"], .stop-generating-button'));
                  return stopBtns.some(b => {
                    const r = b.getBoundingClientRect();
                    const s = getComputedStyle(b);
                    return r.width > 0 && r.height > 0 && s.display !== 'none' && s.visibility !== 'hidden';
                  });
                })()''')
                if stop_now:
                    mid_stream_timeout = True

            if upstream_error:
                idx = actual_idx + 1
                continue
            if mid_stream_timeout:
                _emit({"ok": False, "auth_error": False, "error": "Timed out mid-stream while Gemini was still generating (" + TASK_ID + ")"})
                final_result = None
                break

            extract_arg = json.dumps({"selectors": RESPONSE_SELECTORS, "minIndex": initial_count})
            extract_expr = "(() => { const fn = (" + EXTRACT_JS_FN + "); const md = fn(" + extract_arg + ") || ''; window.__agyResp = md; return md.length; })()"
            total_len = int(js(extract_expr) or 0)
            if total_len <= 0:
                _emit({"ok": False, "auth_error": False, "error": "Timed out waiting for Gemini response via browser-harness (" + TASK_ID + ")"})
                final_result = None
                break
            chunks = []
            for off in range(0, total_len, CHUNK_SIZE):
                chunks.append(js("window.__agyResp.slice(" + str(off) + ", " + str(off + CHUNK_SIZE) + ")") or "")
            try:
                js("delete window.__agyResp")
            except Exception:
                pass
            result_md = "".join(chunks).strip()
            final_result = {
                "ok": True,
                "result_md": result_md,
                "selected_model": selected_model,
                "fallback_used": fallback_used,
                "latency_s": round(max(0.0, time.monotonic() - started), 3),
            }
            break

        if final_result is not None:
            _emit(final_result)
        elif last_err and idx >= len(CANDIDATES):
            _emit({"ok": False, "auth_error": False, "error": last_err})
except Exception as exc:
    _emit({"ok": False, "auth_error": False, "error": str(exc)})
finally:
    if tid is not None:
        try:
            close_tab(tid)
        except Exception:
            pass
"""
    replacements = {
        "__GEMINI_URL__": json.dumps(gemini_url),
        "__TASK_ID__": json.dumps(task_id),
        "__TASK_TEXT__": json.dumps(task_text),
        "__SNAPSHOT_PATH__": json.dumps(snapshot_path_str),
        "__CANDIDATES__": json.dumps(candidates),
        "__THINKING__": json.dumps(thinking),
        "__TIMEOUT_S__": str(int(max(15, int(timeout)))),
        "__EXTRACT_JS_FN__": extract_fn_literal,
    }
    for key, val in replacements.items():
        template = template.replace(key, val)
    return template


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


def relay_via_browser_harness(
    task_id: str,
    task_text: str,
    *,
    snapshot_path: Optional[Path] = None,
    gemini_url: str = "https://gemini.google.com/u/2/app",
    model: str = "4 Neon",
    thinking: str = "High",
    timeout: int = 240,
) -> Dict[str, Any]:
    """Relay task_text + optional snapshot_path via browser-harness native upload engine."""
    harness_bin = _resolve_browser_harness_bin()
    if harness_bin is None:
        raise WebRelayError(
            "browser-harness binary is not installed or executable; check PATH or AGY_BRIDGE_BROWSER_HARNESS"
        )

    target_url = (gemini_url or "").strip() or "https://gemini.google.com/u/2/app"
    snap_path_str = ""
    snap_chars = 0
    if snapshot_path is not None:
        snap_p = Path(snapshot_path).expanduser().resolve()
        if snap_p.is_file() and snap_p.stat().st_size > 0:
            snap_path_str = str(snap_p)
            try:
                snap_chars = len(snap_p.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                snap_chars = snap_p.stat().st_size

    candidates = _build_harness_model_candidates(model)
    script = _build_browser_harness_relay_script(
        task_id=task_id,
        task_text=task_text,
        snapshot_path_str=snap_path_str,
        gemini_url=target_url,
        candidates=candidates,
        thinking=thinking,
        timeout=timeout,
    )

    started_at = time.monotonic()
    sub_timeout = max(30, int(timeout) + 60)
    try:
        proc = subprocess.run(
            [str(harness_bin)],
            input=script,
            capture_output=True,
            text=True,
            timeout=sub_timeout,
            check=False,
            env=detect_display_env(),
        )
    except subprocess.TimeoutExpired as exc:
        raise WebRelayError(
            f"browser-harness subprocess timed out after {sub_timeout}s ({task_id})"
        ) from exc
    except OSError as exc:
        raise WebRelayError(f"Failed to execute browser-harness: {exc}") from exc

    parsed = _parse_harness_result_stdout(proc.stdout)
    if parsed is None:
        err_detail = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()
        raise WebRelayError(f"browser-harness relay failed ({task_id}): {err_detail[-400:]}")

    if not parsed.get("ok"):
        err_msg = str(parsed.get("error") or f"browser-harness relay failed ({task_id})")
        if parsed.get("auth_error"):
            raise WebRelayAuthError(err_msg)
        raise WebRelayError(err_msg)

    result_md = str(parsed.get("result_md") or "").strip()
    if not result_md:
        raise WebRelayError(f"browser-harness returned empty Markdown result ({task_id})")

    latency_s = parsed.get("latency_s")
    if not isinstance(latency_s, (int, float)):
        latency_s = max(0.0, time.monotonic() - started_at)

    return {
        "result_md": result_md,
        "selected_model": str(parsed.get("selected_model") or model),
        "fallback_used": bool(parsed.get("fallback_used", False)),
        "latency_s": round(float(latency_s), 3),
        "raw_chars": len(task_text) + snap_chars,
        "result_chars": len(result_md),
    }


def _resolve_ego_browser_bin() -> Optional[Path]:
    env_bin = os.environ.get("AGY_BRIDGE_EGO_BROWSER", "").strip()
    if env_bin:
        cand = Path(env_bin).expanduser()
        return cand if cand.is_file() and os.access(cand, os.X_OK) else None
    which_bin = shutil.which("ego-browser")
    if which_bin:
        cand = Path(which_bin)
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand
    try:
        cand = EGO_BROWSER_PATH.expanduser()
    except RuntimeError:
        return None
    return cand if cand.is_file() and os.access(cand, os.X_OK) else None


def is_ego_browser_available() -> bool:
    """Return True if ego-browser (ego-lite) CLI binary is installed and executable."""
    return _resolve_ego_browser_bin() is not None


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
) -> str:
    template = r"""const fs = await import("node:fs");
const path = await import("node:path");

const GEMINI_URL = __GEMINI_URL__;
const TASK_ID = __TASK_ID__;
const TASK_TEXT = __TASK_TEXT__;
const ATTACHMENTS = __ATTACHMENTS__;
const ASSETS_OUT_DIR = __ASSETS_OUT_DIR__;
const CANDIDATES = __CANDIDATES__;
const THINKING = __THINKING__;
const TIMEOUT_S = __TIMEOUT_S__;
const TOOL_MODE = __TOOL_MODE__;
const EXTRACT_JS_SRC = __EXTRACT_JS_SRC__;
const INSERT_JS_SRC = __INSERT_JS_SRC__;
const RESULT_PREFIX = "AGY_RELAY_RESULT_JSON:";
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

function emit(payload) {
  console.log(RESULT_PREFIX + JSON.stringify(payload));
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

async function waitReady(page, maxWaitMs = 25000) {
  const deadline = Date.now() + maxWaitMs;
  while (Date.now() < deadline) {
    const auth = await checkAuth(page);
    if (auth) return { ok: false, reason: auth };
    const ready = await page.evaluate(() => {
      const box = document.querySelector(
        'rich-textarea div[role="textbox"], rich-textarea div[contenteditable="true"], div[contenteditable="true"][role="textbox"]'
      );
      const modeBtn = document.querySelector('[data-test-id="bard-mode-menu-button"]');
      if (!box || !modeBtn) return false;
      const r1 = box.getBoundingClientRect();
      const r2 = modeBtn.getBoundingClientRect();
      return r1.width > 0 && r1.height > 0 && r2.width > 0 && r2.height > 0;
    });
    if (ready) return { ok: true, reason: "" };
    await page.waitForTimeout(500);
  }
  const auth = await checkAuth(page);
  if (auth) return { ok: false, reason: auth };
  const signinVis = await page.evaluate(() => {
    const els = Array.from(document.querySelectorAll('a[href*="accounts.google.com"], button, a'));
    return els.some((el) => {
      const t = (el.innerText || "").trim().toLowerCase();
      const r = el.getBoundingClientRect();
      return r.width > 0 && r.height > 0 && (t === "sign in" || t === "登录");
    });
  });
  return { ok: false, reason: signinVis ? "signin_required" : "timeout_waiting_for_gemini_ready" };
}

async function selectModel(page, candList, thinkingLvl) {
  const curLabel = await page.evaluate(() => {
    const btn = document.querySelector('[data-test-id="bard-mode-menu-button"]');
    return btn ? (btn.innerText || "").trim() : "";
  });
  if (candList.length && curLabel && curLabel.toLowerCase().includes(candList[0].toLowerCase().replace(/^4\s+/, "")) && !thinkingLvl) {
    return { pickedIdx: 0, pickedName: curLabel };
  }
  const opened = await page.evaluate(() => {
    const btn = document.querySelector('[data-test-id="bard-mode-menu-button"]');
    if (!btn) return false;
    btn.click();
    return true;
  });
  if (!opened) return { pickedIdx: 0, pickedName: curLabel || candList[0] || "default" };
  await page.waitForTimeout(600);

  let pickedIdx = 0;
  let pickedName = curLabel || candList[0] || "default";
  for (let i = 0; i < candList.length; i++) {
    const cand = candList[i];
    const matched = await page.evaluate((target) => {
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
    }, cand.toLowerCase());
    if (matched) {
      pickedIdx = i;
      pickedName = cand;
      break;
    }
  }

  if (thinkingLvl) {
    await page.waitForTimeout(400);
    // Reopen mode picker if selecting a model closed the popover
    const stillOpen = await page.evaluate(() => Boolean(document.querySelector(".cdk-overlay-pane")));
    if (!stillOpen) {
      await page.evaluate(() => {
        const btn = document.querySelector('[data-test-id="bard-mode-menu-button"]');
        if (btn) btn.click();
      });
      await page.waitForTimeout(450);
    }
    await page.evaluate(() => {
      const items = Array.from(document.querySelectorAll('.cdk-overlay-pane [role="menuitem"], .cdk-overlay-pane gem-menu-item'));
      const sub = items.find((el) => /thinking\s*level/i.test((el.innerText || "").trim()));
      if (sub) sub.click();
    });
    await page.waitForTimeout(350);
    await page.evaluate((want) => {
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
          el.click();
          return true;
        }
      }
      return false;
    }, thinkingLvl.trim().toLowerCase());
  }

  await page.keyboard.press("Escape").catch(() => {});
  await page.waitForTimeout(300);
  return { pickedIdx, pickedName };
}

async function enableToolMode(page, modeName) {
  if (!modeName) return;
  const pattern = modeName === "create_image" ? "create image|生成图片" : modeName;
  await page.click('button[aria-label="Upload & tools"]', { label: "Open Upload & tools menu" });
  await page.waitForTimeout(500);
  const clicked = await page.evaluate((pat) => {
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
  }, pattern);
  if (!clicked) {
    await page.keyboard.press("Escape").catch(() => {});
  }
  await page.waitForTimeout(400);
}

async function uploadAttachments(page, filePaths) {
  if (!filePaths || !filePaths.length) return;
  let hasInput = await page.evaluate(
    () => document.querySelectorAll('input.hidden-file-input[accept*=".txt"], input.hidden-file-input').length > 0
  );
  if (!hasInput) {
    await page.click('button[aria-label="Upload & tools"]', { label: "Open Upload & tools" });
    await page.waitForFunction(
      () => document.querySelectorAll('input.hidden-file-input[accept*=".txt"], input.hidden-file-input').length > 0,
      undefined,
      { timeout: 8000 }
    );
  }
  const hasTxt = await page.evaluate(() => document.querySelectorAll('input.hidden-file-input[accept*=".txt"]').length > 0);
  const inputSel = hasTxt ? 'input.hidden-file-input[accept*=".txt"] >> nth=0' : "input.hidden-file-input >> nth=0";
  await page.setInputFiles(inputSel, filePaths);
  await page.keyboard.press("Escape").catch(() => {});

  const deadline = Date.now() + 30000;
  while (Date.now() < deadline) {
    const st = await page.evaluate(() => {
      const chips = document.querySelectorAll("uploader-file-preview");
      if (!chips.length) return { count: 0, ready: false };
      const spins = Array.from(
        document.querySelectorAll(
          'uploader-file-preview mat-spinner, uploader-file-preview mat-progress-spinner, uploader-file-preview [role="progressbar"], uploader-file-preview .spinner'
        )
      );
      const visSpins = spins.filter((el) => {
        const s = getComputedStyle(el);
        const r = el.getBoundingClientRect();
        return s.display !== "none" && s.visibility !== "hidden" && s.opacity !== "0" && r.width > 0 && r.height > 0;
      }).length;
      return { count: chips.length, ready: visSpins === 0 };
    });
    if (st.count >= filePaths.length && st.ready) return;
    if (st.count > 0 && st.ready && Date.now() > deadline - 15000) return;
    await page.waitForTimeout(500);
  }
  throw new Error("Timed out waiting for uploader-file-preview chip to settle");
}

async function insertAndSend(page, text) {
  const insRes = await page.evaluate(
    ({ fnSrc, selectors, txt }) => {
      const fn = eval("(" + fnSrc + ")");
      return fn({ selectors, text: txt });
    },
    { fnSrc: INSERT_JS_SRC, selectors: EDITOR_SELECTORS, txt: text }
  );
  if (!insRes || !insRes.ok) {
    await page.focus('rich-textarea div[role="textbox"]');
    await page.keyboard.insertText(text);
  }
  await page.waitForTimeout(350);
  const initialCount = await page.evaluate(() => document.querySelectorAll("model-response").length);
  const clicked = await page.evaluate(() => {
    const sels = [
      'button[aria-label*="Send message" i]',
      'button[aria-label*="Send" i]',
      'button[aria-label*="发送"]',
      'button[data-test-id="send-button"]',
      "button.send-button",
    ];
    for (const s of sels) {
      const b = document.querySelector(s);
      if (b && !b.disabled) {
        const r = b.getBoundingClientRect();
        if (r.width > 0 && r.height > 0) {
          b.click();
          return true;
        }
      }
    }
    return false;
  });
  if (!clicked) {
    await page.keyboard.press("Enter");
  }
  return initialCount;
}

async function saveGeneratedAssets(page, minIndex, outDir) {
  if (!outDir) return [];
  const imgs = await page.evaluate((idx) => {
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
  }, minIndex);

  if (!imgs.length) return [];
  fs.mkdirSync(outDir, { recursive: true });
  const saved = [];
  for (let i = 0; i < imgs.length; i++) {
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
            const cUrl = await page.evaluate((u) => {
              const im = Array.from(document.querySelectorAll("model-response img")).find((x) => (x.currentSrc || x.src || "") === u);
              if (!im || !im.naturalWidth || !im.naturalHeight) return "";
              const c = document.createElement("canvas");
              c.width = im.naturalWidth;
              c.height = im.naturalHeight;
              c.getContext("2d").drawImage(im, 0, 0);
              return c.toDataURL("image/png");
            }, item.src);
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
            const dlBtn = await page.evaluate(() => Boolean(document.querySelector('model-response button[aria-label="Download full size image"]')));
            if (dlBtn && i === 0) {
              const dlPromise = page.waitForEvent("download", { timeout: 20000 });
              await page.click('model-response button[aria-label="Download full size image"]', { label: "Download full size generated image" });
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
          const dataUrl = await page.evaluate(async (u) => {
            try {
              const r = await fetch(u, u.startsWith("blob:") ? {} : { credentials: "include" });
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
          }, item.src);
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

const started = Date.now();
let task = null;
try {
  task = await taskSpace("agy-bridge relay " + TASK_ID);
  const page = task.page("p1");
  await page.goto(GEMINI_URL, { waitUntil: "domcontentloaded" });
  const r0 = await waitReady(page, 25000);
  if (!r0.ok) {
    const isAuth = ["redirect:", "auth_gate:", "signin_required"].some((k) => r0.reason.includes(k));
    emit({ ok: false, auth_error: isAuth, error: r0.reason });
  } else {
    let idx = 0;
    let finalResult = null;
    let lastErr = "";
    while (idx < CANDIDATES.length) {
      if (idx > 0) {
        await page.goto(GEMINI_URL, { waitUntil: "domcontentloaded" });
        const rNext = await waitReady(page, 25000);
        if (!rNext.ok) {
          const isAuth = ["redirect:", "auth_gate:", "signin_required"].some((k) => rNext.reason.includes(k));
          emit({ ok: false, auth_error: isAuth, error: rNext.reason });
          finalResult = null;
          break;
        }
      }
      const { pickedIdx, pickedName } = await selectModel(page, CANDIDATES.slice(idx), THINKING);
      const actualIdx = idx + pickedIdx;
      const fallbackUsed = actualIdx > 0 || pickedName.toLowerCase() !== CANDIDATES[0].toLowerCase();
      if (TOOL_MODE) await enableToolMode(page, TOOL_MODE);
      if (ATTACHMENTS.length) await uploadAttachments(page, ATTACHMENTS);
      const initialCount = await insertAndSend(page, TASK_TEXT);

      const attemptStart = Date.now();
      const deadline = attemptStart + TIMEOUT_S * 1000;
      const hasFallback = actualIdx + 1 < CANDIDATES.length;
      const firstTokenLimitMs = Math.min(60000, Math.floor(TIMEOUT_S * 450));
      let prevSig = null;
      let stable = 0;
      let upstreamError = false;
      let midStreamTimeout = false;

      while (Date.now() < deadline) {
        await page.waitForTimeout(1200);
        const probe = await page.evaluate((minIdx) => {
          const nodes = document.querySelectorAll("model-response");
          const stopBtns = Array.from(
            document.querySelectorAll(
              'button[aria-label*="Stop" i], button[aria-label*="停止"], button[data-test-id="stop-button"], .stop-generating-button'
            )
          );
          const stopActive = stopBtns.some((b) => {
            const r = b.getBoundingClientRect();
            const s = getComputedStyle(b);
            return r.width > 0 && r.height > 0 && s.display !== "none" && s.visibility !== "hidden";
          });
          let err = false;
          let len = 0;
          let imgCnt = 0;
          let sig = "";
          if (nodes.length > minIdx) {
            const latest = nodes[nodes.length - 1];
            const t = (latest.innerText || latest.textContent || "").trim();
            len = t.length;
            imgCnt = Array.from(latest.querySelectorAll("img")).filter((im) => (im.naturalWidth || 0) >= 150).length;
            sig = len + ":" + imgCnt + ":" + t.slice(-80);
            const low = t.toLowerCase();
            if (
              low.includes("sorry, something went wrong") ||
              low.includes("something went wrong") ||
              (t.length < 220 && (low.includes("i encountered an error doing what you asked") || low.includes("could you try again")))
            ) {
              err = true;
            }
          }
          const alerts = Array.from(document.querySelectorAll('[role="alert"], .error-message'));
          for (const a of alerts) {
            const r = a.getBoundingClientRect();
            const at = (a.innerText || "").toLowerCase();
            if (r.width > 0 && (at.includes("something went wrong") || at.includes("encountered an error"))) err = true;
          }
          return { count: nodes.length, stopActive, err, len, imgCnt, sig };
        }, initialCount);

        if (probe.err) {
          upstreamError = true;
          lastErr = "Upstream Gemini error on model " + pickedName;
          break;
        }
        if (hasFallback && probe.count === initialCount && Date.now() - attemptStart > firstTokenLimitMs) {
          await page.evaluate(() => {
            const b = document.querySelector('button[aria-label*="Stop" i], button[data-test-id="stop-button"]');
            if (b) b.click();
          });
          upstreamError = true;
          lastErr = "First-token stall on model " + pickedName + ", cascading to fallback";
          break;
        }
        const hasEnoughContent = TOOL_MODE === "create_image" ? probe.imgCnt > 0 : (probe.len > 0 || probe.imgCnt > 0);
        if (!probe.stopActive && hasEnoughContent && probe.sig === prevSig) {
          stable += 1;
          if (stable >= 3) break;
        } else {
          prevSig = probe.sig;
          stable = 0;
        }
      }

      if (!upstreamError && Date.now() >= deadline) {
        const stopNow = await page.evaluate(() => {
          const btns = Array.from(
            document.querySelectorAll('button[aria-label*="Stop" i], button[aria-label*="停止"], button[data-test-id="stop-button"]')
          );
          return btns.some((b) => {
            const r = b.getBoundingClientRect();
            const s = getComputedStyle(b);
            return r.width > 0 && r.height > 0 && s.display !== "none" && s.visibility !== "hidden";
          });
        });
        if (stopNow) midStreamTimeout = true;
      }

      if (upstreamError) {
        idx = actualIdx + 1;
        continue;
      }
      if (midStreamTimeout) {
        emit({ ok: false, auth_error: false, error: "Timed out mid-stream while Gemini was still generating (" + TASK_ID + ")" });
        finalResult = null;
        break;
      }

      const resultMd = await page.evaluate(
        ({ fnSrc, selectors, minIdx }) => {
          const fn = eval("(" + fnSrc + ")");
          return (fn({ selectors, minIndex: minIdx }) || "").trim();
        },
        { fnSrc: EXTRACT_JS_SRC, selectors: RESPONSE_SELECTORS, minIdx: initialCount }
      );
      const savedAssets = await saveGeneratedAssets(page, initialCount, ASSETS_OUT_DIR);
      if (!resultMd && !savedAssets.length) {
        emit({ ok: false, auth_error: false, error: "Timed out waiting for Gemini response via ego-browser (" + TASK_ID + ")" });
        finalResult = null;
        break;
      }
      finalResult = {
        ok: true,
        result_md: resultMd || ("# Result: " + TASK_ID + "\n\nGenerated " + savedAssets.length + " visual asset(s).\n"),
        selected_model: pickedName,
        fallback_used: fallbackUsed,
        latency_s: Math.round(((Date.now() - started) / 1000) * 1000) / 1000,
        saved_assets: savedAssets,
        chat_url: await page.url(),
      };
      break;
    }
    if (finalResult !== null) emit(finalResult);
    else if (lastErr && idx >= CANDIDATES.length) emit({ ok: false, auth_error: false, error: lastErr });
  }
} catch (err) {
  emit({ ok: false, auth_error: false, error: String(err && err.message ? err.message : err) });
} finally {
  if (task) {
    try {
      await task.finish({ keep: [] });
    } catch (_e) {}
  }
}
"""
    replacements = {
        "__GEMINI_URL__": json.dumps(gemini_url),
        "__TASK_ID__": json.dumps(task_id),
        "__TASK_TEXT__": json.dumps(task_text),
        "__ATTACHMENTS__": json.dumps(list(attachments)),
        "__ASSETS_OUT_DIR__": json.dumps(assets_out_dir),
        "__CANDIDATES__": json.dumps(candidates),
        "__THINKING__": json.dumps(thinking),
        "__TIMEOUT_S__": str(int(max(15, int(timeout)))),
        "__TOOL_MODE__": json.dumps(tool_mode or ""),
        "__EXTRACT_JS_SRC__": json.dumps(EXTRACT_RESPONSE_MARKDOWN_JS.strip()),
        "__INSERT_JS_SRC__": json.dumps(INSERT_TEXT_JS.strip()),
    }
    for key, val in replacements.items():
        template = template.replace(key, val)
    return template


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
) -> Dict[str, Any]:
    """Relay task_text + optional sanitized attachments via ego-browser (ego-lite) Node.js runtime."""
    ego_bin = _resolve_ego_browser_bin()
    if ego_bin is None:
        raise WebRelayError(
            "ego-browser binary is not installed or executable; check PATH or AGY_BRIDGE_EGO_BROWSER"
        )

    target_url = (gemini_url or "").strip() or DEFAULT_GEMINI_URL
    attachments: List[str] = []
    seen_att = set()
    attach_chars = 0
    raw_paths: List[Path] = []
    if snapshot_path is not None:
        raw_paths.append(Path(snapshot_path))
    for p in extra_attachments:
        if p is not None:
            raw_paths.append(Path(p))
    for rp in raw_paths:
        resolved = rp.expanduser().resolve()
        if resolved.is_file() and resolved.stat().st_size > 0 and str(resolved) not in seen_att:
            seen_att.add(str(resolved))
            attachments.append(str(resolved))
            try:
                attach_chars += len(resolved.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                attach_chars += resolved.stat().st_size

    assets_dir_str = str(Path(assets_out_dir).expanduser().resolve()) if assets_out_dir is not None else ""
    candidates = _build_harness_model_candidates(model)
    script = _build_ego_browser_relay_script(
        task_id=task_id,
        task_text=task_text,
        attachments=attachments,
        assets_out_dir=assets_dir_str,
        gemini_url=target_url,
        candidates=candidates,
        thinking=thinking,
        timeout=timeout,
        tool_mode=tool_mode,
    )

    started_at = time.monotonic()
    sub_timeout = max(90, int(timeout) * max(2, len(candidates)) + 60)
    try:
        proc = subprocess.run(
            [str(ego_bin), "nodejs"],
            input=script,
            capture_output=True,
            text=True,
            timeout=sub_timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise WebRelayError(
            f"ego-browser subprocess timed out after {sub_timeout}s ({task_id})"
        ) from exc
    except OSError as exc:
        raise WebRelayError(f"Failed to execute ego-browser: {exc}") from exc

    combined_out = "\n".join(part for part in (proc.stdout, proc.stderr) if part)
    parsed = _parse_harness_result_stdout(combined_out)
    if parsed is None:
        err_detail = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()
        raise WebRelayError(f"ego-browser relay failed ({task_id}): {err_detail[-500:]}")

    if not parsed.get("ok"):
        err_msg = str(parsed.get("error") or f"ego-browser relay failed ({task_id})")
        if parsed.get("auth_error"):
            raise WebRelayAuthError(err_msg)
        raise WebRelayError(err_msg)

    result_md = str(parsed.get("result_md") or "").strip()
    saved_assets = [str(p) for p in (parsed.get("saved_assets") or []) if str(p).strip()]
    if not result_md and not saved_assets:
        raise WebRelayError(f"ego-browser returned empty result ({task_id})")

    latency_s = parsed.get("latency_s")
    if not isinstance(latency_s, (int, float)):
        latency_s = max(0.0, time.monotonic() - started_at)

    return {
        "result_md": result_md,
        "selected_model": str(parsed.get("selected_model") or model),
        "fallback_used": bool(parsed.get("fallback_used", False)),
        "latency_s": round(float(latency_s), 3),
        "raw_chars": len(task_text) + attach_chars,
        "result_chars": len(result_md),
        "saved_assets": saved_assets,
        "chat_url": str(parsed.get("chat_url") or ""),
    }
