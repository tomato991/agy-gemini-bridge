#!/usr/bin/env python3
"""Dual-mode Git co-maintainer, policy gate, parallel patch factory, and landing flow."""

from __future__ import annotations

import argparse
import ast
import fnmatch
import ipaddress
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Set, Tuple, Union
from urllib.parse import urlparse

from patch_applier import PatchError, apply_patch_v1, parse_patch_v1

DEFAULT_MAX_REPAIR_ROUNDS = 2
MAX_LOCAL_VERIFY_SECONDS = 60.0
MAX_DIAGNOSTIC_BYTES = 4096
MAX_FACTORY_CONTEXT_BYTES = 90_000
MAX_FACTORY_TARGET_FILES = 4
MAX_FACTORY_REVERSE_IMPORTS = 4
MAX_FACTORY_DIFF_LOC = 350
MAX_FACTORY_VERIFY_SEC = 15.0
MAX_PARALLEL_SLOTS = 6
DEFAULT_BLOCKED_REMOTE_PATTERNS: Tuple[str, ...] = ("*.wd.in",)

_SCP_REMOTE_RE = re.compile(r"^[^@/\s]+@(?P<host>[^:/\s]+):(?P<path>.+)$")
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_UNSLOP_REL_PARTS = (".gemini", "config", "plugins", "agy-pstack", "scripts", "unslop_scan.py")
_GIT_ID_ARGS = ("-c", "user.name=agy-patch-factory", "-c", "user.email=agy-bridge@local")


def _validate_task_id(task_id: str) -> str:
    value = (task_id or "").strip()
    if (
        not value
        or not _TASK_ID_RE.match(value)
        or value.startswith(("-", "."))
        or ".." in value
        or value.endswith((".", ".lock"))
    ):
        raise ValueError(f"Invalid task_id {task_id!r}: must match ^[A-Za-z0-9._-]{{1,64}}$ without '..', '/', leading '-', or '.lock'.")
    return value


def _run_git(args: Sequence[str], cwd: Path, *, check: bool = False) -> subprocess.CompletedProcess:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed in {cwd}: {(proc.stderr or proc.stdout).strip() or f'exit {proc.returncode}'}")
    return proc


def _strip_toml_comment(line: str) -> str:
    q, esc = "", False
    for idx, ch in enumerate(line):
        if esc:
            esc = False
        elif ch == "\\" and q == '"':
            esc = True
        elif ch in ('"', "'") and (not q or q == ch):
            q = "" if q == ch else ch
        elif ch == "#" and not q:
            return line[:idx]
    return line


def _parse_toml_value(raw: str) -> Any:
    val = raw.strip()
    if not val:
        return ""
    for parser in (json.loads, ast.literal_eval):
        try:
            return parser(val)
        except (ValueError, SyntaxError):
            pass
    return val


def _parse_simple_toml(text: str) -> Dict[str, Any]:
    """Parse flat and single-section TOML keys needed for .agy-bridge-policy.toml."""
    data: Dict[str, Any] = {}
    section: Optional[str] = None
    lines, idx = text.splitlines(), 0
    while idx < len(lines):
        cleaned = _strip_toml_comment(lines[idx]).strip()
        idx += 1
        if not cleaned:
            continue
        if cleaned.startswith("[") and cleaned.endswith("]"):
            section = cleaned[1:-1].strip().strip("\"'")
            if section:
                data.setdefault(section, {})
            continue
        if "=" not in cleaned:
            continue
        key_raw, val_acc = cleaned.split("=", 1)
        key, val_acc = key_raw.strip().strip("\"'"), val_acc.strip()
        while val_acc.startswith("[") and not val_acc.endswith("]") and idx < len(lines):
            nxt = _strip_toml_comment(lines[idx]).strip()
            idx += 1
            if nxt:
                val_acc += " " + nxt
        target = data[section] if section and isinstance(data.get(section), dict) else data
        target[key] = _parse_toml_value(val_acc)
    return data


def extract_remote_host(remote_url: str) -> str:
    """Extract normalized lowercase hostname from HTTPS, SSH, git, or SCP remote URL."""
    raw = (remote_url or "").strip()
    if not raw:
        return ""
    scp = _SCP_REMOTE_RE.match(raw)
    if scp:
        return scp.group("host").strip("[]").lower()
    return (urlparse(raw).hostname or "").strip("[]").lower()


