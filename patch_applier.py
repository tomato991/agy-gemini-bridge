#!/usr/bin/env python3
"""Zero-escape anchored patch engine (AGY_PATCH_V1) with 3-tier deterministic apply."""

from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union


class PatchError(RuntimeError):
    """Fail-closed error raised during AGY_PATCH_V1 parsing, validation, or apply."""


class LazyElisionError(PatchError):
    """Raised when REPLACE introduces lazy placeholder elisions absent from SEARCH."""


VALID_OPS = frozenset({"CREATE", "MODIFY", "DELETE"})

_HEADER_RE = re.compile(r"^@@AGY_PATCH_V1(?:\s+base=([^\s]+))?\s*$")
_FOOTER_RE = re.compile(r"^@@END_AGY_PATCH_V1\s*$")
_FILE_RE = re.compile(r"^@@FILE:\s*(.+?)\s+OP=(CREATE|MODIFY|DELETE)\s*$")
_SEARCH_RE = re.compile(r"^<<<<SEARCH(?:\s+symbol=([^\s]+))?\s*$")
_REPLACE_RE = re.compile(r"^====REPLACE\s*$")
_HUNK_END_RE = re.compile(r"^>>>>END\s*$")

_LAZY_ELISION_PATTERNS: Tuple[re.Pattern, ...] = (
    re.compile(r"^\s*#\s*\.\.\.(?:\s+.*)?$"),
    re.compile(
        r"^\s*#\s*(?:existing\s+code|rest\s+of\s+(?:the\s+)?(?:function|file|code|class|method|module))\b",
        re.IGNORECASE,
    ),
    re.compile(r"^\s*//\s*\.\.\.(?:\s+.*)?$"),
    re.compile(
        r"^\s*//\s*(?:existing\s+code|rest\s+of\s+(?:the\s+)?(?:function|file|code|class|method|module))\b",
        re.IGNORECASE,
    ),
    re.compile(r"^\s*/\*\s*\.\.\.(?:\s+.*?)?\s*\*/\s*$"),
    re.compile(
        r"^\s*/\*\s*(?:existing\s+code|rest\s+of\s+(?:the\s+)?(?:function|file|code|class|method|module)).*?\*/\s*$",
        re.IGNORECASE,
    ),
)

_MAX_CONFLICT_EXCERPT_BYTES = 4096


@dataclass(frozen=True)
class PatchHunk:
    """Single anchored SEARCH/REPLACE hunk inside a file patch."""

    search: str
    replace: str
    symbol: Optional[str] = None


@dataclass
class FilePatch:
    """File-level operation and ordered hunks within an AGY_PATCH_V1 envelope."""

    path: str
    op: str
    hunks: List[PatchHunk] = field(default_factory=list)


@dataclass
class PatchEnvelope:
    """Top-level parsed AGY_PATCH_V1 payload."""

    base: str
    files: List[FilePatch] = field(default_factory=list)


def _is_lazy_elision_line(line: str) -> bool:
    return any(pattern.match(line) for pattern in _LAZY_ELISION_PATTERNS)


def _check_lazy_elision(hunk: PatchHunk, rel_path: str) -> None:
    search_counts: Dict[str, int] = {}
    for line in hunk.search.splitlines():
        key = line.strip()
        if _is_lazy_elision_line(line):
            search_counts[key] = search_counts.get(key, 0) + 1

    replace_counts: Dict[str, int] = {}
    for line in hunk.replace.splitlines():
        if _is_lazy_elision_line(line):
            key = line.strip()
            replace_counts[key] = replace_counts.get(key, 0) + 1
            if replace_counts[key] > search_counts.get(key, 0):
                raise LazyElisionError(
                    f"LAZY_ELISION_REJECTED in {rel_path}: placeholder '{key}' is forbidden in REPLACE"
                )


def _extract_envelope_lines(text: str) -> Tuple[str, List[str]]:
    if not isinstance(text, str) or not text.strip():
        raise PatchError("Empty patch input; expected @@AGY_PATCH_V1 envelope.")

    lines = text.splitlines()
    start_idx: Optional[int] = None
    base_ref = "HEAD"
    for idx, raw in enumerate(lines):
        m = _HEADER_RE.match(raw.strip())
        if m:
            start_idx = idx
            if m.group(1):
                base_ref = m.group(1)
            break

    if start_idx is None:
        raise PatchError("Missing @@AGY_PATCH_V1 header.")

    end_idx: Optional[int] = None
    for idx in range(start_idx + 1, len(lines)):
        if _FOOTER_RE.match(lines[idx].strip()):
            end_idx = idx
            break

    if end_idx is None:
        raise PatchError("Missing @@END_AGY_PATCH_V1 footer.")

    return base_ref, lines[start_idx + 1 : end_idx]


