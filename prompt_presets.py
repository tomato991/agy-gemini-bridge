#!/usr/bin/env python3
"""Lauren Tan (@poteto) Wish-Driven Prompt Harness for agy-gemini-bridge v3.1.0.

Implements Inverse Pyramid wish presets, a ~78-token strict output contract,
conversational filler stripping outside code fences, structured re-ingestion
compaction, and mechanical evidence output linting (pure Python 3 stdlib).
"""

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
_PRESET_HEADER_RE = re.compile(r"^\[POTETO PRESET:\s*([a-z0-9-]+)\]", re.MULTILINE)
_FENCE_LINE_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
_HEADING_RE = re.compile(r"^(#{1,2})\s+(.+?)\s*$")
_FILE_LINE_RE = re.compile(r"(?:^|[\s`(\[])[A-Za-z0-9_./-]+\.[A-Za-z0-9]{1,8}:\d+\b")
_VERIFY_LINE_RE = re.compile(r"(?m)^\s*(?:[-*]\s+|\*\*)?VERIFY\s*:")
_PASS_VERDICT_RE = re.compile(r"\b(?:STAGE-[AB]\s+)?PASS(?:ED)?\b|\bVERDICT\s*:\s*PASS\b", re.IGNORECASE)
_FAIL_VERDICT_RE = re.compile(r"\b(?:FAIL(?:ED)?|BLOCKED|REJECTED)\b", re.IGNORECASE)

_LEADING_FILLER_LINE_RE = re.compile(
    r"^\s*(?:"
    r"(?:sure|certainly|of course|absolutely|definitely|great question|good question|"
    r"happy to help|i'?d be happy to(?: help(?: you)?(?: with that)?)?|"
    r"got it|understood|no problem|you got it)[!.,:]*"
    r"|here(?:'s| is)\s+(?:the|a|an|your)\b[^:\n]{0,80}[:.]"
    r"|below is\s+(?:the|a|an|your)\b[^:\n]{0,80}[:.]"
    r"|let(?:'s| us)\s+(?:dive in|break this down|take a look)[^.\n]*[.:!]?"
    r"|thank(?:s| you)\s+for\s+(?:sharing|asking|providing)[^.\n]*[.:!]?"
    r"|i can help(?: you)?(?: with that)?[.:!]?"
    r")(?:\s+(?:"
    r"(?:sure|certainly|of course|absolutely|definitely|happy to help|"
    r"here(?:'s| is)\s+(?:the|a|an|your)\b[^:\n]{0,80}[:.]|"
    r"below is\s+(?:the|a|an|your)\b[^:\n]{0,80}[:.]|"
    r"let(?:'s| us)\s+(?:dive in|break this down|take a look)[^.\n]*[.:!]?|"
    r"i can help(?: you)?(?: with that)?[.:!]?)"
    r"))*\s*$",
    re.IGNORECASE,
)

_LEADING_FILLER_PREFIX_RE = re.compile(
    r"^\s*(?:sure|certainly|of course|absolutely|great question|got it|understood|no problem)[!.,:]+\s+",
    re.IGNORECASE,
)

_TRAILING_FILLER_SENTENCE = (
    r"(?:hope this helps|i hope this helps|hope that helps|happy coding|good luck|"
    r"let me know if you (?:have any|need anything|would like)[^.!\n]*|"
    r"please let me know if[^.!\n]*|"
    r"feel free to (?:ask|reach out)[^.!\n]*|"
    r"if you (?:have any|need any|want me to)[^.!\n]*|"
    r"don't hesitate to (?:ask|reach out)[^.!\n]*|"
    r"would you like me to[^?\n]*\?)[!.]*"
)

_TRAILING_FILLER_LINE_RE = re.compile(
    r"^\s*" + _TRAILING_FILLER_SENTENCE + r"(?:\s+" + _TRAILING_FILLER_SENTENCE + r")*\s*$",
    re.IGNORECASE,
)

