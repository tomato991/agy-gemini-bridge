#!/usr/bin/env python3
"""Zero-dependency setup and read-only diagnostics (`setup` & `doctor`) for agy-gemini-bridge.

Compatible with Python 3.8+ standard library only, cross-platform (Linux/macOS),
strictly read-only in `doctor` (never spawns any browser), and zero hardcoded
host paths or Emoji.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import inspect
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

import autopilot  # noqa: E402
import guard_ops  # noqa: E402
import web_relay  # noqa: E402

DX_OPS_VERSION = "3.2.0"

VALID_BROWSER_POLICIES = ("existing-only", "existing-first", "warm-pool")
SETUP_BROWSER_POLICIES = ("auto",) + VALID_BROWSER_POLICIES
VALID_TRIGGER_SENSITIVITIES = ("conservative", "balanced", "proactive")
DEFAULT_TRIGGER_SENSITIVITY = "balanced"

_BROWSER_POLICY_ALIASES: Dict[str, str] = {
    "existing-only": "existing-only",
    "existing_only": "existing-only",
    "reuse-existing": "existing-only",
    "reuse_existing": "existing-only",
    "no-launch": "existing-only",
    "no_launch": "existing-only",
    "existing-first": "existing-first",
    "existing_first": "existing-first",
    "auto": "existing-first",
    "warm-pool": "warm-pool",
    "warm_pool": "warm-pool",
}

_GEMINI_PROBE_URL = "https://gemini.google.com/app"
_PROXY_CRED_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)([^\s/@]+)@")
_CAPTCHA_HINTS = ("/sorry/", "sorry/index", "recaptcha")


class DxOpsError(Exception):
    """Controlled error raised by dx_ops setup/doctor workflows."""


def _home_dir() -> Path:
    return Path(os.path.expanduser("~"))


def _resolve_repo_root(repo_root: Optional[Path] = None) -> Path:
    if repo_root is not None:
        return Path(repo_root).expanduser().resolve()
    return Path(__file__).resolve().parent


def redact_proxy_credentials(text: str) -> str:
    """Mask any `user:pass@` or `token@` userinfo in URLs and error strings."""
    if not text:
        return text

    def _mask(match: re.Match) -> str:
        scheme = match.group(1)
        userinfo = match.group(2)
        masked = "***:***" if ":" in userinfo else "***"
        return f"{scheme}{masked}@"

    return _PROXY_CRED_RE.sub(_mask, str(text))


def normalize_browser_policy(
    raw: Optional[str], *, allow_auto: bool = False
) -> str:
    """Normalize browser_policy string or raise DxOpsError on unknown values."""
    cleaned = str(raw or "").strip().lower()
    if not cleaned:
        return "auto" if allow_auto else "existing-first"
    if allow_auto and cleaned == "auto":
        return "auto"
    if cleaned in _BROWSER_POLICY_ALIASES:
        return _BROWSER_POLICY_ALIASES[cleaned]
    allowed = ", ".join(SETUP_BROWSER_POLICIES if allow_auto else VALID_BROWSER_POLICIES)
    raise DxOpsError(
        f"Invalid browser_policy {raw!r}; expected one of: {allowed}."
    )


def normalize_trigger_sensitivity(raw: Optional[str]) -> str:
    """Normalize trigger_sensitivity string or raise DxOpsError on unknown values."""
    cleaned = str(raw or "").strip().lower()
    if not cleaned:
        return DEFAULT_TRIGGER_SENSITIVITY
    if cleaned in VALID_TRIGGER_SENSITIVITIES:
        return cleaned
    allowed = ", ".join(VALID_TRIGGER_SENSITIVITIES)
    raise DxOpsError(
        f"Invalid trigger_sensitivity {raw!r}; expected one of: {allowed}."
    )


def _probe_tcp_loopback(port: int, timeout: float = 0.25) -> bool:
    if not (1 <= port <= 65535):
        return False
    sock: Optional[socket.socket] = None
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        return True
    except OSError:
        return False
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def _probe_rclone() -> Optional[str]:
    found = shutil.which("rclone")
    if found:
        return found
    fallback = _home_dir() / ".local" / "bin" / "rclone"
    if fallback.is_file() and os.access(fallback, os.X_OK):
        return str(fallback)
    return None


def _check_python_version() -> Dict[str, Any]:
    ver_str = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    ok = sys.version_info >= (3, 8)
    return {
        "id": "python",
        "label": "Python >= 3.8",
        "status": "PASS" if ok else "FAIL",
        "detail": f"{ver_str} ({sys.executable})",
        "remediation": None if ok else "Install Python 3.8 or newer and ensure `python3` is on PATH.",
        "data": {"version": ver_str, "ok": ok},
    }


def _check_cli_path() -> Dict[str, Any]:
    home = _home_dir()
    local_bin = home / ".local" / "bin"
    found: Dict[str, Optional[str]] = {}
    on_disk: Dict[str, bool] = {}
    for cmd in ("agy-bridge", "bridge-usage"):
        found[cmd] = shutil.which(cmd)
        cand = local_bin / cmd
        on_disk[cmd] = os.path.lexists(cand) and os.access(cand, os.X_OK)

    missing_path = [cmd for cmd, path in found.items() if not path]
    if not missing_path:
        return {
            "id": "cli_path",
            "label": "CLI on PATH",
            "status": "PASS",
            "detail": f"agy-bridge={found['agy-bridge']}, bridge-usage={found['bridge-usage']}",
            "remediation": None,
            "data": {"found": found, "in_local_bin": on_disk},
        }

    if all(on_disk.values()):
        remediation = f'export PATH="{local_bin}:$PATH"'
        detail = f"Installed in {local_bin} but missing from PATH: {', '.join(missing_path)}"
    else:
        remediation = "./install.sh"
        detail = f"Not found on PATH: {', '.join(missing_path)}"

    return {
        "id": "cli_path",
        "label": "CLI on PATH",
        "status": "WARN",
        "detail": detail,
        "remediation": remediation,
        "data": {"found": found, "in_local_bin": on_disk},
    }


def _verify_mcp_server_import(mcp_path: Path) -> Tuple[bool, Optional[str]]:
    if not mcp_path.is_file():
        return False, f"Missing {mcp_path}"
    try:
        src = mcp_path.read_text(encoding="utf-8")
        compile(src, str(mcp_path), "exec")
    except (OSError, UnicodeDecodeError, SyntaxError) as exc:
        return False, f"Syntax/read error in mcp_server.py: {type(exc).__name__}: {exc}"

    mod_name = "_agy_bridge_doctor_mcp_probe"
    orig_sys_path = list(sys.path)
    try:
        spec = importlib.util.spec_from_file_location(mod_name, str(mcp_path))
        if spec is None or spec.loader is None:
            return False, f"Cannot load module spec from {mcp_path}"
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        tools = getattr(mod, "TOOL_DEFINITIONS", None)
        if not isinstance(tools, list) or not tools:
            return False, "mcp_server.py loaded but TOOL_DEFINITIONS is empty"
        return True, None
    except Exception as exc:
        return False, f"Import error in mcp_server.py: {type(exc).__name__}: {exc}"
    finally:
        sys.modules.pop(mod_name, None)
        sys.path[:] = orig_sys_path


def _file_sha256(path: Path) -> Optional[str]:
    try:
        digest = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _check_plugin_and_skills(
    repo_root: Path, *, timeout: float = 3.0
) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    home = _home_dir()
    plugin_dir = home / guard_ops.PLUGIN_INSTALL_REL
    skill_modern = home / guard_ops.SKILL_INSTALL_MODERN_REL
    skill_legacy = home / guard_ops.SKILL_INSTALL_LEGACY_REL

    plugin_json_path = plugin_dir / "plugin.json"
    mcp_cfg_path = plugin_dir / "mcp_config.json"
    hooks_json_path = plugin_dir / "hooks.json"
    mcp_server_path = plugin_dir / "scripts" / "mcp_server.py"

    plugin_exists = os.path.lexists(plugin_dir) and plugin_dir.exists()
    plugin_broken = plugin_dir.is_symlink() and not plugin_dir.exists()

    plugin_version: Optional[str] = None
    plugin_json_ok = False
    mcp_cfg_ok = False
    hooks_json_ok = False
    mcp_server_ok = False
    version_mismatch = False
    symlink_ssot = False
    drifted_files: List[str] = []
    script_hashes: Dict[str, Dict[str, Optional[str]]] = {}
    issues: List[str] = []

    if plugin_broken:
        issues.append("plugin symlink is broken")
    elif not plugin_exists:
        issues.append(f"plugin not mounted at {plugin_dir}")
    else:
        repo_plugin_dir = repo_root / "plugins" / "agy-gemini-bridge"
        try:
            symlink_ssot = bool(
                plugin_dir.is_symlink()
                and repo_plugin_dir.exists()
                and os.path.realpath(str(plugin_dir)) == os.path.realpath(str(repo_plugin_dir))
            )
        except OSError:
            symlink_ssot = False
        try:
            pdata = json.loads(plugin_json_path.read_text(encoding="utf-8"))
            if isinstance(pdata, dict) and pdata.get("name"):
                plugin_json_ok = True
                plugin_version = str(pdata.get("version") or "")
                if plugin_version != DX_OPS_VERSION:
                    version_mismatch = True
                    issues.append(
                        f"plugin version mismatch (mounted={plugin_version or 'unknown'}, "
                        f"expected={DX_OPS_VERSION})"
                    )
            else:
                issues.append("plugin.json invalid object")
        except Exception as exc:
            issues.append(f"plugin.json error: {type(exc).__name__}")

        try:
            mdata = json.loads(mcp_cfg_path.read_text(encoding="utf-8"))
            if isinstance(mdata, dict) and isinstance(mdata.get("mcpServers"), dict):
                mcp_cfg_ok = True
            else:
                issues.append("mcp_config.json missing mcpServers")
        except Exception as exc:
            issues.append(f"mcp_config.json error: {type(exc).__name__}")

        try:
            hdata = json.loads(hooks_json_path.read_text(encoding="utf-8"))
            if isinstance(hdata, dict) and "agy-gemini-bridge-guard" in hdata:
                hooks_json_ok = True
            else:
                issues.append("hooks.json missing agy-gemini-bridge-guard")
        except Exception as exc:
            issues.append(f"hooks.json error: {type(exc).__name__}")

        mcp_server_ok, mcp_err = _verify_mcp_server_import(mcp_server_path)
        if not mcp_server_ok and mcp_err:
            issues.append(mcp_err)

        if not symlink_ssot:
            check_scripts = ["mcp_server.py", "agy_guard.py"]
            if (repo_plugin_dir / "scripts" / "mcp_shim.py").is_file() and (
                plugin_dir / "scripts" / "mcp_shim.py"
            ).is_file():
                check_scripts.append("mcp_shim.py")
            for script_name in check_scripts:
                repo_script = repo_plugin_dir / "scripts" / script_name
                mounted_script = plugin_dir / "scripts" / script_name
                repo_sha = _file_sha256(repo_script) if repo_script.is_file() else None
                mounted_sha = _file_sha256(mounted_script) if mounted_script.is_file() else None
                script_hashes[script_name] = {
                    "repo_sha256": repo_sha,
                    "mounted_sha256": mounted_sha,
                }
                if repo_sha and mounted_sha and repo_sha != mounted_sha:
                    drifted_files.append(script_name)
            if drifted_files:
                issues.append(
                    f"plugin script sha256 drift ({', '.join(drifted_files)}); "
                    "re-run ./install.sh --force"
                )

    structural_error = plugin_broken or (
        plugin_exists
        and not (plugin_json_ok and mcp_cfg_ok and hooks_json_ok and mcp_server_ok)
    )
    if structural_error:
        plugin_status = "FAIL"
    elif not plugin_exists or version_mismatch or bool(drifted_files):
        plugin_status = "WARN"
    else:
        plugin_status = "PASS"

    plugin_detail = (
        f"mounted (version={plugin_version or 'unknown'}, plugin/mcp/hooks/mcp_server ok)"
        if plugin_status == "PASS"
        else "; ".join(issues)
    )
    plugin_check = {
        "id": "agy_plugin",
        "label": "AGY Plugin & MCP",
        "status": plugin_status,
        "detail": plugin_detail,
        "remediation": None if plugin_status == "PASS" else "./install.sh --force",
        "data": {
            "plugin_dir": str(plugin_dir),
            "exists": plugin_exists,
            "broken_symlink": plugin_broken,
            "symlink_ssot": symlink_ssot,
            "version": plugin_version,
            "expected_version": DX_OPS_VERSION,
            "version_mismatch": version_mismatch,
            "drifted_files": drifted_files,
            "script_hashes": script_hashes,
            "plugin_json_ok": plugin_json_ok,
            "mcp_config_ok": mcp_cfg_ok,
            "hooks_json_ok": hooks_json_ok,
            "mcp_server_ok": mcp_server_ok,
        },
    }

    modern_ok = (skill_modern / "SKILL.md").is_file()
    legacy_ok = (skill_legacy / "SKILL.md").is_file()
    modern_broken = skill_modern.is_symlink() and not skill_modern.exists()
    legacy_broken = skill_legacy.is_symlink() and not skill_legacy.exists()

    if modern_ok or legacy_ok:
        active_skills = []
        if modern_ok:
            active_skills.append(str(skill_modern))
        if legacy_ok:
            active_skills.append(str(skill_legacy))
        skill_status = "PASS"
        skill_detail = ", ".join(active_skills)
        skill_rem = None
    elif modern_broken or legacy_broken:
        skill_status = "FAIL"
        skill_detail = "skill symlink is broken"
        skill_rem = "./install.sh --force"
    else:
        skill_status = "WARN"
        skill_detail = f"skill not linked at {skill_modern} or {skill_legacy}"
        skill_rem = "agy-bridge setup"

    skill_check = {
        "id": "agy_skill",
        "label": "AGY Skill",
        "status": skill_status,
        "detail": skill_detail,
        "remediation": skill_rem,
        "data": {
            "modern_path": str(skill_modern),
            "modern_ok": modern_ok,
            "legacy_path": str(skill_legacy),
            "legacy_ok": legacy_ok,
        },
    }

    agy_bin = shutil.which("agy")
    agy_version_str: Optional[str] = None
    if not agy_bin:
        agy_check = {
            "id": "agy_cli",
            "label": "AGY CLI",
            "status": "SKIP",
            "detail": "`agy` not found on PATH (standalone `agy-bridge` CLI works without `agy`)",
            "remediation": None,
            "data": {"installed": False, "path": None, "version": None},
        }
    else:
        try:
            proc = subprocess.run(
                [agy_bin, "--version"],
                capture_output=True,
                text=True,
                timeout=max(0.5, min(float(timeout), 3.0)),
                check=False,
            )
            out = (proc.stdout or proc.stderr or "").strip().splitlines()
            agy_version_str = out[0].strip() if out else f"exit={proc.returncode}"
            agy_status = "PASS" if proc.returncode == 0 else "WARN"
        except Exception as exc:
            agy_version_str = f"probe failed: {type(exc).__name__}"
            agy_status = "WARN"
        agy_check = {
            "id": "agy_cli",
            "label": "AGY CLI",
            "status": agy_status,
            "detail": f"{agy_version_str} ({agy_bin})",
            "remediation": None if agy_status == "PASS" else "Verify `agy --version` works.",
            "data": {"installed": True, "path": agy_bin, "version": agy_version_str},
        }

    return plugin_check, skill_check, agy_check


def _resolve_effective_guard_policy(cfg_state: Dict[str, Any]) -> Dict[str, Any]:
    cfg_data = cfg_state.get("guard_config_data")
    if not isinstance(cfg_data, dict):
        cfg_data = {}

    raw_policy = cfg_data.get("browser_policy")
    policy_source = "guard.json" if raw_policy is not None else "default"
    policy_valid = True
    policy_error: Optional[str] = None
    effective_policy = "existing-first"

    env_policy = os.environ.get("AGY_BRIDGE_BROWSER_POLICY", "").strip()
    env_no_launch = os.environ.get("AGY_BRIDGE_NO_LAUNCH", "").strip().lower() in ("1", "true", "yes", "on")

    if raw_policy is not None:
        try:
            effective_policy = normalize_browser_policy(str(raw_policy), allow_auto=False)
        except DxOpsError as exc:
            policy_valid = False
            policy_error = str(exc)

    if env_no_launch:
        effective_policy = "existing-only"
        policy_source = "env:AGY_BRIDGE_NO_LAUNCH"
    elif env_policy:
        try:
            effective_policy = normalize_browser_policy(env_policy, allow_auto=False)
            policy_source = "env:AGY_BRIDGE_BROWSER_POLICY"
        except DxOpsError as exc:
            policy_valid = False
            policy_error = str(exc)

    auto_warm_raw = cfg_data.get("auto_warm_daemon")
    if auto_warm_raw is None:
        auto_warm = effective_policy == "warm-pool"
    else:
        auto_warm = bool(auto_warm_raw)
    env_warm = os.environ.get("AGY_BRIDGE_AUTO_WARM", "").strip().lower()
    if env_warm in ("0", "false", "no", "off"):
        auto_warm = False
    elif env_warm in ("1", "true", "yes", "on") and effective_policy != "existing-only":
        auto_warm = True
    if effective_policy == "existing-only":
        auto_warm = False

    raw_sens = cfg_data.get("trigger_sensitivity")
    sens_source = "guard.json" if raw_sens is not None else "default"
    sens_valid = True
    sens_error: Optional[str] = None
    effective_sens = DEFAULT_TRIGGER_SENSITIVITY
    if raw_sens is not None:
        try:
            effective_sens = normalize_trigger_sensitivity(str(raw_sens))
        except DxOpsError as exc:
            sens_valid = False
            sens_error = str(exc)

    env_sens = os.environ.get("AGY_BRIDGE_TRIGGER_SENSITIVITY", "").strip()
    if env_sens:
        try:
            effective_sens = normalize_trigger_sensitivity(env_sens)
            sens_source = "env:AGY_BRIDGE_TRIGGER_SENSITIVITY"
            sens_valid = True
            sens_error = None
        except DxOpsError as exc:
            sens_valid = False
            sens_error = str(exc)

    return {
        "browser_policy": effective_policy,
        "policy_source": policy_source,
        "policy_valid": policy_valid,
        "policy_error": policy_error,
        "auto_warm_daemon": auto_warm,
        "trigger_sensitivity": effective_sens,
        "sensitivity_source": sens_source,
        "sensitivity_valid": sens_valid,
        "sensitivity_error": sens_error,
    }


def _extract_slot_pool_counts(
    slot_status: Mapping[str, Any],
    *,
    max_tabs: int,
    default_max_heavy: Optional[int] = None,
) -> Tuple[int, int, int, int]:
    """Extract (busy_tabs, max_tabs, heavy_busy, max_heavy) safely from slot pool status."""
    try:
        eff_max_tabs = int(slot_status.get("max_slots") or max_tabs)
    except (TypeError, ValueError):
        eff_max_tabs = max_tabs
    legacy_held = bool(slot_status.get("legacy_lock_held"))
    try:
        busy_tabs = eff_max_tabs if legacy_held else int(slot_status.get("busy_slots") or 0)
    except (TypeError, ValueError):
        busy_tabs = eff_max_tabs if legacy_held else 0
    fallback_heavy = (
        int(default_max_heavy)
        if default_max_heavy is not None
        else autopilot.resolve_max_heavy_tabs(max_slots=eff_max_tabs)
    )
    raw_max_heavy = slot_status.get("max_heavy_slots")
    try:
        eff_max_heavy = int(raw_max_heavy) if raw_max_heavy is not None else fallback_heavy
    except (TypeError, ValueError):
        eff_max_heavy = fallback_heavy
    raw_heavy_busy = slot_status.get("heavy_busy_slots")
    try:
        heavy_busy = eff_max_heavy if legacy_held else int(raw_heavy_busy or 0)
    except (TypeError, ValueError):
        heavy_busy = eff_max_heavy if legacy_held else 0
    return busy_tabs, eff_max_tabs, heavy_busy, eff_max_heavy


def _check_guard_config(
    *, workspace: Optional[str], repo_root: Path, bridge_root: Optional[Path] = None
) -> Dict[str, Any]:
    cfg_state = guard_ops._read_guard_config_state()
    pol = _resolve_effective_guard_policy(cfg_state)
    max_tabs = int(cfg_state.get("max_parallel_tabs") or autopilot.DEFAULT_MAX_PARALLEL_TABS)
    max_bg_jobs = int(cfg_state.get("max_concurrent_bg_jobs") or autopilot.DEFAULT_MAX_CONCURRENT_BG_JOBS)
    max_heavy = int(cfg_state.get("max_heavy_tabs") or autopilot.resolve_max_heavy_tabs(max_slots=max_tabs))
    raw_pace = cfg_state.get("launch_pace_seconds")
    launch_pace = float(raw_pace if raw_pace is not None else autopilot.DEFAULT_LAUNCH_PACE_SECONDS)
    slot_kwargs: Dict[str, Any] = {"bridge_root": bridge_root, "max_slots": max_tabs}
    try:
        slot_params = inspect.signature(autopilot.get_browser_slot_pool_status).parameters
        if "max_heavy_slots" in slot_params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in slot_params.values()
        ):
            slot_kwargs["max_heavy_slots"] = max_heavy
    except (TypeError, ValueError):
        pass
    slot_status = autopilot.get_browser_slot_pool_status(**slot_kwargs)
    busy_tabs, eff_max_tabs, heavy_busy, eff_max_heavy = _extract_slot_pool_counts(
        slot_status,
        max_tabs=max_tabs,
        default_max_heavy=max_heavy,
    )
    conc_part = (
        f"parallel_tabs={eff_max_tabs} (busy={busy_tabs}/{eff_max_tabs}, "
        f"heavy={heavy_busy}/{eff_max_heavy}), max_bg_jobs={max_bg_jobs}, "
        f"launch_pace={launch_pace}s"
    )

    hook_ms: Optional[float] = None
    hook_ok = False
    trigger_ready = False
    try:
        mod = guard_ops._load_guard_module(repo_root)
        classify_kwargs: Dict[str, Any] = {}
        try:
            if "sensitivity" in inspect.signature(mod.classify_prompt_intent).parameters:
                classify_kwargs["sensitivity"] = pol["trigger_sensitivity"]
        except (TypeError, ValueError):
            pass
        t0 = time.perf_counter()
        probe_res = mod.classify_prompt_intent("fix typo on line 1", **classify_kwargs)
        hook_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        hook_ok = hook_ms < 15.0
        trigger_ready = isinstance(probe_res, dict) and "tier" in probe_res and "would_nudge" in probe_res
    except Exception:
        hook_ms = None
        trigger_ready = False

    if not cfg_state["guard_config_valid"] or not pol["policy_valid"] or not pol["sensitivity_valid"]:
        status = "FAIL"
        err = cfg_state.get("guard_config_error") or pol.get("policy_error") or pol.get("sensitivity_error")
        detail = f"Invalid guard.json: {err}"
        rem = "Inspect ~/.config/agy-gemini-bridge/guard.json or run `agy-bridge setup --force`"
    elif not cfg_state["guard_config_exists"]:
        status = "WARN"
        hook_part = f", hook={hook_ms}ms" if hook_ms is not None else ""
        detail = (
            f"guard.json missing (defaults: mode={cfg_state['effective_mode']}, "
            f"browser_policy={pol['browser_policy']}, "
            f"sensitivity={pol['trigger_sensitivity']}, "
            f"auto_warm_daemon={pol['auto_warm_daemon']}, "
            f"{conc_part}{hook_part})"
        )
        rem = "agy-bridge setup"
    else:
        status = "PASS"
        hook_part = f", hook={hook_ms}ms" if hook_ms is not None else ""
        detail = (
            f"mode={cfg_state['effective_mode']} ({cfg_state['config_source']}), "
            f"browser_policy={pol['browser_policy']}, "
            f"sensitivity={pol['trigger_sensitivity']}, "
            f"auto_warm_daemon={pol['auto_warm_daemon']}, "
            f"{conc_part}{hook_part}"
        )
        rem = None

    return {
        "id": "guard_config",
        "label": "Guard Config",
        "status": status,
        "detail": detail,
        "remediation": rem,
        "data": {
            "guard_config_path": cfg_state["guard_config_path"],
            "exists": cfg_state["guard_config_exists"],
            "valid": bool(cfg_state["guard_config_valid"] and pol["policy_valid"] and pol["sensitivity_valid"]),
            "mode": cfg_state["effective_mode"],
            "mode_source": cfg_state["config_source"],
            "browser_policy": pol["browser_policy"],
            "policy_source": pol["policy_source"],
            "trigger_sensitivity": pol["trigger_sensitivity"],
            "sensitivity_source": pol["sensitivity_source"],
            "trigger_classifier_ready": trigger_ready,
            "auto_warm_daemon": pol["auto_warm_daemon"],
            "existing_attached_bg_dispatch": bool(cfg_state.get("existing_attached_bg_dispatch", False)),
            "max_parallel_tabs": max_tabs,
            "max_parallel_tabs_source": cfg_state.get("max_parallel_tabs_source", "default"),
            "max_concurrent_bg_jobs": max_bg_jobs,
            "max_concurrent_bg_jobs_source": cfg_state.get("max_concurrent_bg_jobs_source", "default"),
            "max_heavy_tabs": max_heavy,
            "max_heavy_tabs_source": cfg_state.get("max_heavy_tabs_source", "default"),
            "launch_pace_seconds": launch_pace,
            "launch_pace_seconds_source": cfg_state.get("launch_pace_seconds_source", "default"),
            "browser_slot_pool": slot_status,
            "hook_latency_ms": hook_ms,
            "hook_latency_under_15ms": hook_ok if hook_ms is not None else None,
        },
    }


def _check_browser_and_optional_channels(
    *, cdp_url: Optional[str] = None, bridge_root: Optional[Path] = None
) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    target_cdp = cdp_url or web_relay.DEFAULT_CDP_URL
    b_status = web_relay.browser_status(cdp_url=target_cdp)

    existing_chrome = b_status.get("existing_chrome") or {}
    harness_bin = b_status.get("browser_harness") or {}
    harness_status = b_status.get("browser_harness_status") or {}
    host_dtp = b_status.get("host_devtools_active_port") or {}
    ego = b_status.get("ego_browser") or {}

    pw_avail = bool(b_status.get("playwright_available"))
    cdp_reachable = bool(b_status.get("cdp_reachable"))
    auth_required = bool(b_status.get("authorization_required"))

    harness_installed = bool(harness_bin.get("executable") or harness_status.get("installed"))
    harness_daemon_alive = bool(harness_status.get("daemon_alive"))
    harness_chrome_running = bool(harness_status.get("chrome_running"))
    harness_ready = bool(
        harness_status.get("ready_for_relay")
        if "ready_for_relay" in harness_status
        else (
            harness_status.get("browser_ready")
            or (
                harness_daemon_alive
                and harness_chrome_running
                and not harness_status.get("permission_blocked")
            )
        )
    )
    harness_needs_connect = bool(harness_status.get("needs_connect")) and not harness_ready
    dtp_exists = bool(host_dtp.get("exists"))
    chrome_state = str(existing_chrome.get("state") or "none")

    ego_exec = bool(ego.get("executable"))
    local_llm_ok = _probe_tcp_loopback(11435, timeout=0.2)
    rclone_bin = _probe_rclone()

    ap_cfg = autopilot.load_autopilot_config()
    acct_urls: List[str] = []
    try:
        import pool_router  # noqa: E402

        acct_pairs = pool_router.resolve_account_urls(ap_cfg)
        acct_urls = [u for _idx, u in acct_pairs]
    except Exception:
        acct_urls = list(ap_cfg.get("gemini_account_urls") or [])
        for idx in ap_cfg.get("gemini_account_indices") or []:
            u = f"https://gemini.google.com/u/{idx}/app"
            if u not in acct_urls:
                acct_urls.append(u)
        if not acct_urls:
            acct_urls = ["https://gemini.google.com/app"]

    api_enabled = bool(ap_cfg.get("api_pool_enabled", False))
    api_key_env = str(ap_cfg.get("api_pool_key_env") or "AGY_GEMINI_API_KEY").strip() or "AGY_GEMINI_API_KEY"
    api_key_present = bool(os.environ.get(api_key_env, "").strip())
    api_state = "ready" if (api_enabled and api_key_present) else ("missing_key" if api_enabled else "off")
    multi_pool_summary: Dict[str, Any] = {
        "local_llm_11435": local_llm_ok,
        "local_llm_auto": bool(ap_cfg.get("local_llm_auto", True)),
        "local_llm_model": str(ap_cfg.get("local_llm_model") or ""),
        "web_accounts_count": len(acct_urls),
        "web_account_urls": acct_urls,
        "api_pool_enabled": api_enabled,
        "api_pool_state": api_state,
        "api_pool_key_env": api_key_env,
        "api_pool_model": str(ap_cfg.get("api_pool_model") or "gemini-2.5-pro"),
    }

    slot_status = autopilot.get_browser_slot_pool_status(bridge_root=bridge_root)
    fallback_tabs = int(slot_status.get("max_slots") or autopilot.DEFAULT_MAX_PARALLEL_TABS)
    busy_tabs, max_tabs, heavy_busy, max_heavy = _extract_slot_pool_counts(
        slot_status,
        max_tabs=fallback_tabs,
    )

    parts = [
        f"browser-harness={'ready' if harness_ready else ('installed' if harness_installed else 'absent')}",
        f"parallel_tabs={max_tabs} (busy={busy_tabs}/{max_tabs}, heavy={heavy_busy}/{max_heavy})",
        f"DevToolsActivePort={'present' if dtp_exists else 'absent'} ({chrome_state})",
        f"cdp={'reachable' if cdp_reachable else 'unreachable'}",
        f"playwright={'ok' if pw_avail else 'absent'}",
    ]

    if auth_required or harness_needs_connect:
        br_status = "WARN"
        if harness_installed or harness_daemon_alive:
            br_rem = "agy-bridge browser connect --wait-allow 60"
        else:
            br_rem = (
                "Click Allow in Chrome when connecting, or run `agy-bridge browser start` "
                "(isolated :9222 profile without repeated Allow prompts)"
            )
    elif harness_ready or cdp_reachable:
        br_status = "PASS"
        br_rem = None
    elif not harness_installed and not pw_avail:
        br_status = "WARN"
        br_rem = (
            "Install Playwright (`pip install playwright`) or browser-harness, then enable "
            "chrome://inspect/#remote-debugging (reuse existing Chrome) or run `agy-bridge browser start` "
            "(isolated :9222 profile)."
        )
    else:
        br_status = "WARN"
        br_rem = (
            "To reuse existing Chrome 147+, enable chrome://inspect/#remote-debugging; "
            "or launch an isolated profile with `agy-bridge browser start`."
        )

    browser_check = {
        "id": "browser_channels",
        "label": "Browser Channels",
        "status": br_status,
        "detail": "; ".join(parts),
        "remediation": br_rem,
        "data": {
            "cdp_url": target_cdp,
            "cdp_reachable": cdp_reachable,
            "authorization_required": auth_required,
            "existing_chrome": existing_chrome,
            "host_devtools_active_port": host_dtp,
            "browser_harness": harness_bin,
            "browser_harness_status": harness_status,
            "browser_harness_ready": harness_ready,
            "playwright_available": pw_avail,
            "browser_slot_pool": slot_status,
            "recommended_action": b_status.get("recommended_action"),
        },
    }

    opt_parts = [
        f"ego-browser={'ok' if ego_exec else 'absent'}",
        f"local:11435={'up' if local_llm_ok else 'off'}",
        f"web_accounts={len(acct_urls)}",
        f"http_api={api_state}",
        f"rclone={'ok' if rclone_bin else 'absent'}",
    ]
    optional_check = {
        "id": "optional_channels",
        "label": "Optional Channels",
        "status": "PASS" if (ego_exec or local_llm_ok or rclone_bin or (api_enabled and api_key_present)) else "SKIP",
        "detail": ", ".join(opt_parts) + " (all optional for existing-Chrome Web Gemini)",
        "remediation": None,
        "data": {
            "ego_browser_executable": ego_exec,
            "local_llm_11435": local_llm_ok,
            "rclone_available": bool(rclone_bin),
            "rclone_path": rclone_bin,
            "multi_pool": multi_pool_summary,
        },
    }

    return browser_check, optional_check, b_status


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Prevent automatic redirect following so doctor can inspect Location directly."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        return None


def _resolve_urllib_proxies() -> Tuple[Dict[str, str], Dict[str, str], Optional[str]]:
    """Build urllib ProxyHandler mapping and redacted proxy diagnostics."""
    env_summary: Dict[str, str] = {}
    for var in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        val = os.environ.get(var, "").strip()
        if val:
            env_summary[var] = redact_proxy_credentials(val)

    proxies = dict(urllib.request.getproxies())
    try:
        import network_profile  # type: ignore[import-not-found]

        if hasattr(network_profile, "resolve_proxy_routing"):
            routed = network_profile.resolve_proxy_routing(env=os.environ, route="gemini")
            if isinstance(routed, dict):
                for key in ("http", "https", "all"):
                    rval = str(routed.get(key) or "").strip()
                    if rval and key not in proxies:
                        proxies[key] = rval
    except ImportError:
        pass
    all_proxy = str(proxies.get("all") or "").strip()
    if "https" not in proxies and all_proxy.lower().startswith(("http://", "https://")):
        proxies["https"] = all_proxy
    if "http" not in proxies and all_proxy.lower().startswith(("http://", "https://")):
        proxies["http"] = all_proxy

    socks_note: Optional[str] = None
    https_proxy = str(proxies.get("https") or all_proxy).strip()
    if https_proxy.lower().startswith("socks"):
        socks_note = f"SOCKS proxy configured ({redact_proxy_credentials(https_proxy)})"
        if str(proxies.get("https", "")).lower().startswith("socks"):
            # urllib stdlib ProxyHandler raises unknown url type on socks*; keep http fallback if available
            proxies.pop("https", None)

    return proxies, env_summary, socks_note


def _check_gemini_network(*, offline: bool = False, timeout: float = 5.0) -> Dict[str, Any]:
    proxies, proxy_env, socks_note = _resolve_urllib_proxies()
    if offline:
        proxy_note = f"; proxies={proxy_env}" if proxy_env else ""
        return {
            "id": "gemini_network",
            "label": "Gemini Reachability",
            "status": "SKIP",
            "detail": f"Skipped (--offline){proxy_note}",
            "remediation": None,
            "data": {
                "offline": True,
                "url": _GEMINI_PROBE_URL,
                "http_status": None,
                "captcha_detected": False,
                "rate_limited": False,
                "proxies": proxy_env,
            },
        }

    req = urllib.request.Request(
        _GEMINI_PROBE_URL,
        headers={"User-Agent": f"agy-gemini-bridge-doctor/{DX_OPS_VERSION}"},
        method="GET",
    )
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler(proxies),
        _NoRedirectHandler(),
    )

    http_status: Optional[int] = None
    location: Optional[str] = None
    captcha_detected = False
    rate_limited = False

    try:
        with opener.open(req, timeout=max(0.5, float(timeout))) as resp:
            http_status = int(getattr(resp, "status", None) or resp.getcode() or 200)
        return {
            "id": "gemini_network",
            "label": "Gemini Reachability",
            "status": "PASS",
            "detail": f"GET {_GEMINI_PROBE_URL} -> HTTP {http_status}",
            "remediation": None,
            "data": {
                "offline": False,
                "url": _GEMINI_PROBE_URL,
                "http_status": http_status,
                "location": None,
                "captcha_detected": False,
                "rate_limited": False,
                "proxies": proxy_env,
            },
        }
    except urllib.error.HTTPError as exc:
        http_status = int(exc.code)
        raw_loc = exc.headers.get("Location") if exc.headers else None
        location = redact_proxy_credentials(raw_loc) if raw_loc else None
        loc_lower = (raw_loc or "").lower()

        if http_status in (301, 302, 303, 307, 308):
            if any(hint in loc_lower for hint in _CAPTCHA_HINTS):
                captcha_detected = True
                status = "FAIL"
                detail = f"HTTP {http_status} -> Google CAPTCHA wall ({location})"
                rem = (
                    "Google flagged this egress IP (/sorry/index). Switch proxy/VPN egress node "
                    "or sign in manually in your regular Chrome; NEVER attempt to bypass CAPTCHAs."
                )
            elif "accounts.google.com" in loc_lower or "gemini.google.com" in loc_lower:
                status = "PASS"
                detail = f"HTTP {http_status} -> {location} (reachable, no CAPTCHA wall)"
                rem = None
            else:
                status = "WARN"
                detail = f"HTTP {http_status} -> unexpected redirect ({location or 'no Location'})"
                rem = "Check proxy routing to https://gemini.google.com/app."
        elif http_status == 429:
            rate_limited = True
            status = "FAIL"
            detail = "HTTP 429 Too Many Requests from gemini.google.com"
            rem = (
                "Google rate-limited this egress IP (HTTP 429). Switch proxy/VPN egress node "
                "or wait before retrying; NEVER attempt to bypass anti-bot checks."
            )
        else:
            status = "FAIL"
            detail = redact_proxy_credentials(f"HTTP {http_status}: {exc.reason}")
            rem = "Verify network/proxy access to https://gemini.google.com/app."

        return {
            "id": "gemini_network",
            "label": "Gemini Reachability",
            "status": status,
            "detail": detail,
            "remediation": rem,
            "data": {
                "offline": False,
                "url": _GEMINI_PROBE_URL,
                "http_status": http_status,
                "location": location,
                "captcha_detected": captcha_detected,
                "rate_limited": rate_limited,
                "proxies": proxy_env,
            },
        }
    except Exception as exc:
        err_msg = redact_proxy_credentials(f"{type(exc).__name__}: {exc}")
        extra = f" ({socks_note})" if socks_note else ""
        return {
            "id": "gemini_network",
            "label": "Gemini Reachability",
            "status": "FAIL",
            "detail": f"Network probe failed{extra}: {err_msg}",
            "remediation": "Check HTTPS_PROXY / HTTP_PROXY / ALL_PROXY or internet connectivity to gemini.google.com.",
            "data": {
                "offline": False,
                "url": _GEMINI_PROBE_URL,
                "http_status": None,
                "location": None,
                "captcha_detected": False,
                "rate_limited": False,
                "proxies": proxy_env,
                "error": err_msg,
            },
        }


def _build_next_steps(
    checks: Sequence[Dict[str, Any]],
    *,
    smoke_cmd: str,
) -> List[str]:
    steps: List[str] = []
    seen = set()
    for chk in checks:
        rem = chk.get("remediation")
        if rem and rem not in seen and chk.get("status") in ("FAIL", "WARN"):
            seen.add(rem)
            steps.append(str(rem))
    if smoke_cmd and smoke_cmd not in seen:
        steps.append(smoke_cmd)
    return steps


def _default_smoke_command(browser_policy: str) -> str:
    return 'agy-bridge run "Reply with exactly: BRIDGE_OK"'


def format_doctor_human_summary(report: Dict[str, Any]) -> str:
    """Render an ASCII `[PASS]/[WARN]/[FAIL]/[SKIP]` checklist + copy-paste Next Steps."""
    lines = [
        f"agy-bridge doctor (v{report.get('version', DX_OPS_VERSION)})",
        f"Platform: {report.get('platform', sys.platform)} | Workspace: {report.get('workspace', '')}",
        "-" * 64,
    ]
    for chk in report.get("checks", []):
        st = str(chk.get("status", "SKIP")).ljust(4)
        label = str(chk.get("label", chk.get("id", ""))).ljust(20)
        detail = redact_proxy_credentials(str(chk.get("detail", "")))
        lines.append(f"[{st}] {label} {detail}")
    lines.append("-" * 64)
    counts = report.get("counts", {})
    lines.append(
        f"Overall: {report.get('overall_status', 'UNKNOWN')} "
        f"(pass={counts.get('PASS', 0)}, warn={counts.get('WARN', 0)}, "
        f"fail={counts.get('FAIL', 0)}, skip={counts.get('SKIP', 0)})"
    )
    next_steps = report.get("next_steps") or []
    if next_steps:
        lines.append("")
        lines.append("Next Steps:")
        for idx, step in enumerate(next_steps, start=1):
            lines.append(f"  {idx}. {redact_proxy_credentials(str(step))}")
    return "\n".join(lines) + "\n"


def format_setup_human_summary(report: Dict[str, Any]) -> str:
    """Render concise setup summary + embedded doctor report."""
    lines = [
        f"agy-bridge setup ({report.get('status', 'OK')}, v{report.get('version', DX_OPS_VERSION)})",
        f"  mode           : {report.get('mode')}",
        f"  browser_policy : {report.get('browser_policy')} ({report.get('browser_policy_reason')})",
        f"  sensitivity    : {report.get('trigger_sensitivity', DEFAULT_TRIGGER_SENSITIVITY)}",
        f"  auto_warm      : {report.get('auto_warm_daemon')}",
        f"  bridge_root    : {report.get('bridge_root')}",
        f"  guard_config   : {report.get('guard_config_path')}",
        f"  first_smoke    : {report.get('next_smoke_command')}",
    ]
    if report.get("dry_run"):
        guard_install = report.get("guard_install") or {}
        links = guard_install.get("links") or []
        if links:
            lines.append("  dry_run_links  :")
            for item in links:
                lines.append(
                    f"    - [{item.get('action')}] {item.get('target')} -> {item.get('source')}"
                )
        if report.get("force_hint"):
            lines.append(f"  force_hint     : {report.get('force_hint')}")
    lines.append("")
    doctor_rep = report.get("doctor") or {}
    if doctor_rep:
        lines.append(format_doctor_human_summary(doctor_rep).rstrip("\n"))
    return "\n".join(lines) + "\n"


def _check_stale_mcp_processes(
    repo_root: Path,
    *,
    proc_root: Optional[Path] = None,
    active_epoch_file: Optional[Path] = None,
) -> Dict[str, Any]:
    """Read-only scan of /proc for stale mcp_server.py processes (recognizing hot-reload mcp_shim.py)."""
    p_root = Path(proc_root) if proc_root is not None else Path("/proc")
    if proc_root is None and not sys.platform.startswith("linux"):
        return {
            "id": "stale_mcp",
            "label": "Stale MCP Processes",
            "status": "SKIP",
            "detail": f"procfs check skipped on {sys.platform}",
            "remediation": None,
            "data": {"stale_count": 0, "stale_pids": [], "running_count": 0, "shim_count": 0, "code_mtime": 0.0},
        }
    if not p_root.is_dir() or not (p_root / "stat").is_file():
        return {
            "id": "stale_mcp",
            "label": "Stale MCP Processes",
            "status": "SKIP",
            "detail": "procfs unavailable for stale MCP check",
            "remediation": None,
            "data": {"stale_count": 0, "stale_pids": [], "running_count": 0, "shim_count": 0, "code_mtime": 0.0},
        }

    btime: Optional[int] = None
    try:
        for line in (p_root / "stat").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("btime "):
                btime = int(line.split()[1])
                break
    except (OSError, ValueError, IndexError):
        btime = None

    if btime is None:
        return {
            "id": "stale_mcp",
            "label": "Stale MCP Processes",
            "status": "SKIP",
            "detail": "procfs btime unavailable",
            "remediation": None,
            "data": {"stale_count": 0, "stale_pids": [], "running_count": 0, "shim_count": 0, "code_mtime": 0.0},
        }

    try:
        clk_tck = float(os.sysconf("SC_CLK_TCK"))
        if clk_tck <= 0:
            clk_tck = 100.0
    except (AttributeError, ValueError, OSError):
        clk_tck = 100.0

    mtimes: List[float] = []
    for fname in ("bridge.py", "autopilot.py"):
        fpath = repo_root / fname
        try:
            if fpath.is_file():
                mtimes.append(float(fpath.stat().st_mtime))
        except OSError:
            pass
    code_mtime = max(mtimes) if mtimes else 0.0

    self_pid = os.getpid()
    running_count = 0
    shim_count = 0
    stale_pids: List[int] = []
    try:
        entries = list(os.scandir(p_root))
    except OSError:
        entries = []

    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == self_pid:
            continue
        pdir = Path(entry.path)
        try:
            raw_cmd = (pdir / "cmdline").read_bytes()
        except OSError:
            continue
        if not raw_cmd:
            continue
        args = [part.decode("utf-8", errors="ignore").strip() for part in raw_cmd.split(b"\x00") if part]
        if not args or any("pytest" in os.path.basename(a) for a in args):
            continue
        is_shim = any(
            a == "mcp_shim.py" or a.endswith("/mcp_shim.py") or a.endswith("\\mcp_shim.py")
            for a in args
        )
        if is_shim:
            shim_count += 1
            running_count += 1
            continue
        is_mcp = any(
            a == "mcp_server.py" or a.endswith("/mcp_server.py") or a.endswith("\\mcp_server.py")
            for a in args
        )
        if not is_mcp:
            continue
        running_count += 1
        try:
            raw_stat = (pdir / "stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rp = raw_stat.rfind(")")
        if rp < 0:
            continue
        rest = raw_stat[rp + 1 :].split()
        if len(rest) <= 19:
            continue
        try:
            starttime_ticks = int(rest[19])
        except ValueError:
            continue
        proc_start_ts = float(btime) + (float(starttime_ticks) / clk_tck)
        if code_mtime > 0.0 and proc_start_ts < code_mtime:
            stale_pids.append(pid)

    active_epoch_healthy = False
    active_epoch_id: Optional[str] = None
    try:
        import mcp_worker  # noqa: E402
        import upgrade_ops  # noqa: E402

        ep_path = (
            Path(active_epoch_file)
            if active_epoch_file is not None
            else upgrade_ops.resolve_xdg_paths()["active_epoch_path"]
        )
        ep_data = mcp_worker.read_active_epoch(ep_path)
        if isinstance(ep_data, dict):
            active_epoch_id = str(ep_data.get("epoch_id") or "") or None
            sock_str = str(ep_data.get("sock_path") or "").strip()
            if sock_str and mcp_worker.ping_worker_sock(Path(sock_str), timeout=0.25):
                active_epoch_healthy = True
    except (ImportError, OSError, ValueError):
        active_epoch_healthy = False

    stale_pids.sort()
    if stale_pids:
        pid_preview = ", ".join(str(p) for p in stale_pids[:5])
        return {
            "id": "stale_mcp",
            "label": "Stale MCP Processes",
            "status": "WARN",
            "detail": (
                f"{len(stale_pids)} stale mcp_server.py session(s) running older code "
                f"(pids: {pid_preview})"
            ),
            "remediation": (
                "Restart AGY / MCP host sessions so running mcp_server.py processes "
                "reload updated bridge.py and autopilot.py."
            ),
            "data": {
                "stale_count": len(stale_pids),
                "stale_pids": stale_pids,
                "running_count": running_count,
                "shim_count": shim_count,
                "active_epoch_healthy": active_epoch_healthy,
                "active_epoch_id": active_epoch_id,
                "code_mtime": code_mtime,
            },
        }
    if shim_count > 0:
        epoch_note = (
            f"active_epoch={active_epoch_id}"
            if active_epoch_healthy
            else ("worker=lazy_init" if active_epoch_id is None else f"epoch={active_epoch_id}")
        )
        detail = f"no stale MCP processes (hot-reload mcp_shim={shim_count}, {epoch_note})"
    else:
        detail = f"no stale mcp_server.py processes (running={running_count})"
    return {
        "id": "stale_mcp",
        "label": "Stale MCP Processes",
        "status": "PASS",
        "detail": detail,
        "remediation": None,
        "data": {
            "stale_count": 0,
            "stale_pids": [],
            "running_count": running_count,
            "shim_count": shim_count,
            "active_epoch_healthy": active_epoch_healthy,
            "active_epoch_id": active_epoch_id,
            "code_mtime": code_mtime,
        },
    }


def run_doctor(
    *,
    offline: bool = False,
    workspace: Optional[str] = None,
    timeout: float = 5.0,
    cdp_url: Optional[str] = None,
    cli_root: Optional[str] = None,
    repo_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Run strictly read-only environment, plugin, browser-channel, and network diagnostics."""
    root = _resolve_repo_root(repo_root)
    ws = workspace or os.getcwd()
    paths = guard_ops.inspect_bridge_paths(cli_root=cli_root)

    chk_python = _check_python_version()
    chk_cli = _check_cli_path()
    chk_plugin, chk_skill, chk_agy = _check_plugin_and_skills(root, timeout=timeout)
    chk_stale_mcp = _check_stale_mcp_processes(root)
    b_root_path = Path(paths["resolved_root"])
    chk_guard = _check_guard_config(workspace=ws, repo_root=root, bridge_root=b_root_path)
    chk_browser, chk_opt, raw_browser_status = _check_browser_and_optional_channels(
        cdp_url=cdp_url,
        bridge_root=b_root_path,
    )
    chk_network = _check_gemini_network(offline=offline, timeout=timeout)

    checks = [
        chk_python,
        chk_cli,
        chk_plugin,
        chk_stale_mcp,
        chk_skill,
        chk_agy,
        chk_guard,
        chk_browser,
        chk_opt,
        chk_network,
    ]
    counts = {"PASS": 0, "WARN": 0, "FAIL": 0, "SKIP": 0}
    for chk in checks:
        st = str(chk.get("status", "SKIP"))
        counts[st] = counts.get(st, 0) + 1

    if counts["FAIL"] > 0:
        overall = "FAIL"
    elif counts["WARN"] > 0:
        overall = "WARN"
    else:
        overall = "PASS"

    policy = chk_guard["data"]["browser_policy"]
    smoke_cmd = _default_smoke_command(policy)
    next_steps = _build_next_steps(checks, smoke_cmd=smoke_cmd)

    report: Dict[str, Any] = {
        "status": "OK" if counts["FAIL"] == 0 else "ERROR",
        "overall_status": overall,
        "ok": counts["FAIL"] == 0,
        "command": "doctor",
        "version": DX_OPS_VERSION,
        "platform": sys.platform,
        "workspace": ws,
        "offline": bool(offline),
        "bridge_root": paths["resolved_root"],
        "telemetry_dir": paths["telemetry_dir"],
        "counts": counts,
        "checks": checks,
        "checks_by_id": {chk["id"]: chk for chk in checks},
        "browser_status": raw_browser_status,
        "multi_pool": (chk_opt.get("data") or {}).get("multi_pool", {}),
        "next_smoke_command": smoke_cmd,
        "next_steps": next_steps,
    }
    return report


