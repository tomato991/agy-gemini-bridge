#!/usr/bin/env python3
"""Dual-mode Git co-maintainer, policy gate, parallel patch factory, and landing flow."""

from __future__ import annotations

import argparse, ast, contextlib, fnmatch, ipaddress, json, os, re, shutil, signal, subprocess, sys, tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Set, Tuple, Union
from urllib.parse import urlparse

from _bridge_util import git_ceiling_env, non_interactive_subprocess_env, safe_git_argv, uuid4_hex, validate_task_id
from patch_applier import PatchError, apply_patch_v1, parse_patch_v1

DEFAULT_MAX_REPAIR_ROUNDS, MAX_LOCAL_VERIFY_SECONDS, MAX_DIAGNOSTIC_BYTES = 2, 60.0, 4096
MAX_FACTORY_CONTEXT_BYTES, MAX_FACTORY_TARGET_FILES, MAX_FACTORY_REVERSE_IMPORTS = 90_000, 4, 4
MAX_FACTORY_DIFF_LOC, MAX_FACTORY_VERIFY_SEC, MAX_PARALLEL_SLOTS = 350, 15.0, 6
DEFAULT_BLOCKED_REMOTE_PATTERNS: Tuple[str, ...] = ("*.wd.in",)
_SCP_REMOTE_RE = re.compile(r"^[^@/\s]+@(?P<host>[^:/\s]+):(?P<path>.+)$")
_UNSLOP_REL_PARTS = (".gemini", "config", "plugins", "agy-pstack", "scripts", "unslop_scan.py")
_GIT_ID_ARGS = ("-c", "user.name=agy-patch-factory", "-c", "user.email=agy-bridge@local")

def _validate_task_id(task_id: str) -> str:
    value = (task_id or "").strip()
    validate_task_id(value)
    if len(value) > 64 or value.startswith(("-", ".")) or value.endswith((".", ".lock")):
        raise ValueError(f"Invalid task_id {task_id!r}: must match ^[A-Za-z0-9._-]{{1,64}}$ without '..', '/', leading '-', or '.lock'.")
    return value

