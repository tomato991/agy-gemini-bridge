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
from typing import Any, Dict, List, Mapping, Optional, Sequence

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


def redact_proxy_url(text: str) -> str:
    """Redact userinfo credentials from proxy URLs before logging or reporting diagnostics."""
    return _CREDENTIAL_URL_RE.sub(r"\1***@", str(text or ""))


def utf16_len(text: str) -> int:
    """Return length in UTF-16 code units matching browser DOM string lengths."""
    if not text:
        return 0
    return len(text.encode("utf-16-le")) // 2


def _env_str(env: Mapping[str, str], key: str) -> str:
    return str(env.get(key) or "").strip()


def _parse_proxy_profile_value(raw_val: str, route: str) -> Optional[Dict[str, Any]]:
    lower = raw_val.lower()
    if lower in _DIRECT_VALUES:
        return {
            "http": "",
            "https": "",
            "all": "",
            "source": "AGY_BRIDGE_PROXY_PROFILE:direct",
            "route": route,
        }
    if lower in _ENV_PROFILE_VALUES:
        return None
    if raw_val.startswith("{"):
        try:
            parsed = json.loads(raw_val)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            return {
                "http": str(parsed.get("http") or "").strip(),
                "https": str(parsed.get("https") or "").strip(),
                "all": str(parsed.get("all") or "").strip(),
                "source": "AGY_BRIDGE_PROXY_PROFILE",
                "route": route,
            }
    return {
        "http": raw_val,
        "https": raw_val,
        "all": raw_val,
        "source": "AGY_BRIDGE_PROXY_PROFILE",
        "route": route,
    }


def resolve_proxy_routing(
    env: Optional[Mapping[str, str]] = None,
    route: str = "gemini",
) -> Dict[str, Any]:
    """Resolve unified proxy routing table across bridge overrides and standard proxy env vars."""
    source_env: Mapping[str, str] = os.environ if env is None else env
    route_norm = (route or "gemini").strip().lower() or "gemini"

    route_env_map = {
        "gemini": "AGY_BRIDGE_GEMINI_PROXY",
        "github": "AGY_BRIDGE_GITHUB_PROXY",
    }
    route_var = route_env_map.get(route_norm)
    if route_var:
        route_val = _env_str(source_env, route_var)
        if route_val:
            if route_val.lower() in _DIRECT_VALUES:
                return {
                    "http": "",
                    "https": "",
                    "all": "",
                    "source": f"{route_var}:direct",
                    "route": route_norm,
                }
            return {
                "http": route_val,
                "https": route_val,
                "all": route_val,
                "source": route_var,
                "route": route_norm,
            }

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
        return {
            "http": http_val,
            "https": https_val,
            "all": all_val,
            "source": source,
            "route": route_norm,
        }

    return {
        "http": "",
        "https": "",
        "all": "",
        "source": "direct",
        "route": route_norm,
    }


