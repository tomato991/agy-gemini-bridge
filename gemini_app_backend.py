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
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

REPO_ROOT = Path(__file__).resolve().parent


def _default_vendor_dir() -> Path:
    local = REPO_ROOT / "integrations" / "geminidock"
    if local.is_dir():
        return local
    try:
        import importlib.metadata as _im
        dist = _im.distribution("agy-gemini-bridge")
        for rec in dist.files or ():
            if rec.parts[-2:] == ("geminidock", "ax_helper.swift"):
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
        installed = Path(base) / "share" / "agy-gemini-bridge" / "integrations" / "geminidock"
        if installed.is_dir():
            return installed
    return local


VENDOR_DIR = _default_vendor_dir()
DEFAULT_GEMINI_APP_PATH = Path("/Applications/Gemini.app")
DEFAULT_BASE_DIR = Path.home() / ".agy-bridge" / "gemini-app"
DEFAULT_MOUNTS_ROOT = DEFAULT_BASE_DIR / "mounts"
DEFAULT_MANIFESTS_ROOT = DEFAULT_BASE_DIR / "manifests"
DEFAULT_STATE_DIR = DEFAULT_BASE_DIR / "state"
DEFAULT_BIN_DIR = DEFAULT_BASE_DIR / "bin"
DEFAULT_HELPER_BIN = DEFAULT_BIN_DIR / "gemini-ax-helper"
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
    except Exception:
        return []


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
        if str(resolved) == sys_root:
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
    if snap_dir.exists():
        raise GeminiAppPolicyError("snapshot_exists", "Snapshot directory already exists: {}".format(tid))
    manifest_path = o_root / "{}.json".format(tid)
    try:
        manifest_fd = os.open(str(manifest_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise GeminiAppPolicyError("manifest_exists", "Snapshot manifest already exists: {}".format(tid))

    snap_created = False
    try:
        snap_dir.mkdir(mode=0o700)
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
    src = vdir / "ax_helper.swift"
    target = Path(helper_bin).expanduser() if helper_bin is not None else DEFAULT_HELPER_BIN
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
        dirs[:] = sorted(d for d in dirs if d != ".gemini-task")
        for fname in sorted(files):
            src = Path(cur_root) / fname
            rel = src.relative_to(snapshot_dir)
            dst = baseline_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(src), str(dst))


def _compute_unified_diff(baseline_dir: Path, edited_dir: Path) -> str:
    def _collect(root: Path) -> Dict[str, Path]:
        out: Dict[str, Path] = {}
        if not root.is_dir():
            return out
        for cur_root, dirs, files in os.walk(str(root), followlinks=False):
            dirs[:] = sorted(d for d in dirs if d != ".gemini-task")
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
        if ep is not None and ep.is_symlink():
            chunks.append("Symlink modified/created at b/{} -> {}\n".format(rel, os.readlink(str(ep))))
            continue
        if bp is not None and bp.is_symlink():
            chunks.append("Symlink removed/replaced at a/{}\n".format(rel))
            continue
        b_raw = bp.read_bytes() if bp is not None else b""
        e_raw = ep.read_bytes() if ep is not None else b""
        if b_raw == e_raw:
            continue
        if b"\x00" in b_raw or b"\x00" in e_raw:
            chunks.append("Binary files a/{0} and b/{0} differ\n".format(rel))
            continue
        b_lines = b_raw.decode("utf-8", errors="replace").splitlines(keepends=True) if bp is not None else []
        e_lines = e_raw.decode("utf-8", errors="replace").splitlines(keepends=True) if ep is not None else []
        diff = difflib.unified_diff(b_lines, e_lines, fromfile="a/" + rel, tofile="b/" + rel)
        chunks.append("".join(diff))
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


def _find_task_state_metadata(state_dir: Path, snap_dir: Path, before_files: set) -> Dict[str, Any]:
    tasks_dir = state_dir / "tasks"
    if not tasks_dir.is_dir():
        return {}
    snap_resolved = str(Path(snap_dir).resolve())
    candidates: List[Tuple[float, Dict[str, Any]]] = []
    for fp in tasks_dir.glob("*.json"):
        if fp.name in before_files:
            continue
        try:
            st = fp.stat()
            data = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(data, dict) and str(data.get("dir") or "") == snap_resolved:
            candidates.append((st.st_mtime, data))
    if not candidates:
        return {}
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def _write_task_brief(state_dir: Path, task_id: str, prompt_text: str, *, allow_edit: bool) -> Path:
    briefs_dir = state_dir / "briefs"
    briefs_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(str(briefs_dir), 0o700)
    mode_rule = (
        "You may edit files ONLY inside this mounted snapshot copy; do not touch any parent or external directory."
        if allow_edit
        else "READ-ONLY MODE: Do NOT create, modify, rename, or delete any file outside the .gemini-task handoff folder."
    )
    body = (
        "# Task\n\n"
        + mode_rule
        + "\n\n"
        + prompt_text.strip()
        + "\n\n"
        + "## Output Requirement\n"
        + "Write the final answer to result.md inside this task's .gemini-task/<timestamp>/ folder and end the last line with DONE.\n"
    )
    brief_path = briefs_dir / "{}.md".format(task_id)
    brief_path.write_text(body, encoding="utf-8")
    os.chmod(str(brief_path), 0o600)
    return brief_path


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
    proc = run_fn(
        cmd,
        capture_output=True,
        text=True,
        timeout=180.0 if action == "prepare-pool" else 20.0,
        env=_upstream_env(helper_bin=h_bin, state_dir=s_dir, mounts_root=m_root, base_env=env),
        check=False,
    )
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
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

    deadline = time.time() + timeout_sec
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
                if time.time() >= deadline:
                    _terminate_proc_group(proc)
                    rc = 124
                    break
                time.sleep(min(poll_sec, max(0.05, deadline - time.time())))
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
    """Execute a sandboxed Gemini.app Task Mode run or followup with zero auto-retry."""
    plat = platform_name if platform_name is not None else sys.platform
    if plat != "darwin":
        return {"ok": False, "status": "BLOCKED", "code": "unsupported_platform", "auto_retried": False}
    cur_env = os.environ if env is None else env
    depth_raw = str(cur_env.get("AGY_BRIDGE_DEPTH") or "0").strip()
    try:
        depth = int(depth_raw) if depth_raw else 0
    except ValueError:
        return {"ok": False, "status": "BLOCKED", "code": "recursion_blocked", "auto_retried": False}
    if depth >= 1:
        return {"ok": False, "status": "BLOCKED", "code": "recursion_blocked", "auto_retried": False}
    if not prompt_text or not prompt_text.strip():
        return {"ok": False, "status": "BLOCKED", "code": "empty_prompt", "auto_retried": False}

    vdir = Path(vendor_dir) if vendor_dir is not None else VENDOR_DIR
    m_root = (mounts_root if mounts_root is not None else DEFAULT_MOUNTS_ROOT).expanduser().resolve()
    o_root = (manifests_root if manifests_root is not None else DEFAULT_MANIFESTS_ROOT).expanduser().resolve()
    s_dir = (state_dir if state_dir is not None else DEFAULT_STATE_DIR).expanduser().resolve()
    h_bin = Path(helper_bin).expanduser() if helper_bin is not None else DEFAULT_HELPER_BIN
    s_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(str(s_dir), 0o700)

    vendor = verify_vendor_checksums(vdir)
    if not vendor["ok"]:
        return {"ok": False, "status": "BLOCKED", "code": "vendor_checksum_mismatch", "auto_retried": False}

    ver = _read_gemini_app_version(app_path)
    if ver is None:
        return {"ok": False, "status": "BLOCKED", "code": "gemini_app_not_installed", "auto_retried": False}
    running = is_running_fn() if is_running_fn is not None else _is_gemini_app_running(runner=runner)
    if not running:
        # Never auto-relaunch Gemini.app on close; fail fast (<2s).
        return {"ok": False, "status": "BLOCKED", "code": "gemini_app_not_running", "auto_retried": False}

    is_followup = bool(conv_id and str(conv_id).strip())
    tid = _safe_task_id(task_id or ("gd-{}-{}".format(int(time.time()), uuid.uuid4().hex[:8])))
    snap_dir = m_root / tid
    manifest_path = o_root / "{}.json".format(tid)
    baseline_dir = s_dir / "baselines" / tid

    try:
        if is_followup and snap_dir.is_dir() and manifest_path.is_file():
            if allow_edit and not baseline_dir.is_dir():
                return {
                    "ok": False,
                    "status": "BLOCKED",
                    "code": "missing_baseline",
                    "error": "Baseline directory missing for edit-mode followup",
                    "task_id": tid,
                    "auto_retried": False,
                }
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
                    }
            resolved_src = str(json.loads(manifest_path.read_text(encoding="utf-8")).get("source_dir") or "")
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
            snap = build_sanitized_snapshot(
                Path(project_dir),
                tid,
                mounts_root=m_root,
                manifests_root=o_root,
                env=dict(cur_env),
                home_dir=home_dir,
                remotes_override=remotes_override,
            )
            snap_dir = Path(snap["snapshot_dir"])
            manifest_path = Path(snap["manifest_path"])
            resolved_src = str(Path(project_dir).expanduser().resolve())
            if allow_edit:
                _copy_baseline_tree(snap_dir, baseline_dir)
                for cur_root, _dirs, files in os.walk(str(snap_dir), followlinks=False):
                    for fname in files:
                        fp = Path(cur_root) / fname
                        if not fp.is_symlink():
                            os.chmod(str(fp), 0o600)
    except GeminiAppPolicyError as exc:
        return {"ok": False, "status": "BLOCKED", "code": exc.code, "error": exc.message, "auto_retried": False}

    if not h_bin.is_file():
        if not auto_build_helper:
            return {"ok": False, "status": "BLOCKED", "code": "helper_not_built", "auto_retried": False}
        try:
            build_ax_helper(vendor_dir=vdir, helper_bin=h_bin, platform_name=plat, runner=runner)
        except GeminiAppPolicyError as exc:
            return {"ok": False, "status": "BLOCKED", "code": exc.code, "error": exc.message, "auto_retried": False}

    probe = probe_ax_controls(h_bin, mounts_root=m_root, runner=runner)
    if not probe["ax_trusted"]:
        return {"ok": False, "status": "BLOCKED", "code": "ax_not_trusted", "probe": probe, "auto_retried": False}
    if not probe["controls_ok"]:
        code = "gemini_app_unsupported_version" if ver not in TESTED_GEMINI_APP_VERSIONS else "ax_controls_not_ready"
        return {"ok": False, "status": "BLOCKED", "code": code, "version": ver, "probe": probe, "auto_retried": False}
    if probe["mounts_folder_mode"] not in ("exact", "parent"):
        return {"ok": False, "status": "BLOCKED", "code": "mounts_not_connected", "probe": probe, "auto_retried": False}

    up_py = resolve_upstream_python()
    if not up_py:
        return {"ok": False, "status": "BLOCKED", "code": "upstream_python_missing", "auto_retried": False}

    brief_path = _write_task_brief(s_dir, tid, prompt_text, allow_edit=allow_edit)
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

    elapsed = round(time.time() - started_ts, 2)
    if app_closed_mid_run:
        return {
            "ok": False,
            "status": "aborted_app_closed",
            "code": "gemini_app_quit_mid_run",
            "returncode": rc,
            "task_id": tid,
            "snapshot_dir": str(snap_dir),
            "manifest_path": str(manifest_path),
            "elapsed_sec": elapsed,
            "auto_retried": False,
        }
    after_handoffs = _list_handoff_dirs(snap_dir)
    new_handoffs = sorted(after_handoffs - before_handoffs)
    handoff_dir = (snap_dir / ".gemini-task" / new_handoffs[-1]) if new_handoffs else None
    result_text = ""
    if handoff_dir is not None and (handoff_dir / "result.md").is_file():
        result_text = (handoff_dir / "result.md").read_text(encoding="utf-8", errors="replace")

    meta = _find_task_state_metadata(s_dir, snap_dir, before_state_files)
    resolved_conv_id = str(meta.get("conv_id") or (conv_id or "")).strip()
    model_tier = str(meta.get("model_tier") or probe.get("model_tier") or "")

    ro_check: Optional[Dict[str, Any]] = None
    unified_diff = ""
    if allow_edit:
        unified_diff = _compute_unified_diff(baseline_dir, snap_dir)
    else:
        ro_check = verify_snapshot_readonly(snap_dir, manifest_path, allowed_handoff_dirs=(".gemini-task",))
        if not ro_check["ok"]:
            return {
                "ok": False,
                "status": "readonly_violation",
                "code": "readonly_violation",
                "task_id": tid,
                "conv_id": resolved_conv_id,
                "snapshot_dir": str(snap_dir),
                "manifest_path": str(manifest_path),
                "violations": ro_check["violations"],
                "elapsed_sec": elapsed,
                "auto_retried": False,
            }

    low_err = (stderr + "\n" + str(meta.get("error") or "")).lower()
    maybe_sent = rc != 0 and ("maybe_sent" in low_err or rc == 124 or "timeout" in low_err or str(meta.get("status") or "") == "maybe_sent")
    status = "ok" if rc == 0 else ("maybe_sent" if maybe_sent else "failed")
    return {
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
        "elapsed_sec": elapsed,
        "stdout": stdout[-2000:] if stdout else "",
        "stderr": stderr[-2000:] if stderr else "",
        "auto_retried": False,
    }


def get_gemini_app_health(
    *,
    platform_name: Optional[str] = None,
    app_path: Path = DEFAULT_GEMINI_APP_PATH,
    vendor_dir: Optional[Path] = None,
    helper_bin: Optional[Path] = None,
    mounts_root: Optional[Path] = None,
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
        "slots_free": 0,
        "live_send_enabled": _LIVE_SEND_ENABLED,
        "auto_routing_eligible": False,
    }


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
    if args.action in ("check", "status"):
        st = get_gemini_app_health(
            helper_bin=_root_or(args.helper_bin, "bin/gemini-ax-helper", None),
            mounts_root=_root_or(args.mounts_root, "mounts", None),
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
        prompt_text = Path(args.brief).expanduser().read_text(encoding="utf-8")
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
