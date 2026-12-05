#!/usr/bin/env python3
"""Transport sizing, proxy routing, Chromium launch flags, and canary helpers for agy-gemini-bridge."""

from __future__ import annotations

import json
import os
import re
import secrets
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

INLINE_PASTE_MAX_UTF16_CHARS = 85000
INLINE_PASTE_MAX_UTF8_BYTES = 96 * 1024
SINGLE_BUNDLE_MAX_UTF8_BYTES = 350 * 1024
UPLOAD_READY_FALLBACK_SECONDS = 12.0

_GEMINI_PROBE_URL = "https://gemini.google.com/app"
_DIRECT_VALUES = frozenset({"direct", "none", "off"})
_ENV_PROFILE_VALUES = frozenset({"auto", "env", "system"})
_CAPTCHA_HINTS = ("/sorry/", "captcha", "recaptcha", "turnstile")
_CREDENTIAL_URL_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/@\s]+)@")
_EOF_CANARY_PREFIX = "<!-- AGY_EOF_"
_EOF_CANARY_SUFFIX = " -->"
_PROXY_ENV_KEYS = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")
_ROUTE_ENV_MAP = {"gemini": "AGY_BRIDGE_GEMINI_PROXY", "github": "AGY_BRIDGE_GITHUB_PROXY"}


def redact_proxy_url(text: str) -> str:
    """Redact userinfo credentials from proxy URLs before logging or reporting diagnostics."""
    return _CREDENTIAL_URL_RE.sub(r"\1***@", str(text or ""))


def utf16_len(text: str) -> int:
    """Return length in UTF-16 code units matching browser DOM string lengths."""
    return len(text.encode("utf-16-le")) // 2 if text else 0


def _env_str(env: Mapping[str, str], key: str) -> str:
    return str(env.get(key) or "").strip()


def _proxy_entry(http_v: str, https_v: str, all_v: str, source: str, route: str) -> Dict[str, Any]:
    return {"http": http_v, "https": https_v, "all": all_v, "source": source, "route": route}


def _parse_proxy_profile_value(raw_val: str, route: str) -> Optional[Dict[str, Any]]:
    lower = raw_val.lower()
    if lower in _DIRECT_VALUES:
        return _proxy_entry("", "", "", "AGY_BRIDGE_PROXY_PROFILE:direct", route)
    if lower in _ENV_PROFILE_VALUES:
        return None
    if raw_val.startswith("{"):
        try:
            parsed = json.loads(raw_val)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            return _proxy_entry(
                str(parsed.get("http") or "").strip(),
                str(parsed.get("https") or "").strip(),
                str(parsed.get("all") or "").strip(),
                "AGY_BRIDGE_PROXY_PROFILE",
                route,
            )
    return _proxy_entry(raw_val, raw_val, raw_val, "AGY_BRIDGE_PROXY_PROFILE", route)


def resolve_proxy_routing(env: Optional[Mapping[str, str]] = None, route: str = "gemini") -> Dict[str, Any]:
    """Resolve unified proxy routing table across bridge overrides and standard proxy env vars."""
    source_env: Mapping[str, str] = os.environ if env is None else env
    route_norm = (route or "gemini").strip().lower() or "gemini"

    route_var = _ROUTE_ENV_MAP.get(route_norm)
    if route_var:
        route_val = _env_str(source_env, route_var)
        if route_val:
            if route_val.lower() in _DIRECT_VALUES:
                return _proxy_entry("", "", "", f"{route_var}:direct", route_norm)
            return _proxy_entry(route_val, route_val, route_val, route_var, route_norm)

    profile_val = _env_str(source_env, "AGY_BRIDGE_PROXY_PROFILE")
    if profile_val:
        parsed_profile = _parse_proxy_profile_value(profile_val, route_norm)
        if parsed_profile is not None:
            return parsed_profile

    https_val = _env_str(source_env, "HTTPS_PROXY") or _env_str(source_env, "https_proxy")
    http_val = _env_str(source_env, "HTTP_PROXY") or _env_str(source_env, "http_proxy")
    all_val = _env_str(source_env, "ALL_PROXY") or _env_str(source_env, "all_proxy")
    if https_val or http_val or all_val:
        if https_val and not http_val and not all_val:
            source = "env:HTTPS_PROXY"
        elif http_val and not https_val and not all_val:
            source = "env:HTTP_PROXY"
        elif all_val and not https_val and not http_val:
            source = "env:ALL_PROXY"
        else:
            source = "env"
        return _proxy_entry(http_val, https_val, all_val, source, route_norm)
    return _proxy_entry("", "", "", "direct", route_norm)


