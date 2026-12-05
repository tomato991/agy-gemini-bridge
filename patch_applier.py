#!/usr/bin/env python3
"""Zero-escape anchored patch engine (AGY_PATCH_V1) with 3-tier deterministic apply."""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
import tempfile
from collections import Counter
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

_LAZY_TAIL = r"(?:\.\.\.(?:\s+.*)?|(?:existing\s+code|rest\s+of\s+(?:the\s+)?(?:function|file|code|class|method|module))\b.*)"
_LAZY_PATTERNS: Tuple[re.Pattern, ...] = (
    re.compile(rf"^\s*(?:#|//)\s*{_LAZY_TAIL}$", re.IGNORECASE),
    re.compile(r"^\s*/\*\s*(?:\.\.\.(?:\s+.*?)?|(?:existing\s+code|rest\s+of\s+(?:the\s+)?(?:function|file|code|class|method|module)).*?)\s*\*/\s*$", re.IGNORECASE),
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


def _check_lazy_elision(hunk: PatchHunk, rel_path: str) -> None:
    counts = lambda blk: Counter(ln.strip() for ln in blk.splitlines() if any(p.match(ln) for p in _LAZY_PATTERNS))
    search_counts = counts(hunk.search)
    for key, count in counts(hunk.replace).items():
        if count > search_counts.get(key, 0):
            raise LazyElisionError(f"LAZY_ELISION_REJECTED in {rel_path}: placeholder '{key}' is forbidden in REPLACE")


def _extract_envelope_lines(text: str) -> Tuple[str, List[str]]:
    if not isinstance(text, str) or not text.strip():
        raise PatchError("Empty patch input; expected @@AGY_PATCH_V1 envelope.")
    lines = text.splitlines()
    for idx, raw in enumerate(lines):
        m = _HEADER_RE.match(raw.strip())
        if m:
            base_ref = m.group(1) or "HEAD"
            for end_idx in range(idx + 1, len(lines)):
                if _FOOTER_RE.match(lines[end_idx].strip()):
                    return base_ref, lines[idx + 1 : end_idx]
            raise PatchError("Missing @@END_AGY_PATCH_V1 footer.")
    raise PatchError("Missing @@AGY_PATCH_V1 header.")


def _read_until(
    body: List[str], idx: int, stop_re: re.Pattern, rel_path: str, err: str, abort_re: Optional[re.Pattern] = None
) -> Tuple[List[str], int]:
    out: List[str] = []
    while idx < len(body) and not stop_re.match(body[idx].strip()):
        if abort_re and abort_re.match(body[idx].strip()):
            raise PatchError(f"Missing ====REPLACE in hunk for {rel_path}.")
        out.append(body[idx])
        idx += 1
    if idx >= len(body):
        raise PatchError(f"{err} in {rel_path}.")
    return out, idx + 1


def parse_patch_v1(text: str) -> PatchEnvelope:
    """Parse raw text or fenced markdown containing an AGY_PATCH_V1 block."""
    base_ref, body = _extract_envelope_lines(text)
    files: List[FilePatch] = []
    idx, total = 0, len(body)

    while idx < total:
        if not body[idx].strip():
            idx += 1
            continue
        file_match = _FILE_RE.match(body[idx].strip())
        if not file_match:
            raise PatchError(f"Expected @@FILE directive inside envelope, got: {body[idx]!r}")
        rel_path, op = file_match.group(1).strip(), file_match.group(2).strip()
        if op not in VALID_OPS:
            raise PatchError(f"Unsupported file OP {op!r} for {rel_path!r}.")
        idx += 1
        hunks: List[PatchHunk] = []
        raw_create: List[str] = []

        while idx < total and not _FILE_RE.match(body[idx].strip()):
            cur = body[idx]
            sm = _SEARCH_RE.match(cur.strip())
            if sm:
                if raw_create:
                    raise PatchError(f"Mixed raw lines and SEARCH hunks in {rel_path}.")
                search_lines, idx = _read_until(body, idx + 1, _REPLACE_RE, rel_path, "Unterminated SEARCH block", _HUNK_END_RE)
                replace_lines, idx = _read_until(body, idx, _HUNK_END_RE, rel_path, "Missing >>>>END in hunk")
                hunk = PatchHunk("\n".join(search_lines), "\n".join(replace_lines), sm.group(1))
                _check_lazy_elision(hunk, rel_path)
                hunks.append(hunk)
            elif op == "CREATE":
                raw_create.append(cur)
                idx += 1
            elif not cur.strip():
                idx += 1
            else:
                raise PatchError(f"Unexpected line outside hunk for {rel_path} ({op}): {cur!r}")

        if op == "CREATE":
            if not hunks:
                hunk = PatchHunk("", "\n".join(raw_create))
                _check_lazy_elision(hunk, rel_path)
                hunks.append(hunk)
            if len(hunks) != 1 or hunks[0].search.strip():
                raise PatchError(f"OP=CREATE for {rel_path} requires empty SEARCH and single content block.")
        elif op == "MODIFY" and not hunks:
            raise PatchError(f"OP=MODIFY for {rel_path} requires at least one SEARCH/REPLACE hunk.")
        elif op == "DELETE" and hunks:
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
    parts = norm.split("/")
    if not norm or norm.endswith("/") or any(p in ("", ".", "..", ".git") for p in parts):
        raise PatchError(f"PATH_CONTAINMENT_REJECTED: unsafe path {rel_path!r}")

    root_resolved = worktree_root.resolve()
    probe = root_resolved
    for part in parts:
        probe = probe / part
        if probe.is_symlink():
            raise PatchError(f"PATH_CONTAINMENT_REJECTED: symlink component at {probe}")
        if probe.exists():
            try:
                probe.resolve().relative_to(root_resolved)
            except ValueError as exc:
                raise PatchError(f"PATH_CONTAINMENT_REJECTED: ancestor {probe} escapes worktree") from exc

    unresolved = root_resolved / norm
    target, parent = unresolved.resolve(), unresolved.parent.resolve()
    for cand in (parent, target):
        try:
            cand.relative_to(root_resolved)
        except ValueError as exc:
            raise PatchError(f"PATH_CONTAINMENT_REJECTED: {rel_path!r} escapes worktree") from exc
    if target == root_resolved:
        raise PatchError(f"PATH_CONTAINMENT_REJECTED: invalid target {rel_path!r}")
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
    target: Optional[ast.AST] = None
    for idx, name in enumerate(parts):
        found = next((s for s in body if isinstance(s, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and s.name == name), None)
        if found is None:
            return None
        if idx == len(parts) - 1:
            target = found
        else:
            body = found.body
    if target is None:
        return None
    decs = getattr(target, "decorator_list", ()) or ()
    return min([getattr(d, "lineno", target.lineno) for d in decs] + [target.lineno]), getattr(target, "end_lineno", None) or target.lineno


def _replace_exact_substring(text: str, search: str, replace: str, start: int = 0, end: Optional[int] = None) -> Optional[str]:
    segment = text[start : len(text) if end is None else end]
    if segment.count(search) != 1:
        return None
    abs_idx = start + segment.index(search)
    abs_end = abs_idx + len(search)
    # SAFETY: consume trailing newline on empty replacement so full-line deletion leaves no blank gap.
    if replace == "" and abs_end < len(text) and text[abs_end] == "\n" and (abs_idx == 0 or text[abs_idx - 1] == "\n"):
        abs_end += 1
    return text[:abs_idx] + replace + text[abs_end:]


def _replace_ws_normalized(text: str, search: str, replace: str, *, line_start: int = 1, line_end: Optional[int] = None) -> Optional[str]:
    file_lines = text.splitlines(keepends=True)
    search_lines = search.splitlines()
    if not file_lines or not search_lines:
        return None
    norm = lambda s: re.sub(r"[ \t]+", " ", s.strip())
    norm_search = [norm(ln) for ln in search_lines]
    lo, hi, win = max(0, line_start - 1), len(file_lines) if line_end is None else min(len(file_lines), line_end), len(norm_search)
    matches = [i for i in range(lo, hi - win + 1) if [norm(file_lines[i + k]) for k in range(win)] == norm_search]
    if len(matches) != 1:
        return None
    m_idx = matches[0]
    had_nl = file_lines[m_idx + win - 1].endswith("\n")
    block = "" if replace == "" else replace + ("\n" if had_nl and not replace.endswith("\n") else "")
    return "".join(file_lines[:m_idx]) + block + "".join(file_lines[m_idx + win :])


def _run_git(args: Sequence[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)


def _split_bom_and_eol(raw_text: str) -> Tuple[str, bool, bool]:
    has_bom = raw_text.startswith("\ufeff")
    body = raw_text[1:] if has_bom else raw_text
    has_crlf = "\r\n" in body
    return (body.replace("\r\n", "\n") if has_crlf else body), has_bom, has_crlf


def _apply_hunk_tier1_or_tier2(text: str, hunk: PatchHunk, *, is_python: bool) -> Optional[Tuple[str, str]]:
    if not hunk.search:
        return None
    line_start, line_end, char_start, char_end = 1, None, 0, len(text)
    if hunk.symbol:
        if not is_python:
            return None
        span = _find_python_symbol_span(text, hunk.symbol)
        if span is None:
            return None
        line_start, line_end = span
        lines = text.splitlines(keepends=True)
        if 1 <= line_start <= line_end and line_start <= len(lines):
            char_start = sum(len(lines[i]) for i in range(line_start - 1))
            char_end = sum(len(lines[i]) for i in range(min(line_end, len(lines))))

    exact = _replace_exact_substring(text, hunk.search, hunk.replace, char_start, char_end)
    if exact is not None:
        # SAFETY: report tier1 only if globally unique and inside symbol span; otherwise tier2 disambiguated it.
        return exact, ("tier1" if (not hunk.symbol or text.count(hunk.search) == 1) else "tier2")
    ws_applied = _replace_ws_normalized(text, hunk.search, hunk.replace, line_start=line_start, line_end=line_end)
    return (ws_applied, "tier2") if ws_applied is not None else None


def _apply_hunk_tier3(current_text: str, hunk: PatchHunk, worktree_root: Path, rel_path: str, base_ref: str) -> str:
    show_proc = _run_git(["show", f"{base_ref}:{rel_path}"], worktree_root)
    if show_proc.returncode != 0:
        raise PatchError(f"Tier 1/2 failed for {rel_path} and Tier 3 could not load {base_ref}:{rel_path}: {(show_proc.stderr or show_proc.stdout).strip()}")
    base_blob, _, _ = _split_bom_and_eol(show_proc.stdout)
    base_applied = _apply_hunk_tier1_or_tier2(base_blob, hunk, is_python=rel_path.endswith(".py"))
    if base_applied is None:
        sym = f" (symbol={hunk.symbol})" if hunk.symbol else ""
        raise PatchError(f"Hunk in {rel_path} matched neither current file nor base commit {base_ref}{sym}.")

    with tempfile.TemporaryDirectory(prefix="agy_patch_t3_") as tmp_dir:
        tmp = Path(tmp_dir)
        cur_p, base_p, patched_p = tmp / "current", tmp / "base", tmp / "patched_base"
        cur_p.write_bytes(current_text.encode("utf-8"))
        base_p.write_bytes(base_blob.encode("utf-8"))
        patched_p.write_bytes(base_applied[0].encode("utf-8"))
        merge_proc = _run_git(["merge-file", "-p", "-L", "current", "-L", "base", "-L", "patch", str(cur_p), str(base_p), str(patched_p)], worktree_root)

    if merge_proc.returncode == 0:
        return merge_proc.stdout.replace("\r\n", "\n")
    if merge_proc.returncode > 0 and "<<<<<<<" in merge_proc.stdout:
        raise PatchError(f"Tier 3 merge conflict in {rel_path} ({merge_proc.returncode} conflict(s)):\n{merge_proc.stdout[:_MAX_CONFLICT_EXCERPT_BYTES]}")
    raise PatchError(f"Tier 3 git merge-file failed for {rel_path}: {(merge_proc.stderr or merge_proc.stdout).strip()}")


def apply_patch_v1(
    envelope: PatchEnvelope, worktree_root: Union[str, Path], *, base_commit: Optional[str] = None, dry_run: bool = False
) -> Dict[str, Any]:
    """Validate and apply a parsed AGY_PATCH_V1 envelope inside worktree_root."""
    root = Path(worktree_root)
    if not root.is_dir():
        raise PatchError(f"Worktree root does not exist: {root}")
    effective_base = (base_commit or envelope.base or "HEAD").strip()
    staged_writes: List[Tuple[Path, Optional[str]]] = []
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
            staged_writes.append((target, final_content))
            tiers_used[norm_rel] = "create"
        elif fp.op == "DELETE":
            if not target.is_file():
                raise PatchError(f"OP=DELETE target does not exist: {norm_rel}")
            old_text, _, _ = _split_bom_and_eol(target.read_bytes().decode("utf-8", errors="replace"))
            net_loc -= len(old_text.splitlines())
            staged_writes.append((target, None))
            tiers_used[norm_rel] = "delete"
        else:
            if not target.is_file():
                raise PatchError(f"OP=MODIFY target does not exist: {norm_rel}")
            working_text, has_bom, has_crlf = _split_bom_and_eol(target.read_bytes().decode("utf-8"))
            orig_loc = len(working_text.splitlines())
            file_tier = "tier1"
            for hunk in fp.hunks:
                res = _apply_hunk_tier1_or_tier2(working_text, hunk, is_python=norm_rel.endswith(".py"))
                if res is not None:
                    working_text, tier = res
                    if tier == "tier2" and file_tier == "tier1":
                        file_tier = "tier2"
                else:
                    working_text = _apply_hunk_tier3(working_text, hunk, root, norm_rel, effective_base)
                    file_tier = "tier3"
            net_loc += len(working_text.splitlines()) - orig_loc
            restored = ("\ufeff" if has_bom else "") + (working_text.replace("\n", "\r\n") if has_crlf else working_text)
            staged_writes.append((target, restored))
            tiers_used[norm_rel] = file_tier
        applied_files.append(norm_rel)

    if not dry_run:
        for target, content in staged_writes:
            if content is None:
                target.unlink()
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content.encode("utf-8"))
    return {"ok": True, "applied_files": applied_files, "tiers_used": tiers_used, "net_loc": net_loc, "dry_run": bool(dry_run)}


def cmd_patch_apply(args: argparse.Namespace) -> int:
    """CLI entrypoint for `agy-bridge patch-apply`."""
    patch_arg = getattr(args, "patch_file", None) or getattr(args, "patch", None) or "-"
    repo_arg = getattr(args, "repo", None) or getattr(args, "project", None) or "."
    as_json = bool(getattr(args, "json", False))
    try:
        raw_text = sys.stdin.read() if patch_arg == "-" else Path(patch_arg).read_text(encoding="utf-8")
        res = apply_patch_v1(parse_patch_v1(raw_text), Path(repo_arg).resolve(), base_commit=getattr(args, "base", None), dry_run=bool(getattr(args, "dry_run", False)))
    except (OSError, PatchError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2) if as_json else f"patch-apply failed: {exc}", file=sys.stdout if as_json else sys.stderr)
        return 1
    print(json.dumps(res, indent=2) if as_json else f"Applied {len(res['applied_files'])} file(s) (net_loc={res['net_loc']}, dry_run={res['dry_run']})")
    return 0


def _build_cli_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Apply an AGY_PATCH_V1 patch.")
    p.add_argument("patch_file", help="Path to patch file or '-' for stdin")
    p.add_argument("--repo", default=".", help="Target worktree root")
    p.add_argument("--base", default=None, help="Override base commit for Tier 3 merge")
    p.add_argument("--dry-run", action="store_true", help="Validate without modifying files")
    p.add_argument("--json", action="store_true", help="Output JSON result")
    return p


if __name__ == "__main__":
    raise SystemExit(cmd_patch_apply(_build_cli_parser().parse_args()))
