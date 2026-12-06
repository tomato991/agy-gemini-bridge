from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Union
from urllib.parse import urlparse

from sanitizer import is_binary_bytes, is_excluded_rel_path, redact_text

GITHUB_MCP_ENDPOINT = "https://api.githubcopilot.com/mcp/"
GITHUB_MCP_TOOLS: Tuple[str, ...] = (
    "get_file_contents",
    "search_code",
    "list_commits",
    "create_branch",
    "push_files",
    "create_pull_request",
)
VALID_WRITEBACK_MODES: Tuple[str, ...] = ("dom", "github")
PROTECTED_BRANCHES = frozenset({"main", "master"})
WRITEBACK_BRANCH_PREFIX = "agy-bridge/"
REMOTE_PRIORITY: Tuple[str, ...] = ("fork", "origin")

_SCP_GITHUB_RE = re.compile(
    r"^[^@/\s]+@github\.com:(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+?)(?:\.git)?/?$",
    re.IGNORECASE,
)
_SLUG_RE = re.compile(r"^(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+)$")
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

class GitHubMCPError(RuntimeError):
    """Fail-closed exception for Phase 3 GitHub MCP data-plane operations."""


def _is_excluded(rel_path: str) -> bool:
    res = is_excluded_rel_path(rel_path)
    return bool(res[0]) if isinstance(res, tuple) else bool(res)

def _run_git(
    args: Sequence[str],
    cwd: Union[str, Path],
    *,
    check: bool = True,
) -> subprocess.CompletedProcess:
    from _bridge_util import non_interactive_subprocess_env

    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=non_interactive_subprocess_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip() or f"exit code {proc.returncode}"
        raise GitHubMCPError(f"git {' '.join(args)} failed in {cwd}: {detail}")
    return proc

def _normalize_rel_path(path_value: str) -> str:
    cleaned = path_value.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.rstrip("/")

def _validate_task_id(task_id: str) -> str:
    value = (task_id or "").strip()
    if (
        not value
        or not _TASK_ID_RE.match(value)
        or value.startswith(("-", "."))
        or ".." in value
        or value.endswith((".", ".lock"))
    ):
        raise GitHubMCPError(
            f"Invalid task_id {task_id!r}. Must match ^[A-Za-z0-9._-]{{1,64}}$ without '..', '/', leading '-', or '.lock'."
        )
    return value

def make_writeback_branch(task_id: str) -> str:
    return f"{WRITEBACK_BRANCH_PREFIX}{_validate_task_id(task_id)}"

def _strip_heads_prefix(branch: str) -> str:
    name = (branch or "").strip()
    if name.startswith("refs/heads/"):
        return name[len("refs/heads/") :]
    return name

def assert_safe_writeback_branch(branch: str) -> str:
    normalized = _strip_heads_prefix(branch)
    if not normalized:
        raise GitHubMCPError(
            "Writeback branch cannot be empty. Use an isolated branch named 'agy-bridge/<task_id>'."
        )
    if normalized.lower() in PROTECTED_BRANCHES:
        raise GitHubMCPError(
            f"Direct push to protected branch '{normalized}' is forbidden. "
            "Use an isolated 'agy-bridge/<task_id>' branch and open a Draft PR instead."
        )
    if not normalized.startswith(WRITEBACK_BRANCH_PREFIX):
        raise GitHubMCPError(
            f"Unsafe writeback branch '{normalized}'. "
            f"GitHub writeback branches must start with '{WRITEBACK_BRANCH_PREFIX}'."
        )
    return normalized

def parse_github_remote_url(url: str) -> Dict[str, Any]:
    raw = (url or "").strip()
    if not raw:
        return {"owner": None, "repo": None, "slug": None, "is_github": False}

    scp_match = _SCP_GITHUB_RE.match(raw)
    if scp_match:
        owner = scp_match.group("owner")
        repo = scp_match.group("repo")
        if repo and repo != ".git":
            return {
                "owner": owner,
                "repo": repo,
                "slug": f"{owner}/{repo}",
                "is_github": True,
            }

    parsed = urlparse(raw)
    if parsed.scheme.lower() in ("https", "http", "ssh", "git") and (parsed.hostname or "").lower() == "github.com":
        parts = [seg for seg in parsed.path.strip("/").split("/") if seg]
        if len(parts) == 2:
            owner, repo = parts[0], parts[1]
            if repo.endswith(".git"):
                repo = repo[:-4]
            if owner and repo and _SLUG_RE.match(f"{owner}/{repo}"):
                return {
                    "owner": owner,
                    "repo": repo,
                    "slug": f"{owner}/{repo}",
                    "is_github": True,
                }

    return {"owner": None, "repo": None, "slug": None, "is_github": False}