def build_chromium_launch_args(base_args: Sequence[str] = (), env: Optional[Mapping[str, str]] = None) -> List[str]:
    """Build deduplicated Chromium launch flags with --disable-quic and explicit bridge proxy flags."""
    args: List[str] = []
    seen = set()
    has_proxy_flag = False
    for raw_arg in base_args:
        arg = str(raw_arg)
        if not arg:
            continue
        if arg.startswith("--proxy-server=") or arg == "--no-proxy-server":
            has_proxy_flag = True
        if arg not in seen:
            seen.add(arg)
            args.append(arg)
    if "--disable-quic" not in seen:
        seen.add("--disable-quic")
        args.append("--disable-quic")
    if env is not None or any(k in os.environ for k in ("AGY_BRIDGE_GEMINI_PROXY", "AGY_BRIDGE_PROXY_PROFILE")):
        routing = resolve_proxy_routing(env=env, route="gemini")
        src = str(routing.get("source") or "")
        if src.startswith("AGY_BRIDGE_") and not has_proxy_flag:
            eff = str(routing.get("https") or routing.get("all") or routing.get("http") or "").strip()
            flag = "--no-proxy-server" if src.endswith(":direct") else (f"--proxy-server={eff}" if eff else "")
            if flag and flag not in seen:
                args.append(flag)
    return args


