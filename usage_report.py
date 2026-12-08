#!/usr/bin/env python3
"""CLI usage, token accounting, and AGY auto-trigger reporting (`bridge-usage` / `agy-bridge usage`)."""
from __future__ import annotations

import bisect
import contextlib
import hashlib
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import analytics
from _bridge_util import _atomic_write_bytes, _fmt_int, _parse_iso_epoch, classify_task_scenario as _classify_task_scenario

LOCAL_LLM_CHANNELS = frozenset({"local-llm", "local_llm"})
TRIGGER_ACTIONS = frozenset({"nudge", "would_deny", "deny"})
READ_BUDGET_REASONS = frozenset({"large_file_budget_reached", "cumulative_budget_soft", "cumulative_budget_reached"})
_SIDECAR_SOURCES = ("swarm_sidecar_audit", "swarm_sidecar_log", "swarm_sidecar_digest")
_SIDECAR_DONE_STATUSES = frozenset({"ok", "complete", "done"})
_SIDECAR_DONE_TYPES = frozenset({"collect", "submit", "relay", "sidecar", "swarm_sidecar", ""})

_TX_CACHE_VERSION = 1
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
_MEM_SETTLED_AGG_CACHE: Dict[Tuple[Any, ...], Tuple[int, int, int, int, int, int, int, Dict[str, List[int]]]] = {}
_MEM_TL_CACHE: Dict[str, Tuple[Tuple[Any, ...], List[Tuple[float, str]], List[float], str]] = {}
_MEM_PRICE_CACHE: Dict[str, Tuple[Optional[Tuple[int, int, int, int]], Dict[str, Tuple[float, float, float]]]] = {}
_MEM_SNAP_CACHE: Dict[Tuple[Any, ...], Tuple[Tuple[Any, ...], Dict[str, Any]]] = {}
_TX_DIR_GEN = 0


def _fmt_tokens(val: Any) -> str:
    n = int(val or 0)
    return f"{n / 1e6:.2f}M" if n >= 1_000_000 else (f"{n / 1e3:.1f}K" if n >= 1_000 else str(n))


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
    except (TypeError, ValueError):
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
    return Path(os.path.expanduser("~")) / ".cache" / "agy-gemini-bridge" / "official_transcript_cache.v1.json"


def _load_tx_cache(cache_path: Path, tl_hash: str) -> Tuple[Dict[str, Dict[str, Any]], bool]:
    cp_str = str(cache_path)
    sig = _path_stat_tuple(cache_path)
    if sig is None:
        _MEM_TX_DISK_CACHE.pop(cp_str, None)
        return {}, False
    mem = _MEM_TX_DISK_CACHE.get(cp_str)
    if mem is not None and mem[0] == sig:
        payload = mem[1]
        if payload.get("version") == _TX_CACHE_VERSION and payload.get("tl_hash") == tl_hash:
            return payload.get("entries") or {}, False
        return {}, False
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and raw.get("version") == _TX_CACHE_VERSION and isinstance(raw.get("entries"), dict):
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
        _MEM_TX_DISK_CACHE[str(cache_path)] = (sig, payload)


def _load_tx_pricing(cli_home: Optional[Path]) -> Dict[str, Tuple[float, float, float]]:
    pricing_path = (cli_home / "usage_pricing.json") if cli_home is not None else analytics.DEFAULT_USAGE_PRICING_PATH.expanduser()
    key = str(pricing_path)
    sig = _path_stat_tuple(pricing_path)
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
    _MEM_TL_CACHE[ck] = (state_sig, compressed, epochs, tl_hash)
    return compressed, epochs, tl_hash


def _resolve_acct(ep: Optional[float], tl: List[Tuple[float, str]], tl_ep: List[float]) -> str:
    if ep is None or not tl_ep:
        return "(unknown)"
    idx = bisect.bisect_right(tl_ep, ep) - 1
    return tl[idx][1] if idx >= 0 else "(unknown)"


