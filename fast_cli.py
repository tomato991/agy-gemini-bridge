#!/usr/bin/env python3
"""Zero-heavy-import CLI fast-path dispatcher for agy-bridge."""

from __future__ import annotations

import argparse
import importlib
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

_FAST_SUBCOMMANDS = frozenset({
    "presets", "lint", "gc", "eval-context", "upgrade", "patch-apply",
    "factory", "land", "doctor", "setup", "pools", "guard",
})

_FLAG_TRUE: Dict[str, Any] = {"action": "store_true", "default": False}
_SIMPLE_ARGS: Dict[str, Tuple[Tuple[str, Dict[str, Any]], ...]] = {
    "presets": (("--json", _FLAG_TRUE),),
    "pools": (("--json", _FLAG_TRUE),),
    "gc": (("--archive-days", {"type": float, "default": 7.0}), ("--compact-telemetry", _FLAG_TRUE), ("--dry-run", _FLAG_TRUE), ("--json", _FLAG_TRUE)),
    "upgrade": (("--dry-run", _FLAG_TRUE), ("--skip-pull", _FLAG_TRUE), ("--json", _FLAG_TRUE)),
    "patch-apply": (("patch_file", {}), ("--repo", {"default": "."}), ("--base", {"default": None}), ("--dry-run", _FLAG_TRUE), ("--json", _FLAG_TRUE)),
    "factory": (("--spec", {"required": True}), ("--repo", {"default": "."}), ("--dry-run", _FLAG_TRUE), ("--json", _FLAG_TRUE)),
    "land": (("task_ids", {"nargs": "+"}), ("--repo", {"default": "."}), ("--verify-cmd", {"default": None}), ("--dry-run", _FLAG_TRUE), ("--json", _FLAG_TRUE)),
}


def _fallback_bridge(argv: Sequence[str]) -> int:
    import bridge

    return int(bridge.main(list(argv)))


def _emit_result(result: Any, args: argparse.Namespace) -> int:
    if isinstance(result, int) and not isinstance(result, bool):
        return int(result)
    if isinstance(result, str):
        print(result, end="" if result.endswith("\n") else "\n")
    elif isinstance(result, dict) and isinstance(result.get("human_summary"), str) and result["human_summary"].strip() and not getattr(args, "json", False):
        summary = result["human_summary"]
        print(summary, end="" if summary.endswith("\n") else "\n")
    else:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


def _cmd_presets(_args: argparse.Namespace) -> Dict[str, Any]:
    import prompt_presets

    presets = list(prompt_presets.list_presets())
    return {"status": "OK", "command": "presets", "count": len(presets), "presets": presets}


