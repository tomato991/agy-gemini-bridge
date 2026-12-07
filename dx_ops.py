#!/usr/bin/env python3
"""Zero-dependency setup and read-only diagnostics (`setup` & `doctor`) for agy-gemini-bridge."""
from __future__ import annotations

import argparse, hashlib, importlib.util, inspect, json, os, re, shutil, subprocess, sys, time, urllib.error, urllib.request
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

import autopilot, guard_ops, web_relay  # noqa: E402
from _bridge_util import _home_dir, _parse_proc_stat_entry, _probe_tcp_loopback  # noqa: E402

DX_OPS_VERSION = "3.2.0"
VALID_BROWSER_POLICIES = ("existing-only", "existing-first", "warm-pool")
SETUP_BROWSER_POLICIES = ("auto",) + VALID_BROWSER_POLICIES
VALID_TRIGGER_SENSITIVITIES = ("conservative", "balanced", "proactive")
DEFAULT_TRIGGER_SENSITIVITY = "balanced"
_BROWSER_POLICY_ALIASES: Dict[str, str] = {
    "existing-only": "existing-only", "existing_only": "existing-only", "reuse-existing": "existing-only",
    "reuse_existing": "existing-only", "no-launch": "existing-only", "no_launch": "existing-only",
    "existing-first": "existing-first", "existing_first": "existing-first", "auto": "existing-first",
    "warm-pool": "warm-pool", "warm_pool": "warm-pool",
}
_GEMINI_PROBE_URL = "https://gemini.google.com/app"
_PROXY_CRED_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)([^\s/@]+)@")
_CAPTCHA_HINTS = ("/sorry/", "sorry/index", "recaptcha")


class DxOpsError(Exception):
    """Controlled error raised by dx_ops setup/doctor workflows."""


def _resolve_repo_root(repo_root: Optional[Path] = None) -> Path:
    return Path(repo_root).expanduser().resolve() if repo_root is not None else Path(__file__).resolve().parent


def _chk(cid: str, label: str, status: str, detail: str, remediation: Optional[str] = None, **data: Any) -> Dict[str, Any]:
    return {"id": cid, "label": label, "status": status, "detail": detail, "remediation": remediation, "data": data}


def _safe_int(val: Any, default: int) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def redact_proxy_credentials(text: str) -> str:
    """Mask any `user:pass@` or `token@` userinfo in URLs and error strings."""
    if not text:
        return text
    return _PROXY_CRED_RE.sub(lambda m: f"{m.group(1)}{'***:***' if ':' in m.group(2) else '***'}@", str(text))


def normalize_browser_policy(raw: Optional[str], *, allow_auto: bool = False) -> str:
    """Normalize browser_policy string or raise DxOpsError on unknown values."""
    cleaned = str(raw or "").strip().lower()
    if not cleaned:
        return "auto" if allow_auto else "existing-first"
    if allow_auto and cleaned == "auto":
        return "auto"
    if cleaned in _BROWSER_POLICY_ALIASES:
        return _BROWSER_POLICY_ALIASES[cleaned]
    allowed = ", ".join(SETUP_BROWSER_POLICIES if allow_auto else VALID_BROWSER_POLICIES)
    raise DxOpsError(f"Invalid browser_policy {raw!r}; expected one of: {allowed}.")


def normalize_trigger_sensitivity(raw: Optional[str]) -> str:
    """Normalize trigger_sensitivity string or raise DxOpsError on unknown values."""
    cleaned = str(raw or "").strip().lower()
    if not cleaned:
        return DEFAULT_TRIGGER_SENSITIVITY
    if cleaned in VALID_TRIGGER_SENSITIVITIES:
        return cleaned
    raise DxOpsError(f"Invalid trigger_sensitivity {raw!r}; expected one of: {', '.join(VALID_TRIGGER_SENSITIVITIES)}.")


def _probe_rclone() -> Optional[str]:
    if (found := shutil.which("rclone")):
        return found
    fb = _home_dir() / ".local" / "bin" / "rclone"
    return str(fb) if fb.is_file() and os.access(fb, os.X_OK) else None


def _check_python_version() -> Dict[str, Any]:
    ver, ok = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}", sys.version_info >= (3, 8)
    rem = None if ok else "Install Python 3.8 or newer and ensure `python3` is on PATH."
    return _chk("python", "Python >= 3.8", "PASS" if ok else "FAIL", f"{ver} ({sys.executable})", rem, version=ver, ok=ok)


def _check_cli_path() -> Dict[str, Any]:
    local_bin = _home_dir() / ".local" / "bin"
    found = {c: shutil.which(c) for c in ("agy-bridge", "bridge-usage")}
    on_disk = {c: os.path.lexists(local_bin / c) and os.access(local_bin / c, os.X_OK) for c in found}
    missing = [c for c, p in found.items() if not p]
    if not missing:
        return _chk("cli_path", "CLI on PATH", "PASS", f"agy-bridge={found['agy-bridge']}, bridge-usage={found['bridge-usage']}", found=found, in_local_bin=on_disk)
    if all(on_disk.values()):
        return _chk("cli_path", "CLI on PATH", "WARN", f"Installed in {local_bin} but missing from PATH: {', '.join(missing)}", f'export PATH="{local_bin}:$PATH"', found=found, in_local_bin=on_disk)
    return _chk("cli_path", "CLI on PATH", "WARN", f"Not found on PATH: {', '.join(missing)}", "./install.sh", found=found, in_local_bin=on_disk)


def _verify_mcp_server_import(mcp_path: Path) -> Tuple[bool, Optional[str]]:
    if not mcp_path.is_file():
        return False, f"Missing {mcp_path}"
    try:
        compile(mcp_path.read_text(encoding="utf-8"), str(mcp_path), "exec")
    except (OSError, UnicodeDecodeError, SyntaxError) as exc:
        return False, f"Syntax/read error in mcp_server.py: {type(exc).__name__}: {exc}"
    mod_name, orig_path = "_agy_bridge_doctor_mcp_probe", list(sys.path)
    try:
        spec = importlib.util.spec_from_file_location(mod_name, str(mcp_path))
        if spec is None or spec.loader is None:
            return False, f"Cannot load module spec from {mcp_path}"
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        tools = getattr(mod, "TOOL_DEFINITIONS", None)
        return (True, None) if isinstance(tools, list) and tools else (False, "mcp_server.py loaded but TOOL_DEFINITIONS is empty")
    except Exception as exc:
        return False, f"Import error in mcp_server.py: {type(exc).__name__}: {exc}"
    finally:
        sys.modules.pop(mod_name, None)
        sys.path[:] = orig_path


