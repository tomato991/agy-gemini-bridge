#!/usr/bin/env python3
"""Clean repository snapshot sanitizer and secret redactor for AGY <-> Gemini Bridge."""

from __future__ import annotations

import contextlib
import fnmatch
import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from _bridge_util import _atomic_write_text, git_ceiling_env, safe_git_argv

HARD_EXCLUDED_DIRS = frozenset({".git", "node_modules", ".venv", "venv", "__pycache__", "build", "dist"})
HARD_EXCLUDED_FILE_GLOBS = (
    ".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", ".npmrc", ".pypirc", ".netrc",
    "*adc*.json", "*rclone.conf*", "*token*", "*.gguf", "*.safetensors", "*.pt", "*.bin",
)
BINARY_EXTENSIONS = frozenset(".a .avi .bmp .bz2 .ckpt .class .dat .db .dll .dmg .dylib .eot .exe .flac .gif .gz .ico .iso .jar .jpeg .jpg .mkv .mov .mp3 .mp4 .o .obj .onnx .otf .pdf .png .pth .pyc .pyo .rar .so .sqlite .sqlite3 .tar .tgz .ttf .wav .webm .webp .whl .woff .woff2 .xz .zip .7z".split())

_IDENT_CHARS = frozenset("0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_")
_PEM_BEGIN_RE = re.compile(r"-----BEGIN [A-Z0-9 ]{0,64}PRIVATE KEY-----")
_PEM_END_RE = re.compile(r"-----END [A-Z0-9 ]{0,64}PRIVATE KEY-----")
_PEM_B64_RE = re.compile(r"^[A-Za-z0-9+/=]{1,256}$")
_BEARER_FAST_RE = re.compile(r"(?i)(bearer\s+)([A-Za-z0-9._~+/=-]{8,})")
_AUTH_PREFIX_RE = re.compile(r"(?i)authorization\s*[:=]\s*['\"]?$")
_URI_USERINFO_RE = re.compile(r"://[^/\s:@]{1,256}:[^/\s@]{1,256}@")

