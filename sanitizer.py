#!/usr/bin/env python3
"""Clean repository snapshot sanitizer and secret redactor for AGY <-> Gemini Bridge."""
from __future__ import annotations

import contextlib
import fnmatch
import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple
from _bridge_util import _atomic_write_json, _atomic_write_text, _run_git, trim_text_at_line_boundary

HARD_EXCLUDED_DIRS = frozenset(".git node_modules .venv venv __pycache__ build dist".split())
HARD_EXCLUDED_FILE_GLOBS = tuple(
    ".env .env.* *.pem *.key *.p12 *.pfx *.jks .npmrc .pypirc .netrc "
    "*adc*.json *rclone.conf* *token* *.gguf *.safetensors *.pt *.bin".split()
)
BINARY_EXTENSIONS = frozenset(
    ".a .avi .bmp .bz2 .ckpt .class .dat .db .dll .dmg .dylib .eot .exe .flac .gif .gz .ico .iso "
    ".jar .jpeg .jpg .mkv .mov .mp3 .mp4 .o .obj .onnx .otf .pdf .png .pth .pyc .pyo .rar .so "
    ".sqlite .sqlite3 .tar .tgz .ttf .wav .webm .webp .whl .woff .woff2 .xz .zip .7z".split()
)
_IDENT = frozenset("0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_")
_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]{0,64}PRIVATE KEY-----"
    r"(?:[^\r\n]*?(?P<end1>-----END [A-Z0-9 ]{0,64}PRIVATE KEY-----)"
    r"|(?:(?:\r?\n[ \t]*[A-Za-z0-9+/=]{1,256}[ \t]*(?=\r?\n|$)){0,128}"
    r"(?:\r?\n[^\r\n]*?(?P<end2>-----END [A-Z0-9 ]{0,64}PRIVATE KEY-----)|)))"
)
_BEARER_RE = re.compile(r"(?i)(bearer\s+)([A-Za-z0-9._~+/=-]{8,})")
_AUTH_PFX_RE = re.compile(r"(?i)authorization\s*[:=]\s*['\"]?$")
_URI_USER_RE = re.compile(r"://[^/\s:@]{1,256}:[^/\s@]{1,256}@")
_TOKEN_RULES = tuple((h, re.compile(p), r) for h, p, r in (
    (("AIza",), r"AIza[0-9A-Za-z\-_]{20,}\b", "[REDACTED_GOOGLE_API_KEY]"),
    (("1//",), r"1//[0-9A-Za-z\-_]{20,}\b", "<REDACTED_GOOGLE_REFRESH_TOKEN>"),
    (("ya29.",), r"ya29\.[0-9A-Za-z\-_]{15,}\b", "[REDACTED_OAUTH_ACCESS_TOKEN]"),
    (("GOCSPX-",), r"GOCSPX-[0-9A-Za-z\-_]{12,}\b", "[REDACTED_OAUTH_CLIENT_SECRET]"),
    (("ghp_", "gho_", "ghu_", "ghs_", "ghr_"), r"gh[pousr]_[A-Za-z0-9]{20,}\b", "[REDACTED_GITHUB_TOKEN]"),
    (("github_pat_",), r"github_pat_[A-Za-z0-9_]{20,}\b", "[REDACTED_GITHUB_PAT]"),
    (("sk-",), r"sk-[A-Za-z0-9\-_]{16,}\b", "[REDACTED_API_KEY]"),
    (("AKIA",), r"AKIA[0-9A-Z]{16}\b", "[REDACTED_AWS_ACCESS_KEY]"),
    (("ASIA",), r"ASIA[0-9A-Z]{16}\b", "[REDACTED_AWS_ACCESS_KEY]"),
    (("sk_live_", "sk_test_", "rk_live_", "rk_test_"), r"[sr]k_(?:live|test)_[A-Za-z0-9]{16,}\b", "[REDACTED_STRIPE_KEY]"),
    (("hf_",), r"hf_[A-Za-z0-9]{20,}\b", "[REDACTED_HF_TOKEN]"),
    (("xox",), r"xox[baprs]-[A-Za-z0-9\-]{10,}\b", "[REDACTED_SLACK_TOKEN]"),
    (("eyJ",), r"eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{8,}\b", "[REDACTED_JWT]"),
))
_KV_HINTS = ("_token", "_secret", "_key", "apikey", "password", "passwd")
_KV_RE = re.compile(
    r"(?i)(?P<kw>refresh_token|access_token|id_token|client_secret|api_key|apikey|"
    r"secret_key|private_key|auth_token|aws_secret_access_key|password|passwd)"
    r"""(?:(?P<jsep>"?\s*:\s*")(?P<jval>[^"\n]{6,})(?P<jend>")|(?P<gsep>\s*[:=]\s*['"]?)(?P<gval>[^\s'"\n#,;]{6,})(?P<gend>['"]?))"""
)
_SAFE_VALS = frozenset("none null true false undefined optional string str bytes secret token".split())
_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_DIAG_EXT_RE = re.compile(r"\.(?:py|rs|ts|tsx|js|jsx|go|c|cc|cpp|h|hpp|java):\d+(?::\d+)?:")
_DIAG_RE = re.compile(
    r"(?:\b(?:FAILED|ERROR|FATAL|PANIC)\b|\bpanic:|Traceback\s*\(most\s+recent\s+call\s+last\):|"
    r"(?:Error|Exception)\b:|\b(?:AssertionError|RuntimeError|TypeError|ValueError|AttributeError|"
    r"KeyError|ImportError|ModuleNotFoundError|SyntaxError|OSError)\b|\berror\[E\d+\]:|\berror\s+TS\d+:|"
    r"[A-Za-z0-9_./-]\.(?:py|rs|ts|tsx|js|jsx|go|c|cc|cpp|h|hpp|java):\d+(?::\d+)?:)"
)
_BOILER_RE = re.compile(
    r"^\s*(?:(?:Compiling|Downloading|Fetching|Installing|Building|Collecting|Using\s+cached|"
    r"Locking|Updating|Resolving|Checking|Fresh)\b.*|.*\bPASSED\b.*|[.\s]{3,})$"
)


