#!/usr/bin/env python3
"""Zero-downtime hot-upgrade and XDG path resolution for agy-gemini-bridge (v3.2.0)."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import py_compile
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Sequence, Tuple

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from _bridge_util import uuid4_hex  # noqa: E402
from mcp_worker import ping_worker_sock, read_active_epoch, safe_uds_sock_path, write_active_epoch_atomic  # noqa: E402

UPGRADE_OPS_VERSION, _PING_BUDGET_S = "3.2.0", 0.5
_SERVER_VERSION_RE = re.compile(r"""^SERVER_VERSION\s*=\s*["']([^"']+)["']""", re.MULTILINE)
_PYPROJECT_VERSION_RE = re.compile(r"""^version\s*=\s*["']([^"']+)["']""", re.MULTILINE)

class UpgradeError(Exception):
    """Controlled error raised during upgrade pre-gates, git pull, or worker staging."""

def _resolve_server_version(repo_root: Path) -> str:
    for path, pat in ((repo_root / "plugins" / "agy-gemini-bridge" / "scripts" / "mcp_server.py", _SERVER_VERSION_RE), (repo_root / "pyproject.toml", _PYPROJECT_VERSION_RE)):
        if path.is_file():
            with contextlib.suppress(OSError):
                m = pat.search(path.read_text(encoding="utf-8", errors="replace"))
                if m and m.group(1).strip():
                    return m.group(1).strip()
    return UPGRADE_OPS_VERSION

def resolve_xdg_paths(env: Optional[Mapping[str, str]] = None) -> Dict[str, Path]:
    """Resolve repo_root, XDG config/state/data/runtime dirs, and hot-MCP IPC paths."""
    env_map = env if env is not None else os.environ
    home = Path(env_map.get("HOME") or os.path.expanduser("~")).expanduser().resolve()
    uid, here = os.getuid() if hasattr(os, "getuid") else 0, Path(__file__).resolve().parent
    get = lambda k: str(env_map.get(k) or "").strip()
    sub = lambda k, fb: Path(get(k)).expanduser() / "agy-gemini-bridge" if get(k) else fb
    repo_root = Path(get("AGY_BRIDGE_REPO_ROOT")).expanduser().resolve() if get("AGY_BRIDGE_REPO_ROOT") else (here if ((here / "mcp_worker.py").is_file() or (here / "bridge.py").is_file()) else (home / ".local" / "share" / "agy-gemini-bridge").resolve())
    rt_dir = Path(get("AGY_BRIDGE_RUNTIME_DIR")).expanduser() if get("AGY_BRIDGE_RUNTIME_DIR") else (Path(get("XDG_RUNTIME_DIR")).expanduser() / f"agy-bridge-{uid}" if get("XDG_RUNTIME_DIR") else Path("/tmp") / f"agy-bridge-{uid}")
    return {
        "repo_root": repo_root, "config_dir": sub("XDG_CONFIG_HOME", home / ".config" / "agy-gemini-bridge"),
        "state_dir": sub("XDG_STATE_HOME", home / ".local" / "state" / "agy-gemini-bridge"),
        "data_dir": sub("XDG_DATA_HOME", home / ".local" / "share" / "agy-gemini-bridge"),
        "runtime_dir": rt_dir, "active_epoch_path": Path(get("AGY_MCP_ACTIVE_EPOCH_FILE")).expanduser() if get("AGY_MCP_ACTIVE_EPOCH_FILE") else rt_dir / "active_epoch.json",
        "worker_spawn_lock": rt_dir / "worker_spawn.lock", "legacy_config_dir": home / ".config" / "agy-gemini-bridge", "legacy_data_dir": home / ".local" / "share" / "agy-gemini-bridge",
    }

def _git_cmd(repo_root: Path, *git_args: str, timeout: float = 30.0) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo_root), *git_args], capture_output=True, text=True, timeout=timeout, check=False)

def _run_pre_gate(repo_root: Path) -> Tuple[bool, str]:
    targets = [repo_root / p for p in ("mcp_worker.py", "upgrade_ops.py", "dx_ops.py", "plugins/agy-gemini-bridge/scripts/mcp_server.py", "plugins/agy-gemini-bridge/scripts/mcp_shim.py", "_bridge_util.py", "bridge.py", "autopilot.py", "guard_ops.py", "web_relay.py") if (repo_root / p).is_file()]
    with tempfile.TemporaryDirectory(prefix="agy_pycompile_") as tmpdir:
        for idx, path in enumerate(targets):
            try:
                py_compile.compile(str(path), cfile=os.path.join(tmpdir, f"m{idx}.pyc"), doraise=True)
            except py_compile.PyCompileError as exc:
                return False, f"py_compile failed for {path.name}: {exc.msg}"
    mcp_srv = repo_root / "plugins" / "agy-gemini-bridge" / "scripts" / "mcp_server.py"
    if mcp_srv.is_file() and (repo_root / "mcp_worker.py").is_file():
        smoke = "import importlib.util, sys; sys.path.insert(0, sys.argv[1]); s = importlib.util.spec_from_file_location('mcp_server', sys.argv[2]); m = importlib.util.module_from_spec(s); s.loader.exec_module(m); assert isinstance(m.TOOL_DEFINITIONS, list) and len(m.TOOL_DEFINITIONS) >= 1 and callable(m.dispatch_rpc_request); import mcp_worker; assert hasattr(mcp_worker, 'SchemaCompatAdapter')"
        proc = subprocess.run([sys.executable, "-B", "-c", smoke, str(repo_root), str(mcp_srv)], capture_output=True, text=True, timeout=15.0, check=False)
        if proc.returncode != 0:
            return False, f"smoke pre-gate failed: {(proc.stderr or proc.stdout or f'exit={proc.returncode}').strip()}"
    return True, "py_compile + smoke ok"

def _signal_previous_worker(prev_pid: Any) -> bool:
    with contextlib.suppress(TypeError, ValueError, OSError):
        pid_int = int(prev_pid)
        if pid_int > 0 and pid_int != os.getpid():
            os.kill(pid_int, getattr(signal, "SIGUSR1", signal.SIGTERM))
            return True
    return False

def format_upgrade_human_summary(report: Mapping[str, Any]) -> str:
    """Format concise human-readable summary for an upgrade report."""
    keys = ("repo_root", "prev_head", "new_head", "epoch_id", "sock_path", "ping_ms", "rolled_back", *(("error",) if report.get("error") else ()))
    return "\n".join([f"agy-bridge upgrade ({report.get('status', 'UNKNOWN')}, v{UPGRADE_OPS_VERSION})", *(f"  {k:<12}: {report.get(k)}" for k in keys)]) + "\n"

def _finalize_res(res: Dict[str, Any], json_output: bool) -> Dict[str, Any]:
    if not json_output:
        res["human_summary"] = format_upgrade_human_summary(res)
    return res

def _fail_upgrade(root: Path, prev_head: str, new_head: str, pulled: bool, detail: str, json_output: bool, **extra: Any) -> Dict[str, Any]:
    rolled_back = bool(pulled and prev_head and prev_head != "nogit" and _git_cmd(root, "reset", "--hard", prev_head).returncode == 0)
    return _finalize_res({"ok": False, "status": "ROLLED_BACK" if rolled_back else "ERROR", "repo_root": str(root), "prev_head": prev_head, "new_head": new_head, "rolled_back": rolled_back, "error": detail, **extra}, json_output)

def _stage_worker(root: Path, runtime_dir: Path, active_epoch_path: Path, epoch_id: str, sock_path: Path, env: Optional[Mapping[str, str]]) -> Tuple[Optional[subprocess.Popen], Optional[float], str]:
    for d in (runtime_dir, sock_path.parent):
        d.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(str(d), 0o700)
    child_env = {**os.environ, **({k: str(v) for k, v in env.items()} if env is not None else {}), "AGY_BRIDGE_REPO_ROOT": str(root), "AGY_BRIDGE_RUNTIME_DIR": str(runtime_dir), "AGY_MCP_ACTIVE_EPOCH_FILE": str(active_epoch_path)}
    cmd = [sys.executable, "-B", str(root / "mcp_worker.py"), "--epoch", epoch_id, "--sock", str(sock_path), "--active-epoch-file", str(active_epoch_path), "--repo-root", str(root)]
    err_log = runtime_dir / f"worker_{epoch_id}.stderr.log"
    with err_log.open("wb") as fh:
        proc = subprocess.Popen(cmd, env=child_env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=fh, start_new_session=True)
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and proc.poll() is None:
        if os.path.exists(sock_path):
            t0 = time.perf_counter()
            if ping_worker_sock(sock_path, timeout=_PING_BUDGET_S):
                ms = round((time.perf_counter() - t0) * 1000.0, 2)
                if ms <= (_PING_BUDGET_S * 1000.0):
                    with contextlib.suppress(OSError):
                        err_log.unlink()
                    return proc, ms, ""
        time.sleep(0.02)
    try:
        proc.terminate()
        proc.wait(timeout=1.5)
    except Exception:
        with contextlib.suppress(OSError):
            proc.kill()
    note = ""
    with contextlib.suppress(OSError):
        note = err_log.read_text(encoding="utf-8", errors="replace").strip()
        if os.path.lexists(sock_path):
            sock_path.unlink()
    return None, None, note or "timeout"

def run_upgrade(repo_root: Optional[Path] = None, *, dry_run: bool = False, skip_pull: bool = False, json_output: bool = False, env: Optional[Mapping[str, str]] = None, pre_gate_fn: Optional[Callable[[Path], Tuple[bool, str]]] = None) -> Dict[str, Any]:
    """Perform zero-downtime staging upgrade with pre-gate, atomic epoch flip, and rollback."""
    paths = resolve_xdg_paths(env=env)
    root = Path(repo_root).expanduser().resolve() if repo_root is not None else paths["repo_root"]
    runtime_dir, active_epoch_path, prev_head = paths["runtime_dir"], paths["active_epoch_path"], "nogit"
    if (root / ".git").exists():
        hp = _git_cmd(root, "rev-parse", "HEAD")
        if hp.returncode != 0:
            raise UpgradeError(f"git rev-parse HEAD failed: {hp.stderr.strip()}")
        prev_head = hp.stdout.strip()
    elif not skip_pull:
        raise UpgradeError(f"Repository at {root} is not a git checkout; pass --skip-pull.")
    if not skip_pull:
        sp = _git_cmd(root, "status", "--porcelain")
        if sp.returncode != 0:
            raise UpgradeError(f"git status failed: {sp.stderr.strip()}")
        if sp.stdout.strip():
            raise UpgradeError("Working tree is dirty; commit or stash changes before upgrade.")
    if dry_run:
        return _finalize_res({"ok": True, "status": "DRY_RUN", "dry_run": True, "skip_pull": bool(skip_pull), "repo_root": str(root), "prev_head": prev_head, "new_head": prev_head, "epoch_id": None, "sock_path": None, "ping_ms": None, "rolled_back": False, "active_epoch_path": str(active_epoch_path), "paths": {k: str(v) for k, v in paths.items()}}, json_output)
    pulled, new_head = False, prev_head
    if not skip_pull:
        pp = _git_cmd(root, "pull", "--ff-only", timeout=60.0)
        if pp.returncode != 0:
            return _fail_upgrade(root, prev_head, prev_head, False, (pp.stderr or pp.stdout or "git pull --ff-only failed").strip(), json_output)
        new_head = _git_cmd(root, "rev-parse", "HEAD").stdout.strip() or prev_head
        pulled = new_head != prev_head
    gate_ok, gate_detail = _run_pre_gate(root)
    if gate_ok and pre_gate_fn is not None:
        gate_ok, gate_detail = pre_gate_fn(root)
    if not gate_ok:
        return _fail_upgrade(root, prev_head, new_head, pulled, gate_detail, json_output)
    prev_epoch = read_active_epoch(active_epoch_path) or {}
    prev_eid, prev_pid, short_head = str(prev_epoch.get("epoch_id") or ""), prev_epoch.get("pid"), new_head[:12] if new_head else "local"
    epoch_id = short_head
    sock_path = safe_uds_sock_path(runtime_dir, epoch_id)
    if epoch_id == prev_eid or os.path.lexists(sock_path):
        epoch_id = f"{short_head}-{uuid4_hex()[:6]}"
        sock_path = safe_uds_sock_path(runtime_dir, epoch_id)
    proc, ping_ms, err_note = _stage_worker(root, runtime_dir, active_epoch_path, epoch_id, sock_path, env)
    if proc is None:
        return _fail_upgrade(root, prev_head, new_head, pulled, f"Staging worker failed health ping (<500ms): {err_note}", json_output, epoch_id=epoch_id, sock_path=str(sock_path))
    server_ver = _resolve_server_version(root)
    write_active_epoch_atomic(active_epoch_path, {"epoch_id": epoch_id, "sock_path": str(sock_path), "pid": proc.pid, "git_head": new_head, "prev_head": prev_head, "server_version": server_ver, "started_at": time.time()})
    prev_signaled = _signal_previous_worker(prev_pid) if proc.pid != prev_pid else False
    return _finalize_res({"ok": True, "status": "OK", "dry_run": False, "skip_pull": bool(skip_pull), "repo_root": str(root), "prev_head": prev_head, "new_head": new_head, "epoch_id": epoch_id, "sock_path": str(sock_path), "worker_pid": proc.pid, "prev_worker_pid": prev_pid, "prev_worker_signaled": prev_signaled, "ping_ms": ping_ms, "rolled_back": False, "active_epoch_path": str(active_epoch_path), "server_version": server_ver}, json_output)

def cmd_upgrade(args: argparse.Namespace) -> Dict[str, Any]:
    """CLI handler for `agy-bridge upgrade`."""
    raw = getattr(args, "repo", None) or getattr(args, "repo_root", None)
    res = run_upgrade(repo_root=Path(raw).expanduser().resolve() if raw else None, dry_run=bool(getattr(args, "dry_run", False)), skip_pull=bool(getattr(args, "skip_pull", False)), json_output=bool(getattr(args, "json", False)))
    if not res.get("ok"):
        raise UpgradeError(str(res.get("error") or "upgrade failed"))
    return res

def bridge_usage_main(argv: Optional[Sequence[str]] = None) -> int:
    """Console entrypoint for `bridge-usage` delegating to `bridge.main(['--no-sync', 'usage', ...])`."""
    import bridge  # noqa: E402
    return int(bridge.main(["--no-sync", "usage", *(list(argv) if argv is not None else sys.argv[1:])]))

def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entrypoint for standalone upgrade execution."""
    p = argparse.ArgumentParser(description="agy-gemini-bridge zero-downtime upgrade")
    for fl, kw in (("--repo", {"default": None}), ("--dry-run", {"action": "store_true", "default": False}), ("--skip-pull", {"action": "store_true", "default": False}), ("--json", {"action": "store_true", "default": False})):
        p.add_argument(fl, **kw)
    args = p.parse_args(argv)
    try:
        res = run_upgrade(repo_root=Path(args.repo).expanduser().resolve() if args.repo else None, dry_run=bool(args.dry_run), skip_pull=bool(args.skip_pull), json_output=bool(args.json))
    except UpgradeError as exc:
        print(json.dumps({"ok": False, "status": "ERROR", "error": str(exc)}, indent=2), file=sys.stderr)
        return 1
    sys.stdout.write(res["human_summary"] if not args.json and isinstance(res.get("human_summary"), str) else json.dumps(res, indent=2, ensure_ascii=False) + "\n")
    return 0 if res.get("ok") else 1

if __name__ == "__main__":
    raise SystemExit(main())