def _file_sha256(path: Path) -> Optional[str]:
    try:
        h = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _check_plugin_and_skills(repo_root: Path, *, timeout: float = 3.0) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    home = _home_dir()
    pdir = home / guard_ops.PLUGIN_INSTALL_REL
    s_mod, s_leg = home / guard_ops.SKILL_INSTALL_MODERN_REL, home / guard_ops.SKILL_INSTALL_LEGACY_REL
    p_exists, p_broken = os.path.lexists(pdir) and pdir.exists(), pdir.is_symlink() and not pdir.exists()
    p_ver, p_ok, m_ok, h_ok, srv_ok, ver_mis, sym_ssot = None, False, False, False, False, False, False
    drifted, hashes, issues = [], {}, []

    if p_broken:
        issues.append("plugin symlink is broken")
    elif not p_exists:
        issues.append(f"plugin not mounted at {pdir}")
    else:
        repo_pdir = repo_root / "plugins" / "agy-gemini-bridge"
        try:
            sym_ssot = bool(pdir.is_symlink() and repo_pdir.exists() and os.path.realpath(str(pdir)) == os.path.realpath(str(repo_pdir)))
        except OSError:
            sym_ssot = False
        for fname, err_msg in (("plugin.json", "plugin.json invalid object"), ("mcp_config.json", "mcp_config.json missing mcpServers"), ("hooks.json", "hooks.json missing agy-gemini-bridge-guard")):
            try:
                obj = json.loads((pdir / fname).read_text(encoding="utf-8"))
                if fname == "plugin.json" and isinstance(obj, dict) and obj.get("name"):
                    p_ok, p_ver = True, str(obj.get("version") or "")
                    if p_ver != DX_OPS_VERSION:
                        ver_mis = True
                        issues.append(f"plugin version mismatch (mounted={p_ver or 'unknown'}, expected={DX_OPS_VERSION})")
                elif fname == "mcp_config.json" and isinstance(obj, dict) and isinstance(obj.get("mcpServers"), dict):
                    m_ok = True
                elif fname == "hooks.json" and isinstance(obj, dict) and "agy-gemini-bridge-guard" in obj:
                    h_ok = True
                else:
                    issues.append(err_msg)
            except Exception as exc:
                issues.append(f"{fname} error: {type(exc).__name__}")
        srv_ok, srv_err = _verify_mcp_server_import(pdir / "scripts" / "mcp_server.py")
        if not srv_ok and srv_err:
            issues.append(srv_err)
        if not sym_ssot:
            scripts = ["mcp_server.py", "agy_guard.py"]
            if (repo_pdir / "scripts" / "mcp_shim.py").is_file() and (pdir / "scripts" / "mcp_shim.py").is_file():
                scripts.append("mcp_shim.py")
            for sn in scripts:
                r_sha = _file_sha256(repo_pdir / "scripts" / sn) if (repo_pdir / "scripts" / sn).is_file() else None
                m_sha = _file_sha256(pdir / "scripts" / sn) if (pdir / "scripts" / sn).is_file() else None
                hashes[sn] = {"repo_sha256": r_sha, "mounted_sha256": m_sha}
                if r_sha and m_sha and r_sha != m_sha:
                    drifted.append(sn)
            if drifted:
                issues.append(f"plugin script sha256 drift ({', '.join(drifted)}); re-run ./install.sh --force")

    p_st = "FAIL" if (p_broken or (p_exists and not (p_ok and m_ok and h_ok and srv_ok))) else ("WARN" if (not p_exists or ver_mis or drifted) else "PASS")
    p_det = f"mounted (version={p_ver or 'unknown'}, plugin/mcp/hooks/mcp_server ok)" if p_st == "PASS" else "; ".join(issues)
    plugin_chk = _chk(
        "agy_plugin", "AGY Plugin & MCP", p_st, p_det, None if p_st == "PASS" else "./install.sh --force",
        plugin_dir=str(pdir), exists=p_exists, broken_symlink=p_broken, symlink_ssot=sym_ssot, version=p_ver,
        expected_version=DX_OPS_VERSION, version_mismatch=ver_mis, drifted_files=drifted, script_hashes=hashes,
        plugin_json_ok=p_ok, mcp_config_ok=m_ok, hooks_json_ok=h_ok, mcp_server_ok=srv_ok,
    )

    m_s_ok, l_s_ok = (s_mod / "SKILL.md").is_file(), (s_leg / "SKILL.md").is_file()
    if m_s_ok or l_s_ok:
        sk_st, sk_det, sk_rem = "PASS", ", ".join(str(p) for p, ok in ((s_mod, m_s_ok), (s_leg, l_s_ok)) if ok), None
    elif (s_mod.is_symlink() and not s_mod.exists()) or (s_leg.is_symlink() and not s_leg.exists()):
        sk_st, sk_det, sk_rem = "FAIL", "skill symlink is broken", "./install.sh --force"
    else:
        sk_st, sk_det, sk_rem = "WARN", f"skill not linked at {s_mod} or {s_leg}", "agy-bridge setup"
    skill_chk = _chk("agy_skill", "AGY Skill", sk_st, sk_det, sk_rem, modern_path=str(s_mod), modern_ok=m_s_ok, legacy_path=str(s_leg), legacy_ok=l_s_ok)

    if not (agy_bin := shutil.which("agy")):
        agy_chk = _chk("agy_cli", "AGY CLI", "SKIP", "`agy` not found on PATH (standalone `agy-bridge` CLI works without `agy`)", installed=False, path=None, version=None)
    else:
        try:
            proc = subprocess.run([agy_bin, "--version"], capture_output=True, text=True, timeout=max(0.5, min(float(timeout), 3.0)), check=False)
            out = (proc.stdout or proc.stderr or "").strip().splitlines()
            agy_ver, agy_st = (out[0].strip() if out else f"exit={proc.returncode}"), ("PASS" if proc.returncode == 0 else "WARN")
        except Exception as exc:
            agy_ver, agy_st = f"probe failed: {type(exc).__name__}", "WARN"
        agy_chk = _chk("agy_cli", "AGY CLI", agy_st, f"{agy_ver} ({agy_bin})", None if agy_st == "PASS" else "Verify `agy --version` works.", installed=True, path=agy_bin, version=agy_ver)
    return plugin_chk, skill_chk, agy_chk


