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
import concurrent.futures
import contextlib
import fcntl
import fnmatch
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple, Union

_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

from sanitizer import (  # noqa: E402
    build_clean_snapshot,
    is_binary_bytes,
    is_excluded_rel_path,
    parse_file_specs,
    redact_text,
)
import autopilot  # noqa: E402
import brain_handoff  # noqa: E402
import github_mcp  # noqa: E402
import guard_ops  # noqa: E402
import relay_daemon  # noqa: E402
import usage_report  # noqa: E402
import web_relay  # noqa: E402

BRIDGE_VERSION = "2.10.1"

SNAPSHOT_EXCLUDED_DIRS = frozenset({
    ".git",
    ".pytest_cache",
    ".mypy_cache",
    "__pycache__",
    "bridge_work",
    "telemetry",
    "node_modules",
    ".venv",
    "venv",
    "build",
    "dist",
})

SNAPSHOT_EXCLUDED_FILE_NAMES = frozenset({
    "relay.log",
    "relay.start.lock",
})

SNAPSHOT_EXCLUDED_FILE_GLOBS = (
    "*.bak",
    "*.bak*",
    "*.pyc",
    "*.pyo",
)

DEFAULT_BRIDGE_ROOT = Path("~/.local/share/agy-gemini-bridge/bridge_work")
DEFAULT_MOUNT_DIR = Path("~/.local/share/agy-gemini-bridge/mnt")
DEFAULT_REMOTE = "gdrive:AGY_GEMINI_BRIDGE"
DEFAULT_CDP_URL = web_relay.DEFAULT_CDP_URL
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
DEFAULT_INLINE_TRANSPORT_BYTES = int(os.environ.get("AGY_BRIDGE_INLINE_BYTES", "24576") or 24576)
MAX_LOCAL_LLM_PROMPT_CHARS = 10000
GOOGLE_DOC_MIME = "application/vnd.google-apps.document"
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_HOST_ABS_PATH_RE = re.compile(
    r"(?:(?:/home|/Users|/tmp|/var|/opt|/etc|/root|/public)/[^\s`'\")\]>}]+|[A-Za-z]:\\[^\s`'\")\]>}]+)"
)
_LOCK_STATE = threading.local()

TASK_TYPES = (
    "research",
    "architecture",
    "blind-audit",
    "data-analysis",
    "design-canvas",
    "content-draft",
    "scheduled-digest",
)

BUS_DIRS = (
    "00_STATE",
    "01_INBOX",
    "02_OUTBOX",
    "03_ARCHIVE",
    "04_SNAPSHOTS",
    "05_SCHEDULED",
    "06_GEM_SLOTS",
)

GEM_DYNAMIC_SLOT_FILES = (
    "02_ACTIVE_TASK.txt",
    "03_CODE_SNAPSHOT.txt",
    "04_LATEST_DIFF.txt",
    "05_CONTEXT_EXTRA.txt",
)

GEM_SLOT_FILES = ("01_PROTOCOL.txt",) + GEM_DYNAMIC_SLOT_FILES

GEM_IDLE_PLACEHOLDERS = {
    "02_ACTIVE_TASK.txt": "(idle - no active task packed; run `agy-bridge pack`)\n",
    "03_CODE_SNAPSHOT.txt": "(idle - no active code snapshot packed)\n",
    "04_LATEST_DIFF.txt": "(no diff requested)\n",
    "05_CONTEXT_EXTRA.txt": "(idle - no extra context attached)\n",
}

PROTOCOL_MD = """# AGY <-> Gemini Bridge Protocol (v2.10.1)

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
        self.partial_chars = (
            int(partial_chars) if partial_chars is not None else len(self.partial_md)
        )
        self.chat_url = str(chat_url or "")
        self.timeout_s = int(timeout_s) if timeout_s is not None else None
        self.task_id = str(task_id or "")


def _normalize_browser_policy(raw: Any) -> str:
    val = str(raw or "").strip().lower().replace("_", "-")
    if val in ("existing-only", "reuse-existing", "no-launch", "reuse", "no-surprise"):
        return "existing-only"
    if val in ("existing-first", "auto", ""):
        return "existing-first"
    if val in ("warm-pool", "warm"):
        return "warm-pool"
    return val


def _effective_no_launch_from_policy() -> bool:
    raw_no_launch = os.environ.get("AGY_BRIDGE_NO_LAUNCH", "").strip().lower()
    if raw_no_launch in ("1", "true", "yes", "on"):
        return True
    env_policy = os.environ.get("AGY_BRIDGE_BROWSER_POLICY", "").strip()
    if env_policy:
        return _normalize_browser_policy(env_policy) == "existing-only"
    cfg_path = Path(os.path.expanduser("~")) / ".config" / "agy-gemini-bridge" / "guard.json"
    if cfg_path.is_file():
        try:
            parsed = json.loads(cfg_path.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            parsed = None
        if isinstance(parsed, dict):
            return _normalize_browser_policy(parsed.get("browser_policy")) == "existing-only"
    return False


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise


def _atomic_write_json(path: Path, payload: Any) -> None:
    _atomic_write_text(path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def _read_json(path: Path, default: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if not path.is_file():
        return dict(default) if default is not None else {}
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise BridgeError(f"Expected JSON object in {path}")
    return data


def _guard_rclone_arg(value: str, label: str = "rclone argument") -> str:
    """Reject empty or flag-like ('-...') arguments to prevent rclone option injection."""
    if not isinstance(value, str) or not value or value.startswith("-"):
        raise BridgeError(
            f"Invalid {label} {value!r}: must be non-empty and must not start with '-'"
        )
    return value


def _validate_task_id(task_id: str) -> str:
    """Strictly validate task_id to prevent path traversal or shell/path anomalies."""
    if not isinstance(task_id, str) or not task_id:
        raise BridgeError("Invalid task_id: must be a non-empty string")
    if ".." in task_id or "/" in task_id or "\\" in task_id:
        raise BridgeError(f"Invalid task_id (path traversal rejected): {task_id!r}")
    if not _TASK_ID_RE.match(task_id):
        raise BridgeError(
            f"Invalid task_id {task_id!r}: must match ^[A-Za-z0-9][A-Za-z0-9_.-]{{0,127}}$"
        )
    return task_id


def _ensure_within(base: Path, target: Path) -> Path:
    """Ensure target resolves inside base directory."""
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
            remaining = active.get(lock_path, 1) - 1
            if remaining <= 0:
                active.pop(lock_path, None)
            else:
                active[lock_path] = remaining
        return

    with open(lock_path, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        active[lock_path] = 1
        try:
            yield
        finally:
            active.pop(lock_path, None)
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass


def _env_synthetic_enabled() -> bool:
    return os.environ.get("AGY_BRIDGE_SYNTHETIC", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _effective_synthetic(flag: bool) -> bool:
    # Pure predicate: never mutate os.environ here. Writing AGY_BRIDGE_SYNTHETIC=1
    # into the process env would leak synthetic mode into every later real offload
    # handled by this long-lived process (telemetry pollution).
    if flag:
        return True
    return _env_synthetic_enabled()


def resolve_bridge_root(cli_root: Optional[str] = None) -> Path:
    raw = (
        cli_root
        or os.environ.get("AGY_GEMINI_BRIDGE_ROOT", "").strip()
        or os.environ.get("AGY_BRIDGE_ROOT", "").strip()
        or str(DEFAULT_BRIDGE_ROOT)
    )
    return Path(raw).expanduser().resolve()


def resolve_remote(cli_remote: Optional[str] = None) -> str:
    raw = cli_remote or os.environ.get("AGY_GEMINI_BRIDGE_REMOTE") or DEFAULT_REMOTE
    cleaned = raw.strip().rstrip("/")
    return _guard_rclone_arg(cleaned, "remote")


def _has_configured_rclone_remote(remote: str) -> bool:
    remote_name = remote.split(":", 1)[0].strip()
    if not remote_name:
        return False
    env_key = f"RCLONE_CONFIG_{remote_name.upper()}_TYPE"
    if os.environ.get(env_key, "").strip():
        return True
    conf_candidates: List[Path] = []
    env_conf = os.environ.get("RCLONE_CONFIG", "").strip()
    if env_conf:
        conf_candidates.append(Path(env_conf).expanduser())
    xdg_conf = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg_conf:
        conf_candidates.append(Path(xdg_conf).expanduser() / "rclone" / "rclone.conf")
    conf_candidates.append(Path(os.path.expanduser("~")) / ".config" / "rclone" / "rclone.conf")
    section_header = f"[{remote_name}]"
    for cand in conf_candidates:
        try:
            if cand.is_file():
                text = cand.read_text(encoding="utf-8", errors="replace")
                if any(line.strip() == section_header for line in text.splitlines()):
                    return True
        except OSError:
            continue
    return False


def _resolve_effective_sync(
    args: argparse.Namespace,
    remote: str,
    *,
    allow_fallback: bool = True,
) -> Tuple[bool, Optional[str]]:
    if bool(getattr(args, "no_sync", False)):
        return False, None
    explicit_remote = bool(
        getattr(args, "remote", None)
        or os.environ.get("AGY_GEMINI_BRIDGE_REMOTE", "").strip()
    )
    if bool(getattr(args, "async_sync", False)):
        return True, None
    if not shutil.which("rclone"):
        if explicit_remote or not allow_fallback:
            raise BridgeError(
                "rclone binary not found in PATH (required when --remote or Drive commands are used; "
                "omit --remote or pass --no-sync for local-only mode)"
            )
        return False, "rclone_not_installed"
    if not explicit_remote and allow_fallback and not _has_configured_rclone_remote(remote):
        return False, "rclone_remote_not_configured"
    return True, None


def _auto_title_from_prompt(prompt: str, max_len: int = 48) -> str:
    compact = " ".join(str(prompt or "").split())
    if not compact:
        return "Bridge Task"
    if len(compact) <= max_len:
        return compact
    return compact[: max_len - 3].rstrip() + "..."


def _default_lease() -> Dict[str, Any]:
    return {
        "version": BRIDGE_VERSION,
        "holder": "idle",
        "task_id": None,
        "task_type": None,
        "model": None,
        "thinking": None,
        "locked_at": None,
        "updated_at": _utc_now_iso(),
        "note": "Single-writer lease lock: idle | agy | gemini",
    }


def _default_manifest() -> Dict[str, Any]:
    return {
        "version": BRIDGE_VERSION,
        "updated_at": _utc_now_iso(),
        "total_tasks": 0,
        "completed_tasks": 0,
        "cumulative_estimated_saved_tokens": 0,
        "tasks": [],
    }


def _ensure_local_dirs(root: Path) -> None:
    for d in BUS_DIRS:
        (root / d).mkdir(parents=True, exist_ok=True)


def _run_rclone(args: Sequence[str], timeout: int = 120) -> subprocess.CompletedProcess:
    """Invoke rclone while preserving full os.environ (including proxy settings)."""
    rclone_bin = shutil.which("rclone")
    if not rclone_bin:
        raise BridgeError("rclone binary not found in PATH")
    env = os.environ.copy()
    cmd = [rclone_bin] + list(args)
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        raise BridgeError(f"rclone timed out after {timeout}s: {' '.join(cmd)}") from exc
    except OSError as exc:
        raise BridgeError(f"Failed to execute rclone: {exc}") from exc


def _rclone_mkdir(remote_dir: str) -> None:
    _guard_rclone_arg(remote_dir, "remote_dir")
    proc = _run_rclone(["mkdir", remote_dir])
    if proc.returncode != 0:
        raise BridgeError(f"rclone mkdir {remote_dir} failed: {proc.stderr.strip()}")


def _rclone_copy_dir(src_dir: Path, dst_remote: str) -> None:
    _guard_rclone_arg(str(src_dir), "src_dir")
    _guard_rclone_arg(dst_remote, "dst_remote")
    proc = _run_rclone(["copy", str(src_dir), dst_remote])
    if proc.returncode != 0:
        raise BridgeError(f"rclone copy {src_dir} -> {dst_remote} failed: {proc.stderr.strip()}")


def _rclone_copyto(src: str, dst: str) -> None:
    _guard_rclone_arg(src, "src")
    _guard_rclone_arg(dst, "dst")
    proc = _run_rclone(["copyto", src, dst])
    if proc.returncode != 0:
        raise BridgeError(f"rclone copyto {src} -> {dst} failed: {proc.stderr.strip()}")


def _rclone_lsjson_dir(remote_dir: str) -> List[Dict[str, Any]]:
    """Return list of item dicts inside a remote directory (empty list if missing)."""
    _guard_rclone_arg(remote_dir, "remote_dir")
    proc = _run_rclone(["lsjson", remote_dir])
    if proc.returncode != 0:
        stderr = (proc.stderr or "").lower()
        if "not found" in stderr or "doesn't exist" in stderr or "directory not found" in stderr:
            return []
        raise BridgeError(f"rclone lsjson {remote_dir} failed: {proc.stderr.strip()}")
    try:
        items = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise BridgeError(f"Invalid rclone lsjson output for {remote_dir}: {exc}") from exc
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _rclone_lsjson_item(remote_path: str) -> Optional[Dict[str, Any]]:
    """Return metadata dict for a remote file if it exists, else None."""
    items = _rclone_lsjson_dir(remote_path)
    return items[0] if items else None


def _rclone_pull_if_newer(
    remote_file: str,
    local_file: Path,
    *,
    tolerance_s: float = 0.0,
) -> bool:
    """Pull remote_file to local_file if remote exists and is newer, size differs, or missing locally."""
    _guard_rclone_arg(remote_file, "remote_file")
    item = _rclone_lsjson_item(remote_file)
    if item is None:
        return False

    should_pull = not local_file.is_file()
    if not should_pull:
        local_stat = local_file.stat()
        remote_size = item.get("Size")
        if isinstance(remote_size, int) and remote_size >= 0 and remote_size != local_stat.st_size:
            should_pull = True
        else:
            remote_mtime_raw = item.get("ModTime")
            if remote_mtime_raw:
                remote_ts = _parse_rclone_modtime(str(remote_mtime_raw))
                if remote_ts <= 0.0 or remote_ts >= local_stat.st_mtime - tolerance_s:
                    should_pull = True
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
            try:
                tmp.unlink()
            except OSError:
                pass
    return True


def _rclone_delete_if_exists(remote_file: str) -> None:
    _guard_rclone_arg(remote_file, "remote_file")
    if _rclone_lsjson_item(remote_file) is None:
        return
    proc = _run_rclone(["deletefile", remote_file])
    if proc.returncode != 0:
        stderr = (proc.stderr or "").lower()
        if "not found" not in stderr:
            raise BridgeError(f"rclone deletefile {remote_file} failed: {proc.stderr.strip()}")


def _remote_drive_root(remote: str) -> str:
    """Return the Drive root for a given remote (e.g. 'gdrive:AGY_GEMINI_BRIDGE' -> 'gdrive:')."""
    if ":" in remote:
        return remote.split(":", 1)[0] + ":"
    return remote


def _join_remote_path(base: str, name: str) -> str:
    _guard_rclone_arg(base, "remote_base")
    clean = name.lstrip("/")
    if not clean:
        raise BridgeError("Remote item name must not be empty")
    if base.endswith((":", "/")):
        joined = f"{base}{clean}"
    else:
        joined = f"{base}/{clean}"
    return _guard_rclone_arg(joined, "remote_path")


def _parse_rclone_modtime(raw: str) -> float:
    val = raw.strip()
    if not val:
        return 0.0
    try:
        norm = val.replace("Z", "+00:00")
        norm = re.sub(r"(\.\d{6})\d+", r"\1", norm)
        dt = datetime.fromisoformat(norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return 0.0


def _rclone_lsf_docs(remote_dir: str) -> List[Dict[str, Any]]:
    """List Google Docs in remote_dir via rclone lsjson --max-depth 1 --files-only."""
    _guard_rclone_arg(remote_dir, "remote_dir")
    proc = _run_rclone([
        "lsjson",
        remote_dir,
        "--drive-export-formats",
        "md",
        "--max-depth",
        "1",
        "--files-only",
    ])
    if proc.returncode != 0:
        stderr = (proc.stderr or "").lower()
        if "not found" in stderr or "doesn't exist" in stderr or "directory not found" in stderr:
            return []
        raise BridgeError(f"rclone lsjson {remote_dir} failed: {proc.stderr.strip()}")

    try:
        raw_items = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise BridgeError(f"Invalid rclone lsjson output for {remote_dir}: {exc}") from exc
    if not isinstance(raw_items, list):
        return []

    items: List[Dict[str, Any]] = []
    for raw_item in raw_items:
        if not isinstance(raw_item, dict):
            continue
        if raw_item.get("IsDir"):
            continue
        if raw_item.get("MimeType") != GOOGLE_DOC_MIME:
            continue
        name = str(raw_item.get("Name") or raw_item.get("Path") or "").strip()
        if not name or Path(name).name.startswith("."):
            continue
        mod_str = str(raw_item.get("ModTime") or "").strip()
        rel_path = str(raw_item.get("Path") or name).strip()
        items.append({
            "name": name,
            "mime_type": raw_item.get("MimeType"),
            "mod_time": mod_str,
            "timestamp": _parse_rclone_modtime(mod_str),
            "search_root": remote_dir,
            "remote_path": _join_remote_path(remote_dir, rel_path),
        })
    return items


def _estimate_saved_tokens(
    snapshot_bytes: int,
    diff_bytes: int,
    inbox_bytes: int,
    task_type: str,
    *,
    context_text: str = "",
) -> int:
    """Estimate AGY CLI input tokens saved by offloading heavy context to Gemini/local-4B."""
    mod = _load_analytics()
    if mod is not None and hasattr(mod, "estimate_tokens"):
        reuse_factor = int(getattr(mod, "MULTI_TURN_REUSE_FACTOR", 4))
        if context_text:
            base_tokens = max(500, int(mod.estimate_tokens(context_text)))
        else:
            context_bytes = max(inbox_bytes, snapshot_bytes + diff_bytes)
            base_tokens = max(500, int(mod.estimate_tokens("x" * context_bytes)))
    else:
        reuse_factor = 4
        context_bytes = max(inbox_bytes, snapshot_bytes + diff_bytes)
        base_tokens = max(500, context_bytes // 4)

    multipliers = {
        "research": max(reuse_factor, 5),
        "architecture": max(reuse_factor, 5),
        "blind-audit": reuse_factor,
        "data-analysis": reuse_factor,
        "design-canvas": reuse_factor,
        "content-draft": reuse_factor,
        "scheduled-digest": reuse_factor,
    }
    mult = multipliers.get(task_type, reuse_factor)
    return base_tokens * mult + 4000


def _generate_task_id(task_type: str) -> str:
    slug = task_type.replace("-", "_")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    suffix = uuid.uuid4().hex[:6]
    return f"{slug}_{stamp}_{suffix}"


def _load_analytics() -> Any:
    """Import analytics module lazily so bridge works even before analytics.py is present."""
    try:
        import analytics  # type: ignore
        return analytics
    except ImportError:
        return None


def _estimate_text_tokens(text: str) -> int:
    mod = _load_analytics()
    if mod is not None and hasattr(mod, "estimate_tokens"):
        return int(mod.estimate_tokens(text))
    if not text:
        return 0
    return max(1, len(text) // 4)


def _extract_correlation_kwargs(args: Any) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for key in ("trigger_id", "decision_id", "session_hash", "offload_id", "attempt_id"):
        val = getattr(args, key, None)
        if val is not None:
            out[key] = str(val)
    return out


def _add_telemetry_correlation_args(subparser: argparse.ArgumentParser) -> None:
    subparser.add_argument("--trigger-id", default=None, help="Optional trigger correlation ID")
    subparser.add_argument("--decision-id", default=None, help="Optional guard decision correlation ID")
    subparser.add_argument("--session-hash", default=None, help="Optional anonymized session hash")
    subparser.add_argument("--offload-id", default=None, help="Optional offload correlation ID")
    subparser.add_argument("--attempt-id", default=None, help="Optional attempt correlation ID")


def _extract_slot_telemetry(meta: Optional[Dict[str, Any]]) -> Dict[str, int]:
    """Extract optional non-negative slot_id and queue_wait_ms from relay metadata."""
    out: Dict[str, int] = {}
    if not isinstance(meta, dict):
        return out
    for key in ("slot_id", "queue_wait_ms"):
        val = meta.get(key)
        if val is not None and not isinstance(val, bool):
            try:
                out[key] = max(0, int(val))
            except (TypeError, ValueError):
                pass
    return out


def _record_telemetry_event(bridge_root: Path, **kwargs: Any) -> Optional[Dict[str, Any]]:
    mod = _load_analytics()
    if mod is None or not hasattr(mod, "record_event"):
        return None
    if "note" in kwargs and kwargs["note"] is not None:
        redacted_note, _ = redact_text(str(kwargs["note"]))
        kwargs["note"] = redacted_note
    try:
        return mod.record_event(bridge_root, **kwargs)
    except Exception as exc:
        print(f"[agy-bridge] telemetry warning: {exc}", file=sys.stderr)
        return None


def _build_inbox_document(
    task_id: str,
    task_type: str,
    title: str,
    model: str,
    thinking: str,
    instructions: str,
    estimated_saved_tokens: int,
    repo_name: Optional[str],
    snapshot_text: str,
    diff_text: str,
    extra_text: str = "",
    synthetic: bool = False,
) -> str:
    meta = {
        "task_id": task_id,
        "task_type": task_type,
        "title": title,
        "model": model,
        "thinking": thinking,
        "repo": repo_name,
        "estimated_saved_tokens": estimated_saved_tokens,
        "synthetic": bool(synthetic),
        "packed_at": _utc_now_iso(),
    }
    lines = [
        f"# Task: {title}",
        "",
        "<!-- AGY_BRIDGE_META",
        json.dumps(meta, indent=2, ensure_ascii=False),
        "-->",
        "",
        f"- **Task ID**: `{task_id}`",
        f"- **Type**: `{task_type}`",
        f"- **Preferred Model / Thinking**: `{model}` / `{thinking}`",
        f"- **Outbox Target**: `02_OUTBOX/{task_id}.result.md`",
        "",
        "## Instructions",
        "",
        instructions.strip(),
        "",
    ]

    if diff_text.strip():
        lines.extend([
            "## Sanitized Git Diff / Status (`LATEST_DIFF.patch`)",
            "",
            "```diff",
            diff_text.strip(),
            "```",
            "",
        ])

    if snapshot_text.strip():
        lines.extend([
            "## Sanitized Repository Context",
            "",
            snapshot_text.strip(),
            "",
        ])

    if extra_text.strip():
        lines.extend([
            "## Extra Context",
            "",
            extra_text.strip(),
            "",
        ])

    lines.extend([
        "## Output Contract",
        "",
        f"Begin your response with `# Result: {task_id}` so it can be exported to Google Docs (`pull-doc`) or copied to `02_OUTBOX/{task_id}.result.md`.",
        "Cite exact file paths and symbol names from the context above; mark missing info as UNKNOWN.",
        "",
    ])
    raw_doc = "\n".join(lines)
    redacted_doc, _ = redact_text(raw_doc)
    return redacted_doc


def _build_active_task_slot(
    task_id: str,
    task_type: str,
    title: str,
    model: str,
    thinking: str,
    instructions: str,
    estimated_saved_tokens: int,
    repo_name: Optional[str],
    has_snapshot: bool,
    has_diff: bool,
    has_extra: bool,
    synthetic: bool = False,
) -> str:
    meta = {
        "task_id": task_id,
        "task_type": task_type,
        "title": title,
        "model": model,
        "thinking": thinking,
        "repo": repo_name,
        "estimated_saved_tokens": estimated_saved_tokens,
        "synthetic": bool(synthetic),
        "packed_at": _utc_now_iso(),
    }
    lines = [
        f"# Active Task: {title}",
        "",
        "<!-- AGY_BRIDGE_META",
        json.dumps(meta, indent=2, ensure_ascii=False),
        "-->",
        "",
        f"- Task ID: {task_id}",
        f"- Type: {task_type}",
        f"- Preferred Model / Thinking: {model} / {thinking}",
        f"- Snapshot Slot (03_CODE_SNAPSHOT.txt): {'POPULATED' if has_snapshot else 'IDLE'}",
        f"- Diff Slot (04_LATEST_DIFF.txt): {'POPULATED' if has_diff else 'NONE'}",
        f"- Extra Context Slot (05_CONTEXT_EXTRA.txt): {'POPULATED' if has_extra else 'IDLE'}",
        "",
        "## Instructions",
        "",
        instructions.strip(),
        "",
        "## Output Contract",
        "",
        f"Begin your response with: # Result: {task_id}",
        "Web Gemini cannot write arbitrary files into Drive folders; use Export to Docs (pull-doc) or Copy (submit --clipboard).",
        "Cite exact file paths and symbol names from the bound slots; mark missing info as UNKNOWN.",
        "",
    ]
    raw_slot = "\n".join(lines)
    redacted_slot, _ = redact_text(raw_slot)
    return redacted_slot


def _build_web_gemini_prompt(
    task_id: str,
    title: str,
    has_snapshot: bool,
    has_diff: bool,
    has_extra: bool,
) -> str:
    slots = ["01_PROTOCOL.txt", "02_ACTIVE_TASK.txt"]
    if has_snapshot:
        slots.append("03_CODE_SNAPSHOT.txt")
    if has_diff:
        slots.append("04_LATEST_DIFF.txt")
    if has_extra:
        slots.append("05_CONTEXT_EXTRA.txt")
    slot_list = ", ".join(slots)
    return (
        f"Read bound 06_GEM_SLOTS ({slot_list}) and execute task `{task_id}` ({title}); "
        f"begin your response with `# Result: {task_id}` for Export to Docs or Copy."
    )


def _parse_inbox_meta(inbox_text: str) -> Dict[str, Any]:
    match = re.search(r"<!--\s*AGY_BRIDGE_META\s*\n(.*?)\n-->", inbox_text, re.DOTALL)
    if not match:
        return {}
    try:
        data = json.loads(match.group(1))
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}


def _loopback_opener() -> urllib.request.OpenerDirector:
    """Build urllib opener bypassing http_proxy/https_proxy for localhost calls."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _discover_cdp_status(
    cdp_url: str,
    timeout: float = 2.0,
    active_port_file: Optional[Path] = None,
) -> Dict[str, Any]:
    """Discover existing Chrome CDP endpoint via DevToolsActivePort or HTTP /json/version."""
    if hasattr(web_relay, "discover_cdp_endpoint"):
        try:
            res = web_relay.discover_cdp_endpoint(
                cdp_url=cdp_url,
                active_port_file=active_port_file,
                timeout=timeout,
            )
            if isinstance(res, dict):
                return res
        except Exception as exc:
            return {
                "state": "unreachable",
                "reachable": False,
                "browser_ws_url": None,
                "redacted_ws_url": None,
                "source": None,
                "port": None,
                "detail": str(exc),
            }
    url = cdp_url.rstrip("/") + "/json/version"
    req = urllib.request.Request(url, method="GET")
    try:
        with _loopback_opener().open(req, timeout=timeout) as resp:
            ok = 200 <= resp.status < 300
            return {
                "state": "http_ok" if ok else "unreachable",
                "reachable": ok,
                "browser_ws_url": None,
                "redacted_ws_url": None,
                "source": "http_json_version" if ok else None,
                "port": None,
                "detail": f"HTTP {resp.status}",
            }
    except urllib.error.HTTPError as exc:
        return {
            "state": "permission_blocked" if exc.code == 403 else "unreachable",
            "reachable": False,
            "browser_ws_url": None,
            "redacted_ws_url": None,
            "source": None,
            "port": None,
            "detail": f"HTTP {exc.code}",
        }
    except Exception as exc:
        return {
            "state": "unreachable",
            "reachable": False,
            "browser_ws_url": None,
            "redacted_ws_url": None,
            "source": None,
            "port": None,
            "detail": str(exc),
        }