def _parse_planner_line(ln: bytes, tl: List[Tuple[float, str]], tl_ep: List[float]) -> Optional[Tuple[Optional[float], str, str, int, int, int]]:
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
    return ep, acct, model, inp, cr, out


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
        events = list(old_events)
        for ln in complete.splitlines():
            parsed = _parse_planner_line(ln, tl, tl_ep)
            if parsed is None:
                continue
            ep, acct, model, inp, cr, out = parsed
            sk = (acct, model)
            first = sk not in seen
            seen.add(sk)
            zf = 0
            if cr == 0 and inp > 0:
                if first and old_pos > 0 and ep is not None and (since_ts is None or ep >= since_ts):
                    return None
                zf = 1 if first else 2
            events.append([ep, model, inp, cr, out, zf])
        return {
            "sig": list(sig_tup),
            "min_ts": c_min,
            "events": events,
            "pos": old_pos,
            "seen": seen,
            "end_off": new_end,
            "tail_chk": (old_chk + complete)[-256:],
        }
    return None


def _parse_transcript_window(
    path: str,
    size: int,
    since_ts: Optional[float],
    tl: List[Tuple[float, str]],
    tl_ep: List[float],
) -> Tuple[float, List[List[Any]], int, Set[Tuple[str, str]], int, bytes]:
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
            chunks = [fh.read().splitlines()]
        else:
            chunks.reverse()

        for lines in chunks:
            for ln in lines:
                parsed = _parse_planner_line(ln, tl, tl_ep)
                if parsed is None:
                    continue
                ep, acct, model, inp, cr, out = parsed
                sk = (acct, model)
                first = sk not in seen
                seen.add(sk)
                zf = 0
                if cr == 0 and inp > 0:
                    zf = 1 if first else 2
                    if pos > 0 and first and ep is not None and (since_ts is None or ep >= since_ts):
                        ambig.append((len(events), sk))
                events.append([ep, model, inp, cr, out, zf])

        if ambig and pos > 0:
            found = _scan_prefix_for_ambig(fh, pos, {sk for _, sk in ambig}, tl, tl_ep)
            for ev_i, sk in ambig:
                if sk in found:
                    events[ev_i][5] = 2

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
    return min_ts, events, pos, seen, end_off, tail_chk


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


