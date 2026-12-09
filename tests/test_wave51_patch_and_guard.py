#!/usr/bin/env python3
"""Behavior-only offline tests for Wave 5.1 patch verify/rollback and guard log pre-compaction."""

from __future__ import annotations

import io
import json
import os
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "plugins" / "agy-gemini-bridge" / "scripts"

for _p in (REPO_ROOT, SCRIPTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import _bridge_util  # noqa: E402
import agy_guard  # noqa: E402
import patch_applier  # noqa: E402


class _UdsCaptureServer:
    """Real AF_UNIX stream server capturing UDS frames."""

    def __init__(self, sock_path: Path, epoch_path: Path) -> None:
        self.sock_path = sock_path
        self.epoch_path = epoch_path
        self.frames: List[Dict[str, Any]] = []
        self._lock = threading.Lock()
        self._srv: Optional[socketserver.UnixStreamServer] = None
        self._thread: Optional[threading.Thread] = None

    def __enter__(self) -> "_UdsCaptureServer":
        if self.sock_path.exists():
            self.sock_path.unlink()
        parent = self

        class _Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                msg = _bridge_util.uds_read_frame(self.request)
                if isinstance(msg, dict):
                    with parent._lock:
                        parent.frames.append(msg)

        class _Srv(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True

        self._srv = _Srv(str(self.sock_path), _Handler)
        self._thread = threading.Thread(target=self._srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self._thread.start()
        self.epoch_path.write_text(
            json.dumps({"epoch_id": "w51-ep-1", "sock_path": str(self.sock_path), "pid": os.getpid()}),
            encoding="utf-8",
        )
        return self

    def __exit__(self, *_exc: Any) -> None:
        if self._srv is not None:
            self._srv.shutdown()
            self._srv.server_close()
        if self._thread is not None:
            self._thread.join(timeout=1.0)

    def wait_for(self, count: int, timeout: float = 1.0) -> List[Dict[str, Any]]:
        dl = time.monotonic() + timeout
        while time.monotonic() < dl:
            with self._lock:
                if len(self.frames) >= count:
                    return list(self.frames)
            time.sleep(0.01)
        with self._lock:
            return list(self.frames)


def _init_git_repo(repo: Path, files: Dict[str, str]) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True)
    for rel, content in files.items():
        tgt = repo / rel
        tgt.parent.mkdir(parents=True, exist_ok=True)
        tgt.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo), check=True, capture_output=True, text=True).stdout.strip()


def _install_stub_log_compactor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    mod_dir = tmp_path / "stub_mods"
    mod_dir.mkdir(parents=True, exist_ok=True)
    (mod_dir / "log_compactor.py").write_text(
        '''import re

def is_pure_sleep_command(cmd: str) -> bool:
    s = (cmd or "").strip()
    return bool(re.match(r"^(?:sleep\\s+\\d+|start-sleep\\s+.*\\d+|timeout\\s+/t\\s+\\d+)$", s, re.I))

def compact_command_output(stdout: str, stderr: str = "", *, tool: str = "", exit_code: int = 1, max_chars: int = 4000):
    combined = "\\n".join(p for p in ((stdout or "").strip(), (stderr or "").strip()) if p)
    lines = [ln for ln in combined.splitlines() if ln.strip()]
    kept = [ln for ln in lines if not ln.startswith("NOISE:")]
    summary = "\\n".join(kept)
    if len(summary) > max_chars:
        summary = summary[-max_chars:]
    fw = "pytest" if "=== test session starts ===" in combined else "generic"
    return {
        "compacted": len(summary) < len(combined),
        "summary": summary,
        "original_chars": len(combined),
        "compacted_chars": len(summary),
        "saved_pct": round(max(0.0, (1.0 - len(summary) / max(1, len(combined))) * 100.0), 1),
        "framework": fw,
    }
''',
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(mod_dir))
    monkeypatch.delitem(sys.modules, "log_compactor", raising=False)
    return mod_dir


