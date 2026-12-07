#!/usr/bin/env python3
"""Transport sizing, proxy routing, Chromium launch flags, and canary helpers for agy-gemini-bridge."""

from __future__ import annotations

import contextlib, json, os, re, secrets, urllib.error, urllib.request
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

INLINE_PASTE_MAX_UTF16_CHARS, INLINE_PASTE_MAX_UTF8_BYTES = 85000, 96 * 1024
SINGLE_BUNDLE_MAX_UTF8_BYTES, UPLOAD_READY_FALLBACK_SECONDS = 350 * 1024, 12.0
_GEMINI_PROBE_URL = "https://gemini.google.com/app"
_DIRECT_VALUES = frozenset({"direct", "none", "off"})
_CAPTCHA_HINTS = ("/sorry/", "captcha", "recaptcha", "turnstile")
_CREDENTIAL_URL_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/@\s]+)@")
_PROXY_ENV_KEYS = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")
_ROUTE_ENV_MAP = {"gemini": "AGY_BRIDGE_GEMINI_PROXY", "github": "AGY_BRIDGE_GITHUB_PROXY"}
_SCHEME_ENVS = (("https", "HTTPS_PROXY", "https_proxy"), ("http", "HTTP_PROXY", "http_proxy"), ("all", "ALL_PROXY", "all_proxy"))

def redact_proxy_url(text: str) -> str:
    """Redact userinfo credentials from proxy URLs before logging or reporting diagnostics."""
    return _CREDENTIAL_URL_RE.sub(r"\1***@", str(text or ""))

def utf16_len(text: str) -> int:
    """Return length in UTF-16 code units matching browser DOM string lengths."""
    return len(text.encode("utf-16-le")) // 2 if text else 0

def _proxy_entry(http_v: str, https_v: str, all_v: str, source: str, route: str) -> Dict[str, Any]:
    return {"http": http_v, "https": https_v, "all": all_v, "source": source, "route": route}

def resolve_proxy_routing(env: Optional[Mapping[str, str]] = None, route: str = "gemini") -> Dict[str, Any]:
    """Resolve unified proxy routing table across bridge overrides and standard proxy env vars."""
    src_env: Mapping[str, str] = os.environ if env is None else env
    route_norm = (route or "gemini").strip().lower() or "gemini"
    g = lambda k: str(src_env.get(k) or "").strip()
    rvar = _ROUTE_ENV_MAP.get(route_norm)
    rval = g(rvar) if rvar else ""
    if rval:
        return _proxy_entry("", "", "", f"{rvar}:direct", route_norm) if rval.lower() in _DIRECT_VALUES else _proxy_entry(rval, rval, rval, rvar, route_norm)
    prof = g("AGY_BRIDGE_PROXY_PROFILE")
    if prof and prof.lower() not in ("auto", "env", "system"):
        if prof.lower() in _DIRECT_VALUES:
            return _proxy_entry("", "", "", "AGY_BRIDGE_PROXY_PROFILE:direct", route_norm)
        if prof.startswith("{"):
            with contextlib.suppress(json.JSONDecodeError):
                p = json.loads(prof)
                if isinstance(p, dict):
                    return _proxy_entry(*(str(p.get(k) or "").strip() for k in ("http", "https", "all")), "AGY_BRIDGE_PROXY_PROFILE", route_norm)
        return _proxy_entry(prof, prof, prof, "AGY_BRIDGE_PROXY_PROFILE", route_norm)
    vals = {s: (g(u) or g(l)) for s, u, l in _SCHEME_ENVS}
    active = [s for s, _, _ in _SCHEME_ENVS if vals[s]]
    return _proxy_entry(vals["http"], vals["https"], vals["all"], f"env:{active[0].upper()}_PROXY" if len(active) == 1 else "env", route_norm) if active else _proxy_entry("", "", "", "direct", route_norm)

def build_chromium_launch_args(base_args: Sequence[str] = (), env: Optional[Mapping[str, str]] = None) -> List[str]:
    """Build deduplicated Chromium launch flags with --disable-quic and explicit bridge proxy flags."""
    args = list(dict.fromkeys(str(a) for a in base_args if str(a)))
    if "--disable-quic" not in args:
        args.append("--disable-quic")
    if not any(a.startswith("--proxy-server=") or a == "--no-proxy-server" for a in args) and (env is not None or any(k in os.environ for k in ("AGY_BRIDGE_GEMINI_PROXY", "AGY_BRIDGE_PROXY_PROFILE"))):
        r = resolve_proxy_routing(env=env, route="gemini")
        src, eff = str(r.get("source") or ""), str(r.get("https") or r.get("all") or r.get("http") or "").strip()
        if src.startswith("AGY_BRIDGE_"):
            flag = "--no-proxy-server" if src.endswith(":direct") else (f"--proxy-server={eff}" if eff else "")
            if flag and flag not in args:
                args.append(flag)
    return args