def _summarize_transcript_window(
    brain_dir: Path,
    *,
    since_ts: Optional[float],
    until_ts: Optional[float],
) -> Optional[Dict[str, Any]]:
    """Aggregate official AGY metrics over [since_ts, until_ts) directly from transcript.jsonl."""
    total_dirs, settled_all, s_idx, recent_items, dir_gen = _list_transcript_files(brain_dir, since_ts)
    if total_dirs < 0:
        return None
    if total_dirs == 0 and s_idx >= len(settled_all) and not recent_items:
        return None

    cli_home = brain_dir.parent if brain_dir.name == "brain" else None
    tl, tl_ep, tl_hash = _load_account_timeline(cli_home)
    pricing = _load_tx_pricing(cli_home)
    settled_tag = (dir_gen, since_ts)
    recent_sig = tuple(sorted((p, _stat_tuple(st)) for p, st in recent_items))
    snap_key = (str(brain_dir), since_ts, until_ts, tl_hash)
    mem_snap = _MEM_SNAP_CACHE.get(snap_key)
    if mem_snap is not None and mem_snap[0] == (settled_tag, recent_sig):
        return dict(mem_snap[1])

    cache_path = _tx_cache_path()
    cache_entries, cache_corrupt = _load_tx_cache(cache_path, tl_hash)
    cache_dirty = False
    new_entries: Optional[Dict[str, Dict[str, Any]]] = None
    now_wall = time.time()
    has_window = since_ts is not None or until_ts is not None

    def _stage_disk_entry(p_str: str, entry: Dict[str, Any]) -> None:
        nonlocal cache_dirty, new_entries
        if new_entries is None:
            new_entries = dict(cache_entries)
        new_entries[p_str] = entry
        cache_dirty = True

    def _accumulate_items(
        item_rows: List[Tuple[str, Tuple[int, int, int, int], float]],
    ) -> Tuple[int, int, int, int, int, int, int, Dict[str, List[int]]]:
        i_steps = i_cold = i_mid = i_mid_in = i_cr = i_unc = i_out = 0
        i_mb: Dict[str, List[int]] = {}
        for p_str, sig_tup, mtime_s in item_rows:
            sig = list(sig_tup)
            p_key = (p_str, tl_hash)
            is_hot = (now_wall - mtime_s) < 10.0
            cached = cache_entries.get(p_str)
            events: Optional[List[List[Any]]] = None
            for cand in (cached, _MEM_TX_PARSED.get(p_key)):
                if (
                    isinstance(cand, dict)
                    and cand.get("sig") == sig
                    and isinstance(cand.get("events"), list)
                ):
                    c_min = float(cand.get("min_ts") or 0.0)
                    if c_min == 0.0 or (since_ts is not None and since_ts >= c_min):
                        events = cand["events"]
                        if cand is not cached and not is_hot:
                            _stage_disk_entry(p_str, {"sig": sig, "min_ts": c_min, "events": events})
                        break
            if events is None:
                entry = _try_append_parsed_tx(p_str, sig_tup, since_ts, tl, tl_ep, _MEM_TX_PARSED.get(p_key))
                if entry is None:
                    min_ts, events, f_pos, f_seen, f_end, f_chk = _parse_transcript_window(p_str, int(sig_tup[2]), since_ts, tl, tl_ep)
                    entry = {
                        "sig": sig,
                        "min_ts": min_ts,
                        "events": events,
                        "pos": f_pos,
                        "seen": f_seen,
                        "end_off": f_end,
                        "tail_chk": f_chk,
                    }
                else:
                    events = entry["events"]
                if len(_MEM_TX_PARSED) >= 32768:
                    _MEM_TX_PARSED.clear()
                _MEM_TX_PARSED[p_key] = entry
                # Keep active (<10s) transcripts accurate in memory without rewriting multi-MB disk cache
                if not is_hot:
                    _stage_disk_entry(p_str, {"sig": sig, "min_ts": entry["min_ts"], "events": events})

            for ev in events:
                ep, model, inp, cr, out, zf = ev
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
                mb = i_mb.get(model)
                if mb is None:
                    i_mb[model] = [inp, cr, out]
                else:
                    mb[0] += inp
                    mb[1] += cr
                    mb[2] += out
        return i_steps, i_cold, i_mid, i_mid_in, i_cr, i_unc, i_out, i_mb

    s_agg_key = (str(brain_dir), since_ts, until_ts, tl_hash, settled_tag)
    s_agg = _MEM_SETTLED_AGG_CACHE.get(s_agg_key) if dir_gen > 0 else None
    if s_agg is None:
        s_rows = [(p_str, st_tup, mt) for p_str, _st, mt, st_tup in settled_all[s_idx:]]
        s_agg = _accumulate_items(s_rows)
        if dir_gen > 0:
            if len(_MEM_SETTLED_AGG_CACHE) >= 32:
                _MEM_SETTLED_AGG_CACHE.clear()
            _MEM_SETTLED_AGG_CACHE[s_agg_key] = s_agg

    r_rows = [(p_str, _stat_tuple(st), st.st_mtime) for p_str, st in recent_items]
    r_agg = _accumulate_items(r_rows)

    if cache_dirty or cache_corrupt:
        _save_tx_cache(cache_path, tl_hash, new_entries if new_entries is not None else cache_entries)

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
    if len(_MEM_SNAP_CACHE) >= 32:
        _MEM_SNAP_CACHE.clear()
    _MEM_SNAP_CACHE[snap_key] = ((settled_tag, recent_sig), res)
    return dict(res)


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
    if usage_json_path is not None:
        return _snapshot_from_json_file(
            Path(usage_json_path).expanduser(),
            direct_saved=direct_saved,
            hours=hours,
            today_only=today_only,
            since_ts=since_ts,
            until_ts=until_ts,
            days=days,
        )

    default_json = analytics.DEFAULT_USAGE_JSON_PATH.expanduser()
    is_default_14d = hours is None and not today_only and since_ts is None and until_ts is None and int(days) == 14

    if is_default_14d and brain_dir is None:
        raw = analytics._read_json_cached(default_json)
        if isinstance(raw, dict) and isinstance(raw.get("summary"), dict):
            if raw.get("days_filter") == 14 and raw.get("since_ts") is None and raw.get("until_ts") is None:
                _ga, _bd, s, _m = analytics._extract_usage_summary(raw)
                return _format_official_snapshot(s, direct_saved=direct_saved, window_label="14d", window_matched=True, from_transcripts=False)

    eff_since, eff_until, w_lbl, _ = _resolve_snapshot_window(
        since_ts=since_ts,
        until_ts=until_ts,
        hours=hours,
        today_only=today_only,
        days=days,
    )

    target_brain = Path(brain_dir).expanduser() if brain_dir is not None else (Path(os.path.expanduser("~")) / ".gemini" / "antigravity-cli" / "brain")
    tx_sum = _summarize_transcript_window(target_brain, since_ts=eff_since, until_ts=eff_until)
    if tx_sum is not None:
        return _format_official_snapshot(tx_sum, direct_saved=direct_saved, window_label=w_lbl, window_matched=True, from_transcripts=True)

    if brain_dir is None:
        return _snapshot_from_json_file(
            default_json,
            direct_saved=direct_saved,
            hours=hours,
            today_only=today_only,
            since_ts=since_ts,
            until_ts=until_ts,
            days=days,
        )
    return None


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
) -> Dict[str, Any]:
    """Count completed/recorded sidecar events from cached offload_events.jsonl without re-scanning guard_funnel."""
    entries: Dict[str, Tuple[str, str]] = {}
    off_path = t_dir / "offload_events.jsonl"
    if off_path.is_file():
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
            prev_src, prev_ck = entries.get(tid, ("", ""))
            entries[tid] = (src or prev_src, ck or prev_ck)
    by_source = {k: 0 for k in _SIDECAR_SOURCES}
    caller_kind_tasks = 0
    for src, ck in entries.values():
        if src in by_source:
            by_source[src] += 1
        if ck == "swarm_sidecar":
            caller_kind_tasks += 1
    return {
        "total_events": len(entries),
        "caller_kind_tasks": caller_kind_tasks,
        "by_source": by_source,
    }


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
        "events_total": int(ev_sum["total_events"]),
        "caller_kind_tasks": max(int(ev_sum["caller_kind_tasks"]), int(caller_kind_offload_tasks)),
        "by_source": by_src,
        "audit_events": eff_audit,
        "log_events": eff_log,
        "offline_log_events": offline_log,
        "digest_events": eff_digest,
    }


