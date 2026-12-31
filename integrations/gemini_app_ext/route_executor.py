#!/usr/bin/env python3
"""Opt-in L4 delegation planner and single-owner route executor.

Delegates ONLY to canonical external channels (`gflow-cli` -> `gflow` binary,
`web_relay` -> `agy-bridge` binary). Refuses SKIP, UNKNOWN, BLOCKED, and internal
`gemini-app` routes fail-closed. Dry-run by default, `shell=False` always, zero
auto-fallback to another owner, zero retries on quota or rate-limit signals.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence
from urllib.parse import urlsplit

try:
    import tomllib
except ImportError:  # pragma: no cover - Python < 3.11 fallback
    tomllib = None  # type: ignore[assignment]

ALLOWED_OWNERS = ("gflow-cli", "web_relay")
OWNER_BINARIES = {"gflow-cli": "gflow", "web_relay": "agy-bridge"}

_GFLOW_FEATURES = (
    "image", "images", "4k", "upscale", "layers", "svg",
    "video", "videos", "veo", "omni", "tts", "audio",
)
_WEB_RELAY_FEATURES = (
    "deep-research", "research", "canvas", "scheduled", "schedule", "gems", "gem",
)
_APP_INTERNAL_FEATURES = (
    "gif", "template", "templates", "library", "your-day", "students",
    "chat", "ask", "temp-chat", "code-review", "code-edit", "task",
    "conversations", "models", "mcp",
)
_SKIP_FEATURES = (
    "screen-share", "mic", "voice", "camera", "antigravity",
    "password", "2fa", "captcha", "skip",
)
_BLOCKED_FEATURES = ("blocked", "block", "route-blocked")

_PLANNER_ONLY_FEATURES = {
    "tts": (
        "planner_only_tts_command",
        "Speech synthesis is not delegated to gflow t2i image generation. "
        "Use the gflow-cli TTS workflow directly outside this route executor.",
    ),
    "audio": (
        "planner_only_tts_command",
        "Speech synthesis is not delegated to gflow t2i image generation. "
        "Use the gflow-cli TTS workflow directly outside this route executor.",
    ),
    "scheduled": (
        "planner_only_structured_action_required",
        "Scheduled tasks require a structured action payload, not raw prompt text "
        "passed as a CLI action argument.",
    ),
    "schedule": (
        "planner_only_structured_action_required",
        "Scheduled tasks require a structured action payload, not raw prompt text "
        "passed as a CLI action argument.",
    ),
    "gems": (
        "planner_only_missing_gem_url",
        "Gem delegation requires an explicit valid --gem-url. "
        "--tool-mode gems is not a valid Bridge tool mode.",
    ),
    "gem": (
        "planner_only_missing_gem_url",
        "Gem delegation requires an explicit valid --gem-url. "
        "--tool-mode gems is not a valid Bridge tool mode.",
    ),
}

DEFAULT_TIMEOUT_SEC = 300.0
DEEP_RESEARCH_TIMEOUT_SEC = 660.0
POLICY_FILENAME = ".agy-bridge-policy.toml"

_QUOTA_SIGNALS = ("429", "quota", "rate limit", "rate-limit", "exhausted")
_AIRGAP_ENV_VARS = ("AGY_AIRGAP", "AGY_BRIDGE_AIRGAP", "GEMINI_AIRGAP")
_AIRGAP_BOOL_RE = re.compile(r"^\s*airgap\s*=\s*(true|false)\b", re.I | re.M)
_AIRGAP_KEY_RE = re.compile(r"^\s*airgap\s*=", re.I | re.M)
_AIRGAP_TIER_RE = re.compile(r"^\s*tier\s*=\s*['\"]airgap['\"]", re.I | re.M)

ROUTE_EXECUTOR_SCHEMA = "gemini_l4_route_executor/1"
_GEM_PATH_RE = re.compile(r"^/(?:u/\d+/)?gem/[A-Za-z0-9_-]+(?:/.*)?$")


def _classify_feature(feature: str) -> Dict[str, str]:
    norm = (feature or "").strip().lower().replace("_", "-")
    if norm in _GFLOW_FEATURES:
        return {"feature": norm, "owner": "gflow-cli", "route_status": "DELEGATED"}
    if norm in _WEB_RELAY_FEATURES:
        return {"feature": norm, "owner": "web_relay", "route_status": "DELEGATED"}
    if norm in _APP_INTERNAL_FEATURES:
        return {"feature": norm, "owner": "gemini-app", "route_status": "OWNER_INTERNAL"}
    if norm in _SKIP_FEATURES:
        return {"feature": norm, "owner": "SKIP", "route_status": "SKIP"}
    if norm in _BLOCKED_FEATURES:
        return {"feature": norm, "owner": "BLOCKED", "route_status": "BLOCKED"}
    return {"feature": norm, "owner": "UNKNOWN", "route_status": "UNKNOWN"}


def _is_valid_gem_url(gem_url: Optional[str]) -> bool:
    if not isinstance(gem_url, str) or not gem_url.strip():
        return False
    try:
        parts = urlsplit(gem_url.strip())
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and parts.netloc == "gemini.google.com"
        and _GEM_PATH_RE.match(parts.path) is not None
    )


def _guard_browser_policy(env: Optional[Mapping[str, str]] = None) -> str:
    """Read browser_policy from ~/.config/agy-gemini-bridge/guard.json (read-only)."""
    environ = os.environ if env is None else env
    home = environ.get("HOME") or os.path.expanduser("~")
    guard_path = Path(home) / ".config" / "agy-gemini-bridge" / "guard.json"
    try:
        data = json.loads(guard_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    return str(data.get("browser_policy") or "").strip().lower()


def _build_argv(
    owner: str,
    feature: str,
    prompt: str,
    binary: str,
    gem_url: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> List[str]:
    text = prompt if isinstance(prompt, str) else str(prompt or "")
    if owner == "gflow-cli":
        if feature in _PLANNER_ONLY_FEATURES:
            return []
        if feature in ("video", "videos", "veo", "omni"):
            return [binary, "t2v", text]
        return [binary, "--model", "nano3", "t2i", text]
    if owner == "web_relay":
        if feature in ("deep-research", "research"):
            return [binary, "run", "--tool-mode", "deep_research", text]
        if feature == "canvas":
            return [binary, "run", "--tool-mode", "canvas", text]
        if feature in ("gem", "gems") and _is_valid_gem_url(gem_url):
            mode = "cdp" if _guard_browser_policy(env) == "existing-only" else "ego-browser"
            argv = [
                binary, "run", "--no-cache", "--mode", mode,
                "--gem-url", str(gem_url).strip(),
            ]
            return argv + ([text] if text else [])
    return []


def _refusal_code(route_status: str) -> str:
    if route_status == "SKIP":
        return "route_skip_blocked"
    if route_status == "BLOCKED":
        return "route_blocked_refused"
    if route_status == "UNKNOWN":
        return "route_unknown_refused"
    return "gemini_app_internal_refused"


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value if isinstance(value, str) else str(value)


def _load_repo_policy(cwd: Optional[str] = None) -> Dict[str, Any]:
    """Read `.agy-bridge-policy.toml` matching gemini_app_backend.py, fail closed."""
    base = Path(cwd).expanduser() if cwd else Path.cwd()
    pol_path = base / POLICY_FILENAME
    try:
        is_symlink = pol_path.is_symlink()
        exists = pol_path.exists()
    except OSError as exc:
        return {"airgap": False, "error": f"Cannot stat {POLICY_FILENAME}: {exc}"}
    if is_symlink:
        return {"airgap": False, "error": f"{POLICY_FILENAME} must be a regular file, not a symlink"}
    if not exists:
        return {"airgap": False, "error": None}
    try:
        if not pol_path.is_file():
            return {"airgap": False, "error": f"{POLICY_FILENAME} must be a regular file"}
        text = pol_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        return {"airgap": False, "error": f"Failed to read {POLICY_FILENAME}: {exc}"}

    if tomllib is not None:
        try:
            data = tomllib.loads(text)
        except Exception as exc:
            return {"airgap": False, "error": f"Malformed TOML in {POLICY_FILENAME}: {exc}"}
        if not isinstance(data, dict):
            return {"airgap": False, "error": f"Invalid TOML root in {POLICY_FILENAME}"}
        airgap_val = data.get("airgap", False)
        if not isinstance(airgap_val, bool):
            return {"airgap": False, "error": f"Invalid airgap value in {POLICY_FILENAME}"}
        tier_airgap = _AIRGAP_TIER_RE.search(text) is not None
        return {"airgap": airgap_val or tier_airgap, "error": None}

    m_ag = _AIRGAP_BOOL_RE.search(text)
    if m_ag:
        return {"airgap": m_ag.group(1).lower() == "true", "error": None}
    if _AIRGAP_KEY_RE.search(text):
        return {"airgap": False, "error": f"Invalid airgap value in {POLICY_FILENAME}"}
    return {"airgap": _AIRGAP_TIER_RE.search(text) is not None, "error": None}


def _is_airgap(
    airgap: bool = False,
    env: Optional[Mapping[str, str]] = None,
    cwd: Optional[str] = None,
    policy_info: Optional[Mapping[str, Any]] = None,
) -> bool:
    if airgap:
        return True
    environ = os.environ if env is None else env
    for key in _AIRGAP_ENV_VARS:
        val = str(environ.get(key, "") or "").strip().lower()
        if val in ("1", "true", "yes", "on", "airgap"):
            return True
    info = policy_info if policy_info is not None else _load_repo_policy(cwd)
    return bool(info.get("airgap"))


def _resolve_binary(
    owner: str,
    which: Callable[[str], Optional[str]],
    binary_path: Optional[str] = None,
) -> Dict[str, Any]:
    expected = OWNER_BINARIES[owner]
    if binary_path:
        path = Path(binary_path).expanduser()
        if path.name != expected:
            return {
                "ok": False,
                "code": "binary_path_rejected",
                "reason": f"Explicit binary basename must be {expected!r} for owner {owner!r}",
            }
        try:
            mode = path.stat().st_mode
            valid_file = stat.S_ISREG(mode) and os.access(path, os.X_OK)
        except OSError:
            valid_file = False
        if not valid_file:
            return {
                "ok": False,
                "code": "binary_path_rejected",
                "reason": (
                    f"Explicit binary {str(path)!r} must exist and be an "
                    "executable regular file"
                ),
            }
        return {"ok": True, "binary": str(path)}
    found = which(expected)
    return {"ok": True, "binary": found if found else expected}


def _base_result(info: Mapping[str, str], code: str, reason: str) -> Dict[str, Any]:
    return {
        "schema": ROUTE_EXECUTOR_SCHEMA,
        "ok": False,
        "feature": info["feature"],
        "owner": info["owner"],
        "route_status": info["route_status"],
        "code": code,
        "reason": reason,
        "refused": True,
        "fail_closed": True,
        "dry_run": True,
        "argv": [],
        "executed": False,
        "attempts": 0,
        "retried": False,
        "fallback": False,
    }


def plan_route(
    feature: str,
    prompt: Optional[str] = None,
    binary_path: Optional[str] = None,
    which: Optional[Callable[[str], Optional[str]]] = None,
    gem_url: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Build a fail-closed delegation plan without executing anything."""
    info = _classify_feature(feature)
    owner = info["owner"]
    status = info["route_status"]
    if owner not in ALLOWED_OWNERS:
        return _base_result(
            info,
            _refusal_code(status),
            f"Refused owner {owner!r} with route status {status!r}: "
            "only gflow-cli and web_relay are delegated, no cross-owner fallback",
        )

    planner_hit = _PLANNER_ONLY_FEATURES.get(info["feature"])
    if planner_hit is not None:
        code, hint = planner_hit
        if info["feature"] in ("gem", "gems") and gem_url is not None:
            if not _is_valid_gem_url(gem_url):
                return _base_result(
                    info,
                    "invalid_gem_url",
                    "Explicit gem_url must be an HTTPS gemini.google.com Gem URL "
                    "(https://gemini.google.com/gem/<id> or /u/<n>/gem/<id>), not an ordinary chat URL",
                )
        else:
            out = _base_result(info, code, hint)
            out["hint"] = hint
            out["planner_only"] = True
            return out

    resolver = which if which is not None else shutil.which
    bin_info = _resolve_binary(owner, resolver, binary_path)
    if not bin_info["ok"]:
        return _base_result(info, bin_info["code"], bin_info["reason"])

    argv = _build_argv(
        owner, info["feature"], prompt or "", bin_info["binary"], gem_url=gem_url, env=env
    )
    if not argv:
        return _base_result(info, "planner_only_unsupported_route", "No canonical delegation argv for route")
    return {
        "schema": ROUTE_EXECUTOR_SCHEMA,
        "ok": True,
        "feature": info["feature"],
        "owner": owner,
        "route_status": status,
        "code": "planned",
        "argv": argv,
        "dry_run": True,
        "executed": False,
        "shell": False,
        "attempts": 0,
        "retried": False,
        "fallback": False,
    }


