#!/usr/bin/env python3
"""Persistent Background Autopilot & Async Job Manager for agy-gemini-bridge.

Provides an official AGY-style background toggle (`/bridge on|off|status|enforce`),
detached Warm Ego Lite Tab Pool pre-warming, speculative background pre-dispatch
for pure everyday queries, and a persistent non-blocking background job queue
(~/.cache/agy-guard/jobs/<job_id>.json) consumable from both the native MCP server
and CLI (`agy-bridge autopilot` / `agy-bridge jobs`).

Pure Python 3 stdlib; fast import (<10ms) with lazy imports for heavy bridge modules.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

AUTOPILOT_VERSION = "2.7.0"

VALID_BROWSER_POLICIES = ("existing-only", "existing-first", "warm-pool")
DEFAULT_BROWSER_POLICY = "existing-first"
_BROWSER_POLICY_ALIASES: Dict[str, str] = {
    "existing-only": "existing-only",
    "reuse-existing": "existing-only",
    "no-launch": "existing-only",
    "existing-first": "existing-first",
    "auto": "existing-first",
    "warm-pool": "warm-pool",
    "warmpool": "warm-pool",
}

VALID_TRIGGER_SENSITIVITIES = ("conservative", "balanced", "proactive")
DEFAULT_TRIGGER_SENSITIVITY = "balanced"
_TRIGGER_SENSITIVITY_ALIASES: Dict[str, str] = {
    "conservative": "conservative",
    "low": "conservative",
    "strict": "conservative",
    "balanced": "balanced",
    "default": "balanced",
    "medium": "balanced",
    "normal": "balanced",
    "proactive": "proactive",
    "high": "proactive",
    "aggressive": "proactive",
}

JOB_TTL_SECONDS = 86400
MAX_JOB_FILES = 200
MAX_RESULT_STORED_CHARS = 65536
WARM_DEBOUNCE_SECONDS = 15.0
DEDUP_WINDOW_SECONDS = 45.0

_SPAWNED_PROCS: List[subprocess.Popen] = []


def _reap_spawned_procs() -> None:
    """Non-blockingly reap finished background child processes to prevent zombies."""
    if not _SPAWNED_PROCS:
        return
    alive: List[subprocess.Popen] = []
    for proc in _SPAWNED_PROCS:
        try:
            if proc.poll() is None:
                alive.append(proc)
        except Exception:
            pass
    _SPAWNED_PROCS[:] = alive

DEFAULT_AUTOPILOT_CONFIG: Dict[str, Any] = {
    "autopilot": True,
    "mode": "advisory",
    "browser_policy": DEFAULT_BROWSER_POLICY,
    "trigger_sensitivity": DEFAULT_TRIGGER_SENSITIVITY,
    "everyday_auto": True,
    "background_dispatch": True,
    "auto_warm_daemon": False,
    "default_everyday_model": "4 Hydrogen",
    "default_everyday_thinking": "High",
    "default_execution_model": "4 Hydrogen",
    "default_execution_thinking": "High",
    "default_heavy_model": "4 Neon",
    "default_heavy_thinking": "XHigh",
    "max_concurrent_bg_jobs": 2,
    "bg_dispatch_max_chars": 4000,
}

PLAN_AUDIT_TASK_TYPES = ("architecture", "blind-audit")
EXECUTION_TASK_TYPES = ("content-draft", "design-canvas", "data-analysis")


def resolve_model_routing(
    cfg: Mapping[str, Any],
    *,
    task_type: str = "research",
    files: Optional[Sequence[str]] = None,
    diff: bool = False,
    model: Optional[str] = None,
    thinking: Optional[str] = None,
    source: str = "mcp_background",
) -> Tuple[str, str, int]:
    """Resolve (model, thinking, default_timeout_s) from task tier and explicit overrides."""
    is_plan_or_audit = bool(files or diff or task_type in PLAN_AUDIT_TASK_TYPES)
    is_execution_write = (not is_plan_or_audit) and (task_type in EXECUTION_TASK_TYPES)
    if source == "autopilot_hook" and not is_plan_or_audit and not is_execution_write:
        tier_model = str(cfg.get("default_everyday_model") or "4 Hydrogen")
        tier_thinking = str(cfg.get("default_everyday_thinking") or "High")
    elif is_plan_or_audit:
        tier_model = str(cfg.get("default_heavy_model") or "4 Neon")
        tier_thinking = str(cfg.get("default_heavy_thinking") or "XHigh")
    elif is_execution_write:
        tier_model = str(cfg.get("default_execution_model") or "4 Hydrogen")
        tier_thinking = str(cfg.get("default_execution_thinking") or "High")
    else:
        tier_model = str(cfg.get("default_everyday_model") or "4 Hydrogen")
        tier_thinking = str(cfg.get("default_everyday_thinking") or "High")

    raw_model = str(model or "").strip()
    raw_thinking = str(thinking or "").strip()
    eff_model = raw_model or tier_model

    if raw_thinking:
        eff_thinking = raw_thinking
    elif raw_model:
        low_m = raw_model.lower()
        if "neon" in low_m:
            eff_thinking = str(cfg.get("default_heavy_thinking") or "XHigh")
        elif "hydrogen" in low_m:
            eff_thinking = str(cfg.get("default_execution_thinking") or "High")
        elif "carbon" in low_m:
            eff_thinking = "Low"
        else:
            eff_thinking = tier_thinking
    else:
        eff_thinking = tier_thinking

    is_heavy_timeout = bool(
        is_plan_or_audit
        or is_execution_write
        or "neon" in eff_model.lower()
        or "hydrogen" in eff_model.lower()
        or "xhigh" in eff_thinking.lower()
    )
    return eff_model, eff_thinking, (240 if is_heavy_timeout else 180)

# Prompts referencing local repo files or code-edit actions should NOT be
# speculatively pre-dispatched without attaching those files; AGY should call
# bridge_run(files=...) explicitly instead.
_LOCAL_CONTEXT_HINT_RE = re.compile(
    r"(?:"
    r"(?:^|[\s\"'`(])(?:/(?:Users|home|tmp|var|opt|etc)/|\./|\.\./|~/)"
    r"|\b[A-Za-z0-9_./-]+\.(?:py|js|mjs|cjs|ts|tsx|jsx|go|rs|java|c|cc|cpp|h|hpp|rb|php|sh|json|ya?ml|toml|md|sql|csv|log|html|css|vue|svelte)\b"
    r"|当前(?:仓库|项目|目录|代码|分支|文件|报错|日志)"
    r"|这个(?:仓库|项目|文件|函数|类|模块|接口|脚本|报错|日志)"
    r"|我们(?:的)?(?:仓库|项目|代码|服务|后端|前端)"
    r"|(?:帮我|直接)?(?:改|修改|修复|重构|删除|新增|提交|commit|push)\s*(?:代码|文件|函数|bug)"
    r"|(?<![A-Za-z])(?:this\s+(?:repo|project|codebase|file|function|module|branch|diff|error|log)|"
    r"our\s+(?:repo|codebase|project)|in\s+this\s+directory|git\s+(?:diff|status|log|branch))(?![A-Za-z])"
    r")",
    re.IGNORECASE,
)

# Lightweight inline secret detector to prevent blind pre-dispatch of raw secrets.
_INLINE_SECRET_RE = re.compile(
    r"(?:"
    r"AIza[0-9A-Za-z_-]{20,}"
    r"|gh[pousr]_[0-9A-Za-z]{20,}"
    r"|github_pat_[0-9A-Za-z_]{20,}"
    r"|sk-[A-Za-z0-9_-]{20,}"
    r"|1//[0-9A-Za-z_-]{20,}"
    r"|-----BEGIN\s+[A-Z0-9 ]+PRIVATE\s+KEY-----"
    r"|(?:api[_-]?key|secret|token|password|passwd)\s*[:=]\s*['\"]?[A-Za-z0-9._/+=-]{12,}"
    r")",
    re.IGNORECASE,
)


def _utc_now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _home_dir() -> Path:
    return Path(os.path.expanduser("~"))


def _repo_root() -> Path:
    return Path(__file__).resolve().parent


def guard_config_path() -> Path:
    return _home_dir() / ".config" / "agy-gemini-bridge" / "guard.json"


def cache_root_dir() -> Path:
    return _home_dir() / ".cache" / "agy-guard"


def jobs_dir() -> Path:
    env_dir = os.environ.get("AGY_BRIDGE_JOBS_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return cache_root_dir() / "jobs"


def _ensure_secure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _atomic_write_json(path: Path, data: Dict[str, Any]) -> None:
    _ensure_secure_dir(path.parent)
    encoded = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd, tmp_path = tempfile.mkstemp(prefix=f".tmp_{path.name}_", dir=str(path.parent))
    try:
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        view = memoryview(encoded)
        written = 0
        while written < len(encoded):
            written += os.write(fd, view[written:])
        os.fsync(fd)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    os.close(fd)
    os.replace(tmp_path, str(path))


def _env_bool_from(env: Optional[Mapping[str, str]], name: str) -> Optional[bool]:
    src = env if env is not None else os.environ
    raw = str(src.get(name) or "").strip().lower()
    if raw in ("1", "true", "on", "yes"):
        return True
    if raw in ("0", "false", "off", "no"):
        return False
    return None


def _env_bool(name: str) -> Optional[bool]:
    return _env_bool_from(os.environ, name)


def normalize_browser_policy(
    raw: Any,
    *,
    default: str = DEFAULT_BROWSER_POLICY,
    strict: bool = False,
) -> str:
    """Normalize browser_policy string (with aliases) to canonical enum."""
    cleaned = str(raw or "").strip().lower().replace("_", "-")
    if cleaned in _BROWSER_POLICY_ALIASES:
        return _BROWSER_POLICY_ALIASES[cleaned]
    if strict:
        raise ValueError(
            f"Invalid browser_policy {raw!r}; expected one of: {', '.join(VALID_BROWSER_POLICIES)}"
        )
    return default


def _read_guard_json_dict() -> Dict[str, Any]:
    cfg_path = guard_config_path()
    try:
        if cfg_path.is_file():
            with open(cfg_path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                return raw
    except Exception:
        pass
    return {}


def resolve_browser_policy(
    cfg: Optional[Dict[str, Any]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> str:
    """Resolve effective browser_policy from env (NO_LAUNCH / BROWSER_POLICY) and guard.json."""
    src_env = env if env is not None else os.environ
    if _env_bool_from(src_env, "AGY_BRIDGE_NO_LAUNCH") is True:
        return "existing-only"
    env_raw = str(src_env.get("AGY_BRIDGE_BROWSER_POLICY") or "").strip()
    if env_raw:
        cleaned = env_raw.lower().replace("_", "-")
        if cleaned in _BROWSER_POLICY_ALIASES:
            return _BROWSER_POLICY_ALIASES[cleaned]
    src_cfg = cfg if isinstance(cfg, dict) else _read_guard_json_dict()
    raw_cfg = src_cfg.get("browser_policy")
    if raw_cfg is not None and str(raw_cfg).strip():
        return normalize_browser_policy(raw_cfg)
    return DEFAULT_BROWSER_POLICY


def normalize_trigger_sensitivity(
    raw: Any,
    *,
    default: str = DEFAULT_TRIGGER_SENSITIVITY,
    strict: bool = False,
) -> str:
    """Normalize trigger_sensitivity string to canonical enum (conservative | balanced | proactive)."""
    cleaned = str(raw or "").strip().lower().replace("_", "-")
    if cleaned in _TRIGGER_SENSITIVITY_ALIASES:
        return _TRIGGER_SENSITIVITY_ALIASES[cleaned]
    if strict:
        raise ValueError(
            f"Invalid trigger_sensitivity {raw!r}; expected one of: {', '.join(VALID_TRIGGER_SENSITIVITIES)}"
        )
    return default


def resolve_trigger_sensitivity(
    cfg: Optional[Mapping[str, Any]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> str:
    """Resolve effective trigger_sensitivity from env (AGY_BRIDGE_TRIGGER_SENSITIVITY) and guard.json."""
    src_env = env if env is not None else os.environ
    env_raw = str(src_env.get("AGY_BRIDGE_TRIGGER_SENSITIVITY") or "").strip()
    if env_raw:
        cleaned = env_raw.lower().replace("_", "-")
        if cleaned in _TRIGGER_SENSITIVITY_ALIASES:
            return _TRIGGER_SENSITIVITY_ALIASES[cleaned]
    src_cfg = cfg if isinstance(cfg, Mapping) else _read_guard_json_dict()
    raw_cfg = src_cfg.get("trigger_sensitivity")
    if raw_cfg is not None and str(raw_cfg).strip():
        return normalize_trigger_sensitivity(raw_cfg)
    return DEFAULT_TRIGGER_SENSITIVITY


def effective_no_launch(
    cfg: Optional[Dict[str, Any]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> bool:
    """Return True when launching a new browser / warm daemon is prohibited."""
    src_env = env if env is not None else os.environ
    if _env_bool_from(src_env, "AGY_BRIDGE_NO_LAUNCH") is True:
        return True
    return resolve_browser_policy(cfg=cfg, env=src_env) == "existing-only"


def _pid_alive(pid: Optional[int]) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def load_autopilot_config() -> Dict[str, Any]:
    """Load merged autopilot + guard config from ~/.config/agy-gemini-bridge/guard.json."""
    cfg = dict(DEFAULT_AUTOPILOT_CONFIG)
    raw = _read_guard_json_dict()
    for key in DEFAULT_AUTOPILOT_CONFIG:
        if key in raw and raw[key] is not None:
            cfg[key] = raw[key]

    eff_policy = resolve_browser_policy(cfg=raw, env=os.environ)
    cfg["browser_policy"] = eff_policy
    cfg["trigger_sensitivity"] = resolve_trigger_sensitivity(cfg=raw, env=os.environ)
    if "auto_warm_daemon" in raw and raw["auto_warm_daemon"] is not None:
        cfg["auto_warm_daemon"] = bool(raw["auto_warm_daemon"])
    else:
        cfg["auto_warm_daemon"] = eff_policy == "warm-pool"

    env_ap = _env_bool("AGY_BRIDGE_AUTOPILOT")
    if env_ap is not None:
        cfg["autopilot"] = env_ap
    env_ev = _env_bool("AGY_BRIDGE_EVERYDAY_AUTO")
    if env_ev is not None:
        cfg["everyday_auto"] = env_ev
    env_bg = _env_bool("AGY_BRIDGE_BG_DISPATCH")
    if env_bg is not None:
        cfg["background_dispatch"] = env_bg
    env_warm = _env_bool("AGY_BRIDGE_AUTO_WARM")
    if env_warm is not None:
        cfg["auto_warm_daemon"] = env_warm
    if eff_policy == "existing-only" or _env_bool("AGY_BRIDGE_NO_LAUNCH") is True:
        cfg["auto_warm_daemon"] = False
    env_mode = os.environ.get("AGY_BRIDGE_GUARD_MODE", "").strip().lower()
    if env_mode in ("off", "shadow", "advisory", "enforce"):
        cfg["mode"] = env_mode

    try:
        cfg["max_concurrent_bg_jobs"] = max(1, min(8, int(cfg.get("max_concurrent_bg_jobs", 2))))
    except (TypeError, ValueError):
        cfg["max_concurrent_bg_jobs"] = 2
    try:
        cfg["bg_dispatch_max_chars"] = max(256, min(16000, int(cfg.get("bg_dispatch_max_chars", 4000))))
    except (TypeError, ValueError):
        cfg["bg_dispatch_max_chars"] = 4000
    return cfg


def save_guard_config_patch(patch: Dict[str, Any]) -> Dict[str, Any]:
    """Atomically patch guard.json while preserving all unrelated user keys."""
    cfg_path = guard_config_path()
    existing: Dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            with open(cfg_path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                existing = raw
        except Exception:
            existing = {}
    existing.update(patch)
    _atomic_write_json(cfg_path, existing)
    return existing


def resolve_relay_socket_path() -> Path:
    env_sock = os.environ.get("AGY_BRIDGE_RELAY_SOCK", "").strip()
    if env_sock:
        return Path(env_sock).expanduser().resolve()
    canon = os.environ.get("AGY_GEMINI_BRIDGE_ROOT", "").strip()
    alias = os.environ.get("AGY_BRIDGE_ROOT", "").strip()
    raw = canon or alias or str(_home_dir() / ".local" / "share" / "agy-gemini-bridge" / "bridge_work")
    bridge_root = Path(raw).expanduser().resolve()
    return bridge_root.parent / "relay.sock"


def probe_warm_daemon(
    socket_path: Optional[Path] = None,
    *,
    timeout_s: Optional[float] = None,
    want_status: bool = False,
) -> Tuple[bool, Dict[str, Any]]:
    """Ultra-fast AF_UNIX ping/status probe against WarmPoolDaemon (<5ms for ping)."""
    sock_path = Path(socket_path) if socket_path else resolve_relay_socket_path()
    if not sock_path.exists():
        return False, {"running": False, "socket_path": str(sock_path)}
    op = "status" if want_status else "ping"
    eff_timeout = float(timeout_s) if timeout_s is not None else (0.60 if want_status else 0.10)
    req_line = (json.dumps({"op": op}, separators=(",", ":")) + "\n").encode("utf-8")
    sock: Optional[socket.socket] = None
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(eff_timeout)
        sock.connect(str(sock_path))
        sock.sendall(req_line)
        buf = bytearray()
        while len(buf) < 65536:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf.extend(chunk)
            if b"\n" in chunk:
                break
        line = bytes(buf).split(b"\n", 1)[0].decode("utf-8", errors="replace").strip()
        if not line:
            return False, {"running": False, "socket_path": str(sock_path)}
        data = json.loads(line)
        if isinstance(data, dict) and data.get("ok"):
            data.setdefault("running", True)
            data.setdefault("socket_path", str(sock_path))
            return True, data
        return False, {"running": False, "socket_path": str(sock_path), "raw": data}
    except Exception as exc:
        return False, {
            "running": False,
            "socket_path": str(sock_path),
            "error": type(exc).__name__,
        }
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def trigger_background_warm_daemon(
    *,
    force: bool = False,
    pool_size: Optional[int] = None,
    bridge_root: Optional[str] = None,
) -> Dict[str, Any]:
    """Non-blockingly spawn `agy-bridge --no-sync daemon start` in background with debounce."""
    if _env_bool("AGY_BRIDGE_AUTO_WARM") is False:
        return {"started": False, "skipped": True, "reason": "auto_warm_disabled"}
    if effective_no_launch():
        return {"started": False, "skipped": True, "reason": "browser_policy_existing_only"}

    alive, info = probe_warm_daemon(timeout_s=0.06)
    if alive:
        return {"started": False, "already_running": True, "daemon": info}

    debounce_file = cache_root_dir() / ".warm_debounce"
    now = time.time()
    if not force and debounce_file.is_file():
        try:
            age = now - debounce_file.stat().st_mtime
            if 0 <= age < WARM_DEBOUNCE_SECONDS:
                return {"started": False, "already_running": False, "debounced": True, "age_s": round(age, 2)}
        except OSError:
            pass

    try:
        _ensure_secure_dir(cache_root_dir())
        debounce_file.write_text(f"{now:.3f}\n", encoding="utf-8")
    except OSError:
        pass

    bridge_py = _repo_root() / "bridge.py"
    if not bridge_py.is_file():
        return {"started": False, "error": f"bridge.py not found at {bridge_py}"}

    cmd = [sys.executable, "-B", str(bridge_py), "--no-sync"]
    if bridge_root:
        cmd.extend(["--bridge-root", str(bridge_root)])
    cmd.extend(["daemon", "start"])
    if pool_size is not None:
        cmd.extend(["--pool-size", str(int(pool_size))])

    env = os.environ.copy()
    env["AGY_DISABLE_BRIDGE_GUARD_HOOK"] = "1"
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
            env=env,
        )
        _SPAWNED_PROCS.append(proc)
        _reap_spawned_procs()
        return {"started": True, "already_running": False, "launcher_pid": proc.pid}
    except Exception as exc:
        return {"started": False, "error": f"{type(exc).__name__}: {exc}"}


def is_safe_for_background_predispatch(
    prompt: str,
    *,
    tier: str,
    max_chars: int = 4000,
    browser_policy: Optional[str] = None,
    daemon_alive: Optional[bool] = None,
) -> Tuple[bool, str]:
    """Decide whether a prompt is safe to speculatively pre-dispatch without local files."""
    text = str(prompt or "").strip()
    if not text:
        return False, "empty_prompt"
    if tier != "everyday":
        return False, "not_everyday_tier"
    if len(text) > max_chars:
        return False, "exceeds_max_chars"
    if _LOCAL_CONTEXT_HINT_RE.search(text):
        return False, "references_local_context"
    if _INLINE_SECRET_RE.search(text):
        return False, "possible_inline_secret"
    eff_policy = (
        normalize_browser_policy(browser_policy)
        if browser_policy is not None
        else resolve_browser_policy()
    )
    if eff_policy != "warm-pool":
        return False, "existing_chrome_policy"
    if daemon_alive is False:
        return False, "daemon_not_running"
    if daemon_alive is None:
        alive, _ = probe_warm_daemon(want_status=False, timeout_s=0.06)
        if not alive:
            return False, "daemon_not_running"
    return True, "eligible"


def _compute_prompt_hash(prompt: str, task_type: str, model: str, thinking: str) -> str:
    raw = f"{task_type}|{model}|{thinking}|{prompt[:2048]}"
    return hashlib.sha256(raw.encode("utf-8", errors="ignore")).hexdigest()[:16]


def _job_file_path(job_id: str) -> Path:
    safe_id = re.sub(r"[^A-Za-z0-9_-]+", "", str(job_id or ""))[:64]
    if not safe_id:
        raise ValueError("Invalid job_id")
    return jobs_dir() / f"{safe_id}.json"


def _read_job_file(path: Path) -> Optional[Dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


_TERMINAL_JOB_STATUSES = ("done", "error", "cancelled", "failed")


def _is_terminal_job_status(status: Any) -> bool:
    return str(status or "") in _TERMINAL_JOB_STATUSES


def _reread_job_record(path: Path) -> Optional[Dict[str, Any]]:
    """Re-read the freshest job record from disk; None if missing/corrupt."""
    return _read_job_file(path)


def _reconcile_job_liveness(job: Dict[str, Any], path: Path) -> Dict[str, Any]:
    """If a job claims to be running/queued but its worker PID died, mark it error."""
    status = str(job.get("status") or "")
    if status not in ("queued", "running"):
        return job
    pid = job.get("pid")
    age_s = time.time() - float(job.get("created_at_ts") or 0.0)
    if isinstance(pid, int) and pid > 0 and not _pid_alive(pid):
        # Allow a tiny grace window right after spawn before worker writes pid/done
        if age_s > 2.0:
            reloaded = _read_job_file(path)
            if reloaded and reloaded.get("status") not in ("queued", "running"):
                return reloaded
            job["status"] = "error"
            job["error"] = job.get("error") or "Background bridge worker exited unexpectedly."
            job["finished_at"] = _utc_now_iso()
            job["finished_at_ts"] = time.time()
            try:
                _atomic_write_json(path, job)
            except OSError:
                pass
    elif status == "queued" and age_s > 30.0 and not pid:
        job["status"] = "error"
        job["error"] = "Background bridge worker failed to start within 30s."
        job["finished_at"] = _utc_now_iso()
        job["finished_at_ts"] = time.time()
        try:
            _atomic_write_json(path, job)
        except OSError:
            pass
    return job


def _prune_old_jobs() -> None:
    jdir = jobs_dir()
    if not jdir.is_dir():
        return
    now = time.time()
    entries: List[Tuple[float, Path]] = []
    try:
        for entry in jdir.iterdir():
            if not entry.name.endswith(".json") or entry.name.startswith("."):
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            if now - st.st_mtime > JOB_TTL_SECONDS:
                try:
                    entry.unlink()
                except OSError:
                    pass
                continue
            entries.append((st.st_mtime, entry))
    except OSError:
        return
    if len(entries) > MAX_JOB_FILES:
        entries.sort(key=lambda item: item[0])
        for _, p in entries[: len(entries) - MAX_JOB_FILES]:
            try:
                p.unlink()
            except OSError:
                pass


def list_jobs(
    *,
    limit: int = 20,
    status_filter: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """List background bridge jobs ordered newest-first (summary view, no huge body)."""
    _reap_spawned_procs()
    jdir = jobs_dir()
    if not jdir.is_dir():
        return []
    records: List[Dict[str, Any]] = []
    try:
        files = sorted(
            (p for p in jdir.iterdir() if p.name.endswith(".json") and not p.name.startswith(".")),
            key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
            reverse=True,
        )
    except OSError:
        return []
    for p in files:
        job = _read_job_file(p)
        if not job:
            continue
        job = _reconcile_job_liveness(job, p)
        if status_filter and str(job.get("status")) != status_filter:
            continue
        summary = {k: v for k, v in job.items() if k != "result_text" and k != "prompt"}
        records.append(summary)
        if len(records) >= max(1, int(limit)):
            break
    return records


def get_job(job_id: str, *, include_result: bool = True) -> Optional[Dict[str, Any]]:
    _reap_spawned_procs()
    try:
        p = _job_file_path(job_id)
    except ValueError:
        return None
    if not p.is_file():
        return None
    job = _read_job_file(p)
    if not job:
        return None
    job = _reconcile_job_liveness(job, p)
    if not include_result:
        return {k: v for k, v in job.items() if k != "result_text" and k != "prompt"}
    return job


def cancel_job(job_id: str) -> Dict[str, Any]:
    try:
        p = _job_file_path(job_id)
    except ValueError:
        return {"ok": False, "error": f"Invalid job_id: {job_id!r}"}
    if not p.is_file():
        return {"ok": False, "error": f"Job not found: {job_id}"}
    job = _read_job_file(p)
    if not job:
        return {"ok": False, "error": f"Corrupted job file: {job_id}"}
    status = str(job.get("status") or "")
    if status in ("done", "error", "cancelled"):
        return {"ok": True, "job_id": job_id, "status": status, "already_terminal": True}
    pid = job.get("pid")
    killed = False
    if isinstance(pid, int) and pid > 0 and _pid_alive(pid):
        try:
            os.kill(pid, signal.SIGTERM)
            killed = True
        except OSError:
            pass
    for proc in list(_SPAWNED_PROCS):
        if proc.pid == pid:
            try:
                proc.wait(timeout=2.0)
            except Exception:
                pass
    _reap_spawned_procs()
    job["status"] = "cancelled"
    job["finished_at"] = _utc_now_iso()
    job["finished_at_ts"] = time.time()
    job["error"] = "Cancelled by user/agent."
    _atomic_write_json(p, job)
    return {"ok": True, "job_id": job_id, "status": "cancelled", "killed_pid": pid if killed else None}


def spawn_background_job(
    *,
    prompt: str,
    title: str = "Background Bridge Task",
    task_type: str = "research",
    model: Optional[str] = None,
    thinking: Optional[str] = None,
    mode: str = "auto",
    transport: str = "auto",
    project: Optional[str] = None,
    files: Optional[List[str]] = None,
    diff: bool = False,
    from_brain: Optional[str] = None,
    source: str = "mcp_background",
    bridge_root: Optional[str] = None,
    synthetic: bool = False,
    timeout_seconds: Optional[int] = None,
    reuse_existing: Optional[bool] = None,
    no_launch: Optional[bool] = None,
    dedup_window_s: float = DEDUP_WINDOW_SECONDS,
    trigger_id: Optional[str] = None,
    decision_id: Optional[str] = None,
    role: Optional[str] = None,
) -> Dict[str, Any]:
    """Create a persistent job record and spawn a detached background worker (<5ms)."""
    cfg = load_autopilot_config()
    eff_model, eff_thinking, default_timeout_s = resolve_model_routing(
        cfg,
        task_type=task_type,
        files=files,
        diff=diff,
        model=model,
        thinking=thinking,
        source=source,
    )
    policy_no_launch = effective_no_launch(cfg=cfg)
    eff_no_launch = (bool(no_launch) or policy_no_launch) if no_launch is not None else policy_no_launch
    eff_reuse_existing = (bool(reuse_existing) or eff_no_launch) if reuse_existing is not None else eff_no_launch
    if timeout_seconds is not None:
        eff_timeout_s = max(10, min(600, int(timeout_seconds)))
    else:
        eff_timeout_s = default_timeout_s
    jdir = jobs_dir()
    _ensure_secure_dir(jdir)
    _prune_old_jobs()

    prompt_hash = _compute_prompt_hash(prompt, task_type, eff_model, eff_thinking)
    now = time.time()

    # Check active concurrency and deduplication
    active_count = 0
    for existing in list_jobs(limit=50):
        st = str(existing.get("status") or "")
        if st in ("queued", "running"):
            active_count += 1
        if (
            dedup_window_s > 0
            and existing.get("prompt_hash") == prompt_hash
            and st in ("queued", "running", "done")
            and (now - float(existing.get("created_at_ts") or 0.0)) <= dedup_window_s
        ):
            return {
                "dispatched": True,
                "deduplicated": True,
                "job_id": existing["job_id"],
                "status": st,
                "model": existing.get("model"),
                "thinking": existing.get("thinking"),
                "source": existing.get("source"),
            }

    max_conc = int(cfg.get("max_concurrent_bg_jobs", 2))
    if active_count >= max_conc:
        return {
            "dispatched": False,
            "reason": "concurrency_cap",
            "active_jobs": active_count,
            "max_concurrent_bg_jobs": max_conc,
        }

    job_id = f"bg-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    job_path = _job_file_path(job_id)
    record: Dict[str, Any] = {
        "job_id": job_id,
        "status": "queued",
        "source": source,
        "title": str(title or "Background Bridge Task")[:120],
        "task_type": task_type,
        "model": eff_model,
        "thinking": eff_thinking,
        "mode": mode,
        "transport": transport,
        "project": project,
        "files": list(files) if files else [],
        "diff": bool(diff),
        "from_brain": from_brain,
        "bridge_root": bridge_root,
        "synthetic": bool(synthetic),
        "timeout_seconds": eff_timeout_s,
        "reuse_existing": eff_reuse_existing,
        "no_launch": eff_no_launch,
        "prompt": prompt,
        "prompt_chars": len(prompt),
        "prompt_hash": prompt_hash,
        "created_at": _utc_now_iso(),
        "created_at_ts": now,
        "started_at": None,
        "finished_at": None,
        "finished_at_ts": None,
        "elapsed_ms": None,
        "pid": None,
        "task_id": None,
        "channel": None,
        "result_path": None,
        "result_preview": None,
        "result_text": None,
        "usage_tokens": None,
        "error": None,
    }
    if trigger_id:
        record["trigger_id"] = str(trigger_id).strip()
    if decision_id:
        record["decision_id"] = str(decision_id).strip()
    if role:
        record["role"] = str(role).strip()
    _atomic_write_json(job_path, record)

    worker_cmd = [
        sys.executable,
        "-B",
        str(Path(__file__).resolve()),
        "_worker",
        "--job-id",
        job_id,
    ]
    env = os.environ.copy()
    env["AGY_DISABLE_BRIDGE_GUARD_HOOK"] = "1"
    try:
        proc = subprocess.Popen(
            worker_cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
            env=env,
        )
        _SPAWNED_PROCS.append(proc)
        _reap_spawned_procs()
        # Re-read the freshest record before attaching the pid: the worker may
        # already have advanced the job (running/done/error/cancelled) on disk.
        # Writing the stale in-memory record here would roll back its terminal
        # state (lost update) and hang wait_job.
        fresh = _reread_job_record(job_path)
        if fresh is None:
            record["pid"] = proc.pid
            _atomic_write_json(job_path, record)
        else:
            if not fresh.get("pid"):
                fresh["pid"] = proc.pid
                _atomic_write_json(job_path, fresh)
            record = fresh
    except Exception as exc:
        # Same lost-update guard on spawn failure: only stamp an error if the
        # freshest record is not already terminal.
        fresh = _reread_job_record(job_path)
        if fresh is not None and _is_terminal_job_status(fresh.get("status")):
            record = fresh
        else:
            target = fresh if fresh is not None else record
            target["status"] = "error"
            target["error"] = f"Failed to spawn background worker: {type(exc).__name__}: {exc}"
            target["finished_at"] = _utc_now_iso()
            target["finished_at_ts"] = time.time()
            _atomic_write_json(job_path, target)
            record = target
        return {
            "dispatched": False,
            "reason": "spawn_error",
            "job_id": job_id,
            "error": record.get("error") or "Failed to spawn background worker",
        }

    return {
        "dispatched": True,
        "deduplicated": False,
        "job_id": job_id,
        "status": str(record.get("status") or "queued"),
        "pid": proc.pid,
        "model": eff_model,
        "thinking": eff_thinking,
        "source": source,
    }


def wait_job(
    job_id: str,
    *,
    timeout_s: float = 120.0,
    poll_interval: float = 0.2,
) -> Dict[str, Any]:
    """Wait until a background job reaches terminal state or timeout expires."""
    deadline = time.monotonic() + max(0.1, float(timeout_s))
    last: Optional[Dict[str, Any]] = None
    while True:
        job = get_job(job_id, include_result=True)
        if job is None:
            return {"ok": False, "job_id": job_id, "error": f"Job not found: {job_id}"}
        last = job
        status = str(job.get("status") or "")
        if status in ("done", "error", "cancelled"):
            return {
                "ok": status == "done",
                "job_id": job_id,
                "status": status,
                "task_id": job.get("task_id"),
                "channel": job.get("channel"),
                "model": job.get("model"),
                "thinking": job.get("thinking"),
                "elapsed_ms": job.get("elapsed_ms"),
                "result_path": job.get("result_path"),
                "result_text": job.get("result_text"),
                "usage_tokens": job.get("usage_tokens"),
                "error": job.get("error"),
            }
        if time.monotonic() >= deadline:
            return {
                "ok": False,
                "timed_out": True,
                "job_id": job_id,
                "status": status,
                "model": last.get("model"),
                "thinking": last.get("thinking"),
                "error": f"Job {job_id} is still {status} after {timeout_s:.1f}s; call wait again or check status.",
            }
        time.sleep(max(0.05, min(1.0, float(poll_interval))))


def _execute_worker_job(job_id: str) -> int:
    """Internal detached worker entrypoint: executes a queued job via bridge.cmd_run."""
    job_path = _job_file_path(job_id)
    job = _read_job_file(job_path)
    if not job:
        return 1
    if job.get("status") == "cancelled":
        return 0

    t0 = time.monotonic()
    job["status"] = "running"
    job["pid"] = os.getpid()
    job["started_at"] = _utc_now_iso()
    _atomic_write_json(job_path, job)

    try:
        # Optional test hook for fast deterministic worker verification without network/browser
        mock_reply = os.environ.get("AGY_BRIDGE_MOCK_WORKER_REPLY", "").strip()
        if mock_reply:
            mock_delay = float(os.environ.get("AGY_BRIDGE_MOCK_WORKER_DELAY_S", "0") or "0")
            if mock_delay > 0:
                time.sleep(min(5.0, mock_delay))
            elapsed_ms = int(round((time.monotonic() - t0) * 1000))
            job["status"] = "done"
            job["channel"] = "mock-warm-pool"
            job["task_id"] = f"mock-{job_id}"
            job["result_text"] = mock_reply[:MAX_RESULT_STORED_CHARS]
            job["result_preview"] = mock_reply[:300]
            job["elapsed_ms"] = elapsed_ms
            job["usage_tokens"] = {
                "input_est": max(1, len(str(job.get("prompt") or "")) // 4),
                "output_est": max(1, len(mock_reply) // 4),
            }
            job["finished_at"] = _utc_now_iso()
            job["finished_at_ts"] = time.time()
            _atomic_write_json(job_path, job)
            _emit_worker_correlation(job, status="complete", elapsed_ms=elapsed_ms)
            return 0

        repo_str = str(_repo_root())
        if repo_str not in sys.path:
            sys.path.insert(0, repo_str)
        import bridge  # noqa: E402

        cfg = load_autopilot_config()
        policy_no_launch = effective_no_launch(cfg=cfg)
        eff_no_launch = bool(job.get("no_launch", False)) or policy_no_launch
        eff_reuse_existing = bool(job.get("reuse_existing", False)) or eff_no_launch
        files_arg = [job["files"]] if job.get("files") else None
        eff_model, eff_thinking, default_timeout_s = resolve_model_routing(
            cfg,
            task_type=str(job.get("task_type") or "research"),
            files=files_arg,
            diff=bool(job.get("diff", False)),
            model=job.get("model"),
            thinking=job.get("thinking"),
            source=str(job.get("source") or "mcp_background"),
        )
        raw_timeout = job.get("timeout_seconds")
        eff_timeout = max(10, min(600, int(raw_timeout if raw_timeout is not None else default_timeout_s)))

        ns = argparse.Namespace(
            bridge_root=job.get("bridge_root"),
            remote=None,
            no_sync=True,
            type=job.get("task_type") or "research",
            title=job.get("title") or "Background Bridge Task",
            project=job.get("project"),
            files=files_arg,
            diff=bool(job.get("diff", False)),
            extra_context=None,
            from_brain=job.get("from_brain"),
            brain_max_kb=16,
            brain_turns=6,
            max_snapshot_kb=512,
            model=eff_model,
            thinking=eff_thinking,
            instructions=job.get("prompt") or "",
            mode=job.get("mode") or "auto",
            transport=job.get("transport") or "auto",
            writeback="dom",
            git_remote=None,
            sync_repo=None,
            allow_dirty=False,
            attach=None,
            tool_mode="",
            timeout=eff_timeout,
            cdp_url=bridge.DEFAULT_CDP_URL,
            llm_url=bridge.DEFAULT_LLM_URL,
            llm_model=bridge.DEFAULT_LLM_MODEL,
            gem_url=None,
            reuse_existing=eff_reuse_existing,
            no_launch=eff_no_launch,
            attach_existing=False,
            wait_allow=bridge.DEFAULT_WAIT_ALLOW_SECONDS,
            devtools_active_port_file=None,
            upload_timeout=bridge.DEFAULT_UPLOAD_TIMEOUT_SECONDS,
            debug_upload=False,
            gem_slots=False,
            async_sync=True,
            cold=False,
            strict_warm_pool=False,
            pool_size=None,
            synthetic=bool(job.get("synthetic", False)),
        )
        res = bridge.cmd_run(ns)
        elapsed_ms = int(round((time.monotonic() - t0) * 1000))
        result_path = (
            res.get("archived_result")
            or res.get("result_path")
            or res.get("outbox_result")
        )
        result_text = ""
        if isinstance(result_path, str) and os.path.isfile(result_path):
            try:
                result_text = Path(result_path).read_text(encoding="utf-8", errors="replace")
            except OSError:
                result_text = ""
        if not result_text and isinstance(res.get("result_md"), str):
            result_text = res["result_md"]
        if not result_text and isinstance(res.get("reply_preview"), str):
            result_text = res["reply_preview"]
        if not result_text and isinstance(res.get("bundle_instructions"), str):
            result_text = res["bundle_instructions"]

        latest = _read_job_file(job_path)
        if latest and latest.get("status") == "cancelled":
            return 0

        job["status"] = "done"
        job["task_id"] = res.get("task_id") or res.get("taskId")
        job["channel"] = res.get("channel") or res.get("mode")
        job["result_path"] = result_path
        job["result_text"] = result_text[:MAX_RESULT_STORED_CHARS]
        job["result_preview"] = result_text[:300]
        job["elapsed_ms"] = elapsed_ms
        job["usage_tokens"] = {
            "input_est": res.get("input_tokens_est") or res.get("estimated_input_tokens"),
            "output_est": res.get("output_tokens_est") or res.get("estimated_output_tokens"),
            "saved_est": res.get("estimated_saved_tokens"),
            "prompt_tokens_est": res.get("prompt_tokens_est"),
            "bundle_tokens_est": res.get("bundle_tokens_est"),
            "input_scope": res.get("input_scope"),
        }
        job["finished_at"] = _utc_now_iso()
        job["finished_at_ts"] = time.time()
        _atomic_write_json(job_path, job)
        raw_st = str(res.get("status") or "OK").strip().upper()
        corr_st = "partial" if "PARTIAL" in raw_st else ("error" if raw_st in ("ERROR", "FAIL", "FAILED") or res.get("error") else "complete")
        _emit_worker_correlation(job, status=corr_st, elapsed_ms=elapsed_ms)
        return 0
    except BaseException as exc:
        elapsed_ms = int(round((time.monotonic() - t0) * 1000))
        job["status"] = "error"
        job["elapsed_ms"] = elapsed_ms
        job["error"] = f"{type(exc).__name__}: {str(exc)[:600]}"
        job["finished_at"] = _utc_now_iso()
        job["finished_at_ts"] = time.time()
        _atomic_write_json(job_path, job)
        _emit_worker_correlation(job, status="error", elapsed_ms=elapsed_ms, note=job["error"])
        return 1


def _emit_worker_correlation(
    job: Mapping[str, Any],
    *,
    status: str,
    elapsed_ms: Optional[int] = None,
    note: str = "",
) -> None:
    if not (job.get("trigger_id") or job.get("decision_id")):
        return
    try:
        repo_str = str(_repo_root())
        if repo_str not in sys.path:
            sys.path.insert(0, repo_str)
        import analytics  # noqa: E402

        raw_root = job.get("bridge_root")
        b_root = Path(str(raw_root)).expanduser().resolve() if raw_root else None
        analytics.record_bridge_run_event(
            b_root,
            status=status,
            role=str(job.get("role") or job.get("model") or ""),
            model=str(job.get("model") or ""),
            thinking=str(job.get("thinking") or ""),
            task_type=str(job.get("task_type") or ""),
            task_id=str(job.get("task_id") or "") or None,
            channel=str(job.get("channel") or "") or None,
            trigger_id=str(job.get("trigger_id") or "") or None,
            decision_id=str(job.get("decision_id") or "") or None,
            elapsed_ms=elapsed_ms,
            synthetic=bool(job.get("synthetic", False)) or (_env_bool("AGY_BRIDGE_SYNTHETIC") is True),
            note=note,
        )
    except Exception:
        pass


def autopilot_enable(
    *,
    mode: str = "advisory",
    everyday: bool = True,
    background_dispatch: bool = True,
    warm_daemon: Optional[bool] = None,
    browser_policy: Optional[str] = None,
    trigger_sensitivity: Optional[str] = None,
    bridge_root: Optional[str] = None,
) -> Dict[str, Any]:
    """Enable persistent background Bridge Autopilot (equivalent to `/bridge on`)."""
    eff_mode = mode if mode in ("advisory", "enforce", "shadow") else "advisory"
    raw_cfg = _read_guard_json_dict()
    if browser_policy is not None:
        persisted_policy = normalize_browser_policy(browser_policy)
    else:
        persisted_policy = normalize_browser_policy(raw_cfg.get("browser_policy"))

    if trigger_sensitivity is not None:
        persisted_sensitivity = normalize_trigger_sensitivity(trigger_sensitivity)
    else:
        persisted_sensitivity = normalize_trigger_sensitivity(raw_cfg.get("trigger_sensitivity"))

    if persisted_policy == "existing-only":
        persisted_warm = False
    elif warm_daemon is not None:
        persisted_warm = bool(warm_daemon)
    else:
        persisted_warm = persisted_policy == "warm-pool"

    patch = {
        "autopilot": True,
        "mode": eff_mode,
        "browser_policy": persisted_policy,
        "trigger_sensitivity": persisted_sensitivity,
        "everyday_auto": bool(everyday),
        "background_dispatch": bool(background_dispatch),
        "auto_warm_daemon": bool(persisted_warm),
    }
    saved = save_guard_config_patch(patch)
    runtime_policy = resolve_browser_policy(cfg=saved, env=os.environ)
    runtime_sensitivity = resolve_trigger_sensitivity(cfg=saved, env=os.environ)
    eff_warm = (
        bool(persisted_warm)
        and runtime_policy != "existing-only"
        and _env_bool("AGY_BRIDGE_AUTO_WARM") is not False
    )

    warm_res: Dict[str, Any] = {"skipped": True}
    daemon_alive = False
    daemon_info: Dict[str, Any] = {}
    if eff_warm:
        warm_res = trigger_background_warm_daemon(bridge_root=bridge_root)
        if warm_res.get("already_running") and isinstance(warm_res.get("daemon"), dict):
            daemon_alive = True
            daemon_info = dict(warm_res["daemon"])
    elif warm_daemon is True and runtime_policy == "existing-only":
        warm_res = {"started": False, "skipped": True, "reason": "browser_policy_existing_only"}
    if not daemon_alive and not warm_res.get("started"):
        daemon_alive, daemon_info = probe_warm_daemon(want_status=False, timeout_s=0.10)
    return {
        "ok": True,
        "autopilot": True,
        "mode": eff_mode,
        "browser_policy": runtime_policy,
        "trigger_sensitivity": runtime_sensitivity,
        "no_launch": effective_no_launch(cfg=saved),
        "everyday_auto": bool(everyday),
        "background_dispatch": bool(background_dispatch),
        "auto_warm_daemon": eff_warm,
        "guard_config_path": str(guard_config_path()),
        "saved_config": saved,
        "warm_launch": warm_res,
        "warm_daemon": daemon_info if daemon_alive else {"running": False, "warming": bool(warm_res.get("started"))},
        "active_jobs": [j for j in list_jobs(limit=10) if j.get("status") in ("queued", "running")],
    }


def autopilot_disable(
    *,
    stop_daemon: bool = False,
    keep_mode: Optional[str] = None,
) -> Dict[str, Any]:
    """Disable persistent background Bridge Autopilot (equivalent to `/bridge off`)."""
    target_mode = keep_mode if keep_mode in ("off", "shadow", "advisory") else "off"
    patch = {
        "autopilot": False,
        "background_dispatch": False,
        "mode": target_mode,
    }
    saved = save_guard_config_patch(patch)
    stop_res: Dict[str, Any] = {"skipped": True}
    if stop_daemon:
        try:
            repo_str = str(_repo_root())
            if repo_str not in sys.path:
                sys.path.insert(0, repo_str)
            import relay_daemon  # noqa: E402

            stop_res = relay_daemon.daemon_stop()
        except Exception as exc:
            stop_res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    return {
        "ok": True,
        "autopilot": False,
        "mode": target_mode,
        "background_dispatch": False,
        "guard_config_path": str(guard_config_path()),
        "saved_config": saved,
        "daemon_stop": stop_res,
    }


def autopilot_status(*, bridge_root: Optional[str] = None) -> Dict[str, Any]:
    """Return live status of Autopilot config, Warm Pool Daemon, background jobs, and today's usage."""
    cfg = load_autopilot_config()
    daemon_alive, daemon_info = probe_warm_daemon(want_status=True, timeout_s=0.60)
    recent_jobs = list_jobs(limit=10)
    active_jobs = [j for j in recent_jobs if j.get("status") in ("queued", "running")]

    today_summary: Dict[str, Any] = {}
    try:
        repo_str = str(_repo_root())
        if repo_str not in sys.path:
            sys.path.insert(0, repo_str)
        import usage_report  # noqa: E402

        canon = bridge_root or os.environ.get("AGY_GEMINI_BRIDGE_ROOT", "").strip() or str(
            _home_dir() / ".local" / "share" / "agy-gemini-bridge" / "bridge_work"
        )
        rep = usage_report.build_usage_report(Path(canon).expanduser().resolve(), today_only=True)
        today_summary = {
            "completed_tasks": rep["invocations"]["completed_tasks"],
            "bridge_tokens_total": rep["bridge_tokens"]["total_tokens_est"],
            "agy_saved_4x": rep["agy_savings"]["compounded_tokens_saved_est"],
            "auto_triggers": rep["auto_triggers"]["total_triggers"],
            "everyday_triggers": rep["auto_triggers"]["everyday_triggers"],
            "heavy_triggers": rep["auto_triggers"]["heavy_triggers"],
            "background_dispatched_triggers": rep["auto_triggers"].get("background_dispatched_triggers", 0),
            "conversion_rate_pct": rep["auto_triggers"]["conversion_rate_pct"],
        }
    except Exception:
        today_summary = {}

    return {
        "ok": True,
        "version": AUTOPILOT_VERSION,
        "autopilot": bool(cfg.get("autopilot", False)),
        "mode": cfg.get("mode", "shadow"),
        "browser_policy": cfg.get("browser_policy", DEFAULT_BROWSER_POLICY),
        "trigger_sensitivity": cfg.get("trigger_sensitivity", DEFAULT_TRIGGER_SENSITIVITY),
        "no_launch": effective_no_launch(cfg=cfg),
        "everyday_auto": bool(cfg.get("everyday_auto", True)),
        "background_dispatch": bool(cfg.get("background_dispatch", True)),
        "auto_warm_daemon": bool(cfg.get("auto_warm_daemon", False)),
        "default_everyday_model": cfg.get("default_everyday_model"),
        "default_everyday_thinking": cfg.get("default_everyday_thinking"),
        "default_execution_model": cfg.get("default_execution_model"),
        "default_execution_thinking": cfg.get("default_execution_thinking"),
        "default_heavy_model": cfg.get("default_heavy_model"),
        "default_heavy_thinking": cfg.get("default_heavy_thinking"),
        "guard_config_path": str(guard_config_path()),
        "warm_daemon": daemon_info if daemon_alive else {"running": False, "socket_path": str(resolve_relay_socket_path())},
        "active_jobs_count": len(active_jobs),
        "active_jobs": active_jobs,
        "recent_jobs_count": len(recent_jobs),
        "today": today_summary,
    }


def _main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="autopilot.py")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_worker = sub.add_parser("_worker")
    p_worker.add_argument("--job-id", required=True)
    args = parser.parse_args(argv)
    if args.cmd == "_worker":
        return _execute_worker_job(args.job_id)
    return 1


if __name__ == "__main__":
    raise SystemExit(_main())
