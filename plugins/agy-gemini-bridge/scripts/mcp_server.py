#!/usr/bin/env python3
"""Zero-dependency Python 3 stdio/UDS MCP server for agy-gemini-bridge (v3.5.0)."""
from __future__ import annotations
import argparse, atexit, contextlib, datetime, difflib, errno, hashlib, inspect, io, json, math, os, re, stat, sys, threading, time
try:
    import fcntl as _fcntl
except ImportError:
    _fcntl = None
from pathlib import Path
from typing import Any, BinaryIO, Dict, Optional, Tuple

SERVER_NAME = "agy-gemini-bridge"
SERVER_VERSION = "3.5.0"
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_PROTOCOL_VERSIONS = frozenset({"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"})
MAX_FRAME_BYTES, _PROC_ROOT, _UNSET = 16 * 1024 * 1024, "/proc", object()
_VALID_PRESETS = ("wish-plan", "wish-audit", "wish-implement", "wish-debug", "wish-compress", "wish-patch")
_SAFE_SOURCE_RE = re.compile(r"^[a-z0-9_.-]{1,40}\Z")
_GEMINI_APP_MODES = frozenset({"readonly", "edit"})
_SAFE_JOB_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,96}\Z")
_GEMINI_APP_TERMINAL_STATES = frozenset({"SUCCEEDED", "FAILED", "CANCELLED", "MAYBE_SENT"})
_GEMINI_APP_TRANSITIONS = {
    "PREPARED": frozenset({"SENT", "FAILED", "CANCELLED"}),
    "SENT": frozenset({"RUNNING", "SUCCEEDED", "FAILED", "CANCELLED", "MAYBE_SENT"}),
    "RUNNING": frozenset({"SUCCEEDED", "FAILED", "CANCELLED", "MAYBE_SENT"}),
    "SUCCEEDED": frozenset(),
    "FAILED": frozenset(),
    "CANCELLED": frozenset(),
    "MAYBE_SENT": frozenset(),
}
_GA_PRE_SUBMIT_MAX_RETRIES = 3
_GA_PRE_SUBMIT_BACKOFF_S = 10.0
_GA_MAX_WAIT_SECONDS = 145.0
_GA_TIMEOUT_MIN_MAX = 120.0
_GA_LOCK = threading.RLock()
_GA_LIVE_JOBS: Dict[str, Dict[str, Any]] = {}
_GA_THREADS: Dict[str, threading.Thread] = {}
_GA_INFLIGHT_CONVS: Dict[str, str] = {}
_GA_LEASE_TTL_S = 30.0
_GA_SUPERVISED_TL = threading.local()
_GA_SUPERVISED_LOCK = threading.Lock()
_GA_SUPERVISED_STATE: Dict[str, Any] = {"active": 0, "orig": None, "prev": None}
_GA_DRAIN_CONTROLLER: Optional[Any] = None
GEMINI_APP_SINGLE_DISPATCH_RUNNER = None
GEMINI_APP_SLEEP_FN = None

def _resolve_run_source(args: Dict[str, Any], default: str) -> str:
    raw = args.get("source")
    if isinstance(raw, str) and _SAFE_SOURCE_RE.fullmatch(cand := raw.strip()):
        return cand
    return default

def _cap_mcp_wait_seconds(raw_timeout: Any) -> float:
    ctx_env = (getattr(_DISPATCH_CTX, "current", None) or {}).get("env")
    raw_cap = os.environ.get("AGY_BRIDGE_MAX_WAIT_S", "").strip() or os.environ.get("AGY_BRIDGE_MCP_WAIT_CAP_S", "").strip()
    if not raw_cap and isinstance(ctx_env, dict):
        raw_cap = (str(ctx_env.get("AGY_BRIDGE_MAX_WAIT_S") or "").strip() or str(ctx_env.get("AGY_BRIDGE_MCP_WAIT_CAP_S") or "").strip())
    cap = 120.0
    if raw_cap:
        with contextlib.suppress(TypeError, ValueError):
            cap = max(0.05, min(120.0, float(raw_cap)))
    elif os.environ.get("AGY_BRIDGE_ALLOW_LONG_SYNC", "") != "1":
        with contextlib.suppress(Exception):
            from _bridge_util import load_guard_config_file as _lgcf
            raw_g = _lgcf()
            if isinstance(raw_g, dict) and raw_g.get("sync_max_wait_s") is not None:
                cap = max(0.05, min(120.0, float(raw_g["sync_max_wait_s"])))
    if raw_timeout is None or (isinstance(raw_timeout, str) and not raw_timeout.strip()):
        return cap
    try:
        req = max(0.0, float(raw_timeout))
    except (TypeError, ValueError):
        req = cap
    return min(req, cap)

_here = Path(__file__).resolve()
_REPO_ROOT = _here.parents[3] if len(_here.parents) >= 4 and (_here.parents[3] / "autopilot.py").is_file() else Path(os.path.expanduser("~/.local/share/agy-gemini-bridge")).resolve()
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from _bridge_util import _is_flock_held, make_ancestor_resolver as _make_ancestor_resolver, parse_antigravity_source_metadata, pid_alive_exact, proc_start_ticks, resolve_bridge_root, uuid4_hex  # noqa: E402

_resolve_agy_ancestor_identity = _make_ancestor_resolver(lambda: _PROC_ROOT)
_DISPATCH_CTX, _ENV_MUTATE_LOCK = threading.local(), threading.RLock()
_INFLIGHT_LOCK, _INFLIGHT = threading.Lock(), {}
_LOCAL_HEALTH_LOCK, _LOCAL_HEALTH_INFLIGHT = threading.Lock(), False
_HEALTH_PROBE_THREADS: set = set()
_KEEPWARM_LOCK = threading.Lock()
_KEEPWARM_STOP: Optional[threading.Event] = None
_KEEPWARM_THREAD: Optional[threading.Thread] = None
_BG_DIGEST_EXEC = None
_STDOUT_STATE = {"lock": threading.Lock(), "count": 0, "orig": None, "tl": threading.local()}
_s = lambda d, k, df="": str(d.get(k) or df).strip()

class _TLStdout:
    def __init__(self, orig, tl):
        self._orig, self._tl = orig, tl
    def write(self, s):
        return (getattr(self._tl, "sink", None) or self._orig).write(s)
    def flush(self):
        (getattr(self._tl, "sink", None) or self._orig).flush()
    def __getattr__(self, n):
        return getattr(getattr(self._tl, "sink", None) or self._orig, n)

@contextlib.contextmanager
def _isolate_stdout():
    st = _STDOUT_STATE
    with st["lock"]:
        if st["count"] == 0:
            st["orig"] = sys.stdout
            sys.stdout = _TLStdout(st["orig"], st["tl"])
        st["count"] += 1
    st["tl"].sink = io.StringIO()
    try:
        yield
    finally:
        st["tl"].sink = None
        with st["lock"]:
            st["count"] -= 1
            if st["count"] == 0:
                sys.stdout, st["orig"] = st["orig"], None

def _guard_cache_root():
    return Path(os.path.expanduser(ov)) if (ov := str(os.environ.get("AGY_GUARD_CACHE_DIR") or "").strip()) else Path(os.path.expanduser("~")) / ".cache" / "agy-guard"

def _apply_smap(pid, st, trig, dec, sh):
    sdir = _guard_cache_root() / "session_map"
    with contextlib.suppress(Exception):
        sst = re.sub(r"[^A-Za-z0-9_.-]+", "_", str((proc_start_ticks(pid) if st is None else st) or "noproc")) or "noproc"
        cand = sdir / f"{int(pid)}_{sst}.json"
        if not cand.is_file() and sst == "noproc" and sdir.is_dir():
            cand = next(iter(sorted(sdir.glob(f"{int(pid)}_*.json"))), cand)
        if cand.is_file() and isinstance(sm := json.loads(cand.read_text(encoding="utf-8")), dict):
            if rsh := _s(sm, "session_hash"):
                sh, trig = sh or rsh, trig or f"agent:{rsh[:12]}"
            if dec is None and float(sm.get("updated_ts") or 0) > 0 and (time.time() - float(sm["updated_ts"])) <= 300.0:
                dec = _s(sm, "latest_decision_id") or None
    return trig, dec, sh

def _resolve_caller_meta(ctx):
    env = ctx.get("env") if (isinstance(ctx, dict) and isinstance(ctx.get("env"), dict)) else {}
    meta = parse_antigravity_source_metadata(env) if env else {"conversation_id": None, "root_conversation_id": None, "caller_kind": "unknown"}
    cid, rcid = meta.get("conversation_id"), meta.get("root_conversation_id")
    return {"conversation_id": cid, "root_conversation_id": rcid, "caller_kind": "swarm_worker" if meta.get("is_child") else ("coordinator" if meta.get("caller_kind") == "root" else meta.get("caller_kind")), "root_session_hash": hashlib.sha256(rcid.encode()).hexdigest()[:16] if rcid else None}

def _resolve_attribution_ids(explicit_trigger_id: Optional[str], explicit_decision_id: Optional[str], ctx: Optional[Dict[str, Any]] = None) -> Tuple[str, str, Optional[str], str]:
    trig, dec, sh, off = str(explicit_trigger_id or "").strip() or None, str(explicit_decision_id or "").strip() or None, None, uuid4_hex()[:16]
    if isinstance(ctx, dict) and ctx:
        cenv = ctx.get("env") if isinstance(ctx.get("env"), dict) else {}
        if cenv.get("ANTIGRAVITY_SOURCE_METADATA") and (cid := parse_antigravity_source_metadata(cenv).get("conversation_id")):
            trig, sh = trig or f"agent:{cid[:8]}", hashlib.sha256(cid.encode()).hexdigest()[:16]
        if not trig and (cid2 := str(cenv.get("ANTIGRAVITY_CONVERSATION_ID") or ctx.get("session_id") or "").strip()):
            trig, sh = f"agent:{cid2[:8]}", sh or hashlib.sha256(cid2.encode()).hexdigest()[:16]
        if cpid := ctx.get("caller_agy_pid"):
            trig, dec, sh = _apply_smap(cpid, None, trig, dec, sh)
        return trig or "agent-unknown", dec or uuid4_hex()[:16], sh, off
    apid, st, pconv = _resolve_agy_ancestor_identity()
    trig, dec, sh = _apply_smap(apid, st, trig, dec, sh)
    if trig is None and (conv := pconv or str(os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or "").strip()):
        trig = f"agent:{conv[:8]}"
    return trig or "agent-unknown", dec or uuid4_hex()[:16], sh, off

@contextlib.contextmanager
def _scoped_env(updates):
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
def _scoped_ctx_env(ctx):
    raw = ctx.get("env") if isinstance(ctx, dict) else None
    diff = {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, str) and v and os.environ.get(k) != v} if isinstance(raw, dict) else {}
    with (_scoped_env(diff) if diff else contextlib.nullcontext()):
        yield


def _resolve_caller_bridge_root(ctx: Optional[Dict[str, Any]] = None) -> Path:
    c = ctx if isinstance(ctx, dict) else {}
    explicit = c.get("bridge_root")
    if isinstance(explicit, str) and explicit.strip():
        return Path(explicit.strip()).expanduser().resolve()
    raw_env = c.get("env") if isinstance(c.get("env"), dict) else {}
    for key in ("AGY_GEMINI_BRIDGE_ROOT", "AGY_BRIDGE_ROOT"):
        val = raw_env.get(key)
        if isinstance(val, str) and val.strip():
            return Path(val.strip()).expanduser().resolve()
    return resolve_bridge_root(None)


def _call_with_ctx_env(ctx: Optional[Dict[str, Any]], fn: Any, *args: Any, **kwargs: Any) -> Any:
    with _scoped_ctx_env(ctx):
        return fn(*args, **kwargs)

def _call_supported(fn, base, extra):
    kw = dict(base)
    with contextlib.suppress(TypeError, ValueError):
        ps = inspect.signature(fn).parameters
        vk = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in ps.values())
        kw.update({k: v for k, v in extra.items() if v is not None and (vk or k in ps)})
    return fn(**kw)

def _run_single_flight(fkey, timeout_s, fn):
    if not fkey:
        return fn(), False
    now = time.monotonic()
    with _INFLIGHT_LOCK:
        for k in [ik for ik, (_, ts, _) in _INFLIGHT.items() if (now - ts) > 300.0]:
            _INFLIGHT.pop(k, None)
        if (hit := _INFLIGHT.get(fkey)) is not None:
            ev, _, box = hit
            leader = False
        else:
            ev, box, leader = threading.Event(), {}, True
            _INFLIGHT[fkey] = (ev, now, box)
    if not leader:
        return (box["val"], True) if (ev.wait(timeout=max(0.05, min(float(timeout_s or 180.0), 180.0))) and box.get("ok")) else (fn(), False)
    try:
        box["val"] = res = fn()
        box["ok"] = True
        return res, False
    finally:
        with _INFLIGHT_LOCK:
            _INFLIGHT.get(fkey, (None,))[0] is ev and _INFLIGHT.pop(fkey, None)
        ev.set()

def _is_heavy_compat(ap, model, thinking):
    if callable(fn := getattr(ap, "is_heavy_request", None)):
        with contextlib.suppress(Exception):
            return bool(fn(model, thinking))
    lm, lt = str(model or "").strip().lower(), str(thinking or "").strip().lower()
    return ("neon" in lm) or (lt == "xhigh") or ("carbon" in lm and lt in ("high", "xhigh"))

def _env_num(ek, df, lo, hi=None):
    with contextlib.suppress(TypeError, ValueError):
        val = float(raw) if (raw := os.environ.get(ek, "").strip()) else df
        return max(lo, min(hi, val) if hi is not None else val)
    return df

def _are_all_browser_slots_busy(ap_mod: Any, b_root: Path, *, is_heavy: bool = False, model: Optional[str] = None, thinking: Optional[str] = None) -> bool:
    eff_h = bool(is_heavy) or (_is_heavy_compat(ap_mod, model, thinking) if (model is not None or thinking is not None) else False)
    for attr in ("are_all_browser_slots_busy", "is_browser_harness_lock_busy"):
        if callable(fn := getattr(ap_mod, attr, None)):
            with contextlib.suppress(Exception):
                if attr == "are_all_browser_slots_busy" and ("is_heavy" in (ps := inspect.signature(fn).parameters) or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in ps.values())):
                    return bool(fn(b_root, is_heavy=eff_h))
                try:
                    return bool(fn(b_root))
                except TypeError:
                    return bool(fn())
    sdir = b_root / "00_STATE"
    if _is_flock_held(sdir / "browser_harness.lock"):
        return True
    if not (slots := sdir / "browser_slots").is_dir():
        return False
    k = int(_env_num("AGY_BRIDGE_MAX_PARALLEL_TABS", 6, 1, 12))
    return all(_is_flock_held(slots / f"slot_{i}.lock") for i in range(k)) or (eff_h and all(_is_flock_held(slots / f"heavy_{i}.lock") for i in range(int(_env_num("AGY_BRIDGE_MAX_HEAVY_TABS", min(k, 4), 1, k)))))

def _ensure_chat_url(ap, jid, pld):
    out = dict(pld)
    if not _s(out, "chat_url") and jid:
        with contextlib.suppress(Exception):
            if callable(sc := getattr(ap, "_read_chat_url_sidecar", None)) and callable(jp := getattr(ap, "_job_file_path", None)) and (u := str(sc(jp(jid)) or "").strip()):
                out["chat_url"] = u
    if (cu := _s(out, "chat_url")) and not bool(out.get("ok")):
        ev = out.get("error")
        out["error"] = (f"{ev} (chat_url={cu})" if cu not in ev else ev) if (isinstance(ev, str) and ev.strip()) else f"Job {jid} failed (chat_url={cu})"
    return out

def _wait_job_budget(ap, jid, budget_s, *, include_full_text=False):
    b = max(0.01, float(budget_s))
    with contextlib.suppress(TypeError, ValueError):
        ps = inspect.signature(ap.wait_job).parameters
        vk = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in ps.values())
        return ap.wait_job(jid, **{"timeout_s" if ("timeout_s" in ps or vk) else "timeout_seconds": b, **({"include_full_text": True} if (include_full_text and ("include_full_text" in ps or vk)) else {})})
    return ap.wait_job(jid, timeout_s=b)

def _compact_reingest_body(ap, body, rp, cfg, *, include_full_text=False):
    if include_full_text or not body:
        return body, None
    rmode, rmax = _s(cfg, "reingest_mode", "structured_digest").lower(), 6000
    with contextlib.suppress(TypeError, ValueError):
        rmax = max(500, int(cfg.get("reingest_max_chars") or 6000))
    if rmode == "full" or len(body) <= rmax:
        return body, None
    if callable(fn := getattr(ap, "compact_result_for_reingest", None)):
        with contextlib.suppress(Exception):
            if isinstance(comp := fn(body, result_path=str(rp) if rp else None, max_chars=rmax, mode=rmode), dict) and isinstance(comp.get("text"), str):
                return comp["text"], comp
    ptr = f"\n\n[Full output archived at {rp}]" if rp else "\n\n[Output truncated]"
    ct = body[:max(200, rmax - len(ptr))].rstrip() + ptr
    return ct, {"compacted": True, "original_chars": len(body), "compacted_chars": len(ct), "saved_chars": max(0, len(body) - len(ct))}

def _fmt_md(head0, rp, body, raw, inc_acct=True):
    extras = [f"{lk}={val}" for rk, lk in (("pool", "pool"), ("account_index", "account"), ("preset", "preset"), ("slot_id", "slot"), ("queue_wait_ms", "queue_wait_ms"), ("reingest_saved_chars", "reingest_saved_chars")) if (inc_acct or rk in ("pool", "reingest_saved_chars")) and (val := raw.get(rk)) is not None and (rk in ("account_index", "slot_id", "queue_wait_ms") or val)]
    extras += [f"{fl}=true" for fl in ("response_cache_hit", "coalesced_waiter") if raw.get(fl)] + ([f"chat_url={raw['chat_url']}"] if raw.get("chat_url") else []) + ([f"archive={rp}"] if rp else [])
    head = " ".join([head0, *extras])
    return f"{head}\n\n{body}" if body else f"{head}\n\n{json.dumps(raw, indent=2, ensure_ascii=False)}"

_prop = lambda t, d, *, enum=None, default=_UNSET, items=None: {"type": t, "description": d, **({"enum": list(enum)} if enum is not None else {}), **({"items": items} if items is not None else {}), **({"default": default} if default is not _UNSET else {})}
_tool = lambda name, desc, ro, idem, ow, props, req=None: {"name": name, "description": desc, "annotations": {"readOnlyHint": ro, "destructiveHint": False, "idempotentHint": idem, "openWorldHint": ow}, "inputSchema": {"type": "object", "properties": props, **({"required": req} if req is not None else {})}}
_fmt_err = lambda msg, hint="Verify arguments via tools/list or check jobs(action='list').": t if (not (t := str(msg or "").strip()) or t.startswith("{") or "Hint:" in t) else f"{' '.join(t.splitlines()).strip()}\nHint: {' '.join(hint.splitlines()).strip()}"
_json_resp = lambda data, is_error=False: (json.dumps(data, indent=2, ensure_ascii=False), is_error)
_opt_int = lambda v, rf=False: (int(round(float(v)) if rf else int(v)) if v is not None else None)
def _read_quiet(path):
    if isinstance(path, str) and os.path.isfile(path):
        with contextlib.suppress(OSError):
            return Path(path).read_text(encoding="utf-8", errors="replace")
    return ""

