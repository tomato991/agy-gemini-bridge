#!/usr/bin/env python3
"""Fail-closed GitHub MCP data-plane eligibility, wakeup prompt, and writeback pull."""
from __future__ import annotations

import re, subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union
from urllib.parse import urlparse
from _bridge_util import _validate_task_id as _util_vtid, git_ceiling_env, non_interactive_subprocess_env, safe_git_argv
from sanitizer import is_excluded_rel_path

GITHUB_MCP_ENDPOINT = "https://api.githubcopilot.com/mcp/"
GITHUB_MCP_TOOLS: Tuple[str, ...] = ("get_file_contents", "search_code", "list_commits", "create_branch", "push_files", "create_pull_request")
VALID_WRITEBACK_MODES, PROTECTED_BRANCHES, WRITEBACK_BRANCH_PREFIX, REMOTE_PRIORITY = ("dom", "github"), frozenset({"main", "master"}), "agy-bridge/", ("fork", "origin")
_SCP_GITHUB_RE = re.compile(r"^[^@/\s]+@github\.com:(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+?)(?:\.git)?/?$", re.IGNORECASE)
_SLUG_RE = re.compile(r"^(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+)$")

class GitHubMCPError(RuntimeError):
    """Fail-closed exception for Phase 3 GitHub MCP data-plane operations."""

_is_excluded = lambda rel_path: bool(is_excluded_rel_path(rel_path)[0])

def _norm_rel(path_value: str) -> str:
    c = path_value.replace("\\", "/").strip()
    while c.startswith("./"):
        c = c[2:]
    return c.rstrip("/")