def build_worker_subprocess_env(
    base_args: Sequence[str] = (),
    env: Optional[Mapping[str, str]] = None,
    *,
    route: str = "gemini",
) -> Tuple[Dict[str, str], List[str]]:
    """Build subprocess env and Chromium launch args with unified proxy routing and --disable-quic."""
    worker_env: Dict[str, str] = dict(os.environ) if env is None else {str(k): str(v) for k, v in env.items()}
    launch_args = build_chromium_launch_args(base_args, env=worker_env)
    routing = resolve_proxy_routing(env=worker_env, route=route)
    worker_env["AGY_BRIDGE_CHROMIUM_ARGS"] = " ".join(launch_args)

    src = str(routing.get("source") or "")
    if src.startswith("AGY_BRIDGE_"):
        if src.endswith(":direct"):
            for k in _PROXY_ENV_KEYS:
                worker_env.pop(k, None)
            worker_env["EGO_CHROME_PROXY"] = "off"
            worker_env["CAIRN_CHROME_PROXY"] = "off"
        else:
            eff = str(routing.get("https") or routing.get("all") or routing.get("http") or "").strip()
            if eff:
                worker_env["EGO_CHROME_PROXY"] = eff
                worker_env["CAIRN_CHROME_PROXY"] = eff
                for scheme, upper, lower in (("https", "HTTPS_PROXY", "https_proxy"), ("http", "HTTP_PROXY", "http_proxy"), ("all", "ALL_PROXY", "all_proxy")):
                    if routing.get(scheme):
                        worker_env[upper] = str(routing[scheme])
                        worker_env[lower] = str(routing[scheme])
    return worker_env, launch_args


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Stop redirects on first hop so reachability probe inspects auth vs CAPTCHA walls safely."""

    def redirect_request(self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:  # type: ignore[override]
        return None


def _probe_res(ok: bool, status: str, detail: str, proxy_source: str) -> Dict[str, Any]:
    return {"ok": ok, "status": status, "detail": redact_proxy_url(detail), "proxy_source": proxy_source}


def probe_gemini_reachability(timeout_seconds: float = 5.0, env: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    """Probe Gemini reachability using the exact same resolve_proxy_routing table as browser relays."""
    routing = resolve_proxy_routing(env=env, route="gemini")
    proxy_source = str(routing["source"])
    all_p, http_p, https_p = (str(routing[k] or "").strip() for k in ("all", "http", "https"))
    if all_p.lower().startswith(("http://", "https://")):
        http_p = http_p or all_p
        https_p = https_p or all_p

    effective_proxy = https_p or http_p or all_p
    if effective_proxy.lower().startswith("socks"):
        return _probe_res(False, "warn", f"SOCKS proxy configured ({effective_proxy}); stdlib HTTP probe cannot tunnel SOCKS", proxy_source)

    proxies = {k: v for k, v in (("http", http_p), ("https", https_p)) if v}
    opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies), _NoRedirectHandler())
    req = urllib.request.Request(_GEMINI_PROBE_URL, headers={"User-Agent": "agy-gemini-bridge/3.2.0"}, method="GET")
    try:
        with opener.open(req, timeout=max(0.5, float(timeout_seconds))) as resp:
            code = int(getattr(resp, "status", None) or resp.getcode() or 200)
        return _probe_res(True, "ok", f"GET {_GEMINI_PROBE_URL} -> HTTP {code}", proxy_source)
    except urllib.error.HTTPError as exc:
        code = int(exc.code)
        raw_loc = (exc.headers.get("Location") if exc.headers else "") or ""
        loc_lower = raw_loc.lower()
        if code in (301, 302, 303, 307, 308):
            if any(hint in loc_lower for hint in _CAPTCHA_HINTS):
                return _probe_res(False, "fail", f"HTTP {code} -> challenge wall ({raw_loc})", proxy_source)
            if "accounts.google.com" in loc_lower or "gemini.google.com" in loc_lower:
                return _probe_res(True, "ok", f"HTTP {code} -> {raw_loc}", proxy_source)
            return _probe_res(True, "warn", f"HTTP {code} -> unexpected redirect ({raw_loc or 'none'})", proxy_source)
        return _probe_res(False, "fail", f"HTTP {code}: {exc.reason}", proxy_source)
    except Exception as exc:
        return _probe_res(False, "fail", f"{type(exc).__name__}: {exc}", proxy_source)


def make_eof_canary(nonce: Optional[str] = None) -> str:
    """Create a unique tail canary marker to verify non-truncated prompt injection."""
    clean_nonce = str(nonce).strip() if nonce is not None else ""
    return f"{_EOF_CANARY_PREFIX}{clean_nonce or secrets.token_hex(6)}{_EOF_CANARY_SUFFIX}"


def verify_eof_canary(editor_text: str, canary: str) -> bool:
    """Verify the editor text ends with the exact EOF canary marker (ignoring trailing whitespace)."""
    return bool(isinstance(editor_text, str) and isinstance(canary, str) and canary and editor_text and editor_text.rstrip().endswith(canary))


def classify_payload_transport(text: str, has_binary_attachments: bool = False) -> Dict[str, Any]:
    """Classify prompt/context payload into Tier 1 inline paste, Tier 2 single .txt bundle, or Tier 3 warmup."""
    payload = text or ""
    u16 = utf16_len(payload)
    u8 = len(payload.encode("utf-8"))
    if not has_binary_attachments and u16 <= INLINE_PASTE_MAX_UTF16_CHARS and u8 <= INLINE_PASTE_MAX_UTF8_BYTES:
        tier = "inline_paste"
    elif u8 <= SINGLE_BUNDLE_MAX_UTF8_BYTES:
        tier = "single_txt_bundle"
    else:
        tier = "two_turn_inline_warmup"
    return {
        "tier": tier,
        "utf16_chars": u16,
        "utf8_bytes": u8,
        "has_binary_attachments": bool(has_binary_attachments),
        "fallback_tier": "two_turn_inline_warmup",
        "upload_fallback_seconds": UPLOAD_READY_FALLBACK_SECONDS,
    }


def build_single_txt_bundle(file_paths: Sequence[Path], staging_dir: Path, *, max_bytes: int = SINGLE_BUNDLE_MAX_UTF8_BYTES) -> Path:
    """Aggregate multiple text attachments into one agy_context_bundle.txt within max_bytes."""
    stg = Path(staging_dir).expanduser().resolve()
    stg.mkdir(parents=True, exist_ok=True)
    if max_bytes <= 0:
        raise ValueError(f"max_bytes must be positive (got {max_bytes})")

    resolved_paths: List[Path] = []
    seen = set()
    for raw_p in file_paths:
        p = Path(raw_p).expanduser().resolve()
        if not p.is_file():
            raise FileNotFoundError(f"Attachment file not found: {raw_p}")
        if str(p) not in seen:
            seen.add(str(p))
            resolved_paths.append(p)
    if not resolved_paths:
        raise ValueError("build_single_txt_bundle requires at least one existing file")

    sections = [
        f"===== FILE: {p.name} (bytes={len(raw_b)}) =====\n{raw_b.decode('utf-8', errors='replace').rstrip()}\n===== END FILE: {p.name} ====="
        for p in resolved_paths
        for raw_b in (p.read_bytes(),)
    ]
    bundle_bytes = ("\n\n".join(sections) + "\n").encode("utf-8")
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

    # Reserve headroom for warmup/final framing headers so every turn stays <= max_turn_chars UTF-16 code units.
    chunk_budget = max(1, max_turn_chars - 128)
    raw_chunks: List[str] = []
    pos, total = 0, len(payload)
    while pos < total:
        end = min(total, pos + chunk_budget)
        if end < total:
            nl = payload.rfind("\n", pos, end)
            if nl > pos + (chunk_budget // 2):
                end = nl + 1
        part = payload[pos:end]
        while utf16_len(part) > chunk_budget and len(part) > 1:
            part = part[: max(1, len(part) - max(1, utf16_len(part) - chunk_budget))]
        raw_chunks.append(part)
        pos += len(part)

    total_parts = len(raw_chunks)
    turns: List[str] = []
    for idx, part in enumerate(raw_chunks, start=1):
        prefix = (
            f"[WARMUP CONTEXT {idx}/{total_parts} - Reply ONLY with ACK_CTX]\n"
            if idx < total_parts
            else f"[FINAL CONTEXT {idx}/{total_parts} - Proceed with full task]\n"
        )
        turn_text = prefix + part
        while utf16_len(turn_text) > max_turn_chars and len(turn_text) > len(prefix):
            excess = utf16_len(turn_text) - max_turn_chars
            part = part[: max(0, len(part) - max(1, excess // 2))]
            turn_text = prefix + part
        turns.append(turn_text)
    return turns
