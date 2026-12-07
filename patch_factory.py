#!/usr/bin/env python3
"""Dual-mode Git co-maintainer, policy gate, parallel patch factory, and landing flow."""
from __future__ import annotations

import argparse, ast, contextlib, fnmatch, ipaddress, json, os, re, shutil, signal, subprocess, sys, tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple, Union
from urllib.parse import urlparse
from _bridge_util import _run_git, _validate_task_id, uuid4_hex
from patch_applier import PatchError, apply_patch_v1, parse_patch_v1

DEFAULT_MAX_REPAIR_ROUNDS, MAX_LOCAL_VERIFY_SECONDS, MAX_DIAGNOSTIC_BYTES = 2, 60.0, 4096
MAX_FACTORY_CONTEXT_BYTES, MAX_FACTORY_TARGET_FILES, MAX_FACTORY_REVERSE_IMPORTS = 90_000, 4, 4
MAX_FACTORY_DIFF_LOC, MAX_FACTORY_VERIFY_SEC, MAX_PARALLEL_SLOTS = 350, 15.0, 6
DEFAULT_BLOCKED_REMOTE_PATTERNS: Tuple[str, ...] = ("*.wd.in",)
_SCP_RE, _GIT_ID = re.compile(r"^[^@/\s]+@(?P<host>[^:/\s]+):(?P<path>.+)$"), ("-c", "user.name=agy-patch-factory", "-c", "user.email=agy-bridge@local")
_UNSLOP_REL = (".gemini", "config", "plugins", "agy-pstack", "scripts", "unslop_scan.py")
_git_out = lambda cwd, args: _run_git(cwd, args, check=True).stdout.strip()
_clip = lambda txt, lim=MAX_DIAGNOSTIC_BYTES: (r := (txt or "").strip()) if len(e := (txt or "").strip().encode("utf-8", errors="replace")) <= lim else "...[truncated]...\n" + e[-max(64, lim - 18) :].decode("utf-8", errors="ignore")
_norm_rel = lambda items: {c.lstrip("./").lstrip("/") for x in items for c in (str(x).replace("\\", "/").strip(),) if c.lstrip("./").lstrip("/")}

def _find_overlaps(subs: Sequence[Dict[str, Any]]) -> List[str]:
    seen: Dict[str, str] = {}
    return sorted({p for i, t in enumerate(subs) for tid in (str(t.get("task_id") or f"slot-{i}"),) for p in _norm_rel(t.get("write_set") or t.get("target_files") or t.get("files") or ()) if seen.setdefault(p, tid) != tid})

def _parse_simple_toml(text: str) -> Dict[str, Any]:
    strip = lambda s: re.sub(r'''^((?:[^"'#\\]|\\.|"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')*).*''', r"\1", s).strip()
    data, sec, lines, idx = {}, None, text.splitlines(), 0
    while idx < len(lines):
        cl, idx = strip(lines[idx]), idx + 1
        if cl.startswith("[") and cl.endswith("]"):
            if sec := cl[1:-1].strip().strip("\"'"):
                data.setdefault(sec, {})
        elif "=" in cl:
            k, v = (x.strip() for x in cl.split("=", 1))
            while v.startswith("[") and not v.endswith("]") and idx < len(lines):
                v, idx = f"{v} {strip(lines[idx])}".strip(), idx + 1
            for p in ((json.loads, ast.literal_eval) if v else ()):
                with contextlib.suppress(ValueError, SyntaxError):
                    v = p(v)
                    break
            (data[sec] if sec and isinstance(data.get(sec), dict) else data)[k.strip("\"'")] = v
    return data

def extract_remote_host(remote_url: str) -> str:
    raw = (remote_url or "").strip()
    return (m.group("host") if (m := _SCP_RE.match(raw)) else (urlparse(raw).hostname or "")).strip("[]").lower() if raw else ""