def is_remote_blocked_for_github_sync(remote_url: str, policy: Dict[str, Any]) -> Tuple[bool, str]:
    """Return (blocked, reason) for GitHub sync/MCP outbound access."""
    if str(policy.get("tier") or "sanitized_patch").strip().lower() == "airgap":
        return True, "Policy tier='airgap' forbids github_sync and outbound dispatch."

    raw_url = (remote_url or "").strip()
    host = extract_remote_host(raw_url)
    patterns = list(dict.fromkeys([*(policy.get("blocked_remote_patterns") or ()), *DEFAULT_BLOCKED_REMOTE_PATTERNS]))

    if host:
        if host == "wd.in" or host.endswith(".wd.in"):
            return True, f"Remote host '{host}' matches blocked corporate domain '*.wd.in'."
        is_local = host in ("localhost", "localhost.localdomain")
        if not is_local:
            try:
                ip = ipaddress.ip_address(host)
                is_local = bool(ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved)
            except ValueError:
                is_local = False
        if is_local:
            return True, f"Remote host '{host}' is a private RFC1918/loopback address."
        for pat in patterns:
            p_low = str(pat).lower().strip()
            if p_low and (fnmatch.fnmatch(host, p_low) or fnmatch.fnmatch(raw_url.lower(), p_low)):
                return True, f"Remote '{host}' matches blocked_remote_patterns entry '{pat}'."

    allowed = [str(x).strip() for x in (policy.get("allowed_github_remotes") or ()) if str(x).strip()]
    if allowed and raw_url:
        slug = None
        if "github.com" in raw_url.lower():
            scp = _SCP_REMOTE_RE.match(raw_url)
            slug = scp.group("path").rstrip("/") if (scp and host == "github.com") else urlparse(raw_url).path.strip("/")
            slug = slug[:-4] if slug and slug.endswith(".git") else slug
        cands = [c.lower() for c in (raw_url, host, slug) if c]
        if not any(fnmatch.fnmatch(cand, allow.lower()) for cand in cands for allow in allowed):
            return True, f"Remote '{raw_url}' is not permitted by allowed_github_remotes."
    return False, ""


def load_repo_policy(repo_root: Optional[Union[str, Path]]) -> Dict[str, Any]:
    """Load .agy-bridge-policy.toml with safe defaults and anti-exfiltration checks."""
    policy: Dict[str, Any] = {
        "tier": "sanitized_patch",
        "allowed_github_remotes": [],
        "blocked_remote_patterns": list(DEFAULT_BLOCKED_REMOTE_PATTERNS),
        "verify_cmd": None,
        "max_repair_rounds": DEFAULT_MAX_REPAIR_ROUNDS,
        "policy_path": None,
        "remotes": {},
        "github_sync_allowed": True,
        "github_sync_block_reason": None,
    }
    if repo_root is None:
        return policy

    root = Path(repo_root)
    toml_path = root / ".agy-bridge-policy.toml"
    if toml_path.is_file():
        flat: Dict[str, Any] = {}
        for k, v in _parse_simple_toml(toml_path.read_text(encoding="utf-8")).items():
            flat.update(v) if isinstance(v, dict) else flat.__setitem__(k, v)
        if str(flat.get("tier") or "").strip():
            policy["tier"] = str(flat["tier"]).strip()
        if isinstance(flat.get("allowed_github_remotes"), list):
            policy["allowed_github_remotes"] = [str(x).strip() for x in flat["allowed_github_remotes"] if str(x).strip()]
        if isinstance(flat.get("blocked_remote_patterns"), list):
            policy["blocked_remote_patterns"] = list(dict.fromkeys([*DEFAULT_BLOCKED_REMOTE_PATTERNS, *(str(x).strip() for x in flat["blocked_remote_patterns"] if str(x).strip())]))
        if flat.get("verify_cmd"):
            policy["verify_cmd"] = flat["verify_cmd"]
        if "max_repair_rounds" in flat:
            policy["max_repair_rounds"] = max(0, int(flat["max_repair_rounds"]))
        policy["policy_path"] = str(toml_path)

    remotes: Dict[str, str] = {}
    if root.exists():
        proc = _run_git(["config", "--get-regexp", r"^remote\..*\.url$"], root)
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                parts = line.split(None, 1)
                if len(parts) == 2 and parts[0].startswith("remote.") and parts[0].endswith(".url"):
                    remotes[parts[0][7:-4]] = parts[1].strip()
    policy["remotes"] = remotes

    if str(policy["tier"]).lower() == "airgap":
        policy["github_sync_allowed"] = False
        policy["github_sync_block_reason"] = "Policy tier='airgap' forbids github_sync and outbound dispatch."
        return policy

    for r_name, r_url in remotes.items():
        blocked, reason = is_remote_blocked_for_github_sync(r_url, policy)
        if blocked:
            policy["github_sync_allowed"] = False
            policy["github_sync_block_reason"] = f"remote '{r_name}': {reason}"
            break
    return policy


