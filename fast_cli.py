#!/usr/bin/env python3
"""Zero-heavy-import CLI fast-path and warm UDS worker dispatcher for agy-bridge."""
from __future__ import annotations

import os, sys

_VERSION = "3.2.0"
_FAST_SUBCOMMANDS = frozenset("help version --version presets lint gc eval-context upgrade patch-apply factory land doctor setup pools guard status stats usage ask digest jobs fanout swarm-brief sidecar gateway collab".split())
_HELP_TEXT = (
    "usage: agy-bridge [-h] [--bridge-root BRIDGE_ROOT] [--remote REMOTE] [--no-sync]\n"
    "  subcommands: init status unlock pack relay run ask digest fanout swarm-brief daemon sync-worker github-pull handoff usage autopilot jobs submit pull-doc collect stats browser watch analytics mount umount presets pools guard setup doctor upgrade patch-apply factory land lint gc eval-context sidecar gateway collab\n"
    "Cross-platform (macOS/Linux) AGY <-> Gemini relay & token-reduction bridge\n"
)
_T, _N, _F = {"action": "store_true", "default": False}, {"default": None}, {"dest": "files", "action": "append", "nargs": "+", "default": None}
_UDS_VERBS = frozenset(("ask", "digest", "jobs", "fanout", "swarm-brief"))
_CMD_SPECS = {
    "presets": (("--json", _T),), "pools": (("--json", _T),), "status": (), "stats": (),
    "usage": (("--days", {"type": int, "default": 14}), ("--hours", {"type": float, "default": None}), ("--window", _N), ("--today", _T), ("--since", _N), ("--until", _N), ("--show-cost", _T), ("--include-synthetic", _T), ("--include-uncollected", _T), ("--model", _N), ("--channel", _N), ("--task-type", _N), ("--json", _T)),
    "gc": (("--archive-days", {"type": float, "default": 7.0}), ("--compact-telemetry", _T), ("--dry-run", _T), ("--json", _T)),
    "upgrade": (("--dry-run", _T), ("--skip-pull", _T), ("--json", _T)),
    "patch-apply": (("patch_file", {}), ("--repo", {"default": "."}), ("--base", _N), ("--dry-run", _T), ("--json", _T)),
    "factory": (("--spec", {"required": True}), ("--repo", {"default": "."}), ("--dry-run", _T), ("--json", _T)),
    "land": (("task_ids", {"nargs": "+"}), ("--repo", {"default": "."}), ("--verify-cmd", _N), ("--dry-run", _T), ("--json", _T)),
    "ask": (("prompt", {"nargs": "?", "default": None}), ("-f", _F), ("--files", _F), ("--diff", _T), ("--bg", {"dest": "bg", **_T}), ("--background", {"dest": "bg", **_T}), ("--preset", _N), ("--model", _N), ("--thinking", _N), ("--timeout", {"type": int, "default": None}), ("--project", _N), ("--type", {"dest": "task_type", "default": None}), ("--mode", _N), ("--transport", _N), ("--compact", {"dest": "compact", "action": "store_true", "default": None}), ("--no-compact", {"dest": "compact", "action": "store_false"}), ("--full-stdout", _T), ("--no-cache", _T)),
    "digest": (("files", {"nargs": "+"}), ("--bg", _T), ("--refresh", _T), ("--project", _N), ("--model", _N), ("--timeout", {"type": int, "default": None})),
    "jobs": (("action", {"nargs": "?", "default": "list", "choices": ("list", "status", "wait", "cancel", "handoff")}), ("job_ids", {"nargs": "*"}), ("--job-id", _N), ("--status", {"dest": "status_filter", "default": None}), ("--limit", {"type": int, "default": 20}), ("--timeout", {"type": float, "default": 120.0}), ("--wait-mode", {"default": "all", "choices": ("any", "all")}), ("--include-result", {"dest": "include_full_text", **_T}), ("--include-full-text", {"dest": "include_full_text", **_T})),
    "fanout": (("--specs", {"required": True}), ("--concurrency", {"type": int, "default": 2}), ("--model", _N), ("--preset", _N), ("--project", _N), ("--timeout", {"type": int, "default": 180})),
    "swarm-brief": (("-f", _F), ("--files", _F), ("--specs", _N), ("--prompt", _N), ("--model", _N), ("--preset", _N), ("--project", _N), ("--timeout", {"type": int, "default": 180})),
}
_MOD_CMDS = {"upgrade": ("upgrade_ops", "cmd_upgrade"), "patch-apply": ("patch_applier", "cmd_patch_apply"), "factory": ("patch_factory", "cmd_factory"), "land": ("patch_factory", "cmd_land")}
def _fallback_bridge(argv) -> int:
    if "site" not in sys.modules:
        import site
        site.main()
    import bridge
    return int(bridge.main(list(argv)))
