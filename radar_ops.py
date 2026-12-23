#!/usr/bin/env python3
"""Frontier Radar CLI operations, Track A dropzone/doc sync, and P3 governor integration.

Subcommands:
  agy-bridge radar init    -- write default multi-project radar_registry.json
  agy-bridge radar sync    -- drain Track A dropzone / Google Doc / governed sources
  agy-bridge radar ingest  -- ingest a quarantined capture file or text through L3A + L3B
  agy-bridge radar brief   -- on-demand <=3 cards / <=600 tokens brief (0 always-on tax)
  agy-bridge radar list    -- list active cards for a project
  agy-bridge radar show    -- inspect full radar_card.v1 JSON for one card
  agy-bridge radar decide  -- human-only status transition (WATCH -> PROTOTYPE|ADOPT|REJECT)
  agy-bridge radar doctor  -- surface FETCH_FAILED / AUTH_REQUIRED / breaker alerts
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from _bridge_util import (
    _atomic_write_json,
    _pid_alive,
    _utc_now_iso,
    flock_exclusive,
    flock_unlock,
    resolve_bridge_root,
    uuid4_hex,
)
import radar_gate
import radar_registry

VALID_DROPZONE_EXTS = (".md", ".txt", ".json")
DEFAULT_P3_LEASE_TTL_S = 900.0
CADENCE_SECONDS = {
    "12h": 43200.0,
    "daily": 86400.0,
    "weekly": 604800.0,
}
# Fixed wall-clock slots (launchd StartCalendarInterval / systemd OnCalendar) fire exactly one
# cadence apart, but the previous run's finished_at is later than its slot by the run duration.
# Without a grace window, elapsed is always slightly < interval and the whole round is skipped
# (effective cadence doubles). Grace = min(1h, 10% of interval).
CADENCE_GRACE_MAX_S = 3600.0
CADENCE_GRACE_RATIO = 0.10
ACCOUNT_URL_ENV = "AGY_BRIDGE_RADAR_ACCOUNT_URL"
_OUTER_JSON_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*\n(.*?)\n```\s*$", re.S | re.I)


def _is_synthetic_env(explicit: bool = False) -> bool:
    if explicit:
        return True
    return str(os.environ.get("AGY_BRIDGE_SYNTHETIC") or "").strip().lower() in ("1", "true", "yes")


def _resolve_roots(
    *,
    bridge_root: Optional[str] = None,
    radar_root: Optional[str] = None,
    registry_path: Optional[str] = None,
) -> Tuple[Path, Path, Path]:
    b_root = resolve_bridge_root(bridge_root)
    if radar_root and str(radar_root).strip():
        r_root = radar_registry.resolve_radar_root(radar_root)
    elif bridge_root and str(bridge_root).strip():
        r_root = radar_registry.resolve_radar_root(bridge_root=b_root)
    else:
        r_root = radar_registry.resolve_radar_root()
    reg_path = radar_registry.resolve_registry_path(
        registry_path,
        radar_root=r_root,
        bridge_root=b_root,
    )
    return b_root, r_root, reg_path


def _read_regular_file_nofollow(path: Path, max_bytes: int = radar_gate.MAX_RAW_CAPTURE_BYTES) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("not_regular_file")
        if st.st_size <= 0 or st.st_size > max_bytes:
            raise ValueError(f"invalid_file_size:{st.st_size}")
        chunks: List[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f"exceeds_max_bytes:{total}")
            chunks.append(chunk)
        return b"".join(chunks).decode("utf-8", errors="replace")
    finally:
        os.close(fd)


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


@contextlib.contextmanager
def acquire_p3_lease(
    radar_root: Path,
    *,
    ttl_s: float = DEFAULT_P3_LEASE_TTL_S,
):
    """Cross-process single-flight P3 mutex with PID/TTL stale-lease recovery."""
    radar_gate.ensure_radar_layout(radar_root)
    lock_path = radar_root / ".p3_radar.lock"
    lease_path = radar_root / ".p3_radar.lease.json"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    acquired = False
    try:
        try:
            flock_exclusive(fd, nonblocking=True)
            acquired = True
        except OSError:
            yield False, "p3_lock_busy"
            return
        now_ts = time.time()
        if lease_path.is_file():
            with contextlib.suppress(OSError, ValueError):
                old = json.loads(lease_path.read_text(encoding="utf-8"))
                old_pid = int(old.get("pid") or 0)
                old_exp = float(old.get("expires_at") or 0.0)
                if old_pid > 0 and old_pid != os.getpid() and old_exp > now_ts and _pid_alive(old_pid):
                    yield False, f"p3_lease_held:pid={old_pid}"
                    return
        _atomic_write_json(
            lease_path,
            {
                "pid": os.getpid(),
                "acquired_at": _utc_now_iso(),
                "expires_at": now_ts + max(30.0, float(ttl_s)),
            },
            mode=0o600,
            dir_mode=0o700,
        )
        try:
            yield True, "acquired"
        finally:
            with contextlib.suppress(OSError):
                if lease_path.is_file():
                    cur = json.loads(lease_path.read_text(encoding="utf-8"))
                    if int(cur.get("pid") or 0) == os.getpid():
                        lease_path.unlink()
    finally:
        if acquired:
            with contextlib.suppress(OSError):
                flock_unlock(fd)
        os.close(fd)


def check_p3_governor_gate(
    bridge_root: Path,
    radar_root: Path,
    *,
    source_key: str = "",
    synthetic: bool = False,
) -> Dict[str, Any]:
    """Query swarm_sidecar P3 eligibility before any Web/shared-pool Radar work."""
    try:
        import swarm_sidecar
        if hasattr(swarm_sidecar, "evaluate_p3_radar_eligibility"):
            return swarm_sidecar.evaluate_p3_radar_eligibility(
                bridge_root,
                radar_root=radar_root,
                source_key=source_key,
                synthetic=synthetic,
            )
    except Exception as exc:
        return {"allowed": False, "reason": f"governor_unavailable:{type(exc).__name__}"}
    return {"allowed": False, "reason": "governor_missing_p3_gate"}


def _detect_local_llm_endpoint() -> Tuple[Optional[str], str]:
    try:
        import pool_router
        prof = pool_router.detect_host_capability_profile(allow_live_probe=False)
        url = str(prof.get("local_llm_url") or "").strip()
        model = str(prof.get("local_llm_model") or "").strip()
        if url:
            return url, model
    except Exception:
        pass
    return None, ""


def _classify_fetch_error(exc: Exception) -> Tuple[str, str]:
    msg = str(exc or "").lower()
    if any(tok in msg for tok in ("auth", "login", "captcha", "/sorry", "401", "403", "signed_out", "sign in")):
        return "AUTH_REQUIRED", type(exc).__name__
    return "FETCH_FAILED", type(exc).__name__


def sync_dropzone(
    radar_root: Path,
    registry: Mapping[str, Any],
    dropzone_dir: Path,
    *,
    topic_id: str = "",
    project_id: Optional[str] = None,
    use_local_llm: bool = False,
    local_llm_url: Optional[str] = None,
    local_llm_model: str = "",
    synthetic: bool = False,
    dry_run: bool = False,
    now_iso: Optional[str] = None,
) -> Dict[str, Any]:
    """Drain Track A dropzone (.md/.txt/.json) through L2 quarantine + L3A + L3B sole publisher."""
    dz = Path(dropzone_dir).expanduser()
    if not dz.exists():
        return {"ok": True, "dropzone": str(dz), "processed": 0, "published": 0, "blocked": 0, "skipped": 0, "items": []}
    if dz.is_symlink() or not dz.is_dir():
        return {"ok": False, "dropzone": str(dz), "error": "dropzone must be a regular directory"}

    processed = 0
    published = 0
    blocked = 0
    skipped = 0
    items: List[Dict[str, Any]] = []

    for entry in sorted(dz.iterdir()):
        if entry.name.startswith(".") or entry.is_dir() or entry.is_symlink():
            continue
        if entry.suffix.lower() not in VALID_DROPZONE_EXTS:
            continue
        try:
            raw_text = _read_regular_file_nofollow(entry)
        except (OSError, ValueError) as exc:
            skipped += 1
            items.append({"file": entry.name, "action": "skipped_invalid", "error": str(exc)})
            continue
        if dry_run:
            items.append({"file": entry.name, "action": "would_ingest", "bytes": len(raw_text.encode("utf-8"))})
            continue
        res = radar_gate.ingest_raw_capture(
            radar_root,
            registry,
            raw_text,
            topic_id=topic_id,
            project_id=project_id,
            source_kind="dropzone",
            use_local_llm=use_local_llm,
            local_llm_url=local_llm_url,
            local_llm_model=local_llm_model,
            synthetic=synthetic,
            now_iso=now_iso,
        )
        processed += 1
        st = str(res.get("status") or "")
        if st == "INJECTION_BLOCKED":
            moved = _safe_move(entry, dz / "quarantined")
            blocked += 1
            items.append({"file": entry.name, "status": st, "run_id": res.get("run_id"), "moved_to": moved.name})
        else:
            moved = _safe_move(entry, dz / "processed")
            if res.get("published"):
                published += len(res["published"])
            elif res.get("skipped"):
                skipped += len(res["skipped"])
            elif res.get("blocked"):
                blocked += len(res["blocked"])
            items.append({"file": entry.name, "status": st, "run_id": res.get("run_id"), "moved_to": moved.name})

    return {
        "ok": True,
        "dropzone": str(dz),
        "processed": processed,
        "published": published,
        "blocked": blocked,
        "skipped": skipped,
        "items": items,
    }


def sync_from_doc(
    bridge_root: Path,
    radar_root: Path,
    registry: Mapping[str, Any],
    *,
    doc_name: Optional[str] = None,
    remote: str = "gdrive:",
    search_root: str = "",
    topic_id: str = "",
    project_id: Optional[str] = None,
    use_local_llm: bool = False,
    local_llm_url: Optional[str] = None,
    local_llm_model: str = "",
    synthetic: bool = False,
    dry_run: bool = False,
    now_iso: Optional[str] = None,
) -> Dict[str, Any]:
    """Drain Track A exported Google Doc from Web Gemini Scheduled Actions via agent_guard."""
    source_key = f"from_doc:{topic_id or 'all'}"
    if dry_run:
        return {"ok": True, "action": "would_pull_doc", "remote": remote, "doc_name": doc_name or ""}
    open_brk, brk_info = radar_gate.is_source_breaker_open(radar_root, source_key, synthetic=synthetic)
    if open_brk:
        return {"ok": False, "status": "BREAKER_OPEN", "breaker": brk_info}
    run_id = f"doc-{uuid4_hex()[:10]}"
    try:
        import agent_guard
        pulled = agent_guard.pull_doc_for_scheduled_intake(
            bridge_root,
            schedule_id="frontier-radar",
            doc_name=doc_name,
            remote=remote,
            search_root=search_root,
            latest=True,
        )
        content = str(pulled.get("content") or "")
        if not content.strip():
            raise ValueError("empty_exported_doc")
    except Exception as exc:
        st, err_code = _classify_fetch_error(exc)
        rec = radar_gate.record_run_status(
            radar_root,
            run_id=run_id,
            topic_id=topic_id,
            source_kind="from_doc",
            source_key=source_key,
            status=st,
            error_code=err_code,
            error_detail=str(exc),
            synthetic=synthetic,
            now_iso=now_iso,
        )
        return {"ok": False, "status": st, "error_code": err_code, "error": str(exc), "record": rec}

    return radar_gate.ingest_raw_capture(
        radar_root,
        registry,
        content,
        run_id=run_id,
        topic_id=topic_id,
        project_id=project_id,
        source_kind="from_doc",
        use_local_llm=use_local_llm,
        local_llm_url=local_llm_url,
        local_llm_model=local_llm_model,
        synthetic=synthetic,
        now_iso=now_iso,
    )


def cadence_remaining_s(interval_s: float, elapsed_s: float) -> float:
    """Seconds until a topic is due, measured to the grace-adjusted boundary; <= 0 means due now."""
    interval_s = max(0.0, float(interval_s))
    elapsed_s = max(0.0, float(elapsed_s))
    grace = min(CADENCE_GRACE_MAX_S, float(interval_s) * CADENCE_GRACE_RATIO)
    return (float(interval_s) - grace) - float(elapsed_s)


def resolve_account_url(registry: Mapping[str, Any]) -> str:
    """Optional Gemini account pin: env wins over registry defaults.account_url; empty = pool default."""
    env = str(os.environ.get(ACCOUNT_URL_ENV) or "").strip()
    url = env or str((registry.get("defaults") or {}).get("account_url") or "").strip()
    if not url:
        return ""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or parts.netloc != "gemini.google.com" or parts.query or parts.fragment or not parts.path.endswith("/app"):
        print(f"radar: ignoring invalid account_url {url!r} (expected https://gemini.google.com/[u/N/]app)", file=sys.stderr)
        return ""
    return url


def _last_topic_ok_epoch(radar_root: Path, topic_id: str, *, synthetic: bool = False) -> float:
    db_path = radar_gate.state_db_path(radar_root)
    if not db_path.is_file():
        return 0.0
    conn = radar_gate._open_conn(db_path)
    try:
        row = conn.execute(
            "SELECT finished_at FROM radar_runs WHERE topic_id = ? AND status = 'OK' AND synthetic = ? ORDER BY finished_at DESC LIMIT 1",
            (str(topic_id), 1 if synthetic else 0),
        ).fetchone()
        if not row:
            return 0.0
        dt = radar_gate._now_dt(str(row["finished_at"]))
        return dt.timestamp()
    finally:
        conn.close()


def _build_public_topic_prompt(
    topic: Mapping[str, Any],
    *,
    max_age_days: int = 14,
    subscribers: Sequence[Mapping[str, Any]] = (),
) -> str:
    """Build a strictly PUBLIC-ONLY research prompt aligned to each project's north-star and active iteration goals."""
    tid = str(topic.get("topic_id") or "")
    queries = "; ".join(str(q) for q in (topic.get("public_queries") or ()))
    sources = ", ".join(str(s) for s in (topic.get("sources") or ()))
    goal_bits: List[str] = []
    avoid_bits: List[str] = []
    for proj in subscribers:
        ns = str(proj.get("north_star") or "").strip()
        if ns and ns not in goal_bits:
            goal_bits.append(ns)
        for f in (proj.get("iteration_focus") or ()):
            fs = str(f).strip()
            if fs and fs not in goal_bits:
                goal_bits.append(fs)
        for sd in (proj.get("stop_doing") or ()):
            sds = str(sd).strip()
            if sds and sds not in avoid_bits:
                avoid_bits.append(sds)
    focus_clause = f" Target engineering focus: {'; '.join(goal_bits[:6])}." if goal_bits else ""
    avoid_clause = f" Exclude out-of-scope hype/topics: {'; '.join(avoid_bits[:5])}." if avoid_bits else ""
    return (
        f"Public frontier technology scan for topic '{tid}' over the last {max_age_days} days. "
        f"Sources: {sources}. Public queries: {queries}.{focus_clause}{avoid_clause} "
        "Search the live web for at most 3 high-signal primary engineering releases or papers published in the last 14 days "
        "(must have primary arXiv, DOI, or GitHub release URL; treat X/Twitter as lead-only). "
        "Return ONLY one raw JSON object (no markdown fences, no prose, no code blocks) with key 'cards' containing a JSON list. "
        "Each card object must include: id, version, published_at (YYYY-MM-DD), "
        "source ({kind: 'arxiv'|'github'|'doi', primary_url: plain https URL without markdown brackets, lead_url, authors, org}), "
        "license ({paper_spdx, code_spdx, weights_spdx, assets_spdx, transitive_risk}; use 'NONE' when no separate paper/weights/assets exist, 'UNKNOWN' only if present without a stated license), "
        "scores ({primary_evidence, quantitative_delta, domain_match: floats strictly in 0.0-1.0 NOT 0-10; relevance, evidence, transferability: ints 1-5}), "
        "claim (<=240 chars plain text), evidence (<=280 chars quantitative metrics)."
    )


