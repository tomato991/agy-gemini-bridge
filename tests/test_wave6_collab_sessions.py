"""Tests for Wave 6 SQLite WAL session board and isolated worktree manager."""
from __future__ import annotations

import concurrent.futures
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

import collab_sessions as cs
import swarm_sidecar


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test Bot"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "bot@example.invalid"], cwd=str(repo), check=True, capture_output=True)
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "branch", "-M", "main"], cwd=str(repo), check=True, capture_output=True)


def test_default_db_path_and_init_wal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    b_root = tmp_path / "bridge_home"
    monkeypatch.setenv("AGY_GEMINI_BRIDGE_ROOT", str(b_root))
    db_p = cs.default_db_path()
    assert db_p == b_root.resolve() / "00_STATE" / "collab_sessions.db"

    cs.init_db(db_p)
    assert db_p.is_file()

    conn = sqlite3.connect(str(db_p))
    try:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(mode).lower() == "wal"
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert {"sessions", "session_events"}.issubset(tables)
    finally:
        conn.close()


def test_validate_session_id_bounds() -> None:
    assert cs.validate_session_id("s_abcd") == "s_abcd"
    assert cs.validate_session_id("  s_task-01_ABC  ") == "s_task-01_ABC"
    for bad in ("", "abc", "s_ab", "s_" + ("a" * 65), "s_bad/slash", "s_bad..dot", "s_bad\n"):
        with pytest.raises(cs.CollabError):
            cs.validate_session_id(bad)


def test_session_lifecycle_and_sidecar_discovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    db_p = tmp_path / "state" / "collab_sessions.db"

    started = cs.session_start(
        db_p,
        repo,
        objective="Implement Wave 6 board",
        actor="agent-alpha",
        session_id="s_wave6_alpha",
    )
    assert started["ok"] is True
    assert started["session_id"] == "s_wave6_alpha"
    assert started["status"] == "active"

    wt_info = cs.wt_create(
        repo,
        "alpha-work",
        session_id="s_wave6_alpha",
        db_path=db_p,
        actor="agent-alpha",
    )
    assert wt_info["branch"] == "collab/alpha-work"
    wt_dir = Path(wt_info["worktree"])
    assert wt_dir.is_dir()

    reported = cs.session_report(
        db_p,
        repo,
        "s_wave6_alpha",
        "Added core module",
        next_steps="Run verification",
        blockers="none",
        findings="WAL enabled",
        actor="agent-alpha",
    )
    assert reported["session"]["summary"] == "Added core module"
    assert reported["session"]["next_step"] == "Run verification"

    board_path = repo / "ACTIVE_SESSIONS.md"
    board_text = board_path.read_text(encoding="utf-8")
    assert "## Active" in board_text
    assert "| Session | Actor | Branch | Worktree | Objective | Summary | Updated |" in board_text
    assert "## Recent Completed" in board_text
    assert "`s_wave6_alpha`" in board_text
    assert f"`{wt_dir}`" in board_text

    # Verify swarm_sidecar discovers the active worktree directly from ACTIVE_SESSIONS.md.
    b_root = tmp_path / "bridge_state"
    b_root.mkdir(parents=True, exist_ok=True)
    guard_sess = tmp_path / "guard_sessions"
    guard_sess.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AGY_GEMINI_BRIDGE_ROOT", str(b_root))
    monkeypatch.setenv("AGY_GUARD_SESSIONS_DIR", str(guard_sess))
    monkeypatch.setenv("AGY_ACTIVE_SESSIONS_PATH", str(board_path))
    discovered = swarm_sidecar._discover_active_worktrees(time.time())
    assert os.path.realpath(str(wt_dir)) in discovered

    active_list = cs.session_list(db_p, status="active")
    assert [s["session_id"] for s in active_list] == ["s_wave6_alpha"]

    finished = cs.session_finish(db_p, repo, "s_wave6_alpha", "Completed cleanly", actor="agent-alpha")
    assert finished["status"] == "completed"
    assert cs.session_list(db_p, status="active") == []
    assert [s["session_id"] for s in cs.session_list(db_p, status="completed")] == ["s_wave6_alpha"]
    assert len(cs.session_list(db_p, status="all")) == 1

    # Completed session moves out of ## Active so sidecar no longer sees it as active via board.
    monkeypatch.setenv("AGY_ACTIVE_SESSIONS_PATH", str(board_path))
    assert os.path.realpath(str(wt_dir)) not in swarm_sidecar._discover_active_worktrees(time.time())


