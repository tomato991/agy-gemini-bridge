#!/usr/bin/env python3
"""Zero-escape anchored patch engine (AGY_PATCH_V1) with 3-tier deterministic apply."""
from __future__ import annotations

import argparse, ast, contextlib, json, os, re, stat, subprocess, sys, tempfile, time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union
from _bridge_util import _atomic_write_bytes, _atomic_write_text, _run_git, resolve_path_safe

class PatchError(RuntimeError):
    """Fail-closed error raised during AGY_PATCH_V1 parsing, validation, or apply."""

class LazyElisionError(PatchError):
    """Raised when REPLACE introduces lazy placeholder elisions absent from SEARCH."""

VALID_OPS, _MAX_CONFLICT_BYTES = frozenset({"CREATE", "MODIFY", "DELETE"}), 4096
_HDR_RE, _FTR_RE = re.compile(r"^@@AGY_PATCH_V1(?:\s+base=([^\s]+))?\s*$"), re.compile(r"^@@END_AGY_PATCH_V1\s*$")
_FILE_RE, _SRCH_RE = re.compile(r"^@@FILE:\s*(.+?)\s+OP=(CREATE|MODIFY|DELETE)\s*$"), re.compile(r"^<<<<SEARCH(?:\s+symbol=([^\s]+))?\s*$")
_REPL_RE, _END_RE = re.compile(r"^====REPLACE\s*$"), re.compile(r"^>>>>END\s*$")
_LAZY_TAIL = r"(?:\.\.\.(?:\s+.*)?|(?:existing\s+code|rest\s+of\s+(?:the\s+)?(?:function|file|code|class|method|module))\b.*)"
_LAZY_PATS = (re.compile(rf"^\s*(?:#|//)\s*{_LAZY_TAIL}$", re.I), re.compile(rf"^\s*/\*\s*{_LAZY_TAIL}\s*\*/\s*$", re.I))
_is_junction = getattr(os.path, "isjunction", lambda _p: False)
_MAX_VERIFY_CMD_CHARS = 2048
_MAX_VERIFY_COMPACT_CHARS = 4000
_SLEEP_SEG_RE = re.compile(
    r"^(?:(?:/\S*/)?sleep\s+\d+(?:\.\d+)?[smhd]?"
    r"|start-sleep(?:\s+-(?:seconds|milliseconds|s|m))?\s+\d+(?:\.\d+)?"
    r"|timeout(?:\s+/t)?\s+\d+(?:\s+/nobreak)?)$",
    re.I,
)

@dataclass(frozen=True)
class PatchHunk:
    search: str
    replace: str
    symbol: Optional[str] = None

@dataclass
class FilePatch:
    path: str
    op: str
    hunks: List[PatchHunk] = field(default_factory=list)

@dataclass
class PatchEnvelope:
    base: str
    files: List[FilePatch] = field(default_factory=list)

def _check_lazy(hunk: PatchHunk, rel: str) -> None:
    cf = lambda blk: Counter(ln.strip() for ln in blk.splitlines() if any(p.match(ln) for p in _LAZY_PATS))
    sc = cf(hunk.search)
    if bad := next((k for k, c in cf(hunk.replace).items() if c > sc.get(k, 0)), None):
        raise LazyElisionError(f"LAZY_ELISION_REJECTED in {rel}: placeholder '{bad}' is forbidden in REPLACE")

