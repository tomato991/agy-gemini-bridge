#!/usr/bin/env python3
"""Behavior-only tests for AGY_PATCH_V1, PatchFactoryOrchestrator, land, and github_mcp hardening."""

from __future__ import annotations

import argparse
import ast
import io
import json
import os
import stat
import subprocess
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, Dict, List

import pytest

import github_mcp
from patch_applier import (
    FilePatch,
    LazyElisionError,
    PatchEnvelope,
    PatchError,
    PatchHunk,
    apply_patch_v1,
    cmd_patch_apply,
    parse_patch_v1,
)
from patch_factory import (
    PatchFactoryOrchestrator,
    cmd_factory,
    cmd_land,
    evaluate_factory_route,
    extract_python_interface_stub,
    land_verified_refs,
    load_repo_policy,
)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}")
    return proc.stdout.strip()


def _init_git_repo(repo: Path, files: Dict[str, str]) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "symbolic-ref", "HEAD", "refs/heads/main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial commit")
    return _git(repo, "rev-parse", "HEAD")


def test_parse_and_apply_fenced_create_modify_delete_and_dry_run(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(
        repo,
        {
            "app.py": "def greet(name: str) -> str:\n    return f'hi {name}'\n",
            "obsolete.txt": "remove me\n",
        },
    )

    patch_text = """Here is the patch:
```patch
@@AGY_PATCH_V1 base=HEAD
@@FILE: app.py OP=MODIFY
<<<<SEARCH
    return f'hi {name}'
====REPLACE
    return f'hello {name}!'
>>>>END
@@FILE: helper.py OP=CREATE
<<<<SEARCH
====REPLACE
def add(a: int, b: int) -> int:
    return a + b
>>>>END
@@FILE: obsolete.txt OP=DELETE
@@END_AGY_PATCH_V1
```
Thanks!
"""
    envelope = parse_patch_v1(patch_text)
    assert envelope.base == "HEAD"
    assert [fp.op for fp in envelope.files] == ["MODIFY", "CREATE", "DELETE"]

    dry_res = apply_patch_v1(envelope, repo, dry_run=True)
    assert dry_res["ok"] is True
    assert dry_res["dry_run"] is True
    assert not (repo / "helper.py").exists()
    assert (repo / "obsolete.txt").exists()
    assert "hi {name}" in (repo / "app.py").read_text(encoding="utf-8")

    real_res = apply_patch_v1(envelope, repo, dry_run=False)
    assert real_res["ok"] is True
    assert real_res["dry_run"] is False
    assert real_res["applied_files"] == ["app.py", "helper.py", "obsolete.txt"]
    assert real_res["tiers_used"]["app.py"] == "tier1"
    assert real_res["tiers_used"]["helper.py"] == "create"
    assert real_res["tiers_used"]["obsolete.txt"] == "delete"
    assert "hello {name}!" in (repo / "app.py").read_text(encoding="utf-8")
    assert "def add" in (repo / "helper.py").read_text(encoding="utf-8")
    assert not (repo / "obsolete.txt").exists()


@pytest.mark.parametrize(
    "bad_path",
    [
        "../outside.py",
        "/abs/escape.py",
        ".git/config",
        ".git/hooks/pre-commit",
    ],
)
def test_path_containment_rejects_escapes_and_git_dir(tmp_path: Path, bad_path: str) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"a.py": "x = 1\n"})
    patch_text = (
        "@@AGY_PATCH_V1 base=HEAD\n"
        f"@@FILE: {bad_path} OP=CREATE\n"
        "<<<<SEARCH\n"
        "====REPLACE\n"
        "x = 2\n"
        ">>>>END\n"
        "@@END_AGY_PATCH_V1\n"
    )
    envelope = parse_patch_v1(patch_text)
    with pytest.raises(PatchError):
        apply_patch_v1(envelope, repo)


