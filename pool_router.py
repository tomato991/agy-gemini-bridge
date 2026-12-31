#!/usr/bin/env python3
"""Pure-stdlib Multi-Pool Gemini Router for agy-gemini-bridge v3.5.0."""
from __future__ import annotations
import _thread, functools as _ft, json, os, re, sys, time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

DEFAULT_LOCAL_LLM_URL, DEFAULT_LOCAL_LLM_MODEL = "http://127.0.0.1:11435/v1/chat/completions", "Qwen3.5-4B-RLVR-v3.2.2-Soup-Q4_K_M"
OMLX_CHAT_URL = "http://127.0.0.1:9999/v1/chat/completions"
DEFAULT_LOCAL_LLM_MAX_CHARS, DEFAULT_LOCAL_SHORT_QA_MAX_CHARS, DEFAULT_LOCAL_HEALTH_TTL_S = 6000, 3500, 180.0
DEFAULT_GEMINI_URL, DEFAULT_INLINE_PAYLOAD_MAX_BYTES, DEFAULT_REINGEST_MAX_CHARS = "https://gemini.google.com/app", 49152, 6000
DEFAULT_ACCOUNT_COOLDOWN_S, DEFAULT_AUTH_QUARANTINE_S, DEFAULT_UPLOAD_DEGRADED_S, DEFAULT_TIMEOUT_COOLDOWN_S, DEFAULT_LEASE_TTL_S = 900, 3600, 300, 180, 1800.0
DEFAULT_API_KEY_ENV_FALLBACKS = ("AGY_GEMINI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY")
DEFAULT_RESPONSE_CACHE_TTL_S, DEFAULT_RESPONSE_CACHE_MAX_ENTRIES, DEFAULT_HTTP_API_BILLING_COOLDOWN_SECONDS = 3600.0, 64, 21600.0
DEFAULT_M2_MAX_BG_WEB_TABS, DEFAULT_M2_BG_QUEUE_MAX, DEFAULT_LOCAL_DIGEST_MAX_CHARS = 2, 4, 9600
DEFAULT_LOCAL_SMALL_FILE_MAX_BYTES = 8192
LOCAL_FAST_TASK_TYPES = ("everyday", "summarize", "translate", "commit-msg", "boilerplate", "read-digest", "wish-compress")
_SMALL_FILE_LOCAL_TASK_TYPES = frozenset({"digest", "read-digest", "summarize", "log-compress", "wish-compress", "commit-msg"})
_FAST_WEB_TASK_TYPES = frozenset({"digest", "read-digest", "log-compress"})
_BINARY_FILE_EXTS = frozenset(".gz .bz2 .xz .zst .zip .7z .png .jpg .jpeg .webp .gif .avif .mp4 .mov .webm .mp3 .pdf .woff2 .pyc .pyo .so .o .a .dll .exe .bin".split())

_EXPLICIT_LOCAL, _WEB_CHS = frozenset({"local", "local-llm", "qwen3.5-4b"}), frozenset({"browser-harness", "cdp", "ego-browser", "bundle"})
_HEAVY_TASKS, _EXEC_TASKS = frozenset({"architecture", "blind-audit"}), frozenset({"content-draft", "design-canvas", "data-analysis"})
_CASCADE_WEB = (("4 Neon", "XHigh"), ("4 Hydrogen", "High"), ("Pro", "High"), ("Thinking", "High"), ("Fast", "Low"))
_SENSITIVE_QK = frozenset({"key", "api_key", "apikey", "token", "access_token", "secret", "password", "auth", "x-goog-api-key"})
_BILLING_TOKS = ("prepayment credits", "credits are depleted", "credit is depleted", "insufficient credit", "billing disabled", "billing account", "payment required")
_LOCAL_CTX_OVERFLOW_TOKS = ("exceed_context_size", "context_length_exceeded", "maximum context length", "context size", "n_ctx")
_SAFE_KEY_RE, _URL_USER_RE = re.compile(r"^[a-f0-9]{16,128}$"), re.compile(r"(https?://)[^\s/@]+@", re.I)
_URL_QP_RE = re.compile(r"([?&](?:api_?key|key|token|access_token|secret|password|auth|x-goog-api-key)=)[^&\s\"']+", re.I)
_ERR_PFX = ("Error:", "ERROR:", "BridgeError:", "RuntimeError:", "WebRelayError:", "HTTP API error ", "HTTP API request failed")
_OUTCOME_CD = {"auth_missing": ("auth_quarantine_until_ts", float(DEFAULT_AUTH_QUARANTINE_S)), "upload_stall": ("upload_degraded_until_ts", float(DEFAULT_UPLOAD_DEGRADED_S))}
_BLK_CD, _ALL_CD = ("cooldown_until_ts", "auth_quarantine_until_ts"), ("cooldown_until_ts", "auth_quarantine_until_ts", "upload_degraded_until_ts")
_TIER_DEF = {"heavy": ("4 Neon", "XHigh"), "execution": ("4 Neon", "XHigh"), "everyday": ("4 Neon", "XHigh")}
_STAT_LOCK, _STAT_CACHE = _thread.allocate_lock(), {}
_PROBE_LOCKS_GUARD, _PROBE_LOCKS = _thread.allocate_lock(), {}
_BG_DIGEST_LOCK, _BG_WEB_ACTIVE, _BG_DIGEST_INFLIGHT = _thread.allocate_lock(), 0, {}
_BU_MOD = None
_SELF_PID_TICKS: Optional[Tuple[int, Optional[int]]] = None


def _bu():
    global _BU_MOD
    if _BU_MOD is None:
        import _bridge_util
        _BU_MOD = _bridge_util
    return _BU_MOD


def _self_start_ticks() -> Optional[int]:
    global _SELF_PID_TICKS
    pid = os.getpid()
    if _SELF_PID_TICKS is None or _SELF_PID_TICKS[0] != pid:
        _SELF_PID_TICKS = (pid, _bu().proc_start_ticks(pid))
    return _SELF_PID_TICKS[1]
def __getattr__(name: str) -> Any:
    if name == "_loopback_opener":
        return _bu()._loopback_opener
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

@dataclass
class RouteTarget:
    pool: str
    channel: str
    model: str
    thinking: str
    account_url: Optional[str]
    account_index: Optional[int]
    timeout_s: int
    inline_max_bytes: int
    local_llm_url: Optional[str] = None

@dataclass
class ExecutionPlan:
    primary: RouteTarget
    fallbacks: Tuple[RouteTarget, ...]
    attachment_mode: str
    reingest_max_chars: int
    reason: str

class HttpApiBillingError(RuntimeError):
    pass

_s = lambda d, k, df="": str(d.get(k) or df).strip()
_f = lambda d, k, df=0.0: float(d.get(k, df) or 0)
_i = lambda d, k, df=0: int(d.get(k, df) or 0)
_csv = lambda raw: [s for p in (raw.split(",") if isinstance(raw, str) else (raw if isinstance(raw, (list, tuple)) else ())) if (s := str(p).strip())]
_vkey = lambda k: v if _SAFE_KEY_RE.fullmatch(v := (k or "").strip().lower()) else None
def _sha(raw):
    import hashlib
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()
def _read_json(p):
    try:
        with open(p, "r", encoding="utf-8") as fh:
            raw = fh.read()
        return d if (raw.strip() and isinstance(d := json.loads(raw), dict)) else None
    except (OSError, ValueError, TypeError):
        return None