def _read_funnel(tdir: Path) -> List[Dict[str, Any]]:
    fp = tdir / "guard_funnel.jsonl"
    if not fp.is_file():
        return []
    return [json.loads(ln) for ln in fp.read_text(encoding="utf-8").splitlines() if ln.strip()]


@pytest.fixture
def guard_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Path]:
    home = tmp_path / "home"
    tdir = tmp_path / "telemetry"
    broot = tmp_path / "bridge_work"
    cdir = tmp_path / "cache"
    jdir = tmp_path / "jobs"
    rtdir = Path(tempfile.mkdtemp(prefix="agy_w51_rt_", dir="/tmp"))
    non_tmp = Path("/dev/shm") if (Path("/dev/shm").is_dir() and os.access("/dev/shm", os.W_OK)) else Path("/var/tmp")
    repo = Path(tempfile.mkdtemp(prefix="agy_w51_repo_", dir=str(non_tmp)))
    for d in (home, tdir, broot, cdir, jdir):
        d.mkdir(parents=True, exist_ok=True)
    _init_git_repo(repo, {"app.py": "x = 1\n"})
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AGY_BRIDGE_HOME", str(home))
    monkeypatch.setenv("AGY_BRIDGE_TELEMETRY_DIR", str(tdir))
    monkeypatch.setenv("AGY_BRIDGE_ROOT", str(broot))
    monkeypatch.setenv("AGY_GUARD_CACHE_DIR", str(cdir))
    monkeypatch.setenv("AGY_GUARD_JOBS_DIR", str(jdir))
    monkeypatch.setenv("AGY_BRIDGE_RUNTIME_DIR", str(rtdir))
    monkeypatch.setenv("AGY_BRIDGE_NO_LAUNCH", "1")
    monkeypatch.setenv("AGY_BRIDGE_DISABLE_HEALTH_KEEPWARM", "1")
    monkeypatch.setenv("AGY_BRIDGE_GUARD_MODE", "hybrid")
    monkeypatch.setenv("AGY_BRIDGE_AUTOPILOT", "1")
    monkeypatch.setenv("AGY_BRIDGE_BROWSER_POLICY", "existing-first")
    try:
        yield {"home": home, "telemetry": tdir, "bridge_root": broot, "cache": cdir, "jobs": jdir, "rt": rtdir, "repo": repo}
    finally:
        import shutil
        shutil.rmtree(rtdir, ignore_errors=True)
        shutil.rmtree(repo, ignore_errors=True)


@pytest.mark.parametrize(
    "bad_cmd",
    [
        "",
        "   ",
        "x" * 2049,
        "echo ok\x00rm -rf",
        "sleep 5",
        "sleep 1.5s",
        "Start-Sleep -Seconds 3",
        "timeout /t 10",
    ],
)
def test_patch_verify_prevalidation_rejects_invalid_before_mutation(tmp_path: Path, bad_cmd: str) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"a.py": "val = 1\n"})
    env = patch_applier.parse_patch_v1(
        "@@AGY_PATCH_V1 base=HEAD\n"
        "@@FILE: a.py OP=MODIFY\n"
        "<<<<SEARCH\nval = 1\n====REPLACE\nval = 99\n>>>>END\n"
        "@@END_AGY_PATCH_V1\n"
    )
    with pytest.raises(patch_applier.PatchError):
        patch_applier.apply_patch_v1(env, repo, verify_cmd=bad_cmd)
    assert (repo / "a.py").read_text(encoding="utf-8") == "val = 1\n"


