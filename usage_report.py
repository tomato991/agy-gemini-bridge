#!/usr/bin/env python3
"""CLI usage, token accounting, and AGY auto-trigger reporting (`bridge-usage` / `agy-bridge usage`)."""
from __future__ import annotations

import bisect
import contextlib
import copy
import hashlib
import json
import math
import os
import re
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union

import analytics
from _bridge_util import (
    _atomic_write_bytes,
    _ensure_secure_dir,
    _fmt_int,
    _parse_iso_epoch,
    classify_task_scenario as _classify_task_scenario,
    flock_exclusive,
    flock_unlock,
)

LOCAL_LLM_CHANNELS = frozenset({"local-llm", "local_llm"})
TRIGGER_ACTIONS = frozenset({"nudge", "would_deny", "deny"})
READ_BUDGET_REASONS = frozenset({"large_file_budget_reached", "cumulative_budget_soft", "cumulative_budget_reached"})
_SIDECAR_SOURCES = ("swarm_sidecar_audit", "swarm_sidecar_log", "swarm_sidecar_digest")
_SIDECAR_DONE_STATUSES = frozenset({"ok", "complete", "done"})
_SIDECAR_DONE_TYPES = frozenset({"collect", "submit", "relay", "sidecar", "swarm_sidecar", ""})

_TX_CACHE_VERSION = 3
_SILENT_HEAVY_JUMP_TOKENS = 8000
_NONBRIDGE_TTL_GAP_S = 240.0
_EPISODE_DEDUP_WINDOW_S = 60.0
_SIDECAR_HIT_WARN_PCT = 15.0
_BRIDGE_TOOL_NAMES = frozenset({
    "mcp_agy-gemini-bridge_bridge_run",
    "mcp_agy-gemini-bridge_bridge_jobs",
    "bridge_run",
    "bridge_jobs",
    "agy-bridge",
})
_BRIDGE_CLI_RE = re.compile(r"(?:^|[\s/\"'|;&(])agy-bridge(?=$|[\s\"';&|)])")
_CMD_TOOLS = frozenset({"run_command", "bash", "execute_command", "shell", ""})
_COMPACT_TYPE_TOKENS = (b"COMPACT", b"compact", b"CONTEXT_RESET")
_TX_TAIL_CHUNK_BYTES = 262144
_TX_PREFIX_CHUNK_BYTES = 4194304
_TX_MAX_CACHE_ENTRIES = 16384
_TX_DIR_TTL_S = 5.0
_ISO_FRAC_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})\.(\d+)(.*)$")
_CLI_LOG_DATE_RE = re.compile(r"^cli-(20\d{2})(\d{2})(\d{2})_")
_APPLY_AUTH_RE = re.compile(
    rb"[IWEF](\d{2})(\d{2})\s+(\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?[^\r\n]*?applyAuthResult:\s*email=([^\s,;\]\r\n]+)"
)
_CREATED_AT_BYTES_RE = re.compile(rb'"created_at"\s*:\s*"([^"]+)"')
_DEFAULT_TX_PRICING: Dict[str, Tuple[float, float, float]] = {
    "gemini-4-neon": (3.00, 0.15, 15.00),
    "gemini-4-hydrogen": (1.50, 0.075, 7.50),
    "gemini-4-carbon": (2.00, 0.10, 10.00),
    "gemini-4-argon": (2.00, 0.10, 12.00),
    "gemini-3.8-flash": (0.30, 0.03, 1.20),
    "gemini-3": (1.25, 0.125, 5.00),
    "model_tier_flash_lite": (0.10, 0.01, 0.40),
    "claude-opus-5-5": (4.00, 0.20, 20.00),
    "claude-opus": (15.00, 1.50, 75.00),
    "claude-sonnet": (3.00, 0.30, 15.00),
    "gpt-5": (2.50, 0.25, 10.00),
}
_MEM_TX_DISK_CACHE: Dict[str, Tuple[Optional[Tuple[int, int, int, int]], Dict[str, Any]]] = {}
_MEM_TX_DIR_CACHE: Dict[
    str,
    Tuple[
        float,
        Tuple[int, int, int, int],
        int,
        Optional[float],
        List[Tuple[str, os.stat_result, float, Tuple[int, int, int, int]]],
        List[float],
        List[Tuple[str, os.stat_result]],
        int,
    ],
] = {}
_MEM_TX_PARSED: Dict[Tuple[str, str], Dict[str, Any]] = {}
_MidWindow = Tuple[str, Optional[float], Optional[float], int]
_MEM_SETTLED_AGG_CACHE: Dict[
    Tuple[Any, ...],
    Tuple[
        int,
        int,
        int,
        int,
        int,
        int,
        int,
        Dict[str, List[int]],
        Dict[str, Tuple[List[float], List[int], List[int]]],
        List[Tuple[str, float, int]],
        Dict[str, str],
        int,
        int,
        List[_MidWindow],
    ],
] = {}
_MEM_TL_CACHE: Dict[str, Tuple[Tuple[Any, ...], List[Tuple[float, str]], List[float], str]] = {}
_MEM_PRICE_CACHE: Dict[str, Tuple[Optional[Tuple[int, int, int, int]], Dict[str, Tuple[float, float, float]]]] = {}
_MEM_SNAP_CACHE: Dict[Tuple[Any, ...], Tuple[Tuple[Any, ...], Dict[str, Any], Dict[str, Any]]] = {}
_MEM_SESS_ALIAS_CACHE: Dict[str, frozenset] = {}
_MEM_SIDECAR_SUM_CACHE: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
_MEM_W8_METRICS_CACHE: List[Tuple[Tuple[Any, ...], Any, Any, Any, Any, Any, Any, Dict[str, Any]]] = []
_CACHE_LOCK = threading.RLock()
_TX_DIR_GEN = 0


def _fmt_tokens(val: Any) -> str:
    n = int(val or 0)
    return f"{n / 1e6:.2f}M" if n >= 1_000_000 else (f"{n / 1e3:.1f}K" if n >= 1_000 else str(n))


def _fmt_signed_tokens(val: Any) -> str:
    if val is None:
        return "N/A"
    n = int(val)
    return f"-{_fmt_tokens(abs(n))}" if n < 0 else _fmt_tokens(n)


