#!/usr/bin/env python3
"""Zero-dependency setup and read-only diagnostics (`setup` & `doctor`) for agy-gemini-bridge."""
from __future__ import annotations
import argparse, contextlib, hashlib, importlib.util, json, os, re, shutil, subprocess, sys, tempfile, time, urllib.error, urllib.request
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

import autopilot, guard_ops, web_relay  # noqa: E402
from _bridge_util import _home_dir, _parse_proc_stat_entry, _probe_tcp_loopback, get_error_remediation_hint, load_guard_config_file, load_guard_config_normalized, normalize_browser_policy as _norm_bp, normalize_trigger_sensitivity as _norm_ts  # noqa: E402

DX_OPS_VERSION = "3.5.0"
VALID_BROWSER_POLICIES, SETUP_BROWSER_POLICIES = ("existing-only", "existing-first", "warm-pool"), ("auto", "existing-only", "existing-first", "warm-pool")
VALID_TRIGGER_SENSITIVITIES, DEFAULT_TRIGGER_SENSITIVITY = ("conservative", "balanced", "proactive"), "balanced"
_GEMINI_PROBE_URL = "https://gemini.google.com/app"
_PROXY_CRED_RE, _CAPTCHA_HINTS = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)([^\s/@]+)@"), ("/sorry/", "sorry/index", "recaptcha")
_chk, _CheckRow = guard_ops._chk, guard_ops.CheckRow
_GC_PASSTHROUGH = "max_parallel_tabs max_concurrent_bg_jobs max_heavy_tabs launch_pace_seconds max_parallel_tabs_source max_concurrent_bg_jobs_source max_heavy_tabs_source launch_pace_seconds_source zero_step_read_guard wave10_holdout_pct".split()
_BR_KEYS = "existing_chrome browser_harness browser_harness_status host_devtools_active_port".split()
_BRIDGE_TOOLS = ("autopilot", "run", "jobs", "usage")
# Canonical agy-fast tools/list names. Host-qualified aliases are normalized below.
_FAST_TOOLS = ("apply_edits", "batch_search", "quick_outline", "read_slices", "run_checks")

class DxOpsError(Exception):
    """Controlled error raised by dx_ops setup/doctor workflows."""

def _safe_int(val: Any, default: int) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default

def redact_proxy_credentials(text: str) -> str:
    return _PROXY_CRED_RE.sub(lambda m: f"{m.group(1)}{'***:***' if ':' in m.group(2) else '***'}@", str(text)) if text else text

def normalize_browser_policy(raw: Optional[str], *, allow_auto: bool = False) -> str:
    try:
        return _norm_bp(raw, default="existing-first", strict=bool(str(raw or "").strip()), allow_auto=allow_auto)
    except ValueError as exc:
        raise DxOpsError(str(exc)) from exc

def normalize_trigger_sensitivity(raw: Optional[str]) -> str:
    try:
        return _norm_ts(raw, default=DEFAULT_TRIGGER_SENSITIVITY, strict=bool(str(raw or "").strip()))
    except ValueError as exc:
        raise DxOpsError(str(exc)) from exc

def _probe_rclone() -> Optional[str]:
    return shutil.which("rclone") or (str(fb) if (fb := _home_dir() / ".local/bin/rclone").is_file() and os.access(fb, os.X_OK) else None)

def _check_python_version() -> Dict[str, Any]:
    ver, ok = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}", sys.version_info >= (3, 8)
    return _chk("python", "Python >= 3.8", "PASS" if ok else "FAIL", f"{ver} ({sys.executable})", None if ok else "Install Python 3.8 or newer and ensure `python3` is on PATH.", version=ver, ok=ok)

def _check_cli_path() -> Dict[str, Any]:
    lbin = _home_dir() / ".local/bin"
    found = {c: shutil.which(c) for c in ("agy-bridge", "bridge-usage")}
    on_disk = {c: os.path.lexists(lbin / c) and os.access(lbin / c, os.X_OK) for c in found}
    if not (missing := [c for c, p in found.items() if not p]):
        return _chk("cli_path", "CLI on PATH", "PASS", f"agy-bridge={found['agy-bridge']}, bridge-usage={found['bridge-usage']}", found=found, in_local_bin=on_disk)
    return _chk("cli_path", "CLI on PATH", "WARN", f"Installed in {lbin} but missing from PATH: {', '.join(missing)}" if all(on_disk.values()) else f"Not found on PATH: {', '.join(missing)}", f'export PATH="{lbin}:$PATH"' if all(on_disk.values()) else "./install.sh", found=found, in_local_bin=on_disk)

def _verify_mcp_server_import(mcp_path: Path) -> Tuple[bool, Optional[str]]:
    if not mcp_path.is_file():
        return False, f"Missing {mcp_path}"
    mod_name, orig_path = "_agy_bridge_doctor_mcp_probe", list(sys.path)
    try:
        if not (spec := importlib.util.spec_from_file_location(mod_name, str(mcp_path))) or spec.loader is None:
            return False, f"Cannot load module spec from {mcp_path}"
        spec.loader.exec_module(mod := importlib.util.module_from_spec(spec))
        tools = getattr(mod, "TOOL_DEFINITIONS", None)
        if not _tool_inventory(tools, _BRIDGE_TOOLS, "bridge")["complete"]:
            return False, "mcp_server.py must declare exactly autopilot, run, jobs and usage"
        return True, None
    except Exception as exc:
        return False, f"Import/syntax error in mcp_server.py: {type(exc).__name__}: {exc}"
    finally:
        sys.modules.pop(mod_name, None)
        sys.path[:] = orig_path

def _forced_eager(obj: Any) -> bool:
    """Inspect manifests, without executing commands or disclosing environment entries."""
    if isinstance(obj, dict):
        return str(obj.get("eager")).lower() == "true" or any(_forced_eager(v) for v in obj.values())
    return isinstance(obj, list) and any(_forced_eager(v) for v in obj)

def _tool_inventory(raw: Any, expected: Sequence[str], server: str) -> Dict[str, Any]:
    """Accept raw tools/list replies or a host export of fully qualified names."""
    incomplete = False
    for key in ("result", "tools"):
        if isinstance(raw, dict):
            incomplete |= bool(raw.get("truncated") or raw.get("nextCursor") or raw.get("error"))
            raw = raw.get(key, raw)
    # Match the longer host prefix first, stripping exactly one prefix per name.
    prefixes = (("mcp_agy-gemini-bridge_bridge_", "agy-gemini-bridge:bridge_", "bridge_")
                if server == "bridge" else ("mcp_agy-fast_fast_", "agy-fast_fast:", "agy-fast:fast_",
                                           "mcp_agy-fast_", "agy-fast:", "agy-fast.", "fast_"))
    names = []
    for item in raw if isinstance(raw, list) else ():
        name = item.get("name") if isinstance(item, dict) else item
        if not isinstance(name, str) or not name:
            incomplete = True
            continue
        names.append(next((name[len(p):] for p in prefixes if name.startswith(p)), name))
    missing = sorted(set(expected) - set(names))
    complete = not incomplete and not missing and len(names) == len(expected)
    return {"names": names, "expected": list(expected), "missing": missing,
            "matched": len(expected) - len(missing), "complete": complete, "truncated": incomplete}

def _cold_bridge_tools(server: Path, timeout: float) -> Dict[str, Any]:
    """Cold stdio discovery only. No host session, shim daemon, provider call, or tools/call."""
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                    "clientInfo": {"name": "agy-bridge-doctor", "version": DX_OPS_VERSION}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    with tempfile.TemporaryDirectory(prefix="agy-doctor-") as tmp:
        # mcp_server starts an async health probe on initialize unless explicitly disabled.
        cfg = Path(tmp) / ".config/agy-gemini-bridge/guard.json"
        cfg.parent.mkdir(parents=True)
        cfg.write_text('{"local_llm_auto":false}', encoding="utf-8")
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
        env.update(HOME=tmp, USERPROFILE=tmp, AGY_BRIDGE_DISABLE_HEALTH_KEEPWARM="1")
        proc = subprocess.run([sys.executable, "-I", "-B", "-S", str(server.resolve())],
                              cwd=tmp, env=env, input="".join(json.dumps(r) + "\n" for r in requests),
                              capture_output=True, text=True, encoding="utf-8", check=True,
                              timeout=max(0.5, min(float(timeout), 3.0)))
    init, listed = [json.loads(line) for line in proc.stdout.splitlines() if line]
    if init.get("id") != 1 or "tools" not in init["result"]["capabilities"] or listed.get("id") != 2:
        raise ValueError("invalid MCP handshake")
    return listed

def _check_mcp_discovery(repo_root: Path, *, timeout: float, snapshot: Optional[Path] = None, cold_discovery: bool = True) -> Dict[str, Any]:
    """Separate the cold server test from an optionally supplied host cold-start inventory."""
    plugin = repo_root / "plugins/agy-gemini-bridge"
    mounted = _home_dir() / guard_ops.PLUGIN_INSTALL_REL
    data: Dict[str, Any] = {"production_verified": False}
    try:
        manifests = {plugin / "mcp_config.json", mounted / "mcp_config.json", mounted.parent / "agy-fast/mcp_config.json"}
        data["forced_eager"] = any(_forced_eager(json.loads(p.read_text(encoding="utf-8")))
                                   for p in manifests if p.is_file())
        if not cold_discovery:
            return _chk("mcp_discovery", "MCP discovery", "FAIL" if data["forced_eager"] else "SKIP",
                        "forced eager=true" if data["forced_eager"] else "Run doctor for cold discovery.", **data)
        cold = _cold_bridge_tools(plugin / "scripts/mcp_server.py", timeout)
        server = data["cold_stdio"] = _tool_inventory(cold, _BRIDGE_TOOLS, "bridge")
        ok = server["complete"] and not data["forced_eager"]
        details = [f"Bridge cold stdio {server['matched']}/4", "forced eager=true" if data["forced_eager"] else "no forced eager"]
        if snapshot is not None:
            path = Path(snapshot).expanduser()
            if not path.is_file() or path.stat().st_size > 2_000_000:
                raise ValueError("invalid inventory")
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or raw.get("cold_start") is not True or raw.get("truncated") or raw.get("nextCursor"):
                raise ValueError("incomplete or non-cold inventory")
            bridge = data["snapshot_bridge"] = _tool_inventory(raw.get("bridge"), _BRIDGE_TOOLS, "bridge")
            ok &= bridge["complete"]
            details.append(f"supplied snapshot: Bridge {bridge['matched']}/4")
            if "agy-fast" in raw:
                fast = data["snapshot_agy_fast"] = _tool_inventory(raw["agy-fast"], _FAST_TOOLS, "agy-fast")
                ok &= fast["complete"]
                details.append(f"agy-fast {fast['matched']}/5")
        if "snapshot_agy_fast" not in data:
            details.append("agy-fast not checked")
        details.append("not a live host check")
    except (OSError, ValueError, KeyError, AttributeError, TypeError, subprocess.SubprocessError) as exc:
        ok, details = False, [f"cold discovery failed ({type(exc).__name__})"]
    return _chk("mcp_discovery", "MCP discovery", "PASS" if ok else "FAIL", "; ".join(details),
                None if ok else "Remove forced eager flags and check untruncated cold tools/list names.", **data)

def _file_sha256(path: Path) -> Optional[str]:
    with contextlib.suppress(OSError):
        return hashlib.sha256(path.read_bytes()).hexdigest()
    return None