def test_patch_verify_pass_and_rollback_preserves_bytes_and_modes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(
        repo,
        {
            "run.sh": "#!/bin/sh\necho old\n",
            "obsolete.txt": "keep me if rolled back\n",
        },
    )
    os.chmod(repo / "run.sh", 0o755)
    os.chmod(repo / "obsolete.txt", 0o640)

    env = patch_applier.parse_patch_v1(
        "@@AGY_PATCH_V1 base=HEAD\n"
        "@@FILE: run.sh OP=MODIFY\n"
        "<<<<SEARCH\necho old\n====REPLACE\necho new\n>>>>END\n"
        "@@FILE: nested/created.py OP=CREATE\n"
        "<<<<SEARCH\n====REPLACE\nCREATED = True\n>>>>END\n"
        "@@FILE: obsolete.txt OP=DELETE\n"
        "@@END_AGY_PATCH_V1\n"
    )

    fail_res = patch_applier.apply_patch_v1(
        env,
        repo,
        verify_cmd=f"{sys.executable} -c \"import sys; print('verify_fail_marker'); sys.exit(2)\"",
        rollback_on_fail=True,
    )
    assert fail_res["ok"] is False
    assert fail_res["rolled_back"] is True
    assert fail_res["verify"]["ok"] is False
    assert fail_res["verify"]["exit_code"] == 2
    assert fail_res["verify"]["timed_out"] is False
    assert "verify_fail_marker" in fail_res["verify"]["summary"]
    assert (repo / "run.sh").read_text(encoding="utf-8") == "#!/bin/sh\necho old\n"
    assert stat.S_IMODE((repo / "run.sh").stat().st_mode) == 0o755
    assert (repo / "obsolete.txt").read_text(encoding="utf-8") == "keep me if rolled back\n"
    assert stat.S_IMODE((repo / "obsolete.txt").stat().st_mode) == 0o640
    assert not (repo / "nested" / "created.py").exists()
    assert not (repo / "nested").exists()

    pass_res = patch_applier.apply_patch_v1(
        env,
        repo,
        verify_cmd=f"{sys.executable} -c \"print('verify_ok_marker')\"",
    )
    assert pass_res["ok"] is True
    assert "rolled_back" not in pass_res
    assert pass_res["verify"]["ok"] is True
    assert pass_res["verify"]["exit_code"] == 0
    assert "verify_ok_marker" in pass_res["verify"]["summary"]
    assert "echo new" in (repo / "run.sh").read_text(encoding="utf-8")
    assert (repo / "nested" / "created.py").exists()
    assert not (repo / "obsolete.txt").exists()


def test_patch_verify_timeout_no_rollback_dry_run_and_compact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"m.py": "x = 1\n"})
    env = patch_applier.parse_patch_v1(
        "@@AGY_PATCH_V1 base=HEAD\n"
        "@@FILE: m.py OP=MODIFY\n"
        "<<<<SEARCH\nx = 1\n====REPLACE\nx = 2\n>>>>END\n"
        "@@END_AGY_PATCH_V1\n"
    )

    dry_res = patch_applier.apply_patch_v1(env, repo, dry_run=True, verify_cmd=f"{sys.executable} -c \"import sys; sys.exit(9)\"")
    assert dry_res["ok"] is True
    assert "verify" not in dry_res
    assert (repo / "m.py").read_text(encoding="utf-8") == "x = 1\n"

    to_res = patch_applier.apply_patch_v1(
        env,
        repo,
        verify_cmd=f"{sys.executable} -c \"import time; time.sleep(2)\"",
        verify_timeout_s=0.1,
        rollback_on_fail=True,
    )
    assert to_res["ok"] is False
    assert to_res["rolled_back"] is True
    assert to_res["verify"]["timed_out"] is True
    assert to_res["verify"]["exit_code"] == 124
    assert (repo / "m.py").read_text(encoding="utf-8") == "x = 1\n"

    no_rb_res = patch_applier.apply_patch_v1(
        env,
        repo,
        verify_cmd=f"{sys.executable} -c \"import sys; print('A' * 5000 + 'TAIL_END'); sys.exit(3)\"",
        rollback_on_fail=False,
        compact_verify=True,
    )
    assert no_rb_res["ok"] is False
    assert no_rb_res["rolled_back"] is False
    assert len(no_rb_res["verify"]["summary"]) <= 4000
    assert "TAIL_END" in no_rb_res["verify"]["summary"]
    assert (repo / "m.py").read_text(encoding="utf-8") == "x = 2\n"

    _install_stub_log_compactor(tmp_path, monkeypatch)
    comp_res = patch_applier.apply_patch_v1(
        patch_applier.parse_patch_v1(
            "@@AGY_PATCH_V1 base=HEAD\n"
            "@@FILE: m.py OP=MODIFY\n"
            "<<<<SEARCH\nx = 2\n====REPLACE\nx = 3\n>>>>END\n"
            "@@END_AGY_PATCH_V1\n"
        ),
        repo,
        verify_cmd=f"{sys.executable} -c \"print('=== test session starts ===\\nNOISE: x\\n1 passed in 0.1s')\"",
    )
    assert comp_res["ok"] is True
    assert comp_res["verify"]["framework"] == "pytest"
    assert "NOISE:" not in comp_res["verify"]["summary"]


