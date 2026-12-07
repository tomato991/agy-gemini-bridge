#!/usr/bin/env python3
"""Lauren Tan (@poteto) Wish-Driven Prompt Harness for agy-gemini-bridge v3.1.0."""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

COMPACT_OUTPUT_FOOTER = (
    "OUTPUT CONTRACT (STRICT):\n- Lead with the verdict or answer in 1 line; zero greetings, filler, or recap.\n"
    "- Cite every code claim with exact `file:line` and `symbol`.\n- Use terse bullets or minimal unified diffs only; skip restating known context.\n"
    "- End with `VERIFY: <exact runnable command(s)>` and expected pass signal."
)
_FOOTER_MARKER = "OUTPUT CONTRACT (STRICT):"
_FENCE_LINE_RE, _HEADING_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$"), re.compile(r"^(#{1,2})\s+(.+?)\s*$")
_FILE_LINE_RE = re.compile(r"(?:^|[\s`(\[])[A-Za-z0-9_./-]+\.[A-Za-z0-9]{1,8}:\d+\b")
_VERIFY_LINE_RE, _PASS_RE, _FAIL_RE = re.compile(r"(?m)^\s*(?:[-*]\s+|\*\*)?VERIFY\s*:"), re.compile(r"\b(?:STAGE-[AB]\s+)?PASS(?:ED)?\b|\bVERDICT\s*:\s*PASS\b", re.I), re.compile(r"\b(?:FAIL(?:ED)?|BLOCKED|REJECTED)\b", re.I)

_LEAD_C = r"(?:sure|certainly|of course|absolutely|definitely|great question|good question|happy to help|i'?d be happy to(?: help(?: you)?(?: with that)?)?|got it|understood|no problem|you got it)[!.,:]*|here(?:'s| is)\s+(?:the|a|an|your)\b[^:\n]{0,80}[:.]|below is\s+(?:the|a|an|your)\b[^:\n]{0,80}[:.]|let(?:'s| us)\s+(?:dive in|break this down|take a look)[^.\n]*[.:!]?|thank(?:s| you)\s+for\s+(?:sharing|asking|providing)[^.\n]*[.:!]?|i can help(?: you)?(?: with that)?[.:!]?"
_LEADING_LINE_RE = re.compile(rf"^\s*(?:{_LEAD_C})(?:\s+(?:{_LEAD_C}))*\s*$", re.I)
_LEADING_PFX_RE = re.compile(r"^\s*(?:sure|certainly|of course|absolutely|great question|got it|understood|no problem)[!.,:]+\s+", re.I)
_TRAIL_C = r"(?:hope this helps|i hope this helps|hope that helps|happy coding|good luck|let me know if you (?:have any|need anything|would like)[^.!\n]*|please let me know if[^.!\n]*|feel free to (?:ask|reach out)[^.!\n]*|if you (?:have any|need any|want me to)[^.!\n]*|don't hesitate to (?:ask|reach out)[^.!\n]*|would you like me to[^?\n]*\?)[!.]*"
_TRAILING_LINE_RE = re.compile(rf"^\s*{_TRAIL_C}(?:\s+{_TRAIL_C})*\s*$", re.I)

_PRESET_ROWS: Tuple[Tuple[str, str, str, str, str, str, str, bool], ...] = (
    ("wish-plan", "architecture", "Inverse Pyramid design plan: End-State Wish, Anti-Job Constraints, 3 Blind-Spot Questions, and Mechanical Verification Gate.", "- Do NOT write implementation code yet or invent speculative abstractions.\n- Do NOT drop existing invariants, backward compatibility, or edge-case guards.", "3 Blind-Spot Questions & Plan", "1. State the minimal coherent architecture achieving the End-State Wish.\n2. Ask up to 3 high-leverage Blind-Spot Questions that could invalidate assumptions or split scope.\n3. Define explicit file ownership, failure modes, and rollback boundaries.", "List exact deterministic test commands, acceptance thresholds, and zero-regression checks.", False),
    ("wish-audit", "blind-audit", "Adversarial P0-P2 code/architecture audit with exact file:line proof and verification gate.", "- Do NOT summarize unchanged code or issue vague style praise.\n- Do NOT report unverified guesses; cite exact file:line and symbol for every finding.", "Adversarial P0-P2 Proof", "1. Inspect failure modes, concurrency races, boundary conditions, security leaks, and contract drift.\n2. Rank findings strictly as P0 (blocker/corruption), P1 (functional/contract defect), or P2 (edge-case/perf).\n3. For each finding provide: severity, exact `file:line` + `symbol`, trigger path, and minimal fix.", "Provide `VERIFY:` commands reproducing or validating every P0/P1 claim and a PASS/FAIL verdict.", True),
    ("wish-implement", "architecture", "Wish-driven implementation spec with exact file/contract scope, edge-case guards, and verification gate.", "- Do NOT expand scope outside owned files or duplicate existing repo helpers.\n- Do NOT skip error handling, backward compatibility, or isolated unit tests.", "Implementation Contract & Edge Cases", "1. Map the End-State Wish directly to exact module interfaces, types, and failure semantics.\n2. Enumerate boundary inputs, concurrency/locking guarantees, and clean minimal diffs.\n3. Avoid speculative refactoring unrelated to the wish.", "Provide `VERIFY:` unit/integration test commands proving all new contracts and zero regressions.", True),
    ("wish-debug", "research", "Forensic root-cause debug workflow: symptom -> mechanism -> file:line proof -> minimal fix -> verification gate.", "- Do NOT propose blind retries, broad try/except swallowing, or ungrounded hypotheses.\n- Do NOT treat symptoms without tracing the underlying state/data/timing cause.", "Root-Cause Evidence Chain", "1. State the exact failure mechanism linking observed symptom to root cause.\n2. Cite the offending `file:line` and `symbol` with exact state/variable values.\n3. Specify the minimal surgical fix and any sibling call sites sharing the same defect.", "Provide a failing-then-passing `VERIFY:` regression command pinning the root cause.", True),
    ("wish-compress", "wish-compress", "Lossless prompt/spec/log compression preserving invariants, numbers, constraints, and verification gates.", "- Do NOT drop numeric thresholds, file paths, symbol names, edge cases, or acceptance gates.\n- Do NOT add conversational framing, meta-commentary, or bloated prose.", "Lossless Compression Rules", "1. Preserve every hard constraint, invariant, threshold, contract signature, and failure rule.\n2. Collapse redundant phrasing, duplicate examples, and filler into dense bullet lists.\n3. Keep verbatim commands and code identifiers intact.", "Include `VERIFY:` checklist confirming zero lost invariants, thresholds, or test gates.", False),
    ("wish-patch", "architecture", "Zero-escape AGY_PATCH_V1 anchored patch output contract with anti-lazy-elision enforcement.", "- Do NOT emit lazy elisions (`# ... existing code`, `// ... existing`, `// rest of function`, `/* ... */`, or bare `...` comment placeholders) in `====REPLACE`.\n- Do NOT output prose summaries or JSON-escaped diffs outside the `@@AGY_PATCH_V1` envelope.\n- Do NOT modify files outside the requested target write-set or `.git/`.", "AGY_PATCH_V1 Output Contract (STRICT)", "Emit ONLY one raw `AGY_PATCH_V1` envelope (or one fenced block) matching this exact grammar:\n@@AGY_PATCH_V1 base=<sha_or_HEAD>\n@@FILE: <rel_path> OP=CREATE|MODIFY|DELETE\n<<<<SEARCH [symbol=<qualname>]\n<verbatim original lines; omit SEARCH lines for OP=CREATE>\n====REPLACE\n<complete verbatim replacement lines; zero lazy elisions>\n>>>>END\n@@END_AGY_PATCH_V1", "Ensure every SEARCH block matches verbatim, REPLACE is complete with zero lazy `# ... existing code` elisions, and end with `VERIFY: <exact test command>`.", True),
)
POTETO_PRESETS: Dict[str, Dict[str, Any]] = {r[0]: dict(zip(("name", "default_task_type", "description", "anti_job_default", "directive_heading", "directive_body", "gate_default", "requires_evidence"), r)) for r in _PRESET_ROWS}


def list_presets() -> List[Dict[str, str]]:
    """Return metadata for all supported Poteto wish-driven presets."""
    return [{k: s[k] for k in ("name", "description", "default_task_type")} for s in POTETO_PRESETS.values()]


def apply_poteto_preset(prompt: str, preset: Optional[str] = None, *, compact: bool = True, task_type: str = "research", context: str = "", constraints: str = "", verification_gate: str = "") -> str:
    """Wrap prompt with Inverse Pyramid Wish structure and/or compact output contract."""
    raw = prompt or ""
    add_footer = bool(compact) and (preset is not None or (task_type or "research").strip().lower() != "design-canvas") and _FOOTER_MARKER not in raw
    if preset is not None:
        if preset not in POTETO_PRESETS:
            raise ValueError(f"Unknown Poteto preset {preset!r}; expected one of: {', '.join(POTETO_PRESETS)}")
        spec = POTETO_PRESETS[preset]
        if raw.lstrip().startswith(f"[POTETO PRESET: {preset}]"):
            return f"{raw.rstrip()}\n\n{COMPACT_OUTPUT_FOOTER}" if add_footer else raw
        secs = [f"[POTETO PRESET: {preset}]", f"End-State Wish:\n{raw.strip()}", *((f"Context:\n{context.strip()}",) if context and context.strip() else ()), f"Anti-Job Constraints:\n{constraints.strip() if constraints and constraints.strip() else spec['anti_job_default']}", f"{spec['directive_heading']}:\n{spec['directive_body']}", f"Mechanical Verification Gate:\n{verification_gate.strip() if verification_gate and verification_gate.strip() else spec['gate_default']}", *((COMPACT_OUTPUT_FOOTER,) if add_footer else ())]
        return "\n\n".join(secs)
    parts = ([raw.rstrip()] if raw else []) + [f"{lbl}:\n{val.strip()}" for lbl, val in (("Context", context), ("Anti-Job Constraints", constraints), ("Mechanical Verification Gate", verification_gate)) if val and val.strip() and f"{lbl}:\n" not in raw]
    if add_footer:
        parts.append(COMPACT_OUTPUT_FOOTER)
    return "\n\n".join(p for p in parts if p) if (add_footer or len(parts) > 1) else raw


def _scan_fences(lines: List[str]) -> Tuple[List[bool], Optional[Tuple[str, int]]]:
    in_f, fc, fl, tagged = False, "", 0, []
    for line in lines:
        if m := _FENCE_LINE_RE.match(line):
            tc, tl, rest = m.group(1)[0], len(m.group(1)), m.group(2)
            if not in_f and not (tc == "`" and "`" in rest):
                in_f, fc, fl = True, tc, tl
                tagged.append(True)
                continue
            if in_f and tc == fc and tl >= fl and not rest.strip():
                tagged.append(True)
                in_f, fc, fl = False, "", 0
                continue
        tagged.append(in_f)
    return tagged, ((fc, fl) if in_f else None)


def _tag_fence_lines(lines: List[str]) -> List[bool]:
    return _scan_fences(lines)[0]


def _slice_tail_start(cleaned: str, min_idx: int, tail_chars: int) -> int:
    if tail_chars <= 0:
        return len(cleaned)
    idx = max(min_idx, len(cleaned) - tail_chars)
    if 0 < idx < len(cleaned) and cleaned[idx - 1] != "\n" and (nl := cleaned.find("\n", idx)) != -1 and nl + 1 < len(cleaned):
        idx = nl + 1
    while idx < len(cleaned) and cleaned[idx] in (" ", "\t", "\n", "\r"):
        idx += 1
    return idx


def _balance_fence_slice(text: str, max_len: int, *, tail_start: Optional[int] = None) -> str:
    if max_len <= 0 or not text or (tail_start is not None and tail_start >= len(text)):
        return ""
    part, idx = (text[:max_len].rstrip() if tail_start is None else ""), (tail_start or 0)
    for _ in range(2):
        if tail_start is None:
            if not (u := _scan_fences(part.splitlines())[1]):
                return part
            closer = "\n" + (u[0] * u[1])
            if len(part) + len(closer) <= max_len:
                return part + closer
            if (b := max_len - len(closer)) <= 0:
                return ""
            part = part[:b].rstrip()
        else:
            pfx = _scan_fences(text[:idx].splitlines())[1] if idx > 0 else None
            opener = (pfx[0] * pfx[1]) + "\n" if pfx else ""
            cand = opener + text[idx:]
            tail = _scan_fences(cand.splitlines())[1]
            closer = ("\n" + (tail[0] * tail[1])) if tail else ""
            if len(cand) + len(closer) <= max_len:
                return cand + closer
            if (inner := max_len - len(opener) - len(closer)) <= 0 or (idx := _slice_tail_start(text, tail_start, inner)) >= len(text):
                return ""
    return ""


def strip_conversational_filler(text: str) -> Tuple[str, int]:
    """Strip leading and trailing conversational filler outside fenced code blocks."""
    if not (raw := text or ""):
        return "", 0
    lines = raw.splitlines()
    fenced, start, end = _tag_fence_lines(lines), 0, len(lines)
    while start < end and not fenced[start]:
        if not lines[start].strip() or _LEADING_LINE_RE.match(lines[start]):
            start += 1
            continue
        if (pfx := _LEADING_PFX_RE.sub("", lines[start], count=1)) != lines[start] and pfx.strip():
            lines[start] = pfx
        break
    while end > start and not fenced[end - 1] and (not lines[end - 1].strip() or _TRAILING_LINE_RE.match(lines[end - 1])):
        end -= 1
    cleaned = "\n".join(lines[start:end])
    return (raw, 0) if (not cleaned.strip() and raw.strip()) or len(raw) <= len(cleaned) else (cleaned, len(raw) - len(cleaned))


def compact_for_agy_reingest(result_text: str, result_path: Optional[str] = None, *, max_chars: int = 6000, mode: str = "structured_digest") -> Dict[str, Any]:
    """Compact verbose bridge output for AGY re-ingestion while preserving archive pointer."""
    raw, mode_norm = result_text or "", (mode or "structured_digest").strip().lower()
    if mode_norm not in ("full", "structured_digest", "truncate"):
        raise ValueError(f"Unsupported reingest compaction mode: {mode!r}")
    cleaned, filler_rem = strip_conversational_filler(raw)
    c_lines = cleaned.splitlines()
    headings = [f"{m.group(1)} {m.group(2)}" for i, ln in enumerate(c_lines) if not _tag_fence_lines(c_lines)[i] for m in (_HEADING_RE.match(ln),) if m]
    if mode_norm == "full" or len(cleaned) <= int(max_chars):
        return {"text": cleaned, "compacted": False, "original_chars": len(raw), "compacted_chars": len(cleaned), "saved_chars": max(0, len(raw) - len(cleaned)), "headings": headings, "filler_chars_removed": filler_rem}
    limit, footer = max(120, int(max_chars)), f"\n\n[Full output archived at {result_path}]" if result_path else "\n\n[Output compacted; request include_full_text=true for full text]"
    fmt_o = lambda n, short=False: f"\n\n... [{n} omitted] ...\n\n" if short else f"\n\n... [{n} chars omitted; see headings & archive] ...\n\n"
    idx_blk = ("[HEADINGS INDEX]\n" + "\n".join(f"- {h}" for h in headings[:24]) + "\n\n") if headings and mode_norm == "structured_digest" else ""
    short_o = len(fmt_o(len(cleaned))) + len(footer) > limit
    if short_o:
        idx_blk = ""
    probe = fmt_o(len(cleaned), short_o)
    overhead = len(idx_blk) + len(probe) + len(footer)
    if (h_ch := 2400) + (t_ch := 1200) + overhead > limit:
        if len(idx_blk) > limit // 4 or overhead >= limit:
            idx_blk, overhead = "", len(probe) + len(footer)
        avail = max(0, limit - overhead)
        h_ch, t_ch = (avail * 2) // 3, avail - ((avail * 2) // 3)
    head_p, tail_p, compacted = cleaned[:h_ch], "", ""
    for pass_i in (0, 1):
        head_p = _balance_fence_slice(head_p, h_ch) if h_ch > 0 else ""
        tail_p = _balance_fence_slice(cleaned, t_ch, tail_start=_slice_tail_start(cleaned, len(head_p), t_ch)) if t_ch > 0 else ""
        compacted = f"{idx_blk}{head_p}{fmt_o(max(0, len(cleaned) - len(head_p) - len(tail_p)), short_o)}{tail_p}{footer}"
        if len(compacted) > limit and idx_blk:
            idx_blk, compacted = "", compacted[len(idx_blk) :]
        if len(compacted) <= limit or pass_i == 1:
            break
        avail2 = max(0, limit - len(probe) - len(footer))
        h_ch, t_ch = (avail2 * 2) // 3, avail2 - ((avail2 * 2) // 3)
    return {"text": compacted, "compacted": True, "original_chars": len(raw), "compacted_chars": len(compacted), "saved_chars": max(0, len(raw) - len(compacted)), "headings": headings, "filler_chars_removed": filler_rem}


def lint_evidence_output(text: str, *, preset: Optional[str] = None) -> Dict[str, Any]:
    """Check whether output meets mechanical evidence and verification gate rules."""
    raw = text or ""
    has_fl, has_vl, is_pass = bool(_FILE_LINE_RE.search(raw)), bool(_VERIFY_LINE_RE.search(raw)), bool(_PASS_RE.search(raw) and not _FAIL_RE.search(raw))
    warnings = [msg for cond, msg in ((not raw.strip(), "Output text is empty."), (not has_fl, "Missing exact file:line citation."), (not has_vl, "Missing VERIFY: runnable verification command line.")) if cond]
    if preset in ("wish-plan", "wish-compress"):
        passed = bool(raw.strip()) and has_vl
    elif preset == "wish-patch":
        if not (has_env := "@@AGY_PATCH_V1" in raw and "@@END_AGY_PATCH_V1" in raw):
            warnings.append("Missing AGY_PATCH_V1 envelope markers.")
        passed = bool(raw.strip()) and has_env
    else:
        passed = bool(raw.strip()) and has_fl and has_vl
    return {"has_file_line": has_fl, "has_verify_line": has_vl, "is_pass_verdict": is_pass, "passed": passed, "warnings": warnings}
