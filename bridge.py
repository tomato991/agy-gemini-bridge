#!/usr/bin/env python3
"""Cross-platform (macOS/Linux) AGY <-> Gemini relay & token-reduction bridge.

Implements the 7-folder Google Drive relay bus:
  00_STATE/{PROTOCOL.md,LEASE.json,MANIFEST.json}
  01_INBOX/<taskId>.md
  02_OUTBOX/<taskId>.result.md
  03_ARCHIVE/<taskId>/
  04_SNAPSHOTS/<repo>/
  05_SCHEDULED/SCHEDULED_TEMPLATES.md
  06_GEM_SLOTS/{01_PROTOCOL.txt,...,05_CONTEXT_EXTRA.txt}
"""

from __future__ import annotations

import argparse
import contextlib
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple, Union

_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

from _bridge_util import (  # noqa: E402
    _atomic_write_json,
    _atomic_write_text,
    _loopback_opener,
    _playwright_available,
    _utc_now_iso,
    fcntl,
    gc_bridge_storage,
    load_guard_config_file,
    resolve_bridge_root as _util_resolve_bridge_root,
    uuid4_hex,
    validate_task_id as _util_validate_task_id,
)

_LAZY_MODS = frozenset({
    "autopilot", "brain_handoff", "dx_ops", "github_mcp", "guard_ops",
    "pool_router", "prompt_presets", "relay_daemon", "usage_report", "web_relay",
})
_LAZY_SAN = frozenset({
    "build_clean_snapshot", "compact_tool_stdout", "is_binary_bytes",
    "is_excluded_rel_path", "parse_file_specs", "redact_text",
})
_OPTIONAL_MODS = frozenset({"pool_router", "prompt_presets", "dx_ops"})

def __getattr__(name: str) -> Any:
    if name in _LAZY_SAN:
        val = getattr(importlib.import_module("sanitizer"), name)
        globals()[name] = val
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

def _mod(name: str) -> Any:
    g = globals()
    return g[name] if name in g else __getattr__(name)

BRIDGE_VERSION = "3.2.0"

SNAPSHOT_EXCLUDED_DIRS = frozenset({
    ".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    "node_modules", ".venv", "venv", "build", "dist", "bridge_work", "telemetry",
})
SNAPSHOT_EXCLUDED_FILE_NAMES = frozenset({"relay.log", "relay.start.lock"})
SNAPSHOT_EXCLUDED_FILE_GLOBS = ("*.bak", "*.bak*", "*.pyc", "*.pyo")

DEFAULT_BRIDGE_ROOT = Path("~/.local/share/agy-gemini-bridge/bridge_work")
DEFAULT_MOUNT_DIR = Path("~/.local/share/agy-gemini-bridge/mnt")
DEFAULT_REMOTE = "gdrive:AGY_GEMINI_BRIDGE"
DEFAULT_CDP_PORT = 9222
DEFAULT_CDP_URL = "http://127.0.0.1:9222"
DEFAULT_LLM_URL = "http://127.0.0.1:11435/v1/chat/completions"
DEFAULT_LLM_MODEL = "Qwen3.5-4B-RLVR-v3.2.2-Soup-Q4_K_M"
DEFAULT_GEMINI_APP_URL = "https://gemini.google.com/app"
DEFAULT_WAIT_ALLOW_SECONDS = 60.0
MIN_WAIT_ALLOW_SECONDS = 1.0
MAX_WAIT_ALLOW_SECONDS = 300.0
DEFAULT_UPLOAD_TIMEOUT_SECONDS = 30.0
MIN_UPLOAD_TIMEOUT_SECONDS = 5.0
MAX_UPLOAD_TIMEOUT_SECONDS = 180.0
MAX_INLINE_FALLBACK_BYTES = 32768
DEFAULT_INLINE_TRANSPORT_BYTES = int(os.environ.get("AGY_BRIDGE_INLINE_BYTES", "49152") or 49152)
INLINE_PASTE_MAX_UTF16_CHARS = 85000
INLINE_PASTE_MAX_UTF8_BYTES = 96 * 1024
DEFAULT_HYBRID_SMALL_FILE_BYTES = 16384
MAX_LOCAL_LLM_PROMPT_CHARS = 10000
GOOGLE_DOC_MIME = "application/vnd.google-apps.document"
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_HOST_ABS_PATH_RE = re.compile(
    r"(?:(?:/home|/Users|/tmp|/var|/opt|/etc|/root|/public)/[^\s`'\")\]>}]+|[A-Za-z]:\\[^\s`'\")\]>}]+)"
)
_LOCK_STATE = threading.local()

TASK_TYPES = (
    "research", "architecture", "blind-audit", "data-analysis",
    "design-canvas", "content-draft", "scheduled-digest",
)
BUS_DIRS = (
    "00_STATE", "01_INBOX", "02_OUTBOX", "03_ARCHIVE",
    "04_SNAPSHOTS", "05_SCHEDULED", "06_GEM_SLOTS",
)
GEM_DYNAMIC_SLOT_FILES = (
    "02_ACTIVE_TASK.txt", "03_CODE_SNAPSHOT.txt",
    "04_LATEST_DIFF.txt", "05_CONTEXT_EXTRA.txt",
)
GEM_SLOT_FILES = ("01_PROTOCOL.txt",) + GEM_DYNAMIC_SLOT_FILES
GEM_IDLE_PLACEHOLDERS = {
    "02_ACTIVE_TASK.txt": "(idle - no active task packed; run `agy-bridge pack`)\n",
    "03_CODE_SNAPSHOT.txt": "(idle - no active code snapshot packed)\n",
    "04_LATEST_DIFF.txt": "(no diff requested)\n",
    "05_CONTEXT_EXTRA.txt": "(idle - no extra context attached)\n",
}

PROTOCOL_MD = """# AGY <-> Gemini Bridge Protocol (v3.2.0)

This directory is the shared 7-folder relay bus between local Antigravity (AGY)
and Gemini web / Gem / local sentinel execution pools.

## Folder Layout
- `00_STATE/PROTOCOL.md`: Read-only protocol contract.
- `00_STATE/LEASE.json`: Single-writer lease lock (`idle` | `agy` | `gemini`).
- `00_STATE/MANIFEST.json`: Task ledger and cumulative AGY token savings.
- `01_INBOX/<taskId>.md`: Self-contained task prompt written by AGY (Gemini read-only).
- `02_OUTBOX/<taskId>.result.md`: Result written atomically (`.tmp` -> rename) by relay / `pull-doc` / `submit`.
- `03_ARCHIVE/<taskId>/`: Completed inbox/outbox pairs archived by `agy-bridge collect`.
- `04_SNAPSHOTS/<repo>/`: Sanitized source snapshots and `LATEST_DIFF.patch` (secrets redacted, binaries/env/git excluded).
- `05_SCHEDULED/SCHEDULED_TEMPLATES.md`: Cloud Scheduled Actions prompts for `gemini.google.com/scheduled`.
- `06_GEM_SLOTS/`: 5 fixed-filename `.txt` slots dynamically bound to Web Gemini Gems (in-place `rclone copyto` preserves Drive File IDs):
  - `01_PROTOCOL.txt`: Read-only copy of this protocol contract.
  - `02_ACTIVE_TASK.txt`: Active task prompt overwritten in-place on each `pack`.
  - `03_CODE_SNAPSHOT.txt`: Sanitized repository snapshot text overwritten in-place on each `pack`.
  - `04_LATEST_DIFF.txt`: `LATEST_DIFF.patch` or `(no diff requested)`.
  - `05_CONTEXT_EXTRA.txt`: Extra context from `--extra-context` or idle notice.

## Web Gemini Read/Write Asymmetry & Single-Writer Lease Rules
1. **Read**: Gems bound to `06_GEM_SLOTS/*` (or `@Google Drive` reading `01_INBOX/<taskId>.md` and `04_SNAPSHOTS/`) see in-place updates automatically with zero re-uploading.
2. **Write**: Web Gemini CANNOT write arbitrary `.md`/`.py`/`.json` files into Drive folders via prompt. Begin your response with `# Result: <taskId>` so the user can either:
   - Click **Export to Docs** (or Canvas export) and pull via `agy-bridge pull-doc --task-id <taskId> --latest --collect`, OR
   - Copy the Markdown output and run `agy-bridge submit --task-id <taskId> --clipboard`.
3. **Lease Lifecycle**: AGY packs a task (`agy-bridge pack`), updates `06_GEM_SLOTS/*`, and hands `LEASE.json` to `gemini`. AGY runs `agy-bridge collect --task-id <taskId>` (or `pull-doc --collect`) to archive into `03_ARCHIVE/<taskId>/`, update `MANIFEST.json`, and reset `LEASE.json` to `idle`.
4. **Security**: Never upload `.env`, private keys, ADC JSON, rclone configs, or raw tokens.
"""

SCHEDULED_TEMPLATES_MD = """# Gemini Scheduled Actions Templates (`gemini.google.com/scheduled`)

Copy any template below into https://gemini.google.com/scheduled to run recurring
research and audit digests on the Gemini quota pool (0 AGY CLI tokens).
After a scheduled run completes, save or submit its output via `agy-bridge submit --task-id <id> --file -`.

---

## Template 1: Daily AI / LLM Research & Release Digest
- **Recommended Schedule**: Daily 08:30 local time
- **Prompt**:
```text
Act as a principal ML systems researcher. Produce a concise, signal-only daily digest
covering the past 24 hours of major developments in:
1. Open-weights LLM releases, post-training (RLVR/GRPO/DPO), and quantization (GGUF/AWQ/FP8).
2. Local inference engines (llama.cpp, vLLM, SGLang, MLC) and speculative decoding / KV-cache optimization.
3. Coding agent toolchains, MCP protocols, and deterministic verification harnesses.

Constraints:
- Bullet points with concrete version numbers, parameter sizes, benchmark deltas, and primary source names.
- Omit marketing fluff and unverified rumors.
- End with "Actionable Takeaways for Local 4B-14B Stack" (max 5 bullets).
```

---

## Template 2: Repository & Architecture Audit Digest
- **Recommended Schedule**: Weekly Monday 09:00 local time (or after syncing `04_SNAPSHOTS/`)
- **Prompt**:
```text
Read the latest sanitized repository snapshot and `LATEST_DIFF.patch` under
`AGY_GEMINI_BRIDGE/04_SNAPSHOTS/`. Perform a blind architectural & reliability audit:
1. Identify boundary-condition bugs, race conditions, resource leaks, or silent failure paths.
2. Check interface contracts, error propagation, and timeout/retry behavior across modules.
3. Flag any residual credential exposure patterns or missing regression tests.

Output format:
- Severity-ranked findings (`P0` critical, `P1` high, `P2` medium) with exact file paths and symbol names.
- Concrete minimal patch plan per finding.
- Verification test cases AGY should run locally.
```

---

## Template 3: CI / Benchmark & Performance Radar
- **Recommended Schedule**: Daily 18:00 local time
- **Prompt**:
```text
Review the latest CI logs, test summaries, and benchmark JSON/Markdown reports provided
in `AGY_GEMINI_BRIDGE/01_INBOX/` or pasted below. Produce an engineering health radar:
1. Regressions: latency, throughput (tok/s), memory/VRAM delta, or accuracy drops vs baseline.
2. Flaky or slow test hotspots and root-cause hypotheses.
3. Top 3 highest-leverage optimizations ranked by expected speedup vs implementation risk.

Keep all metrics exact as reported; mark any missing baseline fields as UNKNOWN rather than estimating.
```
"""

class BridgeError(RuntimeError):
    """Domain error raised by agy-bridge operations."""

class BridgeUploadError(BridgeError):
    """Attachment upload failure raised before prompt submission."""

class BridgeTimeoutError(BridgeError):
    """Timeout failure optionally carrying partial generated Markdown and chat_url."""

    def __init__(
        self,
        message: str,
        *,
        partial_md: str = "",
        partial_chars: Optional[int] = None,
        chat_url: str = "",
        timeout_s: Optional[int] = None,
        task_id: str = "",
    ) -> None:
        super().__init__(message)
        self.partial_md = str(partial_md or "")
        self.partial_chars = int(partial_chars) if partial_chars is not None else len(self.partial_md)
        self.chat_url = str(chat_url or "")
        self.timeout_s = int(timeout_s) if timeout_s is not None else None
        self.task_id = str(task_id or "")

def _normalize_browser_policy(raw: Any) -> str:
    val = str(raw or "").strip().lower().replace("_", "-")
    if val in ("existing-only", "reuse-existing", "no-launch", "reuse", "no-surprise"):
        return "existing-only"
    if val in ("existing-first", "auto", ""):
        return "existing-first"
    return "warm-pool" if val in ("warm-pool", "warm") else val

def _effective_no_launch_from_policy() -> bool:
    if os.environ.get("AGY_BRIDGE_NO_LAUNCH", "").strip().lower() in ("1", "true", "yes", "on"):
        return True
    env_policy = os.environ.get("AGY_BRIDGE_BROWSER_POLICY", "").strip()
    if env_policy:
        return _normalize_browser_policy(env_policy) == "existing-only"
    cfg = load_guard_config_file()
    return _normalize_browser_policy(cfg.get("browser_policy")) == "existing-only" if cfg else False

