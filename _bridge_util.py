"""Zero-dependency stdlib primitives shared across agy-gemini-bridge modules."""
from __future__ import annotations

import contextlib, errno, functools, json, os, re, sys, time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple, Union

fcntl = msvcrt = None  # type: ignore[assignment]
for _m in ("fcntl", "msvcrt"):
    if fcntl is None:
        with contextlib.suppress(ImportError):
            globals()[_m] = __import__(_m)

PathLike = Union[str, os.PathLike]
DEFAULT_BRIDGE_ROOT = Path("~/.local/share/agy-gemini-bridge/bridge_work")
_LOCAL_TZ: Any = None
_LARGE_SCOPES = frozenset({"bundle", "files", "diff", "github-mcp", "files_and_diff", "full_inbox"})
_INCOMP_EXTS = frozenset(".gz .bz2 .xz .zst .zip .7z .png .jpg .jpeg .webp .gif .avif .mp4 .mov .webm .mp3 .pdf .woff2".split())
_GIT_SAFE = ("git", "-c", "protocol.ext.allow=never", "-c", "diff.external=", "-c", "core.fsmonitor=false")
_BP_ALIASES = {"existing-only": "existing-only", "reuse-existing": "existing-only", "no-launch": "existing-only", "existing-first": "existing-first", "auto": "existing-first", "warm-pool": "warm-pool", "warmpool": "warm-pool"}
_TS_ALIASES = {"conservative": "conservative", "low": "conservative", "strict": "conservative", "balanced": "balanced", "default": "balanced", "medium": "balanced", "normal": "balanced", "proactive": "proactive", "high": "proactive", "aggressive": "proactive"}
_EXTS = r"py|js|mjs|cjs|ts|tsx|jsx|go|rs|java|c|cc|cpp|h|hpp|rb|php|sh|json|ya?ml|toml|md|sql|csv|log|html|css|vue|svelte"
LOCAL_CONTEXT_HINT_PATTERN = (
    rf"(?:(?:^|[\s\"'`(])(?:/(?:Users|home|tmp|var|opt|etc)/|\./|\.\./|~/)|\b[A-Za-z0-9_./-]+\.(?:{_EXTS})\b"
    r"|\u5f53\u524d(?:\u4ed3\u5e93|\u9879\u76ee|\u76ee\u5f55|\u4ee3\u7801|\u5206\u652f|\u6587\u4ef6|\u62a5\u9519|\u65e5\u5fd7)|\u8fd9\u4e2a(?:\u4ed3\u5e93|\u9879\u76ee|\u6587\u4ef6|\u51fd\u6570|\u7c7b|\u6a21\u5757|\u63a5\u53e3|\u811a\u672c|\u62a5\u9519|\u65e5\u5fd7)"
    r"|\u6211\u4eec(?:\u7684)?(?:\u4ed3\u5e93|\u9879\u76ee|\u4ee3\u7801|\u670d\u52a1|\u540e\u7aef|\u524d\u7aef)|(?:\u5e2e\u6211|\u76f4\u63a5)?(?:\u6539|\u4fee\u6539|\u4fee\u590d|\u91cd\u6784|\u5220\u9664|\u65b0\u589e|\u63d0\u4ea4|commit|push)\s*(?:\u4ee3\u7801|\u6587\u4ef6|\u51fd\u6570|bug)"
    r"|(?<![A-Za-z])(?:this\s+(?:repo|project|codebase|file|function|module|branch|diff|error|log)|our\s+(?:repo|codebase|project)|in\s+this\s+directory|git\s+(?:diff|status|log|branch)|(?:local|recent|our|my|this\s+machine'?s?)\s+(?:telemetry|metrics|usage|logs?|processes?|ports?|upgrade\s+(?:metrics|data|logs?|stats?))|(?:inspect|check|list|show|kill|debug)\s+(?:running\s+)?(?:processes?|ports?|port\s+usage|daemon|local\s+logs?)|on\s+this\s+(?:machine|host|laptop|mac|server))(?![A-Za-z])"
    r"|\u672c\u673a|\u8c03\u53d6|\u672c\u5730(?:\u65e5\u5fd7|\u9065\u6d4b|\u6570\u636e|\u7528\u91cf|\u7edf\u8ba1|\u6587\u4ef6|\u76ee\u5f55|\u4ed3\u5e93|\u670d\u52a1|\u8fdb\u7a0b|\u7aef\u53e3|\u914d\u7f6e|\u62a5\u9519|\u73af\u5883)|\u5bbf\u4e3b\u673a(?:\u7aef\u53e3|\u8fdb\u7a0b|\u65e5\u5fd7|\u72b6\u6001|\u5185\u5b58|\u91cd\u542f|oom|\u8d44\u6e90)|(?:\u67e5\u770b|\u67e5\u4e00\u4e0b|\u68c0\u67e5|\u7edf\u8ba1|\u6574\u7406|\u6c47\u603b|\u5bfc\u51fa|\u62c9\u53d6|\u6838\u5bf9).{0,16}(?:\u9065\u6d4b|\u7528\u91cf|\u8fdb\u7a0b|\u7aef\u53e3|\u65e5\u5fd7|\u62a5\u9519|\u5347\u7ea7\u540e|\u8fd0\u884c\u6570\u636e|\u7edf\u8ba1\u6570\u636e|\u8017\u65f6)|(?:\u5b8c\u6210|\u521a\u521a|\u6628\u5929|\u4eca\u5929|\u6700\u8fd1).{0,24}\u5347\u7ea7\u540e)"
)
MUTATION_INTENT_PATTERN = (
    r"(?:(?<![A-Za-z])(?:edit|modify|fix|patch|refactor|delete|remove|rewrite|update|write\s+(?:to|into)|apply\s+(?:fix|patch|changes?)|commit|push|merge|rebase)\s+(?:the\s+|this\s+)?(?:file|files|code|bug|line|lines|repo|branch|function|class|module)?(?![A-Za-z])"
    r"|(?<![A-Za-z])rm\s+-[a-z]*[rf][a-z]*(?![A-Za-z])|(?:git\s+(?:commit|push|merge|rebase|checkout|reset))|(?:\u4fee\u6539|\u7f16\u8f91|\u4fee\u590d|\u91cd\u6784|\u5220\u9664|\u65b0\u589e|\u5199\u5165|\u8986\u76d6|\u63d0\u4ea4|\u5408\u5e76|\u63a8\u9001|\u6539\u4e00\u4e0b|\u540c\u610f\u5408\u5165|\u6279\u51c6.{0,30}\u5408\u5165|(?:^|[\uff0c\u3002\uff01\s])\u5408\u5165|\u6682\u4e0d\u5408\u5165|\u6253\s*(?:Release\s*)?Tag|\u4f18\u5316\u4e00\u4e0b.{0,20}(?:table|\u8868\u683c|\u6392\u7248|\u53ef\u89c6\u5316|\u6837\u5f0f|\u5e03\u5c40|UI|\u9875\u9762)|\u589e\u52a0(?:\u4e0a|\u65b0\u7684)|\u505a\u4e00\u4e2a.{0,12}\u6a21\u677f|\u66f4\u65b0\s*(?:readme|\u6587\u6863|\u7ed3\u679c|\u77e9\u9635)|\u62c9\u53d6\u5230\u672c\u5730|\u90e8\u7f72\u6fc0\u6d3b|\u7acb\u5373(?:\u63a8\u8fdb)?\u6267\u884c|\u6267\u884c\s*/compact|\u62c9\u8d77.{0,12}Swarm))"
)
COMPLETION_SIGNAL_PATTERN = r"(?:\u6240\u6709\u4efb\u52a1\u90fd?(?:\u6267\u884c)?\u5b8c\u6210|\u6307\u6807\u8fbe\u5230|\u4e4b\u524d\u4e0d\u662f\u8ba9\u4f60|\u540c\u4e00\u4e2a\u77e9\u9635|\u8fd9\u51e0\u4e2a|\u4e0a\u9762(?:\u90a3\u4e2a|\u8fd9\u4e9b)|\u521a\u624d|\u521a\u521a|\u6548\u679c\u4e0d\u9519|\u5dee\u8ddd\u8fd8\u662f\u5f88\u5927|\u9a8c\u6536\u5168\u7eff|\u7ee7\u7eed\u63a8\u8fdb|\u5269\u4f59\s*\d*\s*\u9879|\u5f53\u524d\u8fdb\u5ea6|\u4e0b\u4e00\u6b65\u884c\u52a8\u65b9\u6848|\u6253\u5305\u538b\u7f29|\u53d1\u5230\u98de\u4e66|(?<![A-Za-z])(?:all\s+tasks?\s+(?:done|completed?)|as\s+(?:we\s+)?discussed|above\s+tables?|previous\s+round|same\s+matrix)(?![A-Za-z]))"
COLLAB_SIGNAL_PATTERN = r"(?:(?:\u548c|\u4e0e|\u8054\u5408|\u53eb\u4e0a|\u8c03\u7528)\s*(?:agy\s*)?bridge(?:\s*(?:carbo+n|neon|hydrogen|pro))?|(?:\u8054\u5408|\u4ea4\u53c9)(?:\u8bc4\u5ba1|\u6838\u5bf9)|\u7ea2\u84dd\u5bf9\u6297\u8fa9\u8bba|/compact)"
_GUARD_DEFAULTS: Dict[str, Any] = {
    "autopilot": True, "mode": "advisory", "browser_policy": "existing-first", "trigger_sensitivity": "balanced",
    "everyday_auto": True, "background_dispatch": True, "auto_warm_daemon": False, "existing_attached_bg_dispatch": False,
    "warn_once_deny": False, "default_everyday_model": "4 Neon", "default_everyday_thinking": "XHigh",
    "default_execution_model": "4 Neon", "default_execution_thinking": "XHigh", "default_engineering_model": None,
    "default_engineering_thinking": None, "default_heavy_model": "4 Neon", "default_heavy_thinking": "XHigh",
    "max_parallel_tabs": 4, "max_concurrent_bg_jobs": 12, "max_heavy_tabs": 2, "launch_pace_seconds": 3.0, "warm_tabs_max": 4, "relay_pool_size": 2,
    "bg_dispatch_max_chars": 4000, "local_llm_auto": True, "local_llm_url": "http://127.0.0.1:11435/v1/chat/completions",
    "local_llm_fallback_urls": [], "local_llm_api_key_env": "", "local_llm_model": "Qwen3.5-4B-RLVR-v3.2.2-Soup-Q4_K_M",
    "local_llm_max_chars": 6000, "local_llm_short_qa_max_chars": 3500, "local_llm_health_ttl_s": 180,
    "gemini_account_indices": [], "gemini_account_urls": [], "per_account_max_tabs": 4, "per_account_max_heavy_tabs": 2,
    "account_rate_limit_cooldown_s": 900, "model_cascade_enabled": True, "allow_local_heavy_fallback": False,
    "api_pool_enabled": False, "api_pool_base_url": "", "api_pool_key_env": "AGY_GEMINI_API_KEY",
    "api_pool_key_env_fallbacks": ["AGY_GEMINI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"], "api_pool_model": "gemini-2.5-pro",
    "response_cache_ttl_s": 3600, "inline_payload_max_bytes": 49152, "hybrid_small_file_inline_bytes": 16384,
    "upload_stall_fast_fail_s": 12, "reingest_max_chars": 6000, "reingest_mode": "structured_digest",
    "compact_output_default": True, "predispatch_tiers": ["everyday", "research", "heavy_explicit"],
    "cum_lines_soft": 1200, "cum_lines_hard": 2000, "cum_bytes_soft": 61440, "cum_bytes_hard": 102400,
    "per_file_slice_promote_lines": 400, "extra_whitelist_segments": (),
    "swarm_brief_inject": True, "swarm_brief_max_chars": 360, "swarm_pre_offload_hint": True, "subagent_pool_budget": True,
    "m1_readonly_redirect": True, "m2_predigest_inline": True, "m2_max_bg_web_tabs": 2, "m2_inline_max_chars": 1800,
    "subagent_read_cap": [1, 400, 25600], "m1_failopen_window_s": 300, "m1_primed_ttl_s": 1800, "m1_spawns_per_bridge": 4,
    "bridge_in_progress_ttl_s": 90,
    # Legacy knobs are accepted for existing profiles; native reads stay verbatim.
    "zero_step_read_guard": False,
    "zero_step_extreme_deny_bytes": 122880,
    "zero_step_minified_avg_line_chars": 400,
    "context_handoff_soft_cap_tokens": 200000,
    "model_switch_guard": False,
    "compact_hook_nudges": False,
    "wave10_holdout_pct": 0,
    "sidecar_idle_prefetch": False,
    "worker_cli_canary_enabled": False,
    "worker_cli_canary_lane": "swarm-review",
    "worker_cli_canary_workspace": "",
    "worker_cli_canary_allowed_paths": [],
    "worker_cli_canary_permission_scope": "",
    "sync_max_wait_s": 90.0,
    "output_discipline_guard": False,
    "local_4b_triage_only": False,
    "intel_brief_inject": False,
    "intel_brief_max_chars": 1200,
}
_INT_CLAMP = {
    "wave10_holdout_pct": (0, 50),
    "max_concurrent_bg_jobs": (1, 16), "bg_dispatch_max_chars": (256, 16000), "local_llm_max_chars": (256, 32000),
    "local_llm_short_qa_max_chars": (128, 16000), "local_llm_health_ttl_s": (1, 3600), "per_account_max_tabs": (1, 12),
    "account_rate_limit_cooldown_s": (10, 86400), "inline_payload_max_bytes": (1024, 524288),
    "hybrid_small_file_inline_bytes": (1024, 262144), "upload_stall_fast_fail_s": (2, 120),
    "swarm_brief_max_chars": (80, 2000), "response_cache_ttl_s": (0, 86400), "reingest_max_chars": (500, 100000),
    "m2_max_bg_web_tabs": (0, 4), "m2_inline_max_chars": (360, 3200), "m1_failopen_window_s": (0, 86400),
    "m1_primed_ttl_s": (0, 86400), "m1_spawns_per_bridge": (1, 32), "bridge_in_progress_ttl_s": (5, 900), "warm_tabs_max": (0, 12), "relay_pool_size": (1, 8), "intel_brief_max_chars": (200, 1600),
}
_ENV_BOOLS = (("AGY_BRIDGE_AUTOPILOT", "autopilot"), ("AGY_BRIDGE_EVERYDAY_AUTO", "everyday_auto"), ("AGY_BRIDGE_BG_DISPATCH", "background_dispatch"), ("AGY_BRIDGE_AUTO_WARM", "auto_warm_daemon"), ("AGY_BRIDGE_EXISTING_ATTACHED_BG_DISPATCH", "existing_attached_bg_dispatch"), ("AGY_BRIDGE_LOCAL_LLM_AUTO", "local_llm_auto"), ("AGY_BRIDGE_COMPACT_OUTPUT", "compact_output_default"), ("AGY_BRIDGE_INTEL_BRIEF_INJECT", "intel_brief_inject"))
_DTP_PATHS = {"darwin": ("Library/Application Support", ("Google/Chrome", "Google/Chrome Canary", "Google/Chrome Beta", "Chromium", "BraveSoftware/Brave-Browser"), "DevToolsActivePort"), "win32": ("AppData/Local", ("Google/Chrome", "Google/Chrome SxS", "Chromium", "Microsoft/Edge", "BraveSoftware/Brave-Browser"), "User Data/DevToolsActivePort")}

