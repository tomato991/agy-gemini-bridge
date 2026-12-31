"""Zero-retry Task Mode single-dispatch driver and pure-observe poller.

This module talks directly to ``gemini-ax-helper`` (``dispatch`` and read-only
``conv-status``). It never invokes ``gemini-app-run``, never sends continuation
or quality follow-up prompts, never calls ``stop-conv``, and never redispatches
into a new conversation. Once a dispatch attempt may have launched, recovery is
strictly read-only observation of ``.gemini-task/<ts>/result.md``.
"""
from __future__ import annotations

import contextlib
import datetime
import fcntl
import json
import math
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

MAX_BRIEF_BYTES = 1024 * 1024
MAX_RESULT_BYTES = 2 * 1024 * 1024
STATE_FILENAME = "state.json"
LOCK_FILENAME = "dispatch.lock"
STATE_DIR_MODE = 0o700
STATE_FILE_MODE = 0o600
DEFAULT_DISPATCH_TIMEOUT_SEC = 150.0
DEFAULT_CONV_STATUS_TIMEOUT_SEC = 60.0
DEFAULT_POLL_INTERVAL_SEC = 2.0
DEFAULT_DEADLINE_SEC = 1800.0

_HANDOFF_DIR_RE = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{32}$")
_AIRGAP_TRUE_RE = re.compile(r"(?mi)^\s*airgap\s*=\s*true\b")

TERMINAL_STATUSES = frozenset(("SUCCEEDED", "FAILED", "CANCELLED"))
NONTERMINAL_STATUSES = frozenset(("PREPARED", "SENT", "RUNNING", "MAYBE_SENT"))
ALL_STATUSES = frozenset(TERMINAL_STATUSES | NONTERMINAL_STATUSES)

_ALLOWED_TRANSITIONS: Dict[str, frozenset] = {
    "PREPARED": frozenset(("SENT", "MAYBE_SENT", "FAILED")),
    "SENT": frozenset(("RUNNING", "MAYBE_SENT", "SUCCEEDED", "FAILED")),
    "RUNNING": frozenset(("SUCCEEDED", "FAILED", "CANCELLED", "MAYBE_SENT")),
    "MAYBE_SENT": frozenset(("SUCCEEDED", "FAILED", "CANCELLED")),
}

_DEFAULT_HELPER_BIN = Path(__file__).resolve().parents[1] / "geminidock" / "gemini-ax-helper"


def _now() -> float:
    return time.time()


def _abspath(path: Any) -> str:
    return os.path.abspath(os.path.expanduser(str(path)))


def _is_within(child: str, parent: str) -> bool:
    child_abs = _abspath(child)
    parent_abs = _abspath(parent)
    return child_abs == parent_abs or child_abs.startswith(parent_abs.rstrip(os.sep) + os.sep)