def build_worker_subprocess_env(base_args: Sequence[str] = (), env: Optional[Mapping[str, str]] = None, *, route: str = "gemini") -> Tuple[Dict[str, str], List[str]]:
    """Build subprocess env and Chromium launch args with unified proxy routing and --disable-quic."""
    w_env: Dict[str, str] = dict(os.environ) if env is None else {str(k): str(v) for k, v in env.items()}
    launch_args = build_chromium_launch_args(base_args, env=w_env)
    r = resolve_proxy_routing(env=w_env, route=route)
    w_env["AGY_BRIDGE_CHROMIUM_ARGS"] = " ".join(launch_args)
    src, eff = str(r.get("source") or ""), str(r.get("https") or r.get("all") or r.get("http") or "").strip()
    if src.startswith("AGY_BRIDGE_") and src.endswith(":direct"):
        for k in _PROXY_ENV_KEYS:
            w_env.pop(k, None)
        w_env["EGO_CHROME_PROXY"] = w_env["CAIRN_CHROME_PROXY"] = "off"
    elif src.startswith("AGY_BRIDGE_") and eff:
        w_env["EGO_CHROME_PROXY"] = w_env["CAIRN_CHROME_PROXY"] = eff
        for s, u, l in _SCHEME_ENVS:
            if r.get(s):
                w_env[u] = w_env[l] = str(r[s])
    return w_env, launch_args