def _normalize_sync_repo(sync_repo: Optional[str]) -> Optional[str]:
    if sync_repo is None:
        return None
    raw = sync_repo.strip()
    if not raw:
        return None
    parsed = parse_github_remote_url(raw)
    if parsed["is_github"] and parsed["slug"]:
        return parsed["slug"]
    slug_match = _SLUG_RE.match(raw)
    if slug_match:
        owner = slug_match.group("owner")
        repo = slug_match.group("repo")
        if repo.endswith(".git"):
            repo = repo[:-4]
        if repo:
            return f"{owner}/{repo}"
    raise GitHubMCPError(
        f"Invalid sync_repo {sync_repo!r}. Provide a GitHub 'owner/repo' slug or GitHub remote URL."
    )

def _select_remote(repo_root: Path, remote_name: Optional[str]) -> Tuple[Optional[str], str]:
    remotes_proc = _run_git(["remote"], repo_root)
    remotes = [line.strip() for line in remotes_proc.stdout.splitlines() if line.strip()]
    if remote_name is not None:
        if remote_name not in remotes:
            available = ", ".join(remotes) if remotes else "none"
            raise GitHubMCPError(
                f"Git remote '{remote_name}' not found in {repo_root} (configured: {available})."
            )
        selected = remote_name
    else:
        selected = None
        for preferred in REMOTE_PRIORITY:
            if preferred in remotes:
                selected = preferred
                break
        if selected is None and remotes:
            selected = remotes[0]

    if selected is None:
        return None, ""
    url_proc = _run_git(["remote", "get-url", selected], repo_root)
    return selected, url_proc.stdout.strip()

def _parse_porcelain_z(raw_output: str) -> List[str]:
    if not raw_output:
        return []
    tokens = raw_output.split("\0")
    files: List[str] = []
    seen = set()
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if not entry or len(entry) < 4:
            continue
        xy = entry[:2]
        path_a = _normalize_rel_path(entry[3:])
        if path_a and path_a not in seen:
            seen.add(path_a)
            files.append(path_a)
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            if idx < len(tokens):
                path_b = _normalize_rel_path(tokens[idx])
                idx += 1
                if path_b and path_b not in seen:
                    seen.add(path_b)
                    files.append(path_b)
    return files

def _count_unpushed_commits(
    repo_root: Path,
    *,
    head_sha: Optional[str],
    upstream: Optional[str],
    remote_name: Optional[str],
    branch: str,
) -> int:
    if not head_sha:
        return 0
    if upstream:
        proc = _run_git(["rev-list", "--count", f"{upstream}..HEAD"], repo_root, check=False)
        if proc.returncode == 0 and proc.stdout.strip().isdigit():
            return int(proc.stdout.strip())
    if remote_name and branch and branch != "HEAD":
        remote_ref = f"refs/remotes/{remote_name}/{branch}"
        verify = _run_git(["rev-parse", "--verify", "--quiet", remote_ref], repo_root, check=False)
        if verify.returncode == 0:
            proc = _run_git(["rev-list", "--count", f"{remote_ref}..HEAD"], repo_root, check=False)
            if proc.returncode == 0 and proc.stdout.strip().isdigit():
                return int(proc.stdout.strip())
    fallback = _run_git(["rev-list", "--count", "HEAD", "--not", "--remotes"], repo_root, check=False)
    if fallback.returncode == 0 and fallback.stdout.strip().isdigit():
        return int(fallback.stdout.strip())
    return 0

