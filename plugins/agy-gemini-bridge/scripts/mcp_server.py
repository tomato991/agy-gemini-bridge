#!/usr/bin/env python3
"""Zero-dependency Python 3 stdio MCP server for agy-gemini-bridge (v3.2.0).

Exposes native eager tools inside AGY CLI / Antigravity 2.0 (matching official
swarm / schedule / agy-fast ergonomics):
  - autopilot : turn persistent background Bridge Autopilot on/off/enforce/status
  - run       : offload prompt/files/brain-handoff to Web Gemini or local :11435 (sync or background)
  - jobs      : list/status/wait/cancel background autopilot jobs & export HANDOFF.md
  - usage     : inspect bridge invocations, token consumption, AGY savings & trigger funnel

Supports both newline-delimited JSON and Content-Length framed JSON-RPC 2.0 stdio.
Redirects any stray library stdout into an isolated buffer so JSON-RPC framing stays clean.
"""

from __future__ import annotations

import argparse
import contextlib
import inspect
import io
import json
import os
import re
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, BinaryIO, Dict, Iterator, List, Optional, Tuple

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

SERVER_NAME = "agy-gemini-bridge"
SERVER_VERSION = "3.2.0"
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_PROTOCOL_VERSIONS = frozenset({
    "2024-11-05",
    "2025-03-26",
    "2025-06-18",
})
MAX_FRAME_BYTES = 16 * 1024 * 1024


def _resolve_repo_root() -> Path:
    here = Path(__file__).resolve()
    # <repo>/plugins/agy-gemini-bridge/scripts/mcp_server.py -> parents[3] == <repo>
    if len(here.parents) >= 4 and (here.parents[3] / "autopilot.py").is_file():
        return here.parents[3]
    fallback = Path(os.path.expanduser("~/.local/share/agy-gemini-bridge")).resolve()
    return fallback


_PROC_ROOT = "/proc"


def _parse_proc_stat_entry(stat_path: str) -> Optional[Tuple[str, int, str]]:
    """Return (comm, ppid, starttime_ticks) from /proc/<pid>/stat or None."""
    try:
        with open(stat_path, "r", encoding="utf-8", errors="replace") as fh:
            raw = fh.read()
    except OSError:
        return None
    lp = raw.find("(")
    rp = raw.rfind(")")
    if lp < 0 or rp <= lp:
        return None
    comm = raw[lp + 1 : rp]
    rest = raw[rp + 1 :].split()
    if len(rest) <= 19:
        return None
    try:
        ppid = int(rest[1])
    except ValueError:
        return None
    starttime = rest[19].strip()
    if not starttime:
        return None
    return comm, ppid, starttime


def _parse_proc_cmdline_conversation(cmdline_path: str) -> Optional[str]:
    """Extract --conversation=<uuid> or --conversation <uuid> from /proc/<pid>/cmdline."""
    try:
        with open(cmdline_path, "rb") as fh:
            raw = fh.read()
    except OSError:
        return None
    if not raw:
        return None
    args = [part.decode("utf-8", errors="ignore").strip() for part in raw.split(b"\x00")]
    for idx, arg in enumerate(args):
        if not arg:
            continue
        if arg.startswith("--conversation="):
            val = arg.split("=", 1)[1].strip()
            return val or None
        if arg == "--conversation" and idx + 1 < len(args):
            val = args[idx + 1].strip()
            return val or None
    return None


def _resolve_agy_ancestor_identity(
    *, proc_root: Optional[str] = None
) -> Tuple[int, str, Optional[str]]:
    """Walk up /proc/<pid>/stat up to 6 hops to find nearest `agy*` ancestor."""
    root = _PROC_ROOT if proc_root is None else proc_root
    ppid = os.getppid()
    if not root or not os.path.isdir(root):
        return ppid, "noproc", None

    cur_pid = ppid
    direct_info: Optional[Tuple[int, str, Optional[str]]] = None
    visited = set()
    for hop in range(6):
        if cur_pid <= 1 or cur_pid in visited:
            break
        visited.add(cur_pid)
        stat_info = _parse_proc_stat_entry(os.path.join(root, str(cur_pid), "stat"))
        if stat_info is None:
            break
        comm, next_ppid, starttime = stat_info
        conv_id = _parse_proc_cmdline_conversation(
            os.path.join(root, str(cur_pid), "cmdline")
        )
        if hop == 0:
            direct_info = (cur_pid, starttime, conv_id)
        if comm.startswith("agy"):
            return cur_pid, starttime, conv_id
        cur_pid = next_ppid

    if direct_info is not None:
        return direct_info
    return ppid, "noproc", None


def _guard_cache_root() -> Path:
    override = str(os.environ.get("AGY_GUARD_CACHE_DIR") or "").strip()
    if override:
        return Path(os.path.expanduser(override))
    return Path(os.path.expanduser("~")) / ".cache" / "agy-guard"


def _resolve_attribution_ids(
    explicit_trigger_id: Optional[str],
    explicit_decision_id: Optional[str],
) -> Tuple[str, str, Optional[str], str]:
    """Resolve (trigger_id, decision_id, session_hash, offload_id) without cross-talk."""
    trigger_id = str(explicit_trigger_id or "").strip() or None
    decision_id = str(explicit_decision_id or "").strip() or None
    session_hash: Optional[str] = None
    offload_id = uuid.uuid4().hex[:16]

    agy_pid, starttime, proc_conv_id = _resolve_agy_ancestor_identity()
    safe_start = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(starttime or "noproc")) or "noproc"
    smap_path = _guard_cache_root() / "session_map" / f"{int(agy_pid)}_{safe_start}.json"

    try:
        if smap_path.is_file():
            smap = json.loads(smap_path.read_text(encoding="utf-8"))
            if isinstance(smap, dict):
                raw_sh = str(smap.get("session_hash") or "").strip()
                if raw_sh:
                    session_hash = raw_sh
                    if trigger_id is None:
                        trigger_id = f"agent:{raw_sh[:12]}"
                if decision_id is None:
                    try:
                        updated_ts = float(smap.get("updated_ts") or 0.0)
                    except (TypeError, ValueError):
                        updated_ts = 0.0
                    if updated_ts > 0.0 and (time.time() - updated_ts) <= 300.0:
                        latest_dec = str(smap.get("latest_decision_id") or "").strip()
                        if latest_dec:
                            decision_id = latest_dec
    except Exception:
        pass

    if trigger_id is None and proc_conv_id:
        trigger_id = f"agent:{proc_conv_id[:8]}"

    if trigger_id is None:
        env_conv_id = str(os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or "").strip()
        if env_conv_id:
            trigger_id = f"agent:{env_conv_id[:8]}"

    if trigger_id is None:
        trigger_id = "agent-unknown"
    if decision_id is None:
        decision_id = uuid.uuid4().hex[:16]

    return trigger_id, decision_id, session_hash, offload_id


_DISPATCH_CTX = threading.local()
_ENV_MUTATE_LOCK = threading.RLock()


@contextlib.contextmanager
def _scoped_env(updates: Dict[str, Optional[str]]) -> Iterator[None]:
    """Temporarily apply non-empty env overrides and restore previous os.environ."""
    sentinel = object()
    saved: Dict[str, Any] = {}
    with _ENV_MUTATE_LOCK:
        try:
            for k, v in updates.items():
                if v:
                    saved[k] = os.environ.get(k, sentinel)
                    os.environ[k] = v
            yield
        finally:
            for k, prev in saved.items():
                if prev is sentinel:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = prev