def _read_json_obj(path, default):
    import contextlib, json
    with contextlib.suppress(OSError, ValueError, TypeError):
        if path.is_file() and isinstance((d := json.loads(path.read_text(encoding="utf-8"))), dict):
            return d
    return dict(default)

def _flatten_csv(raw):
    return [x.strip() for g in (raw or ()) for it in (g if isinstance(g, (list, tuple)) else (g,)) for x in str(it).split(",") if x.strip()]
def _read_piped_stdin() -> str:
    import contextlib, stat
    if sys.stdin is None or sys.stdin.isatty():
        return ""
    if hasattr(sys.stdin, "getvalue"):
        return sys.stdin.read()
    with contextlib.suppress(OSError, ValueError):
        st = os.fstat(sys.stdin.fileno())
        return sys.stdin.read() if (stat.S_ISFIFO(st.st_mode) or (stat.S_ISREG(st.st_mode) and st.st_size > 0)) else ""
    return ""
def _uds_call(op: str, params: dict, *, no_uds: bool = False, timeout=None):
    import contextlib, json, socket
    from pathlib import Path
    from _bridge_util import uds_read_frame, uds_write_frame
    if no_uds or os.environ.get("AGY_BRIDGE_NO_UDS", "").strip() == "1":
        return False, None
    rt = os.environ.get("AGY_BRIDGE_RUNTIME_DIR") or os.path.join(os.environ.get("XDG_RUNTIME_DIR") or "/tmp", f"agy-bridge-{os.getuid() if hasattr(os, 'getuid') else 0}")
    sp = str(_read_json_obj(Path(os.environ.get("AGY_MCP_ACTIVE_EPOCH_FILE") or os.path.join(rt, "active_epoch.json")), {}).get("sock_path") or "").strip()
    if not sp or not os.path.exists(sp):
        return False, None
    ctx = {"cwd": os.getcwd(), "env": {k: os.environ[k] for k in ("ANTIGRAVITY_SOURCE_METADATA", "ANTIGRAVITY_CONVERSATION_ID", "HOME", "AGY_BRIDGE_ROOT", "AGY_GEMINI_BRIDGE_ROOT") if k in os.environ}, "caller_agy_pid": os.getppid()}
    with contextlib.suppress(OSError, ValueError, json.JSONDecodeError), socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(max(0.2, float(timeout if timeout is not None else (os.environ.get("AGY_MCP_UDS_TIMEOUT") or "300.0"))))
        s.connect(sp)
        uds_write_frame(s, {"shim_proto": 1, "control": op, "id": 1, "params": params, "context": ctx})
        if isinstance((rep := uds_read_frame(s)), dict):
            if isinstance(rep.get("error"), dict) and rep["error"].get("code") in (-32600, -32601):
                return False, None
            return True, rep
    return False, None
def _emit_uds_reply(rep: dict, as_json: bool) -> int:
    import json
    if "error" in rep:
        raise RuntimeError(str((rep["error"] or {}).get("message") or rep["error"]))
    res = rep.get("result")
    out = res["text"] if (not as_json and isinstance(res, dict) and isinstance(res.get("text"), str)) else (f"[digest path={res.get('digest_path') or res.get('rel_path')} hit={res.get('digest_cache_hit', False)}]\n{res['content']}" if (not as_json and isinstance(res, dict) and isinstance(res.get("content"), str)) else json.dumps(res, indent=2, ensure_ascii=False))
    print(out, end="" if out.endswith("\n") else "\n")
    return 0 if (bool(res.get("ok", True)) if isinstance(res, dict) else True) else 1