def _normalize_rel_set(items: Sequence[str]) -> Set[str]:
    result: Set[str] = set()
    for item in items:
        cleaned = str(item).replace("\\", "/").strip()
        while cleaned.startswith("./"):
            cleaned = cleaned[2:]
        cleaned = cleaned.lstrip("/")
        if cleaned:
            result.add(cleaned)
    return result


def _find_overlapping_write_sets(subtasks: Sequence[Dict[str, Any]]) -> List[str]:
    seen, overlaps = {}, set()
    for idx, task in enumerate(subtasks):
        tid = str(task.get("task_id") or f"slot-{idx}")
        for path in _normalize_rel_set(task.get("write_set") or task.get("target_files") or task.get("files") or ()):
            if seen.setdefault(path, tid) != tid:
                overlaps.add(path)
    return sorted(overlaps)


def evaluate_factory_route(spec: Dict[str, Any]) -> Dict[str, Any]:
    """Evaluate all 6 quantitative routing gates for web_patch_factory vs local_agy_swarm."""
    subtasks = spec.get("subtasks") or []
    overlaps = _find_overlapping_write_sets(subtasks) if subtasks else []
    write_set_disjoint = bool(spec.get("write_set_disjoint", True)) and not overlaps
    contract_committed = bool(spec.get("contract_committed", False))
    max_rev = int(spec.get("max_reverse_imports", 0))
    ctx_bytes = int(spec.get("context_pack_bytes", 0))
    est_loc = int(spec.get("est_diff_loc", 0))
    verify_sec = float(spec.get("local_verify_sec", 0.0))

    raw_target = spec.get("target_files")
    if isinstance(raw_target, (list, tuple, set)):
        t_count = len(raw_target)
    elif raw_target is not None:
        t_count = int(raw_target)
    else:
        t_count = max((len(_normalize_rel_set(st.get("write_set") or st.get("target_files") or st.get("files") or ())) for st in subtasks), default=0)

    checks = [
        ("write_set_disjoint", write_set_disjoint),
        ("contract_committed", contract_committed),
        ("max_reverse_imports", max_rev <= MAX_FACTORY_REVERSE_IMPORTS),
        ("context_pack_bytes", ctx_bytes <= MAX_FACTORY_CONTEXT_BYTES),
        ("target_files", t_count <= MAX_FACTORY_TARGET_FILES),
        ("est_diff_loc_or_local_verify_sec", est_loc <= MAX_FACTORY_DIFF_LOC and verify_sec <= MAX_FACTORY_VERIFY_SEC),
    ]
    failed_gates = [name for name, ok in checks if not ok]
    eligible = not failed_gates
    return {
        "eligible": eligible,
        "route": "web_patch_factory" if eligible else "local_agy_swarm",
        "failed_gates": failed_gates,
        "overlapping_files": overlaps,
        "metrics": {
            "write_set_disjoint": write_set_disjoint, "contract_committed": contract_committed,
            "max_reverse_imports": max_rev, "context_pack_bytes": ctx_bytes,
            "target_files": t_count, "est_diff_loc": est_loc, "local_verify_sec": verify_sec,
        },
    }


def _collect_func_replacements(stmts: Sequence[ast.stmt], lines: List[str], edits: List[Tuple[int, int, str]]) -> None:
    for stmt in stmts:
        if isinstance(stmt, ast.ClassDef):
            _collect_func_replacements(stmt.body, lines, edits)
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.body:
            first = stmt.body[0]
            end_ln = getattr(stmt, "end_lineno", None) or first.lineno
            if len(stmt.body) == 1 and isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and first.value.value is Ellipsis:
                continue
            nl = "\n" if lines[end_ln - 1].endswith("\n") else ""
            prefix = lines[first.lineno - 1][: first.col_offset]
            if prefix.strip():
                # SAFETY: single-line suite `def f(): stmt` shares line with header; preserve signature up to colon.
                edits.append((first.lineno, end_ln, f"{prefix.rstrip()} ...{nl}"))
                continue
            is_doc = isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str)
            if is_doc and len(stmt.body) == 1:
                continue
            start_ln = (getattr(first, "end_lineno", None) or first.lineno) + 1 if is_doc else first.lineno
            edits.append((start_ln, end_ln, f"{' ' * first.col_offset}...{nl}"))


