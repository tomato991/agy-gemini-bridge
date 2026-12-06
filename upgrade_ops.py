#!/usr/bin/env python3
"""Zero-downtime hot-upgrade and XDG path resolution for agy-gemini-bridge (v3.2.0)."""

from __future__ import annotations

import argparse
import json
import os
import py_compile
import re
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from mcp_worker import (  # noqa: E402
    ping_worker_sock,
    read_active_epoch,
    safe_uds_sock_path,
    write_active_epoch_atomic,
)

UPGRADE_OPS_VERSION = "3.2.0"
_PING_BUDGET_S = 0.5
_SERVER_VERSION_RE = re.compile(r"""^SERVER_VERSION\s*=\s*["']([^"']+)["']""", re.MULTILINE)
_PYPROJECT_VERSION_RE = re.compile(r"""^version\s*=\s*["']([^"']+)["']""", re.MULTILINE)


def _resolve_server_version(repo_root: Path) -> str:
    """Resolve live server_version from mcp_server.py -> pyproject.toml -> UPGRADE_OPS_VERSION."""
    mcp_srv = repo_root / "plugins" / "agy-gemini-bridge" / "scripts" / "mcp_server.py"
    if mcp_srv.is_file():
        try:
            m = _SERVER_VERSION_RE.search(mcp_srv.read_text(encoding="utf-8", errors="replace"))
            if m and m.group(1).strip():
                return m.group(1).strip()
        except OSError:
            pass
    pyproj = repo_root / "pyproject.toml"
    if pyproj.is_file():
        try:
            m = _PYPROJECT_VERSION_RE.search(pyproj.read_text(encoding="utf-8", errors="replace"))
            if m and m.group(1).strip():
                return m.group(1).strip()
        except OSError:
            pass
    return UPGRADE_OPS_VERSION


class UpgradeError(Exception):
    """Controlled error raised during upgrade pre-gates, git pull, or worker staging."""


def _xdg_sub(env_map: Mapping[str, str], key: str, fallback: Path) -> Path:
    val = str(env_map.get(key) or "").strip()
    return Path(val).expanduser() / "agy-gemini-bridge" if val else fallback


def resolve_xdg_paths(env: Optional[Mapping[str, str]] = None) -> Dict[str, Path]:
    """Resolve repo_root, XDG config/state/data/runtime dirs, and hot-MCP IPC paths."""
    env_map = env if env is not None else os.environ
    home = Path(env_map.get("HOME") or os.path.expanduser("~")).expanduser().resolve()
    uid = os.getuid() if hasattr(os, "getuid") else 0

    env_repo = str(env_map.get("AGY_BRIDGE_REPO_ROOT") or "").strip()
    if env_repo:
        repo_root = Path(env_repo).expanduser().resolve()
    else:
        here = Path(__file__).resolve().parent
        repo_root = here if ((here / "mcp_worker.py").is_file() or (here / "bridge.py").is_file()) else (home / ".local" / "share" / "agy-gemini-bridge").resolve()

    explicit_rt = str(env_map.get("AGY_BRIDGE_RUNTIME_DIR") or "").strip()
    xdg_rt = str(env_map.get("XDG_RUNTIME_DIR") or "").strip()
    if explicit_rt:
        runtime_dir = Path(explicit_rt).expanduser()
    elif xdg_rt:
        runtime_dir = Path(xdg_rt).expanduser() / f"agy-bridge-{uid}"
    else:
        runtime_dir = Path("/tmp") / f"agy-bridge-{uid}"

    explicit_epoch = str(env_map.get("AGY_MCP_ACTIVE_EPOCH_FILE") or "").strip()
    active_epoch_path = Path(explicit_epoch).expanduser() if explicit_epoch else runtime_dir / "active_epoch.json"
    return {
        "repo_root": repo_root,
        "config_dir": _xdg_sub(env_map, "XDG_CONFIG_HOME", home / ".config" / "agy-gemini-bridge"),
        "state_dir": _xdg_sub(env_map, "XDG_STATE_HOME", home / ".local" / "state" / "agy-gemini-bridge"),
        "data_dir": _xdg_sub(env_map, "XDG_DATA_HOME", home / ".local" / "share" / "agy-gemini-bridge"),
        "runtime_dir": runtime_dir,
        "active_epoch_path": active_epoch_path,
        "worker_spawn_lock": runtime_dir / "worker_spawn.lock",
        "legacy_config_dir": home / ".config" / "agy-gemini-bridge",
        "legacy_data_dir": home / ".local" / "share" / "agy-gemini-bridge",
    }


