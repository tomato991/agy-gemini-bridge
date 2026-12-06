#!/usr/bin/env python3
"""Clean repository snapshot sanitizer and secret redactor for AGY <-> Gemini Bridge."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

HARD_EXCLUDED_DIRS = frozenset({
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    "build",
    "dist",
})

HARD_EXCLUDED_FILE_GLOBS = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*adc*.json",
    "*rclone.conf*",
    "*token*",
    "*.gguf",
    "*.safetensors",
    "*.pt",
    "*.bin",
)

BINARY_EXTENSIONS = frozenset({
    ".a",
    ".avi",
    ".bmp",
    ".bz2",
    ".ckpt",
    ".class",
    ".dat",
    ".db",
    ".dll",
    ".dmg",
    ".dylib",
    ".eot",
    ".exe",
    ".flac",
    ".gif",
    ".gz",
    ".ico",
    ".iso",
    ".jar",
    ".jpeg",
    ".jpg",
    ".mkv",
    ".mov",
    ".mp3",
    ".mp4",
    ".o",
    ".obj",
    ".onnx",
    ".otf",
    ".pdf",
    ".png",
    ".pth",
    ".pyc",
    ".pyo",
    ".rar",
    ".so",
    ".sqlite",
    ".sqlite3",
    ".tar",
    ".tgz",
    ".ttf",
    ".wav",
    ".webm",
    ".webp",
    ".whl",
    ".woff",
    ".woff2",
    ".xz",
    ".zip",
    ".7z",
})

_REDACTION_RULES: Tuple[Tuple[re.Pattern, str], ...] = (
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (
        re.compile(
            r"(?i)(authorization\s*[:=]\s*['\"]?bearer\s+)[A-Za-z0-9._~+/=-]{8,}"
        ),
        r"\1[REDACTED_BEARER_TOKEN]",
    ),
    (
        re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{12,}"),
        r"\1[REDACTED_BEARER_TOKEN]",
    ),
    (
        re.compile(r"\bAIza[0-9A-Za-z\-_]{20,}\b"),
        "[REDACTED_GOOGLE_API_KEY]",
    ),
    (
        re.compile(r"\b1//[0-9A-Za-z\-_]{20,}\b"),
        "<REDACTED_GOOGLE_REFRESH_TOKEN>",
    ),
    (
        re.compile(r"\bya29\.[0-9A-Za-z\-_]{15,}\b"),
        "[REDACTED_OAUTH_ACCESS_TOKEN]",
    ),
    (
        re.compile(r"\bGOCSPX-[0-9A-Za-z\-_]{12,}\b"),
        "[REDACTED_OAUTH_CLIENT_SECRET]",
    ),
    (
        re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
        "[REDACTED_GITHUB_TOKEN]",
    ),
    (
        re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
        "[REDACTED_GITHUB_PAT]",
    ),
    (
        re.compile(r"\bsk-[A-Za-z0-9\-_]{16,}\b"),
        "[REDACTED_API_KEY]",
    ),
    (
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
        "[REDACTED_AWS_ACCESS_KEY]",
    ),
    (
        re.compile(r"\bhf_[A-Za-z0-9]{20,}\b"),
        "[REDACTED_HF_TOKEN]",
    ),
    (
        re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}\b"),
        "[REDACTED_SLACK_TOKEN]",
    ),
    (
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{8,}\b"),
        "[REDACTED_JWT]",
    ),
    (
        re.compile(
            r'(?i)(?<![A-Za-z0-9_])("?[A-Za-z0-9_]{0,128}(?:refresh_token|access_token|id_token|client_secret|api_key|apikey|secret_key|private_key|auth_token|aws_secret_access_key|password|passwd)"?\s*:\s*")([^"\n]{6,})(")'
        ),
        r"\1[REDACTED]\3",
    ),
    (
        re.compile(
            r"(?i)(?<![A-Za-z0-9_])([A-Za-z0-9_]{0,128}(?:refresh_token|access_token|id_token|client_secret|api_key|apikey|secret_key|private_key|auth_token|aws_secret_access_key|password|passwd)\s*[:=]\s*['\"]?)([^\s'\"\n#,;]{6,})(['\"]?)"
        ),
        r"\1[REDACTED]\3",
    ),
)

_SAFE_VALUE_SKIP = frozenset({
    "none",
    "null",
    "true",
    "false",
    "undefined",
    "optional",
    "string",
    "str",
    "bytes",
    "secret",
    "token",
})


def _is_within_dir(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def is_excluded_rel_path(rel_path: str) -> Tuple[bool, str]:
    """Return (excluded, reason) for a repository-relative path."""
    norm = rel_path.replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    if not norm:
        return True, "empty_path"

    parts = [p for p in norm.split("/") if p]
    for part in parts[:-1]:
        if part in HARD_EXCLUDED_DIRS:
            return True, f"excluded_dir:{part}"

    name = parts[-1]
    if name in HARD_EXCLUDED_DIRS:
        return True, f"excluded_dir:{name}"

    lower_name = name.lower()
    for pattern in HARD_EXCLUDED_FILE_GLOBS:
        if fnmatch.fnmatch(lower_name, pattern.lower()):
            return True, f"excluded_pattern:{pattern}"

    ext = Path(lower_name).suffix
    if ext in BINARY_EXTENSIONS:
        return True, f"binary_extension:{ext}"

    return False, ""


def is_binary_bytes(raw: bytes) -> bool:
    """Detect binary content via NUL bytes or UTF-8 decode failure."""
    if not raw:
        return False
    sample = raw[:8192]
    if b"\x00" in sample:
        return True
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        return True
    return False


_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_DIAGNOSTIC_LINE_RE = re.compile(
    r"(?:"
    r"\b(?:FAILED|ERROR|FATAL|PANIC)\b"
    r"|\bpanic:"
    r"|Traceback\s*\(most\s+recent\s+call\s+last\):"
    r"|\b[A-Za-z0-9_]*(?:Error|Exception)\b:"
    r"|\b(?:AssertionError|RuntimeError|TypeError|ValueError|AttributeError|KeyError|ImportError|ModuleNotFoundError|SyntaxError|OSError)\b"
    r"|\berror\[E\d+\]:"
    r"|\berror\s+TS\d+:"
    r"|(?:[A-Za-z0-9_./-]+)\.(?:py|rs|ts|tsx|js|jsx|go|c|cc|cpp|h|hpp|java):\d+(?::\d+)?:"
    r")"
)
_BOILERPLATE_LINE_RE = re.compile(
    r"^\s*(?:"
    r"(?:Compiling|Downloading|Fetching|Installing|Building|Collecting|Using\s+cached|Locking|Updating|Resolving|Checking|Fresh)\b.*"
    r"|.*\bPASSED\b.*"
    r"|[.\s]{3,}"
    r")$"
)


def _is_structured_json_or_jsonl(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    if stripped[0] in ("{", "["):
        try:
            json.loads(stripped)
            return True
        except (ValueError, TypeError):
            pass
    non_empty = [ln.strip() for ln in text.splitlines() if ln.strip()][:20]
    if len(non_empty) >= 2 and all(ln[0] in ("{", "[") for ln in non_empty):
        try:
            for ln in non_empty:
                json.loads(ln)
            return True
        except (ValueError, TypeError):
            return False
    return False


def _fit_utf8_bytes(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    marker = "\n... [truncated to byte budget] ..."
    keep = max(0, max_bytes - len(marker.encode("utf-8")))
    return encoded[:keep].decode("utf-8", errors="ignore").rstrip() + marker[:max_bytes]


def _select_edge_indices(lines: Sequence[str], indices: Iterable[int], budget: int) -> Tuple[List[int], int]:
    selected, used, dups, prev = [], 0, 0, None
    for i in indices:
        norm = lines[i].strip()
        if prev is not None and norm == prev and norm:
            dups += 1
            continue
        b = len(lines[i].encode("utf-8")) + 1
        if (selected and used + b > budget) or b > budget:
            break
        selected.append(i)
        used += b
        prev = norm
    return selected, dups


def compact_tool_stdout(text: str, *, is_diff: bool = False, max_bytes: int = 8192) -> str:
    """Compact oversized non-diff/non-JSON CLI stdout deterministically with 100% diagnostic retention."""
    if is_diff or not text or max_bytes <= 0 or len(text.encode("utf-8")) <= max_bytes:
        return text
    if text.lstrip().startswith(("diff --git ", "--- ", "@@ ")) or _is_structured_json_or_jsonl(text):
        return text

    clean_text = _ANSI_ESCAPE_RE.sub("", text)
    lines = [ln.rsplit("\r", 1)[-1] for ln in clean_text.splitlines()]
    if len(lines) <= 2:
        joined = "\n".join(lines) + ("\n" if text.endswith("\n") else "")
        return _fit_utf8_bytes(joined, max_bytes)

    budget = max(256, int(max_bytes))
    head_budget = max(48, int(budget * 0.15))
    tail_budget = max(48, int(budget * 0.15))
    diag_budget = max(64, budget - head_budget - tail_budget - 160)

    diag_core = [i for i, ln in enumerate(lines) if _DIAGNOSTIC_LINE_RE.search(ln)]
    diag_core_set = set(diag_core)
    diag_window_set = set()
    for i in diag_core:
        for j in range(max(0, i - 1), min(len(lines), i + 4)):
            diag_window_set.add(j)

    head_candidates = [
        i for i in range(len(lines))
        if i in diag_window_set or not _BOILERPLATE_LINE_RE.match(lines[i])
    ]
    head_idx, _ = _select_edge_indices(lines, head_candidates, head_budget)
    head_end = (head_idx[-1] + 1) if head_idx else 0

    tail_candidates = [
        i for i in range(len(lines) - 1, head_end - 1, -1)
        if i in diag_window_set or not _BOILERPLATE_LINE_RE.match(lines[i])
    ]
    tail_rev, _ = _select_edge_indices(lines, tail_candidates, tail_budget)
    tail_idx = list(reversed(tail_rev))
    tail_start = tail_idx[0] if tail_idx else len(lines)
    edge_set = set(head_idx) | set(tail_idx)

    diag_idx: List[int] = []
    seen_diag: set[str] = set()
    used_diag = 0
    # Pass 1: prioritize primary diagnostic lines; Pass 2: fill i-1..i+3 context lines
    diag_ctx = [j for j in sorted(diag_window_set) if j not in diag_core_set]
    for i in diag_core + diag_ctx:
        if i in edge_set:
            norm_edge = lines[i].strip()
            if norm_edge:
                seen_diag.add(norm_edge)
            continue
        if i < head_end or i >= tail_start:
            continue
        ln = lines[i]
        norm = ln.strip()
        if norm and norm in seen_diag:
            continue
        if norm:
            seen_diag.add(norm)
        b = len(ln.encode("utf-8")) + 1
        gap_cost = 40 if (not diag_idx or abs(i - diag_idx[-1]) > 1) else 0
        if used_diag + b + gap_cost <= diag_budget:
            diag_idx.append(i)
            used_diag += b + gap_cost

    kept = sorted(edge_set | set(diag_idx))
    if not kept:
        return _fit_utf8_bytes("\n".join(lines) + ("\n" if text.endswith("\n") else ""), max_bytes)

    out_lines: List[str] = []
    prev_i = -1
    for idx in kept:
        gap = idx - prev_i - 1
        if gap > 0:
            out_lines.append(f"... [compacted {gap} lines] ...")
        out_lines.append(lines[idx])
        prev_i = idx
    tail_gap = len(lines) - 1 - prev_i
    if tail_gap > 0:
        out_lines.append(f"... [compacted {tail_gap} lines] ...")

    result = "\n".join(out_lines) + ("\n" if text.endswith("\n") else "")
    return result if len(result.encode("utf-8")) <= max_bytes else _fit_utf8_bytes(result, max_bytes)


def redact_text(text: str) -> Tuple[str, int]:
    """Redact accidental bearer tokens, API keys, refresh_tokens, and private keys."""
    if not text:
        return text, 0

    total = 0
    current = text
    kv_start_idx = len(_REDACTION_RULES) - 2
    for idx, (pattern, replacement) in enumerate(_REDACTION_RULES):
        if idx >= kv_start_idx:
            def _kv_replace(match: re.Match) -> str:
                nonlocal total
                prefix = match.group(1)
                val = match.group(2)
                suffix = match.group(3)
                if val.startswith(("[REDACTED", "<REDACTED")) or val.lower() in _SAFE_VALUE_SKIP:
                    return match.group(0)
                total += 1
                return f"{prefix}[REDACTED]{suffix}"

            current = pattern.sub(_kv_replace, current)
        else:
            current, n = pattern.subn(replacement, current)
            total += n
    return current, total


def parse_file_specs(file_args: Optional[Sequence[str]]) -> List[str]:
    """Normalize --files arguments supporting CSV strings and repeated flags."""
    specs: List[str] = []
    if not file_args:
        return specs
    for item in file_args:
        for part in str(item).split(","):
            cleaned = part.strip()
            if cleaned:
                specs.append(cleaned)
    return specs


def collect_git_diff(project_dir: Path, max_bytes: int = 131072) -> Tuple[str, int, str]:
    """Capture sanitized git status + diff without reading .git/ objects directly.

    Returns (sanitized_patch_text, redaction_count, status_note).
    """
    env = os.environ.copy()
    try:
        check = subprocess.run(
            ["git", "-C", str(project_dir), "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            timeout=10,
            env=env,
        )
        if check.returncode != 0 or check.stdout.strip().lower() != "true":
            return "", 0, "not_a_git_repo"
    except (OSError, subprocess.SubprocessError) as exc:
        return "", 0, f"git_unavailable:{exc}"

    sections: List[str] = []
    cmds = (
        ("STATUS", ["git", "-C", str(project_dir), "status", "--short"]),
        ("UNSTAGED DIFF", ["git", "-C", str(project_dir), "diff", "--no-color"]),
        ("STAGED DIFF", ["git", "-C", str(project_dir), "diff", "--cached", "--no-color"]),
    )
    for label, cmd in cmds:
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                env=env,
            )
            out = proc.stdout.strip()
            if out:
                sections.append(f"=== {label} ===\n{out}")
        except (OSError, subprocess.SubprocessError):
            continue

    if not sections:
        return "", 0, "clean_working_tree"

    raw_patch = "\n\n".join(sections) + "\n"
    redacted, count = redact_text(raw_patch)
    encoded = redacted.encode("utf-8")
    if len(encoded) > max_bytes:
        truncated = encoded[:max_bytes].decode("utf-8", errors="ignore")
        redacted = (
            truncated
            + f"\n\n[DIFF TRUNCATED AT {max_bytes} BYTES OUT OF {len(encoded)} BYTES]\n"
        )
    return redacted, count, "ok"


@dataclass
class SnapshotResult:
    repo_name: str
    snapshot_dir: Optional[Path]
    snapshot_md_path: Optional[Path]
    diff_path: Optional[Path]
    meta_path: Optional[Path]
    included_files: List[str] = field(default_factory=list)
    excluded_files: List[Dict[str, str]] = field(default_factory=list)
    omitted_budget_files: List[str] = field(default_factory=list)
    redaction_count: int = 0
    snapshot_bytes: int = 0
    diff_bytes: int = 0
    snapshot_text: str = ""
    diff_text: str = ""


def _discover_candidate_files(
    project_dir: Path,
    explicit_files: Sequence[str],
    excluded_records: List[Dict[str, str]],
    exclude_roots: Optional[Sequence[Path]] = None,
) -> List[Path]:
    """Return sorted repository files subject to hard exclusions."""
    resolved_exclude_roots = [p.resolve() for p in (exclude_roots or ())]

    def _is_under_excluded_root(path: Path) -> bool:
        for eroot in resolved_exclude_roots:
            if path == eroot or _is_within_dir(path, eroot):
                return True
        return False

    candidates: List[Path] = []
    if explicit_files:
        seen = set()
        for spec in explicit_files:
            raw_path = Path(spec)
            resolved = raw_path.resolve() if raw_path.is_absolute() else (project_dir / raw_path).resolve()
            if not _is_within_dir(resolved, project_dir):
                excluded_records.append({"path": spec, "reason": "outside_project_root"})
                continue
            rel = resolved.relative_to(project_dir).as_posix()
            if _is_under_excluded_root(resolved):
                excluded_records.append({"path": rel, "reason": "excluded_bridge_dir"})
                continue
            excluded, reason = is_excluded_rel_path(rel)
            if excluded:
                excluded_records.append({"path": rel, "reason": reason})
                continue
            if not resolved.is_file():
                excluded_records.append({"path": rel, "reason": "not_a_regular_file"})
                continue
            if rel not in seen:
                seen.add(rel)
                candidates.append(resolved)
        candidates.sort(key=lambda p: p.relative_to(project_dir).as_posix())
        return candidates

    for root, dirs, files in os.walk(project_dir, followlinks=False):
        root_path = Path(root)
        kept_dirs: List[str] = []
        for d in sorted(dirs):
            if d in HARD_EXCLUDED_DIRS:
                continue
            if _is_under_excluded_root((root_path / d).resolve()):
                continue
            kept_dirs.append(d)
        dirs[:] = kept_dirs
        for fname in sorted(files):
            fpath = root_path / fname
            if fpath.is_symlink():
                rel_sym = fpath.relative_to(project_dir).as_posix()
                excluded_records.append({"path": rel_sym, "reason": "symlink_skipped"})
                continue
            rel = fpath.relative_to(project_dir).as_posix()
            excluded, reason = is_excluded_rel_path(rel)
            if excluded:
                excluded_records.append({"path": rel, "reason": reason})
                continue
            candidates.append(fpath)
    candidates.sort(key=lambda p: p.relative_to(project_dir).as_posix())
    return candidates


from _bridge_util import _atomic_write_text


def build_clean_snapshot(
    project_dir: Path,
    snapshots_root: Path,
    file_specs: Optional[Sequence[str]] = None,
    include_diff: bool = False,
    max_snapshot_kb: int = 512,
    exclude_roots: Optional[Sequence[Path]] = None,
) -> SnapshotResult:
    """Build sanitized snapshot files under 04_SNAPSHOTS/<repo>/."""
    resolved_project = project_dir.resolve()
    if not resolved_project.is_dir():
        raise FileNotFoundError(f"Project directory not found: {resolved_project}")

    repo_name = re.sub(r"[^A-Za-z0-9._-]+", "_", resolved_project.name).strip("_") or "repo"
    snapshot_dir = snapshots_root / repo_name
    snapshot_dir.mkdir(parents=True, exist_ok=True)

    max_bytes = max(4, int(max_snapshot_kb)) * 1024
    excluded_records: List[Dict[str, str]] = []
    explicit_files = parse_file_specs(file_specs)
    auto_excludes: List[Path] = []
    for candidate_excl in (snapshots_root.resolve(), snapshots_root.parent.resolve()):
        if candidate_excl != resolved_project and _is_within_dir(candidate_excl, resolved_project):
            auto_excludes.append(candidate_excl)
    if exclude_roots:
        auto_excludes.extend(exclude_roots)
    candidates = _discover_candidate_files(
        resolved_project,
        explicit_files,
        excluded_records,
        exclude_roots=auto_excludes,
    )

    diff_text = ""
    diff_redactions = 0
    diff_status = "not_requested"
    diff_path: Optional[Path] = None
    if include_diff:
        diff_budget = max(8192, max_bytes // 3)
        diff_text, diff_redactions, diff_status = collect_git_diff(resolved_project, max_bytes=diff_budget)
        if diff_text:
            diff_path = snapshot_dir / "LATEST_DIFF.patch"
            _atomic_write_text(diff_path, diff_text)

    remaining_budget = max(2048, max_bytes - len(diff_text.encode("utf-8")))
    included_files: List[str] = []
    omitted_budget_files: List[str] = []
    total_redactions = diff_redactions

    sections: List[str] = [
        f"# Sanitized Repository Snapshot: {repo_name}",
        "",
        f"- Max Snapshot Budget: {max_snapshot_kb} KB ({max_bytes} bytes)",
        f"- Git Diff Status: {diff_status}",
        "",
    ]
    used_bytes = len("\n".join(sections).encode("utf-8"))

    file_blocks: List[str] = []
    for fpath in candidates:
        rel = fpath.relative_to(resolved_project).as_posix()
        try:
            raw = fpath.read_bytes()
        except OSError as exc:
            excluded_records.append({"path": rel, "reason": f"read_error:{exc}"})
            continue

        if is_binary_bytes(raw):
            excluded_records.append({"path": rel, "reason": "binary_content"})
            continue

        text = raw.decode("utf-8")
        redacted, rcount = redact_text(text)
        total_redactions += rcount

        block = f"## File: `{rel}`\n\n```\n{redacted}\n```\n"
        block_bytes = len(block.encode("utf-8"))

        if used_bytes + block_bytes > remaining_budget:
            avail = remaining_budget - used_bytes - 160
            if avail > 256 and not included_files:
                partial = redacted.encode("utf-8")[:avail].decode("utf-8", errors="ignore")
                block = f"## File: `{rel}` (truncated to snapshot budget)\n\n```\n{partial}\n```\n"
                file_blocks.append(block)
                included_files.append(rel)
                used_bytes += len(block.encode("utf-8"))
            else:
                omitted_budget_files.append(rel)
            continue

        file_blocks.append(block)
        included_files.append(rel)
        used_bytes += block_bytes

    sections.append(f"- Included Files ({len(included_files)}):")
    for rel in included_files:
        sections.append(f"  - `{rel}`")
    if omitted_budget_files:
        sections.append(f"- Omitted Due To Budget ({len(omitted_budget_files)}):")
        for rel in omitted_budget_files[:30]:
            sections.append(f"  - `{rel}`")
    sections.append("")
    sections.extend(file_blocks)

    snapshot_text = "\n".join(sections).rstrip() + "\n"
    snapshot_text, extra_redactions = redact_text(snapshot_text)
    total_redactions += extra_redactions

    snapshot_md_path = snapshot_dir / "SNAPSHOT.md"
    _atomic_write_text(snapshot_md_path, snapshot_text)

    meta = {
        "repo": repo_name,
        "max_snapshot_kb": max_snapshot_kb,
        "included_files": included_files,
        "excluded_files_count": len(excluded_records),
        "excluded_files": excluded_records[:200],
        "omitted_budget_files": omitted_budget_files,
        "redaction_count": total_redactions,
        "snapshot_bytes": len(snapshot_text.encode("utf-8")),
        "diff_bytes": len(diff_text.encode("utf-8")),
        "diff_status": diff_status,
        "snapshot_sha256": hashlib.sha256(snapshot_text.encode("utf-8")).hexdigest(),
    }
    meta_path = snapshot_dir / "SNAPSHOT_META.json"
    _atomic_write_text(meta_path, json.dumps(meta, indent=2, ensure_ascii=False) + "\n")

    return SnapshotResult(
        repo_name=repo_name,
        snapshot_dir=snapshot_dir,
        snapshot_md_path=snapshot_md_path,
        diff_path=diff_path,
        meta_path=meta_path,
        included_files=included_files,
        excluded_files=excluded_records,
        omitted_budget_files=omitted_budget_files,
        redaction_count=total_redactions,
        snapshot_bytes=len(snapshot_text.encode("utf-8")),
        diff_bytes=len(diff_text.encode("utf-8")),
        snapshot_text=snapshot_text,
        diff_text=diff_text,
    )