def _detect_existing_chrome_or_harness(
    *, cdp_url: Optional[str] = None
) -> Tuple[bool, str]:
    """Read-only probe to decide `existing-only` vs `existing-first` for `auto` policy."""
    b_status = web_relay.browser_status(cdp_url=cdp_url or web_relay.DEFAULT_CDP_URL)
    existing_chrome = b_status.get("existing_chrome") or {}
    harness_status = b_status.get("browser_harness_status") or {}
    harness_bin = b_status.get("browser_harness") or {}
    host_dtp = b_status.get("host_devtools_active_port") or {}

    reasons: List[str] = []
    if b_status.get("cdp_reachable") or existing_chrome.get("reachable"):
        reasons.append("cdp_reachable")
    if existing_chrome.get("state") in ("http_ok", "ws_available", "permission_blocked"):
        reasons.append(f"existing_chrome:{existing_chrome.get('state')}")
    if host_dtp.get("exists"):
        reasons.append("DevToolsActivePort")
    if harness_status.get("daemon_alive") or harness_status.get("usable"):
        reasons.append("browser-harness:active")
    elif harness_bin.get("executable") or harness_status.get("installed"):
        reasons.append("browser-harness:installed")

    if reasons:
        return True, ", ".join(reasons)
    return False, "no existing Chrome or browser-harness detected"


