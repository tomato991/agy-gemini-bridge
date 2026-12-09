#!/usr/bin/env python3
"""Subprocess wrapper for AGY swarm workers that spills and compacts noisy output."""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore

_HERE = Path(__file__).resolve()
_REPO_ROOT = _HERE.parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

_PASS_BYTES_LIMIT = 4096
_MAX_OUTPUT_CHARS = 3000
_MAX_OUTPUT_BYTES = 3500
_PYTEST_CMD_RE = re.compile(r"(?:^|[\s/;&|])pytest(?:\.py)?(?:\s|$)")
_PYTEST_ADDOPTS_DEFAULT = "-q --tb=short --maxfail=5 --no-header"


def _cache_dir() -> Path:
    ov = str(os.environ.get("AGY_GUARD_CACHE_DIR") or "").strip()
    if ov:
        return Path(os.path.expanduser(ov))
    return Path.home() / ".cache" / "agy-guard"


def _redact_secrets(text: str) -> str:
    if not text:
        return text
    cur: Optional[str] = None
    with contextlib.suppress(Exception):
        import sanitizer  # type: ignore

        cur = str(sanitizer.redact_text(text)[0])
    if cur is None:
        cur = re.sub(
            r"-----BEGIN [A-Z0-9 ]{0,64}PRIVATE KEY-----.*?-----END [A-Z0-9 ]{0,64}PRIVATE KEY-----",
            "[REDACTED_PRIVATE_KEY]",
            text,
            flags=re.S,
        )
        cur = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}", r"\1[REDACTED_BEARER_TOKEN]", cur)
        cur = re.sub(r"(://)[^/\s:@]+:[^/\s@]+@", r"\1[REDACTED_CREDS]@", cur)
        cur = re.sub(r"\b(?:sk-|github_pat_|gh[pours]_|AIza|AKIA)[A-Za-z0-9._-]{8,}", "[REDACTED_TOKEN]", cur)
    return re.sub(r"\bglpat-[A-Za-z0-9._-]{8,}", "[REDACTED_GITLAB_TOKEN]", cur)


def _head_tail(text: str, max_chars: int) -> str:
    s = (text or "").strip()
    if len(s) <= max_chars:
        return s
    half = max(60, (max_chars - 24) // 2)
    return s[:half].rstrip() + "\n...[truncated]...\n" + s[-half:].lstrip()


def _spill_raw_log(raw_bytes: bytes, sha16: str) -> Path:
    base = _cache_dir()
    base.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(base, 0o700)
    log_dir = base / "cmd_logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(log_dir, 0o700)
    target = log_dir / f"{sha16}.log"
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_log_", dir=str(log_dir))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw_bytes)
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, str(target))
    finally:
        if os.path.exists(tmp_name):
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
    return target