def _handle_uds_verb(cmd: str, args, raw_argv) -> int:
    import hashlib, json
    from pathlib import Path
    no_uds, as_json, clean_raw = bool(args.no_uds), bool(args.json), [a for a in raw_argv if a != "--no-uds"]
    tmo = (args.timeout + 15) if getattr(args, "timeout", None) else None
    if cmd == "ask":
        fl, st, pr = _flatten_csv(args.files), _read_piped_stdin().strip(), (args.prompt or "").strip()
        if not pr and not st:
            raise ValueError("ask requires a prompt or non-empty piped stdin")
        pref = bool(st and len(st) <= 6000 and not fl and not args.diff and not args.model)
        params = {"prompt": pr or st, **({"stdin_text": st} if (pr and st) else {}), **({"files": fl} if fl else {}), **({"prefer_local_llm": True, "task_type": args.task_type or "everyday"} if pref else ({"task_type": args.task_type} if args.task_type else {}))}
        for ak, pk in (("diff", "diff"), ("bg", "background"), ("preset", "preset"), ("model", "model"), ("thinking", "thinking"), ("project", "project"), ("mode", "mode"), ("transport", "transport"), ("compact", "compact"), ("full_stdout", "include_full_text"), ("no_cache", "no_cache"), ("timeout", "timeout_seconds")):
            if (v := getattr(args, ak, None)) not in (None, False):
                params[pk] = v
        hit, rep = _uds_call("bridge_ask", params, no_uds=no_uds, timeout=tmo)
        if hit or not st:
            return _emit_uds_reply(rep, as_json) if hit else _fallback_bridge(clean_raw)
        fb = ["ask", "--instructions", f"{pr}\n\n```text\n{st}\n```" if pr else st, *(["--prefer-local-llm"] if pref else ()), *(["--type", str(params["task_type"])] if params.get("task_type") else ()), *[x for flg, attr in (("--project", "project"), ("--model", "model"), ("--thinking", "thinking"), ("--preset", "preset"), ("--mode", "mode"), ("--transport", "transport"), ("--timeout", "timeout")) if getattr(args, attr, None) is not None for x in (flg, str(getattr(args, attr)))], *[flg for flg, cond in (("--diff", args.diff), ("--bg", args.bg), ("--full-stdout", args.full_stdout), ("--no-cache", args.no_cache), ("--no-sync", getattr(args, "no_sync", False))) if cond], *(["--files", *fl] if fl else ())]
        return _fallback_bridge(fb)
    if cmd == "digest":
        proj, rels = (Path(args.project).expanduser().resolve() if args.project else Path.cwd()), _flatten_csv(args.files)
        fhashes = {r: hashlib.sha256((Path(r) if Path(r).is_absolute() else (proj / r)).read_bytes()).hexdigest() for r in rels}
        params = {"files": rels, "project": str(proj), "file_hashes": fhashes, "refresh": bool(args.refresh), "background": bool(args.bg), **{k: v for k, v in (("model", args.model), ("timeout_seconds", args.timeout)) if v is not None}}
        hit, rep = _uds_call("bridge_digest", params, no_uds=no_uds, timeout=tmo)
        return _emit_uds_reply(rep, as_json) if hit else _fallback_bridge(clean_raw)
    if cmd == "jobs":
        if getattr(args, "bridge_root", None) or os.environ.get("AGY_BRIDGE_ROOT") or os.environ.get("AGY_GEMINI_BRIDGE_ROOT"):
            return _fallback_bridge(clean_raw)
        params = {"action": args.action, "limit": int(args.limit), "timeout_seconds": float(args.timeout), "include_full_text": bool(args.include_full_text), **({"status_filter": args.status_filter} if args.status_filter else {}), **({"job_id": args.job_id or args.job_ids[0]} if (args.job_id or len(args.job_ids) == 1) else ({"job_ids": list(args.job_ids), "wait_mode": args.wait_mode} if len(args.job_ids) > 1 else {}))}
        hit, rep = _uds_call("bridge_jobs", params, no_uds=no_uds, timeout=max(5.0, float(args.timeout) + 5.0))
        return _emit_uds_reply(rep, as_json) if hit else _fallback_bridge(["jobs", args.action, "--job-id", args.job_ids[0], *[a for a in clean_raw if a not in ("jobs", args.action, *args.job_ids)]] if (args.job_ids and not args.job_id) else clean_raw)
    proj = str(Path(args.project).expanduser().resolve()) if args.project else os.getcwd()
    if args.specs:
        specs = [{**sp, "prompt": sp.get("prompt") or sp.get("instructions") or "", **({"project": sp.get("project") or proj} if (sp.get("files") or sp.get("diff")) else {})} for sp in json.loads(sys.stdin.read() if args.specs == "-" else Path(args.specs).expanduser().read_text(encoding="utf-8")) if isinstance(sp, dict)]
    else:
        if not (fl := _flatten_csv(getattr(args, "files", None))):
            raise ValueError("swarm-brief requires --files or --specs")
        pr = args.prompt or "Produce a concise <=2.5KB structural digest (symbols+lines, invariants, traps)."
        specs = [{"files": [f], "project": proj, "prompt": pr, **({"model": args.model} if args.model else {}), **({"preset": args.preset} if args.preset else {})} for f in fl]
    hit, rep = _uds_call("bridge_fanout", {"specs": specs}, no_uds=no_uds, timeout=tmo)
    return _emit_uds_reply(rep, as_json) if hit else _fallback_bridge(clean_raw)

