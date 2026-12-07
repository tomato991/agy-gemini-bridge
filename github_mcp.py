#!/usr/bin/env python3
"""Fail-closed GitHub MCP data-plane eligibility, wakeup prompt, and writeback pull."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union
from urllib.parse import urlparse

from _bridge_util import git_ceiling_env, non_interactive_subprocess_env, safe_git_argv, validate_task_id
from sanitizer import is_excluded_rel_path

GITHUB_MCP_ENDPOINT = "https://api.githubcopilot.com/mcp/"
GITHUB_MCP_TOOLS: Tuple[str, ...] = ("get_file_contents", "search_code", "list_commits", "create_branch", "push_files", "create_pull_request")
VALID_WRITEBACK_MODES: Tuple[str, ...] = ("dom", "github")
PROTECTED_BRANCHES = frozenset({"main", "master"})
WRITEBACK_BRANCH_PREFIX = "agy-bridge/"
REMOTE_PRIORITY: Tuple[str, ...] = ("fork", "origin")

_SCP_GITHUB_RE = re.compile(r"^[^@/\s]+@github\.com:(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+?)(?:\.git)?/?$", re.IGNORECASE)
_SLUG_RE = re.compile(r"^(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+)$")


class GitHubMCPError(RuntimeError):
    """Fail-closed exception for Phase 3 GitHub MCP data-plane operations."""


def _is_excluded(rel_path: str) -> bool:
    res = is_excluded_rel_path(rel_path)
    return bool(res[0]) if isinstance(res, tuple) else bool(res)


def _run_git(args: Sequence[str], cwd: Union[str, Path], *, check: bool = True, use_ceiling: bool = False) -> subprocess.CompletedProcess:
    validated = safe_git_argv(args)
    # Keep `fetch` as $1 for local PATH git shims when tests intercept `git fetch <remote>`.
    argv = ["git", *args] if (args and args[0] == "fetch") else validated
    env = git_ceiling_env(cwd, non_interactive_subprocess_env()) if use_ceiling else non_interactive_subprocess_env()
    proc = subprocess.run(argv, cwd=str(cwd), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    if check and proc.returncode != 0:
        raise GitHubMCPError(f"git {' '.join(args)} failed in {cwd}: {(proc.stderr or proc.stdout).strip() or f'exit code {proc.returncode}'}")
    return proc


def _normalize_rel_path(path_value: str) -> str:
    cleaned = path_value.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.rstrip("/")


def _validate_task_id(task_id: str) -> str:
    value = (task_id or "").strip()
    try:
        validate_task_id(value)
    except ValueError as exc:
        raise GitHubMCPError(str(exc)) from exc
    if len(value) > 64 or value.startswith(("-", ".")) or value.endswith((".", ".lock")):
        raise GitHubMCPError(f"Invalid task_id {task_id!r}. Must match ^[A-Za-z0-9._-]{{1,64}}$ without '..', '/', leading '-', or '.lock'.")
    return value


def make_writeback_branch(task_id: str) -> str:
    """Return isolated writeback branch name `agy-bridge/<task_id>`."""
    return f"{WRITEBACK_BRANCH_PREFIX}{_validate_task_id(task_id)}"


def assert_safe_writeback_branch(branch: str) -> str:
    """Reject empty, protected, or non-isolated GitHub writeback branch names."""
    name = (branch or "").strip()
    normalized = name[len("refs/heads/") :] if name.startswith("refs/heads/") else name
    if not normalized:
        raise GitHubMCPError("Writeback branch cannot be empty. Use an isolated branch named 'agy-bridge/<task_id>'.")
    if normalized.lower() in PROTECTED_BRANCHES:
        raise GitHubMCPError(f"Direct push to protected branch '{normalized}' is forbidden. Use an isolated 'agy-bridge/<task_id>' branch and open a Draft PR instead.")
    if not normalized.startswith(WRITEBACK_BRANCH_PREFIX):
        raise GitHubMCPError(f"Unsafe writeback branch '{normalized}'. GitHub writeback branches must start with '{WRITEBACK_BRANCH_PREFIX}'.")
    return normalized


def parse_github_remote_url(url: str) -> Dict[str, Any]:
    """Parse SSH/HTTPS GitHub remote URL into owner, repo, slug, and is_github flag."""
    raw = (url or "").strip()
    if not raw:
        return {"owner": None, "repo": None, "slug": None, "is_github": False}
    scp = _SCP_GITHUB_RE.match(raw)
    if scp and scp.group("repo") and scp.group("repo") != ".git":
        owner, repo = scp.group("owner"), scp.group("repo")
        return {"owner": owner, "repo": repo, "slug": f"{owner}/{repo}", "is_github": True}
    parsed = urlparse(raw)
    if parsed.scheme.lower() in ("https", "http", "ssh", "git") and (parsed.hostname or "").lower() == "github.com":
        parts = [seg for seg in parsed.path.strip("/").split("/") if seg]
        if len(parts) == 2:
            owner, repo = parts[0], parts[1][:-4] if parts[1].endswith(".git") else parts[1]
            if owner and repo and _SLUG_RE.match(f"{owner}/{repo}"):
                return {"owner": owner, "repo": repo, "slug": f"{owner}/{repo}", "is_github": True}
    return {"owner": None, "repo": None, "slug": None, "is_github": False}


def _normalize_sync_repo(sync_repo: Optional[str]) -> Optional[str]:
    if not sync_repo or not sync_repo.strip():
        return None
    raw = sync_repo.strip()
    parsed = parse_github_remote_url(raw)
    if parsed["is_github"] and parsed["slug"]:
        return parsed["slug"]
    m = _SLUG_RE.match(raw)
    if m:
        owner, repo = m.group("owner"), m.group("repo")[:-4] if m.group("repo").endswith(".git") else m.group("repo")
        if repo:
            return f"{owner}/{repo}"
    raise GitHubMCPError(f"Invalid sync_repo {sync_repo!r}. Provide a GitHub 'owner/repo' slug or GitHub remote URL.")


def _select_remote(repo_root: Path, remote_name: Optional[str]) -> Tuple[Optional[str], str]:
    remotes = [ln.strip() for ln in _run_git(["remote"], repo_root, use_ceiling=True).stdout.splitlines() if ln.strip()]
    if remote_name is not None:
        if remote_name not in remotes:
            raise GitHubMCPError(f"Git remote '{remote_name}' not found in {repo_root} (configured: {', '.join(remotes) or 'none'}).")
        selected = remote_name
    else:
        selected = next((p for p in REMOTE_PRIORITY if p in remotes), remotes[0] if remotes else None)
    return (None, "") if selected is None else (selected, _run_git(["remote", "get-url", selected], repo_root, use_ceiling=True).stdout.strip())


def _parse_porcelain_z(raw_output: str) -> List[str]:
    tokens, files, seen, idx = raw_output.split("\0") if raw_output else [], [], set(), 0
    while idx < len(tokens):
        entry, idx = tokens[idx], idx + 1
        if len(entry) < 4:
            continue
        xy, path_a = entry[:2], _normalize_rel_path(entry[3:])
        if path_a and path_a not in seen:
            seen.add(path_a)
            files.append(path_a)
        if ("R" in xy or "C" in xy) and idx < len(tokens):
            path_b, idx = _normalize_rel_path(tokens[idx]), idx + 1
            if path_b and path_b not in seen:
                seen.add(path_b)
                files.append(path_b)
    return files


def _count_unpushed_commits(repo_root: Path, *, head_sha: Optional[str], upstream: Optional[str], remote_name: Optional[str], branch: str) -> int:
    if not head_sha:
        return 0
    revspecs: List[List[str]] = [["rev-list", "--count", f"{upstream}..HEAD"]] if upstream else []
    if remote_name and branch and branch != "HEAD":
        rref = f"refs/remotes/{remote_name}/{branch}"
        if _run_git(["rev-parse", "--verify", "--quiet", rref], repo_root, check=False, use_ceiling=True).returncode == 0:
            revspecs.append(["rev-list", "--count", f"{rref}..HEAD"])
    revspecs.append(["rev-list", "--count", "HEAD", "--not", "--remotes"])
    for args in revspecs:
        proc = _run_git(args, repo_root, check=False, use_ceiling=True)
        if proc.returncode == 0 and proc.stdout.strip().isdigit():
            return int(proc.stdout.strip())
    return 0


def inspect_github_repo(project_dir: Union[str, Path], remote_name: Optional[str] = None) -> Dict[str, Any]:
    """Inspect local Git checkout for remote slug, branch, HEAD SHA, dirty files, and unpushed count."""
    target_dir = Path(project_dir).resolve()
    if not target_dir.exists():
        raise GitHubMCPError(f"Project directory does not exist: {target_dir}")
    top_proc = _run_git(["rev-parse", "--show-toplevel"], target_dir, check=False)
    if top_proc.returncode != 0:
        raise GitHubMCPError(f"{target_dir} is not inside a Git repository. Initialize Git or pass a valid repo path.")
    repo_root = Path(top_proc.stdout.strip()).resolve()
    selected_remote, remote_url = _select_remote(repo_root, remote_name)
    parsed = parse_github_remote_url(remote_url)
    branch_p = _run_git(["symbolic-ref", "--short", "-q", "HEAD"], repo_root, check=False, use_ceiling=True)
    branch = branch_p.stdout.strip() if (branch_p.returncode == 0 and branch_p.stdout.strip()) else (lambda p: p.stdout.strip() if p.returncode == 0 else "HEAD")(_run_git(["rev-parse", "--abbrev-ref", "HEAD"], repo_root, check=False, use_ceiling=True))
    head_p = _run_git(["rev-parse", "--verify", "--quiet", "HEAD"], repo_root, check=False, use_ceiling=True)
    head_sha = head_p.stdout.strip() if head_p.returncode == 0 else None
    up_p = _run_git(["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], repo_root, check=False, use_ceiling=True)
    upstream = up_p.stdout.strip() if up_p.returncode == 0 else None
    dirty_files = _parse_porcelain_z(_run_git(["status", "--porcelain=v1", "-uall", "-z"], repo_root, use_ceiling=True).stdout)
    return {
        "repo_root": str(repo_root), "remote_name": selected_remote, "remote_url": remote_url,
        "owner": parsed["owner"], "repo": parsed["repo"], "slug": parsed["slug"], "is_github": parsed["is_github"],
        "branch": branch, "head_sha": head_sha, "upstream": upstream, "is_dirty": bool(dirty_files), "dirty_files": dirty_files,
        "unpushed_commits": _count_unpushed_commits(repo_root, head_sha=head_sha, upstream=upstream, remote_name=selected_remote, branch=branch),
        "excluded_dirty_files": [rel for rel in dirty_files if _is_excluded(rel)],
    }


def _check_rel_paths(paths: Sequence[str], *, err_prefix: str) -> List[str]:
    normed: List[str] = []
    for rel in paths:
        norm = _normalize_rel_path(rel)
        if not norm or norm.startswith("/") or ".." in norm.split("/"):
            raise GitHubMCPError(f"{err_prefix} {rel!r}. Paths must be repository-relative without '..'.")
        normed.append(norm)
    return normed


def verify_github_mcp_eligibility(repo_info: Dict[str, Any], *, sync_repo: Optional[str] = None, allow_dirty: bool = False, writeback_mode: str = "dom", target_files: Sequence[str] = (), target_branch: Optional[str] = None, repo_root: Optional[Union[str, Path]] = None) -> Dict[str, Any]:
    """Enforce airgap/anti-exfiltration policy, cleanliness, and writeback branch safety before GitHub MCP use."""
    if writeback_mode not in VALID_WRITEBACK_MODES:
        raise GitHubMCPError(f"Unsupported writeback_mode {writeback_mode!r}. Choose one of: {', '.join(VALID_WRITEBACK_MODES)}.")
    from patch_factory import is_remote_blocked_for_github_sync, load_repo_policy

    policy = load_repo_policy(repo_root or repo_info.get("repo_root"))
    if str(policy.get("tier") or "").lower() == "airgap":
        raise GitHubMCPError("Repository policy tier='airgap' forbids GitHub MCP and outbound GitHub sync.")
    if not policy.get("github_sync_allowed", True):
        raise GitHubMCPError(f"Anti-exfiltration policy blocked GitHub MCP: {policy.get('github_sync_block_reason') or 'Blocked by .agy-bridge-policy.toml.'}")
    normalized_sync = _normalize_sync_repo(sync_repo)
    cands = [("remote", str(repo_info.get("remote_url") or "").strip())]
    if sync_repo:
        cands.append(("sync_repo", str(sync_repo)))
    if normalized_sync and policy.get("allowed_github_remotes"):
        cands.append(("sync_repo", f"https://github.com/{normalized_sync}.git"))
    for label, cand in cands:
        if cand:
            blocked, reason = is_remote_blocked_for_github_sync(cand, policy)
            if blocked:
                raise GitHubMCPError(f"Anti-exfiltration policy blocked {label}: {reason}")
    if not bool(repo_info.get("is_github")) and not normalized_sync:
        raise GitHubMCPError(f"Repository remote ({repo_info.get('remote_url') or 'none'}) is not a GitHub repository and no sync_repo was provided. Add a GitHub remote ('fork' or 'origin') or specify a sanitized sync_repo.")
    excluded_dirty = set(repo_info.get("excluded_dirty_files") or ()) | {n for r in (repo_info.get("dirty_files") or ()) for n in (_normalize_rel_path(r),) if n and _is_excluded(n)}
    if excluded_dirty:
        raise GitHubMCPError(f"Excluded sensitive files are modified or untracked in the working tree: {', '.join(sorted(excluded_dirty))}. Remove, stash, or ignore them before enabling GitHub MCP access.")
    excluded_targets = [n for n in _check_rel_paths(target_files, err_prefix="Invalid target file path") if _is_excluded(n)]
    if excluded_targets:
        raise GitHubMCPError(f"Requested target_files match excluded path rules: {', '.join(sorted(set(excluded_targets)))}. Remove excluded files from target_files before dispatching to GitHub MCP.")
    unpushed = int(repo_info.get("unpushed_commits") or 0)
    if not normalized_sync and not allow_dirty and (bool(repo_info.get("is_dirty")) or unpushed > 0):
        reasons = ([f"{len(repo_info.get('dirty_files') or ())} dirty file(s)"] if repo_info.get("is_dirty") else []) + ([f"{unpushed} unpushed commit(s)"] if unpushed > 0 else [])
        raise GitHubMCPError(f"Repository is out of sync with GitHub ({', '.join(reasons)}). Commit and push your branch, pass allow_dirty=True, or push a sanitized sync_repo.")
    if not normalized_sync and not repo_info.get("head_sha"):
        raise GitHubMCPError("Repository has no HEAD commit to pin for GitHub MCP reads. Create and push an initial commit or use a sanitized sync_repo.")
    checked_wb = assert_safe_writeback_branch(str(target_branch or repo_info.get("writeback_branch"))) if (writeback_mode == "github" and (target_branch or repo_info.get("writeback_branch")) is not None) else None
    return {
        "eligible": True, "target_slug": normalized_sync or repo_info.get("slug"), "using_sync_repo": bool(normalized_sync),
        "branch": repo_info.get("branch"), "head_sha": repo_info.get("head_sha"), "writeback_mode": writeback_mode,
        "writeback_branch": checked_wb, "protected_branches": tuple(sorted(PROTECTED_BRANCHES)), "policy_tier": policy.get("tier"),
    }


def build_github_mcp_prompt(*, task_id: str, instructions: str, repo_info: Dict[str, Any], files: Sequence[str] = (), writeback_mode: str = "dom", sync_repo: Optional[str] = None, outbox_rel: Optional[str] = None) -> str:
    """Build wakeup prompt pinning exact GitHub repo/ref and writeback/DOM contract."""
    clean_task_id = _validate_task_id(task_id)
    if writeback_mode not in VALID_WRITEBACK_MODES:
        raise GitHubMCPError(f"Unsupported writeback_mode {writeback_mode!r}. Choose one of: {', '.join(VALID_WRITEBACK_MODES)}.")
    normalized_sync = _normalize_sync_repo(sync_repo)
    slug = normalized_sync or repo_info.get("slug")
    if not slug:
        raise GitHubMCPError("Cannot build GitHub MCP prompt without a GitHub owner/repo slug or sync_repo.")
    normalized_files = _check_rel_paths(files, err_prefix="Invalid file path for prompt:")
    for norm in normalized_files:
        if _is_excluded(norm):
            raise GitHubMCPError(f"Refusing to reference excluded path {norm!r} in GitHub MCP prompt.")
    branch, head_sha = repo_info.get("branch") or "UNKNOWN", repo_info.get("head_sha") or "UNKNOWN"
    resolved_outbox = _normalize_rel_path(outbox_rel or f"02_OUTBOX/{clean_task_id}.result.md")
    lines = [
        "## GitHub MCP Data Plane Wakeup", f"- MCP Server: `github` ({GITHUB_MCP_ENDPOINT})",
        f"- Required MCP Tools: `{', '.join(GITHUB_MCP_TOOLS)}`", f"- Repository: `{slug}`" + (" (sanitized sync_repo)" if normalized_sync else ""),
        f"- Pinned Ref: branch `{branch}` @ `{head_sha}`", f"- Writeback Mode: `{writeback_mode}`", "",
        'Attach the `github` MCP server and read repository state directly via `get_commit` (`detail="full_patch"`), `search_code`, `list_commits`, and `get_file_contents` pinned to the exact ref above.',
        'Note: on Gemini Custom MCP adapters where `get_file_contents` drops embedded resource payloads, prefer `get_commit` with `detail="full_patch"` or `search_code` to inspect exact code content.',
    ]
    if normalized_files:
        lines.extend(["", "### Target Files", *(f"- `{p}`" for p in normalized_files)])
    lines.extend(["", "### Writeback & Output Contract"])
    if writeback_mode == "github":
        iso_branch = assert_safe_writeback_branch(make_writeback_branch(clean_task_id))
        base_branch = branch if branch not in ("HEAD", "UNKNOWN") else "main"
        lines.extend([
            f"- Isolated Writeback Branch: `{iso_branch}` (create via `create_branch` from `{head_sha}` / `{base_branch}`).",
            "- NEVER commit or push directly to `main` or `master`.",
            f"- Push code edits and the full result artifact to `{resolved_outbox}` on `{iso_branch}` using `push_files`.",
            f"- Open a Draft Pull Request (`draft: true`) via `create_pull_request` from `{iso_branch}` into `{base_branch}`.",
            f"- In your final response, still begin with `# Result: {clean_task_id}` and include a concise summary with branch `{iso_branch}`, Draft PR URL, `{resolved_outbox}`, and changed file list.",
        ])
    else:
        lines.extend(["- Read-only mode (`dom`): do NOT call `create_branch`, `push_files`, or `create_pull_request`.", f"- Begin your response with `# Result: {clean_task_id}` for export to `{resolved_outbox}`."])
    lines.extend(["- Cite exact repository file paths and symbol names; mark missing info as `UNKNOWN`.", "", "## Task Instructions", instructions.strip()])
    return "\n".join(lines) + "\n"


def _parse_name_status_z(raw_output: str) -> List[Dict[str, str]]:
    tokens, entries, idx = raw_output.split("\0") if raw_output else [], [], 0
    while idx < len(tokens):
        status, idx = tokens[idx], idx + 1
        if not status:
            continue
        if status[0] in ("R", "C") and idx + 1 < len(tokens):
            entries.append({"status": status, "old_path": _normalize_rel_path(tokens[idx]), "path": _normalize_rel_path(tokens[idx + 1])})
            idx += 2
        elif status[0] not in ("R", "C") and idx < len(tokens):
            entries.append({"status": status, "path": _normalize_rel_path(tokens[idx])})
            idx += 1
        else:
            break
    return entries


def _parse_numstat_z(raw_output: str) -> Dict[str, int]:
    files_changed = insertions = deletions = idx = 0
    tokens = raw_output.split("\0") if raw_output else []
    while idx < len(tokens):
        entry, idx = tokens[idx], idx + 1
        parts = entry.split("\t", 2) if entry else []
        if len(parts) < 3:
            continue
        if parts[2] == "":
            idx += 2
        files_changed += 1
        insertions += int(parts[0]) if parts[0].isdigit() else 0
        deletions += int(parts[1]) if parts[1].isdigit() else 0
    return {"files_changed": files_changed, "insertions": insertions, "deletions": deletions}


def pull_github_writeback(project_dir: Union[str, Path], task_id: str, *, remote_name: Optional[str] = None, fetch: bool = True, checkout: bool = False, worktree_dir: Optional[Union[str, Path]] = None) -> Dict[str, Any]:
    """Fetch remote `agy-bridge/<task_id>` branch, audit diff/excluded files, and optionally checkout or create worktree."""
    clean_task_id = _validate_task_id(task_id)
    writeback_branch = assert_safe_writeback_branch(make_writeback_branch(clean_task_id))
    repo_info = inspect_github_repo(project_dir, remote_name=remote_name)
    repo_root, selected_remote = Path(repo_info["repo_root"]), repo_info["remote_name"]
    if not repo_info["is_github"] or not selected_remote:
        raise GitHubMCPError(f"Cannot pull GitHub writeback in {repo_root}: no GitHub remote configured.")
    remote_ref = f"refs/remotes/{selected_remote}/{writeback_branch}"
    if fetch:
        fp = _run_git(["fetch", selected_remote, f"refs/heads/{writeback_branch}:{remote_ref}"], repo_root, check=False, use_ceiling=True)
        if fp.returncode != 0:
            raise GitHubMCPError(f"Failed to fetch writeback branch '{writeback_branch}' from '{selected_remote}': {(fp.stderr or fp.stdout).strip()}")
    wb_p = _run_git(["rev-parse", "--verify", "--quiet", remote_ref], repo_root, check=False, use_ceiling=True)
    if wb_p.returncode != 0 or not wb_p.stdout.strip():
        raise GitHubMCPError(f"Remote writeback ref '{remote_ref}' not found. Run with fetch=True after the remote branch is pushed.")
    writeback_sha, base_sha = wb_p.stdout.strip(), repo_info["head_sha"]
    mb_p = _run_git(["merge-base", "HEAD", remote_ref], repo_root, check=False, use_ceiling=True)
    diff_base = mb_p.stdout.strip() if mb_p.returncode == 0 else (base_sha or remote_ref)
    changed_files = _parse_name_status_z(_run_git(["diff", "--name-status", "-z", diff_base, remote_ref], repo_root, use_ceiling=True).stdout)
    changed_paths = [e["path"] for e in changed_files]
    stats = _parse_numstat_z(_run_git(["diff", "--numstat", "-z", diff_base, remote_ref], repo_root, use_ceiling=True).stdout)
    diff_stat = _run_git(["diff", "--stat", diff_base, remote_ref], repo_root, use_ceiling=True).stdout.strip()
    commits = [ln.strip() for ln in _run_git(["log", "--oneline", f"{diff_base}..{remote_ref}"], repo_root, check=False, use_ceiling=True).stdout.splitlines() if ln.strip()]
    outbox_rel = f"02_OUTBOX/{clean_task_id}.result.md"
    ob_p = _run_git(["show", f"{remote_ref}:{outbox_rel}"], repo_root, check=False, use_ceiling=True)
    outbox_content = ob_p.stdout if ob_p.returncode == 0 else None
    checked_out, resolved_worktree = False, None
    if worktree_dir is not None:
        wt_target = Path(worktree_dir).resolve()
        if wt_target == repo_root:
            raise GitHubMCPError(f"worktree_dir ({wt_target}) must be separate from repo_root ({repo_root}).")
        if (wt_target / ".git").exists():
            if _run_git(["status", "--porcelain=v1", "-uall"], wt_target, use_ceiling=True).stdout.strip():
                raise GitHubMCPError(f"Cannot update isolated worktree '{wt_target}' with uncommitted changes.")
            _run_git(["checkout", "-B", writeback_branch, remote_ref], wt_target, use_ceiling=True)
        else:
            if wt_target.exists() and any(wt_target.iterdir()):
                raise GitHubMCPError(f"Target worktree_dir '{wt_target}' already exists and is not empty.")
            wt_target.parent.mkdir(parents=True, exist_ok=True)
            _run_git(["worktree", "add", "-B", writeback_branch, str(wt_target), remote_ref], repo_root, use_ceiling=True)
        checked_out, resolved_worktree = True, str(wt_target)
    elif checkout:
        if repo_info["is_dirty"]:
            raise GitHubMCPError(f"Cannot checkout '{writeback_branch}' while working tree has uncommitted changes. Commit or stash local changes first.")
        _run_git(["checkout", "-B", writeback_branch, remote_ref], repo_root, use_ceiling=True)
        checked_out = True
    elif repo_info["branch"] != writeback_branch:
        _run_git(["branch", "-f", writeback_branch, remote_ref], repo_root, use_ceiling=True)
    return {
        "task_id": clean_task_id, "remote_name": selected_remote, "slug": repo_info["slug"], "base_branch": repo_info["branch"],
        "base_sha": base_sha, "writeback_branch": writeback_branch, "writeback_sha": writeback_sha, "merge_base": diff_base,
        "checked_out": checked_out, "worktree_dir": resolved_worktree, "merged_into_base": False, "changed_files": changed_files,
        "changed_paths": changed_paths, "excluded_changed_files": [p for p in changed_paths if _is_excluded(p)],
        "diff_stat": diff_stat, "stats": stats, "commits": commits, "outbox_rel": outbox_rel, "outbox_content": outbox_content,
    }