def uuid4_hex() -> str:
    b = bytearray(os.urandom(16))
    b[6], b[8] = (b[6] & 0x0F) | 0x40, (b[8] & 0x3F) | 0x80
    return b.hex()

def uuid4_str() -> str:
    h = uuid4_hex()
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"

def _jsonl_bytes(obj): return (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
def _utc_now_iso() -> str: return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
def _local_today_str() -> str: return time.strftime("%Y-%m-%d", time.localtime())
def _home_dir() -> Path: return Path(os.path.expanduser("~"))
def _fmt_int(val: Optional[float]) -> str: return "N/A" if val is None else f"{int(round(val)):,}"
def _env_flag(env, name): return True if (r := str(env.get(name) or "").strip().lower()) in ("1", "true", "on", "yes") else (False if r in ("0", "false", "off", "no") else None)

def _write_excl(path, data, mode=0o600, fsync=False):
    fd, closed = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), False
    try:
        with contextlib.suppress(OSError):
            if hasattr(os, "fchmod"):
                os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as fh:
            closed = True
            fh.write(data)
            fh.flush()
            if fsync:
                os.fsync(fh.fileno())
    except BaseException:
        if not closed:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(str(path))
        raise

def _atomic_write_bytes(path: PathLike, data: bytes, mode: Optional[int] = None, *, dir_mode: Optional[int] = None, fsync: bool = True, mtime: Optional[Tuple[float, float]] = None) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if dir_mode is not None:
        with contextlib.suppress(OSError):
            os.chmod(target.parent, dir_mode)
    tmp = None
    for _ in range(16):
        cand = str(target.parent / f".{target.name}.{os.getpid()}.{uuid4_hex()[:8]}.tmp")
        with contextlib.suppress(FileExistsError):
            _write_excl(cand, data, 0o600 if mode is None else mode, fsync=fsync)
            tmp = cand
            break
    if tmp is None:
        raise FileExistsError(f"Unable to allocate unique temp file for {target}")
    try:
        if mtime is not None:
            os.utime(tmp, mtime)
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise

def _atomic_write_text(path: PathLike, content: str, mode: Optional[int] = None, *, dir_mode: Optional[int] = None, encoding: str = "utf-8", fsync: bool = True) -> None:
    _atomic_write_bytes(path, content.encode(encoding), mode=mode, dir_mode=dir_mode, fsync=fsync)

def atomic_write_text_0600(path: PathLike, content: str, fsync: bool = False, *, encoding: str = "utf-8") -> None:
    _atomic_write_bytes(path, content.encode(encoding), mode=0o600, fsync=fsync)

def write_secret_excl_0600(path: PathLike, content: str, *, encoding: str = "utf-8") -> None:
    t = Path(path)
    t.parent.mkdir(parents=True, exist_ok=True)
    _write_excl(t, content.encode(encoding), 0o600)

def make_atomic_text_writer(default_mode: Optional[int] = 0o600, *, fsync: bool = True):
    return lambda path, text, mode=default_mode: _atomic_write_text(path, text, mode=mode, fsync=fsync)

def _atomic_write_json(path: PathLike, payload: Any, *, indent: Optional[int] = 2, ensure_ascii: bool = False, sort_keys: bool = False, mode: Optional[int] = None, dir_mode: Optional[int] = None, fsync: bool = True) -> None:
    _atomic_write_bytes(path, (json.dumps(payload, indent=indent, ensure_ascii=ensure_ascii, sort_keys=sort_keys) + "\n").encode("utf-8"), mode=mode, dir_mode=dir_mode, fsync=fsync)

def _flock_op(fd, op):
    if fcntl is not None:
        fcntl.flock(fd, op)
    elif msvcrt is not None:
        pos = os.lseek(fd, 0, os.SEEK_CUR)
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, op, 1)
        finally:
            with contextlib.suppress(OSError):
                os.lseek(fd, pos, os.SEEK_SET)

