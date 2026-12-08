from __future__ import annotations

import http.server
import json
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "plugins" / "agy-gemini-bridge" / "scripts"
for _p in (str(REPO_ROOT), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import autopilot


class _DummyCdpServer:
    def __init__(self) -> None:
        self._srv: Any = None
        self._thread: Any = None
        self.port: int = 0

    def __enter__(self) -> "_DummyCdpServer":
        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                body = json.dumps({"Browser": "Chrome/130.0.0.0"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _fmt: str, *_args: Any) -> None:
                return

        self._srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
        self.port = int(self._srv.server_address[1])
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        if self._srv is not None:
            self._srv.shutdown()
            self._srv.server_close()


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True, capture_output=True)


def _git_commit_file(repo: Path, rel: str, content: str, message: str) -> None:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", rel], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", message], cwd=str(repo), check=True, capture_output=True)


def test_w3_existing_first_default_and_existing_only_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AGY_BRIDGE_ROOT", str(tmp_path / "broot"))
    monkeypatch.delenv("AGY_BRIDGE_BROWSER_POLICY", raising=False)
    monkeypatch.delenv("AGY_BRIDGE_NO_LAUNCH", raising=False)
    monkeypatch.delenv("AGY_BRIDGE_EXISTING_ATTACHED_BG_DISPATCH", raising=False)

    prompt = "Compare Raft and Paxos consensus invariants"
    with _DummyCdpServer() as cdp:
        monkeypatch.setenv("AGY_BRIDGE_CDP_PORT", str(cdp.port))

        # 1. existing-first with omitted existing_attached_bg_dispatch is eligible (no double-opt-in)
        assert autopilot.is_safe_for_background_predispatch(prompt, tier="everyday") == (True, "eligible")
        assert autopilot.is_safe_for_background_predispatch(
            prompt, tier="everyday", cfg={"browser_policy": "existing-first"}
        ) == (True, "eligible")

        # 2. existing-only defaults to False unless explicitly opted in
        assert autopilot.is_safe_for_background_predispatch(
            prompt, tier="everyday", browser_policy="existing-only"
        ) == (False, "existing_chrome_policy")
        assert autopilot.is_safe_for_background_predispatch(
            prompt, tier="everyday", cfg={"browser_policy": "existing-only"}
        ) == (False, "existing_chrome_policy")

        # 3. Explicit boolean overrides (cfg / env / argument) always win
        assert autopilot.is_safe_for_background_predispatch(
            prompt, tier="everyday", cfg={"browser_policy": "existing-first", "existing_attached_bg_dispatch": False}
        ) == (False, "existing_chrome_policy")
        assert autopilot.is_safe_for_background_predispatch(
            prompt, tier="everyday", browser_policy="existing-first", existing_attached_bg_dispatch=False
        ) == (False, "existing_chrome_policy")
        assert autopilot.is_safe_for_background_predispatch(
            prompt, tier="everyday", cfg={"browser_policy": "existing-only", "existing_attached_bg_dispatch": True}
        ) == (True, "eligible")
        assert autopilot.is_safe_for_background_predispatch(
            prompt, tier="everyday", browser_policy="existing-only", existing_attached_bg_dispatch=True
        ) == (True, "eligible")

        monkeypatch.setenv("AGY_BRIDGE_EXISTING_ATTACHED_BG_DISPATCH", "0")
        assert autopilot.is_safe_for_background_predispatch(
            prompt, tier="everyday", browser_policy="existing-first"
        ) == (False, "existing_chrome_policy")

        monkeypatch.setenv("AGY_BRIDGE_EXISTING_ATTACHED_BG_DISPATCH", "1")
        assert autopilot.is_safe_for_background_predispatch(
            prompt, tier="everyday", browser_policy="existing-only"
        ) == (True, "eligible")

    # 4. When CDP is not ready under existing-first default, plan reports existing_chrome_not_ready
    monkeypatch.delenv("AGY_BRIDGE_EXISTING_ATTACHED_BG_DISPATCH", raising=False)
    plan_nr = autopilot.evaluate_predispatch_plan(
        prompt, tier="everyday", cfg={"browser_policy": "existing-first"}, chrome_ready=False, daemon_alive=False
    )
    assert plan_nr["dispatch"] is False
    assert plan_nr["reason"] == "existing_chrome_not_ready"

    plan_eo = autopilot.evaluate_predispatch_plan(
        prompt, tier="everyday", cfg={"browser_policy": "existing-only"}, chrome_ready=False, daemon_alive=False
    )
    assert plan_eo["dispatch"] is False
    assert plan_eo["reason"] == "existing_chrome_policy"