def _run_git(args: Sequence[str], cwd: Path, *, check: bool = False) -> subprocess.CompletedProcess:
    proc = subprocess.run(safe_git_argv(args), cwd=str(cwd), env=git_ceiling_env(cwd, non_interactive_subprocess_env()), capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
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

def _parse_simple_toml(text: str) -> Dict[str, Any]:
    data, section, lines, idx = {}, None, text.splitlines(), 0
    while idx < len(lines):
        cleaned = _strip_toml_comment(lines[idx]).strip()
        idx += 1
        if cleaned.startswith("[") and cleaned.endswith("]"):
            section = cleaned[1:-1].strip().strip("\"'")
            if section:
                data.setdefault(section, {})
        elif "=" in cleaned:
            k_raw, v_acc = cleaned.split("=", 1)
            v_acc = v_acc.strip()
            while v_acc.startswith("[") and not v_acc.endswith("]") and idx < len(lines):
                v_acc = f"{v_acc} {_strip_toml_comment(lines[idx]).strip()}".strip()
                idx += 1
            val: Any = "" if not v_acc else v_acc
            for p in ((json.loads, ast.literal_eval) if v_acc else ()):
                with contextlib.suppress(ValueError, SyntaxError):
                    val = p(v_acc)
                    break
            (data[section] if section and isinstance(data.get(section), dict) else data)[k_raw.strip().strip("\"'")] = val
    return data

def extract_remote_host(remote_url: str) -> str:
    """Extract normalized lowercase hostname from HTTPS, SSH, git, or SCP remote URL."""
    raw = (remote_url or "").strip()
    scp = _SCP_REMOTE_RE.match(raw) if raw else None
    return (scp.group("host") if scp else (urlparse(raw).hostname or "") if raw else "").strip("[]").lower()

def is_remote_blocked_for_github_sync(remote_url: str, policy: Dict[str, Any]) -> Tuple[bool, str]:
    """Return (blocked, reason) for GitHub sync/MCP outbound access."""
    if str(policy.get("tier") or "sanitized_patch").strip().lower() == "airgap":
        return True, "Policy tier='airgap' forbids github_sync and outbound dispatch."
    raw_url, host = (remote_url or "").strip(), extract_remote_host(remote_url)
    patterns = list(dict.fromkeys([*(policy.get("blocked_remote_patterns") or ()), *DEFAULT_BLOCKED_REMOTE_PATTERNS]))
    if host:
        if host == "wd.in" or host.endswith(".wd.in"):
            return True, f"Remote host '{host}' matches blocked corporate domain '*.wd.in'."
        is_local = host in ("localhost", "localhost.localdomain")
        with contextlib.suppress(ValueError):
            ip = ipaddress.ip_address(host)
            is_local = is_local or bool(ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved)
        if is_local:
            return True, f"Remote host '{host}' is a private RFC1918/loopback address."
        hit = next((pat for pat in patterns if str(pat).strip() and (fnmatch.fnmatch(host, str(pat).lower().strip()) or fnmatch.fnmatch(raw_url.lower(), str(pat).lower().strip()))), None)
        if hit is not None:
            return True, f"Remote '{host}' matches blocked_remote_patterns entry '{hit}'."
    allowed = [str(x).strip() for x in (policy.get("allowed_github_remotes") or ()) if str(x).strip()]
    if allowed and raw_url:
        scp = _SCP_REMOTE_RE.match(raw_url) if "github.com" in raw_url.lower() else None
        slug = (scp.group("path").rstrip("/") if (scp and host == "github.com") else urlparse(raw_url).path.strip("/")) if "github.com" in raw_url.lower() else None
        slug = slug[:-4] if slug and slug.endswith(".git") else slug
        if not any(fnmatch.fnmatch(c, a.lower()) for c in (x.lower() for x in (raw_url, host, slug) if x) for a in allowed):
            return True, f"Remote '{raw_url}' is not permitted by allowed_github_remotes."
    return False, ""

def load_repo_policy(repo_root: Optional[Union[str, Path]]) -> Dict[str, Any]:
    """Load .agy-bridge-policy.toml with safe defaults and anti-exfiltration checks."""
    policy: Dict[str, Any] = {"tier": "sanitized_patch", "allowed_github_remotes": [], "blocked_remote_patterns": list(DEFAULT_BLOCKED_REMOTE_PATTERNS), "verify_cmd": None, "max_repair_rounds": DEFAULT_MAX_REPAIR_ROUNDS, "policy_path": None, "remotes": {}, "github_sync_allowed": True, "github_sync_block_reason": None}
    if repo_root is None:
        return policy
    root, toml_path = Path(repo_root), Path(repo_root) / ".agy-bridge-policy.toml"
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
    if root.exists() and (proc := _run_git(["config", "--get-regexp", r"^remote\..*\.url$"], root)).returncode == 0:
        policy["remotes"] = {p[0][7:-4]: p[1].strip() for ln in proc.stdout.splitlines() for p in (ln.split(None, 1),) if len(p) == 2 and p[0].startswith("remote.") and p[0].endswith(".url")}
    if str(policy["tier"]).lower() == "airgap":
        policy["github_sync_allowed"], policy["github_sync_block_reason"] = False, "Policy tier='airgap' forbids github_sync and outbound dispatch."
        return policy
    for r_name, r_url in policy["remotes"].items():
        blocked, reason = is_remote_blocked_for_github_sync(r_url, policy)
        if blocked:
            policy["github_sync_allowed"], policy["github_sync_block_reason"] = False, f"remote '{r_name}': {reason}"
            break
    return policy

def _normalize_rel_set(items: Sequence[str]) -> Set[str]:
    return {c.lstrip("./").lstrip("/") for item in items for c in (str(item).replace("\\", "/").strip(),) if c.lstrip("./").lstrip("/")}

def _find_overlapping_write_sets(subtasks: Sequence[Dict[str, Any]]) -> List[str]:
    seen: Dict[str, str] = {}
    return sorted({p for idx, task in enumerate(subtasks) for tid in (str(task.get("task_id") or f"slot-{idx}"),) for p in _normalize_rel_set(task.get("write_set") or task.get("target_files") or task.get("files") or ()) if seen.setdefault(p, tid) != tid})

def evaluate_factory_route(spec: Dict[str, Any]) -> Dict[str, Any]:
    """Evaluate all 6 quantitative routing gates for web_patch_factory vs local_agy_swarm."""
    subtasks = spec.get("subtasks") or []
    overlaps = _find_overlapping_write_sets(subtasks) if subtasks else []
    ws_disjoint, contract = bool(spec.get("write_set_disjoint", True)) and not overlaps, bool(spec.get("contract_committed", False))
    max_rev, ctx_b, est_loc, v_sec = int(spec.get("max_reverse_imports", 0)), int(spec.get("context_pack_bytes", 0)), int(spec.get("est_diff_loc", 0)), float(spec.get("local_verify_sec", 0.0))
    raw_t = spec.get("target_files")
    t_cnt = len(raw_t) if isinstance(raw_t, (list, tuple, set)) else (int(raw_t) if raw_t is not None else max((len(_normalize_rel_set(st.get("write_set") or st.get("target_files") or st.get("files") or ())) for st in subtasks), default=0))
    checks = (("write_set_disjoint", ws_disjoint), ("contract_committed", contract), ("max_reverse_imports", max_rev <= MAX_FACTORY_REVERSE_IMPORTS), ("context_pack_bytes", ctx_b <= MAX_FACTORY_CONTEXT_BYTES), ("target_files", t_cnt <= MAX_FACTORY_TARGET_FILES), ("est_diff_loc_or_local_verify_sec", est_loc <= MAX_FACTORY_DIFF_LOC and v_sec <= MAX_FACTORY_VERIFY_SEC))
    failed = [name for name, ok in checks if not ok]
    eligible = not failed
    return {"eligible": eligible, "route": "web_patch_factory" if eligible else "local_agy_swarm", "failed_gates": failed, "overlapping_files": overlaps, "metrics": {"write_set_disjoint": ws_disjoint, "contract_committed": contract, "max_reverse_imports": max_rev, "context_pack_bytes": ctx_b, "target_files": t_cnt, "est_diff_loc": est_loc, "local_verify_sec": v_sec}}

def _collect_func_replacements(stmts: Sequence[ast.stmt], lines: List[str], edits: List[Tuple[int, int, str]]) -> None:
    for stmt in stmts:
        if isinstance(stmt, ast.ClassDef):
            _collect_func_replacements(stmt.body, lines, edits)
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.body:
            first, end_ln = stmt.body[0], getattr(stmt, "end_lineno", None) or stmt.body[0].lineno
            if len(stmt.body) == 1 and isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and first.value.value is Ellipsis:
                continue
            nl, prefix = "\n" if lines[end_ln - 1].endswith("\n") else "", lines[first.lineno - 1][: first.col_offset]
            is_doc = isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str)
            if prefix.strip():
                edits.append((first.lineno, end_ln, f"{prefix.rstrip()} ...{nl}"))
            elif not (is_doc and len(stmt.body) == 1):
                edits.append(((getattr(first, "end_lineno", None) or first.lineno) + 1 if is_doc else first.lineno, end_ln, f"{' ' * first.col_offset}...{nl}"))