def _load_guard_cfg() -> Dict[str, Any]:
    cfg_p = Path.home() / ".config" / "agy-gemini-bridge" / "guard.json"
    if cfg_p.is_file():
        with contextlib.suppress(Exception):
            data = json.loads(cfg_p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    return {}


def _normalize_chat_url(raw_url: str) -> str:
    u = (raw_url or "http://127.0.0.1:11435/v1/chat/completions").strip().rstrip("/")
    if u.endswith("/v1/chat/completions"):
        return u
    if u.endswith("/v1"):
        return f"{u}/chat/completions"
    return f"{u}/v1/chat/completions"


def _resolve_local_llm_target(cfg: Dict[str, Any]) -> Tuple[bool, str, str]:
    env_url = str(os.environ.get("AGY_LOCAL_LLM_URL") or "").strip()
    raw_url = env_url or str(cfg.get("local_llm_url") or "http://127.0.0.1:11435/v1/chat/completions").strip()
    chat_url = _normalize_chat_url(raw_url)
    default_model = str(cfg.get("local_llm_model") or "qwen3.5-4b").strip() or "qwen3.5-4b"
    if cfg.get("local_llm_auto") is False and not env_url:
        return False, chat_url, default_model

    hc_ov = str(os.environ.get("AGY_BRIDGE_LOCAL_HEALTH_CACHE") or "").strip()
    hc_path = Path(os.path.expanduser(hc_ov)) if hc_ov else (Path.home() / ".cache" / "agy-gemini-bridge" / "local_llm_health.json")
    if hc_path.is_file():
        with contextlib.suppress(Exception):
            hd = json.loads(hc_path.read_text(encoding="utf-8"))
            if isinstance(hd, dict):
                hu = _normalize_chat_url(str(hd.get("llm_url") or hd.get("url") or ""))
                if not str(hd.get("llm_url") or hd.get("url") or "").strip() or hu == chat_url:
                    tv = next((hd[k] for k in ("checked_at", "checked_at_ts", "ts", "timestamp") if hd.get(k) is not None), None)
                    ttl = max(1.0, float(cfg.get("local_llm_health_ttl_s") or 180.0), float(hd.get("ttl_s") or 0.0))
                    age = time.time() - (float(tv) if tv is not None else hc_path.stat().st_mtime)
                    exp = hd.get("expires_at")
                    if 0.0 <= age <= ttl and (exp is None or time.time() <= float(exp)):
                        ms = hd.get("models")
                        m = str(ms[0]).strip() if isinstance(ms, list) and ms else default_model
                        return bool(hd.get("healthy", False)), chat_url, m or default_model

    if env_url:
        models_url = chat_url[:-len("/chat/completions")] + "/models"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with contextlib.suppress(Exception):
            with opener.open(urllib.request.Request(models_url, method="GET"), timeout=0.25) as resp:
                if 200 <= int(getattr(resp, "status", 200)) < 300:
                    payload = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
                    ms = payload.get("data") if isinstance(payload, dict) else None
                    m = str(ms[0]["id"]).strip() if isinstance(ms, list) and ms and isinstance(ms[0], dict) and ms[0].get("id") else default_model
                    return True, chat_url, m or default_model
    return False, chat_url, default_model


def _resolve_agy_session_id() -> str:
    for ek in ("AGY_BRIDGE_AGY_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID"):
        if v := str(os.environ.get(ek) or "").strip():
            return v
    raw_meta = str(os.environ.get("ANTIGRAVITY_SOURCE_METADATA") or "").strip()
    if raw_meta.startswith("{"):
        with contextlib.suppress(Exception):
            md = json.loads(raw_meta)
            if isinstance(md, dict):
                for mk in ("conversationId", "conversation_id", "rootConversationId", "root_conversation_id"):
                    if mv := str(md.get(mk) or "").strip():
                        return mv
    return "worker-default"


def _write_seen_atomic(dedup_path: Path, seen: List[str]) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_seen_", dir=str(dedup_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(seen[-256:], fh)
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, str(dedup_path))
    finally:
        if os.path.exists(tmp_name):
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)