@contextlib.contextmanager
def _scoped_ctx_env(ctx: Optional[Dict[str, Any]]) -> Iterator[None]:
    """Apply only differing caller context env vars under lock when present."""
    raw_env = ctx.get("env") if isinstance(ctx, dict) else None
    if not isinstance(raw_env, dict) or not raw_env:
        yield
        return
    diff = {
        k: v
        for k, v in raw_env.items()
        if isinstance(k, str) and isinstance(v, str) and v and os.environ.get(k) != v
    }
    if not diff:
        yield
        return
    with _scoped_env(diff):
        yield


def _call_with_supported_kwargs(
    fn: Any, base_kwargs: Dict[str, Any], extra_kwargs: Dict[str, Any]
) -> Any:
    """Invoke fn passing extra_kwargs only for parameters accepted by signature."""
    call_kwargs = dict(base_kwargs)
    try:
        sig = inspect.signature(fn)
        params = sig.parameters
        accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        for key, val in extra_kwargs.items():
            if val is not None and (accepts_var_kw or key in params):
                call_kwargs[key] = val
    except (TypeError, ValueError):
        pass
    return fn(**call_kwargs)


def _is_bridge_cmd_run_monkeypatched(bridge_mod: Any) -> bool:
    """Return True when bridge.cmd_run is replaced/mocked by tests."""
    fn = getattr(bridge_mod, "cmd_run", None)
    if fn is None:
        return False
    if type(fn).__module__.startswith("unittest.mock") or hasattr(fn, "assert_called"):
        return True
    if getattr(fn, "__module__", None) != getattr(bridge_mod, "__name__", "bridge"):
        return True
    if getattr(fn, "__name__", None) != "cmd_run":
        return True
    return False


def _is_flock_held(lock_path: Path) -> bool:
    if fcntl is None or not lock_path.exists():
        return False
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        return False
    locked = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
            return False
        except (BlockingIOError, OSError):
            return True
    finally:
        if locked:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass


def _is_heavy_request_compat(
    autopilot_mod: Any,
    model: Optional[str],
    thinking: Optional[str],
) -> bool:
    heavy_fn = getattr(autopilot_mod, "is_heavy_request", None)
    if callable(heavy_fn):
        try:
            return bool(heavy_fn(model, thinking))
        except Exception:
            pass
    low_m = str(model or "").strip().lower()
    low_t = str(thinking or "").strip().lower()
    return ("neon" in low_m) or (low_t == "xhigh") or ("carbon" in low_m and low_t in ("high", "xhigh"))


def _are_all_browser_slots_busy(
    autopilot_mod: Any,
    b_root: Path,
    *,
    is_heavy: bool = False,
    model: Optional[str] = None,
    thinking: Optional[str] = None,
) -> bool:
    """Non-blocking probe returning True only when legacy lock is held or all K slots (or heavy pool) are busy."""
    eff_heavy = bool(is_heavy) or (
        _is_heavy_request_compat(autopilot_mod, model, thinking)
        if (model is not None or thinking is not None)
        else False
    )
    slots_fn = getattr(autopilot_mod, "are_all_browser_slots_busy", None)
    if callable(slots_fn):
        try:
            accepts_is_heavy = False
            try:
                params = inspect.signature(slots_fn).parameters
                accepts_is_heavy = "is_heavy" in params or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                )
            except (TypeError, ValueError):
                accepts_is_heavy = False
            if accepts_is_heavy:
                return bool(slots_fn(b_root, is_heavy=eff_heavy))
            return bool(slots_fn(b_root))
        except TypeError:
            try:
                return bool(slots_fn())
            except Exception:
                pass
        except Exception:
            pass
    probe_fn = getattr(autopilot_mod, "is_browser_harness_lock_busy", None)
    if callable(probe_fn):
        try:
            return bool(probe_fn(b_root))
        except TypeError:
            return bool(probe_fn())
        except Exception:
            pass
    state_dir = b_root / "00_STATE"
    if _is_flock_held(state_dir / "browser_harness.lock"):
        return True
    slots_dir = state_dir / "browser_slots"
    if not slots_dir.is_dir():
        return False
    k = 6
    try:
        raw_k = os.environ.get("AGY_BRIDGE_MAX_PARALLEL_TABS", "").strip()
        if raw_k:
            k = max(1, min(8, int(raw_k)))
    except (TypeError, ValueError):
        k = 6
    if all(_is_flock_held(slots_dir / f"slot_{i}.lock") for i in range(k)):
        return True
    if eff_heavy:
        h = min(k, 4)
        try:
            raw_h = os.environ.get("AGY_BRIDGE_MAX_HEAVY_TABS", "").strip()
            if raw_h:
                h = max(1, min(k, int(raw_h)))
        except (TypeError, ValueError):
            h = min(k, 4)
        if all(_is_flock_held(slots_dir / f"heavy_{i}.lock") for i in range(h)):
            return True
    return False


def _is_browser_harness_lock_busy(
    autopilot_mod: Any,
    b_root: Path,
    *,
    is_heavy: bool = False,
) -> bool:
    """Backward-compatible wrapper checking multi-slot availability via _are_all_browser_slots_busy."""
    return _are_all_browser_slots_busy(autopilot_mod, b_root, is_heavy=is_heavy)


def _ensure_payload_chat_url(
    autopilot_mod: Any,
    job_id: str,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    """Ensure wait/error payloads surface chat_url (including from .chat_url sidecar) when present."""
    out = dict(payload)
    if not str(out.get("chat_url") or "").strip() and job_id:
        try:
            sidecar_fn = getattr(autopilot_mod, "_read_chat_url_sidecar", None)
            jpath_fn = getattr(autopilot_mod, "_job_file_path", None)
            if callable(sidecar_fn) and callable(jpath_fn):
                sidecar_url = str(sidecar_fn(jpath_fn(job_id)) or "").strip()
                if sidecar_url:
                    out["chat_url"] = sidecar_url
        except Exception:
            pass
    chat_url = str(out.get("chat_url") or "").strip()
    if chat_url and not bool(out.get("ok")):
        err_val = out.get("error")
        if isinstance(err_val, str) and err_val.strip():
            if chat_url not in err_val:
                out["error"] = f"{err_val} (chat_url={chat_url})"
        elif err_val is None or not str(err_val).strip():
            out["error"] = f"Job {job_id} failed (chat_url={chat_url})"
    return out


def _wait_job_with_budget(
    autopilot_mod: Any,
    job_id: str,
    timeout_budget_s: float,
    *,
    include_full_text: bool = False,
) -> Dict[str, Any]:
    """Call autopilot.wait_job honoring its timeout and include_full_text parameters."""
    budget = max(0.01, float(timeout_budget_s))
    try:
        sig = inspect.signature(autopilot_mod.wait_job)
        params = sig.parameters
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        kwargs: Dict[str, Any] = {}
        if "timeout_s" in params or has_varkw:
            kwargs["timeout_s"] = budget
        elif "timeout_seconds" in params:
            kwargs["timeout_seconds"] = budget
        if include_full_text and ("include_full_text" in params or has_varkw):
            kwargs["include_full_text"] = True
        if kwargs:
            return autopilot_mod.wait_job(job_id, **kwargs)
    except (TypeError, ValueError):
        pass
    return autopilot_mod.wait_job(job_id, timeout_s=budget)


def _compact_reingest_body(
    autopilot_mod: Any,
    body: str,
    result_path: Optional[str],
    cfg: Dict[str, Any],
    *,
    include_full_text: bool = False,
) -> Tuple[str, Optional[Dict[str, Any]]]:
    """Apply re-ingestion compaction when oversized and include_full_text is False."""
    if include_full_text or not body:
        return body, None
    rmode = str(cfg.get("reingest_mode") or "structured_digest").strip().lower()
    try:
        rmax = max(500, int(cfg.get("reingest_max_chars") or 6000))
    except (TypeError, ValueError):
        rmax = 6000
    if rmode == "full" or len(body) <= rmax:
        return body, None
    compact_fn = getattr(autopilot_mod, "compact_result_for_reingest", None)
    if callable(compact_fn):
        try:
            comp = compact_fn(
                body,
                result_path=str(result_path) if result_path else None,
                max_chars=rmax,
                mode=rmode,
            )
            if isinstance(comp, dict) and isinstance(comp.get("text"), str):
                return comp["text"], comp
        except Exception:
            pass
    pointer = f"\n\n[Full output archived at {result_path}]" if result_path else "\n\n[Output truncated]"
    keep = max(200, rmax - len(pointer))
    comp_text = body[:keep].rstrip() + pointer
    return comp_text, {
        "compacted": True,
        "original_chars": len(body),
        "compacted_chars": len(comp_text),
        "saved_chars": max(0, len(body) - len(comp_text)),
    }


def _format_run_markdown(
    *,
    task_id: Any,
    channel: Any,
    used_model: Any,
    thinking: Any,
    elapsed_ms: Any,
    result_path: Any,
    body: str,
    raw_res: Dict[str, Any],
) -> str:
    header = (
        f"[agy-bridge] task_id={task_id} channel={channel} "
        f"model={used_model} thinking={thinking} elapsed_ms={elapsed_ms}"
    )
    if raw_res.get("pool"):
        header += f" pool={raw_res.get('pool')}"
    if raw_res.get("account_index") is not None:
        header += f" account={raw_res.get('account_index')}"
    if raw_res.get("preset"):
        header += f" preset={raw_res.get('preset')}"
    if raw_res.get("slot_id") is not None:
        header += f" slot={raw_res.get('slot_id')}"
    if raw_res.get("queue_wait_ms") is not None:
        header += f" queue_wait_ms={raw_res.get('queue_wait_ms')}"
    if raw_res.get("reingest_saved_chars"):
        header += f" reingest_saved_chars={raw_res.get('reingest_saved_chars')}"
    if raw_res.get("response_cache_hit"):
        header += " response_cache_hit=true"
    if raw_res.get("chat_url"):
        header += f" chat_url={raw_res.get('chat_url')}"
    if result_path:
        header += f" archive={result_path}"
    if body:
        return f"{header}\n\n{body}"
    return f"{header}\n\n{json.dumps(raw_res, indent=2, ensure_ascii=False)}"


_REPO_ROOT = _resolve_repo_root()
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))


