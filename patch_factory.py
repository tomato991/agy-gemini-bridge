#!/usr/bin/env python3
"""Dual-mode Git co-maintainer, policy gate, parallel patch factory, and landing flow."""

from __future__ import annotations

import argparse
import ast
import fnmatch
import ipaddress
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple, Union
from urllib.parse import urlparse

from patch_applier import PatchError, apply_patch_v1, parse_patch_v1

DEFAULT_MAX_REPAIR_ROUNDS = 2
MAX_LOCAL_VERIFY_SECONDS = 60.0
MAX_DIAGNOSTIC_BYTES = 4096
MAX_FACTORY_CONTEXT_BYTES = 90_000
MAX_FACTORY_TARGET_FILES = 4
MAX_FACTORY_REVERSE_IMPORTS = 4
MAX_FACTORY_DIFF_LOC = 350
MAX_FACTORY_VERIFY_SEC = 15.0
MAX_PARALLEL_SLOTS = 6

DEFAULT_BLOCKED_REMOTE_PATTERNS: Tuple[str, ...] = ("*.wd.in",)

_SCP_REMOTE_RE = re.compile(r"^[^@/\s]+@(?P<host>[^:/\s]+):(?P<path>.+)$")
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_UNSLOP_REL_PARTS = (".gemini", "config", "plugins", "agy-pstack", "scripts", "unslop_scan.py")


def _validate_task_id(task_id: str) -> str:
    value = (task_id or "").strip()
    if (
        not value
        or not _TASK_ID_RE.match(value)
        or ".." in value
        or value.endswith(".")
        or value.endswith(".lock")
    ):
        raise ValueError(
            f"Invalid task_id {task_id!r}: use ASCII alphanumerics, '.', '_', or '-' without '..' or '.lock'."
        )
    return value


def _run_git(
    args: Sequence[str],
    cwd: Path,
    *,
    check: bool = False,
) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip() or f"exit code {proc.returncode}"
        raise RuntimeError(f"git {' '.join(args)} failed in {cwd}: {detail}")
    return proc