def parse_patch_v1(text: str) -> PatchEnvelope:
    """Parse raw text or fenced markdown containing an AGY_PATCH_V1 block."""
    base_ref, body = _extract_envelope_lines(text)
    files: List[FilePatch] = []
    idx = 0
    total = len(body)

    while idx < total:
        line = body[idx]
        if not line.strip():
            idx += 1
            continue

        file_match = _FILE_RE.match(line.strip())
        if not file_match:
            raise PatchError(f"Expected @@FILE directive inside envelope, got: {line!r}")

        rel_path = file_match.group(1).strip()
        op = file_match.group(2).strip()
        if op not in VALID_OPS:
            raise PatchError(f"Unsupported file OP {op!r} for {rel_path!r}.")

        idx += 1
        hunks: List[PatchHunk] = []
        raw_create_lines: List[str] = []

        while idx < total:
            cur = body[idx]
            if _FILE_RE.match(cur.strip()):
                break

            search_match = _SEARCH_RE.match(cur.strip())
            if search_match:
                if raw_create_lines:
                    raise PatchError(f"Mixed raw lines and SEARCH hunks in {rel_path}.")
                symbol = search_match.group(1)
                idx += 1
                search_lines: List[str] = []
                while idx < total and not _REPLACE_RE.match(body[idx].strip()):
                    if _HUNK_END_RE.match(body[idx].strip()) or _FILE_RE.match(body[idx].strip()):
                        raise PatchError(f"Missing ====REPLACE in hunk for {rel_path}.")
                    search_lines.append(body[idx])
                    idx += 1
                if idx >= total or not _REPLACE_RE.match(body[idx].strip()):
                    raise PatchError(f"Unterminated SEARCH block in {rel_path}.")
                idx += 1

                replace_lines: List[str] = []
                while idx < total and not _HUNK_END_RE.match(body[idx].strip()):
                    replace_lines.append(body[idx])
                    idx += 1
                if idx >= total or not _HUNK_END_RE.match(body[idx].strip()):
                    raise PatchError(f"Missing >>>>END in hunk for {rel_path}.")
                idx += 1

                hunk = PatchHunk(
                    search="\n".join(search_lines),
                    replace="\n".join(replace_lines),
                    symbol=symbol,
                )
                _check_lazy_elision(hunk, rel_path)
                hunks.append(hunk)
                continue

            if op == "CREATE":
                raw_create_lines.append(cur)
                idx += 1
                continue

            if not cur.strip():
                idx += 1
                continue

            raise PatchError(f"Unexpected line outside hunk for {rel_path} ({op}): {cur!r}")

        if op == "CREATE":
            if not hunks and raw_create_lines:
                raw_hunk = PatchHunk(search="", replace="\n".join(raw_create_lines))
                _check_lazy_elision(raw_hunk, rel_path)
                hunks.append(raw_hunk)
            elif not hunks:
                hunks.append(PatchHunk(search="", replace=""))
            if len(hunks) != 1 or hunks[0].search.strip():
                raise PatchError(f"OP=CREATE for {rel_path} requires empty SEARCH and single content block.")
        elif op == "MODIFY":
            if not hunks:
                raise PatchError(f"OP=MODIFY for {rel_path} requires at least one SEARCH/REPLACE hunk.")
        elif op == "DELETE":
            if hunks:
                raise PatchError(f"OP=DELETE for {rel_path} must not contain hunks.")

        files.append(FilePatch(path=rel_path, op=op, hunks=hunks))

    if not files:
        raise PatchError("AGY_PATCH_V1 envelope contains no @@FILE entries.")

    return PatchEnvelope(base=base_ref, files=files)