TOOL_DEFINITIONS: List[Dict[str, Any]] = [
    {
        "name": "autopilot",
        "description": (
            "Control persistent background AGY-Gemini Bridge Autopilot (just like /swarm or /schedule). "
            "Use action='on' to turn ON background auto-triggering, everyday auto-offload, and pre-warmed "
            "Warm Ego Lite Tab Pool daemon; 'hybrid' for advisory prompts + strict read-budget hard-blocking; "
            "'enforce' for strict read-budget hard-blocking; 'off' to disable; "
            "'status' for live daemon/job/today snapshot; 'pools' for live multi-pool readiness; "
            "'daemon_start'|'daemon_stop'|'daemon_reset' for pool control."
        ),
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "on",
                        "off",
                        "status",
                        "pools",
                        "hybrid",
                        "enforce",
                        "advisory",
                        "sensitivity",
                        "daemon_start",
                        "daemon_stop",
                        "daemon_reset",
                    ],
                    "description": "Autopilot or multi-pool control action.",
                },
                "everyday": {
                    "type": "boolean",
                    "description": "Enable everyday conversation auto-triggering (default true on 'on').",
                },
                "background_dispatch": {
                    "type": "boolean",
                    "description": "Enable speculative background pre-dispatch of pure everyday prompts when warm pool is alive.",
                },
                "warm_daemon": {
                    "type": "boolean",
                    "description": "Pre-warm persistent Warm Ego Lite Tab Pool daemon in background (default false unless browser_policy='warm-pool').",
                },
                "existing_attached_bg_dispatch": {
                    "type": "boolean",
                    "description": "Opt-in background pre-dispatch when reusing an already-attached Chrome session (default false).",
                },
                "browser_policy": {
                    "type": "string",
                    "enum": ["existing-only", "existing-first", "warm-pool"],
                    "description": "Browser reuse/launch policy: existing-only (never launch), existing-first (default), or warm-pool.",
                },
                "trigger_sensitivity": {
                    "type": "string",
                    "enum": ["conservative", "balanced", "proactive"],
                    "description": (
                        "Trigger classifier sensitivity: 'conservative' (fewer nudges, higher threshold), "
                        "'balanced' (default), or 'proactive' (catches multi-doc/planning prompts earlier)."
                    ),
                },
                "stop_daemon": {
                    "type": "boolean",
                    "description": "When action='off', also stop the WarmPoolDaemon process.",
                },
                "toolSummary": {
                    "type": "string",
                    "description": "Optional brief 2-5 word summary for host UI.",
                },
            },
            "required": ["action"],
        },
    },
    {
        "name": "run",
        "description": (
            "Offload an everyday Q&A/comparison/drafting prompt OR heavy repo/file analysis to Web Gemini "
            "(Warm Ego Lite Tab Pool / Chrome / GitHub MCP) or local :11435 to save AGY tokens. "
            "Set background=true to dispatch non-blockingly and get a job_id immediately. "
            "Heavy requests (4 Neon, XHigh, or 4 Carbon High/XHigh) contend for heavy slots; "
            "if heavy_free_slots == 0 while standard slots are free, switch non-critical prompts to "
            "4 Hydrogen (High) or pass background=true."
        ),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "Task instructions or question to offload to Web Gemini / local :11435.",
                },
                "title": {
                    "type": "string",
                    "description": "Short descriptive title (default derived from prompt).",
                },
                "task_type": {
                    "type": "string",
                    "enum": [
                        "research",
                        "architecture",
                        "blind-audit",
                        "data-analysis",
                        "design-canvas",
                        "content-draft",
                    ],
                    "description": "Offload task category (default: research).",
                },
                "project": {
                    "type": "string",
                    "description": "Optional local git repo/project directory when passing files, diff, or github-mcp.",
                },
                "files": {
                    "type": "string",
                    "description": "Optional comma-separated relative file paths under project.",
                },
                "diff": {
                    "type": "boolean",
                    "description": "Include sanitized git diff from project.",
                },
                "from_brain": {
                    "type": "string",
                    "description": "Optional Antigravity brain session ID or 'latest' to attach <=24 KiB sanitized handoff.",
                },
                "model": {
                    "type": "string",
                    "description": (
                        "Target Web Gemini model: '4 Hydrogen' (+ thinking='High') is the built-in default "
                        "for everyday doc/comparison/explanation/Q&A ('research' without 'files'/'diff') AND "
                        "writing/execution ('content-draft', 'design-canvas', 'data-analysis'); "
                        "'4 Neon' (+ thinking='XHigh') for deep planning, architecture, heavy files/diff audits, "
                        "and concise final review verdicts; '4 Carbon' (+ thinking='Low') is an optional manual override."
                    ),
                },
                "thinking": {
                    "type": "string",
                    "description": (
                        "Thinking level hint: 'Low', 'Medium', 'High', or 'XHigh' "
                        "(recommended: 'High' with '4 Hydrogen' as the built-in default for everyday Q&A/doc/comparison "
                        "and writing/execution, 'XHigh' with '4 Neon' for deep planning/audits/concise verdicts, "
                        "'Low' with optional manual '4 Carbon' override)."
                    ),
                },
                "mode": {
                    "type": "string",
                    "enum": ["auto", "ego-browser", "browser-harness", "cdp", "local-llm", "http-api", "bundle"],
                    "description": "Execution channel (default: auto).",
                },
                "transport": {
                    "type": "string",
                    "enum": ["auto", "inline", "bundle", "github-mcp"],
                    "description": "Data-plane transport (default: auto).",
                },
                "preset": {
                    "type": "string",
                    "enum": ["wish-plan", "wish-audit", "wish-implement", "wish-debug", "wish-compress"],
                    "description": "Optional Poteto-Mode wish-driven prompt preset.",
                },
                "compact": {
                    "type": "boolean",
                    "default": True,
                    "description": "Apply compact output contract to reduce token output (default: true).",
                },
                "include_full_text": {
                    "type": "boolean",
                    "default": False,
                    "description": "Return full verbatim output in MCP response even if larger than reingest_max_chars (default: false; full output is always archived on disk).",
                },
                "no_cache": {
                    "type": "boolean",
                    "default": False,
                    "description": "Bypass cross-session TTL response cache and force fresh execution (default: false).",
                },
                "background": {
                    "type": "boolean",
                    "description": "If true, dispatch detached background job and return job_id immediately.",
                },
                "reuse_existing": {
                    "type": "boolean",
                    "description": "Reuse an already-open Chrome/Web Gemini tab instead of launching a new browser (auto-enabled by browser_policy='existing-only').",
                },
                "no_launch": {
                    "type": "boolean",
                    "description": "Never launch a new browser or WarmPoolDaemon; fail closed if no existing browser is available.",
                },
                "timeout_seconds": {
                    "type": "integer",
                    "description": (
                        "Execution timeout in seconds (default: 360 for 4 Neon, 4 Carbon High/XHigh, XHigh thinking, "
                        "or files/diff with High/Neon/Carbon, auto-scaling +60s per 64 KiB beyond 64 KiB up to 900s; "
                        "240 for standard 4 Hydrogen High / execution / everyday tasks; 180 for manual 4 Carbon Low overrides)."
                    ),
                },
                "trigger_id": {
                    "type": "string",
                    "description": "Optional trigger correlation identifier from guard hook.",
                },
                "decision_id": {
                    "type": "string",
                    "description": "Optional guard_decision correlation identifier.",
                },
                "role": {
                    "type": "string",
                    "description": "Optional explicit target role label (4 Neon | 4 Hydrogen | 4 Carbon).",
                },
                "toolSummary": {
                    "type": "string",
                    "description": "Optional brief 2-5 word summary for host UI.",
                },
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "jobs",
        "description": (
            "Manage background autopilot & async bridge jobs (like manage_task): "
            "action='wait' blocks briefly until a background job (including PreInvocation auto-dispatched jobs) finishes and returns its Markdown answer; "
            "'list' lists recent/active jobs; 'status' checks one job; 'cancel' stops a running job; 'handoff' writes a sanitized HANDOFF.md."
        ),
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "status", "wait", "cancel", "handoff"],
                    "description": "Job or handoff action.",
                },
                "job_id": {
                    "type": "string",
                    "description": "Target background job ID (required for status|wait|cancel).",
                },
                "status_filter": {
                    "type": "string",
                    "enum": ["queued", "running", "done", "error", "cancelled"],
                    "description": "Optional status filter for action='list'.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max jobs to return for action='list' (default: 20).",
                },
                "timeout_seconds": {
                    "type": "number",
                    "description": "Max seconds to wait for action='wait' (default: 120).",
                },
                "include_full_text": {
                    "type": "boolean",
                    "default": False,
                    "description": "For action='wait'|'status': return full verbatim result_text without re-ingestion compaction (default: false).",
                },
                "from_brain": {
                    "type": "string",
                    "description": "For action='handoff': conversation ID or 'latest' (default: latest).",
                },
                "project": {
                    "type": "string",
                    "description": "For action='handoff': optional repository path for git status/diff stat.",
                },
                "out_path": {
                    "type": "string",
                    "description": "For action='handoff': optional file path to write HANDOFF.md.",
                },
                "toolSummary": {
                    "type": "string",
                    "description": "Optional brief 2-5 word summary for host UI.",
                },
            },
            "required": ["action"],
        },
    },
    {
        "name": "usage",
        "description": (
            "Query agy-gemini-bridge invocation counts, Bridge tokens consumed (Web Gemini vs Local :11435), "
            "AGY net tokens saved (1x/4x), latency percentiles, and AGY auto-trigger conversion funnel."
        ),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "days": {
                    "type": "integer",
                    "description": "Lookback window in days (0 = all-time, default: 14).",
                },
                "today": {
                    "type": "boolean",
                    "description": "If true, show only today's usage and auto-triggers.",
                },
                "since": {
                    "type": "string",
                    "description": "Optional ISO-8601 start timestamp (inclusive) for exact-clock matching.",
                },
                "until": {
                    "type": "string",
                    "description": "Optional ISO-8601 end timestamp (exclusive) for exact-clock matching.",
                },
                "show_cost": {
                    "type": "boolean",
                    "description": "Include optional legacy USD estimate line in terminal output (default: false, pure-Tokens).",
                },
                "model": {
                    "type": "string",
                    "description": "Optional model substring filter (e.g. '4 Neon', '4 Carbon').",
                },
                "channel": {
                    "type": "string",
                    "description": "Optional channel filter (e.g. 'ego-browser', 'local-llm', 'github-mcp').",
                },
                "task_type": {
                    "type": "string",
                    "description": "Optional task type filter.",
                },
                "include_synthetic": {
                    "type": "boolean",
                    "description": "Include synthetic test/smoke events (default: false).",
                },
                "format": {
                    "type": "string",
                    "enum": ["summary", "json"],
                    "description": "Output format: human-readable terminal table ('summary', default) or structured JSON ('json').",
                },
                "toolSummary": {
                    "type": "string",
                    "description": "Optional brief 2-5 word summary for host UI.",
                },
            },
        },
    },
]