TOOL_DEFINITIONS = [
    _tool("autopilot", "Control persistent AGY-Gemini Bridge Autopilot ('on'|'hybrid'|'enforce'|'off'|'status'|'pools'|'advisory'|'sensitivity'|'daemon_start'|'daemon_stop'|'daemon_reset').", False, True, False, {
        "action": _prop("string", "Autopilot or multi-pool control action.", enum=("on", "off", "status", "pools", "hybrid", "enforce", "advisory", "sensitivity", "daemon_start", "daemon_stop", "daemon_reset")),
        "everyday": _prop("boolean", "Enable everyday auto-triggering."), "background_dispatch": _prop("boolean", "Enable speculative background pre-dispatch."),
        "warm_daemon": _prop("boolean", "Pre-warm Warm Ego Lite Tab Pool daemon."), "existing_attached_bg_dispatch": _prop("boolean", "Opt-in background pre-dispatch on existing Chrome."),
        "browser_policy": _prop("string", "Browser reuse/launch policy.", enum=("existing-only", "existing-first", "warm-pool")),
        "trigger_sensitivity": _prop("string", "Trigger classifier sensitivity.", enum=("conservative", "balanced", "proactive")),
        "stop_daemon": _prop("boolean", "When action='off', also stop WarmPoolDaemon."), "toolSummary": _prop("string", "Optional brief 2-5 word summary."),
    }, ["action"]),
    _tool("run", "Offload everyday Q&A or heavy repo/file analysis to Web Gemini (4 Neon XHigh default) or local :11435 to save AGY tokens. Set background=true for async job_id. If heavy_free_slots == 0 while standard slots are free, optionally fall back to 4 Hydrogen (High) for non-critical prompts or pass background=true.", True, False, True, {
        "prompt": _prop("string", "Task instructions or question to offload."), "title": _prop("string", "Short descriptive title."),
        "task_type": _prop("string", "Offload task category.", enum=("research", "architecture", "blind-audit", "data-analysis", "design-canvas", "content-draft")),
        "project": _prop("string", "Local git repo/project directory."), "files": _prop("string", "Comma-separated relative file paths."), "diff": _prop("boolean", "Include sanitized git diff."),
        "from_brain": _prop("string", "Antigravity brain session ID or 'latest'."), "model": _prop("string", "Target model ('4 Neon' default, '4 Hydrogen' optional fallback/override)."),
        "thinking": _prop("string", "Thinking level ('Low', 'Medium', 'High', 'XHigh')."), "mode": _prop("string", "Execution channel.", enum=("auto", "ego-browser", "browser-harness", "cdp", "local-llm", "http-api", "bundle")),
        "transport": _prop("string", "Data-plane transport.", enum=("auto", "inline", "bundle", "github-mcp")), "preset": _prop("string", "Poteto-Mode preset.", enum=_VALID_PRESETS),
        "compact": _prop("boolean", "Apply compact output contract.", default=True), "include_full_text": _prop("boolean", "Return full verbatim output.", default=False),
        "no_cache": _prop("boolean", "Bypass TTL response cache.", default=False), "background": _prop("boolean", "Dispatch detached background job."),
        "reuse_existing": _prop("boolean", "Reuse existing Chrome/Web Gemini tab."), "no_launch": _prop("boolean", "Never launch new browser."),
        "timeout_seconds": _prop("integer", "Timeout in seconds (default 360 for 4 Neon/XHigh/files up to 900s, 240 for 4 Hydrogen High, 180 for Low override)."),
        "timeout_min": _prop("number", "Timeout in minutes alias (finite positive, mutually exclusive with timeout_seconds)."),
        "wait_seconds": _prop("number", "Max seconds to wait for isolated task sync result before returning running (ceiling 145)."),
        "gemini_app_mode": _prop("string", "Sandbox task mode for explicit isolated task execution (requires config opt-in).", enum=("readonly", "edit"), default="readonly"),
        "job_id": _prop("string", "Prior isolated task job ID to continue via followup."),
        "snapshot": _prop("string", "Optional snapshot binding for isolated followup (defaults to the authorized prior job snapshot; disagreement is rejected)."),
        "conv_id": _prop("string", "Existing conversation ID for followup."),
        "task_id": _prop("string", "Task/snapshot ID."),
        "allow_upstream_autocontinue": _prop("boolean", "Explicitly allow upstream auto-continue retry policy when no single-dispatch runner is available."),
        "trigger_id": _prop("string", "Optional trigger correlation ID."), "decision_id": _prop("string", "Optional decision correlation ID."),
        "role": _prop("string", "Optional target role label."), "toolSummary": _prop("string", "Optional brief 2-5 word summary."),
    }, ["prompt"]),
    _tool("jobs", "Manage background autopilot & async bridge jobs ('list'|'status'|'wait'|'cancel'|'handoff').", False, True, False, {
        "action": _prop("string", "Job or handoff action.", enum=("list", "status", "wait", "cancel", "handoff")),
        "job_id": _prop("string", "Target job ID."), "job_ids": _prop("array", "List of job IDs for multi-job wait.", items={"type": "string"}),
        "wait_mode": _prop("string", "Return on 'any' or 'all'.", enum=("any", "all"), default="all"), "prefix": _prop("string", "Job ID prefix filter."),
        "status_filter": _prop("string", "Status filter (supports queued, running, done, error, cancelled, maybe_sent, prepared, sent, succeeded, failed).", enum=("queued", "running", "done", "error", "cancelled", "maybe_sent", "prepared", "sent", "succeeded", "failed")), "limit": _prop("integer", "Max jobs for list (default 20)."),
        "timeout_seconds": _prop("number", "Max seconds to wait for action='wait' (default: 120, ceiling: 120 for bridge jobs, <=145 for isolated tasks)."),
        "wait_seconds": _prop("number", "Max seconds to wait for isolated task job (ceiling 145, mutually exclusive with timeout_seconds)."),
        "include_full_text": _prop("boolean", "Return full verbatim result_text.", default=False), "from_brain": _prop("string", "Conversation ID or 'latest'."),
        "project": _prop("string", "Repo path for handoff."), "out_path": _prop("string", "Output file path for HANDOFF.md."), "toolSummary": _prop("string", "Optional brief 2-5 word summary."),
    }, ["action"]),
    _tool("usage", "Query agy-gemini-bridge invocation counts, token savings, compression ratio, latency, and auto-trigger funnel.", True, True, False, {
        "days": _prop("integer", "Lookback window in days (default: 14)."), "today": _prop("boolean", "Show only today."),
        "since": _prop("string", "ISO-8601 start timestamp."), "until": _prop("string", "ISO-8601 end timestamp."),
        "show_cost": _prop("boolean", "Include 1x API-equiv USD column."), "model": _prop("string", "Model filter."), "channel": _prop("string", "Channel filter."),
        "task_type": _prop("string", "Task type filter."), "include_synthetic": _prop("boolean", "Include synthetic events."),
        "source": _prop("string", "Antigravity transcript source ('all', 'app', or 'cli'; default 'all').", enum=("all", "app", "cli")),
        "format": _prop("string", "Output format ('summary' or 'json').", enum=("summary", "json")), "toolSummary": _prop("string", "Optional brief 2-5 word summary."),
    }),
]

def _handle_autopilot_tool(args: Dict[str, Any]) -> Tuple[str, bool]:
    import autopilot
    act = _s(args, "action", "status").lower()
    if act in ("on", "hybrid", "enforce", "advisory"):
        rw, ra = args.get("warm_daemon"), args.get("existing_attached_bg_dispatch")
        return _json_resp(_call_supported(autopilot.autopilot_enable, {"mode": act if act in ("enforce", "hybrid") else "advisory", "everyday": bool(args.get("everyday", True)), "background_dispatch": bool(args.get("background_dispatch", True)), "warm_daemon": (bool(rw) if rw is not None else None), "browser_policy": args.get("browser_policy"), "trigger_sensitivity": args.get("trigger_sensitivity")}, {"existing_attached_bg_dispatch": (bool(ra) if ra is not None else None)}))
    if act == "sensitivity":
        if not (rs := args.get("trigger_sensitivity")):
            return _fmt_err("Missing required parameter: 'trigger_sensitivity'", "Pass trigger_sensitivity='conservative'|'balanced'|'proactive'."), True
        try:
            ns = autopilot.normalize_trigger_sensitivity(rs, strict=True)
        except ValueError as exc:
            return _fmt_err(str(exc), "Use trigger_sensitivity='conservative'|'balanced'|'proactive'."), True
        return _json_resp({"ok": True, "trigger_sensitivity": autopilot.resolve_trigger_sensitivity(cfg=autopilot.save_guard_config_patch({"trigger_sensitivity": ns})), "guard_config_path": str(autopilot.guard_config_path())})
    if act in ("daemon_stop", "daemon_reset"):
        import relay_daemon
        return _json_resp(getattr(relay_daemon, act)())
    handlers = {"off": lambda: autopilot.autopilot_disable(stop_daemon=bool(args.get("stop_daemon", False))), "status": autopilot.autopilot_status, "pools": lambda: fn() if callable(fn := getattr(autopilot, "autopilot_pools", None)) else {"ok": True, "status": autopilot.autopilot_status()}, "daemon_start": lambda: autopilot.trigger_background_warm_daemon(force=True)}
    return _json_resp(handlers[act]()) if act in handlers else (_fmt_err(f"Unknown autopilot action: {act!r}", "Valid actions: on, off, status, pools, hybrid, enforce, advisory, sensitivity, daemon_start, daemon_stop, daemon_reset."), True)

def _merge_gemini_app_guard_cfg(cfg: Dict[str, Any], ap_mod: Any) -> Dict[str, Any]:
    out = dict(cfg) if isinstance(cfg, dict) else {}
    raw: Dict[str, Any] = {}
    unreadable = not isinstance(cfg, dict)
    try:
        gp = ap_mod.guard_config_path()
        gpath = Path(str(gp)).expanduser() if gp else None
        if gpath is not None and gpath.exists():
            loaded = json.loads(gpath.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                unreadable = True
            else:
                raw = loaded
        else:
            from _bridge_util import load_guard_config_file as _lgcf
            loaded = _lgcf(gp) if gp else {}
            if isinstance(loaded, dict):
                raw = loaded
            else:
                unreadable = True
    except Exception:
        unreadable = True
    if unreadable:
        out["airgap"] = True
        out["policy_unreadable"] = True
        out["gemini_app"] = {"enabled": False}
        return out
    if "gemini_app" in raw:
        if isinstance(raw["gemini_app"], dict):
            prev_ga = out.get("gemini_app") if isinstance(out.get("gemini_app"), dict) else {}
            raw_ga = raw["gemini_app"]
            merged_ga = {**prev_ga, **raw_ga}
            if prev_ga.get("enabled") is False or raw_ga.get("enabled") is False:
                merged_ga["enabled"] = False
            if prev_ga.get("airgap") is True or raw_ga.get("airgap") is True:
                merged_ga["airgap"] = True
            out["gemini_app"] = merged_ga
        else:
            out["gemini_app"] = raw["gemini_app"]
    if raw.get("airgap") is True:
        out["airgap"] = True
    elif "airgap" not in out and "airgap" in raw:
        out["airgap"] = raw["airgap"]
    return out


def _gemini_app_jobs_dir(bridge_root: Path) -> Path:
    return Path(bridge_root) / "00_STATE" / "gemini_app_jobs"


def _gemini_app_job_path(bridge_root: Path, job_id: str) -> Path:
    jid = str(job_id or "").strip()
    fname = f"{jid}.json" if _SAFE_JOB_ID_RE.fullmatch(jid) else f"h-{hashlib.sha256(jid.encode('utf-8')).hexdigest()[:32]}.json"
    return _gemini_app_jobs_dir(bridge_root) / fname


def _dir_open_flags() -> int:
    return os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)


def _verify_dir_fd(dfd: int, *, enforce_private: bool = True) -> None:
    st = os.fstat(dfd)
    if not stat.S_ISDIR(st.st_mode):
        raise OSError("job path component is not a directory")
    if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
        raise OSError("job directory owner mismatch")
    if enforce_private and (stat.S_IMODE(st.st_mode) & 0o077):
        os.fchmod(dfd, 0o700)
        st2 = os.fstat(dfd)
        if (stat.S_IMODE(st2.st_mode) & 0o077) or st2.st_uid != os.geteuid():
            raise OSError("job directory permissions could not be restricted")


def _open_jobs_dir_fd(jdir: Path, *, create: bool = True) -> int:
    jdir = Path(jdir)
    state_dir = jdir.parent
    base = state_dir.parent
    if create:
        base.mkdir(parents=True, exist_ok=True)
    dfd_base = os.open(str(base), _dir_open_flags())
    dfd_state = -1
    dfd_jobs = -1
    try:
        _verify_dir_fd(dfd_base, enforce_private=False)
        if create:
            try:
                os.mkdir("00_STATE", 0o700, dir_fd=dfd_base)
            except FileExistsError:
                pass
        dfd_state = os.open("00_STATE", _dir_open_flags(), dir_fd=dfd_base)
        _verify_dir_fd(dfd_state, enforce_private=True)
        if create:
            try:
                os.mkdir(jdir.name, 0o700, dir_fd=dfd_state)
            except FileExistsError:
                pass
        dfd_jobs = os.open(jdir.name, _dir_open_flags(), dir_fd=dfd_state)
        _verify_dir_fd(dfd_jobs, enforce_private=True)
        keep = dfd_jobs
        dfd_jobs = -1
        return keep
    finally:
        for fd in (dfd_jobs, dfd_state, dfd_base):
            if fd >= 0:
                with contextlib.suppress(OSError):
                    os.close(fd)


