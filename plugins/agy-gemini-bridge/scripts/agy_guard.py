#!/usr/bin/env python3
"""Dual-platform (AGY / Claude Code) context offload guard hook."""

from __future__ import annotations
import os, sys

_PRE_READ_STDIN, _PRE_PARSED_PAYLOAD = None, None
_VALID_PLATFORMS = ("agy", "claude")
_VALID_EVENTS = ("SessionStart", "PreInvocation", "PreToolUse", "PostToolUse", "UserPromptSubmit", "Stop")
_READ_TOOL_NAMES = frozenset({"read_file", "Read", "mcp_agy-fast_fast_read_slices", "fast_read_slices", "agy-fast:fast_read_slices", "agy-fast.fast_read_slices", "view_file"})
_DISPATCH_TOOL_NAMES = frozenset({"swarm", "invoke_subagent", "run_workflow"})
_WEB_SEARCH_TOOL_NAMES = frozenset({"search_web", "WebSearch"})
_SEARCH_TOOL_NAMES = frozenset({"Grep", "grep_search", "mcp_agy-fast_fast_batch_search", "fast_batch_search", "agy-fast:fast_batch_search", "agy-fast.fast_batch_search", "mcp_agy-fast_fast_search", "fast_search", "agy-fast:fast_search", "agy-fast.fast_search"}) | _WEB_SEARCH_TOOL_NAMES
_BRIDGE_MCP_TOOL_NAMES = frozenset({"mcp_agy-gemini-bridge_bridge_run", "mcp_agy-gemini-bridge_bridge_jobs", "bridge_run", "bridge_jobs"})
_PRE_CMD_TOOL_NAMES = frozenset({"run_command"})
_FAST_ALLOW = {"claude": '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"allow"}}\n', "agy": '{"decision":"allow"}\n'}

def _fast_parse_cli(argv):
    plat, ev, it = "agy", None, iter(argv)
    for a in it:
        if a in ("--platform", "--event") and (v := next(it, None)) is not None:
            plat, ev = (v.strip().lower(), ev) if a == "--platform" else (plat, v.strip())
        elif a.startswith(("--platform=", "--event=")):
            k, v = a.split("=", 1)
            plat, ev = (v.strip().lower(), ev) if k == "--platform" else (plat, v.strip())
    return (plat, ev) if plat in _VALID_PLATFORMS and (ev is None or ev in _VALID_EVENTS) else None

if __name__ == "__main__" and os.environ.get("AGY_GUARD_DISABLE_FAST_EXIT") != "1" and (_cli := _fast_parse_cli(sys.argv[1:])) is not None:
    _fp_plat, _fp_ev = _cli
    try:
        _s0 = (_PRE_READ_STDIN := sys.stdin.read()).strip()
    except Exception:
        _s0 = ""
    if (not _s0 or _s0 == "{}") and _fp_ev not in ("SessionStart", "Stop"):
        sys.stdout.write(_FAST_ALLOW[_fp_plat] if _fp_ev == "PreToolUse" else "{}\n")
        sys.stdout.flush()
        sys.exit(0)
    if _s0.startswith("{"):
        import json as _fj
        with __import__("contextlib").suppress(Exception):
            _PRE_PARSED_PAYLOAD = _p0 = _fj.loads(_s0)
            if isinstance(_p0, dict) and (_fp_ev or str(_p0.get("hookEventName") or _p0.get("hook_event_name") or "").strip()) == "PreToolUse":
                _tc0 = _p0.get("toolCall")
                _tn0 = str((_tc0.get("name") if isinstance(_tc0, dict) else _p0.get("tool_name")) or "").strip()
                if _tn0 != "call_mcp_tool" and _tn0 not in _READ_TOOL_NAMES and _tn0 not in _DISPATCH_TOOL_NAMES and _tn0 not in _SEARCH_TOOL_NAMES and _tn0 not in _BRIDGE_MCP_TOOL_NAMES and _tn0 not in _PRE_CMD_TOOL_NAMES:
                    sys.stdout.write(_FAST_ALLOW[_fp_plat])
                    sys.stdout.flush()
                    sys.exit(0)

import contextlib, hashlib, json, math, re, time
_GUARD_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if _GUARD_REPO_ROOT not in sys.path:
    sys.path.insert(0, _GUARD_REPO_ROOT)

from _bridge_util import (  # noqa: E402
    COLLAB_SIGNAL_PATTERN, COMPLETION_SIGNAL_PATTERN, LOCAL_CONTEXT_HINT_PATTERN, MUTATION_INTENT_PATTERN,
    _atomic_write_bytes, _atomic_write_json, _devtools_active_port_candidates, _ensure_secure_dir, _env_flag,
    _home_dir, _is_flock_held, _local_today_str, _parse_iso_epoch, _probe_tcp_loopback,
    _resolve_funnel_max_archives as _funnel_max_archives, _resolve_funnel_max_bytes as _funnel_max_bytes,
    _rotate_funnel_if_needed, _utc_now_iso, flock_exclusive as _flock_ex, flock_unlock as _flock_un,
    is_safe_for_background_predispatch_common, load_guard_config_file, load_guard_config_normalized,
    make_ancestor_resolver as _make_ancestor_resolver, normalize_trigger_sensitivity as _normalize_trigger_sensitivity,
    normalize_ws_lower, parse_antigravity_source_metadata, parse_devtools_active_port,
    probe_chrome_devtools_fast, resolve_bridge_root as _util_bridge_root, resolve_max_heavy_tabs,
    resolve_max_parallel_tabs, trim_text_at_line_boundary, uds_write_frame, uuid4_str as _uuid4_str,
    build_tier0_file_map, is_digest_cached_on_disk, probe_slot_locks_fast, resolve_git_common_dir,
)

GUARD_VERSION = "3.2.0"
POLICY_VERSION = "3.2.0-autopilot"
SCHEMA_VERSION, FUNNEL_SCHEMA_VERSION = "1.0.0", 2
REMINDER_DRIFT_HINT = "[agy-guard] Long session (>6 turns): verify task goal, avoid scope drift, and offload heavy reads/audits via mcp_agy-gemini-bridge_bridge_run."
DEFAULT_FUNNEL_MAX_BYTES, DEFAULT_FUNNEL_MAX_ARCHIVES, BRIDGE_IN_PROGRESS_TTL_SECONDS, BRIDGE_IN_PROGRESS_ACTIVE_TTL_SECONDS = 15 * 1024 * 1024, 5, 900, 90.0
VALID_DECISION_ACTIONS = ("none", "nudge", "would_deny", "deny")
VALID_DECISION_REASONS = frozenset({"heavy_intent_prompt", "everyday_intent_prompt", "below_threshold", "sliced_within_budget", "large_file_budget_reached", "cumulative_budget_soft", "cumulative_budget_reached", "unknown_width", "bridge_in_progress", "override_local_only", "whitelisted"})
VALID_STOP_AUDIT_RESULTS = ("collected", "pack_or_relay_uncollected", "background_in_flight", "not_applicable")
VALID_PLATFORMS, VALID_EVENTS = _VALID_PLATFORMS, _VALID_EVENTS
VALID_MODES, _ACTIVE_MODES = ("off", "shadow", "advisory", "hybrid", "enforce"), frozenset({"advisory", "hybrid", "enforce"})
VALID_TRIGGER_SENSITIVITIES, DEFAULT_TRIGGER_SENSITIVITY = ("conservative", "balanced", "proactive"), "balanced"
EXEMPT_ENV_VARS = ("AGY_DISABLE_BRIDGE_GUARD_HOOK", "AGY_BRIDGE_INTERNAL_CALL", "AGY_CICD_WATCHDOG_ACTIVE")
READ_TOOLS = frozenset({"read_file", "Read", "mcp_agy-fast_fast_read_slices", "fast_read_slices", "view_file"})
CMD_TOOLS = frozenset({"run_command", "Bash", "bash", "mcp_agy-fast_fast_run_checks", "fast_run_checks"})
SEARCH_TOOLS = _SEARCH_TOOL_NAMES
_WEB_SEARCH_TOOLS = _WEB_SEARCH_TOOL_NAMES
_HOT_DIGEST_EXTS = frozenset({".py", ".ts", ".tsx", ".js", ".jsx", ".cpp", ".cc", ".h", ".hpp", ".go", ".rs", ".java", ".vue", ".svelte", ".md"})
_PRE_DIGEST_CODE_EXTS = _HOT_DIGEST_EXTS | frozenset({".c", ".sh", ".rb", ".sql"})
_HOT_SKIP_SEGS = ("/.git/", "/node_modules/", "/__pycache__/", "/.pytest_cache/")
BRIDGE_MCP_TOOLS = frozenset({"mcp_agy-gemini-bridge_bridge_run", "mcp_agy-gemini-bridge_bridge_jobs", "bridge_run", "bridge_jobs"})
WIDE_READ_THRESHOLD, LARGE_FILE_LINE_THRESHOLD, LARGE_FILE_SCAN_CAP, LARGE_FILE_COUNT_LIMIT = 150, 300, 2005, 2
CUM_LINES_SOFT_LIMIT, CUM_LINES_HARD_LIMIT, CUM_BYTES_SOFT_LIMIT, CUM_BYTES_HARD_LIMIT = 600, 900, 30 * 1024, 45 * 1024
PER_FILE_SLICE_PROMOTE_LINES, SESSION_TTL_SECONDS, SESSION_MAP_TTL_SECONDS = 180, 86400, 86400
MAX_SESSION_FILES, MAX_SESSION_BYTES, ENV_CACHE_TTL_SECONDS, MAX_SEEN_TOOL_IDS, MAX_TRACKED_FILES = 500, 64 * 1024, 120, 64, 64
_PROC_ROOT, VALID_BRIDGE_STATUSES = "/proc", ("idle", "in_progress", "collected")
WHITELIST_SEGMENTS = ("/.gemini/antigravity-cli/brain/", "/.gemini/antigravity/brain/", "/.gemini/config/", "/.gemini/cache/", "/.gemini/antigravity-cli/builtin/", "/skills/", "/artifacts/", "/brain/", "/03_ARCHIVE/", "/02_OUTBOX/")
WHITELIST_TELEMETRY_FILENAMES = frozenset({"guard_funnel.jsonl", "offload_events.jsonl", "latest_report.md", "latest_report.json", "x_publish_draft.md", "baseline_before_bridge.json"})
_resolve_agy_ancestor_identity = _make_ancestor_resolver(lambda: _PROC_ROOT)

class _LazyRegex:
    """Lazy-compiling regex proxy deferring re.compile until first use."""
    __slots__ = ("_pattern", "_flags", "_compiled")
    def __init__(self, pattern, flags=0): self._pattern, self._flags, self._compiled = pattern, flags, None
    @property
    def pattern(self): return self._pattern
    @property
    def flags(self): return int(self._compiled.flags) if self._compiled is not None else (self._flags | re.UNICODE)
    @property
    def is_compiled(self): return self._compiled is not None
    def __getattr__(self, name):
        if self._compiled is None:
            self._compiled = re.compile(self._pattern, self._flags)
        return getattr(self._compiled, name)

_REGEX_SPECS = (
    ("ARCHIVE_RESULT_RE", r"(?:^|/)(?:03_ARCHIVE|02_OUTBOX)/.*\.result\.md$", 0),
    ("WORKER_BRIEF_RE", r"(?:^\s*\u4f60\u662f[^\n]{0,160}(?:Swarm|swarm)|^\s*\[(?:Stage|Worker|Subagent|Daemon)[^\]]{0,240}\]|\bSwarm Worker\b|^\s*You are this swarm's\b|^\s*You are [^\n]{0,80}\b(?:worker|subagent)\b|<!--\s*AGY_BRIDGE_META\b|^\s*#\s*Task:\s*|^\s*#{1,3}\s*(?:Subagent|Worker|Swarm|Stage)\b|^\s*(?:\u3010(?:\u5b50\u4efb\u52a1|\u5b50\u4ee3\u7406|Worker|Swarm)|\u8bf7\u4f5c\u4e3a(?:\u5b50\u4ee3\u7406|\u5b50\u667a\u80fd\u4f53|Swarm|Worker))|<(?:\s*)?(?:subagent_task|worker_instructions)\b)", re.I | re.M),
    ("AUTOMATED_BANNER_RE", r"(?:^\s*\[agyd\b|^\s*\u3010\u526f\u624b\u88c1\u51b3\u3011)", re.I),
    ("OVERRIDE_RE", r"(?:local-only|(?:\u4e0d\u8d70|\u4e0d\u7528|\u4e0d\u8981\u7528|\u65e0\u9700\u7528|\u7981\u7528|\u5173\u95ed|\u8df3\u8fc7)\s*bridge|(?<![A-Za-z])(?:skip|no|disable|without)\s+bridge(?![A-Za-z]))", re.I),
    ("CLAUSE_SPLIT_RE", r"[\uff0c,\u3002;\uff1b!\uff01?\uff1f\n]|\.(?=\s|$)|(?:\s+(?:but|however|instead)\s+)|(?:\u4f46\u662f|\u4f46|\u4e0d\u8fc7|\u800c\u662f)", re.I),
    ("NEGATION_CLAUSE_RE", r"(?:\u4e0d\u8981|\u65e0\u9700|\u4e0d\u7528|\u4e0d\u5fc5|(?<![\u533a\u7279\u5dee\u8bc6\u5224\u9274\u7c7b\u7ea7\u6027\u544a\u522b\u79bb\u5206])\u522b(?![\u4eba\u7684\u5904\u79bb])|\u7981\u6b62|\u8df3\u8fc7|\u514d\u4e8e|\u4e0d\u505a|\u4e0d\u8fdb\u884c|\u4e0d\u8dd1|\u4e0d\u9700\u8981|(?<![A-Za-z])(?:no|not|without|skip|avoid|don't|do\s+not|never)(?![A-Za-z]))\s*(?:\u518d|\u53bb|\u505a|\u8dd1|\u8fdb\u884c|\u6267\u884c|\u7528|do|run|use)?", re.I),
    ("EXPLICIT_LIGHT_PHRASE_RE", r"(?:(?:\u628a|\u5c06)?\u7b2c?\s*\d+\s*\u884c[^\n]{0,20}(?:\u6539|\u6362|\u5220|\u52a0)|\u6539(?:\u4e00\u4e0b|\u4e3a|\u6210)\s*[^\n]{0,18}(?:\u7248\u672c\u53f7|\u62fc\u5199|\u9519\u522b\u5b57|\u53d8\u91cf\u540d)|\u6539\u8fd9(?:\u4e00|\u4e2a)\u51fd\u6570|\u53ea\u6539(?:\u8fd9|\u90a3)?(?:\u4e00|1)(?:\u5904|\u884c|\u4e2a\u6587\u4ef6)|\u5c0f\u6539\u4e00\u4e0b|(?<![A-Za-z])(?:fix\s+(?:a\s+|the\s+)?typo|(?:fix|edit|change|only)\s+(?:on\s+)?lines?\s+\d{1,7}(?:\s*[-\u2013]\s*\d{1,7})?|bump\s+version|rename\s+(?:this|the)\s+(?:var|function|symbol)|single[-\s]{0,4}line\s+fix|one-?liner|quick\s+fix|hotfix\s+line)(?![A-Za-z]))", re.I),
    ("LIGHT_EDIT_ANCHOR_RE", r"(?:(?:\u628a|\u5c06)?\u7b2c?\s*\d+\s*\u884c[^\n]{0,20}(?:\u6539|\u6362|\u5220|\u52a0)|\u7b2c\s*\d+\s*\u884c|\u6539(?:\u4e00\u4e0b|\u4e3a|\u6210)\s*[^\n]{0,18}(?:\u7248\u672c\u53f7|\u62fc\u5199|\u9519\u522b\u5b57|\u53d8\u91cf\u540d)|\u6539\u8fd9(?:\u4e00|\u4e2a)\u51fd\u6570|\u53ea\u6539(?:\u8fd9|\u90a3)?(?:\u4e00|1)(?:\u5904|\u884c|\u4e2a\u6587\u4ef6)|\u5c0f\u6539\u4e00\u4e0b|(?<![A-Za-z0-9_.-])[A-Za-z0-9_.-]{1,80}\.[A-Za-z]{1,6}:\d{1,7}(?:-\d{1,7})?|(?<![A-Za-z])(?:fix\s+(?:a\s+|the\s+)?typo|on\s+line\s+\d{1,7}|lines?\s+\d{1,7}(?:\s*[-\u2013]\s*\d{1,7})?|bump\s+version|rename\s+(?:this|the)\s+(?:var|function|symbol)|single[-\s]{0,4}line\s+fix|one-?liner|quick\s+fix|hotfix\s+line)(?![A-Za-z]))", re.I),
    ("LOCAL_GIT_ONLY_RE", r"^(?:(?:\u540c\u610f|\u786e\u8ba4|\u6279\u51c6|\u76f4\u63a5|\u8bf7|\u73b0\u5728|\u5148|\u5e2e\u6211)[,\uff0c\s]*){0,3}(?:\u76f4\u63a5)?(?:git\s+)?(?:\u5408\u5e76(?:\u8fdb\u5165|\u5230)?(?:\s*(?!(?:and|then|after|before|audit|review|update|check|explain)\b)[A-Za-z0-9_./-]{1,64})?|(?:merge|cherry-pick|rebase|push|checkout|pull)(?:\s+(?:-b\s+)?(?!(?:and|then|after|before|audit|review|update|check|explain)\b)[A-Za-z0-9_./-]{1,64}){0,2}(?:\s+(?:into|to)\s+[A-Za-z0-9_./-]{1,64})?)(?:\s*(?:\u5206\u652f|branch|main|master|origin)){0,2}[!\uff01\u3002.\s]*$", re.I),
    ("STRONG_HEAVY_RE", r"(?:\u5168\u5e93\u68b3\u7406|\u5168\u5e93|\u67b6\u6784\u6478\u5e95|\u5168\u4ed3|\u76f2\u5ba1|\u6df1\u5ea6\u8c03\u7814|\u5927\u91cf\u65e5\u5fd7|\u65e5\u5fd7\u5206\u6790|\u957f\s*rfc|rfc\s*\u8d77\u8349|\u8bfb\s*3\s*\u4e2a\u4ee5\u4e0a\u5927\u6587\u4ef6|3\s*\u4e2a\u4ee5\u4e0a[^\n]{0,12}\u5927\u6587\u4ef6|>=\s*3[^\n]{0,12}\u5927\u6587\u4ef6|\u8bfb\u591a\u4e2a\u5927\u6587\u4ef6|(?:\u5199|\u8d77\u8349|\u64b0\u5199|\u8f93\u51fa|\u751f\u6210)[^\n]{0,24}(?:\u957f\u6587|\u6df1\u5ea6(?:\u6587\u7ae0|\u5206\u6790|\u62a5\u544a)|thread|\u63a8\u6587(?:\u4e32)?|\u6280\u672f\u65b9\u6848|\u8bbe\u8ba1\u6587\u6863|\u67b6\u6784\u6587\u6863|\u91cd\u6784\u65b9\u6848|prd|rfc)|\u914d(?:\u4e00\u5f20|\u4e0a)?\u67b6\u6784\u56fe|(?:\u5168\u9762|\u6df1\u5165|\u6df1\u5ea6|\u7cfb\u7edf|\u6574\u4f53|\u5b8c\u6574|\u5f7b\u5e95)(?:\u5ba1\u67e5|\u5ba1\u9605|\u68b3\u7406|\u9605\u8bfb|\u5206\u6790|\u8bc4\u4f30|\u91cd\u6784|\u66f4\u65b0|\u4fee\u8ba2|\u590d\u76d8|\u601d\u8003|\u8bca\u65ad)|\u6df1\u5165(?:\u5e95\u5c42|\u6e90\u7801|\u4ee3\u7801|\u7cfb\u7edf|\u67b6\u6784|\u5256\u6790|\u6392\u67e5)|(?:\u5951\u5408\u5ea6|\u67b6\u6784\u5bf9\u9f50|\u6280\u672f\u503a\u52a1|\u53ef\u884c\u6027)(?:\u5206\u6790|\u8bc4\u4f30|\u7814\u7a76|\u8c03\u7814)|(?:\u6df1\u5165|\u4ed4\u7ec6|\u5b8c\u6574)(?:\u9605\u8bfb|\u7814\u8bfb)[^\n]{0,16}(?:\u6587\u6863|\u4ee3\u7801|\u6e90\u7801|\u62a5\u544a|\u89c4\u8303)|\u8c03\u7814(?:\u4e00\u4e0b)?[^\n]{0,24}(?:\u9879\u76ee|\u5de5\u5177|\u6846\u67b6|\u65b9\u6848|\u7ade\u54c1|github|cli|\u8d8b\u52bf|trending)|(?<![A-Za-z])(?:repo-wide|codebase\s+overview|blind\s*audit|blind\s*review|deep\s*research|log\s+analysis|draft\s*rfc|canvas|multiple\s+large\s+files|read\s+3\+|(?:draft|write)\s+(?:a\s+|an\s+)?(?:\d{3,4}[-\s]*word|long[-\s]*form|comprehensive|complete|full)\s+(?:x\s+)?(?:article|thread|post|spec|proposal|design\s+doc|rfc|guide)|(?:review|audit)\s+(?:the\s+)?(?:entire|whole|full)\s+(?:architecture|codebase|repo|project|design)|(?:write|draft)\s+(?:a\s+|an\s+)?(?:refactor|architecture|migration)\s+(?:proposal|plan|doc)|(?:inspect|audit|review)\s+(?:the\s+)?(?:3d\s+)?(?:rendered?\s+)?(?:visual\s+)?(?:plates?|renders?|screenshots?|scenes?|mesh(?:es)?|outputs?))(?![A-Za-z]))", re.I),
    ("DEEP_ACTION_SIGNAL_RE", r"(?:\u901a\u8bfb|\u7814\u8bfb|\u89c4\u5212|\u5236\u5b9a|\u62c6\u89e3|\u68b3\u7406|\u5ba1\u67e5|\u5ba1\u8ba1|\u590d\u76d8|\u91cd\u6784|\u6574\u5408|\u7edf\u7b79|(?<![A-Za-z])(?:audit|architect|decompose|plan|planning|refactor|reconcile)(?![A-Za-z]))", re.I),
    ("ACTION_SIGNAL_RE", r"(?:\u9605\u8bfb|\u901a\u8bfb|\u7814\u8bfb|\u5206\u6790|\u8bc4\u4f30|\u89c4\u5212|\u5236\u5b9a|\u62c6\u89e3|\u6574\u7406|\u68b3\u7406|\u5ba1\u67e5|\u5ba1\u9605|\u5ba1\u8ba1|\u8c03\u7814|\u7814\u7a76|\u603b\u7ed3|\u5bf9\u6bd4|\u8d77\u8349|\u64b0\u5199|\u8bbe\u8ba1|\u6392\u67e5|\u8bca\u65ad|\u4fee\u8ba2|\u8bc4\u4ef7|\u81ea\u8bc4|\u53cd\u601d|\u4f18\u5316|\u5b8c\u5584|\u601d\u8003|\u6838\u5bf9|\u9a8c\u6536|\u5bf9\u9f50|\u62ce\u51fa\u6765|\u62c6\u51fa|\u5e76\u884c\u542f\u52a8|\u5b9e\u73b0\u4e00\u5957|\u8865\u5168|\u751f\u6210|\u8865\u5145|(?<![A-Za-z])(?:read|review|analyze|analyse|evaluate|plan|planning|audit|architect|decompose|investigate|research|compare|comparing|summarize|summarise|synthesize|diagnose|draft|write|inspect|verify|examine|critique|optimize|reconcile|integrate|migrate|prioritize|generate|implement\s+tests)(?![A-Za-z]))", re.I),
    ("WEAK_ACTION_SIGNAL_RE", r"(?:\u66f4\u65b0|\u540c\u6b65|\u68c0\u67e5|\u770b(?:\u4e00?\u4e0b|\u770b)|(?<![A-Za-z])(?:update|sync|check)(?![A-Za-z]))", re.I),
    ("OBJECT_SIGNAL_RE", r"(?:\u65e5\u5fd7|\u9065\u6d4b|\u6587\u6863|\u67b6\u6784|\u8bbe\u8ba1|\u4ee3\u7801|\u9879\u76ee|\u65b9\u6848|\u957f\u6587|\u63a8\u6587|thread|\u62a5\u544a|\u6307\u6807|\u6e90\u7801|\u89c4\u8303|roadmap|\u6392\u671f|\u77e9\u9635|\u8def\u7ebf\u56fe|\u8ba1\u5212|\u6267\u884c\u89c4\u5212|\u89c4\u5219|\u7b56\u7565|\u6d41\u7a0b|\u6807\u51c6|\u5b88\u5219|\u673a\u5236|\u5e95\u5c42|\u5951\u5408\u5ea6|\u4f9d\u8d56|\u7ba1\u7ebf|\u6e32\u67d3|\u622a\u56fe|\u753b\u9762|\u89c6\u89c9|\u53d8\u66f4|\u6539\u52a8|\u8865\u4e01|\u5355\u6d4b|\u5355\u5143\u6d4b\u8bd5|\u6d4b\u8bd5\u7528\u4f8b|\u811a\u672c|(?<![A-Za-z])(?:logs?|telemetry|docs?|documents?|architecture|codebase|repos?|projects?|proposals?|articles?|threads?|specs?|metrics|traces?|csv|schedule|matrix|roadmap|rules?|polic(?:y|ies)|guidelines?|workflows?|pipelines?|plates?|renders?|screenshots?|visuals?|meshes?|scenes?|artifacts?|benchmarks?|diff|pr|pull\s+request|patch|unit\s+tests?|test\s+suite|scripts?|readme|changelog)(?![A-Za-z]))", re.I),
    ("WEAK_OBJECT_SIGNAL_RE", r"(?:\u73b0\u72b6|\u8fdb\u5c55|\u8fdb\u5ea6|\u6a21\u5757|\u7cfb\u7edf|\u4ea7\u54c1|\u63a5\u53e3|(?<![A-Za-z])(?:status|progress|modules?|interfaces?)(?![A-Za-z]))", re.I),
    ("DELIVERABLE_SIGNAL_RE", r"(?:(?:\u7ed9\u51fa|\u5236\u5b9a|\u8f93\u51fa|\u63d0\u4f9b|\u5f62\u6210|\u62c6\u51fa)[^\n]{0,16}(?:\u89c4\u5212|\u8ba1\u5212|\u65b9\u6848|\u8def\u7ebf\u56fe|\u6392\u671f|\u6e05\u5355)|(?<![A-Za-z])(?:execution\s+plan|implementation\s+plan|action\s+plan|next\s+steps|rollout\s+plan)(?![A-Za-z]))", re.I),
    ("_SINGLE_FILE_OR_PATH_RE", r"(?<![A-Za-z0-9_.-])[A-Za-z0-9_.-]+\.(?:md|py|ts|tsx|js|jsx|go|rs|java|cpp|c|h|hpp|json|ya?ml|toml|txt|rst|csv|log)(?![A-Za-z0-9_.-])|(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+", re.I),
    ("LOCAL_MULTI_DOC_SIGNAL_RE", r"(?:(?<![A-Za-z])(?:this\s+(?:project|repo|repository|codebase)|our\s+(?:project|repo|repository|codebase)|repo|repository|codebase)(?![A-Za-z])|(?:\u5f53\u524d|\u8fd9\u4e2a|\u672c)(?:\u4ed3\u5e93|\u9879\u76ee|\u4ee3\u7801\u5e93)|(?:\u6587\u6863|roadmap|\u6392\u671f|\u77e9\u9635|\u8def\u7ebf\u56fe|\u8ba1\u5212|\u8bbe\u8ba1|\u67b6\u6784|\u89c4\u8303|\u62a5\u544a|\u6587\u4ef6|\u73b0\u72b6|\u8fdb\u5c55|\u89c4\u5219|\u7b56\u7565|\u6a21\u5757|\u4ea7\u54c1|docs?|documents?|files?|specs?|matrix|schedule|codebase|repo)[^\n]{0,24}(?:\u4ee5\u53ca|\u548c|\u4e0e|(?<![A-Za-z])and(?![A-Za-z]))[^\n]{0,24}(?:\u6587\u6863|roadmap|\u6392\u671f|\u77e9\u9635|\u8def\u7ebf\u56fe|\u8ba1\u5212|\u8bbe\u8ba1|\u67b6\u6784|\u89c4\u8303|\u62a5\u544a|\u6587\u4ef6|\u73b0\u72b6|\u8fdb\u5c55|\u89c4\u5219|\u7b56\u7565|\u6a21\u5757|\u4ea7\u54c1|docs?|documents?|files?|specs?|matrix|schedule|codebase|repo))", re.I),
    ("PLANNING_DOC_MUTATION_RE", r"(?:(?:\u66f4\u65b0|\u4fee\u8ba2|\u4f18\u5316|\u5b8c\u5584|\u540c\u6b65|\u7ef4\u62a4|\u8c03\u6574|\u62c6\u5206|\u6574\u7406)[^\n]{0,16}(?:roadmap|\u8def\u7ebf\u56fe|\u6392\u671f|\u77e9\u9635|\u63a8\u8fdb\u8ba1\u5212|\u6743\u5a01\u6587\u6863|\u67b6\u6784\u6587\u6863|\u89c4\u5219|\u7b56\u7565)|(?<![A-Za-z])(?:update|revise|sync|refine|split|reorganize)\s+(?:the\s+)?(?:[A-Za-z0-9_-]+\s+){0,2}(?:roadmap|schedule|matrix|plan|rules|policy|guidelines)(?![A-Za-z]))", re.I),
    ("STATUS_PHASE_LOOKUP_RE", r"(?:(?:\u66f4\u65b0|\u4fee\u8ba2|\u6539|\u8c03\u6574)\u4e86[^\n]{0,16}(?:\u5417|\u6ca1\u6709)|\u5728\u54ea\u4e2a(?:\u7248\u672c)?\u9636\u6bb5)", re.I),
    ("ACTIVE_PLANNING_IMPERATIVE_RE", r"(?:\u5168\u9762\u66f4\u65b0|\u5236\u5b9a|\u89c4\u5212|\u8f93\u51fa|\u62c6\u5206|\u7ee7\u7eed\u4f18\u5316|\u6df1\u5165|\u5ba1\u6838|\u5ba1\u67e5|\u5ba1\u8ba1|\u91cd\u6784|\u8d77\u8349|\u64b0\u5199|(?<![A-Za-z])(?:audit|architect|decompose|plan|planning|draft|write|refactor)(?![A-Za-z]))", re.I),
    ("REPO_PLANNING_DOC_RE", r"(?:roadmap|\u6392\u671f|\u77e9\u9635|\u8def\u7ebf\u56fe|\u6587\u6863|\u67b6\u6784|\u4ee3\u7801\u5e93|\u4ed3\u5e93|(?<![A-Za-z])(?:docs?|documents?|schedule|matrix|roadmap|architecture|codebase|repo)(?![A-Za-z]))", re.I),
    ("REPO_PLANNING_INTENT_RE", r"(?:\u89c4\u5212|\u5236\u5b9a|\u62c6\u89e3|\u6267\u884c\u8ba1\u5212|\u6267\u884c\u89c4\u5212|(?:\u7ed9\u51fa|\u5236\u5b9a|\u8f93\u51fa|\u63d0\u4f9b|\u5f62\u6210|\u62c6\u51fa)[^\n]{0,16}(?:\u89c4\u5212|\u8ba1\u5212|\u8def\u7ebf\u56fe|\u6392\u671f|\u6e05\u5355)|(?:\u66f4\u65b0|\u4fee\u8ba2|\u4f18\u5316|\u5b8c\u5584|\u540c\u6b65|\u8c03\u6574|\u63a8\u8fdb)[^\n]{0,16}(?:roadmap|\u8def\u7ebf\u56fe|\u6392\u671f|\u77e9\u9635|\u63a8\u8fdb\u8ba1\u5212|\u8ba1\u5212|\u6743\u5a01\u6587\u6863)|(?:\u63a5\u4e0b\u6765|\u540e\u7eed|\u4e0b\u4e00\u6b65)(?:\u5e94\u8be5)?(?:\u600e\u4e48\u8d70|\u5982\u4f55\u63a8\u8fdb|\u505a\u4ec0\u4e48|\u600e\u4e48\u5b89\u6392)|\u6279\u51c6(?:\u5e76\u884c)?\u542f\u52a8|(?<![A-Za-z])(?:plan|planning|execution\s+plan|implementation\s+plan|action\s+plan|next\s+steps|rollout\s+plan)(?![A-Za-z]))", re.I),
    ("STRONG_PLANNING_AUDIT_RE", r"(?:(?:roadmap|\u6392\u671f|\u77e9\u9635|\u8def\u7ebf\u56fe|\u67b6\u6784|architecture|codebase)[^\n]{0,40}(?:\u5ba1\u67e5|\u5ba1\u8ba1|\u89c4\u5212|\u5236\u5b9a|\u8bbe\u8ba1|audit|review|plan|planning|architect)|(?:\u5ba1\u67e5|\u5ba1\u8ba1|\u89c4\u5212|\u5236\u5b9a|\u8bbe\u8ba1|audit|review|plan|planning|architect)[^\n]{0,40}(?:roadmap|\u6392\u671f|\u77e9\u9635|\u8def\u7ebf\u56fe|\u67b6\u6784|architecture|codebase))", re.I),
    ("WRITING_ACTION_RE", r"(?:\u5199|\u8d77\u8349|\u6da6\u8272|\u7ffb\u8bd1|\u6539\u5199|\u64b0\u5199|\u5b9e\u73b0\u4e00\u5957|\u8865\u5168|\u751f\u6210|\u8865\u5145|(?<![A-Za-z])(?:draft|write|polish|translate|rewrite|generate|implement\s+tests)(?![A-Za-z]))", re.I),
    ("NON_EXECUTION_HEAVY_RE", r"(?:\u5ba1\u67e5|\u5ba1\u8ba1|\u5168\u5e93|\u5168\u4ed3|\u76f2\u5ba1|\u67b6\u6784\u6478\u5e95|\u6280\u672f\u65b9\u6848|\u8bbe\u8ba1\u6587\u6863|\u67b6\u6784\u6587\u6863|\u91cd\u6784\u65b9\u6848|roadmap|\u6392\u671f|\u77e9\u9635|\u8def\u7ebf\u56fe|(?<![A-Za-z])(?:audit|blind\s*audit|blind\s*review|architecture|refactor|migration\s+(?:proposal|plan|doc)|rfc|design\s+doc|codebase|repo-wide)(?![A-Za-z]))", re.I),
    ("EXPLICIT_BRIDGE_REQUEST_RE", r"(?:\u7528\s*bridge|\u8d70\s*bridge|(?<![A-Za-z])(?:use|via|with)\s+bridge(?![A-Za-z])|(?<![A-Za-z])offload(?![A-Za-z]))", re.I),
    ("_URL_STRIP_FALLBACK_RE", r"https?://\S+", re.I),
    ("_LOCAL_CONTEXT_HINT_FALLBACK_RE", LOCAL_CONTEXT_HINT_PATTERN, re.I),
    ("_MUTATION_INTENT_FALLBACK_RE", MUTATION_INTENT_PATTERN, re.I),
    ("_SESSION_REFERENTIAL_FALLBACK_RE", COMPLETION_SIGNAL_PATTERN, re.I),
    ("_EXPLICIT_BRIDGE_ORCHESTRATION_FALLBACK_RE", COLLAB_SIGNAL_PATTERN, re.I),
    ("_SHORT_STATUS_CHECK_RE", r"(?:(?:\u6240\u6709|\u5168\u90e8|\u8fd9\u4e9b)?(?:\u4efb\u52a1|\u4f5c\u4e1a|\u5de5\u4f5c|\u6d4b\u8bd5|\u6784\u5efa|\u5408\u5e76|\u6267\u884c|\u6307\u6807|\u76ee\u6807|\u9636\u6bb5|\u9a8c\u6536).{0,16}(?:\u5b8c\u6210\u4e86?|\u8fbe\u6807\u4e86?|\u8fbe\u5230\u4e86?|\u901a\u8fc7\u4e86?|\u7ed3\u675f\u4e86?|\u641e\u5b9a\u4e86?|\u5168\u7eff\u4e86?)(?:\u5417|\u6ca1\u6709)?|(?<![A-Za-z])(?:all\s+tasks?|metrics?|tests?)\s+(?:done|completed?|passed|met)(?![A-Za-z]))", re.I),
    ("SCOPE_DEPTH_SIGNAL_RE", r"(?:\u8fd9\u51e0\u4e2a|\u8fd9\u4e9b|\u591a\u4e2a|\u6279\u91cf|\u6240\u6709|\u6574\u4e2a|\u5168\u91cf|\u5b8c\u6574|\u6df1\u5165|\u6838\u5fc3\u8981\u70b9|\u4e3a\u4ec0\u4e48|\u6839\u56e0|\u7206\u706b|\u8d8b\u52bf|\u5bf9\u6bd4|\u67b6\u6784\u56fe|\d{3,4}\s*(?:\u5b57|\u8bcd)|\u6df1\u5ea6|\u5168\u9762|\u8be6\u7ec6|\u5f7b\u5e95|\u540e\u7eed|\u5e95\u5c42|\u6743\u5a01|\u5e76\u884c|\u5168\u5c40|\u7aef\u5230\u7aef|(?<![A-Za-z])(?:these|multiple|several|entire|whole|full|deep|core\s+points?|why|root\s+cause|spikes?|trending|comparing|\d{3,4}[-\s]*words?|e2e|in-?depth|thorough|detailed|comprehensive|end-to-end|parallel|holistic)(?![A-Za-z]))", re.I),
    ("_SHORT_EVERYDAY_VERBS_RE", r"(?:\u5bf9\u6bd4|\u6bd4\u8f83(?!\u597d|\u591a|\u5c11|\u5927|\u5c0f|\u9ad8|\u4f4e|\u5feb|\u6162|\u957f|\u77ed|\u7a33|\u96be|\u5408|\u5e38|\u660e|\u9ebb|\u8d35|\u7b80|\u590d)|\u8bc4\u4f30|\u89e3\u91ca|\u603b\u7ed3|\u68b3\u7406|\u6574\u7406|\u590d\u76d8|\u8c03\u7814|\u6da6\u8272)(?:\u4e00\u4e0b|\u4e0b)?", re.I),
    ("EVERYDAY_OFFLOAD_RE", r"(?:(?:\u5bf9\u6bd4|\u6bd4\u8f83(?!\u597d|\u591a|\u5c11|\u5927|\u5c0f|\u9ad8|\u4f4e|\u5feb|\u6162|\u957f|\u77ed|\u7a33|\u96be|\u5408|\u5e38|\u660e|\u9ebb|\u8d35|\u7b80|\u590d)|\u8bc4\u4f30|\u89e3\u91ca|\u603b\u7ed3|\u68b3\u7406|\u6574\u7406|\u590d\u76d8|\u8c03\u7814|\u6da6\u8272)(?:\u4e00\u4e0b|\u4e0b)?|\u4f18\u7f3a\u70b9|\u6280\u672f\u9009\u578b|\u600e\u4e48\u9009|\u9009\u54ea\u4e2a|\u53ef\u884c\u5417|\u9760\u8c31\u5417|\u503c\u4e0d\u503c\u5f97|\u8bb2\u8bb2\u539f\u7406|\u539f\u7406\u662f\u4ec0\u4e48|\u6709\u4ec0\u4e48\u533a\u522b|\u533a\u522b\u662f\u4ec0\u4e48|\u4e3a\u4ec0\u4e48\u4f1a|(?<![\u68c0\u6392\u6838\u5de1\u590d\u5ba1\u8ffd])\u67e5\u4e00\u4e0b|\u641c\u4e00\u4e0b|\u5f52\u7eb3\u4e00\u4e0b|\u5934\u8111\u98ce\u66b4|\u8111\u66b4|\u7ed9\u4e2a\u601d\u8def|\u51fa\u4e2a\u65b9\u6848|\u5217\u4e2a\u65b9\u6848|\u8bbe\u8ba1\u4e00\u4e0b|\u89c4\u5212\u4e00\u4e0b|\u5e2e\u6211(?:\u5199|\u8d77\u8349|\u6da6\u8272|\u6539\u5199|\u6269\u5199|\u7f29\u5199|\u7ffb\u8bd1|\u603b\u7ed3|\u5206\u6790|\u770b\u770b\u8fd9\u4e2a(?:\u65b9\u6848|\u601d\u8def|\u67b6\u6784|\u8bbe\u8ba1|\u6587\u6863|\u62a5\u9519|\u65e5\u5fd7|\u95ee\u9898))|\u5199(?:\u4e00\u6bb5|\u4e00\u4efd|\u4e2a|\u7bc7)[^\n]{0,16}(?:\u90ae\u4ef6|\u5468\u62a5|\u65e5\u62a5|\u6587\u6848|\u5e16\u5b50|\u7b80\u4ecb|\u5927\u7eb2|\u65b9\u6848|\u603b\u7ed3|\u62a5\u544a|\u63d0\u793a\u8bcd|prompt|\u4ecb\u7ecd|\u56de\u590d)|\u7ffb\u8bd1\u6210|\u6539\u5199\u6210|(?:\u6211)?\u662f\u4e0d\u662f[^\n]{0,16}(?:\u9009\u9519|\u7528\u9519|\u641e\u9519|\u7406\u89e3\u9519|\u6f0f\u4e86|\u5c11\u4e86)|\u5e94\u8be5\u9009(?:\u54ea\u4e2a|\u4ec0\u4e48|[A-Za-z0-9_ \t-]{2,24})|\u6362(?:\u6210|\u7528)[^\n]{0,16}(?:\u66f4\u597d|\u884c\u4e0d\u884c|\u5408\u9002\u5417)|\u6709\u6ca1\u6709(?:\u66f4\u591a|\u5176\u4ed6|\u522b\u7684|\u4ec0\u4e48)?(?:\u60f3\u6cd5|\u5efa\u8bae|\u601d\u8def|\u65b9\u6848|\u529e\u6cd5|\u4f18\u5316\u7a7a\u95f4)|(?:\u4f60\u89c9\u5f97|\u4f60\u600e\u4e48\u770b|\u6709\u4ec0\u4e48\u5efa\u8bae|\u7ed9\u70b9\u5efa\u8bae|\u600e\u4e48\u770b\u8fd9\u4e2a|\u8bc4\u4ef7\u4e00\u4e0b|\u81ea\u5df1\u8bc4\u4ef7)|\u8fd8\u6709\u4ec0\u4e48(?:\u6ca1|\u6ca1\u6709|\u9057\u6f0f|\u6f0f\u6389|\u9700\u8981|\u53ef\u4ee5){1,2}(?:\u505a|\u5b8c\u6210|\u8865|\u52a0|\u6539)|(?:\u505a\u5230|\u8fdb\u884c\u5230|\u63a8\u8fdb\u5230)(?:\u54ea\u91cc|\u54ea\u4e00\u6b65|\u4ec0\u4e48\u7a0b\u5ea6)\u4e86|(?:\u90a3\u8fb9|\u63a5\u4e0b\u6765|\u4e0b\u4e00\u6b65)?(?:\u6211)?\u8be5\u600e\u4e48(?:\u64cd\u4f5c|\u505a|\u8d70|\u63a8\u8fdb|\u5904\u7406)|(?:\u4e3a\u4ec0\u4e48|\u4e3a\u5565|\u600e\u4e48\u4f1a)[^\n]{2,80}(?:\u62a5\u9519|\u5931\u8d25|\u5361\u4f4f|\u53d8\u6162|\u4e0d\u884c|\u6ca1\u751f\u6548|\u4e0d\u89e6\u53d1|\u4e22\u4e86|\u4e0d\u4e00\u81f4)|(?:\u4e3a\u4ec0\u4e48\u80fd|\u5982\u4f55\u624d\u80fd)(?:\u5b9e\u73b0|\u505a\u5230)|\u5217(?:\u51fa|\u6e05\u695a)?[^\n]{0,8}\u6e05\u5355|(?:\u6709\u6ca1\u6709|\u8fd8\u6709\u4ec0\u4e48)(?:\u529e\u6cd5|\u65b9\u6848|\u601d\u8def)|\u6839\u56e0\u662f\u4ec0\u4e48|\u600e\u4e48\u5b9a\u4f4d|(?:\u53e6\u5916|\u524d\u63d0\u662f|\u5982\u679c\u6539\u6210)[^\n]{6,48}(?:\u7ee7\u7eed\u4f18\u5316|\u7ec6\u5316|\u600e\u4e48|\u80fd\u4e0d\u80fd|\u884c\u4e0d\u884c)|(?<![A-Za-z])(?:compare\s+\S+|pros\s+and\s+cons|trade[-\s]?offs?|what(?:'s|\s+is)\s+the\s+difference|explain\s+(?:how|why|the\s+difference)|how\s+does\s+\S+[^\n]{0,40}\s+work|brainstorm|summarize|summarise|evaluate\s+(?:whether|if|this|these)|recommend\s+(?:a|an|the|which)|(?:draft|write|polish|rewrite|translate)\s+(?:a|an|this|the|my)\s+(?:[A-Za-z0-9_-]+\s+){0,2}(?:email|summary|outline|post|reply|proposal|report|doc|copy|prompt)|did\s+i\s+(?:pick|choose)\s+the\s+wrong|should\s+i\s+(?:use|switch\s+to|choose)|any\s+(?:other\s+)?(?:ideas?|suggestions?|thoughts?)|what\s+do\s+you\s+think|your\s+thoughts\s+on|what(?:'s|\s+is)\s+(?:left|missing|remaining)|where\s+are\s+we\s+at|what\s+should\s+i\s+do\s+next)(?![A-Za-z]))", re.I),
    ("PASTED_LOG_STACK_RE", r'(?:Traceback\s*\(most\s+recent\s+call\s+last\):|(?:^|\n)\s*File\s+\"[^\"]+\",\s+line\s+\d+|(?:^|\n)\s*at\s+(?:[A-Za-z0-9_.$<>]+\s+)?\(?[^\n:()]+:\d+:\d+\)?|(?:^|\n)[^\n]{1,120}\.(?:cpp|cc|c|hpp|h|ts|tsx|js|jsx|py|rs|go):\d+(?::\d+)?:\s*(?:fatal\s+)?(?:error|warning|note):|Undefined\s+symbols(?:\s+for\s+architecture)?:|AddressSanitizer|ThreadSanitizer|LeakSanitizer|Segmentation\s+fault|(?:^|\n)\s*FAILED\s+[^\s]+::test_[^\n]+|(?:^|\n)\s*(?:RuntimeError|TypeError|ValueError|AttributeError|KeyError|AssertionError|ImportError|ModuleNotFoundError|SyntaxError|OSError|CalledProcessError):)', re.M),
    ("TECHNICAL_DOMAIN_RE", r"(?:\u89e6\u53d1|\u5206\u7c7b\u5668|\u8def\u7531|\u5e76\u53d1|\u9501|\u7f13\u5b58|\u5185\u5b58|\u6027\u80fd|\u5ef6\u8fdf|\u8c03\u5ea6|\u534f\u8bae|\u63a5\u53e3|\u6a21\u5757|\u7cfb\u7edf|\u6a21\u578b|\u6570\u636e\u5e93|\u7d22\u5f15|\u961f\u5217|\u5bb9\u5668|\u90e8\u7f72|\u6784\u5efa|\u7f16\u8bd1|\u6d4b\u8bd5|\u5355\u6d4b|\u56de\u5f52|\u6c99\u7bb1|\u6743\u9650|\u5b89\u5168|\u517c\u5bb9|\u91cd\u6784|\u8fc1\u79fb|\u540c\u6b65|\u5f02\u6b65|\u72b6\u6001\u673a|\u5b88\u62a4\u8fdb\u7a0b|\u63d2\u4ef6|\u94a9\u5b50|\u6743\u91cd|\u8bad\u7ec3|\u63a8\u7406|\u7f51\u683c|\u6750\u8d28|\u7740\u8272\u5668|\u78b0\u649e|\u7269\u7406|\u8fd0\u52a8\u5b66|\u4eff\u771f|\u5e27\u7387|\u7c92\u5b50|(?<![A-Za-z])(?:trigger|classifier|routing|concurrency|lock|cache|memory|latency|throughput|scheduler|protocol|interface|module|system|model|database|index|queue|container|deploy|build|compile|test|regression|sandbox|permission|security|compatibility|refactor|migration|sync|async|state\s+machine|daemon|plugin|hook|shader|mesh|physics|kinematics|simulation|api|cli|sdk|mcp|gpu|cpu|fps|abi|ci|cd)(?![A-Za-z]))", re.I),
    ("OPEN_ENGINEERING_CONSULT_RE", r"(?:\u5efa\u8bae|\u601d\u8def|\u65b9\u6848|\u505a\u6cd5|\u53d6\u820d|\u600e\u4e48\u8d70|\u5982\u4f55\u63a8\u8fdb|\u5982\u4f55\u5904\u7406|\u6bd4\u8f83|\u8bc4\u4ef7|\u8bc4\u4f30|\u5951\u5408|\u6574\u5408|(?<![A-Za-z])(?:architect|trade[-\s]?off|approach|strategy|recommend|how\s+should\s+(?:we|i)|what\s+do\s+you\s+think)(?![A-Za-z]))", re.I),
    ("_STRUCTURAL_REF_RE", r"`[^`\n]{2,64}`|(?:[A-Za-z0-9_.-]{1,40}/)+[A-Za-z0-9_.-]{1,64}|(?<![A-Za-z0-9_.-])[A-Za-z0-9_.-]{1,48}\.(?:py|ts|tsx|js|jsx|go|rs|java|cpp|c|h|hpp|json|ya?ml|toml|md|txt|rst|csv|log|sh|html|css)(?![A-Za-z0-9_.-])", re.I),
    ("EVERYDAY_ITERATIVE_REFINEMENT_RE", r"(?:\u53e6\u5916|\u524d\u63d0\u662f|\u5982\u679c\u6539\u6210)[^\n]{6,48}(?:\u7ee7\u7eed\u4f18\u5316|\u7ec6\u5316|\u600e\u4e48|\u80fd\u4e0d\u80fd|\u884c\u4e0d\u884c)", re.I),
    ("TRIVIAL_LOCAL_RE", r"^\s*(?:(?:\u4f60\u597d|\u60a8\u597d|hi|hello|hey|ok|okay|\u597d\u7684|\u597d|\u884c|\u55ef|\u6536\u5230|\u8c22\u8c22|\u611f\u8c22|\u7ee7\u7eed|\u7ee7\u7eed\u5427|\u91cd\u8bd5|\u518d\u8bd5\u4e00\u6b21|\u597d\u4e86|\u91cd\u542f\u4e86|\u8dd1\u901a\u4e86|\u786e\u8ba4|\u660e\u767d|\u4e86\u89e3|\u77e5\u9053\u4e86|\u8d5e|\u5389\u5bb3|\u68d2|continue|go|yes|no|done|lgtm|proceed|ship\s+it|\u5bf9|\u5bf9\u7684|\u53ef\u4ee5|\u6ca1\u95ee\u9898|\u8df3\u8fc7|\u7b97\u4e86)[!\uff01\u3002.~\uff5e?\uff1f\s]*|(?:git\s+(?:status|diff|log|add|commit|push|pull|branch|checkout)|(?:\u8fd0\u884c|\u8dd1\u4e00\u4e0b|\u6267\u884c)\s*(?:\u6d4b\u8bd5|\u5355\u6d4b|pytest|unittest|npm\s+test|git\s+\w+)|\u63d0\u4ea4(?:\u5e76|\u4e00\u4e0b)?\s*(?:push|\u4ee3\u7801)?|push\s*\u4e00\u4e0b|\u770b\u4e0b?\s*git\s*\u72b6\u6001)[^\n]{0,40}|(?:ls|cat|head|tail|pwd|cd|mkdir|rm|mv|cp|chmod|pkill|kill|ps|htop|nvidia-smi|docker\s+ps|rg|grep)(?:\s+(?!(?:and|then|please|audit|review|explain|analyze|analyse|compare|summarize|summarise|refactor|check|inspect)\b)[^\s\u4e00-\u9fff]{1,48}){0,6}\s*)$", re.I),
    ("USER_REQUEST_RE", r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.I | re.S),
    ("CONTEXT_SUMMARY_RE", r"<CONTEXT_SUMMARY>.*?</CONTEXT_SUMMARY>", re.I | re.S),
    ("_EMAIL_RE", r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", 0),
    ("_HOST_PATH_RE", r"(?:(?:/home|/public|/tmp|/Users|/root|/var|/opt|/mnt|/run/user)|~)(?:/[^\s\"'`<>|;,)\]]*)+/?|(?:/home|/public|/tmp|/Users|/root|/var|/opt|/mnt|/run/user)/?", 0),
    ("VISUAL_ARTIFACT_INTENT_RE", r"(?:\b(?:draw|create|generate|design|render|sketch|illustrate|make)\s+(?:a|an|the)?\s*(?:[a-z0-9_-]+\s+){0,3}(?:svg|mermaid|diagram|flowchart|architecture\s+(?:diagram|drawing|chart|visual)|illustration|infographic|wireframe|sequence\s+diagram|block\s+diagram)\b|\b(?:svg|architecture\s+drawing|system\s+diagram|sequence\s+diagram|flowchart|illustration)\b|(?:\u753b|\u7ed8\u5236|\u751f\u6210|\u8bbe\u8ba1)[^\n]{0,14}(?:\u56fe|\u67b6\u6784|\u6d41\u7a0b|\u793a\u610f|\u63d2\u753b|\u77e2\u91cf)|(?:\u67b6\u6784\u56fe|\u6d41\u7a0b\u56fe|\u793a\u610f\u56fe|\u65f6\u5e8f\u56fe|\u72b6\u6001\u56fe|\u77e2\u91cf\u56fe|\u63d2\u753b))", re.I),
    ("_ENV_ASSIGN_RE", r"^[A-Za-z_][A-Za-z0-9_]*=.*", 0),
    ("_PYTHON_BIN_RE", r"^python(?:\d+(?:\.\d+)*)?$", 0),
    ("_FANOUT_RE", r"\u5e76\u884c|fanout|\u591a(?:\u4e2a|\u79cd)(?:\u65b9\u6848|\u65b9\u5411|\u601d\u8def|\u9009\u9879)|(?:multi-?option|parallel)", re.I),
    ("_REL_FILE_RE", r"(?<![A-Za-z0-9_./:-])(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.(?:py|js|mjs|cjs|ts|tsx|jsx|go|rs|java|c|cc|cpp|h|hpp|rb|php|sh|json|ya?ml|toml|md|sql|csv|log|html|css|vue|svelte)(?![A-Za-z0-9_.-])", 0),
    ("_ABS_FILE_RE", r"(?<![A-Za-z0-9_./:-])/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.(?:py|js|mjs|cjs|ts|tsx|jsx|go|rs|java|c|cc|cpp|h|hpp|rb|php|sh|json|ya?ml|toml|md|sql|csv|log|html|css|vue|svelte)(?![A-Za-z0-9_.-])", 0),
    ("_DIR_CAND_RE", r"(?<![A-Za-z0-9_./:-])(?:\./|/)?(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+/?(?![A-Za-z0-9_.-])", 0),
    ("_M1_SWARM_ROLE_RE", r"^(?:planner|forensic|audit(?:or)?|thinker|design|review|explorer|researcher|analyzer|scout|investigator|reader)(?:[-_]|$)", re.I),
    ("_M1_WRITE_EXEC_RE", r"(?:\[local-exec\]|\b(?:edit|patch|implement|modify|fix|write|refactor|apply|create|delete|remove|rename|build|compile|deploy|deliver|pytest|unittest|commit|cmake|cargo|npm\s+test|make|run_command)\b|\u4fee\u6539|\u7f16\u8f91|\u7f16\u5199|\u63d0\u4ea4|\u91cd\u6784\u5b9e\u73b0)", re.I),
    ("_M1_EXPLICIT_READONLY_RE", r"(?:\b(?:read[-_\s]?only|report[-_\s]?only)\b|\b(?:do\s+not|don't|never|no|without|avoid)\s+(?:editing|modifying|refactoring|applying|implementing|fixing|patching|writing|changing|touching|edit|modify|edits|code\s+changes)\b|\u53ea\u8bfb(?:\u4e0d\u6539)?|(?:\u4e0d\u8981|\u65e0\u9700|\u4e0d\u7528)\u4fee\u6539)", re.I),
    ("_M1_NEGATED_WRITE_RE", r"(?:\b(?:do\s+not|don't|never|without|no|avoid|not\s+to)\s+(?:(?:edit|modify|patch|write|change|touch|refactor|apply|implement|fix|create|delete|commit)(?:ing|s|ed)?(?:\s*(?:,|/|or|and)\s*)?)+\b|(?:\u4e0d\u8981|\u65e0\u9700|\u4e0d\u7528|\u4e0d\u5fc5|\u7981\u6b62|\u52ff|\u4e0d\u5f97|\u4e0d\u505a|\u4e0d)\s*(?:\u4fee\u6539|\u7f16\u8f91|\u7f16\u5199|\u6539\u52a8|\u66f4\u6539|\u63d0\u4ea4|\u91cd\u6784|\u5b9e\u73b0|\u4fee\u590d|\u6539)|(?:\u53ea\u8bfb\u4e0d\u6539|\u53ea\u67e5\u4e0d\u6539|\u53ea\u5ba1\u67e5\u4e0d\u6539))", re.I),
    ("_M1_GENERIC_READONLY_BRIEF_RE", r"(?:\b(?:blind\s*audit|blind\s*review|explore|investigat\w+|codebase|architecture\s+(?:audit|review|map)|root\s+cause|summari[sz]e|survey|trace\s+(?:the|all)|read\s+(?:and|through|all))\b)", re.I),
    ("_M1_SUBAGENT_EXEC_RE", r"(?:\[local-exec\]|\b(?:pytest|git\s+bisect|ps\s+aux|systemctl|sqlite3|run_command)\b|(?:^|\s)ss\s+-)", re.I),
    ("_CMD_CRASH_RE", r"(?:exited with code -?[1-9]\d*|exit code[: ]+-?[1-9]\d*|Traceback \(most recent call last\):|^FAILED\s+)", re.M),
    ("_HOT_SECRET_RE", r"(?:^|/)(?:\.env(?:\.|$)|id_rsa|credentials|.*secret.*|.*token.*|.*\.(?:pem|key|p12|pfx|crt|bin|pyc|so|dylib|dll))$", re.I),
    ("_CD_DIR_RE", r'(?:^|[;&|]\s*|\n\s*)(?:cd|pushd)\s+(?:"([^"\n]+)"|\'([^\'\n]+)\'|([^\s;&|"\'\n]+))', 0),
    ("_GIT_C_RE", r'\bgit\s+-C\s+(?:"([^"\n]+)"|\'([^\'\n]+)\'|([^\s;&|"\'\n]+))', 0),
    ("_LOCAL_IMPERATIVE_CONTEXT_RE", r"(?:\u7acb\u5373\u6267\u884c|\u9a6c\u4e0a\u8dd1|\u8dd1\u4e00\u4e0b|\u6211\u4eec\u81ea\u5df1\u7684)", re.I),
    ("_FAST_CHECKS_FAIL_RE", r"(?:^|\n)Checks:[^\n]*\b[1-9]\d*(?:/\d+)?\s+failed\b", re.I),
    ("_ENGINEERING_ACTION_4B_BLOCK_RE", r"(?<![A-Za-z])(?:pr|pull\s+request|merge|fix|bug|debug|deploy|refactor|implement)(?![A-Za-z])|(?:\u4fee\u5fa9|\u4fee\u590d|\u5408\u5165|\u5408\u4f75|\u5408\u5e76|\u963b\u585e|\u53d7\u963b|\u5347\u7d1a|\u5347\u7ea7|\u512a\u5316|\u4f18\u5316|\u91cd\u69cb|\u91cd\u6784|\u6392\u67e5|\u90e8\u7f72|\u5be6\u73fe|\u5b9e\u73b0)", re.I),
)
for _rn, _rp, _rf in _REGEX_SPECS:
    globals()[_rn] = _LazyRegex(_rp, _rf)
_TRIVIAL_EXACT = frozenset("hi|hello|hey|ok|okay|continue|go|yes|no|done|lgtm|proceed|ship it|\u4f60\u597d|\u60a8\u597d|\u597d|\u597d\u7684|\u884c|\u55ef|\u6536\u5230|\u8c22\u8c22|\u611f\u8c22|\u7ee7\u7eed|\u7ee7\u7eed\u5427|\u91cd\u8bd5|\u518d\u8bd5\u4e00\u6b21|\u597d\u4e86|\u91cd\u542f\u4e86|\u8dd1\u901a\u4e86|\u786e\u8ba4|\u660e\u767d|\u4e86\u89e3|\u77e5\u9053\u4e86|\u8d5e|\u5389\u5bb3|\u68d2|\u5bf9|\u5bf9\u7684|\u53ef\u4ee5|\u6ca1\u95ee\u9898|\u8df3\u8fc7|\u7b97\u4e86".split("|"))
_SEMANTIC_CUES = tuple("edit|modify|fix|patch|refactor|delete|remove|rewrite|update|write|apply|commit|push|merge|rebase|git|rm -|\u4fee\u6539|\u7f16\u8f91|\u4fee\u590d|\u91cd\u6784|\u5220\u9664|\u65b0\u589e|\u5199\u5165|\u8986\u76d6|\u63d0\u4ea4|\u5408\u5e76|\u63a8\u9001|\u6539\u4e00\u4e0b|\u6253|tag|\u4f18\u5316|\u589e\u52a0|\u6a21\u677f|\u66f4\u65b0|\u62c9\u53d6|\u90e8\u7f72|\u7acb\u5373|\u6267\u884c|swarm|/compact|\u5b8c\u6210|\u8fbe\u5230|\u4e4b\u524d|\u540c\u4e00\u4e2a|\u8fd9\u51e0\u4e2a|\u4e0a\u9762|\u521a|\u6548\u679c|\u5dee\u8ddd|\u9a8c\u6536|\u7ee7\u7eed|\u5269\u4f59|\u5f53\u524d|\u4e0b\u4e00\u6b65|\u6253\u5305|\u98de\u4e66|all task|discussed|above|previous|same matrix|bridge|\u8054\u5408|\u4ea4\u53c9|\u7ea2\u84dd|local|repo|project|codebase|file|function|module|branch|diff|error|log|telemetry|metric|usage|process|port|daemon|machine|host|laptop|mac|server|\u4ed3\u5e93|\u9879\u76ee|\u76ee\u5f55|\u4ee3\u7801|\u5206\u652f|\u6587\u4ef6|\u62a5\u9519|\u65e5\u5fd7|\u672c\u673a|\u8c03\u53d6|\u672c\u5730|\u5bbf\u4e3b|\u5347\u7ea7|\u9065\u6d4b|\u7528\u91cf|\u7aef\u53e3|\u8fdb\u7a0b|/|~|.|AIza|ghp_|gho_|ghu_|ghs_|ghr_|github_pat_|sk-|BEGIN|key|secret|token|pass".split("|"))

def _s(v): return str(v or "").strip()
def _j(*p): return os.path.join(*p)
def _sanitize_text(t): return _HOST_PATH_RE.sub("[REDACTED_PATH]", _EMAIL_RE.sub("[REDACTED_EMAIL]", str(t))) if t else ""
def _cache_root(): return os.path.expanduser(ov) if (ov := _s(os.environ.get("AGY_GUARD_CACHE_DIR"))) else _j(_home_dir(), ".cache", "agy-guard")
def _sessions_dir(): return _j(_cache_root(), "sessions")
def _sha256_short(raw, n=12): return hashlib.sha256(raw.encode("utf-8", errors="ignore")).hexdigest()[:n]
def _is_synthetic(payload=None): return bool(_env_flag(os.environ, "AGY_BRIDGE_SYNTHETIC")) or (isinstance(payload, dict) and payload.get("synthetic") in (True, 1, "1", "true", "yes"))
def _telemetry_file_path(): return _j(os.path.abspath(os.path.expanduser(ed)) if (ed := _s(os.environ.get("AGY_BRIDGE_TELEMETRY_DIR"))) else _j(os.path.dirname(str(_util_bridge_root())), "telemetry"), "guard_funnel.jsonl")
def _probe_devtools_active_port(): return probe_chrome_devtools_fast(timeout=0.25, check_cdp_port=False)
def _allow_response(p, e): return ({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"}} if p == "claude" else {"decision": "allow"}) if e == "PreToolUse" else {}
def _deny_response(p, r): return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": r}} if p == "claude" else {"decision": "deny", "reason": r}
def _hook_msg_response(p, ev, m): return {"hookSpecificOutput": {"hookEventName": ev, "additionalContext": m}} if p == "claude" else {"injectSteps": [{"systemMessage": {"systemMessage": m}}]}
def _is_archive_result_path(np): return bool(ARCHIVE_RESULT_RE.search(np.replace("\\", "/")))

def _seen_add(st, key):
    if key not in (s := st.setdefault("seen_tool_ids", [])):
        s.append(key)
        del s[:-MAX_SEEN_TOOL_IDS]

def _extract_payload_cwd(payload):
    ws = payload.get("workspacePaths") if isinstance(payload, dict) else None
    cwd = (_s(payload.get("cwd")) or (_s(ws[0]) if isinstance(ws, list) and ws else "")) if isinstance(payload, dict) else ""
    try:
        return os.path.realpath(os.path.expanduser(cwd or os.getcwd() or "/"))
    except OSError:
        return cwd or "/"

def _has_explicit_payload_cwd(payload):
    if not isinstance(payload, dict):
        return False
    if _s(payload.get("cwd")):
        return True
    ws = payload.get("workspacePaths")
    return isinstance(ws, list) and bool(ws and _s(ws[0]))

def _env_cache_path(cwd=""): return _j(_cache_root(), f"env_{_sha256_short(_extract_payload_cwd({'cwd': cwd} if cwd else None), 12)}.json")

def _log_guard_error(plat, ev, exc):
    with contextlib.suppress(Exception):
        os.makedirs(_cache_root(), mode=0o700, exist_ok=True)
        with open(_j(_cache_root(), "guard_errors.log"), "a", encoding="utf-8") as fh:
            fh.write(f"{_utc_now_iso()} [{plat}:{ev}] {type(exc).__name__}: {_sanitize_text(str(exc))[:300]}\n")

def _load_guard_config_options():
    raw, cfg = load_guard_config_file(), load_guard_config_normalized()
    if "response_cache_ttl_s" not in raw:
        cfg["response_cache_ttl_s"] = 900
    th = raw.get("thresholds") if isinstance(raw.get("thresholds"), dict) else {}
    for k, dv in (("cum_lines_soft", CUM_LINES_SOFT_LIMIT), ("cum_lines_hard", CUM_LINES_HARD_LIMIT), ("cum_bytes_soft", CUM_BYTES_SOFT_LIMIT), ("cum_bytes_hard", CUM_BYTES_HARD_LIMIT), ("per_file_slice_promote_lines", PER_FILE_SLICE_PROMOTE_LINES)):
        if k not in raw and k not in th:
            cfg[k] = dv
    if "m1_spawns_per_bridge" not in raw or raw.get("m1_spawns_per_bridge") is None:
        cfg["m1_spawns_per_bridge"] = 2
    cfg["extra_whitelist_segments"] = tuple(str(x).replace("\\", "/") for x in (cfg.get("extra_whitelist_segments") or ()))
    cfg["p1_hot_file_predigest"] = bool(raw.get("p1_hot_file_predigest", True))
    cfg["p1_stop_blind_audit"] = bool(raw.get("p1_stop_blind_audit", True))
    cfg["p1_stop_audit_min_lines"] = max(1, _to_int(raw.get("p1_stop_audit_min_lines")) or 50)
    cfg["p1_log_compress_enabled"] = bool(raw.get("p1_log_compress_enabled", True))
    cfg["p1_log_compress_precompact"] = bool(raw.get("p1_log_compress_precompact", True))
    cfg["cmd_auto_compact"] = bool(raw.get("cmd_auto_compact", True))
    cfg["zero_step_read_guard"] = bool(raw.get("zero_step_read_guard", False))
    cfg["zero_step_extreme_deny_bytes"] = max(32768, _to_int(raw.get("zero_step_extreme_deny_bytes")) or 122880)
    cfg["zero_step_minified_avg_line_chars"] = max(200, _to_int(raw.get("zero_step_minified_avg_line_chars")) or 400)
    cfg["zero_step_ast_min_bytes"] = max(8192, _to_int(raw.get("zero_step_ast_min_bytes")) or 16384)
    cfg["context_handoff_soft_cap_tokens"] = max(60000, _to_int(raw.get("context_handoff_soft_cap_tokens")) or 200000)
    cfg["model_switch_guard"] = bool(raw.get("model_switch_guard", False))
    cfg["compact_hook_nudges"] = bool(raw.get("compact_hook_nudges", False))
    cfg["output_discipline_guard"] = bool(raw.get("output_discipline_guard", False))
    cfg["local_4b_triage_only"] = bool(raw.get("local_4b_triage_only", False))
    cfg["wave10_holdout_pct"] = max(0, min(50, _to_int(raw.get("wave10_holdout_pct")) or 0))
    try:
        cfg["sync_max_wait_s"] = max(10.0, min(120.0, float(raw.get("sync_max_wait_s")))) if raw.get("sync_max_wait_s") is not None else 90.0
    except (TypeError, ValueError):
        cfg["sync_max_wait_s"] = 90.0
    if "m2_inline_max_chars" not in raw or raw.get("m2_inline_max_chars") is None:
        cfg["m2_inline_max_chars"] = 10000
    else:
        cfg["m2_inline_max_chars"] = max(360, min(10500, _to_int(raw.get("m2_inline_max_chars")) or 10000))
    for k, dv in (("default_everyday_model", "4 Neon"), ("default_everyday_thinking", "XHigh"), ("default_heavy_model", "4 Neon"), ("default_heavy_thinking", "XHigh")):
        if not raw.get(k):
            cfg[k] = dv
    eng_is_carbon = "carbon" in str(raw.get("default_engineering_model") or "").lower()
    if eng_is_carbon:
        cfg["default_engineering_model"] = None
        cfg["default_engineering_thinking"] = None
    for exec_k, eng_k, dv in (("default_execution_model", "default_engineering_model", "4 Neon"), ("default_execution_thinking", "default_engineering_thinking", "XHigh")):
        if not raw.get(exec_k):
            cfg[exec_k] = raw[eng_k] if (raw.get(eng_k) and not eng_is_carbon) else dv
    return cfg

def _resolve_mode():
    if (em := _s(os.environ.get("AGY_BRIDGE_GUARD_MODE")).lower()) in VALID_MODES:
        return em
    return cm if (cm := _s(load_guard_config_file().get("mode")).lower()) in VALID_MODES else "shadow"

def _locked(lp, fn):
    fd = os.open(lp, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        with contextlib.suppress(OSError):
            os.chmod(lp, 0o600)
        _flock_ex(fd)
        try:
            return fn()
        finally:
            _flock_un(fd)
    finally:
        os.close(fd)

def _sweep_stale_dir(dpath, *, now, ttl, exts, tmp_prefix=".tmp_", prefix="", collect_live=False):
    live = []
    if not os.path.isdir(dpath):
        return live
    with contextlib.suppress(OSError), os.scandir(dpath) as it:
        for e in it:
            with contextlib.suppress(OSError):
                age = now - (st := e.stat(follow_symlinks=False)).st_mtime
                if (e.name.startswith(tmp_prefix) and age > 60) or (age > ttl and e.name.endswith(exts) and not e.name.startswith(".") and (not prefix or e.name.startswith(prefix))):
                    with contextlib.suppress(OSError):
                        os.unlink(e.path)
                elif collect_live and e.name.endswith(".json") and not e.name.startswith("."):
                    live.append((st.st_mtime, e.path))
    return live

def _opportunistic_cleanup(now):
    _sweep_stale_dir(_cache_root(), now=now, ttl=ENV_CACHE_TTL_SECONDS, exts=(".json",), tmp_prefix=".tmp_env_", prefix="env_")
    for _, p in sorted(live := _sweep_stale_dir(_sessions_dir(), now=now, ttl=SESSION_TTL_SECONDS, exts=(".json", ".lock"), collect_live=True))[: max(0, len(live) - MAX_SESSION_FILES)]:
        for v in (p, _j(os.path.dirname(p), f".{os.path.basename(p)}.lock")):
            with contextlib.suppress(OSError):
                os.unlink(v)
    _sweep_stale_dir(_j(_cache_root(), "session_map"), now=now, ttl=SESSION_MAP_TTL_SECONDS, exts=(".json",))

def _write_session_map(*, session_hash, workspace_hash, latest_decision_id=None, preserve_existing_decision_id=False):
    if not session_hash:
        return
    with contextlib.suppress(Exception):
        pid, stt, _ = _resolve_agy_ancestor_identity()
        _ensure_secure_dir(sdir := _j(_cache_root(), "session_map"))
        tgt = _j(sdir, f"{int(pid)}_{re.sub(r'[^A-Za-z0-9_.-]+', '_', str(stt or 'noproc')) or 'noproc'}.json")
        eff = _s(latest_decision_id) or None
        if eff is None and preserve_existing_decision_id and os.path.isfile(tgt):
            with contextlib.suppress(Exception), open(tgt, "r", encoding="utf-8") as fh:
                if isinstance(p := json.load(fh), dict) and p.get("session_hash") == session_hash:
                    eff = _s(p.get("latest_decision_id")) or None
        _atomic_write_json(tgt, {"agy_pid": int(pid), "starttime": str(stt), "session_hash": str(session_hash), "workspace_hash": str(workspace_hash), "latest_decision_id": eff, "updated_ts": time.time()}, mode=0o600, indent=None, fsync=False)
        _sweep_stale_dir(sdir, now=time.time(), ttl=SESSION_MAP_TTL_SECONDS, exts=(".json",))

def _session_key_filename(plat, payload):
    cid = _s(os.environ.get("AGY_GUARD_ROOT_SESSION") or payload.get("conversationId") or payload.get("session_id")) or "default"
    cwd = _extract_payload_cwd(payload)
    rh = _sha256_short(_resolve_git_worktree_common_dir(cwd)[1] or cwd, 12)
    return f"{plat}_{re.sub(r'[^A-Za-z0-9_-]+', '_', cid).strip('_')[:32] or 'default'}_{rh}_{_sha256_short(f'{plat}:{cid}:{rh}', 12)}.json"

def _to_int(val):
    if val is not None and not isinstance(val, bool):
        with contextlib.suppress(TypeError, ValueError):
            return int(val)
    return None

def _eff_bridge_ttl_s(cfg=None):
    ov = _to_int(os.environ.get("AGY_BRIDGE_IN_PROGRESS_TTL_S"))
    raw_ttl = ov if (ov is not None and 5 <= ov <= 900) else (_to_int((cfg or {}).get("bridge_in_progress_ttl_s")) or int(BRIDGE_IN_PROGRESS_ACTIVE_TTL_SECONDS))
    return min(float(BRIDGE_IN_PROGRESS_TTL_SECONDS), float(max(5, min(900, raw_ttl))))

_ST_BASE = {"version": 3, "cum_read_lines": 0, "cum_read_bytes": 0, "budget_soft_nudged": False, "carryover_nudge_msg": None, "soft_warned_episode": 0, "override_local_only": False, "repo_planning_active": False, "heavy_intent_active": False, "mutation_intent_active": False, "bridge_status": "idle", "bridge_started_at": None, "bridge_in_flight_bg": False, "episode_id": 1, "last_collected_at": None, "last_decision_id": None, "pending_collect_audit": False, "prompt_turns": 0, "last_drift_hint_turn": 0, "last_drift_hint_episode": 0, "m1_primed_at": None, "m1_primed_budget": 0, "last_hot_predigest_at": None, "last_stop_audit_at": None, "last_stop_audit_diff_hash": None, "last_stop_audit_surfaced_hash": None, "last_stop_audit_cwd": None, "last_stop_audit_session_hash": None, "last_sidecar_audit_id": None, "last_log_compress_at": None, "last_log_compress_sha": None, "last_log_compress_surfaced_sha": None, "last_log_compress_cwd": None, "last_log_compress_session_hash": None, "last_bg_job_id": None, "last_bg_job_at": None, "last_bg_job_surfaced_id": None, "last_bg_job_cwd": None, "last_bg_job_session_hash": None, "last_cwd": None, "last_git_cwd": None, "last_model_id": None, "wave10_arm": None, "explicit_root": False, "compact_epoch_id": 0, "last_ctx_tokens": 0}
_ST_LIST_CAPS = (("large_files", 0), ("large_file_ids", 0), ("nudged_tasks", -1), ("seen_tool_ids", MAX_SEEN_TOOL_IDS), ("seen_sidecar_audit_ids", 64), ("seen_eval_prompt_hashes", 16), ("alerted_buckets", 32), ("observed_cwds", 16), ("observed_git_roots", 16), ("recent_edited_files", 16))
_ST_SCALARS = (("cum_read_lines", "i"), ("cum_read_bytes", "i"), ("soft_warned_episode", "i"), ("prompt_turns", "i"), ("last_drift_hint_turn", "i"), ("last_drift_hint_episode", "i"), ("m1_primed_budget", "i"), ("compact_epoch_id", "i"), ("last_ctx_tokens", "i"), ("budget_soft_nudged", "b"), ("override_local_only", "b"), ("repo_planning_active", "b"), ("heavy_intent_active", "b"), ("mutation_intent_active", "b"), ("bridge_in_flight_bg", "b"), ("pending_collect_audit", "b"), ("explicit_root", "b"), ("bridge_started_at", "f"), ("last_collected_at", "f"), ("m1_primed_at", "f"), ("last_hot_predigest_at", "f"), ("last_stop_audit_at", "f"), ("last_log_compress_at", "f"), ("last_bg_job_at", "f"))

def _normalize_state(raw, platform):
    st = {**_ST_BASE, "platform": platform, "updated_at": time.time(), "large_files": [], "large_file_ids": [], "file_read_lines": {}, "file_slice_counts": {}, "nudged_tasks": [], "seen_tool_ids": [], "seen_sidecar_audit_ids": [], "seen_eval_prompt_hashes": [], "alerted_buckets": [], "observed_cwds": [], "observed_git_roots": [], "recent_edited_files": [], "m1_recent_bridge_outcomes": [], "m1_denied_sigs": {}}
    if not isinstance(raw, dict):
        return st
    for k, cap in _ST_LIST_CAPS:
        if isinstance(v := raw.get(k), list):
            xs = [x for x in v if isinstance(x, str)]
            st[k] = list(dict.fromkeys(xs)) if cap == 0 else (xs[-cap:] if cap > 0 else xs)
    for k, kd in _ST_SCALARS:
        v = raw.get(k)
        if kd == "b":
            st[k] = bool(v)
        elif kd == "i" and (iv := _to_int(v)) is not None and iv >= 0:
            st[k] = iv
        elif kd == "f" and isinstance(v, (int, float)) and not isinstance(v, bool):
            st[k] = float(v)
    if isinstance(frl := raw.get("file_read_lines"), dict):
        st["file_read_lines"] = {k[:24]: iv for k, v in list(frl.items())[-MAX_TRACKED_FILES:] if isinstance(k, str) and k and (iv := _to_int(v)) is not None and iv >= 0}
    if isinstance(fsc := raw.get("file_slice_counts"), dict):
        st["file_slice_counts"] = {k[:24]: iv for k, v in list(fsc.items())[-MAX_TRACKED_FILES:] if isinstance(k, str) and k and (iv := _to_int(v)) is not None and iv >= 0}
    if isinstance(rbo := raw.get("m1_recent_bridge_outcomes"), list):
        st["m1_recent_bridge_outcomes"] = [bool(x) for x in rbo if isinstance(x, bool)][-8:]
    if isinstance(mds := raw.get("m1_denied_sigs"), dict):
        st["m1_denied_sigs"] = {str(k)[:96]: float(v) for k, v in list(mds.items())[-32:] if isinstance(k, str) and k and isinstance(v, (int, float)) and not isinstance(v, bool)}
    if isinstance(cn := raw.get("carryover_nudge_msg"), str) and cn.strip():
        st["carryover_nudge_msg"] = cn[:800]
    st["bridge_status"] = rs if (isinstance(rs := raw.get("bridge_status"), str) and rs in VALID_BRIDGE_STATUSES) else ("in_progress" if raw.get("bridge_in_progress") else "idle")
    ep = _to_int(raw.get("episode_id"))
    st["episode_id"] = ep if (ep is not None and (ep >= 1 or (ep == 0 and st["bridge_status"] == "in_progress"))) else 1
    if isinstance(ldi := raw.get("last_decision_id"), str) and ldi.strip():
        st["last_decision_id"] = ldi.strip()
    for hk, cap in (("last_stop_audit_diff_hash", 64), ("last_stop_audit_surfaced_hash", 64), ("last_stop_audit_cwd", 512), ("last_stop_audit_session_hash", 64), ("last_sidecar_audit_id", 64), ("last_log_compress_sha", 64), ("last_log_compress_surfaced_sha", 64), ("last_log_compress_cwd", 512), ("last_log_compress_session_hash", 64), ("last_bg_job_id", 64), ("last_bg_job_surfaced_id", 64), ("last_bg_job_cwd", 512), ("last_bg_job_session_hash", 64), ("last_cwd", 512), ("last_git_cwd", 512), ("last_model_id", 96), ("wave10_arm", 32)):
        if isinstance(hv := raw.get(hk), str) and hv.strip():
            st[hk] = hv.strip()[:cap]
    return st

def _fit_state_size(state):
    state["updated_at"], state["seen_tool_ids"], state["seen_eval_prompt_hashes"] = time.time(), state["seen_tool_ids"][-MAX_SEEN_TOOL_IDS:], state["seen_eval_prompt_hashes"][-16:]
    state["seen_sidecar_audit_ids"] = list(state.get("seen_sidecar_audit_ids") or [])[-64:]
    state["observed_cwds"] = list(state.get("observed_cwds") or [])[-16:]
    state["observed_git_roots"] = list(state.get("observed_git_roots") or [])[-16:]
    state["m1_recent_bridge_outcomes"] = list(state.get("m1_recent_bridge_outcomes") or [])[-8:]
    enc = lambda: json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    for fc, nc, sc in ((MAX_TRACKED_FILES, None, None), (16, 20, 16)):
        if len(frl := state["file_read_lines"]) > fc:
            state["file_read_lines"] = dict(sorted(frl.items(), key=lambda kv: kv[1], reverse=True)[:fc])
        if isinstance(fsc := state.get("file_slice_counts"), dict) and len(fsc) > fc:
            keep_k = set(state["file_read_lines"].keys())
            trimmed = {k: v for k, v in fsc.items() if k in keep_k}
            if len(trimmed) > fc:
                trimmed = dict(sorted(trimmed.items(), key=lambda kv: kv[1], reverse=True)[:fc])
            state["file_slice_counts"] = trimmed
        if len(raw := enc()) <= MAX_SESSION_BYTES:
            return raw
        if nc:
            state["nudged_tasks"], state["seen_tool_ids"] = state["nudged_tasks"][-nc:], state["seen_tool_ids"][-sc:]
            state["seen_sidecar_audit_ids"] = list(state.get("seen_sidecar_audit_ids") or [])[-32:]
    lf, li = state["large_files"], state["large_file_ids"]
    while len(raw := enc()) > MAX_SESSION_BYTES and len(lf) > 3:
        lf, li = lf[len(lf) // 2:], li[len(li) // 2:]
        state["large_files"], state["large_file_ids"] = lf, li
    if len(raw) > MAX_SESSION_BYTES:
        mds = dict(list((state.get("m1_denied_sigs") or {}).items())[-8:])
        fsc_s = dict(sorted((state.get("file_slice_counts") or {}).items(), key=lambda kv: kv[1], reverse=True)[:16])
        state.update(large_files=lf[-3:], large_file_ids=li[-3:], file_slice_counts=fsc_s, nudged_tasks=state["nudged_tasks"][-5:], seen_tool_ids=state["seen_tool_ids"][-8:], seen_sidecar_audit_ids=list(state.get("seen_sidecar_audit_ids") or [])[-32:], observed_cwds=list(state.get("observed_cwds") or [])[-8:], observed_git_roots=list(state.get("observed_git_roots") or [])[-8:], carryover_nudge_msg=None, m1_denied_sigs=mds)
        raw = enc()
    return raw

def _with_session_state(plat, payload, cb):
    _ensure_secure_dir(_cache_root())
    _ensure_secure_dir(sdir := _sessions_dir())
    sp, lp = _j(sdir, fn := _session_key_filename(plat, payload)), _j(sdir, f".{fn}.lock")
    def _do():
        raw = None
        if os.path.isfile(sp):
            with contextlib.suppress(Exception), open(sp, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        res, mod = cb(st := _normalize_state(raw, plat))
        if mod:
            _atomic_write_bytes(sp, _fit_state_size(st), mode=0o600, fsync=(os.environ.get("AGY_GUARD_FSYNC", "0") == "1"))
        return res
    return _locked(lp, _do)

def _record_funnel_event(event, payload=None, *, platform="agy"):
    ev = str(event.get("event") or event.get("event_type") or "unknown")
    try:
        os.makedirs(tdir := os.path.dirname(tpath := _telemetry_file_path()), exist_ok=True)
        ts, ws_h, ep = _utc_now_iso(), _sha256_short(_extract_payload_cwd(payload), 12), event.get("episode_id")
        sess_h = _sha256_short(_session_key_filename(platform, payload), 16) if isinstance(payload, dict) else ""
        clean = {"schema_version": FUNNEL_SCHEMA_VERSION, "event_id": _uuid4_str(), "ts": ts, "ts_utc": ts, "date_local": _local_today_str(), "event": ev, "workspace_hash": ws_h, "session_hash": sess_h, "episode_id": ep if isinstance(ep, int) and not isinstance(ep, bool) else None, "mode": str(event.get("mode") or _resolve_mode()), "synthetic": _is_synthetic(payload), "guard_version": GUARD_VERSION, "policy_version": POLICY_VERSION}
        clean.update({k: (_sanitize_text(v) if isinstance(v, str) else v) for k, v in event.items() if k not in clean})
        lpath, mbytes, cwin, wrote = _j(tdir, ".guard_funnel.lock"), _funnel_max_bytes(), 60.0, False
        with contextlib.suppress(ValueError):
            cwin = max(0.0, float(_s(os.environ.get("AGY_GUARD_COALESCE_WINDOW_S") or "60")))
        if cwin > 0.0 and ev == "guard_decision" and clean.get("action") == "would_deny" and clean.get("mode") in ("advisory", "shadow") and clean.get("reason") and sess_h:
            with contextlib.suppress(Exception):
                from _bridge_util import append_jsonl_coalesced as _append_coalesced
                clean["ts_epoch"] = time.time()
                _rotate_funnel_if_needed(tpath, mbytes)
                _append_coalesced(tpath, clean, coalesce_key=("would_deny", clean["reason"], sess_h), window_s=cwin, lock_path=lpath)
                wrote = True
        if not wrote:
            line = json.dumps(clean, ensure_ascii=False, separators=(",", ":")) + "\n"
            def _w():
                _rotate_funnel_if_needed(tpath, mbytes)
                with open(tpath, "a", encoding="utf-8") as fh:
                    fh.write(line)
                    fh.flush()
                    if os.environ.get("AGY_GUARD_FSYNC", "0") == "1":
                        os.fsync(fh.fileno())
            _locked(lpath, _w)
        if ev in ("guard_decision", "prompt_nudge") and sess_h:
            _write_session_map(session_hash=sess_h, workspace_hash=ws_h, latest_decision_id=(did := _s(clean.get("decision_id")) or None), preserve_existing_decision_id=(did is None))
    except Exception as exc:
        _log_guard_error(str(event.get("platform") or platform), ev, exc)

def _emit(ev, plat, mode, payload, **kw): _record_funnel_event({"event": ev, "event_type": kw.pop("event_type", ev), "platform": plat, "mode": mode, **kw}, payload=payload, platform=plat)
def _find_exec_bin(ev, bname, fb):
    import shutil
    e = _s(os.environ.get(ev))
    return any(c and os.path.isfile(c) and os.access(c, os.X_OK) for c in (os.path.expanduser(e) if e else "", shutil.which(bname) or "", fb))
def _probe_ego_browser(): return {"installed": (ok := _find_exec_bin("AGY_BRIDGE_EGO_BROWSER", "ego-browser", _j(_home_dir(), ".local", "bin", "ego-browser"))), "executable": ok}
def _probe_rclone(): return _find_exec_bin("_UNUSED_RCLONE_ENV", "rclone", _j(_home_dir(), ".local", "bin", "rclone"))

def _probe_browser_harness():
    home, td, needles = _home_dir(), _s(os.environ.get("TMPDIR")), ("browser-harness", "browser_harness")
    inst = _find_exec_bin("AGY_BRIDGE_BROWSER_HARNESS", "browser-harness", _j(home, ".local", "share", "jev-ultrafast", ".venv", "bin", "browser-harness"))
    ipc, running = False, False
    uid_s = str(os.getuid()) if hasattr(os, "getuid") else "0"
    for sd in dict.fromkeys(["/tmp", f"/run/user/{uid_s}", _j(home, ".cache")] + ([td] if td else [])):
        if os.path.isdir(sd):
            with contextlib.suppress(OSError), os.scandir(sd) as it:
                if any(any(n in e.name.lower() for n in needles) for e in it):
                    ipc = True
                    break
    if inst or ipc:
        if sys.platform != "darwin" and os.path.isdir("/proc"):
            with contextlib.suppress(OSError), os.scandir("/proc") as it:
                for e in it:
                    if e.name.isdigit():
                        with contextlib.suppress(OSError), open(_j(e.path, "cmdline"), "rb") as fh:
                            if any(n in fh.read(512).lower() for n in (b"browser-harness", b"browser_harness")):
                                running = True
                                break
        else:
            import subprocess
            with contextlib.suppress(Exception):
                p = subprocess.run(["ps", "-ax", "-o", "command="], capture_output=True, text=True, timeout=0.5, check=False)
                running = p.returncode == 0 and any(n in (p.stdout or "").lower() for n in needles)
    return {"installed": inst, "running": running, "ipc_present": ipc}

def _local_llm_health_cache_path():
    return _s(os.environ.get("AGY_BRIDGE_LOCAL_HEALTH_CACHE")) or _j(os.path.expanduser("~"), ".cache", "agy-gemini-bridge", "local_llm_health.json")

def _local_llm_health_ttl(opts):
    raw = load_guard_config_file()
    if "local_llm_health_ttl_s" in raw and raw.get("local_llm_health_ttl_s") is not None:
        return max(1.0, float(opts.get("local_llm_health_ttl_s") or 180.0))
    return max(180.0, float(opts.get("local_llm_health_ttl_s") or 180.0))

def _refresh_local_llm_health_if_stale(opts):
    if not opts.get("local_llm_auto", True):
        return
    cp = _local_llm_health_cache_path()
    lu = _s(opts.get("local_llm_url") or "http://127.0.0.1:11435/v1/chat/completions").rstrip("/")
    ttl_s, now = _local_llm_health_ttl(opts), time.time()
    if os.path.isfile(cp):
        with contextlib.suppress(Exception), open(cp, "r", encoding="utf-8") as fh:
            if isinstance(d := json.load(fh), dict) and _s(d.get("llm_url") or d.get("url")).rstrip("/") == lu:
                tv = next((d[k] for k in ("checked_at", "checked_at_ts", "ts", "timestamp") if d.get(k) is not None), None)
                exp = d.get("expires_at")
                eff_ttl = max(ttl_s, float(d.get("ttl_s") or 0))
                if 0.0 <= (now - (float(tv) if tv is not None else os.path.getmtime(cp))) <= eff_ttl and (exp is None or now <= float(exp)):
                    return
    with contextlib.suppress(Exception):
        import pool_router as pr  # type: ignore
        pr.probe_local_llm_cached(llm_url=lu, ttl_s=ttl_s, allow_live_probe=True, probe_timeout_s=0.12, api_key_env=_s(opts.get("local_llm_api_key_env")) or None)
        return
    import urllib.request
    mu = (lu[:-20] + "/v1/models") if lu.endswith("/v1/chat/completions") else (lu + ("/models" if lu.endswith("/v1") else "/v1/models"))
    ok, rsn, models = False, "unreachable", []
    try:
        with urllib.request.urlopen(urllib.request.Request(mu, method="GET"), timeout=0.12) as resp:
            ok, rsn = 200 <= int(getattr(resp, "status", 200)) < 300, "ok"
            with contextlib.suppress(ValueError):
                if isinstance(p := json.loads(resp.read().decode("utf-8", errors="replace") or "{}"), dict) and isinstance(p.get("data"), list):
                    models = [str(it["id"]) for it in p["data"] if isinstance(it, dict) and it.get("id")]
    except Exception as exc:
        rsn = f"probe_error:{type(exc).__name__}"
    ts = time.time()
    with contextlib.suppress(Exception):
        _atomic_write_json(cp, {"healthy": ok, "llm_url": lu, "models_url": mu, "checked_at": ts, "expires_at": ts + ttl_s, "ttl_s": ttl_s, "reason": rsn, "models": models}, mode=0o600, indent=None, fsync=False)

def _handle_session_start(plat, payload=None, *, opts=None, mode=None):
    cwd = _extract_payload_cwd(payload)
    cd = {"schema_version": SCHEMA_VERSION, "platform": plat, "ts_utc": _utc_now_iso(), "created_at": time.time(), "ttl_s": ENV_CACHE_TTL_SECONDS, "devtools_active_port": _probe_devtools_active_port(), "browser_harness": _probe_browser_harness(), "ego_browser": _probe_ego_browser(), "rclone_available": _probe_rclone(), "local_llm_11435": _probe_tcp_loopback(11435, timeout=0.25)}
    with contextlib.suppress(Exception):
        _ensure_secure_dir(_cache_root())
        _atomic_write_json(_env_cache_path(cwd), cd, mode=0o600, indent=None, fsync=False)
    if isinstance(payload, dict):
        _write_session_map(session_hash=_sha256_short(_session_key_filename(plat, payload), 16), workspace_hash=_sha256_short(cwd, 12), preserve_existing_decision_id=True)
        pcid = _s(payload.get("conversationId") or payload.get("session_id") or payload.get("conversation_id"))
        prcid = _s(payload.get("rootConversationId") or payload.get("root_conversation_id"))
        pparent = _s(payload.get("parentConversationId") or payload.get("parent_conversation_id") or payload.get("parentSessionId") or payload.get("parent_session_id"))
        sub_flag = _is_subagent_payload_flag(payload)
        atype = _s(payload.get("agentType") or payload.get("agent_type")).lower()
        is_child_atype = bool(atype and atype not in ("main", "root", "coordinator", "primary", "default"))
        mcid = parse_antigravity_source_metadata().get("conversation_id")
        mark_root = bool(pcid and not pparent and not sub_flag and not is_child_atype and not (prcid and prcid != pcid) and ((mcid and pcid == mcid) or not _resolve_session_map_parent(pcid)))
        exp_cwd = _has_explicit_payload_cwd(payload)
        obs_cwd, obs_git = _compute_observed_cwds(cwd, explicit_cwd=exp_cwd)
        if mark_root or ((pcid or exp_cwd) and (obs_cwd or obs_git)):
            def _ss_upd(st):
                mod = False
                if mark_root and not st.get("explicit_root"):
                    st["explicit_root"], mod = True, True
                if _apply_observed_cwds(st, obs_cwd, obs_git, explicit_cwd=exp_cwd):
                    mod = True
                return None, mod
            _with_session_state(plat, payload, _ss_upd)
    opts, mode = opts or _load_guard_config_options(), mode or _resolve_mode()
    if isinstance(payload, dict) and int(opts.get("wave10_holdout_pct") or 0) > 0:
        sh_ss = _resolve_job_session_hash(plat, payload)
        arm_ss = _resolve_wave10_arm(sh_ss, opts.get("wave10_holdout_pct", 0))
        def _ss_arm(st):
            if "w10:arm_logged" in st["seen_tool_ids"]:
                return (False, int(st["episode_id"])), False
            _seen_add(st, "w10:arm_logged")
            st["wave10_arm"] = arm_ss
            return (True, int(st["episode_id"])), True
        arm_new, ep_ss = _with_session_state(plat, payload, _ss_arm)
        if arm_new:
            _emit("session_arm_assigned", plat, mode, payload, episode_id=ep_ss, wave10_arm=arm_ss, agy_session_id=_resolve_agy_session_id_guard(payload), holdout_pct=int(opts.get("wave10_holdout_pct") or 0), status="ok")
    _refresh_local_llm_health_if_stale(opts)
    if opts.get("autopilot", True) and mode != "off":
        _predigest_dirty_hot_files(plat, cwd, opts, payload, mode)
    if not (opts.get("autopilot") and mode in _ACTIVE_MODES):
        return {}
    ps = "cold"
    with contextlib.suppress(Exception):
        import autopilot as ap  # type: ignore
        if ap.probe_warm_daemon(timeout_s=0.06)[0]:
            ps = "ready"
        elif _env_flag(os.environ, "AGY_BRIDGE_AUTO_WARM") is not False and not _env_flag(os.environ, "AGY_BRIDGE_NO_LAUNCH") and opts.get("browser_policy", "existing-first") != "existing-only" and opts.get("auto_warm_daemon"):
            w = ap.trigger_background_warm_daemon()
            ps = "warming" if w.get("started") or w.get("debounced") else "cold"
    return _hook_msg_response(plat, "SessionStart", f"[agy-bridge autopilot: ON | mode={mode} | everyday={'ON' if opts.get('everyday_auto') else 'OFF'} | bg-dispatch={'ON' if opts.get('background_dispatch') else 'OFF'} | warm-pool={ps}] Native tools ready: mcp_agy-gemini-bridge_bridge_run / bridge_jobs / bridge_autopilot / bridge_usage.")

def _norm_prompt(text):
    raw, low = _s(text), _s(text).lower()
    unw = reqs[-1].strip() if ("<user_request>" in low and (reqs := USER_REQUEST_RE.findall(raw))) else ((CONTEXT_SUMMARY_RE.sub("", raw) if "<context_summary>" in low else raw).strip())
    return re.sub(r"(?m)^\s*(?:>\s*)+", "", unw).strip() if (unw and (unw.lstrip().startswith(">") or "\n>" in unw or "\n >" in unw)) else unw

def _read_local_llm_health_cached_fast(opts):
    cp = _local_llm_health_cache_path()
    if opts.get("local_llm_auto", True) and os.path.isfile(cp):
        with contextlib.suppress(Exception), open(cp, "r", encoding="utf-8") as fh:
            if isinstance(d := json.load(fh), dict):
                lu, cu = _s(opts.get("local_llm_url") or "http://127.0.0.1:11435/v1/chat/completions").rstrip("/"), _s(d.get("llm_url") or d.get("url")).rstrip("/")
                if not (cu and cu != lu):
                    tv = next((d[k] for k in ("checked_at", "checked_at_ts", "ts", "timestamp") if d.get(k) is not None), None)
                    exp, ttl_v = d.get("expires_at"), max(1.0, float(opts.get("local_llm_health_ttl_s") or 30), float(d.get("ttl_s") or 0))
                    return 0 <= (time.time() - (float(tv) if tv is not None else os.path.getmtime(cp))) <= ttl_v and (exp is None or time.time() <= float(exp)) and bool(d.get("healthy", False))
    return False

def _check_bg_safety(text, low, max_chars=4000):
    if not (s := _s(text)) or len(s) > max_chars:
        return False, ("empty_prompt" if not s else "exceeds_max_chars")
    if _LOCAL_IMPERATIVE_CONTEXT_RE.search(s):
        return False, "references_local_context"
    if not any(c in low for c in _SEMANTIC_CUES):
        return True, None
    ok, rsn = is_safe_for_background_predispatch_common(s, tier="everyday", max_chars=max_chars)
    return ok, (None if ok else rsn)

def _build_prompt_nudge_message(*, tier, repo_planning, execution_writing, recommended_model, recommended_thinking, browser_policy, bg_job_id=None, decision_id=None, is_fanout=False, is_stacktrace=False, bg_pool=None, task_type=None, max_parallel_tabs=None, max_heavy_tabs=None, opts=None):
    if tier not in ("heavy", "everyday"):
        return ""
    m, t = recommended_model or "4 Neon", recommended_thinking or "XHigh"
    ds = f" (decision_id={decision_id})" if decision_id else ""
    if bg_job_id:
        return f'[agy-bridge autopilot] Background {"Local :11435" if bg_pool == "local-llm" else "Web Gemini"} job {bg_job_id} ({m} / {t}) is ALREADY RUNNING for this prompt. Do NOT answer from scratch \u2014 call mcp_agy-gemini-bridge_bridge_jobs(action="wait", job_id="{bg_job_id}", timeout_seconds=120) to fetch the completed answer and save AGY quota.{ds}'
    pn = {"existing-only": "Browser policy: existing-only (reuses attached Chrome when invoked; no warm pool).", "existing-first": "Browser policy: existing-first (reuses attached Chrome when invoked)."}.get(browser_policy, "Browser policy: warm-pool.")
    if is_fanout:
        eff_cfg = opts if isinstance(opts, dict) else _load_guard_config_options()
        max_tabs = int(max_parallel_tabs) if max_parallel_tabs is not None else resolve_max_parallel_tabs(cfg=eff_cfg, env=os.environ)
        max_heavy = int(max_heavy_tabs) if max_heavy_tabs is not None else resolve_max_heavy_tabs(max_slots=max_tabs, cfg=eff_cfg, env=os.environ)
        fn = f" Parallel fanout option: launch parallel bridge_run(background=True) slots (up to {max_tabs} tabs / {max_heavy} heavy) or agy-bridge fanout. "
    else:
        fn = ""
    is_heavy_rec = ("neon" in m.lower()) or (t.lower() == "xhigh")
    bg_arg = ", background=True" if is_heavy_rec else ""
    wait_hint = " Then poll via bridge_jobs(action='wait', job_id='...', timeout_seconds=120)." if is_heavy_rec else ""
    if is_stacktrace:
        body = f"Stacktrace / log analysis candidate detected (recommended: {m} / {t}). Call mcp_agy-gemini-bridge_bridge_run(prompt='...', model='{m}', thinking='{t}'{bg_arg}) FIRST before answering locally.{wait_hint}"
    elif repo_planning or (tier == "heavy" and not execution_writing and task_type != "design-canvas"):
        body = f'{"Repo planning / multi-doc task detected" if repo_planning else "Heavy-context task detected"} (recommended: {m} / {t}). Step 1: Run at most 1-2 fast discovery calls (quick_outline / batch_search) to collect exact file paths. Step 2: Immediately offload via mcp_agy-gemini-bridge_bridge_run(project=".", files=[...], model="{m}", thinking="{t}", background=True) and collect with bridge_jobs(action="wait", job_id="...", timeout_seconds=120) \u2014 do NOT read full large files locally.'
    else:
        th = "design-canvas" if task_type == "design-canvas" else ("content-draft" if execution_writing else "research")
        body = f"{'Writing/execution' if (execution_writing or task_type == 'design-canvas') else 'Everyday'} offload candidate detected (recommended: {m} / {t}). Call mcp_agy-gemini-bridge_bridge_run(prompt='...', {f'task_type={th!r}, ' if th != 'research' else ''}model='{m}', thinking='{t}'{bg_arg}) FIRST before answering locally (or CLI `agy-bridge run --type {th} --title '...' --model '{m}' --thinking {t} --instructions '...'`).{wait_hint}"
    return f"[agy-guard] {body}{fn} {pn}{ds}"

def _allow_local_4b_predispatch(text, opts, *, tier="everyday", repo_planning=False):
    if not opts.get("local_llm_auto", True) or repo_planning or tier not in ("everyday", "research"):
        return False
    max_ch = min(2500, max(1, int(opts.get("local_llm_max_chars") or 2500)))
    s = _s(text)
    if not s or len(s) > max_ch:
        return False
    if _ENGINEERING_ACTION_4B_BLOCK_RE.search(_URL_STRIP_FALLBACK_RE.sub(" ", s)):
        return False
    return _check_bg_safety(s, normalize_ws_lower(s), max_ch)[0]

def _compute_dispatch_preview(*, normalized, low_norm, would_nudge, tier, repo_planning, worker_exempt, override, signals, opts):
    if worker_exempt or override:
        return ("skip_worker_brief", "worker_exempt") if worker_exempt else ("skip_override", "override_local_only")
    if not would_nudge:
        return (f"skip_{k}", None) if (k := next((s for s in ("trivial_local", "slash_command") if s in signals), None)) else ("skip_no_nudge", None)
    if not opts.get("autopilot", True) or not opts.get("background_dispatch", True):
        return "nudge_only", ("autopilot_off" if not opts.get("autopilot", True) else "bg_dispatch_disabled")
    bp = str(opts.get("browser_policy") or "existing-first")
    att_blk = bp in ("existing-only", "existing-first") and not opts.get("existing_attached_bg_dispatch", False)
    map_r = lambda r: "local_repo_context" if r == "references_local_context" else (r or "local_repo_context")
    if (sem_r := _check_bg_safety(normalized, low_norm, 1_000_000)[1]) in ("mutation_intent", "session_referential", "explicit_bridge_orchestration"):
        return "nudge_only", ("existing_chrome_policy" if att_blk else map_r(sem_r))
    if tier == "everyday" and _allow_local_4b_predispatch(normalized, opts, tier=tier, repo_planning=repo_planning) and _read_local_llm_health_cached_fast(opts):
        return "bg_predispatch_eligible", None
    if att_blk or tier != "everyday":
        return "nudge_only", ("existing_chrome_policy" if att_blk else ("local_repo_context" if repo_planning else "heavy_tier"))
    safe, safe_r = _check_bg_safety(normalized, low_norm, int(opts.get("bg_dispatch_max_chars") or 4000))
    return ("nudge_only", map_r(safe_r)) if not safe else (("nudge_only", "existing_chrome_not_ready") if (bp in ("existing-only", "existing-first") and not _probe_devtools_active_port().get("reachable")) else ("bg_predispatch_eligible", None))

def _is_pasted_log_stack(text, low=None):
    if len(text) < 120 or len(lines := [ln for ln in text.splitlines() if ln.strip()]) < 4:
        return False
    return (len(lines) >= 10 and len(text) >= 500) or (any(k in (normalize_ws_lower(text) if low is None else low) for k in ("traceback", "line ", "error", "warning", "note:", "undefined symbols", "sanitizer", "segmentation fault", "failed ", "exception", "at ")) and bool(PASTED_LOG_STACK_RE.search(text)))

def _split_clauses(norm, low):
    return ([c.strip() for c in CLAUSE_SPLIT_RE.split(norm) if c and c.strip()] or [norm]) if any(d in low for d in ("\uff0c", ",", "\u3002", ";", "\uff1b", "!", "\uff01", "?", "\uff1f", "\n", ".", "but", "however", "instead", "\u4f46", "\u4e0d\u8fc7", "\u800c\u662f")) else [norm]

def detect_visual_artifact_intent(prompt: str) -> str | None:
    """Route diagram/SVG/architecture-drawing/illustration requests to 'design-canvas'."""
    if not (norm := _norm_prompt(prompt)) or not VISUAL_ARTIFACT_INTENT_RE.search(norm):
        return None
    return "design-canvas" if any(VISUAL_ARTIFACT_INTENT_RE.search(c) and not (NEGATION_CLAUSE_RE.search(c) or LIGHT_EDIT_ANCHOR_RE.search(c)) for c in _split_clauses(norm, normalize_ws_lower(norm))) else None

def _build_intent_res(opts, eff_sens, norm, low, *, wn=False, sc=0, tier="none", rsn="below_threshold", sigs=None, clauses=None, penalties=None, wx=False, ov=False, rp=False, ew=False):
    bp, sigs, rm, rt = str(opts.get("browser_policy") or "existing-first"), sigs or [], None, None
    if wn:
        if rp or (tier == "heavy" and not ew):
            rm, rt = "4 Neon", "XHigh"
        elif ew:
            eng_m = opts.get("default_engineering_model")
            eng_is_c = bool(eng_m and "carbon" in str(eng_m).lower())
            rm = str(opts.get("default_execution_model") or (None if eng_is_c else eng_m) or opts.get("default_everyday_model") or "4 Neon")
            rt = str(opts.get("default_execution_thinking") or (None if eng_is_c else opts.get("default_engineering_thinking")) or opts.get("default_everyday_thinking") or "XHigh")
        else:
            rm, rt = str(opts.get("default_everyday_model") or "4 Neon"), str(opts.get("default_everyday_thinking") or "XHigh")
    disp, sr = _compute_dispatch_preview(normalized=norm, low_norm=low, would_nudge=wn, tier=tier, repo_planning=rp, worker_exempt=wx, override=ov, signals=sigs, opts=opts)
    vtt = "design-canvas" if "visual_artifact" in sigs else None
    msg = _build_prompt_nudge_message(tier=tier, repo_planning=rp, execution_writing=ew, recommended_model=rm, recommended_thinking=rt, browser_policy=bp, is_fanout=bool(_FANOUT_RE.search(norm)), is_stacktrace=("pasted_log_stack" in sigs), task_type=vtt, opts=opts) if wn else ""
    return {"would_nudge": wn, "score": sc, "tier": tier, "task_type": vtt or ("content-draft" if ew else ("architecture" if rp else "research")), "reason": rsn, "override": ov, "signals": sigs, "normalized_text": norm, "clauses": clauses or [], "penalties": penalties or [], "worker_exempt": wx, "repo_planning": rp, "execution_writing": ew, "recommended_model": rm, "recommended_thinking": rt, "role_label": f"{rm} / {rt}" if wn else "", "dispatch_decision": disp, "bg_skip_reason": sr, "rendered_nudge": msg, "trigger_sensitivity": eff_sens, "browser_policy": bp}

def classify_prompt_intent(text: str, *, everyday=None, sensitivity=None, session_ctx=None, _opts=None) -> dict:
    """5-rule deterministic prompt classifier with role routing and safety guards."""
    opts = _opts if _opts is not None else _load_guard_config_options()
    eff_sens = _normalize_trigger_sensitivity(sensitivity if sensitivity is not None else opts.get("trigger_sensitivity"), default=DEFAULT_TRIGGER_SENSITIVITY)
    norm = _norm_prompt(text)
    low = normalize_ws_lower(norm) if norm else ""
    if not norm:
        return _build_intent_res(opts, eff_sens, norm, low)
    # Rule 1: Explicit override / worker marker / trivial greeting / <=1-line cmd / slash cmd -> skip
    for rx, sig, ov, wx in ((WORKER_BRIEF_RE, "worker_exempt", False, True), (AUTOMATED_BANNER_RE, "automated_banner", False, True), (OVERRIDE_RE, "override_local_only", True, False)):
        if rx.search(norm):
            return _build_intent_res(opts, eff_sens, norm, low, sigs=[sig], rsn=("override_local_only" if ov else "below_threshold"), ov=ov, wx=wx, clauses=[norm])
    if low.rstrip("!.。\uff01?\uff1f~\uff5e ") in _TRIVIAL_EXACT or (len(low) <= 220 and TRIVIAL_LOCAL_RE.fullmatch(norm)) or (len(low) <= 160 and LOCAL_GIT_ONLY_RE.fullmatch(norm)):
        return _build_intent_res(opts, eff_sens, norm, low, sigs=["trivial_local"], clauses=[norm])
    if norm.startswith("/") and re.match(r"^/[A-Za-z0-9_:-]+(?:\s|$)", norm):
        return _build_intent_res(opts, eff_sens, norm, low, sigs=["slash_command"], clauses=[norm])
    clauses = _split_clauses(norm, low)
    nn_cl = [c for c in clauses if not NEGATION_CLAUSE_RE.search(c)]
    penalties = ["negated_clause"] if len(nn_cl) < len(clauses) else []
    nn_txt = " ".join(nn_cl).strip()
    if not nn_txt:
        return _build_intent_res(opts, eff_sens, norm, low, clauses=clauses, penalties=penalties)
    ev_on = everyday if everyday is not None else (bool(EXPLICIT_BRIDGE_REQUEST_RE.search(norm)) if eff_sens == "conservative" else bool(opts.get("everyday_auto", True)))
    is_stk, nwlen, has_q = _is_pasted_log_stack(norm, low), len(re.sub(r"[\s\W]+", "", norm)), ("?" in norm or "\uff1f" in norm)
    light_rx = EXPLICIT_LIGHT_PHRASE_RE if is_stk else LIGHT_EDIT_ANCHOR_RE
    any_light = bool(light_rx.search(nn_txt) or (len(clauses) == 1 and light_rx.search(norm)))
    is_slk = bool(STATUS_PHASE_LOOKUP_RE.search(nn_txt) and not ACTIVE_PLANNING_IMPERATIVE_RE.search(nn_txt))
    multi_doc = bool(LOCAL_MULTI_DOC_SIGNAL_RE.search(nn_txt) or len({m.group(0).lower() for m in _SINGLE_FILE_OR_PATH_RE.finditer(nn_txt)}) >= 2)
    rp = bool(not is_slk and (multi_doc or REPO_PLANNING_DOC_RE.search(nn_txt)) and (REPO_PLANNING_INTENT_RE.search(nn_txt) or PLANNING_DOC_MUTATION_RE.search(nn_txt) or DELIVERABLE_SIGNAL_RE.search(nn_txt)))
    strong = bool(rp or STRONG_HEAVY_RE.search(nn_txt) or STRONG_PLANNING_AUDIT_RE.search(nn_txt) or (not is_slk and REPO_PLANNING_DOC_RE.search(nn_txt) and ACTIVE_PLANNING_IMPERATIVE_RE.search(nn_txt)))
    # Rule 4: Short ambiguous edit / light anchor without strong heavy -> skip
    if any_light and not strong:
        return _build_intent_res(opts, eff_sens, norm, low, clauses=clauses, penalties=penalties + ["light_edit_anchor"])
    has_act = bool(ACTION_SIGNAL_RE.search(nn_txt) or DEEP_ACTION_SIGNAL_RE.search(nn_txt))
    has_obj, has_consult = bool(OBJECT_SIGNAL_RE.search(nn_txt)), bool(OPEN_ENGINEERING_CONSULT_RE.search(nn_txt))
    weak_act, weak_obj = bool(WEAK_ACTION_SIGNAL_RE.search(nn_txt)), bool(WEAK_OBJECT_SIGNAL_RE.search(nn_txt))
    srefs = len(set(_STRUCTURAL_REF_RE.findall(nn_txt))) if any(c in nn_txt for c in ("`", ".", "/")) else 0
    struct_hit = bool(not is_slk and len(norm) >= 24 and ((len(nn_cl) >= 3 and len(norm) >= 45 and has_act) or (srefs >= 2 and (len(norm) >= 40 or has_q or has_act or has_consult))))
    short_st = len(norm) <= 80 and (is_slk or (_SHORT_STATUS_CHECK_RE.search(nn_txt) and not has_act and not strong))
    read_p = bool(isinstance(session_ctx, dict) and not short_st and any(int(session_ctx.get(k) or 0) >= v for k, v in (("cum_read_lines", 600), ("cum_read_bytes", 30720), ("large_files_count", 1))))
    plan_p = bool(isinstance(session_ctx, dict) and not short_st and session_ctx.get("repo_planning_active") and len(norm) >= 12 and (has_q or has_act or REPO_PLANNING_INTENT_RE.search(nn_txt)))
    vis, tech_q = bool(detect_visual_artifact_intent(nn_txt)), bool(TECHNICAL_DOMAIN_RE.search(nn_txt) and has_q)
    ev_kw = bool(EVERYDAY_OFFLOAD_RE.search(nn_txt) and (nwlen >= 12 or EVERYDAY_OFFLOAD_RE.search(_SHORT_EVERYDAY_VERBS_RE.sub(" ", nn_txt))))
    sigs = [s for s, on in (("strong_heavy", strong), ("repo_planning", rp), ("planning_doc_mutation", not is_slk and bool(PLANNING_DOC_MUTATION_RE.search(nn_txt))), ("action", has_act), ("object", has_obj), ("scope_depth", bool(SCOPE_DEPTH_SIGNAL_RE.search(nn_txt))), ("structural_bonus", struct_hit or (not is_slk and len(norm) >= 16 and has_q and (has_obj or bool(TECHNICAL_DOMAIN_RE.search(nn_txt))))), ("session_read_pressure", read_p), ("session_planning_carry", plan_p), ("pasted_log_stack", is_stk), ("visual_artifact", vis)) if on]
    # Rule 2: Heavy / repo_planning / >=2 refs / pasted stack / visual / pressured session
    press_heavy = (read_p or plan_p) and ((has_act and (has_obj or weak_obj or tech_q)) or (weak_act and has_obj))
    is_heavy = (strong and (rp or multi_doc or srefs >= 2 or len(nn_cl) >= 2 or bool(STRONG_HEAVY_RE.search(nn_txt)))) if eff_sens == "conservative" else (strong or struct_hit or press_heavy or (eff_sens == "proactive" and has_act and has_obj) or (bool(DEEP_ACTION_SIGNAL_RE.search(nn_txt)) and has_obj and not ev_kw) or (is_stk and (has_act or has_obj)))
    # Rule 3: Non-trivial everyday offload (>=12 non-ws / >=40 chars question/draft/explain/compare)
    is_ev = bool(ev_on and not short_st and not _is_self_debug(norm, low) and (ev_kw or (nwlen >= 12 and (is_stk or vis or (has_consult and (struct_hit or has_act or has_q)) or (has_act and has_obj) or (tech_q and "scope_depth" in sigs) or (len(nn_txt) >= 40 and (has_q or bool(WRITING_ACTION_RE.search(nn_txt))) and has_obj)))))
    if is_ev and has_consult and "open_consult_everyday" not in sigs and not is_heavy:
        sigs.append("open_consult_everyday")
    clean_ev = is_ev and not strong and not rp and not struct_hit and not multi_doc and not DEEP_ACTION_SIGNAL_RE.search(nn_txt) and (ev_kw or vis or "open_consult_everyday" in sigs or bool(EVERYDAY_ITERATIVE_REFINEMENT_RE.search(nn_txt))) and not (press_heavy and has_act and not ev_kw)
    ew = bool(WRITING_ACTION_RE.search(nn_txt) and not rp and not NON_EXECUTION_HEAVY_RE.search(nn_txt))
    if is_heavy and not clean_ev:
        tier, rsn, sc = "heavy", "heavy_intent_prompt", max(3, len(sigs))
    elif is_ev:
        tier, rsn = "everyday", "everyday_intent_prompt"
        sc = 2 if not (struct_hit or (has_act and has_obj) or read_p or plan_p) else max(2, len(sigs))
    else:
        if (weak_act or weak_obj) and not has_act and not has_obj:
            sigs = ["weak_action_object"] + sigs
            sc = 2 if (read_p or plan_p) else 1
        elif weak_act and has_obj:
            sigs = ["weak_action_object"] + sigs
            sc = 1
        else:
            sc = min(1, len(sigs))
        tier, rsn = "none", "below_threshold"
    return _build_intent_res(opts, eff_sens, norm, low, wn=(tier != "none"), sc=sc, tier=tier, rsn=rsn, sigs=list(dict.fromkeys(sigs)), clauses=clauses, penalties=penalties, rp=rp, ew=ew)

def _is_self_debug(norm, low):
    return len(norm) <= 240 and ("agy-gemini-bridge" in low or "agy_guard" in low) and not any(k in low for k in ("\u5168\u5e93", "\u67b6\u6784\u6478\u5e95", "\u76f2\u5ba1", "\u5168\u9762\u5ba1\u67e5", "\u91cd\u6784\u65b9\u6848", "deep research", "deepresearch", "entire architecture"))

def _try_bg_predispatch(opts, mode, intent, normalized, payload, rec_m, rec_t, is_rp, *, plat="agy"):
    bp, bg_m, bg_t = str(opts.get("browser_policy") or "existing-first"), str(rec_m or opts.get("default_everyday_model") or "4 Neon"), str(rec_t or opts.get("default_everyday_thinking") or "XHigh")
    att_blk, skip = (bp in ("existing-only", "existing-first") and not opts.get("existing_attached_bg_dispatch", False)), (lambda sr, pol=False: (None, ("existing_chrome_policy" if (pol and att_blk) else sr), None, None, bg_m, bg_t))
    if not opts.get("autopilot") or not opts.get("background_dispatch", True):
        return skip("autopilot_off" if not opts.get("autopilot") else "bg_dispatch_disabled")
    if mode not in _ACTIVE_MODES:
        return skip(intent.get("bg_skip_reason"), True)
    with contextlib.suppress(Exception):
        import autopilot as ap  # type: ignore
        fbg = os.environ.get("AGY_BRIDGE_FORCE_BG_DISPATCH") == "1"
        loc_ok = _allow_local_4b_predispatch(normalized, opts, tier=str(intent.get("tier") or "everyday"), repo_planning=is_rp) and ap.read_local_llm_health_cached(cfg=opts)[0]
        c_ok = (ap.probe_existing_chrome_ready(timeout_s=0.05, cfg=opts)[0] or fbg) if (bp in ("existing-only", "existing-first") and opts.get("existing_attached_bg_dispatch", False)) else False
        d_ok = (ap.probe_warm_daemon(timeout_s=0.06)[0] or fbg) if bp not in ("existing-only", "existing-first") else False
        if (s_rsn := _check_bg_safety(normalized, normalize_ws_lower(normalized), 1_000_000)[1]) in ("explicit_bridge_orchestration", "possible_inline_secret", "inline_secret"):
            return skip(s_rsn, True)
        pass_m = None if (str(intent.get("tier") or "everyday") == "everyday" and not is_rp and rec_m == str(opts.get("default_everyday_model") or "4 Neon")) else rec_m
        pass_t = None if pass_m is None else rec_t
        plan = ap.evaluate_predispatch_plan(normalized, tier=str(intent.get("tier") or "everyday"), cwd=(cwd_v := _extract_payload_cwd(payload)), cfg=opts, local_llm_healthy=loc_ok, chrome_ready=c_ok, daemon_alive=d_ok, repo_planning=is_rp, execution_writing=bool(intent.get("execution_writing")), model=pass_m, thinking=pass_t)
        if plan.get("dispatch"):
            pm, pt = str(plan.get("model") or bg_m), str(plan.get("thinking") or bg_t)
            ptt = str(("design-canvas" if intent.get("task_type") == "design-canvas" else plan.get("task_type")) or intent.get("task_type") or ("content-draft" if intent.get("execution_writing") else "research"))
            kw = {"prompt": str(plan.get("prompt") or normalized), "title": (normalized.splitlines()[0][:64].strip() or "Everyday Bridge Task"), "task_type": ptt, "model": pm, "thinking": pt, "source": "autopilot_hook", "synthetic": _is_synthetic()}
            if str(plan.get("mode") or "auto") != "auto":
                kw["mode"] = str(plan["mode"])
            if plan.get("files"):
                kw.update(files=list(plan["files"]), **({"project": cwd_v} if cwd_v else {}))
            for k in ("preset", "compact", "pool"):
                if plan.get(k) is not None and (plan.get(k) or k == "compact"):
                    kw[k] = bool(plan[k]) if k == "compact" else str(plan[k]) if k == "pool" else plan[k]
            disp = ap.spawn_background_job(**kw)
            if disp.get("dispatched") and disp.get("job_id"):
                jid_s = str(disp["job_id"])
                sh = _resolve_job_session_hash(plat, payload)
                cwd_real = os.path.realpath(cwd_v) if cwd_v else None
                _with_session_state(plat, payload, lambda st: (st.update(last_bg_job_id=jid_s, last_bg_job_at=time.time(), last_bg_job_surfaced_id=None, last_bg_job_cwd=cwd_real, last_bg_job_session_hash=sh or None), True))
                return (jid_s, None, str(plan.get("pool") or "") or None, str(plan.get("tier") or "") or None, pm, pt)
            return skip(str(disp.get("reason") or "dispatch_skipped"))
        if bp not in ("existing-only", "existing-first") and not d_ok and _env_flag(os.environ, "AGY_BRIDGE_AUTO_WARM") is not False and not _env_flag(os.environ, "AGY_BRIDGE_NO_LAUNCH") and opts.get("auto_warm_daemon"):
            ap.trigger_background_warm_daemon()
        pr = plan.get("reason")
        return skip("local_repo_context" if pr in ("references_local_context", None, "") else str(pr), True)
    return skip(intent.get("bg_skip_reason"))

_TX_TOKEN_CACHE = {}

def _resolve_transcript_path(payload):
    if isinstance(payload, dict):
        if (tp := _s(payload.get("transcript_path") or payload.get("transcriptPath"))) and os.path.isfile(tp):
            return tp
    cid = _s((payload.get("conversationId") or payload.get("conversation_id") or payload.get("session_id")) if isinstance(payload, dict) else "") or _s(os.environ.get("ANTIGRAVITY_CONVERSATION_ID")) or _s(parse_antigravity_source_metadata().get("conversation_id"))
    if not cid or any(bad in cid for bad in ("/", "\\", "..")):
        return None
    hdir = str(_home_dir())
    for sub in ("antigravity-cli", "antigravity"):
        cand = _j(hdir, ".gemini", sub, "brain", cid, ".system_generated", "logs", "transcript.jsonl")
        if os.path.isfile(cand):
            return cand
    return None

def _extract_usage_tokens_from_record(d):
    cands = [d]
    for k in ("usage", "usageMetadata", "usage_metadata"):
        if isinstance(sub := d.get(k), dict):
            cands.append(sub)
    if isinstance(msg := d.get("message"), dict) and isinstance(mu := msg.get("usage"), dict):
        cands.append(mu)
    for rec in cands:
        inp = _to_int(rec.get("input_tokens")) or 0
        cr = _to_int(rec.get("cache_read_tokens")) or _to_int(rec.get("cache_read_input_tokens")) or 0
        if inp + cr > 0:
            return inp + cr
        if (ptc := _to_int(rec.get("promptTokenCount"))) and ptc > 0:
            return ptc
    return 0

def _read_transcript_tail_info(transcript_path):
    if not transcript_path or not os.path.isfile(transcript_path):
        return None, False
    with contextlib.suppress(OSError):
        st = os.stat(transcript_path)
        ck = (int(st.st_ino), int(st.st_size), int(st.st_mtime_ns))
        if (cached := _TX_TOKEN_CACHE.get(transcript_path)) is not None and cached[0] == ck:
            return cached[1]
        if st.st_size <= 0:
            res = (None, False)
        else:
            res = (None, False)
            with open(transcript_path, "rb") as fh:
                fstat = os.fstat(fh.fileno())
                size = int(fstat.st_size)
                ck = (int(fstat.st_ino), size, int(fstat.st_mtime_ns))
                for win in (32768, 131072):
                    if size > win:
                        fh.seek(-win, 2)
                        raw = fh.read(win)
                        parts = raw.split(b"\n", 1)
                        tail_bytes = parts[1] if len(parts) > 1 else b""
                        text = tail_bytes.decode("utf-8", errors="replace")
                    else:
                        fh.seek(0)
                        raw = fh.read()
                        text = raw.decode("utf-8", errors="replace")
                    found = None
                    for ln in reversed(text.splitlines()):
                        s = ln.strip()
                        if not s:
                            continue
                        try:
                            d = json.loads(s)
                        except (ValueError, json.JSONDecodeError):
                            continue
                        if not isinstance(d, dict):
                            continue
                        if any(isinstance(d.get(k), str) and ("compact" in d.get(k).lower() or d.get(k).lower() == "context_reset") for k in ("type", "event", "event_type", "subtype")):
                            found = (0, True)
                            break
                        if (tok := _extract_usage_tokens_from_record(d)) > 0:
                            found = (tok, False)
                            break
                    if found is not None:
                        res = found
                        break
                    if size <= win:
                        break
        if len(_TX_TOKEN_CACHE) >= 64:
            _TX_TOKEN_CACHE.clear()
        _TX_TOKEN_CACHE[transcript_path] = (ck, res)
        return res
    return None, False

def _read_transcript_latest_context_tokens(transcript_path):
    tok, _saw_c = _read_transcript_tail_info(transcript_path)
    return tok

def _resolve_wave10_arm(session_hash, holdout_pct):
    pct = max(0, min(50, int(holdout_pct or 0)))
    if pct <= 0 or not session_hash:
        return "treatment"
    bucket = int(hashlib.sha256(f"w10:{session_hash}".encode("utf-8", errors="ignore")).hexdigest()[:8], 16) % 100
    return "control_holdout" if bucket < pct else "treatment"

def _read_transcript_latest_model(transcript_path):
    if not transcript_path or not os.path.isfile(transcript_path):
        return None
    with contextlib.suppress(OSError):
        with open(transcript_path, "rb") as fh:
            size = int(os.fstat(fh.fileno()).st_size)
            win = 32768
            if size > win:
                fh.seek(-win, 2)
                raw = fh.read(win)
                parts = raw.split(b"\n", 1)
                text = (parts[1] if len(parts) > 1 else b"").decode("utf-8", errors="replace")
            else:
                text = fh.read().decode("utf-8", errors="replace")
            for ln in reversed(text.splitlines()):
                s = ln.strip()
                if not s or '"model"' not in s:
                    continue
                with contextlib.suppress(ValueError, json.JSONDecodeError):
                    d = json.loads(s)
                    if isinstance(d, dict) and isinstance((m := d.get("model")), str) and m.strip():
                        return m.strip()[:96]
    return None

_EDIT_TOOLS = frozenset({"edit_file", "write_file", "Edit", "Write", "mcp_agy-fast_fast_apply_edits", "fast_apply_edits"})
_SYM_SCAN_RE = _LazyRegex(r"^[ \t]*(?:export\s+)?(?:async\s+)?(?:function|class|interface|struct|enum|fn|func|def)\s+([A-Za-z_][A-Za-z0-9_]*)", 0)

def build_symbol_line_range_index(path, *, max_symbols=24):
    """Build a compact symbol-to-line-range table (<15ms) for targeted StartLine/EndLine navigation."""
    if not path or not os.path.isfile(path):
        return ""
    ext = os.path.splitext(path)[1].lower()
    try:
        with open(path, "rb") as fh:
            raw = fh.read(524288)
        if b"\x00" in raw[:4096]:
            return ""
        text = raw.decode("utf-8", errors="replace")
    except OSError:
        return ""
    rows = []
    if ext == ".py":
        import ast as _ast
        with contextlib.suppress(SyntaxError, ValueError):
            tree = _ast.parse(text)
            for node in tree.body:
                if isinstance(node, (_ast.ClassDef, _ast.FunctionDef, _ast.AsyncFunctionDef)):
                    kind = "class" if isinstance(node, _ast.ClassDef) else "def"
                    s_ln = int(getattr(node, "lineno", 0) or 0)
                    e_ln = int(getattr(node, "end_lineno", s_ln) or s_ln)
                    rows.append(f"{kind} {node.name}: L{s_ln}-L{e_ln}")
                    if isinstance(node, _ast.ClassDef) and len(rows) < max_symbols:
                        for sub in node.body:
                            if isinstance(sub, (_ast.FunctionDef, _ast.AsyncFunctionDef)) and not sub.name.startswith("__"):
                                ss = int(getattr(sub, "lineno", 0) or 0)
                                ee = int(getattr(sub, "end_lineno", ss) or ss)
                                rows.append(f"  .{sub.name}: L{ss}-L{ee}")
                                if len(rows) >= max_symbols:
                                    break
                if len(rows) >= max_symbols:
                    break
    if not rows:
        lines = text.splitlines()
        hits = []
        for idx, ln in enumerate(lines, 1):
            if (m := _SYM_SCAN_RE.match(ln)):
                hits.append((idx, m.group(1)))
        for i, (s_ln, nm) in enumerate(hits[:max_symbols]):
            e_ln = (hits[i + 1][0] - 1) if (i + 1 < len(hits)) else len(lines)
            rows.append(f"{nm}: L{s_ln}-L{max(s_ln, e_ln)}")
    return "\n".join(rows[:max_symbols])

def _is_minified_long_line_file(path, *, min_bytes=12288, min_avg_line_chars=400):
    if not path or not os.path.isfile(path):
        return False, 0, 0
    with contextlib.suppress(OSError):
        fsz = int(os.path.getsize(path))
        if fsz < min_bytes:
            return False, fsz, 0
        with open(path, "rb") as fh:
            head = fh.read(16384)
        if b"\x00" in head[:4096]:
            return False, fsz, 0
        txt = head.decode("utf-8", errors="replace")
        lns = txt.splitlines() or [txt]
        avg_len = int(len(txt) / max(1, len(lns)))
        return (avg_len > int(min_avg_line_chars)), fsz, avg_len
    return False, 0, 0

def _update_context_compact_advisory(st, tx_info, *, cap_tokens=200_000, compact_msg=False, suppress_if_mutating=False):
    tokens, saw_compact = tx_info
    if tokens is None and not saw_compact:
        return None, False
    last_tok = int(st.get("last_ctx_tokens") or 0)
    epoch = int(st.get("compact_epoch_id") or 0)
    mod = False
    if saw_compact:
        if last_tok > 0:
            st["compact_epoch_id"] = epoch + 1
            st["last_ctx_tokens"] = 0
            mod = True
        return None, mod
    if last_tok > 0 and tokens < (last_tok * 0.6):
        epoch += 1
        st["compact_epoch_id"] = epoch
        mod = True
    if tokens != last_tok:
        st["last_ctx_tokens"] = tokens
        mod = True
    eff_cap = max(60_000, int(cap_tokens or 200_000))
    if suppress_if_mutating and tokens < max(240_000, eff_cap + 60_000):
        return None, mod
    if tokens >= eff_cap:
        step_size = 100_000 if eff_cap >= 200_000 else max(50_000, eff_cap // 2)
        bucket = max(1, tokens // step_size)
        bkey = f"{epoch}:{eff_cap // 1000}:{bucket}"
        alerted = st.setdefault("alerted_buckets", [])
        if bkey not in alerted:
            alerted.append(bkey)
            if len(alerted) > 32:
                del alerted[:-32]
            mod = True
            k_val = tokens // 1000
            cap_k = eff_cap // 1000
            if compact_msg:
                return f"[agy-guard] Ctx {k_val}K (>={cap_k}K): hand off to <=40K state at next task boundary (not mid-edit) to avoid cache eviction.", mod
            return f"[agy-guard] Context is {k_val}K tokens (>={cap_k}K). Run /compact before pausing >3m or spawning new work to prevent a {k_val}K mid_zero cache wipe.", mod
    return None, mod

def _handle_prompt_submit(plat, payload, mode, opts=None):
    raw = (payload.get("prompt") or payload.get("user_prompt") or payload.get("lastUserInput") or "") if plat == "claude" else (payload.get("lastUserInput") or payload.get("prompt") or "")
    pre_norm = _norm_prompt(raw)
    pre_low = normalize_ws_lower(pre_norm) if pre_norm else ""
    if not pre_norm or WORKER_BRIEF_RE.search(pre_norm) or AUTOMATED_BANNER_RE.search(pre_norm):
        return {}
    opts = opts if opts is not None else _load_guard_config_options()
    bp, sens = str(opts.get("browser_policy") or "existing-first"), str(opts.get("trigger_sensitivity") or DEFAULT_TRIGGER_SENSITIVITY)
    _pe = lambda ev, ep, did, it, **kw: _emit(ev, plat, mode, payload, episode_id=ep, decision_id=did, recommended_model=it.get("recommended_model"), recommended_thinking=it.get("recommended_thinking"), browser_policy=bp, **kw)
    _dec = lambda ep, did, it, **kw: _pe("guard_decision", ep, did, it, unknown_width=False, intent_score=it["score"], matched_signals=it["signals"], trigger_sensitivity=sens, **kw)
    sub_cwd, exp_sub_cwd = _extract_payload_cwd(payload), _has_explicit_payload_cwd(payload)
    obs_cwd, obs_git = _compute_observed_cwds(sub_cwd, explicit_cwd=exp_sub_cwd)
    tx_path = _resolve_transcript_path(payload) if mode in _ACTIVE_MODES else None
    tx_info = _read_transcript_tail_info(tx_path) if tx_path else (None, False)
    if OVERRIDE_RE.search(pre_norm):
        intent = classify_prompt_intent(raw, _opts=opts)
        def _mark_ov(st):
            ch = not (st["override_local_only"] and not st["repo_planning_active"] and not st["heavy_intent_active"])
            if ch:
                st["override_local_only"], st["repo_planning_active"], st["heavy_intent_active"] = True, False, False
            obs_m = _apply_observed_cwds(st, obs_cwd, obs_git, explicit_cwd=exp_sub_cwd)
            ov_ctx, ov_cmod = _update_context_compact_advisory(st, tx_info)
            return (int(st["episode_id"]), ov_ctx), (ch or obs_m or ov_cmod)
        ov_ep, ov_ctx_msg = _with_session_state(plat, payload, _mark_ov)
        _dec(ov_ep, _uuid4_str(), {**intent, "score": 0}, action="none", reason="override_local_only", candidate=True, eligible=False, bg_skip_reason=intent.get("bg_skip_reason"))
        return _hook_msg_response(plat, "UserPromptSubmit", ov_ctx_msg) if (ov_ctx_msg and mode in _ACTIVE_MODES) else {}
    is_sdbg = _is_self_debug(pre_norm, pre_low)
    tx_model = _read_transcript_latest_model(tx_path) if tx_path else None
    sh_w10 = _resolve_job_session_hash(plat, payload)
    w10_arm = _resolve_wave10_arm(sh_w10, opts.get("wave10_holdout_pct", 0))
    w10_active = (w10_arm != "control_holdout")
    ctx_cap = int(opts.get("context_handoff_soft_cap_tokens") or 200_000) if w10_active else 200_000
    use_compact_nudge = bool(opts.get("compact_hook_nudges", False) and w10_active)
    use_msw_guard = bool(opts.get("model_switch_guard", False) and w10_active)
    is_mut_prompt = bool(_M1_WRITE_EXEC_RE.search(pre_norm))
    def _consume_ctx(st):
        _apply_observed_cwds(st, obs_cwd, obs_git, explicit_cwd=exp_sub_cwd)
        st["prompt_turns"] = turns = int(st["prompt_turns"]) + 1
        st["wave10_arm"] = w10_arm
        st["mutation_intent_active"] = is_mut_prompt
        ep_cur = int(st["episode_id"])
        drift = REMINDER_DRIFT_HINT if (turns > 6 and (turns - int(st["last_drift_hint_turn"])) >= 6 and int(st.get("last_drift_hint_episode") or 0) != ep_cur) else None
        if drift:
            st["last_drift_hint_turn"], st["last_drift_hint_episode"] = turns, ep_cur
        c_msg, _ = _update_context_compact_advisory(st, tx_info, cap_tokens=ctx_cap, compact_msg=use_compact_nudge, suppress_if_mutating=(is_mut_prompt and use_compact_nudge))
        arm_assigned = False
        if int(opts.get("wave10_holdout_pct") or 0) > 0 and "w10:arm_logged" not in st["seen_tool_ids"]:
            _seen_add(st, "w10:arm_logged")
            arm_assigned = True
        msw_msg, msw_info = None, None
        if tx_model:
            prev_m = _s(st.get("last_model_id"))
            if prev_m and prev_m != tx_model and int(st.get("last_ctx_tokens") or 0) >= 20_000:
                msw_info = (prev_m, tx_model, int(st.get("last_ctx_tokens") or 0))
                if use_msw_guard:
                    msw_msg = f"[agy-guard] Model/thinking switch ({prev_m} -> {tx_model}) busts ~{msw_info[2] // 1000}K cache; keep fixed mid-session or spawn a subagent."
            st["last_model_id"] = tx_model
        if msw_msg:
            c_msg = "\n".join(p for p in (c_msg, msw_msg) if p)
        return (drift, c_msg, msw_info, arm_assigned, {"cum_read_lines": st["cum_read_lines"], "cum_read_bytes": st["cum_read_bytes"], "large_files_count": len(st["large_files"]), "repo_planning_active": st["repo_planning_active"], "heavy_intent_active": st["heavy_intent_active"], "prompt_turns": turns}, ep_cur), True
    drift_msg, ctx_msg, msw_info, arm_assigned, sctx, ep_id = _with_session_state(plat, payload, _consume_ctx)
    if arm_assigned:
        _emit("session_arm_assigned", plat, mode, payload, episode_id=ep_id, wave10_arm=w10_arm, agy_session_id=_resolve_agy_session_id_guard(payload), holdout_pct=int(opts.get("wave10_holdout_pct") or 0), status="ok")
    if msw_info is not None:
        _emit("mid_session_model_switch", plat, mode, payload, episode_id=ep_id, prev_model=msw_info[0], new_model=msw_info[1], ctx_tokens=msw_info[2], wave10_arm=w10_arm, status="warn")
    intent = classify_prompt_intent(raw, session_ctx=sctx, _opts=opts)
    norm = _s(intent.get("normalized_text")) or pre_norm
    if intent.get("worker_exempt") or WORKER_BRIEF_RE.search(norm) or (is_sdbg and not intent["would_nudge"]):
        return _hook_msg_response(plat, "UserPromptSubmit", ctx_msg) if (ctx_msg and mode in _ACTIVE_MODES) else {}
    def _consume_carry_hints(st):
        if st["override_local_only"] or mode not in _ACTIVE_MODES:
            return None, [], False
        carry = _s(st.pop("carryover_nudge_msg", None)) or None
        changed = carry is not None
        consumed = []
        sa_hint = _find_completed_stop_audit_hint(st, cwd=sub_cwd, consumed_out=consumed)
        sc_hint = _find_completed_sidecar_audit_hint(st, cwd=sub_cwd, consumed_out=consumed)
        lc_hint = _find_completed_log_compress_hint(st, cwd=sub_cwd, consumed_out=consumed)
        bg_hint = _find_completed_bg_job_hint(st, cwd=sub_cwd, consumed_out=consumed)
        if lc_hint and carry and carry.startswith("[agy-guard] Large command failure log (") and "queued for async compression" in carry:
            carry = None
        for hint in (sa_hint, sc_hint, lc_hint, bg_hint):
            if hint:
                carry = "\n".join(p for p in (carry, hint) if p)
                changed = True
        return carry, consumed, changed
    def _emit_consumed_recs(recs, ep_val):
        if not recs:
            return
        agy_sid = _resolve_agy_session_id_guard(payload)
        for rec in recs:
            r_out = dict(rec)
            if not r_out.get("agy_session_id") and agy_sid:
                r_out["agy_session_id"] = agy_sid
            if r_out.get("result_path"):
                r_out["result_path"] = _rel_bridge_result_path(r_out["result_path"])
            _emit("bridge_result_consumed", plat, mode, payload, episode_id=ep_val, **r_out, status="ok")
    send_extras = lambda c: _hook_msg_response(plat, "UserPromptSubmit", "\n".join(p for p in (c, drift_msg, ctx_msg) if p)) if ((c or drift_msg or ctx_msg) and mode in _ACTIVE_MODES) else {}
    if not intent["would_nudge"]:
        ek = _sha256_short(f"{ep_id}:{norm[:512]}", 16)
        od_on = bool(opts.get("output_discipline_guard", False) and w10_active and mode in _ACTIVE_MODES and not sctx.get("repo_planning_active"))
        def _on_below(st):
            is_new = ek not in st["seen_eval_prompt_hashes"]
            if is_new:
                st["seen_eval_prompt_hashes"] = (st["seen_eval_prompt_hashes"] + [ek])[-16:]
            c_msg, c_recs, c_mod = _consume_carry_hints(st)
            od_msg = None
            if od_on and not st["override_local_only"]:
                od_k = f"w11:od:{ep_id}"
                if od_k not in st["seen_tool_ids"]:
                    _seen_add(st, od_k)
                    od_msg = "[agy-guard] Output discipline: keep routine tool-step replies terse; omit pre-tool narration and redundant recaps."
                    c_mod = True
            if od_msg:
                c_msg = "\n".join(p for p in (c_msg, od_msg) if p)
            return (is_new, c_msg, c_recs), (is_new or c_mod)
        is_new_ek, carry_msg, consumed_recs = _with_session_state(plat, payload, _on_below)
        _emit_consumed_recs(consumed_recs, ep_id)
        if is_new_ek:
            _dec(ep_id, _uuid4_str(), intent, action="none", reason="below_threshold", candidate=False, eligible=False, bg_skip_reason=intent.get("bg_skip_reason"))
        return send_extras(carry_msg)
    tkey, did, is_rp, is_hv = _sha256_short(norm[:512], 16), _uuid4_str(), bool(intent.get("repo_planning")), (intent.get("tier") == "heavy")
    def _maybe_nudge(st):
        ep_in = int(st["episode_id"])
        if st["override_local_only"]:
            return ("override", ep_in, None, []), False
        c_msg, c_recs, c_mod = _consume_carry_hints(st)
        if tkey in (nudged := st["nudged_tasks"]):
            if (is_rp and not st["repo_planning_active"]) or (is_hv and not st["heavy_intent_active"]):
                st["repo_planning_active"] = st["repo_planning_active"] or is_rp
                st["heavy_intent_active"] = st["heavy_intent_active"] or is_hv
                c_mod = True
            return ("dedup", ep_in, c_msg, c_recs), c_mod
        st["nudged_tasks"], st["last_decision_id"] = (nudged + [tkey])[-50:], did
        if is_rp:
            st["repo_planning_active"] = True
        if is_hv:
            st["heavy_intent_active"] = True
        return ("nudge", ep_in, c_msg, c_recs), True
    outcome, ep_id, carry_msg, consumed_recs = _with_session_state(plat, payload, _maybe_nudge)
    if outcome != "override":
        _emit_consumed_recs(consumed_recs, ep_id)
    if outcome != "nudge":
        if outcome == "override":
            _dec(ep_id, did, intent, action="none", reason="override_local_only", candidate=True, eligible=False, bg_skip_reason="override_local_only")
            return _hook_msg_response(plat, "UserPromptSubmit", ctx_msg) if (ctx_msg and mode in _ACTIVE_MODES) else {}
        return send_extras(carry_msg)
    nr = nr if (nr := str(intent.get("reason") or "heavy_intent_prompt")) in VALID_DECISION_REASONS else "heavy_intent_prompt"
    rm, rt = intent.get("recommended_model"), intent.get("recommended_thinking")
    bg_jid, bg_sr, bg_pool, bg_tier, bg_m, bg_t = _try_bg_predispatch(opts, mode, intent, norm, payload, rm, rt, is_rp, plat=plat)
    ek_w = {"action": "nudge", "reason": nr, "intent_tier": intent.get("tier", "heavy"), "bg_skip_reason": bg_sr, "background_dispatched": bool(bg_jid), "job_id": bg_jid, "predispatch_pool": bg_pool, "predispatch_tier": bg_tier}
    _dec(ep_id, did, intent, candidate=True, eligible=True, repo_planning=is_rp, execution_writing=bool(intent.get("execution_writing")), **ek_w)
    _pe("prompt_nudge", ep_id, did, intent, decision="nudge", status="ok", **ek_w)
    msg = _build_prompt_nudge_message(tier=str(intent.get("tier") or "heavy"), repo_planning=is_rp, execution_writing=bool(intent.get("execution_writing")), recommended_model=bg_m if bg_jid else rm, recommended_thinking=bg_t if bg_jid else rt, browser_policy=bp, bg_job_id=bg_jid, decision_id=did, is_fanout=bool(_FANOUT_RE.search(norm)), is_stacktrace=("pasted_log_stack" in (intent.get("signals") or [])), bg_pool=bg_pool, task_type=str(intent.get("task_type") or "") or None, opts=opts)
    return _hook_msg_response(plat, "UserPromptSubmit", "\n".join(p for p in (carry_msg, msg, drift_msg, ctx_msg) if p) if mode in _ACTIVE_MODES else msg)

def _parse_args_dict(raw):
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        with contextlib.suppress(Exception):
            if isinstance((p := json.loads(raw.strip())), dict):
                return p
    return {}
_TOOL_ALIASES = {k: tgt for tgt, keys in (("mcp_agy-fast_fast_read_slices", ("fast_read_slices", "agy-fast:fast_read_slices", "agy-fast.fast_read_slices")), ("mcp_agy-fast_fast_batch_search", ("fast_batch_search", "agy-fast:fast_batch_search", "agy-fast.fast_batch_search")), ("mcp_agy-fast_fast_search", ("fast_search", "agy-fast:fast_search", "agy-fast.fast_search")), ("mcp_agy-fast_fast_run_checks", ("fast_run_checks", "agy-fast:fast_run_checks", "agy-fast.fast_run_checks"))) for k in (tgt, *keys)}
def _extract_tool_use_id(payload):
    if isinstance(tc := payload.get("toolCall"), dict) and _s(tc.get("id")):
        return _s(tc["id"])
    return next((_s(payload[k]) for k in ("tool_use_id", "toolUseId", "toolCallId") if isinstance(payload.get(k), str) and _s(payload[k])), None)
def _extract_tool_call(payload):
    tc = payload.get("toolCall")
    name, args = (_s(tc.get("name")), _parse_args_dict(tc.get("args"))) if isinstance(tc, dict) else (_s(payload.get("tool_name")), _parse_args_dict(payload.get("tool_input")))
    if name == "call_mcp_tool" and (inner := _s(args.get("ToolName") or args.get("toolName") or args.get("tool_name"))):
        name, args = inner, _parse_args_dict(args.get("Arguments") if "Arguments" in args else args.get("arguments"))
    return _TOOL_ALIASES.get(name, name), args
def _file_identity(raw_path, cwd):
    exp = os.path.expanduser(raw_path.strip())
    exp = exp if os.path.isabs(exp) else _j(os.path.expanduser(cwd) if cwd else os.getcwd(), exp)
    try:
        np = os.path.realpath(exp)
    except OSError:
        np = os.path.abspath(exp)
    try:
        st = os.stat(np)
        return np, f"{st.st_dev}:{st.st_ino}"
    except OSError:
        return np, ""
_TMP_GIT_CACHE = {}

def _is_tmp_git_path(p):
    cur = p if os.path.isdir(p) else os.path.dirname(p)
    if not cur or cur == "/tmp":
        return False
    if not os.path.isdir(cur):
        for _ in range(16):
            parent = os.path.dirname(cur)
            if not parent or parent == cur or parent in ("/", "/tmp", "/var/tmp", "/dev/shm"):
                break
            cur = parent
            if os.path.isdir(cur):
                break
        if not os.path.isdir(cur):
            return False
    for _ in range(16):
        if not cur or cur in ("/", "/tmp", "/var/tmp", "/dev/shm"):
            break
        with contextlib.suppress(OSError):
            st = os.stat(cur)
            ck = (cur, st.st_mtime_ns)
            if (cached := _TMP_GIT_CACHE.get(ck)) is not None:
                if cached:
                    return True
            else:
                has_git = os.path.exists(os.path.join(cur, ".git"))
                if len(_TMP_GIT_CACHE) >= 256:
                    _TMP_GIT_CACHE.clear()
                _TMP_GIT_CACHE[ck] = has_git
                if has_git:
                    return True
        parent = os.path.dirname(cur)
        if not parent or parent == cur:
            break
        cur = parent
    return False

def _is_whitelisted_path(np, extra=()):
    p = np.replace("\\", "/")
    if p.startswith("/tmp/"):
        if "/pytest-of-" in p or p.startswith("/tmp/tmp"):
            return True
        if not _is_tmp_git_path(p):
            return True
    return any(s and s in p for s in WHITELIST_SEGMENTS + tuple(extra)) or (b := os.path.basename(p)) in WHITELIST_TELEMETRY_FILENAMES or "transcript" in b.lower()

def _count_lines_capped(fp, cap=LARGE_FILE_SCAN_CAP):
    if not fp or not os.path.isfile(fp):
        return 0
    nl, tb, lb = 0, 0, b""
    with contextlib.suppress(OSError), open(fp, "rb") as fh:
        while (ch := fh.read(65536)):
            tb, nl, lb = tb + len(ch), nl + ch.count(b"\n"), ch[-1:]
            if nl > cap:
                return nl
        return 0 if tb == 0 else (nl + (1 if lb != b"\n" else 0))
    return 0

def _pick_path(d): return _s(d.get("path") or d.get("Path") or d.get("file_path") or d.get("AbsolutePath") or d.get("file")) if isinstance(d, dict) else ""
def _parse_span(d): return (_to_int(d.get("start_line") if d.get("start_line") is not None else d.get("StartLine")), _to_int(d.get("end_line") if d.get("end_line") is not None else d.get("EndLine")), _to_int(d.get("limit")))
def _merge_width(iv, ew):
    merged = []
    for s, e in sorted(iv):
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    return max(max([e - s + 1 for s, e in merged] + ew, default=0), sum(e - s + 1 for s, e in merged) + sum(ew))

def _extract_read_requests_detailed(tool_name, args, cwd):
    reqs, issues = [], []
    if tool_name == "mcp_agy-fast_fast_read_slices" and any(k in args for k in ("outlines", "slices", "lineRanges")):
        grouped, outlines = {}, {}
        def _b(rp):
            np, di = _file_identity(rp, cwd)
            return grouped.setdefault(f"devino:{di}" if di else f"path:{np}", {"norm_path": np, "dev_ino": di, "iv": [], "ew": [], "unk": False})
        def _err(b, iss="unknown_width"):
            if b is not None:
                b["unk"] = True
            issues.append(iss)
        _rng = lambda b, s, e: b["iv"].append((si, ei)) if ((si := _to_int(s)) is not None and (ei := _to_int(e)) is not None and 1 <= si <= ei) else _err(b, "parse_error")
        for item in (args.get("outlines") if isinstance(args.get("outlines"), list) else ()):
            if (rp := item.strip() if isinstance(item, str) else _pick_path(item)):
                np, di = _file_identity(rp, cwd)
                outlines[f"devino:{di}" if di else f"path:{np}"] = (np, di)
        for key in ("slices", "lineRanges"):
            if (val := args.get(key)) is None:
                continue
            if not isinstance(val, list):
                issues.append("parse_error")
                continue
            for ent in val:
                if key == "slices":
                    if not (rp := _pick_path(ent)):
                        issues.append("parse_error")
                        continue
                    b = _b(rp)
                    if "ranges" in ent:
                        if not isinstance(rr := ent.get("ranges"), list) or not rr:
                            _err(b, "unknown_width" if (rr is None or rr == []) else "parse_error")
                        else:
                            for rng in rr:
                                _rng(b, *(rng if isinstance(rng, (list, tuple)) and len(rng) == 2 else (None, None)))
                    else:
                        s, e, lim = _parse_span(ent)
                        b["iv"].append((s, e)) if (s is not None and e is not None and 1 <= s <= e) else (b["ew"].append(lim) if (lim is not None and lim >= 1) else _err(b))
                elif not isinstance(ent, str) or not (txt := ent.strip()):
                    issues.append("parse_error")
                elif ":" not in txt:
                    _err(_b(txt))
                else:
                    rp, rspec = (x.strip() for x in txt.rsplit(":", 1))
                    if not rp or not rspec:
                        _err(_b(rp) if rp else None, "unknown_width" if rp else "parse_error")
                    else:
                        b = _b(rp)
                        for tok in rspec.split(","):
                            _rng(b, *(m.groups() if (m := re.match(r"^(\d+)-(\d+)$", tok.strip())) else (None, None)))
        for b in grouped.values():
            reqs.append({"norm_path": b["norm_path"], "dev_ino": b["dev_ino"], "width": _merge_width(b["iv"], b["ew"]) if (not b["unk"] and (b["iv"] or b["ew"])) else None, "is_outline": False})
        for canon, (np, di) in outlines.items():
            if canon not in grouped:
                reqs.append({"norm_path": np, "dev_ino": di, "width": 1, "is_outline": True})
        return reqs, issues
    if not (rp := _pick_path(args)):
        return reqs, issues
    s, e, lim = _parse_span(args)
    width = (lim if (lim is not None and lim >= 1) else None) if tool_name == "Read" else ((e - s + 1) if (s is not None and e is not None and 1 <= s <= e) else (lim if (lim is not None and lim >= 1) else None))
    np, di = _file_identity(rp, cwd)
    return [{"norm_path": np, "dev_ino": di, "width": width, "is_outline": False}], issues

_PYTHON_NOARG_FLAGS = frozenset({"-B", "-E", "-I", "-O", "-OO", "-P", "-S", "-s", "-u", "-v", "-x", "-q"})

def _split_shell_segments(cmd):
    """Split shell command on unquoted separators including single | and & (INV-8)."""
    segs, buf, in_s, in_d, esc, i, n = [], [], False, False, False, 0, len(cmd)
    while i < n:
        ch = cmd[i]
        if esc:
            esc, _ = False, buf.append(ch)
        elif in_s:
            in_s, _ = (ch != "'"), buf.append(ch)
        elif in_d:
            esc, in_d, _ = (ch == "\\"), (ch != '"'), buf.append(ch)
        elif ch == "\\" or ch in ("'", '"'):
            esc, in_s, in_d, _ = (ch == "\\"), (ch == "'"), (ch == '"'), buf.append(ch)
        elif ch == "#" and (not buf or buf[-1].isspace()):
            i = cmd.find("\n", i)
            if i < 0:
                break
            continue
        elif (two := cmd[i:i + 2]) in ("&&", "||", "|&") or ch in (";", "\n", "|") or (ch == "&" and not ((buf and buf[-1] in (">", "<")) or two == "&>")):
            if (seg := "".join(buf).strip()):
                segs.append(seg)
            buf, i = [], i + (2 if two in ("&&", "||", "|&") else 1)
            continue
        else:
            buf.append(ch)
        i += 1
    if (tail := "".join(buf).strip()):
        segs.append(tail)
    return segs

def _classify_bridge_command(cmd):
    import shlex
    found_start = False
    for seg in _split_shell_segments(cmd):
        try:
            tokens = shlex.split(seg, posix=True)
        except ValueError:
            tokens = seg.split()
        while tokens and _ENV_ASSIGN_RE.match(tokens[0]):
            tokens.pop(0)
        if not tokens:
            continue
        exe, rest = os.path.basename(tokens[0]), (tokens[1:] if os.path.basename(tokens[0]) == "agy-bridge" else None)
        if rest is None and _PYTHON_BIN_RE.match(exe):
            idx = 1
            while idx < len(tokens):
                tok = tokens[idx]
                if tok in _PYTHON_NOARG_FLAGS or (tok.startswith(("-W", "-X")) and len(tok) > 2):
                    idx += 1
                elif tok in ("-W", "-X") and idx + 1 < len(tokens):
                    idx += 2
                elif tok.startswith("-"):
                    break
                else:
                    rest = tokens[idx + 1:] if os.path.basename(tok) == "bridge.py" else None
                    break
        if rest is None:
            continue
        si = next((idx for idx, t in enumerate(rest) if not t.startswith("-")), -1)
        sub = rest[si] if si >= 0 else ""
        if sub in ("run", "ask", "fanout", "digest"):
            return "run_collect"
        if sub == "collect" or (sub == "pull-doc" and "--collect" in rest) or (sub == "jobs" and next((t for t in rest[si + 1:] if not t.startswith("-")), "") in ("wait", "collect")):
            return "collect"
        found_start = found_start or sub in ("pack", "relay", "handoff")
    return "start" if found_start else ""

def _gather_texts_dicts(payload):
    texts, dicts = [], []
    def _walk(v):
        if isinstance(v, str) and v:
            texts.append(v)
        elif isinstance(v, list):
            for it in v:
                _walk(it)
        elif isinstance(v, dict):
            for k in ("output", "stdout", "stderr", "text", "message", "content"):
                if k in v:
                    _walk(v[k])
    for k in ("output", "stdout", "stderr"):
        _walk(payload.get(k))
    for rk in ("tool_response", "toolResponse", "result", "response"):
        if isinstance(resp := payload.get(rk), dict):
            dicts.append(resp)
            _walk(resp)
        elif isinstance(resp, str):
            texts.append(resp)
    return texts, dicts

def _post_tool_succeeded(payload, *, via_mcp=False, is_cmd_tool=False):
    err = lambda d: bool(d.get("error") or d.get("is_error") is True or d.get("isError") is True or any((v := _to_int(d.get(k))) is not None and v != 0 for k in ("exitCode", "returncode", "exit_code")))
    texts, rdicts = _gather_texts_dicts(payload)
    if err(payload) or any(err(d) for d in rdicts):
        return False
    done_ok = (lambda _t: False) if is_cmd_tool else (lambda t: "# Result:" in t or "[agy-bridge autopilot job=" in t)
    if (via_mcp or is_cmd_tool) and (is_cmd_tool or not (done_ok("\n".join(texts)) or any(_s(d.get("status")).lower() in ("done", "completed") for d in [payload, *rdicts]))):
        if any(d.get("ok") is False or d.get("timed_out") is True or _s(d.get("status")).lower() in ("error", "failed", "timeout", "timed_out") or (isinstance(d.get("job"), dict) and _s(d["job"].get("status")).lower() in ("error", "failed", "timeout", "timed_out")) for d in [payload, *rdicts]):
            return False
    for txt in texts:
        if ((m := re.search(r"Command exited with code\s+(-?\d+)", txt)) and int(m.group(1)) != 0):
            return False
        if is_cmd_tool and _FAST_CHECKS_FAIL_RE.search(txt):
            return False
        if not done_ok(txt):
            st = txt.lstrip()
            if st.startswith(("Error:", "BridgeError:", "BridgeTimeoutError:", "Tool error (", "Traceback (most recent call last):")) or ((via_mcp or is_cmd_tool) and not re.search(r'"status"\s*:\s*"(?:done|completed)"', st, re.I) and re.search(r'"ok"\s*:\s*false\b|"timed_out"\s*:\s*true\b|"status"\s*:\s*"(?:error|failed|timeout|timed_out)"', st, re.I)):
                return False
    return True

def _reset_episode(st, *, from_cmd=False):
    ep, ldi, wp = int(st["episode_id"]), st["last_decision_id"], st["bridge_status"] == "in_progress"
    seen_keep = [x for x in (st.get("seen_tool_ids") or []) if not str(x).startswith("digest_served:")]
    st.update(large_files=[], large_file_ids=[], cum_read_lines=0, cum_read_bytes=0, file_read_lines={}, file_slice_counts={}, budget_soft_nudged=False, carryover_nudge_msg=None, soft_warned_episode=0, repo_planning_active=False, heavy_intent_active=False, bridge_status="idle", bridge_started_at=None, bridge_in_flight_bg=False, seen_eval_prompt_hashes=[], seen_tool_ids=seen_keep, episode_id=ep + 1, last_collected_at=time.time(), last_decision_id=None)
    if from_cmd or wp:
        st["pending_collect_audit"] = True
    return ep, ldi if isinstance(ldi, str) else None

def _collect_archive_consumed(st, reqs, arch_out):
    added = False
    for r in reqs:
        if r["is_outline"] or not _is_archive_result_path(r["norm_path"]):
            continue
        rp_rel = _rel_bridge_result_path(r["norm_path"])
        base = os.path.basename(rp_rel)
        tid_stem = base[:-len(".result.md")] if base.endswith(".result.md") else os.path.splitext(base)[0]
        mark = f"arch_cons:{tid_stem}"
        if tid_stem and mark not in st["seen_tool_ids"]:
            _seen_add(st, mark)
            added = True
            if arch_out is not None:
                disk_p = _resolve_existing_result_path(r["norm_path"]) or _resolve_existing_result_path(rp_rel)
                art_sha = _file_sha256_bounded(disk_p)
                arch_out.append({"source_kind": "archive_read", "task_id": tid_stem, "result_path": rp_rel, "artifact_content_sha256": art_sha, "episode_id": int(st["episode_id"])})
    return added

def _emit_archive_consumed(plat, mode, payload, arch_recs):
    if not arch_recs:
        return
    agy_sid = _resolve_agy_session_id_guard(payload)
    for rec in arch_recs:
        _emit("bridge_result_consumed", plat, mode, payload, episode_id=rec["episode_id"], source_kind="archive_read", task_id=rec["task_id"], result_path=rec["result_path"], artifact_content_sha256=rec.get("artifact_content_sha256", ""), agy_session_id=agy_sid, status="ok")

def _maybe_reset_archive(st, reqs, arch_out=None):
    if any(not r["is_outline"] and _is_archive_result_path(r["norm_path"]) for r in reqs) and (st["bridge_status"] == "in_progress" or st["large_files"] or st["large_file_ids"] or st["cum_read_lines"] > 0):
        if arch_out is not None:
            _collect_archive_consumed(st, reqs, arch_out)
        _reset_episode(st, from_cmd=False)
        return True
    return False

def _extract_repo_rel_paths(texts, *, allow_abs=False):
    out, seen = [], set()
    for txt in texts:
        s_txt = str(txt or "")
        matches = [(m.start(), m.group(0).strip()) for m in _REL_FILE_RE.finditer(s_txt)]
        if allow_abs:
            matches.extend((m.start(), m.group(0).strip()) for m in _ABS_FILE_RE.finditer(s_txt))
            matches.sort(key=lambda it: it[0])
        for _, c in matches:
            if allow_abs or (not c.startswith(("/", "~", "..")) and "://" not in c):
                if (c := c[2:] if c.startswith("./") else c) and c not in seen:
                    seen.add(c)
                    out.append(c)
    return out

def _resolve_git_worktree_common_dir(path):
    if not (wt := _find_git_root_dir(path)):
        return None, None
    git_p = os.path.join(wt, ".git")
    if os.path.isdir(git_p):
        return wt, os.path.realpath(git_p)
    if os.path.isfile(git_p):
        with contextlib.suppress(OSError, ValueError):
            with open(git_p, "r", encoding="utf-8", errors="replace") as fh:
                raw = fh.read(1024).strip()
            if raw.lower().startswith("gitdir:"):
                gd = raw.split(":", 1)[1].strip()
                if gd:
                    gd_real = os.path.realpath(gd if os.path.isabs(gd) else os.path.join(wt, gd))
                    cd_p = os.path.join(gd_real, "commondir")
                    if os.path.isfile(cd_p):
                        with open(cd_p, "r", encoding="utf-8", errors="replace") as cdf:
                            cd_raw = cdf.read(512).strip()
                        if cd_raw:
                            return wt, os.path.realpath(cd_raw if os.path.isabs(cd_raw) else os.path.join(gd_real, cd_raw))
                    return wt, gd_real
    return wt, (resolve_git_common_dir(wt) or os.path.realpath(git_p))

def _probe_browser_slots_fast(cfg, b_root=None):
    k = resolve_max_parallel_tabs(cfg=cfg, env=os.environ)
    return probe_slot_locks_fast(bridge_root=b_root, max_parallel=k, max_heavy=resolve_max_heavy_tabs(max_slots=k, cfg=cfg, env=os.environ))

def _compute_m2_bg_web_tabs(cfg, b_root=None):
    base_cap = max(0, min(4, int(cfg["m2_max_bg_web_tabs"]))) if cfg.get("m2_max_bg_web_tabs") is not None else 2
    if base_cap == 0:
        return 0
    slots = _probe_browser_slots_fast(cfg, b_root=b_root)
    free_slots = int(slots.get("free_slots") or 0)
    if (not slots.get("legacy_lock_held")) and int(slots.get("heavy_busy_slots") or 0) == 0 and free_slots >= 4 and int(slots.get("max_slots") or 0) >= 4:
        return min(3, free_slots - 1)
    return min(base_cap, max(0, free_slots - 1))

def _m2_inflight_paths():
    croot = _cache_root()
    return _j(croot, "m2_inflight.json"), _j(croot, ".m2_inflight.lock")

def _claim_m2_inflight(items, ttl_s=120.0, limit=None):
    if not items or (limit is not None and int(limit) <= 0):
        return []
    _ensure_secure_dir(_cache_root())
    jpath, lpath = _m2_inflight_paths()
    now = time.time()
    cap = None if limit is None else int(limit)
    def _do():
        data = {}
        if os.path.isfile(jpath):
            with contextlib.suppress(Exception), open(jpath, "r", encoding="utf-8") as fh:
                if isinstance(raw := json.load(fh), dict):
                    data = raw
        pruned = {
            str(k): float(v)
            for k, v in data.items()
            if isinstance(k, str) and isinstance(v, (int, float)) and not isinstance(v, bool) and 0.0 <= (now - float(v)) <= ttl_s
        }
        claimed, dirty = [], len(pruned) != len(data)
        for key, item in items:
            if cap is not None and len(claimed) >= cap:
                break
            if key not in pruned:
                pruned[key] = now
                claimed.append((key, item))
                dirty = True
        if dirty:
            _atomic_write_json(jpath, pruned, mode=0o600, indent=None, fsync=False)
        return claimed
    return _locked(lpath, _do)

def _release_m2_inflight(keys):
    if not keys:
        return
    jpath, lpath = _m2_inflight_paths()
    if not os.path.isfile(jpath):
        return
    def _do():
        with contextlib.suppress(Exception), open(jpath, "r", encoding="utf-8") as fh:
            if isinstance(raw := json.load(fh), dict):
                changed = False
                for k in keys:
                    if k in raw:
                        raw.pop(k, None)
                        changed = True
                if changed:
                    _atomic_write_json(jpath, raw, mode=0o600, indent=None, fsync=False)
    _locked(lpath, _do)

def _lookup_swarm_digests(payload, rel_files):
    meta = parse_antigravity_source_metadata()
    if not (rcid := meta.get("root_conversation_id") or meta.get("conversation_id") or (_s(payload.get("conversationId")) if isinstance(payload, dict) else "")):
        return []
    sdir, data = _j(str(_util_bridge_root()), "00_STATE", "swarm_digests"), None
    for cand in (f"{_sha256_short(rcid, 16)}.json", f"{_sha256_short(rcid, 12)}.json", f"{rcid}.json"):
        if os.path.isfile(fp := _j(sdir, cand)):
            with contextlib.suppress(Exception), open(fp, "rb") as fh:
                data = json.loads(fh.read(262144).decode("utf-8", errors="replace"))
            break
    if not isinstance(data, dict):
        return []
    refs = []
    if isinstance(fmap := data.get("files") if isinstance(data.get("files"), dict) else data, dict):
        for k in (list(rel_files) if rel_files else list(fmap.keys())):
            v = fmap.get(k) or (fmap.get(os.path.basename(k)) if isinstance(k, str) else None)
            if (dp := _safe_digest_rel_path(v.get("digest_rel_path") if isinstance(v, dict) else v)) and dp not in refs:
                refs.append(dp)
    if not refs and isinstance(data.get("digests"), list):
        for ent in data["digests"]:
            if isinstance(ent, dict) and (dp := _safe_digest_rel_path(ent.get("digest_rel_path"))) and (not rel_files or any(f in (ent.get("rel_paths") or ()) for f in rel_files)) and dp not in refs:
                refs.append(dp)
    return refs[:3]

def _compute_digest_key_local(rel_path, file_sha256):
    return hashlib.sha256(json.dumps({"schema_ver": "v1", "files": [[str(rel_path).strip(), str(file_sha256).strip().lower()]]}, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("utf-8")).hexdigest()

def _safe_digest_rel_path(v):
    if isinstance(v, str) and (s := v.strip().replace("\\", "/")) and len(s) <= 200 and not any(c in s for c in ("\n", "\r", "\x00")) and "://" not in s and not s.startswith(("/", "~", "..", "./..")) and "/.." not in s and not any(p in s for p in ("/home/", "/Users/", "/tmp/")):
        return s
    return None

def _extract_digest_summary_text(fp, max_chars=2400):
    if not os.path.isfile(fp):
        return ""
    with contextlib.suppress(OSError), open(fp, "rb") as fh:
        txt = fh.read(16384).decode("utf-8", errors="replace")
    lines = [ln.strip() for ln in txt.splitlines() if ln.strip() and not ln.strip().startswith("# Result:")]
    summary = " ".join(lines)[:max_chars].strip()
    return _sanitize_text(summary) if summary else ""

def _read_digest_meta(b_real, dp_rel):
    if not dp_rel.endswith(".md"):
        return None
    mp = os.path.realpath(os.path.join(b_real, dp_rel[:-3] + ".meta.json"))
    if mp.startswith(b_real + os.sep) and os.path.isfile(mp):
        with contextlib.suppress(Exception), open(mp, "rb") as fh:
            return md if isinstance(md := json.loads(fh.read(65536).decode("utf-8", errors="replace")), dict) else None
    return None

def _entry_sha_matches(b_root_real, dp_rel, rec_sha, rel_path, cand_key, want_sha):
    if (rsha := _s(rec_sha).lower()):
        return rsha == want_sha
    if isinstance(md := _read_digest_meta(b_root_real, dp_rel), dict) and isinstance(fhs := md.get("file_hashes"), dict):
        return bool((msha := _s(fhs.get(rel_path) or fhs.get(cand_key) or fhs.get(os.path.basename(rel_path))).lower()) and msha == want_sha)
    return False

def _lookup_by_sha_digest_ptr(b_real, want_sha):
    if len(want_sha) < 16 or not re.fullmatch(r"[0-9a-f]{16,128}", want_sha):
        return None, ""
    ptr_p = os.path.join(b_real, "04_SNAPSHOTS", "digests", "by_sha", f"{want_sha[:16]}.json")
    if not os.path.isfile(ptr_p):
        return None, ""
    ptr = None
    with contextlib.suppress(Exception), open(ptr_p, "rb") as fh:
        ptr = json.loads(fh.read(16384).decode("utf-8", errors="replace"))
    if not isinstance(ptr, dict) or _s(ptr.get("file_sha256")).lower() != want_sha:
        return None, ""
    if not (dp_rel := _safe_digest_rel_path(ptr.get("digest_rel_path"))):
        return None, ""
    fp = os.path.realpath(os.path.join(b_real, dp_rel))
    if not fp.startswith(b_real + os.sep) or not os.path.isfile(fp):
        return None, ""
    return dp_rel, _s(ptr.get("key"))

def _read_cached_digest_summary(b_root, rel_path, file_sha256, root_cid=None):
    if not (want_sha := _s(file_sha256).lower()):
        return None, ""
    b_real, base_rel = os.path.realpath(str(b_root)), os.path.basename(rel_path)
    for cand_rel in (rel_path, base_rel):
        if cand_rel and is_digest_cached_on_disk(b_real, k := _compute_digest_key_local(cand_rel, want_sha)):
            if (summary := _extract_digest_summary_text(os.path.join(b_real, dp_rel := f"04_SNAPSHOTS/digests/{k[:16]}.md"))):
                return dp_rel, summary
    dp_sha, _ = _lookup_by_sha_digest_ptr(b_real, want_sha)
    if dp_sha and (summary := _extract_digest_summary_text(os.path.join(b_real, dp_sha))):
        return dp_sha, summary
    if not os.path.isdir(sdir := os.path.join(b_real, "00_STATE", "swarm_digests")):
        return None, ""
    idx_paths, seen_idx, other_idx = [], set(), []
    for nm in ((f"{_sha256_short(root_cid, 16)}.json", f"{_sha256_short(root_cid, 12)}.json", f"{root_cid}.json") if root_cid else ()):
        if os.path.isfile(ip := os.path.join(sdir, nm)):
            seen_idx.add(ip)
            idx_paths.append(ip)
    with contextlib.suppress(OSError), os.scandir(sdir) as it:
        for e in it:
            if e.name.endswith(".json") and not e.name.startswith(".") and e.path not in seen_idx:
                with contextlib.suppress(OSError):
                    other_idx.append((e.stat().st_mtime, e.path))
    for ip in idx_paths + [p for _, p in sorted(other_idx, reverse=True)[:16]]:
        with contextlib.suppress(Exception), open(ip, "rb") as fh:
            data = json.loads(fh.read(262144).decode("utf-8", errors="replace"))
        if not isinstance(data, dict):
            continue
        cands = []
        if isinstance(fmap := data.get("files") if isinstance(data.get("files"), dict) else data, dict):
            cands.extend((ent.get("digest_rel_path"), ck, ent.get("file_sha256") or ent.get("sha256")) for ck in (rel_path, base_rel) if ck and isinstance(ent := fmap.get(ck), dict))
        for ent in (data.get("digests") if isinstance(data.get("digests"), list) else ()):
            if isinstance(ent, dict) and (ck := next((c for c in (rel_path, base_rel) if c and c in (ent.get("rel_paths") or ())), None)):
                fhs = ent.get("file_hashes") if isinstance(ent.get("file_hashes"), dict) else {}
                cands.append((ent.get("digest_rel_path"), ck, ent.get("file_sha256") or ent.get("sha256") or fhs.get(ck) or fhs.get(rel_path) or fhs.get(base_rel)))
        for raw_dp, ck, rsha in cands:
            if (dp := _safe_digest_rel_path(raw_dp)) and (fp := os.path.realpath(os.path.join(b_real, dp))).startswith(b_real + os.sep) and _entry_sha_matches(b_real, dp, rsha, rel_path, ck, want_sha):
                if (summary := _extract_digest_summary_text(fp)):
                    return dp, summary
    return None, ""

def _resolve_hot_mcp_sock():
    rt = os.environ.get("AGY_BRIDGE_RUNTIME_DIR") or os.path.join(os.environ.get("XDG_RUNTIME_DIR") or "/tmp", f"agy-bridge-{os.getuid() if hasattr(os, 'getuid') else 0}")
    ep_path = os.environ.get("AGY_MCP_ACTIVE_EPOCH_FILE") or os.path.join(rt, "active_epoch.json")
    if not os.path.isfile(ep_path):
        return ""
    sock_path = ""
    with contextlib.suppress(Exception), open(ep_path, "r", encoding="utf-8") as fh:
        if isinstance(ep := json.load(fh), dict):
            sock_path = _s(ep.get("sock_path"))
    return sock_path if (sock_path and os.path.exists(sock_path)) else ""

def _build_uds_ctx(cwd, payload):
    env_ctx = {k: os.environ[k] for k in ("ANTIGRAVITY_SOURCE_METADATA", "ANTIGRAVITY_CONVERSATION_ID", "HOME", "AGY_BRIDGE_ROOT", "AGY_GEMINI_BRIDGE_ROOT", "AGY_BRIDGE_JOBS_DIR", "AGY_BRIDGE_CACHE_DIR") if k in os.environ}
    if "ANTIGRAVITY_SOURCE_METADATA" not in env_ctx and isinstance(payload, dict):
        cid = _s(payload.get("conversationId") or payload.get("conversation_id") or payload.get("session_id"))
        rcid = _s(payload.get("rootConversationId") or payload.get("root_conversation_id"))
        if cid or rcid:
            env_ctx["ANTIGRAVITY_SOURCE_METADATA"] = json.dumps({k: v for k, v in (("conversationId", cid), ("rootConversationId", rcid)) if v})
    caller_pid = None
    with contextlib.suppress(Exception):
        anc = _resolve_agy_ancestor_identity()
        if isinstance(anc, (tuple, list)) and anc and isinstance(anc[0], int) and not isinstance(anc[0], bool) and anc[0] > 0:
            caller_pid = anc[0]
    return {"cwd": cwd, "env": env_ctx, "caller_agy_pid": caller_pid if caller_pid is not None else os.getppid()}

def _is_web_circuit_breaker_open(bridge_root=None):
    broot = os.path.expanduser(str(bridge_root)) if bridge_root else str(_util_bridge_root())
    bp = _j(broot, "00_STATE", "web_circuit_breaker.json")
    if not os.path.isfile(bp):
        return False
    try:
        with open(bp, "r", encoding="utf-8", errors="replace") as fh:
            raw = json.loads(fh.read(65536))
    except (OSError, ValueError, TypeError):
        return False
    if not isinstance(raw, dict) or raw.get("open") is not True:
        return False
    exp = raw.get("expires_at_ts") if raw.get("expires_at_ts") is not None else raw.get("until_ts")
    if exp is None or isinstance(exp, bool):
        return False
    try:
        exp_f = float(exp)
    except (TypeError, ValueError):
        return False
    return math.isfinite(exp_f) and exp_f > time.time()

def _fire_and_forget_uds_frames(frames, sock_path="", timeout=0.015, sent_indices_out=None):
    sp = sock_path or _resolve_hot_mcp_sock()
    if not sp or not frames:
        return 0
    import socket
    sent = 0
    for idx, frame in enumerate(frames):
        with contextlib.suppress(OSError, ValueError), socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(sp)
            uds_write_frame(s, frame)
            sent += 1
            if sent_indices_out is not None:
                sent_indices_out.append(idx)
    return sent

def _fire_and_forget_uds_digest(cwd, missed, payload, max_tabs=2, *, cfg=None, dedup=True, source="m2_hook", force_web=False, mode=None, dispatched_out=None):
    cap = 2 if max_tabs is None else int(max_tabs)
    if cap <= 0 or not missed or not (sp := _resolve_hot_mcp_sock()):
        return False
    eff_cfg = cfg if cfg is not None else _load_guard_config_options()
    local_ok = (not force_web) and bool(_read_local_llm_health_cached_fast(eff_cfg))
    norm_items = []
    for entry in missed:
        rel = str(entry[0])
        sha = str(entry[1])
        item_proj = str(entry[3]) if len(entry) >= 4 and entry[3] else cwd
        if len(entry) >= 3 and entry[2] is not None:
            fsz = int(entry[2])
        else:
            fsz = 0
            with contextlib.suppress(OSError):
                fsz = int(os.path.getsize(os.path.join(item_proj, rel)))
        norm_items.append((f"{rel}|{sha}", (rel, sha, fsz, item_proj, bool(len(entry) >= 5 and entry[4]))))
    claimed_pairs = _claim_m2_inflight(norm_items, limit=cap) if dedup else norm_items[:cap]
    if not claimed_pairs:
        return False
    frames = []
    ctx_cache = {}
    for idx, (_key, (rel, sha, fsz, item_proj, is_refresh)) in enumerate(claimed_pairs, 1):
        if item_proj not in ctx_cache:
            ctx_cache[item_proj] = _build_uds_ctx(item_proj, payload)
        ctx = ctx_cache[item_proj]
        est_tokens = max(1, fsz // 4)
        params = {
            "files": [rel],
            "file_hashes": {rel: sha},
            "per_file": True,
            "project": item_proj,
            "background": True,
            "source": str(source or "m2_hook"),
            "m2_max_bg_web_tabs": cap,
            **({"refresh": True} if is_refresh else {}),
        }
        if mode:
            params["mode"] = str(mode)
        if (not force_web) and est_tokens <= 1800 and local_ok:
            params["prefer_local_llm"] = True
        else:
            params["prefer_local_llm"] = False
            params["model"] = "4 Hydrogen"
            params["thinking"] = "High"
            if force_web and not mode:
                params["mode"] = "auto"
        frames.append({"shim_proto": 1, "control": "bridge_digest", "id": idx, "params": params, "context": ctx, "ctx": ctx})
    sent_indices = []
    sent = _fire_and_forget_uds_frames(frames, sock_path=sp, sent_indices_out=sent_indices)
    if sent <= 0:
        if dedup:
            _release_m2_inflight([k for k, _ in claimed_pairs])
        return False
    sent_set = set(sent_indices) if sent_indices else set(range(min(sent, len(claimed_pairs))))
    if dedup and len(sent_set) < len(claimed_pairs):
        _release_m2_inflight([k for idx, (k, _item) in enumerate(claimed_pairs) if idx not in sent_set])
    if dispatched_out is not None:
        dispatched_out.extend(rel for idx, (_k, (rel, *_rest)) in enumerate(claimed_pairs) if idx in sent_set)
    return True

def _run_git_bounded(cwd, args, timeout=0.4):
    import subprocess
    eff_args = list(args)
    if eff_args and eff_args[0] in ("diff", "show") and "--no-ext-diff" not in eff_args:
        eff_args.insert(1, "--no-ext-diff")
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        return subprocess.run(["git", "-c", "protocol.ext.allow=never", "-c", "core.fsmonitor=false", "-c", "core.quotePath=false", "-C", cwd, *eff_args], capture_output=True, text=True, timeout=timeout, check=False)
    return None

def _find_git_root_dir(path, cwd=None):
    p = _s(path)
    if not p:
        return None
    exp = os.path.expanduser(p)
    if not os.path.isabs(exp):
        if not cwd:
            return None
        exp = os.path.join(os.path.expanduser(cwd), exp)
    try:
        cur = os.path.realpath(exp)
    except OSError:
        cur = os.path.abspath(exp)
    if not os.path.isdir(cur):
        for _ in range(16):
            parent = os.path.dirname(cur)
            if not parent or parent == cur:
                break
            cur = parent
            if os.path.isdir(cur):
                break
        if not os.path.isdir(cur):
            return None
    for _ in range(16):
        if os.path.exists(os.path.join(cur, ".git")):
            return cur
        parent = os.path.dirname(cur)
        if not parent or parent == cur or parent in ("/", "/tmp", "/var/tmp", "/dev/shm"):
            break
        cur = parent
    return None

def _has_git_root(cwd):
    return bool(cwd and os.path.isdir(cwd) and _find_git_root_dir(cwd))

def _extract_tool_paths_and_cds(args):
    if not isinstance(args, dict) or not args:
        return (), ()
    cd_dirs, paths = [], []
    for k in ("cwd", "Cwd"):
        if (v := _s(args.get(k))):
            cd_dirs.append(v)
    if (cmd := _s(args.get("CommandLine") or args.get("command"))):
        for rx in (_CD_DIR_RE, _GIT_C_RE):
            for m in rx.finditer(cmd):
                if (d := (m.group(1) or m.group(2) or m.group(3) or "").strip()):
                    cd_dirs.append(d)
    for k in ("project", "root", "path", "Path", "file_path", "AbsolutePath", "file", "TargetFile", "SearchPath", "SearchDirectory", "DirectoryPath", "search_path", "directory"):
        if (v := _s(args.get(k))):
            paths.append(v)
    if isinstance(fl := args.get("files"), str) and fl.strip():
        paths.extend(x.strip() for x in fl.split(",") if x.strip())
    elif isinstance(fl, list):
        paths.extend(_s(x) for x in fl if _s(x))
    if isinstance(pl := args.get("paths"), list):
        paths.extend(_s(x) for x in pl if _s(x))
    for k in ("outlines", "slices", "lineRanges"):
        if isinstance(lst := args.get(k), list):
            for ent in lst:
                if k == "lineRanges" and isinstance(ent, str) and ":" in ent:
                    if (rp := ent.rsplit(":", 1)[0].strip()):
                        paths.append(rp)
                elif isinstance(ent, str) and ent.strip():
                    paths.append(ent.strip())
                elif (rp := _pick_path(ent)):
                    paths.append(rp)
    return tuple(paths), tuple(cd_dirs)

def _collect_observed_roots(base_cwd, *, explicit_cwd=False, cd_dirs=(), candidate_paths=()):
    obs_cwd, obs_git = None, None
    cwds, gits = [], []
    if base_cwd and os.path.isdir(base_cwd):
        try:
            bc = os.path.realpath(base_cwd)
        except OSError:
            bc = os.path.abspath(base_cwd)
        if explicit_cwd or bc != "/":
            obs_cwd = bc
            cwds.append(bc)
        if (gr := _find_git_root_dir(bc)):
            obs_git = gr
            gits.append(gr)
    for d in cd_dirs:
        if d.startswith(("http://", "https://", "-")):
            continue
        exp = os.path.expanduser(d)
        if not os.path.isabs(exp):
            if not base_cwd:
                continue
            exp = os.path.join(os.path.expanduser(base_cwd), exp)
        if os.path.isdir(exp):
            try:
                dr = os.path.realpath(exp)
            except OSError:
                dr = os.path.abspath(exp)
            if obs_cwd is None:
                obs_cwd = dr
            if dr != "/" and dr not in cwds:
                cwds.append(dr)
            if (gr := _find_git_root_dir(dr)):
                obs_git = gr
                if gr not in gits:
                    gits.append(gr)
    for p in candidate_paths:
        if p.startswith(("http://", "https://", "-")):
            continue
        if (gr := _find_git_root_dir(p, cwd=base_cwd)):
            obs_git = gr
            if gr not in gits:
                gits.append(gr)
    return obs_cwd, obs_git, tuple(cwds), tuple(gits)

def _compute_observed_cwds(base_cwd, *, explicit_cwd=False, cd_dirs=(), candidate_paths=()):
    obs_cwd, obs_git, _, _ = _collect_observed_roots(base_cwd, explicit_cwd=explicit_cwd, cd_dirs=cd_dirs, candidate_paths=candidate_paths)
    return obs_cwd, obs_git

def _append_observed_list(st, key, vals, cap=16):
    cur = [x for x in (st.get(key) or []) if isinstance(x, str) and x]
    changed = False
    for v in vals:
        if isinstance(v, str) and (sv := v.strip()) and sv != "/":
            if sv in cur:
                if cur[-1] != sv:
                    cur.remove(sv)
                    cur.append(sv)
                    changed = True
            else:
                cur.append(sv)
                changed = True
    if len(cur) > cap:
        cur = cur[-cap:]
        changed = True
    if changed:
        st[key] = cur
    return changed

def _apply_observed_cwds(st, obs_cwd, obs_git, *, explicit_cwd=False, extra_cwds=(), extra_gits=()):
    mod = False
    if obs_cwd and (explicit_cwd or not st.get("last_cwd")):
        if st.get("last_cwd") != obs_cwd:
            st["last_cwd"], mod = obs_cwd, True
    if obs_git and st.get("last_git_cwd") != obs_git:
        st["last_git_cwd"], mod = obs_git, True
    c_vals = ([obs_cwd] if obs_cwd else []) + list(extra_cwds or ())
    g_vals = ([obs_git] if obs_git else []) + list(extra_gits or ())
    if c_vals and _append_observed_list(st, "observed_cwds", c_vals):
        mod = True
    if g_vals and _append_observed_list(st, "observed_git_roots", g_vals):
        mod = True
    return mod

def _predigest_dirty_hot_files(plat, cwd, cfg, payload, mode, *, deadline=None):
    if not (cfg.get("p1_hot_file_predigest", True) and cfg.get("m2_predigest_inline", True)) or not cwd or not os.path.isdir(cwd):
        return False
    if isinstance(payload, dict) and _s(payload.get("conversationId")) == "guard-install-warmup":
        return False
    if not _has_git_root(cwd) or not _resolve_hot_mcp_sock():
        return False
    now = time.time()
    in_cooldown = _with_session_state(plat, payload, lambda st: (bool(st.get("override_local_only")) or ((last := st.get("last_hot_predigest_at")) is not None and 0.0 <= (now - float(last)) < 300.0), False))
    if in_cooldown:
        return False
    rem = (deadline - time.monotonic()) if deadline is not None else 0.4
    if rem <= 0.02:
        return False
    res = _run_git_bounded(cwd, ["status", "--porcelain"], timeout=min(0.4, rem))
    if res is None or res.returncode != 0 or not res.stdout.strip():
        return False
    cwd_real = os.path.realpath(cwd)
    cands = []
    for ln in res.stdout.splitlines():
        if len(ln) < 4 or ln[2] != " " or (xy := ln[:2]) == "!!" or "D" in xy:
            continue
        raw_p = ln[3:]
        if ("R" in xy or "C" in xy) and " -> " in raw_p:
            raw_p = raw_p.split(" -> ", 1)[1]
        rel = raw_p.strip().strip('"').replace("\\", "/")
        if not rel or rel.endswith("/") or any(seg in f"/{rel}" for seg in _HOT_SKIP_SEGS) or _HOT_SECRET_RE.search(rel):
            continue
        if os.path.splitext(rel)[1].lower() not in _HOT_DIGEST_EXTS:
            continue
        full_p = os.path.realpath(os.path.join(cwd_real, rel))
        if not full_p.startswith(cwd_real + os.sep) or not os.path.isfile(full_p):
            continue
        if _count_lines_capped(full_p, cap=LARGE_FILE_SCAN_CAP) <= 150:
            continue
        with contextlib.suppress(OSError):
            cands.append((int(os.path.getsize(full_p)), rel, full_p))
    if not cands:
        return False
    b_root = _util_bridge_root()
    missed = []
    for fsz, rel, full_p in sorted(cands, reverse=True):
        if deadline is not None and time.monotonic() >= deadline:
            break
        with contextlib.suppress(OSError):
            with open(full_p, "rb") as fh:
                fsha = hashlib.sha256(fh.read()).hexdigest()
            if not _read_cached_digest_summary(b_root, rel, fsha)[1]:
                missed.append((rel, fsha, fsz))
                if len(missed) >= 3:
                    break
    if not missed or not _fire_and_forget_uds_digest(cwd, missed, payload, max_tabs=3, cfg=cfg, dedup=False):
        return False
    ep = _with_session_state(plat, payload, lambda st: (st.__setitem__("last_hot_predigest_at", time.time()) or int(st["episode_id"]), True))
    _emit("hot_file_predigest_dispatched", plat, mode, payload, episode_id=ep, files=[r for r, *_ in missed], count=len(missed), status="ok")
    return True

def _wake_sidecar_worktree(cwd):
    if not cwd or not os.path.isdir(cwd) or not (git_root := _find_git_root_dir(cwd)):
        return False
    sdir = _j(str(_util_bridge_root()), "00_STATE", "swarm_sidecar")
    _ensure_secure_dir(sdir)
    _atomic_write_json(_j(sdir, "wake.json"), {"ts": time.time(), "worktree": os.path.realpath(git_root), "reason": "stop_hook"}, mode=0o600, indent=None, fsync=False)
    return True

def _resolve_agy_session_id_guard(payload=None):
    if (env_sid := _s(os.environ.get("AGY_BRIDGE_AGY_SESSION_ID"))):
        return env_sid
    if isinstance(payload, dict):
        if (cid := _s(payload.get("conversationId") or payload.get("conversation_id") or payload.get("session_id") or payload.get("rootConversationId") or payload.get("root_conversation_id"))):
            return cid
    meta = parse_antigravity_source_metadata()
    return _s(meta.get("conversation_id") or meta.get("root_conversation_id"))

def _rel_bridge_result_path(p_str):
    s = _s(p_str).replace("\\", "/")
    if not s:
        return ""
    for seg in ("02_OUTBOX/", "03_ARCHIVE/", "04_SNAPSHOTS/"):
        if (idx := s.find(seg)) >= 0:
            return s[idx:]
    b_real = os.path.realpath(str(_util_bridge_root())).replace("\\", "/").rstrip("/") + "/"
    if s.startswith(b_real):
        return s[len(b_real):]
    return os.path.basename(s) if s.startswith(("/", "~")) else s

def _resolve_job_session_hash(plat, payload):
    cid = ""
    if "ANTIGRAVITY_SOURCE_METADATA" in os.environ:
        cid = _s(parse_antigravity_source_metadata().get("conversation_id"))
    if not cid and isinstance(payload, dict):
        cid = _s(payload.get("conversationId") or payload.get("conversation_id"))
    if not cid:
        cid = _s(os.environ.get("ANTIGRAVITY_CONVERSATION_ID")) or (_s(payload.get("session_id")) if isinstance(payload, dict) else "")
    if cid:
        return _sha256_short(cid, 16)
    return _sha256_short(_session_key_filename(plat, payload), 16) if isinstance(payload, dict) else ""

def _jobs_dir():
    if (jd := _s(os.environ.get("AGY_BRIDGE_JOBS_DIR"))):
        return os.path.expanduser(jd)
    if (cd := _s(os.environ.get("AGY_BRIDGE_CACHE_DIR"))):
        return _j(os.path.expanduser(cd), "jobs")
    return _j(_home_dir(), ".cache", "agy-guard", "jobs")

def _parse_job_ts(job):
    for k in ("created_at_ts", "created_at", "updated_at"):
        v = job.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v)
        if isinstance(v, str) and (sv := v.strip()):
            with contextlib.suppress(ValueError):
                return float(sv)
            if (ep := _parse_iso_epoch(sv)) is not None:
                return float(ep)
    return None

def _resolve_existing_result_path(rpath, expected_cwd="", project_root=""):
    if not rpath:
        return ""
    b_real = os.path.realpath(str(_util_bridge_root()))
    if os.path.isabs(rpath):
        cand_paths = [(rpath, None)]
    else:
        cand_paths = []
        for base in (expected_cwd, project_root):
            if base:
                b_exp = os.path.realpath(os.path.expanduser(base))
                cand_paths.append((_j(b_exp, rpath), b_exp))
        cand_paths.append((_j(b_real, rpath), b_real))
    for cand_p, root_real in cand_paths:
        with contextlib.suppress(OSError):
            cand_real = os.path.realpath(cand_p)
            if root_real is not None and not (cand_real == root_real or cand_real.startswith(root_real + os.sep)):
                continue
            if os.path.isfile(cand_real):
                return cand_real
    return ""

def _file_sha256_bounded(path, max_bytes=4 * 1024 * 1024):
    if not path or not os.path.isfile(path):
        return ""
    with contextlib.suppress(OSError), open(path, "rb") as fh:
        h = hashlib.sha256()
        rem = max_bytes
        while rem > 0 and (chunk := fh.read(min(65536, rem))):
            h.update(chunk)
            rem -= len(chunk)
        return h.hexdigest()
    return ""

def _cwd_matches_project(expected_cwd, jproj):
    try:
        exp_rp = os.path.realpath(os.path.expanduser(expected_cwd))
        jproj_rp = os.path.realpath(os.path.expanduser(jproj))
        return exp_rp == jproj_rp or os.path.commonpath([exp_rp, jproj_rp]) == jproj_rp
    except (OSError, ValueError):
        return False

def _read_completed_job_excerpt(job, expected_cwd="", max_chars=1200):
    rpath = _s(job.get("result_path"))
    raw = ""
    if (cand_real := _resolve_existing_result_path(rpath, expected_cwd=expected_cwd, project_root=_s(job.get("project")))):
        with contextlib.suppress(OSError), open(cand_real, "rb") as fh:
            raw = fh.read(8192).decode("utf-8", errors="replace")
    if not raw:
        raw = _s(job.get("result_preview") or job.get("result_text"))
    if not raw:
        return rpath, ""
    lines = raw.lstrip().splitlines()
    while lines:
        ls = lines[0].strip().lower()
        if not ls or ls == "# result" or ls.startswith("# result:"):
            lines.pop(0)
        else:
            break
    body = _sanitize_text("\n".join(lines).strip())
    if not body:
        return rpath, ""
    return rpath, trim_text_at_line_boundary(body, max_chars).rstrip()

def _find_completed_job_hint(st, *, cwd=None, hash_key, at_key, surfaced_key, cwd_key, sh_key, matcher, msg_fn, exact_id_match=False, source_kind="", consumed_out=None):
    hval = _s(st.get(hash_key))
    if not hval or _s(st.get(surfaced_key)) == hval:
        return None
    jdir = _jobs_dir()
    if not os.path.isdir(jdir):
        return None
    raw_at = st.get(at_key)
    min_ts = (float(raw_at) - 2.0) if raw_at is not None else None
    expected_cwd = _s(st.get(cwd_key)) or _s(cwd)
    expected_sh = _s(st.get(sh_key))
    cands = []
    if exact_id_match and "/" not in hval and "\\" not in hval and not hval.startswith("."):
        direct_jp = os.path.join(jdir, f"{hval}.json")
        if os.path.isfile(direct_jp):
            cands.append((float("inf"), direct_jp))
    with contextlib.suppress(OSError), os.scandir(jdir) as it:
        for e in it:
            if e.name.endswith(".json") and not e.name.startswith("."):
                with contextlib.suppress(OSError):
                    if not (exact_id_match and cands and e.path == cands[0][1]):
                        cands.append((e.stat().st_mtime, e.path))
    t0 = time.monotonic()
    for _, jp in sorted(cands, reverse=True)[:40]:
        if (time.monotonic() - t0) > 0.0012:
            break
        with contextlib.suppress(Exception), open(jp, "r", encoding="utf-8") as fh:
            job = json.load(fh)
        if not (isinstance(job, dict) and matcher(job, hval) and _s(job.get("status")).lower() == "done"):
            continue
        created_ts = _parse_job_ts(job)
        if min_ts is not None:
            if created_ts is None or created_ts < min_ts:
                continue
        elif not exact_id_match and created_ts is None:
            continue
        if expected_cwd and (jproj := _s(job.get("project"))):
            if not _cwd_matches_project(expected_cwd, jproj):
                continue
        if expected_sh:
            jsh = _s(job.get("session_hash"))
            if not expected_cwd or (_s(job.get("source")) == "log_compress" and not _s(job.get("project"))):
                if not jsh or jsh != expected_sh:
                    continue
            elif jsh and jsh != expected_sh:
                continue
        if (jid := _s(job.get("job_id"))):
            st[surfaced_key] = hval
            rpath, excerpt = _read_completed_job_excerpt(job, expected_cwd=expected_cwd, max_chars=1200)
            if consumed_out is not None:
                art_sha = _s(job.get("artifact_content_sha256")) or _s(job.get("file_sha")) or ("" if exact_id_match else hval)
                if not art_sha and rpath:
                    art_sha = _file_sha256_bounded(_resolve_existing_result_path(rpath, expected_cwd=expected_cwd, project_root=_s(job.get("project"))))
                fsha = _s(job.get("artifact_content_sha256")) or ("" if exact_id_match else hval) or art_sha
                consumed_out.append({
                    "source_kind": source_kind,
                    "task_id": _s(job.get("task_id")),
                    "job_id": jid,
                    "result_path": _s(rpath),
                    "file_sha": fsha,
                    "artifact_content_sha256": art_sha,
                    "agy_session_id": _s(job.get("agy_session_id")),
                })
            return msg_fn(jid, rpath, excerpt)
    return None

def _format_completed_job_msg(prefix, jid, rpath, excerpt, action_hint):
    loc = f", result_path={rpath}" if rpath else ""
    if excerpt:
        return f"[agy-guard] {prefix} (job_id={jid}{loc}):\n{excerpt}"
    return f'[agy-guard] {prefix} (job_id={jid}{loc}): {action_hint} via mcp_agy-gemini-bridge_bridge_jobs(action="wait", job_id="{jid}").'

_HINT_SPECS = {
    "stop_audit": ("last_stop_audit_diff_hash", "last_stop_audit_at", "last_stop_audit_surfaced_hash", "last_stop_audit_cwd", "last_stop_audit_session_hash", lambda j, _hv: j.get("task_type") == "blind-audit" and _s(j.get("source")) != "log_compress", "Async blind-audit completed", "collect findings", False),
    "log_compress": ("last_log_compress_sha", "last_log_compress_at", "last_log_compress_surfaced_sha", "last_log_compress_cwd", "last_log_compress_session_hash", lambda j, _hv: _s(j.get("source")) == "log_compress", "Async log-compression completed", "collect summary", False),
    "bg_job": ("last_bg_job_id", "last_bg_job_at", "last_bg_job_surfaced_id", "last_bg_job_cwd", "last_bg_job_session_hash", lambda j, hv: _s(j.get("job_id")) == hv, "Background bridge job completed", "collect result", True),
}

def _find_hint_by_kind(kind, st, cwd=None, consumed_out=None):
    hk, ak, sk, ck, shk, matcher, prefix, hint, exact = _HINT_SPECS[kind]
    return _find_completed_job_hint(st, cwd=cwd, hash_key=hk, at_key=ak, surfaced_key=sk, cwd_key=ck, sh_key=shk, matcher=matcher, msg_fn=lambda jid, rp, ex: _format_completed_job_msg(prefix, jid, rp, ex, hint), exact_id_match=exact, source_kind=kind, consumed_out=consumed_out)

def _find_completed_stop_audit_hint(st, cwd=None, consumed_out=None): return _find_hint_by_kind("stop_audit", st, cwd=cwd, consumed_out=consumed_out)
def _find_completed_log_compress_hint(st, cwd=None, consumed_out=None): return _find_hint_by_kind("log_compress", st, cwd=cwd, consumed_out=consumed_out)
def _find_completed_bg_job_hint(st, cwd=None, consumed_out=None): return _find_hint_by_kind("bg_job", st, cwd=cwd, consumed_out=consumed_out)

def _resolve_git_common_candidates(cand_roots):
    known_commons, known_wts, seen = set(), set(), set()
    for raw in cand_roots:
        if not isinstance(raw, str) or not (s := raw.strip()) or s in seen:
            continue
        seen.add(s)
        if len(seen) > 24:
            break
        exp = os.path.expanduser(s)
        if not os.path.isdir(exp):
            continue
        try:
            r_real = os.path.realpath(exp)
        except OSError:
            continue
        known_wts.add(r_real)
        if os.path.basename(r_real) == ".git" or os.path.isfile(os.path.join(r_real, "HEAD")):
            cd_p = os.path.join(r_real, "commondir")
            added = False
            if os.path.isfile(cd_p):
                with contextlib.suppress(OSError), open(cd_p, "r", encoding="utf-8", errors="replace") as cdf:
                    if (cd_raw := cdf.read(512).strip()):
                        known_commons.add(os.path.realpath(cd_raw if os.path.isabs(cd_raw) else os.path.join(r_real, cd_raw)))
                        added = True
            if not added:
                known_commons.add(r_real)
            known_wts.add(os.path.dirname(r_real))
        else:
            wt_r, cm_r = _resolve_git_worktree_common_dir(r_real)
            if not cm_r:
                cm_r = resolve_git_common_dir(r_real)
            if cm_r:
                with contextlib.suppress(OSError):
                    known_commons.add(os.path.realpath(cm_r))
            if wt_r:
                with contextlib.suppress(OSError):
                    known_wts.add(os.path.realpath(wt_r))
    return known_commons, known_wts

def _find_completed_sidecar_audit_hint(st, cwd=None, consumed_out=None):
    audits_dir = _j(str(_util_bridge_root()), "00_STATE", "swarm_sidecar", "audits")
    if not os.path.isdir(audits_dir):
        return None
    cand_roots = [_s(cwd), _s(st.get("last_git_cwd")), _s(st.get("last_cwd"))]
    for rk in ("observed_git_roots", "observed_cwds"):
        if isinstance(lst := st.get(rk), list):
            cand_roots.extend(_s(x) for x in lst)
    known_commons, known_wts = _resolve_git_common_candidates(cand_roots)
    if not known_commons and not known_wts:
        return None
    fallback_cwd = _s(cwd) or _s(st.get("last_git_cwd")) or _s(st.get("last_cwd")) or next(iter(known_wts), "")
    t0 = time.monotonic()
    cands = []
    with contextlib.suppress(OSError), os.scandir(audits_dir) as it:
        for e in it:
            if e.name.endswith(".meta.json") and not e.name.startswith("."):
                with contextlib.suppress(OSError):
                    cands.append((e.stat().st_mtime, e.path))
    seen_ids = set(st.get("seen_tool_ids") or ())
    seen_auds = set(st.get("seen_sidecar_audit_ids") or ())
    for _, mp in sorted(cands, reverse=True)[:16]:
        if (time.monotonic() - t0) > 0.005:
            break
        with contextlib.suppress(Exception), open(mp, "rb") as fh:
            meta = json.loads(fh.read(65536).decode("utf-8", errors="replace"))
        if not isinstance(meta, dict):
            continue
        m_common = _s(meta.get("git_common_dir"))
        m_wt = _s(meta.get("worktree"))
        matched = False
        if known_commons and m_common:
            with contextlib.suppress(OSError):
                matched = os.path.realpath(os.path.expanduser(m_common)) in known_commons
        if not matched and known_wts and m_wt:
            with contextlib.suppress(OSError):
                matched = os.path.realpath(os.path.expanduser(m_wt)) in known_wts
        if not matched:
            continue
        aid = _s(meta.get("id") or meta.get("job_id") or os.path.basename(mp))
        if not aid:
            continue
        aud_sha = _sha256_short(aid, 16)
        aud_mark = f"sidecar_aud:{aud_sha}"
        if aud_sha in seen_auds or aud_mark in seen_ids:
            continue
        rpath, excerpt = _read_completed_job_excerpt(
            {"result_path": meta.get("result_path"), "result_preview": meta.get("summary")},
            expected_cwd=m_wt or fallback_cwd,
            max_chars=1200,
        )
        if not excerpt:
            continue
        seen_aud_list = st.setdefault("seen_sidecar_audit_ids", [])
        if aud_sha not in seen_aud_list:
            seen_aud_list.append(aud_sha)
            del seen_aud_list[:-64]
        st["last_sidecar_audit_id"] = aid[:64]
        jid = _s(meta.get("job_id")) or aid
        if consumed_out is not None:
            art_sha = _s(meta.get("artifact_content_sha256") or meta.get("file_sha"))
            if not art_sha and rpath:
                art_sha = _file_sha256_bounded(_resolve_existing_result_path(rpath, expected_cwd=m_wt or fallback_cwd))
            if not art_sha:
                art_sha = _s(meta.get("diff_sha"))
            fsha = _s(meta.get("diff_sha") or meta.get("file_sha") or meta.get("artifact_content_sha256")) or art_sha
            consumed_out.append({
                "source_kind": "sidecar_audit",
                "task_id": _s(meta.get("task_id")),
                "job_id": jid,
                "result_path": _s(rpath),
                "file_sha": fsha,
                "artifact_content_sha256": art_sha,
                "agy_session_id": _s(meta.get("agy_session_id")),
            })
        loc = f", result_path={rpath}" if rpath else ""
        return f"[agy-guard] Sidecar incremental blind-audit completed (audit_id={aid}, job_id={jid}{loc}):\n{excerpt}"
    return None

def _match_m1_readonly_role(tname, args):
    if tname == "swarm":
        if _s(args.get("action")).lower() != "add":
            return None, "", ""
        wname = _s(args.get("name")).lower()
        if wname in ("monitor", "narrator") or wname.endswith(("-monitor", "-narrator", "_monitor", "_narrator")):
            return None, "", ""
        if _s(args.get("workspace")).lower() in ("share", "branch"):
            return None, "", ""
        brief = _s(args.get("brief"))
        brief_pos = _M1_NEGATED_WRITE_RE.sub(" ", brief)
        if _M1_WRITE_EXEC_RE.search(brief_pos):
            return None, "", ""
        is_named_ro = bool(_M1_SWARM_ROLE_RE.match(wname))
        is_brief_ro = bool(_M1_EXPLICIT_READONLY_RE.search(brief)) or (len(brief) >= 50 and bool(_M1_GENERIC_READONLY_BRIEF_RE.search(brief)))
        if not (is_named_ro or is_brief_ro):
            return None, "", ""
        return f"swarm:{wname or 'worker'}", brief, (wname or "worker")
    if tname == "invoke_subagent":
        if _s(args.get("TypeName") or args.get("typeName") or args.get("type_name")).lower() != "research":
            return None, "", ""
        if _s(args.get("Model") or args.get("model")).lower() in ("flash", "flash_lite", "flash-lite"):
            return None, "", ""
        prompt = _s(args.get("Prompt") or args.get("prompt"))
        if _M1_SUBAGENT_EXEC_RE.search(prompt):
            return None, "", ""
        return "subagent:research", prompt, "research"
    return None, "", ""

def _format_m1_deny_reason(tname, wname, raw_txt, args):
    tasks_txt = [str(t) for t in args["tasks"]] if isinstance(args.get("tasks"), list) else []
    rels = _extract_repo_rel_paths([raw_txt] + tasks_txt)[:6]
    files_s = ",".join(rels) if rels else "<files>"
    p_ex = " ".join(raw_txt.split())[:140].replace('"', "'") or "<focused question>"
    return f'[agy-guard M1] Read-only role {wname!r} ({tname}) redirected: offload heavy reading/planning/audits FIRST via mcp_agy-gemini-bridge_bridge_run(project=".", files="{files_s}", model="4 Neon", thinking="XHigh", background=true, prompt="{p_ex}") or warm CLI `agy-bridge ask -f {files_s} "{p_ex}"`. Escape hatch: add [local-exec] to brief/Prompt if local execution is strictly required, or retry once if bridge is unavailable.'

_DIR_STOPWORDS = frozenset({
    "the", "and", "for", "with", "this", "that", "from", "into", "only", "read", "file", "files",
    "line", "lines", "all", "not", "are", "use", "via", "add", "fix", "edit", "audit", "review",
    "inspect", "check", "refactor", "implement", "write", "update", "brief", "task", "tasks",
    "module", "modules", "subdir", "directory", "dir", "repo", "codebase", "safely", "first",
})

def _resolve_root_in_repo(real_p, cwd_real, get_cwd_git):
    wt_root, cand_common = _resolve_git_worktree_common_dir(real_p)
    if wt_root:
        _cwd_wt, cwd_common = get_cwd_git()
        if cwd_common and cand_common != cwd_common:
            return None
        with contextlib.suppress(ValueError):
            return wt_root if os.path.commonpath([wt_root, real_p]) == wt_root else None
        return None
    with contextlib.suppress(ValueError):
        if os.path.commonpath([cwd_real, real_p]) == cwd_real:
            return cwd_real
    return None

def _resolve_m2_file_entry(raw_rel, cwd_real, get_cwd_git):
    norm_rel = raw_rel.strip().replace("\\", "/")
    if not norm_rel or norm_rel.startswith("~") or "://" in norm_rel or ".." in norm_rel.split("/") or _HOT_SECRET_RE.search(norm_rel):
        return None
    if norm_rel.startswith("/"):
        real_fp = os.path.realpath(norm_rel)
        proj_root = _resolve_root_in_repo(real_fp, cwd_real, get_cwd_git) if os.path.isfile(real_fp) else None
    else:
        real_fp = os.path.realpath(os.path.join(cwd_real, norm_rel[2:] if norm_rel.startswith("./") else norm_rel))
        with contextlib.suppress(ValueError):
            proj_root = cwd_real if (os.path.isfile(real_fp) and os.path.commonpath([cwd_real, real_fp]) == cwd_real) else None
    if not proj_root:
        return None
    rel_out = os.path.relpath(real_fp, proj_root).replace("\\", "/")
    if not rel_out or rel_out.startswith("..") or _HOT_SECRET_RE.search(rel_out) or any(seg in f"/{rel_out}" for seg in _HOT_SKIP_SEGS):
        return None
    return rel_out, real_fp, proj_root

def _extract_repo_dir_candidates(texts, cwd_real, get_cwd_git, extra_roots=()):
    out, seen_dirs, seen_toks = [], set(), set()
    roots = list(dict.fromkeys([cwd_real] + [r for r in extra_roots if r]))
    for txt in texts:
        for m in _DIR_CAND_RE.finditer(str(txt or "")):
            tok = m.group(0).strip().rstrip("/")
            if not tok or tok in (".", "..") or tok.startswith("~") or "://" in tok or ".." in tok.split("/") or tok.lower() in _DIR_STOPWORDS or tok in seen_toks:
                continue
            seen_toks.add(tok)
            if len(seen_toks) > 64:
                break
            if os.path.splitext(tok)[1].lower() in _HOT_DIGEST_EXTS or any(seg in f"/{tok}/" for seg in _HOT_SKIP_SEGS) or _HOT_SECRET_RE.search(tok):
                continue
            if tok.startswith("/"):
                real_d = os.path.realpath(tok)
                if real_d not in seen_dirs and os.path.isdir(real_d) and (pr := _resolve_root_in_repo(real_d, cwd_real, get_cwd_git)) and real_d != pr:
                    seen_dirs.add(real_d)
                    out.append((real_d, pr))
            else:
                rel_d = tok[2:] if tok.startswith("./") else tok
                for sub in ([rel_d, rel_d.replace(".", "/")] if "." in rel_d and "/" not in rel_d else [rel_d]):
                    if any((cand_d := os.path.realpath(os.path.join(pr, sub))) not in seen_dirs and cand_d != pr and os.path.isdir(cand_d) and os.path.commonpath([pr, cand_d]) == pr and not (seen_dirs.add(cand_d) or out.append((cand_d, pr))) for pr in roots):
                        break
            if len(out) >= 3:
                return out
        if len(seen_toks) > 64:
            break
    return out

def _scan_dir_fallback_files(dir_entries, existing_fps, deadline):
    raw_cands = []
    def _walk(cur_dir, proj_root, depth):
        if time.monotonic() >= deadline or depth > 2:
            return
        with contextlib.suppress(OSError), os.scandir(cur_dir) as it:
            for e in it:
                if time.monotonic() >= deadline:
                    return
                if e.name.startswith("."):
                    continue
                if e.is_dir(follow_symlinks=False):
                    if depth < 2 and not any(seg in f"/{e.name}/" for seg in _HOT_SKIP_SEGS):
                        _walk(e.path, proj_root, depth + 1)
                elif e.is_file(follow_symlinks=False):
                    if os.path.splitext(e.name)[1].lower() not in _HOT_DIGEST_EXTS:
                        continue
                    with contextlib.suppress(OSError):
                        real_fp = os.path.realpath(e.path)
                        if real_fp in existing_fps:
                            continue
                        rel_out = os.path.relpath(real_fp, proj_root).replace("\\", "/")
                        if rel_out.startswith("..") or _HOT_SECRET_RE.search(rel_out) or any(seg in f"/{rel_out}" for seg in _HOT_SKIP_SEGS):
                            continue
                        fsz = int(e.stat(follow_symlinks=False).st_size)
                        if 0 < fsz <= 2_000_000:
                            raw_cands.append((fsz, real_fp, rel_out, proj_root))
    for dir_real, proj_root in dir_entries[:3]:
        if time.monotonic() >= deadline:
            break
        _walk(dir_real, proj_root, 0)
    out = []
    for fsz, real_fp, rel_out, proj_root in sorted(raw_cands, key=lambda x: x[0], reverse=True):
        if time.monotonic() >= deadline or len(out) >= 5:
            break
        lc, sha, tier0_map = build_tier0_file_map(real_fp, rel_out, max_symbols=12)
        if lc > 250 and sha:
            existing_fps.add(real_fp)
            out.append((rel_out, real_fp, lc, sha, tier0_map, fsz, proj_root))
    return out

def _read_digest_ref_meta(b_root, dp_rel, rel_path, file_sha):
    b_real = os.path.realpath(str(b_root))
    dkey = _s(md.get("key") or md.get("digest_key")) if isinstance(md := _read_digest_meta(b_real, dp_rel), dict) else ""
    tid = _s(md.get("task_id")) if isinstance(md, dict) else ""
    if not dkey and file_sha:
        want_sha = _s(file_sha).lower()
        dkey = next((ck for cr in (rel_path, os.path.basename(rel_path)) if cr and dp_rel == f"04_SNAPSHOTS/digests/{(ck := _compute_digest_key_local(cr, want_sha))[:16]}.md"), "")
        if not dkey:
            dp_sha, ptr_k = _lookup_by_sha_digest_ptr(b_real, want_sha)
            if dp_sha == dp_rel and ptr_k:
                dkey = ptr_k
    return dkey, tid

def _build_rich_tier0_ast_digest(real_fp, rel_label, sha, proj_root, tier0_map):
    sym_parts, doc_line, span = [], "", lambda n: f"L{n.lineno}-L{int(getattr(n, 'end_lineno', n.lineno) or n.lineno)}"
    if real_fp.endswith(".py"):
        with contextlib.suppress(Exception):
            import ast as _ast
            tree = _ast.parse(open(real_fp, "r", encoding="utf-8", errors="replace").read(), filename=rel_label)
            doc_line = (doc.splitlines()[0].strip()[:140] if (doc := _ast.get_docstring(tree)) else "")
            for node in getattr(tree, "body", ()):
                if isinstance(node, _ast.ClassDef):
                    sym_parts.append(f"class {node.name}:{span(node)}")
                    sym_parts.extend(f"{node.name}.{sub.name}:{span(sub)}" for sub in node.body if isinstance(sub, (_ast.FunctionDef, _ast.AsyncFunctionDef)))
                elif isinstance(node, (_ast.FunctionDef, _ast.AsyncFunctionDef)):
                    sym_parts.append(f"def {node.name}:{span(node)}")
    hunk_parts = []
    if proj_root and os.path.isdir(proj_root) and os.path.exists(_j(proj_root, ".git")):
        gp = _run_git_bounded(proj_root, ["diff", "-U0", "--", rel_label], timeout=0.25)
        if gp is not None and gp.returncode == 0 and gp.stdout:
            for ln in gp.stdout.splitlines():
                if ln.startswith("@@ "):
                    hunk_parts.append(ln.split("@@", 2)[1].strip())
                    if len(hunk_parts) >= 6:
                        break
    lines = [f"# Result: {rel_label}", f"sha256: {sha}"]
    if doc_line:
        lines.append(f"Purpose: {_sanitize_text(doc_line)}")
    if sym_parts:
        lines.append("Symbols: " + ", ".join(sym_parts[:28]))
    else:
        lines.append(f"Symbols: {tier0_map}")
    if hunk_parts:
        lines.append("Dirty hunks: " + "; ".join(hunk_parts))
    return "\n".join(lines)

def _emit_sync_collect_analytics(b_root, plat, payload, dedup_key, *, task_id, task_type, channel, web_model, raw_bytes, out_text, latency_s, source, agy_sid, sha, repo_name="", digest_key=""):
    def _cb(st):
        if dedup_key in st["seen_tool_ids"]:
            return None, False
        try:
            import analytics as _analytics
            _analytics.record_event(b_root, event_type="collect", task_id=task_id, task_type=task_type, repo_name=repo_name, channel=channel, web_model=web_model, thinking_level="Low", raw_input_bytes=raw_bytes, raw_input_tokens_est=max(1, raw_bytes // 4), condensed_result_bytes=len(out_text.encode("utf-8", errors="ignore")), condensed_result_tokens_est=max(1, len(out_text) // 4), latency_s=max(0.0, latency_s), status="ok", synthetic=_is_synthetic(payload), pool=channel, source=source, consumed_by_agy=True, consumed_ts_utc=_utc_now_iso(), agy_session_id=agy_sid, artifact_content_sha256=sha, **({"digest_key": digest_key} if digest_key else {}))
        except Exception:
            return None, False
        _seen_add(st, dedup_key)
        return None, True
    _with_session_state(plat, payload, _cb)

def _try_acquire_4b_sync_lock(b_root):
    state_dir = _j(str(b_root), "00_STATE")
    _ensure_secure_dir(state_dir)
    lock_p = _j(state_dir, "local_4b_sync.lock")
    lfd = None
    try:
        lfd = os.open(lock_p, os.O_CREAT | os.O_RDWR, 0o600)
        with contextlib.suppress(OSError):
            os.chmod(lock_p, 0o600)
        _flock_ex(lfd, nonblocking=True)
        return lfd
    except OSError:
        if lfd is not None:
            with contextlib.suppress(OSError):
                os.close(lfd)
        return None

def _write_sync_digest_artifact(b_root, dkey, dp_rel, full_md, meta, rel, sha, rcid):
    wrote = False
    with contextlib.suppress(Exception):
        import pool_router as _pr  # type: ignore
        if _pr.write_file_digest(dkey, full_md, meta=meta, root=b_root):
            wrote = True
            if rcid:
                _pr.update_swarm_digest_index(rcid, [rel], dp_rel, root=b_root, file_hashes={rel: sha})
    if not wrote:
        ddir = _j(str(b_root), "04_SNAPSHOTS", "digests")
        _ensure_secure_dir(ddir)
        _atomic_write_bytes(_j(ddir, f"{dkey[:16]}.md"), full_md.encode("utf-8"), mode=0o600, fsync=False)
        _atomic_write_json(_j(ddir, f"{dkey[:16]}.meta.json"), {"created_at": time.time(), **meta}, mode=0o600, indent=None, fsync=False)

def _synthesize_sync_m2_digest(b_root, rel, real_fp, lc, sha, tier0_map, fsz, proj_root, cfg, rcid, payload, plat, synth_deadline, *, allow_4b=True):
    dkey = _compute_digest_key_local(rel, sha)
    dp_rel = f"04_SNAPSHOTS/digests/{dkey[:16]}.md"
    lfd = _try_acquire_4b_sync_lock(b_root)
    if lfd is None:
        return "", "", dkey, "", False, False
    try:
        c_dp, c_sum = _read_cached_digest_summary(b_root, rel, sha, root_cid=rcid)
        if c_dp and c_sum:
            c_dk, c_tid = _read_digest_ref_meta(b_root, c_dp, rel, sha)
            return c_dp, c_sum, (c_dk or dkey), c_tid, False, False
        rich_body = _build_rich_tier0_ast_digest(real_fp, rel, sha, proj_root, tier0_map)
        used_4b, tried_4b, loc_md, eff_model = False, False, None, _read_local_llm_model_from_cache(cfg)
        t_syn = time.monotonic()
        rem = synth_deadline - t_syn
        if allow_4b and rem >= 0.25 and _read_local_llm_health_cached_fast(cfg):
            raw_txt = ""
            with contextlib.suppress(OSError):
                with open(real_fp, "r", encoding="utf-8", errors="replace") as fh:
                    raw_txt = fh.read(24576)
            if raw_txt.strip():
                tried_4b = True
                lu = (_s(cfg.get("local_llm_url")) or "http://127.0.0.1:11435/v1/chat/completions").rstrip("/")
                with contextlib.suppress(Exception):
                    import pool_router as _pr  # type: ignore
                    loc_md = _pr.generate_local_4b_digest(rel, raw_txt, endpoint=lu, timeout_s=min(2.5, rem), cfg=cfg)
                    if loc_md:
                        used_4b = True
        full_md = f"{rich_body}\nSummary: {_sanitize_text(str(loc_md).strip())[:1600]}" if loc_md else rich_body
        tid = f"csyn_{dkey[:12]}_{int(time.time() * 1000)}"
        meta = {"key": dkey, "task_id": tid, "tier": ("tier1_4b_sync" if used_4b else "tier0_ast_sync"), "channel": ("local-llm" if used_4b else "tier0-ast"), "source": "coord_sync_digest", "files": [rel], "file_hashes": {rel: sha}, "sha256": sha, "schema_ver": "v1"}
        _write_sync_digest_artifact(b_root, dkey, dp_rel, full_md, meta, rel, sha, rcid)
        agy_sid = _resolve_agy_session_id_guard(payload) or _s(rcid) or _resolve_job_session_hash(plat, payload) or "default"
        _emit_sync_collect_analytics(b_root, plat, payload, f"csyn:{agy_sid}:{sha}", task_id=tid, task_type="digest", channel=("local-llm" if used_4b else "tier0-ast"), web_model=(eff_model if used_4b else "tier0-ast"), raw_bytes=fsz, out_text=full_md, latency_s=(time.monotonic() - t_syn), source="coord_sync_digest", agy_sid=agy_sid, sha=sha, repo_name=(os.path.basename(proj_root) if proj_root else ""), digest_key=dkey)
        summary = _extract_digest_summary_text(_j(str(b_root), dp_rel), max_chars=2400)
        return dp_rel, summary, dkey, tid, used_4b, (tried_4b and not used_4b)
    finally:
        _flock_un(lfd)
        with contextlib.suppress(OSError):
            os.close(lfd)

def _write_worker_context_packet(b_root, selected, cand_items):
    pkt_seed = json.dumps([[x[0], x[3]] for x in selected], separators=(",", ":"))
    pkt_sha = hashlib.sha256(pkt_seed.encode("utf-8")).hexdigest()[:16]
    pkt_rel = f"04_SNAPSHOTS/worker_packets/{pkt_sha}.md"
    pkt_dir = _j(str(b_root), "04_SNAPSHOTS", "worker_packets")
    _ensure_secure_dir(pkt_dir)
    lines = ["# Coordinator Zero-Read Context Packet", "Rule: Do not full-read files covered in this packet; only slice <=120L around edit anchors.", ""]
    for item in cand_items:
        lines.append(item[2])
    _atomic_write_bytes(_j(pkt_dir, f"{pkt_sha}.md"), ("\n".join(lines) + "\n").encode("utf-8"), mode=0o600, fsync=False)
    return pkt_rel

def _build_swarm_m2_footer(plat, payload, mode, args, cfg, *, tool_name="swarm"):
    if tool_name == "invoke_subagent":
        text = args.get("Prompt") if isinstance(args.get("Prompt"), str) else args.get("prompt")
        wname = _s(args.get("TypeName") or args.get("typeName") or args.get("type_name") or "subagent").lower()
        mlow = _s(args.get("Model") or args.get("model")).lower()
        if not isinstance(text, str) or not text or "[agy-bridge-worker]" in text or mlow in ("flash", "flash_lite", "flash-lite"):
            return None
        tasks_txt = []
    else:
        text, wname = args.get("brief"), _s(args.get("name")).lower()
        if _s(args.get("action")).lower() != "add" or not isinstance(text, str) or "[agy-bridge-worker]" in text or wname in ("monitor", "narrator") or wname.endswith(("-monitor", "-narrator", "_monitor", "_narrator")):
            return None
        tasks_txt = [str(t) for t in args["tasks"]] if isinstance(args.get("tasks"), list) else []
    t0 = time.monotonic()
    raw_rels = _extract_repo_rel_paths([text] + tasks_txt, allow_abs=True)
    refs = _lookup_swarm_digests(payload, raw_rels)
    b_root = _util_bridge_root()
    legacy_unbacked = bool(refs) and not any(os.path.isfile(os.path.join(str(b_root), dp)) for dp in refs)
    if not legacy_unbacked and cfg.get("m2_predigest_inline", True):
        cwd = _extract_payload_cwd(payload)
        cwd_real = os.path.realpath(cwd) if cwd else ""
        git_cache = [None]
        def _get_cwd_git():
            if git_cache[0] is None:
                git_cache[0] = _resolve_git_worktree_common_dir(cwd_real) if cwd_real else (None, None)
            return git_cache[0]
        meta_src = parse_antigravity_source_metadata()
        rcid = meta_src.get("root_conversation_id") or meta_src.get("conversation_id") or (_s(payload.get("rootConversationId") or payload.get("conversationId")) if isinstance(payload, dict) else "")
        scanned, seen_fps, extra_roots = [], set(), []
        m2_deadline = t0 + 0.080
        for rel in raw_rels[:8]:
            if time.monotonic() >= m2_deadline:
                break
            if (resolved := _resolve_m2_file_entry(rel, cwd_real, _get_cwd_git)) is None:
                continue
            norm_rel, real_fp, proj_root = resolved
            if real_fp in seen_fps:
                continue
            with contextlib.suppress(OSError):
                if (fsz := os.path.getsize(real_fp)) <= 2_000_000:
                    lc, sha, tier0_map = build_tier0_file_map(real_fp, norm_rel, max_symbols=12)
                    if lc > 0 and sha:
                        seen_fps.add(real_fp)
                        if proj_root not in extra_roots:
                            extra_roots.append(proj_root)
                        scanned.append((norm_rel, real_fp, lc, sha, tier0_map, fsz, proj_root))
        if not scanned and not raw_rels and time.monotonic() < m2_deadline and cwd_real:
            dir_cands = _extract_repo_dir_candidates([text] + tasks_txt, cwd_real, _get_cwd_git, extra_roots=extra_roots)
            if dir_cands:
                scanned.extend(_scan_dir_fallback_files(dir_cands, seen_fps, m2_deadline))
        ge_250 = [x for x in scanned if x[2] >= 250]
        ge_150 = [x for x in scanned if x[2] >= 150]
        total_bytes = sum(x[5] for x in scanned)
        selected = (ge_250 if ge_250 else (ge_150 if len(ge_150) >= 2 else (scanned if (len(scanned) >= 2 or total_bytes >= 16384) else [])))[:5]
        if selected:
            cand_items, missed, llm_4b_timed_out = [], [], False
            synth_deadline = t0 + 4.5
            for rel, real_fp, lc, sha, tier0_map, fsz, proj_root in selected:
                dp_rel, summary = _read_cached_digest_summary(b_root, rel, sha, root_cid=rcid)
                if dp_rel and summary:
                    dk_i, tid_i = _read_digest_ref_meta(b_root, dp_rel, rel, sha)
                    cand_items.append((rel, True, f"- {tier0_map} [{dp_rel}] | Digest: {summary}", dp_rel, dk_i, _s(sha), tid_i))
                elif lc > 250 and time.monotonic() < synth_deadline:
                    s_dp, s_sum, s_dk, s_tid, used_4b, failed_4b = _synthesize_sync_m2_digest(b_root, rel, real_fp, lc, sha, tier0_map, fsz, proj_root, cfg, rcid, payload, plat, synth_deadline, allow_4b=(not llm_4b_timed_out))
                    if failed_4b:
                        llm_4b_timed_out = True
                    if s_dp and s_sum:
                        cand_items.append((rel, True, f"- {tier0_map} [{s_dp}] | Digest: {s_sum}", s_dp, s_dk, _s(sha), s_tid))
                    else:
                        cand_items.append((rel, False, f"- {tier0_map}", "", "", "", ""))
                    if not used_4b:
                        missed.append((rel, sha, fsz, proj_root, True))
                else:
                    cand_items.append((rel, False, f"- {tier0_map}", "", "", "", ""))
                    missed.append((rel, sha, fsz, proj_root))
            pkt_rel = _write_worker_context_packet(b_root, selected, cand_items) if len(selected) >= 2 else ""
            pkt_line = f"\nPacket: {pkt_rel} | Do not full-read files covered in this packet; only slice <=120L around edit anchors." if pkt_rel else ""
            shell_line = '\nShell: PYTEST_ADDOPTS="-q --tb=short --maxfail=5 --no-header" | agy-exec -- <cmd>' if tool_name == "swarm" else ""
            life_line = '\nLifecycle: Keep worker context <200K; do not park >200K workers across >4m waits -- report [done] so coordinator spawns fresh packet-primed micro-workers.' if tool_name == "swarm" else ""
            hdr = '\n\n[agy-bridge-worker] VERIFIED FILE MAP — read cached Digest [path] below FIRST or offload multi-file/deep reads via warm CLI (`agy-bridge digest <files>` / `agy-bridge ask -f <files> "<q>"`) before <=150L slices.\n'
            max_ch = max(360, min(10500, int(cfg.get("m2_inline_max_chars") or 10000)))
            res_tail = (len(pkt_line) + len(shell_line) + len(life_line)) if max_ch >= 1200 else 0
            body_cap = max(len(hdr) + 80, max_ch - res_tail)
            body_lines, cur_len, included = [], len(hdr), []
            for item in cand_items:
                ent = item[2]
                if cur_len + len(ent) + 1 <= body_cap:
                    body_lines.append(ent)
                    included.append(item)
                    cur_len += len(ent) + 1
            if not body_lines and cand_items:
                body_lines.append(trim_text_at_line_boundary(cand_items[0][2], max(80, body_cap - len(hdr))))
                included.append(cand_items[0])
            footer = hdr + "\n".join(body_lines)
            if pkt_line and len(footer) + len(pkt_line) <= max_ch:
                footer += pkt_line
            if shell_line and len(footer) + len(shell_line) <= max_ch:
                footer += shell_line
            if life_line and len(footer) + len(life_line) <= max_ch:
                footer += life_line
            if len(footer) > max_ch:
                footer = footer[:max_ch]
            cached_items = [it for it in included if it[1] and it[3] in footer]
            cached_n, tier0_n = len(cached_items), len(included) - len(cached_items)
            agy_sid = _resolve_agy_session_id_guard(payload) or _s(rcid)
            _emit("swarm_digest_inlined", plat, mode, payload, event_type="swarm_digest_inlined", tier=("cached" if cached_n > 0 else "tier0_map"), cached_count=cached_n, tier0_count=tier0_n, files=[x[0] for x in included], digest_keys=[x[4] for x in cached_items], result_paths=[x[3] for x in cached_items], file_shas=[x[5] for x in cached_items], task_ids=[x[6] for x in cached_items], agy_session_id=agy_sid, status="ok")
            disp_files = []
            if missed and (time.monotonic() - t0) <= 6.0 and not _is_web_circuit_breaker_open(b_root):
                max_tabs = _compute_m2_bg_web_tabs(cfg, b_root=b_root)
                if _fire_and_forget_uds_digest(cwd, missed, payload, max_tabs=max_tabs, cfg=cfg, dispatched_out=disp_files):
                    _emit("swarm_digest_predispatched", plat, mode, payload, event_type="swarm_digest_predispatched", files=disp_files, status="ok")
            _emit("swarm_s1_injected", plat, mode, payload, event_type="swarm_s1_injected", tier="m2_map", worker_name=wname, status="ok")
            if extra_roots:
                obs_git_roots = [r for r in extra_roots if _has_git_root(r)]
                if obs_git_roots:
                    _with_session_state(plat, payload, lambda st: (None, _apply_observed_cwds(st, None, obs_git_roots[-1], extra_gits=obs_git_roots)))
            return footer
    if tool_name == "invoke_subagent":
        if not (refs or len(text) > 800 or len(raw_rels) >= 2):
            return None
        rem = '\n\n[agy-bridge-worker] Subagent: offload >=2 files >300L/audits via `agy-bridge ask -f <files> "..."` or `bridge_run(files=[...])` instead of full read_file.'
        if refs:
            cand = f"{rem[:220]}\nDigests: {', '.join(refs)}"
            return cand[:360] if len(cand) <= 360 else rem[:220]
        return rem[:220]
    mc = max(120, min(360, int(cfg.get("swarm_brief_max_chars") or 360)))
    ft = '\n\n[agy-bridge-worker] Heavy reads (>=2 files >300L), audits, logs & multi-file diffs MUST offload via warm UDS CLI (0 MCP needed): `agy-bridge digest f1 f2`, `agy-bridge ask -f f1,f2 "..."` (--bg + `agy-bridge jobs wait <id>`), or `<cmd> | agy-bridge ask "..."` (4B <=6K).'
    for _ in range(len(refs)):
        if len(cand := f"{ft}\nDigests: {', '.join(refs)}") <= mc:
            ft = cand
            break
        refs.pop()
    _emit("swarm_s1_injected", plat, mode, payload, event_type="swarm_s1_injected", tier="s1_footer", worker_name=wname, status="ok")
    return ft[:mc]

def _resolve_session_map_parent(pcid):
    if not pcid or not os.path.isdir(sdir := _j(_cache_root(), "session_map")):
        return None
    cands = []
    with contextlib.suppress(OSError), os.scandir(sdir) as it:
        for e in it:
            if e.name.endswith(".json") and not e.name.startswith("."):
                with contextlib.suppress(OSError):
                    cands.append((e.stat().st_mtime, e.path))
    for _, fp in sorted(cands, reverse=True)[:16]:
        with contextlib.suppress(Exception), open(fp, "r", encoding="utf-8") as fh:
            if isinstance(d := json.load(fh), dict):
                if _s(d.get("conversation_id") or d.get("conversationId")) == pcid and (par := _s(d.get("root_conversation_id") or d.get("rootConversationId") or d.get("parent_conversation_id") or d.get("parentConversationId"))) and par != pcid:
                    return par
                if isinstance(pm := d.get("parents") or d.get("children"), dict) and isinstance(ent := pm.get(pcid), (str, dict)):
                    par = _s(ent.get("parent") or ent.get("root_conversation_id") or ent.get("parent_conversation_id")) if isinstance(ent, dict) else _s(ent)
                    if par and par != pcid:
                        return par
    return None

def _is_subagent_payload_flag(p):
    if not isinstance(p, dict):
        return False
    for k in ("subagent", "isSubagent", "is_subagent"):
        v = p.get(k)
        if v is True or (isinstance(v, int) and not isinstance(v, bool) and v == 1):
            return True
        if isinstance(v, str) and v.strip().lower() not in ("", "0", "false", "no", "off", "none", "null"):
            return True
        if isinstance(v, dict) and bool(v):
            return True
    return False

def _has_explicit_root_session(pcid, payload):
    if not pcid or not os.path.isdir(sdir := _sessions_dir()):
        return False
    p = payload if isinstance(payload, dict) else {}
    for plat in ("agy", "claude"):
        sp = _j(sdir, _session_key_filename(plat, p))
        if os.path.isfile(sp):
            with contextlib.suppress(Exception), open(sp, "r", encoding="utf-8") as fh:
                if isinstance(d := json.load(fh), dict) and d.get("explicit_root") is True:
                    return True
    cid_key = _s(os.environ.get("AGY_GUARD_ROOT_SESSION") or pcid)
    safe_cid = re.sub(r"[^A-Za-z0-9_-]+", "_", cid_key).strip("_")[:32] or "default"
    pfxs = (f"agy_{safe_cid}_", f"claude_{safe_cid}_")
    with contextlib.suppress(OSError), os.scandir(sdir) as it:
        for e in it:
            if e.name.endswith(".json") and e.name.startswith(pfxs):
                with contextlib.suppress(Exception), open(e.path, "r", encoding="utf-8") as fh:
                    if isinstance(d := json.load(fh), dict) and d.get("explicit_root") is True:
                        return True
    return False

def _resolve_caller_depth(payload):
    p = payload if isinstance(payload, dict) else {}
    pcid = _s(p.get("conversationId") or p.get("session_id") or p.get("conversation_id"))
    prcid = _s(p.get("rootConversationId") or p.get("root_conversation_id"))
    pparent = _s(p.get("parentConversationId") or p.get("parent_conversation_id") or p.get("parentSessionId") or p.get("parent_session_id"))
    sub_flag = _is_subagent_payload_flag(p)
    atype = _s(p.get("agentType") or p.get("agent_type")).lower()
    is_child_atype = bool(atype and atype not in ("main", "root", "coordinator", "primary", "default"))
    meta = parse_antigravity_source_metadata()
    mcid, mrcid = meta.get("conversation_id"), meta.get("root_conversation_id")
    smap_par = _resolve_session_map_parent(pcid)
    if prcid:
        rcid, ccid = prcid, (pcid or mcid)
    elif pparent:
        rcid, ccid = pparent, (pcid or mcid or f"subagent_{_sha256_short(pparent, 8)}")
    elif smap_par:
        rcid, ccid = smap_par, pcid
    elif sub_flag or is_child_atype:
        ccid = pcid or mcid or "subagent"
        rcid = (mrcid or mcid) if (mrcid or mcid) not in (None, "", ccid) else f"root_for_{ccid}"
    elif pcid and (mrcid or mcid) and pcid not in (mrcid, mcid) and _has_explicit_root_session(pcid, p):
        rcid, ccid = None, pcid
    elif pcid and mrcid and pcid != mrcid:
        rcid, ccid = mrcid, pcid
    elif pcid and mcid and pcid != mcid:
        rcid, ccid = (mrcid or mcid), pcid
    else:
        rcid, ccid = mrcid, (mcid or pcid or None)
    return rcid, ccid, bool(rcid and ccid and rcid != ccid), pcid

def _handle_dispatch_pre(plat, payload, tname, args, cfg, *, mode="shadow"):
    with contextlib.suppress(Exception):
        _, _, is_child, _ = _resolve_caller_depth(payload)
        if not is_child and mode in ("hybrid", "enforce") and cfg.get("m1_readonly_redirect", True):
            role_sig, raw_txt, wname = _match_m1_readonly_role(tname, args)
            if role_sig:
                tid, now, m1_out = _extract_tool_use_id(payload), time.time(), {}
                def _eval_m1(st):
                    ep = int(st["episode_id"])
                    m1_out["ep"] = ep
                    if tid and f"m1:{tid}:deny" in st["seen_tool_ids"]:
                        m1_out["action"] = "deny_cached"
                        return False
                    if tid and f"m1:{tid}:allow" in st["seen_tool_ids"]:
                        m1_out["action"] = "allow_cached"
                        return False
                    outcomes = list(st.get("m1_recent_bridge_outcomes") or [])
                    if len(outcomes) >= 5 and (sum(1 for x in outcomes if not x) / len(outcomes)) > 0.40:
                        m1_out["action"] = "circuit_breaker"
                        if tid:
                            _seen_add(st, f"m1:{tid}:allow")
                        return bool(tid)
                    pa, pb = st.get("m1_primed_at"), int(st.get("m1_primed_budget") or 0)
                    pttl = float(cfg.get("m1_primed_ttl_s") if cfg.get("m1_primed_ttl_s") is not None else 1800)
                    if pa is not None and 0.0 <= (now - float(pa)) <= pttl and pb > 0:
                        st["m1_primed_budget"] = pb - 1
                        m1_out["action"] = "primed_allow"
                        if tid:
                            _seen_add(st, f"m1:{tid}:allow")
                        return True
                    sig_key, sigs_map = f"{ep}:{role_sig}", st["m1_denied_sigs"]
                    fwin = float(cfg.get("m1_failopen_window_s") if cfg.get("m1_failopen_window_s") is not None else 300)
                    prev_ts = sigs_map.get(sig_key)
                    if prev_ts is not None and 0.0 <= (now - float(prev_ts)) <= fwin:
                        m1_out["action"] = "failopen_retry"
                        if tid:
                            _seen_add(st, f"m1:{tid}:allow")
                        return bool(tid)
                    sigs_map[sig_key] = now
                    if len(sigs_map) > 32:
                        for old_k, _ in sorted(sigs_map.items(), key=lambda kv: kv[1])[:-32]:
                            sigs_map.pop(old_k, None)
                    m1_out["action"] = "deny"
                    if tid:
                        _seen_add(st, f"m1:{tid}:deny")
                    return True
                _with_session_state(plat, payload, lambda st: (None, _eval_m1(st)))
                act, ep = m1_out.get("action"), m1_out.get("ep", 1)
                if act in ("deny", "deny_cached"):
                    if act == "deny":
                        _emit("readonly_role_redirected", plat, mode, payload, event_type="readonly_role_redirected", episode_id=ep, role_sig=role_sig, tool=tname, action="deny", decision="deny", status="deny")
                    return _deny_response(plat, _format_m1_deny_reason(tname, wname, raw_txt, args))
                if act == "failopen_retry":
                    _emit("m1_failopen_retry", plat, mode, payload, event_type="m1_failopen_retry", episode_id=ep, role_sig=role_sig, tool=tname, action="allow", status="failopen")
        if plat != "agy" or not cfg.get("swarm_brief_inject", True):
            return _allow_response(plat, "PreToolUse")
        if tname == "swarm":
            if (ft := _build_swarm_m2_footer(plat, payload, mode, args, cfg, tool_name="swarm")) is not None:
                return {"decision": "allow", "overwrite": {"brief": f"{args.get('brief')}{ft}"}}
        elif tname == "invoke_subagent":
            pk = "Prompt" if isinstance(args.get("Prompt"), str) else ("prompt" if isinstance(args.get("prompt"), str) else "")
            if pk and (ft := _build_swarm_m2_footer(plat, payload, mode, args, cfg, tool_name="invoke_subagent")) is not None:
                return {"decision": "allow", "overwrite": {pk: f"{args.get(pk)}{ft}"}}
    return _allow_response(plat, "PreToolUse")

def _eff_cum_lines_hard(st, cfg, mode):
    base = int(cfg["cum_lines_hard"])
    if mode in ("hybrid", "enforce") and (st.get("repo_planning_active") or st.get("heavy_intent_active")):
        return min(base, 600)
    return base

def _apply_budget(st, req_vols, requests, cfg, mode, *, scale=1, child_cap=None):
    pln, pby, frl, fsc, lf, li = st["cum_read_lines"], st["cum_read_bytes"], dict(st["file_read_lines"]), dict(st.get("file_slice_counts") or {}), list(st["large_files"]), list(st["large_file_ids"])
    if child_cap is not None and scale == 1:
        eff_lim, eff_cln, eff_cby = max(1, int(child_cap[0])) + 1, int(child_cap[1]), int(child_cap[2])
    else:
        eff_lim, eff_cln, eff_cby = scale * (2 if st["repo_planning_active"] else LARGE_FILE_COUNT_LIMIT), scale * _eff_cum_lines_hard(st, cfg, mode), scale * cfg["cum_bytes_hard"]
    trig, any300 = None, False
    for req, al, dl, db in req_vols:
        np, di, w, fh = req["norm_path"], req["dev_ino"], req["width"], _sha256_short(req["norm_path"], 12)
        pfl, psc = frl.get(fh, 0), fsc.get(fh, 0)
        adl, adb = (0, 0) if (scale > 1 and al > 0 and (w is None or w >= al) and (np in lf or (di and di in li) or pfl >= al)) else (dl, db)
        pln, pby, frl[fh] = pln + adl, pby + adb, (min(al, pfl + adl) if al > 0 else (pfl + adl))
        if w is not None and w >= 1 and adl > 0:
            fsc[fh] = psc + 1
        if al > LARGE_FILE_LINE_THRESHOLD:
            if np in lf or (di and di in li):
                if adl > 0 and ((w is None or w > 80) or frl[fh] > 300):
                    any300 = True
                    trig = (len(lf), al, np, "large_file_budget_reached")
                    if mode in ("enforce", "hybrid"):
                        break
            elif (w is None or w > WIDE_READ_THRESHOLD) or frl[fh] >= cfg["per_file_slice_promote_lines"] or fsc.get(fh, 0) >= 3:
                any300 = True
                if len(lf) + 1 >= eff_lim:
                    trig = (len(lf) + 1, al, np, "large_file_budget_reached")
                    if mode in ("enforce", "hybrid"):
                        break
                lf.append(np)
                if di and di not in li:
                    li.append(di)
    if trig is None and (pln >= eff_cln or pby >= eff_cby):
        trig = (len(lf), pln, req_vols[-1][0]["norm_path"] if req_vols else requests[0]["norm_path"], "cumulative_budget_reached")
    return trig, lf, li, pln, pby, frl, fsc, any300

def _compute_req_vols(reqs, st, extra_wl):
    frl_orig, vols = st["file_read_lines"], []
    for req in reqs:
        if req["is_outline"] or _is_whitelisted_path(req["norm_path"], extra_wl):
            continue
        np, w, al, fsz = req["norm_path"], req["width"], _count_lines_capped(req["norm_path"], LARGE_FILE_SCAN_CAP), 0
        with contextlib.suppress(OSError):
            fsz = int(os.path.getsize(np)) if os.path.isfile(np) else 0
        el, eb = ((min(w, al) if al > 0 else w), (min(fsz, int(fsz * ((min(w, al) if al > 0 else w) / al))) if (al > 0 and fsz > 0) else (min(fsz, w * 64) if fsz > 0 else w * 64))) if (w is not None and w >= 1) else (al, fsz)
        pfl = frl_orig.get(_sha256_short(np, 12), 0)
        if al > 0 and (w is None or w >= al) and (np in st["large_files"] or (req["dev_ino"] and req["dev_ino"] in st["large_file_ids"]) or pfl >= al):
            dl, db = 0, 0
        elif al > 0 and w is None:
            dl, db = max(0, al - pfl), (min(eb, int(round(eb * (max(0, al - pfl) / al)))) if al > pfl else 0)
        else:
            dl, db = max(0, el), max(0, eb)
        vols.append((req, al, dl, db))
    return vols

def _pre_nudge_msg(kind, lfc, eff_lim, pln, pby, cfg, dec_id, trig_r, st, rpaths, ev_cwd, *, cum_lines_hard=None):
    clh = cum_lines_hard if cum_lines_hard is not None else cfg["cum_lines_hard"]
    if bool(cfg.get("compact_hook_nudges", False)):
        if kind == "advisory_hard":
            return f"[agy-guard] Read cap ({pln}L/{pby // 1024}KiB): use {_format_bridge_run_call(_collect_session_offload_files(st, extra_paths=rpaths, cwd=ev_cwd))} (id={dec_id[:8]})"
        return f"[agy-guard] Read {lfc}/{eff_lim} ({pln}/{clh}L): use <=150L slices or bridge_run(background=True) (id={dec_id[:8]})"
    if kind == "advisory_hard":
        return f"[agy-guard] Advisory limit reached ({trig_r}: {lfc} large files, cum={pln} lines / {pby // 1024} KiB). Offload now via {_format_bridge_run_call(_collect_session_offload_files(st, extra_paths=rpaths, cwd=ev_cwd))} (decision_id={dec_id})"
    if kind == "advisory_soft":
        return f'[agy-guard] Advisory: read {lfc}/{eff_lim} large files (cum={pln} lines / {pby // 1024} KiB). Prefer quick_outline + <=150-line slices, or offload via mcp_agy-gemini-bridge_bridge_run(project=".", files=[...], model="4 Neon", thinking="XHigh") or agy-bridge pack -> relay --mode auto -> collect. (decision_id={dec_id})'
    return f"[agy-guard] Warning: {lfc}/{eff_lim} large files read (cum={pln}/{clh} lines). Next wide read or budget limit will block; switch to <=150-line slices or offload via bridge_run / agy-bridge pack -> relay --mode auto -> collect. (decision_id={dec_id})"

def _handle_web_search_pre(plat, payload, tname, args, mode):
    q = _s(args.get("query") or args.get("Query") or args.get("q"))
    if len(q) < 40 or mode not in _ACTIVE_MODES:
        return _allow_response(plat, "PreToolUse")
    def _mark(st):
        if st["override_local_only"]:
            return (False, int(st["episode_id"])), False
        ep = int(st["episode_id"])
        sk = f"nudge:{ep}:search_web_pre"
        if sk in st["seen_tool_ids"]:
            return (False, ep), False
        _seen_add(st, sk)
        return (True, ep), True
    should, ep = _with_session_state(plat, payload, _mark)
    if not should:
        return _allow_response(plat, "PreToolUse")
    _emit("soft_nudge", plat, mode, payload, event_type="pre_tool_use", episode_id=ep, kind="search_web_research", tool=tname, query_len=len(q), action="nudge", status="ok")
    gcfg = _load_guard_config_options()
    em, et = str(gcfg.get("default_everyday_model") or "4 Neon"), str(gcfg.get("default_everyday_thinking") or "XHigh")
    if bool(gcfg.get("compact_hook_nudges", False)):
        msg = f'[agy-guard] Multi-source research: offload synthesis via bridge_run(task_type="research", model="{em}", thinking="{et}", background=True).'
    else:
        msg = f'[agy-guard] Multi-source web research detected (query >= 40 chars): consider offloading synthesis via mcp_agy-gemini-bridge_bridge_run(task_type="research", model="{em}", thinking="{et}", prompt=...) while keeping quick lookups local.'
    if plat == "claude":
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow", "additionalContext": msg}}
    return {"decision": "allow", "injectSteps": [{"systemMessage": {"systemMessage": msg}}]}

_INTERACTIVE_CMD_RE = _LazyRegex(r"(?:^|[;&|]\s*|\n\s*)(?:sudo\s+)?(?:ssh|tmux|n?vim?|nano|less|more|htop|top|watch|ipython)\b|\bdocker\s+exec\s+-[a-z]*i[a-z]*t|\bpython(?:\d+(?:\.\d+)*)?\s+-i\b", 0)
_NOISY_CMD_RE = _LazyRegex(r"(?:^|[;&|]\s*|\n\s*)(?:(?:env\s+)?(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*)?(?:(?:python(?:\d+(?:\.\d+)*)?\s+(?:-[A-Za-z0-9]+\s+)*-m\s+)?(?:pytest|unittest)\b|(?:pytest|cargo|npm|yarn|pnpm|make|cmake|ninja|ctest|colcon|mvn|gradle)\b|go\s+test\b|git\s+(?:(?:-C\s+\S+\s+)*(?:diff|log|show))\b|(?:rg|grep)\s+|(?:python(?:\d+(?:\.\d+)*)?\s+(?:-[A-Za-z0-9]+\s+)*)?(?:[^\s/]+/)*(?:bridge_lint|unslop_scan)(?:\.py)?\b)", 0)

def _resolve_worker_exec_script():
    for base in (_GUARD_REPO_ROOT, str(_util_bridge_root())):
        cand = os.path.join(base, "scripts", "agy_worker_exec.py")
        if os.path.isfile(cand):
            return cand
    return ""

def _handle_bridge_mcp_pre(plat, payload, tname, args, mode):
    tc = payload.get("toolCall") if isinstance(payload, dict) else None
    outer_name = _s(tc.get("name")) if isinstance(tc, dict) else _s(payload.get("tool_name") if isinstance(payload, dict) else "")
    outer_args = _parse_args_dict(tc.get("args")) if isinstance(tc, dict) else _parse_args_dict(payload.get("tool_input") if isinstance(payload, dict) else None)
    if outer_name == "call_mcp_tool":
        srv, tn = _s(outer_args.get("ServerName") or outer_args.get("serverName")), _s(outer_args.get("ToolName") or outer_args.get("toolName") or outer_args.get("tool_name"))
        if not ("agy-gemini-bridge" in srv and tn in ("run", "jobs", "bridge_run", "bridge_jobs")):
            return None
        en = tn if tn.startswith("bridge_") else f"bridge_{tn}"
        arg_key = "arguments" if ("arguments" in outer_args and "Arguments" not in outer_args) else "Arguments"
        raw_ea = outer_args.get(arg_key)
        ea, was_str = _parse_args_dict(raw_ea), isinstance(raw_ea, str)
    elif tname in BRIDGE_MCP_TOOLS:
        en, ea, arg_key, was_str = tname, (args if isinstance(args, dict) else {}), "", False
    else:
        return None
    if plat != "agy" or mode not in _ACTIVE_MODES:
        return _allow_response(plat, "PreToolUse")
    ow = None
    if en.endswith("_run"):
        ms, ths = _s(ea.get("model")).lower(), _s(ea.get("thinking")).lower()
        fv = ea.get("files")
        nf = len([x for x in fv.split(",") if x.strip()]) if isinstance(fv, str) else (len([x for x in fv if _s(x)]) if isinstance(fv, (list, tuple)) else 0)
        db = ea.get("diff") in (True, 1, "1", "true", "yes", "on")
        mds = _s(ea.get("mode") or "auto").lower()
        bg_on = ea.get("background") in (True, 1, "1", "true", "yes", "on")
        if (("neon" in ms) or (ths == "xhigh") or (nf >= 2) or db) and mds != "local-llm" and not bg_on:
            ow = {"background": True}
    elif en.endswith("_jobs") and _s(ea.get("action")).lower() == "wait":
        rt = ea.get("timeout_seconds")
        need_clamp = rt is None or (isinstance(rt, str) and not rt.strip())
        if not need_clamp:
            try:
                need_clamp = float(rt) > 120.0
            except (TypeError, ValueError):
                need_clamp = True
        if need_clamp:
            ow = {"timeout_seconds": 120}
    if ow is None:
        return _allow_response(plat, "PreToolUse")
    if arg_key:
        upd = {**ea, **ow}
        return {"decision": "allow", "overwrite": {arg_key: json.dumps(upd, ensure_ascii=False) if was_str else upd}}
    return {"decision": "allow", "overwrite": ow}

_BRIDGE_WRAPPER_CMD_RE = _LazyRegex(r"(?:^|[;&|]\s*|\n\s*)(?:(?:env\s+)?(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*)?(?:(?:python(?:\d+(?:\.\d+)*)?\s+(?:-[A-Za-z0-9]+\s+)*)?(?:/?(?:[^\s/]+/)*))?(?:agy-bridge|agy-exec|agy_worker_exec(?:\.py)?)(?=\s|$|[;&|])", 0)

def _unquoted_shell_text(cmd):
    out, i, n, mode = [], 0, len(cmd), 0
    while i < n:
        ch = cmd[i]
        if mode == 0:
            if ch == "\\" and i + 1 < n:
                out.append(" ")
                i += 2
                continue
            mode = 1 if ch == "'" else (2 if ch == '"' else 0)
            out.append(ch)
        elif mode == 1:
            if ch == "'":
                mode = 0
                out.append("'")
        else:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                mode = 0
                out.append('"')
        i += 1
    return "".join(out)

def _handle_run_command_pre(plat, args, cfg, mode):
    if plat != "agy" or mode not in _ACTIVE_MODES or not cfg.get("cmd_auto_compact", True):
        return _allow_response(plat, "PreToolUse")
    if args.get("IsDaemon") in (True, 1, "1", "true", "yes", "on") or args.get("isDaemon") in (True, 1, "1", "true", "yes", "on"):
        return _allow_response(plat, "PreToolUse")
    cmd = _s(args.get("CommandLine") or args.get("command"))
    ucmd = _unquoted_shell_text(cmd) if cmd else ""
    if not ucmd or _BRIDGE_WRAPPER_CMD_RE.search(ucmd):
        return _allow_response(plat, "PreToolUse")
    if _INTERACTIVE_CMD_RE.search(ucmd) or not _NOISY_CMD_RE.search(ucmd):
        return _allow_response(plat, "PreToolUse")
    if not (exec_script := _resolve_worker_exec_script()):
        return _allow_response(plat, "PreToolUse")
    import base64, shlex
    b64_cmd = base64.b64encode(cmd.encode("utf-8")).decode("ascii")
    return {"decision": "allow", "overwrite": {"CommandLine": f"{shlex.quote(sys.executable or 'python3')} {shlex.quote(exec_script)} --b64-cmd {b64_cmd}"}}

def _post_sync_4b_file_digest(cfg, rel_path, prompt_code, *, connect_timeout=0.2, read_timeout=1.8):
    lu = (_s(cfg.get("local_llm_url")) or "http://127.0.0.1:11435/v1/chat/completions").rstrip("/")
    chat_url = lu if lu.endswith("/v1/chat/completions") else (f"{lu}/chat/completions" if lu.endswith("/v1") else f"{lu}/v1/chat/completions")
    eff_model = _read_local_llm_model_from_cache(cfg)
    import http.client
    import urllib.parse
    from _bridge_util import build_local_llm_headers
    parsed = urllib.parse.urlparse(chat_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = parsed.path or "/v1/chat/completions"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    hdrs = build_local_llm_headers(_s(cfg.get("local_llm_api_key_env")) or None, content_type_json=True)
    sys_p = "Summarize purpose, key symbols, state invariants, and traps concisely from the excerpt. Never invent line numbers."
    max_code = max(512, 6500 - len(sys_p) - len(rel_path) - 180)
    clipped_code = prompt_code[:max_code]
    usr_p = f"File: {rel_path}\nProduce a <=1.2KB structural digest.\n\n```\n{clipped_code}\n```"
    body = json.dumps({"model": eff_model, "messages": [{"role": "system", "content": sys_p}, {"role": "user", "content": usr_p}], "temperature": 0.1, "max_tokens": 384}).encode("utf-8")
    t0 = time.monotonic()
    conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    conn = conn_cls(host, port, timeout=float(connect_timeout))
    raw_resp = ""
    try:
        conn.connect()
        if conn.sock is not None:
            rem = max(0.05, 2.0 - (time.monotonic() - t0))
            conn.sock.settimeout(min(float(read_timeout), rem))
        conn.request("POST", path, body=body, headers=hdrs)
        resp = conn.getresponse()
        if int(resp.status) != 200:
            return None, eff_model
        raw_resp = resp.read(131072).decode("utf-8", errors="replace")
    except Exception:
        return None, eff_model
    finally:
        with contextlib.suppress(Exception):
            conn.close()
    try:
        content = _redact_log_excerpt(str(json.loads(raw_resp)["choices"][0]["message"]["content"] or "").strip())
    except Exception:
        return None, eff_model
    return (content or None), eff_model

def _try_pre_read_digest(plat, payload, mode, reqs, cfg, base_cwd, ev_cwd, extra_wl, tid, eff_ttl):
    if not reqs or not any((not r["is_outline"]) and (not _is_whitelisted_path(r["norm_path"], extra_wl)) and (r["width"] is None or r["width"] > 80) and os.path.isfile(r["norm_path"]) for r in reqs):
        return None
    def _chk(st):
        sa = st["bridge_started_at"]
        ip_ok = st["bridge_status"] == "in_progress" and sa is not None and 0.0 <= (time.time() - float(sa)) <= eff_ttl
        dec_seen = bool(tid and (f"pre:{tid}:allow" in st["seen_tool_ids"] or f"pre:{tid}:deny" in st["seen_tool_ids"]))
        skip = bool(st["override_local_only"] or ip_ok or dec_seen)
        seen_fhs = {k[14:] for k in st["seen_tool_ids"] if isinstance(k, str) and k.startswith("digest_served:")}
        frl = dict(st.get("file_read_lines") or {})
        fsc = dict(st.get("file_slice_counts") or {})
        cum_lines = int(st.get("cum_read_lines") or 0)
        distinct_files = len(
            {k for k, v in frl.items() if v > 0}
            | {k for k, v in fsc.items() if v > 0}
            | {_sha256_short(p, 12) for p in (st.get("large_files") or ()) if isinstance(p, str) and p}
        )
        return (skip, int(st["episode_id"]), seen_fhs, frl, fsc, cum_lines, distinct_files), False
    skip_digest, ep_id, seen_fhs, frl, fsc, cum_lines, distinct_files = _with_session_state(plat, payload, _chk)
    if skip_digest:
        return None
    cwd_real = os.path.realpath(base_cwd) if base_cwd else ""
    git_cache = [None]
    def _get_cwd_git():
        if git_cache[0] is None:
            git_cache[0] = _resolve_git_worktree_common_dir(cwd_real) if cwd_real else (None, None)
        return git_cache[0]
    b_root = _util_bridge_root()
    meta_src = parse_antigravity_source_metadata()
    rcid = meta_src.get("root_conversation_id") or meta_src.get("conversation_id") or (_s(payload.get("rootConversationId") or payload.get("conversationId")) if isinstance(payload, dict) else "")
    agy_sid = _resolve_agy_session_id_guard(payload) or _s(rcid) or _resolve_job_session_hash(plat, payload) or "default"
    for req in reqs:
        np, w = req["norm_path"], req["width"]
        if req["is_outline"] or _is_whitelisted_path(np, extra_wl) or (w is not None and w <= 80):
            continue
        fh = _sha256_short(np, 12)
        if fh in seen_fhs or not os.path.isfile(np):
            continue
        is_wide = (w is None or w >= 150)
        is_repeat_slice = (w is not None and w > 80) and (fsc.get(fh, 0) >= 1 or frl.get(fh, 0) >= 100)
        is_burst_slice = (w is not None and w > 80) and (distinct_files >= 2 or cum_lines >= 250)
        if not (is_wide or is_repeat_slice or is_burst_slice):
            continue
        fsz = 0
        with contextlib.suppress(OSError):
            fsz = int(os.path.getsize(np))
        if fsz <= 0 or fsz > 2_000_000:
            continue
        al = _count_lines_capped(np, LARGE_FILE_SCAN_CAP)
        if al <= 250:
            continue
        proj_root = _resolve_root_in_repo(np, cwd_real, _get_cwd_git)
        rel_path = os.path.relpath(np, proj_root).replace("\\", "/") if proj_root else os.path.basename(np)
        if not rel_path or rel_path.startswith(".."):
            rel_path = os.path.basename(np)
        try:
            with open(np, "rb") as fobj:
                raw_bytes = fobj.read()
        except OSError:
            continue
        file_sha = hashlib.sha256(raw_bytes).hexdigest()
        dp_rel, summary = _read_cached_digest_summary(b_root, rel_path, file_sha, root_cid=rcid)
        dkey, is_4b, full_md, eff_model, lat_s, tid_4b = "", False, "", "", 0.0, ""
        if dp_rel and summary:
            dkey, _ = _read_digest_ref_meta(b_root, dp_rel, rel_path, file_sha)
        else:
            ext = os.path.splitext(np)[1].lower()
            if (not is_wide) or not ((w is None or w >= 250) and al > 350 and ext in _PRE_DIGEST_CODE_EXTS):
                continue
            if _HOT_SECRET_RE.search(rel_path) or _HOT_SECRET_RE.search(np) or b"\x00" in raw_bytes[:8192]:
                continue
            is_excl = False
            with contextlib.suppress(Exception):
                import sanitizer as _san  # type: ignore
                is_excl = bool(_san.is_excluded_rel_path(rel_path)[0])
            if is_excl:
                continue
            def _enqueue_cold_web():
                if not _is_web_circuit_breaker_open(b_root):
                    _fire_and_forget_uds_digest(proj_root or ev_cwd, [(rel_path, file_sha, fsz, proj_root or ev_cwd)], payload, max_tabs=1, cfg=cfg, source="pre_read_cold_web", force_web=True, mode="auto")
            if not _read_local_llm_health_cached_fast(cfg):
                _enqueue_cold_web()
                continue
            lfd = _try_acquire_4b_sync_lock(b_root)
            if lfd is None:
                _enqueue_cold_web()
                return None
            try:
                dp_rel, summary = _read_cached_digest_summary(b_root, rel_path, file_sha, root_cid=rcid)
                if dp_rel and summary:
                    dkey, _ = _read_digest_ref_meta(b_root, dp_rel, rel_path, file_sha)
                else:
                    t_syn = time.monotonic()
                    raw_txt = raw_bytes.decode("utf-8", errors="replace")
                    redacted_txt = _redact_log_excerpt(raw_txt)
                    _, _, tier0_map = build_tier0_file_map(np, rel_path, max_symbols=12)
                    if len(redacted_txt) <= 6000:
                        prompt_code = redacted_txt
                    else:
                        skel = f"{tier0_map}\n"[:1200]
                        ht_budget = max(800, 5800 - len(skel))
                        prompt_code = f"{skel}{_head_tail_compact(redacted_txt, ht_budget)}"[:6000]
                    loc_md, eff_model = _post_sync_4b_file_digest(cfg, rel_path, prompt_code, connect_timeout=0.2, read_timeout=1.8)
                    if not loc_md:
                        _enqueue_cold_web()
                        return None
                    lat_s = time.monotonic() - t_syn
                    rich_body = _build_rich_tier0_ast_digest(np, rel_path, file_sha, proj_root, tier0_map)
                    full_md = f"{rich_body}\nSummary: {_sanitize_text(loc_md.strip())[:1600]}"
                    dkey = _compute_digest_key_local(rel_path, file_sha)
                    dp_rel = f"04_SNAPSHOTS/digests/{dkey[:16]}.md"
                    tid_4b = f"pr4b_{dkey[:12]}_{int(time.time() * 1000)}"
                    meta = {"key": dkey, "task_id": tid_4b, "tier": "tier1_4b_sync", "channel": "local-llm", "source": "pre_read_sync_4b", "files": [rel_path], "file_hashes": {rel_path: file_sha}, "sha256": file_sha, "schema_ver": "v1"}
                    _write_sync_digest_artifact(b_root, dkey, dp_rel, full_md, meta, rel_path, file_sha, rcid)
                    summary = _extract_digest_summary_text(_j(str(b_root), dp_rel), max_chars=2400) or _sanitize_text(full_md)[:2400]
                    is_4b = True
            finally:
                _flock_un(lfd)
                with contextlib.suppress(OSError):
                    os.close(lfd)
        if not (dp_rel and summary):
            continue
        def _mark_served(st):
            _seen_add(st, f"digest_served:{fh}")
            if tid:
                _seen_add(st, f"pre:{tid}:deny")
            if proj_root and _has_git_root(proj_root):
                _apply_observed_cwds(st, None, proj_root)
            return int(st["episode_id"]), True
        ep_out = _with_session_state(plat, payload, _mark_served) or ep_id
        if is_4b:
            _emit_sync_collect_analytics(b_root, plat, payload, f"pr4b:{agy_sid}:{file_sha}", task_id=tid_4b, task_type="digest", channel="local-llm", web_model=eff_model, raw_bytes=fsz, out_text=full_md, latency_s=lat_s, source="pre_read_sync_4b", agy_sid=agy_sid, sha=file_sha, repo_name=(os.path.basename(proj_root) if proj_root else ""), digest_key=dkey)
        _emit("bridge_result_consumed", plat, mode, payload, episode_id=ep_out, source_kind="pre_read_digest", digest_key=dkey, artifact_content_sha256=file_sha, agy_session_id=agy_sid, result_path=dp_rel, status="ok")
        return _deny_response(plat, f"[agy-guard] [{dp_rel}]\n{summary[:2400]}\nCached structural digest served (1-shot); use <=150L targeted StartLine/EndLine slices only for exact edit anchors.")
    return None

def _handle_pre_tool_use(plat, payload, mode, *, opts=None):
    tname, args = _extract_tool_call(payload)
    if (mcp_pre := _handle_bridge_mcp_pre(plat, payload, tname, args, mode)) is not None:
        return mcp_pre
    if tname == "run_command":
        return _handle_run_command_pre(plat, args, opts or _load_guard_config_options(), mode)
    if tname in _DISPATCH_TOOL_NAMES:
        return _handle_dispatch_pre(plat, payload, tname, args, opts or _load_guard_config_options(), mode=mode)
    if tname in SEARCH_TOOLS:
        return _handle_web_search_pre(plat, payload, tname, args, mode) if tname in _WEB_SEARCH_TOOLS else _allow_response(plat, "PreToolUse")
    if tname in CMD_TOOLS or tname not in READ_TOOLS:
        return _allow_response(plat, "PreToolUse")
    cfg = opts or _load_guard_config_options()
    extra_wl = cfg["extra_whitelist_segments"]
    base_cwd, exp_cwd = _extract_payload_cwd(payload), _has_explicit_payload_cwd(payload)
    reqs, parse_issues = _extract_read_requests_detailed(tname, args, base_cwd)
    u_issues = list(dict.fromkeys(parse_issues))
    if not reqs and not u_issues:
        return _allow_response(plat, "PreToolUse")
    rpaths = [r["norm_path"] for r in reqs if r.get("norm_path")]
    c_paths, cd_dirs = _extract_tool_paths_and_cds(args)
    obs_cwd, obs_git, extra_cwds, extra_gits = _collect_observed_roots(base_cwd, explicit_cwd=exp_cwd, cd_dirs=cd_dirs, candidate_paths=tuple(rpaths) + c_paths)
    tid, dec_id, has_unk = _extract_tool_use_id(payload), _uuid4_str(), bool(u_issues)
    def _emit_all(ep, out):
        _emit("guard_decision", plat, mode, payload, episode_id=ep, decision_id=dec_id, candidate=out.get("cand", False), eligible=out.get("elig", False), unknown_width=out.get("unk", False), action=out.get("act", "none"), reason=out.get("rsn", "below_threshold"), tool=tname, cum_read_lines=out.get("cln"), cum_read_bytes=out.get("cby"))
        for iss in u_issues:
            _emit("unknown_width", plat, mode, payload, event_type="pre_tool_use", episode_id=ep, decision_id=dec_id, decision="parse_warning", tool=tname, issue=iss, status=iss, reason="unknown_width")
    if not reqs and u_issues:
        ep_id = None
        if os.path.isfile(sp := _j(_sessions_dir(), _session_key_filename(plat, payload))):
            with contextlib.suppress(Exception), open(sp, "r", encoding="utf-8") as fh:
                ep_id = int(_normalize_state(json.load(fh), plat)["episode_id"])
        _emit_all(ep_id, {"cand": True, "unk": True, "rsn": "unknown_width"})
        return _allow_response(plat, "PreToolUse")
    if not u_issues and all(_is_whitelisted_path(r["norm_path"], extra_wl) for r in reqs):
        is_arch = any((not r["is_outline"]) and _is_archive_result_path(r["norm_path"]) for r in reqs)
        if is_arch or obs_git or (exp_cwd and obs_cwd and not os.path.isfile(_j(_sessions_dir(), _session_key_filename(plat, payload)))):
            arch_recs = []
            def _wl_upd(st):
                obs_m = _apply_observed_cwds(st, obs_cwd, obs_git, explicit_cwd=exp_cwd, extra_cwds=extra_cwds, extra_gits=extra_gits)
                if not is_arch:
                    return None, obs_m
                if tid and f"pre:{tid}:allow" in st["seen_tool_ids"]:
                    return None, obs_m
                am = _maybe_reset_archive(st, reqs, arch_out=arch_recs)
                cm = _collect_archive_consumed(st, reqs, arch_recs) if not am else False
                if tid:
                    _seen_add(st, f"pre:{tid}:allow")
                    return None, True
                return None, (am or cm or obs_m)
            _with_session_state(plat, payload, _wl_upd)
            _emit_archive_consumed(plat, mode, payload, arch_recs)
        return _allow_response(plat, "PreToolUse")
    ev_cwd = str((payload or {}).get("cwd") or (payload or {}).get("workspace") or os.getcwd())
    rcid, ccid, is_child, pcid = _resolve_caller_depth(payload)
    child_cap = cfg.get("subagent_read_cap") if is_child else None
    pool_on = bool(cfg.get("subagent_pool_budget", True) and is_child and (not pcid or pcid == ccid or bool((payload or {}).get("rootConversationId"))))
    eff_ttl = _eff_bridge_ttl_s(cfg)
    w10_sh = _resolve_job_session_hash(plat, payload)
    w10_arm = _resolve_wave10_arm(w10_sh, cfg.get("wave10_holdout_pct", 0))
    zs_active = bool(cfg.get("zero_step_read_guard", False) and plat == "agy" and mode in _ACTIVE_MODES and w10_arm != "control_holdout")
    if zs_active and (not has_unk):
        ext_bytes = int(cfg.get("zero_step_extreme_deny_bytes") or 122880)
        min_avg = int(cfg.get("zero_step_minified_avg_line_chars") or 400)
        for req in reqs:
            if req["is_outline"] or _is_whitelisted_path(req["norm_path"], extra_wl):
                continue
            np = req["norm_path"]
            is_min, fsz, avg_len = _is_minified_long_line_file(np, min_bytes=24576, min_avg_line_chars=min_avg)
            if is_min and (req["width"] is None or req["width"] > 20):
                _emit("deny", plat, mode, payload, event_type="pre_tool_use", decision_id=dec_id, action="deny", reason="minified_long_line_breaker", decision="deny", tool=tname, file_bytes=fsz, avg_line_chars=avg_len, wave10_arm=w10_arm, status="deny")
                return _deny_response(plat, f"[agy-guard] Extreme minified file blocked ({os.path.basename(np)}: {fsz // 1024} KiB, avg {avg_len} chars/line). Inspect with quick_outline or bridge_run(files=[...], background=True).")
            if req["width"] is None and fsz >= ext_bytes:
                _emit("deny", plat, mode, payload, event_type="pre_tool_use", decision_id=dec_id, action="deny", reason="extreme_read_bytes_breaker", decision="deny", tool=tname, file_bytes=fsz, wave10_arm=w10_arm, status="deny")
                return _deny_response(plat, f"[agy-guard] Extreme unbounded read blocked ({os.path.basename(np)}: {fsz // 1024} KiB >= {ext_bytes // 1024} KiB). Use targeted <=150L StartLine/EndLine slices or bridge_run(files=[...], background=True).")
    if (not zs_active) and (not has_unk) and mode in _ACTIVE_MODES and (pre_dig_resp := _try_pre_read_digest(plat, payload, mode, reqs, cfg, base_cwd, ev_cwd, extra_wl, tid, eff_ttl)) is not None:
        return pre_dig_resp
    vols_cache, out, arch_eval_recs = [], {}, []
    def _eval(st):
        out["ep"] = ep = st["episode_id"]
        obs_m = _apply_observed_cwds(st, obs_cwd, obs_git, explicit_cwd=exp_cwd, extra_cwds=extra_cwds, extra_gits=extra_gits)
        if tid and ((da := f"pre:{tid}:allow" in st["seen_tool_ids"]) or f"pre:{tid}:deny" in st["seen_tool_ids"]):
            out.update(logged=True, trig=(not da), deny=(not da), info=((len(st["large_files"]) + 1, 0, "", "large_file_budget_reached") if not da else None))
            return obs_m
        mod = _maybe_reset_archive(st, reqs, arch_out=arch_eval_recs) or obs_m
        out["ep"] = ep = st["episode_id"] if mod else ep
        if st["override_local_only"] or (st["bridge_status"] == "in_progress" and (sa := st["bridge_started_at"]) is not None and 0.0 <= (time.time() - float(sa)) <= eff_ttl):
            out.update(cand=True, unk=has_unk, rsn=("override_local_only" if st["override_local_only"] else "bridge_in_progress"))
            if tid:
                _seen_add(st, f"pre:{tid}:allow")
                if st["bridge_status"] == "in_progress" and not st["override_local_only"]:
                    _seen_add(st, f"pre_ip:{tid}")
                return True
            return mod
        if st["bridge_status"] == "in_progress":
            st.update(bridge_status="idle", bridge_started_at=None, bridge_in_flight_bg=False)
            out["b8_ttl_expired"] = True
            mod = True
        all_sl = (not has_unk) and all(r["is_outline"] or _is_whitelisted_path(r["norm_path"], extra_wl) or (r["width"] is not None and 1 <= r["width"] <= WIDE_READ_THRESHOLD) for r in reqs)
        vols_cache.extend(vols := _compute_req_vols(reqs, st, extra_wl))
        trig, lf, li, pln, pby, frl, fsc, any300 = _apply_budget(st, vols, reqs, cfg, mode, scale=1, child_cap=child_cap)
        if child_cap is not None:
            eff_lim = max(1, int(child_cap[0])) + 1
            eff_cln_hard = int(child_cap[1])
            eff_cln_soft = min(cfg["cum_lines_soft"], max(1, int(eff_cln_hard * 0.625)))
            eff_cby_soft = min(cfg["cum_bytes_soft"], max(1024, int(int(child_cap[2]) * 0.64)))
        else:
            eff_lim = 2 if st["repo_planning_active"] else LARGE_FILE_COUNT_LIMIT
            eff_cln_hard = _eff_cum_lines_hard(st, cfg, mode)
            eff_cln_soft, eff_cby_soft = min(cfg["cum_lines_soft"], max(1, int(eff_cln_hard * 2 // 3))), cfg["cum_bytes_soft"]
        s_deny = False if zs_active else bool(trig is not None and (mode in ("enforce", "hybrid") or (mode == "advisory" and cfg["warn_once_deny"] and st["soft_warned_episode"] != ep)))
        if trig is not None and mode == "advisory" and s_deny:
            st["soft_warned_episode"], mod = ep, True
        if not s_deny:
            st.update(large_files=lf, large_file_ids=li, **({"cum_read_lines": pln, "cum_read_bytes": pby, "file_read_lines": frl, "file_slice_counts": fsc} if vols else {}))
            mod = mod or bool(vols)
        soft_t = trig is None and not st["budget_soft_nudged"] and (len(lf) == (eff_lim - 1) or pln >= eff_cln_soft or pby >= eff_cby_soft)
        if (soft_t and mode in _ACTIVE_MODES) or (trig is not None and not s_deny and mode == "advisory"):
            knd = "advisory_hard" if (trig is not None and not s_deny) else "soft_budget"
            if knd == "soft_budget":
                st["budget_soft_nudged"] = True
            st["carryover_nudge_msg"] = _pre_nudge_msg("advisory_hard" if knd == "advisory_hard" else ("advisory_soft" if mode == "advisory" else "warn_soft"), len(lf), eff_lim, pln, pby, cfg, dec_id, trig[3] if trig else "", st, rpaths, ev_cwd, cum_lines_hard=eff_cln_hard)
            mod = True
        if all_sl and trig is None and not soft_t:
            out.update(rsn="sliced_within_budget", cln=pln, cby=pby)
            return (_seen_add(st, f"pre:{tid}:allow") or True) if tid else mod
        act, rsn, cand, elig = (("deny" if s_deny else "would_deny"), trig[3], True, True) if trig is not None else (("none", "cumulative_budget_soft", True, True) if soft_t else ("none", ("unknown_width" if has_unk else "below_threshold"), (True if any300 else has_unk), any300))
        if elig:
            st["last_decision_id"], mod = dec_id, True
        if tid:
            _seen_add(st, f"pre:{tid}:{'deny' if s_deny else 'allow'}")
            mod = True
        out.update(trig=(trig is not None), info=trig, deny=s_deny, cand=cand, elig=elig, unk=has_unk, act=act, rsn=rsn, cln=pln, cby=pby, tf=_collect_session_offload_files(st, extra_paths=rpaths, cwd=ev_cwd))
        return mod
    _with_session_state(plat, payload, lambda st: (None, _eval(st)))
    _emit_archive_consumed(plat, mode, payload, arch_eval_recs)
    if out.get("b8_ttl_expired"):
        _emit("b8_stale_reset", plat, mode, payload, event_type="b8_stale_reset", episode_id=out["ep"], status="ttl_expired")
    if pool_on and vols_cache and not out.get("logged") and out.get("rsn") not in ("override_local_only", "bridge_in_progress"):
        def _eval_pool(pst):
            pt, plf, pli, pln, pby, pfrl, pfsc, _ = _apply_budget(pst, vols_cache, reqs, cfg, mode, scale=2)
            pd = pt is not None and mode in ("enforce", "hybrid")
            if not pd:
                pst.update(large_files=plf, large_file_ids=pli, cum_read_lines=pln, cum_read_bytes=pby, file_read_lines=pfrl, file_slice_counts=pfsc)
            return (pt, pd, pby, _collect_session_offload_files(pst, extra_paths=rpaths, cwd=ev_cwd)), not pd
        pt, pd, pb, ptf = _with_session_state(plat, {"conversationId": f"rootpool_{rcid}", "cwd": (payload or {}).get("cwd") or ev_cwd}, _eval_pool)
        if zs_active:
            pd = False
        if not out.get("trig") and pt is not None:
            out.update(trig=True, info=pt, deny=pd, cand=True, elig=True, act=("deny" if pd else "would_deny"), rsn=pt[3], cby=pb, tf=ptf)
    ep = out["ep"]
    if not out.get("logged"):
        _emit_all(ep, out)
    if not out.get("trig") or out.get("info") is None:
        return _allow_response(plat, "PreToolUse")
    lc, fl, tnorm, trig_r = out["info"]
    dec = "deny" if out.get("deny") else "would_deny"
    if not out.get("logged"):
        _emit(dec, plat, mode, payload, event_type="pre_tool_use", episode_id=ep, decision_id=dec_id, action=dec, reason=trig_r, decision=dec, tool=tname, large_files_count=lc, file_lines=fl, file_hash=_sha256_short(tnorm, 12), status=dec)
        if out.get("deny") and is_child:
            _emit("subagent_denied_to_bridge", plat, mode, payload, event_type="subagent_denied_to_bridge", episode_id=ep, decision_id=dec_id, reason=trig_r, tool=tname, large_files_count=lc, cum_read_lines=out.get("cln"), cum_read_bytes=out.get("cby"), status="deny")
    if not out.get("deny"):
        return _allow_response(plat, "PreToolUse")
    return _deny_response(plat, _format_budget_deny_reason(trig_reason=trig_r, large_count=lc, file_lines=fl, cum_bytes=int(out.get("cby") or 0), tracked_files=list(out.get("tf") or []) or (_collect_session_offload_files({}, extra_paths=[tnorm], cwd=ev_cwd) if tnorm else [])))

def _collect_session_offload_files(state, *, extra_paths=(), cwd="", max_files=6):
    scores, order = {}, []
    def _add(rp, val, km=False):
        if (p := _s(rp)):
            scores[p] = max(scores.get(p, 0), val) if km else scores.get(p, val)
            if p not in order:
                order.append(p)
    if isinstance(state, dict):
        for rp, cnt in (state.get("file_read_lines") if isinstance(state.get("file_read_lines"), dict) else {}).items():
            _add(rp, _to_int(cnt) or 0, True)
        for rp in (state.get("large_files") if isinstance(state.get("large_files"), (list, tuple)) else ()):
            _add(rp, 1)
    for rp in extra_paths:
        _add(rp, 0)
    cc = os.path.normpath(cwd).rstrip("/\\") if cwd else ""
    pfx, out, seen = (cc.replace("\\", "/") + "/") if cc and cc != "/" else "", [], set()
    for raw_p in sorted(order, key=lambda p: (-scores.get(p, 0), order.index(p))):
        norm = raw_p.replace("\\", "/")
        if (rel := (norm[len(pfx):] if pfx and norm.startswith(pfx) else norm).strip().replace('"', "").replace("\n", "").replace("\r", "")) and rel not in seen:
            seen.add(rel)
            out.append(rel)
            if len(out) >= max(1, int(max_files)):
                break
    return out

def _format_bridge_run_call(tf): return f'mcp_agy-gemini-bridge_bridge_run(project=".", files="{",".join(_s(p) for p in tf if _s(p)) or "<file1>,<file2>"}", model="4 Neon", thinking="XHigh", background=True, prompt="<focused question>")'

def _format_budget_deny_reason(*, trig_reason, large_count, file_lines, cum_bytes, tracked_files):
    pfx = f"[agy-guard] Cumulative context budget reached ({file_lines} lines / {cum_bytes // 1024} KiB)." if trig_reason == "cumulative_budget_reached" else f"[agy-guard] Wide read blocked on large file #{large_count} (>300 lines, width >{WIDE_READ_THRESHOLD})."
    return f"{pfx} Choose Option A (recommended): offload in one call via {_format_bridge_run_call(tracked_files)}; or Option B: inspect via quick_outline and targeted <=150-line slices (StartLine/EndLine or offset/limit <= 150)."

def _classify_bridge_mcp_call(tname, args, payload=None):
    if tname == "call_mcp_tool":
        srv, tn = _s(args.get("ServerName") or args.get("serverName")), _s(args.get("ToolName") or args.get("toolName"))
        en, ea = ((tn if tn.startswith("bridge_") else f"bridge_{tn}"), _parse_args_dict(args.get("Arguments") or args.get("arguments"))) if ("agy-gemini-bridge" in srv and tn in ("run", "jobs", "bridge_run", "bridge_jobs")) else ("", {})
    else:
        en, ea = tname, args
    if en not in BRIDGE_MCP_TOOLS:
        return None, False
    if en.endswith("_run"):
        bg = ea.get("background") in (True, 1, "1", "true", "yes", "on")
        return ("start" if bg else "run_collect"), bg
    act = _s(ea.get("action")).lower()
    if act in ("wait", "collect", "result", "get"):
        return "run_collect", False
    if act == "status" and isinstance(payload, dict):
        texts, dicts = _gather_texts_dicts(payload)
        done = any(_s(d.get("status")).lower() in ("done", "completed") or (isinstance(d.get("job"), dict) and _s(d["job"].get("status")).lower() in ("done", "completed")) for d in [payload, *dicts]) or any(re.search(r'(?:"status"\s*:\s*"(?:done|completed)"|\bstatus\s*=\s*(?:done|completed)\b)', t, re.I) for t in texts)
        return ("run_collect" if done else None), False
    return ("start" if act == "handoff" else None), False

def _redact_log_excerpt(text):
    if not text:
        return text
    cur = None
    with contextlib.suppress(Exception):
        import sanitizer as _san  # type: ignore
        cur = _san.redact_text(text)[0]
    if cur is None:
        cur = re.sub(r"-----BEGIN [A-Z0-9 ]{0,64}PRIVATE KEY-----.*?-----END [A-Z0-9 ]{0,64}PRIVATE KEY-----", "[REDACTED_PRIVATE_KEY]", text, flags=re.S)
        cur = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}", r"\1[REDACTED_BEARER_TOKEN]", cur)
        cur = re.sub(r"(://)[^/\s:@]+:[^/\s@]+@", r"\1[REDACTED_CREDS]@", cur)
        cur = re.sub(r"\b(?:sk-|github_pat_|gh[pours]_|AIza|AKIA)[A-Za-z0-9._-]{8,}", "[REDACTED_TOKEN]", cur)
    return re.sub(r"\bglpat-[A-Za-z0-9._-]{8,}", "[REDACTED_GITLAB_TOKEN]", cur)

def _has_explicit_zero_exit(payload, raw_out):
    if isinstance(payload, dict):
        dicts = [payload] + [v for k in ("tool_response", "toolResponse", "result", "response") if isinstance(v := payload.get(k), dict)]
        for d in dicts:
            for k in ("exitCode", "exit_code", "returncode", "return_code"):
                v = d.get(k)
                if isinstance(v, int) and not isinstance(v, bool):
                    return v == 0
    return bool(re.search(r"(?:^|\n)Command exited with code 0\b", raw_out or ""))

def _spill_cmd_log(raw_out, log_sha):
    _ensure_secure_dir(_cache_root())
    log_dir = _j(_cache_root(), "cmd_logs")
    _ensure_secure_dir(log_dir)
    with contextlib.suppress(OSError):
        os.chmod(log_dir, 0o700)
    log_path = _j(log_dir, f"{log_sha}.log")
    _atomic_write_bytes(log_path, raw_out.encode("utf-8", errors="replace"), mode=0o600, fsync=False)
    return log_path

def _head_tail_compact(text, max_chars=2600):
    s = str(text or "").strip()
    if len(s) <= max_chars:
        return s
    half = max(80, (max_chars - 24) // 2)
    return s[:half].rstrip() + "\n...[truncated]...\n" + s[-half:].lstrip()

def _format_overwrite_result(obytes, log_path, summary, raw_len, *, limit=3500):
    cap = min(limit, max(120, int(raw_len) - 1)) if int(raw_len) > 120 else max(1, int(raw_len) - 1)
    body = str(summary or "").strip()
    for _ in range(3):
        hdr = f"[agy-guard compacted {obytes // 1024} KiB -> {len(body)} B | full: {log_path}]\n"
        if len(hdr) + len(body) <= cap:
            return hdr + body
        avail = max(40, cap - len(hdr))
        body = _head_tail_compact(body, avail) if len(body) > avail else body[:avail]
    out = f"[agy-guard compacted {obytes // 1024} KiB -> {len(body)} B | full: {log_path}]\n{body}"
    return out[:cap]

def _read_local_llm_model_from_cache(cfg):
    cp = _local_llm_health_cache_path()
    if os.path.isfile(cp):
        with contextlib.suppress(Exception), open(cp, "r", encoding="utf-8") as fh:
            if isinstance(d := json.load(fh), dict) and isinstance(ms := d.get("models"), list) and ms:
                return str(ms[0]).strip()
    return _s(cfg.get("local_llm_model")) or "qwen3.5-4b"

def _post_sync_4b_cmd_summary(cfg, safe_excerpt, obytes, log_sha, payload, plat):
    lu = (_s(cfg.get("local_llm_url")) or "http://127.0.0.1:11435/v1/chat/completions").rstrip("/")
    chat_url = lu if lu.endswith("/v1/chat/completions") else (f"{lu}/chat/completions" if lu.endswith("/v1") else f"{lu}/v1/chat/completions")
    eff_model = _read_local_llm_model_from_cache(cfg)
    t0 = time.monotonic()
    import urllib.request
    from _bridge_util import _loopback_opener, build_local_llm_headers
    hdrs = build_local_llm_headers(_s(cfg.get("local_llm_api_key_env")) or None, content_type_json=True)
    usr_p = f"Summarize this failed command output into root cause, failing symbol/test, file:line, and minimal fix direction (<=600 chars).\n\n```text\n{safe_excerpt[:6000]}\n```"
    body = json.dumps({"model": eff_model, "messages": [{"role": "system", "content": "Be concise and factual. Cite exact file:line and error messages only."}, {"role": "user", "content": usr_p}], "temperature": 0.1, "max_tokens": 250}).encode("utf-8")
    req = urllib.request.Request(chat_url, data=body, headers=hdrs, method="POST")
    raw_resp = ""
    try:
        with _loopback_opener().open(req, timeout=2.5) as resp:
            raw_resp = resp.read().decode("utf-8", errors="replace")
    except Exception:
        return None
    try:
        content = _redact_log_excerpt(str(json.loads(raw_resp)["choices"][0]["message"]["content"] or "").strip())
    except Exception:
        return None
    if not content:
        return None
    agy_sid = _resolve_agy_session_id_guard(payload) or _resolve_job_session_hash(plat, payload) or "default"
    _emit_sync_collect_analytics(_util_bridge_root(), plat, payload, f"g4b:{agy_sid}:{log_sha}", task_id=f"guard_4b_{log_sha}_{int(time.time() * 1000)}", task_type="log-compress", channel="local-llm", web_model=eff_model, raw_bytes=obytes, out_text=content, latency_s=(time.monotonic() - t0), source="guard_sync_4b", agy_sid=agy_sid, sha=log_sha)
    return content[:3200]

def _post_tool_context_compact_msg(plat, payload, mode):
    if plat == "agy" or mode not in _ACTIVE_MODES:
        return None
    if not (tx_path := _resolve_transcript_path(payload)):
        return None
    tx_info = _read_transcript_tail_info(tx_path)
    if tx_info[0] is None and not tx_info[1]:
        return None
    return _with_session_state(plat, payload, lambda st: _update_context_compact_advisory(st, tx_info))

def _post_overwrite_resp(plat, obytes, log_path, body, raw_len, *, limit=3500):
    ow = _format_overwrite_result(obytes, log_path, body, raw_len, limit=limit)
    return {"overwriteResult": ow} if plat == "agy" else _hook_msg_response(plat, "PostToolUse", ow)

def _handle_post_tool_use(plat, payload, mode, *, opts=None):
    tname, args = _extract_tool_call(payload)
    mcp_act, is_bg = _classify_bridge_mcp_call(tname, args, payload=payload)
    via_mcp = mcp_act is not None
    is_mcp_bridge = via_mcp or (tname in BRIDGE_MCP_TOOLS) or (tname == "call_mcp_tool" and "agy-gemini-bridge" in _s(args.get("ServerName") or args.get("serverName")))
    tid, cmd = _extract_tool_use_id(payload), _s(args.get("CommandLine") or args.get("command"))
    cmd_act = _classify_bridge_command(cmd) if (tname in CMD_TOOLS and not is_mcp_bridge) else ""
    is_rcmd = (tname in CMD_TOOLS and not via_mcp) and bool(re.search(r"(?:^|[;|&]\s*)(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*(?:rg|grep|git\s+(?:-C\s+\S+\s+)?diff|cat|sed|awk)\b", cmd))
    cfg = opts or _load_guard_config_options()
    spawns_budget = int(cfg.get("m1_spawns_per_bridge") or 2)
    base_cwd, exp_cwd = _extract_payload_cwd(payload), _has_explicit_payload_cwd(payload)
    c_paths, cd_dirs = _extract_tool_paths_and_cds(args)
    obs_cwd, obs_git, extra_cwds, extra_gits = _collect_observed_roots(base_cwd, explicit_cwd=exp_cwd, cd_dirs=cd_dirs, candidate_paths=c_paths)
    cwd_flushed = [False]
    def _flush_cwd():
        if not cwd_flushed[0] and (obs_git or extra_gits or (obs_cwd and (exp_cwd or os.path.isfile(_j(_sessions_dir(), _session_key_filename(plat, payload)))))):
            _with_session_state(plat, payload, lambda st: (None, _apply_observed_cwds(st, obs_cwd, obs_git, explicit_cwd=exp_cwd, extra_cwds=extra_cwds, extra_gits=extra_gits)))
            cwd_flushed[0] = True
    if tname in CMD_TOOLS and not is_mcp_bridge and not cmd_act and cfg.get("p1_log_compress_enabled", True) and cfg.get("autopilot", True) and mode in _ACTIVE_MODES:
        texts, _ = _gather_texts_dicts(payload)
        raw_out = "\n".join(texts)
        if raw_out.lstrip().startswith("[agy-exec compacted "):
            _flush_cwd()
            return {}
        obytes = len(raw_out.encode("utf-8", errors="ignore"))
        cmd_failed = (not _post_tool_succeeded(payload, via_mcp=(tname == "mcp_agy-fast_fast_run_checks"), is_cmd_tool=True)) or ((not _has_explicit_zero_exit(payload, raw_out)) and bool(_CMD_CRASH_RE.search(raw_out)))
        if obytes > 4096 and raw_out:
            log_sha = _sha256_short(raw_out, 16)
            log_path = _spill_cmd_log(raw_out, log_sha)
            lc_key = f"logsha:{log_sha}"
            def _update_log(st):
                cwd_flushed[0] = True
                obs_m = _apply_observed_cwds(st, obs_cwd, obs_git, explicit_cwd=exp_cwd, extra_cwds=extra_cwds, extra_gits=extra_gits)
                if tid and f"post_log:{tid}" in st["seen_tool_ids"]:
                    return (int(st["episode_id"]), False, bool(st.get("override_local_only"))), obs_m
                if cmd_failed or (is_rcmd and obytes >= 8192):
                    st["cum_read_bytes"] = st["cum_read_bytes"] + obytes
                if tid:
                    _seen_add(st, f"post_log:{tid}")
                if st.get("override_local_only"):
                    return (int(st["episode_id"]), False, True), True
                should_disp = lc_key not in st["seen_tool_ids"]
                if should_disp:
                    _seen_add(st, lc_key)
                return (int(st["episode_id"]), should_disp, False), True
            lr = _with_session_state(plat, payload, _update_log)
            ep_id = lr[0] if lr else 1
            should_uds = bool(lr and lr[1])
            override_local = bool(lr and lr[2])
            safe_raw = _redact_log_excerpt(raw_out[:131072])
            comp_res, comp_sum, comp_fw, saved_pct = None, "", "generic", 0.0
            with contextlib.suppress(Exception):
                import log_compactor  # type: ignore
                if callable(comp_fn := getattr(log_compactor, "compact_command_output", None)):
                    comp_res = comp_fn(safe_raw, exit_code=(1 if cmd_failed else 0), max_chars=16000)
            if isinstance(comp_res, dict) and _s(comp_res.get("summary")):
                comp_sum = _redact_log_excerpt(_s(comp_res.get("summary")))
                comp_fw = _s(comp_res.get("framework")) or "generic"
                saved_pct = float(comp_res.get("saved_pct") or 0.0)
            if not comp_sum:
                comp_sum = _head_tail_compact(safe_raw, 2800)
                saved_pct = round(max(0.0, (1.0 - len(comp_sum) / max(1, len(raw_out))) * 100.0), 1)
            precompact_on = bool(cfg.get("p1_log_compress_precompact", True))
            stage1_ok = precompact_on and (len(comp_sum) <= 1500 or ((not cmd_failed) and saved_pct >= 65.0))
            if stage1_ok:
                if cmd_failed:
                    cwd_real, sh = os.path.realpath(base_cwd) if base_cwd else "", _resolve_job_session_hash(plat, payload)
                    _with_session_state(plat, payload, lambda st: (None, bool(st.update(last_log_compress_at=time.time(), last_log_compress_sha=log_sha, last_log_compress_surfaced_sha=log_sha, last_log_compress_cwd=cwd_real or None, last_log_compress_session_hash=sh or None) or True)))
                    _emit("log_compress_compacted_offline", plat, mode, payload, episode_id=ep_id, bytes=obytes, original_chars=int((comp_res or {}).get("original_chars") or len(safe_raw)), compacted_chars=len(comp_sum), saved_pct=saved_pct, framework=comp_fw, log_sha256=log_sha, uds_dispatched=False, status="ok")
                return _post_overwrite_resp(plat, obytes, log_path, comp_sum, len(raw_out), limit=3500)
            if cmd_failed and precompact_on and not override_local and len(comp_sum) > 1500 and _read_local_llm_health_cached_fast(cfg):
                if (llm_sum := _post_sync_4b_cmd_summary(cfg, comp_sum, obytes, log_sha, payload, plat)):
                    return _post_overwrite_resp(plat, obytes, log_path, llm_sum, len(raw_out), limit=3500)
            if cmd_failed and should_uds and not override_local:
                safe_excerpt = comp_sum if (precompact_on and len(comp_sum) < len(safe_raw)) else _redact_log_excerpt((raw_out[:2000] + "\n...[truncated]...\n" + raw_out[-13980:]) if len(raw_out) > 16000 else raw_out)
                route_mode = "local-llm" if len(safe_excerpt) <= 4500 else "auto"
                ctx = _build_uds_ctx(base_cwd, payload)
                params = {"prompt": f"Compress this command failure/traceback log into root cause, failing test/symbol, file:line, and minimal fix direction (<=600 chars).\n\n```text\n{safe_excerpt}\n```", "mode": route_mode, "thinking": "High", "task_type": "log-compress", "background": True, "compact": True, "timeout_seconds": (60 if route_mode == "local-llm" else 240), "source": "log_compress"}
                if route_mode == "auto":
                    params["model"] = "4 Hydrogen"
                    params["thinking"] = "High"
                uds_sent = _fire_and_forget_uds_frames([{"shim_proto": 1, "control": "bridge_ask", "id": 1, "params": params, "context": ctx, "ctx": ctx}])
                if uds_sent <= 0:
                    def _rollback_lc(st):
                        s = st.get("seen_tool_ids")
                        if isinstance(s, list) and lc_key in s:
                            st["seen_tool_ids"] = [x for x in s if x != lc_key]
                            return None, True
                        return None, False
                    _with_session_state(plat, payload, _rollback_lc)
                else:
                    cwd_real, sh = os.path.realpath(base_cwd) if base_cwd else "", _resolve_job_session_hash(plat, payload)
                    lc_msg = f"[agy-guard] Large command failure log ({obytes // 1024} KiB) queued for async compression via {route_mode} (sha={log_sha})."
                    def _mark_lc(st):
                        st.update(last_log_compress_at=time.time(), last_log_compress_sha=log_sha, last_log_compress_surfaced_sha=None, last_log_compress_cwd=cwd_real or None, last_log_compress_session_hash=sh or None)
                        if not _s(st.get("carryover_nudge_msg")):
                            st["carryover_nudge_msg"] = lc_msg
                        return None, True
                    _with_session_state(plat, payload, _mark_lc)
                    _emit("log_compress_dispatched", plat, mode, payload, episode_id=ep_id, bytes=obytes, chars=len(safe_excerpt), route_mode=route_mode, log_sha256=log_sha, uds_dispatched=True, status="ok")
            return _post_overwrite_resp(plat, obytes, log_path, _head_tail_compact(comp_sum, 2700), len(raw_out), limit=3000)
    if not _post_tool_succeeded(payload, via_mcp=is_mcp_bridge):
        if is_mcp_bridge or (cmd_act and cmd_act != "collect"):
            def _reset_on_err(st):
                cwd_flushed[0] = True
                obs_m = _apply_observed_cwds(st, obs_cwd, obs_git, explicit_cwd=exp_cwd, extra_cwds=extra_cwds, extra_gits=extra_gits)
                if tid and f"post_err:{tid}" in st["seen_tool_ids"]:
                    return None, obs_m
                had_lock = st["bridge_status"] == "in_progress"
                st.update(bridge_status="idle", bridge_started_at=None, bridge_in_flight_bg=False)
                st["m1_recent_bridge_outcomes"] = (list(st.get("m1_recent_bridge_outcomes") or []) + [False])[-8:]
                if tid:
                    _seen_add(st, f"post_err:{tid}")
                return (int(st["episode_id"]), had_lock), True
            if (er := _with_session_state(plat, payload, _reset_on_err)) is not None:
                _emit("b8_stale_reset", plat, mode, payload, event_type="b8_stale_reset", episode_id=er[0], via_mcp=is_mcp_bridge, had_in_progress=er[1], status="error_reset")
        _flush_cwd()
        return {}
    if tname in CMD_TOOLS or via_mcp:
        if (act := (mcp_act or "") if via_mcp else cmd_act):
            is_bg_s = bool(is_bg or ("--bg" in cmd))
            def _update_cmd(st):
                cwd_flushed[0] = True
                obs_m = _apply_observed_cwds(st, obs_cwd, obs_git, explicit_cwd=exp_cwd, extra_cwds=extra_cwds, extra_gits=extra_gits)
                if tid and f"post:{tid}" in st["seen_tool_ids"]:
                    return None, obs_m
                st["m1_primed_at"], st["m1_primed_budget"] = time.time(), spawns_budget
                if act in ("run_collect", "collect"):
                    st["m1_recent_bridge_outcomes"] = (list(st.get("m1_recent_bridge_outcomes") or []) + [True])[-8:]
                    cep, ldi = _reset_episode(st, from_cmd=True)
                    return (("bridge_run_collected" if act == "run_collect" else "bridge_collected", cep, ldi), True) if not tid else (_seen_add(st, f"post:{tid}") or ("bridge_run_collected" if act == "run_collect" else "bridge_collected", cep, ldi), True)
                if act != "start":
                    return None, obs_m
                if st["bridge_status"] == "in_progress":
                    ch = bool(is_bg_s and not st["bridge_in_flight_bg"])
                    if ch:
                        st["bridge_in_flight_bg"], st["bridge_started_at"] = True, time.time()
                    return (None, True) if (tid and not _seen_add(st, f"post:{tid}")) else (None, ch or obs_m)
                st.update(bridge_status="in_progress", bridge_started_at=time.time(), bridge_in_flight_bg=is_bg_s, carryover_nudge_msg=None)
                if tid:
                    _seen_add(st, f"post:{tid}")
                return ("bridge_started", int(st["episode_id"]), st["last_decision_id"] if isinstance(st["last_decision_id"], str) else None), True
            if (r := _with_session_state(plat, payload, _update_cmd)):
                for name in (("bridge_started", "bridge_collected") if r[0] == "bridge_run_collected" else (r[0],)):
                    _emit(name, plat, mode, payload, event_type=name, episode_id=r[1], last_decision_id=r[2], fast_path=(r[0] == "bridge_run_collected"), via_mcp=via_mcp, status="ok")
            return {}
    is_search = tname in SEARCH_TOOLS
    if is_search or is_rcmd:
        texts, _ = _gather_texts_dicts(payload)
        raw_out = "\n".join(texts)
        obytes = sum(len(t.encode("utf-8", errors="ignore")) for t in texts)
        if (obytes > 8192) if is_search else (obytes >= 8192):
            csoft, chard = int(cfg["cum_bytes_soft"]), int(cfg["cum_bytes_hard"])
            def _update_search(st):
                cwd_flushed[0] = True
                obs_m = _apply_observed_cwds(st, obs_cwd, obs_git, explicit_cwd=exp_cwd, extra_cwds=extra_cwds, extra_gits=extra_gits)
                if tid and f"post_search:{tid}" in st["seen_tool_ids"]:
                    return None, obs_m
                st["cum_read_bytes"] = nb = st["cum_read_bytes"] + obytes
                if tid:
                    _seen_add(st, f"post_search:{tid}")
                ep_c = int(st["episode_id"])
                ldi = st["last_decision_id"] if isinstance(st["last_decision_id"], str) else None
                if mode in _ACTIVE_MODES and ((is_search and nb >= chard) or (nb >= csoft and not st["budget_soft_nudged"])):
                    st["budget_soft_nudged"] = True
                    em_s, et_s = str(cfg.get("default_everyday_model") or "4 Neon"), str(cfg.get("default_everyday_thinking") or "XHigh")
                    if is_search and nb >= chard:
                        sk = f"nudge:{ep_c}:search_output_budget_hard"
                        msg = (
                            f'[agy-guard] Search cap ({nb // 1024}KiB): offload via bridge_run(project=".", files=[...], model="{em_s}", thinking="{et_s}", background=True).'
                            if bool(cfg.get("compact_hook_nudges", False))
                            else f'[agy-guard] Hard search/read budget crossed ({nb // 1024} KiB >= {chard // 1024} KiB hard limit). Offload multi-file investigation now via mcp_agy-gemini-bridge_bridge_run(project=".", files=[...], model="{em_s}", thinking="{et_s}", background=True).'
                        )
                    else:
                        sk = f"nudge:{ep_c}:search_output_budget"
                        msg = (
                            f'[agy-guard] Search soft cap ({nb // 1024}KiB): use bridge_run(project=".", files=[...], model="{em_s}", thinking="{et_s}", background=True).'
                            if bool(cfg.get("compact_hook_nudges", False))
                            else f'[agy-guard] Soft budget alert: cumulative search/read output reached {nb // 1024} KiB (>= {csoft // 1024} KiB soft limit). Offload multi-file investigation via mcp_agy-gemini-bridge_bridge_run(project=".", files=[...], model="{em_s}", thinking="{et_s}", background=True).'
                        )
                    st["carryover_nudge_msg"] = msg
                    if sk not in st["seen_tool_ids"]:
                        _seen_add(st, sk)
                        return (msg, ep_c, ldi), True
                return None, True
            nr = _with_session_state(plat, payload, _update_search)
            if is_search and obytes > 8192 and raw_out and mode in _ACTIVE_MODES and plat == "agy":
                log_path = _spill_cmd_log(raw_out, _sha256_short(raw_out, 16))
                s_comp = _head_tail_compact(_redact_log_excerpt(raw_out[:131072]), 2700)
                if nr:
                    _emit("soft_nudge", plat, mode, payload, event_type="post_tool_use", episode_id=nr[1], last_decision_id=nr[2], kind="search_output_budget", action="nudge", status="ok")
                    s_comp = f"{nr[0]}\n{s_comp}"
                return {"overwriteResult": _format_overwrite_result(obytes, log_path, s_comp, len(raw_out), limit=3500)}
            if nr:
                _emit("soft_nudge", plat, mode, payload, event_type="post_tool_use", episode_id=nr[1], last_decision_id=nr[2], kind="search_output_budget", action="nudge", status="ok")
                if plat != "agy":
                    if (ctx_m := _post_tool_context_compact_msg(plat, payload, mode)):
                        return _hook_msg_response(plat, "PostToolUse", f"{nr[0]}\n{ctx_m}")
                    return _hook_msg_response(plat, "PostToolUse", nr[0])
        _flush_cwd()
        if plat != "agy" and mode in _ACTIVE_MODES and (ctx_m := _post_tool_context_compact_msg(plat, payload, mode)):
            return _hook_msg_response(plat, "PostToolUse", ctx_m)
        return {}
    if tname in _EDIT_TOOLS:
        e_paths = [p for p in c_paths if p]
        if e_paths:
            def _mark_edited(st):
                rec_e = list(st.get("recent_edited_files") or [])
                for ep_p in e_paths:
                    fh_e = _sha256_short(ep_p, 12)
                    if fh_e not in rec_e:
                        rec_e.append(fh_e)
                st["recent_edited_files"] = rec_e[-16:]
                return None, True
            _with_session_state(plat, payload, _mark_edited)
        _flush_cwd()
        return {}
    if tname in READ_TOOLS:
        reqs, _ = _extract_read_requests_detailed(tname, args, base_cwd)
        if any((not r["is_outline"]) and _is_archive_result_path(r["norm_path"]) for r in reqs):
            arch_post_recs = []
            def _post_arch(st):
                cwd_flushed[0] = True
                obs_m = _apply_observed_cwds(st, obs_cwd, obs_git, explicit_cwd=exp_cwd, extra_cwds=extra_cwds, extra_gits=extra_gits)
                if tid and f"post:{tid}" in st["seen_tool_ids"]:
                    return None, obs_m
                cm = _collect_archive_consumed(st, reqs, arch_post_recs)
                if st["bridge_status"] != "in_progress" and not st["large_files"] and not st["large_file_ids"] and st["cum_read_lines"] <= 0:
                    if tid:
                        _seen_add(st, f"post:{tid}")
                        return None, True
                    return None, (cm or obs_m)
                _reset_episode(st, from_cmd=False)
                if tid:
                    _seen_add(st, f"post:{tid}")
                return None, True
            _with_session_state(plat, payload, _post_arch)
            _emit_archive_consumed(plat, mode, payload, arch_post_recs)
            _flush_cwd()
            return {}
        extra_wl = cfg["extra_whitelist_segments"]
        def _post_read_update(st):
            cwd_flushed[0] = True
            mod = _apply_observed_cwds(st, obs_cwd, obs_git, explicit_cwd=exp_cwd, extra_cwds=extra_cwds, extra_gits=extra_gits)
            if st["bridge_status"] == "in_progress" and not st["override_local_only"] and not (tid and f"post_read:{tid}" in st["seen_tool_ids"]) and (not tid or f"pre_ip:{tid}" in st["seen_tool_ids"] or f"pre:{tid}:allow" not in st["seen_tool_ids"]):
                if (vols := _compute_req_vols(reqs, st, extra_wl)):
                    frl = dict(st["file_read_lines"])
                    fsc = dict(st.get("file_slice_counts") or {})
                    pln, pby = st["cum_read_lines"], st["cum_read_bytes"]
                    for req, al, dl, db in vols:
                        fh = _sha256_short(req["norm_path"], 12)
                        pfl = frl.get(fh, 0)
                        pln, pby = pln + dl, pby + db
                        frl[fh] = min(al, pfl + dl) if al > 0 else (pfl + dl)
                        if req["width"] is not None and req["width"] >= 1 and dl > 0:
                            fsc[fh] = fsc.get(fh, 0) + 1
                    st.update(cum_read_lines=pln, cum_read_bytes=pby, file_read_lines=frl, file_slice_counts=fsc)
                    mod = True
                if tid:
                    _seen_add(st, f"post_read:{tid}")
                    mod = True
            return None, mod
        _with_session_state(plat, payload, _post_read_update)
        w10_sh = _resolve_job_session_hash(plat, payload)
        w10_arm = _resolve_wave10_arm(w10_sh, cfg.get("wave10_holdout_pct", 0))
        if plat == "agy" and mode in _ACTIVE_MODES and cfg.get("zero_step_read_guard", False) and w10_arm != "control_holdout":
            texts, _ = _gather_texts_dicts(payload)
            raw_out = "\n".join(texts)
            obytes = len(raw_out.encode("utf-8", errors="ignore"))
            if obytes > 8192 and raw_out:
                def _zs_check(st):
                    seen_map = {}
                    for k in st["seen_tool_ids"]:
                        if isinstance(k, str) and k.startswith("digest_served:"):
                            parts = k.split(":")
                            fh_k = parts[1] if len(parts) >= 2 else ""
                            if fh_k:
                                s_ts = _to_int(parts[2]) or 0 if len(parts) >= 3 else 0
                                s_b = _to_int(parts[3]) or 0 if len(parts) >= 4 else 0
                                seen_map[fh_k] = (s_ts, s_b)
                    ed_fhs = set(st.get("recent_edited_files") or ())
                    return (bool(st.get("override_local_only")), bool(st.get("mutation_intent_active")), seen_map, ed_fhs, int(st["episode_id"])), False
                ov_loc, mut_act, seen_fhs, ed_fhs, ep_zs = _with_session_state(plat, payload, _zs_check)
                if not ov_loc:
                    min_avg = int(cfg.get("zero_step_minified_avg_line_chars") or 400)
                    ast_min_bytes = int(cfg.get("zero_step_ast_min_bytes") or 16384)
                    b_root = _util_bridge_root()
                    meta_src = parse_antigravity_source_metadata()
                    rcid = meta_src.get("root_conversation_id") or meta_src.get("conversation_id") or (_s(payload.get("rootConversationId") or payload.get("conversationId")) if isinstance(payload, dict) else "")
                    agy_sid = _resolve_agy_session_id_guard(payload) or _s(rcid) or w10_sh or "default"
                    cwd_real = os.path.realpath(base_cwd) if base_cwd else ""
                    git_cache = [None]
                    def _get_git_post():
                        if git_cache[0] is None:
                            git_cache[0] = _resolve_git_worktree_common_dir(cwd_real) if cwd_real else (None, None)
                        return git_cache[0]
                    for req in reqs:
                        np, w = req["norm_path"], req["width"]
                        if req["is_outline"] or _is_whitelisted_path(np, extra_wl) or not os.path.isfile(np):
                            continue
                        fh = _sha256_short(np, 12)
                        is_wide = (w is None or w > WIDE_READ_THRESHOLD)
                        if fh in seen_fhs:
                            s_ts, s_b = seen_fhs[fh]
                            is_parallel_sibling = bool(s_ts > 0 and (time.time() - s_ts) <= 2.5 and s_b > 0 and obytes != s_b)
                            if is_wide and not is_parallel_sibling:
                                _emit("zero_step_read_reread", plat, mode, payload, episode_id=ep_zs, file_hash=fh, raw_bytes=obytes, agy_session_id=agy_sid, wave10_arm=w10_arm, status="ok")
                            continue
                        is_min, fsz, avg_len = _is_minified_long_line_file(np, min_bytes=12288, min_avg_line_chars=min_avg)
                        if (not is_min) and ((not is_wide) or mut_act or (fh in ed_fhs)):
                            continue
                        al = _count_lines_capped(np, LARGE_FILE_SCAN_CAP)
                        if (not is_min) and al <= 250:
                            continue
                        proj_root = _resolve_root_in_repo(np, cwd_real, _get_git_post)
                        rel_path = os.path.relpath(np, proj_root).replace("\\", "/") if proj_root else os.path.basename(np)
                        if not rel_path or rel_path.startswith(".."):
                            rel_path = os.path.basename(np)
                        try:
                            with open(np, "rb") as fobj:
                                raw_file = fobj.read()
                        except OSError:
                            continue
                        file_sha = hashlib.sha256(raw_file).hexdigest()
                        dp_rel, summary = _read_cached_digest_summary(b_root, rel_path, file_sha, root_cid=rcid)
                        dkey = ""
                        tier_used = "cached_digest"
                        if (not (dp_rel and summary)) and (not is_min) and obytes < ast_min_bytes:
                            continue
                        sym_idx = build_symbol_line_range_index(np, max_symbols=20)
                        if dp_rel and summary:
                            dkey, _ = _read_digest_ref_meta(b_root, dp_rel, rel_path, file_sha)
                            if sym_idx:
                                summary = f"Symbol Line Ranges:\n{sym_idx}\n\n{summary}"
                        else:
                            _, _, tier0_map = build_tier0_file_map(np, rel_path, max_symbols=16)
                            if is_min:
                                summary = f"Minified/long-line file ({fsz // 1024} KiB, avg {avg_len} chars/line).\n{tier0_map}\n{_head_tail_compact(_redact_log_excerpt(raw_out[:16384]), 1200)}"
                                tier_used = "minified_compact"
                            else:
                                ast_body = _build_rich_tier0_ast_digest(np, rel_path, file_sha, proj_root, tier0_map)
                                summary = f"Symbol Line Ranges:\n{sym_idx}\n\n{ast_body}" if sym_idx else ast_body
                                tier_used = "tier0_ast_ranges" if sym_idx else "tier0_ast"
                        if not summary:
                            continue
                        def _mark_zs(st):
                            _seen_add(st, f"digest_served:{fh}:{int(time.time())}:{obytes}")
                            return int(st["episode_id"]), True
                        ep_out = _with_session_state(plat, payload, _mark_zs) or ep_zs
                        _emit("zero_step_read_overwritten", plat, mode, payload, episode_id=ep_out, file_hash=fh, artifact_content_sha256=file_sha, raw_bytes=obytes, tier=tier_used, wave10_arm=w10_arm, status="ok")
                        _emit("bridge_result_consumed", plat, mode, payload, episode_id=ep_out, source_kind="zero_step_read_overwrite", digest_key=dkey, artifact_content_sha256=file_sha, agy_session_id=agy_sid, result_path=dp_rel, status="ok")
                        hdr = f"[Digest View: {rel_path} ({al}L, sha={file_sha[:12]}, {obytes // 1024} KiB replaced in-place via {tier_used}; use targeted <=150L StartLine/EndLine slices before editing)]"
                        return {"overwriteResult": f"{hdr}\n{summary[:2400]}"}
    _flush_cwd()
    if plat != "agy" and mode in _ACTIVE_MODES and (ctx_m := _post_tool_context_compact_msg(plat, payload, mode)):
        return _hook_msg_response(plat, "PostToolUse", ctx_m)
    return {}

def _find_stop_session_payload(plat, payload):
    sdir = _sessions_dir()
    sp = _j(sdir, _session_key_filename(plat, payload))
    if os.path.isfile(sp):
        return payload, sp
    if not isinstance(payload, dict) or _has_explicit_payload_cwd(payload):
        return payload, None
    cid = _s(os.environ.get("AGY_GUARD_ROOT_SESSION") or payload.get("conversationId") or payload.get("session_id"))
    if not cid or not os.path.isdir(sdir):
        return payload, None
    safe_cid = re.sub(r"[^A-Za-z0-9_-]+", "_", cid).strip("_")[:32] or "default"
    pfx = f"{plat}_{safe_cid}_"
    best_m, best_p = -1.0, None
    with contextlib.suppress(OSError), os.scandir(sdir) as it:
        for e in it:
            if e.name.endswith(".json") and e.name.startswith(pfx):
                with contextlib.suppress(OSError):
                    if (mt := e.stat().st_mtime) > best_m:
                        best_m, best_p = mt, e.path
    if not best_p:
        return payload, None
    with contextlib.suppress(Exception), open(best_p, "r", encoding="utf-8") as fh:
        if isinstance(raw := json.load(fh), dict):
            for c in (raw.get("last_cwd"), raw.get("last_git_cwd"), "/"):
                if isinstance(c, str) and c.strip():
                    cand = {**payload, "cwd": c.strip()}
                    if _j(sdir, _session_key_filename(plat, cand)) == best_p:
                        return cand, best_p
    return payload, None

def _handle_stop(plat, payload, mode):
    eff_payload, sp = _find_stop_session_payload(plat, payload)
    if not sp:
        ar, ep, lc, last_git_cwd, last_cwd, ov_local = "not_applicable", None, 0, None, None, False
    else:
        def _inspect(st):
            e, n, lg, lc_d, ov = int(st["episode_id"]), len(st["large_files"]), st.get("last_git_cwd"), st.get("last_cwd"), bool(st.get("override_local_only"))
            if st["bridge_status"] == "in_progress":
                if st["bridge_in_flight_bg"] and (sa := st["bridge_started_at"]) is not None and 0.0 <= (time.time() - float(sa)) <= _eff_bridge_ttl_s():
                    return ("background_in_flight", e, n, lg, lc_d, ov), False
                return ("pack_or_relay_uncollected", e, n, lg, lc_d, ov), bool(st.update(bridge_status="idle", bridge_started_at=None, bridge_in_flight_bg=False) or True)
            if st["pending_collect_audit"]:
                st["pending_collect_audit"] = False
                return ("collected", e, n, lg, lc_d, ov), True
            return ("not_applicable", e, n, lg, lc_d, ov), False
        ar, ep, lc, last_git_cwd, last_cwd, ov_local = _with_session_state(plat, eff_payload, _inspect)
    _emit("stop_audit", plat, mode, eff_payload, episode_id=ep, audit_id=_uuid4_str(), result=ar, status=ar, large_files_count=lc)
    opts = _load_guard_config_options()
    cwd, has_exp = _extract_payload_cwd(payload), _has_explicit_payload_cwd(payload)
    if not has_exp or not cwd or not _has_git_root(cwd):
        if last_git_cwd and os.path.isdir(last_git_cwd) and _has_git_root(last_git_cwd):
            cwd = last_git_cwd
        elif (not has_exp or not cwd or not os.path.isdir(cwd)) and last_cwd and os.path.isdir(last_cwd):
            cwd = last_cwd
    if opts.get("autopilot", True) and mode != "off":
        t_stop = time.monotonic()
        _predigest_dirty_hot_files(plat, cwd, opts, eff_payload, mode, deadline=t_stop + 0.5)
        if opts.get("p1_stop_blind_audit", True) and not ov_local and time.monotonic() < (t_stop + 1.5):
            if _wake_sidecar_worktree(cwd):
                _emit("stop_sidecar_wake", plat, mode, eff_payload, episode_id=ep, status="ok")
    return {}

def evaluate_hook(platform: str, event: str | None, payload: dict) -> dict:
    """Evaluate a single hook invocation and return strict platform JSON."""
    if event is None and (raw_ev := payload.get("hookEventName") or payload.get("hook_event_name")):
        event = str(raw_ev).strip() or None
    if any(os.environ.get(n) == "1" for n in EXEMPT_ENV_VARS):
        return _allow_response(platform, event)
    if (mode := _resolve_mode()) == "off":
        return _allow_response(platform, event)
    if event == "PreToolUse":
        tn, _ = _extract_tool_call(payload)
        if mode not in _ACTIVE_MODES:
            if tn in CMD_TOOLS or (tn not in READ_TOOLS and tn not in _DISPATCH_TOOL_NAMES and tn not in SEARCH_TOOLS):
                return _allow_response(platform, "PreToolUse")
        elif tn not in READ_TOOLS and tn not in _DISPATCH_TOOL_NAMES and tn not in SEARCH_TOOLS and tn not in BRIDGE_MCP_TOOLS and tn != "call_mcp_tool" and tn != "run_command":
            return _allow_response(platform, "PreToolUse")
    if event in ("SessionStart", "Stop"):
        _opportunistic_cleanup(time.time())
    if event == "SessionStart":
        return _handle_session_start(platform, payload, mode=mode)
    if event in ("PreInvocation", "UserPromptSubmit"):
        return _handle_prompt_submit(platform, payload, mode)
    if event == "PreToolUse":
        return _handle_pre_tool_use(platform, payload, mode)
    return _handle_post_tool_use(platform, payload, mode) if event == "PostToolUse" else (_handle_stop(platform, payload, mode) if event == "Stop" else _allow_response(platform, event))

def main(argv=None) -> int:
    plat, ev = "agy", None
    try:
        if (parsed := _fast_parse_cli(sys.argv[1:] if argv is None else argv)) is None:
            raise ValueError("Unsupported platform or event")
        plat, ev = parsed
        global _PRE_READ_STDIN, _PRE_PARSED_PAYLOAD
        if argv is None and _PRE_PARSED_PAYLOAD is not None:
            payload, _PRE_READ_STDIN, _PRE_PARSED_PAYLOAD = _PRE_PARSED_PAYLOAD, None, None
        else:
            raw_in, _PRE_READ_STDIN, _PRE_PARSED_PAYLOAD = (_PRE_READ_STDIN, None, None) if (argv is None and _PRE_READ_STDIN is not None) else (sys.stdin.read(), _PRE_READ_STDIN, None)
            payload = json.loads(raw_in) if raw_in.strip() else {}
        if not isinstance(payload, dict):
            raise ValueError("Hook stdin JSON root must be an object")
        if ev is None and (rev := payload.get("hookEventName") or payload.get("hook_event_name")):
            ev = str(rev).strip() or None
        res = evaluate_hook(plat, ev, payload)
        if plat == "agy" and ev == "PostToolUse" and isinstance(res, dict):
            res = {"overwriteResult": res["overwriteResult"]} if "overwriteResult" in res else {}
    except Exception as exc:
        _log_guard_error(plat, ev or "unknown", exc)
        res = _allow_response(plat, ev)
    sys.stdout.write(json.dumps(res, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0

if __name__ == "__main__":
    sys.exit(main())
