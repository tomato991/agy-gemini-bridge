#!/usr/bin/env python3
"""Optional macOS Gemini.app Task Mode backend adapter (PR-1 foundation).

Pure stdlib, Python 3.8+ compatible. Uses vendored MIT GeminiDock files under
``integrations/geminidock/`` without modifying them in place.

Security contract:
- Never connects a real project directory directly to Gemini.app.
- Default ``readonly`` mode exports a clean tracked snapshot, strips symlinks,
  hardlinks, ``.git`` pointers, and sensitive files, redacts all text files via
  ``sanitizer.redact_text``, and verifies post-run integrity.
- Fails closed on ``airgap = true``, malformed policy files, denied roots or
  company remotes, recursion (``AGY_BRIDGE_DEPTH >= 1``), and non-macOS hosts.
- PR-1 intentionally disables live dispatch (``not_enabled``) until PR-2 verifies
  Swift compilation, TCC, and Gemini.app UI probes on the target version.
"""
from __future__ import annotations

import argparse
import contextlib
import difflib
import hashlib
import io
import json
import os
import plistlib
import re
import shutil
import signal
import stat
import subprocess
import sys
import sysconfig
import tarfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

try:
    import fcntl as _fcntl
except ImportError:
    _fcntl = None

REPO_ROOT = Path(__file__).resolve().parent


def _resolve_integration_dir(subdir: str, marker_file: str) -> Path:
    local = REPO_ROOT / "integrations" / subdir
    if local.is_dir():
        return local
    try:
        import importlib.metadata as _im
        dist = _im.distribution("agy-gemini-bridge")
        for rec in dist.files or ():
            if rec.parts[-2:] == (subdir, marker_file):
                located = Path(dist.locate_file(rec)).parent
                if located.is_dir():
                    return located
    except Exception:
        pass
    import site
    candidates: List[str] = []
    data_root = sysconfig.get_path("data")
    if data_root:
        candidates.append(data_root)
    user_base = getattr(site, "USER_BASE", None)
    if user_base:
        candidates.append(str(user_base))
    for base in candidates:
        installed = Path(base) / "share" / "agy-gemini-bridge" / "integrations" / subdir
        if installed.is_dir():
            return installed
    return local


def _default_vendor_dir() -> Path:
    return _resolve_integration_dir("geminidock", "ax_helper.swift")


def _default_ext_vendor_dir() -> Path:
    return _resolve_integration_dir("gemini_app_ext", "gemini_app_controls.swift")


VENDOR_DIR = _default_vendor_dir()
EXT_VENDOR_DIR = _default_ext_vendor_dir()
DEFAULT_GEMINI_APP_PATH = Path("/Applications/Gemini.app")
DEFAULT_BASE_DIR = Path.home() / ".agy-bridge" / "gemini-app"
DEFAULT_MOUNTS_ROOT = DEFAULT_BASE_DIR / "mounts"
DEFAULT_MANIFESTS_ROOT = DEFAULT_BASE_DIR / "manifests"
DEFAULT_STATE_DIR = DEFAULT_BASE_DIR / "state"
DEFAULT_BIN_DIR = DEFAULT_BASE_DIR / "bin"
DEFAULT_HELPER_BIN = DEFAULT_BIN_DIR / "gemini-ax-helper"
DEFAULT_EXT_HELPER_BIN = DEFAULT_BIN_DIR / "gemini-app-controls"
MAX_HANDOFF_BYTES = 2 * 1024 * 1024
MAX_BRIEF_BYTES = 1024 * 1024
VALID_PROBE_VIEWS: Tuple[str, ...] = ("library", "images", "videos", "scheduled", "custom", "agent", "new-chat")
VALID_FILTER_ACTIONS: Tuple[str, ...] = ("status", "all", "needs-attention", "ready", "in-progress")
VALID_OPEN_VIEWS: Tuple[str, ...] = ("images", "videos", "library", "scheduled", "customize", "students", "your_day", "newchat", "needsattention", "vega")
_CONV_ID_RE = re.compile(r"^c_[0-9a-f]{8,32}$")
_AX_UI_THREAD_LOCK = threading.Lock()
_ALLOWED_HANDOFF_FILES = frozenset(("brief.md", "result.md", ".alive"))
_HANDOFF_DIR_RE = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{32}$")
TESTED_GEMINI_APP_VERSIONS: Tuple[str, ...] = ("1.153.4",)
VENDOR_SHA256: Dict[str, str] = {
    "ax_helper.swift": "ca08844e5f74c33ceba7291bf5a81e96490bf8bfc892d952e584d6bd86ea9a40",
    "gemini-app-run": "ab82eca277e488dd482478bd45b0a66fc73bff2f5aa11c571f8f95f5ee9b0af1",
    "run_status.py": "e08f43582a501fa2ddf024f6aa5e531df0b5b94ed38d4a43ed7fe4ecd0cf7b9b",
    "LICENSE": "09df9a65ddd87c0ec57fd3997b7f07bc8615e1e9beefa07f8c61286fa3a2be44",
}