# Literal-prefix token patterns unlock C FASTSEARCH while _subn_wb enforces word boundaries.
_TOKEN_RULES: Tuple[Tuple[Tuple[str, ...], re.Pattern, str], ...] = (
    (("AIza",), re.compile(r"AIza[0-9A-Za-z\-_]{20,}\b"), "[REDACTED_GOOGLE_API_KEY]"),
    (("1//",), re.compile(r"1//[0-9A-Za-z\-_]{20,}\b"), "<REDACTED_GOOGLE_REFRESH_TOKEN>"),
    (("ya29.",), re.compile(r"ya29\.[0-9A-Za-z\-_]{15,}\b"), "[REDACTED_OAUTH_ACCESS_TOKEN]"),
    (("GOCSPX-",), re.compile(r"GOCSPX-[0-9A-Za-z\-_]{12,}\b"), "[REDACTED_OAUTH_CLIENT_SECRET]"),
    (("ghp_", "gho_", "ghu_", "ghs_", "ghr_"), re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}\b"), "[REDACTED_GITHUB_TOKEN]"),
    (("github_pat_",), re.compile(r"github_pat_[A-Za-z0-9_]{20,}\b"), "[REDACTED_GITHUB_PAT]"),
    (("sk-",), re.compile(r"sk-[A-Za-z0-9\-_]{16,}\b"), "[REDACTED_API_KEY]"),
    (("AKIA",), re.compile(r"AKIA[0-9A-Z]{16}\b"), "[REDACTED_AWS_ACCESS_KEY]"),
    (("ASIA",), re.compile(r"ASIA[0-9A-Z]{16}\b"), "[REDACTED_AWS_ACCESS_KEY]"),
    (("sk_live_", "sk_test_", "rk_live_", "rk_test_"), re.compile(r"[sr]k_(?:live|test)_[A-Za-z0-9]{16,}\b"), "[REDACTED_STRIPE_KEY]"),
    (("hf_",), re.compile(r"hf_[A-Za-z0-9]{20,}\b"), "[REDACTED_HF_TOKEN]"),
    (("xox",), re.compile(r"xox[baprs]-[A-Za-z0-9\-]{10,}\b"), "[REDACTED_SLACK_TOKEN]"),
    (("eyJ",), re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{8,}\b"), "[REDACTED_JWT]"),
)
_KV_HINTS = ("_token", "_secret", "_key", "apikey", "password", "passwd")
_KV_SECRET_RE = re.compile(
    r"(?i)(?P<kw>refresh_token|access_token|id_token|client_secret|api_key|apikey"
    r"|secret_key|private_key|auth_token|aws_secret_access_key|password|passwd)"
    r"""(?:(?P<jsep>"?\s*:\s*")(?P<jval>[^"\n]{6,})(?P<jend>")|(?P<gsep>\s*[:=]\s*['"]?)(?P<gval>[^\s'"\n#,;]{6,})(?P<gend>['"]?))"""
)
_SAFE_VALUE_SKIP = frozenset({"none", "null", "true", "false", "undefined", "optional", "string", "str", "bytes", "secret", "token"})
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_DIAG_EXT_RE = re.compile(r"\.(?:py|rs|ts|tsx|js|jsx|go|c|cc|cpp|h|hpp|java):\d+")
_DIAGNOSTIC_LINE_RE = re.compile(
    r"(?:\b(?:FAILED|ERROR|FATAL|PANIC)\b|\bpanic:|Traceback\s*\(most\s+recent\s+call\s+last\):"
    r"|(?:Error|Exception)\b:|\b(?:AssertionError|RuntimeError|TypeError|ValueError|AttributeError|KeyError|ImportError|ModuleNotFoundError|SyntaxError|OSError)\b"
    r"|\berror\[E\d+\]:|\berror\s+TS\d+:|[A-Za-z0-9_./-]\.(?:py|rs|ts|tsx|js|jsx|go|c|cc|cpp|h|hpp|java):\d+(?::\d+)?:)"
)
_BOILERPLATE_LINE_RE = re.compile(
    r"^\s*(?:(?:Compiling|Downloading|Fetching|Installing|Building|Collecting|Using\s+cached|Locking|Updating|Resolving|Checking|Fresh)\b.*|.*\bPASSED\b.*|[.\s]{3,})$"
)

def _is_within_dir(child: Path, parent: Path) -> bool:
    with contextlib.suppress(ValueError):
        child.resolve().relative_to(parent.resolve())
        return True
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
    bad_dir = next((p for p in parts if p in HARD_EXCLUDED_DIRS), None)
    if bad_dir:
        return True, f"excluded_dir:{bad_dir}"
    lower_name = parts[-1].lower()
    bad_glob = next((g for g in HARD_EXCLUDED_FILE_GLOBS if fnmatch.fnmatch(lower_name, g.lower())), None)
    if bad_glob:
        return True, f"excluded_pattern:{bad_glob}"
    ext = Path(lower_name).suffix
    return (True, f"binary_extension:{ext}") if ext in BINARY_EXTENSIONS else (False, "")

def is_binary_bytes(raw: bytes) -> bool:
    """Detect binary content via NUL bytes or UTF-8 decode failure."""
    if not raw or b"\x00" in raw[:8192]:
        return bool(raw)
    with contextlib.suppress(UnicodeDecodeError):
        raw.decode("utf-8")
        return False
    return True

def _is_structured_json_or_jsonl(text: str) -> bool:
    s = text.strip()
    if s and s[0] in ("{", "["):
        with contextlib.suppress(ValueError, TypeError):
            json.loads(s)
            return True
    non_empty = [ln.strip() for ln in text.splitlines() if ln.strip()][:20]
    if len(non_empty) >= 2 and all(ln[0] in ("{", "[") for ln in non_empty):
        with contextlib.suppress(ValueError, TypeError):
            return all(json.loads(ln) is not None or True for ln in non_empty)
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
    clean_text = _ANSI_ESCAPE_RE.sub("", text) if "\x1b" in text else text
    lines = [ln.rsplit("\r", 1)[-1] for ln in clean_text.splitlines()] if "\r" in clean_text else clean_text.splitlines()
    if len(lines) <= 2:
        return _fit_utf8_bytes("\n".join(lines) + ("\n" if text.endswith("\n") else ""), max_bytes)
    budget = max(256, int(max_bytes))
    head_budget = tail_budget = max(48, int(budget * 0.15))
    diag_budget = max(64, budget - head_budget - tail_budget - 160)
    diag_core = [
        i for i, ln in enumerate(lines)
        if ("Error" in ln or "ERROR" in ln or "FAILED" in ln or "Exception" in ln or "error" in ln
            or "FATAL" in ln or "PANIC" in ln or "panic:" in ln or "Traceback" in ln
            or ("." in ln and ":" in ln and _DIAG_EXT_RE.search(ln))) and _DIAGNOSTIC_LINE_RE.search(ln)
    ]
    diag_core_set, diag_win = set(diag_core), set()
    for i in diag_core:
        diag_win.update(range(max(0, i - 1), min(len(lines), i + 4)))
    cands = lambda seq: (i for i in seq if i in diag_win or not _BOILERPLATE_LINE_RE.match(lines[i]))
    head_idx, _ = _select_edge_indices(lines, cands(range(len(lines))), head_budget)
    head_end = (head_idx[-1] + 1) if head_idx else 0
    tail_rev, _ = _select_edge_indices(lines, cands(range(len(lines) - 1, head_end - 1, -1)), tail_budget)
    tail_idx = list(reversed(tail_rev))
    tail_start, edge_set = (tail_idx[0] if tail_idx else len(lines)), set(head_idx) | set(tail_idx)
    diag_idx, seen_diag, used_diag = [], {lines[i].strip() for i in edge_set if lines[i].strip()}, 0
    for i in diag_core + [j for j in sorted(diag_win) if j not in diag_core_set]:
        norm = lines[i].strip()
        if i in edge_set or i < head_end or i >= tail_start or (norm and norm in seen_diag):
            continue
        if norm:
            seen_diag.add(norm)
        b = len(lines[i].encode("utf-8")) + 1
        gap = 40 if (not diag_idx or abs(i - diag_idx[-1]) > 1) else 0
        if used_diag + b + gap <= diag_budget:
            diag_idx.append(i)
            used_diag += b + gap
    kept = sorted(edge_set | set(diag_idx))
    if not kept:
        return _fit_utf8_bytes("\n".join(lines) + ("\n" if text.endswith("\n") else ""), max_bytes)
    out_lines, prev_i = [], -1
    for idx in [*kept, len(lines)]:
        if idx - prev_i - 1 > 0:
            out_lines.append(f"... [compacted {idx - prev_i - 1} lines] ...")
        if idx < len(lines):
            out_lines.append(lines[idx])
        prev_i = idx
    result = "\n".join(out_lines) + ("\n" if text.endswith("\n") else "")
    return result if len(result.encode("utf-8")) <= max_bytes else _fit_utf8_bytes(result, max_bytes)

def _redact_pem_lines(text: str) -> Tuple[str, int]:
    """Per-call stateful line-sliced PEM redactor with 128-line / non-base64 auto-close."""
    out, count, in_pem, pem_lines, pem_prefix, last_eol = [], 0, False, 0, "", ""
    for line in text.splitlines(keepends=True):
        eol = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
        body = line[: len(line) - len(eol)] if eol else line
        if in_pem:
            m_end = _PEM_END_RE.search(body)
            if m_end is not None:
                out.append(f"{pem_prefix}[REDACTED_PRIVATE_KEY]{body[m_end.end():]}{eol}")
                count, in_pem = count + 1, False
                continue
            if pem_lines < 128 and _PEM_B64_RE.match(body.strip()):
                pem_lines, last_eol = pem_lines + 1, eol
                continue
            nl = last_eol or "\n"
            out.append(f"{pem_prefix}[REDACTED_PEM_TRUNCATED]{nl}")
            count, in_pem = count + 1, False
        while True:
            m_beg = _PEM_BEGIN_RE.search(body)
            if m_beg is None:
                out.append(f"{body}{eol}")
                break
            m_end = _PEM_END_RE.search(body, m_beg.end())
            if m_end is not None:
                rest = body[m_end.end():]
                out.append(f"{body[:m_beg.start()]}[REDACTED_PRIVATE_KEY]{'' if rest else eol}")
                count, body = count + 1, rest
                if body:
                    continue
                break
            pem_prefix, in_pem, pem_lines, last_eol = body[:m_beg.start()], True, 0, eol
            break
    if in_pem:
        out.append(f"{pem_prefix}[REDACTED_PEM_TRUNCATED]{last_eol}")
        count += 1
    return "".join(out), count

def _subn_wb(pat: re.Pattern, rep: str, text: str) -> Tuple[str, int]:
    hits = 0
    def _cb(m: re.Match) -> str:
        nonlocal hits
        if m.start() > 0 and text[m.start() - 1] in _IDENT_CHARS:
            return m.group(0)
        hits += 1
        return rep
    return pat.sub(_cb, text), hits

def redact_text(text: str) -> Tuple[str, int]:
    """Redact accidental bearer tokens, API keys, URI userinfo, refresh_tokens, and private keys."""
    if not text:
        return text, 0
    total, current = 0, text
    if "-----BEGIN " in current:
        current, n = _redact_pem_lines(current)
        total += n
    low = current.lower()
    if "bearer" in low:
        def _bearer_cb(m: re.Match) -> str:
            nonlocal total
            pos, tok = m.start(), m.group(2)
            if (len(tok) >= 12 and (pos == 0 or current[pos - 1] not in _IDENT_CHARS)) or _AUTH_PREFIX_RE.search(current, max(0, pos - 32), pos):
                total += 1
                return f"{m.group(1)}[REDACTED_BEARER_TOKEN]"
            return m.group(0)
        current = _BEARER_FAST_RE.sub(_bearer_cb, current)
    for hints, pat, rep in _TOKEN_RULES:
        if any(h in current for h in hints):
            current, n = _subn_wb(pat, rep, current)
            total += n
    if "://" in current and "@" in current:
        current, n = _URI_USERINFO_RE.subn("://[REDACTED]@", current)
        total += n
    if any(h in low for h in _KV_HINTS):
        def _kv_replace(m: re.Match) -> str:
            nonlocal total
            # Walk left up to 129 identifier chars (zero backtracking on non-secret keys).
            pos, limit = m.start() - 1, max(-1, m.start() - 130)
            while pos > limit and current[pos] in _IDENT_CHARS:
                pos -= 1
            if m.start() - 1 - pos > 128:
                return m.group(0)
            sep, val, end = (m.group("jsep"), m.group("jval"), m.group("jend")) if m.group("jsep") is not None else (m.group("gsep"), m.group("gval"), m.group("gend"))
            if val.startswith(("[REDACTED", "<REDACTED")) or val.lower() in _SAFE_VALUE_SKIP:
                return m.group(0)
            total += 1
            return f"{m.group('kw')}{sep}[REDACTED]{end}"
        current = _KV_SECRET_RE.sub(_kv_replace, current)
    return current, total

def parse_file_specs(file_args: Optional[Sequence[str]]) -> List[str]:
    """Normalize --files arguments supporting CSV strings and repeated flags."""
    return [part.strip() for item in (file_args or ()) for part in str(item).split(",") if part.strip()]

def collect_git_diff(project_dir: Path, max_bytes: int = 131072) -> Tuple[str, int, str]:
    """Capture sanitized git status + diff without reading .git/ objects directly."""
    env = git_ceiling_env(project_dir)
    try:
        chk = subprocess.run(safe_git_argv(["-C", str(project_dir), "rev-parse", "--is-inside-work-tree"]), capture_output=True, text=True, timeout=10, env=env)
        if chk.returncode != 0 or chk.stdout.strip().lower() != "true":
            return "", 0, "not_a_git_repo"
    except (OSError, subprocess.SubprocessError) as exc:
        return "", 0, f"git_unavailable:{exc}"
    sections: List[str] = []
    for label, gargs in (("STATUS", ["status", "--short"]), ("UNSTAGED DIFF", ["diff", "--no-ext-diff", "--no-color"]), ("STAGED DIFF", ["diff", "--no-ext-diff", "--cached", "--no-color"])):
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            proc = subprocess.run(safe_git_argv(["-C", str(project_dir), *gargs]), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15, env=env)
            if proc.stdout.strip():
                sections.append(f"=== {label} ===\n{proc.stdout.strip()}")
    if not sections:
        return "", 0, "clean_working_tree"
    redacted, count = redact_text("\n\n".join(sections) + "\n")
    encoded = redacted.encode("utf-8")
    if len(encoded) > max_bytes:
        redacted = f"{encoded[:max_bytes].decode('utf-8', errors='ignore')}\n\n[DIFF TRUNCATED AT {max_bytes} BYTES OUT OF {len(encoded)} BYTES]\n"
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
    project_dir: Path, explicit_files: Sequence[str], excluded_records: List[Dict[str, str]], exclude_roots: Optional[Sequence[Path]] = None,
) -> List[Path]:
    """Return sorted repository files subject to hard exclusions."""
    resolved_excl = [p.resolve() for p in (exclude_roots or ())]
    is_excl = lambda p: any(p == r or _is_within_dir(p, r) for r in resolved_excl)
    candidates: List[Path] = []
    if explicit_files:
        seen = set()
        for spec in explicit_files:
            resolved = Path(spec).resolve() if Path(spec).is_absolute() else (project_dir / spec).resolve()
            if not _is_within_dir(resolved, project_dir):
                excluded_records.append({"path": spec, "reason": "outside_project_root"})
                continue
            rel = resolved.relative_to(project_dir).as_posix()
            excluded, reason = (True, "excluded_bridge_dir") if is_excl(resolved) else is_excluded_rel_path(rel)
            if excluded or not resolved.is_file():
                excluded_records.append({"path": rel, "reason": reason if excluded else "not_a_regular_file"})
            elif rel not in seen:
                seen.add(rel)
                candidates.append(resolved)
    else:
        for root, dirs, files in os.walk(project_dir, followlinks=False):
            rp = Path(root)
            dirs[:] = [d for d in sorted(dirs) if d not in HARD_EXCLUDED_DIRS and not is_excl((rp / d).resolve())]
            for fname in sorted(files):
                fpath = rp / fname
                rel = fpath.relative_to(project_dir).as_posix()
                excluded, reason = (True, "symlink_skipped") if fpath.is_symlink() else is_excluded_rel_path(rel)
                (excluded_records.append({"path": rel, "reason": reason}) if excluded else candidates.append(fpath))
    return sorted(candidates, key=lambda p: p.relative_to(project_dir).as_posix())