def test_symlink_escape_rejected(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    outside = tmp_path / "outside"
    outside.mkdir()
    _init_git_repo(repo, {"a.py": "x = 1\n"})
    (repo / "link_dir").symlink_to(outside)

    patch_text = (
        "@@AGY_PATCH_V1 base=HEAD\n"
        "@@FILE: link_dir/pwn.py OP=CREATE\n"
        "<<<<SEARCH\n"
        "====REPLACE\n"
        "x = 2\n"
        ">>>>END\n"
        "@@END_AGY_PATCH_V1\n"
    )
    envelope = parse_patch_v1(patch_text)
    with pytest.raises(PatchError):
        apply_patch_v1(envelope, repo)
    assert not (outside / "pwn.py").exists()


@pytest.mark.parametrize(
    "lazy_line",
    [
        "    # ... existing code",
        "    // ... existing",
        "    // rest of function",
        "    /* ... */",
        "    # ...",
    ],
)
def test_anti_lazy_elision_gate_rejects_new_placeholders(lazy_line: str) -> None:
    patch_text = (
        "@@AGY_PATCH_V1 base=HEAD\n"
        "@@FILE: mod.py OP=MODIFY\n"
        "<<<<SEARCH\n"
        "def run():\n"
        "    return 1\n"
        "====REPLACE\n"
        "def run():\n"
        f"{lazy_line}\n"
        "    return 2\n"
        ">>>>END\n"
        "@@END_AGY_PATCH_V1\n"
    )
    with pytest.raises(LazyElisionError, match="LAZY_ELISION_REJECTED"):
        parse_patch_v1(patch_text)


def test_tier2_symbol_scoped_and_tier3_three_way_merge(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base_source = (
        "class Alpha:\n"
        "    def calc(self, x: int) -> int:\n"
        "        return x + 1\n\n"
        "class Beta:\n"
        "    def calc(self, x: int) -> int:\n"
        "        return x + 1\n"
    )
    multi_line = (
        "def pipeline(val: int) -> int:\n"
        "    step1 = val + 1\n"
        "    step2 = step1 * 2\n"
        "    step3 = step2 + 3\n"
        "    step4 = step3 + 4\n"
        "    step5 = step4 + 5\n"
        "    return step5\n"
    )
    base_sha = _init_git_repo(repo, {"calc.py": base_source, "pipe.py": multi_line})

    # Shift Alpha and tweak indentation on Beta.calc so Tier 1 fails/is ambiguous, Tier 2 symbol=Beta.calc succeeds.
    (repo / "calc.py").write_text(
        "# header shift\n"
        "class Alpha:\n"
        "    def calc(self, x: int) -> int:\n"
        "        return x + 1\n\n"
        "class Beta:\n"
        "    def calc(self, x: int) -> int:\n"
        "        return   x + 1\n",
        encoding="utf-8",
    )
    t2_patch = parse_patch_v1(
        "@@AGY_PATCH_V1 base=HEAD\n"
        "@@FILE: calc.py OP=MODIFY\n"
        "<<<<SEARCH symbol=Beta.calc\n"
        "        return x + 1\n"
        "====REPLACE\n"
        "        return x + 10\n"
        ">>>>END\n"
        "@@END_AGY_PATCH_V1\n"
    )
    res_t2 = apply_patch_v1(t2_patch, repo)
    assert res_t2["tiers_used"]["calc.py"] == "tier2"
    updated_calc = (repo / "calc.py").read_text(encoding="utf-8")
    assert "class Alpha:\n    def calc(self, x: int) -> int:\n        return x + 1" in updated_calc
    assert "return x + 10" in updated_calc

    # For Tier 3: concurrent change in current file at top of pipeline, while patch targets bottom of pipeline vs base_sha.
    (repo / "pipe.py").write_text(
        "def pipeline(val: int) -> int:\n"
        "    step1 = val + 100\n"
        "    step2 = step1 * 2\n"
        "    step3 = step2 + 3\n"
        "    step4 = step3 + 4\n"
        "    step5 = step4 + 5\n"
        "    return step5\n",
        encoding="utf-8",
    )
    t3_patch = parse_patch_v1(
        f"@@AGY_PATCH_V1 base={base_sha}\n"
        "@@FILE: pipe.py OP=MODIFY\n"
        "<<<<SEARCH\n"
        "    step1 = val + 1\n"
        "    step2 = step1 * 2\n"
        "    step3 = step2 + 3\n"
        "    step4 = step3 + 4\n"
        "    step5 = step4 + 5\n"
        "    return step5\n"
        "====REPLACE\n"
        "    step1 = val + 1\n"
        "    step2 = step1 * 2\n"
        "    step3 = step2 + 3\n"
        "    step4 = step3 + 4\n"
        "    step5 = step4 + 5\n"
        "    return step5 * 10\n"
        ">>>>END\n"
        "@@END_AGY_PATCH_V1\n"
    )
    res_t3 = apply_patch_v1(t3_patch, repo, base_commit=base_sha)
    assert res_t3["tiers_used"]["pipe.py"] == "tier3"
    merged_pipe = (repo / "pipe.py").read_text(encoding="utf-8")
    assert "step1 = val + 100" in merged_pipe
    assert "return step5 * 10" in merged_pipe


def test_tier3_conflict_raises_compact_patch_error(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base_sha = _init_git_repo(repo, {"x.py": "a = 1\nb = 2\nc = 3\n"})
    (repo / "x.py").write_text("a = 1\nb = 999\nc = 3\n", encoding="utf-8")

    conflict_patch = parse_patch_v1(
        f"@@AGY_PATCH_V1 base={base_sha}\n"
        "@@FILE: x.py OP=MODIFY\n"
        "<<<<SEARCH\n"
        "a = 1\n"
        "b = 2\n"
        "c = 3\n"
        "====REPLACE\n"
        "a = 1\n"
        "b = 555\n"
        "c = 3\n"
        ">>>>END\n"
        "@@END_AGY_PATCH_V1\n"
    )
    with pytest.raises(PatchError) as exc_info:
        apply_patch_v1(conflict_patch, repo, base_commit=base_sha)
    assert "<<<<<<<" in str(exc_info.value)
    assert len(str(exc_info.value).encode("utf-8")) <= 4600


def test_policy_toml_and_anti_exfiltration_blocks(tmp_path: Path) -> None:
    repo_default = tmp_path / "default_repo"
    _init_git_repo(repo_default, {"a.py": "x = 1\n"})
    default_pol = load_repo_policy(repo_default)
    assert default_pol["tier"] == "sanitized_patch"
    assert default_pol["max_repair_rounds"] == 2
    assert default_pol["github_sync_allowed"] is True

    repo_wd = tmp_path / "wd_repo"
    _init_git_repo(repo_wd, {"a.py": "x = 1\n"})
    _git(repo_wd, "remote", "add", "origin", "https://gitlab.wd.in/core/sim.git")
    wd_pol = load_repo_policy(repo_wd)
    assert wd_pol["github_sync_allowed"] is False
    assert "wd.in" in (wd_pol["github_sync_block_reason"] or "")

    repo_rfc = tmp_path / "rfc_repo"
    _init_git_repo(repo_rfc, {"a.py": "x = 1\n"})
    _git(repo_rfc, "remote", "add", "origin", "http://10.20.30.40:8080/team/app.git")
    rfc_pol = load_repo_policy(repo_rfc)
    assert rfc_pol["github_sync_allowed"] is False

    repo_airgap = tmp_path / "airgap_repo"
    _init_git_repo(
        repo_airgap,
        {
            ".agy-bridge-policy.toml": (
                '# repo security policy\n'
                'tier = "airgap"\n'
                'allowed_github_remotes = [\n'
                '  "owner/public-repo",\n'
                ']\n'
                'blocked_remote_patterns = ["*.wd.in", "*.corp.local"]\n'
                'verify_cmd = "pytest -q"\n'
                'max_repair_rounds = 3\n'
            ),
        },
    )
    air_pol = load_repo_policy(repo_airgap)
    assert air_pol["tier"] == "airgap"
    assert air_pol["max_repair_rounds"] == 3
    assert air_pol["verify_cmd"] == "pytest -q"
    assert air_pol["allowed_github_remotes"] == ["owner/public-repo"]
    assert "*.corp.local" in air_pol["blocked_remote_patterns"]
    assert air_pol["github_sync_allowed"] is False


def test_evaluate_factory_route_all_six_gates() -> None:
    good = {
        "write_set_disjoint": True,
        "contract_committed": True,
        "max_reverse_imports": 2,
        "context_pack_bytes": 45_000,
        "target_files": 3,
        "est_diff_loc": 120,
        "local_verify_sec": 5.0,
    }
    res_good = evaluate_factory_route(good)
    assert res_good["eligible"] is True
    assert res_good["route"] == "web_patch_factory"
    assert res_good["failed_gates"] == []

    # Overlapping subtask write sets fail gate 1
    overlap = dict(good)
    overlap["subtasks"] = [
        {"task_id": "s1", "write_set": ["a.py", "b.py"]},
        {"task_id": "s2", "write_set": ["b.py", "c.py"]},
    ]
    res_overlap = evaluate_factory_route(overlap)
    assert res_overlap["eligible"] is False
    assert res_overlap["route"] == "local_agy_swarm"
    assert "write_set_disjoint" in res_overlap["failed_gates"]

    for field, bad_val, expected_gate in [
        ("contract_committed", False, "contract_committed"),
        ("max_reverse_imports", 5, "max_reverse_imports"),
        ("context_pack_bytes", 90_001, "context_pack_bytes"),
        ("target_files", 5, "target_files"),
        ("est_diff_loc", 351, "est_diff_loc_or_local_verify_sec"),
        ("local_verify_sec", 15.5, "est_diff_loc_or_local_verify_sec"),
    ]:
        bad_spec = dict(good)
        bad_spec[field] = bad_val
        res_bad = evaluate_factory_route(bad_spec)
        assert res_bad["eligible"] is False
        assert res_bad["route"] == "local_agy_swarm"
        assert expected_gate in res_bad["failed_gates"]


def test_extract_python_interface_stub_preserves_api_and_strips_bodies() -> None:
    src = '''"""Module doc."""
import os
from typing import List

CONST_VAL: int = 42


def inline_fn(x: int) -> int: return x + 1


class Service:
    """Service doc."""
    NAME = "svc"

    async def fetch(self, items: List[str]) -> int:
        """Fetch count."""
        total = 0
        for item in items:
            total += len(item)
        return total
'''
    stub = extract_python_interface_stub(src)
    ast.parse(stub)
    assert "import os" in stub
    assert "CONST_VAL: int = 42" in stub
    assert '"""Service doc."""' in stub
    assert '"""Fetch count."""' in stub
    assert "async def fetch(self, items: List[str]) -> int:" in stub
    assert "def inline_fn(x: int) -> int: ..." in stub
    assert "total += len(item)" not in stub


def test_orchestrator_airgap_blocked_and_repair_loop_verified_ref(tmp_path: Path) -> None:
    airgap_repo = tmp_path / "airgap"
    _init_git_repo(airgap_repo, {".agy-bridge-policy.toml": 'tier = "airgap"\n', "m.py": "x = 1\n"})
    called: List[str] = []
    orch_air = PatchFactoryOrchestrator(
        airgap_repo,
        dispatch_fn=lambda prompt, **kw: called.append(prompt) or {"text": ""},
    )
    blocked_res = orch_air.run_task("t-air", "change x")
    assert blocked_res["status"] == "NOT VERIFIED"
    assert blocked_res["blocked"] is True
    assert called == []

    # Now test 2-round compile-repair loop on clean repo with dirty working tree untouched!
    repo = tmp_path / "repo"
    _init_git_repo(
        repo,
        {
            "math_ops.py": "def mul(a: int, b: int) -> int:\n    return a + b\n",
            "test_math.py": "from math_ops import mul\nassert mul(3, 4) == 12\n",
        },
    )
    # Leave dirty local edit in user's active working tree to verify total isolation.
    (repo / "local_notes.txt").write_text("user uncommitted work\n", encoding="utf-8")

    prompts_seen: List[str] = []
    sessions_seen: List[str] = []

    def fake_dispatch(prompt: str, *, slot_hint: Any = None, session_id: Any = None) -> Dict[str, Any]:
        prompts_seen.append(prompt)
        sessions_seen.append(str(session_id))
        if len(prompts_seen) == 1:
            return {
                "text": (
                    "@@AGY_PATCH_V1 base=HEAD\n"
                    "@@FILE: math_ops.py OP=MODIFY\n"
                    "<<<<SEARCH\n"
                    "    return a + b\n"
                    "====REPLACE\n"
                    "    return a - b\n"
                    ">>>>END\n"
                    "@@END_AGY_PATCH_V1\n"
                )
            }
        return {
            "text": (
                "@@AGY_PATCH_V1 base=HEAD\n"
                "@@FILE: math_ops.py OP=MODIFY\n"
                "<<<<SEARCH\n"
                "    return a + b\n"
                "====REPLACE\n"
                "    return a * b\n"
                ">>>>END\n"
                "@@END_AGY_PATCH_V1\n"
            )
        }

    orch = PatchFactoryOrchestrator(repo, dispatch_fn=fake_dispatch)
    res = orch.run_task(
        "fix_mul",
        "Fix multiplication",
        verify_cmd="python3 -B test_math.py",
        max_repair_rounds=2,
        run_unslop=False,
    )
    assert res["status"] == "VERIFIED"
    assert res["rounds"] == 2
    assert res["ref"] == "refs/bridge/verified/fix_mul"
    assert len(set(sessions_seen)) == 1
    assert "verify_failed" in prompts_seen[1]
    assert "return a + b" in (repo / "math_ops.py").read_text(encoding="utf-8")
    assert (repo / "local_notes.txt").read_text(encoding="utf-8") == "user uncommitted work\n"
    assert _git(repo, "rev-parse", "--verify", "refs/bridge/verified/fix_mul") == res["commit"]


def test_run_batch_octopus_gate_and_land_verified_refs(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(
        repo,
        {
            "mod_a.py": "def val_a() -> int:\n    return 1\n",
            "mod_b.py": "def val_b() -> int:\n    return 1\n",
            "test_integ.py": (
                "from mod_a import val_a\n"
                "from mod_b import val_b\n"
                "assert val_a() + val_b() == 10\n"
            ),
        },
    )

    def batch_dispatch(prompt: str, *, slot_hint: Any = None, session_id: Any = None) -> Dict[str, Any]:
        if slot_hint == "slot_a":
            return {
                "text": (
                    "@@AGY_PATCH_V1 base=HEAD\n"
                    "@@FILE: mod_a.py OP=MODIFY\n"
                    "<<<<SEARCH\n    return 1\n====REPLACE\n    return 4\n>>>>END\n"
                    "@@END_AGY_PATCH_V1\n"
                )
            }
        return {
            "text": (
                "@@AGY_PATCH_V1 base=HEAD\n"
                "@@FILE: mod_b.py OP=MODIFY\n"
                "<<<<SEARCH\n    return 1\n====REPLACE\n    return 6\n>>>>END\n"
                "@@END_AGY_PATCH_V1\n"
            )
        }

    orch = PatchFactoryOrchestrator(repo, dispatch_fn=batch_dispatch)

    # Overlapping write_set must fail closed
    conflict_batch = orch.run_batch(
        "b_overlap",
        [
            {"task_id": "t1", "prompt": "p1", "write_set": ["mod_a.py"]},
            {"task_id": "t2", "prompt": "p2", "write_set": ["mod_a.py"]},
        ],
        run_unslop=False,
    )
    assert conflict_batch["status"] == "NOT VERIFIED"
    assert "WRITE_SET_CONFLICT" in conflict_batch["reason"]

    # Octopus gate catches combined integration mismatch even when individual slots pass
    fail_integ = orch.run_batch(
        "b_fail_integ",
        [
            {"task_id": "slot_a_bad", "prompt": "a", "write_set": ["mod_a.py"], "slot_hint": "slot_a"},
            {"task_id": "slot_b_bad", "prompt": "b", "write_set": ["mod_b.py"], "slot_hint": "slot_b"},
        ],
        verify_cmd="python3 -B -c 'from mod_a import val_a; from mod_b import val_b; assert val_a() + val_b() == 99'",
        run_unslop=False,
    )
    assert fail_integ["status"] == "NOT VERIFIED"
    assert "BATCH_VERIFY_FAILED" in fail_integ["reason"]

    # Clean disjoint batch passes Octopus gate
    ok_batch = orch.run_batch(
        "b_ok",
        [
            {"task_id": "slot_a", "prompt": "a", "write_set": ["mod_a.py"], "slot_hint": "slot_a"},
            {"task_id": "slot_b", "prompt": "b", "write_set": ["mod_b.py"], "slot_hint": "slot_b"},
        ],
        verify_cmd="python3 -B test_integ.py",
        run_unslop=False,
    )
    assert ok_batch["status"] == "VERIFIED"

    # Dirty tree blocks land_verified_refs
    (repo / "dirty.txt").write_text("dirty\n", encoding="utf-8")
    dirty_land = land_verified_refs(repo, ["slot_a", "slot_b"])
    assert dirty_land["ok"] is False
    assert "DIRTY_WORKING_TREE" in dirty_land["error"]
    (repo / "dirty.txt").unlink()

    # Dry-run land checks merge without changing HEAD or deleting refs
    head_before = _git(repo, "rev-parse", "HEAD")
    dry_land = land_verified_refs(repo, ["slot_a", "slot_b"], dry_run=True)
    assert dry_land["ok"] is True
    assert _git(repo, "rev-parse", "HEAD") == head_before
    assert _git(repo, "rev-parse", "--verify", "refs/bridge/verified/slot_a")

    # Smoke failure rolls back HEAD and keeps refs
    fail_smoke = land_verified_refs(repo, ["slot_a", "slot_b"], verify_cmd="python3 -B -c 'import sys; sys.exit(1)'")
    assert fail_smoke["ok"] is False
    assert fail_smoke["rolled_back"] is True
    assert _git(repo, "rev-parse", "HEAD") == head_before
    assert _git(repo, "rev-parse", "--verify", "refs/bridge/verified/slot_a")

    # Clean land merges, passes smoke, and deletes refs
    good_land = land_verified_refs(repo, ["slot_a", "slot_b"], verify_cmd="python3 -B test_integ.py")
    assert good_land["ok"] is True
    assert good_land["rolled_back"] is False
    assert _git(repo, "rev-parse", "HEAD") != head_before
    proc = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", "refs/bridge/verified/slot_a"],
        cwd=str(repo),
        capture_output=True,
        check=False,
    )
    assert proc.returncode != 0


def test_github_mcp_anti_exfiltration_and_isolated_worktree_pull(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    import shutil

    # Anti-exfiltration blocks *.wd.in even when sync_repo is specified
    wd_repo = {
        "is_github": False,
        "remote_url": "https://gitlab.wd.in/robotics/core.git",
        "slug": None,
        "branch": "main",
        "head_sha": "abc1234",
        "is_dirty": False,
        "dirty_files": [],
        "excluded_dirty_files": [],
        "unpushed_commits": 0,
    }
    with pytest.raises(github_mcp.GitHubMCPError):
        github_mcp.verify_github_mcp_eligibility(wd_repo, sync_repo="public/mirror")

    # Airgap policy on disk blocks eligibility
    airgap_dir = tmp_path / "air_proj"
    _init_git_repo(airgap_dir, {".agy-bridge-policy.toml": 'tier = "airgap"\n', "f.py": "x=1\n"})
    air_info = {
        "repo_root": str(airgap_dir),
        "is_github": True,
        "remote_url": "https://github.com/org/repo.git",
        "slug": "org/repo",
        "branch": "main",
        "head_sha": "abc1234",
        "is_dirty": False,
        "dirty_files": [],
        "excluded_dirty_files": [],
        "unpushed_commits": 0,
    }
    with pytest.raises(github_mcp.GitHubMCPError):
        github_mcp.verify_github_mcp_eligibility(air_info)

    # Isolated worktree pull succeeds even when user's repo_root is dirty on main
    bare_remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(bare_remote)], check=True, capture_output=True)
    _git(bare_remote, "symbolic-ref", "HEAD", "refs/heads/main")

    seed = tmp_path / "seed"
    _init_git_repo(seed, {"app.py": "v = 1\n"})
    _git(seed, "remote", "add", "origin", str(bare_remote))
    _git(seed, "push", "-u", "origin", "main")

    # Create remote writeback branch agy-bridge/wb_42
    _git(seed, "checkout", "-b", "agy-bridge/wb_42")
    (seed / "app.py").write_text("v = 2\n", encoding="utf-8")
    _git(seed, "add", "app.py")
    _git(seed, "commit", "-m", "writeback change")
    _git(seed, "push", "origin", "agy-bridge/wb_42")

    # User's local clone has dirty uncommitted files on main and a GitHub origin URL
    local_clone = tmp_path / "local"
    subprocess.run(["git", "clone", str(bare_remote), str(local_clone)], check=True, capture_output=True)
    _git(local_clone, "remote", "set-url", "origin", "https://github.com/org/repo.git")
    (local_clone / "app.py").write_text("user dirty edit\n", encoding="utf-8")

    # Local bin shim redirects `git fetch origin` to bare_remote while keeping real git remote URL.
    real_git = shutil.which("git")
    assert real_git
    shim_bin = tmp_path / "bin"
    shim_bin.mkdir()
    git_shim = shim_bin / "git"
    git_shim.write_text(
        f"#!/bin/sh\n"
        f'if [ "$1" = "fetch" ] && [ "$2" = "origin" ]; then\n'
        f'  shift 2\n'
        f'  exec "{real_git}" fetch "{bare_remote}" "$@"\n'
        f"fi\n"
        f'exec "{real_git}" "$@"\n',
        encoding="utf-8",
    )
    git_shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim_bin}{os.pathsep}{os.environ.get('PATH', '')}")

    wt_pull = tmp_path / "wt_wb_42"
    pull_res = github_mcp.pull_github_writeback(
        local_clone,
        "wb_42",
        worktree_dir=wt_pull,
    )
    assert pull_res["checked_out"] is True
    assert pull_res["worktree_dir"] == str(wt_pull.resolve())
    assert (wt_pull / "app.py").read_text(encoding="utf-8") == "v = 2\n"
    # User's local clone remains completely untouched!
    assert (local_clone / "app.py").read_text(encoding="utf-8") == "user dirty edit\n"
    assert _git(local_clone, "symbolic-ref", "--short", "HEAD") == "main"


def test_cli_entrypoints_smoke(tmp_path: Path) -> None:
    repo = tmp_path / "cli_repo"
    _init_git_repo(repo, {"f.py": "x = 1\n"})
    patch_file = tmp_path / "p.patch"
    patch_file.write_text(
        "@@AGY_PATCH_V1 base=HEAD\n"
        "@@FILE: f.py OP=MODIFY\n"
        "<<<<SEARCH\nx = 1\n====REPLACE\nx = 2\n>>>>END\n"
        "@@END_AGY_PATCH_V1\n",
        encoding="utf-8",
    )

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cmd_patch_apply(
            argparse.Namespace(patch_file=str(patch_file), repo=str(repo), base=None, dry_run=True, json=True)
        )
    assert rc == 0
    assert json.loads(buf.getvalue())["dry_run"] is True

    spec_file = tmp_path / "spec.json"
    spec_file.write_text(
        json.dumps(
            {
                "task_id": "cli_t1",
                "contract_committed": True,
                "max_reverse_imports": 1,
                "context_pack_bytes": 1000,
                "target_files": 1,
                "est_diff_loc": 5,
                "local_verify_sec": 1.0,
            }
        ),
        encoding="utf-8",
    )
    buf2 = io.StringIO()
    with redirect_stdout(buf2):
        rc2 = cmd_factory(argparse.Namespace(spec=str(spec_file), repo=str(repo), dry_run=True, json=True))
    assert rc2 == 0
    assert json.loads(buf2.getvalue())["route_eval"]["route"] == "web_patch_factory"

    buf3 = io.StringIO()
    with redirect_stdout(buf3):
        rc3 = cmd_land(argparse.Namespace(task_ids=["missing_ref"], repo=str(repo), verify_cmd=None, dry_run=False, json=True))
    assert rc3 == 1
    assert json.loads(buf3.getvalue())["ok"] is False


def test_crlf_utf8_bom_and_no_trailing_newline_preservation(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"init.txt": "ok\n"})
    (repo / "crlf_bom.py").write_bytes(b"\xef\xbb\xbfdef greet():\r\n    return 'hi'\r\n")
    (repo / "notrail.py").write_bytes(b"a = 1\nb  =  2")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "add crlf bom and notrail")

    patch_text = (
        "@@AGY_PATCH_V1 base=HEAD\n"
        "@@FILE: crlf_bom.py OP=MODIFY\n"
        "<<<<SEARCH\n"
        "def greet():\n"
        "    return 'hi'\n"
        "====REPLACE\n"
        "def greet():\n"
        "    return 'hello'\n"
        ">>>>END\n"
        "@@FILE: notrail.py OP=MODIFY\n"
        "<<<<SEARCH\n"
        "b = 2\n"
        "====REPLACE\n"
        "b = 3\n"
        ">>>>END\n"
        "@@END_AGY_PATCH_V1\n"
    )
    res = apply_patch_v1(parse_patch_v1(patch_text), repo)
    assert res["ok"] is True
    assert res["tiers_used"]["notrail.py"] == "tier2"
    assert (repo / "crlf_bom.py").read_bytes() == b"\xef\xbb\xbfdef greet():\r\n    return 'hello'\r\n"
    assert (repo / "notrail.py").read_bytes() == b"a = 1\nb = 3"