def extract_python_interface_stub(source: str) -> str:
    """Strip Python function/method bodies to '...' while keeping imports, classes, signatures, and docstrings."""
    if not source.strip():
        return source
    lines = source.splitlines(keepends=True)
    edits: List[Tuple[int, int, str]] = []
    _collect_func_replacements(ast.parse(source).body, lines, edits)
    if not edits:
        return source
    out_lines = list(lines)
    for start_line, end_line, replacement in sorted(edits, key=lambda x: x[0], reverse=True):
        out_lines[start_line - 1 : end_line] = [replacement]
    return "".join(out_lines)


def _compress_diagnostic(text: str, limit: int = MAX_DIAGNOSTIC_BYTES) -> str:
    raw = (text or "").strip()
    encoded = raw.encode("utf-8", errors="replace")
    if len(encoded) <= limit:
        return raw
    prefix = "...[truncated]...\n"
    return prefix + encoded[-max(64, limit - len(prefix.encode("utf-8"))) :].decode("utf-8", errors="ignore")


def _run_bounded_command(cmd: Union[str, Sequence[str]], cwd: Path, timeout_sec: float = MAX_LOCAL_VERIFY_SECONDS) -> Tuple[int, str]:
    bounded = min(max(0.5, float(timeout_sec)), MAX_LOCAL_VERIFY_SECONDS)
    proc = subprocess.Popen(
        cmd, cwd=str(cwd), shell=isinstance(cmd, str), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", start_new_session=True,
    )
    try:
        output, _ = proc.communicate(timeout=bounded)
        return proc.returncode, output or ""
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        out_tail, _ = proc.communicate()
        return 124, f"Command timed out after {bounded:.1f}s\n{out_tail or ''}"


@contextmanager
def _detached_worktree(
    repo_root: Path,
    base_sha: str,
    *,
    prefix: str,
    base_dir: Optional[Path] = None,
    keep_check: Optional[Callable[[Path], bool]] = None,
) -> Iterator[Path]:
    if base_dir is not None:
        base_dir.mkdir(parents=True, exist_ok=True)
        wt_dir, parent_to_clean = base_dir / f"{prefix}_{uuid.uuid4().hex[:8]}", None
    else:
        parent_to_clean = Path(tempfile.mkdtemp(prefix=f"{prefix}_"))
        wt_dir = parent_to_clean / "wt"
    try:
        _run_git(["worktree", "add", "--detach", str(wt_dir), base_sha], repo_root, check=True)
        yield wt_dir
    finally:
        if not (keep_check and keep_check(wt_dir)):
            _run_git(["worktree", "remove", "--force", str(wt_dir)], repo_root)
            if wt_dir.exists():
                shutil.rmtree(wt_dir, ignore_errors=True)
            _run_git(["worktree", "prune"], repo_root)
            if parent_to_clean is not None and parent_to_clean.exists():
                shutil.rmtree(parent_to_clean, ignore_errors=True)