def _check_plugin_and_skills(repo_root: Path, *, timeout: float = 3.0) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    inst = guard_ops._inspect_installation(repo_root)
    pi, sm, sl = inst["plugin"], inst["skill_modern"], inst["skill_legacy"]
    pdir, p_exists, p_broken, sym_ssot = Path(pi["path"]), pi["exists"] and not pi["broken"], pi["broken"], pi["points_to_repo"] and pi["is_symlink"]
    p_ver, ok_map, ver_mis, drifted, hashes, issues, srv_ok = None, {"plugin.json": False, "mcp_config.json": False, "hooks.json": bool(inst["hooks_valid"])}, False, [], {}, [], False
    if p_broken or not p_exists:
        issues.append("plugin symlink is broken" if p_broken else f"plugin not mounted at {pdir}")
    else:
        if inst["hooks_error"] or not inst["hooks_valid"]:
            issues.append(f"hooks.json error: {inst['hooks_error'].split(':', 1)[0]}" if inst["hooks_error"] else "hooks.json missing agy-gemini-bridge-guard")
        for fn, cond, err_msg in (("plugin.json", lambda o: bool(o.get("name")), "plugin.json invalid object"), ("mcp_config.json", lambda o: isinstance(o.get("mcpServers"), dict), "mcp_config.json missing mcpServers")):
            obj, err = guard_ops._read_json_obj(pdir / fn)
            if err is not None:
                issues.append(f"{fn} error: {err.split(':', 1)[0]}")
            elif obj is not None and cond(obj):
                ok_map[fn] = True
                if fn == "mcp_config.json" and _forced_eager(obj):
                    ok_map[fn] = False
                    issues.append("mcp_config.json forces eager=true")
                if fn == "plugin.json" and (p_ver := str(obj.get("version") or "")) != DX_OPS_VERSION:
                    ver_mis = True
                    issues.append(f"plugin version mismatch (mounted={p_ver or 'unknown'}, expected={DX_OPS_VERSION})")
            else:
                issues.append(err_msg)
        srv_ok, srv_err = _verify_mcp_server_import(pdir / "scripts/mcp_server.py")
        if not srv_ok and srv_err:
            issues.append(srv_err)
        if not sym_ssot:
            rp = repo_root / "plugins/agy-gemini-bridge"
            scripts = ("mcp_server.py", "agy_guard.py", *(("mcp_shim.py",) if (rp / "scripts/mcp_shim.py").is_file() and (pdir / "scripts/mcp_shim.py").is_file() else ()))
            hashes = {sn: {"repo_sha256": _file_sha256(rp / "scripts" / sn), "mounted_sha256": _file_sha256(pdir / "scripts" / sn)} for sn in scripts}
            if drifted := [sn for sn, h in hashes.items() if h["repo_sha256"] and h["mounted_sha256"] and h["repo_sha256"] != h["mounted_sha256"]]:
                issues.append(f"plugin script sha256 drift ({', '.join(drifted)}); re-run ./install.sh --force")

    p_st = "FAIL" if (p_broken or (p_exists and not (all(ok_map.values()) and srv_ok))) else ("WARN" if (not p_exists or ver_mis or drifted) else "PASS")
    plugin_chk = _chk("agy_plugin", "AGY Plugin & MCP", p_st, f"mounted (version={p_ver or 'unknown'}, plugin/mcp/hooks/mcp_server ok)" if p_st == "PASS" else "; ".join(issues), None if p_st == "PASS" else "./install.sh --force", plugin_dir=str(pdir), exists=p_exists, broken_symlink=p_broken, symlink_ssot=sym_ssot, version=p_ver, expected_version=DX_OPS_VERSION, version_mismatch=ver_mis, drifted_files=drifted, script_hashes=hashes, plugin_json_ok=ok_map["plugin.json"], mcp_config_ok=ok_map["mcp_config.json"], hooks_json_ok=ok_map["hooks.json"], mcp_server_ok=srv_ok)
    m_p, l_p = Path(sm["path"]), Path(sl["path"])
    m_ok, l_ok = (m_p / "SKILL.md").is_file(), (l_p / "SKILL.md").is_file()
    dual_mount = bool(m_ok and l_ok)
    skill_drift = False
    if dual_mount:
        try:
            same_target = m_p.resolve() == l_p.resolve()
        except OSError:
            same_target = False
        if not same_target:
            m_sha, l_sha = _file_sha256(m_p / "SKILL.md"), _file_sha256(l_p / "SKILL.md")
            skill_drift = bool(m_sha and l_sha and m_sha != l_sha)
    if skill_drift:
        sk = ("WARN", f"dual skill copies drifted ({m_p} != {l_p})", "./install.sh --force")
    elif m_ok or l_ok:
        sk = ("PASS", ", ".join(str(p) for p, ok in ((m_p, m_ok), (l_p, l_ok)) if ok), None)
    elif sm["broken"] or sl["broken"]:
        sk = ("FAIL", "skill symlink is broken", "./install.sh --force")
    else:
        sk = ("WARN", f"skill not linked at {m_p} or {l_p}", "agy-bridge setup")
    skill_chk = _chk("agy_skill", "AGY Skill", *sk, modern_path=str(m_p), modern_ok=m_ok, legacy_path=str(l_p), legacy_ok=l_ok, dual_skill_mount=dual_mount, skill_drift=skill_drift)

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

def _validate_policy_field(cfg: Mapping[str, Any], key: str, env_key: str, norm_fn: Any, default: str) -> Tuple[str, str, bool, Optional[str]]:
    val, src, ok, err = default, "default", True, None
    if (raw := cfg.get(key)) is not None:
        src = "guard.json"
        try:
            val = norm_fn(str(raw))
        except DxOpsError as exc:
            ok, err = False, str(exc)
    if key == "browser_policy" and guard_ops._env("AGY_BRIDGE_NO_LAUNCH").lower() in ("1", "true", "yes", "on"):
        return "existing-only", "env:AGY_BRIDGE_NO_LAUNCH", ok, err
    if ev := guard_ops._env(env_key):
        try:
            return norm_fn(ev), f"env:{env_key}", True, None
        except DxOpsError as exc:
            return val, src, False, str(exc)
    return val, src, ok, err

def _extract_slot_pool_counts(slot_status: Mapping[str, Any], *, max_tabs: int, default_max_heavy: Optional[int] = None) -> Tuple[int, int, int, int]:
    eff_tabs, legacy = _safe_int(slot_status.get("max_slots") or max_tabs, max_tabs), bool(slot_status.get("legacy_lock_held"))
    fb_heavy = int(default_max_heavy) if default_max_heavy is not None else autopilot.resolve_max_heavy_tabs(max_slots=eff_tabs)
    eff_mh = _safe_int(rmh, fb_heavy) if (rmh := slot_status.get("max_heavy_slots")) is not None else fb_heavy
    return (eff_tabs if legacy else _safe_int(slot_status.get("busy_slots") or 0, 0)), eff_tabs, (eff_mh if legacy else _safe_int(slot_status.get("heavy_busy_slots") or 0, 0)), eff_mh

def _check_guard_config(*, workspace: Optional[str], repo_root: Path, bridge_root: Optional[Path] = None) -> Dict[str, Any]:
    cfg = guard_ops._read_guard_config_state()
    raw_cfg = cfg.get("guard_config_data") if isinstance(cfg.get("guard_config_data"), dict) else {}
    eff_pol, pol_src, pol_ok, pol_err = _validate_policy_field(raw_cfg, "browser_policy", "AGY_BRIDGE_BROWSER_POLICY", lambda v: normalize_browser_policy(v, allow_auto=False), "existing-first")
    eff_sens, sens_src, sens_ok, sens_err = _validate_policy_field(raw_cfg, "trigger_sensitivity", "AGY_BRIDGE_TRIGGER_SENSITIVITY", normalize_trigger_sensitivity, DEFAULT_TRIGGER_SENSITIVITY)
    auto_warm, max_tabs, max_heavy = (bool(cfg["auto_warm_daemon"]) if pol_ok else False), int(cfg["max_parallel_tabs"]), int(cfg["max_heavy_tabs"])
    slots = autopilot.get_browser_slot_pool_status(bridge_root=bridge_root, max_slots=max_tabs, **({"max_heavy_slots": max_heavy} if guard_ops._supports_kw(autopilot.get_browser_slot_pool_status, "max_heavy_slots") else {}))
    busy, eff_tabs, h_busy, eff_mh = _extract_slot_pool_counts(slots, max_tabs=max_tabs, default_max_heavy=max_heavy)
    conc = f"parallel_tabs={eff_tabs} (busy={busy}/{eff_tabs}, heavy={h_busy}/{eff_mh}), max_bg_jobs={cfg['max_concurrent_bg_jobs']}, launch_pace={cfg['launch_pace_seconds']}s"

    hook_ms, hook_ok, trig_ready = None, False, False
    with contextlib.suppress(Exception):
        fn = guard_ops._load_guard_module(repo_root).classify_prompt_intent
        t0 = time.perf_counter()
        pres = fn("fix typo on line 1", **({"sensitivity": eff_sens} if guard_ops._supports_kw(fn, "sensitivity") else {}))
        hook_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        hook_ok, trig_ready = hook_ms < 15.0, isinstance(pres, dict) and "tier" in pres and "would_nudge" in pres

    valid, hp = bool(cfg["guard_config_valid"] and pol_ok and sens_ok), (f", hook={hook_ms}ms" if hook_ms is not None else "")
    tail = f"browser_policy={eff_pol}, sensitivity={eff_sens}, auto_warm_daemon={auto_warm}, {conc}{hp}"
    if not valid:
        st, det, rem = "FAIL", f"Invalid guard.json: {cfg.get('guard_config_error') or pol_err or sens_err}", "Inspect ~/.config/agy-gemini-bridge/guard.json or run `agy-bridge setup --force`"
    elif not cfg["guard_config_exists"]:
        st, det, rem = "WARN", f"guard.json missing (defaults: mode={cfg['effective_mode']}, {tail})", "agy-bridge setup"
    else:
        st, det, rem = "PASS", f"mode={cfg['effective_mode']} ({cfg['config_source']}), {tail}", None
    return _chk("guard_config", "Guard Config", st, det, rem, guard_config_path=cfg["guard_config_path"], exists=cfg["guard_config_exists"], valid=valid, mode=cfg["effective_mode"], mode_source=cfg["config_source"], browser_policy=eff_pol, policy_source=pol_src, trigger_sensitivity=eff_sens, sensitivity_source=sens_src, trigger_classifier_ready=trig_ready, auto_warm_daemon=auto_warm, existing_attached_bg_dispatch=bool(cfg.get("existing_attached_bg_dispatch", False)), **{k: cfg.get(k) for k in _GC_PASSTHROUGH}, browser_slot_pool=slots, hook_latency_ms=hook_ms, hook_latency_under_15ms=hook_ok if hook_ms is not None else None)

