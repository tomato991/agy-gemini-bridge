#!/usr/bin/env python3
"""Cross-platform (macOS/Linux) AGY <-> Gemini relay & token-reduction bridge."""
from __future__ import annotations

import contextlib, functools, importlib, json, os, re, shutil, subprocess, sys, threading, time
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path

TYPE_CHECKING = False
if TYPE_CHECKING:
    import argparse
    from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple, Union

if (_THIS_DIR := str(Path(__file__).resolve().parent)) not in sys.path:
    sys.path.insert(0, _THIS_DIR)

from _bridge_util import (_atomic_write_json, _atomic_write_text, _loopback_opener, _playwright_available, _run_git, _utc_now_iso, _validate_task_id as _util_validate_task_id, allocate_waterfill_budgets, fcntl, gc_bridge_storage, load_guard_config_file, load_guard_config_normalized, normalize_browser_policy as _util_norm_bp, probe_chrome_devtools_fast, resolve_bridge_root as _util_resolve_bridge_root, resolve_path_safe, trim_text_at_line_boundary, uuid4_hex)

_LAZY_MODS = frozenset("autopilot brain_handoff dx_ops github_mcp guard_ops pool_router prompt_presets relay_daemon usage_report web_relay".split())
_LAZY_SAN = frozenset("SnapshotResult build_clean_snapshot compact_tool_stdout is_binary_bytes is_excluded_rel_path parse_file_specs redact_text".split())
_OPTIONAL_MODS = frozenset(("pool_router", "prompt_presets", "dx_ops"))

def __getattr__(name: str) -> Any:
    if name in _LAZY_SAN:
        globals()[name] = val = getattr(importlib.import_module("sanitizer"), name)
        return val
    if name in _LAZY_MODS:
        try:
            mod = importlib.import_module(name)
        except ImportError:
            if name in _OPTIONAL_MODS:
                globals()[name] = None
                return None
            raise
        globals()[name] = mod
        return mod
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

_mod = lambda name: globals()[name] if name in globals() else __getattr__(name)

BRIDGE_VERSION = "3.5.0"
SNAPSHOT_EXCLUDED_DIRS = frozenset(".git .cache .local .conda .cargo .npm .rustup .gradle .m2 target __pycache__ .pytest_cache .mypy_cache .ruff_cache node_modules .venv venv build dist bridge_work telemetry".split())
_BROAD_UNSCOPED_ROOT_PATHS = ("/tmp", "/var", "/var/tmp", "/usr", "/opt", "/etc", "/proc", "/sys", "/dev", "/home")
SNAPSHOT_EXCLUDED_FILE_NAMES = frozenset(("relay.log", "relay.start.lock"))
SNAPSHOT_EXCLUDED_FILE_GLOBS = ("*.bak", "*.bak*", "*.pyc", "*.pyo")
DEFAULT_BRIDGE_ROOT = Path("~/.local/share/agy-gemini-bridge/bridge_work")
DEFAULT_MOUNT_DIR = Path("~/.local/share/agy-gemini-bridge/mnt")
DEFAULT_REMOTE, DEFAULT_CDP_PORT, DEFAULT_CDP_URL = "gdrive:AGY_GEMINI_BRIDGE", 9222, "http://127.0.0.1:9222"
DEFAULT_LLM_URL, DEFAULT_LLM_MODEL = "http://127.0.0.1:11435/v1/chat/completions", "Qwen3.5-4B-RLVR-v3.2.2-Soup-Q4_K_M"
DEFAULT_GEMINI_APP_URL = "https://gemini.google.com/app"
DEFAULT_WAIT_ALLOW_SECONDS, MIN_WAIT_ALLOW_SECONDS, MAX_WAIT_ALLOW_SECONDS = 60.0, 1.0, 300.0
DEFAULT_UPLOAD_TIMEOUT_SECONDS, MIN_UPLOAD_TIMEOUT_SECONDS, MAX_UPLOAD_TIMEOUT_SECONDS = 30.0, 5.0, 180.0
MAX_INLINE_FALLBACK_BYTES, DEFAULT_INLINE_TRANSPORT_BYTES = 32768, int(os.environ.get("AGY_BRIDGE_INLINE_BYTES", "49152") or 49152)
INLINE_PASTE_MAX_UTF16_CHARS, INLINE_PASTE_MAX_UTF8_BYTES = 85000, 96 * 1024
DEFAULT_HYBRID_SMALL_FILE_BYTES, MAX_LOCAL_LLM_PROMPT_CHARS = 16384, 10000
GOOGLE_DOC_MIME = "application/vnd.google-apps.document"
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_HOST_ABS_PATH_RE = re.compile(r"(?:(?:/home|/Users|/tmp|/var|/opt|/etc|/root|/public)/[^\s`'\")\]>}]+|[A-Za-z]:\\[^\s`'\")\]>}]+)")
_LOCK_STATE = threading.local()
TASK_TYPES = ("research", "architecture", "blind-audit", "data-analysis", "design-canvas", "content-draft", "scheduled-digest")
BUS_DIRS = ("00_STATE", "01_INBOX", "02_OUTBOX", "03_ARCHIVE", "04_SNAPSHOTS", "05_SCHEDULED", "06_GEM_SLOTS")
GEM_DYNAMIC_SLOT_FILES = ("02_ACTIVE_TASK.txt", "03_CODE_SNAPSHOT.txt", "04_LATEST_DIFF.txt", "05_CONTEXT_EXTRA.txt")
GEM_SLOT_FILES = ("01_PROTOCOL.txt",) + GEM_DYNAMIC_SLOT_FILES
GEM_IDLE_PLACEHOLDERS = {"02_ACTIVE_TASK.txt": "(idle - no active task packed; run `agy-bridge pack`)\n", "03_CODE_SNAPSHOT.txt": "(idle - no active code snapshot packed)\n", "04_LATEST_DIFF.txt": "(no diff requested)\n", "05_CONTEXT_EXTRA.txt": "(idle - no extra context attached)\n"}

PROTOCOL_MD = """# AGY <-> Gemini Bridge Protocol (v3.5.0)

7-folder relay bus: `00_STATE/{PROTOCOL.md,LEASE.json,MANIFEST.json}`, `01_INBOX/<id>.md`, `02_OUTBOX/<id>.result.md`, `03_ARCHIVE/<id>/`, `04_SNAPSHOTS/<repo>/`, `05_SCHEDULED/`, `06_GEM_SLOTS/*`.
1. Read: Gems bound to `06_GEM_SLOTS/*` or `@Google Drive` reading `01_INBOX/` and `04_SNAPSHOTS/` see in-place updates.
2. Write: Begin response with `# Result: <taskId>` for `pull-doc` Export to Docs or `submit --clipboard`.
3. Lease: `pack` -> `gemini` -> `collect`/`pull-doc --collect` -> `03_ARCHIVE/` + `MANIFEST.json` + `idle`.
4. Security: Never upload `.env`, private keys, ADC JSON, rclone configs, or raw tokens.
"""

SCHEDULED_TEMPLATES_MD = """# Gemini Scheduled Actions Templates (`gemini.google.com/scheduled`)

Copy into https://gemini.google.com/scheduled and submit output via `agy-bridge submit --task-id <id> --file -`.

- **Template 1 (Daily 08:30)**: Summarize past 24h in open-weights LLMs/RLVR/quantization, local inference (llama.cpp/vLLM/SGLang), and coding agents/MCP with versions, deltas, and <=5 local 4B-14B takeaways.
- **Template 2 (Weekly Mon 09:00)**: Audit `04_SNAPSHOTS/` + `LATEST_DIFF.patch` for boundary bugs, races, leaks, contracts, and secrets; output P0-P2 findings, patch plan, and VERIFY tests.
- **Template 3 (Daily 18:00)**: Review `01_INBOX/` logs/benchmarks; report regressions, flaky hotspots, and top-3 optimizations; mark missing baselines UNKNOWN.
"""

class BridgeError(RuntimeError):
    """Domain error raised by agy-bridge operations."""

class BridgeUploadError(BridgeError):
    """Attachment upload failure raised before prompt submission."""

class BridgeContextOverflowError(BridgeError):
    """Local LLM prompt exceeded the configured context window."""

def _is_local_llm_context_overflow(status_code: Optional[int], body: str = "") -> bool:
    if (pr := _mod("pool_router")) is not None and hasattr(pr, "is_local_llm_context_overflow"):
        return bool(pr.is_local_llm_context_overflow(status_code, body))
    try:
        st_ok = status_code is None or int(status_code) == 400
    except (TypeError, ValueError):
        return False
    if not st_ok:
        return False
    low = str(body or "").lower()
    return any(tok in low for tok in ("exceed_context_size", "context_length_exceeded", "maximum context length", "context size", "n_ctx"))

class BridgeTimeoutError(BridgeError):
    """Timeout failure optionally carrying partial generated Markdown and chat_url."""
    def __init__(self, message: str, *, partial_md: str = "", partial_chars: Optional[int] = None, chat_url: str = "", timeout_s: Optional[int] = None, task_id: str = "") -> None:
        super().__init__(message)
        self.partial_md, self.chat_url, self.task_id = str(partial_md or ""), str(chat_url or ""), str(task_id or "")
        self.partial_chars = int(partial_chars) if partial_chars is not None else len(self.partial_md)
        self.timeout_s = int(timeout_s) if timeout_s is not None else None

def _normalize_browser_policy(raw: Any) -> str:
    val = str(raw or "").strip().lower().replace("_", "-")
    if val in ("reuse", "no-surprise"):
        return "existing-only"
    return "warm-pool" if val == "warm" else (_util_norm_bp(val, default=val or "existing-first") if val in ("existing-only", "reuse-existing", "no-launch", "existing-first", "auto", "warm-pool", "warmpool", "") else val)

def _effective_no_launch_from_policy() -> bool:
    if os.environ.get("AGY_BRIDGE_NO_LAUNCH", "").strip().lower() in ("1", "true", "yes", "on"):
        return True
    if ep := os.environ.get("AGY_BRIDGE_BROWSER_POLICY", "").strip():
        return _normalize_browser_policy(ep) == "existing-only"
    return load_guard_config_normalized().get("browser_policy") == "existing-only" if load_guard_config_file() else False