def inspect_github_repo(
    project_dir: Union[str, Path],
    remote_name: Optional[str] = None,
) -> Dict[str, Any]:
    target_dir = Path(project_dir).resolve()
    if not target_dir.exists():
        raise GitHubMCPError(f"Project directory does not exist: {target_dir}")

    top_proc = _run_git(["rev-parse", "--show-toplevel"], target_dir, check=False)
    if top_proc.returncode != 0:
        raise GitHubMCPError(
            f"{target_dir} is not inside a Git repository. Initialize Git or pass a valid repo path."
        )
    repo_root = Path(top_proc.stdout.strip()).resolve()

    selected_remote, remote_url = _select_remote(repo_root, remote_name)
    parsed = parse_github_remote_url(remote_url)

    branch_proc = _run_git(["symbolic-ref", "--short", "-q", "HEAD"], repo_root, check=False)
    if branch_proc.returncode == 0 and branch_proc.stdout.strip():
        branch = branch_proc.stdout.strip()
    else:
        abbrev_proc = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], repo_root, check=False)
        branch = abbrev_proc.stdout.strip() if abbrev_proc.returncode == 0 else "HEAD"

    head_proc = _run_git(["rev-parse", "--verify", "--quiet", "HEAD"], repo_root, check=False)
    head_sha = head_proc.stdout.strip() if head_proc.returncode == 0 else None

    upstream_proc = _run_git(
        ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
        repo_root,
        check=False,
    )
    upstream = upstream_proc.stdout.strip() if upstream_proc.returncode == 0 else None

    status_proc = _run_git(["status", "--porcelain=v1", "-uall", "-z"], repo_root)
    dirty_files = _parse_porcelain_z(status_proc.stdout)
    excluded_dirty_files = [rel for rel in dirty_files if _is_excluded(rel)]

    unpushed_commits = _count_unpushed_commits(
        repo_root,
        head_sha=head_sha,
        upstream=upstream,
        remote_name=selected_remote,
        branch=branch,
    )

    return {
        "repo_root": str(repo_root),
        "remote_name": selected_remote,
        "remote_url": remote_url,
        "owner": parsed["owner"],
        "repo": parsed["repo"],
        "slug": parsed["slug"],
        "is_github": parsed["is_github"],
        "branch": branch,
        "head_sha": head_sha,
        "upstream": upstream,
        "is_dirty": bool(dirty_files),
        "dirty_files": dirty_files,
        "unpushed_commits": unpushed_commits,
        "excluded_dirty_files": excluded_dirty_files,
    }