def test_symlink_parent_escape_rejected_for_create_and_modify(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "victim.py").write_text("secret = 1\n", encoding="utf-8")
    _init_git_repo(repo, {"a.py": "x = 1\n"})
    (repo / "sub").mkdir()
    (repo / "sub" / "link_out").symlink_to(outside)

    create_patch = parse_patch_v1(
        "@@AGY_PATCH_V1 base=HEAD\n"
        "@@FILE: sub/link_out/evil.py OP=CREATE\n"
        "<<<<SEARCH\n====REPLACE\nx = 2\n>>>>END\n"
        "@@END_AGY_PATCH_V1\n"
    )
    with pytest.raises(PatchError, match="PATH_CONTAINMENT_REJECTED"):
        apply_patch_v1(create_patch, repo)
    assert not (outside / "evil.py").exists()

    modify_patch = parse_patch_v1(
        "@@AGY_PATCH_V1 base=HEAD\n"
        "@@FILE: sub/link_out/victim.py OP=MODIFY\n"
        "<<<<SEARCH\nsecret = 1\n====REPLACE\nsecret = 2\n>>>>END\n"
        "@@END_AGY_PATCH_V1\n"
    )
    with pytest.raises(PatchError, match="PATH_CONTAINMENT_REJECTED"):
        apply_patch_v1(modify_patch, repo)
    assert (outside / "victim.py").read_text(encoding="utf-8") == "secret = 1\n"