def _handle_autopilot_tool(args: Dict[str, Any]) -> Tuple[str, bool]:
    import autopilot  # noqa: E402

    action = str(args.get("action") or "status").strip().lower()
    if action in ("on", "hybrid", "enforce", "advisory"):
        if action == "enforce":
            mode = "enforce"
        elif action == "hybrid":
            mode = "hybrid"
        else:
            mode = "advisory"
        raw_warm = args.get("warm_daemon")
        raw_attached_bg = args.get("existing_attached_bg_dispatch")
        res = _call_with_supported_kwargs(
            autopilot.autopilot_enable,
            {
                "mode": mode,
                "everyday": bool(args.get("everyday", True)),
                "background_dispatch": bool(args.get("background_dispatch", True)),
                "warm_daemon": (bool(raw_warm) if raw_warm is not None else None),
                "browser_policy": args.get("browser_policy"),
                "trigger_sensitivity": args.get("trigger_sensitivity"),
            },
            {
                "existing_attached_bg_dispatch": (
                    bool(raw_attached_bg) if raw_attached_bg is not None else None
                ),
            },
        )
        return json.dumps(res, indent=2, ensure_ascii=False), False
    if action == "sensitivity":
        raw_sens = args.get("trigger_sensitivity")
        if not raw_sens:
            return "Missing required parameter: 'trigger_sensitivity'", True
        try:
            norm_sens = autopilot.normalize_trigger_sensitivity(raw_sens, strict=True)
        except ValueError as exc:
            return str(exc), True
        saved = autopilot.save_guard_config_patch({"trigger_sensitivity": norm_sens})
        return json.dumps({
            "ok": True,
            "trigger_sensitivity": autopilot.resolve_trigger_sensitivity(cfg=saved),
            "guard_config_path": str(autopilot.guard_config_path()),
        }, indent=2, ensure_ascii=False), False
    if action == "off":
        res = autopilot.autopilot_disable(
            stop_daemon=bool(args.get("stop_daemon", False)),
        )
        return json.dumps(res, indent=2, ensure_ascii=False), False
    if action == "status":
        res = autopilot.autopilot_status()
        return json.dumps(res, indent=2, ensure_ascii=False), False
    if action == "pools":
        pools_fn = getattr(autopilot, "autopilot_pools", None)
        if callable(pools_fn):
            res = pools_fn()
        else:
            res = {"ok": True, "status": autopilot.autopilot_status()}
        return json.dumps(res, indent=2, ensure_ascii=False), False
    if action == "daemon_start":
        res = autopilot.trigger_background_warm_daemon(force=True)
        return json.dumps(res, indent=2, ensure_ascii=False), False
    if action == "daemon_stop":
        import relay_daemon  # noqa: E402

        res = relay_daemon.daemon_stop()
        return json.dumps(res, indent=2, ensure_ascii=False), False
    if action == "daemon_reset":
        import relay_daemon  # noqa: E402

        res = relay_daemon.daemon_reset()
        return json.dumps(res, indent=2, ensure_ascii=False), False
    return f"Unknown autopilot action: {action!r}", True