def build_usage_report(
    bridge_root: Path, *, days: int = 14, today_only: bool = False, since_iso: Optional[str] = None, until_iso: Optional[str] = None,
    hours: Optional[float] = None, include_synthetic: bool = False, model_filter: Optional[str] = None, channel_filter: Optional[str] = None,
    task_type_filter: Optional[str] = None, include_uncollected: bool = False, usage_json_path: Optional[Path] = None,
    brain_dir: Optional[Path] = None,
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
    utilization = {
        "window_hours": round(win_h, 3), "window_seconds": round(win_s, 3), "accounts": accts,
        "web_total_slots": total_slots, "web_heavy_slots": heavy_slots, "web_fast_slots": fast_slots,
        "web_gemini_tasks": web_t, "web_pool_capacity_tasks": round(web_cap, 1), "web_pool_utilization_pct": round(100.0 * web_t / max(1e-6, web_cap), 3),
        "web_gemini_latency_s": round(web_lat_s, 3),
        "web_wall_clock_occupancy_1tab_pct": round(100.0 * web_lat_s / win_s, 3),
        "web_wall_clock_occupancy_total_tabs_pct": round(100.0 * web_lat_s / (win_s * total_slots), 3),
        "web_heavy_tasks": heavy_t, "web_heavy_latency_s": round(heavy_lat_s, 3),
        "web_heavy_occupancy_pct": round(100.0 * heavy_lat_s / (win_s * heavy_slots), 3),
        "web_fast_tasks": fast_t, "web_fast_latency_s": round(fast_lat_s, 3),
        "web_fast_occupancy_pct": round(100.0 * fast_lat_s / (win_s * fast_slots), 3) if fast_slots > 0 else 0.0,
        "local4b_tasks": loc_t, "local4b_capacity_tasks": round(loc_cap, 1), "local4b_utilization_pct": round(100.0 * loc_t / max(1e-6, loc_cap), 3),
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
    return {
        "status": "OK", "command": "usage", "telemetry_dir": str(t_dir),
        "window": {"days": 1 if today_only else int(days), "hours": hrs, "today_only": bool(today_only), "since_date": since_date, "until_date": until_date, "since_iso": since_iso, "until_iso": until_iso, "include_synthetic": bool(include_synthetic), "synthetic_events_excluded": off["synth_excl"]},
        "invocations": off["invocations"], "bridge_tokens": off["bridge_tokens"], "pools_and_compression": pc,
        "agy_savings": sav, "official_agy_snapshot": _load_official_agy_snapshot(
            usage_json_path,
            direct_saved=int(sav["direct_tokens_saved_est"]),
            since_ts=since_ts,
            until_ts=until_ts,
            hours=hrs,
            today_only=bool(today_only),
            days=int(days),
            brain_dir=brain_dir,
        ),
        "latency": off["latency"], "auto_triggers": {k: v for k, v in auto_trig.items() if k not in ("triggers_by_day", "followed_by_day")},
        "utilization": utilization,
        "sidecar": _build_sidecar_summary(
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
        ),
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
    lines = [
        f"AGY <-> Gemini Bridge Usage ({scope} | {syn_lbl})", "=" * 74, "1. Invocations & Latency",
        f"   Completed Tasks : {_fmt_int(inv['completed_tasks'])}  (raw events: {_fmt_int(inv['total_raw_events'])}, fast-run: {_fmt_int(inv['fast_run_count'])}, warm hits: {_fmt_int(inv['warm_pool_hits'])}, handoffs: {_fmt_int(inv['handoff_count'])})",
        f"   Latency (s)     : avg={lat['avg_s']}s  p50={lat['p50_s']}s  p95={lat['p95_s']}s  (n={lat['samples']})", "",
        "2. Bridge Token Consumption vs. AGY Offload Proxy (Pure Tokens)",
        f"   Bridge Consumed : {_ft(bt['total_tokens_est'])} ({_fmt_int(bt['total_tokens_est'])})  [in: {_ft(bt['input_tokens_est'])}, out->AGY: {_ft(bt['output_tokens_est'])}]",
        f"   Quota Split     : Web Gemini {_ft(bt['web_gemini_tokens_est'])} | Local :11435 (0 cloud) {_ft(bt['local_llm_tokens_est'])}",
        f"   Direct Offloaded: 1x {_ft(sav['direct_tokens_saved_est'])}{reuse_sfx} | large-file 1x {_ft(sav.get('large_file_direct_saved_est', 0))} (compression {sav['avg_compression_ratio']}x)",
        f"   Unclosed/Invalid: {bt.get('invalid_or_unclosed_tasks', 0)} tasks  [in: {_ft(bt.get('invalid_or_unclosed_input_est', 0))}, out: {_ft(bt.get('invalid_or_unclosed_output_est', 0))}] | mismatches: {inv.get('telemetry_mismatches', 0)}",
    ]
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
            *(f" | {lbl}={float(snap[k]):.3f}%" for lbl, k in (("saved/fresh", "direct_saved_share_of_total_fresh_pct"), ("saved/non_mid_z", "direct_saved_share_of_non_mid_zero_fresh_pct")) if snap.get(k) is not None),
            *([f" | ApiEquiv ~${float(snap.get('est_cost_usd', 0.0)):.2f} (ref only)"] if show_cost else []),
        ])
        lines.append(f"   {hdr:<16}: {_fmt_int(snap.get('steps', 0))} steps | avg_in={_ft(snap.get('avg_input_per_step'))}/step | cache_hit={float(snap.get('cache_hit_rate_pct', 0.0)):.2f}% | mid_zero={_fmt_int(snap.get('mid_zero_steps', 0))} ({float(snap.get('mid_zero_rate_pct', 0.0)):.2f}%){ex}")
    if show_cost and (d1x := sav.get("direct_saved_1x_usd") or {}):
        lines.append(f"   API-Equiv (Ref) : Matched ~${float(sav.get('api_equiv_cost_usd') or 0.0):.4f} | 1x Ref H ~${float(d1x.get('hydrogen') or 0.0):.2f} / C ~${float(d1x.get('carbon') or 0.0):.2f} / N ~${float(d1x.get('neon') or 0.0):.2f} / O ~${float(d1x.get('opus_5_5') or 0.0):.2f} (API-equiv cost is reference weight only)")
    lines.extend(["", "3. AGY Auto-Trigger Funnel (Guard Hooks)", f"   Guard Checks    : {_fmt_int(trig['total_guard_checks'])}  | Auto-Triggers: {_fmt_int(trig['total_triggers'])} (everyday={trig['everyday_triggers']}, heavy={trig['heavy_triggers']}, read-budget={trig['read_budget_triggers']}, bg-dispatched={trig.get('background_dispatched_triggers', 0)})", f"   Auto-Offloads   : followed={trig['triggers_followed']} / {trig['distinct_triggered_episodes']} episodes ({trig['conversion_rate_pct']}%) | started={trig['episodes_started']} collected={trig['episodes_collected']} | overrides={trig['override_local_only_count']}"])
    if (pc := report.get("pools_and_compression") or {}):
        accts, presets = ", ".join(f"{k}:{v}" for k, v in sorted((pc.get("by_account") or {}).items())) or "default", ", ".join(f"{k}:{v}" for k, v in sorted((pc.get("by_preset") or {}).items())) or "none"
        lines.extend(["", "3c. Pools & Compression", f"   Pools           : Web Gemini {_ft(pc.get('web_gemini_tokens_est'))} | Local :11435 {_ft(pc.get('local_llm_tokens_est'))} | Cascade Hops={_fmt_int(int(pc.get('cascade_hops_total') or 0))}", f"   Compression     : Re-ingest Saved {_ft(pc.get('reingest_saved_tokens_est'))} | Accounts={accts} | Presets={presets}"])
    if (ut := report.get("utilization")):
        lines.extend([
            "", "3d. Utilization & Swarm Adoption",
            f"   Pool Utilization: Web Gemini {float(ut.get('web_pool_utilization_pct') or 0.0):.3f}% ({ut.get('web_gemini_tasks', 0)}/{ut.get('web_pool_capacity_tasks', 0)} tasks, accounts={ut.get('accounts', 1)}, window={ut.get('window_hours', 0)}h) | Local :11435 {float(ut.get('local4b_utilization_pct') or 0.0):.3f}% ({ut.get('local4b_tasks', 0)}/{ut.get('local4b_capacity_tasks', 0)} tasks) | err_rate={float(ut.get('bridge_error_rate_pct') or 0.0):.2f}%",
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
