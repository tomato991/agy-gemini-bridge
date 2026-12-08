#!/usr/bin/env python3
"""Zero-LLM deterministic terminal and test log compactor.

Adapted under the MIT License from mingzi206-gh/GemBridge v0.8.0
(`gateway/verify_and_compact.py`, `gateway/code_tools.py`, `gateway/exec_policy.py`).
Pure Python 3.8+ standard library only, zero external dependencies.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Set, Tuple

MAX_COMPACT_OUTPUT_CHARS = 4000

_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_ANSI_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ANSI_OTHER_RE = re.compile(r"\x1b(?:[@-Z\\-_]|[()][A-Za-z0-9])")

_PYTEST_PASS_RE = re.compile(r"(?m)^=+ .*passed.* in [0-9.]+s =+$")
_PYTEST_FAIL_RE = re.compile(r"(?m)^=+ .*(?:failed|error).* in [0-9.]+s =+$")
_PYTEST_FAILED_LINE_RE = re.compile(r"(?m)^FAILED\s+\S+::\S+")
_PYTEST_SECTION_RE = re.compile(r"^_{3,}\s+.+\s+_{3,}$")
_PYTEST_SUMMARY_HDR_RE = re.compile(r"^=+ .*(failed|error|passed).* =+$", re.I)
_PYTEST_PASS_KEEP_RE = re.compile(r"\b(passed|skipped|xfailed|xpassed|warnings? summary|no tests ran)\b", re.I)

_GO_LINE_RE = re.compile(r"(?m)^(ok|\?|FAIL)\s+\S+\s+([0-9.]+s|\(cached\))")
_CARGO_HDR_RE = re.compile(r"(?m)^\s*(Compiling|Checking|Finished)\s+\S+")
_CARGO_ERR_RE = re.compile(r"(?m)^error(\[E\d+\])?:")
_UNITTEST_RAN_RE = re.compile(r"(?m)^Ran \d+ tests? in [0-9.]+s$")
_TSC_ERR_RE = re.compile(r"(?m)error TS\d+:")
_NPM_STATUS_RE = re.compile(r"(?m)^\s*(FAIL|PASS)\s+\S+")
_NPM_ERR_RE = re.compile(r"(?m)^npm (?:warn|ERR!)")

_GENERIC_SIGNAL_RE = re.compile(
    r"(error|exception|failed|traceback|assertion|fatal|denied|refused|cannot|invalid)",
    re.I,
)

_PURE_SLEEP_PATTERNS: Tuple[re.Pattern, ...] = (
    re.compile(
        r"^(?:start-sleep|sleep)\s+(?:-(?:seconds|s|milliseconds|m)\s+)?\d+(?:\.\d+)?(?:\s*[smhd])?\s*$",
        re.I,
    ),
    re.compile(
        r"^timeout(?:\.exe)?\s+(?:/t\s+\d+|\d+)(?:\s+/nobreak)?(?:\s*(?:>\s*(?:nul|/dev/null)|2>&1))*\s*$",
        re.I,
    ),
    re.compile(
        r"^ping(?:\.exe)?\s+(?:(?:-n|-c)\s+\d+\s+(?:127\.0\.0\.1|localhost|::1)|(?:127\.0\.0\.1|localhost|::1)\s+(?:-n|-c)\s+\d+)"
        r"\s*(?:>\s*(?:nul|/dev/null)(?:\s*2>&1)?|2>&1\s*>\s*(?:nul|/dev/null))\s*$",
        re.I,
    ),
)
_PURE_PY_SLEEP_RE = re.compile(
    r"^(?:&\s*)?[\"']?(?:python|python3|py)(?:\.exe)?[\"']?\s+-c\s+[\"']\s*import\s+time\s*;\s*time\.sleep\(\s*\d+(?:\.\d+)?\s*\)\s*[\"']\s*$",
    re.I,
)


def strip_ansi(text: str) -> str:
    """Strip ANSI/VT100 escape sequences and normalize CRLF/CR overwrites."""
    if not text:
        return ""
    out = text
    if "\x1b" in out:
        out = _ANSI_OSC_RE.sub("", out)
        out = _ANSI_CSI_RE.sub("", out)
        out = _ANSI_OTHER_RE.sub("", out)
    if "\r" in out:
        out = out.replace("\r\n", "\n")
        if "\r" in out:
            cleaned_lines: List[str] = []
            for line in out.split("\n"):
                if "\r" in line:
                    parts = [p for p in line.split("\r") if p != ""]
                    cleaned_lines.append(parts[-1] if parts else "")
                else:
                    cleaned_lines.append(line)
            out = "\n".join(cleaned_lines)
    return out


def _clean_lines(raw: str) -> List[str]:
    if not raw:
        return []
    cleaned = strip_ansi(raw)
    return [ln.rstrip() for ln in cleaned.split("\n")]


def _detect_framework(tool: str, combined: str) -> str:
    t = (tool or "").strip().lower()
    if (
        t == "pytest"
        or "=== test session starts ===" in combined
        or _PYTEST_PASS_RE.search(combined)
        or _PYTEST_FAIL_RE.search(combined)
        or _PYTEST_FAILED_LINE_RE.search(combined)
    ):
        return "pytest"
    if t == "go_test" or _GO_LINE_RE.search(combined) or "--- FAIL:" in combined:
        return "go_test"
    if t in ("cargo", "cargo_check", "cargo_test") or _CARGO_HDR_RE.search(combined) or _CARGO_ERR_RE.search(combined):
        return "cargo"
    if t == "unittest" or _UNITTEST_RAN_RE.search(combined):
        return "unittest"
    if t == "tsc" or _TSC_ERR_RE.search(combined):
        return "tsc"
    if t in ("npm", "npm_test", "bun_test") or _NPM_STATUS_RE.search(combined) or _NPM_ERR_RE.search(combined):
        return "npm"
    return "generic"


def _join_bounded(lines: List[str], max_chars: int) -> str:
    out: List[str] = []
    total = 0
    marker = " ... [compacted] ... "
    for ln in lines:
        add = len(ln) + (1 if out else 0)
        if total + add > max_chars:
            rem = max_chars - total - (1 if out else 0)
            if rem > 60:
                avail = rem - len(marker)
                head_len = avail // 2
                tail_len = avail - head_len
                out.append(ln[:head_len] + marker + ln[-tail_len:])
            elif rem > 40:
                out.append(ln[: rem - 16] + "... [compacted]")
            break
        out.append(ln)
        total += add
    return "\n".join(out).strip()


def _compact_pytest(lines: List[str], exit_code: int, max_chars: int) -> str:
    non_empty = [ln for ln in lines if ln.strip()]
    if not non_empty:
        return ""
    if exit_code == 0:
        kept = [
            ln
            for ln in non_empty
            if _PYTEST_PASS_KEEP_RE.search(ln) and not ln.lstrip().startswith("collecting ")
        ]
        if not kept:
            kept = non_empty[-4:]
        return _join_bounded(kept[-6:], max_chars)

    kept_fail: List[str] = []
    in_short_summary = False
    for ln in non_empty:
        s = ln.strip()
        if s.startswith("collecting ") or "site-packages" in s or "_pytest" in s:
            if not s.startswith(("FAILED ", "ERROR ")):
                continue
        if "short test summary info" in s.lower():
            in_short_summary = True
            kept_fail.append(ln)
            continue
        if in_short_summary:
            kept_fail.append(ln)
            continue
        if (
            s.startswith(("FAILED ", "ERROR ", "E   ", "AssertionError", ">       "))
            or _PYTEST_SECTION_RE.match(s)
            or re.search(r"\.py:\d+:", s)
            or _PYTEST_SUMMARY_HDR_RE.match(s)
        ):
            kept_fail.append(ln)
    if not kept_fail:
        filtered = [
            ln
            for ln in non_empty
            if not ln.strip().startswith("collecting ")
            and "site-packages" not in ln
            and "_pytest" not in ln
        ]
        kept_fail = (filtered or non_empty)[-30:]
    return _join_bounded(kept_fail, max_chars)


def _compact_unittest(lines: List[str], exit_code: int, max_chars: int) -> str:
    non_empty = [ln for ln in lines if ln.strip()]
    if not non_empty:
        return ""
    if exit_code == 0:
        kept = [ln for ln in non_empty if re.match(r"^(Ran \d+ tests?|OK\b)", ln.strip())]
        return _join_bounded(kept or non_empty[-4:], max_chars)

    kept_fail: List[str] = []
    for ln in non_empty:
        s = ln.strip()
        if (
            s.startswith(("FAIL:", "ERROR:", "FAILED ", "AssertionError", "ValueError", "TypeError", "RuntimeError", "Ran "))
            or (s.startswith('File "') and "unittest" not in s and "site-packages" not in s)
            or re.match(r"^[A-Za-z_][A-Za-z0-9_]*Error:", s)
        ):
            kept_fail.append(ln)
    if not kept_fail:
        kept_fail = non_empty[-30:]
    return _join_bounded(kept_fail, max_chars)


def _compact_go_test(lines: List[str], exit_code: int, max_chars: int) -> str:
    non_empty = [ln for ln in lines if ln.strip()]
    if not non_empty:
        return ""
    if exit_code == 0:
        kept = [ln for ln in non_empty if ln.startswith(("ok", "PASS", "?"))]
        return _join_bounded(kept or non_empty[-6:], max_chars)

    kept_fail = [
        ln
        for ln in non_empty
        if ln.lstrip().startswith(("--- FAIL:", "FAIL", "panic:", "Error:"))
        or re.search(r"\.go:\d+:", ln)
    ]
    return _join_bounded(kept_fail or non_empty[-30:], max_chars)


def _compact_cargo(lines: List[str], exit_code: int, max_chars: int) -> str:
    non_empty = [ln for ln in lines if ln.strip()]
    if not non_empty:
        return ""
    if exit_code == 0:
        kept = [ln for ln in non_empty if ln.lstrip().startswith(("Finished", "test result:", "warning:"))]
        return _join_bounded(kept[-8:] or non_empty[-5:], max_chars)

    kept_fail: List[str] = []
    for ln in non_empty:
        s = ln.lstrip()
        if s.startswith(("Compiling ", "Checking ", "Downloading ", "Downloaded ", "Updating ", "Fresh ")):
            continue
        if s.startswith(("error", "-->", "|", "=", "test ", "failures:", "thread ")) or re.match(r"^\d+\s*\|", s):
            kept_fail.append(ln)
    return _join_bounded(kept_fail or non_empty[-35:], max_chars)


def _compact_tsc_or_npm(lines: List[str], exit_code: int, max_chars: int) -> str:
    non_empty = [ln for ln in lines if ln.strip()]
    if not non_empty:
        return ""
    if exit_code == 0:
        kept = [ln for ln in non_empty if not ln.lstrip().startswith(("> ", "npm warn", "npm notice"))]
        return _join_bounded(kept[-8:] or non_empty[-4:], max_chars)

    kept_fail: List[str] = []
    for ln in non_empty:
        s = ln.strip()
        if s.startswith(("> ", "npm warn", "npm notice")):
            continue
        if (
            "error TS" in s
            or s.startswith(
                (
                    "FAIL ",
                    "\u2715",
                    "\u00d7",
                    "AssertionError",
                    "Expected",
                    "Received",
                    "Error:",
                    "TypeError:",
                    "ReferenceError:",
                    "Test Files",
                    "Tests ",
                    "npm ERR!",
                )
            )
            or re.search(r"\.(ts|tsx|js|jsx|mjs|cjs)[:(]\d+", s)
        ):
            kept_fail.append(ln)
    return _join_bounded(kept_fail or non_empty[-35:], max_chars)


def _compact_generic(lines: List[str], exit_code: int, max_chars: int) -> str:
    non_empty = [ln for ln in lines if ln.strip()]
    if not non_empty:
        return ""
    if exit_code == 0:
        return _join_bounded(non_empty[-10:], min(max_chars, 1600))

    selected_idx: Set[int] = set()
    for idx, ln in enumerate(non_empty):
        if _GENERIC_SIGNAL_RE.search(ln):
            for k in range(max(0, idx - 1), min(len(non_empty), idx + 2)):
                selected_idx.add(k)
    for idx in range(max(0, len(non_empty) - 10), len(non_empty)):
        selected_idx.add(idx)
    kept = [non_empty[i] for i in sorted(selected_idx)]
    return _join_bounded(kept, max_chars)


def compact_command_output(
    stdout: str,
    stderr: str = "",
    *,
    tool: str = "",
    exit_code: int = 1,
    max_chars: int = MAX_COMPACT_OUTPUT_CHARS,
) -> Dict[str, Any]:
    """Distill verbose test/build output into a high-signal deterministic summary."""
    out_s = stdout or ""
    err_s = stderr or ""
    combined_parts = [p for p in (out_s.strip(), err_s.strip()) if p]
    combined = "\n".join(combined_parts)
    orig_len = len(combined)
    cap = max(300, min(16000, int(max_chars or MAX_COMPACT_OUTPUT_CHARS)))
    clean_combined = strip_ansi(combined)
    fw = _detect_framework(tool, clean_combined)

    if orig_len == 0:
        return {
            "compacted": False,
            "summary": "",
            "original_chars": 0,
            "compacted_chars": 0,
            "saved_pct": 0.0,
            "framework": fw,
        }

    lines = [ln.rstrip() for ln in clean_combined.split("\n")]
    if fw == "pytest":
        summary = _compact_pytest(lines, exit_code, cap)
    elif fw == "unittest":
        summary = _compact_unittest(lines, exit_code, cap)
    elif fw == "go_test":
        summary = _compact_go_test(lines, exit_code, cap)
    elif fw == "cargo":
        summary = _compact_cargo(lines, exit_code, cap)
    elif fw in ("tsc", "npm"):
        summary = _compact_tsc_or_npm(lines, exit_code, cap)
    else:
        summary = _compact_generic(lines, exit_code, cap)

    if not summary and clean_combined:
        summary = clean_combined[-cap:]
    comp_len = len(summary)
    saved_pct = round(max(0.0, (1.0 - comp_len / orig_len) * 100.0), 1) if orig_len > 0 else 0.0
    return {
        "compacted": comp_len < orig_len,
        "summary": summary,
        "original_chars": orig_len,
        "compacted_chars": comp_len,
        "saved_pct": saved_pct,
        "framework": fw,
    }


def is_pure_sleep_command(cmd: str) -> bool:
    """Return True only for pure no-op sleep commands (chained work stays allowed)."""
    s = (cmd or "").strip()
    if not s:
        return False
    if "\n" in s or "\r" in s or "|" in s or "&&" in s or "`" in s or "$(" in s:
        return False
    if _PURE_PY_SLEEP_RE.fullmatch(s):
        return True
    if ";" in s:
        return False
    return any(pat.fullmatch(s) for pat in _PURE_SLEEP_PATTERNS)
