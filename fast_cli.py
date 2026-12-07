#!/usr/bin/env python3
"""Zero-heavy-import CLI fast-path dispatcher for agy-bridge."""

import os, sys

_FAST_SUBCOMMANDS = frozenset({"presets", "lint", "gc", "eval-context", "upgrade", "patch-apply", "factory", "land", "doctor", "setup", "pools", "guard", "status", "stats", "usage"})
_HELP_TEXT = "usage: agy-bridge [-h] [--bridge-root BRIDGE_ROOT] [--remote REMOTE] [--no-sync]\n  subcommands: init status unlock pack relay run ask fanout daemon sync-worker github-pull handoff usage autopilot jobs submit pull-doc collect stats browser watch analytics mount umount presets pools guard setup doctor upgrade patch-apply factory land lint gc eval-context\nCross-platform (macOS/Linux) AGY <-> Gemini relay & token-reduction bridge\n"
_T = {"action": "store_true", "default": False}
_SIMPLE_ARGS = {
    "presets": (("--json", _T),), "pools": (("--json", _T),), "status": (), "stats": (),
    "usage": (("--days", {"type": int, "default": 14}), ("--today", _T), ("--since", {"default": None}), ("--until", {"default": None}), ("--show-cost", _T), ("--include-synthetic", _T), ("--include-uncollected", _T), ("--model", {"default": None}), ("--channel", {"default": None}), ("--task-type", {"default": None}), ("--json", _T)),
    "gc": (("--archive-days", {"type": float, "default": 7.0}), ("--compact-telemetry", _T), ("--dry-run", _T), ("--json", _T)),
    "upgrade": (("--dry-run", _T), ("--skip-pull", _T), ("--json", _T)),
    "patch-apply": (("patch_file", {}), ("--repo", {"default": "."}), ("--base", {"default": None}), ("--dry-run", _T), ("--json", _T)),
    "factory": (("--spec", {"required": True}), ("--repo", {"default": "."}), ("--dry-run", _T), ("--json", _T)),
    "land": (("task_ids", {"nargs": "+"}), ("--repo", {"default": "."}), ("--verify-cmd", {"default": None}), ("--dry-run", _T), ("--json", _T)),
}
_MOD_CMDS = {"upgrade": ("upgrade_ops", "cmd_upgrade"), "patch-apply": ("patch_applier", "cmd_patch_apply"), "factory": ("patch_factory", "cmd_factory"), "land": ("patch_factory", "cmd_land")}

def _fallback_bridge(argv) -> int:
    import bridge
    return int(bridge.main(list(argv)))

def _read_json_obj(path, default):
    import contextlib, json
    with contextlib.suppress(OSError, ValueError, TypeError):
        if path.is_file() and isinstance((d := json.loads(path.read_text(encoding="utf-8"))), dict):
            return d
    return dict(default)

def _cmd_status_or_stats(args, cmd, raw_argv):
    import shutil
    from _bridge_util import resolve_bridge_root
    if not args.no_sync and shutil.which("rclone"):
        return _fallback_bridge(raw_argv)
    root = resolve_bridge_root(args.bridge_root)
    for d in ("00_STATE", "01_INBOX", "02_OUTBOX", "03_ARCHIVE", "04_SNAPSHOTS", "05_SCHEDULED", "06_GEM_SLOTS"):
        (root / d).mkdir(parents=True, exist_ok=True)
    remote = (args.remote or os.environ.get("AGY_GEMINI_BRIDGE_REMOTE") or "gdrive:AGY_GEMINI_BRIDGE").strip().rstrip("/")
    lease, manifest = _read_json_obj(root / "00_STATE" / "LEASE.json", {"version": "3.2.0", "holder": "idle", "task_id": None}), _read_json_obj(root / "00_STATE" / "MANIFEST.json", {"version": "3.2.0", "total_tasks": 0, "completed_tasks": 0, "cumulative_estimated_saved_tokens": 0, "tasks": []})
    if cmd == "status":
        out = {"status": "OK", "command": "status", "bridge_root": str(root), "remote": remote, "synced": False, "lease": lease, "manifest_summary": {k: manifest.get(k, 0) for k in ("total_tasks", "completed_tasks", "cumulative_estimated_saved_tokens")}, "pending_inbox": sorted(p.stem for p in (root / "01_INBOX").glob("*.md")), "pending_outbox": sorted(p.name for p in (root / "02_OUTBOX").glob("*.result.md"))}
        return out if args.no_sync else {**out, "sync_skipped_reason": "rclone_not_installed"}
    tasks, by_type = list(manifest.get("tasks") or []), {}
    for t in tasks:
        b = by_type.setdefault(str(t.get("task_type") or "unknown"), {"count": 0, "estimated_saved_tokens": 0})
        b["count"], b["estimated_saved_tokens"] = b["count"] + 1, b["estimated_saved_tokens"] + int(t.get("estimated_saved_tokens") or 0)
    return {"status": "OK", "command": "stats", "bridge_root": str(root), "remote": remote, "total_tasks": len(tasks), "completed_tasks": sum(1 for t in tasks if t.get("status") == "completed"), "cumulative_estimated_saved_tokens": sum(int(t.get("estimated_saved_tokens") or 0) for t in tasks), "by_type": by_type, "active_lease": lease, "recent_tasks": tasks[-10:]}

