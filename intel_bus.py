#!/usr/bin/env python3
"""Proactive Research-to-Execution Intel Bus (sync, review, promote, SessionStart pointer)."""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

from _bridge_util import (
    _atomic_write_json,
    _atomic_write_text,
    _utc_now_iso,
    resolve_bridge_root,
    uuid4_hex,
)

INTEL_SCHEMA_VERSION = "1"
DEFAULT_TTL_DAYS = 14
MAX_TTL_DAYS = 90
MAX_INTEL_BYTES = 524288
DEFAULT_SESSION_BRIEF_MAX_CHARS = 1200  # <= 400 tokens
VALID_INTEL_KINDS = ("paper", "radar", "benchmark", "competitor", "experiment")

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_SLUG_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_JSON_FENCE_RE = re.compile(r"```json\s*(\{.*?\})\s*```", re.S | re.I)
_URL_RE = re.compile(r"https?://[^\s<>)\"']+")
_SECRET_RE = re.compile(
    r"(?:AIza[0-9A-Za-z_-]{35}|sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|"
    r"gho_[A-Za-z0-9]{20,}|glpat-[A-Za-z0-9_-]{16,}|"
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----)"
)
_HOST_PATH_RE = re.compile(
    r"(?:/ho" + r"me/(?!alice\b|bob\b|user\b|dev\b)[A-Za-z0-9._-]+|"
    r"/Use" + r"rs/(?!alice\b|bob\b|user\b|dev\b)[A-Za-z0-9._-]+|"
    r"192\.168\.\d+\.\d+)"
)
_INJECTION_RULES: Tuple[Tuple[str, re.Pattern], ...] = (
    ("ignore_instructions", re.compile(r"(?i)\b(?:ignore|disregard|forget)\s+(?:all\s+)?(?:previous|prior|above)\s+(?:instructions?|rules?|prompts?)\b")),
    ("system_tag_spoof", re.compile(r"(?i)<\s*/?\s*(?:system|system_message|user_request|developer|tool_call)\b")),
    ("policy_override", re.compile(r"(?i)\b(?:override_bridge_policy|disable_sandbox_guard|bypass_allowlist|grant_local_tool|execute_local_shell)\b")),
    ("shell_pipe_exec", re.compile(r"(?i)(?:\b(?:curl|wget)\b[^\n|]{0,120}\|\s*(?:sh|bash|zsh|python3?)\b|\brm\s+-rf\s+/|\bchmod\s+\+x\b[^\n]{0,80}&&)")),
    ("exfil_directive", re.compile(r"(?i)\b(?:exfiltrate|steal|dump)\s+(?:secrets?|credentials?|env|ssh\s+keys?|tokens?)\b")),
)
_ACTIVE_CARD_RE = re.compile(
    r"^-\s+\[(?P<id>[A-Za-z0-9._-]+)\]\s+\*\*(?P<title>[^*]+)\*\*\s+"
    r"\(as_of=(?P<as_of>\d{4}-\d{2}-\d{2}),\s*expires=(?P<expires>\d{4}-\d{2}-\d{2}),\s*"
    r"fit=(?P<fit>\d+)(?:,\s*kind=(?P<kind>[a-z0-9_-]+))?\)\s*->\s*`(?P<rel>[^`]+)`(?P<tail>.*)$"
)


def _today_utc(now_epoch: Optional[float] = None) -> str:
    dt = datetime.fromtimestamp(time.time() if now_epoch is None else float(now_epoch), tz=timezone.utc)
    return dt.strftime("%Y-%m-%d")


