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

import errno
import fcntl
import functools
import json
import os
import re
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple, Union

PathLike = Union[str, os.PathLike]

_LOCAL_TZ = datetime.now().astimezone().tzinfo
_LARGE_SCOPES = frozenset({"bundle", "files", "diff", "github-mcp", "files_and_diff", "full_inbox"})
_SENSITIVE_HEADER_KEYS = frozenset({"authorization", "x-api-key", "x-goog-api-key", "cookie", "set-cookie"})
_COALESCE_TAIL_BYTES = 16384
_COALESCE_MAX_TAIL_LINES = 16


def _atomic_write_text(
    path: PathLike,
    content: str,
    mode: Optional[int] = None,
    *,
    dir_mode: Optional[int] = None,
    encoding: str = "utf-8",
    fsync: bool = True,
) -> None:
    """Write text atomically to `path` via a same-directory temporary file."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if dir_mode is not None:
        try:
            os.chmod(target.parent, dir_mode)
        except OSError:
            pass
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        if mode is not None:
            try:
                os.chmod(tmp_name, mode)
            except OSError:
                pass
        with os.fdopen(fd, "w", encoding=encoding) as fh:
            fh.write(content)
            fh.flush()
            if fsync:
                os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def make_atomic_text_writer(default_mode: Optional[int] = 0o600, *, fsync: bool = True):
    """Return an `_atomic_write_text`-compatible callable supporting optional positional `mode`."""
    def _writer(path: PathLike, text: str, mode: Optional[int] = default_mode) -> None:
        _atomic_write_text(path, text, mode=mode, fsync=fsync)
    return _writer


def _atomic_write_json(
    path: PathLike,
    payload: Any,
    *,
    indent: Optional[int] = 2,
    ensure_ascii: bool = False,
    sort_keys: bool = False,
    mode: Optional[int] = None,
    dir_mode: Optional[int] = None,
    fsync: bool = True,
) -> None:
    """Serialize `payload` as UTF-8 JSON and replace `path` atomically."""
    text = json.dumps(payload, indent=indent, ensure_ascii=ensure_ascii, sort_keys=sort_keys) + "\n"
    _atomic_write_text(path, text, mode=mode, dir_mode=dir_mode, fsync=fsync)


def _is_flock_held(lock_path: PathLike) -> bool:
    """Return True iff another process currently holds an advisory flock on `lock_path`."""
    p = Path(lock_path)
    if not p.exists():
        return False
    fd: Optional[int] = None
    try:
        fd = os.open(str(p), os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                return True
            # Fallback to write-mode fd if platform rejects LOCK_EX on O_RDONLY
            os.close(fd)
            fd = os.open(str(p), os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc2:
                return exc2.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK)
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        return False
    except OSError:
        return False
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _pid_alive(pid: Any) -> bool:
    """Return True if positive integer `pid` corresponds to an existing OS process."""
    try:
        p = int(pid)
    except (TypeError, ValueError):
        return False
    if p <= 0:
        return False
    try:
        os.kill(p, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


@functools.lru_cache(maxsize=4096)
def _parse_iso_epoch_cached(raw: str) -> Optional[float]:
    s = raw.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_LOCAL_TZ)
    return dt.timestamp()


def _parse_iso_epoch(val: Any) -> Optional[float]:
    """Parse an ISO-8601 timestamp string into POSIX epoch seconds (LRU cached)."""
    if not val:
        return None
    return _parse_iso_epoch_cached(str(val))


def classify_task_scenario(task: Mapping[str, Any]) -> str:
    """Classify an offload task into `large_file_or_diff` vs `short_deep_analysis_or_design`.

    Wrapper template metadata adds ~200-400 tokens to `bundle_tokens_est` even for
    zero-attachment `prompt_only` tasks; honoring `input_scope == "prompt_only"` prevents
    false `large_file_or_diff` classification unless the raw payload is genuinely large.
    """
    scope = str(task.get("input_scope") or "").strip().lower()
    bundle_tok = int(task.get("bundle_tokens_est") or 0)
    raw_in = int(task.get("raw_input_tokens_est") or 0)
    raw_bytes = int(task.get("raw_input_bytes") or 0)
    note = str(task.get("note") or "").lower()

    if (
        scope in _LARGE_SCOPES
        or "transport=bundle" in note
        or "transport=github-mcp" in note
        or (raw_in >= 4000 and raw_bytes >= 12000)
        or raw_bytes >= 20000
    ):
        return "large_file_or_diff"
    if scope == "prompt_only":
        return "short_deep_analysis_or_design"
    if bundle_tok > 0:
        return "large_file_or_diff"
    return "short_deep_analysis_or_design"


def iter_jsonl(path: PathLike) -> Iterator[Dict[str, Any]]:
    """Stream JSON objects line-by-line in O(1) memory, skipping corrupt/non-dict lines."""
    p = Path(path)
    if not p.is_file():
        return
    try:
        with p.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    yield obj
    except OSError:
        return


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
        return (
            row.get("action") == key[0]
            and row.get("reason") == key[1]
            and row.get("session_hash") == key[2]
        )
    sig = row.get("_coalesce_key")
    return isinstance(sig, list) and tuple(sig) == key


def append_jsonl_coalesced(
    path: PathLike,
    event: Dict[str, Any],
    *,
    coalesce_key: Optional[Tuple[Any, ...]] = None,
    window_s: float = 60.0,
    lock_path: Optional[PathLike] = None,
    max_tail_lines: int = _COALESCE_MAX_TAIL_LINES,
) -> bool:
    """Append `event` to JSONL `path`, coalescing repeats within a bounded O(1) EOF tail window.

    When an existing row in the trailing <= 16 KiB / `max_tail_lines` window matches
    `coalesce_key` within `window_s` seconds, that row's `suppressed_count` is incremented
    in-place under `flock` (preserving exact total event counts without disk spam).
    Returns True if coalesced into an existing row, False if appended as a new row.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lpath = Path(lock_path) if lock_path is not None else target.parent / f".{target.name}.lock"

    ev_ep = _row_epoch(event)
    if ev_ep is None:
        ev_ep = time.time()

    lfd = os.open(str(lpath), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lfd, fcntl.LOCK_EX)
        if coalesce_key is not None and window_s > 0 and target.is_file():
            size = target.stat().st_size
            if size > 0:
                read_from = max(0, size - _COALESCE_TAIL_BYTES)
                with target.open("r+b") as fh:
                    fh.seek(read_from)
                    chunk = fh.read()
                    prefix_len = 0
                    if read_from > 0:
                        nl = chunk.find(b"\n")
                        if nl < 0:
                            chunk = b""
                        else:
                            prefix_len = nl + 1
                            chunk = chunk[prefix_len:]
                    if chunk:
                        raw_lines = chunk.splitlines(keepends=True)
                        scan_start = max(0, len(raw_lines) - max(1, int(max_tail_lines)))
                        matched_idx: Optional[int] = None
                        matched_obj: Optional[Dict[str, Any]] = None
                        for idx in range(len(raw_lines) - 1, scan_start - 1, -1):
                            raw_ln = raw_lines[idx].strip()
                            if not raw_ln:
                                continue
                            try:
                                obj = json.loads(raw_ln.decode("utf-8", errors="replace"))
                            except ValueError:
                                continue
                            if not isinstance(obj, dict):
                                continue
                            if not _row_matches_key(obj, coalesce_key):
                                continue
                            row_ep = _row_epoch(obj)
                            if row_ep is not None and 0.0 <= (ev_ep - row_ep) <= window_s:
                                matched_idx = idx
                                matched_obj = obj
                                break
                        if matched_idx is not None and matched_obj is not None:
                            matched_obj["suppressed_count"] = int(matched_obj.get("suppressed_count") or 0) + 1
                            matched_obj["last_seen_ts"] = event.get("ts") or event.get("ts_utc")
                            raw_lines[matched_idx] = (
                                json.dumps(matched_obj, ensure_ascii=False, separators=(",", ":")) + "\n"
                            ).encode("utf-8")
                            new_tail = b"".join(raw_lines)
                            write_pos = read_from + prefix_len
                            fh.seek(write_pos)
                            fh.write(new_tail)
                            fh.truncate(write_pos + len(new_tail))
                            fh.flush()
                            return True

        out_event = dict(event)
        if coalesce_key is not None and len(coalesce_key) != 3:
            out_event["_coalesce_key"] = list(coalesce_key)
        encoded = (json.dumps(out_event, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        with target.open("ab") as fh:
            fh.write(encoded)
            fh.flush()
        return False
    finally:
        try:
            fcntl.flock(lfd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(lfd)
        except OSError:
            pass


def build_local_llm_headers(
    api_key_env: Optional[str] = None,
    *,
    api_key: Optional[str] = None,
    content_type_json: bool = True,
    extra_headers: Optional[Mapping[str, str]] = None,
) -> Dict[str, str]:
    """Construct HTTP headers for local OpenAI-compatible endpoints without persisting secrets."""
    headers: Dict[str, str] = {}
    if content_type_json:
        headers["Content-Type"] = "application/json"
    if extra_headers:
        for k, v in extra_headers.items():
            if k and v is not None:
                headers[str(k)] = str(v)
    secret = (api_key or "").strip()
    if not secret and api_key_env:
        env_name = str(api_key_env).strip()
        if env_name:
            secret = os.environ.get(env_name, "").strip()
    if secret:
        headers["Authorization"] = f"Bearer {secret}"
    return headers


_ACCOUNT_INDEX_RE = re.compile(r"/u/(\d+)(?:/|$|\?|#)")


def _extract_account_index(url: Any) -> Optional[int]:
    """Extract numeric `/u/<index>` Google account index from a Gemini URL when present."""
    raw = str(url or "").strip()
    if not raw:
        return None
    m = _ACCOUNT_INDEX_RE.search(raw)
    if not m:
        return None
    try:
        return int(m.group(1))
    except (TypeError, ValueError):
        return None


def _probe_tcp_loopback(port: int, timeout: float = 0.25) -> bool:
    """Return True if a TCP loopback socket accepts connections on `127.0.0.1:<port>`."""
    import socket

    if not (1 <= port <= 65535):
        return False
    sock = None
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        return True
    except OSError:
        return False
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def _parse_proc_stat_entry(stat_path: str) -> Optional[Tuple[str, int, str]]:
    """Return `(comm, ppid, starttime_ticks)` from `/proc/<pid>/stat` or None."""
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
    """Extract `--conversation=<uuid>` or `--conversation <uuid>` from `/proc/<pid>/cmdline`."""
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
    *, proc_root: Optional[str] = "/proc"
) -> Tuple[int, str, Optional[str]]:
    """Walk up `/proc/<pid>/stat` up to 6 hops to find nearest `agy*` ancestor."""
    root = "/proc" if proc_root is None else proc_root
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


def make_ancestor_resolver(get_proc_root: Any) -> Any:
    """Bind `_resolve_agy_ancestor_identity` to a module-level `_PROC_ROOT` getter for testability."""
    def _bound(*, proc_root: Optional[str] = None) -> Tuple[int, str, Optional[str]]:
        eff_root = get_proc_root() if proc_root is None else proc_root
        return _resolve_agy_ancestor_identity(proc_root=eff_root)
    return _bound


def allocate_waterfill_budgets(sizes: Sequence[int], total_budget: int) -> List[int]:
    """Allocate `total_budget` across `sizes` using O(N log N) max-min water-filling.

    Guarantees:
    - `0 <= alloc[i] <= max(0, sizes[i])` for every item.
    - `sum(alloc) == min(sum(sizes), max(0, total_budget))`.
    - Small items (`<= total_budget // n`) always receive 100% of their requested size.
    - Remaining headroom is split across capped items within +/- 1 unit.
    """
    n = len(sizes)
    if n == 0:
        return []
    clean = [max(0, int(s)) for s in sizes]
    budget = max(0, int(total_budget))
    if budget == 0:
        return [0] * n
    if sum(clean) <= budget:
        return clean

    alloc = [0] * n
    order = sorted(range(n), key=lambda i: clean[i])
    remaining_budget = budget
    remaining_count = n
    for pos, idx in enumerate(order):
        share = remaining_budget // remaining_count
        if clean[idx] <= share:
            alloc[idx] = clean[idx]
            remaining_budget -= clean[idx]
            remaining_count -= 1
        else:
            tail = order[pos:]
            base = remaining_budget // len(tail)
            rem = remaining_budget % len(tail)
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
    if nl > 0:
        sliced = sliced[: nl + 1]
    body = sliced.decode("utf-8", errors="ignore")
    return body + marker


def resolve_path_safe(candidate: PathLike, allowed_roots: Sequence[PathLike]) -> Path:
    """Resolve `candidate` via `realpath` and reject any symlink or traversal outside `allowed_roots`."""
    roots = [os.path.realpath(str(Path(r).expanduser())) for r in allowed_roots if r]
    if not roots:
        raise ValueError("allowed_roots must not be empty")
    real_target = os.path.realpath(str(Path(candidate).expanduser()))
    for root in roots:
        try:
            if os.path.commonpath([root, real_target]) == root:
                return Path(real_target)
        except ValueError:
            continue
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
    if len(raw) <= limit:
        return text
    return raw[-limit:].decode("utf-8", errors="ignore")


def redact_auth_headers(headers: Mapping[str, Any]) -> Dict[str, Any]:
    """Return a copy of `headers` with credential-bearing values replaced by `[REDACTED]`."""
    out: Dict[str, Any] = {}
    for k, v in headers.items():
        if str(k).strip().lower() in _SENSITIVE_HEADER_KEYS:
            out[str(k)] = "[REDACTED]"
        else:
            out[str(k)] = v
    return out