def _cmd_status_or_stats(args, cmd, raw_argv):
    import shutil
    from _bridge_util import resolve_bridge_root
    if not args.no_sync and shutil.which("rclone"):
        return _fallback_bridge(raw_argv)
    root, remote = resolve_bridge_root(args.bridge_root), (args.remote or os.environ.get("AGY_GEMINI_BRIDGE_REMOTE") or "gdrive:AGY_GEMINI_BRIDGE").strip().rstrip("/")
    [(root / d).mkdir(parents=True, exist_ok=True) for d in ("00_STATE", "01_INBOX", "02_OUTBOX", "03_ARCHIVE", "04_SNAPSHOTS", "05_SCHEDULED", "06_GEM_SLOTS")]
    lease, manifest = _read_json_obj(root / "00_STATE" / "LEASE.json", {"version": _VERSION, "holder": "idle", "task_id": None}), _read_json_obj(root / "00_STATE" / "MANIFEST.json", {"version": _VERSION, "total_tasks": 0, "completed_tasks": 0, "cumulative_estimated_saved_tokens": 0, "tasks": []})
    if cmd == "status":
        out = {"status": "OK", "command": "status", "bridge_root": str(root), "remote": remote, "synced": False, "lease": lease, "manifest_summary": {k: manifest.get(k, 0) for k in ("total_tasks", "completed_tasks", "cumulative_estimated_saved_tokens")}, "pending_inbox": sorted(p.stem for p in (root / "01_INBOX").glob("*.md")), "pending_outbox": sorted(p.name for p in (root / "02_OUTBOX").glob("*.result.md"))}
        return out if args.no_sync else {**out, "sync_skipped_reason": "rclone_not_installed"}
    tasks, by_type = list(manifest.get("tasks") or []), {}
    for t in tasks:
        b = by_type.setdefault(str(t.get("task_type") or "unknown"), {"count": 0, "estimated_saved_tokens": 0})
        b["count"], b["estimated_saved_tokens"] = b["count"] + 1, b["estimated_saved_tokens"] + int(t.get("estimated_saved_tokens") or 0)
    return {"status": "OK", "command": "stats", "bridge_root": str(root), "remote": remote, "total_tasks": len(tasks), "completed_tasks": sum(1 for t in tasks if t.get("status") == "completed"), "cumulative_estimated_saved_tokens": sum(int(t.get("estimated_saved_tokens") or 0) for t in tasks), "by_type": by_type, "active_lease": lease, "recent_tasks": tasks[-10:]}

def _parse_usage_window(days_arg, hours_arg, window_arg):
    days = int(days_arg)
    if hours_arg is not None:
        if (hrs := float(hours_arg)) <= 0.0:
            raise ValueError("--hours must be > 0")
        return days, hrs
    if not window_arg:
        return days, None
    w = str(window_arg).strip().lower()
    try:
        if w.endswith("h"):
            hrs = float(w[:-1])
        elif w.endswith("m"):
            hrs = float(w[:-1]) / 60.0
        elif w.endswith("d"):
            dv = float(w[:-1])
            if dv >= 1.0 and dv.is_integer():
                return int(dv), None
            hrs = dv * 24.0
        else:
            hrs = float(w)
    except ValueError as exc:
        raise ValueError(f"Invalid --window {window_arg!r}; expected e.g. 1h, 24h, 7d") from exc
    if hrs <= 0.0:
        raise ValueError("--window must be > 0")
    return days, hrs

