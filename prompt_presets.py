#!/usr/bin/env python3
"""Lauren Tan (@poteto) Wish-Driven Prompt Harness for agy-gemini-bridge v3.1.0."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

COMPACT_OUTPUT_FOOTER = (
    "OUTPUT CONTRACT (STRICT):\n"
    "- Lead with the verdict or answer in 1 line; zero greetings, filler, or recap.\n"
    "- Cite every code claim with exact `file:line` and `symbol`.\n"
    "- Use terse bullets or minimal unified diffs only; skip restating known context.\n"
    "- End with `VERIFY: <exact runnable command(s)>` and expected pass signal."
)

_FOOTER_MARKER = "OUTPUT CONTRACT (STRICT):"
_FENCE_LINE_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
_HEADING_RE = re.compile(r"^(#{1,2})\s+(.+?)\s*$")
_FILE_LINE_RE = re.compile(r"(?:^|[\s`(\[])[A-Za-z0-9_./-]+\.[A-Za-z0-9]{1,8}:\d+\b")
_VERIFY_LINE_RE = re.compile(r"(?m)^\s*(?:[-*]\s+|\*\*)?VERIFY\s*:")
_PASS_VERDICT_RE = re.compile(r"\b(?:STAGE-[AB]\s+)?PASS(?:ED)?\b|\bVERDICT\s*:\s*PASS\b", re.IGNORECASE)
_FAIL_VERDICT_RE = re.compile(r"\b(?:FAIL(?:ED)?|BLOCKED|REJECTED)\b", re.IGNORECASE)

_LEADING_CLAUSE = (
    r"(?:sure|certainly|of course|absolutely|definitely|great question|good question|"
    r"happy to help|i'?d be happy to(?: help(?: you)?(?: with that)?)?|got it|understood|no problem|you got it)[!.,:]*"
    r"|here(?:'s| is)\s+(?:the|a|an|your)\b[^:\n]{0,80}[:.]"
    r"|below is\s+(?:the|a|an|your)\b[^:\n]{0,80}[:.]"
    r"|let(?:'s| us)\s+(?:dive in|break this down|take a look)[^.\n]*[.:!]?"
    r"|thank(?:s| you)\s+for\s+(?:sharing|asking|providing)[^.\n]*[.:!]?"
    r"|i can help(?: you)?(?: with that)?[.:!]?"
)
_LEADING_FILLER_LINE_RE = re.compile(rf"^\s*(?:{_LEADING_CLAUSE})(?:\s+(?:{_LEADING_CLAUSE}))*\s*$", re.IGNORECASE)
_LEADING_FILLER_PREFIX_RE = re.compile(r"^\s*(?:sure|certainly|of course|absolutely|great question|got it|understood|no problem)[!.,:]+\s+", re.IGNORECASE)
_TRAILING_CLAUSE = (
    r"(?:hope this helps|i hope this helps|hope that helps|happy coding|good luck|"
    r"let me know if you (?:have any|need anything|would like)[^.!\n]*|please let me know if[^.!\n]*|"
    r"feel free to (?:ask|reach out)[^.!\n]*|if you (?:have any|need any|want me to)[^.!\n]*|"
    r"don't hesitate to (?:ask|reach out)[^.!\n]*|would you like me to[^?\n]*\?)[!.]*"
)
_TRAILING_FILLER_LINE_RE = re.compile(rf"^\s*{_TRAILING_CLAUSE}(?:\s+{_TRAILING_CLAUSE})*\s*$", re.IGNORECASE)

_PRESET_ROWS: Tuple[Tuple[str, str, str, str, str, str, str, bool], ...] = (
    (
        "wish-plan", "architecture",
        "Inverse Pyramid design plan: End-State Wish, Anti-Job Constraints, 3 Blind-Spot Questions, and Mechanical Verification Gate.",
        "- Do NOT write implementation code yet or invent speculative abstractions.\n- Do NOT drop existing invariants, backward compatibility, or edge-case guards.",
        "3 Blind-Spot Questions & Plan",
        "1. State the minimal coherent architecture achieving the End-State Wish.\n2. Ask up to 3 high-leverage Blind-Spot Questions that could invalidate assumptions or split scope.\n3. Define explicit file ownership, failure modes, and rollback boundaries.",
        "List exact deterministic test commands, acceptance thresholds, and zero-regression checks.", False,
    ),
    (
        "wish-audit", "blind-audit",
        "Adversarial P0-P2 code/architecture audit with exact file:line proof and verification gate.",
        "- Do NOT summarize unchanged code or issue vague style praise.\n- Do NOT report unverified guesses; cite exact file:line and symbol for every finding.",
        "Adversarial P0-P2 Proof",
        "1. Inspect failure modes, concurrency races, boundary conditions, security leaks, and contract drift.\n2. Rank findings strictly as P0 (blocker/corruption), P1 (functional/contract defect), or P2 (edge-case/perf).\n3. For each finding provide: severity, exact `file:line` + `symbol`, trigger path, and minimal fix.",
        "Provide `VERIFY:` commands reproducing or validating every P0/P1 claim and a PASS/FAIL verdict.", True,
    ),
    (
        "wish-implement", "architecture",
        "Wish-driven implementation spec with exact file/contract scope, edge-case guards, and verification gate.",
        "- Do NOT expand scope outside owned files or duplicate existing repo helpers.\n- Do NOT skip error handling, backward compatibility, or isolated unit tests.",
        "Implementation Contract & Edge Cases",
        "1. Map the End-State Wish directly to exact module interfaces, types, and failure semantics.\n2. Enumerate boundary inputs, concurrency/locking guarantees, and clean minimal diffs.\n3. Avoid speculative refactoring unrelated to the wish.",
        "Provide `VERIFY:` unit/integration test commands proving all new contracts and zero regressions.", True,
    ),
    (
        "wish-debug", "research",
        "Forensic root-cause debug workflow: symptom -> mechanism -> file:line proof -> minimal fix -> verification gate.",
        "- Do NOT propose blind retries, broad try/except swallowing, or ungrounded hypotheses.\n- Do NOT treat symptoms without tracing the underlying state/data/timing cause.",
        "Root-Cause Evidence Chain",
        "1. State the exact failure mechanism linking observed symptom to root cause.\n2. Cite the offending `file:line` and `symbol` with exact state/variable values.\n3. Specify the minimal surgical fix and any sibling call sites sharing the same defect.",
        "Provide a failing-then-passing `VERIFY:` regression command pinning the root cause.", True,
    ),
    (
        "wish-compress", "wish-compress",
        "Lossless prompt/spec/log compression preserving invariants, numbers, constraints, and verification gates.",
        "- Do NOT drop numeric thresholds, file paths, symbol names, edge cases, or acceptance gates.\n- Do NOT add conversational framing, meta-commentary, or bloated prose.",
        "Lossless Compression Rules",
        "1. Preserve every hard constraint, invariant, threshold, contract signature, and failure rule.\n2. Collapse redundant phrasing, duplicate examples, and filler into dense bullet lists.\n3. Keep verbatim commands and code identifiers intact.",
        "Include `VERIFY:` checklist confirming zero lost invariants, thresholds, or test gates.", False,
    ),
    (
        "wish-patch", "architecture",
        "Zero-escape AGY_PATCH_V1 anchored patch output contract with anti-lazy-elision enforcement.",
        "- Do NOT emit lazy elisions (`# ... existing code`, `// ... existing`, `// rest of function`, `/* ... */`, or bare `...` comment placeholders) in `====REPLACE`.\n- Do NOT output prose summaries or JSON-escaped diffs outside the `@@AGY_PATCH_V1` envelope.\n- Do NOT modify files outside the requested target write-set or `.git/`.",
        "AGY_PATCH_V1 Output Contract (STRICT)",
        "Emit ONLY one raw `AGY_PATCH_V1` envelope (or one fenced block) matching this exact grammar:\n@@AGY_PATCH_V1 base=<sha_or_HEAD>\n@@FILE: <rel_path> OP=CREATE|MODIFY|DELETE\n<<<<SEARCH [symbol=<qualname>]\n<verbatim original lines; omit SEARCH lines for OP=CREATE>\n====REPLACE\n<complete verbatim replacement lines; zero lazy elisions>\n>>>>END\n@@END_AGY_PATCH_V1",
        "Ensure every SEARCH block matches verbatim, REPLACE is complete with zero lazy `# ... existing code` elisions, and end with `VERIFY: <exact test command>`.", True,
    ),
)

POTETO_PRESETS: Dict[str, Dict[str, Any]] = {
    row[0]: {
        "name": row[0], "default_task_type": row[1], "description": row[2], "anti_job_default": row[3],
        "directive_heading": row[4], "directive_body": row[5], "gate_default": row[6], "requires_evidence": row[7],
    }
    for row in _PRESET_ROWS
}


def list_presets() -> List[Dict[str, str]]:
    """Return metadata for all supported Poteto wish-driven presets."""
    return [{"name": s["name"], "description": s["description"], "default_task_type": s["default_task_type"]} for s in POTETO_PRESETS.values()]


def apply_poteto_preset(prompt: str, preset: Optional[str] = None, *, compact: bool = True, task_type: str = "research", context: str = "", constraints: str = "", verification_gate: str = "") -> str:
    """Wrap prompt with Inverse Pyramid Wish structure and/or compact output contract."""
    raw_prompt = prompt or ""
    should_append_footer = bool(compact) and (preset is not None or (task_type or "research").strip().lower() != "design-canvas")
    if preset is not None:
        if preset not in POTETO_PRESETS:
            raise ValueError(f"Unknown Poteto preset {preset!r}; expected one of: {', '.join(POTETO_PRESETS)}")
        spec = POTETO_PRESETS[preset]
        if raw_prompt.lstrip().startswith(f"[POTETO PRESET: {preset}]"):
            return raw_prompt.rstrip() + "\n\n" + COMPACT_OUTPUT_FOOTER if (should_append_footer and _FOOTER_MARKER not in raw_prompt) else raw_prompt
        sections = [f"[POTETO PRESET: {preset}]", f"End-State Wish:\n{raw_prompt.strip()}"]
        if context and context.strip():
            sections.append(f"Context:\n{context.strip()}")
        sections.extend([
            f"Anti-Job Constraints:\n{constraints.strip() if constraints and constraints.strip() else spec['anti_job_default']}",
            f"{spec['directive_heading']}:\n{spec['directive_body']}",
            f"Mechanical Verification Gate:\n{verification_gate.strip() if verification_gate and verification_gate.strip() else spec['gate_default']}",
        ])
        if should_append_footer and _FOOTER_MARKER not in raw_prompt:
            sections.append(COMPACT_OUTPUT_FOOTER)
        return "\n\n".join(sections)
    parts: List[str] = [raw_prompt.rstrip()] if raw_prompt else []
    for label, val in (("Context", context), ("Anti-Job Constraints", constraints), ("Mechanical Verification Gate", verification_gate)):
        if val and val.strip() and f"{label}:\n" not in raw_prompt:
            parts.append(f"{label}:\n{val.strip()}")
    if should_append_footer and _FOOTER_MARKER not in raw_prompt:
        parts.append(COMPACT_OUTPUT_FOOTER)
        return "\n\n".join(p for p in parts if p)
    return "\n\n".join(p for p in parts if p) if len(parts) > 1 else raw_prompt


def _scan_fences(lines: List[str]) -> Tuple[List[bool], Optional[Tuple[str, int]]]:
    in_fence, fence_char, fence_len, tagged = False, "", 0, []
    for line in lines:
        match = _FENCE_LINE_RE.match(line)
        if match:
            token, rest = match.group(1), match.group(2)
            t_char, t_len = token[0], len(token)
            if not in_fence:
                if t_char == "`" and "`" in rest:
                    tagged.append(False)
                    continue
                in_fence, fence_char, fence_len = True, t_char, t_len
                tagged.append(True)
                continue
            if t_char == fence_char and t_len >= fence_len and not rest.strip():
                tagged.append(True)
                in_fence, fence_char, fence_len = False, "", 0
                continue
        tagged.append(in_fence)
    return tagged, ((fence_char, fence_len) if in_fence else None)


def _tag_fence_lines(lines: List[str]) -> List[bool]:
    return _scan_fences(lines)[0]


def _unclosed_fence(text: str) -> Optional[Tuple[str, int]]:
    return _scan_fences(text.splitlines())[1] if text else None


def _balance_head_fence(head_part: str, max_len: int) -> str:
    if max_len <= 0 or not head_part:
        return ""
    part = head_part[:max_len].rstrip()
    for _ in range(2):
        unclosed = _unclosed_fence(part)
        if unclosed is None:
            return part
        closer = "\n" + (unclosed[0] * unclosed[1])
        if len(part) + len(closer) <= max_len:
            return part + closer
        budget = max_len - len(closer)
        if budget <= 0:
            return ""
        part = part[:budget].rstrip()
    return ""


def _slice_tail_start(cleaned: str, min_idx: int, tail_chars: int) -> int:
    if tail_chars <= 0:
        return len(cleaned)
    raw_idx = max(min_idx, len(cleaned) - tail_chars)
    if 0 < raw_idx < len(cleaned) and cleaned[raw_idx - 1] != "\n":
        nl = cleaned.find("\n", raw_idx)
        if nl != -1 and nl + 1 < len(cleaned):
            raw_idx = nl + 1
    while raw_idx < len(cleaned) and cleaned[raw_idx] in (" ", "\t", "\n", "\r"):
        raw_idx += 1
    return raw_idx


def _balance_tail_fence(cleaned: str, raw_tail_idx: int, max_len: int) -> str:
    if max_len <= 0 or raw_tail_idx >= len(cleaned):
        return ""
    idx = raw_tail_idx
    for _ in range(2):
        prefix = _unclosed_fence(cleaned[:idx])
        opener = (prefix[0] * prefix[1]) + "\n" if prefix else ""
        cand = opener + cleaned[idx:]
        tail = _unclosed_fence(cand)
        closer = ("\n" + (tail[0] * tail[1])) if tail else ""
        if len(cand) + len(closer) <= max_len:
            return cand + closer
        inner_budget = max_len - len(opener) - len(closer)
        if inner_budget <= 0:
            return ""
        idx = _slice_tail_start(cleaned, raw_tail_idx, inner_budget)
        if idx >= len(cleaned):
            return ""
    return ""


def strip_conversational_filler(text: str) -> Tuple[str, int]:
    """Strip leading and trailing conversational filler outside fenced code blocks."""
    raw = text or ""
    if not raw:
        return "", 0
    lines = raw.splitlines()
    fenced = _tag_fence_lines(lines)
    start, end = 0, len(lines)
    while start < end and not fenced[start]:
        line = lines[start]
        if not line.strip() or _LEADING_FILLER_LINE_RE.match(line):
            start += 1
            continue
        prefixed = _LEADING_FILLER_PREFIX_RE.sub("", line, count=1)
        if prefixed != line and prefixed.strip():
            lines[start] = prefixed
        break
    while end > start and not fenced[end - 1]:
        line = lines[end - 1]
        if not line.strip() or _TRAILING_FILLER_LINE_RE.match(line):
            end -= 1
            continue
        break
    cleaned = "\n".join(lines[start:end])
    if not cleaned.strip() and raw.strip():
        return raw, 0
    removed = max(0, len(raw) - len(cleaned))
    return (raw, 0) if removed == 0 else (cleaned, removed)


def _extract_headings(text: str) -> List[str]:
    lines = text.splitlines()
    fenced = _tag_fence_lines(lines)
    return [f"{m.group(1)} {m.group(2)}" for i, ln in enumerate(lines) if not fenced[i] for m in (_HEADING_RE.match(ln),) if m]


def compact_for_agy_reingest(result_text: str, result_path: Optional[str] = None, *, max_chars: int = 6000, mode: str = "structured_digest") -> Dict[str, Any]:
    """Compact verbose bridge output for AGY re-ingestion while preserving archive pointer."""
    raw = result_text or ""
    original_chars, mode_norm = len(raw), (mode or "structured_digest").strip().lower()
    if mode_norm not in ("full", "structured_digest", "truncate"):
        raise ValueError(f"Unsupported reingest compaction mode: {mode!r}")
    cleaned, filler_removed = strip_conversational_filler(raw)
    headings = _extract_headings(cleaned)
    if mode_norm == "full" or len(cleaned) <= int(max_chars):
        return {"text": cleaned, "compacted": False, "original_chars": original_chars, "compacted_chars": len(cleaned), "saved_chars": max(0, original_chars - len(cleaned)), "headings": headings, "filler_chars_removed": filler_removed}
    limit = max(120, int(max_chars))
    footer = f"\n\n[Full output archived at {result_path}]" if result_path else "\n\n[Output compacted; request include_full_text=true for full text]"
    fmt_omit = lambda n, short=False: f"\n\n... [{n} omitted] ...\n\n" if short else f"\n\n... [{n} chars omitted; see headings & archive] ...\n\n"
    index_block = ("[HEADINGS INDEX]\n" + "\n".join(f"- {h}" for h in headings[:24]) + "\n\n") if headings and mode_norm == "structured_digest" else ""
    omission_probe = fmt_omit(len(cleaned), short=False)
    short_omit = len(omission_probe) + len(footer) > limit
    if short_omit:
        omission_probe, index_block = fmt_omit(len(cleaned), short=True), ""
    overhead = len(index_block) + len(omission_probe) + len(footer)
    head_chars, tail_chars = 2400, 1200
    if head_chars + tail_chars + overhead > limit:
        if len(index_block) > limit // 4 or overhead >= limit:
            index_block, overhead = "", len(omission_probe) + len(footer)
        avail = max(0, limit - overhead)
        head_chars = (avail * 2) // 3
        tail_chars = avail - head_chars
    head_part = _balance_head_fence(cleaned[:head_chars], head_chars) if head_chars > 0 else ""
    tail_part = _balance_tail_fence(cleaned, _slice_tail_start(cleaned, len(head_part), tail_chars), tail_chars) if tail_chars > 0 else ""
    compacted_text = f"{index_block}{head_part}{fmt_omit(max(0, len(cleaned) - len(head_part) - len(tail_part)), short=short_omit)}{tail_part}{footer}"
    if len(compacted_text) > limit and index_block:
        compacted_text = compacted_text[len(index_block) :]
    if len(compacted_text) > limit:
        avail2 = max(0, limit - len(omission_probe) - len(footer))
        h2, t2 = (avail2 * 2) // 3, avail2 - ((avail2 * 2) // 3)
        head_part = _balance_head_fence(head_part, h2)
        tail_part = _balance_tail_fence(cleaned, _slice_tail_start(cleaned, len(head_part), t2), t2) if t2 > 0 else ""
        compacted_text = f"{head_part}{fmt_omit(max(0, len(cleaned) - len(head_part) - len(tail_part)), short=short_omit)}{tail_part}{footer}"
    return {"text": compacted_text, "compacted": True, "original_chars": original_chars, "compacted_chars": len(compacted_text), "saved_chars": max(0, original_chars - len(compacted_text)), "headings": headings, "filler_chars_removed": filler_removed}


def lint_evidence_output(text: str, *, preset: Optional[str] = None) -> Dict[str, Any]:
    """Check whether output meets mechanical evidence and verification gate rules."""
    raw = text or ""
    has_file_line = bool(_FILE_LINE_RE.search(raw))
    has_verify_line = bool(_VERIFY_LINE_RE.search(raw))
    is_pass_verdict = bool(_PASS_VERDICT_RE.search(raw) and not _FAIL_VERDICT_RE.search(raw))
    warnings: List[str] = []
    if not raw.strip():
        warnings.append("Output text is empty.")
    if not has_file_line:
        warnings.append("Missing exact file:line citation.")
    if not has_verify_line:
        warnings.append("Missing VERIFY: runnable verification command line.")
    if preset in ("wish-plan", "wish-compress"):
        passed = bool(raw.strip()) and has_verify_line
    elif preset == "wish-patch":
        has_envelope = "@@AGY_PATCH_V1" in raw and "@@END_AGY_PATCH_V1" in raw
        if not has_envelope:
            warnings.append("Missing AGY_PATCH_V1 envelope markers.")
        passed = bool(raw.strip()) and has_envelope
    else:
        passed = bool(raw.strip()) and has_file_line and has_verify_line
    return {"has_file_line": has_file_line, "has_verify_line": has_verify_line, "is_pass_verdict": is_pass_verdict, "passed": passed, "warnings": warnings}
