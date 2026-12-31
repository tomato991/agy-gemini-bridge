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
import hashlib
import io
import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import sysconfig
import tarfile
import time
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
DEFAULT_MOUNTS_ROOT = Path.home() / ".agy-bridge" / "gemini-app" / "mounts"
DEFAULT_MANIFESTS_ROOT = Path.home() / ".agy-bridge" / "gemini-app" / "manifests"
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
_PR1_LIVE_SEND_ENABLED = False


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


def verify_snapshot_readonly(snapshot_dir: Path, manifest_path: Path) -> Dict[str, Any]:
    """Fail-closed check that no file in a readonly snapshot was added, deleted, or modified."""
    snap = Path(snapshot_dir).resolve()
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    expected: Dict[str, str] = dict(manifest.get("files") or {})
    violations: List[Dict[str, str]] = []
    seen = set()
    for cur_root, dirs, files in os.walk(str(snap), followlinks=False):
        for dname in list(dirs):
            dp = Path(cur_root) / dname
            if dp.is_symlink():
                violations.append({"path": dp.relative_to(snap).as_posix(), "reason": "symlink_created"})
                dirs.remove(dname)
        for fname in sorted(files):
            fp = Path(cur_root) / fname
            rel = fp.relative_to(snap).as_posix()
            seen.add(rel)
            try:
                st = os.lstat(str(fp))
            except OSError:
                violations.append({"path": rel, "reason": "stat_failed"})
                continue
            if not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode) or st.st_nlink > 1:
                violations.append({"path": rel, "reason": "non_regular_or_link"})
                continue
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


def get_gemini_app_health(
    *,
    platform_name: Optional[str] = None,
    app_path: Path = DEFAULT_GEMINI_APP_PATH,
    vendor_dir: Optional[Path] = None,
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
    helper_bin = (Path(vendor_dir) if vendor_dir is not None else VENDOR_DIR) / "gemini-ax-helper"
    helper_built = helper_bin.is_file() and os.access(str(helper_bin), os.X_OK)
    version_tested = ver in TESTED_GEMINI_APP_VERSIONS if ver else False
    if ver is None:
        reason = "gemini_app_not_installed"
    elif not vendor["ok"]:
        reason = "vendor_checksum_mismatch"
    elif not running:
        reason = "gemini_app_not_running"
    elif not helper_built:
        reason = "helper_not_built_pr2"
    elif not _PR1_LIVE_SEND_ENABLED:
        reason = "pr1_foundation_send_disabled"
    else:
        reason = "ready"
    return {
        "available": False if not _PR1_LIVE_SEND_ENABLED else (ver is not None and vendor["ok"] and running and helper_built),
        "reason": reason,
        "version": ver,
        "version_tested": version_tested,
        "ax_trusted": False,
        "helper_built": helper_built,
        "app_running": running,
        "vendor_ok": vendor["ok"],
        "upstream_python": resolve_upstream_python(),
        "slots_free": 0,
        "live_send_enabled": _PR1_LIVE_SEND_ENABLED,
        "auto_routing_eligible": False,
    }


def _emit(payload: Dict[str, Any], rc: int = 0) -> int:
    sys.stdout.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    return rc


def cli_main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="agy-bridge gemini-app")
    parser.add_argument("--bridge-root", default=None)
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ("check", "status", "pool-status"):
        p = sub.add_parser(name)
        p.add_argument("--bridge-root", default=None)
        p.add_argument("--json", action="store_true", default=True)
    p_snap = sub.add_parser("snapshot-preview")
    p_snap.add_argument("--bridge-root", default=None)
    p_snap.add_argument("--dir", required=True)
    p_snap.add_argument("--task-id", default="preview-{}".format(int(time.time())))
    p_snap.add_argument("--mounts-root", default=None)
    p_snap.add_argument("--manifests-root", default=None)
    p_snap.add_argument("--json", action="store_true", default=True)
    for name in ("run", "followup", "prepare-pool", "pool-free"):
        p = sub.add_parser(name)
        p.add_argument("--bridge-root", default=None)
        p.add_argument("--dir", required=False)
        p.add_argument("--allow-edit", action="store_true", default=False)
        p.add_argument("--json", action="store_true", default=True)

    raw_args = list(argv) if argv is not None else sys.argv[1:]
    # Accept --bridge-root either before or after the subcommand without clobbering.
    top_br: Optional[str] = None
    filtered: List[str] = []
    idx = 0
    while idx < len(raw_args):
        tok = raw_args[idx]
        if tok == "--bridge-root" and idx + 1 < len(raw_args):
            top_br = raw_args[idx + 1]
            idx += 2
            continue
        if tok.startswith("--bridge-root="):
            top_br = tok.split("=", 1)[1]
            idx += 1
            continue
        filtered.append(tok)
        idx += 1
    args = parser.parse_args(filtered)
    br_val = top_br or getattr(args, "bridge_root", None)
    if args.action in ("check", "status", "pool-status"):
        st = get_gemini_app_health()
        return _emit({"status": "OK", "command": "gemini-app " + args.action, "gemini_app": st}, 0)
    if args.action == "snapshot-preview":
        br_path = Path(br_val).expanduser() if br_val else None
        mounts_root = Path(args.mounts_root) if args.mounts_root else ((br_path / "gemini-app" / "mounts") if br_path else None)
        manifests_root = Path(args.manifests_root) if args.manifests_root else ((br_path / "gemini-app" / "manifests") if br_path else None)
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
    return _emit(
        {
            "ok": False,
            "status": "not_enabled",
            "reason": "pr1_foundation_send_disabled",
            "action": args.action,
            "detail": "PR-1 ships firewall, vendored source, and read-only probes only; live send unlocks in PR-2.",
        },
        2,
    )


if __name__ == "__main__":
    raise SystemExit(cli_main())