def _handle_run_tool(args: Dict[str, Any]) -> Tuple[str, bool]:
    import autopilot  # noqa: E402
    import bridge  # noqa: E402

    prompt = str(args.get("prompt") or "").strip()
    if not prompt:
        return "Missing required parameter: 'prompt'", True

    raw_title = str(args.get("title") or "").strip()
    title = raw_title or prompt.splitlines()[0][:64].strip() or "Bridge Task"
    task_type = str(args.get("task_type") or "research").strip()
    if task_type not in bridge.TASK_TYPES:
        task_type = "research"

    raw_files = args.get("files")
    file_list: Optional[List[str]] = None
    if isinstance(raw_files, str) and raw_files.strip():
        file_list = [part.strip() for part in raw_files.split(",") if part.strip()]
    elif isinstance(raw_files, list):
        file_list = [str(part).strip() for part in raw_files if str(part).strip()]

    cfg = autopilot.load_autopilot_config()
    diff = bool(args.get("diff", False))
    model, thinking, default_timeout = autopilot.resolve_model_routing(
        cfg,
        task_type=task_type,
        files=file_list,
        diff=diff,
        model=str(args.get("model") or "").strip() or None,
        thinking=str(args.get("thinking") or "").strip() or None,
        source="mcp_run",
    )
    mode = str(args.get("mode") or "auto").strip()
    transport = str(args.get("transport") or "auto").strip()
    ctx = getattr(_DISPATCH_CTX, "current", None) or {}
    project = str(args.get("project") or "").strip() or None
    if project is None and ctx.get("cwd") and (file_list or diff or transport == "github-mcp"):
        project = str(ctx["cwd"])
    from_brain = str(args.get("from_brain") or "").strip() or None
    raw_preset = str(args.get("preset") or "").strip() or None
    if raw_preset and raw_preset not in ("wish-plan", "wish-audit", "wish-implement", "wish-debug", "wish-compress"):
        return f"Invalid preset {raw_preset!r}; expected one of wish-plan, wish-audit, wish-implement, wish-debug, wish-compress", True
    preset = raw_preset
    compact = (
        bool(args.get("compact"))
        if "compact" in args and args.get("compact") is not None
        else bool(cfg.get("compact_output_default", True))
    )
    include_full_text = bool(args.get("include_full_text", False))
    no_cache = bool(args.get("no_cache", False))
    raw_timeout = args.get("timeout_seconds")
    vol_fn = getattr(autopilot, "compute_volume_aware_timeout", None)
    eff_default_timeout = (
        int(vol_fn(default_timeout, files=file_list, project=project))
        if callable(vol_fn)
        else int(default_timeout)
    )
    explicit_timeout_s = (
        max(10, min(900, int(raw_timeout))) if raw_timeout is not None else None
    )
    timeout_s = (
        explicit_timeout_s
        if explicit_timeout_s is not None
        else max(10, min(900, eff_default_timeout))
    )

    policy_no_launch = autopilot.effective_no_launch(cfg=cfg)
    raw_no_launch = args.get("no_launch")
    no_launch = (bool(raw_no_launch) or policy_no_launch) if raw_no_launch is not None else policy_no_launch
    raw_reuse = args.get("reuse_existing")
    reuse_existing = (bool(raw_reuse) or no_launch) if raw_reuse is not None else no_launch

    trigger_id, decision_id, session_hash, offload_id = _resolve_attribution_ids(
        str(args.get("trigger_id") or "").strip() or None,
        str(args.get("decision_id") or "").strip() or None,
    )
    if trigger_id == "agent-unknown" and ctx.get("session_id"):
        trigger_id = f"agent:{str(ctx['session_id'])[:12]}"
    raw_role = str(args.get("role") or "").strip() or model
    is_synthetic = bool(args.get("synthetic", False)) or (os.environ.get("AGY_BRIDGE_SYNTHETIC") == "1")

    try:
        import analytics as _analytics  # noqa: E402
        eff_role = _analytics.normalize_role_label(raw_role)
    except Exception:
        _analytics = None  # type: ignore[assignment]
        eff_role = raw_role

    def _log_correlation(
        status: str,
        *,
        task_id: Optional[str] = None,
        channel: Optional[str] = None,
        used_model: Optional[str] = None,
        elapsed_ms: Optional[int] = None,
        slot_id: Optional[int] = None,
        queue_wait_ms: Optional[int] = None,
        pool: Optional[str] = None,
        account_index: Optional[int] = None,
        cascade_hops: Optional[int] = None,
        reingest_saved_tokens_est: Optional[int] = None,
        req_preset: Optional[str] = None,
        note: str = "",
    ) -> None:
        if _analytics is None:
            return
        try:
            b_root = bridge.resolve_bridge_root(None)
            opt_fields: Dict[str, Any] = {
                "session_hash": session_hash,
                "offload_id": offload_id,
                "slot_id": slot_id,
                "queue_wait_ms": queue_wait_ms,
            }
            if pool is not None:
                opt_fields["pool"] = pool
            if account_index is not None:
                opt_fields["account_index"] = account_index
            if cascade_hops is not None:
                opt_fields["cascade_hops"] = cascade_hops
            if reingest_saved_tokens_est is not None:
                opt_fields["reingest_saved_tokens_est"] = reingest_saved_tokens_est
            if req_preset is not None:
                opt_fields["preset"] = req_preset
            _call_with_supported_kwargs(
                _analytics.record_bridge_run_event,
                {
                    "bridge_root": b_root,
                    "status": status,
                    "role": _analytics.normalize_role_label(args.get("role") or used_model or model),
                    "model": str(used_model or model or ""),
                    "thinking": thinking,
                    "task_type": task_type,
                    "task_id": task_id,
                    "channel": channel,
                    "trigger_id": trigger_id,
                    "decision_id": decision_id,
                    "elapsed_ms": elapsed_ms,
                    "synthetic": is_synthetic,
                    "note": note,
                },
                opt_fields,
            )
        except Exception:
            pass

    corr_env: Dict[str, Optional[str]] = {}
    raw_ctx_env = ctx.get("env")
    if isinstance(raw_ctx_env, dict):
        for ek, ev in raw_ctx_env.items():
            if isinstance(ek, str) and isinstance(ev, str) and ev:
                corr_env[ek] = ev
    corr_env.update({
        "AGY_BRIDGE_TRIGGER_ID": trigger_id,
        "AGY_BRIDGE_DECISION_ID": decision_id,
        "AGY_BRIDGE_SESSION_HASH": session_hash,
        "AGY_BRIDGE_OFFLOAD_ID": offload_id,
    })

    def _spawn_bg(source_label: str) -> Dict[str, Any]:
        with _scoped_env(corr_env):
            return _call_with_supported_kwargs(
                autopilot.spawn_background_job,
                {
                    "prompt": prompt,
                    "title": title,
                    "task_type": task_type,
                    "model": model,
                    "thinking": thinking,
                    "mode": mode,
                    "transport": transport,
                    "project": project,
                    "files": file_list,
                    "diff": diff,
                    "from_brain": from_brain,
                    "source": source_label,
                    "synthetic": is_synthetic,
                    "timeout_seconds": explicit_timeout_s,
                    "reuse_existing": reuse_existing,
                    "no_launch": no_launch,
                    "trigger_id": trigger_id,
                    "decision_id": decision_id,
                    "role": eff_role,
                },
                {
                    "session_hash": session_hash,
                    "offload_id": offload_id,
                    "preset": preset,
                    "compact": compact,
                    "no_cache": no_cache,
                },
            )

    if bool(args.get("background", False)):
        res = _spawn_bg("mcp_background")
        dispatched = bool(res.get("dispatched", False))
        _log_correlation(
            "start" if dispatched else "error",
            task_id=str(res.get("job_id") or "") or None,
            note="" if dispatched else str(res.get("error") or res.get("reason") or "dispatch_failed"),
        )
        return json.dumps(res, indent=2, ensure_ascii=False), not dispatched

    raw_budget = os.environ.get("AGY_BRIDGE_MCP_SYNC_BUDGET_S", "120")
    try:
        budget_cap = float(raw_budget)
    except (TypeError, ValueError):
        budget_cap = 120.0
    mcp_sync_budget = min(float(timeout_s), max(0.01, budget_cap))

    raw_fast_fail = os.environ.get("AGY_BRIDGE_LOCK_FAST_FAIL_S", "15")
    try:
        lock_fast_fail_s = max(0.0, float(raw_fast_fail))
    except (TypeError, ValueError):
        lock_fast_fail_s = 15.0

    sync_direct = os.environ.get("AGY_BRIDGE_MCP_SYNC_DIRECT", "") == "1"
    auto_promote = os.environ.get("AGY_BRIDGE_MCP_SYNC_AUTO_PROMOTE", "1") == "1"
    is_cmd_run_mocked = _is_bridge_cmd_run_monkeypatched(bridge)

    if not is_cmd_run_mocked and not sync_direct:
        b_root = bridge.resolve_bridge_root(None)
        is_heavy_req = _is_heavy_request_compat(autopilot, model, thinking)
        if _are_all_browser_slots_busy(autopilot, b_root, is_heavy=is_heavy_req):
            lock_deadline = time.monotonic() + lock_fast_fail_s
            poll_s = min(0.5, max(0.01, lock_fast_fail_s / 3.0)) if lock_fast_fail_s > 0 else 0.0
            while time.monotonic() < lock_deadline:
                time.sleep(min(poll_s, max(0.005, lock_deadline - time.monotonic())))
                if not _are_all_browser_slots_busy(autopilot, b_root, is_heavy=is_heavy_req):
                    break
            if _are_all_browser_slots_busy(autopilot, b_root, is_heavy=is_heavy_req):
                q_res = _spawn_bg("mcp_run")
                if not bool(q_res.get("dispatched", False)):
                    _log_correlation(
                        "error",
                        note=str(q_res.get("error") or q_res.get("reason") or "browser_busy_spawn_failed"),
                    )
                    return json.dumps(q_res, indent=2, ensure_ascii=False), True
                job_id = str(q_res["job_id"])
                _log_correlation("start", task_id=job_id, note="queued_async:browser_busy")
                return json.dumps(
                    {
                        "ok": True,
                        "status": "queued_async",
                        "reason": "browser_busy",
                        "job_id": job_id,
                        "hint": f"Call bridge_jobs(action='wait', job_id='{job_id}')",
                    },
                    indent=2,
                    ensure_ascii=False,
                ), False

        if auto_promote:
            p_res = _spawn_bg("mcp_run")
            if not bool(p_res.get("dispatched", False)):
                _log_correlation(
                    "error",
                    note=str(p_res.get("error") or p_res.get("reason") or "auto_promote_spawn_failed"),
                )
                return json.dumps(p_res, indent=2, ensure_ascii=False), True
            job_id = str(p_res["job_id"])
            _log_correlation("start", task_id=job_id)
            wait_res = _wait_job_with_budget(
                autopilot,
                job_id,
                mcp_sync_budget,
                include_full_text=include_full_text,
            )
            if isinstance(wait_res, dict):
                wait_res = _ensure_payload_chat_url(autopilot, job_id, wait_res)
            if wait_res.get("timed_out"):
                promoted_payload: Dict[str, Any] = {
                    "ok": True,
                    "status": "promoted_to_async",
                    "reason": "sync_budget_exceeded",
                    "job_id": job_id,
                    "hint": f"Call bridge_jobs(action='wait', job_id='{job_id}')",
                }
                if wait_res.get("chat_url"):
                    promoted_payload["chat_url"] = wait_res["chat_url"]
                return json.dumps(
                    promoted_payload,
                    indent=2,
                    ensure_ascii=False,
                ), False
            if wait_res.get("ok"):
                result_path = wait_res.get("result_path")
                body = ""
                if isinstance(result_path, str) and os.path.isfile(result_path):
                    try:
                        body = Path(result_path).read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        body = ""
                if not body and isinstance(wait_res.get("result_text"), str):
                    body = wait_res["result_text"]
                body, comp_meta = _compact_reingest_body(
                    autopilot,
                    body,
                    str(result_path) if result_path else None,
                    cfg,
                    include_full_text=include_full_text,
                )
                if comp_meta and comp_meta.get("compacted") and not wait_res.get("reingest_saved_chars"):
                    wait_res = dict(wait_res)
                    wait_res["reingest_saved_chars"] = comp_meta.get("saved_chars")
                return _format_run_markdown(
                    task_id=wait_res.get("task_id") or job_id,
                    channel=wait_res.get("channel"),
                    used_model=wait_res.get("model") or model,
                    thinking=wait_res.get("thinking") or thinking,
                    elapsed_ms=wait_res.get("elapsed_ms"),
                    result_path=result_path,
                    body=body,
                    raw_res=wait_res,
                ), False
            return json.dumps(wait_res, indent=2, ensure_ascii=False), True

    ns = argparse.Namespace(
        bridge_root=None,
        remote=None,
        no_sync=True,
        type=task_type,
        title=title,
        project=project,
        files=file_list,
        diff=diff,
        extra_context=None,
        from_brain=from_brain,
        brain_max_kb=16,
        brain_turns=6,
        max_snapshot_kb=512,
        model=model,
        thinking=thinking,
        instructions=prompt,
        mode=mode,
        transport=transport,
        writeback="dom",
        git_remote=None,
        sync_repo=None,
        allow_dirty=False,
        attach=None,
        tool_mode="",
        timeout=timeout_s,
        cdp_url=bridge.DEFAULT_CDP_URL,
        llm_url=str(cfg.get("local_llm_url") or bridge.DEFAULT_LLM_URL),
        llm_model=str(cfg.get("local_llm_model") or bridge.DEFAULT_LLM_MODEL),
        gem_url=None,
        account_url=None,
        preset=preset,
        compact=compact,
        full_stdout=include_full_text,
        reuse_existing=reuse_existing,
        no_launch=no_launch,
        attach_existing=False,
        wait_allow=bridge.DEFAULT_WAIT_ALLOW_SECONDS,
        devtools_active_port_file=None,
        upload_timeout=bridge.DEFAULT_UPLOAD_TIMEOUT_SECONDS,
        debug_upload=False,
        gem_slots=False,
        async_sync=True,
        cold=False,
        strict_warm_pool=False,
        pool_size=None,
        no_cache=no_cache,
        synthetic=is_synthetic,
        trigger_id=trigger_id,
        decision_id=decision_id,
        session_hash=session_hash,
        offload_id=offload_id,
    )
    _log_correlation("start")
    t0 = time.monotonic()
    try:
        with _scoped_env(corr_env):
            res = bridge.cmd_run(ns)
    except BaseException as exc:
        err_elapsed = int(round(max(0.0, time.monotonic() - t0) * 1000))
        _log_correlation("error", elapsed_ms=err_elapsed, note=f"{type(exc).__name__}: {exc}")
        raise
    wall_elapsed_ms = int(round(max(0.0, time.monotonic() - t0) * 1000))
    task_id = res.get("task_id") or res.get("taskId")
    channel = res.get("channel") or res.get("mode")
    used_model = res.get("selected_model") or model
    elapsed_ms: Optional[int] = None
    if res.get("elapsed_ms") is not None:
        try:
            elapsed_ms = int(round(float(res["elapsed_ms"])))
        except (TypeError, ValueError):
            elapsed_ms = None
    if elapsed_ms is None and res.get("total_wall_s") is not None:
        try:
            elapsed_ms = int(round(float(res["total_wall_s"]) * 1000.0))
        except (TypeError, ValueError):
            elapsed_ms = None
    if elapsed_ms is None:
        elapsed_ms = wall_elapsed_ms

    res_slot_id: Optional[int] = None
    if res.get("slot_id") is not None:
        try:
            res_slot_id = int(res["slot_id"])
        except (TypeError, ValueError):
            res_slot_id = None
    res_queue_wait_ms: Optional[int] = None
    if res.get("queue_wait_ms") is not None:
        try:
            res_queue_wait_ms = int(round(float(res["queue_wait_ms"])))
        except (TypeError, ValueError):
            res_queue_wait_ms = None

    raw_status = str(res.get("status") or "OK").strip().upper()
    if "PARTIAL" in raw_status:
        final_status = "partial"
    elif raw_status in ("ERROR", "FAIL", "FAILED") or res.get("error"):
        final_status = "error"
    else:
        final_status = "complete"
    _log_correlation(
        final_status,
        task_id=str(task_id) if task_id else None,
        channel=str(channel) if channel else None,
        used_model=str(used_model) if used_model else None,
        elapsed_ms=elapsed_ms,
        slot_id=res_slot_id,
        queue_wait_ms=res_queue_wait_ms,
        pool=str(res["pool"]) if res.get("pool") else None,
        account_index=int(res["account_index"]) if res.get("account_index") is not None else None,
        cascade_hops=int(res["cascade_hops"]) if res.get("cascade_hops") is not None else None,
        reingest_saved_tokens_est=(
            int(res["reingest_saved_tokens_est"])
            if res.get("reingest_saved_tokens_est") is not None
            else None
        ),
        req_preset=preset,
        note=str(res.get("error") or ""),
    )

    result_path = res.get("archived_result") or res.get("result_path") or res.get("outbox_result")
    body = ""
    if isinstance(result_path, str) and os.path.isfile(result_path):
        try:
            body = Path(result_path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            body = ""
    if not body and isinstance(res.get("result_md"), str):
        body = res["result_md"]
    body, comp_meta = _compact_reingest_body(
        autopilot,
        body,
        str(result_path) if result_path else None,
        cfg,
        include_full_text=include_full_text,
    )
    if comp_meta and comp_meta.get("compacted") and not res.get("reingest_saved_chars"):
        res = dict(res)
        res["reingest_saved_chars"] = comp_meta.get("saved_chars")
    return _format_run_markdown(
        task_id=task_id,
        channel=channel,
        used_model=used_model,
        thinking=thinking,
        elapsed_ms=elapsed_ms,
        result_path=result_path,
        body=body,
        raw_res=res,
    ), False


def _handle_jobs_tool(args: Dict[str, Any]) -> Tuple[str, bool]:
    import autopilot  # noqa: E402
    import bridge  # noqa: E402

    action = str(args.get("action") or "list").strip().lower()
    if action == "list":
        jobs = autopilot.list_jobs(
            limit=max(1, min(100, int(args.get("limit") or 20))),
            status_filter=args.get("status_filter") or None,
        )
        return json.dumps({"ok": True, "count": len(jobs), "jobs": jobs}, indent=2, ensure_ascii=False), False

    if action == "handoff":
        ctx = getattr(_DISPATCH_CTX, "current", None) or {}
        handoff_project = str(args.get("project") or "").strip() or (
            str(ctx["cwd"]) if ctx.get("cwd") else None
        )
        ns = argparse.Namespace(
            bridge_root=None,
            remote=None,
            no_sync=True,
            from_brain=str(args.get("from_brain") or "latest"),
            project=handoff_project,
            max_kb=16,
            brain_turns=6,
            out=str(args.get("out_path") or "").strip() or None,
            synthetic=False,
        )
        res = bridge.cmd_handoff(ns)
        return json.dumps(res, indent=2, ensure_ascii=False), False

    job_id = str(args.get("job_id") or "").strip()
    if not job_id:
        return f"Missing required parameter 'job_id' for action='{action}'", True

    include_full_text = bool(args.get("include_full_text", False))
    no_cache = bool(args.get("no_cache", False))

    if action == "status":
        job = autopilot.get_job(job_id, include_result=include_full_text)
        if job is None:
            return f"Job not found: {job_id}", True
        return json.dumps({"ok": True, "job": job}, indent=2, ensure_ascii=False), False

    if action == "wait":
        timeout_s = float(args.get("timeout_seconds") or 120.0)
        ctx = getattr(_DISPATCH_CTX, "current", None) or {}
        cancel_event = ctx.get("cancel_event")
        if cancel_event is not None and hasattr(cancel_event, "is_set"):
            deadline = time.monotonic() + max(0.01, timeout_s)
            res = {"ok": True, "timed_out": True, "status": "running"}
            while True:
                if cancel_event.is_set():
                    return json.dumps(
                        {
                            "ok": False,
                            "cancelled": True,
                            "job_id": job_id,
                            "error": "Wait cancelled by notifications/cancelled",
                        },
                        indent=2,
                        ensure_ascii=False,
                    ), True
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                res = _wait_job_with_budget(
                    autopilot,
                    job_id,
                    min(0.25, rem),
                    include_full_text=include_full_text,
                )
                if not (isinstance(res, dict) and res.get("timed_out") and res.get("status") in ("queued", "running")):
                    break
        elif include_full_text:
            res = _call_with_supported_kwargs(
                autopilot.wait_job,
                {"job_id": job_id, "timeout_s": timeout_s},
                {"include_full_text": True},
            )
        else:
            res = autopilot.wait_job(job_id, timeout_s=timeout_s)
        if isinstance(res, dict):
            res = _ensure_payload_chat_url(autopilot, job_id, res)
        if (
            isinstance(res, dict)
            and res.get("timed_out") is True
            and res.get("status") in ("queued", "running")
        ):
            raw_job_status = str(res.get("status"))
            still_payload: Dict[str, Any] = {
                "ok": True,
                "timed_out": True,
                "job_id": job_id,
                "status": "still_running",
                "job_status": raw_job_status,
                "hint": (
                    f"Job {job_id} is still {raw_job_status}. "
                    f"Call jobs(action='wait', job_id='{job_id}') again to continue waiting."
                ),
            }
            if res.get("model") is not None:
                still_payload["model"] = res.get("model")
            if res.get("thinking") is not None:
                still_payload["thinking"] = res.get("thinking")
            if res.get("chat_url"):
                still_payload["chat_url"] = res.get("chat_url")
            return json.dumps(still_payload, indent=2, ensure_ascii=False), False
        if res.get("ok") and isinstance(res.get("result_text"), str) and res["result_text"].strip():
            cfg = autopilot.load_autopilot_config()
            body, comp_meta = _compact_reingest_body(
                autopilot,
                res["result_text"],
                str(res.get("result_path")) if res.get("result_path") else None,
                cfg,
                include_full_text=include_full_text,
            )
            saved_chars = res.get("reingest_saved_chars") or (comp_meta.get("saved_chars") if comp_meta else None)
            header = (
                f"[agy-bridge autopilot job={job_id}] status=done channel={res.get('channel')} "
                f"model={res.get('model')} thinking={res.get('thinking')} elapsed_ms={res.get('elapsed_ms')}"
            )
            if res.get("pool"):
                header += f" pool={res['pool']}"
            if saved_chars:
                header += f" reingest_saved_chars={saved_chars}"
            if res.get("response_cache_hit"):
                header += " response_cache_hit=true"
            if res.get("chat_url"):
                header += f" chat_url={res['chat_url']}"
            if res.get("result_path"):
                header += f" archive={res['result_path']}"
            return f"{header}\n\n{body}", False
        return json.dumps(res, indent=2, ensure_ascii=False), not bool(res.get("ok"))

    if action == "cancel":
        res = autopilot.cancel_job(job_id)
        return json.dumps(res, indent=2, ensure_ascii=False), not bool(res.get("ok"))

    return f"Unknown jobs action: {action!r}", True


def _handle_usage_tool(args: Dict[str, Any]) -> Tuple[str, bool]:
    import bridge  # noqa: E402
    import usage_report  # noqa: E402

    root = bridge.resolve_bridge_root(None)
    rep = usage_report.build_usage_report(
        root,
        days=int(args.get("days") if args.get("days") is not None else 14),
        today_only=bool(args.get("today", False)),
        since_iso=args.get("since") or None,
        until_iso=args.get("until") or None,
        include_synthetic=bool(args.get("include_synthetic", False)),
        model_filter=args.get("model") or None,
        channel_filter=args.get("channel") or None,
        task_type_filter=args.get("task_type") or None,
    )
    fmt = str(args.get("format") or "summary").strip().lower()
    if fmt == "json":
        return json.dumps(rep, indent=2, ensure_ascii=False), False
    return usage_report.render_usage_terminal(rep, show_cost=bool(args.get("show_cost", False))), False


_TOOL_HANDLERS = {
    "autopilot": _handle_autopilot_tool,
    "run": _handle_run_tool,
    "jobs": _handle_jobs_tool,
    "usage": _handle_usage_tool,
}


def handle_jsonrpc_message(msg: Any) -> Optional[Dict[str, Any]]:
    """Process one parsed JSON-RPC 2.0 message and return response dict (or None for notifications)."""
    if not isinstance(msg, dict):
        return {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "Invalid Request: expected JSON object"},
        }
    has_id = "id" in msg
    req_id = msg.get("id")
    method = msg.get("method")
    if not isinstance(method, str) or not method:
        if not has_id:
            return None
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32600, "message": "Invalid Request: missing method"},
        }

    # Notifications (no id) require no reply
    if not has_id:
        return None

    params = msg.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32602, "message": "Invalid params: expected object"},
        }

    if method == "initialize":
        requested = str(params.get("protocolVersion") or "").strip()
        protocol_version = (
            requested if requested in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
        )
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": protocol_version,
                "capabilities": {"tools": {}},
                "serverInfo": {
                    "name": SERVER_NAME,
                    "version": SERVER_VERSION,
                },
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOL_DEFINITIONS}}

    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": []}}

    if method == "resources/templates/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"resourceTemplates": []}}

    if method == "prompts/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"prompts": []}}

    if method == "tools/call":
        name = str(params.get("name") or "").strip()
        handler = _TOOL_HANDLERS.get(name)
        if handler is None:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": f"Unknown tool: {name}"},
            }
        raw_args = params.get("arguments")
        if raw_args is None:
            tool_args: Dict[str, Any] = {}
        elif isinstance(raw_args, dict):
            tool_args = raw_args
        elif isinstance(raw_args, str) and raw_args.strip().startswith("{"):
            try:
                parsed_args = json.loads(raw_args)
                if not isinstance(parsed_args, dict):
                    raise ValueError("must be JSON object")
                tool_args = parsed_args
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": f"Invalid arguments JSON: {exc}"},
                }
        else:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": f"Invalid params: arguments for '{name}' must be an object"},
            }

        try:
            # Isolate stray print() calls inside imported bridge modules from MCP stdout
            captured = io.StringIO()
            ctx = getattr(_DISPATCH_CTX, "current", None) or {}
            ctx_cm: Any = (
                _scoped_ctx_env(ctx)
                if name in ("autopilot", "usage")
                or (
                    name == "jobs"
                    and str(tool_args.get("action") or "list").strip().lower() != "wait"
                )
                else contextlib.nullcontext()
            )
            with ctx_cm:
                with contextlib.redirect_stdout(captured):
                    text, is_error = handler(tool_args)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": str(text)}],
                    "isError": bool(is_error),
                },
            }
        except BaseException as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"Tool error ({type(exc).__name__}): {exc}"}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def dispatch_rpc_request(
    msg: Any,
    context: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Process one JSON-RPC request with thread-local caller context."""
    prev_ctx = getattr(_DISPATCH_CTX, "current", None)
    _DISPATCH_CTX.current = dict(context) if isinstance(context, dict) else {}
    try:
        return handle_jsonrpc_message(msg)
    finally:
        _DISPATCH_CTX.current = prev_ctx


def _read_next_frame(stream: BinaryIO) -> Optional[Tuple[bytes, bool]]:
    """Read one JSON-RPC message supporting both Content-Length and NDJSON framing."""
    while True:
        line = stream.readline()
        if not line:
            return None
        stripped = line.strip()
        if not stripped:
            continue
        lower = stripped.lower()
        if lower.startswith(b"content-length:"):
            try:
                content_length = int(stripped.split(b":", 1)[1].strip())
            except ValueError:
                return (b"{}", True)
            if content_length < 0 or content_length > MAX_FRAME_BYTES:
                return None
            # Consume remaining headers until empty line
            while True:
                hdr = stream.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = stream.read(content_length)
            if not body:
                return None
            return (body, True)
        return (stripped, False)


def _write_frame(stream: BinaryIO, payload: Dict[str, Any], use_content_length: bool) -> None:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if use_content_length:
        header = f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii")
        stream.write(header + raw)
    else:
        stream.write(raw + b"\n")
    stream.flush()


def serve_stdio(
    in_stream: Optional[BinaryIO] = None,
    out_stream: Optional[BinaryIO] = None,
) -> int:
    inp = in_stream or sys.stdin.buffer
    out = out_stream or sys.stdout.buffer
    while True:
        frame = _read_next_frame(inp)
        if frame is None:
            break
        raw_bytes, use_cl = frame
        try:
            msg = json.loads(raw_bytes.decode("utf-8"))
        except Exception:
            _write_frame(
                out,
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "Parse error"},
                },
                use_cl,
            )
            continue
        reply = handle_jsonrpc_message(msg)
        if reply is not None:
            _write_frame(out, reply, use_cl)
    return 0


if __name__ == "__main__":
    raise SystemExit(serve_stdio())
