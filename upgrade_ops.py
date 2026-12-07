#!/usr/bin/env python3
"""Zero-downtime hot-upgrade and XDG path resolution for agy-gemini-bridge (v3.2.0)."""
from __future__ import annotations

import argparse, contextlib, json, os, py_compile, re, signal, subprocess, sys, tempfile, time
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Sequence, Tuple

if (_HERE := str(Path(__file__).resolve().parent)) not in sys.path:
    sys.path.insert(0, _HERE)

from _bridge_util import _run_git, uuid4_hex  # noqa: E402
from mcp_worker import ping_worker_sock, read_active_epoch, safe_uds_sock_path, write_active_epoch_atomic  # noqa: E402

UPGRADE_OPS_VERSION, _PING_BUDGET_S = "3.2.0", 0.5
_SCRUB_ENV = ("ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_SOURCE_METADATA")
_VER_PATS = (("plugins/agy-gemini-bridge/scripts/mcp_server.py", re.compile(r"""^SERVER_VERSION\s*=\s*["']([^"']+)["']""", re.M)), ("pyproject.toml", re.compile(r"""^version\s*=\s*["']([^"']+)["']""", re.M)))

class UpgradeError(Exception):
    """Controlled error raised during upgrade pre-gates, git pull, or worker staging."""

def resolve_xdg_paths(env: Optional[Mapping[str, str]] = None) -> Dict[str, Path]:
    """Resolve repo_root, XDG config/state/data/runtime dirs, and hot-MCP IPC paths."""
    em, here = (env if env is not None else os.environ), Path(__file__).resolve().parent
    home, uid = Path(em.get("HOME") or os.path.expanduser("~")).expanduser().resolve(), os.getuid() if hasattr(os, "getuid") else 0
    g = lambda k: str(em.get(k) or "").strip()
    sub = lambda k, fb: Path(g(k)).expanduser() / "agy-gemini-bridge" if g(k) else fb
    repo_root = Path(g("AGY_BRIDGE_REPO_ROOT")).expanduser().resolve() if g("AGY_BRIDGE_REPO_ROOT") else (here if ((here / "mcp_worker.py").is_file() or (here / "bridge.py").is_file()) else (home / ".local/share/agy-gemini-bridge").resolve())
    rt_dir = Path(g("AGY_BRIDGE_RUNTIME_DIR")).expanduser() if g("AGY_BRIDGE_RUNTIME_DIR") else (Path(g("XDG_RUNTIME_DIR")).expanduser() / f"agy-bridge-{uid}" if g("XDG_RUNTIME_DIR") else Path("/tmp") / f"agy-bridge-{uid}")
    return {"repo_root": repo_root, "config_dir": sub("XDG_CONFIG_HOME", home / ".config/agy-gemini-bridge"), "state_dir": sub("XDG_STATE_HOME", home / ".local/state/agy-gemini-bridge"), "data_dir": sub("XDG_DATA_HOME", home / ".local/share/agy-gemini-bridge"), "runtime_dir": rt_dir, "active_epoch_path": Path(g("AGY_MCP_ACTIVE_EPOCH_FILE")).expanduser() if g("AGY_MCP_ACTIVE_EPOCH_FILE") else rt_dir / "active_epoch.json", "worker_spawn_lock": rt_dir / "worker_spawn.lock", "legacy_config_dir": home / ".config/agy-gemini-bridge", "legacy_data_dir": home / ".local/share/agy-gemini-bridge"}

def _run_pre_gate(repo_root: Path) -> Tuple[bool, str]:
    targets = [repo_root / p for p in ("mcp_worker.py", "upgrade_ops.py", "dx_ops.py", "plugins/agy-gemini-bridge/scripts/mcp_server.py", "plugins/agy-gemini-bridge/scripts/mcp_shim.py", "_bridge_util.py", "bridge.py", "autopilot.py", "guard_ops.py", "web_relay.py") if (repo_root / p).is_file()]
    try:
        with tempfile.TemporaryDirectory(prefix="agy_pycompile_") as td:
            for idx, path in enumerate(targets):
                py_compile.compile(str(path), cfile=os.path.join(td, f"m{idx}.pyc"), doraise=True)
    except py_compile.PyCompileError as exc:
        return False, f"py_compile failed for {Path(exc.file).name}: {exc.msg}"
    if (mcp_srv := repo_root / "plugins/agy-gemini-bridge/scripts/mcp_server.py").is_file() and (repo_root / "mcp_worker.py").is_file():
        smoke = "import importlib.util, sys; sys.path.insert(0, sys.argv[1]); s = importlib.util.spec_from_file_location('mcp_server', sys.argv[2]); m = importlib.util.module_from_spec(s); s.loader.exec_module(m); assert isinstance(m.TOOL_DEFINITIONS, list) and len(m.TOOL_DEFINITIONS) >= 1 and callable(m.dispatch_rpc_request); import mcp_worker; assert hasattr(mcp_worker, 'SchemaCompatAdapter')"
        if (proc := subprocess.run([sys.executable, "-B", "-c", smoke, str(repo_root), str(mcp_srv)], capture_output=True, text=True, timeout=15.0, check=False)).returncode != 0:
            return False, f"smoke pre-gate failed: {(proc.stderr or proc.stdout or f'exit={proc.returncode}').strip()}"
    return True, "py_compile + smoke ok"

