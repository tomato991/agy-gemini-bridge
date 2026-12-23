#!/usr/bin/env python3
"""Proactive Intel Runner: overnight Web Gemini Deep Research + Gemini.app dropzone + Drive sync.

Feeds sanitized external research reports into intel_bus (05_SCHEDULED/intel_inbox/pending)
without ever auto-promoting untrusted text directly into repository roadmaps.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

from _bridge_util import resolve_bridge_root
import intel_bus

DEFAULT_RADAR_SKILL = "@tech-breakthrough-radar"
DEFAULT_RADAR_TOOL_MODE = "deep_research"
DEFAULT_RADAR_TIMEOUT_S = 600
DEFAULT_RADAR_PROMPT = (
    "Scan the last 24-48 hours of concrete engineering updates across Gemini Agent, "
    "MCP/CDP browser automation, local LLM inference runtimes (oMLX, llama.cpp, vLLM, SGLang), "
    "and AI coding CLIs (Antigravity, Claude Code, Codex CLI, OpenCode). "
    "Output at most 5 concrete engineering deltas with direct primary URLs, version numbers, "
    "and reusable patterns. Follow the pinned skill JSON metadata block format strictly."
)
VALID_DROPZONE_EXTS = (".md", ".txt")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _existing_hashes(bridge_root: Path) -> set[str]:
    idx = intel_bus._load_index(bridge_root)
    hashes: set[str] = set()
    for item in idx.get("items", {}).values():
        if isinstance(item, dict):
            h = str(item.get("sha256") or item.get("content_sha256") or "").strip()
            if h:
                hashes.add(h)
    return hashes


def _acquire_lock(bridge_root: Path):
    lock_dir = Path(bridge_root).resolve() / "05_SCHEDULED"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / ".proactive_runner.lock"
    fh = open(lock_path, "a+", encoding="utf-8")
    if fcntl is not None:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fh.close()
            return None
    return fh


def _safe_move(src: Path, dst_dir: Path) -> Path:
    dst_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    dst = dst_dir / f"{stamp}_{src.name}"
    counter = 1
    while dst.exists():
        dst = dst_dir / f"{stamp}_{counter}_{src.name}"
        counter += 1
    shutil.move(str(src), str(dst))
    return dst


def ingest_dropzone(
    bridge_root: Path,
    dropzone_dir: Path,
    *,
    kind: str = "radar",
    dry_run: bool = False,
) -> Dict[str, Any]:
    dz = Path(dropzone_dir).expanduser()
    if not dz.exists():
        return {"ok": True, "dropzone": str(dz), "synced": 0, "skipped": 0, "quarantined": 0, "items": []}
    if dz.is_symlink() or not dz.is_dir():
        return {"ok": False, "dropzone": str(dz), "error": "dropzone must be a regular directory"}

    seen = _existing_hashes(bridge_root)
    synced = 0
    skipped = 0
    quarantined = 0
    items: List[Dict[str, Any]] = []

    for entry in sorted(dz.iterdir()):
        if entry.name.startswith(".") or entry.is_dir() or entry.is_symlink():
            continue
        if entry.suffix.lower() not in VALID_DROPZONE_EXTS:
            continue
        try:
            st = entry.lstat()
        except OSError:
            skipped += 1
            continue
        if st.st_size == 0 or st.st_size > intel_bus.MAX_INTEL_BYTES:
            skipped += 1
            items.append({"file": entry.name, "action": "skipped_size", "bytes": st.st_size})
            continue
        if dry_run:
            items.append({"file": entry.name, "action": "would_ingest", "bytes": st.st_size})
            continue

        try:
            raw_text = intel_bus._read_regular_file_nofollow(entry)
        except (OSError, ValueError):
            skipped += 1
            continue
        scan = intel_bus.scan_and_sanitize_intel(raw_text)
        content_hash = _sha256_bytes((scan.get("sanitized") or raw_text).encode("utf-8"))
        if content_hash in seen:
            moved = _safe_move(entry, dz / "processed")
            skipped += 1
            items.append({"file": entry.name, "action": "duplicate_skipped", "moved_to": moved.name})
            continue

        res = intel_bus.sync_intel_content(
            bridge_root,
            raw_text,
            source_label=f"dropzone:{entry.name}",
            kind=kind,
        )
        seen.add(content_hash)
        if res.get("quarantined"):
            moved = _safe_move(entry, dz / "quarantined")
            quarantined += 1
            items.append({
                "file": entry.name,
                "action": "quarantined",
                "intel_id": res.get("item", {}).get("intel_id", ""),
                "reasons": res.get("item", {}).get("reasons", []),
                "moved_to": moved.name,
            })
        elif res.get("ok"):
            moved = _safe_move(entry, dz / "processed")
            synced += 1
            items.append({
                "file": entry.name,
                "action": "synced",
                "intel_id": res.get("item", {}).get("intel_id", ""),
                "moved_to": moved.name,
            })
        else:
            skipped += 1
            items.append({"file": entry.name, "action": "failed", "error": res.get("error", "sync_failed")})

    return {
        "ok": True,
        "dropzone": str(dz),
        "synced": synced,
        "skipped": skipped,
        "quarantined": quarantined,
        "items": items,
    }


def ingest_from_doc(
    bridge_root: Path,
    *,
    doc_name: Optional[str] = None,
    remote: str = "gdrive:",
    search_root: str = "",
    kind: str = "radar",
    dry_run: bool = False,
) -> Dict[str, Any]:
    if dry_run:
        return {"ok": True, "action": "would_pull_doc", "remote": remote, "doc_name": doc_name or ""}
    import agent_guard as _ag

    pulled = _ag.pull_doc_for_scheduled_intake(
        bridge_root,
        schedule_id="intel-sync",
        doc_name=doc_name,
        remote=remote,
        search_root=search_root,
        latest=True,
    )
    content = str(pulled.get("content") or "")
    scan = intel_bus.scan_and_sanitize_intel(content)
    content_hash = _sha256_bytes((scan.get("sanitized") or content).encode("utf-8"))
    if content_hash in _existing_hashes(bridge_root):
        return {"ok": True, "action": "duplicate_skipped", "source_doc": str(pulled.get("source_doc") or "")}
    res = intel_bus.sync_intel_content(
        bridge_root,
        content,
        source_label=str(pulled.get("source_doc") or "gdrive-doc"),
        kind=kind,
    )
    return {
        "ok": bool(res.get("ok")),
        "action": "quarantined" if res.get("quarantined") else "synced",
        "source_doc": str(pulled.get("source_doc") or ""),
        "intel_id": res.get("item", {}).get("intel_id", ""),
    }


def run_overnight_radar(
    bridge_root: Path,
    *,
    bridge_script: Path,
    prompt: str = DEFAULT_RADAR_PROMPT,
    skill: str = DEFAULT_RADAR_SKILL,
    tool_mode: str = DEFAULT_RADAR_TOOL_MODE,
    timeout_s: int = DEFAULT_RADAR_TIMEOUT_S,
    kind: str = "radar",
    dry_run: bool = False,
) -> Dict[str, Any]:
    cmd = [
        sys.executable,
        str(bridge_script),
        "--bridge-root",
        str(bridge_root),
        "--no-sync",
        "run",
        prompt,
        "--mode",
        "auto",
        "--tool-mode",
        tool_mode,
        "--skill",
        skill,
        "--timeout",
        str(max(60, int(timeout_s))),
    ]
    if dry_run:
        return {"ok": True, "action": "would_run_radar", "skill": skill, "tool_mode": tool_mode, "timeout_s": timeout_s}

    started = time.time()
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=max(90, int(timeout_s) + 60),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "action": "radar_timeout",
            "elapsed_s": round(time.time() - started, 2),
        }
    elapsed_s = round(time.time() - started, 2)
    raw_out = (proc.stdout or "").strip()
    if proc.returncode != 0 or not raw_out:
        return {
            "ok": False,
            "action": "radar_failed",
            "returncode": proc.returncode,
            "elapsed_s": elapsed_s,
            "stderr": (proc.stderr or "")[:400],
        }

    reply_text = raw_out
    with contextlib.suppress(ValueError):
        parsed = json.loads(raw_out)
        if isinstance(parsed, dict):
            st = str(parsed.get("status") or "").strip().upper()
            if parsed.get("ok") is False or st in ("ERROR", "FAILED", "TIMEOUT", "FAILED_TIMEOUT"):
                return {
                    "ok": False,
                    "action": "radar_failed",
                    "elapsed_s": elapsed_s,
                    "error": str(parsed.get("error") or parsed.get("error_code") or st)[:400],
                }
            cand = parsed.get("reply") or parsed.get("content") or parsed.get("output") or ""
            if isinstance(cand, str) and cand.strip():
                reply_text = cand.strip()

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    intel_id = f"daily-radar-{today}"
    res = intel_bus.sync_intel_content(
        bridge_root,
        reply_text,
        source_label=f"web-gemini:{skill.lstrip('@')}",
        kind=kind,
        intel_id=intel_id,
    )
    return {
        "ok": bool(res.get("ok")),
        "action": "quarantined" if res.get("quarantined") else "synced",
        "intel_id": res.get("item", {}).get("intel_id", intel_id),
        "elapsed_s": elapsed_s,
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="proactive_intel_runner", description="Proactive Web Gemini & Gemini.app intel runner")
    p.add_argument("--bridge-root", default=None, help="Override bridge_work root")
    p.add_argument("--dropzone", default=None, help="Directory to watch/ingest .md/.txt drops (e.g. from Gemini.app)")
    p.add_argument("--from-doc", action="store_true", default=False, help="Pull latest exported Google Doc via rclone")
    p.add_argument("--doc-name", default=None, help="Optional Google Doc name filter for --from-doc")
    p.add_argument("--remote", default="gdrive:", help="rclone remote prefix for --from-doc")
    p.add_argument("--search-root", default="", help="Optional remote folder for --from-doc")
    p.add_argument("--run-radar", action="store_true", default=False, help="Run Web Gemini Deep Research radar")
    p.add_argument("--skill", default=DEFAULT_RADAR_SKILL, help="Pinned Web Gemini skill slug")
    p.add_argument("--tool-mode", default=DEFAULT_RADAR_TOOL_MODE, help="Gemini Web tool mode")
    p.add_argument("--timeout", type=int, default=DEFAULT_RADAR_TIMEOUT_S, help="Radar timeout in seconds")
    p.add_argument("--prompt", default=DEFAULT_RADAR_PROMPT, help="Radar prompt override")
    p.add_argument("--prompt-file", default=None, help="Optional file containing radar prompt")
    p.add_argument("--kind", default="radar", choices=intel_bus.VALID_INTEL_KINDS, help="Default intel category")
    p.add_argument("--dry-run", action="store_true", default=False, help="Preview actions without running network or moving files")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if not (args.dropzone or args.from_doc or args.run_radar):
        print(json.dumps({"ok": False, "error": "Specify at least one of --dropzone, --from-doc, or --run-radar"}, indent=2))
        return 2

    bridge_root = resolve_bridge_root(args.bridge_root)
    lock_fh = None if args.dry_run else _acquire_lock(bridge_root)
    if not args.dry_run and lock_fh is None:
        print(json.dumps({"ok": True, "skipped": "locked"}, indent=2))
        return 0

    summary: Dict[str, Any] = {
        "ok": True,
        "ts_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "dry_run": bool(args.dry_run),
    }
    try:
        if args.dropzone:
            dz_res = ingest_dropzone(bridge_root, Path(args.dropzone), kind=args.kind, dry_run=args.dry_run)
            summary["dropzone"] = dz_res
            if not dz_res.get("ok"):
                summary["ok"] = False

        if args.from_doc:
            try:
                doc_res = ingest_from_doc(
                    bridge_root,
                    doc_name=args.doc_name,
                    remote=args.remote,
                    search_root=args.search_root,
                    kind=args.kind,
                    dry_run=args.dry_run,
                )
            except Exception as exc:
                doc_res = {"ok": False, "error": str(exc)}
            summary["from_doc"] = doc_res
            if not doc_res.get("ok"):
                summary["ok"] = False

        if args.run_radar:
            prompt = args.prompt
            if args.prompt_file:
                prompt = Path(args.prompt_file).expanduser().read_text(encoding="utf-8").strip() or prompt
            bridge_script = Path(__file__).resolve().parent / "bridge.py"
            radar_res = run_overnight_radar(
                bridge_root,
                bridge_script=bridge_script,
                prompt=prompt,
                skill=args.skill,
                tool_mode=args.tool_mode,
                timeout_s=args.timeout,
                kind=args.kind,
                dry_run=args.dry_run,
            )
            summary["radar"] = radar_res
            if not radar_res.get("ok"):
                summary["ok"] = False

        pending_info = intel_bus.list_intel_items(bridge_root, status="pending")
        summary["pending_total"] = int(pending_info.get("count") or 0)
    finally:
        if lock_fh is not None:
            with contextlib.suppress(OSError):
                if fcntl is not None:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                lock_fh.close()

    print(json.dumps(summary, indent=2))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