def _git_cmd(repo_root: Path, *git_args: str, timeout: float = 30.0) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo_root), *git_args], capture_output=True, text=True, timeout=timeout, check=False)


def _run_pre_gate(repo_root: Path) -> Tuple[bool, str]:
    """Run py_compile (into temp dir) and import smoke pre-gate on repo_root."""
    targets = [
        repo_root / "mcp_worker.py",
        repo_root / "upgrade_ops.py",
        repo_root / "dx_ops.py",
        repo_root / "plugins" / "agy-gemini-bridge" / "scripts" / "mcp_server.py",
        repo_root / "plugins" / "agy-gemini-bridge" / "scripts" / "mcp_shim.py",
        *(repo_root / n for n in ("_bridge_util.py", "bridge.py", "autopilot.py", "guard_ops.py", "web_relay.py") if (repo_root / n).is_file()),
    ]
    with tempfile.TemporaryDirectory(prefix="agy_pycompile_") as tmpdir:
        for idx, path in enumerate(targets):
            if not path.is_file():
                continue
            try:
                py_compile.compile(str(path), cfile=os.path.join(tmpdir, f"m{idx}.pyc"), doraise=True)
            except py_compile.PyCompileError as exc:
                return False, f"py_compile failed for {path.name}: {exc.msg}"

    smoke_code = (
        "import importlib.util, sys; sys.path.insert(0, sys.argv[1]); "
        "spec = importlib.util.spec_from_file_location('mcp_server', sys.argv[2]); "
        "mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); "
        "assert isinstance(mod.TOOL_DEFINITIONS, list) and len(mod.TOOL_DEFINITIONS) >= 1; "
        "assert callable(mod.dispatch_rpc_request); import mcp_worker; "
        "assert hasattr(mcp_worker, 'SchemaCompatAdapter')"
    )
    mcp_srv = repo_root / "plugins" / "agy-gemini-bridge" / "scripts" / "mcp_server.py"
    if mcp_srv.is_file() and (repo_root / "mcp_worker.py").is_file():
        proc = subprocess.run([sys.executable, "-B", "-c", smoke_code, str(repo_root), str(mcp_srv)], capture_output=True, text=True, timeout=15.0, check=False)
        if proc.returncode != 0:
            return False, f"smoke pre-gate failed: {(proc.stderr or proc.stdout or f'exit={proc.returncode}').strip()}"
    return True, "py_compile + smoke ok"


def _rollback_git(repo_root: Path, prev_head: str) -> bool:
    return bool(prev_head and prev_head != "nogit" and _git_cmd(repo_root, "reset", "--hard", prev_head).returncode == 0)


def _signal_previous_worker(prev_pid: Any) -> bool:
    try:
        pid_int = int(prev_pid)
    except (TypeError, ValueError):
        return False
    if pid_int <= 0 or pid_int == os.getpid():
        return False
    try:
        os.kill(pid_int, getattr(signal, "SIGUSR1", signal.SIGTERM))
        return True
    except OSError:
        return False


def format_upgrade_human_summary(report: Mapping[str, Any]) -> str:
    lines = [
        f"agy-bridge upgrade ({report.get('status', 'UNKNOWN')}, v{UPGRADE_OPS_VERSION})",
        f"  repo_root   : {report.get('repo_root')}",
        f"  prev_head   : {report.get('prev_head')}",
        f"  new_head    : {report.get('new_head')}",
        f"  epoch_id    : {report.get('epoch_id')}",
        f"  sock_path   : {report.get('sock_path')}",
        f"  ping_ms     : {report.get('ping_ms')}",
        f"  rolled_back : {report.get('rolled_back')}",
    ]
    if report.get("error"):
        lines.append(f"  error       : {report.get('error')}")
    return "\n".join(lines) + "\n"


def _finalize_res(res: Dict[str, Any], json_output: bool) -> Dict[str, Any]:
    if not json_output:
        res["human_summary"] = format_upgrade_human_summary(res)
    return res


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(str(path), 0o700)
    except OSError:
        pass