POTETO_PRESETS: Dict[str, Dict[str, Any]] = {
    "wish-plan": {
        "name": "wish-plan",
        "default_task_type": "architecture",
        "description": "Inverse Pyramid design plan: End-State Wish, Anti-Job Constraints, 3 Blind-Spot Questions, and Mechanical Verification Gate.",
        "anti_job_default": (
            "- Do NOT write implementation code yet or invent speculative abstractions.\n"
            "- Do NOT drop existing invariants, backward compatibility, or edge-case guards."
        ),
        "directive_heading": "3 Blind-Spot Questions & Plan",
        "directive_body": (
            "1. State the minimal coherent architecture achieving the End-State Wish.\n"
            "2. Ask up to 3 high-leverage Blind-Spot Questions that could invalidate assumptions or split scope.\n"
            "3. Define explicit file ownership, failure modes, and rollback boundaries."
        ),
        "gate_default": "List exact deterministic test commands, acceptance thresholds, and zero-regression checks.",
        "requires_evidence": False,
    },
    "wish-audit": {
        "name": "wish-audit",
        "default_task_type": "blind-audit",
        "description": "Adversarial P0-P2 code/architecture audit with exact file:line proof and verification gate.",
        "anti_job_default": (
            "- Do NOT summarize unchanged code or issue vague style praise.\n"
            "- Do NOT report unverified guesses; cite exact file:line and symbol for every finding."
        ),
        "directive_heading": "Adversarial P0-P2 Proof",
        "directive_body": (
            "1. Inspect failure modes, concurrency races, boundary conditions, security leaks, and contract drift.\n"
            "2. Rank findings strictly as P0 (blocker/corruption), P1 (functional/contract defect), or P2 (edge-case/perf).\n"
            "3. For each finding provide: severity, exact `file:line` + `symbol`, trigger path, and minimal fix."
        ),
        "gate_default": "Provide `VERIFY:` commands reproducing or validating every P0/P1 claim and a PASS/FAIL verdict.",
        "requires_evidence": True,
    },
    "wish-implement": {
        "name": "wish-implement",
        "default_task_type": "architecture",
        "description": "Wish-driven implementation spec with exact file/contract scope, edge-case guards, and verification gate.",
        "anti_job_default": (
            "- Do NOT expand scope outside owned files or duplicate existing repo helpers.\n"
            "- Do NOT skip error handling, backward compatibility, or isolated unit tests."
        ),
        "directive_heading": "Implementation Contract & Edge Cases",
        "directive_body": (
            "1. Map the End-State Wish directly to exact module interfaces, types, and failure semantics.\n"
            "2. Enumerate boundary inputs, concurrency/locking guarantees, and clean minimal diffs.\n"
            "3. Avoid speculative refactoring unrelated to the wish."
        ),
        "gate_default": "Provide `VERIFY:` unit/integration test commands proving all new contracts and zero regressions.",
        "requires_evidence": True,
    },
    "wish-debug": {
        "name": "wish-debug",
        "default_task_type": "research",
        "description": "Forensic root-cause debug workflow: symptom -> mechanism -> file:line proof -> minimal fix -> verification gate.",
        "anti_job_default": (
            "- Do NOT propose blind retries, broad try/except swallowing, or ungrounded hypotheses.\n"
            "- Do NOT treat symptoms without tracing the underlying state/data/timing cause."
        ),
        "directive_heading": "Root-Cause Evidence Chain",
        "directive_body": (
            "1. State the exact failure mechanism linking observed symptom to root cause.\n"
            "2. Cite the offending `file:line` and `symbol` with exact state/variable values.\n"
            "3. Specify the minimal surgical fix and any sibling call sites sharing the same defect."
        ),
        "gate_default": "Provide a failing-then-passing `VERIFY:` regression command pinning the root cause.",
        "requires_evidence": True,
    },
    "wish-compress": {
        "name": "wish-compress",
        "default_task_type": "wish-compress",
        "description": "Lossless prompt/spec/log compression preserving invariants, numbers, constraints, and verification gates.",
        "anti_job_default": (
            "- Do NOT drop numeric thresholds, file paths, symbol names, edge cases, or acceptance gates.\n"
            "- Do NOT add conversational framing, meta-commentary, or bloated prose."
        ),
        "directive_heading": "Lossless Compression Rules",
        "directive_body": (
            "1. Preserve every hard constraint, invariant, threshold, contract signature, and failure rule.\n"
            "2. Collapse redundant phrasing, duplicate examples, and filler into dense bullet lists.\n"
            "3. Keep verbatim commands and code identifiers intact."
        ),
        "gate_default": "Include `VERIFY:` checklist confirming zero lost invariants, thresholds, or test gates.",
        "requires_evidence": False,
    },
    "wish-patch": {
        "name": "wish-patch",
        "default_task_type": "architecture",
        "description": "Zero-escape AGY_PATCH_V1 anchored patch output contract with anti-lazy-elision enforcement.",
        "anti_job_default": (
            "- Do NOT emit lazy elisions (`# ... existing code`, `// ... existing`, `// rest of function`, `/* ... */`, or bare `...` comment placeholders) in `====REPLACE`.\n"
            "- Do NOT output prose summaries or JSON-escaped diffs outside the `@@AGY_PATCH_V1` envelope.\n"
            "- Do NOT modify files outside the requested target write-set or `.git/`."
        ),
        "directive_heading": "AGY_PATCH_V1 Output Contract (STRICT)",
        "directive_body": (
            "Emit ONLY one raw `AGY_PATCH_V1` envelope (or one fenced block) matching this exact grammar:\n"
            "@@AGY_PATCH_V1 base=<sha_or_HEAD>\n"
            "@@FILE: <rel_path> OP=CREATE|MODIFY|DELETE\n"
            "<<<<SEARCH [symbol=<qualname>]\n"
            "<verbatim original lines; omit SEARCH lines for OP=CREATE>\n"
            "====REPLACE\n"
            "<complete verbatim replacement lines; zero lazy elisions>\n"
            ">>>>END\n"
            "@@END_AGY_PATCH_V1"
        ),
        "gate_default": "Ensure every SEARCH block matches verbatim, REPLACE is complete with zero lazy `# ... existing code` elisions, and end with `VERIFY: <exact test command>`.",
        "requires_evidence": True,
    },
}


