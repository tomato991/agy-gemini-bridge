#!/usr/bin/env python3
"""Zero-dependency Python 3 stdio MCP server for agy-gemini-bridge (v3.2.0).

Exposes 4 eager tools (autopilot, run, jobs, usage) over NDJSON and
Content-Length JSON-RPC 2.0 stdio with isolated library stdout.
"""
from __future__ import annotations

import argparse
import contextlib
import difflib
import inspect
import io
import json
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, BinaryIO, Dict, Iterator, List, Optional, Sequence, Tuple

SERVER_NAME = "agy-gemini-bridge"
SERVER_VERSION = "3.2.0"
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_PROTOCOL_VERSIONS = frozenset({"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"})
MAX_FRAME_BYTES, _PROC_ROOT, _UNSET = 16 * 1024 * 1024, "/proc", object()
_VALID_PRESETS = frozenset({"wish-plan", "wish-audit", "wish-implement", "wish-debug", "wish-compress"})


def _resolve_repo_root() -> Path:
    here = Path(__file__).resolve()
    if len(here.parents) >= 4 and (here.parents[3] / "autopilot.py").is_file():
        return here.parents[3]
    return Path(os.path.expanduser("~/.local/share/agy-gemini-bridge")).resolve()


_REPO_ROOT = _resolve_repo_root()
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from _bridge_util import _is_flock_held, make_ancestor_resolver as _make_ancestor_resolver, resolve_bridge_root, uuid4_hex  # noqa: E402

_resolve_agy_ancestor_identity = _make_ancestor_resolver(lambda: _PROC_ROOT)
_DISPATCH_CTX, _ENV_MUTATE_LOCK = threading.local(), threading.RLock()


def _guard_cache_root() -> Path:
    override = str(os.environ.get("AGY_GUARD_CACHE_DIR") or "").strip()
    return Path(os.path.expanduser(override)) if override else Path(os.path.expanduser("~")) / ".cache" / "agy-guard"

def _resolve_attribution_ids(explicit_trigger_id: Optional[str], explicit_decision_id: Optional[str]) -> Tuple[str, str, Optional[str], str]:
    """Resolve (trigger_id, decision_id, session_hash, offload_id) without cross-talk."""
    trigger_id = str(explicit_trigger_id or "").strip() or None
    decision_id = str(explicit_decision_id or "").strip() or None
    session_hash, offload_id = None, uuid4_hex()[:16]
    agy_pid, starttime, proc_conv_id = _resolve_agy_ancestor_identity()
    safe_start = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(starttime or "noproc")) or "noproc"
    smap_path = _guard_cache_root() / "session_map" / f"{int(agy_pid)}_{safe_start}.json"
    with contextlib.suppress(Exception):
        smap = json.loads(smap_path.read_text(encoding="utf-8")) if smap_path.is_file() else None
        if isinstance(smap, dict):
            raw_sh = str(smap.get("session_hash") or "").strip()
            if raw_sh:
                session_hash, trigger_id = raw_sh, trigger_id or f"agent:{raw_sh[:12]}"
            if decision_id is None:
                updated_ts = float(smap.get("updated_ts") or 0.0) if smap.get("updated_ts") is not None else 0.0
                if updated_ts > 0.0 and (time.time() - updated_ts) <= 300.0:
                    decision_id = str(smap.get("latest_decision_id") or "").strip() or None
    if trigger_id is None and (conv := proc_conv_id or str(os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or "").strip()):
        trigger_id = f"agent:{conv[:8]}"
    return trigger_id or "agent-unknown", decision_id or uuid4_hex()[:16], session_hash, offload_id

@contextlib.contextmanager
def _scoped_env(updates: Dict[str, Optional[str]]) -> Iterator[None]:
    """Temporarily apply non-empty env overrides and restore previous os.environ."""
    sentinel, saved = object(), {}
    with _ENV_MUTATE_LOCK:
        try:
            for k, v in updates.items():
                if v:
                    saved[k], os.environ[k] = os.environ.get(k, sentinel), v
            yield
        finally:
            for k, prev in saved.items():
                os.environ.pop(k, None) if prev is sentinel else os.environ.__setitem__(k, prev)

@contextlib.contextmanager
def _scoped_ctx_env(ctx: Optional[Dict[str, Any]]) -> Iterator[None]:
    raw_env = ctx.get("env") if isinstance(ctx, dict) else None
    diff = {k: v for k, v in raw_env.items() if isinstance(k, str) and isinstance(v, str) and v and os.environ.get(k) != v} if isinstance(raw_env, dict) else {}
    with (_scoped_env(diff) if diff else contextlib.nullcontext()):
        yield

def _call_with_supported_kwargs(fn: Any, base_kwargs: Dict[str, Any], extra_kwargs: Dict[str, Any]) -> Any:
    """Invoke fn passing extra_kwargs only for parameters accepted by signature."""
    call_kwargs = dict(base_kwargs)
    with contextlib.suppress(TypeError, ValueError):
        params = inspect.signature(fn).parameters
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        for key, val in extra_kwargs.items():
            if val is not None and (has_varkw or key in params):
                call_kwargs[key] = val
    return fn(**call_kwargs)

def _is_bridge_cmd_run_monkeypatched(bridge_mod: Any) -> bool:
    fn = getattr(bridge_mod, "cmd_run", None)
    return fn is not None and (type(fn).__module__.startswith("unittest.mock") or hasattr(fn, "assert_called") or getattr(fn, "__module__", None) != getattr(bridge_mod, "__name__", "bridge") or getattr(fn, "__name__", None) != "cmd_run")

def _is_heavy_request_compat(autopilot_mod: Any, model: Optional[str], thinking: Optional[str]) -> bool:
    heavy_fn = getattr(autopilot_mod, "is_heavy_request", None)
    if callable(heavy_fn):
        with contextlib.suppress(Exception):
            return bool(heavy_fn(model, thinking))
    low_m, low_t = str(model or "").strip().lower(), str(thinking or "").strip().lower()
    return ("neon" in low_m) or (low_t == "xhigh") or ("carbon" in low_m and low_t in ("high", "xhigh"))

def _env_num(env_key: str, default: float, lo: float, hi: Optional[float] = None) -> float:
    try:
        raw = os.environ.get(env_key, "").strip()
        val = float(raw) if raw else default
        return max(lo, min(hi, val) if hi is not None else val)
    except (TypeError, ValueError):
        return default