def _helper_path(helper_bin: Any = None) -> str:
    if helper_bin is not None and str(helper_bin).strip():
        return str(helper_bin)
    for env_key in ("GEMINI_AX_HELPER_BIN", "GEMINI_APP_RUN_HELPER_BIN"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            return raw
    found = shutil.which("gemini-ax-helper")
    if found:
        return found
    return str(_DEFAULT_HELPER_BIN)


def state_file_path(state_dir: Any) -> Path:
    """Return the canonical state JSON path for a state directory."""
    p = Path(os.path.expanduser(str(state_dir)))
    if p.suffix.lower() == ".json":
        return p
    return p / STATE_FILENAME


def _ensure_state_dir(state_dir: Any) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    if state_dir is None or not str(state_dir).strip():
        return None, {
            "ok": False,
            "status": "BLOCKED",
            "code": "invalid_state_dir",
            "error": "state_dir is required",
            "dispatch_attempts": 0,
        }
    s_dir = _abspath(state_dir)
    if os.path.islink(s_dir):
        return None, {
            "ok": False,
            "status": "BLOCKED",
            "code": "invalid_state_dir",
            "reason": "symlink_state_dir",
            "error": "state_dir must not be a symlink",
            "dispatch_attempts": 0,
        }
    if os.path.lexists(s_dir):
        try:
            st = os.lstat(s_dir)
        except OSError as exc:
            return None, {
                "ok": False,
                "status": "BLOCKED",
                "code": "invalid_state_dir",
                "error": str(exc),
                "dispatch_attempts": 0,
            }
        if not stat.S_ISDIR(st.st_mode):
            return None, {
                "ok": False,
                "status": "BLOCKED",
                "code": "invalid_state_dir",
                "reason": "non_directory_state_dir",
                "dispatch_attempts": 0,
            }
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            return None, {
                "ok": False,
                "status": "BLOCKED",
                "code": "state_dir_owner_mismatch",
                "error": "state_dir is not owned by the current user",
                "dispatch_attempts": 0,
            }
    else:
        try:
            os.makedirs(s_dir, mode=STATE_DIR_MODE, exist_ok=True)
        except OSError as exc:
            return None, {
                "ok": False,
                "status": "BLOCKED",
                "code": "invalid_state_dir",
                "error": str(exc),
                "dispatch_attempts": 0,
            }
    try:
        os.chmod(s_dir, STATE_DIR_MODE)
        st_after = os.lstat(s_dir)
        if hasattr(os, "getuid") and st_after.st_uid != os.getuid():
            return None, {
                "ok": False,
                "status": "BLOCKED",
                "code": "state_dir_owner_mismatch",
                "dispatch_attempts": 0,
            }
    except OSError as exc:
        return None, {
            "ok": False,
            "status": "BLOCKED",
            "code": "invalid_state_dir",
            "error": str(exc),
            "dispatch_attempts": 0,
        }
    return s_dir, None


def _write_state_atomic(target: Path, payload: Dict[str, Any]) -> None:
    parent = str(target.parent)
    text = json.dumps(payload, ensure_ascii=True, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".single-dispatch-", suffix=".tmp", dir=parent)
    try:
        os.fchmod(fd, STATE_FILE_MODE)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        fd = -1
        os.replace(tmp_name, str(target))
        try:
            os.chmod(str(target), STATE_FILE_MODE)
        except OSError:
            pass
        try:
            dir_fd = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if os.path.lexists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _read_state_file(path: Path) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    try:
        st = os.lstat(str(path))
    except OSError as exc:
        return None, str(exc)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None, "state file is not a non-symlink regular file"
    if st.st_nlink != 1:
        return None, "state file has multiple hard links"
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        return None, "state file is not owned by the current user"
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = -1
    try:
        fd = os.open(str(path), flags)
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or fst.st_ino != st.st_ino or fst.st_dev != st.st_dev:
            return None, "state file changed while opening"
        chunks: List[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > 4 * 1024 * 1024:
                return None, "state file exceeds size limit"
            chunks.append(chunk)
    except OSError as exc:
        return None, str(exc)
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    try:
        data = json.loads(b"".join(chunks).decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        return None, "invalid state JSON: {}".format(exc)
    if not isinstance(data, dict):
        return None, "state JSON is not an object"
    return data, None


def _locate_state_path(state_dir: Any = None, state_path: Any = None) -> Optional[Path]:
    if state_path is not None and str(state_path).strip():
        return Path(_abspath(state_path))
    if state_dir is None or not str(state_dir).strip():
        return None
    p = Path(os.path.expanduser(str(state_dir)))
    if p.suffix.lower() == ".json":
        return p
    base = Path(_abspath(p))
    canonical = base / STATE_FILENAME
    if canonical.exists() or canonical.is_symlink():
        return canonical
    legacy = base / "single_dispatch_state.json"
    if legacy.exists() or legacy.is_symlink():
        return legacy
    try:
        candidates = sorted(base.glob("*.json"))
    except OSError:
        return canonical
    if len(candidates) == 1:
        return candidates[0]
    return canonical


def load_state(state_dir: Any = None, state_path: Any = None) -> Optional[Dict[str, Any]]:
    """Load persisted task state, or return None when absent or unreadable."""
    path = _locate_state_path(state_dir=state_dir, state_path=state_path)
    if path is None:
        return None
    data, err = _read_state_file(path)
    if err is not None or data is None:
        return None
    return data


_LOCK_LOCAL = threading.local()


@contextlib.contextmanager
def _exclusive_state_lock(state_dir: str):
    """Hold an exclusive flock on a 0600 lockfile inside state_dir.

    Re-entrant within the same thread for the same lockfile so locked inner
    helpers can call ``_transition`` without self-deadlocking on ``flock``.
    """
    lock_path = os.path.join(state_dir, LOCK_FILENAME)
    held = getattr(_LOCK_LOCAL, "held", None)
    if held is None:
        held = {}
        _LOCK_LOCAL.held = held
    entry = held.get(lock_path)
    if entry is not None:
        entry[1] += 1
        try:
            yield
        finally:
            entry[1] -= 1
        return
    flags = (
        os.O_RDWR
        | os.O_CREAT
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = os.open(lock_path, flags, STATE_FILE_MODE)
    try:
        os.fchmod(fd, STATE_FILE_MODE)
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise OSError("dispatch lockfile is not a regular file")
        fcntl.flock(fd, fcntl.LOCK_EX)
        held[lock_path] = [fd, 1]
        try:
            yield
        finally:
            held.pop(lock_path, None)
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass


def _persist_state(state: Dict[str, Any], path: Path) -> Dict[str, Any]:
    state["updated_at"] = round(_now(), 4)
    history = state.get("history")
    if not isinstance(history, list):
        history = []
        state["history"] = history
    cur = str(state.get("status") or "")
    if cur and (not history or history[-1] != cur):
        history.append(cur)
    state["state_history"] = list(history)
    state["state_file"] = str(path)
    state["state_path"] = str(path)
    _write_state_atomic(path, state)
    return state


def _transition(
    state: Dict[str, Any],
    new_status: str,
    path: Path,
    code: Optional[str] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    with _exclusive_state_lock(str(path.parent)):
        fresh, fresh_err = _read_state_file(path)
        if fresh_err is None and fresh is not None:
            for key in ("status", "code", "ok", "history", "state_history"):
                if key in fresh:
                    state[key] = fresh[key]
                elif key in state:
                    del state[key]
        cur = str(state.get("status") or "")
        if new_status != cur and new_status not in _ALLOWED_TRANSITIONS.get(cur, frozenset()):
            raise ValueError("invalid state transition: {} -> {}".format(cur, new_status))
        state["status"] = new_status
        if code is not None:
            state["code"] = code
        if extra:
            state.update(extra)
        state["ok"] = state["status"] in ("SUCCEEDED", "RUNNING", "SENT")
        return _persist_state(state, path)


def _read_safe_file(path: Any, max_bytes: int) -> Tuple[Optional[str], Optional[Dict[str, Any]], bool]:
    """Read with O_NOFOLLOW, single-link regular file, and byte limit checks.

    Returns ``(text, error_info, exists)``. ``error_info`` reason strings mirror
    ``gemini_app_backend._safe_read_handoff_file``.
    """
    p_str = _abspath(path)
    try:
        st = os.lstat(p_str)
    except FileNotFoundError:
        return None, None, False
    except OSError as exc:
        return None, {"reason": "stat_failed", "path": p_str, "detail": str(exc)}, False
    if stat.S_ISLNK(st.st_mode):
        return None, {"reason": "symlink_handoff_file", "path": p_str}, True
    if not stat.S_ISREG(st.st_mode):
        return None, {"reason": "non_regular_handoff_file", "path": p_str}, True
    if st.st_nlink != 1:
        return None, {"reason": "hardlink_handoff_file", "path": p_str}, True
    if st.st_size > max_bytes:
        return None, {
            "reason": "oversize_handoff_file",
            "path": p_str,
            "size": int(st.st_size),
        }, True
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = -1
    try:
        fd = os.open(p_str, flags)
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or fst.st_nlink != 1:
            return None, {"reason": "non_regular_handoff_file", "path": p_str}, True
        if fst.st_ino != st.st_ino or fst.st_dev != st.st_dev:
            return None, {"reason": "handoff_file_changed", "path": p_str}, True
        if fst.st_size > max_bytes:
            return None, {
                "reason": "oversize_handoff_file",
                "path": p_str,
                "size": int(fst.st_size),
            }, True
        chunks: List[bytes] = []
        total = 0
        while True:
            want = min(65536, max_bytes - total + 1)
            if want <= 0:
                want = 1
            chunk = os.read(fd, want)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return None, {"reason": "oversize_handoff_file", "path": p_str, "size": total}, True
            chunks.append(chunk)
        return b"".join(chunks).decode("utf-8", errors="replace"), None, True
    except OSError as exc:
        return None, {"reason": "open_failed", "path": p_str, "detail": str(exc)}, True
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _airgap_error(snapshot_dir: str, airgap: Any, policy: Any) -> Optional[Dict[str, Any]]:
    if bool(airgap) or (isinstance(policy, dict) and bool(policy.get("airgap"))):
        return {
            "ok": False,
            "status": "BLOCKED",
            "code": "airgap_blocked",
            "error": "airgap is enabled",
            "dispatch_attempts": 0,
            "auto_retried": False,
        }
    env_ag = os.environ.get("AGY_BRIDGE_AIRGAP", "").strip().lower()
    if env_ag in ("1", "true", "yes"):
        return {
            "ok": False,
            "status": "BLOCKED",
            "code": "airgap_blocked",
            "error": "airgap environment flag is enabled",
            "dispatch_attempts": 0,
            "auto_retried": False,
        }
    pol_path = os.path.join(snapshot_dir, ".agy-bridge-policy.toml")
    try:
        st = os.lstat(pol_path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode) or st.st_size > 65536:
        return {
            "ok": False,
            "status": "BLOCKED",
            "code": "policy_invalid",
            "error": "unsafe .agy-bridge-policy.toml",
            "dispatch_attempts": 0,
            "auto_retried": False,
        }
    try:
        with open(pol_path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read(65536)
    except OSError:
        return None
    if _AIRGAP_TRUE_RE.search(text):
        return {
            "ok": False,
            "status": "BLOCKED",
            "code": "airgap_blocked",
            "error": "airgap=true forbids Gemini.app dispatch",
            "dispatch_attempts": 0,
            "auto_retried": False,
        }
    return None


def _parse_helper_output(proc: Any) -> Tuple[int, Dict[str, Any]]:
    if isinstance(proc, dict):
        rc_default = 0 if proc.get("ok", False) else 1
        try:
            rc = int(proc.get("returncode", proc.get("code", rc_default)))
        except (TypeError, ValueError):
            rc = rc_default
        return rc, dict(proc)
    if isinstance(proc, tuple) and len(proc) == 2:
        rc_raw, data_raw = proc
        try:
            rc = int(rc_raw)
        except (TypeError, ValueError):
            rc = 1
        return rc, dict(data_raw) if isinstance(data_raw, dict) else {}
    rc_raw = getattr(proc, "returncode", 1)
    try:
        rc = int(rc_raw)
    except (TypeError, ValueError):
        rc = 1
    stdout = getattr(proc, "stdout", "") or ""
    stderr = getattr(proc, "stderr", "") or ""
    if isinstance(stdout, bytes):
        stdout = stdout.decode("utf-8", errors="replace")
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", errors="replace")
    data: Dict[str, Any] = {}
    for line in reversed(str(stdout).splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                parsed = json.loads(line)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                data = parsed
                break
    if not data:
        data = {
            "ok": rc == 0,
            "error": (str(stderr).strip() or str(stdout).strip() or "empty helper output")[:1000],
        }
    return rc, data


def _invoke_helper(
    helper_bin: Any,
    args: Sequence[str],
    timeout_sec: float,
    runner: Optional[Callable[..., Any]],
) -> Tuple[int, Dict[str, Any]]:
    cmd = [_helper_path(helper_bin)] + [str(a) for a in args]
    run_fn = runner if runner is not None else subprocess.run
    try:
        try:
            proc = run_fn(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                check=False,
            )
        except TypeError:
            proc = run_fn(cmd)
    except subprocess.TimeoutExpired as exc:
        return 124, {
            "ok": False,
            "code": 124,
            "timeout": True,
            "error": "helper timed out: {}".format(exc),
        }
    except Exception as exc:
        return 1, {
            "ok": False,
            "raised": True,
            "error": "{}: {}".format(type(exc).__name__, exc),
        }
    return _parse_helper_output(proc)


def _is_done_text(text: str) -> bool:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return False
    return lines[-1].strip("`*_ \t\r") == "DONE"


def _build_prompt(snapshot_dir: str, task_id: str, mount_dir: str = "") -> str:
    task_rel = ".gemini-task/{}/brief.md".format(task_id)
    result_rel = ".gemini-task/{}/result.md".format(task_id)
    if mount_dir and os.path.realpath(mount_dir) != os.path.realpath(snapshot_dir):
        rel_dir = os.path.relpath(snapshot_dir, mount_dir)
        task_rel = rel_dir + "/" + task_rel
        result_rel = rel_dir + "/" + result_rel
    return (
        "Read {} and follow it. Work only inside {}. "
        "Write your results incrementally to {} and end the last line with DONE. "
        "Do not end the turn before writing DONE.".format(task_rel, snapshot_dir, result_rel)
    )


def _prepare_handoff_dir(
    snapshot_dir: str,
    brief_path: str,
    brief_text: str,
    task_id: Optional[str] = None,
) -> Tuple[str, str, str, Optional[Dict[str, Any]]]:
    """Place brief.md into a .gemini-task/<ts> folder without touching symlinks."""
    task_root = os.path.join(snapshot_dir, ".gemini-task")
    if os.path.lexists(task_root):
        try:
            st_root = os.lstat(task_root)
        except OSError as exc:
            return "", "", "", {"code": "invalid_task_dir", "error": str(exc)}
        if stat.S_ISLNK(st_root.st_mode) or not stat.S_ISDIR(st_root.st_mode):
            return "", "", "", {"code": "invalid_task_dir", "error": "unsafe .gemini-task directory"}
    else:
        try:
            os.mkdir(task_root, 0o700)
        except OSError as exc:
            return "", "", "", {"code": "invalid_task_dir", "error": str(exc)}

    chosen_id = ""
    brief_abs = _abspath(brief_path)
    brief_parent = os.path.dirname(brief_abs)
    if os.path.basename(os.path.dirname(brief_parent)) == ".gemini-task":
        if _is_within(brief_parent, task_root) and brief_parent != task_root:
            chosen_id = os.path.basename(brief_parent)
    elif task_id and _HANDOFF_DIR_RE.match(str(task_id)):
        chosen_id = str(task_id)
    elif task_id and str(task_id).strip():
        cand = str(task_id).strip()
        if re.match(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$", cand) and cand not in (".", ".."):
            chosen_id = cand

    if not chosen_id:
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        chosen_id = "{}-{}".format(stamp, uuid.uuid4().hex)

    task_dir = os.path.join(task_root, chosen_id)
    if os.path.lexists(task_dir):
        st_td = os.lstat(task_dir)
        if stat.S_ISLNK(st_td.st_mode) or not stat.S_ISDIR(st_td.st_mode):
            return "", "", "", {"code": "invalid_task_dir", "error": "unsafe task handoff directory"}
    else:
        try:
            os.mkdir(task_dir, 0o700)
        except FileExistsError:
            try:
                st_td = os.lstat(task_dir)
            except OSError as exc:
                return "", "", "", {"code": "invalid_task_dir", "error": str(exc)}
            if (
                stat.S_ISLNK(st_td.st_mode)
                or not stat.S_ISDIR(st_td.st_mode)
                or (hasattr(os, "getuid") and st_td.st_uid != os.getuid())
                or (st_td.st_mode & 0o022) != 0
            ):
                return "", "", "", {
                    "code": "invalid_task_dir",
                    "error": "unsafe pre-existing task handoff directory",
                }
        except OSError as exc:
            return "", "", "", {"code": "invalid_task_dir", "error": str(exc)}

    brief_dst = os.path.join(task_dir, "brief.md")
    if brief_abs != _abspath(brief_dst):
        fd, tmp_name = tempfile.mkstemp(prefix=".brief-", suffix=".tmp", dir=task_dir)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(brief_text)
                fh.flush()
                os.fsync(fh.fileno())
            fd = -1
            os.replace(tmp_name, brief_dst)
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if os.path.lexists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
    result_path = os.path.join(task_dir, "result.md")
    return chosen_id, task_dir, result_path, None


def _result_candidates(state: Dict[str, Any]) -> List[str]:
    snapshot_dir = str(state.get("snapshot_dir") or "")
    if not snapshot_dir:
        return []
    task_root = os.path.join(snapshot_dir, ".gemini-task")
    out: List[str] = []

    def _add(cand: str) -> None:
        cand_abs = _abspath(cand)
        parent = os.path.dirname(cand_abs)
        if os.path.basename(cand_abs) != "result.md":
            return
        if parent == task_root or not _is_within(parent, task_root):
            return
        if os.path.basename(parent) in (".", ".."):
            return
        if cand_abs not in out:
            out.append(cand_abs)

    stored_result = state.get("result_path")
    if stored_result:
        _add(str(stored_result))
    tid = str(state.get("task_id") or "")
    if tid and os.sep not in tid and tid not in (".", ".."):
        _add(os.path.join(task_root, tid, "result.md"))
    try:
        entries = sorted(os.listdir(task_root), reverse=True)
    except OSError:
        entries = []
    handoff_dirs = [name for name in entries if _HANDOFF_DIR_RE.match(name)]
    other_dirs = [name for name in entries if name not in handoff_dirs]
    for name in handoff_dirs + other_dirs:
        dpath = os.path.join(task_root, name)
        try:
            st = os.lstat(dpath)
        except OSError:
            continue
        if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
            _add(os.path.join(dpath, "result.md"))
    return out


def _check_result(state: Dict[str, Any]) -> Tuple[Optional[str], Optional[Dict[str, Any]], str]:
    """Return ``(text, error_info, path)`` using the first existing result."""
    for cand in _result_candidates(state):
        parent_dir = os.path.dirname(cand)
        try:
            pst = os.lstat(parent_dir)
        except FileNotFoundError:
            continue
        except OSError as exc:
            return None, {"reason": "stat_failed", "path": parent_dir, "detail": str(exc)}, cand
        if stat.S_ISLNK(pst.st_mode) or not stat.S_ISDIR(pst.st_mode):
            return None, {"reason": "symlink_task_dir", "path": parent_dir}, cand
        text, err, exists = _read_safe_file(cand, MAX_RESULT_BYTES)
        if err is not None:
            return None, err, cand
        if exists and text is not None:
            return text, None, cand
    return None, None, ""


def _conv_is_stopped(data: Dict[str, Any], rc: int) -> bool:
    if data.get("lock_busy") is True:
        return False
    if data.get("in_progress") is True:
        return False
    if data.get("needs_attention") is True:
        return False
    if data.get("stopped") is True:
        return True
    st_val = str(data.get("status") or data.get("state") or "").strip().lower()
    if st_val in ("stopped", "idle", "finished", "completed", "done"):
        return True
    if "in_progress" in data and data.get("in_progress") is False:
        if data.get("conv_found") is False and data.get("gemini_running") is not False:
            return False
        return True
    return False


def _public_result(state: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
    out = dict(state)
    st = str(out.get("status") or "")
    if st == "SUCCEEDED":
        out["ok"] = True
        out.setdefault("code", "ok")
    elif st in ("RUNNING", "SENT"):
        out["ok"] = True
        out.setdefault("code", "running" if st == "RUNNING" else "sent")
    elif st == "MAYBE_SENT":
        out["ok"] = False
        out.setdefault("code", "maybe_sent")
    elif st == "FAILED":
        out["ok"] = False
        out.setdefault("code", "failed")
    elif st == "CANCELLED":
        out["ok"] = False
        out.setdefault("code", "cancelled")
    out["dispatch_attempts"] = int(out.get("dispatch_attempts") or 0)
    out["auto_retried"] = False
    out.update(extra)
    return out


def dispatch_task(
    snapshot_dir: Any = None,
    brief_path: Any = None,
    state_dir: Any = None,
    *,
    airgap: bool = False,
    policy: Optional[Dict[str, Any]] = None,
    helper_bin: Any = None,
    runner: Optional[Callable[..., Any]] = None,
    model: str = "",
    mount_dir: str = "",
    task_id: Optional[str] = None,
    timeout_sec: float = DEFAULT_DISPATCH_TIMEOUT_SEC,
    state_path: Any = None,
    allow_folder_menu: bool = False,
    wait: bool = False,
    deadline_sec: Optional[float] = None,
    poll_interval_sec: float = DEFAULT_POLL_INTERVAL_SEC,
    check_conv_status: bool = True,
    **kwargs: Any,
) -> Dict[str, Any]:
    """Validate inputs, persist PREPARED, and call helper ``dispatch`` at most once.

    Returns a JSON-compatible dict whose ``status`` is one of the task states or
    ``BLOCKED`` when validation fails before ``PREPARED``. If ``wait=True`` is
    passed, dispatch is followed by pure-observe ``poll_until_terminal``.
    """
    if snapshot_dir is None:
        snapshot_dir = kwargs.get("project_dir")
    if brief_path is None:
        brief_path = kwargs.get("brief")
    if state_dir is None:
        state_dir = kwargs.get("task_state_dir")
    if state_path is None and kwargs.get("state_file") is not None:
        state_path = kwargs["state_file"]
    if helper_bin is None:
        helper_bin = kwargs.get("helper")
    if "timeout" in kwargs and timeout_sec == DEFAULT_DISPATCH_TIMEOUT_SEC:
        timeout_sec = float(kwargs["timeout"])

    if snapshot_dir is None or brief_path is None:
        return {
            "ok": False,
            "status": "BLOCKED",
            "code": "missing_required_argument",
            "error": "snapshot_dir and brief_path are required",
            "dispatch_attempts": 0,
            "auto_retried": False,
        }

    snap = _abspath(snapshot_dir)
    ag_err = _airgap_error(snap, airgap, policy)
    if ag_err is not None:
        return ag_err
    if os.path.islink(snap):
        return {
            "ok": False,
            "status": "BLOCKED",
            "code": "invalid_snapshot_dir",
            "reason": "symlink_snapshot_dir",
            "dispatch_attempts": 0,
            "auto_retried": False,
        }
    try:
        snap_st = os.lstat(snap)
    except OSError as exc:
        return {
            "ok": False,
            "status": "BLOCKED",
            "code": "invalid_snapshot_dir",
            "error": str(exc),
            "dispatch_attempts": 0,
            "auto_retried": False,
        }
    if not stat.S_ISDIR(snap_st.st_mode):
        return {
            "ok": False,
            "status": "BLOCKED",
            "code": "invalid_snapshot_dir",
            "reason": "non_directory_snapshot_dir",
            "dispatch_attempts": 0,
            "auto_retried": False,
        }

    brief_abs = _abspath(brief_path)
    brief_text, brief_err, _exists = _read_safe_file(brief_abs, MAX_BRIEF_BYTES)
    if brief_err is not None or brief_text is None:
        return {
            "ok": False,
            "status": "BLOCKED",
            "code": "unsafe_brief_file",
            "reason": (brief_err or {}).get("reason", "brief_read_failed"),
            "detail": brief_err,
            "dispatch_attempts": 0,
            "auto_retried": False,
        }

    s_dir, sd_err = _ensure_state_dir(state_dir)
    if sd_err is not None or s_dir is None:
        return sd_err or {
            "ok": False,
            "status": "BLOCKED",
            "code": "invalid_state_dir",
            "dispatch_attempts": 0,
        }

    target = _locate_state_path(state_dir=s_dir, state_path=state_path) or (Path(s_dir) / STATE_FILENAME)
    prep_err: Optional[Dict[str, Any]] = None
    corrupt_err: Optional[str] = None
    tid = ""
    task_dir = ""
    result_path = ""
    try:
        with _exclusive_state_lock(s_dir):
            target_existed = os.path.lexists(str(target))
            existing, load_err = _read_state_file(target)
            if existing is None and target_existed:
                corrupt_err = load_err or "unreadable state.json"
            elif existing is None:
                tid, task_dir, result_path, prep_err = _prepare_handoff_dir(
                    snap, brief_abs, brief_text, task_id
                )
                if prep_err is None and tid:
                    created_ts = _now()
                    state = {
                        "version": 1,
                        "status": "PREPARED",
                        "code": "prepared",
                        "ok": False,
                        "task_id": tid,
                        "snapshot_dir": snap,
                        "state_dir": s_dir,
                        "brief_path": brief_abs,
                        "brief_copy": os.path.join(task_dir, "brief.md"),
                        "task_dir": task_dir,
                        "handoff_dir": task_dir,
                        "result_path": result_path,
                        "conv_id": "",
                        "mount_dir": str(mount_dir or snap),
                        "model": str(model or ""),
                        "dispatch_attempts": 0,
                        "continuation_count": 0,
                        "quality_followups": 0,
                        "redispatch_count": 0,
                        "created_at": round(created_ts, 4),
                        "history": [],
                    }
                    _persist_state(state, target)
                    state["dispatch_attempts"] = 1
                    _persist_state(state, target)
    except OSError as exc:
        return {
            "ok": False,
            "status": "BLOCKED",
            "code": "state_lock_failed",
            "error": str(exc),
            "dispatch_attempts": 0,
            "auto_retried": False,
        }

    if corrupt_err is not None:
        return {
            "ok": False,
            "status": "MAYBE_SENT",
            "code": "corrupt_state",
            "error": corrupt_err,
            "state_file": str(target),
            "state_dir": s_dir,
            "dispatch_attempts": 0,
            "auto_retried": False,
        }

    if existing is not None:
        existing.setdefault("snapshot_dir", snap)
        existing.setdefault("state_dir", s_dir)
        return observe_task(
            state_dir=s_dir,
            state_path=target,
            helper_bin=helper_bin,
            runner=runner,
            check_conv_status=check_conv_status,
        )

    if prep_err is not None or not tid:
        err_out = dict(prep_err or {"code": "invalid_task_dir"})
        err_out.update({"ok": False, "status": "BLOCKED", "dispatch_attempts": 0, "auto_retried": False})
        return err_out

    prompt = _build_prompt(snap, tid, str(mount_dir or ""))
    helper_args = ["dispatch", "--dir", snap, "--prompt", prompt, "--skip-post-wait"]
    if mount_dir:
        helper_args.extend(["--mount-dir", str(mount_dir)])
    if model:
        helper_args.extend(["--model", str(model)])
    if allow_folder_menu:
        helper_args.append("--allow-folder-menu")

    try:
        to_sec = float(timeout_sec)
        if not math.isfinite(to_sec) or to_sec <= 0:
            to_sec = DEFAULT_DISPATCH_TIMEOUT_SEC
    except (TypeError, ValueError):
        to_sec = DEFAULT_DISPATCH_TIMEOUT_SEC
    rc, data = _invoke_helper(helper_bin, helper_args, to_sec, runner)

    err_text = " ".join(
        str(x)
        for x in (data.get("error"), data.get("message"), data.get("status"), data.get("code"))
        if x is not None
    )
    err_upper = err_text.upper()
    conv_id = str(data.get("conv_id") or data.get("conversation_id") or "").strip()
    is_timeout = bool(
        rc == 124
        or data.get("timeout") is True
        or "TIMEOUT" in err_upper
        or "TIMED OUT" in err_upper
    )
    is_maybe_marker = "MAYBE_SENT" in err_upper or str(data.get("status") or "").upper() == "MAYBE_SENT"
    is_raised = bool(data.get("raised"))
    clean_ok = rc == 0 and data.get("ok", True) is not False

    if clean_ok and conv_id:
        _transition(state, "SENT", target, code="sent", extra={"conv_id": conv_id})
        state = _transition(state, "RUNNING", target, code="running")
    elif is_timeout or is_maybe_marker or is_raised or not clean_ok:
        definitely_prelaunch = (
            not is_timeout
            and not is_maybe_marker
            and not is_raised
            and not conv_id
            and rc in (2, 11)
        )
        if definitely_prelaunch:
            state = _transition(
                state,
                "FAILED",
                target,
                code="dispatch_failed",
                extra={
                    "dispatch_error": data.get("error") or err_text or "dispatch rejected before send",
                    "returncode": rc,
                },
            )
        else:
            maybe_extra: Dict[str, Any] = {
                "dispatch_error": data.get("error") or err_text or "dispatch outcome unconfirmed",
                "returncode": rc,
            }
            if conv_id:
                maybe_extra["conv_id"] = conv_id
            state = _transition(
                state,
                "MAYBE_SENT",
                target,
                code="maybe_sent",
                extra=maybe_extra,
            )
    else:
        state = _transition(
            state,
            "MAYBE_SENT",
            target,
            code="maybe_sent",
            extra={"dispatch_error": "helper exited cleanly without confirmed conv_id"},
        )

    if state["status"] == "RUNNING" and wait:
        return poll_until_terminal(
            state_dir=s_dir,
            state_path=target,
            deadline_sec=deadline_sec if deadline_sec is not None else DEFAULT_DEADLINE_SEC,
            poll_interval_sec=poll_interval_sec,
            helper_bin=helper_bin,
            runner=runner,
            check_conv_status=check_conv_status,
        )
    return _public_result(state)


def observe_task(
    state_dir: Any = None,
    *,
    state_path: Any = None,
    snapshot_dir: Any = None,
    conv_id: Any = None,
    task_id: Any = None,
    helper_bin: Any = None,
    runner: Optional[Callable[..., Any]] = None,
    check_conv_status: bool = True,
    conv_status_timeout_sec: float = DEFAULT_CONV_STATUS_TIMEOUT_SEC,
    timeout_sec: Optional[float] = None,
    **kwargs: Any,
) -> Dict[str, Any]:
    """Perform one read-only observation of persisted task state.

    Never invokes helper ``dispatch`` or any prompt-sending subcommand. On
    persisted ``SENT`` or ``MAYBE_SENT``, checks ``result.md`` and optionally
    ``conv-status`` only.
    """
    if state_path is None and kwargs.get("state_file") is not None:
        state_path = kwargs["state_file"]
    if isinstance(state_dir, dict) and state_path is None:
        state = dict(state_dir)
        inferred_path = _locate_state_path(
            state_dir=state.get("state_dir"),
            state_path=state.get("state_file") or state.get("state_path"),
        )
        if inferred_path is None:
            return {
                "ok": False,
                "status": "BLOCKED",
                "code": "state_not_found",
                "dispatch_attempts": 0,
            }
        path = inferred_path
    else:
        path = _locate_state_path(state_dir=state_dir, state_path=state_path)
        if path is None:
            return {
                "ok": False,
                "status": "BLOCKED",
                "code": "state_not_found",
                "dispatch_attempts": 0,
            }
        loaded, load_err = _read_state_file(path)
        if loaded is None:
            return {
                "ok": False,
                "status": "BLOCKED",
                "code": "state_not_found" if not path.exists() else "invalid_persisted_state",
                "error": load_err,
                "state_file": str(path),
                "dispatch_attempts": 0,
            }
        state = loaded

    if path is None:
        return {"ok": False, "status": "BLOCKED", "code": "state_not_found", "dispatch_attempts": 0}
    if snapshot_dir is not None and not state.get("snapshot_dir"):
        state["snapshot_dir"] = _abspath(snapshot_dir)
    if conv_id is not None and not state.get("conv_id"):
        state["conv_id"] = str(conv_id)
    if task_id is not None and not state.get("task_id"):
        state["task_id"] = str(task_id)
    if "state_dir" not in state or not state.get("state_dir"):
        state["state_dir"] = str(path.parent)

    cur_status = str(state.get("status") or "")
    if cur_status not in ALL_STATUSES:
        return _public_result(
            state,
            status="FAILED",
            ok=False,
            code="invalid_persisted_state",
        )
    state.setdefault("dispatch_attempts", 1 if cur_status != "PREPARED" else 0)

    if cur_status in TERMINAL_STATUSES:
        return _public_result(state)

    def _refresh_locked(current: Dict[str, Any]) -> Dict[str, Any]:
        fresh, fresh_err = _read_state_file(path)
        if fresh_err is None and fresh is not None:
            merged = dict(fresh)
            for key, value in current.items():
                if key not in ("status", "code", "ok", "history", "state_history"):
                    merged[key] = value
            return merged
        return dict(current)

    text, res_err, res_path = _check_result(state)
    if res_err is not None:
        with _exclusive_state_lock(str(path.parent)):
            state = _refresh_locked(state)
            cur_status = str(state.get("status") or "")
            if cur_status in ("SENT", "RUNNING"):
                if cur_status == "SENT":
                    state = _transition(state, "RUNNING", path, code="running")
                state = _transition(
                    state,
                    "FAILED",
                    path,
                    code="unsafe_result_file",
                    extra={"reason": res_err.get("reason"), "violations": [res_err]},
                )
            else:
                state = _public_result(
                    state,
                    code="unsafe_result_file",
                    reason=res_err.get("reason"),
                    violations=[res_err],
                )
            return _public_result(state)

    if text is not None:
        state["result_path"] = res_path
        if _is_done_text(text):
            state["result_text"] = text
            with _exclusive_state_lock(str(path.parent)):
                state = _refresh_locked(state)
                cur_status = str(state.get("status") or "")
                if cur_status == "PREPARED":
                    state = _transition(state, "SENT", path, code="sent")
                    state = _transition(state, "RUNNING", path, code="running")
                elif cur_status == "SENT":
                    state = _transition(state, "RUNNING", path, code="running")
                if state.get("status") in ("SENT", "RUNNING", "MAYBE_SENT"):
                    state = _transition(
                        state, "SUCCEEDED", path, code="ok", extra={"result_path": res_path}
                    )
                return _public_result(state)
        state["result_last_done"] = False

    resolved_conv_id = str(state.get("conv_id") or "").strip()
    cs_data: Dict[str, Any] = {}
    cs_rc: Optional[int] = None
    cs_ran = False
    effective_cs_timeout = float(timeout_sec or conv_status_timeout_sec)
    if check_conv_status and resolved_conv_id and cur_status in ("SENT", "RUNNING", "MAYBE_SENT"):
        cs_ran = True
        cs_rc, cs_data = _invoke_helper(
            helper_bin,
            ["conv-status", "--conv-id", resolved_conv_id],
            effective_cs_timeout,
            runner,
        )
        if isinstance(cs_data, dict):
            state["conv_status"] = {
                k: cs_data.get(k)
                for k in ("ok", "conv_found", "in_progress", "needs_attention", "gemini_running")
                if k in cs_data
            }
            state["conv_status_checked_at"] = round(_now(), 4)

    with _exclusive_state_lock(str(path.parent)):
        state = _refresh_locked(state)
        cur_status = str(state.get("status") or "")
        if cur_status in ("SENT", "RUNNING"):
            conv_active = bool(cs_ran and cs_rc == 0 and cs_data.get("in_progress") is True)
            if conv_active and cur_status == "SENT":
                state = _transition(state, "RUNNING", path, code="running")
                cur_status = "RUNNING"
            stopped = bool(
                cs_ran
                and cs_rc == 0
                and cs_data.get("ok", True) is not False
                and _conv_is_stopped(cs_data, int(cs_rc))
            )
            if stopped:
                if cur_status == "SENT":
                    state = _transition(state, "RUNNING", path, code="running")
                state = _transition(
                    state,
                    "FAILED",
                    path,
                    code="stopped_without_done",
                    extra={"result_path": res_path or state.get("result_path", "")},
                )
                return _public_result(state)

    return _public_result(state)


def poll_until_terminal(
    state_dir: Any = None,
    *,
    state_path: Any = None,
    deadline_sec: float = DEFAULT_DEADLINE_SEC,
    poll_interval_sec: float = DEFAULT_POLL_INTERVAL_SEC,
    helper_bin: Any = None,
    runner: Optional[Callable[..., Any]] = None,
    check_conv_status: bool = True,
    conv_status_timeout_sec: float = DEFAULT_CONV_STATUS_TIMEOUT_SEC,
    **kwargs: Any,
) -> Dict[str, Any]:
    """Poll by pure observation until terminal status or ``deadline_sec``.

    On deadline expiry, returns current nonterminal state (``RUNNING`` or
    ``MAYBE_SENT``) without sending anything. If given a positive ``deadline_sec``
    of ``0`` (or negative), performs exactly one observation and returns.
    """
    if state_path is None and kwargs.get("state_file") is not None:
        state_path = kwargs["state_file"]
    if isinstance(state_dir, dict):
        if state_path is None:
            state_path = state_dir.get("state_file") or state_dir.get("state_path")
        state_dir = state_dir.get("state_dir") or (str(Path(str(state_path)).parent) if state_path else None)
    if "poll_sec" in kwargs:
        poll_interval_sec = float(kwargs["poll_sec"])
    if "poll_interval" in kwargs:
        poll_interval_sec = float(kwargs["poll_interval"])
    if "timeout_sec" in kwargs and "deadline_sec" not in kwargs:
        deadline_sec = float(kwargs["timeout_sec"])
    try:
        budget = float(deadline_sec)
    except (TypeError, ValueError):
        budget = DEFAULT_DEADLINE_SEC
    try:
        interval = max(0.01, float(poll_interval_sec))
    except (TypeError, ValueError):
        interval = DEFAULT_POLL_INTERVAL_SEC

    start_mono = time.monotonic()
    last: Dict[str, Any] = {}
    while True:
        last = observe_task(
            state_dir=state_dir,
            state_path=state_path,
            helper_bin=helper_bin,
            runner=runner,
            check_conv_status=check_conv_status,
            conv_status_timeout_sec=conv_status_timeout_sec,
        )
        status_val = str(last.get("status") or "")
        if status_val in TERMINAL_STATUSES:
            return _public_result(last, deadline_expired=False)
        elapsed = time.monotonic() - start_mono
        remaining = budget - elapsed
        if remaining <= 0:
            break
        time.sleep(min(interval, remaining))

    cur_status = str(last.get("status") or "")
    code = "maybe_sent" if cur_status == "MAYBE_SENT" else "deadline_expired"
    return _public_result(last, code=code, deadline_expired=True, timed_out=True)


def status(
    state_dir: Any = None,
    **kwargs: Any,
) -> Dict[str, Any]:
    """Pure-observe ``status`` entry point."""
    return observe_task(state_dir=state_dir, **kwargs)


def wait(
    state_dir: Any = None,
    **kwargs: Any,
) -> Dict[str, Any]:
    """Pure-observe ``wait`` entry point (alias of ``poll_until_terminal``)."""
    return poll_until_terminal(state_dir=state_dir, **kwargs)


def run_task(
    snapshot_dir: Any = None,
    brief_path: Any = None,
    state_dir: Any = None,
    *,
    deadline_sec: float = DEFAULT_DEADLINE_SEC,
    poll_interval_sec: float = DEFAULT_POLL_INTERVAL_SEC,
    **kwargs: Any,
) -> Dict[str, Any]:
    """Dispatch once, then observe until terminal or ``deadline_sec``."""
    first = dispatch_task(snapshot_dir=snapshot_dir, brief_path=brief_path, state_dir=state_dir, **kwargs)
    if str(first.get("status") or "") not in NONTERMINAL_STATUSES:
        return first
    if first.get("status") == "PREPARED":
        return first
    return poll_until_terminal(
        state_dir=first.get("state_dir") or state_dir,
        state_path=first.get("state_file"),
        deadline_sec=deadline_sec,
        poll_interval_sec=poll_interval_sec,
        helper_bin=kwargs.get("helper_bin"),
        runner=kwargs.get("runner"),
        check_conv_status=bool(kwargs.get("check_conv_status", True)),
    )


dispatch_once = dispatch_task
submit_task = dispatch_task