def run_upgrade(
    repo_root: Optional[Path] = None,
    *,
    dry_run: bool = False,
    skip_pull: bool = False,
    json_output: bool = False,
    env: Optional[Mapping[str, str]] = None,
    pre_gate_fn: Optional[Callable[[Path], Tuple[bool, str]]] = None,
) -> Dict[str, Any]:
    """Perform zero-downtime staging upgrade with pre-gate, atomic epoch flip, and rollback."""
    paths = resolve_xdg_paths(env=env)
    root = Path(repo_root).expanduser().resolve() if repo_root is not None else paths["repo_root"]
    runtime_dir, active_epoch_path = paths["runtime_dir"], paths["active_epoch_path"]

    has_git = (root / ".git").exists()
    prev_head = "nogit"
    if has_git:
        head_proc = _git_cmd(root, "rev-parse", "HEAD")
        if head_proc.returncode != 0:
            raise UpgradeError(f"git rev-parse HEAD failed: {head_proc.stderr.strip()}")
        prev_head = head_proc.stdout.strip()
    elif not skip_pull:
        raise UpgradeError(f"Repository at {root} is not a git checkout; pass --skip-pull.")

    if not skip_pull:
        st_proc = _git_cmd(root, "status", "--porcelain")
        if st_proc.returncode != 0:
            raise UpgradeError(f"git status failed: {st_proc.stderr.strip()}")
        if st_proc.stdout.strip():
            raise UpgradeError("Working tree is dirty; commit or stash changes before upgrade.")

    if dry_run:
        return _finalize_res({
            "ok": True, "status": "DRY_RUN", "dry_run": True, "skip_pull": bool(skip_pull),
            "repo_root": str(root), "prev_head": prev_head, "new_head": prev_head,
            "epoch_id": None, "sock_path": None, "ping_ms": None, "rolled_back": False,
            "active_epoch_path": str(active_epoch_path), "paths": {k: str(v) for k, v in paths.items()},
        }, json_output)

    pulled, new_head = False, prev_head
    if not skip_pull:
        pull_proc = _git_cmd(root, "pull", "--ff-only", timeout=60.0)
        if pull_proc.returncode != 0:
            err = (pull_proc.stderr or pull_proc.stdout or "git pull --ff-only failed").strip()
            return _finalize_res({"ok": False, "status": "ERROR", "repo_root": str(root), "prev_head": prev_head, "new_head": prev_head, "rolled_back": False, "error": err}, json_output)
        new_head = _git_cmd(root, "rev-parse", "HEAD").stdout.strip() or prev_head
        pulled = new_head != prev_head

    gate_ok, gate_detail = _run_pre_gate(root)
    if gate_ok and pre_gate_fn is not None:
        gate_ok, gate_detail = pre_gate_fn(root)
    if not gate_ok:
        rolled_back = _rollback_git(root, prev_head) if pulled else False
        return _finalize_res({"ok": False, "status": "ROLLED_BACK" if rolled_back else "ERROR", "repo_root": str(root), "prev_head": prev_head, "new_head": new_head, "rolled_back": rolled_back, "error": gate_detail}, json_output)

    prev_epoch = read_active_epoch(active_epoch_path) or {}
    prev_epoch_id, prev_pid = str(prev_epoch.get("epoch_id") or ""), prev_epoch.get("pid")

    short_head = new_head[:12] if new_head else "local"
    epoch_id = short_head
    sock_path = safe_uds_sock_path(runtime_dir, epoch_id)
    if epoch_id == prev_epoch_id or os.path.lexists(sock_path):
        epoch_id = f"{short_head}-{uuid.uuid4().hex[:6]}"
        sock_path = safe_uds_sock_path(runtime_dir, epoch_id)

    _ensure_private_dir(runtime_dir)
    _ensure_private_dir(sock_path.parent)

    child_env = dict(os.environ)
    if env is not None:
        child_env.update({k: str(v) for k, v in env.items()})
    child_env["AGY_BRIDGE_REPO_ROOT"] = str(root)
    child_env["AGY_BRIDGE_RUNTIME_DIR"] = str(runtime_dir)
    child_env["AGY_MCP_ACTIVE_EPOCH_FILE"] = str(active_epoch_path)

    cmd = [sys.executable, "-B", str(root / "mcp_worker.py"), "--epoch", epoch_id, "--sock", str(sock_path), "--active-epoch-file", str(active_epoch_path), "--repo-root", str(root)]
    err_log_path = runtime_dir / f"worker_{epoch_id}.stderr.log"
    with err_log_path.open("wb") as err_fh:
        proc = subprocess.Popen(cmd, env=child_env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err_fh, start_new_session=True)

    ping_ok, ping_ms = False, None
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and proc.poll() is None:
        if os.path.exists(sock_path):
            t0 = time.perf_counter()
            if ping_worker_sock(sock_path, timeout=_PING_BUDGET_S):
                ping_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                if ping_ms <= (_PING_BUDGET_S * 1000.0):
                    ping_ok = True
                    break
        time.sleep(0.02)

    if not ping_ok:
        try:
            proc.terminate()
            proc.wait(timeout=1.5)
        except Exception:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            stderr_note = err_log_path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            stderr_note = ""
        try:
            if os.path.lexists(sock_path):
                sock_path.unlink()
        except OSError:
            pass
        rolled_back = _rollback_git(root, prev_head) if pulled else False
        return _finalize_res({
            "ok": False, "status": "ROLLED_BACK" if rolled_back else "ERROR",
            "repo_root": str(root), "prev_head": prev_head, "new_head": new_head,
            "epoch_id": epoch_id, "sock_path": str(sock_path), "rolled_back": rolled_back,
            "error": f"Staging worker failed health ping (<500ms): {stderr_note or 'timeout'}",
        }, json_output)

    try:
        err_log_path.unlink()
    except OSError:
        pass

    server_ver = _resolve_server_version(root)
    write_active_epoch_atomic(active_epoch_path, {
        "epoch_id": epoch_id, "sock_path": str(sock_path), "pid": proc.pid,
        "git_head": new_head, "prev_head": prev_head, "server_version": server_ver, "started_at": time.time(),
    })
    prev_signaled = _signal_previous_worker(prev_pid) if proc.pid != prev_pid else False
    return _finalize_res({
        "ok": True, "status": "OK", "dry_run": False, "skip_pull": bool(skip_pull),
        "repo_root": str(root), "prev_head": prev_head, "new_head": new_head,
        "epoch_id": epoch_id, "sock_path": str(sock_path), "worker_pid": proc.pid,
        "prev_worker_pid": prev_pid, "prev_worker_signaled": prev_signaled,
        "ping_ms": ping_ms, "rolled_back": False, "active_epoch_path": str(active_epoch_path),
        "server_version": server_ver,
    }, json_output)