def parse_patch_v1(text: str) -> PatchEnvelope:
    """Parse raw text or fenced markdown containing an AGY_PATCH_V1 block."""
    if not isinstance(text, str) or not text.strip():
        raise PatchError("Empty patch input; expected @@AGY_PATCH_V1 envelope.")
    lines = text.splitlines()
    if (hdr := next(((i, m.group(1) or "HEAD") for i, ln in enumerate(lines) if (m := _HDR_RE.match(ln.strip()))), None)) is None:
        raise PatchError("Missing @@AGY_PATCH_V1 header.")
    if (end_i := next((j for j in range(hdr[0] + 1, len(lines)) if _FTR_RE.match(lines[j].strip())), None)) is None:
        raise PatchError("Missing @@END_AGY_PATCH_V1 footer.")
    base_ref, body, files, idx = hdr[1], lines[hdr[0] + 1 : end_i], [], 0
    while idx < len(body):
        if not body[idx].strip():
            idx += 1
            continue
        if not (fm := _FILE_RE.match(body[idx].strip())):
            raise PatchError(f"Expected @@FILE directive inside envelope, got: {body[idx]!r}")
        rel, op, idx, hunks, raw_c = fm.group(1).strip(), fm.group(2).strip(), idx + 1, [], []
        while idx < len(body) and not _FILE_RE.match(body[idx].strip()):
            if sm := _SRCH_RE.match(body[idx].strip()):
                if raw_c:
                    raise PatchError(f"Mixed raw lines and SEARCH hunks in {rel}.")
                r_i = next((j for j in range(idx + 1, len(body)) if _REPL_RE.match(body[j].strip()) or _END_RE.match(body[j].strip())), None)
                if r_i is None or _END_RE.match(body[r_i].strip()):
                    raise PatchError(f"Missing ====REPLACE / unterminated SEARCH in {rel}.")
                if (e_i := next((j for j in range(r_i + 1, len(body)) if _END_RE.match(body[j].strip())), None)) is None:
                    raise PatchError(f"Missing >>>>END in hunk in {rel}.")
                _check_lazy(hk := PatchHunk("\n".join(body[idx + 1 : r_i]), "\n".join(body[r_i + 1 : e_i]), sm.group(1)), rel)
                hunks.append(hk)
                idx = e_i + 1
            elif op == "CREATE" or not body[idx].strip():
                raw_c.append(body[idx]) if op == "CREATE" else None
                idx += 1
            else:
                raise PatchError(f"Unexpected line outside hunk for {rel} ({op}): {body[idx]!r}")
        if op == "CREATE" and not hunks:
            _check_lazy(hk := PatchHunk("", "\n".join(raw_c)), rel)
            hunks.append(hk)
        if (op == "CREATE" and (len(hunks) != 1 or hunks[0].search.strip())) or (op == "MODIFY" and not hunks) or (op == "DELETE" and hunks):
            raise PatchError(f"OP={op} for {rel} has invalid hunk count ({len(hunks)}).")
        files.append(FilePatch(path=rel, op=op, hunks=hunks))
    if not files:
        raise PatchError("AGY_PATCH_V1 envelope contains no @@FILE entries.")
    return PatchEnvelope(base=base_ref, files=files)

def _lstat_safe_mode(target: Path) -> Optional[int]:
    if not os.path.lexists(target):
        return None
    st = os.lstat(target)
    if stat.S_ISLNK(st.st_mode) or _is_junction(str(target)) or (stat.S_ISREG(st.st_mode) and st.st_nlink > 1):
        raise PatchError(f"PATH_CONTAINMENT_REJECTED: unsafe symlink/junction/hardlink target {target}")
    return st.st_mode & 0o0777

def _resolve_contained(root: Path, rel_path: str) -> Tuple[str, Path]:
    raw = rel_path if isinstance(rel_path, str) else ""
    if not raw or "\x00" in raw or "\\" in raw or raw.startswith("/") or ":" in raw:
        raise PatchError(f"PATH_CONTAINMENT_REJECTED: invalid relative path {rel_path!r}")
    norm = raw[2:] if raw.startswith("./") else raw
    while norm.startswith("./"):
        norm = norm[2:]
    parts = norm.split("/")
    if not norm or norm.endswith("/") or any(p in ("", ".", "..", ".git") or p != p.rstrip(". ") for p in parts):
        raise PatchError(f"PATH_CONTAINMENT_REJECTED: unsafe path {rel_path!r}")
    root_res = probe = root.resolve()
    try:
        for part in parts:
            probe = probe / part
            if os.path.islink(probe) or _is_junction(str(probe)):
                raise PatchError(f"PATH_CONTAINMENT_REJECTED: symlink/junction at {probe}")
            if os.path.lexists(probe):
                resolve_path_safe(probe, [root_res])
        target = resolve_path_safe(root_res / norm, [root_res])
    except ValueError as exc:
        raise PatchError(f"PATH_CONTAINMENT_REJECTED: {rel_path!r} escapes worktree") from exc
    if target == root_res:
        raise PatchError(f"PATH_CONTAINMENT_REJECTED: invalid target {rel_path!r}")
    return norm, target