def build_chromium_launch_args(
    base_args: Sequence[str] = (),
    env: Optional[Mapping[str, str]] = None,
) -> List[str]:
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

    if env is not None or any(
        k in os.environ for k in ("AGY_BRIDGE_GEMINI_PROXY", "AGY_BRIDGE_PROXY_PROFILE")
    ):
        routing = resolve_proxy_routing(env=env, route="gemini")
        src = str(routing.get("source") or "")
        if src.startswith("AGY_BRIDGE_") and not has_proxy_flag:
            if src.endswith(":direct"):
                if "--no-proxy-server" not in seen:
                    args.append("--no-proxy-server")
            else:
                eff = str(routing.get("https") or routing.get("all") or routing.get("http") or "").strip()
                if eff:
                    proxy_flag = f"--proxy-server={eff}"
                    if proxy_flag not in seen:
                        args.append(proxy_flag)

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
            for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
                worker_env.pop(k, None)
            worker_env["EGO_CHROME_PROXY"] = "off"
            worker_env["CAIRN_CHROME_PROXY"] = "off"
        else:
            eff = str(routing.get("https") or routing.get("all") or routing.get("http") or "").strip()
            if eff:
                worker_env["EGO_CHROME_PROXY"] = eff
                worker_env["CAIRN_CHROME_PROXY"] = eff
                if routing.get("https"):
                    worker_env["HTTPS_PROXY"] = str(routing["https"])
                    worker_env["https_proxy"] = str(routing["https"])
                if routing.get("http"):
                    worker_env["HTTP_PROXY"] = str(routing["http"])
                    worker_env["http_proxy"] = str(routing["http"])
                if routing.get("all"):
                    worker_env["ALL_PROXY"] = str(routing["all"])
                    worker_env["all_proxy"] = str(routing["all"])

    return worker_env, launch_args


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Stop redirects on first hop so reachability probe inspects auth vs CAPTCHA walls safely."""

    def redirect_request(  # type: ignore[override]
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        return None


def probe_gemini_reachability(
    timeout_seconds: float = 5.0,
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Probe Gemini reachability using the exact same resolve_proxy_routing table as browser relays."""
    routing = resolve_proxy_routing(env=env, route="gemini")
    proxy_source = str(routing["source"])

    all_proxy = str(routing["all"] or "").strip()
    http_proxy = str(routing["http"] or "").strip()
    https_proxy = str(routing["https"] or "").strip()
    if not http_proxy and all_proxy.lower().startswith(("http://", "https://")):
        http_proxy = all_proxy
    if not https_proxy and all_proxy.lower().startswith(("http://", "https://")):
        https_proxy = all_proxy

    effective_proxy = https_proxy or http_proxy or all_proxy
    if effective_proxy.lower().startswith("socks"):
        return {
            "ok": False,
            "status": "warn",
            "detail": (
                f"SOCKS proxy configured ({redact_proxy_url(effective_proxy)}); "
                "stdlib HTTP probe cannot tunnel SOCKS"
            ),
            "proxy_source": proxy_source,
        }

    proxies: Dict[str, str] = {}
    if http_proxy:
        proxies["http"] = http_proxy
    if https_proxy:
        proxies["https"] = https_proxy

    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler(proxies),
        _NoRedirectHandler(),
    )
    req = urllib.request.Request(
        _GEMINI_PROBE_URL,
        headers={"User-Agent": "agy-gemini-bridge/3.0.0"},
        method="GET",
    )

    try:
        with opener.open(req, timeout=max(0.5, float(timeout_seconds))) as resp:
            code = int(getattr(resp, "status", None) or resp.getcode() or 200)
        return {
            "ok": True,
            "status": "ok",
            "detail": redact_proxy_url(f"GET {_GEMINI_PROBE_URL} -> HTTP {code}"),
            "proxy_source": proxy_source,
        }
    except urllib.error.HTTPError as exc:
        code = int(exc.code)
        raw_loc = exc.headers.get("Location") if exc.headers else ""
        loc = redact_proxy_url(raw_loc or "")
        loc_lower = (raw_loc or "").lower()
        if code in (301, 302, 303, 307, 308):
            if any(hint in loc_lower for hint in _CAPTCHA_HINTS):
                return {
                    "ok": False,
                    "status": "fail",
                    "detail": redact_proxy_url(f"HTTP {code} -> challenge wall ({loc})"),
                    "proxy_source": proxy_source,
                }
            if "accounts.google.com" in loc_lower or "gemini.google.com" in loc_lower:
                return {
                    "ok": True,
                    "status": "ok",
                    "detail": redact_proxy_url(f"HTTP {code} -> {loc}"),
                    "proxy_source": proxy_source,
                }
            return {
                "ok": True,
                "status": "warn",
                "detail": redact_proxy_url(f"HTTP {code} -> unexpected redirect ({loc or 'none'})"),
                "proxy_source": proxy_source,
            }
        return {
            "ok": False,
            "status": "fail",
            "detail": redact_proxy_url(f"HTTP {code}: {exc.reason}"),
            "proxy_source": proxy_source,
        }
    except Exception as exc:
        return {
            "ok": False,
            "status": "fail",
            "detail": redact_proxy_url(f"{type(exc).__name__}: {exc}"),
            "proxy_source": proxy_source,
        }