def is_remote_blocked_for_github_sync(remote_url: str, policy: Dict[str, Any]) -> Tuple[bool, str]:
    """Return (blocked, reason) for GitHub sync/MCP outbound access."""
    if str(policy.get("tier") or "sanitized_patch").strip().lower() == "airgap":
        return True, "Policy tier='airgap' forbids github_sync and outbound dispatch."
    raw, host = (remote_url or "").strip(), extract_remote_host(remote_url)
    pats = list(dict.fromkeys([*(policy.get("blocked_remote_patterns") or ()), *DEFAULT_BLOCKED_REMOTE_PATTERNS]))
    if host:
        if host == "wd.in" or host.endswith(".wd.in"):
            return True, f"Remote host '{host}' matches blocked corporate domain '*.wd.in'."
        is_loc = host in ("localhost", "localhost.localdomain")
        with contextlib.suppress(ValueError):
            is_loc = is_loc or bool((ip := ipaddress.ip_address(host)).is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved)
        if is_loc:
            return True, f"Remote host '{host}' is a private RFC1918/loopback address."
        if (hit := next((p for p in pats if str(p).strip() and (fnmatch.fnmatch(host, str(p).lower().strip()) or fnmatch.fnmatch(raw.lower(), str(p).lower().strip()))), None)) is not None:
            return True, f"Remote '{host}' matches blocked_remote_patterns entry '{hit}'."
    if (allowed := [str(x).strip() for x in (policy.get("allowed_github_remotes") or ()) if str(x).strip()]) and raw:
        scp = _SCP_RE.match(raw) if "github.com" in raw.lower() else None
        slug = ((scp.group("path").rstrip("/") if (scp and host == "github.com") else urlparse(raw).path.strip("/")) if "github.com" in raw.lower() else None)
        slug = slug[:-4] if slug and slug.endswith(".git") else slug
        if not any(fnmatch.fnmatch(c, a.lower()) for c in (x.lower() for x in (raw, host, slug) if x) for a in allowed):
            return True, f"Remote '{raw}' is not permitted by allowed_github_remotes."
    return False, ""

def load_repo_policy(repo_root: Optional[Union[str, Path]]) -> Dict[str, Any]:
    """Load .agy-bridge-policy.toml with safe defaults and anti-exfiltration checks."""
    pol: Dict[str, Any] = {"tier": "sanitized_patch", "allowed_github_remotes": [], "blocked_remote_patterns": list(DEFAULT_BLOCKED_REMOTE_PATTERNS), "verify_cmd": None, "max_repair_rounds": DEFAULT_MAX_REPAIR_ROUNDS, "policy_path": None, "remotes": {}, "github_sync_allowed": True, "github_sync_block_reason": None}
    if repo_root is None:
        return pol
    root, toml_p = Path(repo_root), Path(repo_root) / ".agy-bridge-policy.toml"
    if toml_p.is_file():
        flat: Dict[str, Any] = {}
        for k, v in _parse_simple_toml(toml_p.read_text(encoding="utf-8")).items():
            flat.update(v) if isinstance(v, dict) else flat.__setitem__(k, v)
        pol["tier"] = str(flat.get("tier") or "").strip() or pol["tier"]
        for k in ("allowed_github_remotes", "blocked_remote_patterns"):
            if isinstance(flat.get(k), list):
                vals = [str(x).strip() for x in flat[k] if str(x).strip()]
                pol[k] = list(dict.fromkeys([*DEFAULT_BLOCKED_REMOTE_PATTERNS, *vals])) if k == "blocked_remote_patterns" else vals
        pol["verify_cmd"], pol["max_repair_rounds"], pol["policy_path"] = flat.get("verify_cmd") or None, max(0, int(flat["max_repair_rounds"])) if "max_repair_rounds" in flat else pol["max_repair_rounds"], str(toml_p)
    if root.exists() and (proc := _run_git(root, ["config", "--get-regexp", r"^remote\..*\.url$"])).returncode == 0:
        pol["remotes"] = {p[0][7:-4]: p[1].strip() for ln in proc.stdout.splitlines() for p in (ln.split(None, 1),) if len(p) == 2 and p[0].startswith("remote.") and p[0].endswith(".url")}
    if str(pol["tier"]).lower() == "airgap":
        pol["github_sync_allowed"], pol["github_sync_block_reason"] = False, "Policy tier='airgap' forbids github_sync and outbound dispatch."
    elif hit := next(((rn, rsn) for rn, ru in pol["remotes"].items() for blk, rsn in (is_remote_blocked_for_github_sync(ru, pol),) if blk), None):
        pol["github_sync_allowed"], pol["github_sync_block_reason"] = False, f"remote '{hit[0]}': {hit[1]}"
    return pol

