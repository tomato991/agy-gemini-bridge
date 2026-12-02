#!/usr/bin/env python3
"""Sanitized, size-bounded Antigravity brain session handoff extractor.

Reads compact session context (recent user turns, latest compaction summary,
non-excluded Markdown artifacts, and optional redacted git status/diff stat)
from `~/.gemini/antigravity-cli/brain/<id>` or `~/.gemini/antigravity/brain/<id>`
without loading huge `transcript_full.jsonl` files or leaking secrets/host paths.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from sanitizer import is_binary_bytes, is_excluded_rel_path, redact_text

DEFAULT_HANDOFF_MAX_BYTES = 16384
HARD_HANDOFF_MAX_BYTES = 24576
DEFAULT_TAIL_READ_BYTES = 524288  # 512 KiB bounded tail window on transcript.jsonl
DEFAULT_RECENT_TURNS = 6

_CONV_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_HOST_ABS_PATH_RE = re.compile(
    r"(?:(?:/home|/Users|/tmp|/var|/opt|/etc|/root|/public)/[^\s`'\")\]>}]+|[A-Za-z]:\\[^\s`'\")\]>}]+)"
)
_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>", re.IGNORECASE)
_SUMMARY_RE = re.compile(r"<summary>\s*([\s\S]*?)\s*</summary>", re.IGNORECASE)


class BrainHandoffError(RuntimeError):
    """Fail-closed exception for brain handoff extraction errors."""


def _is_excluded(rel_path: str) -> bool:
    res = is_excluded_rel_path(rel_path)
    return bool(res[0]) if isinstance(res, tuple) else bool(res)


def _validate_conversation_id(conv_id: str) -> str:
    clean = (conv_id or "").strip()
    if not clean:
        raise BrainHandoffError("Conversation ID must not be empty.")
    if clean.lower() == "latest":
        return "latest"
    if not _CONV_ID_RE.match(clean) or ".." in clean or "/" in clean or "\\" in clean:
        raise BrainHandoffError(
            f"Invalid conversation ID {conv_id!r}. Use 'latest' or a plain alphanumeric/UUID folder name."
        )
    return clean


def default_brain_roots() -> List[Path]:
    env_roots = os.environ.get("AGY_BRAIN_ROOTS", "").strip()
    if env_roots:
        return [Path(p).expanduser().resolve() for p in env_roots.split(os.pathsep) if p.strip()]
    return [
        Path("~/.gemini/antigravity-cli/brain").expanduser().resolve(),
        Path("~/.gemini/antigravity/brain").expanduser().resolve(),
    ]


def _transcript_path(brain_dir: Path) -> Path:
    return brain_dir / ".system_generated" / "logs" / "transcript.jsonl"


def _dir_activity_mtime(brain_dir: Path) -> float:
    tpath = _transcript_path(brain_dir)
    if tpath.is_file():
        try:
            return tpath.stat().st_mtime
        except OSError:
            pass
    best = 0.0
    try:
        best = brain_dir.stat().st_mtime
        for child in brain_dir.iterdir():
            if child.is_file() and child.suffix.lower() == ".md":
                best = max(best, child.stat().st_mtime)
    except OSError:
        pass
    return best


def resolve_brain_dir(
    conv_id: str,
    *,
    search_roots: Optional[Sequence[Union[str, Path]]] = None,
) -> Tuple[str, Path]:
    clean = _validate_conversation_id(conv_id)
    roots = (
        [Path(r).expanduser().resolve() for r in search_roots]
        if search_roots is not None
        else default_brain_roots()
    )

    if clean == "latest":
        best_pair: Optional[Tuple[float, str, Path]] = None
        for root in roots:
            if not root.is_dir():
                continue
            try:
                entries = list(root.iterdir())
            except OSError:
                continue
            for child in entries:
                if not child.is_dir() or child.name.startswith("."):
                    continue
                if not _CONV_ID_RE.match(child.name):
                    continue
                tpath = _transcript_path(child)
                has_md = any(
                    f.is_file() and f.suffix.lower() == ".md"
                    for f in child.iterdir()
                ) if not tpath.is_file() else True
                if not tpath.is_file() and not has_md:
                    continue
                mtime = _dir_activity_mtime(child)
                if best_pair is None or mtime > best_pair[0]:
                    best_pair = (mtime, child.name, child.resolve())
        if best_pair is None:
            raise BrainHandoffError(
                f"No Antigravity brain sessions found under: {', '.join(str(r) for r in roots)}"
            )
        return best_pair[1], best_pair[2]

    for root in roots:
        if not root.is_dir():
            continue
        candidate = (root / clean).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            continue
        if candidate.is_dir():
            return clean, candidate

    raise BrainHandoffError(
        f"Conversation directory {clean!r} not found under: {', '.join(str(r) for r in roots)}"
    )


def _read_tail_jsonl_records(
    transcript_path: Path,
    *,
    tail_bytes: int = DEFAULT_TAIL_READ_BYTES,
) -> List[Dict[str, Any]]:
    if not transcript_path.is_file():
        return []
    size = transcript_path.stat().st_size
    start_offset = max(0, size - max(8192, int(tail_bytes)))
    with open(transcript_path, "rb") as fh:
        if start_offset > 0:
            fh.seek(start_offset)
            # Discard partial first line when seeking mid-file.
            fh.readline()
        raw = fh.read()
    records: List[Dict[str, Any]] = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s or not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records


def _extract_strings_from_obj(obj: Any, *, max_depth: int = 4) -> List[str]:
    out: List[str] = []
    if max_depth < 0 or obj is None:
        return out
    if isinstance(obj, str):
        if obj.strip():
            out.append(obj)
        return out
    if isinstance(obj, list):
        for item in obj[:20]:
            out.extend(_extract_strings_from_obj(item, max_depth=max_depth - 1))
        return out
    if isinstance(obj, dict):
        for key in ("text", "content", "message", "prompt", "userInput", "response", "parts", "items"):
            if key in obj:
                out.extend(_extract_strings_from_obj(obj[key], max_depth=max_depth - 1))
    return out


def _sanitize_block(text: str) -> Tuple[str, int]:
    redacted, count = redact_text(text)
    redacted = _HOST_ABS_PATH_RE.sub("<REDACTED_HOST_PATH>", redacted)
    return redacted, count


def _extract_turns_and_checkpoint(
    records: Sequence[Dict[str, Any]],
    *,
    max_turns: int = DEFAULT_RECENT_TURNS,
) -> Tuple[List[str], str, str]:
    user_turns: List[str] = []
    latest_checkpoint = ""
    latest_assistant = ""

    for rec in records:
        rec_type = str(rec.get("type") or rec.get("role") or rec.get("kind") or "").lower()
        blobs = _extract_strings_from_obj(rec)
        joined = "\n".join(blobs)
        if not joined.strip():
            continue

        if "<summary>" in joined and "</summary>" in joined:
            m_sum = _SUMMARY_RE.search(joined)
            if m_sum and m_sum.group(1).strip():
                latest_checkpoint = m_sum.group(1).strip()

        req_matches = _USER_REQ_RE.findall(joined)
        if req_matches:
            for req in req_matches:
                clean = req.strip()
                if clean and (not user_turns or user_turns[-1] != clean):
                    user_turns.append(clean)
            continue

        if rec_type in ("user", "user_input", "human", "user_message"):
            clean = joined.strip()
            if clean and not clean.startswith("<CONTEXT_SUMMARY>") and (not user_turns or user_turns[-1] != clean):
                user_turns.append(clean)
        elif rec_type in ("assistant", "model", "planner_response", "response"):
            clean = joined.strip()
            if clean and len(clean) >= 20 and not clean.startswith("{"):
                latest_assistant = clean

    return user_turns[-max(1, int(max_turns)) :], latest_checkpoint, latest_assistant


def _collect_brain_artifacts(brain_dir: Path, *, max_artifacts: int = 5) -> List[Dict[str, Any]]:
    md_files: List[Path] = []
    try:
        for child in brain_dir.iterdir():
            if not child.is_file() or child.name.startswith("."):
                continue
            if child.suffix.lower() not in (".md", ".txt"):
                continue
            if _is_excluded(child.name):
                continue
            md_files.append(child)
    except OSError:
        return []

    md_files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    artifacts: List[Dict[str, Any]] = []
    for fpath in md_files[:max_artifacts]:
        try:
            raw = fpath.read_bytes()
        except OSError:
            continue
        if is_binary_bytes(raw[:4096]):
            continue
        text = raw.decode("utf-8", errors="replace").strip()
        artifacts.append({"name": fpath.name, "size": len(raw), "text": text})
    return artifacts


def _collect_git_handoff_status(project_dir: Optional[Union[str, Path]]) -> str:
    if not project_dir:
        return ""
    p = Path(project_dir).expanduser().resolve()
    if not p.is_dir():
        return ""
    try:
        branch_p = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=str(p),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if branch_p.returncode != 0:
            return ""
        status_p = subprocess.run(
            ["git", "status", "--short"],
            cwd=str(p),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        diff_p = subprocess.run(
            ["git", "diff", "--stat"],
            cwd=str(p),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except Exception:
        return ""

    status_lines: List[str] = []
    for ln in (status_p.stdout or "").splitlines():
        if not ln.strip():
            continue
        rel = ln[3:].strip() if len(ln) > 3 else ln.strip()
        if _is_excluded(rel):
            status_lines.append(f"?? [EXCLUDED_SENSITIVE_FILE]")
        else:
            status_lines.append(ln)

    parts = [f"- Branch: `{(branch_p.stdout or '').strip()}`"]
    if status_lines:
        parts.append("- Working Tree (`git status --short`):")
        parts.append("```text\n" + "\n".join(status_lines[:40]) + "\n```")
    if (diff_p.stdout or "").strip():
        parts.append("- Diff Stat (`git diff --stat`):")
        parts.append("```text\n" + "\n".join((diff_p.stdout or "").strip().splitlines()[:30]) + "\n```")
    return "\n".join(parts)


def _truncate_utf8(text: str, max_bytes: int, suffix: str = "\n\n[... truncated to fit handoff budget ...]\n") -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    suffix_bytes = suffix.encode("utf-8")
    keep = max(0, max_bytes - len(suffix_bytes))
    trimmed = encoded[:keep].decode("utf-8", errors="ignore").rstrip()
    return trimmed + suffix


def build_brain_handoff(
    conv_id: str,
    *,
    project_dir: Optional[Union[str, Path]] = None,
    max_bytes: int = DEFAULT_HANDOFF_MAX_BYTES,
    max_turns: int = DEFAULT_RECENT_TURNS,
    search_roots: Optional[Sequence[Union[str, Path]]] = None,
) -> Dict[str, Any]:
    """Build a redacted, <=24 KiB Markdown handoff packet from a local Antigravity brain session."""
    capped_bytes = max(2048, min(HARD_HANDOFF_MAX_BYTES, int(max_bytes)))
    resolved_id, brain_dir = resolve_brain_dir(conv_id, search_roots=search_roots)

    tpath = _transcript_path(brain_dir)
    records = _read_tail_jsonl_records(tpath)
    raw_turns, raw_checkpoint, raw_assistant = _extract_turns_and_checkpoint(records, max_turns=max_turns)
    artifacts = _collect_brain_artifacts(brain_dir)
    git_section = _collect_git_handoff_status(project_dir)

    total_redactions = 0
    sections: List[str] = [
        f"## Antigravity Session Handoff (`{resolved_id}`)",
        "",
        f"- Source Transcript: `transcript.jsonl` (tail-windowed; `transcript_full.jsonl` intentionally excluded)",
        f"- Hard Budget: `<= {capped_bytes}` bytes (redacted via `sanitizer.py`)",
        "",
    ]

    if git_section:
        clean_git, c_git = _sanitize_block(git_section)
        total_redactions += c_git
        sections.extend(["### Workspace Git State", clean_git, ""])

    if raw_turns:
        sections.append(f"### Recent User Requests (last {len(raw_turns)})")
        for idx, turn in enumerate(raw_turns, start=1):
            clean_t, c_t = _sanitize_block(turn)
            total_redactions += c_t
            compact = clean_t[:800] + ("..." if len(clean_t) > 800 else "")
            sections.append(f"{idx}. {compact.replace(chr(10), ' ')}")
        sections.append("")

    if raw_checkpoint:
        clean_cp, c_cp = _sanitize_block(raw_checkpoint)
        total_redactions += c_cp
        cp_budget = max(1500, capped_bytes // 2)
        sections.extend([
            "### Latest Session Checkpoint Summary",
            _truncate_utf8(clean_cp, cp_budget, "\n[... checkpoint trimmed ...]"),
            "",
        ])
    elif raw_assistant:
        clean_asst, c_asst = _sanitize_block(raw_assistant)
        total_redactions += c_asst
        sections.extend([
            "### Latest Assistant Progress Note",
            _truncate_utf8(clean_asst, 2500, "\n[... progress note trimmed ...]"),
            "",
        ])

    included_artifacts: List[str] = []
    if artifacts:
        sections.append("### Session Artifacts")
        for art in artifacts:
            included_artifacts.append(art["name"])
            sections.append(f"- `{art['name']}` ({art['size']} bytes)")
        # Include a concise excerpt of the newest Markdown artifact if budget allows
        newest = artifacts[0]
        if newest["text"]:
            clean_art, c_art = _sanitize_block(newest["text"])
            total_redactions += c_art
            sections.extend([
                "",
                f"#### Excerpt: `{newest['name']}`",
                _truncate_utf8(clean_art, min(3500, capped_bytes // 3), "\n[... artifact excerpt trimmed ...]"),
            ])
        sections.append("")

    raw_md = "\n".join(sections).strip() + "\n"
    final_md, extra_red = _sanitize_block(raw_md)
    total_redactions += extra_red
    final_md = _truncate_utf8(final_md, capped_bytes)

    return {
        "conversation_id": resolved_id,
        "brain_dir": str(brain_dir),
        "handoff_md": final_md,
        "bytes": len(final_md.encode("utf-8")),
        "max_bytes": capped_bytes,
        "redaction_count": total_redactions,
        "turns_included": len(raw_turns),
        "artifacts_included": included_artifacts,
        "has_checkpoint": bool(raw_checkpoint),
    }