def test_patch_applier_cli_verify_flags(tmp_path: Path) -> None:
    repo = tmp_path / "cli_repo"
    _init_git_repo(repo, {"v.py": "v = 1\n"})
    pf = tmp_path / "change.patch"
    pf.write_text(
        "@@AGY_PATCH_V1 base=HEAD\n"
        "@@FILE: v.py OP=MODIFY\n"
        "<<<<SEARCH\nv = 1\n====REPLACE\nv = 2\n>>>>END\n"
        "@@END_AGY_PATCH_V1\n",
        encoding="utf-8",
    )

    buf_fail = io.StringIO()
    with redirect_stdout(buf_fail):
        rc_fail = patch_applier.main(
            [str(pf), "--repo", str(repo), "--verify", f"{sys.executable} -c \"import sys; sys.exit(1)\"", "--verify-timeout", "5", "--json"]
        )
    assert rc_fail == 1
    out_fail = json.loads(buf_fail.getvalue())
    assert out_fail["ok"] is False
    assert out_fail["rolled_back"] is True
    assert (repo / "v.py").read_text(encoding="utf-8") == "v = 1\n"

    buf_norb = io.StringIO()
    with redirect_stdout(buf_norb):
        rc_norb = patch_applier.main(
            [str(pf), "--repo", str(repo), "--verify", f"{sys.executable} -c \"import sys; sys.exit(1)\"", "--no-rollback", "--no-compact-verify", "--json"]
        )
    assert rc_norb == 1
    assert json.loads(buf_norb.getvalue())["rolled_back"] is False
    assert (repo / "v.py").read_text(encoding="utf-8") == "v = 2\n"

    pf2 = tmp_path / "change2.patch"
    pf2.write_text(
        "@@AGY_PATCH_V1 base=HEAD\n"
        "@@FILE: v.py OP=MODIFY\n"
        "<<<<SEARCH\nv = 2\n====REPLACE\nv = 3\n>>>>END\n"
        "@@END_AGY_PATCH_V1\n",
        encoding="utf-8",
    )
    buf_ok = io.StringIO()
    with redirect_stdout(buf_ok):
        rc_ok = patch_applier.main(
            [str(pf2), "--repo", str(repo), "--verify", f"{sys.executable} -c \"print('ok')\"", "--json"]
        )
    assert rc_ok == 0
    assert json.loads(buf_ok.getvalue())["ok"] is True