def make_eof_canary(nonce: Optional[str] = None) -> str:
    """Create a unique tail canary marker to verify non-truncated prompt injection."""
    clean_nonce = str(nonce).strip() if nonce is not None else ""
    if not clean_nonce:
        clean_nonce = secrets.token_hex(6)
    return f"{_EOF_CANARY_PREFIX}{clean_nonce}{_EOF_CANARY_SUFFIX}"


def verify_eof_canary(editor_text: str, canary: str) -> bool:
    """Verify the editor text ends with the exact EOF canary marker (ignoring trailing whitespace)."""
    if not isinstance(editor_text, str) or not isinstance(canary, str):
        return False
    if not canary or not editor_text:
        return False
    return editor_text.rstrip().endswith(canary)


def classify_payload_transport(
    text: str,
    has_binary_attachments: bool = False,
) -> Dict[str, Any]:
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


def build_single_txt_bundle(
    file_paths: Sequence[Path],
    staging_dir: Path,
    *,
    max_bytes: int = SINGLE_BUNDLE_MAX_UTF8_BYTES,
) -> Path:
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
        key = str(p)
        if key not in seen:
            seen.add(key)
            resolved_paths.append(p)

    if not resolved_paths:
        raise ValueError("build_single_txt_bundle requires at least one existing file")

    sections: List[str] = []
    for p in resolved_paths:
        raw_bytes = p.read_bytes()
        content = raw_bytes.decode("utf-8", errors="replace")
        header = f"===== FILE: {p.name} (bytes={len(raw_bytes)}) ====="
        footer = f"===== END FILE: {p.name} ====="
        sections.append(f"{header}\n{content.rstrip()}\n{footer}")

    bundle_text = "\n\n".join(sections) + "\n"
    bundle_bytes = bundle_text.encode("utf-8")
    if len(bundle_bytes) > max_bytes:
        raise ValueError(
            f"Aggregated text bundle size ({len(bundle_bytes)} bytes) exceeds max_bytes ({max_bytes} bytes)"
        )

    dest = (stg / "agy_context_bundle.txt").resolve()
    try:
        dest.relative_to(stg)
    except ValueError as exc:
        raise ValueError("Bundle destination escaped staging directory") from exc
    dest.write_bytes(bundle_bytes)
    return dest


def split_two_turn_warmup(text: str, max_turn_chars: int = 80000) -> List[str]:
    """Split oversized text into <= max_turn_chars warmup turn(s) with ACK_CTX plus a final turn."""
    if max_turn_chars <= 0:
        raise ValueError(f"max_turn_chars must be positive (got {max_turn_chars})")
    payload = text or ""
    if len(payload) <= max_turn_chars and utf16_len(payload) <= max_turn_chars:
        return [payload]

    # Reserve headroom for warmup/final framing headers so every turn stays <= max_turn_chars.
    header_reserve = 128
    chunk_budget = max(1, max_turn_chars - header_reserve)

    raw_chunks: List[str] = []
    pos = 0
    total = len(payload)
    while pos < total:
        end = min(total, pos + chunk_budget)
        if end < total:
            nl = payload.rfind("\n", pos, end)
            if nl > pos + (chunk_budget // 2):
                end = nl + 1
        part = payload[pos:end]
        # Shrink if astral UTF-16 code units would push len/utf16_len over chunk_budget.
        while utf16_len(part) > chunk_budget and len(part) > 1:
            part = part[: max(1, len(part) - max(1, (utf16_len(part) - chunk_budget)))]
        raw_chunks.append(part)
        pos += len(part)

    total_parts = len(raw_chunks)
    turns: List[str] = []
    for idx, part in enumerate(raw_chunks, start=1):
        if idx < total_parts:
            prefix = f"[WARMUP CONTEXT {idx}/{total_parts} - Reply ONLY with ACK_CTX]\n"
        else:
            prefix = f"[FINAL CONTEXT {idx}/{total_parts} - Proceed with full task]\n"
        turn_text = prefix + part
        if len(turn_text) > max_turn_chars:
            allowed_part = max(0, max_turn_chars - len(prefix))
            turn_text = prefix + part[:allowed_part]
        turns.append(turn_text)
    return turns