def _within(child: Path, parent: Path) -> bool:
    with contextlib.suppress(ValueError):
        child.resolve().relative_to(parent.resolve())
        return True
    return False


def is_excluded_rel_path(rel_path: str) -> Tuple[bool, str]:
    norm = rel_path.replace("\\", "/").strip().lstrip("/")
    while norm.startswith("./"):
        norm = norm[2:].lstrip("/")
    if not norm:
        return True, "empty_path"
    parts = [p for p in norm.split("/") if p]
    if bad_d := next((p for p in parts if p in HARD_EXCLUDED_DIRS), None):
        return True, f"excluded_dir:{bad_d}"
    low = parts[-1].lower()
    if bad_g := next((g for g in HARD_EXCLUDED_FILE_GLOBS if fnmatch.fnmatch(low, g)), None):
        return True, f"excluded_pattern:{bad_g}"
    ext = Path(low).suffix
    return (True, f"binary_extension:{ext}") if ext in BINARY_EXTENSIONS else (False, "")

_SENSITIVE_DIR_GLOBS = (".ssh", ".aws", ".gnupg", ".kube", ".env", ".env.*")
_SENSITIVE_FILE_GLOBS = (
    *HARD_EXCLUDED_FILE_GLOBS,
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
)


def _has_sensitive_segment(candidate: Path) -> bool:
    parts = [p.lower() for p in candidate.parts if p and p not in ("/", "\\")]
    if not parts:
        return False
    for comp in parts:
        if any(fnmatch.fnmatch(comp, pat) for pat in _SENSITIVE_DIR_GLOBS):
            return True
    base = parts[-1]
    return any(fnmatch.fnmatch(base, pat) for pat in _SENSITIVE_FILE_GLOBS)


