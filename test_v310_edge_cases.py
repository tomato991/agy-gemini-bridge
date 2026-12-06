#!/usr/bin/env python3
"""Behavior-only edge-case tests for agy-gemini-bridge v3.1.0."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

REPO_ROOT = Path(__file__).resolve().parent
SHIM_PATH = REPO_ROOT / "plugins" / "agy-gemini-bridge" / "scripts" / "mcp_shim.py"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import mcp_worker  # noqa: E402
import network_profile  # noqa: E402
import relay_daemon  # noqa: E402
import upgrade_ops  # noqa: E402
import web_relay  # noqa: E402


def _load_shim_module() -> Any:
    spec = importlib.util.spec_from_file_location("mcp_shim_v310_test", str(SHIM_PATH))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _isolated_env(tmp_path: Path, xdg_rt: Path) -> Dict[str, str]:
    home_dir = tmp_path / "home"
    cfg_dir = tmp_path / "xdg_cfg"
    state_dir = tmp_path / "xdg_state"
    data_dir = tmp_path / "xdg_data"
    for d in (home_dir, cfg_dir, state_dir, data_dir, xdg_rt):
        d.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.update(
        {
            "HOME": str(home_dir),
            "XDG_CONFIG_HOME": str(cfg_dir),
            "XDG_STATE_HOME": str(state_dir),
            "XDG_DATA_HOME": str(data_dir),
            "XDG_RUNTIME_DIR": str(xdg_rt),
            "AGY_BRIDGE_REPO_ROOT": str(REPO_ROOT),
            "AGY_MCP_EPOCH_POLL_SEC": "0.1",
            "PYTHONPYCACHEPREFIX": str(tmp_path / "pycache"),
        }
    )
    env.pop("AGY_BRIDGE_RUNTIME_DIR", None)
    env.pop("AGY_MCP_ACTIVE_EPOCH_FILE", None)
    return env


def test_safe_uds_sock_path_fallback_and_worker_perms(tmp_path: Path) -> None:
    shim_mod = _load_shim_module()
    long_dir = tmp_path / ("var_folders_macos_tmpdir_segment_" * 4)
    assert len(str(long_dir).encode("utf-8")) > 100

    for fn in (mcp_worker.safe_uds_sock_path, upgrade_ops.safe_uds_sock_path, shim_mod.safe_uds_sock_path):
        p = fn(long_dir, "shim-1764950000-abcdef")
        encoded_len = len(str(p).encode("utf-8"))
        assert encoded_len <= 103, f"UDS path exceeded macOS sun_path budget: {encoded_len} bytes ({p})"
        assert p.name.startswith("e_") and p.name.endswith(".sock")
        assert len(p.name) <= 17
        assert str(p).startswith("/tmp/ab-")

    # Verify a genuinely short runtime_dir stays in place with ultra-short filename
    import tempfile as _tempfile
    with _tempfile.TemporaryDirectory(dir="/tmp", prefix="ab_") as short_td:
        short_dir = Path(short_td)
        short_p = mcp_worker.safe_uds_sock_path(short_dir, "ep_short_v310")
        assert short_p.parent == short_dir
        assert len(str(short_p).encode("utf-8")) <= 95

    # Verify serve_worker automatically falls back, binds cleanly, and enforces 0o700 dir / 0o600 sock
    long_sock_req = long_dir / "epoch_very_long_macos_untrimmed_socket_name.sock"
    epoch_file = tmp_path / "active_epoch.json"
    ready = threading.Event()
    drain = mcp_worker.DrainController()
    fallback_sock: Path | None = None
    srv_t = threading.Thread(
        target=mcp_worker.serve_worker,
        args=("edge-long-1234", long_sock_req),
        kwargs={
            "active_epoch_file": epoch_file,
            "repo_root": REPO_ROOT,
            "write_active_epoch": True,
            "ready_event": ready,
            "drain_controller": drain,
            "epoch_poll_s": 0.1,
        },
        daemon=True,
    )
    srv_t.start()
    try:
        assert ready.wait(timeout=5.0)
        ep = mcp_worker.read_active_epoch(epoch_file)
        assert isinstance(ep, dict)
        fallback_sock = Path(ep["sock_path"])
        assert len(str(fallback_sock).encode("utf-8")) <= 103
        assert fallback_sock.exists()
        assert stat.S_IMODE(fallback_sock.stat().st_mode) == 0o600
        assert stat.S_IMODE(fallback_sock.parent.stat().st_mode) == 0o700
        assert mcp_worker.ping_worker_sock(fallback_sock, timeout=1.0)
    finally:
        drain.begin_drain()
        mcp_worker.write_active_epoch_atomic(
            epoch_file,
            {"epoch_id": "edge-stop", "sock_path": str(tmp_path / "gone.sock"), "pid": 999999},
        )
        srv_t.join(timeout=5.0)
        if fallback_sock is not None and fallback_sock.exists():
            fallback_sock.unlink()


def test_mcp_shim_long_runtime_dir_and_chunked_content_length(tmp_path: Path) -> None:
    long_rt = tmp_path / ("macos_long_runtime_" * 6)
    env = _isolated_env(tmp_path, long_rt)
    epoch_file = long_rt / f"agy-bridge-{os.getuid() if hasattr(os, 'getuid') else 0}" / "active_epoch.json"

    proc = subprocess.Popen(
        [sys.executable, "-u", "-B", str(SHIM_PATH)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    spawned_sock: Path | None = None
    try:
        assert proc.stdin is not None and proc.stdout is not None
        req1 = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}).encode("utf-8")
        req2 = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}).encode("utf-8")
        stream_bytes = (
            f"Content-Length: {len(req1)}\r\n\r\n".encode("ascii")
            + req1
            + f"Content-Length: {len(req2)}\r\n\r\n".encode("ascii")
            + req2
        )
        # Deliver in tiny fragmented chunks (1..5 bytes) over an unbuffered pipe.
        idx = 0
        step = 1
        while idx < len(stream_bytes):
            chunk = stream_bytes[idx : idx + step]
            proc.stdin.write(chunk)
            proc.stdin.flush()
            idx += len(chunk)
            step = (step % 5) + 1
            time.sleep(0.002)
        proc.stdin.close()

        out_bytes = proc.stdout.read()
        stderr_bytes = proc.stderr.read() if proc.stderr is not None else b""
        rc = proc.wait(timeout=10.0)
        assert rc == 0, stderr_bytes.decode("utf-8", errors="replace")

        messages: List[Dict[str, Any]] = []
        pos = 0
        while pos < len(out_bytes):
            hdr_end = out_bytes.find(b"\r\n\r\n", pos)
            assert hdr_end != -1, out_bytes[pos:]
            hdr = out_bytes[pos:hdr_end].decode("ascii")
            cl_val = int(hdr.split(":", 1)[1].strip())
            body_start = hdr_end + 4
            body = out_bytes[body_start : body_start + cl_val]
            assert len(body) == cl_val
            messages.append(json.loads(body.decode("utf-8")))
            pos = body_start + cl_val

        by_id = {m.get("id"): m for m in messages}
        assert by_id[1]["result"]["serverInfo"]["version"] == "3.2.0"
        assert "tools" in by_id[2]["result"]

        ep = mcp_worker.read_active_epoch(epoch_file)
        assert isinstance(ep, dict)
        spawned_sock = Path(ep["sock_path"])
        assert len(str(spawned_sock).encode("utf-8")) <= 103
        assert stat.S_IMODE(spawned_sock.stat().st_mode) == 0o600
    finally:
        if proc.poll() is None:
            proc.kill()
        ep_end = mcp_worker.read_active_epoch(epoch_file)
        if isinstance(ep_end, dict) and ep_end.get("pid"):
            try:
                os.kill(int(ep_end["pid"]), 15)
            except OSError:
                pass
        if spawned_sock is not None and spawned_sock.exists():
            try:
                spawned_sock.unlink()
            except OSError:
                pass


def test_network_profile_exact_utf16_surrogate_counting() -> None:
    sample = "A\U0001F600B"
    assert len(sample) == 3
    assert network_profile.utf16_len(sample) == 4
    classified = network_profile.classify_payload_transport(sample)
    assert classified["utf16_chars"] == 4
    assert classified["utf8_bytes"] == 6
    assert classified["tier"] == "inline_paste"

    # 45 astral chars = 45 Python chars, but 90 UTF-16 code units (> 80 max_turn_chars)
    astral_payload = "\U0001F600" * 45
    assert len(astral_payload) == 45
    assert network_profile.utf16_len(astral_payload) == 90
    turns = network_profile.split_two_turn_warmup(astral_payload, max_turn_chars=80)
    assert len(turns) >= 2
    for t in turns:
        assert network_profile.utf16_len(t) <= 80


def test_wait_ready_timeout_soft_reload_grace_and_diagnostics() -> None:
    relay_py = web_relay._build_browser_harness_relay_script(
        task_id="t_v310_ready",
        task_text="Ping",
        candidates=["4 Neon"],
    )
    assert "def _wait_ready(max_wait=35.0):" in relay_py
    assert "AGY_BRIDGE_READY_TIMEOUT_S" in relay_py
    assert "location.reload()" in relay_py
    assert 'button[aria-label*="mode" i]' in relay_py
    assert "timeout_waiting_for_gemini_ready(url=" in relay_py
    assert "readyState=" in relay_py
    assert "hasBox=" in relay_py
    assert "hasModeBtn=" in relay_py

    daemon_js = relay_daemon._build_warm_pool_worker_script(
        worker_sock_path="/tmp/dummy.sock",
        task_space_name="ts-v310",
        pool_size=1,
        default_gemini_url="https://gemini.google.com/app",
        prewarm_on_start=False,
    )
    assert "maxWaitMs = 35000" in daemon_js
    assert "AGY_BRIDGE_READY_TIMEOUT_S" in daemon_js
    assert "Date.now() - boxFirstSeenAt >= 2000" in daemon_js
    assert "timeout_waiting_for_gemini_ready(url=${diag.url},readyState=${diag.readyState},hasBox=${diag.hasBox},hasModeBtn=${diag.hasModeBtn})" in daemon_js

    node_bin = shutil.which("node")
    if node_bin:
        start_idx = daemon_js.index("async function checkAuth(")
        end_idx = daemon_js.index("function isCustomGemUrl(")
        harness_js = daemon_js[start_idx:end_idx] + r"""