def _is_cdp_reachable(
    cdp_url: str,
    timeout: float = 2.0,
    active_port_file: Optional[Path] = None,
) -> bool:
    if hasattr(web_relay, "discover_cdp_endpoint"):
        try:
            res = web_relay.discover_cdp_endpoint(
                cdp_url=cdp_url,
                active_port_file=active_port_file,
                timeout=timeout,
            )
            if isinstance(res, dict) and "reachable" in res:
                return bool(res.get("reachable"))
        except Exception:
            return False
    url = cdp_url.rstrip("/") + "/json/version"
    req = urllib.request.Request(url, method="GET")
    try:
        with _loopback_opener().open(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False


def _probe_cdp_reachable(cdp_url: str, active_port_file: Optional[Path] = None) -> bool:
    """Call _is_cdp_reachable while preserving 1-arg mock compatibility when active_port_file is None."""
    if active_port_file is not None:
        return _is_cdp_reachable(cdp_url, active_port_file=active_port_file)
    return _is_cdp_reachable(cdp_url)


def _is_local_llm_reachable(llm_url: str, timeout: float = 2.0) -> bool:
    base = re.sub(r"/v1/chat/completions/?$", "", llm_url.rstrip("/"))
    url = base + "/v1/models"
    req = urllib.request.Request(url, method="GET")
    try:
        with _loopback_opener().open(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False


def _playwright_available() -> bool:
    try:
        import playwright.sync_api  # noqa: F401
        return True
    except ImportError:
        return False


def _try_copy_clipboard(text: str) -> Tuple[bool, str]:
    """Try copying text to clipboard (macOS pbcopy or X11/Wayland) cleanly without failing headless."""
    env = os.environ.copy()
    has_x_or_wl = bool(env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"))
    if sys.platform == "darwin" and not has_x_or_wl:
        candidates: List[List[str]] = [["pbcopy"]]
    elif has_x_or_wl:
        candidates = [
            ["xclip", "-selection", "clipboard"],
            ["xsel", "--clipboard", "--input"],
            ["wl-copy"],
        ]
    else:
        return False, "no_display"

    for cmd in candidates:
        exe = shutil.which(cmd[0])
        if not exe:
            continue
        try:
            proc = subprocess.run(
                [exe] + cmd[1:],
                input=text,
                text=True,
                encoding="utf-8",
                capture_output=True,
                timeout=3,
                env=env,
            )
            if proc.returncode == 0:
                return True, cmd[0]
        except (OSError, subprocess.SubprocessError):
            continue
    return False, "clipboard_tool_unavailable"


def _read_clipboard() -> Tuple[str, str]:
    """Read text from clipboard (macOS pbpaste or X11/Wayland via detect_display_env)."""
    env = web_relay.detect_display_env()
    has_x_or_wl = bool(env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"))
    if sys.platform == "darwin" and not has_x_or_wl:
        candidates: List[List[str]] = [["pbpaste"]]
    elif not has_x_or_wl:
        raise BridgeError("No X11 DISPLAY or WAYLAND_DISPLAY available; cannot read clipboard")
    elif env.get("WAYLAND_DISPLAY") and not env.get("DISPLAY"):
        candidates = [
            ["wl-paste"],
            ["xclip", "-o", "-selection", "clipboard"],
            ["xsel", "-ob"],
        ]
    else:
        candidates = [
            ["xclip", "-o", "-selection", "clipboard"],
            ["xsel", "-ob"],
            ["wl-paste"],
        ]
        if sys.platform == "darwin":
            candidates.append(["pbpaste"])

    saw_tool = False
    saw_empty = False
    last_err = ""
    for cmd in candidates:
        exe = shutil.which(cmd[0])
        if not exe:
            continue
        saw_tool = True
        try:
            proc = subprocess.run(
                [exe] + cmd[1:],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                env=env,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            last_err = str(exc)
            continue
        if proc.returncode == 0:
            if (proc.stdout or "").strip():
                return proc.stdout, cmd[0]
            saw_empty = True
        else:
            err_txt = (proc.stderr or "").strip()
            if err_txt:
                last_err = err_txt

    if saw_empty:
        raise BridgeError("Clipboard is empty")
    if not saw_tool:
        raise BridgeError("No clipboard utility found (install xclip, xsel, wl-clipboard, or use macOS pbpaste)")
    raise BridgeError(f"Failed to read clipboard: {last_err or 'clipboard unavailable'}")


def _relay_via_local_llm(
    task_id: str,
    prompt_text: str,
    llm_url: str,
    llm_model: str,
    timeout: int,
) -> str:
    payload = {
        "model": llm_model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are an engineering and research assistant executing an offloaded AGY bridge task. "
                    "Be concise, factual, cite exact file paths/symbols from the prompt, and never invent outputs."
                ),
            },
            {"role": "user", "content": prompt_text},
        ],
        "temperature": 0.2,
        "max_tokens": 2048,
    }
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        llm_url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with _loopback_opener().open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")[:400]
        raise BridgeError(f"local-llm HTTP {exc.code}: {err_body}") from exc
    except Exception as exc:
        raise BridgeError(f"local-llm request failed ({llm_url}): {exc}") from exc

    try:
        parsed = json.loads(raw)
        content = parsed["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
        raise BridgeError(f"Unexpected local-llm response format: {exc}") from exc

    content = str(content or "").strip()
    if not content:
        raise BridgeError("local-llm returned empty completion content")

    header = (
        f"# Result: {task_id}\n\n"
        f"- **Channel**: `local-llm`\n"
        f"- **Model**: `{llm_model}`\n"
        f"- **Cloud Tokens Used**: `0`\n"
        f"- **Completed At**: `{_utc_now_iso()}`\n\n"
        "---\n\n"
    )
    return header + content + "\n"


def _build_drive_quick_prompt(task_id: str, inbox_meta: Dict[str, Any]) -> str:
    repo = inbox_meta.get("repo")
    title = inbox_meta.get("title") or task_id
    snapshot_hint = (
        f" and `@Google Drive AGY_GEMINI_BRIDGE/04_SNAPSHOTS/{repo}/`"
        if repo
        else ""
    )
    return (
        f"Use @Google Drive to read `AGY_GEMINI_BRIDGE/01_INBOX/{task_id}.md`{snapshot_hint}. "
        f"Execute task `{task_id}` ({title}) per `AGY_GEMINI_BRIDGE/00_STATE/PROTOCOL.md`. "
        f"Begin your response with `# Result: {task_id}` and save/return Markdown for "
        f"`AGY_GEMINI_BRIDGE/02_OUTBOX/{task_id}.result.md`."
    )


def _validate_bounded_float(value: Any, label: str, lo: float, hi: float) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise BridgeError(f"Invalid {label}: {value!r}") from exc
    if not (lo <= num <= hi) or num != num:
        raise BridgeError(f"Invalid {label} {num}: must be within [{lo}, {hi}]")
    return num


def _raise_relay_error(exc: Exception) -> None:
    upload_err_cls = getattr(web_relay, "WebRelayUploadError", None)
    if upload_err_cls is not None and isinstance(exc, upload_err_cls):
        raise BridgeUploadError(str(exc)) from exc
    auth_err_cls = getattr(web_relay, "WebRelayAuthError", None)
    if auth_err_cls is not None and isinstance(exc, auth_err_cls):
        raise BridgeError(f"AUTH_ERROR: {exc}") from exc
    timeout_err_cls = getattr(web_relay, "WebRelayTimeoutError", None)
    if timeout_err_cls is not None and isinstance(exc, timeout_err_cls):
        raise BridgeTimeoutError(
            str(exc),
            partial_md=str(getattr(exc, "partial_md", "") or ""),
            partial_chars=getattr(exc, "partial_chars", None),
            chat_url=str(getattr(exc, "chat_url", "") or ""),
            timeout_s=getattr(exc, "timeout_s", None),
            task_id=str(getattr(exc, "task_id", "") or ""),
        ) from exc
    raise BridgeError(str(exc)) from exc


def _save_partial_timeout_output(
    root: Path,
    task_id: str,
    exc: BaseException,
) -> Optional[Path]:
    raw_partial = str(getattr(exc, "partial_md", "") or "").strip()
    if not raw_partial:
        return None
    sanitized_partial, _ = redact_text(raw_partial)
    if hasattr(web_relay, "redact_ws_url"):
        sanitized_partial = web_relay.redact_ws_url(sanitized_partial) or sanitized_partial
    sanitized_partial = sanitized_partial.strip()
    if not sanitized_partial:
        return None
    chat_url = str(getattr(exc, "chat_url", "") or "").strip()
    if chat_url and hasattr(web_relay, "redact_ws_url"):
        chat_url = web_relay.redact_ws_url(chat_url) or chat_url
    timeout_s = getattr(exc, "timeout_s", None)
    outbox_dir = root / "02_OUTBOX"
    outbox_dir.mkdir(parents=True, exist_ok=True)
    partial_path = _ensure_within(outbox_dir, outbox_dir / f"{task_id}.partial.md")
    header_lines = [
        f"# Partial Result (Timed Out): {task_id}",
        "",
        "- **Status**: `timed_out_partial`",
    ]
    if timeout_s is not None:
        header_lines.append(f"- **Timeout**: `{timeout_s}s`")
    if chat_url:
        header_lines.append(f"- **Chat URL**: `{chat_url}`")
    header_lines.extend([
        f"- **Captured Chars**: `{len(sanitized_partial)}`",
        f"- **Captured At**: `{_utc_now_iso()}`",
        "",
        "---",
        "",
    ])
    _atomic_write_text(partial_path, "\n".join(header_lines) + sanitized_partial + "\n")
    return partial_path


def _re_raise_with_partial_saved(root: Path, task_id: str, exc: BaseException) -> None:
    partial_path = _save_partial_timeout_output(root, task_id, exc)
    msg = str(exc)
    if partial_path is not None:
        msg = f"{msg} Partial sanitized output saved to: {partial_path}"
    raise BridgeTimeoutError(
        msg,
        partial_md=str(getattr(exc, "partial_md", "") or ""),
        partial_chars=getattr(exc, "partial_chars", None),
        chat_url=str(getattr(exc, "chat_url", "") or ""),
        timeout_s=getattr(exc, "timeout_s", None),
        task_id=str(getattr(exc, "task_id", "") or task_id),
    ) from exc


def _task_lease_path(root: Path, task_id: str) -> Path:
    leases_dir = _ensure_within(root / "00_STATE", root / "00_STATE" / "LEASES")
    leases_dir.mkdir(parents=True, exist_ok=True)
    return _ensure_within(leases_dir, leases_dir / f"{_validate_task_id(task_id)}.json")


def _write_task_lease(
    root: Path,
    task_id: str,
    *,
    holder: str,
    task_type: str,
    model: str,
    thinking: str,
    note: str = "",
) -> Path:
    path = _task_lease_path(root, task_id)
    now_iso = _utc_now_iso()
    existing = _read_json(path, default={})
    payload = {
        "version": BRIDGE_VERSION,
        "scope": "task",
        "holder": holder,
        "task_id": task_id,
        "task_type": task_type,
        "model": model,
        "thinking": thinking,
        "locked_at": existing.get("locked_at") or now_iso,
        "updated_at": now_iso,
        "note": note,
    }
    _atomic_write_json(path, payload)
    return path


def _sync_queue_path(root: Path) -> Path:
    state_dir = _ensure_within(root, root / "00_STATE")
    state_dir.mkdir(parents=True, exist_ok=True)
    return _ensure_within(state_dir, state_dir / "sync_queue.jsonl")


def _enqueue_sync_job(root: Path, remote: str, ops: Sequence[Dict[str, str]]) -> Path:
    qpath = _sync_queue_path(root)
    record = {
        "id": uuid.uuid4().hex,
        "queued_at": _utc_now_iso(),
        "remote": remote,
        "ops": list(ops),
    }
    line = json.dumps(record, ensure_ascii=False) + "\n"
    with _bridge_state_lock(root):
        with open(qpath, "a", encoding="utf-8") as fh:
            fh.write(line)
    return qpath


_SYNC_QUEUE_INFLIGHT_NAME = "sync_queue.inflight.jsonl"
_SYNC_QUEUE_ACK_NAME = "sync_queue.inflight.ack"
_SYNC_QUEUE_FLUSH_LOCK_NAME = "sync_flush.lock"


def _sync_queue_inflight_path(root: Path) -> Path:
    return _sync_queue_path(root).with_name(_SYNC_QUEUE_INFLIGHT_NAME)


def _sync_queue_ack_path(root: Path) -> Path:
    return _sync_queue_path(root).with_name(_SYNC_QUEUE_ACK_NAME)


def _sync_queue_flush_lock_path(root: Path) -> Path:
    state_dir = _ensure_within(root, root / "00_STATE")
    state_dir.mkdir(parents=True, exist_ok=True)
    return _ensure_within(state_dir, state_dir / _SYNC_QUEUE_FLUSH_LOCK_NAME)


def _sync_queue_acked_lines(ack_path: Path) -> set:
    """Return the set of inflight line indexes recorded in the ack sidecar."""
    acked: set = set()
    try:
        if ack_path.is_file():
            for tok in ack_path.read_text(encoding="utf-8", errors="replace").split():
                try:
                    acked.add(int(tok))
                except ValueError:
                    continue
    except OSError:
        pass
    return acked


def _read_sync_inflight_lines(inflight_path: Path, ack_path: Path) -> List[str]:
    """Recover the UN-acked lines of a leftover inflight file from a prior crash.

    Returns lines that were claimed but not yet acknowledged (acked lines were
    already side-effected and must not be reprocessed).
    """
    if not inflight_path.is_file():
        return []
    try:
        lines = [ln for ln in inflight_path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
    except OSError:
        return []
    acked = _sync_queue_acked_lines(ack_path)
    return [ln for i, ln in enumerate(lines) if i not in acked]


def _flush_sync_queue(root: Path, default_remote: str) -> Dict[str, Any]:
    qpath = _sync_queue_path(root)
    inflight_path = _sync_queue_inflight_path(root)
    ack_path = _sync_queue_ack_path(root)

    # Serialize concurrent flushers with a dedicated flock held for the whole
    # flush; a concurrent flusher returns zeros immediately (non-blocking).
    flush_lock_path = _sync_queue_flush_lock_path(root)
    flush_lock_fh = open(flush_lock_path, "a+", encoding="utf-8")
    try:
        fcntl.flock(flush_lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        flush_lock_fh.close()
        return {"processed": 0, "remaining": 0, "errors": []}

    try:
        if not qpath.is_file() and not inflight_path.is_file():
            return {"processed": 0, "remaining": 0, "errors": []}

        # Claim the queue atomically (WAL): recover any leftover inflight lines
        # from a previous crash, then os.replace the queue to the inflight file.
        with _bridge_state_lock(root):
            recovered = _read_sync_inflight_lines(inflight_path, ack_path)
            try:
                ack_path.unlink()
            except OSError:
                pass
            try:
                inflight_path.unlink()
            except OSError:
                pass
            queued: List[str] = []
            if qpath.is_file():
                queued = [ln for ln in qpath.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
            raw_lines = recovered + queued
            if not raw_lines:
                return {"processed": 0, "remaining": 0, "errors": []}
            _atomic_write_text(inflight_path, "\n".join(raw_lines) + "\n")
            _atomic_write_text(qpath, "")

        processed = 0
        failed: List[str] = []
        errors: List[str] = []
        acked_count = 0
        for idx, raw in enumerate(raw_lines):
            try:
                job = json.loads(raw)
            except json.JSONDecodeError:
                _append_sync_ack(ack_path, idx)
                acked_count += 1
                continue
            remote = resolve_remote(job.get("remote") or default_remote)
            try:
                for op in job.get("ops") or ():
                    kind = str(op.get("kind") or "")
                    if kind == "mkdir":
                        _rclone_mkdir(f"{remote}/{op['dst']}")
                    elif kind == "copyto":
                        src = Path(op["src"])
                        if src.is_file():
                            _rclone_copyto(str(src), f"{remote}/{op['dst']}")
                    elif kind == "copydir":
                        src = Path(op["src"])
                        if src.is_dir():
                            _rclone_copy_dir(src, f"{remote}/{op['dst']}")
                    elif kind == "delete":
                        _rclone_delete_if_exists(f"{remote}/{op['dst']}")
                processed += 1
                _append_sync_ack(ack_path, idx)
                acked_count += 1
            except Exception as exc:
                failed.append(raw)
                errors.append(str(exc))

        if failed:
            with _bridge_state_lock(root):
                existing = qpath.read_text(encoding="utf-8", errors="replace") if qpath.is_file() else ""
                combined = "\n".join(failed) + "\n" + existing
                _atomic_write_text(qpath, combined)
            _sync_queue_cleanup(inflight_path, ack_path)
            return {"processed": processed, "remaining": len(failed), "errors": errors}

        _sync_queue_cleanup(inflight_path, ack_path)
        return {"processed": processed, "remaining": 0, "errors": errors}
    finally:
        try:
            fcntl.flock(flush_lock_fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        flush_lock_fh.close()


def _append_sync_ack(ack_path: Path, idx: int) -> None:
    try:
        with open(ack_path, "a", encoding="utf-8") as fh:
            fh.write(f"{idx}\n")
            fh.flush()
            os.fsync(fh.fileno())
    except OSError:
        pass


def _sync_queue_cleanup(inflight_path: Path, ack_path: Path) -> None:
    for p in (inflight_path, ack_path):
        try:
            p.unlink()
        except OSError:
            pass


def build_inline_attachment_fallback(
    attachments: Sequence[Path],
    max_bytes: int = MAX_INLINE_FALLBACK_BYTES,
) -> Tuple[str, str]:
    """Validate and format a single small UTF-8 text attachment for explicit inline fallback."""
    valid = [Path(p) for p in attachments if p is not None]
    if len(valid) != 1:
        raise BridgeError(
            f"Inline attachment fallback requires exactly 1 file (got {len(valid)})"
        )
    src = valid[0].expanduser().resolve()
    if not src.is_file():
        raise BridgeError(f"Inline fallback attachment not found: {src.name}")
    excluded, reason = is_excluded_rel_path(src.name)
    if excluded:
        raise BridgeError(f"Inline fallback blocked by security exclusion ({reason})")
    try:
        raw_bytes = src.read_bytes()
    except OSError as exc:
        raise BridgeError(f"Cannot read inline fallback attachment {src.name}: {exc}") from exc
    if len(raw_bytes) > max_bytes:
        raise BridgeError(
            f"Inline fallback rejected: {src.name} is {len(raw_bytes)} bytes (limit {max_bytes})"
        )
    if is_binary_bytes(raw_bytes):
        raise BridgeError(f"Inline fallback rejected: {src.name} is binary or non-UTF-8")
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BridgeError(f"Inline fallback rejected: {src.name} is not valid UTF-8") from exc
    redacted, _ = redact_text(text)
    redacted = _HOST_ABS_PATH_RE.sub("<REDACTED_HOST_PATH>", redacted)
    safe_name = Path(src.name).name
    block = (
        f"\n\n[BEGIN INLINE ATTACHMENT: {safe_name}]\n"
        f"{redacted.rstrip()}\n"
        f"[END INLINE ATTACHMENT: {safe_name}]\n"
    )
    return block, safe_name


def _redact_cdp_endpoint(endpoint: str) -> str:
    if hasattr(web_relay, "redact_ws_url"):
        return str(web_relay.redact_ws_url(endpoint))
    return re.sub(r"(/devtools/browser/)[^\s/?#]+", r"\1<redacted>", str(endpoint))


def _relay_via_cdp(
    task_id: str,
    prompt_text: str,
    cdp_url: str,
    timeout: int,
    model: str = "4 Neon",
    thinking: str = "High",
    gem_url: Optional[str] = None,
    attachments: Sequence[Path] = (),
    wait_allow_seconds: float = DEFAULT_WAIT_ALLOW_SECONDS,
    upload_timeout: float = DEFAULT_UPLOAD_TIMEOUT_SECONDS,
    debug_upload: bool = False,
    active_port_file: Optional[Path] = None,
) -> Tuple[str, Dict[str, Any]]:
    ego_tip = (
        " Or run with `--mode auto` / `--mode ego-browser` (Ego Lite is available on this host)."
        if hasattr(web_relay, "is_ego_browser_available") and web_relay.is_ego_browser_available()
        else ""
    )
    if not _playwright_available():
        raise BridgeError(
            "Playwright is not installed; install playwright or use --mode bundle." + ego_tip
        )
    if not _probe_cdp_reachable(cdp_url, active_port_file=active_port_file):
        raise BridgeError(
            f"CDP endpoint {_redact_cdp_endpoint(cdp_url)} is not reachable. "
            "Run `agy-bridge browser connect --wait-allow 60` "
            "(or `agy-bridge browser start`), or use --mode local-llm / --mode bundle." + ego_tip
        )

    connect_cdp_url = cdp_url
    if hasattr(web_relay, "discover_cdp_endpoint"):
        disc = _discover_cdp_status(cdp_url, active_port_file=active_port_file)
        if disc.get("reachable") and disc.get("browser_ws_url"):
            connect_cdp_url = str(disc["browser_ws_url"])

    try:
        cdp_res = web_relay.relay_via_web_gemini(
            task_id=task_id,
            prompt_text=prompt_text,
            cdp_url=connect_cdp_url,
            model=model,
            thinking=thinking,
            timeout=timeout,
            gem_url=gem_url,
            skip_cdp_probe=True,
            attachments=tuple(attachments),
            wait_allow_seconds=wait_allow_seconds,
            upload_timeout=upload_timeout,
            debug_upload=debug_upload,
            active_port_file=active_port_file,
        )
    except web_relay.WebRelayError as exc:
        _raise_relay_error(exc)

    safe_endpoint = _redact_cdp_endpoint(connect_cdp_url)
    raw_md = str(cdp_res.get("result_md") or "").strip()
    if raw_md.startswith(f"# Result: {task_id}"):
        full_md = raw_md + "\n"
    else:
        header = (
            f"# Result: {task_id}\n\n"
            f"- **Channel**: `cdp`\n"
            f"- **Endpoint**: `{safe_endpoint}`\n"
            f"- **Model**: `{cdp_res.get('selected_model', model)}`\n"
            f"- **Fallback Used**: `{cdp_res.get('fallback_used', False)}`\n"
            f"- **Latency**: `{cdp_res.get('latency_s', 0.0)}s`\n"
            f"- **Completed At**: `{_utc_now_iso()}`\n\n"
            "---\n\n"
        )
        full_md = header + raw_md + "\n"
    return full_md, cdp_res


def _resolve_relay_snapshot_path(
    root: Path,
    task_id: str,
    inbox_meta: Dict[str, Any],
    *,
    snapshots_root: Optional[Path] = None,
    prefer_gem_slots: bool = True,
) -> Optional[Path]:
    """Return path to sanitized snapshot attachment (.txt slot if active, else SNAPSHOT.md)."""
    if prefer_gem_slots:
        slots_dir = root / "06_GEM_SLOTS"
        active_task_slot = slots_dir / "02_ACTIVE_TASK.txt"
        code_slot = slots_dir / "03_CODE_SNAPSHOT.txt"
        if active_task_slot.is_file() and code_slot.is_file():
            try:
                active_txt = active_task_slot.read_text(encoding="utf-8", errors="replace")
                snap_txt = code_slot.read_text(encoding="utf-8", errors="replace")
                if (
                    task_id in active_txt
                    and snap_txt.strip()
                    and snap_txt != GEM_IDLE_PLACEHOLDERS["03_CODE_SNAPSHOT.txt"]
                ):
                    return code_slot
            except OSError:
                pass

    repo_name = inbox_meta.get("repo")
    if isinstance(repo_name, str) and repo_name.strip():
        snaps_base = snapshots_root if snapshots_root is not None else (root / "04_SNAPSHOTS")
        safe_repo = re.sub(r"[^A-Za-z0-9._-]+", "_", repo_name.strip()).strip("_")
        if safe_repo:
            candidate = snaps_base / safe_repo / "SNAPSHOT.md"
            _ensure_within(snaps_base, candidate)
            if candidate.is_file() and candidate.stat().st_size > 0:
                return candidate
    return None


def _build_harness_task_text(prompt_text: str, snapshot_path: Optional[Path]) -> str:
    """Keep prompt concise when snapshot_path is attached as a file upload."""
    if snapshot_path is None:
        return prompt_text
    return re.sub(
        r"## Sanitized Repository Context\n\n[\s\S]*?(?=\n## (?:Extra Context|Output Contract)\b|$)",
        f"## Sanitized Repository Context\n\n(Attached as file `{snapshot_path.name}`.)\n\n",
        prompt_text,
        count=1,
    )


def _relay_via_browser_harness(
    task_id: str,
    task_text: str,
    snapshot_path: Optional[Path],
    gemini_url: str,
    model: str = "4 Neon",
    thinking: str = "High",
    timeout: int = 240,
    extra_attachments: Sequence[Path] = (),
    wait_allow_seconds: float = DEFAULT_WAIT_ALLOW_SECONDS,
    upload_timeout: float = DEFAULT_UPLOAD_TIMEOUT_SECONDS,
    debug_upload: bool = False,
    bridge_root: Optional[Path] = None,
    tool_mode: str = "",
    assets_out_dir: Optional[Path] = None,
) -> Tuple[str, Dict[str, Any]]:
    if not hasattr(web_relay, "relay_via_browser_harness"):
        raise BridgeError("web_relay.relay_via_browser_harness is not available")
    try:
        call_kwargs: Dict[str, Any] = {
            "task_id": task_id,
            "task_text": task_text,
            "snapshot_path": snapshot_path,
            "gemini_url": gemini_url,
            "model": model,
            "thinking": thinking,
            "timeout": timeout,
            "extra_attachments": tuple(extra_attachments),
            "wait_allow_seconds": wait_allow_seconds,
            "upload_timeout": upload_timeout,
            "debug_upload": debug_upload,
        }
        if bridge_root is not None:
            call_kwargs["bridge_root"] = bridge_root
        if tool_mode:
            call_kwargs["tool_mode"] = tool_mode
        if assets_out_dir is not None:
            call_kwargs["assets_out_dir"] = assets_out_dir
        res = dict(web_relay.relay_via_browser_harness(**call_kwargs) or {})
    except web_relay.WebRelayError as exc:
        _raise_relay_error(exc)

    raw_md = str(res.get("result_md") or "").strip()
    if raw_md.startswith(f"# Result: {task_id}"):
        full_md = raw_md + "\n"
    else:
        header = (
            f"# Result: {task_id}\n\n"
            f"- **Channel**: `browser-harness`\n"
            f"- **Gemini URL**: `{gemini_url}`\n"
            f"- **Model**: `{res.get('selected_model', model)}`\n"
            f"- **Fallback Used**: `{res.get('fallback_used', False)}`\n"
            f"- **Latency**: `{res.get('latency_s', 0.0)}s`\n"
            f"- **Completed At**: `{_utc_now_iso()}`\n\n"
            "---\n\n"
        )
        full_md = header + raw_md + "\n"
    return full_md, res


def _parse_extra_attachments(attach_arg: Optional[str]) -> List[Path]:
    """Validate comma-separated sanitized attachment paths against secret/binary exclusions."""
    if not attach_arg:
        return []
    paths: List[Path] = []
    for raw in str(attach_arg).split(","):
        cleaned = raw.strip()
        if not cleaned:
            continue
        p = Path(cleaned).expanduser().resolve()
        if not p.is_file():
            raise BridgeError(f"Attachment file not found: {p}")
        for cand in (p.name, cleaned):
            excluded, reason = is_excluded_rel_path(cand)
            if excluded:
                raise BridgeError(f"Attachment '{cand}' blocked by security exclusion ({reason})")
        try:
            sample = p.read_bytes()[:8192]
        except OSError as exc:
            raise BridgeError(f"Cannot read attachment {p}: {exc}") from exc
        if is_binary_bytes(sample):
            raise BridgeError(f"Attachment '{p.name}' rejected: binary file")
        paths.append(p)
    return paths


def _create_single_bundle_attachment(
    task_id: str,
    attachments: Sequence[Path],
    bundle_dir: Path,
) -> Path:
    """Merge multiple UTF-8 sanitized text files into one single sanitized bundle upload file."""
    parts: List[str] = [f"# AGY Sanitized Bundle ({task_id})\n\n"]
    total_redactions = 0
    for idx, src in enumerate(attachments, start=1):
        resolved = Path(src).expanduser().resolve()
        if not resolved.is_file():
            raise BridgeError(f"Attachment file not found: {resolved}")
        excluded, reason = is_excluded_rel_path(resolved.name)
        if excluded:
            raise BridgeError(f"Attachment '{resolved.name}' blocked by security exclusion ({reason})")
        raw_bytes = resolved.read_bytes()
        if is_binary_bytes(raw_bytes):
            raise BridgeError(f"Cannot single-bundle binary attachment: {resolved.name}")
        text = raw_bytes.decode("utf-8")
        redacted, r_cnt = redact_text(text)
        total_redactions += r_cnt
        redacted = _HOST_ABS_PATH_RE.sub("<REDACTED_HOST_PATH>", redacted)
        parts.append(f"=== FILE {idx}: {resolved.name} ===\n{redacted.rstrip()}\n\n")
    out_path = bundle_dir / f"agy-bundle-{_validate_task_id(task_id)}.txt"
    _atomic_write_text(out_path, "".join(parts))
    return out_path


def _prepare_browser_relay_payload(
    *,
    root: Path,
    task_id: str,
    prompt_text: str,
    inbox_meta: Dict[str, Any],
    extra_attachments: Sequence[Path],
    transport: str = "compat",
    inline_max_bytes: int = DEFAULT_INLINE_TRANSPORT_BYTES,
    project_dir: Optional[Union[str, Path]] = None,
    files: Sequence[str] = (),
    instructions_override: Optional[str] = None,
    writeback_mode: str = "dom",
    remote_name: Optional[str] = None,
    sync_repo: Optional[str] = None,
    allow_dirty: bool = False,
    bundle_tmp_dir: Optional[Path] = None,
    snapshots_root: Optional[Path] = None,
    prefer_gem_slots: bool = True,
) -> Dict[str, Any]:
    """Resolve task_text + attachments cleanly across compat, inline, bundle, and github-mcp."""
    norm_transport = (transport or "compat").strip().lower()
    if norm_transport == "github-mcp":
        target_proj = Path(project_dir).expanduser().resolve() if project_dir else Path.cwd().resolve()
        try:
            repo_info = github_mcp.inspect_github_repo(target_proj, remote_name=remote_name)
            github_mcp.verify_github_mcp_eligibility(
                repo_info,
                sync_repo=sync_repo,
                allow_dirty=allow_dirty,
                writeback_mode=writeback_mode,
                target_files=files,
            )
            instr = (instructions_override or "").strip()
            if not instr:
                m_instr = re.search(
                    r"## Instructions\n\n([\s\S]*?)(?=\n## (?:Sanitized|Extra Context|Output Contract)\b|$)",
                    prompt_text,
                )
                instr = m_instr.group(1).strip() if m_instr else prompt_text
            mcp_prompt = github_mcp.build_github_mcp_prompt(
                task_id=task_id,
                instructions=instr,
                repo_info=repo_info,
                files=files,
                writeback_mode=writeback_mode,
                sync_repo=sync_repo,
                outbox_rel=f"02_OUTBOX/{task_id}.result.md",
            )
        except github_mcp.GitHubMCPError as exc:
            raise BridgeError(f"GitHub MCP transport blocked: {exc}") from exc
        return {
            "task_text": mcp_prompt,
            "snapshot_path": None,
            "extra_attachments": [],
            "attachment_mode": "github-mcp",
            "transport": "github-mcp",
            "repo_info": repo_info,
        }

    snapshot_path = _resolve_relay_snapshot_path(
        root,
        task_id,
        inbox_meta,
        snapshots_root=snapshots_root,
        prefer_gem_slots=prefer_gem_slots,
    )
    extras = list(extra_attachments)

    if norm_transport == "compat":
        all_att = ([snapshot_path] if snapshot_path is not None else []) + list(extras)
        if len(all_att) >= 2 and bundle_tmp_dir is not None:
            bundle_path = _create_single_bundle_attachment(task_id, all_att, bundle_tmp_dir)
            task_text = _build_harness_task_text(prompt_text, snapshot_path)
            return {
                "task_text": task_text,
                "snapshot_path": bundle_path,
                "extra_attachments": [],
                "attachment_mode": "single_bundle",
                "transport": "bundle",
            }
        task_text = _build_harness_task_text(prompt_text, snapshot_path) if all_att else prompt_text
        return {
            "task_text": task_text,
            "snapshot_path": snapshot_path,
            "extra_attachments": extras,
            "attachment_mode": "file" if all_att else "none",
            "transport": "compat",
        }

    # "auto" (run/fanout), "inline", or "bundle"
    all_att = ([snapshot_path] if snapshot_path is not None else []) + list(extras)
    can_try_inline = norm_transport == "inline" or (norm_transport == "auto" and not extras)
    if can_try_inline:
        if not extras:
            raw_bytes = len(prompt_text.encode("utf-8"))
            if raw_bytes <= inline_max_bytes or norm_transport == "inline":
                return {
                    "task_text": prompt_text,
                    "snapshot_path": None,
                    "extra_attachments": [],
                    "attachment_mode": "inline" if snapshot_path is not None else "none",
                    "transport": "inline",
                }
        elif len(all_att) == 1:
            single_bytes = all_att[0].stat().st_size if all_att[0].is_file() else 0
            if len(prompt_text.encode("utf-8")) + single_bytes <= inline_max_bytes:
                inline_block, _ = build_inline_attachment_fallback([all_att[0]], max_bytes=inline_max_bytes)
                return {
                    "task_text": prompt_text + inline_block,
                    "snapshot_path": None,
                    "extra_attachments": [],
                    "attachment_mode": "inline",
                    "transport": "inline",
                }
        elif norm_transport == "inline" and bundle_tmp_dir is not None:
            bundle_path = _create_single_bundle_attachment(task_id, all_att, bundle_tmp_dir)
            if len(prompt_text.encode("utf-8")) + bundle_path.stat().st_size <= inline_max_bytes:
                inline_block, _ = build_inline_attachment_fallback([bundle_path], max_bytes=inline_max_bytes)
                return {
                    "task_text": prompt_text + inline_block,
                    "snapshot_path": None,
                    "extra_attachments": [],
                    "attachment_mode": "inline",
                    "transport": "inline",
                }

    if len(all_att) >= 2 and bundle_tmp_dir is not None:
        bundle_path = _create_single_bundle_attachment(task_id, all_att, bundle_tmp_dir)
        task_text = _build_harness_task_text(prompt_text, snapshot_path)
        return {
            "task_text": task_text,
            "snapshot_path": bundle_path,
            "extra_attachments": [],
            "attachment_mode": "single_bundle",
            "transport": "bundle",
        }

    task_text = _build_harness_task_text(prompt_text, snapshot_path) if all_att else prompt_text
    return {
        "task_text": task_text,
        "snapshot_path": snapshot_path,
        "extra_attachments": extras,
        "attachment_mode": "file" if all_att else "none",
        "transport": "bundle" if all_att else "inline",
    }


def _should_use_warm_pool(
    *,
    explicit_warm: bool = False,
    cold: bool = False,
) -> bool:
    if cold:
        return False
    if os.environ.get("AGY_BRIDGE_WARM_POOL", "1") == "0" and not explicit_warm:
        return False
    ego_fn = getattr(web_relay, "relay_via_ego_browser", None)
    if ego_fn is None:
        return False
    if not explicit_warm and getattr(ego_fn, "__module__", "") != "web_relay":
        # Preserve unit tests that monkeypatch web_relay.relay_via_ego_browser.
        return False
    return True


def _relay_via_ego_browser(
    task_id: str,
    task_text: str,
    snapshot_path: Optional[Path],
    extra_attachments: Sequence[Path],
    assets_out_dir: Optional[Path],
    gemini_url: str,
    model: str = "4 Neon",
    thinking: str = "High",
    timeout: int = 240,
    tool_mode: str = "",
    *,
    use_warm_pool: Optional[bool] = None,
    cold: bool = False,
    strict_warm_pool: bool = False,
    pool_size: Optional[int] = None,
) -> Tuple[str, Dict[str, Any]]:
    if not hasattr(web_relay, "relay_via_ego_browser"):
        raise BridgeError("web_relay.relay_via_ego_browser is not available")

    want_warm = _should_use_warm_pool(explicit_warm=bool(use_warm_pool), cold=cold)
    res: Optional[Dict[str, Any]] = None
    channel_label = "ego-browser"
    if want_warm:
        try:
            res = relay_daemon.relay_via_warm_pool(
                task_id=task_id,
                task_text=task_text,
                snapshot_path=snapshot_path,
                extra_attachments=extra_attachments,
                assets_out_dir=assets_out_dir,
                gemini_url=gemini_url,
                model=model,
                thinking=thinking,
                timeout=timeout,
                tool_mode=tool_mode,
                pool_size=pool_size,
            )
            channel_label = "ego-browser-warm"
        except (
            relay_daemon.RelayDaemonAuthError,
            relay_daemon.RelayDaemonUploadError,
            relay_daemon.RelayDaemonTimeoutError,
        ) as exc:
            _raise_relay_error(exc)
        except relay_daemon.RelayDaemonError as exc:
            if strict_warm_pool:
                _raise_relay_error(exc)
            res = None

    if res is None:
        try:
            res = web_relay.relay_via_ego_browser(
                task_id=task_id,
                task_text=task_text,
                snapshot_path=snapshot_path,
                extra_attachments=extra_attachments,
                assets_out_dir=assets_out_dir,
                gemini_url=gemini_url,
                model=model,
                thinking=thinking,
                timeout=timeout,
                tool_mode=tool_mode,
            )
        except web_relay.WebRelayError as exc:
            _raise_relay_error(exc)

    raw_md = str(res.get("result_md") or "").strip()
    if raw_md.startswith(f"# Result: {task_id}"):
        full_md = raw_md + "\n"
    else:
        header = (
            f"# Result: {task_id}\n\n"
            f"- **Channel**: `{channel_label}`\n"
            f"- **Gemini URL**: `{gemini_url}`\n"
            f"- **Model**: `{res.get('selected_model', model)}`\n"
            f"- **Fallback Used**: `{res.get('fallback_used', False)}`\n"
            f"- **Latency**: `{res.get('latency_s', 0.0)}s`\n"
            f"- **Completed At**: `{_utc_now_iso()}`\n\n"
            "---\n\n"
        )
        full_md = header + raw_md + "\n"
    return full_md, res


def _reset_dynamic_gem_slots(root: Path, remote: str, sync: bool) -> List[Path]:
    """Reset dynamic 06_GEM_SLOTS files (02..05) back to idle placeholders."""
    gem_slots_dir = root / "06_GEM_SLOTS"
    gem_slots_dir.mkdir(parents=True, exist_ok=True)
    reset_paths: List[Path] = []
    for slot_name in GEM_DYNAMIC_SLOT_FILES:
        slot_path = gem_slots_dir / slot_name
        _atomic_write_text(slot_path, GEM_IDLE_PLACEHOLDERS[slot_name])
        reset_paths.append(slot_path)
    if sync:
        _rclone_mkdir(f"{remote}/06_GEM_SLOTS")
        for slot_path in reset_paths:
            _rclone_copyto(str(slot_path), f"{remote}/06_GEM_SLOTS/{slot_path.name}")
    return reset_paths


def cmd_init(args: argparse.Namespace) -> Dict[str, Any]:
    root = resolve_bridge_root(args.bridge_root)
    remote = resolve_remote(args.remote)
    sync, sync_skipped_reason = _resolve_effective_sync(args, remote, allow_fallback=True)
    _ensure_local_dirs(root)

    protocol_path = root / "00_STATE" / "PROTOCOL.md"
    lease_path = root / "00_STATE" / "LEASE.json"
    manifest_path = root / "00_STATE" / "MANIFEST.json"
    scheduled_path = root / "05_SCHEDULED" / "SCHEDULED_TEMPLATES.md"
    gem_slots_dir = root / "06_GEM_SLOTS"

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

    gem_protocol_path = gem_slots_dir / "01_PROTOCOL.txt"
    _atomic_write_text(gem_protocol_path, PROTOCOL_MD)
    gem_slot_paths: List[Path] = [gem_protocol_path]
    for slot_name in GEM_DYNAMIC_SLOT_FILES:
        slot_path = gem_slots_dir / slot_name
        if args.force or not slot_path.is_file():
            _atomic_write_text(slot_path, GEM_IDLE_PLACEHOLDERS[slot_name])
        gem_slot_paths.append(slot_path)

    if sync:
        _rclone_copy_dir(root / "00_STATE", f"{remote}/00_STATE")
        _rclone_copyto(str(scheduled_path), f"{remote}/05_SCHEDULED/SCHEDULED_TEMPLATES.md")
        for slot_path in gem_slot_paths:
            _rclone_copyto(str(slot_path), f"{remote}/06_GEM_SLOTS/{slot_path.name}")

    out: Dict[str, Any] = {
        "status": "OK",
        "command": "init",
        "bridge_root": str(root),
        "remote": remote,
        "synced": sync,
        "folders": [str(root / d) for d in BUS_DIRS],
        "scheduled_templates": str(scheduled_path),
        "gem_slots": [str(p) for p in gem_slot_paths],
    }
    if sync_skipped_reason:
        out["sync_skipped_reason"] = sync_skipped_reason
    return out


def cmd_status(args: argparse.Namespace) -> Dict[str, Any]:
    root = resolve_bridge_root(args.bridge_root)
    remote = resolve_remote(args.remote)
    sync, sync_skipped_reason = _resolve_effective_sync(args, remote, allow_fallback=True)
    _ensure_local_dirs(root)

    lease_path = root / "00_STATE" / "LEASE.json"
    manifest_path = root / "00_STATE" / "MANIFEST.json"
    if sync:
        _rclone_pull_if_newer(f"{remote}/00_STATE/LEASE.json", lease_path)
        _rclone_pull_if_newer(f"{remote}/00_STATE/MANIFEST.json", manifest_path)

    lease = _read_json(lease_path, default=_default_lease())
    manifest = _read_json(manifest_path, default=_default_manifest())
    inbox_tasks = sorted(p.stem for p in (root / "01_INBOX").glob("*.md"))
    outbox_results = sorted(p.name for p in (root / "02_OUTBOX").glob("*.result.md"))

    out: Dict[str, Any] = {
        "status": "OK",
        "command": "status",
        "bridge_root": str(root),
        "remote": remote,
        "synced": sync,
        "lease": lease,
        "manifest_summary": {
            "total_tasks": manifest.get("total_tasks", 0),
            "completed_tasks": manifest.get("completed_tasks", 0),
            "cumulative_estimated_saved_tokens": manifest.get("cumulative_estimated_saved_tokens", 0),
        },
        "pending_inbox": inbox_tasks,
        "pending_outbox": outbox_results,
    }
    if sync_skipped_reason:
        out["sync_skipped_reason"] = sync_skipped_reason
    return out


def cmd_unlock(args: argparse.Namespace) -> Dict[str, Any]:
    root = resolve_bridge_root(args.bridge_root)
    remote = resolve_remote(args.remote)
    sync, sync_skipped_reason = _resolve_effective_sync(args, remote, allow_fallback=True)
    _ensure_local_dirs(root)

    with _bridge_state_lock(root):
        lease_path = root / "00_STATE" / "LEASE.json"
        prev = _read_json(lease_path, default=_default_lease())
        new_lease = _default_lease()
        new_lease["previous_holder"] = prev.get("holder")
        new_lease["previous_task_id"] = prev.get("task_id")
        new_lease["unlocked_at"] = _utc_now_iso()
        new_lease["unlock_reason"] = args.reason or "manual_unlock"
        _atomic_write_json(lease_path, new_lease)

        if sync:
            _rclone_mkdir(f"{remote}/00_STATE")
            _rclone_copyto(str(lease_path), f"{remote}/00_STATE/LEASE.json")

        reset_paths = _reset_dynamic_gem_slots(root, remote, sync)

    out: Dict[str, Any] = {
        "status": "OK",
        "command": "unlock",
        "bridge_root": str(root),
        "remote": remote,
        "synced": sync,
        "lease": new_lease,
        "gem_slots_reset": [str(p) for p in reset_paths],
    }
    if sync_skipped_reason:
        out["sync_skipped_reason"] = sync_skipped_reason
    return out


def _is_snapshot_noise_rel_path(rel_path: str) -> Tuple[bool, str]:
    """Return (excluded, reason) for cache, backup, log, and runtime noise paths."""
    norm = rel_path.replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    if not norm:
        return True, "empty_path"
    parts = [p for p in norm.split("/") if p]
    for part in parts[:-1]:
        if part in SNAPSHOT_EXCLUDED_DIRS:
            return True, f"excluded_dir:{part}"
    name = parts[-1]
    if name in SNAPSHOT_EXCLUDED_DIRS:
        return True, f"excluded_dir:{name}"
    lower_name = name.lower()
    if lower_name in SNAPSHOT_EXCLUDED_FILE_NAMES:
        return True, f"excluded_noise_file:{name}"
    for pattern in SNAPSHOT_EXCLUDED_FILE_GLOBS:
        if fnmatch.fnmatch(lower_name, pattern):
            return True, f"excluded_noise_pattern:{pattern}"
    return False, ""


def _build_project_snapshot(
    *,
    project_dir: Path,
    snapshots_root: Path,
    file_specs: Optional[Sequence[str]] = None,
    include_diff: bool = False,
    max_snapshot_kb: int = 512,
):
    """Build sanitized project snapshot while excluding cache/backup/runtime noise."""
    resolved_project = Path(project_dir).expanduser().resolve()
    if not resolved_project.is_dir():
        return build_clean_snapshot(
            project_dir=project_dir,
            snapshots_root=snapshots_root,
            file_specs=file_specs,
            include_diff=include_diff,
            max_snapshot_kb=max_snapshot_kb,
        )

    parsed_specs = parse_file_specs(file_specs)
    excluded_records: List[Dict[str, str]] = []
    excluded_roots: List[Path] = []
    kept_specs: List[str] = []

    if parsed_specs:
        for spec in parsed_specs:
            raw_path = Path(spec)
            resolved = raw_path.resolve() if raw_path.is_absolute() else (resolved_project / raw_path).resolve()
            try:
                rel = resolved.relative_to(resolved_project).as_posix()
            except ValueError:
                kept_specs.append(spec)
                continue
            noise_excl, noise_reason = _is_snapshot_noise_rel_path(rel)
            if noise_excl:
                excluded_records.append({"path": rel, "reason": noise_reason})
                continue
            kept_specs.append(spec)
    else:
        auto_skip_roots: List[Path] = []
        resolved_snaps = Path(snapshots_root).expanduser().resolve()
        for cand_excl in (resolved_snaps, resolved_snaps.parent):
            if cand_excl != resolved_project:
                try:
                    cand_excl.relative_to(resolved_project)
                    auto_skip_roots.append(cand_excl)
                except ValueError:
                    pass

        for dirpath, dirnames, filenames in os.walk(resolved_project, followlinks=False):
            cur_dir = Path(dirpath)
            kept_dirs: List[str] = []
            for d in sorted(dirnames):
                d_path = cur_dir / d
                if d in SNAPSHOT_EXCLUDED_DIRS:
                    excluded_roots.append(d_path)
                    excluded_records.append({
                        "path": d_path.relative_to(resolved_project).as_posix(),
                        "reason": f"excluded_dir:{d}",
                    })
                    continue
                d_resolved = d_path.resolve()
                skip_auto = False
                for sroot in auto_skip_roots:
                    if d_resolved == sroot:
                        skip_auto = True
                        break
                    try:
                        d_resolved.relative_to(sroot)
                        skip_auto = True
                        break
                    except ValueError:
                        pass
                if skip_auto:
                    continue
                kept_dirs.append(d)
            dirnames[:] = kept_dirs
            for fname in sorted(filenames):
                fpath = cur_dir / fname
                rel = fpath.relative_to(resolved_project).as_posix()
                if fpath.is_symlink():
                    excluded_records.append({"path": rel, "reason": "symlink_skipped"})
                    continue
                noise_excl, noise_reason = _is_snapshot_noise_rel_path(rel)
                if noise_excl:
                    excluded_records.append({"path": rel, "reason": noise_reason})
                    continue
                san_excl, san_reason = is_excluded_rel_path(rel)
                if san_excl:
                    excluded_records.append({"path": rel, "reason": san_reason})
                    continue
                kept_specs.append(rel)
        kept_specs.sort()

    empty_marker_used = False
    eff_specs: Sequence[str] = kept_specs
    if not kept_specs:
        # Pass "." so build_clean_snapshot writes an empty-file snapshot without re-walking noise.
        eff_specs = ["."]
        empty_marker_used = True

    res = build_clean_snapshot(
        project_dir=resolved_project,
        snapshots_root=snapshots_root,
        file_specs=eff_specs,
        include_diff=include_diff,
        max_snapshot_kb=max_snapshot_kb,
        exclude_roots=excluded_roots or None,
    )
    if empty_marker_used:
        res.excluded_files = [item for item in res.excluded_files if item.get("path") != "."]
    if excluded_records:
        res.excluded_files.extend(excluded_records)
        if res.meta_path and res.meta_path.is_file():
            try:
                meta = json.loads(res.meta_path.read_text(encoding="utf-8"))
                if isinstance(meta, dict):
                    meta["excluded_files_count"] = len(res.excluded_files)
                    meta["excluded_files"] = res.excluded_files[:200]
                    _atomic_write_text(res.meta_path, json.dumps(meta, indent=2, ensure_ascii=False) + "\n")
            except Exception:
                pass
    return res


def cmd_pack(args: argparse.Namespace) -> Dict[str, Any]:
    root = resolve_bridge_root(args.bridge_root)
    remote = resolve_remote(args.remote)
    sync, sync_skipped_reason = _resolve_effective_sync(args, remote, allow_fallback=True)
    _ensure_local_dirs(root)

    with _bridge_state_lock(root):
        lease_path = root / "00_STATE" / "LEASE.json"
        manifest_path = root / "00_STATE" / "MANIFEST.json"
        if sync:
            _rclone_pull_if_newer(f"{remote}/00_STATE/LEASE.json", lease_path)
            _rclone_pull_if_newer(f"{remote}/00_STATE/MANIFEST.json", manifest_path)

        lease = _read_json(lease_path, default=_default_lease())
        holder = lease.get("holder", "idle")
        if holder != "idle" and not args.force:
            raise BridgeError(
                f"Lease is currently held by '{holder}' for task '{lease.get('task_id')}'. "
                "Run `agy-bridge collect --task-id ...` or `agy-bridge unlock` first (or pass --force)."
            )

        snapshot_res = None
        repo_name: Optional[str] = None
        snapshot_text = ""
        diff_text = ""
        extra_text = ""
        snapshot_bytes = 0
        diff_bytes = 0
        redaction_count = 0

        if args.project:
            snapshot_res = _build_project_snapshot(
                project_dir=Path(args.project),
                snapshots_root=root / "04_SNAPSHOTS",
                file_specs=args.files,
                include_diff=args.diff,
                max_snapshot_kb=args.max_snapshot_kb,
            )
            repo_name = snapshot_res.repo_name
            snapshot_text = snapshot_res.snapshot_text
            diff_text = snapshot_res.diff_text
            snapshot_bytes = snapshot_res.snapshot_bytes
            diff_bytes = snapshot_res.diff_bytes
            redaction_count = snapshot_res.redaction_count
        elif args.files or args.diff:
            raise BridgeError("--files and --diff require --project <repo_dir>")

        extra_context_arg = getattr(args, "extra_context", None)
        if extra_context_arg:
            extra_path = Path(extra_context_arg).expanduser()
            if not extra_path.is_file():
                raise BridgeError(f"Extra context file not found: {extra_path}")
            candidates_to_check = [extra_path.name, extra_path.resolve().name]
            if not extra_path.is_absolute():
                candidates_to_check.append(str(extra_context_arg))
            for candidate_rel in candidates_to_check:
                excluded, reason = is_excluded_rel_path(candidate_rel)
                if excluded:
                    raise BridgeError(
                        f"Extra context file rejected by sanitizer ({reason}): {extra_path}"
                    )
            extra_raw_bytes = extra_path.read_bytes()
            if is_binary_bytes(extra_raw_bytes):
                raise BridgeError(
                    f"Extra context file appears binary and is rejected by sanitizer: {extra_path}"
                )
            raw_extra = extra_raw_bytes.decode("utf-8")
            extra_text, extra_redactions = redact_text(raw_extra)
            redaction_count += extra_redactions

        from_brain_arg = getattr(args, "from_brain", None)
        if from_brain_arg:
            try:
                bh = brain_handoff.build_brain_handoff(
                    from_brain_arg,
                    project_dir=args.project,
                    max_bytes=int(getattr(args, "brain_max_kb", 16) or 16) * 1024,
                    max_turns=int(getattr(args, "brain_turns", 6) or 6),
                )
            except brain_handoff.BrainHandoffError as exc:
                raise BridgeError(f"Brain handoff failed: {exc}") from exc
            extra_text = (extra_text.rstrip() + "\n\n" + bh["handoff_md"]).strip() if extra_text.strip() else bh["handoff_md"]
            redaction_count += int(bh.get("redaction_count") or 0)

        task_id = _validate_task_id(_generate_task_id(args.type))
        redacted_instructions, instr_redactions = redact_text(args.instructions)
        redaction_count += instr_redactions

        synthetic = _effective_synthetic(bool(getattr(args, "synthetic", False)))

        # Preliminary size to compute estimated saved tokens.
        prelim_doc = _build_inbox_document(
            task_id=task_id,
            task_type=args.type,
            title=args.title,
            model=args.model,
            thinking=args.thinking,
            instructions=redacted_instructions,
            estimated_saved_tokens=0,
            repo_name=repo_name,
            snapshot_text=snapshot_text,
            diff_text=diff_text,
            extra_text=extra_text,
            synthetic=synthetic,
        )
        est_saved = _estimate_saved_tokens(
            snapshot_bytes=snapshot_bytes,
            diff_bytes=diff_bytes,
            inbox_bytes=len(prelim_doc.encode("utf-8")),
            task_type=args.type,
            context_text=prelim_doc,
        )
        inbox_doc = _build_inbox_document(
            task_id=task_id,
            task_type=args.type,
            title=args.title,
            model=args.model,
            thinking=args.thinking,
            instructions=redacted_instructions,
            estimated_saved_tokens=est_saved,
            repo_name=repo_name,
            snapshot_text=snapshot_text,
            diff_text=diff_text,
            extra_text=extra_text,
            synthetic=synthetic,
        )

        # Acquire transient agy lock, write inbox + 06_GEM_SLOTS, then hand off lease to gemini.
        now_iso = _utc_now_iso()
        agy_lease = {
            "version": BRIDGE_VERSION,
            "holder": "agy",
            "task_id": task_id,
            "task_type": args.type,
            "model": args.model,
            "thinking": args.thinking,
            "locked_at": now_iso,
            "updated_at": now_iso,
            "forced_override": bool(args.force and holder != "idle"),
            "note": "Packing task into 01_INBOX and 06_GEM_SLOTS",
        }
        _atomic_write_json(lease_path, agy_lease)

        inbox_path = _ensure_within(root / "01_INBOX", root / "01_INBOX" / f"{task_id}.md")
        _atomic_write_text(inbox_path, inbox_doc)

        has_snapshot = bool(snapshot_text.strip())
        has_diff = bool(diff_text.strip())
        has_extra = bool(extra_text.strip())

        gem_slots_dir = root / "06_GEM_SLOTS"
        gem_protocol_path = gem_slots_dir / "01_PROTOCOL.txt"
        protocol_created = not gem_protocol_path.is_file()
        if protocol_created:
            _atomic_write_text(gem_protocol_path, PROTOCOL_MD)

        active_task_slot_text = _build_active_task_slot(
            task_id=task_id,
            task_type=args.type,
            title=args.title,
            model=args.model,
            thinking=args.thinking,
            instructions=redacted_instructions,
            estimated_saved_tokens=est_saved,
            repo_name=repo_name,
            has_snapshot=has_snapshot,
            has_diff=has_diff,
            has_extra=has_extra,
            synthetic=synthetic,
        )
        slot_contents = {
            "02_ACTIVE_TASK.txt": active_task_slot_text if active_task_slot_text.endswith("\n") else active_task_slot_text + "\n",
            "03_CODE_SNAPSHOT.txt": (
                (snapshot_text if snapshot_text.endswith("\n") else snapshot_text + "\n")
                if has_snapshot
                else GEM_IDLE_PLACEHOLDERS["03_CODE_SNAPSHOT.txt"]
            ),
            "04_LATEST_DIFF.txt": (
                (diff_text if diff_text.endswith("\n") else diff_text + "\n")
                if has_diff
                else "(no diff requested)\n"
            ),
            "05_CONTEXT_EXTRA.txt": (
                (extra_text if extra_text.endswith("\n") else extra_text + "\n")
                if has_extra
                else GEM_IDLE_PLACEHOLDERS["05_CONTEXT_EXTRA.txt"]
            ),
        }
        updated_slot_paths: List[Path] = []
        for slot_name in GEM_DYNAMIC_SLOT_FILES:
            slot_path = gem_slots_dir / slot_name
            _atomic_write_text(slot_path, slot_contents[slot_name])
            updated_slot_paths.append(slot_path)

        gemini_lease = dict(agy_lease)
        gemini_lease["holder"] = "gemini"
        gemini_lease["updated_at"] = _utc_now_iso()
        gemini_lease["note"] = "Waiting for Gemini / relay to write 02_OUTBOX/<taskId>.result.md"
        _atomic_write_json(lease_path, gemini_lease)

        if sync:
            for sub in ("00_STATE", "01_INBOX", "04_SNAPSHOTS", "06_GEM_SLOTS"):
                _rclone_mkdir(f"{remote}/{sub}")
            if snapshot_res and snapshot_res.snapshot_dir:
                _rclone_copy_dir(
                    snapshot_res.snapshot_dir,
                    f"{remote}/04_SNAPSHOTS/{snapshot_res.repo_name}",
                )
            _rclone_copyto(str(inbox_path), f"{remote}/01_INBOX/{task_id}.md")
            if protocol_created:
                _rclone_copyto(str(gem_protocol_path), f"{remote}/06_GEM_SLOTS/01_PROTOCOL.txt")
            for slot_path in updated_slot_paths:
                _rclone_copyto(str(slot_path), f"{remote}/06_GEM_SLOTS/{slot_path.name}")
            _rclone_copyto(str(lease_path), f"{remote}/00_STATE/LEASE.json")

        inbox_bytes = len(inbox_doc.encode("utf-8"))
        _record_telemetry_event(
            root,
            event_type="pack",
            task_id=task_id,
            task_type=args.type,
            repo_name=repo_name or "",
            channel="pack",
            web_model=args.model,
            thinking_level=args.thinking,
            raw_input_bytes=inbox_bytes,
            raw_input_tokens_est=_estimate_text_tokens(inbox_doc),
            condensed_result_bytes=0,
            condensed_result_tokens_est=0,
            latency_s=0.0,
            status="ok",
            synthetic=synthetic,
            note=args.title,
            **_extract_correlation_kwargs(args),
        )

        web_gemini_prompt = _build_web_gemini_prompt(
            task_id=task_id,
            title=args.title,
            has_snapshot=has_snapshot,
            has_diff=has_diff,
            has_extra=has_extra,
        )

        pack_out: Dict[str, Any] = {
            "status": "OK",
            "command": "pack",
            "taskId": task_id,
            "type": args.type,
            "title": args.title,
            "model": args.model,
            "thinking": args.thinking,
            "synthetic": synthetic,
            "inbox_path": str(inbox_path),
            "snapshot_dir": str(snapshot_res.snapshot_dir) if snapshot_res and snapshot_res.snapshot_dir else None,
            "included_files": len(snapshot_res.included_files) if snapshot_res else 0,
            "excluded_files": len(snapshot_res.excluded_files) if snapshot_res else 0,
            "extra_context_bytes": len(extra_text.encode("utf-8")) if has_extra else 0,
            "redaction_count": redaction_count,
            "estimated_saved_tokens": est_saved,
            "synced": sync,
            "gem_slots_updated": [str(p) for p in updated_slot_paths],
            "web_gemini_prompt": web_gemini_prompt,
            "lease": gemini_lease,
            "next_steps": [
                f"agy-bridge relay --task-id {task_id} --mode auto",
                f"agy-bridge pull-doc --task-id {task_id} --latest --collect",
                f"agy-bridge submit --task-id {task_id} --clipboard",
                f"agy-bridge collect --task-id {task_id}",
            ],
        }
        if sync_skipped_reason:
            pack_out["sync_skipped_reason"] = sync_skipped_reason
        return pack_out


def select_auto_mode(
    *,
    cdp_url: str = DEFAULT_CDP_URL,
    llm_url: str = DEFAULT_LLM_URL,
    prompt_chars: int = 0,
    reuse_existing: bool = False,
    no_launch: bool = False,
    has_attach: bool = False,
    active_port_file: Optional[Path] = None,
) -> Tuple[str, str]:
    """Select --mode auto channel with existing-Chrome-first priority and strict --no-launch."""
    if hasattr(web_relay, "is_browser_harness_available") and web_relay.is_browser_harness_available():
        return "browser-harness", "browser_harness_available"
    if _playwright_available() and _probe_cdp_reachable(cdp_url, active_port_file=active_port_file):
        return "cdp", "cdp_reachable"
    if reuse_existing or no_launch:
        detail = ""
        if hasattr(web_relay, "get_browser_harness_status"):
            try:
                st = web_relay.get_browser_harness_status(require_existing_daemon=False)
                if isinstance(st, dict) and st.get("detail"):
                    detail = f" ({st['detail']})"
            except Exception:
                pass
        raise BridgeError(
            "No reusable existing Chrome connection is available"
            f"{detail}. Run `agy-bridge browser connect --wait-allow 60` "
            "to authorize your existing Chrome instance; refusing to launch a new browser "
            "because --reuse-existing / --no-launch is active."
        )
    if hasattr(web_relay, "is_ego_browser_available") and web_relay.is_ego_browser_available():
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
        rest = "".join(lines[1:]).lstrip("\r\n")
        return f"{lines[0].rstrip()}\n\n{note}{rest}"
    return f"{note}{result_md}"


def cmd_relay(args: argparse.Namespace) -> Dict[str, Any]:
    policy_no_launch = _effective_no_launch_from_policy()
    reuse_existing = bool(
        getattr(args, "reuse_existing", False)
        or getattr(args, "attach_existing", False)
        or policy_no_launch
    )
    no_launch = bool(getattr(args, "no_launch", False) or reuse_existing or policy_no_launch)
    if args.mode == "ego-browser" and (no_launch or reuse_existing):
        raise BridgeError(
            "Argument conflict: --mode ego-browser cannot be combined with --no-launch or --reuse-existing"
            + (" (browser_policy='existing-only' is active)" if policy_no_launch else "")
        )

    wait_allow_seconds = _validate_bounded_float(
        getattr(args, "wait_allow", DEFAULT_WAIT_ALLOW_SECONDS),
        "--wait-allow",
        MIN_WAIT_ALLOW_SECONDS,
        MAX_WAIT_ALLOW_SECONDS,
    )
    upload_timeout = _validate_bounded_float(
        getattr(args, "upload_timeout", DEFAULT_UPLOAD_TIMEOUT_SECONDS),
        "--upload-timeout",
        MIN_UPLOAD_TIMEOUT_SECONDS,
        MAX_UPLOAD_TIMEOUT_SECONDS,
    )
    active_port_raw = getattr(args, "devtools_active_port_file", None)
    active_port_file = Path(active_port_raw).expanduser() if active_port_raw else None
    debug_upload = bool(getattr(args, "debug_upload", False))
    inline_fallback = bool(getattr(args, "inline_small_attachment_fallback", False))

    root = resolve_bridge_root(args.bridge_root)
    remote = resolve_remote(args.remote)
    sync, sync_skipped_reason = _resolve_effective_sync(args, remote, allow_fallback=True)
    _ensure_local_dirs(root)

    task_id = _validate_task_id(args.task_id)
    inbox_path = _ensure_within(root / "01_INBOX", root / "01_INBOX" / f"{task_id}.md")
    if not inbox_path.is_file() and sync:
        _rclone_pull_if_newer(f"{remote}/01_INBOX/{task_id}.md", inbox_path)
    if not inbox_path.is_file():
        raise BridgeError(f"Inbox task not found: {inbox_path}")

    prompt_text = inbox_path.read_text(encoding="utf-8")
    inbox_meta = _parse_inbox_meta(prompt_text)
    target_model = getattr(args, "model", None) or inbox_meta.get("model") or "4 Neon"
    target_thinking = getattr(args, "thinking", None) or inbox_meta.get("thinking") or "High"
    gem_url = getattr(args, "gem_url", None)
    is_synthetic = _effective_synthetic(
        bool(getattr(args, "synthetic", False) or inbox_meta.get("synthetic", False))
    )
    extra_attachments = _parse_extra_attachments(getattr(args, "attach", None))
    prompt_chars = len(prompt_text)
    raw_bytes = len(prompt_text.encode("utf-8"))
    raw_tokens_est = _estimate_text_tokens(prompt_text)

    selected_mode = args.mode
    auto_reason = ""
    if selected_mode == "auto":
        selected_mode, auto_reason = select_auto_mode(
            cdp_url=args.cdp_url,
            llm_url=args.llm_url,
            prompt_chars=prompt_chars,
            reuse_existing=reuse_existing,
            no_launch=no_launch,
            has_attach=bool(extra_attachments),
            active_port_file=active_port_file,
        )

    outbox_path = _ensure_within(root / "02_OUTBOX", root / "02_OUTBOX" / f"{task_id}.result.md")
    if selected_mode == "bundle":
        copied, clip_tool = _try_copy_clipboard(prompt_text)
        quick_prompt = _build_drive_quick_prompt(task_id, inbox_meta)
        _record_telemetry_event(
            root,
            event_type="relay",
            task_id=task_id,
            task_type=str(inbox_meta.get("task_type") or ""),
            repo_name=str(inbox_meta.get("repo") or ""),
            channel="bundle",
            web_model=str(target_model),
            thinking_level=str(target_thinking),
            raw_input_bytes=raw_bytes,
            raw_input_tokens_est=raw_tokens_est,
            condensed_result_bytes=0,
            condensed_result_tokens_est=0,
            latency_s=0.0,
            status="bundle",
            synthetic=is_synthetic,
            note=auto_reason or "explicit_bundle",
        )
        sync_flag = "" if sync else " --no-sync"
        bundle_out: Dict[str, Any] = {
            "status": "OK",
            "command": "relay",
            "mode": "bundle",
            "taskId": task_id,
            "inbox_path": str(inbox_path),
            "clipboard_copied": copied,
            "clipboard_tool": clip_tool,
            "prompt_chars": prompt_chars,
            "max_local_llm_prompt_chars": MAX_LOCAL_LLM_PROMPT_CHARS,
            "auto_reason": auto_reason or "explicit_bundle",
            "synthetic": is_synthetic,
            "synced": sync,
            "drive_quick_prompt": quick_prompt,
            "bundle_text": prompt_text,
            "next_step": f"Paste into gemini.google.com/app (or use drive_quick_prompt), then run: agy-bridge submit{sync_flag} --task-id {task_id} --file -",
        }
        if sync_skipped_reason:
            bundle_out["sync_skipped_reason"] = sync_skipped_reason
        return bundle_out

    transport = str(getattr(args, "transport", "compat") or "compat")
    writeback_mode = str(getattr(args, "writeback", "dom") or "dom")
    project_arg = getattr(args, "project", None) or inbox_meta.get("repo_path")
    allow_dirty = bool(getattr(args, "allow_dirty", False))
    sync_repo = getattr(args, "sync_repo", None)
    use_warm = bool(getattr(args, "warm_pool", False))
    cold = bool(getattr(args, "cold", False))
    strict_warm = bool(getattr(args, "strict_warm_pool", False))

    started_at = time.monotonic()
    cdp_meta: Dict[str, Any] = {}
    attachment_mode = "none"
    bundle_tmp_ctx: Optional[tempfile.TemporaryDirectory[str]] = None
    try:
        if selected_mode in ("browser-harness", "ego-browser", "cdp"):
            bundle_tmp_ctx = tempfile.TemporaryDirectory(prefix="agy_relay_bundle_")
            prep = _prepare_browser_relay_payload(
                root=root,
                task_id=task_id,
                prompt_text=prompt_text,
                inbox_meta=inbox_meta,
                extra_attachments=extra_attachments,
                transport=transport,
                project_dir=project_arg,
                writeback_mode=writeback_mode,
                sync_repo=sync_repo,
                allow_dirty=allow_dirty,
                bundle_tmp_dir=Path(bundle_tmp_ctx.name),
            )
            snapshot_path = prep["snapshot_path"]
            eff_extras = prep["extra_attachments"]
            task_text = prep["task_text"]
            attachment_mode = prep["attachment_mode"]
        else:
            snapshot_path = None
            eff_extras = extra_attachments
            task_text = prompt_text

        if selected_mode == "local-llm":
            if extra_attachments:
                raise BridgeError("--mode local-llm does not support --attach")
            result_md = _relay_via_local_llm(
                task_id=task_id,
                prompt_text=prompt_text,
                llm_url=args.llm_url,
                llm_model=args.llm_model,
                timeout=args.timeout,
            )
            latency_s = round(max(0.0, time.monotonic() - started_at), 3)
            used_model = args.llm_model
        elif selected_mode == "browser-harness":
            harness_url = gem_url or os.environ.get("AGY_BRIDGE_GEMINI_URL", "").strip() or DEFAULT_GEMINI_APP_URL
            harness_tool_mode = str(getattr(args, "tool_mode", "") or "")
            harness_assets_out_dir = (
                _ensure_within(root / "02_OUTBOX", root / "02_OUTBOX" / f"{task_id}_assets")
                if harness_tool_mode
                else None
            )
            try:
                result_md, cdp_meta = _relay_via_browser_harness(
                    task_id=task_id,
                    task_text=task_text,
                    snapshot_path=snapshot_path,
                    gemini_url=harness_url,
                    model=str(target_model),
                    thinking=str(target_thinking),
                    timeout=args.timeout,
                    extra_attachments=eff_extras,
                    wait_allow_seconds=wait_allow_seconds,
                    upload_timeout=upload_timeout,
                    debug_upload=debug_upload,
                    bridge_root=root,
                    tool_mode=harness_tool_mode,
                    assets_out_dir=harness_assets_out_dir,
                )
            except BridgeUploadError:
                raw_atts = ([snapshot_path] if snapshot_path is not None else []) + list(eff_extras)
                if not inline_fallback or not raw_atts:
                    raise
                inline_block, safe_name = build_inline_attachment_fallback(raw_atts)
                result_md, cdp_meta = _relay_via_browser_harness(
                    task_id=task_id,
                    task_text=task_text + inline_block,
                    snapshot_path=None,
                    gemini_url=harness_url,
                    model=str(target_model),
                    thinking=str(target_thinking),
                    timeout=args.timeout,
                    extra_attachments=(),
                    wait_allow_seconds=wait_allow_seconds,
                    upload_timeout=upload_timeout,
                    debug_upload=debug_upload,
                    bridge_root=root,
                    tool_mode=harness_tool_mode,
                    assets_out_dir=harness_assets_out_dir,
                )
                attachment_mode = "inline_fallback"
                result_md = _annotate_inline_fallback_md(result_md, safe_name)
            latency_s = float(cdp_meta.get("latency_s") or round(max(0.0, time.monotonic() - started_at), 3))
            used_model = str(cdp_meta.get("selected_model") or target_model)
        elif selected_mode == "ego-browser":
            ego_url = gem_url or os.environ.get("AGY_BRIDGE_GEMINI_URL", "").strip() or web_relay.DEFAULT_GEMINI_URL
            assets_out_dir = _ensure_within(root / "02_OUTBOX", root / "02_OUTBOX" / f"{task_id}_assets")
            result_md, cdp_meta = _relay_via_ego_browser(
                task_id=task_id,
                task_text=task_text,
                snapshot_path=snapshot_path,
                extra_attachments=eff_extras,
                assets_out_dir=assets_out_dir,
                gemini_url=ego_url,
                model=str(target_model),
                thinking=str(target_thinking),
                timeout=args.timeout,
                tool_mode=str(getattr(args, "tool_mode", "") or ""),
                use_warm_pool=use_warm,
                cold=cold,
                strict_warm_pool=strict_warm,
            )
            latency_s = float(cdp_meta.get("latency_s") or round(max(0.0, time.monotonic() - started_at), 3))
            used_model = str(cdp_meta.get("selected_model") or target_model)
        elif selected_mode == "cdp":
            cdp_gem_url = gem_url or os.environ.get("AGY_BRIDGE_GEMINI_URL", "").strip() or None
            all_atts = ([snapshot_path] if snapshot_path is not None else []) + list(eff_extras)
            try:
                result_md, cdp_meta = _relay_via_cdp(
                    task_id=task_id,
                    prompt_text=task_text,
                    cdp_url=args.cdp_url,
                    timeout=args.timeout,
                    model=str(target_model),
                    thinking=str(target_thinking),
                    gem_url=cdp_gem_url,
                    attachments=all_atts,
                    wait_allow_seconds=wait_allow_seconds,
                    upload_timeout=upload_timeout,
                    debug_upload=debug_upload,
                    active_port_file=active_port_file,
                )
            except BridgeUploadError:
                if not inline_fallback or not all_atts:
                    raise
                inline_block, safe_name = build_inline_attachment_fallback(all_atts)
                result_md, cdp_meta = _relay_via_cdp(
                    task_id=task_id,
                    prompt_text=task_text + inline_block,
                    cdp_url=args.cdp_url,
                    timeout=args.timeout,
                    model=str(target_model),
                    thinking=str(target_thinking),
                    gem_url=cdp_gem_url,
                    attachments=(),
                    wait_allow_seconds=wait_allow_seconds,
                    upload_timeout=upload_timeout,
                    debug_upload=debug_upload,
                    active_port_file=active_port_file,
                )
                attachment_mode = "inline_fallback"
                result_md = _annotate_inline_fallback_md(result_md, safe_name)
            latency_s = float(cdp_meta.get("latency_s") or round(max(0.0, time.monotonic() - started_at), 3))
            used_model = str(cdp_meta.get("selected_model") or target_model)
        else:
            raise BridgeError(f"Unsupported relay mode: {selected_mode}")
    except (BridgeTimeoutError, web_relay.WebRelayTimeoutError) as exc:
        _re_raise_with_partial_saved(root, task_id, exc)
    finally:
        if bundle_tmp_ctx is not None:
            try:
                bundle_tmp_ctx.cleanup()
            except Exception:
                pass

    _atomic_write_text(outbox_path, result_md)
    if sync:
        _rclone_mkdir(f"{remote}/02_OUTBOX")
        _rclone_copyto(str(outbox_path), f"{remote}/02_OUTBOX/{task_id}.result.md")

    res_bytes = len(result_md.encode("utf-8"))
    slot_telemetry = _extract_slot_telemetry(cdp_meta)
    _record_telemetry_event(
        root,
        event_type="relay",
        task_id=task_id,
        task_type=str(inbox_meta.get("task_type") or ""),
        repo_name=str(inbox_meta.get("repo") or ""),
        channel=selected_mode,
        web_model=used_model,
        thinking_level=str(target_thinking),
        raw_input_bytes=raw_bytes,
        raw_input_tokens_est=raw_tokens_est,
        condensed_result_bytes=res_bytes,
        condensed_result_tokens_est=_estimate_text_tokens(result_md),
        latency_s=latency_s,
        status="ok",
        synthetic=is_synthetic,
        note=f"fallback_used={cdp_meta.get('fallback_used', False)}" if cdp_meta else "",
        **slot_telemetry,
    )

    payload: Dict[str, Any] = {
        "status": "OK",
        "command": "relay",
        "mode": selected_mode,
        "taskId": task_id,
        "outbox_path": str(outbox_path),
        "bytes": res_bytes,
        "sha256": hashlib.sha256(result_md.encode("utf-8")).hexdigest(),
        "latency_s": latency_s,
        "selected_model": used_model,
        "attachment_mode": str(cdp_meta.get("attachment_mode") or attachment_mode) if cdp_meta else attachment_mode,
        "synthetic": is_synthetic,
        "synced": sync,
        "next_step": f"agy-bridge collect --task-id {task_id}",
    }
    if selected_mode in ("browser-harness", "cdp", "ego-browser"):
        default_reused = selected_mode in ("browser-harness", "cdp")
        payload["browser_reused"] = bool(cdp_meta.get("browser_reused", default_reused)) if cdp_meta else default_reused
    if cdp_meta:
        payload["fallback_used"] = bool(cdp_meta.get("fallback_used", False))
        if cdp_meta.get("gemini_account_prefix") is not None:
            payload["gemini_account_prefix"] = str(cdp_meta["gemini_account_prefix"])
        if "owned_tab_closed" in cdp_meta:
            payload["owned_tab_closed"] = bool(cdp_meta["owned_tab_closed"])
        if cdp_meta.get("saved_assets"):
            payload["saved_assets"] = list(cdp_meta["saved_assets"])
        if cdp_meta.get("chat_url"):
            payload["chat_url"] = str(cdp_meta["chat_url"])
        if cdp_meta.get("timing_ms"):
            payload["timing_ms"] = cdp_meta["timing_ms"]
        if "warm_pool" in cdp_meta:
            payload["warm_pool"] = bool(cdp_meta["warm_pool"])
        if "spa_reset_used" in cdp_meta:
            payload["spa_reset_used"] = bool(cdp_meta["spa_reset_used"])
        if "model_skipped" in cdp_meta:
            payload["model_skipped"] = bool(cdp_meta["model_skipped"])
        if cdp_meta.get("tab_id"):
            payload["tab_id"] = str(cdp_meta["tab_id"])
        payload.update(slot_telemetry)
        if debug_upload and cdp_meta.get("upload_diagnostics"):
            payload["upload_diagnostics"] = cdp_meta["upload_diagnostics"]
    if sync_skipped_reason:
        payload["sync_skipped_reason"] = sync_skipped_reason
    return payload


def cmd_submit(args: argparse.Namespace) -> Dict[str, Any]:
    root = resolve_bridge_root(args.bridge_root)
    remote = resolve_remote(args.remote)
    sync, sync_skipped_reason = _resolve_effective_sync(args, remote, allow_fallback=True)
    _ensure_local_dirs(root)

    task_id = _validate_task_id(args.task_id)
    use_clipboard = bool(getattr(args, "clipboard", False))
    file_arg = getattr(args, "file", None)
    if use_clipboard and file_arg:
        raise BridgeError("Specify either --file or --clipboard, not both")
    if not use_clipboard and not file_arg:
        raise BridgeError("Either --file or --clipboard is required")

    clipboard_tool: Optional[str] = None
    if use_clipboard:
        content, clipboard_tool = _read_clipboard()
        channel = "clipboard"
        source = "clipboard"
    elif file_arg == "-":
        content = sys.stdin.read()
        channel = "manual"
        source = "stdin"
    else:
        src_path = Path(file_arg)
        if not src_path.is_file():
            raise BridgeError(f"Submit source file not found: {src_path}")
        content = src_path.read_text(encoding="utf-8")
        channel = "manual"
        source = "file"

    if not content.strip():
        raise BridgeError("Submitted result content is empty")

    inbox_path = _ensure_within(root / "01_INBOX", root / "01_INBOX" / f"{task_id}.md")
    inbox_meta: Dict[str, Any] = {}
    if inbox_path.is_file():
        inbox_meta = _parse_inbox_meta(inbox_path.read_text(encoding="utf-8"))
    is_synthetic = _effective_synthetic(
        bool(getattr(args, "synthetic", False) or inbox_meta.get("synthetic", False))
    )

    outbox_path = _ensure_within(root / "02_OUTBOX", root / "02_OUTBOX" / f"{task_id}.result.md")
    normalized = content if content.endswith("\n") else content + "\n"
    _atomic_write_text(outbox_path, normalized)

    if sync:
        _rclone_mkdir(f"{remote}/02_OUTBOX")
        _rclone_copyto(str(outbox_path), f"{remote}/02_OUTBOX/{task_id}.result.md")

    encoded = normalized.encode("utf-8")
    _record_telemetry_event(
        root,
        event_type="submit",
        task_id=task_id,
        task_type=str(inbox_meta.get("task_type") or ""),
        repo_name=str(inbox_meta.get("repo") or ""),
        channel=channel,
        web_model=str(inbox_meta.get("model") or ""),
        thinking_level=str(inbox_meta.get("thinking") or ""),
        raw_input_bytes=0,
        raw_input_tokens_est=0,
        condensed_result_bytes=len(encoded),
        condensed_result_tokens_est=_estimate_text_tokens(normalized),
        latency_s=0.0,
        status="ok",
        synthetic=is_synthetic,
    )

    payload: Dict[str, Any] = {
        "status": "OK",
        "command": "submit",
        "taskId": task_id,
        "source": source,
        "outbox_path": str(outbox_path),
        "bytes": len(encoded),
        "sha256": hashlib.sha256(encoded).hexdigest(),
        "synthetic": is_synthetic,
        "synced": sync,
        "next_step": f"agy-bridge collect --task-id {task_id}",
    }
    if clipboard_tool:
        payload["clipboard_tool"] = clipboard_tool
    if sync_skipped_reason:
        payload["sync_skipped_reason"] = sync_skipped_reason
    return payload


def _select_pull_doc_candidate(
    candidates: List[Dict[str, Any]],
    *,
    task_id: str,
    doc_name: Optional[str],
    latest: bool,
) -> Dict[str, Any]:
    if not candidates:
        raise BridgeError("No Markdown-exportable Google Docs found in search roots")

    def _sort_key(item: Dict[str, Any]) -> Tuple[float, int]:
        return (float(item.get("timestamp") or 0.0), -int(item.get("_root_idx", 0)))

    if doc_name:
        needle = doc_name.lower()
        both = [c for c in candidates if task_id in c["name"] and needle in c["name"].lower()]
        if both:
            return max(both, key=_sort_key)
        by_doc = [c for c in candidates if needle in c["name"].lower()]
        if by_doc:
            return max(by_doc, key=_sort_key)
        raise BridgeError(f"No Google Doc matching --doc-name '{doc_name}' found")

    by_task = [c for c in candidates if task_id in c["name"]]
    if by_task:
        return max(by_task, key=_sort_key)

    if latest:
        return max(candidates, key=_sort_key)

    raise BridgeError(
        f"No Google Doc matching task_id '{task_id}' found; pass --doc-name <substring> or --latest"
    )


def cmd_pull_doc(args: argparse.Namespace) -> Dict[str, Any]:
    root = resolve_bridge_root(args.bridge_root)
    remote = resolve_remote(args.remote)
    sync, _ = _resolve_effective_sync(args, remote, allow_fallback=False)
    _ensure_local_dirs(root)

    task_id = _validate_task_id(args.task_id)
    doc_name = getattr(args, "doc_name", None)
    latest = bool(getattr(args, "latest", False))
    search_root_arg = getattr(args, "search_root", None)
    do_collect = bool(getattr(args, "collect", False))
    allow_unmatched = bool(getattr(args, "allow_unmatched_header", False))

    if search_root_arg:
        cleaned = search_root_arg.strip()
        if not cleaned.endswith(":"):
            cleaned = cleaned.rstrip("/")
        _guard_rclone_arg(cleaned, "search-root")
        search_roots = [cleaned]
    else:
        outbox_remote = f"{remote}/02_OUTBOX"
        drive_root = _remote_drive_root(remote)
        search_roots = [outbox_remote]
        if drive_root and drive_root != outbox_remote:
            search_roots.append(drive_root)

    candidates: List[Dict[str, Any]] = []
    for root_idx, target in enumerate(search_roots):
        is_outbox_root = target.rstrip("/").endswith("/02_OUTBOX")
        for item in _rclone_lsf_docs(target):
            # Ignore already-normalized bridge outbox artifacts when scanning 02_OUTBOX.
            if is_outbox_root and item["name"].endswith(".result.md"):
                continue
            enriched = dict(item)
            enriched["_root_idx"] = root_idx
            candidates.append(enriched)

    selected = _select_pull_doc_candidate(
        candidates,
        task_id=task_id,
        doc_name=doc_name,
        latest=latest,
    )

    outbox_dir = root / "02_OUTBOX"
    outbox_dir.mkdir(parents=True, exist_ok=True)
    outbox_path = _ensure_within(outbox_dir, outbox_dir / f"{task_id}.result.md")
    tmp_path = _ensure_within(
        outbox_dir,
        outbox_dir / f".{task_id}.{os.getpid()}.{uuid.uuid4().hex[:6]}.pull_doc.tmp",
    )
    try:
        _guard_rclone_arg(selected["remote_path"], "source_doc")
        _guard_rclone_arg(str(tmp_path), "tmp_path")
        proc = _run_rclone([
            "copyto",
            selected["remote_path"],
            str(tmp_path),
            "--drive-export-formats",
            "md",
        ])
        if proc.returncode != 0:
            raise BridgeError(f"rclone copyto {selected['remote_path']} failed: {proc.stderr.strip()}")
        if not tmp_path.is_file():
            raise BridgeError(f"rclone copyto produced no file for {selected['remote_path']}")
        raw_content = tmp_path.read_text(encoding="utf-8", errors="replace")
        if not raw_content.strip():
            raise BridgeError(f"Pulled Google Doc '{selected['name']}' is empty")
        if not allow_unmatched:
            normalized_for_header = raw_content.replace("\\_", "_")
            header_re = re.compile(
                rf"(?i)#\s*result\s*:\s*{re.escape(task_id)}(?![A-Za-z0-9_.-])"
            )
            if not header_re.search(normalized_for_header):
                raise BridgeError(
                    f"Pulled Google Doc '{selected['name']}' is missing '# Result: {task_id}' header "
                    "(pass --allow-unmatched-header to override)."
                )
        normalized = raw_content if raw_content.endswith("\n") else raw_content + "\n"
        _atomic_write_text(outbox_path, normalized)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass

    if sync:
        _rclone_mkdir(f"{remote}/02_OUTBOX")
        _rclone_copyto(str(outbox_path), f"{remote}/02_OUTBOX/{task_id}.result.md")

    inbox_path = _ensure_within(root / "01_INBOX", root / "01_INBOX" / f"{task_id}.md")
    inbox_meta: Dict[str, Any] = {}
    if inbox_path.is_file():
        inbox_meta = _parse_inbox_meta(inbox_path.read_text(encoding="utf-8"))
    is_synthetic = _effective_synthetic(
        bool(getattr(args, "synthetic", False) or inbox_meta.get("synthetic", False))
    )

    encoded = normalized.encode("utf-8")
    _record_telemetry_event(
        root,
        event_type="submit",
        task_id=task_id,
        task_type=str(inbox_meta.get("task_type") or ""),
        repo_name=str(inbox_meta.get("repo") or ""),
        channel="web-gemini-export-doc",
        web_model=str(inbox_meta.get("model") or ""),
        thinking_level=str(inbox_meta.get("thinking") or ""),
        raw_input_bytes=0,
        raw_input_tokens_est=0,
        condensed_result_bytes=len(encoded),
        condensed_result_tokens_est=_estimate_text_tokens(normalized),
        latency_s=0.0,
        status="ok",
        synthetic=is_synthetic,
        note=selected["name"],
    )

    payload: Dict[str, Any] = {
        "status": "OK",
        "command": "pull-doc",
        "taskId": task_id,
        "source_doc": selected["remote_path"],
        "doc_name": selected["name"],
        "mod_time": selected["mod_time"],
        "search_root": selected["search_root"],
        "outbox_path": str(outbox_path),
        "bytes": len(encoded),
        "sha256": hashlib.sha256(encoded).hexdigest(),
        "channel": "web-gemini-export-doc",
        "synthetic": is_synthetic,
        "synced": sync,
        "collected": False,
        "next_step": f"agy-bridge collect --task-id {task_id}",
    }

    if do_collect:
        collect_res = _collect_task(
            root=root,
            remote=remote,
            sync=sync,
            task_id=task_id,
            min_chars=1,
            synthetic=is_synthetic,
            default_channel="web-gemini-export-doc",
        )
        payload["collected"] = True
        payload["collect_result"] = collect_res
        payload["archive_dir"] = collect_res["archive_dir"]
        payload["result_path"] = collect_res["result_path"]
        payload["lease"] = collect_res["lease"]
        payload.pop("next_step", None)

    return payload


def _detect_result_channel_meta(result_text: str, default_channel: str) -> Tuple[str, str, float]:
    channel = default_channel
    model = ""
    latency_s = 0.0
    m_chan = re.search(r"^-\s+\*\*Channel\*\*:\s+`([^`]+)`", result_text, re.MULTILINE)
    if m_chan:
        channel = m_chan.group(1).strip()
    m_model = re.search(r"^-\s+\*\*Model\*\*:\s+`([^`]+)`", result_text, re.MULTILINE)
    if m_model:
        model = m_model.group(1).strip()
    m_lat = re.search(r"^-\s+\*\*Latency\*\*:\s+`([0-9.]+)s`", result_text, re.MULTILINE)
    if m_lat:
        try:
            latency_s = float(m_lat.group(1))
        except ValueError:
            latency_s = 0.0
    return channel, model, latency_s


def _collect_task(
    root: Path,
    remote: str,
    sync: bool,
    task_id: str,
    *,
    min_chars: int = 1,
    synthetic: bool = False,
    default_channel: str = "manual",
    trigger_id: Optional[str] = None,
    decision_id: Optional[str] = None,
    session_hash: Optional[str] = None,
    offload_id: Optional[str] = None,
    attempt_id: Optional[str] = None,
) -> Dict[str, Any]:
    task_id = _validate_task_id(task_id)
    with _bridge_state_lock(root):
        inbox_path = _ensure_within(root / "01_INBOX", root / "01_INBOX" / f"{task_id}.md")
        outbox_path = _ensure_within(root / "02_OUTBOX", root / "02_OUTBOX" / f"{task_id}.result.md")
        lease_path = root / "00_STATE" / "LEASE.json"
        manifest_path = root / "00_STATE" / "MANIFEST.json"

        if sync:
            _rclone_pull_if_newer(f"{remote}/02_OUTBOX/{task_id}.result.md", outbox_path)
            _rclone_pull_if_newer(f"{remote}/01_INBOX/{task_id}.md", inbox_path)
            _rclone_pull_if_newer(f"{remote}/00_STATE/MANIFEST.json", manifest_path)
            _rclone_pull_if_newer(f"{remote}/00_STATE/LEASE.json", lease_path)

        if not outbox_path.is_file():
            raise BridgeError(f"Outbox result not found: {outbox_path}")
        result_text = outbox_path.read_text(encoding="utf-8")
        if len(result_text.strip()) < max(1, int(min_chars)):
            raise BridgeError(
                f"Outbox result {outbox_path} is too short ({len(result_text.strip())} chars < {min_chars})"
            )

        inbox_meta: Dict[str, Any] = {}
        inbox_text = ""
        if inbox_path.is_file():
            inbox_text = inbox_path.read_text(encoding="utf-8")
            inbox_meta = _parse_inbox_meta(inbox_text)

        is_synthetic = _effective_synthetic(bool(synthetic or inbox_meta.get("synthetic", False)))

        archive_dir = _ensure_within(root / "03_ARCHIVE", root / "03_ARCHIVE" / task_id)
        archive_dir.mkdir(parents=True, exist_ok=True)
        archived_result = _ensure_within(archive_dir, archive_dir / f"{task_id}.result.md")
        _atomic_write_text(archived_result, result_text)
        if inbox_path.is_file():
            archived_inbox = _ensure_within(archive_dir, archive_dir / f"{task_id}.md")
            _atomic_write_text(archived_inbox, inbox_text)
            inbox_path.unlink()
        outbox_path.unlink()

        outbox_assets_dir = _ensure_within(root / "02_OUTBOX", root / "02_OUTBOX" / f"{task_id}_assets")
        if outbox_assets_dir.is_dir():
            archived_assets_dir = _ensure_within(archive_dir, archive_dir / "assets")
            archived_assets_dir.mkdir(parents=True, exist_ok=True)
            for asset_file in sorted(outbox_assets_dir.iterdir()):
                if asset_file.is_file():
                    shutil.copy2(asset_file, archived_assets_dir / asset_file.name)
            shutil.rmtree(outbox_assets_dir, ignore_errors=True)

        result_bytes = result_text.encode("utf-8")
        result_sha256 = hashlib.sha256(result_bytes).hexdigest()
        est_saved = int(inbox_meta.get("estimated_saved_tokens") or 4000)

        manifest = _read_json(manifest_path, default=_default_manifest())
        tasks: List[Dict[str, Any]] = list(manifest.get("tasks") or [])
        existing_idx = next((i for i, item in enumerate(tasks) if item.get("task_id") == task_id), None)
        entry = {
            "task_id": task_id,
            "task_type": inbox_meta.get("task_type", "unknown"),
            "title": inbox_meta.get("title", task_id),
            "model": inbox_meta.get("model"),
            "thinking": inbox_meta.get("thinking"),
            "repo": inbox_meta.get("repo"),
            "status": "completed",
            "synthetic": is_synthetic,
            "estimated_saved_tokens": est_saved,
            "result_bytes": len(result_bytes),
            "result_sha256": result_sha256,
            "packed_at": inbox_meta.get("packed_at"),
            "collected_at": _utc_now_iso(),
        }
        if existing_idx is not None:
            tasks[existing_idx] = entry
        else:
            tasks.append(entry)

        cumulative_saved = sum(int(t.get("estimated_saved_tokens") or 0) for t in tasks)
        manifest["version"] = BRIDGE_VERSION
        manifest["updated_at"] = _utc_now_iso()
        manifest["total_tasks"] = len(tasks)
        manifest["completed_tasks"] = sum(1 for t in tasks if t.get("status") == "completed")
        manifest["cumulative_estimated_saved_tokens"] = cumulative_saved
        manifest["tasks"] = tasks
        _atomic_write_json(manifest_path, manifest)

        lease = _read_json(lease_path, default=_default_lease())
        lease_released = lease.get("task_id") == task_id
        if lease_released:
            idle_lease = _default_lease()
            idle_lease["last_task_id"] = task_id
            _atomic_write_json(lease_path, idle_lease)
            lease = idle_lease
            _reset_dynamic_gem_slots(root, remote, sync=False)

        if sync:
            _rclone_mkdir(f"{remote}/03_ARCHIVE/{task_id}")
            _rclone_copy_dir(archive_dir, f"{remote}/03_ARCHIVE/{task_id}")
            _rclone_copyto(str(manifest_path), f"{remote}/00_STATE/MANIFEST.json")
            if lease_released:
                _rclone_copyto(str(lease_path), f"{remote}/00_STATE/LEASE.json")
                _rclone_mkdir(f"{remote}/06_GEM_SLOTS")
                for slot_name in GEM_DYNAMIC_SLOT_FILES:
                    _rclone_copyto(
                        str(root / "06_GEM_SLOTS" / slot_name),
                        f"{remote}/06_GEM_SLOTS/{slot_name}",
                    )
            _rclone_delete_if_exists(f"{remote}/01_INBOX/{task_id}.md")
            _rclone_delete_if_exists(f"{remote}/02_OUTBOX/{task_id}.result.md")

        detected_channel, detected_model, detected_latency = _detect_result_channel_meta(
            result_text, default_channel
        )
        raw_input_bytes = len(inbox_text.encode("utf-8")) if inbox_text else 0
        raw_input_tokens = _estimate_text_tokens(inbox_text) if inbox_text else max(0, est_saved // 4)
        _record_telemetry_event(
            root,
            event_type="collect",
            task_id=task_id,
            task_type=str(inbox_meta.get("task_type") or ""),
            repo_name=str(inbox_meta.get("repo") or ""),
            channel=detected_channel,
            web_model=detected_model or str(inbox_meta.get("model") or ""),
            thinking_level=str(inbox_meta.get("thinking") or ""),
            raw_input_bytes=raw_input_bytes,
            raw_input_tokens_est=raw_input_tokens,
            condensed_result_bytes=len(result_bytes),
            condensed_result_tokens_est=_estimate_text_tokens(result_text),
            latency_s=detected_latency,
            status="ok",
            synthetic=is_synthetic,
            trigger_id=trigger_id,
            decision_id=decision_id,
            session_hash=session_hash,
            offload_id=offload_id,
            attempt_id=attempt_id,
        )

        return {
            "status": "OK",
            "command": "collect",
            "taskId": task_id,
            "archive_dir": str(archive_dir),
            "result_path": str(archived_result),
            "result_bytes": len(result_bytes),
            "result_sha256": result_sha256,
            "estimated_saved_tokens": est_saved,
            "cumulative_estimated_saved_tokens": cumulative_saved,
            "synthetic": is_synthetic,
            "synced": sync,
            "lease": lease,
            "lease_released": lease_released,
        }


def cmd_collect(args: argparse.Namespace) -> Dict[str, Any]:
    root = resolve_bridge_root(args.bridge_root)
    remote = resolve_remote(args.remote)
    sync, sync_skipped_reason = _resolve_effective_sync(args, remote, allow_fallback=True)
    _ensure_local_dirs(root)
    res = _collect_task(
        root=root,
        remote=remote,
        sync=sync,
        task_id=args.task_id,
        min_chars=args.min_chars,
        synthetic=_effective_synthetic(bool(getattr(args, "synthetic", False))),
        default_channel="manual",
        **_extract_correlation_kwargs(args),
    )
    if sync_skipped_reason:
        res["sync_skipped_reason"] = sync_skipped_reason
    return res


def cmd_browser(args: argparse.Namespace) -> Dict[str, Any]:
    port = int(args.port)
    cdp_url = getattr(args, "cdp_url", None) or f"http://127.0.0.1:{port}"
    profile_dir = getattr(args, "profile_dir", None)
    active_port_raw = getattr(args, "devtools_active_port_file", None)
    active_port_file = Path(active_port_raw).expanduser() if active_port_raw else None
    try:
        if args.action == "start":
            return web_relay.browser_start(
                port=port,
                profile_dir=profile_dir,
                url=args.url,
                headless=bool(args.headless),
            )
        if args.action == "status":
            return web_relay.browser_status(
                cdp_url=cdp_url,
                profile_dir=profile_dir,
                active_port_file=active_port_file,
            )
        if args.action == "connect":
            wait_allow_seconds = _validate_bounded_float(
                getattr(args, "wait_allow", DEFAULT_WAIT_ALLOW_SECONDS),
                "--wait-allow",
                MIN_WAIT_ALLOW_SECONDS,
                MAX_WAIT_ALLOW_SECONDS,
            )
            connect_cdp_url = getattr(args, "cdp_url", None) or (
                f"http://127.0.0.1:{port}" if port != web_relay.DEFAULT_CDP_PORT else None
            )
            return web_relay.browser_connect(
                wait_allow_seconds=wait_allow_seconds,
                cdp_url=connect_cdp_url,
                active_port_file=active_port_file,
            )
        if args.action == "stop":
            return web_relay.browser_stop(port=port, profile_dir=profile_dir)
        raise BridgeError(f"Unknown browser action: {args.action}")
    except web_relay.WebRelayError as exc:
        _raise_relay_error(exc)


def _discover_outbox_task_ids(root: Path, remote: str, sync: bool) -> List[str]:
    task_ids = set()
    outbox_dir = root / "02_OUTBOX"
    if outbox_dir.is_dir():
        for p in outbox_dir.glob("*.result.md"):
            if p.name.startswith("."):
                continue
            task_ids.add(p.name[: -len(".result.md")])
    if sync:
        for item in _rclone_lsjson_dir(f"{remote}/02_OUTBOX"):
            if item.get("IsDir"):
                continue
            name = str(item.get("Name") or item.get("Path") or "")
            if name.startswith(".") or not name.endswith(".result.md"):
                continue
            task_ids.add(name[: -len(".result.md")])
    return sorted(task_ids)


def _watch_poll_once(
    root: Path,
    remote: str,
    sync: bool,
    min_chars: int,
    synthetic: bool,
) -> Dict[str, Any]:
    with _bridge_state_lock(root):
        discovered = _discover_outbox_task_ids(root, remote, sync)
        collected: List[Dict[str, Any]] = []
        errors: List[Dict[str, str]] = []
        for tid in discovered:
            try:
                safe_tid = _validate_task_id(tid)
                _ensure_within(root / "02_OUTBOX", root / "02_OUTBOX" / f"{safe_tid}.result.md")
                res = _collect_task(
                    root=root,
                    remote=remote,
                    sync=sync,
                    task_id=safe_tid,
                    min_chars=min_chars,
                    synthetic=synthetic,
                    default_channel="drive-outbox",
                )
                collected.append(res)
            except BridgeError as exc:
                errors.append({"taskId": tid, "error": str(exc)})
        return {
            "checked_at": _utc_now_iso(),
            "discovered_count": len(discovered),
            "collected_count": len(collected),
            "collected": collected,
            "errors": errors,
        }


def cmd_watch(args: argparse.Namespace) -> Dict[str, Any]:
    root = resolve_bridge_root(args.bridge_root)
    remote = resolve_remote(args.remote)
    sync = not args.no_sync
    _ensure_local_dirs(root)
    min_chars = int(args.min_chars)
    synthetic = _effective_synthetic(bool(getattr(args, "synthetic", False)))

    if args.once:
        cycle = _watch_poll_once(root, remote, sync, min_chars, synthetic)
        return {
            "status": "OK",
            "command": "watch",
            "once": True,
            "bridge_root": str(root),
            "remote": remote,
            "synced": sync,
            **cycle,
        }

    interval = max(5, int(args.interval))
    stop_flag = False

    def _handle_stop(_signum: int, _frame: Any) -> None:
        nonlocal stop_flag
        stop_flag = True

    old_term = signal.getsignal(signal.SIGTERM)
    old_int = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    cycles = 0
    total_collected = 0
    try:
        while not stop_flag:
            cycles += 1
            cycle = _watch_poll_once(root, remote, sync, min_chars, synthetic)
            total_collected += cycle["collected_count"]
            if cycle["collected_count"] > 0 or cycle["errors"] or cycles == 1:
                print(
                    json.dumps(
                        {
                            "status": "OK",
                            "command": "watch",
                            "cycle": cycles,
                            "bridge_root": str(root),
                            "remote": remote,
                            **cycle,
                        },
                        ensure_ascii=False,
                    ),
                    flush=True,
                )
            if args.max_cycles and cycles >= int(args.max_cycles):
                break
            slept = 0
            while slept < interval and not stop_flag:
                step = min(1, interval - slept)
                time.sleep(step)
                slept += step
    finally:
        signal.signal(signal.SIGTERM, old_term)
        signal.signal(signal.SIGINT, old_int)

    return {
        "status": "OK",
        "command": "watch",
        "once": False,
        "cycles": cycles,
        "total_collected": total_collected,
        "bridge_root": str(root),
        "remote": remote,
    }


def cmd_analytics(args: argparse.Namespace) -> Union[Dict[str, Any], str]:
    mod = _load_analytics()
    if mod is None:
        raise BridgeError("analytics.py module not found in agy-gemini-bridge directory.")

    root = resolve_bridge_root(args.bridge_root)
    telemetry_dir = mod.resolve_telemetry_dir(root)

    baseline_res: Optional[Dict[str, Any]] = None
    if args.init_baseline:
        baseline_res = mod.freeze_baseline(telemetry_dir, force=bool(args.force))

    refresh_res: Optional[Dict[str, Any]] = None
    if args.refresh:
        html_out = Path(args.html_out).expanduser() if getattr(args, "html_out", None) else None
        refresh_res = mod.refresh_analytics_outputs(
            telemetry_dir,
            days=int(args.days),
            html_out_path=html_out,
        )

    report = mod.build_analytics_report(
        telemetry_dir,
        days=int(args.days),
        since_iso=getattr(args, "since", None),
        until_iso=getattr(args, "until", None),
        complete_days_only=bool(getattr(args, "complete_days_only", False)),
        include_synthetic=bool(args.include_synthetic),
    )

    show_cost = bool(getattr(args, "show_cost", False))
    fmt = args.format
    if fmt == "md":
        return mod.render_markdown(report, show_cost=show_cost)
    if fmt == "x-thread":
        return mod.render_x_thread(report)
    if fmt == "html":
        return mod.render_html_dashboard(report, show_cost=show_cost)
    if fmt == "all":
        return {
            "status": "OK",
            "command": "analytics",
            "telemetry_dir": str(telemetry_dir),
            "baseline_initialized": baseline_res is not None,
            "refreshed": refresh_res,
            "report": report,
            "markdown": mod.render_markdown(report, show_cost=show_cost),
            "x_thread": mod.render_x_thread(report),
            "html_chars": len(mod.render_html_dashboard(report, show_cost=show_cost)),
        }
    return report


def cmd_stats(args: argparse.Namespace) -> Dict[str, Any]:
    root = resolve_bridge_root(args.bridge_root)
    remote = resolve_remote(args.remote)
    sync, sync_skipped_reason = _resolve_effective_sync(args, remote, allow_fallback=True)
    _ensure_local_dirs(root)

    manifest_path = root / "00_STATE" / "MANIFEST.json"
    lease_path = root / "00_STATE" / "LEASE.json"
    if sync:
        _rclone_pull_if_newer(f"{remote}/00_STATE/MANIFEST.json", manifest_path)
        _rclone_pull_if_newer(f"{remote}/00_STATE/LEASE.json", lease_path)

    manifest = _read_json(manifest_path, default=_default_manifest())
    lease = _read_json(lease_path, default=_default_lease())
    tasks: List[Dict[str, Any]] = list(manifest.get("tasks") or [])
    by_type: Dict[str, Dict[str, int]] = {}
    for t in tasks:
        ttype = str(t.get("task_type") or "unknown")
        bucket = by_type.setdefault(ttype, {"count": 0, "estimated_saved_tokens": 0})
        bucket["count"] += 1
        bucket["estimated_saved_tokens"] += int(t.get("estimated_saved_tokens") or 0)

    return {
        "status": "OK",
        "command": "stats",
        "bridge_root": str(root),
        "remote": remote,
        "total_tasks": len(tasks),
        "completed_tasks": sum(1 for t in tasks if t.get("status") == "completed"),
        "cumulative_estimated_saved_tokens": sum(int(t.get("estimated_saved_tokens") or 0) for t in tasks),
        "by_type": by_type,
        "active_lease": lease,
        "recent_tasks": tasks[-10:],
    }


def cmd_mount(args: argparse.Namespace) -> Dict[str, Any]:
    remote = resolve_remote(args.remote)
    if args.dir is not None and str(args.dir).strip().startswith("-"):
        raise BridgeError(f"Invalid mount directory {args.dir!r}: must not start with '-'")
    mount_dir = Path(args.dir or str(DEFAULT_MOUNT_DIR)).expanduser().resolve()
    _guard_rclone_arg(remote, "remote")
    _guard_rclone_arg(str(mount_dir), "mount_dir")
    mount_dir.mkdir(parents=True, exist_ok=True)
    proc = _run_rclone(
        ["mount", remote, str(mount_dir), "--vfs-cache-mode", "writes", "--daemon"],
        timeout=30,
    )
    if proc.returncode != 0:
        raise BridgeError(f"rclone mount failed: {proc.stderr.strip()}")
    return {
        "status": "OK",
        "command": "mount",
        "remote": remote,
        "mount_dir": str(mount_dir),
    }


def cmd_umount(args: argparse.Namespace) -> Dict[str, Any]:
    mount_dir = Path(args.dir or str(DEFAULT_MOUNT_DIR)).expanduser().resolve()
    env = os.environ.copy()
    last_err = ""
    for binary in ("fusermount3", "fusermount", "umount"):
        exe = shutil.which(binary)
        if not exe:
            continue
        cmd = [exe, "-u", str(mount_dir)] if binary.startswith("fusermount") else [exe, str(mount_dir)]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15, env=env)
        if proc.returncode == 0:
            return {
                "status": "OK",
                "command": "umount",
                "mount_dir": str(mount_dir),
                "tool": binary,
            }
        last_err = proc.stderr.strip() or proc.stdout.strip()
    raise BridgeError(f"Failed to unmount {mount_dir}: {last_err or 'no unmount utility found'}")


def cmd_guard(args: argparse.Namespace) -> Dict[str, Any]:
    try:
        return guard_ops.dispatch_guard_args(args)
    except guard_ops.GuardOpsError as exc:
        raise BridgeError(str(exc)) from exc


def _execute_fast_run_spec(
    *,
    root: Path,
    remote: str,
    sync: bool,
    async_sync: bool,
    task_type: str,
    title: str,
    instructions: str,
    project: Optional[str] = None,
    files: Optional[Sequence[str]] = None,
    diff: bool = False,
    extra_context: Optional[str] = None,
    from_brain: Optional[str] = None,
    brain_max_kb: int = 16,
    brain_turns: int = 6,
    max_snapshot_kb: int = 512,
    model: str = "4 Neon",
    thinking: str = "High",
    mode: str = "auto",
    transport: str = "auto",
    writeback: str = "dom",
    git_remote: Optional[str] = None,
    sync_repo: Optional[str] = None,
    allow_dirty: bool = False,
    attach: Optional[str] = None,
    tool_mode: str = "",
    timeout: int = 180,
    cdp_url: str = DEFAULT_CDP_URL,
    llm_url: str = DEFAULT_LLM_URL,
    llm_model: str = DEFAULT_LLM_MODEL,
    gem_url: Optional[str] = None,
    reuse_existing: bool = False,
    no_launch: bool = False,
    wait_allow_seconds: float = DEFAULT_WAIT_ALLOW_SECONDS,
    upload_timeout: float = DEFAULT_UPLOAD_TIMEOUT_SECONDS,
    debug_upload: bool = False,
    active_port_file: Optional[Path] = None,
    synthetic: bool = False,
    gem_slots: bool = False,
    cold: bool = False,
    strict_warm_pool: bool = False,
    pool_size: Optional[int] = None,
    sync_skipped_reason: Optional[str] = None,
    trigger_id: Optional[str] = None,
    decision_id: Optional[str] = None,
    session_hash: Optional[str] = None,
    offload_id: Optional[str] = None,
    attempt_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Single-process fast-path (`pack + relay + collect`) using scoped per-task leases."""
    total_start = time.monotonic()
    _ensure_local_dirs(root)
    is_synthetic = _effective_synthetic(bool(synthetic))
    task_id = _validate_task_id(_generate_task_id(task_type))
    norm_transport = (transport or "auto").strip().lower()
    norm_writeback = (writeback or "dom").strip().lower()
    task_snap_root: Optional[Path] = None
    if norm_transport != "github-mcp" and project:
        task_snap_root = _ensure_within(
            root / "04_SNAPSHOTS",
            root / "04_SNAPSHOTS" / "_tasks" / task_id,
        )
    try:
        return _execute_fast_run_spec_impl(
            root=root,
            remote=remote,
            sync=sync,
            async_sync=async_sync,
            task_id=task_id,
            task_snap_root=task_snap_root,
            total_start=total_start,
            is_synthetic=is_synthetic,
            norm_transport=norm_transport,
            norm_writeback=norm_writeback,
            task_type=task_type,
            title=title,
            instructions=instructions,
            project=project,
            files=files,
            diff=diff,
            extra_context=extra_context,
            from_brain=from_brain,
            brain_max_kb=brain_max_kb,
            brain_turns=brain_turns,
            max_snapshot_kb=max_snapshot_kb,
            model=model,
            thinking=thinking,
            mode=mode,
            git_remote=git_remote,
            sync_repo=sync_repo,
            allow_dirty=allow_dirty,
            attach=attach,
            tool_mode=tool_mode,
            timeout=timeout,
            cdp_url=cdp_url,
            llm_url=llm_url,
            llm_model=llm_model,
            gem_url=gem_url,
            reuse_existing=reuse_existing,
            no_launch=no_launch,
            wait_allow_seconds=wait_allow_seconds,
            upload_timeout=upload_timeout,
            debug_upload=debug_upload,
            active_port_file=active_port_file,
            gem_slots=gem_slots,
            cold=cold,
            strict_warm_pool=strict_warm_pool,
            pool_size=pool_size,
            sync_skipped_reason=sync_skipped_reason,
            trigger_id=trigger_id,
            decision_id=decision_id,
            session_hash=session_hash,
            offload_id=offload_id,
            attempt_id=attempt_id,
        )
    finally:
        if task_snap_root is not None:
            shutil.rmtree(task_snap_root, ignore_errors=True)


def _execute_fast_run_spec_impl(
    *,
    root: Path,
    remote: str,
    sync: bool,
    async_sync: bool,
    task_id: str,
    task_snap_root: Optional[Path],
    total_start: float,
    is_synthetic: bool,
    norm_transport: str,
    norm_writeback: str,
    task_type: str,
    title: str,
    instructions: str,
    project: Optional[str] = None,
    files: Optional[Sequence[str]] = None,
    diff: bool = False,
    extra_context: Optional[str] = None,
    from_brain: Optional[str] = None,
    brain_max_kb: int = 16,
    brain_turns: int = 6,
    max_snapshot_kb: int = 512,
    model: str = "4 Neon",
    thinking: str = "High",
    mode: str = "auto",
    git_remote: Optional[str] = None,
    sync_repo: Optional[str] = None,
    allow_dirty: bool = False,
    attach: Optional[str] = None,
    tool_mode: str = "",
    timeout: int = 180,
    cdp_url: str = DEFAULT_CDP_URL,
    llm_url: str = DEFAULT_LLM_URL,
    llm_model: str = DEFAULT_LLM_MODEL,
    gem_url: Optional[str] = None,
    reuse_existing: bool = False,
    no_launch: bool = False,
    wait_allow_seconds: float = DEFAULT_WAIT_ALLOW_SECONDS,
    upload_timeout: float = DEFAULT_UPLOAD_TIMEOUT_SECONDS,
    debug_upload: bool = False,
    active_port_file: Optional[Path] = None,
    gem_slots: bool = False,
    cold: bool = False,
    strict_warm_pool: bool = False,
    pool_size: Optional[int] = None,
    sync_skipped_reason: Optional[str] = None,
    trigger_id: Optional[str] = None,
    decision_id: Optional[str] = None,
    session_hash: Optional[str] = None,
    offload_id: Optional[str] = None,
    attempt_id: Optional[str] = None,
) -> Dict[str, Any]:
    extra_attachments = _parse_extra_attachments(attach)
    redacted_instructions, redaction_count = redact_text(instructions)
    snapshot_res = None
    repo_name: Optional[str] = None
    snapshot_text = ""
    diff_text = ""
    extra_text = ""
    snapshot_bytes = 0
    diff_bytes = 0

    if norm_transport != "github-mcp":
        if project:
            snapshot_res = _build_project_snapshot(
                project_dir=Path(project),
                snapshots_root=task_snap_root if task_snap_root is not None else (root / "04_SNAPSHOTS"),
                file_specs=list(files) if files else None,
                include_diff=bool(diff),
                max_snapshot_kb=int(max_snapshot_kb),
            )
            repo_name = snapshot_res.repo_name
            snapshot_text = snapshot_res.snapshot_text
            diff_text = snapshot_res.diff_text
            snapshot_bytes = snapshot_res.snapshot_bytes
            diff_bytes = snapshot_res.diff_bytes
            redaction_count += snapshot_res.redaction_count
        elif files or diff:
            raise BridgeError("--files and --diff require --project <repo_dir>")

        if extra_context:
            extra_path = Path(extra_context).expanduser()
            if not extra_path.is_file():
                raise BridgeError(f"Extra context file not found: {extra_path}")
            for candidate_rel in [extra_path.name, extra_path.resolve().name, *( [str(extra_context)] if not extra_path.is_absolute() else [] )]:
                excluded, reason = is_excluded_rel_path(candidate_rel)
                if excluded:
                    raise BridgeError(f"Extra context file rejected by sanitizer ({reason}): {extra_path}")
            extra_raw = extra_path.read_bytes()
            if is_binary_bytes(extra_raw):
                raise BridgeError(f"Extra context file appears binary and is rejected by sanitizer: {extra_path}")
            extra_text, extra_red = redact_text(extra_raw.decode("utf-8"))
            redaction_count += extra_red
    elif project:
        repo_name = Path(project).expanduser().resolve().name

    brain_meta: Optional[Dict[str, Any]] = None
    if from_brain:
        try:
            brain_meta = brain_handoff.build_brain_handoff(
                from_brain,
                project_dir=project,
                max_bytes=int(brain_max_kb or 16) * 1024,
                max_turns=int(brain_turns or 6),
            )
        except brain_handoff.BrainHandoffError as exc:
            raise BridgeError(f"Brain handoff failed: {exc}") from exc
        extra_text = (extra_text.rstrip() + "\n\n" + brain_meta["handoff_md"]).strip() if extra_text.strip() else brain_meta["handoff_md"]
        redaction_count += int(brain_meta.get("redaction_count") or 0)

    prelim_doc = _build_inbox_document(
        task_id=task_id,
        task_type=task_type,
        title=title,
        model=model,
        thinking=thinking,
        instructions=redacted_instructions,
        estimated_saved_tokens=0,
        repo_name=repo_name,
        snapshot_text=snapshot_text,
        diff_text=diff_text,
        extra_text=extra_text,
        synthetic=is_synthetic,
    )
    est_saved = _estimate_saved_tokens(
        snapshot_bytes=snapshot_bytes,
        diff_bytes=diff_bytes,
        inbox_bytes=len(prelim_doc.encode("utf-8")),
        task_type=task_type,
        context_text=prelim_doc,
    )
    prompt_text = _build_inbox_document(
        task_id=task_id,
        task_type=task_type,
        title=title,
        model=model,
        thinking=thinking,
        instructions=redacted_instructions,
        estimated_saved_tokens=est_saved,
        repo_name=repo_name,
        snapshot_text=snapshot_text,
        diff_text=diff_text,
        extra_text=extra_text,
        synthetic=is_synthetic,
    )
    inbox_meta = {
        "task_id": task_id,
        "task_type": task_type,
        "title": title,
        "model": model,
        "thinking": thinking,
        "repo": repo_name,
        "estimated_saved_tokens": est_saved,
        "synthetic": is_synthetic,
        "packed_at": _utc_now_iso(),
    }

    task_lease_path = _write_task_lease(
        root,
        task_id,
        holder="gemini",
        task_type=task_type,
        model=model,
        thinking=thinking,
        note="Fast-path in-flight execution",
    )

    prompt_chars = len(prompt_text)
    raw_bytes = len(prompt_text.encode("utf-8"))
    full_inbox_tokens = _estimate_text_tokens(prompt_text)
    prompt_tokens_est = _estimate_text_tokens(redacted_instructions)
    bundle_tokens_est = max(0, full_inbox_tokens - prompt_tokens_est)
    input_scope = "full_inbox" if (snapshot_bytes > 0 or diff_bytes > 0 or extra_text) else "prompt_only"
    input_tokens_est = full_inbox_tokens
    policy_no_launch = _effective_no_launch_from_policy()
    reuse_existing = bool(reuse_existing or policy_no_launch)
    no_launch = bool(no_launch or reuse_existing or policy_no_launch)
    selected_mode = mode
    if selected_mode == "ego-browser" and (no_launch or reuse_existing):
        raise BridgeError(
            "Argument conflict: --mode ego-browser cannot be combined with --no-launch or --reuse-existing"
            + (" (browser_policy='existing-only' is active)" if policy_no_launch else "")
        )
    if selected_mode == "auto":
        selected_mode, _ = select_auto_mode(
            cdp_url=cdp_url,
            llm_url=llm_url,
            prompt_chars=prompt_chars,
            reuse_existing=reuse_existing,
            no_launch=no_launch,
            has_attach=bool(extra_attachments),
            active_port_file=active_port_file,
        )

    snapshot_file = (
        snapshot_res.snapshot_md_path
        if (snapshot_res is not None and getattr(snapshot_res, "snapshot_md_path", None))
        else (
            snapshot_res.snapshot_file
            if (snapshot_res is not None and getattr(snapshot_res, "snapshot_file", None))
            else None
        )
    )
    bundle_tmp_ctx = tempfile.TemporaryDirectory(prefix="agy_run_bundle_")
    try:
        # Resolve payload cleanly (<=24 KiB -> zero upload; >=2 files -> single bundle; or github-mcp)
        prep_meta = dict(inbox_meta)
        prep = _prepare_browser_relay_payload(
            root=root,
            task_id=task_id,
            prompt_text=prompt_text,
            inbox_meta=prep_meta,
            extra_attachments=extra_attachments,
            transport=norm_transport,
            project_dir=project,
            files=list(files or ()),
            instructions_override=redacted_instructions,
            writeback_mode=norm_writeback,
            remote_name=git_remote,
            sync_repo=sync_repo,
            allow_dirty=allow_dirty,
            bundle_tmp_dir=Path(bundle_tmp_ctx.name),
            snapshots_root=task_snap_root,
            prefer_gem_slots=False,
        )
        local_direct_mode = (not sync) and (
            prep["transport"] in ("inline", "bundle")
            or norm_transport in ("inline", "bundle")
        )
        if gem_slots and not local_direct_mode:
            gem_slots_dir = root / "06_GEM_SLOTS"
            gem_slots_dir.mkdir(parents=True, exist_ok=True)
            active_txt = _build_active_task_slot(
                task_id=task_id,
                task_type=task_type,
                title=title,
                model=model,
                thinking=thinking,
                instructions=redacted_instructions,
                estimated_saved_tokens=est_saved,
                repo_name=repo_name,
                has_snapshot=bool(snapshot_text.strip()),
                has_diff=bool(diff_text.strip()),
                has_extra=bool(extra_text.strip()),
                synthetic=is_synthetic,
            )
            _atomic_write_text(
                gem_slots_dir / "02_ACTIVE_TASK.txt",
                active_txt + ("\n" if not active_txt.endswith("\n") else ""),
            )
            _atomic_write_text(
                gem_slots_dir / "03_CODE_SNAPSHOT.txt",
                (snapshot_text if snapshot_text.strip() else GEM_IDLE_PLACEHOLDERS["03_CODE_SNAPSHOT.txt"]),
            )
        eff_snapshot = prep["snapshot_path"] or (snapshot_file if norm_transport == "bundle" else None)
        if prep["transport"] == "inline" or prep["transport"] == "github-mcp":
            eff_snapshot = None
        eff_extras = prep["extra_attachments"]
        task_text = prep["task_text"]
        attachment_mode = prep["attachment_mode"]

        cdp_meta: Dict[str, Any] = {}
        relay_started = time.monotonic()
        if selected_mode == "bundle":
            copied, clip_tool = _try_copy_clipboard(task_text)
            _write_task_lease(root, task_id, holder="gemini", task_type=task_type, model=model, thinking=thinking, note="Waiting manual bundle submit")
            inbox_path = _ensure_within(root / "01_INBOX", root / "01_INBOX" / f"{task_id}.md")
            _atomic_write_text(inbox_path, task_text)
            total_wall_s = round(max(0.0, time.monotonic() - total_start), 3)
            sync_flag = "" if sync else " --no-sync"
            bundle_run_out: Dict[str, Any] = {
                "status": "OK",
                "command": "run",
                "mode": "bundle",
                "channel": selected_mode,
                "task_id": task_id,
                "taskId": task_id,
                "elapsed_ms": int(round(total_wall_s * 1000)),
                "total_wall_s": total_wall_s,
                "inbox_path": str(inbox_path),
                "clipboard_copied": copied,
                "clipboard_tool": clip_tool,
                "transport": prep["transport"],
                "synced": sync,
                "next_step": f"Paste into gemini.google.com/app, then run: agy-bridge submit{sync_flag} --task-id {task_id} --clipboard && agy-bridge collect{sync_flag} --task-id {task_id}",
            }
            if sync_skipped_reason:
                bundle_run_out["sync_skipped_reason"] = sync_skipped_reason
            return bundle_run_out
        elif selected_mode == "local-llm":
            result_md = _relay_via_local_llm(
                task_id=task_id,
                prompt_text=task_text,
                llm_url=llm_url,
                llm_model=llm_model,
                timeout=timeout,
            )
            used_model = llm_model
        elif selected_mode == "ego-browser":
            ego_url = gem_url or os.environ.get("AGY_BRIDGE_GEMINI_URL", "").strip() or web_relay.DEFAULT_GEMINI_URL
            assets_out_dir = _ensure_within(root / "02_OUTBOX", root / "02_OUTBOX" / f"{task_id}_assets")
            result_md, cdp_meta = _relay_via_ego_browser(
                task_id=task_id,
                task_text=task_text,
                snapshot_path=eff_snapshot,
                extra_attachments=eff_extras,
                assets_out_dir=assets_out_dir,
                gemini_url=ego_url,
                model=str(model),
                thinking=str(thinking),
                timeout=timeout,
                tool_mode=tool_mode,
                use_warm_pool=not cold,
                cold=cold,
                strict_warm_pool=strict_warm_pool,
                pool_size=pool_size,
            )
            used_model = str(cdp_meta.get("selected_model") or model)
        elif selected_mode == "browser-harness":
            harness_url = gem_url or os.environ.get("AGY_BRIDGE_GEMINI_URL", "").strip() or DEFAULT_GEMINI_APP_URL
            harness_assets_out_dir = (
                _ensure_within(root / "02_OUTBOX", root / "02_OUTBOX" / f"{task_id}_assets")
                if tool_mode
                else None
            )
            result_md, cdp_meta = _relay_via_browser_harness(
                task_id=task_id,
                task_text=task_text,
                snapshot_path=eff_snapshot,
                gemini_url=harness_url,
                model=str(model),
                thinking=str(thinking),
                timeout=timeout,
                extra_attachments=eff_extras,
                wait_allow_seconds=wait_allow_seconds,
                upload_timeout=upload_timeout,
                debug_upload=debug_upload,
                bridge_root=root,
                tool_mode=tool_mode,
                assets_out_dir=harness_assets_out_dir,
            )
            used_model = str(cdp_meta.get("selected_model") or model)
        elif selected_mode == "cdp":
            cdp_gem_url = gem_url or os.environ.get("AGY_BRIDGE_GEMINI_URL", "").strip() or None
            all_atts = ([eff_snapshot] if eff_snapshot is not None else []) + list(eff_extras)
            result_md, cdp_meta = _relay_via_cdp(
                task_id=task_id,
                prompt_text=task_text,
                cdp_url=cdp_url,
                timeout=timeout,
                model=str(model),
                thinking=str(thinking),
                gem_url=cdp_gem_url,
                attachments=all_atts,
                wait_allow_seconds=wait_allow_seconds,
                upload_timeout=upload_timeout,
                debug_upload=debug_upload,
                active_port_file=active_port_file,
            )
            used_model = str(cdp_meta.get("selected_model") or model)
        else:
            raise BridgeError(f"Unsupported run mode: {selected_mode}")
        relay_latency_s = float(cdp_meta.get("latency_s") or round(max(0.0, time.monotonic() - relay_started), 3))
    except (BridgeTimeoutError, web_relay.WebRelayTimeoutError) as exc:
        _re_raise_with_partial_saved(root, task_id, exc)
    finally:
        try:
            bundle_tmp_ctx.cleanup()
        except Exception:
            pass

    archive_dir = _ensure_within(root / "03_ARCHIVE", root / "03_ARCHIVE" / task_id)
    archive_dir.mkdir(parents=True, exist_ok=True)
    archived_inbox = _ensure_within(archive_dir, archive_dir / f"{task_id}.md")
    archived_result = _ensure_within(archive_dir, archive_dir / f"{task_id}.result.md")
    _atomic_write_text(archived_inbox, task_text)
    _atomic_write_text(archived_result, result_md)

    archived_asset_map: Dict[str, str] = {}
    archived_asset_paths: List[str] = []
    outbox_assets_dir = _ensure_within(root / "02_OUTBOX", root / "02_OUTBOX" / f"{task_id}_assets")
    if outbox_assets_dir.is_dir():
        archived_assets_dir = _ensure_within(archive_dir, archive_dir / "assets")
        archived_assets_dir.mkdir(parents=True, exist_ok=True)
        for asset_file in sorted(outbox_assets_dir.iterdir()):
            if asset_file.is_file():
                dst_asset = archived_assets_dir / asset_file.name
                shutil.copy2(asset_file, dst_asset)
                archived_asset_map[str(asset_file)] = str(dst_asset)
                archived_asset_map[str(asset_file.resolve())] = str(dst_asset)
                archived_asset_map[asset_file.name] = str(dst_asset)
                archived_asset_paths.append(str(dst_asset))
        shutil.rmtree(outbox_assets_dir, ignore_errors=True)

    result_bytes = result_md.encode("utf-8")
    result_sha256 = hashlib.sha256(result_bytes).hexdigest()
    output_tokens_est = _estimate_text_tokens(result_md)

    with _bridge_state_lock(root):
        manifest_path = root / "00_STATE" / "MANIFEST.json"
        manifest = _read_json(manifest_path, default=_default_manifest())
        tasks: List[Dict[str, Any]] = list(manifest.get("tasks") or [])
        entry = {
            "task_id": task_id,
            "task_type": task_type,
            "title": title,
            "model": used_model,
            "thinking": thinking,
            "repo": repo_name,
            "status": "completed",
            "synthetic": is_synthetic,
            "estimated_saved_tokens": est_saved,
            "result_bytes": len(result_bytes),
            "result_sha256": result_sha256,
            "packed_at": inbox_meta["packed_at"],
            "collected_at": _utc_now_iso(),
        }
        tasks.append(entry)
        cumulative_saved = sum(int(t.get("estimated_saved_tokens") or 0) for t in tasks)
        manifest["version"] = BRIDGE_VERSION
        manifest["updated_at"] = _utc_now_iso()
        manifest["total_tasks"] = len(tasks)
        manifest["completed_tasks"] = sum(1 for t in tasks if t.get("status") == "completed")
        manifest["cumulative_estimated_saved_tokens"] = cumulative_saved
        manifest["tasks"] = tasks
        _atomic_write_json(manifest_path, manifest)

        _write_task_lease(
            root,
            task_id,
            holder="idle",
            task_type=task_type,
            model=used_model,
            thinking=thinking,
            note="Fast-path completed",
        )

    slot_telemetry = _extract_slot_telemetry(cdp_meta)
    _record_telemetry_event(
        root,
        event_type="collect",
        task_id=task_id,
        task_type=task_type,
        repo_name=repo_name or "",
        channel=selected_mode,
        web_model=used_model,
        thinking_level=thinking,
        raw_input_bytes=raw_bytes,
        raw_input_tokens_est=full_inbox_tokens,
        condensed_result_bytes=len(result_bytes),
        condensed_result_tokens_est=output_tokens_est,
        latency_s=relay_latency_s,
        status="ok",
        synthetic=is_synthetic,
        note=f"fast_run transport={prep['transport']} warm={bool(cdp_meta.get('warm_pool'))}",
        input_scope=input_scope,
        prompt_tokens_est=prompt_tokens_est,
        bundle_tokens_est=bundle_tokens_est,
        trigger_id=trigger_id,
        decision_id=decision_id,
        session_hash=session_hash,
        offload_id=offload_id,
        attempt_id=attempt_id,
        **slot_telemetry,
    )

    sync_queued = False
    if sync:
        ops: List[Dict[str, str]] = [
            {"kind": "mkdir", "dst": f"03_ARCHIVE/{task_id}"},
            {"kind": "copydir", "src": str(archive_dir), "dst": f"03_ARCHIVE/{task_id}"},
            {"kind": "copyto", "src": str(root / "00_STATE" / "MANIFEST.json"), "dst": "00_STATE/MANIFEST.json"},
        ]
        if async_sync:
            _enqueue_sync_job(root, remote, ops)
            sync_queued = True
        else:
            for op in ops:
                if op["kind"] == "mkdir":
                    _rclone_mkdir(f"{remote}/{op['dst']}")
                elif op["kind"] == "copydir":
                    _rclone_copy_dir(Path(op["src"]), f"{remote}/{op['dst']}")
                elif op["kind"] == "copyto":
                    _rclone_copyto(op["src"], f"{remote}/{op['dst']}")

    total_wall_s = round(max(0.0, time.monotonic() - total_start), 3)
    out: Dict[str, Any] = {
        "status": "OK",
        "command": "run",
        "task_id": task_id,
        "taskId": task_id,
        "mode": selected_mode,
        "channel": selected_mode,
        "transport": prep["transport"],
        "writeback": norm_writeback,
        "attachment_mode": attachment_mode,
        "selected_model": used_model,
        "thinking": thinking,
        "latency_s": relay_latency_s,
        "elapsed_ms": int(round(total_wall_s * 1000)),
        "total_wall_s": total_wall_s,
        "result_path": str(archived_result),
        "result_bytes": len(result_bytes),
        "result_sha256": result_sha256,
        "estimated_saved_tokens": est_saved,
        "cumulative_estimated_saved_tokens": cumulative_saved,
        "redaction_count": redaction_count,
        "task_lease_path": str(task_lease_path),
        "input_tokens_est": input_tokens_est,
        "output_tokens_est": output_tokens_est,
        "prompt_tokens_est": prompt_tokens_est,
        "bundle_tokens_est": bundle_tokens_est,
        "input_scope": input_scope,
        "synthetic": is_synthetic,
        "synced": bool(sync and not async_sync),
        "sync_queued": sync_queued,
        "result_md": result_md,
    }
    for k in ("warm_pool", "spa_reset_used", "model_skipped", "tab_id", "wait_reason", "timing_ms", "chat_url", "saved_assets", "fallback_used"):
        if k in cdp_meta:
            out[k] = cdp_meta[k]
    out.update(slot_telemetry)
    if cdp_meta.get("saved_assets"):
        if archived_asset_paths:
            updated_assets: List[str] = []
            for raw_asset in cdp_meta["saved_assets"]:
                raw_s = str(raw_asset)
                mapped = archived_asset_map.get(raw_s)
                if not mapped:
                    try:
                        mapped = archived_asset_map.get(str(Path(raw_s).resolve()))
                    except OSError:
                        mapped = None
                if not mapped:
                    mapped = archived_asset_map.get(Path(raw_s).name)
                updated_assets.append(mapped or raw_s)
            out["saved_assets"] = updated_assets
        else:
            updated_assets = []
            archived_assets_dir = _ensure_within(archive_dir, archive_dir / "assets")
            for raw_asset in cdp_meta["saved_assets"]:
                p_asset = Path(str(raw_asset))
                if p_asset.is_file():
                    archived_assets_dir.mkdir(parents=True, exist_ok=True)
                    dst_asset = archived_assets_dir / p_asset.name
                    shutil.copy2(p_asset, dst_asset)
                    updated_assets.append(str(dst_asset))
                else:
                    updated_assets.append(str(raw_asset))
            out["saved_assets"] = updated_assets
    if sync_skipped_reason:
        out["sync_skipped_reason"] = sync_skipped_reason
    return out


def cmd_run(args: argparse.Namespace) -> Dict[str, Any]:
    root = resolve_bridge_root(args.bridge_root)
    remote = resolve_remote(args.remote)
    sync, sync_skipped_reason = _resolve_effective_sync(args, remote, allow_fallback=True)
    files = _flatten_files_arg(getattr(args, "files", None))

    raw_instructions = getattr(args, "instructions", None)
    raw_prompt = getattr(args, "prompt", None)
    if raw_instructions is not None and str(raw_instructions).strip():
        instructions = str(raw_instructions)
    elif raw_prompt is not None and str(raw_prompt).strip():
        instructions = str(raw_prompt)
    else:
        raise BridgeError("Either positional prompt or --instructions is required for `run`")

    raw_title = getattr(args, "title", None)
    if raw_title is not None and str(raw_title).strip():
        title = str(raw_title).strip()
    else:
        redacted_preview, _ = redact_text(instructions)
        title = _auto_title_from_prompt(redacted_preview, max_len=48)

    policy_no_launch = _effective_no_launch_from_policy()
    reuse_existing = bool(
        getattr(args, "reuse_existing", False)
        or getattr(args, "attach_existing", False)
        or policy_no_launch
    )
    no_launch = bool(getattr(args, "no_launch", False) or reuse_existing or policy_no_launch)
    return _execute_fast_run_spec(
        root=root,
        remote=remote,
        sync=sync,
        async_sync=bool(getattr(args, "async_sync", False)),
        task_type=args.type,
        title=title,
        instructions=instructions,
        project=getattr(args, "project", None),
        files=files,
        diff=bool(getattr(args, "diff", False)),
        extra_context=getattr(args, "extra_context", None),
        from_brain=getattr(args, "from_brain", None),
        brain_max_kb=int(getattr(args, "brain_max_kb", 16) or 16),
        brain_turns=int(getattr(args, "brain_turns", 6) or 6),
        max_snapshot_kb=int(getattr(args, "max_snapshot_kb", 512)),
        model=str(getattr(args, "model", "4 Neon")),
        thinking=str(getattr(args, "thinking", "High")),
        mode=str(getattr(args, "mode", "auto")),
        transport=str(getattr(args, "transport", "auto")),
        writeback=str(getattr(args, "writeback", "dom")),
        git_remote=getattr(args, "git_remote", None),
        sync_repo=getattr(args, "sync_repo", None),
        allow_dirty=bool(getattr(args, "allow_dirty", False)),
        attach=getattr(args, "attach", None),
        tool_mode=str(getattr(args, "tool_mode", "") or ""),
        timeout=int(getattr(args, "timeout", 180)),
        cdp_url=str(getattr(args, "cdp_url", DEFAULT_CDP_URL)),
        llm_url=str(getattr(args, "llm_url", DEFAULT_LLM_URL)),
        llm_model=str(getattr(args, "llm_model", DEFAULT_LLM_MODEL)),
        gem_url=getattr(args, "gem_url", None),
        reuse_existing=reuse_existing,
        no_launch=no_launch,
        wait_allow_seconds=float(getattr(args, "wait_allow", DEFAULT_WAIT_ALLOW_SECONDS)),
        upload_timeout=float(getattr(args, "upload_timeout", DEFAULT_UPLOAD_TIMEOUT_SECONDS)),
        debug_upload=bool(getattr(args, "debug_upload", False)),
        active_port_file=Path(args.devtools_active_port_file).expanduser() if getattr(args, "devtools_active_port_file", None) else None,
        synthetic=bool(getattr(args, "synthetic", False)),
        gem_slots=bool(getattr(args, "gem_slots", False)),
        cold=bool(getattr(args, "cold", False)),
        strict_warm_pool=bool(getattr(args, "strict_warm_pool", False)),
        pool_size=getattr(args, "pool_size", None),
        sync_skipped_reason=sync_skipped_reason,
        **_extract_correlation_kwargs(args),
    )


def cmd_fanout(args: argparse.Namespace) -> Dict[str, Any]:
    root = resolve_bridge_root(args.bridge_root)
    remote = resolve_remote(args.remote)
    sync, sync_skipped_reason = _resolve_effective_sync(args, remote, allow_fallback=True)
    async_sync = bool((getattr(args, "async_sync", False) or sync) and sync)
    policy_no_launch = _effective_no_launch_from_policy()
    fanout_reuse_existing = bool(
        getattr(args, "reuse_existing", False)
        or getattr(args, "attach_existing", False)
        or policy_no_launch
    )
    fanout_no_launch = bool(
        getattr(args, "no_launch", False) or fanout_reuse_existing or policy_no_launch
    )
    raw_specs = sys.stdin.read() if args.specs == "-" else Path(args.specs).expanduser().read_text(encoding="utf-8")
    specs = json.loads(raw_specs)
    if not isinstance(specs, list) or not specs:
        raise BridgeError("--specs must resolve to a non-empty JSON list of task definitions")
    concurrency = max(1, min(8, int(getattr(args, "concurrency", 2) or 2)))
    started = time.monotonic()

    def _run_one(item: Dict[str, Any]) -> Dict[str, Any]:
        item_reuse = bool(
            item.get("reuse_existing", False)
            or item.get("attach_existing", False)
            or fanout_reuse_existing
        )
        item_no_launch = bool(item.get("no_launch", False) or item_reuse or fanout_no_launch)
        return _execute_fast_run_spec(
            root=root,
            remote=remote,
            sync=sync,
            async_sync=async_sync,
            task_type=str(item.get("type") or "research"),
            title=str(item.get("title") or "Fanout Task"),
            instructions=str(item["instructions"]),
            project=item.get("project"),
            files=item.get("files"),
            diff=bool(item.get("diff", False)),
            extra_context=item.get("extra_context"),
            max_snapshot_kb=int(item.get("max_snapshot_kb") or 512),
            model=str(item.get("model") or getattr(args, "model", "4 Hydrogen")),
            thinking=str(item.get("thinking") or getattr(args, "thinking", "High")),
            mode=str(item.get("mode") or getattr(args, "mode", "auto")),
            transport=str(item.get("transport") or getattr(args, "transport", "auto")),
            writeback=str(item.get("writeback") or "dom"),
            sync_repo=item.get("sync_repo"),
            allow_dirty=bool(item.get("allow_dirty", False)),
            timeout=int(item.get("timeout") or getattr(args, "timeout", 180)),
            reuse_existing=item_reuse,
            no_launch=item_no_launch,
            synthetic=bool(item.get("synthetic", getattr(args, "synthetic", False))),
            cold=bool(getattr(args, "cold", False)),
            pool_size=concurrency,
        )

    results: List[Optional[Dict[str, Any]]] = [None] * len(specs)
    errors: List[Dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
        fut_map = {pool.submit(_run_one, spec): idx for idx, spec in enumerate(specs)}
        for fut in concurrent.futures.as_completed(fut_map):
            idx = fut_map[fut]
            try:
                results[idx] = fut.result()
            except Exception as exc:
                errors.append({"index": idx, "title": specs[idx].get("title"), "error": str(exc)})
                results[idx] = {"status": "ERROR", "index": idx, "error": str(exc)}

    fan_out: Dict[str, Any] = {
        "status": "OK" if not errors else "PARTIAL_ERROR",
        "command": "fanout",
        "total": len(specs),
        "succeeded": len(specs) - len(errors),
        "failed": len(errors),
        "concurrency": concurrency,
        "wall_s": round(max(0.0, time.monotonic() - started), 3),
        "synced": sync,
        "results": results,
        "errors": errors,
    }
    if sync_skipped_reason:
        fan_out["sync_skipped_reason"] = sync_skipped_reason
    return fan_out


def cmd_daemon(args: argparse.Namespace) -> Dict[str, Any]:
    action = args.action
    sock = getattr(args, "sock", None)
    try:
        if action == "status":
            return relay_daemon.daemon_status(sock)
        if action == "start":
            return relay_daemon.ensure_daemon_started(
                sock_path=sock,
                pool_size=getattr(args, "pool_size", None),
                idle_ttl_s=getattr(args, "idle_ttl", None),
                default_gemini_url=getattr(args, "gemini_url", None) or web_relay.DEFAULT_GEMINI_URL,
            )
        if action == "reset":
            return relay_daemon.daemon_reset(
                sock_path=sock,
                tab_id=getattr(args, "tab_id", None),
                gemini_url=getattr(args, "gemini_url", None),
            )
        if action == "stop":
            return relay_daemon.daemon_stop(sock_path=sock, keep_tabs=bool(getattr(args, "keep_tabs", False)))
    except relay_daemon.RelayDaemonError as exc:
        raise BridgeError(str(exc)) from exc
    raise BridgeError(f"Unsupported daemon action: {action}")


def cmd_sync_worker(args: argparse.Namespace) -> Dict[str, Any]:
    root = resolve_bridge_root(args.bridge_root)
    remote = resolve_remote(args.remote)
    _ensure_local_dirs(root)
    if args.action == "status":
        qpath = _sync_queue_path(root)
        lines = [ln for ln in qpath.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()] if qpath.is_file() else []
        return {"status": "OK", "command": "sync-worker", "queue_path": str(qpath), "pending_jobs": len(lines)}
    res = _flush_sync_queue(root, remote)
    return {"status": "OK" if not res["errors"] else "PARTIAL_ERROR", "command": "sync-worker", **res}


def cmd_github_pull(args: argparse.Namespace) -> Dict[str, Any]:
    try:
        res = github_mcp.pull_github_writeback(
            project_dir=args.project or Path.cwd(),
            task_id=args.task_id,
            remote_name=getattr(args, "git_remote", None),
            fetch=not bool(getattr(args, "no_fetch", False)),
            checkout=bool(getattr(args, "checkout", False)),
        )
        return {"status": "OK", "command": "github-pull", **res}
    except github_mcp.GitHubMCPError as exc:
        raise BridgeError(str(exc)) from exc


def cmd_handoff(args: argparse.Namespace) -> Dict[str, Any]:
    root = resolve_bridge_root(args.bridge_root)
    try:
        res = brain_handoff.build_brain_handoff(
            args.from_brain,
            project_dir=getattr(args, "project", None),
            max_bytes=int(getattr(args, "max_kb", 16) or 16) * 1024,
            max_turns=int(getattr(args, "brain_turns", 6) or 6),
        )
    except brain_handoff.BrainHandoffError as exc:
        raise BridgeError(f"Brain handoff failed: {exc}") from exc

    out_arg = getattr(args, "out", None)
    written_path: Optional[str] = None
    if out_arg:
        out_path = Path(out_arg).expanduser().resolve()
        _atomic_write_text(out_path, res["handoff_md"])
        written_path = str(out_path)
    _record_telemetry_event(
        root,
        event_type="handoff",
        task_id=f"handoff_{res['conversation_id'][:24]}",
        task_type="handoff",
        repo_name=Path(args.project).expanduser().resolve().name if getattr(args, "project", None) else "",
        channel="brain-handoff",
        web_model="",
        thinking_level="",
        raw_input_bytes=int(res["bytes"]),
        raw_input_tokens_est=_estimate_text_tokens(res["handoff_md"]),
        condensed_result_bytes=int(res["bytes"]),
        condensed_result_tokens_est=_estimate_text_tokens(res["handoff_md"]),
        latency_s=0.0,
        status="ok",
        synthetic=_effective_synthetic(bool(getattr(args, "synthetic", False))),
        note=f"turns={res['turns_included']}",
    )
    return {
        "status": "OK",
        "command": "handoff",
        "written_path": written_path,
        **res,
    }


def cmd_usage(args: argparse.Namespace) -> Union[Dict[str, Any], str]:
    root = resolve_bridge_root(args.bridge_root)
    report = usage_report.build_usage_report(
        root,
        days=int(getattr(args, "days", 14)),
        today_only=bool(getattr(args, "today", False)),
        since_iso=getattr(args, "since", None),
        until_iso=getattr(args, "until", None),
        include_synthetic=bool(getattr(args, "include_synthetic", False)),
        model_filter=getattr(args, "model", None),
        channel_filter=getattr(args, "channel", None),
        task_type_filter=getattr(args, "task_type", None),
        include_uncollected=bool(getattr(args, "include_uncollected", False)),
    )
    if getattr(args, "json", False):
        return report
    return usage_report.render_usage_terminal(report, show_cost=bool(getattr(args, "show_cost", False)))


def cmd_autopilot(args: argparse.Namespace) -> Dict[str, Any]:
    action = getattr(args, "action", "status")
    bridge_root = getattr(args, "bridge_root", None)
    if action == "on":
        return autopilot.autopilot_enable(
            mode=getattr(args, "mode", "advisory"),
            everyday=not bool(getattr(args, "no_everyday", False)),
            background_dispatch=not bool(getattr(args, "no_bg_dispatch", False)),
            warm_daemon=not bool(getattr(args, "no_warm", False)),
            bridge_root=bridge_root,
        )
    if action == "off":
        return autopilot.autopilot_disable(
            stop_daemon=bool(getattr(args, "stop_daemon", False)),
            keep_mode=getattr(args, "keep_mode", None),
        )
    if action == "status":
        return autopilot.autopilot_status(bridge_root=bridge_root)
    raise BridgeError(f"Unsupported autopilot action: {action}")


def cmd_jobs(args: argparse.Namespace) -> Dict[str, Any]:
    action = getattr(args, "action", "list")
    if action == "list":
        jobs = autopilot.list_jobs(
            limit=int(getattr(args, "limit", 20)),
            status_filter=getattr(args, "status", None),
        )
        return {"ok": True, "count": len(jobs), "jobs": jobs}
    job_id = getattr(args, "job_id", None)
    if not job_id:
        raise BridgeError(f"jobs {action} requires --job-id")
    if action == "status":
        job = autopilot.get_job(job_id, include_result=bool(getattr(args, "include_result", False)))
        if job is None:
            raise BridgeError(f"Job not found: {job_id}")
        return {"ok": True, "job": job}
    if action == "wait":
        return autopilot.wait_job(job_id, timeout_s=float(getattr(args, "timeout", 90.0)))
    if action == "cancel":
        return autopilot.cancel_job(job_id)
    raise BridgeError(f"Unsupported jobs action: {action}")


def build_parser() -> argparse.ArgumentParser:
    root_common = argparse.ArgumentParser(add_help=False)
    root_common.add_argument("--bridge-root", default=None, help="Override local bridge directory")
    root_common.add_argument("--remote", default=None, help="Override rclone remote (default: gdrive:AGY_GEMINI_BRIDGE)")
    root_common.add_argument("--no-sync", action="store_true", default=False, help="Disable rclone Drive sync (offline mode)")

    # Subparsers use SUPPRESS so flags passed before the subcommand are not overwritten.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--bridge-root", default=argparse.SUPPRESS, help="Override local bridge directory")
    common.add_argument("--remote", default=argparse.SUPPRESS, help="Override rclone remote (default: gdrive:AGY_GEMINI_BRIDGE)")
    common.add_argument("--no-sync", action="store_true", default=argparse.SUPPRESS, help="Disable rclone Drive sync (offline mode)")

    parser = argparse.ArgumentParser(
        prog="agy-bridge",
        description="Cross-platform (macOS/Linux) AGY <-> Gemini relay & token-reduction bridge",
        parents=[root_common],
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_init = sub.add_parser("init", parents=[common], help="Initialize 7-folder bus locally and on Drive")
    p_init.add_argument("--force", action="store_true", help="Reset LEASE.json / MANIFEST.json and 06_GEM_SLOTS to defaults")

    sub.add_parser("status", parents=[common], help="Inspect lease lock, manifest, and inbox/outbox")

    p_unlock = sub.add_parser("unlock", parents=[common], help="Force-reset LEASE.json to idle")
    p_unlock.add_argument("--reason", default="manual_unlock", help="Reason recorded in LEASE.json")

    p_pack = sub.add_parser("pack", parents=[common], help="Sanitize context, acquire lease, write 01_INBOX + 06_GEM_SLOTS")
    p_pack.add_argument("--type", required=True, choices=TASK_TYPES, help="Task category")
    p_pack.add_argument("--title", required=True, help="Short descriptive task title")
    p_pack.add_argument("--project", default=None, help="Repository directory to sanitize into 04_SNAPSHOTS")
    p_pack.add_argument(
        "--files",
        action="append",
        nargs="+",
        default=None,
        help="Optional CSV or space-separated relative file paths under --project",
    )
    p_pack.add_argument("--diff", action="store_true", help="Include sanitized git status and diff")
    p_pack.add_argument("--extra-context", default=None, help="Optional extra text/markdown/log file sanitized into 05_CONTEXT_EXTRA.txt")
    p_pack.add_argument("--from-brain", default=None, help="Extract sanitized <=24 KiB handoff from Antigravity brain session ID (or 'latest')")
    p_pack.add_argument("--brain-max-kb", type=int, default=16, help="Max KB for --from-brain handoff packet (default: 16, cap: 24)")
    p_pack.add_argument("--brain-turns", type=int, default=6, help="Recent user turns to include in --from-brain handoff (default: 6)")
    p_pack.add_argument("--max-snapshot-kb", type=int, default=512, help="Max snapshot size in KB (default: 512)")
    p_pack.add_argument("--model", default="4 Neon", help="Target Gemini model hint (default: 4 Neon)")
    p_pack.add_argument("--thinking", default="High", help="Target thinking depth hint (default: High)")
    p_pack.add_argument("--instructions", required=True, help="Task instructions for Gemini")
    p_pack.add_argument("--force", action="store_true", help="Override an existing non-idle lease")
    p_pack.add_argument("--synthetic", action="store_true", help="Mark telemetry event as synthetic smoke/test")
    _add_telemetry_correlation_args(p_pack)

    p_relay = sub.add_parser("relay", parents=[common], help="Execute or export task via browser-harness, cdp, ego-browser, local-llm, or bundle")
    p_relay.add_argument("--task-id", required=True, help="Task ID from 01_INBOX")
    p_relay.add_argument("--mode", default="auto", choices=("auto", "ego-browser", "browser-harness", "cdp", "local-llm", "bundle"), help="Relay channel")
    p_relay.add_argument("--cdp-url", default=DEFAULT_CDP_URL, help=f"CDP URL (default: {DEFAULT_CDP_URL})")
    p_relay.add_argument("--llm-url", default=DEFAULT_LLM_URL, help=f"Local OpenAI-compatible URL (default: {DEFAULT_LLM_URL})")
    p_relay.add_argument("--llm-model", default=DEFAULT_LLM_MODEL, help=f"Local LLM model ID (default: {DEFAULT_LLM_MODEL})")
    p_relay.add_argument("--model", default=None, help="Target Web Gemini model (e.g. '4 Neon', '4 Carbon', '4 Hydrogen')")
    p_relay.add_argument("--thinking", default=None, help="Target thinking depth hint (default: High)")
    p_relay.add_argument("--gem-url", default=None, help="Optional custom Gemini Gem URL")
    p_relay.add_argument("--attach", default=None, help="Optional comma-separated sanitized text/CSV/Markdown files to attach in browser channels")
    p_relay.add_argument("--tool-mode", default="", choices=("", "create_image"), help="Optional Web Gemini tool toggle (e.g. create_image)")
    p_relay.add_argument("--timeout", type=int, default=180, help="Timeout in seconds for browser-harness/cdp/ego-browser/local-llm")
    p_relay.add_argument("--reuse-existing", action="store_true", default=False, help="Require reusing an existing Chrome instance; never launch an isolated browser")
    p_relay.add_argument("--no-launch", action="store_true", default=False, help="Forbid launching any new Chrome instance")
    p_relay.add_argument("--attach-existing", action="store_true", default=False, help="Deprecated alias for --reuse-existing")
    p_relay.add_argument("--wait-allow", type=float, default=DEFAULT_WAIT_ALLOW_SECONDS, help=f"Seconds to wait for Chrome Allow authorization in [1, 300] (default: {int(DEFAULT_WAIT_ALLOW_SECONDS)})")
    p_relay.add_argument("--devtools-active-port-file", default=None, help="Optional path to Chrome DevToolsActivePort file")
    p_relay.add_argument("--upload-timeout", type=float, default=DEFAULT_UPLOAD_TIMEOUT_SECONDS, help=f"Attachment upload settle timeout in [5, 180] seconds (default: {int(DEFAULT_UPLOAD_TIMEOUT_SECONDS)})")
    p_relay.add_argument("--debug-upload", action="store_true", default=False, help="Include sanitized attachment upload diagnostics on failure or result metadata")
    p_relay.add_argument("--inline-small-attachment-fallback", action="store_true", default=False, help="Explicitly allow single small UTF-8 text (<=32 KiB) inline fallback if file upload fails")
    p_relay.add_argument("--transport", default="compat", choices=("compat", "auto", "inline", "bundle", "github-mcp"), help="Payload transport mode (default: compat)")
    p_relay.add_argument("--writeback", default="dom", choices=("dom", "github"), help="Result writeback mode for github-mcp transport (default: dom)")
    p_relay.add_argument("--project", default=None, help="Git repository path (used for --transport github-mcp)")
    p_relay.add_argument("--sync-repo", default=None, help="Optional sanitized sync GitHub repo owner/name")
    p_relay.add_argument("--allow-dirty", action="store_true", default=False, help="Allow dirty worktree in github-mcp non-secret checks")
    p_relay.add_argument("--warm-pool", action="store_true", default=False, help="Prefer persistent Warm Ego Lite Tab Pool daemon")
    p_relay.add_argument("--cold", action="store_true", default=False, help="Bypass warm pool and run isolated cold tab")
    p_relay.add_argument("--strict-warm-pool", action="store_true", default=False, help="Fail instead of falling back to cold tab if warm pool fails")
    p_relay.add_argument("--synthetic", action="store_true", help="Mark telemetry event as synthetic smoke/test")

    for run_name in ("run", "ask"):
        p_run = sub.add_parser(run_name, parents=[common], help="Single-process fast path: sanitize, relay via warm pool, archive, and release scoped lease")
        p_run.add_argument("prompt", nargs="?", default=None, help="Optional prompt text (alternative to --instructions)")
        p_run.add_argument("--type", default="research", choices=TASK_TYPES, help="Task category (default: research)")
        p_run.add_argument("--title", default=None, help="Short descriptive task title (auto-generated from prompt if omitted)")
        p_run.add_argument("--project", default=None, help="Repository directory to sanitize or inspect")
        p_run.add_argument("--files", action="append", nargs="+", default=None, help="Optional relative file paths under --project")
        p_run.add_argument("--diff", action="store_true", help="Include sanitized git status and diff")
        p_run.add_argument("--extra-context", default=None, help="Optional extra text/markdown file")
        p_run.add_argument("--from-brain", default=None, help="Extract sanitized <=24 KiB handoff from Antigravity brain session ID (or 'latest')")
        p_run.add_argument("--brain-max-kb", type=int, default=16, help="Max KB for --from-brain handoff packet (default: 16, cap: 24)")
        p_run.add_argument("--brain-turns", type=int, default=6, help="Recent user turns to include in --from-brain handoff (default: 6)")
        p_run.add_argument("--max-snapshot-kb", type=int, default=512, help="Max snapshot size in KB (default: 512)")
        p_run.add_argument("--model", default="4 Neon", help="Target Gemini model (default: 4 Neon)")
        p_run.add_argument("--thinking", default="High", help="Target thinking depth (default: High)")
        p_run.add_argument("--instructions", default=None, help="Task instructions for Gemini (or pass positional prompt)")
        p_run.add_argument("--mode", default="auto", choices=("auto", "ego-browser", "browser-harness", "cdp", "local-llm", "bundle"), help="Relay channel")
        p_run.add_argument("--transport", default="auto", choices=("auto", "inline", "bundle", "github-mcp"), help="Data-plane transport (default: auto)")
        p_run.add_argument("--writeback", default="dom", choices=("dom", "github"), help="Result writeback mode (default: dom)")
        p_run.add_argument("--git-remote", default=None, help="Optional git remote name (e.g. origin or fork) for --transport github-mcp")
        p_run.add_argument("--sync-repo", default=None, help="Optional sanitized sync GitHub repo owner/name")
        p_run.add_argument("--allow-dirty", action="store_true", default=False, help="Allow dirty non-secret tree for github-mcp")
        p_run.add_argument("--attach", default=None, help="Optional comma-separated extra files")
        p_run.add_argument("--tool-mode", default="", choices=("", "create_image"), help="Optional Web Gemini tool toggle")
        p_run.add_argument("--timeout", type=int, default=180, help="Relay timeout in seconds")
        p_run.add_argument("--cdp-url", default=DEFAULT_CDP_URL)
        p_run.add_argument("--llm-url", default=DEFAULT_LLM_URL)
        p_run.add_argument("--llm-model", default=DEFAULT_LLM_MODEL)
        p_run.add_argument("--gem-url", default=None)
        p_run.add_argument("--reuse-existing", action="store_true", default=False)
        p_run.add_argument("--no-launch", action="store_true", default=False)
        p_run.add_argument("--attach-existing", action="store_true", default=False)
        p_run.add_argument("--wait-allow", type=float, default=DEFAULT_WAIT_ALLOW_SECONDS)
        p_run.add_argument("--devtools-active-port-file", default=None)
        p_run.add_argument("--upload-timeout", type=float, default=DEFAULT_UPLOAD_TIMEOUT_SECONDS)
        p_run.add_argument("--debug-upload", action="store_true", default=False)
        p_run.add_argument("--gem-slots", action="store_true", default=False, help="Also update 06_GEM_SLOTS text files")
        p_run.add_argument("--async-sync", action="store_true", default=False, help="Queue Drive rclone sync asynchronously in sync_queue.jsonl")
        p_run.add_argument("--cold", action="store_true", default=False, help="Disable warm pool and use fresh browser page")
        p_run.add_argument("--strict-warm-pool", action="store_true", default=False, help="Do not fall back to cold tab")
        p_run.add_argument("--pool-size", type=int, default=None, help="Warm pool tab count if starting daemon")
        p_run.add_argument("--synthetic", action="store_true", help="Mark telemetry event as synthetic smoke/test")
        _add_telemetry_correlation_args(p_run)

    p_fan = sub.add_parser("fanout", parents=[common], help="Execute parallel batch of task specs across warm pool tabs with scoped task leases")
    p_fan.add_argument("--specs", required=True, help="Path to JSON array of task spec objects (or '-' for stdin)")
    p_fan.add_argument("--concurrency", type=int, default=2, help="Parallel worker threads / warm tabs (1..8, default: 2)")
    p_fan.add_argument("--model", default="4 Hydrogen", help="Default model for specs")
    p_fan.add_argument("--thinking", default="High", help="Default thinking level for specs")
    p_fan.add_argument("--mode", default="auto", choices=("auto", "ego-browser", "browser-harness", "cdp", "local-llm"))
    p_fan.add_argument("--transport", default="auto", choices=("auto", "inline", "bundle", "github-mcp"))
    p_fan.add_argument("--timeout", type=int, default=180)
    p_fan.add_argument("--reuse-existing", action="store_true", default=False, help="Require reusing an existing Chrome instance; never launch an isolated browser")
    p_fan.add_argument("--no-launch", action="store_true", default=False, help="Forbid launching any new Chrome instance")
    p_fan.add_argument("--attach-existing", action="store_true", default=False, help="Deprecated alias for --reuse-existing")
    p_fan.add_argument("--async-sync", action="store_true", default=False)
    p_fan.add_argument("--cold", action="store_true", default=False)
    p_fan.add_argument("--synthetic", action="store_true")

    p_daemon = sub.add_parser("daemon", parents=[common], help="Manage persistent Warm Ego Lite Tab Pool daemon")
    p_daemon.add_argument("action", choices=("start", "status", "stop", "reset"))
    p_daemon.add_argument("--sock", default=None)
    p_daemon.add_argument("--pool-size", type=int, default=None)
    p_daemon.add_argument("--idle-ttl", type=float, default=None)
    p_daemon.add_argument("--gemini-url", default=None)
    p_daemon.add_argument("--tab-id", default=None)
    p_daemon.add_argument("--keep-tabs", action="store_true", default=False)

    p_syncw = sub.add_parser("sync-worker", parents=[common], help="Inspect or flush asynchronous Drive sync_queue.jsonl")
    p_syncw.add_argument("action", choices=("run-once", "status"))

    p_ghpull = sub.add_parser("github-pull", parents=[common], help="Fetch and inspect an isolated agy-bridge/<taskId> GitHub MCP writeback branch")
    p_ghpull.add_argument("--task-id", required=True)
    p_ghpull.add_argument("--project", default=None)
    p_ghpull.add_argument("--git-remote", default=None)
    p_ghpull.add_argument("--no-fetch", action="store_true", default=False)
    p_ghpull.add_argument("--checkout", action="store_true", default=False)

    p_handoff = sub.add_parser("handoff", parents=[common], help="Generate a sanitized <=24 KiB HANDOFF.md packet from an Antigravity brain session")
    p_handoff.add_argument("--from-brain", default="latest", help="Antigravity conversation ID or 'latest' (default: latest)")
    p_handoff.add_argument("--project", default=None, help="Optional git repository path to include redacted git status/diff stat")
    p_handoff.add_argument("--max-kb", type=int, default=16, help="Max KB budget (default: 16, hard cap: 24)")
    p_handoff.add_argument("--brain-turns", type=int, default=6, help="Number of recent user turns to extract (default: 6)")
    p_handoff.add_argument("--out", default=None, help="Optional output file path (e.g. HANDOFF.md)")
    p_handoff.add_argument("--synthetic", action="store_true", default=False, help="Mark handoff telemetry event as synthetic")

    p_usage = sub.add_parser("usage", parents=[common], help="Query bridge invocation counts, token consumption, AGY savings, and auto-trigger funnel (`bridge-usage`)")
    p_usage.add_argument("--days", type=int, default=14, help="Lookback window in days (0 = all-time, default: 14)")
    p_usage.add_argument("--today", action="store_true", default=False, help="Show only today's usage and auto-triggers")
    p_usage.add_argument("--since", default=None, help="ISO-8601 start timestamp (inclusive) for exact-clock matching")
    p_usage.add_argument("--until", default=None, help="ISO-8601 end timestamp (exclusive) for exact-clock matching")
    p_usage.add_argument("--show-cost", action="store_true", default=False, help="Include optional legacy USD line in terminal summary")
    p_usage.add_argument("--include-synthetic", action="store_true", default=False, help="Include synthetic smoke/test events")
    p_usage.add_argument("--include-uncollected", action="store_true", default=False, help="Include uncollected relay/submit events")
    p_usage.add_argument("--model", default=None, help="Filter by Web Gemini / local model substring")
    p_usage.add_argument("--channel", default=None, help="Filter by channel substring (e.g. ego-browser, local-llm, github-mcp)")
    p_usage.add_argument("--task-type", default=None, help="Filter by task type (e.g. research, architecture)")
    p_usage.add_argument("--json", action="store_true", default=False, help="Emit structured JSON instead of terminal summary table")

    p_auto = sub.add_parser("autopilot", parents=[common], help="Toggle persistent background auto-offload autopilot (on | off | status)")
    p_auto.add_argument("action", choices=("on", "off", "status"), help="Autopilot action")
    p_auto.add_argument("--mode", default="advisory", choices=("advisory", "hybrid", "enforce", "shadow"), help="Guard mode when enabling autopilot (default: advisory)")
    p_auto.add_argument("--no-everyday", action="store_true", default=False, help="Disable everyday conversation auto-triggering")
    p_auto.add_argument("--no-bg-dispatch", action="store_true", default=False, help="Disable speculative background pre-dispatch")
    p_auto.add_argument("--no-warm", action="store_true", default=False, help="Do not pre-warm WarmPoolDaemon on enable")
    p_auto.add_argument("--stop-daemon", action="store_true", default=False, help="Also stop WarmPoolDaemon when disabling autopilot")
    p_auto.add_argument("--keep-mode", default=None, choices=("off", "shadow", "advisory"), help="Guard mode to retain when disabling autopilot")

    p_jobs = sub.add_parser("jobs", parents=[common], help="Inspect, wait for, or cancel background autopilot bridge jobs")
    p_jobs.add_argument("action", choices=("list", "status", "wait", "cancel"), help="Job queue action")
    p_jobs.add_argument("--job-id", default=None, help="Background job ID (for status|wait|cancel)")
    p_jobs.add_argument("--status", default=None, choices=("queued", "running", "done", "error", "cancelled"), help="Filter list by status")
    p_jobs.add_argument("--limit", type=int, default=20, help="Max jobs returned by list (default: 20)")
    p_jobs.add_argument("--timeout", type=float, default=90.0, help="Max seconds to wait for completion (default: 90)")
    p_jobs.add_argument("--include-result", action="store_true", default=False, help="Include full result_text in status output")

    p_submit = sub.add_parser("submit", parents=[common], help="Atomically write external result to 02_OUTBOX")
    p_submit.add_argument("--task-id", required=True, help="Task ID")
    p_submit.add_argument("--file", default=None, help="Path to result markdown file, or '-' for stdin")
    p_submit.add_argument("--clipboard", action="store_true", default=False, help="Read result markdown from X11/Wayland clipboard")
    p_submit.add_argument("--synthetic", action="store_true", help="Mark telemetry event as synthetic smoke/test")

    p_pull_doc = sub.add_parser("pull-doc", parents=[common], help="Pull Web Gemini Export-to-Docs Google Doc as Markdown")
    p_pull_doc.add_argument("--task-id", required=True, help="Task ID to associate with pulled result")
    p_pull_doc.add_argument("--doc-name", default=None, help="Optional substring to match Google Doc title")
    p_pull_doc.add_argument("--latest", action="store_true", default=False, help="Pick newest .md-exportable Google Doc")
    p_pull_doc.add_argument("--search-root", default=None, help="Override Drive directory to search (default: 02_OUTBOX then Drive root)")
    p_pull_doc.add_argument("--collect", action="store_true", default=False, help="Immediately archive and release lease after pulling")
    p_pull_doc.add_argument("--allow-unmatched-header", action="store_true", default=False, help="Allow pulling doc even if '# Result: <taskId>' header is missing")
    p_pull_doc.add_argument("--synthetic", action="store_true", help="Mark telemetry event as synthetic smoke/test")

    p_collect = sub.add_parser("collect", parents=[common], help="Verify result, archive task, update MANIFEST, release lease")
    p_collect.add_argument("--task-id", required=True, help="Task ID")
    p_collect.add_argument("--min-chars", type=int, default=1, help="Minimum non-whitespace chars in result")
    p_collect.add_argument("--synthetic", action="store_true", help="Mark telemetry event as synthetic smoke/test")
    _add_telemetry_correlation_args(p_collect)

    sub.add_parser("stats", parents=[common], help="Print offloaded task & token savings summary")

    p_browser = sub.add_parser("browser", parents=[common], help="Inspect, connect to existing Chrome, or manage isolated Chrome CDP browser")
    p_browser.add_argument("action", choices=("start", "status", "connect", "stop"), help="Browser lifecycle action")
    p_browser.add_argument("--port", type=int, default=web_relay.DEFAULT_CDP_PORT, help=f"CDP port (default: {web_relay.DEFAULT_CDP_PORT})")
    p_browser.add_argument("--headless", action="store_true", default=False, help="Launch Chrome headless (only for non-interactive checks)")
    p_browser.add_argument("--profile-dir", default=None, help="Override isolated Chrome user-data-dir")
    p_browser.add_argument("--url", default=web_relay.DEFAULT_GEMINI_URL, help="Initial URL on start")
    p_browser.add_argument("--cdp-url", default=None, help="Override CDP URL for status/connect check")
    p_browser.add_argument("--wait-allow", type=float, default=DEFAULT_WAIT_ALLOW_SECONDS, help=f"Seconds to wait for Chrome Allow authorization during connect [1, 300] (default: {int(DEFAULT_WAIT_ALLOW_SECONDS)})")
    p_browser.add_argument("--devtools-active-port-file", default=None, help="Optional path to Chrome DevToolsActivePort file")

    p_watch = sub.add_parser("watch", parents=[common], help="Poll 02_OUTBOX and auto-collect completed results")
    p_watch.add_argument("--once", action="store_true", default=False, help="Run a single poll cycle and exit")
    p_watch.add_argument("--interval", type=int, default=60, help="Polling interval in seconds (default: 60)")
    p_watch.add_argument("--min-chars", type=int, default=1, help="Minimum non-whitespace chars per result")
    p_watch.add_argument("--max-cycles", type=int, default=0, help="Optional max cycles before exiting (0 = unlimited)")
    p_watch.add_argument("--synthetic", action="store_true", help="Mark collected telemetry events as synthetic")

    p_analytics = sub.add_parser("analytics", parents=[common], help="Inspect telemetry, Before/After baseline, and X drafts")
    p_analytics.add_argument("--days", type=int, default=14, help="Lookback window in days (default: 14)")
    p_analytics.add_argument("--since", default=None, help="ISO-8601 start timestamp (inclusive) for exact-clock event matching")
    p_analytics.add_argument("--until", default=None, help="ISO-8601 end timestamp (exclusive) for exact-clock event matching")
    p_analytics.add_argument("--complete-days-only", action="store_true", default=False, help="Exclude incomplete today row from before/after daily aggregation")
    p_analytics.add_argument("--show-cost", action="store_true", default=False, help="Include optional legacy USD estimates in Markdown/HTML output")
    p_analytics.add_argument(
        "--format",
        default="json",
        choices=("json", "md", "html", "x-thread", "all"),
        help="Output format (default: json)",
    )
    p_analytics.add_argument("--refresh", action="store_true", default=False, help="Regenerate telemetry reports and HTML dashboard")
    p_analytics.add_argument("--include-synthetic", action="store_true", default=False, help="Include synthetic test events")
    p_analytics.add_argument("--init-baseline", action="store_true", default=False, help="Freeze baseline_before_bridge.json")
    p_analytics.add_argument("--force", action="store_true", default=False, help="Overwrite existing frozen baseline when --init-baseline")
    p_analytics.add_argument("--html-out", default=None, help="Optional HTML dashboard output path")

    p_mount = sub.add_parser("mount", parents=[common], help="Mount Drive bus via rclone mount --daemon")
    p_mount.add_argument("--dir", default=None, help=f"Mount point (default: {DEFAULT_MOUNT_DIR})")

    p_umount = sub.add_parser("umount", parents=[common], help="Unmount Drive bus")
    p_umount.add_argument("--dir", default=None, help=f"Mount point (default: {DEFAULT_MOUNT_DIR})")

    guard_ops.register_guard_subparser(sub, parents=[common])

    try:
        import dx_ops  # type: ignore[import-not-found]
    except ImportError:
        dx_ops = None  # type: ignore[assignment]
    if dx_ops is not None and hasattr(dx_ops, "register_dx_subparsers"):
        dx_ops.register_dx_subparsers(sub, [common])

    return parser


def cmd_dx(args: argparse.Namespace) -> Any:
    try:
        import dx_ops  # type: ignore[import-not-found]
    except ImportError as exc:
        raise BridgeError(f"dx_ops module is not available: {exc}") from exc
    try:
        return dx_ops.dispatch_dx_args(args)
    except BridgeError:
        raise
    except Exception as exc:
        raise BridgeError(str(exc)) from exc


def _flatten_files_arg(raw_files: Optional[Sequence[Any]]) -> Optional[List[str]]:
    if not raw_files:
        return None
    flat: List[str] = []
    for group in raw_files:
        if isinstance(group, (list, tuple)):
            flat.extend(str(item) for item in group)
        else:
            flat.append(str(group))
    return flat


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "subcommand", None) in ("pack", "run", "ask"):
        args.files = _flatten_files_arg(getattr(args, "files", None))

    handlers = {
        "init": cmd_init,
        "status": cmd_status,
        "unlock": cmd_unlock,
        "pack": cmd_pack,
        "relay": cmd_relay,
        "run": cmd_run,
        "ask": cmd_run,
        "fanout": cmd_fanout,
        "daemon": cmd_daemon,
        "sync-worker": cmd_sync_worker,
        "github-pull": cmd_github_pull,
        "handoff": cmd_handoff,
        "usage": cmd_usage,
        "autopilot": cmd_autopilot,
        "jobs": cmd_jobs,
        "submit": cmd_submit,
        "pull-doc": cmd_pull_doc,
        "collect": cmd_collect,
        "stats": cmd_stats,
        "browser": cmd_browser,
        "watch": cmd_watch,
        "analytics": cmd_analytics,
        "guard": cmd_guard,
        "setup": cmd_dx,
        "doctor": cmd_dx,
        "mount": cmd_mount,
        "umount": cmd_umount,
    }
    try:
        result = handlers[args.subcommand](args)
        if isinstance(result, str):
            print(result, end="" if result.endswith("\n") else "\n")
        elif (
            isinstance(result, dict)
            and isinstance(result.get("human_summary"), str)
            and result["human_summary"].strip()
            and not getattr(args, "json", False)
        ):
            summary = result["human_summary"]
            print(summary, end="" if summary.endswith("\n") else "\n")
        else:
            print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    except BridgeError as exc:
        print(json.dumps({"status": "ERROR", "error": str(exc)}, indent=2, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