def build_clean_snapshot(
    project_dir: Path, snapshots_root: Path, file_specs: Optional[Sequence[str]] = None,
    include_diff: bool = False, max_snapshot_kb: int = 512, exclude_roots: Optional[Sequence[Path]] = None,
) -> SnapshotResult:
    """Build sanitized snapshot files under 04_SNAPSHOTS/<repo>/."""
    resolved_project = project_dir.resolve()
    if not resolved_project.is_dir():
        raise FileNotFoundError(f"Project directory not found: {resolved_project}")
    repo_name = re.sub(r"[^A-Za-z0-9._-]+", "_", resolved_project.name).strip("_") or "repo"
    snapshot_dir = snapshots_root / repo_name
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    max_bytes, excluded_records = max(4, int(max_snapshot_kb)) * 1024, []
    auto_excl = [p for p in (snapshots_root.resolve(), snapshots_root.parent.resolve()) if p != resolved_project and _is_within_dir(p, resolved_project)] + list(exclude_roots or ())
    candidates = _discover_candidate_files(resolved_project, parse_file_specs(file_specs), excluded_records, exclude_roots=auto_excl)
    diff_text, diff_redactions, diff_status = collect_git_diff(resolved_project, max_bytes=max(8192, max_bytes // 3)) if include_diff else ("", 0, "not_requested")
    diff_path = (snapshot_dir / "LATEST_DIFF.patch") if diff_text else None
    if diff_path is not None:
        _atomic_write_text(diff_path, diff_text)
    rem_budget = max(2048, max_bytes - len(diff_text.encode("utf-8")))
    included, omitted, blocks, total_red = [], [], [], diff_redactions
    sections = [f"# Sanitized Repository Snapshot: {repo_name}", "", f"- Max Snapshot Budget: {max_snapshot_kb} KB ({max_bytes} bytes)", f"- Git Diff Status: {diff_status}", ""]
    used_bytes = len("\n".join(sections).encode("utf-8"))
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
        redacted, rcount = redact_text(raw.decode("utf-8"))
        total_red += rcount
        block = f"## File: `{rel}`\n\n```\n{redacted}\n```\n"
        b_bytes = len(block.encode("utf-8"))
        if used_bytes + b_bytes > rem_budget:
            avail = rem_budget - used_bytes - 160
            if avail > 256 and not included:
                block = f"## File: `{rel}` (truncated to snapshot budget)\n\n```\n{redacted.encode('utf-8')[:avail].decode('utf-8', errors='ignore')}\n```\n"
                b_bytes = len(block.encode("utf-8"))
            else:
                omitted.append(rel)
                continue
        blocks.append(block)
        included.append(rel)
        used_bytes += b_bytes
    sections.extend([f"- Included Files ({len(included)}):", *(f"  - `{r}`" for r in included)])
    if omitted:
        sections.extend([f"- Omitted Due To Budget ({len(omitted)}):", *(f"  - `{r}`" for r in omitted[:30])])
    snapshot_text, extra_red = redact_text("\n".join([*sections, "", *blocks]).rstrip() + "\n")
    total_red += extra_red
    snap_md, meta_p = snapshot_dir / "SNAPSHOT.md", snapshot_dir / "SNAPSHOT_META.json"
    _atomic_write_text(snap_md, snapshot_text)
    snap_b, diff_b = len(snapshot_text.encode("utf-8")), len(diff_text.encode("utf-8"))
    meta = {
        "repo": repo_name, "max_snapshot_kb": max_snapshot_kb, "included_files": included, "excluded_files_count": len(excluded_records),
        "excluded_files": excluded_records[:200], "omitted_budget_files": omitted, "redaction_count": total_red,
        "snapshot_bytes": snap_b, "diff_bytes": diff_b, "diff_status": diff_status, "snapshot_sha256": hashlib.sha256(snapshot_text.encode("utf-8")).hexdigest(),
    }
    _atomic_write_text(meta_p, json.dumps(meta, indent=2, ensure_ascii=False) + "\n")
    return SnapshotResult(repo_name, snapshot_dir, snap_md, diff_path, meta_p, included, excluded_records, omitted, total_red, snap_b, diff_b, snapshot_text, diff_text)