def _resolve_effective_guard_policy(cfg_state: Dict[str, Any]) -> Dict[str, Any]:
    cfg = cfg_state.get("guard_config_data") if isinstance(cfg_state.get("guard_config_data"), dict) else {}
    raw_pol, pol_src, pol_ok, pol_err, eff_pol = cfg.get("browser_policy"), "default", True, None, "existing-first"
    if raw_pol is not None:
        pol_src = "guard.json"
        try:
            eff_pol = normalize_browser_policy(str(raw_pol), allow_auto=False)
        except DxOpsError as exc:
            pol_ok, pol_err = False, str(exc)
    if os.environ.get("AGY_BRIDGE_NO_LAUNCH", "").strip().lower() in ("1", "true", "yes", "on"):
        eff_pol, pol_src = "existing-only", "env:AGY_BRIDGE_NO_LAUNCH"
    elif (ep := os.environ.get("AGY_BRIDGE_BROWSER_POLICY", "").strip()):
        try:
            eff_pol, pol_src = normalize_browser_policy(ep, allow_auto=False), "env:AGY_BRIDGE_BROWSER_POLICY"
        except DxOpsError as exc:
            pol_ok, pol_err = False, str(exc)

    raw_warm = cfg.get("auto_warm_daemon")
    auto_warm = (eff_pol == "warm-pool") if raw_warm is None else bool(raw_warm)
    ew = os.environ.get("AGY_BRIDGE_AUTO_WARM", "").strip().lower()
    if ew in ("0", "false", "no", "off"):
        auto_warm = False
    elif ew in ("1", "true", "yes", "on") and eff_pol != "existing-only":
        auto_warm = True
    if eff_pol == "existing-only":
        auto_warm = False

    raw_sens, sens_src, sens_ok, sens_err, eff_sens = cfg.get("trigger_sensitivity"), "default", True, None, DEFAULT_TRIGGER_SENSITIVITY
    if raw_sens is not None:
        sens_src = "guard.json"
        try:
            eff_sens = normalize_trigger_sensitivity(str(raw_sens))
        except DxOpsError as exc:
            sens_ok, sens_err = False, str(exc)
    if (es := os.environ.get("AGY_BRIDGE_TRIGGER_SENSITIVITY", "").strip()):
        try:
            eff_sens, sens_src, sens_ok, sens_err = normalize_trigger_sensitivity(es), "env:AGY_BRIDGE_TRIGGER_SENSITIVITY", True, None
        except DxOpsError as exc:
            sens_ok, sens_err = False, str(exc)

    return {
        "browser_policy": eff_pol, "policy_source": pol_src, "policy_valid": pol_ok, "policy_error": pol_err,
        "auto_warm_daemon": auto_warm, "trigger_sensitivity": eff_sens, "sensitivity_source": sens_src,
        "sensitivity_valid": sens_ok, "sensitivity_error": sens_err,
    }


def _extract_slot_pool_counts(slot_status: Mapping[str, Any], *, max_tabs: int, default_max_heavy: Optional[int] = None) -> Tuple[int, int, int, int]:
    """Extract (busy_tabs, max_tabs, heavy_busy, max_heavy) safely from slot pool status."""
    eff_tabs = _safe_int(slot_status.get("max_slots") or max_tabs, max_tabs)
    legacy = bool(slot_status.get("legacy_lock_held"))
    busy = eff_tabs if legacy else _safe_int(slot_status.get("busy_slots") or 0, 0)
    fb_heavy = int(default_max_heavy) if default_max_heavy is not None else autopilot.resolve_max_heavy_tabs(max_slots=eff_tabs)
    raw_mh = slot_status.get("max_heavy_slots")
    eff_mh = _safe_int(raw_mh, fb_heavy) if raw_mh is not None else fb_heavy
    heavy_busy = eff_mh if legacy else _safe_int(slot_status.get("heavy_busy_slots") or 0, 0)
    return busy, eff_tabs, heavy_busy, eff_mh


def _check_guard_config(*, workspace: Optional[str], repo_root: Path, bridge_root: Optional[Path] = None) -> Dict[str, Any]:
    cfg = guard_ops._read_guard_config_state()
    pol = _resolve_effective_guard_policy(cfg)
    max_tabs = int(cfg.get("max_parallel_tabs") or autopilot.DEFAULT_MAX_PARALLEL_TABS)
    max_bg = int(cfg.get("max_concurrent_bg_jobs") or autopilot.DEFAULT_MAX_CONCURRENT_BG_JOBS)
    max_heavy = int(cfg.get("max_heavy_tabs") or autopilot.resolve_max_heavy_tabs(max_slots=max_tabs))
    pace = float(cfg.get("launch_pace_seconds") if cfg.get("launch_pace_seconds") is not None else autopilot.DEFAULT_LAUNCH_PACE_SECONDS)
    skw: Dict[str, Any] = {"bridge_root": bridge_root, "max_slots": max_tabs}
    try:
        sp = inspect.signature(autopilot.get_browser_slot_pool_status).parameters
        if "max_heavy_slots" in sp or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sp.values()):
            skw["max_heavy_slots"] = max_heavy
    except (TypeError, ValueError):
        pass
    slots = autopilot.get_browser_slot_pool_status(**skw)
    busy, eff_tabs, h_busy, eff_mh = _extract_slot_pool_counts(slots, max_tabs=max_tabs, default_max_heavy=max_heavy)
    conc = f"parallel_tabs={eff_tabs} (busy={busy}/{eff_tabs}, heavy={h_busy}/{eff_mh}), max_bg_jobs={max_bg}, launch_pace={pace}s"

    hook_ms, hook_ok, trig_ready = None, False, False
    try:
        mod = guard_ops._load_guard_module(repo_root)
        ckw: Dict[str, Any] = {}
        try:
            if "sensitivity" in inspect.signature(mod.classify_prompt_intent).parameters:
                ckw["sensitivity"] = pol["trigger_sensitivity"]
        except (TypeError, ValueError):
            pass
        t0 = time.perf_counter()
        pres = mod.classify_prompt_intent("fix typo on line 1", **ckw)
        hook_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        hook_ok, trig_ready = hook_ms < 15.0, isinstance(pres, dict) and "tier" in pres and "would_nudge" in pres
    except Exception:
        hook_ms, trig_ready = None, False

    valid = bool(cfg["guard_config_valid"] and pol["policy_valid"] and pol["sensitivity_valid"])
    hp = f", hook={hook_ms}ms" if hook_ms is not None else ""
    if not valid:
        err = cfg.get("guard_config_error") or pol.get("policy_error") or pol.get("sensitivity_error")
        st, det, rem = "FAIL", f"Invalid guard.json: {err}", "Inspect ~/.config/agy-gemini-bridge/guard.json or run `agy-bridge setup --force`"
    elif not cfg["guard_config_exists"]:
        st = "WARN"
        det = f"guard.json missing (defaults: mode={cfg['effective_mode']}, browser_policy={pol['browser_policy']}, sensitivity={pol['trigger_sensitivity']}, auto_warm_daemon={pol['auto_warm_daemon']}, {conc}{hp})"
        rem = "agy-bridge setup"
    else:
        st = "PASS"
        det = f"mode={cfg['effective_mode']} ({cfg['config_source']}), browser_policy={pol['browser_policy']}, sensitivity={pol['trigger_sensitivity']}, auto_warm_daemon={pol['auto_warm_daemon']}, {conc}{hp}"
        rem = None

    return _chk(
        "guard_config", "Guard Config", st, det, rem,
        guard_config_path=cfg["guard_config_path"], exists=cfg["guard_config_exists"], valid=valid,
        mode=cfg["effective_mode"], mode_source=cfg["config_source"], browser_policy=pol["browser_policy"],
        policy_source=pol["policy_source"], trigger_sensitivity=pol["trigger_sensitivity"],
        sensitivity_source=pol["sensitivity_source"], trigger_classifier_ready=trig_ready,
        auto_warm_daemon=pol["auto_warm_daemon"], existing_attached_bg_dispatch=bool(cfg.get("existing_attached_bg_dispatch", False)),
        max_parallel_tabs=max_tabs, max_parallel_tabs_source=cfg.get("max_parallel_tabs_source", "default"),
        max_concurrent_bg_jobs=max_bg, max_concurrent_bg_jobs_source=cfg.get("max_concurrent_bg_jobs_source", "default"),
        max_heavy_tabs=max_heavy, max_heavy_tabs_source=cfg.get("max_heavy_tabs_source", "default"),
        launch_pace_seconds=pace, launch_pace_seconds_source=cfg.get("launch_pace_seconds_source", "default"),
        browser_slot_pool=slots, hook_latency_ms=hook_ms, hook_latency_under_15ms=hook_ok if hook_ms is not None else None,
    )