def format_upgrade_human_summary(report: Mapping[str, Any]) -> str:
    keys = ("repo_root", "prev_head", "new_head", "epoch_id", "sock_path", "ping_ms", "rolled_back", *(("error",) if report.get("error") else ()))
    return "\n".join([f"agy-bridge upgrade ({report.get('status', 'UNKNOWN')}, v{UPGRADE_OPS_VERSION})", *(f"  {k:<12}: {report.get(k)}" for k in keys)]) + "\n"

def _stage_worker(root: Path, rt_dir: Path, ep_path: Path, eid: str, sock_path: Path, env: Optional[Mapping[str, str]]) -> Tuple[Optional[subprocess.Popen], Optional[float], str]:
    for d in (rt_dir, sock_path.parent):
        d.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(str(d), 0o700)
    child_env = {**os.environ, **({k: str(v) for k, v in env.items()} if env is not None else {}), "AGY_BRIDGE_REPO_ROOT": str(root), "AGY_BRIDGE_RUNTIME_DIR": str(rt_dir), "AGY_MCP_ACTIVE_EPOCH_FILE": str(ep_path)}
    for k in _SCRUB_ENV:
        child_env.pop(k, None)
    err_log = rt_dir / f"worker_{eid}.stderr.log"
    with err_log.open("wb") as fh:
        proc = subprocess.Popen([sys.executable, "-B", str(root / "mcp_worker.py"), "--epoch", eid, "--sock", str(sock_path), "--active-epoch-file", str(ep_path), "--repo-root", str(root)], env=child_env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=fh, start_new_session=True)
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and proc.poll() is None:
        if os.path.exists(sock_path) and (t0 := time.perf_counter()) and ping_worker_sock(sock_path, timeout=_PING_BUDGET_S) and (ms := round((time.perf_counter() - t0) * 1000.0, 2)) <= _PING_BUDGET_S * 1000.0:
            with contextlib.suppress(OSError):
                err_log.unlink()
            return proc, ms, ""
        time.sleep(0.02)
    with contextlib.suppress(Exception):
        proc.terminate()
        proc.wait(timeout=1.5)
    with contextlib.suppress(OSError):
        proc.poll() is None and proc.kill()
        os.path.lexists(sock_path) and sock_path.unlink()
    return None, None, (err_log.read_text(encoding="utf-8", errors="replace").strip() if err_log.is_file() else "") or "timeout"