def flock_exclusive(fd: int, *, nonblocking: bool = False) -> None:
    if fcntl is not None:
        _flock_op(fd, fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0))
    elif msvcrt is not None:
        _flock_op(fd, msvcrt.LK_NBLCK if nonblocking else msvcrt.LK_LOCK)

def flock_unlock(fd: int) -> None:
    with contextlib.suppress(OSError):
        if fcntl is not None:
            _flock_op(fd, fcntl.LOCK_UN)
        elif msvcrt is not None:
            _flock_op(fd, msvcrt.LK_UNLCK)

def resolve_bridge_root(explicit: Optional[PathLike] = None) -> Path:
    return Path((str(explicit).strip() if explicit is not None else "") or os.environ.get("AGY_GEMINI_BRIDGE_ROOT", "").strip() or os.environ.get("AGY_BRIDGE_ROOT", "").strip() or str(DEFAULT_BRIDGE_ROOT)).expanduser().resolve()

def load_guard_config_file(path: Optional[PathLike] = None) -> Dict[str, Any]:
    p = Path(path) if path is not None else (_home_dir() / ".config/agy-gemini-bridge/guard.json")
    with contextlib.suppress(OSError, ValueError, TypeError):
        if p.is_file() and isinstance(d := json.loads(p.read_text(encoding="utf-8")), dict):
            return d
    return {}

def _clamp(raw, conv, lo, hi):
    if raw is not None and not isinstance(raw, bool):
        with contextlib.suppress(TypeError, ValueError):
            if (v := conv(str(raw).strip()) if isinstance(raw, str) else conv(raw)) == v and v not in (float("inf"), float("-inf")):
                return max(lo, min(hi, v))
    return None

def _norm_enum(raw, aliases, valid, label, default, strict):
    if (c := str(raw or "").strip().lower().replace("_", "-")) in aliases:
        return aliases[c]
    if strict:
        raise ValueError(f"Invalid {label} {raw!r}; expected one of: {', '.join(valid)}")
    return default

def normalize_browser_policy(raw: Any, *, default: str = "existing-first", strict: bool = False, allow_auto: bool = False) -> str:
    c = str(raw or "").strip().lower().replace("_", "-")
    return "auto" if allow_auto and c in ("", "auto") else _norm_enum(raw, _BP_ALIASES, ("existing-only", "existing-first", "warm-pool"), "browser_policy", default, strict)

def normalize_trigger_sensitivity(raw: Any, *, default: str = "balanced", strict: bool = False) -> str:
    return _norm_enum(raw, _TS_ALIASES, ("conservative", "balanced", "proactive"), "trigger_sensitivity", default, strict)

def _tab_bound(explicit, ek, ck, lo, hi, default, cfg, env):
    se, sc = (os.environ if env is None else env), (cfg if isinstance(cfg, Mapping) else load_guard_config_file())
    return next((v for r in (explicit, se.get(ek), sc.get(ck)) if (v := _clamp(r, int, lo, hi)) is not None), default)

def resolve_max_parallel_tabs(explicit: Optional[int] = None, *, cfg: Optional[Mapping[str, Any]] = None, env: Optional[Mapping[str, str]] = None) -> int:
    return _tab_bound(explicit, "AGY_BRIDGE_MAX_PARALLEL_TABS", "max_parallel_tabs", 1, 12, 4, cfg, env)

def resolve_max_heavy_tabs(explicit: Optional[int] = None, *, max_slots: Optional[int] = None, cfg: Optional[Mapping[str, Any]] = None, env: Optional[Mapping[str, str]] = None) -> int:
    se, sc = (os.environ if env is None else env), (cfg if isinstance(cfg, Mapping) else load_guard_config_file())
    cap = resolve_max_parallel_tabs(explicit=max_slots, cfg=sc, env=se)
    return _tab_bound(explicit, "AGY_BRIDGE_MAX_HEAVY_TABS", "max_heavy_tabs", 1, cap, max(1, min(cap, 2)), sc, se)

def _dedup_strs(seq): return list(dict.fromkeys(s for x in (seq or ()) if isinstance(x, str) and (s := x.strip())))