def _record_worker_4b_event(
    *,
    raw_bytes_len: int,
    summary_text: str,
    model: str,
    latency_s: float,
    full_sha: str,
) -> None:
    agy_sid = _resolve_agy_session_id()
    dedup_path = _cache_dir() / "worker_4b_seen.json"
    lock_path = dedup_path.with_suffix(".lock")
    dedup_key = f"{agy_sid}:{full_sha}"
    dedup_path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(dedup_path.parent, 0o700)
    with open(lock_path, "a+", encoding="utf-8") as lfh:
        with contextlib.suppress(OSError):
            os.chmod(lock_path, 0o600)
        if fcntl is not None:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
        try:
            seen: List[str] = []
            if dedup_path.is_file():
                with contextlib.suppress(Exception):
                    data = json.loads(dedup_path.read_text(encoding="utf-8"))
                    if isinstance(data, list):
                        seen = [str(x) for x in data if isinstance(x, str)]
            if dedup_key in seen:
                return
            try:
                import analytics  # type: ignore
                from _bridge_util import resolve_bridge_root  # type: ignore

                b_root = resolve_bridge_root(None)
                is_syn = str(os.environ.get("AGY_BRIDGE_SYNTHETIC") or "").strip().lower() in ("1", "true", "yes", "on")
                analytics.record_event(
                    b_root,
                    event_type="collect",
                    task_id=f"wexec_4b_{full_sha[:12]}_{int(time.time() * 1000)}",
                    task_type="log-compress",
                    channel="local-llm",
                    web_model=model,
                    thinking_level="Low",
                    raw_input_bytes=raw_bytes_len,
                    raw_input_tokens_est=max(1, raw_bytes_len // 4),
                    condensed_result_bytes=len(summary_text.encode("utf-8", errors="ignore")),
                    condensed_result_tokens_est=max(1, len(summary_text) // 4),
                    latency_s=max(0.0, latency_s),
                    status="ok",
                    synthetic=is_syn,
                    pool="local-llm",
                    source="worker_cmd_4b",
                    consumed_by_agy=True,
                    consumed_ts_utc=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    agy_session_id=agy_sid,
                    artifact_content_sha256=full_sha,
                )
            except Exception:
                return
            seen.append(dedup_key)
            _write_seen_atomic(dedup_path, seen)
        finally:
            if fcntl is not None:
                fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)


def _call_4b_failure_summary(cfg: Dict[str, Any], excerpt: str, raw_bytes_len: int, full_sha: str) -> str:
    healthy, chat_url, eff_model = _resolve_local_llm_target(cfg)
    if not healthy:
        return ""
    hdrs: Dict[str, str] = {"Content-Type": "application/json"}
    ke = str(cfg.get("local_llm_api_key_env") or "").strip()
    if ke and (sec := str(os.environ.get(ke) or "").strip()):
        hdrs["Authorization"] = f"Bearer {sec}"
    usr_p = (
        "Summarize this failed command output into root cause and exact file:line references in <=600 chars.\n\n"
        f"```text\n{excerpt[:6000]}\n```"
    )
    payload = json.dumps(
        {
            "model": eff_model,
            "messages": [
                {"role": "system", "content": "Be concise and factual. Cite exact file:line and error messages only."},
                {"role": "user", "content": usr_p},
            ],
            "temperature": 0.1,
            "max_tokens": 250,
        }
    ).encode("utf-8")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(chat_url, data=payload, headers=hdrs, method="POST")
    t0 = time.monotonic()
    try:
        with opener.open(req, timeout=2.5) as resp:
            raw_resp = resp.read().decode("utf-8", errors="replace")
    except Exception:
        return ""
    try:
        content = _redact_secrets(str(json.loads(raw_resp)["choices"][0]["message"]["content"] or "").strip())
    except Exception:
        return ""
    if not content:
        return ""
    clipped = content[:600].strip()
    _record_worker_4b_event(
        raw_bytes_len=raw_bytes_len,
        summary_text=clipped,
        model=eff_model,
        latency_s=time.monotonic() - t0,
        full_sha=full_sha,
    )
    return clipped


def _compact_large_output(raw_bytes: bytes, returncode: int) -> str:
    raw_text = raw_bytes.decode("utf-8", errors="replace")
    full_sha = hashlib.sha256(raw_bytes).hexdigest()
    log_path = _spill_raw_log(raw_bytes, full_sha[:16])
    safe_text = _redact_secrets(raw_text[:131072])

    summary = ""
    with contextlib.suppress(Exception):
        import log_compactor  # type: ignore

        res = log_compactor.compact_command_output(safe_text, exit_code=returncode, max_chars=2600)
        if isinstance(res, dict):
            summary = _redact_secrets(str(res.get("summary") or "").strip())
    if not summary:
        summary = _head_tail(safe_text, 2500)

    if returncode != 0 and len(summary) > 1500:
        cfg = _load_guard_cfg()
        if llm_sum := _call_4b_failure_summary(cfg, summary, len(raw_bytes), full_sha):
            summary = f"{llm_sum}\n---\n{_head_tail(summary, 1800)}"

    cap_chars = min(_MAX_OUTPUT_CHARS, max(120, len(raw_text) - 1))
    cap_bytes = min(_MAX_OUTPUT_BYTES, max(120, len(raw_bytes) - 1))
    body = summary.strip()
    for _ in range(5):
        body_b = len(body.encode("utf-8", errors="ignore"))
        hdr = f"[agy-exec compacted {len(raw_bytes) // 1024} KiB -> {body_b} B | exit={returncode} | full: {log_path}]\n"
        hdr_b = len(hdr.encode("utf-8", errors="ignore"))
        if len(hdr) + len(body) <= cap_chars and hdr_b + body_b <= cap_bytes:
            return hdr + body
        avail_c = max(40, cap_chars - len(hdr))
        avail_b = max(40, cap_bytes - hdr_b)
        if len(body) > avail_c:
            body = _head_tail(body, avail_c)
        cur_b = len(body.encode("utf-8", errors="ignore"))
        if cur_b > avail_b:
            est_c = max(24, int(len(body) * (avail_b / max(1, cur_b)) * 0.9))
            body = _head_tail(body, est_c) if est_c < len(body) else body.encode("utf-8", errors="ignore")[:avail_b].decode("utf-8", errors="ignore")
    final_out = f"[agy-exec compacted {len(raw_bytes) // 1024} KiB -> {len(body.encode('utf-8', errors='ignore'))} B | exit={returncode} | full: {log_path}]\n{body}"
    return final_out[:cap_chars].encode("utf-8", errors="ignore")[:cap_bytes].decode("utf-8", errors="ignore")


def _execute_command(*, shell_cmd: Optional[str], argv_cmd: Optional[Sequence[str]]) -> int:
    env = dict(os.environ)
    cmd_str = shell_cmd if shell_cmd is not None else " ".join(argv_cmd or ())
    if _PYTEST_CMD_RE.search(cmd_str) and not env.get("PYTEST_ADDOPTS"):
        env["PYTEST_ADDOPTS"] = _PYTEST_ADDOPTS_DEFAULT
    if shell_cmd is not None:
        proc = subprocess.run(["bash", "-c", shell_cmd], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env, check=False)
    else:
        assert argv_cmd is not None
        proc = subprocess.run(list(argv_cmd), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env, check=False)
    raw_bytes = proc.stdout or b""
    rc = int(proc.returncode)
    if len(raw_bytes) <= _PASS_BYTES_LIMIT:
        sys.stdout.buffer.write(raw_bytes)
        sys.stdout.buffer.flush()
        return rc
    compacted = _compact_large_output(raw_bytes, rc)
    sys.stdout.write(compacted + ("\n" if not compacted.endswith("\n") else ""))
    sys.stdout.flush()
    return rc


def _install_bin() -> int:
    bin_dir = Path.home() / ".local" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(str(_HERE), 0o755)
    tgt = bin_dir / "agy-exec"
    tmp_link = bin_dir / f".tmp_agy_exec_{os.getpid()}"
    if tmp_link.exists() or tmp_link.is_symlink():
        tmp_link.unlink()
    os.symlink(str(_HERE), str(tmp_link))
    os.replace(str(tmp_link), str(tgt))
    print(f"Installed {tgt} -> {_HERE}")
    return 0


def _run_self_test() -> int:
    tmp_root = Path(tempfile.mkdtemp(prefix="agy_wexec_selftest_"))
    old_cache = os.environ.get("AGY_GUARD_CACHE_DIR")
    os.environ["AGY_GUARD_CACHE_DIR"] = str(tmp_root / "cache")
    try:
        # 1. Passthrough <= 4096B preserves bytes, exit code, and leaves 0 spill files
        p1 = subprocess.run(
            [sys.executable, str(_HERE), "--", sys.executable, "-c", "import sys; print('PASS_SMALL'); sys.exit(0)"],
            capture_output=True,
            text=True,
            env=dict(os.environ),
            check=False,
        )
        assert p1.returncode == 0
        assert p1.stdout.strip() == "PASS_SMALL"
        assert not (tmp_root / "cache" / "cmd_logs").exists()

        # 2. Compaction > 4096B via --b64-cmd preserves exit code 3, redacts secrets, spills 0600 log
        raw_script = (
            f"{shlex_quote(sys.executable)} -c "
            "\"import sys; print('sk-test-secret-1234567890'); print('NOISE\\n' * 900); print('FAIL_ANCHOR'); sys.exit(3)\""
        )
        b64 = base64.b64encode(raw_script.encode("utf-8")).decode("ascii")
        p2 = subprocess.run(
            [sys.executable, str(_HERE), "--b64-cmd", b64],
            capture_output=True,
            text=True,
            env=dict(os.environ),
            check=False,
        )
        assert p2.returncode == 3
        assert p2.stdout.startswith("[agy-exec compacted ")
        assert "exit=3" in p2.stdout
        assert len(p2.stdout) <= 3001
        assert "sk-test-secret" not in p2.stdout
        logs = list((tmp_root / "cache" / "cmd_logs").glob("*.log"))
        assert len(logs) == 1
        assert (logs[0].stat().st_mode & 0o777) == 0o600
        print("agy_worker_exec self-test: PASS")
        return 0
    finally:
        if old_cache is None:
            os.environ.pop("AGY_GUARD_CACHE_DIR", None)
        else:
            os.environ["AGY_GUARD_CACHE_DIR"] = old_cache
        shutil.rmtree(tmp_root, ignore_errors=True)


def shlex_quote(s: str) -> str:
    import shlex

    return shlex.quote(s)


def main(argv: Optional[Sequence[str]] = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if "--" in raw_argv:
        idx = raw_argv.index("--")
        opts_part, direct_argv = raw_argv[:idx], raw_argv[idx + 1 :]
    else:
        opts_part, direct_argv = raw_argv, []

    parser = argparse.ArgumentParser(description="AGY worker command wrapper with log spill and compaction")
    parser.add_argument("--b64-cmd", default="", help="Base64-encoded shell command for bash -c")
    parser.add_argument("--cmd", default="", help="Shell command for bash -c")
    parser.add_argument("--self-test", action="store_true", help="Run built-in offline verification")
    parser.add_argument("--install-bin", action="store_true", help="Install ~/.local/bin/agy-exec symlink")
    args = parser.parse_args(opts_part)

    if args.self_test:
        return _run_self_test()
    if args.install_bin:
        return _install_bin()
    if args.b64_cmd:
        cmd_str = base64.b64decode(args.b64_cmd.encode("ascii")).decode("utf-8")
        return _execute_command(shell_cmd=cmd_str, argv_cmd=None)
    if args.cmd:
        return _execute_command(shell_cmd=args.cmd, argv_cmd=None)
    if direct_argv:
        return _execute_command(shell_cmd=None, argv_cmd=direct_argv)
    parser.error("Provide --b64-cmd, --cmd, -- <argv...>, --self-test, or --install-bin")
    return 2


if __name__ == "__main__":
    sys.exit(main())