def resolve_outbound_path(path: Path, *, allow_missing: bool = False) -> Path:
    """Reject sensitive lexical and resolved names; never forgive broken links."""
    path = path.expanduser()
    if ".." in path.parts:
        raise ValueError("ambiguous attachment path")
    if not allow_missing:
        resolved = Path(os.path.realpath(path, strict=True))
    else:
        try:
            resolved = Path(os.path.realpath(path, strict=True))
        except FileNotFoundError:
            cur, tail = path, []
            while True:
                if cur.exists():
                    anc = Path(os.path.realpath(cur, strict=True))
                    resolved = anc.joinpath(*reversed(tail)) if tail else anc
                    break
                if os.path.islink(cur):
                    # Dangling symlink or broken link along the path — fail closed.
                    raise ValueError("broken symlink path")
                parent = cur.parent
                if parent == cur:
                    resolved = Path(os.path.realpath(path))
                    break
                tail.append(cur.name)
                cur = parent
    for candidate in (path, resolved):
        if _has_sensitive_segment(candidate):
            raise ValueError("sensitive file path")
    return resolved


def read_outbound_bytes(path: Path) -> bytes:
    resolved = resolve_outbound_path(path)
    if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY") or os.open not in os.supports_dir_fd:
        if not resolved.is_file():
            raise OSError("attachment is not a regular file")
        return resolved.read_bytes()
    # Anchor every directory before opening the file; no validated component can
    # be redirected through a symlink swapped in between validation and open.
    df = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(resolved.anchor, df)
    try:
        for component in resolved.parts[1:-1]:
            next_dir = os.open(component, df, dir_fd=directory)
            os.close(directory)
            directory = next_dir
        fd = os.open(resolved.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise OSError("attachment is not a regular file")
            return stream.read()
    finally:
        os.close(directory)


def is_binary_bytes(raw: bytes) -> bool:
    if not raw or b"\x00" in raw[:8192]:
        return bool(raw)
    with contextlib.suppress(UnicodeDecodeError):
        raw.decode("utf-8")
        return False
    return True


def _is_json_text(text: str) -> bool:
    s = text.strip()
    if s and s[0] in ("{", "["):
        with contextlib.suppress(ValueError, TypeError):
            json.loads(s)
            return True
    rows: List[str] = []
    pos, n = 0, len(text)
    while pos < n and len(rows) < 20:
        nl = text.find("\n", pos)
        ln = (text[pos:] if nl < 0 else text[pos:nl]).strip()
        if ln:
            if ln[0] not in ("{", "["):
                return False
            rows.append(ln)
        if nl < 0:
            break
        pos = nl + 1
    if len(rows) >= 2:
        with contextlib.suppress(ValueError, TypeError):
            for ln in rows:
                json.loads(ln)
            return True
    return False


def _pick_edges(lines: List[str], seq, budget: int) -> List[int]:
    sel, used, prev = [], 0, None
    for i in seq:
        norm = lines[i].strip()
        if norm and norm == prev:
            continue
        b = len(lines[i].encode("utf-8")) + 1
        if (sel and used + b > budget) or b > budget:
            break
        sel.append(i)
        used, prev = used + b, norm
    return sel


def compact_tool_stdout(text: str, *, is_diff: bool = False, max_bytes: int = 8192) -> str:
    """Compact oversized non-diff/non-JSON CLI stdout deterministically with diagnostic retention."""
    if is_diff or not text or max_bytes <= 0 or (len(text) <= max_bytes and len(text.encode("utf-8")) <= max_bytes) or text.lstrip().startswith(("diff --git ", "--- ", "@@ ")) or _is_json_text(text):
        return text
    clean = _ANSI_RE.sub("", text) if "\x1b" in text else text
    lines = [ln.rsplit("\r", 1)[-1] if "\r" in ln else ln for ln in clean.splitlines()] if "\r" in clean else clean.splitlines()
    nl, n_lines = ("\n" if text.endswith("\n") else ""), len(lines)
    if n_lines <= 2:
        raw_res = "\n".join(lines) + nl
        return raw_res if len(raw_res.encode("utf-8")) <= max_bytes else trim_text_at_line_boundary(raw_res, max_bytes, marker="\n... [truncated to byte budget] ...")
    budget = max(256, int(max_bytes))
    hb = tb = max(48, int(budget * 0.15))
    db = max(64, budget - hb - tb - 160)
    d_core = [
        i for i, ln in enumerate(lines)
        if ("Error" in ln or "ERROR" in ln or "FAILED" in ln or "Exception" in ln or "error" in ln
            or "FATAL" in ln or "PANIC" in ln or "panic:" in ln or "Traceback" in ln
            or ("." in ln and ":" in ln and _DIAG_EXT_RE.search(ln))) and _DIAG_RE.search(ln)
    ]
    d_core_set, d_win = set(d_core), set()
    for i in d_core:
        d_win.update(range(max(0, i - 1), min(n_lines, i + 4)))
    cands = lambda seq: (i for i in seq if i in d_win or not _BOILER_RE.match(lines[i]))
    h_idx = _pick_edges(lines, cands(range(n_lines)), hb)
    h_end = (h_idx[-1] + 1) if h_idx else 0
    t_idx = list(reversed(_pick_edges(lines, cands(range(n_lines - 1, h_end - 1, -1)), tb)))
    t_start, edge = (t_idx[0] if t_idx else n_lines), set(h_idx) | set(t_idx)
    d_idx, seen, used = [], {lines[i].strip() for i in edge if lines[i].strip()}, 0
    for seq in (d_core, (j for j in sorted(d_win) if j not in d_core_set)):
        for i in seq:
            if i in edge or i < h_end or i >= t_start:
                continue
            norm = lines[i].strip()
            if norm:
                if norm in seen:
                    continue
                seen.add(norm)
            b = len(lines[i].encode("utf-8")) + 1
            gap = 40 if (not d_idx or abs(i - d_idx[-1]) > 1) else 0
            if used + b + gap <= db:
                d_idx.append(i)
                used += b + gap
    if not (kept := sorted(edge | set(d_idx))):
        raw_res = "\n".join(lines) + nl
        return raw_res if len(raw_res.encode("utf-8")) <= max_bytes else trim_text_at_line_boundary(raw_res, max_bytes, marker="\n... [truncated to byte budget] ...")
    out, prev = [], -1
    for idx in (*kept, n_lines):
        if idx - prev - 1 > 0:
            out.append(f"... [compacted {idx - prev - 1} lines] ...")
        if idx < n_lines:
            out.append(lines[idx])
        prev = idx
    raw_res = "\n".join(out) + nl
    return raw_res if len(raw_res.encode("utf-8")) <= max_bytes else trim_text_at_line_boundary(raw_res, max_bytes, marker="\n... [truncated to byte budget] ...")


def _wb_sub(pat: re.Pattern, rep: str, src: str) -> Tuple[str, int]:
    hits = 0

    def _cb(m: re.Match) -> str:
        nonlocal hits
        if m.start() > 0 and src[m.start() - 1] in _IDENT:
            return m.group(0)
        hits += 1
        return rep

    return pat.sub(_cb, src), hits


def redact_text(text: str) -> Tuple[str, int]:
    """Redact bearer tokens, API keys, URI userinfo, refresh_tokens, and private keys."""
    if not text:
        return text, 0
    count, cur = 0, text
    if "-----BEGIN " in cur:
        cur, n = _PEM_RE.subn(lambda m: "[REDACTED_PRIVATE_KEY]" if (m.group("end1") or m.group("end2")) else "[REDACTED_PEM_TRUNCATED]", cur)
        count += n
    low = cur.lower()
    if "bearer" in low:
        def _b_cb(m: re.Match) -> str:
            nonlocal count
            ok = (len(m.group(2)) >= 12 and (m.start() == 0 or cur[m.start() - 1] not in _IDENT)) or _AUTH_PFX_RE.search(cur, max(0, m.start() - 32), m.start())
            if not ok:
                return m.group(0)
            count += 1
            return f"{m.group(1)}[REDACTED_BEARER_TOKEN]"
        cur = _BEARER_RE.sub(_b_cb, cur)
    for hints, pat, rep in _TOKEN_RULES:
        if any(h in cur for h in hints):
            cur, n = _wb_sub(pat, rep, cur)
            count += n
    if "://" in cur and "@" in cur:
        cur, n = _URI_USER_RE.subn("://[REDACTED]@", cur)
        count += n
    if any(h in low for h in _KV_HINTS):
        def _kv_cb(m: re.Match) -> str:
            nonlocal count
            pos, lim = m.start() - 1, max(-1, m.start() - 130)
            while pos > lim and cur[pos] in _IDENT:
                pos -= 1
            sep, val, end = (m.group("jsep"), m.group("jval"), m.group("jend")) if m.group("jsep") is not None else (m.group("gsep"), m.group("gval"), m.group("gend"))
            if m.start() - 1 - pos > 128 or val.startswith(("[REDACTED", "<REDACTED")) or val.lower() in _SAFE_VALS:
                return m.group(0)
            count += 1
            return f"{m.group('kw')}{sep}[REDACTED]{end}"
        cur = _KV_RE.sub(_kv_cb, cur)
    return cur, count


def parse_file_specs(file_args: Optional[Sequence[str]]) -> List[str]:
    return [part.strip() for item in (file_args or ()) for part in str(item).split(",") if part.strip()]


def collect_git_diff(project_dir: Path, max_bytes: int = 131072) -> Tuple[str, int, str]:
    try:
        chk = _run_git(project_dir, ["rev-parse", "--is-inside-work-tree"], timeout=10)
        if chk.returncode != 0 or chk.stdout.strip().lower() != "true":
            return "", 0, "not_a_git_repo"
    except Exception as exc:
        return "", 0, f"git_unavailable:{exc}"
    secs = [f"=== {lbl} ===\n{out}" for lbl, args in (("STATUS", ["status", "--short"]), ("UNSTAGED DIFF", ["diff", "--no-color"]), ("STAGED DIFF", ["diff", "--cached", "--no-color"])) if (out := _run_git(project_dir, args, timeout=15).stdout.strip())]
    if not secs:
        return "", 0, "clean_working_tree"
    red, cnt = redact_text("\n\n".join(secs) + "\n")
    if len(enc := red.encode("utf-8")) > max_bytes:
        red = f"{enc[:max_bytes].decode('utf-8', errors='ignore')}\n\n[DIFF TRUNCATED AT {max_bytes} BYTES OUT OF {len(enc)} BYTES]\n"
    return red, cnt, "ok"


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


def _discover_files(proj: Path, specs: List[str], excl: List[Dict[str, str]], excl_roots: Sequence[Path]) -> List[Path]:
    er, cands, seen = [p.resolve() for p in excl_roots], [], set()
    is_ex = lambda p: any(p == r or _within(p, r) for r in er)
    for item in specs:
        try:
            res = resolve_outbound_path(proj / item)
        except (OSError, ValueError):
            excl.append({"path": item, "reason": "unsafe_or_missing_path"})
            continue
        if not _within(res, proj):
            excl.append({"path": item, "reason": "outside_project_root"})
            continue
        rel = res.relative_to(proj).as_posix()
        ex, rsn = (True, "excluded_bridge_dir") if is_ex(res) else is_excluded_rel_path(rel)
        if ex or not res.is_file():
            excl.append({"path": rel, "reason": rsn if ex else "not_a_regular_file"})
        elif rel not in seen:
            seen.add(rel)
            cands.append(res)
    if not specs:
        for root, dirs, files in os.walk(proj, followlinks=False):
            rp = Path(root)
            dirs[:] = [d for d in sorted(dirs) if d not in HARD_EXCLUDED_DIRS and not is_ex((rp / d).resolve())]
            for fn in sorted(files):
                fp = rp / fn
                rel = fp.relative_to(proj).as_posix()
                ex, rsn = (True, "symlink_skipped") if fp.is_symlink() else is_excluded_rel_path(rel)
                if ex:
                    excl.append({"path": rel, "reason": rsn})
                else:
                    cands.append(fp)
    return sorted(cands, key=lambda p: p.relative_to(proj).as_posix())


def build_clean_snapshot(
    project_dir: Path,
    snapshots_root: Path,
    file_specs: Optional[Sequence[str]] = None,
    include_diff: bool = False,
    max_snapshot_kb: int = 512,
    exclude_roots: Optional[Sequence[Path]] = None,
) -> SnapshotResult:
    if not (proj := project_dir.resolve()).is_dir():
        raise FileNotFoundError(f"Project directory not found: {proj}")
    repo = re.sub(r"[^A-Za-z0-9._-]+", "_", proj.name).strip("_") or "repo"
    (sdir := snapshots_root / repo).mkdir(parents=True, exist_ok=True)
    max_b, excl_rec = max(4, int(max_snapshot_kb)) * 1024, []
    er = [p for p in (snapshots_root.resolve(), snapshots_root.parent.resolve()) if p != proj and _within(p, proj)]
    cands = _discover_files(proj, parse_file_specs(file_specs), excl_rec, er + list(exclude_roots or ()))
    diff_txt, diff_red, diff_st = collect_git_diff(proj, max_bytes=max(8192, max_b // 3)) if include_diff else ("", 0, "not_requested")
    if diff_p := (sdir / "LATEST_DIFF.patch") if diff_txt else None:
        _atomic_write_text(diff_p, diff_txt)
    rem_b, inc, omit, blocks, tot_red = max(2048, max_b - len(diff_txt.encode("utf-8"))), [], [], [], diff_red
    secs = [f"# Sanitized Repository Snapshot: {repo}", "", f"- Max Snapshot Budget: {max_snapshot_kb} KB ({max_b} bytes)", f"- Git Diff Status: {diff_st}", ""]
    used = len("\n".join(secs).encode("utf-8"))
    for fp in cands:
        rel = fp.relative_to(proj).as_posix()
        try:
            raw = read_outbound_bytes(fp)
        except (OSError, ValueError) as exc:
            excl_rec.append({"path": rel, "reason": f"read_error:{exc}"})
            continue
        if is_binary_bytes(raw):
            excl_rec.append({"path": rel, "reason": "binary_content"})
            continue
        red, rc = redact_text(raw.decode("utf-8"))
        tot_red += rc
        blk = f"## File: `{rel}`\n\n```\n{red}\n```\n"
        if used + (bb := len(blk.encode("utf-8"))) > rem_b:
            if (avail := rem_b - used - 160) > 256 and not inc:
                blk = f"## File: `{rel}` (truncated to snapshot budget)\n\n```\n{trim_text_at_line_boundary(red, avail)}\n```\n"
                bb = len(blk.encode("utf-8"))
            else:
                omit.append(rel)
                continue
        blocks.append(blk)
        inc.append(rel)
        used += bb
    secs.extend([f"- Included Files ({len(inc)}):", *(f"  - `{r}`" for r in inc)] + ([f"- Omitted Due To Budget ({len(omit)}):", *(f"  - `{r}`" for r in omit[:30])] if omit else []))
    snap_txt, ex_red = redact_text("\n".join([*secs, "", *blocks]).rstrip() + "\n")
    tot_red += ex_red
    snap_md, meta_p = sdir / "SNAPSHOT.md", sdir / "SNAPSHOT_META.json"
    _atomic_write_text(snap_md, snap_txt)
    sb, db = len(snap_txt.encode("utf-8")), len(diff_txt.encode("utf-8"))
    _atomic_write_json(meta_p, {"repo": repo, "max_snapshot_kb": max_snapshot_kb, "included_files": inc, "excluded_files_count": len(excl_rec), "excluded_files": excl_rec[:200], "omitted_budget_files": omit, "redaction_count": tot_red, "snapshot_bytes": sb, "diff_bytes": db, "diff_status": diff_st, "snapshot_sha256": hashlib.sha256(snap_txt.encode("utf-8")).hexdigest()})
    return SnapshotResult(repo, sdir, snap_md, diff_p, meta_p, inc, excl_rec, omit, tot_red, sb, db, snap_txt, diff_txt)