def _extract_cards_from_reply(reply_text: str) -> List[Dict[str, Any]]:
    raw = str(reply_text or "").strip()
    if not raw:
        return []
    # Strip only a single outer JSON fence if the model wrapped its JSON output.
    m = _OUTER_JSON_FENCE_RE.match(raw)
    if m:
        raw = m.group(1).strip()
    elif not raw.startswith("{") and not raw.startswith("["):
        first_brace = raw.find("{")
        last_brace = raw.rfind("}")
        if first_brace >= 0 and last_brace > first_brace:
            raw = raw[first_brace : last_brace + 1].strip()
    parsed = json.loads(raw)
    if isinstance(parsed, list):
        return [x for x in parsed if isinstance(x, dict)]
    if isinstance(parsed, dict):
        if isinstance(parsed.get("cards"), list):
            return [x for x in parsed["cards"] if isinstance(x, dict)]
        return [parsed]
    return []


def sync_topics(
    bridge_root: Path,
    radar_root: Path,
    registry: Mapping[str, Any],
    *,
    topic_filter: str = "",
    project_filter: Optional[str] = None,
    tool_mode: str = "",
    timeout_s: int = 240,
    force: bool = False,
    respect_p3_gate: bool = True,
    use_local_llm: bool = False,
    local_llm_url: Optional[str] = None,
    local_llm_model: str = "",
    synthetic: bool = False,
    dry_run: bool = False,
    now_iso: Optional[str] = None,
) -> Dict[str, Any]:
    """Track B P3-governed active public topic scan via Web Gemini -> L2 quarantine -> L3B sole publisher."""
    now_dt = radar_gate._now_dt(now_iso)
    now_epoch = now_dt.timestamp()
    defaults = registry.get("defaults") or {}
    max_age_days = int(defaults.get("max_age_days", 14))
    bridge_script = Path(__file__).resolve().parent / "bridge.py"

    allowed_topics = None
    if project_filter:
        proj = radar_registry.get_project(registry, project_filter)
        allowed_topics = set(proj.get("topics") or ())

    results: List[Dict[str, Any]] = []
    published_total = 0
    failed_total = 0
    account_url = resolve_account_url(registry)

    for topic in registry.get("topics") or ():
        tid = str(topic.get("topic_id") or "")
        if topic_filter and tid != topic_filter.strip().lower():
            continue
        if allowed_topics is not None and tid not in allowed_topics:
            continue
        cadence = str(topic.get("cadence") or "daily").lower()
        if cadence == "manual" and not force:
            results.append({"topic_id": tid, "action": "skipped_manual"})
            continue
        interval_s = CADENCE_SECONDS.get(cadence, 86400.0)
        if not force:
            last_ok = _last_topic_ok_epoch(radar_root, tid, synthetic=synthetic)
            if last_ok > 0.0:
                remaining = cadence_remaining_s(interval_s, now_epoch - last_ok)
                if remaining > 0.0:
                    results.append({"topic_id": tid, "action": "skipped_cadence", "next_due_in_s": round(remaining, 1)})
                    continue

        source_key = f"web_radar:{tid}"
        is_open, brk = radar_gate.is_source_breaker_open(radar_root, source_key, synthetic=synthetic, now_epoch=now_epoch)
        if is_open:
            results.append({"topic_id": tid, "action": "skipped_breaker_open", "breaker": brk})
            continue

        if respect_p3_gate and not dry_run:
            gate = check_p3_governor_gate(bridge_root, radar_root, source_key=source_key, synthetic=synthetic)
            if not gate.get("allowed"):
                results.append({"topic_id": tid, "action": "deferred_p3_governor", "reason": gate.get("reason")})
                continue

        subscribers = radar_registry.projects_for_topic(registry, tid)
        prompt = _build_public_topic_prompt(topic, max_age_days=max_age_days, subscribers=subscribers)
        if dry_run:
            results.append({"topic_id": tid, "action": "would_sync_topic", "cadence": cadence, "tool_mode": tool_mode or "web_search"})
            continue

        run_id = f"topic-{tid}-{now_dt.strftime('%Y%m%d-%H%M%S')}"
        cmd = [
            sys.executable,
            "-B",
            str(bridge_script),
            "--bridge-root",
            str(bridge_root),
            "--no-sync",  # radar is local-only: launchd PATH has no rclone, and no Drive remote is needed
            "run",
            prompt,
            "--mode",
            "auto",
            "--type",
            "research",
            "--model",
            "4 Hydrogen",
            "--thinking",
            "High",
            "--title",
            f"Frontier Radar: {tid}",
            "--timeout",
            str(max(90, int(timeout_s))),
            "--no-cache",
        ]
        if tool_mode:
            cmd.extend(["--tool-mode", tool_mode])
        if account_url:
            cmd.extend(["--account-url", account_url])
        if synthetic:
            cmd.append("--synthetic")

        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=max(120, int(timeout_s) + 60),
                check=False,
            )
            raw_out = (proc.stdout or "").strip()
            if proc.returncode != 0 or not raw_out:
                raise RuntimeError(f"bridge_exit={proc.returncode}: {(proc.stderr or raw_out)[:300]}")
            reply_text = raw_out
            with contextlib.suppress(ValueError):
                parsed_out = json.loads(raw_out)
                if isinstance(parsed_out, dict):
                    st_out = str(parsed_out.get("status") or "").upper()
                    if parsed_out.get("ok") is False or st_out in ("ERROR", "FAILED", "TIMEOUT", "FAILED_TIMEOUT"):
                        raise RuntimeError(str(parsed_out.get("error") or parsed_out.get("error_code") or st_out))
                    reply_text = str(parsed_out.get("result_md") or parsed_out.get("reply") or parsed_out.get("content") or raw_out)
            cards = _extract_cards_from_reply(reply_text)
        except Exception as exc:
            failed_total += 1
            st_fail, err_code = _classify_fetch_error(exc)
            radar_gate.record_run_status(
                radar_root,
                run_id=run_id,
                topic_id=tid,
                source_kind="web_radar",
                source_key=source_key,
                status=st_fail,
                error_code=err_code,
                error_detail=str(exc),
                synthetic=synthetic,
                now_iso=now_iso,
            )
            results.append({"topic_id": tid, "status": st_fail, "error": str(exc)[:240]})
            continue

        if not cards:
            radar_gate.record_run_status(
                radar_root,
                run_id=run_id,
                topic_id=tid,
                source_kind="web_radar",
                source_key=source_key,
                status="OK",
                synthetic=synthetic,
                now_iso=now_iso,
            )
            results.append({"topic_id": tid, "status": "OK", "cards_found": 0, "published": 0})
            continue

        topic_pub = 0
        topic_items: List[Dict[str, Any]] = []
        for idx, card_dict in enumerate(cards[:5]):
            card_dict.setdefault("topic_id", tid)
            ing = radar_gate.ingest_raw_capture(
                radar_root,
                registry,
                json.dumps(card_dict, ensure_ascii=True),
                run_id=f"{run_id}-{idx}",
                topic_id=tid,
                project_id=project_filter,
                source_kind=str((card_dict.get("source") or {}).get("kind") or "web"),
                use_local_llm=use_local_llm,
                local_llm_url=local_llm_url,
                local_llm_model=local_llm_model,
                synthetic=synthetic,
                now_iso=now_iso,
            )
            pub_n = len(ing.get("published") or ())
            topic_pub += pub_n
            published_total += pub_n
            topic_items.append({
                "status": ing.get("status"),
                "published": pub_n,
                "skipped": len(ing.get("skipped") or ()),
                "blocked": len(ing.get("blocked") or ()),
                "reason": ing.get("reason") or "",
            })
        radar_gate.record_run_status(
            radar_root,
            run_id=run_id,
            topic_id=tid,
            source_kind="web_radar",
            source_key=source_key,
            status="OK",
            synthetic=synthetic,
            now_iso=now_iso,
        )
        results.append({"topic_id": tid, "status": "OK", "cards_found": len(cards), "published": topic_pub, "items": topic_items})

    return {
        "ok": failed_total == 0,
        "published": published_total,
        "failed": failed_total,
        "topics": results,
    }


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--bridge-root", default=None, help="Override bridge_work root")
    common.add_argument("--radar-root", default=None, help="Override out-of-repo radar_work root")
    common.add_argument("--registry", default=None, help="Path to radar_registry.json")
    common.add_argument("--synthetic", action="store_true", default=False, help="Isolate run from production telemetry")
    common.add_argument("--json", action="store_true", default=False, help="Emit machine-readable JSON")

    p = argparse.ArgumentParser(prog="agy-bridge radar", description="Multi-project Frontier Radar (Wave 11)", parents=[common])
    sub = p.add_subparsers(dest="radar_cmd", required=True)

    p_init = sub.add_parser("init", parents=[common], help="Write default multi-project radar_registry.json")
    p_init.add_argument("--overwrite", action="store_true", default=False, help="Overwrite existing registry")

    p_sync = sub.add_parser("sync", parents=[common], help="Drain Track A dropzone/doc or P3-governed topic scan")
    p_sync.add_argument("--source", choices=("dropzone", "from-doc", "topics", "all"), default="dropzone")
    p_sync.add_argument("--dropzone", default=None, help="Dropzone directory path")
    p_sync.add_argument("--doc-name", default=None, help="Optional Google Doc name filter")
    p_sync.add_argument("--remote", default="gdrive:", help="rclone remote prefix")
    p_sync.add_argument("--search-root", default="", help="Optional remote folder")
    p_sync.add_argument("--topic", default="", help="Optional topic_id hint")
    p_sync.add_argument("--project", default=None, help="Optional project filter")
    p_sync.add_argument("--tool-mode", default="", choices=("", "deep_research"), help="Optional Gemini Web tool mode for topic scan")
    p_sync.add_argument("--timeout", type=int, default=240, help="Per-topic timeout seconds")
    p_sync.add_argument("--force", action="store_true", default=False, help="Run topics immediately ignoring cadence interval")
    p_sync.add_argument("--no-p3-gate", action="store_true", default=False, help="Bypass P3 idle-slot deferral for manual interactive runs")
    p_sync.add_argument("--use-local-llm", action="store_true", default=False, help="Enable loopback oMLX/:11435 L3A extraction")
    p_sync.add_argument("--local-llm-url", default=None, help="Explicit loopback L3A URL")
    p_sync.add_argument("--local-llm-model", default="", help="Explicit L3A model name")
    p_sync.add_argument("--dry-run", action="store_true", default=False, help="Preview without writes")
    p_sync.add_argument("--now", default=None, help="Optional ISO-8601 clock override for deterministic tests")

    p_ing = sub.add_parser("ingest", parents=[common], help="Ingest a single capture file or raw text through L3A+L3B")
    p_ing.add_argument("--file", default=None, help="Capture file to ingest (UTF-8 JSON/text)")
    p_ing.add_argument("--text", default=None, help="Raw capture text to ingest")
    p_ing.add_argument("--run-id", default=None, help="Optional idempotent run_id")
    p_ing.add_argument("--topic", default="", help="Optional topic_id hint")
    p_ing.add_argument("--project", default=None, help="Optional target project override")
    p_ing.add_argument("--source-kind", default="", help="Source kind override (arxiv/github/doi/web)")
    p_ing.add_argument("--use-local-llm", action="store_true", default=False, help="Enable loopback oMLX/:11435 L3A extraction")
    p_ing.add_argument("--local-llm-url", default=None, help="Explicit loopback L3A URL")
    p_ing.add_argument("--local-llm-model", default="", help="Explicit L3A model name")
    p_ing.add_argument("--now", default=None, help="Optional ISO-8601 clock override for deterministic tests")

    p_brief = sub.add_parser("brief", parents=[common], help="On-demand <=3 cards / <=600 tokens project brief")
    p_brief.add_argument("--project", required=True, help="Target project id")
    p_brief.add_argument("--wave", default=None, help="Optional wave filter (e.g. F3, F4B)")
    p_brief.add_argument("--since", default=None, help="ISO-8601 timestamp or 'last_review'")
    p_brief.add_argument("--max-cards", type=int, default=None, help="Hard-capped at <=3")
    p_brief.add_argument("--max-tokens", type=int, default=None, help="Hard-capped at <=600")
    p_brief.add_argument("--mark-reviewed", action="store_true", default=False, help="Advance project last_review_at cursor")
    p_brief.add_argument("--now", default=None, help="Optional ISO-8601 clock override")

    p_list = sub.add_parser("list", parents=[common], help="List cards for a project")
    p_list.add_argument("--project", required=True, help="Target project id")
    p_list.add_argument("--status", default=None, choices=("WATCH", "PROTOTYPE", "ADOPT", "REJECT"))
    p_list.add_argument("--include-expired", action="store_true", default=False)
    p_list.add_argument("--now", default=None)

    p_show = sub.add_parser("show", parents=[common], help="Show full radar_card.v1 JSON for one card")
    p_show.add_argument("card_id", help="Card ID")
    p_show.add_argument("--project", required=True, help="Target project id")

    p_dec = sub.add_parser("decide", parents=[common], help="Human governance status transition for a card")
    p_dec.add_argument("card_id", help="Card ID")
    p_dec.add_argument("--project", required=True, help="Target project id")
    p_dec.add_argument("--status", required=True, choices=("WATCH", "PROTOTYPE", "ADOPT", "REJECT"))
    p_dec.add_argument("--reason", default="", help="Human rationale")
    p_dec.add_argument("--actor", default="human", help="Decision actor label")
    p_dec.add_argument("--now", default=None)

    p_doc = sub.add_parser("doctor", parents=[common], help="Check radar state health, breakers, and failure alerts")
    p_doc.add_argument("--include-synthetic", action="store_true", default=False, help="Include synthetic runs in alerts")
    p_doc.add_argument("--now", default=None)

    return p