def _are_all_browser_slots_busy(
    autopilot_mod: Any, b_root: Path, *, is_heavy: bool = False, model: Optional[str] = None, thinking: Optional[str] = None,
) -> bool:
    """Non-blocking probe returning True only when legacy lock is held or all K slots (or heavy pool) are busy."""
    eff_heavy = bool(is_heavy) or (_is_heavy_request_compat(autopilot_mod, model, thinking) if (model is not None or thinking is not None) else False)
    for attr in ("are_all_browser_slots_busy", "is_browser_harness_lock_busy"):
        fn = getattr(autopilot_mod, attr, None)
        if callable(fn):
            try:
                if attr == "are_all_browser_slots_busy":
                    params = inspect.signature(fn).parameters
                    if "is_heavy" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
                        return bool(fn(b_root, is_heavy=eff_heavy))
                return bool(fn(b_root))
            except TypeError:
                with contextlib.suppress(Exception):
                    return bool(fn())
            except Exception:
                pass
    state_dir = b_root / "00_STATE"
    if _is_flock_held(state_dir / "browser_harness.lock"):
        return True
    slots_dir = state_dir / "browser_slots"
    if not slots_dir.is_dir():
        return False
    k = int(_env_num("AGY_BRIDGE_MAX_PARALLEL_TABS", 6, 1, 8))
    if all(_is_flock_held(slots_dir / f"slot_{i}.lock") for i in range(k)):
        return True
    if eff_heavy:
        h = int(_env_num("AGY_BRIDGE_MAX_HEAVY_TABS", min(k, 4), 1, k))
        return all(_is_flock_held(slots_dir / f"heavy_{i}.lock") for i in range(h))
    return False