def _check_browser_and_optional_channels(*, cdp_url: Optional[str] = None, bridge_root: Optional[Path] = None) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    target_cdp = cdp_url or web_relay.DEFAULT_CDP_URL
    b = web_relay.browser_status(cdp_url=target_cdp)
    ec, hb, hs, dtp, ego = (b.get(k) or {} for k in (*_BR_KEYS, "ego_browser"))
    pw, cdp_ok, auth_req = bool(b.get("playwright_available")), bool(b.get("cdp_reachable")), bool(b.get("authorization_required"))
    h_inst, h_alive = bool(hb.get("executable") or hs.get("installed")), bool(hs.get("daemon_alive"))
    h_ready = bool(hs["ready_for_relay"] if "ready_for_relay" in hs else (hs.get("browser_ready") or (h_alive and hs.get("chrome_running") and not hs.get("permission_blocked"))))
    ego_ok, llm_ok, rclone_bin = bool(ego.get("executable")), _probe_tcp_loopback(11435, timeout=0.2), _probe_rclone()
    mp = guard_ops.build_multi_pool_info(load_guard_config_normalized(guard_ops.guard_config_path(), env=os.environ), local_ok=llm_ok, count_key="web_accounts_count", api_state_mode="state")
    slots = autopilot.get_browser_slot_pool_status(bridge_root=bridge_root)
    busy, max_t, h_busy, max_h = _extract_slot_pool_counts(slots, max_tabs=int(slots.get("max_slots") or 6))
    parts = [f"browser-harness={'ready' if h_ready else ('installed' if h_inst else 'absent')}", f"parallel_tabs={max_t} (busy={busy}/{max_t}, heavy={h_busy}/{max_h})", f"DevToolsActivePort={'present' if dtp.get('exists') else 'absent'} ({ec.get('state') or 'none'})", f"cdp={'reachable' if cdp_ok else 'unreachable'}", f"playwright={'ok' if pw else 'absent'}"]
    if auth_req or (bool(hs.get("needs_connect")) and not h_ready):
        br_st, br_rem = "WARN", "agy-bridge browser connect --wait-allow 60" if (h_inst or h_alive) else "Click Allow in Chrome when connecting, or run `agy-bridge browser start` (isolated :9222 profile without repeated Allow prompts)"
    elif h_ready or cdp_ok:
        br_st, br_rem = "PASS", None
    elif not h_inst and not pw:
        br_st, br_rem = "WARN", "Install Playwright (`pip install playwright`) or browser-harness, then enable chrome://inspect/#remote-debugging (reuse existing Chrome) or run `agy-bridge browser start` (isolated :9222 profile)."
    else:
        br_st, br_rem = "WARN", "To reuse existing Chrome 147+, enable chrome://inspect/#remote-debugging; or launch an isolated profile with `agy-bridge browser start`."
    br_chk = _chk("browser_channels", "Browser Channels", br_st, "; ".join(parts), br_rem, cdp_url=target_cdp, cdp_reachable=cdp_ok, authorization_required=auth_req, **{k: (b.get(k) or {}) for k in _BR_KEYS}, browser_harness_ready=h_ready, playwright_available=pw, browser_slot_pool=slots, recommended_action=b.get("recommended_action"))
    opt_det = f"ego-browser={'ok' if ego_ok else 'absent'}, local:11435={'up' if llm_ok else 'off'}, web_accounts={mp['web_accounts_count']}, http_api={mp['api_pool_state']}, rclone={'ok' if rclone_bin else 'absent'} (all optional for existing-Chrome Web Gemini)"
    opt_chk = _chk("optional_channels", "Optional Channels", "PASS" if (ego_ok or llm_ok or rclone_bin or mp["api_pool_state"] == "ready") else "SKIP", opt_det, ego_browser_executable=ego_ok, local_llm_11435=llm_ok, rclone_available=bool(rclone_bin), rclone_path=rclone_bin, multi_pool=mp)
    return br_chk, opt_chk, b

def detect_host_capability_profile(platform_name=None, *, port_probe=None, models_probe=None, ego_probe=None, cfg=None, env=None):
    """Read-only host defaults, with injectable platform, executable, TCP and /v1/models probes."""
    from pool_router import detect_host_capability_profile as detect
    return detect(platform_name, cfg=load_guard_config_file(guard_ops.guard_config_path()) if cfg is None else cfg,
                  env=env, port_probe=port_probe or _probe_tcp_loopback, models_probe=models_probe, ego_probe=ego_probe)

def _check_host_profile(profile: Dict[str, Any]) -> Dict[str, Any]:
    from pool_router import _scrub_url_credentials
    detail = (f"{profile['metrics_scope']}: browser preference {', '.join(profile['browser_order'])}; "
              f"local={_scrub_url_credentials(profile['local_llm_url'])} ({profile['local_llm_source']})")
    return _chk("host_capability_profile", "Host profile", "PASS", detail, **profile)

class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl): return None