@pytest.mark.parametrize(
    "bad_id",
    ["../main", "--flag", "-dash", ".hidden", "a/b", "a..b", "has space", "bad.lock", "a" * 65],
)
def test_task_id_ref_injection_rejected(tmp_path: Path, bad_id: str) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"a.py": "x = 1\n"})
    orch = PatchFactoryOrchestrator(repo, dispatch_fn=lambda *a, **kw: "")

    with pytest.raises(ValueError, match="Invalid task_id"):
        orch.run_task(bad_id, "p")
    with pytest.raises(ValueError, match="Invalid task_id"):
        orch.run_batch(bad_id, [{"task_id": "ok", "prompt": "p"}])
    with pytest.raises(ValueError, match="Invalid task_id"):
        orch.run_batch("batch_ok", [{"task_id": bad_id, "prompt": "p"}])
    with pytest.raises(ValueError, match="Invalid task_id"):
        land_verified_refs(repo, [bad_id])


def test_worktree_zero_leak_on_dispatch_exception_and_verify_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import patch_factory

    repo = tmp_path / "repo"
    wt_pool = tmp_path / "wt_pool"
    _init_git_repo(repo, {"a.py": "x = 1\n"})

    def boom_dispatch(prompt: str, **kw: Any) -> str:
        raise RuntimeError("simulated dispatch crash")

    orch_boom = PatchFactoryOrchestrator(repo, dispatch_fn=boom_dispatch, worktree_base_dir=wt_pool)
    res_boom = orch_boom.run_task("boom_t1", "fix", max_repair_rounds=0, run_unslop=False)
    assert res_boom["status"] == "NOT VERIFIED"
    assert "dispatch_error" in res_boom["last_error"]
    assert res_boom["worktree"] is None
    assert list(wt_pool.iterdir()) == []
    assert _git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1

    # Timeout in verify_cmd cleans up worktree cleanly unless keep_failed_worktree=True
    monkeypatch.setattr(patch_factory, "MAX_LOCAL_VERIFY_SECONDS", 0.5)
    patch_ok = (
        "@@AGY_PATCH_V1 base=HEAD\n"
        "@@FILE: a.py OP=MODIFY\n"
        "<<<<SEARCH\nx = 1\n====REPLACE\nx = 2\n>>>>END\n"
        "@@END_AGY_PATCH_V1\n"
    )
    orch_to = PatchFactoryOrchestrator(repo, dispatch_fn=lambda *a, **kw: patch_ok, worktree_base_dir=wt_pool)
    res_to = orch_to.run_task(
        "timeout_t1",
        "fix",
        verify_cmd="python3 -c 'import time; time.sleep(5)'",
        max_repair_rounds=0,
        run_unslop=False,
    )
    assert res_to["status"] == "NOT VERIFIED"
    assert "exit=124" in res_to["last_error"]
    assert list(wt_pool.iterdir()) == []
    assert _git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1

    # Explicit keep_failed_worktree=True retains worktree for inspection
    res_keep = orch_to.run_task(
        "keep_t1",
        "fix",
        verify_cmd="python3 -c 'import sys; sys.exit(1)'",
        max_repair_rounds=0,
        run_unslop=False,
        keep_failed_worktree=True,
    )
    assert res_keep["status"] == "NOT VERIFIED"
    assert res_keep["worktree"] is not None
    assert Path(res_keep["worktree"]).is_dir()