def _read_json(path: Path, default: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if not path.is_file():
        return dict(default) if default is not None else {}
    if not isinstance(data := json.loads(path.read_text(encoding="utf-8")), dict):
        raise BridgeError(f"Expected JSON object in {path}")
    return data

def _guard_rclone_arg(value: str, label: str = "rclone argument") -> str:
    if not isinstance(value, str) or not value or value.startswith("-"):
        raise BridgeError(f"Invalid {label} {value!r}: must be non-empty and must not start with '-'")
    return value

def _validate_task_id(task_id: str) -> str:
    try:
        return _util_validate_task_id(task_id)
    except ValueError as exc:
        raise BridgeError(str(exc)) from exc

def _ensure_within(base: Path, target: Path) -> Path:
    try:
        resolve_path_safe(target, [base])
    except ValueError as exc:
        raise BridgeError(f"Path {target} escapes bridge directory {base}") from exc
    return target

@contextlib.contextmanager
def _bridge_state_lock(root: Path) -> Iterator[None]:
    """Acquire exclusive advisory fcntl.flock on 00_STATE/.bridge.lock (reentrant per thread)."""
    (sd := root / "00_STATE").mkdir(parents=True, exist_ok=True)
    lp = (sd / ".bridge.lock").resolve()
    if (active := getattr(_LOCK_STATE, "active_locks", None)) is None:
        active = _LOCK_STATE.active_locks = {}
    if (depth := active.get(lp, 0)) > 0:
        active[lp] = depth + 1
        try:
            yield
        finally:
            active[lp] = rem if (rem := active.get(lp, 1) - 1) > 0 else active.pop(lp, None) and 0
            rem <= 0 and active.pop(lp, None)
        return
    with open(lp, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        active[lp] = 1
        try:
            yield
        finally:
            active.pop(lp, None)
            with contextlib.suppress(OSError):
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

_env_synthetic_enabled = lambda: os.environ.get("AGY_BRIDGE_SYNTHETIC", "").strip().lower() in {"1", "true", "yes", "on"}
_effective_synthetic = lambda flag: bool(flag) or _env_synthetic_enabled()
resolve_bridge_root = lambda cli_root=None: _util_resolve_bridge_root(cli_root)
resolve_remote = lambda cli_remote=None: _guard_rclone_arg((cli_remote or os.environ.get("AGY_GEMINI_BRIDGE_REMOTE") or DEFAULT_REMOTE).strip().rstrip("/"), "remote")

def _has_configured_rclone_remote(remote: str) -> bool:
    if ":" not in remote:
        return False
    sec = f"[{remote.split(':', 1)[0].strip()}]"
    cands = [Path(v).expanduser() / sfx if sfx else Path(v).expanduser() for k, sfx in (("RCLONE_CONFIG", None), ("XDG_CONFIG_HOME", Path("rclone") / "rclone.conf")) if (v := os.environ.get(k, "").strip())]
    for c in (*cands, Path(os.path.expanduser("~")) / ".config" / "rclone" / "rclone.conf"):
        with contextlib.suppress(OSError):
            if c.is_file() and any(ln.strip() == sec for ln in c.read_text(encoding="utf-8", errors="replace").splitlines()):
                return True
    return False

def _has_explicit_remote(args: Optional[argparse.Namespace] = None) -> bool:
    return bool((args is not None and getattr(args, "remote", None)) or os.environ.get("AGY_GEMINI_BRIDGE_REMOTE", "").strip())

def _run_optional_sync(
    fn: Callable[[], Any],
    *,
    explicit_remote: bool,
    root: Optional[Path] = None,
    remote: Optional[str] = None,
    deferred_ops: Optional[Sequence[Dict[str, str]]] = None,
) -> Tuple[bool, Optional[str]]:
    try:
        fn()
        return True, None
    except BridgeError as exc:
        if explicit_remote:
            raise
        if root is not None and remote and deferred_ops:
            with contextlib.suppress(Exception):
                _enqueue_sync_job(root, remote, deferred_ops)
        return False, str(exc)

def _resolve_effective_sync(args: argparse.Namespace, remote: str, *, allow_fallback: bool = True) -> Tuple[bool, Optional[str]]:
    if bool(getattr(args, "no_sync", False)):
        return False, None
    exp_r = _has_explicit_remote(args)
    if bool(getattr(args, "async_sync", False)):
        return True, None
    if not shutil.which("rclone"):
        if exp_r or not allow_fallback:
            raise BridgeError("rclone binary not found in PATH (required when --remote or Drive commands are used; omit --remote or pass --no-sync for local-only mode)")
        return False, "rclone_not_installed"
    return (False, "rclone_remote_not_configured") if (not exp_r and allow_fallback and not _has_configured_rclone_remote(remote)) else (True, None)

def _bus_ctx(args: argparse.Namespace, *, allow_fallback: bool = True) -> Tuple[Path, str, bool, Optional[str]]:
    root, remote = resolve_bridge_root(getattr(args, "bridge_root", None)), resolve_remote(getattr(args, "remote", None))
    sync, skip_r = _resolve_effective_sync(args, remote, allow_fallback=allow_fallback)
    _ensure_local_dirs(root)
    return root, remote, sync, skip_r

_with_skip = lambda out, skip_r: ({**out, "sync_skipped_reason": skip_r} if skip_r else out)

def _with_sync_info(out: Dict[str, Any], skip_r: Optional[str], sync_warn: Optional[str] = None) -> Dict[str, Any]:
    res = _with_skip(out, skip_r)
    return {**res, "sync_warning": sync_warn, "rclone_sync_status": "warn_skipped_local_ok"} if sync_warn else res
_auto_title_from_prompt = lambda p, max_len=48: "Bridge Task" if not (c := " ".join(str(p or "").split())) else (c if len(c) <= max_len else c[: max_len - 3].rstrip() + "...")
_default_lease = lambda: {"version": BRIDGE_VERSION, "holder": "idle", "task_id": None, "task_type": None, "model": None, "thinking": None, "locked_at": None, "updated_at": _utc_now_iso(), "note": "Single-writer lease lock: idle | agy | gemini"}
_default_manifest = lambda: {"version": BRIDGE_VERSION, "updated_at": _utc_now_iso(), "total_tasks": 0, "completed_tasks": 0, "cumulative_estimated_saved_tokens": 0, "tasks": []}
_ensure_local_dirs = lambda root: [((root / d).mkdir(parents=True, exist_ok=True)) for d in BUS_DIRS]

def _run_rclone(args: Sequence[str], timeout: int = 120) -> subprocess.CompletedProcess:
    if not (rb := shutil.which("rclone")):
        raise BridgeError("rclone binary not found in PATH")
    try:
        return subprocess.run([rb, *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, env=os.environ.copy())
    except subprocess.TimeoutExpired as exc:
        raise BridgeError(f"rclone timed out after {timeout}s: {' '.join([rb, *args])}") from exc
    except OSError as exc:
        raise BridgeError(f"Failed to execute rclone: {exc}") from exc

def _rclone_op(subcmd: str, *rargs: str, allow_missing: bool = False, extra: Sequence[str] = (), timeout: int = 120) -> subprocess.CompletedProcess:
    [_guard_rclone_arg(v, f"{subcmd}_arg_{i}") for i, v in enumerate(rargs)]
    if (proc := _run_rclone([subcmd, *rargs, *extra], timeout=timeout)).returncode != 0:
        if allow_missing and any(t in (proc.stderr or "").lower() for t in ("not found", "doesn't exist", "directory not found")):
            return proc
        raise BridgeError(f"rclone {subcmd} {' -> '.join(rargs) if subcmd in ('copy', 'copyto') else rargs[0]} failed: {proc.stderr.strip()}")
    return proc

_rclone_mkdir = lambda rd: _rclone_op("mkdir", _guard_rclone_arg(rd, "remote_dir")) and None
_rclone_copy_dir = lambda src, dst: _rclone_op("copy", _guard_rclone_arg(str(src), "src_dir"), _guard_rclone_arg(dst, "dst_remote")) and None
_rclone_copyto = lambda src, dst: _rclone_op("copyto", _guard_rclone_arg(src, "src"), _guard_rclone_arg(dst, "dst")) and None

def _rclone_sync(sync: bool, remote: str, *, mkdirs: Sequence[str] = (), copies: Sequence[Tuple[Any, str]] = (), dirs: Sequence[Tuple[Path, str]] = (), deletes: Sequence[str] = ()) -> None:
    if sync:
        [_rclone_mkdir(f"{remote}/{d}") for d in mkdirs]
        [_rclone_copy_dir(s, f"{remote}/{d}") for s, d in dirs]
        [_rclone_copyto(str(s), f"{remote}/{d}") for s, d in copies]
        [_rclone_delete_if_exists(f"{remote}/{d}") for d in deletes]

def _rclone_lsjson_dir(remote_dir: str, *, extra: Sequence[str] = ()) -> List[Dict[str, Any]]:
    if (proc := _rclone_op("lsjson", _guard_rclone_arg(remote_dir, "remote_dir"), allow_missing=True, extra=extra)).returncode != 0:
        return []
    try:
        items = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise BridgeError(f"Invalid rclone lsjson output for {remote_dir}: {exc}") from exc
    return [it for it in items if isinstance(it, dict)] if isinstance(items, list) else []

_rclone_lsjson_item = lambda rp: (items[0] if (items := _rclone_lsjson_dir(rp)) else None)

def _rclone_pull_if_newer(remote_file: str, local_file: Path, *, tolerance_s: float = 0.0) -> bool:
    if (item := _rclone_lsjson_item(_guard_rclone_arg(remote_file, "remote_file"))) is None:
        return False
    if local_file.is_file():
        st, rsz = local_file.stat(), item.get("Size")
        if (not isinstance(rsz, int) or rsz < 0 or rsz == st.st_size) and item.get("ModTime") and 0.0 < _parse_rclone_modtime(str(item["ModTime"])) < st.st_mtime - tolerance_s:
            return False
    local_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = local_file.with_name(f".{local_file.name}.{os.getpid()}.pull.tmp")
    try:
        _rclone_copyto(remote_file, str(tmp))
        os.replace(tmp, local_file)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()
    return True

_rclone_delete_if_exists = lambda rf: _rclone_lsjson_item(_guard_rclone_arg(rf, "remote_file")) is not None and _rclone_op("deletefile", rf, allow_missing=True) and None
_remote_drive_root = lambda r: f"{r.split(':', 1)[0]}:" if ":" in _guard_rclone_arg(r, "remote") else r

def _join_remote_path(base: str, name: str) -> str:
    _guard_rclone_arg(base, "remote_base")
    if not (clean := name.lstrip("/")):
        raise BridgeError("Remote item name must not be empty")
    return _guard_rclone_arg(f"{base}{clean}" if base.endswith((":", "/")) else f"{base}/{clean}", "remote_path")

def _parse_rclone_modtime(raw: str) -> float:
    if val := raw.strip():
        with contextlib.suppress(ValueError):
            dt = datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", val.replace("Z", "+00:00")))
            return (dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt).timestamp()
    return 0.0

def _rclone_lsf_docs(remote_dir: str) -> List[Dict[str, Any]]:
    return [{"name": name, "mime_type": GOOGLE_DOC_MIME, "mod_time": (ms := str(r.get("ModTime") or "").strip()), "timestamp": _parse_rclone_modtime(ms), "search_root": remote_dir, "remote_path": _join_remote_path(remote_dir, str(r.get("Path") or name).strip())} for r in _rclone_lsjson_dir(remote_dir, extra=("--drive-export-formats", "md", "--max-depth", "1", "--files-only")) if not r.get("IsDir") and r.get("MimeType") == GOOGLE_DOC_MIME and (name := str(r.get("Name") or r.get("Path") or "").strip()) and not Path(name).name.startswith(".")]

def _load_analytics() -> Any:
    with contextlib.suppress(ImportError):
        return importlib.import_module("analytics")
    return None

def _estimate_saved_tokens(snapshot_bytes: int, diff_bytes: int, inbox_bytes: int, task_type: str = "research", *, context_text: str = "") -> int:
    del task_type
    cbytes = max(inbox_bytes, snapshot_bytes + diff_bytes)
    mod = _load_analytics()
    if mod is not None and hasattr(mod, "estimate_tokens"):
        return max(500, int(mod.estimate_tokens(context_text or ("x" * cbytes))))
    return max(500, cbytes // 4)
_generate_task_id = lambda tt: f"{tt.replace('-', '_')}_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid4_hex()[:6]}"
_estimate_text_tokens = lambda txt: (int(m.estimate_tokens(txt)) if ((m := _load_analytics()) and hasattr(m, "estimate_tokens")) else (max(1, len(txt) // 4) if txt else 0))
_extract_correlation_kwargs = lambda args: {k: str(v) for k in ("trigger_id", "decision_id", "session_hash", "offload_id", "attempt_id") if (v := getattr(args, k, None)) is not None}

def _resolve_agy_session_id(*, agy_session_id: Optional[str] = None, session_hash: Optional[str] = None, root_session_hash: Optional[str] = None) -> Optional[str]:
    for cand in (agy_session_id, os.environ.get("AGY_BRIDGE_AGY_SESSION_ID")):
        if cand is not None and str(cand).strip():
            return str(cand).strip()
    with contextlib.suppress(Exception):
        from _bridge_util import parse_antigravity_source_metadata
        meta = parse_antigravity_source_metadata()
        for k in ("conversation_id", "root_conversation_id"):
            if meta.get(k) and str(meta[k]).strip():
                return str(meta[k]).strip()
    for cand in (root_session_hash, session_hash):
        if cand is not None and str(cand).strip():
            return str(cand).strip()
    return None

def _compute_content_sha256(text: Optional[str]) -> Optional[str]:
    if not text:
        return None
    import hashlib
    return hashlib.sha256(str(text).encode("utf-8", errors="replace")).hexdigest()

def _call_supported(fn: Any, **kwargs: Any) -> Any:
    import inspect
    target = getattr(fn, "side_effect", None)
    sig_fn = target if callable(target) else fn
    try:
        sig = inspect.signature(sig_fn)
    except (TypeError, ValueError):
        return fn(**kwargs)
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
        return fn(**kwargs)
    return fn(**{k: v for k, v in kwargs.items() if k in sig.parameters})

def _extract_slot_telemetry(meta: Optional[Dict[str, Any]]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for k in (("slot_id", "queue_wait_ms") if isinstance(meta, dict) else ()):
        if (v := meta.get(k)) is not None and not isinstance(v, bool):
            with contextlib.suppress(TypeError, ValueError):
                out[k] = max(0, int(v))
    return out

def _record_telemetry_event(bridge_root: Path, **kwargs: Any) -> Optional[Dict[str, Any]]:
    if (mod := _load_analytics()) is None or not hasattr(mod, "record_event"):
        return None
    if kwargs.get("note") is not None:
        kwargs["note"], _ = _mod("redact_text")(str(kwargs["note"]))
    if not kwargs.get("source") and (env_src := os.environ.get("AGY_BRIDGE_SOURCE", "").strip()):
        kwargs["source"] = env_src
    for opt_k in ("source", "caller_kind", "agy_session_id", "root_session_hash", "artifact_content_sha256", "consumed_ts_utc"):
        if opt_k in kwargs and (kwargs[opt_k] is None or not str(kwargs[opt_k]).strip()):
            kwargs.pop(opt_k, None)
    if "consumed_by_agy" in kwargs and not isinstance(kwargs["consumed_by_agy"], bool):
        kwargs.pop("consumed_by_agy", None)
    fn = mod.record_event
    try:
        import inspect
        target = getattr(fn, "side_effect", None)
        sig = inspect.signature(target if callable(target) else fn)
        if not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
            kwargs = {k: v for k, v in kwargs.items() if k in sig.parameters}
    except (TypeError, ValueError):
        pass
    try:
        return fn(bridge_root, **kwargs)
    except Exception as exc:
        print(f"[agy-bridge] telemetry warning: {exc}", file=sys.stderr)
        return None

_build_task_meta_block = lambda tid, tt, title, m, th, repo, est, synth: "<!-- AGY_BRIDGE_META\n" + json.dumps({"task_id": tid, "task_type": tt, "title": title, "model": m, "thinking": th, "repo": repo, "estimated_saved_tokens": est, "synthetic": bool(synth), "packed_at": _utc_now_iso()}, indent=2, ensure_ascii=False) + "\n-->"

def _build_inbox_document(task_id: str, task_type: str, title: str, model: str, thinking: str, instructions: str, estimated_saved_tokens: int, repo_name: Optional[str], snapshot_text: str, diff_text: str, extra_text: str = "", synthetic: bool = False) -> str:
    lines = [f"# Task: {title}", "", _build_task_meta_block(task_id, task_type, title, model, thinking, repo_name, estimated_saved_tokens, synthetic), "", f"- **Task ID**: `{task_id}`", f"- **Type**: `{task_type}`", f"- **Preferred Model / Thinking**: `{model}` / `{thinking}`", f"- **Outbox Target**: `02_OUTBOX/{task_id}.result.md`", "", "## Instructions", "", instructions.strip(), ""]
    for cond, body in ((diff_text.strip(), ("## Sanitized Git Diff / Status (`LATEST_DIFF.patch`)", "", "```diff", diff_text.strip(), "```", "")), (snapshot_text.strip(), ("## Sanitized Repository Context", "", snapshot_text.strip(), "")), (extra_text.strip(), ("## Extra Context", "", extra_text.strip(), ""))):
        cond and lines.extend(body)
    lines.extend(["## Output Contract", "", f"Begin your response with `# Result: {task_id}` so it can be exported to Google Docs (`pull-doc`) or copied to `02_OUTBOX/{task_id}.result.md`.", "Cite exact file paths and symbol names from the context above; mark missing info as UNKNOWN.", ""])
    return _mod("redact_text")("\n".join(lines))[0]

def _build_active_task_slot(task_id: str, task_type: str, title: str, model: str, thinking: str, instructions: str, estimated_saved_tokens: int, repo_name: Optional[str], has_snapshot: bool, has_diff: bool, has_extra: bool, synthetic: bool = False) -> str:
    lines = [f"# Active Task: {title}", "", _build_task_meta_block(task_id, task_type, title, model, thinking, repo_name, estimated_saved_tokens, synthetic), "", f"- Task ID: {task_id}", f"- Type: {task_type}", f"- Preferred Model / Thinking: {model} / {thinking}", f"- Snapshot Slot (03_CODE_SNAPSHOT.txt): {'POPULATED' if has_snapshot else 'IDLE'}", f"- Diff Slot (04_LATEST_DIFF.txt): {'POPULATED' if has_diff else 'NONE'}", f"- Extra Context Slot (05_CONTEXT_EXTRA.txt): {'POPULATED' if has_extra else 'IDLE'}", "", "## Instructions", "", instructions.strip(), "", "## Output Contract", "", f"Begin your response with: # Result: {task_id}", "Web Gemini cannot write arbitrary files into Drive folders; use Export to Docs (pull-doc) or Copy (submit --clipboard).", "Cite exact file paths and symbol names from the bound slots; mark missing info as UNKNOWN.", ""]
    return _mod("redact_text")("\n".join(lines))[0]

_build_web_gemini_prompt = lambda tid, title, hs, hd, he: f"Read bound 06_GEM_SLOTS ({', '.join(['01_PROTOCOL.txt', '02_ACTIVE_TASK.txt', *[sn for flg, sn in ((hs, '03_CODE_SNAPSHOT.txt'), (hd, '04_LATEST_DIFF.txt'), (he, '05_CONTEXT_EXTRA.txt')) if flg]])}) and execute task `{tid}` ({title}); begin your response with `# Result: {tid}` for Export to Docs or Copy."

def _parse_inbox_meta(inbox_text: str) -> Dict[str, Any]:
    if m := re.search(r"<!--\s*AGY_BRIDGE_META\s*\n(.*?)\n-->", inbox_text, re.DOTALL):
        with contextlib.suppress(json.JSONDecodeError):
            return d if isinstance((d := json.loads(m.group(1))), dict) else {}
    return {}

def _read_inbox_meta_and_synth(root: Path, task_id: str, flag: bool) -> Tuple[Dict[str, Any], bool]:
    ip = _ensure_within(root / "01_INBOX", root / "01_INBOX" / f"{task_id}.md")
    imeta = _parse_inbox_meta(ip.read_text(encoding="utf-8")) if ip.is_file() else {}
    return imeta, _effective_synthetic(bool(flag or imeta.get("synthetic", False)))

def _discover_cdp_status(cdp_url: str, timeout: float = 2.0, active_port_file: Optional[Path] = None) -> Dict[str, Any]:
    wr = _mod("web_relay")
    if hasattr(wr, "discover_cdp_endpoint"):
        try:
            if isinstance((res := wr.discover_cdp_endpoint(cdp_url=cdp_url, active_port_file=active_port_file, timeout=timeout)), dict):
                return res
        except Exception as exc:
            return {"state": "unreachable", "reachable": False, "browser_ws_url": None, "redacted_ws_url": None, "source": None, "port": None, "detail": str(exc)}
    import urllib.error, urllib.request
    try:
        with _loopback_opener().open(urllib.request.Request(cdp_url.rstrip("/") + "/json/version", method="GET"), timeout=timeout) as resp:
            ok = 200 <= resp.status < 300
            return {"state": "http_ok" if ok else "unreachable", "reachable": ok, "browser_ws_url": None, "redacted_ws_url": None, "source": "http_json_version" if ok else None, "port": None, "detail": f"HTTP {resp.status}"}
    except urllib.error.HTTPError as exc:
        return {"state": "permission_blocked" if exc.code == 403 else "unreachable", "reachable": False, "browser_ws_url": None, "redacted_ws_url": None, "source": None, "port": None, "detail": f"HTTP {exc.code}"}
    except Exception:
        dtp = probe_chrome_devtools_fast(port_file=active_port_file, timeout=min(0.25, timeout), cdp_url=cdp_url)
        ok = bool(dtp.get("reachable"))
        return {"state": dtp.get("state", "unreachable"), "reachable": ok, "browser_ws_url": f"ws://127.0.0.1:{dtp['port']}{dtp['ws_path']}" if (ok and dtp.get("port") and dtp.get("ws_path")) else None, "redacted_ws_url": None, "source": dtp.get("source"), "port": dtp.get("port"), "detail": dtp.get("state", "unreachable")}

_is_cdp_reachable = lambda cdp_url, timeout=2.0, active_port_file=None: bool(_discover_cdp_status(cdp_url, timeout=timeout, active_port_file=active_port_file).get("reachable"))
_probe_cdp_reachable = lambda cdp_url, active_port_file=None: _is_cdp_reachable(cdp_url, active_port_file=active_port_file) if active_port_file is not None else _is_cdp_reachable(cdp_url)

def _is_local_llm_reachable(llm_url: str, timeout: float = 2.0) -> bool:
    import urllib.request
    with contextlib.suppress(Exception):
        with _loopback_opener().open(urllib.request.Request(re.sub(r"/v1/chat/completions/?$", "", llm_url.rstrip("/")) + "/v1/models", method="GET"), timeout=timeout) as resp:
            return 200 <= resp.status < 300
    return False

def _clipboard_cmds(env: Mapping[str, str], write: bool) -> List[List[str]]:
    if not (has_d := bool(env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"))):
        return [["pbcopy" if write else "pbpaste"]] if sys.platform == "darwin" else []
    if write:
        return [["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"], ["wl-copy"]]
    cands = ([["wl-paste"], ["xclip", "-o", "-selection", "clipboard"], ["xsel", "-ob"]] if (env.get("WAYLAND_DISPLAY") and not env.get("DISPLAY")) else [["xclip", "-o", "-selection", "clipboard"], ["xsel", "-ob"], ["wl-paste"]])
    return [*cands, ["pbpaste"]] if sys.platform == "darwin" else cands

def _try_copy_clipboard(text: str) -> Tuple[bool, str]:
    if not (cands := _clipboard_cmds(env := os.environ.copy(), True)):
        return False, "no_display"
    for cmd in cands:
        if exe := shutil.which(cmd[0]):
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                if subprocess.run([exe, *cmd[1:]], input=text, text=True, encoding="utf-8", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3, env=env).returncode == 0:
                    return True, cmd[0]
    return False, "clipboard_tool_unavailable"

def _read_clipboard() -> Tuple[str, str]:
    if not (cands := _clipboard_cmds(env := _mod("web_relay").detect_display_env(), False)):
        raise BridgeError("No X11 DISPLAY or WAYLAND_DISPLAY available; cannot read clipboard")
    saw_tool, saw_empty, last_err = False, False, ""
    for cmd in cands:
        if not (exe := shutil.which(cmd[0])):
            continue
        saw_tool = True
        try:
            proc = subprocess.run([exe, *cmd[1:]], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5, env=env)
        except (OSError, subprocess.SubprocessError) as exc:
            last_err = str(exc)
            continue
        if proc.returncode == 0:
            if (proc.stdout or "").strip():
                return proc.stdout, cmd[0]
            saw_empty = True
        elif (proc.stderr or "").strip():
            last_err = (proc.stderr or "").strip()
    raise BridgeError("Clipboard is empty" if saw_empty else ("No clipboard utility found (install xclip, xsel, wl-clipboard, or use macOS pbpaste)" if not saw_tool else f"Failed to read clipboard: {last_err or 'clipboard unavailable'}"))

_format_result_md = lambda tid, raw_md, ch, rows: (clean + "\n") if (clean := raw_md.strip()).startswith(f"# Result: {tid}") else f"# Result: {tid}\n\n- **Channel**: `{ch}`\n" + "\n".join(f"- **{k}**: `{v}`" for k, v in rows) + f"\n- **Completed At**: `{_utc_now_iso()}`\n\n---\n\n{clean}\n"

def _relay_via_local_llm(task_id: str, prompt_text: str, llm_url: str, llm_model: str, timeout: int, cfg: Optional[Mapping[str, Any]] = None) -> str:
    import urllib.error, urllib.request
    from _bridge_util import build_local_llm_headers
    eff = cfg if isinstance(cfg, Mapping) else {}
    ke = str(eff.get("local_llm_api_key_env") or "").strip() or None
    base_sec = os.environ.get(ke, "").strip() if ke else ""
    cands = list(dict.fromkeys(u for r in [llm_url, *(eff.get("local_llm_fallback_urls") or () if isinstance(eff.get("local_llm_fallback_urls"), (list, tuple)) else ())] if (u := str(r or "").strip()))) or [DEFAULT_LLM_URL]
    body = json.dumps({"model": llm_model, "messages": [{"role": "system", "content": "You are an engineering and research assistant executing an offloaded AGY bridge task. Be concise, factual, cite exact file paths/symbols from the prompt, and never invent outputs."}, {"role": "user", "content": prompt_text}], "temperature": 0.2, "max_tokens": 2048}).encode("utf-8")
    errs, raw = [], ""
    for cu in cands:
        hdrs = build_local_llm_headers(ke, content_type_json=True, llm_url=cu)
        auth_h = hdrs.get("Authorization", "")
        cu_sec = auth_h[7:].strip() if auth_h.startswith("Bearer ") else base_sec
        scrub = (lambda m, _s=cu_sec: m.replace(_s, "[REDACTED]") if _s else m)
        try:
            with _loopback_opener().open(urllib.request.Request(cu, data=body, headers=hdrs, method="POST"), timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
            break
        except urllib.error.HTTPError as exc:
            rb = b""
            with contextlib.suppress(OSError):
                rb = exc.read()
            decoded_body = rb.decode("utf-8", errors="replace")
            if _is_local_llm_context_overflow(getattr(exc, "code", None), decoded_body):
                raise BridgeContextOverflowError(f"local-llm context overflow HTTP {exc.code} ({cu}): {scrub(decoded_body[:400])}") from None
            errs.append(f"local-llm HTTP {exc.code} ({cu}): {scrub(decoded_body[:400])}")
        except Exception as exc:
            errs.append(f"local-llm request failed ({cu}): {scrub(str(exc))}")
    else:
        raise BridgeError(" | ".join(errs) if errs else f"local-llm request failed ({llm_url})")
    try:
        content = str(json.loads(raw)["choices"][0]["message"]["content"] or "").strip()
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise BridgeError(f"Unexpected local-llm response format: {exc}") from exc
    if not content:
        raise BridgeError("local-llm returned empty completion content")
    return _format_result_md(task_id, content, "local-llm", [("Model", llm_model), ("Cloud Tokens Used", "0")])

def _build_drive_quick_prompt(task_id: str, meta: Dict[str, Any]) -> str:
    snap = f" and `@Google Drive AGY_GEMINI_BRIDGE/04_SNAPSHOTS/{meta['repo']}/`" if meta.get("repo") else ""
    return f"Use @Google Drive to read `AGY_GEMINI_BRIDGE/01_INBOX/{task_id}.md`{snap}. Execute task `{task_id}` ({meta.get('title') or task_id}) per `AGY_GEMINI_BRIDGE/00_STATE/PROTOCOL.md`. Begin your response with `# Result: {task_id}` and save/return Markdown for `AGY_GEMINI_BRIDGE/02_OUTBOX/{task_id}.result.md`."

def _validate_bounded_float(value: Any, label: str, lo: float, hi: float) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise BridgeError(f"Invalid {label}: {value!r}") from exc
    if not (lo <= num <= hi) or num != num:
        raise BridgeError(f"Invalid {label} {num}: must be within [{lo}, {hi}]")
    return num

def _raise_relay_error(exc: Exception) -> None:
    wr = _mod("web_relay")
    if (uc := getattr(wr, "WebRelayUploadError", None)) and isinstance(exc, uc):
        raise BridgeUploadError(str(exc)) from exc
    if (tc := getattr(wr, "WebRelayTimeoutError", None)) and isinstance(exc, tc):
        raise BridgeTimeoutError(str(exc), partial_md=str(getattr(exc, "partial_md", "") or ""), partial_chars=getattr(exc, "partial_chars", None), chat_url=str(getattr(exc, "chat_url", "") or ""), timeout_s=getattr(exc, "timeout_s", None), task_id=str(getattr(exc, "task_id", "") or "")) from exc
    if (ac := getattr(wr, "WebRelayAuthError", None)) and isinstance(exc, ac):
        raise BridgeError(f"AUTH_ERROR: {exc}") from exc
    raise BridgeError(str(exc)) from exc

def _save_partial_timeout_output(root: Path, task_id: str, exc: BaseException) -> Optional[Path]:
    if not (raw_p := str(getattr(exc, "partial_md", "") or "").strip()):
        return None
    wr, rws = _mod("web_relay"), (lambda s: wr.redact_ws_url(s) or s) if hasattr(wr := _mod("web_relay"), "redact_ws_url") else (lambda s: s)
    if not (san_p := rws(_mod("redact_text")(raw_p)[0]).strip()):
        return None
    cu = rws(raw_cu) if (raw_cu := str(getattr(exc, "chat_url", "") or "").strip()) else ""
    (ob := root / "02_OUTBOX").mkdir(parents=True, exist_ok=True)
    pp = _ensure_within(ob, ob / f"{task_id}.partial.md")
    lines = [f"# Partial Result (Timed Out): {task_id}", "", "- **Status**: `timed_out_partial`", *([f"- **Timeout**: `{ts}s`"] if (ts := getattr(exc, "timeout_s", None)) is not None else ()), *([f"- **Chat URL**: `{cu}`"] if cu else ()), f"- **Captured Chars**: `{len(san_p)}`", f"- **Captured At**: `{_utc_now_iso()}`", "", "---", ""]
    _atomic_write_text(pp, "\n".join(lines) + san_p + "\n")
    return pp

def _re_raise_with_partial_saved(root: Path, task_id: str, exc: BaseException) -> None:
    pp = _save_partial_timeout_output(root, task_id, exc)
    raise BridgeTimeoutError(f"{exc} Partial sanitized output saved to: {pp}" if pp is not None else str(exc), partial_md=str(getattr(exc, "partial_md", "") or ""), partial_chars=getattr(exc, "partial_chars", None), chat_url=str(getattr(exc, "chat_url", "") or ""), timeout_s=getattr(exc, "timeout_s", None), task_id=str(getattr(exc, "task_id", "") or task_id)) from exc

def _task_lease_path(root: Path, task_id: str) -> Path:
    (ld := _ensure_within(root / "00_STATE", root / "00_STATE" / "LEASES")).mkdir(parents=True, exist_ok=True)
    return _ensure_within(ld, ld / f"{_validate_task_id(task_id)}.json")

def _release_task_lease_on_error(root: Path, task_id: str, *, task_type: str, model: str, thinking: str, exc: BaseException) -> None:
    with contextlib.suppress(OSError, BridgeError):
        _write_task_lease(root, task_id, holder="idle", task_type=task_type, model=model, thinking=thinking, note=f"error: {str(exc)[:240]}")

def _write_task_lease(root: Path, task_id: str, *, holder: str, task_type: str, model: str, thinking: str, note: str = "") -> Path:
    path, now_iso = _task_lease_path(root, task_id), _utc_now_iso()
    _atomic_write_json(path, {"version": BRIDGE_VERSION, "scope": "task", "holder": holder, "task_id": task_id, "task_type": task_type, "model": model, "thinking": thinking, "locked_at": _read_json(path, default={}).get("locked_at") or now_iso, "updated_at": now_iso, "note": note})
    return path

_SYNC_QUEUE_INFLIGHT_NAME, _SYNC_QUEUE_ACK_NAME, _SYNC_QUEUE_FLUSH_LOCK_NAME = "sync_queue.inflight.jsonl", "sync_queue.inflight.ack", "sync_flush.lock"
_sync_state_file = lambda root, name: _ensure_within(root / "00_STATE", ((root / "00_STATE").mkdir(parents=True, exist_ok=True) or (root / "00_STATE" / name)))
_sync_queue_path = lambda root: _sync_state_file(root, "sync_queue.jsonl")
_sync_queue_inflight_path = lambda root: _sync_queue_path(root).with_name(_SYNC_QUEUE_INFLIGHT_NAME)
_sync_queue_ack_path = lambda root: _sync_queue_path(root).with_name(_SYNC_QUEUE_ACK_NAME)
_sync_queue_flush_lock_path = lambda root: _sync_state_file(root, _SYNC_QUEUE_FLUSH_LOCK_NAME)

def _enqueue_sync_job(root: Path, remote: str, ops: Sequence[Dict[str, str]]) -> Path:
    with _bridge_state_lock(root), open(qp := _sync_queue_path(root), "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"id": uuid4_hex(), "queued_at": _utc_now_iso(), "remote": remote, "ops": list(ops)}, ensure_ascii=False) + "\n")
    return qp

def _sync_queue_acked_lines(ack_path: Path) -> set:
    acked: set = set()
    with contextlib.suppress(OSError):
        if ack_path.is_file():
            for tok in ack_path.read_text(encoding="utf-8", errors="replace").split():
                with contextlib.suppress(ValueError):
                    acked.add(int(tok))
    return acked

def _exec_sync_op(remote: str, op: Mapping[str, str], *, check_exists: bool = True) -> None:
    kind = str(op.get("kind") or "")
    if kind == "mkdir":
        _rclone_mkdir(f"{remote}/{op['dst']}")
    elif kind == "copyto" and (not check_exists or Path(op["src"]).is_file()):
        _rclone_copyto(str(op["src"]), f"{remote}/{op['dst']}")
    elif kind == "copydir" and (not check_exists or Path(op["src"]).is_dir()):
        _rclone_copy_dir(Path(op["src"]), f"{remote}/{op['dst']}")
    elif kind == "delete":
        _rclone_delete_if_exists(f"{remote}/{op['dst']}")

def _flush_sync_queue(root: Path, default_remote: str) -> Dict[str, Any]:
    qp, ip, ap = _sync_queue_path(root), _sync_queue_inflight_path(root), _sync_queue_ack_path(root)
    fh = open(_sync_queue_flush_lock_path(root), "a+", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return {"processed": 0, "remaining": 0, "errors": []}
    def _rm(*ps: Path) -> None:
        for p in ps:
            with contextlib.suppress(OSError):
                p.unlink()
    try:
        if not qp.is_file() and not ip.is_file():
            return {"processed": 0, "remaining": 0, "errors": []}
        with _bridge_state_lock(root):
            acked = _sync_queue_acked_lines(ap) if ip.is_file() else set()
            rec = [ln for i, ln in enumerate(l for l in ip.read_text(encoding="utf-8", errors="replace").splitlines() if l.strip()) if i not in acked] if ip.is_file() else []
            _rm(ip, ap)
            queued = [ln for ln in qp.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()] if qp.is_file() else []
            if not (raw_lines := rec + queued):
                return {"processed": 0, "remaining": 0, "errors": []}
            _atomic_write_text(ip, "\n".join(raw_lines) + "\n")
            _atomic_write_text(qp, "")
        processed, failed, errors = 0, [], []
        for idx, raw in enumerate(raw_lines):
            try:
                job = json.loads(raw)
            except json.JSONDecodeError:
                with contextlib.suppress(OSError), open(ap, "a", encoding="utf-8") as afh:
                    afh.write(f"{idx}\n")
                    afh.flush()
                continue
            try:
                [_exec_sync_op(resolve_remote(job.get("remote") or default_remote), op, check_exists=True) for op in job.get("ops") or ()]
                processed += 1
                with contextlib.suppress(OSError), open(ap, "a", encoding="utf-8") as afh:
                    afh.write(f"{idx}\n")
                    afh.flush()
                    os.fsync(afh.fileno())
            except Exception as exc:
                failed.append(raw)
                errors.append(str(exc))
        if failed:
            with _bridge_state_lock(root):
                _atomic_write_text(qp, "\n".join(failed) + "\n" + (qp.read_text(encoding="utf-8", errors="replace") if qp.is_file() else ""))
        _rm(ip, ap)
        return {"processed": processed, "remaining": len(failed), "errors": errors}
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()

def _read_safe_text(src: Path, cands: Sequence[str], *, max_bytes: Optional[int] = None, err_prefix: str = "Attachment", allow_bin_ext: bool = False) -> Tuple[Optional[str], int, Path, int, bool]:
    is_excl, is_bin, redact = _mod("is_excluded_rel_path"), _mod("is_binary_bytes"), _mod("redact_text")
    from sanitizer import read_outbound_bytes, resolve_outbound_path
    try:
        res = resolve_outbound_path(src)
    except FileNotFoundError as exc:
        raise BridgeError(f"{err_prefix} not found") from exc
    except (OSError, ValueError) as exc:
        raise BridgeError(f"{err_prefix} rejected by sanitizer / blocked by security exclusion (unsafe path)") from exc
    if not res.is_file():
        raise BridgeError(f"{err_prefix} not found: {res.name if max_bytes else res}")
    for c in (*cands, res.name):
        if (ex := is_excl(c))[0]:
            if allow_bin_ext and str(ex[1]).startswith("binary_extension:"):
                sz = 0
                with contextlib.suppress(OSError):
                    sz = res.stat().st_size
                return None, 0, res, sz, True
            raise BridgeError(f"{err_prefix} '{c}' rejected by sanitizer / blocked by security exclusion ({ex[1]})")
    try:
        rb = read_outbound_bytes(res)
    except (OSError, ValueError) as exc:
        raise BridgeError(f"Cannot read {err_prefix.lower()} {res.name}: {exc}") from exc
    if max_bytes is not None and len(rb) > max_bytes:
        raise BridgeError(f"Inline fallback rejected: {res.name} is {len(rb)} bytes (limit {max_bytes})")
    if is_bin(rb):
        if allow_bin_ext:
            return None, 0, res, len(rb), True
        raise BridgeError(f"{err_prefix} rejected by sanitizer: {res.name} is binary or non-UTF-8")
    try:
        dec = rb.decode("utf-8")
    except UnicodeDecodeError as exc:
        if allow_bin_ext:
            return None, 0, res, len(rb), True
        raise BridgeError(f"{err_prefix} rejected by sanitizer: {res.name} is not valid UTF-8") from exc
    red, rc = redact(dec)
    return _HOST_ABS_PATH_RE.sub("<REDACTED_HOST_PATH>", red), rc, res, len(rb), False

def build_inline_attachment_fallback(attachments: Sequence[Path], max_bytes: int = MAX_INLINE_FALLBACK_BYTES) -> Tuple[str, str]:
    if len(valid := [Path(p) for p in attachments if p is not None]) != 1:
        raise BridgeError(f"Inline attachment fallback requires exactly 1 file (got {len(valid)})")
    red, _, res, _, _ = _read_safe_text(valid[0], (valid[0].expanduser().resolve().name,), max_bytes=max_bytes, err_prefix="Inline fallback attachment")
    return f"\n\n[BEGIN INLINE ATTACHMENT: {res.name}]\n{str(red).rstrip()}\n[END INLINE ATTACHMENT: {res.name}]\n", res.name

_redact_cdp_endpoint = lambda ep: str(_mod("web_relay").redact_ws_url(ep)) if hasattr(_mod("web_relay"), "redact_ws_url") else re.sub(r"(/devtools/browser/)[^\s/?#]+", r"\1<redacted>", str(ep))

def _web_rows(first_lbl: str, first_val: str, model: str, res: Mapping[str, Any]) -> List[Tuple[str, str]]:
    return [(first_lbl, first_val), ("Model", str(res.get("selected_model", model))), ("Fallback Used", str(res.get("fallback_used", False))), ("Latency", f"{res.get('latency_s', 0.0)}s")]

def _call_web_channel(channel: str, fn: Any, kw: Dict[str, Any], task_id: str, rows_fn: Any) -> Tuple[str, Dict[str, Any]]:
    wr = _mod("web_relay")
    try:
        res = dict(fn(**kw) or {})
    except wr.WebRelayError as exc:
        _raise_relay_error(exc)
    return _format_result_md(task_id, str(res.get("result_md") or ""), channel, rows_fn(res)), res

def _relay_via_cdp(task_id: str, prompt_text: str, cdp_url: str, timeout: int, model: str = "4 Neon", thinking: str = "XHigh", gem_url: Optional[str] = None, attachments: Sequence[Path] = (), wait_allow_seconds: float = DEFAULT_WAIT_ALLOW_SECONDS, upload_timeout: float = DEFAULT_UPLOAD_TIMEOUT_SECONDS, debug_upload: bool = False, active_port_file: Optional[Path] = None) -> Tuple[str, Dict[str, Any]]:
    wr = _mod("web_relay")
    ego_tip = " Or run with `--mode auto` / `--mode ego-browser` (Ego Lite is available on this host)." if (hasattr(wr, "is_ego_browser_available") and wr.is_ego_browser_available()) else ""
    if not _playwright_available():
        raise BridgeError("Playwright is not installed; install playwright or use --mode bundle." + ego_tip)
    if not _probe_cdp_reachable(cdp_url, active_port_file=active_port_file):
        raise BridgeError(f"CDP endpoint {_redact_cdp_endpoint(cdp_url)} is not reachable. Run `agy-bridge browser connect --wait-allow 60` (or `agy-bridge browser start`), or use --mode local-llm / --mode bundle." + ego_tip)
    disc = _discover_cdp_status(cdp_url, active_port_file=active_port_file) if hasattr(wr, "discover_cdp_endpoint") else {}
    conn = str(disc["browser_ws_url"]) if (disc.get("reachable") and disc.get("browser_ws_url")) else cdp_url
    return _call_web_channel("cdp", wr.relay_via_web_gemini, {"task_id": task_id, "prompt_text": prompt_text, "cdp_url": conn, "model": model, "thinking": thinking, "timeout": timeout, "gem_url": gem_url, "skip_cdp_probe": True, "attachments": tuple(attachments), "wait_allow_seconds": wait_allow_seconds, "upload_timeout": upload_timeout, "debug_upload": debug_upload, "active_port_file": active_port_file}, task_id, lambda r: _web_rows("Endpoint", _redact_cdp_endpoint(conn), model, r))

def _resolve_relay_snapshot_path(root: Path, task_id: str, inbox_meta: Dict[str, Any], *, snapshots_root: Optional[Path] = None, prefer_gem_slots: bool = True) -> Optional[Path]:
    if prefer_gem_slots and (act := root / "06_GEM_SLOTS" / "02_ACTIVE_TASK.txt").is_file() and (code := root / "06_GEM_SLOTS" / "03_CODE_SNAPSHOT.txt").is_file():
        with contextlib.suppress(OSError):
            if task_id in act.read_text(encoding="utf-8", errors="replace") and (stxt := code.read_text(encoding="utf-8", errors="replace")).strip() and stxt != GEM_IDLE_PLACEHOLDERS["03_CODE_SNAPSHOT.txt"]:
                return code
    if isinstance(rn := inbox_meta.get("repo"), str) and (sr := re.sub(r"[^A-Za-z0-9._-]+", "_", rn.strip()).strip("_")):
        sb = snapshots_root if snapshots_root is not None else (root / "04_SNAPSHOTS")
        if (cand := _ensure_within(sb, sb / sr / "SNAPSHOT.md")).is_file() and cand.stat().st_size > 0:
            return cand
    return None

_build_harness_task_text = lambda pt, sp: pt if sp is None else re.sub(r"## Sanitized Repository Context\n\n[\s\S]*?(?=\n## (?:Extra Context|Output Contract)\b|$)", f"## Sanitized Repository Context\n\n(Attached as file `{sp.name}`.)\n\n", pt, count=1)

_SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

def resolve_pinned_web_skill(skill_name: Optional[str], *, repo_root: Optional[Path] = None) -> Dict[str, Any]:
    """Fail-closed validation of a --skill name against pinned read-only manifests in skills/web/*/manifest.json."""
    raw = str(skill_name or "").strip()
    clean = raw.lstrip("@/")
    if not clean or "/" in clean or "\\" in clean or ".." in clean or not _SKILL_NAME_RE.match(clean):
        raise BridgeError(f"Invalid --skill name {raw!r}: must be kebab-case matching a pinned manifest under skills/web/")
    root = Path(repo_root).expanduser().resolve() if repo_root is not None else Path(__file__).resolve().parent
    try:
        import agent_guard as ag
    except ImportError as exc:
        raise BridgeError(f"Cannot verify --skill: agent_guard is unavailable ({exc})") from exc
    if not hasattr(ag, "verify_pinned_web_skills"):
        raise BridgeError("Cannot verify --skill: agent_guard.verify_pinned_web_skills is unavailable")
    report = ag.verify_pinned_web_skills(root)
    if not isinstance(report, dict) or not report.get("ok"):
        fails = report.get("failures") if isinstance(report, dict) else ["verification_error"]
        raise BridgeError(f"Pinned web skill verification failed (fail-closed): {'; '.join(str(x) for x in (fails or ['unknown']))}")
    verified = report.get("verified") if isinstance(report.get("verified"), list) else []
    available = sorted(str(it.get("skill_name") or "") for it in verified if isinstance(it, dict) and it.get("skill_name"))
    for item in verified:
        if isinstance(item, dict) and str(item.get("skill_name") or "").strip() == clean:
            return {**dict(item), "read_only": True, "install_mode": "manual_ui_only"}
    raise BridgeError(f"Unknown or unpinned --skill {clean!r}. Allowed pinned read-only skills: {', '.join(available) if available else '(none)'}")

def _relay_via_browser_harness(task_id: str, task_text: str, snapshot_path: Optional[Path], gemini_url: str, model: str = "4 Neon", thinking: str = "XHigh", timeout: int = 240, extra_attachments: Sequence[Path] = (), wait_allow_seconds: float = DEFAULT_WAIT_ALLOW_SECONDS, upload_timeout: float = DEFAULT_UPLOAD_TIMEOUT_SECONDS, debug_upload: bool = False, bridge_root: Optional[Path] = None, tool_mode: str = "", skill_name: str = "", assets_out_dir: Optional[Path] = None, allow_model_cascade: bool = True) -> Tuple[str, Dict[str, Any]]:
    import inspect
    wr = _mod("web_relay")
    if not hasattr(wr, "relay_via_browser_harness"):
        raise BridgeError("web_relay.relay_via_browser_harness is not available")
    kw: Dict[str, Any] = {"task_id": task_id, "task_text": task_text, "snapshot_path": snapshot_path, "gemini_url": gemini_url, "model": model, "thinking": thinking, "timeout": timeout, "extra_attachments": tuple(extra_attachments), "wait_allow_seconds": wait_allow_seconds, "upload_timeout": upload_timeout, "debug_upload": debug_upload, **{k: v for k, v in (("bridge_root", bridge_root), ("tool_mode", tool_mode), ("assets_out_dir", assets_out_dir)) if v}}
    if not allow_model_cascade or skill_name:
        fn = wr.relay_via_browser_harness
        sig_fn = se if callable(se := getattr(fn, "side_effect", None)) else fn
        with contextlib.suppress(TypeError, ValueError):
            sig = inspect.signature(sig_fn)
            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            if not allow_model_cascade and ("allow_model_cascade" in sig.parameters or has_varkw):
                kw["allow_model_cascade"] = False
            if skill_name and ("skill_name" in sig.parameters or has_varkw):
                kw["skill_name"] = skill_name
    return _call_web_channel("browser-harness", wr.relay_via_browser_harness, kw, task_id, lambda r: _web_rows("Gemini URL", gemini_url, model, r))

_NEED_FILES_MARKER_RE = re.compile(r"AGY_NEED_FILES\s*:\s*(\[[^\[\]]{0,4096}\])")
_CLI_LOG_LINE_RE = re.compile(r"(?:FAILED|ERROR|Traceback|AssertionError|panic:|^\$\s+|^(?:INFO|WARN|WARNING|DEBUG|ERROR)\b)", re.MULTILINE)
_looks_like_diff_text = lambda text, suffix="": suffix.lower() in (".diff", ".patch") or "diff --git " in text or ("\n--- " in text and "\n+++ " in text and "\n@@ " in text)

def _load_extra_context_text(extra_context_arg: str) -> Tuple[str, int]:
    ep = Path(extra_context_arg).expanduser()
    txt, red, _, _, _ = _read_safe_text(ep, (ep.name, ep.resolve().name, *([] if ep.is_absolute() else [str(extra_context_arg)])), err_prefix="Extra context file")
    assert txt is not None
    if (is_d := _looks_like_diff_text(txt, ep.suffix)) or ep.suffix.lower() in (".log", ".out") or _CLI_LOG_LINE_RE.search(txt):
        txt = _mod("compact_tool_stdout")(txt, is_diff=is_d, max_bytes=8192)
    return txt, red

def extract_need_files_marker(text: str) -> List[str]:
    import ast
    if not text or "AGY_NEED_FILES" not in text:
        return []
    seen, out = set(), []
    for m in _NEED_FILES_MARKER_RE.finditer(text):
        raw_arr, parsed = m.group(1).strip(), None
        for loader in (json.loads, ast.literal_eval):
            with contextlib.suppress(ValueError, SyntaxError):
                parsed = loader(raw_arr)
                break
        if not isinstance(parsed, (list, tuple)):
            parsed = [p.strip().strip("\"'`") for p in raw_arr[1:-1].strip().split(",")] if raw_arr[1:-1].strip() else []
        for it in parsed:
            if isinstance(it, str) and (cl := it.strip()) and cl not in seen:
                seen.add(cl)
                out.append(cl)
    return out

def resolve_need_files_safe(requested: Sequence[str], project_dir: Union[str, Path], *, max_files: int = 8, max_total_bytes: int = 262144) -> Tuple[List[Path], List[Dict[str, str]]]:
    import fnmatch, patch_factory
    is_excl, is_bin, root = _mod("is_excluded_rel_path"), _mod("is_binary_bytes"), Path(project_dir).expanduser().resolve()
    if not root.is_dir():
        return [], [{"path": str(s), "reason": "invalid_project_root"} for s in requested]
    if str((pol := patch_factory.load_repo_policy(root)).get("tier") or "").lower() == "airgap":
        return [], [{"path": str(s), "reason": "policy_airgap_blocked"} for s in requested]
    blocked_globs: List[str] = []
    if (pp := pol.get("policy_path")) and Path(str(pp)).is_file():
        flat: Dict[str, Any] = {}
        [flat.update(v) if isinstance(v, dict) else flat.__setitem__(k, v) for k, v in patch_factory._parse_simple_toml(Path(str(pp)).read_text(encoding="utf-8")).items()]
        if flat.get("auto_file_bundle") is False:
            return [], [{"path": str(s), "reason": "policy_auto_bundle_disabled"} for s in requested]
        blocked_globs = [str(x).strip() for x in flat.get("blocked_paths", ()) if str(x).strip()] if isinstance(flat.get("blocked_paths"), list) else []
    acc, rej, seen, tot_b = [], [], set(), 0
    for spec in (s for rs in requested if (s := str(rs or "").strip())):
        if (rp := Path(spec)).is_absolute() or ".." in rp.parts or (cand := root / rp).is_symlink():
            rej.append({"path": spec, "reason": "symlink_blocked" if not ((rp := Path(spec)).is_absolute() or ".." in rp.parts) else "path_traversal_or_absolute"})
            continue
        try:
            rel = (res := resolve_path_safe(cand, [root])).relative_to(root).as_posix()
        except ValueError:
            rej.append({"path": spec, "reason": "outside_project_root"})
            continue
        if rel in seen:
            continue
        seen.add(rel)
        if bad_r := next((r for fl, r in (is_excl(rel), _is_snapshot_noise_rel_path(rel)) if fl), None):
            rej.append({"path": rel, "reason": bad_r})
        elif any(fnmatch.fnmatch(rel, p) for p in blocked_globs):
            rej.append({"path": rel, "reason": "policy_blocked_path"})
        elif not res.is_file() or len(acc) >= max_files:
            rej.append({"path": rel, "reason": "not_a_regular_file" if not res.is_file() else "file_count_limit_exceeded"})
        else:
            try:
                rb = res.read_bytes()
            except OSError:
                rej.append({"path": rel, "reason": "unreadable_file"})
                continue
            if is_bin(rb) or tot_b + len(rb) > max_total_bytes:
                rej.append({"path": rel, "reason": "binary_content" if is_bin(rb) else "size_limit_exceeded"})
            else:
                acc.append(res)
                tot_b += len(rb)
    return acc, rej

_parse_extra_attachments = lambda arg: [_read_safe_text(Path(c), (Path(c).expanduser().resolve().name, c), err_prefix="Attachment")[2] for raw in str(arg).split(",") if (c := raw.strip())] if arg else []

def _write_bundle_txt(task_id: str, items: Sequence[Tuple[str, str]], bundle_dir: Optional[Path] = None) -> Tuple[Path, int]:
    import tempfile
    safe_tid = _validate_task_id(task_id or "bundle")
    content = f"# AGY Sanitized Bundle ({safe_tid})\n\n" + "".join(f"=== FILE {i}: {name} ===\n{txt.rstrip()}\n\n" for i, (name, txt) in enumerate(items, 1))
    if bundle_dir is not None:
        Path(bundle_dir).mkdir(parents=True, exist_ok=True)
        bp = Path(bundle_dir) / f"agy-bundle-{safe_tid}.txt"
    else:
        fd, name_p = tempfile.mkstemp(prefix=f"agy-bundle-{safe_tid}-", suffix=".txt")
        os.close(fd)
        bp = Path(name_p)
    _atomic_write_text(bp, content)
    return bp, len(content.encode("utf-8"))

def _create_single_bundle_attachment(task_id: str, attachments: Sequence[Path], bundle_dir: Path) -> Path:
    items = [(res.name, str(red)) for src in attachments for red, _, res, _, _ in (_read_safe_text(Path(src), (Path(src).expanduser().resolve().name,), err_prefix="Attachment"),)]
    return _write_bundle_txt(task_id, items, bundle_dir)[0]

class BundlePlan:
    __slots__ = ("mode", "inline_text", "upload_files", "inline_files", "bundled_files", "binary_files", "total_bytes", "inline_bytes", "bundled_bytes", "redaction_count")
    def __init__(self, **kw: Any) -> None:
        [setattr(self, k, kw.get(k, d)) for k, d in zip(self.__slots__, ("none", "", [], [], [], [], 0, 0, 0, 0))]

_HIGH_SIGNAL_CONFIG_EXTS = frozenset(".json .toml .yaml .yml .ini .cfg .conf .md .txt".split())
_HIGH_SIGNAL_CONFIG_NAMES = frozenset("pyproject.toml package.json cargo.toml go.mod makefile readme.md".split())

def plan_bundle_attachments(files: Optional[Sequence[Union[str, Path]]], extra_text: str = "", *, cfg: Optional[Dict[str, Any]] = None, inline_max_bytes: int = DEFAULT_INLINE_TRANSPORT_BYTES, hybrid_small_file_bytes: int = DEFAULT_HYBRID_SMALL_FILE_BYTES, bundle_dir: Optional[Path] = None, task_id: str = "bundle") -> BundlePlan:
    raw_list, extra_b = [Path(f) for f in (files or []) if f is not None and str(f).strip()], len((extra_text or "").encode("utf-8"))
    if not raw_list:
        return BundlePlan(total_bytes=extra_b)
    eff_in = max(512, int(cfg["inline_payload_max_bytes"])) if (isinstance(cfg, dict) and cfg.get("inline_payload_max_bytes") is not None and inline_max_bytes == DEFAULT_INLINE_TRANSPORT_BYTES) else int(inline_max_bytes)
    eff_hyb = max(256, int(cfg["hybrid_small_file_inline_bytes"])) if (isinstance(cfg, dict) and cfg.get("hybrid_small_file_inline_bytes") is not None and hybrid_small_file_bytes == DEFAULT_HYBRID_SMALL_FILE_BYTES) else int(hybrid_small_file_bytes)
    seen, entries, bins, total_fb, red_tot = set(), [], [], 0, 0
    from sanitizer import resolve_outbound_path
    for item in raw_list:
        try:
            res_key = str(resolve_outbound_path(item))
        except FileNotFoundError:
            res_key = ""
        except (OSError, ValueError):
            res_key = ""
        if res_key and res_key in seen:
            continue
        red, rc, res, sz, is_b = _read_safe_text(item, (str(item),), err_prefix="Attachment", allow_bin_ext=True)
        if (key := str(res)) in seen:
            continue
        seen.add(key)
        total_fb += sz
        if is_b:
            bins.append(res)
        else:
            red_tot += rc
            blk = f"[BEGIN INLINE ATTACHMENT: {res.name}]\n{str(red).rstrip()}\n[END INLINE ATTACHMENT: {res.name}]"
            entries.append({"idx": len(entries), "path": res, "name": res.name, "redacted": str(red), "block": blk, "block_bytes": len(blk.encode("utf-8")), "hi": res.name.lower() in _HIGH_SIGNAL_CONFIG_NAMES or res.suffix.lower() in _HIGH_SIGNAL_CONFIG_EXTS})
    if not entries and bins:
        return BundlePlan(mode="upload-only", upload_files=list(bins), binary_files=list(bins), total_bytes=total_fb + extra_b, redaction_count=red_tot)
    if (tot_txt := sum(int(e["block_bytes"]) for e in entries) + extra_b) <= eff_in:
        return BundlePlan(mode="hybrid-single-bundle" if bins else "all-inline", inline_text="\n\n".join(e["block"] for e in entries), upload_files=list(bins), inline_files=[e["path"] for e in entries], binary_files=list(bins), total_bytes=(total_fb + extra_b) if bins else tot_txt, inline_bytes=sum(int(e["block_bytes"]) for e in entries), redaction_count=red_tot)
    ibudget, chosen, used_ib = min(eff_hyb, max(0, eff_in - extra_b)), set(), 0
    for it in sorted(entries, key=lambda e: (0 if e["hi"] else 1, int(e["block_bytes"]), int(e["idx"]))):
        if len(chosen) + 1 >= len(entries):
            break
        if used_ib + int(it["block_bytes"]) <= ibudget:
            chosen.add(int(it["idx"]))
            used_ib += int(it["block_bytes"])
    in_e, bun_e, ups, bun_b = [e for e in entries if int(e["idx"]) in chosen], [e for e in entries if int(e["idx"]) not in chosen], [], 0
    if bun_e:
        bp, bun_b = _write_bundle_txt(task_id, [(it["name"], it["redacted"]) for it in bun_e], bundle_dir)
        ups.append(bp)
    return BundlePlan(mode="hybrid-single-bundle", inline_text="\n\n".join(e["block"] for e in in_e), upload_files=[*ups, *bins], inline_files=[e["path"] for e in in_e], bundled_files=[e["path"] for e in bun_e], binary_files=list(bins), total_bytes=total_fb + extra_b, inline_bytes=used_ib, bundled_bytes=bun_b, redaction_count=red_tot)

def _prepare_browser_relay_payload(*, root: Path, task_id: str, prompt_text: str, inbox_meta: Dict[str, Any], extra_attachments: Sequence[Path], transport: str = "compat", inline_max_bytes: int = DEFAULT_INLINE_TRANSPORT_BYTES, project_dir: Optional[Union[str, Path]] = None, files: Sequence[str] = (), instructions_override: Optional[str] = None, writeback_mode: str = "dom", remote_name: Optional[str] = None, sync_repo: Optional[str] = None, allow_dirty: bool = False, bundle_tmp_dir: Optional[Path] = None, snapshots_root: Optional[Path] = None, prefer_gem_slots: bool = True, cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    norm_t = (transport or "compat").strip().lower()
    if norm_t == "github-mcp":
        gh, tproj = _mod("github_mcp"), Path(project_dir).expanduser().resolve() if project_dir else Path.cwd().resolve()
        try:
            ri = gh.inspect_github_repo(tproj, remote_name=remote_name)
            gh.verify_github_mcp_eligibility(ri, sync_repo=sync_repo, allow_dirty=allow_dirty, writeback_mode=writeback_mode, target_files=files)
            instr = (instructions_override or "").strip() or (m.group(1).strip() if (m := re.search(r"## Instructions\n\n([\s\S]*?)(?=\n## (?:Sanitized|Extra Context|Output Contract)\b|$)", prompt_text)) else prompt_text)
            return {"task_text": gh.build_github_mcp_prompt(task_id=task_id, instructions=instr, repo_info=ri, files=files, writeback_mode=writeback_mode, sync_repo=sync_repo, outbox_rel=f"02_OUTBOX/{task_id}.result.md"), "snapshot_path": None, "extra_attachments": [], "attachment_mode": "github-mcp", "transport": "github-mcp", "repo_info": ri}
        except gh.GitHubMCPError as exc:
            raise BridgeError(f"GitHub MCP transport blocked: {exc}") from exc
    snap, extras = _resolve_relay_snapshot_path(root, task_id, inbox_meta, snapshots_root=snapshots_root, prefer_gem_slots=prefer_gem_slots), list(extra_attachments)
    all_att = ([snap] if snap is not None else []) + extras
    if norm_t in ("auto", "inline"):
        eff_max = max(512, int(cfg["inline_payload_max_bytes"])) if (isinstance(cfg, dict) and cfg.get("inline_payload_max_bytes") is not None and inline_max_bytes == DEFAULT_INLINE_TRANSPORT_BYTES) else int(inline_max_bytes)
        raw_b, has_es = len(prompt_text.encode("utf-8")), False
        has_es = bool(extras and raw_b <= eff_max)
        if not extras and (raw_b <= eff_max or norm_t == "inline"):
            return {"task_text": prompt_text, "snapshot_path": None, "extra_attachments": [], "attachment_mode": "inline" if snap is not None else "none", "transport": "inline"}
        if has_es or all_att:
            base = prompt_text if has_es else _build_harness_task_text(prompt_text, snap)
            plan = plan_bundle_attachments(extras if has_es else all_att, extra_text=base, cfg=cfg, inline_max_bytes=eff_max, bundle_dir=bundle_tmp_dir, task_id=task_id)
            comb, ups = (f"{base}\n\n{plan.inline_text}" if plan.inline_text else base), plan.upload_files
            if has_es and (plan.mode == "all-inline" or not ups):
                return {"task_text": comb, "snapshot_path": None, "extra_attachments": [], "attachment_mode": plan.mode if plan.mode != "none" else "inline", "transport": "inline", "bundle_plan": plan}
            if has_es and norm_t == "inline" and len(ups) == 1 and not plan.binary_files and (ups[0].stat().st_size if ups[0].is_file() else 0) + len(comb.encode("utf-8")) <= eff_max:
                return {"task_text": comb + build_inline_attachment_fallback([ups[0]], max_bytes=eff_max)[0], "snapshot_path": None, "extra_attachments": [], "attachment_mode": "inline", "transport": "inline"}
            return {"task_text": comb, "snapshot_path": ups[0] if ups else None, "extra_attachments": ups[1:] if len(ups) > 1 else [], "attachment_mode": plan.mode, "transport": "bundle" if ups else "inline", "bundle_plan": plan}
    if len(all_att) >= 2 and bundle_tmp_dir is not None:
        return {"task_text": _build_harness_task_text(prompt_text, snap), "snapshot_path": _create_single_bundle_attachment(task_id, all_att, bundle_tmp_dir), "extra_attachments": [], "attachment_mode": "single_bundle", "transport": "bundle"}
    return {"task_text": _build_harness_task_text(prompt_text, snap) if all_att else prompt_text, "snapshot_path": snap, "extra_attachments": extras, "attachment_mode": "file" if all_att else "none", "transport": "compat" if norm_t == "compat" else ("bundle" if all_att else "inline")}

def _should_use_warm_pool(*, explicit_warm: bool = False, cold: bool = False) -> bool:
    if cold or (os.environ.get("AGY_BRIDGE_WARM_POOL", "1") == "0" and not explicit_warm):
        return False
    return (fn := getattr(_mod("web_relay"), "relay_via_ego_browser", None)) is not None and (explicit_warm or getattr(fn, "__module__", "") == "web_relay")

def _relay_via_ego_browser(task_id: str, task_text: str, snapshot_path: Optional[Path], extra_attachments: Sequence[Path], assets_out_dir: Optional[Path], gemini_url: str, model: str = "4 Neon", thinking: str = "XHigh", timeout: int = 240, tool_mode: str = "", skill_name: str = "", *, use_warm_pool: Optional[bool] = None, cold: bool = False, strict_warm_pool: bool = False, pool_size: Optional[int] = None) -> Tuple[str, Dict[str, Any]]:
    wr = _mod("web_relay")
    if not hasattr(wr, "relay_via_ego_browser"):
        raise BridgeError("web_relay.relay_via_ego_browser is not available")
    rows = lambda r: _web_rows("Gemini URL", gemini_url, model, r)
    skill_kw: Dict[str, Any] = {"skill_name": skill_name} if skill_name else {}
    if _should_use_warm_pool(explicit_warm=bool(use_warm_pool), cold=cold):
        rd = _mod("relay_daemon")
        try:
            res = rd.relay_via_warm_pool(task_id=task_id, task_text=task_text, snapshot_path=snapshot_path, extra_attachments=extra_attachments, assets_out_dir=assets_out_dir, gemini_url=gemini_url, model=model, thinking=thinking, timeout=timeout, tool_mode=tool_mode, pool_size=pool_size, **skill_kw)
            return _format_result_md(task_id, str(res.get("result_md") or ""), "ego-browser-warm", rows(res)), res
        except (rd.RelayDaemonAuthError, rd.RelayDaemonUploadError, rd.RelayDaemonTimeoutError) as exc:
            _raise_relay_error(exc)
        except rd.RelayDaemonError as exc:
            if strict_warm_pool or getattr(exc, "error_code", "") == "SKILL_NOT_FOUND" or "SKILL_NOT_FOUND" in str(exc):
                _raise_relay_error(exc)
    return _call_web_channel("ego-browser", wr.relay_via_ego_browser, {"task_id": task_id, "task_text": task_text, "snapshot_path": snapshot_path, "extra_attachments": extra_attachments, "assets_out_dir": assets_out_dir, "gemini_url": gemini_url, "model": model, "thinking": thinking, "timeout": timeout, "tool_mode": tool_mode, **skill_kw}, task_id, rows)

def _write_gem_slots(root: Path, slot_map: Mapping[str, str], *, only: Optional[Sequence[str]] = None) -> List[Path]:
    (sdir := root / "06_GEM_SLOTS").mkdir(parents=True, exist_ok=True)
    paths: List[Path] = []
    for sn in (only or GEM_DYNAMIC_SLOT_FILES):
        txt = slot_map[sn]
        _atomic_write_text(sp := sdir / sn, txt if txt.endswith("\n") else txt + "\n")
        paths.append(sp)
    return paths

def _bus_file(root: Path, subdir: str, name: str) -> Path:
    return _ensure_within(root / subdir, root / subdir / name)

def _tel_extra_and_slots(sel_mode: str, cdp_meta: Mapping[str, Any], eff_preset: Optional[str], r_tok: int, local_toks: Optional[int]) -> Tuple[Dict[str, Any], Dict[str, int]]:
    st = _extract_slot_telemetry(cdp_meta)
    et = _telemetry_extra_kwargs(channel=sel_mode, cdp_meta=cdp_meta, preset=eff_preset, reingest_saved_tokens=r_tok, local_tokens=local_toks)
    return {k: v for k, v in et.items() if k != "reingest_saved_tokens_est"}, st
def _reset_dynamic_gem_slots(root: Path, remote: str, sync: bool) -> List[Path]:
    paths = _write_gem_slots(root, GEM_IDLE_PLACEHOLDERS)
    _rclone_sync(sync, remote, mkdirs=("06_GEM_SLOTS",), copies=[(p, f"06_GEM_SLOTS/{p.name}") for p in paths])
    return paths

def _load_bus_state(root: Path, remote: str, sync: bool) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    lp, mp = root / "00_STATE" / "LEASE.json", root / "00_STATE" / "MANIFEST.json"
    sync and (_rclone_pull_if_newer(f"{remote}/00_STATE/LEASE.json", lp), _rclone_pull_if_newer(f"{remote}/00_STATE/MANIFEST.json", mp))
    return _read_json(lp, default=_default_lease()), _read_json(mp, default=_default_manifest())

def cmd_init(args: argparse.Namespace) -> Dict[str, Any]:
    root, remote, sync, skip_r = _bus_ctx(args)
    lp, mp, sp_md = root / "00_STATE" / "LEASE.json", root / "00_STATE" / "MANIFEST.json", root / "05_SCHEDULED" / "SCHEDULED_TEMPLATES.md"
    sync and ([_rclone_mkdir(f"{remote}/{d}") for d in BUS_DIRS], None if args.force else (_rclone_pull_if_newer(f"{remote}/00_STATE/LEASE.json", lp), _rclone_pull_if_newer(f"{remote}/00_STATE/MANIFEST.json", mp)))
    _atomic_write_text(root / "00_STATE" / "PROTOCOL.md", PROTOCOL_MD)
    (args.force or not lp.is_file()) and _atomic_write_json(lp, _default_lease())
    (args.force or not mp.is_file()) and _atomic_write_json(mp, _default_manifest())
    _atomic_write_text(sp_md, SCHEDULED_TEMPLATES_MD)
    _atomic_write_text(gp := root / "06_GEM_SLOTS" / "01_PROTOCOL.txt", PROTOCOL_MD)
    slots = [gp]
    for sn in GEM_DYNAMIC_SLOT_FILES:
        (args.force or not (sp := root / "06_GEM_SLOTS" / sn).is_file()) and _atomic_write_text(root / "06_GEM_SLOTS" / sn, GEM_IDLE_PLACEHOLDERS[sn])
        slots.append(root / "06_GEM_SLOTS" / sn)
    _rclone_sync(sync, remote, dirs=((root / "00_STATE", "00_STATE"),), copies=[(sp_md, "05_SCHEDULED/SCHEDULED_TEMPLATES.md"), *((p, f"06_GEM_SLOTS/{p.name}") for p in slots)])
    return _with_skip({"status": "OK", "command": "init", "bridge_root": str(root), "remote": remote, "synced": sync, "folders": [str(root / d) for d in BUS_DIRS], "scheduled_templates": str(sp_md), "gem_slots": [str(p) for p in slots]}, skip_r)

def cmd_status(args: argparse.Namespace) -> Dict[str, Any]:
    root, remote, sync, skip_r = _bus_ctx(args)
    lease, manifest = _load_bus_state(root, remote, sync)
    return _with_skip({"status": "OK", "command": "status", "bridge_root": str(root), "remote": remote, "synced": sync, "lease": lease, "manifest_summary": {k: manifest.get(k, 0) for k in ("total_tasks", "completed_tasks", "cumulative_estimated_saved_tokens")}, "pending_inbox": sorted(p.stem for p in (root / "01_INBOX").glob("*.md")), "pending_outbox": sorted(p.name for p in (root / "02_OUTBOX").glob("*.result.md"))}, skip_r)

def cmd_unlock(args: argparse.Namespace) -> Dict[str, Any]:
    root, remote, sync, skip_r = _bus_ctx(args)
    with _bridge_state_lock(root):
        prev = _read_json(lp := root / "00_STATE" / "LEASE.json", default=_default_lease())
        new_lease = {**_default_lease(), "previous_holder": prev.get("holder"), "previous_task_id": prev.get("task_id"), "unlocked_at": _utc_now_iso(), "unlock_reason": args.reason or "manual_unlock"}
        _atomic_write_json(lp, new_lease)
        _rclone_sync(sync, remote, mkdirs=("00_STATE",), copies=((lp, "00_STATE/LEASE.json"),))
        resets = _reset_dynamic_gem_slots(root, remote, sync)
    return _with_skip({"status": "OK", "command": "unlock", "bridge_root": str(root), "remote": remote, "synced": sync, "lease": new_lease, "gem_slots_reset": [str(p) for p in resets]}, skip_r)

def _is_snapshot_noise_rel_path(rel_path: str) -> Tuple[bool, str]:
    import fnmatch
    norm = rel_path.replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    if not (norm := norm.lstrip("/")):
        return True, "empty_path"
    parts = [p for p in norm.split("/") if p]
    if hit := next((p for p in parts if p in SNAPSHOT_EXCLUDED_DIRS), None):
        return True, f"excluded_dir:{hit}"
    if (low := parts[-1].lower()) in SNAPSHOT_EXCLUDED_FILE_NAMES:
        return True, f"excluded_noise_file:{parts[-1]}"
    return (True, f"excluded_noise_pattern:{pat}") if (pat := next((g for g in SNAPSHOT_EXCLUDED_FILE_GLOBS if fnmatch.fnmatch(low, g)), None)) else (False, "")

def _is_broad_unscoped_root(rproj: Path) -> bool:
    try:
        rp = Path(rproj).expanduser().resolve()
    except OSError:
        return False
    if rp.parent == rp:
        return True
    for raw in _BROAD_UNSCOPED_ROOT_PATHS:
        with contextlib.suppress(OSError):
            if rp == Path(raw).resolve():
                return True
    with contextlib.suppress(RuntimeError, OSError):
        if rp == Path.home().resolve() and not (rp / ".git").exists():
            return True
    return False

def _resolve_snapshot_walk_limits(max_walk_entries: Optional[int], max_walk_seconds: Optional[float]) -> Tuple[int, float]:
    me = 25000
    if max_walk_entries is not None:
        me = max(1, int(max_walk_entries))
    elif raw_e := os.environ.get("AGY_BRIDGE_SNAPSHOT_MAX_ENTRIES", "").strip():
        with contextlib.suppress(ValueError):
            me = max(1, int(raw_e))
    ms = 10.0
    if max_walk_seconds is not None:
        ms = max(0.0, float(max_walk_seconds))
    elif raw_s := os.environ.get("AGY_BRIDGE_SNAPSHOT_MAX_WALK_S", "").strip():
        with contextlib.suppress(ValueError):
            ms = max(0.0, float(raw_s))
    return me, ms

def _build_project_snapshot(*, project_dir: Path, snapshots_root: Path, file_specs: Optional[Sequence[str]] = None, include_diff: bool = False, max_snapshot_kb: int = 512, max_walk_entries: Optional[int] = None, max_walk_seconds: Optional[float] = None):
    build_snap, parse_specs, is_excl = _mod("build_clean_snapshot"), _mod("parse_file_specs"), _mod("is_excluded_rel_path")
    if not (rproj := Path(project_dir).expanduser().resolve()).is_dir():
        return build_snap(project_dir=project_dir, snapshots_root=snapshots_root, file_specs=file_specs, include_diff=include_diff, max_snapshot_kb=max_snapshot_kb)
    excl_rec, excl_roots, kept, truncated_reason = [], [], [], ""
    if pspecs := parse_specs(file_specs):
        for spec in pspecs:
            try:
                rel = (Path(spec).resolve() if Path(spec).is_absolute() else (rproj / spec).resolve()).relative_to(rproj).as_posix()
                ne, nr = _is_snapshot_noise_rel_path(rel)
                excl_rec.append({"path": rel, "reason": nr}) if ne else kept.append(spec)
            except ValueError:
                kept.append(spec)
    elif not include_diff and _is_broad_unscoped_root(rproj):
        return _mod("SnapshotResult")(
            repo_name=rproj.name or rproj.anchor or "root",
            snapshot_dir=None,
            snapshot_md_path=None,
            diff_path=None,
            meta_path=None,
            included_files=[],
            excluded_files=[{"path": ".", "reason": "broad_unscoped_root_skipped"}],
            omitted_budget_files=[],
            redaction_count=0,
            snapshot_bytes=0,
            diff_bytes=0,
            snapshot_text="",
            diff_text="",
        )
    else:
        rsnaps = Path(snapshots_root).expanduser().resolve()
        skip_r = [c for c in (rsnaps, rsnaps.parent) if c != rproj and (c == rproj or str(c).startswith(str(rproj) + os.sep))]
        max_entries, max_secs = _resolve_snapshot_walk_limits(max_walk_entries, max_walk_seconds)
        walk_entries, walk_t0 = 0, time.monotonic()
        for dirpath, dirnames, filenames in os.walk(rproj, followlinks=False):
            if time.monotonic() - walk_t0 >= max_secs:
                truncated_reason = f"walk_time_cap:{max_secs:.2f}s"
                break
            cur, kdirs = Path(dirpath), []
            for d in sorted(dirnames):
                walk_entries += 1
                if d in SNAPSHOT_EXCLUDED_DIRS:
                    excl_roots.append(dp := cur / d)
                    excl_rec.append({"path": dp.relative_to(rproj).as_posix(), "reason": f"excluded_dir:{d}"})
                elif not any((dr := (cur / d).resolve()) == sr or sr in dr.parents for sr in skip_r):
                    kdirs.append(d)
                if walk_entries >= max_entries:
                    truncated_reason = f"walk_entry_cap:{max_entries}"
                    break
            dirnames[:] = [] if truncated_reason else kdirs
            if truncated_reason:
                break
            for fname in sorted(filenames):
                if time.monotonic() - walk_t0 >= max_secs:
                    truncated_reason = f"walk_time_cap:{max_secs:.2f}s"
                    break
                walk_entries += 1
                rel = (fp := cur / fname).relative_to(rproj).as_posix()
                if fp.is_symlink():
                    excl_rec.append({"path": rel, "reason": "symlink_skipped"})
                elif bad := next((r for fl, r in (_is_snapshot_noise_rel_path(rel), is_excl(rel)) if fl), None):
                    excl_rec.append({"path": rel, "reason": bad})
                else:
                    kept.append(rel)
                if walk_entries >= max_entries:
                    truncated_reason = f"walk_entry_cap:{max_entries}"
                    break
            if truncated_reason:
                break
        kept.sort()
    res = build_snap(project_dir=rproj, snapshots_root=snapshots_root, file_specs=(kept or ["."]), include_diff=include_diff, max_snapshot_kb=max_snapshot_kb, exclude_roots=excl_roots or None)
    if not kept:
        res.excluded_files = [it for it in res.excluded_files if it.get("path") != "."]
    if truncated_reason:
        excl_rec.append({"path": ".", "reason": f"snapshot_walk_truncated:{truncated_reason}"})
        note = f"\n> Note: Snapshot walk truncated ({truncated_reason}); pass explicit files=... for targeted inspection.\n"
        res.snapshot_text = res.snapshot_text.rstrip() + "\n" + note
        res.snapshot_bytes = len(res.snapshot_text.encode("utf-8"))
        if res.snapshot_md_path and res.snapshot_md_path.is_file():
            _atomic_write_text(res.snapshot_md_path, res.snapshot_text)
    if excl_rec:
        res.excluded_files.extend(excl_rec)
        if res.meta_path and res.meta_path.is_file():
            with contextlib.suppress(Exception):
                if isinstance(meta := json.loads(res.meta_path.read_text(encoding="utf-8")), dict):
                    meta["excluded_files_count"], meta["excluded_files"] = len(res.excluded_files), res.excluded_files[:200]
                    if truncated_reason:
                        meta["walk_truncated"] = truncated_reason
                    _atomic_write_text(res.meta_path, json.dumps(meta, indent=2, ensure_ascii=False) + "\n")
    return res

def _load_context_bundle_inputs(root: Path, snapshots_root: Path, *, project: Optional[str], files: Optional[Sequence[str]], diff: bool, max_snapshot_kb: int, extra_context: Optional[str], from_brain: Optional[str], brain_max_kb: int, brain_turns: int, need_snapshot: bool = True) -> Dict[str, Any]:
    del root
    snap_res, repo_name, snap_txt, diff_txt, extra_txt, snap_b, diff_b, red_c, snap_note = None, None, "", "", "", 0, 0, 0, ""
    if need_snapshot:
        if project:
            rproj = Path(project).expanduser().resolve()
            if not files and not diff and _is_broad_unscoped_root(rproj):
                repo_name = rproj.name or rproj.anchor or "root"
                snap_note = f"Snapshot skipped for broad unscoped root ({rproj}); pass files=... or diff=True to scope."
            else:
                snap_res = _build_project_snapshot(project_dir=Path(project), snapshots_root=snapshots_root, file_specs=list(files) if files else None, include_diff=bool(diff), max_snapshot_kb=int(max_snapshot_kb))
                repo_name, snap_txt, diff_txt, snap_b, diff_b, red_c = snap_res.repo_name, snap_res.snapshot_text, snap_res.diff_text, snap_res.snapshot_bytes, snap_res.diff_bytes, snap_res.redaction_count
        elif files or diff:
            raise BridgeError("--files and --diff require --project <repo_dir>")
        if extra_context:
            extra_txt, er = _load_extra_context_text(extra_context)
            red_c += er
    elif project:
        repo_name = Path(project).expanduser().resolve().name
    if from_brain:
        bh_mod = _mod("brain_handoff")
        try:
            bh = bh_mod.build_brain_handoff(from_brain, project_dir=project, max_bytes=int(brain_max_kb or 16) * 1024, max_turns=int(brain_turns or 6))
        except bh_mod.BrainHandoffError as exc:
            raise BridgeError(f"Brain handoff failed: {exc}") from exc
        extra_txt, red_c = (f"{extra_txt.rstrip()}\n\n{bh['handoff_md']}".strip() if extra_txt.strip() else bh["handoff_md"]), red_c + int(bh.get("redaction_count") or 0)
    return {"snapshot_res": snap_res, "repo_name": repo_name, "snapshot_text": snap_txt, "diff_text": diff_txt, "extra_text": extra_txt, "snapshot_bytes": snap_b, "diff_bytes": diff_b, "redaction_count": red_c, "snapshot_note": snap_note}

def cmd_pack(args: argparse.Namespace) -> Dict[str, Any]:
    root, remote, sync, skip_r = _bus_ctx(args)
    exp_r = _has_explicit_remote(args)
    with _bridge_state_lock(root):
        lp = root / "00_STATE" / "LEASE.json"
        pull_warn: Optional[str] = None
        if sync and not exp_r:
            _, pull_warn = _run_optional_sync(lambda: _load_bus_state(root, remote, True), explicit_remote=False)
            holder = _read_json(lp, default=_default_lease()).get("holder", "idle")
        else:
            holder = _load_bus_state(root, remote, sync)[0].get("holder", "idle")
        if holder != "idle" and not args.force:
            raise BridgeError(f"Lease is currently held by '{holder}'. Run `agy-bridge collect --task-id ...` or `agy-bridge unlock` first (or pass --force).")
        ctx = _load_context_bundle_inputs(root, root / "04_SNAPSHOTS", project=args.project, files=args.files, diff=bool(args.diff), max_snapshot_kb=args.max_snapshot_kb, extra_context=getattr(args, "extra_context", None), from_brain=getattr(args, "from_brain", None), brain_max_kb=int(getattr(args, "brain_max_kb", 16) or 16), brain_turns=int(getattr(args, "brain_turns", 6) or 6))
        task_id, (red_instr, ir) = _validate_task_id(_generate_task_id(args.type)), _mod("redact_text")(args.instructions)
        red_cnt, synth = ctx["redaction_count"] + ir, _effective_synthetic(bool(getattr(args, "synthetic", False)))
        prelim = _build_inbox_document(task_id, args.type, args.title, args.model, args.thinking, red_instr, 0, ctx["repo_name"], ctx["snapshot_text"], ctx["diff_text"], ctx["extra_text"], synth)
        est_saved = _estimate_saved_tokens(ctx["snapshot_bytes"], ctx["diff_bytes"], len(prelim.encode("utf-8")), args.type, context_text=prelim)
        inbox_doc = _build_inbox_document(task_id, args.type, args.title, args.model, args.thinking, red_instr, est_saved, ctx["repo_name"], ctx["snapshot_text"], ctx["diff_text"], ctx["extra_text"], synth)
        agy_lease = {"version": BRIDGE_VERSION, "holder": "agy", "task_id": task_id, "task_type": args.type, "model": args.model, "thinking": args.thinking, "locked_at": (now_iso := _utc_now_iso()), "updated_at": now_iso, "forced_override": bool(args.force and holder != "idle"), "note": "Packing task into 01_INBOX and 06_GEM_SLOTS"}
        _atomic_write_json(lp, agy_lease)
        _atomic_write_text(inbox_path := _ensure_within(root / "01_INBOX", root / "01_INBOX" / f"{task_id}.md"), inbox_doc)
        hs, hd, he = bool(ctx["snapshot_text"].strip()), bool(ctx["diff_text"].strip()), bool(ctx["extra_text"].strip())
        gem_dir = root / "06_GEM_SLOTS"
        if proto_new := not (gem_proto := gem_dir / "01_PROTOCOL.txt").is_file():
            _atomic_write_text(gem_proto, PROTOCOL_MD)
        act_slot = _build_active_task_slot(task_id, args.type, args.title, args.model, args.thinking, red_instr, est_saved, ctx["repo_name"], hs, hd, he, synth)
        slot_c = {"02_ACTIVE_TASK.txt": act_slot, "03_CODE_SNAPSHOT.txt": ctx["snapshot_text"] if hs else GEM_IDLE_PLACEHOLDERS["03_CODE_SNAPSHOT.txt"], "04_LATEST_DIFF.txt": ctx["diff_text"] if hd else "(no diff requested)\n", "05_CONTEXT_EXTRA.txt": ctx["extra_text"] if he else GEM_IDLE_PLACEHOLDERS["05_CONTEXT_EXTRA.txt"]}
        updated_slots = _write_gem_slots(root, slot_c)
        _atomic_write_json(lp, gem_lease := {**agy_lease, "holder": "gemini", "updated_at": _utc_now_iso(), "note": "Waiting for Gemini / relay to write 02_OUTBOX/<taskId>.result.md"})
        snap_res = ctx["snapshot_res"]
        pack_dirs = ((snap_res.snapshot_dir, f"04_SNAPSHOTS/{snap_res.repo_name}"),) if (snap_res and snap_res.snapshot_dir) else ()
        pack_copies = [(inbox_path, f"01_INBOX/{task_id}.md"), *(([(gem_proto, "06_GEM_SLOTS/01_PROTOCOL.txt")] if proto_new else ())), *((sp, f"06_GEM_SLOTS/{sp.name}") for sp in updated_slots), (lp, "00_STATE/LEASE.json")]
        pack_ops = [{"kind": "mkdir", "dst": d} for d in ("00_STATE", "01_INBOX", "04_SNAPSHOTS", "06_GEM_SLOTS")] + [{"kind": "copydir", "src": str(s), "dst": d} for s, d in pack_dirs] + [{"kind": "copyto", "src": str(s), "dst": d} for s, d in pack_copies]
        synced_ok, push_warn = _run_optional_sync(lambda: _rclone_sync(True, remote, mkdirs=("00_STATE", "01_INBOX", "04_SNAPSHOTS", "06_GEM_SLOTS"), dirs=pack_dirs, copies=pack_copies), explicit_remote=exp_r, root=root, remote=remote, deferred_ops=pack_ops) if sync else (False, None)
        sync_warn = push_warn or pull_warn
        _record_telemetry_event(root, event_type="pack", task_id=task_id, task_type=args.type, repo_name=ctx["repo_name"] or "", channel="pack", web_model=args.model, thinking_level=args.thinking, raw_input_bytes=len(inbox_doc.encode("utf-8")), raw_input_tokens_est=_estimate_text_tokens(inbox_doc), condensed_result_bytes=0, condensed_result_tokens_est=0, latency_s=0.0, status="ok", synthetic=synth, note=args.title, **_extract_correlation_kwargs(args))
        return _with_sync_info({"status": "OK", "command": "pack", "taskId": task_id, "type": args.type, "title": args.title, "model": args.model, "thinking": args.thinking, "synthetic": synth, "inbox_path": str(inbox_path), "snapshot_dir": str(snap_res.snapshot_dir) if snap_res and snap_res.snapshot_dir else None, "included_files": len(snap_res.included_files) if snap_res else 0, "excluded_files": len(snap_res.excluded_files) if snap_res else 0, "extra_context_bytes": len(ctx["extra_text"].encode("utf-8")) if he else 0, "redaction_count": red_cnt, "estimated_saved_tokens": est_saved, "synced": bool(synced_ok and pull_warn is None), "gem_slots_updated": [str(p) for p in updated_slots], "web_gemini_prompt": _build_web_gemini_prompt(task_id, args.title, hs, hd, he), "lease": gem_lease, "next_steps": [f"agy-bridge relay --task-id {task_id} --mode auto", f"agy-bridge pull-doc --task-id {task_id} --latest --collect", f"agy-bridge submit --task-id {task_id} --clipboard", f"agy-bridge collect --task-id {task_id}"]}, skip_r, sync_warn)

_read_user_guard_config_raw = lambda: load_guard_config_file()

def _effective_local_llm_auto(cfg: Optional[Dict[str, Any]]) -> Optional[bool]:
    if (raw := os.environ.get("AGY_BRIDGE_LOCAL_LLM_AUTO", "").strip().lower()) in ("1", "true", "yes", "on"):
        return True
    return False if raw in ("0", "false", "no", "off") else (bool(cfg["local_llm_auto"]) if (isinstance(cfg, dict) and cfg.get("local_llm_auto") is not None) else None)

def _apply_poteto_preset_if_active(instructions: str, *, preset: Optional[str], compact: Optional[bool], task_type: str, cfg: Optional[Dict[str, Any]] = None) -> Tuple[str, Optional[str], bool]:
    if preset is None and compact is None and not (isinstance(cfg, dict) and bool(cfg.get("compact_output_default", False))):
        return instructions, None, False
    eff_c = True if compact is None else bool(compact)
    if (pp := _mod("prompt_presets")) is not None and hasattr(pp, "apply_poteto_preset"):
        return pp.apply_poteto_preset(instructions, preset=preset, compact=eff_c, task_type=task_type), preset, eff_c
    parts = [instructions.rstrip(), *([f"\n[POTETO PRESET: {preset}]\nState end-state wish, constraints, exact file:line symbols, and VERIFY commands."] if preset else ()), *(["\n[COMPACT OUTPUT CONTRACT]\n- Cite exact file:line + symbol. No filler/greetings.\n- Use terse bullets or minimal diffs and end with `VERIFY:` commands."] if (eff_c and "[COMPACT OUTPUT CONTRACT]" not in instructions) else ())]
    return "\n".join(parts).strip(), preset, eff_c

_GENERIC_AUTO_LABELS = frozenset(("", "auto", "default", "\u81ea\u52a8", "\u81ea\u52d5"))
_estimate_reingest_saved_tokens = lambda orig, dig, sc: 0 if (sc <= 0 or (ot := _estimate_text_tokens(orig)) <= 0) else min(ot, max(1, d if (d := ot - _estimate_text_tokens(dig)) > 0 else max(1, (int(sc) + 3) // 4)))

def _resolve_effective_used_model(requested_model: Optional[str], reported_model: Optional[str]) -> Tuple[str, bool, str]:
    req, rep = str(requested_model or "").strip(), str(reported_model or "").strip()
    if req.lower() not in _GENERIC_AUTO_LABELS:
        if rep.lower() in _GENERIC_AUTO_LABELS:
            return req, bool(rep), rep
        return (rep, False, rep) if rep.lower() == req.lower() else (rep, True, rep)
    return (rep or req or "auto"), False, rep

_derive_pool_name = lambda ch: c if (c := str(ch or "").strip().lower()) in ("local-llm", "http-api", "response-cache") else "web-gemini"

def _telemetry_extra_kwargs(*, channel: str, cdp_meta: Optional[Mapping[str, Any]], preset: Optional[str], reingest_saved_tokens: int, local_tokens: Optional[int] = None) -> Dict[str, Any]:
    extra: Dict[str, Any] = {"pool": _derive_pool_name(channel), **({"reingest_saved_tokens_est": int(reingest_saved_tokens)} if reingest_saved_tokens > 0 else {}), **({"preset": str(preset)} if preset else {}), **({"local_llm_tokens_est": int(local_tokens)} if (local_tokens is not None and channel == "local-llm") else {})}
    if isinstance(cdp_meta, Mapping):
        for k in ("account_index", "cascade_hops"):
            if cdp_meta.get(k) is not None:
                with contextlib.suppress(TypeError, ValueError):
                    extra[k] = int(cdp_meta[k])
        if "warm_pool" in cdp_meta or "warm_hit" in cdp_meta:
            extra["warm_pool"] = bool(cdp_meta.get("warm_pool") or cdp_meta.get("warm_hit"))
    return extra

def _compact_reingest_if_needed(result_md: str, *, result_path: Path, full_stdout: bool, cfg: Optional[Dict[str, Any]] = None) -> Tuple[str, int]:
    eff = cfg if isinstance(cfg, dict) else {}
    rmode = str(eff.get("reingest_mode") or "structured_digest").strip().lower()
    try:
        max_c = max(500, int(eff.get("reingest_max_chars") or 6000))
    except (TypeError, ValueError):
        max_c = 6000
    if full_stdout or rmode == "full":
        return result_md, 0
    if (pp := _mod("prompt_presets")) is not None and hasattr(pp, "compact_for_agy_reingest"):
        comp = pp.compact_for_agy_reingest(result_md, result_path=str(result_path), max_chars=max_c, mode=rmode)
        return str(comp.get("text") or result_md), int(comp.get("saved_chars") or 0)
    if len(result_md) <= max_c:
        return result_md, 0
    hb, tb = allocate_waterfill_budgets([min(2400, len(result_md)), min(1200, len(result_md))], max(320, int(max_c * 0.70)))
    head, tail = trim_text_at_line_boundary(result_md, max(200, hb)).rstrip(), result_md[-max(120, tb):].lstrip()
    hd = [ln.strip() for ln in result_md.splitlines() if ln.lstrip().startswith(("# ", "## "))][:20]
    idx = ("## Headings\n" + "\n".join(f"- {h}" for h in hd) + "\n\n") if hd else ""
    digest = f"{head}\n\n...\n\n{idx}## Tail Excerpt\n{tail}\n\n[Full output archived at {result_path}]\n"
    return digest, max(0, len(result_md) - len(digest))

_resolve_configured_account_urls = lambda cfg=None: list(pr.resolve_account_urls(cfg or {})) if ((pr := _mod("pool_router")) is not None and hasattr(pr, "resolve_account_urls")) else [(None, DEFAULT_GEMINI_APP_URL)]
_check_http_api_pool_status = lambda cfg=None: pr.check_http_api_available(cfg or {}) if ((pr := _mod("pool_router")) is not None and hasattr(pr, "check_http_api_available")) else (False, {"enabled": False, "has_key": False, "key_env": "AGY_GEMINI_API_KEY", "base_url": "", "model": "gemini-2.5-pro"})

def _relay_via_http_api_channel(task_id: str, prompt_text: str, *, model: Optional[str], cfg: Optional[Dict[str, Any]], timeout: int) -> Tuple[str, Dict[str, Any]]:
    avail, info = _check_http_api_pool_status(eff := cfg if isinstance(cfg, dict) else {})
    if not avail:
        if str(info.get("reason") or "").startswith("billing_cooldown_402"):
            raise BridgeError(f"HTTP API pool is in billing cooldown after HTTP 402 ({int(round(float(info.get('billing_cooldown_remaining_s') or 0.0)))}s remaining; rotate {info.get('key_env')} or top up prepayment credits).")
        raise BridgeError(f"HTTP API pool is disabled or API key env var is unset (api_pool_enabled={info.get('enabled')}, key_env={info.get('key_env')}).")
    if (pr := _mod("pool_router")) is None or not hasattr(pr, "relay_via_http_api"):
        raise BridgeError("pool_router module is required for --mode http-api execution")
    api_m, t0 = (model if (model and "gemini" in model.lower()) else str(eff.get("api_pool_model") or "gemini-2.5-pro").strip()), time.monotonic()
    if not (raw_c := str(pr.relay_via_http_api(prompt_text, base_url=str(info.get("base_url") or eff.get("api_pool_base_url") or "https://generativelanguage.googleapis.com").strip(), api_key=os.environ.get(str(info.get("key_env") or "AGY_GEMINI_API_KEY"), "").strip(), model=api_m, timeout_s=float(timeout), cfg=eff) or "").strip()):
        raise BridgeError("http-api returned empty completion text")
    lat = round(max(0.0, time.monotonic() - t0), 3)
    return _format_result_md(task_id, raw_c, "http-api", [("Model", api_m), ("Latency", f"{lat}s")]), {"channel": "http-api", "selected_model": api_m, "fallback_used": False, "latency_s": lat}

_HARNESS_DAEMON_ERROR_TOKENS = ("daemon", "didn't come up", "browser-harness relay failed", "waiting for the daemon", "connection refused", "socket")
_is_harness_daemon_error = lambda exc: any(tok in str(exc or "").lower() for tok in _HARNESS_DAEMON_ERROR_TOKENS)

def _pool_compat_call(fn: Any, *args: Any, optional: Dict[str, Any], **required: Any) -> Any:
    import inspect
    kw = dict(required)
    with contextlib.suppress(TypeError, ValueError):
        sig = inspect.signature(fn)
        has_vk = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        added = [k for k, v in optional.items() if v is not None and (has_vk or k in sig.parameters)]
        kw.update({k: optional[k] for k in added})
        try:
            return fn(*args, **kw)
        except TypeError:
            [kw.pop(k, None) for k in added]
    return fn(*args, **kw)

_acquire_account_lease_compat = lambda root, *, is_heavy, has_attachments, cfg, exclude_urls, model: _pool_compat_call(_mod("pool_router").acquire_web_account_lease, root, optional={"model": model}, is_heavy=is_heavy, has_attachments=has_attachments, cfg=cfg, exclude_urls=exclude_urls)
_release_account_lease_compat = lambda root, leased_url, *, is_heavy, lease_id: _pool_compat_call(_mod("pool_router").release_web_account_lease, root, leased_url, optional={"lease_id": lease_id}, is_heavy=is_heavy)
_record_account_outcome_compat = lambda root, account_url, *, outcome, cfg, model, leased=None: _pool_compat_call(_mod("pool_router").record_account_outcome, root, account_url, optional={"model": model, "leased": leased}, outcome=outcome, cfg=cfg)

def _finalize_channel_result(*, res_md: str, meta: Optional[Mapping[str, Any]], hop_model: str, channel: str, cascade_hops: int, root: Path, cfg: Dict[str, Any], inline_fallback_note: Optional[str], acct_idx: Optional[int] = None, attempt_url: Optional[str] = None, leased_url: Optional[str] = None, failover_from: Optional[str] = None, failover_reason: Optional[str] = None, record_outcome: bool = False, force_fallback: bool = False) -> Tuple[str, Dict[str, Any], str, str, str]:
    out_meta = {**dict(meta or {}), "cascade_hops": cascade_hops, **({"fallback_used": True} if (force_fallback or cascade_hops > 0) else {}), **({"channel_failover_from": failover_from, "channel_failover_reason": failover_reason or ""} if failover_from else {})}
    acct_idx is not None and "account_index" not in out_meta and out_meta.__setitem__("account_index", acct_idx)
    attempt_url and "gemini_url" not in out_meta and out_meta.__setitem__("gemini_url", attempt_url)
    inline_fallback_note and (res_md := _annotate_inline_fallback_md(res_md, inline_fallback_note))
    if record_outcome and (ou := leased_url or attempt_url) and (pr := _mod("pool_router")) and hasattr(pr, "record_account_outcome"):
        with contextlib.suppress(Exception):
            _record_account_outcome_compat(root, ou, outcome="ok", cfg=cfg, model=str(hop_model), leased=bool(leased_url))
    used_m, mismatch, raw_ui = _resolve_effective_used_model(hop_model, out_meta.get("selected_model"))
    mismatch and out_meta.update({"model_mismatch": True, "reported_model_raw": raw_ui})
    return res_md, out_meta, used_m, channel, ("inline_fallback" if inline_fallback_note else "")

_local_llm_probe_ok = lambda eff_u, cfg: pr.probe_local_llm_cached(eff_u, ttl_s=float(cfg.get("local_llm_health_ttl_s") or 30.0), api_key_env=(str(cfg.get("local_llm_api_key_env") or "").strip() or None))[0] if (_is_local_llm_reachable.__module__ == __name__ and (pr := _mod("pool_router")) and hasattr(pr, "probe_local_llm_cached")) else _is_local_llm_reachable(eff_u)

_CHANNEL_ADAPTERS = {
    "local-llm": lambda **k: (_relay_via_local_llm(task_id=k["task_id"], prompt_text=k["task_text"], llm_url=k["llm_url"], llm_model=k["llm_model"], timeout=k["timeout"], cfg=k["cfg"]), {}),
    "http-api": lambda **k: _relay_via_http_api_channel(k["task_id"], k["task_text"], model=k["model"], cfg=k["cfg"], timeout=k["timeout"]),
    "browser-harness": lambda **k: _relay_via_browser_harness(task_id=k["task_id"], task_text=k["task_text"], snapshot_path=k["snapshot_path"], gemini_url=str(k.get("attempt_url") or DEFAULT_GEMINI_APP_URL), model=str(k["model"]), thinking=str(k["thinking"]), timeout=k["timeout"], extra_attachments=k["extra_attachments"], wait_allow_seconds=k["wait_allow_seconds"], upload_timeout=k["upload_timeout"], debug_upload=k["debug_upload"], bridge_root=k["root"], tool_mode=k["tool_mode"], skill_name=k.get("skill_name", ""), assets_out_dir=k["assets_out_dir"], allow_model_cascade=False),
    "ego-browser": lambda **k: _relay_via_ego_browser(task_id=k["task_id"], task_text=k["task_text"], snapshot_path=k["snapshot_path"], extra_attachments=k["extra_attachments"], assets_out_dir=k["assets_out_dir"], gemini_url=str(k.get("attempt_url") or _mod("web_relay").DEFAULT_GEMINI_URL), model=str(k["model"]), thinking=str(k["thinking"]), timeout=k["timeout"], tool_mode=k["tool_mode"], skill_name=k.get("skill_name", ""), use_warm_pool=k["use_warm"], cold=k["cold"], strict_warm_pool=k["strict_warm"], pool_size=k["pool_size"]),
    "cdp": lambda **k: _relay_via_cdp(task_id=k["task_id"], prompt_text=k["task_text"], cdp_url=k["cdp_url"], timeout=k["timeout"], model=str(k["model"]), thinking=str(k["thinking"]), gem_url=k.get("attempt_url"), attachments=([k["snapshot_path"]] if k.get("snapshot_path") is not None else []) + list(k.get("extra_attachments") or ()), wait_allow_seconds=k["wait_allow_seconds"], upload_timeout=k["upload_timeout"], debug_upload=k["debug_upload"], active_port_file=k["active_port_file"]),
}

_STATUS_429_RE = re.compile(r"(?:http|status|code|error)\s*[:=]?\s*429\b|\b429\s+too\s+many", re.IGNORECASE)
_NON_RETRYABLE_AUTH_TOKENS = ("signin_required", "captcha", "challenge", "access_denied")

def resolve_default_timeout_s(model: Optional[str], thinking: Optional[str] = None, *, files_or_diff: bool = False, is_heavy_task: bool = False, is_exec_task: bool = False, tool_mode: str = "") -> int:
    """Return authoritative default timeout (seconds) for a model and thinking level."""
    lm = str(model or "").strip().lower()
    eff_t = thinking if thinking is not None else ("XHigh" if (not lm or "neon" in lm) else "High")
    lt = str(eff_t).strip().lower()
    fd = bool(files_or_diff)
    if "carbon" in lm:
        if lt in ("high", "xhigh", "extra high", "extra-high"):
            base = 420
        elif lt == "medium":
            base = 300
        else:
            base = 360 if fd else 180
    elif "neon" in lm and lt in ("xhigh", "extra high", "extra-high"):
        base = 420
    else:
        is_heavy = ("neon" in lm) or lt in ("xhigh", "extra high", "extra-high")
        if (is_heavy and (lt in ("high", "xhigh", "extra high", "extra-high") or fd)) or (fd and (lt in ("high", "xhigh", "extra high", "extra-high") or "neon" in lm)):
            base = 360
        else:
            base = 240 if (is_heavy_task or is_exec_task or "neon" in lm or "hydrogen" in lm) else 180
    if str(tool_mode or "").strip().lower() == "deep_research":
        return max(600, base)
    return base

def compute_cascade_budget_s(timeout_s: int) -> int:
    """Compute bounded cumulative wall-clock cascade budget across all fallback hops."""
    t = max(15, int(timeout_s))
    if t <= 420:
        return min(max(t + 180, int(t * 1.6)), 600)
    return t + 180

def _is_failover_eligible_error(exc: BaseException) -> Tuple[bool, str]:
    if isinstance(exc, (ValueError, TypeError, KeyError)) or getattr(exc, "code", None) in (-32600, -32601, -32602):
        return False, ""
    wr, msg = _mod("web_relay"), str(exc or "")
    low = msg.lower()
    if any(t in low for t in ("-32602", "invalid argument", "invalid params", "unknown tool")):
        return False, ""
    if "cascade_budget_exhausted" in low:
        return False, "cascade_budget_exhausted"
    for cond, tag in ((isinstance(exc, (BridgeTimeoutError, wr.WebRelayTimeoutError)), "timeout"), (isinstance(exc, wr.WebRelayAuthError) or any(t in low for t in ("auth_missing", "auth_gate", "signin_required", "requires manual login")), "auth_missing"), ("upload_stall" in low or "could not mount compatible" in low or "could not locate compatible" in low, "upload_stall"), (bool(_STATUS_429_RE.search(msg)) or (hasattr(wr, "is_rate_limit_or_challenge_error") and wr.is_rate_limit_or_challenge_error(re.sub(r"\b429\b", "", msg))) or any(t in low for t in ("rate_limit", "rate limit", "quota")), "rate_limit"), ("submit_not_accepted" in low, "submit_not_accepted"), (any(t in low for t in ("upstream gemini", "upstream_error", "soft error", "dead_empty_spinner")), "upstream_error")):
        if cond:
            return True, tag
    return False, ""

def _execute_web_relay_with_failover(**kwargs):
    """Pass private copies, never caller-controlled paths, to browser uploads."""
    from _bridge_util import _atomic_write_bytes
    from sanitizer import read_outbound_bytes, resolve_outbound_path
    import tempfile
    paths = [kwargs["snapshot_path"], *kwargs["extra_attachments"]]
    if not any(paths):
        return _execute_staged_web_relay(**kwargs)
    with tempfile.TemporaryDirectory(prefix="agy_upload_") as tmp:
        copies = []
        for index, path in enumerate(paths):
            if path is None:
                copies.append(None)
                continue
            try:
                source = resolve_outbound_path(Path(path))
                target = Path(tmp) / str(index) / source.name
                _atomic_write_bytes(target, read_outbound_bytes(source), mode=0o600, dir_mode=0o700)
            except (OSError, ValueError) as exc:
                raise BridgeError("Outgoing attachment cannot be staged safely") from exc
            copies.append(target)
        return _execute_staged_web_relay(**{**kwargs, "snapshot_path": copies[0], "extra_attachments": copies[1:]})


def _execute_staged_web_relay(*, root: Path, task_id: str, selected_mode: str, task_text: str, snapshot_path: Optional[Path], extra_attachments: Sequence[Path], target_model: str, target_thinking: str, timeout: int, explicit_gem_url: Optional[str], task_type: str, cfg: Dict[str, Any], cdp_url: str, llm_url: str, llm_model: str, wait_allow_seconds: float, upload_timeout: float, debug_upload: bool, active_port_file: Optional[Path], tool_mode: str, assets_out_dir: Optional[Path], use_warm: bool, cold: bool, strict_warm: bool, pool_size: Optional[int], inline_fallback: bool, prompt_chars: int, has_files_or_diff: bool, allow_cross_pool_fallback: bool, model_explicit: bool = False, skill_name: str = "") -> Tuple[str, Dict[str, Any], str, str, str]:
    wr, pr = _mod("web_relay"), _mod("pool_router")
    account_urls, has_multi = _resolve_configured_account_urls(cfg), bool(not explicit_gem_url and (cfg.get("gemini_account_urls") or cfg.get("gemini_account_indices")))
    is_heavy = wr.is_heavy_model_request(target_model, target_thinking) if hasattr(wr, "is_heavy_model_request") else ("neon" in target_model.lower())
    has_atts, casc_en = bool(snapshot_path is not None or extra_attachments), bool(cfg.get("model_cascade_enabled", True))
    eff_cross_pool = bool(allow_cross_pool_fallback and not str(tool_mode or "").strip() and not str(skill_name or "").strip())
    if casc_en and pr and hasattr(pr, "build_model_cascade"):
        loc_ok = _local_llm_probe_ok(str(cfg.get("local_llm_url") or llm_url or DEFAULT_LLM_URL), cfg) if (eff_cross_pool and not has_files_or_diff and bool(cfg.get("allow_local_heavy_fallback"))) else False
        cascade = list(pr.build_model_cascade(target_model, target_thinking, task_type=task_type, has_files_or_diff=has_files_or_diff, prompt_chars=prompt_chars, local_healthy=loc_ok, api_available=(_check_http_api_pool_status(cfg)[0] if eff_cross_pool else False), cfg=cfg)) or [("web", str(target_model), str(target_thinking))]
    else:
        cascade = [("web", str(target_model), str(target_thinking)), *((("web", m, str(target_thinking)) for m in ("4 Hydrogen",) if m.lower() != str(target_model).strip().lower()) if casc_en else ())]
    tried_urls, dead_urls, hop_errors, cascade_hops, cascade_idx = [], [], [], 0, 0
    last_non_billing_exc: Optional[BaseException] = None
    max_att = min(16, sum(1 if h[0] in ("http-api", "local-llm") else max(1, len(account_urls)) for h in cascade) + 2)
    base_timeout_s = max(15, int(timeout))
    cascade_budget_s = compute_cascade_budget_s(base_timeout_s)
    cascade_start = time.monotonic()
    inline_fb_note, inline_skip_note = None, ""
    cascade_deadline = cascade_start + float(cascade_budget_s)
    single_timeout_deadline = cascade_start + float(base_timeout_s)
    cur_text, cur_snap, cur_extras = task_text, snapshot_path, list(extra_attachments)
    def _raise_ctx(ce: BaseException, *, extra_note: str = "", extra_prior: Optional[str] = None) -> None:
        priors = list(hop_errors[:-1]) if len(hop_errors) > 1 else []
        if extra_prior:
            priors.append(extra_prior)
        notes = ([extra_note] if extra_note else []) + ([inline_skip_note] if inline_skip_note else []) + (["prior_hops: " + "; ".join(priors)] if priors else [])
        if not notes:
            raise ce
        det = f"{ce} [{' | '.join(notes)}]"
        if isinstance(ce, (BridgeTimeoutError, wr.WebRelayTimeoutError)):
            raise type(ce)(det, partial_md=str(getattr(ce, "partial_md", "") or ""), partial_chars=getattr(ce, "partial_chars", None), chat_url=str(getattr(ce, "chat_url", "") or ""), timeout_s=getattr(ce, "timeout_s", None), task_id=str(getattr(ce, "task_id", "") or task_id)) from ce
        raise type(ce)(det) from ce
    def _adv(exc: BaseException, *, is_up: bool, hop_p: str, hop_m: str, att_u: Optional[str], lsd_u: Optional[str]) -> None:
        nonlocal cascade_idx, cascade_hops
        hop_errors.append(f"[{hop_p}/{hop_m}] {type(exc).__name__}: {exc}")
        low_msg = str(exc or "").lower()
        if any(tok in low_msg for tok in _NON_RETRYABLE_AUTH_TOKENS):
            _raise_ctx(exc)
        elig, outc = _is_failover_eligible_error(exc)
        if not elig:
            _raise_ctx(exc)
        if att_u and pr and hasattr(pr, "record_account_outcome"):
            with contextlib.suppress(Exception):
                _record_account_outcome_compat(root, att_u, outcome=(outc or "upload_stall") if is_up else outc, cfg=cfg, model=str(hop_m), leased=bool(lsd_u))
        att_u and (not is_up and outc == "auth_missing" and att_u not in dead_urls) and dead_urls.append(att_u)
        att_u and att_u not in tried_urls and tried_urls.append(att_u)
        now_ts = time.monotonic()
        if outc == "timeout" and now_ts >= single_timeout_deadline:
            _raise_ctx(exc)
        rem_s = cascade_deadline - now_ts
        if rem_s < 90.0:
            _raise_ctx(exc, extra_note=f"cascade_budget_exhausted(remaining={rem_s:.1f}s < 90.0s, elapsed={max(0.0, now_ts - cascade_start):.1f}s/{cascade_budget_s}s, hops={len(hop_errors)})")
        if has_multi and (is_up or outc in ("rate_limit", "auth_missing", "upload_stall", "upstream_error", "submit_not_accepted")) and any(u not in tried_urls and u not in dead_urls for _, u in account_urls):
            cascade_hops += 1
            return
        if (is_up and ("could not mount compatible" in low_msg or "could not locate compatible" in low_msg)) or cascade_idx + 1 >= len(cascade):
            _raise_ctx(exc)
        cascade_idx, cascade_hops = cascade_idx + 1, cascade_hops + 1
        tried_urls.clear()
    def _harness_fallback(orig_exc: BaseException, hop_m: str, hop_th: str, att_u: Optional[str], a_idx: Optional[int], lsd_u: Optional[str], hop_tmo: int) -> Tuple[str, Dict[str, Any], str, str, str]:
        if str(tool_mode or "").strip() or str(skill_name or "").strip():
            raise orig_exc
        errs, rsn, cdp_ov = [], str(orig_exc)[:200], getattr(wr, "relay_via_cdp", None)
        eff_u, eff_m = str(cfg.get("local_llm_url") or llm_url or DEFAULT_LLM_URL), str(cfg.get("local_llm_model") or llm_model or DEFAULT_LLM_MODEL)
        fb_m = str(target_model) if (model_explicit and str(target_model).strip().lower() not in ("", "4 neon", "4 carbon", "4 hydrogen", "pro", "fast", "thinking", "flash")) else None
        for ch in ("cdp", "http-api", "local-llm"):
            try:
                if ch == "cdp":
                    if not (getattr(_relay_via_cdp, "__module__", __name__) != __name__ or (callable(cdp_ov) and getattr(cdp_ov, "__module__", "") != "web_relay") or (_playwright_available() and _probe_cdp_reachable(cdp_url, active_port_file=active_port_file))):
                        errs.append("cdp: unavailable")
                        continue
                    all_a = ([cur_snap] if cur_snap is not None else []) + list(cur_extras)
                    if callable(cdp_ov) and getattr(_relay_via_cdp, "__module__", __name__) == __name__:
                        rcdp = dict(cdp_ov(task_id=task_id, prompt_text=cur_text, cdp_url=cdp_url, timeout=hop_tmo, model=hop_m, thinking=hop_th, gem_url=att_u, attachments=all_a, wait_allow_seconds=wait_allow_seconds, upload_timeout=upload_timeout, debug_upload=debug_upload, active_port_file=active_port_file) or {})
                        if not (rmd := str(rcdp.get("result_md") or "").strip()):
                            raise BridgeError(f"cdp returned empty Markdown result ({task_id})")
                        rmd, meta = _format_result_md(task_id, rmd, "cdp", []), rcdp
                    else:
                        rmd, meta = _CHANNEL_ADAPTERS["cdp"](task_id=task_id, task_text=cur_text, snapshot_path=cur_snap, extra_attachments=cur_extras, cdp_url=cdp_url, timeout=hop_tmo, model=hop_m, thinking=hop_th, attempt_url=att_u, wait_allow_seconds=wait_allow_seconds, upload_timeout=upload_timeout, debug_upload=debug_upload, active_port_file=active_port_file)
                    return _finalize_channel_result(res_md=rmd, meta=meta, hop_model=hop_m, channel="cdp", cascade_hops=cascade_hops + 1, root=root, cfg=cfg, inline_fallback_note=inline_fb_note, acct_idx=a_idx, attempt_url=att_u, leased_url=lsd_u, failover_from="browser-harness", failover_reason=rsn, record_outcome=True, force_fallback=True)
                if ch == "http-api":
                    avail, info = _check_http_api_pool_status(cfg)
                    if not avail:
                        continue
                    try:
                        rmd, am = _CHANNEL_ADAPTERS["http-api"](task_id=task_id, task_text=cur_text, model=hop_m, cfg=cfg, timeout=hop_tmo)
                    except Exception as aexc:
                        bcls = getattr(pr, "HttpApiBillingError", None) if pr else None
                        is_bill = bool(bcls and isinstance(aexc, bcls)) or bool(pr and hasattr(pr, "is_http_api_billing_error") and pr.is_http_api_billing_error(402 if "402" in str(aexc) else None, str(aexc)))
                        if is_bill and pr and hasattr(pr, "trip_http_api_billing_cooldown"):
                            with contextlib.suppress(Exception):
                                pr.trip_http_api_billing_cooldown(cfg, api_key=os.environ.get(str(info.get("key_env") or "AGY_GEMINI_API_KEY"), "").strip(), detail=str(aexc), status_code=402)
                        raise
                    return _finalize_channel_result(res_md=rmd, meta=am, hop_model=hop_m, channel="http-api", cascade_hops=cascade_hops + 1, root=root, cfg=cfg, inline_fallback_note=inline_fb_note, failover_from="browser-harness", failover_reason=rsn, force_fallback=True)
                if ch == "local-llm" and not has_atts and not has_files_or_diff:
                    elig = pr.is_local_llm_eligible(cur_text, task_type=task_type, files=None, diff=False, explicit_model=fb_m, cfg=cfg)[0] if (pr and hasattr(pr, "is_local_llm_eligible")) else (len(cur_text) <= int(cfg.get("local_llm_max_chars") or MAX_LOCAL_LLM_PROMPT_CHARS) and task_type not in ("architecture", "blind-audit"))
                    if elig and _local_llm_probe_ok(eff_u, cfg):
                        rmd = _relay_via_local_llm(task_id=task_id, prompt_text=cur_text, llm_url=eff_u, llm_model=eff_m, timeout=hop_tmo, cfg=cfg)
                        return (_annotate_inline_fallback_md(rmd, inline_fb_note) if inline_fb_note else rmd), {"selected_model": eff_m, "fallback_used": True, "cascade_hops": cascade_hops + 1, "channel_failover_from": "browser-harness", "channel_failover_reason": rsn}, eff_m, "local-llm", ("inline_fallback" if inline_fb_note else "")
            except Exception as exc:
                errs.append(f"{ch}: {exc}")
        raise BridgeError(f"browser-harness failed ({orig_exc}) and fallback channels failed ({'; '.join(errs) if errs else 'no fallback channel available'})") from orig_exc
    for _ in range(max_att):
        if cascade_idx >= len(cascade):
            break
        hop_pool, hop_m, hop_th = cascade[cascade_idx]
        if cascade_hops == 0:
            hop_tmo = base_timeout_s
        else:
            rem_s = cascade_deadline - time.monotonic()
            if rem_s < 90.0:
                prior = hop_errors[-1] if hop_errors else f"no remaining cascade budget ({rem_s:.1f}s)"
                raise BridgeError(f"{prior} [cascade_budget_exhausted: remaining={rem_s:.1f}s < 90.0s, elapsed={max(0.0, time.monotonic() - cascade_start):.1f}s/{cascade_budget_s}s, hops={len(hop_errors)}]")
            hop_tmo = max(90, min(base_timeout_s, int(rem_s)))
        if hop_pool == "http-api":
            avail, info = _check_http_api_pool_status(cfg)
            if not avail:
                if cascade_idx + 1 < len(cascade):
                    hop_errors.append(f"[{hop_pool}/{hop_m}] skipped: {info.get('reason') or 'unavailable'}")
                    if (cascade_deadline - time.monotonic()) >= 90.0:
                        cascade_idx, cascade_hops = cascade_idx + 1, cascade_hops + 1
                        continue
                    rem_s = cascade_deadline - time.monotonic()
                    if last_non_billing_exc is not None:
                        _raise_ctx(last_non_billing_exc, extra_note=f"cascade_budget_exhausted(remaining={rem_s:.1f}s < 90.0s, elapsed={max(0.0, time.monotonic() - cascade_start):.1f}s/{cascade_budget_s}s, hops={len(hop_errors)})")
                if last_non_billing_exc is not None:
                    _raise_ctx(last_non_billing_exc)
                if str(info.get("reason") or "").startswith("billing_cooldown_402"):
                    raise BridgeError(f"HTTP API pool is in billing cooldown after HTTP 402 ({int(round(float(info.get('billing_cooldown_remaining_s') or 0.0)))}s remaining; rotate {info.get('key_env')} or top up prepayment credits).")
                raise BridgeError(f"HTTP API pool is disabled or API key env var is unset (api_pool_enabled={info.get('enabled')}, key_env={info.get('key_env')}).")
            try:
                rmd, am = _CHANNEL_ADAPTERS["http-api"](task_id=task_id, task_text=cur_text, model=hop_m, cfg=cfg, timeout=hop_tmo)
                return rmd, {**am, "cascade_hops": cascade_hops, **({"fallback_used": True} if cascade_hops > 0 else {})}, str(am.get("selected_model") or hop_m), "http-api", ("inline_fallback" if inline_fb_note else "")
            except Exception as aexc:
                bcls = getattr(pr, "HttpApiBillingError", None) if pr else None
                is_bill = bool(bcls and isinstance(aexc, bcls)) or bool(pr and hasattr(pr, "is_http_api_billing_error") and pr.is_http_api_billing_error(402 if "402" in str(aexc) else None, str(aexc)))
                if is_bill and pr and hasattr(pr, "trip_http_api_billing_cooldown"):
                    with contextlib.suppress(Exception):
                        pr.trip_http_api_billing_cooldown(cfg, api_key=os.environ.get(str(info.get("key_env") or "AGY_GEMINI_API_KEY"), "").strip(), detail=str(aexc), status_code=402)
                if is_bill and cascade_idx + 1 < len(cascade) and (cascade_deadline - time.monotonic()) >= 90.0:
                    hop_errors.append(f"[{hop_pool}/{hop_m}] {type(aexc).__name__}: {aexc}")
                    cascade_idx, cascade_hops = cascade_idx + 1, cascade_hops + 1
                    continue
                if is_bill:
                    if last_non_billing_exc is not None:
                        _raise_ctx(last_non_billing_exc, extra_prior=f"[{hop_pool}/{hop_m}] {type(aexc).__name__}: {aexc}")
                    raise BridgeError(f"HTTP API billing exhausted (cooldown active): {aexc}") from None
                raise
        if hop_pool == "local-llm":
            llm_m = str(cfg.get("local_llm_model") or hop_m or llm_model)
            try:
                return _relay_via_local_llm(task_id=task_id, prompt_text=cur_text, llm_url=str(cfg.get("local_llm_url") or llm_url or DEFAULT_LLM_URL), llm_model=llm_m, timeout=hop_tmo, cfg=cfg), {"selected_model": llm_m, "fallback_used": True, "cascade_hops": cascade_hops}, llm_m, "local-llm", ("inline_fallback" if inline_fb_note else "")
            except BridgeContextOverflowError as lex:
                hop_errors.append(f"[{hop_pool}/{llm_m}] {type(lex).__name__}: {lex}")
                if cascade_idx + 1 < len(cascade):
                    if (cascade_deadline - time.monotonic()) >= 90.0:
                        cascade_idx, cascade_hops = cascade_idx + 1, cascade_hops + 1
                        continue
                    rem_s = cascade_deadline - time.monotonic()
                    _raise_ctx(lex, extra_note=f"cascade_budget_exhausted(remaining={rem_s:.1f}s < 90.0s, elapsed={max(0.0, time.monotonic() - cascade_start):.1f}s/{cascade_budget_s}s, hops={len(hop_errors)})")
                _raise_ctx(lex)
        leased_url = leased_id = leased_idx = None
        excl = tuple(dict.fromkeys([*tried_urls, *dead_urls]))
        if has_multi and pr and hasattr(pr, "acquire_web_account_lease"):
            if lease := _acquire_account_lease_compat(root, is_heavy=is_heavy, has_attachments=has_atts, cfg=cfg, exclude_urls=excl, model=str(hop_m)):
                leased_url, leased_idx, leased_id = (str(lease.get("account_url") or "").strip() or None), lease.get("account_index"), (str(lease["lease_id"]) if lease.get("lease_id") else None)
            elif cascade_idx + 1 < len(cascade) and (cascade_deadline - time.monotonic()) >= 90.0:
                cascade_idx, cascade_hops = cascade_idx + 1, cascade_hops + 1
                tried_urls.clear()
                continue
            else:
                raise BridgeError(f"All Web Gemini accounts exhausted or in cooldown for model '{hop_m}' (task {task_id})")
        elif has_multi and account_urls:
            leased_idx, leased_url = next(((i, u) for i, u in account_urls if u not in excl), account_urls[0])
        attempt_url = leased_url or explicit_gem_url or os.environ.get("AGY_BRIDGE_GEMINI_URL", "").strip() or (None if selected_mode == "cdp" else (wr.DEFAULT_GEMINI_URL if selected_mode == "ego-browser" else DEFAULT_GEMINI_APP_URL))
        acct_idx = leased_idx if leased_idx is not None else (wr._extract_account_index(attempt_url) if attempt_url and hasattr(wr, "_extract_account_index") else None)
        try:
            if (adapter := _CHANNEL_ADAPTERS.get(selected_mode)) is None or selected_mode not in ("browser-harness", "ego-browser", "cdp"):
                raise BridgeError(f"Unsupported relay mode: {selected_mode}")
            res_md, meta = adapter(task_id=task_id, task_text=cur_text, snapshot_path=cur_snap, extra_attachments=cur_extras, attempt_url=attempt_url, model=str(hop_m), thinking=str(hop_th), timeout=hop_tmo, wait_allow_seconds=wait_allow_seconds, upload_timeout=upload_timeout, debug_upload=debug_upload, root=root, tool_mode=tool_mode, skill_name=skill_name, assets_out_dir=assets_out_dir, use_warm=use_warm, cold=cold, strict_warm=strict_warm, pool_size=pool_size, cdp_url=cdp_url, active_port_file=active_port_file)
            return _finalize_channel_result(res_md=res_md, meta=meta, hop_model=hop_m, channel=selected_mode, cascade_hops=cascade_hops, root=root, cfg=cfg, inline_fallback_note=inline_fb_note, acct_idx=acct_idx, attempt_url=attempt_url, leased_url=leased_url, record_outcome=True)
        except BridgeUploadError as exc:
            last_non_billing_exc = exc
            if inline_fb_note is None and not inline_skip_note and inline_fallback and (raw_a := ([cur_snap] if cur_snap is not None else []) + list(cur_extras)):
                try:
                    eff_cap = max(512, int(cfg.get("inline_payload_max_bytes") or 49152))
                except (TypeError, ValueError):
                    eff_cap = 49152
                try:
                    blk, sname = build_inline_attachment_fallback(raw_a, max_bytes=eff_cap)
                    cur_text, cur_snap, cur_extras, inline_fb_note, cascade_hops = cur_text + blk, None, [], sname, cascade_hops + 1
                    continue
                except BridgeError as fb_exc:
                    tot = sum(Path(p).stat().st_size for p in raw_a if p is not None and Path(p).is_file())
                    inline_skip_note = f"inline_fallback_skipped({tot}B > {eff_cap}B)" if len(raw_a) == 1 and tot > eff_cap else (f"inline_fallback_skipped(files={len(raw_a)}, {tot}B, cap={eff_cap}B)" if len(raw_a) != 1 else f"inline_fallback_skipped({fb_exc})")
            _adv(exc, is_up=True, hop_p=hop_pool, hop_m=hop_m, att_u=attempt_url, lsd_u=leased_url)
        except (BridgeTimeoutError, wr.WebRelayTimeoutError, BridgeError, wr.WebRelayError) as exc:
            last_non_billing_exc = exc
            if selected_mode == "browser-harness" and _is_harness_daemon_error(exc):
                return _harness_fallback(exc, str(hop_m), str(hop_th), attempt_url, acct_idx, leased_url, hop_tmo)
            _adv(exc, is_up=False, hop_p=hop_pool, hop_m=hop_m, att_u=attempt_url, lsd_u=leased_url)
        finally:
            if leased_url and pr and hasattr(pr, "release_web_account_lease"):
                with contextlib.suppress(Exception):
                    _release_account_lease_compat(root, leased_url, is_heavy=is_heavy, lease_id=leased_id)
    raise BridgeError(f"All cascade attempts exhausted for task {task_id}")

def select_auto_mode(*, cdp_url: str = DEFAULT_CDP_URL, llm_url: str = DEFAULT_LLM_URL, prompt_chars: int = 0, prompt_tokens: Optional[int] = None, reuse_existing: bool = False, no_launch: bool = False, has_attach: bool = False, active_port_file: Optional[Path] = None, task_type: str = "research", model: Optional[str] = None, cfg: Optional[Dict[str, Any]] = None, local_llm_auto: Optional[bool] = None, tool_mode: str = "", skill_name: str = "") -> Tuple[str, str]:
    eff_cfg, wr, pr = (cfg if isinstance(cfg, dict) else {}), _mod("web_relay"), _mod("pool_router")
    requires_web_ui = bool(str(tool_mode or "").strip() or str(skill_name or "").strip())
    want_loc = False if requires_web_ui else (bool(local_llm_auto) if local_llm_auto is not None else (bool(eff_cfg.get("local_llm_auto", False)) if cfg is not None else False))
    try:
        max_tok = int(eff_cfg.get("local_llm_max_input_tokens") or 1800)
    except (TypeError, ValueError):
        max_tok = 1800
    tok_over = prompt_tokens is not None and int(prompt_tokens) > max_tok
    if want_loc and not has_attach and not tok_over:
        eff_u = str(eff_cfg.get("local_llm_url") or llm_url or DEFAULT_LLM_URL)
        try:
            max_c = int(eff_cfg.get("local_llm_max_chars") or 6000)
        except (TypeError, ValueError):
            max_c = 6000
        if prompt_chars <= max_c:
            elig = pr.is_local_llm_eligible("x" * max(0, int(prompt_chars)), task_type=task_type, files=None, diff=False, explicit_model=model, cfg=eff_cfg)[0] if (pr and hasattr(pr, "is_local_llm_eligible")) else ((model or "").strip().lower() in ("local", "local-llm", "qwen3.5-4b") or (not model and task_type not in ("architecture", "blind-audit")))
            if elig and _local_llm_probe_ok(eff_u, eff_cfg):
                return "local-llm", "local_llm_fast_path"
    if hasattr(wr, "is_browser_harness_available") and wr.is_browser_harness_available():
        return "browser-harness", "browser_harness_available"
    if not requires_web_ui and _playwright_available() and _probe_cdp_reachable(cdp_url, active_port_file=active_port_file):
        return "cdp", "cdp_reachable"
    if reuse_existing or no_launch:
        det = ""
        if hasattr(wr, "get_browser_harness_status"):
            with contextlib.suppress(Exception):
                if isinstance(st := wr.get_browser_harness_status(require_existing_daemon=False), dict) and st.get("detail"):
                    det = f" ({st['detail']})"
        raise BridgeError(f"No reusable existing Chrome connection is available{det}. Run `agy-bridge browser connect --wait-allow 60` to authorize your existing Chrome instance; refusing to launch a new browser because --reuse-existing / --no-launch is active.")
    if hasattr(wr, "is_ego_browser_available") and wr.is_ego_browser_available():
        return "ego-browser", "ego_browser_available"
    raw_m = str(model or "").strip().lower()
    llm_m = str(eff_cfg.get("local_llm_model") or DEFAULT_LLM_MODEL).strip().lower()
    non_local_m = bool(raw_m) and raw_m not in ("local", "local-llm", "qwen3.5-4b", llm_m)
    heavy_tt = str(task_type or "research").strip().lower() in ("architecture", "blind-audit")
    if not requires_web_ui and not has_attach and not non_local_m and not heavy_tt and not tok_over and (local_llm_auto is not False) and prompt_chars <= MAX_LOCAL_LLM_PROMPT_CHARS and _is_local_llm_reachable(llm_url):
        return "local-llm", "compact_prompt_local_llm"
    return ("bundle", "browser_channels_unavailable_with_attachments" if has_attach else ("cdp_unavailable_and_prompt_exceeds_max_local_llm_chars" if (prompt_chars > MAX_LOCAL_LLM_PROMPT_CHARS or tok_over) else ("browser_channels_unavailable_for_explicit_model_or_heavy_task" if (non_local_m or heavy_tt) else "cdp_and_local_llm_unavailable")))

def _annotate_inline_fallback_md(result_md: str, safe_name: str) -> str:
    note, lines = f"> Note: attachment `{safe_name}` delivered via `inline_fallback`.\n\n", result_md.splitlines(keepends=True)
    return f"{lines[0].rstrip()}\n\n{note}{''.join(lines[1:]).lstrip(chr(13) + chr(10))}" if (lines and lines[0].startswith("# Result:")) else f"{note}{result_md}"

def _format_relay_note(base: str, cdp_meta: Mapping[str, Any]) -> str:
    note = base + (f" ui_model_raw={cdp_meta.get('reported_model_raw', '')}" if cdp_meta.get("model_mismatch") else "")
    if cdp_meta.get("model_mismatch") or cdp_meta.get("fallback_used"):
        note += (f" picker_items_seen={cdp_meta.get('picker_items_seen')}" if cdp_meta.get("picker_items_seen") else "") + (f" model_select_attempts={cdp_meta.get('model_select_attempts')}" if cdp_meta.get("model_select_attempts") is not None else "")
    return note.strip()

def _update_manifest_record(root: Path, entry: Dict[str, Any], *, upsert: bool = False) -> int:
    manifest = _read_json(mp := root / "00_STATE" / "MANIFEST.json", default=_default_manifest())
    tasks = list(manifest.get("tasks") or [])
    if upsert and (idx := next((i for i, it in enumerate(tasks) if it.get("task_id") == entry["task_id"]), None)) is not None:
        tasks[idx] = entry
    else:
        tasks.append(entry)
    cum_saved = sum(int(t.get("estimated_saved_tokens") or 0) for t in tasks)
    manifest.update({"version": BRIDGE_VERSION, "updated_at": _utc_now_iso(), "total_tasks": len(tasks), "completed_tasks": sum(1 for t in tasks if t.get("status") == "completed"), "cumulative_estimated_saved_tokens": cum_saved, "tasks": tasks})
    _atomic_write_json(mp, manifest)
    return cum_saved

def _relay_opts(src: Any, *, prefer_gem_slots: bool, default_transport: str, default_use_warm: bool) -> Dict[str, Any]:
    g = (lambda k, d=None: src.get(k, d)) if isinstance(src, dict) else (lambda k, d=None: getattr(src, k, d))
    pol_nl = _effective_no_launch_from_policy()
    reuse_ex = bool(g("reuse_existing", False) or g("attach_existing", False) or pol_nl)
    ap_raw = g("active_port_file") if isinstance(src, dict) else g("devtools_active_port_file")
    return {"mode": str(g("mode", "auto") or "auto"), "transport": str(g("transport", default_transport) or default_transport), "writeback": str(g("writeback", "dom") or "dom"), "sync_repo": g("sync_repo"), "allow_dirty": bool(g("allow_dirty", False)), "prefer_gem_slots": prefer_gem_slots, "timeout": int(g("timeout", 180) or 180), "cdp_url": str(g("cdp_url", DEFAULT_CDP_URL) or DEFAULT_CDP_URL), "llm_url": str(g("llm_url", DEFAULT_LLM_URL) or DEFAULT_LLM_URL), "llm_model": str(g("llm_model", DEFAULT_LLM_MODEL) or DEFAULT_LLM_MODEL), "gem_url": g("gem_url") or g("account_url"), "reuse_existing": reuse_ex, "no_launch": bool(g("no_launch", False) or reuse_ex or pol_nl), "explicit_nl_check": (not isinstance(src, dict)) and bool(g("reuse_existing", False) or g("attach_existing", False) or g("no_launch", False)), "wait_allow": float(g("wait_allow_seconds", g("wait_allow", DEFAULT_WAIT_ALLOW_SECONDS))), "upload_to": float(g("upload_timeout", DEFAULT_UPLOAD_TIMEOUT_SECONDS)), "debug_upload": bool(g("debug_upload", False)), "ap_file": ap_raw if isinstance(ap_raw, Path) else (Path(ap_raw).expanduser() if ap_raw else None), "tool_mode": str(g("tool_mode", "") or ""), "skill_name": str(g("skill", g("skill_name", "")) or "").strip().lstrip("@/"), "use_warm": bool(g("warm_pool", default_use_warm)) and not bool(g("cold", False)), "cold": bool(g("cold", False)), "strict_warm": bool(g("strict_warm_pool", False)), "pool_size": g("pool_size"), "model_explicit": bool(g("model_explicit", False)) or (not isinstance(src, dict) and bool(g("model"))), "prefer_local_llm": bool(g("prefer_local_llm", False))}

def _finish_relay_payload(base: Dict[str, Any], cdp_meta: Mapping[str, Any], *, keys: Sequence[str], slot_tel: Mapping[str, int], eff_preset: Optional[str], eff_compact: Any, r_chars: int, r_tok: int, digest_text: Optional[str] = None, debug_upload: bool = False, arch_dir: Optional[Path] = None, apaths: Sequence[str] = (), amap: Mapping[str, str] = (), archive_assets: bool = False) -> Dict[str, Any]:
    eff_preset and base.__setitem__("preset", eff_preset)
    eff_compact and base.__setitem__("compact", True)
    (r_chars > 0 and digest_text is not None) and base.__setitem__("digest_preview", digest_text)
    base.update(slot_tel)
    _copy_cdp_meta(base, cdp_meta, keys, debug_upload=debug_upload)
    if archive_assets and cdp_meta.get("saved_assets"):
        if apaths:
            base["saved_assets"] = [amap.get(str(ra)) or amap.get(str(Path(str(ra)).resolve())) or amap.get(Path(str(ra)).name) or str(ra) for ra in cdp_meta["saved_assets"]]
        elif arch_dir is not None:
            aa = _ensure_within(arch_dir, arch_dir / "assets")
            base["saved_assets"] = [str((aa.mkdir(parents=True, exist_ok=True) or shutil.copy2(pa, aa / pa.name))) if (pa := Path(str(ra))).is_file() else str(ra) for ra in cdp_meta["saved_assets"]]
    return base

_RELAY_META_KEYS = ("cascade_hops", "account_index", "gemini_account_prefix", "owned_tab_closed", "saved_assets", "chat_url", "timing_ms", "warm_pool", "spa_reset_used", "model_skipped", "tab_id", "channel_failover_from", "channel_failover_reason")
_FAST_META_KEYS = ("warm_pool", "spa_reset_used", "model_skipped", "tab_id", "wait_reason", "timing_ms", "chat_url", "saved_assets", "fallback_used", "cascade_hops", "account_index", "gemini_account_prefix", "channel_failover_from", "channel_failover_reason", "picker_items_seen", "model_select_attempts", "model_mismatch", "reported_model_raw")

def _run_relay_pipeline(c: Dict[str, Any]) -> Dict[str, Any]:
    import tempfile
    root, task_id, mode, wr = c["root"], c["task_id"], c["mode"], _mod("web_relay")
    if mode == "ego-browser" and (c["no_launch"] or c["reuse_existing"]):
        raise BridgeError("Argument conflict: --mode ego-browser cannot be combined with --no-launch or --reuse-existing" + (" (browser_policy='existing-only' is active)" if _effective_no_launch_from_policy() else ""))
    if mode in ("local-llm", "http-api", "cdp", "bundle") and (str(c.get("tool_mode") or "").strip() or str(c.get("skill_name") or "").strip()):
        raise BridgeError(f"Argument conflict: --mode {mode} cannot be combined with --skill or --tool-mode (requires Web Gemini browser channel)")
    em_auto = None if (c.get("prefer_local_llm") and not c["model_explicit"]) else (str(c["model"]) if (c["model_explicit"] or str(c["model"]).strip().lower() not in ("", "4 neon")) else None)
    eff_tt = "everyday" if (c.get("prefer_local_llm") and not c["model_explicit"] and c["task_type"] == "research") else c["task_type"]
    sel_mode, auto_r = select_auto_mode(cdp_url=c["cdp_url"], llm_url=c["llm_url"], prompt_chars=len(c["prompt_text"]), prompt_tokens=_estimate_text_tokens(c["prompt_text"]), reuse_existing=c["reuse_existing"], no_launch=c["no_launch"], has_attach=bool(c["extra_atts"] or c["has_files_or_diff"]), active_port_file=c["ap_file"], task_type=eff_tt, model=em_auto, cfg=(None if c["explicit_nl_check"] else c["cfg"]), local_llm_auto=(None if c["explicit_nl_check"] else (True if c.get("prefer_local_llm") else _effective_local_llm_auto(c["cfg"]))), tool_mode=c.get("tool_mode", ""), skill_name=c.get("skill_name", "")) if mode == "auto" else (mode, "")
    started_at, tmp_ctx = time.monotonic(), None
    try:
        if sel_mode in ("browser-harness", "ego-browser", "cdp") or not c["prefer_gem_slots"]:
            tmp_ctx = tempfile.TemporaryDirectory(prefix=c.get("tmp_prefix", "agy_relay_"))
            prep = _prepare_browser_relay_payload(root=root, task_id=task_id, prompt_text=c["prompt_text"], inbox_meta=c["inbox_meta"], extra_attachments=c["extra_atts"], transport=c["transport"], project_dir=c["project"], files=c["files"], instructions_override=c.get("instr_override"), writeback_mode=c["writeback"], sync_repo=c["sync_repo"], allow_dirty=c["allow_dirty"], bundle_tmp_dir=Path(tmp_ctx.name), snapshots_root=c["snapshots_root"], prefer_gem_slots=c["prefer_gem_slots"], cfg=c["cfg"])
            eff_snap = None if (not c["prefer_gem_slots"] and prep["transport"] in ("inline", "github-mcp")) else (prep["snapshot_path"] or (c.get("snap_file") if (not c["prefer_gem_slots"] and c["transport"] == "bundle") else None))
            eff_extras, task_text, att_mode, norm_tr = prep["extra_attachments"], prep["task_text"], prep["attachment_mode"], prep["transport"]
        else:
            eff_snap, eff_extras, task_text, att_mode, norm_tr = None, list(c["extra_atts"]), c["prompt_text"], "none", c["transport"]
        if c.get("gem_slots") and not ((not c["sync"]) and (norm_tr in ("inline", "bundle") or c["transport"] in ("inline", "bundle"))):
            act = _build_active_task_slot(task_id, c["task_type"], c["title"], c["model"], c["thinking"], c.get("auto_bundle_prompt") or c["prompt_text"], c["est_saved"], c["repo_name"], bool(c["snap_txt"].strip()), bool(c["diff_txt"].strip()), bool(c["extra_txt"].strip()), c["is_synthetic"])
            _write_gem_slots(root, {"02_ACTIVE_TASK.txt": act, "03_CODE_SNAPSHOT.txt": c["snap_txt"] if c["snap_txt"].strip() else GEM_IDLE_PLACEHOLDERS["03_CODE_SNAPSHOT.txt"]}, only=("02_ACTIVE_TASK.txt", "03_CODE_SNAPSHOT.txt"))
        if sel_mode == "bundle":
            copied, clip_tool = _try_copy_clipboard(task_text)
            return {"bundle": True, "selected_mode": sel_mode, "auto_reason": auto_r, "task_text": task_text, "transport": norm_tr, "copied": copied, "clip_tool": clip_tool}
        def _invoke(ct: str, cs: Optional[Path], cex: Sequence[Path], ctid: str) -> Tuple[str, Dict[str, Any], str, str, Optional[str]]:
            if sel_mode == "local-llm":
                if cex:
                    raise BridgeError("--mode local-llm does not support --attach")
                try:
                    rmd, meta = _CHANNEL_ADAPTERS["local-llm"](task_id=ctid, task_text=ct, llm_url=c["llm_url"], llm_model=c["llm_model"], timeout=c["timeout"], cfg=c["cfg"])
                    return rmd, meta, c["llm_model"], sel_mode, None
                except BridgeContextOverflowError:
                    if mode != "auto":
                        raise
                    nonlocal tmp_ctx
                    eff_cfg = None if c["explicit_nl_check"] else c["cfg"]
                    raw_m = str(c["model"] or "").strip().lower()
                    llm_m = str((c["cfg"] or {}).get("local_llm_model") or c["llm_model"] or DEFAULT_LLM_MODEL).strip().lower()
                    non_loc_exp = bool(c["model_explicit"]) and bool(raw_m) and raw_m not in ("local", "local-llm", "qwen3.5-4b", llm_m)
                    fb_model = str(c["model"]) if non_loc_exp else "4 Hydrogen"
                    fb_think = str(c["thinking"]) if non_loc_exp else "High"
                    fb_mode, fb_reason = select_auto_mode(cdp_url=c["cdp_url"], llm_url=c["llm_url"], prompt_chars=len(ct), prompt_tokens=_estimate_text_tokens(ct), reuse_existing=c["reuse_existing"], no_launch=c["no_launch"], has_attach=bool(cs is not None or cex or c["extra_atts"] or c["has_files_or_diff"]), active_port_file=c["ap_file"], task_type=c["task_type"], model=fb_model, cfg=eff_cfg, local_llm_auto=False, tool_mode=c.get("tool_mode", ""), skill_name=c.get("skill_name", ""))
                    if fb_mode not in ("browser-harness", "ego-browser", "cdp"):
                        raise BridgeError(f"local-llm context overflow and no web channel available ({fb_reason})")
                    fb_text, fb_snap, fb_extras, fb_att = ct, cs, list(cex), None
                    if tmp_ctx is None:
                        tmp_ctx = tempfile.TemporaryDirectory(prefix=c.get("tmp_prefix", "agy_relay_"))
                        prep = _prepare_browser_relay_payload(root=root, task_id=ctid, prompt_text=ct, inbox_meta=c["inbox_meta"], extra_attachments=(list(cex) if cex else c["extra_atts"]), transport=c["transport"], project_dir=c["project"], files=c["files"], instructions_override=c.get("instr_override"), writeback_mode=c["writeback"], sync_repo=c["sync_repo"], allow_dirty=c["allow_dirty"], bundle_tmp_dir=Path(tmp_ctx.name), snapshots_root=c["snapshots_root"], prefer_gem_slots=c["prefer_gem_slots"], cfg=c["cfg"])
                        fb_snap = None if (not c["prefer_gem_slots"] and prep["transport"] in ("inline", "github-mcp")) else (prep["snapshot_path"] or (c.get("snap_file") if (not c["prefer_gem_slots"] and c["transport"] == "bundle") else None))
                        fb_extras, fb_text, fb_att = prep["extra_attachments"], prep["task_text"], prep["attachment_mode"]
                    aod = _bus_file(root, "02_OUTBOX", f"{ctid}_assets") if (fb_mode == "ego-browser" or c["tool_mode"]) else None
                    w_md, w_meta, w_used_m, w_ch, w_att_ovr = _execute_web_relay_with_failover(root=root, task_id=ctid, selected_mode=fb_mode, task_text=fb_text, snapshot_path=fb_snap, extra_attachments=list(fb_extras), target_model=fb_model, target_thinking=fb_think, timeout=c["timeout"], explicit_gem_url=c["gem_url"], task_type=c["task_type"], cfg=c["cfg"], cdp_url=c["cdp_url"], llm_url=c["llm_url"], llm_model=c["llm_model"], wait_allow_seconds=c["wait_allow"], upload_timeout=c["upload_to"], debug_upload=c["debug_upload"], active_port_file=c["ap_file"], tool_mode=c["tool_mode"], skill_name=c.get("skill_name", ""), assets_out_dir=aod, use_warm=c["use_warm"], cold=c["cold"], strict_warm=c["strict_warm"], pool_size=c["pool_size"], inline_fallback=c["inline_fallback"], prompt_chars=len(fb_text), has_files_or_diff=bool(c["has_files_or_diff"] or fb_snap is not None or fb_extras), allow_cross_pool_fallback=(mode == "auto"), model_explicit=non_loc_exp)
                    w_meta = dict(w_meta or {})
                    w_meta["channel_failover_from"] = "local-llm"
                    w_meta["channel_failover_reason"] = "local_llm_context_overflow"
                    w_meta["fallback_used"] = True
                    w_meta["cascade_hops"] = max(1, int(w_meta.get("cascade_hops") or 0))
                    return w_md, w_meta, w_used_m, w_ch, (w_att_ovr or fb_att)
            if sel_mode == "http-api":
                rmd, meta = _CHANNEL_ADAPTERS["http-api"](task_id=ctid, task_text=ct, model=(str(c["model"]) if (c["model_explicit"] or c["prefer_gem_slots"]) else None), cfg=c["cfg"], timeout=c["timeout"])
                return rmd, meta, str(meta.get("selected_model") or c["model"]), sel_mode, None
            if sel_mode in ("browser-harness", "ego-browser", "cdp"):
                aod = _bus_file(root, "02_OUTBOX", f"{ctid}_assets") if (sel_mode == "ego-browser" or c["tool_mode"]) else None
                return _execute_web_relay_with_failover(root=root, task_id=ctid, selected_mode=sel_mode, task_text=ct, snapshot_path=cs, extra_attachments=list(cex), target_model=str(c["model"]), target_thinking=str(c["thinking"]), timeout=c["timeout"], explicit_gem_url=c["gem_url"], task_type=c["task_type"], cfg=c["cfg"], cdp_url=c["cdp_url"], llm_url=c["llm_url"], llm_model=c["llm_model"], wait_allow_seconds=c["wait_allow"], upload_timeout=c["upload_to"], debug_upload=c["debug_upload"], active_port_file=c["ap_file"], tool_mode=c["tool_mode"], skill_name=c.get("skill_name", ""), assets_out_dir=aod, use_warm=c["use_warm"], cold=c["cold"], strict_warm=c["strict_warm"], pool_size=c["pool_size"], inline_fallback=c["inline_fallback"], prompt_chars=len(ct), has_files_or_diff=bool(c["has_files_or_diff"] or cs is not None or cex), allow_cross_pool_fallback=(mode == "auto"), model_explicit=c["model_explicit"])
            raise BridgeError(f"Unsupported relay mode: {sel_mode}")
        res_md, cdp_meta, used_model, sel_mode, att_ovr = _invoke(task_text, eff_snap, eff_extras, task_id)
        att_mode, auto_hop, auto_files, auto_rej = att_ovr or att_mode, 0, [], []
        if not c["prefer_gem_slots"] and os.environ.get("AGY_ENABLE_AUTO_FILE_BUNDLE", "").strip() == "1" and c["project"] and (req_nf := extract_need_files_marker(res_md)):
            acc_nf, auto_rej = resolve_need_files_safe(req_nf, c["project"])
            if acc_nf and tmp_ctx is not None:
                hp_p = plan_bundle_attachments(acc_nf, extra_text=c["auto_bundle_prompt"], cfg=c["cfg"], bundle_dir=Path(tmp_ctx.name), task_id=f"{task_id}_hop1")
                hp = "\n\n".join(p for p in (c["auto_bundle_prompt"], "[AGY_AUTO_FILE_BUNDLE]\nProvide final answer using the requested files below.", hp_p.inline_text) if p).strip()
                res_md, cdp_meta, used_model, sel_mode, hop_att = _invoke(hp, hp_p.upload_files[0] if hp_p.upload_files else None, hp_p.upload_files[1:] if len(hp_p.upload_files) > 1 else [], f"{task_id}_hop1")
                att_mode, auto_hop, auto_files = hop_att or att_mode, 1, [p.relative_to(Path(c["project"]).expanduser().resolve()).as_posix() for p in acc_nf]
        return {"bundle": False, "result_md": res_md, "cdp_meta": cdp_meta, "used_model": used_model, "selected_mode": sel_mode, "att_mode": att_mode, "task_text": task_text, "transport": norm_tr, "latency_s": float(cdp_meta.get("latency_s") or round(max(0.0, time.monotonic() - started_at), 3)), "auto_hop": auto_hop, "auto_files": auto_files, "auto_rej": auto_rej}
    except (BridgeTimeoutError, wr.WebRelayTimeoutError) as exc:
        _re_raise_with_partial_saved(root, task_id, exc)
    except Exception as exc:
        _release_task_lease_on_error(root, task_id, task_type=c["task_type"], model=str(c["model"]), thinking=str(c["thinking"]), exc=exc)
        raise
    finally:
        if tmp_ctx is not None:
            with contextlib.suppress(Exception):
                tmp_ctx.cleanup()

def _copy_cdp_meta(out: Dict[str, Any], cdp_meta: Mapping[str, Any], keys: Sequence[str], *, debug_upload: bool = False) -> None:
    if not cdp_meta:
        return
    out["fallback_used"] = bool(cdp_meta.get("fallback_used", False))
    for k in keys:
        if k in cdp_meta and cdp_meta[k] is not None and (k != "saved_assets" or cdp_meta[k]):
            out[k] = list(cdp_meta[k]) if k == "saved_assets" else (int(cdp_meta[k]) if k == "cascade_hops" else (bool(cdp_meta[k]) if k in ("owned_tab_closed", "warm_pool", "spa_reset_used", "model_skipped") else cdp_meta[k]))
    if debug_upload and cdp_meta.get("upload_diagnostics"):
        out["upload_diagnostics"] = cdp_meta["upload_diagnostics"]

def cmd_relay(args: argparse.Namespace) -> Dict[str, Any]:
    import hashlib
    root, remote, sync, skip_r = _bus_ctx(args)
    inbox_path = _bus_file(root, "01_INBOX", f"{(task_id := _validate_task_id(args.task_id))}.md")
    (not inbox_path.is_file() and sync) and _rclone_pull_if_newer(f"{remote}/01_INBOX/{task_id}.md", inbox_path)
    if not inbox_path.is_file():
        raise BridgeError(f"Inbox task not found: {inbox_path}")
    inbox_meta = _parse_inbox_meta(prompt_text := inbox_path.read_text(encoding="utf-8"))
    t_model, t_think = str(getattr(args, "model", None) or inbox_meta.get("model") or "4 Neon"), str(getattr(args, "thinking", None) or inbox_meta.get("thinking") or "XHigh")
    tt = str(inbox_meta.get("task_type") or "research")
    cfg, is_synth, extra_atts = _read_user_guard_config_raw(), _effective_synthetic(bool(getattr(args, "synthetic", False) or inbox_meta.get("synthetic", False))), _parse_extra_attachments(getattr(args, "attach", None))
    if getattr(args, "skill", None):
        resolve_pinned_web_skill(getattr(args, "skill", None))
    prompt_eff, eff_preset, eff_compact = _apply_poteto_preset_if_active(prompt_text, preset=getattr(args, "preset", None), compact=getattr(args, "compact", None), task_type=tt, cfg=cfg)
    raw_b, raw_tok = len(prompt_eff.encode("utf-8")), _estimate_text_tokens(prompt_eff)
    rcfg = {**_relay_opts(args, prefer_gem_slots=True, default_transport="compat", default_use_warm=False), "root": root, "task_id": task_id, "prompt_text": prompt_eff, "inbox_meta": inbox_meta, "extra_atts": extra_atts, "project": getattr(args, "project", None) or inbox_meta.get("repo_path"), "files": (), "snapshots_root": None, "cfg": cfg, "model": t_model, "thinking": t_think, "wait_allow": _validate_bounded_float(getattr(args, "wait_allow", DEFAULT_WAIT_ALLOW_SECONDS), "--wait-allow", MIN_WAIT_ALLOW_SECONDS, MAX_WAIT_ALLOW_SECONDS), "upload_to": _validate_bounded_float(getattr(args, "upload_timeout", DEFAULT_UPLOAD_TIMEOUT_SECONDS), "--upload-timeout", MIN_UPLOAD_TIMEOUT_SECONDS, MAX_UPLOAD_TIMEOUT_SECONDS), "inline_fallback": bool(getattr(args, "inline_small_attachment_fallback", False)), "has_files_or_diff": False, "is_synthetic": is_synth, "task_type": tt, "sync": sync}
    if not getattr(args, "timeout_explicit", False):
        rcfg["timeout"] = resolve_default_timeout_s(t_model, t_think, files_or_diff=bool(extra_atts), is_heavy_task=tt in ("architecture", "blind-audit"), is_exec_task=tt in ("content-draft", "design-canvas", "data-analysis"), tool_mode=str(rcfg.get("tool_mode") or ""))
    res = _run_relay_pipeline(rcfg)
    if res["bundle"]:
        _record_telemetry_event(root, event_type="relay", task_id=task_id, task_type=tt, repo_name=str(inbox_meta.get("repo") or ""), channel="bundle", web_model=t_model, thinking_level=t_think, raw_input_bytes=raw_b, raw_input_tokens_est=raw_tok, condensed_result_bytes=0, condensed_result_tokens_est=0, latency_s=0.0, status="bundle", synthetic=is_synth, note=res["auto_reason"] or "explicit_bundle")
        return _with_skip({"status": "OK", "command": "relay", "mode": "bundle", "taskId": task_id, "inbox_path": str(inbox_path), "clipboard_copied": res["copied"], "clipboard_tool": res["clip_tool"], "prompt_chars": len(prompt_eff), "max_local_llm_prompt_chars": MAX_LOCAL_LLM_PROMPT_CHARS, "auto_reason": res["auto_reason"] or "explicit_bundle", "synthetic": is_synth, "synced": sync, "drive_quick_prompt": _build_drive_quick_prompt(task_id, inbox_meta), "bundle_text": prompt_eff, "next_step": f"Paste into gemini.google.com/app (or use drive_quick_prompt), then run: agy-bridge submit{'' if sync else ' --no-sync'} --task-id {task_id} --file -"}, skip_r)
    result_md, cdp_meta, sel_mode, used_model = res["result_md"], res["cdp_meta"], res["selected_mode"], res["used_model"]
    op, enc, sha = _outbox_write_sync(root, remote, False, task_id, result_md)
    ob_ops = [{"kind": "mkdir", "dst": "02_OUTBOX"}, {"kind": "copyto", "src": str(op), "dst": f"02_OUTBOX/{task_id}.result.md"}]
    synced_ok, sync_warn = _run_optional_sync(lambda: _rclone_sync(True, remote, mkdirs=("02_OUTBOX",), copies=((op, f"02_OUTBOX/{task_id}.result.md"),)), explicit_remote=_has_explicit_remote(args), root=root, remote=remote, deferred_ops=ob_ops) if sync else (False, None)
    res_b, res_tok = len(enc), _estimate_text_tokens(result_md)
    digest_text, r_chars = _compact_reingest_if_needed(result_md, result_path=op, full_stdout=bool(getattr(args, "full_stdout", False)), cfg=cfg)
    r_tok = _estimate_reingest_saved_tokens(result_md, digest_text, r_chars)
    extra_tel, slot_tel = _tel_extra_and_slots(sel_mode, cdp_meta, eff_preset, r_tok, (raw_tok + res_tok) if sel_mode == "local-llm" else None)
    _record_telemetry_event(root, event_type="relay", task_id=task_id, task_type=tt, repo_name=str(inbox_meta.get("repo") or ""), channel=sel_mode, web_model=used_model, thinking_level=t_think, raw_input_bytes=raw_b, raw_input_tokens_est=raw_tok, condensed_result_bytes=res_b, condensed_result_tokens_est=res_tok, latency_s=res["latency_s"], status="ok", synthetic=is_synth, note=(_format_relay_note(f"fallback_used={cdp_meta.get('fallback_used', False)} warm={bool(cdp_meta.get('warm_pool') or cdp_meta.get('warm_hit'))}", cdp_meta) if cdp_meta else ""), reingest_saved_tokens_est=r_tok if r_tok > 0 else None, **extra_tel, **slot_tel)
    payload: Dict[str, Any] = {"status": "OK", "command": "relay", "mode": sel_mode, "pool": _derive_pool_name(sel_mode), "taskId": task_id, "outbox_path": str(op), "bytes": res_b, "sha256": sha, "latency_s": res["latency_s"], "selected_model": used_model, "attachment_mode": str(cdp_meta.get("attachment_mode") or res["att_mode"]) if cdp_meta else res["att_mode"], "reingest_saved_chars": r_chars, "reingest_saved_tokens_est": r_tok, "synthetic": is_synth, "synced": synced_ok, "next_step": f"agy-bridge collect --task-id {task_id}", **({"browser_reused": bool(cdp_meta.get("browser_reused", sel_mode in ("browser-harness", "cdp"))) if cdp_meta else (sel_mode in ("browser-harness", "cdp"))} if sel_mode in ("browser-harness", "cdp", "ego-browser") else {})}
    return _with_sync_info(_finish_relay_payload(payload, cdp_meta, keys=_RELAY_META_KEYS, slot_tel=slot_tel, eff_preset=eff_preset, eff_compact=eff_compact, r_chars=r_chars, r_tok=r_tok, digest_text=digest_text, debug_upload=bool(getattr(args, "debug_upload", False))), skip_r, sync_warn)

def cmd_submit(args: argparse.Namespace) -> Dict[str, Any]:
    root, remote, sync, skip_r = _bus_ctx(args)
    task_id, use_clip, file_arg = _validate_task_id(args.task_id), bool(getattr(args, "clipboard", False)), getattr(args, "file", None)
    if bool(use_clip) == bool(file_arg):
        raise BridgeError("Specify either --file or --clipboard, not both" if use_clip else "Either --file or --clipboard is required")
    clip_tool, (content, channel, source) = (None, (sys.stdin.read(), "manual", "stdin")) if file_arg == "-" else ((None, ("", "manual", "file")) if file_arg else (None, ("", "clipboard", "clipboard")))
    if use_clip:
        content, clip_tool = _read_clipboard()
    elif file_arg and file_arg != "-":
        if not (sp := Path(file_arg)).is_file():
            raise BridgeError(f"Submit source file not found: {sp}")
        content = sp.read_text(encoding="utf-8")
    if not content.strip():
        raise BridgeError("Submitted result content is empty")
    imeta, is_synth = _read_inbox_meta_and_synth(root, task_id, bool(getattr(args, "synthetic", False)))
    op, enc, sha = _outbox_write_sync(root, remote, False, task_id, norm := (content if content.endswith("\n") else content + "\n"))
    ob_ops = [{"kind": "mkdir", "dst": "02_OUTBOX"}, {"kind": "copyto", "src": str(op), "dst": f"02_OUTBOX/{task_id}.result.md"}]
    synced_ok, sync_warn = _run_optional_sync(lambda: _rclone_sync(True, remote, mkdirs=("02_OUTBOX",), copies=((op, f"02_OUTBOX/{task_id}.result.md"),)), explicit_remote=_has_explicit_remote(args), root=root, remote=remote, deferred_ops=ob_ops) if sync else (False, None)
    _record_telemetry_event(root, event_type="submit", task_id=task_id, task_type=str(imeta.get("task_type") or ""), repo_name=str(imeta.get("repo") or ""), channel=channel, web_model=str(imeta.get("model") or ""), thinking_level=str(imeta.get("thinking") or ""), raw_input_bytes=0, raw_input_tokens_est=0, condensed_result_bytes=len(enc), condensed_result_tokens_est=_estimate_text_tokens(norm), latency_s=0.0, status="ok", synthetic=is_synth)
    return _with_sync_info({"status": "OK", "command": "submit", "taskId": task_id, "source": source, "outbox_path": str(op), "bytes": len(enc), "sha256": sha, "synthetic": is_synth, "synced": synced_ok, "next_step": f"agy-bridge collect --task-id {task_id}", **({"clipboard_tool": clip_tool} if clip_tool else {})}, skip_r, sync_warn)

def _select_pull_doc_candidate(candidates: List[Dict[str, Any]], *, task_id: str, doc_name: Optional[str], latest: bool) -> Dict[str, Any]:
    if not candidates:
        raise BridgeError("No Markdown-exportable Google Docs found in search roots")
    skey = lambda it: (float(it.get("timestamp") or 0.0), -int(it.get("_root_idx", 0)))
    if doc_name:
        if hits := ([c for c in candidates if task_id in c["name"] and doc_name.lower() in c["name"].lower()] or [c for c in candidates if doc_name.lower() in c["name"].lower()]):
            return max(hits, key=skey)
        raise BridgeError(f"No Google Doc matching --doc-name '{doc_name}' found")
    if hits := ([c for c in candidates if task_id in c["name"]] or (candidates if latest else [])):
        return max(hits, key=skey)
    raise BridgeError(f"No Google Doc matching task_id '{task_id}' found; pass --doc-name <substring> or --latest")

def cmd_pull_doc(args: argparse.Namespace) -> Dict[str, Any]:
    import hashlib
    if (sr_arg := getattr(args, "search_root", None)) is not None:
        _guard_rclone_arg(sr_arg.strip() if sr_arg.strip().endswith(":") else sr_arg.strip().rstrip("/"), "search-root")
    root, remote, sync, _ = _bus_ctx(args, allow_fallback=False)
    task_id = _validate_task_id(args.task_id)
    search_roots = [_guard_rclone_arg(sr_arg.strip() if sr_arg.strip().endswith(":") else sr_arg.strip().rstrip("/"), "search-root")] if (sr_arg := getattr(args, "search_root", None)) else [f"{remote}/02_OUTBOX", *([dr] if (dr := _remote_drive_root(remote)) and dr != f"{remote}/02_OUTBOX" else ())]
    cands = [{**it, "_root_idx": ri} for ri, tgt in enumerate(search_roots) for it in _rclone_lsf_docs(tgt) if not (tgt.rstrip("/").endswith("/02_OUTBOX") and it["name"].endswith(".result.md"))]
    sel = _select_pull_doc_candidate(cands, task_id=task_id, doc_name=getattr(args, "doc_name", None), latest=bool(getattr(args, "latest", False)))
    (ob := root / "02_OUTBOX").mkdir(parents=True, exist_ok=True)
    op, tmp_p = _ensure_within(ob, ob / f"{task_id}.result.md"), _ensure_within(ob, ob / f".{task_id}.{os.getpid()}.{uuid4_hex()[:6]}.pull_doc.tmp")
    try:
        _rclone_op("copyto", sel["remote_path"], str(tmp_p), extra=("--drive-export-formats", "md"))
        if not tmp_p.is_file() or not (raw_c := tmp_p.read_text(encoding="utf-8", errors="replace")).strip():
            raise BridgeError(f"Pulled Google Doc '{sel['name']}' is empty")
        if not bool(getattr(args, "allow_unmatched_header", False)) and not re.search(rf"(?i)#\s*result\s*:\s*{re.escape(task_id)}(?![A-Za-z0-9_.-])", raw_c.replace("\\_", "_")):
            raise BridgeError(f"Pulled Google Doc '{sel['name']}' is missing '# Result: {task_id}' header (pass --allow-unmatched-header to override).")
        _atomic_write_text(op, norm := (raw_c if raw_c.endswith("\n") else raw_c + "\n"))
    finally:
        with contextlib.suppress(OSError):
            tmp_p.unlink()
    _rclone_sync(sync, remote, mkdirs=("02_OUTBOX",), copies=((op, f"02_OUTBOX/{task_id}.result.md"),))
    imeta, is_synth = _read_inbox_meta_and_synth(root, task_id, bool(getattr(args, "synthetic", False)))
    enc = norm.encode("utf-8")
    _record_telemetry_event(root, event_type="submit", task_id=task_id, task_type=str(imeta.get("task_type") or ""), repo_name=str(imeta.get("repo") or ""), channel="web-gemini-export-doc", web_model=str(imeta.get("model") or ""), thinking_level=str(imeta.get("thinking") or ""), raw_input_bytes=0, raw_input_tokens_est=0, condensed_result_bytes=len(enc), condensed_result_tokens_est=_estimate_text_tokens(norm), latency_s=0.0, status="ok", synthetic=is_synth, note=sel["name"])
    payload: Dict[str, Any] = {"status": "OK", "command": "pull-doc", "taskId": task_id, "source_doc": sel["remote_path"], "doc_name": sel["name"], "mod_time": sel["mod_time"], "search_root": sel["search_root"], "outbox_path": str(op), "bytes": len(enc), "sha256": hashlib.sha256(enc).hexdigest(), "channel": "web-gemini-export-doc", "synthetic": is_synth, "synced": sync, "collected": False, "next_step": f"agy-bridge collect --task-id {task_id}"}
    if bool(getattr(args, "collect", False)):
        cres = _collect_task(root=root, remote=remote, sync=sync, task_id=task_id, min_chars=1, synthetic=is_synth, default_channel="web-gemini-export-doc", explicit_remote=True)
        payload.update({"collected": True, "collect_result": cres, "archive_dir": cres["archive_dir"], "result_path": cres["result_path"], "lease": cres["lease"]})
        payload.pop("next_step", None)
    return payload

def _detect_result_channel_meta(result_text: str, default_channel: str) -> Tuple[str, str, float]:
    mc, mm, ml = re.search(r"^-\s+\*\*Channel\*\*:\s+`([^`]+)`", result_text, re.MULTILINE), re.search(r"^-\s+\*\*Model\*\*:\s+`([^`]+)`", result_text, re.MULTILINE), re.search(r"^-\s+\*\*Latency\*\*:\s+`([0-9.]+)s`", result_text, re.MULTILINE)
    lat = 0.0
    if ml:
        with contextlib.suppress(ValueError):
            lat = float(ml.group(1))
    return (mc.group(1).strip() if mc else default_channel), (mm.group(1).strip() if mm else ""), lat

def _archive_outbox_assets(root: Path, archive_dir: Path, task_id: str) -> Tuple[Dict[str, str], List[str]]:
    amap, apaths = {}, []
    if (oa := _ensure_within(root / "02_OUTBOX", root / "02_OUTBOX" / f"{task_id}_assets")).is_dir():
        (aa := _ensure_within(archive_dir, archive_dir / "assets")).mkdir(parents=True, exist_ok=True)
        for af in sorted(oa.iterdir()):
            if af.is_file():
                shutil.copy2(af, dst := aa / af.name)
                amap.update({str(af): str(dst), str(af.resolve()): str(dst), af.name: str(dst)})
                apaths.append(str(dst))
        shutil.rmtree(oa, ignore_errors=True)
    return amap, apaths

def _collect_task(root: Path, remote: str, sync: bool, task_id: str, *, min_chars: int = 1, synthetic: bool = False, default_channel: str = "manual", explicit_remote: bool = False, trigger_id: Optional[str] = None, decision_id: Optional[str] = None, session_hash: Optional[str] = None, offload_id: Optional[str] = None, attempt_id: Optional[str] = None, source: Optional[str] = None, caller_kind: Optional[str] = None, agy_session_id: Optional[str] = None, root_session_hash: Optional[str] = None, artifact_content_sha256: Optional[str] = None, consumed_by_agy: Optional[bool] = None, consumed_ts_utc: Optional[str] = None) -> Dict[str, Any]:
    import hashlib
    task_id = _validate_task_id(task_id)
    with _bridge_state_lock(root):
        ip, op, lp, _mp = _ensure_within(root / "01_INBOX", root / "01_INBOX" / f"{task_id}.md"), _ensure_within(root / "02_OUTBOX", root / "02_OUTBOX" / f"{task_id}.result.md"), root / "00_STATE" / "LEASE.json", root / "00_STATE" / "MANIFEST.json"
        pull_warn: Optional[str] = None
        if sync:
            pull_fn = lambda: [_rclone_pull_if_newer(rf, lf) for rf, lf in ((f"{remote}/02_OUTBOX/{task_id}.result.md", op), (f"{remote}/01_INBOX/{task_id}.md", ip), (f"{remote}/00_STATE/MANIFEST.json", _mp), (f"{remote}/00_STATE/LEASE.json", lp))]
            if not explicit_remote and op.is_file():
                _, pull_warn = _run_optional_sync(pull_fn, explicit_remote=False)
            else:
                pull_fn()
        if not op.is_file() or len((result_text := op.read_text(encoding="utf-8")).strip()) < max(1, int(min_chars)):
            raise BridgeError(f"Outbox result not found: {op}" if not op.is_file() else f"Outbox result {op} is too short (< {min_chars})")
        imeta = _parse_inbox_meta(inbox_text) if (inbox_text := ip.read_text(encoding="utf-8") if ip.is_file() else "") else {}
        is_synth = _effective_synthetic(bool(synthetic or imeta.get("synthetic", False)))
        (arch_dir := _ensure_within(root / "03_ARCHIVE", root / "03_ARCHIVE" / task_id)).mkdir(parents=True, exist_ok=True)
        _atomic_write_text(arch_res := _ensure_within(arch_dir, arch_dir / f"{task_id}.result.md"), result_text)
        ip.is_file() and (_atomic_write_text(_ensure_within(arch_dir, arch_dir / f"{task_id}.md"), inbox_text), ip.unlink())
        op.unlink()
        _archive_outbox_assets(root, arch_dir, task_id)
        rbytes = result_text.encode("utf-8")
        rsha, est_saved = hashlib.sha256(rbytes).hexdigest(), int(imeta.get("estimated_saved_tokens") or 4000)
        cum_saved = _update_manifest_record(root, {"task_id": task_id, "task_type": imeta.get("task_type", "unknown"), "title": imeta.get("title", task_id), "model": imeta.get("model"), "thinking": imeta.get("thinking"), "repo": imeta.get("repo"), "status": "completed", "synthetic": is_synth, "estimated_saved_tokens": est_saved, "result_bytes": len(rbytes), "result_sha256": rsha, "packed_at": imeta.get("packed_at"), "collected_at": _utc_now_iso()}, upsert=True)
        lease = _read_json(lp, default=_default_lease())
        if lease_rel := (lease.get("task_id") == task_id):
            _atomic_write_json(lp, lease := {**_default_lease(), "last_task_id": task_id})
            _reset_dynamic_gem_slots(root, remote, sync=False)
        collect_copies = [(_mp, "00_STATE/MANIFEST.json"), *(([(lp, "00_STATE/LEASE.json"), *((root / "06_GEM_SLOTS" / sn, f"06_GEM_SLOTS/{sn}") for sn in GEM_DYNAMIC_SLOT_FILES)] if lease_rel else ()))]
        collect_mkdirs = (f"03_ARCHIVE/{task_id}", *(("06_GEM_SLOTS",) if lease_rel else ()))
        collect_deletes = (f"01_INBOX/{task_id}.md", f"02_OUTBOX/{task_id}.result.md")
        collect_ops = [{"kind": "mkdir", "dst": d} for d in collect_mkdirs] + [{"kind": "copydir", "src": str(arch_dir), "dst": f"03_ARCHIVE/{task_id}"}] + [{"kind": "copyto", "src": str(s), "dst": d} for s, d in collect_copies] + [{"kind": "delete", "dst": d} for d in collect_deletes]
        synced_ok, push_warn = _run_optional_sync(lambda: _rclone_sync(True, remote, mkdirs=collect_mkdirs, dirs=((arch_dir, f"03_ARCHIVE/{task_id}"),), copies=collect_copies, deletes=collect_deletes), explicit_remote=explicit_remote, root=root, remote=remote, deferred_ops=collect_ops) if sync else (False, None)
        sync_warn = push_warn or pull_warn
        dchan, dmod, dlat = _detect_result_channel_meta(result_text, default_channel)
        eff_ck = caller_kind or (str(imeta.get("caller_kind")) if imeta.get("caller_kind") else None)
        eff_src = source or (str(imeta.get("source")) if imeta.get("source") else None) or (os.environ.get("AGY_BRIDGE_SOURCE", "").strip() or None)
        is_sc = (str(eff_ck or "").strip().lower() == "swarm_sidecar") or str(eff_src or "").strip().lower().startswith("swarm_sidecar")
        eff_cons = False if is_sc else (consumed_by_agy if isinstance(consumed_by_agy, bool) else True)
        eff_cts = consumed_ts_utc or (_utc_now_iso() if eff_cons is True else None)
        eff_sha = artifact_content_sha256 or _compute_content_sha256(inbox_text) or rsha
        eff_sid = _resolve_agy_session_id(agy_session_id=agy_session_id, session_hash=session_hash, root_session_hash=root_session_hash)
        _record_telemetry_event(root, event_type="collect", task_id=task_id, task_type=str(imeta.get("task_type") or ""), repo_name=str(imeta.get("repo") or ""), channel=dchan, web_model=dmod or str(imeta.get("model") or ""), thinking_level=str(imeta.get("thinking") or ""), raw_input_bytes=len(inbox_text.encode("utf-8")) if inbox_text else 0, raw_input_tokens_est=_estimate_text_tokens(inbox_text) if inbox_text else max(0, est_saved // 4), condensed_result_bytes=len(rbytes), condensed_result_tokens_est=_estimate_text_tokens(result_text), latency_s=dlat, status="ok", synthetic=is_synth, trigger_id=trigger_id, decision_id=decision_id, session_hash=session_hash, offload_id=offload_id, attempt_id=attempt_id, source=eff_src, caller_kind=eff_ck, agy_session_id=eff_sid, root_session_hash=root_session_hash, artifact_content_sha256=eff_sha, consumed_by_agy=eff_cons, consumed_ts_utc=eff_cts)
        return _with_sync_info({"status": "OK", "command": "collect", "taskId": task_id, "archive_dir": str(arch_dir), "result_path": str(arch_res), "result_bytes": len(rbytes), "result_sha256": rsha, "estimated_saved_tokens": est_saved, "cumulative_estimated_saved_tokens": cum_saved, "synthetic": is_synth, "synced": bool(synced_ok and pull_warn is None), "lease": lease, "lease_released": lease_rel}, None, sync_warn)

def cmd_collect(args: argparse.Namespace) -> Dict[str, Any]:
    root, remote, sync, skip_r = _bus_ctx(args)
    return _with_skip(_collect_task(root=root, remote=remote, sync=sync, task_id=args.task_id, min_chars=args.min_chars, synthetic=_effective_synthetic(bool(getattr(args, "synthetic", False))), default_channel="manual", explicit_remote=_has_explicit_remote(args), **_extract_correlation_kwargs(args)), skip_r)

def cmd_browser(args: argparse.Namespace) -> Dict[str, Any]:
    wr, port = _mod("web_relay"), int(args.port)
    cdp_url, pdir, ap_f = getattr(args, "cdp_url", None) or f"http://127.0.0.1:{port}", getattr(args, "profile_dir", None), (Path(r).expanduser() if (r := getattr(args, "devtools_active_port_file", None)) else None)
    try:
        acts = {"start": lambda: wr.browser_start(port=port, profile_dir=pdir, url=args.url, headless=bool(args.headless)), "status": lambda: wr.browser_status(cdp_url=cdp_url, profile_dir=pdir, active_port_file=ap_f), "connect": lambda: wr.browser_connect(wait_allow_seconds=_validate_bounded_float(getattr(args, "wait_allow", DEFAULT_WAIT_ALLOW_SECONDS), "--wait-allow", MIN_WAIT_ALLOW_SECONDS, MAX_WAIT_ALLOW_SECONDS), cdp_url=getattr(args, "cdp_url", None) or (f"http://127.0.0.1:{port}" if port != wr.DEFAULT_CDP_PORT else None), active_port_file=ap_f), "stop": lambda: wr.browser_stop(port=port, profile_dir=pdir)}
        if args.action in acts:
            return acts[args.action]()
        raise BridgeError(f"Unknown browser action: {args.action}")
    except wr.WebRelayError as exc:
        _raise_relay_error(exc)

def _discover_outbox_task_ids(root: Path, remote: str, sync: bool) -> List[str]:
    tids = {p.name[:-len(".result.md")] for p in ((root / "02_OUTBOX").glob("*.result.md") if (root / "02_OUTBOX").is_dir() else ()) if not p.name.startswith(".")}
    sync and tids.update(n[:-len(".result.md")] for it in _rclone_lsjson_dir(f"{remote}/02_OUTBOX") if not it.get("IsDir") and (n := str(it.get("Name") or it.get("Path") or "")) and not n.startswith(".") and n.endswith(".result.md"))
    return sorted(tids)

def _watch_poll_once(root: Path, remote: str, sync: bool, min_chars: int, synthetic: bool) -> Dict[str, Any]:
    with _bridge_state_lock(root):
        disc, coll, errs = _discover_outbox_task_ids(root, remote, sync), [], []
        for tid in disc:
            try:
                _ensure_within(root / "02_OUTBOX", root / "02_OUTBOX" / f"{(stid := _validate_task_id(tid))}.result.md")
                coll.append(_collect_task(root=root, remote=remote, sync=sync, task_id=stid, min_chars=min_chars, synthetic=synthetic, default_channel="drive-outbox"))
            except BridgeError as exc:
                errs.append({"taskId": tid, "error": str(exc)})
        return {"checked_at": _utc_now_iso(), "discovered_count": len(disc), "collected_count": len(coll), "collected": coll, "errors": errs}

def cmd_watch(args: argparse.Namespace) -> Dict[str, Any]:
    import signal
    root, remote, sync, min_chars, synth = resolve_bridge_root(args.bridge_root), resolve_remote(args.remote), not args.no_sync, int(args.min_chars), _effective_synthetic(bool(getattr(args, "synthetic", False)))
    _ensure_local_dirs(root)
    if args.once:
        return {"status": "OK", "command": "watch", "once": True, "bridge_root": str(root), "remote": remote, "synced": sync, **_watch_poll_once(root, remote, sync, min_chars, synth)}
    interval, stop_flag, cycles, total_coll = max(5, int(args.interval)), False, 0, 0
    def _stop(_s: int, _f: Any) -> None:
        nonlocal stop_flag
        stop_flag = True
    ot, oi = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        while not stop_flag:
            cycles += 1
            total_coll += (cyc := _watch_poll_once(root, remote, sync, min_chars, synth))["collected_count"]
            (cyc["collected_count"] > 0 or cyc["errors"] or cycles == 1) and print(json.dumps({"status": "OK", "command": "watch", "cycle": cycles, "bridge_root": str(root), "remote": remote, **cyc}, ensure_ascii=False), flush=True)
            if args.max_cycles and cycles >= int(args.max_cycles):
                break
            slept = 0
            while slept < interval and not stop_flag:
                time.sleep(step := min(1, interval - slept))
                slept += step
    finally:
        signal.signal(signal.SIGTERM, ot)
        signal.signal(signal.SIGINT, oi)
    return {"status": "OK", "command": "watch", "once": False, "cycles": cycles, "total_collected": total_coll, "bridge_root": str(root), "remote": remote}

def cmd_analytics(args: argparse.Namespace) -> Union[Dict[str, Any], str]:
    if (mod := _load_analytics()) is None:
        raise BridgeError("analytics.py module not found in agy-gemini-bridge directory.")
    tdir = mod.resolve_telemetry_dir(resolve_bridge_root(args.bridge_root))
    base_res = mod.freeze_baseline(tdir, force=bool(args.force)) if args.init_baseline else None
    ref_res = mod.refresh_analytics_outputs(tdir, days=int(args.days), html_out_path=Path(args.html_out).expanduser() if getattr(args, "html_out", None) else None) if args.refresh else None
    rep = mod.build_analytics_report(tdir, days=int(args.days), since_iso=getattr(args, "since", None), until_iso=getattr(args, "until", None), complete_days_only=bool(getattr(args, "complete_days_only", False)), include_synthetic=bool(args.include_synthetic))
    sc, fmt = bool(getattr(args, "show_cost", False)), args.format
    if fmt == "all":
        return {"status": "OK", "command": "analytics", "telemetry_dir": str(tdir), "baseline_initialized": base_res is not None, "refreshed": ref_res, "report": rep, "markdown": mod.render_markdown(rep, show_cost=sc), "x_thread": mod.render_x_thread(rep), "html_chars": len(mod.render_html_dashboard(rep, show_cost=sc))}
    return {"md": lambda: mod.render_markdown(rep, show_cost=sc), "x-thread": lambda: mod.render_x_thread(rep), "html": lambda: mod.render_html_dashboard(rep, show_cost=sc)}.get(fmt, lambda: rep)()

def cmd_stats(args: argparse.Namespace) -> Dict[str, Any]:
    root, remote, sync, _ = _bus_ctx(args)
    lease, manifest = _load_bus_state(root, remote, sync)
    tasks, by_type = list(manifest.get("tasks") or []), {}
    for t in tasks:
        b = by_type.setdefault(str(t.get("task_type") or "unknown"), {"count": 0, "estimated_saved_tokens": 0})
        b["count"], b["estimated_saved_tokens"] = b["count"] + 1, b["estimated_saved_tokens"] + int(t.get("estimated_saved_tokens") or 0)
    return {"status": "OK", "command": "stats", "bridge_root": str(root), "remote": remote, "total_tasks": len(tasks), "completed_tasks": sum(1 for t in tasks if t.get("status") == "completed"), "cumulative_estimated_saved_tokens": sum(int(t.get("estimated_saved_tokens") or 0) for t in tasks), "by_type": by_type, "active_lease": lease, "recent_tasks": tasks[-10:]}

def cmd_mount(args: argparse.Namespace) -> Dict[str, Any]:
    remote = resolve_remote(args.remote)
    if args.dir is not None and str(args.dir).strip().startswith("-"):
        raise BridgeError(f"Invalid mount directory {args.dir!r}: must not start with '-'")
    (mdir := Path(_guard_rclone_arg(str(Path(args.dir or str(DEFAULT_MOUNT_DIR)).expanduser().resolve()), "mount_dir"))).mkdir(parents=True, exist_ok=True)
    if (proc := _run_rclone(["mount", remote, str(mdir), "--vfs-cache-mode", "writes", "--daemon"], timeout=30)).returncode != 0:
        raise BridgeError(f"rclone mount failed: {proc.stderr.strip()}")
    return {"status": "OK", "command": "mount", "remote": remote, "mount_dir": str(mdir)}

def cmd_umount(args: argparse.Namespace) -> Dict[str, Any]:
    mdir, last_err = Path(args.dir or str(DEFAULT_MOUNT_DIR)).expanduser().resolve(), ""
    for b in ("fusermount3", "fusermount", "umount"):
        if exe := shutil.which(b):
            if (proc := subprocess.run(([exe, "-u", str(mdir)] if b.startswith("fusermount") else [exe, str(mdir)]), capture_output=True, text=True, timeout=15, env=os.environ.copy())).returncode == 0:
                return {"status": "OK", "command": "umount", "mount_dir": str(mdir), "tool": b}
            last_err = proc.stderr.strip() or proc.stdout.strip()
    raise BridgeError(f"Failed to unmount {mdir}: {last_err or 'no unmount utility found'}")

def cmd_guard(args: argparse.Namespace) -> Dict[str, Any]:
    return _mod_call("guard_ops", "GuardOpsError", lambda g: g.dispatch_guard_args(args))

def _compute_response_cache_key(pr: Any, norm_prompt: str, snapshot_text: str, diff_text: str, extra_text: str, extra_attachments: Sequence[Path], task_type: str, model: str, eff_preset: Optional[str], thinking: str = "") -> str:
    import hashlib
    files_digest = ""
    if snapshot_text or diff_text or extra_text or extra_attachments:
        h = hashlib.sha256()
        [h.update(lbl.encode("utf-8")) or h.update(txt.encode("utf-8", errors="replace")) for lbl, txt in (("SNAPSHOT:\n", snapshot_text), ("DIFF:\n", diff_text), ("EXTRA:\n", extra_text)) if txt]
        for ap in sorted((Path(x) for x in extra_attachments), key=lambda p: p.name):
            h.update(f"ATTACH:{ap.name}\n".encode("utf-8"))
            with contextlib.suppress(OSError, ValueError):
                from sanitizer import read_outbound_bytes
                h.update(read_outbound_bytes(ap))
        files_digest = h.hexdigest()
    eff_think = str(thinking or "").strip()
    eff_tier = f"{str(model or '').strip()}:{eff_think}" if eff_think else str(model or "")
    if hasattr(pr, "compute_response_cache_key"):
        try:
            return str(pr.compute_response_cache_key(norm_prompt, files_digest=files_digest, task_type=task_type, model_tier=eff_tier, preset=str(eff_preset or "")))
        except TypeError:
            return str(pr.compute_response_cache_key(norm_prompt))
    payload = {"prompt": norm_prompt, "files_digest": files_digest, "task_type": task_type, "model": str(model or ""), "preset": str(eff_preset or ""), **({"thinking": eff_think.lower()} if eff_think else {})}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()

def _write_run_archive_and_manifest(root: Path, task_id: str, prompt_doc: str, result_md: str, *, task_type: str, title: str, used_model: str, thinking: str, repo_name: Optional[str], is_synthetic: bool, est_saved: int, packed_at: str) -> Tuple[Path, Path, Path, bytes, str, int]:
    import hashlib
    (arch_dir := _ensure_within(root / "03_ARCHIVE", root / "03_ARCHIVE" / task_id)).mkdir(parents=True, exist_ok=True)
    arch_inbox, arch_res, out_res = _ensure_within(arch_dir, arch_dir / f"{task_id}.md"), _ensure_within(arch_dir, arch_dir / f"{task_id}.result.md"), _ensure_within(root / "02_OUTBOX", root / "02_OUTBOX" / f"{task_id}.result.md")
    [_atomic_write_text(p, txt) for p, txt in ((arch_inbox, prompt_doc), (arch_res, result_md), (out_res, result_md))]
    rbytes, rsha = result_md.encode("utf-8"), hashlib.sha256(result_md.encode("utf-8")).hexdigest()
    with _bridge_state_lock(root):
        cum_saved = _update_manifest_record(root, {"task_id": task_id, "task_type": task_type, "title": title, "model": used_model, "thinking": thinking, "repo": repo_name, "status": "completed", "synthetic": is_synthetic, "estimated_saved_tokens": est_saved, "result_bytes": len(rbytes), "result_sha256": rsha, "packed_at": packed_at, "collected_at": _utc_now_iso()})
    return arch_dir, arch_res, out_res, rbytes, rsha, cum_saved

def _execute_fast_run_spec(**sp: Any) -> Dict[str, Any]:
    total_start = time.monotonic()
    root, task_type = sp["root"], sp.get("task_type", "research")
    _ensure_local_dirs(root)
    is_synth, task_id = _effective_synthetic(bool(sp.get("synthetic"))), _validate_task_id(_generate_task_id(task_type))
    norm_t, norm_wb = (sp.get("transport") or "auto").strip().lower(), (sp.get("writeback") or "dom").strip().lower()
    snap_root = _ensure_within(root / "04_SNAPSHOTS", root / "04_SNAPSHOTS" / "_tasks" / task_id) if (norm_t != "github-mcp" and sp.get("project")) else None
    try:
        return _execute_fast_run_spec_impl(**{**sp, "task_id": task_id, "task_snap_root": snap_root, "total_start": total_start, "is_synthetic": is_synth, "norm_transport": norm_t, "norm_writeback": norm_wb})
    finally:
        snap_root is not None and shutil.rmtree(snap_root, ignore_errors=True)

def _execute_fast_run_spec_impl(**sp: Any) -> Dict[str, Any]:
    root, remote, sync, async_sync = sp["root"], sp["remote"], sp["sync"], sp["async_sync"]
    task_id, task_snap_root, total_start, is_synthetic = sp["task_id"], sp["task_snap_root"], sp["total_start"], sp["is_synthetic"]
    norm_t, norm_wb, task_type, title = sp["norm_transport"], sp["norm_writeback"], sp.get("task_type", "research"), sp["title"]
    model, thinking, mode, timeout = sp.get("model", "4 Neon"), sp.get("thinking", "XHigh"), sp.get("mode", "auto"), sp.get("timeout", 180)
    project, files, diff = sp.get("project"), sp.get("files"), bool(sp.get("diff", False))
    verified_skill = resolve_pinned_web_skill(sp.get("skill")) if sp.get("skill") else None
    cfg, pr = _read_user_guard_config_raw(), _mod("pool_router")
    extra_atts, (red_instr, red_cnt) = _parse_extra_attachments(sp.get("attach")), _mod("redact_text")(sp["instructions"])
    if len(red_instr.encode("utf-8")) > 8192 and not _looks_like_diff_text(red_instr) and len(red_instr.splitlines()) >= 10 and _CLI_LOG_LINE_RE.search(red_instr):
        red_instr = _mod("compact_tool_stdout")(red_instr, is_diff=False, max_bytes=8192)
    user_instr = red_instr
    red_instr, eff_preset, eff_compact = _apply_poteto_preset_if_active(red_instr, preset=sp.get("preset"), compact=sp.get("compact"), task_type=task_type, cfg=cfg)
    ctx = _load_context_bundle_inputs(root, task_snap_root or (root / "04_SNAPSHOTS"), project=project, files=files, diff=diff, max_snapshot_kb=sp.get("max_snapshot_kb", 512), extra_context=sp.get("extra_context"), from_brain=sp.get("from_brain"), brain_max_kb=sp.get("brain_max_kb", 16), brain_turns=sp.get("brain_turns", 6), need_snapshot=(norm_t != "github-mcp"))
    red_cnt += ctx["redaction_count"]
    snap_res, repo_name, snap_txt, diff_txt, extra_txt, snap_b, diff_b = ctx["snapshot_res"], ctx["repo_name"], ctx["snapshot_text"], ctx["diff_text"], ctx["extra_text"], ctx["snapshot_bytes"], ctx["diff_bytes"]
    doc_kw: Dict[str, Any] = dict(task_id=task_id, task_type=task_type, title=title, model=model, thinking=thinking, instructions=red_instr, repo_name=repo_name, snapshot_text=snap_txt, diff_text=diff_txt, extra_text=extra_txt, synthetic=is_synthetic)
    est_saved = _estimate_saved_tokens(snap_b, diff_b, len(_build_inbox_document(**doc_kw, estimated_saved_tokens=0).encode("utf-8")), task_type)
    prompt_text = _build_inbox_document(**doc_kw, estimated_saved_tokens=est_saved)
    inbox_meta = {"task_id": task_id, "task_type": task_type, "title": title, "model": model, "thinking": thinking, "repo": repo_name, "estimated_saved_tokens": est_saved, "synthetic": is_synthetic, "packed_at": _utc_now_iso()}
    raw_b, full_tok, prompt_tok = len(prompt_text.encode("utf-8")), _estimate_text_tokens(prompt_text), _estimate_text_tokens(user_instr)
    bun_tok, in_scope = max(0, full_tok - prompt_tok), ("full_inbox" if (snap_b > 0 or diff_b > 0 or extra_txt) else "prompt_only")
    try:
        cache_ttl_s = float(900 if cfg.get("response_cache_ttl_s", 900) is None else cfg.get("response_cache_ttl_s", 900))
    except (TypeError, ValueError):
        cache_ttl_s = 900.0
    cache_elig = not sp.get("no_cache") and cache_ttl_s > 0 and (mode or "auto").strip().lower() != "bundle" and not sp.get("tool_mode") and not sp.get("skill") and pr and hasattr(pr, "lookup_response_cache")
    cache_key = _compute_response_cache_key(pr, " ".join(red_instr.split()), snap_txt, diff_txt, extra_txt, extra_atts, task_type, model, eff_preset, thinking=thinking) if cache_elig else ""
    cached_hit, cached_entry = False, None
    if cache_key:
        with contextlib.suppress(Exception):
            cached_entry = pr.lookup_response_cache(root, cache_key, ttl_s=cache_ttl_s)
        cached_hit = isinstance(cached_entry, dict) and bool(str(cached_entry.get("result_md") or "").strip())
    if cached_hit:
        cmeta = cached_entry.get("meta") if isinstance(cached_entry.get("meta"), dict) else {}
        used_model, sel_mode, att_mode, tr_used, lat_s, cdp_meta, note_s = str(cmeta.get("selected_model") or model), "response-cache", "none", norm_t, 0.0, {}, "response_cache_hit"
        result_md, prompt_doc, lease_path, auto_hop, auto_files, auto_rej = str(cached_entry["result_md"]), prompt_text, None, 0, [], []
    else:
        lease_path = _write_task_lease(root, task_id, holder="gemini", task_type=task_type, model=model, thinking=thinking, note="Fast-path in-flight execution")
        snap_file = ((getattr(snap_res, "snapshot_md_path", None) or getattr(snap_res, "snapshot_file", None)) if snap_res is not None else None)
        rcfg = {**_relay_opts(sp, prefer_gem_slots=False, default_transport="auto", default_use_warm=True), "root": root, "task_id": task_id, "prompt_text": prompt_text, "inbox_meta": dict(inbox_meta), "extra_atts": extra_atts, "transport": norm_t, "project": project, "files": list(files or ()), "instr_override": red_instr, "writeback": norm_wb, "snapshots_root": task_snap_root, "cfg": cfg, "model": model, "thinking": thinking, "explicit_nl_check": False, "inline_fallback": True, "has_files_or_diff": bool(files or diff or snap_b > 0 or diff_b > 0), "snap_file": snap_file, "gem_slots": bool(sp.get("gem_slots")), "sync": sync, "est_saved": est_saved, "repo_name": repo_name, "is_synthetic": is_synthetic, "snap_txt": snap_txt, "diff_txt": diff_txt, "extra_txt": extra_txt, "title": title, "task_type": task_type, "auto_bundle_prompt": red_instr, "tmp_prefix": "agy_run_bundle_"}
        res = _run_relay_pipeline(rcfg)
        if res["bundle"]:
            _write_task_lease(root, task_id, holder="gemini", task_type=task_type, model=model, thinking=thinking, note="Waiting manual bundle submit")
            _atomic_write_text(ip := _bus_file(root, "01_INBOX", f"{task_id}.md"), res["task_text"])
            twall, sf = round(max(0.0, time.monotonic() - total_start), 3), ("" if sync else " --no-sync")
            return _with_skip({"status": "OK", "command": "run", "mode": "bundle", "channel": "bundle", "task_id": task_id, "taskId": task_id, "elapsed_ms": int(round(twall * 1000)), "total_wall_s": twall, "inbox_path": str(ip), "clipboard_copied": res["copied"], "clipboard_tool": res["clip_tool"], "transport": res["transport"], "synced": sync, "next_step": f"Paste into gemini.google.com/app, then run: agy-bridge submit{sf} --task-id {task_id} --clipboard && agy-bridge collect{sf} --task-id {task_id}"}, sp.get("sync_skipped_reason"))
        result_md, cdp_meta, used_model, sel_mode, att_mode, prompt_doc, tr_used, lat_s, auto_hop, auto_files, auto_rej = res["result_md"], res["cdp_meta"], res["used_model"], res["selected_mode"], res["att_mode"], res["task_text"], res["transport"], res["latency_s"], res["auto_hop"], res["auto_files"], res["auto_rej"]
    arch_dir, arch_res, out_res, rbytes, rsha, cum_saved = _write_run_archive_and_manifest(root, task_id, prompt_doc, result_md, task_type=task_type, title=title, used_model=used_model, thinking=thinking, repo_name=repo_name, is_synthetic=is_synthetic, est_saved=est_saved, packed_at=inbox_meta["packed_at"])
    amap, apaths = _archive_outbox_assets(root, arch_dir, task_id) if not cached_hit else ({}, [])
    if not cached_hit:
        if cache_elig and cache_key and sel_mode != "bundle" and result_md.strip() and pr and hasattr(pr, "store_response_cache"):
            with contextlib.suppress(Exception):
                pr.store_response_cache(root, cache_key, result_md=result_md, meta={"selected_model": used_model, "channel": sel_mode, "task_type": task_type, "preset": eff_preset or ""}, ttl_s=cache_ttl_s)
        with _bridge_state_lock(root):
            _write_task_lease(root, task_id, holder="idle", task_type=task_type, model=used_model, thinking=thinking, note="Fast-path completed")
        note_s = _format_relay_note(f"fast_run transport={tr_used} warm={bool(cdp_meta.get('warm_pool') or cdp_meta.get('warm_hit'))}", cdp_meta)
    out_tok = _estimate_text_tokens(result_md)
    disp_md, r_chars = _compact_reingest_if_needed(result_md, result_path=out_res, full_stdout=bool(sp.get("full_stdout")), cfg=cfg)
    r_tok = _estimate_reingest_saved_tokens(result_md, disp_md, r_chars)
    extra_tel, slot_tel = _tel_extra_and_slots(sel_mode, cdp_meta, eff_preset, r_tok, (full_tok + out_tok) if sel_mode == "local-llm" else None)
    eff_ck = sp.get("caller_kind")
    eff_src = sp.get("source") or (os.environ.get("AGY_BRIDGE_SOURCE", "").strip() or None)
    is_sc = (str(eff_ck or "").strip().lower() == "swarm_sidecar") or str(eff_src or "").strip().lower().startswith("swarm_sidecar")
    eff_cons = False if is_sc else (sp["consumed_by_agy"] if isinstance(sp.get("consumed_by_agy"), bool) else True)
    eff_cts = sp.get("consumed_ts_utc") or (_utc_now_iso() if eff_cons is True else None)
    eff_sha = sp.get("artifact_content_sha256") or _compute_content_sha256(prompt_text)
    eff_sid = _resolve_agy_session_id(agy_session_id=sp.get("agy_session_id"), session_hash=sp.get("session_hash"), root_session_hash=sp.get("root_session_hash"))
    _record_telemetry_event(root, event_type="collect", task_id=task_id, task_type=task_type, repo_name=repo_name or "", channel=sel_mode, web_model=used_model, thinking_level=thinking, raw_input_bytes=raw_b, raw_input_tokens_est=full_tok, condensed_result_bytes=len(rbytes), condensed_result_tokens_est=out_tok, latency_s=lat_s, status="ok", synthetic=is_synthetic, note=note_s, input_scope=in_scope, prompt_tokens_est=prompt_tok, bundle_tokens_est=bun_tok, trigger_id=sp.get("trigger_id"), decision_id=sp.get("decision_id"), session_hash=sp.get("session_hash"), offload_id=sp.get("offload_id"), attempt_id=sp.get("attempt_id"), source=eff_src, caller_kind=eff_ck, agy_session_id=eff_sid, root_session_hash=sp.get("root_session_hash"), artifact_content_sha256=eff_sha, consumed_by_agy=eff_cons, consumed_ts_utc=eff_cts, reingest_saved_tokens_est=r_tok if r_tok > 0 else None, **extra_tel, **slot_tel)
    sync_q, sync_warn, synced_ok = False, None, bool(sync and not async_sync and not cached_hit)
    if sync and not cached_hit:
        ops = [{"kind": "mkdir", "dst": f"03_ARCHIVE/{task_id}"}, {"kind": "copydir", "src": str(arch_dir), "dst": f"03_ARCHIVE/{task_id}"}, {"kind": "copyto", "src": str(root / "00_STATE" / "MANIFEST.json"), "dst": "00_STATE/MANIFEST.json"}]
        if async_sync:
            _enqueue_sync_job(root, remote, ops)
            sync_q = True
        else:
            synced_ok, sync_warn = _run_optional_sync(lambda: [_exec_sync_op(remote, op, check_exists=False) for op in ops], explicit_remote=bool(sp.get("explicit_remote", False)), root=root, remote=remote, deferred_ops=ops)
            sync_q = not synced_ok
    twall = 0.0 if cached_hit else round(max(0.0, time.monotonic() - total_start), 3)
    out: Dict[str, Any] = {"status": "OK", "command": "run", "task_id": task_id, "taskId": task_id, "mode": sel_mode, "channel": sel_mode, "pool": _derive_pool_name(sel_mode), "selected_model": used_model, "thinking": thinking, "latency_s": lat_s, "elapsed_ms": 0 if cached_hit else int(round(twall * 1000)), "total_wall_s": twall, "result_path": str(arch_res), "outbox_path": str(out_res), "result_bytes": len(rbytes), "result_sha256": rsha, "estimated_saved_tokens": est_saved, "cumulative_estimated_saved_tokens": cum_saved, "redaction_count": red_cnt, "input_tokens_est": full_tok, "output_tokens_est": out_tok, "prompt_tokens_est": prompt_tok, "bundle_tokens_est": bun_tok, "input_scope": in_scope, "reingest_saved_chars": r_chars, "reingest_saved_tokens_est": r_tok, "synthetic": is_synthetic, "synced": synced_ok, "sync_queued": sync_q, "response_cache_hit": cached_hit, "result_md": disp_md, **({"tool_mode": str(sp.get("tool_mode") or "")} if sp.get("tool_mode") else {}), **({"skill": verified_skill["skill_name"]} if verified_skill else {}), **({"response_cache_key": cache_key} if cached_hit else {"transport": tr_used, "writeback": norm_wb, "attachment_mode": att_mode, "task_lease_path": str(lease_path)}), **({"auto_file_bundle_hop": auto_hop, "auto_bundled_files": auto_files} if auto_hop else {}), **({"auto_bundle_rejected": auto_rej} if auto_rej else {})}
    if not cached_hit:
        _finish_relay_payload(out, cdp_meta, keys=_FAST_META_KEYS, slot_tel=slot_tel, eff_preset=eff_preset, eff_compact=eff_compact, r_chars=0, r_tok=r_tok, arch_dir=arch_dir, apaths=apaths, amap=amap, archive_assets=True)
    else:
        _finish_relay_payload(out, {}, keys=(), slot_tel={}, eff_preset=eff_preset, eff_compact=eff_compact, r_chars=0, r_tok=r_tok)
    return _with_sync_info(out, sp.get("sync_skipped_reason"), sync_warn)

_RUN_SPEC_KEYS = (("task_type", "type", "research"), ("project", "project", None), ("diff", "diff", False), ("extra_context", "extra_context", None), ("from_brain", "from_brain", None), ("brain_max_kb", "brain_max_kb", 16), ("brain_turns", "brain_turns", 6), ("max_snapshot_kb", "max_snapshot_kb", 512), ("model", "model", "4 Neon"), ("thinking", "thinking", "XHigh"), ("mode", "mode", "auto"), ("transport", "transport", "auto"), ("writeback", "writeback", "dom"), ("git_remote", "git_remote", None), ("sync_repo", "sync_repo", None), ("allow_dirty", "allow_dirty", False), ("attach", "attach", None), ("tool_mode", "tool_mode", ""), ("skill", "skill", None), ("timeout", "timeout", 180), ("cdp_url", "cdp_url", DEFAULT_CDP_URL), ("llm_url", "llm_url", DEFAULT_LLM_URL), ("llm_model", "llm_model", DEFAULT_LLM_MODEL), ("wait_allow_seconds", "wait_allow", DEFAULT_WAIT_ALLOW_SECONDS), ("upload_timeout", "upload_timeout", DEFAULT_UPLOAD_TIMEOUT_SECONDS), ("debug_upload", "debug_upload", False), ("synthetic", "synthetic", False), ("gem_slots", "gem_slots", False), ("cold", "cold", False), ("strict_warm_pool", "strict_warm_pool", False), ("pool_size", "pool_size", None), ("preset", "preset", None), ("compact", "compact", None), ("full_stdout", "full_stdout", False), ("model_explicit", "model_explicit", False), ("no_cache", "no_cache", False), ("prefer_local_llm", "prefer_local_llm", False), ("async_sync", "async_sync", False), ("source", "source", None), ("caller_kind", "caller_kind", None), ("agy_session_id", "agy_session_id", None), ("root_session_hash", "root_session_hash", None), ("artifact_content_sha256", "artifact_content_sha256", None), ("consumed_by_agy", "consumed_by_agy", None), ("consumed_ts_utc", "consumed_ts_utc", None))

_PREVIEW_MAX_FILE_BYTES = 2 * 1024 * 1024


def _is_loopback_http_url(raw_url: Optional[str]) -> bool:
    import urllib.parse
    s = str(raw_url or "").strip()
    if not s:
        return False
    try:
        parsed = urllib.parse.urlsplit(s)
    except ValueError:
        return False
    host = (parsed.hostname or "").strip().lower()
    return parsed.scheme in ("http", "https") and host in ("127.0.0.1", "localhost", "::1")


def _eval_exclusion_fail_closed(is_excl_fn: Any, rel_s: str) -> Tuple[bool, str]:
    if not callable(is_excl_fn):
        return True, "exclusion_helper_unavailable"
    try:
        res = is_excl_fn(rel_s)
    except Exception:
        return True, "exclusion_check_error"
    if isinstance(res, tuple):
        if len(res) == 0:
            return True, "malformed_exclusion_result"
        blocked = bool(res[0])
        reason = str(res[1]) if len(res) > 1 and res[1] else "excluded_sensitive_pattern"
        return blocked, reason
    if isinstance(res, bool):
        return res, "excluded_sensitive_pattern"
    return True, "malformed_exclusion_result"


def _build_run_preview_receipt(
    *,
    instructions: str,
    project: Optional[str],
    files: Optional[Sequence[str]],
    include_diff: bool,
    mode: str,
    model: str,
    thinking: str,
    task_type: str,
    transport: str = "auto",
    llm_url: str = DEFAULT_LLM_URL,
    extra_context: Optional[str] = None,
    from_brain: Optional[str] = None,
    tool_mode: str = "",
    skill: Optional[str] = None,
    session_override: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Build an offline, zero-network informational preview bound to payload, target, and fail-closed policy."""
    import hashlib
    from _bridge_util import _GIT_SAFE, get_error_remediation_hint, resolve_effective_session_policy

    redact_fn = _mod("redact_text")
    is_excl_fn = None
    with contextlib.suppress(BridgeError, ImportError, AttributeError):
        is_excl_fn = _mod("is_excluded_rel_path")

    proj = Path(project).expanduser().resolve() if project else Path.cwd().resolve()
    base_airgap = False
    policy_error = ""
    policy_path = proj / ".agy-bridge-policy.toml"
    if policy_path.exists():
        try:
            if policy_path.is_symlink() or not policy_path.is_file():
                raise OSError("policy file must be a regular file")
            ptxt = policy_path.read_text(encoding="utf-8")
            m_ag = re.search(r"(?mi)^\s*airgap\s*=\s*(true|false)\b", ptxt)
            if m_ag:
                base_airgap = m_ag.group(1).lower() == "true"
            elif re.search(r"(?mi)^\s*airgap\s*=", ptxt):
                base_airgap = True
                policy_error = "invalid_airgap_value"
        except Exception:
            base_airgap = True
            policy_error = "unreadable_policy_file"

    eff_policy = resolve_effective_session_policy(
        {"airgap": base_airgap, "readonly": False, "approval_mode": "ask" if base_airgap else "allow"},
        session_override,
    )

    red_instr, total_redactions = redact_fn(instructions)
    included_files: List[Dict[str, Any]] = []
    excluded_files: List[Dict[str, Any]] = []
    payload_parts: List[str] = [f"PROMPT:\n{red_instr}"]
    total_bytes = len(red_instr.encode("utf-8"))

    if extra_context and str(extra_context).strip():
        red_ec, ec_red = redact_fn(str(extra_context))
        total_redactions += int(ec_red)
        total_bytes += len(red_ec.encode("utf-8"))
        payload_parts.append(f"EXTRA_CONTEXT:\n{red_ec}")

    for raw_f in (files or ()):
        fp = Path(str(raw_f)).expanduser()
        cand = fp if fp.is_absolute() else (proj / fp)
        try:
            resolved = resolve_path_safe(cand, [proj])
            rel_s = resolved.relative_to(proj).as_posix()
        except Exception:
            excluded_files.append({"path": str(raw_f), "reason": "outside_project_root"})
            continue
        blocked, ex_reason = _eval_exclusion_fail_closed(is_excl_fn, rel_s)
        if blocked:
            excluded_files.append({"path": rel_s, "reason": ex_reason})
            continue
        if not resolved.is_file():
            excluded_files.append({"path": rel_s, "reason": "missing_file"})
            continue
        try:
            fsize = resolved.stat().st_size
            if fsize > _PREVIEW_MAX_FILE_BYTES:
                excluded_files.append({"path": rel_s, "reason": f"exceeds_preview_limit({fsize}>{_PREVIEW_MAX_FILE_BYTES})"})
                continue
            raw_txt = resolved.read_bytes()[: _PREVIEW_MAX_FILE_BYTES].decode("utf-8", errors="replace")
        except OSError:
            excluded_files.append({"path": rel_s, "reason": "unreadable_file"})
            continue
        red_txt, n_red = redact_fn(raw_txt)
        total_redactions += int(n_red)
        b_len = len(red_txt.encode("utf-8"))
        total_bytes += b_len
        included_files.append({"path": rel_s, "bytes": b_len, "redactions": int(n_red), "sha256": hashlib.sha256(red_txt.encode("utf-8")).hexdigest()[:16]})
        payload_parts.append(f"FILE:{rel_s}\n{red_txt}")

    diff_bytes = 0
    if include_diff:
        git_base = [*_GIT_SAFE, "-c", "diff.textconv=", "-C", str(proj)]
        try:
            names_raw = subprocess.check_output(
                [*git_base, "diff", "--no-ext-diff", "--no-textconv", "--name-only"],
                text=True, stderr=subprocess.DEVNULL, timeout=10,
            )
            allowed_diff_paths: List[str] = []
            for rel_d in (ln.strip() for ln in names_raw.splitlines() if ln.strip()):
                d_blocked, d_reason = _eval_exclusion_fail_closed(is_excl_fn, rel_d)
                if d_blocked:
                    excluded_files.append({"path": rel_d, "reason": f"diff_{d_reason}"})
                else:
                    allowed_diff_paths.append(rel_d)
            if allowed_diff_paths:
                diff_raw = subprocess.check_output(
                    [*git_base, "diff", "--no-ext-diff", "--no-textconv", "--", *allowed_diff_paths],
                    text=True, stderr=subprocess.DEVNULL, timeout=10,
                )
                red_diff, d_red = redact_fn(diff_raw)
                total_redactions += int(d_red)
                diff_bytes = len(red_diff.encode("utf-8"))
                total_bytes += diff_bytes
                payload_parts.append(f"DIFF:\n{red_diff}")
        except Exception:
            excluded_files.append({"path": "<git diff>", "reason": "git_diff_unavailable"})

    verified_skill = resolve_pinned_web_skill(skill) if skill else None
    eff_mode_str = str(mode or "auto")
    eff_tool_mode = str(tool_mode or "").strip()
    target = {
        "mode": eff_mode_str,
        "model": str(model or "4 Neon"),
        "thinking": str(thinking or "XHigh"),
        "task_type": str(task_type or "research"),
        "transport": str(transport or "auto"),
        "llm_url": str(llm_url or "") if eff_mode_str == "local-llm" else "",
        "from_brain": str(from_brain or ""),
        **({"tool_mode": eff_tool_mode} if eff_tool_mode else {}),
        **({"skill": verified_skill["skill_name"], "skill_sha256": str(verified_skill.get("template_sha256") or "")[:16]} if verified_skill else {}),
    }
    local_loopback_ok = eff_mode_str == "local-llm" and _is_loopback_http_url(llm_url)
    airgap_blocked = bool(eff_policy["airgap"]) and not local_loopback_ok
    policy_denied = str(eff_policy.get("approval_mode") or "") == "deny"
    est_tokens = max(1, (total_bytes + 3) // 4)
    bind_blob = json.dumps({"payload": "\n---\n".join(payload_parts), "target": target, "policy": eff_policy}, sort_keys=True, ensure_ascii=False)
    preview_sha = hashlib.sha256(bind_blob.encode("utf-8")).hexdigest()
    verdict = "BLOCKED_AIRGAP" if airgap_blocked else ("BLOCKED_POLICY" if policy_denied else "PREVIEW_OK")
    extra_target_bits = (f" | tool_mode={eff_tool_mode}" if eff_tool_mode else "") + (f" | skill=/{verified_skill['skill_name']}" if verified_skill else "")
    summary_lines = [
        f"Informational Preview ({verdict}) | sha256={preview_sha[:16]}",
        f"  Target: mode={target['mode']} | model={target['model']} | thinking={target['thinking']} | transport={target['transport']} | type={target['task_type']}{extra_target_bits}",
        f"  Scope: {len(included_files)} included file(s), {len(excluded_files)} excluded, diff={diff_bytes} B, redactions={total_redactions}, est_tokens~{est_tokens:,}",
        f"  Policy: airgap={eff_policy['airgap']} | readonly={eff_policy['readonly']} | approval={eff_policy['approval_mode']}" + (f" | policy_error={policy_error}" if policy_error else ""),
    ]
    if included_files:
        summary_lines.append("  Included: " + ", ".join(it["path"] for it in included_files))
    if excluded_files:
        summary_lines.append("  Excluded: " + ", ".join(f"{it['path']}({it['reason']})" for it in excluded_files))
    if airgap_blocked:
        summary_lines.append("  Hint: " + get_error_remediation_hint("AIRGAP_BLOCKED"))
    return {
        "status": "PREVIEW",
        "ok": (not airgap_blocked) and (not policy_denied),
        "informational_only": True,
        "command": "run",
        "preview": True,
        "network_io": False,
        "browser_launched": False,
        "verdict": verdict,
        "airgap_blocked": airgap_blocked,
        "policy_denied": policy_denied,
        "policy_error": policy_error,
        "project": str(proj),
        "target": target,
        "effective_policy": eff_policy,
        "included_files": included_files,
        "excluded_files": excluded_files,
        "diff_bytes": diff_bytes,
        "redaction_count": total_redactions,
        "estimated_bytes": total_bytes,
        "estimated_tokens": est_tokens,
        "preview_sha256": preview_sha,
        "hint": get_error_remediation_hint("AIRGAP_BLOCKED") if airgap_blocked else "",
        "human_summary": "\n".join(summary_lines) + "\n",
    }


def cmd_run(args: argparse.Namespace) -> Dict[str, Any]:
    root, remote, sync, skip_r = _bus_ctx(args)
    files = _flatten_csv(getattr(args, "files", None))
    ri, rp = getattr(args, "instructions", None), getattr(args, "prompt", None)
    instr = str(ri) if (ri is not None and str(ri).strip()) else (str(rp) if (rp is not None and str(rp).strip()) else "")
    if not instr and getattr(args, "subcommand", None) == "ask" and sys.stdin and not sys.stdin.isatty() and hasattr(sys.stdin, "getvalue"):
        instr = sys.stdin.read().strip()
    if not instr:
        raise BridgeError("Either positional prompt or --instructions is required for `run`")
    eff_think = "High" if (getattr(args, "model_explicit", False) and not getattr(args, "thinking_explicit", False) and "hydrogen" in str(getattr(args, "model", "") or "").lower()) else str(getattr(args, "thinking", "XHigh"))
    raw_tool_mode = str(getattr(args, "tool_mode", "") or "")
    raw_skill = getattr(args, "skill", None)
    if raw_skill:
        resolve_pinned_web_skill(raw_skill)
    if bool(getattr(args, "preview", False)):
        return _build_run_preview_receipt(
            instructions=instr,
            project=getattr(args, "project", None),
            files=files,
            include_diff=bool(getattr(args, "diff", False)),
            mode=str(getattr(args, "mode", "auto")),
            model=str(getattr(args, "model", "4 Neon")),
            thinking=eff_think,
            task_type=str(getattr(args, "type", "research")),
            transport=str(getattr(args, "transport", "auto")),
            llm_url=str(getattr(args, "llm_url", DEFAULT_LLM_URL)),
            extra_context=getattr(args, "extra_context", None),
            from_brain=getattr(args, "from_brain", None),
            tool_mode=raw_tool_mode,
            skill=raw_skill,
        )
    rt, pol_nl = getattr(args, "title", None), _effective_no_launch_from_policy()
    reuse_ex = bool(getattr(args, "reuse_existing", False) or getattr(args, "attach_existing", False) or pol_nl)
    if bool(getattr(args, "bg", False)) or bool(getattr(args, "background", False)):
        t_exp = bool(getattr(args, "timeout_explicit", False))
        m_exp = bool(getattr(args, "model_explicit", False))
        th_exp = bool(getattr(args, "thinking_explicit", False))
        raw_t = getattr(args, "timeout", None)
        bg_model = str(getattr(args, "model", "4 Neon"))
        bg_tt = str(getattr(args, "type", "research"))
        eff_t = int(raw_t) if (t_exp and raw_t is not None) else resolve_default_timeout_s(bg_model, eff_think, files_or_diff=bool(files or getattr(args, "diff", False)), is_heavy_task=bg_tt in ("architecture", "blind-audit"), is_exec_task=bg_tt in ("content-draft", "design-canvas", "data-analysis"), tool_mode=raw_tool_mode)
        bg_kw: Dict[str, Any] = {
            "prompt": instr,
            "title": str(rt).strip() if (rt is not None and str(rt).strip()) else _auto_title_from_prompt(instr),
            "task_type": bg_tt,
            "model": bg_model,
            "thinking": eff_think,
            "mode": str(getattr(args, "mode", "auto")),
            "transport": str(getattr(args, "transport", "auto")),
            "project": getattr(args, "project", None),
            "files": files,
            "diff": bool(getattr(args, "diff", False)),
            "from_brain": getattr(args, "from_brain", None),
            "source": str(getattr(args, "source", None) or "cli_bg"),
            "bridge_root": str(root) if getattr(args, "bridge_root", None) else None,
            "synthetic": _effective_synthetic(bool(getattr(args, "synthetic", False))),
            "timeout_seconds": int(raw_t) if (t_exp and raw_t is not None) else None,
            "timeout": eff_t,
            "timeout_source": "explicit" if t_exp else "default",
            "timeout_explicit": t_exp,
            "model_explicit": m_exp,
            "thinking_explicit": th_exp,
            "reuse_existing": reuse_ex,
            "no_launch": bool(getattr(args, "no_launch", False) or reuse_ex or pol_nl),
            "preset": getattr(args, "preset", None),
            "compact": getattr(args, "compact", None),
            "account_url": getattr(args, "account_url", None) or getattr(args, "gem_url", None),
            "no_cache": bool(getattr(args, "no_cache", False)),
            "tool_mode": raw_tool_mode,
            "skill": raw_skill,
            **_extract_correlation_kwargs(args),
        }
        for ek in ("caller_kind", "agy_session_id", "root_session_hash", "artifact_content_sha256"):
            if (ev := getattr(args, ek, None)) is not None and str(ev).strip():
                bg_kw[ek] = str(ev).strip()
        return _call_supported(_mod("autopilot").spawn_background_job, **bg_kw)
    spec = {sk: getattr(args, ak, dflt) for sk, ak, dflt in _RUN_SPEC_KEYS}
    spec["thinking"] = eff_think
    if not getattr(args, "timeout_explicit", False):
        spec["timeout"] = resolve_default_timeout_s(spec.get("model"), spec.get("thinking"), files_or_diff=bool(files or spec.get("diff")), is_heavy_task=spec.get("task_type") in ("architecture", "blind-audit"), is_exec_task=spec.get("task_type") in ("content-draft", "design-canvas", "data-analysis"), tool_mode=str(spec.get("tool_mode") or ""))
    spec.update({"root": root, "remote": remote, "sync": sync, "explicit_remote": _has_explicit_remote(args), "files": files, "instructions": instr, "title": (str(rt).strip() if (rt is not None and str(rt).strip()) else _auto_title_from_prompt(_mod("redact_text")(instr)[0], max_len=48)), "gem_url": getattr(args, "account_url", None) or getattr(args, "gem_url", None), "reuse_existing": reuse_ex, "no_launch": bool(getattr(args, "no_launch", False) or reuse_ex or pol_nl), "active_port_file": Path(r).expanduser() if (r := getattr(args, "devtools_active_port_file", None)) else None, "sync_skipped_reason": skip_r, **_extract_correlation_kwargs(args)})
    return _execute_fast_run_spec(**spec)

def cmd_digest(args: argparse.Namespace) -> Dict[str, Any]:
    import hashlib
    root, remote, sync, skip_r = _bus_ctx(args)
    pr, proj, rels = _mod("pool_router"), (Path(args.project).expanduser().resolve() if getattr(args, "project", None) else Path.cwd().resolve()), (_flatten_csv(args.files) or [])
    is_excl = None
    with contextlib.suppress(BridgeError, ImportError, AttributeError):
        is_excl = _mod("is_excluded_rel_path")
    file_hashes: Dict[str, str] = {}
    safe_rels: List[str] = []
    for r in rels:
        rp = Path(r).expanduser()
        cand = rp if rp.is_absolute() else (proj / rp)
        try:
            res = resolve_path_safe(cand, [proj])
            rel_s = res.relative_to(proj).as_posix()
        except ValueError as exc:
            raise BridgeError(f"Digest file escapes project root ({proj}): {r}") from exc
        if callable(is_excl):
            excl, reason = is_excl(rel_s)
            if excl:
                raise BridgeError(f"Digest file blocked by security exclusion ({reason}): {rel_s}")
        if not res.is_file():
            raise BridgeError(f"Digest file not found: {rel_s}")
        file_hashes[rel_s] = hashlib.sha256(res.read_bytes()).hexdigest()
        safe_rels.append(rel_s)
    key = pr.compute_digest_key(file_hashes, schema_ver="v1")
    if not bool(getattr(args, "refresh", False)) and (hit := pr.read_file_digest(key, root=root)):
        return {"ok": True, "digest_cache_hit": True, **hit}
    dig_m = str(getattr(args, "model", None) or "4 Neon")
    dig_t = "High" if (getattr(args, "model", None) and "hydrogen" in dig_m.lower()) else "XHigh"
    raw_to = getattr(args, "timeout", None)
    has_exp_to = bool(getattr(args, "timeout_explicit", False)) or (not hasattr(args, "timeout_explicit") and raw_to not in (None, 180))
    dig_to = int(raw_to) if (has_exp_to and raw_to is not None) else resolve_default_timeout_s(dig_m, dig_t, files_or_diff=bool(safe_rels))
    rr = _execute_fast_run_spec(root=root, remote=remote, sync=sync, explicit_remote=_has_explicit_remote(args), async_sync=False, task_type="research", title="File Digest", instructions="Produce a concise <=2.5KB structural file digest (public symbols + line spans, invariants, cross-module calls, traps).", project=str(proj), files=safe_rels, model=dig_m, thinking=dig_t, timeout=dig_to, sync_skipped_reason=skip_r)
    md_p = pr.write_file_digest(key, str(rr.get("result_md") or ""), meta={"files": safe_rels, "schema_ver": "v1"}, root=root)
    return {"ok": True, "digest_cache_hit": False, "key": key, "digest_path": str(md_p) if md_p else None, "rel_path": f"04_SNAPSHOTS/digests/{key[:16]}.md", "content": rr.get("result_md") or ""}

def _fanout_specs(args: argparse.Namespace, specs: List[Dict[str, Any]]) -> Dict[str, Any]:
    import concurrent.futures
    root, remote, sync, skip_r = _bus_ctx(args)
    async_sync, pol_nl = bool((getattr(args, "async_sync", False) or sync) and sync), _effective_no_launch_from_policy()
    fan_reuse = bool(getattr(args, "reuse_existing", False) or getattr(args, "attach_existing", False) or pol_nl)
    fan_nl = bool(getattr(args, "no_launch", False) or fan_reuse or pol_nl)
    conc, started = max(1, min(8, int(getattr(args, "concurrency", 2) or 2))), time.monotonic()
    def _run_one(item: Dict[str, Any]) -> Dict[str, Any]:
        ir = bool(item.get("reuse_existing", False) or item.get("attach_existing", False) or fan_reuse)
        fan_m = str(item.get("model") or getattr(args, "model", None) or "4 Neon")
        fan_t = str(item.get("thinking") or getattr(args, "thinking", None) or ("High" if "hydrogen" in fan_m.lower() else "XHigh"))
        fan_tt = str(item.get("type") or "research")
        raw_arg_to = getattr(args, "timeout", None)
        has_exp_arg_to = bool(getattr(args, "timeout_explicit", False)) or (not hasattr(args, "timeout_explicit") and raw_arg_to not in (None, 180))
        if item.get("timeout") is not None:
            fan_to = int(item["timeout"])
        elif has_exp_arg_to and raw_arg_to is not None:
            fan_to = int(raw_arg_to)
        else:
            fan_to = resolve_default_timeout_s(fan_m, fan_t, files_or_diff=bool(item.get("files") or item.get("diff")), is_heavy_task=fan_tt in ("architecture", "blind-audit"), is_exec_task=fan_tt in ("content-draft", "design-canvas", "data-analysis"))
        return _execute_fast_run_spec(root=root, remote=remote, sync=sync, explicit_remote=_has_explicit_remote(args), async_sync=async_sync, task_type=fan_tt, title=str(item.get("title") or "Fanout Task"), instructions=str(item.get("instructions") or item.get("prompt") or ""), project=item.get("project"), files=item.get("files"), diff=bool(item.get("diff", False)), extra_context=item.get("extra_context"), max_snapshot_kb=int(item.get("max_snapshot_kb") or 512), model=fan_m, thinking=fan_t, mode=str(item.get("mode") or getattr(args, "mode", "auto")), transport=str(item.get("transport") or getattr(args, "transport", "auto")), writeback=str(item.get("writeback") or "dom"), sync_repo=item.get("sync_repo"), allow_dirty=bool(item.get("allow_dirty", False)), timeout=fan_to, reuse_existing=ir, no_launch=bool(item.get("no_launch", False) or ir or fan_nl), synthetic=bool(item.get("synthetic", getattr(args, "synthetic", False))), cold=bool(getattr(args, "cold", False)), pool_size=conc)
    results: List[Optional[Dict[str, Any]]] = [None] * len(specs)
    errors: List[Dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=conc) as pool:
        fmap = {pool.submit(_run_one, s): i for i, s in enumerate(specs)}
        for fut in concurrent.futures.as_completed(fmap):
            idx = fmap[fut]
            try:
                results[idx] = fut.result()
            except Exception as exc:
                errors.append({"index": idx, "title": specs[idx].get("title"), "error": str(exc)})
                results[idx] = {"status": "ERROR", "index": idx, "error": str(exc)}
    return _with_skip({"status": "OK" if not errors else "PARTIAL_ERROR", "command": "fanout", "total": len(specs), "succeeded": len(specs) - len(errors), "failed": len(errors), "concurrency": conc, "wall_s": round(max(0.0, time.monotonic() - started), 3), "synced": sync, "results": results, "errors": errors}, skip_r)

def cmd_fanout(args: argparse.Namespace) -> Dict[str, Any]:
    specs = json.loads(sys.stdin.read() if args.specs == "-" else Path(args.specs).expanduser().read_text(encoding="utf-8"))
    if not isinstance(specs, list) or not specs:
        raise BridgeError("--specs must resolve to a non-empty JSON list of task definitions")
    return _fanout_specs(args, specs)

def cmd_swarm_brief(args: argparse.Namespace) -> Dict[str, Any]:
    if getattr(args, "specs", None):
        return cmd_fanout(args)
    if not (fl := _flatten_csv(getattr(args, "files", None))):
        raise BridgeError("swarm-brief requires --files or --specs")
    proj = str(Path(args.project).expanduser().resolve()) if getattr(args, "project", None) else os.getcwd()
    pr = getattr(args, "prompt", None) or "Produce a concise <=2.5KB structural digest (symbols+lines, invariants, traps)."
    specs = [{"files": [f], "project": proj, "instructions": pr, **({"model": args.model} if getattr(args, "model", None) else {})} for f in fl]
    return _fanout_specs(argparse.Namespace(**vars(args)), specs)

def _mod_call(mod_name: str, err_name: str, fn: Any, prefix: str = "") -> Any:
    mod = _mod(mod_name)
    try:
        return fn(mod)
    except getattr(mod, err_name, BridgeError) as exc:
        raise BridgeError(f"{prefix}{exc}") from exc

def _outbox_write_sync(root: Path, remote: str, sync: bool, task_id: str, text: str) -> Tuple[Path, bytes, str]:
    import hashlib
    op = _bus_file(root, "02_OUTBOX", f"{task_id}.result.md")
    _atomic_write_text(op, text)
    _rclone_sync(sync, remote, mkdirs=("02_OUTBOX",), copies=((op, f"02_OUTBOX/{task_id}.result.md"),))
    enc = text.encode("utf-8")
    return op, enc, hashlib.sha256(enc).hexdigest()

def cmd_daemon(args: argparse.Namespace) -> Dict[str, Any]:
    wr, action, sock = _mod("web_relay"), args.action, getattr(args, "sock", None)
    def _run(rd: Any) -> Dict[str, Any]:
        acts = {"status": lambda: rd.daemon_status(sock), "start": lambda: rd.ensure_daemon_started(sock_path=sock, pool_size=getattr(args, "pool_size", None), idle_ttl_s=getattr(args, "idle_ttl", None), default_gemini_url=getattr(args, "gemini_url", None) or wr.DEFAULT_GEMINI_URL), "reset": lambda: rd.daemon_reset(sock_path=sock, tab_id=getattr(args, "tab_id", None), gemini_url=getattr(args, "gemini_url", None)), "stop": lambda: rd.daemon_stop(sock_path=sock, keep_tabs=bool(getattr(args, "keep_tabs", False)))}
        if action in acts:
            return acts[action]()
        raise BridgeError(f"Unsupported daemon action: {action}")
    return _mod_call("relay_daemon", "RelayDaemonError", _run)

def cmd_sync_worker(args: argparse.Namespace) -> Dict[str, Any]:
    root, remote, _, _ = _bus_ctx(args)
    if args.action == "status":
        qp = _sync_queue_path(root)
        return {"status": "OK", "command": "sync-worker", "queue_path": str(qp), "pending_jobs": len([ln for ln in qp.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]) if qp.is_file() else 0}
    res = _flush_sync_queue(root, remote)
    return {"status": "OK" if not res["errors"] else "PARTIAL_ERROR", "command": "sync-worker", **res}

def cmd_github_pull(args: argparse.Namespace) -> Dict[str, Any]:
    return _mod_call("github_mcp", "GitHubMCPError", lambda gh: {"status": "OK", "command": "github-pull", **gh.pull_github_writeback(project_dir=args.project or Path.cwd(), task_id=args.task_id, remote_name=getattr(args, "git_remote", None), fetch=not bool(getattr(args, "no_fetch", False)), checkout=bool(getattr(args, "checkout", False)))})

def cmd_handoff(args: argparse.Namespace) -> Dict[str, Any]:
    root = resolve_bridge_root(args.bridge_root)
    res = _mod_call("brain_handoff", "BrainHandoffError", lambda bh: bh.build_brain_handoff(args.from_brain, project_dir=getattr(args, "project", None), max_bytes=int(getattr(args, "max_kb", 16) or 16) * 1024, max_turns=int(getattr(args, "brain_turns", 6) or 6)), prefix="Brain handoff failed: ")
    written = None
    if out_arg := getattr(args, "out", None):
        _atomic_write_text(op := Path(out_arg).expanduser().resolve(), res["handoff_md"])
        written = str(op)
    _record_telemetry_event(root, event_type="handoff", task_id=f"handoff_{res['conversation_id'][:24]}", task_type="handoff", repo_name=Path(args.project).expanduser().resolve().name if getattr(args, "project", None) else "", channel="brain-handoff", web_model="", thinking_level="", raw_input_bytes=int(res["bytes"]), raw_input_tokens_est=_estimate_text_tokens(res["handoff_md"]), condensed_result_bytes=int(res["bytes"]), condensed_result_tokens_est=_estimate_text_tokens(res["handoff_md"]), latency_s=0.0, status="ok", synthetic=_effective_synthetic(bool(getattr(args, "synthetic", False))), note=f"turns={res['turns_included']}")
    return {"status": "OK", "command": "handoff", "written_path": written, **res}

def cmd_usage(args: argparse.Namespace) -> Union[Dict[str, Any], str]:
    ur = _mod("usage_report")
    bdir = Path(args.brain_dir).expanduser() if getattr(args, "brain_dir", None) else None
    rep = ur.build_usage_report(resolve_bridge_root(args.bridge_root), days=int(getattr(args, "days", 14)), today_only=bool(getattr(args, "today", False)), since_iso=getattr(args, "since", None), until_iso=getattr(args, "until", None), include_synthetic=bool(getattr(args, "include_synthetic", False)), model_filter=getattr(args, "model", None), channel_filter=getattr(args, "channel", None), task_type_filter=getattr(args, "task_type", None), include_uncollected=bool(getattr(args, "include_uncollected", False)), brain_dir=bdir, agy_source=str(getattr(args, "source", "all") or "all"))
    return rep if getattr(args, "json", False) else ur.render_usage_terminal(rep, show_cost=bool(getattr(args, "show_cost", False)))

def cmd_autopilot(args: argparse.Namespace) -> Dict[str, Any]:
    ap, action, br = _mod("autopilot"), getattr(args, "action", "status"), getattr(args, "bridge_root", None)
    acts = {"on": lambda: ap.autopilot_enable(mode=getattr(args, "mode", "advisory"), everyday=not bool(getattr(args, "no_everyday", False)), background_dispatch=not bool(getattr(args, "no_bg_dispatch", False)), warm_daemon=not bool(getattr(args, "no_warm", False)), bridge_root=br), "off": lambda: ap.autopilot_disable(stop_daemon=bool(getattr(args, "stop_daemon", False)), keep_mode=getattr(args, "keep_mode", None)), "status": lambda: ap.autopilot_status(bridge_root=br)}
    if action in acts:
        return acts[action]()
    raise BridgeError(f"Unsupported autopilot action: {action}")

def cmd_jobs(args: argparse.Namespace) -> Dict[str, Any]:
    ap, action = _mod("autopilot"), getattr(args, "action", "list")
    if action == "list":
        return {"ok": True, "count": len(jobs := ap.list_jobs(limit=int(getattr(args, "limit", 20)), status_filter=getattr(args, "status", None))), "jobs": jobs}
    if not (job_id := getattr(args, "job_id", None)):
        raise BridgeError(f"jobs {action} requires --job-id")
    if action == "status":
        if (job := ap.get_job(job_id, include_result=bool(getattr(args, "include_result", False)))) is None:
            raise BridgeError(f"Job not found: {job_id}")
        return {"ok": True, "job": job}
    if action in ("wait", "cancel"):
        return ap.wait_job(job_id, timeout_s=float(getattr(args, "timeout", 90.0))) if action == "wait" else ap.cancel_job(job_id)
    raise BridgeError(f"Unsupported jobs action: {action}")

_FALLBACK_PRESETS = ({"name": "wish-plan", "summary": "Wish-driven architecture and implementation plan"}, {"name": "wish-audit", "summary": "Adversarial P0-P2 audit with file:line proof"}, {"name": "wish-implement", "summary": "Bounded implementation with mechanical verification"}, {"name": "wish-debug", "summary": "Root-cause debugging with minimal patch"}, {"name": "wish-compress", "summary": "Dense technical compression without losing invariants"}, {"name": "wish-patch", "summary": "Zero-escape AGY_PATCH_V1 anchored patch output"})

def cmd_presets(args: argparse.Namespace) -> Dict[str, Any]:
    del args
    pp = _mod("prompt_presets")
    presets = list(pp.list_presets()) if (pp is not None and hasattr(pp, "list_presets")) else [dict(p) for p in _FALLBACK_PRESETS]
    return {"status": "OK", "command": "presets", "count": len(presets), "presets": presets}

def cmd_pools(args: argparse.Namespace) -> Dict[str, Any]:
    root, cfg, pr, wr = resolve_bridge_root(getattr(args, "bridge_root", None)), _read_user_guard_config_raw(), _mod("pool_router"), _mod("web_relay")
    llm_url = str(cfg.get("local_llm_url") or DEFAULT_LLM_URL)
    local_ok, local_info = pr.probe_local_llm_cached(llm_url, ttl_s=float(cfg.get("local_llm_health_ttl_s") or 30.0)) if (_is_local_llm_reachable.__module__ == __name__ and pr and hasattr(pr, "probe_local_llm_cached")) else ((ok := _is_local_llm_reachable(llm_url, timeout=0.5)), {"url": llm_url, "healthy": ok})
    web_accounts = pr.get_account_pool_status(root, cfg=cfg) if (pr and hasattr(pr, "get_account_pool_status")) else {"accounts": [{"account_index": i, "account_url": u} for i, u in _resolve_configured_account_urls(cfg)]}
    api_ok, api_info, hst = *(_check_http_api_pool_status(cfg)), {}
    if hasattr(wr, "get_browser_harness_status"):
        with contextlib.suppress(Exception):
            hst = wr.get_browser_harness_status(require_existing_daemon=False)
    return {"status": "OK", "command": "pools", "bridge_root": str(root), "local_llm": {"healthy": bool(local_ok), "url": llm_url, "detail": local_info}, "web_accounts": web_accounts, "http_api": {"available": bool(api_ok), **api_info}, "browser_harness": hst}

_ST, _SF, _N = {"action": "store_true", "default": False}, {"action": "store_true"}, {"default": None}
_CORR = ("--trigger-id", "--decision-id", "--session-hash", "--offload-id", "--attempt-id")
_REPO_DEFAULT = str(Path(__file__).resolve().parent)
_MODES, _PRESETS = ("auto", "ego-browser", "browser-harness", "cdp", "local-llm", "http-api", "bundle"), ("wish-plan", "wish-audit", "wish-implement", "wish-debug", "wish-compress", "wish-patch")
_SHARED_RELAY_OPTS = (("--mode", {"default": "auto", "choices": _MODES}), f"--cdp-url={DEFAULT_CDP_URL}", f"--llm-url={DEFAULT_LLM_URL}", f"--llm-model={DEFAULT_LLM_MODEL}", "--gem-url", "--account-url", ("--preset", {"default": None, "choices": _PRESETS}), ("--compact", {"dest": "compact", "action": "store_true", "default": None}), ("--no-compact", {"dest": "compact", "action": "store_false"}), "--full-stdout!", "--attach", "--tool-mode=[|create_image|deep_research|canvas]", "--skill", ("--timeout", {"type": int, "action": "track_explicit", "default": 180}), "--reuse-existing!", "--no-launch!", "--attach-existing!", f"--wait-allow:float={DEFAULT_WAIT_ALLOW_SECONDS}", "--devtools-active-port-file", f"--upload-timeout:float={DEFAULT_UPLOAD_TIMEOUT_SECONDS}", "--debug-upload!", "--writeback=dom[dom|github]", "--project", "--sync-repo", "--allow-dirty!", "--cold!", "--strict-warm-pool!", "--no-cache!", "--synthetic?")
_F_OPT = {"dest": "files", "action": "append", "nargs": "+", "default": None}

_CLI_SPECS = (
    ("init", "Initialize 7-folder bus locally and on Drive", ("--force?",)),
    ("status", "Inspect lease lock, manifest, and inbox/outbox", ()),
    ("unlock", "Force-reset LEASE.json to idle", ("--reason=manual_unlock",)),
    ("pack", "Sanitize context, acquire lease, write 01_INBOX + 06_GEM_SLOTS", (("--type", {"required": True, "choices": TASK_TYPES}), ("--title", {"required": True}), "--project", ("--files", _F_OPT), "--diff?", "--extra-context", "--from-brain", "--brain-max-kb:int=16", "--brain-turns:int=6", "--max-snapshot-kb:int=512", "--model=4 Neon", "--thinking=XHigh", ("--instructions", {"required": True}), "--force?", "--synthetic?", *_CORR)),
    ("relay", "Execute or export task via browser-harness, cdp, ego-browser, local-llm, http-api, or bundle", (("--task-id", {"required": True}), "--model", "--thinking", "--inline-small-attachment-fallback!", "--transport=compat[compat|auto|inline|bundle|github-mcp]", "--warm-pool!", *_SHARED_RELAY_OPTS)),
    *[(rn, "Single-process fast path: sanitize, relay via warm pool, archive, and release scoped lease", (("prompt", {"nargs": "?", "default": None}), ("--type", {"default": "research", "choices": TASK_TYPES}), "--title", ("-f", _F_OPT), ("--files", _F_OPT), "--diff?", "--extra-context", "--from-brain", "--brain-max-kb:int=16", "--brain-turns:int=6", "--max-snapshot-kb:int=512", ("--model", {"action": "track_explicit", "default": "4 Neon"}), ("--thinking", {"action": "track_explicit", "default": "XHigh"}), "--instructions", "--transport=auto[auto|inline|bundle|github-mcp]", "--git-remote", "--gem-slots!", "--async-sync!", "--pool-size:int", "--bg!", "--background!", "--preview!", "--prefer-local-llm!", "--no-uds!", "--source", "--caller-kind", *_SHARED_RELAY_OPTS, *_CORR)) for rn in ("run", "ask")],
    ("digest", "Compute or fetch Tier-2 structural file digest", (("files", {"nargs": "+"}), "--bg!", "--refresh!", "--project", "--model", ("--timeout", {"type": int, "action": "track_explicit", "default": 180}), "--no-uds!", "--json!")),
    ("swarm-brief", "Dispatch batch structural digests for swarm workers", (("-f", _F_OPT), ("--files", _F_OPT), "--specs", "--prompt", "--model", "--preset", "--project", ("--timeout", {"type": int, "action": "track_explicit", "default": 180}), "--no-uds!", "--json!")),
    ("fanout", "Execute parallel batch of task specs across warm pool tabs with scoped task leases", (("--specs", {"required": True}), "--concurrency:int=2", "--model=4 Neon", "--thinking=XHigh", "--mode=auto[auto|ego-browser|browser-harness|cdp|local-llm|http-api]", "--transport=auto[auto|inline|bundle|github-mcp]", ("--timeout", {"type": int, "action": "track_explicit", "default": 180}), "--reuse-existing!", "--no-launch!", "--attach-existing!", "--async-sync!", "--cold!", "--synthetic?")),
    ("daemon", "Manage persistent Warm Ego Lite Tab Pool daemon", ("action[start|status|stop|reset]", "--sock", "--pool-size:int", "--idle-ttl:float", "--gemini-url", "--tab-id", "--keep-tabs!")),
    ("sync-worker", "Inspect or flush asynchronous Drive sync_queue.jsonl", ("action[run-once|status]",)),
    ("github-pull", "Fetch and inspect an isolated agy-bridge/<taskId> GitHub MCP writeback branch", (("--task-id", {"required": True}), "--project", "--git-remote", "--no-fetch!", "--checkout!")),
    ("handoff", "Generate a sanitized <=24 KiB HANDOFF.md packet from an Antigravity brain session", ("--from-brain=latest", "--project", "--max-kb:int=16", "--brain-turns:int=6", "--out", "--synthetic!")),
    ("usage", "Query bridge invocation counts, token consumption, AGY savings, and auto-trigger funnel (`bridge-usage`)", ("--days:int=14", "--today!", "--since", "--until", "--show-cost!", "--include-synthetic!", "--include-uncollected!", "--model", "--channel", "--task-type", "--source=all[all|app|cli]", "--brain-dir", "--json!")),
    ("autopilot", "Toggle persistent background auto-offload autopilot (on | off | status)", ("action[on|off|status]", "--mode=advisory[advisory|hybrid|enforce|shadow]", "--no-everyday!", "--no-bg-dispatch!", "--no-warm!", "--stop-daemon!", "--keep-mode=None[off|shadow|advisory]")),
    ("jobs", "Inspect, wait for, or cancel background autopilot bridge jobs", ("action[list|status|wait|cancel]", "--job-id", "--status=None[queued|running|done|error|cancelled]", "--limit:int=20", "--timeout:float=90.0", "--include-result!")),
    ("submit", "Atomically write external result to 02_OUTBOX", (("--task-id", {"required": True}), "--file", "--clipboard!", "--synthetic?")),
    ("pull-doc", "Pull Web Gemini Export-to-Docs Google Doc as Markdown", (("--task-id", {"required": True}), "--doc-name", "--latest!", "--search-root", "--collect!", "--allow-unmatched-header!", "--synthetic?")),
    ("collect", "Verify result, archive task, update MANIFEST, release lease", (("--task-id", {"required": True}), "--min-chars:int=1", "--synthetic?", *_CORR)),
    ("stats", "Print offloaded task & token savings summary", ()),
    ("browser", "Inspect, connect to existing Chrome, or manage isolated Chrome CDP browser", ("action[start|status|connect|stop]", f"--port:int={DEFAULT_CDP_PORT}", "--headless!", "--profile-dir", f"--url={DEFAULT_GEMINI_APP_URL}", "--cdp-url", f"--wait-allow:float={DEFAULT_WAIT_ALLOW_SECONDS}", "--devtools-active-port-file")),
    ("watch", "Poll 02_OUTBOX and auto-collect completed results", ("--once!", "--interval:int=60", "--min-chars:int=1", "--max-cycles:int=0", "--synthetic?")),
    ("analytics", "Inspect telemetry, Before/After baseline, and X drafts", ("--days:int=14", "--since", "--until", "--complete-days-only!", "--show-cost!", "--format=json[json|md|html|x-thread|all]", "--refresh!", "--include-synthetic!", "--init-baseline!", "--force!", "--html-out")),
    ("mount", "Mount Drive bus via rclone mount --daemon", ("--dir",)),
    ("umount", "Unmount Drive bus", ("--dir",)),
    ("presets", "List Poteto-Mode wish-driven prompt presets", ("--json!",)),
    ("pools", "Inspect multi-pool readiness (local-llm, web accounts, http-api)", ("--json!",)),
    ("upgrade", "Zero-restart staged upgrade of repo, runtime epoch, and MCP worker", ("--dry-run!", "--skip-pull!", "--json!")),
    ("patch-apply", "Apply an AGY_PATCH_V1 anchored patch deterministically", (("patch_file", {}), "--repo=.", "--base", "--dry-run!", "--verify", "--verify-timeout:float=None", "--no-rollback!", "--no-compact-verify!", "--json!")),
    ("factory", "Run parallel patch factory and verification into refs/bridge/verified/<id>", (("--spec", {"required": True}), "--repo=.", "--dry-run!", "--json!")),
    ("land", "Merge verified refs/bridge/verified/<id> commits into clean repo", (("task_ids", {"nargs": "+"}), "--repo=.", "--verify-cmd", "--dry-run!", "--json!")),
    ("lint", "Run structural invariant checks (prose budgets, shim cap, hygiene, imports, schemas, version lockstep)", (f"--repo={_REPO_DEFAULT}", "--skip-version-lockstep!", "--json!")),
    ("gc", "Losslessly gzip aged 03_ARCHIVE files and optionally compact repeated advisory telemetry", ("--archive-days:float=7.0", "--compact-telemetry!", "--dry-run!", "--json!")),
    ("eval-context", "Run Poteto 4-step context inventory, leak audit, and blinded ablation", (f"--repo={_REPO_DEFAULT}", "--replicates:int=3", "--prune-delta:float=2.0", "--baseline-ref=HEAD~1", "--seed:int=42", "--out-md", "--out-json", "--json!")),
    ("sidecar", "Manage out-of-band Swarm Sidecar co-processor (start | stop | status | once | watch-swarm)", (("action", {"nargs": "?", "default": "status", "choices": ("start", "stop", "status", "once", "watch-swarm")}), "--foreground!", "--interval:float", "--timeout:float", "--dry-run!", "--board", "--poll-interval:float", "--max-chars:int", "--json!")),
    ("collab", "agy-bridge collab {start,report,finish,list,render,wt} (SQLite WAL sessions & .worktrees)", (("cli_args", {"nargs": "REMAINDER", "default": []}),)),
    ("scheduled", "agy-bridge scheduled {init,allow,import,record-skip,digest} (validated 05_SCHEDULED cloud results & quarantine)", (("cli_args", {"nargs": "REMAINDER", "default": []}),)),
    ("intel", "agy-bridge intel {sync,list,review,promote} (proactive external research & paper intel bus)", (("cli_args", {"nargs": "REMAINDER", "default": []}),)),
    ("gemini-app", "agy-bridge gemini-app {check,status,pool-status,snapshot-preview,run,followup,prepare-pool,pool-free} (optional macOS Gemini.app Task Mode adapter)", (("cli_args", {"nargs": "REMAINDER", "default": []}),)),
)

def _parse_opt(spec: Any, track_cls: Any = None) -> Tuple[str, Dict[str, Any]]:
    if not isinstance(spec, str):
        nm, kw = spec
        if kw.get("action") == "track_explicit" and track_cls is not None:
            kw = {**kw, "action": track_cls}
        elif kw.get("nargs") == "REMAINDER":
            import argparse
            kw = {**kw, "nargs": argparse.REMAINDER}
        return nm, kw
    if spec.endswith(("!", "?")):
        return spec[:-1], (_ST if spec.endswith("!") else _SF)
    choices: Any = None
    if spec.endswith("]") and "[" in spec:
        spec, _, raw_c = spec[:-1].partition("[")
        choices = tuple(raw_c.split("|"))
    flag, eq, dv = spec.partition("=")
    name, _, ty_s = flag.partition(":")
    ty = {"int": int, "float": float}.get(ty_s)
    kw_out: Dict[str, Any] = {}
    if ty:
        kw_out["type"] = ty
    if name.startswith("-"):
        kw_out["default"] = None if (eq and dv == "None") else (ty(dv) if (ty and eq) else (dv if eq else None))
    if choices is not None:
        kw_out["choices"] = choices
    return name, kw_out

def build_parser() -> Any:
    import argparse
    class _TrackExplicitAction(argparse.Action):
        def __call__(self, parser: Any, ns: Any, values: Any, option_string: Any = None) -> None:
            del parser, option_string
            setattr(ns, self.dest, values)
            setattr(ns, f"{self.dest}_explicit", True)
    root_common, common = argparse.ArgumentParser(add_help=False), argparse.ArgumentParser(add_help=False)
    for p, dflt in ((root_common, None), (common, argparse.SUPPRESS)):
        p.add_argument("--bridge-root", default=dflt, help="Override local bridge directory")
        p.add_argument("--remote", default=dflt, help="Override rclone remote (default: gdrive:AGY_GEMINI_BRIDGE)")
        p.add_argument("--no-sync", action="store_true", default=False if dflt is None else dflt, help="Disable rclone Drive sync (offline mode)")
    parser = argparse.ArgumentParser(prog="agy-bridge", description="Cross-platform (macOS/Linux) AGY <-> Gemini relay & token-reduction bridge", parents=[root_common])
    sub = parser.add_subparsers(dest="subcommand", required=True)
    for name, hlp, arg_defs in _CLI_SPECS:
        sp = sub.add_parser(name, parents=[common], help=hlp)
        for s in arg_defs:
            nm, kw = _parse_opt(s, _TrackExplicitAction)
            sp.add_argument(nm, **kw)
    _mod("guard_ops").register_guard_subparser(sub, parents=[common])
    (dx := _mod("dx_ops")) and hasattr(dx, "register_dx_subparsers") and dx.register_dx_subparsers(sub, [common])
    return parser

def _dispatch_lazy_cmd(module_name: str, func_name: str, args: argparse.Namespace) -> Any:
    try:
        mod = importlib.import_module(module_name)
    except ImportError as exc:
        raise BridgeError(f"{module_name} module is not available: {exc}") from exc
    if (fn := getattr(mod, func_name, None)) is None:
        raise BridgeError(f"{module_name}.{func_name} is not available")
    try:
        return fn(args)
    except BridgeError:
        raise
    except Exception as exc:
        raise BridgeError(str(exc)) from exc

cmd_upgrade = functools.partial(_dispatch_lazy_cmd, "upgrade_ops", "cmd_upgrade")

def cmd_patch_apply(args: argparse.Namespace) -> int:
    try:
        mod = importlib.import_module("patch_applier")
    except ImportError as exc:
        raise BridgeError(f"patch_applier module is not available: {exc}") from exc
    raw_cmd = getattr(mod, "cmd_patch_apply", None)
    has_apply = callable(getattr(mod, "parse_patch_v1", None)) and callable(getattr(mod, "apply_patch_v1", None))
    if not has_apply or (callable(raw_cmd) and (getattr(raw_cmd, "__module__", None) != "patch_applier" or hasattr(raw_cmd, "assert_called"))):
        if not callable(raw_cmd):
            raise BridgeError("patch_applier.cmd_patch_apply is not available")
        try:
            return int(raw_cmd(args))
        except BridgeError:
            raise
        except Exception as exc:
            raise BridgeError(str(exc)) from exc
    p_arg = getattr(args, "patch_file", None) or getattr(args, "patch", None) or "-"
    r_arg = getattr(args, "repo", None) or getattr(args, "project", None) or "."
    js = bool(getattr(args, "json", False))
    patch_err = getattr(mod, "PatchError", RuntimeError)
    try:
        raw_text = sys.stdin.read() if p_arg == "-" else Path(p_arg).read_text(encoding="utf-8")
        env = mod.parse_patch_v1(raw_text)
        kw: Dict[str, Any] = {
            "base_commit": getattr(args, "base", None),
            "dry_run": bool(getattr(args, "dry_run", False)),
        }
        apply_fn = mod.apply_patch_v1
        import inspect
        target_fn = getattr(apply_fn, "side_effect", None)
        sig_fn = target_fn if callable(target_fn) else apply_fn
        params: Dict[str, Any] = {}
        has_varkw = True
        with contextlib.suppress(TypeError, ValueError):
            sig = inspect.signature(sig_fn)
            params = dict(sig.parameters)
            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        verify_val = getattr(args, "verify", None)
        if verify_val is not None:
            if "verify_cmd" in params and "verify" not in params:
                kw["verify_cmd"] = verify_val
            elif has_varkw or "verify" in params:
                kw["verify"] = verify_val
        vt_val = getattr(args, "verify_timeout", None)
        if vt_val is not None:
            if "verify_timeout_s" in params and "verify_timeout" not in params:
                kw["verify_timeout_s"] = float(vt_val)
            elif has_varkw or "verify_timeout" in params:
                kw["verify_timeout"] = float(vt_val)
        if bool(getattr(args, "no_rollback", False)):
            if "rollback_on_fail" in params:
                kw["rollback_on_fail"] = False
            elif "rollback" in params:
                kw["rollback"] = False
            elif has_varkw or "no_rollback" in params:
                kw["no_rollback"] = True
        if bool(getattr(args, "no_compact_verify", False)):
            if "compact_verify" in params:
                kw["compact_verify"] = False
            elif has_varkw or "no_compact_verify" in params:
                kw["no_compact_verify"] = True
        res = apply_fn(env, Path(r_arg).resolve(), **kw)
    except (OSError, patch_err) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2) if js else f"patch-apply failed: {exc}", file=sys.stdout if js else sys.stderr)
        return 1
    ok = bool(res.get("ok", True)) if isinstance(res, dict) else True
    if js:
        print(json.dumps(res, indent=2))
    elif isinstance(res, dict):
        if ok:
            print(f"Applied {len(res.get('applied_files') or ())} file(s) (net_loc={res.get('net_loc', 0)}, dry_run={res.get('dry_run', False)})")
        else:
            print(f"patch-apply failed: {res.get('error') or res.get('verify_error') or 'verification failed'}", file=sys.stderr)
    return 0 if ok else 1
cmd_factory = functools.partial(_dispatch_lazy_cmd, "patch_factory", "cmd_factory")
cmd_land = functools.partial(_dispatch_lazy_cmd, "patch_factory", "cmd_land")
cmd_lint = functools.partial(_dispatch_lazy_cmd, "bridge_lint", "cmd_lint")
cmd_eval_context = functools.partial(_dispatch_lazy_cmd, "eval_context_ablation", "cmd_eval_context")
cmd_dx = functools.partial(_dispatch_lazy_cmd, "dx_ops", "dispatch_dx_args")
cmd_gc = lambda args: gc_bridge_storage(resolve_bridge_root(getattr(args, "bridge_root", None)), archive_days=float(getattr(args, "archive_days", 7.0)), compact_telemetry=bool(getattr(args, "compact_telemetry", False)), dry_run=bool(getattr(args, "dry_run", False)))

def _call_module_cli_main(module_name: str, sub_argv: Sequence[str]) -> int:
    try:
        mod = importlib.import_module(module_name)
    except ImportError as exc:
        raise BridgeError(f"{module_name} module is not available: {exc}") from exc
    if not callable(fn := getattr(mod, "cli_main", None)):
        raise BridgeError(f"{module_name}.cli_main is not available")
    try:
        rc = fn(list(sub_argv))
        return 0 if rc is None else int(rc)
    except BridgeError:
        raise
    except Exception as exc:
        raise BridgeError(str(exc)) from exc

def cmd_sidecar(args: argparse.Namespace) -> int:
    sub_argv: List[str] = [str(getattr(args, "action", None) or "status")]
    if (br := getattr(args, "bridge_root", None)) is not None and str(br).strip():
        sub_argv.extend(["--bridge-root", str(br)])
    if getattr(args, "foreground", False):
        sub_argv.append("--foreground")
    if (iv := getattr(args, "interval", None)) is not None:
        sub_argv.extend(["--interval", str(iv)])
    if (to := getattr(args, "timeout", None)) is not None:
        sub_argv.extend(["--timeout", str(to)])
    if getattr(args, "dry_run", False):
        sub_argv.append("--dry-run")
    if (bd := getattr(args, "board", None)) is not None and str(bd).strip():
        sub_argv.extend(["--board", str(bd)])
    if (pi := getattr(args, "poll_interval", None)) is not None:
        sub_argv.extend(["--poll-interval", str(pi)])
    if (mc := getattr(args, "max_chars", None)) is not None:
        sub_argv.extend(["--max-chars", str(mc)])
    if getattr(args, "json", False):
        sub_argv.append("--json")
    return _call_module_cli_main("swarm_sidecar", sub_argv)

def cmd_collab(args: argparse.Namespace) -> int:
    return _call_module_cli_main("collab_sessions", getattr(args, "cli_args", None) or ())

def cmd_scheduled(args: argparse.Namespace) -> int:
    sub_argv = list(getattr(args, "cli_args", None) or ())
    has_br = any(a == "--bridge-root" or a.startswith("--bridge-root=") for a in sub_argv)
    if (br := getattr(args, "bridge_root", None)) is not None and str(br).strip() and not has_br:
        sub_argv = ["--bridge-root", str(br), *sub_argv]
    return _call_module_cli_main("agent_guard", sub_argv)

def cmd_intel(args: argparse.Namespace) -> int:
    sub_argv = list(getattr(args, "cli_args", None) or ())
    has_br = any(a == "--bridge-root" or a.startswith("--bridge-root=") for a in sub_argv)
    if (br := getattr(args, "bridge_root", None)) is not None and str(br).strip() and not has_br:
        sub_argv = ["--bridge-root", str(br), *sub_argv]
    return _call_module_cli_main("intel_bus", sub_argv)

def cmd_gemini_app(args: argparse.Namespace) -> int:
    sub_argv = list(getattr(args, "cli_args", None) or ())
    has_br = any(a == "--bridge-root" or a.startswith("--bridge-root=") for a in sub_argv)
    if (br := getattr(args, "bridge_root", None)) is not None and str(br).strip() and not has_br:
        sub_argv = ["--bridge-root", str(br), *sub_argv]
    return _call_module_cli_main("gemini_app_backend", sub_argv)

def _flatten_csv(raw: Optional[Sequence[Any]]) -> Optional[List[str]]:
    if not raw:
        return None
    return [x.strip() for g in raw for it in (g if isinstance(g, (list, tuple)) else (g,)) for x in str(it).split(",") if x.strip()]

def _flatten_files_arg(raw_files: Optional[Sequence[Any]]) -> Optional[List[str]]:
    if not raw_files:
        return None
    return [str(x) for g in raw_files for x in (g if isinstance(g, (list, tuple)) else (g,))]

def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if getattr(args, "subcommand", None) in ("pack", "run", "ask"):
        args.files = _flatten_files_arg(getattr(args, "files", None))
    fn = {"ask": cmd_run, "setup": cmd_dx, "doctor": cmd_dx}.get(args.subcommand) or globals()[f"cmd_{args.subcommand.replace('-', '_')}"]
    try:
        res = fn(args)
        if isinstance(res, int) and not isinstance(res, bool):
            return int(res)
        txt = res if isinstance(res, str) else (res["human_summary"] if isinstance(res, dict) and isinstance(res.get("human_summary"), str) and res["human_summary"].strip() and not getattr(args, "json", False) else json.dumps(res, indent=2, ensure_ascii=False))
        print(txt, end="" if txt.endswith("\n") else "\n")
        return 0
    except BridgeError as exc:
        print(json.dumps({"status": "ERROR", "error": str(exc)}, indent=2, ensure_ascii=False), file=sys.stderr)
        return 1

if __name__ == "__main__":
    sys.exit(main())