def _resolve_urllib_proxies() -> Tuple[Dict[str, str], Dict[str, str], Optional[str]]:
    env_sum = {v: redact_proxy_credentials(val) for v in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy") if (val := guard_ops._env(v))}
    proxies = dict(urllib.request.getproxies())
    with contextlib.suppress(ImportError):
        import network_profile  # type: ignore[import-not-found]
        if isinstance(routed := getattr(network_profile, "resolve_proxy_routing", lambda **_: None)(env=os.environ, route="gemini"), dict):
            for k in ("http", "https", "all"):
                if (rv := str(routed.get(k) or "").strip()) and k not in proxies:
                    proxies[k] = rv
    if (ap := str(proxies.get("all") or "").strip()).lower().startswith(("http://", "https://")):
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
    st, loc, cap, rl, rem, extra = None, None, False, False, None, {}
    try:
        with opener.open(req, timeout=max(0.5, float(timeout))) as resp:
            st = int(getattr(resp, "status", None) or resp.getcode() or 200)
        status, det = "PASS", f"GET {_GEMINI_PROBE_URL} -> HTTP {st}"
    except urllib.error.HTTPError as exc:
        st, raw_loc = int(exc.code), (exc.headers.get("Location") if exc.headers else None)
        loc, ll = (redact_proxy_credentials(raw_loc) if raw_loc else None), (raw_loc or "").lower()
        if st in (301, 302, 303, 307, 308):
            if any(h in ll for h in _CAPTCHA_HINTS):
                cap, status, det, rem = True, "FAIL", f"HTTP {st} -> Google CAPTCHA wall ({loc})", "Stop automation and resolve the challenge (/sorry/index) manually in your regular Chrome."
            elif "accounts.google.com" in ll or "gemini.google.com" in ll:
                status, det = "PASS", f"HTTP {st} -> {loc} (reachable, no CAPTCHA wall)"
            else:
                status, det, rem = "WARN", f"HTTP {st} -> unexpected redirect ({loc or 'no Location'})", "Check proxy routing to https://gemini.google.com/app."
        elif st == 429:
            rl, status, det, rem = True, "FAIL", "HTTP 429 Too Many Requests from gemini.google.com", "Google rate-limited requests (HTTP 429). Wait before retrying and respect the service limits."
        else:
            status, det, rem = "FAIL", redact_proxy_credentials(f"HTTP {st}: {exc.reason}"), "Verify network/proxy access to https://gemini.google.com/app."
    except Exception as exc:
        emsg = redact_proxy_credentials(f"{type(exc).__name__}: {exc}")
        status, det, rem, extra = "FAIL", f"Network probe failed{f' ({socks_note})' if socks_note else ''}: {emsg}", "Check HTTPS_PROXY / HTTP_PROXY / ALL_PROXY or internet connectivity to gemini.google.com.", {"error": emsg}
    return _chk("gemini_network", "Gemini Reachability", status, det, rem, offline=False, url=_GEMINI_PROBE_URL, http_status=st, location=loc, captcha_detected=cap, rate_limited=rl, proxies=p_env, **extra)

def format_doctor_human_summary(report: Dict[str, Any]) -> str:
    """Render an ASCII `[PASS]/[WARN]/[FAIL]/[SKIP]` checklist + copy-paste Next Steps."""
    lines = [f"agy-bridge doctor (v{report.get('version', DX_OPS_VERSION)})", f"Platform: {report.get('platform', sys.platform)} | Workspace: {report.get('workspace', '')}", "-" * 64]
    lines.extend(f"[{str(c.get('status', 'SKIP')).ljust(4)}] {str(c.get('label', c.get('id', ''))).ljust(20)} {redact_proxy_credentials(str(c.get('detail', '')))}" for c in report.get("checks", []))
    cnt = report.get("counts", {})
    lines.extend(["-" * 64, f"Overall: {report.get('overall_status', 'UNKNOWN')} (pass={cnt.get('PASS', 0)}, warn={cnt.get('WARN', 0)}, fail={cnt.get('FAIL', 0)}, skip={cnt.get('SKIP', 0)})"])
    if steps := report.get("next_steps") or []:
        lines.extend(["", "Next Steps:", *(f"  {i}. {redact_proxy_credentials(str(s))}" for i, s in enumerate(steps, 1))])
    return "\n".join(lines) + "\n"

_HOST_ACTIVATION_HINTS = {
    "opencode": "OpenCode V2: active live (or run `/reload` in open sessions) -> agy_bridge_offload + compaction",
    "pi": "Pi: run `/reload` or start a new `pi` session -> agy_bridge_offload + compaction",
    "omp": "omp: run `/reload` or start a new `omp` session -> agy_bridge_offload + compaction",
    "amp": "Amp: open a new session -> MCP `agy-gemini-bridge` + skill auto-loaded",
    "hermes": "Hermes: open a new session -> MCP `agy-gemini-bridge` + skill auto-loaded",
    "openclaw": "OpenClaw: skill auto-loaded from ~/.openclaw/skills/agy-gemini-bridge",
    "fx": "Vercel fx: skill auto-loaded from ~/.fx/skills/agy-gemini-bridge",
    "claude": "Claude Code: open a new session -> 4 lifecycle guard hooks active",
}


def format_setup_human_summary(report: Dict[str, Any]) -> str:
    """Render concise setup summary + host activation hints + embedded doctor report."""
    lines = [f"agy-bridge setup ({report.get('status', 'OK')}, v{report.get('version', DX_OPS_VERSION)})"]
    hosts_obj = report.get("hosts") or {}
    h_sel = hosts_obj.get("hosts_selected") or []
    h_res = hosts_obj.get("results") or {}
    hosts_summary = ", ".join(
        f"{h}({(h_res.get(h) or {}).get('action', 'ok')})" if h in h_res else h for h in h_sel
    ) if h_sel else "agy"
    for lbl, val in (
        ("mode", report.get("mode")),
        ("hosts_wired", hosts_summary),
        ("browser_policy", f"{report.get('browser_policy')} ({report.get('browser_policy_reason')})"),
        ("sensitivity", report.get("trigger_sensitivity", DEFAULT_TRIGGER_SENSITIVITY)),
        ("auto_warm", report.get("auto_warm_daemon")),
        ("bridge_root", report.get("bridge_root")),
        ("guard_config", report.get("guard_config_path")),
        ("first_smoke", report.get("next_smoke_command")),
    ):
        lines.append(f"  {lbl.ljust(15)}: {val}")
    if report.get("dry_run"):
        if links := (report.get("guard_install") or {}).get("links") or []:
            lines.extend(["  dry_run_links  :", *(f"    - [{x.get('action')}] {x.get('target')} -> {x.get('source')}" for x in links)])
        if report.get("force_hint"):
            lines.append(f"  force_hint     : {report.get('force_hint')}")
    else:
        act_hints = [_HOST_ACTIVATION_HINTS[h] for h in h_sel if h in _HOST_ACTIVATION_HINTS]
        if act_hints:
            lines.append("  activation     :")
            lines.extend(f"    - {hint}" for hint in act_hints)
            lines.append("    - Installed another agent later? Re-run: agy-bridge setup --hosts auto (or --hosts ultra)")
    lines.append("")
    if doc := report.get("doctor") or {}:
        lines.append(format_doctor_human_summary(doc).rstrip("\n"))
    return "\n".join(lines) + "\n"

def _has_script_arg(args: Sequence[str], name: str) -> bool:
    return any(a == name or a.endswith((f"/{name}", f"\\{name}")) for a in args)

def _check_stale_mcp_processes(repo_root: Path, *, proc_root: Optional[Path] = None, active_epoch_file: Optional[Path] = None) -> Dict[str, Any]:
    """Read-only scan of /proc for stale mcp_server.py processes (recognizing hot-reload mcp_shim.py)."""
    p_root, empty = (Path(proc_root) if proc_root is not None else Path("/proc")), {"stale_count": 0, "stale_pids": [], "running_count": 0, "shim_count": 0, "code_mtime": 0.0}
    if proc_root is None and not sys.platform.startswith("linux"):
        return _chk("stale_mcp", "Stale MCP Processes", "SKIP", f"procfs check skipped on {sys.platform}", **empty)
    btime = None
    if p_root.is_dir() and (p_root / "stat").is_file():
        with contextlib.suppress(OSError, ValueError, IndexError):
            btime = next((int(ln.split()[1]) for ln in (p_root / "stat").read_text(encoding="utf-8", errors="replace").splitlines() if ln.startswith("btime ")), None)
    if btime is None:
        return _chk("stale_mcp", "Stale MCP Processes", "SKIP", "procfs unavailable for stale MCP check", **empty)
    try:
        clk = float(os.sysconf("SC_CLK_TCK")) or 100.0
    except (AttributeError, ValueError, OSError):
        clk = 100.0
    mtimes = [float((repo_root / fn).stat().st_mtime) for fn in ("bridge.py", "autopilot.py") if (repo_root / fn).is_file()]
    code_mtime, self_pid, running, shims, stale = (max(mtimes) if mtimes else 0.0), os.getpid(), 0, 0, []
    with contextlib.suppress(OSError):
        for entry in os.scandir(p_root):
            if entry.name.isdigit() and (pid := int(entry.name)) != self_pid:
                pdir = Path(entry.path)
                with contextlib.suppress(OSError):
                    args = [p.decode("utf-8", errors="ignore").strip() for p in (pdir / "cmdline").read_bytes().split(b"\x00") if p]
                    if args and not any("pytest" in os.path.basename(a) for a in args):
                        if _has_script_arg(args, "mcp_shim.py"):
                            shims, running = shims + 1, running + 1
                        elif _has_script_arg(args, "mcp_server.py"):
                            running += 1
                            if (parsed := _parse_proc_stat_entry(str(pdir / "stat"))) and code_mtime > 0.0 and (float(btime) + float(int(parsed[2])) / clk) < code_mtime:
                                stale.append(pid)

    ep_ok, ep_id = False, None
    with contextlib.suppress(ImportError, OSError, ValueError):
        import mcp_worker, upgrade_ops  # noqa: E402
        ep_path = Path(active_epoch_file) if active_epoch_file is not None else upgrade_ops.resolve_xdg_paths()["active_epoch_path"]
        if isinstance(ep := mcp_worker.read_active_epoch(ep_path), dict):
            ep_id = str(ep.get("epoch_id") or "") or None
            if (sp := str(ep.get("sock_path") or "").strip()) and mcp_worker.ping_worker_sock(Path(sp), timeout=0.25):
                ep_ok = True
    stale.sort()
    common = dict(running_count=running, shim_count=shims, active_epoch_healthy=ep_ok, active_epoch_id=ep_id, code_mtime=code_mtime)
    if stale:
        return _chk("stale_mcp", "Stale MCP Processes", "WARN", f"{len(stale)} stale mcp_server.py session(s) running older code (pids: {', '.join(map(str, stale[:5]))})", "Restart AGY / MCP host sessions so running mcp_server.py processes reload updated bridge.py and autopilot.py.", stale_count=len(stale), stale_pids=stale, **common)
    ep_note = f"active_epoch={ep_id}" if ep_ok else ("worker=lazy_init" if ep_id is None else f"epoch={ep_id}")
    return _chk("stale_mcp", "Stale MCP Processes", "PASS", f"no stale MCP processes (hot-reload mcp_shim={shims}, {ep_note})" if shims > 0 else f"no stale mcp_server.py processes (running={running})", stale_count=0, stale_pids=[], **common)

ULTRA_PILOT_HOSTS = ("opencode", "pi", "omp", "amp", "hermes", "openclaw", "fx")
ALL_SUPPORTED_HOSTS = ("agy", "opencode", "pi", "omp", "claude", "amp", "hermes", "openclaw", "fx")
_HERMES_SEC_START = "# >>> agy-gemini-bridge-section"
_HERMES_SEC_END = "# <<< agy-gemini-bridge-section"
_HERMES_BLK_START = "  # >>> agy-gemini-bridge"
_HERMES_BLK_END = "  # <<< agy-gemini-bridge"


def _xdg_config_root() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    return Path(xdg).expanduser() if xdg else (guard_ops._home_dir() / ".config")


def _pi_agent_root() -> Path:
    custom = os.environ.get("PI_CONFIG_DIR", "").strip()
    if custom:
        p = Path(custom).expanduser()
        return p if p.name == "agent" else (p / "agent")
    return guard_ops._home_dir() / ".pi" / "agent"


def _opencode_plugin_target() -> Path:
    return _xdg_config_root() / "opencode" / "plugins" / "opencode-agy-bridge"


def _is_dir_linked(dst: Path, src: Path) -> bool:
    if dst.is_symlink():
        with contextlib.suppress(OSError):
            return dst.resolve() == src.resolve()
    if dst.is_dir() and (dst / ".agy_bridge_copy_source").is_file():
        return True
    return False


def _sync_dir_link(src: Path, dst: Path, *, host: str, dry_run: bool, force: bool, uninstall: bool) -> Dict[str, Any]:
    src = src.resolve()
    marker = dst / ".agy_bridge_copy_source"
    if uninstall:
        if not os.path.lexists(dst):
            return {"host": host, "action": "skip_absent", "target": str(dst)}
        if dst.is_dir() and not dst.is_symlink():
            if marker.is_file() or force:
                if not dry_run:
                    shutil.rmtree(dst)
                return {"host": host, "action": ("dry_run_remove_copy" if dry_run else "removed_copy"), "target": str(dst)}
            return {"host": host, "action": "skip_non_symlink", "target": str(dst)}
        if not dst.is_symlink():
            return {"host": host, "action": "skip_non_symlink", "target": str(dst)}
        with contextlib.suppress(OSError):
            if dst.resolve() != src and not force:
                return {"host": host, "action": "skip_foreign", "target": str(dst)}
        if not dry_run:
            dst.unlink()
        return {"host": host, "action": ("dry_run_unlink" if dry_run else "unlinked"), "target": str(dst)}
    if not src.is_dir():
        return {"host": host, "action": "skip_missing_source", "source": str(src)}
    if os.path.lexists(dst):
        if dst.is_symlink():
            with contextlib.suppress(OSError):
                if dst.resolve() == src:
                    return {"host": host, "action": "ok", "target": str(dst), "source": str(src)}
        elif dst.is_dir() and marker.is_file():
            with contextlib.suppress(OSError):
                if marker.read_text(encoding="utf-8").strip() == str(src) and not force:
                    return {"host": host, "action": "ok_copy", "target": str(dst), "source": str(src)}
        if not force:
            return {"host": host, "action": "conflict_skipped", "target": str(dst), "hint": "Pass --force to replace."}
        if not dry_run:
            if dst.is_symlink():
                dst.unlink()
            else:
                dst.rename(dst.with_name(f"{dst.name}.bak.{int(time.time())}"))
    if not dry_run:
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.symlink(str(src), str(dst))
        except OSError:
            shutil.copytree(str(src), str(dst))
            marker.write_text(str(src) + "\n", encoding="utf-8")
            return {"host": host, "action": "copied_fallback", "target": str(dst), "source": str(src)}
    return {"host": host, "action": ("dry_run_link" if dry_run else "linked"), "target": str(dst), "source": str(src)}


def _gui_safe_path_env() -> str:
    """Standard macOS GUI PATH including Homebrew and ~/.local/bin (minimal GUI apps omit these)."""
    home_bin = str(guard_ops._home_dir() / ".local/bin")
    return f"/opt/homebrew/bin:/usr/local/bin:{home_bin}:/usr/bin:/bin:/usr/sbin:/sbin"


def _mcp_server_entry(repo_root: Path) -> Dict[str, Any]:
    script_rel = "plugins/agy-gemini-bridge/scripts/mcp_server.py" if os.name == "nt" else "plugins/agy-gemini-bridge/scripts/mcp_shim.py"
    py_cmd = sys.executable if os.name == "nt" else "python3"
    env_map: Dict[str, str] = {"AGY_BRIDGE_REPO_ROOT": str(repo_root.resolve())}
    if sys.platform == "darwin":
        env_map["PATH"] = _gui_safe_path_env()
    return {
        "command": py_cmd,
        "args": ["-B", str((repo_root / script_rel).resolve())],
        "env": env_map,
    }


def _check_multi_host_integrations(repo_root: Path) -> Dict[str, Any]:
    """Read-only check for OpenCode, Pi, omp, Claude, Amp, Hermes, OpenClaw, and fx integrations."""
    home = guard_ops._home_dir()
    xdg = _xdg_config_root()
    skill_src = (repo_root / "skills/agy-gemini-bridge").resolve()
    pi_ext_src = (repo_root / "plugins/pi-agy-bridge").resolve()

    oc_dst = _opencode_plugin_target()
    oc_linked = _is_dir_linked(oc_dst, repo_root / "plugins/opencode-agy-bridge")
    oc_present = oc_dst.parent.parent.is_dir() or bool(shutil.which("opencode"))

    cl_cfg = home / ".claude/settings.json"
    cl_present = (home / ".claude").is_dir() or bool(shutil.which("claude"))
    cl_hooked = False
    if cl_cfg.is_file():
        with contextlib.suppress(OSError, UnicodeDecodeError):
            cl_hooked = "agy_guard.py" in cl_cfg.read_text(encoding="utf-8", errors="replace")

    pi_root = _pi_agent_root()
    pi_present = pi_root.parent.is_dir() or pi_root.is_dir() or bool(shutil.which("pi"))
    pi_linked = _is_dir_linked(pi_root / "extensions" / "agy-gemini-bridge", pi_ext_src)

    omp_present = (home / ".omp").is_dir() or bool(shutil.which("omp"))
    omp_linked = _is_dir_linked(home / ".omp/extensions/agy-gemini-bridge", pi_ext_src)

    amp_cfg = xdg / "amp/settings.json"
    amp_present = (xdg / "amp").is_dir() or bool(shutil.which("amp"))
    amp_wired = False
    if amp_cfg.is_file():
        with contextlib.suppress(OSError, ValueError):
            amp_data = json.loads(amp_cfg.read_text(encoding="utf-8"))
            amp_wired = isinstance(amp_data, dict) and isinstance(amp_data.get("amp.mcpServers"), dict) and "agy-gemini-bridge" in amp_data["amp.mcpServers"]

    her_cfg = home / ".hermes/config.yaml"
    her_present = (home / ".hermes").is_dir() or bool(shutil.which("hermes"))
    her_wired = False
    if her_cfg.is_file():
        with contextlib.suppress(OSError, UnicodeDecodeError):
            her_wired = "agy-gemini-bridge:" in her_cfg.read_text(encoding="utf-8", errors="replace")

    claw_present = (home / ".openclaw").is_dir() or bool(shutil.which("openclaw"))
    claw_linked = _is_dir_linked(home / ".openclaw/skills/agy-gemini-bridge", skill_src)

    fx_present = (home / ".fx").is_dir() or (xdg / "fx").is_dir() or bool(shutil.which("fx"))
    fx_linked = _is_dir_linked(home / ".fx/skills/agy-gemini-bridge", skill_src)

    specs = (
        ("opencode", oc_present, oc_linked, "linked", "unlinked"),
        ("claude", cl_present, cl_hooked, "hooked", "unhooked"),
        ("pi", pi_present, pi_linked, "linked", "unlinked"),
        ("omp", omp_present, omp_linked, "linked", "unlinked"),
        ("amp", amp_present, amp_wired, "mcp", "unwired"),
        ("hermes", her_present, her_wired, "mcp", "unwired"),
        ("openclaw", claw_present, claw_linked, "skill", "unlinked"),
        ("fx", fx_present, fx_linked, "skill", "unlinked"),
    )
    hosts_status: Dict[str, str] = {}
    parts: List[str] = []
    missing: List[str] = []
    for name, pres, ok, ok_lbl, miss_lbl in specs:
        st = ok_lbl if ok else (miss_lbl if pres else "absent")
        hosts_status[name] = st
        if pres or ok or name in ("opencode", "claude"):
            parts.append(f"{name}={st}")
        if pres and not ok:
            missing.append(name)
    if missing:
        return _chk("multi_host", "Multi-Host Hooks", "WARN", ", ".join(parts), f"Run `agy-bridge setup --hosts auto` to auto-wire: {', '.join(missing)}.", opencode_linked=oc_linked, claude_hooked=cl_hooked, hosts_status=hosts_status, missing_hosts=missing)
    return _chk("multi_host", "Multi-Host Hooks", "PASS", ", ".join(parts), opencode_linked=oc_linked, claude_hooked=cl_hooked, hosts_status=hosts_status, missing_hosts=[])


def detect_installed_hosts() -> List[str]:
    """Detect coding-agent hosts present on this machine (AGY, Claude, and all 7 Google AI Ultra pilot hosts)."""
    home = guard_ops._home_dir()
    xdg = _xdg_config_root()
    pi_root = _pi_agent_root()
    found = ["agy"]
    checks = (
        ("opencode", (xdg / "opencode").is_dir() or bool(shutil.which("opencode"))),
        ("pi", pi_root.parent.is_dir() or pi_root.is_dir() or bool(shutil.which("pi"))),
        ("omp", (home / ".omp").is_dir() or bool(shutil.which("omp"))),
        ("claude", (home / ".claude").is_dir() or bool(shutil.which("claude"))),
        ("amp", (xdg / "amp").is_dir() or bool(shutil.which("amp"))),
        ("hermes", (home / ".hermes").is_dir() or bool(shutil.which("hermes"))),
        ("openclaw", (home / ".openclaw").is_dir() or bool(shutil.which("openclaw"))),
        ("fx", (home / ".fx").is_dir() or (xdg / "fx").is_dir() or bool(shutil.which("fx"))),
    )
    for host, present in checks:
        if present:
            found.append(host)
    return found


def _resolve_target_hosts(hosts: str) -> List[str]:
    raw = str(hosts or "auto").strip().lower()
    if raw in ("", "auto"):
        return detect_installed_hosts()
    if raw == "all":
        return list(ALL_SUPPORTED_HOSTS)
    if raw == "ultra":
        return ["agy", *ULTRA_PILOT_HOSTS]
    out: List[str] = []
    for tok in raw.split(","):
        t = tok.strip().lower()
        if t == "ultra":
            for uh in ULTRA_PILOT_HOSTS:
                if uh not in out:
                    out.append(uh)
        elif t in ALL_SUPPORTED_HOSTS and t not in out:
            out.append(t)
    return out or ["agy"]


def _sync_opencode_plugin(repo_root: Path, *, dry_run: bool, force: bool, uninstall: bool) -> Dict[str, Any]:
    return _sync_dir_link(
        repo_root / "plugins/opencode-agy-bridge",
        _opencode_plugin_target(),
        host="opencode",
        dry_run=dry_run,
        force=force,
        uninstall=uninstall,
    )


def _sync_pi_host(repo_root: Path, *, dry_run: bool, force: bool, uninstall: bool) -> Dict[str, Any]:
    pi_root = _pi_agent_root()
    ext = _sync_dir_link(repo_root / "plugins/pi-agy-bridge", pi_root / "extensions/agy-gemini-bridge", host="pi", dry_run=dry_run, force=force, uninstall=uninstall)
    sk = _sync_dir_link(repo_root / "skills/agy-gemini-bridge", pi_root / "skills/agy-gemini-bridge", host="pi", dry_run=dry_run, force=force, uninstall=uninstall)
    return {**ext, "skill_action": sk.get("action"), "skill_target": sk.get("target")}


def _sync_omp_host(repo_root: Path, *, dry_run: bool, force: bool, uninstall: bool) -> Dict[str, Any]:
    home = guard_ops._home_dir()
    ext = _sync_dir_link(repo_root / "plugins/pi-agy-bridge", home / ".omp/extensions/agy-gemini-bridge", host="omp", dry_run=dry_run, force=force, uninstall=uninstall)
    sk = _sync_dir_link(repo_root / "skills/agy-gemini-bridge", home / ".omp/agent/skills/agy-gemini-bridge", host="omp", dry_run=dry_run, force=force, uninstall=uninstall)
    return {**ext, "skill_action": sk.get("action"), "skill_target": sk.get("target")}


def _sync_amp_host(repo_root: Path, *, dry_run: bool, force: bool, uninstall: bool) -> Dict[str, Any]:
    amp_dir = _xdg_config_root() / "amp"
    cfg_path = amp_dir / "settings.json"
    sk = _sync_dir_link(repo_root / "skills/agy-gemini-bridge", amp_dir / "skills/agy-gemini-bridge", host="amp", dry_run=dry_run, force=force, uninstall=uninstall)
    if uninstall:
        if not cfg_path.is_file():
            return {"host": "amp", "action": "skip_absent", "target": str(cfg_path), "skill_action": sk.get("action")}
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"host": "amp", "action": "skip_invalid_json", "target": str(cfg_path), "skill_action": sk.get("action")}
        if not isinstance(data, dict) or not isinstance(data.get("amp.mcpServers"), dict) or "agy-gemini-bridge" not in data["amp.mcpServers"]:
            return {"host": "amp", "action": "ok_absent", "target": str(cfg_path), "skill_action": sk.get("action")}
        if not dry_run:
            del data["amp.mcpServers"]["agy-gemini-bridge"]
            guard_ops._atomic_write_json(cfg_path, data)
        return {"host": "amp", "action": ("dry_run_unwired" if dry_run else "unwired"), "target": str(cfg_path), "skill_action": sk.get("action")}

    data: Dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                data = parsed
            else:
                return {"host": "amp", "action": "skip_non_object_json", "target": str(cfg_path), "skill_action": sk.get("action")}
        except (OSError, ValueError):
            return {"host": "amp", "action": "skip_invalid_json", "target": str(cfg_path), "skill_action": sk.get("action")}
    srvs = dict(data.get("amp.mcpServers")) if isinstance(data.get("amp.mcpServers"), dict) else {}
    entry = _mcp_server_entry(repo_root)
    if srvs.get("agy-gemini-bridge") == entry and not force:
        return {"host": "amp", "action": "ok", "target": str(cfg_path), "skill_action": sk.get("action")}
    if "agy-gemini-bridge" in srvs and not force:
        return {"host": "amp", "action": "ok", "target": str(cfg_path), "skill_action": sk.get("action")}
    if not dry_run:
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        if cfg_path.is_file():
            bak = cfg_path.with_name(f"{cfg_path.name}.bak.pre-agy-bridge")
            if not bak.exists():
                bak.write_bytes(cfg_path.read_bytes())
        srvs["agy-gemini-bridge"] = entry
        data["amp.mcpServers"] = srvs
        guard_ops._atomic_write_json(cfg_path, data)
    return {"host": "amp", "action": ("dry_run_mcp" if dry_run else "wired"), "target": str(cfg_path), "skill_action": sk.get("action")}