def _run_git(args: Sequence[str], cwd: Union[str, Path], *, check: bool = True, use_ceiling: bool = False) -> subprocess.CompletedProcess:
    argv = ["git", *args] if (args and args[0] == "fetch") else safe_git_argv(args)
    env = git_ceiling_env(cwd, non_interactive_subprocess_env()) if use_ceiling else non_interactive_subprocess_env()
    proc = subprocess.run(argv, cwd=str(cwd), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    if check and proc.returncode != 0:
        raise GitHubMCPError(f"git {' '.join(args)} failed in {cwd}: {(proc.stderr or proc.stdout).strip() or f'exit code {proc.returncode}'}")
    return proc

def _validate_task_id(task_id: str) -> str:
    try:
        return _util_vtid(task_id)
    except ValueError as exc:
        raise GitHubMCPError(str(exc)) from exc

make_writeback_branch = lambda task_id: f"{WRITEBACK_BRANCH_PREFIX}{_validate_task_id(task_id)}"

def assert_safe_writeback_branch(branch: str) -> str:
    raw = (branch or "").strip()
    norm = raw[len("refs/heads/") :] if raw.startswith("refs/heads/") else raw
    if not norm or norm.lower() in PROTECTED_BRANCHES or not norm.startswith(WRITEBACK_BRANCH_PREFIX):
        raise GitHubMCPError(f"Invalid or protected writeback branch {norm!r}; must start with '{WRITEBACK_BRANCH_PREFIX}' and never target main/master.")
    return norm

def parse_github_remote_url(url: str) -> Dict[str, Any]:
    """Parse SSH/HTTPS GitHub remote URL into owner, repo, slug, and is_github flag."""
    raw, parsed = (url or "").strip(), urlparse((url or "").strip())
    if (scp := _SCP_GITHUB_RE.match(raw)) and scp.group("repo") and scp.group("repo") != ".git":
        return {"owner": scp.group("owner"), "repo": scp.group("repo"), "slug": f"{scp.group('owner')}/{scp.group('repo')}", "is_github": True}
    if raw and parsed.scheme.lower() in ("https", "http", "ssh", "git") and (parsed.hostname or "").lower() == "github.com":
        parts = [s for s in parsed.path.strip("/").split("/") if s]
        if len(parts) == 2 and (owner := parts[0]) and (repo := parts[1][:-4] if parts[1].endswith(".git") else parts[1]) and _SLUG_RE.match(f"{owner}/{repo}"):
            return {"owner": owner, "repo": repo, "slug": f"{owner}/{repo}", "is_github": True}
    return {"owner": None, "repo": None, "slug": None, "is_github": False}

def _norm_sync_repo(sync_repo: Optional[str]) -> Optional[str]:
    if not sync_repo or not sync_repo.strip():
        return None
    if (parsed := parse_github_remote_url(raw := sync_repo.strip()))["is_github"] and parsed["slug"]:
        return parsed["slug"]
    if (m := _SLUG_RE.match(raw)) and (repo := m.group("repo")[:-4] if m.group("repo").endswith(".git") else m.group("repo")):
        return f"{m.group('owner')}/{repo}"
    raise GitHubMCPError(f"Invalid sync_repo {sync_repo!r}.")

def _check_rel_paths(paths: Sequence[str], err_prefix: str) -> List[str]:
    out = []
    for rel in paths:
        if not (norm := _norm_rel(rel)) or norm.startswith("/") or ".." in norm.split("/"):
            raise GitHubMCPError(f"{err_prefix} {rel!r}.")
        out.append(norm)
    return out

def inspect_github_repo(project_dir: Union[str, Path], remote_name: Optional[str] = None) -> Dict[str, Any]:
    """Inspect local Git checkout for remote slug, branch, HEAD SHA, dirty files, and unpushed count."""
    if not (target_dir := Path(project_dir).resolve()).exists():
        raise GitHubMCPError(f"Project directory does not exist: {target_dir}")
    if (top := _run_git(["rev-parse", "--show-toplevel"], target_dir, check=False)).returncode != 0:
        raise GitHubMCPError(f"{target_dir} is not inside a Git repository.")
    repo_root = Path(top.stdout.strip()).resolve()
    go, gopt = (lambda a, **kw: _run_git(a, repo_root, use_ceiling=True, **kw)), (lambda a: _run_git(a, repo_root, check=False, use_ceiling=True))
    remotes = [ln.strip() for ln in go(["remote"]).stdout.splitlines() if ln.strip()]
    if remote_name is not None and remote_name not in remotes:
        raise GitHubMCPError(f"Git remote '{remote_name}' not found in {repo_root}.")
    sel = remote_name if remote_name is not None else next((p for p in REMOTE_PRIORITY if p in remotes), remotes[0] if remotes else None)
    r_url = go(["remote", "get-url", sel]).stdout.strip() if sel else ""
    parsed = parse_github_remote_url(r_url)
    bp, ap = gopt(["symbolic-ref", "--short", "-q", "HEAD"]), gopt(["rev-parse", "--abbrev-ref", "HEAD"])
    branch = bp.stdout.strip() if (bp.returncode == 0 and bp.stdout.strip()) else (ap.stdout.strip() if ap.returncode == 0 else "HEAD")
    head_sha = hp.stdout.strip() if (hp := gopt(["rev-parse", "--verify", "--quiet", "HEAD"])).returncode == 0 else None
    upstream = up.stdout.strip() if (up := gopt(["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"])).returncode == 0 else None
    toks, dirty, seen, idx = (go(["status", "--porcelain=v1", "-uall", "-z"]).stdout or "").split("\0"), [], set(), 0
    while idx < len(toks):
        ent, idx = toks[idx], idx + 1
        if len(ent) >= 4:
            is_rc = "R" in ent[:2] or "C" in ent[:2]
            for c in (ent[3:], toks[idx] if is_rc and idx < len(toks) else ""):
                if c and (p := _norm_rel(c)) and p not in seen:
                    seen.add(p)
                    dirty.append(p)
            idx += 1 if is_rc and idx < len(toks) else 0
    specs = ([f"{upstream}..HEAD"] if upstream else []) + ([f"refs/remotes/{sel}/{branch}..HEAD"] if sel and branch != "HEAD" and gopt(["rev-parse", "--verify", "--quiet", f"refs/remotes/{sel}/{branch}"]).returncode == 0 else [])
    unpushed = next((int(p.stdout.strip()) for sp in specs if (p := gopt(["rev-list", "--count", sp])).returncode == 0 and p.stdout.strip().isdigit()), int(p.stdout.strip()) if head_sha and (p := gopt(["rev-list", "--count", "HEAD", "--not", "--remotes"])).returncode == 0 and p.stdout.strip().isdigit() else 0) if head_sha else 0
    return {"repo_root": str(repo_root), "remote_name": sel, "remote_url": r_url, "owner": parsed["owner"], "repo": parsed["repo"], "slug": parsed["slug"], "is_github": parsed["is_github"], "branch": branch, "head_sha": head_sha, "upstream": upstream, "is_dirty": bool(dirty), "dirty_files": dirty, "unpushed_commits": unpushed, "excluded_dirty_files": [r for r in dirty if _is_excluded(r)]}

def verify_github_mcp_eligibility(repo_info: Dict[str, Any], *, sync_repo: Optional[str] = None, allow_dirty: bool = False, writeback_mode: str = "dom", target_files: Sequence[str] = (), target_branch: Optional[str] = None, repo_root: Optional[Union[str, Path]] = None) -> Dict[str, Any]:
    """Enforce airgap/anti-exfiltration policy, cleanliness, and writeback branch safety before GitHub MCP use."""
    if writeback_mode not in VALID_WRITEBACK_MODES:
        raise GitHubMCPError(f"Unsupported writeback_mode {writeback_mode!r}.")
    from patch_factory import is_remote_blocked_for_github_sync, load_repo_policy
    pol = load_repo_policy(repo_root or repo_info.get("repo_root"))
    if str(pol.get("tier") or "").lower() == "airgap" or not pol.get("github_sync_allowed", True):
        raise GitHubMCPError(f"Policy tier='airgap' or .agy-bridge-policy.toml blocked GitHub MCP: {pol.get('github_sync_block_reason') or 'airgap'}")
    norm_sync = _norm_sync_repo(sync_repo)
    for label, cand in [("remote", str(repo_info.get("remote_url") or "").strip()), *((("sync_repo", str(sync_repo)),) if sync_repo else ()), *((("sync_repo", f"https://github.com/{norm_sync}.git"),) if norm_sync and pol.get("allowed_github_remotes") else ())]:
        if cand and (blk := is_remote_blocked_for_github_sync(cand, pol))[0]:
            raise GitHubMCPError(f"Anti-exfiltration policy blocked {label}: {blk[1]}")
    if not bool(repo_info.get("is_github")) and not norm_sync:
        raise GitHubMCPError("Remote is not GitHub and no sync_repo was provided.")
    if ex_d := set(repo_info.get("excluded_dirty_files") or ()) | {n for r in (repo_info.get("dirty_files") or ()) if (n := _norm_rel(r)) and _is_excluded(n)}:
        raise GitHubMCPError(f"Excluded sensitive files are modified: {', '.join(sorted(ex_d))}.")
    if ex_t := [n for n in _check_rel_paths(target_files, "Invalid target file path") if _is_excluded(n)]:
        raise GitHubMCPError(f"Requested target_files match excluded path rules: {', '.join(sorted(set(ex_t)))}.")
    unpushed = int(repo_info.get("unpushed_commits") or 0)
    if not norm_sync and not allow_dirty and (bool(repo_info.get("is_dirty")) or unpushed > 0):
        raise GitHubMCPError(f"Repository is out of sync with GitHub ({len(repo_info.get('dirty_files') or ())} dirty, {unpushed} unpushed).")
    if not norm_sync and not repo_info.get("head_sha"):
        raise GitHubMCPError("Repository has no HEAD commit to pin for GitHub MCP reads.")
    wb_raw = target_branch or repo_info.get("writeback_branch")
    checked_wb = assert_safe_writeback_branch(str(wb_raw)) if (writeback_mode == "github" and wb_raw is not None) else None
    return {"eligible": True, "target_slug": norm_sync or repo_info.get("slug"), "using_sync_repo": bool(norm_sync), "branch": repo_info.get("branch"), "head_sha": repo_info.get("head_sha"), "writeback_mode": writeback_mode, "writeback_branch": checked_wb, "protected_branches": tuple(sorted(PROTECTED_BRANCHES)), "policy_tier": pol.get("tier")}

def build_github_mcp_prompt(*, task_id: str, instructions: str, repo_info: Dict[str, Any], files: Sequence[str] = (), writeback_mode: str = "dom", sync_repo: Optional[str] = None, outbox_rel: Optional[str] = None) -> str:
    """Build wakeup prompt pinning exact GitHub repo/ref and writeback/DOM contract."""
    tid = _validate_task_id(task_id)
    if writeback_mode not in VALID_WRITEBACK_MODES:
        raise GitHubMCPError(f"Unsupported writeback_mode {writeback_mode!r}.")
    if not (slug := (norm_sync := _norm_sync_repo(sync_repo)) or repo_info.get("slug")):
        raise GitHubMCPError("Missing GitHub owner/repo slug or sync_repo.")
    norm_files = _check_rel_paths(files, "Invalid file path for prompt:")
    if ex := [n for n in norm_files if _is_excluded(n)]:
        raise GitHubMCPError(f"Refusing to reference excluded path {ex[0]!r} in GitHub MCP prompt.")
    branch, sha, outbox = repo_info.get("branch") or "UNKNOWN", repo_info.get("head_sha") or "UNKNOWN", _norm_rel(outbox_rel or f"02_OUTBOX/{tid}.result.md")
    lines = ["## GitHub MCP Data Plane Wakeup", f"- MCP Server: `github` ({GITHUB_MCP_ENDPOINT})", f"- Required MCP Tools: `{', '.join(GITHUB_MCP_TOOLS)}`", f"- Repository: `{slug}`" + (" (sanitized sync_repo)" if norm_sync else ""), f"- Pinned Ref: branch `{branch}` @ `{sha}`", f"- Writeback Mode: `{writeback_mode}`", "", 'Attach `github` MCP and read state via `get_commit` (`detail="full_patch"`), `search_code`, `list_commits`, and `get_file_contents`.']
    if norm_files:
        lines.extend(["", "### Target Files", *(f"- `{p}`" for p in norm_files)])
    if writeback_mode == "github":
        iso, base_b = assert_safe_writeback_branch(make_writeback_branch(tid)), branch if branch not in ("HEAD", "UNKNOWN") else "main"
        wb_lines = [f"- Isolated Writeback Branch: `{iso}` (from `{sha}` / `{base_b}`).", "- NEVER commit or push directly to `main` or `master`.", f"- Push edits and result to `{outbox}` on `{iso}` via `push_files`, then open Draft PR into `{base_b}`.", f"- Begin final response with `# Result: {tid}` including `{iso}`, Draft PR URL, `{outbox}`, and changed files."]
    else:
        wb_lines = ["- Read-only mode (`dom`): do NOT call `create_branch`, `push_files`, or `create_pull_request`.", f"- Begin your response with `# Result: {tid}` for export to `{outbox}`."]
    return "\n".join([*lines, "", "### Writeback & Output Contract", *wb_lines, "- Cite exact repository file paths and symbol names; mark missing info as `UNKNOWN`.", "", "## Task Instructions", instructions.strip()]) + "\n"

def pull_github_writeback(project_dir: Union[str, Path], task_id: str, *, remote_name: Optional[str] = None, fetch: bool = True, checkout: bool = False, worktree_dir: Optional[Union[str, Path]] = None) -> Dict[str, Any]:
    """Fetch remote `agy-bridge/<task_id>` branch, audit diff/excluded files, and optionally checkout or create worktree."""
    tid, wb, info = _validate_task_id(task_id), assert_safe_writeback_branch(make_writeback_branch(task_id)), inspect_github_repo(project_dir, remote_name=remote_name)
    root, rem = Path(info["repo_root"]), info["remote_name"]
    if not info["is_github"] or not rem:
        raise GitHubMCPError(f"Cannot pull GitHub writeback in {root}: no GitHub remote configured.")
    go, rref = (lambda a, **kw: _run_git(a, root, use_ceiling=True, **kw)), f"refs/remotes/{rem}/{wb}"
    if fetch and (fp := go(["fetch", rem, f"refs/heads/{wb}:{rref}"], check=False)).returncode != 0:
        raise GitHubMCPError(f"Failed to fetch '{wb}' from '{rem}': {(fp.stderr or fp.stdout).strip()}")
    if (wbp := go(["rev-parse", "--verify", "--quiet", rref], check=False)).returncode != 0 or not wbp.stdout.strip():
        raise GitHubMCPError(f"Remote writeback ref '{rref}' not found.")
    wb_sha, base_sha = wbp.stdout.strip(), info["head_sha"]
    diff_base = mb.stdout.strip() if (mb := go(["merge-base", "HEAD", rref], check=False)).returncode == 0 else (base_sha or rref)
    toks, changed, idx = (go(["diff", "--name-status", "-z", diff_base, rref]).stdout or "").split("\0"), [], 0
    while idx < len(toks) and toks[idx]:
        st, idx = toks[idx], idx + 1
        if st[0] in ("R", "C") and idx + 1 < len(toks):
            changed.append({"status": st, "old_path": _norm_rel(toks[idx]), "path": _norm_rel(toks[idx + 1])})
            idx += 2
        elif st[0] not in ("R", "C") and idx < len(toks):
            changed.append({"status": st, "path": _norm_rel(toks[idx])})
            idx += 1
        else:
            break
    fc = ins = dels = nidx = 0
    ntoks = (go(["diff", "--numstat", "-z", diff_base, rref]).stdout or "").split("\0")
    while nidx < len(ntoks):
        parts = ntoks[nidx].split("\t", 2) if ntoks[nidx] else []
        nidx += 1 + (2 if len(parts) >= 3 and parts[2] == "" else 0)
        if len(parts) >= 3:
            fc, ins, dels = fc + 1, ins + (int(parts[0]) if parts[0].isdigit() else 0), dels + (int(parts[1]) if parts[1].isdigit() else 0)
    paths, diff_stat = [e["path"] for e in changed], go(["diff", "--stat", diff_base, rref]).stdout.strip()
    commits = [ln.strip() for ln in go(["log", "--oneline", f"{diff_base}..{rref}"], check=False).stdout.splitlines() if ln.strip()]
    ob = go(["show", f"{rref}:{(outbox := f'02_OUTBOX/{tid}.result.md')}"], check=False)
    checked_out, resolved_wt = False, None
    if worktree_dir is not None:
        if (wt := Path(worktree_dir).resolve()) == root:
            raise GitHubMCPError(f"worktree_dir ({wt}) must be separate from repo_root ({root}).")
        if (wt / ".git").exists():
            if _run_git(["status", "--porcelain=v1", "-uall"], wt, use_ceiling=True).stdout.strip():
                raise GitHubMCPError(f"Cannot update isolated worktree '{wt}' with uncommitted changes.")
            _run_git(["checkout", "-B", wb, rref], wt, use_ceiling=True)
        else:
            if wt.exists() and any(wt.iterdir()):
                raise GitHubMCPError(f"Target worktree_dir '{wt}' already exists and is not empty.")
            wt.parent.mkdir(parents=True, exist_ok=True)
            go(["worktree", "add", "-B", wb, str(wt), rref])
        checked_out, resolved_wt = True, str(wt)
    elif checkout:
        if info["is_dirty"]:
            raise GitHubMCPError(f"Cannot checkout '{wb}' while working tree has uncommitted changes.")
        go(["checkout", "-B", wb, rref])
        checked_out = True
    elif info["branch"] != wb:
        go(["branch", "-f", wb, rref])
    return {"task_id": tid, "remote_name": rem, "slug": info["slug"], "base_branch": info["branch"], "base_sha": base_sha, "writeback_branch": wb, "writeback_sha": wb_sha, "merge_base": diff_base, "checked_out": checked_out, "worktree_dir": resolved_wt, "merged_into_base": False, "changed_files": changed, "changed_paths": paths, "excluded_changed_files": [p for p in paths if _is_excluded(p)], "diff_stat": diff_stat, "stats": {"files_changed": fc, "insertions": ins, "deletions": dels}, "commits": commits, "outbox_rel": outbox, "outbox_content": ob.stdout if ob.returncode == 0 else None}