@contextlib.contextmanager
def _ga_jobs_flock(jdir: Path):
    jdir = Path(jdir)
    dfd = _open_jobs_dir_fd(jdir, create=True)
    lfd = -1
    try:
        lfd = os.open(".gemini_app_jobs.lock", os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=dfd)
        if _fcntl is not None:
            _fcntl.flock(lfd, _fcntl.LOCK_EX)
        yield
    finally:
        if lfd >= 0:
            if _fcntl is not None:
                with contextlib.suppress(OSError):
                    _fcntl.flock(lfd, _fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(lfd)
        with contextlib.suppress(OSError):
            os.close(dfd)


@contextlib.contextmanager
def _ga_worker_file_lock(jpath: Path):
    jdir = Path(jpath).parent
    dfd = _open_jobs_dir_fd(jdir, create=True)
    lfd = -1
    acquired = False
    try:
        lfd = os.open(f".{Path(jpath).stem}.worker.lock", os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=dfd)
        if _fcntl is not None:
            try:
                _fcntl.flock(lfd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
                acquired = True
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                    raise
        else:
            acquired = True
        yield acquired
    finally:
        if lfd >= 0:
            if acquired and _fcntl is not None:
                with contextlib.suppress(OSError):
                    _fcntl.flock(lfd, _fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(lfd)
        with contextlib.suppress(OSError):
            os.close(dfd)


def _ga_worker_lock_held(jpath: Path) -> bool:
    if _fcntl is None:
        return False
    lname = f".{Path(jpath).stem}.worker.lock"
    dfd = -1
    lfd = -1
    try:
        try:
            dfd = _open_jobs_dir_fd(Path(jpath).parent, create=False)
            lfd = os.open(lname, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), dir_fd=dfd)
        except FileNotFoundError:
            return False
        except OSError:
            return True
        try:
            _fcntl.flock(lfd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                return True
            raise
        _fcntl.flock(lfd, _fcntl.LOCK_UN)
        return False
    finally:
        if lfd >= 0:
            with contextlib.suppress(OSError):
                os.close(lfd)
        if dfd >= 0:
            with contextlib.suppress(OSError):
                os.close(dfd)


def _write_json_0600(path: Path, data: Dict[str, Any]) -> None:
    path = Path(path)
    cap = 256 * 1024
    raw = json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    if len(raw) > cap and isinstance(data, dict):
        data = dict(data)
        for key in ("error", "message"):
            if isinstance(data.get(key), str) and len(data[key]) > 4096:
                data[key] = data[key][:4096]
                data[f"{key}_truncated"] = True
        if "result" in data:
            res = data.get("result")
            orig_str = res if isinstance(res, str) else json.dumps(res, ensure_ascii=False, default=str)
            data["result_orig_bytes"] = len(orig_str.encode("utf-8"))
            data["result_truncated"] = True
            lo, hi = 0, len(orig_str)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                data["result"] = orig_str[:mid]
                if len(json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")) <= cap:
                    lo = mid
                else:
                    hi = mid - 1
            data["result"] = orig_str[:lo]
        raw = json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    if len(raw) > cap:
        raise ValueError("job record exceeds 256 KiB write cap")
    dfd = _open_jobs_dir_fd(path.parent, create=True)
    tmp_name = f".{path.name}.{os.getpid()}.{os.urandom(6).hex()}.tmp"
    fd = -1
    replaced = False
    try:
        fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=dfd)
        os.fchmod(fd, 0o600)
        mv, pos = memoryview(raw), 0
        while pos < len(mv):
            n = os.write(fd, mv[pos:])
            if n <= 0:
                raise OSError("short write on job record")
            pos += n
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(tmp_name, path.name, src_dir_fd=dfd, dst_dir_fd=dfd)
        replaced = True
        os.fsync(dfd)
    finally:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
        if not replaced:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name, dir_fd=dfd)
        with contextlib.suppress(OSError):
            os.close(dfd)


def _read_json_file(path: Path) -> Optional[Dict[str, Any]]:
    path = Path(path)
    cap = 256 * 1024
    dfd, fd = -1, -1
    try:
        dfd = _open_jobs_dir_fd(path.parent, create=False)
        fd = os.open(path.name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), dir_fd=dfd)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > cap:
            return None
        if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
            return None
        chunks = []
        left = cap + 1
        while left > 0:
            chunk = os.read(fd, min(65536, left))
            if not chunk:
                break
            chunks.append(chunk)
            left -= len(chunk)
        raw = b"".join(chunks)
        if len(raw) > cap:
            return None
        d = json.loads(raw.decode("utf-8"))
        return d if isinstance(d, dict) else None
    except (OSError, ValueError, TypeError):
        return None
    finally:
        for fd_item in (fd, dfd):
            if fd_item >= 0:
                with contextlib.suppress(OSError):
                    os.close(fd_item)


def _ga_num(val: Any) -> float:
    try:
        v = float(val)
        return v if math.isfinite(v) else 0.0
    except (TypeError, ValueError):
        return 0.0


def _list_gemini_app_job_records(bridge_root: Path) -> list:
    jdir = _gemini_app_jobs_dir(bridge_root)
    out = []
    if jdir.is_dir():
        for p in jdir.glob("*.json"):
            if p.name.startswith(".") or not p.name.endswith(".json"):
                continue
            if isinstance(rec := _read_json_file(p), dict):
                out.append(rec)
    out.sort(key=lambda r: (-_ga_num(r.get("updated_ts") or r.get("created_ts")), str(r.get("job_id") or "")))
    return out


def _find_gemini_app_followup_record(bridge_root: Path, conv_id: Optional[str] = None, task_id: Optional[str] = None, job_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    if job_id:
        rec = _read_json_file(_gemini_app_job_path(bridge_root, job_id))
        if isinstance(rec, dict) and rec.get("channel") == "gemini-app" and str(rec.get("job_id") or "") == str(job_id):
            return rec
        return None
    recs = [r for r in _list_gemini_app_job_records(bridge_root) if r.get("channel") == "gemini-app"]
    for field, key in (("conv_id", conv_id), ("task_id", task_id)):
        if not key:
            continue
        candidates = [r for r in recs if r.get(field) and r.get(field) == key]
        succ = next((r for r in candidates if str(r.get("state") or "").upper() == "SUCCEEDED"), None)
        if succ is not None or candidates:
            return succ or candidates[0]
    return None


def _validate_gemini_app_followup(bridge_root: Path, *, conv_id: Optional[str], session_hash: str, owner: str, ga_mode: str, task_id: Optional[str] = None, job_id: Optional[str] = None, project: Optional[str] = None, snapshot: Optional[str] = None) -> Optional[str]:
    if not conv_id and not task_id and not job_id:
        return None
    with _GA_LOCK:
        candidates = [r for r in _list_gemini_app_job_records(bridge_root) if r.get("channel") == "gemini-app"]
        for r in candidates:
            if (job_id and str(r.get("job_id") or "") == str(job_id)) or (conv_id and r.get("conv_id") == conv_id) or (task_id and r.get("task_id") == task_id):
                _reconcile_gemini_app_job_locked(_gemini_app_job_path(bridge_root, str(r.get("job_id") or "")), r)
    rec = _find_gemini_app_followup_record(bridge_root, conv_id, task_id, job_id=job_id)
    if rec is None:
        return "followup_missing_prior_record: no prior gemini-app record found for conv_id/task_id/job_id followup binding"
    all_recs = [r for r in _list_gemini_app_job_records(bridge_root) if r.get("channel") == "gemini-app"]
    conv_keys = {str(x) for x in (conv_id, rec.get("conv_id")) if x}
    task_keys = {str(x) for x in (task_id, rec.get("task_id")) if x}
    for field, keys in (("conv_id", conv_keys), ("task_id", task_keys)):
        for key in keys:
            sharing = [r for r in all_recs if str(r.get(field) or "") == key]
            active_states = {str(r.get("state") or "").upper() for r in sharing} & {"MAYBE_SENT", "RUNNING", "SENT", "PREPARED"}
            if active_states:
                if active_states & {"RUNNING", "SENT", "PREPARED"}:
                    return f"followup_in_flight: active job sharing {field} is in {sorted(active_states & {'RUNNING', 'SENT', 'PREPARED'})[0]}"
                return "followup_binding_mismatch:state:latest_not_succeeded"
    if str(rec.get("state") or "").upper() != "SUCCEEDED":
        return "followup_binding_mismatch:state"
    if not str(rec.get("conv_id") or "").strip():
        return "followup_binding_mismatch:conv_id"
    if not session_hash:
        return "followup_missing_binding:session_hash"
    if not owner:
        return "followup_missing_binding:owner"
    if rec.get("channel") != "gemini-app":
        return "followup_binding_mismatch:channel"
    if job_id and str(rec.get("job_id") or "") != str(job_id):
        return "followup_binding_mismatch:job_id"
    if conv_id and str(rec.get("conv_id") or "") != str(conv_id):
        return "followup_binding_mismatch:conv_id"
    if rec.get("session_hash") != session_hash:
        return "followup_binding_mismatch:session_hash"
    if rec.get("owner") != owner:
        return "followup_binding_mismatch:owner"
    if task_id and str(rec.get("task_id") or "") != str(task_id):
        return "followup_binding_mismatch:task_id"
    rec_proj = rec.get("project") or rec.get("project_dir")
    rec_snap = rec.get("snapshot") or rec.get("snapshot_id")
    if rec_proj and str(project or "") != str(rec_proj):
        return "followup_binding_mismatch:project"
    if rec_snap and snapshot is not None and str(snapshot or "") != str(rec_snap):
        return "followup_binding_mismatch:snapshot"
    prior_mode = str(rec.get("mode") or "readonly").strip().lower()
    if prior_mode == "readonly" and ga_mode == "edit":
        return "followup_mode_escalation_denied:readonly->edit"
    if prior_mode != ga_mode:
        return "followup_binding_mismatch:mode"
    return None


def _ga_caller_identity(ctx: Optional[Dict[str, Any]]) -> Tuple[str, str]:
    c = ctx if isinstance(ctx, dict) else {}
    cm = _resolve_caller_meta(c)
    uid = os.getuid() if hasattr(os, "getuid") else 0
    owner = str(c.get("owner") or c.get("caller_owner") or "").strip() or f"uid:{uid}"
    basis = (
        str(c.get("session_id") or c.get("session_hash") or c.get("agy_session_id") or c.get("root_session_hash") or "").strip()
        or str(cm.get("conversation_id") or cm.get("root_session_hash") or cm.get("root_conversation_id") or "").strip()
        or f"uid:{uid}:process:{os.getpid()}"
    )
    return owner, hashlib.sha256(f"{uid}|{basis}".encode("utf-8")).hexdigest()[:32]


def _validate_ga_model_name(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    val = str(raw).strip()
    if not val or len(val) > 128 or val.startswith("-") or any(ord(ch) < 32 or ord(ch) == 127 for ch in val):
        raise ValueError("model must be a non-empty Gemini.app model name without control characters or leading '-'")
    return val


def _supervised_with_deadline(cmd: Any, *, env: Any, timeout_sec: float, is_running_fn: Any, poll_sec: float = 1.0) -> Any:
    with _GA_SUPERVISED_LOCK:
        orig = _GA_SUPERVISED_STATE.get("orig")
    if orig is None:
        raise RuntimeError("supervised upstream runner unavailable")
    dl_mono = getattr(_GA_SUPERVISED_TL, "deadline_monotonic", None)
    if dl_mono is not None:
        remaining = float(dl_mono) - time.monotonic()
        if remaining <= 0.0:
            return 124, "", "pre_submit_deadline_exceeded: supervised deadline already expired", False
        timeout_sec = min(float(timeout_sec), remaining)
        poll_sec = min(float(poll_sec or 1.0), float(timeout_sec))
    return orig(cmd, env=env, timeout_sec=timeout_sec, is_running_fn=is_running_fn, poll_sec=poll_sec)


@contextlib.contextmanager
def _scoped_supervised_deadline(gab: Any, deadline_mono: float):
    st = _GA_SUPERVISED_STATE
    entered = False
    with _GA_SUPERVISED_LOCK:
        cur = getattr(gab, "_run_supervised_upstream", None)
        if st["active"] == 0:
            st["orig"] = cur if callable(cur) and getattr(cur, "__name__", "") != "_supervised_with_deadline" else None
            st["prev"] = cur
        if st["orig"] is not None:
            if cur is not _supervised_with_deadline:
                gab._run_supervised_upstream = _supervised_with_deadline
            st["active"] += 1
            entered = True
    prev_dl = getattr(_GA_SUPERVISED_TL, "deadline_monotonic", None)
    _GA_SUPERVISED_TL.deadline_monotonic = deadline_mono
    try:
        yield entered
    finally:
        if prev_dl is None:
            _GA_SUPERVISED_TL.__dict__.pop("deadline_monotonic", None)
        else:
            _GA_SUPERVISED_TL.deadline_monotonic = prev_dl
        if entered:
            with _GA_SUPERVISED_LOCK:
                st["active"] = max(0, st["active"] - 1)
                if st["active"] == 0:
                    if getattr(gab, "_run_supervised_upstream", None) is _supervised_with_deadline:
                        gab._run_supervised_upstream = st["prev"]
                    st["orig"] = None
                    st["prev"] = None


def _gemini_app_single_dispatch_runner(ctx: Optional[Dict[str, Any]], cfg: Dict[str, Any]) -> Tuple[Any, bool]:
    ctx_env = {k: v for k, v in ((ctx.get("env") if isinstance(ctx, dict) else None) or {}).items() if isinstance(k, str) and isinstance(v, str)} if isinstance(ctx, dict) and isinstance(ctx.get("env"), dict) else {}
    if isinstance(ctx, dict):
        for k in ("gemini_app_dispatcher", "single_dispatch_runner"):
            cand = ctx.get(k)
            if callable(cand):
                return cand, True
        trusted_ctx = ctx.get("_trusted_single_dispatch") is True
        for k in ("gemini_app_runner", "runner"):
            cand = ctx.get(k)
            if callable(cand):
                return cand, bool(trusted_ctx or getattr(cand, "is_single_dispatch", None) is True)
    if callable(GEMINI_APP_SINGLE_DISPATCH_RUNNER):
        return GEMINI_APP_SINGLE_DISPATCH_RUNNER, True
    def _upstream_runner(req: Dict[str, Any]) -> Dict[str, Any]:
        import gemini_app_backend as gab
        raw_rem = req.get("remaining_timeout_s") if req.get("remaining_timeout_s") is not None else req.get("timeout_seconds")
        try:
            rem_s = float(raw_rem) if raw_rem is not None else float(req.get("timeout_min") or 10.0) * 60.0
        except (TypeError, ValueError):
            rem_s = float(req.get("timeout_min") or 10.0) * 60.0
        if req.get("deadline_monotonic") is not None:
            with contextlib.suppress(TypeError, ValueError):
                rem_s = min(rem_s, float(req["deadline_monotonic"]) - time.monotonic())
        if not math.isfinite(rem_s) or rem_s <= 0.0:
            return {"ok": False, "status": "BLOCKED", "code": "pre_submit_deadline_exceeded", "error": "pre_submit_deadline_exceeded", "auto_retried": False, "upstream_retry_policy": "not_dispatched"}
        tmo_min_val = max(0.0001, rem_s / 60.0)
        model_name = _validate_ga_model_name(req.get("model")) if req.get("model") is not None else None
        run_env = {**os.environ, **ctx_env, "GEMINI_APP_RUN_DISPATCH_TIMEOUT_SEC": f"{max(0.2, rem_s):.3f}"}
        with _scoped_supervised_deadline(gab, time.monotonic() + rem_s):
            proj = Path(str(req["project_dir"])) if req.get("project_dir") else None
            return gab.run_gemini_app_task(
                proj,
                str(req.get("prompt") or ""),
                task_id=req.get("task_id"),
                conv_id=req.get("conv_id"),
                model=model_name,
                allow_edit=req.get("mode") == "edit",
                require_single_dispatch=False,
                timeout_min=tmo_min_val,
                env=run_env,
            )
    return _upstream_runner, False


_TOML_BARE_KEY_RE = re.compile(r"[A-Za-z0-9_-]+")
_TOML_INT_RE = re.compile(r"^(?:[+-]?(?:0|[1-9](?:_?[0-9])*)|0x[0-9A-Fa-f](?:_?[0-9A-Fa-f])*|0o[0-7](?:_?[0-7])*|0b[01](?:_?[01])*)$")
_TOML_FLOAT_RE = re.compile(r"^[+-]?(?:(?:0|[1-9](?:_?[0-9])*)(?:\.[0-9](?:_?[0-9])*)(?:[eE][+-]?[0-9](?:_?[0-9])*)?|(?:0|[1-9](?:_?[0-9])*)[eE][+-]?[0-9](?:_?[0-9])*|inf|nan)$")
_TOML_DT_RE = re.compile(r"^(?:\d{4}-\d{2}-\d{2}(?:[Tt ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})?)?|\d{2}:\d{2}:\d{2}(?:\.\d+)?)$")


class _PolicyTomlParser:
    """Strict dependency-free TOML syntax parser used when neither tomllib nor tomli exists."""

    def __init__(self, text: str) -> None:
        self.s, self.n, self.i = text, len(text), 0
        self.data: Dict[str, Any] = {}
        self.cur: Dict[str, Any] = self.data
        self.explicit_tables: set = set()
        self.aot_lists: set = set()

    def _bad(self) -> None:
        raise ValueError("malformed TOML policy")

    def _at_newline(self) -> bool:
        return self.i < self.n and (self.s[self.i] == "\n" or (self.s[self.i] == "\r" and self.i + 1 < self.n and self.s[self.i + 1] == "\n"))

    def _eat_newline(self) -> None:
        self.i += 2 if self.s[self.i] == "\r" else 1

    def _skip_hws(self) -> None:
        while self.i < self.n and self.s[self.i] in " \t":
            self.i += 1

    def _skip_comment(self) -> None:
        if self.i < self.n and self.s[self.i] == "#":
            self.i += 1
            while self.i < self.n and not self._at_newline():
                ch = self.s[self.i]
                if (ord(ch) < 32 and ch != "\t") or ord(ch) == 127:
                    self._bad()
                self.i += 1

    def _skip_ws(self, multiline: bool) -> None:
        while True:
            self._skip_hws()
            if self.i < self.n and self.s[self.i] == "#":
                self._skip_comment()
            if multiline and self._at_newline():
                self._eat_newline()
                continue
            break

    def _end_stmt(self) -> None:
        self._skip_ws(False)
        if self.i >= self.n:
            return
        if not self._at_newline():
            self._bad()
        self._eat_newline()

    def _basic_str(self, multiline: bool) -> str:
        delim = '"""' if multiline else '"'
        self.i += len(delim)
        if multiline and self._at_newline():
            self._eat_newline()
        out = []
        escapes = {'"': '"', "\\": "\\", "b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r"}
        while True:
            if self.s.startswith(delim, self.i):
                if not multiline:
                    self.i += 1
                    return "".join(out)
                run = 0
                while self.i + run < self.n and self.s[self.i + run] == '"':
                    run += 1
                if run > 5:
                    self._bad()
                self.i += run
                out.extend('"' for _ in range(max(0, run - 3)))
                return "".join(out)
            if self.i >= self.n:
                self._bad()
            ch = self.s[self.i]
            if ch in ("\n", "\r"):
                if not multiline or not self._at_newline():
                    self._bad()
                self._eat_newline()
                out.append("\n")
                continue
            if (ord(ch) < 32 and ch != "\t") or ord(ch) == 127:
                self._bad()
            if ch != "\\":
                out.append(ch)
                self.i += 1
                continue
            self.i += 1
            if multiline:
                saved = self.i
                self._skip_hws()
                if self._at_newline():
                    self._eat_newline()
                    self._skip_ws(True)
                    continue
                self.i = saved
            if self.i >= self.n:
                self._bad()
            esc = self.s[self.i]
            self.i += 1
            if esc in escapes:
                out.append(escapes[esc])
            elif esc in ("u", "U"):
                width = 4 if esc == "u" else 8
                hexs = self.s[self.i:self.i + width]
                if len(hexs) != width or any(c not in "0123456789abcdefABCDEF" for c in hexs):
                    self._bad()
                code = int(hexs, 16)
                if code > 0x10FFFF or 0xD800 <= code <= 0xDFFF:
                    self._bad()
                out.append(chr(code))
                self.i += width
            else:
                self._bad()

    def _literal_str(self, multiline: bool) -> str:
        delim = "'''" if multiline else "'"
        self.i += len(delim)
        if multiline and self._at_newline():
            self._eat_newline()
        out = []
        while True:
            if self.s.startswith(delim, self.i):
                if not multiline:
                    self.i += 1
                    return "".join(out)
                run = 0
                while self.i + run < self.n and self.s[self.i + run] == "'":
                    run += 1
                if run > 5:
                    self._bad()
                self.i += run
                out.extend("'" for _ in range(max(0, run - 3)))
                return "".join(out)
            if self.i >= self.n:
                self._bad()
            ch = self.s[self.i]
            if ch in ("\n", "\r"):
                if not multiline or not self._at_newline():
                    self._bad()
                self._eat_newline()
                out.append("\n")
                continue
            if (ord(ch) < 32 and ch != "\t") or ord(ch) == 127:
                self._bad()
            out.append(ch)
            self.i += 1

    def _key_part(self) -> str:
        self._skip_hws()
        if self.i >= self.n:
            self._bad()
        ch = self.s[self.i]
        if ch == '"':
            return self._basic_str(False)
        if ch == "'":
            return self._literal_str(False)
        m = _TOML_BARE_KEY_RE.match(self.s, self.i)
        if not m:
            self._bad()
        self.i = m.end()
        return m.group(0)

    def _key_path(self) -> list:
        parts = [self._key_part()]
        while True:
            self._skip_hws()
            if self.i < self.n and self.s[self.i] == ".":
                self.i += 1
                parts.append(self._key_part())
            else:
                return parts

    def _dt_value(self, token: str) -> Any:
        try:
            token = re.sub(r"\.([0-9]+)(?=[Zz+-]|$)", lambda m: "." + m.group(1)[:6].ljust(6, "0"), token)
            if len(token) == 10 and token[4] == "-":
                return datetime.date.fromisoformat(token)
            if "-" not in token:
                return datetime.time.fromisoformat(token)
            m_off = re.search(r"([+-])(\d{2}):(\d{2})$", token)
            if m_off and (int(m_off.group(2)) > 23 or int(m_off.group(3)) > 59):
                self._bad()
            iso = token[:10] + "T" + token[11:] if token[10] == " " else token.replace("t", "T", 1)
            if iso.endswith(("Z", "z")):
                iso = iso[:-1] + "+00:00"
            return datetime.datetime.fromisoformat(iso)
        except ValueError:
            self._bad()

    def _bare_token(self) -> Any:
        start = self.i
        while self.i < self.n and self.s[self.i] not in " \t\r\n,]}#":
            self.i += 1
        tok = self.s[start:self.i]
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", tok) and self.i + 1 < self.n and self.s[self.i] == " " and self.s[self.i + 1].isdigit():
            saved_i = self.i
            self.i += 1
            tstart = self.i
            while self.i < self.n and self.s[self.i] not in " \t\r\n,]}#":
                self.i += 1
            combined = f"{tok} {self.s[tstart:self.i]}"
            if _TOML_DT_RE.match(combined) and ":" in combined[11:]:
                return self._dt_value(combined)
            self.i = saved_i
        if tok == "true":
            return True
        if tok == "false":
            return False
        if _TOML_INT_RE.match(tok):
            return tok.replace("_", "")
        if _TOML_FLOAT_RE.match(tok):
            return float(tok.replace("_", ""))
        if _TOML_DT_RE.match(tok):
            return self._dt_value(tok)
        self._bad()

    def _store(self, tbl: Dict[str, Any], path: list, val: Any) -> None:
        cur = tbl
        for part in path[:-1]:
            nxt = cur.get(part)
            if nxt is None:
                nxt = {}
                cur[part] = nxt
            if not isinstance(nxt, dict):
                self._bad()
            cur = nxt
        if path[-1] in cur:
            self._bad()
        cur[path[-1]] = val

    def _value(self) -> Any:
        self._skip_hws()
        if self.i >= self.n:
            self._bad()
        ch = self.s[self.i]
        if ch == '"':
            return self._basic_str(self.s.startswith('"""', self.i))
        if ch == "'":
            return self._literal_str(self.s.startswith("'''", self.i))
        if ch == "[":
            self.i += 1
            arr = []
            while True:
                self._skip_ws(True)
                if self.i < self.n and self.s[self.i] == "]":
                    self.i += 1
                    return arr
                arr.append(self._value())
                self._skip_ws(True)
                if self.i < self.n and self.s[self.i] == ",":
                    self.i += 1
                    continue
                if self.i < self.n and self.s[self.i] == "]":
                    self.i += 1
                    return arr
                self._bad()
        if ch == "{":
            self.i += 1
            tbl: Dict[str, Any] = {}
            self._skip_hws()
            if self.i < self.n and self.s[self.i] == "}":
                self.i += 1
                return tbl
            while True:
                path = self._key_path()
                self._skip_hws()
                if self.i >= self.n or self.s[self.i] != "=":
                    self._bad()
                self.i += 1
                self._store(tbl, path, self._value())
                self._skip_hws()
                if self.i < self.n and self.s[self.i] == ",":
                    self.i += 1
                    continue
                if self.i < self.n and self.s[self.i] == "}":
                    self.i += 1
                    return tbl
                self._bad()
        return self._bare_token()

    def _header(self) -> None:
        is_arr = self.s.startswith("[[", self.i)
        self.i += 2 if is_arr else 1
        path = self._key_path()
        self._skip_hws()
        closing = "]]" if is_arr else "]"
        if not self.s.startswith(closing, self.i):
            self._bad()
        self.i += len(closing)
        self._end_stmt()
        cur = self.data
        resolved: list = []
        for part in path[:-1]:
            nxt = cur.get(part)
            if nxt is None:
                nxt = {}
                cur[part] = nxt
            if isinstance(nxt, list):
                if id(nxt) not in self.aot_lists or not nxt or not isinstance(nxt[-1], dict):
                    self._bad()
                resolved.append((part, len(nxt) - 1))
                cur = nxt[-1]
                continue
            if not isinstance(nxt, dict):
                self._bad()
            resolved.append(part)
            cur = nxt
        last = path[-1]
        if is_arr:
            lst = cur.get(last)
            if lst is None:
                lst = []
                cur[last] = lst
                self.aot_lists.add(id(lst))
            if not isinstance(lst, list) or id(lst) not in self.aot_lists:
                self._bad()
            ntbl: Dict[str, Any] = {}
            lst.append(ntbl)
            self.cur = ntbl
            return
        tkey = tuple([*resolved, last])
        if tkey in self.explicit_tables:
            self._bad()
        self.explicit_tables.add(tkey)
        nxt = cur.get(last)
        if nxt is None:
            nxt = {}
            cur[last] = nxt
        if not isinstance(nxt, dict):
            self._bad()
        self.cur = nxt

    def parse(self) -> Dict[str, Any]:
        while True:
            self._skip_ws(True)
            if self.i >= self.n:
                return self.data
            if self.s[self.i] == "[":
                self._header()
                continue
            path = self._key_path()
            self._skip_hws()
            if self.i >= self.n or self.s[self.i] != "=":
                self._bad()
            self.i += 1
            self._store(self.cur, path, self._value())
            self._end_stmt()


def _ga_policy_from_toml_data(data: Any) -> Dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError("policy TOML root must be a table")
    if "airgap" in data and not isinstance(data["airgap"], bool):
        raise ValueError("airgap must be a boolean")
    tier_raw = data.get("tier")
    if tier_raw is not None and not isinstance(tier_raw, str):
        raise ValueError("tier must be a string")
    tier = str(tier_raw or "").strip().lower()
    ga_sec = data.get("gemini_app")
    if isinstance(ga_sec, dict) and "enabled" in ga_sec and not isinstance(ga_sec["enabled"], bool):
        raise ValueError("gemini_app.enabled must be a boolean")
    return {"airgap": data.get("airgap") is True or tier == "airgap", "policy_unreadable": False, "present": True}


def _read_ga_project_policy(project_dir: Any) -> Dict[str, Any]:
    try:
        pdir = Path(str(project_dir)).expanduser()
        pol_path = pdir / ".agy-bridge-policy.toml"
        if not pol_path.exists() and not pol_path.is_symlink():
            return {"airgap": False, "policy_unreadable": False, "present": False}
        if pol_path.is_symlink() or not pol_path.is_file():
            return {"airgap": True, "policy_unreadable": True, "code": "policy_unreadable"}
        try:
            text = pol_path.read_text(encoding="utf-8")
        except Exception:
            return {"airgap": True, "policy_unreadable": True, "code": "policy_unreadable"}
        try:
            _toml = None
            try:
                import tomllib as _toml
            except ImportError:
                try:
                    import tomli as _toml  # type: ignore
                except ImportError:
                    _toml = None
            if _toml is not None:
                return _ga_policy_from_toml_data(_toml.loads(text))
            return _ga_policy_from_toml_data(_PolicyTomlParser(text).parse())
        except Exception:
            return {"airgap": True, "policy_unreadable": True, "code": "policy_unreadable"}
    except Exception:
        return {"airgap": True, "policy_unreadable": True, "code": "policy_unreadable"}


def _gemini_app_policy_gate(cfg: Dict[str, Any], policy_dir: Optional[str], plat_override: Optional[str] = None) -> Optional[Dict[str, Any]]:
    plat = str(plat_override or sys.platform).strip().lower()
    if cfg.get("policy_unreadable"):
        return {"ok": False, "error": "policy_unreadable: guard policy could not be read safely", "code": "policy_unreadable", "airgap": True}
    if policy_dir:
        pol = _read_ga_project_policy(policy_dir)
        if pol.get("policy_unreadable"):
            return {"ok": False, "error": "policy_unreadable: project .agy-bridge-policy.toml invalid or unreadable", "code": "policy_unreadable", "airgap": True}
        if pol.get("airgap"):
            return {"ok": False, "error": "gemini_app_airgap_blocked: project policy enforces airgap", "code": "gemini_app_airgap_blocked", "airgap": True}
    ga_cfg = cfg.get("gemini_app") if isinstance(cfg, dict) else None
    if cfg.get("airgap") or (isinstance(ga_cfg, dict) and ga_cfg.get("airgap")):
        return {"ok": False, "error": "gemini_app_airgap_blocked", "code": "gemini_app_airgap_blocked", "airgap": True}
    if plat != "darwin":
        return {"ok": False, "error": "gemini_app_unsupported_platform", "code": "gemini_app_unsupported_platform"}
    import pool_router
    if not pool_router.is_gemini_app_enabled(cfg):
        return {"ok": False, "error": "gemini_app_disabled", "code": "gemini_app_disabled"}
    return None


def _parse_positive_timeout_min(raw: Any, max_min: float = _GA_TIMEOUT_MIN_MAX) -> Tuple[bool, float]:
    if raw is None or isinstance(raw, bool):
        return False, 0.0
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return False, 0.0
    if not math.isfinite(v) or v <= 0.0 or v > float(max_min):
        return False, 0.0
    return True, v


def _parse_ga_timeout_seconds(raw: Any, max_s: float = 86400.0) -> Tuple[bool, float]:
    if raw is None or isinstance(raw, bool):
        return False, 0.0
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return False, 0.0
    if not math.isfinite(v) or v <= 0.0 or v > float(max_s):
        return False, 0.0
    return True, v


def _clamp_gemini_app_wait_seconds(raw: Any, default: float = _GA_MAX_WAIT_SECONDS) -> float:
    try:
        dv = float(default)
    except (TypeError, ValueError):
        dv = _GA_MAX_WAIT_SECONDS
    if math.isnan(dv):
        dv = _GA_MAX_WAIT_SECONDS
    eff_def = max(0.0, min(_GA_MAX_WAIT_SECONDS, dv))
    if raw is None or isinstance(raw, bool) or (isinstance(raw, str) and not raw.strip()):
        return eff_def
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return eff_def
    if math.isnan(v):
        return eff_def
    return max(0.0, min(_GA_MAX_WAIT_SECONDS, v))


def _gemini_app_public_status(state: str) -> str:
    return {
        "PREPARED": "running",
        "SENT": "running",
        "RUNNING": "running",
        "SUCCEEDED": "done",
        "FAILED": "error",
        "CANCELLED": "cancelled",
        "MAYBE_SENT": "maybe_sent",
    }.get(str(state or "").upper(), "unknown")


def _set_ga_state_unlocked(jpath: Path, target: str, **fields: Any) -> Dict[str, Any]:
    tgt = str(target or "").upper()
    rec = _read_json_file(jpath)
    if not isinstance(rec, dict):
        raise OSError(f"missing_job_record:{Path(jpath).name}")
    cur = str(rec.get("state") or "PREPARED").upper()
    if tgt != cur and tgt not in _GEMINI_APP_TRANSITIONS.get(cur, frozenset()):
        raise ValueError(f"invalid_job_transition:{cur}->{tgt}")
    now = time.time()
    rec.update(fields)
    rec["state"] = tgt
    rec["status"] = _gemini_app_public_status(tgt)
    rec["updated_ts"] = now
    hist = list(rec.get("state_history") or [])
    if not hist:
        hist = [cur]
    if hist[-1] != tgt:
        hist.append(tgt)
    rec["state_history"] = hist
    _write_json_0600(jpath, rec)
    return rec


def _set_ga_state(jpath: Path, target: str, **fields: Any) -> Dict[str, Any]:
    with _GA_LOCK, _ga_jobs_flock(Path(jpath).parent):
        return _set_ga_state_unlocked(jpath, target, **fields)


def _update_ga_fields(jpath: Path, updates: Dict[str, Any], only_states: Optional[Tuple[str, ...]] = None) -> Optional[Dict[str, Any]]:
    with _GA_LOCK, _ga_jobs_flock(Path(jpath).parent):
        rec = _read_json_file(jpath)
        if not isinstance(rec, dict):
            return None
        if only_states is not None and str(rec.get("state") or "").upper() not in only_states:
            return rec
        rec.update(updates)
        rec["updated_ts"] = time.time()
        _write_json_0600(jpath, rec)
        return rec


def _is_ga_job_live_locked(jid: str) -> bool:
    entry = _GA_LIVE_JOBS.get(jid)
    if isinstance(entry, dict) and not entry.get("done", True):
        return True
    t = _GA_THREADS.get(jid)
    return bool(t is not None and t.is_alive())


def _ga_worker_alive(jpath: Path, rec: Dict[str, Any]) -> bool:
    jid = str(rec.get("job_id") or jpath.stem)
    if _is_ga_job_live_locked(jid):
        return True
    if _ga_worker_lock_held(jpath):
        return True
    wpid = rec.get("worker_pid")
    if isinstance(wpid, int) and not isinstance(wpid, bool) and wpid > 0:
        if wpid == os.getpid():
            return False
        if not pid_alive_exact(wpid, rec.get("worker_start_ticks")):
            return False
        hb = _ga_num(rec.get("heartbeat_ts") or rec.get("updated_ts"))
        ttl = _ga_num(rec.get("lease_ttl_s") or _GA_LEASE_TTL_S)
        return (time.time() - hb) <= max(1.0, ttl)
    return False


def _reconcile_gemini_app_job(jpath: Path, rec: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    with _GA_LOCK, _ga_jobs_flock(Path(jpath).parent):
        return _reconcile_gemini_app_job_locked(jpath, rec)


def _reconcile_gemini_app_job_locked(jpath: Path, rec: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    cur = _read_json_file(jpath) or (dict(rec) if isinstance(rec, dict) else None)
    if not isinstance(cur, dict):
        return {}
    st = str(cur.get("state") or "").upper()
    now = time.time()
    if st in ("SENT", "RUNNING"):
        alive = _ga_worker_alive(jpath, cur)
        if st == "RUNNING" and cur.get("upstream_running") is True:
            ttl = _ga_num(cur.get("lease_ttl_s") or _GA_LEASE_TTL_S)
            hb = _ga_num(cur.get("heartbeat_ts") or cur.get("updated_ts"))
            lease_expired = (now - hb) > max(1.0, ttl)
            if not lease_expired or alive:
                return cur
            return _set_ga_state_unlocked(jpath, "MAYBE_SENT", code="orphan_running_worker_dead", error=cur.get("error") or "orphan_running_worker_dead", recovered=True, auto_retried=None, retry_status="UNKNOWN", retry_count=0, completed_ts=now)
        if not alive:
            fields: Dict[str, Any] = {"error": cur.get("error") or "recovered_post_send_interrupted", "recovered": True, "auto_retried": None, "retry_status": "UNKNOWN", "retry_count": 0, "completed_ts": now}
            if st == "RUNNING":
                fields["code"] = "orphan_running_worker_dead"
            return _set_ga_state_unlocked(jpath, "MAYBE_SENT", **fields)
    elif st == "PREPARED":
        if not _ga_worker_alive(jpath, cur):
            wpid = cur.get("worker_pid")
            has_pid = isinstance(wpid, int) and not isinstance(wpid, bool) and wpid > 0
            ttl = _ga_num(cur.get("lease_ttl_s") or _GA_LEASE_TTL_S)
            age = now - _ga_num(cur.get("updated_ts") or cur.get("created_ts"))
            if has_pid or age > max(1.0, ttl):
                return _set_ga_state_unlocked(jpath, "FAILED", code="pre_submit_aborted", error="pre_submit_aborted", auto_retried=False, retry_count=0, completed_ts=now, upstream_retry_policy=cur.get("upstream_retry_policy") or "not_dispatched")
    return cur


def _recover_gemini_app_jobs(b_root: Path) -> list:
    out = []
    for rec in _list_gemini_app_job_records(b_root):
        jid = str(rec.get("job_id") or "")
        if jid:
            out.append(_reconcile_gemini_app_job(_gemini_app_job_path(b_root, jid), rec))
    return out


def _coerce_pool_busy(val: Any) -> bool:
    if isinstance(val, dict):
        if "pool_all_busy" in val:
            return bool(val.get("pool_all_busy"))
        if "busy" in val:
            return bool(val.get("busy"))
        if "free_slots" in val:
            with contextlib.suppress(TypeError, ValueError):
                return int(val.get("free_slots") or 0) <= 0
        return True
    return bool(val)


def _resolve_ga_pool_busy_fn(ctx: Optional[Dict[str, Any]], cfg: Dict[str, Any]):
    if isinstance(ctx, dict):
        for k in ("gemini_app_pool_busy_fn", "pool_busy_fn"):
            fn = ctx.get(k)
            if callable(fn):
                return lambda fn=fn: _coerce_pool_busy(fn())
        for k in ("gemini_app_pool_free_slots_fn", "pool_free_slots_fn"):
            fn = ctx.get(k)
            if callable(fn):
                return lambda fn=fn: _coerce_pool_busy({"free_slots": fn()})
        probe = ctx.get("gemini_app_pool_probe")
        if callable(probe):
            return lambda probe=probe: _coerce_pool_busy(probe())
    ga_cfg = cfg.get("gemini_app") if isinstance(cfg, dict) else None
    sd_dir = (ctx.get("gemini_app_state_dir") if isinstance(ctx, dict) else None) or (ga_cfg.get("state_dir") if isinstance(ga_cfg, dict) else None)
    if sd_dir:
        def _upstream_pool_busy(sd_dir=sd_dir) -> bool:
            try:
                import gemini_app_backend as gab
                sdir = Path(str(sd_dir)).expanduser()
                if not (sdir / "conv_pool.json").is_file():
                    return True
                return gab._count_free_pool_slots(sdir) <= 0
            except Exception:
                return True
        return _upstream_pool_busy
    return None


def _resolve_ga_sleep_fn(ctx: Optional[Dict[str, Any]]):
    if isinstance(ctx, dict):
        for k in ("gemini_app_sleep_fn", "sleep_fn"):
            if callable(ctx.get(k)):
                return ctx[k]
    return GEMINI_APP_SLEEP_FN or time.sleep


def _ga_auto_retry_fields(out: Dict[str, Any]) -> Dict[str, Any]:
    keys = ("continue_count", "redispatch_count", "quality_followups")
    vals = [out.get(k) for k in keys]
    valid_ints = [v for v in vals if type(v) is int and v >= 0]
    if len(valid_ints) == 3:
        return {"auto_retried": any(v > 0 for v in valid_ints), "retry_status": "observed", "retry_count": sum(valid_ints)}
    if out.get("retry_status") == "observed" and type(out.get("auto_retried")) is bool:
        return {"auto_retried": out["auto_retried"], "retry_status": "observed", "retry_count": int(_ga_num(out.get("retry_count")))}
    if out.get("upstream_retry_policy") == "not_dispatched" and type(out.get("auto_retried")) is bool:
        return {"auto_retried": out["auto_retried"], "retry_status": "observed", "retry_count": 0}
    return {"auto_retried": None, "retry_status": "UNKNOWN", "retry_count": sum(valid_ints) if valid_ints else 0}


def _classify_gemini_app_outcome(out: Any) -> Tuple[str, Dict[str, Any]]:
    if not isinstance(out, dict):
        return "MAYBE_SENT", {"error": "unknown_runner_outcome", "auto_retried": None, "retry_status": "UNKNOWN", "retry_count": 0, "completed_ts": time.time()}
    st = str(out.get("status") or out.get("state") or "").strip().lower()
    code = str(out.get("code") or "").strip().lower()
    fields: Dict[str, Any] = {**_ga_auto_retry_fields(out), "completed_ts": time.time()}
    if code:
        fields["code"] = code
    if out.get("upstream_retry_policy") is not None:
        fields["upstream_retry_policy"] = str(out["upstream_retry_policy"])
    if out.get("conv_id"):
        fields["conv_id"] = str(out["conv_id"])
    if out.get("task_id"):
        fields["task_id"] = str(out["task_id"])
    for rk in ("result", "result_text", "text"):
        if out.get(rk) is not None:
            val = out.get(rk)
            fields["result"] = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False, default=str)
            break
    if out.get("error"):
        fields["error"] = str(out["error"])
    if st == "cancelled" or out.get("cancelled") is True:
        fields.setdefault("error", out.get("error") or "cancelled")
        return "CANCELLED", fields
    if st in ("running", "queued", "in_progress"):
        fields.pop("completed_ts", None)
        fields["upstream_running"] = True
        return "RUNNING", fields
    if st == "maybe_sent" or st in ("timeout", "timed_out", "unknown") or code in ("timeout_expired", "maybe_sent") or out.get("returncode") == 124:
        fields.setdefault("error", out.get("error") or "maybe_sent")
        return "MAYBE_SENT", fields
    if out.get("ok") is True and st in ("ok", "succeeded", "complete", "done"):
        return "SUCCEEDED", fields
    if out.get("ok") is False:
        fields["code"] = code or str(fields.get("code") or "runner_failed")
        fields.setdefault("error", str(out.get("error") or code or "runner_failed"))
        return "FAILED", fields
    fields.setdefault("error", "unknown_runner_outcome")
    return "MAYBE_SENT", fields


def _ga_heartbeat_loop(jpath: Path, stop_ev: threading.Event, interval_s: float) -> None:
    while not stop_ev.wait(interval_s):
        with contextlib.suppress(Exception):
            _update_ga_fields(jpath, {"heartbeat_ts": time.time(), "worker_pid": os.getpid()}, only_states=("PREPARED", "SENT", "RUNNING"))


def _execute_gemini_app_job(
    b_root: Path,
    job_id: str,
    req: Dict[str, Any],
    *,
    runner: Any,
    pool_busy_fn: Any = None,
    sleep_fn: Any = None,
    deadline: Optional[float] = None,
    total_timeout_s: Optional[float] = None,
    cancel_event: Any = None,
    pre_dispatch_fn: Any = None,
    upstream_retry_policy: Optional[str] = None,
) -> Dict[str, Any]:
    """Execute one persisted gemini-app job with durable PREPARED/SENT/MAYBE_SENT semantics and zero auto-retry."""
    jpath = _gemini_app_job_path(b_root, job_id)
    eff_sleep = sleep_fn or time.sleep
    with _ga_worker_file_lock(jpath) as lock_acquired:
        if not lock_acquired:
            return _reconcile_gemini_app_job(jpath)
        with _GA_LOCK:
            cur = _read_json_file(jpath) or {}
            if str(cur.get("state") or "PREPARED").upper() != "PREPARED":
                return _reconcile_gemini_app_job(jpath, cur)
            if not callable(runner):
                return _set_ga_state(jpath, "FAILED", code="single_dispatch_unavailable", error="single_dispatch_unavailable", auto_retried=False, retry_count=0, completed_ts=time.time(), upstream_retry_policy="not_dispatched")
        base_budget = float(total_timeout_s) if total_timeout_s is not None else float(req.get("timeout_seconds") or 600.0)
        dl = float(deadline) if deadline is not None else (time.monotonic() + max(0.01, base_budget))
        u_policy = upstream_retry_policy or str(req.get("upstream_retry_policy") or "single_dispatch")
        retries = 0
        stop_reason = "not_busy"
        while True:
            with _GA_LOCK:
                cur_state = str((_read_json_file(jpath) or {}).get("state") or "PREPARED").upper()
            if cur_state != "PREPARED":
                return _reconcile_gemini_app_job(jpath)
            if cancel_event is not None and cancel_event.is_set():
                stop_reason = "cancelled"
                break
            if not (time.monotonic() < dl):
                stop_reason = "deadline"
                break
            try:
                busy = _coerce_pool_busy(pool_busy_fn()) if pool_busy_fn is not None else False
            except Exception:
                busy = True
            if not busy:
                stop_reason = "not_busy"
                break
            rem = dl - time.monotonic()
            if retries >= _GA_PRE_SUBMIT_MAX_RETRIES:
                stop_reason = "pool_all_busy"
                break
            if rem <= 0.0:
                stop_reason = "deadline"
                break
            s_for = min(_GA_PRE_SUBMIT_BACKOFF_S, rem)
            with contextlib.suppress(OSError):
                _update_ga_fields(jpath, {"pool_busy_retries": retries + 1, "pre_submit_backoff_s": _GA_PRE_SUBMIT_BACKOFF_S, "heartbeat_ts": time.time()}, only_states=("PREPARED",))
            eff_sleep(s_for)
            retries += 1
        if stop_reason == "cancelled":
            return _set_ga_state(jpath, "CANCELLED", error="cancelled_pre_submit", code="cancelled_pre_submit", pool_busy_retries=retries, auto_retried=False, retry_count=0, upstream_retry_policy="not_dispatched")
        if stop_reason in ("pool_all_busy", "deadline"):
            code = "pool_all_busy" if stop_reason == "pool_all_busy" else "pre_submit_deadline_exceeded"
            return _set_ga_state(jpath, "FAILED", code=code, error=code, pool_busy_retries=retries, auto_retried=False, retry_count=0, completed_ts=time.time(), upstream_retry_policy="not_dispatched")

        with _GA_LOCK:
            cur = _read_json_file(jpath) or {}
            if str(cur.get("state") or "").upper() != "PREPARED":
                return _reconcile_gemini_app_job(jpath, cur)
            if cancel_event is not None and cancel_event.is_set():
                return _set_ga_state(jpath, "CANCELLED", error="cancelled_pre_submit", code="cancelled_pre_submit", pool_busy_retries=retries, auto_retried=False, retry_count=0, upstream_retry_policy="not_dispatched")
        gate_err = pre_dispatch_fn() if callable(pre_dispatch_fn) else None
        if isinstance(gate_err, dict) and gate_err:
            ecode = str(gate_err.get("code") or "policy_blocked")
            emsg = str(gate_err.get("error") or ecode)
            return _set_ga_state(jpath, "FAILED", code=ecode, error=emsg, pool_busy_retries=retries, auto_retried=False, retry_count=0, completed_ts=time.time(), upstream_retry_policy="not_dispatched")
        with _GA_LOCK:
            cur = _read_json_file(jpath) or {}
            if str(cur.get("state") or "").upper() != "PREPARED":
                return _reconcile_gemini_app_job(jpath, cur)
            if cancel_event is not None and cancel_event.is_set():
                return _set_ga_state(jpath, "CANCELLED", error="cancelled_pre_submit", code="cancelled_pre_submit", pool_busy_retries=retries, auto_retried=False, retry_count=0, upstream_retry_policy="not_dispatched")
            rem_budget = dl - time.monotonic()
            if rem_budget <= 0.0:
                return _set_ga_state(jpath, "FAILED", code="pre_submit_deadline_exceeded", error="pre_submit_deadline_exceeded", pool_busy_retries=retries, auto_retried=False, retry_count=0, completed_ts=time.time(), upstream_retry_policy="not_dispatched")
            now_w = time.time()
            _update_ga_fields(jpath, {"worker_pid": os.getpid(), "worker_start_ticks": proc_start_ticks(os.getpid()), "heartbeat_ts": now_w, "lease_ttl_s": _GA_LEASE_TTL_S})
            _set_ga_state(jpath, "SENT", sent_ts=time.time(), pool_busy_retries=retries, retry_count=0, upstream_retry_policy=u_policy)
            _set_ga_state(jpath, "RUNNING", running_ts=time.time(), retry_count=0)

        hb_stop = threading.Event()
        ttl_s = _GA_LEASE_TTL_S
        hb_t = threading.Thread(target=_ga_heartbeat_loop, args=(jpath, hb_stop, min(5.0, max(0.5, ttl_s / 4.0))), daemon=True, name=f"hb-{job_id[-6:]}")
        hb_t.start()
        rem_budget = dl - time.monotonic()
        if rem_budget <= 0.0:
            hb_stop.set()
            hb_t.join(timeout=2.0)
            return _set_ga_state(jpath, "FAILED", code="pre_submit_deadline_exceeded", error="pre_submit_deadline_exceeded", pool_busy_retries=retries, auto_retried=False, retry_count=0, completed_ts=time.time(), upstream_retry_policy="not_dispatched")
        req_run = dict(req)
        req_run["timeout_seconds"] = rem_budget
        req_run["remaining_timeout_s"] = rem_budget
        req_run["timeout_min"] = rem_budget / 60.0
        req_run["deadline_monotonic"] = dl
        req_run["deadline_epoch"] = time.time() + rem_budget
        req_run["upstream_retry_policy"] = u_policy
        try:
            out = runner(req_run)
        except Exception as exc:
            return _set_ga_state(jpath, "MAYBE_SENT", error=f"{type(exc).__name__}: {exc}", exception_type=type(exc).__name__, auto_retried=None, retry_status="UNKNOWN", retry_count=0, completed_ts=time.time(), upstream_retry_policy=u_policy)
        except BaseException as exc:
            with contextlib.suppress(Exception):
                _set_ga_state(jpath, "MAYBE_SENT", error=f"{type(exc).__name__}: {exc}", exception_type=type(exc).__name__, auto_retried=None, retry_status="UNKNOWN", retry_count=0, completed_ts=time.time(), upstream_retry_policy=u_policy)
            raise
        finally:
            hb_stop.set()
            hb_t.join(timeout=2.0)
        target, fields = _classify_gemini_app_outcome(out)
        fields.setdefault("upstream_retry_policy", u_policy)
        raw_ret_snap = (out.get("snapshot") or out.get("snapshot_id") or out.get("snapshot_dir")) if isinstance(out, dict) else None
        ret_snap = raw_ret_snap if isinstance(raw_ret_snap, str) and raw_ret_snap else ""
        bound_snapshot = req.get("snapshot") or req.get("snapshot_dir")
        is_followup = bool(req.get("conv_id") or req.get("task_id") or req.get("followup_job_id"))
        confirmed_not_dispatched = bool(
            isinstance(out, dict)
            and out.get("upstream_retry_policy") == "not_dispatched"
            and out.get("ok") is not True
            and target in ("FAILED", "CANCELLED")
        )
        if is_followup and bound_snapshot and not confirmed_not_dispatched:
            if not ret_snap or ret_snap != str(bound_snapshot):
                fields.pop("snapshot", None)
                fields.pop("result", None)
                target = "MAYBE_SENT"
                if ret_snap:
                    fields["code"] = "snapshot_binding_mismatch"
                    fields["error"] = "snapshot_binding_mismatch: runner returned snapshot different from bound snapshot"
                else:
                    fields["code"] = "missing_bound_snapshot_in_reply"
                    fields["error"] = "missing_bound_snapshot_in_reply: runner omitted bound snapshot"
                fields["auto_retried"] = None
                fields["retry_status"] = "UNKNOWN"
                fields["completed_ts"] = time.time()
            else:
                fields["snapshot"] = ret_snap
        elif ret_snap:
            fields["snapshot"] = ret_snap
        bound_conv = req.get("conv_id")
        ret_conv = out.get("conv_id") if isinstance(out, dict) else None
        if bound_conv and ret_conv and str(bound_conv) != str(ret_conv) and not confirmed_not_dispatched:
            fields.pop("conv_id", None)
            fields.pop("result", None)
            target = "FAILED"
            fields["code"] = "conv_id_mismatch"
            fields["error"] = "followup_conv_id_mismatch: runner returned conv_id different from bound conversation"
            fields["completed_ts"] = time.time()
        bound_task = req.get("task_id")
        ret_task = out.get("task_id") if isinstance(out, dict) else None
        if bound_task and ret_task and str(bound_task) != str(ret_task) and not confirmed_not_dispatched:
            fields.pop("task_id", None)
            fields.pop("result", None)
            target = "FAILED"
            fields["code"] = "task_id_mismatch"
            fields["error"] = "followup_task_id_mismatch: runner returned task_id different from bound task"
            fields["completed_ts"] = time.time()
        if target == "SUCCEEDED" and not confirmed_not_dispatched and ((bound_conv and not ret_conv) or (bound_task and not ret_task)):
            fields.pop("result", None)
            target = "MAYBE_SENT"
            fields["code"] = "missing_bound_id_in_reply"
            fields["error"] = "missing_bound_id_in_reply: runner omitted bound conv_id or task_id"
            fields["auto_retried"] = None
            fields["retry_status"] = "UNKNOWN"
            fields["completed_ts"] = time.time()
        return _set_ga_state(jpath, target, **fields)


def _parse_run_args(args, b_mod, ap_mod, ctx=None, _platform_name=None):
    if not (prompt := _s(args, "prompt")):
        return None, _fmt_err("Missing required parameter: 'prompt'", "Pass prompt='...' to run.")
    for forged_k in ("owner", "session_id", "platform_name", "bridge_root"):
        if forged_k in args and args[forged_k] is not None:
            code = f"{forged_k}_argument_forbidden"
            msg = f"{code}: {forged_k} cannot be supplied by tool caller; identity/platform/state root come from trusted context"
            return None, _json_resp({"ok": False, "error": msg, "code": code}, is_error=True)[0]
    if (preset := _s(args, "preset") or None) and preset not in _VALID_PRESETS:
        return None, _fmt_err(f"Invalid preset {preset!r}; expected one of {', '.join(_VALID_PRESETS)}", "Pick a valid preset or omit preset.")
    tt, rf = (t if (t := _s(args, "task_type", "research")) in b_mod.TASK_TYPES else "research"), args.get("files")
    fl = [x.strip() for x in rf.split(",") if x.strip()] if (isinstance(rf, str) and rf.strip()) else ([str(x).strip() for x in rf if str(x).strip()] if isinstance(rf, list) else None)
    ctx = ctx if ctx is not None else (getattr(_DISPATCH_CTX, "current", None) or {})
    mode, tr = _s(args, "mode", "auto"), _s(args, "transport", "auto")
    mode_norm = mode.strip().lower()
    cfg_load_failed = False
    try:
        with _scoped_ctx_env(ctx):
            cfg = ap_mod.load_autopilot_config()
        if not isinstance(cfg, dict):
            cfg, cfg_load_failed = {}, True
    except Exception:
        cfg, cfg_load_failed = {}, True
    diff = bool(args.get("diff", False))
    m, th, def_tmo = ap_mod.resolve_model_routing(cfg, task_type=tt, files=fl, diff=diff, model=_s(args, "model") or None, thinking=_s(args, "thinking") or None, source="mcp_run")
    raw_ts, raw_tm = args.get("timeout_seconds"), args.get("timeout_min")
    has_ts = raw_ts is not None and not (isinstance(raw_ts, str) and not raw_ts.strip())
    has_tm = raw_tm is not None and not (isinstance(raw_tm, str) and not raw_tm.strip())
    if has_ts and has_tm:
        return None, _json_resp({"ok": False, "error": "conflicting_timeout: pass either timeout_seconds or timeout_min, not both", "code": "conflicting_timeout"}, is_error=True)[0]
    ga_timeout_min: Optional[float] = None
    ga_timeout_s: Optional[float] = None
    exp_tmo: Optional[int] = None
    if has_tm:
        ok_tm, tm_val = _parse_positive_timeout_min(raw_tm)
        if not ok_tm:
            return None, _json_resp({"ok": False, "error": "invalid_timeout_min: timeout_min must be a finite positive number within bounds", "code": "invalid_timeout_min"}, is_error=True)[0]
        ga_timeout_min = tm_val
        ga_timeout_s = tm_val * 60.0
        exp_tmo = max(10, min(3600, int(round(ga_timeout_s))))
    elif has_ts and mode_norm == "gemini-app":
        ok_ts, ts_val = _parse_ga_timeout_seconds(raw_ts)
        if not ok_ts:
            return None, _json_resp({"ok": False, "error": "invalid_timeout_seconds: timeout_seconds must be finite and positive", "code": "invalid_timeout_seconds"}, is_error=True)[0]
        ga_timeout_s = ts_val
        exp_tmo = max(10, min(3600, int(round(ts_val))))
    proj = _s(args, "project") or (str(ctx["cwd"]) if ctx.get("cwd") and (fl or diff or tr == "github-mcp") else None)
    ga_mode = "readonly"
    ga_session_hash: Optional[str] = None
    ga_owner = ""
    ga_model: Optional[str] = None
    conv_id = _s(args, "conv_id") or None
    task_id_arg = _s(args, "task_id") or None
    followup_job_id = _s(args, "job_id") or None
    allow_upstream_autocontinue = args.get("allow_upstream_autocontinue") is True
    policy_dir: Optional[str] = None
    if mode_norm == "gemini-app":
        import pool_router
        try:
            pol_nl_early = bool(ap_mod.effective_no_launch(cfg=cfg))
        except Exception:
            pol_nl_early = True
        for bad_field, bad_val in (("files", bool(fl) or bool(rf)), ("diff", diff), ("no_launch", bool(args.get("no_launch")) or pol_nl_early)):
            if bad_val:
                return None, _json_resp({"ok": False, "error": f"unsupported_constraint:{bad_field}: {bad_field} is not supported on explicit mode='gemini-app'", "code": f"unsupported_{bad_field}", "field": bad_field, "channel": "gemini-app"}, is_error=True)[0]
        cfg = _merge_gemini_app_guard_cfg(None if cfg_load_failed else cfg, ap_mod)
        if cfg_load_failed:
            cfg["policy_unreadable"] = True
            cfg["airgap"] = True
        policy_dir = proj or (str(ctx.get("cwd")) if isinstance(ctx, dict) and ctx.get("cwd") else None)
        gate_err = _gemini_app_policy_gate(cfg, policy_dir, plat_override=_platform_name)
        if gate_err is not None:
            return None, _json_resp({**gate_err, "channel": "gemini-app"}, is_error=True)[0]
        raw_gam = args.get("gemini_app_mode")
        ga_mode = "readonly" if raw_gam is None or (isinstance(raw_gam, str) and not raw_gam.strip()) else str(raw_gam).strip().lower()
        if ga_mode not in _GEMINI_APP_MODES:
            return None, _json_resp({"ok": False, "error": "invalid_gemini_app_mode", "gemini_app_mode": raw_gam, "allowed": sorted(_GEMINI_APP_MODES)}, is_error=True)[0]
        if _s(args, "model"):
            try:
                ga_model = _validate_ga_model_name(args.get("model"))
            except ValueError as exc:
                return None, _json_resp({"ok": False, "error": f"invalid_model: {exc}", "code": "invalid_model", "channel": "gemini-app"}, is_error=True)[0]
        try:
            pool_router.select_execution_plan(prompt=prompt, task_type=tt, files=fl, diff=False, model=_s(args, "model") or None, thinking=_s(args, "thinking") or None, mode="gemini-app", source="mcp_run", cfg=cfg, allow_live_probe=False, platform_name=_platform_name)
        except ValueError as exc:
            return None, _json_resp({"ok": False, "error": str(exc), "channel": "gemini-app"}, is_error=True)[0]
        ga_owner, ga_session_hash = _ga_caller_identity(ctx)
        mode = "gemini-app"
    eff_tmo = int(vfn(def_tmo, files=fl, project=proj)) if callable(vfn := getattr(ap_mod, "compute_volume_aware_timeout", None)) else int(def_tmo)
    if exp_tmo is None and has_ts:
        exp_tmo = max(10, min(900, int(raw_ts)))
    pol_nl, rnl, rre = ap_mod.effective_no_launch(cfg=cfg), args.get("no_launch"), args.get("reuse_existing")
    nl = (bool(rnl) or pol_nl) if rnl is not None else pol_nl
    trig, dec, sh, off = _resolve_attribution_ids(_s(args, "trigger_id") or None, _s(args, "decision_id") or None, ctx=ctx)
    cm = _resolve_caller_meta(ctx)
    agy_sid = _s(args, "agy_session_id") or cm.get("conversation_id") or cm.get("root_conversation_id") or cm.get("root_session_hash") or sh
    art_sha = _s(args, "artifact_content_sha256") or hashlib.sha256(f"{tt}|{prompt}".encode("utf-8", errors="ignore")).hexdigest()
    return {
        "prompt": prompt, "title": _s(args, "title") or prompt.splitlines()[0][:64].strip() or "Bridge Task",
        "task_type": tt, "files": fl, "diff": diff, "cfg": cfg, "model": m, "thinking": th, "mode": mode, "transport": tr, "project": proj,
        "from_brain": _s(args, "from_brain") or None, "preset": preset, "compact": bool(args["compact"]) if args.get("compact") is not None else bool(cfg.get("compact_output_default", True)),
        "include_full_text": bool(args.get("include_full_text", False)), "no_cache": bool(args.get("no_cache", False)),
        "explicit_timeout_s": exp_tmo, "timeout_s": (ga_timeout_s if (mode_norm == "gemini-app" and ga_timeout_s is not None) else (exp_tmo if exp_tmo is not None else max(10, min(900, eff_tmo)))),
        "no_launch": nl, "reuse_existing": (bool(rre) or nl) if rre is not None else nl,
        "trigger_id": trig, "decision_id": dec, "session_hash": sh, "offload_id": off, "ctx": ctx,
        "caller_meta": cm, "agy_session_id": agy_sid, "artifact_content_sha256": art_sha,
        "source": _resolve_run_source(args, "") or None,
        "is_synthetic": bool(args.get("synthetic", False)) or (os.environ.get("AGY_BRIDGE_SYNTHETIC") == "1"),
        "gemini_app_mode": ga_mode, "ga_session_hash": ga_session_hash, "ga_owner": ga_owner,
        "conv_id": conv_id, "task_id": task_id_arg, "followup_job_id": followup_job_id, "allow_upstream_autocontinue": allow_upstream_autocontinue,
        "ga_timeout_min": ga_timeout_min, "ga_timeout_s": ga_timeout_s if mode_norm == "gemini-app" else None, "ga_model": ga_model,
        "policy_dir": policy_dir, "ga_platform_override": _platform_name, "ap_mod": ap_mod,
    }, None


def _make_run_ns(p, b_mod):
    cm = p.get("caller_meta") or {}
    ck = cm.get("caller_kind")
    src = p.get("source")
    is_sc = (str(ck or "").strip().lower() == "swarm_sidecar") or str(src or "").strip().lower().startswith("swarm_sidecar")
    return argparse.Namespace(bridge_root=None, remote=None, no_sync=True, type=p["task_type"], title=p["title"], project=p["project"], files=p["files"], diff=p["diff"], extra_context=None, from_brain=p["from_brain"], brain_max_kb=16, brain_turns=6, max_snapshot_kb=512, model=p["model"], thinking=p["thinking"], instructions=p["prompt"], mode=p["mode"], transport=p["transport"], writeback="dom", git_remote=None, sync_repo=None, allow_dirty=False, attach=None, tool_mode="", timeout=p["timeout_s"], cdp_url=b_mod.DEFAULT_CDP_URL, llm_url=str(p["cfg"].get("local_llm_url") or b_mod.DEFAULT_LLM_URL), llm_model=str(p["cfg"].get("local_llm_model") or b_mod.DEFAULT_LLM_MODEL), gem_url=None, account_url=None, preset=p["preset"], compact=p["compact"], full_stdout=p["include_full_text"], reuse_existing=p["reuse_existing"], no_launch=p["no_launch"], attach_existing=False, wait_allow=b_mod.DEFAULT_WAIT_ALLOW_SECONDS, devtools_active_port_file=None, upload_timeout=b_mod.DEFAULT_UPLOAD_TIMEOUT_SECONDS, debug_upload=False, gem_slots=False, async_sync=True, cold=False, strict_warm_pool=False, pool_size=None, no_cache=p["no_cache"], synthetic=p["is_synthetic"], trigger_id=p["trigger_id"], decision_id=p["decision_id"], session_hash=p["session_hash"], offload_id=p["offload_id"], source=src, caller_kind=ck, root_session_hash=cm.get("root_session_hash"), agy_session_id=p.get("agy_session_id"), artifact_content_sha256=p.get("artifact_content_sha256"), consumed_by_agy=(False if is_sc else True))

def _record_consume_event_mcp(*, task_id: Optional[str], task_type: str = "", channel: str = "", web_model: str = "", thinking_level: str = "", synthetic: bool = False, session_hash: Optional[str] = None, root_session_hash: Optional[str] = None, agy_session_id: Optional[str] = None, artifact_content_sha256: Optional[str] = None, source: Optional[str] = None, caller_kind: Optional[str] = None, bridge_root: Optional[str] = None) -> None:
    tid = str(task_id or "").strip()
    if not tid:
        return
    with contextlib.suppress(Exception):
        import analytics as _analytics
        is_sc = (str(caller_kind or "").strip().lower() == "swarm_sidecar") or str(source or "").strip().lower().startswith("swarm_sidecar")
        eff_cons = False if is_sc else True
        eff_cts = None if is_sc else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        eff_sid = str(agy_session_id or "").strip() or str(root_session_hash or "").strip() or str(session_hash or "").strip() or None
        b_root = Path(str(bridge_root)).expanduser().resolve() if bridge_root else resolve_bridge_root(None)
        _call_supported(
            _analytics.record_event,
            {
                "bridge_root": b_root, "event_type": "consume", "task_id": tid, "task_type": task_type,
                "channel": channel, "web_model": web_model, "thinking_level": thinking_level,
                "status": "ok", "synthetic": bool(synthetic),
            },
            {
                k: v for k, v in (
                    ("session_hash", session_hash), ("root_session_hash", root_session_hash),
                    ("agy_session_id", eff_sid), ("artifact_content_sha256", artifact_content_sha256),
                    ("source", source), ("caller_kind", caller_kind),
                    ("consumed_by_agy", eff_cons), ("consumed_ts_utc", eff_cts),
                ) if v is not None
            },
        )

def _wait_slots(ap, b_root, is_h, lock_ff):
    if not _are_all_browser_slots_busy(ap, b_root, is_heavy=is_h):
        return False
    dl, ps = time.monotonic() + lock_ff, (min(0.5, max(0.01, lock_ff / 3.0)) if lock_ff > 0 else 0.0)
    while time.monotonic() < dl:
        time.sleep(min(ps, max(0.005, dl - time.monotonic())))
        if not _are_all_browser_slots_busy(ap, b_root, is_heavy=is_h):
            return False
    return _are_all_browser_slots_busy(ap, b_root, is_heavy=is_h)

_GA_PUBLIC_FIELDS = (
    "job_id", "channel", "mode", "conv_id", "task_id", "state", "status",
    "code", "error", "result", "auto_retried", "retry_status", "upstream_retry_policy",
    "created_ts", "updated_ts", "completed_ts",
)


def _ga_job_allowlist(rec: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(rec, dict):
        return {}
    st = str(rec.get("state") or "").upper()
    out: Dict[str, Any] = {}
    for k in _GA_PUBLIC_FIELDS:
        if k in rec and rec[k] is not None:
            val = rec[k]
            if k in ("error", "code") and isinstance(val, str):
                out[k] = val[:1000]
            elif isinstance(val, (str, int, float, bool)) or val is None:
                out[k] = val
    out["job_id"] = rec.get("job_id")
    out["channel"] = "gemini-app"
    out["state"] = st
    out["status"] = rec.get("status") or _gemini_app_public_status(st)
    out["auto_retried"] = rec.get("auto_retried") if "auto_retried" in rec else None
    return out


def _ga_response_from_record(rec: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
    st = str(rec.get("state") or "").upper()
    ok = st == "SUCCEEDED"
    pub = _ga_job_allowlist(rec)
    payload: Dict[str, Any] = dict(pub)
    payload["ok"] = ok
    payload["state"] = st
    payload["status"] = pub.get("status") or _gemini_app_public_status(st)
    payload["auto_retried"] = rec.get("auto_retried")
    return payload, not ok


def _ga_max_workers(cfg: Dict[str, Any]) -> int:
    ga = cfg.get("gemini_app") if isinstance(cfg, dict) else None
    raw = ga.get("max_workers") if isinstance(ga, dict) else None
    try:
        return max(1, min(32, int(raw))) if raw is not None else 4
    except (TypeError, ValueError):
        return 4


def _has_nonblank_arg(args: Dict[str, Any], key: str) -> bool:
    if key not in args or args[key] is None:
        return False
    v = args[key]
    return not (isinstance(v, str) and not v.strip())


def register_ga_drain_controller(drain: Any) -> None:
    global _GA_DRAIN_CONTROLLER
    ok = drain is not None and callable(getattr(drain, "try_enter", None)) and callable(getattr(drain, "leave", None))
    with _GA_LOCK:
        _GA_DRAIN_CONTROLLER = drain if ok else None


def _acquire_ga_drain_lease(ctx: Optional[Dict[str, Any]]) -> Tuple[Any, bool]:
    c = ctx if isinstance(ctx, dict) else {}
    explicit = c.get("drain_controller")
    if explicit is None:
        with _GA_LOCK:
            explicit = _GA_DRAIN_CONTROLLER
    if explicit is None or not callable(getattr(explicit, "try_enter", None)) or not callable(getattr(explicit, "leave", None)):
        return None, False
    if not getattr(explicit, "is_draining", False) and explicit.try_enter():
        return explicit, False
    return None, True


def _release_ga_drain_lease(entry: Dict[str, Any]) -> None:
    drain = entry.pop("drain_lease", None) if isinstance(entry, dict) else None
    if drain is not None:
        with contextlib.suppress(Exception):
            drain.leave()


def _handle_gemini_app_run(p: Dict[str, Any], args: Dict[str, Any], ctx: Optional[Dict[str, Any]]) -> Tuple[str, bool]:
    c = ctx if isinstance(ctx, dict) else (p.get("ctx") if isinstance(p.get("ctx"), dict) else {})
    b_root = _resolve_caller_bridge_root(c)
    runner, sd_enabled = _gemini_app_single_dispatch_runner(c, p["cfg"])
    if runner is None or not callable(runner):
        return _json_resp({"ok": False, "error": "single_dispatch_unavailable", "code": "single_dispatch_unavailable", "channel": "gemini-app", "hint": "An injected single-dispatch runner is required; refusing gemini-app dispatch."}, is_error=True)
    if not sd_enabled and not p.get("allow_upstream_autocontinue"):
        return _json_resp({"ok": False, "error": "single_dispatch_unavailable", "code": "single_dispatch_unavailable", "channel": "gemini-app", "hint": "Provide a single-dispatch runner or explicitly pass allow_upstream_autocontinue=true."}, is_error=True)
    u_policy = "single_dispatch" if sd_enabled else "upstream_auto_continue"
    plat_ovr = p.get("ga_platform_override")
    policy_dir = p.get("policy_dir")

    def _pre_dispatch_gate() -> Optional[Dict[str, Any]]:
        ap = p.get("ap_mod")
        if ap is None:
            return _gemini_app_policy_gate(dict(p["cfg"]), policy_dir, plat_override=plat_ovr)
        fresh_cfg = dict(p["cfg"])
        try:
            with _scoped_ctx_env(c):
                loaded_cfg = ap.load_autopilot_config()
            fresh_cfg = loaded_cfg
        except Exception:
            fresh_cfg = {**fresh_cfg, "policy_unreadable": True, "airgap": True}
        cfg_now = _merge_gemini_app_guard_cfg(fresh_cfg, ap)
        gate_err = _gemini_app_policy_gate(cfg_now, policy_dir, plat_override=plat_ovr)
        if gate_err is not None:
            return gate_err
        try:
            nl_now = bool(ap.effective_no_launch(cfg=cfg_now))
        except Exception:
            nl_now = True
        if nl_now:
            return {"ok": False, "error": "unsupported_no_launch: effective_no_launch forbids gemini-app dispatch", "code": "unsupported_no_launch"}
        return None

    gate_now = _pre_dispatch_gate()
    if gate_now is not None:
        return _json_resp({**gate_now, "channel": "gemini-app"}, is_error=True)

    conv_id_arg = p.get("conv_id") or None
    task_id_arg = p.get("task_id") or None
    job_id_follow = p.get("followup_job_id") or None
    ga_mode = str(p["gemini_app_mode"])
    owner = str(p["ga_owner"])
    shash = str(p["ga_session_hash"])
    timeout_s_total = float(p.get("ga_timeout_s") or p["timeout_s"] or 600.0)
    timeout_min_val = float(p["ga_timeout_min"]) if p.get("ga_timeout_min") is not None else (timeout_s_total / 60.0)
    max_w = _ga_max_workers(p.get("cfg"))

    entry: Dict[str, Any] = {"done": False, "event": threading.Event(), "cancel_event": threading.Event(), "started_ts": time.time()}
    jid = f"ga-{uuid4_hex()[:16]}"
    jpath = _gemini_app_job_path(b_root, jid)
    now_ts = time.time()

    with _GA_LOCK:
        for tj in [k for k, t in list(_GA_THREADS.items()) if not t.is_alive()]:
            _GA_THREADS.pop(tj, None)
        active_workers = sum(1 for e in _GA_LIVE_JOBS.values() if isinstance(e, dict) and not e.get("done"))
        if active_workers >= max_w:
            return _json_resp({"ok": False, "error": "gemini_app_workers_busy", "code": "gemini_app_workers_busy", "max_workers": max_w}, is_error=True)
        with _ga_jobs_flock(_gemini_app_jobs_dir(b_root)):
            explicit_snapshot = args.get("snapshot") if ("snapshot" in args) else args.get("snapshot_id")
            ferr = _validate_gemini_app_followup(b_root, conv_id=conv_id_arg, task_id=task_id_arg, job_id=job_id_follow, session_hash=shash, owner=owner, ga_mode=ga_mode, project=p.get("project"), snapshot=explicit_snapshot)
            if ferr is not None:
                return _json_resp({"ok": False, "error": ferr, "code": ferr.split(":")[0], "channel": "gemini-app"}, is_error=True)
            prior_rec = _find_gemini_app_followup_record(b_root, conv_id=conv_id_arg, task_id=task_id_arg, job_id=job_id_follow)
            if (conv_id_arg or task_id_arg or job_id_follow) and not isinstance(prior_rec, dict):
                return _json_resp({"ok": False, "error": "followup_missing_prior_record: prior record unavailable", "code": "followup_missing_prior_record", "channel": "gemini-app"}, is_error=True)
            eff_conv_id = conv_id_arg or (str(prior_rec.get("conv_id")) if prior_rec and prior_rec.get("conv_id") else None)
            eff_task_id = task_id_arg or (str(prior_rec.get("task_id")) if prior_rec and prior_rec.get("task_id") else None)
            prior_snap = (prior_rec.get("snapshot") or prior_rec.get("snapshot_id")) if isinstance(prior_rec, dict) else None
            bound_snapshot = str(prior_snap) if (conv_id_arg or task_id_arg or job_id_follow) and prior_snap else None
            if eff_conv_id:
                holder_jid = _GA_INFLIGHT_CONVS.get(eff_conv_id)
                if holder_jid and _is_ga_job_live_locked(holder_jid):
                    return _json_resp({"ok": False, "error": "followup_in_flight: another followup is active on this conv_id", "code": "followup_in_flight", "conv_id": eff_conv_id}, is_error=True)
                for r2 in _list_gemini_app_job_records(b_root):
                    if r2.get("channel") != "gemini-app" or r2.get("conv_id") != eff_conv_id:
                        continue
                    if str(r2.get("state") or "").upper() in ("PREPARED", "SENT", "RUNNING"):
                        rj2 = str(r2.get("job_id") or "")
                        if rj2 and _ga_worker_alive(_gemini_app_job_path(b_root, rj2), r2):
                            return _json_resp({"ok": False, "error": "followup_in_flight: a live job is active on this conv_id", "code": "followup_in_flight", "conv_id": eff_conv_id}, is_error=True)
            rec: Dict[str, Any] = {
                "job_id": jid, "channel": "gemini-app", "mode": ga_mode, "session_hash": shash, "owner": owner,
                "task_id": eff_task_id, "conv_id": eff_conv_id, "project": p.get("project"),
                "snapshot": bound_snapshot,
                "state": "PREPARED", "status": "running", "state_history": ["PREPARED"],
                "auto_retried": None, "retry_status": "UNKNOWN", "retry_count": 0, "upstream_retry_policy": u_policy,
                "timeout_seconds": timeout_s_total, "timeout_min": timeout_min_val,
                "worker_pid": os.getpid(), "worker_start_ticks": proc_start_ticks(os.getpid()),
                "heartbeat_ts": now_ts, "lease_ttl_s": _GA_LEASE_TTL_S,
                "created_ts": now_ts, "updated_ts": now_ts,
            }
            try:
                _write_json_0600(jpath, rec)
            except OSError as exc:
                return _json_resp({"ok": False, "error": f"persistence_failed: {type(exc).__name__}", "code": "persistence_failed"}, is_error=True)
            req = {
                "job_id": jid, "prompt": p["prompt"], "project_dir": p.get("project"), "channel": "gemini-app",
                "mode": ga_mode, "session_hash": shash, "owner": owner,
                "task_id": eff_task_id, "conv_id": eff_conv_id, "snapshot": bound_snapshot, "model": p.get("ga_model"),
                "timeout_seconds": timeout_s_total, "timeout_min": timeout_min_val,
                "upstream_retry_policy": u_policy,
            }
            pool_busy_fn = _resolve_ga_pool_busy_fn(c, p["cfg"])
            sleep_fn = _resolve_ga_sleep_fn(c)

            def _worker() -> None:
                try:
                    _execute_gemini_app_job(
                        b_root, jid, req, runner=runner, pool_busy_fn=pool_busy_fn, sleep_fn=sleep_fn,
                        total_timeout_s=timeout_s_total, cancel_event=entry["cancel_event"],
                        pre_dispatch_fn=_pre_dispatch_gate, upstream_retry_policy=u_policy,
                    )
                except BaseException as exc:
                    with contextlib.suppress(Exception):
                        cur2 = _read_json_file(jpath) or {}
                        st2 = str(cur2.get("state") or "PREPARED").upper()
                        if st2 == "PREPARED":
                            _set_ga_state(jpath, "FAILED", error=f"{type(exc).__name__}: {exc}", auto_retried=False, retry_count=0, completed_ts=time.time(), upstream_retry_policy="not_dispatched")
                        elif st2 in ("SENT", "RUNNING"):
                            _set_ga_state(jpath, "MAYBE_SENT", error=f"{type(exc).__name__}: {exc}", auto_retried=None, retry_status="UNKNOWN", retry_count=0, completed_ts=time.time(), upstream_retry_policy=u_policy)
                finally:
                    with _GA_LOCK:
                        entry["done"] = True
                        if _GA_LIVE_JOBS.get(jid) is entry:
                            _GA_LIVE_JOBS.pop(jid, None)
                        if _GA_THREADS.get(jid) is threading.current_thread():
                            _GA_THREADS.pop(jid, None)
                        for ck in [ck for ck, cj in _GA_INFLIGHT_CONVS.items() if cj == jid]:
                            _GA_INFLIGHT_CONVS.pop(ck, None)
                    entry["event"].set()
                    _release_ga_drain_lease(entry)

            drain_lease, drain_busy = _acquire_ga_drain_lease(c)
            if drain_busy:
                _set_ga_state_unlocked(jpath, "FAILED", code="worker_draining", error="worker_draining: worker is draining for upgrade", auto_retried=False, retry_count=0, completed_ts=time.time(), upstream_retry_policy="not_dispatched")
                return _json_resp({"ok": False, "error": "worker_draining", "code": "worker_draining", "channel": "gemini-app"}, is_error=True)
            if drain_lease is not None:
                entry["drain_lease"] = drain_lease
            t = threading.Thread(target=_worker, daemon=True, name=f"agy-ga-{jid[-8:]}")
            _GA_LIVE_JOBS[jid] = entry
            _GA_THREADS[jid] = t
            if eff_conv_id:
                _GA_INFLIGHT_CONVS[eff_conv_id] = jid
            try:
                t.start()
            except BaseException as exc:
                _GA_LIVE_JOBS.pop(jid, None)
                _GA_THREADS.pop(jid, None)
                for ck in [ck for ck, cj in _GA_INFLIGHT_CONVS.items() if cj == jid]:
                    _GA_INFLIGHT_CONVS.pop(ck, None)
                with contextlib.suppress(Exception):
                    _set_ga_state_unlocked(jpath, "FAILED", code="worker_start_failed", error=f"worker_start_failed: {type(exc).__name__}", auto_retried=False, retry_count=0, completed_ts=time.time(), upstream_retry_policy="not_dispatched")
                _release_ga_drain_lease(entry)
                return _json_resp({"ok": False, "error": "worker_start_failed", "code": "worker_start_failed"}, is_error=True)

    if bool(args.get("background", False)):
        cur_now = _read_json_file(jpath) or rec
        return _json_resp({"ok": True, "status": "running", "job_id": jid, "background": True, "state": cur_now.get("state"), "channel": "gemini-app", "mode": rec["mode"], "conv_id": rec.get("conv_id"), "task_id": rec.get("task_id"), "auto_retried": cur_now.get("auto_retried")}, is_error=False)

    eff_wait = _clamp_gemini_app_wait_seconds(args.get("wait_seconds"), default=min(_GA_MAX_WAIT_SECONDS, timeout_s_total))
    entry["event"].wait(timeout=eff_wait)
    cur = _reconcile_gemini_app_job(jpath, rec)
    if str(cur.get("state") or "").upper() in _GEMINI_APP_TERMINAL_STATES:
        payload, is_err = _ga_response_from_record(cur)
        return _json_resp(payload, is_error=is_err)
    return _json_resp({"ok": True, "status": "running", "job_id": jid, "timed_out": True, "channel": "gemini-app", "state": cur.get("state"), "mode": rec["mode"], "conv_id": cur.get("conv_id"), "task_id": cur.get("task_id"), "auto_retried": cur.get("auto_retried"), "wait_seconds": eff_wait, "hint": f"Call jobs(action='wait', job_id='{jid}') to continue waiting; task was not cancelled."}, is_error=False)


def _ga_status_matches(rec: Dict[str, Any], status_filter: Any) -> bool:
    if status_filter is None or not str(status_filter).strip():
        return True
    sf = str(status_filter).strip().lower()
    return sf == str(rec.get("status") or "").strip().lower() or sf == str(rec.get("state") or "").strip().lower()


def _list_gemini_app_job_rows(b_root: Path, prefix: str = "", ctx: Optional[Dict[str, Any]] = None, status_filter: Any = None) -> list:
    owner, shash = _ga_caller_identity(ctx)
    rows = []
    for r in _list_gemini_app_job_records(b_root):
        if r.get("channel") != "gemini-app":
            continue
        if r.get("owner") != owner or r.get("session_hash") != shash:
            continue
        jid = str(r.get("job_id") or "")
        if prefix and not jid.startswith(prefix):
            continue
        rec = _reconcile_gemini_app_job(_gemini_app_job_path(b_root, jid), r) if jid else r
        if not _ga_status_matches(rec, status_filter):
            continue
        rows.append(_ga_job_allowlist(rec))
    rows.sort(key=lambda r: (-_ga_num(r.get("updated_ts") or r.get("created_ts")), str(r.get("job_id") or "")))
    return rows


def _handle_gemini_app_jobs_tool(args: Dict[str, Any], b_root: Path, act: str, ctx: Optional[Dict[str, Any]] = None) -> Optional[Tuple[str, bool]]:
    jid = _s(args, "job_id")
    if not jid:
        return None
    jpath = _gemini_app_job_path(b_root, jid)
    if not jpath.is_file():
        return None
    rec = _read_json_file(jpath)
    if not isinstance(rec, dict) or rec.get("channel") != "gemini-app":
        return None
    c = ctx if isinstance(ctx, dict) else {}
    owner, shash = _ga_caller_identity(c)
    if rec.get("owner") != owner or rec.get("session_hash") != shash:
        return _json_resp({"ok": False, "error": "job_forbidden: owner/session mismatch for gemini-app job", "code": "job_forbidden", "job_id": jid}, is_error=True)
    if act == "status":
        cur = _reconcile_gemini_app_job(jpath, rec)
        pub = _ga_job_allowlist(cur)
        return _json_resp({"ok": True, "job": pub, "job_id": jid, "state": pub.get("state"), "status": pub.get("status"), "channel": "gemini-app", "mode": pub.get("mode"), "conv_id": pub.get("conv_id"), "task_id": pub.get("task_id"), "auto_retried": pub.get("auto_retried")}, is_error=False)
    if act == "cancel":
        with _GA_LOCK, _ga_jobs_flock(Path(jpath).parent):
            cur = _read_json_file(jpath) or rec
            cur_state = str(cur.get("state") or "").upper()
            if cur_state == "PREPARED":
                entry = _GA_LIVE_JOBS.get(jid)
                if isinstance(entry, dict) and entry.get("cancel_event") is not None:
                    entry["cancel_event"].set()
                cur = _set_ga_state_unlocked(jpath, "CANCELLED", error="cancelled_pre_submit", code="cancelled_pre_submit", auto_retried=False)
                cur_state = str(cur.get("state") or cur_state)
            elif cur_state in ("SENT", "RUNNING", "MAYBE_SENT"):
                return _json_resp({"ok": False, "job_id": jid, "state": cur_state, "status": _gemini_app_public_status(cur_state), "code": "already_submitted_cannot_cancel", "error": "already_submitted_cannot_cancel", "already_sent": True}, is_error=True)
        return _json_resp({"ok": True, "job_id": jid, "state": cur_state, "status": _gemini_app_public_status(cur_state), "already_sent": cur_state != "CANCELLED"}, is_error=False)
    if act == "wait":
        if _has_nonblank_arg(args, "timeout_seconds") and _has_nonblank_arg(args, "wait_seconds"):
            return _json_resp({"ok": False, "error": "conflicting_timeout: pass either timeout_seconds or wait_seconds, not both", "code": "conflicting_timeout"}, is_error=True)
        raw_w = args.get("wait_seconds") if _has_nonblank_arg(args, "wait_seconds") else args.get("timeout_seconds")
        tmo = _clamp_gemini_app_wait_seconds(raw_w, default=120.0)
        dl = time.monotonic() + tmo
        while True:
            cur = _reconcile_gemini_app_job(jpath)
            st = str(cur.get("state") or "").upper()
            if st in _GEMINI_APP_TERMINAL_STATES:
                payload, is_err = _ga_response_from_record(cur)
                return _json_resp({**payload, "job": _ga_job_allowlist(cur)}, is_error=is_err)
            rem = dl - time.monotonic()
            if rem <= 0.0:
                return _json_resp({"ok": True, "status": "running", "job_id": jid, "timed_out": True, "state": st}, is_error=False)
            with _GA_LOCK:
                entry = _GA_LIVE_JOBS.get(jid)
            if isinstance(entry, dict) and entry.get("event") is not None:
                entry["event"].wait(timeout=min(0.1, rem))
            else:
                time.sleep(min(0.05, rem))
    return None


def _handle_run_tool(args: Dict[str, Any], ctx: Optional[Dict[str, Any]] = None, _platform_name: Optional[str] = None) -> Tuple[str, bool]:
    import autopilot, bridge
    eff_ctx = ctx
    if eff_ctx is None:
        eff_ctx = getattr(_DISPATCH_CTX, "current", None) or {}
    p, err = _parse_run_args(args, bridge, autopilot, ctx=eff_ctx, _platform_name=_platform_name)
    if err is not None or p is None:
        return err or "Invalid run arguments", True
    if p.get("mode") == "gemini-app":
        return _handle_gemini_app_run(p, args, ctx)
    try:
        import analytics as _analytics
        eff_role = _analytics.normalize_role_label(_s(args, "role") or p["model"])
    except Exception:
        _analytics, eff_role = None, _s(args, "role") or p["model"]

    def _log_correlation(status, *, task_id=None, channel=None, used_model=None, elapsed_ms=None, reingest_saved_tokens_est=None, note="", extra=None):
        if _analytics is None:
            return
        with contextlib.suppress(Exception), _scoped_ctx_env(p["ctx"]):
            cm = p["caller_meta"]
            opt = {"session_hash": p["session_hash"], "offload_id": p["offload_id"], "caller_kind": cm.get("caller_kind"), "root_session_hash": cm.get("root_session_hash"), "reingest_saved_tokens_est": reingest_saved_tokens_est, **(extra or {})}
            _call_supported(_analytics.record_bridge_run_event, {"bridge_root": resolve_bridge_root(None), "status": status, "role": _analytics.normalize_role_label(args.get("role") or used_model or p["model"]), "model": str(used_model or p["model"] or ""), "thinking": p["thinking"], "task_type": p["task_type"], "task_id": task_id, "channel": channel, "trigger_id": p["trigger_id"], "decision_id": p["decision_id"], "elapsed_ms": elapsed_ms, "synthetic": p["is_synthetic"], "note": note}, {k: v for k, v in opt.items() if v is not None})

    raw_ce = p["ctx"].get("env")
    corr_env = {**({k: v for k, v in raw_ce.items() if isinstance(k, str) and isinstance(v, str) and v} if isinstance(raw_ce, dict) else {}), "AGY_BRIDGE_TRIGGER_ID": p["trigger_id"], "AGY_BRIDGE_DECISION_ID": p["decision_id"], "AGY_BRIDGE_SESSION_HASH": p["session_hash"], "AGY_BRIDGE_OFFLOAD_ID": p["offload_id"], **({"AGY_BRIDGE_AGY_SESSION_ID": str(p["agy_session_id"])} if p.get("agy_session_id") else {})}
    def _spawn_bg(src):
        with _scoped_env(corr_env):
            extra_kw = {k: v for k, v in ((k, p.get(k)) for k in ("session_hash", "offload_id", "preset", "compact", "no_cache", "agy_session_id", "artifact_content_sha256")) if v is not None}
            if (ck_v := p["caller_meta"].get("caller_kind")):
                extra_kw["caller_kind"] = ck_v
            if (rsh_v := p["caller_meta"].get("root_session_hash")):
                extra_kw["root_session_hash"] = rsh_v
            return _call_supported(autopilot.spawn_background_job, {**{k: p[k] for k in ("prompt", "title", "task_type", "model", "thinking", "mode", "transport", "project", "files", "diff", "from_brain", "reuse_existing", "no_launch", "trigger_id", "decision_id")}, "source": src, "synthetic": p["is_synthetic"], "timeout_seconds": p["explicit_timeout_s"], "role": eff_role}, extra_kw)

    if bool(args.get("background", False)):
        res = _spawn_bg(_resolve_run_source(args, "mcp_background"))
        ok = bool(res.get("dispatched", False))
        skipped = (not ok) and bool(res.get("skipped", False))
        _log_correlation("start" if ok else ("skipped" if skipped else "error"), task_id=_s(res, "job_id") or None, note="" if ok else _s(res, "error", _s(res, "reason", "dispatch_failed")))
        return _json_resp(res, is_error=not (ok or skipped))

    fn = getattr(bridge, "cmd_run", None)
    patched = fn is not None and (type(fn).__module__.startswith("unittest.mock") or hasattr(fn, "assert_called") or getattr(fn, "__module__", None) != getattr(bridge, "__name__", "bridge") or getattr(fn, "__name__", None) != "cmd_run")
    if not patched:
        with _scoped_ctx_env(p["ctx"]):
            sync_direct = os.environ.get("AGY_BRIDGE_MCP_SYNC_DIRECT", "") == "1"
            allow_long_sync = os.environ.get("AGY_BRIDGE_ALLOW_LONG_SYNC", "") == "1"
            cfg_sync_cap = 90.0
            with contextlib.suppress(TypeError, ValueError):
                if p["cfg"].get("sync_max_wait_s") is not None:
                    cfg_sync_cap = max(0.05, min(120.0, float(p["cfg"]["sync_max_wait_s"])))
            max_sync_wait = _env_num("AGY_BRIDGE_MAX_SYNC_WAIT_S", cfg_sync_cap, 0.05)
            hint_wait_s = int(max(10, min(120, round(max_sync_wait))))
            b_root = resolve_bridge_root(None)
            lock_ff = _env_num("AGY_BRIDGE_LOCK_FAST_FAIL_S", 15.0, 0.0)
            auto_promote = os.environ.get("AGY_BRIDGE_MCP_SYNC_AUTO_PROMOTE", "1") == "1"
            raw_ovr = (os.environ.get("AGY_BRIDGE_MCP_SYNC_BUDGET_S") or os.environ.get("AGY_BRIDGE_SYNC_BUDGET_S") or "").strip()
            base_budget = _env_num("AGY_BRIDGE_MCP_SYNC_BUDGET_S", _env_num("AGY_BRIDGE_SYNC_BUDGET_S", 120.0, 0.01), 0.01)
        is_heavy_w9 = (
            ("neon" in _s(args, "model").lower())
            or (_s(args, "thinking").lower() == "xhigh")
            or (len(p.get("files") or ()) >= 2)
            or bool(p.get("diff"))
        ) and (str(p.get("mode") or "auto").strip().lower() != "local-llm") and (not raw_ovr)
        if not sync_direct:
            if _wait_slots(autopilot, b_root, _is_heavy_compat(autopilot, p["model"], p["thinking"]), lock_ff):
                q = _spawn_bg(_resolve_run_source(args, "mcp_run"))
                if not bool(q.get("dispatched", False)):
                    q_skip = bool(q.get("skipped", False))
                    _log_correlation("skipped" if q_skip else "error", note=_s(q, "error", _s(q, "reason", "browser_busy_spawn_failed")))
                    return _json_resp(q, is_error=not q_skip)
                _log_correlation("start", task_id=(jid := str(q["job_id"])), note="queued_async:browser_busy")
                return _json_resp({"ok": True, "status": "queued_async", "reason": "browser_busy", "job_id": jid, "hint": f"Call bridge_jobs(action='wait', job_id='{jid}', timeout_seconds={hint_wait_s})"})
            if auto_promote or (is_heavy_w9 and not allow_long_sync):
                def _promote():
                    t_prom = time.monotonic()
                    pr = _spawn_bg(_resolve_run_source(args, "mcp_run"))
                    if not bool(pr.get("dispatched", False)):
                        pr_skip = bool(pr.get("skipped", False))
                        _log_correlation("skipped" if pr_skip else "error", note=_s(pr, "error", _s(pr, "reason", "auto_promote_spawn_failed")))
                        return _json_resp(pr, is_error=not pr_skip)
                    _log_correlation("start", task_id=(jid := str(pr["job_id"])))
                    if is_heavy_w9 and not allow_long_sync:
                        return _json_resp({"ok": True, "status": "running_async", "reason": "heavy_auto_async", "job_id": jid, "elapsed_s": round(max(0.0, time.monotonic() - t_prom), 3), "hint": f"Call bridge_jobs(action='wait', job_id='{jid}', timeout_seconds={hint_wait_s}) or continue local work", **({"chat_url": pr["chat_url"]} if pr.get("chat_url") else {})})
                    eff_budget = base_budget
                    if not raw_ovr:
                        h_busy, h_max = 0, int(p["cfg"].get("max_heavy_tabs") or 2)
                        with contextlib.suppress(Exception):
                            if callable(sfn := getattr(autopilot, "get_browser_slot_pool_status", None)):
                                sst = sfn(bridge_root=b_root, max_slots=p["cfg"].get("max_parallel_tabs"), max_heavy_slots=h_max)
                                if isinstance(sst, dict):
                                    h_busy = int(sst.get("heavy_busy_slots") or 0)
                                    h_max = int(sst.get("max_heavy_slots") or h_max)
                        with contextlib.suppress(Exception):
                            import pool_router
                            eff_budget = pool_router.resolve_adaptive_sync_budget_s(
                                base_budget,
                                task_type=str(p["task_type"]),
                                model=str(p["model"]),
                                thinking=str(p["thinking"]),
                                heavy_busy=h_busy,
                                max_heavy=h_max,
                                prompt_chars=len(p["prompt"]),
                                explicit_override=False,
                            )
                    budget = min(float(p["timeout_s"]), eff_budget) if allow_long_sync else min(float(p["timeout_s"]), eff_budget, max_sync_wait)
                    wr = _ensure_chat_url(autopilot, jid, wr) if isinstance(wr := _wait_job_budget(autopilot, jid, budget, include_full_text=p["include_full_text"]), dict) else wr
                    if wr.get("timed_out"):
                        if not allow_long_sync:
                            return _json_resp({"ok": True, "status": "running_async", "reason": "sync_budget_exceeded", "job_id": jid, "elapsed_s": round(max(0.0, time.monotonic() - t_prom), 3), "hint": f"Call bridge_jobs(action='wait', job_id='{jid}', timeout_seconds={hint_wait_s}) or continue local work", **({"chat_url": wr["chat_url"]} if wr.get("chat_url") else {})})
                        return _json_resp({"ok": True, "status": "promoted_to_async", "reason": "sync_budget_exceeded", "job_id": jid, "hint": f"Call bridge_jobs(action='wait', job_id='{jid}')", **({"chat_url": wr["chat_url"]} if wr.get("chat_url") else {})})
                    if wr.get("ok"):
                        rp = wr.get("result_path")
                        body, cmeta = _compact_reingest_body(autopilot, _read_quiet(rp) or (wr["result_text"] if isinstance(wr.get("result_text"), str) else ""), str(rp) if rp else None, p["cfg"], include_full_text=p["include_full_text"])
                        if cmeta and cmeta.get("compacted") and not wr.get("reingest_saved_chars"):
                            wr = {**wr, "reingest_saved_chars": cmeta.get("saved_chars")}
                        with _scoped_ctx_env(p["ctx"]):
                            _record_consume_event_mcp(
                                task_id=str(wr.get("task_id") or jid), task_type=p["task_type"],
                                channel=str(wr.get("channel") or ""), web_model=str(wr.get("model") or p["model"]),
                                thinking_level=str(wr.get("thinking") or p["thinking"]), synthetic=p["is_synthetic"],
                                session_hash=p["session_hash"], root_session_hash=p["caller_meta"].get("root_session_hash"),
                                agy_session_id=wr.get("agy_session_id") or p.get("agy_session_id"),
                                artifact_content_sha256=wr.get("artifact_content_sha256") or p.get("artifact_content_sha256"),
                                source=wr.get("source") or _resolve_run_source(args, "mcp_run"),
                                caller_kind=wr.get("caller_kind") or p["caller_meta"].get("caller_kind"),
                                bridge_root=wr.get("bridge_root"),
                            )
                        return _fmt_md(f"[agy-bridge] task_id={wr.get('task_id') or jid} channel={wr.get('channel')} model={wr.get('model') or p['model']} thinking={wr.get('thinking') or p['thinking']} elapsed_ms={wr.get('elapsed_ms')}", rp, body, wr), False
                    return _json_resp(wr, is_error=True)
                fk_raw = f"{' '.join(p['prompt'].split())}|{p['task_type']}|{p['model']}|{p['thinking']}|{p['mode']}|{int(bool(p['compact']))}|{p['preset'] or ''}"
                fk = None if (p["no_cache"] or p["files"] or p["diff"]) else f"run:{hashlib.sha256(fk_raw.encode()).hexdigest()[:16]}"
                return _run_single_flight(fk, p["timeout_s"], _promote)[0]

    _log_correlation("start")
    t0 = time.monotonic()
    try:
        with _scoped_env(corr_env):
            res = bridge.cmd_run(_make_run_ns(p, bridge))
    except BaseException as exc:
        _log_correlation("error", elapsed_ms=int(round(max(0.0, time.monotonic() - t0) * 1000)), note=f"{type(exc).__name__}: {exc}")
        raise
    wall_ms = int(round(max(0.0, time.monotonic() - t0) * 1000))
    tid, ch, um = res.get("task_id") or res.get("taskId"), res.get("channel") or res.get("mode"), res.get("selected_model") or p["model"]
    ems = _opt_int(res.get("elapsed_ms"), True)
    if ems is None and res.get("total_wall_s") is not None:
        with contextlib.suppress(TypeError, ValueError):
            ems = int(round(float(res["total_wall_s"]) * 1000.0))
    ems, rs = (wall_ms if ems is None else ems), _s(res, "status", "OK").upper()
    fst = "partial" if "PARTIAL" in rs else ("error" if (rs in ("ERROR", "FAIL", "FAILED") or res.get("error")) else "complete")
    rp = res.get("archived_result") or res.get("result_path") or res.get("outbox_result")
    raw_body = _read_quiet(rp) or (res["result_md"] if isinstance(res.get("result_md"), str) else "")
    body, cmeta = _compact_reingest_body(autopilot, raw_body, str(rp) if rp else None, p["cfg"], include_full_text=p["include_full_text"])
    eff_tok = int(res["reingest_saved_tokens_est"]) if res.get("reingest_saved_tokens_est") is not None else None
    if cmeta and cmeta.get("compacted") and (sc := int(cmeta.get("saved_chars") or max(0, len(raw_body) - len(body)))) > 0:
        res = {**res, "reingest_saved_chars": res.get("reingest_saved_chars") or sc}
        if not eff_tok:
            eff_tok = res["reingest_saved_tokens_est"] = max(1, (sc + 3) // 4)
    _log_correlation(fst, task_id=str(tid) if tid else None, channel=str(ch) if ch else None, used_model=str(um) if um else None, elapsed_ms=ems, reingest_saved_tokens_est=eff_tok, note=str(res.get("error") or ""), extra={"slot_id": _opt_int(res.get("slot_id")), "queue_wait_ms": _opt_int(res.get("queue_wait_ms"), True), "pool": str(res["pool"]) if res.get("pool") else None, "account_index": _opt_int(res.get("account_index")), "cascade_hops": _opt_int(res.get("cascade_hops")), "preset": p["preset"]})
    return _fmt_md(f"[agy-bridge] task_id={tid} channel={ch} model={um} thinking={p['thinking']} elapsed_ms={ems}", rp, body, res), False

def _record_batch_consume_events(jobs_map: Dict[str, Any]) -> None:
    for cjid, crec in jobs_map.items():
        if isinstance(crec, dict) and crec.get("channel") != "gemini-app" and crec.get("ok") and crec.get("task_id"):
            _record_consume_event_mcp(
                task_id=str(crec.get("task_id") or cjid), task_type=str(crec.get("task_type") or ""),
                channel=str(crec.get("channel") or ""), web_model=str(crec.get("model") or ""),
                thinking_level=str(crec.get("thinking") or ""), session_hash=crec.get("session_hash"),
                root_session_hash=crec.get("root_session_hash"), agy_session_id=crec.get("agy_session_id"),
                artifact_content_sha256=crec.get("artifact_content_sha256"), source=crec.get("source"),
                caller_kind=crec.get("caller_kind"), bridge_root=crec.get("bridge_root"),
            )


def _wait_mixed_ga_jobs_batch(clean_ids: list, wm: str, args: Dict[str, Any], b_root_j: Path, ctx_j: Dict[str, Any], autopilot: Any, ga_ids: set) -> Tuple[str, bool]:
    inc = bool(args.get("include_full_text", False))
    raw_w = args.get("wait_seconds") if _has_nonblank_arg(args, "wait_seconds") else args.get("timeout_seconds")
    tmo = _clamp_gemini_app_wait_seconds(raw_w, default=120.0)
    if any(cid not in ga_ids for cid in clean_ids):
        tmo = min(tmo, _cap_mcp_wait_seconds(raw_w))
    dl = time.monotonic() + tmo
    term_legacy = getattr(autopilot, "_TERMINAL_JOB_STATUSES", frozenset({"done", "error", "cancelled", "failed", "not_found"}))
    cev = ctx_j.get("cancel_event") if isinstance(ctx_j, dict) else None
    has_cev = cev is not None and hasattr(cev, "is_set")
    while True:
        snaps: Dict[str, Any] = {}
        done_ids, pend_ids = [], []
        for jid in clean_ids:
            if jid in ga_ids:
                cur = _reconcile_gemini_app_job(_gemini_app_job_path(b_root_j, jid))
                if cur:
                    entry, _is_err = _ga_response_from_record(cur)
                    entry["job"] = _ga_job_allowlist(cur)
                    is_done = str(cur.get("state") or "").upper() in _GEMINI_APP_TERMINAL_STATES
                else:
                    entry = {"job_id": jid, "channel": "gemini-app", "status": "not_found", "ok": False}
                    is_done = True
            else:
                entry = _call_with_ctx_env(ctx_j, autopilot.get_job, jid, include_result=inc) or {"job_id": jid, "status": "not_found", "ok": False}
                is_done = str(entry.get("status") or "unknown") in term_legacy if isinstance(entry, dict) else True
            snaps[jid] = entry
            (done_ids if is_done else pend_ids).append(jid)
        satisfied = (wm == "any" and bool(done_ids)) or (wm == "all" and not pend_ids)
        rem = dl - time.monotonic()
        if satisfied or rem <= 0.0:
            _record_batch_consume_events(snaps)
            return _json_resp({"ok": True, "wait_mode": wm, "timed_out": not satisfied, "completed_ids": done_ids, "pending_ids": pend_ids, "jobs": snaps})
        if has_cev and cev.is_set():
            return _json_resp({"ok": False, "cancelled": True, "error": "Wait cancelled by notifications/cancelled", "completed_ids": done_ids, "pending_ids": pend_ids, "jobs": snaps}, is_error=True)
        time.sleep(min(0.05, rem))


def _wait_legacy_jobs_batch_scoped(autopilot: Any, ids: list, wm: str, timeout_s: float, inc: bool, ctx_j: Dict[str, Any]) -> Dict[str, Any]:
    raw_env = ctx_j.get("env") if isinstance(ctx_j, dict) else None
    diff = {k: v for k, v in raw_env.items() if isinstance(k, str) and isinstance(v, str) and v and os.environ.get(k) != v} if isinstance(raw_env, dict) else {}
    if not diff:
        return autopilot.wait_jobs(ids, wait_mode=wm, timeout_s=timeout_s, include_full_text=inc)
    term = getattr(autopilot, "_TERMINAL_JOB_STATUSES", frozenset({"done", "error", "cancelled", "failed", "not_found"}))
    dl, snaps = time.monotonic() + max(0.0, float(timeout_s)), {}
    while True:
        done_ids, pend_ids = [], []
        for jid in ids:
            rec = _call_with_ctx_env(ctx_j, autopilot.get_job, jid, include_result=inc) or {"job_id": jid, "status": "not_found"}
            snaps[jid] = rec
            (done_ids if str(rec.get("status") or "unknown") in term else pend_ids).append(jid)
        done = bool((wm == "any" and done_ids) or (wm == "all" and not pend_ids))
        rem = dl - time.monotonic()
        if done or rem <= 0.0:
            return {"ok": True, "wait_mode": wm, "timed_out": not done, "completed_ids": done_ids, "pending_ids": pend_ids, "jobs": snaps}
        time.sleep(min(0.2, rem))


def _handle_jobs_tool(args: Dict[str, Any], ctx: Optional[Dict[str, Any]] = None) -> Tuple[str, bool]:
    import autopilot
    for forged_k in ("bridge_root", "owner"):
        if forged_k in args and args[forged_k] is not None:
            code = f"{forged_k}_argument_forbidden"
            return _json_resp({"ok": False, "error": f"{code}: {forged_k} cannot be supplied by caller", "code": code}, is_error=True)
    act = _s(args, "action", "list").lower()
    ctx_j = ctx if isinstance(ctx, dict) and ctx else (getattr(_DISPATCH_CTX, "current", None) or {})
    b_root_j = _resolve_caller_bridge_root(ctx_j)
    if act == "wait" and _has_nonblank_arg(args, "wait_seconds") and _has_nonblank_arg(args, "timeout_seconds"):
        return _json_resp({"ok": False, "error": "conflicting_timeout: pass either timeout_seconds or wait_seconds, not both", "code": "conflicting_timeout"}, is_error=True)
    if act == "list":
        lim = max(1, min(100, int(args.get("limit") or 20)))
        sf = args.get("status_filter") or None
        ga_list = _list_gemini_app_job_rows(b_root_j, _s(args, "prefix"), ctx=ctx_j, status_filter=sf)
        jobs = _call_with_ctx_env(ctx_j, autopilot.list_jobs, limit=lim, status_filter=sf, prefix=_s(args, "prefix") or None)
        combined = list(ga_list) + list(jobs or [])
        if sf:
            sf_s = str(sf).strip().lower()
            combined = [j for j in combined if j.get("channel") == "gemini-app" or str(j.get("status") or "").strip().lower() == sf_s or str(j.get("state") or "").strip().lower() == sf_s]
        combined.sort(key=lambda r: (-_ga_num(r.get("updated_ts") or r.get("created_at_ts") or r.get("created_ts")), str(r.get("job_id") or "")))
        combined = combined[:lim]
        return _json_resp({"ok": True, "count": len(combined), "jobs": combined})
    if act in ("status", "cancel", "wait"):
        ga_hit = _handle_gemini_app_jobs_tool(args, b_root_j, act, ctx=ctx_j)
        if ga_hit is not None:
            return ga_hit
    if act == "handoff":
        import bridge
        return _json_resp(_call_with_ctx_env(ctx_j, bridge.cmd_handoff, argparse.Namespace(bridge_root=None, remote=None, no_sync=True, from_brain=_s(args, "from_brain", "latest"), project=_s(args, "project") or (str(ctx_j["cwd"]) if ctx_j.get("cwd") else None), max_kb=16, brain_turns=6, out=_s(args, "out_path") or None, synthetic=False)))
    if act == "wait" and isinstance(jids := args.get("job_ids"), list) and jids:
        wm = _s(args, "wait_mode", "all").lower()
        wm = wm if wm in ("any", "all") else "all"
        clean_ids = list(dict.fromkeys(x.strip() for x in jids if isinstance(x, str) and x.strip()))
        if not clean_ids:
            return _json_resp({"ok": False, "error": "job_ids must contain non-empty job ID strings", "code": "invalid_job_ids"}, is_error=True)
        owner, shash = _ga_caller_identity(ctx_j)
        ga_ids = set()
        for cid in clean_ids:
            jpath_c = _gemini_app_job_path(b_root_j, cid)
            rec_c = _read_json_file(jpath_c) if jpath_c.is_file() else None
            if isinstance(rec_c, dict) and rec_c.get("channel") == "gemini-app":
                if rec_c.get("owner") != owner or rec_c.get("session_hash") != shash:
                    return _json_resp({"ok": False, "error": "job_forbidden: owner/session mismatch for gemini-app job", "code": "job_forbidden", "job_id": cid}, is_error=True)
                ga_ids.add(cid)
        if ga_ids:
            return _wait_mixed_ga_jobs_batch(clean_ids, wm, args, b_root_j, ctx_j, autopilot, ga_ids)
        mr = _wait_legacy_jobs_batch_scoped(autopilot, clean_ids, wm, _cap_mcp_wait_seconds(args.get("timeout_seconds")), bool(args.get("include_full_text", False)), ctx_j)
        if isinstance(mr, dict) and mr.get("ok") and isinstance(mr.get("jobs"), dict):
            _record_batch_consume_events(mr["jobs"])
        return _json_resp(mr, not bool(mr.get("ok")))
    if not (jid := _s(args, "job_id")):
        return _fmt_err(f"Missing required parameter 'job_id' for action='{act}'", "Pass job_id='...' or call jobs(action='list')."), True
    inc = bool(args.get("include_full_text", False))
    if act == "status":
        return _json_resp({"ok": True, "job": job}) if (job := _call_with_ctx_env(ctx_j, autopilot.get_job, jid, include_result=inc)) is not None else (_fmt_err(f"Job not found: {jid}", "Call jobs(action='list') to inspect active and recent job IDs."), True)
    if act == "cancel":
        return _json_resp(res := _call_with_ctx_env(ctx_j, autopilot.cancel_job, jid), not bool(res.get("ok")))
    if act != "wait":
        return _fmt_err(f"Unknown jobs action: {act!r}", "Valid actions: list, status, wait, cancel, handoff."), True
    has_ws_arg = _has_nonblank_arg(args, "wait_seconds")
    tmo = _clamp_gemini_app_wait_seconds(args.get("wait_seconds"), default=120.0) if has_ws_arg else _cap_mcp_wait_seconds(args.get("timeout_seconds"))
    cev = ctx_j.get("cancel_event") if isinstance(ctx_j, dict) else None
    if cev is None:
        cev = (getattr(_DISPATCH_CTX, "current", None) or {}).get("cancel_event")
    if cev is not None and hasattr(cev, "is_set"):
        dl, res = time.monotonic() + max(0.01, tmo), {"ok": True, "timed_out": True, "status": "running"}
        while not cev.is_set() and (rem := dl - time.monotonic()) > 0:
            if not (isinstance(res := _call_with_ctx_env(ctx_j, _wait_job_budget, autopilot, jid, min(0.25, rem), include_full_text=inc), dict) and res.get("timed_out") and res.get("status") in ("queued", "running")):
                break
        if cev.is_set():
            return _json_resp({"ok": False, "cancelled": True, "job_id": jid, "error": "Wait cancelled by notifications/cancelled"}, True)
    else:
        res = _call_with_ctx_env(ctx_j, lambda: _call_supported(autopilot.wait_job, {"job_id": jid, "timeout_s": tmo}, {"include_full_text": True}) if inc else autopilot.wait_job(jid, timeout_s=tmo))
    if isinstance(res, dict):
        res = _ensure_chat_url(autopilot, jid, res)
    if isinstance(res, dict) and res.get("timed_out") is True and res.get("status") in ("queued", "running"):
        return _json_resp({"ok": True, "timed_out": True, "job_id": jid, "status": "running" if has_ws_arg else "still_running", "job_status": str(res.get("status")), "hint": f"Job {jid} is still {res.get('status')}. Call jobs(action='wait', job_id='{jid}') again to continue waiting.", **{k: res[k] for k in ("model", "thinking", "chat_url") if res.get(k) is not None and (k != "chat_url" or res[k])}})
    if res.get("ok") and isinstance(res.get("result_text"), str) and res["result_text"].strip():
        _record_consume_event_mcp(
            task_id=str(res.get("task_id") or jid), task_type=str(res.get("task_type") or ""),
            channel=str(res.get("channel") or ""), web_model=str(res.get("model") or ""),
            thinking_level=str(res.get("thinking") or ""), session_hash=res.get("session_hash"),
            root_session_hash=res.get("root_session_hash"), agy_session_id=res.get("agy_session_id"),
            artifact_content_sha256=res.get("artifact_content_sha256"), source=res.get("source"),
            caller_kind=res.get("caller_kind"), bridge_root=res.get("bridge_root"),
        )
        cfg_c = _call_with_ctx_env(ctx_j, autopilot.load_autopilot_config)
        body, cmeta = _compact_reingest_body(autopilot, res["result_text"], str(res.get("result_path")) if res.get("result_path") else None, cfg_c, include_full_text=inc)
        rh = {**res, "reingest_saved_chars": res.get("reingest_saved_chars") or (cmeta.get("saved_chars") if cmeta else None)}
        return _fmt_md(f"[agy-bridge autopilot job={jid}] status=done channel={res.get('channel')} model={res.get('model')} thinking={res.get('thinking')} elapsed_ms={res.get('elapsed_ms')}", res.get("result_path"), body, rh, False), False
    return _json_resp(res, not bool(res.get("ok")))

def _handle_usage_tool(args: Dict[str, Any]) -> Tuple[str, bool]:
    import usage_report
    rep = usage_report.build_usage_report(resolve_bridge_root(None), days=int(args["days"]) if args.get("days") is not None else 14, today_only=bool(args.get("today", False)), since_iso=args.get("since") or None, until_iso=args.get("until") or None, include_synthetic=bool(args.get("include_synthetic", False)), model_filter=args.get("model") or None, channel_filter=args.get("channel") or None, task_type_filter=args.get("task_type") or None, agy_source=_s(args, "source", "all").lower() or "all")
    return _json_resp(rep) if _s(args, "format", "summary").lower() == "json" else (usage_report.render_usage_terminal(rep, show_cost=bool(args.get("show_cost", False))), False)

def _resolve_keepwarm_local_llm_target(cfg: Dict[str, Any], pr: Any, *, write_cache: bool = True) -> Tuple[str, Optional[str]]:
    key_env = str(cfg.get("local_llm_api_key_env") or "").strip() or None
    exp_url = str(cfg.get("local_llm_url") or "").strip().rstrip("/")
    if exp_url:
        return exp_url, key_env
    if sys.platform == "darwin" and hasattr(pr, "detect_host_capability_profile"):
        with contextlib.suppress(Exception):
            prof = pr.detect_host_capability_profile(cfg=cfg, write_cache=write_cache)
            if isinstance(prof, dict):
                cand = str(prof.get("local_llm_url") or "").strip().rstrip("/")
                if cand:
                    return cand, key_env
    return pr.DEFAULT_LOCAL_LLM_URL, key_env

def maybe_refresh_local_llm_health_async(ctx=None, *, force: bool = False, stale_after_s: float = 150.0, ttl_s: float = 180.0) -> bool:
    """Trigger non-blocking background local LLM health probe on startup or when cache is older than 150s."""
    global _LOCAL_HEALTH_INFLIGHT
    with _LOCAL_HEALTH_LOCK:
        if _LOCAL_HEALTH_INFLIGHT:
            return False
    try:
        with _scoped_ctx_env(ctx):
            from _bridge_util import load_guard_config_file
            import pool_router
            cfg = load_guard_config_file()
            if cfg.get("local_llm_auto") is False:
                return False
            llm_url, key_env = _resolve_keepwarm_local_llm_target(cfg, pool_router, write_cache=True)
            eff_ttl = float(cfg.get("local_llm_health_ttl_s") or ttl_s or 180.0)
            if not force:
                _, info = pool_router.probe_local_llm_cached(llm_url=llm_url, ttl_s=float(stale_after_s), allow_live_probe=False, api_key_env=key_env)
                if isinstance(info, dict) and info.get("cached") and float(info.get("age_s") or 0.0) <= float(stale_after_s):
                    return False
            snap_keys = ["AGY_BRIDGE_LOCAL_HEALTH_CACHE", "HOME", "AGY_BRIDGE_ROOT", "AGY_GEMINI_BRIDGE_ROOT", "OMLX_API_KEY"]
            if key_env:
                snap_keys.append(key_env)
            env_snap = {k: os.environ[k] for k in snap_keys if os.environ.get(k)}
    except Exception:
        return False
    with _LOCAL_HEALTH_LOCK:
        if _LOCAL_HEALTH_INFLIGHT:
            return False
        _LOCAL_HEALTH_INFLIGHT = True
    ctx_env = {**env_snap, **(ctx.get("env") if isinstance(ctx, dict) and isinstance(ctx.get("env"), dict) else {})}
    ctx_snap = {**(dict(ctx) if isinstance(ctx, dict) else {}), "env": ctx_env}
    def _probe_bg():
        global _LOCAL_HEALTH_INFLIGHT
        try:
            with contextlib.suppress(Exception), _scoped_ctx_env(ctx_snap):
                import pool_router
                pool_router.probe_local_llm_cached(llm_url=llm_url, ttl_s=eff_ttl, allow_live_probe=True, probe_timeout_s=0.5, force_probe=True, api_key_env=key_env)
        finally:
            with _LOCAL_HEALTH_LOCK:
                _LOCAL_HEALTH_INFLIGHT = False
                _HEALTH_PROBE_THREADS.discard(threading.current_thread())
    t = threading.Thread(target=_probe_bg, daemon=True, name="agy-local-llm-health")
    with _LOCAL_HEALTH_LOCK:
        _HEALTH_PROBE_THREADS.add(t)
    t.start()
    return True

def _start_local_llm_health_keepwarm(stop_event: threading.Event, interval_s: float = 120.0, *, ctx: Optional[Dict[str, Any]] = None) -> Optional[threading.Thread]:
    """Start daemon thread periodically refreshing local_llm_health.json until stop_event is set."""
    if os.environ.get("AGY_BRIDGE_DISABLE_HEALTH_KEEPWARM", "").strip().lower() in ("1", "true", "on", "yes"):
        return None
    eff_interval = max(0.01, float(interval_s))
    env_snap = {k: os.environ[k] for k in ("AGY_BRIDGE_LOCAL_HEALTH_CACHE", "HOME", "AGY_BRIDGE_ROOT", "AGY_GEMINI_BRIDGE_ROOT", "OMLX_API_KEY") if os.environ.get(k)}
    ctx_env = {**env_snap, **(ctx.get("env") if isinstance(ctx, dict) and isinstance(ctx.get("env"), dict) else {})}
    ctx_snap = {**(dict(ctx) if isinstance(ctx, dict) else {}), "env": ctx_env}

    def _keepwarm_loop() -> None:
        while not stop_event.wait(eff_interval):
            with contextlib.suppress(Exception), _scoped_ctx_env(ctx_snap):
                from _bridge_util import load_guard_config_file
                import pool_router
                cfg = load_guard_config_file()
                if cfg.get("local_llm_auto") is False:
                    continue
                llm_url, key_env = _resolve_keepwarm_local_llm_target(cfg, pool_router, write_cache=True)
                eff_ttl = float(cfg.get("local_llm_health_ttl_s") or 180.0)
                pool_router.probe_local_llm_cached(llm_url=llm_url, ttl_s=eff_ttl, allow_live_probe=True, probe_timeout_s=0.5, force_probe=True, api_key_env=key_env)

    t = threading.Thread(target=_keepwarm_loop, daemon=True, name="agy-local-llm-health-keepwarm")
    t.start()
    return t

def _ensure_local_llm_health_keepwarm(ctx: Optional[Dict[str, Any]] = None, interval_s: float = 120.0) -> Optional[threading.Thread]:
    global _KEEPWARM_STOP, _KEEPWARM_THREAD
    with _KEEPWARM_LOCK:
        if _KEEPWARM_THREAD is not None and _KEEPWARM_THREAD.is_alive():
            return _KEEPWARM_THREAD
        ev = threading.Event()
        if (t := _start_local_llm_health_keepwarm(ev, interval_s=interval_s, ctx=ctx)) is not None:
            _KEEPWARM_STOP, _KEEPWARM_THREAD = ev, t
        return t

def _get_bg_digest_executor():
    global _BG_DIGEST_EXEC
    with _INFLIGHT_LOCK:
        if _BG_DIGEST_EXEC is None:
            import concurrent.futures
            _BG_DIGEST_EXEC = concurrent.futures.ThreadPoolExecutor(max_workers=3, thread_name_prefix="agy-m2-digest")
        return _BG_DIGEST_EXEC

def _extract_per_file_digest_section(full_md: str, rel_path: str) -> str:
    txt = str(full_md or "").strip()
    if not txt:
        return txt
    bn, lines = Path(rel_path).name, txt.splitlines()
    hdr_re, cap, lvl = re.compile(r"^\s*(#{1,4})\s+(.+?)\s*$"), [], None
    for ln in lines:
        if m := hdr_re.match(ln):
            cur_lvl, title = len(m.group(1)), m.group(2).strip()
            if lvl is None:
                if rel_path in title or (bn and bn in title):
                    lvl = cur_lvl
                    cap.append(ln)
            elif cur_lvl <= lvl:
                break
            else:
                cap.append(ln)
        elif lvl is not None:
            cap.append(ln)
    sec = "\n".join(cap).strip()
    return f"# Result: {rel_path}\n{sec}" if (sec and len(sec.splitlines()) >= 2) else txt

def _ensure_per_file_digest_entries(pool_router, b_root, key, rel_p, txt, rels, fhashes, rcid, schema_ver, meta, *, per_file=False, refresh=False):
    idx_paths = {}
    if len(rels) > 1 and (per_file or len(rels) <= 4):
        for rp in rels:
            if sha := fhashes.get(rp):
                sf_key = pool_router.compute_digest_key({rp: sha}, schema_ver=schema_ver)
                sf_rel = f"04_SNAPSHOTS/digests/{sf_key[:16]}.md"
                idx_paths[rp] = sf_rel
                if refresh or pool_router.read_file_digest(sf_key, root=b_root) is None:
                    pool_router.write_file_digest(sf_key, _extract_per_file_digest_section(txt, rp), meta={**meta, "files": [rp], "file_hashes": {rp: sha}, "schema_ver": schema_ver, "parent_digest_key": key}, root=b_root)
    elif len(rels) == 1:
        idx_paths[rels[0]] = rel_p
    if rcid and rels:
        pool_router.update_swarm_digest_index(rcid, rels, idx_paths or rel_p, root=b_root, file_hashes=fhashes)
    return idx_paths

def _persist_digest_artifacts(pool_router, b_root, key, rel_p, txt, rels, fhashes, rcid, schema_ver, meta, *, per_file=False, refresh=False):
    full_meta = {**meta, "files": rels, **({"file_hashes": fhashes} if fhashes else {}), "schema_ver": schema_ver}
    if not (md_p := pool_router.write_file_digest(key, txt, meta=full_meta, root=b_root)):
        return None, {}
    return md_p, _ensure_per_file_digest_entries(pool_router, b_root, key, rel_p, txt, rels, fhashes, rcid, schema_ver, meta, per_file=per_file, refresh=refresh)

def _should_skip_speculative_web_digest(b_root: Path) -> bool:
    """Gate speculative background Web digests behind the persistent Web circuit breaker and half-open tunnel probe."""
    try:
        import web_relay
        brk = web_relay.check_web_circuit_breaker(b_root)
    except Exception:
        return False
    if brk.get("open"):
        return True
    if brk.get("expired") and str(brk.get("reason") or "").startswith("chrome_network_error"):
        try:
            probe = web_relay.probe_gemini_proxy_reachability(timeout_s=2.5)
        except Exception:
            return True
        if not (isinstance(probe, dict) and probe.get("ok")):
            p_reason = str((probe.get("reason") if isinstance(probe, dict) else "") or "tunnel_probe_failed")
            ttl_def = float(getattr(web_relay, "DEFAULT_CHROME_NETWORK_BREAKER_TTL_S", 150.0) or 150.0)
            with contextlib.suppress(Exception):
                web_relay.trip_web_circuit_breaker(b_root, reason=f"chrome_network_error:{p_reason}", detail=p_reason, ttl_s=ttl_def)
            return True
        with contextlib.suppress(Exception):
            cur_brk = web_relay.check_web_circuit_breaker(b_root)
            if not cur_brk.get("open"):
                web_relay.reset_web_circuit_breaker(b_root)
    return False

def _dispatch_bg_digest(pool_router, b_root, proj, rels, key, rel_p, rcid, schema_ver, params, ctx, fhashes=None):
    abs_p, src = str(b_root / rel_p), _s(params, "source")
    prefer_local, per_file, hashes = bool(params.get("prefer_local_llm", True)), bool(params.get("per_file", False)), dict(fhashes or {})
    claimed, reason = pool_router.claim_bg_digest_slot(key)
    if not claimed:
        is_dup = reason == "deduplicated"
        return {"ok": True, "queued": is_dup, "deduplicated": is_dup, "cached": False, "digest_key": key, "key": key, "digest_path": abs_p, "rel_path": rel_p, **({"reason": reason} if not is_dup else {})}
    def _bg_job():
        try:
            with _scoped_ctx_env(ctx):
                from _bridge_util import load_guard_config_file
                cfg = load_guard_config_file()
                raw_mt = params.get("m2_max_bg_web_tabs")
                cfg_mt = cfg.get("m2_max_bg_web_tabs")
                max_tabs = int(raw_mt if raw_mt is not None else (cfg_mt if cfg_mt is not None else pool_router.DEFAULT_M2_MAX_BG_WEB_TABS))
                wrote_local = False
                if prefer_local and len(rels) == 1:
                    rp0 = rels[0]
                    fp = Path(rp0) if Path(rp0).is_absolute() else ((Path(proj) / rp0) if proj else Path(rp0))
                    if fp.is_file():
                        raw_txt = fp.read_text(encoding="utf-8", errors="replace")
                        if (raw_txt.count("\n") + 1) <= 2500 or len(raw_txt) <= 24576:
                            ep = str(cfg.get("local_llm_url") or "").strip() or None
                            t0 = time.monotonic()
                            loc_md = pool_router.generate_local_4b_digest(rp0, raw_txt, endpoint=ep, timeout_s=float(params.get("timeout_seconds") or 45.0), model=_s(params, "model") or None, cfg=cfg)
                            if loc_md:
                                md_p, _ = _persist_digest_artifacts(pool_router, b_root, key, rel_p, loc_md, rels, hashes, rcid, schema_ver, {"tier": "tier1_4b", "channel": "local-llm", "source": src or "m2_hook"}, per_file=per_file, refresh=True)
                                wrote_local = bool(md_p)
                                with contextlib.suppress(Exception):
                                    import analytics
                                    ex = raw_txt[:24576]
                                    cm = _resolve_caller_meta(ctx)
                                    agy_sid = rcid or cm.get("conversation_id") or cm.get("root_session_hash") or ""
                                    art_sha = hashes.get(rp0) or hashlib.sha256(raw_txt.encode("utf-8", errors="replace")).hexdigest()
                                    is_sc = src.lower().startswith("swarm_sidecar")
                                    eff_cts = None if is_sc else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                                    _call_supported(
                                        analytics.record_event,
                                        {
                                            "bridge_root": b_root, "event_type": "collect",
                                            "task_id": f"m2_{key[:12]}_{int(time.time() * 1000)}",
                                            "task_type": "digest", "repo_name": Path(proj).name if proj else "",
                                            "channel": "local-llm",
                                            "web_model": str(cfg.get("local_llm_model") or pool_router.DEFAULT_LOCAL_LLM_MODEL),
                                            "thinking_level": "Low",
                                            "raw_input_bytes": len(ex.encode("utf-8", errors="replace")),
                                            "raw_input_tokens_est": analytics.estimate_tokens(ex),
                                            "condensed_result_bytes": len(loc_md.encode("utf-8", errors="replace")),
                                            "condensed_result_tokens_est": analytics.estimate_tokens(loc_md),
                                            "latency_s": max(0.0, time.monotonic() - t0), "status": "ok", "pool": "local-llm",
                                            "caller_kind": "swarm_predigest", "digest_cache_hit": False, "via_uds_cli": True,
                                        },
                                        {
                                            k: v for k, v in (
                                                ("source", src or "m2_hook"),
                                                ("agy_session_id", agy_sid or None),
                                                ("root_session_hash", cm.get("root_session_hash")),
                                                ("artifact_content_sha256", art_sha),
                                                ("consumed_by_agy", False if is_sc else True),
                                                ("consumed_ts_utc", eff_cts),
                                            ) if v is not None
                                        },
                                    )
                    if wrote_local:
                        return
                if not wrote_local:
                    if _should_skip_speculative_web_digest(b_root):
                        return
                if (not wrote_local) and pool_router.try_acquire_bg_web_tab(max_tabs=max_tabs):
                    try:
                        txt, err = _handle_run_tool({**params, "files": rels, "project": proj or None, "prompt": params.get("prompt") or "Produce a concise <=2.5KB structural file digest (public symbols + line spans, invariants, cross-module calls, traps).", "compact": True, "background": False}, ctx=ctx)
                        if not err and txt:
                            _persist_digest_artifacts(pool_router, b_root, key, rel_p, txt, rels, hashes, rcid, schema_ver, {"tier": "tier2_web", "source": src or "m2_hook"}, per_file=per_file, refresh=True)
                    finally:
                        pool_router.release_bg_web_tab()
        except Exception as exc:  # SAFETY: background M2 digest is best-effort and fails open
            _ = exc
        finally:
            pool_router.release_bg_digest_slot(key)
    try:
        _get_bg_digest_executor().submit(_bg_job)
    except Exception as exc:
        pool_router.release_bg_digest_slot(key)
        return {"ok": False, "queued": False, "deduplicated": False, "cached": False, "digest_key": key, "key": key, "digest_path": abs_p, "rel_path": rel_p, "error": str(exc)}
    return {"ok": True, "queued": True, "deduplicated": False, "cached": False, "digest_key": key, "key": key, "digest_path": abs_p, "rel_path": rel_p}

def _handle_uds_op(op, params, ctx):
    if op == "bridge_jobs":
        txt, err = _handle_jobs_tool(params, ctx=ctx)
        return {"ok": not err, "text": txt}
    if op == "bridge_ask":
        pa = dict(params)
        if not pa.get("project") and ctx.get("cwd") and (pa.get("files") or pa.get("diff")):
            pa["project"] = str(ctx["cwd"])
        if st := str(pa.pop("stdin_text", "") or ctx.get("stdin_text") or "").strip():
            pa["prompt"] = f"{pr}\n\n```text\n{st}\n```" if (pr := _s(pa, "prompt")) else st
        pa.setdefault("compact", True)
        txt, err = _handle_run_tool(pa, ctx=ctx)
        return {"ok": not err, "text": txt}
    if op == "bridge_digest":
        import pool_router
        with _scoped_ctx_env(ctx):
            b_root = resolve_bridge_root(None)
        proj, rf = _s(params, "project") or _s(ctx, "cwd"), params.get("files")
        rels = [x.strip() for x in rf.split(",") if x.strip()] if isinstance(rf, str) else [str(x).strip() for x in (rf or ()) if str(x).strip()]
        fhashes = {str(k).strip(): str(v).strip().lower() for k, v in (params.get("file_hashes") or ctx.get("file_hashes") or {}).items() if str(k).strip() and str(v).strip()}
        if proj:
            for r in rels:
                if r not in fhashes and (fp := Path(proj) / r).is_file():
                    fhashes[r] = hashlib.sha256(fp.read_bytes()).hexdigest()
        schema_ver, per_file = _s(params, "schema_ver", "v1"), bool(params.get("per_file", False))
        key, rcid = pool_router.compute_digest_key(fhashes or {r: "" for r in rels}, schema_ver=schema_ver), _resolve_caller_meta(ctx).get("root_conversation_id") or ""
        rel_p, refresh = f"04_SNAPSHOTS/digests/{key[:16]}.md", bool(params.get("refresh") or params.get("no_cache"))
        hit = None if refresh else pool_router.read_file_digest(key, root=b_root)
        if hit and str((hit.get("meta") or {}).get("tier") or "") == "tier0_ast_sync":
            hit = None
        if hit:
            _ensure_per_file_digest_entries(pool_router, b_root, key, hit["rel_path"], hit["content"], rels, fhashes, rcid, schema_ver, dict(hit.get("meta") or {}), per_file=per_file, refresh=False)
            if bool(params.get("background", False)):
                return {"ok": True, "queued": False, "deduplicated": False, "cached": True, "digest_key": key, "digest_cache_hit": True, "coalesced_waiter": False, **{k: hit[k] for k in ("key", "digest_path", "rel_path", "content", "meta")}}
            return {"ok": True, "digest_cache_hit": True, "coalesced_waiter": False, **{k: hit[k] for k in ("key", "digest_path", "rel_path", "content", "meta")}}
        if bool(params.get("background", False)):
            return _dispatch_bg_digest(pool_router, b_root, proj, rels, key, rel_p, rcid, schema_ver, params, ctx, fhashes=fhashes)
        def _build():
            txt, err = _handle_run_tool({**params, "files": rels, "project": proj or None, "prompt": params.get("prompt") or "Produce a concise <=2.5KB structural file digest (public symbols + line spans, invariants, cross-module calls, traps).", "compact": True, "background": False}, ctx=ctx)
            if err:
                return {"ok": False, "error": txt}
            md_p, idx_paths = _persist_digest_artifacts(pool_router, b_root, key, rel_p, txt, rels, fhashes, rcid, schema_ver, {}, per_file=per_file, refresh=refresh)
            return {"ok": True, "digest_cache_hit": False, "key": key, "digest_path": str(md_p) if md_p else None, "rel_path": rel_p, "content": txt, **({"per_file_digests": idx_paths} if idx_paths else {})}
        res, waited = _run_single_flight(f"digest:{key}", float(params.get("timeout_seconds") or 180.0), _build)
        if waited and (hit2 := pool_router.read_file_digest(key, root=b_root)):
            return {"ok": True, "digest_cache_hit": True, "coalesced_waiter": True, **{k: hit2[k] for k in ("key", "digest_path", "rel_path", "content", "meta")}}
        return {**res, "coalesced_waiter": waited} if isinstance(res, dict) else {"ok": False, "error": "digest_failed"}
    if op == "bridge_fanout":
        rows = [json.loads(t) if t.strip().startswith("{") else {"ok": not e, "text": t} for sp in (params.get("specs") if isinstance(params.get("specs"), list) else ()) if isinstance(sp, dict) for t, e in [_handle_run_tool({**sp, "background": True}, ctx=ctx)]]
        return {"ok": bool(rows), "job_ids": [r["job_id"] for r in rows if r.get("job_id")], "jobs": rows}
    return {"ok": False, "error": f"Unknown UDS op: {op}"}

_TOOL_HANDLERS = {"autopilot": _handle_autopilot_tool, "run": _handle_run_tool, "jobs": _handle_jobs_tool, "usage": _handle_usage_tool}
_STATIC_RPC = {"ping": {}, "tools/list": {"tools": TOOL_DEFINITIONS}, "resources/list": {"resources": []}, "resources/templates/list": {"resourceTemplates": []}, "prompts/list": {"prompts": []}}
_UDS_METHODS = frozenset({"bridge_ask", "bridge_digest", "bridge_jobs", "bridge_fanout"})
_rpc_err = lambda rid, code, msg: {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": msg}}

def handle_jsonrpc_message(msg: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(msg, dict):
        return _rpc_err(None, -32600, "Invalid Request: expected JSON object")
    if "id" not in msg:
        return None
    rid, method = msg.get("id"), msg.get("method")
    if not isinstance(method, str) or not method:
        return _rpc_err(rid, -32600, "Invalid Request: missing method")
    if not isinstance(params := ({} if msg.get("params") is None else msg.get("params")), dict):
        return _rpc_err(rid, -32602, "Invalid params: expected object")
    if method == "initialize":
        req = _s(params, "protocolVersion")
        return {"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": req if req in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION, "capabilities": {"tools": {}}, "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION}}}
    if method in _STATIC_RPC:
        return {"jsonrpc": "2.0", "id": rid, "result": _STATIC_RPC[method]}
    if (method.startswith("uds/") and method[4:] in _UDS_METHODS) or method in _UDS_METHODS:
        with _isolate_stdout():
            return {"jsonrpc": "2.0", "id": rid, "result": _handle_uds_op(method[4:] if method.startswith("uds/") else method, params, getattr(_DISPATCH_CTX, "current", None) or {})}
    if method != "tools/call":
        return _rpc_err(rid, -32601, f"Method not found: {method}")
    if (handler := _TOOL_HANDLERS.get(name := _s(params, "name"))) is None:
        vtools = [str(t.get("name") or "") for t in TOOL_DEFINITIONS if t.get("name")]
        short = next((name[len(p):] for p in ("mcp_agy-gemini-bridge_bridge_", "bridge_") if name.startswith(p)), name)
        close = difflib.get_close_matches(short, vtools, n=1, cutoff=0.4) or (difflib.get_close_matches(name, vtools, n=1, cutoff=0.4) if short != name else [])
        return _rpc_err(rid, -32602, f"Unknown tool: {name}.{f' Did you mean {close[0]!r}?' if close else ''} Hint: Available tools: {', '.join(vtools)}")
    ra = params.get("arguments")
    if ra is None or isinstance(ra, dict):
        targs = ra or {}
    elif isinstance(ra, str) and ra.strip().startswith("{"):
        try:
            if not isinstance(targs := json.loads(ra), dict):
                raise ValueError("must be JSON object")
        except Exception as exc:
            return _rpc_err(rid, -32602, f"Invalid arguments JSON: {exc}")
    else:
        return _rpc_err(rid, -32602, f"Invalid params: arguments for '{name}' must be an object")
    try:
        ctx = getattr(_DISPATCH_CTX, "current", None) or {}
        use_ctx = name in ("autopilot", "usage")
        with (_scoped_ctx_env(ctx) if use_ctx else contextlib.nullcontext()), _isolate_stdout():
            text, is_err = handler(targs, ctx=ctx) if name in ("run", "jobs") else handler(targs)
        return {"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": _fmt_err(str(text)) if is_err else str(text)}], "isError": bool(is_err)}}
    except BaseException as exc:
        return {"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": _fmt_err(f"Tool error ({type(exc).__name__}): {exc}")}], "isError": True}}

def dispatch_rpc_request(msg: Any, context: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    _ensure_local_llm_health_keepwarm(ctx=context)
    prev, _DISPATCH_CTX.current = getattr(_DISPATCH_CTX, "current", None), dict(context) if isinstance(context, dict) else {}
    try:
        return handle_jsonrpc_message(msg)
    finally:
        _DISPATCH_CTX.current = prev

def _read_next_frame(stream):
    while (line := stream.readline()):
        if not (s := line.strip()):
            continue
        if s.lower().startswith(b"content-length:"):
            try:
                cl = int(s.split(b":", 1)[1].strip())
            except ValueError:
                return (b"{}", True)
            if cl < 0 or cl > MAX_FRAME_BYTES:
                return None
            while (hdr := stream.readline()) and hdr not in (b"\r\n", b"\n"):
                pass
            return (body, True) if (body := stream.read(cl)) else None
        return (s, False)

def _write_frame(stream, payload, use_cl):
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    stream.write((f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw) if use_cl else (raw + b"\n"))
    stream.flush()

def shutdown_gemini_app_workers(timeout_s: float = 5.0) -> Dict[str, Any]:
    """Signal live gemini-app workers to cancel pre-submit and join tracked workers/health threads until deadline."""
    try:
        budget = float(timeout_s)
    except (TypeError, ValueError):
        budget = 5.0
    dl = time.monotonic() + max(0.0, budget if math.isfinite(budget) else 5.0)
    with _GA_LOCK:
        entries = list(_GA_LIVE_JOBS.items())
        threads = list(_GA_THREADS.values())
    for _jid, entry in entries:
        if isinstance(entry, dict) and entry.get("cancel_event") is not None:
            with contextlib.suppress(Exception):
                entry["cancel_event"].set()
    global _KEEPWARM_STOP, _KEEPWARM_THREAD
    with _KEEPWARM_LOCK:
        kw_stop, kw_thread = _KEEPWARM_STOP, _KEEPWARM_THREAD
        _KEEPWARM_STOP = None
    if kw_stop is not None:
        kw_stop.set()
    all_threads = list(threads)
    if kw_thread is not None:
        all_threads.append(kw_thread)
    with _LOCAL_HEALTH_LOCK:
        health_threads = list(_HEALTH_PROBE_THREADS)
    for t in all_threads + health_threads:
        if t is threading.current_thread():
            continue
        rem = dl - time.monotonic()
        if rem <= 0.0:
            break
        with contextlib.suppress(Exception):
            t.join(timeout=rem)
    with _GA_LOCK:
        final_ga_threads = list(_GA_THREADS.values())
    with _LOCAL_HEALTH_LOCK:
        final_hp_threads = list(_HEALTH_PROBE_THREADS)
    with _KEEPWARM_LOCK:
        final_kw_thread = _KEEPWARM_THREAD
    ga_set = list(dict.fromkeys(t for t in threads + final_ga_threads if t is not None))
    alive_ga = sum(1 for t in ga_set if t.is_alive())
    all_tracked = [t for t in dict.fromkeys(t for t in all_threads + health_threads + final_ga_threads + final_hp_threads + ([final_kw_thread] if final_kw_thread is not None else []) if t is not None and t is not threading.current_thread()) if t.is_alive()]
    return {"ok": not all_tracked, "active_workers": alive_ga}


def _ga_atexit_drain() -> None:
    with contextlib.suppress(Exception):
        with _GA_LOCK:
            has_live = any(isinstance(e, dict) and not e.get("done", True) for e in _GA_LIVE_JOBS.values()) or any(t.is_alive() for t in _GA_THREADS.values())
        if has_live:
            shutdown_gemini_app_workers(timeout_s=10.0)


atexit.register(_ga_atexit_drain)


def serve_stdio(in_stream: Optional[BinaryIO] = None, out_stream: Optional[BinaryIO] = None) -> int:
    maybe_refresh_local_llm_health_async(force=True)
    stop_kw = threading.Event()
    kw_thread = _start_local_llm_health_keepwarm(stop_kw)
    inp, out = in_stream or sys.stdin.buffer, out_stream or sys.stdout.buffer
    try:
        while (frame := _read_next_frame(inp)) is not None:
            try:
                msg = json.loads(frame[0].decode("utf-8"))
            except Exception:
                _write_frame(out, _rpc_err(None, -32700, "Parse error"), frame[1])
                continue
            if (reply := handle_jsonrpc_message(msg)) is not None:
                _write_frame(out, reply, frame[1])
        return 0
    finally:
        stop_kw.set()
        if kw_thread is not None:
            kw_thread.join(timeout=0.5)
        shutdown_gemini_app_workers(timeout_s=2.0)

if __name__ == "__main__":
    raise SystemExit(serve_stdio())