def _check_browser_and_optional_channels(*, cdp_url: Optional[str] = None, bridge_root: Optional[Path] = None) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    target_cdp = cdp_url or web_relay.DEFAULT_CDP_URL
    b = web_relay.browser_status(cdp_url=target_cdp)
    ec, hb, hs, dtp, ego = (b.get(k) or {} for k in ("existing_chrome", "browser_harness", "browser_harness_status", "host_devtools_active_port", "ego_browser"))
    pw, cdp_ok, auth_req = bool(b.get("playwright_available")), bool(b.get("cdp_reachable")), bool(b.get("authorization_required"))
    h_inst, h_alive = bool(hb.get("executable") or hs.get("installed")), bool(hs.get("daemon_alive"))
    h_ready = bool(hs["ready_for_relay"] if "ready_for_relay" in hs else (hs.get("browser_ready") or (h_alive and hs.get("chrome_running") and not hs.get("permission_blocked"))))
    h_needs_conn, dtp_ok, chrome_st = bool(hs.get("needs_connect")) and not h_ready, bool(dtp.get("exists")), str(ec.get("state") or "none")
    ego_ok, llm_ok, rclone_bin, ap_cfg = bool(ego.get("executable")), _probe_tcp_loopback(11435, timeout=0.2), _probe_rclone(), autopilot.load_autopilot_config()

    try:
        import pool_router  # noqa: E402
        acct_urls = [u for _idx, u in pool_router.resolve_account_urls(ap_cfg)]
    except Exception:
        acct_urls = list(dict.fromkeys([*(ap_cfg.get("gemini_account_urls") or []), *(f"https://gemini.google.com/u/{i}/app" for i in ap_cfg.get("gemini_account_indices") or [])])) or ["https://gemini.google.com/app"]

    api_en = bool(ap_cfg.get("api_pool_enabled", False))
    api_env = str(ap_cfg.get("api_pool_key_env") or "AGY_GEMINI_API_KEY").strip() or "AGY_GEMINI_API_KEY"
    api_key = bool(os.environ.get(api_env, "").strip())
    api_st = "ready" if (api_en and api_key) else ("missing_key" if api_en else "off")
    mp = {
        "local_llm_11435": llm_ok, "local_llm_auto": bool(ap_cfg.get("local_llm_auto", True)), "local_llm_model": str(ap_cfg.get("local_llm_model") or ""),
        "web_accounts_count": len(acct_urls), "web_account_urls": acct_urls, "api_pool_enabled": api_en,
        "api_pool_state": api_st, "api_pool_key_env": api_env, "api_pool_model": str(ap_cfg.get("api_pool_model") or "gemini-2.5-pro"),
    }
    slots = autopilot.get_browser_slot_pool_status(bridge_root=bridge_root)
    busy, max_t, h_busy, max_h = _extract_slot_pool_counts(slots, max_tabs=int(slots.get("max_slots") or autopilot.DEFAULT_MAX_PARALLEL_TABS))
    parts = [
        f"browser-harness={'ready' if h_ready else ('installed' if h_inst else 'absent')}",
        f"parallel_tabs={max_t} (busy={busy}/{max_t}, heavy={h_busy}/{max_h})",
        f"DevToolsActivePort={'present' if dtp_ok else 'absent'} ({chrome_st})",
        f"cdp={'reachable' if cdp_ok else 'unreachable'}", f"playwright={'ok' if pw else 'absent'}",
    ]
    if auth_req or h_needs_conn:
        br_st = "WARN"
        br_rem = "agy-bridge browser connect --wait-allow 60" if (h_inst or h_alive) else "Click Allow in Chrome when connecting, or run `agy-bridge browser start` (isolated :9222 profile without repeated Allow prompts)"
    elif h_ready or cdp_ok:
        br_st, br_rem = "PASS", None
    elif not h_inst and not pw:
        br_st, br_rem = "WARN", "Install Playwright (`pip install playwright`) or browser-harness, then enable chrome://inspect/#remote-debugging (reuse existing Chrome) or run `agy-bridge browser start` (isolated :9222 profile)."
    else:
        br_st, br_rem = "WARN", "To reuse existing Chrome 147+, enable chrome://inspect/#remote-debugging; or launch an isolated profile with `agy-bridge browser start`."

    br_chk = _chk("browser_channels", "Browser Channels", br_st, "; ".join(parts), br_rem, cdp_url=target_cdp, cdp_reachable=cdp_ok, authorization_required=auth_req, existing_chrome=ec, host_devtools_active_port=dtp, browser_harness=hb, browser_harness_status=hs, browser_harness_ready=h_ready, playwright_available=pw, browser_slot_pool=slots, recommended_action=b.get("recommended_action"))
    opt_det = f"ego-browser={'ok' if ego_ok else 'absent'}, local:11435={'up' if llm_ok else 'off'}, web_accounts={len(acct_urls)}, http_api={api_st}, rclone={'ok' if rclone_bin else 'absent'} (all optional for existing-Chrome Web Gemini)"
    opt_chk = _chk("optional_channels", "Optional Channels", "PASS" if (ego_ok or llm_ok or rclone_bin or (api_en and api_key)) else "SKIP", opt_det, ego_browser_executable=ego_ok, local_llm_11435=llm_ok, rclone_available=bool(rclone_bin), rclone_path=rclone_bin, multi_pool=mp)
    return br_chk, opt_chk, b


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Prevent automatic redirect following so doctor can inspect Location directly."""
    def redirect_request(self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


def _resolve_urllib_proxies() -> Tuple[Dict[str, str], Dict[str, str], Optional[str]]:
    env_sum = {v: redact_proxy_credentials(val) for v in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy") if (val := os.environ.get(v, "").strip())}
    proxies = dict(urllib.request.getproxies())
    try:
        import network_profile  # type: ignore[import-not-found]
        if hasattr(network_profile, "resolve_proxy_routing") and isinstance(routed := network_profile.resolve_proxy_routing(env=os.environ, route="gemini"), dict):
            for k in ("http", "https", "all"):
                if (rv := str(routed.get(k) or "").strip()) and k not in proxies:
                    proxies[k] = rv
    except ImportError:
        pass
    ap = str(proxies.get("all") or "").strip()
    if ap.lower().startswith(("http://", "https://")):
        proxies.setdefault("https", ap)
        proxies.setdefault("http", ap)
    hp, socks_note = str(proxies.get("https") or ap).strip(), None
    if hp.lower().startswith("socks"):
        socks_note = f"SOCKS proxy configured ({redact_proxy_credentials(hp)})"
        if str(proxies.get("https", "")).lower().startswith("socks"):
            proxies.pop("https", None)
    return proxies, env_sum, socks_note


def _check_gemini_network(*, offline: bool = False, timeout: float = 5.0) -> Dict[str, Any]:
    proxies, p_env, socks_note = _resolve_urllib_proxies()
    if offline:
        return _chk("gemini_network", "Gemini Reachability", "SKIP", f"Skipped (--offline){f'; proxies={p_env}' if p_env else ''}", offline=True, url=_GEMINI_PROBE_URL, http_status=None, captcha_detected=False, rate_limited=False, proxies=p_env)
    req = urllib.request.Request(_GEMINI_PROBE_URL, headers={"User-Agent": f"agy-gemini-bridge-doctor/{DX_OPS_VERSION}"}, method="GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies), _NoRedirectHandler())
    try:
        with opener.open(req, timeout=max(0.5, float(timeout))) as resp:
            st = int(getattr(resp, "status", None) or resp.getcode() or 200)
        return _chk("gemini_network", "Gemini Reachability", "PASS", f"GET {_GEMINI_PROBE_URL} -> HTTP {st}", offline=False, url=_GEMINI_PROBE_URL, http_status=st, location=None, captcha_detected=False, rate_limited=False, proxies=p_env)
    except urllib.error.HTTPError as exc:
        st, raw_loc = int(exc.code), (exc.headers.get("Location") if exc.headers else None)
        loc = redact_proxy_credentials(raw_loc) if raw_loc else None
        ll, cap, rl = (raw_loc or "").lower(), False, False
        if st in (301, 302, 303, 307, 308):
            if any(h in ll for h in _CAPTCHA_HINTS):
                cap, status, det, rem = True, "FAIL", f"HTTP {st} -> Google CAPTCHA wall ({loc})", "Google flagged this egress IP (/sorry/index). Switch proxy/VPN egress node or sign in manually in your regular Chrome; NEVER attempt to bypass CAPTCHAs."
            elif "accounts.google.com" in ll or "gemini.google.com" in ll:
                status, det, rem = "PASS", f"HTTP {st} -> {loc} (reachable, no CAPTCHA wall)", None
            else:
                status, det, rem = "WARN", f"HTTP {st} -> unexpected redirect ({loc or 'no Location'})", "Check proxy routing to https://gemini.google.com/app."
        elif st == 429:
            rl, status, det, rem = True, "FAIL", "HTTP 429 Too Many Requests from gemini.google.com", "Google rate-limited this egress IP (HTTP 429). Switch proxy/VPN egress node or wait before retrying; NEVER attempt to bypass anti-bot checks."
        else:
            status, det, rem = "FAIL", redact_proxy_credentials(f"HTTP {st}: {exc.reason}"), "Verify network/proxy access to https://gemini.google.com/app."
        return _chk("gemini_network", "Gemini Reachability", status, det, rem, offline=False, url=_GEMINI_PROBE_URL, http_status=st, location=loc, captcha_detected=cap, rate_limited=rl, proxies=p_env)
    except Exception as exc:
        emsg = redact_proxy_credentials(f"{type(exc).__name__}: {exc}")
        return _chk("gemini_network", "Gemini Reachability", "FAIL", f"Network probe failed{f' ({socks_note})' if socks_note else ''}: {emsg}", "Check HTTPS_PROXY / HTTP_PROXY / ALL_PROXY or internet connectivity to gemini.google.com.", offline=False, url=_GEMINI_PROBE_URL, http_status=None, location=None, captcha_detected=False, rate_limited=False, proxies=p_env, error=emsg)


def _build_next_steps(checks: Sequence[Dict[str, Any]], *, smoke_cmd: str) -> List[str]:
    steps, seen = [], set()
    for c in checks:
        if (rem := c.get("remediation")) and rem not in seen and c.get("status") in ("FAIL", "WARN"):
            seen.add(rem)
            steps.append(str(rem))
    if smoke_cmd and smoke_cmd not in seen:
        steps.append(smoke_cmd)
    return steps


def _default_smoke_command(browser_policy: str) -> str:
    return 'agy-bridge run "Reply with exactly: BRIDGE_OK"'


def format_doctor_human_summary(report: Dict[str, Any]) -> str:
    """Render an ASCII `[PASS]/[WARN]/[FAIL]/[SKIP]` checklist + copy-paste Next Steps."""
    lines = [f"agy-bridge doctor (v{report.get('version', DX_OPS_VERSION)})", f"Platform: {report.get('platform', sys.platform)} | Workspace: {report.get('workspace', '')}", "-" * 64]
    lines.extend(f"[{str(c.get('status', 'SKIP')).ljust(4)}] {str(c.get('label', c.get('id', ''))).ljust(20)} {redact_proxy_credentials(str(c.get('detail', '')))}" for c in report.get("checks", []))
    cnt = report.get("counts", {})
    lines.extend(["-" * 64, f"Overall: {report.get('overall_status', 'UNKNOWN')} (pass={cnt.get('PASS', 0)}, warn={cnt.get('WARN', 0)}, fail={cnt.get('FAIL', 0)}, skip={cnt.get('SKIP', 0)})"])
    if (steps := report.get("next_steps") or []):
        lines.extend(["", "Next Steps:", *(f"  {i}. {redact_proxy_credentials(str(s))}" for i, s in enumerate(steps, 1))])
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
        if (links := (report.get("guard_install") or {}).get("links") or []):
            lines.extend(["  dry_run_links  :", *(f"    - [{x.get('action')}] {x.get('target')} -> {x.get('source')}" for x in links)])
        if report.get("force_hint"):
            lines.append(f"  force_hint     : {report.get('force_hint')}")
    lines.append("")
    if (doc := report.get("doctor") or {}):
        lines.append(format_doctor_human_summary(doc).rstrip("\n"))
    return "\n".join(lines) + "\n"


def _check_stale_mcp_processes(repo_root: Path, *, proc_root: Optional[Path] = None, active_epoch_file: Optional[Path] = None) -> Dict[str, Any]:
    """Read-only scan of /proc for stale mcp_server.py processes (recognizing hot-reload mcp_shim.py)."""
    p_root = Path(proc_root) if proc_root is not None else Path("/proc")
    empty = {"stale_count": 0, "stale_pids": [], "running_count": 0, "shim_count": 0, "code_mtime": 0.0}
    if proc_root is None and not sys.platform.startswith("linux"):
        return _chk("stale_mcp", "Stale MCP Processes", "SKIP", f"procfs check skipped on {sys.platform}", **empty)
    if not p_root.is_dir() or not (p_root / "stat").is_file():
        return _chk("stale_mcp", "Stale MCP Processes", "SKIP", "procfs unavailable for stale MCP check", **empty)
    btime = None
    try:
        for ln in (p_root / "stat").read_text(encoding="utf-8", errors="replace").splitlines():
            if ln.startswith("btime "):
                btime = int(ln.split()[1]); break
    except (OSError, ValueError, IndexError):
        btime = None
    if btime is None:
        return _chk("stale_mcp", "Stale MCP Processes", "SKIP", "procfs btime unavailable", **empty)
    try:
        clk = float(os.sysconf("SC_CLK_TCK"))
        clk = clk if clk > 0 else 100.0
    except (AttributeError, ValueError, OSError):
        clk = 100.0
    mtimes = [float((repo_root / fn).stat().st_mtime) for fn in ("bridge.py", "autopilot.py") if (repo_root / fn).is_file()]
    code_mtime = max(mtimes) if mtimes else 0.0
    self_pid, running, shims, stale = os.getpid(), 0, 0, []
    try:
        entries = list(os.scandir(p_root))
    except OSError:
        entries = []
    for entry in entries:
        if not entry.name.isdigit() or (pid := int(entry.name)) == self_pid:
            continue
        pdir = Path(entry.path)
        try:
            raw_cmd = (pdir / "cmdline").read_bytes()
        except OSError:
            continue
        args = [p.decode("utf-8", errors="ignore").strip() for p in raw_cmd.split(b"\x00") if p]
        if not args or any("pytest" in os.path.basename(a) for a in args):
            continue
        if any(a == "mcp_shim.py" or a.endswith(("/mcp_shim.py", "\\mcp_shim.py")) for a in args):
            shims += 1; running += 1; continue
        if not any(a == "mcp_server.py" or a.endswith(("/mcp_server.py", "\\mcp_server.py")) for a in args):
            continue
        running += 1
        parsed = _parse_proc_stat_entry(str(pdir / "stat"))
        if parsed and code_mtime > 0.0 and (float(btime) + float(int(parsed[2])) / clk) < code_mtime:
            stale.append(pid)

    ep_ok, ep_id = False, None
    try:
        import mcp_worker, upgrade_ops  # noqa: E402
        ep_path = Path(active_epoch_file) if active_epoch_file is not None else upgrade_ops.resolve_xdg_paths()["active_epoch_path"]
        if isinstance(ep := mcp_worker.read_active_epoch(ep_path), dict):
            ep_id = str(ep.get("epoch_id") or "") or None
            if (sp := str(ep.get("sock_path") or "").strip()) and mcp_worker.ping_worker_sock(Path(sp), timeout=0.25):
                ep_ok = True
    except (ImportError, OSError, ValueError):
        ep_ok = False

    stale.sort()
    common = dict(running_count=running, shim_count=shims, active_epoch_healthy=ep_ok, active_epoch_id=ep_id, code_mtime=code_mtime)
    if stale:
        return _chk("stale_mcp", "Stale MCP Processes", "WARN", f"{len(stale)} stale mcp_server.py session(s) running older code (pids: {', '.join(map(str, stale[:5]))})", "Restart AGY / MCP host sessions so running mcp_server.py processes reload updated bridge.py and autopilot.py.", stale_count=len(stale), stale_pids=stale, **common)
    ep_note = f"active_epoch={ep_id}" if ep_ok else ("worker=lazy_init" if ep_id is None else f"epoch={ep_id}")
    det = f"no stale MCP processes (hot-reload mcp_shim={shims}, {ep_note})" if shims > 0 else f"no stale mcp_server.py processes (running={running})"
    return _chk("stale_mcp", "Stale MCP Processes", "PASS", det, stale_count=0, stale_pids=[], **common)


def run_doctor(*, offline: bool = False, workspace: Optional[str] = None, timeout: float = 5.0, cdp_url: Optional[str] = None, cli_root: Optional[str] = None, repo_root: Optional[Path] = None) -> Dict[str, Any]:
    """Run strictly read-only environment, plugin, browser-channel, and network diagnostics."""
    root, ws = _resolve_repo_root(repo_root), workspace or os.getcwd()
    paths = guard_ops.inspect_bridge_paths(cli_root=cli_root)
    b_root = Path(paths["resolved_root"])
    chk_plugin, chk_skill, chk_agy = _check_plugin_and_skills(root, timeout=timeout)
    chk_guard = _check_guard_config(workspace=ws, repo_root=root, bridge_root=b_root)
    chk_br, chk_opt, raw_b = _check_browser_and_optional_channels(cdp_url=cdp_url, bridge_root=b_root)
    checks = [_check_python_version(), _check_cli_path(), chk_plugin, _check_stale_mcp_processes(root), chk_skill, chk_agy, chk_guard, chk_br, chk_opt, _check_gemini_network(offline=offline, timeout=timeout)]
    counts = {"PASS": 0, "WARN": 0, "FAIL": 0, "SKIP": 0}
    for c in checks:
        counts[str(c.get("status", "SKIP"))] = counts.get(str(c.get("status", "SKIP")), 0) + 1
    overall = "FAIL" if counts["FAIL"] > 0 else ("WARN" if counts["WARN"] > 0 else "PASS")
    smoke_cmd = _default_smoke_command(chk_guard["data"]["browser_policy"])
    return {
        "status": "OK" if counts["FAIL"] == 0 else "ERROR", "overall_status": overall, "ok": counts["FAIL"] == 0,
        "command": "doctor", "version": DX_OPS_VERSION, "platform": sys.platform, "workspace": ws, "offline": bool(offline),
        "bridge_root": paths["resolved_root"], "telemetry_dir": paths["telemetry_dir"], "counts": counts, "checks": checks,
        "checks_by_id": {c["id"]: c for c in checks}, "browser_status": raw_b,
        "multi_pool": (chk_opt.get("data") or {}).get("multi_pool", {}), "next_smoke_command": smoke_cmd,
        "next_steps": _build_next_steps(checks, smoke_cmd=smoke_cmd),
    }


def _detect_existing_chrome_or_harness(*, cdp_url: Optional[str] = None) -> Tuple[bool, str]:
    b = web_relay.browser_status(cdp_url=cdp_url or web_relay.DEFAULT_CDP_URL)
    ec, hs, hb, dtp = (b.get(k) or {} for k in ("existing_chrome", "browser_harness_status", "browser_harness", "host_devtools_active_port"))
    reasons = []
    if b.get("cdp_reachable") or ec.get("reachable"): reasons.append("cdp_reachable")
    if ec.get("state") in ("http_ok", "ws_available", "permission_blocked"): reasons.append(f"existing_chrome:{ec.get('state')}")
    if dtp.get("exists"): reasons.append("DevToolsActivePort")
    if hs.get("daemon_alive") or hs.get("usable"): reasons.append("browser-harness:active")
    elif hb.get("executable") or hs.get("installed"): reasons.append("browser-harness:installed")
    return (True, ", ".join(reasons)) if reasons else (False, "no existing Chrome or browser-harness detected")


def _ensure_local_bridge_work(bridge_root: Path, *, with_drive: bool = False, dry_run: bool = False) -> Dict[str, Any]:
    if dry_run:
        return {"bridge_root": str(bridge_root), "action": "dry_run", "synced": False}
    import bridge  # noqa: E402
    return bridge.cmd_init(argparse.Namespace(bridge_root=str(bridge_root), remote=None, no_sync=not with_drive, force=False))


def _patch_guard_json_fields(*, mode: str, browser_policy: str, auto_warm_daemon: bool, trigger_sensitivity: str = DEFAULT_TRIGGER_SENSITIVITY, force: bool) -> Path:
    cfg_path, existing = guard_ops.guard_config_path(), {}
    if os.path.lexists(cfg_path):
        try:
            parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise DxOpsError(f"Refusing to overwrite corrupted guard config at {cfg_path}: {type(exc).__name__}: {exc}") from exc
        if not isinstance(parsed, dict):
            raise DxOpsError(f"Refusing to overwrite non-object guard config at {cfg_path}: got {type(parsed).__name__}")
        existing = dict(parsed)
    if force or "mode" not in existing:
        existing["mode"] = mode
    existing.update({
        "browser_policy": browser_policy, "auto_warm_daemon": bool(auto_warm_daemon),
        "trigger_sensitivity": normalize_trigger_sensitivity(trigger_sensitivity),
        "reuse_existing_only": browser_policy == "existing-only",
    })
    if existing.get("mode") != "off":
        for k in ("autopilot", "everyday_auto", "background_dispatch"):
            existing.setdefault(k, True)
    autopilot._atomic_write_json(cfg_path, existing)
    return cfg_path


def run_setup(
    *, mode: str = "advisory", browser_policy: str = "auto", trigger_sensitivity: str = DEFAULT_TRIGGER_SENSITIVITY,
    with_drive: bool = False, legacy_skill: bool = False, offline: bool = False, dry_run: bool = False,
    force: bool = False, workspace: Optional[str] = None, cli_root: Optional[str] = None, repo_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Idempotently set up CLI symlinks/plugin/skills/guard.json/local bus and run doctor."""
    mode_clean = str(mode or "advisory").strip().lower()
    if mode_clean not in guard_ops.VALID_MODES:
        raise DxOpsError(f"Invalid guard mode {mode!r}; expected one of: {', '.join(guard_ops.VALID_MODES)}.")
    sens_clean, req_pol = normalize_trigger_sensitivity(trigger_sensitivity), normalize_browser_policy(browser_policy, allow_auto=True)
    if req_pol == "auto":
        found_ex, det_r = _detect_existing_chrome_or_harness()
        res_pol, pol_reason = ("existing-only" if found_ex else "existing-first"), f"auto -> {'existing-only' if found_ex else 'existing-first'} ({det_r})"
    else:
        res_pol, pol_reason = req_pol, "explicit"
    auto_warm, root = res_pol == "warm-pool" and mode_clean != "off", _resolve_repo_root(repo_root)
    b_root = Path(guard_ops.inspect_bridge_paths(cli_root=cli_root)["resolved_root"])
    bus_res = _ensure_local_bridge_work(b_root, with_drive=with_drive, dry_run=dry_run)

    ikw: Dict[str, Any] = {"mode": mode_clean, "legacy_skill": bool(legacy_skill), "force": bool(force), "dry_run": bool(dry_run), "workspace": workspace, "repo_root": root}
    try:
        sig = inspect.signature(guard_ops.guard_install)
        for k, v in (("warm_daemon", auto_warm), ("browser_policy", res_pol), ("trigger_sensitivity", sens_clean)):
            if k in sig.parameters:
                ikw[k] = v
    except (TypeError, ValueError):
        pass

    env_keys = ("AGY_BRIDGE_AUTO_WARM", "AGY_BRIDGE_NO_LAUNCH", "AGY_BRIDGE_BROWSER_POLICY")
    prev = {k: os.environ.get(k) for k in env_keys}
    need_force, force_hint = False, None
    try:
        if not auto_warm: os.environ["AGY_BRIDGE_AUTO_WARM"] = "0"
        if res_pol == "existing-only": os.environ["AGY_BRIDGE_NO_LAUNCH"] = "1"
        os.environ["AGY_BRIDGE_BROWSER_POLICY"] = res_pol
        try:
            guard_res = guard_ops.guard_install(**ikw)
        except guard_ops.GuardOpsError as exc:
            msg = str(exc)
            if dry_run and not force and ("already exists" in msg or "--force" in msg):
                need_force, force_hint = True, "Existing non-repo symlink/file detected; pass --force to back up and replace."
                guard_res = guard_ops.guard_install(**{**ikw, "force": True})
            else:
                raise DxOpsError(msg) from exc
    finally:
        for k, val in prev.items():
            os.environ.pop(k, None) if val is None else os.environ.__setitem__(k, val)

    cfg_path = guard_ops.guard_config_path() if dry_run else _patch_guard_json_fields(mode=mode_clean, browser_policy=res_pol, auto_warm_daemon=auto_warm, trigger_sensitivity=sens_clean, force=force)
    doc_rep = run_doctor(offline=offline, workspace=workspace, cli_root=str(b_root), repo_root=root)
    return {
        "status": "OK" if (dry_run and need_force) else ("DRY_RUN" if dry_run else "OK"), "command": "setup",
        "version": DX_OPS_VERSION, "dry_run": bool(dry_run), "would_require_force": need_force, "force_hint": force_hint,
        "mode": mode_clean, "browser_policy": res_pol, "browser_policy_reason": pol_reason,
        "trigger_sensitivity": sens_clean, "auto_warm_daemon": auto_warm, "with_drive": bool(with_drive),
        "bridge_root": str(b_root), "guard_config_path": str(cfg_path), "bus": bus_res,
        "guard_install": guard_res, "doctor": doc_rep, "next_smoke_command": _default_smoke_command(res_pol),
    }