def test_recent_completed_capped_at_30_rows(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    db_p = tmp_path / "collab.db"

    for i in range(35):
        sid = f"s_done_{i:02d}"
        cs.session_start(db_p, repo, objective=f"Task {i}", session_id=sid)
        cs.session_finish(db_p, repo, sid, summary=f"Done {i}")

    board = cs.render_active_sessions_md(db_p, repo)
    text = board.read_text(encoding="utf-8")
    completed_sec = text.split("## Recent Completed", 1)[1]
    data_rows = [ln for ln in completed_sec.splitlines() if ln.startswith("| `s_done_")]
    assert len(data_rows) == 30


@pytest.mark.parametrize(
    "bad_slug",
    [
        "",
        "   ",
        "../escape",
        "a/b",
        "a\\b",
        "foo..bar",
        ".hidden",
        "-dash",
        "foo.lock",
        "foo.",
        "CON",
        "con.txt",
        "PRN",
        "AUX",
        "NUL",
        "COM1",
        "com9",
        "LPT1",
        "lpt9",
        "main",
        "MAIN",
        "master",
        "develop",
        "phase2.0",
        "head",
        "HEAD",
        "a" * 65,
        "bad space",
    ],
)
def test_sanitize_task_slug_rejects_unsafe_names(bad_slug: str) -> None:
    with pytest.raises(cs.CollabError):
        cs.sanitize_task_slug(bad_slug)


def test_worktree_lifecycle_exclude_diff_and_clean(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    assert not (repo / ".gitignore").exists()

    created = cs.wt_create(repo, "feat-1")
    wt_dir = Path(created["worktree"])
    assert wt_dir == (repo / ".worktrees" / "feat-1").resolve()
    assert created["rel_worktree"] == ".worktrees/feat-1"
    assert not (repo / ".gitignore").exists()

    exclude_text = (repo / ".git" / "info" / "exclude").read_text(encoding="utf-8")
    assert ".worktrees/" in exclude_text.splitlines()

    # Duplicate target or already-checked-out branch must fail.
    with pytest.raises(cs.CollabError):
        cs.wt_create(repo, "feat-1")

    listed = cs.wt_list(repo)
    assert any(ent["branch"] == "collab/feat-1" and ent["task"] == "feat-1" for ent in listed)

    # Modify tracked file inside worktree and commit + dirty edit to test diff + truncation.
    (wt_dir / "README.md").write_text("# Demo\n" + ("line\n" * 40), encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(wt_dir), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "feat change"], cwd=str(wt_dir), check=True, capture_output=True)
    (wt_dir / "README.md").write_text("# Demo\n" + ("updated\n" * 60), encoding="utf-8")

    diff_full = cs.wt_diff(repo, "feat-1", max_bytes=32768)
    assert "README.md" in diff_full["numstat"]
    assert diff_full["truncated"] is False
    assert "updated" in diff_full["diff"]

    diff_bounded = cs.wt_diff(repo, "feat-1", max_bytes=120)
    assert diff_bounded["truncated"] is True
    assert len(diff_bounded["diff"].encode("utf-8")) <= 160

    # Dirty unforced clean must fail without touching main checkout.
    with pytest.raises(cs.CollabError):
        cs.wt_clean(repo, "feat-1", force=False)
    assert (repo / "README.md").is_file()

    cleaned = cs.wt_clean(repo, "feat-1", force=True)
    assert cleaned["removed_worktree"] is True
    assert cleaned["branch_deleted"] is True
    assert not wt_dir.exists()
    assert (repo / "README.md").read_text(encoding="utf-8") == "# Demo\n"


def test_12_thread_concurrent_sessions_and_worktrees(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    db_p = tmp_path / "state" / "collab_sessions.db"

    def _worker(idx: int) -> Dict[str, Any]:
        slug = f"task-{idx:02d}"
        sid = f"s_worker_{idx:02d}"
        cs.session_start(db_p, repo, objective=f"Concurrent task {idx}", actor=f"w{idx}", session_id=sid)
        wt = cs.wt_create(repo, slug, session_id=sid, db_path=db_p, actor=f"w{idx}")
        wt_p = Path(wt["worktree"])
        (wt_p / f"file_{idx:02d}.txt").write_text(f"payload {idx}\n", encoding="utf-8")
        cs.session_report(db_p, repo, sid, f"Built {slug}", actor=f"w{idx}")
        fin = cs.session_finish(db_p, repo, sid, f"Finished {slug}", actor=f"w{idx}")
        return {"wt": wt, "fin": fin}

    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        futs = [pool.submit(_worker, i) for i in range(1, 13)]
        results = [f.result() for f in futs]

    assert len(results) == 12
    for i in range(1, 13):
        wt_dir = repo / ".worktrees" / f"task-{i:02d}"
        assert wt_dir.is_dir()
        assert (wt_dir / f"file_{i:02d}.txt").read_text(encoding="utf-8") == f"payload {i}\n"

    completed = cs.session_list(db_p, status="completed")
    assert len(completed) == 12
    assert cs.session_list(db_p, status="active") == []

    board_text = (repo / "ACTIVE_SESSIONS.md").read_text(encoding="utf-8")
    assert "## Active" in board_text
    assert "## Recent Completed" in board_text
    for i in range(1, 13):
        assert f"`s_worker_{i:02d}`" in board_text

    wts = cs.wt_list(repo)
    tasks = {ent["task"] for ent in wts if ent["task"]}
    assert tasks == {f"task-{i:02d}" for i in range(1, 13)}


def test_cli_main_json_smoke(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    db_p = tmp_path / "cli.db"

    rc = cs.cli_main(
        [
            "start",
            "CLI smoke test",
            "--workspace",
            str(repo),
            "--db",
            str(db_p),
            "--session-id",
            "s_cli_01",
            "--json",
        ]
    )
    assert rc == 0
    start_out = json.loads(capsys.readouterr().out)
    assert start_out["ok"] is True
    assert start_out["session_id"] == "s_cli_01"

    rc = cs.cli_main(
        [
            "wt",
            "create",
            "cli-task",
            "--workspace",
            str(repo),
            "--db",
            str(db_p),
            "--session",
            "s_cli_01",
            "--json",
        ]
    )
    assert rc == 0
    wt_out = json.loads(capsys.readouterr().out)
    assert wt_out["branch"] == "collab/cli-task"

    rc = cs.cli_main(["wt", "list", "--workspace", str(repo), "--db", str(db_p), "--json"])
    assert rc == 0
    wt_list_out = json.loads(capsys.readouterr().out)
    assert wt_list_out["count"] >= 2

    rc = cs.cli_main(
        [
            "report",
            "s_cli_01",
            "Progressing",
            "--next",
            "Clean",
            "--workspace",
            str(repo),
            "--db",
            str(db_p),
            "--json",
        ]
    )
    assert rc == 0
    rep_out = json.loads(capsys.readouterr().out)
    assert rep_out["session"]["summary"] == "Progressing"

    rc = cs.cli_main(["list", "--status", "active", "--workspace", str(repo), "--db", str(db_p), "--json"])
    assert rc == 0
    list_out = json.loads(capsys.readouterr().out)
    assert list_out["count"] == 1

    rc = cs.cli_main(["wt", "diff", "cli-task", "--workspace", str(repo), "--db", str(db_p), "--json"])
    assert rc == 0
    diff_out = json.loads(capsys.readouterr().out)
    assert diff_out["ok"] is True

    rc = cs.cli_main(["wt", "clean", "cli-task", "--force", "--workspace", str(repo), "--db", str(db_p), "--json"])
    assert rc == 0
    clean_out = json.loads(capsys.readouterr().out)
    assert clean_out["removed_worktree"] is True

    rc = cs.cli_main(["finish", "s_cli_01", "All done", "--workspace", str(repo), "--db", str(db_p), "--json"])
    assert rc == 0
    fin_out = json.loads(capsys.readouterr().out)
    assert fin_out["status"] == "completed"

    rc = cs.cli_main(["render", "--workspace", str(repo), "--db", str(db_p), "--json"])
    assert rc == 0
    ren_out = json.loads(capsys.readouterr().out)
    assert Path(ren_out["board_path"]).is_file()

    # Subprocess smoke test to verify __main__ execution.
    proc = subprocess.run(
        [sys.executable, str(Path(cs.__file__).resolve()), "list", "--db", str(db_p), "--status", "all", "--json"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert json.loads(proc.stdout)["count"] == 1