def test_run_batch_octopus_worktree_zero_leak_on_verify_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import patch_factory

    repo = tmp_path / "repo"
    wt_pool = tmp_path / "wt_pool"
    _init_git_repo(repo, {"a.py": "a = 1\n", "b.py": "b = 1\n"})
    monkeypatch.setattr(patch_factory, "MAX_LOCAL_VERIFY_SECONDS", 0.5)

    def ok_dispatch(prompt: str, *, slot_hint: Any = None, session_id: Any = None) -> str:
        target = "a.py" if slot_hint == "s1" else "b.py"
        var = "a" if slot_hint == "s1" else "b"
        return (
            f"@@AGY_PATCH_V1 base=HEAD\n@@FILE: {target} OP=MODIFY\n"
            f"<<<<SEARCH\n{var} = 1\n====REPLACE\n{var} = 2\n>>>>END\n@@END_AGY_PATCH_V1\n"
        )

    orch = PatchFactoryOrchestrator(repo, dispatch_fn=ok_dispatch, worktree_base_dir=wt_pool)
    res = orch.run_batch(
        "batch_to",
        [
            {"task_id": "s1", "prompt": "p1", "write_set": ["a.py"]},
            {"task_id": "s2", "prompt": "p2", "write_set": ["b.py"]},
        ],
        verify_cmd="python3 -c 'import time; time.sleep(5)'",
        run_unslop=False,
    )
    assert res["status"] == "NOT VERIFIED"
    assert "BATCH_VERIFY_FAILED" in res["reason"]
    assert list(wt_pool.iterdir()) == []
    assert _git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1