def _ug(grp: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    return {
        k: {
            "tasks": s["tasks"], "bridge_input_tokens_est": s["raw_input_tokens_est"], "bridge_output_tokens_est": s["condensed_result_tokens_est"],
            "bridge_total_tokens_est": s["total_tokens_est"], "direct_tokens_saved_est": s["direct_tokens_saved_est"],
            "avg_input_per_task": s["avg_input_per_task"], "compression_ratio": s["weighted_compression_ratio"],
            "api_equiv_cost_usd": s["api_equiv_cost_usd"], "avg_latency_s": s["avg_latency_s"],
        }
        for k, s in sorted(grp.items(), key=lambda kv: (-kv[1]["tasks"], kv[0]))
    }


def _safe_int(val: Any) -> int:
    try:
        return int(val or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def _stat_tuple(st: os.stat_result) -> Tuple[int, int, int, int]:
    return (int(st.st_dev), int(st.st_ino), int(st.st_size), int(st.st_mtime_ns))


def _path_stat_tuple(path: Path) -> Optional[Tuple[int, int, int, int]]:
    try:
        return _stat_tuple(path.stat())
    except OSError:
        return None


def _parse_iso_utc_epoch(ts: str) -> Optional[float]:
    """Parse ISO-8601 timestamp matching agy-usage-stats UTC fallback and 6-digit microseconds."""
    s = (ts or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    m = _ISO_FRAC_RE.match(s)
    if m:
        s = f"{m.group(1)}.{(m.group(2) + '000000')[:6]}{m.group(3)}"
    try:
        parsed = datetime.fromisoformat(s)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _local_midnight_epoch(days_ago: int = 0) -> float:
    now_local = datetime.now().astimezone()
    target = (now_local - timedelta(days=max(0, int(days_ago)))).replace(hour=0, minute=0, second=0, microsecond=0)
    return target.timestamp()


def _tx_cache_path() -> Path:
    return Path(os.path.expanduser("~")) / ".cache" / "agy-gemini-bridge" / "official_transcript_cache.v3.json"


def _load_tx_cache(cache_path: Path, tl_hash: str) -> Tuple[Dict[str, Dict[str, Any]], bool]:
    cp_str = str(cache_path)
    sig = _path_stat_tuple(cache_path)
    if sig is None:
        with _CACHE_LOCK:
            _MEM_TX_DISK_CACHE.pop(cp_str, None)
        return {}, False
    with _CACHE_LOCK:
        mem = _MEM_TX_DISK_CACHE.get(cp_str)
    if mem is not None and mem[0] == sig:
        payload = mem[1]
        if payload.get("version") != _TX_CACHE_VERSION:
            return {}, True
        if payload.get("tl_hash") == tl_hash:
            return payload.get("entries") or {}, False
        return {}, False
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and raw.get("version") == _TX_CACHE_VERSION and isinstance(raw.get("entries"), dict):
            with _CACHE_LOCK:
                _MEM_TX_DISK_CACHE[cp_str] = (sig, raw)
            if raw.get("tl_hash") == tl_hash:
                return raw["entries"], False
            return {}, False
    except (OSError, UnicodeDecodeError, ValueError, TypeError):
        return {}, True
    return {}, True


def _save_tx_cache(cache_path: Path, tl_hash: str, entries: Dict[str, Dict[str, Any]]) -> None:
    if len(entries) > _TX_MAX_CACHE_ENTRIES:
        ordered = sorted(
            entries.items(),
            key=lambda kv: int((kv[1].get("sig") or (0, 0, 0, 0))[3]),
            reverse=True,
        )[:_TX_MAX_CACHE_ENTRIES]
        entries = dict(ordered)
    payload = {"version": _TX_CACHE_VERSION, "tl_hash": tl_hash, "entries": entries}
    data = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    with contextlib.suppress(OSError):
        _atomic_write_bytes(cache_path, data, mode=0o600, dir_mode=0o700, fsync=False)
        sig = _path_stat_tuple(cache_path)
        with _CACHE_LOCK:
            _MEM_TX_DISK_CACHE[str(cache_path)] = (sig, payload)


def _merge_and_save_tx_cache(
    cache_path: Path,
    tl_hash: str,
    staged_entries: Dict[str, Dict[str, Any]],
    *,
    force_rewrite: bool = False,
) -> None:
    if not staged_entries and not force_rewrite:
        return
    with _CACHE_LOCK:
        _ensure_secure_dir(cache_path.parent)
        lock_p = cache_path.parent / ".tx_cache.lock"
        fd = None
        locked = False
        try:
            fd = os.open(str(lock_p), os.O_CREAT | os.O_RDWR, 0o600)
            with contextlib.suppress(OSError):
                os.chmod(lock_p, 0o600)
            flock_exclusive(fd, nonblocking=False)
            locked = True
            with _CACHE_LOCK:
                _MEM_TX_DISK_CACHE.pop(str(cache_path), None)
            cur_entries, cur_corrupt = _load_tx_cache(cache_path, tl_hash)
            merged: Dict[str, Dict[str, Any]] = {} if cur_corrupt else dict(cur_entries)
            for p_str, new_ent in staged_entries.items():
                old_ent = merged.get(p_str)
                if isinstance(old_ent, dict):
                    old_sig = old_ent.get("sig") or (0, 0, 0, 0)
                    new_sig = new_ent.get("sig") or (0, 0, 0, 0)
                    if (int(old_sig[3]), int(old_sig[2])) > (int(new_sig[3]), int(new_sig[2])):
                        continue
                merged[p_str] = new_ent
            _save_tx_cache(cache_path, tl_hash, merged)
        except OSError:
            cur_entries, cur_corrupt = _load_tx_cache(cache_path, tl_hash)
            merged = {} if cur_corrupt else dict(cur_entries)
            merged.update(staged_entries)
            _save_tx_cache(cache_path, tl_hash, merged)
        finally:
            if locked and fd is not None:
                with contextlib.suppress(OSError):
                    flock_unlock(fd)
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)


def _load_tx_pricing(cli_home: Optional[Path]) -> Dict[str, Tuple[float, float, float]]:
    pricing_path = (cli_home / "usage_pricing.json") if cli_home is not None else analytics.DEFAULT_USAGE_PRICING_PATH.expanduser()
    key = str(pricing_path)
    sig = _path_stat_tuple(pricing_path)
    with _CACHE_LOCK:
        hit = _MEM_PRICE_CACHE.get(key)
    if hit is not None and hit[0] == sig:
        return hit[1]
    pricing = dict(_DEFAULT_TX_PRICING)
    if sig is not None:
        with contextlib.suppress(OSError, UnicodeDecodeError, ValueError, TypeError):
            raw = json.loads(pricing_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if isinstance(v, list) and len(v) == 3:
                        pricing[str(k)] = (float(v[0]), float(v[1]), float(v[2]))
    with _CACHE_LOCK:
        _MEM_PRICE_CACHE[key] = (sig, pricing)
    return pricing


def _match_tx_pricing(model: str, pricing: Dict[str, Tuple[float, float, float]]) -> Optional[Tuple[float, float, float]]:
    if model in pricing:
        return pricing[model]
    ml = model.lower()
    if ml in pricing:
        return pricing[ml]
    for prefix in sorted(pricing.keys(), key=len, reverse=True):
        if model.startswith(prefix) or ml.startswith(prefix.lower()):
            return pricing[prefix]
    return None


def _scan_auth_log_bytes(path: Path, st: os.stat_result, local_tz: Any) -> List[Tuple[float, str]]:
    m_fn = _CLI_LOG_DATE_RE.match(path.name)
    if m_fn:
        fn_year, fn_month, base_year, base_month = int(m_fn.group(1)), int(m_fn.group(2)), 0, 0
    else:
        mdt = datetime.fromtimestamp(st.st_mtime, tz=local_tz)
        fn_year, fn_month, base_year, base_month = None, None, mdt.year, mdt.month
    out: List[Tuple[float, str]] = []
    with contextlib.suppress(OSError), path.open("rb") as fh:
        for ln in fh:
            if b"applyAuthResult" not in ln:
                continue
            m = _APPLY_AUTH_RE.search(ln)
            if not m:
                continue
            mo, dy, hr, mn, sc = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)), int(m.group(5))
            us_b = m.group(6)
            mic = int((us_b.decode("ascii") + "000000")[:6]) if us_b else 0
            email = m.group(7).decode("utf-8", errors="ignore").strip()
            if not email:
                continue
            if fn_year is not None and fn_month is not None:
                yr = fn_year + (1 if (fn_month == 12 and mo == 1) else 0)
            else:
                yr = base_year - (1 if (base_month == 1 and mo == 12) else 0)
            with contextlib.suppress(ValueError):
                out.append((datetime(yr, mo, dy, hr, mn, sc, mic, tzinfo=local_tz).timestamp(), email))
    return out


def _load_account_timeline(cli_home: Optional[Path]) -> Tuple[List[Tuple[float, str]], List[float], str]:
    """Load compressed account timeline matching agy-usage-stats without scanning unchanged old cli logs."""
    if cli_home is None:
        return [], [], ""
    cp = cli_home / "account_timeline_cache.json"
    log_dir = cli_home / "log"
    cli_log = cli_home / "cli.log"
    manual_tl = cli_home / "account_timeline.jsonl"
    cp_sig = _path_stat_tuple(cp)
    ld_sig = _path_stat_tuple(log_dir)
    cl_sig = _path_stat_tuple(cli_log)
    mt_sig = _path_stat_tuple(manual_tl)
    if cp_sig is None and ld_sig is None and cl_sig is None and mt_sig is None:
        return [], [], ""
    state_sig = (cp_sig, ld_sig, cl_sig, mt_sig)
    ck = str(cli_home)
    with _CACHE_LOCK:
        mem = _MEM_TL_CACHE.get(ck)
    if mem is not None and mem[0] == state_sig:
        return mem[1], mem[2], mem[3]

    raw_evs: List[Tuple[float, str]] = []
    c_files: Dict[str, Any] = {}
    c_mtime = 0.0
    if cp_sig is not None:
        with contextlib.suppress(OSError, UnicodeDecodeError, ValueError, TypeError):
            raw = json.loads(cp.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("files"), dict):
                c_files = raw["files"]
                c_mtime = cp.stat().st_mtime
                for v in c_files.values():
                    if isinstance(v, dict) and isinstance(v.get("e"), list):
                        for ev in v["e"]:
                            if isinstance(ev, list) and len(ev) == 2:
                                raw_evs.append((float(ev[0]), str(ev[1])))

    local_tz = datetime.now().astimezone().tzinfo or timezone.utc
    seen_inodes: Set[Tuple[int, int]] = set()
    candidates: List[Tuple[Path, os.stat_result]] = []
    if ld_sig is not None:
        with contextlib.suppress(OSError), os.scandir(log_dir) as it:
            for ent in it:
                if ent.name.startswith("cli-") and ent.name.endswith(".log"):
                    with contextlib.suppress(OSError):
                        st = ent.stat()
                        ik = (st.st_dev, st.st_ino)
                        if ik not in seen_inodes:
                            seen_inodes.add(ik)
                            if st.st_mtime > c_mtime or ent.path not in c_files:
                                candidates.append((Path(ent.path), st))
    if cl_sig is not None:
        with contextlib.suppress(OSError):
            st = cli_log.stat()
            ik = (st.st_dev, st.st_ino)
            if ik not in seen_inodes and (st.st_mtime > c_mtime or str(cli_log) not in c_files):
                seen_inodes.add(ik)
                candidates.append((cli_log, st))
    for p, st in candidates:
        raw_evs.extend(_scan_auth_log_bytes(p, st, local_tz))

    if mt_sig is not None:
        with contextlib.suppress(OSError), manual_tl.open("r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                s = line.strip()
                if not s:
                    continue
                with contextlib.suppress(ValueError, TypeError):
                    obj = json.loads(s)
                    if isinstance(obj, dict):
                        acct = str(obj.get("account") or obj.get("email") or "").strip()
                        tv = obj.get("ts")
                        ep = float(tv) if isinstance(tv, (int, float)) else (_parse_iso_utc_epoch(tv) if isinstance(tv, str) else None)
                        if acct and ep is not None:
                            raw_evs.append((ep, acct))

    raw_evs.sort(key=lambda item: item[0])
    compressed: List[Tuple[float, str]] = []
    for ep, email in raw_evs:
        if compressed and compressed[-1][1] == email:
            continue
        compressed.append((ep, email))
    epochs = [x[0] for x in compressed]
    h_payload = json.dumps([[round(ep, 6), acct] for ep, acct in compressed], separators=(",", ":"), ensure_ascii=False)
    tl_hash = hashlib.sha256(h_payload.encode("utf-8")).hexdigest()[:16] if compressed else ""
    with _CACHE_LOCK:
        _MEM_TL_CACHE[ck] = (state_sig, compressed, epochs, tl_hash)
    return compressed, epochs, tl_hash


def _resolve_acct(ep: Optional[float], tl: List[Tuple[float, str]], tl_ep: List[float]) -> str:
    if ep is None or not tl_ep:
        return "(unknown)"
    idx = bisect.bisect_right(tl_ep, ep) - 1
    return tl[idx][1] if idx >= 0 else "(unknown)"


def _is_bridge_tool_call_item(tc: Any) -> bool:
    if isinstance(tc, str):
        return tc.strip().lower() in _BRIDGE_TOOL_NAMES
    if not isinstance(tc, dict):
        return False
    nm = str(tc.get("name") or tc.get("tool_name") or tc.get("tool") or "").strip().lower()
    if nm in _BRIDGE_TOOL_NAMES:
        return True
    if nm in _CMD_TOOLS:
        args = tc.get("args") or tc.get("arguments") or tc.get("command") or tc.get("cmd")
        if isinstance(args, dict):
            cmd_s = str(
                args.get("CommandLine")
                or args.get("command")
                or args.get("cmd")
                or args.get("script")
                or ""
            )
            if not cmd_s:
                cmd_s = json.dumps(args, ensure_ascii=True)
        elif args is not None:
            cmd_s = str(args)
        else:
            cmd_s = ""
        if cmd_s and _BRIDGE_CLI_RE.search(cmd_s):
            return True
    return False


def _planner_has_bridge_tool(d: Dict[str, Any]) -> bool:
    tcs = d.get("tool_calls")
    if isinstance(tcs, list):
        for tc in tcs:
            if _is_bridge_tool_call_item(tc):
                return True
    elif isinstance(tcs, dict) and _is_bridge_tool_call_item(tcs):
        return True
    if _is_bridge_tool_call_item(d.get("tool_call")):
        return True
    tn = str(d.get("tool_name") or d.get("tool") or "").strip().lower()
    if tn in _BRIDGE_TOOL_NAMES:
        return True
    if tn in _CMD_TOOLS:
        cmd_s = str(d.get("command") or d.get("CommandLine") or "")
        if cmd_s and _BRIDGE_CLI_RE.search(cmd_s):
            return True
    return False


def _parse_planner_line_ext(
    ln: bytes, tl: List[Tuple[float, str]], tl_ep: List[float]
) -> Optional[Tuple[Optional[float], str, str, int, int, int, bool]]:
    if b'"PLANNER_RESPONSE"' not in ln:
        return None
    try:
        d = json.loads(ln)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(d, dict) or d.get("type") != "PLANNER_RESPONSE":
        return None
    inp, cr, out = _safe_int(d.get("input_tokens")), _safe_int(d.get("cache_read_tokens")), _safe_int(d.get("output_tokens"))
    if inp + cr + out == 0:
        return None
    model = str(d.get("model") or "").strip() or "(legacy-unknown)"
    ep = _parse_iso_utc_epoch(str(d.get("created_at") or ""))
    acct = _resolve_acct(ep, tl, tl_ep)
    has_bridge = _planner_has_bridge_tool(d)
    return ep, acct, model, inp, cr, out, has_bridge


def _parse_planner_line(ln: bytes, tl: List[Tuple[float, str]], tl_ep: List[float]) -> Optional[Tuple[Optional[float], str, str, int, int, int]]:
    res = _parse_planner_line_ext(ln, tl, tl_ep)
    return res[:6] if res is not None else None


def _is_compact_line(ln: bytes) -> bool:
    if not any(tok in ln for tok in _COMPACT_TYPE_TOKENS):
        return False
    try:
        d = json.loads(ln)
    except (ValueError, UnicodeDecodeError):
        return False
    if not isinstance(d, dict):
        return False
    for k in ("type", "event", "event_type", "subtype"):
        v = str(d.get(k) or "").strip().lower()
        if v and ("compact" in v or v == "context_reset"):
            return True
    return False


def _match_body_spans(
    body: bytes,
    has_legacy: bool,
    m_bytes: List[bytes],
    tl: List[Tuple[float, str]],
    tl_ep: List[float],
    need: Set[Tuple[str, str]],
    found: Set[Tuple[str, str]],
) -> None:
    need_search = [b'"PLANNER_RESPONSE"'] if has_legacy else m_bytes
    cand_spans: Set[Tuple[int, int]] = set()
    for pat in need_search:
        spos = 0
        while (idx := body.find(pat, spos)) != -1:
            ls = body.rfind(b"\n", 0, idx) + 1
            le = body.find(b"\n", idx)
            if le == -1:
                le = len(body)
            cand_spans.add((ls, le))
            spos = le + 1
    for ls, le in sorted(cand_spans, reverse=True):
        parsed = _parse_planner_line(body[ls:le], tl, tl_ep)
        if parsed is None:
            continue
        _ep, acct, model, _i, _c, _o = parsed
        sk = (acct, model)
        if sk in need:
            found.add(sk)
            if len(found) == len(need):
                break


def _scan_prefix_for_ambig(
    fh: Any,
    pos_end: int,
    need: Set[Tuple[str, str]],
    tl: List[Tuple[float, str]],
    tl_ep: List[float],
) -> Set[Tuple[str, str]]:
    found: Set[Tuple[str, str]] = set()
    need_models = {m for _, m in need}
    has_legacy = "(legacy-unknown)" in need_models
    m_bytes = [m.encode("utf-8") for m in need_models if m != "(legacy-unknown)"]
    head_end = min(pos_end, 65536)
    if head_end > 0:
        fh.seek(0)
        hbuf = fh.read(head_end)
        if pos_end > head_end:
            lnl = hbuf.rfind(b"\n")
            hbuf = hbuf[:lnl] if lnl != -1 else b""
        if hbuf and b'"PLANNER_RESPONSE"' in hbuf and (has_legacy or any(mb in hbuf for mb in m_bytes)):
            _match_body_spans(hbuf, has_legacy, m_bytes, tl, tl_ep, need, found)
            if len(found) == len(need):
                return found

    min_acct_map: Dict[str, float] = {}
    for ep_t, em_t in tl:
        if em_t not in min_acct_map:
            min_acct_map[em_t] = ep_t

    def _can_stop_by_acct(buf: bytes) -> bool:
        rem_need = need - found
        if not rem_need or not min_acct_map:
            return False
        rem_accts = {a for a, _m in rem_need}
        if "(unknown)" in rem_accts or not all(a in min_acct_map for a in rem_accts):
            return False
        cutoff = min(min_acct_map[a] for a in rem_accts) - 60.0
        tail_slice = buf[max(0, len(buf) - 8192) :]
        m_ts = _CREATED_AT_BYTES_RE.search(tail_slice) or _CREATED_AT_BYTES_RE.search(buf[:8192])
        if not m_ts:
            return False
        ep_chk = _parse_iso_utc_epoch(m_ts.group(1).decode("ascii", "ignore"))
        return ep_chk is not None and ep_chk < cutoff

    ppos = pos_end
    prem = b""
    min_pos = (len(hbuf) + 1) if (pos_end > head_end and hbuf) else 0
    while ppos > min_pos and len(found) < len(need):
        pstart = max(min_pos, ppos - _TX_PREFIX_CHUNK_BYTES)
        fh.seek(pstart)
        pbuf = fh.read(ppos - pstart) + prem
        ppos = pstart
        if b'"PLANNER_RESPONSE"' not in pbuf or (not has_legacy and not any(mb in pbuf for mb in m_bytes)):
            if _can_stop_by_acct(pbuf):
                break
            if pstart > min_pos:
                fnl = pbuf.find(b"\n")
                prem = pbuf[:fnl] if fnl != -1 else pbuf
            else:
                prem = b""
            continue
        if pstart > min_pos:
            fnl = pbuf.find(b"\n")
            if fnl == -1:
                prem = pbuf
                continue
            prem = pbuf[:fnl]
            body = pbuf[fnl + 1 :]
        else:
            prem = b""
            body = pbuf
        _match_body_spans(body, has_legacy, m_bytes, tl, tl_ep, need, found)
        if len(found) < len(need) and _can_stop_by_acct(body):
            break
    return found


def _first_ts_in_lines(seq: Any) -> Optional[float]:
    for ln in seq:
        if b'"created_at"' not in ln:
            continue
        m = _CREATED_AT_BYTES_RE.search(ln)
        if m:
            ep = _parse_iso_utc_epoch(m.group(1).decode("ascii", "ignore"))
            if ep is not None:
                return ep
    return None


def _step_new_input(inp: int, cr: int, zf: int, prev_tot: int, *, post_compact: bool = False) -> int:
    if cr > 0:
        return inp
    if zf == 2 and (prev_tot > 0 or post_compact):
        return max(0, inp - prev_tot)
    return 0


def _try_append_parsed_tx(
    path: str,
    sig_tup: Tuple[int, int, int, int],
    since_ts: Optional[float],
    tl: List[Tuple[float, str]],
    tl_ep: List[float],
    prev: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    if not isinstance(prev, dict):
        return None
    old_sig = prev.get("sig")
    old_end = int(prev.get("end_off") or 0)
    old_chk = prev.get("tail_chk")
    old_seen = prev.get("seen")
    old_events = prev.get("events")
    old_compact = prev.get("compact_flags")
    old_prev_tot = prev.get("prev_tot_by_model")
    old_nb_ttl = prev.get("nb_ttl_mz")
    old_pos = int(prev.get("pos") or 0)
    c_min = float(prev.get("min_ts") or 0.0)
    new_size = int(sig_tup[2])
    if (
        not isinstance(old_sig, list)
        or len(old_sig) < 2
        or old_sig[0] != sig_tup[0]
        or old_sig[1] != sig_tup[1]
        or old_end <= 0
        or new_size <= old_end
        or not isinstance(old_chk, bytes)
        or not isinstance(old_seen, set)
        or not isinstance(old_events, list)
        or not isinstance(old_compact, list)
        or len(old_compact) != len(old_events)
        or not isinstance(old_prev_tot, dict)
        or not isinstance(old_nb_ttl, list)
        or "last_ep" not in prev
        or "last_bridge" not in prev
        or (old_events and (not isinstance(old_events[0], (list, tuple)) or len(old_events[0]) < 10))
        or not (c_min == 0.0 or (since_ts is not None and since_ts >= c_min))
    ):
        return None
    with contextlib.suppress(OSError), open(path, "rb") as fh:
        chk_start = max(0, old_end - len(old_chk))
        fh.seek(chk_start)
        if fh.read(old_end - chk_start) != old_chk:
            return None
        delta = fh.read(new_size - old_end)
        if not delta:
            return None
        if delta.endswith(b"\n"):
            complete = delta
        else:
            nl = delta.rfind(b"\n")
            if nl < 0:
                return None
            complete = delta[: nl + 1]
        new_end = old_end + len(complete)
        seen = set(old_seen)
        m_old = len(old_events)
        events = list(old_events)
        compact_flags = list(old_compact)
        prev_tot_by_model = dict(old_prev_tot)
        nb_ttl_mz = list(old_nb_ttl)
        prev_ep: Optional[float] = prev.get("last_ep")
        prev_bridge = bool(prev.get("last_bridge", False))
        pending_compact = bool(prev.get("pending_compact", False))
        post_compact_models = set(prev.get("post_compact_models") or ())
        epoch_idx = int(prev.get("epoch_idx") or 0)
        for ln in complete.splitlines():
            if b'"PLANNER_RESPONSE"' not in ln:
                if _is_compact_line(ln):
                    pending_compact = True
                    post_compact_models.update(m for _, m in seen)
                    prev_tot_by_model.clear()
                continue
            parsed = _parse_planner_line_ext(ln, tl, tl_ep)
            if parsed is None:
                continue
            ep, acct, model, inp, cr, out, has_bridge = parsed
            sk = (acct, model)
            first = sk not in seen
            seen.add(sk)
            zf = 0
            if cr == 0 and inp > 0:
                if first and old_pos > 0 and ep is not None:
                    if since_ts is None or ep >= since_ts:
                        return None
                    zf = 2
                else:
                    zf = 1 if first else 2
            if zf == 2 and ep is not None and prev_ep is not None and (ep - prev_ep) >= _NONBRIDGE_TTL_GAP_S and not prev_bridge:
                nb_ttl_mz.append([ep, int(inp)])
            prev_ep = ep
            prev_bridge = has_bridge
            if zf == 2 or pending_compact:
                epoch_idx += 1
            if pending_compact:
                prev_tot_by_model.pop(model, None)
            is_post_compact = pending_compact or (model in post_compact_models)
            post_compact_models.discard(model)
            prev_tot = prev_tot_by_model.get(model, 0)
            step_new_in = _step_new_input(inp, cr, zf, prev_tot, post_compact=is_post_compact)
            prev_tot_by_model[model] = inp + cr
            heavy_jump = 1 if step_new_in >= _SILENT_HEAVY_JUMP_TOKENS else 0
            cb_flag = 1 if pending_compact else 0
            compact_flags.append(cb_flag)
            pending_compact = False
            events.append([ep, model, inp, cr, out, zf, 0, epoch_idx, heavy_jump, cb_flag])

        if len(events) > m_old:
            k_run: Dict[str, int] = {}
            for idx in range(len(events) - 1, m_old - 1, -1):
                ev = events[idx]
                model_i, cr_i, zf_i = ev[1], ev[3], ev[5]
                ev[6] = k_run.get(model_i, 0)
                if compact_flags[idx]:
                    k_run.clear()
                elif zf_i in (1, 2):
                    k_run[model_i] = 0
                elif cr_i > 0:
                    k_run[model_i] = k_run.get(model_i, 0) + 1
            active = {m for m, v in k_run.items() if v > 0}
            for idx in range(m_old - 1, -1, -1):
                if not active:
                    break
                ev_orig = events[idx]
                model_i, cr_i, zf_i = ev_orig[1], ev_orig[3], ev_orig[5]
                if model_i in active:
                    ev_copy = list(ev_orig)
                    ev_copy[6] = k_run.get(model_i, 0)
                    events[idx] = ev_copy
                    if compact_flags[idx]:
                        k_run.clear()
                        active.clear()
                        break
                    if zf_i in (1, 2):
                        k_run[model_i] = 0
                        active.discard(model_i)
                    elif cr_i > 0:
                        k_run[model_i] = k_run.get(model_i, 0) + 1
                elif compact_flags[idx]:
                    k_run.clear()
                    active.clear()
                    break

        return {
            "sig": list(sig_tup),
            "min_ts": c_min,
            "events": events,
            "pos": old_pos,
            "seen": seen,
            "end_off": new_end,
            "tail_chk": (old_chk + complete)[-256:],
            "compact_flags": compact_flags,
            "pending_compact": pending_compact,
            "post_compact_models": post_compact_models,
            "epoch_idx": epoch_idx,
            "prev_tot_by_model": prev_tot_by_model,
            "nb_ttl_mz": nb_ttl_mz,
            "last_ep": prev_ep,
            "last_bridge": prev_bridge,
        }
    return None


def _parse_transcript_window(
    path: str,
    size: int,
    since_ts: Optional[float],
    tl: List[Tuple[float, str]],
    tl_ep: List[float],
) -> Tuple[
    float,
    List[List[Any]],
    int,
    Set[Tuple[str, str]],
    int,
    bytes,
    List[int],
    bool,
    int,
    Dict[str, int],
    Set[str],
    List[List[Any]],
    Optional[float],
    bool,
]:
    """Parse transcript file using backward tail-seek when safe, falling back to forward scan."""
    events: List[List[Any]] = []
    seen: Set[Tuple[str, str]] = set()
    ambig: List[Tuple[int, Tuple[str, str]]] = []
    fallback_forward = since_ts is None or size <= _TX_TAIL_CHUNK_BYTES

    with open(path, "rb") as fh:
        pos = size
        chunks: List[List[bytes]] = []
        if not fallback_forward and since_ts is not None:
            rem = b""
            prev_chunk_min: Optional[float] = None
            while pos > 0:
                start = max(0, pos - _TX_TAIL_CHUNK_BYTES)
                fh.seek(start)
                buf = fh.read(pos - start) + rem
                pos = start
                lines = buf.splitlines()
                if start > 0:
                    if len(lines) <= 1:
                        rem = buf
                        continue
                    rem = lines[0]
                    lines = lines[1:]
                else:
                    rem = b""
                chunks.append(lines)
                first_ln_ep = _first_ts_in_lines(lines)
                last_ln_ep = _first_ts_in_lines(reversed(lines)) if first_ln_ep is not None else None
                if first_ln_ep is None or last_ln_ep is None or last_ln_ep < first_ln_ep - 5.0:
                    fallback_forward = True
                    break
                c_min, c_max = min(first_ln_ep, last_ln_ep), max(first_ln_ep, last_ln_ep)
                if prev_chunk_min is not None and c_max > prev_chunk_min + 5.0:
                    fallback_forward = True
                    break
                prev_chunk_min = c_min
                if c_max < since_ts - 60.0 and c_min < since_ts - 60.0:
                    if pos > 0:
                        fh.seek(0)
                        head_bytes = fh.read(min(pos, 8192))
                        hm = _CREATED_AT_BYTES_RE.search(head_bytes)
                        first_ep = _parse_iso_utc_epoch(hm.group(1).decode("ascii", "ignore")) if hm else None
                        if first_ep is None or first_ep > c_max + 5.0:
                            fallback_forward = True
                    break

        if fallback_forward:
            fh.seek(0)
            pos = 0
            raw_body = fh.read(size)
            chunks = [raw_body.splitlines()]
        else:
            chunks.reverse()

        pending_compact = False
        post_compact_models: Set[str] = set()
        epoch_idx = 0
        prev_tot_by_model: Dict[str, int] = {}
        compact_before: List[int] = []
        nb_ttl_cands: List[bool] = []
        prev_ep: Optional[float] = None
        prev_bridge = False

        for lines in chunks:
            for ln in lines:
                if b'"PLANNER_RESPONSE"' not in ln:
                    if _is_compact_line(ln):
                        pending_compact = True
                        post_compact_models.update(m for _, m in seen)
                        prev_tot_by_model.clear()
                    continue
                parsed = _parse_planner_line_ext(ln, tl, tl_ep)
                if parsed is None:
                    continue
                ep, acct, model, inp, cr, out, has_bridge = parsed
                sk = (acct, model)
                first = sk not in seen
                seen.add(sk)
                zf = 0
                if cr == 0 and inp > 0:
                    zf = 1 if first else 2
                    if pos > 0 and first and ep is not None and (since_ts is None or ep >= since_ts):
                        ambig.append((len(events), sk))
                nb_ttl_cands.append(
                    ep is not None and prev_ep is not None and (ep - prev_ep) >= _NONBRIDGE_TTL_GAP_S and not prev_bridge
                )
                prev_ep = ep
                prev_bridge = has_bridge
                if zf == 2 or pending_compact:
                    epoch_idx += 1
                if pending_compact:
                    prev_tot_by_model.pop(model, None)
                is_post_compact = pending_compact or (model in post_compact_models)
                post_compact_models.discard(model)
                prev_tot = prev_tot_by_model.get(model, 0)
                step_new_in = _step_new_input(inp, cr, zf, prev_tot, post_compact=is_post_compact)
                prev_tot_by_model[model] = inp + cr
                heavy_jump = 1 if step_new_in >= _SILENT_HEAVY_JUMP_TOKENS else 0
                cb_flag = 1 if pending_compact else 0
                compact_before.append(cb_flag)
                pending_compact = False
                events.append([ep, model, inp, cr, out, zf, 0, epoch_idx, heavy_jump, cb_flag])

        flipped = False
        if ambig and pos > 0:
            found = _scan_prefix_for_ambig(fh, pos, {sk for _, sk in ambig}, tl, tl_ep)
            for ev_i, sk in ambig:
                if sk in found:
                    events[ev_i][5] = 2
                    flipped = True

        nb_ttl_mz: List[List[Any]] = [
            [ev[0], int(ev[2])]
            for idx_e, ev in enumerate(events)
            if ev[5] == 2 and nb_ttl_cands[idx_e]
        ]

        if flipped:
            ep_cur = 0
            for idx, ev in enumerate(events):
                if ev[5] == 2 or compact_before[idx]:
                    ep_cur += 1
                ev[7] = ep_cur
            epoch_idx = ep_cur

        k_run: Dict[str, int] = {}
        for idx in range(len(events) - 1, -1, -1):
            ev = events[idx]
            model_i, cr_i, zf_i = ev[1], ev[3], ev[5]
            ev[6] = k_run.get(model_i, 0)
            if compact_before[idx]:
                k_run.clear()
            elif zf_i in (1, 2):
                k_run[model_i] = 0
            elif cr_i > 0:
                k_run[model_i] = k_run.get(model_i, 0) + 1

    if pos == 0:
        min_ts = 0.0
    else:
        valid_eps = [float(e[0]) for e in events if e[0] is not None]
        min_ts = min(valid_eps) if valid_eps else float(since_ts or 0.0)
        if since_ts is not None and min_ts > since_ts:
            min_ts = float(since_ts)
    end_off = 0
    tail_chk = b""
    if size > 0:
        with contextlib.suppress(OSError), open(path, "rb") as fh_chk:
            t_start = max(0, size - 256)
            fh_chk.seek(t_start)
            t_buf = fh_chk.read(size - t_start)
            if t_buf.endswith(b"\n"):
                end_off = size
                tail_chk = t_buf
    return min_ts, events, pos, seen, end_off, tail_chk, compact_before, pending_compact, epoch_idx, prev_tot_by_model, post_compact_models, nb_ttl_mz, prev_ep, prev_bridge


def _list_transcript_files(
    brain_dir: Path,
    since_ts: Optional[float],
) -> Tuple[int, List[Tuple[str, os.stat_result, float, Tuple[int, int, int, int]]], int, List[Tuple[str, os.stat_result]], int]:
    """List settled (>10m) and recent (<=10m) transcript files under brain_dir with st_mtime >= since_ts."""
    global _TX_DIR_GEN
    b_str = str(brain_dir)
    try:
        b_st = brain_dir.stat()
    except OSError:
        return -1, [], 0, [], 0
    b_sig = (int(b_st.st_mtime_ns), int(b_st.st_ctime_ns), int(b_st.st_nlink), int(b_st.st_size))
    now_mono = time.monotonic()
    with _CACHE_LOCK:
        mem_dir = _MEM_TX_DIR_CACHE.get(b_str)
    if (
        mem_dir is not None
        and mem_dir[1] == b_sig
        and (now_mono - mem_dir[0]) < _TX_DIR_TTL_S
    ):
        cached_cutoff = mem_dir[3]
        # Reuse short dir cache whenever tracked cutoff covers requested since_ts; only re-stat recent <=10m files
        if cached_cutoff is None or (since_ts is not None and since_ts >= cached_cutoff):
            settled_all, settled_mtimes, recent_cached, dir_gen = mem_dir[4], mem_dir[5], mem_dir[6], mem_dir[7]
            s_idx = bisect.bisect_left(settled_mtimes, since_ts) if since_ts is not None else 0
            recent_hits: List[Tuple[str, os.stat_result]] = []
            for p_str, _old_st in recent_cached:
                with contextlib.suppress(OSError):
                    st = os.stat(p_str)
                    if since_ts is None or st.st_mtime >= since_ts:
                        recent_hits.append((p_str, st))
            return mem_dir[2], settled_all, s_idx, recent_hits, dir_gen

    total_dirs = 0
    now_wall = time.time()
    recent_wall_cutoff = now_wall - 600.0
    recent_cutoff = (since_ts - 3600.0) if since_ts is not None else None
    settled_tracked: List[Tuple[str, os.stat_result, float, Tuple[int, int, int, int]]] = []
    recent_tracked: List[Tuple[str, os.stat_result]] = []
    recent_hits = []
    try:
        with os.scandir(b_str) as it:
            for ent in it:
                if not ent.is_dir(follow_symlinks=False):
                    continue
                total_dirs += 1
                p_str = ent.path + "/.system_generated/logs/transcript.jsonl"
                try:
                    st = os.stat(p_str)
                except OSError:
                    continue
                mt = st.st_mtime
                in_track = recent_cutoff is None or mt >= recent_cutoff
                in_hit = since_ts is None or mt >= since_ts
                if not in_track and not in_hit:
                    continue
                if mt >= recent_wall_cutoff:
                    if in_track:
                        recent_tracked.append((p_str, st))
                    if in_hit:
                        recent_hits.append((p_str, st))
                elif in_track or in_hit:
                    settled_tracked.append((p_str, st, mt, _stat_tuple(st)))
    except OSError:
        return -1, [], 0, [], 0

    settled_tracked.sort(key=lambda item: item[2])
    settled_mtimes = [item[2] for item in settled_tracked]
    recent_tracked.sort(key=lambda item: item[1].st_mtime)
    with _CACHE_LOCK:
        if (
            mem_dir is not None
            and mem_dir[3] == recent_cutoff
            and len(mem_dir[4]) == len(settled_tracked)
            and all(a[0] == b[0] and a[3] == b[3] for a, b in zip(mem_dir[4], settled_tracked))
        ):
            dir_gen = mem_dir[7]
        else:
            _TX_DIR_GEN += 1
            dir_gen = _TX_DIR_GEN
        if total_dirs == 0 or b_st.st_nlink >= 2:
            _MEM_TX_DIR_CACHE[b_str] = (
                time.monotonic(),
                b_sig,
                total_dirs,
                recent_cutoff,
                settled_tracked,
                settled_mtimes,
                recent_tracked,
                dir_gen,
            )
    s_idx = bisect.bisect_left(settled_mtimes, since_ts) if since_ts is not None else 0
    return total_dirs, settled_tracked, s_idx, recent_hits, dir_gen


def _recompute_k_after_until(pre_until: List[List[Any]]) -> List[int]:
    n = len(pre_until)
    out = [0] * n
    k_run: Dict[str, int] = {}
    for idx in range(n - 1, -1, -1):
        ev = pre_until[idx]
        m_w, cr_w, zf_w = ev[1], ev[3], ev[5]
        cb_w = int(ev[9]) if len(ev) > 9 else 0
        out[idx] = k_run.get(m_w, 0)
        if cb_w == 1:
            k_run.clear()
        elif zf_w in (1, 2):
            k_run[m_w] = 0
        elif cr_w > 0:
            k_run[m_w] = k_run.get(m_w, 0) + 1
    return out


def _summarize_transcript_window_ext(
    brain_dir: Path,
    *,
    since_ts: Optional[float],
    until_ts: Optional[float],
    exclude_sids: Optional[Set[str]] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Aggregate official AGY metrics and Wave 8 transcript extensions over [since_ts, until_ts)."""
    total_dirs, settled_all, s_idx, recent_items, dir_gen = _list_transcript_files(brain_dir, since_ts)
    if total_dirs < 0:
        return None, None
    if total_dirs == 0 and s_idx >= len(settled_all) and not recent_items:
        return None, None

    cli_home = brain_dir.parent if brain_dir.name == "brain" else None
    tl, tl_ep, tl_hash = _load_account_timeline(cli_home)
    pricing = _load_tx_pricing(cli_home)
    use_mem_cache = not exclude_sids
    settled_tag = (dir_gen, since_ts)
    recent_sig = tuple(sorted((p, _stat_tuple(st)) for p, st in recent_items))
    snap_key = (str(brain_dir), since_ts, until_ts, tl_hash)
    if use_mem_cache:
        with _CACHE_LOCK:
            mem_snap = _MEM_SNAP_CACHE.get(snap_key)
        if mem_snap is not None and mem_snap[0] == (settled_tag, recent_sig):
            return dict(mem_snap[1]), mem_snap[2]

    cache_path = _tx_cache_path()
    with _CACHE_LOCK:
        loaded_entries, cache_corrupt = _load_tx_cache(cache_path, tl_hash)
        cache_entries = dict(loaded_entries)
    staged_entries: Dict[str, Dict[str, Any]] = {}
    now_wall = time.time()
    has_window = since_ts is not None or until_ts is not None

    def _stage_disk_entry(p_str: str, entry: Dict[str, Any]) -> None:
        staged_entries[p_str] = entry

    def _accumulate_items(
        item_rows: List[Tuple[str, Tuple[int, int, int, int], float]],
    ) -> Tuple[
        int,
        int,
        int,
        int,
        int,
        int,
        int,
        Dict[str, List[int]],
        Dict[str, Tuple[List[float], List[int], List[int]]],
        List[Tuple[str, float, int]],
        Dict[str, str],
        int,
        int,
        List[_MidWindow],
    ]:
        i_steps = i_cold = i_mid = i_mid_in = i_cr = i_unc = i_out = 0
        i_nb_ttl_steps = i_nb_ttl_toks = 0
        i_mid_windows: List[_MidWindow] = []
        i_mb: Dict[str, List[int]] = {}
        i_sess_steps: Dict[str, Tuple[List[float], List[int], List[int]]] = {}
        i_heavy_jumps: List[Tuple[str, float, int]] = []
        i_sess_canon: Dict[str, str] = {}
        for p_str, sig_tup, mtime_s in item_rows:
            sig = list(sig_tup)
            p_key = (p_str, tl_hash)
            is_hot = (now_wall - mtime_s) < 10.0
            cached = cache_entries.get(p_str)
            with _CACHE_LOCK:
                mem_parsed = _MEM_TX_PARSED.get(p_key)
            events: Optional[List[List[Any]]] = None
            nb_ttl_mz: List[List[Any]] = []
            for cand in (cached, mem_parsed):
                if (
                    isinstance(cand, dict)
                    and cand.get("sig") == sig
                    and isinstance((cand_events := cand.get("events")), list)
                    and isinstance((cand_nb_ttl := cand.get("nb_ttl_mz")), list)
                    and (
                        not cand_events
                        or (
                            isinstance(cand_events[0], (list, tuple))
                            and len(cand_events[0]) >= 10
                            and isinstance(cand_events[-1], (list, tuple))
                            and len(cand_events[-1]) >= 10
                        )
                    )
                ):
                    c_min = float(cand.get("min_ts") or 0.0)
                    if c_min == 0.0 or (since_ts is not None and since_ts >= c_min):
                        events = cand_events
                        nb_ttl_mz = cand_nb_ttl
                        if cand is not cached and not is_hot:
                            _stage_disk_entry(p_str, {"sig": sig, "min_ts": c_min, "events": events, "nb_ttl_mz": nb_ttl_mz})
                        break
            if events is None:
                entry = _try_append_parsed_tx(p_str, sig_tup, since_ts, tl, tl_ep, mem_parsed)
                if entry is None:
                    min_ts, events, f_pos, f_seen, f_end, f_chk, f_cf, f_pc, f_ep_idx, f_prev_tot, f_pcm, nb_ttl_mz, f_last_ep, f_last_br = _parse_transcript_window(
                        p_str, int(sig_tup[2]), since_ts, tl, tl_ep
                    )
                    entry = {
                        "sig": sig,
                        "min_ts": min_ts,
                        "events": events,
                        "pos": f_pos,
                        "seen": f_seen,
                        "end_off": f_end,
                        "tail_chk": f_chk,
                        "compact_flags": f_cf,
                        "pending_compact": f_pc,
                        "post_compact_models": f_pcm,
                        "epoch_idx": f_ep_idx,
                        "prev_tot_by_model": f_prev_tot,
                        "nb_ttl_mz": nb_ttl_mz,
                        "last_ep": f_last_ep,
                        "last_bridge": f_last_br,
                    }
                else:
                    events = entry["events"]
                    nb_ttl_mz = entry["nb_ttl_mz"]
                with _CACHE_LOCK:
                    if len(_MEM_TX_PARSED) >= 32768:
                        _MEM_TX_PARSED.clear()
                    _MEM_TX_PARSED[p_key] = entry
                # Keep active (<10s) transcripts accurate in memory without rewriting multi-MB disk cache
                if not is_hot:
                    _stage_disk_entry(p_str, {"sig": sig, "min_ts": entry["min_ts"], "events": events, "nb_ttl_mz": nb_ttl_mz})

            p_parts = p_str.rsplit("/", 4)
            sess_id = p_parts[1] if len(p_parts) == 5 else Path(p_str).parents[2].name
            if exclude_sids and sess_id in exclude_sids:
                continue
            s_eps: List[float] = []
            s_ks: List[int] = []
            s_epochs: List[int] = []
            need_sort = False

            if until_ts is not None:
                pre_until: List[List[Any]] = []
                past_until = False
                for ev in events:
                    ep_v = ev[0]
                    if ep_v is not None:
                        if float(ep_v) >= until_ts:
                            past_until = True
                            continue
                        past_until = False
                        pre_until.append(ev)
                    elif not past_until:
                        pre_until.append(ev)
                k_win = _recompute_k_after_until(pre_until)
                ev_seq = pre_until
            else:
                k_win = None
                ev_seq = events

            for ev_idx, ev in enumerate(ev_seq):
                if len(ev) < 10:
                    continue
                ep, model, inp, cr, out, zf, k_cached, epoch_idx, heavy_jump = ev[:9]
                eff_k = k_win[ev_idx] if k_win is not None else int(k_cached)
                if has_window:
                    if ep is None:
                        continue
                    if since_ts is not None and ep < since_ts:
                        continue
                    if until_ts is not None and ep >= until_ts:
                        continue
                i_steps += 1
                i_cr += cr
                i_unc += inp
                i_out += out
                if zf == 1:
                    i_cold += 1
                elif zf == 2:
                    i_mid += 1
                    i_mid_in += inp
                    previous = ev_seq[ev_idx - 1][0] if ev_idx else None
                    i_mid_windows.append((sess_id, previous, ep, int(inp)))
                mb = i_mb.get(model)
                if mb is None:
                    i_mb[model] = [inp, cr, out]
                else:
                    mb[0] += inp
                    mb[1] += cr
                    mb[2] += out
                if ep is not None:
                    ep_f = float(ep)
                    if s_eps and ep_f < s_eps[-1]:
                        need_sort = True
                    s_eps.append(ep_f)
                    s_ks.append(int(eff_k))
                    s_epochs.append(int(epoch_idx))
                    if heavy_jump:
                        i_heavy_jumps.append((sess_id, ep_f, int(inp)))

            for nb_row in nb_ttl_mz:
                if not isinstance(nb_row, (list, tuple)) or len(nb_row) < 2:
                    continue
                nb_ep, nb_inp = nb_row[0], nb_row[1]
                if has_window:
                    if nb_ep is None:
                        continue
                    if since_ts is not None and float(nb_ep) < since_ts:
                        continue
                    if until_ts is not None and float(nb_ep) >= until_ts:
                        continue
                i_nb_ttl_steps += 1
                i_nb_ttl_toks += int(nb_inp)

            if s_eps:
                if need_sort:
                    order = sorted(zip(s_eps, s_ks, s_epochs), key=lambda row: row[0])
                    s_eps = [row[0] for row in order]
                    s_ks = [row[1] for row in order]
                    s_epochs = [row[2] for row in order]
                tup = (s_eps, s_ks, s_epochs)
                i_sess_steps[sess_id] = tup
                sh_full = hashlib.sha256(sess_id.encode("utf-8")).hexdigest()
                i_sess_steps.setdefault(sh_full[:16], tup)
                i_sess_steps.setdefault(sh_full, tup)
                i_sess_canon[sess_id] = sess_id
                i_sess_canon.setdefault(sh_full[:16], sess_id)
                i_sess_canon.setdefault(sh_full, sess_id)

        return i_steps, i_cold, i_mid, i_mid_in, i_cr, i_unc, i_out, i_mb, i_sess_steps, i_heavy_jumps, i_sess_canon, i_nb_ttl_steps, i_nb_ttl_toks, i_mid_windows

    s_agg_key = (str(brain_dir), since_ts, until_ts, tl_hash, settled_tag)
    with _CACHE_LOCK:
        s_agg = _MEM_SETTLED_AGG_CACHE.get(s_agg_key) if (dir_gen > 0 and use_mem_cache) else None
    if s_agg is None:
        s_rows = [(p_str, st_tup, mt) for p_str, _st, mt, st_tup in settled_all[s_idx:]]
        s_agg = _accumulate_items(s_rows)
        if dir_gen > 0 and use_mem_cache:
            with _CACHE_LOCK:
                if len(_MEM_SETTLED_AGG_CACHE) >= 32:
                    _MEM_SETTLED_AGG_CACHE.clear()
                _MEM_SETTLED_AGG_CACHE[s_agg_key] = s_agg

    r_rows = [(p_str, _stat_tuple(st), st.st_mtime) for p_str, st in recent_items]
    r_agg = _accumulate_items(r_rows)

    if staged_entries or cache_corrupt:
        _merge_and_save_tx_cache(cache_path, tl_hash, staged_entries, force_rewrite=cache_corrupt)

    steps = s_agg[0] + r_agg[0]
    cold_zero_steps = s_agg[1] + r_agg[1]
    mid_zero_steps = s_agg[2] + r_agg[2]
    mid_zero_input = s_agg[3] + r_agg[3]
    cache_read = s_agg[4] + r_agg[4]
    uncached_input = s_agg[5] + r_agg[5]
    output_toks = s_agg[6] + r_agg[6]
    model_buckets: Dict[str, List[int]] = {m: list(vals) for m, vals in s_agg[7].items()}
    for m, (m_inp, m_cr, m_out) in r_agg[7].items():
        mb = model_buckets.get(m)
        if mb is None:
            model_buckets[m] = [m_inp, m_cr, m_out]
        else:
            mb[0] += m_inp
            mb[1] += m_cr
            mb[2] += m_out

    session_steps: Dict[str, Tuple[List[float], List[int], List[int]]] = dict(s_agg[8])
    session_steps.update(r_agg[8])
    heavy_jumps: List[Tuple[str, float, int]] = list(s_agg[9]) + list(r_agg[9])
    session_canonical: Dict[str, str] = dict(s_agg[10])
    session_canonical.update(r_agg[10])
    nb_ttl_steps = s_agg[11] + r_agg[11]
    nb_ttl_toks = s_agg[12] + r_agg[12]

    total_cost = 0.0
    for model, (m_inp, m_cr, m_out) in model_buckets.items():
        price = _match_tx_pricing(model, pricing)
        if price is not None:
            p_in, p_cr, p_out = price
            total_cost += (m_inp * p_in + m_cr * p_cr + m_out * p_out) / 1_000_000.0

    tot_in = uncached_input + cache_read
    res = {
        "steps": steps,
        "avg_input_per_step": round(tot_in / steps) if steps > 0 else 0,
        "total_input_tokens": tot_in,
        "uncached_input_tokens": uncached_input,
        "cache_read_tokens": cache_read,
        "output_tokens": output_toks,
        "cold_zero_steps": cold_zero_steps,
        "mid_zero_steps": mid_zero_steps,
        "mid_zero_input_tokens": mid_zero_input,
        "cache_hit_rate_pct": round((100.0 * cache_read / tot_in) if tot_in > 0 else 0.0, 2),
        "mid_zero_rate_pct": round((100.0 * mid_zero_steps / steps) if steps > 0 else 0.0, 2),
        "est_cost_usd": round(total_cost, 4),
    }
    tx_ext = {
        "session_steps": session_steps,
        "session_canonical": session_canonical,
        "mid_zero_windows": s_agg[13] + r_agg[13],
        "heavy_jumps": heavy_jumps,
        "mid_zero_input_tokens": mid_zero_input,
        "uncached_input_tokens": uncached_input,
        "cache_read_tokens": cache_read,
        "nonbridge_ttl_mid_zero_tokens": nb_ttl_toks,
        "nonbridge_ttl_mid_zero_steps": nb_ttl_steps,
    }
    if use_mem_cache:
        with _CACHE_LOCK:
            if len(_MEM_SNAP_CACHE) >= 32:
                _MEM_SNAP_CACHE.clear()
            _MEM_SNAP_CACHE[snap_key] = ((settled_tag, recent_sig), res, tx_ext)
    return dict(res), tx_ext


VALID_AGY_SOURCES = ("all", "app", "cli")


def _dir_has_subdir(path: Path) -> bool:
    try:
        with os.scandir(str(path)) as it:
            return any(ent.is_dir(follow_symlinks=False) for ent in it)
    except OSError:
        return False


def resolve_agy_brain_dirs(
    brain_dir: Optional[Path] = None,
    agy_source: str = "all",
) -> List[Tuple[str, Path]]:
    """Resolve ordered (client_label, brain_dir) pairs for Antigravity App and/or CLI."""
    if brain_dir is not None:
        p = Path(brain_dir).expanduser()
        label = "app" if p.parent.name == "antigravity" else ("cli" if p.parent.name == "antigravity-cli" else "custom")
        return [(label, p)]
    src = str(agy_source or "all").strip().lower()
    if src not in VALID_AGY_SOURCES:
        raise ValueError(f"Unsupported agy_source {agy_source!r}; expected one of {VALID_AGY_SOURCES}")
    home = Path(os.path.expanduser("~"))
    cli_p = home / ".gemini" / "antigravity-cli" / "brain"
    app_p = home / ".gemini" / "antigravity" / "brain"
    if src == "cli":
        return [("cli", cli_p)]
    if src == "app":
        return [("app", app_p)]
    out: List[Tuple[str, Path]] = []
    seen_real: Set[str] = set()
    for lbl, cand in (("cli", cli_p), ("app", app_p)):
        if not cand.is_dir() or not _dir_has_subdir(cand):
            continue
        real = os.path.realpath(str(cand))
        if real in seen_real:
            continue
        seen_real.add(real)
        out.append((lbl, cand))
    return out or [("cli", cli_p)]


def _client_source_summary(res: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "steps": int(res.get("steps") or 0),
        "total_input_tokens": int(res.get("total_input_tokens") or 0),
        "uncached_input_tokens": int(res.get("uncached_input_tokens") or 0),
        "cache_read_tokens": int(res.get("cache_read_tokens") or 0),
        "output_tokens": int(res.get("output_tokens") or 0),
        "mid_zero_steps": int(res.get("mid_zero_steps") or 0),
        "cache_hit_rate_pct": round(float(res.get("cache_hit_rate_pct") or 0.0), 2),
        "est_cost_usd": round(float(res.get("est_cost_usd") or 0.0), 4),
    }


def _summarize_transcript_sources_ext(
    sources: Sequence[Tuple[str, Path]],
    *,
    since_ts: Optional[float],
    until_ts: Optional[float],
    agy_source: str = "all",
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Aggregate one or more Antigravity brain directories (App + CLI) with exact session deduplication."""
    collected: List[Tuple[str, Path, Dict[str, Any], Dict[str, Any]]] = []
    seen_sids: Set[str] = set()
    for lbl, bdir in sources:
        res, ext = _summarize_transcript_window_ext(bdir, since_ts=since_ts, until_ts=until_ts)
        if res is None or ext is None:
            continue
        cur_sids = set((ext.get("session_canonical") or {}).values())
        if seen_sids and (cur_sids & seen_sids):
            res, ext = _summarize_transcript_window_ext(bdir, since_ts=since_ts, until_ts=until_ts, exclude_sids=seen_sids)
            if res is None or ext is None:
                continue
            cur_sids = set((ext.get("session_canonical") or {}).values())
        seen_sids.update(cur_sids)
        collected.append((lbl, bdir, res, ext))
    if not collected:
        return None, None
    by_src = {lbl: _client_source_summary(res) for lbl, _, res, _ in collected}
    dirs_map = {lbl: str(bdir) for lbl, bdir, _, _ in collected}
    if len(collected) == 1:
        _, _, res0, ext0 = collected[0]
        out_res = dict(res0)
        out_res["agy_source"] = str(agy_source or "all").strip().lower()
        out_res["by_client_source"] = by_src
        out_res["brain_dirs"] = dirs_map
        return out_res, ext0
    steps = sum(int(r["steps"]) for _, _, r, _ in collected)
    cold_z = sum(int(r["cold_zero_steps"]) for _, _, r, _ in collected)
    mid_z = sum(int(r["mid_zero_steps"]) for _, _, r, _ in collected)
    mid_in = sum(int(r["mid_zero_input_tokens"]) for _, _, r, _ in collected)
    cr = sum(int(r["cache_read_tokens"]) for _, _, r, _ in collected)
    unc = sum(int(r["uncached_input_tokens"]) for _, _, r, _ in collected)
    out_t = sum(int(r["output_tokens"]) for _, _, r, _ in collected)
    tot_cost = sum(float(r["est_cost_usd"]) for _, _, r, _ in collected)
    tot_in = unc + cr
    merged_res: Dict[str, Any] = {
        "steps": steps,
        "avg_input_per_step": round(tot_in / steps) if steps > 0 else 0,
        "total_input_tokens": tot_in,
        "uncached_input_tokens": unc,
        "cache_read_tokens": cr,
        "output_tokens": out_t,
        "cold_zero_steps": cold_z,
        "mid_zero_steps": mid_z,
        "mid_zero_input_tokens": mid_in,
        "cache_hit_rate_pct": round((100.0 * cr / tot_in) if tot_in > 0 else 0.0, 2),
        "mid_zero_rate_pct": round((100.0 * mid_z / steps) if steps > 0 else 0.0, 2),
        "est_cost_usd": round(tot_cost, 4),
        "agy_source": str(agy_source or "all").strip().lower(),
        "by_client_source": by_src,
        "brain_dirs": dirs_map,
    }
    sess_steps: Dict[str, Tuple[List[float], List[int], List[int]]] = {}
    sess_canon: Dict[str, str] = {}
    mid_wins: List[_MidWindow] = []
    heavy_j: List[Tuple[str, float, int]] = []
    nb_toks = nb_steps = 0
    for _, _, _, ext in collected:
        sess_steps.update(ext.get("session_steps") or {})
        sess_canon.update(ext.get("session_canonical") or {})
        mid_wins.extend(ext.get("mid_zero_windows") or ())
        heavy_j.extend(ext.get("heavy_jumps") or ())
        nb_toks += int(ext.get("nonbridge_ttl_mid_zero_tokens") or 0)
        nb_steps += int(ext.get("nonbridge_ttl_mid_zero_steps") or 0)
    merged_ext: Dict[str, Any] = {
        "session_steps": sess_steps,
        "session_canonical": sess_canon,
        "mid_zero_windows": mid_wins,
        "heavy_jumps": heavy_j,
        "mid_zero_input_tokens": mid_in,
        "uncached_input_tokens": unc,
        "cache_read_tokens": cr,
        "nonbridge_ttl_mid_zero_tokens": nb_toks,
        "nonbridge_ttl_mid_zero_steps": nb_steps,
    }
    return merged_res, merged_ext


def _format_official_snapshot(
    s: Dict[str, Any],
    *,
    direct_saved: int,
    window_label: str,
    window_matched: bool,
    from_transcripts: bool,
) -> Dict[str, Any]:
    unc, out_t = int(s.get("uncached_input_tokens") or 0), int(s.get("output_tokens") or 0)
    tot_fresh, mid_z_in = unc + out_t, int(s.get("mid_zero_input_tokens") or 0)
    snap: Dict[str, Any] = {
        **{k: int(s.get(k) or 0) for k in ("steps", "avg_input_per_step", "total_input_tokens", "uncached_input_tokens", "cache_read_tokens", "output_tokens", "mid_zero_steps")},
        **{k: round(float(s.get(k) or 0.0), d) for k, d in (("cache_hit_rate_pct", 2), ("mid_zero_rate_pct", 2), ("est_cost_usd", 4))},
        "window_label": window_label,
        "window_matched": bool(window_matched),
        "saved_over_non_mid_z_is_cross_population_ratio": True,
    }
    if tot_fresh > 0:
        snap["total_fresh_tokens"] = tot_fresh
        snap["direct_saved_share_of_total_fresh_pct"] = round(100.0 * direct_saved / tot_fresh, 3)
        if mid_z_in > 0 or from_transcripts:
            non_mid = max(0, tot_fresh - mid_z_in)
            snap["mid_zero_input_tokens"], snap["non_mid_zero_fresh_tokens"] = mid_z_in, non_mid
            if non_mid > 0:
                snap["direct_saved_share_of_non_mid_zero_fresh_pct"] = round(100.0 * direct_saved / non_mid, 3)
    elif from_transcripts:
        snap["total_fresh_tokens"] = 0
        snap["mid_zero_input_tokens"] = 0
        snap["non_mid_zero_fresh_tokens"] = 0
    if isinstance(s.get("agy_source"), str):
        snap["agy_source"] = s["agy_source"]
    if isinstance(s.get("by_client_source"), dict):
        snap["by_client_source"] = s["by_client_source"]
    if isinstance(s.get("brain_dirs"), dict):
        snap["brain_dirs"] = s["brain_dirs"]
    return snap


def _resolve_snapshot_window(
    *,
    since_ts: Optional[float],
    until_ts: Optional[float],
    hours: Optional[float],
    today_only: bool,
    days: int,
) -> Tuple[Optional[float], Optional[float], str, bool]:
    if hours is not None:
        hrs = float(hours)
        eff_since = since_ts if since_ts is not None else ((until_ts if until_ts is not None else time.time()) - hrs * 3600.0)
        return eff_since, until_ts, f"{hrs:g}h", False
    if since_ts is not None or until_ts is not None:
        return since_ts, until_ts, "custom", False
    if today_only:
        return _local_midnight_epoch(0), None, "today", False
    if int(days) <= 0:
        return None, None, "all", False
    if int(days) != 14:
        return _local_midnight_epoch(int(days) - 1), None, f"{int(days)}d", False
    return _local_midnight_epoch(13), None, "14d", True


def _snapshot_from_json_file(
    path: Path,
    *,
    direct_saved: int,
    hours: Optional[float],
    today_only: bool,
    since_ts: Optional[float],
    until_ts: Optional[float],
    days: int,
) -> Optional[Dict[str, Any]]:
    raw = analytics._read_json_cached(path)
    if not isinstance(raw, dict) or not isinstance(raw.get("summary"), dict):
        return None
    _ga, _bd, s, _m = analytics._extract_usage_summary(raw)
    raw_days = raw.get("days_filter")
    raw_since = raw.get("since_ts")
    raw_until = raw.get("until_ts")
    ref_days = int(raw_days) if isinstance(raw_days, (int, float)) and int(raw_days) > 0 else 14
    no_sub_bounds = hours is None and not today_only and since_ts is None and until_ts is None
    days_match = (raw_days is None and int(days) == 14) or (raw_days is not None and int(raw_days) == int(days))
    matched = bool(no_sub_bounds and raw_since is None and raw_until is None and days_match)
    if matched:
        w_lbl = f"{int(days)}d" if int(days) > 0 else "all"
    else:
        w_lbl = f"{ref_days}d ref"
    return _format_official_snapshot(s, direct_saved=direct_saved, window_label=w_lbl, window_matched=matched, from_transcripts=False)


def _load_official_agy_snapshot_with_tx(
    usage_json_path: Optional[Path] = None,
    *,
    direct_saved: int = 0,
    since_ts: Optional[float] = None,
    until_ts: Optional[float] = None,
    hours: Optional[float] = None,
    today_only: bool = False,
    days: int = 14,
    brain_dir: Optional[Path] = None,
    agy_source: str = "all",
    include_tx: bool = True,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Load official AGY usage stats and optional Wave 8 transcript extensions for [since_ts, until_ts)."""
    eff_since, eff_until, w_lbl, _ = _resolve_snapshot_window(
        since_ts=since_ts,
        until_ts=until_ts,
        hours=hours,
        today_only=today_only,
        days=days,
    )
    sources = resolve_agy_brain_dirs(brain_dir=brain_dir, agy_source=agy_source)
    has_app_source = any(lbl == "app" for lbl, _ in sources)

    if usage_json_path is not None:
        snap = _snapshot_from_json_file(
            Path(usage_json_path).expanduser(),
            direct_saved=direct_saved,
            hours=hours,
            today_only=today_only,
            since_ts=since_ts,
            until_ts=until_ts,
            days=days,
        )
        tx_ext = (
            _summarize_transcript_sources_ext(sources, since_ts=eff_since, until_ts=eff_until, agy_source=agy_source)[1]
            if (include_tx and brain_dir is not None)
            else None
        )
        return snap, tx_ext

    default_json = analytics.DEFAULT_USAGE_JSON_PATH.expanduser()
    is_default_14d = hours is None and not today_only and since_ts is None and until_ts is None and int(days) == 14

    if is_default_14d and brain_dir is None and not has_app_source:
        raw = analytics._read_json_cached(default_json)
        if isinstance(raw, dict) and isinstance(raw.get("summary"), dict):
            if raw.get("days_filter") == 14 and raw.get("since_ts") is None and raw.get("until_ts") is None:
                _ga, _bd, s, _m = analytics._extract_usage_summary(raw)
                snap = _format_official_snapshot(s, direct_saved=direct_saved, window_label="14d", window_matched=True, from_transcripts=False)
                tx_ext = (
                    _summarize_transcript_sources_ext(sources, since_ts=eff_since, until_ts=eff_until, agy_source=agy_source)[1]
                    if (include_tx and any(d.is_dir() for _, d in sources))
                    else None
                )
                return snap, tx_ext

    tx_sum, tx_ext = _summarize_transcript_sources_ext(sources, since_ts=eff_since, until_ts=eff_until, agy_source=agy_source)
    if tx_sum is not None:
        return _format_official_snapshot(tx_sum, direct_saved=direct_saved, window_label=w_lbl, window_matched=True, from_transcripts=True), tx_ext

    if brain_dir is None and str(agy_source or "all").strip().lower() != "app":
        snap = _snapshot_from_json_file(
            default_json,
            direct_saved=direct_saved,
            hours=hours,
            today_only=today_only,
            since_ts=since_ts,
            until_ts=until_ts,
            days=days,
        )
        return snap, None
    return None, None


def _load_official_agy_snapshot(
    usage_json_path: Optional[Path] = None,
    *,
    direct_saved: int = 0,
    since_ts: Optional[float] = None,
    until_ts: Optional[float] = None,
    hours: Optional[float] = None,
    today_only: bool = False,
    days: int = 14,
    brain_dir: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """Load official AGY usage stats matched to the requested window or fallback with honest mismatch labeling."""
    snap, _tx_ext = _load_official_agy_snapshot_with_tx(
        usage_json_path,
        direct_saved=direct_saved,
        since_ts=since_ts,
        until_ts=until_ts,
        hours=hours,
        today_only=today_only,
        days=days,
        brain_dir=brain_dir,
        include_tx=False,
    )
    return snap


def _safe_sidecar_status(bridge_root: Path) -> Dict[str, Any]:
    """Lazily query swarm_sidecar.get_sidecar_status(bridge_root), failing open on missing module or error."""
    import importlib
    default: Dict[str, Any] = {
        "running": False,
        "pid": None,
        "enabled": False,
        "state_path": "",
        "last_tick_at": "",
        "governor": {},
        "counts": {"p1_audit": 0, "p1_log": 0, "p1_log_offline": 0, "p2_digest": 0, "skipped": 0},
        "recent_audits_count": 0,
        "recent_logs_count": 0,
    }
    with contextlib.suppress(Exception):
        mod = importlib.import_module("swarm_sidecar")
        fn = getattr(mod, "get_sidecar_status", None)
        if callable(fn):
            res = fn(bridge_root)
            if isinstance(res, dict):
                return {**default, **res}
    return default


def _extract_sidecar_source(ev: Dict[str, Any]) -> str:
    src = str(ev.get("source") or "").strip()
    if src in _SIDECAR_SOURCES:
        return src
    note = str(ev.get("note") or "")
    for cand in _SIDECAR_SOURCES:
        if cand in note:
            return cand
    return ""


def _in_sidecar_window(
    ev: Dict[str, Any],
    *,
    since_ts: Optional[float],
    until_ts: Optional[float],
    today_only: bool,
    today_str: str,
    since_date: Optional[str],
    include_synthetic: bool,
) -> bool:
    if not include_synthetic and ev.get("synthetic"):
        return False
    if since_ts is not None or until_ts is not None:
        ep = analytics._ev_ep(ev)
        return ep is not None and (since_ts is None or ep >= since_ts) and (until_ts is None or ep < until_ts)
    ds = analytics._udate(ev) or today_str
    return (ds == today_str) if today_only else (not since_date or ds >= since_date)


def _build_consumed_ref_maps(
    consumed_refs: Optional[List[Dict[str, Any]]],
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    by_task: Dict[str, Dict[str, Any]] = {}
    by_sha: Dict[str, Dict[str, Any]] = {}
    by_digest: Dict[str, Dict[str, Any]] = {}
    if not consumed_refs:
        return by_task, by_sha, by_digest
    for ref in consumed_refs:
        if not isinstance(ref, dict):
            continue
        for k in ("task_id", "job_id"):
            tv = str(ref.get(k) or "").strip()
            if tv and tv not in by_task:
                by_task[tv] = ref
        for tk in ref.get("task_ids") or ():
            tv = str(tk or "").strip()
            if tv and tv not in by_task:
                by_task[tv] = ref
        for k in ("file_sha", "artifact_content_sha256"):
            sv = str(ref.get(k) or "").strip()
            if sv and sv not in by_sha:
                by_sha[sv] = ref
        for sv in ref.get("file_shas") or ():
            s_val = str(sv or "").strip()
            if s_val and s_val not in by_sha:
                by_sha[s_val] = ref
        dk = str(ref.get("digest_key") or "").strip()
        if dk and dk not in by_digest:
            by_digest[dk] = ref
        for dk_i in ref.get("digest_keys") or ():
            d_val = str(dk_i or "").strip()
            if d_val and d_val not in by_digest:
                by_digest[d_val] = ref
    return by_task, by_sha, by_digest


def _summarize_sidecar_events(
    t_dir: Path,
    *,
    since_ts: Optional[float],
    until_ts: Optional[float],
    today_only: bool,
    today_str: str,
    since_date: Optional[str],
    include_synthetic: bool,
    include_uncollected: bool,
    consumed_refs: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Count completed/recorded sidecar events from cached offload_events.jsonl without re-scanning guard_funnel."""
    off_path = t_dir / "offload_events.jsonl"
    off_sig = _path_stat_tuple(off_path) if off_path.is_file() else None
    refs_sig = (
        len(consumed_refs),
        str(consumed_refs[0].get("task_id") or "") if consumed_refs else "",
        str(consumed_refs[-1].get("task_id") or "") if consumed_refs else "",
    ) if consumed_refs else (0, "", "")
    ckey = (
        str(off_path),
        off_sig,
        since_ts,
        until_ts,
        today_only,
        today_str,
        since_date,
        include_synthetic,
        include_uncollected,
        refs_sig,
    )
    with _CACHE_LOCK:
        cached_sc = _MEM_SIDECAR_SUM_CACHE.get(ckey)
        if cached_sc is not None:
            if not consumed_refs or cached_sc.get("_refs_ref") is consumed_refs or cached_sc.get("_refs_val") == consumed_refs:
                return copy.deepcopy(cached_sc["res"])

    ref_task, ref_sha, ref_digest = _build_consumed_ref_maps(consumed_refs)
    entries: Dict[str, List[Any]] = {}
    if off_sig is not None:
        for idx, ev in enumerate(analytics._read_events(off_path)):
            if not _in_sidecar_window(
                ev,
                since_ts=since_ts,
                until_ts=until_ts,
                today_only=today_only,
                today_str=today_str,
                since_date=since_date,
                include_synthetic=include_synthetic,
            ):
                continue
            ck = str(ev.get("caller_kind") or "").strip()
            src = _extract_sidecar_source(ev)
            if ck != "swarm_sidecar" and not src:
                continue
            st = str(ev.get("status") or "ok").strip().lower()
            et = str(ev.get("event_type") or "").strip().lower()
            if st not in _SIDECAR_DONE_STATUSES:
                continue
            if not (et in _SIDECAR_DONE_TYPES or include_uncollected or _safe_int(ev.get("condensed_result_tokens_est")) > 0):
                continue
            tid = str(ev.get("task_id") or "").strip() or f"__off_{idx}"
            rec = entries.get(tid)
            if rec is None:
                rec = [src, ck, False, set(), set()]
                entries[tid] = rec
            else:
                if not rec[0] and src:
                    rec[0] = src
                if not rec[1] and ck:
                    rec[1] = ck
            if ev.get("consumed_by_agy") is True:
                rec[2] = True
            for sk in ("artifact_content_sha256", "file_sha"):
                sv = str(ev.get(sk) or "").strip()
                if sv:
                    rec[3].add(sv)
            dk = str(ev.get("digest_key") or "").strip()
            if dk:
                rec[4].add(dk)
    by_source = {k: 0 for k in _SIDECAR_SOURCES}
    caller_kind_tasks = 0
    consumed_events = 0
    for tid, (src, ck, explicit_true, shas, dkeys) in entries.items():
        if src in by_source:
            by_source[src] += 1
        if ck == "swarm_sidecar":
            caller_kind_tasks += 1
        if (
            explicit_true
            or tid in ref_task
            or any(sv in ref_sha for sv in shas)
            or any(dk in ref_digest for dk in dkeys)
        ):
            consumed_events += 1
    res = {
        "total_events": len(entries),
        "consumed_events": consumed_events,
        "caller_kind_tasks": caller_kind_tasks,
        "by_source": by_source,
    }
    with _CACHE_LOCK:
        if len(_MEM_SIDECAR_SUM_CACHE) >= 32:
            _MEM_SIDECAR_SUM_CACHE.clear()
        _MEM_SIDECAR_SUM_CACHE[ckey] = {"_refs_ref": consumed_refs, "_refs_val": copy.deepcopy(consumed_refs), "res": res}
    return copy.deepcopy(res)


def _build_sidecar_summary(
    bridge_root: Path,
    t_dir: Path,
    *,
    since_ts: Optional[float],
    until_ts: Optional[float],
    today_only: bool,
    today_str: str,
    since_date: Optional[str],
    include_synthetic: bool,
    include_uncollected: bool,
    caller_kind_offload_tasks: int,
    consumed_refs: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    sc_status = _safe_sidecar_status(bridge_root)
    ev_sum = _summarize_sidecar_events(
        t_dir,
        since_ts=since_ts,
        until_ts=until_ts,
        today_only=today_only,
        today_str=today_str,
        since_date=since_date,
        include_synthetic=include_synthetic,
        include_uncollected=include_uncollected,
        consumed_refs=consumed_refs,
    )
    gov = sc_status.get("governor") if isinstance(sc_status.get("governor"), dict) else {}
    paused_reason = str(gov.get("paused_reason") or "").strip()
    if not paused_reason:
        w_ok, l_ok = gov.get("web_allowed"), gov.get("local_allowed")
        w_rsn, l_rsn = str(gov.get("web_reason") or "").strip(), str(gov.get("local_reason") or "").strip()
        if w_ok is False and l_ok is False:
            paused_reason = w_rsn or l_rsn or "paused"
        elif w_ok is False and w_rsn:
            paused_reason = f"web:{w_rsn}"
        elif l_ok is False and l_rsn:
            paused_reason = f"local:{l_rsn}"
        else:
            paused_reason = "none"
    by_src = ev_sum["by_source"]
    raw_counts = sc_status.get("counts") if isinstance(sc_status.get("counts"), dict) else {}
    state_counts: Dict[str, Any] = {
        "p1_audit": _safe_int(raw_counts.get("p1_audit")),
        "p1_log": _safe_int(raw_counts.get("p1_log")),
        "p1_log_offline": _safe_int(raw_counts.get("p1_log_offline")),
        "p2_digest": _safe_int(raw_counts.get("p2_digest")),
        "skipped": _safe_int(raw_counts.get("skipped")),
    }
    for ck, cv in raw_counts.items():
        if ck not in state_counts:
            state_counts[ck] = cv
    win_total = sum(int(by_src.get(k) or 0) for k in _SIDECAR_SOURCES)
    st_active_total = state_counts["p1_audit"] + state_counts["p1_log"] + state_counts["p2_digest"]
    used_state_fallback = bool(win_total == 0 and st_active_total > 0)
    eff_audit = state_counts["p1_audit"] if used_state_fallback else int(by_src["swarm_sidecar_audit"])
    eff_log = state_counts["p1_log"] if used_state_fallback else int(by_src["swarm_sidecar_log"])
    eff_digest = state_counts["p2_digest"] if used_state_fallback else int(by_src["swarm_sidecar_digest"])
    offline_log = state_counts["p1_log_offline"]
    running = bool(sc_status.get("running", False))
    ev_tot = int(ev_sum["total_events"])
    ev_cons = int(ev_sum["consumed_events"])
    hit_pct = round(100.0 * ev_cons / ev_tot, 2) if ev_tot > 0 else None
    hit_warn = bool(ev_tot > 0 and hit_pct is not None and hit_pct < _SIDECAR_HIT_WARN_PCT)
    return {
        "running": running,
        "state": "running" if running else "stopped",
        "pid": sc_status.get("pid"),
        "enabled": bool(sc_status.get("enabled", False)),
        "last_tick_at": str(sc_status.get("last_tick_at") or ""),
        "paused_reason": paused_reason,
        "governor": gov,
        "state_counts": state_counts,
        "lifetime_counts": {
            "audit": state_counts["p1_audit"],
            "log": state_counts["p1_log"],
            "offline_log": offline_log,
            "digest": state_counts["p2_digest"],
            "skipped": state_counts["skipped"],
        },
        "counts_source": "state_counts" if used_state_fallback else "offload_events",
        "recent_audits_count": int(sc_status.get("recent_audits_count") or 0),
        "recent_logs_count": int(sc_status.get("recent_logs_count") or 0),
        "events_total": ev_tot,
        "consumed_events": ev_cons,
        "hit_rate_pct": hit_pct,
        "hit_rate_warn": hit_warn,
        "caller_kind_tasks": max(int(ev_sum["caller_kind_tasks"]), int(caller_kind_offload_tasks)),
        "by_source": by_src,
        "audit_events": eff_audit,
        "log_events": eff_log,
        "offline_log_events": offline_log,
        "digest_events": eff_digest,
    }


def _realized_share(delta: int, actual: Optional[int]) -> Tuple[Optional[float], Optional[float], bool]:
    if actual is None:
        return None, None, False
    if delta == 0:
        return 0.0, 0.0, False
    denom_raw = actual + delta
    if delta > 0:
        pct = round(100.0 * delta / denom_raw, 2)
        return pct, pct, False
    if denom_raw > 0:
        signed = max(-100.0, round(100.0 * delta / denom_raw, 2))
        return 0.0, signed, False
    denom_safe = max(actual, abs(delta))
    return 0.0, round(100.0 * delta / denom_safe, 2), True


def _merge_intervals(ivs: List[Tuple[float, float]]) -> Tuple[List[float], List[float]]:
    if not ivs:
        return [], []
    ivs.sort()
    m_s: List[float] = [ivs[0][0]]
    m_e: List[float] = [ivs[0][1]]
    for s, e in ivs[1:]:
        if s <= m_e[-1]:
            if e > m_e[-1]:
                m_e[-1] = e
        else:
            m_s.append(s)
            m_e.append(e)
    return m_s, m_e


def _has_interval_overlap(merged: Optional[Tuple[List[float], List[float]]], lo: float, hi: float) -> bool:
    if not merged:
        return False
    starts, ends = merged
    if not starts:
        return False
    pos = bisect.bisect_right(starts, hi) - 1
    return pos >= 0 and ends[pos] >= lo


def _has_point_in_range(pts: Optional[List[float]], lo: float, hi: float) -> bool:
    if not pts:
        return False
    pos = bisect.bisect_left(pts, lo)
    return pos < len(pts) and pts[pos] <= hi


def _sess_aliases(sid: str) -> frozenset:
    sv = (sid or "").strip()
    if not sv or sv.startswith("__unlinked:"):
        return frozenset()
    with _CACHE_LOCK:
        hit = _MEM_SESS_ALIAS_CACHE.get(sv)
    if hit is None:
        h = hashlib.sha256(sv.encode("utf-8")).hexdigest()
        hit = frozenset((sv, h[:16], h))
        with _CACHE_LOCK:
            if len(_MEM_SESS_ALIAS_CACHE) >= 16384:
                _MEM_SESS_ALIAS_CACHE.clear()
            _MEM_SESS_ALIAS_CACHE[sv] = hit
    return hit


_LEDGER_IDS = ("task_id", "trace_id", "attempt_id", "file_hash", "artifact_content_sha256")
_LEDGER_SCOPE = ("_session", "episode_id", "cache_epoch_id")
_LEDGER_INDEX = _LEDGER_IDS + ("digest_key",)


def _read_span(value):
    """Normalize bounded reads to half-open intervals. Unknown != unbounded."""
    if value is None or value == "":
        return None
    if value == "full":
        return "full"
    if isinstance(value, dict):
        a, b = value.get("start_line"), value.get("end_line")
        if type(a) is int and type(b) is int and 0 < a <= b:
            return a, b + 1
    return "invalid"


def _ledger_row(row, canon):
    rec = dict(row)
    rec["task_id"] = rec.get("task_id") or rec.get("job_id")
    rec["trace_id"] = rec.get("trace_id") or rec.get("offload_id")
    rec["artifact_content_sha256"] = rec.get("artifact_content_sha256") or rec.get("file_sha")
    rec["_session"] = canon(str(rec.get("agy_session_id") or rec.get("session_hash") or rec.get("root_session_hash") or ""))
    rec["_span"] = _read_span(rec.get("read_range"))
    for key in _LEDGER_INDEX + _LEDGER_SCOPE:
        v = rec.get(key)
        rec[key] = str(v).strip() if type(v) in (str, int) else ""
    return rec


class _ReadIndex:
    """Index first, then join. File order and skewed timestamps are not causality."""
    def __init__(self, rows):
        self.by_key = {}
        for row in rows:
            for k in _LEDGER_INDEX:
                if row[k]:
                    self.by_key.setdefault((k, row[k]), []).append(row)

    def matches(self, row, *, reread=False, consumption=False):
        seen = set()
        for key in _LEDGER_INDEX:
            for ref in self.by_key.get((key, row[key]), ()):
                if id(ref) in seen:
                    continue
                seen.add(id(ref))
                # Never let a looser fallback override a contradictory known ID.
                if any(row[k] and ref[k] and row[k] != ref[k] for k in _LEDGER_IDS + _LEDGER_SCOPE):
                    continue
                if not reread and row["_span"] and ref["_span"] and row["_span"] != ref["_span"]:
                    continue
                same_task = bool(row["task_id"] and ref["task_id"])
                same_attempt = all(row[k] and ref[k] for k in ("trace_id", "attempt_id"))
                same_version = bool(row["artifact_content_sha256"] and ref["artifact_content_sha256"])
                same_file = bool(row["file_hash"] and ref["file_hash"])
                scoped = all(row[k] and ref[k] for k in ("_session", "episode_id"))
                if consumption:
                    # Old anonymous sidecar rows carried only a content SHA or
                    # digest key. A unique *delivery* may still promote one.
                    anonymous_sidecar = not ref["_session"] and ref.get("caller_kind") == "swarm_sidecar"
                    legacy_delivery = row["_session"] and ref["_session"] and row["episode_id"] and not ref["episode_id"]
                    if (same_task or same_attempt or (row["digest_key"] and ref["digest_key"])
                            or ((anonymous_sidecar or legacy_delivery) and same_version)):
                        yield ref
                        continue
                if (same_version or same_file) and (scoped or (same_task and same_attempt)):
                    yield ref


def _enrich_read(row, ref):
    """Fill missing provenance only. Do not replace measured amounts or times."""
    merged = row.copy()
    for key in _LEDGER_INDEX + _LEDGER_SCOPE + ("_span", "agy_session_id", "session_hash", "total_lines"):
        if not merged.get(key) and ref.get(key):
            merged[key] = ref[key]
    return merged


def _read_ledger(candidates, consumed_refs, read_refs, canon, *, allow_guard_only):
    """Attach read evidence to measured deliveries, never to a generated digest."""
    events = [_ledger_row(e, canon) for e in read_refs if isinstance(e, dict)]
    overwrites = _ReadIndex(e for e in events if e["event"] == "zero_step_read_overwritten")

    def with_overwrite(ev):
        row = _ledger_row(ev, canon)
        matches = list(overwrites.matches(row))
        if len(matches) > 1 and any(len({m[k] for m in matches if m[k]}) > 1
                                    for k in _LEDGER_IDS + _LEDGER_SCOPE + ("_span",)):
            return row  # Anonymous historical data cannot select a version.
        for match in matches:
            row = _enrich_read(row, match)
        return row

    rows = [with_overwrite(c) for c in candidates if isinstance(c, dict)]
    by_origin = _ReadIndex(rows)
    delivered = {}
    # Consumption evidence can arrive well after (or before) the reread.
    for ev in consumed_refs:
        if not isinstance(ev, dict) or ev.get("consumed_by_agy") is False:
            continue
        if ev.get("event") == "stop_audit" and ev.get("consumed_by_agy") is not True:
            continue
        ref = with_overwrite(ev)
        linked = list(by_origin.matches(ref, consumption=True))
        if len(linked) > 1:
            # Prefer an exact task/version over a digest-only alias. A tie
            # across attempts cannot identify which result was delivered.
            for k in _LEDGER_IDS + ("_session", "episode_id", "digest_key"):
                if ref[k]:
                    linked = [item for item in linked if item[k]] or linked
        if len(linked) == 1:
            delivered.setdefault(id(linked[0]), []).append(ref)
        elif allow_guard_only and not linked and all(ref[k] for k in _LEDGER_IDS):
            # A self-contained delivery can be replayed without an offload
            # row, but may not bypass a conflicting or ambiguous task record.
            u = _safe_int(ref.get("raw_input_tokens_est") or ref.get("raw_in"))
            o = _safe_int(ref.get("condensed_result_tokens_est") or ref.get("cond_out"))
            if u > 0 and o > 0 and not by_origin.by_key.get(("task_id", ref["task_id"])):
                rows.append({**ref, "raw_input_tokens_est": u, "condensed_result_tokens_est": o,
                             "consumed_by_agy": True, "consumption_source": "guard_consumed"})

    for idx, row in enumerate(rows):
        # Keep the old inferred classification in analytics for compatibility,
        # but a worker merely collecting output is not proof AGY consumed it.
        if row.get("consumption_source") == "legacy_inferred_main_collect" and row.get("event_type") != "consume":
            row["consumed_by_agy"] = False
        if row.get("consumption_source") == "legacy_inferred_uncollected":
            continue
        if id(row) in delivered:
            refs = delivered[id(row)]
            ref = min(refs, key=lambda r: (r.get("ts_epoch") or 0, tuple(r[k] for k in _LEDGER_IDS)))
            row = rows[idx] = _enrich_read(row, ref)
            if row.get("consumed_by_agy") is not True:
                row.update(consumed_by_agy=True, consumption_source="guard_consumed")
                if ref.get("ts_epoch"):
                    row["consumed_ts_epoch"] = ref["ts_epoch"]

    by_delivery = _ReadIndex(row for row in rows if row.get("consumed_by_agy") is True)
    for ev in events:
        if ev["event"] == "zero_step_read_overwritten" or ev["_span"] == "invalid":
            continue
        if ev["event"] == "read_observed" and (not ev["_span"] or _safe_int(ev.get("raw_bytes")) <= 0):
            continue
        hits = list(by_delivery.matches(ev, reread=True))
        if any(len({r[k] for r in hits if r[k]}) > 1 for k in ("artifact_content_sha256", "file_hash", "_session", "cache_epoch_id")):
            continue  # a legacy path-only read cannot choose between versions
        for row in hits:
            if not row.get("total_lines") and ev.get("total_lines"):
                row["total_lines"] = ev["total_lines"]
            row.setdefault("_rereads", set()).add(ev["_span"] or "full")
    return sorted(rows, key=lambda r: (r.get("consumed_ts_epoch") or r.get("ts_epoch") or 0, tuple(r[k] for k in _LEDGER_IDS)))


def _read_clawback(row, delta_u):
    """Round once after clipping and union; never erase a negative saving."""
    spans = row.get("_rereads")
    if delta_u <= 0 or not spans or row["_span"] == "invalid":
        return 0
    if "full" in spans:
        return delta_u
    base = row["_span"]
    if not isinstance(base, tuple):
        lines = _safe_int(row.get("total_lines"))
        if lines <= 0:
            return 0  # Cannot infer line density from bytes.
        base = (1, lines + 1)
    lo, hi = base
    starts, ends = _merge_intervals([(max(lo, a), min(hi, b)) for a, b in spans if a < hi and b > lo])
    covered = sum(b - a for a, b in zip(starts, ends))
    width = hi - lo
    return min(delta_u, (delta_u * covered + width // 2) // width)


def _compute_wave8_metrics(
    *,
    candidates: List[Dict[str, Any]],
    trigger_events_ts: List[Any],
    adoption_events_ts: List[Any],
    consumed_refs: List[Dict[str, Any]],
    tx_ext: Optional[Dict[str, Any]],
    snap: Optional[Dict[str, Any]],
    sidecar: Dict[str, Any],
    utilization: Dict[str, Any],
    read_refs: Optional[List[Dict[str, Any]]] = None,
    allow_guard_only: bool = True,
) -> Dict[str, Any]:
    read_refs = read_refs or []
    w8_sig = (
        bool(isinstance(snap, dict) and snap.get("window_matched", False)),
        int(snap.get("uncached_input_tokens") or 0) if isinstance(snap, dict) else None,
        int(snap.get("cache_read_tokens") or 0) if isinstance(snap, dict) else None,
        int(snap.get("mid_zero_input_tokens") or 0) if (isinstance(snap, dict) and snap.get("mid_zero_input_tokens") is not None) else None,
        sidecar.get("hit_rate_pct"),
        bool(sidecar.get("hit_rate_warn")),
        int(sidecar.get("consumed_events") or 0),
        int(sidecar.get("events_total") or 0),
        utilization.get("slot_load_pct"),
        len(candidates),
        len(trigger_events_ts),
        len(adoption_events_ts),
        len(consumed_refs),
        len(read_refs),
        allow_guard_only,
        int((tx_ext or {}).get("nonbridge_ttl_mid_zero_tokens") or 0),
        int((tx_ext or {}).get("nonbridge_ttl_mid_zero_steps") or 0),
    )
    with _CACHE_LOCK:
        for m_sig, m_cand, m_tr, m_ad, m_cr, m_rr, m_tx, m_res in _MEM_W8_METRICS_CACHE:
            if (
                m_sig == w8_sig
                and (m_tx is tx_ext)
                and (m_cand is candidates or m_cand == candidates)
                and (m_tr is trigger_events_ts or m_tr == trigger_events_ts)
                and (m_ad is adoption_events_ts or m_ad == adoption_events_ts)
                and (m_cr is consumed_refs or m_cr == consumed_refs)
                and (m_rr is read_refs or m_rr == read_refs)
            ):
                return copy.deepcopy(m_res)

    _aliases = _sess_aliases

    session_steps: Dict[str, Tuple[List[float], List[int], List[int]]] = (tx_ext or {}).get("session_steps") or {}
    canon_map: Dict[str, str] = dict((tx_ext or {}).get("session_canonical") or {})
    heavy_jumps: List[Tuple[str, float, int]] = (tx_ext or {}).get("heavy_jumps") or []

    # Seed cross-alias canonical map from raw session IDs before DedupKey or cluster grouping.
    for c in candidates:
        if not isinstance(c, dict):
            continue
        sv = str(c.get("agy_session_id") or "").strip()
        if sv and not sv.startswith("__unlinked:") and sv not in canon_map:
            for al in _aliases(sv):
                canon_map.setdefault(al, sv)
    for ref in consumed_refs + read_refs:
        if not isinstance(ref, dict):
            continue
        sv = str(ref.get("agy_session_id") or "").strip()
        if sv and not sv.startswith("__unlinked:") and sv not in canon_map:
            for al in _aliases(sv):
                canon_map.setdefault(al, sv)
        # The guard hashes a session filename, not necessarily the raw AGY
        # id. Preserve the alias when the same event explicitly supplies both.
        if sv and ref.get("session_hash"):
            canon_map.setdefault(str(ref["session_hash"]).strip(), sv)
    for ev_list in (trigger_events_ts, adoption_events_ts):
        for row in ev_list:
            if not isinstance(row, (list, tuple)) or len(row) <= 1:
                continue
            sv = str(row[1] or "").strip()
            if (
                sv
                and not sv.startswith("__unlinked:")
                and not (len(sv) in (16, 64) and all(ch in "0123456789abcdefABCDEF" for ch in sv))
                and sv not in canon_map
            ):
                for al in _aliases(sv):
                    canon_map.setdefault(al, sv)

    def _canon_sid(sid: str) -> str:
        sv = (sid or "").strip()
        if not sv or sv.startswith("__unlinked:"):
            return sv
        return canon_map.get(sv, sv)

    consumed_events_raw = 0
    consumed_events_deduped = 0
    dedup_dropped = 0
    explicit_consumed = 0
    legacy_inferred_consumed = 0
    unlinked_session_events = 0
    response_cache_admitted = 0
    k_j_matched_events = 0
    k_j_unlinked_events = 0
    k_j_values: List[int] = []
    s_in_gross = delta_c_gross = 0
    s_in_clawback = delta_c_clawback = 0
    clawback_events = clawback_partial_events = 0

    seen_dedup: Set[Tuple[str, str, str]] = set()
    admitted_for_adoption: List[Tuple[str, Optional[float], str, Set[str]]] = []
    bridge_cover_points: List[Tuple[float, float, Set[str]]] = []

    ledger_rows = _read_ledger(candidates, consumed_refs, read_refs, _canon_sid, allow_guard_only=allow_guard_only)
    for idx, c in enumerate(ledger_rows):
        tid = str(c.get("task_id") or "").strip() or f"__row_{idx}"
        art_sha = str(c.get("artifact_content_sha256") or c.get("file_sha") or "").strip()
        d_key = str(c.get("digest_key") or "").strip()
        agy_sid = str(c.get("agy_session_id") or "").strip()
        sh = str(c.get("session_hash") or "").strip()
        rsh = str(c.get("root_session_hash") or "").strip()
        did = str(c.get("decision_id") or "").strip()
        ck = str(c.get("caller_kind") or "").strip()
        t_ep_raw = c.get("consumed_ts_epoch") if c.get("consumed_ts_epoch") is not None else c.get("ts_epoch")
        t_ep = float(t_ep_raw) if t_ep_raw is not None else None

        consumed = c.get("consumed_by_agy") is True
        c_src = str(c.get("consumption_source") or ("explicit" if consumed else ""))

        if t_ep is not None and (consumed or ck != "swarm_sidecar"):
            cov_sids = {_canon_sid(s) for s in (agy_sid, sh, rsh) if s}
            bridge_cover_points.append((t_ep, t_ep, cov_sids))

        if not consumed or min(_safe_int(c.get(k)) for k in ("raw_input_tokens_est", "condensed_result_tokens_est")) <= 0:
            continue

        consumed_events_raw += 1
        raw_sid = _canon_sid(agy_sid) or _canon_sid(rsh) or _canon_sid(sh)
        is_unlinked_sess = not bool(raw_sid)
        eff_sid = raw_sid if raw_sid else f"__unlinked:{tid}"

        steps_tup = None
        for cand_sid in (eff_sid, agy_sid, rsh, sh):
            if not cand_sid or cand_sid.startswith("__unlinked:"):
                continue
            steps_tup = session_steps.get(cand_sid)
            if steps_tup is not None:
                break

        k_j = 0
        matched_epoch = "e0"
        k_j_matched = False
        if steps_tup is not None and t_ep is not None:
            eps, k_afters, epoch_ids = steps_tup
            pos = bisect.bisect_left(eps, t_ep - 1.0)
            if pos < len(eps) and (eps[pos] - t_ep) <= 300.0:
                k_j = int(k_afters[pos])
                matched_epoch = f"e{int(epoch_ids[pos])}"
                k_j_matched = True

        eff_epoch = c["cache_epoch_id"] or matched_epoch
        # Two non-overlapping slices are distinct credits. A retry of the
        # same slice within this cache epoch is not a second saving.
        span = c["_span"] or "full"
        dedup_keys: List[Tuple[str, str, str]] = []
        if art_sha:
            dedup_keys.append((eff_sid, eff_epoch, f"sha:{art_sha}:{span}"))
        if d_key:
            dedup_keys.append((eff_sid, eff_epoch, f"dk:{d_key}:{span}"))
        if c["trace_id"] and c["attempt_id"]:
            dedup_keys.append((eff_sid, eff_epoch, f"attempt:{c['trace_id']}:{c['attempt_id']}:{c['file_hash']}:{span}"))
        if not dedup_keys:
            dedup_keys.append((eff_sid, eff_epoch, f"__task:{tid}:{span}"))
        if any(dk_t in seen_dedup for dk_t in dedup_keys):
            seen_dedup.update(dedup_keys)
            dedup_dropped += 1
            continue
        seen_dedup.update(dedup_keys)

        consumed_events_deduped += 1
        if is_unlinked_sess:
            unlinked_session_events += 1
        if c_src in ("explicit", "guard_consumed"):
            explicit_consumed += 1
        else:
            legacy_inferred_consumed += 1
        ch_l = str(c.get("channel") or "").strip().lower()
        pool_l = str(c.get("pool") or "").strip().lower()
        if ch_l == "response-cache" or pool_l == "response-cache":
            response_cache_admitted += 1
        if k_j_matched:
            k_j_matched_events += 1
        else:
            k_j_unlinked_events += 1
        k_j_values.append(k_j)

        raw_in = int(c.get("raw_input_tokens_est") or 0)
        cond_out = int(c.get("condensed_result_tokens_est") or 0)
        delta_u = raw_in - cond_out
        clawback = _read_clawback(c, delta_u)
        s_in_gross += delta_u
        delta_c_gross += delta_u * k_j
        s_in_clawback += clawback
        delta_c_clawback += clawback * k_j
        clawback_events += int(clawback > 0)
        clawback_partial_events += int(0 < clawback < delta_u)

        cand_sids = {_canon_sid(s) for s in (eff_sid, agy_sid, sh, rsh) if s and not s.startswith("__unlinked:")}
        admitted_for_adoption.append((eff_sid, t_ep, did, cand_sids))

    s_in_realized = s_in_gross - s_in_clawback
    delta_c_realized = delta_c_gross - delta_c_clawback
    window_matched = bool(isinstance(snap, dict) and snap.get("window_matched", False))
    u_actual: Optional[int] = int(snap.get("uncached_input_tokens") or 0) if window_matched else None
    c_actual: Optional[int] = int(snap.get("cache_read_tokens") or 0) if window_matched else None

    eta_in_pct, eta_in_signed_pct, in_denom_guarded = _realized_share(s_in_realized, u_actual)
    eta_cache_pct, eta_cache_signed_pct, cache_denom_guarded = _realized_share(delta_c_realized, c_actual)

    k_len = len(k_j_values)
    k_j_mean = round(sum(k_j_values) / k_len, 2) if k_len > 0 else 0.0
    if k_len > 0:
        sk_vals = sorted(k_j_values)
        k_j_p50 = float(sk_vals[k_len // 2]) if (k_len % 2 == 1) else round(0.5 * (sk_vals[k_len // 2 - 1] + sk_vals[k_len // 2]), 2)
    else:
        k_j_p50 = 0.0

    # Eligible offload adoption (U_bridge) with 60s episode dedup
    sorted_tr: List[Tuple[str, float, str, str]] = []
    for row in trigger_events_ts:
        if not isinstance(row, (list, tuple)) or len(row) < 1 or row[0] is None:
            continue
        ep_v = float(row[0])
        sk_v = _canon_sid(str(row[1] or "")) if len(row) > 1 else ""
        did_v = str(row[2] or "").strip() if len(row) > 2 else ""
        epk_v = str(row[3] or "").strip() if len(row) > 3 else ""
        sorted_tr.append((sk_v, ep_v, did_v, epk_v))
    sorted_tr.sort(key=lambda item: (item[0], item[1]))

    guard_clusters: List[Dict[str, Any]] = []
    for sk_v, ep_v, did_v, epk_v in sorted_tr:
        if (
            sk_v != ""
            and guard_clusters
            and guard_clusters[-1]["sess_key"] == sk_v
            and (ep_v - guard_clusters[-1]["end"]) <= _EPISODE_DEDUP_WINDOW_S
        ):
            cl = guard_clusters[-1]
            cl["end"] = ep_v
            if did_v:
                cl["dids"].add(did_v)
            if epk_v:
                cl["ep_ks"].add(epk_v)
        else:
            guard_clusters.append({
                "sess_key": sk_v,
                "start": ep_v,
                "end": ep_v,
                "dids": {did_v} if did_v else set(),
                "ep_ks": {epk_v} if epk_v else set(),
            })

    ad_by_sid: Dict[str, List[float]] = {}
    ad_unlinked: List[float] = []
    ad_dids: Set[str] = set()
    ad_ep_ks: Set[str] = set()
    for row in adoption_events_ts:
        if not isinstance(row, (list, tuple)) or len(row) < 1 or row[0] is None:
            continue
        ep_v = float(row[0])
        sk_v = _canon_sid(str(row[1] or "")) if len(row) > 1 else ""
        did_v = str(row[2] or "").strip() if len(row) > 2 else ""
        epk_v = str(row[3] or "").strip() if len(row) > 3 else ""
        if did_v:
            ad_dids.add(did_v)
        if epk_v:
            ad_ep_ks.add(epk_v)
        als = _aliases(sk_v)
        if als:
            for al in als:
                ad_by_sid.setdefault(al, []).append(ep_v)
        else:
            ad_unlinked.append(ep_v)
        bridge_cover_points.append((ep_v, ep_v, {sk_v} if sk_v else set()))
    ad_unlinked.sort()
    for pts in ad_by_sid.values():
        pts.sort()

    cand_by_did: Dict[str, List[int]] = {}
    cand_by_sid: Dict[str, List[Tuple[float, int]]] = {}
    cand_unlinked: List[Tuple[float, int]] = []
    for c_idx, (_c_sid, c_ep, c_did, c_sids) in enumerate(admitted_for_adoption):
        if c_did:
            cand_by_did.setdefault(c_did, []).append(c_idx)
        if c_ep is not None:
            c_als: Set[str] = set()
            for cs in c_sids:
                c_als.update(_aliases(cs))
            if c_als:
                for al in c_als:
                    cand_by_sid.setdefault(al, []).append((c_ep, c_idx))
            else:
                cand_unlinked.append((c_ep, c_idx))
    cand_unlinked.sort()
    cand_unlinked_eps = [r[0] for r in cand_unlinked]
    cand_sid_eps: Dict[str, List[float]] = {}
    for al, rows in cand_by_sid.items():
        rows.sort()
        cand_sid_eps[al] = [r[0] for r in rows]

    adopted_guard_episodes = 0
    guard_bypassed_episodes = 0
    attached_cand_idx: Set[int] = set()
    used_ad_unlinked: Set[int] = set()
    for cl in guard_clusters:
        is_adopted = bool((cl["dids"] & ad_dids) or (cl["ep_ks"] & ad_ep_ks))
        lo, hi = cl["start"] - 5.0, cl["end"] + _EPISODE_DEDUP_WINDOW_S
        cl_als = _aliases(cl["sess_key"])
        for d_v in cl["dids"]:
            for c_idx in cand_by_did.get(d_v, ()):
                is_adopted = True
                attached_cand_idx.add(c_idx)
        if not cl_als:
            if not is_adopted:
                u_pos = bisect.bisect_left(ad_unlinked, lo)
                while u_pos < len(ad_unlinked) and ad_unlinked[u_pos] <= hi:
                    if u_pos not in used_ad_unlinked:
                        used_ad_unlinked.add(u_pos)
                        is_adopted = True
                        break
                    u_pos += 1
            p0 = bisect.bisect_left(cand_unlinked_eps, lo)
            while p0 < len(cand_unlinked_eps) and cand_unlinked_eps[p0] <= hi:
                c_idx = cand_unlinked[p0][1]
                if c_idx not in attached_cand_idx:
                    is_adopted = True
                    attached_cand_idx.add(c_idx)
                    break
                p0 += 1
        else:
            if not is_adopted:
                for al in cl_als:
                    if _has_point_in_range(ad_by_sid.get(al), lo, hi):
                        is_adopted = True
                        break
            for al in cl_als:
                eps_l = cand_sid_eps.get(al)
                if not eps_l:
                    continue
                rows_l = cand_by_sid[al]
                p0 = bisect.bisect_left(eps_l, lo)
                while p0 < len(eps_l) and eps_l[p0] <= hi:
                    is_adopted = True
                    attached_cand_idx.add(rows_l[p0][1])
                    p0 += 1
        if is_adopted:
            adopted_guard_episodes += 1
        else:
            guard_bypassed_episodes += 1
        bridge_cover_points.append((cl["start"], cl["end"], {cl["sess_key"]} if cl["sess_key"] else set()))

    proactive_with_ts: List[Tuple[str, float, Set[str]]] = []
    proactive_no_ts = 0
    for c_idx, (c_sid, c_ep, _c_did, c_sids) in enumerate(admitted_for_adoption):
        if c_idx in attached_cand_idx:
            continue
        if c_ep is None:
            proactive_no_ts += 1
        else:
            proactive_with_ts.append((c_sid, c_ep, c_sids))
    proactive_with_ts.sort(key=lambda row: (row[1], row[0]))

    proactive_clusters: List[Tuple[str, float, float, Set[str]]] = []
    for c_sid, c_ep, c_sids in proactive_with_ts:
        c_als = _aliases(c_sid)
        matched_idx = -1
        for p_idx in range(len(proactive_clusters) - 1, -1, -1):
            p_sid, _p_start, p_end, _p_sids = proactive_clusters[p_idx]
            delta_t = c_ep - p_end
            if delta_t > _EPISODE_DEDUP_WINDOW_S:
                break
            if delta_t < 0.0:
                continue
            if c_sid == p_sid or (c_als and bool(c_als & _aliases(p_sid))):
                matched_idx = p_idx
                break
        if matched_idx >= 0:
            p_sid, p_start, p_end, p_sids = proactive_clusters.pop(matched_idx)
            proactive_clusters.append((p_sid, p_start, max(p_end, c_ep), p_sids | c_sids))
        else:
            proactive_clusters.append((c_sid, c_ep, c_ep, set(c_sids)))
    for _p_sid, p_start, p_end, p_sids in proactive_clusters:
        bridge_cover_points.append((p_start, p_end, p_sids))

    adopted_episodes = adopted_guard_episodes + len(proactive_clusters) + proactive_no_ts

    # Index cover intervals by session alias for O(log K) silent_heavy_bypass lookup
    cov_by_sid_raw: Dict[str, List[Tuple[float, float]]] = {}
    cov_unlinked_raw: List[Tuple[float, float]] = []
    for cov_start, cov_end, cov_sids in bridge_cover_points:
        iv = (cov_start, cov_end)
        c_als_all: Set[str] = set()
        for cs in cov_sids:
            c_als_all.update(_aliases(cs))
        if c_als_all:
            for al in c_als_all:
                cov_by_sid_raw.setdefault(al, []).append(iv)
        else:
            cov_unlinked_raw.append(iv)
    cov_unlinked_merged = _merge_intervals(cov_unlinked_raw)
    cov_sid_merged = {al: _merge_intervals(ivs) for al, ivs in cov_by_sid_raw.items()}

    # Cluster heavy_jumps by (session_id, 60s) and filter covered clusters
    sorted_hj = sorted(((str(s), float(ep)) for s, ep, _tok in heavy_jumps), key=lambda row: (row[0], row[1]))
    hj_clusters: List[Tuple[str, float, float]] = []
    for h_sid, h_ep in sorted_hj:
        if hj_clusters and hj_clusters[-1][0] == h_sid and (h_ep - hj_clusters[-1][2]) <= _EPISODE_DEDUP_WINDOW_S:
            prev_sid, prev_start, _prev_end = hj_clusters[-1]
            hj_clusters[-1] = (prev_sid, prev_start, h_ep)
        else:
            hj_clusters.append((h_sid, h_ep, h_ep))

    silent_heavy_bypass_episodes = 0
    for h_sid, h_start, h_end in hj_clusters:
        h_lo, h_hi = h_start - 60.0, h_end + 15.0
        h_als = _aliases(h_sid)
        covered = False
        if not h_als:
            covered = _has_interval_overlap(cov_unlinked_merged, h_lo, h_hi)
        else:
            for al in h_als:
                if _has_interval_overlap(cov_sid_merged.get(al), h_lo, h_hi):
                    covered = True
                    break
        if not covered:
            silent_heavy_bypass_episodes += 1

    bypassed_episodes_total = guard_bypassed_episodes + silent_heavy_bypass_episodes
    tot_episodes = adopted_episodes + bypassed_episodes_total
    u_bridge_pct = round(100.0 * adopted_episodes / tot_episodes, 2) if tot_episodes > 0 else None

    if window_matched and u_actual is not None and isinstance(snap, dict) and snap.get("mid_zero_input_tokens") is not None:
        mid_zero_toks = int(snap["mid_zero_input_tokens"])
        mid_zero_share: Optional[float] = round(100.0 * mid_zero_toks / u_actual, 2) if u_actual > 0 else 0.0
    else:
        mid_zero_share = None

    nb_ttl_toks = int((tx_ext or {}).get("nonbridge_ttl_mid_zero_tokens") or 0)
    nb_ttl_steps = int((tx_ext or {}).get("nonbridge_ttl_mid_zero_steps") or 0)
    if window_matched and u_actual is not None:
        u_ex_ttl = max(0, u_actual - nb_ttl_toks)
        denom_ex_ttl = u_ex_ttl + s_in_realized
        eta_in_ex_ttl_pct: Optional[float] = round(100.0 * s_in_realized / denom_ex_ttl, 2) if denom_ex_ttl > 0 else None
    else:
        eta_in_ex_ttl_pct = None

    res_w8 = {
        "schema_version": "1.0",
        "window_matched": window_matched,
        "admission": {
            "consumed_events_raw": consumed_events_raw,
            "consumed_events_deduped": consumed_events_deduped,
            "dedup_dropped": dedup_dropped,
            "explicit_consumed": explicit_consumed,
            "legacy_inferred_consumed": legacy_inferred_consumed,
            "unlinked_session_events": unlinked_session_events,
            "response_cache_admitted": response_cache_admitted,
        },
        "input_saved": {
            "s_in_gross_tokens": s_in_gross,
            "s_in_clawback_tokens": s_in_clawback,
            "clawback_events": clawback_events,
            "clawback_partial_events": clawback_partial_events,
            "s_in_realized_tokens": s_in_realized,
            "u_actual_tokens": u_actual,
            "u_includes_mid_zero": True,
            "eta_in_pct": eta_in_pct,
            "eta_in_signed_pct": eta_in_signed_pct,
            "denom_guarded": in_denom_guarded,
            "nonbridge_ttl_mid_zero_tokens": nb_ttl_toks,
            "nonbridge_ttl_mid_zero_steps": nb_ttl_steps,
            "eta_in_ex_nonbridge_ttl_pct": eta_in_ex_ttl_pct,
        },
        "cache_retention": {
            "delta_c_gross_tokens": delta_c_gross,
            "delta_c_clawback_tokens": delta_c_clawback,
            "delta_c_realized_tokens": delta_c_realized,
            "c_actual_tokens": c_actual,
            "eta_cache_pct": eta_cache_pct,
            "eta_cache_signed_pct": eta_cache_signed_pct,
            "denom_guarded": cache_denom_guarded,
            "k_j_matched_events": k_j_matched_events,
            "k_j_unlinked_events": k_j_unlinked_events,
            "k_j_mean": k_j_mean,
            "k_j_p50": k_j_p50,
        },
        "offload_adoption": {
            "u_bridge_pct": u_bridge_pct,
            "adopted_episodes": adopted_episodes,
            "bypassed_episodes_total": bypassed_episodes_total,
            "guard_bypassed_episodes": guard_bypassed_episodes,
            "silent_heavy_bypass_episodes": silent_heavy_bypass_episodes,
            "dedup_window_s": _EPISODE_DEDUP_WINDOW_S,
            "silent_heavy_threshold_tokens": _SILENT_HEAVY_JUMP_TOKENS,
        },
        "diagnostics": {
            "mid_zero_share_of_uncached_pct": mid_zero_share,
            "nonbridge_ttl_mid_zero_tokens": nb_ttl_toks,
            "nonbridge_ttl_mid_zero_steps": nb_ttl_steps,
            "eta_in_ex_nonbridge_ttl_pct": eta_in_ex_ttl_pct,
            "sidecar_hit_rate_pct": sidecar.get("hit_rate_pct"),
            "sidecar_hit_rate_warn": bool(sidecar.get("hit_rate_warn")),
            "sidecar_consumed": int(sidecar.get("consumed_events") or 0),
            "sidecar_total": int(sidecar.get("events_total") or 0),
            "slot_load_pct": utilization.get("slot_load_pct"),
        },
    }
    with _CACHE_LOCK:
        if len(_MEM_W8_METRICS_CACHE) >= 8:
            _MEM_W8_METRICS_CACHE.pop(0)
        _MEM_W8_METRICS_CACHE.append((
            w8_sig,
            copy.deepcopy(candidates),
            copy.deepcopy(trigger_events_ts),
            copy.deepcopy(adoption_events_ts),
            copy.deepcopy(consumed_refs),
            copy.deepcopy(read_refs),
            tx_ext,
            res_w8,
        ))
    return copy.deepcopy(res_w8)


_W10_FINE_GAP_BUCKETS: Tuple[Tuple[float, float, str], ...] = (
    (0.0, 30.0, "0-30s"),
    (30.0, 45.0, "30-45s"),
    (45.0, 60.0, "45-60s"),
    (60.0, 75.0, "60-75s"),
    (75.0, 90.0, "75-90s"),
    (90.0, 120.0, "90-120s"),
    (120.0, 180.0, "120-180s"),
    (180.0, 300.0, "180-300s"),
    (300.0, 1e12, ">=300s"),
)
_W10_CTX_50K_BUCKETS: Tuple[Tuple[int, int, str], ...] = (
    (0, 50_000, "0-50K"),
    (50_000, 100_000, "50-100K"),
    (100_000, 150_000, "100-150K"),
    (150_000, 200_000, "150-200K"),
    (200_000, 250_000, "200-250K"),
    (250_000, 10**12, ">=250K"),
)
_W10_THINKING_SUFFIXES = frozenset({"low", "medium", "high", "xhigh", "max", "minimal"})


def _w10_split_model_thinking(model_id: str) -> Tuple[str, str]:
    s = str(model_id or "unknown").strip()
    parts = s.rsplit("-", 1)
    if len(parts) == 2 and parts[1].lower() in _W10_THINKING_SUFFIXES:
        return parts[0], parts[1].lower()
    return s, ""


def _w10_lookup_pricing(base_model: str) -> Tuple[float, float, float]:
    low = base_model.lower()
    for prefix, rates in _DEFAULT_TX_PRICING.items():
        if low.startswith(prefix):
            return rates
    return (1.50, 0.075, 7.50)


_MEM_W10_CPT_CACHE: Dict[Tuple[str, float, float, Tuple[Tuple[str, int, int], ...]], Optional[Dict[str, Any]]] = {}


def recommend_adaptive_handoff_cap(
    evict_by_ctx_50k: Dict[str, Dict[str, Any]],
    *,
    default_cap: int = 180_000,
    cold_rebuild_tokens: int = 40_000,
    p_c: float = 0.05,
) -> Dict[str, Any]:
    """Recommend context handoff soft cap from observed 50K eviction buckets (Wave 11 W11-2)."""
    ordered = (
        ("100-150K", 150_000),
        ("150-200K", 160_000),
        ("200-250K", 180_000),
        (">=250K", 180_000),
    )
    rec_cap = int(default_cap)
    trig_bucket = None
    trig_pct = 0.0
    reason = "default_180k_baseline"
    for b_lbl, cap_cand in ordered:
        row = evict_by_ctx_50k.get(b_lbl) or {}
        tot = int(row.get("tot") or 0)
        pct = float(row.get("p_evict_pct") or 0.0)
        if tot >= 50 and pct >= 2.0:
            rec_cap = min(rec_cap, cap_cand)
            trig_bucket = b_lbl
            trig_pct = pct
            reason = f"eviction_spike_{b_lbl}_ge_2pct"
            break
    saved_per_step = max(1.0, p_c * max(10_000, rec_cap - cold_rebuild_tokens))
    breakeven_steps = round(cold_rebuild_tokens / saved_per_step, 1)
    return {
        "recommended_cap_tokens": rec_cap,
        "breakeven_steps": breakeven_steps,
        "trigger_bucket": trig_bucket,
        "trigger_p_evict_pct": round(trig_pct, 2),
        "reason": reason,
    }


def _zero_step_read_audit(events):
    seen = {"zero_step_read_overwritten": set(), "zero_step_read_reread": set()}
    for ev in events:
        name = str(ev.get("event") or ev.get("event_type") or "")
        if name not in seen:
            continue
        ident = tuple(str(ev.get(k) or "") for k in _LEDGER_IDS)
        # Keep historical unkeyed audit events distinct, but replays of a
        # correlated attempt/range count once even if given a new event_id.
        fallback = "" if any(ident) else ev.get("event_id") or ev.get("ts_epoch") or ev.get("ts_utc") or ev.get("ts")
        seen[name].add((str(ev.get("agy_session_id") or ev.get("session_hash")), str(ev.get("episode_id")),
                        ident, _read_span(ev.get("read_range")), str(fallback)))
    overwritten, rereads = len(seen["zero_step_read_overwritten"]), len(seen["zero_step_read_reread"])
    pct = round(100.0 * rereads / overwritten, 2) if overwritten else 0.0
    return {"overwritten": overwritten, "rereads": rereads, "reread_rate_pct": pct,
            "reread_warn_gt_20pct": bool(overwritten >= 5 and pct > 20.0)}


_HOLDOUT_MIN_SESSIONS, _HOLDOUT_MIN_STEPS = 30, 100
_HOLDOUT_STRATA = ("task_type", "input_size_bucket", "model_tier", "complexity_bucket")


def _holdout_summary(sess_metrics, assignments):
    arms = ("treatment", "control_holdout", "unassigned")
    buckets = {arm: {"sessions": 0, "steps": 0, "total_cost_usd": 0.0} for arm in arms}
    strata = {dim: {} for dim in _HOLDOUT_STRATA}
    for sid, metrics in sess_metrics.items():
        # Never join by an arbitrary prefix: distinct sessions may share it.
        match = assignments.get(sid)
        if not match:
            match = next((assignments[k] for k in sorted(_sess_aliases(sid)) if k in assignments), None)
        arm, attrs = (match[1], match[2]) if match else ("unassigned", {})
        b = buckets[arm]
        b["sessions"] += 1
        b["steps"] += int(metrics["steps"])
        b["total_cost_usd"] += float(metrics["cost_usd"])
        for dim in _HOLDOUT_STRATA:
            value = str(attrs.get(dim) or "unknown").strip()
            if not re.fullmatch(r"[\w .+<>:=/-]{1,64}", value):
                value = "unknown"
            counts = strata[dim].setdefault(value, dict.fromkeys(arms, 0))
            counts[arm] += 1
    t, c = buckets["treatment"], buckets["control_holdout"]
    adequate = all(b["sessions"] >= _HOLDOUT_MIN_SESSIONS and b["steps"] >= _HOLDOUT_MIN_STEPS for b in (t, c))

    def eta(denom):
        if not adequate or not c["total_cost_usd"]:
            return None
        return round(100.0 * (1 - (t["total_cost_usd"] / t[denom]) / (c["total_cost_usd"] / c[denom])), 2)

    result = {
        **buckets, "sample_adequate": adequate,
        "status": "ok" if adequate else "insufficient_sample",
        "deprecated_imbalanced": not adequate,
        "min_sessions_per_arm": _HOLDOUT_MIN_SESSIONS, "min_steps_per_arm": _HOLDOUT_MIN_STEPS,
        "pre_dispatch_strata": strata,
        "eta_net_per_step_pct": eta("steps"), "eta_net_per_session_pct": eta("sessions"),
    }
    for b in buckets.values():
        b["cost_per_step_usd"] = round(b["total_cost_usd"] / b["steps"], 5) if b["steps"] else 0.0
        b["cost_per_session_usd"] = round(b["total_cost_usd"] / b["sessions"], 4) if b["sessions"] else 0.0
        b["total_cost_usd"] = round(b["total_cost_usd"], 4)
    return result


def compute_wave10_cpt_diagnostics(
    brain_dir: Optional[Union[Path, Sequence[Path]]],
    *,
    since_ts: Optional[float] = None,
    until_ts: Optional[float] = None,
    telemetry_dir: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """Compute Wave 10 CPT real-USD ledger (U/C/O), fine-gap P(miss|gap), 50K eviction, thinking-switch, deny-bypass, re-read, and holdout A/B diagnostics."""
    if brain_dir is None:
        return None
    dirs = [Path(brain_dir)] if isinstance(brain_dir, (str, Path)) else [Path(d) for d in brain_dir]
    dirs = [d for d in dirs if d.is_dir()]
    if not dirs:
        return None
    eff_since = float(since_ts) if since_ts is not None else 0.0
    eff_until = float(until_ts) if until_ts is not None else (time.time() + 60.0)
    by_sid: Dict[str, Tuple[str, Path, int, int]] = {}
    for bdir in dirs:
        with contextlib.suppress(OSError):
            for ent in os.scandir(bdir):
                if not ent.is_dir():
                    continue
                cand = Path(ent.path) / ".system_generated" / "logs" / "transcript.jsonl"
                with contextlib.suppress(OSError):
                    st = cand.stat()
                    if cand.is_file() and st.st_mtime >= eff_since:
                        row = (ent.name, cand, int(st.st_size), int(st.st_mtime_ns))
                        prev_row = by_sid.get(ent.name)
                        if prev_row is None or (row[3], row[2]) > (prev_row[3], prev_row[2]):
                            by_sid[ent.name] = row
    tx_paths: List[Tuple[str, Path, int, int]] = list(by_sid.values())
    if not tx_paths:
        return None
    gf_sig = tuple(analytics._collect_stamps(telemetry_dir, analytics._resolve_funnel_max_archives())[0]) if telemetry_dir else ()
    sig = tuple(sorted((x[0], x[2], x[3]) for x in tx_paths))
    ck = (tuple(str(d) for d in dirs), str(telemetry_dir or ""), round(eff_since, 1), round(eff_until, 1), sig, gf_sig)
    with _CACHE_LOCK:
        if ck in _MEM_W10_CPT_CACHE:
            return copy.deepcopy(_MEM_W10_CPT_CACHE[ck])

    tot_steps = 0
    tot_u = 0
    tot_c = 0
    tot_o = 0
    high_o_steps = 0
    u_usd = 0.0
    c_usd = 0.0
    o_usd = 0.0
    miss_u_usd = 0.0
    by_model: Dict[str, Dict[str, Any]] = {}
    model_sessions: Dict[str, Set[str]] = {}
    fg = {lbl: {"miss": 0, "tot": 0, "miss_u_tokens": 0} for _, _, lbl in _W10_FINE_GAP_BUCKETS}
    ev_ctx = {lbl: {"evict": 0, "tot": 0, "evict_u_tokens": 0} for _, _, lbl in _W10_CTX_50K_BUCKETS}
    sw = {
        "no_change": {"miss": 0, "tot": 0, "miss_u_tokens": 0},
        "thinking_only_any": {"miss": 0, "tot": 0, "miss_u_tokens": 0},
        "medium_to_xhigh": {"miss": 0, "tot": 0, "miss_u_tokens": 0},
        "base_model_switch": {"miss": 0, "tot": 0, "miss_u_tokens": 0},
    }
    deny_stats = {
        "total_denies": 0,
        "followed_bridge": 0,
        "bypassed_via_shell_read": 0,
        "retried_smaller_slice": 0,
        "other": 0,
    }
    sessions_seen: Set[str] = set()
    sess_metrics: Dict[str, Dict[str, Any]] = {}

    for sid, tpath, _sz, _mt in tx_paths:
        prev_tot = 0
        prev_cr = 0
        prev_ts: Optional[float] = None
        prev_model: Optional[str] = None
        saw: List[Tuple[str, str]] = []
        seen = False
        try:
            fh = tpath.open("r", encoding="utf-8", errors="ignore")
        except OSError:
            continue
        with fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except (ValueError, json.JSONDecodeError):
                    continue
                if not isinstance(ev, dict):
                    continue
                et = str(ev.get("type") or "")
                ts = _parse_iso_epoch(ev.get("created_at"))
                if et != "PLANNER_RESPONSE":
                    saw.append((et, str(ev.get("content") or "")))
                    continue
                in_tok = int(ev.get("input_tokens") or 0)
                cr_tok = int(ev.get("cache_read_tokens") or 0)
                out_tok = int(ev.get("output_tokens") or 0)
                model = str(ev.get("model") or "unknown")
                base_m, thk = _w10_split_model_thinking(model)
                tcalls = ev.get("tool_calls") or []
                in_win = ts is not None and eff_since <= ts < eff_until and (in_tok > 0 or cr_tok > 0)
                if in_win:
                    tot_steps += 1
                    tot_u += in_tok
                    tot_c += cr_tok
                    tot_o += out_tok
                    if out_tok > 1500:
                        high_o_steps += 1
                    sessions_seen.add(sid)
                    pu, pc, po = _w10_lookup_pricing(base_m)
                    su = (in_tok * pu) / 1_000_000.0
                    sc = (cr_tok * pc) / 1_000_000.0
                    so = (out_tok * po) / 1_000_000.0
                    u_usd += su
                    c_usd += sc
                    o_usd += so
                    sm = sess_metrics.setdefault(sid, {"steps": 0, "cost_usd": 0.0})
                    sm["steps"] += 1
                    sm["cost_usd"] += su + sc + so
                    bm = by_model.setdefault(
                        base_m,
                        {"steps": 0, "sessions": 0, "u_tokens": 0, "c_tokens": 0, "o_tokens": 0, "cost_usd": 0.0},
                    )
                    bm["steps"] += 1
                    bm["u_tokens"] += in_tok
                    bm["c_tokens"] += cr_tok
                    bm["o_tokens"] += out_tok
                    bm["cost_usd"] += su + sc + so
                    model_sessions.setdefault(base_m, set()).add(sid)

                    joined = "\n".join(x[1] for x in saw)
                    joined_low = joined.lower()
                    if "agy-guard" in joined and ("deny" in joined_low or "denied" in joined_low or "blocked" in joined_low):
                        deny_stats["total_denies"] += 1
                        classified = False
                        for tc in tcalls:
                            if not isinstance(tc, dict):
                                continue
                            nm = str(tc.get("name") or "")
                            arg_s = json.dumps(tc.get("arguments") or tc.get("args") or "", ensure_ascii=False)
                            if "agy-gemini-bridge" in nm or "agy-bridge" in arg_s or "bridge.py" in arg_s:
                                deny_stats["followed_bridge"] += 1
                                classified = True
                                break
                        if not classified:
                            for tc in tcalls:
                                if not isinstance(tc, dict):
                                    continue
                                nm = str(tc.get("name") or "")
                                arg_s = json.dumps(tc.get("arguments") or tc.get("args") or "", ensure_ascii=False)
                                if nm == "run_command" and any(k in arg_s for k in ("sed ", "cat ", "head ", "tail ", "python", "awk ", "grep ")):
                                    deny_stats["bypassed_via_shell_read"] += 1
                                    classified = True
                                    break
                        if not classified:
                            for tc in tcalls:
                                if isinstance(tc, dict) and str(tc.get("name") or "") in ("read_file", "mcp_agy-fast_fast_read_slices"):
                                    deny_stats["retried_smaller_slice"] += 1
                                    classified = True
                                    break
                        if not classified:
                            deny_stats["other"] += 1

                    if seen and prev_ts is not None:
                        gap = ts - prev_ts
                        is_miss = (in_tok >= _SILENT_HEAVY_JUMP_TOKENS) and (cr_tok == 0 or (prev_cr > 0 and cr_tok < prev_cr - 5000))
                        if is_miss:
                            miss_u_usd += 0.95 * su
                        if gap >= 0.0:
                            for lo, hi, lbl in _W10_FINE_GAP_BUCKETS:
                                if lo <= gap < hi:
                                    fg[lbl]["tot"] += 1
                                    if is_miss:
                                        fg[lbl]["miss"] += 1
                                        fg[lbl]["miss_u_tokens"] += in_tok
                                    break
                        has_ckpt = any(x[0] == "CHECKPOINT" for x in saw)
                        has_err = any(x[0] == "ERROR_MESSAGE" for x in saw)
                        prev_base, prev_thk = _w10_split_model_thinking(prev_model or "")
                        if 0.0 <= gap < 120.0 and (not has_ckpt) and (not has_err) and prev_model and prev_cr > 20_000:
                            if prev_model == model:
                                sw["no_change"]["tot"] += 1
                                if is_miss:
                                    sw["no_change"]["miss"] += 1
                                    sw["no_change"]["miss_u_tokens"] += in_tok
                            elif prev_base == base_m:
                                sw["thinking_only_any"]["tot"] += 1
                                if is_miss:
                                    sw["thinking_only_any"]["miss"] += 1
                                    sw["thinking_only_any"]["miss_u_tokens"] += in_tok
                                if prev_thk == "medium" and thk == "xhigh":
                                    sw["medium_to_xhigh"]["tot"] += 1
                                    if is_miss:
                                        sw["medium_to_xhigh"]["miss"] += 1
                                        sw["medium_to_xhigh"]["miss_u_tokens"] += in_tok
                            else:
                                sw["base_model_switch"]["tot"] += 1
                                if is_miss:
                                    sw["base_model_switch"]["miss"] += 1
                                    sw["base_model_switch"]["miss_u_tokens"] += in_tok
                        if 0.0 <= gap < 60.0 and prev_model == model and (not has_ckpt) and (not has_err) and prev_cr > 20_000:
                            for lo, hi, lbl in _W10_CTX_50K_BUCKETS:
                                if lo <= prev_tot < hi:
                                    ev_ctx[lbl]["tot"] += 1
                                    if is_miss:
                                        ev_ctx[lbl]["evict"] += 1
                                        ev_ctx[lbl]["evict_u_tokens"] += in_tok
                                    break

                seen = True
                prev_tot = in_tok + cr_tok
                prev_cr = cr_tok
                prev_ts = ts
                prev_model = model
                saw = []

    if tot_steps <= 0:
        return None
    total_usd = u_usd + c_usd + o_usd
    eff_util = round(100.0 * max(0.0, total_usd - miss_u_usd) / total_usd, 2) if total_usd > 0 else 100.0
    for bm_k, bm_v in by_model.items():
        bm_v["sessions"] = len(model_sessions.get(bm_k) or ())
        bm_v["cost_usd"] = round(bm_v["cost_usd"], 4)
        bm_v["cost_per_step_usd"] = round(bm_v["cost_usd"] / max(1, bm_v["steps"]), 5)
    for row in fg.values():
        row["p_miss_pct"] = round(100.0 * row["miss"] / row["tot"], 2) if row["tot"] > 0 else 0.0
    for row in ev_ctx.values():
        row["p_evict_pct"] = round(100.0 * row["evict"] / row["tot"], 2) if row["tot"] > 0 else 0.0
    for row in sw.values():
        row["p_miss_pct"] = round(100.0 * row["miss"] / row["tot"], 2) if row["tot"] > 0 else 0.0
    td = deny_stats["total_denies"]
    deny_stats["shell_bypass_pct"] = round(100.0 * deny_stats["bypassed_via_shell_read"] / td, 2) if td > 0 else 0.0
    deny_stats["bridge_follow_pct"] = round(100.0 * deny_stats["followed_bridge"] / td, 2) if td > 0 else 0.0

    # Session assignment may precede the query window. Use the first explicit
    # assignment, not outcomes (duration, step count, cost) as strata.
    assignments = {}
    zero_step_events = []
    if gf_sig:
        for gev in analytics._read_guard_funnel_files(telemetry_dir)[0]:
            if gev.get("synthetic"):
                continue
            ev_nm = str(gev.get("event") or gev.get("event_type") or "")
            arm = str(gev.get("wave10_arm") or "").strip()
            if not arm and not ev_nm.startswith("zero_step_read_"):
                continue
            gts = _parse_iso_epoch(gev.get("ts_utc") or gev.get("ts"))
            if gts is not None and gts >= eff_until:
                continue
            if arm in ("treatment", "control_holdout"):
                assigned = ev_nm == "session_arm_assigned"
                attrs = gev.get("pre_dispatch_strata")
                if not isinstance(attrs, dict):
                    attrs = gev if assigned else {}
                rank = (not assigned, gts if gts is not None else float("inf"), str(gev.get("event_id") or ""))
                for sk in (gev.get("agy_session_id"), gev.get("session_hash")):
                    if isinstance(sk, str) and sk.strip():
                        sid = sk.strip()
                        if sid not in assignments or rank < assignments[sid][0]:
                            assignments[sid] = (rank, arm, attrs)
            if ev_nm.startswith("zero_step_read_") and (gts is None or gts >= eff_since):
                zero_step_events.append(gev)
    holdout_ab = _holdout_summary(sess_metrics, assignments)
    zero_step_audit = _zero_step_read_audit(zero_step_events)

    adaptive_handoff = recommend_adaptive_handoff_cap(ev_ctx)
    avg_o = round(tot_o / max(1, tot_steps), 1)
    o_share = round(100.0 * o_usd / total_usd, 2) if total_usd > 0 else 0.0
    output_audit = {
        "avg_o_per_step": avg_o,
        "high_o_steps_gt_1500": high_o_steps,
        "high_o_share_pct": round(100.0 * high_o_steps / max(1, tot_steps), 2),
        "o_share_pct": o_share,
        "output_bloat_warn": bool(avg_o > 1200.0 or o_share > 30.0),
    }

    out_w10 = {
        "schema_version": "1.2",
        "window_steps": tot_steps,
        "sessions_count": len(sessions_seen),
        "total_cost_usd": round(total_usd, 4),
        "cost_per_step_usd": round(total_usd / max(1, tot_steps), 5),
        "cost_per_session_usd": round(total_usd / max(1, len(sessions_seen)), 4),
        "miss_recompute_waste_usd": round(miss_u_usd, 4),
        "effective_utilization_pct": eff_util,
        "cost_breakdown": {
            "u_tokens": tot_u,
            "c_tokens": tot_c,
            "o_tokens": tot_o,
            "u_usd": round(u_usd, 4),
            "c_usd": round(c_usd, 4),
            "o_usd": round(o_usd, 4),
            "u_share_pct": round(100.0 * u_usd / total_usd, 2) if total_usd > 0 else 0.0,
            "c_share_pct": round(100.0 * c_usd / total_usd, 2) if total_usd > 0 else 0.0,
            "o_share_pct": o_share,
        },
        "by_model": by_model,
        "miss_by_gap_fine": fg,
        "evict_by_ctx_50k": ev_ctx,
        "thinking_switch_miss": sw,
        "deny_followup_audit": deny_stats,
        "zero_step_read_audit": zero_step_audit,
        "holdout_ab": holdout_ab,
        "adaptive_handoff_recommendation": adaptive_handoff,
        "output_discipline_audit": output_audit,
    }
    with _CACHE_LOCK:
        if len(_MEM_W10_CPT_CACHE) >= 8:
            _MEM_W10_CPT_CACHE.clear()
        _MEM_W10_CPT_CACHE[ck] = copy.deepcopy(out_w10)
    return out_w10


def _summarize_multi_host_savings(
    telemetry_dir: Optional[Path],
    *,
    since_ts: Optional[float] = None,
    until_ts: Optional[float] = None,
    include_synthetic: bool = False,
) -> Dict[str, Any]:
    """Aggregate zero-step tool compactions and Sidecar digest hits from non-AGY hosts (opencode, pi, omp)."""
    by_host: Dict[str, Dict[str, int]] = {}
    tot_ev = tot_raw = tot_comp = 0
    if telemetry_dir is not None and (gfp := telemetry_dir / "guard_funnel.jsonl").is_file():
        with contextlib.suppress(OSError):
            with gfp.open("r", encoding="utf-8", errors="ignore") as gfh:
                for line in gfh:
                    if not ("_tool_compacted" in line or "_sidecar_digest_hit" in line):
                        continue
                    with contextlib.suppress(ValueError, json.JSONDecodeError):
                        ev = json.loads(line)
                        if not isinstance(ev, dict) or ((not include_synthetic) and ev.get("synthetic")):
                            continue
                        gts = _parse_iso_epoch(ev.get("ts_utc") or ev.get("ts"))
                        if gts is not None:
                            if since_ts is not None and gts < since_ts:
                                continue
                            if until_ts is not None and gts >= until_ts:
                                continue
                        nm = str(ev.get("event") or ev.get("event_type") or "")
                        if not (nm.endswith("_tool_compacted") or nm.endswith("_sidecar_digest_hit")):
                            continue
                        host = str(ev.get("platform") or nm.split("_", 1)[0] or "other").strip().lower()
                        raw_b = max(0, int(ev.get("raw_bytes") or 0))
                        cmp_b = max(0, int(ev.get("compacted_bytes") or 0))
                        row = by_host.setdefault(host, {"compactions": 0, "sidecar_hits": 0, "raw_bytes": 0, "compacted_bytes": 0, "saved_bytes": 0})
                        if nm.endswith("_sidecar_digest_hit"):
                            row["sidecar_hits"] += 1
                        else:
                            row["compactions"] += 1
                        row["raw_bytes"] += raw_b
                        row["compacted_bytes"] += cmp_b
                        row["saved_bytes"] += max(0, raw_b - cmp_b)
                        tot_ev += 1
                        tot_raw += raw_b
                        tot_comp += cmp_b
    saved_b = max(0, tot_raw - tot_comp)
    return {
        "total_events": tot_ev,
        "raw_bytes": tot_raw,
        "compacted_bytes": tot_comp,
        "saved_bytes": saved_b,
        "saved_tokens_est": saved_b // 4,
        "by_host": by_host,
    }


def _fmt_pct_or_na(val: Any) -> str:
    return f"{float(val):.2f}%" if val is not None else "N/A"


def _wave15a_rows(events, aliases=None):
    """Resolve explicit IDs before matching hash-only rows; never join by workspace alone."""
    if not isinstance(events, (list, tuple)):
        events = list(events)
    sessions = dict(aliases or {})
    for ev in events:
        sid = str(ev.get("agy_session_id") or "")
        if sid:
            for alias in _sess_aliases(sid) | {str(ev.get("session_hash") or "")}:
                if alias and sessions.setdefault(alias, sid) != sid:
                    sessions[alias] = ""  # ambiguous alias, never use it as a join key
    seen = set()
    for ev in events:
        if ev.get("synthetic"):
            continue
        name = str(ev.get("event") or ev.get("event_type") or "").lower()
        if ev.get("event_id"):
            key = (name, str(ev["event_id"]))
            if key in seen:
                continue
            seen.add(key)
        sid = str(ev.get("agy_session_id") or ev.get("session_hash") or ev.get("root_session_hash") or "")
        epoch = ev.get("ts_epoch")
        if type(epoch) not in (int, float) or not math.isfinite(epoch):
            epoch = analytics._ev_ep(ev)
        yield {
            **ev, "event": name, "_sid": sessions.get(sid, sid), "_ts": epoch,
            # CLI artifact_content_sha256 is the digest, not the source.
            "_sha": str(ev.get("file_sha256") or ev.get("artifact_content_sha256") or ev.get("file_sha") or ""),
        }


def _wide_reread(ev):
    if ev.get("planned") is True or ev.get("planned_reread") is True or ev.get("intent") in ("edit", "write"):
        return False
    if ev["event"] not in ("read_observed", "zero_step_read_reread", "worker_cli_canary_reread"):
        return False
    if ev.get("is_wide") is False or ev.get("status", "ok") not in ("ok", "done", "success", "complete"):
        return False
    if ev["event"] == "read_observed" and _safe_int(ev.get("raw_bytes")) <= 0:
        return False
    if ev.get("is_wide") is True:
        return True
    span = _read_span(ev.get("read_range"))
    if isinstance(span, tuple):
        return span[1] - span[0] > 150 or (span[0] == 1 and span[1] - 1 == _safe_int(ev.get("total_lines")))
    return span == "full" or (not span and ev["event"] != "read_observed")


def wave15a_canary_gate(events):
    """Windowed guard telemetry. One Bernoulli trial per *served task*, not per retry or file."""
    rows = list(_wave15a_rows(events))
    tasks, versions, edits = set(), defaultdict(list), {}
    estimates, reviews = {}, {}
    violations = truncations = unlinked = 0
    for ev in rows:
        name, tid = ev["event"], str(ev.get("task_id") or "")
        violations += int(name == "scope_violation" or ev.get("scope_violation") is True)
        truncations += int(name == "false_truncation" or ev.get("false_truncation") is True)
        if name == "worker_cli_canary_evaluation" and tid:
            a, b = ev.get("edit_accepted_before"), ev.get("edit_accepted_after")
            if isinstance(a, bool) and isinstance(b, bool):
                edits[tid] = int(b) - int(a)
            x, y = ev.get("read_input_tokens_before"), ev.get("read_input_tokens_after")
            if type(x) is int and type(y) is int and min(x, y) >= 0:
                reviews[tid] = (x, y)
        if name != "worker_cli_canary_served" or ev.get("consumed_by_agy") is False:
            continue
        if ev.get("status", "ok") not in ("ok", "success", "served", "done"):
            continue
        if not (tid and ev["_sid"] and ev["_sha"] and ev.get("permission_scope") and ev["_ts"] is not None):
            unlinked += 1
            continue
        tasks.add(tid)
        versions[ev["_sid"], ev["_sha"]].append(ev)
        x, y = _safe_int(ev.get("raw_input_tokens_est")), _safe_int(ev.get("condensed_result_tokens_est"))
        if x > 0 and y > 0:
            # Collapse identical CLI replays, not multiple files within one task.
            key = (tid, ev["_sha"], str(ev.get("file_hash")), _read_span(ev.get("read_range")))
            estimates[key] = (x, y)

    # Since Wave 15.0 native read_observed is the primary source; requiring an
    # overlay-specific event here would guarantee a spurious zero reread rate.
    rereads, affected = set(), set()
    for ev in rows:
        if not _wide_reread(ev) or ev["_ts"] is None:
            continue
        candidates = [e for e in versions.get((ev["_sid"], ev["_sha"]), ())
                      if e["_ts"] <= ev["_ts"] and not any(
                          ev.get(k) and e.get(k) and ev[k] != e[k]
                          for k in ("task_id", "trace_id", "file_hash", "permission_scope"))]
        if not candidates:
            continue
        chosen = max(candidates, key=lambda row: (row["_ts"], row["task_id"]))
        tid = chosen["task_id"]
        rereads.add((tid, ev.get("event_id") or (ev["_ts"], ev["_sha"], _read_span(ev.get("read_range")))))
        affected.add(tid)

    n, k = len(tasks), len(affected)
    upper = None
    if n:
        p, z = k / n, 1.959963984540054
        upper = 100 * (p + z*z/(2*n) + z*math.sqrt((p*(1-p) + z*z/(4*n))/n)) / (1 + z*z/n)
    if violations or truncations or (n >= 100 and (len(rereads) > 12 or upper >= 20.0)):
        status = "ROLLBACK_REQUIRED"
    else:
        status = "PASS" if n >= 100 and not unlinked else "COLLECTING"

    # Report paired observed totals where available. A digest-size proxy does
    # not include rereads, is not a causal saving and never enters S_in.
    pairs = {t: reviews[t] for t in tasks & reviews.keys()}
    source = "paired_evaluation" if pairs else "initial_delivery_estimate_only"
    if not pairs:
        for (t, *_), (x, y) in estimates.items():
            a, b = pairs.get(t, (0, 0))
            pairs[t] = (x + a, y + b)
    delta = [edits[t] for t in tasks & edits.keys()]
    return {
        "status": status, "independent_exploration_tasks": n, "unlinked_deliveries": unlinked,
        "unplanned_same_version_wide_rereads": len(rereads), "tasks_with_wide_rereads": k,
        "reread_rate_pct": round(100*k/n, 4) if n else None,
        "wilson_95_upper_pct": round(upper, 6) if n else None,
        "false_truncations": truncations, "scope_violations": violations,
        "read_input_source": source if pairs else None, "read_input_pairs": len(pairs),
        "avg_read_input_per_task_before": sum(x for x, _ in pairs.values()) / len(pairs) if pairs else None,
        "avg_read_input_per_task_after": sum(y for _, y in pairs.values()) / len(pairs) if pairs else None,
        "edit_acceptance_delta_pp": 100 * sum(delta) / len(delta) if delta else None,
        "edit_acceptance_pairs": len(delta),
    }


_MZ_ORDER = ("expired_redo", "completed_unconsumed", "queue_wait", "generation_incomplete", "human_idle")


def _mid_stage(ev):
    name, status = ev["event"], str(ev.get("status") or "").lower()
    if name in ("digest_expired", "digest_redo", "expired_redo", "zero_step_read_reread") or status in ("expired", "redo"):
        return "expired_redo" if ev["_sha"] or ev.get("file_hash") or ev.get("digest_key") else None
    if name in ("consume", "bridge_result_consumed", "swarm_digest_inlined", "worker_cli_canary_served"):
        return "consumed" if ev.get("consumed_by_agy") is not False else None
    if status in ("failed", "error", "timeout", "timed_out", "cancelled") or name == "worker_cli_canary_failed":
        return "failed"
    if status in ("queued", "queue_wait", "waiting_slot", "waiting_for_slot") or name in (
            "bridge_queued", "worker_cli_canary_queued", "sidecar_queued", "queue_wait"):
        return "queue_wait"
    if status in ("running", "in_progress", "generating", "start") or name in (
            "bridge_started", "worker_cli_canary_started", "sidecar_started", "generation_incomplete"):
        return "generation_incomplete"
    if ev.get("consumed_by_agy") is True:
        return "consumed"
    if name in ("collect", "bridge_collected", "worker_cli_canary_completed", "sidecar_completed",
                "completed_unconsumed", "bridge_completed", "submit", "relay", "swarm_sidecar") or (
            name == "bridge_run" and status in ("ok", "done", "complete")):
        return "completed_unconsumed"
    return None


def _mid_span_hit(merged, lower, end):
    """Nonempty [start, stop) overlaps (lower, end]; lower=end asks if active at end."""
    if not merged:
        return False
    starts, stops = merged
    i = bisect.bisect_right(starts, end) - 1
    return i >= 0 and stops[i] > lower


def _mid_point_hit(times, prev, end):
    """Points have no duration: keep exactly prev < t <= end."""
    return bool(times) and bisect.bisect_right(times, prev) < bisect.bisect_right(times, end)


def _mid_zero_buckets(windows, events, *, aliases=None, snapshot=None):
    """Attribute each (previous step, current step] exactly once, never across sessions."""
    counts = {name: {"steps": 0, "tokens": 0} for name in _MZ_ORDER}
    incomplete = counts["generation_incomplete"]
    incomplete.update(unresolved_steps=0, unresolved_tokens=0)
    total_s, total_t = len(windows), sum(w[3] for w in windows)
    if snapshot and (snapshot.get("mid_zero_steps", total_s) != total_s
                     or snapshot.get("mid_zero_input_tokens", total_t) != total_t):
        # An aggregate JSON snapshot may describe a different window. Do not
        # prorate or invent matching per-step evidence.
        windows = []
        total_s = _safe_int(snapshot.get("mid_zero_steps"))
        total_t = _safe_int(snapshot.get("mid_zero_input_tokens"))
        incomplete.update(steps=total_s, tokens=total_t, unresolved_steps=total_s, unresolved_tokens=total_t)

    spans, points, timelines = defaultdict(list), defaultdict(list), defaultdict(list)
    served_at = {}
    for ev in sorted(_wave15a_rows(events, aliases), key=lambda e: e["_ts"] or 0):
        sid, ep = ev["_sid"], ev["_ts"]
        if not sid or ep is None:
            continue
        if ev["event"] in ("worker_cli_canary_served", "worker_cli_canary_queued"):
            # A new demand for the same served scope/version/range is a redo.
            # Retrying a still-pending request or changing a range is not.
            identity = (sid, str(ev.get("permission_scope")), str(ev.get("file_hash")),
                        ev["_sha"], _read_span(ev.get("read_range")))
            if ev["_sha"] and ev.get("permission_scope") and ev.get("file_hash"):
                if ev["event"] == "worker_cli_canary_served":
                    served_at[identity] = ep
                elif served_at.get(identity, math.inf) < ep:
                    points[sid, "expired_redo"].append(ep)
                    del served_at[identity]
        stage = _mid_stage(ev)
        wait = _safe_int(ev.get("queue_wait_ms"))
        if wait > 0 and not (stage == "consumed" and wait < 5000):
            # A terminal receipt is stamped after generation, not at slot entry.
            latency = ev.get("latency_s")
            slot = ep
            if stage in ("consumed", "completed_unconsumed", "failed"):
                if type(latency) in (int, float) and math.isfinite(latency) and latency > 0:
                    slot -= latency
            queued = slot - wait / 1000
            if queued < slot:
                spans[sid, "queue_wait", False].append((queued, slot))
        if not stage:
            continue
        tid = ev.get("task_id") or ev.get("trace_id")
        consumed_at = _parse_iso_epoch(ev.get("consumed_ts_utc"))
        if stage == "consumed":
            points[sid, stage].append(max(ep, consumed_at) if consumed_at is not None else ep)
        if stage == "expired_redo":
            points[sid, stage].append(ep)
        elif tid:
            timeline = timelines[sid, str(tid), str(ev.get("attempt_id") or "")]
            if stage == "consumed" and consumed_at is not None and consumed_at > ep:
                timeline.extend([(ep, "completed_unconsumed"), (consumed_at, "consumed")])
            else:
                timeline.append((ep, stage))
        elif stage != "consumed":
            # A taskless event can only explain its own gap.
            points[sid, stage].append(ep)

    # Legacy starts can lack the completion's attempt ID. Fill only an
    # unambiguous missing ID; never collapse concurrent attempts or retries.
    attempts = defaultdict(set)
    for sid, tid, attempt in timelines:
        if attempt:
            attempts[sid, tid].add(attempt)
    for (sid, tid), ids in attempts.items():
        if len(ids) == 1:
            timelines[sid, tid, next(iter(ids))].extend(timelines.pop((sid, tid, ""), []))

    order = ("queue_wait", "generation_incomplete", "failed", "completed_unconsumed", "consumed")
    for (sid, _, _), rows in timelines.items():
        rows.sort(key=lambda row: (row[0], order.index(row[1])))
        for i, (start, stage) in enumerate(rows):
            if stage == "consumed":
                continue
            if stage == "failed":
                points[sid, "failed"].append(start)
                continue
            # Completion counts only while still unconsumed. A failure ends
            # the preceding generation; a later retry starts a new interval.
            # Bound orphaned evidence to the sidecar queue TTL (1800s);
            # a lost completion must not color every later step as waiting.
            orphaned = i + 1 == len(rows)
            stop = start + 1800 if orphaned else rows[i + 1][0]
            if stop > start:
                spans[sid, stage, orphaned].append((start, stop))

    evidence = {k: _merge_intervals(v) for k, v in spans.items()}
    for times in points.values():
        times.sort()
    for sid, prev, end, tokens in windows:
        hit = None
        if prev is not None and end is not None and end > prev:
            # A closed interval ending >=300s ago cannot explain this cache
            # miss. Failures and redos are direct evidence, not slot overhead.
            tail = max(prev, end - 300)
            for stage in ("expired_redo", "completed_unconsumed", "failed", "queue_wait", "generation_incomplete"):
                transient = stage in ("queue_wait", "generation_incomplete")
                if (_mid_point_hit(points.get((sid, stage)), tail if transient else prev, end)
                        or _mid_span_hit(evidence.get((sid, stage, False)), tail if transient else end, end)
                        or _mid_span_hit(evidence.get((sid, stage, True)), end, end)):
                    hit = "generation_incomplete" if stage == "failed" else stage
                    break
            if not hit and end - prev >= 300 and not _mid_point_hit(points.get((sid, "consumed")), tail, end):
                hit = "human_idle"
        if not hit:
            # Short silent gaps have no cause in the five-state contract.
            # Reconcile them as explicitly unverified, never as human idle.
            incomplete["unresolved_steps"] += 1
            incomplete["unresolved_tokens"] += tokens
        group = counts[hit or "generation_incomplete"]
        group["steps"] += 1
        group["tokens"] += tokens
    for group in counts.values():
        group["share_of_mid_zero_pct"] = round(100 * group["tokens"] / total_t, 4) if total_t else 0.0
        group["share_of_mid_zero_steps_pct"] = round(100 * group["steps"] / total_s, 4) if total_s else 0.0
    return counts


def build_usage_report(
    bridge_root: Path, *, days: int = 14, today_only: bool = False, since_iso: Optional[str] = None, until_iso: Optional[str] = None,
    hours: Optional[float] = None, include_synthetic: bool = False, model_filter: Optional[str] = None, channel_filter: Optional[str] = None,
    task_type_filter: Optional[str] = None, include_uncollected: bool = False, usage_json_path: Optional[Path] = None,
    brain_dir: Optional[Path] = None, agy_source: str = "all",
) -> Dict[str, Any]:
    """Build consolidated bridge invocation, token consumption, AGY savings, and auto-trigger report."""
    t_dir, today_str = analytics.resolve_telemetry_dir(bridge_root), analytics._local_today_str()
    since_ts, until_ts = _parse_iso_epoch(since_iso), _parse_iso_epoch(until_iso)
    hrs = None
    if hours is not None:
        if (hrs := float(hours)) <= 0.0:
            raise ValueError("hours must be > 0")
        if since_ts is None:
            since_ts = (until_ts if until_ts is not None else datetime.now(timezone.utc).timestamp()) - hrs * 3600.0
    since_date = datetime.fromtimestamp(since_ts).astimezone().strftime("%Y-%m-%d") if since_ts is not None else (today_str if today_only else ((datetime.now().astimezone() - timedelta(days=max(1, int(days)) - 1)).strftime("%Y-%m-%d") if days > 0 else None))
    until_date = datetime.fromtimestamp(until_ts).astimezone().strftime("%Y-%m-%d") if until_ts is not None else today_str
    off = analytics._summarize_offload_shared(
        t_dir / "offload_events.jsonl", days=days, today_only=today_only, today_str=today_str, since_date=since_date,
        since_ts=since_ts, until_ts=until_ts, include_synthetic=include_synthetic, include_uncollected=include_uncollected,
        model_filter=model_filter, channel_filter=channel_filter, task_type_filter=task_type_filter, with_scenarios=True, usage_mode=True,
    )
    auto_trig = analytics.summarize_guard_funnel_auto_triggers(t_dir, today_only=today_only, today_str=today_str, since_date=since_date, include_synthetic=include_synthetic, since_ts=since_ts, until_ts=until_ts)
    by_day_map = {k: dict(v) for k, v in off["base_day"].items()}
    for d, cnt in auto_trig["triggers_by_day"].items():
        by_day_map.setdefault(d, {"date": d, "tasks": 0, "bridge_input_tokens_est": 0, "bridge_output_tokens_est": 0, "bridge_total_tokens_est": 0, "direct_tokens_saved_est": 0, "avg_input_per_task": 0.0, "compression_ratio": 0.0, "api_equiv_cost_usd": 0.0, "triggers": 0, "followed": 0})["triggers"] += cnt
    for d, cnt in auto_trig["followed_by_day"].items():
        if d in by_day_map:
            by_day_map[d]["followed"] += cnt
    for row in by_day_map.values():
        nt, bin_t, bout_t = row["tasks"], row["bridge_input_tokens_est"], row["bridge_output_tokens_est"]
        row["avg_input_per_task"], row["compression_ratio"], row["api_equiv_cost_usd"] = (round(bin_t / nt, 1) if nt > 0 else 0.0), (round(bin_t / max(1, bout_t), 2) if bout_t > 0 else 0.0), round(float(row["api_equiv_cost_usd"]), 4)
    grps, pc, sav = off["groups"], dict(off["pools_and_compression"]), off["agy_savings"]
    pc["by_pool"] = _ug(pc["by_pool"])
    elapsed_today_h = max(1e-6, (time.time() - _local_midnight_epoch(0)) / 3600.0)
    win_h = hrs if hrs is not None else (max(1e-6, ((until_ts if until_ts is not None else datetime.now(timezone.utc).timestamp()) - since_ts) / 3600.0) if since_ts is not None else (elapsed_today_h if today_only else (max(0, int(days) - 1) * 24.0 + elapsed_today_h if days > 0 else float(max(1, len(by_day_map))) * 24.0)))
    gcfg = analytics._read_json_cached(Path("~/.config/agy-gemini-bridge/guard.json").expanduser()) or {}
    accts = max(len(gcfg.get("gemini_account_urls") or ()), len(gcfg.get("gemini_account_indices") or ()), len(pc.get("by_account") or ()), 1)
    web_t, loc_t = int(pc.get("web_gemini_tasks") or 0), int(pc.get("local_llm_tasks") or 0)
    web_cap, loc_cap, sw_a = 100.0 * accts * win_h, 600.0 * win_h, auto_trig.get("swarm_adoption") or {}
    total_slots = max(1, int(gcfg.get("max_parallel_tabs") or 4)) * accts
    heavy_slots = max(1, min(total_slots, int(gcfg.get("max_heavy_tabs") or 2) * accts))
    fast_slots = max(0, total_slots - heavy_slots)
    win_s = max(1e-6, win_h * 3600.0)
    web_lat_s = float(pc.get("web_gemini_latency_s") or 0.0)
    heavy_t, heavy_lat_s = int(pc.get("web_heavy_tasks") or 0), float(pc.get("web_heavy_latency_s") or 0.0)
    fast_t, fast_lat_s = int(pc.get("web_fast_tasks") or 0), float(pc.get("web_fast_latency_s") or 0.0)
    loc_lat_s = float(pc.get("local_llm_latency_s") or 0.0)
    web_slot_pct = round(100.0 * web_t / max(1e-6, web_cap), 3)
    loc_slot_pct = round(100.0 * loc_t / max(1e-6, loc_cap), 3)
    utilization = {
        "window_hours": round(win_h, 3), "window_seconds": round(win_s, 3), "accounts": accts,
        "web_total_slots": total_slots, "web_heavy_slots": heavy_slots, "web_fast_slots": fast_slots,
        "web_gemini_tasks": web_t, "web_pool_capacity_tasks": round(web_cap, 1), "web_pool_utilization_pct": web_slot_pct,
        "slot_load_pct": web_slot_pct,
        "web_gemini_latency_s": round(web_lat_s, 3),
        "web_wall_clock_occupancy_1tab_pct": round(100.0 * web_lat_s / win_s, 3),
        "web_wall_clock_occupancy_total_tabs_pct": round(100.0 * web_lat_s / (win_s * total_slots), 3),
        "web_heavy_tasks": heavy_t, "web_heavy_latency_s": round(heavy_lat_s, 3),
        "web_heavy_occupancy_pct": round(100.0 * heavy_lat_s / (win_s * heavy_slots), 3),
        "web_fast_tasks": fast_t, "web_fast_latency_s": round(fast_lat_s, 3),
        "web_fast_occupancy_pct": round(100.0 * fast_lat_s / (win_s * fast_slots), 3) if fast_slots > 0 else 0.0,
        "local4b_tasks": loc_t, "local4b_capacity_tasks": round(loc_cap, 1), "local4b_utilization_pct": loc_slot_pct,
        "local4b_slot_load_pct": loc_slot_pct,
        "local4b_latency_s": round(loc_lat_s, 3),
        "local4b_wall_clock_occupancy_pct": round(100.0 * loc_lat_s / win_s, 3),
        "bridge_error_rate_pct": float(auto_trig.get("bridge_error_rate_pct") or 0.0),
        "bridge_runs_completed": int(auto_trig.get("bridge_runs_completed") or 0), "bridge_runs_errored": int(auto_trig.get("bridge_runs_errored") or 0),
        "m1_readonly_redirected": int(sw_a.get("readonly_role_redirected") or 0), "m1_failopen_retry": int(sw_a.get("m1_failopen_retry") or 0),
        "m2_digest_inlined": int(sw_a.get("swarm_digest_inlined") or 0), "m2_digest_inlined_tier0_map": int(sw_a.get("swarm_digest_inlined_tier0_map") or 0),
        "m2_digest_inlined_cached": int(sw_a.get("swarm_digest_inlined_cached") or 0), "m2_digest_predispatched": int(sw_a.get("swarm_digest_predispatched") or 0),
        "m3_subagent_denied": int(sw_a.get("subagent_denied_to_bridge") or 0), "swarm_s1_injected": int(sw_a.get("swarm_s1_injected") or 0),
        "b8_stale_reset": int(sw_a.get("b8_stale_reset") or 0), "worker_cli_offloads": int((grps["by_caller_kind"].get("swarm_worker") or {}).get("tasks") or 0),
        "direct_web_saved_tokens": int(sav.get("direct_web_saved_tokens") or 0), "digest_reuse_saved_tokens": int(sav.get("digest_reuse_saved_tokens") or 0),
    }
    snap, tx_ext = _load_official_agy_snapshot_with_tx(
        usage_json_path,
        direct_saved=int(sav["direct_tokens_saved_est"]),
        since_ts=since_ts,
        until_ts=until_ts,
        hours=hrs,
        today_only=bool(today_only),
        days=int(days),
        brain_dir=brain_dir,
        agy_source=agy_source,
        include_tx=True,
    )
    candidates = off.get("realized_candidates") or []
    tr_ts = auto_trig.get("trigger_events_ts") or []
    ad_ts = auto_trig.get("adoption_events_ts") or []
    cons_refs = auto_trig.get("consumed_refs") or []
    sidecar = _build_sidecar_summary(
        bridge_root,
        t_dir,
        since_ts=since_ts,
        until_ts=until_ts,
        today_only=today_only,
        today_str=today_str,
        since_date=since_date,
        include_synthetic=include_synthetic,
        include_uncollected=include_uncollected,
        caller_kind_offload_tasks=int((grps["by_caller_kind"].get("swarm_sidecar") or {}).get("tasks") or 0),
        consumed_refs=cons_refs,
    )
    wave8_metrics = _compute_wave8_metrics(
        candidates=candidates,
        trigger_events_ts=tr_ts,
        adoption_events_ts=ad_ts,
        consumed_refs=cons_refs,
        tx_ext=tx_ext,
        snap=snap,
        sidecar=sidecar,
        utilization=utilization,
        read_refs=auto_trig.get("read_refs"),
        # A standalone guard event cannot establish a model/channel/task filter.
        allow_guard_only=not (model_filter or channel_filter or task_type_filter),
    )
    activity = (off.get("wave15a_refs") or []) + (auto_trig.get("wave15a_refs") or []) + cons_refs + (auto_trig.get("read_refs") or [])
    canary_gate = wave15a_canary_gate(activity)
    buckets = _mid_zero_buckets((tx_ext or {}).get("mid_zero_windows", []), activity,
                                aliases=(tx_ext or {}).get("session_canonical"), snapshot=snap)
    wave8_metrics["diagnostics"]["mid_zero_buckets"] = buckets
    ledger = {k: v for segment in ("input_saved", "cache_retention")
              for k, v in wave8_metrics[segment].items() if k.startswith(("s_in_", "delta_c_", "clawback_"))}
    w10_brains = [d for _, d in resolve_agy_brain_dirs(brain_dir=brain_dir, agy_source=agy_source)]
    wave10_cpt = compute_wave10_cpt_diagnostics(w10_brains, since_ts=since_ts, until_ts=until_ts, telemetry_dir=t_dir) if (since_ts is not None or brain_dir is not None) else None
    multi_host_savings = _summarize_multi_host_savings(t_dir, since_ts=since_ts, until_ts=until_ts, include_synthetic=bool(include_synthetic))
    _strip_trig = ("triggers_by_day", "followed_by_day", "trigger_events_ts", "adoption_events_ts", "consumed_refs", "read_refs", "wave15a_refs")
    audit = _zero_step_read_audit(auto_trig.get("read_refs") or [])
    audit.update(ledger)
    if wave10_cpt is not None:
        wave10_cpt["zero_step_read_audit"] = audit.copy()
    return {
        "status": "OK", "command": "usage", "telemetry_dir": str(t_dir),
        "window": {"days": 1 if today_only else int(days), "hours": hrs, "today_only": bool(today_only), "since_date": since_date, "until_date": until_date, "since_iso": since_iso, "until_iso": until_iso, "include_synthetic": bool(include_synthetic), "synthetic_events_excluded": off["synth_excl"]},
        "invocations": off["invocations"], "bridge_tokens": off["bridge_tokens"], "pools_and_compression": pc,
        "agy_savings": sav, "official_agy_snapshot": snap,
        "latency": off["latency"], "auto_triggers": {k: v for k, v in auto_trig.items() if k not in _strip_trig},
        "utilization": utilization,
        "sidecar": sidecar,
        "wave8_metrics": wave8_metrics,
        "mid_zero_buckets": buckets, "wave15a_canary_gate": canary_gate,
        "realized_savings": ledger, "zero_step_read_audit": audit,
        "wave10_cpt": wave10_cpt,
        "multi_host_savings": multi_host_savings,
        "by_scenario": _ug(grps["by_scenario"]), "by_channel": _ug(grps["by_channel"]), "by_model": _ug(grps["by_web_model"]),
        "by_task_type": _ug(grps["by_task_type"]), "by_caller_kind": _ug(grps["by_caller_kind"]),
        "by_day": [by_day_map[k] for k in sorted(by_day_map)],
    }


def render_usage_terminal(report: Dict[str, Any], *, show_cost: bool = False) -> str:
    """Render a concise, zero-emoji pure-Tokens terminal usage report."""
    win, inv, bt, sav, lat, trig = (report[k] for k in ("window", "invocations", "bridge_tokens", "agy_savings", "latency", "auto_triggers"))
    scope = f"last {float(win['hours']):g}h ({win.get('since_date')}..{win.get('until_date')})" if win.get("hours") is not None else (f"{win.get('since_iso') or '*'} .. {win.get('until_iso') or 'now'}" if (win.get("since_iso") or win.get("until_iso")) else (f"today ({win['until_date']})" if win["today_only"] else (f"last {win['days']}d ({win['since_date']}..{win['until_date']})" if win["days"] > 0 else "all-time")))
    syn_lbl = "including synthetic" if win["include_synthetic"] else f"real only ({win['synthetic_events_excluded']} synthetic excluded)"
    _ft = _fmt_tokens
    reuse_tok, web_dir = int(sav.get("digest_reuse_saved_tokens") or 0), int(sav.get("direct_web_saved_tokens") if sav.get("direct_web_saved_tokens") is not None else sav["direct_tokens_saved_est"])
    reuse_sfx = f" | web-direct {_ft(web_dir)}, digest-reuse {_ft(reuse_tok)}" if reuse_tok > 0 else ""
    w8 = report.get("wave8_metrics") if isinstance(report.get("wave8_metrics"), dict) else {}
    w8_in = w8.get("input_saved") if isinstance(w8.get("input_saved"), dict) else {}
    w8_cr = w8.get("cache_retention") if isinstance(w8.get("cache_retention"), dict) else {}
    w8_oa = w8.get("offload_adoption") if isinstance(w8.get("offload_adoption"), dict) else {}
    w8_dg = w8.get("diagnostics") if isinstance(w8.get("diagnostics"), dict) else {}
    u_tok_str = _ft(w8_in.get("u_actual_tokens")) if w8_in.get("u_actual_tokens") is not None else "N/A"
    c_tok_str = _ft(w8_cr.get("c_actual_tokens")) if w8_cr.get("c_actual_tokens") is not None else "N/A"
    oa_ad = int(w8_oa.get("adopted_episodes") or 0)
    oa_tot = oa_ad + int(w8_oa.get("bypassed_episodes_total") or 0)
    sc_warn_sfx = " [WARN <15%]" if w8_dg.get("sidecar_hit_rate_warn") else ""
    lines = [
        f"AGY <-> Gemini Bridge Usage ({scope} | {syn_lbl})", "=" * 74,
        f"Realized Savings: eta_in={_fmt_pct_or_na(w8_in.get('eta_in_pct'))} (S_in={_fmt_signed_tokens(w8_in.get('s_in_realized_tokens', 0))}, U={u_tok_str}) | eta_cache={_fmt_pct_or_na(w8_cr.get('eta_cache_pct'))} (dC={_fmt_signed_tokens(w8_cr.get('delta_c_realized_tokens', 0))}, C={c_tok_str})",
        f"Bridge Adoption : U_bridge={_fmt_pct_or_na(w8_oa.get('u_bridge_pct'))} ({oa_ad}/{oa_tot}; guard_bypass={int(w8_oa.get('guard_bypassed_episodes') or 0)}, silent_heavy={int(w8_oa.get('silent_heavy_bypass_episodes') or 0)})",
        f"Diagnostics     : mid_zero/U={_fmt_pct_or_na(w8_dg.get('mid_zero_share_of_uncached_pct'))} | eta_in_ex_ttl={_fmt_pct_or_na(w8_dg.get('eta_in_ex_nonbridge_ttl_pct'))} | sidecar_hit={_fmt_pct_or_na(w8_dg.get('sidecar_hit_rate_pct'))} ({int(w8_dg.get('sidecar_consumed') or 0)}/{int(w8_dg.get('sidecar_total') or 0)}){sc_warn_sfx} | slot_load={_fmt_pct_or_na(w8_dg.get('slot_load_pct'))}",
        f"Read clawback   : gross={_fmt_signed_tokens(w8_in.get('s_in_gross_tokens'))} | input={_ft(w8_in.get('s_in_clawback_tokens'))} | cache={_ft(w8_cr.get('delta_c_clawback_tokens'))} | events={w8_in.get('clawback_events', 0)} (partial={w8_in.get('clawback_partial_events', 0)})",
        "1. Invocations & Latency",
        f"   Completed Tasks : {_fmt_int(inv['completed_tasks'])}  (raw events: {_fmt_int(inv['total_raw_events'])}, fast-run: {_fmt_int(inv['fast_run_count'])}, warm hits: {_fmt_int(inv['warm_pool_hits'])}, handoffs: {_fmt_int(inv['handoff_count'])})",
        f"   Latency (s)     : avg={lat['avg_s']}s  p50={lat['p50_s']}s  p95={lat['p95_s']}s  (n={lat['samples']})", "",
        "2. Bridge Token Consumption vs. AGY Offload Proxy (Pure Tokens)",
        f"   Bridge Consumed : {_ft(bt['total_tokens_est'])} ({_fmt_int(bt['total_tokens_est'])})  [in: {_ft(bt['input_tokens_est'])}, out->AGY: {_ft(bt['output_tokens_est'])}]",
        f"   Quota Split     : Web Gemini {_ft(bt['web_gemini_tokens_est'])} | Local :11435 (0 cloud) {_ft(bt['local_llm_tokens_est'])}",
        f"   Direct Offloaded: 1x {_ft(sav['direct_tokens_saved_est'])}{reuse_sfx} | large-file 1x {_ft(sav.get('large_file_direct_saved_est', 0))} (compression {sav['avg_compression_ratio']}x)",
        f"   Unclosed/Invalid: {bt.get('invalid_or_unclosed_tasks', 0)} tasks  [in: {_ft(bt.get('invalid_or_unclosed_input_est', 0))}, out: {_ft(bt.get('invalid_or_unclosed_output_est', 0))}] | mismatches: {inv.get('telemetry_mismatches', 0)}",
    ]
    if (buckets := w8_dg.get("mid_zero_buckets")):
        lines.append("   Mid-zero (steps/tokens/%tokens): " + " | ".join(
            f"{k}={v['steps']}/{v['tokens']}/{v['share_of_mid_zero_pct']}%" for k, v in buckets.items()))
        pending = buckets["generation_incomplete"]
        lines.append(f"   Unresolved within generation_incomplete: {pending['unresolved_steps']} steps, {pending['unresolved_tokens']} tokens")
    if (gate := report.get("wave15a_canary_gate")):
        lines.append(f"   Worker canary: {gate['status']} | independent={gate['independent_exploration_tasks']}"
                     f" | wide rereads={gate['unplanned_same_version_wide_rereads']}"
                     f" | Wilson upper={_fmt_pct_or_na(gate['wilson_95_upper_pct'])}")
    if isinstance((snap := report.get("official_agy_snapshot")), dict):
        w_lbl = str(snap.get("window_label") or "").strip()
        if not snap.get("window_matched", True):
            ref_lbl = w_lbl if w_lbl.endswith("ref") else (f"{w_lbl} ref" if w_lbl else "ref")
            hdr = f"AGY Official (vs {ref_lbl}, mismatched window)"
        elif w_lbl:
            hdr = f"AGY Official ({w_lbl})"
        else:
            hdr = "AGY Official"
        ex = "".join([
            *(f" | {lbl}={float(snap[k]):.3f}%" for lbl, k in (("saved/fresh", "direct_saved_share_of_total_fresh_pct"), ("saved/non_mid_z(cross-pop)", "direct_saved_share_of_non_mid_zero_fresh_pct")) if snap.get(k) is not None),
            *([f" | ApiEquiv ~${float(snap.get('est_cost_usd', 0.0)):.2f} (ref only)"] if show_cost else []),
        ])
        lines.append(f"   {hdr:<16}: {_fmt_int(snap.get('steps', 0))} steps | avg_in={_ft(snap.get('avg_input_per_step'))}/step | cache_hit={float(snap.get('cache_hit_rate_pct', 0.0)):.2f}% | mid_zero={_fmt_int(snap.get('mid_zero_steps', 0))} ({float(snap.get('mid_zero_rate_pct', 0.0)):.2f}%){ex}")
        if isinstance((bcs := snap.get("by_client_source")), dict) and (len(bcs) > 1 or "app" in bcs):
            parts = [
                f"{ck}={_fmt_int(cv.get('steps', 0))} steps ({_ft(cv.get('total_input_tokens'))} in, {float(cv.get('cache_hit_rate_pct', 0.0)):.1f}% hit)"
                for ck, cv in sorted(bcs.items())
            ]
            lines.append(f"   AGY Clients     : {' | '.join(parts)}")
    if isinstance((w10 := report.get("wave10_cpt")), dict) and int(w10.get("window_steps") or 0) > 0:
        cb = w10.get("cost_breakdown") or {}
        da = w10.get("deny_followup_audit") or {}
        sw = (w10.get("thinking_switch_miss") or {}).get("thinking_only_any") or {}
        cost_pfx = (
            f"${float(w10.get('total_cost_usd') or 0.0):.2f} ({w10.get('sessions_count', 0)} sess, ${float(w10.get('cost_per_step_usd') or 0.0):.4f}/step) | "
            if show_cost
            else f"{w10.get('sessions_count', 0)} sess, {w10.get('window_steps', 0)} steps | "
        )
        zsa = w10.get("zero_step_read_audit") or {}
        hab = w10.get("holdout_ab") or {}
        zs_sfx = f" | zs_ow={zsa.get('overwritten', 0)} reread={float(zsa.get('reread_rate_pct') or 0.0):.1f}%" if int(zsa.get("overwritten") or 0) > 0 else ""
        ab_sfx = f" | holdout_eta_step={float(hab['eta_net_per_step_pct']):+.1f}%" if hab.get("eta_net_per_step_pct") is not None else ""
        if hab.get("sample_adequate") is False:
            ab_sfx = " | holdout=insufficient_sample"
        lines.append(
            f"   Wave10 CPT      : {cost_pfx}"
            f"U={float(cb.get('u_share_pct') or 0.0):.1f}% C={float(cb.get('c_share_pct') or 0.0):.1f}% O={float(cb.get('o_share_pct') or 0.0):.1f}% | "
            f"eff_util={float(w10.get('effective_utilization_pct') or 0.0):.1f}% | "
            f"deny_shell_bypass={float(da.get('shell_bypass_pct') or 0.0):.1f}% ({da.get('bypassed_via_shell_read', 0)}/{da.get('total_denies', 0)}) | "
            f"think_sw_miss={float(sw.get('p_miss_pct') or 0.0):.1f}%{zs_sfx}{ab_sfx}"
        )
    if isinstance((mhs := report.get("multi_host_savings")), dict) and int(mhs.get("total_events") or 0) > 0:
        sb = int(mhs.get("saved_bytes") or 0)
        sb_lbl = f"{sb / (1024 * 1024):.2f} MiB" if sb >= 1024 * 1024 else f"{sb / 1024:.1f} KiB"
        hp = ", ".join(
            f"{hk}={hv['compactions']} comp+{hv['sidecar_hits']} sidecar"
            for hk, hv in sorted((mhs.get("by_host") or {}).items())
        )
        lines.append(f"   Multi-Host Saved: {sb_lbl} (~{_ft(int(mhs.get('saved_tokens_est') or 0))} tok | {mhs['total_events']} events: {hp})")
    if show_cost and (d1x := sav.get("direct_saved_1x_usd") or {}):
        lines.append(f"   API-Equiv (Ref) : Matched ~${float(sav.get('api_equiv_cost_usd') or 0.0):.4f} | 1x Ref H ~${float(d1x.get('hydrogen') or 0.0):.2f} / C ~${float(d1x.get('carbon') or 0.0):.2f} / N ~${float(d1x.get('neon') or 0.0):.2f} / O ~${float(d1x.get('opus_5_5') or 0.0):.2f} (API-equiv cost is reference weight only)")
    lines.extend(["", "3. AGY Auto-Trigger Funnel (Guard Hooks)", f"   Guard Checks    : {_fmt_int(trig['total_guard_checks'])}  | Auto-Triggers: {_fmt_int(trig['total_triggers'])} (everyday={trig['everyday_triggers']}, heavy={trig['heavy_triggers']}, read-budget={trig['read_budget_triggers']}, bg-dispatched={trig.get('background_dispatched_triggers', 0)})", f"   Auto-Offloads   : followed={trig['triggers_followed']} / {trig['distinct_triggered_episodes']} episodes ({trig['conversion_rate_pct']}%) | started={trig['episodes_started']} collected={trig['episodes_collected']} | overrides={trig['override_local_only_count']}"])
    if (pc := report.get("pools_and_compression") or {}):
        accts, presets = ", ".join(f"{k}:{v}" for k, v in sorted((pc.get("by_account") or {}).items())) or "default", ", ".join(f"{k}:{v}" for k, v in sorted((pc.get("by_preset") or {}).items())) or "none"
        lines.extend(["", "3c. Pools & Compression", f"   Pools           : Web Gemini {_ft(pc.get('web_gemini_tokens_est'))} | Local :11435 {_ft(pc.get('local_llm_tokens_est'))} | Cascade Hops={_fmt_int(int(pc.get('cascade_hops_total') or 0))}", f"   Compression     : Re-ingest Saved {_ft(pc.get('reingest_saved_tokens_est'))} | Accounts={accts} | Presets={presets}"])
    if (ut := report.get("utilization")):
        lines.extend([
            "", "3d. Utilization & Swarm Adoption",
            f"   Slot Load       : Web Gemini {float(ut.get('web_pool_utilization_pct') or 0.0):.3f}% ({ut.get('web_gemini_tasks', 0)}/{ut.get('web_pool_capacity_tasks', 0)} tasks, accounts={ut.get('accounts', 1)}, window={ut.get('window_hours', 0)}h) | Local :11435 {float(ut.get('local4b_utilization_pct') or 0.0):.3f}% ({ut.get('local4b_tasks', 0)}/{ut.get('local4b_capacity_tasks', 0)} tasks) | err_rate={float(ut.get('bridge_error_rate_pct') or 0.0):.2f}%",
            f"   Wall-Clock Occ. : Web 1-tab={float(ut.get('web_wall_clock_occupancy_1tab_pct') or 0.0):.3f}%, total-tabs={float(ut.get('web_wall_clock_occupancy_total_tabs_pct') or 0.0):.3f}% ({float(ut.get('web_gemini_latency_s') or 0.0):.1f}s / {int(ut.get('web_total_slots') or 1)} slots) | Local :11435={float(ut.get('local4b_wall_clock_occupancy_pct') or 0.0):.3f}% ({float(ut.get('local4b_latency_s') or 0.0):.1f}s)",
            f"   Lane Occupancy  : Heavy-Lane={float(ut.get('web_heavy_occupancy_pct') or 0.0):.3f}% ({ut.get('web_heavy_tasks', 0)} tasks, {float(ut.get('web_heavy_latency_s') or 0.0):.1f}s/{ut.get('web_heavy_slots', 0)} slots) | Fast-Lane={float(ut.get('web_fast_occupancy_pct') or 0.0):.3f}% ({ut.get('web_fast_tasks', 0)} tasks, {float(ut.get('web_fast_latency_s') or 0.0):.1f}s/{ut.get('web_fast_slots', 0)} slots)",
            f"   Swarm Adoption  : S1={ut.get('swarm_s1_injected', 0)} | M1 redir={ut.get('m1_readonly_redirected', 0)} failopen={ut.get('m1_failopen_retry', 0)} | M2 inlined={ut.get('m2_digest_inlined', 0)} (tier0={ut.get('m2_digest_inlined_tier0_map', 0)}, cached={ut.get('m2_digest_inlined_cached', 0)}) predisp={ut.get('m2_digest_predispatched', 0)} | M3 subagent_deny={ut.get('m3_subagent_denied', 0)} | B8 reset={ut.get('b8_stale_reset', 0)} | worker_cli={ut.get('worker_cli_offloads', 0)}",
            f"   Direct vs Reuse : web-direct {_ft(ut.get('direct_web_saved_tokens', 0))} | digest-reuse {_ft(ut.get('digest_reuse_saved_tokens', 0))} | m2-inlined={ut.get('m2_digest_inlined', 0)}",
        ])
        if isinstance((sc := report.get("sidecar")), dict):
            sc_state = str(sc.get("state") or ("running" if sc.get("running") else "stopped"))
            by_src = sc.get("by_source") or {}
            au_n = int(sc.get("audit_events", by_src.get("swarm_sidecar_audit", 0)) or 0)
            lg_n = int(sc.get("log_events", by_src.get("swarm_sidecar_log", 0)) or 0)
            dg_n = int(sc.get("digest_events", by_src.get("swarm_sidecar_digest", 0)) or 0)
            off_n = int(sc.get("offline_log_events") or (sc.get("state_counts") or {}).get("p1_log_offline") or 0)
            off_sfx = f" offline_log={off_n}" if off_n > 0 else ""
            src_sfx = "lifetime; " if sc.get("counts_source") == "state_counts" else ""
            prsn = str(sc.get("paused_reason") or "none")
            lines.append(f"   Swarm Sidecar   : state={sc_state} | audit={au_n} log={lg_n} digest={dg_n}{off_sfx} ({src_sfx}paused_reason={prsn})")
    if report.get("by_scenario"):
        lines.extend(["", "3b. By Scenario (Matched Pure-Tokens)", f"   {'Scenario':<30} {'Tasks':>6} {'BridgeIn':>10} {'Out->AGY':>10} {'AvgLat':>8}", *(f"   {nm:<30} {r['tasks']:>6} {_ft(r['bridge_input_tokens_est']):>10} {_ft(r['bridge_output_tokens_est']):>10} {r['avg_latency_s']:>7.2f}s" for nm, r in report["by_scenario"].items())])
    cost_hdr = f" {'ApiEquiv$':>10}" if show_cost else ""
    _row = lambda lbl, w, r, tail: f"   {lbl:<{w}} {r['tasks']:>6} {_ft(r['bridge_input_tokens_est']):>9} {_ft(r['bridge_output_tokens_est']):>8} {_ft(r['bridge_total_tokens_est']):>9} {_ft(r['direct_tokens_saved_est']):>10} {float(r.get('compression_ratio') or 0.0):>6.2f}x {tail}" + (f" ${float(r.get('api_equiv_cost_usd') or 0.0):>8.4f}" if show_cost else "")
    for sec_title, col_lbl, field in (("4. By Channel", "Channel", "by_channel"), ("5. By Model", "Model", "by_model"), ("5b. By Caller Kind", "CallerKind", "by_caller_kind")):
        if report.get(field):
            lines.extend(["", sec_title, f"   {col_lbl:<20} {'Tasks':>6} {'In':>9} {'Out':>8} {'Total':>9} {'Direct1x':>10} {'Ratio':>7} {'AvgLat':>8}{cost_hdr}", *(_row(nm, 20, r, f"{float(r.get('avg_latency_s') or 0.0):>7.2f}s") for nm, r in report[field].items())])
    if report["by_day"]:
        lines.extend(["", "6. Daily Trend (Recent)", f"   {'Date':<12} {'Tasks':>6} {'In':>9} {'Out':>8} {'Total':>9} {'Direct1x':>10} {'Ratio':>7} {'Triggers':>9} {'Followed':>9}{cost_hdr}", *(_row(r["date"], 12, r, f"{r['triggers']:>9} {r['followed']:>9}") for r in report["by_day"][-14:])])
    if show_cost:
        lines.extend(["", "Note: ApiEquiv$ is API-equivalent reference weight only (0.0 for local-llm)."])
    return "\n".join(lines) + "\n"