def load_guard_config_normalized(path: Optional[PathLike] = None, *, env: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    """Load and normalize guard.json with all canonical autopilot/guard/swarm defaults."""
    se, raw = (os.environ if env is None else env), load_guard_config_file(path)
    cfg = {k: (list(v) if isinstance(v, list) else v) for k, v in _GUARD_DEFAULTS.items()}
    cfg.update({k: v for k, v in raw.items() if k in cfg and v is not None})
    if isinstance(th := raw.get("thresholds"), dict):
        cfg.update({tk: tv for tk in ("cum_lines_soft", "cum_lines_hard", "cum_bytes_soft", "cum_bytes_hard", "per_file_slice_promote_lines") if (tv := _clamp(th.get(tk), int, 1, 10_000_000)) is not None})
    cfg["browser_policy"] = pol = "existing-only" if _env_flag(se, "AGY_BRIDGE_NO_LAUNCH") is True else normalize_browser_policy(str(se.get("AGY_BRIDGE_BROWSER_POLICY") or "").strip() or raw.get("browser_policy"))
    cfg["trigger_sensitivity"] = normalize_trigger_sensitivity(str(se.get("AGY_BRIDGE_TRIGGER_SENSITIVITY") or "").strip() or raw.get("trigger_sensitivity"))
    cfg["auto_warm_daemon"] = bool(raw["auto_warm_daemon"]) if raw.get("auto_warm_daemon") is not None else (pol == "warm-pool")
    for k, dv in _GUARD_DEFAULTS.items():
        if k in ("worker_cli_canary_enabled", "sidecar_idle_prefetch"):
            cfg[k] = raw.get(k) is True  # Never turn "false", 1, etc. into permission.
        elif isinstance(dv, bool):
            cfg[k] = bool(cfg.get(k, dv))
    for ek, ck in _ENV_BOOLS:
        if (ev := _env_flag(se, ek)) is not None:
            cfg[ck] = ev
    if pol == "existing-only" or _env_flag(se, "AGY_BRIDGE_NO_LAUNCH") is True:
        cfg["auto_warm_daemon"] = False
    if (em := str(se.get("AGY_BRIDGE_GUARD_MODE") or "").strip().lower()) in ("off", "shadow", "advisory", "hybrid", "enforce"):
        cfg["mode"] = em
    cfg["max_parallel_tabs"] = resolve_max_parallel_tabs(cfg=raw, env=se)
    cfg["max_heavy_tabs"] = resolve_max_heavy_tabs(max_slots=cfg["max_parallel_tabs"], cfg=raw, env=se)
    cfg["launch_pace_seconds"] = v if (v := _clamp(se.get("AGY_BRIDGE_LAUNCH_PACE_SECONDS") or raw.get("launch_pace_seconds"), float, 0.0, 10.0)) is not None else 3.0
    cfg["reingest_max_chars"] = se.get("AGY_BRIDGE_REINGEST_MAX_CHARS") or cfg.get("reingest_max_chars")
    if wtm := str(se.get("AGY_BRIDGE_WARM_TABS_MAX") or "").strip():
        cfg["warm_tabs_max"] = wtm
    if rps := str(se.get("AGY_BRIDGE_RELAY_POOL_SIZE") or "").strip():
        cfg["relay_pool_size"] = rps
    for ck, (mn, mx) in _INT_CLAMP.items():
        cfg[ck] = v if (v := _clamp(cfg.get(ck), int, mn, mx)) is not None else _GUARD_DEFAULTS[ck]
    cfg["per_account_max_heavy_tabs"] = _clamp(cfg.get("per_account_max_heavy_tabs"), int, 1, cfg["per_account_max_tabs"]) or min(2, cfg["per_account_max_tabs"])
    rm = str(se.get("AGY_BRIDGE_REINGEST_MODE") or cfg.get("reingest_mode") or "structured_digest").strip().lower()
    cfg["reingest_mode"] = rm if rm in ("structured_digest", "truncate", "full") else "structured_digest"
    for ek, ck in (("AGY_BRIDGE_LLM_URL", "local_llm_url"), ("AGY_BRIDGE_LLM_MODEL", "local_llm_model")):
        cfg[ck] = str(se.get(ek) or cfg.get(ck) or _GUARD_DEFAULTS[ck]).strip()
    if sys.platform == "darwin" and not (se.get("AGY_BRIDGE_LLM_URL") or raw.get("local_llm_url")):
        # Configuration and guard hooks are cache-only. The router/sidecar owns live discovery.
        with contextlib.suppress(ImportError):
            from pool_router import detect_host_capability_profile
            profile = detect_host_capability_profile(cfg=raw, env=se, allow_live_probe=False)
            keys = ("local_llm_url", "local_llm_model", "local_llm_fallback_urls")
            for key in keys:
                cfg[key] = profile[key]
            cfg["_host_local_defaults"] = {k: profile[k] for k in keys if raw.get(k) is None}
    cfg["gemini_account_indices"] = list(dict.fromkeys(int(x) for x in (raw.get("gemini_account_indices") or []) if _clamp(x, int, 0, 999) is not None))
    cfg["gemini_account_urls"] = _dedup_strs(raw.get("gemini_account_urls"))
    cfg["api_pool_key_env_fallbacks"] = _dedup_strs(cfg.get("api_pool_key_env_fallbacks")) or list(_GUARD_DEFAULTS["api_pool_key_env_fallbacks"])
    cfg["predispatch_tiers"] = [t.lower() for t in _dedup_strs(cfg.get("predispatch_tiers")) if t.lower() in ("everyday", "research", "heavy_explicit")] or list(_GUARD_DEFAULTS["predispatch_tiers"])
    cfg["extra_whitelist_segments"] = tuple(_dedup_strs(raw.get("extra_whitelist_segments")))
    cap_raw, cap_def = cfg.get("subagent_read_cap"), _GUARD_DEFAULTS["subagent_read_cap"]
    if isinstance(cap_raw, (list, tuple)) and len(cap_raw) == 3:
        bounds = ((1, 20), (50, 50000), (1024, 5_000_000))
        cfg["subagent_read_cap"] = [v if (v := _clamp(cap_raw[i], int, bounds[i][0], bounds[i][1])) is not None else cap_def[i] for i in range(3)]
    else:
        cfg["subagent_read_cap"] = list(cap_def)
    return cfg

def validate_task_id(task_id: str) -> str:
    if not isinstance(task_id, str) or not task_id or ".." in task_id or "/" in task_id or "\\" in task_id or not re.match(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$", task_id):
        raise ValueError(f"Invalid task_id: {task_id!r}")
    return task_id

def _validate_task_id(task_id: str) -> str:
    validate_task_id(value := str(task_id or "").strip())
    if len(value) > 64 or value.startswith(("-", ".")) or value.endswith((".", ".lock")):
        raise ValueError(f"Invalid task_id {task_id!r}: must match ^[A-Za-z0-9._-]{{1,64}}$")
    return value

def safe_git_argv(args: Sequence[str]) -> List[str]:
    out, skip, sub = list(_GIT_SAFE), False, None
    for s in (str(a) for a in (args[1:] if args and args[0] == "git" else args)):
        if s in ("--pathspec-from-file", "--output") or s.startswith(("--pathspec-from-file=", "--output=")):
            raise ValueError(f"Disallowed git flag: {s!r}")
        if skip:
            skip = False
        elif sub is None:
            if s in ("-C", "-c", "--git-dir", "--work-tree", "--namespace"):
                skip = True
            elif not s.startswith("-"):
                sub = (s, len(out))
        out.append(s)
    if sub is not None and sub[0] == "diff" and "--no-ext-diff" not in out[sub[1] + 1 :]:
        out.insert(sub[1] + 1, "--no-ext-diff")
    return out

def git_ceiling_env(repo_root: PathLike, base_env: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    env["GIT_CEILING_DIRECTORIES"] = os.path.dirname(os.path.realpath(str(repo_root)))
    return env

def _run_git(cwd: PathLike, args: Sequence[str], timeout: float = 10.0, check: bool = False) -> Any:
    import subprocess
    proc = subprocess.run(safe_git_argv(args), cwd=str(cwd), env=git_ceiling_env(cwd, non_interactive_subprocess_env()), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, check=False)
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed in {cwd}: {(proc.stderr or proc.stdout).strip() or f'exit {proc.returncode}'}")
    return proc

def _ensure_secure_dir(path):
    (p := Path(path)).mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(p, 0o700)

def _loopback_opener():
    import urllib.request
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))

def _playwright_available():
    try:
        import playwright.sync_api  # noqa: F401
        return True
    except ImportError:
        return False

def _resolve_funnel_max_bytes(default=15 * 1024 * 1024): return _clamp(os.environ.get("AGY_GUARD_FUNNEL_MAX_BYTES"), int, 1, 1 << 30) or default
def _resolve_funnel_max_archives(default=5): return _clamp(os.environ.get("AGY_GUARD_FUNNEL_MAX_ARCHIVES"), int, 1, 1 << 30) or default

def _rotate_funnel_if_needed(funnel_path, max_bytes, max_archives=None):
    base = str(funnel_path)
    with contextlib.suppress(FileNotFoundError):
        if os.path.getsize(base) >= max_bytes:
            keep = max_archives if max_archives is not None else _resolve_funnel_max_archives()
            for src, dst in [(f"{base}.{i}", f"{base}.{i + 1}") for i in range(keep - 1, 0, -1)] + [(base, f"{base}.1")]:
                if os.path.lexists(src):
                    os.replace(src, dst)

def _devtools_active_port_candidates(*, platform: Optional[str] = None, home_dir: Optional[PathLike] = None, wsl_users_root: Optional[PathLike] = None, include_override: bool = True) -> List[str]:
    if include_override and (ovr := os.environ.get("AGY_BRIDGE_DEVTOOLS_ACTIVE_PORT", "").strip()):
        return [os.path.expanduser(ovr)]
    plat, home = (platform or sys.platform), (str(home_dir) if home_dir is not None else os.path.expanduser("~"))
    if plat in _DTP_PATHS:
        sub, vendors, leaf = _DTP_PATHS[plat]
        base = (os.environ.get("LOCALAPPDATA", "").strip() if plat == "win32" else "") or os.path.join(home, sub)
        return [os.path.join(base, v, leaf) for v in vendors]
    cfg = os.path.join(home, ".config")
    cands = [os.path.join(cfg, v, "DevToolsActivePort") for v in ("google-chrome", "google-chrome-beta", "google-chrome-unstable", "chromium", "BraveSoftware/Brave-Browser")]
    cands.insert(4, os.path.join(home, "snap/chromium/common/chromium/DevToolsActivePort"))
    users_root = Path(wsl_users_root) if wsl_users_root is not None else Path("/mnt/c/Users")
    if users_root.is_dir():
        with contextlib.suppress(OSError):
            cands.extend(str(u / "AppData/Local/Google/Chrome/User Data/DevToolsActivePort") for u in sorted(users_root.iterdir()) if u.is_dir() and u.name.lower() not in {"public", "default", "default user", "all users"})
    return cands

def parse_devtools_active_port(path: PathLike) -> Optional[Tuple[int, str]]:
    with contextlib.suppress(OSError, UnicodeDecodeError, ValueError):
        p = Path(path)
        if p.is_file() and (raw := p.read_bytes()) and len(raw) <= 4096 and b"\r" not in raw and b"\x00" not in raw:
            txt = raw.decode("utf-8", errors="strict")
            lines = (txt[:-1] if txt.endswith("\n") else txt).split("\n")
            if len(lines) == 2 and (ps := lines[0]).isdigit() and 1 <= (port := int(ps)) <= 65535 and (ws := lines[1]) == ws.strip() and not any(c.isspace() for c in ws) and re.match(r"^/devtools/browser/[A-Za-z0-9._-]+$", ws):
                return port, ws
    return None

def _dtp_res(present=False, valid=False, reachable=False, state="unreachable", source=None, port=None, ws_path=None):
    return {"present": present, "valid": valid, "reachable": reachable, "state": state, "source": source, "port": port, "ws_path": ws_path}

def probe_chrome_devtools_fast(port_file: Optional[PathLike] = None, timeout: float = 0.25, *, cdp_url: Optional[str] = None, check_cdp_port: bool = True) -> Dict[str, Any]:
    eff_t = max(0.002, float(timeout))
    if port_file is not None:
        if not Path(port_file).is_file():
            return _dtp_res()
        if not (parsed := parse_devtools_active_port(port_file)):
            return _dtp_res(True, False, False, "invalid_endpoint", "DevToolsActivePort")
        ok = _probe_tcp_loopback(parsed[0], timeout=eff_t)
        return _dtp_res(True, True, ok, "ws_available" if ok else "stale", "DevToolsActivePort", parsed[0], parsed[1])
    deadline, tcp_port = time.monotonic() + eff_t, None
    if check_cdp_port:
        tcp_port = int(rp) if (rp := os.environ.get("AGY_BRIDGE_CDP_PORT", "").strip()).isdigit() and 1 <= int(rp) <= 65535 else 9222
        if cdp_url and (m := re.match(r"^https?://(?:127\.0\.0\.1|localhost|\[::1\]):(\d+)", str(cdp_url).strip(), re.I)) and 1 <= int(m.group(1)) <= 65535:
            tcp_port = int(m.group(1))
        if (rem := deadline - time.monotonic()) > 0 and _probe_tcp_loopback(tcp_port, timeout=max(0.002, min(eff_t, rem))):
            return _dtp_res(False, True, True, "tcp_ok", "cdp_tcp", tcp_port)
    first_present = None
    for cand in _devtools_active_port_candidates():
        if (rem := deadline - time.monotonic()) <= 0:
            break
        if os.path.isfile(cand):
            r = probe_chrome_devtools_fast(cand, timeout=max(0.002, min(eff_t, rem)))
            if r["valid"] and r["reachable"]:
                return r
            first_present = first_present or r
    return first_present or _dtp_res(port=tcp_port)

def _compact_funnel_jsonl(funnel_path, dry_run):
    t_before, out_rows, last_idx, rows_before = funnel_path.stat().st_size, [], {}, 0
    for obj in iter_jsonl(funnel_path):
        rows_before += 1
        if obj.get("action") == "would_deny" and obj.get("reason"):
            k, ep = ("would_deny", obj.get("reason"), obj.get("session_hash"), obj.get("event_type")), (_parse_iso_epoch(obj.get("ts") or obj.get("ts_utc")) or 0.0)
            if (prev := last_idx.get(k)) is not None and 0.0 <= (ep - prev[1]) <= 300.0:
                row = out_rows[prev[0]]
                row["suppressed_count"] = int(row.get("suppressed_count") or 0) + 1 + int(obj.get("suppressed_count") or 0)
                row["last_seen_ts"] = obj.get("last_seen_ts") or obj.get("ts") or obj.get("ts_utc")
                continue
            last_idx[k] = (len(out_rows), ep)
        out_rows.append(obj)
    enc = b"".join(_jsonl_bytes(r) for r in out_rows)
    if not dry_run and len(enc) < t_before:
        _atomic_write_bytes(funnel_path, enc)
    return {"compacted": True, "rows_before": rows_before, "rows_after": len(out_rows), "bytes_before": t_before, "bytes_after": len(enc), "bytes_saved": max(0, t_before - len(enc))}

def gc_bridge_storage(bridge_root: PathLike, *, archive_days: float = 7.0, compact_telemetry: bool = False, telemetry_dir: Optional[PathLike] = None, dry_run: bool = False, min_compress_bytes: int = 1024) -> Dict[str, Any]:
    import gzip as _gzip, hashlib
    root = Path(bridge_root).resolve()
    arch, cutoff, comp_n, skip_n, incomp_n, b0, b1 = root / "03_ARCHIVE", time.time() - max(0.0, float(archive_days)) * 86400.0, 0, 0, 0, 0, 0
    for p in (sorted(arch.rglob("*")) if arch.is_dir() else ()):
        if not p.is_file() or p.name.endswith(".tmp"):
            continue
        if p.suffix.lower() in _INCOMP_EXTS:
            incomp_n += 1
            continue
        with contextlib.suppress(OSError):
            st = p.stat()
            if st.st_mtime > cutoff or st.st_size < min_compress_bytes:
                skip_n += 1
            elif len(gz := _gzip.compress(raw := p.read_bytes(), compresslevel=9)) >= len(raw):
                incomp_n += 1
            else:
                b0 += st.st_size
                if not dry_run:
                    if hashlib.sha256(_gzip.decompress(gz)).hexdigest() != hashlib.sha256(raw).hexdigest():
                        raise RuntimeError(f"gc integrity mismatch for {p}")
                    _atomic_write_bytes(Path(f"{p}.gz"), gz, fsync=False, mtime=(st.st_atime, st.st_mtime))
                    p.unlink()
                comp_n, b1 = comp_n + 1, b1 + len(gz)
    fpath = (Path(telemetry_dir) if telemetry_dir is not None else (root.parent / "telemetry")) / "guard_funnel.jsonl"
    t_stats = _compact_funnel_jsonl(fpath, dry_run) if (compact_telemetry and fpath.is_file()) else {"compacted": False, "rows_before": 0, "rows_after": 0, "bytes_before": 0, "bytes_after": 0}
    return {"status": "OK", "command": "gc", "dry_run": bool(dry_run), "archive_days": float(archive_days), "compressed_files": comp_n, "skipped_files": skip_n, "skipped_incompressible": incomp_n, "bytes_before": b0, "bytes_after": b1, "bytes_saved": max(0, b0 - b1), "compression_ratio": round(b0 / max(1, b1), 2) if b0 > 0 else 1.0, "telemetry": t_stats}

def _is_flock_held(lock_path: PathLike) -> bool:
    p = Path(lock_path)
    if (fcntl is None and msvcrt is None) or not p.exists():
        return False
    for flags in ((os.O_RDONLY, os.O_RDWR) if fcntl is not None else (os.O_RDWR,)):
        fd = None
        try:
            fd = os.open(str(p), flags)
            flock_exclusive(fd, nonblocking=True)
            flock_unlock(fd)
            return False
        except OSError as exc:
            if fcntl is None or exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                return True
        finally:
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)
    return False