(async () => {
  // Case 1: box visible without modeBtn proceeds ready after 2s grace
  let t = 0;
  const origNow = Date.now;
  Date.now = () => t;
  const pageGrace = {
    url: () => "https://gemini.google.com/app",
    evaluate: async (fn) => {
      const s = fn.toString();
      if (s.includes("authSel") || s.includes("servicelogin")) return "";
      if (s.includes("boxVis")) return { boxVis: true, modeVis: false, readyState: "complete", textLen: 120 };
      return { signinVis: false, url: "https://gemini.google.com/app", readyState: "complete", hasBox: true, hasModeBtn: false };
    },
    waitForTimeout: async (ms) => { t += ms; },
    reload: async () => {},
  };
  const rGrace = await waitReady(pageGrace, 10000);
  if (!rGrace.ok || rGrace.reason !== "box_ready_mode_picker_deferred" || t > 3000) {
    throw new Error("Expected 2s modeBtn grace, got " + JSON.stringify({ rGrace, t }));
  }

  // Case 2: stuck hydration triggers 1-time reload >= 15s and emits structured timeout diagnostics
  t = 0;
  let reloadCount = 0;
  const pageTimeout = {
    url: () => "https://gemini.google.com/app",
    evaluate: async (fn) => {
      const s = fn.toString();
      if (s.includes("authSel") || s.includes("servicelogin")) return "";
      if (s.includes("boxVis")) return { boxVis: false, modeVis: false, readyState: "interactive", textLen: 10 };
      return { signinVis: false, url: "https://gemini.google.com/app", readyState: "interactive", hasBox: false, hasModeBtn: false };
    },
    waitForTimeout: async (ms) => { t += ms; },
    reload: async () => { reloadCount += 1; },
  };
  const rTimeout = await waitReady(pageTimeout, 20000);
  Date.now = origNow;
  if (reloadCount !== 1) {
    throw new Error("Expected single soft reload, got " + reloadCount);
  }
  const expected = "timeout_waiting_for_gemini_ready(url=https://gemini.google.com/app,readyState=interactive,hasBox=false,hasModeBtn=false)";
  if (rTimeout.ok || rTimeout.reason !== expected) {
    throw new Error("Unexpected timeout reason: " + rTimeout.reason);
  }
  console.log("NODE_WAITREADY_OK");
})();
"""
        proc = subprocess.run([node_bin, "-e", harness_js], capture_output=True, text=True, timeout=10.0, check=False)
        assert proc.returncode == 0, proc.stderr + proc.stdout
        assert "NODE_WAITREADY_OK" in proc.stdout