def evaluate_factory_route(spec: Dict[str, Any]) -> Dict[str, Any]:
    """Evaluate all 6 quantitative routing gates for web_patch_factory vs local_agy_swarm."""
    subs, ov, cc = spec.get("subtasks") or [], (_find_overlaps(spec.get("subtasks") or []) if spec.get("subtasks") else []), bool(spec.get("contract_committed", False))
    ws, mrev, ctxb, eloc, vsec = bool(spec.get("write_set_disjoint", True)) and not ov, int(spec.get("max_reverse_imports", 0)), int(spec.get("context_pack_bytes", 0)), int(spec.get("est_diff_loc", 0)), float(spec.get("local_verify_sec", 0.0))
    rt = spec.get("target_files")
    tc = len(rt) if isinstance(rt, (list, tuple, set)) else (int(rt) if rt is not None else max((len(_norm_rel(s.get("write_set") or s.get("target_files") or s.get("files") or ())) for s in subs), default=0))
    failed = [n for n, ok in (("write_set_disjoint", ws), ("contract_committed", cc), ("max_reverse_imports", mrev <= MAX_FACTORY_REVERSE_IMPORTS), ("context_pack_bytes", ctxb <= MAX_FACTORY_CONTEXT_BYTES), ("target_files", tc <= MAX_FACTORY_TARGET_FILES), ("est_diff_loc_or_local_verify_sec", eloc <= MAX_FACTORY_DIFF_LOC and vsec <= MAX_FACTORY_VERIFY_SEC)) if not ok]
    return {"eligible": not failed, "route": "web_patch_factory" if not failed else "local_agy_swarm", "failed_gates": failed, "overlapping_files": ov, "metrics": {"write_set_disjoint": ws, "contract_committed": cc, "max_reverse_imports": mrev, "context_pack_bytes": ctxb, "target_files": tc, "est_diff_loc": eloc, "local_verify_sec": vsec}}

def extract_python_interface_stub(source: str) -> str:
    """Strip Python function/method bodies to '...' while keeping signatures and docstrings."""
    if not source.strip():
        return source
    lines, edits = source.splitlines(keepends=True), []
    def _walk(stmts: Sequence[ast.stmt]) -> None:
        for s in stmts:
            if isinstance(s, ast.ClassDef):
                _walk(s.body)
            elif isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)) and s.body:
                f, end_ln = s.body[0], getattr(s, "end_lineno", None) or s.body[0].lineno
                if not (len(s.body) == 1 and isinstance(f, ast.Expr) and isinstance(f.value, ast.Constant) and f.value.value is Ellipsis):
                    nl, pfx = ("\n" if lines[end_ln - 1].endswith("\n") else ""), lines[f.lineno - 1][: f.col_offset]
                    is_doc = isinstance(f, ast.Expr) and isinstance(f.value, ast.Constant) and isinstance(f.value.value, str)
                    if pfx.strip() or not (is_doc and len(s.body) == 1):
                        edits.append(((f.lineno, end_ln, f"{pfx.rstrip()} ...{nl}") if pfx.strip() else ((getattr(f, "end_lineno", None) or f.lineno) + 1 if is_doc else f.lineno, end_ln, f"{' ' * f.col_offset}...{nl}")))
    _walk(ast.parse(source).body)
    out = list(lines)
    for s_ln, e_ln, repl in sorted(edits, key=lambda x: x[0], reverse=True):
        out[s_ln - 1 : e_ln] = [repl]
    return "".join(out)

