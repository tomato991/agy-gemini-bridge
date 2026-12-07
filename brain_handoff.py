#!/usr/bin/env python3
"""Sanitized, size-bounded Antigravity brain session handoff extractor."""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from sanitizer import is_binary_bytes, is_excluded_rel_path, redact_text

DEFAULT_HANDOFF_MAX_BYTES, HARD_HANDOFF_MAX_BYTES = 16384, 24576
DEFAULT_TAIL_READ_BYTES, DEFAULT_RECENT_TURNS = 524288, 6

_CONV_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_HOST_ABS_PATH_RE = re.compile(r"(?:(?:/home|/Users|/tmp|/var|/opt|/etc|/root|/public)/[^\s`'\")\]>}]+|[A-Za-z]:\\[^\s`'\")\]>}]+)")
_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>", re.IGNORECASE)
_SUMMARY_RE = re.compile(r"<summary>\s*([\s\S]*?)\s*</summary>", re.IGNORECASE)
_EXTRACT_KEYS = ("text", "content", "message", "prompt", "userInput", "response", "parts", "items")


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
        raise BrainHandoffError(f"Invalid conversation ID {conv_id!r}. Use 'latest' or a plain alphanumeric/UUID folder name.")
    return clean


def default_brain_roots() -> List[Path]:
    """Return configured or default Antigravity brain session directories."""
    env_roots = os.environ.get("AGY_BRAIN_ROOTS", "").strip()
    raw = [p for p in env_roots.split(os.pathsep) if p.strip()] if env_roots else ["~/.gemini/antigravity-cli/brain", "~/.gemini/antigravity/brain"]
    return [Path(p).expanduser().resolve() for p in raw]


def _transcript_path(brain_dir: Path) -> Path:
    return brain_dir / ".system_generated" / "logs" / "transcript.jsonl"


def _dir_activity_mtime(brain_dir: Path) -> float:
    with contextlib.suppress(OSError):
        if _transcript_path(brain_dir).is_file():
            return _transcript_path(brain_dir).stat().st_mtime
    with contextlib.suppress(OSError):
        return max([brain_dir.stat().st_mtime, *(c.stat().st_mtime for c in brain_dir.iterdir() if c.is_file() and c.suffix.lower() == ".md")])
    return 0.0


def resolve_brain_dir(conv_id: str, *, search_roots: Optional[Sequence[Union[str, Path]]] = None) -> Tuple[str, Path]:
    """Resolve 'latest' or a named brain session directory within search_roots."""
    clean = _validate_conversation_id(conv_id)
    roots = [Path(r).expanduser().resolve() for r in search_roots] if search_roots is not None else default_brain_roots()
    if clean == "latest":
        best: Optional[Tuple[float, str, Path]] = None
        for root in roots:
            if not root.is_dir():
                continue
            with contextlib.suppress(OSError):
                for c in root.iterdir():
                    if c.is_dir() and not c.name.startswith(".") and _CONV_ID_RE.match(c.name) and (_transcript_path(c).is_file() or any(f.is_file() and f.suffix.lower() == ".md" for f in c.iterdir())):
                        mt = _dir_activity_mtime(c)
                        if best is None or mt > best[0]:
                            best = (mt, c.name, c.resolve())
        if best is None:
            raise BrainHandoffError(f"No Antigravity brain sessions found under: {', '.join(str(r) for r in roots)}")
        return best[1], best[2]
    for root in roots:
        if root.is_dir():
            cand = (root / clean).resolve()
            with contextlib.suppress(ValueError):
                cand.relative_to(root)
                if cand.is_dir():
                    return clean, cand
    raise BrainHandoffError(f"Conversation directory {clean!r} not found under: {', '.join(str(r) for r in roots)}")


def _read_tail_jsonl_records(transcript_path: Path, *, tail_bytes: int = DEFAULT_TAIL_READ_BYTES) -> List[Dict[str, Any]]:
    if not transcript_path.is_file():
        return []
    start_offset = max(0, transcript_path.stat().st_size - max(8192, int(tail_bytes)))
    with open(transcript_path, "rb") as fh:
        if start_offset > 0:
            fh.seek(start_offset)
            fh.readline()
        raw = fh.read()
    records: List[Dict[str, Any]] = []
    for ln in raw.decode("utf-8", errors="replace").splitlines():
        s = ln.strip()
        if s.startswith("{"):
            with contextlib.suppress(json.JSONDecodeError):
                obj = json.loads(s)
                if isinstance(obj, dict):
                    records.append(obj)
    return records