def _retry_fields(owner: str, spawned: bool) -> Dict[str, Any]:
    if owner == "web_relay" and spawned:
        return {"retried": None, "child_retry_policy": "bridge_account_failover"}
    return {"retried": False, "child_retry_policy": "executor_zero_child_retry"}


def _resolve_timeout(feature: str, timeout: Optional[float], timeout_sec: Optional[float]) -> float:
    if timeout_sec is not None:
        return float(timeout_sec)
    if timeout is not None:
        return float(timeout)
    if feature == "deep-research":
        return DEEP_RESEARCH_TIMEOUT_SEC
    return DEFAULT_TIMEOUT_SEC


def execute_route(
    feature: str,
    prompt: Optional[str] = None,
    execute: bool = False,
    airgap: bool = False,
    runner: Optional[Callable[..., Any]] = None,
    which: Optional[Callable[[str], Optional[str]]] = None,
    binary_path: Optional[str] = None,
    timeout: Optional[float] = None,
    env: Optional[Mapping[str, str]] = None,
    cwd: Optional[str] = None,
    timeout_sec: Optional[float] = None,
    gem_url: Optional[str] = None,
) -> Dict[str, Any]:
    """Plan or execute one canonical delegation route with zero executor retry.

    `attempts` counts executor child invocations. For `web_relay` spawns, Bridge
    itself may fail over across accounts, so `retried` is reported as `None` with
    `child_retry_policy: "bridge_account_failover"`.
    """
    policy_info = _load_repo_policy(cwd)
    airgap_active = _is_airgap(airgap=airgap, env=env, cwd=cwd, policy_info=policy_info)
    plan = plan_route(
        feature, prompt=prompt, binary_path=binary_path, which=which, gem_url=gem_url, env=env
    )
    plan["airgap"] = airgap_active
    plan["policy_error"] = policy_info.get("error")
    if not plan["ok"]:
        plan["dry_run"] = not execute
        plan["executed"] = False
        plan["attempts"] = 0
        plan["retried"] = False
        return plan

    try:
        outer_timeout = _resolve_timeout(plan["feature"], timeout, timeout_sec)
    except (TypeError, ValueError):
        outer_timeout = -1.0
    plan["timeout_sec"] = outer_timeout

    if not execute:
        return plan

    plan["dry_run"] = False
    if outer_timeout <= 0:
        plan.update({
            "ok": False,
            "code": "invalid_timeout",
            "reason": "Outer timeout budget must be a positive number of seconds",
            "executed": False,
            "attempts": 0,
            "retried": False,
            "fallback": False,
        })
        return plan

    if policy_info.get("error"):
        plan.update({
            "ok": False,
            "code": "policy_invalid",
            "reason": f"{policy_info['error']}: outbound delegation is fail-closed",
            "fail_closed": True,
            "refused": True,
            "executed": False,
            "attempts": 0,
            "retried": False,
            "fallback": False,
        })
        return plan

    if airgap_active:
        plan.update({
            "ok": False,
            "code": "airgap_blocked",
            "reason": "Airgap policy/env/flag is active: outbound delegation is fail-closed",
            "fail_closed": True,
            "refused": True,
            "attempts": 0,
            "retried": False,
            "fallback": False,
        })
        return plan

    run = runner if runner is not None else subprocess.run
    argv = list(plan["argv"])
    owner = plan["owner"]
    try:
        proc = run(
            argv,
            shell=False,
            capture_output=True,
            text=True,
            timeout=outer_timeout,
            check=False,
            env=env,
            cwd=cwd,
        )
    except subprocess.TimeoutExpired as exc:
        out_text = _as_text(getattr(exc, "stdout", ""))
        err_text = _as_text(getattr(exc, "stderr", ""))
        plan.update(_retry_fields(owner, spawned=True))
        if _has_quota_signal(out_text, err_text):
            return _quota_result(plan, argv, -1, out_text, err_text)
        plan.update({
            "ok": False,
            "code": "exec_timeout",
            "executed": True,
            "error": "timeout expired",
            "returncode": None,
            "attempts": 1,
            "fallback": False,
        })
        return plan
    except OSError as exc:
        msg = str(exc)
        plan.update(_retry_fields(owner, spawned=False))
        if _has_quota_signal("", msg):
            return _quota_result(plan, argv, -1, "", msg)
        plan.update({
            "ok": False,
            "code": "exec_os_error",
            "executed": False,
            "error": msg,
            "returncode": None,
            "attempts": 1,
            "fallback": False,
        })
        return plan

    rc_raw = getattr(proc, "returncode", 0)
    rc = rc_raw if isinstance(rc_raw, int) and not isinstance(rc_raw, bool) else 1
    stdout = _as_text(getattr(proc, "stdout", ""))
    stderr = _as_text(getattr(proc, "stderr", ""))
    quota_hit = _has_quota_signal(stdout, stderr) if rc != 0 else _has_quota_signal("", stderr)
    if quota_hit:
        plan.update(_retry_fields(owner, spawned=True))
        return _quota_result(plan, argv, rc, stdout, stderr)

    plan.update({
        "ok": rc == 0,
        "code": "executed" if rc == 0 else "exec_failed",
        "executed": True,
        "argv": argv,
        "returncode": rc,
        "stdout": stdout,
        "stderr": stderr,
        "attempts": 1,
        "fallback": False,
    })
    plan.update(_retry_fields(owner, spawned=True))
    return plan