def _render_hermes_mcp_block(repo_root: Path) -> str:
    ent = _mcp_server_entry(repo_root)
    cmd_q = json.dumps(ent["command"])
    arg0_q = json.dumps(ent["args"][0])
    arg1_q = json.dumps(ent["args"][1])
    env_lines = [f"      {ek}: {json.dumps(ev)}" for ek, ev in ent["env"].items()]
    return "\n".join([
        _HERMES_BLK_START,
        "  agy-gemini-bridge:",
        f"    command: {cmd_q}",
        "    args:",
        f"      - {arg0_q}",
        f"      - {arg1_q}",
        "    env:",
        *env_lines,
        _HERMES_BLK_END,
    ])


def _strip_hermes_markers(text: str) -> Tuple[str, bool]:
    sec_re = re.compile(r"(?:\r?\n)?" + re.escape(_HERMES_SEC_START) + r".*?" + re.escape(_HERMES_SEC_END) + r"(?:\r?\n)?", re.S)
    new_t, n1 = sec_re.subn("\n", text)
    blk_re = re.compile(r"(?:\r?\n)?" + re.escape(_HERMES_BLK_START) + r".*?" + re.escape(_HERMES_BLK_END) + r"(?:\r?\n)?", re.S)
    new_t, n2 = blk_re.subn("\n", new_t)
    cleaned = re.sub(r"\n{3,}", "\n\n", new_t).lstrip("\n")
    if cleaned and not cleaned.endswith("\n"):
        cleaned += "\n"
    return cleaned, bool(n1 or n2)


def _sync_hermes_host(repo_root: Path, *, dry_run: bool, force: bool, uninstall: bool) -> Dict[str, Any]:
    her_dir = guard_ops._home_dir() / ".hermes"
    cfg_path = her_dir / "config.yaml"
    sk = _sync_dir_link(repo_root / "skills/agy-gemini-bridge", her_dir / "skills/agy-gemini-bridge", host="hermes", dry_run=dry_run, force=force, uninstall=uninstall)
    if uninstall:
        if not cfg_path.is_file():
            return {"host": "hermes", "action": "skip_absent", "target": str(cfg_path), "skill_action": sk.get("action")}
        raw_txt = cfg_path.read_text(encoding="utf-8", errors="replace")
        cleaned, changed = _strip_hermes_markers(raw_txt)
        if not changed:
            return {"host": "hermes", "action": "ok_absent", "target": str(cfg_path), "skill_action": sk.get("action")}
        if not dry_run:
            cfg_path.write_text(cleaned, encoding="utf-8")
        return {"host": "hermes", "action": ("dry_run_unwired" if dry_run else "unwired"), "target": str(cfg_path), "skill_action": sk.get("action")}

    existing = cfg_path.read_text(encoding="utf-8", errors="replace") if cfg_path.is_file() else ""
    if "agy-gemini-bridge:" in existing and not force:
        return {"host": "hermes", "action": "ok", "target": str(cfg_path), "skill_action": sk.get("action")}
    base_txt, _ = _strip_hermes_markers(existing) if (force and existing) else (existing, False)
    blk = _render_hermes_mcp_block(repo_root)
    if re.search(r"(?m)^mcp_servers\s*:\s*$", base_txt):
        updated = re.sub(r"(?m)^(mcp_servers\s*:\s*)$", r"\1\n" + blk.replace("\\", "\\\\"), base_txt, count=1)
        if not updated.endswith("\n"):
            updated += "\n"
    else:
        sep = "\n" if (base_txt and not base_txt.endswith("\n")) else ""
        updated = f"{base_txt}{sep}{_HERMES_SEC_START}\nmcp_servers:\n{blk}\n{_HERMES_SEC_END}\n"
    if not dry_run:
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        if cfg_path.is_file():
            bak = cfg_path.with_name(f"{cfg_path.name}.bak.pre-agy-bridge")
            if not bak.exists():
                bak.write_bytes(cfg_path.read_bytes())
        cfg_path.write_text(updated, encoding="utf-8")
    return {"host": "hermes", "action": ("dry_run_mcp" if dry_run else "wired"), "target": str(cfg_path), "skill_action": sk.get("action")}