def _ensure_payload_chat_url(autopilot_mod: Any, job_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Ensure wait/error payloads surface chat_url (including from .chat_url sidecar) when present."""
    out = dict(payload)
    if not str(out.get("chat_url") or "").strip() and job_id:
        with contextlib.suppress(Exception):
            sc_fn, jp_fn = getattr(autopilot_mod, "_read_chat_url_sidecar", None), getattr(autopilot_mod, "_job_file_path", None)
            if callable(sc_fn) and callable(jp_fn) and (sc_url := str(sc_fn(jp_fn(job_id)) or "").strip()):
                out["chat_url"] = sc_url
    chat_url = str(out.get("chat_url") or "").strip()
    if chat_url and not bool(out.get("ok")):
        err_val = out.get("error")
        if isinstance(err_val, str) and err_val.strip():
            if chat_url not in err_val:
                out["error"] = f"{err_val} (chat_url={chat_url})"
        elif err_val is None or not str(err_val).strip():
            out["error"] = f"Job {job_id} failed (chat_url={chat_url})"
    return out

def _wait_job_with_budget(autopilot_mod: Any, job_id: str, timeout_budget_s: float, *, include_full_text: bool = False) -> Dict[str, Any]:
    """Call autopilot.wait_job honoring its timeout and include_full_text parameters."""
    budget = max(0.01, float(timeout_budget_s))
    with contextlib.suppress(TypeError, ValueError):
        params = inspect.signature(autopilot_mod.wait_job).parameters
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
    return autopilot_mod.wait_job(job_id, timeout_s=budget)

def _compact_reingest_body(autopilot_mod: Any, body: str, result_path: Optional[str], cfg: Dict[str, Any], *, include_full_text: bool = False) -> Tuple[str, Optional[Dict[str, Any]]]:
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
        with contextlib.suppress(Exception):
            comp = compact_fn(body, result_path=str(result_path) if result_path else None, max_chars=rmax, mode=rmode)
            if isinstance(comp, dict) and isinstance(comp.get("text"), str):
                return comp["text"], comp
    pointer = f"\n\n[Full output archived at {result_path}]" if result_path else "\n\n[Output truncated]"
    comp_text = body[: max(200, rmax - len(pointer))].rstrip() + pointer
    return comp_text, {"compacted": True, "original_chars": len(body), "compacted_chars": len(comp_text), "saved_chars": max(0, len(body) - len(comp_text))}

def _format_header_extras(raw_res: Dict[str, Any], result_path: Any, *, include_account: bool = True) -> List[str]:
    extras = [f"{lk}={val}" for rk, lk in (("pool", "pool"), ("account_index", "account"), ("preset", "preset"), ("slot_id", "slot"), ("queue_wait_ms", "queue_wait_ms"), ("reingest_saved_chars", "reingest_saved_chars")) if (include_account or rk in ("pool", "reingest_saved_chars")) and (val := raw_res.get(rk)) is not None and (rk in ("account_index", "slot_id", "queue_wait_ms") or val)]
    if raw_res.get("response_cache_hit"):
        extras.append("response_cache_hit=true")
    if raw_res.get("chat_url"):
        extras.append(f"chat_url={raw_res['chat_url']}")
    if result_path:
        extras.append(f"archive={result_path}")
    return extras

def _format_run_markdown(*, task_id: Any, channel: Any, used_model: Any, thinking: Any, elapsed_ms: Any, result_path: Any, body: str, raw_res: Dict[str, Any]) -> str:
    head = " ".join([f"[agy-bridge] task_id={task_id} channel={channel} model={used_model} thinking={thinking} elapsed_ms={elapsed_ms}", *_format_header_extras(raw_res, result_path)])
    return f"{head}\n\n{body}" if body else f"{head}\n\n{json.dumps(raw_res, indent=2, ensure_ascii=False)}"

def _prop(ptype: str, desc: str, *, enum: Optional[Sequence[str]] = None, default: Any = _UNSET, items: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {"type": ptype, "description": desc}
    if enum is not None: out["enum"] = list(enum)
    if items is not None: out["items"] = items
    if default is not _UNSET: out["default"] = default
    return out

def _ann(read_only: bool, idempotent: bool, open_world: bool) -> Dict[str, bool]:
    return {"readOnlyHint": read_only, "destructiveHint": False, "idempotentHint": idempotent, "openWorldHint": open_world}

def _schema(props: Dict[str, Any], required: Optional[List[str]] = None) -> Dict[str, Any]:
    return {"type": "object", "properties": props, **({"required": required} if required is not None else {})}

def _format_tool_error(msg: str, hint: str = "Verify arguments via tools/list or check jobs(action='list').") -> str:
    text = str(msg or "").strip()
    return text if (not text or text.startswith("{") or "Hint:" in text) else f"{' '.join(text.splitlines()).strip()}\nHint: {' '.join(hint.splitlines()).strip()}"

def _json_resp(data: Any, *, is_error: bool = False) -> Tuple[str, bool]:
    return json.dumps(data, indent=2, ensure_ascii=False), is_error

def _read_text_quiet(path: Any) -> str:
    if isinstance(path, str) and os.path.isfile(path):
        with contextlib.suppress(OSError):
            return Path(path).read_text(encoding="utf-8", errors="replace")
    return ""

def _opt_int(val: Any, *, round_float: bool = False) -> Optional[int]:
    if val is None:
        return None
    try:
        return int(round(float(val)) if round_float else int(val))
    except (TypeError, ValueError):
        return None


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
        "annotations": _ann(False, True, False),
        "inputSchema": _schema({
            "action": _prop("string", "Autopilot or multi-pool control action.", enum=("on", "off", "status", "pools", "hybrid", "enforce", "advisory", "sensitivity", "daemon_start", "daemon_stop", "daemon_reset")),
            "everyday": _prop("boolean", "Enable everyday conversation auto-triggering (default true on 'on')."),
            "background_dispatch": _prop("boolean", "Enable speculative background pre-dispatch of pure everyday prompts when warm pool is alive."),
            "warm_daemon": _prop("boolean", "Pre-warm persistent Warm Ego Lite Tab Pool daemon in background (default false unless browser_policy='warm-pool')."),
            "existing_attached_bg_dispatch": _prop("boolean", "Opt-in background pre-dispatch when reusing an already-attached Chrome session (default false)."),
            "browser_policy": _prop("string", "Browser reuse/launch policy: existing-only (never launch), existing-first (default), or warm-pool.", enum=("existing-only", "existing-first", "warm-pool")),
            "trigger_sensitivity": _prop("string", "Trigger classifier sensitivity: 'conservative' (fewer nudges, higher threshold), 'balanced' (default), or 'proactive' (catches multi-doc/planning prompts earlier).", enum=("conservative", "balanced", "proactive")),
            "stop_daemon": _prop("boolean", "When action='off', also stop the WarmPoolDaemon process."),
            "toolSummary": _prop("string", "Optional brief 2-5 word summary for host UI."),
        }, ["action"]),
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
        "annotations": _ann(True, False, True),
        "inputSchema": _schema({
            "prompt": _prop("string", "Task instructions or question to offload to Web Gemini / local :11435."),
            "title": _prop("string", "Short descriptive title (default derived from prompt)."),
            "task_type": _prop("string", "Offload task category (default: research).", enum=("research", "architecture", "blind-audit", "data-analysis", "design-canvas", "content-draft")),
            "project": _prop("string", "Optional local git repo/project directory when passing files, diff, or github-mcp."),
            "files": _prop("string", "Optional comma-separated relative file paths under project."),
            "diff": _prop("boolean", "Include sanitized git diff from project."),
            "from_brain": _prop("string", "Optional Antigravity brain session ID or 'latest' to attach <=24 KiB sanitized handoff."),
            "model": _prop("string", "Target Web Gemini model: '4 Hydrogen' (+ thinking='High') is the built-in default for everyday doc/comparison/explanation/Q&A ('research' without 'files'/'diff') AND writing/execution ('content-draft', 'design-canvas', 'data-analysis'); '4 Neon' (+ thinking='XHigh') for deep planning, architecture, heavy files/diff audits, and concise final review verdicts; '4 Carbon' (+ thinking='Low') is an optional manual override."),
            "thinking": _prop("string", "Thinking level hint: 'Low', 'Medium', 'High', or 'XHigh' (recommended: 'High' with '4 Hydrogen' as the built-in default for everyday Q&A/doc/comparison and writing/execution, 'XHigh' with '4 Neon' for deep planning/audits/concise verdicts, 'Low' with optional manual '4 Carbon' override)."),
            "mode": _prop("string", "Execution channel (default: auto).", enum=("auto", "ego-browser", "browser-harness", "cdp", "local-llm", "http-api", "bundle")),
            "transport": _prop("string", "Data-plane transport (default: auto).", enum=("auto", "inline", "bundle", "github-mcp")),
            "preset": _prop("string", "Optional Poteto-Mode wish-driven prompt preset.", enum=("wish-plan", "wish-audit", "wish-implement", "wish-debug", "wish-compress")),
            "compact": _prop("boolean", "Apply compact output contract to reduce token output (default: true).", default=True),
            "include_full_text": _prop("boolean", "Return full verbatim output in MCP response even if larger than reingest_max_chars (default: false; full output is always archived on disk).", default=False),
            "no_cache": _prop("boolean", "Bypass cross-session TTL response cache and force fresh execution (default: false).", default=False),
            "background": _prop("boolean", "If true, dispatch detached background job and return job_id immediately."),
            "reuse_existing": _prop("boolean", "Reuse an already-open Chrome/Web Gemini tab instead of launching a new browser (auto-enabled by browser_policy='existing-only')."),
            "no_launch": _prop("boolean", "Never launch a new browser or WarmPoolDaemon; fail closed if no existing browser is available."),
            "timeout_seconds": _prop("integer", "Execution timeout in seconds (default: 360 for 4 Neon, 4 Carbon High/XHigh, XHigh thinking, or files/diff with High/Neon/Carbon, auto-scaling +60s per 64 KiB beyond 64 KiB up to 900s; 240 for standard 4 Hydrogen High / execution / everyday tasks; 180 for manual 4 Carbon Low overrides)."),
            "trigger_id": _prop("string", "Optional trigger correlation identifier from guard hook."),
            "decision_id": _prop("string", "Optional guard_decision correlation identifier."),
            "role": _prop("string", "Optional explicit target role label (4 Neon | 4 Hydrogen | 4 Carbon)."),
            "toolSummary": _prop("string", "Optional brief 2-5 word summary for host UI."),
        }, ["prompt"]),
    },
    {
        "name": "jobs",
        "description": (
            "Manage background autopilot & async bridge jobs (like manage_task): "
            "action='wait' blocks briefly until a background job (including PreInvocation auto-dispatched jobs) finishes and returns its Markdown answer; "
            "'list' lists recent/active jobs; 'status' checks one job; 'cancel' stops a running job; 'handoff' writes a sanitized HANDOFF.md."
        ),
        "annotations": _ann(False, True, False),
        "inputSchema": _schema({
            "action": _prop("string", "Job or handoff action.", enum=("list", "status", "wait", "cancel", "handoff")),
            "job_id": _prop("string", "Target background job ID (required for status|cancel, or wait unless job_ids is set)."),
            "job_ids": _prop("array", "Optional list of job IDs for multi-job action='wait' in one round-trip.", items={"type": "string"}),
            "wait_mode": _prop("string", "For multi-job action='wait': return on first completion ('any') or all ('all').", enum=("any", "all"), default="all"),
            "prefix": _prop("string", "Optional job ID prefix filter for action='list'."),
            "status_filter": _prop("string", "Optional status filter for action='list'.", enum=("queued", "running", "done", "error", "cancelled")),
            "limit": _prop("integer", "Max jobs to return for action='list' (default: 20)."),
            "timeout_seconds": _prop("number", "Max seconds to wait for action='wait' (default: 120)."),
            "include_full_text": _prop("boolean", "For action='wait'|'status': return full verbatim result_text without re-ingestion compaction (default: false).", default=False),
            "from_brain": _prop("string", "For action='handoff': conversation ID or 'latest' (default: latest)."),
            "project": _prop("string", "For action='handoff': optional repository path for git status/diff stat."),
            "out_path": _prop("string", "For action='handoff': optional file path to write HANDOFF.md."),
            "toolSummary": _prop("string", "Optional brief 2-5 word summary for host UI."),
        }, ["action"]),
    },
    {
        "name": "usage",
        "description": (
            "Query agy-gemini-bridge invocation counts, Bridge tokens consumed (Web Gemini vs Local :11435), "
            "direct 1x input offloaded, compression ratio, official AGY analytics metrics "
            "(avg input/step, cache hit rate, API-equiv ref), latency percentiles, and AGY auto-trigger conversion funnel."
        ),
        "annotations": _ann(True, True, False),
        "inputSchema": _schema({
            "days": _prop("integer", "Lookback window in days (0 = all-time, default: 14)."),
            "today": _prop("boolean", "If true, show only today's usage and auto-triggers."),
            "since": _prop("string", "Optional ISO-8601 start timestamp (inclusive) for exact-clock matching."),
            "until": _prop("string", "Optional ISO-8601 end timestamp (exclusive) for exact-clock matching."),
            "show_cost": _prop("boolean", "Include optional 1x API-equivalent reference USD column/line in terminal output (default: false, pure-Tokens)."),
            "model": _prop("string", "Optional model substring filter (e.g. '4 Neon', '4 Carbon')."),
            "channel": _prop("string", "Optional channel filter (e.g. 'ego-browser', 'local-llm', 'github-mcp')."),
            "task_type": _prop("string", "Optional task type filter."),
            "include_synthetic": _prop("boolean", "Include synthetic test/smoke events (default: false)."),
            "format": _prop("string", "Output format: human-readable terminal table ('summary', default) or structured JSON ('json').", enum=("summary", "json")),
            "toolSummary": _prop("string", "Optional brief 2-5 word summary for host UI."),
        }),
    },
]


def _handle_autopilot_tool(args: Dict[str, Any]) -> Tuple[str, bool]:
    import autopilot  # noqa: E402

    action = str(args.get("action") or "status").strip().lower()
    if action in ("on", "hybrid", "enforce", "advisory"):
        raw_warm, raw_att = args.get("warm_daemon"), args.get("existing_attached_bg_dispatch")
        return _json_resp(_call_with_supported_kwargs(
            autopilot.autopilot_enable,
            {"mode": action if action in ("enforce", "hybrid") else "advisory", "everyday": bool(args.get("everyday", True)), "background_dispatch": bool(args.get("background_dispatch", True)), "warm_daemon": (bool(raw_warm) if raw_warm is not None else None), "browser_policy": args.get("browser_policy"), "trigger_sensitivity": args.get("trigger_sensitivity")},
            {"existing_attached_bg_dispatch": (bool(raw_att) if raw_att is not None else None)},
        ))
    if action == "sensitivity":
        raw_sens = args.get("trigger_sensitivity")
        if not raw_sens:
            return _format_tool_error("Missing required parameter: 'trigger_sensitivity'", "Pass trigger_sensitivity='conservative'|'balanced'|'proactive'."), True
        try:
            norm_sens = autopilot.normalize_trigger_sensitivity(raw_sens, strict=True)
        except ValueError as exc:
            return _format_tool_error(str(exc), "Use trigger_sensitivity='conservative'|'balanced'|'proactive'."), True
        saved = autopilot.save_guard_config_patch({"trigger_sensitivity": norm_sens})
        return _json_resp({"ok": True, "trigger_sensitivity": autopilot.resolve_trigger_sensitivity(cfg=saved), "guard_config_path": str(autopilot.guard_config_path())})
    if action == "off":
        return _json_resp(autopilot.autopilot_disable(stop_daemon=bool(args.get("stop_daemon", False))))
    if action == "status":
        return _json_resp(autopilot.autopilot_status())
    if action == "pools":
        fn = getattr(autopilot, "autopilot_pools", None)
        return _json_resp(fn() if callable(fn) else {"ok": True, "status": autopilot.autopilot_status()})
    if action == "daemon_start":
        return _json_resp(autopilot.trigger_background_warm_daemon(force=True))
    if action in ("daemon_stop", "daemon_reset"):
        import relay_daemon  # noqa: E402
        return _json_resp(getattr(relay_daemon, action)())
    return _format_tool_error(f"Unknown autopilot action: {action!r}", "Valid actions: on, off, status, pools, hybrid, enforce, advisory, sensitivity, daemon_start, daemon_stop, daemon_reset."), True


def _parse_run_args(args: Dict[str, Any], bridge_mod: Any, autopilot_mod: Any) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    prompt = str(args.get("prompt") or "").strip()
    if not prompt:
        return None, _format_tool_error("Missing required parameter: 'prompt'", "Pass prompt='...' to run.")
    raw_preset = str(args.get("preset") or "").strip() or None
    if raw_preset and raw_preset not in _VALID_PRESETS:
        return None, _format_tool_error(f"Invalid preset {raw_preset!r}; expected one of {', '.join(sorted(_VALID_PRESETS))}", "Pick a valid preset or omit preset.")
    task_type = str(args.get("task_type") or "research").strip()
    if task_type not in bridge_mod.TASK_TYPES:
        task_type = "research"
    raw_files = args.get("files")
    file_list = [p.strip() for p in raw_files.split(",") if p.strip()] if (isinstance(raw_files, str) and raw_files.strip()) else ([str(p).strip() for p in raw_files if str(p).strip()] if isinstance(raw_files, list) else None)
    cfg, diff = autopilot_mod.load_autopilot_config(), bool(args.get("diff", False))
    model, thinking, default_tmo = autopilot_mod.resolve_model_routing(cfg, task_type=task_type, files=file_list, diff=diff, model=str(args.get("model") or "").strip() or None, thinking=str(args.get("thinking") or "").strip() or None, source="mcp_run")
    mode, transport = str(args.get("mode") or "auto").strip(), str(args.get("transport") or "auto").strip()
    ctx = getattr(_DISPATCH_CTX, "current", None) or {}
    project = str(args.get("project") or "").strip() or (str(ctx["cwd"]) if ctx.get("cwd") and (file_list or diff or transport == "github-mcp") else None)
    vol_fn = getattr(autopilot_mod, "compute_volume_aware_timeout", None)
    eff_tmo = int(vol_fn(default_tmo, files=file_list, project=project)) if callable(vol_fn) else int(default_tmo)
    explicit_tmo = max(10, min(900, int(args["timeout_seconds"]))) if args.get("timeout_seconds") is not None else None
    policy_nl = autopilot_mod.effective_no_launch(cfg=cfg)
    raw_nl, raw_reuse = args.get("no_launch"), args.get("reuse_existing")
    no_launch = (bool(raw_nl) or policy_nl) if raw_nl is not None else policy_nl
    trig, dec, sh, off = _resolve_attribution_ids(str(args.get("trigger_id") or "").strip() or None, str(args.get("decision_id") or "").strip() or None)
    if trig == "agent-unknown" and ctx.get("session_id"):
        trig = f"agent:{str(ctx['session_id'])[:12]}"
    return {
        "prompt": prompt, "title": str(args.get("title") or "").strip() or prompt.splitlines()[0][:64].strip() or "Bridge Task",
        "task_type": task_type, "files": file_list, "diff": diff, "cfg": cfg, "model": model, "thinking": thinking, "mode": mode, "transport": transport,
        "project": project, "from_brain": str(args.get("from_brain") or "").strip() or None, "preset": raw_preset,
        "compact": bool(args["compact"]) if args.get("compact") is not None else bool(cfg.get("compact_output_default", True)),
        "include_full_text": bool(args.get("include_full_text", False)), "no_cache": bool(args.get("no_cache", False)),
        "explicit_timeout_s": explicit_tmo, "timeout_s": explicit_tmo if explicit_tmo is not None else max(10, min(900, eff_tmo)),
        "no_launch": no_launch, "reuse_existing": (bool(raw_reuse) or no_launch) if raw_reuse is not None else no_launch,
        "trigger_id": trig, "decision_id": dec, "session_hash": sh, "offload_id": off, "ctx": ctx,
        "is_synthetic": bool(args.get("synthetic", False)) or (os.environ.get("AGY_BRIDGE_SYNTHETIC") == "1"),
    }, None


def _build_run_namespace(p: Dict[str, Any], bridge_mod: Any) -> argparse.Namespace:
    return argparse.Namespace(
        bridge_root=None, remote=None, no_sync=True, type=p["task_type"], title=p["title"], project=p["project"],
        files=p["files"], diff=p["diff"], extra_context=None, from_brain=p["from_brain"], brain_max_kb=16, brain_turns=6,
        max_snapshot_kb=512, model=p["model"], thinking=p["thinking"], instructions=p["prompt"], mode=p["mode"],
        transport=p["transport"], writeback="dom", git_remote=None, sync_repo=None, allow_dirty=False, attach=None,
        tool_mode="", timeout=p["timeout_s"], cdp_url=bridge_mod.DEFAULT_CDP_URL,
        llm_url=str(p["cfg"].get("local_llm_url") or bridge_mod.DEFAULT_LLM_URL),
        llm_model=str(p["cfg"].get("local_llm_model") or bridge_mod.DEFAULT_LLM_MODEL),
        gem_url=None, account_url=None, preset=p["preset"], compact=p["compact"], full_stdout=p["include_full_text"],
        reuse_existing=p["reuse_existing"], no_launch=p["no_launch"], attach_existing=False,
        wait_allow=bridge_mod.DEFAULT_WAIT_ALLOW_SECONDS, devtools_active_port_file=None,
        upload_timeout=bridge_mod.DEFAULT_UPLOAD_TIMEOUT_SECONDS, debug_upload=False, gem_slots=False, async_sync=True,
        cold=False, strict_warm_pool=False, pool_size=None, no_cache=p["no_cache"], synthetic=p["is_synthetic"],
        trigger_id=p["trigger_id"], decision_id=p["decision_id"], session_hash=p["session_hash"], offload_id=p["offload_id"],
    )


def _still_running_payload(job_id: str, res: Dict[str, Any]) -> Tuple[str, bool]:
    st_str = str(res.get("status"))
    still: Dict[str, Any] = {"ok": True, "timed_out": True, "job_id": job_id, "status": "still_running", "job_status": st_str, "hint": f"Job {job_id} is still {st_str}. Call jobs(action='wait', job_id='{job_id}') again to continue waiting."}
    for k in ("model", "thinking", "chat_url"):
        if res.get(k) is not None and (k != "chat_url" or res[k]):
            still[k] = res[k]
    return _json_resp(still)


def _handle_run_tool(args: Dict[str, Any]) -> Tuple[str, bool]:
    import autopilot  # noqa: E402
    import bridge  # noqa: E402

    p, err = _parse_run_args(args, bridge, autopilot)
    if err is not None or p is None:
        return err or "Invalid run arguments", True
    try:
        import analytics as _analytics  # noqa: E402
        eff_role = _analytics.normalize_role_label(str(args.get("role") or "").strip() or p["model"])
    except Exception:
        _analytics, eff_role = None, str(args.get("role") or "").strip() or p["model"]  # type: ignore[assignment]

    def _log_correlation(status: str, *, task_id: Optional[str] = None, channel: Optional[str] = None, used_model: Optional[str] = None, elapsed_ms: Optional[int] = None, slot_id: Optional[int] = None, queue_wait_ms: Optional[int] = None, pool: Optional[str] = None, account_index: Optional[int] = None, cascade_hops: Optional[int] = None, reingest_saved_tokens_est: Optional[int] = None, req_preset: Optional[str] = None, note: str = "") -> None:
        if _analytics is None:
            return
        with contextlib.suppress(Exception):
            opt_fields: Dict[str, Any] = {"session_hash": p["session_hash"], "offload_id": p["offload_id"], "slot_id": slot_id, "queue_wait_ms": queue_wait_ms}
            for k, v in (("pool", pool), ("account_index", account_index), ("cascade_hops", cascade_hops), ("reingest_saved_tokens_est", reingest_saved_tokens_est), ("preset", req_preset)):
                if v is not None:
                    opt_fields[k] = v
            _call_with_supported_kwargs(_analytics.record_bridge_run_event, {
                "bridge_root": resolve_bridge_root(None), "status": status, "role": _analytics.normalize_role_label(args.get("role") or used_model or p["model"]),
                "model": str(used_model or p["model"] or ""), "thinking": p["thinking"], "task_type": p["task_type"], "task_id": task_id,
                "channel": channel, "trigger_id": p["trigger_id"], "decision_id": p["decision_id"], "elapsed_ms": elapsed_ms, "synthetic": p["is_synthetic"], "note": note,
            }, opt_fields)

    raw_ctx_env = p["ctx"].get("env")
    corr_env: Dict[str, Optional[str]] = {k: v for k, v in raw_ctx_env.items() if isinstance(k, str) and isinstance(v, str) and v} if isinstance(raw_ctx_env, dict) else {}
    corr_env.update({"AGY_BRIDGE_TRIGGER_ID": p["trigger_id"], "AGY_BRIDGE_DECISION_ID": p["decision_id"], "AGY_BRIDGE_SESSION_HASH": p["session_hash"], "AGY_BRIDGE_OFFLOAD_ID": p["offload_id"]})

    def _spawn_bg(source_label: str) -> Dict[str, Any]:
        with _scoped_env(corr_env):
            return _call_with_supported_kwargs(autopilot.spawn_background_job, {
                "prompt": p["prompt"], "title": p["title"], "task_type": p["task_type"], "model": p["model"], "thinking": p["thinking"], "mode": p["mode"],
                "transport": p["transport"], "project": p["project"], "files": p["files"], "diff": p["diff"], "from_brain": p["from_brain"], "source": source_label,
                "synthetic": p["is_synthetic"], "timeout_seconds": p["explicit_timeout_s"], "reuse_existing": p["reuse_existing"], "no_launch": p["no_launch"],
                "trigger_id": p["trigger_id"], "decision_id": p["decision_id"], "role": eff_role,
            }, {"session_hash": p["session_hash"], "offload_id": p["offload_id"], "preset": p["preset"], "compact": p["compact"], "no_cache": p["no_cache"]})

    if bool(args.get("background", False)):
        res = _spawn_bg("mcp_background")
        ok = bool(res.get("dispatched", False))
        _log_correlation("start" if ok else "error", task_id=str(res.get("job_id") or "") or None, note="" if ok else str(res.get("error") or res.get("reason") or "dispatch_failed"))
        return _json_resp(res, is_error=not ok)

    if not _is_bridge_cmd_run_monkeypatched(bridge) and os.environ.get("AGY_BRIDGE_MCP_SYNC_DIRECT", "") != "1":
        b_root, is_heavy_req = resolve_bridge_root(None), _is_heavy_request_compat(autopilot, p["model"], p["thinking"])
        lock_ff = _env_num("AGY_BRIDGE_LOCK_FAST_FAIL_S", 15.0, 0.0)
        if _are_all_browser_slots_busy(autopilot, b_root, is_heavy=is_heavy_req):
            deadline, poll_s = time.monotonic() + lock_ff, (min(0.5, max(0.01, lock_ff / 3.0)) if lock_ff > 0 else 0.0)
            while time.monotonic() < deadline:
                time.sleep(min(poll_s, max(0.005, deadline - time.monotonic())))
                if not _are_all_browser_slots_busy(autopilot, b_root, is_heavy=is_heavy_req):
                    break
            if _are_all_browser_slots_busy(autopilot, b_root, is_heavy=is_heavy_req):
                q_res = _spawn_bg("mcp_run")
                if not bool(q_res.get("dispatched", False)):
                    _log_correlation("error", note=str(q_res.get("error") or q_res.get("reason") or "browser_busy_spawn_failed"))
                    return _json_resp(q_res, is_error=True)
                jid = str(q_res["job_id"])
                _log_correlation("start", task_id=jid, note="queued_async:browser_busy")
                return _json_resp({"ok": True, "status": "queued_async", "reason": "browser_busy", "job_id": jid, "hint": f"Call bridge_jobs(action='wait', job_id='{jid}')"})

        if os.environ.get("AGY_BRIDGE_MCP_SYNC_AUTO_PROMOTE", "1") == "1":
            budget = min(float(p["timeout_s"]), _env_num("AGY_BRIDGE_MCP_SYNC_BUDGET_S", 120.0, 0.01))
            p_res = _spawn_bg("mcp_run")
            if not bool(p_res.get("dispatched", False)):
                _log_correlation("error", note=str(p_res.get("error") or p_res.get("reason") or "auto_promote_spawn_failed"))
                return _json_resp(p_res, is_error=True)
            jid = str(p_res["job_id"])
            _log_correlation("start", task_id=jid)
            w_res = _wait_job_with_budget(autopilot, jid, budget, include_full_text=p["include_full_text"])
            if isinstance(w_res, dict):
                w_res = _ensure_payload_chat_url(autopilot, jid, w_res)
            if w_res.get("timed_out"):
                prom = {"ok": True, "status": "promoted_to_async", "reason": "sync_budget_exceeded", "job_id": jid, "hint": f"Call bridge_jobs(action='wait', job_id='{jid}')"}
                if w_res.get("chat_url"):
                    prom["chat_url"] = w_res["chat_url"]
                return _json_resp(prom)
            if w_res.get("ok"):
                rp = w_res.get("result_path")
                body = _read_text_quiet(rp) or (w_res["result_text"] if isinstance(w_res.get("result_text"), str) else "")
                body, comp_meta = _compact_reingest_body(autopilot, body, str(rp) if rp else None, p["cfg"], include_full_text=p["include_full_text"])
                if comp_meta and comp_meta.get("compacted") and not w_res.get("reingest_saved_chars"):
                    w_res = {**w_res, "reingest_saved_chars": comp_meta.get("saved_chars")}
                return _format_run_markdown(task_id=w_res.get("task_id") or jid, channel=w_res.get("channel"), used_model=w_res.get("model") or p["model"], thinking=w_res.get("thinking") or p["thinking"], elapsed_ms=w_res.get("elapsed_ms"), result_path=rp, body=body, raw_res=w_res), False
            return _json_resp(w_res, is_error=True)

    _log_correlation("start")
    t0 = time.monotonic()
    try:
        with _scoped_env(corr_env):
            res = bridge.cmd_run(_build_run_namespace(p, bridge))
    except BaseException as exc:
        _log_correlation("error", elapsed_ms=int(round(max(0.0, time.monotonic() - t0) * 1000)), note=f"{type(exc).__name__}: {exc}")
        raise
    wall_ms = int(round(max(0.0, time.monotonic() - t0) * 1000))
    task_id, channel, used_model = res.get("task_id") or res.get("taskId"), res.get("channel") or res.get("mode"), res.get("selected_model") or p["model"]
    elapsed_ms = _opt_int(res.get("elapsed_ms"), round_float=True)
    if elapsed_ms is None and res.get("total_wall_s") is not None:
        with contextlib.suppress(TypeError, ValueError):
            elapsed_ms = int(round(float(res["total_wall_s"]) * 1000.0))
    elapsed_ms = wall_ms if elapsed_ms is None else elapsed_ms
    raw_status = str(res.get("status") or "OK").strip().upper()
    final_status = "partial" if "PARTIAL" in raw_status else ("error" if (raw_status in ("ERROR", "FAIL", "FAILED") or res.get("error")) else "complete")
    result_path = res.get("archived_result") or res.get("result_path") or res.get("outbox_result")
    body = _read_text_quiet(result_path) or (res["result_md"] if isinstance(res.get("result_md"), str) else "")
    orig_len = len(body)
    body, comp_meta = _compact_reingest_body(autopilot, body, str(result_path) if result_path else None, p["cfg"], include_full_text=p["include_full_text"])
    eff_saved_tok = int(res["reingest_saved_tokens_est"]) if res.get("reingest_saved_tokens_est") is not None else None
    if comp_meta and comp_meta.get("compacted"):
        saved_chars = int(comp_meta.get("saved_chars") or max(0, orig_len - len(body)))
        if saved_chars > 0:
            res = dict(res)
            res.setdefault("reingest_saved_chars", saved_chars)
            if not eff_saved_tok:
                eff_saved_tok = max(1, (saved_chars + 3) // 4)
                res["reingest_saved_tokens_est"] = eff_saved_tok
    _log_correlation(
        final_status, task_id=str(task_id) if task_id else None, channel=str(channel) if channel else None, used_model=str(used_model) if used_model else None,
        elapsed_ms=elapsed_ms, slot_id=_opt_int(res.get("slot_id")), queue_wait_ms=_opt_int(res.get("queue_wait_ms"), round_float=True),
        pool=str(res["pool"]) if res.get("pool") else None, account_index=_opt_int(res.get("account_index")), cascade_hops=_opt_int(res.get("cascade_hops")),
        reingest_saved_tokens_est=eff_saved_tok, req_preset=p["preset"], note=str(res.get("error") or ""),
    )
    return _format_run_markdown(task_id=task_id, channel=channel, used_model=used_model, thinking=p["thinking"], elapsed_ms=elapsed_ms, result_path=result_path, body=body, raw_res=res), False


def _handle_jobs_tool(args: Dict[str, Any]) -> Tuple[str, bool]:
    import autopilot  # noqa: E402

    action = str(args.get("action") or "list").strip().lower()
    if action == "list":
        jobs = autopilot.list_jobs(limit=max(1, min(100, int(args.get("limit") or 20))), status_filter=args.get("status_filter") or None, prefix=str(args.get("prefix") or "").strip() or None)
        return _json_resp({"ok": True, "count": len(jobs), "jobs": jobs})
    if action == "handoff":
        import bridge  # noqa: E402
        ctx = getattr(_DISPATCH_CTX, "current", None) or {}
        proj = str(args.get("project") or "").strip() or (str(ctx["cwd"]) if ctx.get("cwd") else None)
        return _json_resp(bridge.cmd_handoff(argparse.Namespace(bridge_root=None, remote=None, no_sync=True, from_brain=str(args.get("from_brain") or "latest"), project=proj, max_kb=16, brain_turns=6, out=str(args.get("out_path") or "").strip() or None, synthetic=False)))

    raw_job_ids = args.get("job_ids")
    if action == "wait" and isinstance(raw_job_ids, list) and raw_job_ids:
        wm = str(args.get("wait_mode") or "all").strip().lower()
        multi_res = autopilot.wait_jobs([str(x) for x in raw_job_ids], wait_mode=wm if wm in ("any", "all") else "all", timeout_s=float(args.get("timeout_seconds") or 120.0), include_full_text=bool(args.get("include_full_text", False)))
        return _json_resp(multi_res, is_error=not bool(multi_res.get("ok")))

    job_id = str(args.get("job_id") or "").strip()
    if not job_id:
        return _format_tool_error(f"Missing required parameter 'job_id' for action='{action}'", "Pass job_id='...' or call jobs(action='list')."), True
    include_full_text = bool(args.get("include_full_text", False))
    if action == "status":
        job = autopilot.get_job(job_id, include_result=include_full_text)
        return _json_resp({"ok": True, "job": job}) if job is not None else (_format_tool_error(f"Job not found: {job_id}", "Call jobs(action='list') to inspect active and recent job IDs."), True)
    if action == "cancel":
        res = autopilot.cancel_job(job_id)
        return _json_resp(res, is_error=not bool(res.get("ok")))
    if action != "wait":
        return _format_tool_error(f"Unknown jobs action: {action!r}", "Valid actions: list, status, wait, cancel, handoff."), True

    timeout_s, cancel_ev = float(args.get("timeout_seconds") or 120.0), (getattr(_DISPATCH_CTX, "current", None) or {}).get("cancel_event")
    if cancel_ev is not None and hasattr(cancel_ev, "is_set"):
        deadline, res = time.monotonic() + max(0.01, timeout_s), {"ok": True, "timed_out": True, "status": "running"}
        while not cancel_ev.is_set() and (rem := deadline - time.monotonic()) > 0:
            res = _wait_job_with_budget(autopilot, job_id, min(0.25, rem), include_full_text=include_full_text)
            if not (isinstance(res, dict) and res.get("timed_out") and res.get("status") in ("queued", "running")):
                break
        if cancel_ev.is_set():
            return _json_resp({"ok": False, "cancelled": True, "job_id": job_id, "error": "Wait cancelled by notifications/cancelled"}, is_error=True)
    elif include_full_text:
        res = _call_with_supported_kwargs(autopilot.wait_job, {"job_id": job_id, "timeout_s": timeout_s}, {"include_full_text": True})
    else:
        res = autopilot.wait_job(job_id, timeout_s=timeout_s)

    if isinstance(res, dict):
        res = _ensure_payload_chat_url(autopilot, job_id, res)
    if isinstance(res, dict) and res.get("timed_out") is True and res.get("status") in ("queued", "running"):
        return _still_running_payload(job_id, res)
    if res.get("ok") and isinstance(res.get("result_text"), str) and res["result_text"].strip():
        body, comp_meta = _compact_reingest_body(autopilot, res["result_text"], str(res.get("result_path")) if res.get("result_path") else None, autopilot.load_autopilot_config(), include_full_text=include_full_text)
        res_hdr = {**res, "reingest_saved_chars": res.get("reingest_saved_chars") or (comp_meta.get("saved_chars") if comp_meta else None)}
        head = " ".join([f"[agy-bridge autopilot job={job_id}] status=done channel={res.get('channel')} model={res.get('model')} thinking={res.get('thinking')} elapsed_ms={res.get('elapsed_ms')}", *_format_header_extras(res_hdr, res.get("result_path"), include_account=False)])
        return f"{head}\n\n{body}", False
    return _json_resp(res, is_error=not bool(res.get("ok")))


def _handle_usage_tool(args: Dict[str, Any]) -> Tuple[str, bool]:
    import usage_report  # noqa: E402

    rep = usage_report.build_usage_report(
        resolve_bridge_root(None), days=int(args["days"]) if args.get("days") is not None else 14, today_only=bool(args.get("today", False)),
        since_iso=args.get("since") or None, until_iso=args.get("until") or None, include_synthetic=bool(args.get("include_synthetic", False)),
        model_filter=args.get("model") or None, channel_filter=args.get("channel") or None, task_type_filter=args.get("task_type") or None,
    )
    return _json_resp(rep) if str(args.get("format") or "summary").strip().lower() == "json" else (usage_report.render_usage_terminal(rep, show_cost=bool(args.get("show_cost", False))), False)


_TOOL_HANDLERS = {"autopilot": _handle_autopilot_tool, "run": _handle_run_tool, "jobs": _handle_jobs_tool, "usage": _handle_usage_tool}
_STATIC_RPC_METHODS: Dict[str, Dict[str, Any]] = {"ping": {}, "tools/list": {"tools": TOOL_DEFINITIONS}, "resources/list": {"resources": []}, "resources/templates/list": {"resourceTemplates": []}, "prompts/list": {"prompts": []}}


def _rpc_err(req_id: Any, code: int, message: str) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def handle_jsonrpc_message(msg: Any) -> Optional[Dict[str, Any]]:
    """Process one parsed JSON-RPC 2.0 message and return response dict (or None for notifications)."""
    if not isinstance(msg, dict):
        return _rpc_err(None, -32600, "Invalid Request: expected JSON object")
    if "id" not in msg:
        return None
    req_id, method = msg.get("id"), msg.get("method")
    if not isinstance(method, str) or not method:
        return _rpc_err(req_id, -32600, "Invalid Request: missing method")
    params = {} if msg.get("params") is None else msg.get("params")
    if not isinstance(params, dict):
        return _rpc_err(req_id, -32602, "Invalid params: expected object")
    if method == "initialize":
        requested = str(params.get("protocolVersion") or "").strip()
        proto = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
        return {"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": proto, "capabilities": {"tools": {}}, "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION}}}
    if method in _STATIC_RPC_METHODS:
        return {"jsonrpc": "2.0", "id": req_id, "result": _STATIC_RPC_METHODS[method]}
    if method != "tools/call":
        return _rpc_err(req_id, -32601, f"Method not found: {method}")

    name = str(params.get("name") or "").strip()
    handler = _TOOL_HANDLERS.get(name)
    if handler is None:
        valid_tools = [str(t.get("name") or "") for t in TOOL_DEFINITIONS if t.get("name")]
        short = next((name[len(p):] for p in ("mcp_agy-gemini-bridge_bridge_", "bridge_") if name.startswith(p)), name)
        close = difflib.get_close_matches(short, valid_tools, n=1, cutoff=0.4) or (difflib.get_close_matches(name, valid_tools, n=1, cutoff=0.4) if short != name else [])
        did_you = f" Did you mean '{close[0]}'?" if close else ""
        return _rpc_err(req_id, -32602, f"Unknown tool: {name}.{did_you} Hint: Available tools: {', '.join(valid_tools)}")

    raw_args = params.get("arguments")
    if raw_args is None:
        tool_args: Dict[str, Any] = {}
    elif isinstance(raw_args, dict):
        tool_args = raw_args
    elif isinstance(raw_args, str) and raw_args.strip().startswith("{"):
        try:
            parsed = json.loads(raw_args)
            if not isinstance(parsed, dict):
                raise ValueError("must be JSON object")
            tool_args = parsed
        except Exception as exc:
            return _rpc_err(req_id, -32602, f"Invalid arguments JSON: {exc}")
    else:
        return _rpc_err(req_id, -32602, f"Invalid params: arguments for '{name}' must be an object")

    try:
        ctx = getattr(_DISPATCH_CTX, "current", None) or {}
        use_ctx = name in ("autopilot", "usage") or (name == "jobs" and str(tool_args.get("action") or "list").strip().lower() != "wait")
        with (_scoped_ctx_env(ctx) if use_ctx else contextlib.nullcontext()), contextlib.redirect_stdout(io.StringIO()):
            text, is_error = handler(tool_args)
        out_text = _format_tool_error(str(text)) if is_error else str(text)
        return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": out_text}], "isError": bool(is_error)}}
    except BaseException as exc:
        return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": _format_tool_error(f"Tool error ({type(exc).__name__}): {exc}")}], "isError": True}}


def dispatch_rpc_request(msg: Any, context: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """Process one JSON-RPC request with thread-local caller context."""
    prev_ctx = getattr(_DISPATCH_CTX, "current", None)
    _DISPATCH_CTX.current = dict(context) if isinstance(context, dict) else {}
    try:
        return handle_jsonrpc_message(msg)
    finally:
        _DISPATCH_CTX.current = prev_ctx

def _read_next_frame(stream: BinaryIO) -> Optional[Tuple[bytes, bool]]:
    """Read one JSON-RPC message supporting both Content-Length and NDJSON framing."""
    while (line := stream.readline()):
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            try:
                content_length = int(stripped.split(b":", 1)[1].strip())
            except ValueError:
                return (b"{}", True)
            if content_length < 0 or content_length > MAX_FRAME_BYTES:
                return None
            while (hdr := stream.readline()) and hdr not in (b"\r\n", b"\n"):
                pass
            body = stream.read(content_length)
            return (body, True) if body else None
        return (stripped, False)
    return None

def _write_frame(stream: BinaryIO, payload: Dict[str, Any], use_content_length: bool) -> None:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    stream.write((f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw) if use_content_length else (raw + b"\n"))
    stream.flush()

def serve_stdio(in_stream: Optional[BinaryIO] = None, out_stream: Optional[BinaryIO] = None) -> int:
    inp, out = in_stream or sys.stdin.buffer, out_stream or sys.stdout.buffer
    while (frame := _read_next_frame(inp)) is not None:
        raw_bytes, use_cl = frame
        try:
            msg = json.loads(raw_bytes.decode("utf-8"))
        except Exception:
            _write_frame(out, _rpc_err(None, -32700, "Parse error"), use_cl)
            continue
        if (reply := handle_jsonrpc_message(msg)) is not None:
            _write_frame(out, reply, use_cl)
    return 0


if __name__ == "__main__":
    raise SystemExit(serve_stdio())