def cmd_upgrade(args: argparse.Namespace) -> Dict[str, Any]:
    """CLI handler for `agy-bridge upgrade`."""
    raw_repo = getattr(args, "repo", None) or getattr(args, "repo_root", None)
    res = run_upgrade(
        repo_root=Path(raw_repo).expanduser().resolve() if raw_repo else None,
        dry_run=bool(getattr(args, "dry_run", False)),
        skip_pull=bool(getattr(args, "skip_pull", False)),
        json_output=bool(getattr(args, "json", False)),
    )
    if not res.get("ok"):
        raise UpgradeError(str(res.get("error") or "upgrade failed"))
    return res


def bridge_usage_main(argv: Optional[Sequence[str]] = None) -> int:
    """Console entrypoint for `bridge-usage` delegating to `bridge.main(['--no-sync', 'usage', ...])`."""
    import bridge  # noqa: E402

    return int(bridge.main(["--no-sync", "usage", *(list(argv) if argv is not None else sys.argv[1:])]))


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="agy-gemini-bridge zero-downtime upgrade")
    parser.add_argument("--repo", default=None, help="Target repository root")
    parser.add_argument("--dry-run", action="store_true", default=False, help="Preview upgrade without side effects")
    parser.add_argument("--skip-pull", action="store_true", default=False, help="Skip git pull --ff-only")
    parser.add_argument("--json", action="store_true", default=False, help="Emit JSON output")
    args = parser.parse_args(argv)
    try:
        res = run_upgrade(
            repo_root=Path(args.repo).expanduser().resolve() if args.repo else None,
            dry_run=bool(args.dry_run),
            skip_pull=bool(args.skip_pull),
            json_output=bool(args.json),
        )
    except UpgradeError as exc:
        print(json.dumps({"ok": False, "status": "ERROR", "error": str(exc)}, indent=2), file=sys.stderr)
        return 1
    if not args.json and isinstance(res.get("human_summary"), str):
        sys.stdout.write(res["human_summary"])
    else:
        print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
