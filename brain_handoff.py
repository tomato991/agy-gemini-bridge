#!/usr/bin/env python3
"""Sanitized, size-bounded Antigravity brain session handoff extractor."""
from __future__ import annotations

import contextlib, json, os, re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union
from _bridge_util import _run_git
from sanitizer import is_binary_bytes, is_excluded_rel_path, redact_text

DEFAULT_HANDOFF_MAX_BYTES, HARD_HANDOFF_MAX_BYTES, DEFAULT_TAIL_READ_BYTES, DEFAULT_RECENT_TURNS = 16384, 24576, 524288, 6
_CONV_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_HOST_ABS_PATH_RE = re.compile(r"(?:(?:/home|/Users|/tmp|/var|/opt|/etc|/root|/public)/[^\s`'\")\]>}]+|[A-Za-z]:\\[^\s`'\")\]>}]+)")
_USER_REQ_RE, _SUMMARY_RE = re.compile(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>", re.I), re.compile(r"<summary>\s*([\s\S]*?)\s*</summary>", re.I)
_EXTRACT_KEYS = ("text", "content", "message", "prompt", "userInput", "response", "parts", "items")

class BrainHandoffError(RuntimeError):
    """Fail-closed exception for brain handoff extraction errors."""

def default_brain_roots() -> List[Path]:
    env_r = os.environ.get("AGY_BRAIN_ROOTS", "").strip()
    return [Path(p).expanduser().resolve() for p in (env_r.split(os.pathsep) if env_r else ("~/.gemini/antigravity-cli/brain", "~/.gemini/antigravity/brain")) if p.strip()]

def _activity_mtime(bd: Path) -> float:
    with contextlib.suppress(OSError):
        if (tp := bd / ".system_generated/logs/transcript.jsonl").is_file():
            return tp.stat().st_mtime
        return max([bd.stat().st_mtime, *(c.stat().st_mtime for c in bd.iterdir() if c.is_file() and c.suffix.lower() == ".md")])
    return 0.0

def resolve_brain_dir(conv_id: str, *, search_roots: Optional[Sequence[Union[str, Path]]] = None) -> Tuple[str, Path]:
    """Resolve 'latest' or a named brain session directory within search_roots."""
    if not (clean := (conv_id or "").strip()):
        raise BrainHandoffError("Conversation ID must not be empty.")
    if clean.lower() != "latest" and (not _CONV_ID_RE.match(clean) or ".." in clean or "/" in clean or "\\" in clean):
        raise BrainHandoffError(f"Invalid conversation ID {conv_id!r}.")
    roots = [Path(r).expanduser().resolve() for r in search_roots] if search_roots is not None else default_brain_roots()
    if clean.lower() == "latest":
        cands = []
        for root in roots:
            if root.is_dir():
                with contextlib.suppress(OSError):
                    cands.extend((_activity_mtime(c), c.name, c.resolve()) for c in root.iterdir() if c.is_dir() and not c.name.startswith(".") and _CONV_ID_RE.match(c.name) and ((c / ".system_generated/logs/transcript.jsonl").is_file() or any(f.is_file() and f.suffix.lower() == ".md" for f in c.iterdir())))
        if not cands:
            raise BrainHandoffError(f"No Antigravity brain sessions found under: {', '.join(str(r) for r in roots)}")
        best = max(cands, key=lambda x: x[0])
        return best[1], best[2]
    for root in roots:
        if root.is_dir():
            cand = (root / clean).resolve()
            with contextlib.suppress(ValueError):
                cand.relative_to(root)
                if cand.is_dir():
                    return clean, cand
    raise BrainHandoffError(f"Conversation directory {clean!r} not found.")

def _extract_strings(obj: Any, max_depth: int = 4) -> List[str]:
    if max_depth < 0 or obj is None:
        return []
    if isinstance(obj, str):
        return [obj] if obj.strip() else []
    if isinstance(obj, list):
        return [s for item in obj[:20] for s in _extract_strings(item, max_depth - 1)]
    return [s for k in _EXTRACT_KEYS if k in obj for s in _extract_strings(obj[k], max_depth - 1)] if isinstance(obj, dict) else []

def _sanitize_block(text: str) -> Tuple[str, int]:
    red, cnt = redact_text(text)
    return _HOST_ABS_PATH_RE.sub("<REDACTED_HOST_PATH>", red), cnt

def _trunc(text: str, max_b: int, suffix: str = "\n\n[... truncated to fit handoff budget ...]\n") -> str:
    enc = text.encode("utf-8")
    return text if len(enc) <= max_b else enc[: max(0, max_b - len(suffix.encode("utf-8")))].decode("utf-8", errors="ignore").rstrip() + suffix

def _collect_git_status(project_dir: Optional[Union[str, Path]]) -> str:
    if not project_dir or not (p := Path(project_dir).expanduser().resolve()).is_dir():
        return ""
    with contextlib.suppress(Exception):
        if (br := _run_git(p, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=5)).returncode != 0:
            return ""
        st = ["?? [EXCLUDED_SENSITIVE_FILE]" if is_excluded_rel_path(ln[3:].strip() if len(ln) > 3 else ln.strip())[0] else ln for ln in (_run_git(p, ["status", "--short"], timeout=5).stdout or "").splitlines() if ln.strip()]
        df = (_run_git(p, ["diff", "--stat"], timeout=5).stdout or "").strip()
        return "\n".join([f"- Branch: `{(br.stdout or '').strip()}`", *(("- Working Tree (`git status --short`):", "```text\n" + "\n".join(st[:40]) + "\n```") if st else ()), *(("- Diff Stat (`git diff --stat`):", "```text\n" + "\n".join(df.splitlines()[:30]) + "\n```") if df else ())])
    return ""

def build_brain_handoff(conv_id: str, *, project_dir: Optional[Union[str, Path]] = None, max_bytes: int = DEFAULT_HANDOFF_MAX_BYTES, max_turns: int = DEFAULT_RECENT_TURNS, search_roots: Optional[Sequence[Union[str, Path]]] = None) -> Dict[str, Any]:
    """Build a redacted, <=24 KiB Markdown handoff packet from a local Antigravity brain session."""
    capped, (resolved_id, brain_dir), records = max(2048, min(HARD_HANDOFF_MAX_BYTES, int(max_bytes))), resolve_brain_dir(conv_id, search_roots=search_roots), []
    if (tp := brain_dir / ".system_generated/logs/transcript.jsonl").is_file():
        off = max(0, tp.stat().st_size - max(8192, DEFAULT_TAIL_READ_BYTES))
        with open(tp, "rb") as fh:
            if off > 0:
                fh.seek(off)
                fh.readline()
            raw_b = fh.read()
        for ln in raw_b.decode("utf-8", errors="replace").splitlines():
            if (s := ln.strip()).startswith("{"):
                with contextlib.suppress(json.JSONDecodeError):
                    if isinstance(obj := json.loads(s), dict):
                        records.append(obj)
    turns, ckpt, asst = [], "", ""
    for rec in records:
        rt = str(rec.get("type") or rec.get("role") or rec.get("kind") or "").lower()
        if not (joined := "\n".join(_extract_strings(rec))).strip():
            continue
        if "<summary>" in joined and "</summary>" in joined and (ms := _SUMMARY_RE.search(joined)) and ms.group(1).strip():
            ckpt = ms.group(1).strip()
        if reqs := [r.strip() for r in _USER_REQ_RE.findall(joined) if r.strip()]:
            for r in reqs:
                if not turns or turns[-1] != r:
                    turns.append(r)
        elif rt in ("user", "user_input", "human", "user_message") and not (cl := joined.strip()).startswith("<CONTEXT_SUMMARY>"):
            if not turns or turns[-1] != cl:
                turns.append(cl)
        elif rt in ("assistant", "model", "planner_response", "response") and len(cl := joined.strip()) >= 20 and not cl.startswith("{"):
            asst = cl
    raw_turns, artifacts = turns[-max(1, int(max_turns)) :], []
    with contextlib.suppress(OSError):
        for fp in sorted((c for c in brain_dir.iterdir() if c.is_file() and not c.name.startswith(".") and c.suffix.lower() in (".md", ".txt") and not is_excluded_rel_path(c.name)[0]), key=lambda p: p.stat().st_mtime, reverse=True)[:5]:
            with contextlib.suppress(OSError):
                if not is_binary_bytes((rb := fp.read_bytes())[:4096]):
                    artifacts.append({"name": fp.name, "size": len(rb), "text": rb.decode("utf-8", errors="replace").strip()})
    total_red, sections = 0, [f"## Antigravity Session Handoff (`{resolved_id}`)", "", "- Source Transcript: `transcript.jsonl` (tail-windowed; `transcript_full.jsonl` intentionally excluded)", f"- Hard Budget: `<= {capped}` bytes (redacted via `sanitizer.py`)", ""]
    def _add(title: str, body: str) -> None:
        nonlocal total_red
        cl, c = _sanitize_block(body)
        total_red += c
        sections.extend([title, cl, ""])
    if gs := _collect_git_status(project_dir):
        _add("### Workspace Git State", gs)
    if raw_turns:
        _add(f"### Recent User Requests (last {len(raw_turns)})", "\n".join(f"{i}. {(t[:800] + ('...' if len(t) > 800 else '')).replace(chr(10), ' ')}" for i, t in enumerate(raw_turns, 1)))
    if ckpt or asst:
        hd, src, lim, tr = ("### Latest Session Checkpoint Summary", ckpt, max(1500, capped // 2), "\n[... checkpoint trimmed ...]") if ckpt else ("### Latest Assistant Progress Note", asst, 2500, "\n[... progress note trimmed ...]")
        _add(hd, _trunc(src, lim, tr))
    if artifacts:
        sections.extend(["### Session Artifacts", *(f"- `{a['name']}` ({a['size']} bytes)" for a in artifacts)])
        if artifacts[0]["text"]:
            _add(f"\n#### Excerpt: `{artifacts[0]['name']}`", _trunc(artifacts[0]["text"], min(3500, capped // 3), "\n[... artifact excerpt trimmed ...]"))
        else:
            sections.append("")
    final_md, extra_red = _sanitize_block("\n".join(sections).strip() + "\n")
    final_md = _trunc(final_md, capped)
    return {"conversation_id": resolved_id, "brain_dir": str(brain_dir), "handoff_md": final_md, "bytes": len(final_md.encode("utf-8")), "max_bytes": capped, "redaction_count": total_red + extra_red, "turns_included": len(raw_turns), "artifacts_included": [a["name"] for a in artifacts], "has_checkpoint": bool(ckpt)}


def build_structured_handoff_template(
    *,
    goal: str,
    project_dir: Optional[Union[str, Path]] = None,
    decisions: Optional[Sequence[str]] = None,
    verified_gates: Optional[Sequence[str]] = None,
    open_next_steps: Optional[Sequence[str]] = None,
    cached_digest_refs: Optional[Sequence[str]] = None,
    max_bytes: int = DEFAULT_HANDOFF_MAX_BYTES,
) -> Dict[str, Any]:
    """Build a deterministic, <=40K-token-safe structured state handoff card (Wave 11 W11-2)."""
    import hashlib
    capped = max(2048, min(HARD_HANDOFF_MAX_BYTES, int(max_bytes)))
    mod_files: List[Dict[str, str]] = []
    branch_name = ""
    if project_dir and (p := Path(project_dir).expanduser().resolve()).is_dir():
        with contextlib.suppress(Exception):
            br = _run_git(p, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=5)
            if br.returncode == 0:
                branch_name = (br.stdout or "").strip()
            st = _run_git(p, ["status", "--short"], timeout=5)
            if st.returncode == 0:
                for ln in (st.stdout or "").splitlines()[:40]:
                    if len(ln) < 4:
                        continue
                    code, rel = ln[:2].strip(), ln[3:].strip().strip('"')
                    if is_excluded_rel_path(rel)[0]:
                        mod_files.append({"status": code, "path": "[EXCLUDED_SENSITIVE_FILE]", "sha256": ""})
                        continue
                    fp = p / rel
                    sha = ""
                    if fp.is_file():
                        with contextlib.suppress(OSError):
                            sha = hashlib.sha256(fp.read_bytes()).hexdigest()[:12]
                    mod_files.append({"status": code, "path": rel, "sha256": sha})

    lines = [
        "## Structured Handoff State (Wave 11)",
        "",
        f"- **Active Goal**: {goal.strip()[:600]}",
    ]
    if branch_name:
        lines.append(f"- **Branch**: `{branch_name}`")
    if mod_files:
        lines.extend(["", "### Modified Files (SHA-256)"])
        for mf in mod_files:
            sfx = f" (`sha={mf['sha256']}`)" if mf["sha256"] else ""
            lines.append(f"- `{mf['status']}` `{mf['path']}`{sfx}")
    if decisions:
        lines.extend(["", "### Key Decisions", *(f"- {str(d).strip()[:240]}" for d in decisions[:15] if str(d).strip())])
    if verified_gates:
        lines.extend(["", "### Verified Gates", *(f"- {str(g).strip()[:240]}" for g in verified_gates[:15] if str(g).strip())])
    if open_next_steps:
        lines.extend(["", "### Open Next Steps", *(f"- {str(s).strip()[:240]}" for s in open_next_steps[:15] if str(s).strip())])
    if cached_digest_refs:
        lines.extend(["", "### Cached Digest Refs", *(f"- `{str(r).strip()[:160]}`" for r in cached_digest_refs[:20] if str(r).strip())])

    raw_md = "\n".join(lines).strip() + "\n"
    clean_md, red_cnt = _sanitize_block(raw_md)
    clean_md = _trunc(clean_md, capped)
    return {
        "schema_version": "1.0",
        "handoff_md": clean_md,
        "bytes": len(clean_md.encode("utf-8")),
        "max_bytes": capped,
        "redaction_count": red_cnt,
        "branch": branch_name,
        "modified_files_count": len(mod_files),
    }