def list_presets() -> List[Dict[str, str]]:
    """Return metadata for all supported Poteto wish-driven presets."""
    return [
        {
            "name": spec["name"],
            "description": spec["description"],
            "default_task_type": spec["default_task_type"],
        }
        for spec in POTETO_PRESETS.values()
    ]


def apply_poteto_preset(
    prompt: str,
    preset: Optional[str] = None,
    *,
    compact: bool = True,
    task_type: str = "research",
    context: str = "",
    constraints: str = "",
    verification_gate: str = "",
) -> str:
    """Wrap prompt with Inverse Pyramid Wish structure and/or compact output contract.

    Idempotent across repeated invocations. Skips COMPACT_OUTPUT_FOOTER for creative
    `design-canvas` tasks unless explicitly requested with a non-None `preset`.
    """
    raw_prompt = prompt or ""
    task_norm = (task_type or "research").strip().lower()
    should_append_footer = bool(compact) and (preset is not None or task_norm != "design-canvas")

    if preset is not None:
        if preset not in POTETO_PRESETS:
            raise ValueError(
                f"Unknown Poteto preset {preset!r}; expected one of: {', '.join(POTETO_PRESETS)}"
            )
        spec = POTETO_PRESETS[preset]
        if raw_prompt.lstrip().startswith(f"[POTETO PRESET: {preset}]"):
            if should_append_footer and _FOOTER_MARKER not in raw_prompt:
                return raw_prompt.rstrip() + "\n\n" + COMPACT_OUTPUT_FOOTER
            return raw_prompt

        sections: List[str] = [
            f"[POTETO PRESET: {preset}]",
            f"End-State Wish:\n{raw_prompt.strip()}",
        ]
        if context and context.strip():
            sections.append(f"Context:\n{context.strip()}")
        eff_constraints = constraints.strip() if constraints and constraints.strip() else spec["anti_job_default"]
        sections.append(f"Anti-Job Constraints:\n{eff_constraints}")
        sections.append(f"{spec['directive_heading']}:\n{spec['directive_body']}")
        eff_gate = (
            verification_gate.strip()
            if verification_gate and verification_gate.strip()
            else spec["gate_default"]
        )
        sections.append(f"Mechanical Verification Gate:\n{eff_gate}")
        if should_append_footer and _FOOTER_MARKER not in raw_prompt:
            sections.append(COMPACT_OUTPUT_FOOTER)
        return "\n\n".join(sections)

    parts: List[str] = [raw_prompt.rstrip()] if raw_prompt else []
    if context and context.strip() and "Context:\n" not in raw_prompt:
        parts.append(f"Context:\n{context.strip()}")
    if constraints and constraints.strip() and "Anti-Job Constraints:\n" not in raw_prompt:
        parts.append(f"Anti-Job Constraints:\n{constraints.strip()}")
    if verification_gate and verification_gate.strip() and "Mechanical Verification Gate:\n" not in raw_prompt:
        parts.append(f"Mechanical Verification Gate:\n{verification_gate.strip()}")

    if should_append_footer and _FOOTER_MARKER not in raw_prompt:
        parts.append(COMPACT_OUTPUT_FOOTER)
        return "\n\n".join(p for p in parts if p)

    if len(parts) > 1:
        return "\n\n".join(p for p in parts if p)
    return raw_prompt