def test_empty_file_create_and_delete_edge_cases(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"empty_old.txt": ""})

    patch_text = (
        "@@AGY_PATCH_V1 base=HEAD\n"
        "@@FILE: empty_a.txt OP=CREATE\n"
        "<<<<SEARCH\n====REPLACE\n>>>>END\n"
        "@@FILE: empty_b.txt OP=CREATE\n"
        "@@FILE: empty_old.txt OP=DELETE\n"
        "@@END_AGY_PATCH_V1\n"
    )
    res = apply_patch_v1(parse_patch_v1(patch_text), repo)
    assert res["ok"] is True
    assert res["net_loc"] == 0
    assert (repo / "empty_a.txt").read_bytes() == b""
    assert (repo / "empty_b.txt").read_bytes() == b""
    assert not (repo / "empty_old.txt").exists()


@pytest.mark.parametrize(
    "bad_rel",
    [
        "evil\x00.py",
        "sub/evil.txt:stream",
        "C:evil.py",
        "trailing_dot.",
        "dir./file.py",
        "trailing_space ",
        "dir /file.py",
    ],
)
def test_g2_path_guards_reject_nul_ads_and_trailing_dot_space(tmp_path: Path, bad_rel: str) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"a.py": "x = 1\n"})
    env = PatchEnvelope(base="HEAD", files=[FilePatch(path=bad_rel, op="CREATE", hunks=[PatchHunk("", "x = 2\n")])])
    with pytest.raises(PatchError, match="PATH_CONTAINMENT_REJECTED"):
        apply_patch_v1(env, repo)


