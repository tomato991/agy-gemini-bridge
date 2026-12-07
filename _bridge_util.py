"""Zero-dependency stdlib primitives shared across agy-gemini-bridge modules.

Design invariants:
- Imports ONLY Python standard library modules (no internal repo imports) so
  hot entrypoints (`agy_guard.py`, `mcp_server.py`, `fast_cli.py`, `pool_router.py`)
  stay free of circular imports and eager startup bloat.
- Every file mutation uses same-directory temp file + atomic `os.replace`.
- JSONL reading (`iter_jsonl`) and tail coalescing (`append_jsonl_coalesced`)
  operate in O(1) memory regardless of total file size.
"""

from __future__ import annotations

import contextlib
import errno
import functools
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple, Union

fcntl = msvcrt = None  # type: ignore[assignment]
with contextlib.suppress(ImportError):
    import fcntl  # type: ignore[import-not-found,no-redef]
if fcntl is None:
    with contextlib.suppress(ImportError):
        import msvcrt  # type: ignore[import-not-found,no-redef]

PathLike = Union[str, os.PathLike]
DEFAULT_BRIDGE_ROOT = Path("~/.local/share/agy-gemini-bridge/bridge_work")

_LOCAL_TZ: Any = None
_LARGE_SCOPES = frozenset({"bundle", "files", "diff", "github-mcp", "files_and_diff", "full_inbox"})
_COALESCE_TAIL_BYTES = 16384
_COALESCE_MAX_TAIL_LINES = 16
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_ACCOUNT_INDEX_RE = re.compile(r"/u/(\d+)(?:/|$|\?|#)")
_INCOMPRESSIBLE_EXTS = frozenset({
    ".gz", ".bz2", ".xz", ".zst", ".zip", ".7z", ".png", ".jpg", ".jpeg",
    ".webp", ".gif", ".avif", ".mp4", ".mov", ".webm", ".mp3", ".pdf", ".woff2",
})
_GIT_SAFE_PREFIX = (
    "git", "-c", "protocol.ext.allow=never", "-c", "diff.external=", "-c", "core.fsmonitor=false",
)

def uuid4_hex() -> str:
    """Return 32-char RFC-4122 v4 hex UUID using os.urandom (avoids slow `import uuid`)."""
    b = bytearray(os.urandom(16))
    b[6] = (b[6] & 0x0F) | 0x40
    b[8] = (b[8] & 0x3F) | 0x80
    return b.hex()

def uuid4_str() -> str:
    """Return canonical dashed RFC-4122 v4 UUID string without importing `uuid`."""
    h = uuid4_hex()
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"

def _open_excl_0600(path: PathLike) -> int:
    fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    if hasattr(os, "fchmod"):
        with contextlib.suppress(OSError):
            os.fchmod(fd, 0o600)
    return fd

def _write_and_close_fd(fd: int, data: bytes, unlink_path: str, fsync: bool = False) -> None:
    closed = False
    try:
        with os.fdopen(fd, "wb") as fh:
            closed = True
            fh.write(data)
            fh.flush()
            if fsync:
                os.fsync(fh.fileno())
    except BaseException:
        if not closed:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(unlink_path)
        raise