def _scan_fences(lines: List[str]) -> Tuple[List[bool], Optional[Tuple[str, int]]]:
    """Scan lines for Markdown code fences, tracking exact fence char and length."""
    in_fence = False
    fence_char = ""
    fence_len = 0
    tagged: List[bool] = []
    for line in lines:
        match = _FENCE_LINE_RE.match(line)
        if match:
            token, rest = match.group(1), match.group(2)
            t_char = token[0]
            t_len = len(token)
            if not in_fence:
                if t_char == "`" and "`" in rest:
                    tagged.append(False)
                    continue
                in_fence = True
                fence_char = t_char
                fence_len = t_len
                tagged.append(True)
                continue
            if t_char == fence_char and t_len >= fence_len and not rest.strip():
                tagged.append(True)
                in_fence = False
                fence_char = ""
                fence_len = 0
                continue
        tagged.append(in_fence)
    unclosed = (fence_char, fence_len) if in_fence else None
    return tagged, unclosed


def _tag_fence_lines(lines: List[str]) -> List[bool]:
    """Return per-line boolean indicating whether line is inside/part of a fenced block."""
    tagged, _ = _scan_fences(lines)
    return tagged


def _unclosed_fence(text: str) -> Optional[Tuple[str, int]]:
    """Return (fence_char, fence_len) if text ends inside an unclosed code fence."""
    if not text:
        return None
    _, unclosed = _scan_fences(text.splitlines())
    return unclosed


def _balance_head_fence(head_part: str, max_len: int) -> str:
    """Trim head_part if needed and close any unclosed Markdown code fence within max_len."""
    if max_len <= 0 or not head_part:
        return ""
    part = head_part[:max_len].rstrip()
    unclosed = _unclosed_fence(part)
    if unclosed is None:
        return part
    closer = "\n" + (unclosed[0] * unclosed[1])
    if len(part) + len(closer) <= max_len:
        return part + closer
    budget = max_len - len(closer)
    if budget <= 0:
        return ""
    trimmed = part[:budget].rstrip()
    unclosed_after = _unclosed_fence(trimmed)
    if unclosed_after is None:
        return trimmed
    closer_after = "\n" + (unclosed_after[0] * unclosed_after[1])
    if len(trimmed) + len(closer_after) <= max_len:
        return trimmed + closer_after
    return ""


