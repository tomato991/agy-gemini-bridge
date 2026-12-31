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

_QUOTA_SIGNALS = ("429", "quota", "rate limit", "rate-limit", "exhausted")
_AIRGAP_ENV_VARS = ("AGY_AIRGAP", "AGY_BRIDGE_AIRGAP", "GEMINI_AIRGAP")
_AIRGAP_TIER_RE = re.compile(r"^\s*tier\s*=\s*['\"]airgap['\"]", re.I | re.M)

ROUTE_EXECUTOR_SCHEMA = "gemini_l4_route_executor/1"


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


def _build_argv(owner: str, feature: str, prompt: str, binary: str) -> List[str]:
    text = prompt if isinstance(prompt, str) else str(prompt or "")
    if owner == "gflow-cli":
        if feature in ("video", "videos", "veo", "omni"):
            return [binary, "t2v", text]
        return [binary, "--model", "nano3", "t2i", text]
    if owner == "web_relay":
        if feature in ("deep-research", "research"):
            return [binary, "run", "--tool-mode", "deep_research", text]
        if feature == "canvas":
            return [binary, "run", "--tool-mode", "canvas", text]
        if feature in ("scheduled", "schedule"):
            return [binary, "scheduled", text] if text else [binary, "scheduled"]
        return [binary, "run", "--tool-mode", "gems", text]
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


def _is_airgap(
    airgap: bool = False,
    env: Optional[Mapping[str, str]] = None,
    cwd: Optional[str] = None,
) -> bool:
    if airgap:
        return True
    environ = os.environ if env is None else env
    for key in _AIRGAP_ENV_VARS:
        val = str(environ.get(key, "") or "").strip().lower()
        if val in ("1", "true", "yes", "on", "airgap"):
            return True
    base = Path(cwd) if cwd else Path.cwd()
    policy = base / ".agy-bridge-policy.toml"
    try:
        if policy.is_file():
            raw = policy.read_text(encoding="utf-8", errors="replace")
            if _AIRGAP_TIER_RE.search(raw):
                return True
    except OSError:
        return True
    return False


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


def plan_route(
    feature: str,
    prompt: Optional[str] = None,
    binary_path: Optional[str] = None,
    which: Optional[Callable[[str], Optional[str]]] = None,
) -> Dict[str, Any]:
    """Build a fail-closed delegation plan without executing anything."""
    info = _classify_feature(feature)
    owner = info["owner"]
    status = info["route_status"]
    if owner not in ALLOWED_OWNERS:
        return {
            "schema": ROUTE_EXECUTOR_SCHEMA,
            "ok": False,
            "feature": info["feature"],
            "owner": owner,
            "route_status": status,
            "code": _refusal_code(status),
            "reason": (
                f"Refused owner {owner!r} with route status {status!r}: "
                "only gflow-cli and web_relay are delegated; no cross-owner fallback"
            ),
            "refused": True,
            "fail_closed": True,
            "dry_run": True,
            "argv": [],
            "executed": False,
        }
    resolver = which if which is not None else shutil.which
    bin_info = _resolve_binary(owner, resolver, binary_path)
    if not bin_info["ok"]:
        return {
            "schema": ROUTE_EXECUTOR_SCHEMA,
            "ok": False,
            "feature": info["feature"],
            "owner": owner,
            "route_status": status,
            "code": bin_info["code"],
            "reason": bin_info["reason"],
            "refused": True,
            "fail_closed": True,
            "dry_run": True,
            "argv": [],
            "executed": False,
        }
    argv = _build_argv(owner, info["feature"], prompt or "", bin_info["binary"])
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
    }


def execute_route(
    feature: str,
    prompt: Optional[str] = None,
    execute: bool = False,
    airgap: bool = False,
    runner: Optional[Callable[..., Any]] = None,
    which: Optional[Callable[[str], Optional[str]]] = None,
    binary_path: Optional[str] = None,
    timeout: float = 300.0,
    env: Optional[Mapping[str, str]] = None,
    cwd: Optional[str] = None,
) -> Dict[str, Any]:
    """Plan or execute one canonical delegation route with zero fallback/retry."""
    airgap_active = _is_airgap(airgap=airgap, env=env, cwd=cwd)
    plan = plan_route(feature, prompt=prompt, binary_path=binary_path, which=which)
    plan["airgap"] = airgap_active
    if not plan["ok"]:
        plan["dry_run"] = not execute
        plan["executed"] = False
        plan["attempts"] = 0
        plan["retried"] = False
        return plan
    if not execute:
        return plan

    plan["dry_run"] = False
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
    try:
        proc = run(
            argv,
            shell=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=env,
            cwd=cwd,
        )
    except subprocess.TimeoutExpired as exc:
        out_text = _as_text(getattr(exc, "stdout", ""))
        err_text = _as_text(getattr(exc, "stderr", ""))
        if _has_quota_signal(out_text, err_text):
            return _quota_result(plan, argv, -1, out_text, err_text)
        plan.update({
            "ok": False,
            "code": "exec_timeout",
            "executed": True,
            "error": "timeout expired",
            "returncode": None,
            "attempts": 1,
            "retried": False,
            "fallback": False,
        })
        return plan
    except OSError as exc:
        msg = str(exc)
        if _has_quota_signal("", msg):
            return _quota_result(plan, argv, -1, "", msg)
        plan.update({
            "ok": False,
            "code": "exec_os_error",
            "executed": False,
            "error": msg,
            "returncode": None,
            "attempts": 1,
            "retried": False,
            "fallback": False,
        })
        return plan

    rc_raw = getattr(proc, "returncode", 0)
    rc = rc_raw if isinstance(rc_raw, int) and not isinstance(rc_raw, bool) else 1
    stdout = _as_text(getattr(proc, "stdout", ""))
    stderr = _as_text(getattr(proc, "stderr", ""))
    if _has_quota_signal(stdout, stderr):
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
        "retried": False,
    })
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
        "reason": "Quota/rate-limit signal detected: stopping cleanly with zero retry and zero fallback",
        "executed": True,
        "argv": argv,
        "returncode": rc,
        "stdout": stdout,
        "stderr": stderr,
        "quota_limited": True,
        "rate_limited": True,
        "fail_closed": True,
        "attempts": 1,
        "retried": False,
        "fallback": False,
    })
    return out


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Opt-in L4 Gemini feature route planner/executor")
    parser.add_argument("--feature", required=True, help="Feature name (for example image or deep-research)")
    parser.add_argument("--prompt", default=None, help="Prompt text passed as an argv element (never shell-joined)")
    parser.add_argument("--exec", dest="execute", action="store_true", help="Explicitly execute the canonical owner")
    parser.add_argument("--airgap", action="store_true", help="Enforce airgap mode (blocks execution)")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON on stdout")
    args = parser.parse_args(list(argv) if argv is not None else None)

    result = execute_route(args.feature, prompt=args.prompt, execute=args.execute, airgap=args.airgap)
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