class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Stop redirects on first hop so reachability probe inspects auth vs CAPTCHA walls safely."""
    def redirect_request(self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:  # type: ignore[override]
        return None

def probe_gemini_reachability(timeout_seconds: float = 5.0, env: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    """Probe Gemini reachability using the exact same resolve_proxy_routing table as browser relays."""
    r = resolve_proxy_routing(env=env, route="gemini")
    src, (all_p, http_p, https_p) = str(r["source"]), (str(r[k] or "").strip() for k in ("all", "http", "https"))
    res = lambda ok, st, msg: {"ok": ok, "status": st, "detail": redact_proxy_url(msg), "proxy_source": src}
    if all_p.lower().startswith(("http://", "https://")):
        http_p, https_p = http_p or all_p, https_p or all_p
    eff = https_p or http_p or all_p
    if eff.lower().startswith("socks"):
        return res(False, "warn", f"SOCKS proxy configured ({eff}); stdlib HTTP probe cannot tunnel SOCKS")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({k: v for k, v in (("http", http_p), ("https", https_p)) if v}), _NoRedirectHandler())
    req = urllib.request.Request(_GEMINI_PROBE_URL, headers={"User-Agent": "agy-gemini-bridge/3.2.0"}, method="GET")
    try:
        with opener.open(req, timeout=max(0.5, float(timeout_seconds))) as resp:
            return res(True, "ok", f"GET {_GEMINI_PROBE_URL} -> HTTP {int(getattr(resp, 'status', None) or resp.getcode() or 200)}")
    except urllib.error.HTTPError as exc:
        code, raw_loc = int(exc.code), (exc.headers.get("Location") if exc.headers else "") or ""
        loc = raw_loc.lower()
        if code in (301, 302, 303, 307, 308):
            if any(h in loc for h in _CAPTCHA_HINTS):
                return res(False, "fail", f"HTTP {code} -> challenge wall ({raw_loc})")
            good = "accounts.google.com" in loc or "gemini.google.com" in loc
            return res(True, "ok" if good else "warn", f"HTTP {code} -> {raw_loc}" if good else f"HTTP {code} -> unexpected redirect ({raw_loc or 'none'})")
        return res(False, "fail", f"HTTP {code}: {exc.reason}")
    except Exception as exc:
        return res(False, "fail", f"{type(exc).__name__}: {exc}")

def make_eof_canary(nonce: Optional[str] = None) -> str:
    """Create a unique tail canary marker to verify non-truncated prompt injection."""
    return f"<!-- AGY_EOF_{(str(nonce).strip() if nonce is not None else '') or secrets.token_hex(6)} -->"

def verify_eof_canary(editor_text: str, canary: str) -> bool:
    """Verify the editor text ends with the exact EOF canary marker (ignoring trailing whitespace)."""
    return bool(isinstance(editor_text, str) and isinstance(canary, str) and canary and editor_text and editor_text.rstrip().endswith(canary))

def classify_payload_transport(text: str, has_binary_attachments: bool = False) -> Dict[str, Any]:
    """Classify prompt/context payload into Tier 1 inline paste, Tier 2 single .txt bundle, or Tier 3 warmup."""
    payload = text or ""
    u16, u8 = utf16_len(payload), len(payload.encode("utf-8"))
    tier = "inline_paste" if (not has_binary_attachments and u16 <= INLINE_PASTE_MAX_UTF16_CHARS and u8 <= INLINE_PASTE_MAX_UTF8_BYTES) else ("single_txt_bundle" if u8 <= SINGLE_BUNDLE_MAX_UTF8_BYTES else "two_turn_inline_warmup")
    return {"tier": tier, "utf16_chars": u16, "utf8_bytes": u8, "has_binary_attachments": bool(has_binary_attachments), "fallback_tier": "two_turn_inline_warmup", "upload_fallback_seconds": UPLOAD_READY_FALLBACK_SECONDS}

def build_single_txt_bundle(file_paths: Sequence[Path], staging_dir: Path, *, max_bytes: int = SINGLE_BUNDLE_MAX_UTF8_BYTES) -> Path:
    """Aggregate multiple text attachments into one agy_context_bundle.txt within max_bytes."""
    stg = Path(staging_dir).expanduser().resolve()
    stg.mkdir(parents=True, exist_ok=True)
    if max_bytes <= 0:
        raise ValueError(f"max_bytes must be positive (got {max_bytes})")
    resolved = list(dict.fromkeys(Path(p).expanduser().resolve() for p in file_paths))
    for raw_p, p in zip(file_paths, resolved):
        if not p.is_file():
            raise FileNotFoundError(f"Attachment file not found: {raw_p}")
    if not resolved:
        raise ValueError("build_single_txt_bundle requires at least one existing file")
    bundle_bytes = ("\n\n".join(f"===== FILE: {p.name} (bytes={len(b)}) =====\n{b.decode('utf-8', errors='replace').rstrip()}\n===== END FILE: {p.name} =====" for p in resolved for b in (p.read_bytes(),)) + "\n").encode("utf-8")
    if len(bundle_bytes) > max_bytes:
        raise ValueError(f"Aggregated text bundle size ({len(bundle_bytes)} bytes) exceeds max_bytes ({max_bytes} bytes)")
    dest = (stg / "agy_context_bundle.txt").resolve()
    try:
        dest.relative_to(stg)
    except ValueError as exc:
        raise ValueError("Bundle destination escaped staging directory") from exc
    dest.write_bytes(bundle_bytes)
    return dest

def split_two_turn_warmup(text: str, max_turn_chars: int = 80000) -> List[str]:
    """Split oversized text into <= max_turn_chars UTF-16 warmup turn(s) with ACK_CTX plus a final turn."""
    if max_turn_chars <= 0:
        raise ValueError(f"max_turn_chars must be positive (got {max_turn_chars})")
    payload = text or ""
    if utf16_len(payload) <= max_turn_chars:
        return [payload]
    budget, raw_chunks, pos, total = max(1, max_turn_chars - 128), [], 0, len(payload)
    while pos < total:
        end = min(total, pos + budget)
        nl = payload.rfind("\n", pos, end) if end < total else -1
        part = payload[pos : (nl + 1 if nl > pos + (budget // 2) else end)]
        while utf16_len(part) > budget and len(part) > 1:
            part = part[: max(1, len(part) - max(1, utf16_len(part) - budget))]
        raw_chunks.append(part)
        pos += len(part)
    n, turns = len(raw_chunks), []
    for idx, part in enumerate(raw_chunks, start=1):
        prefix = f"[WARMUP CONTEXT {idx}/{n} - Reply ONLY with ACK_CTX]\n" if idx < n else f"[FINAL CONTEXT {idx}/{n} - Proceed with full task]\n"
        while utf16_len(prefix + part) > max_turn_chars and part:
            part = part[: max(0, len(part) - max(1, (utf16_len(prefix + part) - max_turn_chars) // 2))]
        turns.append(prefix + part)
    return turns