def _atomic_write_bytes(
    path: PathLike, data: bytes, mode: Optional[int] = None, *,
    dir_mode: Optional[int] = None, fsync: bool = True, mtime: Optional[Tuple[float, float]] = None,
) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if dir_mode is not None:
        with contextlib.suppress(OSError):
            os.chmod(target.parent, dir_mode)
    tmp_path, fd = "", None
    for _ in range(16):
        cand = str(target.parent / f".{target.name}.{os.getpid()}.{uuid4_hex()[:8]}.tmp")
        try:
            fd, tmp_path = _open_excl_0600(cand), cand
            break
        except FileExistsError:
            continue
    if fd is None:
        raise FileExistsError(f"Unable to allocate unique temp file for {target}")
    if mode is not None and mode != 0o600:
        with contextlib.suppress(OSError):
            os.chmod(tmp_path, mode)
    _write_and_close_fd(fd, data, tmp_path, fsync=fsync)
    try:
        if mtime is not None:
            os.utime(tmp_path, mtime)
        os.replace(tmp_path, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        raise

def _atomic_write_text(
    path: PathLike, content: str, mode: Optional[int] = None, *,
    dir_mode: Optional[int] = None, encoding: str = "utf-8", fsync: bool = True,
) -> None:
    """Write text atomically to `path` via a same-directory temporary file."""
    _atomic_write_bytes(path, content.encode(encoding), mode=mode, dir_mode=dir_mode, fsync=fsync)

def atomic_write_text_0600(path: PathLike, content: str, fsync: bool = False, *, encoding: str = "utf-8") -> None:
    """Write UTF-8 text atomically via O_CREAT|O_EXCL 0o600 sibling tempfile."""
    _atomic_write_bytes(path, content.encode(encoding), mode=0o600, fsync=fsync)

def write_secret_excl_0600(path: PathLike, content: str, *, encoding: str = "utf-8") -> None:
    """Create initial secret file fail-closed with O_CREAT|O_EXCL (0o600); raises FileExistsError if present."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    _write_and_close_fd(_open_excl_0600(target), content.encode(encoding), str(target), fsync=False)

def make_atomic_text_writer(default_mode: Optional[int] = 0o600, *, fsync: bool = True):
    """Return an `_atomic_write_text`-compatible callable supporting optional positional `mode`."""
    def _writer(path: PathLike, text: str, mode: Optional[int] = default_mode) -> None:
        _atomic_write_text(path, text, mode=mode, fsync=fsync)
    return _writer

def _atomic_write_json(
    path: PathLike, payload: Any, *, indent: Optional[int] = 2, ensure_ascii: bool = False,
    sort_keys: bool = False, mode: Optional[int] = None, dir_mode: Optional[int] = None, fsync: bool = True,
) -> None:
    """Serialize `payload` as UTF-8 JSON and replace `path` atomically."""
    _atomic_write_text(
        path, json.dumps(payload, indent=indent, ensure_ascii=ensure_ascii, sort_keys=sort_keys) + "\n",
        mode=mode, dir_mode=dir_mode, fsync=fsync,
    )

def flock_exclusive(fd: int, *, nonblocking: bool = False) -> None:
    """Acquire an advisory exclusive file lock across POSIX (`fcntl`) and Windows (`msvcrt`)."""
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0))
    elif msvcrt is not None:
        pos = os.lseek(fd, 0, os.SEEK_CUR)
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK if nonblocking else msvcrt.LK_LOCK, 1)
        finally:
            with contextlib.suppress(OSError):
                os.lseek(fd, pos, os.SEEK_SET)

def flock_unlock(fd: int) -> None:
    """Release an advisory file lock across POSIX (`fcntl`) and Windows (`msvcrt`)."""
    if fcntl is not None:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
    elif msvcrt is not None:
        with contextlib.suppress(OSError):
            pos = os.lseek(fd, 0, os.SEEK_CUR)
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            os.lseek(fd, pos, os.SEEK_SET)

def _utc_now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

def _local_today_str() -> str:
    return time.strftime("%Y-%m-%d", time.localtime())

def _home_dir() -> Path:
    return Path(os.path.expanduser("~"))

def resolve_bridge_root(explicit: Optional[PathLike] = None) -> Path:
    """Resolve canonical bridge_work directory from explicit arg, env, or default."""
    raw = (
        (str(explicit).strip() if explicit is not None else "")
        or os.environ.get("AGY_GEMINI_BRIDGE_ROOT", "").strip()
        or os.environ.get("AGY_BRIDGE_ROOT", "").strip()
        or str(DEFAULT_BRIDGE_ROOT)
    )
    return Path(raw).expanduser().resolve()

def load_guard_config_file(path: Optional[PathLike] = None) -> Dict[str, Any]:
    """Read guard.json safely as a raw dict (returns {} on missing/corrupt file)."""
    cfg_path = Path(path) if path is not None else (_home_dir() / ".config" / "agy-gemini-bridge" / "guard.json")
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {}
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}

def validate_task_id(task_id: str) -> str:
    """Validate task_id against strict allowlist to block traversal and path anomalies."""
    if not isinstance(task_id, str) or not task_id:
        raise ValueError("Invalid task_id: must be a non-empty string")
    if ".." in task_id or "/" in task_id or "\\" in task_id:
        raise ValueError(f"Invalid task_id (path traversal rejected): {task_id!r}")
    if not _TASK_ID_RE.match(task_id):
        raise ValueError(f"Invalid task_id {task_id!r}: must match ^[A-Za-z0-9][A-Za-z0-9_.-]{{0,127}}$")
    return task_id

def safe_git_argv(args: Sequence[str]) -> List[str]:
    """Prepend hardened git -c flags and reject --pathspec-from-file / --output flags."""
    out = list(_GIT_SAFE_PREFIX)
    items = list(args[1:] if args and args[0] == "git" else args)
    skip_next, subcmd_pos = False, None
    for arg in items:
        s = str(arg)
        if s == "--pathspec-from-file" or s.startswith("--pathspec-from-file=") or s == "--output" or s.startswith("--output="):
            raise ValueError(f"Disallowed git flag: {s!r}")
        if skip_next:
            skip_next = False
        elif subcmd_pos is None:
            if s in ("-C", "-c", "--git-dir", "--work-tree", "--namespace"):
                skip_next = True
            elif not s.startswith("-"):
                subcmd_pos = (s, len(out))
        out.append(s)
    # Neutralize `diff.external=` empty-command failure when running `git diff`.
    if subcmd_pos is not None and subcmd_pos[0] == "diff" and "--no-ext-diff" not in out[subcmd_pos[1] + 1 :]:
        out.insert(subcmd_pos[1] + 1, "--no-ext-diff")
    return out

def git_ceiling_env(repo_root: PathLike, base_env: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """Return env with GIT_CEILING_DIRECTORIES set to parent of realpath(repo_root)."""
    env = dict(os.environ if base_env is None else base_env)
    env["GIT_CEILING_DIRECTORIES"] = os.path.dirname(os.path.realpath(str(repo_root)))
    return env

def _ensure_secure_dir(path: PathLike) -> None:
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(p, 0o700)

def _fmt_int(val: Optional[float]) -> str:
    return "N/A" if val is None else f"{int(round(val)):,}"

def _loopback_opener() -> Any:
    """Build a urllib opener bypassing HTTP(S) proxy env vars for loopback calls."""
    import urllib.request
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))

def _playwright_available() -> bool:
    try:
        import playwright.sync_api  # noqa: F401
        return True
    except ImportError:
        return False

def _env_pos_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if raw:
        with contextlib.suppress(ValueError):
            if int(raw) >= 1:
                return int(raw)
    return default

def _resolve_funnel_max_bytes(default: int = 15 * 1024 * 1024) -> int:
    return _env_pos_int("AGY_GUARD_FUNNEL_MAX_BYTES", default)

def _resolve_funnel_max_archives(default: int = 5) -> int:
    return _env_pos_int("AGY_GUARD_FUNNEL_MAX_ARCHIVES", default)

def _rotate_funnel_if_needed(funnel_path: PathLike, max_bytes: int, max_archives: Optional[int] = None) -> None:
    base_str = str(funnel_path)
    with contextlib.suppress(FileNotFoundError):
        if os.path.getsize(base_str) < max_bytes:
            return
        keep = max_archives if max_archives is not None else _resolve_funnel_max_archives()
        if os.path.lexists(f"{base_str}.{keep}"):
            os.unlink(f"{base_str}.{keep}")
        for idx in range(keep - 1, 0, -1):
            if os.path.lexists(f"{base_str}.{idx}"):
                os.replace(f"{base_str}.{idx}", f"{base_str}.{idx + 1}")
        if os.path.lexists(base_str):
            os.replace(base_str, f"{base_str}.1")

def _devtools_active_port_candidates(
    *, platform: Optional[str] = None, home_dir: Optional[PathLike] = None,
    wsl_users_root: Optional[PathLike] = None, include_override: bool = True,
) -> List[str]:
    """Return candidate Chrome/Chromium/Brave/Edge DevToolsActivePort paths on macOS, Linux, WSL2, and Windows."""
    if include_override and os.environ.get("AGY_BRIDGE_DEVTOOLS_ACTIVE_PORT", "").strip():
        return [os.path.expanduser(os.environ["AGY_BRIDGE_DEVTOOLS_ACTIVE_PORT"].strip())]
    plat, home = (platform or sys.platform), (str(home_dir) if home_dir is not None else os.path.expanduser("~"))
    if plat == "darwin":
        base = os.path.join(home, "Library", "Application Support")
        return [os.path.join(base, *r, "DevToolsActivePort") for r in (("Google", "Chrome"), ("Google", "Chrome Canary"), ("Google", "Chrome Beta"), ("Chromium",), ("BraveSoftware", "Brave-Browser"))]
    if plat == "win32":
        base = os.environ.get("LOCALAPPDATA", "").strip() or os.path.join(home, "AppData", "Local")
        return [os.path.join(base, *r, "User Data", "DevToolsActivePort") for r in (("Google", "Chrome"), ("Google", "Chrome SxS"), ("Chromium",), ("Microsoft", "Edge"), ("BraveSoftware", "Brave-Browser"))]
    cfg = os.path.join(home, ".config")
    cands = [os.path.join(cfg, *p, "DevToolsActivePort") for p in (("google-chrome",), ("google-chrome-beta",), ("google-chrome-unstable",), ("chromium",), ("BraveSoftware", "Brave-Browser"))]
    cands.insert(4, os.path.join(home, "snap", "chromium", "common", "chromium", "DevToolsActivePort"))
    users_root = Path(wsl_users_root) if wsl_users_root is not None else Path("/mnt/c/Users")
    if users_root.is_dir():
        with contextlib.suppress(OSError):
            cands.extend(
                str(u / "AppData" / "Local" / "Google" / "Chrome" / "User Data" / "DevToolsActivePort")
                for u in sorted(users_root.iterdir())
                if u.is_dir() and u.name.lower() not in {"public", "default", "default user", "all users"}
            )
    return cands

def _compact_funnel_jsonl(funnel_path: Path, dry_run: bool) -> Dict[str, Any]:
    t_before, out_rows, last_idx, rows_before = funnel_path.stat().st_size, [], {}, 0
    for obj in iter_jsonl(funnel_path):
        rows_before += 1
        if obj.get("action") == "would_deny" and obj.get("reason"):
            k = ("would_deny", obj.get("reason"), obj.get("session_hash"), obj.get("event_type"))
            ep = _parse_iso_epoch(obj.get("ts") or obj.get("ts_utc")) or 0.0
            prev = last_idx.get(k)
            if prev is not None and 0.0 <= (ep - prev[1]) <= 300.0:
                row = out_rows[prev[0]]
                row["suppressed_count"] = int(row.get("suppressed_count") or 0) + 1 + int(obj.get("suppressed_count") or 0)
                row["last_seen_ts"] = obj.get("last_seen_ts") or obj.get("ts") or obj.get("ts_utc")
                continue
            last_idx[k] = (len(out_rows), ep)
        out_rows.append(obj)
    encoded = "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in out_rows)
    enc_bytes = len(encoded.encode("utf-8"))
    if not dry_run and enc_bytes < t_before:
        _atomic_write_text(funnel_path, encoded)
    return {
        "compacted": True, "rows_before": rows_before, "rows_after": len(out_rows),
        "bytes_before": t_before, "bytes_after": enc_bytes, "bytes_saved": max(0, t_before - enc_bytes),
    }

def gc_bridge_storage(
    bridge_root: PathLike, *, archive_days: float = 7.0, compact_telemetry: bool = False,
    telemetry_dir: Optional[PathLike] = None, dry_run: bool = False, min_compress_bytes: int = 1024,
) -> Dict[str, Any]:
    """Losslessly gzip aged 03_ARCHIVE text files and optionally coalesce advisory telemetry."""
    import gzip as _gzip
    import hashlib

    root = Path(bridge_root).resolve()
    archive_root, cutoff_ts = root / "03_ARCHIVE", time.time() - max(0.0, float(archive_days)) * 86400.0
    comp_n = skip_n = incomp_n = b_before = b_after = 0
    if archive_root.is_dir():
        for p in sorted(archive_root.rglob("*")):
            if not p.is_file() or p.name.endswith(".tmp"):
                continue
            if p.suffix.lower() in _INCOMPRESSIBLE_EXTS:
                incomp_n += 1
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_mtime > cutoff_ts or st.st_size < min_compress_bytes:
                skip_n += 1
                continue
            raw = p.read_bytes()
            gz_bytes = _gzip.compress(raw, compresslevel=9)
            if len(gz_bytes) >= len(raw):
                incomp_n += 1
                continue
            b_before += st.st_size
            if not dry_run:
                if hashlib.sha256(_gzip.decompress(gz_bytes)).hexdigest() != hashlib.sha256(raw).hexdigest():
                    raise RuntimeError(f"gc integrity mismatch for {p}")
                _atomic_write_bytes(Path(f"{p}.gz"), gz_bytes, fsync=False, mtime=(st.st_atime, st.st_mtime))
                p.unlink()
            comp_n, b_after = comp_n + 1, b_after + len(gz_bytes)

    funnel_path = (Path(telemetry_dir) if telemetry_dir is not None else (root.parent / "telemetry")) / "guard_funnel.jsonl"
    t_stats = _compact_funnel_jsonl(funnel_path, dry_run) if (compact_telemetry and funnel_path.is_file()) else {
        "compacted": False, "rows_before": 0, "rows_after": 0, "bytes_before": 0, "bytes_after": 0,
    }
    return {
        "status": "OK", "command": "gc", "dry_run": bool(dry_run), "archive_days": float(archive_days),
        "compressed_files": comp_n, "skipped_files": skip_n, "skipped_incompressible": incomp_n,
        "bytes_before": b_before, "bytes_after": b_after, "bytes_saved": max(0, b_before - b_after),
        "compression_ratio": round(b_before / max(1, b_after), 2) if b_before > 0 else 1.0, "telemetry": t_stats,
    }

def _is_flock_held(lock_path: PathLike) -> bool:
    """Return True iff another process currently holds an advisory flock on `lock_path`."""
    p = Path(lock_path)
    if (fcntl is None and msvcrt is None) or not p.exists():
        return False
    fd: Optional[int] = None
    try:
        fd = os.open(str(p), os.O_RDONLY if fcntl is not None else os.O_RDWR)
        try:
            flock_exclusive(fd, nonblocking=True)
        except OSError as exc:
            if fcntl is None or exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                return True
            os.close(fd)
            fd = os.open(str(p), os.O_RDWR)
            try:
                flock_exclusive(fd, nonblocking=True)
            except OSError as exc2:
                return exc2.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK)
        flock_unlock(fd)
        return False
    except OSError:
        return False
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)

def _pid_alive(pid: Any) -> bool:
    """Return True if positive integer `pid` corresponds to an existing OS process."""
    try:
        p = int(pid)
        if p <= 0:
            return False
        os.kill(p, 0)
        return True
    except (TypeError, ValueError):
        return False
    except OSError as exc:
        return isinstance(exc, PermissionError)

@functools.lru_cache(maxsize=4096)
def _parse_iso_epoch_cached(raw: str) -> Optional[float]:
    global _LOCAL_TZ
    from datetime import datetime

    s = raw.strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith("Z") else s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        if _LOCAL_TZ is None:
            _LOCAL_TZ = datetime.now().astimezone().tzinfo
        dt = dt.replace(tzinfo=_LOCAL_TZ)
    return dt.timestamp()

def _parse_iso_epoch(val: Any) -> Optional[float]:
    """Parse an ISO-8601 timestamp string into POSIX epoch seconds (LRU cached)."""
    return _parse_iso_epoch_cached(str(val)) if val else None

def classify_task_scenario(task: Mapping[str, Any]) -> str:
    """Classify an offload task into `large_file_or_diff` vs `short_deep_analysis_or_design`."""
    scope = str(task.get("input_scope") or "").strip().lower()
    raw_in, raw_bytes = int(task.get("raw_input_tokens_est") or 0), int(task.get("raw_input_bytes") or 0)
    note = str(task.get("note") or "").lower()
    if (
        scope in _LARGE_SCOPES or "transport=bundle" in note or "transport=github-mcp" in note
        or (raw_in >= 4000 and raw_bytes >= 12000) or raw_bytes >= 20000
    ):
        return "large_file_or_diff"
    if scope == "prompt_only":
        return "short_deep_analysis_or_design"
    return "large_file_or_diff" if int(task.get("bundle_tokens_est") or 0) > 0 else "short_deep_analysis_or_design"

def iter_jsonl(path: PathLike) -> Iterator[Dict[str, Any]]:
    """Stream JSON objects line-by-line in O(1) memory, skipping corrupt/non-dict lines."""
    p = Path(path)
    if not p.is_file():
        return
    with contextlib.suppress(OSError), p.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if line.strip():
                with contextlib.suppress(ValueError):
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        yield obj

def _row_epoch(row: Mapping[str, Any]) -> Optional[float]:
    raw_ep = row.get("ts_epoch")
    if isinstance(raw_ep, (int, float)):
        return float(raw_ep)
    for k in ("ts_utc", "ts"):
        ep = _parse_iso_epoch(row.get(k))
        if ep is not None:
            return ep
    return None

def _row_matches_key(row: Mapping[str, Any], key: Tuple[Any, ...]) -> bool:
    if len(key) == 3:
        return row.get("action") == key[0] and row.get("reason") == key[1] and row.get("session_hash") == key[2]
    sig = row.get("_coalesce_key")
    return isinstance(sig, list) and tuple(sig) == key

def append_jsonl_coalesced(
    path: PathLike, event: Dict[str, Any], *, coalesce_key: Optional[Tuple[Any, ...]] = None,
    window_s: float = 60.0, lock_path: Optional[PathLike] = None, max_tail_lines: int = _COALESCE_MAX_TAIL_LINES,
) -> bool:
    """Append `event` to JSONL `path`, coalescing repeats within a bounded O(1) EOF tail window."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lpath = Path(lock_path) if lock_path is not None else target.parent / f".{target.name}.lock"
    ev_ep, lfd = (_row_epoch(event) or time.time()), os.open(str(lpath), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        flock_exclusive(lfd, nonblocking=False)
        if coalesce_key is not None and window_s > 0 and target.is_file() and target.stat().st_size > 0:
            read_from = max(0, target.stat().st_size - _COALESCE_TAIL_BYTES)
            with target.open("r+b") as fh:
                fh.seek(read_from)
                chunk, prefix_len = fh.read(), 0
                if read_from > 0:
                    nl = chunk.find(b"\n")
                    prefix_len, chunk = ((nl + 1, chunk[nl + 1 :]) if nl >= 0 else (0, b""))
                raw_lines = chunk.splitlines(keepends=True) if chunk else []
                for idx in range(len(raw_lines) - 1, max(0, len(raw_lines) - max(1, int(max_tail_lines))) - 1, -1):
                    if not raw_lines[idx].strip():
                        continue
                    try:
                        obj = json.loads(raw_lines[idx].decode("utf-8", errors="replace"))
                    except ValueError:
                        continue
                    if not isinstance(obj, dict) or not _row_matches_key(obj, coalesce_key):
                        continue
                    row_ep = _row_epoch(obj)
                    if row_ep is not None and 0.0 <= (ev_ep - row_ep) <= window_s:
                        obj["suppressed_count"] = int(obj.get("suppressed_count") or 0) + 1
                        obj["last_seen_ts"] = event.get("ts") or event.get("ts_utc")
                        raw_lines[idx] = (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
                        new_tail, write_pos = b"".join(raw_lines), read_from + prefix_len
                        fh.seek(write_pos)
                        fh.write(new_tail)
                        fh.truncate(write_pos + len(new_tail))
                        fh.flush()
                        return True
        out_event = dict(event)
        if coalesce_key is not None and len(coalesce_key) != 3:
            out_event["_coalesce_key"] = list(coalesce_key)
        with target.open("ab") as fh:
            fh.write((json.dumps(out_event, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
            fh.flush()
        return False
    finally:
        flock_unlock(lfd)
        with contextlib.suppress(OSError):
            os.close(lfd)

def build_local_llm_headers(
    api_key_env: Optional[str] = None, *, api_key: Optional[str] = None,
    content_type_json: bool = True, extra_headers: Optional[Mapping[str, str]] = None,
) -> Dict[str, str]:
    """Construct HTTP headers for local OpenAI-compatible endpoints without persisting secrets."""
    headers: Dict[str, str] = {"Content-Type": "application/json"} if content_type_json else {}
    headers.update({str(k): str(v) for k, v in (extra_headers or {}).items() if k and v is not None})
    secret = (api_key or "").strip() or (os.environ.get(str(api_key_env).strip(), "").strip() if api_key_env and str(api_key_env).strip() else "")
    if secret:
        headers["Authorization"] = f"Bearer {secret}"
    return headers

def _extract_account_index(url: Any) -> Optional[int]:
    """Extract numeric `/u/<index>` Google account index from a Gemini URL when present."""
    m = _ACCOUNT_INDEX_RE.search(str(url or "").strip())
    return int(m.group(1)) if m else None

def _probe_tcp_loopback(port: int, timeout: float = 0.25) -> bool:
    """Return True if a TCP loopback socket accepts connections on `127.0.0.1:<port>`."""
    import socket

    if not (1 <= port <= 65535):
        return False
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False

def _parse_proc_stat_entry(stat_path: str) -> Optional[Tuple[str, int, str]]:
    """Return `(comm, ppid, starttime_ticks)` from `/proc/<pid>/stat` or None."""
    try:
        raw = Path(stat_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    lp, rp = raw.find("("), raw.rfind(")")
    rest = raw[rp + 1 :].split() if lp >= 0 and rp > lp else []
    if len(rest) <= 19:
        return None
    with contextlib.suppress(ValueError):
        if rest[19].strip():
            return raw[lp + 1 : rp], int(rest[1]), rest[19].strip()
    return None

def _parse_proc_cmdline_conversation(cmdline_path: str) -> Optional[str]:
    """Extract `--conversation=<uuid>` or `--conversation <uuid>` from `/proc/<pid>/cmdline`."""
    try:
        raw = Path(cmdline_path).read_bytes()
    except OSError:
        return None
    args = [part.decode("utf-8", errors="ignore").strip() for part in raw.split(b"\x00")] if raw else []
    for idx, arg in enumerate(args):
        if arg.startswith("--conversation="):
            return arg.split("=", 1)[1].strip() or None
        if arg == "--conversation" and idx + 1 < len(args):
            return args[idx + 1].strip() or None
    return None

def _resolve_agy_ancestor_identity(*, proc_root: Optional[str] = "/proc") -> Tuple[int, str, Optional[str]]:
    """Walk up `/proc/<pid>/stat` up to 6 hops to find nearest `agy*` ancestor."""
    root, ppid = ("/proc" if proc_root is None else proc_root), os.getppid()
    if not root or not os.path.isdir(root):
        return ppid, "noproc", None
    cur_pid, direct_info, visited = ppid, None, set()
    for hop in range(6):
        if cur_pid <= 1 or cur_pid in visited:
            break
        visited.add(cur_pid)
        stat_info = _parse_proc_stat_entry(os.path.join(root, str(cur_pid), "stat"))
        if stat_info is None:
            break
        comm, next_ppid, starttime = stat_info
        conv_id = _parse_proc_cmdline_conversation(os.path.join(root, str(cur_pid), "cmdline"))
        if hop == 0:
            direct_info = (cur_pid, starttime, conv_id)
        if comm.startswith("agy"):
            return cur_pid, starttime, conv_id
        cur_pid = next_ppid
    return direct_info if direct_info is not None else (ppid, "noproc", None)

def make_ancestor_resolver(get_proc_root: Any) -> Any:
    """Bind `_resolve_agy_ancestor_identity` to a module-level `_PROC_ROOT` getter for testability."""
    def _bound(*, proc_root: Optional[str] = None) -> Tuple[int, str, Optional[str]]:
        return _resolve_agy_ancestor_identity(proc_root=get_proc_root() if proc_root is None else proc_root)
    return _bound

def allocate_waterfill_budgets(sizes: Sequence[int], total_budget: int) -> List[int]:
    """Allocate `total_budget` across `sizes` using O(N log N) max-min water-filling."""
    n, clean, budget = len(sizes), [max(0, int(s)) for s in sizes], max(0, int(total_budget))
    if n == 0 or budget == 0:
        return [0] * n
    if sum(clean) <= budget:
        return clean
    alloc, order, rem_b, rem_c = [0] * n, sorted(range(n), key=lambda i: clean[i]), budget, n
    for pos, idx in enumerate(order):
        if clean[idx] <= rem_b // rem_c:
            alloc[idx], rem_b, rem_c = clean[idx], rem_b - clean[idx], rem_c - 1
        else:
            tail = order[pos:]
            base, rem = divmod(rem_b, len(tail))
            for k, t_idx in enumerate(sorted(tail)):
                alloc[t_idx] = base + (1 if k < rem else 0)
            break
    return alloc

def trim_text_at_line_boundary(text: str, max_bytes: int, *, marker: str = "") -> str:
    """Trim UTF-8 `text` to `<= max_bytes` without slicing mid-codepoint or mid-line when possible."""
    limit = max(0, int(max_bytes))
    if limit == 0 or not text:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    mark_bytes = marker.encode("utf-8") if marker else b""
    keep = limit - len(mark_bytes)
    if keep <= 0:
        return mark_bytes[:limit].decode("utf-8", errors="ignore")
    sliced = raw[:keep]
    nl = sliced.rfind(b"\n")
    return (sliced[: nl + 1] if nl > 0 else sliced).decode("utf-8", errors="ignore") + marker

def resolve_path_safe(candidate: PathLike, allowed_roots: Sequence[PathLike]) -> Path:
    """Resolve `candidate` via `realpath` and reject any symlink or traversal outside `allowed_roots`."""
    roots = [os.path.realpath(str(Path(r).expanduser())) for r in allowed_roots if r]
    if not roots:
        raise ValueError("allowed_roots must not be empty")
    real_target = os.path.realpath(str(Path(candidate).expanduser()))
    for root in roots:
        with contextlib.suppress(ValueError):
            if os.path.commonpath([root, real_target]) == root:
                return Path(real_target)
    raise ValueError(f"Path resolves outside allowed roots: {candidate}")

def non_interactive_subprocess_env(base_env: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """Return subprocess environment with interactive Git credential prompts disabled."""
    env = dict(os.environ if base_env is None else base_env)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.setdefault("GCM_INTERACTIVE", "never")
    env.setdefault("GIT_ASKPASS", "true")
    return env

def tail_ring_buffer(text: str, max_bytes: int = 2048) -> str:
    """Keep only the trailing `<= max_bytes` UTF-8 slice for compact error diagnostics."""
    limit = max(0, int(max_bytes))
    if limit == 0 or not text:
        return ""
    raw = text.encode("utf-8", errors="replace")
    return text if len(raw) <= limit else raw[-limit:].decode("utf-8", errors="ignore")