def _symbol_span(source: str, qualname: str) -> Optional[Tuple[int, int]]:
    with contextlib.suppress(SyntaxError):
        body, target = ast.parse(source).body, None
        for idx, name in enumerate(parts := [p for p in qualname.split(".") if p]):
            if (found := next((s for s in body if isinstance(s, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and s.name == name), None)) is None:
                return None
            target, body = (found, body) if idx == len(parts) - 1 else (None, found.body)
        if target is not None:
            return min([*(getattr(d, "lineno", target.lineno) for d in (getattr(target, "decorator_list", ()) or ())), target.lineno]), getattr(target, "end_lineno", None) or target.lineno
    return None

def _split_bom_eol(raw: str) -> Tuple[str, bool, bool]:
    has_bom, body = raw.startswith("\ufeff"), raw[1:] if raw.startswith("\ufeff") else raw
    return (body.replace("\r\n", "\n") if (has_crlf := "\r\n" in body) else body), has_bom, has_crlf

def _apply_t12(text: str, hunk: PatchHunk, *, is_py: bool) -> Optional[Tuple[str, str]]:
    if not hunk.search:
        return None
    ls, le, cs, ce, flines = 1, None, 0, len(text), text.splitlines(keepends=True)
    if hunk.symbol:
        if not is_py or (sp := _symbol_span(text, hunk.symbol)) is None:
            return None
        ls, le = sp
        if 1 <= ls <= le and ls <= len(flines):
            cs, ce = sum(len(flines[i]) for i in range(ls - 1)), sum(len(flines[i]) for i in range(min(le, len(flines))))
    if (seg := text[cs:ce]).count(hunk.search) == 1:
        ai, ae = cs + seg.index(hunk.search), cs + seg.index(hunk.search) + len(hunk.search)
        ae += 1 if hunk.replace == "" and ae < len(text) and text[ae] == "\n" and (ai == 0 or text[ai - 1] == "\n") else 0
        return text[:ai] + hunk.replace + text[ae:], ("tier1" if (not hunk.symbol or text.count(hunk.search) == 1) else "tier2")
    norm = lambda s: re.sub(r"[ \t]+", " ", s.strip())
    if not flines or not (ns := [norm(ln) for ln in hunk.search.splitlines()]):
        return None
    lo, hi, win = max(0, ls - 1), len(flines) if le is None else min(len(flines), le), len(ns)
    if len(ms := [i for i in range(lo, hi - win + 1) if [norm(flines[i + k]) for k in range(win)] == ns]) != 1:
        return None
    mi = ms[0]
    repl = "" if hunk.replace == "" else hunk.replace + ("\n" if flines[mi + win - 1].endswith("\n") and not hunk.replace.endswith("\n") else "")
    return "".join(flines[:mi]) + repl + "".join(flines[mi + win :]), "tier2"

def _apply_t3(cur: str, hunk: PatchHunk, root: Path, rel: str, base_ref: str) -> str:
    if (show := _run_git(root, ["show", f"{base_ref}:{rel}"])).returncode != 0:
        raise PatchError(f"Tier 1/2 failed for {rel} and Tier 3 could not load {base_ref}:{rel}: {(show.stderr or show.stdout).strip()}")
    base_blob, _, _ = _split_bom_eol(show.stdout)
    if (ba := _apply_t12(base_blob, hunk, is_py=rel.endswith(".py"))) is None:
        raise PatchError(f"Hunk in {rel} matched neither current nor {base_ref}" + (f" (symbol={hunk.symbol})." if hunk.symbol else "."))
    with tempfile.TemporaryDirectory(prefix="agy_patch_t3_") as td:
        for nm, txt in (("current", cur), ("base", base_blob), ("patched_base", ba[0])):
            (Path(td) / nm).write_bytes(txt.encode("utf-8"))
        mp = _run_git(root, ["merge-file", "-p", "-L", "current", "-L", "base", "-L", "patch", str(Path(td) / "current"), str(Path(td) / "base"), str(Path(td) / "patched_base")])
    if mp.returncode == 0:
        return mp.stdout.replace("\r\n", "\n")
    if mp.returncode > 0 and "<<<<<<<" in mp.stdout:
        raise PatchError(f"Tier 3 merge conflict in {rel} ({mp.returncode} conflict(s)):\n{mp.stdout[:_MAX_CONFLICT_BYTES]}")
    raise PatchError(f"Tier 3 git merge-file failed for {rel}: {(mp.stderr or mp.stdout).strip()}")

def _is_pure_sleep_cmd(cmd: str) -> bool:
    with contextlib.suppress(ImportError):
        import log_compactor  # type: ignore

        fn = getattr(log_compactor, "is_pure_sleep_command", None)
        if callable(fn):
            return bool(fn(cmd))
    segs = [s.strip() for s in re.split(r"(?:&&|\|\||;)", cmd.strip()) if s.strip()]
    return bool(segs) and all(_SLEEP_SEG_RE.match(s) for s in segs)


def _validate_verify_cmd(verify_cmd: Optional[str], verify_timeout_s: float) -> Optional[str]:
    if float(verify_timeout_s) <= 0:
        raise PatchError("Invalid verify_timeout_s: must be > 0.")
    if verify_cmd is None:
        return None
    if not isinstance(verify_cmd, str):
        raise PatchError("Invalid verify_cmd: must be a command string.")
    cmd = verify_cmd.strip()
    if not cmd or "\x00" in verify_cmd or len(cmd) > _MAX_VERIFY_CMD_CHARS:
        raise PatchError(f"Invalid verify_cmd: must be non-empty <= {_MAX_VERIFY_CMD_CHARS} chars with no NUL bytes.")
    if _is_pure_sleep_cmd(cmd):
        raise PatchError("Invalid verify_cmd: pure-sleep no-op commands are forbidden.")
    return cmd


def _compact_verify_output(stdout: str, stderr: str, *, exit_code: int, compact: bool) -> Tuple[str, str]:
    if compact:
        with contextlib.suppress(ImportError):
            import log_compactor  # type: ignore

            fn = getattr(log_compactor, "compact_command_output", None)
            if callable(fn):
                comp = fn(stdout, stderr, exit_code=exit_code, max_chars=_MAX_VERIFY_COMPACT_CHARS)
                if isinstance(comp, dict):
                    return str(comp.get("summary") or ""), str(comp.get("framework") or "generic")
    combined = "\n".join(p for p in ((stdout or "").strip(), (stderr or "").strip()) if p)
    if compact and len(combined) > _MAX_VERIFY_COMPACT_CHARS:
        combined = combined[-_MAX_VERIFY_COMPACT_CHARS:]
    return combined, "generic"


def _run_inline_verify(cmd: str, root: Path, timeout_s: float, *, compact: bool) -> Dict[str, Any]:
    t0, timed_out = time.monotonic(), False
    try:
        proc = subprocess.run(
            cmd,
            shell=True,
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=float(timeout_s),
            check=False,
        )
        rc, out_s, err_s = int(proc.returncode), proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired as exc:
        timed_out, rc = True, 124
        out_raw, err_raw = exc.stdout, exc.stderr
        out_s = out_raw.decode("utf-8", errors="replace") if isinstance(out_raw, (bytes, bytearray)) else str(out_raw or "")
        err_s = err_raw.decode("utf-8", errors="replace") if isinstance(err_raw, (bytes, bytearray)) else str(err_raw or "")
    elapsed_ms = int(round((time.monotonic() - t0) * 1000))
    summary, framework = _compact_verify_output(out_s, err_s, exit_code=rc, compact=compact)
    return {
        "cmd": cmd,
        "exit_code": rc,
        "ok": (rc == 0) and not timed_out,
        "timed_out": timed_out,
        "elapsed_ms": elapsed_ms,
        "summary": summary,
        "framework": framework,
    }


def _restore_snapshot(snapshots: Sequence[Tuple[Path, bool, Optional[bytes], Optional[int], List[Path]]]) -> None:
    created_dirs: List[Path] = []
    for target, existed, raw_bytes, orig_mode, new_dirs in reversed(snapshots):
        if existed:
            assert raw_bytes is not None
            _atomic_write_bytes(target, raw_bytes, mode=orig_mode, fsync=False)
        else:
            with contextlib.suppress(FileNotFoundError):
                target.unlink()
            created_dirs.extend(new_dirs)
    for d in sorted(set(created_dirs), key=lambda p: len(p.parts), reverse=True):
        with contextlib.suppress(OSError):
            d.rmdir()


def apply_patch_v1(
    envelope: PatchEnvelope,
    worktree_root: Union[str, Path],
    *,
    base_commit: Optional[str] = None,
    dry_run: bool = False,
    verify_cmd: Optional[str] = None,
    verify_timeout_s: float = 60.0,
    rollback_on_fail: bool = True,
    compact_verify: bool = True,
) -> Dict[str, Any]:
    """Validate and apply a parsed AGY_PATCH_V1 envelope inside worktree_root."""
    if not (root := Path(worktree_root)).is_dir():
        raise PatchError(f"Worktree root does not exist: {root}")
    clean_verify = _validate_verify_cmd(verify_cmd, verify_timeout_s)
    eff_base, staged, tiers, applied, net_loc = (base_commit or envelope.base or "HEAD").strip(), [], {}, [], 0
    for fp in envelope.files:
        norm_rel, target = _resolve_contained(root, fp.path)
        for hk in fp.hunks:
            _check_lazy(hk, norm_rel)
        mode = _lstat_safe_mode(target)
        if fp.op == "CREATE":
            if target.exists() or mode is not None:
                raise PatchError(f"OP=CREATE target already exists: {norm_rel}")
            c = (raw_c := fp.hunks[0].replace if fp.hunks else "") + ("\n" if raw_c and not raw_c.endswith("\n") else "")
            net_loc, tiers[norm_rel], staged = net_loc + len(c.splitlines()), "create", [*staged, (target, c, 0o644)]
        elif not target.is_file():
            raise PatchError(f"OP={fp.op} target does not exist: {norm_rel}")
        elif fp.op == "DELETE":
            net_loc, tiers[norm_rel], staged = net_loc - len(_split_bom_eol(target.read_bytes().decode("utf-8", errors="replace"))[0].splitlines()), "delete", [*staged, (target, None, mode)]
        else:
            wtxt, has_bom, has_crlf = _split_bom_eol(target.read_bytes().decode("utf-8"))
            orig_loc, ft = len(wtxt.splitlines()), "tier1"
            for hk in fp.hunks:
                res = _apply_t12(wtxt, hk, is_py=norm_rel.endswith(".py"))
                wtxt, ft = (res[0], "tier2" if res[1] == "tier2" else ft) if res is not None else (_apply_t3(wtxt, hk, root, norm_rel, eff_base), "tier3")
            net_loc, tiers[norm_rel] = net_loc + len(wtxt.splitlines()) - orig_loc, ft
            staged.append((target, ("\ufeff" if has_bom else "") + (wtxt.replace("\n", "\r\n") if has_crlf else wtxt), mode))
        applied.append(norm_rel)
    snapshots: List[Tuple[Path, bool, Optional[bytes], Optional[int], List[Path]]] = []
    if not dry_run:
        if clean_verify:
            root_res = root.resolve()
            seen_snap = set()
            for target, _content, _mode in staged:
                if target in seen_snap:
                    continue
                seen_snap.add(target)
                orig_mode = _lstat_safe_mode(target)
                if orig_mode is not None:
                    snapshots.append((target, True, target.read_bytes(), orig_mode, []))
                else:
                    new_dirs: List[Path] = []
                    cur_p = target.parent
                    while cur_p != root_res and cur_p != cur_p.parent and not cur_p.exists():
                        new_dirs.append(cur_p)
                        cur_p = cur_p.parent
                    snapshots.append((target, False, None, None, new_dirs))
        for target, content, mode in staged:
            cur = _lstat_safe_mode(target)
            target.unlink() if content is None else _atomic_write_text(target, content, mode=(cur if cur is not None else mode), fsync=False)
    result: Dict[str, Any] = {"ok": True, "applied_files": applied, "tiers_used": tiers, "net_loc": net_loc, "dry_run": bool(dry_run)}
    if not dry_run and clean_verify:
        vinfo = _run_inline_verify(clean_verify, root, float(verify_timeout_s), compact=bool(compact_verify))
        result["verify"] = vinfo
        if not vinfo["ok"]:
            result["ok"] = False
            if rollback_on_fail:
                _restore_snapshot(snapshots)
                result["rolled_back"] = True
            else:
                result["rolled_back"] = False
    return result

def cmd_patch_apply(args: argparse.Namespace) -> int:
    p_arg, r_arg, js = getattr(args, "patch_file", None) or getattr(args, "patch", None) or "-", getattr(args, "repo", None) or getattr(args, "project", None) or ".", bool(getattr(args, "json", False))
    raw_to = getattr(args, "verify_timeout", None)
    try:
        res = apply_patch_v1(
            parse_patch_v1(sys.stdin.read() if p_arg == "-" else Path(p_arg).read_text(encoding="utf-8")),
            Path(r_arg).resolve(),
            base_commit=getattr(args, "base", None),
            dry_run=bool(getattr(args, "dry_run", False)),
            verify_cmd=getattr(args, "verify", None),
            verify_timeout_s=(60.0 if raw_to is None else float(raw_to)),
            rollback_on_fail=not bool(getattr(args, "no_rollback", False)),
            compact_verify=not bool(getattr(args, "no_compact_verify", False)),
        )
    except (OSError, PatchError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2) if js else f"patch-apply failed: {exc}", file=sys.stdout if js else sys.stderr)
        return 1
    if js:
        print(json.dumps(res, indent=2))
    elif res.get("verify") and not res["verify"].get("ok"):
        v = res["verify"]
        print(f"Verification failed (exit={v['exit_code']}, rolled_back={res.get('rolled_back', False)}): {v['cmd']}", file=sys.stderr)
    else:
        print(f"Applied {len(res['applied_files'])} file(s) (net_loc={res['net_loc']}, dry_run={res['dry_run']})")
    return 0 if res.get("ok") else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Apply an AGY_PATCH_V1 patch.")
    p.add_argument("patch_file", help="Path to patch file or '-' for stdin")
    for fl, kw in (
        ("--repo", {"default": "."}),
        ("--base", {"default": None}),
        ("--dry-run", {"action": "store_true"}),
        ("--json", {"action": "store_true"}),
        ("--verify", {"default": None, "help": "Shell command to verify patch inside repo"}),
        ("--verify-timeout", {"type": float, "default": 60.0, "help": "Verify command timeout in seconds"}),
        ("--no-rollback", {"action": "store_true", "help": "Keep mutated files when verify fails"}),
        ("--no-compact-verify", {"action": "store_true", "help": "Do not compact verify stdout/stderr"}),
    ):
        p.add_argument(fl, **kw)
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmd_patch_apply(build_parser().parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