def _strip_toml_comment(line: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "'" and not in_double:
            in_single = not in_single
        elif ch == "#" and not in_single and not in_double:
            return line[:idx]
    return line


def _parse_toml_value(raw: str) -> Any:
    val = raw.strip()
    if not val:
        return ""
    if val == "true":
        return True
    if val == "false":
        return False
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        if val.startswith('"'):
            return bytes(val[1:-1], "utf-8").decode("unicode_escape")
        return val[1:-1]
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        items: List[Any] = []
        buf: List[str] = []
        in_single = False
        in_double = False
        escaped = False
        for ch in inner:
            if escaped:
                buf.append(ch)
                escaped = False
                continue
            if ch == "\\" and in_double:
                buf.append(ch)
                escaped = True
                continue
            if ch == '"' and not in_single:
                in_double = not in_double
                buf.append(ch)
            elif ch == "'" and not in_double:
                in_single = not in_single
                buf.append(ch)
            elif ch == "," and not in_single and not in_double:
                token = "".join(buf).strip()
                if token:
                    items.append(_parse_toml_value(token))
                buf = []
            else:
                buf.append(ch)
        tail = "".join(buf).strip()
        if tail:
            items.append(_parse_toml_value(tail))
        return items
    if re.fullmatch(r"[+-]?\d+", val):
        return int(val)
    if re.fullmatch(r"[+-]?\d+\.\d+", val):
        return float(val)
    return val


def _parse_simple_toml(text: str) -> Dict[str, Any]:
    """Parse flat and single-section TOML keys needed for .agy-bridge-policy.toml."""
    data: Dict[str, Any] = {}
    current_section: Optional[str] = None
    lines = text.splitlines()
    idx = 0
    while idx < len(lines):
        cleaned = _strip_toml_comment(lines[idx]).strip()
        idx += 1
        if not cleaned:
            continue
        if cleaned.startswith("[") and cleaned.endswith("]"):
            current_section = cleaned[1:-1].strip().strip('"').strip("'")
            if current_section and current_section not in data:
                data[current_section] = {}
            continue
        if "=" not in cleaned:
            continue
        key_raw, val_raw = cleaned.split("=", 1)
        key = key_raw.strip().strip('"').strip("'")
        val_acc = val_raw.strip()
        if val_acc.startswith("[") and not val_acc.endswith("]"):
            while idx < len(lines):
                nxt = _strip_toml_comment(lines[idx]).strip()
                idx += 1
                if nxt:
                    val_acc += " " + nxt
                if val_acc.endswith("]"):
                    break
        parsed_val = _parse_toml_value(val_acc)
        if current_section and isinstance(data.get(current_section), dict):
            data[current_section][key] = parsed_val
        else:
            data[key] = parsed_val
    return data


def extract_remote_host(remote_url: str) -> str:
    """Extract normalized lowercase hostname from HTTPS, SSH, git, or SCP remote URL."""
    raw = (remote_url or "").strip()
    if not raw:
        return ""
    scp = _SCP_REMOTE_RE.match(raw)
    if scp:
        return scp.group("host").strip("[]").lower()
    parsed = urlparse(raw)
    if parsed.hostname:
        return parsed.hostname.strip("[]").lower()
    return ""


def _is_private_or_local_host(host: str) -> bool:
    if not host:
        return False
    if host in ("localhost", "localhost.localdomain"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return bool(ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved)


def is_remote_blocked_for_github_sync(remote_url: str, policy: Dict[str, Any]) -> Tuple[bool, str]:
    """Return (blocked, reason) for GitHub sync/MCP outbound access."""
    tier = str(policy.get("tier") or "sanitized_patch").strip().lower()
    if tier == "airgap":
        return True, "Policy tier='airgap' forbids github_sync and outbound dispatch."

    raw_url = (remote_url or "").strip()
    host = extract_remote_host(raw_url)
    patterns = list(policy.get("blocked_remote_patterns") or ())
    for pat in DEFAULT_BLOCKED_REMOTE_PATTERNS:
        if pat not in patterns:
            patterns.append(pat)

    if host:
        if host == "wd.in" or host.endswith(".wd.in"):
            return True, f"Remote host '{host}' matches blocked corporate domain '*.wd.in'."
        if _is_private_or_local_host(host):
            return True, f"Remote host '{host}' is a private RFC1918/loopback address."
        for pat in patterns:
            p_low = pat.lower().strip()
            if p_low and (fnmatch.fnmatch(host, p_low) or fnmatch.fnmatch(raw_url.lower(), p_low)):
                return True, f"Remote '{host}' matches blocked_remote_patterns entry '{pat}'."

    allowed = [str(item).strip() for item in (policy.get("allowed_github_remotes") or ()) if str(item).strip()]
    if allowed and raw_url:
        parsed_slug = None
        if "github.com" in raw_url.lower():
            scp = _SCP_REMOTE_RE.match(raw_url)
            if scp and host == "github.com":
                parsed_slug = scp.group("path").rstrip("/")
            else:
                parsed = urlparse(raw_url)
                parsed_slug = parsed.path.strip("/")
            if parsed_slug and parsed_slug.endswith(".git"):
                parsed_slug = parsed_slug[:-4]

        candidates = [c for c in (raw_url, host, parsed_slug) if c]
        matched = any(
            fnmatch.fnmatch(cand.lower(), allow.lower())
            for cand in candidates
            for allow in allowed
        )
        if not matched:
            return True, f"Remote '{raw_url}' is not permitted by allowed_github_remotes."

    return False, ""


def _read_git_remotes(repo_root: Path) -> Dict[str, str]:
    if not repo_root.exists():
        return {}
    proc = _run_git(["remote"], repo_root)
    if proc.returncode != 0:
        return {}
    remotes: Dict[str, str] = {}
    for name in (ln.strip() for ln in proc.stdout.splitlines() if ln.strip()):
        url_proc = _run_git(["remote", "get-url", name], repo_root)
        if url_proc.returncode == 0:
            remotes[name] = url_proc.stdout.strip()
    return remotes


def load_repo_policy(repo_root: Optional[Union[str, Path]]) -> Dict[str, Any]:
    """Load .agy-bridge-policy.toml with safe defaults and anti-exfiltration checks."""
    policy: Dict[str, Any] = {
        "tier": "sanitized_patch",
        "allowed_github_remotes": [],
        "blocked_remote_patterns": list(DEFAULT_BLOCKED_REMOTE_PATTERNS),
        "verify_cmd": None,
        "max_repair_rounds": DEFAULT_MAX_REPAIR_ROUNDS,
        "policy_path": None,
        "remotes": {},
        "github_sync_allowed": True,
        "github_sync_block_reason": None,
    }
    if repo_root is None:
        return policy

    root = Path(repo_root)
    toml_path = root / ".agy-bridge-policy.toml"
    if toml_path.is_file():
        raw = _parse_simple_toml(toml_path.read_text(encoding="utf-8"))
        flat: Dict[str, Any] = {}
        for key, value in raw.items():
            if isinstance(value, dict):
                flat.update(value)
            else:
                flat[key] = value

        if "tier" in flat and str(flat["tier"]).strip():
            policy["tier"] = str(flat["tier"]).strip()
        if isinstance(flat.get("allowed_github_remotes"), list):
            policy["allowed_github_remotes"] = [str(x).strip() for x in flat["allowed_github_remotes"] if str(x).strip()]
        if isinstance(flat.get("blocked_remote_patterns"), list):
            merged_patterns = list(DEFAULT_BLOCKED_REMOTE_PATTERNS)
            for item in flat["blocked_remote_patterns"]:
                val = str(item).strip()
                if val and val not in merged_patterns:
                    merged_patterns.append(val)
            policy["blocked_remote_patterns"] = merged_patterns
        if "verify_cmd" in flat and flat["verify_cmd"]:
            policy["verify_cmd"] = flat["verify_cmd"]
        if "max_repair_rounds" in flat:
            policy["max_repair_rounds"] = max(0, int(flat["max_repair_rounds"]))
        policy["policy_path"] = str(toml_path)

    remotes = _read_git_remotes(root)
    policy["remotes"] = remotes

    if str(policy["tier"]).lower() == "airgap":
        policy["github_sync_allowed"] = False
        policy["github_sync_block_reason"] = "Policy tier='airgap' forbids github_sync and outbound dispatch."
        return policy

    for r_name, r_url in remotes.items():
        blocked, reason = is_remote_blocked_for_github_sync(r_url, policy)
        if blocked:
            policy["github_sync_allowed"] = False
            policy["github_sync_block_reason"] = f"remote '{r_name}': {reason}"
            break

    return policy


def _normalize_rel_set(items: Sequence[str]) -> Set[str]:
    result: Set[str] = set()
    for item in items:
        cleaned = str(item).replace("\\", "/").strip()
        while cleaned.startswith("./"):
            cleaned = cleaned[2:]
        cleaned = cleaned.lstrip("/")
        if cleaned:
            result.add(cleaned)
    return result


def _find_overlapping_write_sets(subtasks: Sequence[Dict[str, Any]]) -> List[str]:
    seen: Dict[str, str] = {}
    overlaps: Set[str] = set()
    for idx, task in enumerate(subtasks):
        tid = str(task.get("task_id") or f"slot-{idx}")
        raw_paths = task.get("write_set") or task.get("target_files") or task.get("files") or ()
        for path in _normalize_rel_set(raw_paths):
            prev = seen.get(path)
            if prev is not None and prev != tid:
                overlaps.add(path)
            else:
                seen[path] = tid
    return sorted(overlaps)


def evaluate_factory_route(spec: Dict[str, Any]) -> Dict[str, Any]:
    """Evaluate all 6 quantitative routing gates for web_patch_factory vs local_agy_swarm."""
    subtasks = spec.get("subtasks") or []
    explicit_disjoint = bool(spec.get("write_set_disjoint", True))
    overlaps = _find_overlapping_write_sets(subtasks) if subtasks else []
    write_set_disjoint = explicit_disjoint and len(overlaps) == 0

    contract_committed = bool(spec.get("contract_committed", False))
    max_reverse_imports = int(spec.get("max_reverse_imports", 0))
    context_pack_bytes = int(spec.get("context_pack_bytes", 0))

    raw_target = spec.get("target_files")
    if isinstance(raw_target, (list, tuple, set)):
        target_files_count = len(raw_target)
    elif raw_target is not None:
        target_files_count = int(raw_target)
    elif subtasks:
        target_files_count = max(
            len(_normalize_rel_set(st.get("write_set") or st.get("target_files") or st.get("files") or ()))
            for st in subtasks
        )
    else:
        target_files_count = 0

    est_diff_loc = int(spec.get("est_diff_loc", 0))
    local_verify_sec = float(spec.get("local_verify_sec", 0.0))

    failed_gates: List[str] = []
    if not write_set_disjoint:
        failed_gates.append("write_set_disjoint")
    if not contract_committed:
        failed_gates.append("contract_committed")
    if max_reverse_imports > MAX_FACTORY_REVERSE_IMPORTS:
        failed_gates.append("max_reverse_imports")
    if context_pack_bytes > MAX_FACTORY_CONTEXT_BYTES:
        failed_gates.append("context_pack_bytes")
    if target_files_count > MAX_FACTORY_TARGET_FILES:
        failed_gates.append("target_files")
    if est_diff_loc > MAX_FACTORY_DIFF_LOC or local_verify_sec > MAX_FACTORY_VERIFY_SEC:
        failed_gates.append("est_diff_loc_or_local_verify_sec")

    eligible = len(failed_gates) == 0
    return {
        "eligible": eligible,
        "route": "web_patch_factory" if eligible else "local_agy_swarm",
        "failed_gates": failed_gates,
        "overlapping_files": overlaps,
        "metrics": {
            "write_set_disjoint": write_set_disjoint,
            "contract_committed": contract_committed,
            "max_reverse_imports": max_reverse_imports,
            "context_pack_bytes": context_pack_bytes,
            "target_files": target_files_count,
            "est_diff_loc": est_diff_loc,
            "local_verify_sec": local_verify_sec,
        },
    }


def _is_docstring_stmt(stmt: ast.stmt) -> bool:
    if not isinstance(stmt, ast.Expr):
        return False
    val = stmt.value
    return isinstance(val, ast.Constant) and isinstance(val.value, str)


def _collect_func_replacements(
    stmts: Sequence[ast.stmt],
    lines: List[str],
    edits: List[Tuple[int, int, str]],
) -> None:
    for stmt in stmts:
        if isinstance(stmt, ast.ClassDef):
            _collect_func_replacements(stmt.body, lines, edits)
            continue
        if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not stmt.body:
            continue

        first_stmt = stmt.body[0]
        end_lineno = getattr(stmt, "end_lineno", None) or first_stmt.lineno
        is_already_ellipsis = (
            len(stmt.body) == 1
            and isinstance(first_stmt, ast.Expr)
            and isinstance(first_stmt.value, ast.Constant)
            and first_stmt.value.value is Ellipsis
        )
        if is_already_ellipsis:
            continue

        line_idx = first_stmt.lineno - 1
        prefix_before_stmt = lines[line_idx][: first_stmt.col_offset]
        if prefix_before_stmt.strip():
            # SAFETY: single-line suite `def f(): stmt` shares line with header; preserve signature up to colon.
            header_part = prefix_before_stmt.rstrip()
            newline = "\n" if lines[end_lineno - 1].endswith("\n") else ""
            edits.append((first_stmt.lineno, end_lineno, f"{header_part} ...{newline}"))
            continue

        if _is_docstring_stmt(first_stmt):
            doc_end = getattr(first_stmt, "end_lineno", None) or first_stmt.lineno
            if len(stmt.body) == 1:
                continue
            indent = " " * first_stmt.col_offset
            newline = "\n" if lines[end_lineno - 1].endswith("\n") else ""
            edits.append((doc_end + 1, end_lineno, f"{indent}...{newline}"))
        else:
            indent = " " * first_stmt.col_offset
            newline = "\n" if lines[end_lineno - 1].endswith("\n") else ""
            edits.append((first_stmt.lineno, end_lineno, f"{indent}...{newline}"))


def extract_python_interface_stub(source: str) -> str:
    """Strip Python function/method bodies to '...' while keeping imports, classes, signatures, and docstrings."""
    if not source.strip():
        return source
    tree = ast.parse(source)
    lines = source.splitlines(keepends=True)
    edits: List[Tuple[int, int, str]] = []
    _collect_func_replacements(tree.body, lines, edits)
    if not edits:
        return source

    out_lines = list(lines)
    for start_line, end_line, replacement in sorted(edits, key=lambda item: item[0], reverse=True):
        out_lines[start_line - 1 : end_line] = [replacement]
    return "".join(out_lines)


def _compress_diagnostic(text: str, limit: int = MAX_DIAGNOSTIC_BYTES) -> str:
    raw = (text or "").strip()
    encoded = raw.encode("utf-8", errors="replace")
    if len(encoded) <= limit:
        return raw
    prefix = "...[truncated]...\n"
    keep_bytes = max(64, limit - len(prefix.encode("utf-8")))
    tail = encoded[-keep_bytes:].decode("utf-8", errors="ignore")
    return prefix + tail


def _run_bounded_command(
    cmd: Union[str, Sequence[str]],
    cwd: Path,
    timeout_sec: float = MAX_LOCAL_VERIFY_SECONDS,
) -> Tuple[int, str]:
    bounded = min(max(0.5, float(timeout_sec)), MAX_LOCAL_VERIFY_SECONDS)
    use_shell = isinstance(cmd, str)
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        shell=use_shell,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
    )
    try:
        output, _ = proc.communicate(timeout=bounded)
        return proc.returncode, output or ""
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        out_tail, _ = proc.communicate()
        return 124, f"Command timed out after {bounded:.1f}s\n{out_tail or ''}"


def _find_unslop_script() -> Optional[Path]:
    env_path = os.environ.get("AGY_UNSLOP_SCAN_PATH", "").strip()
    if env_path:
        candidate = Path(env_path)
        if candidate.is_file():
            return candidate
    home_candidate = Path.home().joinpath(*_UNSLOP_REL_PARTS)
    if home_candidate.is_file():
        return home_candidate
    return None


def _extract_response_text(result: Any) -> Tuple[str, Optional[str]]:
    if isinstance(result, str):
        return result, None
    if isinstance(result, dict):
        text = (
            result.get("text")
            or result.get("response")
            or result.get("patch")
            or result.get("output")
            or ""
        )
        sid = result.get("session_id")
        return str(text), (str(sid) if sid else None)
    return str(result or ""), None


def _remove_worktree(repo_root: Path, wt_dir: Path) -> None:
    proc = _run_git(["worktree", "remove", "--force", str(wt_dir)], repo_root)
    if proc.returncode != 0 and wt_dir.exists():
        shutil.rmtree(wt_dir, ignore_errors=True)
    _run_git(["worktree", "prune"], repo_root)


class PatchFactoryOrchestrator:
    """Orchestrates isolated detached-worktree patch compile-repair loops and batch pre-merge."""

    def __init__(
        self,
        repo_root: Optional[Union[str, Path]] = None,
        *,
        dispatch_fn: Optional[Callable[..., Any]] = None,
        worktree_base_dir: Optional[Union[str, Path]] = None,
        unslop_cmd: Optional[Sequence[str]] = None,
    ) -> None:
        self.repo_root = Path(repo_root or Path.cwd()).resolve()
        self.dispatch_fn = dispatch_fn
        self.worktree_base_dir = Path(worktree_base_dir).resolve() if worktree_base_dir else None
        self.unslop_cmd = list(unslop_cmd) if unslop_cmd else None

    def _dispatch(self, prompt: str, *, slot_hint: Optional[str], session_id: str) -> Any:
        if self.dispatch_fn is None:
            raise RuntimeError("No dispatch_fn configured on PatchFactoryOrchestrator.")
        return self.dispatch_fn(prompt, slot_hint=slot_hint, session_id=session_id)

    def _run_unslop_gate(self, wt_dir: Path) -> Tuple[bool, str]:
        if self.unslop_cmd:
            rc, out = _run_bounded_command([*self.unslop_cmd, "--worktree", "--repo", str(wt_dir)], wt_dir)
            return rc == 0, out
        script = _find_unslop_script()
        if script is not None:
            rc, out = _run_bounded_command(
                [sys.executable, "-B", str(script), "--worktree", "--repo", str(wt_dir)],
                wt_dir,
            )
            return rc == 0, out
        return True, ""

    def run_task(
        self,
        task_id: str,
        prompt: str,
        *,
        base_commit: str = "HEAD",
        verify_cmd: Optional[Union[str, Sequence[str]]] = None,
        max_repair_rounds: Optional[int] = None,
        slot_hint: Optional[str] = None,
        session_id: Optional[str] = None,
        run_unslop: bool = True,
        quarantine_on_fail: bool = False,
        allowed_files: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        clean_id = _validate_task_id(task_id)
        policy = load_repo_policy(self.repo_root)
        if str(policy.get("tier") or "").lower() == "airgap":
            return {
                "status": "NOT VERIFIED",
                "task_id": clean_id,
                "blocked": True,
                "reason": "AIRGAP_POLICY_BLOCKED: outbound dispatch is forbidden under tier='airgap'.",
                "rounds": 0,
                "ref": None,
                "commit": None,
            }

        repair_rounds = (
            max(0, int(max_repair_rounds))
            if max_repair_rounds is not None
            else int(policy.get("max_repair_rounds", DEFAULT_MAX_REPAIR_ROUNDS))
        )
        effective_verify = verify_cmd if verify_cmd is not None else policy.get("verify_cmd")
        allowed_set = _normalize_rel_set(allowed_files) if allowed_files is not None else None

        base_proc = _run_git(["rev-parse", "--verify", base_commit], self.repo_root, check=True)
        base_sha = base_proc.stdout.strip()

        if self.worktree_base_dir is not None:
            self.worktree_base_dir.mkdir(parents=True, exist_ok=True)
            wt_dir = self.worktree_base_dir / f"wt_{clean_id}_{uuid.uuid4().hex[:8]}"
            cleanup_parent = False
        else:
            parent_tmp = Path(tempfile.mkdtemp(prefix=f"agy_pf_{clean_id}_"))
            wt_dir = parent_tmp / "wt"
            cleanup_parent = True

        active_session = session_id or f"pf-{clean_id}-{uuid.uuid4().hex[:6]}"
        current_prompt = prompt
        last_error = ""
        verified_ok = False
        total_attempts = 1 + repair_rounds

        try:
            _run_git(["worktree", "add", "--detach", str(wt_dir), base_sha], self.repo_root, check=True)
            for round_idx in range(1, total_attempts + 1):
                _run_git(["reset", "--hard", base_sha], wt_dir, check=True)
                _run_git(["clean", "-fd"], wt_dir, check=True)

                try:
                    raw_resp = self._dispatch(current_prompt, slot_hint=slot_hint, session_id=active_session)
                except Exception as exc:
                    last_error = _compress_diagnostic(f"dispatch_error: {exc}")
                    current_prompt = (
                        f"Repair round {round_idx}/{total_attempts} for {clean_id}. "
                        f"Previous attempt failed:\n{last_error}\nEmit a valid AGY_PATCH_V1 patch."
                    )
                    continue

                resp_text, returned_sid = _extract_response_text(raw_resp)
                if returned_sid:
                    active_session = returned_sid

                try:
                    envelope = parse_patch_v1(resp_text)
                    if allowed_set is not None:
                        disallowed = [
                            fp.path for fp in envelope.files if next(iter(_normalize_rel_set([fp.path])), fp.path) not in allowed_set
                        ]
                        if disallowed:
                            raise PatchError(f"WRITE_SET_VIOLATION: files outside write_set: {disallowed}")
                    apply_res = apply_patch_v1(envelope, wt_dir, base_commit=base_sha)
                except PatchError as exc:
                    last_error = _compress_diagnostic(f"patch_error: {exc}")
                    current_prompt = (
                        f"Repair round {round_idx}/{total_attempts} for {clean_id}. "
                        f"Patch parse/apply failed:\n{last_error}\n"
                        "Fix the AGY_PATCH_V1 block and emit complete SEARCH/REPLACE hunks with zero lazy elisions."
                    )
                    continue

                if effective_verify:
                    rc, out = _run_bounded_command(effective_verify, wt_dir, MAX_LOCAL_VERIFY_SECONDS)
                    if rc != 0:
                        last_error = _compress_diagnostic(f"verify_failed (exit={rc}):\n{out}")
                        current_prompt = (
                            f"Repair round {round_idx}/{total_attempts} for {clean_id}. "
                            f"Verification failed:\n{last_error}\n"
                            "Emit an updated AGY_PATCH_V1 patch relative to base commit."
                        )
                        continue

                if run_unslop:
                    unslop_ok, unslop_out = self._run_unslop_gate(wt_dir)
                    if not unslop_ok:
                        last_error = _compress_diagnostic(f"unslop_failed:\n{unslop_out}")
                        current_prompt = (
                            f"Repair round {round_idx}/{total_attempts} for {clean_id}. "
                            f"Anti-slop gate failed:\n{last_error}\n"
                            "Remove debug leftovers, dead commented code, or swallowed exceptions."
                        )
                        continue

                _run_git(["add", "-A"], wt_dir, check=True)
                status_proc = _run_git(["status", "--porcelain=v1"], wt_dir, check=True)
                if status_proc.stdout.strip():
                    _run_git(
                        [
                            "-c",
                            "user.name=agy-patch-factory",
                            "-c",
                            "user.email=agy-bridge@local",
                            "commit",
                            "-m",
                            f"agy-bridge(patch-factory): verified {clean_id}",
                        ],
                        wt_dir,
                        check=True,
                    )
                commit_sha = _run_git(["rev-parse", "HEAD"], wt_dir, check=True).stdout.strip()
                verified_ref = f"refs/bridge/verified/{clean_id}"
                _run_git(["update-ref", verified_ref, commit_sha], self.repo_root, check=True)
                verified_ok = True

                return {
                    "status": "VERIFIED",
                    "task_id": clean_id,
                    "ref": verified_ref,
                    "commit": commit_sha,
                    "base_commit": base_sha,
                    "rounds": round_idx,
                    "applied_files": apply_res["applied_files"],
                    "tiers_used": apply_res["tiers_used"],
                    "net_loc": apply_res["net_loc"],
                    "session_id": active_session,
                }

            return {
                "status": "NOT VERIFIED",
                "task_id": clean_id,
                "ref": None,
                "commit": None,
                "base_commit": base_sha,
                "rounds": total_attempts,
                "last_error": last_error,
                "session_id": active_session,
                "worktree": str(wt_dir) if quarantine_on_fail else None,
            }
        finally:
            if verified_ok or not quarantine_on_fail:
                _remove_worktree(self.repo_root, wt_dir)
                if cleanup_parent and wt_dir.parent.exists():
                    shutil.rmtree(wt_dir.parent, ignore_errors=True)

    def run_batch(
        self,
        batch_id: str,
        subtasks: Sequence[Dict[str, Any]],
        *,
        base_commit: str = "HEAD",
        verify_cmd: Optional[Union[str, Sequence[str]]] = None,
        max_repair_rounds: Optional[int] = None,
        max_workers: Optional[int] = None,
        run_unslop: bool = True,
    ) -> Dict[str, Any]:
        clean_batch_id = _validate_task_id(batch_id)
        policy = load_repo_policy(self.repo_root)
        if str(policy.get("tier") or "").lower() == "airgap":
            return {
                "status": "NOT VERIFIED",
                "batch_id": clean_batch_id,
                "blocked": True,
                "reason": "AIRGAP_POLICY_BLOCKED: outbound dispatch is forbidden under tier='airgap'.",
                "results": {},
            }

        if not subtasks:
            return {
                "status": "NOT VERIFIED",
                "batch_id": clean_batch_id,
                "reason": "EMPTY_BATCH: no subtasks provided.",
                "results": {},
            }

        overlaps = _find_overlapping_write_sets(subtasks)
        if overlaps:
            return {
                "status": "NOT VERIFIED",
                "batch_id": clean_batch_id,
                "reason": f"WRITE_SET_CONFLICT: overlapping write_set files {overlaps}",
                "overlapping_files": overlaps,
                "results": {},
            }

        base_sha = _run_git(["rev-parse", "--verify", base_commit], self.repo_root, check=True).stdout.strip()
        worker_count = min(MAX_PARALLEL_SLOTS, len(subtasks), max(1, int(max_workers or MAX_PARALLEL_SLOTS)))

        results: Dict[str, Dict[str, Any]] = {}
        ordered_ids: List[str] = []

        def _exec_subtask(spec: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
            tid = _validate_task_id(str(spec["task_id"]))
            allowed = spec.get("write_set") or spec.get("target_files") or spec.get("files")
            res = self.run_task(
                tid,
                str(spec["prompt"]),
                base_commit=base_sha,
                verify_cmd=spec.get("verify_cmd"),
                max_repair_rounds=spec.get("max_repair_rounds", max_repair_rounds),
                slot_hint=spec.get("slot_hint") or tid,
                session_id=spec.get("session_id"),
                run_unslop=run_unslop,
                allowed_files=allowed,
            )
            return tid, res

        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            futures = [pool.submit(_exec_subtask, item) for item in subtasks]
            for fut in futures:
                tid, res = fut.result()
                ordered_ids.append(tid)
                results[tid] = res

        failed_tasks = [tid for tid in ordered_ids if results[tid].get("status") != "VERIFIED"]
        if failed_tasks:
            return {
                "status": "NOT VERIFIED",
                "batch_id": clean_batch_id,
                "reason": f"SUBTASK_FAILED: {failed_tasks}",
                "failed_tasks": failed_tasks,
                "results": results,
            }

        merge_parent = Path(tempfile.mkdtemp(prefix=f"wt_batch_{clean_batch_id}_merge_"))
        merge_wt = merge_parent / "wt"
        verified_refs = [str(results[tid]["ref"]) for tid in ordered_ids]

        try:
            _run_git(["worktree", "add", "--detach", str(merge_wt), base_sha], self.repo_root, check=True)
            for ref in verified_refs:
                merge_proc = _run_git(
                    [
                        "-c",
                        "user.name=agy-patch-factory",
                        "-c",
                        "user.email=agy-bridge@local",
                        "merge",
                        "--no-ff",
                        "--no-commit",
                        ref,
                    ],
                    merge_wt,
                )
                if merge_proc.returncode != 0:
                    _run_git(["merge", "--abort"], merge_wt)
                    detail = _compress_diagnostic(merge_proc.stderr or merge_proc.stdout)
                    return {
                        "status": "NOT VERIFIED",
                        "batch_id": clean_batch_id,
                        "reason": f"OCTOPUS_MERGE_CONFLICT on {ref}: {detail}",
                        "verified_refs": verified_refs,
                        "results": results,
                    }
                status_proc = _run_git(["status", "--porcelain=v1"], merge_wt, check=True)
                if status_proc.stdout.strip():
                    _run_git(
                        [
                            "-c",
                            "user.name=agy-patch-factory",
                            "-c",
                            "user.email=agy-bridge@local",
                            "commit",
                            "-m",
                            f"agy-bridge(octopus-gate): {ref}",
                        ],
                        merge_wt,
                        check=True,
                    )

            batch_verify = verify_cmd if verify_cmd is not None else policy.get("verify_cmd")
            if batch_verify:
                rc, out = _run_bounded_command(batch_verify, merge_wt, MAX_LOCAL_VERIFY_SECONDS)
                if rc != 0:
                    return {
                        "status": "NOT VERIFIED",
                        "batch_id": clean_batch_id,
                        "reason": f"BATCH_VERIFY_FAILED (exit={rc}): {_compress_diagnostic(out)}",
                        "verified_refs": verified_refs,
                        "results": results,
                    }

            return {
                "status": "VERIFIED",
                "batch_id": clean_batch_id,
                "base_commit": base_sha,
                "verified_refs": verified_refs,
                "results": results,
            }
        finally:
            _remove_worktree(self.repo_root, merge_wt)
            shutil.rmtree(merge_parent, ignore_errors=True)


def land_verified_refs(
    repo_root: Union[str, Path],
    task_ids: Sequence[str],
    *,
    verify_cmd: Optional[Union[str, Sequence[str]]] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Safely merge verified refs into a clean repo_root and clean up refs after smoke pass."""
    root = Path(repo_root).resolve()
    if not task_ids:
        return {"ok": False, "status": "NOT VERIFIED", "error": "No task_ids provided to land."}

    clean_ids = [_validate_task_id(tid) for tid in task_ids]
    refs = [f"refs/bridge/verified/{tid}" for tid in clean_ids]

    status_proc = _run_git(["status", "--porcelain=v1", "-uall"], root, check=True)
    if status_proc.stdout.strip():
        return {
            "ok": False,
            "status": "NOT VERIFIED",
            "error": "DIRTY_WORKING_TREE: commit or stash uncommitted changes before landing verified refs.",
        }

    for ref in refs:
        verify_ref = _run_git(["rev-parse", "--verify", "--quiet", ref], root)
        if verify_ref.returncode != 0:
            return {
                "ok": False,
                "status": "NOT VERIFIED",
                "error": f"MISSING_VERIFIED_REF: {ref} does not exist.",
            }

    prev_head = _run_git(["rev-parse", "HEAD"], root, check=True).stdout.strip()

    if dry_run:
        tmp_parent = Path(tempfile.mkdtemp(prefix="agy_land_dry_"))
        tmp_wt = tmp_parent / "wt"
        try:
            _run_git(["worktree", "add", "--detach", str(tmp_wt), prev_head], root, check=True)
            for ref in refs:
                m_proc = _run_git(
                    [
                        "-c",
                        "user.name=agy-patch-factory",
                        "-c",
                        "user.email=agy-bridge@local",
                        "merge",
                        "--no-ff",
                        ref,
                    ],
                    tmp_wt,
                )
                if m_proc.returncode != 0:
                    _run_git(["merge", "--abort"], tmp_wt)
                    return {
                        "ok": False,
                        "status": "NOT VERIFIED",
                        "dry_run": True,
                        "error": f"DRY_RUN_MERGE_CONFLICT on {ref}: {_compress_diagnostic(m_proc.stderr or m_proc.stdout)}",
                    }
            return {
                "ok": True,
                "status": "VERIFIED",
                "dry_run": True,
                "prev_head": prev_head,
                "landed_refs": refs,
                "cleaned_refs": [],
            }
        finally:
            _remove_worktree(root, tmp_wt)
            shutil.rmtree(tmp_parent, ignore_errors=True)

    landed: List[str] = []
    for ref in refs:
        merge_proc = _run_git(
            [
                "-c",
                "user.name=agy-patch-factory",
                "-c",
                "user.email=agy-bridge@local",
                "merge",
                "--no-ff",
                "-m",
                f"agy-bridge(land): merge {ref}",
                ref,
            ],
            root,
        )
        if merge_proc.returncode != 0:
            _run_git(["merge", "--abort"], root)
            _run_git(["reset", "--hard", prev_head], root, check=True)
            return {
                "ok": False,
                "status": "NOT VERIFIED",
                "dry_run": False,
                "rolled_back": True,
                "prev_head": prev_head,
                "error": f"LAND_MERGE_CONFLICT on {ref}: {_compress_diagnostic(merge_proc.stderr or merge_proc.stdout)}",
            }
        landed.append(ref)

    if verify_cmd:
        rc, out = _run_bounded_command(verify_cmd, root, MAX_LOCAL_VERIFY_SECONDS)
        if rc != 0:
            _run_git(["reset", "--hard", prev_head], root, check=True)
            return {
                "ok": False,
                "status": "NOT VERIFIED",
                "dry_run": False,
                "rolled_back": True,
                "prev_head": prev_head,
                "error": f"LAND_SMOKE_FAILED (exit={rc}): {_compress_diagnostic(out)}",
            }

    for ref in landed:
        _run_git(["update-ref", "-d", ref], root, check=True)

    new_head = _run_git(["rev-parse", "HEAD"], root, check=True).stdout.strip()
    return {
        "ok": True,
        "status": "VERIFIED",
        "dry_run": False,
        "rolled_back": False,
        "prev_head": prev_head,
        "new_head": new_head,
        "landed_refs": landed,
        "cleaned_refs": landed,
    }


def _load_spec_arg(spec_arg: str) -> Dict[str, Any]:
    candidate = Path(spec_arg)
    if candidate.is_file():
        return json.loads(candidate.read_text(encoding="utf-8"))
    return json.loads(spec_arg)


def cmd_factory(args: argparse.Namespace) -> int:
    """CLI entrypoint for `agy-bridge factory`."""
    repo_arg = getattr(args, "repo", None) or getattr(args, "project", None) or "."
    spec_raw = getattr(args, "spec", None)
    dry_run = bool(getattr(args, "dry_run", False))
    as_json = bool(getattr(args, "json", False))

    if not spec_raw:
        msg = "Missing --spec JSON file or payload."
        if as_json:
            print(json.dumps({"ok": False, "error": msg}, indent=2))
        else:
            print(msg, file=sys.stderr)
        return 1

    try:
        spec = _load_spec_arg(str(spec_raw))
    except (OSError, json.JSONDecodeError) as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"Invalid --spec: {exc}", file=sys.stderr)
        return 1

    route_eval = evaluate_factory_route(spec)
    policy = load_repo_policy(Path(repo_arg).resolve())
    if dry_run:
        payload = {"ok": route_eval["eligible"], "dry_run": True, "route_eval": route_eval, "policy": policy}
        if as_json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"route={route_eval['route']} eligible={route_eval['eligible']} failed={route_eval['failed_gates']}")
        return 0 if route_eval["eligible"] else 1

    if str(policy.get("tier") or "").lower() == "airgap":
        payload = {"ok": False, "status": "NOT VERIFIED", "blocked": True, "reason": "AIRGAP_POLICY_BLOCKED"}
        if as_json:
            print(json.dumps(payload, indent=2))
        else:
            print("factory blocked by airgap policy", file=sys.stderr)
        return 1

    if not route_eval["eligible"]:
        payload = {"ok": False, "status": "NOT VERIFIED", "route_eval": route_eval}
        if as_json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"factory ineligible ({route_eval['route']}): {route_eval['failed_gates']}", file=sys.stderr)
        return 1

    orch = PatchFactoryOrchestrator(Path(repo_arg).resolve())
    try:
        if spec.get("subtasks"):
            res = orch.run_batch(
                str(spec.get("batch_id") or "batch"),
                spec["subtasks"],
                base_commit=str(spec.get("base_commit") or "HEAD"),
                verify_cmd=spec.get("verify_cmd"),
                max_repair_rounds=spec.get("max_repair_rounds"),
            )
        else:
            res = orch.run_task(
                str(spec.get("task_id") or "task"),
                str(spec.get("prompt") or ""),
                base_commit=str(spec.get("base_commit") or "HEAD"),
                verify_cmd=spec.get("verify_cmd"),
                max_repair_rounds=spec.get("max_repair_rounds"),
            )
    except Exception as exc:
        if as_json:
            print(json.dumps({"ok": False, "status": "NOT VERIFIED", "error": str(exc)}, indent=2))
        else:
            print(f"factory failed: {exc}", file=sys.stderr)
        return 1

    if as_json:
        print(json.dumps(res, indent=2))
    else:
        print(f"status={res.get('status')}")
    return 0 if res.get("status") == "VERIFIED" else 1


def cmd_land(args: argparse.Namespace) -> int:
    """CLI entrypoint for `agy-bridge land`."""
    repo_arg = getattr(args, "repo", None) or getattr(args, "project", None) or "."
    task_ids = list(getattr(args, "task_ids", None) or ())
    verify_cmd = getattr(args, "verify_cmd", None)
    dry_run = bool(getattr(args, "dry_run", False))
    as_json = bool(getattr(args, "json", False))

    res = land_verified_refs(
        Path(repo_arg).resolve(),
        task_ids,
        verify_cmd=verify_cmd,
        dry_run=dry_run,
    )
    if as_json:
        print(json.dumps(res, indent=2))
    else:
        if res.get("ok"):
            print(f"Landed {len(res.get('landed_refs', []))} verified ref(s).")
        else:
            print(f"land failed: {res.get('error')}", file=sys.stderr)
    return 0 if res.get("ok") else 1