def _has_quota_signal(stdout: str, stderr: str) -> bool:
    blob = f"{stdout}\n{stderr}".lower()
    return any(sig in blob for sig in _QUOTA_SIGNALS)


def _quota_result(
    plan: Dict[str, Any],
    argv: List[str],
    rc: int,
    stdout: str,
    stderr: str,
) -> Dict[str, Any]:
    out = dict(plan)
    out.update({
        "ok": False,
        "code": "quota_exhausted",
        "reason": "Quota/rate-limit signal detected: stopping cleanly with zero executor retry and zero fallback",
        "executed": True,
        "argv": argv,
        "returncode": rc,
        "stdout": stdout,
        "stderr": stderr,
        "quota_limited": True,
        "rate_limited": True,
        "fail_closed": True,
        "attempts": 1,
        "fallback": False,
    })
    if "retried" not in out:
        out["retried"] = False
    return out


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Opt-in L4 Gemini feature route planner/executor")
    parser.add_argument("--feature", required=True, help="Feature name (for example image or deep-research)")
    parser.add_argument("--prompt", default=None, help="Prompt text passed as an argv element (never shell-joined)")
    parser.add_argument("--gem-url", dest="gem_url", default=None, help="Explicit Gem URL for gem/gems delegation")
    parser.add_argument(
        "--timeout",
        dest="timeout",
        type=float,
        default=None,
        help="Outer subprocess timeout in seconds (default: 660 for deep-research, 300 otherwise)",
    )
    parser.add_argument("--exec", dest="execute", action="store_true", help="Explicitly execute the canonical owner")
    parser.add_argument("--airgap", action="store_true", help="Enforce airgap mode (blocks execution)")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON on stdout")
    args = parser.parse_args(list(argv) if argv is not None else None)

    result = execute_route(
        args.feature,
        prompt=args.prompt,
        execute=args.execute,
        airgap=args.airgap,
        timeout=args.timeout,
        gem_url=args.gem_url,
    )
    if args.json:
        print(json.dumps(result, sort_keys=True))
    else:
        mode = "EXEC" if args.execute else "DRY-RUN"
        print(f"{mode} feature={result['feature']} owner={result['owner']} ok={result['ok']} code={result['code']}")
        if result.get("argv"):
            print(f"argv={json.dumps(result['argv'])}")
        if not result["ok"] and result.get("reason"):
            print(f"reason={result['reason']}")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
