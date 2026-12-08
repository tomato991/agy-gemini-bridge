#!/usr/bin/env python3
"""Zero-dependency Python 3.8+ loopback Remote MCP (2025-11-25) and OAuth 2.1 gateway.

Decomposed and adapted under the MIT License from mingzi206-gh/GemBridge v0.8.0
(`gateway/mcp_server.py`, `gateway/oauth_server.py`, `gateway/jobs_store.py`,
`gateway/file_ops.py`, `gateway/exec_policy.py`, `gateway/verify_and_compact.py`).
"""
from __future__ import annotations

import argparse
import ast
import base64
import collections
from concurrent.futures import ThreadPoolExecutor
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import fnmatch
import hashlib
import hmac
import html
import json
import math
import os
from pathlib import Path
import queue
import re
import secrets
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple
from urllib.parse import parse_qs, urlencode, urlparse

from _bridge_util import (
    _atomic_write_bytes,
    _atomic_write_json,
    _atomic_write_text,
    _ensure_secure_dir,
    _pid_alive,
    _run_git,
    _utc_now_iso,
    non_interactive_subprocess_env,
    resolve_bridge_root,
    resolve_path_safe,
    write_secret_excl_0600,
)
from log_compactor import compact_command_output, is_pure_sleep_command
from sanitizer import is_binary_bytes, is_excluded_rel_path, redact_text


def _redact(text: str) -> str:
    return redact_text(text)[0]

GATEWAY_VERSION = "3.2.0"
BIND_HOST = "127.0.0.1"
DEFAULT_PORT = 8787
SUPPORTED_MCP_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MCP_SERVER_NAME = "agy-gemini-bridge-remote-mcp"

PAIRING_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_PAIRING_CODE_RE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{8}$")
PAIRING_TTL_SEC = 120
MAX_ACTIVE_PAIRING_CODES = 16

OAUTH_CODE_TTL_SEC = 120
OAUTH_CSRF_TTL_SEC = 600
OAUTH_ACCESS_TTL_SEC = 86400
OAUTH_REFRESH_TTL_SEC = 30 * 86400
MAX_OAUTH_CLIENTS = 200
MAX_OAUTH_TOKENS = 500
MAX_DCR_PER_IP_5M = 40
MAX_BODY_BYTES = 4 * 1024 * 1024
MAX_FORM_BYTES = 64 * 1024

SSE_MAX_GLOBAL_STREAMS = 16
SSE_MAX_SESSION_STREAMS = 2
SSE_PING_INTERVAL_SEC = 15.0

MAX_TREE_ENTRIES = 60
MAX_SEARCH_BATCH_ITEMS = 8
MAX_READ_BATCH_ITEMS = 10
MAX_READ_BATCH_TOTAL_LINES = 2000
MAX_FILE_PATCH_BYTES = 2 * 1024 * 1024
MAX_FILE_WRITE_BYTES = 2 * 1024 * 1024
MAX_SYNC_BUF_BYTES = 512 * 1024
MAX_JOB_BUF_BYTES = 1024 * 1024
MAX_CONCURRENT_SYNC = 6
MAX_CONCURRENT_JOBS = 4
MAX_QUEUED_JOBS = 24
MAX_VERIFY_CMD_CHARS = 2048

PROXY_HEADERS = frozenset(
    {
        "x-forwarded-for",
        "forwarded",
        "cf-connecting-ip",
        "x-real-ip",
        "x-forwarded-host",
        "x-forwarded-proto",
    }
)
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_SAFE_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.-]{1,31}$")
_SAFE_PROXY_HOST_RE = re.compile(r"^[A-Za-z0-9.-]+(?::\d{1,5})?$")
_FORWARDED_PROTO_HTTPS_RE = re.compile(r'(?:^|[;\s])proto\s*=\s*"?https"?(?=$|[;\s])')
_FORBIDDEN_REDIRECT_SCHEMES = frozenset(
    {
        "javascript",
        "data",
        "vbscript",
        "file",
        "blob",
        "about",
        "ms-msdt",
        "search-ms",
        "smb",
        "ftp",
        "ftps",
        "sftp",
        "cmd",
        "shell",
        "rlogin",
        "telnet",
        "ldap",
        "ldaps",
        "mailto",
        "tel",
        "sms",
        "ws",
        "wss",
        "gopher",
        "jar",
    }
)
_SHELL_META_RE = re.compile(r"[;&|<>`$\r\n\x00]")
_DENIED_DIR_NAMES = frozenset({".git", ".ssh", ".gnupg", ".aws"})
_DENIED_NAME_GLOBS = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.jks",
    "id_rsa*",
    "id_ed25519*",
    "id_ecdsa*",
    "id_dsa*",
    ".npmrc",
    ".pypirc",
    ".netrc",
)
_SECRET_NAME_EXTS = frozenset({"", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".env", ".txt"})
_ALLOWED_TOOLS = frozenset({"pytest", "python_check", "git", "rg", "ruff", "npm_test"})
_READONLY_GIT_SUBCOMMANDS = frozenset({"status", "diff", "log", "show", "branch", "rev-parse", "ls-files", "grep"})
_FORBIDDEN_GIT_SUBCOMMANDS = frozenset(
    {"push", "remote", "config", "clean", "reset", "filter-branch", "gc", "fetch", "pull", "clone", "archive", "daemon"}
)
_FORBIDDEN_GIT_FLAGS = ("--upload-pack", "--exec", "--ext-diff", "--git-dir", "--work-tree")
_ALLOWED_PY_MODULES = frozenset({"py_compile", "unittest", "pytest", "ruff", "mypy", "compileall"})


class GatewayHttpError(Exception):
    """Structured HTTP-level error mapped to HTTP status and JSON body."""

    def __init__(self, status: int, message: str, hint: str = "", error_code: str = "invalid_request") -> None:
        super().__init__(message)
        self.status = status
        self.hint = hint
        self.error_code = error_code


def _sha256_hex(val: str) -> str:
    return hashlib.sha256(val.encode("utf-8")).hexdigest()


def _pkce_s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _compact_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=True, separators=(",", ":"))


def _validate_redirect_uri(uri: Any) -> bool:
    if not isinstance(uri, str):
        return False
    s = uri.strip()
    if not s or len(s) > 512 or any(ord(ch) < 32 or ord(ch) == 127 or ch in (" ", "\\") for ch in s):
        return False
    parsed = urlparse(s)
    if parsed.fragment:
        return False
    if parsed.username is not None or parsed.password is not None or "@" in (parsed.netloc or ""):
        return False
    scheme = (parsed.scheme or "").lower()
    if not scheme or scheme in _FORBIDDEN_REDIRECT_SCHEMES or not _SAFE_SCHEME_RE.match(scheme):
        return False
    if scheme in ("http", "https"):
        try:
            _ = parsed.port
        except ValueError:
            return False
        host = (parsed.hostname or "").lower()
        if not host:
            return False
        if scheme == "http":
            return host in LOOPBACK_HOSTS
        return True
    return bool(parsed.netloc or parsed.path)


def _is_loopback_addr(ip_str: str) -> bool:
    s = (ip_str or "").strip().lower()
    if s.startswith("::ffff:"):
        s = s[7:]
    return s in ("127.0.0.1", "::1", "localhost")


def _has_proxy_headers(headers: Any) -> bool:
    if not headers:
        return False
    for key in headers.keys():
        if str(key).strip().lower() in PROXY_HEADERS:
            return True
    return False


def _validate_public_url(public_url: Optional[str]) -> Optional[str]:
    if public_url is None:
        return None
    if not isinstance(public_url, str):
        raise ValueError("public_url must be a string")
    if not public_url or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in public_url):
        raise ValueError("public_url must not be empty or contain whitespace/control characters")
    if "@" in public_url:
        raise ValueError("public_url must not contain userinfo '@'")
    low = public_url.lower()
    if not (low.startswith("http://") or low.startswith("https://")):
        raise ValueError("public_url must start with http:// or https://")
    cleaned = public_url.rstrip("/")
    parsed = urlparse(cleaned)
    if not parsed.netloc or not parsed.hostname:
        raise ValueError("public_url must include a valid host")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("public_url must not contain userinfo")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError(f"public_url has invalid port: {exc}") from exc
    if parsed.query or parsed.fragment:
        raise ValueError("public_url must not contain query or fragment")
    return f"{parsed.scheme.lower()}://{parsed.netloc}{parsed.path}"


def _extract_safe_proxy_host(raw_header: str) -> Optional[str]:
    if not raw_header or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_header):
        return None
    cand = raw_header.split(",", 1)[0].strip()
    if not cand or not _SAFE_PROXY_HOST_RE.match(cand):
        return None
    if ":" in cand:
        host_part, port_part = cand.rsplit(":", 1)
        try:
            port_num = int(port_part)
        except ValueError:
            return None
        if not host_part or port_num < 1 or port_num > 65535:
            return None
    else:
        host_part = cand
    if host_part.startswith(".") or host_part.endswith(".") or ".." in host_part:
        return None
    return cand


def _host_header_is_loopback(raw_host: str) -> bool:
    cand = (raw_host or "").split(",", 1)[0].strip().lower()
    if not cand:
        return True
    if cand.startswith("["):
        end = cand.find("]")
        host_only = cand[1:end] if end != -1 else cand
    elif cand.count(":") == 1:
        host_only = cand.rsplit(":", 1)[0]
    else:
        host_only = cand
    return _is_loopback_addr(host_only)


def _resolve_proxy_scheme(headers: Any) -> str:
    xfp = (headers.get("X-Forwarded-Proto") or "").split(",", 1)[0].strip().lower()
    cf_visitor = (headers.get("CF-Visitor") or "").lower()
    fwd = (headers.get("Forwarded") or "").split(",", 1)[0].lower()
    if xfp == "https" or "https" in cf_visitor or _FORWARDED_PROTO_HTTPS_RE.search(fwd):
        return "https"
    return "http"


def _is_sensitive_path(workspace_root: Path, resolved: Path) -> bool:
    try:
        rel_parts = [p.lower() for p in resolved.relative_to(workspace_root).parts]
    except ValueError:
        return True
    if any(part in _DENIED_DIR_NAMES for part in rel_parts):
        return True
    name_low = resolved.name.lower()
    if any(fnmatch.fnmatch(name_low, pat) for pat in _DENIED_NAME_GLOBS):
        return True
    if ("secret" in name_low or "credential" in name_low) and resolved.suffix.lower() in _SECRET_NAME_EXTS:
        return True
    return False


def _resolve_jail_path(
    workspace_root: Path,
    raw_path: str,
    *,
    must_exist: bool = False,
    allow_root: bool = False,
) -> Tuple[Path, str]:
    if not isinstance(raw_path, str):
        raise GatewayHttpError(400, "path must be a string")
    if "\x00" in raw_path:
        raise GatewayHttpError(400, "path must not contain NUL bytes")
    cleaned = raw_path.strip()
    if not cleaned:
        cleaned = "."
    if cleaned != ".":
        segs = cleaned.replace("\\", "/").split("/")
        for idx, seg in enumerate(segs):
            if not seg or seg in (".", ".."):
                continue
            if seg.endswith(".") or seg.endswith(" "):
                raise GatewayHttpError(403, f"Forbidden trailing dot or space in path: {raw_path}")
            if ":" in seg:
                is_drive = idx == 0 and len(seg) == 2 and seg[0].isalpha() and seg[1] == ":"
                if not is_drive:
                    raise GatewayHttpError(403, f"Forbidden colon in path: {raw_path}")

    p_obj = Path(cleaned)
    if p_obj.is_absolute():
        cand = p_obj
        try:
            rel_tail = cand.relative_to(workspace_root)
        except ValueError as exc:
            raise GatewayHttpError(403, f"Path resolves outside workspace root: {raw_path}") from exc
        cur = workspace_root
        for seg in rel_tail.parts:
            cur = cur / seg
            if os.path.islink(cur):
                raise GatewayHttpError(403, f"Refusing symlink path component: {raw_path}")
    else:
        cand = workspace_root / cleaned
        cur = workspace_root
        for seg in cleaned.replace("\\", "/").split("/"):
            if not seg or seg == ".":
                continue
            if seg == "..":
                cur = cur.parent
                continue
            cur = cur / seg
            if os.path.islink(cur):
                raise GatewayHttpError(403, f"Refusing symlink path component: {raw_path}")

    if os.path.islink(cand):
        raise GatewayHttpError(403, f"Refusing symlink target: {raw_path}")

    try:
        resolved = resolve_path_safe(cand, [workspace_root])
    except ValueError as exc:
        raise GatewayHttpError(403, f"Path resolves outside workspace root: {raw_path}") from exc

    if resolved == workspace_root and not allow_root:
        raise GatewayHttpError(400, "Target path must reference a file inside the workspace, not workspace root")

    if resolved != workspace_root and _is_sensitive_path(workspace_root, resolved):
        raise GatewayHttpError(403, f"Access to sensitive path is blocked: {raw_path}")

    if must_exist and not resolved.exists():
        raise GatewayHttpError(404, f"Path does not exist: {raw_path}")

    rel = resolved.relative_to(workspace_root).as_posix() if resolved != workspace_root else "."
    return resolved, rel


def _is_git_repo(workspace_root: Path) -> bool:
    return (workspace_root / ".git").exists()


def _check_worktree_mutation_allowed(
    workspace_root: Path,
    resolved: Path,
    rel_posix: str,
    *,
    require_worktree: bool,
) -> None:
    if not require_worktree or not _is_git_repo(workspace_root):
        return
    try:
        parts = resolved.relative_to(workspace_root).parts
    except ValueError as exc:
        raise GatewayHttpError(403, f"Path outside workspace root: {rel_posix}") from exc
    if len(parts) < 3 or parts[0] != ".worktrees" or parts[1] in ("", ".", ".."):
        raise GatewayHttpError(
            403,
            f"Direct mutation outside .worktrees/<task>/ is blocked when require_worktree=True: {rel_posix}",
            hint="Use wt_manage(action='create', task=...) first",
        )


def _decode_file_preserving_meta(raw: bytes) -> Tuple[str, str, str, bool]:
    if b"\x00" in raw[:4096]:
        raise GatewayHttpError(400, "Binary file cannot be patched")
    has_bom = raw.startswith(b"\xef\xbb\xbf")
    if has_bom:
        decoded = raw[3:].decode("utf-8")
        encoding = "utf-8"
    else:
        try:
            decoded = raw.decode("utf-8")
            encoding = "utf-8"
        except UnicodeDecodeError:
            decoded = raw.decode("gb18030", errors="replace")
            encoding = "gb18030"
    crlf_cnt = decoded.count("\r\n")
    lf_only_cnt = decoded.count("\n") - crlf_cnt
    native_eol = "\r\n" if (crlf_cnt > 0 and crlf_cnt >= lf_only_cnt) else "\n"
    return decoded.replace("\r\n", "\n"), native_eol, encoding, has_bom