def _pid_alive(pid: Any) -> bool:
    try:
        return (p := int(pid)) > 0 and (os.kill(p, 0) is None or True)
    except (TypeError, ValueError):
        return False
    except OSError as exc:
        return isinstance(exc, PermissionError)

def proc_start_ticks(pid: Any, *, proc_root: str = "/proc") -> Optional[str]:
    with contextlib.suppress(TypeError, ValueError):
        if not isinstance(pid, bool) and (p := int(pid)) > 0 and (info := _parse_proc_stat_entry(os.path.join(proc_root, str(p), "stat"))):
            return info[2]
    return None

def pid_alive_exact(pid: Any, expected_start_ticks: Optional[str] = None, *, proc_root: str = "/proc") -> bool:
    if not _pid_alive(pid):
        return False
    if expected_start_ticks and str(expected_start_ticks).strip() and (cur := proc_start_ticks(pid, proc_root=proc_root)) is not None:
        return cur == str(expected_start_ticks).strip()
    return True

@functools.lru_cache(maxsize=4096)
def _parse_iso_epoch_cached(raw):
    global _LOCAL_TZ
    from datetime import datetime
    if (s := raw.strip()):
        with contextlib.suppress(ValueError):
            dt = datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith("Z") else s)
            if dt.tzinfo is None:
                _LOCAL_TZ = _LOCAL_TZ or datetime.now().astimezone().tzinfo
                dt = dt.replace(tzinfo=_LOCAL_TZ)
            return dt.timestamp()
    return None

def _parse_iso_epoch(val: Any) -> Optional[float]: return _parse_iso_epoch_cached(str(val)) if val else None

def classify_task_scenario(task: Mapping[str, Any]) -> str:
    scope, raw_in, raw_b, note = str(task.get("input_scope") or "").strip().lower(), int(task.get("raw_input_tokens_est") or 0), int(task.get("raw_input_bytes") or 0), str(task.get("note") or "").lower()
    if scope in _LARGE_SCOPES or "transport=bundle" in note or "transport=github-mcp" in note or (raw_in >= 4000 and raw_b >= 12000) or raw_b >= 20000:
        return "large_file_or_diff"
    return "short_deep_analysis_or_design" if (scope == "prompt_only" or int(task.get("bundle_tokens_est") or 0) <= 0) else "large_file_or_diff"

def iter_jsonl(path: PathLike) -> Iterator[Dict[str, Any]]:
    if (p := Path(path)).is_file():
        with contextlib.suppress(OSError), p.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.strip():
                    with contextlib.suppress(ValueError):
                        if isinstance(obj := json.loads(line), dict):
                            yield obj

def _row_epoch(row):
    return float(ep) if isinstance(ep := row.get("ts_epoch"), (int, float)) else next((t for k in ("ts_utc", "ts") if (t := _parse_iso_epoch(row.get(k))) is not None), None)

