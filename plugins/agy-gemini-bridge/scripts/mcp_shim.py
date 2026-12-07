#!/usr/bin/env python3
"""Frozen <=120-LOC stdlib stdio-to-UDS MCP shim for agy-gemini-bridge (v3.2.0)."""
from __future__ import annotations
import fcntl, hashlib, json, os, pathlib, re, socket, struct, subprocess, sys, threading, time
SAFE_RETRY_TOOLS = frozenset({"tools/list", "bridge_status", "bridge_doctor", "bridge_autopilot", "bridge_usage", "bridge_jobs_peek"})
PROTO_VERS = frozenset({"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"})
def _u4():
    b = bytearray(os.urandom(16)); b[6] = (b[6] & 0x0F) | 0x40; b[8] = (b[8] & 0x3F) | 0x80; return b.hex()
SESSION_ID = os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or _u4()[:12]
_CTX_ENV = {k: v for k, v in os.environ.items() if k.startswith(("AGY_", "XDG_", "HTTP_", "HTTPS_", "ALL_", "NO_", "http_", "https_", "all_", "no_")) or k in ("HOME", "ANTIGRAVITY_CONVERSATION_ID")}
_STDOUT_LOCK, _STATE = threading.Lock(), {"use_cl": False, "init": False}
def safe_uds_sock_path(runtime_dir: pathlib.Path, epoch_id: str) -> pathlib.Path:
    clean = re.sub(r"[^A-Za-z0-9_-]", "", str(epoch_id or "")); tag = clean if 0 < len(clean) <= 10 else hashlib.sha256(str(epoch_id or "ep").encode("utf-8")).hexdigest()[:10]
    fname = f"e_{tag}.sock"; cand = pathlib.Path(runtime_dir) / fname; return cand if len(str(cand).encode("utf-8")) <= 95 else pathlib.Path(f"/tmp/ab-{os.getuid() if hasattr(os, 'getuid') else 0}") / fname
def _read_exact(inp, n):
    buf = bytearray()
    while len(buf) < n and (ch := inp.read(n - len(buf))): buf.extend(ch)
    return bytes(buf)
def _read_epoch(ep_file):
    try:
        with open(ep_file, "r", encoding="utf-8") as fh: return d if isinstance((d := json.load(fh)), dict) else {}
    except (OSError, ValueError): return {}
def _uds_exchange(sock_path, env_msg, timeout=None):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(float(timeout if timeout is not None else (os.environ.get("AGY_MCP_UDS_TIMEOUT") or "300.0"))); sock.connect(sock_path)
        raw = json.dumps(env_msg, ensure_ascii=False, separators=(",", ":")).encode("utf-8"); sock.sendall(struct.pack("!I", len(raw)) + raw)
        buf, need = bytearray(), 4
        while len(buf) < need:
            ch = sock.recv(max(need - len(buf), 65536 if need > 4 else 4))
            if not ch: raise EOFError("worker EOF")
            buf.extend(ch)
            if need == 4 and len(buf) >= 4: need = 4 + struct.unpack("!I", bytes(buf[:4]))[0]
        return json.loads(bytes(buf[4:need]).decode("utf-8"))