def _resolve_contained_path(worktree_root: Path, rel_path: str) -> Tuple[str, Path]:
    raw = (rel_path or "").strip()
    if not raw or "\\" in raw or raw.startswith("/"):
        raise PatchError(f"PATH_CONTAINMENT_REJECTED: invalid relative path {rel_path!r}")

    norm = raw
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm or norm.endswith("/"):
        raise PatchError(f"PATH_CONTAINMENT_REJECTED: invalid file path {rel_path!r}")

    parts = norm.split("/")
    if any(part in ("", ".", "..", ".git") for part in parts):
        raise PatchError(f"PATH_CONTAINMENT_REJECTED: unsafe path segment in {rel_path!r}")

    root_resolved = worktree_root.resolve()
    probe = root_resolved
    for part in parts:
        probe = probe / part
        if probe.is_symlink():
            raise PatchError(f"PATH_CONTAINMENT_REJECTED: symlink component at {probe}")

    target = (worktree_root / norm).resolve()
    try:
        target.relative_to(root_resolved)
    except ValueError as exc:
        raise PatchError(f"PATH_CONTAINMENT_REJECTED: {rel_path!r} escapes worktree") from exc

    return norm, target


def _find_python_symbol_span(source: str, qualname: str) -> Optional[Tuple[int, int]]:
    """Return 1-based inclusive (start_line, end_line) for qualname, or None."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None

    parts = [p for p in qualname.split(".") if p]
    if not parts:
        return None

    body: Sequence[ast.stmt] = tree.body
    target_node: Optional[ast.AST] = None
    for idx, name in enumerate(parts):
        found: Optional[ast.AST] = None
        for stmt in body:
            if isinstance(stmt, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name == name:
                found = stmt
                break
        if found is None:
            return None
        if idx == len(parts) - 1:
            target_node = found
        elif isinstance(found, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = found.body
        else:
            return None

    if target_node is None:
        return None
    decorators = getattr(target_node, "decorator_list", ()) or ()
    start_line = min([getattr(d, "lineno", target_node.lineno) for d in decorators] + [target_node.lineno])
    end_line = getattr(target_node, "end_lineno", None) or target_node.lineno
    return start_line, end_line


def _line_span_to_char_bounds(text: str, start_line: int, end_line: int) -> Tuple[int, int]:
    lines = text.splitlines(keepends=True)
    if start_line < 1 or end_line < start_line or start_line > len(lines):
        return 0, len(text)
    clamped_end = min(end_line, len(lines))
    start_char = sum(len(lines[i]) for i in range(start_line - 1))
    end_char = sum(len(lines[i]) for i in range(clamped_end))
    return start_char, end_char


def _replace_exact_substring(text: str, search: str, replace: str, start: int = 0, end: Optional[int] = None) -> Optional[str]:
    hi = len(text) if end is None else end
    segment = text[start:hi]
    count = segment.count(search)
    if count != 1:
        return None
    rel_idx = segment.index(search)
    abs_idx = start + rel_idx
    abs_end = abs_idx + len(search)
    # SAFETY: consume trailing newline on empty replacement so full-line deletion leaves no blank gap.
    if replace == "" and abs_end < len(text) and text[abs_end] == "\n":
        if abs_idx == 0 or text[abs_idx - 1] == "\n":
            abs_end += 1
    return text[:abs_idx] + replace + text[abs_end:]


def _normalize_line_ws(line: str) -> str:
    return re.sub(r"[ \t]+", " ", line.strip())


def _replace_ws_normalized(
    text: str,
    search: str,
    replace: str,
    *,
    line_start: int = 1,
    line_end: Optional[int] = None,
) -> Optional[str]:
    file_lines = text.splitlines(keepends=True)
    if not file_lines:
        return None
    lo = max(0, line_start - 1)
    hi = len(file_lines) if line_end is None else min(len(file_lines), line_end)

    search_lines = search.splitlines()
    if not search_lines:
        return None
    norm_search = [_normalize_line_ws(ln) for ln in search_lines]
    window_len = len(norm_search)
    if hi - lo < window_len:
        return None

    matches: List[int] = []
    for i in range(lo, hi - window_len + 1):
        window_norm = [_normalize_line_ws(file_lines[i + k]) for k in range(window_len)]
        if window_norm == norm_search:
            matches.append(i)

    if len(matches) != 1:
        return None

    m_idx = matches[0]
    had_trailing_nl = file_lines[m_idx + window_len - 1].endswith("\n")
    if replace == "":
        replacement_block = ""
    else:
        replacement_block = replace + ("\n" if had_trailing_nl and not replace.endswith("\n") else "")

    return "".join(file_lines[:m_idx]) + replacement_block + "".join(file_lines[m_idx + window_len :])


def _run_git(args: Sequence[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _apply_hunk_tier1_or_tier2(
    text: str,
    hunk: PatchHunk,
    *,
    is_python: bool,
) -> Optional[Tuple[str, str]]:
    if not hunk.search:
        return None

    if hunk.symbol:
        if not is_python:
            return None
        span = _find_python_symbol_span(text, hunk.symbol)
        if span is None:
            return None
        line_start, line_end = span
        char_start, char_end = _line_span_to_char_bounds(text, line_start, line_end)
        exact_scoped = _replace_exact_substring(text, hunk.search, hunk.replace, start=char_start, end=char_end)
        if exact_scoped is not None:
            # SAFETY: report tier1 only if globally unique and inside symbol span; otherwise tier2 disambiguated it.
            tier = "tier1" if text.count(hunk.search) == 1 else "tier2"
            return exact_scoped, tier
        ws_scoped = _replace_ws_normalized(
            text,
            hunk.search,
            hunk.replace,
            line_start=line_start,
            line_end=line_end,
        )
        if ws_scoped is not None:
            return ws_scoped, "tier2"
        return None

    exact_full = _replace_exact_substring(text, hunk.search, hunk.replace)
    if exact_full is not None:
        return exact_full, "tier1"

    ws_applied = _replace_ws_normalized(
        text,
        hunk.search,
        hunk.replace,
        line_start=1,
        line_end=None,
    )
    if ws_applied is not None:
        return ws_applied, "tier2"

    return None


def _apply_hunk_tier3(
    current_text: str,
    hunk: PatchHunk,
    worktree_root: Path,
    rel_path: str,
    base_ref: str,
) -> str:
    show_proc = _run_git(["show", f"{base_ref}:{rel_path}"], worktree_root)
    if show_proc.returncode != 0:
        detail = (show_proc.stderr or show_proc.stdout).strip()
        raise PatchError(
            f"Tier 1/2 failed for {rel_path} and Tier 3 could not load {base_ref}:{rel_path}: {detail}"
        )

    base_blob = show_proc.stdout
    is_python = rel_path.endswith(".py")
    base_applied = _apply_hunk_tier1_or_tier2(base_blob, hunk, is_python=is_python)
    if base_applied is None:
        raise PatchError(
            f"Hunk in {rel_path} matched neither current file nor base commit {base_ref}"
            + (f" (symbol={hunk.symbol})" if hunk.symbol else "")
            + "."
        )
    patched_base, _ = base_applied

    with tempfile.TemporaryDirectory(prefix="agy_patch_t3_") as tmp_dir:
        tmp = Path(tmp_dir)
        cur_p = tmp / "current"
        base_p = tmp / "base"
        patched_p = tmp / "patched_base"
        cur_p.write_text(current_text, encoding="utf-8")
        base_p.write_text(base_blob, encoding="utf-8")
        patched_p.write_text(patched_base, encoding="utf-8")

        merge_proc = subprocess.run(
            [
                "git",
                "merge-file",
                "-p",
                "-L",
                "current",
                "-L",
                "base",
                "-L",
                "patch",
                str(cur_p),
                str(base_p),
                str(patched_p),
            ],
            cwd=str(worktree_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )

    if merge_proc.returncode == 0:
        return merge_proc.stdout

    if merge_proc.returncode > 0 and "<<<<<<<" in merge_proc.stdout:
        excerpt = merge_proc.stdout[:_MAX_CONFLICT_EXCERPT_BYTES]
        raise PatchError(
            f"Tier 3 merge conflict in {rel_path} ({merge_proc.returncode} conflict(s)):\n{excerpt}"
        )

    detail = (merge_proc.stderr or merge_proc.stdout).strip()
    raise PatchError(f"Tier 3 git merge-file failed for {rel_path}: {detail}")


def _highest_tier(a: str, b: str) -> str:
    rank = {"tier1": 1, "tier2": 2, "tier3": 3}
    return a if rank.get(a, 0) >= rank.get(b, 0) else b


def apply_patch_v1(
    envelope: PatchEnvelope,
    worktree_root: Union[str, Path],
    *,
    base_commit: Optional[str] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Validate and apply a parsed AGY_PATCH_V1 envelope inside worktree_root."""
    root = Path(worktree_root)
    if not root.exists() or not root.is_dir():
        raise PatchError(f"Worktree root does not exist: {root}")

    effective_base = (base_commit or envelope.base or "HEAD").strip()
    staged_writes: List[Tuple[str, Path, Optional[str]]] = []
    tiers_used: Dict[str, str] = {}
    applied_files: List[str] = []
    net_loc = 0

    for fp in envelope.files:
        norm_rel, target = _resolve_contained_path(root, fp.path)
        for hunk in fp.hunks:
            _check_lazy_elision(hunk, norm_rel)

        if fp.op == "CREATE":
            if target.exists():
                raise PatchError(f"OP=CREATE target already exists: {norm_rel}")
            raw_content = fp.hunks[0].replace if fp.hunks else ""
            final_content = raw_content + ("\n" if raw_content and not raw_content.endswith("\n") else "")
            net_loc += len(final_content.splitlines())
            staged_writes.append((norm_rel, target, final_content))
            tiers_used[norm_rel] = "create"
            applied_files.append(norm_rel)
            continue

        if fp.op == "DELETE":
            if not target.is_file():
                raise PatchError(f"OP=DELETE target does not exist: {norm_rel}")
            old_text = target.read_text(encoding="utf-8")
            net_loc -= len(old_text.splitlines())
            staged_writes.append((norm_rel, target, None))
            tiers_used[norm_rel] = "delete"
            applied_files.append(norm_rel)
            continue

        if not target.is_file():
            raise PatchError(f"OP=MODIFY target does not exist: {norm_rel}")

        original_text = target.read_text(encoding="utf-8")
        working_text = original_text
        is_python = norm_rel.endswith(".py")
        file_tier = "tier1"

        for hunk in fp.hunks:
            res = _apply_hunk_tier1_or_tier2(working_text, hunk, is_python=is_python)
            if res is not None:
                working_text, tier = res
                file_tier = _highest_tier(file_tier, tier)
            else:
                working_text = _apply_hunk_tier3(
                    working_text,
                    hunk,
                    root,
                    norm_rel,
                    effective_base,
                )
                file_tier = "tier3"

        net_loc += len(working_text.splitlines()) - len(original_text.splitlines())
        staged_writes.append((norm_rel, target, working_text))
        tiers_used[norm_rel] = file_tier
        applied_files.append(norm_rel)

    if not dry_run:
        for _, target, content in staged_writes:
            if content is None:
                target.unlink()
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")

    return {
        "ok": True,
        "applied_files": applied_files,
        "tiers_used": tiers_used,
        "net_loc": net_loc,
        "dry_run": bool(dry_run),
    }