def _read_json(path: Path, default: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if not path.is_file():
        return dict(default) if default is not None else {}
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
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
        target.resolve().relative_to(base.resolve())
    except ValueError as exc:
        raise BridgeError(f"Path {target} escapes bridge directory {base}") from exc
    return target

@contextlib.contextmanager
def _bridge_state_lock(root: Path) -> Iterator[None]:
    """Acquire exclusive advisory fcntl.flock on 00_STATE/.bridge.lock (reentrant per thread)."""
    state_dir = root / "00_STATE"
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = (state_dir / ".bridge.lock").resolve()
    active: Optional[Dict[Path, int]] = getattr(_LOCK_STATE, "active_locks", None)
    if active is None:
        active = {}
        _LOCK_STATE.active_locks = active
    depth = active.get(lock_path, 0)
    if depth > 0:
        active[lock_path] = depth + 1
        try:
            yield
        finally:
            rem = active.get(lock_path, 1) - 1
            active[lock_path] = rem if rem > 0 else active.pop(lock_path, 0) and 0
            if rem <= 0:
                active.pop(lock_path, None)
        return
    with open(lock_path, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        active[lock_path] = 1
        try:
            yield
        finally:
            active.pop(lock_path, None)
            with contextlib.suppress(OSError):
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

def _env_synthetic_enabled() -> bool:
    return os.environ.get("AGY_BRIDGE_SYNTHETIC", "").strip().lower() in {"1", "true", "yes", "on"}

def _effective_synthetic(flag: bool) -> bool:
    return True if flag else _env_synthetic_enabled()

def resolve_bridge_root(cli_root: Optional[str] = None) -> Path:
    return _util_resolve_bridge_root(cli_root)

def resolve_remote(cli_remote: Optional[str] = None) -> str:
    raw = cli_remote or os.environ.get("AGY_GEMINI_BRIDGE_REMOTE") or DEFAULT_REMOTE
    return _guard_rclone_arg(raw.strip().rstrip("/"), "remote")

def _has_configured_rclone_remote(remote: str) -> bool:
    if ":" not in remote:
        return False
    section = f"[{remote.split(':', 1)[0].strip()}]"
    cands: List[Path] = []
    for env_k, suffix in (("RCLONE_CONFIG", None), ("XDG_CONFIG_HOME", Path("rclone") / "rclone.conf")):
        val = os.environ.get(env_k, "").strip()
        if val:
            p = Path(val).expanduser()
            cands.append(p / suffix if suffix else p)
    cands.append(Path(os.path.expanduser("~")) / ".config" / "rclone" / "rclone.conf")
    for cand in cands:
        with contextlib.suppress(OSError):
            if cand.is_file() and any(ln.strip() == section for ln in cand.read_text(encoding="utf-8", errors="replace").splitlines()):
                return True
    return False

def _resolve_effective_sync(args: argparse.Namespace, remote: str, *, allow_fallback: bool = True) -> Tuple[bool, Optional[str]]:
    if bool(getattr(args, "no_sync", False)):
        return False, None
    explicit_remote = bool(getattr(args, "remote", None) or os.environ.get("AGY_GEMINI_BRIDGE_REMOTE", "").strip())
    if bool(getattr(args, "async_sync", False)):
        return True, None
    if not shutil.which("rclone"):
        if explicit_remote or not allow_fallback:
            raise BridgeError("rclone binary not found in PATH (required when --remote or Drive commands are used; omit --remote or pass --no-sync for local-only mode)")
        return False, "rclone_not_installed"
    if not explicit_remote and allow_fallback and not _has_configured_rclone_remote(remote):
        return False, "rclone_remote_not_configured"
    return True, None

def _auto_title_from_prompt(prompt: str, max_len: int = 48) -> str:
    compact = " ".join(str(prompt or "").split())
    if not compact:
        return "Bridge Task"
    return compact if len(compact) <= max_len else compact[: max_len - 3].rstrip() + "..."

def _default_lease() -> Dict[str, Any]:
    return {
        "version": BRIDGE_VERSION, "holder": "idle", "task_id": None,
        "task_type": None, "model": None, "thinking": None,
        "locked_at": None, "updated_at": _utc_now_iso(),
        "note": "Single-writer lease lock: idle | agy | gemini",
    }

def _default_manifest() -> Dict[str, Any]:
    return {
        "version": BRIDGE_VERSION, "updated_at": _utc_now_iso(),
        "total_tasks": 0, "completed_tasks": 0,
        "cumulative_estimated_saved_tokens": 0, "tasks": [],
    }

def _ensure_local_dirs(root: Path) -> None:
    for d in BUS_DIRS:
        (root / d).mkdir(parents=True, exist_ok=True)

def _run_rclone(args: Sequence[str], timeout: int = 120) -> subprocess.CompletedProcess:
    rclone_bin = shutil.which("rclone")
    if not rclone_bin:
        raise BridgeError("rclone binary not found in PATH")
    cmd = [rclone_bin, *args]
    try:
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, env=os.environ.copy())
    except subprocess.TimeoutExpired as exc:
        raise BridgeError(f"rclone timed out after {timeout}s: {' '.join(cmd)}") from exc
    except OSError as exc:
        raise BridgeError(f"Failed to execute rclone: {exc}") from exc

def _rclone_op(subcmd: str, *rargs: str, allow_missing: bool = False) -> subprocess.CompletedProcess:
    for idx, val in enumerate(rargs):
        _guard_rclone_arg(val, f"{subcmd}_arg_{idx}")
    proc = _run_rclone([subcmd, *rargs])
    if proc.returncode != 0:
        err_low = (proc.stderr or "").lower()
        if allow_missing and ("not found" in err_low or "doesn't exist" in err_low or "directory not found" in err_low):
            return proc
        raise BridgeError(f"rclone {subcmd} {' -> '.join(rargs) if subcmd in ('copy', 'copyto') else rargs[0]} failed: {proc.stderr.strip()}")
    return proc

def _rclone_mkdir(remote_dir: str) -> None:
    _guard_rclone_arg(remote_dir, "remote_dir")
    _rclone_op("mkdir", remote_dir)

def _rclone_copy_dir(src_dir: Path, dst_remote: str) -> None:
    _guard_rclone_arg(str(src_dir), "src_dir")
    _guard_rclone_arg(dst_remote, "dst_remote")
    _rclone_op("copy", str(src_dir), dst_remote)

def _rclone_copyto(src: str, dst: str) -> None:
    _guard_rclone_arg(src, "src")
    _guard_rclone_arg(dst, "dst")
    _rclone_op("copyto", src, dst)

def _rclone_lsjson_dir(remote_dir: str) -> List[Dict[str, Any]]:
    _guard_rclone_arg(remote_dir, "remote_dir")
    proc = _run_rclone(["lsjson", remote_dir])
    if proc.returncode != 0:
        err = (proc.stderr or "").lower()
        if "not found" in err or "doesn't exist" in err or "directory not found" in err:
            return []
        raise BridgeError(f"rclone lsjson {remote_dir} failed: {proc.stderr.strip()}")
    try:
        items = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise BridgeError(f"Invalid rclone lsjson output for {remote_dir}: {exc}") from exc
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []

def _rclone_lsjson_item(remote_path: str) -> Optional[Dict[str, Any]]:
    items = _rclone_lsjson_dir(remote_path)
    return items[0] if items else None

def _rclone_pull_if_newer(remote_file: str, local_file: Path, *, tolerance_s: float = 0.0) -> bool:
    _guard_rclone_arg(remote_file, "remote_file")
    item = _rclone_lsjson_item(remote_file)
    if item is None:
        return False
    should_pull = not local_file.is_file()
    if not should_pull:
        st = local_file.stat()
        rsz = item.get("Size")
        if isinstance(rsz, int) and rsz >= 0 and rsz != st.st_size:
            should_pull = True
        elif item.get("ModTime"):
            rts = _parse_rclone_modtime(str(item["ModTime"]))
            should_pull = rts <= 0.0 or rts >= st.st_mtime - tolerance_s
        else:
            should_pull = True
    if not should_pull:
        return False
    local_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = local_file.with_name(f".{local_file.name}.{os.getpid()}.pull.tmp")
    try:
        _rclone_copyto(remote_file, str(tmp))
        os.replace(tmp, local_file)
    finally:
        if tmp.exists():
            with contextlib.suppress(OSError):
                tmp.unlink()
    return True

def _rclone_delete_if_exists(remote_file: str) -> None:
    _guard_rclone_arg(remote_file, "remote_file")
    if _rclone_lsjson_item(remote_file) is None:
        return
    _rclone_op("deletefile", remote_file, allow_missing=True)

def _remote_drive_root(remote: str) -> str:
    _guard_rclone_arg(remote, "remote")
    return f"{remote.split(':', 1)[0]}:" if ":" in remote else remote

def _join_remote_path(base: str, name: str) -> str:
    _guard_rclone_arg(base, "remote_base")
    clean = name.lstrip("/")
    if not clean:
        raise BridgeError("Remote item name must not be empty")
    return _guard_rclone_arg(f"{base}{clean}" if base.endswith((":", "/")) else f"{base}/{clean}", "remote_path")

def _parse_rclone_modtime(raw: str) -> float:
    val = raw.strip()
    if not val:
        return 0.0
    try:
        norm = re.sub(r"(\.\d{6})\d+", r"\1", val.replace("Z", "+00:00"))
        dt = datetime.fromisoformat(norm)
        return (dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt).timestamp()
    except ValueError:
        return 0.0

def _rclone_lsf_docs(remote_dir: str) -> List[Dict[str, Any]]:
    _guard_rclone_arg(remote_dir, "remote_dir")
    proc = _run_rclone(["lsjson", remote_dir, "--drive-export-formats", "md", "--max-depth", "1", "--files-only"])
    if proc.returncode != 0:
        err = (proc.stderr or "").lower()
        if "not found" in err or "doesn't exist" in err or "directory not found" in err:
            return []
        raise BridgeError(f"rclone lsjson {remote_dir} failed: {proc.stderr.strip()}")
    try:
        raw_items = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise BridgeError(f"Invalid rclone lsjson output for {remote_dir}: {exc}") from exc
    if not isinstance(raw_items, list):
        return []
    out: List[Dict[str, Any]] = []
    for raw_item in raw_items:
        if not isinstance(raw_item, dict) or raw_item.get("IsDir") or raw_item.get("MimeType") != GOOGLE_DOC_MIME:
            continue
        name = str(raw_item.get("Name") or raw_item.get("Path") or "").strip()
        if not name or Path(name).name.startswith("."):
            continue
        mod_str = str(raw_item.get("ModTime") or "").strip()
        rel_path = str(raw_item.get("Path") or name).strip()
        out.append({
            "name": name, "mime_type": raw_item.get("MimeType"),
            "mod_time": mod_str, "timestamp": _parse_rclone_modtime(mod_str),
            "search_root": remote_dir, "remote_path": _join_remote_path(remote_dir, rel_path),
        })
    return out

def _load_analytics() -> Any:
    with contextlib.suppress(ImportError):
        return importlib.import_module("analytics")
    return None

def _estimate_saved_tokens(snapshot_bytes: int, diff_bytes: int, inbox_bytes: int, task_type: str, *, context_text: str = "") -> int:
    del task_type
    mod = _load_analytics()
    cbytes = max(inbox_bytes, snapshot_bytes + diff_bytes)
    if mod is not None and hasattr(mod, "estimate_tokens"):
        return max(500, int(mod.estimate_tokens(context_text if context_text else ("x" * cbytes))))
    return max(500, cbytes // 4)

def _generate_task_id(task_type: str) -> str:
    return f"{task_type.replace('-', '_')}_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid4_hex()[:6]}"

def _estimate_text_tokens(text: str) -> int:
    mod = _load_analytics()
    if mod is not None and hasattr(mod, "estimate_tokens"):
        return int(mod.estimate_tokens(text))
    return max(1, len(text) // 4) if text else 0

def _extract_correlation_kwargs(args: Any) -> Dict[str, str]:
    return {k: str(v) for k in ("trigger_id", "decision_id", "session_hash", "offload_id", "attempt_id") if (v := getattr(args, k, None)) is not None}

def _add_telemetry_correlation_args(subparser: argparse.ArgumentParser) -> None:
    for flag, hlp in (
        ("--trigger-id", "Optional trigger correlation ID"),
        ("--decision-id", "Optional guard decision correlation ID"),
        ("--session-hash", "Optional anonymized session hash"),
        ("--offload-id", "Optional offload correlation ID"),
        ("--attempt-id", "Optional attempt correlation ID"),
    ):
        subparser.add_argument(flag, default=None, help=hlp)

def _extract_slot_telemetry(meta: Optional[Dict[str, Any]]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    if not isinstance(meta, dict):
        return out
    for key in ("slot_id", "queue_wait_ms"):
        val = meta.get(key)
        if val is not None and not isinstance(val, bool):
            with contextlib.suppress(TypeError, ValueError):
                out[key] = max(0, int(val))
    return out

def _record_telemetry_event(bridge_root: Path, **kwargs: Any) -> Optional[Dict[str, Any]]:
    mod = _load_analytics()
    if mod is None or not hasattr(mod, "record_event"):
        return None
    if kwargs.get("note") is not None:
        kwargs["note"], _ = _mod("redact_text")(str(kwargs["note"]))
    try:
        return mod.record_event(bridge_root, **kwargs)
    except Exception as exc:
        print(f"[agy-bridge] telemetry warning: {exc}", file=sys.stderr)
        return None

def _build_task_meta_block(task_id: str, task_type: str, title: str, model: str, thinking: str, repo_name: Optional[str], estimated_saved_tokens: int, synthetic: bool) -> str:
    meta = {
        "task_id": task_id, "task_type": task_type, "title": title, "model": model,
        "thinking": thinking, "repo": repo_name, "estimated_saved_tokens": estimated_saved_tokens,
        "synthetic": bool(synthetic), "packed_at": _utc_now_iso(),
    }
    return "<!-- AGY_BRIDGE_META\n" + json.dumps(meta, indent=2, ensure_ascii=False) + "\n-->"

def _build_inbox_document(
    task_id: str, task_type: str, title: str, model: str, thinking: str,
    instructions: str, estimated_saved_tokens: int, repo_name: Optional[str],
    snapshot_text: str, diff_text: str, extra_text: str = "", synthetic: bool = False,
) -> str:
    lines = [
        f"# Task: {title}", "",
        _build_task_meta_block(task_id, task_type, title, model, thinking, repo_name, estimated_saved_tokens, synthetic), "",
        f"- **Task ID**: `{task_id}`", f"- **Type**: `{task_type}`",
        f"- **Preferred Model / Thinking**: `{model}` / `{thinking}`",
        f"- **Outbox Target**: `02_OUTBOX/{task_id}.result.md`", "",
        "## Instructions", "", instructions.strip(), "",
    ]
    if diff_text.strip():
        lines.extend(["## Sanitized Git Diff / Status (`LATEST_DIFF.patch`)", "", "```diff", diff_text.strip(), "```", ""])
    if snapshot_text.strip():
        lines.extend(["## Sanitized Repository Context", "", snapshot_text.strip(), ""])
    if extra_text.strip():
        lines.extend(["## Extra Context", "", extra_text.strip(), ""])
    lines.extend([
        "## Output Contract", "",
        f"Begin your response with `# Result: {task_id}` so it can be exported to Google Docs (`pull-doc`) or copied to `02_OUTBOX/{task_id}.result.md`.",
        "Cite exact file paths and symbol names from the context above; mark missing info as UNKNOWN.", "",
    ])
    redacted_doc, _ = _mod("redact_text")("\n".join(lines))
    return redacted_doc

def _build_active_task_slot(
    task_id: str, task_type: str, title: str, model: str, thinking: str,
    instructions: str, estimated_saved_tokens: int, repo_name: Optional[str],
    has_snapshot: bool, has_diff: bool, has_extra: bool, synthetic: bool = False,
) -> str:
    lines = [
        f"# Active Task: {title}", "",
        _build_task_meta_block(task_id, task_type, title, model, thinking, repo_name, estimated_saved_tokens, synthetic), "",
        f"- Task ID: {task_id}", f"- Type: {task_type}",
        f"- Preferred Model / Thinking: {model} / {thinking}",
        f"- Snapshot Slot (03_CODE_SNAPSHOT.txt): {'POPULATED' if has_snapshot else 'IDLE'}",
        f"- Diff Slot (04_LATEST_DIFF.txt): {'POPULATED' if has_diff else 'NONE'}",
        f"- Extra Context Slot (05_CONTEXT_EXTRA.txt): {'POPULATED' if has_extra else 'IDLE'}", "",
        "## Instructions", "", instructions.strip(), "",
        "## Output Contract", "", f"Begin your response with: # Result: {task_id}",
        "Web Gemini cannot write arbitrary files into Drive folders; use Export to Docs (pull-doc) or Copy (submit --clipboard).",
        "Cite exact file paths and symbol names from the bound slots; mark missing info as UNKNOWN.", "",
    ]
    redacted_slot, _ = _mod("redact_text")("\n".join(lines))
    return redacted_slot

def _build_web_gemini_prompt(task_id: str, title: str, has_snapshot: bool, has_diff: bool, has_extra: bool) -> str:
    slots = ["01_PROTOCOL.txt", "02_ACTIVE_TASK.txt"]
    for flag, sname in ((has_snapshot, "03_CODE_SNAPSHOT.txt"), (has_diff, "04_LATEST_DIFF.txt"), (has_extra, "05_CONTEXT_EXTRA.txt")):
        if flag:
            slots.append(sname)
    return f"Read bound 06_GEM_SLOTS ({', '.join(slots)}) and execute task `{task_id}` ({title}); begin your response with `# Result: {task_id}` for Export to Docs or Copy."

def _parse_inbox_meta(inbox_text: str) -> Dict[str, Any]:
    match = re.search(r"<!--\s*AGY_BRIDGE_META\s*\n(.*?)\n-->", inbox_text, re.DOTALL)
    if not match:
        return {}
    try:
        data = json.loads(match.group(1))
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}

def _discover_cdp_status(cdp_url: str, timeout: float = 2.0, active_port_file: Optional[Path] = None) -> Dict[str, Any]:
    wr = _mod("web_relay")
    if hasattr(wr, "discover_cdp_endpoint"):
        try:
            res = wr.discover_cdp_endpoint(cdp_url=cdp_url, active_port_file=active_port_file, timeout=timeout)
            if isinstance(res, dict):
                return res
        except Exception as exc:
            return {"state": "unreachable", "reachable": False, "browser_ws_url": None, "redacted_ws_url": None, "source": None, "port": None, "detail": str(exc)}
    import urllib.error
    import urllib.request
    req = urllib.request.Request(cdp_url.rstrip("/") + "/json/version", method="GET")
    try:
        with _loopback_opener().open(req, timeout=timeout) as resp:
            ok = 200 <= resp.status < 300
            return {"state": "http_ok" if ok else "unreachable", "reachable": ok, "browser_ws_url": None, "redacted_ws_url": None, "source": "http_json_version" if ok else None, "port": None, "detail": f"HTTP {resp.status}"}
    except urllib.error.HTTPError as exc:
        return {"state": "permission_blocked" if exc.code == 403 else "unreachable", "reachable": False, "browser_ws_url": None, "redacted_ws_url": None, "source": None, "port": None, "detail": f"HTTP {exc.code}"}
    except Exception as exc:
        return {"state": "unreachable", "reachable": False, "browser_ws_url": None, "redacted_ws_url": None, "source": None, "port": None, "detail": str(exc)}

def _is_cdp_reachable(cdp_url: str, timeout: float = 2.0, active_port_file: Optional[Path] = None) -> bool:
    wr = _mod("web_relay")
    if hasattr(wr, "discover_cdp_endpoint"):
        try:
            res = wr.discover_cdp_endpoint(cdp_url=cdp_url, active_port_file=active_port_file, timeout=timeout)
            if isinstance(res, dict) and "reachable" in res:
                return bool(res.get("reachable"))
        except Exception:
            return False
    import urllib.request
    req = urllib.request.Request(cdp_url.rstrip("/") + "/json/version", method="GET")
    try:
        with _loopback_opener().open(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False

def _probe_cdp_reachable(cdp_url: str, active_port_file: Optional[Path] = None) -> bool:
    return _is_cdp_reachable(cdp_url, active_port_file=active_port_file) if active_port_file is not None else _is_cdp_reachable(cdp_url)

def _is_local_llm_reachable(llm_url: str, timeout: float = 2.0) -> bool:
    import urllib.request
    url = re.sub(r"/v1/chat/completions/?$", "", llm_url.rstrip("/")) + "/v1/models"
    try:
        with _loopback_opener().open(urllib.request.Request(url, method="GET"), timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False

def _try_copy_clipboard(text: str) -> Tuple[bool, str]:
    env = os.environ.copy()
    has_x_or_wl = bool(env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"))
    if sys.platform == "darwin" and not has_x_or_wl:
        candidates: List[List[str]] = [["pbcopy"]]
    elif has_x_or_wl:
        candidates = [["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"], ["wl-copy"]]
    else:
        return False, "no_display"
    for cmd in candidates:
        exe = shutil.which(cmd[0])
        if not exe:
            continue
        try:
            # Close inherited stdout/stderr pipes so xclip's background selection daemon cannot hang for 3s.
            proc = subprocess.run([exe, *cmd[1:]], input=text, text=True, encoding="utf-8", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3, env=env)
            if proc.returncode == 0:
                return True, cmd[0]
        except (OSError, subprocess.SubprocessError):
            continue
    return False, "clipboard_tool_unavailable"

def _read_clipboard() -> Tuple[str, str]:
    env = _mod("web_relay").detect_display_env()
    has_x_or_wl = bool(env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"))
    if sys.platform == "darwin" and not has_x_or_wl:
        candidates: List[List[str]] = [["pbpaste"]]
    elif not has_x_or_wl:
        raise BridgeError("No X11 DISPLAY or WAYLAND_DISPLAY available; cannot read clipboard")
    elif env.get("WAYLAND_DISPLAY") and not env.get("DISPLAY"):
        candidates = [["wl-paste"], ["xclip", "-o", "-selection", "clipboard"], ["xsel", "-ob"]]
    else:
        candidates = [["xclip", "-o", "-selection", "clipboard"], ["xsel", "-ob"], ["wl-paste"]]
        if sys.platform == "darwin":
            candidates.append(["pbpaste"])
    saw_tool = saw_empty = False
    last_err = ""
    for cmd in candidates:
        exe = shutil.which(cmd[0])
        if not exe:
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
    if saw_empty:
        raise BridgeError("Clipboard is empty")
    if not saw_tool:
        raise BridgeError("No clipboard utility found (install xclip, xsel, wl-clipboard, or use macOS pbpaste)")
    raise BridgeError(f"Failed to read clipboard: {last_err or 'clipboard unavailable'}")

def _format_result_md(task_id: str, raw_md: str, channel: str, header_rows: Sequence[Tuple[str, str]]) -> str:
    clean = raw_md.strip()
    if clean.startswith(f"# Result: {task_id}"):
        return clean + "\n"
    meta_lines = "\n".join(f"- **{k}**: `{v}`" for k, v in header_rows)
    return f"# Result: {task_id}\n\n- **Channel**: `{channel}`\n{meta_lines}\n- **Completed At**: `{_utc_now_iso()}`\n\n---\n\n{clean}\n"

def _relay_via_local_llm(task_id: str, prompt_text: str, llm_url: str, llm_model: str, timeout: int, cfg: Optional[Mapping[str, Any]] = None) -> str:
    import urllib.error
    import urllib.request
    from _bridge_util import build_local_llm_headers
    eff_cfg = cfg if isinstance(cfg, Mapping) else {}
    api_key_env = str(eff_cfg.get("local_llm_api_key_env") or "").strip() or None
    secret_val = os.environ.get(api_key_env, "").strip() if api_key_env else ""
    headers = build_local_llm_headers(api_key_env, content_type_json=True)
    candidates: List[str] = []
    for raw_u in [llm_url, *(eff_cfg.get("local_llm_fallback_urls") or () if isinstance(eff_cfg.get("local_llm_fallback_urls"), (list, tuple)) else ())]:
        u = str(raw_u or "").strip()
        if u and u not in candidates:
            candidates.append(u)
    if not candidates:
        candidates.append(DEFAULT_LLM_URL)
    body = json.dumps({
        "model": llm_model,
        "messages": [
            {"role": "system", "content": "You are an engineering and research assistant executing an offloaded AGY bridge task. Be concise, factual, cite exact file paths/symbols from the prompt, and never invent outputs."},
            {"role": "user", "content": prompt_text},
        ],
        "temperature": 0.2, "max_tokens": 2048,
    }).encode("utf-8")
    scrub = lambda msg: msg.replace(secret_val, "[REDACTED]") if secret_val else msg
    raw, errors = "", []
    for cand_url in candidates:
        try:
            with _loopback_opener().open(urllib.request.Request(cand_url, data=body, headers=headers, method="POST"), timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
            break
        except urllib.error.HTTPError as exc:
            raw_err = b""
            with contextlib.suppress(OSError):
                raw_err = exc.read()
            errors.append(f"local-llm HTTP {exc.code} ({cand_url}): {scrub(raw_err.decode('utf-8', errors='replace')[:400])}")
        except Exception as exc:
            errors.append(f"local-llm request failed ({cand_url}): {scrub(str(exc))}")
    else:
        raise BridgeError(" | ".join(errors) if errors else f"local-llm request failed ({llm_url})")
    try:
        content = json.loads(raw)["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise BridgeError(f"Unexpected local-llm response format: {exc}") from exc
    content = str(content or "").strip()
    if not content:
        raise BridgeError("local-llm returned empty completion content")
    return _format_result_md(task_id, content, "local-llm", [("Model", llm_model), ("Cloud Tokens Used", "0")])

def _build_drive_quick_prompt(task_id: str, inbox_meta: Dict[str, Any]) -> str:
    repo = inbox_meta.get("repo")
    snap = f" and `@Google Drive AGY_GEMINI_BRIDGE/04_SNAPSHOTS/{repo}/`" if repo else ""
    return f"Use @Google Drive to read `AGY_GEMINI_BRIDGE/01_INBOX/{task_id}.md`{snap}. Execute task `{task_id}` ({inbox_meta.get('title') or task_id}) per `AGY_GEMINI_BRIDGE/00_STATE/PROTOCOL.md`. Begin your response with `# Result: {task_id}` and save/return Markdown for `AGY_GEMINI_BRIDGE/02_OUTBOX/{task_id}.result.md`."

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
    if (uc := getattr(wr, "WebRelayUploadError", None)) is not None and isinstance(exc, uc):
        raise BridgeUploadError(str(exc)) from exc
    if (ac := getattr(wr, "WebRelayAuthError", None)) is not None and isinstance(exc, ac):
        raise BridgeError(f"AUTH_ERROR: {exc}") from exc
    if (tc := getattr(wr, "WebRelayTimeoutError", None)) is not None and isinstance(exc, tc):
        raise BridgeTimeoutError(str(exc), partial_md=str(getattr(exc, "partial_md", "") or ""), partial_chars=getattr(exc, "partial_chars", None), chat_url=str(getattr(exc, "chat_url", "") or ""), timeout_s=getattr(exc, "timeout_s", None), task_id=str(getattr(exc, "task_id", "") or "")) from exc
    raise BridgeError(str(exc)) from exc

def _save_partial_timeout_output(root: Path, task_id: str, exc: BaseException) -> Optional[Path]:
    raw_partial = str(getattr(exc, "partial_md", "") or "").strip()
    if not raw_partial:
        return None
    sanitized_partial, _ = _mod("redact_text")(raw_partial)
    wr = _mod("web_relay")
    if hasattr(wr, "redact_ws_url"):
        sanitized_partial = wr.redact_ws_url(sanitized_partial) or sanitized_partial
    sanitized_partial = sanitized_partial.strip()
    if not sanitized_partial:
        return None
    chat_url = str(getattr(exc, "chat_url", "") or "").strip()
    if chat_url and hasattr(wr, "redact_ws_url"):
        chat_url = wr.redact_ws_url(chat_url) or chat_url
    outbox_dir = root / "02_OUTBOX"
    outbox_dir.mkdir(parents=True, exist_ok=True)
    partial_path = _ensure_within(outbox_dir, outbox_dir / f"{task_id}.partial.md")
    lines = [f"# Partial Result (Timed Out): {task_id}", "", "- **Status**: `timed_out_partial`"]
    if (ts := getattr(exc, "timeout_s", None)) is not None:
        lines.append(f"- **Timeout**: `{ts}s`")
    if chat_url:
        lines.append(f"- **Chat URL**: `{chat_url}`")
    lines.extend([f"- **Captured Chars**: `{len(sanitized_partial)}`", f"- **Captured At**: `{_utc_now_iso()}`", "", "---", ""])
    _atomic_write_text(partial_path, "\n".join(lines) + sanitized_partial + "\n")
    return partial_path

def _re_raise_with_partial_saved(root: Path, task_id: str, exc: BaseException) -> None:
    partial_path = _save_partial_timeout_output(root, task_id, exc)
    msg = f"{exc} Partial sanitized output saved to: {partial_path}" if partial_path is not None else str(exc)
    raise BridgeTimeoutError(msg, partial_md=str(getattr(exc, "partial_md", "") or ""), partial_chars=getattr(exc, "partial_chars", None), chat_url=str(getattr(exc, "chat_url", "") or ""), timeout_s=getattr(exc, "timeout_s", None), task_id=str(getattr(exc, "task_id", "") or task_id)) from exc

def _task_lease_path(root: Path, task_id: str) -> Path:
    leases_dir = _ensure_within(root / "00_STATE", root / "00_STATE" / "LEASES")
    leases_dir.mkdir(parents=True, exist_ok=True)
    return _ensure_within(leases_dir, leases_dir / f"{_validate_task_id(task_id)}.json")

def _release_task_lease_on_error(root: Path, task_id: str, *, task_type: str, model: str, thinking: str, exc: BaseException) -> None:
    with contextlib.suppress(OSError, BridgeError):
        _write_task_lease(root, task_id, holder="idle", task_type=task_type, model=model, thinking=thinking, note=f"error: {str(exc)[:240]}")

def _write_task_lease(root: Path, task_id: str, *, holder: str, task_type: str, model: str, thinking: str, note: str = "") -> Path:
    path, now_iso = _task_lease_path(root, task_id), _utc_now_iso()
    existing = _read_json(path, default={})
    _atomic_write_json(path, {
        "version": BRIDGE_VERSION, "scope": "task", "holder": holder, "task_id": task_id,
        "task_type": task_type, "model": model, "thinking": thinking,
        "locked_at": existing.get("locked_at") or now_iso, "updated_at": now_iso, "note": note,
    })
    return path

_SYNC_QUEUE_INFLIGHT_NAME = "sync_queue.inflight.jsonl"
_SYNC_QUEUE_ACK_NAME = "sync_queue.inflight.ack"
_SYNC_QUEUE_FLUSH_LOCK_NAME = "sync_flush.lock"

def _sync_queue_path(root: Path) -> Path:
    sd = _ensure_within(root, root / "00_STATE")
    sd.mkdir(parents=True, exist_ok=True)
    return _ensure_within(sd, sd / "sync_queue.jsonl")

def _sync_queue_inflight_path(root: Path) -> Path:
    return _sync_queue_path(root).with_name(_SYNC_QUEUE_INFLIGHT_NAME)

def _sync_queue_ack_path(root: Path) -> Path:
    return _sync_queue_path(root).with_name(_SYNC_QUEUE_ACK_NAME)

def _sync_queue_flush_lock_path(root: Path) -> Path:
    sd = _ensure_within(root, root / "00_STATE")
    sd.mkdir(parents=True, exist_ok=True)
    return _ensure_within(sd, sd / _SYNC_QUEUE_FLUSH_LOCK_NAME)

def _enqueue_sync_job(root: Path, remote: str, ops: Sequence[Dict[str, str]]) -> Path:
    qpath = _sync_queue_path(root)
    line = json.dumps({"id": uuid4_hex(), "queued_at": _utc_now_iso(), "remote": remote, "ops": list(ops)}, ensure_ascii=False) + "\n"
    with _bridge_state_lock(root):
        with open(qpath, "a", encoding="utf-8") as fh:
            fh.write(line)
    return qpath

def _sync_queue_acked_lines(ack_path: Path) -> set:
    acked: set = set()
    with contextlib.suppress(OSError):
        if ack_path.is_file():
            for tok in ack_path.read_text(encoding="utf-8", errors="replace").split():
                with contextlib.suppress(ValueError):
                    acked.add(int(tok))
    return acked

def _read_sync_inflight_lines(inflight_path: Path, ack_path: Path) -> List[str]:
    if not inflight_path.is_file():
        return []
    try:
        lines = [ln for ln in inflight_path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
    except OSError:
        return []
    acked = _sync_queue_acked_lines(ack_path)
    return [ln for i, ln in enumerate(lines) if i not in acked]

def _append_sync_ack(ack_path: Path, idx: int) -> None:
    with contextlib.suppress(OSError):
        with open(ack_path, "a", encoding="utf-8") as fh:
            fh.write(f"{idx}\n")
            fh.flush()
            os.fsync(fh.fileno())

def _sync_queue_cleanup(inflight_path: Path, ack_path: Path) -> None:
    for p in (inflight_path, ack_path):
        with contextlib.suppress(OSError):
            p.unlink()

def _exec_sync_op(remote: str, op: Mapping[str, str], *, check_exists: bool = True) -> None:
    kind = str(op.get("kind") or "")
    if kind == "mkdir":
        _rclone_mkdir(f"{remote}/{op['dst']}")
    elif kind == "copyto":
        if not check_exists or Path(op["src"]).is_file():
            _rclone_copyto(str(op["src"]), f"{remote}/{op['dst']}")
    elif kind == "copydir":
        src = Path(op["src"])
        if not check_exists or src.is_dir():
            _rclone_copy_dir(src, f"{remote}/{op['dst']}")
    elif kind == "delete":
        _rclone_delete_if_exists(f"{remote}/{op['dst']}")

def _flush_sync_queue(root: Path, default_remote: str) -> Dict[str, Any]:
    qpath, inflight_path, ack_path = _sync_queue_path(root), _sync_queue_inflight_path(root), _sync_queue_ack_path(root)
    fh = open(_sync_queue_flush_lock_path(root), "a+", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return {"processed": 0, "remaining": 0, "errors": []}
    try:
        if not qpath.is_file() and not inflight_path.is_file():
            return {"processed": 0, "remaining": 0, "errors": []}
        with _bridge_state_lock(root):
            recovered = _read_sync_inflight_lines(inflight_path, ack_path)
            _sync_queue_cleanup(inflight_path, ack_path)
            queued = [ln for ln in qpath.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()] if qpath.is_file() else []
            raw_lines = recovered + queued
            if not raw_lines:
                return {"processed": 0, "remaining": 0, "errors": []}
            _atomic_write_text(inflight_path, "\n".join(raw_lines) + "\n")
            _atomic_write_text(qpath, "")
        processed, failed, errors = 0, [], []
        for idx, raw in enumerate(raw_lines):
            try:
                job = json.loads(raw)
            except json.JSONDecodeError:
                _append_sync_ack(ack_path, idx)
                continue
            remote = resolve_remote(job.get("remote") or default_remote)
            try:
                for op in job.get("ops") or ():
                    _exec_sync_op(remote, op, check_exists=True)
                processed += 1
                _append_sync_ack(ack_path, idx)
            except Exception as exc:
                failed.append(raw)
                errors.append(str(exc))
        if failed:
            with _bridge_state_lock(root):
                existing = qpath.read_text(encoding="utf-8", errors="replace") if qpath.is_file() else ""
                _atomic_write_text(qpath, "\n".join(failed) + "\n" + existing)
        _sync_queue_cleanup(inflight_path, ack_path)
        return {"processed": processed, "remaining": len(failed), "errors": errors}
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()

def _read_sanitized_utf8_text(src: Path, *, max_bytes: Optional[int] = None, err_prefix: str = "Attachment") -> Tuple[str, int, str]:
    is_excl, is_bin, redact = _mod("is_excluded_rel_path"), _mod("is_binary_bytes"), _mod("redact_text")
    resolved = src.expanduser().resolve()
    if not resolved.is_file():
        raise BridgeError(f"{err_prefix} not found: {resolved.name if max_bytes else resolved}")
    excluded, reason = is_excl(resolved.name)
    if excluded:
        raise BridgeError(f"{err_prefix} blocked by security exclusion ({reason})")
    try:
        raw_bytes = resolved.read_bytes()
    except OSError as exc:
        raise BridgeError(f"Cannot read {err_prefix.lower()} {resolved.name}: {exc}") from exc
    if max_bytes is not None and len(raw_bytes) > max_bytes:
        raise BridgeError(f"Inline fallback rejected: {resolved.name} is {len(raw_bytes)} bytes (limit {max_bytes})")
    if is_bin(raw_bytes):
        raise BridgeError(f"{err_prefix} rejected: {resolved.name} is binary or non-UTF-8")
    try:
        decoded = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BridgeError(f"{err_prefix} rejected: {resolved.name} is not valid UTF-8") from exc
    redacted, r_cnt = redact(decoded)
    return _HOST_ABS_PATH_RE.sub("<REDACTED_HOST_PATH>", redacted), r_cnt, resolved.name

def build_inline_attachment_fallback(attachments: Sequence[Path], max_bytes: int = MAX_INLINE_FALLBACK_BYTES) -> Tuple[str, str]:
    valid = [Path(p) for p in attachments if p is not None]
    if len(valid) != 1:
        raise BridgeError(f"Inline attachment fallback requires exactly 1 file (got {len(valid)})")
    redacted, _, safe_name = _read_sanitized_utf8_text(valid[0], max_bytes=max_bytes, err_prefix="Inline fallback attachment")
    return f"\n\n[BEGIN INLINE ATTACHMENT: {safe_name}]\n{redacted.rstrip()}\n[END INLINE ATTACHMENT: {safe_name}]\n", safe_name

def _redact_cdp_endpoint(endpoint: str) -> str:
    wr = _mod("web_relay")
    return str(wr.redact_ws_url(endpoint)) if hasattr(wr, "redact_ws_url") else re.sub(r"(/devtools/browser/)[^\s/?#]+", r"\1<redacted>", str(endpoint))

def _relay_via_cdp(
    task_id: str, prompt_text: str, cdp_url: str, timeout: int,
    model: str = "4 Neon", thinking: str = "High", gem_url: Optional[str] = None,
    attachments: Sequence[Path] = (), wait_allow_seconds: float = DEFAULT_WAIT_ALLOW_SECONDS,
    upload_timeout: float = DEFAULT_UPLOAD_TIMEOUT_SECONDS, debug_upload: bool = False,
    active_port_file: Optional[Path] = None,
) -> Tuple[str, Dict[str, Any]]:
    wr = _mod("web_relay")
    ego_tip = " Or run with `--mode auto` / `--mode ego-browser` (Ego Lite is available on this host)." if (hasattr(wr, "is_ego_browser_available") and wr.is_ego_browser_available()) else ""
    if not _playwright_available():
        raise BridgeError("Playwright is not installed; install playwright or use --mode bundle." + ego_tip)
    if not _probe_cdp_reachable(cdp_url, active_port_file=active_port_file):
        raise BridgeError(f"CDP endpoint {_redact_cdp_endpoint(cdp_url)} is not reachable. Run `agy-bridge browser connect --wait-allow 60` (or `agy-bridge browser start`), or use --mode local-llm / --mode bundle." + ego_tip)
    connect_cdp_url = cdp_url
    if hasattr(wr, "discover_cdp_endpoint"):
        disc = _discover_cdp_status(cdp_url, active_port_file=active_port_file)
        if disc.get("reachable") and disc.get("browser_ws_url"):
            connect_cdp_url = str(disc["browser_ws_url"])
    try:
        cdp_res = wr.relay_via_web_gemini(
            task_id=task_id, prompt_text=prompt_text, cdp_url=connect_cdp_url, model=model,
            thinking=thinking, timeout=timeout, gem_url=gem_url, skip_cdp_probe=True,
            attachments=tuple(attachments), wait_allow_seconds=wait_allow_seconds,
            upload_timeout=upload_timeout, debug_upload=debug_upload, active_port_file=active_port_file,
        )
    except wr.WebRelayError as exc:
        _raise_relay_error(exc)
    rows = [("Endpoint", _redact_cdp_endpoint(connect_cdp_url)), ("Model", str(cdp_res.get("selected_model", model))), ("Fallback Used", str(cdp_res.get("fallback_used", False))), ("Latency", f"{cdp_res.get('latency_s', 0.0)}s")]
    return _format_result_md(task_id, str(cdp_res.get("result_md") or ""), "cdp", rows), cdp_res

def _resolve_relay_snapshot_path(root: Path, task_id: str, inbox_meta: Dict[str, Any], *, snapshots_root: Optional[Path] = None, prefer_gem_slots: bool = True) -> Optional[Path]:
    if prefer_gem_slots:
        sdir = root / "06_GEM_SLOTS"
        act, code = sdir / "02_ACTIVE_TASK.txt", sdir / "03_CODE_SNAPSHOT.txt"
        if act.is_file() and code.is_file():
            with contextlib.suppress(OSError):
                stxt = code.read_text(encoding="utf-8", errors="replace")
                if task_id in act.read_text(encoding="utf-8", errors="replace") and stxt.strip() and stxt != GEM_IDLE_PLACEHOLDERS["03_CODE_SNAPSHOT.txt"]:
                    return code
    repo_name = inbox_meta.get("repo")
    if isinstance(repo_name, str) and repo_name.strip():
        snaps_base = snapshots_root if snapshots_root is not None else (root / "04_SNAPSHOTS")
        safe_repo = re.sub(r"[^A-Za-z0-9._-]+", "_", repo_name.strip()).strip("_")
        if safe_repo:
            cand = _ensure_within(snaps_base, snaps_base / safe_repo / "SNAPSHOT.md")
            if cand.is_file() and cand.stat().st_size > 0:
                return cand
    return None

def _build_harness_task_text(prompt_text: str, snapshot_path: Optional[Path]) -> str:
    if snapshot_path is None:
        return prompt_text
    return re.sub(r"## Sanitized Repository Context\n\n[\s\S]*?(?=\n## (?:Extra Context|Output Contract)\b|$)", f"## Sanitized Repository Context\n\n(Attached as file `{snapshot_path.name}`.)\n\n", prompt_text, count=1)

def _relay_via_browser_harness(
    task_id: str, task_text: str, snapshot_path: Optional[Path], gemini_url: str,
    model: str = "4 Neon", thinking: str = "High", timeout: int = 240,
    extra_attachments: Sequence[Path] = (), wait_allow_seconds: float = DEFAULT_WAIT_ALLOW_SECONDS,
    upload_timeout: float = DEFAULT_UPLOAD_TIMEOUT_SECONDS, debug_upload: bool = False,
    bridge_root: Optional[Path] = None, tool_mode: str = "", assets_out_dir: Optional[Path] = None,
) -> Tuple[str, Dict[str, Any]]:
    wr = _mod("web_relay")
    if not hasattr(wr, "relay_via_browser_harness"):
        raise BridgeError("web_relay.relay_via_browser_harness is not available")
    kw: Dict[str, Any] = {
        "task_id": task_id, "task_text": task_text, "snapshot_path": snapshot_path,
        "gemini_url": gemini_url, "model": model, "thinking": thinking, "timeout": timeout,
        "extra_attachments": tuple(extra_attachments), "wait_allow_seconds": wait_allow_seconds,
        "upload_timeout": upload_timeout, "debug_upload": debug_upload,
    }
    for opt_k, opt_v in (("bridge_root", bridge_root), ("tool_mode", tool_mode), ("assets_out_dir", assets_out_dir)):
        if opt_v:
            kw[opt_k] = opt_v
    try:
        res = dict(wr.relay_via_browser_harness(**kw) or {})
    except wr.WebRelayError as exc:
        _raise_relay_error(exc)
    rows = [("Gemini URL", gemini_url), ("Model", str(res.get("selected_model", model))), ("Fallback Used", str(res.get("fallback_used", False))), ("Latency", f"{res.get('latency_s', 0.0)}s")]
    return _format_result_md(task_id, str(res.get("result_md") or ""), "browser-harness", rows), res

_NEED_FILES_MARKER_RE = re.compile(r"AGY_NEED_FILES\s*:\s*(\[[^\[\]]{0,4096}\])")
_CLI_LOG_LINE_RE = re.compile(r"(?:FAILED|ERROR|Traceback|AssertionError|panic:|^\$\s+|^(?:INFO|WARN|WARNING|DEBUG|ERROR)\b)", re.MULTILINE)

def _looks_like_diff_text(text: str, suffix: str = "") -> bool:
    return suffix.lower() in (".diff", ".patch") or "diff --git " in text or ("\n--- " in text and "\n+++ " in text and "\n@@ " in text)

def _load_extra_context_text(extra_context_arg: str) -> Tuple[str, int]:
    is_excl, is_bin, redact, compact = _mod("is_excluded_rel_path"), _mod("is_binary_bytes"), _mod("redact_text"), _mod("compact_tool_stdout")
    extra_path = Path(extra_context_arg).expanduser()
    if not extra_path.is_file():
        raise BridgeError(f"Extra context file not found: {extra_path}")
    cands = [extra_path.name, extra_path.resolve().name] + ([] if extra_path.is_absolute() else [str(extra_context_arg)])
    for cand in cands:
        excluded, reason = is_excl(cand)
        if excluded:
            raise BridgeError(f"Extra context file rejected by sanitizer ({reason}): {extra_path}")
    extra_raw = extra_path.read_bytes()
    if is_bin(extra_raw):
        raise BridgeError(f"Extra context file appears binary and is rejected by sanitizer: {extra_path}")
    extra_text, extra_red = redact(extra_raw.decode("utf-8"))
    is_diff = _looks_like_diff_text(extra_text, extra_path.suffix)
    if is_diff or extra_path.suffix.lower() in (".log", ".out") or _CLI_LOG_LINE_RE.search(extra_text):
        extra_text = compact(extra_text, is_diff=is_diff, max_bytes=8192)
    return extra_text, extra_red

def extract_need_files_marker(text: str) -> List[str]:
    import ast
    if not text or "AGY_NEED_FILES" not in text:
        return []
    seen, extracted = set(), []
    for match in _NEED_FILES_MARKER_RE.finditer(text):
        raw_arr, parsed = match.group(1).strip(), None
        for loader in (json.loads, ast.literal_eval):
            try:
                parsed = loader(raw_arr)
                break
            except (ValueError, SyntaxError):
                parsed = None
        if not isinstance(parsed, (list, tuple)):
            inner = raw_arr[1:-1].strip()
            parsed = [part.strip().strip("\"'`") for part in inner.split(",")] if inner else []
        for item in parsed:
            if isinstance(item, str) and (cleaned := item.strip()) and cleaned not in seen:
                seen.add(cleaned)
                extracted.append(cleaned)
    return extracted

def resolve_need_files_safe(requested: Sequence[str], project_dir: Union[str, Path], *, max_files: int = 8, max_total_bytes: int = 262144) -> Tuple[List[Path], List[Dict[str, str]]]:
    import fnmatch
    import patch_factory
    is_excl, is_bin = _mod("is_excluded_rel_path"), _mod("is_binary_bytes")
    rejected: List[Dict[str, str]] = []
    root = Path(project_dir).expanduser().resolve()
    if not root.is_dir():
        return [], [{"path": str(s), "reason": "invalid_project_root"} for s in requested]
    policy = patch_factory.load_repo_policy(root)
    if str(policy.get("tier") or "").lower() == "airgap":
        return [], [{"path": str(s), "reason": "policy_airgap_blocked"} for s in requested]
    blocked_globs: List[str] = []
    if (pp := policy.get("policy_path")) and Path(str(pp)).is_file():
        flat: Dict[str, Any] = {}
        for k, v in patch_factory._parse_simple_toml(Path(str(pp)).read_text(encoding="utf-8")).items():
            flat.update(v) if isinstance(v, dict) else flat.__setitem__(k, v)
        if flat.get("auto_file_bundle") is False:
            return [], [{"path": str(s), "reason": "policy_auto_bundle_disabled"} for s in requested]
        if isinstance(flat.get("blocked_paths"), list):
            blocked_globs = [str(x).strip() for x in flat["blocked_paths"] if str(x).strip()]
    accepted: List[Path] = []
    seen_rel, total_bytes = set(), 0
    for raw_spec in requested:
        spec = str(raw_spec or "").strip()
        if not spec:
            continue
        raw_path = Path(spec)
        if raw_path.is_absolute() or ".." in raw_path.parts:
            rejected.append({"path": spec, "reason": "path_traversal_or_absolute"})
            continue
        cand = root / raw_path
        if cand.is_symlink():
            rejected.append({"path": spec, "reason": "symlink_blocked"})
            continue
        try:
            resolved = cand.resolve()
            rel = resolved.relative_to(root).as_posix()
        except ValueError:
            rejected.append({"path": spec, "reason": "outside_project_root"})
            continue
        if rel in seen_rel:
            continue
        seen_rel.add(rel)
        for chk_excl, chk_reason in (is_excl(rel), _is_snapshot_noise_rel_path(rel)):
            if chk_excl:
                rejected.append({"path": rel, "reason": chk_reason})
                break
        else:
            if any(fnmatch.fnmatch(rel, pat) for pat in blocked_globs):
                rejected.append({"path": rel, "reason": "policy_blocked_path"})
            elif not resolved.is_file():
                rejected.append({"path": rel, "reason": "not_a_regular_file"})
            elif len(accepted) >= max_files:
                rejected.append({"path": rel, "reason": "file_count_limit_exceeded"})
            else:
                try:
                    rb = resolved.read_bytes()
                except OSError:
                    rejected.append({"path": rel, "reason": "unreadable_file"})
                    continue
                if is_bin(rb):
                    rejected.append({"path": rel, "reason": "binary_content"})
                elif total_bytes + len(rb) > max_total_bytes:
                    rejected.append({"path": rel, "reason": "size_limit_exceeded"})
                else:
                    accepted.append(resolved)
                    total_bytes += len(rb)
    return accepted, rejected

def _parse_extra_attachments(attach_arg: Optional[str]) -> List[Path]:
    if not attach_arg:
        return []
    is_excl, is_bin = _mod("is_excluded_rel_path"), _mod("is_binary_bytes")
    paths: List[Path] = []
    for raw in str(attach_arg).split(","):
        if not (cleaned := raw.strip()):
            continue
        p = Path(cleaned).expanduser().resolve()
        if not p.is_file():
            raise BridgeError(f"Attachment file not found: {p}")
        for cand in (p.name, cleaned):
            excl, reason = is_excl(cand)
            if excl:
                raise BridgeError(f"Attachment '{cand}' blocked by security exclusion ({reason})")
        try:
            sample = p.read_bytes()[:8192]
        except OSError as exc:
            raise BridgeError(f"Cannot read attachment {p}: {exc}") from exc
        if is_bin(sample):
            raise BridgeError(f"Attachment '{p.name}' rejected: binary file")
        paths.append(p)
    return paths

def _create_single_bundle_attachment(task_id: str, attachments: Sequence[Path], bundle_dir: Path) -> Path:
    parts = [f"# AGY Sanitized Bundle ({task_id})\n\n"]
    for idx, src in enumerate(attachments, start=1):
        redacted, _, safe_name = _read_sanitized_utf8_text(Path(src), err_prefix="Attachment")
        parts.append(f"=== FILE {idx}: {safe_name} ===\n{redacted.rstrip()}\n\n")
    out_path = bundle_dir / f"agy-bundle-{_validate_task_id(task_id)}.txt"
    _atomic_write_text(out_path, "".join(parts))
    return out_path

class BundlePlan:
    __slots__ = ("mode", "inline_text", "upload_files", "inline_files", "bundled_files", "binary_files", "total_bytes", "inline_bytes", "bundled_bytes", "redaction_count")

    def __init__(self, *, mode: str, inline_text: str, upload_files: List[Path], inline_files: List[Path], bundled_files: List[Path], binary_files: List[Path], total_bytes: int, inline_bytes: int, bundled_bytes: int, redaction_count: int = 0) -> None:
        self.mode, self.inline_text, self.upload_files = mode, inline_text, upload_files
        self.inline_files, self.bundled_files, self.binary_files = inline_files, bundled_files, binary_files
        self.total_bytes, self.inline_bytes, self.bundled_bytes, self.redaction_count = total_bytes, inline_bytes, bundled_bytes, redaction_count

_HIGH_SIGNAL_CONFIG_EXTS = frozenset({".json", ".toml", ".yaml", ".yml", ".ini", ".cfg", ".conf", ".md", ".txt"})
_HIGH_SIGNAL_CONFIG_NAMES = frozenset({"pyproject.toml", "package.json", "cargo.toml", "go.mod", "makefile", "readme.md"})

def plan_bundle_attachments(
    files: Optional[Sequence[Union[str, Path]]], extra_text: str = "", *, cfg: Optional[Dict[str, Any]] = None,
    inline_max_bytes: int = DEFAULT_INLINE_TRANSPORT_BYTES, hybrid_small_file_bytes: int = DEFAULT_HYBRID_SMALL_FILE_BYTES,
    bundle_dir: Optional[Path] = None, task_id: str = "bundle",
) -> BundlePlan:
    is_excl, is_bin, redact = _mod("is_excluded_rel_path"), _mod("is_binary_bytes"), _mod("redact_text")
    raw_list = [Path(f) for f in (files or []) if f is not None and str(f).strip()]
    extra_bytes = len((extra_text or "").encode("utf-8"))
    if not raw_list:
        return BundlePlan(mode="none", inline_text="", upload_files=[], inline_files=[], bundled_files=[], binary_files=[], total_bytes=extra_bytes, inline_bytes=0, bundled_bytes=0, redaction_count=0)
    eff_inline_max = max(512, int(cfg["inline_payload_max_bytes"])) if (isinstance(cfg, dict) and cfg.get("inline_payload_max_bytes") is not None and inline_max_bytes == DEFAULT_INLINE_TRANSPORT_BYTES) else int(inline_max_bytes)
    eff_hybrid_small = max(256, int(cfg["hybrid_small_file_inline_bytes"])) if (isinstance(cfg, dict) and cfg.get("hybrid_small_file_inline_bytes") is not None and hybrid_small_file_bytes == DEFAULT_HYBRID_SMALL_FILE_BYTES) else int(hybrid_small_file_bytes)
    seen_paths, text_entries, binary_files, total_file_bytes, total_redactions = set(), [], [], 0, 0
    for raw_item in raw_list:
        resolved = raw_item.expanduser().resolve()
        if (key := str(resolved)) in seen_paths:
            continue
        seen_paths.add(key)
        if not resolved.is_file():
            raise BridgeError(f"Attachment file not found: {resolved}")
        is_bin_ext = False
        for cand in (resolved.name, str(raw_item)):
            excl, reason = is_excl(cand)
            if excl:
                if str(reason).startswith("binary_extension:"):
                    is_bin_ext = True
                    continue
                raise BridgeError(f"Attachment '{cand}' blocked by security exclusion ({reason})")
        if is_bin_ext:
            with contextlib.suppress(OSError):
                total_file_bytes += resolved.stat().st_size
            binary_files.append(resolved)
            continue
        try:
            rb = resolved.read_bytes()
        except OSError as exc:
            raise BridgeError(f"Cannot read attachment {resolved.name}: {exc}") from exc
        total_file_bytes += len(rb)
        if is_bin(rb):
            binary_files.append(resolved)
            continue
        try:
            decoded = rb.decode("utf-8")
        except UnicodeDecodeError:
            binary_files.append(resolved)
            continue
        redacted, r_cnt = redact(decoded)
        total_redactions += r_cnt
        redacted = _HOST_ABS_PATH_RE.sub("<REDACTED_HOST_PATH>", redacted)
        safe_name = Path(resolved.name).name
        block = f"[BEGIN INLINE ATTACHMENT: {safe_name}]\n{redacted.rstrip()}\n[END INLINE ATTACHMENT: {safe_name}]"
        text_entries.append({
            "idx": len(text_entries), "path": resolved, "name": safe_name, "redacted": redacted,
            "block": block, "block_bytes": len(block.encode("utf-8")),
            "is_high_signal": safe_name.lower() in _HIGH_SIGNAL_CONFIG_NAMES or resolved.suffix.lower() in _HIGH_SIGNAL_CONFIG_EXTS,
        })
    total_text_payload = sum(int(e["block_bytes"]) for e in text_entries) + extra_bytes
    if not text_entries and binary_files:
        return BundlePlan(mode="upload-only", inline_text="", upload_files=list(binary_files), inline_files=[], bundled_files=[], binary_files=list(binary_files), total_bytes=total_file_bytes + extra_bytes, inline_bytes=0, bundled_bytes=0, redaction_count=total_redactions)
    if total_text_payload <= eff_inline_max:
        return BundlePlan(
            mode="hybrid-single-bundle" if binary_files else "all-inline",
            inline_text="\n\n".join(e["block"] for e in text_entries), upload_files=list(binary_files),
            inline_files=[e["path"] for e in text_entries], bundled_files=[], binary_files=list(binary_files),
            total_bytes=(total_file_bytes + extra_bytes) if binary_files else total_text_payload,
            inline_bytes=sum(int(e["block_bytes"]) for e in text_entries), bundled_bytes=0, redaction_count=total_redactions,
        )
    inline_budget = min(eff_hybrid_small, max(0, eff_inline_max - extra_bytes))
    ranked = sorted(text_entries, key=lambda e: (0 if e["is_high_signal"] else 1, int(e["block_bytes"]), int(e["idx"])))
    chosen, used_inline_bytes = set(), 0
    for item in ranked:
        if len(chosen) + 1 >= len(text_entries):
            break
        if used_inline_bytes + int(item["block_bytes"]) <= inline_budget:
            chosen.add(int(item["idx"]))
            used_inline_bytes += int(item["block_bytes"])
    inline_entries = [e for e in text_entries if int(e["idx"]) in chosen]
    bundled_entries = [e for e in text_entries if int(e["idx"]) not in chosen]
    upload_files: List[Path] = []
    bundled_bytes = 0
    if bundled_entries:
        import tempfile
        safe_tid = _validate_task_id(task_id or "bundle")
        content = f"# AGY Sanitized Bundle ({safe_tid})\n\n" + "".join(f"=== FILE {i}: {it['name']} ===\n{it['redacted'].rstrip()}\n\n" for i, it in enumerate(bundled_entries, 1))
        bundled_bytes = len(content.encode("utf-8"))
        if bundle_dir is not None:
            Path(bundle_dir).mkdir(parents=True, exist_ok=True)
            bpath = Path(bundle_dir) / f"agy-bundle-{safe_tid}.txt"
        else:
            fd, tmp_name = tempfile.mkstemp(prefix=f"agy-bundle-{safe_tid}-", suffix=".txt")
            os.close(fd)
            bpath = Path(tmp_name)
        _atomic_write_text(bpath, content)
        upload_files.append(bpath)
    upload_files.extend(binary_files)
    return BundlePlan(mode="hybrid-single-bundle", inline_text="\n\n".join(e["block"] for e in inline_entries), upload_files=upload_files, inline_files=[e["path"] for e in inline_entries], bundled_files=[e["path"] for e in bundled_entries], binary_files=list(binary_files), total_bytes=total_file_bytes + extra_bytes, inline_bytes=used_inline_bytes, bundled_bytes=bundled_bytes, redaction_count=total_redactions)

def _prepare_browser_relay_payload(
    *, root: Path, task_id: str, prompt_text: str, inbox_meta: Dict[str, Any], extra_attachments: Sequence[Path],
    transport: str = "compat", inline_max_bytes: int = DEFAULT_INLINE_TRANSPORT_BYTES, project_dir: Optional[Union[str, Path]] = None,
    files: Sequence[str] = (), instructions_override: Optional[str] = None, writeback_mode: str = "dom",
    remote_name: Optional[str] = None, sync_repo: Optional[str] = None, allow_dirty: bool = False,
    bundle_tmp_dir: Optional[Path] = None, snapshots_root: Optional[Path] = None, prefer_gem_slots: bool = True,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    norm_t = (transport or "compat").strip().lower()
    if norm_t == "github-mcp":
        gh = _mod("github_mcp")
        target_proj = Path(project_dir).expanduser().resolve() if project_dir else Path.cwd().resolve()
        try:
            repo_info = gh.inspect_github_repo(target_proj, remote_name=remote_name)
            gh.verify_github_mcp_eligibility(repo_info, sync_repo=sync_repo, allow_dirty=allow_dirty, writeback_mode=writeback_mode, target_files=files)
            instr = (instructions_override or "").strip()
            if not instr:
                m = re.search(r"## Instructions\n\n([\s\S]*?)(?=\n## (?:Sanitized|Extra Context|Output Contract)\b|$)", prompt_text)
                instr = m.group(1).strip() if m else prompt_text
            mcp_prompt = gh.build_github_mcp_prompt(task_id=task_id, instructions=instr, repo_info=repo_info, files=files, writeback_mode=writeback_mode, sync_repo=sync_repo, outbox_rel=f"02_OUTBOX/{task_id}.result.md")
        except gh.GitHubMCPError as exc:
            raise BridgeError(f"GitHub MCP transport blocked: {exc}") from exc
        return {"task_text": mcp_prompt, "snapshot_path": None, "extra_attachments": [], "attachment_mode": "github-mcp", "transport": "github-mcp", "repo_info": repo_info}
    snap = _resolve_relay_snapshot_path(root, task_id, inbox_meta, snapshots_root=snapshots_root, prefer_gem_slots=prefer_gem_slots)
    extras = list(extra_attachments)
    all_att = ([snap] if snap is not None else []) + extras
    if norm_t in ("auto", "inline"):
        eff_max = max(512, int(cfg["inline_payload_max_bytes"])) if (isinstance(cfg, dict) and cfg.get("inline_payload_max_bytes") is not None and inline_max_bytes == DEFAULT_INLINE_TRANSPORT_BYTES) else int(inline_max_bytes)
        raw_bytes = len(prompt_text.encode("utf-8"))
        if not extras and (raw_bytes <= eff_max or norm_t == "inline"):
            return {"task_text": prompt_text, "snapshot_path": None, "extra_attachments": [], "attachment_mode": "inline" if snap is not None else "none", "transport": "inline"}
        if (extras and raw_bytes <= eff_max) or all_att:
            base = prompt_text if (extras and raw_bytes <= eff_max) else _build_harness_task_text(prompt_text, snap)
            plan = plan_bundle_attachments(extras if (extras and raw_bytes <= eff_max) else all_att, extra_text=base, cfg=cfg, inline_max_bytes=eff_max, bundle_dir=bundle_tmp_dir, task_id=task_id)
            comb = f"{base}\n\n{plan.inline_text}" if plan.inline_text else base
            if extras and raw_bytes <= eff_max and (plan.mode == "all-inline" or not plan.upload_files):
                return {"task_text": comb, "snapshot_path": None, "extra_attachments": [], "attachment_mode": plan.mode if plan.mode != "none" else "inline", "transport": "inline", "bundle_plan": plan}
            if extras and raw_bytes <= eff_max and norm_t == "inline" and len(plan.upload_files) == 1 and not plan.binary_files:
                sz = plan.upload_files[0].stat().st_size if plan.upload_files[0].is_file() else 0
                if len(comb.encode("utf-8")) + sz <= eff_max:
                    blk, _ = build_inline_attachment_fallback([plan.upload_files[0]], max_bytes=eff_max)
                    return {"task_text": comb + blk, "snapshot_path": None, "extra_attachments": [], "attachment_mode": "inline", "transport": "inline"}
            return {"task_text": comb, "snapshot_path": plan.upload_files[0] if plan.upload_files else None, "extra_attachments": plan.upload_files[1:] if len(plan.upload_files) > 1 else [], "attachment_mode": plan.mode, "transport": "bundle" if plan.upload_files else "inline", "bundle_plan": plan}
    if len(all_att) >= 2 and bundle_tmp_dir is not None:
        return {"task_text": _build_harness_task_text(prompt_text, snap), "snapshot_path": _create_single_bundle_attachment(task_id, all_att, bundle_tmp_dir), "extra_attachments": [], "attachment_mode": "single_bundle", "transport": "bundle"}
    return {"task_text": _build_harness_task_text(prompt_text, snap) if all_att else prompt_text, "snapshot_path": snap, "extra_attachments": extras, "attachment_mode": "file" if all_att else "none", "transport": "compat" if norm_t == "compat" else ("bundle" if all_att else "inline")}

def _should_use_warm_pool(*, explicit_warm: bool = False, cold: bool = False) -> bool:
    if cold or (os.environ.get("AGY_BRIDGE_WARM_POOL", "1") == "0" and not explicit_warm):
        return False
    ego_fn = getattr(_mod("web_relay"), "relay_via_ego_browser", None)
    return ego_fn is not None and (explicit_warm or getattr(ego_fn, "__module__", "") == "web_relay")

def _relay_via_ego_browser(
    task_id: str, task_text: str, snapshot_path: Optional[Path], extra_attachments: Sequence[Path],
    assets_out_dir: Optional[Path], gemini_url: str, model: str = "4 Neon", thinking: str = "High",
    timeout: int = 240, tool_mode: str = "", *, use_warm_pool: Optional[bool] = None,
    cold: bool = False, strict_warm_pool: bool = False, pool_size: Optional[int] = None,
) -> Tuple[str, Dict[str, Any]]:
    wr = _mod("web_relay")
    if not hasattr(wr, "relay_via_ego_browser"):
        raise BridgeError("web_relay.relay_via_ego_browser is not available")
    res: Optional[Dict[str, Any]] = None
    channel_label = "ego-browser"
    if _should_use_warm_pool(explicit_warm=bool(use_warm_pool), cold=cold):
        rd = _mod("relay_daemon")
        try:
            res = rd.relay_via_warm_pool(task_id=task_id, task_text=task_text, snapshot_path=snapshot_path, extra_attachments=extra_attachments, assets_out_dir=assets_out_dir, gemini_url=gemini_url, model=model, thinking=thinking, timeout=timeout, tool_mode=tool_mode, pool_size=pool_size)
            channel_label = "ego-browser-warm"
        except (rd.RelayDaemonAuthError, rd.RelayDaemonUploadError, rd.RelayDaemonTimeoutError) as exc:
            _raise_relay_error(exc)
        except rd.RelayDaemonError as exc:
            if strict_warm_pool:
                _raise_relay_error(exc)
            res = None
    if res is None:
        try:
            res = wr.relay_via_ego_browser(task_id=task_id, task_text=task_text, snapshot_path=snapshot_path, extra_attachments=extra_attachments, assets_out_dir=assets_out_dir, gemini_url=gemini_url, model=model, thinking=thinking, timeout=timeout, tool_mode=tool_mode)
        except wr.WebRelayError as exc:
            _raise_relay_error(exc)
    rows = [("Gemini URL", gemini_url), ("Model", str(res.get("selected_model", model))), ("Fallback Used", str(res.get("fallback_used", False))), ("Latency", f"{res.get('latency_s', 0.0)}s")]
    return _format_result_md(task_id, str(res.get("result_md") or ""), channel_label, rows), res

def _reset_dynamic_gem_slots(root: Path, remote: str, sync: bool) -> List[Path]:
    sdir = root / "06_GEM_SLOTS"
    sdir.mkdir(parents=True, exist_ok=True)
    paths = []
    for name in GEM_DYNAMIC_SLOT_FILES:
        p = sdir / name
        _atomic_write_text(p, GEM_IDLE_PLACEHOLDERS[name])
        paths.append(p)
    if sync:
        _rclone_mkdir(f"{remote}/06_GEM_SLOTS")
        for p in paths:
            _rclone_copyto(str(p), f"{remote}/06_GEM_SLOTS/{p.name}")
    return paths

def cmd_init(args: argparse.Namespace) -> Dict[str, Any]:
    root, remote = resolve_bridge_root(args.bridge_root), resolve_remote(args.remote)
    sync, skip_r = _resolve_effective_sync(args, remote, allow_fallback=True)
    _ensure_local_dirs(root)
    protocol_path, lease_path, manifest_path = root / "00_STATE" / "PROTOCOL.md", root / "00_STATE" / "LEASE.json", root / "00_STATE" / "MANIFEST.json"
    scheduled_path, gem_dir = root / "05_SCHEDULED" / "SCHEDULED_TEMPLATES.md", root / "06_GEM_SLOTS"
    if sync:
        for d in BUS_DIRS:
            _rclone_mkdir(f"{remote}/{d}")
        if not args.force:
            _rclone_pull_if_newer(f"{remote}/00_STATE/LEASE.json", lease_path)
            _rclone_pull_if_newer(f"{remote}/00_STATE/MANIFEST.json", manifest_path)
    _atomic_write_text(protocol_path, PROTOCOL_MD)
    if args.force or not lease_path.is_file():
        _atomic_write_json(lease_path, _default_lease())
    if args.force or not manifest_path.is_file():
        _atomic_write_json(manifest_path, _default_manifest())
    _atomic_write_text(scheduled_path, SCHEDULED_TEMPLATES_MD)
    gem_proto = gem_dir / "01_PROTOCOL.txt"
    _atomic_write_text(gem_proto, PROTOCOL_MD)
    slot_paths = [gem_proto]
    for sname in GEM_DYNAMIC_SLOT_FILES:
        sp = gem_dir / sname
        if args.force or not sp.is_file():
            _atomic_write_text(sp, GEM_IDLE_PLACEHOLDERS[sname])
        slot_paths.append(sp)
    if sync:
        _rclone_copy_dir(root / "00_STATE", f"{remote}/00_STATE")
        _rclone_copyto(str(scheduled_path), f"{remote}/05_SCHEDULED/SCHEDULED_TEMPLATES.md")
        for sp in slot_paths:
            _rclone_copyto(str(sp), f"{remote}/06_GEM_SLOTS/{sp.name}")
    out: Dict[str, Any] = {"status": "OK", "command": "init", "bridge_root": str(root), "remote": remote, "synced": sync, "folders": [str(root / d) for d in BUS_DIRS], "scheduled_templates": str(scheduled_path), "gem_slots": [str(p) for p in slot_paths]}
    if skip_r:
        out["sync_skipped_reason"] = skip_r
    return out

def cmd_status(args: argparse.Namespace) -> Dict[str, Any]:
    root, remote = resolve_bridge_root(args.bridge_root), resolve_remote(args.remote)
    sync, skip_r = _resolve_effective_sync(args, remote, allow_fallback=True)
    _ensure_local_dirs(root)
    lp, mp = root / "00_STATE" / "LEASE.json", root / "00_STATE" / "MANIFEST.json"
    if sync:
        _rclone_pull_if_newer(f"{remote}/00_STATE/LEASE.json", lp)
        _rclone_pull_if_newer(f"{remote}/00_STATE/MANIFEST.json", mp)
    lease, manifest = _read_json(lp, default=_default_lease()), _read_json(mp, default=_default_manifest())
    out: Dict[str, Any] = {
        "status": "OK", "command": "status", "bridge_root": str(root), "remote": remote, "synced": sync, "lease": lease,
        "manifest_summary": {k: manifest.get(k, 0) for k in ("total_tasks", "completed_tasks", "cumulative_estimated_saved_tokens")},
        "pending_inbox": sorted(p.stem for p in (root / "01_INBOX").glob("*.md")),
        "pending_outbox": sorted(p.name for p in (root / "02_OUTBOX").glob("*.result.md")),
    }
    if skip_r:
        out["sync_skipped_reason"] = skip_r
    return out

def cmd_unlock(args: argparse.Namespace) -> Dict[str, Any]:
    root, remote = resolve_bridge_root(args.bridge_root), resolve_remote(args.remote)
    sync, skip_r = _resolve_effective_sync(args, remote, allow_fallback=True)
    _ensure_local_dirs(root)
    with _bridge_state_lock(root):
        lp = root / "00_STATE" / "LEASE.json"
        prev, new_lease = _read_json(lp, default=_default_lease()), _default_lease()
        new_lease.update({"previous_holder": prev.get("holder"), "previous_task_id": prev.get("task_id"), "unlocked_at": _utc_now_iso(), "unlock_reason": args.reason or "manual_unlock"})
        _atomic_write_json(lp, new_lease)
        if sync:
            _rclone_mkdir(f"{remote}/00_STATE")
            _rclone_copyto(str(lp), f"{remote}/00_STATE/LEASE.json")
        reset_paths = _reset_dynamic_gem_slots(root, remote, sync)
    out: Dict[str, Any] = {"status": "OK", "command": "unlock", "bridge_root": str(root), "remote": remote, "synced": sync, "lease": new_lease, "gem_slots_reset": [str(p) for p in reset_paths]}
    if skip_r:
        out["sync_skipped_reason"] = skip_r
    return out

def _is_snapshot_noise_rel_path(rel_path: str) -> Tuple[bool, str]:
    import fnmatch
    norm = rel_path.replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    if not (norm := norm.lstrip("/")):
        return True, "empty_path"
    parts = [p for p in norm.split("/") if p]
    for p in parts:
        if p in SNAPSHOT_EXCLUDED_DIRS:
            return True, f"excluded_dir:{p}"
    low = parts[-1].lower()
    if low in SNAPSHOT_EXCLUDED_FILE_NAMES:
        return True, f"excluded_noise_file:{parts[-1]}"
    for pat in SNAPSHOT_EXCLUDED_FILE_GLOBS:
        if fnmatch.fnmatch(low, pat):
            return True, f"excluded_noise_pattern:{pat}"
    return False, ""

def _build_project_snapshot(*, project_dir: Path, snapshots_root: Path, file_specs: Optional[Sequence[str]] = None, include_diff: bool = False, max_snapshot_kb: int = 512):
    build_snap, parse_specs, is_excl = _mod("build_clean_snapshot"), _mod("parse_file_specs"), _mod("is_excluded_rel_path")
    resolved_proj = Path(project_dir).expanduser().resolve()
    if not resolved_proj.is_dir():
        return build_snap(project_dir=project_dir, snapshots_root=snapshots_root, file_specs=file_specs, include_diff=include_diff, max_snapshot_kb=max_snapshot_kb)
    parsed_specs = parse_specs(file_specs)
    excluded_records, excluded_roots, kept_specs = [], [], []
    if parsed_specs:
        for spec in parsed_specs:
            rp = Path(spec)
            res_p = rp.resolve() if rp.is_absolute() else (resolved_proj / rp).resolve()
            try:
                rel = res_p.relative_to(resolved_proj).as_posix()
            except ValueError:
                kept_specs.append(spec)
                continue
            ne, nr = _is_snapshot_noise_rel_path(rel)
            if ne:
                excluded_records.append({"path": rel, "reason": nr})
            else:
                kept_specs.append(spec)
    else:
        rsnaps = Path(snapshots_root).expanduser().resolve()
        skip_roots = [c for c in (rsnaps, rsnaps.parent) if c != resolved_proj and (c == resolved_proj or str(c).startswith(str(resolved_proj) + os.sep))]
        for dirpath, dirnames, filenames in os.walk(resolved_proj, followlinks=False):
            cur = Path(dirpath)
            kept_dirs = []
            for d in sorted(dirnames):
                dp = cur / d
                if d in SNAPSHOT_EXCLUDED_DIRS:
                    excluded_roots.append(dp)
                    excluded_records.append({"path": dp.relative_to(resolved_proj).as_posix(), "reason": f"excluded_dir:{d}"})
                    continue
                dr = dp.resolve()
                if any(dr == sr or sr in dr.parents for sr in skip_roots):
                    continue
                kept_dirs.append(d)
            dirnames[:] = kept_dirs
            for fname in sorted(filenames):
                fp = cur / fname
                rel = fp.relative_to(resolved_proj).as_posix()
                if fp.is_symlink():
                    excluded_records.append({"path": rel, "reason": "symlink_skipped"})
                    continue
                for excl_flag, reason in (_is_snapshot_noise_rel_path(rel), is_excl(rel)):
                    if excl_flag:
                        excluded_records.append({"path": rel, "reason": reason})
                        break
                else:
                    kept_specs.append(rel)
        kept_specs.sort()
    empty_marker = not kept_specs
    res = build_snap(project_dir=resolved_proj, snapshots_root=snapshots_root, file_specs=(["."] if empty_marker else kept_specs), include_diff=include_diff, max_snapshot_kb=max_snapshot_kb, exclude_roots=excluded_roots or None)
    if empty_marker:
        res.excluded_files = [item for item in res.excluded_files if item.get("path") != "."]
    if excluded_records:
        res.excluded_files.extend(excluded_records)
        if res.meta_path and res.meta_path.is_file():
            with contextlib.suppress(Exception):
                meta = json.loads(res.meta_path.read_text(encoding="utf-8"))
                if isinstance(meta, dict):
                    meta["excluded_files_count"] = len(res.excluded_files)
                    meta["excluded_files"] = res.excluded_files[:200]
                    _atomic_write_text(res.meta_path, json.dumps(meta, indent=2, ensure_ascii=False) + "\n")
    return res

def _load_context_bundle_inputs(root: Path, snapshots_root: Path, *, project: Optional[str], files: Optional[Sequence[str]], diff: bool, max_snapshot_kb: int, extra_context: Optional[str], from_brain: Optional[str], brain_max_kb: int, brain_turns: int, need_snapshot: bool = True) -> Dict[str, Any]:
    snap_res, repo_name, snap_txt, diff_txt, extra_txt, snap_bytes, diff_bytes, red_cnt = None, None, "", "", "", 0, 0, 0
    if need_snapshot:
        if project:
            snap_res = _build_project_snapshot(project_dir=Path(project), snapshots_root=snapshots_root, file_specs=list(files) if files else None, include_diff=bool(diff), max_snapshot_kb=int(max_snapshot_kb))
            repo_name, snap_txt, diff_txt, snap_bytes, diff_bytes, red_cnt = snap_res.repo_name, snap_res.snapshot_text, snap_res.diff_text, snap_res.snapshot_bytes, snap_res.diff_bytes, snap_res.redaction_count
        elif files or diff:
            raise BridgeError("--files and --diff require --project <repo_dir>")
        if extra_context:
            extra_txt, er = _load_extra_context_text(extra_context)
            red_cnt += er
    elif project:
        repo_name = Path(project).expanduser().resolve().name
    if from_brain:
        bh_mod = _mod("brain_handoff")
        try:
            bh = bh_mod.build_brain_handoff(from_brain, project_dir=project, max_bytes=int(brain_max_kb or 16) * 1024, max_turns=int(brain_turns or 6))
        except bh_mod.BrainHandoffError as exc:
            raise BridgeError(f"Brain handoff failed: {exc}") from exc
        extra_txt = (extra_txt.rstrip() + "\n\n" + bh["handoff_md"]).strip() if extra_txt.strip() else bh["handoff_md"]
        red_cnt += int(bh.get("redaction_count") or 0)
    return {"snapshot_res": snap_res, "repo_name": repo_name, "snapshot_text": snap_txt, "diff_text": diff_txt, "extra_text": extra_txt, "snapshot_bytes": snap_bytes, "diff_bytes": diff_bytes, "redaction_count": red_cnt}

def cmd_pack(args: argparse.Namespace) -> Dict[str, Any]:
    root, remote = resolve_bridge_root(args.bridge_root), resolve_remote(args.remote)
    sync, skip_r = _resolve_effective_sync(args, remote, allow_fallback=True)
    _ensure_local_dirs(root)
    with _bridge_state_lock(root):
        lp, mp = root / "00_STATE" / "LEASE.json", root / "00_STATE" / "MANIFEST.json"
        if sync:
            _rclone_pull_if_newer(f"{remote}/00_STATE/LEASE.json", lp)
            _rclone_pull_if_newer(f"{remote}/00_STATE/MANIFEST.json", mp)
        lease = _read_json(lp, default=_default_lease())
        holder = lease.get("holder", "idle")
        if holder != "idle" and not args.force:
            raise BridgeError(f"Lease is currently held by '{holder}' for task '{lease.get('task_id')}'. Run `agy-bridge collect --task-id ...` or `agy-bridge unlock` first (or pass --force).")
        ctx = _load_context_bundle_inputs(
            root, root / "04_SNAPSHOTS", project=args.project, files=args.files, diff=bool(args.diff), max_snapshot_kb=args.max_snapshot_kb,
            extra_context=getattr(args, "extra_context", None), from_brain=getattr(args, "from_brain", None),
            brain_max_kb=int(getattr(args, "brain_max_kb", 16) or 16), brain_turns=int(getattr(args, "brain_turns", 6) or 6),
        )
        task_id = _validate_task_id(_generate_task_id(args.type))
        red_instr, ir = _mod("redact_text")(args.instructions)
        red_cnt, synthetic = ctx["redaction_count"] + ir, _effective_synthetic(bool(getattr(args, "synthetic", False)))
        prelim = _build_inbox_document(task_id, args.type, args.title, args.model, args.thinking, red_instr, 0, ctx["repo_name"], ctx["snapshot_text"], ctx["diff_text"], ctx["extra_text"], synthetic)
        est_saved = _estimate_saved_tokens(ctx["snapshot_bytes"], ctx["diff_bytes"], len(prelim.encode("utf-8")), args.type, context_text=prelim)
        inbox_doc = _build_inbox_document(task_id, args.type, args.title, args.model, args.thinking, red_instr, est_saved, ctx["repo_name"], ctx["snapshot_text"], ctx["diff_text"], ctx["extra_text"], synthetic)
        now_iso = _utc_now_iso()
        agy_lease = {"version": BRIDGE_VERSION, "holder": "agy", "task_id": task_id, "task_type": args.type, "model": args.model, "thinking": args.thinking, "locked_at": now_iso, "updated_at": now_iso, "forced_override": bool(args.force and holder != "idle"), "note": "Packing task into 01_INBOX and 06_GEM_SLOTS"}
        _atomic_write_json(lp, agy_lease)
        inbox_path = _ensure_within(root / "01_INBOX", root / "01_INBOX" / f"{task_id}.md")
        _atomic_write_text(inbox_path, inbox_doc)
        has_snap, has_diff, has_extra = bool(ctx["snapshot_text"].strip()), bool(ctx["diff_text"].strip()), bool(ctx["extra_text"].strip())
        gem_dir = root / "06_GEM_SLOTS"
        gem_proto = gem_dir / "01_PROTOCOL.txt"
        proto_new = not gem_proto.is_file()
        if proto_new:
            _atomic_write_text(gem_proto, PROTOCOL_MD)
        act_slot = _build_active_task_slot(task_id, args.type, args.title, args.model, args.thinking, red_instr, est_saved, ctx["repo_name"], has_snap, has_diff, has_extra, synthetic)
        nl = lambda s: s if s.endswith("\n") else s + "\n"
        slot_contents = {
            "02_ACTIVE_TASK.txt": nl(act_slot),
            "03_CODE_SNAPSHOT.txt": nl(ctx["snapshot_text"]) if has_snap else GEM_IDLE_PLACEHOLDERS["03_CODE_SNAPSHOT.txt"],
            "04_LATEST_DIFF.txt": nl(ctx["diff_text"]) if has_diff else "(no diff requested)\n",
            "05_CONTEXT_EXTRA.txt": nl(ctx["extra_text"]) if has_extra else GEM_IDLE_PLACEHOLDERS["05_CONTEXT_EXTRA.txt"],
        }
        updated_slots = []
        for sname in GEM_DYNAMIC_SLOT_FILES:
            sp = gem_dir / sname
            _atomic_write_text(sp, slot_contents[sname])
            updated_slots.append(sp)
        gem_lease = {**agy_lease, "holder": "gemini", "updated_at": _utc_now_iso(), "note": "Waiting for Gemini / relay to write 02_OUTBOX/<taskId>.result.md"}
        _atomic_write_json(lp, gem_lease)
        snap_res = ctx["snapshot_res"]
        if sync:
            for sub in ("00_STATE", "01_INBOX", "04_SNAPSHOTS", "06_GEM_SLOTS"):
                _rclone_mkdir(f"{remote}/{sub}")
            if snap_res and snap_res.snapshot_dir:
                _rclone_copy_dir(snap_res.snapshot_dir, f"{remote}/04_SNAPSHOTS/{snap_res.repo_name}")
            _rclone_copyto(str(inbox_path), f"{remote}/01_INBOX/{task_id}.md")
            if proto_new:
                _rclone_copyto(str(gem_proto), f"{remote}/06_GEM_SLOTS/01_PROTOCOL.txt")
            for sp in updated_slots:
                _rclone_copyto(str(sp), f"{remote}/06_GEM_SLOTS/{sp.name}")
            _rclone_copyto(str(lp), f"{remote}/00_STATE/LEASE.json")
        _record_telemetry_event(root, event_type="pack", task_id=task_id, task_type=args.type, repo_name=ctx["repo_name"] or "", channel="pack", web_model=args.model, thinking_level=args.thinking, raw_input_bytes=len(inbox_doc.encode("utf-8")), raw_input_tokens_est=_estimate_text_tokens(inbox_doc), condensed_result_bytes=0, condensed_result_tokens_est=0, latency_s=0.0, status="ok", synthetic=synthetic, note=args.title, **_extract_correlation_kwargs(args))
        out: Dict[str, Any] = {
            "status": "OK", "command": "pack", "taskId": task_id, "type": args.type, "title": args.title, "model": args.model, "thinking": args.thinking, "synthetic": synthetic,
            "inbox_path": str(inbox_path), "snapshot_dir": str(snap_res.snapshot_dir) if snap_res and snap_res.snapshot_dir else None,
            "included_files": len(snap_res.included_files) if snap_res else 0, "excluded_files": len(snap_res.excluded_files) if snap_res else 0,
            "extra_context_bytes": len(ctx["extra_text"].encode("utf-8")) if has_extra else 0, "redaction_count": red_cnt, "estimated_saved_tokens": est_saved,
            "synced": sync, "gem_slots_updated": [str(p) for p in updated_slots], "web_gemini_prompt": _build_web_gemini_prompt(task_id, args.title, has_snap, has_diff, has_extra),
            "lease": gem_lease,
            "next_steps": [f"agy-bridge relay --task-id {task_id} --mode auto", f"agy-bridge pull-doc --task-id {task_id} --latest --collect", f"agy-bridge submit --task-id {task_id} --clipboard", f"agy-bridge collect --task-id {task_id}"],
        }
        if skip_r:
            out["sync_skipped_reason"] = skip_r
        return out

def _read_user_guard_config_raw() -> Dict[str, Any]:
    return load_guard_config_file()

def _effective_local_llm_auto(cfg: Optional[Dict[str, Any]]) -> Optional[bool]:
    raw = os.environ.get("AGY_BRIDGE_LOCAL_LLM_AUTO", "").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return bool(cfg["local_llm_auto"]) if (isinstance(cfg, dict) and cfg.get("local_llm_auto") is not None) else None

def _apply_poteto_preset_if_active(instructions: str, *, preset: Optional[str], compact: Optional[bool], task_type: str, cfg: Optional[Dict[str, Any]] = None) -> Tuple[str, Optional[str], bool]:
    eff_cfg = cfg if isinstance(cfg, dict) else {}
    if preset is None and compact is None and not bool(eff_cfg.get("compact_output_default", False)):
        return instructions, None, False
    eff_compact = True if compact is None else bool(compact)
    pp = _mod("prompt_presets")
    if pp is not None and hasattr(pp, "apply_poteto_preset"):
        return pp.apply_poteto_preset(instructions, preset=preset, compact=eff_compact, task_type=task_type), preset, eff_compact
    parts = [instructions.rstrip()]
    if preset:
        parts.append(f"\n[POTETO PRESET: {preset}]\nState end-state wish, constraints, exact file:line symbols, and VERIFY commands.")
    if eff_compact and "[COMPACT OUTPUT CONTRACT]" not in instructions:
        parts.append("\n[COMPACT OUTPUT CONTRACT]\n- Cite exact file:line + symbol. No filler/greetings.\n- Use terse bullets or minimal diffs and end with `VERIFY:` commands.")
    return "\n".join(parts).strip(), preset, eff_compact

_GENERIC_AUTO_LABELS = frozenset({"", "auto", "default", "\u81ea\u52a8", "\u81ea\u52d5"})

def _estimate_reingest_saved_tokens(original_md: str, digest_md: str, saved_chars: int) -> int:
    if saved_chars <= 0 or (orig_tok := _estimate_text_tokens(original_md)) <= 0:
        return 0
    delta = orig_tok - _estimate_text_tokens(digest_md)
    return min(orig_tok, max(1, delta if delta > 0 else max(1, (int(saved_chars) + 3) // 4)))

def _resolve_effective_used_model(requested_model: Optional[str], reported_model: Optional[str]) -> Tuple[str, bool, str]:
    req, rep = str(requested_model or "").strip(), str(reported_model or "").strip()
    if req.lower() not in _GENERIC_AUTO_LABELS:
        if rep.lower() in _GENERIC_AUTO_LABELS:
            return req, bool(rep), rep
        return (rep, False, rep) if rep.lower() == req.lower() else (rep, True, rep)
    return (rep or req or "auto"), False, rep

def _derive_pool_name(channel: Optional[str]) -> str:
    ch = str(channel or "").strip().lower()
    return ch if ch in ("local-llm", "http-api", "response-cache") else "web-gemini"

def _telemetry_extra_kwargs(*, channel: str, cdp_meta: Optional[Mapping[str, Any]], preset: Optional[str], reingest_saved_tokens: int, local_tokens: Optional[int] = None) -> Dict[str, Any]:
    extra: Dict[str, Any] = {"pool": _derive_pool_name(channel)}
    if reingest_saved_tokens > 0:
        extra["reingest_saved_tokens_est"] = int(reingest_saved_tokens)
    if preset:
        extra["preset"] = str(preset)
    if local_tokens is not None and channel == "local-llm":
        extra["local_llm_tokens_est"] = int(local_tokens)
    if isinstance(cdp_meta, Mapping):
        for k in ("account_index", "cascade_hops"):
            if cdp_meta.get(k) is not None:
                with contextlib.suppress(TypeError, ValueError):
                    extra[k] = int(cdp_meta[k])
    return extra

def _compact_reingest_if_needed(result_md: str, *, result_path: Path, full_stdout: bool, cfg: Optional[Dict[str, Any]] = None) -> Tuple[str, int]:
    eff_cfg = cfg if isinstance(cfg, dict) else {}
    reingest_mode = str(eff_cfg.get("reingest_mode") or "structured_digest").strip().lower()
    try:
        max_chars = max(500, int(eff_cfg.get("reingest_max_chars") or 6000))
    except (TypeError, ValueError):
        max_chars = 6000
    if full_stdout or reingest_mode == "full":
        return result_md, 0
    pp = _mod("prompt_presets")
    if pp is not None and hasattr(pp, "compact_for_agy_reingest"):
        comp = pp.compact_for_agy_reingest(result_md, result_path=str(result_path), max_chars=max_chars, mode=reingest_mode)
        return str(comp.get("text") or result_md), int(comp.get("saved_chars") or 0)
    if len(result_md) <= max_chars:
        return result_md, 0
    headings = [ln.strip() for ln in result_md.splitlines() if ln.lstrip().startswith(("# ", "## "))][:20]
    head = result_md[: min(2400, max(200, int(max_chars * 0.45)))].rstrip()
    tail = result_md[-min(1200, max(120, int(max_chars * 0.25))):].lstrip()
    idx_block = ("## Headings\n" + "\n".join(f"- {h}" for h in headings) + "\n\n") if headings else ""
    digest = f"{head}\n\n...\n\n{idx_block}## Tail Excerpt\n{tail}\n\n[Full output archived at {result_path}]\n"
    return digest, max(0, len(result_md) - len(digest))

def _resolve_configured_account_urls(cfg: Optional[Dict[str, Any]]) -> List[Tuple[Optional[int], str]]:
    eff_cfg = cfg if isinstance(cfg, dict) else {}
    pr = _mod("pool_router")
    if pr is not None and hasattr(pr, "resolve_account_urls"):
        return list(pr.resolve_account_urls(eff_cfg))
    wr = _mod("web_relay")
    out, seen = [], set()
    for raw_url in eff_cfg.get("gemini_account_urls") or []:
        if (u := str(raw_url or "").strip()) and u not in seen:
            seen.add(u)
            out.append((wr._extract_account_index(u) if hasattr(wr, "_extract_account_index") else None, u))
    for raw_idx in eff_cfg.get("gemini_account_indices") or []:
        with contextlib.suppress(TypeError, ValueError):
            idx = int(raw_idx)
            u = f"https://gemini.google.com/u/{idx}/app"
            if u not in seen:
                seen.add(u)
                out.append((idx, u))
    return out or [(None, DEFAULT_GEMINI_APP_URL)]

def _check_http_api_pool_status(cfg: Optional[Dict[str, Any]]) -> Tuple[bool, Dict[str, Any]]:
    eff_cfg = cfg if isinstance(cfg, dict) else {}
    pr = _mod("pool_router")
    if pr is not None and hasattr(pr, "check_http_api_available"):
        return pr.check_http_api_available(eff_cfg)
    enabled = bool(eff_cfg.get("api_pool_enabled", False))
    base_url = str(eff_cfg.get("api_pool_base_url") or "").strip()
    raw_key_env = str(eff_cfg.get("api_pool_key_env") or "AGY_GEMINI_API_KEY").strip() or "AGY_GEMINI_API_KEY"
    fallbacks = eff_cfg.get("api_pool_key_env_fallbacks") or ("AGY_GEMINI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY")
    if isinstance(fallbacks, str):
        fallbacks = [p.strip() for p in fallbacks.split(",") if p.strip()]
    cand_envs = list(dict.fromkeys(str(n or "").strip() for n in [raw_key_env, *fallbacks] if str(n or "").strip()))
    key_env = next((n for n in cand_envs if os.environ.get(n, "").strip()), raw_key_env)
    has_key = bool(os.environ.get(key_env, "").strip())
    return (enabled and has_key), {"enabled": enabled, "has_key": has_key, "key_env": key_env, "base_url": base_url, "model": str(eff_cfg.get("api_pool_model") or "gemini-2.5-pro").strip() or "gemini-2.5-pro"}

def _relay_via_http_api_channel(task_id: str, prompt_text: str, *, model: Optional[str], cfg: Optional[Dict[str, Any]], timeout: int) -> Tuple[str, Dict[str, Any]]:
    eff_cfg = cfg if isinstance(cfg, dict) else {}
    avail, info = _check_http_api_pool_status(eff_cfg)
    if not avail:
        if str(info.get("reason") or "").startswith("billing_cooldown_402"):
            rem_s = int(round(float(info.get("billing_cooldown_remaining_s") or 0.0)))
            raise BridgeError(f"HTTP API pool is in billing cooldown after HTTP 402 ({rem_s}s remaining; rotate {info.get('key_env')} or top up prepayment credits).")
        raise BridgeError(f"HTTP API pool is disabled or API key env var is unset (api_pool_enabled={info.get('enabled')}, key_env={info.get('key_env')}).")
    pr = _mod("pool_router")
    if pr is None or not hasattr(pr, "relay_via_http_api"):
        raise BridgeError("pool_router module is required for --mode http-api execution")
    api_key = os.environ.get(str(info.get("key_env") or "AGY_GEMINI_API_KEY"), "").strip()
    base_url = str(info.get("base_url") or eff_cfg.get("api_pool_base_url") or "https://generativelanguage.googleapis.com").strip()
    api_model = model if (model and "gemini" in model.lower()) else str(eff_cfg.get("api_pool_model") or "gemini-2.5-pro").strip()
    t0 = time.monotonic()
    raw_clean = str(pr.relay_via_http_api(prompt_text, base_url=base_url, api_key=api_key, model=api_model, timeout_s=float(timeout), cfg=eff_cfg) or "").strip()
    if not raw_clean:
        raise BridgeError("http-api returned empty completion text")
    latency_s = round(max(0.0, time.monotonic() - t0), 3)
    return _format_result_md(task_id, raw_clean, "http-api", [("Model", api_model), ("Latency", f"{latency_s}s")]), {"channel": "http-api", "selected_model": api_model, "fallback_used": False, "latency_s": latency_s}

_HARNESS_DAEMON_ERROR_TOKENS = ("daemon", "didn't come up", "browser-harness relay failed", "waiting for the daemon", "connection refused", "socket")

def _is_harness_daemon_error(exc: BaseException) -> bool:
    msg = str(exc or "").lower()
    return any(tok in msg for tok in _HARNESS_DAEMON_ERROR_TOKENS)

def _supports_kwarg(fn: Any, kw: str) -> bool:
    import inspect
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return kw in sig.parameters or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())

def _pool_compat_call(fn: Any, *args: Any, optional: Dict[str, Any], **required: Any) -> Any:
    kwargs = dict(required)
    added = []
    for k, v in optional.items():
        if v is not None and _supports_kwarg(fn, k):
            kwargs[k] = v
            added.append(k)
    try:
        return fn(*args, **kwargs)
    except TypeError:
        for k in added:
            kwargs.pop(k, None)
        return fn(*args, **kwargs)

def _acquire_account_lease_compat(root: Path, *, is_heavy: bool, has_attachments: bool, cfg: Dict[str, Any], exclude_urls: Tuple[str, ...], model: str) -> Optional[Dict[str, Any]]:
    return _pool_compat_call(_mod("pool_router").acquire_web_account_lease, root, optional={"model": model}, is_heavy=is_heavy, has_attachments=has_attachments, cfg=cfg, exclude_urls=exclude_urls)

def _release_account_lease_compat(root: Path, leased_url: str, *, is_heavy: bool, lease_id: Optional[str]) -> None:
    _pool_compat_call(_mod("pool_router").release_web_account_lease, root, leased_url, optional={"lease_id": lease_id}, is_heavy=is_heavy)

def _record_account_outcome_compat(root: Path, account_url: str, *, outcome: str, cfg: Dict[str, Any], model: str, leased: Optional[bool] = None) -> None:
    _pool_compat_call(_mod("pool_router").record_account_outcome, root, account_url, optional={"model": model, "leased": leased}, outcome=outcome, cfg=cfg)

def _finalize_channel_result(
    *, res_md: str, meta: Optional[Mapping[str, Any]], hop_model: str, channel: str,
    cascade_hops: int, root: Path, cfg: Dict[str, Any], inline_fallback_note: Optional[str],
    acct_idx: Optional[int] = None, attempt_url: Optional[str] = None, leased_url: Optional[str] = None,
    failover_from: Optional[str] = None, failover_reason: Optional[str] = None,
    record_outcome: bool = False, force_fallback: bool = False,
) -> Tuple[str, Dict[str, Any], str, str, str]:
    out_meta = dict(meta or {})
    out_meta["cascade_hops"] = cascade_hops
    if force_fallback or cascade_hops > 0:
        out_meta["fallback_used"] = True
    if failover_from:
        out_meta["channel_failover_from"] = failover_from
        out_meta["channel_failover_reason"] = failover_reason or ""
    if acct_idx is not None and "account_index" not in out_meta:
        out_meta["account_index"] = acct_idx
    if attempt_url and "gemini_url" not in out_meta:
        out_meta["gemini_url"] = attempt_url
    if inline_fallback_note:
        res_md = _annotate_inline_fallback_md(res_md, inline_fallback_note)
    pr = _mod("pool_router")
    if record_outcome and (outcome_url := (leased_url or attempt_url)) and pr is not None and hasattr(pr, "record_account_outcome"):
        with contextlib.suppress(Exception):
            _record_account_outcome_compat(root, outcome_url, outcome="ok", cfg=cfg, model=str(hop_model), leased=bool(leased_url))
    used_model, mismatch, raw_ui = _resolve_effective_used_model(hop_model, out_meta.get("selected_model"))
    if mismatch:
        out_meta["model_mismatch"] = True
        out_meta["reported_model_raw"] = raw_ui
    return res_md, out_meta, used_model, channel, ("inline_fallback" if inline_fallback_note else "")

def _failover_from_browser_harness(
    *, orig_exc: BaseException, root: Path, task_id: str, task_text: str, snapshot_path: Optional[Path],
    extra_attachments: Sequence[Path], hop_model: str, hop_thinking: str, target_model: str,
    model_explicit: bool, attempt_url: Optional[str], acct_idx: Optional[int], leased_url: Optional[str],
    task_type: str, cfg: Dict[str, Any], cdp_url: str, llm_url: str, llm_model: str, timeout: int,
    wait_allow_seconds: float, upload_timeout: float, debug_upload: bool, active_port_file: Optional[Path],
    cascade_hops: int, inline_fallback_note: Optional[str], has_atts: bool, has_files_or_diff: bool,
) -> Tuple[str, Dict[str, Any], str, str, str]:
    wr, pr = _mod("web_relay"), _mod("pool_router")
    failover_errors, reason_summary = [], str(orig_exc)[:200]
    cdp_override = getattr(wr, "relay_via_cdp", None)
    cdp_mocked = getattr(_relay_via_cdp, "__module__", __name__) != __name__ or (callable(cdp_override) and getattr(cdp_override, "__module__", "") != "web_relay")
    if cdp_mocked or (_playwright_available() and _probe_cdp_reachable(cdp_url, active_port_file=active_port_file)):
        all_atts = ([snapshot_path] if snapshot_path is not None else []) + list(extra_attachments)
        try:
            if callable(cdp_override) and getattr(_relay_via_cdp, "__module__", __name__) == __name__:
                raw_cdp = dict(cdp_override(task_id=task_id, prompt_text=task_text, cdp_url=cdp_url, timeout=timeout, model=str(hop_model), thinking=str(hop_thinking), gem_url=attempt_url, attachments=all_atts, wait_allow_seconds=wait_allow_seconds, upload_timeout=upload_timeout, debug_upload=debug_upload, active_port_file=active_port_file) or {})
                raw_md = str(raw_cdp.get("result_md") or "").strip()
                if not raw_md:
                    raise BridgeError(f"cdp returned empty Markdown result ({task_id})")
                res_md = raw_md + "\n" if raw_md.startswith(f"# Result: {task_id}") else f"# Result: {task_id}\n\n- **Channel**: `cdp`\n\n---\n\n{raw_md}\n"
                meta = raw_cdp
            else:
                res_md, meta = _relay_via_cdp(task_id=task_id, prompt_text=task_text, cdp_url=cdp_url, timeout=timeout, model=str(hop_model), thinking=str(hop_thinking), gem_url=attempt_url, attachments=all_atts, wait_allow_seconds=wait_allow_seconds, upload_timeout=upload_timeout, debug_upload=debug_upload, active_port_file=active_port_file)
            return _finalize_channel_result(res_md=res_md, meta=meta, hop_model=hop_model, channel="cdp", cascade_hops=cascade_hops + 1, root=root, cfg=cfg, inline_fallback_note=inline_fallback_note, acct_idx=acct_idx, attempt_url=attempt_url, leased_url=leased_url, failover_from="browser-harness", failover_reason=reason_summary, record_outcome=True, force_fallback=True)
        except Exception as cdp_exc:
            failover_errors.append(f"cdp: {cdp_exc}")
    else:
        failover_errors.append("cdp: unavailable")
    if _check_http_api_pool_status(cfg)[0]:
        try:
            res_md, api_meta = _relay_via_http_api_channel(task_id, task_text, model=hop_model, cfg=cfg, timeout=timeout)
            return _finalize_channel_result(res_md=res_md, meta=api_meta, hop_model=hop_model, channel="http-api", cascade_hops=cascade_hops + 1, root=root, cfg=cfg, inline_fallback_note=inline_fallback_note, failover_from="browser-harness", failover_reason=reason_summary, force_fallback=True)
        except Exception as api_exc:
            failover_errors.append(f"http-api: {api_exc}")
    if not has_atts and not has_files_or_diff:
        eff_llm_url = str(cfg.get("local_llm_url") or llm_url or DEFAULT_LLM_URL)
        eff_llm_model = str(cfg.get("local_llm_model") or llm_model or DEFAULT_LLM_MODEL)
        fb_m = str(target_model) if (model_explicit and str(target_model).strip().lower() not in ("", "4 neon", "4 carbon", "4 hydrogen", "pro", "fast", "thinking", "flash")) else None
        if pr is not None and hasattr(pr, "is_local_llm_eligible"):
            local_eligible, _ = pr.is_local_llm_eligible(task_text, task_type=task_type, files=None, diff=False, explicit_model=fb_m, cfg=cfg)
        else:
            try:
                max_c = int(cfg.get("local_llm_max_chars") or MAX_LOCAL_LLM_PROMPT_CHARS)
            except (TypeError, ValueError):
                max_c = MAX_LOCAL_LLM_PROMPT_CHARS
            local_eligible = len(task_text) <= max_c and task_type not in ("architecture", "blind-audit") and (not fb_m or fb_m.strip().lower() in ("local", "local-llm", eff_llm_model.lower()))
        if local_eligible:
            local_healthy = pr.probe_local_llm_cached(eff_llm_url, ttl_s=float(cfg.get("local_llm_health_ttl_s") or 30.0))[0] if (_is_local_llm_reachable.__module__ == __name__ and pr is not None and hasattr(pr, "probe_local_llm_cached")) else _is_local_llm_reachable(eff_llm_url)
            if local_healthy:
                try:
                    res_md = _relay_via_local_llm(task_id=task_id, prompt_text=task_text, llm_url=eff_llm_url, llm_model=eff_llm_model, timeout=timeout, cfg=cfg)
                    if inline_fallback_note:
                        res_md = _annotate_inline_fallback_md(res_md, inline_fallback_note)
                    return res_md, {"selected_model": eff_llm_model, "fallback_used": True, "cascade_hops": cascade_hops + 1, "channel_failover_from": "browser-harness", "channel_failover_reason": reason_summary}, eff_llm_model, "local-llm", ("inline_fallback" if inline_fallback_note else "")
                except Exception as loc_exc:
                    failover_errors.append(f"local-llm: {loc_exc}")
    raise BridgeError(f"browser-harness failed ({orig_exc}) and fallback channels failed ({'; '.join(failover_errors) if failover_errors else 'no fallback channel available'})") from orig_exc

_STATUS_429_RE = re.compile(r"(?:http|status|code|error)\s*[:=]?\s*429\b|\b429\s+too\s+many", re.IGNORECASE)

def _is_failover_eligible_error(exc: BaseException) -> Tuple[bool, str]:
    if isinstance(exc, (ValueError, TypeError, KeyError)) or getattr(exc, "code", None) in (-32600, -32601, -32602):
        return False, ""
    wr, msg = _mod("web_relay"), str(exc or "")
    low = msg.lower()
    if any(tok in low for tok in ("-32602", "invalid argument", "invalid params", "unknown tool")):
        return False, ""
    if isinstance(exc, (BridgeTimeoutError, wr.WebRelayTimeoutError)):
        return True, "timeout"
    if isinstance(exc, wr.WebRelayAuthError) or any(tok in low for tok in ("auth_missing", "auth_gate", "signin_required", "requires manual login")):
        return True, "auth_missing"
    if "upload_stall" in low or "could not mount compatible" in low:
        return True, "upload_stall"
    has_429 = bool(_STATUS_429_RE.search(msg))
    relay_msg = msg if has_429 else re.sub(r"\b429\b", "", msg)
    if has_429 or (hasattr(wr, "is_rate_limit_or_challenge_error") and wr.is_rate_limit_or_challenge_error(relay_msg)) or any(tok in low for tok in ("rate_limit", "rate limit", "quota")):
        return True, "rate_limit"
    return False, ""

def _execute_web_relay_with_failover(
    *, root: Path, task_id: str, selected_mode: str, task_text: str, snapshot_path: Optional[Path],
    extra_attachments: Sequence[Path], target_model: str, target_thinking: str, timeout: int,
    explicit_gem_url: Optional[str], task_type: str, cfg: Dict[str, Any], cdp_url: str, llm_url: str, llm_model: str,
    wait_allow_seconds: float, upload_timeout: float, debug_upload: bool, active_port_file: Optional[Path],
    tool_mode: str, assets_out_dir: Optional[Path], use_warm: bool, cold: bool, strict_warm: bool,
    pool_size: Optional[int], inline_fallback: bool, prompt_chars: int, has_files_or_diff: bool,
    allow_cross_pool_fallback: bool, model_explicit: bool = False,
) -> Tuple[str, Dict[str, Any], str, str, str]:
    wr, pr = _mod("web_relay"), _mod("pool_router")
    account_urls = _resolve_configured_account_urls(cfg)
    has_multi_accounts = bool(not explicit_gem_url and (cfg.get("gemini_account_urls") or cfg.get("gemini_account_indices")))
    cascade_enabled = bool(cfg.get("model_cascade_enabled", True))
    is_heavy = wr.is_heavy_model_request(target_model, target_thinking) if hasattr(wr, "is_heavy_model_request") else ("neon" in target_model.lower())
    has_atts = bool(snapshot_path is not None or extra_attachments)
    if cascade_enabled and pr is not None and hasattr(pr, "build_model_cascade"):
        local_healthy = pr.probe_local_llm_cached(str(cfg.get("local_llm_url") or llm_url or DEFAULT_LLM_URL), ttl_s=float(cfg.get("local_llm_health_ttl_s") or 30.0))[0] if (allow_cross_pool_fallback and not has_files_or_diff and bool(cfg.get("allow_local_heavy_fallback"))) else False
        cascade = list(pr.build_model_cascade(target_model, target_thinking, task_type=task_type, has_files_or_diff=has_files_or_diff, prompt_chars=prompt_chars, local_healthy=local_healthy, api_available=(_check_http_api_pool_status(cfg)[0] if allow_cross_pool_fallback else False), cfg=cfg))
    elif cascade_enabled:
        cascade = [("web", str(target_model), str(target_thinking))] + [("web", m, str(target_thinking)) for m in ("4 Carbon", "4 Hydrogen") if m.lower() != str(target_model).strip().lower()]
    else:
        cascade = [("web", str(target_model), str(target_thinking))]
    cascade = cascade or [("web", str(target_model), str(target_thinking))]
    tried_urls, dead_urls, hop_errors = [], [], []
    cascade_hops = cascade_idx = 0
    max_attempts = min(16, sum(max(1, len(account_urls)) if h[0] not in ("http-api", "local-llm") else 1 for h in cascade) + 2)
    inline_fallback_note: Optional[str] = None
    inline_skip_note, cascade_deadline = "", time.monotonic() + float(max(15, int(timeout)))
    cur_text, cur_snap, cur_extras = task_text, snapshot_path, list(extra_attachments)

    def _raise_with_hop_context(cur_exc: BaseException) -> None:
        notes = ([inline_skip_note] if inline_skip_note else []) + (["prior_hops: " + "; ".join(hop_errors[:-1])] if len(hop_errors) > 1 else [])
        if not notes:
            raise cur_exc
        detail = f"{cur_exc} [{' | '.join(notes)}]"
        if isinstance(cur_exc, (BridgeTimeoutError, wr.WebRelayTimeoutError)):
            raise type(cur_exc)(detail, partial_md=str(getattr(cur_exc, "partial_md", "") or ""), partial_chars=getattr(cur_exc, "partial_chars", None), chat_url=str(getattr(cur_exc, "chat_url", "") or ""), timeout_s=getattr(cur_exc, "timeout_s", None), task_id=str(getattr(cur_exc, "task_id", "") or task_id)) from cur_exc
        raise type(cur_exc)(detail) from cur_exc

    def _advance_failover(exc: BaseException, *, is_upload: bool) -> bool:
        nonlocal cascade_idx, cascade_hops
        hop_errors.append(f"[{hop_pool}/{hop_model}] {type(exc).__name__}: {exc}")
        eligible, outcome = _is_failover_eligible_error(exc)
        if not eligible:
            _raise_with_hop_context(exc)
        if attempt_url and pr is not None and hasattr(pr, "record_account_outcome"):
            with contextlib.suppress(Exception):
                _record_account_outcome_compat(root, attempt_url, outcome=(outcome or "upload_stall") if is_upload else outcome, cfg=cfg, model=str(hop_model), leased=bool(leased_url))
        if attempt_url:
            if not is_upload and outcome == "auth_missing" and attempt_url not in dead_urls:
                dead_urls.append(attempt_url)
            if attempt_url not in tried_urls:
                tried_urls.append(attempt_url)
        if (cascade_deadline - time.monotonic()) < 15.0:
            _raise_with_hop_context(exc)
        if has_multi_accounts and (is_upload or outcome in ("rate_limit", "auth_missing", "upload_stall")) and any(u not in tried_urls and u not in dead_urls for _, u in account_urls):
            cascade_hops += 1
            return True
        if (is_upload and "could not mount compatible" in str(exc).lower()) or cascade_idx + 1 >= len(cascade):
            _raise_with_hop_context(exc)
        cascade_idx += 1
        cascade_hops += 1
        tried_urls.clear()
        return True

    for _ in range(max_attempts):
        if cascade_idx >= len(cascade):
            break
        hop_pool, hop_model, hop_thinking = cascade[cascade_idx]
        hop_timeout = int(timeout) if cascade_hops == 0 else max(15, min(int(timeout), int(cascade_deadline - time.monotonic())))
        if hop_pool == "http-api":
            try:
                res_md, api_meta = _relay_via_http_api_channel(task_id, cur_text, model=hop_model, cfg=cfg, timeout=hop_timeout)
            except Exception as api_exc:
                err_s = str(api_exc)
                bcls = getattr(pr, "HttpApiBillingError", None) if pr is not None else None
                is_bill = bool(bcls is not None and isinstance(api_exc, bcls)) or bool(pr is not None and hasattr(pr, "is_http_api_billing_error") and pr.is_http_api_billing_error(402 if "402" in err_s else None, err_s))
                if is_bill and pr is not None and hasattr(pr, "trip_http_api_billing_cooldown"):
                    with contextlib.suppress(Exception):
                        _, bi = _check_http_api_pool_status(cfg)
                        pr.trip_http_api_billing_cooldown(cfg, api_key=os.environ.get(str(bi.get("key_env") or "AGY_GEMINI_API_KEY"), "").strip(), detail=err_s, status_code=402)
                if is_bill and cascade_idx + 1 < len(cascade):
                    cascade_idx += 1
                    cascade_hops += 1
                    continue
                if is_bill:
                    raise BridgeError(f"HTTP API billing exhausted (cooldown active): {err_s}") from None
                raise
            api_meta["cascade_hops"] = cascade_hops
            if cascade_hops > 0:
                api_meta["fallback_used"] = True
            return res_md, api_meta, str(api_meta.get("selected_model") or hop_model), "http-api", ("inline_fallback" if inline_fallback_note else "")
        if hop_pool == "local-llm":
            llm_m = str(cfg.get("local_llm_model") or hop_model or llm_model)
            res_md = _relay_via_local_llm(task_id=task_id, prompt_text=cur_text, llm_url=str(cfg.get("local_llm_url") or llm_url or DEFAULT_LLM_URL), llm_model=llm_m, timeout=timeout, cfg=cfg)
            return res_md, {"selected_model": llm_m, "fallback_used": True, "cascade_hops": cascade_hops}, llm_m, "local-llm", ("inline_fallback" if inline_fallback_note else "")
        leased_url = leased_id = leased_idx = None
        excl_urls = tuple(dict.fromkeys([*tried_urls, *dead_urls]))
        if has_multi_accounts and pr is not None and hasattr(pr, "acquire_web_account_lease"):
            lease = _acquire_account_lease_compat(root, is_heavy=is_heavy, has_attachments=has_atts, cfg=cfg, exclude_urls=excl_urls, model=str(hop_model))
            if lease:
                leased_url = str(lease.get("account_url") or "").strip() or None
                leased_idx = lease.get("account_index")
                leased_id = str(lease["lease_id"]) if lease.get("lease_id") else None
            elif cascade_idx + 1 < len(cascade):
                cascade_idx += 1
                cascade_hops += 1
                tried_urls.clear()
                continue
            else:
                raise BridgeError(f"All Web Gemini accounts exhausted or in cooldown for model '{hop_model}' (task {task_id})")
        elif has_multi_accounts and account_urls:
            leased_idx, leased_url = next(((i, u) for i, u in account_urls if u not in excl_urls), account_urls[0])
        env_url = os.environ.get("AGY_BRIDGE_GEMINI_URL", "").strip()
        default_url = None if selected_mode == "cdp" else (wr.DEFAULT_GEMINI_URL if selected_mode == "ego-browser" else DEFAULT_GEMINI_APP_URL)
        attempt_url = leased_url or explicit_gem_url or env_url or default_url
        acct_idx = leased_idx if leased_idx is not None else (wr._extract_account_index(attempt_url) if attempt_url and hasattr(wr, "_extract_account_index") else None)
        try:
            if selected_mode == "browser-harness":
                res_md, meta = _relay_via_browser_harness(task_id=task_id, task_text=cur_text, snapshot_path=cur_snap, gemini_url=str(attempt_url or DEFAULT_GEMINI_APP_URL), model=str(hop_model), thinking=str(hop_thinking), timeout=hop_timeout, extra_attachments=cur_extras, wait_allow_seconds=wait_allow_seconds, upload_timeout=upload_timeout, debug_upload=debug_upload, bridge_root=root, tool_mode=tool_mode, assets_out_dir=assets_out_dir)
            elif selected_mode == "ego-browser":
                res_md, meta = _relay_via_ego_browser(task_id=task_id, task_text=cur_text, snapshot_path=cur_snap, extra_attachments=cur_extras, assets_out_dir=assets_out_dir, gemini_url=str(attempt_url or wr.DEFAULT_GEMINI_URL), model=str(hop_model), thinking=str(hop_thinking), timeout=hop_timeout, tool_mode=tool_mode, use_warm_pool=use_warm, cold=cold, strict_warm_pool=strict_warm, pool_size=pool_size)
            elif selected_mode == "cdp":
                res_md, meta = _relay_via_cdp(task_id=task_id, prompt_text=cur_text, cdp_url=cdp_url, timeout=hop_timeout, model=str(hop_model), thinking=str(hop_thinking), gem_url=attempt_url, attachments=([cur_snap] if cur_snap is not None else []) + list(cur_extras), wait_allow_seconds=wait_allow_seconds, upload_timeout=upload_timeout, debug_upload=debug_upload, active_port_file=active_port_file)
            else:
                raise BridgeError(f"Unsupported relay mode: {selected_mode}")
            return _finalize_channel_result(res_md=res_md, meta=meta, hop_model=hop_model, channel=selected_mode, cascade_hops=cascade_hops, root=root, cfg=cfg, inline_fallback_note=inline_fallback_note, acct_idx=acct_idx, attempt_url=attempt_url, leased_url=leased_url, record_outcome=True)
        except BridgeUploadError as exc:
            raw_atts = ([cur_snap] if cur_snap is not None else []) + list(cur_extras)
            if inline_fallback and raw_atts and not inline_fallback_note and not inline_skip_note:
                try:
                    eff_cap = max(512, int(cfg.get("inline_payload_max_bytes") or 49152))
                except (TypeError, ValueError):
                    eff_cap = 49152
                try:
                    blk, sname = build_inline_attachment_fallback(raw_atts, max_bytes=eff_cap)
                    cur_text, cur_snap, cur_extras, inline_fallback_note = cur_text + blk, None, [], sname
                    cascade_hops += 1
                    continue
                except BridgeError as fb_exc:
                    tot = sum(Path(p).stat().st_size for p in raw_atts if p is not None and Path(p).is_file())
                    inline_skip_note = f"inline_fallback_skipped({tot}B > {eff_cap}B)" if len(raw_atts) == 1 and tot > eff_cap else (f"inline_fallback_skipped(files={len(raw_atts)}, {tot}B, cap={eff_cap}B)" if len(raw_atts) != 1 else f"inline_fallback_skipped({fb_exc})")
            _advance_failover(exc, is_upload=True)
        except (BridgeTimeoutError, wr.WebRelayTimeoutError, BridgeError, wr.WebRelayError) as exc:
            if selected_mode == "browser-harness" and _is_harness_daemon_error(exc):
                return _failover_from_browser_harness(orig_exc=exc, root=root, task_id=task_id, task_text=cur_text, snapshot_path=cur_snap, extra_attachments=cur_extras, hop_model=str(hop_model), hop_thinking=str(hop_thinking), target_model=target_model, model_explicit=model_explicit, attempt_url=attempt_url, acct_idx=acct_idx, leased_url=leased_url, task_type=task_type, cfg=cfg, cdp_url=cdp_url, llm_url=llm_url, llm_model=llm_model, timeout=hop_timeout, wait_allow_seconds=wait_allow_seconds, upload_timeout=upload_timeout, debug_upload=debug_upload, active_port_file=active_port_file, cascade_hops=cascade_hops, inline_fallback_note=inline_fallback_note, has_atts=has_atts, has_files_or_diff=has_files_or_diff)
            _advance_failover(exc, is_upload=False)
        finally:
            if leased_url and pr is not None and hasattr(pr, "release_web_account_lease"):
                with contextlib.suppress(Exception):
                    _release_account_lease_compat(root, leased_url, is_heavy=is_heavy, lease_id=leased_id)
    raise BridgeError(f"All cascade attempts exhausted for task {task_id}")

def select_auto_mode(
    *, cdp_url: str = DEFAULT_CDP_URL, llm_url: str = DEFAULT_LLM_URL, prompt_chars: int = 0,
    reuse_existing: bool = False, no_launch: bool = False, has_attach: bool = False,
    active_port_file: Optional[Path] = None, task_type: str = "research", model: Optional[str] = None,
    cfg: Optional[Dict[str, Any]] = None, local_llm_auto: Optional[bool] = None,
) -> Tuple[str, str]:
    eff_cfg, wr, pr = (cfg if isinstance(cfg, dict) else {}), _mod("web_relay"), _mod("pool_router")
    want_local = bool(local_llm_auto) if local_llm_auto is not None else (bool(eff_cfg.get("local_llm_auto", False)) if cfg is not None else False)
    if want_local and not has_attach:
        eff_llm_url = str(eff_cfg.get("local_llm_url") or llm_url or DEFAULT_LLM_URL)
        try:
            max_c = int(eff_cfg.get("local_llm_max_chars") or 6000)
        except (TypeError, ValueError):
            max_c = 6000
        if prompt_chars <= max_c:
            eligible = False
            if pr is not None and hasattr(pr, "is_local_llm_eligible"):
                eligible, _ = pr.is_local_llm_eligible("x" * max(0, int(prompt_chars)), task_type=task_type, files=None, diff=False, explicit_model=model, cfg=eff_cfg)
            else:
                nm = (model or "").strip().lower()
                fast_types = ("everyday", "summarize", "translate", "commit-msg", "boilerplate", "read-digest", "wish-compress")
                if nm in ("local", "local-llm", "qwen3.5-4b"):
                    eligible = True
                elif nm and any(w == nm or w in nm for w in ("4 neon", "4 hydrogen", "4 carbon", "neon", "hydrogen", "carbon", "pro", "thinking", "fast")):
                    eligible = False
                elif task_type in ("architecture", "blind-audit"):
                    eligible = bool(eff_cfg.get("allow_local_heavy_fallback"))
                elif task_type in fast_types or (task_type == "research" and prompt_chars <= int(eff_cfg.get("local_llm_short_qa_max_chars") or 2500)):
                    eligible = True
            if eligible:
                ok = pr.probe_local_llm_cached(eff_llm_url, ttl_s=float(eff_cfg.get("local_llm_health_ttl_s") or 30.0))[0] if (_is_local_llm_reachable.__module__ == __name__ and pr is not None and hasattr(pr, "probe_local_llm_cached")) else _is_local_llm_reachable(eff_llm_url)
                if ok:
                    return "local-llm", "local_llm_fast_path"
    if hasattr(wr, "is_browser_harness_available") and wr.is_browser_harness_available():
        return "browser-harness", "browser_harness_available"
    if _playwright_available() and _probe_cdp_reachable(cdp_url, active_port_file=active_port_file):
        return "cdp", "cdp_reachable"
    if reuse_existing or no_launch:
        detail = ""
        if hasattr(wr, "get_browser_harness_status"):
            with contextlib.suppress(Exception):
                st = wr.get_browser_harness_status(require_existing_daemon=False)
                if isinstance(st, dict) and st.get("detail"):
                    detail = f" ({st['detail']})"
        raise BridgeError(f"No reusable existing Chrome connection is available{detail}. Run `agy-bridge browser connect --wait-allow 60` to authorize your existing Chrome instance; refusing to launch a new browser because --reuse-existing / --no-launch is active.")
    if hasattr(wr, "is_ego_browser_available") and wr.is_ego_browser_available():
        return "ego-browser", "ego_browser_available"
    if not has_attach and prompt_chars <= MAX_LOCAL_LLM_PROMPT_CHARS and _is_local_llm_reachable(llm_url):
        return "local-llm", "compact_prompt_local_llm"
    if has_attach:
        return "bundle", "browser_channels_unavailable_with_attachments"
    if prompt_chars > MAX_LOCAL_LLM_PROMPT_CHARS:
        return "bundle", "cdp_unavailable_and_prompt_exceeds_max_local_llm_chars"
    return "bundle", "cdp_and_local_llm_unavailable"

def _annotate_inline_fallback_md(result_md: str, safe_name: str) -> str:
    note = f"> Note: attachment `{safe_name}` delivered via `inline_fallback`.\n\n"
    lines = result_md.splitlines(keepends=True)
    if lines and lines[0].startswith("# Result:"):
        return f"{lines[0].rstrip()}\n\n{note}{''.join(lines[1:]).lstrip(chr(13) + chr(10))}"
    return f"{note}{result_md}"

def _format_relay_note(base: str, cdp_meta: Mapping[str, Any]) -> str:
    note = base
    if cdp_meta.get("model_mismatch"):
        note = (note + f" ui_model_raw={cdp_meta.get('reported_model_raw', '')}").strip()
    if cdp_meta.get("model_mismatch") or cdp_meta.get("fallback_used"):
        if cdp_meta.get("picker_items_seen"):
            note = (note + f" picker_items_seen={cdp_meta.get('picker_items_seen')}").strip()
        if cdp_meta.get("model_select_attempts") is not None:
            note = (note + f" model_select_attempts={cdp_meta.get('model_select_attempts')}").strip()
    return note

def _update_manifest_record(root: Path, entry: Dict[str, Any], *, upsert: bool = False) -> int:
    mp = root / "00_STATE" / "MANIFEST.json"
    manifest = _read_json(mp, default=_default_manifest())
    tasks: List[Dict[str, Any]] = list(manifest.get("tasks") or [])
    if upsert and (idx := next((i for i, it in enumerate(tasks) if it.get("task_id") == entry["task_id"]), None)) is not None:
        tasks[idx] = entry
    else:
        tasks.append(entry)
    cum_saved = sum(int(t.get("estimated_saved_tokens") or 0) for t in tasks)
    manifest.update({"version": BRIDGE_VERSION, "updated_at": _utc_now_iso(), "total_tasks": len(tasks), "completed_tasks": sum(1 for t in tasks if t.get("status") == "completed"), "cumulative_estimated_saved_tokens": cum_saved, "tasks": tasks})
    _atomic_write_json(mp, manifest)
    return cum_saved

def cmd_relay(args: argparse.Namespace) -> Dict[str, Any]:
    import hashlib
    import tempfile
    policy_no_launch = _effective_no_launch_from_policy()
    reuse_existing = bool(getattr(args, "reuse_existing", False) or getattr(args, "attach_existing", False) or policy_no_launch)
    no_launch = bool(getattr(args, "no_launch", False) or reuse_existing or policy_no_launch)
    if args.mode == "ego-browser" and (no_launch or reuse_existing):
        raise BridgeError("Argument conflict: --mode ego-browser cannot be combined with --no-launch or --reuse-existing" + (" (browser_policy='existing-only' is active)" if policy_no_launch else ""))
    wait_allow = _validate_bounded_float(getattr(args, "wait_allow", DEFAULT_WAIT_ALLOW_SECONDS), "--wait-allow", MIN_WAIT_ALLOW_SECONDS, MAX_WAIT_ALLOW_SECONDS)
    upload_to = _validate_bounded_float(getattr(args, "upload_timeout", DEFAULT_UPLOAD_TIMEOUT_SECONDS), "--upload-timeout", MIN_UPLOAD_TIMEOUT_SECONDS, MAX_UPLOAD_TIMEOUT_SECONDS)
    ap_raw = getattr(args, "devtools_active_port_file", None)
    ap_file = Path(ap_raw).expanduser() if ap_raw else None
    debug_upload, inline_fallback = bool(getattr(args, "debug_upload", False)), bool(getattr(args, "inline_small_attachment_fallback", False))
    root, remote = resolve_bridge_root(args.bridge_root), resolve_remote(args.remote)
    sync, skip_r = _resolve_effective_sync(args, remote, allow_fallback=True)
    _ensure_local_dirs(root)
    task_id = _validate_task_id(args.task_id)
    inbox_path = _ensure_within(root / "01_INBOX", root / "01_INBOX" / f"{task_id}.md")
    if not inbox_path.is_file() and sync:
        _rclone_pull_if_newer(f"{remote}/01_INBOX/{task_id}.md", inbox_path)
    if not inbox_path.is_file():
        raise BridgeError(f"Inbox task not found: {inbox_path}")
    inbox_meta = _parse_inbox_meta(prompt_text := inbox_path.read_text(encoding="utf-8"))
    target_model = getattr(args, "model", None) or inbox_meta.get("model") or "4 Neon"
    target_thinking = getattr(args, "thinking", None) or inbox_meta.get("thinking") or "High"
    gem_url = getattr(args, "account_url", None) or getattr(args, "gem_url", None)
    cfg = _read_user_guard_config_raw()
    is_synthetic = _effective_synthetic(bool(getattr(args, "synthetic", False) or inbox_meta.get("synthetic", False)))
    extra_atts = _parse_extra_attachments(getattr(args, "attach", None))
    prompt_eff, eff_preset, eff_compact = _apply_poteto_preset_if_active(prompt_text, preset=getattr(args, "preset", None), compact=getattr(args, "compact", None), task_type=str(inbox_meta.get("task_type") or "research"), cfg=cfg)
    prompt_chars, raw_bytes, raw_tokens_est = len(prompt_eff), len(prompt_eff.encode("utf-8")), _estimate_text_tokens(prompt_eff)
    explicit_nl = bool(getattr(args, "reuse_existing", False) or getattr(args, "attach_existing", False) or getattr(args, "no_launch", False))
    selected_mode, auto_reason = (args.mode, "") if args.mode != "auto" else select_auto_mode(cdp_url=args.cdp_url, llm_url=args.llm_url, prompt_chars=prompt_chars, reuse_existing=reuse_existing, no_launch=no_launch, has_attach=bool(extra_atts), active_port_file=ap_file, task_type=str(inbox_meta.get("task_type") or "research"), model=getattr(args, "model", None), cfg=None if explicit_nl else cfg, local_llm_auto=None if explicit_nl else _effective_local_llm_auto(cfg))
    outbox_path = _ensure_within(root / "02_OUTBOX", root / "02_OUTBOX" / f"{task_id}.result.md")
    if selected_mode == "bundle":
        copied, clip_tool = _try_copy_clipboard(prompt_eff)
        _record_telemetry_event(root, event_type="relay", task_id=task_id, task_type=str(inbox_meta.get("task_type") or ""), repo_name=str(inbox_meta.get("repo") or ""), channel="bundle", web_model=str(target_model), thinking_level=str(target_thinking), raw_input_bytes=raw_bytes, raw_input_tokens_est=raw_tokens_est, condensed_result_bytes=0, condensed_result_tokens_est=0, latency_s=0.0, status="bundle", synthetic=is_synthetic, note=auto_reason or "explicit_bundle")
        bout: Dict[str, Any] = {"status": "OK", "command": "relay", "mode": "bundle", "taskId": task_id, "inbox_path": str(inbox_path), "clipboard_copied": copied, "clipboard_tool": clip_tool, "prompt_chars": prompt_chars, "max_local_llm_prompt_chars": MAX_LOCAL_LLM_PROMPT_CHARS, "auto_reason": auto_reason or "explicit_bundle", "synthetic": is_synthetic, "synced": sync, "drive_quick_prompt": _build_drive_quick_prompt(task_id, inbox_meta), "bundle_text": prompt_eff, "next_step": f"Paste into gemini.google.com/app (or use drive_quick_prompt), then run: agy-bridge submit{'' if sync else ' --no-sync'} --task-id {task_id} --file -"}
        if skip_r:
            bout["sync_skipped_reason"] = skip_r
        return bout
    started_at, cdp_meta, att_mode, tmp_ctx = time.monotonic(), {}, "none", None
    wr = _mod("web_relay")
    try:
        if selected_mode in ("browser-harness", "ego-browser", "cdp"):
            tmp_ctx = tempfile.TemporaryDirectory(prefix="agy_relay_bundle_")
            prep = _prepare_browser_relay_payload(root=root, task_id=task_id, prompt_text=prompt_eff, inbox_meta=inbox_meta, extra_attachments=extra_atts, transport=str(getattr(args, "transport", "compat") or "compat"), project_dir=getattr(args, "project", None) or inbox_meta.get("repo_path"), writeback_mode=str(getattr(args, "writeback", "dom") or "dom"), sync_repo=getattr(args, "sync_repo", None), allow_dirty=bool(getattr(args, "allow_dirty", False)), bundle_tmp_dir=Path(tmp_ctx.name), cfg=cfg)
            snap_p, eff_extras, task_text, att_mode = prep["snapshot_path"], prep["extra_attachments"], prep["task_text"], prep["attachment_mode"]
        else:
            snap_p, eff_extras, task_text = None, extra_atts, prompt_eff
        if selected_mode == "local-llm":
            if extra_atts:
                raise BridgeError("--mode local-llm does not support --attach")
            result_md = _relay_via_local_llm(task_id=task_id, prompt_text=prompt_eff, llm_url=args.llm_url, llm_model=args.llm_model, timeout=args.timeout, cfg=cfg)
            latency_s, used_model = round(max(0.0, time.monotonic() - started_at), 3), args.llm_model
        elif selected_mode == "http-api":
            result_md, cdp_meta = _relay_via_http_api_channel(task_id=task_id, prompt_text=prompt_eff, model=getattr(args, "model", None), cfg=cfg, timeout=args.timeout)
            latency_s, used_model = float(cdp_meta.get("latency_s") or round(max(0.0, time.monotonic() - started_at), 3)), str(cdp_meta.get("selected_model") or target_model)
        elif selected_mode in ("browser-harness", "ego-browser", "cdp"):
            htm = str(getattr(args, "tool_mode", "") or "")
            aod = _ensure_within(root / "02_OUTBOX", root / "02_OUTBOX" / f"{task_id}_assets") if (selected_mode == "ego-browser" or htm) else None
            result_md, cdp_meta, used_model, selected_mode, att_ovr = _execute_web_relay_with_failover(root=root, task_id=task_id, selected_mode=selected_mode, task_text=task_text, snapshot_path=snap_p, extra_attachments=eff_extras, target_model=str(target_model), target_thinking=str(target_thinking), timeout=args.timeout, explicit_gem_url=gem_url, task_type=str(inbox_meta.get("task_type") or "research"), cfg=cfg, cdp_url=args.cdp_url, llm_url=args.llm_url, llm_model=args.llm_model, wait_allow_seconds=wait_allow, upload_timeout=upload_to, debug_upload=debug_upload, active_port_file=ap_file, tool_mode=htm, assets_out_dir=aod, use_warm=bool(getattr(args, "warm_pool", False)), cold=bool(getattr(args, "cold", False)), strict_warm=bool(getattr(args, "strict_warm_pool", False)), pool_size=getattr(args, "pool_size", None), inline_fallback=inline_fallback, prompt_chars=prompt_chars, has_files_or_diff=bool(snap_p is not None or eff_extras), allow_cross_pool_fallback=(args.mode == "auto"), model_explicit=bool(getattr(args, "model", None)))
            att_mode = att_ovr or att_mode
            latency_s = float(cdp_meta.get("latency_s") or round(max(0.0, time.monotonic() - started_at), 3))
        else:
            raise BridgeError(f"Unsupported relay mode: {selected_mode}")
    except (BridgeTimeoutError, wr.WebRelayTimeoutError) as exc:
        _re_raise_with_partial_saved(root, task_id, exc)
    except Exception as exc:
        _release_task_lease_on_error(root, task_id, task_type=str(inbox_meta.get("task_type") or "research"), model=str(target_model), thinking=str(target_thinking), exc=exc)
        raise
    finally:
        if tmp_ctx is not None:
            with contextlib.suppress(Exception):
                tmp_ctx.cleanup()
    _atomic_write_text(outbox_path, result_md)
    if sync:
        _rclone_mkdir(f"{remote}/02_OUTBOX")
        _rclone_copyto(str(outbox_path), f"{remote}/02_OUTBOX/{task_id}.result.md")
    res_bytes, res_tokens_est = len(result_md.encode("utf-8")), _estimate_text_tokens(result_md)
    digest_text, reingest_saved_chars = _compact_reingest_if_needed(result_md, result_path=outbox_path, full_stdout=bool(getattr(args, "full_stdout", False)), cfg=cfg)
    reingest_saved_tokens = _estimate_reingest_saved_tokens(result_md, digest_text, reingest_saved_chars)
    slot_tel = _extract_slot_telemetry(cdp_meta)
    extra_tel = _telemetry_extra_kwargs(channel=selected_mode, cdp_meta=cdp_meta, preset=eff_preset, reingest_saved_tokens=reingest_saved_tokens, local_tokens=(raw_tokens_est + res_tokens_est) if selected_mode == "local-llm" else None)
    relay_note = _format_relay_note(f"fallback_used={cdp_meta.get('fallback_used', False)}" if cdp_meta else "", cdp_meta) if cdp_meta else ""
    _record_telemetry_event(root, event_type="relay", task_id=task_id, task_type=str(inbox_meta.get("task_type") or ""), repo_name=str(inbox_meta.get("repo") or ""), channel=selected_mode, web_model=used_model, thinking_level=str(target_thinking), raw_input_bytes=raw_bytes, raw_input_tokens_est=raw_tokens_est, condensed_result_bytes=res_bytes, condensed_result_tokens_est=res_tokens_est, latency_s=latency_s, status="ok", synthetic=is_synthetic, note=relay_note, reingest_saved_tokens_est=reingest_saved_tokens if reingest_saved_tokens > 0 else None, **{k: v for k, v in extra_tel.items() if k != "reingest_saved_tokens_est"}, **slot_tel)
    payload: Dict[str, Any] = {
        "status": "OK", "command": "relay", "mode": selected_mode, "pool": _derive_pool_name(selected_mode),
        "taskId": task_id, "outbox_path": str(outbox_path), "bytes": res_bytes, "sha256": hashlib.sha256(result_md.encode("utf-8")).hexdigest(),
        "latency_s": latency_s, "selected_model": used_model, "attachment_mode": str(cdp_meta.get("attachment_mode") or att_mode) if cdp_meta else att_mode,
        "reingest_saved_chars": reingest_saved_chars, "reingest_saved_tokens_est": reingest_saved_tokens,
        "synthetic": is_synthetic, "synced": sync, "next_step": f"agy-bridge collect --task-id {task_id}",
    }
    if reingest_saved_chars > 0:
        payload["digest_preview"] = digest_text
    if eff_preset:
        payload["preset"] = eff_preset
    if eff_compact:
        payload["compact"] = True
    if selected_mode in ("browser-harness", "cdp", "ego-browser"):
        dflt_r = selected_mode in ("browser-harness", "cdp")
        payload["browser_reused"] = bool(cdp_meta.get("browser_reused", dflt_r)) if cdp_meta else dflt_r
    if cdp_meta:
        payload["fallback_used"] = bool(cdp_meta.get("fallback_used", False))
        for k in ("cascade_hops", "account_index", "gemini_account_prefix", "owned_tab_closed", "saved_assets", "chat_url", "timing_ms", "warm_pool", "spa_reset_used", "model_skipped", "tab_id", "channel_failover_from", "channel_failover_reason"):
            if k in cdp_meta and cdp_meta[k] is not None and (k != "saved_assets" or cdp_meta[k]):
                payload[k] = list(cdp_meta[k]) if k == "saved_assets" else (int(cdp_meta[k]) if k == "cascade_hops" else (bool(cdp_meta[k]) if k in ("owned_tab_closed", "warm_pool", "spa_reset_used", "model_skipped") else cdp_meta[k]))
        payload.update(slot_tel)
        if debug_upload and cdp_meta.get("upload_diagnostics"):
            payload["upload_diagnostics"] = cdp_meta["upload_diagnostics"]
    if skip_r:
        payload["sync_skipped_reason"] = skip_r
    return payload

def cmd_submit(args: argparse.Namespace) -> Dict[str, Any]:
    import hashlib
    root, remote = resolve_bridge_root(args.bridge_root), resolve_remote(args.remote)
    sync, skip_r = _resolve_effective_sync(args, remote, allow_fallback=True)
    _ensure_local_dirs(root)
    task_id, use_clip, file_arg = _validate_task_id(args.task_id), bool(getattr(args, "clipboard", False)), getattr(args, "file", None)
    if use_clip and file_arg:
        raise BridgeError("Specify either --file or --clipboard, not both")
    if not use_clip and not file_arg:
        raise BridgeError("Either --file or --clipboard is required")
    clip_tool: Optional[str] = None
    if use_clip:
        content, clip_tool = _read_clipboard()
        channel = source = "clipboard"
    elif file_arg == "-":
        content, channel, source = sys.stdin.read(), "manual", "stdin"
    else:
        src_path = Path(file_arg)
        if not src_path.is_file():
            raise BridgeError(f"Submit source file not found: {src_path}")
        content, channel, source = src_path.read_text(encoding="utf-8"), "manual", "file"
    if not content.strip():
        raise BridgeError("Submitted result content is empty")
    inbox_path = _ensure_within(root / "01_INBOX", root / "01_INBOX" / f"{task_id}.md")
    inbox_meta = _parse_inbox_meta(inbox_path.read_text(encoding="utf-8")) if inbox_path.is_file() else {}
    is_synthetic = _effective_synthetic(bool(getattr(args, "synthetic", False) or inbox_meta.get("synthetic", False)))
    outbox_path = _ensure_within(root / "02_OUTBOX", root / "02_OUTBOX" / f"{task_id}.result.md")
    normalized = content if content.endswith("\n") else content + "\n"
    _atomic_write_text(outbox_path, normalized)
    if sync:
        _rclone_mkdir(f"{remote}/02_OUTBOX")
        _rclone_copyto(str(outbox_path), f"{remote}/02_OUTBOX/{task_id}.result.md")
    encoded = normalized.encode("utf-8")
    _record_telemetry_event(root, event_type="submit", task_id=task_id, task_type=str(inbox_meta.get("task_type") or ""), repo_name=str(inbox_meta.get("repo") or ""), channel=channel, web_model=str(inbox_meta.get("model") or ""), thinking_level=str(inbox_meta.get("thinking") or ""), raw_input_bytes=0, raw_input_tokens_est=0, condensed_result_bytes=len(encoded), condensed_result_tokens_est=_estimate_text_tokens(normalized), latency_s=0.0, status="ok", synthetic=is_synthetic)
    out: Dict[str, Any] = {"status": "OK", "command": "submit", "taskId": task_id, "source": source, "outbox_path": str(outbox_path), "bytes": len(encoded), "sha256": hashlib.sha256(encoded).hexdigest(), "synthetic": is_synthetic, "synced": sync, "next_step": f"agy-bridge collect --task-id {task_id}"}
    if clip_tool:
        out["clipboard_tool"] = clip_tool
    if skip_r:
        out["sync_skipped_reason"] = skip_r
    return out

def _select_pull_doc_candidate(candidates: List[Dict[str, Any]], *, task_id: str, doc_name: Optional[str], latest: bool) -> Dict[str, Any]:
    if not candidates:
        raise BridgeError("No Markdown-exportable Google Docs found in search roots")
    skey = lambda it: (float(it.get("timestamp") or 0.0), -int(it.get("_root_idx", 0)))
    if doc_name:
        needle = doc_name.lower()
        both = [c for c in candidates if task_id in c["name"] and needle in c["name"].lower()]
        by_doc = both or [c for c in candidates if needle in c["name"].lower()]
        if by_doc:
            return max(by_doc, key=skey)
        raise BridgeError(f"No Google Doc matching --doc-name '{doc_name}' found")
    if by_task := [c for c in candidates if task_id in c["name"]]:
        return max(by_task, key=skey)
    if latest:
        return max(candidates, key=skey)
    raise BridgeError(f"No Google Doc matching task_id '{task_id}' found; pass --doc-name <substring> or --latest")

def cmd_pull_doc(args: argparse.Namespace) -> Dict[str, Any]:
    import hashlib
    root, remote = resolve_bridge_root(args.bridge_root), resolve_remote(args.remote)
    sync, _ = _resolve_effective_sync(args, remote, allow_fallback=False)
    _ensure_local_dirs(root)
    task_id = _validate_task_id(args.task_id)
    sr_arg = getattr(args, "search_root", None)
    if sr_arg:
        cleaned = sr_arg.strip()
        cleaned = cleaned if cleaned.endswith(":") else cleaned.rstrip("/")
        _guard_rclone_arg(cleaned, "search-root")
        search_roots = [cleaned]
    else:
        out_r, drv_r = f"{remote}/02_OUTBOX", _remote_drive_root(remote)
        search_roots = [out_r] + ([drv_r] if drv_r and drv_r != out_r else [])
    candidates = []
    for ridx, target in enumerate(search_roots):
        is_ob = target.rstrip("/").endswith("/02_OUTBOX")
        for item in _rclone_lsf_docs(target):
            if not (is_ob and item["name"].endswith(".result.md")):
                candidates.append({**item, "_root_idx": ridx})
    selected = _select_pull_doc_candidate(candidates, task_id=task_id, doc_name=getattr(args, "doc_name", None), latest=bool(getattr(args, "latest", False)))
    ob_dir = root / "02_OUTBOX"
    ob_dir.mkdir(parents=True, exist_ok=True)
    outbox_path = _ensure_within(ob_dir, ob_dir / f"{task_id}.result.md")
    tmp_path = _ensure_within(ob_dir, ob_dir / f".{task_id}.{os.getpid()}.{uuid4_hex()[:6]}.pull_doc.tmp")
    try:
        _guard_rclone_arg(selected["remote_path"], "source_doc")
        _guard_rclone_arg(str(tmp_path), "tmp_path")
        proc = _run_rclone(["copyto", selected["remote_path"], str(tmp_path), "--drive-export-formats", "md"])
        if proc.returncode != 0:
            raise BridgeError(f"rclone copyto {selected['remote_path']} failed: {proc.stderr.strip()}")
        if not tmp_path.is_file():
            raise BridgeError(f"rclone copyto produced no file for {selected['remote_path']}")
        raw_content = tmp_path.read_text(encoding="utf-8", errors="replace")
        if not raw_content.strip():
            raise BridgeError(f"Pulled Google Doc '{selected['name']}' is empty")
        if not bool(getattr(args, "allow_unmatched_header", False)) and not re.search(rf"(?i)#\s*result\s*:\s*{re.escape(task_id)}(?![A-Za-z0-9_.-])", raw_content.replace("\\_", "_")):
            raise BridgeError(f"Pulled Google Doc '{selected['name']}' is missing '# Result: {task_id}' header (pass --allow-unmatched-header to override).")
        normalized = raw_content if raw_content.endswith("\n") else raw_content + "\n"
        _atomic_write_text(outbox_path, normalized)
    finally:
        if tmp_path.exists():
            with contextlib.suppress(OSError):
                tmp_path.unlink()
    if sync:
        _rclone_mkdir(f"{remote}/02_OUTBOX")
        _rclone_copyto(str(outbox_path), f"{remote}/02_OUTBOX/{task_id}.result.md")
    ip = _ensure_within(root / "01_INBOX", root / "01_INBOX" / f"{task_id}.md")
    imeta = _parse_inbox_meta(ip.read_text(encoding="utf-8")) if ip.is_file() else {}
    is_synth = _effective_synthetic(bool(getattr(args, "synthetic", False) or imeta.get("synthetic", False)))
    encoded = normalized.encode("utf-8")
    _record_telemetry_event(root, event_type="submit", task_id=task_id, task_type=str(imeta.get("task_type") or ""), repo_name=str(imeta.get("repo") or ""), channel="web-gemini-export-doc", web_model=str(imeta.get("model") or ""), thinking_level=str(imeta.get("thinking") or ""), raw_input_bytes=0, raw_input_tokens_est=0, condensed_result_bytes=len(encoded), condensed_result_tokens_est=_estimate_text_tokens(normalized), latency_s=0.0, status="ok", synthetic=is_synth, note=selected["name"])
    payload: Dict[str, Any] = {"status": "OK", "command": "pull-doc", "taskId": task_id, "source_doc": selected["remote_path"], "doc_name": selected["name"], "mod_time": selected["mod_time"], "search_root": selected["search_root"], "outbox_path": str(outbox_path), "bytes": len(encoded), "sha256": hashlib.sha256(encoded).hexdigest(), "channel": "web-gemini-export-doc", "synthetic": is_synth, "synced": sync, "collected": False, "next_step": f"agy-bridge collect --task-id {task_id}"}
    if bool(getattr(args, "collect", False)):
        cres = _collect_task(root=root, remote=remote, sync=sync, task_id=task_id, min_chars=1, synthetic=is_synth, default_channel="web-gemini-export-doc")
        payload.update({"collected": True, "collect_result": cres, "archive_dir": cres["archive_dir"], "result_path": cres["result_path"], "lease": cres["lease"]})
        payload.pop("next_step", None)
    return payload

def _detect_result_channel_meta(result_text: str, default_channel: str) -> Tuple[str, str, float]:
    mc = re.search(r"^-\s+\*\*Channel\*\*:\s+`([^`]+)`", result_text, re.MULTILINE)
    mm = re.search(r"^-\s+\*\*Model\*\*:\s+`([^`]+)`", result_text, re.MULTILINE)
    ml = re.search(r"^-\s+\*\*Latency\*\*:\s+`([0-9.]+)s`", result_text, re.MULTILINE)
    lat = 0.0
    if ml:
        with contextlib.suppress(ValueError):
            lat = float(ml.group(1))
    return (mc.group(1).strip() if mc else default_channel), (mm.group(1).strip() if mm else ""), lat

def _archive_outbox_assets(root: Path, archive_dir: Path, task_id: str) -> Tuple[Dict[str, str], List[str]]:
    amap, apaths = {}, []
    oa = _ensure_within(root / "02_OUTBOX", root / "02_OUTBOX" / f"{task_id}_assets")
    if oa.is_dir():
        aa = _ensure_within(archive_dir, archive_dir / "assets")
        aa.mkdir(parents=True, exist_ok=True)
        for af in sorted(oa.iterdir()):
            if af.is_file():
                dst = aa / af.name
                shutil.copy2(af, dst)
                for k in (str(af), str(af.resolve()), af.name):
                    amap[k] = str(dst)
                apaths.append(str(dst))
        shutil.rmtree(oa, ignore_errors=True)
    return amap, apaths

def _collect_task(
    root: Path, remote: str, sync: bool, task_id: str, *, min_chars: int = 1,
    synthetic: bool = False, default_channel: str = "manual", trigger_id: Optional[str] = None,
    decision_id: Optional[str] = None, session_hash: Optional[str] = None, offload_id: Optional[str] = None,
    attempt_id: Optional[str] = None,
) -> Dict[str, Any]:
    import hashlib
    task_id = _validate_task_id(task_id)
    with _bridge_state_lock(root):
        ip = _ensure_within(root / "01_INBOX", root / "01_INBOX" / f"{task_id}.md")
        op = _ensure_within(root / "02_OUTBOX", root / "02_OUTBOX" / f"{task_id}.result.md")
        lp, _mp = root / "00_STATE" / "LEASE.json", root / "00_STATE" / "MANIFEST.json"
        if sync:
            for rf, lf in ((f"{remote}/02_OUTBOX/{task_id}.result.md", op), (f"{remote}/01_INBOX/{task_id}.md", ip), (f"{remote}/00_STATE/MANIFEST.json", _mp), (f"{remote}/00_STATE/LEASE.json", lp)):
                _rclone_pull_if_newer(rf, lf)
        if not op.is_file():
            raise BridgeError(f"Outbox result not found: {op}")
        result_text = op.read_text(encoding="utf-8")
        if len(result_text.strip()) < max(1, int(min_chars)):
            raise BridgeError(f"Outbox result {op} is too short ({len(result_text.strip())} chars < {min_chars})")
        inbox_text = ip.read_text(encoding="utf-8") if ip.is_file() else ""
        imeta = _parse_inbox_meta(inbox_text) if inbox_text else {}
        is_synth = _effective_synthetic(bool(synthetic or imeta.get("synthetic", False)))
        arch_dir = _ensure_within(root / "03_ARCHIVE", root / "03_ARCHIVE" / task_id)
        arch_dir.mkdir(parents=True, exist_ok=True)
        arch_res = _ensure_within(arch_dir, arch_dir / f"{task_id}.result.md")
        _atomic_write_text(arch_res, result_text)
        if ip.is_file():
            _atomic_write_text(_ensure_within(arch_dir, arch_dir / f"{task_id}.md"), inbox_text)
            ip.unlink()
        op.unlink()
        _archive_outbox_assets(root, arch_dir, task_id)
        rbytes = result_text.encode("utf-8")
        rsha, est_saved = hashlib.sha256(rbytes).hexdigest(), int(imeta.get("estimated_saved_tokens") or 4000)
        cum_saved = _update_manifest_record(root, {
            "task_id": task_id, "task_type": imeta.get("task_type", "unknown"), "title": imeta.get("title", task_id),
            "model": imeta.get("model"), "thinking": imeta.get("thinking"), "repo": imeta.get("repo"),
            "status": "completed", "synthetic": is_synth, "estimated_saved_tokens": est_saved,
            "result_bytes": len(rbytes), "result_sha256": rsha, "packed_at": imeta.get("packed_at"), "collected_at": _utc_now_iso(),
        }, upsert=True)
        lease = _read_json(lp, default=_default_lease())
        lease_released = lease.get("task_id") == task_id
        if lease_released:
            lease = {**_default_lease(), "last_task_id": task_id}
            _atomic_write_json(lp, lease)
            _reset_dynamic_gem_slots(root, remote, sync=False)
        if sync:
            _rclone_mkdir(f"{remote}/03_ARCHIVE/{task_id}")
            _rclone_copy_dir(arch_dir, f"{remote}/03_ARCHIVE/{task_id}")
            _rclone_copyto(str(_mp), f"{remote}/00_STATE/MANIFEST.json")
            if lease_released:
                _rclone_copyto(str(lp), f"{remote}/00_STATE/LEASE.json")
                _rclone_mkdir(f"{remote}/06_GEM_SLOTS")
                for sn in GEM_DYNAMIC_SLOT_FILES:
                    _rclone_copyto(str(root / "06_GEM_SLOTS" / sn), f"{remote}/06_GEM_SLOTS/{sn}")
            _rclone_delete_if_exists(f"{remote}/01_INBOX/{task_id}.md")
            _rclone_delete_if_exists(f"{remote}/02_OUTBOX/{task_id}.result.md")
        dchan, dmod, dlat = _detect_result_channel_meta(result_text, default_channel)
        _record_telemetry_event(root, event_type="collect", task_id=task_id, task_type=str(imeta.get("task_type") or ""), repo_name=str(imeta.get("repo") or ""), channel=dchan, web_model=dmod or str(imeta.get("model") or ""), thinking_level=str(imeta.get("thinking") or ""), raw_input_bytes=len(inbox_text.encode("utf-8")) if inbox_text else 0, raw_input_tokens_est=_estimate_text_tokens(inbox_text) if inbox_text else max(0, est_saved // 4), condensed_result_bytes=len(rbytes), condensed_result_tokens_est=_estimate_text_tokens(result_text), latency_s=dlat, status="ok", synthetic=is_synth, trigger_id=trigger_id, decision_id=decision_id, session_hash=session_hash, offload_id=offload_id, attempt_id=attempt_id)
        return {"status": "OK", "command": "collect", "taskId": task_id, "archive_dir": str(arch_dir), "result_path": str(arch_res), "result_bytes": len(rbytes), "result_sha256": rsha, "estimated_saved_tokens": est_saved, "cumulative_estimated_saved_tokens": cum_saved, "synthetic": is_synth, "synced": sync, "lease": lease, "lease_released": lease_released}

def cmd_collect(args: argparse.Namespace) -> Dict[str, Any]:
    root, remote = resolve_bridge_root(args.bridge_root), resolve_remote(args.remote)
    sync, skip_r = _resolve_effective_sync(args, remote, allow_fallback=True)
    _ensure_local_dirs(root)
    res = _collect_task(root=root, remote=remote, sync=sync, task_id=args.task_id, min_chars=args.min_chars, synthetic=_effective_synthetic(bool(getattr(args, "synthetic", False))), default_channel="manual", **_extract_correlation_kwargs(args))
    if skip_r:
        res["sync_skipped_reason"] = skip_r
    return res

def cmd_browser(args: argparse.Namespace) -> Dict[str, Any]:
    wr, port = _mod("web_relay"), int(args.port)
    cdp_url = getattr(args, "cdp_url", None) or f"http://127.0.0.1:{port}"
    profile_dir = getattr(args, "profile_dir", None)
    ap_raw = getattr(args, "devtools_active_port_file", None)
    ap_file = Path(ap_raw).expanduser() if ap_raw else None
    try:
        if args.action == "start":
            return wr.browser_start(port=port, profile_dir=profile_dir, url=args.url, headless=bool(args.headless))
        if args.action == "status":
            return wr.browser_status(cdp_url=cdp_url, profile_dir=profile_dir, active_port_file=ap_file)
        if args.action == "connect":
            wait_s = _validate_bounded_float(getattr(args, "wait_allow", DEFAULT_WAIT_ALLOW_SECONDS), "--wait-allow", MIN_WAIT_ALLOW_SECONDS, MAX_WAIT_ALLOW_SECONDS)
            conn_url = getattr(args, "cdp_url", None) or (f"http://127.0.0.1:{port}" if port != wr.DEFAULT_CDP_PORT else None)
            return wr.browser_connect(wait_allow_seconds=wait_s, cdp_url=conn_url, active_port_file=ap_file)
        if args.action == "stop":
            return wr.browser_stop(port=port, profile_dir=profile_dir)
        raise BridgeError(f"Unknown browser action: {args.action}")
    except wr.WebRelayError as exc:
        _raise_relay_error(exc)

def _discover_outbox_task_ids(root: Path, remote: str, sync: bool) -> List[str]:
    tids = set()
    if (ob := root / "02_OUTBOX").is_dir():
        for p in ob.glob("*.result.md"):
            if not p.name.startswith("."):
                tids.add(p.name[:-len(".result.md")])
    if sync:
        for it in _rclone_lsjson_dir(f"{remote}/02_OUTBOX"):
            if not it.get("IsDir") and (n := str(it.get("Name") or it.get("Path") or "")) and not n.startswith(".") and n.endswith(".result.md"):
                tids.add(n[:-len(".result.md")])
    return sorted(tids)

def _watch_poll_once(root: Path, remote: str, sync: bool, min_chars: int, synthetic: bool) -> Dict[str, Any]:
    with _bridge_state_lock(root):
        disc, coll, errs = _discover_outbox_task_ids(root, remote, sync), [], []
        for tid in disc:
            try:
                stid = _validate_task_id(tid)
                _ensure_within(root / "02_OUTBOX", root / "02_OUTBOX" / f"{stid}.result.md")
                coll.append(_collect_task(root=root, remote=remote, sync=sync, task_id=stid, min_chars=min_chars, synthetic=synthetic, default_channel="drive-outbox"))
            except BridgeError as exc:
                errs.append({"taskId": tid, "error": str(exc)})
        return {"checked_at": _utc_now_iso(), "discovered_count": len(disc), "collected_count": len(coll), "collected": coll, "errors": errs}

def cmd_watch(args: argparse.Namespace) -> Dict[str, Any]:
    import signal
    root, remote = resolve_bridge_root(args.bridge_root), resolve_remote(args.remote)
    sync, min_chars, synth = not args.no_sync, int(args.min_chars), _effective_synthetic(bool(getattr(args, "synthetic", False)))
    _ensure_local_dirs(root)
    if args.once:
        return {"status": "OK", "command": "watch", "once": True, "bridge_root": str(root), "remote": remote, "synced": sync, **_watch_poll_once(root, remote, sync, min_chars, synth)}
    interval, stop_flag = max(5, int(args.interval)), False
    def _stop(_s: int, _f: Any) -> None:
        nonlocal stop_flag
        stop_flag = True
    ot, oi = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    cycles = total_coll = 0
    try:
        while not stop_flag:
            cycles += 1
            cyc = _watch_poll_once(root, remote, sync, min_chars, synth)
            total_coll += cyc["collected_count"]
            if cyc["collected_count"] > 0 or cyc["errors"] or cycles == 1:
                print(json.dumps({"status": "OK", "command": "watch", "cycle": cycles, "bridge_root": str(root), "remote": remote, **cyc}, ensure_ascii=False), flush=True)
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
    mod = _load_analytics()
    if mod is None:
        raise BridgeError("analytics.py module not found in agy-gemini-bridge directory.")
    tdir = mod.resolve_telemetry_dir(resolve_bridge_root(args.bridge_root))
    base_res = mod.freeze_baseline(tdir, force=bool(args.force)) if args.init_baseline else None
    ref_res = mod.refresh_analytics_outputs(tdir, days=int(args.days), html_out_path=Path(args.html_out).expanduser() if getattr(args, "html_out", None) else None) if args.refresh else None
    rep = mod.build_analytics_report(tdir, days=int(args.days), since_iso=getattr(args, "since", None), until_iso=getattr(args, "until", None), complete_days_only=bool(getattr(args, "complete_days_only", False)), include_synthetic=bool(args.include_synthetic))
    sc, fmt = bool(getattr(args, "show_cost", False)), args.format
    if fmt == "md":
        return mod.render_markdown(rep, show_cost=sc)
    if fmt == "x-thread":
        return mod.render_x_thread(rep)
    if fmt == "html":
        return mod.render_html_dashboard(rep, show_cost=sc)
    if fmt == "all":
        return {"status": "OK", "command": "analytics", "telemetry_dir": str(tdir), "baseline_initialized": base_res is not None, "refreshed": ref_res, "report": rep, "markdown": mod.render_markdown(rep, show_cost=sc), "x_thread": mod.render_x_thread(rep), "html_chars": len(mod.render_html_dashboard(rep, show_cost=sc))}
    return rep

def cmd_stats(args: argparse.Namespace) -> Dict[str, Any]:
    root, remote = resolve_bridge_root(args.bridge_root), resolve_remote(args.remote)
    sync, _ = _resolve_effective_sync(args, remote, allow_fallback=True)
    _ensure_local_dirs(root)
    mp, lp = root / "00_STATE" / "MANIFEST.json", root / "00_STATE" / "LEASE.json"
    if sync:
        _rclone_pull_if_newer(f"{remote}/00_STATE/MANIFEST.json", mp)
        _rclone_pull_if_newer(f"{remote}/00_STATE/LEASE.json", lp)
    manifest, lease = _read_json(mp, default=_default_manifest()), _read_json(lp, default=_default_lease())
    tasks: List[Dict[str, Any]] = list(manifest.get("tasks") or [])
    by_type: Dict[str, Dict[str, int]] = {}
    for t in tasks:
        b = by_type.setdefault(str(t.get("task_type") or "unknown"), {"count": 0, "estimated_saved_tokens": 0})
        b["count"] += 1
        b["estimated_saved_tokens"] += int(t.get("estimated_saved_tokens") or 0)
    return {"status": "OK", "command": "stats", "bridge_root": str(root), "remote": remote, "total_tasks": len(tasks), "completed_tasks": sum(1 for t in tasks if t.get("status") == "completed"), "cumulative_estimated_saved_tokens": sum(int(t.get("estimated_saved_tokens") or 0) for t in tasks), "by_type": by_type, "active_lease": lease, "recent_tasks": tasks[-10:]}

def cmd_mount(args: argparse.Namespace) -> Dict[str, Any]:
    remote = resolve_remote(args.remote)
    if args.dir is not None and str(args.dir).strip().startswith("-"):
        raise BridgeError(f"Invalid mount directory {args.dir!r}: must not start with '-'")
    mdir = Path(args.dir or str(DEFAULT_MOUNT_DIR)).expanduser().resolve()
    _guard_rclone_arg(remote, "remote")
    _guard_rclone_arg(str(mdir), "mount_dir")
    mdir.mkdir(parents=True, exist_ok=True)
    proc = _run_rclone(["mount", remote, str(mdir), "--vfs-cache-mode", "writes", "--daemon"], timeout=30)
    if proc.returncode != 0:
        raise BridgeError(f"rclone mount failed: {proc.stderr.strip()}")
    return {"status": "OK", "command": "mount", "remote": remote, "mount_dir": str(mdir)}

def cmd_umount(args: argparse.Namespace) -> Dict[str, Any]:
    mdir, last_err = Path(args.dir or str(DEFAULT_MOUNT_DIR)).expanduser().resolve(), ""
    for b in ("fusermount3", "fusermount", "umount"):
        if not (exe := shutil.which(b)):
            continue
        proc = subprocess.run(([exe, "-u", str(mdir)] if b.startswith("fusermount") else [exe, str(mdir)]), capture_output=True, text=True, timeout=15, env=os.environ.copy())
        if proc.returncode == 0:
            return {"status": "OK", "command": "umount", "mount_dir": str(mdir), "tool": b}
        last_err = proc.stderr.strip() or proc.stdout.strip()
    raise BridgeError(f"Failed to unmount {mdir}: {last_err or 'no unmount utility found'}")

def cmd_guard(args: argparse.Namespace) -> Dict[str, Any]:
    g = _mod("guard_ops")
    try:
        return g.dispatch_guard_args(args)
    except g.GuardOpsError as exc:
        raise BridgeError(str(exc)) from exc

def _compute_response_cache_key(pr: Any, norm_prompt: str, snapshot_text: str, diff_text: str, extra_text: str, extra_attachments: Sequence[Path], task_type: str, model: str, eff_preset: Optional[str]) -> str:
    import hashlib
    files_digest = ""
    if snapshot_text or diff_text or extra_text or extra_attachments:
        h = hashlib.sha256()
        for label, txt in (("SNAPSHOT:\n", snapshot_text), ("DIFF:\n", diff_text), ("EXTRA:\n", extra_text)):
            if txt:
                h.update(label.encode("utf-8"))
                h.update(txt.encode("utf-8", errors="replace"))
        for att_p in sorted((Path(x) for x in extra_attachments), key=lambda p: p.name):
            h.update(f"ATTACH:{att_p.name}\n".encode("utf-8"))
            with contextlib.suppress(OSError):
                h.update(att_p.read_bytes())
        files_digest = h.hexdigest()
    if hasattr(pr, "compute_response_cache_key"):
        try:
            return str(pr.compute_response_cache_key(norm_prompt, files_digest=files_digest, task_type=task_type, model_tier=str(model or ""), preset=str(eff_preset or "")))
        except TypeError:
            return str(pr.compute_response_cache_key(norm_prompt))
    return hashlib.sha256(json.dumps({"prompt": norm_prompt, "files_digest": files_digest, "task_type": task_type, "model": str(model or ""), "preset": str(eff_preset or "")}, sort_keys=True).encode("utf-8")).hexdigest()

def _write_run_archive_and_manifest(root: Path, task_id: str, prompt_doc: str, result_md: str, *, task_type: str, title: str, used_model: str, thinking: str, repo_name: Optional[str], is_synthetic: bool, est_saved: int, packed_at: str) -> Tuple[Path, Path, Path, bytes, str, int]:
    import hashlib
    arch_dir = _ensure_within(root / "03_ARCHIVE", root / "03_ARCHIVE" / task_id)
    arch_dir.mkdir(parents=True, exist_ok=True)
    arch_inbox = _ensure_within(arch_dir, arch_dir / f"{task_id}.md")
    arch_result = _ensure_within(arch_dir, arch_dir / f"{task_id}.result.md")
    outbox_res = _ensure_within(root / "02_OUTBOX", root / "02_OUTBOX" / f"{task_id}.result.md")
    for p, txt in ((arch_inbox, prompt_doc), (arch_result, result_md), (outbox_res, result_md)):
        _atomic_write_text(p, txt)
    rbytes = result_md.encode("utf-8")
    rsha = hashlib.sha256(rbytes).hexdigest()
    with _bridge_state_lock(root):
        cum_saved = _update_manifest_record(root, {
            "task_id": task_id, "task_type": task_type, "title": title, "model": used_model,
            "thinking": thinking, "repo": repo_name, "status": "completed", "synthetic": is_synthetic,
            "estimated_saved_tokens": est_saved, "result_bytes": len(rbytes), "result_sha256": rsha,
            "packed_at": packed_at, "collected_at": _utc_now_iso(),
        })
    return arch_dir, arch_result, outbox_res, rbytes, rsha, cum_saved

def _execute_fast_run_spec(
    *, root: Path, remote: str, sync: bool, async_sync: bool, task_type: str, title: str, instructions: str,
    project: Optional[str] = None, files: Optional[Sequence[str]] = None, diff: bool = False, extra_context: Optional[str] = None,
    from_brain: Optional[str] = None, brain_max_kb: int = 16, brain_turns: int = 6, max_snapshot_kb: int = 512,
    model: str = "4 Neon", thinking: str = "High", mode: str = "auto", transport: str = "auto", writeback: str = "dom",
    git_remote: Optional[str] = None, sync_repo: Optional[str] = None, allow_dirty: bool = False, attach: Optional[str] = None,
    tool_mode: str = "", timeout: int = 180, cdp_url: str = DEFAULT_CDP_URL, llm_url: str = DEFAULT_LLM_URL,
    llm_model: str = DEFAULT_LLM_MODEL, gem_url: Optional[str] = None, reuse_existing: bool = False, no_launch: bool = False,
    wait_allow_seconds: float = DEFAULT_WAIT_ALLOW_SECONDS, upload_timeout: float = DEFAULT_UPLOAD_TIMEOUT_SECONDS,
    debug_upload: bool = False, active_port_file: Optional[Path] = None, synthetic: bool = False, gem_slots: bool = False,
    cold: bool = False, strict_warm_pool: bool = False, pool_size: Optional[int] = None, sync_skipped_reason: Optional[str] = None,
    trigger_id: Optional[str] = None, decision_id: Optional[str] = None, session_hash: Optional[str] = None,
    offload_id: Optional[str] = None, attempt_id: Optional[str] = None, preset: Optional[str] = None,
    compact: Optional[bool] = None, full_stdout: bool = False, model_explicit: bool = False, no_cache: bool = False,
) -> Dict[str, Any]:
    total_start = time.monotonic()
    _ensure_local_dirs(root)
    is_synthetic = _effective_synthetic(bool(synthetic))
    task_id = _validate_task_id(_generate_task_id(task_type))
    norm_t, norm_wb = (transport or "auto").strip().lower(), (writeback or "dom").strip().lower()
    snap_root = _ensure_within(root / "04_SNAPSHOTS", root / "04_SNAPSHOTS" / "_tasks" / task_id) if (norm_t != "github-mcp" and project) else None
    try:
        return _execute_fast_run_spec_impl(
            root=root, remote=remote, sync=sync, async_sync=async_sync, task_id=task_id, task_snap_root=snap_root,
            total_start=total_start, is_synthetic=is_synthetic, norm_transport=norm_t, norm_writeback=norm_wb,
            task_type=task_type, title=title, instructions=instructions, project=project, files=files, diff=diff,
            extra_context=extra_context, from_brain=from_brain, brain_max_kb=brain_max_kb, brain_turns=brain_turns,
            max_snapshot_kb=max_snapshot_kb, model=model, thinking=thinking, mode=mode, git_remote=git_remote,
            sync_repo=sync_repo, allow_dirty=allow_dirty, attach=attach, tool_mode=tool_mode, timeout=timeout,
            cdp_url=cdp_url, llm_url=llm_url, llm_model=llm_model, gem_url=gem_url, reuse_existing=reuse_existing,
            no_launch=no_launch, wait_allow_seconds=wait_allow_seconds, upload_timeout=upload_timeout,
            debug_upload=debug_upload, active_port_file=active_port_file, gem_slots=gem_slots, cold=cold,
            strict_warm_pool=strict_warm_pool, pool_size=pool_size, sync_skipped_reason=sync_skipped_reason,
            trigger_id=trigger_id, decision_id=decision_id, session_hash=session_hash, offload_id=offload_id,
            attempt_id=attempt_id, preset=preset, compact=compact, full_stdout=full_stdout,
            model_explicit=model_explicit, no_cache=no_cache,
        )
    finally:
        if snap_root is not None:
            shutil.rmtree(snap_root, ignore_errors=True)

def _execute_fast_run_spec_impl(
    *, root: Path, remote: str, sync: bool, async_sync: bool, task_id: str, task_snap_root: Optional[Path],
    total_start: float, is_synthetic: bool, norm_transport: str, norm_writeback: str, task_type: str, title: str,
    instructions: str, project: Optional[str] = None, files: Optional[Sequence[str]] = None, diff: bool = False,
    extra_context: Optional[str] = None, from_brain: Optional[str] = None, brain_max_kb: int = 16, brain_turns: int = 6,
    max_snapshot_kb: int = 512, model: str = "4 Neon", thinking: str = "High", mode: str = "auto",
    git_remote: Optional[str] = None, sync_repo: Optional[str] = None, allow_dirty: bool = False,
    attach: Optional[str] = None, tool_mode: str = "", timeout: int = 180, cdp_url: str = DEFAULT_CDP_URL,
    llm_url: str = DEFAULT_LLM_URL, llm_model: str = DEFAULT_LLM_MODEL, gem_url: Optional[str] = None,
    reuse_existing: bool = False, no_launch: bool = False, wait_allow_seconds: float = DEFAULT_WAIT_ALLOW_SECONDS,
    upload_timeout: float = DEFAULT_UPLOAD_TIMEOUT_SECONDS, debug_upload: bool = False, active_port_file: Optional[Path] = None,
    gem_slots: bool = False, cold: bool = False, strict_warm_pool: bool = False, pool_size: Optional[int] = None,
    sync_skipped_reason: Optional[str] = None, trigger_id: Optional[str] = None, decision_id: Optional[str] = None,
    session_hash: Optional[str] = None, offload_id: Optional[str] = None, attempt_id: Optional[str] = None,
    preset: Optional[str] = None, compact: Optional[bool] = None, full_stdout: bool = False,
    model_explicit: bool = False, no_cache: bool = False,
) -> Dict[str, Any]:
    import tempfile
    cfg, pr, wr = _read_user_guard_config_raw(), _mod("pool_router"), _mod("web_relay")
    extra_atts = _parse_extra_attachments(attach)
    red_instr, red_cnt = _mod("redact_text")(instructions)
    if len(red_instr.encode("utf-8")) > 8192 and not _looks_like_diff_text(red_instr) and len(red_instr.splitlines()) >= 10 and _CLI_LOG_LINE_RE.search(red_instr):
        red_instr = _mod("compact_tool_stdout")(red_instr, is_diff=False, max_bytes=8192)
    red_instr, eff_preset, eff_compact = _apply_poteto_preset_if_active(red_instr, preset=preset, compact=compact, task_type=task_type, cfg=cfg)
    ctx = _load_context_bundle_inputs(root, task_snap_root if task_snap_root is not None else (root / "04_SNAPSHOTS"), project=project, files=files, diff=diff, max_snapshot_kb=max_snapshot_kb, extra_context=extra_context, from_brain=from_brain, brain_max_kb=brain_max_kb, brain_turns=brain_turns, need_snapshot=(norm_transport != "github-mcp"))
    red_cnt += ctx["redaction_count"]
    snap_res, repo_name, snap_txt, diff_txt, extra_txt, snap_bytes, diff_bytes = ctx["snapshot_res"], ctx["repo_name"], ctx["snapshot_text"], ctx["diff_text"], ctx["extra_text"], ctx["snapshot_bytes"], ctx["diff_bytes"]
    doc_kw: Dict[str, Any] = dict(task_id=task_id, task_type=task_type, title=title, model=model, thinking=thinking, instructions=red_instr, repo_name=repo_name, snapshot_text=snap_txt, diff_text=diff_txt, extra_text=extra_txt, synthetic=is_synthetic)
    prelim = _build_inbox_document(**doc_kw, estimated_saved_tokens=0)
    est_saved = _estimate_saved_tokens(snap_bytes, diff_bytes, len(prelim.encode("utf-8")), task_type, context_text=prelim)
    prompt_text = _build_inbox_document(**doc_kw, estimated_saved_tokens=est_saved)
    inbox_meta = {"task_id": task_id, "task_type": task_type, "title": title, "model": model, "thinking": thinking, "repo": repo_name, "estimated_saved_tokens": est_saved, "synthetic": is_synthetic, "packed_at": _utc_now_iso()}
    prompt_chars, raw_bytes, full_inbox_tokens, prompt_tokens_est = len(prompt_text), len(prompt_text.encode("utf-8")), _estimate_text_tokens(prompt_text), _estimate_text_tokens(red_instr)
    bundle_tokens_est = max(0, full_inbox_tokens - prompt_tokens_est)
    input_scope = "full_inbox" if (snap_bytes > 0 or diff_bytes > 0 or extra_txt) else "prompt_only"
    try:
        cache_ttl_s = float(900 if cfg.get("response_cache_ttl_s", 900) is None else cfg.get("response_cache_ttl_s", 900))
    except (TypeError, ValueError):
        cache_ttl_s = 900.0
    cache_eligible = not no_cache and cache_ttl_s > 0 and (mode or "auto").strip().lower() != "bundle" and not tool_mode and pr is not None and hasattr(pr, "lookup_response_cache")
    cache_key = ""
    if cache_eligible and (cache_key := _compute_response_cache_key(pr, " ".join(red_instr.split()), snap_txt, diff_txt, extra_txt, extra_atts, task_type, model, eff_preset)):
        try:
            cached_entry = pr.lookup_response_cache(root, cache_key, ttl_s=cache_ttl_s)
        except Exception:
            cached_entry = None
        cached_md = str((cached_entry or {}).get("result_md") or "") if isinstance(cached_entry, dict) else ""
        if cached_md.strip():
            cmeta = cached_entry.get("meta") if isinstance(cached_entry.get("meta"), dict) else {}
            cmodel = str(cmeta.get("selected_model") or model)
            _, arch_res, outbox_res, cbytes, csha, cum_saved = _write_run_archive_and_manifest(root, task_id, prompt_text, cached_md, task_type=task_type, title=title, used_model=cmodel, thinking=thinking, repo_name=repo_name, is_synthetic=is_synthetic, est_saved=est_saved, packed_at=inbox_meta["packed_at"])
            cout_tok = _estimate_text_tokens(cached_md)
            disp_cached, r_chars = _compact_reingest_if_needed(cached_md, result_path=outbox_res, full_stdout=full_stdout, cfg=cfg)
            r_tok = _estimate_reingest_saved_tokens(cached_md, disp_cached, r_chars)
            _record_telemetry_event(root, event_type="collect", task_id=task_id, task_type=task_type, repo_name=repo_name or "", channel="response-cache", web_model=cmodel, thinking_level=thinking, raw_input_bytes=raw_bytes, raw_input_tokens_est=full_inbox_tokens, condensed_result_bytes=len(cbytes), condensed_result_tokens_est=cout_tok, latency_s=0.0, status="ok", synthetic=is_synthetic, note="response_cache_hit", input_scope=input_scope, prompt_tokens_est=prompt_tokens_est, bundle_tokens_est=bundle_tokens_est, trigger_id=trigger_id, decision_id=decision_id, session_hash=session_hash, offload_id=offload_id, attempt_id=attempt_id, pool="response-cache", preset=eff_preset or None, reingest_saved_tokens_est=r_tok if r_tok > 0 else None)
            cout: Dict[str, Any] = {
                "status": "OK", "command": "run", "task_id": task_id, "taskId": task_id, "mode": "response-cache",
                "channel": "response-cache", "pool": "response-cache", "response_cache_hit": True, "response_cache_key": cache_key,
                "selected_model": cmodel, "thinking": thinking, "latency_s": 0.0, "elapsed_ms": 0, "total_wall_s": 0.0,
                "result_path": str(arch_res), "outbox_path": str(outbox_res), "result_bytes": len(cbytes), "result_sha256": csha,
                "estimated_saved_tokens": est_saved, "cumulative_estimated_saved_tokens": cum_saved, "redaction_count": red_cnt,
                "input_tokens_est": full_inbox_tokens, "output_tokens_est": cout_tok, "prompt_tokens_est": prompt_tokens_est,
                "bundle_tokens_est": bundle_tokens_est, "input_scope": input_scope, "reingest_saved_chars": r_chars,
                "reingest_saved_tokens_est": r_tok, "synthetic": is_synthetic, "synced": False, "sync_queued": False, "result_md": disp_cached,
            }
            if eff_preset:
                cout["preset"] = eff_preset
            if eff_compact:
                cout["compact"] = True
            if sync_skipped_reason:
                cout["sync_skipped_reason"] = sync_skipped_reason
            return cout
    lease_path = _write_task_lease(root, task_id, holder="gemini", task_type=task_type, model=model, thinking=thinking, note="Fast-path in-flight execution")
    policy_nl = _effective_no_launch_from_policy()
    reuse_existing, no_launch, selected_mode = bool(reuse_existing or policy_nl), bool(no_launch or reuse_existing or policy_nl), mode
    if selected_mode == "ego-browser" and (no_launch or reuse_existing):
        raise BridgeError("Argument conflict: --mode ego-browser cannot be combined with --no-launch or --reuse-existing" + (" (browser_policy='existing-only' is active)" if policy_nl else ""))
    if selected_mode == "auto":
        em_auto = str(model) if (model_explicit or str(model).strip().lower() not in ("", "4 neon")) else None
        selected_mode, _ = select_auto_mode(cdp_url=cdp_url, llm_url=llm_url, prompt_chars=prompt_chars, reuse_existing=reuse_existing, no_launch=no_launch, has_attach=bool(extra_atts or files or diff or snap_bytes > 0 or diff_bytes > 0), active_port_file=active_port_file, task_type=task_type, model=em_auto, cfg=cfg, local_llm_auto=_effective_local_llm_auto(cfg))
    snap_file = getattr(snap_res, "snapshot_md_path", None) or getattr(snap_res, "snapshot_file", None) if snap_res is not None else None
    bundle_tmp_ctx = tempfile.TemporaryDirectory(prefix="agy_run_bundle_")
    try:
        prep = _prepare_browser_relay_payload(root=root, task_id=task_id, prompt_text=prompt_text, inbox_meta=dict(inbox_meta), extra_attachments=extra_atts, transport=norm_transport, project_dir=project, files=list(files or ()), instructions_override=red_instr, writeback_mode=norm_writeback, remote_name=git_remote, sync_repo=sync_repo, allow_dirty=allow_dirty, bundle_tmp_dir=Path(bundle_tmp_ctx.name), snapshots_root=task_snap_root, prefer_gem_slots=False, cfg=cfg)
        local_direct = (not sync) and (prep["transport"] in ("inline", "bundle") or norm_transport in ("inline", "bundle"))
        if gem_slots and not local_direct:
            gdir = root / "06_GEM_SLOTS"
            gdir.mkdir(parents=True, exist_ok=True)
            atxt = _build_active_task_slot(task_id, task_type, title, model, thinking, red_instr, est_saved, repo_name, bool(snap_txt.strip()), bool(diff_txt.strip()), bool(extra_txt.strip()), is_synthetic)
            _atomic_write_text(gdir / "02_ACTIVE_TASK.txt", atxt + ("" if atxt.endswith("\n") else "\n"))
            _atomic_write_text(gdir / "03_CODE_SNAPSHOT.txt", snap_txt if snap_txt.strip() else GEM_IDLE_PLACEHOLDERS["03_CODE_SNAPSHOT.txt"])
        eff_snap = None if prep["transport"] in ("inline", "github-mcp") else (prep["snapshot_path"] or (snap_file if norm_transport == "bundle" else None))
        eff_extras, task_text, att_mode = prep["extra_attachments"], prep["task_text"], prep["attachment_mode"]
        relay_started = time.monotonic()

        def _invoke_channel(cur_t: str, cur_s: Optional[Path], cur_ex: Sequence[Path], cur_tid: str) -> Tuple[str, Dict[str, Any], str, str, Optional[str]]:
            if selected_mode == "local-llm":
                return _relay_via_local_llm(task_id=cur_tid, prompt_text=cur_t, llm_url=llm_url, llm_model=llm_model, timeout=timeout, cfg=cfg), {}, llm_model, selected_mode, None
            if selected_mode == "http-api":
                r, m = _relay_via_http_api_channel(task_id=cur_tid, prompt_text=cur_t, model=str(model) if model_explicit else None, cfg=cfg, timeout=timeout)
                return r, m, str(m.get("selected_model") or model), selected_mode, None
            if selected_mode in ("ego-browser", "browser-harness", "cdp"):
                aod = _ensure_within(root / "02_OUTBOX", root / "02_OUTBOX" / f"{cur_tid}_assets") if (selected_mode == "ego-browser" or tool_mode) else None
                return _execute_web_relay_with_failover(root=root, task_id=cur_tid, selected_mode=selected_mode, task_text=cur_t, snapshot_path=cur_s, extra_attachments=list(cur_ex), target_model=str(model), target_thinking=str(thinking), timeout=timeout, explicit_gem_url=gem_url, task_type=task_type, cfg=cfg, cdp_url=cdp_url, llm_url=llm_url, llm_model=llm_model, wait_allow_seconds=wait_allow_seconds, upload_timeout=upload_timeout, debug_upload=debug_upload, active_port_file=active_port_file, tool_mode=tool_mode, assets_out_dir=aod, use_warm=not cold, cold=cold, strict_warm=strict_warm_pool, pool_size=pool_size, inline_fallback=True, prompt_chars=len(cur_t), has_files_or_diff=bool(files or diff or cur_s is not None or cur_ex), allow_cross_pool_fallback=(mode == "auto"), model_explicit=model_explicit)
            raise BridgeError(f"Unsupported run mode: {selected_mode}")

        auto_hop, auto_files, auto_rej = 0, [], []
        if selected_mode == "bundle":
            copied, clip_tool = _try_copy_clipboard(task_text)
            _write_task_lease(root, task_id, holder="gemini", task_type=task_type, model=model, thinking=thinking, note="Waiting manual bundle submit")
            inbox_path = _ensure_within(root / "01_INBOX", root / "01_INBOX" / f"{task_id}.md")
            _atomic_write_text(inbox_path, task_text)
            twall = round(max(0.0, time.monotonic() - total_start), 3)
            sf = "" if sync else " --no-sync"
            bout: Dict[str, Any] = {"status": "OK", "command": "run", "mode": "bundle", "channel": selected_mode, "task_id": task_id, "taskId": task_id, "elapsed_ms": int(round(twall * 1000)), "total_wall_s": twall, "inbox_path": str(inbox_path), "clipboard_copied": copied, "clipboard_tool": clip_tool, "transport": prep["transport"], "synced": sync, "next_step": f"Paste into gemini.google.com/app, then run: agy-bridge submit{sf} --task-id {task_id} --clipboard && agy-bridge collect{sf} --task-id {task_id}"}
            if sync_skipped_reason:
                bout["sync_skipped_reason"] = sync_skipped_reason
            return bout
        result_md, cdp_meta, used_model, selected_mode, att_ovr = _invoke_channel(task_text, eff_snap, eff_extras, task_id)
        att_mode = att_ovr or att_mode
        if os.environ.get("AGY_ENABLE_AUTO_FILE_BUNDLE", "").strip() == "1" and project and (req_nf := extract_need_files_marker(result_md)):
            acc_nf, auto_rej = resolve_need_files_safe(req_nf, project)
            if acc_nf:
                hplan = plan_bundle_attachments(acc_nf, extra_text=red_instr, cfg=cfg, bundle_dir=Path(bundle_tmp_ctx.name), task_id=f"{task_id}_hop1")
                hp = [red_instr, "[AGY_AUTO_FILE_BUNDLE]\nProvide final answer using the requested files below."] + ([hplan.inline_text] if hplan.inline_text else [])
                result_md, cdp_meta, used_model, selected_mode, hop_att = _invoke_channel("\n\n".join(p for p in hp if p).strip(), hplan.upload_files[0] if hplan.upload_files else None, hplan.upload_files[1:] if len(hplan.upload_files) > 1 else [], f"{task_id}_hop1")
                att_mode = hop_att or att_mode
                auto_hop, auto_files = 1, [p.relative_to(Path(project).expanduser().resolve()).as_posix() for p in acc_nf]
        relay_latency_s = float(cdp_meta.get("latency_s") or round(max(0.0, time.monotonic() - relay_started), 3))
    except (BridgeTimeoutError, wr.WebRelayTimeoutError) as exc:
        _re_raise_with_partial_saved(root, task_id, exc)
    except Exception as exc:
        _release_task_lease_on_error(root, task_id, task_type=task_type, model=model, thinking=thinking, exc=exc)
        raise
    finally:
        with contextlib.suppress(Exception):
            bundle_tmp_ctx.cleanup()
    arch_dir, arch_res, outbox_res, rbytes, rsha, cum_saved = _write_run_archive_and_manifest(root, task_id, task_text, result_md, task_type=task_type, title=title, used_model=used_model, thinking=thinking, repo_name=repo_name, is_synthetic=is_synthetic, est_saved=est_saved, packed_at=inbox_meta["packed_at"])
    if cache_eligible and cache_key and selected_mode != "bundle" and result_md.strip() and pr is not None and hasattr(pr, "store_response_cache"):
        with contextlib.suppress(Exception):
            pr.store_response_cache(root, cache_key, result_md=result_md, meta={"selected_model": used_model, "channel": selected_mode, "task_type": task_type, "preset": eff_preset or ""}, ttl_s=cache_ttl_s)
    amap, apaths = _archive_outbox_assets(root, arch_dir, task_id)
    out_tok = _estimate_text_tokens(result_md)
    with _bridge_state_lock(root):
        _write_task_lease(root, task_id, holder="idle", task_type=task_type, model=used_model, thinking=thinking, note="Fast-path completed")
    disp_md, r_chars = _compact_reingest_if_needed(result_md, result_path=outbox_res, full_stdout=full_stdout, cfg=cfg)
    r_tok = _estimate_reingest_saved_tokens(result_md, disp_md, r_chars)
    slot_tel = _extract_slot_telemetry(cdp_meta)
    extra_tel = _telemetry_extra_kwargs(channel=selected_mode, cdp_meta=cdp_meta, preset=eff_preset, reingest_saved_tokens=r_tok, local_tokens=(full_inbox_tokens + out_tok) if selected_mode == "local-llm" else None)
    run_note = _format_relay_note(f"fast_run transport={prep['transport']} warm={bool(cdp_meta.get('warm_pool'))}", cdp_meta)
    _record_telemetry_event(root, event_type="collect", task_id=task_id, task_type=task_type, repo_name=repo_name or "", channel=selected_mode, web_model=used_model, thinking_level=thinking, raw_input_bytes=raw_bytes, raw_input_tokens_est=full_inbox_tokens, condensed_result_bytes=len(rbytes), condensed_result_tokens_est=out_tok, latency_s=relay_latency_s, status="ok", synthetic=is_synthetic, note=run_note, input_scope=input_scope, prompt_tokens_est=prompt_tokens_est, bundle_tokens_est=bundle_tokens_est, trigger_id=trigger_id, decision_id=decision_id, session_hash=session_hash, offload_id=offload_id, attempt_id=attempt_id, reingest_saved_tokens_est=r_tok if r_tok > 0 else None, **{k: v for k, v in extra_tel.items() if k != "reingest_saved_tokens_est"}, **slot_tel)
    sync_queued = False
    if sync:
        ops = [{"kind": "mkdir", "dst": f"03_ARCHIVE/{task_id}"}, {"kind": "copydir", "src": str(arch_dir), "dst": f"03_ARCHIVE/{task_id}"}, {"kind": "copyto", "src": str(root / "00_STATE" / "MANIFEST.json"), "dst": "00_STATE/MANIFEST.json"}]
        if async_sync:
            _enqueue_sync_job(root, remote, ops)
            sync_queued = True
        else:
            for op in ops:
                _exec_sync_op(remote, op, check_exists=False)
    twall = round(max(0.0, time.monotonic() - total_start), 3)
    out: Dict[str, Any] = {
        "status": "OK", "command": "run", "task_id": task_id, "taskId": task_id, "mode": selected_mode,
        "channel": selected_mode, "pool": _derive_pool_name(selected_mode), "transport": prep["transport"],
        "writeback": norm_writeback, "attachment_mode": att_mode, "selected_model": used_model, "thinking": thinking,
        "latency_s": relay_latency_s, "elapsed_ms": int(round(twall * 1000)), "total_wall_s": twall,
        "result_path": str(arch_res), "outbox_path": str(outbox_res), "result_bytes": len(rbytes), "result_sha256": rsha,
        "estimated_saved_tokens": est_saved, "cumulative_estimated_saved_tokens": cum_saved, "redaction_count": red_cnt,
        "task_lease_path": str(lease_path), "input_tokens_est": full_inbox_tokens, "output_tokens_est": out_tok,
        "prompt_tokens_est": prompt_tokens_est, "bundle_tokens_est": bundle_tokens_est, "input_scope": input_scope,
        "reingest_saved_chars": r_chars, "reingest_saved_tokens_est": r_tok, "synthetic": is_synthetic,
        "synced": bool(sync and not async_sync), "sync_queued": sync_queued, "response_cache_hit": False, "result_md": disp_md,
    }
    if eff_preset:
        out["preset"] = eff_preset
    if eff_compact:
        out["compact"] = True
    if auto_hop:
        out["auto_file_bundle_hop"], out["auto_bundled_files"] = auto_hop, auto_files
    if auto_rej:
        out["auto_bundle_rejected"] = auto_rej
    for k in ("warm_pool", "spa_reset_used", "model_skipped", "tab_id", "wait_reason", "timing_ms", "chat_url", "saved_assets", "fallback_used", "cascade_hops", "account_index", "gemini_account_prefix", "channel_failover_from", "channel_failover_reason", "picker_items_seen", "model_select_attempts", "model_mismatch", "reported_model_raw"):
        if k in cdp_meta:
            out[k] = cdp_meta[k]
    out.update(slot_tel)
    if cdp_meta.get("saved_assets"):
        if apaths:
            upd = []
            for ra in cdp_meta["saved_assets"]:
                rs = str(ra)
                m = amap.get(rs)
                if not m:
                    with contextlib.suppress(OSError):
                        m = amap.get(str(Path(rs).resolve()))
                upd.append(m or amap.get(Path(rs).name) or rs)
            out["saved_assets"] = upd
        else:
            aa = _ensure_within(arch_dir, arch_dir / "assets")
            upd = []
            for ra in cdp_meta["saved_assets"]:
                pa = Path(str(ra))
                if pa.is_file():
                    aa.mkdir(parents=True, exist_ok=True)
                    dst = aa / pa.name
                    shutil.copy2(pa, dst)
                    upd.append(str(dst))
                else:
                    upd.append(str(ra))
            out["saved_assets"] = upd
    if sync_skipped_reason:
        out["sync_skipped_reason"] = sync_skipped_reason
    return out

def cmd_run(args: argparse.Namespace) -> Dict[str, Any]:
    root, remote = resolve_bridge_root(args.bridge_root), resolve_remote(args.remote)
    sync, skip_r = _resolve_effective_sync(args, remote, allow_fallback=True)
    files = _flatten_files_arg(getattr(args, "files", None))
    ri, rp = getattr(args, "instructions", None), getattr(args, "prompt", None)
    instructions = str(ri) if (ri is not None and str(ri).strip()) else (str(rp) if (rp is not None and str(rp).strip()) else "")
    if not instructions:
        raise BridgeError("Either positional prompt or --instructions is required for `run`")
    rt = getattr(args, "title", None)
    title = str(rt).strip() if (rt is not None and str(rt).strip()) else _auto_title_from_prompt(_mod("redact_text")(instructions)[0], max_len=48)
    policy_nl = _effective_no_launch_from_policy()
    reuse_existing = bool(getattr(args, "reuse_existing", False) or getattr(args, "attach_existing", False) or policy_nl)
    no_launch = bool(getattr(args, "no_launch", False) or reuse_existing or policy_nl)
    ap_raw = getattr(args, "devtools_active_port_file", None)
    return _execute_fast_run_spec(
        root=root, remote=remote, sync=sync, async_sync=bool(getattr(args, "async_sync", False)),
        task_type=args.type, title=title, instructions=instructions, project=getattr(args, "project", None),
        files=files, diff=bool(getattr(args, "diff", False)), extra_context=getattr(args, "extra_context", None),
        from_brain=getattr(args, "from_brain", None), brain_max_kb=int(getattr(args, "brain_max_kb", 16) or 16),
        brain_turns=int(getattr(args, "brain_turns", 6) or 6), max_snapshot_kb=int(getattr(args, "max_snapshot_kb", 512)),
        model=str(getattr(args, "model", "4 Neon")), thinking=str(getattr(args, "thinking", "High")),
        mode=str(getattr(args, "mode", "auto")), transport=str(getattr(args, "transport", "auto")),
        writeback=str(getattr(args, "writeback", "dom")), git_remote=getattr(args, "git_remote", None),
        sync_repo=getattr(args, "sync_repo", None), allow_dirty=bool(getattr(args, "allow_dirty", False)),
        attach=getattr(args, "attach", None), tool_mode=str(getattr(args, "tool_mode", "") or ""),
        timeout=int(getattr(args, "timeout", 180)), cdp_url=str(getattr(args, "cdp_url", DEFAULT_CDP_URL)),
        llm_url=str(getattr(args, "llm_url", DEFAULT_LLM_URL)), llm_model=str(getattr(args, "llm_model", DEFAULT_LLM_MODEL)),
        gem_url=getattr(args, "account_url", None) or getattr(args, "gem_url", None), reuse_existing=reuse_existing,
        no_launch=no_launch, wait_allow_seconds=float(getattr(args, "wait_allow", DEFAULT_WAIT_ALLOW_SECONDS)),
        upload_timeout=float(getattr(args, "upload_timeout", DEFAULT_UPLOAD_TIMEOUT_SECONDS)), debug_upload=bool(getattr(args, "debug_upload", False)),
        active_port_file=Path(ap_raw).expanduser() if ap_raw else None, synthetic=bool(getattr(args, "synthetic", False)),
        gem_slots=bool(getattr(args, "gem_slots", False)), cold=bool(getattr(args, "cold", False)),
        strict_warm_pool=bool(getattr(args, "strict_warm_pool", False)), pool_size=getattr(args, "pool_size", None),
        sync_skipped_reason=skip_r, preset=getattr(args, "preset", None), compact=getattr(args, "compact", None),
        full_stdout=bool(getattr(args, "full_stdout", False)), model_explicit=bool(getattr(args, "model_explicit", False)),
        no_cache=bool(getattr(args, "no_cache", False)), **_extract_correlation_kwargs(args),
    )

def cmd_fanout(args: argparse.Namespace) -> Dict[str, Any]:
    import concurrent.futures
    root, remote = resolve_bridge_root(args.bridge_root), resolve_remote(args.remote)
    sync, skip_r = _resolve_effective_sync(args, remote, allow_fallback=True)
    async_sync = bool((getattr(args, "async_sync", False) or sync) and sync)
    policy_nl = _effective_no_launch_from_policy()
    fan_reuse = bool(getattr(args, "reuse_existing", False) or getattr(args, "attach_existing", False) or policy_nl)
    fan_nl = bool(getattr(args, "no_launch", False) or fan_reuse or policy_nl)
    specs = json.loads(sys.stdin.read() if args.specs == "-" else Path(args.specs).expanduser().read_text(encoding="utf-8"))
    if not isinstance(specs, list) or not specs:
        raise BridgeError("--specs must resolve to a non-empty JSON list of task definitions")
    concurrency, started = max(1, min(8, int(getattr(args, "concurrency", 2) or 2))), time.monotonic()

    def _run_one(item: Dict[str, Any]) -> Dict[str, Any]:
        ir = bool(item.get("reuse_existing", False) or item.get("attach_existing", False) or fan_reuse)
        return _execute_fast_run_spec(
            root=root, remote=remote, sync=sync, async_sync=async_sync, task_type=str(item.get("type") or "research"),
            title=str(item.get("title") or "Fanout Task"), instructions=str(item["instructions"]), project=item.get("project"),
            files=item.get("files"), diff=bool(item.get("diff", False)), extra_context=item.get("extra_context"),
            max_snapshot_kb=int(item.get("max_snapshot_kb") or 512), model=str(item.get("model") or getattr(args, "model", "4 Hydrogen")),
            thinking=str(item.get("thinking") or getattr(args, "thinking", "High")), mode=str(item.get("mode") or getattr(args, "mode", "auto")),
            transport=str(item.get("transport") or getattr(args, "transport", "auto")), writeback=str(item.get("writeback") or "dom"),
            sync_repo=item.get("sync_repo"), allow_dirty=bool(item.get("allow_dirty", False)), timeout=int(item.get("timeout") or getattr(args, "timeout", 180)),
            reuse_existing=ir, no_launch=bool(item.get("no_launch", False) or ir or fan_nl),
            synthetic=bool(item.get("synthetic", getattr(args, "synthetic", False))), cold=bool(getattr(args, "cold", False)), pool_size=concurrency,
        )

    results: List[Optional[Dict[str, Any]]] = [None] * len(specs)
    errors: List[Dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
        fmap = {pool.submit(_run_one, s): i for i, s in enumerate(specs)}
        for fut in concurrent.futures.as_completed(fmap):
            idx = fmap[fut]
            try:
                results[idx] = fut.result()
            except Exception as exc:
                errors.append({"index": idx, "title": specs[idx].get("title"), "error": str(exc)})
                results[idx] = {"status": "ERROR", "index": idx, "error": str(exc)}
    out: Dict[str, Any] = {"status": "OK" if not errors else "PARTIAL_ERROR", "command": "fanout", "total": len(specs), "succeeded": len(specs) - len(errors), "failed": len(errors), "concurrency": concurrency, "wall_s": round(max(0.0, time.monotonic() - started), 3), "synced": sync, "results": results, "errors": errors}
    if skip_r:
        out["sync_skipped_reason"] = skip_r
    return out

def cmd_daemon(args: argparse.Namespace) -> Dict[str, Any]:
    rd, wr, action, sock = _mod("relay_daemon"), _mod("web_relay"), args.action, getattr(args, "sock", None)
    try:
        if action == "status":
            return rd.daemon_status(sock)
        if action == "start":
            return rd.ensure_daemon_started(sock_path=sock, pool_size=getattr(args, "pool_size", None), idle_ttl_s=getattr(args, "idle_ttl", None), default_gemini_url=getattr(args, "gemini_url", None) or wr.DEFAULT_GEMINI_URL)
        if action == "reset":
            return rd.daemon_reset(sock_path=sock, tab_id=getattr(args, "tab_id", None), gemini_url=getattr(args, "gemini_url", None))
        if action == "stop":
            return rd.daemon_stop(sock_path=sock, keep_tabs=bool(getattr(args, "keep_tabs", False)))
    except rd.RelayDaemonError as exc:
        raise BridgeError(str(exc)) from exc
    raise BridgeError(f"Unsupported daemon action: {action}")

def cmd_sync_worker(args: argparse.Namespace) -> Dict[str, Any]:
    root, remote = resolve_bridge_root(args.bridge_root), resolve_remote(args.remote)
    _ensure_local_dirs(root)
    if args.action == "status":
        qpath = _sync_queue_path(root)
        lines = [ln for ln in qpath.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()] if qpath.is_file() else []
        return {"status": "OK", "command": "sync-worker", "queue_path": str(qpath), "pending_jobs": len(lines)}
    res = _flush_sync_queue(root, remote)
    return {"status": "OK" if not res["errors"] else "PARTIAL_ERROR", "command": "sync-worker", **res}

def cmd_github_pull(args: argparse.Namespace) -> Dict[str, Any]:
    gh = _mod("github_mcp")
    try:
        res = gh.pull_github_writeback(project_dir=args.project or Path.cwd(), task_id=args.task_id, remote_name=getattr(args, "git_remote", None), fetch=not bool(getattr(args, "no_fetch", False)), checkout=bool(getattr(args, "checkout", False)))
        return {"status": "OK", "command": "github-pull", **res}
    except gh.GitHubMCPError as exc:
        raise BridgeError(str(exc)) from exc

def cmd_handoff(args: argparse.Namespace) -> Dict[str, Any]:
    root, bh = resolve_bridge_root(args.bridge_root), _mod("brain_handoff")
    try:
        res = bh.build_brain_handoff(args.from_brain, project_dir=getattr(args, "project", None), max_bytes=int(getattr(args, "max_kb", 16) or 16) * 1024, max_turns=int(getattr(args, "brain_turns", 6) or 6))
    except bh.BrainHandoffError as exc:
        raise BridgeError(f"Brain handoff failed: {exc}") from exc
    written: Optional[str] = None
    if out_arg := getattr(args, "out", None):
        out_path = Path(out_arg).expanduser().resolve()
        _atomic_write_text(out_path, res["handoff_md"])
        written = str(out_path)
    _record_telemetry_event(root, event_type="handoff", task_id=f"handoff_{res['conversation_id'][:24]}", task_type="handoff", repo_name=Path(args.project).expanduser().resolve().name if getattr(args, "project", None) else "", channel="brain-handoff", web_model="", thinking_level="", raw_input_bytes=int(res["bytes"]), raw_input_tokens_est=_estimate_text_tokens(res["handoff_md"]), condensed_result_bytes=int(res["bytes"]), condensed_result_tokens_est=_estimate_text_tokens(res["handoff_md"]), latency_s=0.0, status="ok", synthetic=_effective_synthetic(bool(getattr(args, "synthetic", False))), note=f"turns={res['turns_included']}")
    return {"status": "OK", "command": "handoff", "written_path": written, **res}

def cmd_usage(args: argparse.Namespace) -> Union[Dict[str, Any], str]:
    ur = _mod("usage_report")
    rep = ur.build_usage_report(resolve_bridge_root(args.bridge_root), days=int(getattr(args, "days", 14)), today_only=bool(getattr(args, "today", False)), since_iso=getattr(args, "since", None), until_iso=getattr(args, "until", None), include_synthetic=bool(getattr(args, "include_synthetic", False)), model_filter=getattr(args, "model", None), channel_filter=getattr(args, "channel", None), task_type_filter=getattr(args, "task_type", None), include_uncollected=bool(getattr(args, "include_uncollected", False)))
    return rep if getattr(args, "json", False) else ur.render_usage_terminal(rep, show_cost=bool(getattr(args, "show_cost", False)))

def cmd_autopilot(args: argparse.Namespace) -> Dict[str, Any]:
    ap, action, br = _mod("autopilot"), getattr(args, "action", "status"), getattr(args, "bridge_root", None)
    if action == "on":
        return ap.autopilot_enable(mode=getattr(args, "mode", "advisory"), everyday=not bool(getattr(args, "no_everyday", False)), background_dispatch=not bool(getattr(args, "no_bg_dispatch", False)), warm_daemon=not bool(getattr(args, "no_warm", False)), bridge_root=br)
    if action == "off":
        return ap.autopilot_disable(stop_daemon=bool(getattr(args, "stop_daemon", False)), keep_mode=getattr(args, "keep_mode", None))
    if action == "status":
        return ap.autopilot_status(bridge_root=br)
    raise BridgeError(f"Unsupported autopilot action: {action}")

def cmd_jobs(args: argparse.Namespace) -> Dict[str, Any]:
    ap, action = _mod("autopilot"), getattr(args, "action", "list")
    if action == "list":
        jobs = ap.list_jobs(limit=int(getattr(args, "limit", 20)), status_filter=getattr(args, "status", None))
        return {"ok": True, "count": len(jobs), "jobs": jobs}
    if not (job_id := getattr(args, "job_id", None)):
        raise BridgeError(f"jobs {action} requires --job-id")
    if action == "status":
        if (job := ap.get_job(job_id, include_result=bool(getattr(args, "include_result", False)))) is None:
            raise BridgeError(f"Job not found: {job_id}")
        return {"ok": True, "job": job}
    if action == "wait":
        return ap.wait_job(job_id, timeout_s=float(getattr(args, "timeout", 90.0)))
    if action == "cancel":
        return ap.cancel_job(job_id)
    raise BridgeError(f"Unsupported jobs action: {action}")

class _TrackExplicitAction(argparse.Action):
    def __call__(self, parser: argparse.ArgumentParser, namespace: argparse.Namespace, values: Any, option_string: Optional[str] = None) -> None:
        del parser, option_string
        setattr(namespace, self.dest, values)
        setattr(namespace, f"{self.dest}_explicit", True)

_FALLBACK_PRESETS = (
    {"name": "wish-plan", "summary": "Wish-driven architecture and implementation plan"},
    {"name": "wish-audit", "summary": "Adversarial P0-P2 audit with file:line proof"},
    {"name": "wish-implement", "summary": "Bounded implementation with mechanical verification"},
    {"name": "wish-debug", "summary": "Root-cause debugging with minimal patch"},
    {"name": "wish-compress", "summary": "Dense technical compression without losing invariants"},
    {"name": "wish-patch", "summary": "Zero-escape AGY_PATCH_V1 anchored patch output"},
)

def cmd_presets(args: argparse.Namespace) -> Dict[str, Any]:
    del args
    pp = _mod("prompt_presets")
    presets = list(pp.list_presets()) if (pp is not None and hasattr(pp, "list_presets")) else [dict(p) for p in _FALLBACK_PRESETS]
    return {"status": "OK", "command": "presets", "count": len(presets), "presets": presets}

def cmd_pools(args: argparse.Namespace) -> Dict[str, Any]:
    root, cfg, pr, wr = resolve_bridge_root(getattr(args, "bridge_root", None)), _read_user_guard_config_raw(), _mod("pool_router"), _mod("web_relay")
    llm_url = str(cfg.get("local_llm_url") or DEFAULT_LLM_URL)
    if _is_local_llm_reachable.__module__ == __name__ and pr is not None and hasattr(pr, "probe_local_llm_cached"):
        local_ok, local_info = pr.probe_local_llm_cached(llm_url, ttl_s=float(cfg.get("local_llm_health_ttl_s") or 30.0))
    else:
        local_ok = _is_local_llm_reachable(llm_url, timeout=0.5)
        local_info = {"url": llm_url, "healthy": local_ok}
    web_accounts = pr.get_account_pool_status(root, cfg=cfg) if (pr is not None and hasattr(pr, "get_account_pool_status")) else {"accounts": [{"account_index": i, "account_url": u} for i, u in _resolve_configured_account_urls(cfg)]}
    api_ok, api_info = _check_http_api_pool_status(cfg)
    harness_st: Dict[str, Any] = {}
    if hasattr(wr, "get_browser_harness_status"):
        with contextlib.suppress(Exception):
            harness_st = wr.get_browser_harness_status(require_existing_daemon=False)
    return {"status": "OK", "command": "pools", "bridge_root": str(root), "local_llm": {"healthy": bool(local_ok), "url": llm_url, "detail": local_info}, "web_accounts": web_accounts, "http_api": {"available": bool(api_ok), **api_info}, "browser_harness": harness_st}

_ST = {"action": "store_true", "default": False}
_SF = {"action": "store_true"}
_CORR = (("--trigger-id", {"default": None}), ("--decision-id", {"default": None}), ("--session-hash", {"default": None}), ("--offload-id", {"default": None}), ("--attempt-id", {"default": None}))
_REPO_DEFAULT = str(Path(__file__).resolve().parent)

_MODES = ("auto", "ego-browser", "browser-harness", "cdp", "local-llm", "http-api", "bundle")
_PRESETS = ("wish-plan", "wish-audit", "wish-implement", "wish-debug", "wish-compress", "wish-patch")
_SHARED_RELAY_OPTS = (
    ("--mode", {"default": "auto", "choices": _MODES}), ("--cdp-url", {"default": DEFAULT_CDP_URL}),
    ("--llm-url", {"default": DEFAULT_LLM_URL}), ("--llm-model", {"default": DEFAULT_LLM_MODEL}),
    ("--gem-url", {"default": None}), ("--account-url", {"default": None}),
    ("--preset", {"default": None, "choices": _PRESETS}),
    ("--compact", {"dest": "compact", "action": "store_true", "default": None}), ("--no-compact", {"dest": "compact", "action": "store_false"}),
    ("--full-stdout", _ST), ("--attach", {"default": None}), ("--tool-mode", {"default": "", "choices": ("", "create_image")}),
    ("--timeout", {"type": int, "default": 180}), ("--reuse-existing", _ST), ("--no-launch", _ST), ("--attach-existing", _ST),
    ("--wait-allow", {"type": float, "default": DEFAULT_WAIT_ALLOW_SECONDS}), ("--devtools-active-port-file", {"default": None}),
    ("--upload-timeout", {"type": float, "default": DEFAULT_UPLOAD_TIMEOUT_SECONDS}), ("--debug-upload", _ST),
    ("--writeback", {"default": "dom", "choices": ("dom", "github")}), ("--project", {"default": None}),
    ("--sync-repo", {"default": None}), ("--allow-dirty", _ST), ("--cold", _ST), ("--strict-warm-pool", _ST),
    ("--no-cache", _ST), ("--synthetic", _SF),
)

_CLI_SPECS: Tuple[Tuple[str, str, Tuple[Tuple[Any, Dict[str, Any]], ...]], ...] = (
    ("init", "Initialize 7-folder bus locally and on Drive", (("--force", _SF),)),
    ("status", "Inspect lease lock, manifest, and inbox/outbox", ()),
    ("unlock", "Force-reset LEASE.json to idle", (("--reason", {"default": "manual_unlock"}),)),
    ("pack", "Sanitize context, acquire lease, write 01_INBOX + 06_GEM_SLOTS", (
        ("--type", {"required": True, "choices": TASK_TYPES}), ("--title", {"required": True}),
        ("--project", {"default": None}), ("--files", {"action": "append", "nargs": "+", "default": None}),
        ("--diff", _SF), ("--extra-context", {"default": None}), ("--from-brain", {"default": None}),
        ("--brain-max-kb", {"type": int, "default": 16}), ("--brain-turns", {"type": int, "default": 6}),
        ("--max-snapshot-kb", {"type": int, "default": 512}), ("--model", {"default": "4 Neon"}),
        ("--thinking", {"default": "High"}), ("--instructions", {"required": True}), ("--force", _SF), ("--synthetic", _SF), *_CORR,
    )),
    ("relay", "Execute or export task via browser-harness, cdp, ego-browser, local-llm, http-api, or bundle", (
        ("--task-id", {"required": True}), ("--model", {"default": None}), ("--thinking", {"default": None}),
        ("--inline-small-attachment-fallback", _ST), ("--transport", {"default": "compat", "choices": ("compat", "auto", "inline", "bundle", "github-mcp")}),
        ("--warm-pool", _ST), *_SHARED_RELAY_OPTS,
    )),
    *[(rn, "Single-process fast path: sanitize, relay via warm pool, archive, and release scoped lease", (
        ("prompt", {"nargs": "?", "default": None}), ("--type", {"default": "research", "choices": TASK_TYPES}), ("--title", {"default": None}),
        ("--files", {"action": "append", "nargs": "+", "default": None}), ("--diff", _SF), ("--extra-context", {"default": None}),
        ("--from-brain", {"default": None}), ("--brain-max-kb", {"type": int, "default": 16}), ("--brain-turns", {"type": int, "default": 6}),
        ("--max-snapshot-kb", {"type": int, "default": 512}), ("--model", {"action": _TrackExplicitAction, "default": "4 Neon"}),
        ("--thinking", {"default": "High"}), ("--instructions", {"default": None}),
        ("--transport", {"default": "auto", "choices": ("auto", "inline", "bundle", "github-mcp")}),
        ("--git-remote", {"default": None}), ("--gem-slots", _ST), ("--async-sync", _ST), ("--pool-size", {"type": int, "default": None}),
        *_SHARED_RELAY_OPTS, *_CORR,
    )) for rn in ("run", "ask")],
    ("fanout", "Execute parallel batch of task specs across warm pool tabs with scoped task leases", (
        ("--specs", {"required": True}), ("--concurrency", {"type": int, "default": 2}), ("--model", {"default": "4 Hydrogen"}),
        ("--thinking", {"default": "High"}), ("--mode", {"default": "auto", "choices": ("auto", "ego-browser", "browser-harness", "cdp", "local-llm", "http-api")}),
        ("--transport", {"default": "auto", "choices": ("auto", "inline", "bundle", "github-mcp")}), ("--timeout", {"type": int, "default": 180}),
        ("--reuse-existing", _ST), ("--no-launch", _ST), ("--attach-existing", _ST), ("--async-sync", _ST), ("--cold", _ST), ("--synthetic", _SF),
    )),
    ("daemon", "Manage persistent Warm Ego Lite Tab Pool daemon", (
        ("action", {"choices": ("start", "status", "stop", "reset")}), ("--sock", {"default": None}), ("--pool-size", {"type": int, "default": None}),
        ("--idle-ttl", {"type": float, "default": None}), ("--gemini-url", {"default": None}), ("--tab-id", {"default": None}), ("--keep-tabs", _ST),
    )),
    ("sync-worker", "Inspect or flush asynchronous Drive sync_queue.jsonl", (("action", {"choices": ("run-once", "status")}),)),
    ("github-pull", "Fetch and inspect an isolated agy-bridge/<taskId> GitHub MCP writeback branch", (
        ("--task-id", {"required": True}), ("--project", {"default": None}), ("--git-remote", {"default": None}), ("--no-fetch", _ST), ("--checkout", _ST),
    )),
    ("handoff", "Generate a sanitized <=24 KiB HANDOFF.md packet from an Antigravity brain session", (
        ("--from-brain", {"default": "latest"}), ("--project", {"default": None}), ("--max-kb", {"type": int, "default": 16}),
        ("--brain-turns", {"type": int, "default": 6}), ("--out", {"default": None}), ("--synthetic", _ST),
    )),
    ("usage", "Query bridge invocation counts, token consumption, AGY savings, and auto-trigger funnel (`bridge-usage`)", (
        ("--days", {"type": int, "default": 14}), ("--today", _ST), ("--since", {"default": None}), ("--until", {"default": None}),
        ("--show-cost", _ST), ("--include-synthetic", _ST), ("--include-uncollected", _ST), ("--model", {"default": None}),
        ("--channel", {"default": None}), ("--task-type", {"default": None}), ("--json", _ST),
    )),
    ("autopilot", "Toggle persistent background auto-offload autopilot (on | off | status)", (
        ("action", {"choices": ("on", "off", "status")}), ("--mode", {"default": "advisory", "choices": ("advisory", "hybrid", "enforce", "shadow")}),
        ("--no-everyday", _ST), ("--no-bg-dispatch", _ST), ("--no-warm", _ST), ("--stop-daemon", _ST),
        ("--keep-mode", {"default": None, "choices": ("off", "shadow", "advisory")}),
    )),
    ("jobs", "Inspect, wait for, or cancel background autopilot bridge jobs", (
        ("action", {"choices": ("list", "status", "wait", "cancel")}), ("--job-id", {"default": None}),
        ("--status", {"default": None, "choices": ("queued", "running", "done", "error", "cancelled")}),
        ("--limit", {"type": int, "default": 20}), ("--timeout", {"type": float, "default": 90.0}), ("--include-result", _ST),
    )),
    ("submit", "Atomically write external result to 02_OUTBOX", (
        ("--task-id", {"required": True}), ("--file", {"default": None}), ("--clipboard", _ST), ("--synthetic", _SF),
    )),
    ("pull-doc", "Pull Web Gemini Export-to-Docs Google Doc as Markdown", (
        ("--task-id", {"required": True}), ("--doc-name", {"default": None}), ("--latest", _ST), ("--search-root", {"default": None}),
        ("--collect", _ST), ("--allow-unmatched-header", _ST), ("--synthetic", _SF),
    )),
    ("collect", "Verify result, archive task, update MANIFEST, release lease", (
        ("--task-id", {"required": True}), ("--min-chars", {"type": int, "default": 1}), ("--synthetic", _SF), *_CORR,
    )),
    ("stats", "Print offloaded task & token savings summary", ()),
    ("browser", "Inspect, connect to existing Chrome, or manage isolated Chrome CDP browser", (
        ("action", {"choices": ("start", "status", "connect", "stop")}), ("--port", {"type": int, "default": DEFAULT_CDP_PORT}),
        ("--headless", _ST), ("--profile-dir", {"default": None}), ("--url", {"default": DEFAULT_GEMINI_APP_URL}),
        ("--cdp-url", {"default": None}), ("--wait-allow", {"type": float, "default": DEFAULT_WAIT_ALLOW_SECONDS}),
        ("--devtools-active-port-file", {"default": None}),
    )),
    ("watch", "Poll 02_OUTBOX and auto-collect completed results", (
        ("--once", _ST), ("--interval", {"type": int, "default": 60}), ("--min-chars", {"type": int, "default": 1}),
        ("--max-cycles", {"type": int, "default": 0}), ("--synthetic", _SF),
    )),
    ("analytics", "Inspect telemetry, Before/After baseline, and X drafts", (
        ("--days", {"type": int, "default": 14}), ("--since", {"default": None}), ("--until", {"default": None}),
        ("--complete-days-only", _ST), ("--show-cost", _ST), ("--format", {"default": "json", "choices": ("json", "md", "html", "x-thread", "all")}),
        ("--refresh", _ST), ("--include-synthetic", _ST), ("--init-baseline", _ST), ("--force", _ST), ("--html-out", {"default": None}),
    )),
    ("mount", "Mount Drive bus via rclone mount --daemon", (("--dir", {"default": None}),)),
    ("umount", "Unmount Drive bus", (("--dir", {"default": None}),)),
    ("presets", "List Poteto-Mode wish-driven prompt presets", (("--json", _ST),)),
    ("pools", "Inspect multi-pool readiness (local-llm, web accounts, http-api)", (("--json", _ST),)),
    ("upgrade", "Zero-restart staged upgrade of repo, runtime epoch, and MCP worker", (("--dry-run", _ST), ("--skip-pull", _ST), ("--json", _ST))),
    ("patch-apply", "Apply an AGY_PATCH_V1 anchored patch deterministically", (("patch_file", {}), ("--repo", {"default": "."}), ("--base", {"default": None}), ("--dry-run", _ST), ("--json", _ST))),
    ("factory", "Run parallel patch factory and verification into refs/bridge/verified/<id>", (("--spec", {"required": True}), ("--repo", {"default": "."}), ("--dry-run", _ST), ("--json", _ST))),
    ("land", "Merge verified refs/bridge/verified/<id> commits into clean repo", (("task_ids", {"nargs": "+"}), ("--repo", {"default": "."}), ("--verify-cmd", {"default": None}), ("--dry-run", _ST), ("--json", _ST))),
    ("lint", "Run structural invariant checks (prose budgets, shim cap, hygiene, imports, schemas, version lockstep)", (("--repo", {"default": _REPO_DEFAULT}), ("--skip-version-lockstep", _ST), ("--json", _ST))),
    ("gc", "Losslessly gzip aged 03_ARCHIVE files and optionally compact repeated advisory telemetry", (("--archive-days", {"type": float, "default": 7.0}), ("--compact-telemetry", _ST), ("--dry-run", _ST), ("--json", _ST))),
    ("eval-context", "Run Poteto 4-step context inventory, leak audit, and blinded ablation", (
        ("--repo", {"default": _REPO_DEFAULT}), ("--replicates", {"type": int, "default": 3}), ("--prune-delta", {"type": float, "default": 2.0}),
        ("--baseline-ref", {"default": "HEAD~1"}), ("--seed", {"type": int, "default": 42}), ("--out-md", {"default": None}),
        ("--out-json", {"default": None}), ("--json", _ST),
    )),
)

def build_parser() -> argparse.ArgumentParser:
    root_common, common = argparse.ArgumentParser(add_help=False), argparse.ArgumentParser(add_help=False)
    for p, dflt in ((root_common, None), (common, argparse.SUPPRESS)):
        p.add_argument("--bridge-root", default=dflt, help="Override local bridge directory")
        p.add_argument("--remote", default=dflt, help="Override rclone remote (default: gdrive:AGY_GEMINI_BRIDGE)")
        p.add_argument("--no-sync", action="store_true", default=False if dflt is None else dflt, help="Disable rclone Drive sync (offline mode)")
    parser = argparse.ArgumentParser(prog="agy-bridge", description="Cross-platform (macOS/Linux) AGY <-> Gemini relay & token-reduction bridge", parents=[root_common])
    sub = parser.add_subparsers(dest="subcommand", required=True)
    for name, hlp, arg_defs in _CLI_SPECS:
        sp = sub.add_parser(name, parents=[common], help=hlp)
        for flag, kw in arg_defs:
            sp.add_argument(flag, **kw)
    _mod("guard_ops").register_guard_subparser(sub, parents=[common])
    dx = _mod("dx_ops")
    if dx is not None and hasattr(dx, "register_dx_subparsers"):
        dx.register_dx_subparsers(sub, [common])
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

def cmd_upgrade(args: argparse.Namespace) -> Any:
    return _dispatch_lazy_cmd("upgrade_ops", "cmd_upgrade", args)

def cmd_patch_apply(args: argparse.Namespace) -> Any:
    return _dispatch_lazy_cmd("patch_applier", "cmd_patch_apply", args)

def cmd_factory(args: argparse.Namespace) -> Any:
    return _dispatch_lazy_cmd("patch_factory", "cmd_factory", args)

def cmd_land(args: argparse.Namespace) -> Any:
    return _dispatch_lazy_cmd("patch_factory", "cmd_land", args)

def cmd_lint(args: argparse.Namespace) -> Any:
    return _dispatch_lazy_cmd("bridge_lint", "cmd_lint", args)

def cmd_gc(args: argparse.Namespace) -> Dict[str, Any]:
    return gc_bridge_storage(resolve_bridge_root(getattr(args, "bridge_root", None)), archive_days=float(getattr(args, "archive_days", 7.0)), compact_telemetry=bool(getattr(args, "compact_telemetry", False)), dry_run=bool(getattr(args, "dry_run", False)))

def cmd_eval_context(args: argparse.Namespace) -> Any:
    return _dispatch_lazy_cmd("eval_context_ablation", "cmd_eval_context", args)

def cmd_dx(args: argparse.Namespace) -> Any:
    return _dispatch_lazy_cmd("dx_ops", "dispatch_dx_args", args)

def _flatten_files_arg(raw_files: Optional[Sequence[Any]]) -> Optional[List[str]]:
    if not raw_files:
        return None
    flat: List[str] = []
    for g in raw_files:
        flat.extend(str(x) for x in g) if isinstance(g, (list, tuple)) else flat.append(str(g))
    return flat

def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if getattr(args, "subcommand", None) in ("pack", "run", "ask"):
        args.files = _flatten_files_arg(getattr(args, "files", None))
    handlers = {
        "init": cmd_init, "status": cmd_status, "unlock": cmd_unlock, "pack": cmd_pack,
        "relay": cmd_relay, "run": cmd_run, "ask": cmd_run, "fanout": cmd_fanout,
        "daemon": cmd_daemon, "sync-worker": cmd_sync_worker, "github-pull": cmd_github_pull,
        "handoff": cmd_handoff, "usage": cmd_usage, "autopilot": cmd_autopilot, "jobs": cmd_jobs,
        "submit": cmd_submit, "pull-doc": cmd_pull_doc, "collect": cmd_collect, "stats": cmd_stats,
        "browser": cmd_browser, "watch": cmd_watch, "analytics": cmd_analytics, "presets": cmd_presets,
        "pools": cmd_pools, "guard": cmd_guard, "setup": cmd_dx, "doctor": cmd_dx,
        "upgrade": cmd_upgrade, "patch-apply": cmd_patch_apply, "factory": cmd_factory, "land": cmd_land,
        "lint": cmd_lint, "gc": cmd_gc, "eval-context": cmd_eval_context, "mount": cmd_mount, "umount": cmd_umount,
    }
    try:
        res = handlers[args.subcommand](args)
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