def _arg(name: str, **kw: Any) -> Tuple[str, Dict[str, Any]]:
    return name, kw


_SETUP_ARGS = (
    _arg("--mode", choices=guard_ops.VALID_MODES, default="advisory", help="Guard mode (default: advisory)"),
    _arg("--browser-policy", choices=SETUP_BROWSER_POLICIES, default="auto", help="Browser launch policy: auto | existing-only | existing-first | warm-pool (default: auto)"),
    _arg("--trigger-sensitivity", choices=VALID_TRIGGER_SENSITIVITIES, default=DEFAULT_TRIGGER_SENSITIVITY, help="Prompt trigger sensitivity: conservative | balanced | proactive (default: balanced)"),
    _arg("--with-drive", action="store_true", default=False, help="Also initialize/sync the optional rclone Google Drive bus"),
    _arg("--legacy-skill", action="store_true", default=False, help="Also link legacy ~/.gemini/config/skills/agy-gemini-bridge"),
    _arg("--offline", action="store_true", default=False, help="Skip live HTTPS probe during post-setup doctor check"),
    _arg("--dry-run", action="store_true", default=False, help="Preview setup actions without writing files or symlinks"),
    _arg("--force", action="store_true", default=False, help="Overwrite existing non-repo symlinks and update mode in existing guard.json"),
    _arg("--workspace", default=None, help="Optional workspace path for doctor probe"),
    _arg("--json", action="store_true", default=False, help="Emit structured JSON output instead of human-readable summary"),
)
_DOCTOR_ARGS = (
    _arg("--offline", action="store_true", default=False, help="Skip live HTTPS probe to https://gemini.google.com/app"),
    _arg("--workspace", default=None, help="Optional workspace path to evaluate guard hooks against"),
    _arg("--timeout", type=float, default=5.0, help="Network/CLI probe timeout in seconds (default: 5.0)"),
    _arg("--cdp-url", default=None, help="Override CDP URL for browser channel status probe"),
    _arg("--json", action="store_true", default=False, help="Emit structured JSON output instead of human-readable checklist"),
)


