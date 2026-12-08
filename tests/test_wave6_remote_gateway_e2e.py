#!/usr/bin/env python3
"""Comprehensive offline loopback E2E tests for remote_mcp_gateway.py (Wave 6)."""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import types
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

import pytest

import remote_mcp_gateway as gw


def _pkce_pair(verifier: str = "v" * 64) -> Tuple[str, str]:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _init_git_repo(repo_dir: Path, files: Optional[Dict[str, str]] = None) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "symbolic-ref", "HEAD", "refs/heads/main"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "ci@example.test"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "CI Tester"], cwd=str(repo_dir), check=True, capture_output=True)
    payload = files or {
        "app.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
        "test_app.py": "from app import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
    }
    for rel, content in payload.items():
        p = repo_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo_dir), check=True, capture_output=True)


def _http_req(
    host: str,
    port: int,
    method: str,
    path: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    body: Optional[bytes] = None,
    timeout: float = 15.0,
) -> Tuple[int, Dict[str, str], bytes]:
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        raw = resp.read()
        resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}
        return int(resp.status), resp_hdrs, raw
    finally:
        conn.close()


def _mcp_rpc(
    host: str,
    port: int,
    token: str,
    method: str,
    params: Optional[Dict[str, Any]] = None,
    *,
    req_id: Any = 1,
    session_id: str = "",
    accept: str = "application/json",
    extra_headers: Optional[Dict[str, str]] = None,
    timeout: float = 20.0,
) -> Tuple[int, Dict[str, str], Dict[str, Any]]:
    payload: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if req_id is not None:
        payload["id"] = req_id
    if params is not None:
        payload["params"] = params
    hdrs = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": accept,
    }
    if session_id:
        hdrs["Mcp-Session-Id"] = session_id
    if extra_headers:
        hdrs.update(extra_headers)
    status, resp_hdrs, raw = _http_req(
        host,
        port,
        "POST",
        "/mcp",
        headers=hdrs,
        body=json.dumps(payload).encode("utf-8"),
        timeout=timeout,
    )
    data = json.loads(raw.decode("utf-8")) if raw.strip() else {}
    return status, resp_hdrs, data


def _mcp_call(
    host: str,
    port: int,
    token: str,
    tool_name: str,
    arguments: Dict[str, Any],
    *,
    session_id: str = "",
    req_id: int = 10,
) -> Tuple[int, Dict[str, Any]]:
    status, _, rpc = _mcp_rpc(
        host,
        port,
        token,
        "tools/call",
        {"name": tool_name, "arguments": arguments},
        req_id=req_id,
        session_id=session_id,
    )
    if status >= 400:
        return status, rpc
    res = rpc.get("result") or {}
    content = res.get("content") or []
    text = content[0].get("text", "{}") if content else "{}"
    parsed = json.loads(text)
    parsed["_isError"] = bool(res.get("isError"))
    return status, parsed