def cmd_patch_apply(args: argparse.Namespace) -> int:
    """CLI entrypoint for `agy-bridge patch-apply`."""
    import json

    patch_arg = getattr(args, "patch_file", None) or getattr(args, "patch", None) or "-"
    repo_arg = getattr(args, "repo", None) or getattr(args, "project", None) or "."
    base_arg = getattr(args, "base", None)
    dry_run = bool(getattr(args, "dry_run", False))
    as_json = bool(getattr(args, "json", False))

    try:
        if patch_arg == "-":
            raw_text = sys.stdin.read()
        else:
            raw_text = Path(patch_arg).read_text(encoding="utf-8")
        envelope = parse_patch_v1(raw_text)
        result = apply_patch_v1(
            envelope,
            Path(repo_arg).resolve(),
            base_commit=base_arg,
            dry_run=dry_run,
        )
    except (OSError, PatchError) as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"patch-apply failed: {exc}", file=sys.stderr)
        return 1

    if as_json:
        print(json.dumps(result, indent=2))
    else:
        print(
            f"Applied {len(result['applied_files'])} file(s) "
            f"(net_loc={result['net_loc']}, dry_run={result['dry_run']})"
        )
    return 0


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Apply an AGY_PATCH_V1 patch.")
    parser.add_argument("patch_file", help="Path to patch file or '-' for stdin")
    parser.add_argument("--repo", default=".", help="Target worktree root")
    parser.add_argument("--base", default=None, help="Override base commit for Tier 3 merge")
    parser.add_argument("--dry-run", action="store_true", help="Validate without modifying files")
    parser.add_argument("--json", action="store_true", help="Output JSON result")
    return parser


if __name__ == "__main__":
    raise SystemExit(cmd_patch_apply(_build_cli_parser().parse_args()))