def verify_github_mcp_eligibility(
    repo_info: Dict[str, Any],
    *,
    sync_repo: Optional[str] = None,
    allow_dirty: bool = False,
    writeback_mode: str = "dom",
    target_files: Sequence[str] = (),
    target_branch: Optional[str] = None,
    repo_root: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    if writeback_mode not in VALID_WRITEBACK_MODES:
        raise GitHubMCPError(
            f"Unsupported writeback_mode {writeback_mode!r}. "
            f"Choose one of: {', '.join(VALID_WRITEBACK_MODES)}."
        )

    from patch_factory import is_remote_blocked_for_github_sync, load_repo_policy

    effective_root = repo_root or repo_info.get("repo_root")
    policy = load_repo_policy(effective_root)
    if str(policy.get("tier") or "").lower() == "airgap":
        raise GitHubMCPError(
            "Repository policy tier='airgap' forbids GitHub MCP and outbound GitHub sync."
        )
    if not policy.get("github_sync_allowed", True):
        reason = policy.get("github_sync_block_reason") or "Blocked by .agy-bridge-policy.toml."
        raise GitHubMCPError(f"Anti-exfiltration policy blocked GitHub MCP: {reason}")

    raw_remote_url = str(repo_info.get("remote_url") or "").strip()
    if raw_remote_url:
        blocked, reason = is_remote_blocked_for_github_sync(raw_remote_url, policy)
        if blocked:
            raise GitHubMCPError(f"Anti-exfiltration policy blocked remote: {reason}")

    if sync_repo:
        blocked_sync, sync_reason = is_remote_blocked_for_github_sync(str(sync_repo), policy)
        if blocked_sync:
            raise GitHubMCPError(f"Anti-exfiltration policy blocked sync_repo: {sync_reason}")

    normalized_sync = _normalize_sync_repo(sync_repo)
    if normalized_sync and policy.get("allowed_github_remotes"):
        sync_url = f"https://github.com/{normalized_sync}.git"
        blocked_slug, slug_reason = is_remote_blocked_for_github_sync(sync_url, policy)
        if blocked_slug:
            raise GitHubMCPError(f"Anti-exfiltration policy blocked sync_repo: {slug_reason}")

    is_github = bool(repo_info.get("is_github"))
    if not is_github and not normalized_sync:
        remote_url = repo_info.get("remote_url") or "none"
        raise GitHubMCPError(
            f"Repository remote ({remote_url}) is not a GitHub repository and no sync_repo was provided. "
            "Add a GitHub remote ('fork' or 'origin') or specify a sanitized sync_repo."
        )

    excluded_dirty = set(repo_info.get("excluded_dirty_files") or ())
    for rel in repo_info.get("dirty_files") or ():
        norm = _normalize_rel_path(rel)
        if norm and _is_excluded(norm):
            excluded_dirty.add(norm)
    if excluded_dirty:
        listed = ", ".join(sorted(excluded_dirty))
        raise GitHubMCPError(
            f"Excluded sensitive files are modified or untracked in the working tree: {listed}. "
            "Remove, stash, or ignore them before enabling GitHub MCP access."
        )

    excluded_targets: List[str] = []
    for rel in target_files:
        norm = _normalize_rel_path(rel)
        if not norm or norm.startswith("/") or ".." in norm.split("/"):
            raise GitHubMCPError(
                f"Invalid target file path {rel!r}. Paths must be repository-relative without '..'."
            )
        if _is_excluded(norm):
            excluded_targets.append(norm)
    if excluded_targets:
        listed = ", ".join(sorted(set(excluded_targets)))
        raise GitHubMCPError(
            f"Requested target_files match excluded path rules: {listed}. "
            "Remove excluded files from target_files before dispatching to GitHub MCP."
        )

    is_dirty = bool(repo_info.get("is_dirty"))
    unpushed = int(repo_info.get("unpushed_commits") or 0)
    if not normalized_sync and not allow_dirty and (is_dirty or unpushed > 0):
        reasons: List[str] = []
        if is_dirty:
            reasons.append(f"{len(repo_info.get('dirty_files') or ())} dirty file(s)")
        if unpushed > 0:
            reasons.append(f"{unpushed} unpushed commit(s)")
        raise GitHubMCPError(
            f"Repository is out of sync with GitHub ({', '.join(reasons)}). "
            "Commit and push your branch, pass allow_dirty=True, or push a sanitized sync_repo."
        )

    if not normalized_sync and not repo_info.get("head_sha"):
        raise GitHubMCPError(
            "Repository has no HEAD commit to pin for GitHub MCP reads. "
            "Create and push an initial commit or use a sanitized sync_repo."
        )

    checked_writeback_branch: Optional[str] = None
    if writeback_mode == "github":
        explicit_branch = target_branch or repo_info.get("writeback_branch")
        if explicit_branch is not None:
            checked_writeback_branch = assert_safe_writeback_branch(str(explicit_branch))

    effective_slug = normalized_sync or repo_info.get("slug")
    return {
        "eligible": True,
        "target_slug": effective_slug,
        "using_sync_repo": bool(normalized_sync),
        "branch": repo_info.get("branch"),
        "head_sha": repo_info.get("head_sha"),
        "writeback_mode": writeback_mode,
        "writeback_branch": checked_writeback_branch,
        "protected_branches": tuple(sorted(PROTECTED_BRANCHES)),
        "policy_tier": policy.get("tier"),
    }

def build_github_mcp_prompt(
    *,
    task_id: str,
    instructions: str,
    repo_info: Dict[str, Any],
    files: Sequence[str] = (),
    writeback_mode: str = "dom",
    sync_repo: Optional[str] = None,
    outbox_rel: Optional[str] = None,
) -> str:
    clean_task_id = _validate_task_id(task_id)
    if writeback_mode not in VALID_WRITEBACK_MODES:
        raise GitHubMCPError(
            f"Unsupported writeback_mode {writeback_mode!r}. "
            f"Choose one of: {', '.join(VALID_WRITEBACK_MODES)}."
        )

    normalized_sync = _normalize_sync_repo(sync_repo)
    slug = normalized_sync or repo_info.get("slug")
    if not slug:
        raise GitHubMCPError(
            "Cannot build GitHub MCP prompt without a GitHub owner/repo slug or sync_repo."
        )

    normalized_files: List[str] = []
    for raw_path in files:
        norm = _normalize_rel_path(raw_path)
        if not norm or norm.startswith("/") or ".." in norm.split("/"):
            raise GitHubMCPError(f"Invalid file path for prompt: {raw_path!r}.")
        if _is_excluded(norm):
            raise GitHubMCPError(
                f"Refusing to reference excluded path {norm!r} in GitHub MCP prompt."
            )
        normalized_files.append(norm)

    branch = repo_info.get("branch") or "UNKNOWN"
    head_sha = repo_info.get("head_sha") or "UNKNOWN"
    resolved_outbox = _normalize_rel_path(outbox_rel or f"02_OUTBOX/{clean_task_id}.result.md")
    tools_csv = ", ".join(GITHUB_MCP_TOOLS)

    lines: List[str] = [
        "## GitHub MCP Data Plane Wakeup",
        f"- MCP Server: `github` ({GITHUB_MCP_ENDPOINT})",
        f"- Required MCP Tools: `{tools_csv}`",
        f"- Repository: `{slug}`" + (" (sanitized sync_repo)" if normalized_sync else ""),
        f"- Pinned Ref: branch `{branch}` @ `{head_sha}`",
        f"- Writeback Mode: `{writeback_mode}`",
        "",
        "Attach the `github` MCP server and read repository state directly via `get_commit` (`detail=\"full_patch\"`), `search_code`, `list_commits`, and `get_file_contents` pinned to the exact ref above.",
        "Note: on Gemini Custom MCP adapters where `get_file_contents` drops embedded resource payloads, prefer `get_commit` with `detail=\"full_patch\"` or `search_code` to inspect exact code content.",
    ]

    if normalized_files:
        lines.append("")
        lines.append("### Target Files")
        for path_item in normalized_files:
            lines.append(f"- `{path_item}`")

    lines.append("")
    lines.append("### Writeback & Output Contract")
    if writeback_mode == "github":
        iso_branch = assert_safe_writeback_branch(make_writeback_branch(clean_task_id))
        base_branch = branch if branch not in ("HEAD", "UNKNOWN") else "main"
        lines.extend(
            [
                f"- Isolated Writeback Branch: `{iso_branch}` (create via `create_branch` from `{head_sha}` / `{base_branch}`).",
                "- NEVER commit or push directly to `main` or `master`.",
                f"- Push code edits and the full result artifact to `{resolved_outbox}` on `{iso_branch}` using `push_files`.",
                f"- Open a Draft Pull Request (`draft: true`) via `create_pull_request` from `{iso_branch}` into `{base_branch}`.",
                f"- In your final response, still begin with `# Result: {clean_task_id}` and include a concise summary with branch `{iso_branch}`, Draft PR URL, `{resolved_outbox}`, and changed file list.",
            ]
        )
    else:
        lines.extend(
            [
                "- Read-only mode (`dom`): do NOT call `create_branch`, `push_files`, or `create_pull_request`.",
                f"- Begin your response with `# Result: {clean_task_id}` for export to `{resolved_outbox}`.",
            ]
        )

    lines.extend(
        [
            "- Cite exact repository file paths and symbol names; mark missing info as `UNKNOWN`.",
            "",
            "## Task Instructions",
            instructions.strip(),
        ]
    )
    return "\n".join(lines) + "\n"

def _apply_redact(text: str) -> Tuple[str, bool]:
    result = redact_text(text)
    if isinstance(result, tuple):
        redacted_text = str(result[0])
    else:
        redacted_text = str(result)
    return redacted_text, redacted_text != text

def _collect_source_files(repo_root: Path, explicit_files: Sequence[str]) -> List[str]:
    if explicit_files:
        collected: List[str] = []
        seen = set()
        for item in explicit_files:
            norm = _normalize_rel_path(item)
            if not norm or norm.startswith("/") or ".." in norm.split("/"):
                raise GitHubMCPError(f"Invalid sync source path: {item!r}")
            if norm not in seen:
                seen.add(norm)
                collected.append(norm)
        return sorted(collected)

    ls_proc = _run_git(
        ["ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        repo_root,
        check=False,
    )
    if ls_proc.returncode == 0:
        return sorted(
            {
                _normalize_rel_path(entry)
                for entry in ls_proc.stdout.split("\0")
                if entry and _normalize_rel_path(entry)
            }
        )

    walked: List[str] = []
    for root, dirs, filenames in os.walk(repo_root):
        dirs[:] = [d for d in dirs if d != ".git"]
        for fname in filenames:
            rel = _normalize_rel_path(str((Path(root) / fname).relative_to(repo_root)))
            walked.append(rel)
    return sorted(walked)

def _clear_working_tree(sync_root: Path) -> None:
    for child in sync_root.iterdir():
        if child.name == ".git":
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()

def prepare_sync_repo_push(
    project_dir: Union[str, Path],
    sync_dir: Union[str, Path],
    *,
    sync_remote: Optional[str] = None,
    branch: Optional[str] = None,
    task_id: Optional[str] = None,
    files: Sequence[str] = (),
    push: bool = False,
    max_file_bytes: int = 512 * 1024,
) -> Dict[str, Any]:
    source_root = Path(project_dir).resolve()
    if not source_root.exists():
        raise GitHubMCPError(f"Source project directory does not exist: {source_root}")

    target_branch_raw = branch or (make_writeback_branch(task_id) if task_id else f"{WRITEBACK_BRANCH_PREFIX}sync")
    target_branch = assert_safe_writeback_branch(target_branch_raw)

    sync_root = Path(sync_dir).resolve()
    if sync_root == source_root or source_root in sync_root.parents:
        raise GitHubMCPError(
            f"sync_dir ({sync_root}) must be outside project_dir ({source_root}) to prevent recursion."
        )
    sync_root.mkdir(parents=True, exist_ok=True)

    if not (sync_root / ".git").exists():
        _run_git(["init"], sync_root)

    remote_url = ""
    if sync_remote:
        parsed_remote = parse_github_remote_url(sync_remote)
        if not parsed_remote["is_github"]:
            raise GitHubMCPError(
                f"sync_remote ({sync_remote!r}) must be a valid GitHub SSH or HTTPS URL."
            )
        remote_url = sync_remote.strip()
        existing = _run_git(["remote"], sync_root).stdout.splitlines()
        if "origin" in existing:
            _run_git(["remote", "set-url", "origin", remote_url], sync_root)
        else:
            _run_git(["remote", "add", "origin", remote_url], sync_root)
    else:
        url_proc = _run_git(["remote", "get-url", "origin"], sync_root, check=False)
        if url_proc.returncode == 0:
            remote_url = url_proc.stdout.strip()

    parsed_sync = parse_github_remote_url(remote_url)
    if push and not parsed_sync["is_github"]:
        raise GitHubMCPError(
            "Cannot push sync_dir without a valid GitHub 'origin' remote. "
            "Pass sync_remote='https://github.com/owner/repo.git' or configure origin."
        )

    _run_git(["checkout", "-B", target_branch], sync_root)
    _clear_working_tree(sync_root)

    source_files = _collect_source_files(source_root, files)
    copied_files: List[str] = []
    redacted_files: List[str] = []
    skipped_excluded: List[str] = []
    skipped_binary: List[str] = []
    skipped_oversized: List[str] = []

    for rel in source_files:
        if _is_excluded(rel):
            skipped_excluded.append(rel)
            continue
        src_path = source_root / rel
        if not src_path.is_file() or src_path.is_symlink():
            continue
        raw_bytes = src_path.read_bytes()
        if len(raw_bytes) > max_file_bytes:
            skipped_oversized.append(rel)
            continue
        if is_binary_bytes(raw_bytes):
            skipped_binary.append(rel)
            continue

        text = raw_bytes.decode("utf-8", errors="replace")
        sanitized_text, was_redacted = _apply_redact(text)
        dest_path = sync_root / rel
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_text(sanitized_text, encoding="utf-8")
        copied_files.append(rel)
        if was_redacted:
            redacted_files.append(rel)

    _run_git(["add", "-A"], sync_root)
    diff_cached = _run_git(["diff", "--cached", "--quiet"], sync_root, check=False)
    committed = False
    if diff_cached.returncode != 0:
        commit_msg = f"agy-bridge: sanitized sync ({task_id or 'snapshot'})"
        _run_git(
            [
                "-c",
                "user.name=agy-gemini-bridge",
                "-c",
                "user.email=agy-bridge@local",
                "commit",
                "-m",
                commit_msg,
            ],
            sync_root,
        )
        committed = True

    head_proc = _run_git(["rev-parse", "--verify", "--quiet", "HEAD"], sync_root, check=False)
    head_sha = head_proc.stdout.strip() if head_proc.returncode == 0 else None

    pushed = False
    if push:
        assert_safe_writeback_branch(target_branch)
        _run_git(["push", "-u", "origin", target_branch], sync_root)
        pushed = True

    return {
        "sync_dir": str(sync_root),
        "branch": target_branch,
        "remote_url": remote_url,
        "slug": parsed_sync["slug"],
        "head_sha": head_sha,
        "committed": committed,
        "pushed": pushed,
        "copied_files": copied_files,
        "redacted_files": redacted_files,
        "skipped_excluded": skipped_excluded,
        "skipped_binary": skipped_binary,
        "skipped_oversized": skipped_oversized,
    }

def _parse_name_status_z(raw_output: str) -> List[Dict[str, str]]:
    if not raw_output:
        return []
    tokens = raw_output.split("\0")
    entries: List[Dict[str, str]] = []
    idx = 0
    while idx < len(tokens):
        status = tokens[idx]
        idx += 1
        if not status:
            continue
        if status[0] in ("R", "C"):
            if idx + 1 >= len(tokens):
                break
            old_path = _normalize_rel_path(tokens[idx])
            new_path = _normalize_rel_path(tokens[idx + 1])
            idx += 2
            entries.append({"status": status, "old_path": old_path, "path": new_path})
        else:
            if idx >= len(tokens):
                break
            path = _normalize_rel_path(tokens[idx])
            idx += 1
            entries.append({"status": status, "path": path})
    return entries

def _parse_numstat_z(raw_output: str) -> Dict[str, int]:
    files_changed = 0
    insertions = 0
    deletions = 0
    if not raw_output:
        return {"files_changed": 0, "insertions": 0, "deletions": 0}
    tokens = raw_output.split("\0")
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if not entry:
            continue
        parts = entry.split("\t", 2)
        if len(parts) < 3:
            continue
        ins_raw, del_raw, path_part = parts
        if path_part == "":
            idx += 2
        files_changed += 1
        if ins_raw.isdigit():
            insertions += int(ins_raw)
        if del_raw.isdigit():
            deletions += int(del_raw)
    return {
        "files_changed": files_changed,
        "insertions": insertions,
        "deletions": deletions,
    }

def pull_github_writeback(
    project_dir: Union[str, Path],
    task_id: str,
    *,
    remote_name: Optional[str] = None,
    fetch: bool = True,
    checkout: bool = False,
    worktree_dir: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    clean_task_id = _validate_task_id(task_id)
    writeback_branch = assert_safe_writeback_branch(make_writeback_branch(clean_task_id))

    repo_info = inspect_github_repo(project_dir, remote_name=remote_name)
    repo_root = Path(repo_info["repo_root"])
    selected_remote = repo_info["remote_name"]
    if not repo_info["is_github"] or not selected_remote:
        raise GitHubMCPError(
            f"Cannot pull GitHub writeback in {repo_root}: no GitHub remote configured."
        )

    remote_ref = f"refs/remotes/{selected_remote}/{writeback_branch}"
    if fetch:
        refspec = f"refs/heads/{writeback_branch}:{remote_ref}"
        fetch_proc = _run_git(["fetch", selected_remote, refspec], repo_root, check=False)
        if fetch_proc.returncode != 0:
            detail = (fetch_proc.stderr or fetch_proc.stdout).strip()
            raise GitHubMCPError(
                f"Failed to fetch writeback branch '{writeback_branch}' from '{selected_remote}': {detail}"
            )

    wb_sha_proc = _run_git(["rev-parse", "--verify", "--quiet", remote_ref], repo_root, check=False)
    if wb_sha_proc.returncode != 0 or not wb_sha_proc.stdout.strip():
        raise GitHubMCPError(
            f"Remote writeback ref '{remote_ref}' not found. Run with fetch=True after the remote branch is pushed."
        )
    writeback_sha = wb_sha_proc.stdout.strip()

    base_ref = "HEAD"
    base_sha = repo_info["head_sha"]
    merge_base_proc = _run_git(["merge-base", base_ref, remote_ref], repo_root, check=False)
    diff_base = merge_base_proc.stdout.strip() if merge_base_proc.returncode == 0 else (base_sha or remote_ref)

    name_status_proc = _run_git(["diff", "--name-status", "-z", diff_base, remote_ref], repo_root)
    changed_files = _parse_name_status_z(name_status_proc.stdout)
    changed_paths = [entry["path"] for entry in changed_files]
    excluded_changed_files = [path for path in changed_paths if _is_excluded(path)]

    numstat_proc = _run_git(["diff", "--numstat", "-z", diff_base, remote_ref], repo_root)
    stats = _parse_numstat_z(numstat_proc.stdout)

    stat_proc = _run_git(["diff", "--stat", diff_base, remote_ref], repo_root)
    diff_stat = stat_proc.stdout.strip()

    log_proc = _run_git(["log", "--oneline", f"{diff_base}..{remote_ref}"], repo_root, check=False)
    commits = [line.strip() for line in log_proc.stdout.splitlines() if line.strip()]

    outbox_rel = f"02_OUTBOX/{clean_task_id}.result.md"
    outbox_proc = _run_git(["show", f"{remote_ref}:{outbox_rel}"], repo_root, check=False)
    outbox_content = outbox_proc.stdout if outbox_proc.returncode == 0 else None

    checked_out = False
    resolved_worktree: Optional[str] = None
    if worktree_dir is not None:
        wt_target = Path(worktree_dir).resolve()
        if wt_target == repo_root:
            raise GitHubMCPError(
                f"worktree_dir ({wt_target}) must be separate from repo_root ({repo_root})."
            )
        if (wt_target / ".git").exists():
            wt_status = _run_git(["status", "--porcelain=v1", "-uall"], wt_target)
            if wt_status.stdout.strip():
                raise GitHubMCPError(
                    f"Cannot update isolated worktree '{wt_target}' with uncommitted changes."
                )
            _run_git(["checkout", "-B", writeback_branch, remote_ref], wt_target)
        else:
            if wt_target.exists() and any(wt_target.iterdir()):
                raise GitHubMCPError(
                    f"Target worktree_dir '{wt_target}' already exists and is not empty."
                )
            wt_target.parent.mkdir(parents=True, exist_ok=True)
            _run_git(["worktree", "add", "-B", writeback_branch, str(wt_target), remote_ref], repo_root)
        checked_out = True
        resolved_worktree = str(wt_target)
    elif checkout:
        if repo_info["is_dirty"]:
            raise GitHubMCPError(
                f"Cannot checkout '{writeback_branch}' while working tree has uncommitted changes. "
                "Commit or stash local changes first."
            )
        _run_git(["checkout", "-B", writeback_branch, remote_ref], repo_root)
        checked_out = True
    elif repo_info["branch"] != writeback_branch:
        _run_git(["branch", "-f", writeback_branch, remote_ref], repo_root)

    return {
        "task_id": clean_task_id,
        "remote_name": selected_remote,
        "slug": repo_info["slug"],
        "base_branch": repo_info["branch"],
        "base_sha": base_sha,
        "writeback_branch": writeback_branch,
        "writeback_sha": writeback_sha,
        "merge_base": diff_base,
        "checked_out": checked_out,
        "worktree_dir": resolved_worktree,
        "merged_into_base": False,
        "changed_files": changed_files,
        "changed_paths": changed_paths,
        "excluded_changed_files": excluded_changed_files,
        "diff_stat": diff_stat,
        "stats": stats,
        "commits": commits,
        "outbox_rel": outbox_rel,
        "outbox_content": outbox_content,
    }