def _cmd_usage_or_pools(cmd, args):
    import contextlib, importlib
    from _bridge_util import load_guard_config_file, resolve_bridge_root
    root = resolve_bridge_root(args.bridge_root)
    if cmd == "usage":
        ur = importlib.import_module("usage_report")
        rep = ur.build_usage_report(root, days=int(args.days), today_only=bool(args.today), since_iso=args.since, until_iso=args.until, include_synthetic=bool(args.include_synthetic), model_filter=args.model, channel_filter=args.channel, task_type_filter=args.task_type, include_uncollected=bool(args.include_uncollected))
        return rep if args.json else ur.render_usage_terminal(rep, show_cost=bool(args.show_cost))
    pr, cfg = importlib.import_module("pool_router"), load_guard_config_file()
    llm_url, fallbacks, key_env, ttl = str(cfg.get("local_llm_url") or pr.DEFAULT_LOCAL_LLM_URL), (cfg.get("local_llm_fallback_urls") or []), (str(cfg.get("local_llm_api_key_env") or "").strip() or None), float(cfg.get("local_llm_health_ttl_s") or 30.0)
    local_ok, local_info = pr.probe_local_llm_with_fallbacks(llm_url, fallback_urls=fallbacks if isinstance(fallbacks, (list, tuple)) else [], api_key_env=key_env, ttl_s=ttl) if ((fallbacks or key_env) and hasattr(pr, "probe_local_llm_with_fallbacks")) else pr.probe_local_llm_cached(llm_url, ttl_s=ttl)
    api_ok, api_info, harness_st = *pr.check_http_api_available(cfg), {}
    with contextlib.suppress(Exception):
        harness_st = importlib.import_module("web_relay").get_browser_harness_status(require_existing_daemon=False)
    return {"status": "OK", "command": "pools", "bridge_root": str(root), "local_llm": {"healthy": bool(local_ok), "url": str(local_info["llm_url"]) if (local_ok and local_info.get("llm_url")) else llm_url, "detail": local_info}, "web_accounts": pr.get_account_pool_status(root, cfg=cfg), "http_api": {"available": bool(api_ok), **api_info}, "browser_harness": harness_st}

def _global_parser(argparse, dflt):
    p = argparse.ArgumentParser(add_help=False)
    for flag in ("--bridge-root", "--remote"):
        p.add_argument(flag, default=dflt)
    p.add_argument("--no-sync", action="store_true", default=False if dflt is None else dflt)
    return p

def _scan_argv(raw_argv):
    i, had_flags = 0, False
    while i < len(raw_argv):
        tok = raw_argv[i]
        if tok in ("-h", "--help"):
            return "--help", had_flags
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
    if cmd == "--help":
        return print(_HELP_TEXT, end="") or 0
    if not cmd or cmd not in _FAST_SUBCOMMANDS or (had_flags and cmd == "presets"):
        return _fallback_bridge(raw_argv)
    import argparse, contextlib, importlib, json
    from _bridge_util import resolve_bridge_root
    if cmd in ("lint", "eval-context") and not had_flags:
        with contextlib.suppress(ImportError):
            if callable(fn := getattr(importlib.import_module("bridge_lint" if cmd == "lint" else "eval_context_ablation"), "main", None)):
                return int(fn(raw_argv[1:]))
        return _fallback_bridge(raw_argv)
    common, parser = _global_parser(argparse, argparse.SUPPRESS), argparse.ArgumentParser(prog="agy-bridge", parents=[_global_parser(argparse, None)])
    sub = parser.add_subparsers(dest="subcommand", required=True)
    if cmd in _SIMPLE_ARGS:
        p = sub.add_parser(cmd, parents=[common])
        for arg_name, kwargs in _SIMPLE_ARGS[cmd]:
            p.add_argument(arg_name, **kwargs)
        simple_map = {"presets": lambda _a: {"status": "OK", "command": "presets", "presets": (ps := list(importlib.import_module("prompt_presets").list_presets())), "count": len(ps)}, "pools": lambda a: _cmd_usage_or_pools("pools", a), "usage": lambda a: _cmd_usage_or_pools("usage", a), "status": lambda a: _cmd_status_or_stats(a, "status", raw_argv), "stats": lambda a: _cmd_status_or_stats(a, "stats", raw_argv), "gc": lambda a: importlib.import_module("_bridge_util").gc_bridge_storage(resolve_bridge_root(a.bridge_root), archive_days=float(a.archive_days), compact_telemetry=bool(a.compact_telemetry), dry_run=bool(a.dry_run))}
        handler = simple_map[cmd] if cmd in simple_map else getattr(importlib.import_module(_MOD_CMDS[cmd][0]), _MOD_CMDS[cmd][1])
    else:
        mod = importlib.import_module("dx_ops" if cmd in ("doctor", "setup") else "guard_ops")
        mod.register_dx_subparsers(sub, [common]) if cmd in ("doctor", "setup") else mod.register_guard_subparser(sub, parents=[common])
        handler = mod.dispatch_dx_args if cmd in ("doctor", "setup") else mod.dispatch_guard_args
    args = parser.parse_args(raw_argv)
    try:
        res = handler(args)
        if isinstance(res, int) and not isinstance(res, bool):
            return int(res)
        txt = res if isinstance(res, str) else (res["human_summary"] if isinstance(res, dict) and isinstance(res.get("human_summary"), str) and res["human_summary"].strip() and not getattr(args, "json", False) else json.dumps(res, indent=2, ensure_ascii=False))
        return print(txt, end="" if txt.endswith("\n") else "\n") or 0
    except Exception as exc:
        print(json.dumps({"status": "ERROR", "error": str(exc)}, indent=2, ensure_ascii=False), file=sys.stderr)
        return 1

if __name__ == "__main__":
    raise SystemExit(main())
