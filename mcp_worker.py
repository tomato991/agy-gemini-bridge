#!/usr/bin/env python3
"""Multi-threaded per-epoch Unix-domain-socket MCP worker for agy-gemini-bridge (v3.2.0)."""
from __future__ import annotations
import argparse, contextlib, importlib.util, json, os, signal, socket, socketserver, sys, threading, time
from pathlib import Path

SHIM_PROTO_VERSION, MAX_UDS_FRAME_BYTES, DEFAULT_DRAIN_TIMEOUT_S = 1, 16 * 1024 * 1024, 180.0
_UDS_OPS = frozenset({"bridge_ask", "bridge_digest", "bridge_jobs", "bridge_fanout"})

def _resolve_repo_root(repo_root=None):
    if repo_root is not None:
        return Path(repo_root).expanduser().resolve()
    if (er := os.environ.get("AGY_BRIDGE_REPO_ROOT", "").strip()) and ((c := Path(er).expanduser().resolve()) / "plugins/agy-gemini-bridge/scripts/mcp_server.py").is_file():
        return c
    return Path(__file__).resolve().parent

def _bu(repo_root=None):
    (rs := str(_resolve_repo_root(repo_root))) in sys.path or sys.path.insert(0, rs)
    import _bridge_util
    return _bridge_util

safe_uds_sock_path = lambda runtime_dir, epoch_id: _bu().safe_uds_sock_path(runtime_dir, epoch_id)
recv_uds_msg = lambda sock: _bu().uds_read_frame(sock, MAX_UDS_FRAME_BYTES)
send_uds_msg = lambda sock, payload: _bu().uds_write_frame(sock, payload, MAX_UDS_FRAME_BYTES)

def _load_mcp_server(repo_root):
    sdir = repo_root / "plugins" / "agy-gemini-bridge" / "scripts"
    for p in (str(repo_root), str(sdir)):
        p in sys.path or sys.path.insert(0, p)
    if "mcp_server" in sys.modules:
        return sys.modules["mcp_server"]
    if (spec := importlib.util.spec_from_file_location("mcp_server", str(sdir / "mcp_server.py"))) is None or spec.loader is None:
        raise RuntimeError(f"Unable to load mcp_server from {sdir / 'mcp_server.py'}")
    sys.modules["mcp_server"] = mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

def read_active_epoch(path):
    with contextlib.suppress(OSError, UnicodeDecodeError, json.JSONDecodeError):
        return data if isinstance(data := json.loads(Path(path).read_text(encoding="utf-8")), dict) else None

def write_active_epoch_atomic(path, data):
    _bu()._atomic_write_json(target := Path(path), data, mode=0o600, fsync=True)
    return target

def ping_worker_sock(sock_path, timeout=0.5):
    if Path(sock_path).exists():
        with contextlib.suppress(OSError, ValueError), socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(max(0.05, float(timeout)))
            s.connect(str(sock_path))
            send_uds_msg(s, {"shim_proto": SHIM_PROTO_VERSION, "control": "ping"})
            return bool(isinstance(rep := recv_uds_msg(s), dict) and rep.get("ok"))
    return False

class SchemaCompatAdapter:
    """N-1 backward-compatibility adapter for MCP tool names and arguments."""
    TOOL_NAME_ALIASES = {"bridge_autopilot": ("autopilot", {}), "bridge_run": ("run", {}), "bridge_jobs": ("jobs", {}), "bridge_usage": ("usage", {}), "bridge_status": ("autopilot", {"action": "status"}), "bridge_jobs_peek": ("jobs", {"action": "list"})}
    ARG_ALIASES = {"run": {"instructions": "prompt", "type": "task_type", "timeout": "timeout_seconds", "full_stdout": "include_full_text", "repo": "project"}, "jobs": {"timeout": "timeout_seconds", "full_stdout": "include_full_text", "repo": "project"}, "autopilot": {"warm": "warm_daemon", "sensitivity": "trigger_sensitivity"}, "usage": {"since_days": "days"}}
    def __init__(self, known_schemas=None):
        self._known_schemas = dict(known_schemas or {})
    @classmethod
    def from_tool_definitions(cls, tool_defs):
        return cls({n: {str(k) for k in props} for it in (tool_defs if isinstance(tool_defs, list) else ()) if isinstance(it, dict) and (n := str(it.get("name") or "").strip()) and isinstance(props := (it.get("inputSchema") or {}).get("properties") or {}, dict)})
    def adapt_rpc(self, rpc):
        if not isinstance(rpc, dict) or rpc.get("method") != "tools/call" or not isinstance(params := rpc.get("params"), dict):
            return rpc
        cname, injected = self.TOOL_NAME_ALIASES.get(rname := str(params.get("name") or "").strip(), (rname, {}))
        if (rargs := params.get("arguments")) is not None and not isinstance(rargs, dict):
            return rpc if cname == rname else {**rpc, "params": {**params, "name": cname}}
        adapted, aliases = dict(injected), self.ARG_ALIASES.get(cname, {})
        for k, v in (rargs or {}).items():
            if (mk := aliases.get(k, k)) not in adapted or k == mk:
                adapted[mk] = v
        if allowed := self._known_schemas.get(cname):
            adapted = {k: v for k, v in adapted.items() if k in (allowed | {"synthetic"})}
        return {**rpc, "params": {**params, "name": cname, "arguments": adapted}}