def run_upgrade(repo_root: Optional[Path] = None, *, dry_run: bool = False, skip_pull: bool = False, json_output: bool = False, env: Optional[Mapping[str, str]] = None, pre_gate_fn: Optional[Callable[[Path], Tuple[bool, str]]] = None) -> Dict[str, Any]:
    """Perform zero-downtime staging upgrade with pre-gate, atomic epoch flip, and rollback."""
    paths = resolve_xdg_paths(env=env)
    root, rt_dir, ep_path, prev_h = (Path(repo_root).expanduser().resolve() if repo_root is not None else paths["repo_root"]), paths["runtime_dir"], paths["active_epoch_path"], "nogit"
    fin = lambda r: r if json_output else {**r, "human_summary": format_upgrade_human_summary(r)}
    fail = lambda ph, nh, pl, d, **kw: fin({"ok": False, "status": "ROLLED_BACK" if (rb := bool(pl and ph and ph != "nogit" and _run_git(root, ["reset", "--hard", ph], timeout=30.0).returncode == 0)) else "ERROR", "repo_root": str(root), "prev_head": ph, "new_head": nh, "rolled_back": rb, "error": d, **kw})
    if (root / ".git").exists():
        if (hp := _run_git(root, ["rev-parse", "HEAD"], timeout=30.0)).returncode != 0:
            raise UpgradeError(f"git rev-parse HEAD failed: {hp.stderr.strip()}")
        prev_h = hp.stdout.strip()
    elif not skip_pull:
        raise UpgradeError(f"Repository at {root} is not a git checkout; pass --skip-pull.")
    if not skip_pull and ((sp := _run_git(root, ["status", "--porcelain"], timeout=30.0)).returncode != 0 or sp.stdout.strip()):
        raise UpgradeError(f"git status failed: {sp.stderr.strip()}" if sp.returncode != 0 else "Working tree is dirty; commit or stash changes before upgrade.")
    if dry_run:
        return fin({"ok": True, "status": "DRY_RUN", "dry_run": True, "skip_pull": bool(skip_pull), "repo_root": str(root), "prev_head": prev_h, "new_head": prev_h, "epoch_id": None, "sock_path": None, "ping_ms": None, "rolled_back": False, "active_epoch_path": str(ep_path), "paths": {k: str(v) for k, v in paths.items()}})
    pulled, new_h = False, prev_h
    if not skip_pull:
        if (pp := _run_git(root, ["pull", "--ff-only"], timeout=60.0)).returncode != 0:
            return fail(prev_h, prev_h, False, (pp.stderr or pp.stdout or "git pull --ff-only failed").strip())
        new_h = _run_git(root, ["rev-parse", "HEAD"], timeout=30.0).stdout.strip() or prev_h
        pulled = new_h != prev_h
    gate_ok, gate_detail = _run_pre_gate(root)
    if gate_ok and pre_gate_fn is not None:
        gate_ok, gate_detail = pre_gate_fn(root)
    if not gate_ok:
        return fail(prev_h, new_h, pulled, gate_detail)
    prev_ep = read_active_epoch(ep_path) or {}
    prev_eid, prev_pid, short_h = str(prev_ep.get("epoch_id") or ""), prev_ep.get("pid"), new_h[:12] if new_h else "local"
    eid = short_h if short_h != prev_eid and not os.path.lexists(safe_uds_sock_path(rt_dir, short_h)) else f"{short_h}-{uuid4_hex()[:6]}"
    sock_p = safe_uds_sock_path(rt_dir, eid)
    proc, ping_ms, err_note = _stage_worker(root, rt_dir, ep_path, eid, sock_p, env)
    if proc is None:
        return fail(prev_h, new_h, pulled, f"Staging worker failed health ping (<500ms): {err_note}", epoch_id=eid, sock_path=str(sock_p))
    sver = next((m.group(1).strip() for rel, pat in _VER_PATS if (fp := root / rel).is_file() for m in (pat.search(fp.read_text(encoding="utf-8", errors="replace")),) if m and m.group(1).strip()), UPGRADE_OPS_VERSION)
    write_active_epoch_atomic(ep_path, {"epoch_id": eid, "sock_path": str(sock_p), "pid": proc.pid, "git_head": new_h, "prev_head": prev_h, "server_version": sver, "started_at": time.time()})
    prev_sig = False
    with contextlib.suppress(TypeError, ValueError, OSError):
        if proc.pid != prev_pid and (pid_int := int(prev_pid)) > 0 and pid_int != os.getpid():
            os.kill(pid_int, getattr(signal, "SIGUSR1", signal.SIGTERM))
            prev_sig = True
    return fin({"ok": True, "status": "OK", "dry_run": False, "skip_pull": bool(skip_pull), "repo_root": str(root), "prev_head": prev_h, "new_head": new_h, "epoch_id": eid, "sock_path": str(sock_p), "worker_pid": proc.pid, "prev_worker_pid": prev_pid, "prev_worker_signaled": prev_sig, "ping_ms": ping_ms, "rolled_back": False, "active_epoch_path": str(ep_path), "server_version": sver})

def cmd_upgrade(args: argparse.Namespace) -> Dict[str, Any]:
    raw = getattr(args, "repo", None) or getattr(args, "repo_root", None)
    res = run_upgrade(repo_root=Path(raw).expanduser().resolve() if raw else None, dry_run=bool(getattr(args, "dry_run", False)), skip_pull=bool(getattr(args, "skip_pull", False)), json_output=bool(getattr(args, "json", False)))
    if not res.get("ok"):
        raise UpgradeError(str(res.get("error") or "upgrade failed"))
    return res

def bridge_usage_main(argv: Optional[Sequence[str]] = None) -> int:
    import bridge  # noqa: E402
    return int(bridge.main(["--no-sync", "usage", *(list(argv) if argv is not None else sys.argv[1:])]))

def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(description="agy-gemini-bridge zero-downtime upgrade")
    for fl, kw in (("--repo", {"default": None}), ("--dry-run", {"action": "store_true"}), ("--skip-pull", {"action": "store_true"}), ("--json", {"action": "store_true"})):
        p.add_argument(fl, **kw)
    args = p.parse_args(argv)
    try:
        res = run_upgrade(repo_root=Path(args.repo).expanduser().resolve() if args.repo else None, dry_run=args.dry_run, skip_pull=args.skip_pull, json_output=args.json)
    except UpgradeError as exc:
        print(json.dumps({"ok": False, "status": "ERROR", "error": str(exc)}, indent=2), file=sys.stderr)
        return 1
    sys.stdout.write(res["human_summary"] if not args.json and isinstance(res.get("human_summary"), str) else json.dumps(res, indent=2, ensure_ascii=False) + "\n")
    return 0 if res.get("ok") else 1

if __name__ == "__main__":
    raise SystemExit(main())