def _run_bounded(cmd: Union[str, Sequence[str]], cwd: Path, timeout_sec: float = MAX_LOCAL_VERIFY_SECONDS) -> Tuple[int, str]:
    bounded = min(max(0.5, float(timeout_sec)), MAX_LOCAL_VERIFY_SECONDS)
    proc = subprocess.Popen(cmd, cwd=str(cwd), shell=isinstance(cmd, str), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", start_new_session=True)
    try:
        out, _ = proc.communicate(timeout=bounded)
        return proc.returncode, out or ""
    except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        if proc.poll() is None:
            proc.kill()
        return 124, f"Command timed out after {bounded:.1f}s\n{proc.communicate()[0] or ''}"

@contextmanager
def _detached_wt(repo_root: Path, base_sha: str, prefix: str, base_dir: Optional[Path] = None, keep_check: Optional[Callable[[Path], bool]] = None) -> Iterator[Path]:
    parent = None if base_dir is not None else Path(tempfile.mkdtemp(prefix=f"{prefix}_"))
    if base_dir is not None:
        base_dir.mkdir(parents=True, exist_ok=True)
    wt_dir = (base_dir / f"{prefix}_{uuid4_hex()[:8]}") if base_dir is not None else (parent / "wt")  # type: ignore[operator]
    try:
        _run_git(repo_root, ["worktree", "add", "--detach", str(wt_dir), base_sha], check=True)
        yield wt_dir
    finally:
        if not (keep_check and keep_check(wt_dir)):
            _run_git(repo_root, ["worktree", "remove", "--force", str(wt_dir)])
            shutil.rmtree(wt_dir, ignore_errors=True)
            _run_git(repo_root, ["worktree", "prune"])
            if parent is not None:
                shutil.rmtree(parent, ignore_errors=True)

def _merge_refs(cwd: Path, refs: Sequence[str], *, no_commit: bool = False, msg_fn: Optional[Callable[[str], str]] = None, rollback: Optional[str] = None, tag: str = "MERGE_CONFLICT") -> Optional[str]:
    for ref in refs:
        msg = msg_fn(ref) if msg_fn else f"merge {ref}"
        if (p := _run_git(cwd, [*_GIT_ID, "merge", "--no-ff", *(["--no-commit"] if no_commit else ["-m", msg]), ref])).returncode != 0:
            _run_git(cwd, ["merge", "--abort"])
            if rollback:
                _run_git(cwd, ["reset", "--hard", rollback], check=True)
            return f"{tag} on {ref}: {_clip(p.stderr or p.stdout)}"
        if no_commit and _git_out(cwd, ["status", "--porcelain=v1"]):
            _run_git(cwd, [*_GIT_ID, "commit", "-m", msg], check=True)
    return None

class PatchFactoryOrchestrator:
    """Orchestrates isolated detached-worktree patch compile-repair loops and batch pre-merge."""

    def __init__(self, repo_root: Optional[Union[str, Path]] = None, *, dispatch_fn: Optional[Callable[..., Any]] = None, worktree_base_dir: Optional[Union[str, Path]] = None, unslop_cmd: Optional[Sequence[str]] = None) -> None:
        self.repo_root, self.dispatch_fn = Path(repo_root or Path.cwd()).resolve(), dispatch_fn
        self.worktree_base_dir = Path(worktree_base_dir).resolve() if worktree_base_dir else None
        self.unslop_cmd = list(unslop_cmd) if unslop_cmd else None

    def _attempt(self, wt: Path, cid: str, sha0: str, pr: str, hint: Optional[str], sess: str, aset: Optional[set], vcmd: Any, unslop: Any) -> Tuple[Optional[Dict[str, Any]], str, str]:
        try:
            if self.dispatch_fn is None:
                raise RuntimeError("No dispatch_fn configured.")
            raw = self.dispatch_fn(pr, slot_hint=hint, session_id=sess)
        except Exception as exc:
            return None, sess, _clip(f"dispatch_error: {exc}")
        resp = str(raw.get("text") or raw.get("response") or raw.get("patch") or raw.get("output") or "") if isinstance(raw, dict) else str(raw or "")
        sess = str(raw["session_id"]) if isinstance(raw, dict) and raw.get("session_id") else sess
        try:
            ep = parse_patch_v1(resp)
            if aset is not None and (bad := [fp.path for fp in ep.files if next(iter(_norm_rel([fp.path])), fp.path) not in aset]):
                raise PatchError(f"WRITE_SET_VIOLATION: files outside write_set: {bad}")
            ares = apply_patch_v1(ep, wt, base_commit=sha0)
        except PatchError as exc:
            return None, sess, _clip(f"patch_error: {exc}")
        for tag, cmd in (("verify_failed", vcmd), ("unslop_failed", [*unslop, "--worktree", "--repo", str(wt)] if unslop else None)):
            if cmd and (r := _run_bounded(cmd, wt, MAX_LOCAL_VERIFY_SECONDS))[0] != 0:
                return None, sess, _clip(f"{tag} (exit={r[0]}):\n{r[1]}")
        _run_git(wt, ["add", "-A"], check=True)
        if _git_out(wt, ["status", "--porcelain=v1"]):
            _run_git(wt, [*_GIT_ID, "commit", "-m", f"agy-bridge(patch-factory): verified {cid}"], check=True)
        sha, ref = _git_out(wt, ["rev-parse", "HEAD"]), f"refs/bridge/verified/{cid}"
        _run_git(self.repo_root, ["update-ref", ref, sha], check=True)
        return {"status": "VERIFIED", "task_id": cid, "ref": ref, "commit": sha, "base_commit": sha0, "applied_files": ares["applied_files"], "tiers_used": ares["tiers_used"], "net_loc": ares["net_loc"], "session_id": sess}, sess, ""

    def run_task(self, task_id: str, prompt: str, *, base_commit: str = "HEAD", verify_cmd: Optional[Union[str, Sequence[str]]] = None, max_repair_rounds: Optional[int] = None, slot_hint: Optional[str] = None, session_id: Optional[str] = None, run_unslop: bool = True, quarantine_on_fail: bool = False, keep_failed_worktree: bool = False, allowed_files: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        """Run isolated compile-repair loop for a single task, returning VERIFIED ref or failure report."""
        cid, pol = _validate_task_id(task_id), load_repo_policy(self.repo_root)
        if str(pol.get("tier") or "").lower() == "airgap":
            return {"status": "NOT VERIFIED", "task_id": cid, "blocked": True, "reason": "AIRGAP_POLICY_BLOCKED: outbound dispatch is forbidden under tier='airgap'.", "rounds": 0, "ref": None, "commit": None}
        rounds = 1 + (max(0, int(max_repair_rounds)) if max_repair_rounds is not None else int(pol.get("max_repair_rounds", DEFAULT_MAX_REPAIR_ROUNDS)))
        vcmd, aset = (verify_cmd if verify_cmd is not None else pol.get("verify_cmd")), (_norm_rel(allowed_files) if allowed_files is not None else None)
        sha0, keep_wt, sess, cur_p, err, ok = _git_out(self.repo_root, ["rev-parse", "--verify", base_commit]), bool(keep_failed_worktree or quarantine_on_fail), session_id or f"pf-{cid}-{uuid4_hex()[:6]}", prompt, "", False
        us_s = Path(ep) if (ep := os.environ.get("AGY_UNSLOP_SCAN_PATH", "").strip()) else Path.home().joinpath(*_UNSLOP_REL)
        us_cmd = ([*self.unslop_cmd] if self.unslop_cmd else ([sys.executable, "-B", str(us_s)] if us_s.is_file() else None)) if run_unslop else None
        with _detached_wt(self.repo_root, sha0, f"wt_{cid}", self.worktree_base_dir, lambda p: keep_wt and not ok and p.exists()) as wt:
            for r_i in range(1, rounds + 1):
                _run_git(wt, ["reset", "--hard", sha0], check=True)
                _run_git(wt, ["clean", "-fd"], check=True)
                res, sess, err = self._attempt(wt, cid, sha0, cur_p, slot_hint, sess, aset, vcmd, us_cmd)
                if res is not None:
                    ok = True
                    return {**res, "rounds": r_i}
                cur_p = f"Repair round {r_i}/{rounds} for {cid}. Previous attempt failed:\n{err}\nEmit a valid AGY_PATCH_V1 patch."
            return {"status": "NOT VERIFIED", "task_id": cid, "ref": None, "commit": None, "base_commit": sha0, "rounds": rounds, "last_error": err, "session_id": sess, "worktree": str(wt) if keep_wt else None}

    def run_batch(self, batch_id: str, subtasks: Sequence[Dict[str, Any]], *, base_commit: str = "HEAD", verify_cmd: Optional[Union[str, Sequence[str]]] = None, max_repair_rounds: Optional[int] = None, max_workers: Optional[int] = None, run_unslop: bool = True) -> Dict[str, Any]:
        """Run disjoint subtasks in parallel worktrees, octopus-merge in detached gate, and verify."""
        cbid, pol = _validate_task_id(batch_id), load_repo_policy(self.repo_root)
        fail = lambda reason, **kw: {"status": "NOT VERIFIED", "batch_id": cbid, "reason": reason, "results": {}, **kw}
        if str(pol.get("tier") or "").lower() == "airgap":
            return fail("AIRGAP_POLICY_BLOCKED: outbound dispatch is forbidden under tier='airgap'.", blocked=True)
        if not subtasks:
            return fail("EMPTY_BATCH: no subtasks provided.")
        for s in subtasks:
            _validate_task_id(str(s["task_id"]))
        if ov := _find_overlaps(subtasks):
            return fail(f"WRITE_SET_CONFLICT: overlapping write_set files {ov}", overlapping_files=ov)
        sha0 = _git_out(self.repo_root, ["rev-parse", "--verify", base_commit])
        with ThreadPoolExecutor(max_workers=min(MAX_PARALLEL_SLOTS, len(subtasks), max(1, int(max_workers or MAX_PARALLEL_SLOTS)))) as pool:
            pairs = [f.result() for f in [pool.submit(lambda s: (_validate_task_id(str(s["task_id"])), self.run_task(_validate_task_id(str(s["task_id"])), str(s["prompt"]), base_commit=sha0, verify_cmd=s.get("verify_cmd"), max_repair_rounds=s.get("max_repair_rounds", max_repair_rounds), slot_hint=s.get("slot_hint") or str(s["task_id"]), session_id=s.get("session_id"), run_unslop=run_unslop, allowed_files=s.get("write_set") or s.get("target_files") or s.get("files"))), item) for item in subtasks]]
        oids, results = [t for t, _ in pairs], dict(pairs)
        if failed := [tid for tid in oids if results[tid].get("status") != "VERIFIED"]:
            return fail(f"SUBTASK_FAILED: {failed}", failed_tasks=failed, results=results)
        v_refs = [str(results[tid]["ref"]) for tid in oids]
        with _detached_wt(self.repo_root, sha0, f"wt_batch_{cbid}_merge") as mwt:
            if err := _merge_refs(mwt, v_refs, no_commit=True, msg_fn=lambda r: f"agy-bridge(octopus-gate): {r}", tag="OCTOPUS_MERGE_CONFLICT"):
                return fail(err, verified_refs=v_refs, results=results)
            if (bv := verify_cmd if verify_cmd is not None else pol.get("verify_cmd")) and (br := _run_bounded(bv, mwt, MAX_LOCAL_VERIFY_SECONDS))[0] != 0:
                return fail(f"BATCH_VERIFY_FAILED (exit={br[0]}): {_clip(br[1])}", verified_refs=v_refs, results=results)
            return {"status": "VERIFIED", "batch_id": cbid, "base_commit": sha0, "verified_refs": v_refs, "results": results}

def land_verified_refs(repo_root: Union[str, Path], task_ids: Sequence[str], *, verify_cmd: Optional[Union[str, Sequence[str]]] = None, dry_run: bool = False) -> Dict[str, Any]:
    """Safely merge verified refs into a clean repo_root and clean up refs after smoke pass."""
    root, fail = Path(repo_root).resolve(), lambda err, **kw: {"ok": False, "status": "NOT VERIFIED", "error": err, **kw}
    if not task_ids:
        return fail("No task_ids provided to land.")
    refs = [f"refs/bridge/verified/{_validate_task_id(tid)}" for tid in task_ids]
    if _git_out(root, ["status", "--porcelain=v1", "-uall"]):
        return fail("DIRTY_WORKING_TREE: commit or stash uncommitted changes before landing verified refs.")
    if missing := next((r for r in refs if _run_git(root, ["rev-parse", "--verify", "--quiet", r]).returncode != 0), None):
        return fail(f"MISSING_VERIFIED_REF: {missing} does not exist.")
    prev = _git_out(root, ["rev-parse", "HEAD"])
    if dry_run:
        with _detached_wt(root, prev, "agy_land_dry") as twt:
            err = _merge_refs(twt, refs, tag="DRY_RUN_MERGE_CONFLICT")
            return fail(err, dry_run=True) if err else {"ok": True, "status": "VERIFIED", "dry_run": True, "prev_head": prev, "landed_refs": refs, "cleaned_refs": []}
    if err := _merge_refs(root, refs, msg_fn=lambda r: f"agy-bridge(land): merge {r}", rollback=prev, tag="LAND_MERGE_CONFLICT"):
        return fail(err, dry_run=False, rolled_back=True, prev_head=prev)
    if verify_cmd and (rc_out := _run_bounded(verify_cmd, root, MAX_LOCAL_VERIFY_SECONDS))[0] != 0:
        _run_git(root, ["reset", "--hard", prev], check=True)
        return fail(f"LAND_SMOKE_FAILED (exit={rc_out[0]}): {_clip(rc_out[1])}", dry_run=False, rolled_back=True, prev_head=prev)
    for ref in refs:
        _run_git(root, ["update-ref", "-d", ref], check=True)
    return {"ok": True, "status": "VERIFIED", "dry_run": False, "rolled_back": False, "prev_head": prev, "new_head": _git_out(root, ["rev-parse", "HEAD"]), "landed_refs": refs, "cleaned_refs": refs}

def _emit(payload: Dict[str, Any], message: str, as_json: bool, ok: bool = True) -> int:
    print(json.dumps(payload, indent=2) if as_json else message, file=sys.stdout if (as_json or ok) else sys.stderr)
    return 0 if ok else 1

def _cli_root(args: argparse.Namespace) -> Tuple[Path, bool]:
    return Path(getattr(args, "repo", None) or getattr(args, "project", None) or ".").resolve(), bool(getattr(args, "json", False))

def cmd_factory(args: argparse.Namespace) -> int:
    root, js = _cli_root(args)
    if not (spec_raw := getattr(args, "spec", None)):
        return _emit({"ok": False, "error": "Missing --spec JSON file or payload."}, "Missing --spec JSON file or payload.", js, False)
    try:
        spec = json.loads(c.read_text(encoding="utf-8") if (c := Path(str(spec_raw))).is_file() else str(spec_raw))
    except (OSError, json.JSONDecodeError) as exc:
        return _emit({"ok": False, "error": str(exc)}, f"Invalid --spec: {exc}", js, False)
    rev, pol = evaluate_factory_route(spec), load_repo_policy(root)
    if getattr(args, "dry_run", False):
        return _emit({"ok": rev["eligible"], "dry_run": True, "route_eval": rev, "policy": pol}, f"route={rev['route']} eligible={rev['eligible']} failed={rev['failed_gates']}", js, rev["eligible"])
    if str(pol.get("tier") or "").lower() == "airgap" or not rev["eligible"]:
        return _emit({"ok": False, "status": "NOT VERIFIED", "route_eval": rev, "blocked": str(pol.get("tier") or "").lower() == "airgap"}, f"factory blocked/ineligible: {rev['failed_gates']}", js, False)
    try:
        orch, kw = PatchFactoryOrchestrator(root), {"base_commit": str(spec.get("base_commit") or "HEAD"), "verify_cmd": spec.get("verify_cmd"), "max_repair_rounds": spec.get("max_repair_rounds")}
        res = orch.run_batch(str(spec.get("batch_id") or "batch"), spec["subtasks"], **kw) if spec.get("subtasks") else orch.run_task(str(spec.get("task_id") or "task"), str(spec.get("prompt") or ""), **kw)
    except Exception as exc:
        return _emit({"ok": False, "status": "NOT VERIFIED", "error": str(exc)}, f"factory failed: {exc}", js, False)
    return _emit(res, f"status={res.get('status')}", js, res.get("status") == "VERIFIED")

def cmd_land(args: argparse.Namespace) -> int:
    root, js = _cli_root(args)
    try:
        res = land_verified_refs(root, list(getattr(args, "task_ids", None) or ()), verify_cmd=getattr(args, "verify_cmd", None), dry_run=bool(getattr(args, "dry_run", False)))
    except ValueError as exc:
        return _emit({"ok": False, "status": "NOT VERIFIED", "error": str(exc)}, f"land failed: {exc}", js, False)
    return _emit(res, f"Landed {len(res.get('landed_refs', []))} verified ref(s)." if res.get("ok") else f"land failed: {res.get('error')}", js, bool(res.get("ok")))