def _emit(payload: Mapping[str, Any], *, as_json: bool, text_override: Optional[str] = None) -> None:
    if as_json or text_override is None:
        print(json.dumps(payload, indent=2, ensure_ascii=True))
    else:
        print(text_override)


def cli_main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    b_root, r_root, reg_path = _resolve_roots(
        bridge_root=args.bridge_root,
        radar_root=args.radar_root,
        registry_path=args.registry,
    )
    synthetic = _is_synthetic_env(bool(args.synthetic))
    cmd = args.radar_cmd

    if cmd == "init":
        radar_gate.ensure_radar_layout(r_root)
        written = radar_registry.write_default_registry(reg_path, overwrite=bool(args.overwrite))
        _emit({"ok": True, "radar_root": str(r_root), "registry_path": str(written)}, as_json=True)
        return 0

    if cmd == "doctor":
        reg: Optional[Dict[str, Any]] = None
        reg_err = ""
        if reg_path.is_file():
            try:
                reg = radar_registry.load_registry(reg_path)
            except radar_registry.RadarRegistryError as exc:
                reg_err = str(exc)
        rep = radar_gate.collect_doctor_report(
            r_root,
            reg,
            include_synthetic=bool(args.include_synthetic or synthetic),
            now_iso=args.now,
        )
        rep["registry_path"] = str(reg_path)
        rep["registry_exists"] = reg_path.is_file()
        if reg_err:
            rep["ok"] = False
            rep["status"] = "ALERT"
            rep["registry_error"] = reg_err
        _emit(rep, as_json=True)
        return 0 if rep.get("ok") else 1

    registry = radar_registry.load_registry(reg_path, allow_default_template=True)

    if cmd == "brief":
        res = radar_gate.build_project_brief(
            r_root,
            registry,
            args.project,
            wave=args.wave,
            since=args.since,
            max_cards=args.max_cards,
            max_tokens=args.max_tokens,
            mark_reviewed=bool(args.mark_reviewed),
            include_synthetic=synthetic,
            now_iso=args.now,
        )
        _emit(res, as_json=bool(args.json), text_override=res["brief_text"])
        return 0

    if cmd == "list":
        cards = radar_gate.list_project_cards(
            r_root,
            args.project,
            status=args.status,
            include_expired=bool(args.include_expired),
            include_synthetic=synthetic,
            now_iso=args.now,
        )
        payload = {"ok": True, "project": args.project, "count": len(cards), "cards": cards}
        _emit(payload, as_json=True)
        return 0

    if cmd == "show":
        card = radar_gate.get_card(r_root, args.project, args.card_id)
        if card is None:
            _emit({"ok": False, "error": f"Card not found: {args.card_id}"}, as_json=True)
            return 1
        _emit({"ok": True, "card": card}, as_json=True)
        return 0

    if cmd == "decide":
        res = radar_gate.decide_card(
            r_root,
            registry,
            card_id=args.card_id,
            project_id=args.project,
            new_status=args.status,
            reason=args.reason,
            actor=args.actor,
            now_iso=args.now,
        )
        _emit({"ok": True, **res}, as_json=True)
        return 0

    if cmd == "ingest":
        if args.file:
            raw_text = _read_regular_file_nofollow(Path(args.file).expanduser())
        elif args.text is not None:
            raw_text = str(args.text)
        else:
            _emit({"ok": False, "error": "Provide --file or --text"}, as_json=True)
            return 2
        llm_url, llm_model = args.local_llm_url, args.local_llm_model
        if args.use_local_llm and not llm_url:
            llm_url, auto_model = _detect_local_llm_endpoint()
            llm_model = llm_model or auto_model
        res = radar_gate.ingest_raw_capture(
            r_root,
            registry,
            raw_text,
            run_id=args.run_id,
            topic_id=args.topic,
            project_id=args.project,
            source_kind=args.source_kind,
            use_local_llm=bool(args.use_local_llm),
            local_llm_url=llm_url,
            local_llm_model=llm_model,
            synthetic=synthetic,
            now_iso=args.now,
        )
        _emit(res, as_json=True)
        return 0 if res.get("ok") else 1

    if cmd == "sync":
        with acquire_p3_lease(r_root) as (got_lease, lease_reason):
            if not got_lease:
                _emit({"ok": True, "skipped": True, "reason": lease_reason}, as_json=True)
                return 0
            llm_url, llm_model = args.local_llm_url, args.local_llm_model
            if args.use_local_llm and not llm_url:
                llm_url, auto_model = _detect_local_llm_endpoint()
                llm_model = llm_model or auto_model
            out: Dict[str, Any] = {"ok": True, "source": args.source, "synthetic": synthetic}
            if args.source in ("dropzone", "all"):
                dz_dir = Path(args.dropzone).expanduser() if args.dropzone else (r_root / "dropzone")
                dz_res = sync_dropzone(
                    r_root,
                    registry,
                    dz_dir,
                    topic_id=args.topic,
                    project_id=args.project,
                    use_local_llm=bool(args.use_local_llm),
                    local_llm_url=llm_url,
                    local_llm_model=llm_model,
                    synthetic=synthetic,
                    dry_run=bool(args.dry_run),
                    now_iso=args.now,
                )
                out["dropzone"] = dz_res
                if not dz_res.get("ok"):
                    out["ok"] = False
            if args.source in ("from-doc",):
                doc_res = sync_from_doc(
                    b_root,
                    r_root,
                    registry,
                    doc_name=args.doc_name,
                    remote=args.remote,
                    search_root=args.search_root,
                    topic_id=args.topic,
                    project_id=args.project,
                    use_local_llm=bool(args.use_local_llm),
                    local_llm_url=llm_url,
                    local_llm_model=llm_model,
                    synthetic=synthetic,
                    dry_run=bool(args.dry_run),
                    now_iso=args.now,
                )
                out["from_doc"] = doc_res
                if not doc_res.get("ok"):
                    out["ok"] = False
            if args.source in ("topics", "all"):
                topic_res = sync_topics(
                    b_root,
                    r_root,
                    registry,
                    topic_filter=args.topic,
                    project_filter=args.project,
                    tool_mode=args.tool_mode,
                    timeout_s=args.timeout,
                    force=bool(args.force),
                    respect_p3_gate=not bool(args.no_p3_gate),
                    use_local_llm=bool(args.use_local_llm),
                    local_llm_url=llm_url,
                    local_llm_model=llm_model,
                    synthetic=synthetic,
                    dry_run=bool(args.dry_run),
                    now_iso=args.now,
                )
                out["topics"] = topic_res
                if not topic_res.get("ok"):
                    out["ok"] = False
            _emit(out, as_json=True)
            return 0 if out["ok"] else 1

    return 2


if __name__ == "__main__":
    raise SystemExit(cli_main())