class DrainController:
    """Coordinates graceful drain and per-request cancellation across worker threads."""
    def __init__(self):
        self._lock = threading.Lock()
        self._cv = threading.Condition(self._lock)
        self._in_flight, self._draining, self._cancel_events = 0, False, {}
    is_draining = property(lambda s: s._get("_draining"))
    in_flight = property(lambda s: s._get("_in_flight"))
    def _get(self, attr):
        with self._lock:
            return getattr(self, attr)
    def try_enter(self):
        with self._lock:
            if self._draining:
                return False
            self._in_flight += 1
            return True
    def leave(self):
        with self._lock:
            self._in_flight = max(0, self._in_flight - 1)
            self._in_flight == 0 and self._cv.notify_all()
    def begin_drain(self):
        with self._lock:
            self._draining = True
            self._cv.notify_all()
    def wait_drained(self, timeout_s):
        dl = time.monotonic() + max(0.0, float(timeout_s))
        with self._lock:
            while self._in_flight > 0:
                if (rem := dl - time.monotonic()) <= 0:
                    return False
                self._cv.wait(timeout=rem)
            return True
    _req_key = staticmethod(lambda sid, rid: None if rid is None else (str(sid or ""), json.dumps(rid, sort_keys=True)))
    def register_request(self, sid, rpc_id):
        if (k := self._req_key(sid, rpc_id)) is not None:
            with self._lock:
                ev = self._cancel_events[k] = threading.Event()
            return ev
    def unregister_request(self, sid, rpc_id):
        if (k := self._req_key(sid, rpc_id)) is not None:
            with self._lock:
                self._cancel_events.pop(k, None)
    def cancel_request(self, sid, rpc_id):
        if (k := self._req_key(sid, rpc_id)) is not None:
            with self._lock:
                ev = self._cancel_events.get(k)
            return bool(ev and (ev.set() or True))
        return False

class _WorkerRequestHandler(socketserver.BaseRequestHandler):
    def handle(self):
        srv = self.server
        if (em := recv_uds_msg(self.request)) is None:
            return
        if (ctrl := em.get("control")) in ("ping", "cancel"):
            return send_uds_msg(self.request, {"ok": True, "epoch": srv.epoch_id, "pid": os.getpid(), "draining": srv.drain.is_draining, "in_flight": srv.drain.in_flight} if ctrl == "ping" else {"ok": True, "cancelled": srv.drain.cancel_request(str(em.get("session_id") or ""), em.get("cancel_rpc_id"))})
        if not srv.drain.try_enter():
            return
        rpc = {"jsonrpc": "2.0", "id": em.get("id", 1), "method": f"uds/{ctrl}", "params": em.get("params") if isinstance(em.get("params"), dict) else {}} if ctrl in _UDS_OPS else em.get("rpc")
        ctx = dict(rc) if isinstance(rc := em.get("context"), dict) else {}
        sid, rid = str(ctx.get("session_id") or ""), (rpc.get("id") if isinstance(rpc, dict) and "id" in rpc else None)
        if (cev := srv.drain.register_request(sid, rid)) is not None:
            ctx["cancel_event"] = cev
        try:
            rep = srv.mcp_server.dispatch_rpc_request(srv.adapter.adapt_rpc(rpc) if isinstance(rpc, dict) else rpc, context=ctx)
            send_uds_msg(self.request, {"ok": True, "notification": True} if rep is None else rep)
        except Exception as exc:
            rid is not None and send_uds_msg(self.request, {"jsonrpc": "2.0", "id": rid, "error": {"code": -32603, "message": f"Worker error: {type(exc).__name__}: {exc}"}})
        finally:
            srv.drain.unregister_request(sid, rid)
            srv.drain.leave()

class WorkerServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads, allow_reuse_address, request_queue_size = True, True, 64
    def __init__(self, sock_path, *, epoch_id, mcp_server_mod, drain, adapter):
        self.epoch_id, self.sock_path, self.mcp_server, self.drain, self.adapter = str(epoch_id), Path(sock_path), mcp_server_mod, drain, adapter
        super().__init__(str(self.sock_path), _WorkerRequestHandler)
    def server_bind(self):
        super().server_bind()
        with contextlib.suppress(OSError):
            os.chmod(str(self.sock_path), 0o600)

def serve_worker(epoch_id, sock_path, *, active_epoch_file=None, repo_root=None, drain_timeout_s=DEFAULT_DRAIN_TIMEOUT_S, epoch_poll_s=0.5, write_active_epoch=False, ready_event=None, drain_controller=None):
    mcp_mod, sock = _load_mcp_server(_resolve_repo_root(repo_root)), Path(sock_path)
    if len(str(sock).encode("utf-8")) > 95:
        sock = safe_uds_sock_path(sock.parent, epoch_id)
    sock.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.path.lexists(sock):
        if ping_worker_sock(sock, timeout=0.2):
            raise RuntimeError(f"Active worker already listening on {sock}")
        sock.unlink()
    drain = drain_controller or DrainController()
    srv = WorkerServer(sock, epoch_id=epoch_id, mcp_server_mod=mcp_mod, drain=drain, adapter=SchemaCompatAdapter.from_tool_definitions(getattr(mcp_mod, "TOOL_DEFINITIONS", [])))
    once, stop_w = threading.Event(), threading.Event()
    def _stop():
        drain.begin_drain()
        once.is_set() or (once.set(), threading.Thread(target=srv.shutdown, daemon=True).start())
    write_active_epoch and active_epoch_file and write_active_epoch_atomic(active_epoch_file, {"epoch_id": epoch_id, "sock_path": str(sock), "pid": os.getpid(), "server_version": getattr(mcp_mod, "SERVER_VERSION", "3.2.0"), "started_at": time.time()})
    if threading.current_thread() is threading.main_thread():
        for sig in ([signal.SIGUSR1] if hasattr(signal, "SIGUSR1") else []) + [signal.SIGTERM]:
            signal.signal(sig, lambda _s, _f: _stop())
    if active_epoch_file is not None:
        ef = Path(active_epoch_file)
        def _watch():
            saw, poll = write_active_epoch, max(0.05, float(epoch_poll_s))
            while not stop_w.wait(poll):
                if drain.is_draining or ((ce := str((cur.get("epoch_id") if isinstance(cur := read_active_epoch(ef), dict) else "") or "").strip()) and ce != epoch_id and saw):
                    return _stop()
                saw = saw or (ce == epoch_id)
        threading.Thread(target=_watch, daemon=True).start()
    ready_event and ready_event.set()
    try:
        srv.serve_forever(poll_interval=0.2)
    finally:
        stop_w.set()
        drain.begin_drain()
        drain.wait_drained(drain_timeout_s)
        srv.server_close()
        Path(sock).unlink(missing_ok=True)
    return 0

def main(argv=None):
    p = argparse.ArgumentParser(description="agy-gemini-bridge per-epoch UDS MCP worker")
    for flag, kw in (("--epoch", {"required": True}), ("--sock", {"required": True}), ("--active-epoch-file", {"default": None}), ("--repo-root", {"default": None}), ("--drain-timeout", {"type": float, "default": float(os.environ.get("AGY_MCP_DRAIN_TIMEOUT_SEC") or DEFAULT_DRAIN_TIMEOUT_S)}), ("--epoch-poll", {"type": float, "default": float(os.environ.get("AGY_MCP_EPOCH_POLL_SEC") or 0.5)}), ("--write-active-epoch", {"action": "store_true", "default": False})):
        p.add_argument(flag, **kw)
    a = p.parse_args(argv)
    return serve_worker(a.epoch, Path(a.sock), active_epoch_file=Path(a.active_epoch_file) if a.active_epoch_file else None, repo_root=Path(a.repo_root) if a.repo_root else None, drain_timeout_s=a.drain_timeout, epoch_poll_s=a.epoch_poll, write_active_epoch=bool(a.write_active_epoch))

if __name__ == "__main__":
    raise SystemExit(main())