def _cmd_usage_or_pools(cmd, args):
    import contextlib, importlib
    from _bridge_util import load_guard_config_file, resolve_bridge_root
    root = resolve_bridge_root(args.bridge_root)
    if cmd == "usage":
        ur = importlib.import_module("usage_report")
        days, hours = _parse_usage_window(args.days, args.hours, args.window)
        rep = ur.build_usage_report(root, days=days, today_only=bool(args.today), since_iso=args.since, until_iso=args.until, hours=hours, include_synthetic=bool(args.include_synthetic), model_filter=args.model, channel_filter=args.channel, task_type_filter=args.task_type, include_uncollected=bool(args.include_uncollected))
        return rep if args.json else ur.render_usage_terminal(rep, show_cost=bool(args.show_cost))
    pr, cfg = importlib.import_module("pool_router"), load_guard_config_file()
    llm_url, fallbacks, key_env, ttl = str(cfg.get("local_llm_url") or pr.DEFAULT_LOCAL_LLM_URL), (cfg.get("local_llm_fallback_urls") or []), (str(cfg.get("local_llm_api_key_env") or "").strip() or None), float(cfg.get("local_llm_health_ttl_s") or 30.0)
    local_ok, local_info = pr.probe_local_llm_with_fallbacks(llm_url, fallback_urls=fallbacks if isinstance(fallbacks, (list, tuple)) else [], api_key_env=key_env, ttl_s=ttl) if ((fallbacks or key_env) and hasattr(pr, "probe_local_llm_with_fallbacks")) else pr.probe_local_llm_cached(llm_url, ttl_s=ttl)
    api_ok, api_info, harness_st = *pr.check_http_api_available(cfg), {}
    with contextlib.suppress(Exception):
        harness_st = importlib.import_module("web_relay").get_browser_harness_status(require_existing_daemon=False)
    return {"status": "OK", "command": "pools", "bridge_root": str(root), "local_llm": {"healthy": bool(local_ok), "url": str(local_info["llm_url"]) if (local_ok and local_info.get("llm_url")) else llm_url, "detail": local_info}, "web_accounts": pr.get_account_pool_status(root, cfg=cfg), "http_api": {"available": bool(api_ok), **api_info}, "browser_harness": harness_st}

def _scan_argv(raw_argv):
    i, had_flags = 0, False
    while i < len(raw_argv):
        tok = raw_argv[i]
        if tok in ("-h", "--help", "--version"):
            return ("--help" if tok in ("-h", "--help") else "version"), had_flags
        if tok == "--no-sync" or tok.startswith(("--bridge-root=", "--remote=")):
            had_flags, i = True, i + 1
        elif tok in ("--bridge-root", "--remote"):
            had_flags, i = True, i + 2
        else:
            return (None if tok.startswith("-") else tok), had_flags
    return None, had_flags