def _read_stat_json(p):
    key = str(p)
    try:
        st = os.stat(key)
        sig = (st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        sig = None
    with _STAT_LOCK:
        if not sig or sig[2] == 0:
            return _STAT_CACHE.pop(key, None) and None
        if (hit := _STAT_CACHE.get(key)) and hit[0] == sig:
            return hit[1]
    data = _read_json(key)
    with _STAT_LOCK:
        if data is None:
            _STAT_CACHE.pop(key, None)
        else:
            if len(_STAT_CACHE) > 256:
                _STAT_CACHE.clear()
            _STAT_CACHE[key] = (sig, data)
    return data
def _with_lock(lp, fn):
    bu = _bu()
    try:
        fh = open(lp, "a+", encoding="utf-8")
    except FileNotFoundError:
        os.makedirs(os.path.dirname(lp) or ".", exist_ok=True)
        fh = open(lp, "a+", encoding="utf-8")
    with fh:
        bu.flock_exclusive(fh.fileno())
        try:
            return fn()
        finally:
            bu.flock_unlock(fh.fileno())
def _save_json(p, data, *, fsync=True, sort_keys=True, indent=2):
    if fsync:
        _bu()._atomic_write_json(p, data, indent=indent, sort_keys=sort_keys, ensure_ascii=True, fsync=True)
        return
    raw = json.dumps(data, indent=indent, sort_keys=sort_keys, ensure_ascii=True).encode("utf-8")
    p_s = str(p)
    tmp = f"{p_s}.tmp.{os.getpid()}.{_thread.get_ident()}"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileNotFoundError:
        os.makedirs(os.path.dirname(p_s) or ".", exist_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        mv, pos, n = memoryview(raw), 0, len(raw)
        while pos < n:
            pos += os.write(fd, mv[pos:])
    finally:
        os.close(fd)
    os.replace(tmp, p_s)
    with _STAT_LOCK:
        _STAT_CACHE.pop(str(p), None)
def _cache_file(ek, fn, bdir=None, cpath=""):
    ov = os.environ.get(ek)
    if ov and (ovs := ov.strip()):
        return ovs
    if cpath:
        return os.path.expanduser(cpath)
    if bdir is not None:
        return os.path.join(str(bdir), fn)
    home = os.environ.get("HOME") or os.path.expanduser("~")
    return f"{home}/.cache/agy-gemini-bridge/{fn}" if os.sep == "/" else os.path.join(home, ".cache", "agy-gemini-bridge", fn)
def _models_url(u):
    s = (u or DEFAULT_LOCAL_LLM_URL).strip().rstrip("/")
    return (s[:-20] + "/v1/models") if s.endswith("/v1/chat/completions") else (s + ("/models" if s.endswith("/v1") else "/v1/models"))
def _health_url_key(u):
    s = _scrub_url_credentials(str(u or DEFAULT_LOCAL_LLM_URL).strip()).rstrip("/")
    return s or DEFAULT_LOCAL_LLM_URL
def _clean_health_entry(rec):
    return {k: v for k, v in rec.items() if k != "by_url"}
def _health_entry_fresh(rec, now, ttl_override=None):
    if not isinstance(rec, dict):
        return False, 0.0
    try:
        checked = float(rec.get("checked_at", 0.0))
        d = now - checked
        eff_ttl = max(0.0, float(ttl_override)) if ttl_override is not None else max(0.0, float(rec.get("ttl_s") or DEFAULT_LOCAL_HEALTH_TTL_S))
        exp = rec.get("expires_at")
        ok = (0.0 <= d <= eff_ttl) and (exp is None or now <= float(exp))
        return ok, d
    except (TypeError, ValueError):
        return False, 0.0
def _lookup_health_entry(raw, nu):
    if not isinstance(raw, dict):
        return None
    if (ru := _s(raw, "llm_url")) and _health_url_key(ru) == nu:
        return _clean_health_entry(raw)
    by_url = raw.get("by_url")
    if isinstance(by_url, dict):
        hit = by_url.get(nu)
        if isinstance(hit, dict):
            return _clean_health_entry(hit)
    return None
def _probe_singleflight_lock(cp, nu):
    k = (str(cp), str(nu))
    with _PROBE_LOCKS_GUARD:
        lk = _PROBE_LOCKS.get(k)
        if lk is None:
            if len(_PROBE_LOCKS) > 64:
                for ek in [k2 for k2, v in _PROBE_LOCKS.items() if not v.locked()]:
                    _PROBE_LOCKS.pop(ek, None)
            lk = _thread.allocate_lock()
            _PROBE_LOCKS[k] = lk
        return lk
def _hrec(nu, ok, rsn, ttl, models):
    ts = time.time()
    clean_u = _health_url_key(nu)
    return {"healthy": ok, "llm_url": clean_u, "models_url": _models_url(clean_u), "checked_at": ts, "expires_at": ts + ttl, "ttl_s": ttl, "reason": rsn, "models": models}
def _write_health(cp, rec, t0=None):
    def _commit():
        nu = _health_url_key(_s(rec, "llm_url"))
        clean_rec = _clean_health_entry(rec)
        disk = _read_json(cp)
        by_url = {}
        if isinstance(disk, dict):
            if isinstance(disk.get("by_url"), dict):
                for k, v in disk["by_url"].items():
                    if isinstance(v, dict) and k:
                        by_url[_health_url_key(k)] = _clean_health_entry(v)
            if (du := _s(disk, "llm_url")):
                dk = _health_url_key(du)
                by_url[dk] = _clean_health_entry(disk)
            prev = by_url.get(nu)
            if t0 is not None and isinstance(prev, dict):
                try:
                    if _f(prev, "checked_at") > t0:
                        return prev
                except (TypeError, ValueError):
                    pass
        by_url[nu] = clean_rec
        if len(by_url) > 8:
            keep = sorted(by_url.items(), key=lambda kv: _f(kv[1], "checked_at"), reverse=True)[:8]
            by_url = dict(keep)
        top_rec = clean_rec
        # Never let a failed probe against the default :11435 endpoint clobber
        # a different, still-fresh healthy endpoint (e.g. macOS loopback oMLX :9999).
        if (not clean_rec.get("healthy")) and nu == _health_url_key(DEFAULT_LOCAL_LLM_URL) and isinstance(disk, dict):
            dk = _health_url_key(_s(disk, "llm_url")) if _s(disk, "llm_url") else ""
            if dk and dk != nu and bool(disk.get("healthy")):
                fresh, _ = _health_entry_fresh(disk, time.time())
                if fresh:
                    top_rec = _clean_health_entry(disk)
        _save_json(cp, {**top_rec, "by_url": by_url})
        return None
    try:
        return _with_lock(os.path.join(os.path.dirname(cp) or ".", ".local_llm_health.lock"), _commit)
    except OSError:
        return None

def probe_local_llm_with_fallbacks(primary_url=DEFAULT_LOCAL_LLM_URL, *, fallback_urls=None, api_key_env=None, api_key=None, ttl_s=DEFAULT_LOCAL_HEALTH_TTL_S, allow_live_probe=True, probe_timeout_s=0.5, cache_dir=None):
    if not fallback_urls:
        cands = [str(primary_url or "").strip().rstrip("/") or DEFAULT_LOCAL_LLM_URL]
    else:
        cands = list(dict.fromkeys(u for r in [primary_url, *fallback_urls] if (u := str(r or "").strip().rstrip("/")))) or [DEFAULT_LOCAL_LLM_URL]
    last, atts = {"healthy": False, "llm_url": cands[0], "reason": "unreachable"}, []
    for idx, cand in enumerate(cands):
        ok, info = probe_local_llm_cached(cand, ttl_s=ttl_s, allow_live_probe=allow_live_probe, probe_timeout_s=probe_timeout_s, cache_dir=cache_dir, api_key_env=api_key_env, api_key=api_key)
        atts.append({"llm_url": cand, "healthy": ok, "reason": info.get("reason")})
        last = info
        if ok:
            return True, {**last, "fallback_index": idx, "attempts": atts}
    return False, {**last, "attempts": atts}

def probe_local_llm_cached(llm_url=DEFAULT_LOCAL_LLM_URL, *, ttl_s=DEFAULT_LOCAL_HEALTH_TTL_S, allow_live_probe=True, probe_timeout_s=0.5, cache_dir=None, api_key_env=None, api_key=None, force_probe=False, write_cache=True):
    cp, now, nu, ttl = _cache_file("AGY_BRIDGE_LOCAL_HEALTH_CACHE", "local_llm_health.json", cache_dir), time.time(), (llm_url or DEFAULT_LOCAL_LLM_URL).strip().rstrip("/"), max(0.0, float(ttl_s))
    nu_key = _health_url_key(nu)
    if not force_probe and (hit := _lookup_health_entry(_read_stat_json(cp), nu_key)) is not None:
        fresh, d = _health_entry_fresh(hit, now, ttl_override=ttl)
        if fresh:
            return bool(hit.get("healthy")), {**hit, "cached": True, "age_s": round(max(0.0, d), 4), "cache_path": cp}
    if not allow_live_probe:
        return False, {"healthy": False, "cached": False, "llm_url": nu_key, "reason": "cache_stale_live_probe_disabled", "cache_path": cp}
    import urllib.error, urllib.request
    with _probe_singleflight_lock(cp, nu_key):
        if not force_probe and (hit2 := _lookup_health_entry(_read_stat_json(cp), nu_key)) is not None:
            fresh2, d2 = _health_entry_fresh(hit2, time.time(), ttl_override=ttl)
            if fresh2:
                return bool(hit2.get("healthy")), {**hit2, "cached": True, "age_s": round(max(0.0, d2), 4), "cache_path": cp}
        ok, rsn, models, t0 = False, "unreachable", [], time.time()
        req = urllib.request.Request(_models_url(nu), headers=_bu().build_local_llm_headers(api_key_env, api_key=api_key, content_type_json=False, llm_url=nu), method="GET")
        try:
            if nu == OMLX_CHAT_URL:
                # Never follow a redirect from an auto-detected local port.
                class _NoRedirect(urllib.request.HTTPRedirectHandler):
                    def redirect_request(self, *args):
                        return None
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
            else:
                opener = (globals().get("_loopback_opener") or _bu()._loopback_opener)()
            with opener.open(req, timeout=float(probe_timeout_s)) as resp:
                ok, rsn = 200 <= (st := int(getattr(resp, "status", 200))) < 300, ("ok" if 200 <= st < 300 else f"http_{st}")
                try:
                    body = resp.read(262144) if nu == OMLX_CHAT_URL else resp.read()
                    if isinstance(p := json.loads(body.decode("utf-8", errors="replace") or "{}"), dict) and isinstance(p.get("data"), list):
                        models = [it["id"].strip() for it in p["data"] if isinstance(it, dict) and isinstance(it.get("id"), str) and it["id"].strip()]
                except ValueError:
                    pass
        except urllib.error.HTTPError as exc:
            rsn = f"http_{exc.code}"
        except Exception as exc:
            rsn = f"probe_error:{type(exc).__name__}"
        if nu == OMLX_CHAT_URL and ok and not models:
            ok, rsn = False, "no_openai_models"
        rec = _hrec(nu_key, ok, rsn, ttl, models)
        if write_cache and isinstance(fr := _write_health(cp, rec, t0), dict) and _health_url_key(_s(fr, "llm_url")) in (nu_key, ""):
            return bool(fr.get("healthy")), {**fr, "cached": True, "age_s": round(max(0.0, time.time() - _f(fr, "checked_at")), 4), "cache_path": cp}
        return ok, {**rec, "cached": False, "age_s": 0.0, "cache_path": cp}

def _ego_executable(env):
    """Match the relay's explicit binary, PATH, then ~/.local/bin lookup without launching it."""
    import shutil
    override = str(env.get("AGY_BRIDGE_EGO_BROWSER") or "").strip()
    binary = override or shutil.which("ego-browser", path=env.get("PATH", ""))
    path = Path(binary).expanduser() if binary else Path(env.get("HOME") or Path.home()) / ".local/bin/ego-browser"
    return path.is_file() and os.access(path, os.X_OK)

def detect_host_capability_profile(platform_name=None, *, cfg=None, env=None, port_probe=None,
                                   models_probe=None, ego_probe=None, allow_live_probe=True, write_cache=False):
    """Discover defaults without rewriting guard.json. A listening port alone is not an LLM."""
    platform = str(platform_name or sys.platform).lower()
    mac = platform in ("darwin", "macos")
    c, se = dict(cfg or {}), os.environ if env is None else env
    defaults = c.get("_host_local_defaults")
    if mac and isinstance(defaults, dict):
        for key in ("local_llm_url", "local_llm_model", "local_llm_fallback_urls"):
            if key in defaults and c.get(key) == defaults[key]:
                c.pop(key, None)
    url = str(se.get("AGY_BRIDGE_LLM_URL") or c.get("local_llm_url") or "").strip()
    model = str(se.get("AGY_BRIDGE_LLM_MODEL") or c.get("local_llm_model") or "").strip()
    fallbacks = c.get("local_llm_fallback_urls")
    source = "explicit" if url else "default"
    if (mac and not url and not c.get("local_llm_api_key_env") and c.get("local_llm_auto", True)
            and _bu()._env_flag(se, "AGY_BRIDGE_LOCAL_LLM_AUTO") is not False):
        try:
            port_open = not allow_live_probe or (port_probe or _bu()._probe_tcp_loopback)(9999)
            if port_open:
                if models_probe:
                    models = models_probe(OMLX_CHAT_URL)
                else:
                    ok, info = probe_local_llm_cached(
                        OMLX_CHAT_URL, allow_live_probe=allow_live_probe, probe_timeout_s=1.0,
                        ttl_s=c.get("local_llm_health_ttl_s") or DEFAULT_LOCAL_HEALTH_TTL_S,
                        force_probe=allow_live_probe and not write_cache, write_cache=write_cache)
                    models = info.get("models") if ok else []
                # Don't send prompts to an embedding-only service or an unrelated HTTP listener.
                usable = [m for m in (models or []) if isinstance(m, str) and m.strip()
                          and not re.search("embed|rerank", m, re.I)] if isinstance(models, (list, tuple)) else []
                if usable and (not model or model in usable):
                    url, model, source = OMLX_CHAT_URL, model or usable[0], "omlx"
                    if fallbacks is None:
                        fallbacks = [DEFAULT_LOCAL_LLM_URL]
        except (OSError, ValueError, TypeError):
            pass
    no_launch = (_bu()._env_flag(se, "AGY_BRIDGE_NO_LAUNCH") is True or
                 _bu().normalize_browser_policy(se.get("AGY_BRIDGE_BROWSER_POLICY") or c.get("browser_policy")) == "existing-only"
                 or c.get("reuse_existing_only") or c.get("reuse_existing") or c.get("no_launch"))
    browsers = ["browser-harness", "cdp"]
    auto_channel = "auto"  # Retain normal harness/CDP capability and permission checks.
    if mac and not no_launch and not c.get("authorization_required"):
        try:
            ego_available = ego_probe() if ego_probe is not None else _ego_executable(se)
            if ego_available:
                browsers.insert(0, "ego-browser")
                auto_channel = "ego-browser"
        except OSError:
            pass
    preferred = se.get("AGY_BRIDGE_BROWSER_CHANNEL") or c.get("browser_channel")
    if preferred in browsers:
        browsers.remove(preferred)
        browsers.insert(0, preferred)
        auto_channel = preferred
    return {"platform": platform, "macos_alignment_only": mac,
            "metrics_scope": "macos_alignment_only" if mac else platform,
            "preferred_browser": browsers[0], "browser_order": browsers, "auto_channel": auto_channel,
            "local_llm_url": url or DEFAULT_LOCAL_LLM_URL, "local_llm_source": source,
            "local_llm_model": model or DEFAULT_LOCAL_LLM_MODEL,
            "local_llm_api_key_env": str(c.get("local_llm_api_key_env") or "").strip(),
            "local_llm_fallback_urls": _bu()._dedup_strs(fallbacks) if isinstance(fallbacks, (list, tuple)) else []}

def mark_local_llm_unhealthy(llm_url=DEFAULT_LOCAL_LLM_URL, *, reason="error", ttl_s=DEFAULT_LOCAL_HEALTH_TTL_S, cache_dir=None):
    _write_health(_cache_file("AGY_BRIDGE_LOCAL_HEALTH_CACHE", "local_llm_health.json", cache_dir), _hrec((llm_url or DEFAULT_LOCAL_LLM_URL).strip().rstrip("/"), False, str(reason or "error"), max(0.0, float(ttl_s)), []))

def _is_small_text_file(raw_path, max_bytes=DEFAULT_LOCAL_SMALL_FILE_MAX_BYTES, project=None):
    try:
        p = Path(str(raw_path)).expanduser()
        if not p.is_absolute() and project:
            p = Path(str(project)).expanduser() / p
        if not p.is_file():
            return False, "has_files"
        sz = int(p.stat().st_size)
        if sz > int(max_bytes):
            return False, f"file_too_large:{sz}>{int(max_bytes)}"
        if p.suffix.lower() in _BINARY_FILE_EXTS:
            return False, "binary_file"
        raw = p.read_bytes()[: int(max_bytes)]
        if b"\x00" in raw:
            return False, "binary_file"
        raw.decode("utf-8")
        return True, "ok"
    except (OSError, UnicodeDecodeError, ValueError):
        return False, "binary_file"

def is_local_llm_context_overflow(status_code: Optional[int], detail: str = "") -> bool:
    if status_code is not None:
        try:
            if int(status_code) != 400:
                return False
        except (TypeError, ValueError):
            return False
    low = str(detail or "").lower()
    return bool(low) and any(t in low for t in _LOCAL_CTX_OVERFLOW_TOKS)

def is_local_llm_eligible(prompt, *, task_type="research", files=None, diff=False, has_attachments=False, total_attachment_bytes=0, explicit_model=None, cfg=None, project=None):
    c = cfg or {}
    em = explicit_model.strip().lower() if type(explicit_model) is str else (str(explicit_model).strip().lower() if explicit_model else "")
    if em:
        lm_v = c.get("local_llm_model")
        lm = (lm_v.strip().lower() if type(lm_v) is str else str(lm_v or DEFAULT_LOCAL_LLM_MODEL).strip().lower()) or DEFAULT_LOCAL_LLM_MODEL.lower()
        exp = em in _EXPLICIT_LOCAL or em == lm
        if not exp:
            return False, f"explicit_non_local_model:{explicit_model}"
    else:
        exp = False
    if diff:
        return False, "has_diff"
    if has_attachments or (total_attachment_bytes and int(total_attachment_bytes) > 0):
        return False, "has_attachments"
    ptxt = prompt or ""
    n_txt = len(ptxt)
    mx = int(c.get("local_llm_max_chars", DEFAULT_LOCAL_LLM_MAX_CHARS) or 0)
    if n_txt > mx:
        return False, f"prompt_too_long:{n_txt}>{mx}"
    if ptxt:
        est_tokens = max(n_txt // 4, int(len(ptxt.encode("utf-8")) * 0.35))
        max_in_tok = int(c.get("local_llm_max_input_tokens", 1800) or 1800)
        if est_tokens > max_in_tok:
            return False, "prompt_tokens_exceed_local_ctx"
    if not exp and not c.get("local_llm_auto", True):
        return False, "local_llm_auto_disabled"
    tn = task_type.strip().lower() if type(task_type) is str else ((str(task_type or "research").strip().lower()) or "research")
    triage_only = bool(c.get("local_4b_triage_only", False))
    _w11_triage_types = frozenset({"log-compress", "triage", "extract", "wish-compress"})
    if not exp and tn in _HEAVY_TASKS:
        return False, f"heavy_task_rejected:{tn}"
    if files:
        if triage_only and (not exp):
            return False, "local_4b_triage_only_rejects_code_files"
        fl = [files] if isinstance(files, (str, os.PathLike)) else list(files)
        if len(fl) != 1 or (not exp and tn not in _SMALL_FILE_LOCAL_TASK_TYPES):
            return False, "has_files"
        sf_max = int(c.get("local_llm_small_file_max_bytes", DEFAULT_LOCAL_SMALL_FILE_MAX_BYTES) or DEFAULT_LOCAL_SMALL_FILE_MAX_BYTES)
        f_ok, f_rsn = _is_small_text_file(fl[0], max_bytes=sf_max, project=project)
        if not f_ok:
            return False, f_rsn
        return True, ("explicit_local_model" if exp else f"local_small_file:{tn}")
    if triage_only and (not exp):
        if tn in _w11_triage_types:
            return True, f"local_4b_triage:{tn}"
        return False, f"local_4b_triage_only_task:{tn}"
    if exp or tn in LOCAL_FAST_TASK_TYPES or tn in _FAST_WEB_TASK_TYPES:
        return True, ("explicit_local_model" if exp else f"local_fast_task:{tn}")
    if tn == "research":
        sq = int(c.get("local_llm_short_qa_max_chars", DEFAULT_LOCAL_SHORT_QA_MAX_CHARS) or 0)
        return (True, "short_research_qa") if n_txt <= sq else (False, f"research_exceeds_short_qa:{n_txt}>{sq}")
    return False, f"task_type_not_local:{tn}"


def is_web_circuit_breaker_open_fast(bridge_root: Optional[Union[str, Path]]) -> bool:
    """Return True if 00_STATE/web_circuit_breaker.json currently has an active open breaker."""
    if bridge_root is None:
        return False
    bp = os.path.join(str(bridge_root), "00_STATE", "web_circuit_breaker.json")
    data = _read_stat_json(bp)
    if not isinstance(data, dict):
        return False
    until_ts = data.get("open_until_ts") or data.get("until_ts") or 0.0
    try:
        return float(until_ts) > time.time()
    except (TypeError, ValueError):
        return False

def resolve_account_urls(cfg=None):
    c = cfg or {}
    raw_urls, raw_idxs = c.get("gemini_account_urls"), c.get("gemini_account_indices")
    if not raw_urls and not raw_idxs:
        return [(None, DEFAULT_GEMINI_URL)]
    res, seen, ex = [], set(), _bu()._extract_account_index
    for raw in _csv(raw_urls):
        if (u := raw.rstrip("/")) and u not in seen:
            seen.add(u)
            res.append((ex(u), u))
    for ri in _csv(raw_idxs):
        try:
            if (idx := int(ri)) >= 0 and (u := f"https://gemini.google.com/u/{idx}/app") not in seen:
                seen.add(u)
                res.append((idx, u))
        except (TypeError, ValueError):
            pass
    return res or [(None, DEFAULT_GEMINI_URL)]

def _acct_def(idx, url):
    return {
        "account_index": idx, "account_url": url, "last_outcome": "none", "leases": {}, "model_cooldowns": {},
        "active_leases": 0, "active_heavy_leases": 0, "total_leases": 0, "total_successes": 0, "total_errors": 0, "consecutive_errors": 0,
        "cooldown_until_ts": 0.0, "auth_quarantine_until_ts": 0.0, "upload_degraded_until_ts": 0.0, "last_outcome_ts": 0.0,
    }
def _recount(e):
    ls = e["leases"]
    e["active_leases"], e["active_heavy_leases"] = len(ls), sum(1 for v in ls.values() if isinstance(v, dict) and v.get("heavy"))
    return e["active_leases"], e["active_heavy_leases"]
def _reap(e, now, ttl=DEFAULT_LEASE_TTL_S):
    dirty, alive = False, _bu().pid_alive_exact
    self_pid, self_ticks = os.getpid(), _self_start_ticks()
    if isinstance(ls := e.get("leases"), dict):
        if ls:
            prev = (e.get("active_leases"), e.get("active_heavy_leases"))
            dead = [
                k for k, v in ls.items()
                if not isinstance(v, dict)
                or float(v.get("ts") or 0) <= 0
                or max(0.0, now - float(v["ts"])) >= ttl
                or (
                    type(p := v.get("pid")) is int
                    and p > 0
                    and not (p == self_pid and v.get("start_ticks") == self_ticks)
                    and not alive(p, v.get("start_ticks"))
                )
            ]
            for k in dead:
                ls.pop(k, None)
            dirty = (_recount(e) != prev) or bool(dead)
        elif e.get("active_leases") or e.get("active_heavy_leases"):
            e["active_leases"], e["active_heavy_leases"], dirty = 0, 0, True
    else:
        e["leases"], e["active_leases"], e["active_heavy_leases"], dirty = {}, 0, 0, True
    if isinstance(mc := e.get("model_cooldowns"), dict):
        if mc:
            exp = [mk for mk, mv in mc.items() if float(mv or 0) <= now]
            for k in exp:
                mc.pop(k, None)
            dirty = dirty or bool(exp)
    elif mc is not None:
        e["model_cooldowns"], dirty = {}, True
    return dirty
def _acct_lock(br, fn, fsync=True):
    sdir = f"{br}/00_STATE" if os.sep == "/" else os.path.join(str(br), "00_STATE")
    sp = f"{sdir}/account_pool_state.json" if os.sep == "/" else os.path.join(sdir, "account_pool_state.json")
    lp = f"{sdir}/.account_pool.lock" if os.sep == "/" else os.path.join(sdir, ".account_pool.lock")
    def _run():
        raw = _read_json(sp)
        st = raw if (raw and isinstance(raw.get("accounts"), dict)) else {"version": 1, "updated_at": 0.0, "accounts": {}}
        res, dirty = fn(st)
        if dirty:
            st["updated_at"] = time.time()
            # INV-10: Ephemeral PID+start_ticks leases skip fsync for speed; 0-byte/truncated tears recover to {}.
            _save_json(sp, st, fsync=fsync, sort_keys=fsync, indent=(2 if fsync else None))
        return res
    return _with_lock(lp, _run)
def _rank_accts(cands, accts, now, excl, mn, has_att, max_t=4, max_h=2, is_heavy=False):
    clean, deg = [], []
    for oidx, (idx, url) in enumerate(cands):
        if excl and url in excl:
            continue
        r = accts.get(url)
        if not isinstance(r, dict):
            clean.append(((0, 0, 0, 0, oidx), idx, url))
        else:
            if float(r.get("cooldown_until_ts") or 0) > now or float(r.get("auth_quarantine_until_ts") or 0) > now:
                continue
            if mn and isinstance(mc := r.get("model_cooldowns"), dict) and float(mc.get(mn) or 0) > now:
                continue
            a, h = int(r.get("active_leases") or 0), int(r.get("active_heavy_leases") or 0)
            row = ((int(a >= max_t or (is_heavy and h >= max_h)), a, h, int(r.get("total_leases") or 0), oidx), idx, url)
            (deg if (has_att and float(r.get("upload_degraded_until_ts") or 0) > now) else clean).append(row)
    return clean or deg

def acquire_web_account_lease(bridge_root, *, is_heavy=False, has_attachments=False, model=None, cfg=None, exclude_urls=()):
    c, cands = cfg or {}, resolve_account_urls(cfg)
    excl = {str(u).strip().rstrip("/") for u in exclude_urls if str(u).strip()} if exclude_urls else set()
    if bridge_root is None:
        return next(({"account_index": i, "account_url": u, "lease_id": f"ephemeral_{os.urandom(4).hex()}"} for i, u in cands if u not in excl), None)
    raw_mt, raw_mh = c.get("per_account_max_tabs"), c.get("per_account_max_heavy_tabs")
    mt = int((raw_mt if raw_mt is not None else c.get("max_parallel_tabs", 4)) or 0)
    mh = int((raw_mh if raw_mh is not None else c.get("max_heavy_tabs", 2)) or 0)
    ttl = max(1.0, float(c.get("account_lease_ttl_s", DEFAULT_LEASE_TTL_S) or 0))
    mn = model.strip().lower() if type(model) is str else (str(model).strip().lower() if model else "")
    def _mut(st):
        now, accts = time.time(), st.setdefault("accounts", {})
        reaped = any(_reap(e, now, ttl) for e in accts.values() if isinstance(e, dict))
        for idx, url in cands:
            if (not excl or url not in excl) and not isinstance(accts.get(url), dict):
                accts[url] = _acct_def(idx, url)
        if not (pool := _rank_accts(cands, accts, now, excl, mn, has_attachments, mt, mh, is_heavy)):
            return None, reaped
        _, c_idx, c_url = pool[0] if len(pool) == 1 else min(pool, key=lambda it: it[0])
        ch = accts.get(c_url)
        if not isinstance(ch, dict):
            ch = accts[c_url] = _acct_def(c_idx, c_url)
        ch["account_index"], ch["account_url"], pid, lid = c_idx, c_url, os.getpid(), f"lease_{int(now * 1000)}_{os.urandom(4).hex()}"
        ls = ch.get("leases")
        if not isinstance(ls, dict):
            ls = ch["leases"] = {}
        ls[lid] = {"pid": pid, "start_ticks": _self_start_ticks(), "ts": now, "heavy": bool(is_heavy)}
        _recount(ch)
        ch["total_leases"] = int(ch.get("total_leases") or 0) + 1
        return {"account_index": c_idx, "account_url": c_url, "lease_id": lid}, True
    try:
        return _acct_lock(bridge_root, _mut, False)
    except OSError:
        return next(({"account_index": i, "account_url": u, "lease_id": f"fallback_{os.urandom(4).hex()}"} for i, u in cands if u not in excl), None)

def release_web_account_lease(bridge_root, account_url, *, is_heavy=False, lease_id=None):
    lid = str(lease_id).strip() if lease_id is not None else ""
    if bridge_root is None or not account_url or (lease_id is not None and (not lid or lid.startswith(("fallback_", "ephemeral_")))):
        return
    nu = account_url.strip().rstrip("/")
    def _mut(st):
        if not isinstance(e := (st.get("accounts") or {}).get(nu) if isinstance(st.get("accounts"), dict) else None, dict):
            return None, False
        if isinstance(ls := e.get("leases"), dict) and (lid in ls if lease_id is not None else bool(ls)):
            k = lid if lease_id is not None else min(ls, key=lambda x: (bool(ls[x].get("heavy")) != bool(is_heavy), _f(ls[x], "ts")) if isinstance(ls[x], dict) else (True, 0.0))
            ls.pop(k, None)
            _recount(e)
            return None, True
        if lease_id is not None:
            return None, False
        e["active_leases"] = max(0, _i(e, "active_leases") - 1)
        if is_heavy:
            e["active_heavy_leases"] = max(0, _i(e, "active_heavy_leases") - 1)
        return None, True
    try:
        _acct_lock(bridge_root, _mut, False)
    except OSError:
        pass

def record_account_outcome(bridge_root, account_url, *, outcome="ok", model=None, cooldown_s=None, cfg=None, leased=None):
    c, nu = cfg or {}, (account_url or DEFAULT_GEMINI_URL).strip().rstrip("/")
    idx, now, on, mn = _bu()._extract_account_index(nu), time.time(), (outcome or "ok").strip().lower(), (model or "").strip().lower()
    def _apply(e):
        if leased is False or (leased is None and not e.get("active_leases") and not e.get("leases")):
            e["total_leases"] = _i(e, "total_leases") + 1
        if on == "ok":
            e["consecutive_errors"], e["total_successes"] = 0, _i(e, "total_successes") + 1
            for k in _ALL_CD:
                e[k] = 0.0
            if mn and isinstance(e.get("model_cooldowns"), dict):
                e["model_cooldowns"].pop(mn, None)
            elif not mn:
                e["model_cooldowns"] = {}
        else:
            e["consecutive_errors"], e["total_errors"] = (errs := _i(e, "consecutive_errors") + 1), _i(e, "total_errors") + 1
            if on == "rate_limit" and mn:
                mc = e["model_cooldowns"] if isinstance(e.get("model_cooldowns"), dict) else {}
                e["model_cooldowns"], mc[mn] = mc, max(_f(mc, mn), now + float(cooldown_s if cooldown_s is not None else _f(c, "account_rate_limit_cooldown_s", DEFAULT_ACCOUNT_COOLDOWN_S)))
            elif on == "rate_limit" or on in _OUTCOME_CD or (on == "timeout" and errs >= 2):
                f, df = ("cooldown_until_ts", _f(c, "account_rate_limit_cooldown_s", DEFAULT_ACCOUNT_COOLDOWN_S)) if on == "rate_limit" else _OUTCOME_CD.get(on, ("cooldown_until_ts", float(DEFAULT_TIMEOUT_COOLDOWN_S)))
                e[f] = max(_f(e, f), now + float(cooldown_s if cooldown_s is not None else df))
        e["last_outcome"], e["last_outcome_ts"] = on, now
        return dict(e)
    if bridge_root is None:
        return _apply(_acct_def(idx, nu))
    try:
        return _acct_lock(bridge_root, lambda s: (_apply(s.setdefault("accounts", {}).setdefault(nu, _acct_def(idx, nu))), True), True)
    except OSError:
        return _apply(_acct_def(idx, nu))

def get_account_pool_status(bridge_root, *, cfg=None):
    c, cands, now = cfg or {}, resolve_account_urls(cfg), time.time()
    ttl = max(1.0, _f(c, "account_lease_ttl_s", DEFAULT_LEASE_TTL_S))
    disk = _read_stat_json(f"{bridge_root}/00_STATE/account_pool_state.json" if os.sep == "/" else os.path.join(str(bridge_root), "00_STATE", "account_pool_state.json")) if bridge_root is not None else None
    raw_a = disk.get("accounts", {}) if (isinstance(disk, dict) and isinstance(disk.get("accounts"), dict)) else {}
    rows, hn, ta, th = [], 0, 0, 0
    for idx, url in cands:
        e = dict(saved) if isinstance(saved := raw_a.get(url), dict) else _acct_def(idx, url)
        for k in ("leases", "model_cooldowns"):
            if isinstance(e.get(k), dict) and e[k]:
                e[k] = dict(e[k])
        if e.get("leases") or e.get("model_cooldowns") or not isinstance(e.get("leases"), dict):
            _reap(e, now, ttl)
        cd, au, up = (round(max(0.0, _f(e, k) - now), 1) for k in _ALL_CD)
        st = "auth_quarantined" if au > 0 else ("cooldown" if cd > 0 else ("upload_degraded" if up > 0 else "healthy"))
        hn, ta, th = hn + int(st in ("healthy", "upload_degraded")), ta + _i(e, "active_leases"), th + _i(e, "active_heavy_leases")
        e.update({"status": st, "cooldown_remaining_s": cd, "auth_quarantine_remaining_s": au, "upload_degraded_remaining_s": up, **{k: _i(e, k) for k in ("total_leases", "total_successes", "total_errors")}})
        rows.append(e)
    return {"total_accounts": len(rows), "healthy_accounts": hn, "active_leases": ta, "active_heavy_leases": th, "accounts": rows}

@_ft.lru_cache(maxsize=64)
def _scrub_url_credentials(url):
    if not (raw := (url or "").strip()):
        return ""
    import urllib.parse
    try:
        if (p := urllib.parse.urlsplit(raw)).scheme and p.netloc:
            host = f"[{p.hostname}]" if (p.hostname and ":" in p.hostname and not p.hostname.startswith("[")) else (p.hostname or "")
            q = [(k, v) for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True) if k.strip().lower() not in _SENSITIVE_QK]
            return urllib.parse.urlunsplit((p.scheme, f"{host}:{p.port}" if p.port is not None else host, p.path, urllib.parse.urlencode(q), p.fragment))
    except Exception:
        pass
    return _URL_QP_RE.sub("", _URL_USER_RE.sub(r"\1", raw)).rstrip("?&")

def is_http_api_billing_error(status_code, detail=""):
    try:
        if status_code is not None and int(status_code) == 402:
            return True
    except (TypeError, ValueError):
        pass
    low = str(detail or "").lower()
    return bool(low) and ("http api error 402" in low or '"code": 402' in low or '"code":402' in low or any(t in low for t in _BILLING_TOKS))

_key_fp = lambda k: _sha(s)[:12] if (s := (k or "").strip()) else ""
_billing_path = lambda cfg=None: _cache_file("AGY_BRIDGE_HTTP_API_STATE", "http_api_billing_state.json", cpath=_s(cfg or {}, "api_pool_billing_state_path"))

def get_http_api_billing_cooldown(cfg=None, *, api_key="", now_ts=None):
    if (data := _read_stat_json(_billing_path(cfg))) is None:
        return False, 0.0, 0.0
    try:
        if (ut := _f(data, "cooldown_until_ts")) > (now := time.time() if now_ts is None else float(now_ts)):
            if (sfp := _s(data, "key_fingerprint")) and (cfp := _key_fp(api_key)) and sfp != cfp:
                clear_http_api_billing_cooldown(cfg)
                return False, 0.0, 0.0
            return True, max(0.0, ut - now), ut
    except (TypeError, ValueError):
        pass
    return False, 0.0, 0.0

def trip_http_api_billing_cooldown(cfg=None, *, api_key="", detail="", status_code=402):
    raw_cd = os.environ.get("AGY_BRIDGE_API_BILLING_COOLDOWN_S", "").strip() or (cfg or {}).get("api_pool_billing_cooldown_seconds")
    try:
        cd = DEFAULT_HTTP_API_BILLING_COOLDOWN_SECONDS if (raw_cd is None or raw_cd == "") else max(0.0, float(raw_cd))
    except (TypeError, ValueError):
        cd = DEFAULT_HTTP_API_BILLING_COOLDOWN_SECONDS
    if cd <= 0.0:
        return 0.0
    now, path = time.time(), _billing_path(cfg)
    try:
        _save_json(path, {"status_code": int(status_code), "tripped_at_ts": round(now, 3), "cooldown_until_ts": round(now + cd, 3), "cooldown_seconds": round(cd, 1), "key_fingerprint": _key_fp(api_key), "reason": _redact_error_text(str(detail or ""), api_key)[:240]})
    except Exception:
        pass
    return now + cd

def clear_http_api_billing_cooldown(cfg=None):
    Path(p := _billing_path(cfg)).unlink(missing_ok=True)
    with _STAT_LOCK:
        _STAT_CACHE.pop(p, None)

def check_http_api_available(cfg=None):
    c = cfg or {}
    enabled = bool(c.get("api_pool_enabled"))
    p_env = str(c.get("api_pool_key_env") or "AGY_GEMINI_API_KEY").strip() or "AGY_GEMINI_API_KEY"
    fb_raw = c.get("api_pool_key_env_fallbacks")
    if fb_raw is None and p_env == "AGY_GEMINI_API_KEY":
        cands = list(DEFAULT_API_KEY_ENV_FALLBACKS)
    else:
        cands = list(dict.fromkeys(e for e in [p_env, *(_csv(fb_raw) or list(DEFAULT_API_KEY_ENV_FALLBACKS))] if e))
    res_env, res_val = p_env, ""
    for e in cands:
        if (v := os.environ.get(e, "").strip()):
            res_env, res_val = e, v
            break
    model = str(c.get("api_pool_model") or "gemini-2.5-pro").strip() or "gemini-2.5-pro"
    raw_u = str(c.get("api_pool_base_url") or "").strip() or ("https://generativelanguage.googleapis.com/v1beta" if model.lower().startswith("gemini") else "")
    ba, br, bu = get_http_api_billing_cooldown(c, api_key=res_val) if (enabled and res_val) else (False, 0.0, 0.0)
    avail = enabled and bool(res_val) and not ba
    rsn = "ready" if avail else ("api_pool_disabled" if not enabled else (f"missing_env:{','.join(cands)}" if not res_val else f"billing_cooldown_402:{int(round(br))}s"))
    return avail, {"available": avail, "enabled": enabled, "key_env": res_env, "checked_envs": cands, "key_present": bool(res_val), "base_url": _scrub_url_credentials(raw_u) if raw_u else "", "model": model, "reason": rsn, "billing_cooldown_remaining_s": round(br, 1) if ba else 0.0, "billing_cooldown_until_ts": round(bu, 3) if ba else 0.0}

def _redact_error_text(text, secret):
    if text and secret:
        import urllib.parse
        text = text.replace(secret, "[REDACTED]")
        if (q := urllib.parse.quote(secret, safe="")) and q != secret:
            text = text.replace(q, "[REDACTED]")
    return _URL_QP_RE.sub(r"\1[REDACTED]", _URL_USER_RE.sub(r"\1[REDACTED]@", text)) if text else text

def relay_via_http_api(prompt, *, base_url, api_key, model, timeout_s=120.0, cfg=None):
    import urllib.error, urllib.request
    if not (sec := (api_key or "").strip()):
        raise RuntimeError("HTTP API relay requires a non-empty api_key")
    ba, br, _ = get_http_api_billing_cooldown(cfg, api_key=sec)
    if ba:
        raise HttpApiBillingError(f"HTTP API billing cooldown active ({int(round(br))}s remaining)")
    tb = (base_url or "https://generativelanguage.googleapis.com/v1beta").strip().rstrip("/")
    is_gem = "generativelanguage.googleapis.com" in tb.lower() or ":generatecontent" in tb.lower()
    ep = (tb if ":generatecontent" in tb.lower() else f"{tb}{'' if ('/v1beta' in tb or '/v1' in tb) else '/v1beta'}/models/{model}:generateContent") if is_gem else (tb if tb.endswith("/chat/completions") else f"{tb}{'' if tb.endswith('/v1') else '/v1'}/chat/completions")
    pld = {"contents": [{"parts": [{"text": prompt}]}]} if is_gem else {"model": model, "messages": [{"role": "user", "content": prompt}]}
    hdrs = {"Content-Type": "application/json", **({"x-goog-api-key": sec} if is_gem else {"Authorization": f"Bearer {sec}"})}
    try:
        with urllib.request.urlopen(urllib.request.Request(ep, data=json.dumps(pld).encode("utf-8"), headers=hdrs, method="POST"), timeout=float(timeout_s)) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        ed = ""
        try:
            ed = _redact_error_text(exc.read().decode("utf-8", errors="replace"), sec)[:300]
        except Exception:
            pass
        dtl = ed or _redact_error_text(str(exc.reason or ""), sec)
        msg = _redact_error_text(f"HTTP API error {exc.code}: {dtl}", sec)
        if is_http_api_billing_error(exc.code, dtl):
            trip_http_api_billing_cooldown(cfg, api_key=sec, detail=dtl, status_code=int(getattr(exc, "code", 402) or 402))
            raise HttpApiBillingError(msg) from None
        raise RuntimeError(msg) from None
    except Exception as exc:
        raise RuntimeError(_redact_error_text(f"HTTP API request failed ({type(exc).__name__}): {exc}", sec)) from None
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError(_redact_error_text(f"HTTP API returned invalid JSON: {exc}", sec)) from None
    if not (items := parsed.get("candidates" if is_gem else "choices") or []):
        raise RuntimeError(f"{'Gemini' if is_gem else 'OpenAI-compatible'} HTTP API returned no {'candidates' if is_gem else 'choices'}")
    if not (text := ("".join(str(p.get("text", "")) for p in (((items[0].get("content") or {}).get("parts")) or []) if isinstance(p, dict)) if is_gem else str((items[0].get("message") or {}).get("content", ""))).strip()):
        raise RuntimeError("HTTP API returned empty text response")
    return text

def is_gemini_app_enabled(cfg: Any) -> bool:
    """Strictly check opt-in gemini-app config; fail closed on missing or non-bool values."""
    if not isinstance(cfg, dict):
        return False
    ga = cfg.get("gemini_app")
    return (isinstance(ga, dict) and ga.get("enabled") is True) or (cfg.get("gemini_app_enabled") is True)

def build_model_cascade(primary_model, primary_thinking, *, task_type="research", has_files_or_diff=False, has_attachments=False, prompt_chars=0, local_healthy=False, api_available=False, primary_pool=None, cfg=None):
    c = cfg or {}
    lm = str(c.get("local_llm_model") or DEFAULT_LOCAL_LLM_MODEL).strip() or DEFAULT_LOCAL_LLM_MODEL
    am = str(c.get("api_pool_model") or "gemini-2.5-pro").strip() or "gemini-2.5-pro"
    tn, pm = (task_type or "research").strip().lower(), (primary_model or "4 Neon").strip()
    pt = (primary_thinking or ("High" if "hydrogen" in pm.lower() else "XHigh")).strip()
    pm_l, po = pm.lower(), (primary_pool or "").strip().lower()
    ep = po if po in ("local-llm", "http-api", "web-gemini") else ("local-llm" if (pm_l in _EXPLICIT_LOCAL or pm_l == lm.lower()) else ("http-api" if (pm_l.startswith("gemini-") and api_available) else "web-gemini"))
    raw = [("local-llm", lm if pm_l in ("local", "local-llm") else pm, pt or "Low") if ep == "local-llm" else (ep, pm, pt)]
    if not c.get("model_cascade_enabled", True):
        return raw
    if ep == "local-llm":
        m0 = (str(c.get("default_everyday_model") or "4 Neon").strip(), str(c.get("default_everyday_thinking") or "XHigh").strip())
        raw.extend([("web-gemini", "4 Hydrogen", "High"), ("web-gemini", m0[0], m0[1]), ("web-gemini", "Pro", "High"), ("web-gemini", "Fast", "Low")])
    elif ep == "http-api":
        raw.extend([("web-gemini", "4 Neon", "XHigh"), ("web-gemini", "4 Hydrogen", "High"), ("web-gemini", "Pro", "High")])
    else:
        si = next((i for i, (m, _) in enumerate(_CASCADE_WEB) if m.lower() == pm_l), None)
        raw.extend(("web-gemini", m, t) for m, t in (_CASCADE_WEB[si + 1:] if si is not None else _CASCADE_WEB))
    if ep != "http-api" and api_available:
        raw.append(("http-api", am, "High"))
    is_heavy_req = ("neon" in pm_l) or (pt.lower() in ("xhigh", "extra high", "extra-high"))
    if ep != "local-llm" and local_healthy and not (has_files_or_diff or has_attachments) and prompt_chars <= int(c.get("local_llm_max_chars", DEFAULT_LOCAL_LLM_MAX_CHARS) or 0) and (bool(c.get("allow_local_heavy_fallback")) or (tn not in _HEAVY_TASKS and not is_heavy_req)):
        raw.append(("local-llm", lm, "Low"))
    dedup, seen = [], set()
    for p_n, m_n, t_l in raw:
        if p_n == "gemini-app":
            continue
        if (k := (p_n, m_n.strip().lower())) not in seen:
            seen.add(k)
            dedup.append((p_n, m_n, t_l))
    return dedup

def _tgt(pn, ch, m, t, tn, in_max, ai=None, au=None):
    m_low = str(m or "").lower()
    is_neon_xh = ("neon" in m_low) or (str(t or "").strip().lower() in ("xhigh", "extra high", "extra-high"))
    is_fast_240 = (tn in _HEAVY_TASKS) or (tn in _FAST_WEB_TASK_TYPES) or ("hydrogen" in m_low)
    return RouteTarget(pn, ch, m, t, au, ai, 30 if pn == "local-llm" else (120 if pn == "http-api" else (420 if is_neon_xh else (240 if is_fast_240 else 180))), in_max)

def select_execution_plan(*, prompt, task_type="research", files=None, diff=False, total_attachment_bytes=0, model=None, thinking=None, mode="auto", source="cli", bridge_root=None, cfg=None, allow_live_probe=True, platform_name=None):
    c, fl = dict(cfg or {}), list(files) if files else []
    has_att, ptxt, tn, mn = bool(fl or diff or total_attachment_bytes > 0), prompt or "", (task_type or "research").strip().lower(), (mode or "auto").strip().lower()
    in_max = int(c.get("inline_payload_max_bytes", DEFAULT_INLINE_PAYLOAD_MAX_BYTES) or 0)
    re_max = int(c.get("reingest_max_chars", DEFAULT_REINGEST_MAX_CHARS) or 0)
    att_mode, tk = ("none" if not has_att else ("all-inline" if total_attachment_bytes <= in_max else "hybrid-single-bundle")), ("heavy" if tn in _HEAVY_TASKS else ("execution" if tn in _EXEC_TASKS else "everyday"))
    if mn == "gemini-app":
        if not is_gemini_app_enabled(c):
            raise ValueError("gemini_app_disabled")
        eff_plat = str(platform_name or sys.platform).strip().lower()
        if eff_plat != "darwin":
            raise ValueError("gemini_app_unsupported_platform")
        ga_cfg = c.get("gemini_app")
        if bool(c.get("airgap")) or (isinstance(ga_cfg, dict) and bool(ga_cfg.get("airgap"))):
            raise ValueError("gemini_app_airgap_blocked")
        td_m, td_t = _TIER_DEF[tk]
        def_m = str(c.get(f"default_{tk}_model") or td_m).strip() or td_m
        def_t = str(c.get(f"default_{tk}_thinking") or td_t).strip() or td_t
        cm = (model or def_m).strip()
        ct = (thinking or ("High" if (model and "hydrogen" in model.lower()) else def_t)).strip()
        prim = _tgt("gemini-app", "gemini-app", cm, ct, tn, in_max)
        return ExecutionPlan(prim, (), att_mode, re_max, f"explicit_mode_gemini_app:{source}")
    profile = detect_host_capability_profile(platform_name, cfg=c, allow_live_probe=allow_live_probe, write_cache=True)
    c.update({k: v for k, v in profile.items() if k.startswith("local_llm_")})
    loc_m = str(c.get("local_llm_model") or DEFAULT_LOCAL_LLM_MODEL).strip() or DEFAULT_LOCAL_LLM_MODEL
    loc_u = str(c.get("local_llm_url") or DEFAULT_LOCAL_LLM_URL).strip() or DEFAULT_LOCAL_LLM_URL
    loc_ttl = float(c.get("local_llm_health_ttl_s", DEFAULT_LOCAL_HEALTH_TTL_S) or 0)
    if (model is None or not str(model).strip()) and tn in _FAST_WEB_TASK_TYPES:
        def_m, def_t = "4 Hydrogen", "High"
    else:
        td_m, td_t = _TIER_DEF[tk]
        def_m = str(c.get(f"default_{tk}_model") or td_m).strip() or td_m
        def_t = str(c.get(f"default_{tk}_thinking") or td_t).strip() or td_t
    cm = (model or def_m).strip()
    ct = (thinking or ("High" if (model and "hydrogen" in model.lower()) else def_t)).strip()
    elig_loc, elig_r = is_local_llm_eligible(ptxt, task_type=tn, files=fl, diff=diff, has_attachments=bool(total_attachment_bytes > 0), total_attachment_bytes=total_attachment_bytes, explicit_model=model, cfg=c)
    fbs, ke = c.get("local_llm_fallback_urls") or [], str(c.get("local_llm_api_key_env") or "").strip() or None
    loc_ok, loc_info = probe_local_llm_with_fallbacks(loc_u, fallback_urls=fbs, api_key_env=ke, ttl_s=loc_ttl, allow_live_probe=allow_live_probe) if (mn == "local-llm" or elig_loc or bool(c.get("model_cascade_enabled", True))) else (False, {})
    if loc_ok and isinstance(loc_info, dict):
        loc_u = loc_info.get("llm_url") or loc_u
        if profile["local_llm_source"] == "omlx" and loc_u == DEFAULT_LOCAL_LLM_URL:
            loc_m = c["local_llm_model"] = DEFAULT_LOCAL_LLM_MODEL
    w_ch = mn if mn in _WEB_CHS else profile["auto_channel"]
    api_ok, api_info = check_http_api_available(c)
    cands = resolve_account_urls(c)
    disk = _read_stat_json(f"{bridge_root}/00_STATE/account_pool_state.json" if os.sep == "/" else os.path.join(str(bridge_root), "00_STATE", "account_pool_state.json")) if bridge_root is not None else None
    raw_a = disk.get("accounts", {}) if (isinstance(disk, dict) and isinstance(disk.get("accounts"), dict)) else {}
    h_accts = [(it[1], it[2]) for it in sorted(chosen, key=lambda x: x[0])] if (raw_a and (chosen := _rank_accts(cands, raw_a, time.time(), set(), cm.lower(), att_mode == "hybrid-single-bundle"))) else cands
    p_idx, p_url = h_accts[0]
    api_m = model.strip() if model else str(api_info.get("model", "gemini-2.5-pro"))
    web_cb_open = is_web_circuit_breaker_open_fast(bridge_root)
    mx_loc = int(c.get("local_llm_max_chars", DEFAULT_LOCAL_LLM_MAX_CHARS) or 0)
    cb_fallback_ok = bool(web_cb_open and mn == "auto" and loc_ok and (not has_att) and len(ptxt) <= mx_loc)
    if mn == "local-llm" or (mn == "auto" and elig_loc and loc_ok) or cb_fallback_ok:
        prim, rsn = _tgt("local-llm", "local-llm", loc_m if cm.lower() in ("", "local", "local-llm", def_m.lower()) else cm, "Low", tn, in_max), (f"explicit_mode_local_llm:{source}" if mn == "local-llm" else ("auto_local_llm:web_breaker_fallback" if (cb_fallback_ok and not elig_loc) else f"auto_local_llm:{elig_r}"))
    elif mn == "http-api" or (mn == "auto" and api_ok and (bool(c.get("prefer_http_api")) or bool(model and model.strip().lower().startswith("gemini-")))):
        prim, rsn = _tgt("http-api", "http-api", api_m, ct, tn, in_max), f"{'explicit_mode' if mn == 'http-api' else 'auto'}_http_api:{source}"
    else:
        prim, rsn = _tgt("web-gemini", w_ch, cm, ct, tn, in_max, p_idx, p_url), (f"explicit_mode_{mn}:{source}" if mn in _WEB_CHS else f"auto_web_gemini:{elig_r}")
    casc = build_model_cascade(prim.model, prim.thinking, task_type=tn, has_files_or_diff=has_att, has_attachments=has_att, prompt_chars=len(ptxt), local_healthy=loc_ok, api_available=api_ok, primary_pool=prim.pool, cfg=c)
    fb_list = [_tgt("web-gemini", prim.channel, prim.model, prim.thinking, tn, in_max, ai, au) for ai, au in h_accts[1:]] if (prim.pool == "web-gemini" and len(h_accts) > 1) else []
    fb_list.extend(_tgt("web-gemini", w_ch, cm2, ct2, tn, in_max, p_idx, p_url) if cp2 == "web-gemini" else _tgt(cp2, cp2, cm2, ct2, tn, in_max) for cp2, cm2, ct2 in casc[1:] if cp2 != "gemini-app" and prim.pool != "gemini-app")
    for target in (prim, *fb_list):
        if target.pool == "local-llm":
            target.local_llm_url = loc_u
    return ExecutionPlan(prim, tuple(fb_list), att_mode, re_max, rsn)

def compute_response_cache_key(prompt, *, files_digest="", task_type="research", model_tier="", preset=""):
    return _sha(json.dumps({"v": 1, "prompt": (prompt or "").strip(), "files_digest": str(files_digest or "").strip(), "task_type": (task_type or "research").strip().lower(), "model_tier": (model_tier or "").strip().lower(), "preset": (preset or "").strip().lower()}, sort_keys=True, ensure_ascii=True, separators=(",", ":")))
def _cache_paths(br, ck, ttl):
    if br is None or float(ttl) <= 0 or not (k := _vkey(ck)):
        return None
    cd = os.path.join(str(br), "00_STATE", "response_cache")
    return cd, os.path.join(cd, f"{k}.json"), k
def _entry_ts(raw, dttl):
    try:
        return (ca := float(raw.get("created_at", 0.0))), float(raw.get("expires_at", ca + dttl))
    except (TypeError, ValueError):
        return None

def lookup_response_cache(bridge_root, cache_key, *, ttl_s=DEFAULT_RESPONSE_CACHE_TTL_S):
    if (p := _cache_paths(bridge_root, cache_key, ttl_s)) is None or not os.path.isfile(p[1]):
        return None
    cdir, ep, _ = p
    def _read():
        if (raw := _read_json(ep) if os.path.isfile(ep) else None) is None or not _s(raw, "result_md"):
            Path(ep).unlink(missing_ok=True)
            return None
        now, tp = time.time(), _entry_ts(raw, float(ttl_s))
        if tp is None or now > tp[1] or max(0.0, now - tp[0]) > float(ttl_s):
            if tp is not None:
                Path(ep).unlink(missing_ok=True)
            return None
        return {**raw, "cache_hit": True, "age_s": round(max(0.0, now - tp[0]), 3), "cache_path": ep}
    try:
        return _with_lock(os.path.join(cdir, ".cache.lock"), _read)
    except OSError:
        return None

def store_response_cache(bridge_root, cache_key, *, result_md, meta=None, ttl_s=DEFAULT_RESPONSE_CACHE_TTL_S, max_entries=DEFAULT_RESPONSE_CACHE_MAX_ENTRIES):
    p, text = _cache_paths(bridge_root, cache_key, ttl_s), str(result_md or "")
    if p is None or not text.strip() or text.lstrip().startswith(_ERR_PFX) or (isinstance(meta, dict) and (meta.get("error") or meta.get("ok") is False or (meta.get("status") is not None and _s(meta, "status").upper() not in ("", "OK", "SUCCESS", "CACHED")))):
        return None
    cdir, ep, key = p
    ttl_v, cap = float(ttl_s), max(1, int(max_entries))
    def _write():
        now = time.time()
        _save_json(ep, {"version": 1, "cache_key": key, "created_at": now, "expires_at": now + ttl_v, "ttl_s": ttl_v, "result_md": text, "meta": dict(meta) if isinstance(meta, dict) else {}})
        live = []
        for cand in Path(cdir).glob("*.json"):
            if (tp := _entry_ts(raw, ttl_v) if (raw := _read_json(cand)) is not None else None) is not None and now <= tp[1]:
                live.append((tp[0], str(cand)))
            else:
                cand.unlink(missing_ok=True)
        for _, old_p in [x for x in sorted(live, key=lambda x: x[0]) if x[1] != ep][:max(0, len(live) - cap)]:
            Path(old_p).unlink(missing_ok=True)
        return Path(ep)
    try:
        return _with_lock(os.path.join(cdir, ".cache.lock"), _write)
    except OSError:
        return None

def compute_digest_key(file_hashes, schema_ver="v1"):
    """Return deterministic SHA-256 cache key for normalized (path, sha256) file hashes and schema version."""
    items = sorted((str(k).strip(), str(v).strip().lower()) for k, v in file_hashes.items()) if isinstance(file_hashes, dict) else sorted((str(x[0]).strip(), str(x[1]).strip().lower()) if isinstance(x, (tuple, list)) and len(x) >= 2 else ("", str(x).strip().lower()) for x in (file_hashes or ()))
    return _sha(json.dumps({"schema_ver": str(schema_ver or "v1"), "files": items}, sort_keys=True, ensure_ascii=True, separators=(",", ":")))

def claim_bg_digest_slot(digest_key, *, max_queue=DEFAULT_M2_BG_QUEUE_MAX, active_workers=DEFAULT_M2_MAX_BG_WEB_TABS, stale_s=300.0):
    """Claim a singleflight background digest slot; rejects duplicates or queue overflow (> active_workers + max_queue)."""
    key = str(digest_key or "").strip()
    if not key:
        return False, "empty_key"
    now, cap = time.monotonic(), max(1, int(active_workers)) + max(0, int(max_queue))
    with _BG_DIGEST_LOCK:
        for k in [ik for ik, ts in _BG_DIGEST_INFLIGHT.items() if (now - ts) > float(stale_s)]:
            _BG_DIGEST_INFLIGHT.pop(k, None)
        if key in _BG_DIGEST_INFLIGHT:
            return False, "deduplicated"
        if len(_BG_DIGEST_INFLIGHT) >= cap:
            return False, "queue_full"
        _BG_DIGEST_INFLIGHT[key] = now
        return True, "claimed"

def release_bg_digest_slot(digest_key):
    """Release an in-flight background digest singleflight slot."""
    key = str(digest_key or "").strip()
    if not key:
        return
    with _BG_DIGEST_LOCK:
        _BG_DIGEST_INFLIGHT.pop(key, None)

def try_acquire_bg_web_tab(*, max_tabs=DEFAULT_M2_MAX_BG_WEB_TABS):
    """Acquire a bounded background Web Gemini digest tab slot (default 2 of 6, reserving 4 for M1/M3)."""
    global _BG_WEB_ACTIVE
    cap = max(0, int(max_tabs))
    with _BG_DIGEST_LOCK:
        if _BG_WEB_ACTIVE >= cap:
            return False
        _BG_WEB_ACTIVE += 1
        return True

def release_bg_web_tab():
    """Release a background Web Gemini digest tab slot."""
    global _BG_WEB_ACTIVE
    with _BG_DIGEST_LOCK:
        _BG_WEB_ACTIVE = max(0, _BG_WEB_ACTIVE - 1)

def get_bg_digest_gate_state():
    """Return snapshot of background digest singleflight and Web tab concurrency gate."""
    with _BG_DIGEST_LOCK:
        return {"active_web_tabs": _BG_WEB_ACTIVE, "inflight_count": len(_BG_DIGEST_INFLIGHT), "inflight_keys": list(_BG_DIGEST_INFLIGHT.keys())}

def _excerpt_code_for_4b(code_text, max_chars=DEFAULT_LOCAL_DIGEST_MAX_CHARS):
    txt = str(code_text or "")
    if len(txt) <= max_chars:
        return txt
    head_lim, tail_lim = int(max_chars * 0.65), max(1024, max_chars - int(max_chars * 0.65) - 64)
    head_end = txt.rfind("\n", 0, head_lim)
    head = txt[:head_end if head_end > 0 else head_lim]
    tail_start = txt.find("\n", max(0, len(txt) - tail_lim))
    tail = txt[(tail_start + 1) if tail_start >= 0 else max(0, len(txt) - tail_lim):]
    return f"{head}\n# ... [middle excerpt omitted; {len(txt)} chars total] ...\n{tail}"

def generate_local_4b_digest(rel_path, code_text, *, endpoint=None, timeout_s=15.0, model=None, cfg=None):
    """Generate a Tier-1 structural digest via the selected local OpenAI-compatible model."""
    if not str(code_text or "").strip():
        return None
    c = dict(cfg or {})
    if not endpoint:
        profile = detect_host_capability_profile(cfg=c, write_cache=True)
        endpoint = profile["local_llm_url"]
        if profile["local_llm_source"] == "omlx":
            c["local_llm_model"] = profile["local_llm_model"]
    ep = (str(endpoint).strip() if endpoint is not None else "").rstrip("/") or "http://127.0.0.1:11435"
    chat_url = ep if ep.endswith("/v1/chat/completions") else (f"{ep}/chat/completions" if ep.endswith("/v1") else f"{ep}/v1/chat/completions")
    ttl = float(c.get("local_llm_health_ttl_s", DEFAULT_LOCAL_HEALTH_TTL_S) or DEFAULT_LOCAL_HEALTH_TTL_S)
    ke = str(c.get("local_llm_api_key_env") or "").strip() or None
    ok, info = probe_local_llm_cached(chat_url, ttl_s=ttl, allow_live_probe=True, probe_timeout_s=0.5, api_key_env=ke)
    if not ok:
        return None
    import urllib.error, urllib.request
    models = info.get("models") if isinstance(info, dict) else None
    eff_model = str(model or c.get("local_llm_model") or (models[0] if isinstance(models, list) and models else "") or DEFAULT_LOCAL_LLM_MODEL).strip() or DEFAULT_LOCAL_LLM_MODEL
    hdrs = _bu().build_local_llm_headers(ke, content_type_json=True, llm_url=chat_url)
    sys_p = "You are a concise structural code summarizer. Summarize purpose, public symbols, state/invariants, cross-module dependencies, and edge-case traps strictly from the actual code excerpt. NEVER invent or estimate line numbers (deterministic line numbers are provided separately by the scanner)."
    opener = (globals().get("_loopback_opener") or _bu()._loopback_opener)()
    lim = int(c.get("local_digest_max_chars") or DEFAULT_LOCAL_DIGEST_MAX_CHARS)
    raw = None
    for attempt_lim in (lim, max(2048, lim // 2)):
        ex = _excerpt_code_for_4b(code_text, max_chars=attempt_lim)
        usr_p = f"File: {rel_path}\nProduce a concise <=1.5KB structural digest from the actual code below. Do NOT invent line numbers.\n\n```\n{ex}\n```"
        body = json.dumps({"model": eff_model, "messages": [{"role": "system", "content": sys_p}, {"role": "user", "content": usr_p}], "temperature": 0.2, "max_tokens": 512}).encode("utf-8")
        req = urllib.request.Request(chat_url, data=body, headers=hdrs, method="POST")
        try:
            with opener.open(req, timeout=float(timeout_s)) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
            break
        except urllib.error.HTTPError as exc:
            if exc.code == 400 and attempt_lim > 2048:
                continue
            if exc.code >= 500:
                mark_local_llm_unhealthy(chat_url, reason=f"http_{exc.code}", ttl_s=ttl)
            return None
        except Exception as exc:
            mark_local_llm_unhealthy(chat_url, reason=f"digest_err:{type(exc).__name__}", ttl_s=ttl)
            return None
    if raw is None:
        return None
    try:
        content = str(json.loads(raw)["choices"][0]["message"]["content"] or "").strip()
    except (ValueError, KeyError, IndexError, TypeError):
        return None
    return content or None

def _digest_tier_rank(tier):
    s = str(tier or "").strip().lower()
    if s.startswith("tier2"):
        return 30
    if s.startswith("tier1"):
        return 20
    if s.startswith("tier0"):
        return 10
    return 15


def _extract_digest_sha_entry(meta):
    if not isinstance(meta, dict):
        return "", "", ""
    fhashes = meta.get("file_hashes") if isinstance(meta.get("file_hashes"), dict) else {}
    files_list = meta.get("files") if isinstance(meta.get("files"), (list, tuple)) else ()
    if len(fhashes) > 1 or (len(files_list) > 1 and len(fhashes) != 1):
        return "", "", ""
    fh_rel, fh_sha = next(iter(fhashes.items())) if len(fhashes) == 1 else ("", "")
    raw_sha = meta.get("file_sha256") or meta.get("sha256") or meta.get("artifact_content_sha256") or fh_sha
    fsha = str(raw_sha or "").strip().lower()
    if not _SAFE_KEY_RE.fullmatch(fsha):
        return "", "", ""
    rel_p = str(meta.get("rel_path") or fh_rel or (files_list[0] if len(files_list) == 1 else "") or "").strip()
    return fsha, rel_p, str(meta.get("tier") or "").strip()


def _write_sha_pointer(base, k, fsha, rel_p, tier, *, updated_at=None, upgrade_only=False):
    by_sha_dir = base / "04_SNAPSHOTS" / "digests" / "by_sha"
    ptr_p = by_sha_dir / f"{fsha[:16]}.json"
    drp = f"04_SNAPSHOTS/digests/{k[:16]}.md"

    def _mut():
        old_ptr = _read_json(ptr_p)
        if isinstance(old_ptr, dict):
            old_drp = str(old_ptr.get("digest_rel_path") or "").strip().replace("\\", "/")
            old_md = (base / old_drp) if old_drp and not old_drp.startswith(("/", "..")) else None
            if old_md is not None and old_md.is_file() and old_md.stat().st_size > 0:
                old_rank, new_rank = _digest_tier_rank(old_ptr.get("tier")), _digest_tier_rank(tier)
                if (new_rank <= old_rank) if upgrade_only else (new_rank < old_rank):
                    return False
        payload = {
            "key": k,
            "digest_rel_path": drp,
            "file_sha256": fsha,
            "rel_path": rel_p,
            "tier": tier,
            "updated_at": float(updated_at) if updated_at is not None else time.time(),
        }
        _save_json(ptr_p, payload, fsync=False, sort_keys=False, indent=None)
        return True

    return bool(_with_lock(str(by_sha_dir / ".by_sha.lock"), _mut))


_DIGEST_DOMAINS = ("workspace_hash", "tenant_scope", "permission_scope")


def digest_workspace_hash(workspace_path):
    return _bu().digest_workspace_hash(workspace_path)


def digest_range(value):
    """Inclusive, one-based intervals. Unknown/invalid must never mean full."""
    if value == "full":
        return value
    if isinstance(value, dict) and set(value) == {"start_line", "end_line"}:
        lo, hi = value["start_line"], value["end_line"]
        if type(lo) is int and type(hi) is int and 1 <= lo <= hi:
            return {"start_line": lo, "end_line": hi}
    return None


def _digest_tags(meta, overrides):
    """Validate both producer and request metadata, without silently weakening either."""
    if meta is not None and not isinstance(meta, dict):
        return None
    data = dict(meta or {})
    for field, value in overrides.items():
        if field not in (*_DIGEST_DOMAINS, "read_range", "file_sha256"):
            raise TypeError(f"Unknown digest key: {field}")
        if field in data and data[field] != value:
            return None
        data[field] = value
    domain = {f: data[f] for f in _DIGEST_DOMAINS if f in data}
    if any(not isinstance(v, str) or not v.strip() for v in domain.values()):
        return None
    span = digest_range(data.get("read_range", "full"))
    if span is None:
        return None
    return {**domain, "read_range": span}


def _digest_area(tags):
    domain = {k: v for k, v in tags.items() if k in _DIGEST_DOMAINS}
    return _sha(json.dumps(domain, sort_keys=True))[:24]


def _digest_record_path(base, tags, sha, key):
    # Short path components also work under Windows MAX_PATH. Metadata is always
    # compared in full; no directory/filename prefix is an authorization token.
    name = _sha(json.dumps([key, tags, sha], sort_keys=True))[:32]
    return base / "04_SNAPSHOTS/digests/scoped" / _digest_area(tags) / sha[:24] / f"{name}.md"


def _scoped_digest_result(base, md, sha, meta):
    """Validate the fresh payload, not a cached stat or a directory prefix."""
    rel = md.relative_to(base)
    try:
        # All components below base are generated locally. Check each once;
        # resolving both full paths would walk the shared root twice per hit.
        if os.name == "posix":
            import stat
            path = str(base)
            for part in rel.parts:
                path = os.path.join(path, part)
                if stat.S_ISLNK(os.lstat(path).st_mode):
                    return None
        elif md.resolve() != base.resolve() / rel:
            return None
        text = md.read_bytes().decode("utf-8")
    except (OSError, RuntimeError, UnicodeError):
        return None
    if not text.strip() or _sha(text) != meta.get("digest_sha256"):
        return None
    return {"key": meta["key"], "digest_path": str(md), "rel_path": rel.as_posix(),
            "digest_rel_path": rel.as_posix(), "file_sha256": sha, "content": text,
            "meta": meta, "digest_cache_hit": True}


def _scoped_digest(base, tags, sha, key=None):
    if not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{64}", sha):
        return None
    requested = tags["read_range"]
    exact = _digest_record_path(base, tags, sha, key or "")
    # A full, keyed request has exactly one permissible record. Check the
    # complete metadata but avoid scanning, ranking and re-hashing its path.
    if key and requested == "full":
        meta = _read_json(exact.with_suffix(".meta.json"))
        if (not meta or meta.get("key") != key or meta.get("file_sha256") != sha
                or meta.get("read_range") != "full" or _digest_tags(meta, {}) != tags):
            return None
        return _scoped_digest_result(base, exact, sha, meta)
    matches = []
    for mp in exact.parent.glob("*.meta.json"):
        meta = _read_json(mp)
        if not meta or meta.get("file_sha256") != sha or "read_range" not in meta:
            continue
        stored = _digest_tags(meta, {})
        if not stored or stored != {**tags, "read_range": stored["read_range"]}:
            continue
        span = stored["read_range"]
        if span != "full" and (requested == "full" or requested["start_line"] < span["start_line"]
                               or requested["end_line"] > span["end_line"]):
            continue
        k = _vkey(str(meta.get("key") or ""))
        if not k or (key and key != k):
            continue
        md = _digest_record_path(base, stored, sha, k)
        if md.with_suffix(".meta.json") != mp:
            continue
        # Prefer the narrowest covering summary; never splice partial summaries.
        width = float("inf") if span == "full" else span["end_line"] - span["start_line"]
        matches.append((width, -_digest_tier_rank(meta.get("tier")), md, meta))
    for _, _, md, meta in sorted(matches):
        if hit := _scoped_digest_result(base, md, sha, meta):
            return hit
    return None


def read_file_digest(key, root=None, *, file_sha256=None, **isolation):
    """Scoped reads require the complete file version, not just the digest key."""
    k = _vkey(key)
    tags = _digest_tags({}, isolation)
    if not k or not tags:
        return None
    base = Path(root) if root is not None else _bu().resolve_bridge_root(None)
    if tags != {"read_range": "full"}:
        return _scoped_digest(base, tags, file_sha256, k)
    rel = f"04_SNAPSHOTS/digests/{k[:16]}.md"
    md = base / rel
    meta = _read_json(md.with_suffix(".meta.json")) or {}
    if (_digest_tags(meta, {}) != tags or meta.get("key", k) != k
            or (file_sha256 is not None and _extract_digest_sha_entry(meta)[0] != file_sha256)):
        return None
    try:
        if md.resolve() != base.resolve() / rel:
            return None
        text = md.read_bytes().decode("utf-8")
        if text.strip() and ("digest_sha256" not in meta or meta["digest_sha256"] == _sha(text)):
            return {"key": k, "digest_path": str(md), "rel_path": rel,
                    "content": text, "meta": meta, "digest_cache_hit": True}
    except (OSError, RuntimeError, UnicodeError):
        pass
    return None


def read_file_digest_by_sha(file_sha256: str, root=None, **isolation) -> Optional[Dict[str, Any]]:
    """No scoped lookup may consult the legacy, unlabelled by-SHA namespace."""
    sha = str(file_sha256 or "").strip().lower()
    tags = _digest_tags({}, isolation)
    if not _SAFE_KEY_RE.fullmatch(sha) or not tags:
        return None
    base = Path(root) if root is not None else _bu().resolve_bridge_root(None)
    if tags != {"read_range": "full"}:
        return _scoped_digest(base, tags, sha)
    ptr = _read_json(base / "04_SNAPSHOTS/digests/by_sha" / f"{sha[:16]}.json") or {}
    k = _vkey(str(ptr.get("key") or ""))
    if not k or ptr.get("file_sha256") != sha or ptr.get("digest_rel_path") != f"04_SNAPSHOTS/digests/{k[:16]}.md":
        return None
    hit = read_file_digest(k, root=base, file_sha256=sha)
    if hit:
        return {**hit, "digest_rel_path": hit["rel_path"], "file_sha256": sha}
    return None


def write_file_digest(key, content, meta=None, root=None, **isolation):
    if not (k := _vkey(key)) or not (txt := str(content or "")).strip() or txt.lstrip().startswith(_ERR_PFX):
        return None
    base = Path(root) if root is not None else _bu().resolve_bridge_root(None)
    tags = _digest_tags(meta, isolation)
    if not tags:
        return None
    record = {**(meta or {}), **isolation, **tags, "key": k, "created_at": time.time(), "digest_sha256": _sha(txt)}
    sha, rel_p, tier = _extract_digest_sha_entry(record)
    scoped = tags != {"read_range": "full"}
    if scoped:
        if not re.fullmatch(r"[a-f0-9]{64}", sha):
            return None
        hashes = record.get("file_hashes", {})
        if (not isinstance(hashes, dict) or any(value != sha for value in hashes.values())
                or (not hashes and record.get("file_sha256") != sha)):
            # Never infer the source version from the digest's own checksum.
            return None
        record["file_sha256"] = sha
        md = _digest_record_path(base, tags, sha, k)
    else:
        md = base / f"04_SNAPSHOTS/digests/{k[:16]}.md"
    _bu().atomic_write_text_0600(md, txt)
    _save_json(md.with_suffix(".meta.json"), record, fsync=False, sort_keys=False, indent=None)
    if sha and not scoped:
        try:
            _write_sha_pointer(base, k, sha, rel_p, tier)
        except OSError:
            pass
    return md


def backfill_digest_sha_index(root=None, *, max_files: int = 1000) -> int:
    """Scan existing digest .meta.json files and populate missing by_sha/<sha[:16]>.json pointers."""
    limit = max(0, int(max_files))
    if limit <= 0:
        return 0
    base = Path(root) if root is not None else _bu().resolve_bridge_root(None)
    ddir = base / "04_SNAPSHOTS" / "digests"
    if not ddir.is_dir():
        return 0
    best: Dict[str, Tuple[int, float, str, str, str, str]] = {}
    scanned = 0
    try:
        with os.scandir(ddir) as it:
            for ent in it:
                if scanned >= limit:
                    break
                if ent.name.startswith(".") or not ent.name.endswith(".meta.json"):
                    continue
                scanned += 1
                stem = ent.name[:-10]
                md_p = ddir / f"{stem}.md"
                try:
                    if not md_p.is_file() or md_p.stat().st_size <= 0:
                        continue
                except OSError:
                    continue
                meta = _read_json(ent.path)
                if _digest_tags(meta, {}) != {"read_range": "full"}:
                    continue
                fsha, rel_p, tier = _extract_digest_sha_entry(meta)
                k = _vkey((meta or {}).get("key") or stem)
                if not (fsha and k):
                    continue
                rank = _digest_tier_rank(tier)
                try:
                    ts = float((meta or {}).get("created_at") or 0.0)
                except (TypeError, ValueError):
                    ts = 0.0
                pref = fsha[:16]
                prev = best.get(pref)
                if prev is None or (rank, ts) > (prev[0], prev[1]):
                    best[pref] = (rank, ts, k, fsha, rel_p, tier)
    except OSError:
        return 0
    written = 0
    for _pref, (_rank, _ts, k, fsha, rel_p, tier) in best.items():
        try:
            if _write_sha_pointer(base, k, fsha, rel_p, tier, upgrade_only=True):
                written += 1
        except OSError:
            continue
    return written

def update_swarm_digest_index(root_cid, rel_paths, digest_rel_path, root=None, file_hashes=None, meta=None, **isolation):
    base, r_hash = (Path(root) if root is not None else _bu().resolve_bridge_root(None)), _sha(str(root_cid or "default"))[:16]
    idx_dir, paths = base / "00_STATE" / "swarm_digests", ([rel_paths] if isinstance(rel_paths, str) else [str(p) for p in (rel_paths or ()) if str(p).strip()])
    fhashes = {str(k).strip(): str(v).strip().lower() for k, v in file_hashes.items()} if isinstance(file_hashes, dict) else {}
    dmap = {str(k).strip(): str(v).strip() for k, v in digest_rel_path.items()} if isinstance(digest_rel_path, dict) else {}
    def_drp = "" if isinstance(digest_rel_path, dict) else str(digest_rel_path)
    tags = _digest_tags(meta, isolation)
    if not tags:
        return None
    scoped = tags != {"read_range": "full"}
    if scoped:
        # Legacy readers enumerate the top-level indices, so isolate the index too.
        idx_dir = idx_dir / "scoped" / _digest_area(tags)
        r_hash = _sha(json.dumps([r_hash, tags, fhashes], sort_keys=True))[:32]
    idx_p = idx_dir / f"{r_hash}.json"
    def _mut():
        raw = _read_json(idx_p) or {"version": 1, "root_cid": str(root_cid or ""), "updated_at": 0.0, "files": {}}
        files, now = raw.setdefault("files", {}) if isinstance(raw.get("files"), dict) else {}, time.time()
        raw["files"], raw["updated_at"] = files, now
        changed = False
        for rp in paths:
            drp = dmap.get(rp) or dmap.get(os.path.basename(rp)) or def_drp
            if not drp:
                continue
            drp = drp.replace("\\", "/")
            prev_ent = files.get(rp) if isinstance(files.get(rp), dict) else {}
            sha = fhashes.get(rp) or fhashes.get(os.path.basename(rp)) or ""
            if scoped:
                if not sha or drp.startswith("/") or ".." in drp or not drp.endswith(".md"):
                    continue
                # Resolve the producer from its checked key. Never publish a
                # caller-supplied path or put a broader range into this index.
                key = compute_digest_key({rp: sha})
                hit = _scoped_digest(base, tags, sha, key)
                if not hit or hit["rel_path"] != drp or hit["meta"]["read_range"] != tags["read_range"]:
                    continue
            elif not re.fullmatch(r"04_SNAPSHOTS/digests/[a-f0-9]{16}\.md", drp):
                continue
            ent = {"digest_rel_path": drp, "updated_at": now, **tags}
            if sha:
                ent["file_sha256"] = sha
                if isinstance(meta, dict) and _extract_digest_sha_entry(meta)[0] == sha:
                    for field in ("task_id", "trace_id", "attempt_id", "file_hash", "artifact_content_sha256", "read_range"):
                        if meta.get(field):
                            ent[field] = meta[field]
            elif isinstance(prev_ent.get("file_sha256"), str) and prev_ent.get("digest_rel_path") == drp:
                ent["file_sha256"] = prev_ent["file_sha256"]
            files[rp] = ent
            changed = True
        if not changed:
            return None
        _save_json(idx_p, raw, fsync=False, sort_keys=False, indent=None)
        return idx_p
    try:
        return _with_lock(str(idx_dir / ".swarm_digests.lock"), _mut)
    except OSError:
        return None


def resolve_adaptive_sync_budget_s(
    base_budget_s: float = 120.0,
    *,
    task_type: str = "",
    model: str = "",
    thinking: str = "",
    heavy_busy: int = 0,
    max_heavy: int = 2,
    prompt_chars: int = 0,
    explicit_override: bool = False,
) -> float:
    """Tighten sync-to-async promotion budget to 60s before AGY cache TTL when heavy slots are congested or heavy blind-audit runs."""
    _ = prompt_chars
    base = max(0.01, float(base_budget_s))
    if explicit_override:
        return base
    lm = str(model or "").strip().lower()
    lt = str(thinking or "").strip().lower()
    is_carbon_heavy = "carbon" in lm and (
        lt in ("high", "xhigh")
        or "high" in lm
        or (not lt and "low" not in lm and "medium" not in lm)
    )
    is_heavy_model = ("neon" in lm) or ("xhigh" in lm) or (lt == "xhigh") or is_carbon_heavy
    mh = max(1, int(max_heavy))
    congested = int(heavy_busy) >= (mh if mh <= 2 else mh - 1)
    heavy_audit = (str(task_type or "").strip().lower() == "blind-audit") and is_heavy_model
    if congested or heavy_audit:
        return min(base, 60.0)
    return base