def register_dx_subparsers(subparsers: Any, parents: Optional[Sequence[argparse.ArgumentParser]] = None) -> None:
    """Register top-level `setup` and `doctor` subcommands on bridge.py parser."""
    cp = list(parents or [])
    for cmd, help_txt, specs in (
        ("setup", "One-command zero-friction setup: links plugin/skills, configures browser_policy, initializes local bus, and runs doctor", _SETUP_ARGS),
        ("doctor", "Read-only diagnostics for Python, CLI, AGY plugin/skills, guard.json, browser channels, and Gemini reachability", _DOCTOR_ARGS),
    ):
        p = subparsers.add_parser(cmd, parents=cp, help=help_txt)
        for flag, kw in specs:
            p.add_argument(flag, **kw)


def dispatch_dx_args(args: argparse.Namespace) -> Dict[str, Any]:
    """Dispatch `setup` / `doctor` args and attach `human_summary` unless `--json`."""
    subcmd, want_json, cli_root = getattr(args, "subcommand", None), bool(getattr(args, "json", False)), getattr(args, "bridge_root", None)
    if subcmd == "setup":
        res = run_setup(
            mode=getattr(args, "mode", "advisory"), browser_policy=getattr(args, "browser_policy", "auto"),
            trigger_sensitivity=getattr(args, "trigger_sensitivity", DEFAULT_TRIGGER_SENSITIVITY),
            with_drive=bool(getattr(args, "with_drive", False)), legacy_skill=bool(getattr(args, "legacy_skill", False)),
            offline=bool(getattr(args, "offline", False)), dry_run=bool(getattr(args, "dry_run", False)),
            force=bool(getattr(args, "force", False)), workspace=getattr(args, "workspace", None), cli_root=cli_root,
        )
        if not want_json:
            res["human_summary"] = format_setup_human_summary(res)
        return res
    if subcmd == "doctor":
        res = run_doctor(
            offline=bool(getattr(args, "offline", False)), workspace=getattr(args, "workspace", None),
            timeout=float(getattr(args, "timeout", 5.0)), cdp_url=getattr(args, "cdp_url", None), cli_root=cli_root,
        )
        if not want_json:
            res["human_summary"] = format_doctor_human_summary(res)
        return res
    raise DxOpsError(f"Unknown dx subcommand: {subcmd!r}")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="dx_ops.py", description="agy-gemini-bridge DX setup & doctor")
    parser.add_argument("--bridge-root", default=None)
    register_dx_subparsers(parser.add_subparsers(dest="subcommand", required=True), parents=[])
    args = parser.parse_args(argv)
    try:
        res = dispatch_dx_args(args)
        sys.stdout.write(res["human_summary"]) if (not getattr(args, "json", False) and "human_summary" in res) else print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    except DxOpsError as exc:
        print(json.dumps({"status": "ERROR", "error": str(exc)}, indent=2, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