def _install_collab_fallback_if_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    try:
        import collab_sessions  # type: ignore  # noqa: F401
        return
    except ImportError:
        pass

    mod = types.ModuleType("collab_sessions")
    db_lock = threading.Lock()
    wt_lock = threading.Lock()

    class CollabError(RuntimeError):
        pass

    def default_db_path(bridge_root: Optional[Path] = None) -> Path:
        root = gw.resolve_bridge_root(bridge_root)
        return root / "00_STATE" / "collab_sessions.db"

    def _ensure_db(db_path: Path) -> sqlite3.Connection:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                session_id TEXT PRIMARY KEY,
                objective TEXT NOT NULL,
                project TEXT NOT NULL,
                branch TEXT NOT NULL,
                worktree TEXT NOT NULL,
                actor TEXT NOT NULL,
                status TEXT NOT NULL,
                summary TEXT DEFAULT ''
            )
            """
        )
        conn.commit()
        return conn

    def session_start(
        db_path: Path,
        workspace_root: Path,
        *,
        objective: str,
        project: str = ".",
        branch: str = "",
        worktree: str = "",
        actor: str = "agent",
        session_id: Optional[str] = None,
        board_path: Optional[Path] = None,
    ) -> Dict[str, Any]:
        sid = session_id or f"s_{os.urandom(6).hex()}"
        if not re.fullmatch(r"s_[a-zA-Z0-9_-]{4,64}", sid):
            raise CollabError(f"Invalid session_id {sid!r}; expected ^s_[a-zA-Z0-9_-]{{4,64}}$")
        with db_lock:
            conn = _ensure_db(Path(db_path))
            try:
                conn.execute(
                    "INSERT OR REPLACE INTO sessions (session_id, objective, project, branch, worktree, actor, status) VALUES (?,?,?,?,?,?,?)",
                    (sid, objective, project, branch, worktree, actor, "active"),
                )
                conn.commit()
            finally:
                conn.close()
        return {"session_id": sid, "status": "active", "objective": objective}

    def session_report(
        db_path: Path,
        workspace_root: Path,
        session_id: str,
        summary: str,
        *,
        next_steps: str = "",
        blockers: str = "",
        findings: str = "",
        actor: str = "agent",
        board_path: Optional[Path] = None,
    ) -> Dict[str, Any]:
        with db_lock:
            conn = _ensure_db(Path(db_path))
            try:
                conn.execute("UPDATE sessions SET summary=? WHERE session_id=?", (summary, session_id))
                conn.commit()
            finally:
                conn.close()
        return {"session_id": session_id, "summary": summary, "status": "active"}

    def session_finish(
        db_path: Path,
        workspace_root: Path,
        session_id: str,
        summary: str = "",
        *,
        actor: str = "agent",
        board_path: Optional[Path] = None,
    ) -> Dict[str, Any]:
        with db_lock:
            conn = _ensure_db(Path(db_path))
            try:
                conn.execute("UPDATE sessions SET status='finished', summary=? WHERE session_id=?", (summary, session_id))
                conn.commit()
            finally:
                conn.close()
        return {"session_id": session_id, "status": "finished"}

    def session_list(db_path: Path, *, status: str = "active") -> List[Dict[str, Any]]:
        with db_lock:
            conn = _ensure_db(Path(db_path))
            try:
                rows = conn.execute("SELECT * FROM sessions WHERE status=?", (status,)).fetchall()
                return [dict(r) for r in rows]
            finally:
                conn.close()

    def session_bind_worktree(
        db_path: Path,
        workspace_root: Path,
        session_id: str,
        *,
        project: str = ".",
        branch: str,
        worktree: str,
        actor: str = "agent",
        board_path: Optional[Path] = None,
    ) -> Dict[str, Any]:
        with db_lock:
            conn = _ensure_db(Path(db_path))
            try:
                conn.execute(
                    "UPDATE sessions SET project=?, branch=?, worktree=? WHERE session_id=?",
                    (project, branch, worktree, session_id),
                )
                conn.commit()
            finally:
                conn.close()
        return {"session_id": session_id, "branch": branch, "worktree": worktree}

    def wt_create(
        workspace_root: Path,
        task_name: str,
        *,
        base_ref: str = "HEAD",
        session_id: Optional[str] = None,
        db_path: Optional[Path] = None,
        actor: str = "remote-mcp",
        board_path: Optional[Path] = None,
    ) -> Dict[str, Any]:
        ws = Path(workspace_root)
        wt_path = ws / ".worktrees" / task_name
        branch = f"wt/{task_name}"
        with wt_lock:
            wt_path.parent.mkdir(parents=True, exist_ok=True)
            proc = subprocess.run(
                ["git", "worktree", "add", "-b", branch, str(wt_path), base_ref],
                cwd=str(ws),
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                raise CollabError(proc.stderr or proc.stdout)
        if session_id and db_path:
            session_bind_worktree(db_path, ws, session_id, branch=branch, worktree=str(wt_path), actor=actor)
        return {"task": task_name, "branch": branch, "worktree": f".worktrees/{task_name}"}

    def wt_list(workspace_root: Path) -> List[Dict[str, Any]]:
        ws = Path(workspace_root)
        wt_root = ws / ".worktrees"
        if not wt_root.is_dir():
            return []
        return [{"task": p.name, "path": f".worktrees/{p.name}"} for p in sorted(wt_root.iterdir()) if p.is_dir()]

    def wt_diff(workspace_root: Path, task_name: str, *, max_bytes: int = 32768) -> Dict[str, Any]:
        wt_path = Path(workspace_root) / ".worktrees" / task_name
        proc = subprocess.run(["git", "diff"], cwd=str(wt_path), capture_output=True, text=True, check=False)
        return {"task": task_name, "diff": proc.stdout[:max_bytes]}

    def wt_clean(workspace_root: Path, task_name: str, *, force: bool = False) -> Dict[str, Any]:
        ws = Path(workspace_root)
        wt_path = ws / ".worktrees" / task_name
        with wt_lock:
            args = ["git", "worktree", "remove"]
            if force:
                args.append("--force")
            args.append(str(wt_path))
            subprocess.run(args, cwd=str(ws), capture_output=True, text=True, check=True)
        return {"task": task_name, "cleaned": True}

    mod.CollabError = CollabError  # type: ignore[attr-defined]
    mod.default_db_path = default_db_path  # type: ignore[attr-defined]
    mod.session_start = session_start  # type: ignore[attr-defined]
    mod.session_report = session_report  # type: ignore[attr-defined]
    mod.session_finish = session_finish  # type: ignore[attr-defined]
    mod.session_list = session_list  # type: ignore[attr-defined]
    mod.session_bind_worktree = session_bind_worktree  # type: ignore[attr-defined]
    mod.wt_create = wt_create  # type: ignore[attr-defined]
    mod.wt_list = wt_list  # type: ignore[attr-defined]
    mod.wt_diff = wt_diff  # type: ignore[attr-defined]
    mod.wt_clean = wt_clean  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "collab_sessions", mod)


def test_oauth21_discovery_dcr_pairing_pkce_and_refresh_replay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGY_GEMINI_BRIDGE_ROOT", str(tmp_path / "bridge_root"))
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "hello.py").write_text("x = 1\n", encoding="utf-8")

    with gw.create_gateway_server(ws, port=0, state_dir=tmp_path / "state") as srv:
        # 1. /health unauthenticated vs invalid vs valid bearer
        st, _, raw = _http_req(srv.host, srv.port, "GET", "/health")
        assert st == 200
        assert json.loads(raw)["authenticated"] is False

        st, _, _ = _http_req(srv.host, srv.port, "GET", "/health", headers={"Authorization": "Bearer wrong"})
        assert st == 401

        st, _, raw = _http_req(srv.host, srv.port, "GET", "/health", headers={"Authorization": f"Bearer {srv.token}"})
        assert st == 200
        assert json.loads(raw)["authenticated"] is True

        # 2. RFC 9728 / RFC 8414 discovery
        st, _, prm = _http_req(srv.host, srv.port, "GET", "/.well-known/oauth-protected-resource")
        assert st == 200
        assert json.loads(prm)["resource"] == f"{srv.url}/mcp"

        st, _, asm = _http_req(srv.host, srv.port, "GET", "/.well-known/oauth-authorization-server")
        assert st == 200
        asm_obj = json.loads(asm)
        assert "S256" in asm_obj["code_challenge_methods_supported"]

        # 3. DCR rejects dangerous redirect_uris
        for bad_uri in (
            "javascript:alert(1)",
            "data:text/html,hi",
            "https://user:pass@example.com/cb",
            "http://127.0.0.1:9000/cb#frag",
            "http://evil.example.com/cb",
        ):
            st, _, _ = _http_req(
                srv.host,
                srv.port,
                "POST",
                "/oauth/register",
                headers={"Content-Type": "application/json"},
                body=json.dumps({"client_name": "bad", "redirect_uris": [bad_uri]}).encode("utf-8"),
            )
            assert st == 400, f"Expected 400 for {bad_uri}, got {st}"

        # Valid DCR registration
        redir = "http://127.0.0.1:9876/callback"
        st, _, raw = _http_req(
            srv.host,
            srv.port,
            "POST",
            "/oauth/register",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"client_name": "e2e-client", "redirect_uris": [redir]}).encode("utf-8"),
        )
        assert st == 201
        client_id = json.loads(raw)["client_id"]

        # 4. 2-minute pairing code via /_local/pair
        st, _, raw = _http_req(
            srv.host,
            srv.port,
            "POST",
            "/_local/pair",
            headers={"Authorization": f"Bearer {srv.token}"},
            body=b"{}",
        )
        assert st == 200
        pair_info = json.loads(raw)
        pairing_code = pair_info["code"]
        assert re.match(r"^[0-9A-HJKMNP-TV-Z]{4}-[0-9A-HJKMNP-TV-Z]{4}$", pairing_code)
        assert pair_info["ttl_sec"] == 120

        # 5. GET /oauth/authorize consent form -> extract csrf -> POST /oauth/authorize
        verifier, challenge = _pkce_pair("k" * 64)
        qs = (
            f"response_type=code&client_id={client_id}&redirect_uri=http%3A%2F%2F127.0.0.1%3A9876%2Fcallback"
            f"&code_challenge={challenge}&code_challenge_method=S256&state=xyz"
        )
        st, _, html_bytes = _http_req(srv.host, srv.port, "GET", f"/oauth/authorize?{qs}")
        assert st == 200
        m_csrf = re.search(r'name="csrf"\s+value="([^"]+)"', html_bytes.decode("utf-8"))
        assert m_csrf is not None
        csrf_tok = m_csrf.group(1)

        # Wrong pairing code rejected
        st, _, _ = _http_req(
            srv.host,
            srv.port,
            "POST",
            "/oauth/authorize",
            headers={"Content-Type": "application/json"},
            body=json.dumps(
                {
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": redir,
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "state": "xyz",
                    "pairing_code": "0000-0000",
                }
            ).encode("utf-8"),
        )
        assert st == 401

        # Valid pairing code + csrf -> 302 redirect with code
        st, hdrs, _ = _http_req(
            srv.host,
            srv.port,
            "POST",
            "/oauth/authorize",
            headers={"Content-Type": "application/json"},
            body=json.dumps(
                {
                    "csrf": csrf_tok,
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": redir,
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "state": "xyz",
                    "pairing_code": pairing_code,
                }
            ).encode("utf-8"),
        )
        assert st == 302
        loc_q = parse_qs(urlparse(hdrs["location"]).query)
        auth_code = loc_q["code"][0]
        assert loc_q["state"][0] == "xyz"

        # Single-use pairing code cannot be reused
        st, _, _ = _http_req(
            srv.host,
            srv.port,
            "POST",
            "/oauth/authorize",
            headers={"Content-Type": "application/json"},
            body=json.dumps(
                {
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": redir,
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "pairing_code": pairing_code,
                }
            ).encode("utf-8"),
        )
        assert st == 401

        # 6. Token exchange: wrong verifier rejected, right verifier succeeds, code is single-use
        st, _, _ = _http_req(
            srv.host,
            srv.port,
            "POST",
            "/oauth/token",
            headers={"Content-Type": "application/json"},
            body=json.dumps(
                {
                    "grant_type": "authorization_code",
                    "code": auth_code,
                    "client_id": client_id,
                    "redirect_uri": redir,
                    "code_verifier": "wrong_" + "x" * 58,
                }
            ).encode("utf-8"),
        )
        assert st == 400

        # Code was consumed on first exchange attempt; issue a fresh code with master token
        st, hdrs, _ = _http_req(
            srv.host,
            srv.port,
            "POST",
            "/oauth/authorize",
            headers={"Content-Type": "application/json"},
            body=json.dumps(
                {
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": redir,
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "token": srv.token,
                }
            ).encode("utf-8"),
        )
        assert st == 302
        auth_code2 = parse_qs(urlparse(hdrs["location"]).query)["code"][0]

        st, _, raw = _http_req(
            srv.host,
            srv.port,
            "POST",
            "/oauth/token",
            headers={"Content-Type": "application/json"},
            body=json.dumps(
                {
                    "grant_type": "authorization_code",
                    "code": auth_code2,
                    "client_id": client_id,
                    "redirect_uri": redir,
                    "code_verifier": verifier,
                }
            ).encode("utf-8"),
        )
        assert st == 200
        tok1 = json.loads(raw)
        at1 = tok1["access_token"]
        rt1 = tok1["refresh_token"]

        # OAuth access token authenticates /mcp
        st, _, rpc = _mcp_rpc(srv.host, srv.port, at1, "tools/list", req_id=2)
        assert st == 200
        tool_names = [t["name"] for t in rpc["result"]["tools"]]
        assert len(tool_names) == 10

        # 7. Refresh rotation + replay revocation
        st, _, raw = _http_req(
            srv.host,
            srv.port,
            "POST",
            "/oauth/token",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"grant_type": "refresh_token", "refresh_token": rt1, "client_id": client_id}).encode("utf-8"),
        )
        assert st == 200
        tok2 = json.loads(raw)
        at2 = tok2["access_token"]
        rt2 = tok2["refresh_token"]
        assert at2 != at1 and rt2 != rt1

        # Replaying rt1 triggers family revocation -> 400 and revokes at2/rt2!
        st, _, _ = _http_req(
            srv.host,
            srv.port,
            "POST",
            "/oauth/token",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"grant_type": "refresh_token", "refresh_token": rt1, "client_id": client_id}).encode("utf-8"),
        )
        assert st == 400

        st, _, _ = _http_req(srv.host, srv.port, "GET", "/health", headers={"Authorization": f"Bearer {at2}"})
        assert st == 401
        st, _, _ = _http_req(
            srv.host,
            srv.port,
            "POST",
            "/oauth/token",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"grant_type": "refresh_token", "refresh_token": rt2, "client_id": client_id}).encode("utf-8"),
        )
        assert st == 400


def test_security_gates_readonly_pause_writes_pathjail_and_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGY_GEMINI_BRIDGE_ROOT", str(tmp_path / "bridge_root"))
    _install_collab_fallback_if_missing(monkeypatch)

    ws = tmp_path / "repo"
    _init_git_repo(ws)
    (ws / ".env").write_text("SECRET_KEY=supersecret123456\n", encoding="utf-8")
    (ws / ".ssh").mkdir()
    (ws / ".ssh" / "id_rsa").write_text("PRIVATE_KEY_DATA", encoding="utf-8")
    (ws / "leaks.txt").write_text("Authorization: Bearer sk-abcdefghijklmnopqrstuvwxyz1234\n", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside-secret\n", encoding="utf-8")
    os.symlink(outside, ws / "sym_escape.txt")

    # A. Read-only profile blocks mutations with 403
    with gw.create_gateway_server(ws, port=0, profile="readonly", state_dir=tmp_path / "ro_state") as ro_srv:
        st, _, rpc = _mcp_rpc(ro_srv.host, ro_srv.port, ro_srv.token, "tools/list", req_id=1)
        assert st == 200
        ro_names = {t["name"] for t in rpc["result"]["tools"]}
        assert "files_write" not in ro_names and "files_patch" not in ro_names

        for tname, targs in (
            ("files_write", {"path": ".worktrees/t1/x.txt", "content": "hi"}),
            ("files_patch", {"path": "app.py", "edits": [{"target": "a + b", "replacement": "a - b"}]}),
            ("wt_manage", {"action": "create", "task": "t1"}),
            ("session_sync", {"action": "start", "objective": "test"}),
            ("run_check", {"tool": "pytest", "args": ["-q"]}),
        ):
            st, _ = _mcp_call(ro_srv.host, ro_srv.port, ro_srv.token, tname, targs)
            assert st == 403, f"Expected 403 for readonly {tname}, got {st}"

    # B. Standard profile: /_local/* proxy rejection, 423 write pause, PathJail, worktree gate, pure sleep
    with gw.create_gateway_server(ws, port=0, profile="standard", require_worktree=True, state_dir=tmp_path / "std_state") as srv:
        # Proxy headers rejected with 404 on /_local/*
        for hdr in ("X-Forwarded-For", "Forwarded", "CF-Connecting-IP", "X-Real-IP"):
            st, _, _ = _http_req(
                srv.host,
                srv.port,
                "POST",
                "/_local/pair",
                headers={"Authorization": f"Bearer {srv.token}", hdr: "10.0.0.1"},
                body=b"{}",
            )
            assert st == 404

        # Pause writes -> 423 Locked
        st, _, raw = _http_req(
            srv.host,
            srv.port,
            "POST",
            "/_local/pause-writes",
            headers={"Authorization": f"Bearer {srv.token}", "Content-Type": "application/json"},
            body=json.dumps({"paused": True}).encode("utf-8"),
        )
        assert st == 200 and json.loads(raw)["write_paused"] is True

        st, _ = _mcp_call(srv.host, srv.port, srv.token, "files_write", {"path": ".worktrees/a/x.txt", "content": "1"})
        assert st == 423
        st, _ = _mcp_call(srv.host, srv.port, srv.token, "wt_manage", {"action": "create", "task": "a"})
        assert st == 423

        # Resume writes
        st, _, _ = _http_req(
            srv.host,
            srv.port,
            "POST",
            "/_local/pause-writes",
            headers={"Authorization": f"Bearer {srv.token}", "Content-Type": "application/json"},
            body=json.dumps({"paused": False}).encode("utf-8"),
        )
        assert st == 200

        # PathJail blocks .env, .git/HEAD, .ssh/id_rsa, ../outside, symlink escape
        for bad_path in (".env", ".git/HEAD", ".ssh/id_rsa", "../outside.txt", "sym_escape.txt"):
            st, data = _mcp_call(srv.host, srv.port, srv.token, "files_read_batch", {"items": [{"path": bad_path}]})
            assert st == 200 and data["_isError"] is True

        # Secret redaction in files_read_batch
        st, data = _mcp_call(srv.host, srv.port, srv.token, "files_read_batch", {"items": [{"path": "leaks.txt"}]})
        assert st == 200 and data["_isError"] is False
        assert "sk-abcdefghijklmnopqrstuvwxyz1234" not in data["items"][0]["content"]

        # require_worktree=True blocks root edits with clear hint
        st, data = _mcp_call(
            srv.host,
            srv.port,
            srv.token,
            "files_patch",
            {"path": "app.py", "edits": [{"target": "a + b", "replacement": "a * b"}]},
        )
        assert st == 200 and data["_isError"] is True
        assert "wt_manage" in data.get("hint", "")

        # Create worktree, then verify pure-sleep verify is rejected BEFORE mutating disk
        st, wt_res = _mcp_call(srv.host, srv.port, srv.token, "wt_manage", {"action": "create", "task": "gate-test"})
        assert st == 200 and wt_res["ok"] is True

        wt_app = ws / ".worktrees" / "gate-test" / "app.py"
        orig_bytes = wt_app.read_bytes()
        st, sleep_res = _mcp_call(
            srv.host,
            srv.port,
            srv.token,
            "files_patch",
            {
                "path": ".worktrees/gate-test/app.py",
                "edits": [{"target": "a + b", "replacement": "a * b"}],
                "verify": "sleep 5",
            },
        )
        assert st == 200 and sleep_res["_isError"] is True
        assert wt_app.read_bytes() == orig_bytes

        # run_check blocks git push and python_check -c
        st, rc1 = _mcp_call(srv.host, srv.port, srv.token, "run_check", {"tool": "git", "args": ["push"]})
        assert st == 403 or rc1.get("_isError") is True
        st, rc2 = _mcp_call(srv.host, srv.port, srv.token, "run_check", {"tool": "python_check", "args": ["-c", "print(1)"]})
        assert st == 403 or rc2.get("_isError") is True


def test_files_patch_inline_verify_and_atomic_rollback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGY_GEMINI_BRIDGE_ROOT", str(tmp_path / "bridge_root"))
    ws = tmp_path / "ws"
    ws.mkdir()
    target = ws / "calc.py"
    original_bytes = b"\xef\xbb\xbfdef mul(a: int, b: int) -> int:\r\n    return a * b\r\n"
    target.write_bytes(original_bytes)
    (ws / "test_calc.py").write_text(
        "from calc import mul\n\ndef test_mul():\n    assert mul(3, 4) == 12\n",
        encoding="utf-8",
    )

    with gw.create_gateway_server(ws, port=0, require_worktree=False, state_dir=tmp_path / "state") as srv:
        # 1. Failing verify triggers atomic rollback preserving exact BOM + CRLF bytes
        st, res_fail = _mcp_call(
            srv.host,
            srv.port,
            srv.token,
            "files_patch",
            {
                "path": "calc.py",
                "edits": [{"target": "return a * b", "replacement": "return a + b"}],
                "verify": {"tool": "pytest", "args": ["test_calc.py", "-q"], "cwd": "."},
                "rollback_on_fail": True,
            },
        )
        assert st == 200
        assert res_fail["_isError"] is True
        assert res_fail["rolled_back"] is True
        assert res_fail["verify"]["ok"] is False
        assert target.read_bytes() == original_bytes

        # 2. Passing verify succeeds and preserves BOM + CRLF
        st, res_ok = _mcp_call(
            srv.host,
            srv.port,
            srv.token,
            "files_patch",
            {
                "path": "calc.py",
                "edits": [{"target": "return a * b", "replacement": "return (a * b)"}],
                "verify": "pytest test_calc.py -q",
                "rollback_on_fail": True,
            },
        )
        assert st == 200
        assert res_ok["_isError"] is False
        assert res_ok["rolled_back"] is False
        assert res_ok["verify"]["ok"] is True
        assert res_ok["bom"] is True and res_ok["eol"] == "crlf"
        patched_bytes = target.read_bytes()
        assert patched_bytes.startswith(b"\xef\xbb\xbf") and b"\r\n" in patched_bytes and b"(a * b)" in patched_bytes


def test_mcp_sse_progress_notifications_and_async_jobs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGY_GEMINI_BRIDGE_ROOT", str(tmp_path / "bridge_root"))
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "test_slow.py").write_text(
        "import time\nimport unittest\n\nclass SlowTest(unittest.TestCase):\n    def test_step(self):\n        print('LINE_ONE', flush=True)\n        time.sleep(0.25)\n        print('LINE_TWO', flush=True)\n",
        encoding="utf-8",
    )

    with gw.create_gateway_server(ws, port=0, require_worktree=False, progress_interval_s=0.05, state_dir=tmp_path / "state") as srv:
        # 1. Initialize + notifications/initialized + ping
        st, hdrs, init_rpc = _mcp_rpc(
            srv.host,
            srv.port,
            srv.token,
            "initialize",
            {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "e2e", "version": "1"}},
            req_id=1,
        )
        assert st == 200
        sid = hdrs["mcp-session-id"]
        assert init_rpc["result"]["protocolVersion"] == "2025-11-25"
        assert ".worktrees/" in init_rpc["result"]["instructions"]

        st, _, _ = _mcp_rpc(srv.host, srv.port, srv.token, "notifications/initialized", {}, req_id=None, session_id=sid)
        assert st == 202

        st, _, ping_rpc = _mcp_rpc(srv.host, srv.port, srv.token, "ping", {}, req_id=2, session_id=sid)
        assert st == 200 and ping_rpc["result"] == {}

        # 2. SSE notifications/progress streaming on POST /mcp
        conn = http.client.HTTPConnection(srv.host, srv.port, timeout=15.0)
        try:
            body = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "_meta": {"progressToken": "tok-sse-1"},
                        "name": "run_check",
                        "arguments": {"tool": "python_check", "args": ["-m", "unittest", "test_slow.py"]},
                    },
                }
            ).encode("utf-8")
            conn.request(
                "POST",
                "/mcp",
                body=body,
                headers={
                    "Authorization": f"Bearer {srv.token}",
                    "Content-Type": "application/json",
                    "Accept": "text/event-stream",
                    "Mcp-Session-Id": sid,
                },
            )
            resp = conn.getresponse()
            assert resp.status == 200
            assert "text/event-stream" in resp.getheader("Content-Type", "")
            raw_sse = resp.read().decode("utf-8")
        finally:
            conn.close()

        frames = [
            json.loads(line[6:])
            for line in raw_sse.splitlines()
            if line.startswith("data: ")
        ]
        progress_frames = [f for f in frames if f.get("method") == "notifications/progress"]
        final_frames = [f for f in frames if f.get("id") == 3]
        assert len(progress_frames) >= 2
        assert progress_frames[0]["params"]["progressToken"] == "tok-sse-1"
        assert len(final_frames) == 1 and final_frames[0]["result"]["isError"] is False

        # 3. GET /mcp SSE cap (max 2 per session) + DELETE /mcp teardown
        c1 = http.client.HTTPConnection(srv.host, srv.port, timeout=10.0)
        c2 = http.client.HTTPConnection(srv.host, srv.port, timeout=10.0)
        try:
            for c in (c1, c2):
                c.request("GET", "/mcp", headers={"Authorization": f"Bearer {srv.token}", "Mcp-Session-Id": sid, "Accept": "text/event-stream"})
                r = c.getresponse()
                assert r.status == 200
            st3, _, _ = _http_req(
                srv.host,
                srv.port,
                "GET",
                "/mcp",
                headers={"Authorization": f"Bearer {srv.token}", "Mcp-Session-Id": sid, "Accept": "text/event-stream"},
            )
            assert st3 == 429

            st_del, _, raw_del = _http_req(
                srv.host,
                srv.port,
                "DELETE",
                "/mcp",
                headers={"Authorization": f"Bearer {srv.token}", "Mcp-Session-Id": sid},
            )
            assert st_del == 200 and json.loads(raw_del)["closed_streams"] == 2
        finally:
            c1.close()
            c2.close()

        # 4. job_submit event-driven fast wakeup + job_status incremental output cursors
        st, fast_job = _mcp_call(
            srv.host,
            srv.port,
            srv.token,
            "job_submit",
            {"tool": "python_check", "args": ["-m", "py_compile", "test_slow.py"], "wait_sec": 25},
        )
        assert st == 200 and fast_job["status"] == "succeeded" and fast_job["elapsed_sec"] < 5.0

        st, slow_job = _mcp_call(
            srv.host,
            srv.port,
            srv.token,
            "job_submit",
            {"tool": "python_check", "args": ["-m", "unittest", "test_slow.py"], "wait_sec": 0},
        )
        assert st == 200
        jid = slow_job["job_id"]
        st, poll1 = _mcp_call(srv.host, srv.port, srv.token, "job_status", {"job_id": jid, "wait_sec": 10, "stdout_offset": 0, "stderr_offset": 0})
        assert st == 200 and poll1["status"] == "succeeded"
        combined1 = poll1["stdout"] + poll1["stderr"]
        assert "LINE_ONE" in combined1 and "LINE_TWO" in combined1
        st, poll2 = _mcp_call(
            srv.host,
            srv.port,
            srv.token,
            "job_status",
            {
                "job_id": jid,
                "wait_sec": 0,
                "stdout_offset": poll1["next_stdout_offset"],
                "stderr_offset": poll1["next_stderr_offset"],
            },
        )
        assert st == 200 and poll2["stdout"] == "" and poll2["stderr"] == ""


def test_12_concurrent_sessions_parallel_worktree_e2e(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGY_GEMINI_BRIDGE_ROOT", str(tmp_path / "bridge_root"))
    _install_collab_fallback_if_missing(monkeypatch)

    ws = tmp_path / "concurrent_repo"
    _init_git_repo(ws)

    with gw.create_gateway_server(ws, port=0, require_worktree=True, state_dir=tmp_path / "state") as srv:
        def _run_client(idx: int) -> Dict[str, Any]:
            task = f"task-{idx:02d}"
            st, hdrs, _ = _mcp_rpc(
                srv.host,
                srv.port,
                srv.token,
                "initialize",
                {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": task, "version": "1"}},
                req_id=1,
            )
            assert st == 200
            sid = hdrs["mcp-session-id"]

            st, s_start = _mcp_call(
                srv.host,
                srv.port,
                srv.token,
                "session_sync",
                {"action": "start", "session_id": f"s_{task}", "objective": f"Run {task}"},
                session_id=sid,
                req_id=2,
            )
            assert st == 200 and s_start["ok"] is True

            st, wt_res = _mcp_call(
                srv.host,
                srv.port,
                srv.token,
                "wt_manage",
                {"action": "create", "task": task, "session_id": f"s_{task}"},
                session_id=sid,
                req_id=3,
            )
            assert st == 200 and wt_res["ok"] is True

            st, search_res = _mcp_call(
                srv.host,
                srv.port,
                srv.token,
                "files_search_batch",
                {
                    "queries": [
                        {"type": "search", "pattern": "def add", "path": f".worktrees/{task}"},
                        {"type": "glob", "pattern": "*.py", "path": f".worktrees/{task}"},
                        {"type": "outline", "path": f".worktrees/{task}/app.py"},
                    ]
                },
                session_id=sid,
                req_id=4,
            )
            assert st == 200 and search_res["ok"] is True
            assert len(search_res["results"]) == 3

            st, read_res = _mcp_call(
                srv.host,
                srv.port,
                srv.token,
                "files_read_batch",
                {"items": [{"path": f".worktrees/{task}/app.py", "start_line": 1, "end_line": 20}], "line_numbers": True},
                session_id=sid,
                req_id=5,
            )
            assert st == 200 and "1: def add" in read_res["items"][0]["content"]

            is_passing = (idx % 2 == 0)
            replacement = "return (a + b)" if is_passing else "return a - b"
            st, patch_res = _mcp_call(
                srv.host,
                srv.port,
                srv.token,
                "files_patch",
                {
                    "path": f".worktrees/{task}/app.py",
                    "edits": [{"target": "return a + b", "replacement": replacement}],
                    "verify": {"tool": "pytest", "args": ["test_app.py", "-q"], "cwd": f".worktrees/{task}"},
                    "rollback_on_fail": True,
                },
                session_id=sid,
                req_id=6,
            )
            assert st == 200
            if is_passing:
                assert patch_res["ok"] is True and patch_res["rolled_back"] is False
            else:
                assert patch_res["_isError"] is True and patch_res["rolled_back"] is True

            st, rep_res = _mcp_call(
                srv.host,
                srv.port,
                srv.token,
                "session_sync",
                {"action": "report", "session_id": f"s_{task}", "summary": f"Completed {task}"},
                session_id=sid,
                req_id=7,
            )
            assert st == 200 and rep_res["ok"] is True

            st, fin_res = _mcp_call(
                srv.host,
                srv.port,
                srv.token,
                "session_sync",
                {"action": "finish", "session_id": f"s_{task}", "summary": "done"},
                session_id=sid,
                req_id=8,
            )
            assert st == 200 and fin_res["ok"] is True
            return {"idx": idx, "task": task, "is_passing": is_passing}

        with ThreadPoolExecutor(max_workers=12) as pool:
            outcomes = list(pool.map(_run_client, range(1, 13)))

        assert len(outcomes) == 12
        for idx in range(1, 13):
            app_text = (ws / ".worktrees" / f"task-{idx:02d}" / "app.py").read_text(encoding="utf-8")
            if idx % 2 == 0:
                assert "(a + b)" in app_text
            else:
                assert "return a + b" in app_text and "a - b" not in app_text

        st, wt_list_res = _mcp_call(srv.host, srv.port, srv.token, "wt_manage", {"action": "list"})
        assert st == 200 and len(wt_list_res["worktrees"]) >= 12
        st, ses_list_res = _mcp_call(srv.host, srv.port, srv.token, "session_sync", {"action": "list", "status": "active"})
        assert st == 200 and ses_list_res["sessions"] == []


def test_cli_up_status_pair_pause_stop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("AGY_GEMINI_BRIDGE_ROOT", str(tmp_path / "bridge_root"))
    ws = tmp_path / "cli_ws"
    ws.mkdir()

    assert gw.cli_main(["up", "--workspace", str(ws), "--port", "0", "--json"]) == 0
    up_out = json.loads(capsys.readouterr().out)
    assert up_out["ok"] is True and up_out["port"] > 0

    try:
        assert gw.cli_main(["status", "--json"]) == 0
        st_out = json.loads(capsys.readouterr().out)
        assert st_out["ok"] is True and st_out["running"] is True

        assert gw.cli_main(["pair", "--json"]) == 0
        pair_out = json.loads(capsys.readouterr().out)
        assert pair_out["ok"] is True and "-" in pair_out["code"]

        assert gw.cli_main(["pause-writes", "--json"]) == 0
        p1 = json.loads(capsys.readouterr().out)
        assert p1["write_paused"] is True

        assert gw.cli_main(["pause-writes", "--resume", "--json"]) == 0
        p2 = json.loads(capsys.readouterr().out)
        assert p2["write_paused"] is False
    finally:
        assert gw.cli_main(["stop", "--json"]) == 0
        stop_out = json.loads(capsys.readouterr().out)
        assert stop_out["ok"] is True


def _raw_http_req(host: str, port: int, raw_request: bytes, timeout: float = 5.0) -> Tuple[int, str]:
    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.sendall(raw_request)
        chunks: List[bytes] = []
        while True:
            data = sock.recv(4096)
            if not data:
                break
            chunks.append(data)
    text = b"".join(chunks).decode("utf-8", errors="replace")
    status_line = text.splitlines()[0] if text else ""
    code = int(status_line.split()[1])
    _, _, body = text.partition("\r\n\r\n")
    return code, body


def test_reverse_proxy_headers_oauth_discovery_and_local_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGY_GEMINI_BRIDGE_ROOT", str(tmp_path / "bridge_root"))
    ws = tmp_path / "ws"
    ws.mkdir()

    proxy_hdrs = {
        "Host": "demo-tunnel.trycloudflare.com",
        "X-Forwarded-Proto": "https",
        "CF-Connecting-IP": "203.0.113.10",
    }
    expected_base = "https://demo-tunnel.trycloudflare.com"

    with gw.create_gateway_server(ws, port=0, state_dir=tmp_path / "state") as srv:
        st, _, prm_raw = _http_req(srv.host, srv.port, "GET", "/.well-known/oauth-protected-resource", headers=proxy_hdrs)
        assert st == 200
        prm = json.loads(prm_raw)
        assert prm["resource"] == f"{expected_base}/mcp"
        assert prm["authorization_servers"] == [expected_base]
        assert "127.0.0.1" not in prm_raw.decode("utf-8")

        st, _, asm_raw = _http_req(srv.host, srv.port, "GET", "/.well-known/oauth-authorization-server", headers=proxy_hdrs)
        assert st == 200
        asm = json.loads(asm_raw)
        assert asm["issuer"] == expected_base
        assert asm["authorization_endpoint"] == f"{expected_base}/oauth/authorize"
        assert asm["token_endpoint"] == f"{expected_base}/oauth/token"
        assert asm["registration_endpoint"] == f"{expected_base}/oauth/register"
        assert "127.0.0.1" not in asm_raw.decode("utf-8")

        st, resp_hdrs, _ = _http_req(srv.host, srv.port, "POST", "/mcp", headers=proxy_hdrs, body=b"{}")
        assert st == 401
        www_auth = resp_hdrs.get("www-authenticate", "")
        assert f'resource_metadata="{expected_base}/.well-known/oauth-protected-resource"' in www_auth
        assert "127.0.0.1" not in www_auth

        # X-Forwarded-Host comma list + Forwarded proto=https also resolves cleanly
        xfh_hdrs = {
            "X-Forwarded-Host": "edge.example.com, internal.proxy:8080",
            "Forwarded": "for=203.0.113.10;proto=https",
        }
        st, _, prm2_raw = _http_req(srv.host, srv.port, "GET", "/.well-known/oauth-protected-resource", headers=xfh_hdrs)
        assert st == 200
        assert json.loads(prm2_raw)["resource"] == "https://edge.example.com/mcp"

        # /_local/* must STILL return 404 when proxy headers are present
        st, _, _ = _http_req(
            srv.host,
            srv.port,
            "POST",
            "/_local/pair",
            headers={**proxy_hdrs, "Authorization": f"Bearer {srv.token}"},
            body=b"{}",
        )
        assert st == 404


def test_malicious_proxy_hosts_fall_back_to_loopback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGY_GEMINI_BRIDGE_ROOT", str(tmp_path / "bridge_root"))
    ws = tmp_path / "ws"
    ws.mkdir()

    with gw.create_gateway_server(ws, port=0, state_dir=tmp_path / "state") as srv:
        loopback_base = srv.url

        # 1. Invalid X-Forwarded-Host values with @, /, spaces
        for bad_xfh in ("user@evil.example.com", "evil.example.com/path", "evil example.com"):
            st, _, raw = _http_req(
                srv.host,
                srv.port,
                "GET",
                "/.well-known/oauth-protected-resource",
                headers={"X-Forwarded-Host": bad_xfh, "X-Forwarded-Proto": "https"},
            )
            assert st == 200
            assert json.loads(raw)["resource"] == f"{loopback_base}/mcp"

        # 2. Invalid Host values with proxy headers
        for bad_host in ("user@evil.example.com", "evil.example.com/path"):
            st, _, raw = _http_req(
                srv.host,
                srv.port,
                "GET",
                "/.well-known/oauth-authorization-server",
                headers={"Host": bad_host, "X-Forwarded-Proto": "https", "CF-Connecting-IP": "203.0.113.10"},
            )
            assert st == 200
            assert json.loads(raw)["issuer"] == loopback_base

        # 3. Raw socket test for space and control-char injection in header value
        for bad_raw_hdr in (
            b"X-Forwarded-Host: evil host.com",
            b"Host: evil.com\x07bad",
            b"X-Forwarded-Host: evil.com\x00bad",
        ):
            req = (
                b"GET /.well-known/oauth-protected-resource HTTP/1.1\r\n"
                + bad_raw_hdr
                + b"\r\nX-Forwarded-Proto: https\r\nConnection: close\r\n\r\n"
            )
            st, body = _raw_http_req(srv.host, srv.port, req)
            assert st == 200
            assert json.loads(body)["resource"] == f"{loopback_base}/mcp"


def test_explicit_public_url_overrides_proxy_headers_and_cli_persists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("AGY_GEMINI_BRIDGE_ROOT", str(tmp_path / "bridge_root"))
    ws = tmp_path / "ws"
    ws.mkdir()

    with pytest.raises(ValueError):
        gw.create_gateway_server(ws, port=0, state_dir=tmp_path / "bad1", public_url="ftp://my-gw.example.ts.net")
    with pytest.raises(ValueError):
        gw.create_gateway_server(ws, port=0, state_dir=tmp_path / "bad2", public_url="https://user@my-gw.example.ts.net")
    with pytest.raises(ValueError):
        gw.create_gateway_server(ws, port=0, state_dir=tmp_path / "bad3", public_url="https://my gw.example.ts.net")

    with gw.create_gateway_server(
        ws,
        port=0,
        state_dir=tmp_path / "state",
        public_url="https://my-gw.example.ts.net/",
    ) as srv:
        spoof_hdrs = {
            "Host": "other-tunnel.trycloudflare.com",
            "X-Forwarded-Host": "attacker.example.com",
            "X-Forwarded-Proto": "http",
        }
        st, _, prm_raw = _http_req(srv.host, srv.port, "GET", "/.well-known/oauth-protected-resource", headers=spoof_hdrs)
        assert st == 200
        assert json.loads(prm_raw)["resource"] == "https://my-gw.example.ts.net/mcp"

        st, _, asm_raw = _http_req(srv.host, srv.port, "GET", "/.well-known/oauth-authorization-server", headers=spoof_hdrs)
        assert st == 200
        assert json.loads(asm_raw)["authorization_endpoint"] == "https://my-gw.example.ts.net/oauth/authorize"

        st, resp_hdrs, _ = _http_req(srv.host, srv.port, "POST", "/mcp", headers=spoof_hdrs, body=b"{}")
        assert st == 401
        assert 'resource_metadata="https://my-gw.example.ts.net/.well-known/oauth-protected-resource"' in resp_hdrs["www-authenticate"]

    # CLI --public-url validation and persistence in daemon state JSON
    assert gw.cli_main(["up", "--workspace", str(ws), "--port", "0", "--public-url", "ftp://bad.test", "--json"]) == 1
    bad_out = json.loads(capsys.readouterr().out)
    assert bad_out["ok"] is False

    assert (
        gw.cli_main(
            [
                "up",
                "--workspace",
                str(ws),
                "--port",
                "0",
                "--public-url",
                "https://my-gw.example.ts.net/",
                "--json",
            ]
        )
        == 0
    )
    up_out = json.loads(capsys.readouterr().out)
    assert up_out["ok"] is True
    assert up_out["public_url"] == "https://my-gw.example.ts.net"
    try:
        assert gw.cli_main(["status", "--json"]) == 0
        st_out = json.loads(capsys.readouterr().out)
        assert st_out["ok"] is True and st_out["public_url"] == "https://my-gw.example.ts.net"
        host_port = urlparse(st_out["url"])
        st, _, raw = _http_req(host_port.hostname or "127.0.0.1", int(host_port.port or 8787), "GET", "/.well-known/oauth-protected-resource")
        assert st == 200
        assert json.loads(raw)["resource"] == "https://my-gw.example.ts.net/mcp"
    finally:
        assert gw.cli_main(["stop", "--json"]) == 0
        capsys.readouterr()


def test_head_discovery_health_authorize_and_mcp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGY_GEMINI_BRIDGE_ROOT", str(tmp_path / "bridge_root"))
    ws = tmp_path / "ws"
    ws.mkdir()

    with gw.create_gateway_server(
        ws,
        port=0,
        state_dir=tmp_path / "state",
        public_url="https://head-gw.example.ts.net",
    ) as srv:
        json_paths = (
            "/health",
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
            "/.well-known/oauth-authorization-server",
            "/.well-known/oauth-authorization-server/mcp",
            "/.well-known/openid-configuration",
        )
        for p in json_paths:
            st, hdrs, body = _http_req(srv.host, srv.port, "HEAD", p)
            assert st == 200, f"HEAD {p} returned {st}"
            assert body == b""
            assert hdrs.get("content-type") == "application/json"
            assert hdrs.get("access-control-allow-origin") == "*"

        # HEAD /health with invalid Bearer matches GET -> 401 empty body
        st, hdrs, body = _http_req(srv.host, srv.port, "HEAD", "/health", headers={"Authorization": "Bearer wrong"})
        assert st == 401
        assert body == b""
        assert hdrs.get("content-type") == "application/json"

        # HEAD /oauth/authorize -> 200 text/html; charset=utf-8 empty body
        st, hdrs, body = _http_req(srv.host, srv.port, "HEAD", "/oauth/authorize")
        assert st == 200
        assert body == b""
        assert hdrs.get("content-type") == "text/html; charset=utf-8"
        assert hdrs.get("access-control-allow-origin") == "*"

        # HEAD /mcp unauth -> 401 with WWW-Authenticate advertising public_url
        st, hdrs, body = _http_req(srv.host, srv.port, "HEAD", "/mcp")
        assert st == 401
        assert body == b""
        assert 'resource_metadata="https://head-gw.example.ts.net/.well-known/oauth-protected-resource"' in hdrs.get("www-authenticate", "")

        # HEAD /mcp auth -> 200 with MCP-Protocol-Version
        st, hdrs, body = _http_req(srv.host, srv.port, "HEAD", "/mcp", headers={"Authorization": f"Bearer {srv.token}"})
        assert st == 200
        assert body == b""
        assert hdrs.get("mcp-protocol-version") == gw.SUPPORTED_MCP_VERSIONS[0]

        # Unknown path HEAD -> 404
        st, _, body = _http_req(srv.host, srv.port, "HEAD", "/no-such-endpoint")
        assert st == 404
        assert body == b""