DEFAULT_MAX_REPO_BYTES = 50 * 1024 * 1024
DEFAULT_MAX_FILES = 5000
_SAFE_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,95}$")
_DENIED_SEGMENTS = frozenset(("office", "pnc", "secrets", "credentials", ".ssh", ".aws", ".gnupg", ".kube"))
_DENIED_REMOTE_SUBSTRINGS = ("gitlab.wd.in", "/pnc/", ":pnc/", "pnc.git")
_DENIED_BASENAMES = frozenset(
    (
        ".env",
        ".netrc",
        ".npmrc",
        ".pypirc",
        ".git",
        ".gitmodules",
        ".gitattributes",
        "rclone.conf",
        "auth.json",
        "credentials.json",
        "application_default_credentials.json",
        "kubeconfig",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
    )
)
_DENIED_EXTS = frozenset((".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".kdbx"))
_DENIED_PREFIXES = (".env.", "id_rsa.", "id_ed25519.", "id_ecdsa.", "id_dsa.", "kubeconfig.", "api_key")
_SYSTEM_ROOTS = ("/", "/System", "/Library", "/Applications", "/private", "/etc", "/var", "/usr", "/bin", "/sbin", "/tmp")
_LIVE_SEND_ENABLED = True


class GeminiAppPolicyError(RuntimeError):
    """Fail-closed policy or safety-firewall violation."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def verify_vendor_checksums(vendor_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Verify vendored MIT files match pinned upstream SHA-256 checksums."""
    vdir = Path(vendor_dir) if vendor_dir is not None else VENDOR_DIR
    checked: Dict[str, Dict[str, Any]] = {}
    ok = True
    for name, expected in VENDOR_SHA256.items():
        fp = vdir / name
        if not fp.is_file() or fp.is_symlink():
            checked[name] = {"ok": False, "reason": "missing_or_symlink"}
            ok = False
            continue
        actual = _sha256_file(fp)
        match = actual == expected
        checked[name] = {"ok": match, "expected": expected, "actual": actual}
        if not match:
            ok = False
    return {"ok": ok, "vendor_dir": str(vdir), "files": checked}


def resolve_upstream_python(preferred: Optional[str] = None) -> Optional[str]:
    """Pick Python 3.9+ executable for running vendored ``gemini-app-run``."""
    candidates: List[str] = []
    if preferred:
        candidates.append(preferred)
    if sys.version_info >= (3, 9):
        candidates.append(sys.executable)
    for cand in ("/usr/bin/python3", shutil.which("python3") or ""):
        if cand and cand not in candidates:
            candidates.append(cand)
    for cand in candidates:
        if not os.path.isfile(cand) or not os.access(cand, os.X_OK):
            continue
        try:
            proc = subprocess.run(
                [cand, "-c", "import sys; print(sys.version_info[0], sys.version_info[1])"],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            if proc.returncode == 0:
                parts = proc.stdout.strip().split()
                if len(parts) == 2 and (int(parts[0]), int(parts[1])) >= (3, 9):
                    return cand
        except Exception:
            continue
    return None


def _check_recursion(env: Optional[Dict[str, str]] = None) -> None:
    environ = env if env is not None else os.environ
    raw = str(environ.get("AGY_BRIDGE_DEPTH") or "0").strip()
    try:
        depth = int(raw)
    except ValueError:
        raise GeminiAppPolicyError("recursion_blocked", "Invalid AGY_BRIDGE_DEPTH value")
    if depth >= 1:
        raise GeminiAppPolicyError("recursion_blocked", "AGY_BRIDGE_DEPTH >= 1 blocks nested Gemini.app dispatch")


def _load_project_policy(project_dir: Path) -> Dict[str, Any]:
    pol_path = project_dir / ".agy-bridge-policy.toml"
    if not pol_path.exists() and not pol_path.is_symlink():
        return {"airgap": False, "denied_patterns": [], "gemini_app_enabled": False}
    if pol_path.is_symlink() or not pol_path.is_file():
        raise GeminiAppPolicyError("policy_invalid", ".agy-bridge-policy.toml must be a regular file")
    try:
        text = pol_path.read_text(encoding="utf-8")
    except Exception as exc:
        raise GeminiAppPolicyError("policy_invalid", "Failed to read policy file: {}".format(exc))
    airgap = False
    m_ag = re.search(r"(?mi)^\s*airgap\s*=\s*(true|false)\b", text)
    if m_ag:
        airgap = m_ag.group(1).lower() == "true"
    elif re.search(r"(?mi)^\s*airgap\s*=", text):
        raise GeminiAppPolicyError("policy_invalid", "Invalid airgap value in .agy-bridge-policy.toml")
    gemini_enabled = False
    m_sec = re.search(r"(?ms)^\[gemini_app\]\s*(.*?)(?=^\[|\Z)", text)
    if m_sec:
        m_en = re.search(r"(?mi)^\s*enabled\s*=\s*(true|false)\b", m_sec.group(1))
        if m_en:
            gemini_enabled = m_en.group(1).lower() == "true"
    return {"airgap": airgap, "denied_patterns": [], "gemini_app_enabled": gemini_enabled}


def is_sensitive_rel_path(rel_path: str) -> bool:
    """Return True if a relative POSIX path matches credential/secret/company rules."""
    norm = rel_path.replace("\\", "/").lstrip("/")
    if not norm or norm.startswith("..") or "/../" in ("/" + norm + "/"):
        return True
    parts = [p.lower() for p in norm.split("/") if p]
    if any(p in _DENIED_SEGMENTS for p in parts):
        return True
    base = parts[-1]
    if base in _DENIED_BASENAMES:
        return True
    if any(base.startswith(pfx) for pfx in _DENIED_PREFIXES):
        return True
    if any(base.endswith(ext) for ext in _DENIED_EXTS):
        return True
    return False


def _git_remotes(project_dir: Path) -> List[str]:
    if not (project_dir / ".git").exists():
        return []
    try:
        proc = subprocess.run(
            ["git", "-C", str(project_dir), "remote", "-v"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        if proc.returncode != 0:
            return []
        return [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    except (OSError, subprocess.SubprocessError) as exc:
        raise GeminiAppPolicyError("git_remote_check_failed", "Cannot verify git remotes") from exc


def validate_project_dir(
    project_dir: Path,
    *,
    env: Optional[Dict[str, str]] = None,
    home_dir: Optional[Path] = None,
    max_repo_bytes: int = DEFAULT_MAX_REPO_BYTES,
    remotes_override: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Enforce P0 airgap, root, symlink, company-remote, and recursion checks."""
    _check_recursion(env=env)
    raw_path = Path(project_dir).expanduser()
    if raw_path.is_symlink():
        raise GeminiAppPolicyError("symlink_root_blocked", "Refusing symlink project root")
    if not raw_path.exists() or not raw_path.is_dir():
        raise GeminiAppPolicyError("invalid_project_dir", "Project directory does not exist")
    resolved = raw_path.resolve()
    home_resolved = (home_dir if home_dir is not None else Path.home()).resolve()
    if resolved == home_resolved:
        raise GeminiAppPolicyError("denied_root", "Refusing $HOME as a project root")
    for sys_root in _SYSTEM_ROOTS:
        if str(resolved) in (sys_root, os.path.realpath(sys_root)):
            raise GeminiAppPolicyError("denied_root", "Refusing system root: {}".format(sys_root))
    parts_lower = [p.lower() for p in resolved.parts]
    if "office" in parts_lower or "pnc" in parts_lower:
        raise GeminiAppPolicyError("company_path_blocked", "Refusing company-restricted path segment")
    policy = _load_project_policy(resolved)
    if policy["airgap"]:
        raise GeminiAppPolicyError("airgap_blocked", "airgap=true forbids Gemini.app dispatch")
    remotes = list(remotes_override) if remotes_override is not None else _git_remotes(resolved)
    for rem in remotes:
        low = rem.lower()
        if any(tok in low for tok in _DENIED_REMOTE_SUBSTRINGS):
            raise GeminiAppPolicyError("company_remote_blocked", "Refusing restricted git remote")
    return {
        "ok": True,
        "resolved_dir": str(resolved),
        "policy": policy,
        "max_repo_bytes": int(max_repo_bytes),
    }


def _safe_task_id(task_id: str) -> str:
    if not _SAFE_TASK_ID_RE.fullmatch(task_id or ""):
        raise GeminiAppPolicyError("invalid_task_id", "Invalid task_id format")
    return task_id


def _load_sanitizer():
    import sanitizer  # local pure-stdlib module
    return sanitizer


def _redact_and_write_bytes(src_bytes: bytes, dst: Path, san: Any) -> Tuple[int, int]:
    """Write bytes to dst (applying sanitizer.redact_text for UTF-8 text files)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if san.is_binary_bytes(src_bytes):
        data = src_bytes
        redactions = 0
    else:
        try:
            text = src_bytes.decode("utf-8")
        except UnicodeDecodeError:
            data = src_bytes
            redactions = 0
        else:
            redacted, redactions = san.redact_text(text)
            data = redacted.encode("utf-8")
    with dst.open("wb") as fh:
        fh.write(data)
    os.chmod(str(dst), 0o400)
    return len(data), int(redactions)


def _iter_git_archive_entries(project_dir: Path, max_bytes: int, max_files: int) -> List[Tuple[str, bytes]]:
    proc = subprocess.run(
        ["git", "-C", str(project_dir), "archive", "--format=tar", "HEAD"],
        capture_output=True,
        timeout=30.0,
        check=False,
    )
    if proc.returncode != 0:
        raise GeminiAppPolicyError("git_archive_failed", proc.stderr.decode("utf-8", errors="replace").strip() or "git archive failed")
    entries: List[Tuple[str, bytes]] = []
    total = 0
    with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as tf:
        for member in tf.getmembers():
            if not member.isfile() or member.issym() or member.islnk():
                continue
            rel = member.name[2:] if member.name.startswith("./") else member.name
            if is_sensitive_rel_path(rel):
                continue
            if len(entries) >= max_files:
                raise GeminiAppPolicyError("repo_too_many_files", "Snapshot exceeds max_files={}".format(max_files))
            fobj = tf.extractfile(member)
            if fobj is None:
                continue
            raw = fobj.read()
            total += len(raw)
            if total > max_bytes:
                raise GeminiAppPolicyError("repo_too_large", "Snapshot exceeds max_repo_bytes={}".format(max_bytes))
            entries.append((rel, raw))
    return entries


def _iter_plain_dir_entries(project_dir: Path, max_bytes: int, max_files: int) -> List[Tuple[str, bytes]]:
    entries: List[Tuple[str, bytes]] = []
    total = 0
    for cur_root, dirs, files in os.walk(str(project_dir), followlinks=False):
        dirs[:] = sorted(d for d in dirs if d.lower() not in _DENIED_SEGMENTS and d != ".git")
        for fname in sorted(files):
            fp = Path(cur_root) / fname
            try:
                st = os.lstat(str(fp))
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode) or st.st_nlink > 1:
                continue
            rel = fp.relative_to(project_dir).as_posix()
            if is_sensitive_rel_path(rel):
                continue
            if len(entries) >= max_files:
                raise GeminiAppPolicyError("repo_too_many_files", "Snapshot exceeds max_files={}".format(max_files))
            total += int(st.st_size)
            if total > max_bytes:
                raise GeminiAppPolicyError("repo_too_large", "Snapshot exceeds max_repo_bytes={}".format(max_bytes))
            entries.append((rel, fp.read_bytes()))
    return entries


def build_sanitized_snapshot(
    project_dir: Path,
    task_id: str,
    *,
    mounts_root: Optional[Path] = None,
    manifests_root: Optional[Path] = None,
    max_repo_bytes: int = DEFAULT_MAX_REPO_BYTES,
    max_files: int = DEFAULT_MAX_FILES,
    env: Optional[Dict[str, str]] = None,
    home_dir: Optional[Path] = None,
    remotes_override: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Create a read-only sanitized snapshot mount and store its oracle manifest outside."""
    tid = _safe_task_id(task_id)
    check = validate_project_dir(
        project_dir,
        env=env,
        home_dir=home_dir,
        max_repo_bytes=max_repo_bytes,
        remotes_override=remotes_override,
    )
    resolved = Path(check["resolved_dir"])
    m_root = (mounts_root if mounts_root is not None else DEFAULT_MOUNTS_ROOT).expanduser().resolve()
    o_root = (manifests_root if manifests_root is not None else DEFAULT_MANIFESTS_ROOT).expanduser().resolve()
    m_root.mkdir(parents=True, exist_ok=True)
    o_root.mkdir(parents=True, exist_ok=True)
    os.chmod(str(m_root), 0o700)
    os.chmod(str(o_root), 0o700)
    snap_dir = m_root / tid
    manifest_path = o_root / "{}.json".format(tid)
    try:
        manifest_fd = os.open(str(manifest_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise GeminiAppPolicyError("manifest_exists", "Snapshot manifest already exists: {}".format(tid))

    snap_created = False
    try:
        try:
            snap_dir.mkdir(mode=0o700, exist_ok=False)
        except FileExistsError:
            raise GeminiAppPolicyError("snapshot_exists", "Snapshot directory already exists: {}".format(tid))
        snap_created = True
        is_git = (resolved / ".git").exists()
        raw_entries = (
            _iter_git_archive_entries(resolved, max_repo_bytes, max_files)
            if is_git
            else _iter_plain_dir_entries(resolved, max_repo_bytes, max_files)
        )
        san = _load_sanitizer()
        file_hashes: Dict[str, str] = {}
        total_bytes = 0
        total_redactions = 0
        for rel, raw in raw_entries:
            dst = (snap_dir / rel).resolve()
            if snap_dir not in dst.parents:
                raise GeminiAppPolicyError("path_escape", "Refusing path escaping snapshot dir: {}".format(rel))
            written_len, red = _redact_and_write_bytes(raw, dst, san)
            total_bytes += written_len
            total_redactions += red
            file_hashes[rel] = _sha256_file(dst)

        manifest = {
            "schema": "agy_gemini_app_snapshot/1",
            "task_id": tid,
            "source_dir": str(resolved),
            "snapshot_dir": str(snap_dir),
            "created_ts": time.time(),
            "file_count": len(file_hashes),
            "total_bytes": total_bytes,
            "redaction_count": total_redactions,
            "files": file_hashes,
        }
        payload = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
        view = memoryview(payload)
        written = 0
        while written < len(view):
            written += os.write(manifest_fd, view[written:])
        os.close(manifest_fd)
        manifest_fd = -1
        os.chmod(str(manifest_path), 0o600)
    except BaseException:
        if manifest_fd >= 0:
            os.close(manifest_fd)
        try:
            manifest_path.unlink()
        except OSError:
            pass
        if snap_created:
            shutil.rmtree(str(snap_dir), ignore_errors=True)
        raise
    return {
        "ok": True,
        "task_id": tid,
        "snapshot_dir": str(snap_dir),
        "manifest_path": str(manifest_path),
        "file_count": len(file_hashes),
        "total_bytes": total_bytes,
        "redaction_count": total_redactions,
    }


def verify_snapshot_readonly(
    snapshot_dir: Path,
    manifest_path: Path,
    *,
    allowed_handoff_dirs: Tuple[str, ...] = (),
) -> Dict[str, Any]:
    """Fail-closed check that no file in a readonly snapshot was added, deleted, or modified.

    When ``allowed_handoff_dirs`` includes ``".gemini-task"``, permits only
    regular, non-symlink, single-link handoff files matching
    ``.gemini-task/<task_ts>/{brief.md,result.md,.alive}``.
    """
    snap = Path(snapshot_dir).resolve()
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    expected: Dict[str, str] = dict(manifest.get("files") or {})
    violations: List[Dict[str, str]] = []
    seen = set()
    handoff_set = frozenset(allowed_handoff_dirs)
    for cur_root, dirs, files in os.walk(str(snap), followlinks=False):
        for dname in list(dirs):
            dp = Path(cur_root) / dname
            if dp.is_symlink():
                violations.append({"path": dp.relative_to(snap).as_posix(), "reason": "symlink_created"})
                dirs.remove(dname)
        for fname in sorted(files):
            fp = Path(cur_root) / fname
            rel = fp.relative_to(snap).as_posix()
            parts = rel.split("/")
            is_handoff = (
                len(parts) == 3
                and parts[0] in handoff_set
                and bool(_HANDOFF_DIR_RE.match(parts[1]))
                and parts[2] in _ALLOWED_HANDOFF_FILES
            )
            try:
                st = os.lstat(str(fp))
            except OSError:
                violations.append({"path": rel, "reason": "stat_failed"})
                continue
            if not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode) or st.st_nlink > 1:
                violations.append({"path": rel, "reason": "non_regular_or_link"})
                continue
            if is_handoff and rel not in expected:
                continue
            seen.add(rel)
            if rel not in expected:
                violations.append({"path": rel, "reason": "unexpected_file"})
                continue
            if _sha256_file(fp) != expected[rel]:
                violations.append({"path": rel, "reason": "content_modified"})
    for missing in sorted(set(expected) - seen):
        violations.append({"path": missing, "reason": "file_deleted"})
    return {
        "ok": not violations,
        "status": "ok" if not violations else "readonly_violation",
        "violations": violations,
    }


def validate_edit_mode_preconditions(
    project_dir: Path,
    *,
    allow_edit: bool,
    env: Optional[Dict[str, str]] = None,
    home_dir: Optional[Path] = None,
    remotes_override: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Gate --allow-edit: explicit opt-in, clean git tree, and all P0 checks."""
    if not allow_edit:
        raise GeminiAppPolicyError("edit_not_allowed", "--allow-edit is required for write mode")
    info = validate_project_dir(project_dir, env=env, home_dir=home_dir, remotes_override=remotes_override)
    resolved = Path(info["resolved_dir"])
    if not (resolved / ".git").exists():
        raise GeminiAppPolicyError("edit_requires_git", "--allow-edit requires a clean git repository")
    proc = subprocess.run(
        ["git", "-C", str(resolved), "status", "--porcelain"],
        capture_output=True,
        text=True,
        timeout=10.0,
        check=False,
    )
    if proc.returncode != 0 or proc.stdout.strip():
        raise GeminiAppPolicyError("dirty_worktree", "--allow-edit refuses a dirty git worktree")
    return {
        "ok": True,
        "resolved_dir": str(resolved),
        "isolation_note": "same_uid_not_os_sandbox; use credential-free clone; review output as diff only",
    }


def _read_gemini_app_version(app_path: Path = DEFAULT_GEMINI_APP_PATH) -> Optional[str]:
    info_plist = app_path / "Contents" / "Info.plist"
    if not info_plist.is_file():
        return None
    try:
        with info_plist.open("rb") as fh:
            data = plistlib.load(fh)
        ver = str(data.get("CFBundleShortVersionString") or "").strip()
        return ver or None
    except Exception:
        return None


def _is_gemini_app_running(runner: Optional[Callable[..., Any]] = None) -> bool:
    if sys.platform != "darwin":
        return False
    run_fn = runner if runner is not None else subprocess.run
    try:
        proc = run_fn(["pgrep", "-x", "Gemini"], capture_output=True, text=True, timeout=2.0, check=False)
        return proc.returncode == 0 and bool((proc.stdout or "").strip())
    except Exception:
        return False


def _upstream_env(
    *,
    helper_bin: Path,
    state_dir: Path,
    mounts_root: Path,
    base_env: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    env["GEMINI_APP_RUN_HELPER_BIN"] = str(helper_bin)
    env["GEMINI_APP_RUN_STATE_DIR"] = str(state_dir)
    env["GEMINI_APP_RUN_PARENT_ROOTS"] = str(mounts_root)
    depth_raw = str(env.get("AGY_BRIDGE_DEPTH") or "0").strip()
    try:
        depth = int(depth_raw) if depth_raw else 0
    except ValueError:
        raise GeminiAppPolicyError("recursion_blocked", "Malformed AGY_BRIDGE_DEPTH: {}".format(depth_raw))
    env["AGY_BRIDGE_DEPTH"] = str(max(1, depth + 1))
    return env


def _compile_swift_helper(
    src: Path,
    target: Path,
    *,
    platform_name: Optional[str] = None,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Atomically compile a standalone Swift AX CLI with codesign verification."""
    plat = platform_name if platform_name is not None else sys.platform
    if plat != "darwin":
        raise GeminiAppPolicyError("unsupported_platform", "Gemini.app AX helper builds on macOS only")
    if not src.is_file() or src.is_symlink():
        raise GeminiAppPolicyError("swift_source_missing", "Swift helper source missing or symlink: {}".format(src))
    target.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(str(target.parent), 0o700)
    tmp_bin = target.with_name(".{}.{}.{}.tmp".format(target.name, os.getpid(), int(time.time() * 1000)))
    run_fn = runner if runner is not None else subprocess.run
    try:
        comp = run_fn(
            [
                "swiftc",
                "-O",
                "-warnings-as-errors",
                "-framework",
                "Cocoa",
                "-framework",
                "ApplicationServices",
                str(src),
                "-o",
                str(tmp_bin),
            ],
            capture_output=True,
            text=True,
            timeout=120.0,
            check=False,
        )
        if comp.returncode != 0:
            raise GeminiAppPolicyError(
                "swift_build_failed",
                (comp.stderr or comp.stdout or "swiftc failed").strip()[:500],
            )
        lipo = run_fn(["lipo", "-archs", str(tmp_bin)], capture_output=True, text=True, timeout=10.0, check=False)
        archs = (lipo.stdout or "").strip() if lipo.returncode == 0 else ""
        if not archs:
            raise GeminiAppPolicyError("lipo_check_failed", "Failed to verify compiled helper architectures")
        cs_v = run_fn(["codesign", "-v", str(tmp_bin)], capture_output=True, text=True, timeout=10.0, check=False)
        if cs_v.returncode != 0:
            cs_s = run_fn(
                ["codesign", "--force", "--sign", "-", str(tmp_bin)],
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
            )
            if cs_s.returncode != 0:
                raise GeminiAppPolicyError("codesign_failed", (cs_s.stderr or "ad-hoc codesign failed").strip())
            cs_v2 = run_fn(["codesign", "-v", str(tmp_bin)], capture_output=True, text=True, timeout=10.0, check=False)
            if cs_v2.returncode != 0:
                raise GeminiAppPolicyError("codesign_verify_failed", (cs_v2.stderr or "codesign -v failed").strip())
        if tmp_bin.exists():
            os.chmod(str(tmp_bin), 0o700)
        os.replace(str(tmp_bin), str(target))
        return {"ok": True, "helper_bin": str(target), "archs": archs, "codesign_ok": True}
    except BaseException:
        try:
            if tmp_bin.exists():
                tmp_bin.unlink()
        except OSError:
            pass
        raise


def build_ax_helper(
    *,
    vendor_dir: Optional[Path] = None,
    helper_bin: Optional[Path] = None,
    platform_name: Optional[str] = None,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Atomically compile vendored ``ax_helper.swift`` outside the repo checkout."""
    plat = platform_name if platform_name is not None else sys.platform
    if plat != "darwin":
        raise GeminiAppPolicyError("unsupported_platform", "Gemini.app AX helper builds on macOS only")
    vdir = Path(vendor_dir) if vendor_dir is not None else VENDOR_DIR
    vendor = verify_vendor_checksums(vdir)
    if not vendor["ok"]:
        raise GeminiAppPolicyError("vendor_checksum_mismatch", "Vendored GeminiDock checksum mismatch")
    target = Path(helper_bin).expanduser() if helper_bin is not None else DEFAULT_HELPER_BIN
    return _compile_swift_helper(vdir / "ax_helper.swift", target, platform_name=plat, runner=runner)


def build_ext_helper(
    *,
    ext_vendor_dir: Optional[Path] = None,
    helper_bin: Optional[Path] = None,
    platform_name: Optional[str] = None,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Atomically compile Phase A companion helper ``gemini_app_controls.swift``."""
    vdir = Path(ext_vendor_dir) if ext_vendor_dir is not None else EXT_VENDOR_DIR
    target = Path(helper_bin).expanduser() if helper_bin is not None else DEFAULT_EXT_HELPER_BIN
    return _compile_swift_helper(vdir / "gemini_app_controls.swift", target, platform_name=platform_name, runner=runner)


def _safe_read_handoff_file(
    path: Path,
    max_bytes: int = MAX_HANDOFF_BYTES,
) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """Read a handoff file only if it is a single-link regular file within max_bytes."""
    p_str = str(path)
    try:
        st = os.lstat(p_str)
    except OSError as exc:
        return None, {"reason": "stat_failed", "path": p_str, "detail": str(exc)}
    if stat.S_ISLNK(st.st_mode):
        return None, {"reason": "symlink_handoff_file", "path": p_str}
    if not stat.S_ISREG(st.st_mode):
        return None, {"reason": "non_regular_handoff_file", "path": p_str}
    if st.st_nlink != 1:
        return None, {"reason": "hardlink_handoff_file", "path": p_str}
    if st.st_size > max_bytes:
        return None, {"reason": "oversize_handoff_file", "path": p_str, "size": int(st.st_size)}
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = -1
    try:
        fd = os.open(p_str, flags)
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or fst.st_nlink != 1:
            return None, {"reason": "non_regular_handoff_file", "path": p_str}
        if fst.st_ino != st.st_ino or fst.st_dev != st.st_dev:
            return None, {"reason": "handoff_file_changed", "path": p_str}
        if fst.st_size > max_bytes:
            return None, {"reason": "oversize_handoff_file", "path": p_str, "size": int(fst.st_size)}
        chunks: List[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(65536, max_bytes - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return None, {"reason": "oversize_handoff_file", "path": p_str, "size": total}
            chunks.append(chunk)
        return b"".join(chunks).decode("utf-8", errors="replace"), None
    except OSError as exc:
        return None, {"reason": "open_failed", "path": p_str, "detail": str(exc)}
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _thread_lock_for(_lock_key: str) -> threading.Lock:
    return _AX_UI_THREAD_LOCK


@contextlib.contextmanager
def _ax_ui_lease(state_dir: Path) -> Iterator[None]:
    """Serialize live Gemini.app AX UI operations via flock + in-process lock."""
    s_dir = Path(state_dir).expanduser().resolve()
    s_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(str(s_dir), 0o700)
    except OSError:
        pass
    lock_path = s_dir / "ax_ui.lock"
    t_lock = _thread_lock_for(str(lock_path))
    fh = None
    with t_lock:
        try:
            if _fcntl is not None:
                fh = open(str(lock_path), "a+b")
                try:
                    os.chmod(str(lock_path), 0o600)
                except OSError:
                    pass
                _fcntl.flock(fh.fileno(), _fcntl.LOCK_EX)
            yield
        finally:
            if fh is not None:
                try:
                    _fcntl.flock(fh.fileno(), _fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    fh.close()
                except OSError:
                    pass


def _normalize_foreground(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        name = str(raw.get("name") or "").strip()
        pid_val = raw.get("pid")
        pid: Optional[int] = None
        if pid_val is not None and pid_val != "":
            try:
                pid = int(pid_val)
            except (TypeError, ValueError):
                pid = None
        return {"name": name, "pid": pid}
    if isinstance(raw, str):
        return {"name": raw.strip(), "pid": None}
    return {"name": "", "pid": None}


def _get_foreground_app(platform_name: Optional[str] = None) -> Dict[str, Any]:
    plat = platform_name if platform_name is not None else sys.platform
    if plat != "darwin":
        return {"name": "", "pid": None}
    try:
        proc = subprocess.run(
            [
                "osascript",
                "-e",
                'tell application "System Events" to get {name, unix id} of first application process whose frontmost is true',
            ],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if proc.returncode != 0:
            return {"name": "", "pid": None}
        out = (proc.stdout or "").strip()
        if not out:
            return {"name": "", "pid": None}
        parts = [p.strip() for p in out.rsplit(",", 1)]
        if len(parts) == 2:
            try:
                return {"name": parts[0], "pid": int(parts[1])}
            except ValueError:
                return {"name": out, "pid": None}
        return {"name": out, "pid": None}
    except Exception:
        return {"name": "", "pid": None}


def _read_json_shared_once(path: Path, max_bytes: int) -> Optional[Dict[str, Any]]:
    try:
        lst = os.lstat(str(path))
    except OSError:
        return None
    if not stat.S_ISREG(lst.st_mode):
        return None
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    fd = -1
    locked = False
    try:
        fd = os.open(str(path), flags)
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or fst.st_size > max_bytes:
            return None
        if _fcntl is not None:
            acquired = False
            for _ in range(5):
                try:
                    _fcntl.flock(fd, _fcntl.LOCK_SH | _fcntl.LOCK_NB)
                    acquired = True
                    break
                except OSError:
                    time.sleep(0.01)
            if not acquired:
                return None
            locked = True
        chunks: List[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(65536, max_bytes + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return None
            chunks.append(chunk)
        raw = b"".join(chunks)
        if not raw.strip():
            return None
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    finally:
        if fd >= 0:
            if locked and _fcntl is not None:
                try:
                    _fcntl.flock(fd, _fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                os.close(fd)
            except OSError:
                pass


def _read_json_shared(path: Path, max_bytes: int = 16 * 1024 * 1024) -> Optional[Dict[str, Any]]:
    """Read a JSON object under a bounded non-blocking shared lock with one retry."""
    for attempt in range(2):
        data = _read_json_shared_once(path, max_bytes)
        if data is not None:
            return data
        if attempt == 0:
            time.sleep(0.01)
    return None


def _latest_unfinished_conv_ids(state_dir: Path) -> Optional[set]:
    """Mirror upstream gemini-app-run _latest_task_unfinished_conv_ids (fail closed on unreadable state)."""
    latest: Dict[str, Tuple[float, str, str]] = {}
    tasks_dir = Path(state_dir).expanduser() / "tasks"
    if not tasks_dir.is_dir():
        return set()
    for sf in sorted(tasks_dir.glob("*.json")):
        if sf.is_symlink():
            continue
        st = _read_json_shared(sf)
        if st is None:
            return None
        cid = str(st.get("conv_id") or "")
        if not cid:
            continue
        try:
            ts = float(st.get("started_ts") or 0.0)
        except (TypeError, ValueError):
            ts = 0.0
        prev = latest.get(cid)
        if prev is None or ts >= prev[0]:
            latest[cid] = (ts, str(st.get("status") or ""), str(st.get("app_state") or ""))
    return {
        cid
        for cid, (_ts, status, app_state) in latest.items()
        if status != "done" or app_state == "needs_attention"
    }


def _count_free_pool_slots(state_dir: Path, mounts_root: Optional[Path] = None) -> int:
    s_dir = Path(state_dir).expanduser()
    pool_file = s_dir / "conv_pool.json"
    data = _read_json_shared(pool_file)
    if data is None:
        return 0
    convs = data.get("conversations")
    if not isinstance(convs, dict):
        return 0
    unfinished_convs = _latest_unfinished_conv_ids(s_dir)
    if unfinished_convs is None:
        return 0
    target_mount = os.path.realpath(str(Path(mounts_root).expanduser())) if mounts_root is not None else ""
    now = time.time()
    count = 0
    for cid, entry in convs.items():
        if not isinstance(entry, dict):
            continue
        if str(entry.get("status") or "").strip().lower() != "idle":
            continue
        try:
            if float(entry.get("reserved_until") or 0.0) > now:
                continue
        except (TypeError, ValueError):
            continue
        last_done = entry.get("last_done")
        last_outcome = str(entry.get("last_outcome") or "").strip().lower()
        if last_done is not None and last_done is not True:
            continue
        if last_outcome and last_outcome != "done":
            continue
        if last_done is None and str(cid) in unfinished_convs:
            continue
        if target_mount:
            mount_raw = str(entry.get("mount_dir") or "").strip()
            if not mount_raw or os.path.realpath(mount_raw) != target_mount:
                continue
        count += 1
    return count


def _run_helper_json(
    helper_bin: Path,
    args: Sequence[str],
    *,
    timeout_sec: float = 10.0,
    runner: Optional[Callable[..., Any]] = None,
) -> Tuple[int, Dict[str, Any]]:
    run_fn = runner if runner is not None else subprocess.run
    try:
        proc = run_fn(
            [str(helper_bin)] + list(args),
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except Exception as exc:
        return 1, {"ok": False, "error": str(exc)}
    raw = (proc.stdout or "").strip()
    if not raw:
        return int(proc.returncode or 1), {"ok": False, "error": (proc.stderr or "empty helper output").strip()}
    try:
        data = json.loads(raw.splitlines()[-1])
    except ValueError:
        return int(proc.returncode or 1), {"ok": False, "error": raw[:300]}
    if not isinstance(data, dict):
        return int(proc.returncode or 1), {"ok": False, "error": "non-object helper output"}
    return int(proc.returncode), data


def probe_ax_controls(
    helper_bin: Path,
    *,
    mounts_root: Path = DEFAULT_MOUNTS_ROOT,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Run read-only AX probes required before live dispatch."""
    c_rc, c_data = _run_helper_json(helper_bin, ["check"], runner=runner)
    r_rc, r_data = _run_helper_json(helper_bin, ["composer-ready"], runner=runner)
    m_rc, m_data = _run_helper_json(helper_bin, ["read-model"], runner=runner)
    rm_rc, rm_data = _run_helper_json(
        helper_bin,
        ["resolve-mount", "--dir", str(Path(mounts_root).expanduser())],
        runner=runner,
    )
    ax_trusted = bool(c_rc == 0 and c_data.get("ok"))
    gemini_running = bool(c_data.get("gemini_running") or r_data.get("gemini_running"))
    composer_ready = bool(r_rc == 0 and r_data.get("composer_ready"))
    model_readable = bool(m_rc == 0 and m_data.get("model_readable"))
    model_tier = str(m_data.get("model_tier") or "")
    connected_folders = list(c_data.get("connected_folders") or [])
    mounts_folder_mode = str(rm_data.get("folder_mode") or "unconnected") if rm_rc == 0 and rm_data.get("ok") else "unconnected"
    controls_ok = bool(ax_trusted and gemini_running and composer_ready and model_readable)
    return {
        "ok": bool(controls_ok and mounts_folder_mode in ("exact", "parent")),
        "ax_trusted": ax_trusted,
        "gemini_running": gemini_running,
        "composer_ready": composer_ready,
        "model_readable": model_readable,
        "model_tier": model_tier,
        "connected_folders": connected_folders,
        "mounts_folder_mode": mounts_folder_mode,
        "controls_ok": controls_ok,
        "check_error": "" if ax_trusted else str(c_data.get("error") or ""),
    }


def _copy_baseline_tree(snapshot_dir: Path, baseline_dir: Path) -> None:
    if baseline_dir.exists():
        shutil.rmtree(str(baseline_dir))
    baseline_dir.mkdir(parents=True, mode=0o700)
    for cur_root, dirs, files in os.walk(str(snapshot_dir), followlinks=False):
        dirs[:] = sorted(d for d in dirs if not (d == ".gemini-task" and cur_root == str(snapshot_dir)))
        for fname in sorted(files):
            src = Path(cur_root) / fname
            rel = src.relative_to(snapshot_dir)
            dst = baseline_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(src), str(dst), follow_symlinks=False)


def _diff_is_binary(raw: Optional[bytes]) -> bool:
    if raw is None:
        return False
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        return True
    return b"\x00" in raw


def _diff_text_lines(raw: Optional[bytes]) -> List[str]:
    if not raw:
        return []
    return re.findall(r"[^\n]*\n|[^\n]+", raw.decode("utf-8"))


def _patch_no_eof_newline(diff_lines: Sequence[str]) -> str:
    out: List[str] = []
    for i, line in enumerate(diff_lines):
        if i < 2 or line.startswith("@@ "):
            out.append(line if line.endswith("\n") else line + "\n")
        elif line.endswith("\n"):
            out.append(line)
        else:
            out.append(line + "\n\\ No newline at end of file\n")
    return "".join(out)


def _read_diff_regular_bytes(path: Optional[Path]) -> Tuple[Optional[bytes], bool]:
    """Read a regular file without following symlinks or blocking on special files."""
    if path is None:
        return None, False
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = -1
    try:
        fd = os.open(str(path), flags)
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            return None, True
        chunks: List[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks), False
    except OSError:
        return None, True
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _compute_unified_diff(baseline_dir: Path, edited_dir: Path) -> str:
    def _collect(root: Path) -> Dict[str, Path]:
        out: Dict[str, Path] = {}
        if not root.is_dir():
            return out
        for cur_root, dirs, files in os.walk(str(root), followlinks=False):
            dirs[:] = sorted(d for d in dirs if not (d == ".gemini-task" and cur_root == str(root)))
            kept_dirs: List[str] = []
            for dname in dirs:
                dp = Path(cur_root) / dname
                if dp.is_symlink():
                    out[dp.relative_to(root).as_posix()] = dp
                else:
                    kept_dirs.append(dname)
            dirs[:] = kept_dirs
            for fname in sorted(files):
                fp = Path(cur_root) / fname
                out[fp.relative_to(root).as_posix()] = fp
        return out

    base_map = _collect(baseline_dir)
    edit_map = _collect(edited_dir)
    chunks: List[str] = []
    for rel in sorted(set(base_map) | set(edit_map)):
        bp = base_map.get(rel)
        ep = edit_map.get(rel)
        b_st = os.lstat(str(bp)) if bp is not None else None
        e_st = os.lstat(str(ep)) if ep is not None else None
        b_is_link = b_st is not None and stat.S_ISLNK(b_st.st_mode)
        e_is_link = e_st is not None and stat.S_ISLNK(e_st.st_mode)
        if b_is_link and e_is_link:
            if os.readlink(str(bp)) == os.readlink(str(ep)):
                continue
            chunks.append("Symlink modified/created at b/{} -> {}\n".format(rel, os.readlink(str(ep))))
            continue
        if e_is_link:
            chunks.append("Symlink modified/created at b/{} -> {}\n".format(rel, os.readlink(str(ep))))
            continue
        if b_is_link:
            chunks.append("Symlink removed/replaced at a/{}\n".format(rel))
            continue
        if e_st is not None and not stat.S_ISREG(e_st.st_mode):
            chunks.append("Special file created/modified at b/{}\n".format(rel))
            continue
        if b_st is not None and not stat.S_ISREG(b_st.st_mode):
            chunks.append("Special file removed/replaced at a/{}\n".format(rel))
            continue
        b_raw, b_special = _read_diff_regular_bytes(bp)
        e_raw, e_special = _read_diff_regular_bytes(ep)
        if b_special:
            chunks.append("Special file removed/replaced at a/{}\n".format(rel))
            continue
        if e_special:
            chunks.append("Special file created/modified at b/{}\n".format(rel))
            continue
        if b_raw is not None and e_raw is not None and b_raw == e_raw:
            continue
        if _diff_is_binary(b_raw) or _diff_is_binary(e_raw):
            chunks.append("diff --git a/{0} b/{0}\nBinary files a/{0} and b/{0} differ\n".format(rel))
            continue
        if b_raw is None and e_raw is not None:
            header = "diff --git a/{0} b/{0}\nnew file mode 100644\n".format(rel)
            if not e_raw:
                chunks.append(header + "--- /dev/null\n+++ b/{0}\n".format(rel))
            else:
                e_lines = _diff_text_lines(e_raw)
                diff = list(difflib.unified_diff([], e_lines, fromfile="/dev/null", tofile="b/" + rel))
                chunks.append(header + _patch_no_eof_newline(diff))
            continue
        if b_raw is not None and e_raw is None:
            header = "diff --git a/{0} b/{0}\ndeleted file mode 100644\n".format(rel)
            if not b_raw:
                chunks.append(header + "--- a/{0}\n+++ /dev/null\n".format(rel))
            else:
                b_lines = _diff_text_lines(b_raw)
                diff = list(difflib.unified_diff(b_lines, [], fromfile="a/" + rel, tofile="/dev/null"))
                chunks.append(header + _patch_no_eof_newline(diff))
            continue
        b_lines = _diff_text_lines(b_raw)
        e_lines = _diff_text_lines(e_raw)
        diff = list(difflib.unified_diff(b_lines, e_lines, fromfile="a/" + rel, tofile="b/" + rel))
        if diff:
            chunks.append("diff --git a/{0} b/{0}\n".format(rel) + _patch_no_eof_newline(diff))
    return "".join(chunks)


def _list_handoff_dirs(snap_dir: Path) -> set:
    root = snap_dir / ".gemini-task"
    if not root.is_dir():
        return set()
    return {p.name for p in root.iterdir() if p.is_dir()}


def _list_task_state_files(state_dir: Path) -> set:
    tasks_dir = state_dir / "tasks"
    if not tasks_dir.is_dir():
        return set()
    return {p.name for p in tasks_dir.glob("*.json")}


def _find_task_state_metadata(
    state_dir: Path,
    snap_dir: Path,
    before_files: set,
    since: float = 0.0,
    conv_id: Optional[str] = None,
) -> Dict[str, Any]:
    tasks_dir = state_dir / "tasks"
    if not tasks_dir.is_dir():
        return {}
    snap_resolved = str(Path(snap_dir).resolve())
    target_conv = str(conv_id).strip() if conv_id is not None else ""
    candidates: List[Tuple[int, float, Dict[str, Any]]] = []
    for fp in tasks_dir.glob("*.json"):
        try:
            st = fp.stat()
            if fp.name in before_files and st.st_mtime < since:
                continue
            data = _read_json_shared(fp)
            if data is None:
                continue
        except Exception:
            continue
        if not (isinstance(data, dict) and str(data.get("dir") or "") == snap_resolved):
            continue
        rec_conv = str(data.get("conv_id") or "").strip()
        exact_conv = 1 if (target_conv and rec_conv == target_conv) else 0
        candidates.append((exact_conv, st.st_mtime, data))
    if not candidates:
        return {}
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return candidates[0][2]


def _extract_retry_telemetry(meta: Dict[str, Any]) -> Dict[str, Any]:
    keys = ("continue_count", "redispatch_count", "quality_followups")
    vals: Dict[str, Optional[int]] = {}
    all_valid = isinstance(meta, dict)
    for k in keys:
        raw = meta.get(k) if isinstance(meta, dict) else None
        if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
            vals[k] = int(raw)
        else:
            vals[k] = None
            all_valid = False
    if all_valid:
        auto_retried: Optional[bool] = any((vals[k] or 0) > 0 for k in keys)
        retry_status = "observed"
    else:
        auto_retried = None
        retry_status = "UNKNOWN"
    return {
        "continue_count": vals["continue_count"],
        "redispatch_count": vals["redispatch_count"],
        "quality_followups": vals["quality_followups"],
        "auto_retried": auto_retried,
        "retry_status": retry_status,
        "upstream_retry_policy": "upstream_auto_continue",
    }


def _write_task_brief(state_dir: Path, task_id: str, prompt_text: str, *, allow_edit: bool) -> Tuple[Path, int]:
    briefs_dir = state_dir / "briefs"
    briefs_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(str(briefs_dir), 0o700)
    san = _load_sanitizer()
    redacted_prompt, redaction_count = san.redact_text(prompt_text)
    mode_rule = (
        "You may edit files ONLY inside this mounted snapshot copy; do not touch any parent or external directory."
        if allow_edit
        else "READ-ONLY MODE: Do NOT create, modify, rename, or delete any file outside the .gemini-task handoff folder."
    )
    body = (
        "# Task\n\n"
        + mode_rule
        + "\n\n"
        + redacted_prompt.strip()
        + "\n\n"
        + "## Output Requirement\n"
        + "Write the final answer to result.md inside this task's .gemini-task/<timestamp>/ folder and end the last line with DONE.\n"
    )
    brief_path = briefs_dir / "{}.md".format(task_id)
    brief_path.write_text(body, encoding="utf-8")
    os.chmod(str(brief_path), 0o600)
    return brief_path, int(redaction_count)


def run_pool_command(
    action: str,
    *,
    mounts_root: Optional[Path] = None,
    count: int = 1,
    vendor_dir: Optional[Path] = None,
    helper_bin: Optional[Path] = None,
    state_dir: Optional[Path] = None,
    platform_name: Optional[str] = None,
    runner: Optional[Callable[..., Any]] = None,
    env: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Run ``prepare-pool``, ``pool-free``, or ``pool-status`` scoped to ``mounts_root``."""
    plat = platform_name if platform_name is not None else sys.platform
    if plat != "darwin":
        return {"ok": False, "status": "BLOCKED", "code": "unsupported_platform", "error": "macOS only"}
    vdir = Path(vendor_dir) if vendor_dir is not None else VENDOR_DIR
    m_root = (mounts_root if mounts_root is not None else DEFAULT_MOUNTS_ROOT).expanduser().resolve()
    s_dir = (state_dir if state_dir is not None else DEFAULT_STATE_DIR).expanduser().resolve()
    h_bin = Path(helper_bin).expanduser() if helper_bin is not None else DEFAULT_HELPER_BIN
    up_py = resolve_upstream_python()
    if not up_py:
        return {"ok": False, "status": "BLOCKED", "code": "upstream_python_missing", "error": "Python 3.9+ required"}
    if not h_bin.is_file():
        if action == "prepare-pool":
            try:
                build_ax_helper(vendor_dir=vdir, helper_bin=h_bin, platform_name=plat, runner=runner)
            except GeminiAppPolicyError as exc:
                return {"ok": False, "status": "BLOCKED", "code": exc.code, "error": exc.message}
        else:
            return {"ok": False, "status": "BLOCKED", "code": "helper_not_built", "error": "Run build-helper first"}
    s_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(str(s_dir), 0o700)
    m_root.mkdir(parents=True, exist_ok=True)
    os.chmod(str(m_root), 0o700)
    cmd = [up_py, str(vdir / "gemini-app-run"), action]
    if action in ("prepare-pool", "pool-free"):
        cmd.extend(["--dir", str(m_root)])
    if action == "prepare-pool":
        cmd.extend(["--count", str(max(1, int(count)))])
    if action == "pool-free":
        cmd.append("--json")
    run_fn = runner if runner is not None else subprocess.run
    call_timeout = 180.0 if action == "prepare-pool" else 20.0
    run_env = _upstream_env(helper_bin=h_bin, state_dir=s_dir, mounts_root=m_root, base_env=env)
    attempts = 0
    proc: Any = None
    out = ""
    err = ""

    def _invoke_once() -> Tuple[Any, str, str]:
        p = run_fn(
            cmd,
            capture_output=True,
            text=True,
            timeout=call_timeout,
            env=run_env,
            check=False,
        )
        return p, (p.stdout or "").strip(), (p.stderr or "").strip()

    def _is_transient_axmenu(rc_val: int, stdout_val: str, stderr_val: str) -> bool:
        if rc_val == 0:
            return False
        combined = (stdout_val + "\n" + stderr_val).lower()
        return ("axmenu" in combined) or ("folder menu" in combined)

    if action == "prepare-pool":
        with _ax_ui_lease(s_dir):
            attempts = 1
            proc, out, err = _invoke_once()
            if _is_transient_axmenu(int(proc.returncode), out, err):
                time.sleep(0.4)
                attempts = 2
                proc, out, err = _invoke_once()
    else:
        attempts = 1
        proc, out, err = _invoke_once()

    parsed: Any = None
    if action == "pool-free" and out:
        try:
            parsed = json.loads(out.splitlines()[-1])
        except ValueError:
            parsed = None
    return {
        "ok": proc.returncode == 0,
        "action": action,
        "returncode": int(proc.returncode),
        "stdout": out,
        "stderr": err,
        "data": parsed,
        "mounts_root": str(m_root),
        "attempts": attempts,
    }


def _terminate_proc_group(proc: subprocess.Popen) -> None:
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGTERM)
        else:
            proc.terminate()
    except OSError:
        return
    try:
        proc.wait(timeout=2.0)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=2.0)
    except Exception:
        pass


def _run_supervised_upstream(
    cmd: Sequence[str],
    *,
    env: Dict[str, str],
    timeout_sec: float,
    is_running_fn: Callable[[], bool],
    poll_sec: float = 1.0,
) -> Tuple[int, str, str, bool]:
    """Run upstream ``gemini-app-run`` and abort the process group if Gemini.app exits."""
    import tempfile

    deadline = time.monotonic() + timeout_sec
    app_closed = False
    with tempfile.TemporaryFile(mode="w+b") as out_f, tempfile.TemporaryFile(mode="w+b") as err_f:
        popen_kw: Dict[str, Any] = {"stdout": out_f, "stderr": err_f, "env": env}
        if os.name == "posix":
            popen_kw["start_new_session"] = True
        proc = subprocess.Popen(list(cmd), **popen_kw)
        try:
            while True:
                rc_now = proc.poll()
                if rc_now is not None:
                    rc = int(rc_now)
                    break
                if not is_running_fn():
                    app_closed = True
                    _terminate_proc_group(proc)
                    rc = 130
                    break
                if time.monotonic() >= deadline:
                    _terminate_proc_group(proc)
                    rc = 124
                    break
                time.sleep(min(poll_sec, max(0.05, deadline - time.monotonic())))
        except BaseException:
            _terminate_proc_group(proc)
            raise
        out_f.seek(0)
        err_f.seek(0)
        stdout = out_f.read().decode("utf-8", errors="replace").strip()
        stderr = err_f.read().decode("utf-8", errors="replace").strip()
    return rc, stdout, stderr, app_closed


def run_gemini_app_task(
    project_dir: Optional[Path],
    prompt_text: str,
    *,
    task_id: Optional[str] = None,
    conv_id: Optional[str] = None,
    model: Optional[str] = None,
    conv_title: Optional[str] = None,
    allow_edit: bool = False,
    require_single_dispatch: bool = False,
    timeout_min: float = 10.0,
    poll_sec: float = 2.0,
    mounts_root: Optional[Path] = None,
    manifests_root: Optional[Path] = None,
    state_dir: Optional[Path] = None,
    helper_bin: Optional[Path] = None,
    vendor_dir: Optional[Path] = None,
    app_path: Path = DEFAULT_GEMINI_APP_PATH,
    auto_build_helper: bool = True,
    platform_name: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
    home_dir: Optional[Path] = None,
    remotes_override: Optional[Sequence[str]] = None,
    runner: Optional[Callable[..., Any]] = None,
    is_running_fn: Optional[Callable[[], bool]] = None,
) -> Dict[str, Any]:
    """Execute a sandboxed Gemini.app Task Mode run or followup disclosing upstream auto-continue."""
    def _blocked(code: str, **extra: Any) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "ok": False,
            "status": "BLOCKED",
            "code": code,
            "auto_retried": False,
            "upstream_retry_policy": "not_dispatched",
        }
        payload.update(extra)
        return payload

    plat = platform_name if platform_name is not None else sys.platform
    if plat != "darwin":
        return _blocked("unsupported_platform")
    cur_env = os.environ if env is None else env
    depth_raw = str(cur_env.get("AGY_BRIDGE_DEPTH") or "0").strip()
    try:
        depth = int(depth_raw) if depth_raw else 0
    except ValueError:
        return _blocked("recursion_blocked")
    if depth >= 1:
        return _blocked("recursion_blocked")
    if not prompt_text or not prompt_text.strip():
        return _blocked("empty_prompt")
    if require_single_dispatch:
        return _blocked(
            "single_dispatch_unavailable",
            error="Upstream gemini-app-run has hardcoded auto-continue; single-dispatch cannot be guaranteed.",
        )

    vdir = Path(vendor_dir) if vendor_dir is not None else VENDOR_DIR
    m_root = (mounts_root if mounts_root is not None else DEFAULT_MOUNTS_ROOT).expanduser().resolve()
    o_root = (manifests_root if manifests_root is not None else DEFAULT_MANIFESTS_ROOT).expanduser().resolve()
    s_dir = (state_dir if state_dir is not None else DEFAULT_STATE_DIR).expanduser().resolve()
    h_bin = Path(helper_bin).expanduser() if helper_bin is not None else DEFAULT_HELPER_BIN

    vendor = verify_vendor_checksums(vdir)
    if not vendor["ok"]:
        return _blocked("vendor_checksum_mismatch")

    ver = _read_gemini_app_version(app_path)
    if ver is None:
        return _blocked("gemini_app_not_installed")
    running = is_running_fn() if is_running_fn is not None else _is_gemini_app_running(runner=runner)
    if not running:
        # Never auto-relaunch Gemini.app on close; fail fast (<2s).
        return _blocked("gemini_app_not_running")

    is_followup = bool(conv_id and str(conv_id).strip())
    try:
        tid = _safe_task_id(task_id or ("gd-{}-{}".format(int(time.time()), uuid.uuid4().hex[:8])))
    except GeminiAppPolicyError as exc:
        return _blocked(exc.code, error=exc.message)
    snap_dir = m_root / tid
    manifest_path = o_root / "{}.json".format(tid)
    baseline_dir = s_dir / "baselines" / tid
    use_existing_followup = bool(is_followup and snap_dir.is_dir() and os.path.lexists(str(manifest_path)))

    # Validate policy and read-only followup constraints before touching disk.
    resolved_src = ""
    try:
        if use_existing_followup:
            if manifest_path.parent.resolve() != o_root:
                raise GeminiAppPolicyError("unsafe_manifest", "Manifest escapes manifests root")
            if snap_dir.is_symlink() or snap_dir.resolve().parent != m_root:
                raise GeminiAppPolicyError("unsafe_snapshot", "Snapshot dir escapes mounts root")
            m_text, m_err = _safe_read_handoff_file(manifest_path, max_bytes=MAX_HANDOFF_BYTES)
            if m_err:
                raise GeminiAppPolicyError("unsafe_manifest", m_err)
            try:
                m_obj = json.loads(m_text or "")
            except ValueError:
                raise GeminiAppPolicyError("unsafe_manifest", "Manifest is not valid JSON")
            if not isinstance(m_obj, dict) or str(m_obj.get("task_id") or "") != tid:
                raise GeminiAppPolicyError("unsafe_manifest", "Manifest task_id mismatch")
            resolved_src = str(m_obj.get("source_dir") or "").strip()
            if not resolved_src or not os.path.isdir(resolved_src) or os.path.islink(resolved_src):
                raise GeminiAppPolicyError("missing_source_dir", "Followup requires existing non-symlink source_dir in manifest")
            if allow_edit:
                src_info = validate_edit_mode_preconditions(
                    Path(resolved_src),
                    allow_edit=True,
                    env=dict(cur_env),
                    home_dir=home_dir,
                    remotes_override=remotes_override,
                )
            else:
                src_info = validate_project_dir(
                    Path(resolved_src),
                    env=dict(cur_env),
                    home_dir=home_dir,
                    remotes_override=remotes_override,
                )
            resolved_src = src_info["resolved_dir"]
            if allow_edit and not baseline_dir.is_dir():
                return _blocked(
                    "missing_baseline",
                    error="Baseline directory missing for edit-mode followup",
                    task_id=tid,
                )
            if not allow_edit:
                pre_chk = verify_snapshot_readonly(snap_dir, manifest_path, allowed_handoff_dirs=(".gemini-task",))
                if not pre_chk["ok"]:
                    return {
                        "ok": False,
                        "status": "readonly_violation",
                        "code": "readonly_violation",
                        "task_id": tid,
                        "violations": pre_chk["violations"],
                        "auto_retried": False,
                        "upstream_retry_policy": "not_dispatched",
                    }
        else:
            if project_dir is None:
                raise GeminiAppPolicyError("missing_dir", "--dir is required when no existing snapshot matches --task-id")
            if allow_edit:
                edit_info = validate_edit_mode_preconditions(
                    Path(project_dir),
                    allow_edit=True,
                    env=dict(cur_env),
                    home_dir=home_dir,
                    remotes_override=remotes_override,
                )
                resolved_src = edit_info["resolved_dir"]
            else:
                proj_info = validate_project_dir(
                    Path(project_dir),
                    env=dict(cur_env),
                    home_dir=home_dir,
                    remotes_override=remotes_override,
                )
                resolved_src = proj_info["resolved_dir"]
    except GeminiAppPolicyError as exc:
        return _blocked(exc.code, error=exc.message)

    # Check helper build, AX controls, and upstream Python before creating snapshot/manifest/baseline.
    if not h_bin.is_file():
        if not auto_build_helper:
            return _blocked("helper_not_built")
        try:
            build_ax_helper(vendor_dir=vdir, helper_bin=h_bin, platform_name=plat, runner=runner)
        except GeminiAppPolicyError as exc:
            return _blocked(exc.code, error=exc.message)

    probe = probe_ax_controls(h_bin, mounts_root=m_root, runner=runner)
    if not probe["ax_trusted"]:
        return _blocked("ax_not_trusted", probe=probe)
    if not probe["controls_ok"]:
        code = "gemini_app_unsupported_version" if ver not in TESTED_GEMINI_APP_VERSIONS else "ax_controls_not_ready"
        return _blocked(code, version=ver, probe=probe)
    if probe["mounts_folder_mode"] not in ("exact", "parent"):
        return _blocked("mounts_not_connected", probe=probe)

    up_py = resolve_upstream_python()
    if not up_py:
        return _blocked("upstream_python_missing")

    s_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(str(s_dir), 0o700)

    created_snap = False
    created_manifest = False
    created_baseline = False
    brief_path: Optional[Path] = None
    brief_redactions = 0

    def _cleanup_new_artifacts() -> None:
        if brief_path is not None:
            try:
                brief_path.unlink()
            except OSError:
                pass
        if created_baseline and baseline_dir.exists():
            shutil.rmtree(str(baseline_dir), ignore_errors=True)
        if created_manifest:
            try:
                manifest_path.unlink()
            except OSError:
                pass
        if created_snap and snap_dir.exists():
            shutil.rmtree(str(snap_dir), ignore_errors=True)

    try:
        if not use_existing_followup:
            snap = build_sanitized_snapshot(
                Path(resolved_src),
                tid,
                mounts_root=m_root,
                manifests_root=o_root,
                env=dict(cur_env),
                home_dir=home_dir,
                remotes_override=remotes_override,
            )
            snap_dir = Path(snap["snapshot_dir"])
            manifest_path = Path(snap["manifest_path"])
            created_snap = True
            created_manifest = True
            if allow_edit:
                created_baseline = True
                _copy_baseline_tree(snap_dir, baseline_dir)
                for cur_root, _dirs, files in os.walk(str(snap_dir), followlinks=False):
                    for fname in files:
                        fp = Path(cur_root) / fname
                        if not fp.is_symlink():
                            os.chmod(str(fp), 0o600)
        brief_path, brief_redactions = _write_task_brief(s_dir, tid, prompt_text, allow_edit=allow_edit)
    except GeminiAppPolicyError as exc:
        _cleanup_new_artifacts()
        return _blocked(exc.code, error=exc.message)
    except BaseException:
        _cleanup_new_artifacts()
        raise

    before_handoffs = _list_handoff_dirs(snap_dir)
    before_state_files = _list_task_state_files(s_dir)
    cmd = [
        up_py,
        str(vdir / "gemini-app-run"),
        "--dir",
        str(snap_dir),
        "--brief",
        str(brief_path),
        "--timeout",
        str(timeout_min),
        "--poll",
        str(poll_sec),
    ]
    if model:
        cmd.extend(["--model", str(model)])
    if is_followup:
        cmd.extend(["--conv-id", str(conv_id).strip()])
    if conv_title:
        cmd.extend(["--conv-title", str(conv_title)])

    started_ts = time.time()
    app_closed_mid_run = False
    call_timeout = max(30.0, float(timeout_min) * 60.0 + 90.0)
    run_env = _upstream_env(helper_bin=h_bin, state_dir=s_dir, mounts_root=m_root, base_env=dict(cur_env))
    fg_before = _get_foreground_app(platform_name=plat) if runner is None else {"name": "", "pid": None}
    if runner is not None:
        try:
            proc = runner(cmd, capture_output=True, text=True, timeout=call_timeout, env=run_env, check=False)
            rc = int(proc.returncode)
            stdout = (proc.stdout or "").strip()
            stderr = (proc.stderr or "").strip()
        except subprocess.TimeoutExpired:
            rc = 124
            stdout = ""
            stderr = "timeout_expired"
    else:
        running_check = is_running_fn if is_running_fn is not None else _is_gemini_app_running
        rc, stdout, stderr, app_closed_mid_run = _run_supervised_upstream(
            cmd,
            env=run_env,
            timeout_sec=call_timeout,
            is_running_fn=running_check,
        )
    fg_after = _get_foreground_app(platform_name=plat) if runner is None else {"name": "", "pid": None}

    elapsed = round(time.time() - started_ts, 2)
    meta = _find_task_state_metadata(s_dir, snap_dir, before_state_files, since=started_ts, conv_id=conv_id)
    retry_info = _extract_retry_telemetry(meta)
    if app_closed_mid_run:
        res_closed: Dict[str, Any] = {
            "ok": False,
            "status": "aborted_app_closed",
            "code": "gemini_app_quit_mid_run",
            "returncode": rc,
            "task_id": tid,
            "snapshot_dir": str(snap_dir),
            "manifest_path": str(manifest_path),
            "brief_redactions": brief_redactions,
            "elapsed_sec": elapsed,
            "foreground_before": fg_before,
            "foreground_after": fg_after,
        }
        res_closed.update(retry_info)
        return res_closed
    after_handoffs = _list_handoff_dirs(snap_dir)
    new_handoffs = sorted(after_handoffs - before_handoffs)
    handoff_dir = (snap_dir / ".gemini-task" / new_handoffs[-1]) if new_handoffs else None
    resolved_conv_id = str(meta.get("conv_id") or (conv_id or "")).strip()
    model_tier = str(meta.get("model_tier") or probe.get("model_tier") or "")

    result_text = ""
    if handoff_dir is not None:
        result_path = handoff_dir / "result.md"
        if os.path.lexists(str(result_path)):
            safe_text, safe_err = _safe_read_handoff_file(result_path)
            if safe_err is not None:
                res_bad: Dict[str, Any] = {
                    "ok": False,
                    "status": "readonly_violation",
                    "code": "unsafe_handoff_file",
                    "task_id": tid,
                    "conv_id": resolved_conv_id,
                    "snapshot_dir": str(snap_dir),
                    "manifest_path": str(manifest_path),
                    "brief_redactions": brief_redactions,
                    "violations": [safe_err],
                    "elapsed_sec": elapsed,
                    "foreground_before": fg_before,
                    "foreground_after": fg_after,
                }
                res_bad.update(retry_info)
                return res_bad
            result_text = safe_text or ""

    ro_check: Optional[Dict[str, Any]] = None
    unified_diff = ""
    if allow_edit:
        unified_diff = _compute_unified_diff(baseline_dir, snap_dir)
    else:
        ro_check = verify_snapshot_readonly(snap_dir, manifest_path, allowed_handoff_dirs=(".gemini-task",))
        if not ro_check["ok"]:
            res_ro: Dict[str, Any] = {
                "ok": False,
                "status": "readonly_violation",
                "code": "readonly_violation",
                "task_id": tid,
                "conv_id": resolved_conv_id,
                "snapshot_dir": str(snap_dir),
                "manifest_path": str(manifest_path),
                "brief_redactions": brief_redactions,
                "violations": ro_check["violations"],
                "elapsed_sec": elapsed,
                "foreground_before": fg_before,
                "foreground_after": fg_after,
            }
            res_ro.update(retry_info)
            return res_ro

    low_err = (stderr + "\n" + str(meta.get("error") or "")).lower()
    maybe_sent = rc != 0 and ("maybe_sent" in low_err or rc == 124 or "timeout" in low_err or str(meta.get("status") or "") == "maybe_sent")
    status = "ok" if rc == 0 else ("maybe_sent" if maybe_sent else "failed")
    res_final: Dict[str, Any] = {
        "ok": rc == 0,
        "status": status,
        "returncode": rc,
        "task_id": tid,
        "conv_id": resolved_conv_id,
        "source_dir": resolved_src,
        "snapshot_dir": str(snap_dir),
        "manifest_path": str(manifest_path),
        "handoff_dir": str(handoff_dir) if handoff_dir else "",
        "model_tier": model_tier,
        "mode": "edit" if allow_edit else "readonly",
        "result": result_text,
        "unified_diff": unified_diff,
        "readonly_ok": bool(ro_check["ok"]) if ro_check is not None else None,
        "brief_redactions": brief_redactions,
        "elapsed_sec": elapsed,
        "foreground_before": fg_before,
        "foreground_after": fg_after,
        "stdout": stdout[-2000:] if stdout else "",
        "stderr": stderr[-2000:] if stderr else "",
    }
    res_final.update(retry_info)
    return res_final


def _check_ext_airgap(project_dir: Optional[Path] = None) -> None:
    checked: List[Path] = []
    if project_dir is not None:
        checked.append(Path(project_dir).expanduser())
    try:
        cwd = Path.cwd()
        if cwd not in checked:
            checked.append(cwd)
    except OSError:
        pass
    for target in checked:
        if not target.exists():
            continue
        pol = _load_project_policy(target)
        if pol["airgap"]:
            raise GeminiAppPolicyError("airgap_blocked", "airgap=true forbids Gemini.app chat dispatch")


def _run_ext_helper_command(
    sub_args: Sequence[str],
    *,
    helper_bin: Optional[Path] = None,
    state_dir: Optional[Path] = None,
    platform_name: Optional[str] = None,
    timeout_sec: float = 20.0,
    use_lease: bool = False,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    plat = platform_name if platform_name is not None else sys.platform
    if plat != "darwin":
        return {"ok": False, "status": "BLOCKED", "code": "unsupported_platform", "error": "macOS only"}
    h_bin = Path(helper_bin).expanduser() if helper_bin is not None else DEFAULT_EXT_HELPER_BIN
    if not h_bin.is_file():
        return {"ok": False, "status": "BLOCKED", "code": "helper_not_built", "error": "Run build-ext-helper first"}
    s_dir = (state_dir if state_dir is not None else DEFAULT_STATE_DIR).expanduser().resolve()
    if use_lease:
        with _ax_ui_lease(s_dir):
            rc, data = _run_helper_json(h_bin, sub_args, timeout_sec=timeout_sec, runner=runner)
    else:
        rc, data = _run_helper_json(h_bin, sub_args, timeout_sec=timeout_sec, runner=runner)
    result = dict(data)
    result["ok"] = bool(rc == 0 and data.get("ok", False))
    result["returncode"] = int(rc)
    return result


def get_gemini_app_mode_status(
    *,
    helper_bin: Optional[Path] = None,
    platform_name: Optional[str] = None,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    return _run_ext_helper_command(["mode-status"], helper_bin=helper_bin, platform_name=platform_name, runner=runner)


def list_gemini_app_conversations(
    *,
    helper_bin: Optional[Path] = None,
    platform_name: Optional[str] = None,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    return _run_ext_helper_command(["sidebar-list"], helper_bin=helper_bin, platform_name=platform_name, runner=runner)


def get_or_cycle_gemini_app_model(
    *,
    next_model: bool = False,
    prev_model: bool = False,
    project_dir: Optional[Path] = None,
    helper_bin: Optional[Path] = None,
    state_dir: Optional[Path] = None,
    platform_name: Optional[str] = None,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    if next_model and prev_model:
        return {"ok": False, "status": "BLOCKED", "code": "invalid_model_direction", "error": "Pass either --next or --prev, not both"}
    try:
        _check_ext_airgap(project_dir=project_dir)
    except GeminiAppPolicyError as exc:
        return {"ok": False, "status": "BLOCKED", "code": exc.code, "error": exc.message}
    if next_model:
        cmd = ["model-next"]
    elif prev_model:
        cmd = ["model-prev"]
    else:
        cmd = ["model-read"]
    return _run_ext_helper_command(
        cmd,
        helper_bin=helper_bin,
        state_dir=state_dir,
        platform_name=platform_name,
        use_lease=bool(next_model or prev_model),
        runner=runner,
    )


def filter_gemini_app_sidebar(
    filter_action: str = "status",
    *,
    project_dir: Optional[Path] = None,
    helper_bin: Optional[Path] = None,
    state_dir: Optional[Path] = None,
    platform_name: Optional[str] = None,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    act = (filter_action or "").strip().lower()
    if act not in VALID_FILTER_ACTIONS:
        return {
            "ok": False,
            "status": "BLOCKED",
            "code": "invalid_filter_action",
            "error": "Expected one of: {}".format(", ".join(VALID_FILTER_ACTIONS)),
        }
    try:
        _check_ext_airgap(project_dir=project_dir)
    except GeminiAppPolicyError as exc:
        return {"ok": False, "status": "BLOCKED", "code": exc.code, "error": exc.message}
    return _run_ext_helper_command(
        ["sidebar-filter", act],
        helper_bin=helper_bin,
        state_dir=state_dir,
        platform_name=platform_name,
        use_lease=(act != "status"),
        runner=runner,
    )


def toggle_gemini_app_sidebar(
    *,
    project_dir: Optional[Path] = None,
    helper_bin: Optional[Path] = None,
    state_dir: Optional[Path] = None,
    platform_name: Optional[str] = None,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    try:
        _check_ext_airgap(project_dir=project_dir)
    except GeminiAppPolicyError as exc:
        return {"ok": False, "status": "BLOCKED", "code": exc.code, "error": exc.message}
    return _run_ext_helper_command(
        ["sidebar-toggle"],
        helper_bin=helper_bin,
        state_dir=state_dir,
        platform_name=platform_name,
        use_lease=True,
        runner=runner,
    )


def _run_ui_mutation_l1_command(
    action: str,
    *,
    allow_ui_mutate: bool = False,
    project_dir: Optional[Path] = None,
    helper_bin: Optional[Path] = None,
    state_dir: Optional[Path] = None,
    platform_name: Optional[str] = None,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    if not allow_ui_mutate:
        return {
            "ok": False,
            "status": "BLOCKED",
            "code": "ui_mutate_not_allowed",
            "error": "Pass --allow-ui-mutate to permit this UI-mutating L1 action",
        }
    try:
        _check_ext_airgap(project_dir=project_dir)
    except GeminiAppPolicyError as exc:
        return {"ok": False, "status": "BLOCKED", "code": exc.code, "error": exc.message}
    return _run_ext_helper_command(
        [action],
        helper_bin=helper_bin,
        state_dir=state_dir,
        platform_name=platform_name,
        use_lease=True,
        runner=runner,
    )


def toggle_gemini_app_mini_chat(
    *,
    allow_ui_mutate: bool = False,
    project_dir: Optional[Path] = None,
    helper_bin: Optional[Path] = None,
    state_dir: Optional[Path] = None,
    platform_name: Optional[str] = None,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    return _run_ui_mutation_l1_command(
        "mini-chat-toggle",
        allow_ui_mutate=allow_ui_mutate,
        project_dir=project_dir,
        helper_bin=helper_bin,
        state_dir=state_dir,
        platform_name=platform_name,
        runner=runner,
    )


def open_gemini_app_search(
    *,
    allow_ui_mutate: bool = False,
    project_dir: Optional[Path] = None,
    helper_bin: Optional[Path] = None,
    state_dir: Optional[Path] = None,
    platform_name: Optional[str] = None,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    return _run_ui_mutation_l1_command(
        "search-open",
        allow_ui_mutate=allow_ui_mutate,
        project_dir=project_dir,
        helper_bin=helper_bin,
        state_dir=state_dir,
        platform_name=platform_name,
        runner=runner,
    )


def open_gemini_app_settings(
    *,
    allow_ui_mutate: bool = False,
    project_dir: Optional[Path] = None,
    helper_bin: Optional[Path] = None,
    state_dir: Optional[Path] = None,
    platform_name: Optional[str] = None,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    return _run_ui_mutation_l1_command(
        "settings-open",
        allow_ui_mutate=allow_ui_mutate,
        project_dir=project_dir,
        helper_bin=helper_bin,
        state_dir=state_dir,
        platform_name=platform_name,
        runner=runner,
    )


def probe_gemini_app_view(
    view: str,
    *,
    restore: bool = False,
    helper_bin: Optional[Path] = None,
    state_dir: Optional[Path] = None,
    platform_name: Optional[str] = None,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    if view not in VALID_PROBE_VIEWS:
        return {"ok": False, "status": "BLOCKED", "code": "invalid_view", "error": "Unsupported view: {}".format(view)}
    args = ["view-probe", "--view", view]
    if restore:
        args.append("--restore")
    return _run_ext_helper_command(
        args,
        helper_bin=helper_bin,
        state_dir=state_dir,
        platform_name=platform_name,
        use_lease=True,
        runner=runner,
    )


def run_gemini_app_chat(
    prompt_text: str,
    *,
    temp_chat: bool = False,
    timeout_sec: float = 120.0,
    project_dir: Optional[Path] = None,
    helper_bin: Optional[Path] = None,
    state_dir: Optional[Path] = None,
    ext_vendor_dir: Optional[Path] = None,
    auto_build_helper: bool = False,
    platform_name: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Execute a sanitized ask-mode Gemini.app chat request with zero auto-retry."""
    req_id = "chat-{}-{}".format(int(time.time()), uuid.uuid4().hex[:8])
    empty_fg = {"name": "", "pid": None}

    def _receipt(
        *,
        ok: bool,
        status: str,
        code: str = "",
        error: str = "",
        observed_mode: str = "unknown",
        observed_model_label: str = "",
        redaction_count: int = 0,
        text: str = "",
        fg_before: Optional[Dict[str, Any]] = None,
        fg_after: Optional[Dict[str, Any]] = None,
        temp_flag: Optional[bool] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "ok": bool(ok),
            "status": status,
            "request_id": req_id,
            "requested_mode": "ask",
            "observed_mode": observed_mode,
            "observed_model_label": observed_model_label,
            "temp_chat": bool(temp_chat if temp_flag is None else temp_flag),
            "redaction_count": int(redaction_count),
            "prompt_redactions": int(redaction_count),
            "text": text,
            "foreground_before": dict(empty_fg if fg_before is None else fg_before),
            "foreground_after": dict(empty_fg if fg_after is None else fg_after),
            "auto_retried": False,
        }
        if code:
            payload["code"] = code
        if error:
            payload["error"] = error
        return payload

    plat = platform_name if platform_name is not None else sys.platform
    if plat != "darwin":
        return _receipt(ok=False, status="BLOCKED", code="unsupported_platform", error="macOS only")
    try:
        _check_recursion(env=env)
    except GeminiAppPolicyError as exc:
        return _receipt(ok=False, status="BLOCKED", code=exc.code, error=exc.message)
    if not prompt_text or not prompt_text.strip():
        return _receipt(ok=False, status="BLOCKED", code="empty_prompt", error="Prompt is empty")
    try:
        _check_ext_airgap(project_dir=project_dir)
    except GeminiAppPolicyError as exc:
        return _receipt(ok=False, status="BLOCKED", code=exc.code, error=exc.message)

    san = _load_sanitizer()
    redacted_prompt, redaction_count = san.redact_text(prompt_text)

    h_bin = Path(helper_bin).expanduser() if helper_bin is not None else DEFAULT_EXT_HELPER_BIN
    if not h_bin.is_file():
        if not auto_build_helper:
            return _receipt(
                ok=False,
                status="BLOCKED",
                code="helper_not_built",
                error="Run build-ext-helper first",
                redaction_count=redaction_count,
            )
        try:
            build_ext_helper(ext_vendor_dir=ext_vendor_dir, helper_bin=h_bin, platform_name=plat, runner=runner)
        except GeminiAppPolicyError as exc:
            return _receipt(
                ok=False,
                status="BLOCKED",
                code=exc.code,
                error=exc.message,
                redaction_count=redaction_count,
            )

    s_dir = (state_dir if state_dir is not None else DEFAULT_STATE_DIR).expanduser().resolve()
    prompts_dir = s_dir / "prompts"
    prompts_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(str(prompts_dir), 0o700)
    prompt_file = prompts_dir / "{}.txt".format(req_id)
    cmd = ["chat-send", "--prompt-file", str(prompt_file)]
    if temp_chat:
        cmd.append("--temp-chat")
    cmd.extend(["--timeout", str(float(timeout_sec))])

    fg_before = dict(empty_fg)
    fg_after = dict(empty_fg)
    try:
        fd = os.open(str(prompt_file), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, redacted_prompt.encode("utf-8"))
        finally:
            os.close(fd)
        os.chmod(str(prompt_file), 0o600)

        with _ax_ui_lease(s_dir):
            if runner is None:
                fg_before = _get_foreground_app(platform_name=plat)
            call_timeout = max(10.0, float(timeout_sec) + 15.0)
            run_fn = runner if runner is not None else subprocess.run
            try:
                proc = run_fn(
                    [str(h_bin)] + cmd,
                    capture_output=True,
                    text=True,
                    timeout=call_timeout,
                    env=dict(env) if env is not None else None,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                if runner is None:
                    fg_after = _get_foreground_app(platform_name=plat)
                return _receipt(
                    ok=False,
                    status="maybe_sent",
                    code="timeout_expired",
                    error="chat-send timed out",
                    redaction_count=redaction_count,
                    fg_before=fg_before,
                    fg_after=fg_after,
                )
            if runner is None:
                fg_after = _get_foreground_app(platform_name=plat)
    finally:
        try:
            if prompt_file.exists() or prompt_file.is_symlink():
                prompt_file.unlink()
        except OSError:
            pass

    raw = (proc.stdout or "").strip()
    data: Dict[str, Any] = {}
    if raw:
        try:
            parsed = json.loads(raw.splitlines()[-1])
            if isinstance(parsed, dict):
                data = parsed
        except ValueError:
            data = {"ok": False, "status": "failed", "error": raw[:300]}
    elif proc.returncode != 0:
        data = {"ok": False, "status": "failed", "error": (proc.stderr or "empty helper output").strip()[:300]}

    if "frontmost_before" in data and data.get("frontmost_before") not in (None, ""):
        fg_before = _normalize_foreground(data.get("frontmost_before"))
    if "frontmost_after" in data and data.get("frontmost_after") not in (None, ""):
        fg_after = _normalize_foreground(data.get("frontmost_after"))

    raw_status = str(data.get("status") or "").strip()
    if raw_status in ("ok", "output_unverified", "focus_changed", "maybe_sent", "failed"):
        status = raw_status
    elif proc.returncode == 0 and data.get("ok"):
        status = "ok"
    else:
        status = "failed"
    ok = bool(proc.returncode == 0 and status == "ok" and bool(data.get("ok", True)))
    return _receipt(
        ok=ok,
        status=status,
        code="" if ok else str(data.get("code") or status),
        error="" if ok else str(data.get("error") or (proc.stderr or "").strip()[:300]),
        observed_mode=str(data.get("observed_mode") or "unknown"),
        observed_model_label=str(data.get("model_label") or data.get("observed_model_label") or ""),
        redaction_count=redaction_count,
        text=str(data.get("text") or ""),
        fg_before=fg_before,
        fg_after=fg_after,
        temp_flag=bool(data["temp_chat"]) if "temp_chat" in data else temp_chat,
    )


def get_gemini_app_health(
    *,
    platform_name: Optional[str] = None,
    app_path: Path = DEFAULT_GEMINI_APP_PATH,
    vendor_dir: Optional[Path] = None,
    helper_bin: Optional[Path] = None,
    mounts_root: Optional[Path] = None,
    state_dir: Optional[Path] = None,
    probe_ax: bool = False,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Read-only health status for CLI/pools JSON (safe on Linux/Windows)."""
    plat = platform_name if platform_name is not None else sys.platform
    if plat != "darwin":
        return {
            "available": False,
            "reason": "unsupported_platform",
            "version": None,
            "version_tested": False,
            "ax_trusted": False,
            "helper_built": False,
            "slots_free": 0,
            "live_send_enabled": False,
        }
    vendor = verify_vendor_checksums(vendor_dir)
    ver = _read_gemini_app_version(app_path)
    running = _is_gemini_app_running(runner=runner) if ver is not None else False
    h_bin = Path(helper_bin).expanduser() if helper_bin is not None else DEFAULT_HELPER_BIN
    helper_built = h_bin.is_file() and os.access(str(h_bin), os.X_OK)
    version_tested = ver in TESTED_GEMINI_APP_VERSIONS if ver else False
    ax_info: Optional[Dict[str, Any]] = None
    if probe_ax and helper_built and ver is not None and running:
        ax_info = probe_ax_controls(
            h_bin,
            mounts_root=mounts_root if mounts_root is not None else DEFAULT_MOUNTS_ROOT,
            runner=runner,
        )
    ax_trusted = bool(ax_info["ax_trusted"]) if ax_info else False
    controls_ok = bool(ax_info["controls_ok"]) if ax_info else False
    mounts_mode = str(ax_info["mounts_folder_mode"]) if ax_info else "unknown"
    if ver is None:
        reason = "gemini_app_not_installed"
    elif not vendor["ok"]:
        reason = "vendor_checksum_mismatch"
    elif not running:
        reason = "gemini_app_not_running"
    elif not helper_built:
        reason = "helper_not_built"
    elif ax_info is not None and not ax_trusted:
        reason = "ax_not_trusted"
    elif ax_info is not None and not controls_ok:
        reason = "gemini_app_unsupported_version" if not version_tested else "ax_controls_not_ready"
    elif ax_info is not None and mounts_mode not in ("exact", "parent"):
        reason = "mounts_not_connected"
    elif not _LIVE_SEND_ENABLED:
        reason = "send_disabled"
    else:
        reason = "ready"
    available = bool(
        _LIVE_SEND_ENABLED
        and ver is not None
        and vendor["ok"]
        and running
        and helper_built
        and (ax_info is None or (ax_trusted and controls_ok and mounts_mode in ("exact", "parent")))
    )
    s_dir = Path(state_dir).expanduser() if state_dir is not None else DEFAULT_STATE_DIR
    m_root = Path(mounts_root).expanduser() if mounts_root is not None else None
    slots_free = _count_free_pool_slots(s_dir, mounts_root=m_root)
    return {
        "available": available,
        "reason": reason,
        "version": ver,
        "version_tested": version_tested,
        "ax_trusted": ax_trusted,
        "composer_ready": bool(ax_info["composer_ready"]) if ax_info else False,
        "model_readable": bool(ax_info["model_readable"]) if ax_info else False,
        "model_tier": str(ax_info["model_tier"]) if ax_info else "",
        "mounts_folder_mode": mounts_mode,
        "helper_built": helper_built,
        "helper_bin": str(h_bin),
        "app_running": running,
        "vendor_ok": vendor["ok"],
        "upstream_python": resolve_upstream_python(),
        "slots_free": slots_free,
        "live_send_enabled": _LIVE_SEND_ENABLED,
        "auto_routing_eligible": False,
    }


def load_capabilities_registry(ext_vendor_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Load the SSOT ``capabilities.json`` extracted from Gemini.app 1.159.5."""
    base = Path(ext_vendor_dir) if ext_vendor_dir is not None else _default_ext_vendor_dir()
    reg_path = base / "capabilities.json"
    if not reg_path.is_file() or reg_path.is_symlink():
        raise GeminiAppPolicyError("registry_missing", "capabilities.json not found at {}".format(reg_path))
    return json.loads(reg_path.read_text(encoding="utf-8"))


def query_capabilities(
    *,
    layer: Optional[int] = None,
    status: Optional[str] = None,
    query: Optional[str] = None,
    ext_vendor_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    reg = load_capabilities_registry(ext_vendor_dir)
    q_low = (query or "").strip().lower()
    st_up = (status or "").strip().upper()
    out: List[Dict[str, Any]] = []
    for item in reg.get("capabilities") or ():
        if layer is not None and int(item.get("layer") or 0) != int(layer):
            continue
        if st_up and str(item.get("status") or "").upper() != st_up:
            continue
        if q_low:
            hay = " ".join(
                (str(item.get("id") or ""), str(item.get("target") or ""), str(item.get("description") or ""), str(item.get("owner") or ""))
            ).lower()
            if q_low not in hay:
                continue
        out.append(dict(item))
    return {
        "ok": True,
        "schema": reg.get("schema"),
        "app_version_probed": reg.get("app_version_probed"),
        "counts": reg.get("counts"),
        "matched_count": len(out),
        "capabilities": out,
    }


def list_bundled_mcp_connectors(ext_vendor_dir: Optional[Path] = None) -> Dict[str, Any]:
    reg = load_capabilities_registry(ext_vendor_dir)
    items = [
        dict(it)
        for it in (reg.get("capabilities") or ())
        if int(it.get("layer") or 0) == 3
    ]
    return {
        "ok": True,
        "count": len(items),
        "connectors": items,
        "registration_note": "Enable built-in connectors or register minimal read-only stdio MCP via Settings > Connected Apps with explicit user approval.",
    }


def route_gemini_feature(feature: str) -> Dict[str, Any]:
    """Recommend the single canonical backend for a Gemini feature without duplication."""
    f_low = (feature or "").strip().lower().replace("_", "-")
    if f_low in ("image", "images", "4k", "upscale", "layers", "svg", "video", "videos", "veo", "omni", "tts", "audio"):
        return {"ok": True, "feature": feature, "owner": "gflow-cli", "command_hint": "Use gflow-cli skill (nano3 / 4K / layers / Veo 3.1 / Omni 1.2 / TTS)", "duplicate_avoided": True}
    if f_low in ("deep-research", "research", "canvas", "scheduled", "schedule", "gems", "gem"):
        return {"ok": True, "feature": feature, "owner": "web_relay", "command_hint": "Use agy-bridge run --tool-mode ... or agy-bridge scheduled / 06_GEM_SLOTS/", "duplicate_avoided": True}
    if f_low in ("gif", "template", "templates", "library", "your-day", "students"):
        vw = "videos" if f_low == "gif" else ("images" if f_low in ("template", "templates") else f_low.replace("-", "_"))
        argv = ["agy-bridge", "gemini-app", "open-view", "--view", vw, "--allow-focus"]
        return {"ok": True, "feature": feature, "owner": "gemini-app", "argv": argv, "command_hint": " ".join(argv), "duplicate_avoided": False}
    if f_low in ("screen-share", "mic", "voice", "camera", "antigravity", "password", "2fa", "captcha"):
        return {"ok": True, "feature": feature, "owner": "SKIP", "command_hint": "Hard-blocked / human-only (privacy, audio, or private protocol risk)", "duplicate_avoided": False}
    route_argv_map: Dict[str, List[str]] = {
        "chat": ["agy-bridge", "gemini-app", "chat", "--prompt", "<prompt>"],
        "ask": ["agy-bridge", "gemini-app", "chat", "--prompt", "<prompt>"],
        "temp-chat": ["agy-bridge", "gemini-app", "chat", "--temp-chat", "--prompt", "<prompt>"],
        "code-review": ["agy-bridge", "gemini-app", "task", "--preset", "code-review", "--dir", "<dir>", "--prompt", "<prompt>"],
        "code-edit": ["agy-bridge", "gemini-app", "task", "--preset", "code-edit", "--allow-high-risk", "--dir", "<dir>", "--prompt", "<prompt>"],
        "task": ["agy-bridge", "gemini-app", "task", "--preset", "<preset>", "--dir", "<dir>", "--prompt", "<prompt>"],
        "conversations": ["agy-bridge", "gemini-app", "conversations"],
        "models": ["agy-bridge", "gemini-app", "models"],
        "mcp": ["agy-bridge", "gemini-app", "mcp", "list"],
    }
    if f_low in route_argv_map:
        argv = list(route_argv_map[f_low])
        return {"ok": True, "feature": feature, "owner": "gemini-app", "argv": argv, "command_hint": " ".join(argv), "duplicate_avoided": False}
    return {"ok": False, "feature": feature, "owner": "UNKNOWN", "command_hint": "Query `agy-bridge gemini-app capabilities --query ...`", "duplicate_avoided": False}


def _open_gemini_url(
    url: str,
    *,
    allow_focus: bool,
    platform_name: Optional[str] = None,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    plat = platform_name if platform_name is not None else sys.platform
    if plat != "darwin":
        return {"ok": False, "status": "BLOCKED", "code": "unsupported_platform", "url": url}
    if not allow_focus:
        return {"ok": False, "status": "BLOCKED", "code": "focus_opt_in_required", "url": url, "error": "Gemini.app activates ~2s after URL launch even with open -g; pass --allow-focus"}
    run_fn = runner if runner is not None else subprocess.run
    proc = run_fn(
        ["open", "-g", "-a", str(DEFAULT_GEMINI_APP_PATH), url],
        capture_output=True,
        text=True,
        timeout=10.0,
        check=False,
    )
    return {"ok": proc.returncode == 0, "status": "ok" if proc.returncode == 0 else "failed", "url": url, "returncode": int(proc.returncode), "focus_warning": "Gemini.app may activate ~2s after URL open"}


def open_gemini_view(
    view: str,
    *,
    allow_focus: bool = False,
    platform_name: Optional[str] = None,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    vw = (view or "").strip().lower()
    if vw not in VALID_OPEN_VIEWS:
        return {"ok": False, "status": "BLOCKED", "code": "invalid_view", "valid_views": list(VALID_OPEN_VIEWS)}
    url = "googlegemini://{}".format(vw) if vw in ("newchat", "needsattention", "vega") else "googlegemini://?target={}".format(vw)
    return _open_gemini_url(url, allow_focus=allow_focus, platform_name=platform_name, runner=runner)


def open_gemini_conversation(
    conv_id: str,
    *,
    allow_focus: bool = False,
    platform_name: Optional[str] = None,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    cid = (conv_id or "").strip()
    if cid.startswith("sidebar.conversation."):
        cid = cid[len("sidebar.conversation."):]
    if not _CONV_ID_RE.match(cid):
        return {"ok": False, "status": "BLOCKED", "code": "invalid_conv_id", "error": "Expected c_<hex> conversation id"}
    return _open_gemini_url("googlegemini://conversation/{}".format(cid), allow_focus=allow_focus, platform_name=platform_name, runner=runner)


def list_task_presets(ext_vendor_dir: Optional[Path] = None) -> Dict[str, Any]:
    reg = load_capabilities_registry(ext_vendor_dir)
    return {"ok": True, "presets": dict(reg.get("presets") or {})}


def run_gemini_app_preset(
    preset: str,
    project_dir: Path,
    prompt_text: str,
    *,
    allow_high_risk: bool = False,
    ext_vendor_dir: Optional[Path] = None,
    **kwargs: Any,
) -> Dict[str, Any]:
    presets = dict(load_capabilities_registry(ext_vendor_dir).get("presets") or {})
    spec = presets.get(preset)
    if not isinstance(spec, dict):
        return {"ok": False, "status": "BLOCKED", "code": "unknown_preset", "valid_presets": sorted(presets.keys()), "auto_retried": False}
    if spec.get("requires_high_risk_flag") and not allow_high_risk:
        return {
            "ok": False,
            "status": "BLOCKED",
            "code": "high_risk_opt_in_required",
            "preset": preset,
            "risk": spec.get("risk"),
            "error": "Pass --allow-high-risk to invoke preset '{}'".format(preset),
            "auto_retried": False,
        }
    tools_list = ", ".join(spec.get("tools") or ())
    wrapped = (
        "[Preset: {0} | Risk: {1} | Requested tools: {2}]\n"
        "Treat this preset as intent guidance only; obey all readonly snapshot rules unless edit mode is explicitly enabled.\n\n"
        "{3}"
    ).format(preset, spec.get("risk"), tools_list, prompt_text.strip())
    return run_gemini_app_task(
        project_dir,
        wrapped,
        allow_edit=bool(spec.get("allow_edit", False)),
        **kwargs,
    )


def _emit(payload: Dict[str, Any], rc: int = 0) -> int:
    sys.stdout.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    return rc


def cli_main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="agy-bridge gemini-app")
    parser.add_argument("--bridge-root", default=None)
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ("check", "status", "pool-status", "build-helper"):
        p = sub.add_parser(name)
        p.add_argument("--bridge-root", default=argparse.SUPPRESS)
        p.add_argument("--helper-bin", default=None)
        p.add_argument("--mounts-root", default=None)
        p.add_argument("--state-dir", default=None)
        p.add_argument("--json", action="store_true", default=True)
    for name in ("build-ext-helper", "mode-status", "conversations"):
        p = sub.add_parser(name)
        p.add_argument("--bridge-root", default=argparse.SUPPRESS)
        p.add_argument("--ext-helper-bin", default=None)
        p.add_argument("--state-dir", default=None)
        p.add_argument("--json", action="store_true", default=True)
    p_models = sub.add_parser("models")
    p_models.add_argument("--bridge-root", default=argparse.SUPPRESS)
    p_models_dir = p_models.add_mutually_exclusive_group()
    p_models_dir.add_argument("--next", dest="next_model", action="store_true", default=False)
    p_models_dir.add_argument("--prev", dest="prev_model", action="store_true", default=False)
    p_models.add_argument("--dir", required=False, default=None)
    p_models.add_argument("--ext-helper-bin", default=None)
    p_models.add_argument("--state-dir", default=None)
    p_models.add_argument("--json", action="store_true", default=True)
    p_filter = sub.add_parser("sidebar-filter")
    p_filter.add_argument("--bridge-root", default=argparse.SUPPRESS)
    p_filter.add_argument("filter_action", nargs="?", default="status", choices=VALID_FILTER_ACTIONS)
    p_filter.add_argument("--dir", required=False, default=None)
    p_filter.add_argument("--ext-helper-bin", default=None)
    p_filter.add_argument("--state-dir", default=None)
    p_filter.add_argument("--json", action="store_true", default=True)
    p_toggle = sub.add_parser("sidebar-toggle")
    p_toggle.add_argument("--bridge-root", default=argparse.SUPPRESS)
    p_toggle.add_argument("--dir", required=False, default=None)
    p_toggle.add_argument("--ext-helper-bin", default=None)
    p_toggle.add_argument("--state-dir", default=None)
    p_toggle.add_argument("--json", action="store_true", default=True)
    for name in ("mini-chat-toggle", "search-open", "settings-open"):
        p = sub.add_parser(name)
        p.add_argument("--bridge-root", default=argparse.SUPPRESS)
        p.add_argument("--allow-ui-mutate", action="store_true", default=False)
        p.add_argument("--dir", required=False, default=None)
        p.add_argument("--ext-helper-bin", default=None)
        p.add_argument("--state-dir", default=None)
        p.add_argument("--json", action="store_true", default=True)
    p_probe = sub.add_parser("probe-view")
    p_probe.add_argument("--bridge-root", default=argparse.SUPPRESS)
    p_probe.add_argument("--view", required=True, choices=VALID_PROBE_VIEWS)
    p_probe.add_argument("--restore", action="store_true", default=False)
    p_probe.add_argument("--ext-helper-bin", default=None)
    p_probe.add_argument("--state-dir", default=None)
    p_probe.add_argument("--json", action="store_true", default=True)
    p_chat = sub.add_parser("chat")
    p_chat.add_argument("--bridge-root", default=argparse.SUPPRESS)
    p_chat.add_argument("--prompt", default=None)
    p_chat.add_argument("--brief", default=None)
    p_chat.add_argument("--temp-chat", action="store_true", default=False)
    p_chat.add_argument("--dir", required=False)
    p_chat.add_argument("--timeout", type=float, default=120.0)
    p_chat.add_argument("--ext-helper-bin", default=None)
    p_chat.add_argument("--state-dir", default=None)
    p_chat.add_argument("--json", action="store_true", default=True)
    p_snap = sub.add_parser("snapshot-preview")
    p_snap.add_argument("--bridge-root", default=argparse.SUPPRESS)
    p_snap.add_argument("--dir", required=True)
    p_snap.add_argument("--task-id", default="preview-{}".format(int(time.time())))
    p_snap.add_argument("--mounts-root", default=None)
    p_snap.add_argument("--manifests-root", default=None)
    p_snap.add_argument("--json", action="store_true", default=True)
    for name in ("prepare-pool", "pool-free"):
        p = sub.add_parser(name)
        p.add_argument("--bridge-root", default=argparse.SUPPRESS)
        p.add_argument("--mounts-root", default=None)
        p.add_argument("--helper-bin", default=None)
        p.add_argument("--state-dir", default=None)
        p.add_argument("--count", type=int, default=2)
        p.add_argument("--json", action="store_true", default=True)
    p_caps = sub.add_parser("capabilities")
    p_caps.add_argument("--bridge-root", default=argparse.SUPPRESS)
    p_caps.add_argument("--layer", type=int, choices=(1, 2, 3, 4, 5), default=None)
    p_caps.add_argument("--status", default=None)
    p_caps.add_argument("--query", default=None)
    p_caps.add_argument("--json", action="store_true", default=True)
    p_route = sub.add_parser("route")
    p_route.add_argument("--bridge-root", default=argparse.SUPPRESS)
    p_route.add_argument("--feature", required=True)
    p_route.add_argument("--json", action="store_true", default=True)
    p_mcp = sub.add_parser("mcp")
    p_mcp.add_argument("--bridge-root", default=argparse.SUPPRESS)
    p_mcp.add_argument("mcp_action", nargs="?", default="list", choices=("list", "registration-guide"))
    p_mcp.add_argument("--json", action="store_true", default=True)
    p_presets = sub.add_parser("presets")
    p_presets.add_argument("--bridge-root", default=argparse.SUPPRESS)
    p_presets.add_argument("--json", action="store_true", default=True)
    p_ov = sub.add_parser("open-view")
    p_ov.add_argument("--bridge-root", default=argparse.SUPPRESS)
    p_ov.add_argument("--view", required=True, choices=VALID_OPEN_VIEWS)
    p_ov.add_argument("--allow-focus", action="store_true", default=False)
    p_ov.add_argument("--json", action="store_true", default=True)
    p_oc = sub.add_parser("open-conv")
    p_oc.add_argument("--bridge-root", default=argparse.SUPPRESS)
    p_oc.add_argument("--id", required=True)
    p_oc.add_argument("--allow-focus", action="store_true", default=False)
    p_oc.add_argument("--json", action="store_true", default=True)
    p_task = sub.add_parser("task")
    p_task.add_argument("--bridge-root", default=argparse.SUPPRESS)
    p_task.add_argument("--preset", required=True)
    p_task.add_argument("--dir", required=True)
    p_task.add_argument("--prompt", default=None)
    p_task.add_argument("--brief", default=None)
    p_task.add_argument("--task-id", default=None)
    p_task.add_argument("--timeout", type=float, default=10.0)
    p_task.add_argument("--poll", type=float, default=2.0)
    p_task.add_argument("--allow-high-risk", action="store_true", default=False)
    p_task.add_argument("--require-single-dispatch", action="store_true", default=False)
    p_task.add_argument("--mounts-root", default=None)
    p_task.add_argument("--manifests-root", default=None)
    p_task.add_argument("--state-dir", default=None)
    p_task.add_argument("--helper-bin", default=None)
    p_task.add_argument("--json", action="store_true", default=True)
    for name in ("run", "followup"):
        p = sub.add_parser(name)
        p.add_argument("--bridge-root", default=argparse.SUPPRESS)
        p.add_argument("--dir", required=False)
        p.add_argument("--prompt", default=None)
        p.add_argument("--brief", default=None)
        p.add_argument("--task-id", default=None)
        p.add_argument("--conv-id", default=None)
        p.add_argument("--conv-title", default=None)
        p.add_argument("--model", default=None)
        p.add_argument("--timeout", type=float, default=10.0)
        p.add_argument("--poll", type=float, default=2.0)
        p.add_argument("--mounts-root", default=None)
        p.add_argument("--manifests-root", default=None)
        p.add_argument("--state-dir", default=None)
        p.add_argument("--helper-bin", default=None)
        p.add_argument("--allow-edit", action="store_true", default=False)
        p.add_argument("--require-single-dispatch", action="store_true", default=False)
        p.add_argument("--json", action="store_true", default=True)

    args = parser.parse_args(list(argv) if argv is not None else sys.argv[1:])
    br_val = getattr(args, "bridge_root", None)
    br_path = Path(br_val).expanduser() if br_val else None

    def _root_or(explicit: Optional[str], leaf: str, default: Optional[Path]) -> Optional[Path]:
        if explicit:
            return Path(explicit).expanduser()
        if br_path is not None:
            return br_path / "gemini-app" / leaf
        return default

    if args.action == "build-helper":
        try:
            res = build_ax_helper(helper_bin=_root_or(args.helper_bin, "bin/gemini-ax-helper", None))
            return _emit(res, 0)
        except GeminiAppPolicyError as exc:
            return _emit({"ok": False, "status": "BLOCKED", "code": exc.code, "error": exc.message}, 2)
    if args.action == "build-ext-helper":
        try:
            res = build_ext_helper(helper_bin=_root_or(args.ext_helper_bin, "bin/gemini-app-controls", None))
            return _emit(res, 0)
        except GeminiAppPolicyError as exc:
            return _emit({"ok": False, "status": "BLOCKED", "code": exc.code, "error": exc.message}, 2)
    if args.action == "mode-status":
        res = get_gemini_app_mode_status(
            helper_bin=_root_or(args.ext_helper_bin, "bin/gemini-app-controls", DEFAULT_EXT_HELPER_BIN),
        )
        return _emit(res, 0 if res.get("ok") else 2)
    if args.action == "conversations":
        res = list_gemini_app_conversations(
            helper_bin=_root_or(args.ext_helper_bin, "bin/gemini-app-controls", DEFAULT_EXT_HELPER_BIN),
        )
        return _emit(res, 0 if res.get("ok") else 2)
    if args.action == "models":
        res = get_or_cycle_gemini_app_model(
            next_model=bool(args.next_model),
            prev_model=bool(args.prev_model),
            project_dir=Path(args.dir) if args.dir else None,
            helper_bin=_root_or(args.ext_helper_bin, "bin/gemini-app-controls", DEFAULT_EXT_HELPER_BIN),
            state_dir=_root_or(args.state_dir, "state", DEFAULT_STATE_DIR),
        )
        return _emit(res, 0 if res.get("ok") else 2)
    if args.action == "sidebar-filter":
        res = filter_gemini_app_sidebar(
            args.filter_action,
            project_dir=Path(args.dir) if args.dir else None,
            helper_bin=_root_or(args.ext_helper_bin, "bin/gemini-app-controls", DEFAULT_EXT_HELPER_BIN),
            state_dir=_root_or(args.state_dir, "state", DEFAULT_STATE_DIR),
        )
        return _emit(res, 0 if res.get("ok") else 2)
    if args.action == "sidebar-toggle":
        res = toggle_gemini_app_sidebar(
            project_dir=Path(args.dir) if args.dir else None,
            helper_bin=_root_or(args.ext_helper_bin, "bin/gemini-app-controls", DEFAULT_EXT_HELPER_BIN),
            state_dir=_root_or(args.state_dir, "state", DEFAULT_STATE_DIR),
        )
        return _emit(res, 0 if res.get("ok") else 2)
    if args.action in ("mini-chat-toggle", "search-open", "settings-open"):
        ui_fn = {
            "mini-chat-toggle": toggle_gemini_app_mini_chat,
            "search-open": open_gemini_app_search,
            "settings-open": open_gemini_app_settings,
        }[args.action]
        res = ui_fn(
            allow_ui_mutate=bool(args.allow_ui_mutate),
            project_dir=Path(args.dir) if args.dir else None,
            helper_bin=_root_or(args.ext_helper_bin, "bin/gemini-app-controls", DEFAULT_EXT_HELPER_BIN),
            state_dir=_root_or(args.state_dir, "state", DEFAULT_STATE_DIR),
        )
        return _emit(res, 0 if res.get("ok") else 2)
    if args.action == "probe-view":
        res = probe_gemini_app_view(
            args.view,
            restore=bool(args.restore),
            helper_bin=_root_or(args.ext_helper_bin, "bin/gemini-app-controls", DEFAULT_EXT_HELPER_BIN),
            state_dir=_root_or(args.state_dir, "state", DEFAULT_STATE_DIR),
        )
        return _emit(res, 0 if res.get("ok") else 2)
    if args.action == "capabilities":
        try:
            res = query_capabilities(layer=args.layer, status=args.status, query=args.query)
            return _emit(res, 0)
        except GeminiAppPolicyError as exc:
            return _emit({"ok": False, "status": "BLOCKED", "code": exc.code, "error": exc.message}, 2)
    if args.action == "route":
        res = route_gemini_feature(args.feature)
        return _emit(res, 0 if res.get("ok") else 2)
    if args.action == "mcp":
        if getattr(args, "mcp_action", "list") == "registration-guide":
            srv_path = Path(_default_ext_vendor_dir()).expanduser().resolve() / "gemini_readonly_mcp.py"
            try:
                st = os.lstat(str(srv_path))
            except OSError:
                st = None
            if st is None or stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                return _emit(
                    {
                        "ok": False,
                        "status": "BLOCKED",
                        "code": "mcp_server_missing",
                        "error": "gemini_readonly_mcp.py missing or not a regular non-symlink file",
                    },
                    2,
                )
            reg_path = srv_path.parent / "capabilities.json"
            try:
                rst = os.lstat(str(reg_path))
            except OSError:
                rst = None
            reg_bad = (
                rst is None
                or stat.S_ISLNK(rst.st_mode)
                or not stat.S_ISREG(rst.st_mode)
                or rst.st_uid not in (0, os.getuid())
            )
            if reg_bad or (rst is not None and (rst.st_mode & 0o022) != 0):
                return _emit(
                    {
                        "ok": False,
                        "status": "BLOCKED",
                        "code": "registry_mode_rejected",
                        "error": (
                            "capabilities.json missing, symlink, non-regular, wrong owner, or group/world-writable at "
                            + str(reg_path)
                            + " - run `chmod go-w "
                            + str(reg_path)
                            + "` or install the wheel copy before registering MCP"
                        ),
                    },
                    2,
                )
            return _emit(
                {
                    "ok": True,
                    "name": "agy-public-readonly",
                    "command": sys.executable,
                    "arguments": ["-I", "-B", str(srv_path)],
                    "environment": {},
                    "allow_full_file_access": False,
                    "approval": "HUMAN_REQUIRED",
                    "note": "Register manually in Gemini.app Settings > Connected Apps. If the UI forces full file access, abort and leave BLOCKED.",
                },
                0,
            )
        try:
            return _emit(list_bundled_mcp_connectors(), 0)
        except GeminiAppPolicyError as exc:
            return _emit({"ok": False, "status": "BLOCKED", "code": exc.code, "error": exc.message}, 2)
    if args.action == "presets":
        try:
            return _emit(list_task_presets(), 0)
        except GeminiAppPolicyError as exc:
            return _emit({"ok": False, "status": "BLOCKED", "code": exc.code, "error": exc.message}, 2)
    if args.action == "open-view":
        res = open_gemini_view(args.view, allow_focus=bool(args.allow_focus))
        return _emit(res, 0 if res.get("ok") else 2)
    if args.action == "open-conv":
        res = open_gemini_conversation(args.id, allow_focus=bool(args.allow_focus))
        return _emit(res, 0 if res.get("ok") else 2)
    if args.action == "chat":
        chat_prompt = args.prompt or ""
        if args.brief:
            chat_prompt, b_err = _safe_read_handoff_file(Path(args.brief).expanduser(), max_bytes=MAX_BRIEF_BYTES)
            if b_err:
                return _emit({"ok": False, "status": "BLOCKED", "code": "unsafe_brief_file", "error": b_err, "auto_retried": False}, 2)
        res = run_gemini_app_chat(
            chat_prompt,
            temp_chat=bool(args.temp_chat),
            timeout_sec=float(args.timeout),
            project_dir=Path(args.dir) if args.dir else None,
            helper_bin=_root_or(args.ext_helper_bin, "bin/gemini-app-controls", DEFAULT_EXT_HELPER_BIN),
            state_dir=_root_or(args.state_dir, "state", DEFAULT_STATE_DIR),
        )
        return _emit(res, 0 if res.get("ok") else 2)
    if args.action == "task":
        task_prompt = args.prompt or ""
        if args.brief:
            task_prompt, b_err = _safe_read_handoff_file(Path(args.brief).expanduser(), max_bytes=MAX_BRIEF_BYTES)
            if b_err:
                return _emit({"ok": False, "status": "BLOCKED", "code": "unsafe_brief_file", "error": b_err, "auto_retried": False}, 2)
        res = run_gemini_app_preset(
            args.preset,
            Path(args.dir),
            task_prompt,
            allow_high_risk=bool(args.allow_high_risk),
            require_single_dispatch=bool(args.require_single_dispatch),
            task_id=args.task_id,
            timeout_min=float(args.timeout),
            poll_sec=float(args.poll),
            mounts_root=_root_or(args.mounts_root, "mounts", DEFAULT_MOUNTS_ROOT),
            manifests_root=_root_or(args.manifests_root, "manifests", DEFAULT_MANIFESTS_ROOT),
            state_dir=_root_or(args.state_dir, "state", DEFAULT_STATE_DIR),
            helper_bin=_root_or(args.helper_bin, "bin/gemini-ax-helper", DEFAULT_HELPER_BIN),
        )
        if res.get("status") == "readonly_violation":
            return _emit(res, 3)
        return _emit(res, 0 if res.get("ok") else 2)
    if args.action in ("check", "status"):
        st = get_gemini_app_health(
            helper_bin=_root_or(args.helper_bin, "bin/gemini-ax-helper", None),
            mounts_root=_root_or(args.mounts_root, "mounts", None),
            state_dir=_root_or(args.state_dir, "state", None),
            probe_ax=(args.action == "check"),
        )
        return _emit({"status": "OK", "command": "gemini-app " + args.action, "gemini_app": st}, 0)
    if args.action in ("prepare-pool", "pool-free", "pool-status"):
        res = run_pool_command(
            args.action,
            mounts_root=_root_or(args.mounts_root, "mounts", DEFAULT_MOUNTS_ROOT),
            count=int(getattr(args, "count", 2)),
            helper_bin=_root_or(args.helper_bin, "bin/gemini-ax-helper", DEFAULT_HELPER_BIN),
            state_dir=_root_or(args.state_dir, "state", DEFAULT_STATE_DIR),
        )
        return _emit(res, 0 if res.get("ok") else 1)
    if args.action == "snapshot-preview":
        mounts_root = _root_or(args.mounts_root, "mounts", None)
        manifests_root = _root_or(args.manifests_root, "manifests", None)
        try:
            res = build_sanitized_snapshot(
                Path(args.dir),
                args.task_id,
                mounts_root=mounts_root,
                manifests_root=manifests_root,
            )
            return _emit(res, 0)
        except GeminiAppPolicyError as exc:
            return _emit({"ok": False, "status": "BLOCKED", "code": exc.code, "error": exc.message}, 2)

    prompt_text = args.prompt or ""
    if args.brief:
        prompt_text, b_err = _safe_read_handoff_file(Path(args.brief).expanduser(), max_bytes=MAX_BRIEF_BYTES)
        if b_err:
            return _emit({"ok": False, "status": "BLOCKED", "code": "unsafe_brief_file", "error": b_err, "auto_retried": False}, 2)
    if args.action == "followup" and not args.conv_id:
        return _emit({"ok": False, "status": "BLOCKED", "code": "missing_conv_id", "error": "followup requires --conv-id"}, 2)
    res = run_gemini_app_task(
        Path(args.dir) if args.dir else None,
        prompt_text,
        task_id=args.task_id,
        conv_id=args.conv_id,
        model=args.model,
        conv_title=args.conv_title,
        allow_edit=bool(args.allow_edit),
        require_single_dispatch=bool(args.require_single_dispatch),
        timeout_min=float(args.timeout),
        poll_sec=float(args.poll),
        mounts_root=_root_or(args.mounts_root, "mounts", DEFAULT_MOUNTS_ROOT),
        manifests_root=_root_or(args.manifests_root, "manifests", DEFAULT_MANIFESTS_ROOT),
        state_dir=_root_or(args.state_dir, "state", DEFAULT_STATE_DIR),
        helper_bin=_root_or(args.helper_bin, "bin/gemini-ax-helper", DEFAULT_HELPER_BIN),
    )
    if res.get("status") == "readonly_violation":
        return _emit(res, 3)
    return _emit(res, 0 if res.get("ok") else 2)


if __name__ == "__main__":
    raise SystemExit(cli_main())