def _ensure_local_bridge_work(
    bridge_root: Path, *, with_drive: bool = False, dry_run: bool = False
) -> Dict[str, Any]:
    """Idempotently initialize local 7-folder bus without requiring rclone unless with_drive=True."""
    if dry_run:
        return {
            "bridge_root": str(bridge_root),
            "action": "dry_run",
            "synced": False,
        }

    import bridge  # noqa: E402

    if with_drive:
        res = bridge.cmd_init(
            argparse.Namespace(
                bridge_root=str(bridge_root),
                remote=None,
                no_sync=False,
                force=False,
            )
        )
        return res

    # Offline/local-only bus initialization: never invokes rclone.
    return bridge.cmd_init(
        argparse.Namespace(
            bridge_root=str(bridge_root),
            remote=None,
            no_sync=True,
            force=False,
        )
    )


def _patch_guard_json_fields(
    *,
    mode: str,
    browser_policy: str,
    auto_warm_daemon: bool,
    trigger_sensitivity: str = DEFAULT_TRIGGER_SENSITIVITY,
    force: bool,
) -> Path:
    cfg_path = guard_ops.guard_config_path()
    existing: Dict[str, Any] = {}
    if os.path.lexists(cfg_path):
        try:
            parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise DxOpsError(
                f"Refusing to overwrite corrupted guard config at {cfg_path}: {type(exc).__name__}: {exc}"
            ) from exc
        if not isinstance(parsed, dict):
            raise DxOpsError(
                f"Refusing to overwrite non-object guard config at {cfg_path}: got {type(parsed).__name__}"
            )
        existing = dict(parsed)

    if force or "mode" not in existing:
        existing["mode"] = mode
    existing["browser_policy"] = browser_policy
    existing["auto_warm_daemon"] = bool(auto_warm_daemon)
    existing["trigger_sensitivity"] = normalize_trigger_sensitivity(trigger_sensitivity)
    if browser_policy == "existing-only":
        existing["reuse_existing_only"] = True
    else:
        existing["reuse_existing_only"] = False

    if existing.get("mode") != "off":
        existing.setdefault("autopilot", True)
        existing.setdefault("everyday_auto", True)
        existing.setdefault("background_dispatch", True)

    import autopilot  # noqa: E402

    autopilot._atomic_write_json(cfg_path, existing)
    return cfg_path


