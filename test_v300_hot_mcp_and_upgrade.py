#!/usr/bin/env python3
"""Behavior-only tests for v3.0.0 Zero-Restart Hot-MCP, XDG/Symlink SSOT, and upgrade_ops."""

from __future__ import annotations

import ast
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

import dx_ops  # noqa: E402
import guard_ops  # noqa: E402
import mcp_worker  # noqa: E402
import upgrade_ops  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent
SHIM_PATH = REPO_ROOT / "plugins" / "agy-gemini-bridge" / "scripts" / "mcp_shim.py"
MCP_CFG_PATH = REPO_ROOT / "plugins" / "agy-gemini-bridge" / "mcp_config.json"


def _send_ndjson(proc: subprocess.Popen, payload: Dict[str, Any]) -> None:
    assert proc.stdin is not None
    raw = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
    proc.stdin.write(raw)
    proc.stdin.flush()


def _read_ndjson_line(proc: subprocess.Popen, timeout: float = 5.0) -> Dict[str, Any]:
    assert proc.stdout is not None
    result: List[Optional[bytes]] = [None]

    def _reader() -> None:
        assert proc.stdout is not None
        result[0] = proc.stdout.readline()

    t = threading.Thread(target=_reader, daemon=True)
    t.start()
    t.join(timeout=timeout)
    if t.is_alive() or not result[0]:
        raise TimeoutError("Timed out reading NDJSON response from mcp_shim.py")
    return json.loads(result[0].decode("utf-8"))


class HotMcpAndUpgradeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="v300_hmcp_")
        self.tmp_path = Path(self._tmp.name).resolve()
        self.home_dir = self.tmp_path / "home"
        self.home_dir.mkdir(parents=True, exist_ok=True)
        # Keep runtime_dir short so AF_UNIX socket paths remain < 104 bytes on Linux and macOS.
        self.rt_dir = Path(tempfile.mkdtemp(prefix="agyr_", dir="/tmp"))
        self.jobs_dir = self.tmp_path / "jobs"
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.bridge_root = self.tmp_path / "bridge_work"
        self.epoch_file = self.rt_dir / "active_epoch.json"
        self._spawned_pids: List[int] = []

    def tearDown(self) -> None:
        for pid in list(self._spawned_pids):
            try:
                os.kill(pid, 9)
            except OSError:
                pass
        ep = mcp_worker.read_active_epoch(self.epoch_file)
        if ep and isinstance(ep.get("pid"), int):
            try:
                os.kill(int(ep["pid"]), 9)
            except OSError:
                pass
        shutil.rmtree(self.rt_dir, ignore_errors=True)
        self._tmp.cleanup()

    def _isolated_env(self) -> Dict[str, str]:
        env = dict(os.environ)
        env["HOME"] = str(self.home_dir)
        env["XDG_CONFIG_HOME"] = str(self.home_dir / ".config")
        env["XDG_STATE_HOME"] = str(self.home_dir / ".local" / "state")
        env["XDG_DATA_HOME"] = str(self.home_dir / ".local" / "share")
        env["AGY_BRIDGE_RUNTIME_DIR"] = str(self.rt_dir)
        env["AGY_MCP_ACTIVE_EPOCH_FILE"] = str(self.epoch_file)
        env["AGY_BRIDGE_REPO_ROOT"] = str(REPO_ROOT)
        env["AGY_BRIDGE_JOBS_DIR"] = str(self.jobs_dir)
        env["AGY_GEMINI_BRIDGE_ROOT"] = str(self.bridge_root)
        env["AGY_BRIDGE_AUTO_WARM"] = "0"
        env["AGY_BRIDGE_NO_LAUNCH"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return env

    def test_shim_loc_cap_zero_business_imports_and_mcp_config(self) -> None:
        src = SHIM_PATH.read_text(encoding="utf-8")
        lines = src.splitlines()
        self.assertLessEqual(len(lines), 120, f"mcp_shim.py has {len(lines)} lines (>120)")

        tree = ast.parse(src, filename=str(SHIM_PATH))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        forbidden = {"bridge", "autopilot", "mcp_server", "mcp_worker", "upgrade_ops", "dx_ops", "web_relay"}
        self.assertEqual(imported & forbidden, set())

        cfg = json.loads(MCP_CFG_PATH.read_text(encoding="utf-8"))
        bridge_cfg = cfg["mcpServers"]["bridge"]
        self.assertIn("mcp_shim.py", " ".join(bridge_cfg.get("args") or []))

    def test_shim_local_initialize_and_epoch_flip_list_changed(self) -> None:
        mcp_worker.write_active_epoch_atomic(
            self.epoch_file,
            {"epoch_id": "ep-init-1", "sock_path": str(self.rt_dir / "ep1.sock"), "pid": 999999},
        )
        env = self._isolated_env()
        env["AGY_MCP_EPOCH_POLL_SEC"] = "0.05"
        proc = subprocess.Popen(
            [sys.executable, "-B", str(SHIM_PATH)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        try:
            _send_ndjson(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26"},
                },
            )
            init_reply = _read_ndjson_line(proc)
            self.assertEqual(init_reply["id"], 1)
            self.assertEqual(init_reply["result"]["protocolVersion"], "2025-03-26")
            self.assertEqual(init_reply["result"]["capabilities"]["tools"]["listChanged"], True)
            self.assertEqual(init_reply["result"]["serverInfo"]["version"], "3.2.0")

            _send_ndjson(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-11-25"},
                },
            )
            init_g3 = _read_ndjson_line(proc)
            self.assertEqual(init_g3["result"]["protocolVersion"], "2025-11-25")

            _send_ndjson(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})
            time.sleep(0.08)

            mcp_worker.write_active_epoch_atomic(
                self.epoch_file,
                {"epoch_id": "ep-init-2", "sock_path": str(self.rt_dir / "ep2.sock"), "pid": 999999},
            )
            notif = _read_ndjson_line(proc, timeout=3.0)
            self.assertEqual(notif.get("method"), "notifications/tools/list_changed")
        finally:
            if proc.stdin:
                proc.stdin.close()
            proc.wait(timeout=5.0)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

    def test_shim_eof_fuse_mutating_fast_fail_vs_safe_retry(self) -> None:
        eof_sock = self.rt_dir / "eof_mock.sock"
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(eof_sock))
        srv.listen(8)
        accepted_count = [0]
        stop_srv = threading.Event()

        def _drop_loop() -> None:
            srv.settimeout(0.1)
            while not stop_srv.is_set():
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                accepted_count[0] += 1
                try:
                    conn.recv(4096)
                except OSError:
                    pass
                conn.close()

        t_srv = threading.Thread(target=_drop_loop, daemon=True)
        t_srv.start()

        try:
            mcp_worker.write_active_epoch_atomic(
                self.epoch_file,
                {"epoch_id": "ep-eof-test", "sock_path": str(eof_sock), "pid": 999999},
            )
            env = self._isolated_env()
            proc = subprocess.Popen(
                [sys.executable, "-B", str(SHIM_PATH)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
            try:
                _send_ndjson(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
                _read_ndjson_line(proc)

                t0 = time.monotonic()
                _send_ndjson(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": 99,
                        "method": "tools/call",
                        "params": {"name": "run", "arguments": {"prompt": "test eof"}},
                    },
                )
                err_reply = _read_ndjson_line(proc, timeout=2.0)
                elapsed_ms = (time.monotonic() - t0) * 1000.0
                self.assertEqual(err_reply["id"], 99)
                self.assertEqual(err_reply["error"]["code"], -32098)
                self.assertEqual(err_reply["error"]["message"], "MCP_WORKER_EOF: check bridge_jobs before retry")
                self.assertEqual(err_reply["error"]["data"], {"epoch": "ep-eof-test", "retriable": False})
                self.assertLess(elapsed_ms, 150.0)
                self.assertEqual(accepted_count[0], 1)

                # Safe read-only tool retries ONCE via newly spawned worker and succeeds.
                _send_ndjson(proc, {"jsonrpc": "2.0", "id": 100, "method": "tools/list", "params": {}})
                list_reply = _read_ndjson_line(proc, timeout=5.0)
                self.assertEqual(list_reply["id"], 100)
                tool_names = [t["name"] for t in list_reply["result"]["tools"]]
                self.assertIn("run", tool_names)
                self.assertIn("autopilot", tool_names)
            finally:
                if proc.stdin:
                    proc.stdin.close()
                proc.wait(timeout=5.0)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()
        finally:
            stop_srv.set()
            srv.close()

    def test_worker_10_concurrent_sessions_schema_compat_and_cancel(self) -> None:
        sock_path = self.rt_dir / "epoch_conc.sock"
        ready = threading.Event()
        drain = mcp_worker.DrainController()
        with mock.patch.dict(os.environ, self._isolated_env()):
            srv_thread = threading.Thread(
                target=mcp_worker.serve_worker,
                args=("ep-conc", sock_path),
                kwargs={
                    "active_epoch_file": self.epoch_file,
                    "repo_root": REPO_ROOT,
                    "drain_timeout_s": 5.0,
                    "epoch_poll_s": 0.1,
                    "write_active_epoch": True,
                    "ready_event": ready,
                    "drain_controller": drain,
                },
                daemon=True,
            )
            srv_thread.start()
            self.assertTrue(ready.wait(timeout=5.0))
            self.assertTrue(mcp_worker.ping_worker_sock(sock_path, timeout=0.5))

            try:
                # 10 concurrent sessions via UDS without head-of-line blocking
                results: List[Dict[str, Any]] = []
                res_lock = threading.Lock()
                errors: List[str] = []

                def _call_session(idx: int) -> None:
                    try:
                        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                            s.settimeout(5.0)
                            s.connect(str(sock_path))
                            env_msg = {
                                "shim_proto": 1,
                                "context": {
                                    "cwd": str(self.tmp_path / f"ws_{idx}"),
                                    "session_id": f"sess-{idx}",
                                    "env": {"AGY_BRIDGE_JOBS_DIR": str(self.jobs_dir)},
                                },
                                "rpc": {
                                    "jsonrpc": "2.0",
                                    "id": idx,
                                    "method": "tools/call",
                                    "params": {
                                        "name": "bridge_status",
                                        "arguments": {"deprecated_field": "ignored"},
                                    },
                                },
                            }
                            mcp_worker.send_uds_msg(s, env_msg)
                            reply = mcp_worker.recv_uds_msg(s)
                            with res_lock:
                                results.append(reply or {})
                    except Exception as exc:
                        with res_lock:
                            errors.append(f"{idx}: {exc}")

                threads = [threading.Thread(target=_call_session, args=(i,)) for i in range(10)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=8.0)

                self.assertEqual(errors, [])
                self.assertEqual(len(results), 10)
                for rep in results:
                    self.assertFalse(rep["result"]["isError"])

                # Verify SchemaCompatAdapter maps N-1 aliases cleanly and drops unknown fields
                adapter = mcp_worker.SchemaCompatAdapter({"run": {"prompt", "task_type", "timeout_seconds"}})
                adapted = adapter.adapt_rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": 7,
                        "method": "tools/call",
                        "params": {
                            "name": "bridge_run",
                            "arguments": {"instructions": "hi", "timeout": 42, "legacy_unused": 123},
                        },
                    }
                )
                self.assertEqual(adapted["params"]["name"], "run")
                self.assertEqual(adapted["params"]["arguments"], {"prompt": "hi", "timeout_seconds": 42})

                # Verify notifications/cancelled aborts an in-flight jobs(wait) call promptly
                job_file = self.jobs_dir / "bg-cancel-1.json"
                job_file.write_text(
                    json.dumps({"job_id": "bg-cancel-1", "status": "running", "pid": os.getpid()}),
                    encoding="utf-8",
                )
                env = self._isolated_env()
                shim_proc = subprocess.Popen(
                    [sys.executable, "-B", str(SHIM_PATH)],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=env,
                )
                try:
                    _send_ndjson(shim_proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
                    _read_ndjson_line(shim_proc)

                    t0 = time.monotonic()
                    _send_ndjson(
                        shim_proc,
                        {
                            "jsonrpc": "2.0",
                            "id": 55,
                            "method": "tools/call",
                            "params": {
                                "name": "jobs",
                                "arguments": {"action": "wait", "job_id": "bg-cancel-1", "timeout_seconds": 30},
                            },
                        },
                    )
                    time.sleep(0.15)
                    _send_ndjson(
                        shim_proc,
                        {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 55}},
                    )
                    wait_reply = _read_ndjson_line(shim_proc, timeout=3.0)
                    self.assertEqual(wait_reply["id"], 55)
                    self.assertTrue(wait_reply["result"]["isError"])
                    self.assertIn("cancelled", wait_reply["result"]["content"][0]["text"].lower())
                    self.assertLess(time.monotonic() - t0, 3.0)
                finally:
                    if shim_proc.stdin:
                        shim_proc.stdin.close()
                    shim_proc.wait(timeout=5.0)
                    if shim_proc.stdout:
                        shim_proc.stdout.close()
                    if shim_proc.stderr:
                        shim_proc.stderr.close()
            finally:
                drain.begin_drain()
                # Trigger epoch watcher / shutdown
                mcp_worker.write_active_epoch_atomic(
                    self.epoch_file,
                    {"epoch_id": "ep-done", "sock_path": str(self.rt_dir / "ep_done.sock"), "pid": 999999},
                )
                srv_thread.join(timeout=5.0)
                self.assertFalse(sock_path.exists())

    def test_shim_thundering_herd_single_worker_spawn(self) -> None:
        env = self._isolated_env()
        procs: List[subprocess.Popen] = []
        outputs: List[Dict[str, Any]] = []
        for idx in range(6):
            p = subprocess.Popen(
                [sys.executable, "-B", str(SHIM_PATH)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
            procs.append(p)
        try:
            payload = (
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
                + "\n"
                + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
                + "\n"
            ).encode("utf-8")
            results_map: Dict[int, Any] = {}
            res_lock = threading.Lock()

            def _run_client(idx: int, proc: subprocess.Popen) -> None:
                out_bytes, _ = proc.communicate(input=payload, timeout=10.0)
                lines = [json.loads(line) for line in out_bytes.decode("utf-8").splitlines() if line.strip()]
                with res_lock:
                    results_map[idx] = {"rc": proc.returncode, "lines": lines}

            threads = [threading.Thread(target=_run_client, args=(i, p)) for i, p in enumerate(procs)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=12.0)
            for i in range(len(procs)):
                outputs.append(results_map[i])

            for item in outputs:
                self.assertEqual(item["rc"], 0)
                ids = {m.get("id"): m for m in item["lines"]}
                self.assertIn(1, ids)
                self.assertIn(2, ids)
                self.assertIn("tools", ids[2]["result"])

            ep = mcp_worker.read_active_epoch(self.epoch_file)
            self.assertIsNotNone(ep)
            self.assertTrue(mcp_worker.ping_worker_sock(Path(ep["sock_path"]), timeout=0.5))
            sock_files = list(self.rt_dir.glob("e_*.sock"))
            self.assertEqual(len(sock_files), 1)
        finally:
            for p in procs:
                if p.poll() is None:
                    p.kill()

    def test_upgrade_ops_xdg_staging_flip_drain_and_rollback(self) -> None:
        paths = upgrade_ops.resolve_xdg_paths(
            env={
                "HOME": str(self.home_dir),
                "XDG_CONFIG_HOME": str(self.tmp_path / "xdg_cfg"),
                "XDG_STATE_HOME": str(self.tmp_path / "xdg_state"),
                "XDG_RUNTIME_DIR": str(self.rt_dir),
            }
        )
        self.assertEqual(paths["config_dir"], self.tmp_path / "xdg_cfg" / "agy-gemini-bridge")
        self.assertEqual(paths["state_dir"], self.tmp_path / "xdg_state" / "agy-gemini-bridge")
        self.assertTrue(str(paths["runtime_dir"]).startswith(str(self.rt_dir)))

        fallback_paths = upgrade_ops.resolve_xdg_paths(env={"HOME": str(self.home_dir)})
        self.assertTrue(str(fallback_paths["runtime_dir"]).startswith("/tmp/agy-bridge-"))

        # Create temp git bare origin + clone repo with minimal valid worker/server tree
        origin_dir = self.tmp_path / "origin.git"
        work_dir = self.tmp_path / "repo_clone"
        subprocess.run(["git", "init", "--bare", str(origin_dir)], check=True, capture_output=True)
        subprocess.run(["git", "clone", str(origin_dir), str(work_dir)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work_dir), "config", "user.email", "ci@example.com"], check=True)
        subprocess.run(["git", "-C", str(work_dir), "config", "user.name", "CI"], check=True)

        scripts_dir = work_dir / "plugins" / "agy-gemini-bridge" / "scripts"
        scripts_dir.mkdir(parents=True, exist_ok=True)
        for rel in (
            "mcp_worker.py",
            "upgrade_ops.py",
            "dx_ops.py",
            "autopilot.py",
            "guard_ops.py",
            "web_relay.py",
            "analytics.py",
            "pool_router.py",
            "_bridge_util.py",
            "plugins/agy-gemini-bridge/scripts/mcp_server.py",
            "plugins/agy-gemini-bridge/scripts/mcp_shim.py",
        ):
            src_f = REPO_ROOT / rel
            if src_f.is_file():
                dst_f = work_dir / rel
                dst_f.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_f, dst_f)

        subprocess.run(["git", "-C", str(work_dir), "add", "-A"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work_dir), "commit", "-m", "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work_dir), "push", "origin", "HEAD"], check=True, capture_output=True)

        env = self._isolated_env()
        env["AGY_BRIDGE_REPO_ROOT"] = str(work_dir)
        res1 = upgrade_ops.run_upgrade(work_dir, skip_pull=True, json_output=True, env=env)
        self.assertTrue(res1["ok"], msg=res1)
        self.assertLess(res1["ping_ms"], 500.0)
        pid1 = int(res1["worker_pid"])
        sock1 = Path(res1["sock_path"])
        self._spawned_pids.append(pid1)
        self.assertTrue(mcp_worker.ping_worker_sock(sock1, timeout=0.5))

        # Push valid v2 commit via secondary seed worktree and upgrade cleanly
        seed_dir = self.tmp_path / "seed"
        subprocess.run(["git", "clone", str(origin_dir), str(seed_dir)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(seed_dir), "config", "user.email", "ci@example.com"], check=True)
        subprocess.run(["git", "-C", str(seed_dir), "config", "user.name", "CI"], check=True)
        (seed_dir / "upgrade_ops.py").write_text(
            (seed_dir / "upgrade_ops.py").read_text(encoding="utf-8") + "\n# v2 marker\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(seed_dir), "add", "upgrade_ops.py"], check=True)
        subprocess.run(["git", "-C", str(seed_dir), "commit", "-m", "v2"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(seed_dir), "push", "origin", "HEAD"], check=True, capture_output=True)

        res2 = upgrade_ops.run_upgrade(work_dir, skip_pull=False, json_output=True, env=env)
        self.assertTrue(res2["ok"], msg=res2)
        self.assertNotEqual(res2["prev_head"], res2["new_head"])
        self.assertTrue(res2["prev_worker_signaled"])
        pid2 = int(res2["worker_pid"])
        self._spawned_pids.append(pid2)
        self.assertNotEqual(pid1, pid2)

        # Wait briefly for old worker 1 to drain and unlink sock1
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and sock1.exists():
            time.sleep(0.05)
        self.assertFalse(sock1.exists())

        # Push broken commit (SyntaxError) and verify pre-gate rolls back cleanly!
        (seed_dir / "dx_ops.py").write_text("def broken(:\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(seed_dir), "add", "dx_ops.py"], check=True)
        subprocess.run(["git", "-C", str(seed_dir), "commit", "-m", "broken"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(seed_dir), "push", "origin", "HEAD"], check=True, capture_output=True)

        res3 = upgrade_ops.run_upgrade(work_dir, skip_pull=False, json_output=True, env=env)
        self.assertFalse(res3["ok"])
        self.assertTrue(res3["rolled_back"])
        cur_head = subprocess.run(
            ["git", "-C", str(work_dir), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        self.assertEqual(cur_head, res2["new_head"])

    def test_install_sh_symlink_copy_dx_ops_ssot_stale_shim_and_pyproject(self) -> None:
        env = self._isolated_env()
        prefix_dir = self.tmp_path / "prefix"
        install_sh = REPO_ROOT / "install.sh"

        # Default (--symlink): direct zero-drift symlink
        proc_sym = subprocess.run(
            [str(install_sh), "--prefix", str(prefix_dir), "--symlink", "--offline", "--browser-policy", "existing-only"],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(proc_sym.returncode, 0, msg=proc_sym.stderr)
        plugin_dst = self.home_dir / guard_ops.PLUGIN_INSTALL_REL
        self.assertTrue(plugin_dst.is_symlink())

        # dx_ops recognizes symlink SSOT with zero drift
        with mock.patch.dict(os.environ, env, clear=False):
            rep = dx_ops.run_doctor(offline=True, workspace=str(self.tmp_path), repo_root=REPO_ROOT)
        plug_chk = rep["checks_by_id"]["agy_plugin"]
        self.assertEqual(plug_chk["data"]["symlink_ssot"], True)
        self.assertEqual(plug_chk["data"]["drifted_files"], [])

        # --copy fallback creates a real directory copy
        proc_copy = subprocess.run(
            [str(install_sh), "--prefix", str(prefix_dir), "--copy", "--offline", "--browser-policy", "existing-only"],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(proc_copy.returncode, 0, msg=proc_copy.stderr)
        self.assertTrue(plugin_dst.is_dir())
        self.assertFalse(plugin_dst.is_symlink())

        # _check_stale_mcp_processes recognizes mcp_shim.py + healthy active_epoch.json => PASS
        fake_proc = self.tmp_path / "proc"
        fake_proc.mkdir()
        (fake_proc / "stat").write_text("cpu 0 0 0 0\nbtime 1700000000\n", encoding="utf-8")
        p_shim = fake_proc / "424242"
        p_shim.mkdir()
        (p_shim / "cmdline").write_bytes(b"python3\x00-B\x00/opt/plugins/scripts/mcp_shim.py\x00")
        (p_shim / "stat").write_text("424242 (python3) S 1 1 1 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 100 0 0\n", encoding="utf-8")

        sock_p = self.rt_dir / "epoch_health.sock"
        ready = threading.Event()
        drain = mcp_worker.DrainController()
        srv_t = threading.Thread(
            target=mcp_worker.serve_worker,
            args=("ep-health", sock_p),
            kwargs={
                "active_epoch_file": self.epoch_file,
                "repo_root": REPO_ROOT,
                "write_active_epoch": True,
                "ready_event": ready,
                "drain_controller": drain,
            },
            daemon=True,
        )
        srv_t.start()
        self.assertTrue(ready.wait(timeout=5.0))
        try:
            stale_chk = dx_ops._check_stale_mcp_processes(
                REPO_ROOT,
                proc_root=fake_proc,
                active_epoch_file=self.epoch_file,
            )
            self.assertEqual(stale_chk["status"], "PASS")
            self.assertEqual(stale_chk["data"]["stale_count"], 0)
            self.assertEqual(stale_chk["data"]["shim_count"], 1)
            self.assertTrue(stale_chk["data"]["active_epoch_healthy"])
        finally:
            drain.begin_drain()
            mcp_worker.write_active_epoch_atomic(
                self.epoch_file,
                {"epoch_id": "ep-health-end", "sock_path": str(self.rt_dir / "none.sock"), "pid": 999999},
            )
            srv_t.join(timeout=5.0)

        # pyproject.toml metadata check
        pyproj = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('name = "agy-gemini-bridge"', pyproj)
        self.assertIn('version = "3.2.0"', pyproj)
        self.assertIn('agy-bridge = "bridge:main"', pyproj)
        self.assertIn('bridge-usage = "upgrade_ops:bridge_usage_main"', pyproj)

        # Content-Length framing through mcp_shim.py + upgrade_ops CLI --dry-run
        cl_body = json.dumps({"jsonrpc": "2.0", "id": 42, "method": "initialize", "params": {}}).encode("utf-8")
        cl_frame = f"Content-Length: {len(cl_body)}\r\n\r\n".encode("ascii") + cl_body
        cl_proc = subprocess.run(
            [sys.executable, "-B", str(SHIM_PATH)],
            input=cl_frame,
            capture_output=True,
            env=env,
            timeout=5.0,
            check=False,
        )
        self.assertEqual(cl_proc.returncode, 0, msg=cl_proc.stderr)
        self.assertTrue(cl_proc.stdout.startswith(b"Content-Length:"))
        self.assertIn(b'"listChanged":true', cl_proc.stdout)

        cli_up = subprocess.run(
            [sys.executable, "-B", str(REPO_ROOT / "upgrade_ops.py"), "--repo", str(REPO_ROOT), "--dry-run", "--skip-pull", "--json"],
            capture_output=True,
            text=True,
            env=env,
            timeout=5.0,
            check=False,
        )
        self.assertEqual(cli_up.returncode, 0, msg=cli_up.stderr)
        up_json = json.loads(cli_up.stdout)
        self.assertTrue(up_json["ok"])
        self.assertTrue(up_json["dry_run"])

    def test_upgrade_ops_version_lockstep_and_dynamic_server_version(self) -> None:
        mcp_srv_src = (REPO_ROOT / "plugins" / "agy-gemini-bridge" / "scripts" / "mcp_server.py").read_text(
            encoding="utf-8"
        )
        self.assertIn(f'SERVER_VERSION = "{upgrade_ops.UPGRADE_OPS_VERSION}"', mcp_srv_src)
        self.assertEqual(upgrade_ops.UPGRADE_OPS_VERSION, "3.2.0")

        origin_dir = self.tmp_path / "origin_ver.git"
        work_dir = self.tmp_path / "repo_ver"
        subprocess.run(["git", "init", "--bare", str(origin_dir)], check=True, capture_output=True)
        subprocess.run(["git", "clone", str(origin_dir), str(work_dir)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work_dir), "config", "user.email", "ci@example.com"], check=True)
        subprocess.run(["git", "-C", str(work_dir), "config", "user.name", "CI"], check=True)
        for rel in (
            "upgrade_ops.py",
            "mcp_worker.py",
            "bridge.py",
            "dx_ops.py",
            "autopilot.py",
            "guard_ops.py",
            "web_relay.py",
            "analytics.py",
            "pool_router.py",
            "_bridge_util.py",
            "plugins/agy-gemini-bridge/scripts/mcp_server.py",
            "plugins/agy-gemini-bridge/scripts/mcp_shim.py",
        ):
            src_f = REPO_ROOT / rel
            if src_f.is_file():
                dst_f = work_dir / rel
                dst_f.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_f, dst_f)

        custom_srv = work_dir / "plugins" / "agy-gemini-bridge" / "scripts" / "mcp_server.py"
        custom_srv.write_text(
            custom_srv.read_text(encoding="utf-8").replace('SERVER_VERSION = "3.2.0"', 'SERVER_VERSION = "3.2.9"'),
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(work_dir), "add", "-A"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work_dir), "commit", "-m", "bump"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work_dir), "push", "origin", "HEAD"], check=True, capture_output=True)

        env = self._isolated_env()
        env["AGY_BRIDGE_REPO_ROOT"] = str(work_dir)
        res = upgrade_ops.run_upgrade(work_dir, skip_pull=True, json_output=True, env=env)
        self.assertTrue(res["ok"], msg=res)
        self._spawned_pids.append(int(res["worker_pid"]))
        self.assertEqual(res["server_version"], "3.2.9")
        epoch_data = mcp_worker.read_active_epoch(self.epoch_file)
        self.assertIsNotNone(epoch_data)
        assert epoch_data is not None
        self.assertEqual(epoch_data.get("server_version"), "3.2.9")


if __name__ == "__main__":
    unittest.main()