def _cmd_pools(args: argparse.Namespace) -> Dict[str, Any]:
    import pool_router

    raw_root = getattr(args, "bridge_root", None) or os.environ.get("AGY_GEMINI_BRIDGE_ROOT", "").strip() or os.environ.get("AGY_BRIDGE_ROOT", "").strip() or "~/.local/share/agy-gemini-bridge/bridge_work"
    root = Path(raw_root).expanduser().resolve()
    cfg: Dict[str, Any] = {}
    cfg_path = Path(os.path.expanduser("~")) / ".config" / "agy-gemini-bridge" / "guard.json"
    try:
        if cfg_path.is_file():
            parsed = json.loads(cfg_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(parsed, dict):
                cfg = parsed
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        cfg = {}
    llm_url = str(cfg.get("local_llm_url") or pool_router.DEFAULT_LOCAL_LLM_URL)
    fallbacks = cfg.get("local_llm_fallback_urls") or []
    key_env = str(cfg.get("local_llm_api_key_env") or "").strip() or None
    ttl_val = float(cfg.get("local_llm_health_ttl_s") or 30.0)
    if (fallbacks or key_env) and hasattr(pool_router, "probe_local_llm_with_fallbacks"):
        local_ok, local_info = pool_router.probe_local_llm_with_fallbacks(
            llm_url,
            fallback_urls=fallbacks if isinstance(fallbacks, (list, tuple)) else [],
            api_key_env=key_env,
            ttl_s=ttl_val,
        )
        if local_ok and local_info.get("llm_url"):
            llm_url = str(local_info["llm_url"])
    else:
        local_ok, local_info = pool_router.probe_local_llm_cached(llm_url, ttl_s=ttl_val)
    web_accounts = pool_router.get_account_pool_status(root, cfg=cfg)
    api_ok, api_info = pool_router.check_http_api_available(cfg)
    harness_st: Dict[str, Any] = {}
    try:
        import web_relay

        if hasattr(web_relay, "get_browser_harness_status"):
            harness_st = web_relay.get_browser_harness_status(require_existing_daemon=False)
    except Exception:
        harness_st = {}
    return {
        "status": "OK", "command": "pools", "bridge_root": str(root),
        "local_llm": {"healthy": bool(local_ok), "url": llm_url, "detail": local_info},
        "web_accounts": web_accounts, "http_api": {"available": bool(api_ok), **api_info}, "browser_harness": harness_st,
    }


def _cmd_gc(args: argparse.Namespace) -> Dict[str, Any]:
    from _bridge_util import gc_bridge_storage

    raw_root = getattr(args, "bridge_root", None) or os.environ.get("AGY_GEMINI_BRIDGE_ROOT", "").strip() or os.environ.get("AGY_BRIDGE_ROOT", "").strip() or "~/.local/share/agy-gemini-bridge/bridge_work"
    return gc_bridge_storage(
        Path(raw_root).expanduser().resolve(),
        archive_days=float(getattr(args, "archive_days", 7.0)),
        compact_telemetry=bool(getattr(args, "compact_telemetry", False)),
        dry_run=bool(getattr(args, "dry_run", False)),
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    raw_argv: List[str] = list(sys.argv[1:] if argv is None else argv)
    if not raw_argv or raw_argv[0].startswith("-") or raw_argv[0] not in _FAST_SUBCOMMANDS:
        return _fallback_bridge(raw_argv)

    cmd, rest = raw_argv[0], raw_argv[1:]
    if cmd in ("lint", "eval-context"):
        mod_name = "bridge_lint" if cmd == "lint" else "eval_context_ablation"
        try:
            mod = importlib.import_module(mod_name)
        except ImportError:
            return _fallback_bridge(raw_argv)
        fn = getattr(mod, "main", None)
        return int(fn(rest)) if callable(fn) else _fallback_bridge(raw_argv)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--bridge-root", default=argparse.SUPPRESS)
    common.add_argument("--remote", default=argparse.SUPPRESS)
    common.add_argument("--no-sync", action="store_true", default=argparse.SUPPRESS)
    parser = argparse.ArgumentParser(prog="agy-bridge")
    sub = parser.add_subparsers(dest="subcommand", required=True)
    handler: Any = None

    if cmd in _SIMPLE_ARGS:
        p = sub.add_parser(cmd, parents=[common])
        for arg_name, kwargs in _SIMPLE_ARGS[cmd]:
            p.add_argument(arg_name, **kwargs)
        if cmd == "presets":
            handler = _cmd_presets
        elif cmd == "pools":
            handler = _cmd_pools
        elif cmd == "gc":
            handler = _cmd_gc
        elif cmd == "upgrade":
            handler = importlib.import_module("upgrade_ops").cmd_upgrade
        elif cmd == "patch-apply":
            handler = importlib.import_module("patch_applier").cmd_patch_apply
        else:
            pf = importlib.import_module("patch_factory")
            handler = pf.cmd_factory if cmd == "factory" else pf.cmd_land
    elif cmd in ("doctor", "setup"):
        dx_ops = importlib.import_module("dx_ops")
        dx_ops.register_dx_subparsers(sub, [common])
        handler = dx_ops.dispatch_dx_args
    elif cmd == "guard":
        guard_ops = importlib.import_module("guard_ops")
        guard_ops.register_guard_subparser(sub, parents=[common])
        handler = guard_ops.dispatch_guard_args

    args = parser.parse_args(raw_argv)
    try:
        return _emit_result(handler(args), args)
    except Exception as exc:
        print(json.dumps({"status": "ERROR", "error": str(exc)}, indent=2, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