def _extract_strings_from_obj(obj: Any, *, max_depth: int = 4) -> List[str]:
    if max_depth < 0 or obj is None:
        return []
    if isinstance(obj, str):
        return [obj] if obj.strip() else []
    if isinstance(obj, list):
        return [s for item in obj[:20] for s in _extract_strings_from_obj(item, max_depth=max_depth - 1)]
    return [s for k in _EXTRACT_KEYS if k in obj for s in _extract_strings_from_obj(obj[k], max_depth=max_depth - 1)] if isinstance(obj, dict) else []


def _sanitize_block(text: str) -> Tuple[str, int]:
    redacted, count = redact_text(text)
    return _HOST_ABS_PATH_RE.sub("<REDACTED_HOST_PATH>", redacted), count


def _extract_turns_and_checkpoint(records: Sequence[Dict[str, Any]], *, max_turns: int = DEFAULT_RECENT_TURNS) -> Tuple[List[str], str, str]:
    user_turns, latest_checkpoint, latest_assistant = [], "", ""
    for rec in records:
        rec_type = str(rec.get("type") or rec.get("role") or rec.get("kind") or "").lower()
        joined = "\n".join(_extract_strings_from_obj(rec))
        if not joined.strip():
            continue
        if "<summary>" in joined and "</summary>" in joined:
            m_sum = _SUMMARY_RE.search(joined)
            if m_sum and m_sum.group(1).strip():
                latest_checkpoint = m_sum.group(1).strip()
        reqs = [r.strip() for r in _USER_REQ_RE.findall(joined) if r.strip()]
        if reqs:
            for req in reqs:
                if not user_turns or user_turns[-1] != req:
                    user_turns.append(req)
            continue
        clean = joined.strip()
        if rec_type in ("user", "user_input", "human", "user_message") and not clean.startswith("<CONTEXT_SUMMARY>"):
            if not user_turns or user_turns[-1] != clean:
                user_turns.append(clean)
        elif rec_type in ("assistant", "model", "planner_response", "response") and len(clean) >= 20 and not clean.startswith("{"):
            latest_assistant = clean
    return user_turns[-max(1, int(max_turns)) :], latest_checkpoint, latest_assistant


def _collect_brain_artifacts(brain_dir: Path, *, max_artifacts: int = 5) -> List[Dict[str, Any]]:
    md_files: List[Path] = []
    with contextlib.suppress(OSError):
        md_files = sorted((c for c in brain_dir.iterdir() if c.is_file() and not c.name.startswith(".") and c.suffix.lower() in (".md", ".txt") and not _is_excluded(c.name)), key=lambda p: p.stat().st_mtime, reverse=True)
    artifacts: List[Dict[str, Any]] = []
    for fpath in md_files[:max_artifacts]:
        with contextlib.suppress(OSError):
            raw = fpath.read_bytes()
            if not is_binary_bytes(raw[:4096]):
                artifacts.append({"name": fpath.name, "size": len(raw), "text": raw.decode("utf-8", errors="replace").strip()})
    return artifacts


def _collect_git_handoff_status(project_dir: Optional[Union[str, Path]]) -> str:
    if not project_dir:
        return ""
    p = Path(project_dir).expanduser().resolve()
    if not p.is_dir():
        return ""
    try:
        outs = [subprocess.run(["git", *args], cwd=str(p), capture_output=True, text=True, timeout=5, check=False) for args in (("rev-parse", "--abbrev-ref", "HEAD"), ("status", "--short"), ("diff", "--stat"))]
    except Exception:
        return ""
    if outs[0].returncode != 0:
        return ""
    st = ["?? [EXCLUDED_SENSITIVE_FILE]" if _is_excluded(ln[3:].strip() if len(ln) > 3 else ln.strip()) else ln for ln in (outs[1].stdout or "").splitlines() if ln.strip()]
    parts = [f"- Branch: `{(outs[0].stdout or '').strip()}`"]
    if st:
        parts.extend(["- Working Tree (`git status --short`):", "```text\n" + "\n".join(st[:40]) + "\n```"])
    if (outs[2].stdout or "").strip():
        parts.extend(["- Diff Stat (`git diff --stat`):", "```text\n" + "\n".join((outs[2].stdout or "").strip().splitlines()[:30]) + "\n```"])
    return "\n".join(parts)