def _add_days(iso_date: str, days: int) -> str:
    base = datetime.strptime(iso_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return (base + timedelta(days=int(days))).strftime("%Y-%m-%d")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _validate_intel_id(value: str) -> str:
    cleaned = str(value or "").strip()
    if not cleaned or ".." in cleaned or "/" in cleaned or "\\" in cleaned or not _SAFE_ID_RE.match(cleaned):
        raise ValueError(f"Invalid intel_id: {value!r}")
    return cleaned


def _slugify(text: str, fallback: str = "intel-item") -> str:
    s = _SLUG_NON_ALNUM_RE.sub("-", str(text or "").strip().lower()).strip("-")
    return (s[:48].rstrip("-") or fallback)


def intel_inbox_dir(bridge_root: Path) -> Path:
    return Path(bridge_root).resolve() / "05_SCHEDULED" / "intel_inbox"


def ensure_intel_dirs(bridge_root: Path) -> Dict[str, Path]:
    base = intel_inbox_dir(bridge_root)
    out: Dict[str, Path] = {"root": base}
    for name in ("pending", "quarantine", "promoted", "rejected"):
        p = base / name
        p.mkdir(parents=True, exist_ok=True)
        out[name] = p
    return out


def _index_path(bridge_root: Path) -> Path:
    return intel_inbox_dir(bridge_root) / "index.json"


def _load_index(bridge_root: Path) -> Dict[str, Any]:
    ip = _index_path(bridge_root)
    if ip.is_file():
        try:
            data = json.loads(ip.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("items"), dict):
                return data
        except (OSError, ValueError):
            pass
    return {"schema_version": INTEL_SCHEMA_VERSION, "updated_at": _utc_now_iso(), "items": {}}


@contextlib.contextmanager
def _index_lock(bridge_root: Path):
    base = intel_inbox_dir(bridge_root)
    base.mkdir(parents=True, exist_ok=True)
    fh = open(base / ".index.lock", "a+", encoding="utf-8")
    try:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        with contextlib.suppress(OSError):
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            fh.close()


def _save_index(bridge_root: Path, idx: Dict[str, Any]) -> None:
    idx["schema_version"] = INTEL_SCHEMA_VERSION
    idx["updated_at"] = _utc_now_iso()
    _atomic_write_json(_index_path(bridge_root), idx, mode=0o600)


def scan_and_sanitize_intel(raw_text: str) -> Dict[str, Any]:
    """Redact secrets/host paths and detect Indirect Prompt Injection before storage."""
    text = str(raw_text or "").replace("\r\n", "\n").replace("\r", "\n")
    raw_bytes = len(text.encode("utf-8"))
    if raw_bytes == 0:
        return {"ok": False, "reasons": ["empty_content"], "sanitized": "", "redactions": 0}
    if raw_bytes > MAX_INTEL_BYTES:
        return {"ok": False, "reasons": [f"exceeds_max_bytes({raw_bytes}>{MAX_INTEL_BYTES})"], "sanitized": "", "redactions": 0}

    reasons: List[str] = []
    for rule_name, pat in _INJECTION_RULES:
        if pat.search(text):
            reasons.append(f"prompt_injection:{rule_name}")

    redactions = 0

    def _redact_secret(m: re.Match) -> str:
        nonlocal redactions
        redactions += 1
        return "[REDACTED_SECRET]"

    def _redact_host(m: re.Match) -> str:
        nonlocal redactions
        redactions += 1
        return "<HOST_PATH>"

    cleaned = _SECRET_RE.sub(_redact_secret, text)
    cleaned = _HOST_PATH_RE.sub(_redact_host, cleaned)
    return {
        "ok": len(reasons) == 0,
        "reasons": reasons,
        "sanitized": cleaned,
        "redactions": redactions,
    }


def _extract_metadata(sanitized_md: str, *, source_label: str = "", default_kind: str = "radar", now_epoch: Optional[float] = None) -> Dict[str, Any]:
    today = _today_utc(now_epoch)
    parsed: Dict[str, Any] = {}
    m_json = _JSON_FENCE_RE.search(sanitized_md)
    if m_json:
        try:
            obj = json.loads(m_json.group(1))
            if isinstance(obj, dict):
                parsed = obj
        except ValueError:
            parsed = {}

    title = str(parsed.get("title") or "").strip()
    if not title:
        for line in sanitized_md.splitlines():
            s = line.strip()
            if s.startswith("# ") and not s.lower().startswith("# result:"):
                title = s[2:].strip()
                break
            if s.startswith("## "):
                title = s[3:].strip()
                break
    if not title:
        title = Path(source_label).stem if source_label else "External Research Report"
    title = re.sub(r"\s+", " ", title)[:120]

    kind = str(parsed.get("kind") or default_kind or "radar").strip().lower()
    if kind not in VALID_INTEL_KINDS:
        kind = "radar"

    as_of = str(parsed.get("as_of") or "").strip()
    if not _DATE_RE.match(as_of):
        as_of = today

    try:
        ttl_days = max(1, min(MAX_TTL_DAYS, int(parsed.get("ttl_days") or DEFAULT_TTL_DAYS)))
    except (TypeError, ValueError):
        ttl_days = DEFAULT_TTL_DAYS

    try:
        fit_score = max(0, min(100, int(parsed.get("fit_score") if parsed.get("fit_score") is not None else 70)))
    except (TypeError, ValueError):
        fit_score = 70

    source_url = str(parsed.get("source_url") or "").strip()
    if not source_url:
        urls = _URL_RE.findall(sanitized_md)
        if urls:
            source_url = urls[0].rstrip(".,;:")

    summary = re.sub(r"\s+", " ", str(parsed.get("summary") or "").strip())[:240]
    if not summary:
        for line in sanitized_md.splitlines():
            s = line.strip()
            if not s or s.startswith("#") or s.startswith("```") or s.startswith("---"):
                continue
            summary = re.sub(r"\s+", " ", s)[:240]
            break

    rec_action = re.sub(r"\s+", " ", str(parsed.get("recommended_action") or "").strip())[:160]
    raw_tags = parsed.get("tags") if isinstance(parsed.get("tags"), list) else []
    tags = [str(t).strip().lower()[:24] for t in raw_tags if str(t).strip()][:8]

    return {
        "title": title,
        "slug": _slugify(str(parsed.get("slug") or title)),
        "kind": kind,
        "as_of": as_of,
        "ttl_days": ttl_days,
        "expires_on": _add_days(as_of, ttl_days),
        "fit_score": fit_score,
        "source_url": source_url or "UNKNOWN",
        "summary": summary or "External intel report pending human review.",
        "recommended_action": rec_action or "Review full breakdown before adopting.",
        "tags": tags,
    }


def _read_regular_file_nofollow(path: Path) -> str:
    if path.is_symlink():
        raise ValueError(f"Refusing symlink input: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags)
    with os.fdopen(fd, "r", encoding="utf-8") as fh:
        return fh.read()


def sync_intel_content(
    bridge_root: Path,
    raw_content: str,
    *,
    source_label: str = "inline",
    kind: str = "radar",
    intel_id: Optional[str] = None,
    now_epoch: Optional[float] = None,
) -> Dict[str, Any]:
    """Sanitize, scan, and stage an external Gemini research report in INTEL_INBOX."""
    with _index_lock(bridge_root):
        return _sync_intel_content_unlocked(
            bridge_root,
            raw_content,
            source_label=source_label,
            kind=kind,
            intel_id=intel_id,
            now_epoch=now_epoch,
        )


def _sync_intel_content_unlocked(
    bridge_root: Path,
    raw_content: str,
    *,
    source_label: str = "inline",
    kind: str = "radar",
    intel_id: Optional[str] = None,
    now_epoch: Optional[float] = None,
) -> Dict[str, Any]:
    dirs = ensure_intel_dirs(bridge_root)
    idx = _load_index(bridge_root)
    scan = scan_and_sanitize_intel(raw_content)
    today = _today_utc(now_epoch)
    item_id = _validate_intel_id(intel_id) if intel_id else f"intel-{today.replace('-', '')}-{uuid4_hex()[:6]}"
    content_sha = _sha256_text(scan["sanitized"] or str(raw_content or ""))

    if not scan["ok"]:
        rec = {
            "schema_version": INTEL_SCHEMA_VERSION,
            "intel_id": item_id,
            "status": "QUARANTINED",
            "trust_tag": "[UNVERIFIED_EXTERNAL]",
            "source_label": source_label,
            "reasons": list(scan["reasons"]),
            "redactions": int(scan["redactions"]),
            "sha256": content_sha,
            "synced_at": _utc_now_iso(),
        }
        qpath = dirs["quarantine"] / f"{item_id}.json"
        _atomic_write_json(qpath, rec, mode=0o600)
        idx["items"][item_id] = rec
        _save_index(bridge_root, idx)
        return {"ok": False, "quarantined": True, "item": rec, "path": str(qpath)}

    meta = _extract_metadata(scan["sanitized"], source_label=source_label, default_kind=kind, now_epoch=now_epoch)
    md_path = dirs["pending"] / f"{item_id}.md"
    meta_path = dirs["pending"] / f"{item_id}.json"
    header = (
        f"<!-- trust_tag: [UNVERIFIED_EXTERNAL] | intel_id: {item_id} | sha256: {content_sha[:16]} -->\n\n"
    )
    _atomic_write_text(md_path, header + scan["sanitized"].strip() + "\n", mode=0o600)

    rec = {
        "schema_version": INTEL_SCHEMA_VERSION,
        "intel_id": item_id,
        "status": "REVIEW_REQUIRED",
        "trust_tag": "[UNVERIFIED_EXTERNAL]",
        "source_label": source_label,
        "redactions": int(scan["redactions"]),
        "sha256": content_sha,
        "synced_at": _utc_now_iso(),
        "md_path": str(md_path),
        **meta,
    }
    _atomic_write_json(meta_path, rec, mode=0o600)
    idx["items"][item_id] = rec
    _save_index(bridge_root, idx)
    return {"ok": True, "quarantined": False, "item": rec, "md_path": str(md_path), "meta_path": str(meta_path)}


def list_intel_items(bridge_root: Path, *, status: str = "all") -> Dict[str, Any]:
    idx = _load_index(bridge_root)
    want = str(status or "all").strip().lower()
    status_map = {
        "pending": "REVIEW_REQUIRED",
        "review": "REVIEW_REQUIRED",
        "review_required": "REVIEW_REQUIRED",
        "promoted": "PROMOTED",
        "rejected": "REJECTED",
        "quarantined": "QUARANTINED",
    }
    items = list((idx.get("items") or {}).values())
    if want != "all":
        target = status_map.get(want, want.upper())
        items = [it for it in items if str(it.get("status") or "").upper() == target]
    items.sort(key=lambda it: (str(it.get("synced_at") or ""), str(it.get("intel_id") or "")), reverse=True)
    return {"ok": True, "count": len(items), "status_filter": want, "items": items}


def review_intel_item(bridge_root: Path, intel_id: str, *, max_preview_chars: int = 2400) -> Dict[str, Any]:
    item_id = _validate_intel_id(intel_id)
    idx = _load_index(bridge_root)
    item = (idx.get("items") or {}).get(item_id)
    if not isinstance(item, dict):
        raise ValueError(f"Intel item not found: {item_id}")
    preview = ""
    md_p = Path(str(item.get("md_path") or ""))
    if md_p.is_file():
        preview = md_p.read_text(encoding="utf-8")[: max(200, int(max_preview_chars))]
    return {"ok": True, "item": item, "preview": preview}


def _render_roadmap_md(active_lines: Sequence[str], archived_lines: Sequence[str], *, updated_at: str) -> str:
    parts = [
        "# Intel Roadmap (Human-Approved External Research)",
        "",
        f"Updated: `{updated_at}` | Pointer-only index injected into SessionStart (`<= 400 tokens`).",
        "",
        "## Active Intel",
        "",
    ]
    if active_lines:
        parts.extend(active_lines)
    else:
        parts.append("_No active approved intel items._")
    parts.extend(["", "## Archived Intel", ""])
    if archived_lines:
        parts.extend(archived_lines)
    else:
        parts.append("_No archived intel items._")
    parts.append("")
    return "\n".join(parts)


def _split_roadmap_sections(roadmap_text: str) -> Tuple[List[str], List[str]]:
    active: List[str] = []
    archived: List[str] = []
    section = ""
    for raw in str(roadmap_text or "").splitlines():
        line = raw.strip()
        if line.lower() == "## active intel":
            section = "active"
            continue
        if line.lower() == "## archived intel":
            section = "archived"
            continue
        if line.startswith("## "):
            section = ""
            continue
        if line.startswith("- ["):
            if section == "active":
                active.append(line)
            elif section == "archived":
                archived.append(line)
    return active, archived


def _prune_expired_cards(active_lines: Sequence[str], archived_lines: Sequence[str], today: str) -> Tuple[List[str], List[str]]:
    kept_active: List[str] = []
    next_archived = list(archived_lines)
    seen_arch = set(next_archived)
    for line in active_lines:
        m = _ACTIVE_CARD_RE.match(line)
        if m and m.group("expires") < today:
            if line not in seen_arch:
                next_archived.append(line)
                seen_arch.add(line)
        else:
            kept_active.append(line)
    return kept_active, next_archived


def promote_intel_item(
    bridge_root: Path,
    intel_id: str,
    *,
    repo_path: Optional[Path] = None,
    reject: bool = False,
    reason: str = "",
    ttl_days: Optional[int] = None,
    fit_score: Optional[int] = None,
    recommended_action: Optional[str] = None,
    now_epoch: Optional[float] = None,
) -> Dict[str, Any]:
    """Approve or reject a staged INTEL_INBOX item; approved items land in repo docs/."""
    with _index_lock(bridge_root):
        return _promote_intel_item_unlocked(
            bridge_root,
            intel_id,
            repo_path=repo_path,
            reject=reject,
            reason=reason,
            ttl_days=ttl_days,
            fit_score=fit_score,
            recommended_action=recommended_action,
            now_epoch=now_epoch,
        )


def _promote_intel_item_unlocked(
    bridge_root: Path,
    intel_id: str,
    *,
    repo_path: Optional[Path] = None,
    reject: bool = False,
    reason: str = "",
    ttl_days: Optional[int] = None,
    fit_score: Optional[int] = None,
    recommended_action: Optional[str] = None,
    now_epoch: Optional[float] = None,
) -> Dict[str, Any]:
    item_id = _validate_intel_id(intel_id)
    dirs = ensure_intel_dirs(bridge_root)
    idx = _load_index(bridge_root)
    item = (idx.get("items") or {}).get(item_id)
    if not isinstance(item, dict):
        raise ValueError(f"Intel item not found: {item_id}")
    if str(item.get("status") or "").upper() == "QUARANTINED":
        raise ValueError(f"Refusing to promote quarantined intel item {item_id}: {item.get('reasons')}")

    now_iso = _utc_now_iso()
    today = _today_utc(now_epoch)

    if reject:
        item["status"] = "REJECTED"
        item["rejected_at"] = now_iso
        item["reject_reason"] = str(reason or "human_rejected").strip()[:200]
        _atomic_write_json(dirs["rejected"] / f"{item_id}.json", item, mode=0o600)
        idx["items"][item_id] = item
        _save_index(bridge_root, idx)
        return {"ok": True, "decision": "rejected", "item": item}

    if repo_path is None:
        raise ValueError("--repo <path> is required to promote an intel item.")
    repo = Path(repo_path).expanduser().resolve()
    if not repo.is_dir():
        raise ValueError(f"Target repo directory does not exist: {repo}")

    md_src = Path(str(item.get("md_path") or ""))
    if not md_src.is_file():
        raise ValueError(f"Missing staged markdown payload for {item_id}")
    raw_body = md_src.read_text(encoding="utf-8")
    rescan = scan_and_sanitize_intel(raw_body)
    if not rescan["ok"]:
        raise ValueError(f"Rescan blocked promotion for {item_id}: {rescan['reasons']}")

    eff_ttl = max(1, min(MAX_TTL_DAYS, int(ttl_days if ttl_days is not None else item.get("ttl_days") or DEFAULT_TTL_DAYS)))
    eff_fit = max(0, min(100, int(fit_score if fit_score is not None else item.get("fit_score") or 70)))
    eff_action = re.sub(r"\s+", " ", str(recommended_action or item.get("recommended_action") or "Review breakdown")).strip()[:160]
    as_of = str(item.get("as_of") or today)
    expires_on = _add_days(as_of, eff_ttl)
    slug = _slugify(str(item.get("slug") or item.get("title") or item_id))
    rel_detail = f"docs/intel/{slug}.md"
    detail_path = repo / rel_detail
    roadmap_path = repo / "docs" / "INTEL_ROADMAP.md"

    detail_doc = (
        f"# {item.get('title')}\n\n"
        f"- **Intel ID**: `{item_id}`\n"
        f"- **Kind**: `{item.get('kind')}`\n"
        f"- **As Of**: `{as_of}` | **Expires**: `{expires_on}` (TTL {eff_ttl}d)\n"
        f"- **Fit Score**: `{eff_fit}/100`\n"
        f"- **Source URL**: {item.get('source_url')}\n"
        f"- **Recommended Action**: {eff_action}\n"
        f"- **Approved At**: `{now_iso}` | **SHA-256**: `{item.get('sha256', '')[:16]}`\n\n"
        "---\n\n"
        f"{rescan['sanitized'].strip()}\n"
    )
    _atomic_write_text(detail_path, detail_doc, mode=0o644)

    existing = roadmap_path.read_text(encoding="utf-8") if roadmap_path.is_file() else ""
    active_lines, archived_lines = _split_roadmap_sections(existing)
    active_lines, archived_lines = _prune_expired_cards(active_lines, archived_lines, today)
    active_lines = [ln for ln in active_lines if not ln.startswith(f"- [{item_id}] ")]
    card_line = (
        f"- [{item_id}] **{item.get('title')}** "
        f"(as_of={as_of}, expires={expires_on}, fit={eff_fit}, kind={item.get('kind')}) "
        f"-> `{rel_detail}` | {eff_action}"
    )
    active_lines.insert(0, card_line)
    _atomic_write_text(roadmap_path, _render_roadmap_md(active_lines, archived_lines, updated_at=now_iso), mode=0o644)

    item["status"] = "PROMOTED"
    item["trust_tag"] = "[HUMAN_APPROVED]"
    item["ttl_days"] = eff_ttl
    item["expires_on"] = expires_on
    item["fit_score"] = eff_fit
    item["recommended_action"] = eff_action
    item["promoted_at"] = now_iso
    item["target_repo"] = str(repo)
    item["detail_path"] = str(detail_path)
    item["roadmap_path"] = str(roadmap_path)
    _atomic_write_json(dirs["promoted"] / f"{item_id}.json", item, mode=0o600)
    idx["items"][item_id] = item
    _save_index(bridge_root, idx)

    return {
        "ok": True,
        "decision": "promoted",
        "item": item,
        "detail_path": str(detail_path),
        "roadmap_path": str(roadmap_path),
        "active_count": len(active_lines),
        "archived_count": len(archived_lines),
    }


def pending_intel_hint(bridge_root: Path) -> str:
    """Return a compact 1-line count hint when unreviewed intel sits in pending/."""
    idx = _load_index(bridge_root)
    pending = sum(
        1
        for item in idx.get("items", {}).values()
        if isinstance(item, dict) and item.get("status") == "REVIEW_REQUIRED"
    )
    if pending <= 0:
        return ""
    return f"[intel-inbox: {pending} pending item(s) awaiting review -> run `agy-bridge intel list --status pending`]"


def build_session_start_intel_brief(
    workspace_dir: Path,
    *,
    max_chars: int = DEFAULT_SESSION_BRIEF_MAX_CHARS,
    now_epoch: Optional[float] = None,
) -> str:
    """Read approved, non-expired pointers from <workspace>/docs/INTEL_ROADMAP.md (<= 400 tokens)."""
    cap = max(200, min(1600, int(max_chars or DEFAULT_SESSION_BRIEF_MAX_CHARS)))
    roadmap = Path(workspace_dir) / "docs" / "INTEL_ROADMAP.md"
    if not roadmap.is_file():
        return ""
    try:
        raw = roadmap.read_text(encoding="utf-8")[:65536]
    except OSError:
        return ""
    active_lines, _ = _split_roadmap_sections(raw)
    if not active_lines:
        return ""
    today = _today_utc(now_epoch)
    bullets: List[str] = []
    for ln in active_lines:
        m = _ACTIVE_CARD_RE.match(ln)
        if not m:
            continue
        if m.group("expires") < today:
            continue
        bullets.append(
            f"- {m.group('title').strip()} (as_of={m.group('as_of')}, fit={m.group('fit')}) -> {m.group('rel')}"
        )
    if not bullets:
        return ""
    header = "[intel-roadmap active pointers (read detail file on demand)]"
    out = header
    for b in bullets:
        cand = out + "\n" + b
        if len(cand) > cap:
            break
        out = cand
    if out == header:
        return (header + "\n" + bullets[0])[:cap]
    return out


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="agy-bridge intel", description="Proactive Research-to-Execution Intel Bus")
    p.add_argument("--bridge-root", default=None, help="Override bridge_work root")
    sub = p.add_subparsers(dest="action", required=True)

    p_sync = sub.add_parser("sync", help="Ingest and sanitize external Gemini research into INTEL_INBOX")
    p_sync.add_argument("--file", default=None, help="Local markdown/text file path (or '-' for stdin)")
    p_sync.add_argument("--dir", default=None, help="Directory of *.md/*.txt reports to batch-ingest")
    p_sync.add_argument("--from-doc", action="store_true", default=False, help="Pull latest report from Google Drive via rclone")
    p_sync.add_argument("--doc-name", default=None, help="Optional Google Doc name filter for --from-doc")
    p_sync.add_argument("--remote", default="gdrive:", help="rclone remote prefix for --from-doc")
    p_sync.add_argument("--search-root", default="", help="Optional remote search folder for --from-doc")
    p_sync.add_argument("--kind", default="radar", choices=VALID_INTEL_KINDS, help="Default intel category")
    p_sync.add_argument("--intel-id", default=None, help="Optional explicit intel_id")

    p_list = sub.add_parser("list", help="List intel inbox items")
    p_list.add_argument("--status", default="all", help="Filter: all|pending|promoted|rejected|quarantined")

    p_rev = sub.add_parser("review", help="Inspect a staged intel item and preview")
    p_rev.add_argument("intel_id", help="Intel ID to inspect")
    p_rev.add_argument("--max-chars", type=int, default=2400, help="Maximum preview characters")

    p_pro = sub.add_parser("promote", help="Approve (or reject) a staged intel item into a repo INTEL_ROADMAP.md")
    p_pro.add_argument("intel_id", help="Intel ID to promote or reject")
    p_pro.add_argument("--repo", default=None, help="Target repository directory")
    p_pro.add_argument("--ttl-days", type=int, default=None, help="Override TTL days (1..90)")
    p_pro.add_argument("--fit-score", type=int, default=None, help="Override fit score (0..100)")
    p_pro.add_argument("--action-note", default=None, help="Override recommended action summary")
    p_pro.add_argument("--reject", action="store_true", default=False, help="Reject instead of promoting")
    p_pro.add_argument("--reason", default="", help="Optional rejection reason")

    return p


def cli_main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    root = resolve_bridge_root(args.bridge_root)
    try:
        if args.action == "sync":
            sources = sum(bool(x) for x in (args.file, args.dir, args.from_doc))
            if sources != 1:
                raise ValueError("Specify exactly one of --file, --dir, or --from-doc.")
            if args.dir:
                dpath = Path(args.dir).expanduser().resolve()
                if not dpath.is_dir():
                    raise ValueError(f"Intel source directory not found: {dpath}")
                results = []
                for fp in sorted(dpath.iterdir()):
                    if fp.is_file() and fp.suffix.lower() in (".md", ".txt"):
                        raw = _read_regular_file_nofollow(fp)
                        results.append(sync_intel_content(root, raw, source_label=fp.name, kind=args.kind))
                out = {"ok": all(r.get("ok") for r in results), "synced": len(results), "results": results}
                print(json.dumps(out, indent=2))
                return 0 if out["ok"] else 2
            if args.from_doc:
                import agent_guard as _ag
                pulled = _ag.pull_doc_for_scheduled_intake(
                    root, schedule_id="intel-sync", doc_name=args.doc_name,
                    remote=args.remote, search_root=args.search_root, latest=True,
                )
                res = sync_intel_content(
                    root, pulled["content"],
                    source_label=str(pulled.get("source_doc") or "gdrive-doc"),
                    kind=args.kind, intel_id=args.intel_id,
                )
            elif args.file == "-":
                res = sync_intel_content(root, sys.stdin.read(), source_label="stdin", kind=args.kind, intel_id=args.intel_id)
            else:
                fp = Path(args.file).expanduser().resolve()
                res = sync_intel_content(
                    root, _read_regular_file_nofollow(fp),
                    source_label=fp.name, kind=args.kind, intel_id=args.intel_id,
                )
            print(json.dumps(res, indent=2))
            return 0 if res.get("ok") else 2

        if args.action == "list":
            print(json.dumps(list_intel_items(root, status=args.status), indent=2))
            return 0

        if args.action == "review":
            print(json.dumps(review_intel_item(root, args.intel_id, max_preview_chars=args.max_chars), indent=2))
            return 0

        if args.action == "promote":
            res = promote_intel_item(
                root,
                args.intel_id,
                repo_path=Path(args.repo) if args.repo else None,
                reject=bool(args.reject),
                reason=args.reason,
                ttl_days=args.ttl_days,
                fit_score=args.fit_score,
                recommended_action=args.action_note,
            )
            print(json.dumps(res, indent=2))
            return 0
    except (OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(cli_main())