def _ensure_worker(ep_file, lock_path, rt_dir, prev_sock=None):
    os.makedirs(rt_dir, mode=0o700, exist_ok=True); fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB); cur = _read_epoch(ep_file)
            if not (cur.get("sock_path") and cur.get("sock_path") != prev_sock and os.path.exists(cur["sock_path"])):
                env_r, cand = os.environ.get("AGY_BRIDGE_REPO_ROOT", "").strip(), os.path.abspath(os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "..", ".."))
                root = env_r if (env_r and os.path.isfile(os.path.join(env_r, "mcp_worker.py"))) else (cand if os.path.isfile(os.path.join(cand, "mcp_worker.py")) else os.path.expanduser("~/.local/share/agy-gemini-bridge"))
                eid = f"shim-{int(time.time())}-{_u4()[:6]}"; sp = safe_uds_sock_path(pathlib.Path(rt_dir), eid)
                try: sp.parent.mkdir(parents=True, exist_ok=True); os.chmod(str(sp.parent), 0o700)
                except OSError: pass
                subprocess.Popen([sys.executable, "-B", os.path.join(root, "mcp_worker.py"), "--epoch", eid, "--sock", str(sp), "--active-epoch-file", ep_file, "--repo-root", root, "--write-active-epoch"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        except BlockingIOError: pass
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            d = _read_epoch(ep_file)
            if d.get("sock_path") and d.get("sock_path") != prev_sock and os.path.exists(d["sock_path"]): return d
            time.sleep(0.03)
        return _read_epoch(ep_file)
    finally: os.close(fd)
def _is_safe_retry(msg):
    m, p = msg.get("method"), msg.get("params") or {}
    if m in SAFE_RETRY_TOOLS or m == "ping": return True
    name, args = str(p.get("name") or ""), p.get("arguments") if isinstance(p.get("arguments"), dict) else {}
    return m == "tools/call" and (name in SAFE_RETRY_TOOLS or f"bridge_{name}" in SAFE_RETRY_TOOLS or (name in ("jobs", "bridge_jobs") and str(args.get("action") or "list") in ("list", "status")))
def _write_out(payload):
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with _STDOUT_LOCK: sys.stdout.buffer.write((f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw) if _STATE["use_cl"] else (raw + b"\n")); sys.stdout.buffer.flush()
def _dispatch(msg, rt_dir, ep_file, lock_path):
    m, p, ctx = msg.get("method"), msg.get("params") or {}, {"cwd": os.getcwd(), "session_id": SESSION_ID, "env": _CTX_ENV}
    if m == "notifications/cancelled":
        try:
            if (sp := _read_epoch(ep_file).get("sock_path")): _uds_exchange(sp, {"shim_proto": 1, "control": "cancel", "session_id": SESSION_ID, "cancel_rpc_id": p.get("requestId"), "context": ctx, "rpc": msg}, 2.0)
        except OSError: pass
        return
    ep = _read_epoch(ep_file)
    if not ep.get("sock_path") or not os.path.exists(ep["sock_path"]): ep = _ensure_worker(ep_file, lock_path, rt_dir)
    sp, eid, env_msg = ep.get("sock_path"), ep.get("epoch_id"), {"shim_proto": 1, "context": ctx, "rpc": msg}
    for attempt in (0, 1):
        try:
            reply = _uds_exchange(sp or "", env_msg)
            if "id" in msg and isinstance(reply, dict) and not reply.get("notification"): _write_out(reply)
            return
        except (EOFError, ConnectionResetError, BrokenPipeError, OSError) as exc:
            cold = isinstance(exc, (FileNotFoundError, ConnectionRefusedError))
            if attempt == 0 and (cold or _is_safe_retry(msg)):
                if not cold: time.sleep(0.15)
                ep = _ensure_worker(ep_file, lock_path, rt_dir, prev_sock=sp); sp, eid = ep.get("sock_path"), ep.get("epoch_id"); continue
            if "id" in msg: _write_out({"jsonrpc": "2.0", "id": msg.get("id"), "error": {"code": -32098, "message": "MCP_WORKER_EOF: check bridge_jobs before retry", "data": {"epoch": eid, "retriable": False}}})
            return
def _watch_epoch(ep_file):
    poll, last_mt, last_ep = max(0.05, float(os.environ.get("AGY_MCP_EPOCH_POLL_SEC") or "2.0")), None, _read_epoch(ep_file).get("epoch_id")
    while not time.sleep(poll):
        try: mt = os.stat(ep_file).st_mtime_ns
        except OSError: continue
        if mt != last_mt:
            last_mt, ep_id = mt, _read_epoch(ep_file).get("epoch_id")
            if ep_id and ep_id != last_ep:
                prev, last_ep = last_ep, ep_id
                if prev is not None and _STATE["init"]: _write_out({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
def main():
    uid = os.getuid() if hasattr(os, "getuid") else 0; rt_dir = os.environ.get("AGY_BRIDGE_RUNTIME_DIR") or (os.path.join(os.environ["XDG_RUNTIME_DIR"], f"agy-bridge-{uid}") if os.environ.get("XDG_RUNTIME_DIR") else f"/tmp/agy-bridge-{uid}")
    ep_file, lock_path = os.environ.get("AGY_MCP_ACTIVE_EPOCH_FILE") or os.path.join(rt_dir, "active_epoch.json"), os.path.join(rt_dir, "worker_spawn.lock"); threading.Thread(target=_watch_epoch, args=(ep_file,), daemon=True).start(); inp, pending = sys.stdin.buffer, []
    while True:
        line = inp.readline()
        if not line: break
        s = line.strip()
        if not s: continue
        if s.lower().startswith(b"content-length:"):
            n = int(s.split(b":", 1)[1].strip())
            while inp.readline() not in (b"", b"\r\n", b"\n"): pass
            raw, _STATE["use_cl"] = _read_exact(inp, n), True
        else: raw, _STATE["use_cl"] = s, False
        try: msg = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError): _write_out({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}); continue
        m = msg.get("method") if isinstance(msg, dict) else None
        if m == "initialize" and "id" in msg:
            req_p, _STATE["init"] = str((msg.get("params") or {}).get("protocolVersion") or ""), True; _write_out({"jsonrpc": "2.0", "id": msg["id"], "result": {"protocolVersion": req_p if req_p in PROTO_VERS else "2024-11-05", "capabilities": {"tools": {"listChanged": True}}, "serverInfo": {"name": "agy-gemini-bridge", "version": "3.2.0"}}})
        elif m == "notifications/initialized": _STATE["init"] = True
        else: t = threading.Thread(target=_dispatch, args=(msg, rt_dir, ep_file, lock_path), daemon=True); t.start(); pending = [p for p in pending if p.is_alive()] + [t]
    for t in pending: t.join(timeout=180.0)
if __name__ == "__main__": raise SystemExit(main() or 0)