def test_guard_log_compress_precompaction_tiers_and_offline_skip(
    guard_env: Dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, repo, tdir, rt = guard_env["home"], guard_env["repo"], guard_env["telemetry"], guard_env["rt"]
    _install_stub_log_compactor(tmp_path, monkeypatch)
    conv = {"conversationId": "conv-w51-lc", "cwd": str(repo)}

    noisy_short = ("NOISE: collecting...\n" * 300) + "FAILED tests/test_x.py::test_short\nAssertionError: bad value\n"
    noisy_mid = ("NOISE: compiling...\n" * 300) + "FAILED tests/test_mid.py::test_m\n" + ("M" * 2000)
    noisy_big = ("NOISE: verbose...\n" * 300) + "FAILED tests/test_big.py::test_b\n" + ("B" * 5000)

    cfg_path = home / ".config" / "agy-gemini-bridge" / "guard.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)

    # Explicit opt-out (p1_log_compress_precompact=False): legacy UDS dispatch parity
    cfg_path.write_text(json.dumps({"p1_log_compress_precompact": False}), encoding="utf-8")
    legacy_log = ("NOISE: legacy...\n" * 300) + "FAILED tests/test_leg.py::test_leg\n"
    with _UdsCaptureServer(rt / "w51_legacy.sock", rt / "active_epoch.json") as srv_leg:
        r_leg = agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {**conv, "toolCall": {"id": "c-leg", "name": "run_command", "args": {"CommandLine": "pytest"}}, "tool_response": {"exitCode": 1, "output": legacy_log}},
        )
        assert "overwriteResult" in r_leg
        frames_leg = srv_leg.wait_for(1, timeout=1.0)
        assert len(frames_leg) == 1
        assert frames_leg[0]["params"]["mode"] == "auto"

    # Default (p1_log_compress_precompact=True in Wave 9): 3-tier pre-compaction + overwriteResult
    cfg_path.unlink()

    with _UdsCaptureServer(rt / "w51.sock", rt / "active_epoch.json") as srv:
        r_off = agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {**conv, "toolCall": {"id": "c-off", "name": "run_command", "args": {"CommandLine": "pytest"}}, "tool_response": {"exitCode": 1, "output": noisy_short}},
        )
        assert "overwriteResult" in r_off
        msg_off = r_off["overwriteResult"]
        assert "compacted" in msg_off
        assert "FAILED tests/test_x.py::test_short" in msg_off
        time.sleep(0.05)
        assert len(srv.frames) == 0

        r_mid = agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {**conv, "toolCall": {"id": "c-mid", "name": "run_command", "args": {"CommandLine": "pytest"}}, "tool_response": {"exitCode": 1, "output": noisy_mid}},
        )
        assert "overwriteResult" in r_mid
        frames_mid = srv.wait_for(1, timeout=1.0)
        assert len(frames_mid) == 1
        assert frames_mid[0]["params"]["mode"] == "local-llm"
        assert "NOISE:" not in frames_mid[0]["params"]["prompt"]

        r_big = agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {**conv, "toolCall": {"id": "c-big", "name": "run_command", "args": {"CommandLine": "pytest"}}, "tool_response": {"exitCode": 1, "output": noisy_big}},
        )
        assert "overwriteResult" in r_big
        frames_big = srv.wait_for(2, timeout=1.0)
        assert len(frames_big) == 2
        assert frames_big[1]["params"]["mode"] == "auto"
        assert frames_big[1]["params"]["model"] == "4 Hydrogen"

    evs = _read_funnel(tdir)
    assert any(e.get("event") == "log_compress_compacted_offline" and e.get("uds_dispatched") is False for e in evs)
    assert sum(1 for e in evs if e.get("event") == "log_compress_dispatched") == 3


def test_guard_fanout_hint_uses_dynamic_tab_limits(guard_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    home = guard_env["home"]
    fanout_prompt = "Run a parallel fanout comparison across 3 modules and evaluate tradeoffs."

    res_default = agy_guard.classify_prompt_intent(fanout_prompt)
    assert res_default["would_nudge"] is True
    assert "(up to 4 tabs / 2 heavy)" in res_default["rendered_nudge"]
    assert "(up to 6 tabs / 4 heavy)" not in res_default["rendered_nudge"]

    cfg_path = home / ".config" / "agy-gemini-bridge" / "guard.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps({"max_parallel_tabs": 6, "max_heavy_tabs": 3}), encoding="utf-8")
    res_cfg = agy_guard.classify_prompt_intent(fanout_prompt)
    assert "(up to 6 tabs / 3 heavy)" in res_cfg["rendered_nudge"]

    monkeypatch.setenv("AGY_BRIDGE_MAX_PARALLEL_TABS", "5")
    monkeypatch.setenv("AGY_BRIDGE_MAX_HEAVY_TABS", "2")
    res_env = agy_guard.classify_prompt_intent(fanout_prompt)
    assert "(up to 5 tabs / 2 heavy)" in res_env["rendered_nudge"]