def test_w3_resolve_recent_repo_files_clean_filters_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Non-git directory returns []
    non_git = tmp_path / "plain"
    non_git.mkdir()
    (non_git / "app.py").write_text("x = 1\n", encoding="utf-8")
    assert autopilot._resolve_recent_repo_files(str(non_git)) == []

    # Fresh git repo with 0 commits returns []
    empty_git = tmp_path / "empty_git"
    _init_git_repo(empty_git)
    assert autopilot._resolve_recent_repo_files(str(empty_git)) == []

    # Clean git repo with >3 commits deduplicates in recency order and filters unsafe/binary/oversize files
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    _git_commit_file(repo, "src/oldest.py", "a = 1\n", "c1")
    _git_commit_file(repo, "src/mid.py", "b = 2\n", "c2")
    _git_commit_file(repo, "src/newest.py", "c = 3\n", "c3")
    # Most recent commit touches src/mid.py again plus unsafe/lock/binary/oversized artifacts
    (repo / "src" / "mid.py").write_text("b = 20\n", encoding="utf-8")
    (repo / "uv.lock").write_text("lock\n", encoding="utf-8")
    (repo / "package-lock.json").write_text("{}\n", encoding="utf-8")
    (repo / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (repo / "bundle.zip").write_bytes(b"PK\x03\x04")
    (repo / ".env").write_text("TOKEN=abc\n", encoding="utf-8")
    (repo / "secrets.json").write_text('{"k":"v"}\n', encoding="utf-8")
    (repo / "src" / "huge.py").write_text("x = '" + ("a" * 300000) + "'\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "c4"], cwd=str(repo), check=True, capture_output=True)

    recent = autopilot._resolve_recent_repo_files(str(repo), max_files=3, max_total_bytes=262144, timeout_s=1.0)
    assert recent == ["src/mid.py", "src/newest.py"]

    # Budget limit caps cumulative bytes
    capped = autopilot._resolve_recent_repo_files(str(repo), max_files=3, max_total_bytes=8, timeout_s=1.0)
    assert capped == ["src/mid.py"]

    # Subprocess timeout never raises and returns []
    def _raise_timeout(*_a: Any, **_kw: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd="git", timeout=0.2)

    monkeypatch.setattr(subprocess, "run", _raise_timeout)
    assert autopilot._resolve_recent_repo_files(str(repo), timeout_s=0.2) == []


def test_w3_predispatch_clean_repo_heavy_local_and_research_fast_slot(tmp_path: Path) -> None:
    # 1. Clean git repo resolves recent files for heavy research/refactor/doc prompts without explicit filenames
    repo = tmp_path / "clean_repo"
    _init_git_repo(repo)
    _git_commit_file(repo, "pkg/router.py", "def route():\n    return 'auto'\n", "add router")
    _git_commit_file(repo, "pkg/worker.py", "def work():\n    return 1\n", "add worker")

    p_clean = autopilot.evaluate_predispatch_plan(
        "Audit architecture boundaries across this repository",
        tier="heavy",
        cwd=str(repo),
        local_llm_healthy=False,
        chrome_ready=True,
    )
    assert p_clean["dispatch"] is True
    assert p_clean["tier"] == "heavy_explicit"
    assert set(p_clean["files"]) == {"pkg/router.py", "pkg/worker.py"}

    # Dirty git files still take precedence over clean recent commit history
    (repo / "pkg" / "router.py").write_text("def route():\n    return 'dirty'\n", encoding="utf-8")
    p_dirty = autopilot.evaluate_predispatch_plan(
        "Audit architecture boundaries across modified files",
        tier="heavy",
        cwd=str(repo),
        local_llm_healthy=False,
        chrome_ready=True,
    )
    assert p_dirty["dispatch"] is True
    assert p_dirty["files"] == ["pkg/router.py"]

    # 2. heavy_self_contained_predispatch allows non-imperative local terms when no files exist
    plain = tmp_path / "plain_dir"
    plain.mkdir()
    p_heavy_self = autopilot.evaluate_predispatch_plan(
        "Analyze architecture invariants and failure modes in this repo",
        tier="heavy",
        cwd=str(plain),
        local_llm_healthy=False,
        chrome_ready=True,
    )
    assert p_heavy_self["dispatch"] is True
    assert p_heavy_self["reason"] == "heavy_self_contained_predispatch"
    assert p_heavy_self["model"] == "4 Neon"
    assert p_heavy_self["thinking"] == "XHigh"

    # 3. Imperative local commands remain blocked in both is_safe_for_background_predispatch and evaluate_predispatch_plan
    for imp in ("\u7acb\u5373\u6267\u884c\u5206\u6790", "\u9a6c\u4e0a\u8dd1\u4e00\u4e0b\u5206\u6790", "run tests and analyze failures", "run tests"):
        ok, rsn = autopilot.is_safe_for_background_predispatch(
            imp, tier="everyday", browser_policy="warm-pool", daemon_alive=True
        )
        assert ok is False and rsn in ("references_local_context", "mutation_intent")
        p_imp = autopilot.evaluate_predispatch_plan(
            imp, tier="heavy", cwd=str(plain), local_llm_healthy=False, chrome_ready=True
        )
        assert p_imp["dispatch"] is False
        assert p_imp["reason"] == "references_local_context"

    # 4. non-repo_planning research_self_contained_predispatch routes to ("4 Hydrogen", "High")
    p_res_fast = autopilot.evaluate_predispatch_plan(
        "Compare Raft vs Paxos consensus invariants in distributed systems",
        tier="research",
        cwd=str(plain),
        local_llm_healthy=False,
        chrome_ready=True,
    )
    assert p_res_fast["dispatch"] is True
    assert p_res_fast["reason"] == "research_self_contained_predispatch"
    assert p_res_fast["model"] == "4 Hydrogen"
    assert p_res_fast["thinking"] == "High"

    # repo_planning=True or explicit model preserves Neon/XHigh
    p_res_plan = autopilot.evaluate_predispatch_plan(
        "Compare Raft vs Paxos consensus invariants in distributed systems",
        tier="research",
        cwd=str(plain),
        local_llm_healthy=False,
        chrome_ready=True,
        repo_planning=True,
    )
    assert p_res_plan["dispatch"] is True
    assert p_res_plan["model"] == "4 Neon"
    assert p_res_plan["thinking"] == "XHigh"

    p_res_exp = autopilot.evaluate_predispatch_plan(
        "Compare Raft vs Paxos consensus invariants in distributed systems",
        tier="research",
        cwd=str(plain),
        local_llm_healthy=False,
        chrome_ready=True,
        model="4 Neon",
    )
    assert p_res_exp["dispatch"] is True
    assert p_res_exp["model"] == "4 Neon"


def test_w3_fast_utility_routing_and_volume_timeout(tmp_path: Path) -> None:
    cfg = dict(autopilot.DEFAULT_AUTOPILOT_CONFIG)
    small = tmp_path / "app.log"
    small.write_text("line1\nline2\n", encoding="utf-8")

    # Fast utility task_types route to 4 Hydrogen / High / 240s even with files attached
    for tt in ("log-compress", "digest", "read-digest"):
        assert autopilot.resolve_model_routing(cfg, task_type=tt) == ("4 Hydrogen", "High", 240)
        assert autopilot.resolve_model_routing(cfg, task_type=tt, files=[str(small)]) == ("4 Hydrogen", "High", 240)

    # Explicit Neon or XHigh override still routes as heavy
    m_neon, t_neon, to_neon = autopilot.resolve_model_routing(cfg, task_type="digest", model="4 Neon")
    assert (m_neon, t_neon) == ("4 Neon", "XHigh") and to_neon >= 360

    m_xh, t_xh, to_xh = autopilot.resolve_model_routing(cfg, task_type="log-compress", thinking="XHigh")
    assert (m_xh, t_xh) == ("4 Hydrogen", "XHigh") and to_xh >= 360

    # Standard task_types preserve 4 Neon / XHigh defaults
    for std_tt in ("research", "architecture", "blind-audit", "everyday"):
        m_std, t_std, _ = autopilot.resolve_model_routing(cfg, task_type=std_tt)
        assert (m_std, t_std) == ("4 Neon", "XHigh")

    # compute_volume_aware_timeout preserves 240s <=64 KiB and scales >64 KiB
    assert autopilot.compute_volume_aware_timeout(240, files=[str(small)]) == 240
    big = tmp_path / "big.log"
    big.write_text("x" * 70000, encoding="utf-8")
    assert autopilot.compute_volume_aware_timeout(240, files=[str(big)]) == 300