def _truncate_utf8(text: str, max_bytes: int, suffix: str = "\n\n[... truncated to fit handoff budget ...]\n") -> str:
    encoded = text.encode("utf-8")
    return text if len(encoded) <= max_bytes else encoded[: max(0, max_bytes - len(suffix.encode("utf-8")))].decode("utf-8", errors="ignore").rstrip() + suffix


def build_brain_handoff(conv_id: str, *, project_dir: Optional[Union[str, Path]] = None, max_bytes: int = DEFAULT_HANDOFF_MAX_BYTES, max_turns: int = DEFAULT_RECENT_TURNS, search_roots: Optional[Sequence[Union[str, Path]]] = None) -> Dict[str, Any]:
    """Build a redacted, <=24 KiB Markdown handoff packet from a local Antigravity brain session."""
    capped_bytes = max(2048, min(HARD_HANDOFF_MAX_BYTES, int(max_bytes)))
    resolved_id, brain_dir = resolve_brain_dir(conv_id, search_roots=search_roots)
    raw_turns, raw_checkpoint, raw_assistant = _extract_turns_and_checkpoint(_read_tail_jsonl_records(_transcript_path(brain_dir)), max_turns=max_turns)
    artifacts, git_section, total_red = _collect_brain_artifacts(brain_dir), _collect_git_handoff_status(project_dir), 0
    sections: List[str] = [f"## Antigravity Session Handoff (`{resolved_id}`)", "", "- Source Transcript: `transcript.jsonl` (tail-windowed; `transcript_full.jsonl` intentionally excluded)", f"- Hard Budget: `<= {capped_bytes}` bytes (redacted via `sanitizer.py`)", ""]
    if git_section:
        clean_git, c_git = _sanitize_block(git_section)
        total_red += c_git
        sections.extend(["### Workspace Git State", clean_git, ""])
    if raw_turns:
        sections.append(f"### Recent User Requests (last {len(raw_turns)})")
        for idx, turn in enumerate(raw_turns, start=1):
            clean_t, c_t = _sanitize_block(turn)
            total_red += c_t
            sections.append(f"{idx}. {(clean_t[:800] + ('...' if len(clean_t) > 800 else '')).replace(chr(10), ' ')}")
        sections.append("")
    if raw_checkpoint or raw_assistant:
        hd, src, lim, trim = ("### Latest Session Checkpoint Summary", raw_checkpoint, max(1500, capped_bytes // 2), "\n[... checkpoint trimmed ...]") if raw_checkpoint else ("### Latest Assistant Progress Note", raw_assistant, 2500, "\n[... progress note trimmed ...]")
        clean_note, c_note = _sanitize_block(src)
        total_red += c_note
        sections.extend([hd, _truncate_utf8(clean_note, lim, trim), ""])
    included_artifacts = [a["name"] for a in artifacts]
    if artifacts:
        sections.extend(["### Session Artifacts", *(f"- `{a['name']}` ({a['size']} bytes)" for a in artifacts)])
        if artifacts[0]["text"]:
            clean_art, c_art = _sanitize_block(artifacts[0]["text"])
            total_red += c_art
            sections.extend(["", f"#### Excerpt: `{artifacts[0]['name']}`", _truncate_utf8(clean_art, min(3500, capped_bytes // 3), "\n[... artifact excerpt trimmed ...]")])
        sections.append("")
    final_md, extra_red = _sanitize_block("\n".join(sections).strip() + "\n")
    final_md = _truncate_utf8(final_md, capped_bytes)
    return {"conversation_id": resolved_id, "brain_dir": str(brain_dir), "handoff_md": final_md, "bytes": len(final_md.encode("utf-8")), "max_bytes": capped_bytes, "redaction_count": total_red + extra_red, "turns_included": len(raw_turns), "artifacts_included": included_artifacts, "has_checkpoint": bool(raw_checkpoint)}