def main(argv=None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    cmd, had_flags = _scan_argv(raw_argv)
    if cmd in ("--help", "help", "version") or (not raw_argv and not cmd):
        return print(_HELP_TEXT if cmd != "version" else f"agy-bridge {_VERSION}\n", end="") or 0
    if not cmd or cmd not in _FAST_SUBCOMMANDS or (had_flags and cmd == "presets"):
        return _fallback_bridge(raw_argv)
    _RAW_CLI_MODS = {
        "sidecar": ("swarm_sidecar", 1, True),
        "gateway": ("remote_mcp_gateway", 2, False),
        "collab": ("collab_sessions", 2, False),
    }
    if cmd in _RAW_CLI_MODS:
        import importlib, json
        mod_name, miss_rc, fwd_br = _RAW_CLI_MODS[cmd]
        idx = raw_argv.index(cmd)
        sub_argv = raw_argv[idx + 1:]
        if fwd_br:
            br_pre = []
            for i, tok in enumerate(raw_argv[:idx]):
                if tok == "--bridge-root" and i + 1 < idx:
                    br_pre.extend(["--bridge-root", raw_argv[i + 1]])
                elif tok.startswith("--bridge-root="):
                    br_pre.append(tok)
            if br_pre and "--bridge-root" not in sub_argv and not any(a.startswith("--bridge-root=") for a in sub_argv):
                sub_argv = [*sub_argv, *br_pre]
        try:
            mod = importlib.import_module(mod_name)
        except ImportError as exc:
            return print(json.dumps({"status": "ERROR", "error": f"{mod_name} module is not available: {exc}"}, indent=2, ensure_ascii=False), file=sys.stderr) or miss_rc
        if not callable(fn := getattr(mod, "cli_main", None)):
            return print(json.dumps({"status": "ERROR", "error": f"{mod_name}.cli_main is not available"}, indent=2, ensure_ascii=False), file=sys.stderr) or miss_rc
        try:
            rc = fn(sub_argv)
            return 0 if rc is None else int(rc)
        except Exception as exc:
            return print(json.dumps({"status": "ERROR", "error": str(exc)}, indent=2, ensure_ascii=False), file=sys.stderr) or 1
    import argparse, contextlib, importlib, json
    from _bridge_util import resolve_bridge_root
    if cmd in ("lint", "eval-context") and not had_flags:
        with contextlib.suppress(ImportError):
            if callable(fn := getattr(importlib.import_module("bridge_lint" if cmd == "lint" else "eval_context_ablation"), "main", None)):
                return int(fn(raw_argv[1:]))
        return _fallback_bridge(raw_argv)
    _mk = lambda dflt: (p := argparse.ArgumentParser(add_help=False), [p.add_argument(f, default=dflt) for f in ("--bridge-root", "--remote")], p.add_argument("--no-sync", action="store_true", default=False if dflt is None else dflt))[0]
    common, parser = _mk(argparse.SUPPRESS), argparse.ArgumentParser(prog="agy-bridge", parents=[_mk(None)])
    sub = parser.add_subparsers(dest="subcommand", required=True)
    if cmd in _CMD_SPECS:
        p = sub.add_parser(cmd, parents=[common])
        [p.add_argument(k, **kw) for k, kw in (*_CMD_SPECS[cmd], *((("--no-uds", _T), ("--json", _T)) if cmd in _UDS_VERBS else ()))]
        smap = {"presets": lambda _a: {"status": "OK", "command": "presets", "presets": (ps := list(importlib.import_module("prompt_presets").list_presets())), "count": len(ps)}, "pools": lambda a: _cmd_usage_or_pools("pools", a), "usage": lambda a: _cmd_usage_or_pools("usage", a), "status": lambda a: _cmd_status_or_stats(a, "status", raw_argv), "stats": lambda a: _cmd_status_or_stats(a, "stats", raw_argv), "gc": lambda a: importlib.import_module("_bridge_util").gc_bridge_storage(resolve_bridge_root(a.bridge_root), archive_days=float(a.archive_days), compact_telemetry=bool(a.compact_telemetry), dry_run=bool(a.dry_run))}
        handler = (lambda a: _handle_uds_verb(cmd, a, raw_argv)) if cmd in _UDS_VERBS else (smap[cmd] if cmd in smap else getattr(importlib.import_module(_MOD_CMDS[cmd][0]), _MOD_CMDS[cmd][1]))
    else:
        mod = importlib.import_module("dx_ops" if cmd in ("doctor", "setup") else "guard_ops")
        mod.register_dx_subparsers(sub, [common]) if cmd in ("doctor", "setup") else mod.register_guard_subparser(sub, parents=[common])
        handler = mod.dispatch_dx_args if cmd in ("doctor", "setup") else mod.dispatch_guard_args
    try:
        res = handler(args := parser.parse_args(raw_argv))
        if isinstance(res, int) and not isinstance(res, bool):
            return int(res)
        txt = res if isinstance(res, str) else (res["human_summary"] if isinstance(res, dict) and isinstance(res.get("human_summary"), str) and res["human_summary"].strip() and not getattr(args, "json", False) else json.dumps(res, indent=2, ensure_ascii=False))
        return print(txt, end="" if txt.endswith("\n") else "\n") or 0
    except Exception as exc:
        return print(json.dumps({"status": "ERROR", "error": str(exc)}, indent=2, ensure_ascii=False), file=sys.stderr) or 1
if __name__ == "__main__":
    raise SystemExit(main())