def test_g2_hardlink_rejected_and_mode_preserved_with_suid_stripped(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    outside = tmp_path / "outside"
    outside.mkdir()
    _init_git_repo(repo, {"run.sh": "#!/bin/sh\necho old\n"})

    # 1. Hardlink target (st_nlink > 1) must fail closed on MODIFY and DELETE
    linked = repo / "linked.py"
    external_secret = outside / "secret.py"
    external_secret.write_text("secret = 1\n", encoding="utf-8")
    os.link(external_secret, linked)
    mod_link = parse_patch_v1(
        "@@AGY_PATCH_V1 base=HEAD\n@@FILE: linked.py OP=MODIFY\n"
        "<<<<SEARCH\nsecret = 1\n====REPLACE\nsecret = 2\n>>>>END\n@@END_AGY_PATCH_V1\n"
    )
    with pytest.raises(PatchError, match="hardlink"):
        apply_patch_v1(mod_link, repo)
    assert external_secret.read_text(encoding="utf-8") == "secret = 1\n"

    del_link = parse_patch_v1("@@AGY_PATCH_V1 base=HEAD\n@@FILE: linked.py OP=DELETE\n@@END_AGY_PATCH_V1\n")
    with pytest.raises(PatchError, match="hardlink"):
        apply_patch_v1(del_link, repo)
    assert linked.exists()

    # 2. Atomic write preserves 0o755 POSIX bits while explicitly stripping SUID/SGID/sticky
    script = repo / "run.sh"
    os.chmod(script, 0o4755)
    assert (os.stat(script).st_mode & 0o7777) == 0o4755
    mod_script = parse_patch_v1(
        "@@AGY_PATCH_V1 base=HEAD\n@@FILE: run.sh OP=MODIFY\n"
        "<<<<SEARCH\necho old\n====REPLACE\necho new\n>>>>END\n@@END_AGY_PATCH_V1\n"
    )
    res = apply_patch_v1(mod_script, repo)
    assert res["ok"] is True
    assert (os.stat(script).st_mode & 0o7777) == 0o0755
    assert "echo new" in script.read_text(encoding="utf-8")