def _sync_skill_host(repo_root: Path, host: str, dst: Path, *, dry_run: bool, force: bool, uninstall: bool) -> Dict[str, Any]:
    return _sync_dir_link(repo_root / "skills/agy-gemini-bridge", dst, host=host, dry_run=dry_run, force=force, uninstall=uninstall)


def _sync_claude_hooks(repo_root: Path, *, dry_run: bool, force: bool, uninstall: bool) -> Dict[str, Any]:
    cfg_path = guard_ops._home_dir() / ".claude/settings.json"
    guard_script = (repo_root / "plugins/agy-gemini-bridge/scripts/agy_guard.py").resolve()
    hook_specs = (
        ("PreToolUse", "Read"),
        ("PostToolUse", "Bash|Read"),
        ("UserPromptSubmit", None),
        ("Stop", None),
    )
    if uninstall:
        if not cfg_path.is_file():
            return {"host": "claude", "action": "skip_absent", "target": str(cfg_path)}
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"host": "claude", "action": "skip_invalid_json", "target": str(cfg_path)}
        if not isinstance(data, dict) or not isinstance(data.get("hooks"), dict):
            return {"host": "claude", "action": "ok_absent", "target": str(cfg_path)}
        removed = 0
        new_hooks: Dict[str, Any] = {}
        for ev_k, ev_list in data["hooks"].items():
            if not isinstance(ev_list, list):
                new_hooks[ev_k] = ev_list
                continue
            kept = []
            for entry in ev_list:
                s_ent = json.dumps(entry, ensure_ascii=False)
                if "agy_guard.py" in s_ent and "--platform claude" in s_ent:
                    removed += 1
                else:
                    kept.append(entry)
            if kept:
                new_hooks[ev_k] = kept
        if removed == 0:
            return {"host": "claude", "action": "ok_absent", "target": str(cfg_path)}
        if not dry_run:
            data["hooks"] = new_hooks
            guard_ops._atomic_write_json(cfg_path, data)
        return {"host": "claude", "action": ("dry_run_unhook" if dry_run else "unhooked"), "removed": removed, "target": str(cfg_path)}

    data: Dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                data = parsed
            else:
                return {"host": "claude", "action": "skip_non_object_json", "target": str(cfg_path)}
        except (OSError, ValueError):
            return {"host": "claude", "action": "skip_invalid_json", "target": str(cfg_path)}
    hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
    added = 0
    py_cmd = f'"{sys.executable}"' if os.name == "nt" else "python3"
    for ev_name, matcher in hook_specs:
        cmd = f"{py_cmd} -B {guard_script} --platform claude --event {ev_name}"
        entries = list(hooks.get(ev_name)) if isinstance(hooks.get(ev_name), list) else []
        already = any(isinstance(e, dict) and "agy_guard.py" in json.dumps(e, ensure_ascii=False) and f"--event {ev_name}" in json.dumps(e, ensure_ascii=False) for e in entries)
        if already and not force:
            hooks[ev_name] = entries
            continue
        if already and force:
            entries = [e for e in entries if not ("agy_guard.py" in json.dumps(e, ensure_ascii=False) and f"--event {ev_name}" in json.dumps(e, ensure_ascii=False))]
        new_entry: Dict[str, Any] = {"hooks": [{"type": "command", "command": cmd, "timeout": 3}]}
        if matcher:
            new_entry = {"matcher": matcher, **new_entry}
        entries.append(new_entry)
        hooks[ev_name] = entries
        added += 1
    if added == 0:
        return {"host": "claude", "action": "ok", "target": str(cfg_path)}
    if not dry_run:
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        if cfg_path.is_file():
            bak = cfg_path.with_name(f"{cfg_path.name}.bak.pre-agy-bridge")
            if not bak.exists():
                bak.write_bytes(cfg_path.read_bytes())
        data["hooks"] = hooks
        guard_ops._atomic_write_json(cfg_path, data)
    return {"host": "claude", "action": ("dry_run_hook" if dry_run else "hooked"), "added": added, "target": str(cfg_path)}


def sync_host_integrations(
    repo_root: Path, *, hosts: str = "auto", dry_run: bool = False, force: bool = False, uninstall: bool = False,
) -> Dict[str, Any]:
    """Idempotently wire or unwire AGY, Claude Code, and all 7 Google AI Ultra pilot hosts."""
    targets = _resolve_target_hosts(hosts)
    home = guard_ops._home_dir()
    results: Dict[str, Any] = {}
    if "opencode" in targets:
        results["opencode"] = _sync_opencode_plugin(repo_root, dry_run=dry_run, force=force, uninstall=uninstall)
    if "pi" in targets:
        results["pi"] = _sync_pi_host(repo_root, dry_run=dry_run, force=force, uninstall=uninstall)
    if "omp" in targets:
        results["omp"] = _sync_omp_host(repo_root, dry_run=dry_run, force=force, uninstall=uninstall)
    if "claude" in targets:
        results["claude"] = _sync_claude_hooks(repo_root, dry_run=dry_run, force=force, uninstall=uninstall)
    if "amp" in targets:
        results["amp"] = _sync_amp_host(repo_root, dry_run=dry_run, force=force, uninstall=uninstall)
    if "hermes" in targets:
        results["hermes"] = _sync_hermes_host(repo_root, dry_run=dry_run, force=force, uninstall=uninstall)
    if "openclaw" in targets:
        results["openclaw"] = _sync_skill_host(repo_root, "openclaw", home / ".openclaw/skills/agy-gemini-bridge", dry_run=dry_run, force=force, uninstall=uninstall)
    if "fx" in targets:
        results["fx"] = _sync_skill_host(repo_root, "fx", home / ".fx/skills/agy-gemini-bridge", dry_run=dry_run, force=force, uninstall=uninstall)
    return {"hosts_selected": targets, "results": results}


def classify_browser_relay_state(
    browser_status: Optional[Mapping[str, Any]],
    *,
    surface_snapshot: Optional[Mapping[str, Any]] = None,
    pending_jobs: int = 0,
) -> Dict[str, Any]:
    """Classify observed browser relay state strictly without inferring unobserved tab state."""
    if not isinstance(browser_status, Mapping) or not browser_status:
        return {"state": "unknown", "transport_reachable": False, "detail": "browser status unobserved", "remediation": ""}
    ec = browser_status.get("existing_chrome") if isinstance(browser_status.get("existing_chrome"), Mapping) else {}
    bh = browser_status.get("browser_harness_status") if isinstance(browser_status.get("browser_harness_status"), Mapping) else {}
    cdp_ok = bool(browser_status.get("cdp_reachable") or ec.get("reachable") or ec.get("state") in ("http_ok", "ws_available"))
    bh_ok = bool(bh.get("ready_for_relay") or bh.get("daemon_alive") or bh.get("usable"))
    ego_ok = bool(browser_status.get("ego_browser_available"))
    transport_ok = cdp_ok or bh_ok or ego_ok

    if int(pending_jobs or 0) > 0:
        return {"state": "reply_pending", "transport_reachable": transport_ok, "detail": f"{int(pending_jobs)} background bridge job(s) still running", "remediation": "Run `agy-bridge jobs status` or wait for completion."}

    if isinstance(surface_snapshot, Mapping) and surface_snapshot:
        if surface_snapshot.get("auth_error"):
            return {"state": "signed_out", "transport_reachable": transport_ok, "detail": "Gemini Web sign-in required", "remediation": get_error_remediation_hint("AUTH_ERROR")}
        active_surf = str(surface_snapshot.get("active_surface") or "").strip().lower()
        if active_surf == "task":
            return {"state": "wrong_surface", "transport_reachable": transport_ok, "detail": "Gemini composer is on Task surface instead of Chat", "remediation": get_error_remediation_hint("SURFACE_MISMATCH")}
        if transport_ok:
            return {"state": "ready", "transport_reachable": True, "detail": "browser transport reachable and Gemini Chat surface observed", "remediation": ""}

    if not transport_ok and (ec or bh or "cdp_reachable" in browser_status):
        return {"state": "tab_unavailable", "transport_reachable": False, "detail": "no attached Chrome tab, browser-harness, or ego-browser channel detected", "remediation": get_error_remediation_hint("TAB_UNAVAILABLE")}
    return {
        "state": "unknown",
        "transport_reachable": transport_ok,
        "detail": "browser transport reachable; Gemini tab surface unobserved" if transport_ok else "browser channel state unobserved",
        "remediation": "",
    }


_HARD_MCP_TOOL_CAP = 8


