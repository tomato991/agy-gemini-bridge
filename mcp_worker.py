#!/usr/bin/env python3
"""Multi-threaded per-epoch Unix-domain-socket MCP worker for agy-gemini-bridge (v3.1.0)."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import signal
import socket
import socketserver
import struct
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional, Set, Tuple

SHIM_PROTO_VERSION = 1
MAX_UDS_FRAME_BYTES = 16 * 1024 * 1024
DEFAULT_DRAIN_TIMEOUT_S = 180.0


def safe_uds_sock_path(runtime_dir: Path, epoch_id: str) -> Path:
    """Return a <=95-byte AF_UNIX socket path, falling back to /tmp/ab-<uid> on long dirs."""
    clean = re.sub(r"[^A-Za-z0-9_-]", "", str(epoch_id or ""))
    tag = clean if 0 < len(clean) <= 10 else hashlib.sha256(str(epoch_id or "ep").encode("utf-8")).hexdigest()[:10]
    fname = f"e_{tag}.sock"
    cand = Path(runtime_dir) / fname
    if len(str(cand).encode("utf-8")) <= 95:
        return cand
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return Path(f"/tmp/ab-{uid}") / fname


def _resolve_repo_root(repo_root: Optional[Path] = None) -> Path:
    if repo_root is not None:
        return Path(repo_root).expanduser().resolve()
    env_root = os.environ.get("AGY_BRIDGE_REPO_ROOT", "").strip()
    if env_root:
        cand = Path(env_root).expanduser().resolve()
        if (cand / "plugins" / "agy-gemini-bridge" / "scripts" / "mcp_server.py").is_file():
            return cand
    return Path(__file__).resolve().parent


def _load_mcp_server(repo_root: Path) -> Any:
    root_str = str(repo_root)
    scripts_dir = repo_root / "plugins" / "agy-gemini-bridge" / "scripts"
    scripts_str = str(scripts_dir)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
    if scripts_str not in sys.path:
        sys.path.insert(0, scripts_str)
    if "mcp_server" in sys.modules:
        return sys.modules["mcp_server"]
    mcp_path = scripts_dir / "mcp_server.py"
    spec = importlib.util.spec_from_file_location("mcp_server", str(mcp_path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load mcp_server from {mcp_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["mcp_server"] = mod
    spec.loader.exec_module(mod)
    return mod


def read_active_epoch(path: Path) -> Optional[Dict[str, Any]]:
    """Read active_epoch.json safely; return None when missing or malformed."""
    try:
        raw = Path(path).read_text(encoding="utf-8")
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def write_active_epoch_atomic(path: Path, data: Dict[str, Any]) -> Path:
    """Atomically write active_epoch.json via same-directory temp file and os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.parent / f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    encoded = (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        view = memoryview(encoded)
        written = 0
        while written < len(encoded):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short write to active_epoch temp file")
            written += n
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(str(tmp_path), str(target))
    return target


def _recv_exact(sock: socket.socket, n: int) -> Optional[bytes]:
    chunks = []
    remaining = n
    while remaining > 0:
        try:
            chunk = sock.recv(remaining)
        except OSError:
            return None
        if not chunk:
            return None
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def recv_uds_msg(sock: socket.socket) -> Optional[Dict[str, Any]]:
    """Receive one 4-byte big-endian length-prefixed UTF-8 JSON object."""
    hdr = _recv_exact(sock, 4)
    if hdr is None:
        return None
    (length,) = struct.unpack("!I", hdr)
    if length == 0 or length > MAX_UDS_FRAME_BYTES:
        return None
    body = _recv_exact(sock, length)
    if body is None:
        return None
    try:
        parsed = json.loads(body.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None


def send_uds_msg(sock: socket.socket, payload: Dict[str, Any]) -> None:
    """Send one 4-byte big-endian length-prefixed UTF-8 JSON object."""
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(raw) > MAX_UDS_FRAME_BYTES:
        raise ValueError(f"UDS frame exceeds {MAX_UDS_FRAME_BYTES} bytes")
    sock.sendall(struct.pack("!I", len(raw)) + raw)


def ping_worker_sock(sock_path: Path, timeout: float = 0.5) -> bool:
    """Return True if worker UDS socket responds to a control ping within timeout."""
    path = Path(sock_path)
    if not path.exists():
        return False
    sock: Optional[socket.socket] = None
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(max(0.05, float(timeout)))
        sock.connect(str(path))
        send_uds_msg(sock, {"shim_proto": SHIM_PROTO_VERSION, "control": "ping"})
        reply = recv_uds_msg(sock)
        return bool(isinstance(reply, dict) and reply.get("ok"))
    except (OSError, ValueError):
        return False
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


class SchemaCompatAdapter:
    """N-1 backward-compatibility adapter for MCP tool names and arguments."""

    TOOL_NAME_ALIASES: Dict[str, Tuple[str, Dict[str, Any]]] = {
        "bridge_autopilot": ("autopilot", {}),
        "bridge_run": ("run", {}),
        "bridge_jobs": ("jobs", {}),
        "bridge_usage": ("usage", {}),
        "bridge_status": ("autopilot", {"action": "status"}),
        "bridge_jobs_peek": ("jobs", {"action": "list"}),
    }

    ARG_ALIASES: Dict[str, Dict[str, str]] = {
        "run": {
            "instructions": "prompt",
            "type": "task_type",
            "timeout": "timeout_seconds",
            "full_stdout": "include_full_text",
            "repo": "project",
        },
        "jobs": {
            "timeout": "timeout_seconds",
            "full_stdout": "include_full_text",
            "repo": "project",
        },
        "autopilot": {
            "warm": "warm_daemon",
            "sensitivity": "trigger_sensitivity",
        },
        "usage": {
            "since_days": "days",
        },
    }

    def __init__(self, known_schemas: Optional[Dict[str, Set[str]]] = None) -> None:
        self._known_schemas = dict(known_schemas or {})

    @classmethod
    def from_tool_definitions(cls, tool_defs: Any) -> "SchemaCompatAdapter":
        schemas: Dict[str, Set[str]] = {}
        if isinstance(tool_defs, list):
            for item in tool_defs:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "").strip()
                props = (item.get("inputSchema") or {}).get("properties") or {}
                if name and isinstance(props, dict):
                    schemas[name] = set(str(k) for k in props.keys())
        return cls(schemas)

    def adapt_rpc(self, rpc: Dict[str, Any]) -> Dict[str, Any]:
        """Return a normalized RPC dict mapping N-1 aliases and dropping unknown optional fields."""
        if not isinstance(rpc, dict) or rpc.get("method") != "tools/call":
            return rpc
        params = rpc.get("params")
        if not isinstance(params, dict):
            return rpc

        raw_name = str(params.get("name") or "").strip()
        canonical_name = raw_name
        injected_defaults: Dict[str, Any] = {}
        if raw_name in self.TOOL_NAME_ALIASES:
            canonical_name, injected_defaults = self.TOOL_NAME_ALIASES[raw_name]

        raw_args = params.get("arguments")
        if raw_args is None:
            orig_args: Dict[str, Any] = {}
        elif isinstance(raw_args, dict):
            orig_args = dict(raw_args)
        else:
            # Leave malformed non-dict arguments untouched so mcp_server returns -32602.
            if canonical_name == raw_name:
                return rpc
            new_params = dict(params)
            new_params["name"] = canonical_name
            out_rpc = dict(rpc)
            out_rpc["params"] = new_params
            return out_rpc

        adapted_args: Dict[str, Any] = dict(injected_defaults)
        aliases = self.ARG_ALIASES.get(canonical_name, {})
        for key, val in orig_args.items():
            mapped_key = aliases.get(key, key)
            if mapped_key not in adapted_args or key == mapped_key:
                adapted_args[mapped_key] = val

        allowed = self._known_schemas.get(canonical_name)
        if allowed:
            # Drop deprecated/unknown optional N-1 keys cleanly while preserving internal synthetic flag.
            keep_keys = allowed | {"synthetic"}
            adapted_args = {k: v for k, v in adapted_args.items() if k in keep_keys}

        new_params = dict(params)
        new_params["name"] = canonical_name
        new_params["arguments"] = adapted_args
        out_rpc = dict(rpc)
        out_rpc["params"] = new_params
        return out_rpc


class DrainController:
    """Coordinates graceful drain and per-request cancellation across worker threads."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._drained_cv = threading.Condition(self._lock)
        self._in_flight = 0
        self._draining = False
        self._cancel_events: Dict[Tuple[str, str], threading.Event] = {}

    @property
    def is_draining(self) -> bool:
        with self._lock:
            return self._draining

    @property
    def in_flight(self) -> int:
        with self._lock:
            return self._in_flight

    def try_enter(self) -> bool:
        with self._lock:
            if self._draining:
                return False
            self._in_flight += 1
            return True

    def leave(self) -> None:
        with self._lock:
            self._in_flight = max(0, self._in_flight - 1)
            if self._in_flight == 0:
                self._drained_cv.notify_all()

    def begin_drain(self) -> None:
        with self._lock:
            self._draining = True
            self._drained_cv.notify_all()

    def wait_drained(self, timeout_s: float) -> bool:
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        with self._lock:
            while self._in_flight > 0:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return False
                self._drained_cv.wait(timeout=rem)
            return True

    def register_request(self, session_id: str, rpc_id: Any) -> Optional[threading.Event]:
        if rpc_id is None:
            return None
        key = (str(session_id or ""), json.dumps(rpc_id, sort_keys=True))
        ev = threading.Event()
        with self._lock:
            self._cancel_events[key] = ev
        return ev

    def unregister_request(self, session_id: str, rpc_id: Any) -> None:
        if rpc_id is None:
            return
        key = (str(session_id or ""), json.dumps(rpc_id, sort_keys=True))
        with self._lock:
            self._cancel_events.pop(key, None)

    def cancel_request(self, session_id: str, rpc_id: Any) -> bool:
        if rpc_id is None:
            return False
        key = (str(session_id or ""), json.dumps(rpc_id, sort_keys=True))
        with self._lock:
            ev = self._cancel_events.get(key)
        if ev is not None:
            ev.set()
            return True
        return False


class _WorkerRequestHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        srv: WorkerServer = self.server  # type: ignore[assignment]
        env_msg = recv_uds_msg(self.request)
        if env_msg is None:
            return

        ctrl = env_msg.get("control")
        if ctrl == "ping":
            send_uds_msg(
                self.request,
                {
                    "ok": True,
                    "epoch": srv.epoch_id,
                    "pid": os.getpid(),
                    "draining": srv.drain.is_draining,
                    "in_flight": srv.drain.in_flight,
                },
            )
            return

        if ctrl == "cancel":
            session_id = str(env_msg.get("session_id") or "")
            cancel_id = env_msg.get("cancel_rpc_id")
            cancelled = srv.drain.cancel_request(session_id, cancel_id)
            send_uds_msg(self.request, {"ok": True, "cancelled": cancelled})
            return

        if not srv.drain.try_enter():
            # Closing socket without reply triggers SAFE_RETRY_TOOLS failover to the new epoch.
            return

        rpc = env_msg.get("rpc")
        raw_ctx = env_msg.get("context")
        ctx: Dict[str, Any] = dict(raw_ctx) if isinstance(raw_ctx, dict) else {}
        session_id = str(ctx.get("session_id") or "")
        rpc_id = rpc.get("id") if isinstance(rpc, dict) and "id" in rpc else None
        cancel_ev = srv.drain.register_request(session_id, rpc_id)
        if cancel_ev is not None:
            ctx["cancel_event"] = cancel_ev

        try:
            adapted_rpc = srv.adapter.adapt_rpc(rpc) if isinstance(rpc, dict) else rpc
            reply = srv.mcp_server.dispatch_rpc_request(adapted_rpc, context=ctx)
            if reply is None:
                send_uds_msg(self.request, {"ok": True, "notification": True})
            else:
                send_uds_msg(self.request, reply)
        except Exception as exc:
            if rpc_id is not None:
                send_uds_msg(
                    self.request,
                    {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "error": {"code": -32603, "message": f"Worker error: {type(exc).__name__}: {exc}"},
                    },
                )
        finally:
            srv.drain.unregister_request(session_id, rpc_id)
            srv.drain.leave()


class WorkerServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """Multi-threaded Unix-domain-socket MCP worker bound to one immutable epoch."""

    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(
        self,
        sock_path: Path,
        *,
        epoch_id: str,
        mcp_server_mod: Any,
        drain: DrainController,
        adapter: SchemaCompatAdapter,
    ) -> None:
        self.epoch_id = str(epoch_id)
        self.sock_path = Path(sock_path)
        self.mcp_server = mcp_server_mod
        self.drain = drain
        self.adapter = adapter
        super().__init__(str(self.sock_path), _WorkerRequestHandler)


    def server_bind(self) -> None:
        super().server_bind()
        try:
            os.chmod(str(self.sock_path), 0o600)
        except OSError:
            pass


def serve_worker(
    epoch_id: str,
    sock_path: Path,
    *,
    active_epoch_file: Optional[Path] = None,
    repo_root: Optional[Path] = None,
    drain_timeout_s: float = DEFAULT_DRAIN_TIMEOUT_S,
    epoch_poll_s: float = 0.5,
    write_active_epoch: bool = False,
    ready_event: Optional[threading.Event] = None,
    drain_controller: Optional[DrainController] = None,
) -> int:
    """Bind per-epoch UDS socket, serve requests concurrently, and drain cleanly on epoch switch."""
    root = _resolve_repo_root(repo_root)
    mcp_mod = _load_mcp_server(root)
    sock = Path(sock_path)
    if len(str(sock).encode("utf-8")) > 95:
        sock = safe_uds_sock_path(sock.parent, epoch_id)
    sock.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(str(sock.parent), 0o700)
    except OSError:
        pass

    if os.path.lexists(sock):
        if ping_worker_sock(sock, timeout=0.2):
            raise RuntimeError(f"Active worker already listening on {sock}")
        sock.unlink()

    drain = drain_controller or DrainController()
    adapter = SchemaCompatAdapter.from_tool_definitions(getattr(mcp_mod, "TOOL_DEFINITIONS", []))
    server = WorkerServer(
        sock,
        epoch_id=epoch_id,
        mcp_server_mod=mcp_mod,
        drain=drain,
        adapter=adapter,
    )
    try:
        os.chmod(str(sock), 0o600)
    except OSError:
        pass

    shutdown_once = threading.Event()

    def _trigger_shutdown() -> None:
        drain.begin_drain()
        if not shutdown_once.is_set():
            shutdown_once.set()
            threading.Thread(target=server.shutdown, daemon=True).start()

    if write_active_epoch and active_epoch_file is not None:
        write_active_epoch_atomic(
            active_epoch_file,
            {
                "epoch_id": epoch_id,
                "sock_path": str(sock),
                "pid": os.getpid(),
                "server_version": getattr(mcp_mod, "SERVER_VERSION", "3.1.0"),
                "started_at": time.time(),
            },
        )

    if threading.current_thread() is threading.main_thread():
        def _on_signal(signum: int, _frame: Any) -> None:
            _trigger_shutdown()

        if hasattr(signal, "SIGUSR1"):
            signal.signal(signal.SIGUSR1, _on_signal)
        signal.signal(signal.SIGTERM, _on_signal)

    stop_watch = threading.Event()
    if active_epoch_file is not None:
        epoch_file_path = Path(active_epoch_file)

        def _watch_active_epoch() -> None:
            saw_self = write_active_epoch
            poll = max(0.05, float(epoch_poll_s))
            while not stop_watch.wait(poll):
                if drain.is_draining:
                    _trigger_shutdown()
                    break
                cur = read_active_epoch(epoch_file_path)
                if not isinstance(cur, dict):
                    continue
                cur_epoch = str(cur.get("epoch_id") or "").strip()
                if cur_epoch == epoch_id:
                    saw_self = True
                elif saw_self and cur_epoch:
                    _trigger_shutdown()
                    break

        threading.Thread(target=_watch_active_epoch, daemon=True).start()

    if ready_event is not None:
        ready_event.set()

    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        stop_watch.set()
        drain.begin_drain()
        drain.wait_drained(drain_timeout_s)
        server.server_close()
        try:
            if os.path.lexists(sock):
                sock.unlink()
        except OSError:
            pass
    return 0


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description="agy-gemini-bridge per-epoch UDS MCP worker")
    parser.add_argument("--epoch", required=True, help="Immutable epoch identifier")
    parser.add_argument("--sock", required=True, help="Per-epoch Unix domain socket path")
    parser.add_argument("--active-epoch-file", default=None, help="Path to active_epoch.json")
    parser.add_argument("--repo-root", default=None, help="Repository root containing mcp_server.py")
    parser.add_argument(
        "--drain-timeout",
        type=float,
        default=float(os.environ.get("AGY_MCP_DRAIN_TIMEOUT_SEC") or DEFAULT_DRAIN_TIMEOUT_S),
        help="Graceful drain timeout in seconds",
    )
    parser.add_argument(
        "--epoch-poll",
        type=float,
        default=float(os.environ.get("AGY_MCP_EPOCH_POLL_SEC") or 0.5),
        help="Active epoch file poll interval in seconds",
    )
    parser.add_argument(
        "--write-active-epoch",
        action="store_true",
        default=False,
        help="Atomically write active_epoch.json immediately after binding the socket",
    )
    args = parser.parse_args(argv)
    return serve_worker(
        args.epoch,
        Path(args.sock),
        active_epoch_file=Path(args.active_epoch_file) if args.active_epoch_file else None,
        repo_root=Path(args.repo_root) if args.repo_root else None,
        drain_timeout_s=args.drain_timeout,
        epoch_poll_s=args.epoch_poll,
        write_active_epoch=bool(args.write_active_epoch),
    )


if __name__ == "__main__":
    raise SystemExit(main())