def _slice_tail_start(cleaned: str, min_idx: int, tail_chars: int) -> int:
    """Compute a line-aligned tail start index in cleaned for tail_chars."""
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
    """Reopen/close fences on tail slice from cleaned[raw_tail_idx:] within max_len."""
    if max_len <= 0 or raw_tail_idx >= len(cleaned):
        return ""
    part = cleaned[raw_tail_idx:]
    prefix_unclosed = _unclosed_fence(cleaned[:raw_tail_idx])
    opener = (prefix_unclosed[0] * prefix_unclosed[1]) + "\n" if prefix_unclosed else ""
    candidate = opener + part
    tail_unclosed = _unclosed_fence(candidate)
    closer = ("\n" + (tail_unclosed[0] * tail_unclosed[1])) if tail_unclosed else ""
    if len(candidate) + len(closer) <= max_len:
        return candidate + closer
    inner_budget = max_len - len(opener) - len(closer)
    if inner_budget <= 0:
        return ""
    new_start = _slice_tail_start(cleaned, raw_tail_idx, inner_budget)
    if new_start >= len(cleaned):
        return ""
    part2 = cleaned[new_start:]
    prefix2 = _unclosed_fence(cleaned[:new_start])
    opener2 = (prefix2[0] * prefix2[1]) + "\n" if prefix2 else ""
    cand2 = opener2 + part2
    tail2 = _unclosed_fence(cand2)
    closer2 = ("\n" + (tail2[0] * tail2[1])) if tail2 else ""
    if len(cand2) + len(closer2) <= max_len:
        return cand2 + closer2
    return ""


def strip_conversational_filler(text: str) -> Tuple[str, int]:
    """Strip leading and trailing conversational filler outside fenced code blocks."""
    raw = text or ""
    if not raw:
        return "", 0

    lines = raw.splitlines()
    fenced = _tag_fence_lines(lines)

    start = 0
    end = len(lines)

    while start < end:
        if fenced[start]:
            break
        line = lines[start]
        if not line.strip():
            start += 1
            continue
        if _LEADING_FILLER_LINE_RE.match(line):
            start += 1
            continue
        prefixed = _LEADING_FILLER_PREFIX_RE.sub("", line, count=1)
        if prefixed != line and prefixed.strip():
            lines[start] = prefixed
        break

    while end > start:
        idx = end - 1
        if fenced[idx]:
            break
        line = lines[idx]
        if not line.strip() or _TRAILING_FILLER_LINE_RE.match(line):
            end -= 1
            continue
        break

    cleaned = "\n".join(lines[start:end])
    if not cleaned.strip() and raw.strip():
        # Safety: if everything was treated as filler, return original text
        return raw, 0
    removed = max(0, len(raw) - len(cleaned))
    if removed == 0:
        return raw, 0
    return cleaned, removed


def _extract_headings(text: str) -> List[str]:
    lines = text.splitlines()
    fenced = _tag_fence_lines(lines)
    headings: List[str] = []
    for idx, line in enumerate(lines):
        if fenced[idx]:
            continue
        match = _HEADING_RE.match(line)
        if match:
            headings.append(f"{match.group(1)} {match.group(2)}")
    return headings