def _check_mcp_stdio_handshake(repo_root: Path, *, offline: bool = False, timeout: float = 5.0, max_tools: int = _HARD_MCP_TOOL_CAP) -> Dict[str, Any]:
    """Run a short-lived local stdio MCP handshake (initialize -> initialized -> tools/list) with zero tool calls."""
    if offline:
        return _chk("mcp_stdio_handshake", "MCP Stdio Handshake", "SKIP", "skipped in offline mode")
    srv = repo_root / "plugins" / "agy-gemini-bridge" / "scripts" / "mcp_server.py"
    if not srv.is_file():
        return _chk("mcp_stdio_handshake", "MCP Stdio Handshake", "SKIP", f"mcp_server.py not found under {repo_root}")
    eff_cap = min(_HARD_MCP_TOOL_CAP, max(1, int(max_tools or _HARD_MCP_TOOL_CAP)))
    eff_to = max(1.0, min(10.0, float(timeout or 5.0)))
    req_lines = "\n".join((
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "agy-bridge-doctor", "version": DX_OPS_VERSION}}}),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
    )) + "\n"
    proc = None
    t0 = time.monotonic()
    env = dict(os.environ, AGY_BRIDGE_DISABLE_HEALTH_KEEPWARM="1")
    try:
        proc = subprocess.Popen(
            [sys.executable, "-B", str(srv)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=str(repo_root),
            env=env,
        )
        stdout_s, _stderr_s = proc.communicate(input=req_lines, timeout=eff_to)
    except subprocess.TimeoutExpired:
        if proc is not None:
            with contextlib.suppress(Exception):
                proc.kill()
            with contextlib.suppress(Exception):
                proc.communicate(timeout=1.0)
        return _chk(
            "mcp_stdio_handshake",
            "MCP Stdio Handshake",
            "FAIL",
            f"mcp_server.py stdio handshake timed out after {eff_to:.1f}s",
            remediation="Inspect `python3 plugins/agy-gemini-bridge/scripts/mcp_server.py` startup latency.",
            timed_out=True,
        )
    except OSError as exc:
        return _chk("mcp_stdio_handshake", "MCP Stdio Handshake", "FAIL", f"failed to launch mcp_server.py: {type(exc).__name__}")
    finally:
        if proc is not None and proc.poll() is None:
            with contextlib.suppress(Exception):
                proc.kill()
            with contextlib.suppress(Exception):
                proc.wait(timeout=1.0)

    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
    rc = proc.returncode if proc is not None else -1
    if rc != 0:
        return _chk(
            "mcp_stdio_handshake",
            "MCP Stdio Handshake",
            "FAIL",
            f"mcp_server.py exited nonzero (rc={rc})",
            remediation="Run `agy-bridge lint` and verify plugins/agy-gemini-bridge/scripts/mcp_server.py.",
            exit_code=rc,
            elapsed_ms=elapsed_ms,
        )
    by_id: Dict[Any, Dict[str, Any]] = {}
    for ln in (stdout_s or "").splitlines():
        s = ln.strip()
        if not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            return _chk("mcp_stdio_handshake", "MCP Stdio Handshake", "FAIL", "malformed JSON-RPC line on stdout", elapsed_ms=elapsed_ms)
        if not isinstance(obj, dict) or "id" not in obj:
            continue
        rid = obj["id"]
        if not isinstance(rid, (int, str)) or isinstance(rid, bool):
            return _chk("mcp_stdio_handshake", "MCP Stdio Handshake", "FAIL", "invalid JSON-RPC response id type", elapsed_ms=elapsed_ms)
        if rid in by_id:
            return _chk("mcp_stdio_handshake", "MCP Stdio Handshake", "FAIL", f"duplicate JSON-RPC response id={rid}", elapsed_ms=elapsed_ms)
        by_id[rid] = obj

    r1, r2 = by_id.get(1), by_id.get(2)
    init_ok = isinstance(r1, dict) and "error" not in r1 and isinstance(r1.get("result"), dict) and "serverInfo" in r1["result"]
    tools_res = r2.get("result") if (isinstance(r2, dict) and "error" not in r2) else None
    raw_tools = tools_res.get("tools") if isinstance(tools_res, dict) and isinstance(tools_res.get("tools"), list) else None
    if not init_ok or raw_tools is None:
        return _chk(
            "mcp_stdio_handshake",
            "MCP Stdio Handshake",
            "FAIL",
            f"invalid stdio JSON-RPC handshake response (init_ok={init_ok})",
            remediation="Run `agy-bridge lint` and verify plugins/agy-gemini-bridge/scripts/mcp_server.py.",
            elapsed_ms=elapsed_ms,
        )
    if tools_res.get("nextCursor"):
        return _chk("mcp_stdio_handshake", "MCP Stdio Handshake", "FAIL", "unexpected tools/list pagination nextCursor exceeds single-page cap", elapsed_ms=elapsed_ms)
    names: List[str] = []
    seen_names = set()
    for t in raw_tools:
        if not isinstance(t, dict) or not isinstance(t.get("name"), str) or not t["name"].strip():
            return _chk("mcp_stdio_handshake", "MCP Stdio Handshake", "FAIL", "malformed tool entry in tools/list", elapsed_ms=elapsed_ms)
        nm = t["name"].strip()
        if nm in seen_names:
            return _chk("mcp_stdio_handshake", "MCP Stdio Handshake", "FAIL", f"duplicate tool name in tools/list: {nm}", elapsed_ms=elapsed_ms)
        seen_names.add(nm)
        names.append(nm)
    if len(names) > eff_cap:
        return _chk(
            "mcp_stdio_handshake",
            "MCP Stdio Handshake",
            "FAIL",
            f"MCP tool count {len(names)} exceeds cap <= {eff_cap}: {names}",
            remediation="Keep MCP tool surface <= 8 (MCP_TOOL_CAP).",
            tool_count=len(names),
            tools=names,
            elapsed_ms=elapsed_ms,
        )
    return _chk(
        "mcp_stdio_handshake",
        "MCP Stdio Handshake",
        "PASS",
        f"stdio initialize + tools/list OK ({len(names)}/{eff_cap} tools in {elapsed_ms}ms)",
        tool_count=len(names),
        tools=names,
        elapsed_ms=elapsed_ms,
    )


def _check_workspace_transport(*, bridge_root: Path, repo_root: Path) -> Dict[str, Any]:
    try:
        import agent_guard  # noqa: E402
        res = agent_guard.audit_workspace_transport(
            bridge_root=bridge_root,
            guard_cfg=load_guard_config_file(guard_ops.guard_config_path()),
            repo_root=repo_root,
        )
    except Exception as exc:
        return _chk("workspace_transport", "Workspace & Skills", "WARN", f"workspace_transport check unavailable: {exc}")
    return _chk(
        "workspace_transport",
        "Workspace & Skills",
        str(res.get("status") or "PASS"),
        str(res.get("detail") or ""),
        remediation=res.get("remediation"),
        **(res.get("data") or {}),
    )

def _check_gemini_app_optional(platform_name: Optional[str] = None) -> Dict[str, Any]:
    plat = platform_name if platform_name is not None else sys.platform
    if plat != "darwin":
        return _chk("gemini_app", "Gemini.app (Opt-in)", "SKIP", f"macOS only (platform={plat})", available=False, reason="unsupported_platform")
    try:
        import gemini_app_backend  # noqa: PLC0415
        st = gemini_app_backend.get_gemini_app_health(platform_name=plat, probe_ax=False)
    except Exception as exc:
        return _chk("gemini_app", "Gemini.app (Opt-in)", "WARN", f"probe unavailable: {type(exc).__name__}", "agy-bridge gemini-app check", available=False, reason="probe_error")
    reason = str(st.get("reason") or "unknown")
    if reason == "gemini_app_not_installed":
        return _chk("gemini_app", "Gemini.app (Opt-in)", "SKIP", "not installed (optional macOS Task Mode channel)", **st)
    if st.get("available"):
        return _chk("gemini_app", "Gemini.app (Opt-in)", "PASS", f"v{st.get('version')} helper ready (tested={st.get('version_tested')}, auto=false)", **st)
    rem = "agy-bridge gemini-app build-helper" if reason == "helper_not_built" else "agy-bridge gemini-app check"
    return _chk("gemini_app", "Gemini.app (Opt-in)", "WARN", f"v{st.get('version')} reason={reason} (auto=false)", rem, **st)

def run_doctor(*, offline: bool = False, workspace: Optional[str] = None, timeout: float = 5.0, cdp_url: Optional[str] = None, cli_root: Optional[str] = None, repo_root: Optional[Path] = None, discovery_snapshot: Optional[Path] = None, cold_discovery: bool = True, platform_name: Optional[str] = None) -> Dict[str, Any]:
    """Run strictly read-only environment, plugin, browser-channel, and network diagnostics."""
    root, ws, paths = guard_ops._resolve_repo_root(repo_root), workspace or os.getcwd(), guard_ops.inspect_bridge_paths(cli_root=cli_root)
    b_root = Path(paths["resolved_root"])
    chk_plugin, chk_skill, chk_agy = _check_plugin_and_skills(root, timeout=timeout)
    chk_br, chk_opt, raw_b = _check_browser_and_optional_channels(cdp_url=cdp_url, bridge_root=b_root)
    profile = detect_host_capability_profile(
        platform_name, ego_probe=lambda: chk_opt["data"]["ego_browser_executable"] and not raw_b.get("authorization_required"))
    profile["local_llm_url"] = redact_proxy_credentials(profile["local_llm_url"]).split("?")[0]
    profile["local_llm_fallback_urls"] = [redact_proxy_credentials(u).split("?")[0] for u in profile["local_llm_fallback_urls"]]
    if profile["local_llm_source"] == "omlx":
        chk_opt["data"]["multi_pool"]["local_llm_model"] = profile["local_llm_model"]
        chk_opt["data"]["local_llm_9999"] = True
        chk_opt["status"] = "PASS"
        chk_opt["detail"] += "; oMLX :9999 models available"
    checks = guard_ops.run_check_rows((
        _CheckRow("python", "Python >= 3.8", _check_python_version), _CheckRow("cli_path", "CLI on PATH", _check_cli_path),
        _CheckRow("agy_plugin", "AGY Plugin & MCP", lambda: chk_plugin), _CheckRow("stale_mcp", "Stale MCP Processes", lambda: _check_stale_mcp_processes(root)),
        _CheckRow("mcp_discovery", "MCP Discovery", lambda: _check_mcp_discovery(root, timeout=timeout, snapshot=discovery_snapshot, cold_discovery=cold_discovery)),
        _CheckRow("mcp_stdio_handshake", "MCP Stdio Handshake", lambda: _check_mcp_stdio_handshake(root, offline=offline, timeout=timeout)),
        _CheckRow("host_capability_profile", "Host Profile", lambda: _check_host_profile(profile)),
        _CheckRow("agy_skill", "AGY Skill", lambda: chk_skill), _CheckRow("agy_cli", "AGY CLI", lambda: chk_agy),
        _CheckRow("multi_host", "Multi-Host Hooks", lambda: _check_multi_host_integrations(root)),
        _CheckRow("guard_config", "Guard Config", lambda: _check_guard_config(workspace=ws, repo_root=root, bridge_root=b_root)),
        _CheckRow("browser_channels", "Browser Channels", lambda: chk_br), _CheckRow("optional_channels", "Optional Channels", lambda: chk_opt),
        _CheckRow("gemini_app", "Gemini.app (Opt-in)", lambda: _check_gemini_app_optional(platform_name)),
        _CheckRow("workspace_transport", "Workspace & Skills", lambda: _check_workspace_transport(bridge_root=b_root, repo_root=root)),
        _CheckRow("gemini_network", "Gemini Reachability", lambda: _check_gemini_network(offline=offline, timeout=timeout)),
    ))
    counts = {"PASS": 0, "WARN": 0, "FAIL": 0, "SKIP": 0}
    for c in checks:
        counts[st] = counts.get(st := str(c.get("status", "SKIP")), 0) + 1
    smoke_cmd = 'agy-bridge run "Reply with exactly: BRIDGE_OK"'
    steps = list(dict.fromkeys([*(str(c["remediation"]) for c in checks if c.get("remediation") and c.get("status") in ("FAIL", "WARN")), smoke_cmd]))
    relay_state = classify_browser_relay_state(raw_b)
    return {"status": "OK" if counts["FAIL"] == 0 else "ERROR", "overall_status": "FAIL" if counts["FAIL"] > 0 else ("WARN" if counts["WARN"] > 0 else "PASS"), "ok": counts["FAIL"] == 0, "command": "doctor", "version": DX_OPS_VERSION, "platform": profile["platform"], "host_capability_profile": profile, "workspace": ws, "offline": bool(offline), "bridge_root": paths["resolved_root"], "telemetry_dir": paths["telemetry_dir"], "counts": counts, "checks": checks, "checks_by_id": {c["id"]: c for c in checks}, "browser_status": raw_b, "relay_state": relay_state, "multi_pool": (chk_opt.get("data") or {}).get("multi_pool", {}), "next_smoke_command": smoke_cmd, "next_steps": steps}

def _detect_existing_chrome_or_harness(*, cdp_url: Optional[str] = None) -> Tuple[bool, str]:
    b = web_relay.browser_status(cdp_url=cdp_url or web_relay.DEFAULT_CDP_URL)
    ec, hs, hb, dtp = (b.get(k) or {} for k in ("existing_chrome", "browser_harness_status", "browser_harness", "host_devtools_active_port"))
    reasons = [r for cond, r in ((b.get("cdp_reachable") or ec.get("reachable"), "cdp_reachable"), (ec.get("state") in ("http_ok", "ws_available", "permission_blocked"), f"existing_chrome:{ec.get('state')}"), (dtp.get("exists"), "DevToolsActivePort"), (hs.get("daemon_alive") or hs.get("usable"), "browser-harness:active"), (not (hs.get("daemon_alive") or hs.get("usable")) and (hb.get("executable") or hs.get("installed")), "browser-harness:installed")) if cond]
    return (True, ", ".join(reasons)) if reasons else (False, "no existing Chrome or browser-harness detected")

_WAVE11_GUARD_DEFAULTS: Dict[str, Any] = {
    "default_everyday_model": "4 Hydrogen",
    "default_everyday_thinking": "High",
    "default_execution_model": "4 Hydrogen",
    "default_execution_thinking": "High",
    "default_heavy_model": "4 Neon",
    "default_heavy_thinking": "XHigh",
    "bridge_in_progress_ttl_s": 150,
    "zero_step_read_guard": False,
    "zero_step_extreme_deny_bytes": 122880,
    "zero_step_minified_avg_line_chars": 400,
    "context_handoff_soft_cap_tokens": 180000,
    "model_switch_guard": True,
    "compact_hook_nudges": True,
    "output_discipline_guard": True,
    "local_4b_triage_only": True,
    "wave10_holdout_pct": 0,
    "sidecar_idle_prefetch": False,
    "worker_cli_canary_enabled": False,
    "worker_cli_canary_lane": "swarm-review",
    "worker_cli_canary_workspace": "",
    "worker_cli_canary_allowed_paths": [],
    "worker_cli_canary_permission_scope": "",
    "sync_max_wait_s": 45.0,
}

def _patch_guard_json_fields(*, mode: str, browser_policy: str, auto_warm_daemon: bool, trigger_sensitivity: str = DEFAULT_TRIGGER_SENSITIVITY, force: bool, wave11_defaults: bool = False) -> Path:
    def _mut(u, _e):
        if force or "mode" not in u:
            u["mode"] = mode
        u.update({"browser_policy": browser_policy, "auto_warm_daemon": bool(auto_warm_daemon), "trigger_sensitivity": normalize_trigger_sensitivity(trigger_sensitivity), "reuse_existing_only": browser_policy == "existing-only"})
        if u.get("mode") != "off":
            for k in ("autopilot", "everyday_auto", "background_dispatch"):
                u.setdefault(k, True)
        if wave11_defaults or u.get("mode") == "hybrid":
            for wk, wv in _WAVE11_GUARD_DEFAULTS.items():
                if wk not in u or (force and not wk.startswith("worker_cli_canary_")
                                   and wk not in ("zero_step_read_guard", "wave10_holdout_pct", "sidecar_idle_prefetch")):
                    u[wk] = wv
    try:
        guard_ops._update_guard_config_json(_mut)
    except guard_ops.GuardOpsError as exc:
        raise DxOpsError(str(exc)) from exc
    return guard_ops.guard_config_path()

def run_setup(
    *, mode: str = "advisory", browser_policy: str = "auto", trigger_sensitivity: str = DEFAULT_TRIGGER_SENSITIVITY,
    with_drive: bool = False, legacy_skill: bool = False, offline: bool = False, dry_run: bool = False,
    force: bool = False, workspace: Optional[str] = None, cli_root: Optional[str] = None, repo_root: Optional[Path] = None,
    hosts: str = "auto", wave11_defaults: bool = False, platform_name: Optional[str] = None,
) -> Dict[str, Any]:
    """Idempotently set up CLI symlinks/plugin/skills/guard.json/local bus and run doctor."""
    if (mc := str(mode or "advisory").strip().lower()) not in guard_ops.VALID_MODES:
        raise DxOpsError(f"Invalid guard mode {mode!r}; expected one of: {', '.join(guard_ops.VALID_MODES)}.")
    sens_clean, req_pol = normalize_trigger_sensitivity(trigger_sensitivity), normalize_browser_policy(browser_policy, allow_auto=True)
    if req_pol == "auto":
        raw = load_guard_config_file(guard_ops.guard_config_path())
        configured = guard_ops._env("AGY_BRIDGE_BROWSER_POLICY") or str(raw.get("browser_policy") or "").strip()
        if configured and configured.lower() != "auto":
            res_pol, pol_reason = autopilot.resolve_browser_policy(cfg=raw), "existing setting"
        # Probe the candidate policy, not a library default that could itself be existing-only.
        elif (autopilot.effective_no_launch(cfg={**raw, "browser_policy": "existing-first"})
              or raw.get("no_launch") is True or raw.get("reuse_existing_only") is True):
            res_pol, pol_reason = "existing-only", "auto -> existing-only (no-launch)"
        else:
            found_ex, det_r = _detect_existing_chrome_or_harness()
            res_pol = "existing-only" if found_ex else "existing-first"
            pol_reason = f"auto -> {res_pol} ({det_r})"
            if str(platform_name or sys.platform).lower() in ("darwin", "macos") and web_relay.is_ego_browser_available():
                pol_reason += "; macOS ego-browser fallback " + ("disabled by existing-only" if found_ex else "available")
    else:
        res_pol, pol_reason = req_pol, "explicit"
    auto_warm, root = res_pol == "warm-pool" and mc != "off", guard_ops._resolve_repo_root(repo_root)
    b_root = Path(guard_ops.inspect_bridge_paths(cli_root=cli_root)["resolved_root"])
    if dry_run:
        bus_res: Dict[str, Any] = {"bridge_root": str(b_root), "action": "dry_run", "synced": False}
    else:
        import bridge  # noqa: E402
        bus_res = bridge.cmd_init(argparse.Namespace(bridge_root=str(b_root), remote=None, no_sync=not with_drive, force=False))

    ikw: Dict[str, Any] = {"mode": mc, "legacy_skill": bool(legacy_skill), "force": bool(force), "dry_run": bool(dry_run), "workspace": workspace, "repo_root": root, "warm_daemon": auto_warm, "browser_policy": res_pol, "trigger_sensitivity": sens_clean}
    need_force, force_hint = False, None
    env_upd = {"AGY_BRIDGE_BROWSER_POLICY": res_pol, **({} if auto_warm else {"AGY_BRIDGE_AUTO_WARM": "0"}), **({"AGY_BRIDGE_NO_LAUNCH": "1"} if res_pol == "existing-only" else {})}
    with guard_ops._temp_env(**env_upd):
        try:
            guard_res = guard_ops.guard_install(**ikw)
        except guard_ops.GuardOpsError as exc:
            if dry_run and not force and ("already exists" in (msg := str(exc)) or "--force" in msg):
                need_force, force_hint = True, "Existing non-repo symlink/file detected; pass --force to back up and replace."
                guard_res = guard_ops.guard_install(**{**ikw, "force": True})
            else:
                raise DxOpsError(str(exc)) from exc

    host_res = sync_host_integrations(root, hosts=hosts, dry_run=dry_run, force=force, uninstall=False)
    cfg_path = guard_ops.guard_config_path() if dry_run else _patch_guard_json_fields(mode=mc, browser_policy=res_pol, auto_warm_daemon=auto_warm, trigger_sensitivity=sens_clean, force=force, wave11_defaults=bool(wave11_defaults))
    doctor = run_doctor(offline=offline, workspace=workspace, cli_root=str(b_root), repo_root=root,
                        cold_discovery=False, platform_name=platform_name)
    return {"status": "OK" if (dry_run and need_force) else ("DRY_RUN" if dry_run else "OK"), "command": "setup", "version": DX_OPS_VERSION, "dry_run": bool(dry_run), "would_require_force": need_force, "force_hint": force_hint, "mode": mc, "browser_policy": res_pol, "browser_policy_reason": pol_reason, "trigger_sensitivity": sens_clean, "auto_warm_daemon": auto_warm, "with_drive": bool(with_drive), "wave11_defaults": bool(wave11_defaults or mc == "hybrid"), "hosts": host_res, "bridge_root": str(b_root), "guard_config_path": str(cfg_path), "bus": bus_res, "guard_install": guard_res, "doctor": doctor, "host_capability_profile": doctor["host_capability_profile"], "next_smoke_command": 'agy-bridge run "Reply with exactly: BRIDGE_OK"'}

_DX_CLI_SPECS = (
    ("setup", "One-command zero-friction setup: links plugin/skills, auto-wires detected hosts, configures guard.json, initializes local bus, and runs doctor", (("--mode", guard_ops.VALID_MODES, "advisory"), ("--browser-policy", SETUP_BROWSER_POLICIES, "auto"), ("--trigger-sensitivity", VALID_TRIGGER_SENSITIVITIES, DEFAULT_TRIGGER_SENSITIVITY), ("--hosts", str, "auto"), "--wave11-defaults", "--with-drive", "--legacy-skill", "--offline", "--dry-run", "--force", "--workspace", "--json")),
    ("doctor", "Read-only diagnostics for Python, CLI, AGY/OpenCode/Claude hooks, guard.json, browser channels, and Gemini reachability", ("--offline", "--workspace", ("--timeout", float, 5.0), "--cdp-url", ("--discovery-snapshot", Path), "--json")),
)

def register_dx_subparsers(subparsers: Any, parents: Optional[Sequence[argparse.ArgumentParser]] = None) -> None:
    """Register top-level `setup` and `doctor` subcommands on bridge.py parser."""
    cp = list(parents or [])
    for cmd, help_txt, opts in _DX_CLI_SPECS:
        guard_ops._add_opts(subparsers.add_parser(cmd, parents=cp, help=help_txt), opts)

def dispatch_dx_args(args: argparse.Namespace) -> Dict[str, Any]:
    """Dispatch `setup` / `doctor` args and attach `human_summary` unless `--json`."""
    subcmd, want_json, cli_root = getattr(args, "subcommand", None), bool(getattr(args, "json", False)), getattr(args, "bridge_root", None)
    if subcmd == "setup":
        res, fmt = run_setup(mode=args.mode, browser_policy=args.browser_policy, trigger_sensitivity=args.trigger_sensitivity, with_drive=bool(args.with_drive), legacy_skill=bool(args.legacy_skill), offline=bool(args.offline), dry_run=bool(args.dry_run), force=bool(args.force), workspace=args.workspace, cli_root=cli_root, hosts=str(getattr(args, "hosts", "auto") or "auto"), wave11_defaults=bool(getattr(args, "wave11_defaults", False))), format_setup_human_summary
    elif subcmd == "doctor":
        res, fmt = run_doctor(offline=bool(args.offline), workspace=args.workspace, timeout=float(args.timeout), cdp_url=args.cdp_url, cli_root=cli_root, discovery_snapshot=getattr(args, "discovery_snapshot", None)), format_doctor_human_summary
    else:
        raise DxOpsError(f"Unknown dx subcommand: {subcmd!r}")
    if not want_json:
        res["human_summary"] = fmt(res)
    return res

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