def extract_python_interface_stub(source: str) -> str:
    """Strip Python function/method bodies to '...' while keeping imports, classes, signatures, and docstrings."""
    if not source.strip():
        return source
    lines, edits = source.splitlines(keepends=True), []
    _collect_func_replacements(ast.parse(source).body, lines, edits)
    out = list(lines)
    for s_ln, e_ln, repl in sorted(edits, key=lambda x: x[0], reverse=True):
        out[s_ln - 1 : e_ln] = [repl]
    return "".join(out)

def _compress_diagnostic(text: str, limit: int = MAX_DIAGNOSTIC_BYTES) -> str:
    raw = (text or "").strip()
    enc = raw.encode("utf-8", errors="replace")
    return raw if len(enc) <= limit else "...[truncated]...\n" + enc[-max(64, limit - 18) :].decode("utf-8", errors="ignore")

def _run_bounded_command(cmd: Union[str, Sequence[str]], cwd: Path, timeout_sec: float = MAX_LOCAL_VERIFY_SECONDS) -> Tuple[int, str]:
    bounded = min(max(0.5, float(timeout_sec)), MAX_LOCAL_VERIFY_SECONDS)
    proc = subprocess.Popen(cmd, cwd=str(cwd), shell=isinstance(cmd, str), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", start_new_session=True)
    try:
        output, _ = proc.communicate(timeout=bounded)
        return proc.returncode, output or ""
    except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        if proc.poll() is None:
            proc.kill()
        out_tail, _ = proc.communicate()
        return 124, f"Command timed out after {bounded:.1f}s\n{out_tail or ''}"

@contextmanager
def _detached_worktree(repo_root: Path, base_sha: str, *, prefix: str, base_dir: Optional[Path] = None, keep_check: Optional[Callable[[Path], bool]] = None) -> Iterator[Path]:
    parent_to_clean = None if base_dir is not None else Path(tempfile.mkdtemp(prefix=f"{prefix}_"))
    if base_dir is not None:
        base_dir.mkdir(parents=True, exist_ok=True)
    wt_dir = (base_dir / f"{prefix}_{uuid4_hex()[:8]}") if base_dir is not None else (parent_to_clean / "wt")  # type: ignore[operator]
    try:
        _run_git(["worktree", "add", "--detach", str(wt_dir), base_sha], repo_root, check=True)
        yield wt_dir
    finally:
        if not (keep_check and keep_check(wt_dir)):
            _run_git(["worktree", "remove", "--force", str(wt_dir)], repo_root)
            shutil.rmtree(wt_dir, ignore_errors=True)
            _run_git(["worktree", "prune"], repo_root)
            if parent_to_clean is not None:
                shutil.rmtree(parent_to_clean, ignore_errors=True)

def _merge_refs(cwd: Path, refs: Sequence[str], *, no_commit: bool = False, commit_msg_fn: Optional[Callable[[str], str]] = None, rollback_sha: Optional[str] = None, err_tag: str = "MERGE_CONFLICT") -> Optional[str]:
    for ref in refs:
        msg = commit_msg_fn(ref) if commit_msg_fn else f"merge {ref}"
        proc = _run_git([*_GIT_ID_ARGS, "merge", "--no-ff", *(["--no-commit"] if no_commit else ["-m", msg]), ref], cwd)
        if proc.returncode != 0:
            _run_git(["merge", "--abort"], cwd)
            if rollback_sha:
                _run_git(["reset", "--hard", rollback_sha], cwd, check=True)
            return f"{err_tag} on {ref}: {_compress_diagnostic(proc.stderr or proc.stdout)}"
        if no_commit and _run_git(["status", "--porcelain=v1"], cwd, check=True).stdout.strip():
            _run_git([*_GIT_ID_ARGS, "commit", "-m", msg], cwd, check=True)
    return None

class PatchFactoryOrchestrator:
    """Orchestrates isolated detached-worktree patch compile-repair loops and batch pre-merge."""

    def __init__(self, repo_root: Optional[Union[str, Path]] = None, *, dispatch_fn: Optional[Callable[..., Any]] = None, worktree_base_dir: Optional[Union[str, Path]] = None, unslop_cmd: Optional[Sequence[str]] = None) -> None:
        self.repo_root = Path(repo_root or Path.cwd()).resolve()
        self.dispatch_fn = dispatch_fn
        self.worktree_base_dir = Path(worktree_base_dir).resolve() if worktree_base_dir else None
        self.unslop_cmd = list(unslop_cmd) if unslop_cmd else None

    def _run_unslop_gate(self, wt_dir: Path) -> Tuple[bool, str]:
        script = Path(os.environ.get("AGY_UNSLOP_SCAN_PATH", "").strip()) if os.environ.get("AGY_UNSLOP_SCAN_PATH", "").strip() else Path.home().joinpath(*_UNSLOP_REL_PARTS)
        cmd = [*self.unslop_cmd] if self.unslop_cmd else ([sys.executable, "-B", str(script)] if script.is_file() else None)
        return (True, "") if cmd is None else (lambda r: (r[0] == 0, r[1]))(_run_bounded_command([*cmd, "--worktree", "--repo", str(wt_dir)], wt_dir))

    def _attempt_round(self, wt_dir: Path, clean_id: str, base_sha: str, cur_prompt: str, slot_hint: Optional[str], active_session: str, allowed_set: Optional[Set[str]], eff_verify: Any, run_unslop: bool) -> Tuple[Optional[Dict[str, Any]], str, str]:
        try:
            if self.dispatch_fn is None:
                raise RuntimeError("No dispatch_fn configured on PatchFactoryOrchestrator.")
            raw_resp = self.dispatch_fn(cur_prompt, slot_hint=slot_hint, session_id=active_session)
        except Exception as exc:
            return None, active_session, _compress_diagnostic(f"dispatch_error: {exc}")
        resp_text = str(raw_resp.get("text") or raw_resp.get("response") or raw_resp.get("patch") or raw_resp.get("output") or "") if isinstance(raw_resp, dict) else str(raw_resp or "")
        active_session = str(raw_resp["session_id"]) if (isinstance(raw_resp, dict) and raw_resp.get("session_id")) else active_session
        try:
            env_p = parse_patch_v1(resp_text)
            if allowed_set is not None and (bad := [fp.path for fp in env_p.files if next(iter(_normalize_rel_set([fp.path])), fp.path) not in allowed_set]):
                raise PatchError(f"WRITE_SET_VIOLATION: files outside write_set: {bad}")
            apply_res = apply_patch_v1(env_p, wt_dir, base_commit=base_sha)
        except PatchError as exc:
            return None, active_session, _compress_diagnostic(f"patch_error: {exc}")
        if eff_verify and (v_res := _run_bounded_command(eff_verify, wt_dir, MAX_LOCAL_VERIFY_SECONDS))[0] != 0:
            return None, active_session, _compress_diagnostic(f"verify_failed (exit={v_res[0]}):\n{v_res[1]}")
        if run_unslop and not (u_res := self._run_unslop_gate(wt_dir))[0]:
            return None, active_session, _compress_diagnostic(f"unslop_failed:\n{u_res[1]}")
        _run_git(["add", "-A"], wt_dir, check=True)
        if _run_git(["status", "--porcelain=v1"], wt_dir, check=True).stdout.strip():
            _run_git([*_GIT_ID_ARGS, "commit", "-m", f"agy-bridge(patch-factory): verified {clean_id}"], wt_dir, check=True)
        commit_sha, verified_ref = _run_git(["rev-parse", "HEAD"], wt_dir, check=True).stdout.strip(), f"refs/bridge/verified/{clean_id}"
        _run_git(["update-ref", verified_ref, commit_sha], self.repo_root, check=True)
        return {"status": "VERIFIED", "task_id": clean_id, "ref": verified_ref, "commit": commit_sha, "base_commit": base_sha, "applied_files": apply_res["applied_files"], "tiers_used": apply_res["tiers_used"], "net_loc": apply_res["net_loc"], "session_id": active_session}, active_session, ""

    def run_task(self, task_id: str, prompt: str, *, base_commit: str = "HEAD", verify_cmd: Optional[Union[str, Sequence[str]]] = None, max_repair_rounds: Optional[int] = None, slot_hint: Optional[str] = None, session_id: Optional[str] = None, run_unslop: bool = True, quarantine_on_fail: bool = False, keep_failed_worktree: bool = False, allowed_files: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        """Run isolated compile-repair loop for a single task, returning VERIFIED ref or failure report."""
        clean_id, policy = _validate_task_id(task_id), load_repo_policy(self.repo_root)
        if str(policy.get("tier") or "").lower() == "airgap":
            return {"status": "NOT VERIFIED", "task_id": clean_id, "blocked": True, "reason": "AIRGAP_POLICY_BLOCKED: outbound dispatch is forbidden under tier='airgap'.", "rounds": 0, "ref": None, "commit": None}
        repair_rounds = max(0, int(max_repair_rounds)) if max_repair_rounds is not None else int(policy.get("max_repair_rounds", DEFAULT_MAX_REPAIR_ROUNDS))
        eff_verify, allowed_set = verify_cmd if verify_cmd is not None else policy.get("verify_cmd"), (_normalize_rel_set(allowed_files) if allowed_files is not None else None)
        base_sha = _run_git(["rev-parse", "--verify", base_commit], self.repo_root, check=True).stdout.strip()
        keep_wt, active_session = bool(keep_failed_worktree or quarantine_on_fail), session_id or f"pf-{clean_id}-{uuid4_hex()[:6]}"
        cur_prompt, last_error, verified_ok, total = prompt, "", False, 1 + repair_rounds
        with _detached_worktree(self.repo_root, base_sha, prefix=f"wt_{clean_id}", base_dir=self.worktree_base_dir, keep_check=lambda p: keep_wt and not verified_ok and p.exists()) as wt_dir:
            for r_idx in range(1, total + 1):
                _run_git(["reset", "--hard", base_sha], wt_dir, check=True)
                _run_git(["clean", "-fd"], wt_dir, check=True)
                res, active_session, last_error = self._attempt_round(wt_dir, clean_id, base_sha, cur_prompt, slot_hint, active_session, allowed_set, eff_verify, run_unslop)
                if res is not None:
                    verified_ok = True
                    return {**res, "rounds": r_idx}
                cur_prompt = f"Repair round {r_idx}/{total} for {clean_id}. Previous attempt failed:\n{last_error}\nEmit a valid AGY_PATCH_V1 patch."
            return {"status": "NOT VERIFIED", "task_id": clean_id, "ref": None, "commit": None, "base_commit": base_sha, "rounds": total, "last_error": last_error, "session_id": active_session, "worktree": str(wt_dir) if keep_wt else None}

    def run_batch(self, batch_id: str, subtasks: Sequence[Dict[str, Any]], *, base_commit: str = "HEAD", verify_cmd: Optional[Union[str, Sequence[str]]] = None, max_repair_rounds: Optional[int] = None, max_workers: Optional[int] = None, run_unslop: bool = True) -> Dict[str, Any]:
        """Run disjoint subtasks in parallel worktrees, octopus-merge in detached gate, and verify."""
        clean_bid, policy = _validate_task_id(batch_id), load_repo_policy(self.repo_root)
        fail = lambda reason, **kw: {"status": "NOT VERIFIED", "batch_id": clean_bid, "reason": reason, "results": {}, **kw}
        if str(policy.get("tier") or "").lower() == "airgap":
            return fail("AIRGAP_POLICY_BLOCKED: outbound dispatch is forbidden under tier='airgap'.", blocked=True)
        if not subtasks:
            return fail("EMPTY_BATCH: no subtasks provided.")
        for spec in subtasks:
            _validate_task_id(str(spec["task_id"]))
        if overlaps := _find_overlapping_write_sets(subtasks):
            return fail(f"WRITE_SET_CONFLICT: overlapping write_set files {overlaps}", overlapping_files=overlaps)
        base_sha = _run_git(["rev-parse", "--verify", base_commit], self.repo_root, check=True).stdout.strip()
        with ThreadPoolExecutor(max_workers=min(MAX_PARALLEL_SLOTS, len(subtasks), max(1, int(max_workers or MAX_PARALLEL_SLOTS)))) as pool:
            pairs = [f.result() for f in [pool.submit(lambda s: (_validate_task_id(str(s["task_id"])), self.run_task(_validate_task_id(str(s["task_id"])), str(s["prompt"]), base_commit=base_sha, verify_cmd=s.get("verify_cmd"), max_repair_rounds=s.get("max_repair_rounds", max_repair_rounds), slot_hint=s.get("slot_hint") or str(s["task_id"]), session_id=s.get("session_id"), run_unslop=run_unslop, allowed_files=s.get("write_set") or s.get("target_files") or s.get("files"))), item) for item in subtasks]]
        ordered_ids, results = [t for t, _ in pairs], dict(pairs)
        if failed := [tid for tid in ordered_ids if results[tid].get("status") != "VERIFIED"]:
            return fail(f"SUBTASK_FAILED: {failed}", failed_tasks=failed, results=results)
        verified_refs = [str(results[tid]["ref"]) for tid in ordered_ids]
        with _detached_worktree(self.repo_root, base_sha, prefix=f"wt_batch_{clean_bid}_merge") as merge_wt:
            if err := _merge_refs(merge_wt, verified_refs, no_commit=True, commit_msg_fn=lambda r: f"agy-bridge(octopus-gate): {r}", err_tag="OCTOPUS_MERGE_CONFLICT"):
                return fail(err, verified_refs=verified_refs, results=results)
            if (bv := verify_cmd if verify_cmd is not None else policy.get("verify_cmd")) and (b_res := _run_bounded_command(bv, merge_wt, MAX_LOCAL_VERIFY_SECONDS))[0] != 0:
                return fail(f"BATCH_VERIFY_FAILED (exit={b_res[0]}): {_compress_diagnostic(b_res[1])}", verified_refs=verified_refs, results=results)
            return {"status": "VERIFIED", "batch_id": clean_bid, "base_commit": base_sha, "verified_refs": verified_refs, "results": results}

def land_verified_refs(repo_root: Union[str, Path], task_ids: Sequence[str], *, verify_cmd: Optional[Union[str, Sequence[str]]] = None, dry_run: bool = False) -> Dict[str, Any]:
    """Safely merge verified refs into a clean repo_root and clean up refs after smoke pass."""
    root, fail = Path(repo_root).resolve(), lambda err, **kw: {"ok": False, "status": "NOT VERIFIED", "error": err, **kw}
    if not task_ids:
        return fail("No task_ids provided to land.")
    refs = [f"refs/bridge/verified/{_validate_task_id(tid)}" for tid in task_ids]
    if _run_git(["status", "--porcelain=v1", "-uall"], root, check=True).stdout.strip():
        return fail("DIRTY_WORKING_TREE: commit or stash uncommitted changes before landing verified refs.")
    missing = next((r for r in refs if _run_git(["rev-parse", "--verify", "--quiet", r], root).returncode != 0), None)
    if missing:
        return fail(f"MISSING_VERIFIED_REF: {missing} does not exist.")
    prev_head = _run_git(["rev-parse", "HEAD"], root, check=True).stdout.strip()
    if dry_run:
        with _detached_worktree(root, prev_head, prefix="agy_land_dry") as tmp_wt:
            err = _merge_refs(tmp_wt, refs, err_tag="DRY_RUN_MERGE_CONFLICT")
            return fail(err, dry_run=True) if err else {"ok": True, "status": "VERIFIED", "dry_run": True, "prev_head": prev_head, "landed_refs": refs, "cleaned_refs": []}
    if err := _merge_refs(root, refs, commit_msg_fn=lambda r: f"agy-bridge(land): merge {r}", rollback_sha=prev_head, err_tag="LAND_MERGE_CONFLICT"):
        return fail(err, dry_run=False, rolled_back=True, prev_head=prev_head)
    if verify_cmd:
        rc, out = _run_bounded_command(verify_cmd, root, MAX_LOCAL_VERIFY_SECONDS)
        if rc != 0:
            _run_git(["reset", "--hard", prev_head], root, check=True)
            return fail(f"LAND_SMOKE_FAILED (exit={rc}): {_compress_diagnostic(out)}", dry_run=False, rolled_back=True, prev_head=prev_head)
    for ref in refs:
        _run_git(["update-ref", "-d", ref], root, check=True)
    return {"ok": True, "status": "VERIFIED", "dry_run": False, "rolled_back": False, "prev_head": prev_head, "new_head": _run_git(["rev-parse", "HEAD"], root, check=True).stdout.strip(), "landed_refs": refs, "cleaned_refs": refs}

def _emit_cli(payload: Dict[str, Any], message: str, as_json: bool, *, ok: bool = True) -> int:
    print(json.dumps(payload, indent=2) if as_json else message, file=sys.stdout if (as_json or ok) else sys.stderr)
    return 0 if ok else 1

def cmd_factory(args: argparse.Namespace) -> int:
    """CLI entrypoint for `agy-bridge factory`."""
    repo_root, spec_raw, dry_run, as_json = Path(getattr(args, "repo", None) or getattr(args, "project", None) or ".").resolve(), getattr(args, "spec", None), bool(getattr(args, "dry_run", False)), bool(getattr(args, "json", False))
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
        kw = {"base_commit": str(spec.get("base_commit") or "HEAD"), "verify_cmd": spec.get("verify_cmd"), "max_repair_rounds": spec.get("max_repair_rounds")}
        res = orch.run_batch(str(spec.get("batch_id") or "batch"), spec["subtasks"], **kw) if spec.get("subtasks") else orch.run_task(str(spec.get("task_id") or "task"), str(spec.get("prompt") or ""), **kw)
    except Exception as exc:
        return _emit_cli({"ok": False, "status": "NOT VERIFIED", "error": str(exc)}, f"factory failed: {exc}", as_json, ok=False)
    return _emit_cli(res, f"status={res.get('status')}", as_json, ok=res.get("status") == "VERIFIED")

def cmd_land(args: argparse.Namespace) -> int:
    """CLI entrypoint for `agy-bridge land`."""
    repo_root, as_json = Path(getattr(args, "repo", None) or getattr(args, "project", None) or ".").resolve(), bool(getattr(args, "json", False))
    try:
        res = land_verified_refs(repo_root, list(getattr(args, "task_ids", None) or ()), verify_cmd=getattr(args, "verify_cmd", None), dry_run=bool(getattr(args, "dry_run", False)))
    except ValueError as exc:
        return _emit_cli({"ok": False, "status": "NOT VERIFIED", "error": str(exc)}, f"land failed: {exc}", as_json, ok=False)
    return _emit_cli(res, f"Landed {len(res.get('landed_refs', []))} verified ref(s)." if res.get("ok") else f"land failed: {res.get('error')}", as_json, ok=bool(res.get("ok")))