def _encode_file_preserving_meta(lf_text: str, native_eol: str, encoding: str, has_bom: bool) -> bytes:
    out_text = lf_text.replace("\n", "\r\n") if native_eol == "\r\n" else lf_text
    try:
        encoded = out_text.encode(encoding)
    except UnicodeEncodeError:
        encoded = out_text.encode("utf-8")
    return (b"\xef\xbb\xbf" + encoded) if has_bom else encoded


def _closest_patch_hint(text: str, target: str) -> str:
    first_line = next((ln.strip() for ln in target.splitlines() if ln.strip()), "")
    if not first_line:
        return "Check target whitespace and line context."
    lines = text.splitlines()
    for idx, ln in enumerate(lines, 1):
        if first_line[:24] and first_line[:24] in ln:
            return f"Closest text near line {idx}: {ln.strip()[:100]}"
    return "Target text not found in file."


class OAuthStore:
    """SQLite WAL OAuth 2.1 store + in-memory hashed 2-minute pairing codes."""

    def __init__(
        self,
        db_path: Path,
        api_token: str,
        *,
        refresh_grace_sec: float = 0.0,
    ) -> None:
        self.db_path = Path(db_path)
        self.api_token_fp = _sha256_hex(api_token)
        self.refresh_grace_sec = max(0.0, float(refresh_grace_sec))
        self._lock = threading.Lock()
        self._dcr_hits: Dict[str, collections.deque] = {}
        self._pairing_codes: Dict[str, float] = {}
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        _ensure_secure_dir(self.db_path.parent)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _init_db(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS oauth_clients (
                    client_id TEXT PRIMARY KEY,
                    client_name TEXT NOT NULL,
                    redirect_uris_json TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS oauth_csrf (
                    csrf_hash TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    binding_hash TEXT NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS oauth_codes (
                    code_hash TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    redirect_uri TEXT NOT NULL,
                    code_challenge TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    api_token_fp TEXT NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS oauth_tokens (
                    access_hash TEXT PRIMARY KEY,
                    refresh_hash TEXT UNIQUE NOT NULL,
                    client_id TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    api_token_fp TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    access_expires_at REAL NOT NULL,
                    refresh_expires_at REAL NOT NULL,
                    rotated_at REAL NOT NULL DEFAULT 0,
                    family_id TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_oauth_tokens_family ON oauth_tokens(family_id);
                """
            )
            conn.commit()
        finally:
            conn.close()
        if os.name != "nt":
            with contextlib.suppress(OSError):
                os.chmod(self.db_path, 0o600)

    def allow_dcr(self, ip: str) -> bool:
        now = time.monotonic()
        with self._lock:
            dq = self._dcr_hits.get(ip)
            if dq is None:
                dq = collections.deque()
                self._dcr_hits[ip] = dq
            while dq and now - dq[0] > 300.0:
                dq.popleft()
            if len(dq) >= MAX_DCR_PER_IP_5M:
                return False
            dq.append(now)
            return True

    def register_client(self, client_name: str, redirect_uris: List[str]) -> Dict[str, Any]:
        client_id = f"agymcp_cli_{secrets.token_hex(12)}"
        now = time.time()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "INSERT INTO oauth_clients (client_id, client_name, redirect_uris_json, created_at) VALUES (?,?,?,?)",
                    (client_id, client_name[:120], json.dumps(redirect_uris, ensure_ascii=True), now),
                )
                conn.execute(
                    """
                    DELETE FROM oauth_clients
                    WHERE client_id NOT IN (SELECT DISTINCT client_id FROM oauth_tokens)
                      AND client_id NOT IN (
                          SELECT client_id FROM oauth_clients ORDER BY created_at DESC LIMIT ?
                      )
                    """,
                    (MAX_OAUTH_CLIENTS,),
                )
                conn.commit()
            finally:
                conn.close()
        return {
            "client_id": client_id,
            "client_name": client_name[:120],
            "client_id_issued_at": int(now),
            "redirect_uris": list(redirect_uris),
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        }

    def get_client(self, client_id: str) -> Optional[Dict[str, Any]]:
        if not client_id:
            return None
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM oauth_clients WHERE client_id=?", (client_id,)).fetchone()
            if not row:
                return None
            return {
                "client_id": str(row["client_id"]),
                "client_name": str(row["client_name"]),
                "redirect_uris": json.loads(row["redirect_uris_json"]),
            }
        finally:
            conn.close()

    def create_pairing_code(self, ttl_sec: int = PAIRING_TTL_SEC) -> Dict[str, Any]:
        ttl = max(1, min(600, int(ttl_sec)))
        raw_chars = "".join(secrets.choice(PAIRING_ALPHABET) for _ in range(8))
        formatted = f"{raw_chars[:4]}-{raw_chars[4:]}"
        now = time.time()
        expires_at = now + ttl
        code_hash = _sha256_hex(raw_chars)
        with self._lock:
            expired = [k for k, exp in self._pairing_codes.items() if exp < now]
            for k in expired:
                self._pairing_codes.pop(k, None)
            self._pairing_codes[code_hash] = expires_at
            while len(self._pairing_codes) > MAX_ACTIVE_PAIRING_CODES:
                oldest_key = min(self._pairing_codes, key=lambda k: self._pairing_codes[k])
                self._pairing_codes.pop(oldest_key, None)
        return {"code": formatted, "expires_at": int(math.ceil(expires_at)), "ttl_sec": ttl}

    def consume_pairing_code(self, raw: str) -> bool:
        if not isinstance(raw, str):
            return False
        cleaned = re.sub(r"[\s\-]+", "", raw).upper()
        if not _PAIRING_CODE_RE.match(cleaned):
            return False
        now = time.time()
        code_hash = _sha256_hex(cleaned)
        with self._lock:
            expired = [k for k, exp in self._pairing_codes.items() if exp < now]
            for k in expired:
                self._pairing_codes.pop(k, None)
            exp = None
            for k in list(self._pairing_codes.keys()):
                if hmac.compare_digest(k, code_hash):
                    exp = self._pairing_codes.pop(k, None)
                    break
            return exp is not None and exp >= now

    def create_csrf(self, client_id: str, redirect_uri: str, code_challenge: str) -> str:
        raw = secrets.token_urlsafe(24)
        now = time.time()
        binding = _sha256_hex(f"{client_id}\n{redirect_uri}\n{code_challenge}")
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("DELETE FROM oauth_csrf WHERE expires_at < ?", (now,))
                conn.execute(
                    "INSERT INTO oauth_csrf (csrf_hash, client_id, binding_hash, expires_at) VALUES (?,?,?,?)",
                    (_sha256_hex(raw), client_id, binding, now + OAUTH_CSRF_TTL_SEC),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return raw

    def consume_csrf(self, raw: str, client_id: str, redirect_uri: str, code_challenge: str) -> bool:
        if not raw or not client_id:
            return False
        now = time.time()
        h = _sha256_hex(raw)
        expected = _sha256_hex(f"{client_id}\n{redirect_uri}\n{code_challenge}")
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT client_id, binding_hash, expires_at FROM oauth_csrf WHERE csrf_hash=?", (h,)).fetchone()
                conn.execute("DELETE FROM oauth_csrf WHERE csrf_hash=? OR expires_at < ?", (h, now))
                conn.commit()
                if not row:
                    return False
                return (
                    row["client_id"] == client_id
                    and hmac.compare_digest(str(row["binding_hash"]), expected)
                    and float(row["expires_at"]) >= now
                )
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def create_code(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        resource: str,
        scope: str,
    ) -> str:
        raw = secrets.token_urlsafe(32)
        now = time.time()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("DELETE FROM oauth_codes WHERE expires_at < ?", (now,))
                conn.execute(
                    """
                    INSERT INTO oauth_codes
                      (code_hash, client_id, redirect_uri, code_challenge, resource, scope, api_token_fp, expires_at)
                    VALUES (?,?,?,?,?,?,?,?)
                    """,
                    (
                        _sha256_hex(raw),
                        client_id,
                        redirect_uri,
                        code_challenge,
                        resource,
                        scope,
                        self.api_token_fp,
                        now + OAUTH_CODE_TTL_SEC,
                    ),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return raw

    def exchange_code(
        self,
        *,
        code: str,
        client_id: str,
        redirect_uri: str,
        code_verifier: str,
    ) -> Optional[Dict[str, Any]]:
        if not code or not code_verifier or not (43 <= len(code_verifier) <= 128):
            return None
        try:
            computed = _pkce_s256(code_verifier)
        except UnicodeEncodeError:
            return None

        now = time.time()
        h = _sha256_hex(code)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM oauth_codes WHERE code_hash=?", (h,)).fetchone()
                conn.execute("DELETE FROM oauth_codes WHERE code_hash=? OR expires_at < ?", (h, now))
                if not row:
                    conn.commit()
                    return None
                if float(row["expires_at"]) < now or row["api_token_fp"] != self.api_token_fp:
                    conn.commit()
                    return None
                if not client_id or row["client_id"] != client_id:
                    conn.commit()
                    return None
                if not redirect_uri or row["redirect_uri"] != redirect_uri:
                    conn.commit()
                    return None
                if not hmac.compare_digest(computed, str(row["code_challenge"])):
                    conn.commit()
                    return None

                access_token = f"agymcp_at_{secrets.token_hex(32)}"
                refresh_token = f"agymcp_rt_{secrets.token_hex(32)}"
                family_id = f"fam_{secrets.token_hex(12)}"
                conn.execute(
                    """
                    INSERT INTO oauth_tokens
                      (access_hash, refresh_hash, client_id, scope, resource, api_token_fp, created_at, access_expires_at, refresh_expires_at, rotated_at, family_id)
                    VALUES (?,?,?,?,?,?,?,?,?,0,?)
                    """,
                    (
                        _sha256_hex(access_token),
                        _sha256_hex(refresh_token),
                        row["client_id"],
                        row["scope"],
                        row["resource"],
                        self.api_token_fp,
                        now,
                        now + OAUTH_ACCESS_TTL_SEC,
                        now + OAUTH_REFRESH_TTL_SEC,
                        family_id,
                    ),
                )
                self._prune_tokens_locked(conn, now)
                conn.commit()
                return {
                    "access_token": access_token,
                    "token_type": "Bearer",
                    "expires_in": OAUTH_ACCESS_TTL_SEC,
                    "refresh_token": refresh_token,
                    "scope": row["scope"] or "mcp:tools",
                }
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def refresh(self, *, refresh_token: str, client_id: str = "") -> Optional[Dict[str, Any]]:
        if not refresh_token:
            return None
        now = time.time()
        rh = _sha256_hex(refresh_token)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM oauth_tokens WHERE refresh_hash=?", (rh,)).fetchone()
                if not row:
                    conn.commit()
                    return None
                if float(row["refresh_expires_at"]) < now or row["api_token_fp"] != self.api_token_fp:
                    conn.execute("DELETE FROM oauth_tokens WHERE refresh_hash=?", (rh,))
                    conn.commit()
                    return None
                if client_id and row["client_id"] != client_id:
                    conn.commit()
                    return None

                family_id = str(row["family_id"] or "").strip()
                rotated_at = float(row["rotated_at"] or 0.0)
                if rotated_at > 0.0:
                    # Replay detected: revoke the entire token family per OAuth 2.1 Section 4.3.1.
                    if family_id:
                        conn.execute("DELETE FROM oauth_tokens WHERE family_id=?", (family_id,))
                    else:
                        conn.execute("DELETE FROM oauth_tokens WHERE refresh_hash=?", (rh,))
                    conn.commit()
                    return None

                if not family_id:
                    family_id = f"fam_{secrets.token_hex(12)}"
                new_access = f"agymcp_at_{secrets.token_hex(32)}"
                new_refresh = f"agymcp_rt_{secrets.token_hex(32)}"
                conn.execute(
                    """
                    INSERT INTO oauth_tokens
                      (access_hash, refresh_hash, client_id, scope, resource, api_token_fp, created_at, access_expires_at, refresh_expires_at, rotated_at, family_id)
                    VALUES (?,?,?,?,?,?,?,?,?,0,?)
                    """,
                    (
                        _sha256_hex(new_access),
                        _sha256_hex(new_refresh),
                        row["client_id"],
                        row["scope"],
                        row["resource"],
                        self.api_token_fp,
                        now,
                        now + OAUTH_ACCESS_TTL_SEC,
                        now + OAUTH_REFRESH_TTL_SEC,
                        family_id,
                    ),
                )
                conn.execute(
                    "UPDATE oauth_tokens SET rotated_at=?, family_id=? WHERE refresh_hash=?",
                    (now, family_id, rh),
                )
                self._prune_tokens_locked(conn, now)
                conn.commit()
                return {
                    "access_token": new_access,
                    "token_type": "Bearer",
                    "expires_in": OAUTH_ACCESS_TTL_SEC,
                    "refresh_token": new_refresh,
                    "scope": row["scope"] or "mcp:tools",
                }
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def verify_access_token(self, token: str) -> bool:
        if not token or not token.startswith("agymcp_at_"):
            return False
        now = time.time()
        h = _sha256_hex(token)
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT access_expires_at, api_token_fp, rotated_at FROM oauth_tokens WHERE access_hash=?",
                (h,),
            ).fetchone()
            if not row:
                return False
            if float(row["rotated_at"] or 0.0) > 0.0:
                return False
            return float(row["access_expires_at"]) >= now and hmac.compare_digest(
                str(row["api_token_fp"]), self.api_token_fp
            )
        finally:
            conn.close()

    def _prune_tokens_locked(self, conn: sqlite3.Connection, now: float) -> None:
        cutoff = now - 86400.0
        conn.execute(
            "DELETE FROM oauth_tokens WHERE refresh_expires_at < ? OR api_token_fp != ? OR (rotated_at > 0 AND rotated_at < ?)",
            (now, self.api_token_fp, cutoff),
        )
        conn.execute(
            """
            DELETE FROM oauth_tokens
            WHERE access_hash NOT IN (
                SELECT access_hash FROM oauth_tokens ORDER BY (rotated_at = 0) DESC, created_at DESC LIMIT ?
            )
            """,
            (MAX_OAUTH_TOKENS,),
        )


class NotificationHub:
    """Bounded thread-safe SSE subscriber registry for GET /mcp."""

    def __init__(
        self,
        *,
        max_global: int = SSE_MAX_GLOBAL_STREAMS,
        max_per_session: int = SSE_MAX_SESSION_STREAMS,
    ) -> None:
        self.max_global = max(1, int(max_global))
        self.max_per_session = max(1, int(max_per_session))
        self._lock = threading.Lock()
        self._subscribers: List[Tuple[queue.Queue, str]] = []

    def subscribe(self, session_key: str) -> Optional[queue.Queue]:
        q: queue.Queue = queue.Queue(maxsize=32)
        with self._lock:
            if len(self._subscribers) >= self.max_global:
                return None
            sess_count = sum(1 for _, sk in self._subscribers if sk == session_key)
            if sess_count >= self.max_per_session:
                return None
            self._subscribers.append((q, session_key))
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            self._subscribers = [(sub_q, sk) for sub_q, sk in self._subscribers if sub_q is not q]

    def close_session(self, session_id: str) -> int:
        key = (session_id or "").strip()
        if not key:
            return 0
        accepted = {key, f"sid:{key}"}
        with self._lock:
            targets = [q for q, sk in self._subscribers if sk in accepted]
            target_ids = {id(q) for q in targets}
            self._subscribers = [(q, sk) for q, sk in self._subscribers if id(q) not in target_ids]
        for q in targets:
            self._enqueue_nowait(q, None)
        return len(targets)

    def close_all(self) -> int:
        with self._lock:
            targets = [q for q, _ in self._subscribers]
            self._subscribers.clear()
        for q in targets:
            self._enqueue_nowait(q, None)
        return len(targets)

    @staticmethod
    def _enqueue_nowait(q: queue.Queue, item: Optional[str]) -> None:
        try:
            q.put_nowait(item)
        except queue.Full:
            with contextlib.suppress(queue.Empty):
                q.get_nowait()
            with contextlib.suppress(queue.Full):
                q.put_nowait(item)


def _validate_command_args(args: Any) -> List[str]:
    if args is None:
        return []
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        raise GatewayHttpError(400, "args must be a list of strings")
    for a in args:
        if "\x00" in a or "\r" in a or "\n" in a:
            raise GatewayHttpError(400, "args must not contain NUL or newline characters")
    return list(args)


def _build_allowlisted_argv(
    workspace_root: Path,
    tool: str,
    args: List[str],
    *,
    read_only: bool = False,
) -> List[str]:
    t = (tool or "").strip().lower()
    if t not in _ALLOWED_TOOLS:
        raise GatewayHttpError(400, f"Tool not in allowlist: {tool}")
    joined_cmd = f"{t} {' '.join(args)}".strip()
    if is_pure_sleep_command(joined_cmd):
        raise GatewayHttpError(400, "Pure sleep commands are rejected")

    if read_only and t not in ("git", "rg"):
        raise GatewayHttpError(403, f"Read-only profile forbids executing {t}")

    if t == "pytest":
        if any(a == "-c" or a.startswith("-c=") for a in args):
            raise GatewayHttpError(403, "Custom pytest config override flag is blocked")
        return [sys.executable, "-m", "pytest", *args]

    if t == "python_check":
        if not args:
            raise GatewayHttpError(400, "python_check requires a module such as py_compile or unittest")
        clean = list(args)
        if clean[0] == "-m":
            clean = clean[1:]
        if not clean or clean[0] not in _ALLOWED_PY_MODULES:
            raise GatewayHttpError(
                403,
                f"python_check only allows modules {sorted(_ALLOWED_PY_MODULES)}; arbitrary code execution is blocked",
            )
        if is_pure_sleep_command(f"{sys.executable} -m {' '.join(clean)}"):
            raise GatewayHttpError(400, "Pure sleep commands are rejected")
        return [sys.executable, "-m", *clean]

    if t == "ruff":
        ruff_bin = shutil.which("ruff")
        return [ruff_bin, *args] if ruff_bin else [sys.executable, "-m", "ruff", *args]

    if t == "rg":
        for a in args:
            if a == "--pre" or a.startswith("--pre="):
                raise GatewayHttpError(403, "rg --pre is blocked")
        rg_bin = shutil.which("rg")
        if not rg_bin:
            raise GatewayHttpError(501, "ripgrep (rg) binary not installed")
        return [rg_bin, *args]

    if t == "git":
        if not args:
            raise GatewayHttpError(400, "git requires a subcommand")
        for a in args:
            low = a.lower()
            if a == "-c" or low.startswith("-c=") or any(low == f or low.startswith(f + "=") for f in _FORBIDDEN_GIT_FLAGS):
                raise GatewayHttpError(403, f"Forbidden git flag: {a}")
        sub = args[0].lower()
        if sub in _FORBIDDEN_GIT_SUBCOMMANDS:
            raise GatewayHttpError(403, f"Forbidden git subcommand: {sub}")
        if read_only and sub not in _READONLY_GIT_SUBCOMMANDS:
            raise GatewayHttpError(403, f"Read-only profile forbids git subcommand: {sub}")
        allowed_git = _READONLY_GIT_SUBCOMMANDS | frozenset({"add", "commit", "checkout", "switch", "restore", "merge"})
        if sub not in allowed_git:
            raise GatewayHttpError(403, f"Disallowed git subcommand: {sub}")
        git_bin = shutil.which("git") or "git"
        return [git_bin, *args]

    if t == "npm_test":
        npm_bin = shutil.which("npm")
        if not npm_bin:
            raise GatewayHttpError(501, "npm binary not installed")
        if args and args[0] in ("test", "run"):
            return [npm_bin, *args]
        return [npm_bin, "test", *args]

    raise GatewayHttpError(400, f"Unsupported tool: {tool}")


def _parse_verify_spec(
    workspace_root: Path,
    verify: Any,
    *,
    timeout_sec: int = 60,
    read_only: bool = False,
) -> Dict[str, Any]:
    timeout_clamped = max(1, min(120, int(timeout_sec or 60)))
    if isinstance(verify, dict):
        tool = str(verify.get("tool") or "").strip()
        args = _validate_command_args(verify.get("args"))
        cwd_raw = str(verify.get("cwd") or ".").strip() or "."
        cwd_resolved, cwd_rel = _resolve_jail_path(workspace_root, cwd_raw, must_exist=True, allow_root=True)
        if not cwd_resolved.is_dir():
            raise GatewayHttpError(400, f"verify cwd is not a directory: {cwd_raw}")
        argv = _build_allowlisted_argv(workspace_root, tool, args, read_only=read_only)
        return {
            "tool": tool,
            "argv": argv,
            "display": f"{tool} {' '.join(args)}".strip(),
            "cwd": cwd_resolved,
            "cwd_rel": cwd_rel,
            "timeout_sec": timeout_clamped,
        }

    if isinstance(verify, str):
        cmd = verify.strip()
        if not cmd or len(cmd) > MAX_VERIFY_CMD_CHARS or "\x00" in cmd:
            raise GatewayHttpError(400, "Invalid verify command string")
        if is_pure_sleep_command(cmd):
            raise GatewayHttpError(400, "verify command cannot be a pure sleep")
        if _SHELL_META_RE.search(cmd):
            raise GatewayHttpError(403, "Shell metacharacters are forbidden in verify command")
        try:
            tokens = shlex.split(cmd, posix=True)
        except ValueError as exc:
            raise GatewayHttpError(400, f"Malformed verify command: {exc}") from exc
        if not tokens:
            raise GatewayHttpError(400, "Empty verify command")
        head = Path(tokens[0]).name.lower()
        rest = tokens[1:]
        mapped: Optional[Tuple[str, List[str]]] = None
        if head in ("pytest", "pytest.exe"):
            mapped = ("pytest", rest)
        elif head in ("ruff", "ruff.exe"):
            mapped = ("ruff", rest)
        elif head in ("git", "git.exe"):
            mapped = ("git", rest)
        elif head in ("rg", "rg.exe"):
            mapped = ("rg", rest)
        elif head in ("npm", "npm.cmd") and rest:
            mapped = ("npm_test", rest)
        elif head in ("python", "python3", "py") and len(rest) >= 2 and rest[0] == "-m":
            mod = rest[1]
            if mod == "pytest":
                mapped = ("pytest", rest[2:])
            elif mod in _ALLOWED_PY_MODULES:
                mapped = ("python_check", [mod, *rest[2:]])
        if mapped is None:
            raise GatewayHttpError(
                403,
                f"verify command not in allowlist: {head}",
                hint="Use pytest, python -m py_compile|unittest, ruff, git, rg, npm test, or {tool, args}.",
            )
        tool, args = mapped
        argv = _build_allowlisted_argv(workspace_root, tool, args, read_only=read_only)
        return {
            "tool": tool,
            "argv": argv,
            "display": cmd,
            "cwd": workspace_root,
            "cwd_rel": ".",
            "timeout_sec": timeout_clamped,
        }

    raise GatewayHttpError(400, "verify must be a command string or {'tool': ..., 'args': [...]}")


def _kill_proc_tree(pid: int) -> None:
    if pid <= 0:
        return
    with contextlib.suppress(OSError, ProcessLookupError):
        os.killpg(pid, signal.SIGKILL)
    with contextlib.suppress(OSError, ProcessLookupError):
        os.kill(pid, signal.SIGKILL)


def _drain_stream_bounded(
    stream: Any,
    target: bytearray,
    lock: threading.Lock,
    max_bytes: int,
    state: Dict[str, bool],
) -> None:
    if stream is None:
        return
    read_fn = getattr(stream, "read1", stream.read)
    try:
        with contextlib.suppress(OSError, ValueError):
            while True:
                chunk = read_fn(4096)
                if not chunk:
                    break
                with lock:
                    if len(target) < max_bytes:
                        take = max_bytes - len(target)
                        target.extend(chunk[:take])
                        if len(chunk) > take:
                            state["overflow"] = True
                    else:
                        state["overflow"] = True
                    state["dirty"] = True
    finally:
        with contextlib.suppress(OSError):
            stream.close()


def _run_subprocess_bounded(
    argv: List[str],
    cwd: Path,
    timeout_sec: int,
    *,
    max_bytes: int = MAX_SYNC_BUF_BYTES,
) -> Tuple[int, str, str, bool, bool]:
    env = non_interactive_subprocess_env()
    proc = subprocess.Popen(
        argv,
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        start_new_session=True,
    )
    out_buf = bytearray()
    err_buf = bytearray()
    state = {"dirty": False, "overflow": False}
    lock = threading.Lock()

    t_out = threading.Thread(target=_drain_stream_bounded, args=(proc.stdout, out_buf, lock, max_bytes, state), daemon=True)
    t_err = threading.Thread(target=_drain_stream_bounded, args=(proc.stderr, err_buf, lock, max_bytes, state), daemon=True)
    t_out.start()
    t_err.start()

    timed_out = False
    try:
        rc = proc.wait(timeout=timeout_sec)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_proc_tree(proc.pid)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=2)
        rc = -1

    t_out.join(timeout=2.0)
    t_err.join(timeout=2.0)
    out_s = _redact(bytes(out_buf).decode("utf-8", errors="replace"))
    err_s = _redact(bytes(err_buf).decode("utf-8", errors="replace"))
    return rc, out_s, err_s, state["overflow"], timed_out


class JobManager:
    """SQLite WAL async job manager with threading.Event wakeup and bounded concurrency."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.Lock()
        self._sem = threading.Semaphore(MAX_CONCURRENT_JOBS)
        self._events: Dict[str, threading.Event] = {}
        self._running_pids: Set[str] = set()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        _ensure_secure_dir(self.db_path.parent)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _init_db(self) -> None:
        conn = self._connect()
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    tool TEXT NOT NULL,
                    args_json TEXT NOT NULL,
                    cwd TEXT NOT NULL,
                    status TEXT NOT NULL,
                    pid INTEGER DEFAULT 0,
                    exit_code INTEGER,
                    stdout TEXT DEFAULT '',
                    stderr TEXT DEFAULT '',
                    truncated INTEGER DEFAULT 0,
                    created_at REAL NOT NULL,
                    started_at REAL,
                    finished_at REAL,
                    timeout_sec INTEGER NOT NULL,
                    error TEXT DEFAULT ''
                )
                """
            )
            conn.execute(
                "UPDATE jobs SET status='failed', error='gateway restarted', finished_at=? WHERE status IN ('queued','running')",
                (time.time(),),
            )
            conn.commit()
        finally:
            conn.close()

    def active_count(self) -> int:
        conn = self._connect()
        try:
            row = conn.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('queued','running')").fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()

    def _get_event(self, job_id: str) -> threading.Event:
        with self._lock:
            ev = self._events.get(job_id)
            if ev is None:
                ev = threading.Event()
                self._events[job_id] = ev
            return ev

    def _signal(self, job_id: str) -> None:
        with self._lock:
            ev = self._events.get(job_id)
        if ev is not None:
            ev.set()

    def _exec(self, sql: str, params: Tuple[Any, ...] = (), *, fetchone: bool = False) -> Any:
        conn = self._connect()
        try:
            cur = conn.execute(sql, params)
            if fetchone:
                row = cur.fetchone()
                return dict(row) if row else None
            conn.commit()
            return None
        finally:
            conn.close()

    def submit(
        self,
        *,
        tool: str,
        args: List[str],
        argv: List[str],
        cwd_resolved: Path,
        cwd_rel: str,
        timeout_sec: int,
        wait_sec: float,
        compact: bool,
    ) -> Dict[str, Any]:
        with self._lock:
            active = self.active_count()
            if active >= MAX_QUEUED_JOBS:
                raise GatewayHttpError(429, f"Job queue limit reached ({MAX_QUEUED_JOBS})")
            job_id = f"job_{secrets.token_hex(8)}"
            ev = threading.Event()
            self._events[job_id] = ev
            self._running_pids.add(job_id)

        now = time.time()
        self._exec(
            """
            INSERT INTO jobs (job_id, tool, args_json, cwd, status, created_at, timeout_sec)
            VALUES (?, ?, ?, ?, 'queued', ?, ?)
            """,
            (job_id, tool, json.dumps(args, ensure_ascii=True), cwd_rel, now, timeout_sec),
        )
        t = threading.Thread(
            target=self._worker,
            args=(job_id, argv, cwd_resolved, timeout_sec),
            daemon=True,
        )
        t.start()
        if wait_sec > 0.0:
            ev.wait(timeout=min(25.0, float(wait_sec)))
        return self.status(job_id=job_id, wait_sec=0.0, stdout_offset=0, stderr_offset=0, compact=compact)

    def _worker(self, job_id: str, argv: List[str], cwd_resolved: Path, timeout_sec: int) -> None:
        if not self._sem.acquire(timeout=30.0):
            self._exec(
                "UPDATE jobs SET status='failed', error='concurrency queue timeout', finished_at=? WHERE job_id=?",
                (time.time(), job_id),
            )
            with self._lock:
                self._running_pids.discard(job_id)
            self._signal(job_id)
            return
        try:
            env = non_interactive_subprocess_env()
            proc = subprocess.Popen(
                argv,
                cwd=str(cwd_resolved),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                start_new_session=True,
            )
            self._exec(
                "UPDATE jobs SET status='running', pid=?, started_at=? WHERE job_id=?",
                (proc.pid, time.time(), job_id),
            )

            buf_lock = threading.Lock()
            out_buf = bytearray()
            err_buf = bytearray()
            state = {"dirty": False, "overflow": False}

            t_out = threading.Thread(target=_drain_stream_bounded, args=(proc.stdout, out_buf, buf_lock, MAX_JOB_BUF_BYTES, state), daemon=True)
            t_err = threading.Thread(target=_drain_stream_bounded, args=(proc.stderr, err_buf, buf_lock, MAX_JOB_BUF_BYTES, state), daemon=True)
            t_out.start()
            t_err.start()

            deadline = time.monotonic() + timeout_sec
            timed_out = False
            last_flush = 0.0
            while proc.poll() is None:
                now_m = time.monotonic()
                if now_m >= deadline:
                    timed_out = True
                    _kill_proc_tree(proc.pid)
                    break
                if now_m - last_flush >= 0.25:
                    with buf_lock:
                        dirty = state["dirty"]
                        if dirty:
                            snap_out = bytes(out_buf)
                            snap_err = bytes(err_buf)
                            ov = state["overflow"]
                            state["dirty"] = False
                    if dirty:
                        self._exec(
                            "UPDATE jobs SET stdout=?, stderr=?, truncated=? WHERE job_id=?",
                            (
                                _redact(snap_out.decode("utf-8", errors="replace")),
                                _redact(snap_err.decode("utf-8", errors="replace")),
                                int(ov),
                                job_id,
                            ),
                        )
                        last_flush = now_m
                time.sleep(0.05)

            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=3)
            t_out.join(timeout=2.0)
            t_err.join(timeout=2.0)

            with buf_lock:
                final_out = _redact(bytes(out_buf).decode("utf-8", errors="replace"))
                final_err = _redact(bytes(err_buf).decode("utf-8", errors="replace"))
                ov = state["overflow"]

            final_status = "timed_out" if timed_out else ("succeeded" if proc.returncode == 0 else "failed")
            err_msg = f"Timed out after {timeout_sec}s" if timed_out else ""
            self._exec(
                "UPDATE jobs SET status=?, exit_code=?, stdout=?, stderr=?, truncated=?, error=?, finished_at=? WHERE job_id=?",
                (final_status, proc.returncode, final_out, final_err, int(ov), err_msg, time.time(), job_id),
            )
        except Exception as exc:
            self._exec(
                "UPDATE jobs SET status='failed', error=?, finished_at=? WHERE job_id=?",
                (_redact(str(exc)), time.time(), job_id),
            )
        finally:
            with self._lock:
                self._running_pids.discard(job_id)
            self._signal(job_id)
            self._sem.release()

    def status(
        self,
        *,
        job_id: str,
        wait_sec: float = 0.0,
        stdout_offset: int = 0,
        stderr_offset: int = 0,
        compact: bool = False,
    ) -> Dict[str, Any]:
        row = self._exec("SELECT * FROM jobs WHERE job_id=?", (job_id,), fetchone=True)
        if not row:
            raise GatewayHttpError(404, f"Unknown job_id: {job_id}")
        if wait_sec > 0.0 and row["status"] in ("queued", "running"):
            ev = self._get_event(job_id)
            ev.wait(timeout=min(25.0, float(wait_sec)))
            row = self._exec("SELECT * FROM jobs WHERE job_id=?", (job_id,), fetchone=True) or row

        full_out = str(row.get("stdout") or "")
        full_err = str(row.get("stderr") or "")
        off_out = max(0, min(len(full_out), int(stdout_offset or 0)))
        off_err = max(0, min(len(full_err), int(stderr_offset or 0)))
        slice_out = _redact(full_out[off_out:])
        slice_err = _redact(full_err[off_err:])

        res: Dict[str, Any] = {
            "ok": row["status"] != "failed" and row["status"] != "timed_out",
            "job_id": job_id,
            "tool": row["tool"],
            "cwd": row["cwd"],
            "status": row["status"],
            "exit_code": row["exit_code"],
            "running": row["status"] in ("queued", "running"),
            "stdout_offset": off_out,
            "stderr_offset": off_err,
            "next_stdout_offset": len(full_out),
            "next_stderr_offset": len(full_err),
            "truncated": bool(row.get("truncated")),
            "error": _redact(str(row.get("error") or "")),
        }
        if row.get("started_at"):
            res["elapsed_sec"] = round((row["finished_at"] or time.time()) - float(row["started_at"]), 3)
        if compact and row["status"] not in ("queued", "running"):
            comp = compact_command_output(
                slice_out,
                slice_err,
                tool=str(row["tool"]),
                exit_code=int(row["exit_code"] if row["exit_code"] is not None else 1),
            )
            res["compacted"] = comp["compacted"]
            res["output"] = _redact(comp["summary"])
            res["stdout"] = slice_out
            res["stderr"] = slice_err
        else:
            res["compacted"] = False
            res["stdout"] = slice_out
            res["stderr"] = slice_err
        return res


def _python_outline(path: Path, text: str) -> List[Dict[str, Any]]:
    symbols: List[Dict[str, Any]] = []
    try:
        tree = ast.parse(text, filename=str(path))
    except SyntaxError:
        return symbols
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            symbols.append({"kind": "function", "name": node.name, "line": node.lineno})
        elif isinstance(node, ast.ClassDef):
            methods = [
                {"kind": "method", "name": child.name, "line": child.lineno}
                for child in node.body
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
            ]
            symbols.append({"kind": "class", "name": node.name, "line": node.lineno, "children": methods})
    return symbols


def _regex_outline(text: str) -> List[Dict[str, Any]]:
    pat = re.compile(r"^\s*(?:export\s+)?(?:async\s+)?(?:function|class|def|func|struct|impl|interface|type)\s+([A-Za-z_][A-Za-z0-9_]*)|^(#{1,4}\s+.+)$")
    out: List[Dict[str, Any]] = []
    for idx, line in enumerate(text.splitlines(), 1):
        m = pat.match(line)
        if m:
            name = (m.group(1) or m.group(2) or "").strip()
            out.append({"kind": "symbol", "name": _redact(name)[:120], "line": idx})
        if len(out) >= 200:
            break
    return out


def _iter_workspace_files(workspace_root: Path, sub_root: Path, *, max_files: int = 4000) -> List[Tuple[Path, str]]:
    found: List[Tuple[Path, str]] = []
    for dirpath, dirnames, filenames in os.walk(str(sub_root), followlinks=False):
        kept_dirs: List[str] = []
        for d in sorted(dirnames):
            full_d = Path(dirpath) / d
            if os.path.islink(full_d) or d in _DENIED_DIR_NAMES:
                continue
            try:
                rel_d = full_d.relative_to(workspace_root).as_posix()
            except ValueError:
                continue
            excl, _ = is_excluded_rel_path(rel_d + "/dummy")
            if excl:
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs
        for fn in sorted(filenames):
            full_f = Path(dirpath) / fn
            if os.path.islink(full_f):
                continue
            try:
                rel_f = full_f.relative_to(workspace_root).as_posix()
            except ValueError:
                continue
            if _is_sensitive_path(workspace_root, full_f):
                continue
            excl, _ = is_excluded_rel_path(rel_f)
            if excl:
                continue
            found.append((full_f, rel_f))
            if len(found) >= max_files:
                return found
    return found


def _build_tool_definitions(*, read_only: bool) -> List[Dict[str, Any]]:
    all_tools: List[Dict[str, Any]] = [
        {
            "name": "workspace_spec",
            "description": "Orient in one call: workspace tree, git status/worktrees, and active collab sessions.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "include": {"type": "array", "items": {"type": "string", "enum": ["tree", "git", "sessions"]}},
                    "tree_max_entries": {"type": "integer", "minimum": 1, "maximum": 500, "default": 60},
                },
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        },
        {
            "name": "files_search_batch",
            "description": "Run 1..8 search, glob, or outline queries concurrently across workspace files.",
            "inputSchema": {
                "type": "object",
                "required": ["queries"],
                "properties": {
                    "queries": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 8,
                        "items": {"type": "object"},
                    }
                },
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        },
        {
            "name": "files_read_batch",
            "description": "Read up to 10 bounded file slices (<= 2000 total lines) in one call.",
            "inputSchema": {
                "type": "object",
                "required": ["items"],
                "properties": {
                    "items": {"type": "array", "minItems": 1, "maxItems": 10, "items": {"type": "object"}},
                    "line_numbers": {"type": "boolean", "default": False},
                },
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        },
        {
            "name": "files_patch",
            "description": "Patch a file atomically with optional allowlisted verify and rollback_on_fail.",
            "inputSchema": {
                "type": "object",
                "required": ["path", "edits"],
                "properties": {
                    "path": {"type": "string"},
                    "edits": {"type": "array", "minItems": 1, "items": {"type": "object"}},
                    "verify": {"oneOf": [{"type": "string"}, {"type": "object"}]},
                    "verify_timeout_sec": {"type": "integer", "default": 60},
                    "rollback_on_fail": {"type": "boolean", "default": True},
                    "compact": {"type": "boolean", "default": True},
                },
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False},
        },
        {
            "name": "files_write",
            "description": "Atomically write a file (<= 2 MiB) inside the allowed worktree.",
            "inputSchema": {
                "type": "object",
                "required": ["path", "content"],
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                    "overwrite": {"type": "boolean", "default": False},
                },
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True},
        },
        {
            "name": "wt_manage",
            "description": "Manage isolated .worktrees/<task> directories via collab_sessions (create|list|diff|clean).",
            "inputSchema": {
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {"type": "string", "enum": ["list", "diff"] if read_only else ["create", "list", "diff", "clean"]},
                    "task": {"type": "string"},
                    "base_ref": {"type": "string", "default": "HEAD"},
                    "session_id": {"type": "string"},
                    "max_bytes": {"type": "integer", "default": 32768},
                    "force": {"type": "boolean", "default": False},
                },
            },
            "annotations": {"readOnlyHint": read_only, "destructiveHint": not read_only, "idempotentHint": False},
        },
        {
            "name": "session_sync",
            "description": "Synchronize agent session state and ACTIVE_SESSIONS.md (start|report|finish|list).",
            "inputSchema": {
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {"type": "string", "enum": ["list"] if read_only else ["start", "report", "finish", "list"]},
                    "session_id": {"type": "string"},
                    "objective": {"type": "string"},
                    "summary": {"type": "string"},
                    "next_steps": {"type": "string"},
                    "blockers": {"type": "string"},
                    "findings": {"type": "string"},
                    "project": {"type": "string"},
                    "branch": {"type": "string"},
                    "worktree": {"type": "string"},
                    "actor": {"type": "string"},
                    "status": {"type": "string", "default": "active"},
                },
            },
            "annotations": {"readOnlyHint": read_only, "destructiveHint": False, "idempotentHint": False},
        },
        {
            "name": "run_check",
            "description": "Run an allowlisted verification/search command (<= 30s) with bounded concurrency.",
            "inputSchema": {
                "type": "object",
                "required": ["tool"],
                "properties": {
                    "tool": {"type": "string", "enum": ["git", "rg"] if read_only else sorted(_ALLOWED_TOOLS)},
                    "args": {"type": "array", "items": {"type": "string"}},
                    "cwd": {"type": "string", "default": "."},
                    "timeout_sec": {"type": "integer", "minimum": 1, "maximum": 30, "default": 30},
                    "compact": {"type": "boolean", "default": True},
                },
            },
            "annotations": {"readOnlyHint": read_only, "destructiveHint": False, "idempotentHint": False},
        },
        {
            "name": "job_submit",
            "description": "Submit a long-running allowlisted check (<= 300s) with event-driven wait_sec (<= 25s).",
            "inputSchema": {
                "type": "object",
                "required": ["tool"],
                "properties": {
                    "tool": {"type": "string", "enum": ["git", "rg"] if read_only else sorted(_ALLOWED_TOOLS)},
                    "args": {"type": "array", "items": {"type": "string"}},
                    "cwd": {"type": "string", "default": "."},
                    "timeout_sec": {"type": "integer", "minimum": 1, "maximum": 300, "default": 120},
                    "wait_sec": {"type": "number", "minimum": 0, "maximum": 25, "default": 10},
                    "compact": {"type": "boolean", "default": True},
                },
            },
            "annotations": {"readOnlyHint": read_only, "destructiveHint": False, "idempotentHint": False},
        },
        {
            "name": "job_status",
            "description": "Long-poll a submitted job via threading.Event with incremental stdout/stderr cursors.",
            "inputSchema": {
                "type": "object",
                "required": ["job_id"],
                "properties": {
                    "job_id": {"type": "string"},
                    "wait_sec": {"type": "number", "minimum": 0, "maximum": 25, "default": 0},
                    "stdout_offset": {"type": "integer", "minimum": 0, "default": 0},
                    "stderr_offset": {"type": "integer", "minimum": 0, "default": 0},
                    "compact": {"type": "boolean", "default": False},
                },
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        },
    ]
    if read_only:
        return [t for t in all_tools if t["name"] not in ("files_patch", "files_write")]
    return all_tools


class GatewayRuntime:
    """Thread-safe runtime state, auth, PathJail, and 10 MCP tool implementations."""

    def __init__(
        self,
        workspace_root: Path,
        *,
        host: str = BIND_HOST,
        port: int = 0,
        profile: str = "standard",
        require_worktree: bool = True,
        state_dir: Optional[Path] = None,
        token: Optional[str] = None,
        progress_interval_s: float = 0.5,
        bridge_root: Optional[Path] = None,
        public_url: Optional[str] = None,
    ) -> None:
        if not _is_loopback_addr(host):
            raise ValueError(f"Gateway must bind strictly to loopback, got {host!r}")
        if profile not in ("standard", "readonly"):
            raise ValueError(f"Invalid profile: {profile!r}")
        self.public_url: Optional[str] = _validate_public_url(public_url)
        self.workspace_root = Path(workspace_root).expanduser().resolve()
        if not self.workspace_root.is_dir():
            raise ValueError(f"workspace_root is not an existing directory: {self.workspace_root}")
        self.host = host
        self.requested_port = int(port)
        self.profile = profile
        self.require_worktree = bool(require_worktree)
        self.progress_interval_s = max(0.02, float(progress_interval_s))
        self.bridge_root = resolve_bridge_root(bridge_root)
        self.state_dir = Path(state_dir).expanduser().resolve() if state_dir else (self.bridge_root / "00_STATE" / "collab_gateway")
        _ensure_secure_dir(self.state_dir)
        self.token = (token or secrets.token_hex(32)).strip()
        self.oauth = OAuthStore(self.state_dir / "oauth.db", self.token, refresh_grace_sec=0.0)
        self.jobs = JobManager(self.state_dir / "jobs.db")
        self.notify_hub = NotificationHub()
        self.sync_sem = threading.Semaphore(MAX_CONCURRENT_SYNC)
        self.shutdown_event = threading.Event()
        self._state_lock = threading.Lock()
        self._write_paused = False
        self._mcp_sessions: Dict[str, float] = {}
        self.bound_port = self.requested_port

    def is_read_only(self) -> bool:
        return self.profile == "readonly"

    def is_write_paused(self) -> bool:
        with self._state_lock:
            return self._write_paused

    def set_write_paused(self, paused: bool) -> bool:
        with self._state_lock:
            self._write_paused = bool(paused)
            return self._write_paused

    def register_mcp_session(self) -> str:
        sid = f"agymcp_ses_{secrets.token_hex(12)}"
        with self._state_lock:
            self._mcp_sessions[sid] = time.time()
        return sid

    def close_mcp_session(self, sid: str) -> int:
        if sid:
            with self._state_lock:
                self._mcp_sessions.pop(sid, None)
            return self.notify_hub.close_session(sid)
        return 0

    def active_session_count(self) -> int:
        with self._state_lock:
            return len(self._mcp_sessions)

    def authenticate_bearer(self, auth_header: str, *, master_only: bool = False) -> Tuple[bool, str]:
        raw = (auth_header or "").strip()
        if not raw:
            return False, "missing"
        parts = raw.split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return False, "invalid"
        tok = parts[1].strip()
        if not tok:
            return False, "invalid"
        if hmac.compare_digest(tok, self.token):
            return True, "master"
        if not master_only and self.oauth.verify_access_token(tok):
            return True, "oauth"
        return False, "invalid"

    def _is_mutating_call(self, name: str, arguments: Dict[str, Any]) -> bool:
        if name in ("files_patch", "files_write"):
            return True
        if name == "wt_manage":
            act = str(arguments.get("action") or "").strip().lower()
            return act in ("create", "clean")
        if name == "session_sync":
            act = str(arguments.get("action") or "").strip().lower()
            return act in ("start", "report", "finish")
        if name in ("run_check", "job_submit"):
            tool = str(arguments.get("tool") or "").strip().lower()
            if tool == "rg":
                return False
            if tool == "git":
                args = arguments.get("args") or []
                sub = str(args[0]).strip().lower() if isinstance(args, list) and args else ""
                return sub not in _READONLY_GIT_SUBCOMMANDS
            return True
        return False

    def _enforce_mutation_gates(self, name: str, arguments: Dict[str, Any]) -> None:
        if not self._is_mutating_call(name, arguments):
            return
        if self.is_read_only():
            raise GatewayHttpError(403, f"Read-only profile forbids mutating call: {name}")
        if self.is_write_paused():
            raise GatewayHttpError(423, "Writes are paused (423 Locked)")

    def build_instructions(self) -> str:
        ro_note = " READ-ONLY profile active." if self.is_read_only() else ""
        return (
            f"Loopback Remote MCP ({SUPPORTED_MCP_VERSIONS[0]}) for {self.workspace_root.name}.{ro_note} "
            "Orient via workspace_spec, batch lookups with files_search_batch (1..8) and files_read_batch (<=10 slices). "
            "Isolate concurrent edits inside .worktrees/<task>/ using wt_manage(action='create', task=...) and record progress in ACTIVE_SESSIONS.md via session_sync. "
            "Use files_patch(verify=..., rollback_on_fail=true) for edit+test atomicity; never invoke pure sleep commands, use job_submit/job_status wait_sec instead."
        )

    def _load_collab_module(self) -> Any:
        try:
            import collab_sessions  # type: ignore
            return collab_sessions
        except ImportError as exc:
            raise GatewayHttpError(501, f"collab_sessions module is not available: {exc}") from exc

    def call_tool(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        self._enforce_mutation_gates(name, arguments)
        if name == "workspace_spec":
            return self._tool_workspace_spec(arguments)
        if name == "files_search_batch":
            return self._tool_files_search_batch(arguments)
        if name == "files_read_batch":
            return self._tool_files_read_batch(arguments)
        if name == "files_patch":
            return self._tool_files_patch(arguments)
        if name == "files_write":
            return self._tool_files_write(arguments)
        if name == "wt_manage":
            return self._tool_wt_manage(arguments)
        if name == "session_sync":
            return self._tool_session_sync(arguments)
        if name == "run_check":
            return self._tool_run_check(arguments)
        if name == "job_submit":
            return self._tool_job_submit(arguments)
        if name == "job_status":
            return self._tool_job_status(arguments)
        raise GatewayHttpError(404, f"Unknown tool: {name}")

    def _tool_workspace_spec(self, args: Dict[str, Any]) -> Dict[str, Any]:
        raw_inc = args.get("include")
        if isinstance(raw_inc, list):
            include = {str(x).strip().lower() for x in raw_inc if str(x).strip()}
        elif isinstance(raw_inc, str) and raw_inc.strip():
            include = {x.strip().lower() for x in raw_inc.split(",") if x.strip()}
        else:
            include = {"tree", "git", "sessions"}
        max_entries = max(1, min(500, int(args.get("tree_max_entries") or MAX_TREE_ENTRIES)))
        out: Dict[str, Any] = {
            "ok": True,
            "workspace": self.workspace_root.name,
            "profile": self.profile,
            "require_worktree": self.require_worktree,
            "write_paused": self.is_write_paused(),
        }
        if "tree" in include:
            files = _iter_workspace_files(self.workspace_root, self.workspace_root, max_files=max_entries)
            out["tree"] = [rel for _, rel in files[:max_entries]]
        if "git" in include:
            is_repo = _is_git_repo(self.workspace_root)
            git_info: Dict[str, Any] = {"is_repo": is_repo}
            if is_repo:
                br = _run_git(self.workspace_root, ["rev-parse", "--abbrev-ref", "HEAD"])
                sha = _run_git(self.workspace_root, ["rev-parse", "--short", "HEAD"])
                st = _run_git(self.workspace_root, ["status", "--short"])
                git_info["branch"] = (br.stdout or "").strip() if br.returncode == 0 else ""
                git_info["head"] = (sha.stdout or "").strip() if sha.returncode == 0 else ""
                git_info["dirty"] = bool((st.stdout or "").strip()) if st.returncode == 0 else False
            out["git"] = git_info
        if "sessions" in include:
            sess_info: Dict[str, Any] = {"active": []}
            try:
                cs = self._load_collab_module()
                dbp = cs.default_db_path(self.bridge_root)
                sess_info["active"] = cs.session_list(dbp, status="active")
            except GatewayHttpError:
                active_md = self.workspace_root / "ACTIVE_SESSIONS.md"
                if active_md.is_file():
                    sess_info["active_md_preview"] = _redact(active_md.read_text(encoding="utf-8", errors="replace")[:2000])
            out["sessions"] = sess_info
        return out

    def _run_single_search_query(self, q: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(q, dict):
            return {"ok": False, "error": "query item must be an object"}
        qtype = str(q.get("type") or "search").strip().lower()
        raw_path = str(q.get("path") or ".").strip() or "."
        if qtype == "outline":
            resolved, rel = _resolve_jail_path(self.workspace_root, raw_path, must_exist=True, allow_root=False)
            if not resolved.is_file():
                return {"ok": False, "type": "outline", "path": rel, "error": "not a regular file"}
            raw = resolved.read_bytes()
            if is_binary_bytes(raw):
                return {"ok": False, "type": "outline", "path": rel, "error": "binary file"}
            text = raw.decode("utf-8", errors="replace")
            syms = _python_outline(resolved, text) if resolved.suffix.lower() == ".py" else _regex_outline(text)
            return {"ok": True, "type": "outline", "path": rel, "symbols": syms}

        sub_resolved, sub_rel = _resolve_jail_path(self.workspace_root, raw_path, must_exist=True, allow_root=True)
        files = [(sub_resolved, sub_rel)] if sub_resolved.is_file() else _iter_workspace_files(self.workspace_root, sub_resolved)

        if qtype == "glob":
            pattern = str(q.get("glob") or q.get("pattern") or "*").strip() or "*"
            max_res = max(1, min(200, int(q.get("max_results") or 100)))
            matches: List[str] = []
            for _, rel in files:
                if fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(Path(rel).name, pattern):
                    matches.append(rel)
                    if len(matches) >= max_res:
                        break
            return {"ok": True, "type": "glob", "pattern": pattern, "matches": matches}

        if qtype == "search":
            pattern = str(q.get("pattern") or "")
            if not pattern:
                return {"ok": False, "type": "search", "error": "pattern is required"}
            flags = 0 if q.get("case_sensitive", True) else re.IGNORECASE
            try:
                rx = re.compile(pattern, flags)
            except re.error:
                rx = re.compile(re.escape(pattern), flags)
            glob_pat = str(q.get("glob") or "").strip()
            max_res = max(1, min(200, int(q.get("max_results") or 50)))
            hits: List[Dict[str, Any]] = []
            for fpath, rel in files:
                if glob_pat and not (fnmatch.fnmatch(rel, glob_pat) or fnmatch.fnmatch(fpath.name, glob_pat)):
                    continue
                try:
                    raw = fpath.read_bytes()
                except OSError:
                    continue
                if len(raw) > MAX_READ_BATCH_TOTAL_LINES * 512 or is_binary_bytes(raw):
                    continue
                for lineno, line in enumerate(raw.decode("utf-8", errors="replace").splitlines(), 1):
                    if rx.search(line):
                        hits.append({"path": rel, "line": lineno, "text": _redact(line[:240])})
                        if len(hits) >= max_res:
                            return {"ok": True, "type": "search", "hits": hits, "truncated": True}
            return {"ok": True, "type": "search", "hits": hits, "truncated": False}

        return {"ok": False, "error": f"Unknown query type: {qtype}"}

    def _tool_files_search_batch(self, args: Dict[str, Any]) -> Dict[str, Any]:
        queries = args.get("queries")
        if not isinstance(queries, list) or not (1 <= len(queries) <= MAX_SEARCH_BATCH_ITEMS):
            raise GatewayHttpError(400, f"queries must contain 1..{MAX_SEARCH_BATCH_ITEMS} items")
        if len(queries) == 1:
            results = [self._run_single_search_query(queries[0])]
        else:
            with ThreadPoolExecutor(max_workers=min(MAX_SEARCH_BATCH_ITEMS, len(queries))) as pool:
                results = list(pool.map(self._run_single_search_query, queries))
        return {"ok": True, "results": results}

    def _tool_files_read_batch(self, args: Dict[str, Any]) -> Dict[str, Any]:
        items = args.get("items")
        if not isinstance(items, list) or not (1 <= len(items) <= MAX_READ_BATCH_ITEMS):
            raise GatewayHttpError(400, f"items must contain 1..{MAX_READ_BATCH_ITEMS} slices")
        line_numbers = bool(args.get("line_numbers", False))
        remaining_budget = MAX_READ_BATCH_TOTAL_LINES
        out_items: List[Dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                raise GatewayHttpError(400, "Each read item must be an object")
            raw_path = str(item.get("path") or "").strip()
            resolved, rel = _resolve_jail_path(self.workspace_root, raw_path, must_exist=True, allow_root=False)
            if not resolved.is_file():
                raise GatewayHttpError(400, f"Not a regular file: {rel}")
            raw = resolved.read_bytes()
            if is_binary_bytes(raw):
                raise GatewayHttpError(400, f"Binary file cannot be read as text: {rel}")
            lines = raw.decode("utf-8", errors="replace").splitlines()
            total = len(lines)
            start = max(1, int(item.get("start_line") or 1))
            default_end = start + min(199, max(0, remaining_budget - 1))
            req_end = int(item.get("end_line") or default_end)
            end = min(total, max(start - 1, req_end))
            if start > total:
                slice_lines: List[str] = []
                actual_end = start - 1
            else:
                max_allowed_end = min(end, start + remaining_budget - 1) if remaining_budget > 0 else start - 1
                slice_lines = lines[start - 1 : max_allowed_end]
                actual_end = start + len(slice_lines) - 1
            remaining_budget = max(0, remaining_budget - len(slice_lines))
            if line_numbers:
                rendered = "\n".join(f"{idx}: {ln}" for idx, ln in enumerate(slice_lines, start))
            else:
                rendered = "\n".join(slice_lines)
            out_items.append(
                {
                    "ok": True,
                    "path": rel,
                    "start_line": start,
                    "end_line": actual_end,
                    "total_lines": total,
                    "truncated": actual_end < end,
                    "content": _redact(rendered),
                }
            )
        return {"ok": True, "items": out_items, "remaining_line_budget": remaining_budget}

    def _tool_files_patch(self, args: Dict[str, Any]) -> Dict[str, Any]:
        raw_path = str(args.get("path") or "").strip()
        edits = args.get("edits")
        if not raw_path or not isinstance(edits, list) or not edits:
            raise GatewayHttpError(400, "files_patch requires non-empty path and edits list")
        resolved, rel = _resolve_jail_path(self.workspace_root, raw_path, must_exist=True, allow_root=False)
        _check_worktree_mutation_allowed(self.workspace_root, resolved, rel, require_worktree=self.require_worktree)
        if not resolved.is_file():
            raise GatewayHttpError(400, f"Target path is not a regular file: {rel}")

        verify = args.get("verify")
        verify_spec: Optional[Dict[str, Any]] = None
        if verify is not None and verify != "":
            verify_timeout = int(args.get("verify_timeout_sec") or 60)
            verify_spec = _parse_verify_spec(
                self.workspace_root,
                verify,
                timeout_sec=verify_timeout,
                read_only=self.is_read_only(),
            )

        st = resolved.stat()
        if st.st_size > MAX_FILE_PATCH_BYTES:
            raise GatewayHttpError(413, f"File exceeds {MAX_FILE_PATCH_BYTES} byte patch limit")
        orig_mode = st.st_mode & 0o777
        orig_bytes = resolved.read_bytes()
        text, native_eol, encoding, has_bom = _decode_file_preserving_meta(orig_bytes)

        for idx, ed in enumerate(edits):
            if not isinstance(ed, dict):
                raise GatewayHttpError(400, f"Edit at index {idx} must be an object")
            target = ed.get("target")
            replacement = ed.get("replacement")
            if not isinstance(target, str) or not isinstance(replacement, str) or not target:
                raise GatewayHttpError(400, f"Invalid target/replacement at edit index {idx}")
            norm_t = target.replace("\r\n", "\n")
            norm_r = replacement.replace("\r\n", "\n")
            cnt = text.count(norm_t)
            if cnt == 0:
                raise GatewayHttpError(409, f"target not found at index {idx} in {rel}", hint=_closest_patch_hint(text, norm_t))
            if cnt > 1 and not ed.get("replace_all", False):
                raise GatewayHttpError(409, f"target matched {cnt} times at index {idx} in {rel}", hint="Provide more context or replace_all=true.")
            text = text.replace(norm_t, norm_r) if ed.get("replace_all", False) else text.replace(norm_t, norm_r, 1)

        out_bytes = _encode_file_preserving_meta(text, native_eol, encoding, has_bom)
        if len(out_bytes) > MAX_FILE_PATCH_BYTES:
            raise GatewayHttpError(413, f"Patched output exceeds {MAX_FILE_PATCH_BYTES} byte limit")

        _atomic_write_bytes(resolved, out_bytes, mode=orig_mode)
        rollback_on_fail = bool(args.get("rollback_on_fail", True))
        compact = bool(args.get("compact", True))

        verify_res: Optional[Dict[str, Any]] = None
        if verify_spec is not None:
            t0 = time.monotonic()
            with self.sync_sem:
                rc, out_s, err_s, truncated, timed_out = _run_subprocess_bounded(
                    verify_spec["argv"],
                    verify_spec["cwd"],
                    verify_spec["timeout_sec"],
                )
            elapsed = round(time.monotonic() - t0, 3)
            ok_verify = (rc == 0) and not timed_out
            verify_res = {
                "ok": ok_verify,
                "command": _redact(verify_spec["display"]),
                "tool": verify_spec["tool"],
                "cwd": verify_spec["cwd_rel"],
                "exit_code": rc,
                "timed_out": timed_out,
                "elapsed_sec": elapsed,
            }
            if compact:
                comp = compact_command_output(out_s, err_s, tool=verify_spec["tool"], exit_code=rc)
                verify_res["compacted"] = comp["compacted"]
                verify_res["output"] = _redact(comp["summary"])
                verify_res["truncated"] = bool(truncated or comp["compacted"])
            else:
                verify_res["compacted"] = False
                verify_res["stdout"] = out_s
                verify_res["stderr"] = err_s
                verify_res["truncated"] = truncated

            if not ok_verify:
                rolled_back = False
                if rollback_on_fail:
                    _atomic_write_bytes(resolved, orig_bytes, mode=orig_mode)
                    rolled_back = True
                return {
                    "ok": False,
                    "path": rel,
                    "edits_applied": len(edits),
                    "rolled_back": rolled_back,
                    "verify": verify_res,
                    "error": "Inline verify failed" + (" (rolled back atomically)" if rolled_back else ""),
                }

        res: Dict[str, Any] = {
            "ok": True,
            "path": rel,
            "edits_applied": len(edits),
            "bytes": len(out_bytes),
            "eol": "crlf" if native_eol == "\r\n" else "lf",
            "encoding": encoding,
            "bom": has_bom,
            "rolled_back": False,
        }
        if verify_res is not None:
            res["verify"] = verify_res
        return res

    def _tool_files_write(self, args: Dict[str, Any]) -> Dict[str, Any]:
        raw_path = str(args.get("path") or "").strip()
        content = args.get("content")
        overwrite = bool(args.get("overwrite", False))
        if not raw_path or not isinstance(content, str):
            raise GatewayHttpError(400, "files_write requires path and string content")
        raw_bytes = content.encode("utf-8")
        if len(raw_bytes) > MAX_FILE_WRITE_BYTES:
            raise GatewayHttpError(413, f"Content exceeds {MAX_FILE_WRITE_BYTES} byte write limit")
        resolved, rel = _resolve_jail_path(self.workspace_root, raw_path, must_exist=False, allow_root=False)
        _check_worktree_mutation_allowed(self.workspace_root, resolved, rel, require_worktree=self.require_worktree)
        if resolved.exists():
            if not resolved.is_file():
                raise GatewayHttpError(400, f"Target exists and is not a regular file: {rel}")
            if not overwrite:
                raise GatewayHttpError(409, f"File already exists and overwrite=false: {rel}")
        resolved.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_bytes(resolved, raw_bytes)
        return {"ok": True, "path": rel, "bytes": len(raw_bytes)}

    def _tool_wt_manage(self, args: Dict[str, Any]) -> Dict[str, Any]:
        action = str(args.get("action") or "").strip().lower()
        task_name = str(args.get("task") or args.get("task_name") or "").strip()
        cs = self._load_collab_module()
        try:
            if action == "list":
                items = cs.wt_list(self.workspace_root)
                return {"ok": True, "worktrees": json.loads(_redact(json.dumps(items, ensure_ascii=True)))}
            if not task_name:
                raise GatewayHttpError(400, f"task is required for wt_manage action={action}")
            if action == "create":
                base_ref = str(args.get("base_ref") or "HEAD").strip() or "HEAD"
                sid = args.get("session_id")
                dbp = cs.default_db_path(self.bridge_root)
                res = cs.wt_create(
                    self.workspace_root,
                    task_name,
                    base_ref=base_ref,
                    session_id=sid,
                    db_path=dbp,
                    actor="remote-mcp",
                )
                return json.loads(_redact(json.dumps({"ok": True, **res}, ensure_ascii=True)))
            if action == "diff":
                max_b = max(256, min(262144, int(args.get("max_bytes") or 32768)))
                res = cs.wt_diff(self.workspace_root, task_name, max_bytes=max_b)
                return json.loads(_redact(json.dumps({"ok": True, **res}, ensure_ascii=True)))
            if action == "clean":
                force = bool(args.get("force", False))
                res = cs.wt_clean(self.workspace_root, task_name, force=force)
                return json.loads(_redact(json.dumps({"ok": True, **res}, ensure_ascii=True)))
            raise GatewayHttpError(400, f"Invalid wt_manage action: {action}")
        except GatewayHttpError:
            raise
        except Exception as exc:
            raise GatewayHttpError(400, _redact(str(exc))) from exc

    def _tool_session_sync(self, args: Dict[str, Any]) -> Dict[str, Any]:
        action = str(args.get("action") or "").strip().lower()
        cs = self._load_collab_module()
        dbp = cs.default_db_path(self.bridge_root)
        actor = str(args.get("actor") or "remote-mcp").strip() or "remote-mcp"
        try:
            if action == "list":
                status = str(args.get("status") or "active").strip() or "active"
                rows = cs.session_list(dbp, status=status)
                return {"ok": True, "sessions": json.loads(_redact(json.dumps(rows, ensure_ascii=True)))}
            if action == "start":
                objective = str(args.get("objective") or "").strip()
                if not objective:
                    raise GatewayHttpError(400, "objective is required for session_sync action='start'")
                res = cs.session_start(
                    dbp,
                    self.workspace_root,
                    objective=objective,
                    project=str(args.get("project") or "."),
                    branch=str(args.get("branch") or ""),
                    worktree=str(args.get("worktree") or ""),
                    actor=actor,
                    session_id=args.get("session_id"),
                )
                return json.loads(_redact(json.dumps({"ok": True, **res}, ensure_ascii=True)))
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                raise GatewayHttpError(400, f"session_id is required for session_sync action={action}")
            if action == "report":
                summary = str(args.get("summary") or "").strip()
                if not summary:
                    raise GatewayHttpError(400, "summary is required for session_sync action='report'")
                res = cs.session_report(
                    dbp,
                    self.workspace_root,
                    sid,
                    summary,
                    next_steps=str(args.get("next_steps") or ""),
                    blockers=str(args.get("blockers") or ""),
                    findings=str(args.get("findings") or ""),
                    actor=actor,
                )
                return json.loads(_redact(json.dumps({"ok": True, **res}, ensure_ascii=True)))
            if action == "finish":
                res = cs.session_finish(
                    dbp,
                    self.workspace_root,
                    sid,
                    summary=str(args.get("summary") or ""),
                    actor=actor,
                )
                return json.loads(_redact(json.dumps({"ok": True, **res}, ensure_ascii=True)))
            raise GatewayHttpError(400, f"Invalid session_sync action: {action}")
        except GatewayHttpError:
            raise
        except Exception as exc:
            raise GatewayHttpError(400, _redact(str(exc))) from exc

    def _tool_run_check(self, args: Dict[str, Any]) -> Dict[str, Any]:
        tool = str(args.get("tool") or "").strip()
        cmd_args = _validate_command_args(args.get("args"))
        cwd_raw = str(args.get("cwd") or ".").strip() or "."
        cwd_resolved, cwd_rel = _resolve_jail_path(self.workspace_root, cwd_raw, must_exist=True, allow_root=True)
        if not cwd_resolved.is_dir():
            raise GatewayHttpError(400, f"cwd is not a directory: {cwd_raw}")
        timeout_sec = max(1, min(30, int(args.get("timeout_sec") or 30)))
        compact = bool(args.get("compact", True))
        argv = _build_allowlisted_argv(self.workspace_root, tool, cmd_args, read_only=self.is_read_only())

        t0 = time.monotonic()
        with self.sync_sem:
            rc, out_s, err_s, truncated, timed_out = _run_subprocess_bounded(argv, cwd_resolved, timeout_sec)
        elapsed = round(time.monotonic() - t0, 3)
        res: Dict[str, Any] = {
            "ok": (rc == 0) and not timed_out,
            "tool": tool,
            "cwd": cwd_rel,
            "exit_code": rc,
            "timed_out": timed_out,
            "elapsed_sec": elapsed,
        }
        if compact:
            comp = compact_command_output(out_s, err_s, tool=tool, exit_code=rc)
            res["compacted"] = comp["compacted"]
            res["output"] = _redact(comp["summary"])
            res["truncated"] = bool(truncated or comp["compacted"])
        else:
            res["compacted"] = False
            res["stdout"] = out_s
            res["stderr"] = err_s
            res["truncated"] = truncated
        return res

    def _tool_job_submit(self, args: Dict[str, Any]) -> Dict[str, Any]:
        tool = str(args.get("tool") or "").strip()
        cmd_args = _validate_command_args(args.get("args"))
        cwd_raw = str(args.get("cwd") or ".").strip() or "."
        cwd_resolved, cwd_rel = _resolve_jail_path(self.workspace_root, cwd_raw, must_exist=True, allow_root=True)
        if not cwd_resolved.is_dir():
            raise GatewayHttpError(400, f"cwd is not a directory: {cwd_raw}")
        timeout_sec = max(1, min(300, int(args.get("timeout_sec") or 120)))
        wait_sec = max(0.0, min(25.0, float(args.get("wait_sec") if args.get("wait_sec") is not None else 10.0)))
        compact = bool(args.get("compact", True))
        argv = _build_allowlisted_argv(self.workspace_root, tool, cmd_args, read_only=self.is_read_only())
        return self.jobs.submit(
            tool=tool,
            args=cmd_args,
            argv=argv,
            cwd_resolved=cwd_resolved,
            cwd_rel=cwd_rel,
            timeout_sec=timeout_sec,
            wait_sec=wait_sec,
            compact=compact,
        )

    def _tool_job_status(self, args: Dict[str, Any]) -> Dict[str, Any]:
        job_id = str(args.get("job_id") or "").strip()
        if not job_id:
            raise GatewayHttpError(400, "job_id is required")
        wait_sec = max(0.0, min(25.0, float(args.get("wait_sec") or 0.0)))
        stdout_offset = max(0, int(args.get("stdout_offset") or 0))
        stderr_offset = max(0, int(args.get("stderr_offset") or 0))
        compact = bool(args.get("compact", False))
        return self.jobs.status(
            job_id=job_id,
            wait_sec=wait_sec,
            stdout_offset=stdout_offset,
            stderr_offset=stderr_offset,
            compact=compact,
        )


def _render_authorize_html(
    *,
    client_name: str,
    redirect_host: str,
    workspace_name: str,
    hidden_fields: Dict[str, str],
    error_msg: str = "",
) -> str:
    hidden_html = "\n".join(
        f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(v)}">'
        for k, v in hidden_fields.items()
    )
    err_html = f'<p class="err">{html.escape(error_msg)}</p>' if error_msg else ""
    return (
        "<!doctype html><html><head><meta charset='utf-8'><title>Authorize Remote MCP</title></head>"
        "<body><h2>Authorize Remote MCP Client</h2>"
        f"<p>Client: <b>{html.escape(client_name)}</b> | Redirect: <b>{html.escape(redirect_host)}</b> | Workspace: <b>{html.escape(workspace_name)}</b></p>"
        f"{err_html}"
        "<form method='post' action='/oauth/authorize'>"
        f"{hidden_html}"
        "<label>Pairing Code (XXXX-XXXX) or Master Token: <input type='password' name='pairing_code' required></label>"
        "<button type='submit'>Approve</button>"
        "<button type='submit' name='deny' value='1'>Deny</button>"
        "</form></body></html>"
    )


class _GatewayHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: Tuple[str, int], handler_cls: Any, runtime: GatewayRuntime) -> None:
        self.runtime = runtime
        super().__init__(server_address, handler_cls)


class _GatewayRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _GatewayHTTPServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    @property
    def runtime(self) -> GatewayRuntime:
        return self.server.runtime

    def _base_url(self) -> str:
        if self.runtime.public_url:
            return self.runtime.public_url
        xfh = self.headers.get("X-Forwarded-Host")
        host_hdr = self.headers.get("Host") or ""
        xfp = (self.headers.get("X-Forwarded-Proto") or "").split(",", 1)[0].strip().lower()
        has_proxy_signal = bool(
            xfp in ("http", "https")
            or (self.headers.get("CF-Connecting-IP") or "").strip()
            or (self.headers.get("Forwarded") or "").strip()
        )
        if xfh is not None:
            safe_host = _extract_safe_proxy_host(xfh)
            if safe_host:
                return f"{_resolve_proxy_scheme(self.headers)}://{safe_host}"
        elif has_proxy_signal and host_hdr.strip() and not _host_header_is_loopback(host_hdr):
            safe_host = _extract_safe_proxy_host(host_hdr)
            if safe_host:
                return f"{_resolve_proxy_scheme(self.headers)}://{safe_host}"
        return f"http://{self.runtime.host}:{self.runtime.bound_port}"

    def _read_bounded_body(self, max_bytes: int = MAX_BODY_BYTES) -> bytes:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            return b""
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise GatewayHttpError(400, "Invalid Content-Length") from exc
        if length < 0 or length > max_bytes:
            raise GatewayHttpError(413, f"Request body exceeds {max_bytes} bytes")
        if length == 0:
            return b""
        data = self.rfile.read(length)
        if len(data) != length:
            raise GatewayHttpError(400, "Incomplete request body")
        return data

    def _send_bytes(
        self,
        status: int,
        content_type: str,
        body: bytes,
        *,
        headers: Optional[Dict[str, str]] = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, Accept, Mcp-Session-Id, MCP-Protocol-Version")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, HEAD, DELETE, OPTIONS")
        if headers:
            for k, v in headers.items():
                self.send_header(k, v)
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)
        self.wfile.flush()

    def _send_json(
        self,
        status: int,
        payload: Any,
        *,
        headers: Optional[Dict[str, str]] = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        self._send_bytes(status, "application/json", body, headers=headers)

    def _send_html(self, status: int, body_str: str, *, headers: Optional[Dict[str, str]] = None) -> None:
        self._send_bytes(status, "text/html; charset=utf-8", body_str.encode("utf-8"), headers=headers)

    def _send_redirect(self, location: str) -> None:
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.flush()

    def _send_mcp_401(self) -> None:
        hdrs = {
            "WWW-Authenticate": (
                f'Bearer realm="agy-gemini-bridge", '
                f'resource_metadata="{self._base_url()}/.well-known/oauth-protected-resource"'
            )
        }
        self._send_json(401, {"ok": False, "error": "Unauthorized"}, headers=hdrs)

    def _require_loopback_local(self) -> bool:
        peer_ip = self.client_address[0] if self.client_address else ""
        if not _is_loopback_addr(peer_ip) or _has_proxy_headers(self.headers):
            self._send_json(404, {"ok": False, "error": "Not found"})
            return False
        ok, _ = self.runtime.authenticate_bearer(self.headers.get("Authorization", ""), master_only=True)
        if not ok:
            self._send_json(401, {"ok": False, "error": "Master bearer token required"})
            return False
        return True

    def do_OPTIONS(self) -> None:
        self._send_bytes(204, "text/plain", b"")

    def _handle_health(self) -> None:
        auth_hdr = self.headers.get("Authorization", "")
        ok, mode = self.runtime.authenticate_bearer(auth_hdr)
        if mode == "invalid":
            self._send_json(401, {"ok": False, "error": "Invalid bearer token"})
            return
        self._send_json(
            200,
            {
                "ok": True,
                "authenticated": ok,
                "profile": self.runtime.profile,
                "write_paused": self.runtime.is_write_paused(),
                "require_worktree": self.runtime.require_worktree,
                "active_mcp_sessions": self.runtime.active_session_count(),
                "active_jobs": self.runtime.jobs.active_count(),
            },
        )

    def _handle_oauth_protected_resource(self) -> None:
        base = self._base_url()
        self._send_json(
            200,
            {
                "resource": f"{base}/mcp",
                "authorization_servers": [base],
                "bearer_methods_supported": ["header"],
                "scopes_supported": ["mcp:tools"],
            },
        )

    def _handle_oauth_authorization_server(self) -> None:
        base = self._base_url()
        self._send_json(
            200,
            {
                "issuer": base,
                "authorization_endpoint": f"{base}/oauth/authorize",
                "token_endpoint": f"{base}/oauth/token",
                "registration_endpoint": f"{base}/oauth/register",
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": ["none"],
                "scopes_supported": ["mcp:tools"],
            },
        )

    def do_HEAD(self) -> None:
        path = urlparse(self.path).path
        if path == "/health":
            self._handle_health()
            return
        if path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"):
            self._handle_oauth_protected_resource()
            return
        if path in (
            "/.well-known/oauth-authorization-server",
            "/.well-known/oauth-authorization-server/mcp",
            "/.well-known/openid-configuration",
        ):
            self._handle_oauth_authorization_server()
            return
        if path == "/oauth/authorize":
            self._send_bytes(200, "text/html; charset=utf-8", b"")
            return
        if path == "/mcp":
            ok, _ = self.runtime.authenticate_bearer(self.headers.get("Authorization", ""))
            if not ok:
                self._send_mcp_401()
                return
            self._send_bytes(200, "text/plain", b"", headers={"MCP-Protocol-Version": SUPPORTED_MCP_VERSIONS[0]})
            return
        self._send_bytes(404, "text/plain", b"")

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/health":
            self._handle_health()
            return

        if path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"):
            self._handle_oauth_protected_resource()
            return

        if path in (
            "/.well-known/oauth-authorization-server",
            "/.well-known/oauth-authorization-server/mcp",
            "/.well-known/openid-configuration",
        ):
            self._handle_oauth_authorization_server()
            return

        if path == "/oauth/authorize":
            qp = {k: (v[0] if v else "") for k, v in parse_qs(parsed.query, keep_blank_values=True).items()}
            client, err = self._validate_authorize_params(qp)
            if err or client is None:
                self._send_json(400, {"error": "invalid_request", "error_description": err})
                return
            csrf = self.runtime.oauth.create_csrf(client["client_id"], qp["redirect_uri"], qp["code_challenge"])
            hidden = {
                "csrf": csrf,
                "response_type": "code",
                "client_id": client["client_id"],
                "redirect_uri": qp["redirect_uri"],
                "code_challenge": qp["code_challenge"],
                "code_challenge_method": "S256",
                "state": qp.get("state", ""),
                "scope": qp.get("scope", "mcp:tools") or "mcp:tools",
                "resource": qp.get("resource", ""),
            }
            rhost = urlparse(qp["redirect_uri"]).netloc or qp["redirect_uri"]
            page = _render_authorize_html(
                client_name=client["client_name"],
                redirect_host=rhost,
                workspace_name=self.runtime.workspace_root.name,
                hidden_fields=hidden,
            )
            self._send_html(200, page)
            return

        if path == "/mcp":
            self._handle_mcp_get()
            return

        self._send_json(404, {"ok": False, "error": "Not found"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            if path == "/_local/pair":
                if not self._require_loopback_local():
                    return
                res = self.runtime.oauth.create_pairing_code()
                self._send_json(200, {"ok": True, **res})
                return

            if path == "/_local/pause-writes":
                if not self._require_loopback_local():
                    return
                raw = self._read_bounded_body(MAX_FORM_BYTES)
                body = json.loads(raw.decode("utf-8")) if raw.strip() else {}
                if not isinstance(body, dict) or "paused" not in body or not isinstance(body["paused"], bool):
                    self._send_json(400, {"ok": False, "error": "Body must be JSON object with boolean 'paused'"})
                    return
                paused = self.runtime.set_write_paused(body["paused"])
                self._send_json(200, {"ok": True, "write_paused": paused})
                return

            if path == "/oauth/register":
                self._handle_oauth_register()
                return

            if path == "/oauth/authorize":
                self._handle_oauth_authorize_post()
                return

            if path == "/oauth/token":
                self._handle_oauth_token()
                return

            if path == "/mcp":
                self._handle_mcp_post()
                return

            self._send_json(404, {"ok": False, "error": "Not found"})
        except GatewayHttpError as exc:
            payload: Dict[str, Any] = {"ok": False, "error": exc.error_code, "error_description": str(exc)}
            if exc.hint:
                payload["hint"] = exc.hint
            self._send_json(exc.status, payload)
        except json.JSONDecodeError as exc:
            self._send_json(400, {"ok": False, "error": "invalid_json", "error_description": str(exc)})

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path != "/mcp":
            self._send_json(404, {"ok": False, "error": "Not found"})
            return
        ok, _ = self.runtime.authenticate_bearer(self.headers.get("Authorization", ""))
        if not ok:
            self._send_mcp_401()
            return
        raw_sid = (self.headers.get("Mcp-Session-Id") or "").strip()
        sid = raw_sid if _SAFE_SESSION_ID_RE.match(raw_sid) else ""
        closed = self.runtime.close_mcp_session(sid)
        self._send_json(200, {"ok": True, "closed_streams": closed})

    def _validate_authorize_params(self, params: Dict[str, str]) -> Tuple[Optional[Dict[str, Any]], str]:
        if params.get("response_type", "") != "code":
            return None, "Only response_type=code is supported"
        cid = params.get("client_id", "")
        ruri = params.get("redirect_uri", "")
        cc = params.get("code_challenge", "")
        ccm = params.get("code_challenge_method", "")
        client = self.runtime.oauth.get_client(cid)
        if not client:
            return None, "Unknown client_id"
        if ruri not in client["redirect_uris"]:
            return None, "redirect_uri does not match registered client"
        if ccm != "S256" or not (43 <= len(cc) <= 128):
            return None, "PKCE S256 code_challenge is mandatory"
        return client, ""

    def _parse_form_or_json(self) -> Dict[str, str]:
        raw = self._read_bounded_body(MAX_FORM_BYTES)
        ct = (self.headers.get("Content-Type") or "").lower()
        if "application/json" in ct:
            obj = json.loads(raw.decode("utf-8")) if raw.strip() else {}
            if not isinstance(obj, dict):
                raise GatewayHttpError(400, "JSON object required")
            return {str(k): str(v) for k, v in obj.items() if v is not None}
        parsed = parse_qs(raw.decode("utf-8", errors="replace"), keep_blank_values=True)
        return {k: (v[0] if v else "") for k, v in parsed.items()}

    def _handle_oauth_register(self) -> None:
        peer_ip = self.client_address[0] if self.client_address else "127.0.0.1"
        if not self.runtime.oauth.allow_dcr(peer_ip):
            self._send_json(429, {"error": "invalid_request", "error_description": "Too many client registrations"})
            return
        raw = self._read_bounded_body(MAX_FORM_BYTES)
        body = json.loads(raw.decode("utf-8"))
        if not isinstance(body, dict):
            self._send_json(400, {"error": "invalid_client_metadata", "error_description": "JSON object required"})
            return
        uris = body.get("redirect_uris")
        if not isinstance(uris, list) or not uris or len(uris) > 10:
            self._send_json(400, {"error": "invalid_redirect_uri", "error_description": "redirect_uris must be 1..10 items"})
            return
        clean_uris: List[str] = []
        for u in uris:
            if not _validate_redirect_uri(u):
                self._send_json(400, {"error": "invalid_redirect_uri", "error_description": f"Disallowed redirect_uri: {str(u)[:80]}"})
                return
            clean_uris.append(u.strip())
        cname = str(body.get("client_name") or "Remote MCP Client").strip() or "Remote MCP Client"
        reg = self.runtime.oauth.register_client(cname, clean_uris)
        self._send_json(201, reg)

    def _handle_oauth_authorize_post(self) -> None:
        form = self._parse_form_or_json()
        client, err = self._validate_authorize_params(form)
        if err or client is None:
            self._send_json(400, {"error": "invalid_request", "error_description": err})
            return

        redirect_uri = form["redirect_uri"]
        state = form.get("state", "")
        if "csrf" in form:
            csrf_ok = self.runtime.oauth.consume_csrf(
                form.get("csrf", ""),
                client["client_id"],
                redirect_uri,
                form["code_challenge"],
            )
            if not csrf_ok:
                self._send_json(400, {"error": "invalid_request", "error_description": "Invalid or expired CSRF token"})
                return
        else:
            origin = (self.headers.get("Origin") or "").strip()
            if origin:
                ohost = (urlparse(origin).hostname or "").lower()
                pub_host = (urlparse(self.runtime.public_url).hostname or "").lower() if self.runtime.public_url else ""
                if ohost not in LOOPBACK_HOSTS and (not pub_host or ohost != pub_host):
                    self._send_json(400, {"error": "invalid_request", "error_description": "Cross-origin authorize missing CSRF"})
                    return

        sep = "&" if "?" in redirect_uri else "?"
        if form.get("deny") == "1" or form.get("decision") == "deny":
            q = urlencode({k: v for k, v in (("error", "access_denied"), ("state", state)) if v})
            self._send_redirect(f"{redirect_uri}{sep}{q}")
            return

        submitted = (form.get("pairing_code") or form.get("gateway_token") or form.get("token") or "").strip()
        auth_ok = False
        if submitted and hmac.compare_digest(submitted, self.runtime.token):
            auth_ok = True
        elif submitted and self.runtime.oauth.consume_pairing_code(submitted):
            auth_ok = True
        if not auth_ok:
            self._send_json(401, {"error": "access_denied", "error_description": "Invalid pairing_code or master token"})
            return

        code = self.runtime.oauth.create_code(
            client_id=client["client_id"],
            redirect_uri=redirect_uri,
            code_challenge=form["code_challenge"],
            resource=form.get("resource", ""),
            scope=form.get("scope", "mcp:tools") or "mcp:tools",
        )
        q = urlencode({k: v for k, v in (("code", code), ("state", state)) if v})
        self._send_redirect(f"{redirect_uri}{sep}{q}")

    def _handle_oauth_token(self) -> None:
        params = self._parse_form_or_json()
        grant_type = params.get("grant_type", "")
        cid = params.get("client_id", "")
        if grant_type == "authorization_code":
            tok = self.runtime.oauth.exchange_code(
                code=params.get("code", ""),
                client_id=cid,
                redirect_uri=params.get("redirect_uri", ""),
                code_verifier=params.get("code_verifier", ""),
            )
            if not tok:
                self._send_json(400, {"error": "invalid_grant", "error_description": "Invalid or expired code / PKCE verifier"})
                return
            self._send_json(200, tok)
            return
        if grant_type == "refresh_token":
            tok = self.runtime.oauth.refresh(refresh_token=params.get("refresh_token", ""), client_id=cid)
            if not tok:
                self._send_json(400, {"error": "invalid_grant", "error_description": "Invalid or revoked refresh_token"})
                return
            self._send_json(200, tok)
            return
        self._send_json(400, {"error": "unsupported_grant_type", "error_description": f"Unsupported grant_type: {grant_type}"})

    def _dispatch_jsonrpc_message(self, msg: Any) -> Tuple[Optional[Dict[str, Any]], Optional[str], Optional[str]]:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            req_id = msg.get("id") if isinstance(msg, dict) else None
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32600, "message": "Invalid JSON-RPC 2.0 request"}}, None, None

        method = msg["method"]
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        has_id = "id" in msg
        req_id = msg.get("id")

        if method == "notifications/initialized" or method.startswith("notifications/"):
            return None, None, None
        if method == "ping":
            return ({"jsonrpc": "2.0", "id": req_id, "result": {}} if has_id else None), None, None
        if method == "initialize":
            req_ver = str(params.get("protocolVersion") or "").strip()
            neg_ver = req_ver if req_ver in SUPPORTED_MCP_VERSIONS else SUPPORTED_MCP_VERSIONS[0]
            sid = self.runtime.register_mcp_session()
            result = {
                "protocolVersion": neg_ver,
                "capabilities": {"tools": {"listChanged": True}},
                "serverInfo": {"name": MCP_SERVER_NAME, "version": GATEWAY_VERSION},
                "instructions": self.runtime.build_instructions(),
            }
            return ({"jsonrpc": "2.0", "id": req_id, "result": result} if has_id else None), sid, neg_ver
        if method == "tools/list":
            tools = _build_tool_definitions(read_only=self.runtime.is_read_only())
            return ({"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}} if has_id else None), None, None
        if method == "tools/call":
            tname = str(params.get("name") or "").strip()
            targs = params.get("arguments")
            if targs is None:
                targs = {}
            if not tname or not isinstance(targs, dict):
                err = {"code": -32602, "message": "tools/call requires string 'name' and object 'arguments'"}
                return ({"jsonrpc": "2.0", "id": req_id, "error": err} if has_id else None), None, None
            try:
                self.runtime._enforce_mutation_gates(tname, targs)
            except GatewayHttpError:
                raise
            try:
                data = self.runtime.call_tool(tname, targs)
                is_err = not bool(data.get("ok", True))
                res_obj: Dict[str, Any] = {
                    "content": [{"type": "text", "text": _compact_json(data)}],
                    "isError": is_err,
                }
                if not is_err:
                    res_obj["structuredContent"] = data
                return ({"jsonrpc": "2.0", "id": req_id, "result": res_obj} if has_id else None), None, None
            except GatewayHttpError as exc:
                err_payload: Dict[str, Any] = {"ok": False, "status": exc.status, "error": str(exc)}
                if exc.hint:
                    err_payload["hint"] = exc.hint
                tool_err = {"content": [{"type": "text", "text": _compact_json(err_payload)}], "isError": True}
                return ({"jsonrpc": "2.0", "id": req_id, "result": tool_err} if has_id else None), None, None

        return (
            {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}
            if has_id
            else None
        ), None, None

    def _handle_mcp_post(self) -> None:
        ok, _ = self.runtime.authenticate_bearer(self.headers.get("Authorization", ""))
        if not ok:
            self._send_mcp_401()
            return
        raw = self._read_bounded_body(MAX_BODY_BYTES)
        if not raw.strip():
            self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Empty JSON-RPC body"}})
            return
        try:
            payload = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as exc:
            self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}})
            return

        raw_sid = (self.headers.get("Mcp-Session-Id") or "").strip()
        existing_sid = raw_sid if _SAFE_SESSION_ID_RE.match(raw_sid) else ""
        out_headers: Dict[str, str] = {}
        if existing_sid:
            out_headers["Mcp-Session-Id"] = existing_sid
        out_headers["MCP-Protocol-Version"] = SUPPORTED_MCP_VERSIONS[0]

        if isinstance(payload, list):
            if not payload or len(payload) > 20:
                self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Batch must be 1..20 items"}})
                return
            responses: List[Dict[str, Any]] = []
            for item in payload:
                resp_obj, new_sid, neg_ver = self._dispatch_jsonrpc_message(item)
                if new_sid:
                    out_headers["Mcp-Session-Id"] = new_sid
                if neg_ver:
                    out_headers["MCP-Protocol-Version"] = neg_ver
                if resp_obj is not None:
                    responses.append(resp_obj)
            if not responses:
                self._send_bytes(202, "application/json", b"", headers=out_headers)
            else:
                self._send_json(200, responses, headers=out_headers)
            return

        progress_token: Optional[Any] = None
        if (
            isinstance(payload, dict)
            and payload.get("method") == "tools/call"
            and "id" in payload
            and isinstance(payload.get("params"), dict)
        ):
            meta = payload["params"].get("_meta")
            if isinstance(meta, dict):
                raw_pt = meta.get("progressToken")
                if isinstance(raw_pt, int) and not isinstance(raw_pt, bool):
                    progress_token = raw_pt
                elif isinstance(raw_pt, str) and 1 <= len(raw_pt.strip()) <= 128:
                    progress_token = raw_pt.strip()

        accept_hdr = (self.headers.get("Accept") or "").lower()
        if progress_token is not None and "text/event-stream" in accept_hdr:
            tname = str((payload.get("params") or {}).get("name") or "").strip()
            targs = (payload.get("params") or {}).get("arguments")
            if isinstance(targs, dict) and tname:
                # Enforce 403/423 gates before entering SSE mode.
                self.runtime._enforce_mutation_gates(tname, targs)
            self._stream_mcp_progress(payload, progress_token, out_headers)
            return

        resp_obj, new_sid, neg_ver = self._dispatch_jsonrpc_message(payload)
        if new_sid:
            out_headers["Mcp-Session-Id"] = new_sid
        if neg_ver:
            out_headers["MCP-Protocol-Version"] = neg_ver
        if resp_obj is None:
            self._send_bytes(202, "application/json", b"", headers=out_headers)
            return
        self._send_json(200, resp_obj, headers=out_headers)

    def _stream_mcp_progress(
        self,
        payload: Dict[str, Any],
        progress_token: Any,
        out_headers: Dict[str, str],
    ) -> None:
        raw_iv = (self.headers.get("X-Progress-Interval") or self.headers.get("X-Gembridge-Progress-Interval") or "").strip()
        try:
            interval_s = max(0.01, min(10.0, float(raw_iv))) if raw_iv else self.runtime.progress_interval_s
        except ValueError:
            interval_s = self.runtime.progress_interval_s

        tool_label = str((payload.get("params") or {}).get("name") or "tool")[:64]
        done_ev = threading.Event()
        box: Dict[str, Any] = {}

        def _worker() -> None:
            try:
                resp_obj, _, _ = self._dispatch_jsonrpc_message(payload)
                box["resp"] = resp_obj
            except GatewayHttpError as exc:
                box["resp"] = {
                    "jsonrpc": "2.0",
                    "id": payload.get("id"),
                    "error": {"code": -32000, "message": str(exc), "data": {"status": exc.status}},
                }
            except Exception as exc:
                box["resp"] = {
                    "jsonrpc": "2.0",
                    "id": payload.get("id"),
                    "error": {"code": -32603, "message": f"Internal error: {type(exc).__name__}"},
                }
            finally:
                done_ev.set()

        t = threading.Thread(target=_worker, daemon=True)
        t.start()

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        for k, v in out_headers.items():
            self.send_header(k, v)
        self.end_headers()
        self.close_connection = True

        t0 = time.monotonic()
        step = 0
        try:
            while not done_ev.wait(timeout=interval_s):
                if self.runtime.shutdown_event.is_set():
                    break
                step += 1
                elapsed = round(time.monotonic() - t0, 2)
                note = {
                    "jsonrpc": "2.0",
                    "method": "notifications/progress",
                    "params": {
                        "progressToken": progress_token,
                        "progress": step,
                        "message": f"Running {tool_label} ({elapsed}s elapsed)",
                    },
                }
                frame = f"event: message\ndata: {_compact_json(note)}\n\n".encode("utf-8")
                self.wfile.write(frame)
                self.wfile.flush()

            final_resp = box.get("resp")
            if final_resp is not None:
                frame = f"event: message\ndata: {_compact_json(final_resp)}\n\n".encode("utf-8")
                self.wfile.write(frame)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def _handle_mcp_get(self) -> None:
        ok, _ = self.runtime.authenticate_bearer(self.headers.get("Authorization", ""))
        if not ok:
            self._send_mcp_401()
            return
        raw_sid = (self.headers.get("Mcp-Session-Id") or "").strip()
        existing_sid = raw_sid if _SAFE_SESSION_ID_RE.match(raw_sid) else ""
        peer_ip = self.client_address[0] if self.client_address else "127.0.0.1"
        session_key = f"sid:{existing_sid}" if existing_sid else f"ip:{peer_ip}"
        sub_q = self.runtime.notify_hub.subscribe(session_key)
        if sub_q is None:
            self._send_json(429, {"ok": False, "error": "Too many concurrent SSE streams"}, headers={"Retry-After": "5"})
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.send_header("MCP-Protocol-Version", SUPPORTED_MCP_VERSIONS[0])
        if existing_sid:
            self.send_header("Mcp-Session-Id", existing_sid)
        self.end_headers()
        self.close_connection = True

        try:
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while not self.runtime.shutdown_event.is_set():
                try:
                    item = sub_q.get(timeout=SSE_PING_INTERVAL_SEC)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                if item is None:
                    break
                self.wfile.write(f"event: message\ndata: {item}\n\n".encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.runtime.notify_hub.unsubscribe(sub_q)


class GatewayServer:
    """Lifecycle wrapper around the loopback ThreadingHTTPServer."""

    def __init__(self, runtime: GatewayRuntime) -> None:
        self.runtime = runtime
        self._httpd = _GatewayHTTPServer((runtime.host, runtime.requested_port), _GatewayRequestHandler, runtime)
        runtime.bound_port = int(self._httpd.server_address[1])
        self._thread: Optional[threading.Thread] = None

    @property
    def host(self) -> str:
        return self.runtime.host

    @property
    def port(self) -> int:
        return self.runtime.bound_port

    @property
    def url(self) -> str:
        return f"http://{self.runtime.host}:{self.runtime.bound_port}"

    @property
    def token(self) -> str:
        return self.runtime.token

    def create_pairing_code(self, ttl_sec: int = PAIRING_TTL_SEC) -> Dict[str, Any]:
        return self.runtime.oauth.create_pairing_code(ttl_sec=ttl_sec)

    def set_write_paused(self, paused: bool) -> bool:
        return self.runtime.set_write_paused(paused)

    def start_background(self) -> "GatewayServer":
        if self._thread is not None and self._thread.is_alive():
            return self
        self._thread = threading.Thread(target=self._httpd.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        self._thread.start()
        return self

    def serve_forever(self) -> None:
        self._httpd.serve_forever(poll_interval=0.2)

    def shutdown(self) -> None:
        self.runtime.shutdown_event.set()
        self.runtime.notify_hub.close_all()
        with contextlib.suppress(Exception):
            self._httpd.shutdown()
        with contextlib.suppress(Exception):
            self._httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None

    def __enter__(self) -> "GatewayServer":
        return self.start_background()

    def __exit__(self, *args: Any) -> None:
        self.shutdown()


def create_gateway_server(
    workspace_root: Any,
    *,
    host: str = BIND_HOST,
    port: int = 0,
    profile: str = "standard",
    require_worktree: bool = True,
    state_dir: Optional[Any] = None,
    token: Optional[str] = None,
    progress_interval_s: float = 0.5,
    public_url: Optional[str] = None,
) -> GatewayServer:
    """Create a configured loopback GatewayServer instance."""
    runtime = GatewayRuntime(
        Path(workspace_root),
        host=host,
        port=port,
        profile=profile,
        require_worktree=require_worktree,
        state_dir=Path(state_dir) if state_dir is not None else None,
        token=token,
        progress_interval_s=progress_interval_s,
        public_url=public_url,
    )
    return GatewayServer(runtime)


def _gateway_state_dir(bridge_root: Optional[Path] = None) -> Path:
    d = resolve_bridge_root(bridge_root) / "00_STATE" / "collab_gateway"
    _ensure_secure_dir(d)
    return d


def _read_daemon_state(state_dir: Path) -> Tuple[Optional[Dict[str, Any]], str]:
    state_file = state_dir / "gateway_state.json"
    token_file = state_dir / "gateway.token"
    if not state_file.is_file():
        return None, ""
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None, ""
    tok = ""
    if token_file.is_file():
        with contextlib.suppress(OSError):
            tok = token_file.read_text(encoding="utf-8").strip()
    return (data if isinstance(data, dict) else None), tok


def _http_local_request(
    url: str,
    *,
    method: str = "GET",
    token: str = "",
    json_body: Optional[Dict[str, Any]] = None,
    timeout: float = 5.0,
) -> Tuple[int, Dict[str, Any]]:
    import urllib.error
    import urllib.request

    data = json.dumps(json_body, ensure_ascii=True).encode("utf-8") if json_body is not None else None
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return int(resp.status), (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            body = {"ok": False, "error": raw}
        return int(exc.code), body


def _emit_cli(payload: Dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=True, indent=2))
    else:
        for k, v in payload.items():
            print(f"{k}: {v}")


def cli_main(argv: Optional[List[str]] = None) -> int:
    """CLI entrypoint for `agy-bridge gateway` subcommands."""
    p = argparse.ArgumentParser(prog="agy-bridge gateway", description="Loopback Remote MCP + OAuth 2.1 gateway")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_up = sub.add_parser("up", help="Start the loopback Remote MCP gateway")
    p_up.add_argument("--workspace", default=".", help="Workspace root directory")
    p_up.add_argument("--port", type=int, default=DEFAULT_PORT, help="Loopback port (0 for ephemeral)")
    p_up.add_argument("--profile", choices=("standard", "readonly"), default="standard")
    p_up.add_argument("--allow-root-edits", action="store_true", default=False)
    p_up.add_argument("--public-url", default=None, help="Public http(s) base URL advertised in OAuth metadata")
    p_up.add_argument("--foreground", action="store_true", default=False)
    p_up.add_argument("--json", action="store_true", default=False)

    for name in ("stop", "status", "pair"):
        sp = sub.add_parser(name)
        sp.add_argument("--json", action="store_true", default=False)

    p_pause = sub.add_parser("pause-writes", help="Pause or resume mutating MCP calls")
    p_pause.add_argument("--resume", action="store_true", default=False)
    p_pause.add_argument("--json", action="store_true", default=False)

    args = p.parse_args(argv)
    state_dir = _gateway_state_dir()
    state_file = state_dir / "gateway_state.json"
    token_file = state_dir / "gateway.token"

    if args.cmd == "up":
        ws = Path(args.workspace).expanduser().resolve()
        try:
            public_url = _validate_public_url(args.public_url)
        except ValueError as exc:
            _emit_cli({"ok": False, "error": str(exc)}, as_json=args.json)
            return 1
        if args.foreground:
            tok = secrets.token_hex(32)
            srv = create_gateway_server(
                ws,
                port=args.port,
                profile=args.profile,
                require_worktree=not bool(args.allow_root_edits),
                state_dir=state_dir,
                token=tok,
                public_url=public_url,
            )
            with contextlib.suppress(OSError):
                token_file.unlink()
            write_secret_excl_0600(token_file, tok + "\n")
            _atomic_write_json(
                state_file,
                {
                    "pid": os.getpid(),
                    "url": srv.url,
                    "public_url": srv.runtime.public_url,
                    "port": srv.port,
                    "profile": args.profile,
                    "require_worktree": not bool(args.allow_root_edits),
                    "workspace_root": str(ws),
                    "started_at": _utc_now_iso(),
                },
                mode=0o600,
            )
            ready_payload: Dict[str, Any] = {"ok": True, "url": srv.url, "port": srv.port, "pid": os.getpid()}
            if srv.runtime.public_url:
                ready_payload["public_url"] = srv.runtime.public_url
            _emit_cli(ready_payload, as_json=args.json)
            sys.stdout.flush()

            def _handle_sig(_signum: int, _frame: Any) -> None:
                srv.shutdown()

            for sig in (signal.SIGINT, signal.SIGTERM):
                with contextlib.suppress(ValueError, OSError):
                    signal.signal(sig, _handle_sig)
            try:
                srv.serve_forever()
            finally:
                srv.shutdown()
                with contextlib.suppress(OSError):
                    state_file.unlink()
            return 0

        existing, _ = _read_daemon_state(state_dir)
        if existing and _pid_alive(existing.get("pid")):
            _emit_cli({"ok": True, "already_running": True, **existing}, as_json=args.json)
            return 0

        log_path = state_dir / "gateway.log"
        cmd = [
            sys.executable,
            str(Path(__file__).resolve()),
            "up",
            "--workspace",
            str(ws),
            "--port",
            str(args.port),
            "--profile",
            args.profile,
            "--foreground",
        ]
        if args.allow_root_edits:
            cmd.append("--allow-root-edits")
        if public_url:
            cmd.extend(["--public-url", public_url])
        with open(log_path, "ab") as log_fh:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=log_fh,
                stderr=log_fh,
                start_new_session=True,
                env=non_interactive_subprocess_env(),
            )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            st_data, tok = _read_daemon_state(state_dir)
            if st_data and st_data.get("pid") == proc.pid and tok:
                with contextlib.suppress(Exception):
                    code, health = _http_local_request(f"{st_data['url']}/health", token=tok, timeout=1.0)
                    if code == 200 and health.get("ok"):
                        _emit_cli({"ok": True, **st_data}, as_json=args.json)
                        return 0
            if proc.poll() is not None:
                break
            time.sleep(0.05)
        _emit_cli({"ok": False, "error": "Gateway daemon failed to become healthy"}, as_json=args.json)
        return 1

    st_data, tok = _read_daemon_state(state_dir)
    if not st_data or not _pid_alive(st_data.get("pid")):
        _emit_cli({"ok": False, "running": False, "error": "Gateway is not running"}, as_json=args.json)
        return 1

    if args.cmd == "status":
        code, health = _http_local_request(f"{st_data['url']}/health", token=tok)
        _emit_cli({"ok": code == 200, "running": True, **st_data, "health": health}, as_json=args.json)
        return 0 if code == 200 else 1

    if args.cmd == "pair":
        code, body = _http_local_request(f"{st_data['url']}/_local/pair", method="POST", token=tok, json_body={})
        _emit_cli(body, as_json=args.json)
        return 0 if code == 200 else 1

    if args.cmd == "pause-writes":
        code, body = _http_local_request(
            f"{st_data['url']}/_local/pause-writes",
            method="POST",
            token=tok,
            json_body={"paused": not bool(args.resume)},
        )
        _emit_cli(body, as_json=args.json)
        return 0 if code == 200 else 1

    if args.cmd == "stop":
        pid = int(st_data["pid"])
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and _pid_alive(pid):
            time.sleep(0.05)
        if _pid_alive(pid):
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
        with contextlib.suppress(OSError):
            state_file.unlink()
        _emit_cli({"ok": True, "stopped_pid": pid}, as_json=args.json)
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(cli_main())