def compact_for_agy_reingest(
    result_text: str,
    result_path: Optional[str] = None,
    *,
    max_chars: int = 6000,
    mode: str = "structured_digest",
) -> Dict[str, Any]:
    """Compact verbose bridge output for AGY re-ingestion while preserving archive pointer."""
    raw = result_text or ""
    original_chars = len(raw)
    mode_norm = (mode or "structured_digest").strip().lower()
    if mode_norm not in ("full", "structured_digest", "truncate"):
        raise ValueError(f"Unsupported reingest compaction mode: {mode!r}")

    cleaned, filler_removed = strip_conversational_filler(raw)
    headings = _extract_headings(cleaned)

    if mode_norm == "full" or len(cleaned) <= int(max_chars):
        return {
            "text": cleaned,
            "compacted": False,
            "original_chars": original_chars,
            "compacted_chars": len(cleaned),
            "saved_chars": max(0, original_chars - len(cleaned)),
            "headings": headings,
            "filler_chars_removed": filler_removed,
        }

    limit = max(120, int(max_chars))
    if result_path:
        footer = f"\n\n[Full output archived at {result_path}]"
    else:
        footer = "\n\n[Output compacted; request include_full_text=true for full text]"

    def _fmt_omission(n: int, short: bool = False) -> str:
        if short:
            return f"\n\n... [{n} omitted] ...\n\n"
        return f"\n\n... [{n} chars omitted; see headings & archive] ...\n\n"

    index_block = ""
    if headings and mode_norm == "structured_digest":
        heading_lines = [f"- {h}" for h in headings[:24]]
        index_block = "[HEADINGS INDEX]\n" + "\n".join(heading_lines) + "\n\n"

    head_chars = 2400
    tail_chars = 1200
    short_omission = False
    omission_probe = _fmt_omission(len(cleaned), short=False)
    if len(omission_probe) + len(footer) > limit:
        short_omission = True
        omission_probe = _fmt_omission(len(cleaned), short=True)
        index_block = ""

    overhead = len(index_block) + len(omission_probe) + len(footer)
    if head_chars + tail_chars + overhead > limit:
        if len(index_block) > limit // 4 or overhead >= limit:
            index_block = ""
            overhead = len(omission_probe) + len(footer)
        avail = max(0, limit - overhead)
        head_chars = (avail * 2) // 3
        tail_chars = avail - head_chars

    head_part = _balance_head_fence(cleaned[:head_chars], head_chars) if head_chars > 0 else ""

    if tail_chars > 0:
        raw_tail_idx = _slice_tail_start(cleaned, len(head_part), tail_chars)
        tail_part = _balance_tail_fence(cleaned, raw_tail_idx, tail_chars)
    else:
        tail_part = ""

    omitted_chars = max(0, len(cleaned) - len(head_part) - len(tail_part))
    omission = _fmt_omission(omitted_chars, short=short_omission)
    compacted_text = f"{index_block}{head_part}{omission}{tail_part}{footer}"

    if len(compacted_text) > limit and index_block:
        index_block = ""
        compacted_text = f"{head_part}{omission}{tail_part}{footer}"

    if len(compacted_text) > limit:
        avail2 = max(0, limit - len(omission_probe) - len(footer))
        h2 = (avail2 * 2) // 3
        t2 = avail2 - h2
        head_part = _balance_head_fence(head_part, h2)
        if t2 > 0:
            raw_tail_idx2 = _slice_tail_start(cleaned, len(head_part), t2)
            tail_part = _balance_tail_fence(cleaned, raw_tail_idx2, t2)
        else:
            tail_part = ""
        omitted_chars = max(0, len(cleaned) - len(head_part) - len(tail_part))
        omission = _fmt_omission(omitted_chars, short=short_omission)
        compacted_text = f"{head_part}{omission}{tail_part}{footer}"

    return {
        "text": compacted_text,
        "compacted": True,
        "original_chars": original_chars,
        "compacted_chars": len(compacted_text),
        "saved_chars": max(0, original_chars - len(compacted_text)),
        "headings": headings,
        "filler_chars_removed": filler_removed,
    }


def lint_evidence_output(
    text: str,
    *,
    preset: Optional[str] = None,
) -> Dict[str, Any]:
    """Check whether output meets mechanical evidence and verification gate rules."""
    raw = text or ""
    has_file_line = bool(_FILE_LINE_RE.search(raw))
    has_verify_line = bool(_VERIFY_LINE_RE.search(raw))
    has_pass = bool(_PASS_VERDICT_RE.search(raw))
    has_fail = bool(_FAIL_VERDICT_RE.search(raw))
    is_pass_verdict = bool(has_pass and not has_fail)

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

    return {
        "has_file_line": has_file_line,
        "has_verify_line": has_verify_line,
        "is_pass_verdict": is_pass_verdict,
        "passed": passed,
        "warnings": warnings,
    }
