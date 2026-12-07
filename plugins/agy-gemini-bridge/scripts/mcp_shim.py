#!/usr/bin/env python3
"""Stdlib stdio-to-UDS MCP shim for agy-gemini-bridge (v3.2.0)."""
from __future__ import annotations
import concurrent.futures, contextlib, fcntl, hashlib, json, os, pathlib, re, socket, struct, subprocess, sys, threading, time, uuid
SAFE_RETRY_TOOLS = frozenset({"tools/list", "bridge_status", "bridge_doctor", "bridge_autopilot", "bridge_usage", "bridge_jobs_peek"})
PROTO_VERS = frozenset({"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"})
_SCRUB, _MAX_CL, _BAD, _PARSE_ERR = frozenset({"ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_SOURCE_METADATA"}), 16_777_216, object(), {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
SESSION_ID, _CALLER_PID = os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or uuid.uuid4().hex[:12], os.getppid()
_CTX_ENV = {k: v for k, v in os.environ.items() if k.startswith(("AGY_", "XDG_", "HTTP_", "HTTPS_", "ALL_", "NO_", "http_", "https_", "all_", "no_")) or k in ("HOME", "ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_SOURCE_METADATA")}
_STDOUT_LOCK, _STATE = threading.Lock(), {"use_cl": False, "init": False}
def safe_uds_sock_path(runtime_dir: pathlib.Path, epoch_id: str) -> pathlib.Path:
    tag = c if 0 < len(c := re.sub(r"[^A-Za-z0-9_-]", "", str(epoch_id or ""))) <= 10 else hashlib.sha256(str(epoch_id or "ep").encode()).hexdigest()[:10]
    return cand if len(str(cand := pathlib.Path(runtime_dir) / f"e_{tag}.sock").encode()) <= 95 else pathlib.Path(f"/tmp/ab-{os.getuid() if hasattr(os, 'getuid') else 0}") / f"e_{tag}.sock"
def _read_epoch(ep_file):
    with contextlib.suppress(OSError, ValueError), open(ep_file, "r", encoding="utf-8") as fh:
        return d if isinstance((d := json.load(fh)), dict) else {}
    return {}
def _uds_exchange(sock_path, env_msg, timeout=None):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s, s.makefile("rb") as rf:
        s.settimeout(float(timeout if timeout is not None else (os.environ.get("AGY_MCP_UDS_TIMEOUT") or "300.0")))
        s.connect(sock_path)
        raw = json.dumps(env_msg, ensure_ascii=False, separators=(",", ":")).encode()
        s.sendall(struct.pack("!I", len(raw)) + raw)
        if len(hdr := rf.read(4)) < 4 or (n := struct.unpack("!I", hdr)[0]) > _MAX_CL or len(body := rf.read(n)) < n:
            raise EOFError("worker EOF")
        return json.loads(body.decode())
def _ensure_worker(ep_file, lock_path, rt_dir, prev_sock=None):
    os.makedirs(rt_dir, mode=0o700, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        with contextlib.suppress(BlockingIOError):
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if not ((cur := _read_epoch(ep_file)).get("sock_path") and cur["sock_path"] != prev_sock and os.path.exists(cur["sock_path"])):
                cand = os.path.abspath(os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "..", ".."))
                root = env_r if ((env_r := os.environ.get("AGY_BRIDGE_REPO_ROOT", "").strip()) and os.path.isfile(os.path.join(env_r, "mcp_worker.py"))) else (cand if os.path.isfile(os.path.join(cand, "mcp_worker.py")) else os.path.expanduser("~/.local/share/agy-gemini-bridge"))
                eid = f"shim-{int(time.time())}-{uuid.uuid4().hex[:6]}"
                with contextlib.suppress(OSError):
                    (sp := safe_uds_sock_path(pathlib.Path(rt_dir), eid)).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                subprocess.Popen([sys.executable, "-B", os.path.join(root, "mcp_worker.py"), "--epoch", eid, "--sock", str(sp), "--active-epoch-file", ep_file, "--repo-root", root, "--write-active-epoch"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env={k: v for k, v in os.environ.items() if k not in _SCRUB}, start_new_session=True)
        for _ in range(100):
            if (d := _read_epoch(ep_file)).get("sock_path") and d["sock_path"] != prev_sock and os.path.exists(d["sock_path"]):
                return d
            time.sleep(0.03)
        return _read_epoch(ep_file)
    finally:
        os.close(fd)
def _is_safe_retry(msg):
    m, p = msg.get("method"), msg.get("params") or {}
    name, args = str(p.get("name") or ""), p.get("arguments") if isinstance(p.get("arguments"), dict) else {}
    return m in SAFE_RETRY_TOOLS or m == "ping" or (m == "tools/call" and (name in SAFE_RETRY_TOOLS or f"bridge_{name}" in SAFE_RETRY_TOOLS or (name in ("jobs", "bridge_jobs") and str(args.get("action") or "list") in ("list", "status"))))
def _write_out(payload, use_cl=None):
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    with _STDOUT_LOCK:
        sys.stdout.buffer.write((f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw) if (_STATE["use_cl"] if use_cl is None else use_cl) else (raw + b"\n"))
        sys.stdout.buffer.flush()
def _dispatch(msg, rt_dir, ep_file, lock_path, use_cl):
    m, p, has_id = (msg.get("method"), msg.get("params") or {}, "id" in msg) if (is_d := isinstance(msg, dict)) else (None, {}, False)
    ctx = {"cwd": os.getcwd(), "session_id": SESSION_ID, "caller_agy_pid": _CALLER_PID, "env": _CTX_ENV}
    if m == "notifications/cancelled":
        with contextlib.suppress(OSError):
            if (sp := _read_epoch(ep_file).get("sock_path")):
                _uds_exchange(sp, {"shim_proto": 1, "control": "cancel", "session_id": SESSION_ID, "cancel_rpc_id": p.get("requestId"), "context": ctx, "rpc": msg}, 2.0)
        return
    ep = cur if (cur := _read_epoch(ep_file)).get("sock_path") and os.path.exists(cur["sock_path"]) else _ensure_worker(ep_file, lock_path, rt_dir)
    sp, eid = ep.get("sock_path"), ep.get("epoch_id")
    for attempt in (0, 1):
        try:
            reply = _uds_exchange(sp or "", {"shim_proto": 1, "context": ctx, "rpc": msg})
            return _write_out(reply, use_cl) if (has_id and isinstance(reply, dict) and not reply.get("notification")) else None
        except (EOFError, ConnectionResetError, BrokenPipeError, OSError) as exc:
            if attempt == 0 and ((cold := isinstance(exc, (FileNotFoundError, ConnectionRefusedError))) or (is_d and _is_safe_retry(msg))):
                cold or time.sleep(0.15)
                ep = _ensure_worker(ep_file, lock_path, rt_dir, prev_sock=sp)
                sp, eid = ep.get("sock_path"), ep.get("epoch_id")
                continue
            return _write_out({"jsonrpc": "2.0", "id": msg.get("id") if is_d else None, "error": {"code": -32098, "message": "MCP_WORKER_EOF: check bridge_jobs before retry", "data": {"epoch": eid, "retriable": False}}}, use_cl) if (has_id or not is_d) else None
def _watch_epoch(ep_file):
    poll, last_mt, last_ep = max(0.05, float(os.environ.get("AGY_MCP_EPOCH_POLL_SEC") or "2.0")), None, _read_epoch(ep_file).get("epoch_id")
    while not time.sleep(poll):
        with contextlib.suppress(OSError):
            if (mt := os.stat(ep_file).st_mtime_ns) != last_mt:
                last_mt, ep_id = mt, _read_epoch(ep_file).get("epoch_id")
                if ep_id and ep_id != last_ep and last_ep is not None and _STATE["init"]:
                    _write_out({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
                last_ep = ep_id or last_ep
def _read_msg(inp):
    while (line := inp.readline()):
        if not (s := line.strip()):
            continue
        use_cl = not s.startswith((b"{", b"[")) and b":" in s and s.split(b":", 1)[0].strip().replace(b"-", b"").isalpha()
        if use_cl:
            hdrs = [s]
            while (hl := inp.readline()) not in (b"", b"\r\n", b"\n"):
                hdrs.append(hl.strip())
            vs = [v.strip() for k, _, v in (h.partition(b":") for h in hdrs) if k.strip().lower() == b"content-length"]
            if not (len(vs) == 1 and vs[0].isdigit() and 0 <= (n := int(vs[0])) <= _MAX_CL and len(s := inp.read(n)) == n):
                return _BAD, True
        with contextlib.suppress(UnicodeDecodeError, ValueError):
            return json.loads(s.decode()), use_cl
        return _BAD, use_cl
def main():
    rt_dir = os.environ.get("AGY_BRIDGE_RUNTIME_DIR") or os.path.join(os.environ.get("XDG_RUNTIME_DIR") or "/tmp", f"agy-bridge-{os.getuid() if hasattr(os, 'getuid') else 0}")
    ep_file, lock_path = os.environ.get("AGY_MCP_ACTIVE_EPOCH_FILE") or os.path.join(rt_dir, "active_epoch.json"), os.path.join(rt_dir, "worker_spawn.lock")
    threading.Thread(target=_watch_epoch, args=(ep_file,), daemon=True).start()
    with concurrent.futures.ThreadPoolExecutor(max_workers=32) as pool:
        while (frame := _read_msg(sys.stdin.buffer)) is not None:
            msg, use_cl = frame
            with _STDOUT_LOCK:
                _STATE["use_cl"] = use_cl
            if msg is _BAD:
                _write_out(_PARSE_ERR, use_cl)
            elif (m := msg.get("method") if isinstance(msg, dict) else None) == "initialize" and "id" in msg:
                req_p, _STATE["init"] = str((msg.get("params") or {}).get("protocolVersion") or ""), True
                _write_out({"jsonrpc": "2.0", "id": msg["id"], "result": {"protocolVersion": req_p if req_p in PROTO_VERS else "2024-11-05", "capabilities": {"tools": {"listChanged": True}}, "serverInfo": {"name": "agy-gemini-bridge", "version": "3.2.0"}}}, use_cl)
            elif m == "notifications/initialized":
                _STATE["init"] = True
            else:
                pool.submit(_dispatch, msg, rt_dir, ep_file, lock_path, use_cl)
if __name__ == "__main__":
    raise SystemExit(main() or 0)