def run_setup(
    *,
    mode: str = "advisory",
    browser_policy: str = "auto",
    trigger_sensitivity: str = DEFAULT_TRIGGER_SENSITIVITY,
    with_drive: bool = False,
    legacy_skill: bool = False,
    offline: bool = False,
    dry_run: bool = False,
    force: bool = False,
    workspace: Optional[str] = None,
    cli_root: Optional[str] = None,
    repo_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Idempotently set up CLI symlinks/plugin/skills/guard.json/local bus and run doctor."""
    mode_clean = str(mode or "advisory").strip().lower()
    if mode_clean not in guard_ops.VALID_MODES:
        raise DxOpsError(
            f"Invalid guard mode {mode!r}; expected one of: {', '.join(guard_ops.VALID_MODES)}."
        )
    sens_clean = normalize_trigger_sensitivity(trigger_sensitivity)

    requested_policy = normalize_browser_policy(browser_policy, allow_auto=True)
    if requested_policy == "auto":
        found_existing, detect_reason = _detect_existing_chrome_or_harness()
        resolved_policy = "existing-only" if found_existing else "existing-first"
        policy_reason = f"auto -> {resolved_policy} ({detect_reason})"
    else:
        resolved_policy = requested_policy
        policy_reason = "explicit"

    auto_warm_daemon = resolved_policy == "warm-pool" and mode_clean != "off"
    root = _resolve_repo_root(repo_root)
    paths = guard_ops.inspect_bridge_paths(cli_root=cli_root)
    bridge_root = Path(paths["resolved_root"])

    bus_result = _ensure_local_bridge_work(
        bridge_root, with_drive=with_drive, dry_run=dry_run
    )

    # Call guard_install with safe kwargs detection (compatible pre- and post-merge)
    # and enforce AGY_BRIDGE_AUTO_WARM=0 unless warm-pool was explicitly chosen.
    install_kwargs: Dict[str, Any] = {
        "mode": mode_clean,
        "legacy_skill": bool(legacy_skill),
        "force": bool(force),
        "dry_run": bool(dry_run),
        "workspace": workspace,
        "repo_root": root,
    }
    try:
        sig = inspect.signature(guard_ops.guard_install)
        if "warm_daemon" in sig.parameters:
            install_kwargs["warm_daemon"] = auto_warm_daemon
        if "browser_policy" in sig.parameters:
            install_kwargs["browser_policy"] = resolved_policy
        if "trigger_sensitivity" in sig.parameters:
            install_kwargs["trigger_sensitivity"] = sens_clean
    except (TypeError, ValueError):
        pass

    prev_warm = os.environ.get("AGY_BRIDGE_AUTO_WARM")
    prev_no_launch = os.environ.get("AGY_BRIDGE_NO_LAUNCH")
    prev_policy = os.environ.get("AGY_BRIDGE_BROWSER_POLICY")
    would_require_force = False
    force_hint: Optional[str] = None
    try:
        if not auto_warm_daemon:
            os.environ["AGY_BRIDGE_AUTO_WARM"] = "0"
        if resolved_policy == "existing-only":
            os.environ["AGY_BRIDGE_NO_LAUNCH"] = "1"
        os.environ["AGY_BRIDGE_BROWSER_POLICY"] = resolved_policy
        try:
            guard_res = guard_ops.guard_install(**install_kwargs)
        except guard_ops.GuardOpsError as exc:
            msg = str(exc)
            if dry_run and not force and ("already exists" in msg or "--force" in msg):
                would_require_force = True
                force_hint = (
                    "Existing non-repo symlink/file detected; pass --force to back up and replace."
                )
                preview_kwargs = dict(install_kwargs)
                preview_kwargs["force"] = True
                guard_res = guard_ops.guard_install(**preview_kwargs)
            else:
                raise DxOpsError(msg) from exc
    finally:
        if prev_warm is None:
            os.environ.pop("AGY_BRIDGE_AUTO_WARM", None)
        else:
            os.environ["AGY_BRIDGE_AUTO_WARM"] = prev_warm
        if prev_no_launch is None:
            os.environ.pop("AGY_BRIDGE_NO_LAUNCH", None)
        else:
            os.environ["AGY_BRIDGE_NO_LAUNCH"] = prev_no_launch
        if prev_policy is None:
            os.environ.pop("AGY_BRIDGE_BROWSER_POLICY", None)
        else:
            os.environ["AGY_BRIDGE_BROWSER_POLICY"] = prev_policy

    cfg_path = guard_ops.guard_config_path()
    if not dry_run:
        cfg_path = _patch_guard_json_fields(
            mode=mode_clean,
            browser_policy=resolved_policy,
            auto_warm_daemon=auto_warm_daemon,
            trigger_sensitivity=sens_clean,
            force=force,
        )

    doctor_report = run_doctor(
        offline=offline,
        workspace=workspace,
        cli_root=str(bridge_root),
        repo_root=root,
    )
    smoke_cmd = _default_smoke_command(resolved_policy)

    return {
        "status": "OK" if (dry_run and would_require_force) else ("DRY_RUN" if dry_run else "OK"),
        "command": "setup",
        "version": DX_OPS_VERSION,
        "dry_run": bool(dry_run),
        "would_require_force": would_require_force,
        "force_hint": force_hint,
        "mode": mode_clean,
        "browser_policy": resolved_policy,
        "browser_policy_reason": policy_reason,
        "trigger_sensitivity": sens_clean,
        "auto_warm_daemon": auto_warm_daemon,
        "with_drive": bool(with_drive),
        "bridge_root": str(bridge_root),
        "guard_config_path": str(cfg_path),
        "bus": bus_result,
        "guard_install": guard_res,
        "doctor": doctor_report,
        "next_smoke_command": smoke_cmd,
    }


def register_dx_subparsers(
    subparsers: Any,
    parents: Optional[Sequence[argparse.ArgumentParser]] = None,
) -> None:
    """Register top-level `setup` and `doctor` subcommands on bridge.py parser."""
    common_parents = list(parents or [])

    p_setup = subparsers.add_parser(
        "setup",
        parents=common_parents,
        help="One-command zero-friction setup: links plugin/skills, configures browser_policy, initializes local bus, and runs doctor",
    )
    p_setup.add_argument(
        "--mode",
        choices=guard_ops.VALID_MODES,
        default="advisory",
        help="Guard mode (default: advisory)",
    )
    p_setup.add_argument(
        "--browser-policy",
        choices=SETUP_BROWSER_POLICIES,
        default="auto",
        help="Browser launch policy: auto | existing-only | existing-first | warm-pool (default: auto)",
    )
    p_setup.add_argument(
        "--trigger-sensitivity",
        choices=VALID_TRIGGER_SENSITIVITIES,
        default=DEFAULT_TRIGGER_SENSITIVITY,
        help="Prompt trigger sensitivity: conservative | balanced | proactive (default: balanced)",
    )
    p_setup.add_argument(
        "--with-drive",
        action="store_true",
        default=False,
        help="Also initialize/sync the optional rclone Google Drive bus",
    )
    p_setup.add_argument(
        "--legacy-skill",
        action="store_true",
        default=False,
        help="Also link legacy ~/.gemini/config/skills/agy-gemini-bridge",
    )
    p_setup.add_argument(
        "--offline",
        action="store_true",
        default=False,
        help="Skip live HTTPS probe during post-setup doctor check",
    )
    p_setup.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Preview setup actions without writing files or symlinks",
    )
    p_setup.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="Overwrite existing non-repo symlinks and update mode in existing guard.json",
    )
    p_setup.add_argument(
        "--workspace",
        default=None,
        help="Optional workspace path for doctor probe",
    )
    p_setup.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit structured JSON output instead of human-readable summary",
    )

    p_doctor = subparsers.add_parser(
        "doctor",
        parents=common_parents,
        help="Read-only diagnostics for Python, CLI, AGY plugin/skills, guard.json, browser channels, and Gemini reachability",
    )
    p_doctor.add_argument(
        "--offline",
        action="store_true",
        default=False,
        help="Skip live HTTPS probe to https://gemini.google.com/app",
    )
    p_doctor.add_argument(
        "--workspace",
        default=None,
        help="Optional workspace path to evaluate guard hooks against",
    )
    p_doctor.add_argument(
        "--timeout",
        type=float,
        default=5.0,
        help="Network/CLI probe timeout in seconds (default: 5.0)",
    )
    p_doctor.add_argument(
        "--cdp-url",
        default=None,
        help="Override CDP URL for browser channel status probe",
    )
    p_doctor.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit structured JSON output instead of human-readable checklist",
    )


def dispatch_dx_args(args: argparse.Namespace) -> Dict[str, Any]:
    """Dispatch `setup` / `doctor` args and attach `human_summary` unless `--json`."""
    subcmd = getattr(args, "subcommand", None)
    want_json = bool(getattr(args, "json", False))
    cli_root = getattr(args, "bridge_root", None)

    if subcmd == "setup":
        res = run_setup(
            mode=getattr(args, "mode", "advisory"),
            browser_policy=getattr(args, "browser_policy", "auto"),
            trigger_sensitivity=getattr(args, "trigger_sensitivity", DEFAULT_TRIGGER_SENSITIVITY),
            with_drive=bool(getattr(args, "with_drive", False)),
            legacy_skill=bool(getattr(args, "legacy_skill", False)),
            offline=bool(getattr(args, "offline", False)),
            dry_run=bool(getattr(args, "dry_run", False)),
            force=bool(getattr(args, "force", False)),
            workspace=getattr(args, "workspace", None),
            cli_root=cli_root,
        )
        if not want_json:
            res["human_summary"] = format_setup_human_summary(res)
        return res

    if subcmd == "doctor":
        res = run_doctor(
            offline=bool(getattr(args, "offline", False)),
            workspace=getattr(args, "workspace", None),
            timeout=float(getattr(args, "timeout", 5.0)),
            cdp_url=getattr(args, "cdp_url", None),
            cli_root=cli_root,
        )
        if not want_json:
            res["human_summary"] = format_doctor_human_summary(res)
        return res

    raise DxOpsError(f"Unknown dx subcommand: {subcmd!r}")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="dx_ops.py", description="agy-gemini-bridge DX setup & doctor")
    parser.add_argument("--bridge-root", default=None)
    sub = parser.add_subparsers(dest="subcommand", required=True)
    register_dx_subparsers(sub, parents=[])
    args = parser.parse_args(argv)
    try:
        res = dispatch_dx_args(args)
        if not getattr(args, "json", False) and "human_summary" in res:
            sys.stdout.write(res["human_summary"])
        else:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    except DxOpsError as exc:
        print(json.dumps({"status": "ERROR", "error": str(exc)}, indent=2, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