def append_jsonl_coalesced(path: PathLike, event: Dict[str, Any], *, coalesce_key: Optional[Tuple[Any, ...]] = None, window_s: float = 60.0, lock_path: Optional[PathLike] = None, max_tail_lines: int = 16) -> bool:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lpath = Path(lock_path) if lock_path is not None else target.parent / f".{target.name}.lock"
    ev_ep, lfd = (_row_epoch(event) or time.time()), os.open(str(lpath), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        flock_exclusive(lfd, nonblocking=False)
        if coalesce_key is not None and window_s > 0 and target.is_file() and (sz := target.stat().st_size) > 0:
            read_from = max(0, sz - 16384)
            with target.open("r+b") as fh:
                fh.seek(read_from)
                chunk, plen = fh.read(), 0
                if read_from > 0:
                    nl = chunk.find(b"\n")
                    plen, chunk = (nl + 1, chunk[nl + 1 :]) if nl >= 0 else (0, b"")
                lines = chunk.splitlines(keepends=True) if chunk else []
                for idx in range(len(lines) - 1, max(0, len(lines) - max(1, int(max_tail_lines))) - 1, -1):
                    if lines[idx].strip():
                        with contextlib.suppress(ValueError):
                            obj = json.loads(lines[idx].decode("utf-8", errors="replace"))
                            match = isinstance(obj, dict) and ((obj.get("action"), obj.get("reason"), obj.get("session_hash")) == coalesce_key if len(coalesce_key) == 3 else (isinstance(sig := obj.get("_coalesce_key"), list) and tuple(sig) == coalesce_key))
                            if match and (rp := _row_epoch(obj)) is not None and 0.0 <= (ev_ep - rp) <= window_s:
                                obj["suppressed_count"] = int(obj.get("suppressed_count") or 0) + 1
                                obj["last_seen_ts"] = event.get("ts") or event.get("ts_utc")
                                lines[idx] = _jsonl_bytes(obj)
                                tail, wpos = b"".join(lines), read_from + plen
                                fh.seek(wpos)
                                fh.write(tail)
                                fh.truncate(wpos + len(tail))
                                fh.flush()
                                return True
        out = dict(event)
        if coalesce_key is not None and len(coalesce_key) != 3:
            out["_coalesce_key"] = list(coalesce_key)
        with target.open("ab") as fh:
            fh.write(_jsonl_bytes(out))
            fh.flush()
        return False
    finally:
        flock_unlock(lfd)
        with contextlib.suppress(OSError):
            os.close(lfd)

def _is_omlx_loopback_url(llm_url: Optional[str]) -> bool:
    raw = str(llm_url or "").strip()
    if not raw:
        return False
    import urllib.parse
    try:
        parsed = urllib.parse.urlparse(raw)
    except ValueError:
        return False
    if (parsed.scheme or "").lower() != "http":
        return False
    host = (parsed.hostname or "").strip("[]").lower()
    return host in ("127.0.0.1", "localhost", "::1") and parsed.port == 9999

def _resolve_omlx_loopback_api_key(llm_url: Optional[str], *, env: Optional[Mapping[str, str]] = None) -> str:
    """Resolve local loopback oMLX (:9999) Bearer key from OMLX_API_KEY or ~/.omlx/settings.json."""
    if not _is_omlx_loopback_url(llm_url):
        return ""
    se = os.environ if env is None else env
    env_key = str(se.get("OMLX_API_KEY") or "").strip()
    if env_key:
        return env_key
    home_dir = Path(str(se.get("HOME") or Path.home())).expanduser()
    settings_path = home_dir / ".omlx" / "settings.json"
    with contextlib.suppress(OSError, ValueError, TypeError):
        if settings_path.is_file():
            data = json.loads(settings_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(data, dict):
                auth = data.get("auth")
                if isinstance(auth, dict):
                    key = auth.get("api_key")
                    if isinstance(key, str) and key.strip():
                        return key.strip()
    return ""

def build_local_llm_headers(api_key_env: Optional[str] = None, *, api_key: Optional[str] = None, content_type_json: bool = True, extra_headers: Optional[Mapping[str, str]] = None, llm_url: Optional[str] = None, env: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    h = {"Content-Type": "application/json"} if content_type_json else {}
    h.update({str(k): str(v) for k, v in (extra_headers or {}).items() if k and v is not None})
    se = os.environ if env is None else env
    sec = (api_key or "").strip() or (str(se.get(str(api_key_env).strip(), "")).strip() if api_key_env and str(api_key_env).strip() else "")
    if not sec and llm_url:
        sec = _resolve_omlx_loopback_api_key(llm_url, env=se)
    if sec:
        h["Authorization"] = f"Bearer {sec}"
    return h

def _extract_account_index(url):
    return int(m.group(1)) if (m := re.search(r"/u/(\d+)(?:/|$|\?|#)", str(url or "").strip())) else None

def _probe_tcp_loopback(port, timeout=0.25):
    import socket
    if 1 <= port <= 65535:
        with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    return False

def _parse_proc_stat_entry(stat_path):
    with contextlib.suppress(OSError, ValueError):
        raw = Path(stat_path).read_text(encoding="utf-8", errors="replace")
        lp, rp = raw.find("("), raw.rfind(")")
        rest = raw[rp + 1 :].split() if lp >= 0 and rp > lp else []
        if len(rest) > 19 and rest[19].strip():
            return raw[lp + 1 : rp], int(rest[1]), rest[19].strip()
    return None

def _parse_proc_cmdline_conversation(cmdline_path):
    with contextlib.suppress(OSError):
        args = [p.decode("utf-8", errors="ignore").strip() for p in Path(cmdline_path).read_bytes().split(b"\x00")]
        for i, a in enumerate(args):
            if a.startswith("--conversation="):
                return a.split("=", 1)[1].strip() or None
            if a == "--conversation" and i + 1 < len(args):
                return args[i + 1].strip() or None
    return None

def _resolve_agy_ancestor_identity(*, proc_root="/proc"):
    root, ppid = ("/proc" if proc_root is None else proc_root), os.getppid()
    if not root or not os.path.isdir(root):
        return ppid, "noproc", None
    cur, direct, seen = ppid, None, set()
    for hop in range(6):
        if cur <= 1 or cur in seen or (st := _parse_proc_stat_entry(os.path.join(root, str(cur), "stat"))) is None:
            break
        seen.add(cur)
        cid = _parse_proc_cmdline_conversation(os.path.join(root, str(cur), "cmdline"))
        if hop == 0:
            direct = (cur, st[2], cid)
        if st[0].startswith("agy"):
            return cur, st[2], cid
        cur = st[1]
    return direct if direct is not None else (ppid, "noproc", None)

def make_ancestor_resolver(get_proc_root: Any) -> Any:
    return lambda *, proc_root=None: _resolve_agy_ancestor_identity(proc_root=get_proc_root() if proc_root is None else proc_root)

def allocate_waterfill_budgets(sizes: Sequence[int], total_budget: int) -> List[int]:
    n, clean, budget = len(sizes), [max(0, int(s)) for s in sizes], max(0, int(total_budget))
    if n == 0 or budget == 0 or sum(clean) <= budget:
        return [0] * n if (n == 0 or budget == 0) else clean
    alloc, order, rem_b, rem_c = [0] * n, sorted(range(n), key=lambda i: clean[i]), budget, n
    for pos, idx in enumerate(order):
        if clean[idx] <= rem_b // rem_c:
            alloc[idx], rem_b, rem_c = clean[idx], rem_b - clean[idx], rem_c - 1
        else:
            base, rem = divmod(rem_b, len(tail := order[pos:]))
            for k, t_idx in enumerate(sorted(tail)):
                alloc[t_idx] = base + (1 if k < rem else 0)
            break
    return alloc

def trim_text_at_line_boundary(text: str, max_bytes: int, *, marker: str = "") -> str:
    limit = max(0, int(max_bytes))
    if limit == 0 or not text:
        return ""
    if len(raw := text.encode("utf-8")) <= limit:
        return text
    mark_b = marker.encode("utf-8") if marker else b""
    if (keep := limit - len(mark_b)) <= 0:
        return mark_b[:limit].decode("utf-8", errors="ignore")
    nl = (sliced := raw[:keep]).rfind(b"\n")
    return (sliced[: nl + 1] if nl > 0 else sliced).decode("utf-8", errors="ignore") + marker

def resolve_path_safe(candidate: PathLike, allowed_roots: Sequence[PathLike]) -> Path:
    if not (roots := [os.path.realpath(str(Path(r).expanduser())) for r in allowed_roots if r]):
        raise ValueError("allowed_roots must not be empty")
    real_target = os.path.realpath(str(Path(candidate).expanduser()))
    for root in roots:
        with contextlib.suppress(ValueError):
            if os.path.commonpath([root, real_target]) == root:
                return Path(real_target)
    raise ValueError(f"Path resolves outside allowed roots: {candidate}")

def non_interactive_subprocess_env(base_env: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.setdefault("GCM_INTERACTIVE", "never")
    env.setdefault("GIT_ASKPASS", "true")
    return env

def tail_ring_buffer(text: str, max_bytes: int = 2048) -> str:
    limit = max(0, int(max_bytes))
    return "" if (limit == 0 or not text) else (text if len(raw := text.encode("utf-8", errors="replace")) <= limit else raw[-limit:].decode("utf-8", errors="ignore"))

def safe_uds_sock_path(runtime_dir: PathLike, epoch_id: str) -> Path:
    import hashlib
    clean = re.sub(r"[^A-Za-z0-9_-]", "", str(epoch_id or ""))
    tag = clean if 0 < len(clean) <= 10 else hashlib.sha256(str(epoch_id or "ep").encode("utf-8")).hexdigest()[:10]
    cand = Path(runtime_dir) / f"e_{tag}.sock"
    return cand if len(str(cand).encode("utf-8")) <= 95 else Path(f"/tmp/ab-{os.getuid() if hasattr(os, 'getuid') else 0}") / f"e_{tag}.sock"

def uds_write_frame(sock: Any, obj: Any, max_bytes: int = 16_777_216) -> None:
    import struct
    if len(raw := _jsonl_bytes(obj)[:-1]) > max_bytes:
        raise ValueError(f"UDS frame exceeds {max_bytes} bytes")
    sock.sendall(struct.pack("!I", len(raw)) + raw)

def _recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        with contextlib.suppress(OSError):
            if (chunk := sock.recv(n - len(buf))):
                buf.extend(chunk)
                continue
        return None
    return bytes(buf)

def uds_read_frame(sock: Any, max_bytes: int = 16_777_216) -> Optional[Dict[str, Any]]:
    import struct
    if (hdr := _recv_exact(sock, 4)) is None:
        return None
    (length,) = struct.unpack("!I", hdr)
    if 0 < length <= max_bytes and (body := _recv_exact(sock, length)) is not None:
        with contextlib.suppress(UnicodeDecodeError, ValueError):
            return p if isinstance(p := json.loads(body.decode("utf-8")), dict) else None
    return None

def parse_antigravity_source_metadata(env: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    src, meta = (os.environ if env is None else env), {}
    with contextlib.suppress(ValueError, TypeError):
        if (raw := str(src.get("ANTIGRAVITY_SOURCE_METADATA") or "").strip()) and isinstance(d := json.loads(raw), dict):
            meta = d
    tcid = meta.get("tool", {}).get("conversationId") if isinstance(meta.get("tool"), dict) else None
    cid = str(meta.get("conversationId") or tcid or src.get("ANTIGRAVITY_CONVERSATION_ID") or "").strip() or None
    rcid = str(meta.get("rootConversationId") or "").strip() or None
    is_child = bool(cid and rcid and cid != rcid)
    return {"conversation_id": cid, "root_conversation_id": rcid, "is_child": is_child, "caller_kind": "child" if is_child else ("root" if (cid and rcid and cid == rcid) else ("standalone" if cid else "unknown"))}

def normalize_ws_lower(text: Any) -> str: return " ".join(str(text or "").split()).lower()

@functools.lru_cache(maxsize=1)
def _safety_rules():
    sec = r"(?:AIza[0-9A-Za-z_-]{20,}|gh[pousr]_[0-9A-Za-z]{20,}|github_pat_[0-9A-Za-z_]{20,}|sk-[A-Za-z0-9_-]{20,}|1//[0-9A-Za-z_-]{20,}|-----BEGIN\s+[A-Z0-9 ]+PRIVATE\s+KEY-----|(?:api[_-]?key|secret|token|password|passwd)\s*[:=]\s*['\"]?[A-Za-z0-9._/+=-]{12,})"
    return (("mutation_intent", re.compile(MUTATION_INTENT_PATTERN, re.I)), ("session_referential", re.compile(COMPLETION_SIGNAL_PATTERN, re.I)), ("explicit_bridge_orchestration", re.compile(COLLAB_SIGNAL_PATTERN, re.I)), ("references_local_context", re.compile(LOCAL_CONTEXT_HINT_PATTERN, re.I))), re.compile(r"https?://\S+", re.I), re.compile(sec, re.I)

def is_safe_for_background_predispatch_common(prompt: str, *, tier: str = "everyday", max_chars: int = 4000) -> Tuple[bool, str]:
    if not (text := str(prompt or "").strip()) or tier != "everyday" or len(text) > max_chars:
        return False, ("empty_prompt" if not text else ("not_everyday_tier" if tier != "everyday" else "exceeds_max_chars"))
    rules, url_re, sec_re = _safety_rules()
    scan = " ".join(url_re.sub(" ", text).split())
    if (hit := next((r for r, p in rules if p.search(scan)), None)):
        return False, hit
    return (False, "possible_inline_secret") if sec_re.search(text) else (True, "eligible")

_TIER0_LANG_PATTERNS = {
    ".py": rb"^(?:async[ \t]+def|def|class)[ \t]+([A-Za-z_][A-Za-z0-9_]*)",
    ".js": rb"^(?:export[ \t]+(?:default[ \t]+)?)?(?:async[ \t]+)?(?:function\*?|class|interface|type|enum)[ \t]+([A-Za-z_$][A-Za-z0-9_$]*)|^(?:export[ \t]+)?(?:const|let|var)[ \t]+([A-Za-z_$][A-Za-z0-9_$]*)[ \t]*=[ \t]*(?:async[ \t]+)?(?:\([^)\n]*\)[ \t]*=>|function\b)",
    ".go": rb"^(?:func[ \t]+(?:\([^)\n]+\)[ \t]+)?([A-Za-z_][A-Za-z0-9_]*)|type[ \t]+([A-Za-z_][A-Za-z0-9_]*)[ \t]+(?:struct|interface))",
    ".rs": rb"^(?:pub(?:\([^)\n]+\))?[ \t]+)?(?:async[ \t]+)?(?:unsafe[ \t]+)?(?:fn|struct|enum|trait|impl(?:<[^>\n]+>)?|mod)[ \t]+([A-Za-z_][A-Za-z0-9_]*)",
    ".c": rb"^(?:template[ \t]*<[^>\n]*>[ \t]*)?(?:class|struct|enum(?:[ \t]+class)?|namespace)[ \t]+([A-Za-z_][A-Za-z0-9_]*)|^(?:static[ \t]+|inline[ \t]+|virtual[ \t]+|explicit[ \t]+|constexpr[ \t]+)*(?:[A-Za-z_][A-Za-z0-9_:<>~*&]*[ \t]+){1,3}([A-Za-z_~][A-Za-z0-9_]*)[ \t]*\([^;\n]{0,120}\)[ \t]*(?:const|noexcept|override|final)?[ \t]*\{",
    ".md": rb"^#{1,4}[ \t]+([^\r\n]+)",
}
_TIER0_EXT_FAMILY = {
    ".py": ".py", ".ts": ".js", ".tsx": ".js", ".js": ".js", ".jsx": ".js", ".mjs": ".js",
    ".go": ".go", ".rs": ".rs", ".c": ".c", ".cc": ".c", ".cpp": ".c", ".h": ".c", ".hpp": ".c", ".md": ".md",
}

@functools.lru_cache(maxsize=8)
def _tier0_regex(fam: str):
    pat = _TIER0_LANG_PATTERNS.get(fam)
    return re.compile(pat, re.M) if pat else None

def _scan_tier0_hits(raw: bytes, pat: Any, is_md: bool) -> List[Tuple[str, int]]:
    prev, ln, hits = 0, 1, []
    for m in pat.finditer(raw):
        st = m.start()
        ln += raw.count(b"\n", prev, st)
        prev = st
        grp = next((g for g in m.groups() if g is not None), b"")
        name = grp.decode("utf-8", errors="replace").strip()
        if is_md:
            name = "_".join(name.rstrip("#").strip().split())[:32]
        if name:
            hits.append((name, ln))
    return hits

def build_tier0_file_map(path: PathLike, rel_label: str, max_symbols: int = 12) -> Tuple[int, str, str]:
    """O(N) incremental byte-regex cross-language file map returning (line_count, sha256_hex, compact_map_str)."""
    try:
        raw = Path(path).read_bytes()
    except OSError:
        return 0, "", ""
    return tier0_snapshot_map(raw, rel_label or str(path), max_symbols)


def tier0_snapshot_map(raw: bytes, rel_label: str, max_symbols: int = 12, *, first_line: int = 1) -> Tuple[int, str, str]:
    """Build a local outline from the already-authorized bytes, never reopening a path."""
    import hashlib
    sha = hashlib.sha256(raw).hexdigest()
    lc = 0 if not raw else (raw.count(b"\n") + (0 if raw.endswith(b"\n") else 1))
    fam = _TIER0_EXT_FAMILY.get(os.path.splitext(rel_label)[1].lower())
    cap = max(1, int(max_symbols))
    hits: List[Tuple[str, int]] = []
    if fam and (pat := _tier0_regex(fam)) is not None and raw:
        hits = _scan_tier0_hits(raw, pat, fam == ".md")
        if fam == ".py" and len(hits) <= 2 and lc >= 40:
            sub_hits = _scan_tier0_hits(raw, re.compile(rb"^[ \t]{2,4}(?:async[ \t]+def|def)[ \t]+([A-Za-z_][A-Za-z0-9_]*)", re.M), False)
            if sub_hits:
                hits = sorted(hits + sub_hits, key=lambda it: it[1])
    if hits:
        spans = [(hits[i][0], hits[i][1], max(hits[i][1], (hits[i + 1][1] - 1) if (i + 1 < len(hits)) else lc)) for i in range(len(hits))]
        if len(spans) > cap:
            keep = sorted(sorted(range(len(spans)), key=lambda i: (-(spans[i][2] - spans[i][1]), spans[i][1]))[:cap])
            spans = [spans[i] for i in keep]
        body = ", ".join(f"{nm}:L{s + first_line - 1}-L{e + first_line - 1}" for nm, s, e in spans)
    else:
        body = f"L{first_line}-L{first_line + max(1, lc) - 1}"
    return lc, sha, f"{rel_label} ({lc}L): {body}"


_PROXY_FLAG_PORT_RE = re.compile(r"(?:^|[=/@])(?:[A-Za-z0-9_.-]+|\[[0-9a-fA-F:]+\]):(\d{1,5})(?:$|[/?#])")
_CHROME_PID_CACHE: Dict[str, Tuple[int, Optional[str], float]] = {}


def probe_slot_locks_fast(
    bridge_root: Optional[PathLike] = None,
    max_parallel: Optional[int] = None,
    max_heavy: Optional[int] = None,
) -> Dict[str, Any]:
    """Non-blocking flock probe for slot_{0..k-1}.lock and heavy_{0..h-1}.lock."""
    k = resolve_max_parallel_tabs(explicit=max_parallel)
    h = resolve_max_heavy_tabs(explicit=max_heavy, max_slots=k)
    sdir = resolve_bridge_root(bridge_root) / "00_STATE"
    legacy = _is_flock_held(sdir / "browser_harness.lock")
    bdir = sdir / "browser_slots"
    busy = [i for i in range(k) if _is_flock_held(bdir / f"slot_{i}.lock")]
    h_busy = [i for i in range(h) if _is_flock_held(bdir / f"heavy_{i}.lock")]
    return {
        "max_slots": k,
        "busy_slots": len(busy),
        "free_slots": 0 if legacy else max(0, k - len(busy)),
        "busy_slot_ids": busy,
        "legacy_lock_held": legacy,
        "all_busy": legacy or len(busy) >= k,
        "max_heavy_slots": h,
        "heavy_busy_slots": len(h_busy),
        "heavy_free_slots": 0 if legacy else max(0, h - len(h_busy)),
        "heavy_busy_slot_ids": h_busy,
        "heavy_all_busy": legacy or len(h_busy) >= h,
    }


def resolve_git_common_dir(path: PathLike) -> Optional[str]:
    """Resolve canonical realpath of the git common directory for a worktree or file path."""
    p_str = str(path or "").strip()
    if not p_str:
        return None
    cand = Path(p_str)
    cwd = cand if cand.is_dir() else cand.parent
    if not cwd.is_dir():
        return None
    with contextlib.suppress(OSError, ValueError, RuntimeError, TimeoutError):
        proc = _run_git(cwd, ["rev-parse", "--git-common-dir"], timeout=1.0)
        if proc.returncode == 0 and (raw := proc.stdout.strip()):
            gp = Path(raw)
            if not gp.is_absolute():
                gp = cwd / gp
            return os.path.realpath(str(gp))
    return None


def digest_workspace_hash(workspace_path: PathLike) -> str:
    """Full, canonical workspace identity for digest isolation (not a telemetry prefix)."""
    import hashlib
    path = os.path.realpath(os.path.expanduser(os.fspath(workspace_path)))
    return hashlib.sha256(path.encode("utf-8")).hexdigest()


def is_digest_cached_on_disk(
    bridge_root: Optional[PathLike],
    digest_key: str,
    expected_sha_prefix: Optional[str] = None,
) -> bool:
    """Return True when 04_SNAPSHOTS/digests/<key[:16]>.md exists, is non-empty, and matches optional SHA prefix."""
    k = str(digest_key or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{16,64}", k):
        return False
    ddir = resolve_bridge_root(bridge_root) / "04_SNAPSHOTS" / "digests"
    stem = k[:16]
    md_p = ddir / f"{stem}.md"
    try:
        if not md_p.is_file() or md_p.stat().st_size <= 0:
            return False
        if not md_p.read_text(encoding="utf-8", errors="replace").strip():
            return False
    except OSError:
        return False
    if expected_sha_prefix is None or not str(expected_sha_prefix).strip():
        return True
    want = str(expected_sha_prefix).strip().lower()
    if len(want) < 8:
        return False
    meta_p = ddir / f"{stem}.meta.json"
    try:
        meta = json.loads(meta_p.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError, TypeError):
        return False
    if not isinstance(meta, dict):
        return False
    for fk in ("file_sha256", "artifact_content_sha256"):
        val = str(meta.get(fk) or "").strip().lower()
        if len(val) >= 8 and (val.startswith(want) or want.startswith(val)):
            return True
    fhashes = meta.get("file_hashes")
    if isinstance(fhashes, Mapping) and len(fhashes) == 1:
        for v in fhashes.values():
            val = str(v or "").strip().lower()
            if len(val) >= 8 and (val.startswith(want) or want.startswith(val)):
                return True
    return False


def read_web_circuit_breaker(
    bridge_root: Optional[PathLike] = None,
    *,
    now: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """Read <bridge_root>/00_STATE/web_circuit_breaker.json; return active breaker dict iff unexpired."""
    bp = resolve_bridge_root(bridge_root) / "00_STATE" / "web_circuit_breaker.json"
    cur_now = float(now) if now is not None else time.time()
    try:
        if not bp.is_file():
            return None
        raw = json.loads(bp.read_text(encoding="utf-8", errors="replace"))
        if not isinstance(raw, dict):
            return None
        exp = raw.get("expires_at_ts")
        if exp is None or isinstance(exp, bool):
            return None
        if float(exp) > cur_now:
            return raw
    except (OSError, ValueError, TypeError):
        return None
    return None


def _read_cmdline_args(cmdline_path: str) -> Optional[List[str]]:
    with contextlib.suppress(OSError), open(cmdline_path, "rb") as fh:
        raw = fh.read(8192)
        if raw:
            return [part.decode("utf-8", errors="ignore").strip() for part in raw.split(b"\x00") if part]
    return None


def _extract_chrome_proxy_port(args: Sequence[str]) -> Optional[int]:
    for idx, arg in enumerate(args):
        val: Optional[str] = None
        if arg.startswith("--proxy-server="):
            val = arg.split("=", 1)[1].strip()
        elif arg == "--proxy-server" and idx + 1 < len(args):
            val = args[idx + 1].strip()
        if val:
            cleaned = val.strip().strip("\"'")
            for part in re.split(r"[;,]", cleaned):
                m = _PROXY_FLAG_PORT_RE.search(part.strip().strip("\"'"))
                if m and 1 <= (port := int(m.group(1))) <= 65535:
                    return port
    return None


def _is_main_chrome_args(args: Sequence[str]) -> bool:
    if not args:
        return False
    exe_l = args[0].lower()
    if not any(tok in exe_l for tok in ("chrome", "chromium", "brave", "msedge")):
        return False
    return not any(a.startswith("--type=") for a in args[1:])


def _find_chrome_cmdline(proc_root: str) -> Tuple[Optional[int], Optional[List[str]]]:
    now_m = time.monotonic()
    cache_key = f"{proc_root}:{os.geteuid() if hasattr(os, 'geteuid') else 0}"
    cached = _CHROME_PID_CACHE.get(cache_key)
    if cached is not None and (now_m - cached[2]) <= 5.0:
        cpid, cticks, _ = cached
        if pid_alive_exact(cpid, cticks, proc_root=proc_root):
            cargs = _read_cmdline_args(os.path.join(proc_root, str(cpid), "cmdline"))
            if cargs and _is_main_chrome_args(cargs):
                return cpid, cargs
        _CHROME_PID_CACHE.pop(cache_key, None)

    if not os.path.isdir(proc_root):
        return None, None
    best: Tuple[int, Optional[int], Optional[List[str]]] = (-1, None, None)
    with contextlib.suppress(OSError), os.scandir(proc_root) as it:
        for ent in it:
            if not ent.name.isdigit():
                continue
            comm_p = os.path.join(ent.path, "comm")
            if os.path.isfile(comm_p):
                with contextlib.suppress(OSError), open(comm_p, "rb") as cfh:
                    cname = cfh.read(32).lower()
                if not any(tok in cname for tok in (b"chrom", b"brave", b"edge")):
                    continue
            args = _read_cmdline_args(os.path.join(ent.path, "cmdline"))
            if not args or not _is_main_chrome_args(args):
                continue
            has_nonzero_cdp = any(
                (a.startswith("--remote-debugging-port=") and a.split("=", 1)[1].strip() not in ("", "0"))
                or (a == "--remote-debugging-port" and i + 1 < len(args) and args[i + 1].strip() not in ("", "0"))
                for i, a in enumerate(args[1:], 1)
            )
            score = 2 if has_nonzero_cdp else (1 if any(a.startswith("--proxy-server") for a in args[1:]) else 0)
            if score > best[0]:
                best = (score, int(ent.name), args)
                if score == 2:
                    break
    if best[1] is not None:
        _CHROME_PID_CACHE[cache_key] = (best[1], proc_start_ticks(best[1], proc_root=proc_root), now_m)
    return best[1], best[2]


def audit_chrome_proxy_split_brain(
    chrome_pid: Optional[int] = None,
    expected_port: Optional[int] = None,
    check_7897_listener: bool = True,
    *,
    proc_root: str = "/proc",
    port_probe: Optional[Any] = None,
) -> Dict[str, Any]:
    """Audit Chrome --proxy-server= port vs expected_port or active 127.0.0.1:7897 listener."""
    exp_port: Optional[int] = None
    if expected_port is not None and not isinstance(expected_port, bool):
        with contextlib.suppress(TypeError, ValueError):
            if 1 <= (ep := int(expected_port)) <= 65535:
                exp_port = ep
    elif (raw_ep := os.environ.get("AGY_BRIDGE_EXPECTED_PROXY_PORT", "").strip()).isdigit():
        if 1 <= (ep := int(raw_ep)) <= 65535:
            exp_port = ep

    found_pid: Optional[int] = None
    args: Optional[List[str]] = None
    if chrome_pid is not None and not isinstance(chrome_pid, bool):
        with contextlib.suppress(TypeError, ValueError):
            if (cp := int(chrome_pid)) > 0:
                found_pid = cp
                args = _read_cmdline_args(os.path.join(proc_root, str(cp), "cmdline"))
    else:
        found_pid, args = _find_chrome_cmdline(proc_root)

    chrome_found = args is not None
    actual_port = _extract_chrome_proxy_port(args) if args else None
    listener_7897: Optional[bool] = None
    split_brain = False
    reason = "ok"

    if chrome_found and exp_port is not None and actual_port is not None:
        if actual_port != exp_port:
            split_brain = True
            reason = f"proxy_split_brain:{actual_port}!={exp_port}"
    elif check_7897_listener and actual_port == 7890:
        listener_7897 = bool(port_probe(7897)) if callable(port_probe) else _probe_tcp_loopback(7897, timeout=0.01)
        if listener_7897:
            split_brain = True
            reason = "proxy_split_brain:7890!=7897"

    return {
        "split_brain": split_brain,
        "reason": reason,
        "chrome_pid": found_pid,
        "actual_port": actual_port,
        "expected_port": exp_port,
        "listener_7897": listener_7897,
    }


ERROR_REMEDIATION_HINTS: Dict[str, str] = {
    "AUTH_ERROR": "Sign in to https://gemini.google.com in Chrome, then run `agy-bridge doctor`.",
    "AUTH_OR_CHECKPOINT_REQUIRED": "Complete the sign-in or approval prompt in Chrome, then retry.",
    "SURFACE_MISMATCH": "Switch the Gemini composer back to Chat surface and retry.",
    "TASK_QUOTA_EXHAUSTED": "Gemini Task quota is exhausted; switch to Chat surface or use a local model.",
    "POOL_BUSY": "All warm pool tabs are busy; retry shortly or raise `relay_pool_size` in guard.json.",
    "CIRCUIT_OPEN": "Web Gemini circuit breaker is open; check proxy/login and run `agy-bridge browser status`.",
    "UPLOAD_ERROR": "Verify Chrome is on gemini.google.com/app and retry with `--debug-upload`.",
    "TIMEOUT_ERROR": "Retry with a larger `--timeout` or recover via `agy-bridge pull-doc --latest --collect`.",
    "AIRGAP_BLOCKED": "Repository airgap policy blocks external upload; use a loopback local model.",
    "TAB_UNAVAILABLE": "Open Chrome remote debugging (`chrome://inspect/#remote-debugging`) or run `agy-bridge browser start`.",
    "DAEMON_UNAVAILABLE": "Restart the warm pool daemon via `agy-bridge daemon start`.",
    "PREVIEW_INVALIDATED": "Files, target, or policy changed since preview; re-run `agy-bridge run --preview`.",
}


def get_error_remediation_hint(error_code: Optional[str]) -> str:
    """Return a static, secret-free remediation hint for a known stable error code."""
    key = str(error_code or "").strip().upper()
    return ERROR_REMEDIATION_HINTS.get(key, "")


_APPROVAL_RANK: Dict[str, int] = {"allow": 0, "ask": 1, "deny": 2}


def _strict_bool_flag(raw: Any, default: bool) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    raise ValueError(f"Expected boolean policy flag, got {type(raw).__name__}")


def resolve_effective_session_policy(
    base_policy: Optional[Mapping[str, Any]],
    session_override: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Combine repo/host policy with a session override monotonically (can only tighten, never loosen)."""
    base = dict(base_policy or {})
    ovr = dict(session_override or {})
    base_airgap = _strict_bool_flag(base.get("airgap"), False)
    ovr_airgap = _strict_bool_flag(ovr.get("airgap"), False)
    base_ro = _strict_bool_flag(base.get("readonly"), False)
    ovr_ro = _strict_bool_flag(ovr.get("readonly"), False)
    base_mode = str(base.get("approval_mode") or "allow").strip().lower()
    if base_mode not in _APPROVAL_RANK:
        base_mode = "ask"
    raw_ovr_mode = ovr.get("approval_mode")
    ovr_mode = base_mode if raw_ovr_mode is None else str(raw_ovr_mode).strip().lower()
    if ovr_mode not in _APPROVAL_RANK:
        ovr_mode = "ask"
    eff_mode = ovr_mode if _APPROVAL_RANK[ovr_mode] >= _APPROVAL_RANK[base_mode] else base_mode
    eff_airgap = base_airgap or ovr_airgap
    eff_ro = base_ro or ovr_ro
    return {
        "airgap": eff_airgap,
        "readonly": eff_ro,
        "approval_mode": eff_mode,
        "tightened": (eff_airgap != base_airgap) or (eff_ro != base_ro) or (eff_mode != base_mode),
    }