class PatchFactoryOrchestrator:
    """Orchestrates isolated detached-worktree patch compile-repair loops and batch pre-merge."""

    def __init__(
        self,
        repo_root: Optional[Union[str, Path]] = None,
        *,
        dispatch_fn: Optional[Callable[..., Any]] = None,
        worktree_base_dir: Optional[Union[str, Path]] = None,
        unslop_cmd: Optional[Sequence[str]] = None,
    ) -> None:
        self.repo_root = Path(repo_root or Path.cwd()).resolve()
        self.dispatch_fn = dispatch_fn
        self.worktree_base_dir = Path(worktree_base_dir).resolve() if worktree_base_dir else None
        self.unslop_cmd = list(unslop_cmd) if unslop_cmd else None

    def _run_unslop_gate(self, wt_dir: Path) -> Tuple[bool, str]:
        env_p = os.environ.get("AGY_UNSLOP_SCAN_PATH", "").strip()
        cmd = [*self.unslop_cmd] if self.unslop_cmd else None
        if cmd is None:
            script = Path(env_p) if env_p else Path.home().joinpath(*_UNSLOP_REL_PARTS)
            if script.is_file():
                cmd = [sys.executable, "-B", str(script)]
        if cmd is None:
            return True, ""
        rc, out = _run_bounded_command([*cmd, "--worktree", "--repo", str(wt_dir)], wt_dir)
        return rc == 0, out

    def run_task(
        self,
        task_id: str,
        prompt: str,
        *,
        base_commit: str = "HEAD",
        verify_cmd: Optional[Union[str, Sequence[str]]] = None,
        max_repair_rounds: Optional[int] = None,
        slot_hint: Optional[str] = None,
        session_id: Optional[str] = None,
        run_unslop: bool = True,
        quarantine_on_fail: bool = False,
        keep_failed_worktree: bool = False,
        allowed_files: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        clean_id = _validate_task_id(task_id)
        policy = load_repo_policy(self.repo_root)
        if str(policy.get("tier") or "").lower() == "airgap":
            return {
                "status": "NOT VERIFIED", "task_id": clean_id, "blocked": True,
                "reason": "AIRGAP_POLICY_BLOCKED: outbound dispatch is forbidden under tier='airgap'.",
                "rounds": 0, "ref": None, "commit": None,
            }

        repair_rounds = max(0, int(max_repair_rounds)) if max_repair_rounds is not None else int(policy.get("max_repair_rounds", DEFAULT_MAX_REPAIR_ROUNDS))
        effective_verify = verify_cmd if verify_cmd is not None else policy.get("verify_cmd")
        allowed_set = _normalize_rel_set(allowed_files) if allowed_files is not None else None
        base_sha = _run_git(["rev-parse", "--verify", base_commit], self.repo_root, check=True).stdout.strip()
        keep_wt = bool(keep_failed_worktree or quarantine_on_fail)
        active_session = session_id or f"pf-{clean_id}-{uuid.uuid4().hex[:6]}"
        current_prompt, last_error, verified_ok, total_attempts = prompt, "", False, 1 + repair_rounds

        with _detached_worktree(
            self.repo_root, base_sha, prefix=f"wt_{clean_id}", base_dir=self.worktree_base_dir,
            keep_check=lambda p: keep_wt and not verified_ok and p.exists(),
        ) as wt_dir:
            for round_idx in range(1, total_attempts + 1):
                _run_git(["reset", "--hard", base_sha], wt_dir, check=True)
                _run_git(["clean", "-fd"], wt_dir, check=True)
                try:
                    if self.dispatch_fn is None:
                        raise RuntimeError("No dispatch_fn configured on PatchFactoryOrchestrator.")
                    raw_resp = self.dispatch_fn(current_prompt, slot_hint=slot_hint, session_id=active_session)
                except Exception as exc:
                    last_error = _compress_diagnostic(f"dispatch_error: {exc}")
                    current_prompt = f"Repair round {round_idx}/{total_attempts} for {clean_id}. Previous attempt failed:\n{last_error}\nEmit a valid AGY_PATCH_V1 patch."
                    continue

                if isinstance(raw_resp, dict):
                    resp_text = str(raw_resp.get("text") or raw_resp.get("response") or raw_resp.get("patch") or raw_resp.get("output") or "")
                    if raw_resp.get("session_id"):
                        active_session = str(raw_resp["session_id"])
                else:
                    resp_text = str(raw_resp or "")

                try:
                    envelope = parse_patch_v1(resp_text)
                    if allowed_set is not None:
                        bad = [fp.path for fp in envelope.files if next(iter(_normalize_rel_set([fp.path])), fp.path) not in allowed_set]
                        if bad:
                            raise PatchError(f"WRITE_SET_VIOLATION: files outside write_set: {bad}")
                    apply_res = apply_patch_v1(envelope, wt_dir, base_commit=base_sha)
                except PatchError as exc:
                    last_error = _compress_diagnostic(f"patch_error: {exc}")
                    current_prompt = f"Repair round {round_idx}/{total_attempts} for {clean_id}. Patch parse/apply failed:\n{last_error}\nFix AGY_PATCH_V1 with complete hunks."
                    continue

                if effective_verify:
                    rc, out = _run_bounded_command(effective_verify, wt_dir, MAX_LOCAL_VERIFY_SECONDS)
                    if rc != 0:
                        last_error = _compress_diagnostic(f"verify_failed (exit={rc}):\n{out}")
                        current_prompt = f"Repair round {round_idx}/{total_attempts} for {clean_id}. Verification failed:\n{last_error}\nEmit an updated AGY_PATCH_V1 patch."
                        continue

                if run_unslop:
                    ok_unslop, out_unslop = self._run_unslop_gate(wt_dir)
                    if not ok_unslop:
                        last_error = _compress_diagnostic(f"unslop_failed:\n{out_unslop}")
                        current_prompt = f"Repair round {round_idx}/{total_attempts} for {clean_id}. Anti-slop gate failed:\n{last_error}\nClean leftovers and re-emit."
                        continue

                _run_git(["add", "-A"], wt_dir, check=True)
                if _run_git(["status", "--porcelain=v1"], wt_dir, check=True).stdout.strip():
                    _run_git([*_GIT_ID_ARGS, "commit", "-m", f"agy-bridge(patch-factory): verified {clean_id}"], wt_dir, check=True)
                commit_sha = _run_git(["rev-parse", "HEAD"], wt_dir, check=True).stdout.strip()
                verified_ref = f"refs/bridge/verified/{clean_id}"
                _run_git(["update-ref", verified_ref, commit_sha], self.repo_root, check=True)
                verified_ok = True
                return {
                    "status": "VERIFIED", "task_id": clean_id, "ref": verified_ref, "commit": commit_sha,
                    "base_commit": base_sha, "rounds": round_idx, "applied_files": apply_res["applied_files"],
                    "tiers_used": apply_res["tiers_used"], "net_loc": apply_res["net_loc"], "session_id": active_session,
                }

            return {
                "status": "NOT VERIFIED", "task_id": clean_id, "ref": None, "commit": None,
                "base_commit": base_sha, "rounds": total_attempts, "last_error": last_error,
                "session_id": active_session, "worktree": str(wt_dir) if keep_wt else None,
            }

    def run_batch(
        self,
        batch_id: str,
        subtasks: Sequence[Dict[str, Any]],
        *,
        base_commit: str = "HEAD",
        verify_cmd: Optional[Union[str, Sequence[str]]] = None,
        max_repair_rounds: Optional[int] = None,
        max_workers: Optional[int] = None,
        run_unslop: bool = True,
    ) -> Dict[str, Any]:
        clean_batch_id = _validate_task_id(batch_id)
        policy = load_repo_policy(self.repo_root)
        if str(policy.get("tier") or "").lower() == "airgap":
            return {"status": "NOT VERIFIED", "batch_id": clean_batch_id, "blocked": True, "reason": "AIRGAP_POLICY_BLOCKED: outbound dispatch is forbidden under tier='airgap'.", "results": {}}
        if not subtasks:
            return {"status": "NOT VERIFIED", "batch_id": clean_batch_id, "reason": "EMPTY_BATCH: no subtasks provided.", "results": {}}
        for spec in subtasks:
            _validate_task_id(str(spec["task_id"]))

        overlaps = _find_overlapping_write_sets(subtasks)
        if overlaps:
            return {"status": "NOT VERIFIED", "batch_id": clean_batch_id, "reason": f"WRITE_SET_CONFLICT: overlapping write_set files {overlaps}", "overlapping_files": overlaps, "results": {}}

        base_sha = _run_git(["rev-parse", "--verify", base_commit], self.repo_root, check=True).stdout.strip()
        worker_count = min(MAX_PARALLEL_SLOTS, len(subtasks), max(1, int(max_workers or MAX_PARALLEL_SLOTS)))
        results: Dict[str, Dict[str, Any]] = {}
        ordered_ids: List[str] = []

        def _exec(spec: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
            tid = _validate_task_id(str(spec["task_id"]))
            res = self.run_task(
                tid, str(spec["prompt"]), base_commit=base_sha, verify_cmd=spec.get("verify_cmd"),
                max_repair_rounds=spec.get("max_repair_rounds", max_repair_rounds),
                slot_hint=spec.get("slot_hint") or tid, session_id=spec.get("session_id"),
                run_unslop=run_unslop, allowed_files=spec.get("write_set") or spec.get("target_files") or spec.get("files"),
            )
            return tid, res

        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            for tid, res in [fut.result() for fut in [pool.submit(_exec, item) for item in subtasks]]:
                ordered_ids.append(tid)
                results[tid] = res

        failed = [tid for tid in ordered_ids if results[tid].get("status") != "VERIFIED"]
        if failed:
            return {"status": "NOT VERIFIED", "batch_id": clean_batch_id, "reason": f"SUBTASK_FAILED: {failed}", "failed_tasks": failed, "results": results}

        verified_refs = [str(results[tid]["ref"]) for tid in ordered_ids]
        with _detached_worktree(self.repo_root, base_sha, prefix=f"wt_batch_{clean_batch_id}_merge") as merge_wt:
            for ref in verified_refs:
                m_proc = _run_git([*_GIT_ID_ARGS, "merge", "--no-ff", "--no-commit", ref], merge_wt)
                if m_proc.returncode != 0:
                    _run_git(["merge", "--abort"], merge_wt)
                    return {
                        "status": "NOT VERIFIED", "batch_id": clean_batch_id,
                        "reason": f"OCTOPUS_MERGE_CONFLICT on {ref}: {_compress_diagnostic(m_proc.stderr or m_proc.stdout)}",
                        "verified_refs": verified_refs, "results": results,
                    }
                if _run_git(["status", "--porcelain=v1"], merge_wt, check=True).stdout.strip():
                    _run_git([*_GIT_ID_ARGS, "commit", "-m", f"agy-bridge(octopus-gate): {ref}"], merge_wt, check=True)

            batch_verify = verify_cmd if verify_cmd is not None else policy.get("verify_cmd")
            if batch_verify:
                rc, out = _run_bounded_command(batch_verify, merge_wt, MAX_LOCAL_VERIFY_SECONDS)
                if rc != 0:
                    return {
                        "status": "NOT VERIFIED", "batch_id": clean_batch_id,
                        "reason": f"BATCH_VERIFY_FAILED (exit={rc}): {_compress_diagnostic(out)}",
                        "verified_refs": verified_refs, "results": results,
                    }
            return {"status": "VERIFIED", "batch_id": clean_batch_id, "base_commit": base_sha, "verified_refs": verified_refs, "results": results}


def land_verified_refs(
    repo_root: Union[str, Path], task_ids: Sequence[str], *, verify_cmd: Optional[Union[str, Sequence[str]]] = None, dry_run: bool = False
) -> Dict[str, Any]:
    """Safely merge verified refs into a clean repo_root and clean up refs after smoke pass."""
    root = Path(repo_root).resolve()
    if not task_ids:
        return {"ok": False, "status": "NOT VERIFIED", "error": "No task_ids provided to land."}
    refs = [f"refs/bridge/verified/{_validate_task_id(tid)}" for tid in task_ids]
    if _run_git(["status", "--porcelain=v1", "-uall"], root, check=True).stdout.strip():
        return {"ok": False, "status": "NOT VERIFIED", "error": "DIRTY_WORKING_TREE: commit or stash uncommitted changes before landing verified refs."}
    for ref in refs:
        if _run_git(["rev-parse", "--verify", "--quiet", ref], root).returncode != 0:
            return {"ok": False, "status": "NOT VERIFIED", "error": f"MISSING_VERIFIED_REF: {ref} does not exist."}

    prev_head = _run_git(["rev-parse", "HEAD"], root, check=True).stdout.strip()
    if dry_run:
        with _detached_worktree(root, prev_head, prefix="agy_land_dry") as tmp_wt:
            for ref in refs:
                m_proc = _run_git([*_GIT_ID_ARGS, "merge", "--no-ff", ref], tmp_wt)
                if m_proc.returncode != 0:
                    _run_git(["merge", "--abort"], tmp_wt)
                    return {"ok": False, "status": "NOT VERIFIED", "dry_run": True, "error": f"DRY_RUN_MERGE_CONFLICT on {ref}: {_compress_diagnostic(m_proc.stderr or m_proc.stdout)}"}
            return {"ok": True, "status": "VERIFIED", "dry_run": True, "prev_head": prev_head, "landed_refs": refs, "cleaned_refs": []}

    landed: List[str] = []
    for ref in refs:
        m_proc = _run_git([*_GIT_ID_ARGS, "merge", "--no-ff", "-m", f"agy-bridge(land): merge {ref}", ref], root)
        if m_proc.returncode != 0:
            _run_git(["merge", "--abort"], root)
            _run_git(["reset", "--hard", prev_head], root, check=True)
            return {"ok": False, "status": "NOT VERIFIED", "dry_run": False, "rolled_back": True, "prev_head": prev_head, "error": f"LAND_MERGE_CONFLICT on {ref}: {_compress_diagnostic(m_proc.stderr or m_proc.stdout)}"}
        landed.append(ref)

    if verify_cmd:
        rc, out = _run_bounded_command(verify_cmd, root, MAX_LOCAL_VERIFY_SECONDS)
        if rc != 0:
            _run_git(["reset", "--hard", prev_head], root, check=True)
            return {"ok": False, "status": "NOT VERIFIED", "dry_run": False, "rolled_back": True, "prev_head": prev_head, "error": f"LAND_SMOKE_FAILED (exit={rc}): {_compress_diagnostic(out)}"}

    for ref in landed:
        _run_git(["update-ref", "-d", ref], root, check=True)
    new_head = _run_git(["rev-parse", "HEAD"], root, check=True).stdout.strip()
    return {"ok": True, "status": "VERIFIED", "dry_run": False, "rolled_back": False, "prev_head": prev_head, "new_head": new_head, "landed_refs": landed, "cleaned_refs": landed}


def _emit_cli(payload: Dict[str, Any], message: str, as_json: bool, *, ok: bool = True) -> int:
    print(json.dumps(payload, indent=2) if as_json else message, file=sys.stdout if (as_json or ok) else sys.stderr)
    return 0 if ok else 1


def cmd_factory(args: argparse.Namespace) -> int:
    """CLI entrypoint for `agy-bridge factory`."""
    repo_root = Path(getattr(args, "repo", None) or getattr(args, "project", None) or ".").resolve()
    spec_raw = getattr(args, "spec", None)
    dry_run, as_json = bool(getattr(args, "dry_run", False)), bool(getattr(args, "json", False))
    if not spec_raw:
        return _emit_cli({"ok": False, "error": "Missing --spec JSON file or payload."}, "Missing --spec JSON file or payload.", as_json, ok=False)
    try:
        cand = Path(str(spec_raw))
        spec = json.loads(cand.read_text(encoding="utf-8")) if cand.is_file() else json.loads(str(spec_raw))
    except (OSError, json.JSONDecodeError) as exc:
        return _emit_cli({"ok": False, "error": str(exc)}, f"Invalid --spec: {exc}", as_json, ok=False)

    route_eval, policy = evaluate_factory_route(spec), load_repo_policy(repo_root)
    if dry_run:
        return _emit_cli({"ok": route_eval["eligible"], "dry_run": True, "route_eval": route_eval, "policy": policy}, f"route={route_eval['route']} eligible={route_eval['eligible']} failed={route_eval['failed_gates']}", as_json, ok=route_eval["eligible"])
    if str(policy.get("tier") or "").lower() == "airgap":
        return _emit_cli({"ok": False, "status": "NOT VERIFIED", "blocked": True, "reason": "AIRGAP_POLICY_BLOCKED"}, "factory blocked by airgap policy", as_json, ok=False)
    if not route_eval["eligible"]:
        return _emit_cli({"ok": False, "status": "NOT VERIFIED", "route_eval": route_eval}, f"factory ineligible ({route_eval['route']}): {route_eval['failed_gates']}", as_json, ok=False)

    orch = PatchFactoryOrchestrator(repo_root)
    try:
        if spec.get("subtasks"):
            res = orch.run_batch(str(spec.get("batch_id") or "batch"), spec["subtasks"], base_commit=str(spec.get("base_commit") or "HEAD"), verify_cmd=spec.get("verify_cmd"), max_repair_rounds=spec.get("max_repair_rounds"))
        else:
            res = orch.run_task(str(spec.get("task_id") or "task"), str(spec.get("prompt") or ""), base_commit=str(spec.get("base_commit") or "HEAD"), verify_cmd=spec.get("verify_cmd"), max_repair_rounds=spec.get("max_repair_rounds"))
    except Exception as exc:
        return _emit_cli({"ok": False, "status": "NOT VERIFIED", "error": str(exc)}, f"factory failed: {exc}", as_json, ok=False)
    return _emit_cli(res, f"status={res.get('status')}", as_json, ok=res.get("status") == "VERIFIED")


def cmd_land(args: argparse.Namespace) -> int:
    """CLI entrypoint for `agy-bridge land`."""
    repo_root = Path(getattr(args, "repo", None) or getattr(args, "project", None) or ".").resolve()
    as_json = bool(getattr(args, "json", False))
    try:
        res = land_verified_refs(repo_root, list(getattr(args, "task_ids", None) or ()), verify_cmd=getattr(args, "verify_cmd", None), dry_run=bool(getattr(args, "dry_run", False)))
    except ValueError as exc:
        return _emit_cli({"ok": False, "status": "NOT VERIFIED", "error": str(exc)}, f"land failed: {exc}", as_json, ok=False)
    ok = bool(res.get("ok"))
    return _emit_cli(res, f"Landed {len(res.get('landed_refs', []))} verified ref(s)." if ok else f"land failed: {res.get('error')}", as_json, ok=ok)
