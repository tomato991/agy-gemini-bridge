#!/usr/bin/env python3
"""Dual-platform (AGY / Claude Code) context offload guard hook."""

from __future__ import annotations

import os
import sys

_PRE_READ_STDIN: str | None = None
_VALID_PLATFORMS = ("agy", "claude")
_VALID_EVENTS = ("SessionStart", "PreInvocation", "PreToolUse", "PostToolUse", "UserPromptSubmit", "Stop")
_READ_TOOL_NAMES = frozenset({
    "read_file", "Read", "mcp_agy-fast_fast_read_slices", "fast_read_slices",
    "agy-fast:fast_read_slices", "agy-fast.fast_read_slices", "view_file",
})


def _fast_parse_cli(argv: list) -> tuple | None:
    plat, ev, i = "agy", None, 0
    while i < len(argv):
        a = argv[i]
        if a == "--platform" and i + 1 < len(argv):
            plat, i = argv[i + 1].strip().lower(), i + 2
        elif a.startswith("--platform="):
            plat, i = a.split("=", 1)[1].strip().lower(), i + 1
        elif a == "--event" and i + 1 < len(argv):
            ev, i = argv[i + 1].strip(), i + 2
        elif a.startswith("--event="):
            ev, i = a.split("=", 1)[1].strip(), i + 1
        else:
            i += 1
    if plat not in _VALID_PLATFORMS or (ev is not None and ev not in _VALID_EVENTS):
        return None
    return plat, ev


def _fast_allow_json(plat: str, ev: str | None) -> str:
    if ev == "PreToolUse":
        return '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"allow"}}\n' if plat == "claude" else '{"decision":"allow"}\n'
    return "{}\n"


if __name__ == "__main__" and os.environ.get("AGY_GUARD_DISABLE_FAST_EXIT") != "1":
    _cli = _fast_parse_cli(sys.argv[1:])
    if _cli is not None:
        _fp_plat, _fp_ev = _cli
        try:
            _PRE_READ_STDIN = sys.stdin.read()
            _s0 = _PRE_READ_STDIN.strip()
        except Exception:
            _s0 = ""
        if (not _s0 or _s0 == "{}") and _fp_ev in (None, "PreInvocation", "UserPromptSubmit", "PostToolUse", "PreToolUse"):
            sys.stdout.write(_fast_allow_json(_fp_plat, _fp_ev))
            sys.stdout.flush()
            sys.exit(0)
        if _s0.startswith("{"):
            import json as _fast_json
            try:
                _p0 = _fast_json.loads(_s0)
            except Exception:
                _p0 = None
            if isinstance(_p0, dict):
                _ev0 = _fp_ev or str(_p0.get("hookEventName") or _p0.get("hook_event_name") or "").strip() or None
                if _ev0 == "PreToolUse":
                    _tc0 = _p0.get("toolCall")
                    if isinstance(_tc0, dict):
                        _tn0, _ta0 = str(_tc0.get("name") or "").strip(), _tc0.get("args")
                    else:
                        _tn0, _ta0 = str(_p0.get("tool_name") or "").strip(), _p0.get("tool_input")
                    if _tn0 == "call_mcp_tool":
                        if isinstance(_ta0, str) and _ta0.strip():
                            try:
                                _ta0 = _fast_json.loads(_ta0)
                            except Exception:
                                _ta0 = {}
                        if isinstance(_ta0, dict):
                            _inner0 = str(_ta0.get("ToolName") or _ta0.get("toolName") or _ta0.get("tool_name") or "").strip()
                            if _inner0:
                                _tn0 = _inner0
                    if _tn0 not in _READ_TOOL_NAMES:
                        sys.stdout.write(_fast_allow_json(_fp_plat, "PreToolUse"))
                        sys.stdout.flush()
                        sys.exit(0)

import contextlib
import hashlib
import json
import re
import time

if False:
    from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

GUARD_VERSION = "3.2.0"
POLICY_VERSION = "3.2.0-autopilot"
REMINDER_DRIFT_HINT = "[agy-guard] Long session (>6 turns): verify task goal, avoid scope drift, and offload heavy reads/audits via mcp_agy-gemini-bridge_bridge_run."
SCHEMA_VERSION = "1.0.0"
FUNNEL_SCHEMA_VERSION = 2
DEFAULT_FUNNEL_MAX_BYTES = 15 * 1024 * 1024
DEFAULT_FUNNEL_MAX_ARCHIVES = 5
BRIDGE_IN_PROGRESS_TTL_SECONDS = 900

VALID_DECISION_ACTIONS = ("none", "nudge", "would_deny", "deny")
VALID_DECISION_REASONS = frozenset({
    "heavy_intent_prompt", "everyday_intent_prompt", "below_threshold", "sliced_within_budget",
    "large_file_budget_reached", "cumulative_budget_soft", "cumulative_budget_reached",
    "unknown_width", "bridge_in_progress", "override_local_only", "whitelisted",
})
VALID_STOP_AUDIT_RESULTS = ("collected", "pack_or_relay_uncollected", "background_in_flight", "not_applicable")
VALID_PLATFORMS = _VALID_PLATFORMS
VALID_EVENTS = _VALID_EVENTS
VALID_MODES = ("off", "shadow", "advisory", "hybrid", "enforce")
VALID_TRIGGER_SENSITIVITIES = ("conservative", "balanced", "proactive")
DEFAULT_TRIGGER_SENSITIVITY = "balanced"
EXEMPT_ENV_VARS = ("AGY_DISABLE_BRIDGE_GUARD_HOOK", "AGY_BRIDGE_INTERNAL_CALL", "AGY_CICD_WATCHDOG_ACTIVE")

READ_TOOLS = frozenset({"read_file", "Read", "mcp_agy-fast_fast_read_slices", "fast_read_slices", "view_file"})
CMD_TOOLS = frozenset({"run_command", "Bash", "bash"})
SEARCH_TOOLS = frozenset({"Grep", "grep_search", "mcp_agy-fast_fast_batch_search", "fast_batch_search", "mcp_agy-fast_fast_search", "fast_search"})
BRIDGE_MCP_TOOLS = frozenset({"mcp_agy-gemini-bridge_bridge_run", "mcp_agy-gemini-bridge_bridge_jobs", "bridge_run", "bridge_jobs"})

WIDE_READ_THRESHOLD = 220
LARGE_FILE_LINE_THRESHOLD = 300
LARGE_FILE_SCAN_CAP = 2005
LARGE_FILE_COUNT_LIMIT = 3
CUM_LINES_SOFT_LIMIT = 1200
CUM_LINES_HARD_LIMIT = 2000
CUM_BYTES_SOFT_LIMIT = 60 * 1024
CUM_BYTES_HARD_LIMIT = 100 * 1024
PER_FILE_SLICE_PROMOTE_LINES = 350
SESSION_TTL_SECONDS = 86400
SESSION_MAP_TTL_SECONDS = 86400
MAX_SESSION_FILES = 500
MAX_SESSION_BYTES = 64 * 1024
ENV_CACHE_TTL_SECONDS = 120
MAX_SEEN_TOOL_IDS = 64
MAX_TRACKED_FILES = 64
_PROC_ROOT = "/proc"
VALID_BRIDGE_STATUSES = ("idle", "in_progress", "collected")
WHITELIST_SEGMENTS = ("/.gemini/", "/skills/", "/artifacts/", "/brain/", "/03_ARCHIVE/", "/02_OUTBOX/")
WHITELIST_TELEMETRY_FILENAMES = frozenset({"guard_funnel.jsonl", "offload_events.jsonl", "latest_report.md", "latest_report.json", "x_publish_draft.md", "baseline_before_bridge.json"})


def _uuid4_str() -> str:
    b = bytearray(os.urandom(16)); b[6] = (b[6] & 0x0F) | 0x40; b[8] = (b[8] & 0x3F) | 0x80; h = b.hex()
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"


class _LazyRegex:
    """Lazy-compiling regex proxy deferring re.compile until first use."""

    __slots__ = ("_pattern", "_flags", "_compiled")

    def __init__(self, pattern: str, flags: int = 0) -> None:
        self._pattern, self._flags, self._compiled = pattern, flags, None

    def _compile(self) -> Any:
        if self._compiled is None:
            self._compiled = re.compile(self._pattern, self._flags)
        return self._compiled

    @property
    def pattern(self) -> str:
        return self._pattern

    @property
    def flags(self) -> int:
        return int(self._compiled.flags) if self._compiled is not None else (self._flags | re.UNICODE)

    @property
    def is_compiled(self) -> bool:
        return self._compiled is not None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._compile(), name)


_REGEX_SPECS = (
    ('ARCHIVE_RESULT_RE', r"(?:^|/)(?:03_ARCHIVE|02_OUTBOX)/.*\.result\.md$", 0),
    ('WORKER_BRIEF_RE', r"(?:^\s*\u4f60\u662f[^\n]{0,160}(?:Swarm|swarm)|^\s*\[(?:Stage|Worker|Subagent|Daemon)[^\]]{0,240}\]|\bSwarm Worker\b|^\s*You are this swarm's\b|^\s*You are [^\n]{0,80}\b(?:worker|subagent)\b|<!--\s*AGY_BRIDGE_META\b|^\s*#\s*Task:\s*|^\s*#{1,3}\s*(?:Subagent|Worker|Swarm|Stage)\b|^\s*(?:\u3010(?:\u5b50\u4efb\u52a1|\u5b50\u4ee3\u7406|Worker|Swarm)|\u8bf7\u4f5c\u4e3a(?:\u5b50\u4ee3\u7406|\u5b50\u667a\u80fd\u4f53|Swarm|Worker))|<(?:\s*)?(?:subagent_task|worker_instructions)\b)", re.I | re.M),
    ('AUTOMATED_BANNER_RE', r"(?:^\s*\[agyd\b|^\s*\u3010\u526f\u624b\u88c1\u51b3\u3011)", re.I),
    ('OVERRIDE_RE', r"(?:local-only|(?:\u4e0d\u8d70|\u4e0d\u7528|\u4e0d\u8981\u7528|\u65e0\u9700\u7528|\u7981\u7528|\u5173\u95ed|\u8df3\u8fc7)\s*bridge|(?<![A-Za-z])(?:skip|no|disable|without)\s+bridge(?![A-Za-z]))", re.I),
    ('CLAUSE_SPLIT_RE', r"[\uff0c,\u3002;\uff1b!\uff01?\uff1f\n]|\.(?=\s|$)|(?:\s+(?:but|however|instead)\s+)|(?:\u4f46\u662f|\u4f46|\u4e0d\u8fc7|\u800c\u662f)", re.I),
    ('NEGATION_CLAUSE_RE', r"(?:\u4e0d\u8981|\u65e0\u9700|\u4e0d\u7528|\u4e0d\u5fc5|(?<![\u533a\u7279\u5dee\u8bc6\u5224\u9274\u7c7b\u7ea7\u6027\u544a\u522b\u79bb\u5206])\u522b(?![\u4eba\u7684\u5904\u79bb])|\u7981\u6b62|\u8df3\u8fc7|\u514d\u4e8e|\u4e0d\u505a|\u4e0d\u8fdb\u884c|\u4e0d\u8dd1|\u4e0d\u9700\u8981|(?<![A-Za-z])(?:no|not|without|skip|avoid|don't|do\s+not|never)(?![A-Za-z]))\s*(?:\u518d|\u53bb|\u505a|\u8dd1|\u8fdb\u884c|\u6267\u884c|\u7528|do|run|use)?", re.I),
    ('EXPLICIT_LIGHT_PHRASE_RE', r"(?:(?:\u628a|\u5c06)?\u7b2c?\s*\d+\s*\u884c[^\n]{0,20}(?:\u6539|\u6362|\u5220|\u52a0)|\u6539(?:\u4e00\u4e0b|\u4e3a|\u6210)\s*[^\n]{0,18}(?:\u7248\u672c\u53f7|\u62fc\u5199|\u9519\u522b\u5b57|\u53d8\u91cf\u540d)|\u6539\u8fd9(?:\u4e00|\u4e2a)\u51fd\u6570|\u53ea\u6539(?:\u8fd9|\u90a3)?(?:\u4e00|1)(?:\u5904|\u884c|\u4e2a\u6587\u4ef6)|\u5c0f\u6539\u4e00\u4e0b|(?<![A-Za-z])(?:fix\s+(?:a\s+|the\s+)?typo|(?:fix|edit|change|only)\s+(?:on\s+)?lines?\s+\d{1,7}(?:\s*[-\u2013]\s*\d{1,7})?|bump\s+version|rename\s+(?:this|the)\s+(?:var|function|symbol)|single[-\s]{0,4}line\s+fix|one-?liner|quick\s+fix|hotfix\s+line)(?![A-Za-z]))", re.I),
    ('LIGHT_EDIT_ANCHOR_RE', r"(?:(?:\u628a|\u5c06)?\u7b2c?\s*\d+\s*\u884c[^\n]{0,20}(?:\u6539|\u6362|\u5220|\u52a0)|\u7b2c\s*\d+\s*\u884c|\u6539(?:\u4e00\u4e0b|\u4e3a|\u6210)\s*[^\n]{0,18}(?:\u7248\u672c\u53f7|\u62fc\u5199|\u9519\u522b\u5b57|\u53d8\u91cf\u540d)|\u6539\u8fd9(?:\u4e00|\u4e2a)\u51fd\u6570|\u53ea\u6539(?:\u8fd9|\u90a3)?(?:\u4e00|1)(?:\u5904|\u884c|\u4e2a\u6587\u4ef6)|\u5c0f\u6539\u4e00\u4e0b|(?<![A-Za-z0-9_.-])[A-Za-z0-9_.-]{1,80}\.[A-Za-z]{1,6}:\d{1,7}(?:-\d{1,7})?|(?<![A-Za-z])(?:fix\s+(?:a\s+|the\s+)?typo|on\s+line\s+\d{1,7}|lines?\s+\d{1,7}(?:\s*[-\u2013]\s*\d{1,7})?|bump\s+version|rename\s+(?:this|the)\s+(?:var|function|symbol)|single[-\s]{0,4}line\s+fix|one-?liner|quick\s+fix|hotfix\s+line)(?![A-Za-z]))", re.I),
    ('LOCAL_GIT_ONLY_RE', r"^(?:(?:\u540c\u610f|\u786e\u8ba4|\u6279\u51c6|\u76f4\u63a5|\u8bf7|\u73b0\u5728|\u5148|\u5e2e\u6211)[,\uff0c\s]*){0,3}(?:\u76f4\u63a5)?(?:git\s+)?(?:\u5408\u5e76(?:\u8fdb\u5165|\u5230)?(?:\s*(?!(?:and|then|after|before|audit|review|update|check|explain)\b)[A-Za-z0-9_./-]{1,64})?|(?:merge|cherry-pick|rebase|push|checkout|pull)(?:\s+(?:-b\s+)?(?!(?:and|then|after|before|audit|review|update|check|explain)\b)[A-Za-z0-9_./-]{1,64}){0,2}(?:\s+(?:into|to)\s+[A-Za-z0-9_./-]{1,64})?)(?:\s*(?:\u5206\u652f|branch|main|master|origin)){0,2}[!\uff01\u3002.\s]*$", re.I),
    ('STRONG_HEAVY_RE', r"(?:\u5168\u5e93\u68b3\u7406|\u5168\u5e93|\u67b6\u6784\u6478\u5e95|\u5168\u4ed3|\u76f2\u5ba1|\u6df1\u5ea6\u8c03\u7814|\u5927\u91cf\u65e5\u5fd7|\u65e5\u5fd7\u5206\u6790|\u957f\s*rfc|rfc\s*\u8d77\u8349|\u8bfb\s*3\s*\u4e2a\u4ee5\u4e0a\u5927\u6587\u4ef6|3\s*\u4e2a\u4ee5\u4e0a[^\n]{0,12}\u5927\u6587\u4ef6|>=\s*3[^\n]{0,12}\u5927\u6587\u4ef6|\u8bfb\u591a\u4e2a\u5927\u6587\u4ef6|(?:\u5199|\u8d77\u8349|\u64b0\u5199|\u8f93\u51fa|\u751f\u6210)[^\n]{0,24}(?:\u957f\u6587|\u6df1\u5ea6(?:\u6587\u7ae0|\u5206\u6790|\u62a5\u544a)|thread|\u63a8\u6587(?:\u4e32)?|\u6280\u672f\u65b9\u6848|\u8bbe\u8ba1\u6587\u6863|\u67b6\u6784\u6587\u6863|\u91cd\u6784\u65b9\u6848|prd|rfc)|\u914d(?:\u4e00\u5f20|\u4e0a)?\u67b6\u6784\u56fe|(?:\u5168\u9762|\u6df1\u5165|\u6df1\u5ea6|\u7cfb\u7edf|\u6574\u4f53|\u5b8c\u6574|\u5f7b\u5e95)(?:\u5ba1\u67e5|\u5ba1\u9605|\u68b3\u7406|\u9605\u8bfb|\u5206\u6790|\u8bc4\u4f30|\u91cd\u6784|\u66f4\u65b0|\u4fee\u8ba2|\u590d\u76d8|\u601d\u8003|\u8bca\u65ad)|\u6df1\u5165(?:\u5e95\u5c42|\u6e90\u7801|\u4ee3\u7801|\u7cfb\u7edf|\u67b6\u6784|\u5256\u6790|\u6392\u67e5)|(?:\u5951\u5408\u5ea6|\u67b6\u6784\u5bf9\u9f50|\u6280\u672f\u503a\u52a1|\u53ef\u884c\u6027)(?:\u5206\u6790|\u8bc4\u4f30|\u7814\u7a76|\u8c03\u7814)|(?:\u6df1\u5165|\u4ed4\u7ec6|\u5b8c\u6574)(?:\u9605\u8bfb|\u7814\u8bfb)[^\n]{0,16}(?:\u6587\u6863|\u4ee3\u7801|\u6e90\u7801|\u62a5\u544a|\u89c4\u8303)|\u8c03\u7814(?:\u4e00\u4e0b)?[^\n]{0,24}(?:\u9879\u76ee|\u5de5\u5177|\u6846\u67b6|\u65b9\u6848|\u7ade\u54c1|github|cli|\u8d8b\u52bf|trending)|(?<![A-Za-z])(?:repo-wide|codebase\s+overview|blind\s*audit|blind\s*review|deep\s*research|log\s+analysis|draft\s*rfc|canvas|multiple\s+large\s+files|read\s+3\+|(?:draft|write)\s+(?:a\s+|an\s+)?(?:\d{3,4}[-\s]*word|long[-\s]*form|comprehensive|complete|full)\s+(?:x\s+)?(?:article|thread|post|spec|proposal|design\s+doc|rfc|guide)|(?:review|audit)\s+(?:the\s+)?(?:entire|whole|full)\s+(?:architecture|codebase|repo|project|design)|(?:write|draft)\s+(?:a\s+|an\s+)?(?:refactor|architecture|migration)\s+(?:proposal|plan|doc)|(?:inspect|audit|review)\s+(?:the\s+)?(?:3d\s+)?(?:rendered?\s+)?(?:visual\s+)?(?:plates?|renders?|screenshots?|scenes?|mesh(?:es)?|outputs?))(?![A-Za-z]))", re.I),
    ('DEEP_ACTION_SIGNAL_RE', r"(?:\u901a\u8bfb|\u7814\u8bfb|\u89c4\u5212|\u5236\u5b9a|\u62c6\u89e3|\u68b3\u7406|\u5ba1\u67e5|\u5ba1\u8ba1|\u590d\u76d8|\u91cd\u6784|\u6574\u5408|\u7edf\u7b79|(?<![A-Za-z])(?:audit|architect|decompose|plan|planning|refactor|reconcile|benchmark)(?![A-Za-z]))", re.I),
    ('ACTION_SIGNAL_RE', r"(?:\u9605\u8bfb|\u901a\u8bfb|\u7814\u8bfb|\u5206\u6790|\u8bc4\u4f30|\u89c4\u5212|\u5236\u5b9a|\u62c6\u89e3|\u6574\u7406|\u68b3\u7406|\u5ba1\u67e5|\u5ba1\u9605|\u5ba1\u8ba1|\u8c03\u7814|\u7814\u7a76|\u603b\u7ed3|\u5bf9\u6bd4|\u8d77\u8349|\u64b0\u5199|\u8bbe\u8ba1|\u6392\u67e5|\u8bca\u65ad|\u4fee\u8ba2|\u8bc4\u4ef7|\u81ea\u8bc4|\u53cd\u601d|\u4f18\u5316|\u5b8c\u5584|\u601d\u8003|\u6838\u5bf9|\u9a8c\u6536|\u5bf9\u9f50|\u62ce\u51fa\u6765|\u62c6\u51fa|\u5e76\u884c\u542f\u52a8|\u5b9e\u73b0\u4e00\u5957|\u8865\u5168|\u751f\u6210|\u8865\u5145|(?<![A-Za-z])(?:read|review|analyze|analyse|evaluate|plan|planning|audit|architect|decompose|investigate|research|compare|comparing|summarize|summarise|synthesize|diagnose|draft|write|inspect|verify|examine|critique|optimize|reconcile|integrate|migrate|prioritize|generate|implement\s+tests)(?![A-Za-z]))", re.I),
    ('WEAK_ACTION_SIGNAL_RE', r"(?:\u66f4\u65b0|\u540c\u6b65|\u68c0\u67e5|\u770b(?:\u4e00?\u4e0b|\u770b)|(?<![A-Za-z])(?:update|sync|check)(?![A-Za-z]))", re.I),
    ('OBJECT_SIGNAL_RE', r"(?:\u65e5\u5fd7|\u9065\u6d4b|\u6587\u6863|\u67b6\u6784|\u8bbe\u8ba1|\u4ee3\u7801|\u9879\u76ee|\u65b9\u6848|\u957f\u6587|\u63a8\u6587|thread|\u62a5\u544a|\u6307\u6807|\u6e90\u7801|\u89c4\u8303|roadmap|\u6392\u671f|\u77e9\u9635|\u8def\u7ebf\u56fe|\u8ba1\u5212|\u6267\u884c\u89c4\u5212|\u89c4\u5219|\u7b56\u7565|\u6d41\u7a0b|\u6807\u51c6|\u5b88\u5219|\u673a\u5236|\u5e95\u5c42|\u5951\u5408\u5ea6|\u4f9d\u8d56|\u7ba1\u7ebf|\u6e32\u67d3|\u622a\u56fe|\u753b\u9762|\u89c6\u89c9|\u53d8\u66f4|\u6539\u52a8|\u8865\u4e01|\u5355\u6d4b|\u5355\u5143\u6d4b\u8bd5|\u6d4b\u8bd5\u7528\u4f8b|\u811a\u672c|(?<![A-Za-z])(?:logs?|telemetry|docs?|documents?|architecture|codebase|repos?|projects?|proposals?|articles?|threads?|specs?|metrics|traces?|csv|schedule|matrix|roadmap|rules?|polic(?:y|ies)|guidelines?|workflows?|pipelines?|plates?|renders?|screenshots?|visuals?|meshes?|scenes?|artifacts?|benchmarks?|diff|pr|pull\s+request|patch|unit\s+tests?|test\s+suite|scripts?|readme|changelog)(?![A-Za-z]))", re.I),
    ('WEAK_OBJECT_SIGNAL_RE', r"(?:\u73b0\u72b6|\u8fdb\u5c55|\u8fdb\u5ea6|\u6a21\u5757|\u7cfb\u7edf|\u4ea7\u54c1|\u63a5\u53e3|(?<![A-Za-z])(?:status|progress|modules?|interfaces?)(?![A-Za-z]))", re.I),
    ('DELIVERABLE_SIGNAL_RE', r"(?:(?:\u7ed9\u51fa|\u5236\u5b9a|\u8f93\u51fa|\u63d0\u4f9b|\u5f62\u6210|\u62c6\u51fa)[^\n]{0,16}(?:\u89c4\u5212|\u8ba1\u5212|\u65b9\u6848|\u8def\u7ebf\u56fe|\u6392\u671f|\u6e05\u5355)|(?<![A-Za-z])(?:execution\s+plan|implementation\s+plan|action\s+plan|next\s+steps|rollout\s+plan)(?![A-Za-z]))", re.I),
    ('_SINGLE_FILE_OR_PATH_RE', r"(?<![A-Za-z0-9_.-])[A-Za-z0-9_.-]+\.(?:md|py|ts|tsx|js|jsx|go|rs|java|cpp|c|h|hpp|json|ya?ml|toml|txt|rst|csv|log)(?![A-Za-z0-9_.-])|(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+", re.I),
    ('LOCAL_MULTI_DOC_SIGNAL_RE', r"(?:(?<![A-Za-z])(?:this\s+(?:project|repo|repository|codebase)|our\s+(?:project|repo|repository|codebase)|repo|repository|codebase)(?![A-Za-z])|(?:\u5f53\u524d|\u8fd9\u4e2a|\u672c)(?:\u4ed3\u5e93|\u9879\u76ee|\u4ee3\u7801\u5e93)|(?:\u6587\u6863|roadmap|\u6392\u671f|\u77e9\u9635|\u8def\u7ebf\u56fe|\u8ba1\u5212|\u8bbe\u8ba1|\u67b6\u6784|\u89c4\u8303|\u62a5\u544a|\u6587\u4ef6|\u73b0\u72b6|\u8fdb\u5c55|\u89c4\u5219|\u7b56\u7565|\u6a21\u5757|\u4ea7\u54c1|docs?|documents?|files?|specs?|matrix|schedule|codebase|repo)[^\n]{0,24}(?:\u4ee5\u53ca|\u548c|\u4e0e|(?<![A-Za-z])and(?![A-Za-z]))[^\n]{0,24}(?:\u6587\u6863|roadmap|\u6392\u671f|\u77e9\u9635|\u8def\u7ebf\u56fe|\u8ba1\u5212|\u8bbe\u8ba1|\u67b6\u6784|\u89c4\u8303|\u62a5\u544a|\u6587\u4ef6|\u73b0\u72b6|\u8fdb\u5c55|\u89c4\u5219|\u7b56\u7565|\u6a21\u5757|\u4ea7\u54c1|docs?|documents?|files?|specs?|matrix|schedule|codebase|repo))", re.I),
    ('PLANNING_DOC_MUTATION_RE', r"(?:(?:\u66f4\u65b0|\u4fee\u8ba2|\u4f18\u5316|\u5b8c\u5584|\u540c\u6b65|\u7ef4\u62a4|\u8c03\u6574|\u62c6\u5206|\u6574\u7406)[^\n]{0,16}(?:roadmap|\u8def\u7ebf\u56fe|\u6392\u671f|\u77e9\u9635|\u63a8\u8fdb\u8ba1\u5212|\u6743\u5a01\u6587\u6863|\u67b6\u6784\u6587\u6863|\u89c4\u5219|\u7b56\u7565)|(?<![A-Za-z])(?:update|revise|sync|refine|split|reorganize)\s+(?:the\s+)?(?:[A-Za-z0-9_-]+\s+){0,2}(?:roadmap|schedule|matrix|plan|rules|policy|guidelines)(?![A-Za-z]))", re.I),
    ('STATUS_PHASE_LOOKUP_RE', r"(?:(?:\u66f4\u65b0|\u4fee\u8ba2|\u6539|\u8c03\u6574)\u4e86[^\n]{0,16}(?:\u5417|\u6ca1\u6709)|\u5728\u54ea\u4e2a(?:\u7248\u672c)?\u9636\u6bb5)", re.I),
    ('ACTIVE_PLANNING_IMPERATIVE_RE', r"(?:\u5168\u9762\u66f4\u65b0|\u5236\u5b9a|\u89c4\u5212|\u8f93\u51fa|\u62c6\u5206|\u7ee7\u7eed\u4f18\u5316|\u6df1\u5165|\u5ba1\u6838|\u5ba1\u67e5|\u5ba1\u8ba1|\u91cd\u6784|\u8d77\u8349|\u64b0\u5199|(?<![A-Za-z])(?:audit|architect|decompose|plan|planning|draft|write|refactor)(?![A-Za-z]))", re.I),
    ('REPO_PLANNING_DOC_RE', r"(?:roadmap|\u6392\u671f|\u77e9\u9635|\u8def\u7ebf\u56fe|\u6587\u6863|\u67b6\u6784|\u4ee3\u7801\u5e93|\u4ed3\u5e93|(?<![A-Za-z])(?:docs?|documents?|schedule|matrix|roadmap|architecture|codebase|repo)(?![A-Za-z]))", re.I),
    ('REPO_PLANNING_INTENT_RE', r"(?:\u89c4\u5212|\u5236\u5b9a|\u62c6\u89e3|\u6267\u884c\u8ba1\u5212|\u6267\u884c\u89c4\u5212|(?:\u7ed9\u51fa|\u5236\u5b9a|\u8f93\u51fa|\u63d0\u4f9b|\u5f62\u6210|\u62c6\u51fa)[^\n]{0,16}(?:\u89c4\u5212|\u8ba1\u5212|\u8def\u7ebf\u56fe|\u6392\u671f|\u6e05\u5355)|(?:\u66f4\u65b0|\u4fee\u8ba2|\u4f18\u5316|\u5b8c\u5584|\u540c\u6b65|\u8c03\u6574|\u63a8\u8fdb)[^\n]{0,16}(?:roadmap|\u8def\u7ebf\u56fe|\u6392\u671f|\u77e9\u9635|\u63a8\u8fdb\u8ba1\u5212|\u8ba1\u5212|\u6743\u5a01\u6587\u6863)|(?:\u63a5\u4e0b\u6765|\u540e\u7eed|\u4e0b\u4e00\u6b65)(?:\u5e94\u8be5)?(?:\u600e\u4e48\u8d70|\u5982\u4f55\u63a8\u8fdb|\u505a\u4ec0\u4e48|\u600e\u4e48\u5b89\u6392)|\u6279\u51c6(?:\u5e76\u884c)?\u542f\u52a8|(?<![A-Za-z])(?:plan|planning|execution\s+plan|implementation\s+plan|action\s+plan|next\s+steps|rollout\s+plan)(?![A-Za-z]))", re.I),
    ('STRONG_PLANNING_AUDIT_RE', r"(?:(?:roadmap|\u6392\u671f|\u77e9\u9635|\u8def\u7ebf\u56fe|\u67b6\u6784|architecture|codebase)[^\n]{0,40}(?:\u5ba1\u67e5|\u5ba1\u8ba1|\u89c4\u5212|\u5236\u5b9a|\u8bbe\u8ba1|audit|review|plan|planning|architect)|(?:\u5ba1\u67e5|\u5ba1\u8ba1|\u89c4\u5212|\u5236\u5b9a|\u8bbe\u8ba1|audit|review|plan|planning|architect)[^\n]{0,40}(?:roadmap|\u6392\u671f|\u77e9\u9635|\u8def\u7ebf\u56fe|\u67b6\u6784|architecture|codebase))", re.I),
    ('WRITING_ACTION_RE', r"(?:\u5199|\u8d77\u8349|\u6da6\u8272|\u7ffb\u8bd1|\u6539\u5199|\u64b0\u5199|\u5b9e\u73b0\u4e00\u5957|\u8865\u5168|\u751f\u6210|\u8865\u5145|(?<![A-Za-z])(?:draft|write|polish|translate|rewrite|generate|implement\s+tests)(?![A-Za-z]))", re.I),
    ('NON_EXECUTION_HEAVY_RE', r"(?:\u5ba1\u67e5|\u5ba1\u8ba1|\u5168\u5e93|\u5168\u4ed3|\u76f2\u5ba1|\u67b6\u6784\u6478\u5e95|\u6280\u672f\u65b9\u6848|\u8bbe\u8ba1\u6587\u6863|\u67b6\u6784\u6587\u6863|\u91cd\u6784\u65b9\u6848|roadmap|\u6392\u671f|\u77e9\u9635|\u8def\u7ebf\u56fe|(?<![A-Za-z])(?:audit|blind\s*audit|blind\s*review|architecture|refactor|migration\s+(?:proposal|plan|doc)|rfc|design\s+doc|codebase|repo-wide)(?![A-Za-z]))", re.I),
    ('EXPLICIT_BRIDGE_REQUEST_RE', r"(?:\u7528\s*bridge|\u8d70\s*bridge|(?<![A-Za-z])(?:use|via|with)\s+bridge(?![A-Za-z])|(?<![A-Za-z])offload(?![A-Za-z]))", re.I),
    ('_URL_STRIP_FALLBACK_RE', r"https?://\S+", re.I),
    ('_LOCAL_CONTEXT_HINT_FALLBACK_RE', '(?:(?:^|[\\s\\"\'`(])(?:/(?:Users|home|tmp|var|opt|etc)/|\\./|\\.\\./|~/)|\\b[A-Za-z0-9_./-]+\\.(?:py|js|mjs|cjs|ts|tsx|jsx|go|rs|java|c|cc|cpp|h|hpp|rb|php|sh|json|ya?ml|toml|md|sql|csv|log|html|css|vue|svelte)\\b|\\u5f53\\u524d(?:\\u4ed3\\u5e93|\\u9879\\u76ee|\\u76ee\\u5f55|\\u4ee3\\u7801|\\u5206\\u652f|\\u6587\\u4ef6|\\u62a5\\u9519|\\u65e5\\u5fd7)|\\u8fd9\\u4e2a(?:\\u4ed3\\u5e93|\\u9879\\u76ee|\\u6587\\u4ef6|\\u51fd\\u6570|\\u7c7b|\\u6a21\\u5757|\\u63a5\\u53e3|\\u811a\\u672c|\\u62a5\\u9519|\\u65e5\\u5fd7)|\\u6211\\u4eec(?:\\u7684)?(?:\\u4ed3\\u5e93|\\u9879\\u76ee|\\u4ee3\\u7801|\\u670d\\u52a1|\\u540e\\u7aef|\\u524d\\u7aef)|(?:\\u5e2e\\u6211|\\u76f4\\u63a5)?(?:\\u6539|\\u4fee\\u6539|\\u4fee\\u590d|\\u91cd\\u6784|\\u5220\\u9664|\\u65b0\\u589e|\\u63d0\\u4ea4|commit|push)\\s*(?:\\u4ee3\\u7801|\\u6587\\u4ef6|\\u51fd\\u6570|bug)|(?<![A-Za-z])(?:this\\s+(?:repo|project|codebase|file|function|module|branch|diff|error|log)|our\\s+(?:repo|codebase|project)|in\\s+this\\s+directory|git\\s+(?:diff|status|log|branch))(?![A-Za-z]))', re.I),
    ('_MUTATION_INTENT_FALLBACK_RE', r"(?:(?<![A-Za-z])(?:edit|modify|fix|patch|refactor|delete|remove|rewrite|update|write\s+(?:to|into)|apply\s+(?:fix|patch|changes?)|commit|push|merge|rebase)\s+(?:the\s+|this\s+)?(?:file|files|code|bug|line|lines|repo|branch|function|class|module)?(?![A-Za-z])|(?:git\s+(?:commit|push|merge|rebase|checkout|reset))|(?:\u4fee\u6539|\u7f16\u8f91|\u4fee\u590d|\u91cd\u6784|\u5220\u9664|\u65b0\u589e|\u5199\u5165|\u8986\u76d6|\u63d0\u4ea4|\u5408\u5e76|\u63a8\u9001|\u6539\u4e00\u4e0b|\u540c\u610f\u5408\u5165|\u6279\u51c6.{0,30}\u5408\u5165|(?:^|[\uff0c\u3002\uff01\s])\u5408\u5165|\u6682\u4e0d\u5408\u5165|\u6253\s*(?:Release\s*)?Tag|\u4f18\u5316\u4e00\u4e0b.{0,20}(?:table|\u8868\u683c|\u6392\u7248|\u53ef\u89c6\u5316|\u6837\u5f0f|\u5e03\u5c40|UI|\u9875\u9762)|\u589e\u52a0(?:\u4e0a|\u65b0\u7684)|\u505a\u4e00\u4e2a.{0,12}\u6a21\u677f|\u66f4\u65b0\s*(?:readme|\u6587\u6863|\u7ed3\u679c|\u77e9\u9635)|\u62c9\u53d6\u5230\u672c\u5730|\u90e8\u7f72\u6fc0\u6d3b|\u7acb\u5373(?:\u63a8\u8fdb)?\u6267\u884c|\u6267\u884c\s*/compact|\u62c9\u8d77.{0,12}Swarm))", re.I),
    ('_SESSION_REFERENTIAL_FALLBACK_RE', r"(?:\u6240\u6709\u4efb\u52a1\u90fd?(?:\u6267\u884c)?\u5b8c\u6210|\u6307\u6807\u8fbe\u5230|\u4e4b\u524d\u4e0d\u662f\u8ba9\u4f60|\u540c\u4e00\u4e2a\u77e9\u9635|\u8fd9\u51e0\u4e2a|\u4e0a\u9762(?:\u90a3\u4e2a|\u8fd9\u4e9b)|\u521a\u624d|\u521a\u521a|\u6548\u679c\u4e0d\u9519|\u5dee\u8ddd\u8fd8\u662f\u5f88\u5927|\u9a8c\u6536\u5168\u7eff|\u7ee7\u7eed\u63a8\u8fdb|\u5269\u4f59\s*\d*\s*\u9879|\u5f53\u524d\u8fdb\u5ea6|\u4e0b\u4e00\u6b65\u884c\u52a8\u65b9\u6848|\u6253\u5305\u538b\u7f29|\u53d1\u5230\u98de\u4e66|(?<![A-Za-z])(?:all\s+tasks?\s+(?:done|completed?)|as\s+(?:we\s+)?discussed|above\s+tables?|previous\s+round|same\s+matrix)(?![A-Za-z]))", re.I),
    ('_EXPLICIT_BRIDGE_ORCHESTRATION_FALLBACK_RE', r"(?:(?:\u548c|\u4e0e|\u8054\u5408|\u53eb\u4e0a|\u8c03\u7528)\s*(?:agy\s*)?bridge(?:\s*(?:carbo+n|neon|hydrogen|pro))?|(?:\u8054\u5408|\u4ea4\u53c9)(?:\u8bc4\u5ba1|\u6838\u5bf9)|\u7ea2\u84dd\u5bf9\u6297\u8fa9\u8bba|/compact)", re.I),
    ('_SHORT_STATUS_CHECK_RE', r"(?:(?:\u6240\u6709|\u5168\u90e8|\u8fd9\u4e9b)?(?:\u4efb\u52a1|\u4f5c\u4e1a|\u5de5\u4f5c|\u6d4b\u8bd5|\u6784\u5efa|\u5408\u5e76|\u6267\u884c|\u6307\u6807|\u76ee\u6807|\u9636\u6bb5|\u9a8c\u6536).{0,16}(?:\u5b8c\u6210\u4e86?|\u8fbe\u6807\u4e86?|\u8fbe\u5230\u4e86?|\u901a\u8fc7\u4e86?|\u7ed3\u675f\u4e86?|\u641e\u5b9a\u4e86?|\u5168\u7eff\u4e86?)(?:\u5417|\u6ca1\u6709)?|(?<![A-Za-z])(?:all\s+tasks?|metrics?|tests?)\s+(?:done|completed?|passed|met)(?![A-Za-z]))", re.I),
    ('SCOPE_DEPTH_SIGNAL_RE', r"(?:\u8fd9\u51e0\u4e2a|\u8fd9\u4e9b|\u591a\u4e2a|\u6279\u91cf|\u6240\u6709|\u6574\u4e2a|\u5168\u91cf|\u5b8c\u6574|\u6df1\u5165|\u6838\u5fc3\u8981\u70b9|\u4e3a\u4ec0\u4e48|\u6839\u56e0|\u7206\u706b|\u8d8b\u52bf|\u5bf9\u6bd4|\u67b6\u6784\u56fe|\d{3,4}\s*(?:\u5b57|\u8bcd)|\u6df1\u5ea6|\u5168\u9762|\u8be6\u7ec6|\u5f7b\u5e95|\u540e\u7eed|\u5e95\u5c42|\u6743\u5a01|\u5e76\u884c|\u5168\u5c40|\u7aef\u5230\u7aef|(?<![A-Za-z])(?:these|multiple|several|entire|whole|full|deep|core\s+points?|why|root\s+cause|spikes?|trending|comparing|\d{3,4}[-\s]*words?|e2e|in-?depth|thorough|detailed|comprehensive|end-to-end|parallel|holistic)(?![A-Za-z]))", re.I),
    ('_SHORT_EVERYDAY_VERBS_RE', r"(?:\u5bf9\u6bd4|\u6bd4\u8f83(?!\u597d|\u591a|\u5c11|\u5927|\u5c0f|\u9ad8|\u4f4e|\u5feb|\u6162|\u957f|\u77ed|\u7a33|\u96be|\u5408|\u5e38|\u660e|\u9ebb|\u8d35|\u7b80|\u590d)|\u8bc4\u4f30|\u89e3\u91ca|\u603b\u7ed3|\u68b3\u7406|\u6574\u7406|\u590d\u76d8|\u8c03\u7814|\u6da6\u8272)(?:\u4e00\u4e0b|\u4e0b)?", re.I),
    ('EVERYDAY_OFFLOAD_RE', r"(?:(?:\u5bf9\u6bd4|\u6bd4\u8f83(?!\u597d|\u591a|\u5c11|\u5927|\u5c0f|\u9ad8|\u4f4e|\u5feb|\u6162|\u957f|\u77ed|\u7a33|\u96be|\u5408|\u5e38|\u660e|\u9ebb|\u8d35|\u7b80|\u590d)|\u8bc4\u4f30|\u89e3\u91ca|\u603b\u7ed3|\u68b3\u7406|\u6574\u7406|\u590d\u76d8|\u8c03\u7814|\u6da6\u8272)(?:\u4e00\u4e0b|\u4e0b)?|\u4f18\u7f3a\u70b9|\u6280\u672f\u9009\u578b|\u600e\u4e48\u9009|\u9009\u54ea\u4e2a|\u53ef\u884c\u5417|\u9760\u8c31\u5417|\u503c\u4e0d\u503c\u5f97|\u8bb2\u8bb2\u539f\u7406|\u539f\u7406\u662f\u4ec0\u4e48|\u6709\u4ec0\u4e48\u533a\u522b|\u533a\u522b\u662f\u4ec0\u4e48|\u4e3a\u4ec0\u4e48\u4f1a|(?<![\u68c0\u6392\u6838\u5de1\u590d\u5ba1\u8ffd])\u67e5\u4e00\u4e0b|\u641c\u4e00\u4e0b|\u5f52\u7eb3\u4e00\u4e0b|\u5934\u8111\u98ce\u66b4|\u8111\u66b4|\u7ed9\u4e2a\u601d\u8def|\u51fa\u4e2a\u65b9\u6848|\u5217\u4e2a\u65b9\u6848|\u8bbe\u8ba1\u4e00\u4e0b|\u89c4\u5212\u4e00\u4e0b|\u5e2e\u6211(?:\u5199|\u8d77\u8349|\u6da6\u8272|\u6539\u5199|\u6269\u5199|\u7f29\u5199|\u7ffb\u8bd1|\u603b\u7ed3|\u5206\u6790|\u770b\u770b\u8fd9\u4e2a(?:\u65b9\u6848|\u601d\u8def|\u67b6\u6784|\u8bbe\u8ba1|\u6587\u6863|\u62a5\u9519|\u65e5\u5fd7|\u95ee\u9898))|\u5199(?:\u4e00\u6bb5|\u4e00\u4efd|\u4e2a|\u7bc7)[^\n]{0,16}(?:\u90ae\u4ef6|\u5468\u62a5|\u65e5\u62a5|\u6587\u6848|\u5e16\u5b50|\u7b80\u4ecb|\u5927\u7eb2|\u65b9\u6848|\u603b\u7ed3|\u62a5\u544a|\u63d0\u793a\u8bcd|prompt|\u4ecb\u7ecd|\u56de\u590d)|\u7ffb\u8bd1\u6210|\u6539\u5199\u6210|(?:\u6211)?\u662f\u4e0d\u662f[^\n]{0,16}(?:\u9009\u9519|\u7528\u9519|\u641e\u9519|\u7406\u89e3\u9519|\u6f0f\u4e86|\u5c11\u4e86)|\u5e94\u8be5\u9009(?:\u54ea\u4e2a|\u4ec0\u4e48|[A-Za-z0-9_ \t-]{2,24})|\u6362(?:\u6210|\u7528)[^\n]{0,16}(?:\u66f4\u597d|\u884c\u4e0d\u884c|\u5408\u9002\u5417)|\u6709\u6ca1\u6709(?:\u66f4\u591a|\u5176\u4ed6|\u522b\u7684|\u4ec0\u4e48)?(?:\u60f3\u6cd5|\u5efa\u8bae|\u601d\u8def|\u65b9\u6848|\u529e\u6cd5|\u4f18\u5316\u7a7a\u95f4)|(?:\u4f60\u89c9\u5f97|\u4f60\u600e\u4e48\u770b|\u6709\u4ec0\u4e48\u5efa\u8bae|\u7ed9\u70b9\u5efa\u8bae|\u600e\u4e48\u770b\u8fd9\u4e2a|\u8bc4\u4ef7\u4e00\u4e0b|\u81ea\u5df1\u8bc4\u4ef7)|\u8fd8\u6709\u4ec0\u4e48(?:\u6ca1|\u6ca1\u6709|\u9057\u6f0f|\u6f0f\u6389|\u9700\u8981|\u53ef\u4ee5){1,2}(?:\u505a|\u5b8c\u6210|\u8865|\u52a0|\u6539)|(?:\u505a\u5230|\u8fdb\u884c\u5230|\u63a8\u8fdb\u5230)(?:\u54ea\u91cc|\u54ea\u4e00\u6b65|\u4ec0\u4e48\u7a0b\u5ea6)\u4e86|(?:\u90a3\u8fb9|\u63a5\u4e0b\u6765|\u4e0b\u4e00\u6b65)?(?:\u6211)?\u8be5\u600e\u4e48(?:\u64cd\u4f5c|\u505a|\u8d70|\u63a8\u8fdb|\u5904\u7406)|(?:\u4e3a\u4ec0\u4e48|\u4e3a\u5565|\u600e\u4e48\u4f1a)[^\n]{2,80}(?:\u62a5\u9519|\u5931\u8d25|\u5361\u4f4f|\u53d8\u6162|\u4e0d\u884c|\u6ca1\u751f\u6548|\u4e0d\u89e6\u53d1|\u4e22\u4e86|\u4e0d\u4e00\u81f4)|(?:\u4e3a\u4ec0\u4e48\u80fd|\u5982\u4f55\u624d\u80fd)(?:\u5b9e\u73b0|\u505a\u5230)|\u5217(?:\u51fa|\u6e05\u695a)?[^\n]{0,8}\u6e05\u5355|(?:\u6709\u6ca1\u6709|\u8fd8\u6709\u4ec0\u4e48)(?:\u529e\u6cd5|\u65b9\u6848|\u601d\u8def)|\u6839\u56e0\u662f\u4ec0\u4e48|\u600e\u4e48\u5b9a\u4f4d|(?:\u53e6\u5916|\u524d\u63d0\u662f|\u5982\u679c\u6539\u6210)[^\n]{6,48}(?:\u7ee7\u7eed\u4f18\u5316|\u7ec6\u5316|\u600e\u4e48|\u80fd\u4e0d\u80fd|\u884c\u4e0d\u884c)|(?<![A-Za-z])(?:compare\s+\S+|pros\s+and\s+cons|trade[-\s]?offs?|what(?:'s|\s+is)\s+the\s+difference|explain\s+(?:how|why|the\s+difference)|how\s+does\s+\S+[^\n]{0,40}\s+work|brainstorm|summarize|summarise|evaluate\s+(?:whether|if|this|these)|recommend\s+(?:a|an|the|which)|(?:draft|write|polish|rewrite|translate)\s+(?:a|an|this|the|my)\s+(?:[A-Za-z0-9_-]+\s+){0,2}(?:email|summary|outline|post|reply|proposal|report|doc|copy|prompt)|did\s+i\s+(?:pick|choose)\s+the\s+wrong|should\s+i\s+(?:use|switch\s+to|choose)|any\s+(?:other\s+)?(?:ideas?|suggestions?|thoughts?)|what\s+do\s+you\s+think|your\s+thoughts\s+on|what(?:'s|\s+is)\s+(?:left|missing|remaining)|where\s+are\s+we\s+at|what\s+should\s+i\s+do\s+next)(?![A-Za-z]))", re.I),
    ('PASTED_LOG_STACK_RE', r'(?:Traceback\s*\(most\s+recent\s+call\s+last\):|(?:^|\n)\s*File\s+\"[^\"]+\",\s+line\s+\d+|(?:^|\n)\s*at\s+(?:[A-Za-z0-9_.$<>]+\s+)?\(?[^\n:()]+:\d+:\d+\)?|(?:^|\n)[^\n]{1,120}\.(?:cpp|cc|c|hpp|h|ts|tsx|js|jsx|py|rs|go):\d+(?::\d+)?:\s*(?:fatal\s+)?(?:error|warning|note):|Undefined\s+symbols(?:\s+for\s+architecture)?:|AddressSanitizer|ThreadSanitizer|LeakSanitizer|Segmentation\s+fault|(?:^|\n)\s*FAILED\s+[^\s]+::test_[^\n]+|(?:^|\n)\s*(?:RuntimeError|TypeError|ValueError|AttributeError|KeyError|AssertionError|ImportError|ModuleNotFoundError|SyntaxError|OSError|CalledProcessError):)', re.M),
    ('TECHNICAL_DOMAIN_RE', r"(?:\u89e6\u53d1|\u5206\u7c7b\u5668|\u8def\u7531|\u5e76\u53d1|\u9501|\u7f13\u5b58|\u5185\u5b58|\u6027\u80fd|\u5ef6\u8fdf|\u8c03\u5ea6|\u534f\u8bae|\u63a5\u53e3|\u6a21\u5757|\u7cfb\u7edf|\u6a21\u578b|\u6570\u636e\u5e93|\u7d22\u5f15|\u961f\u5217|\u5bb9\u5668|\u90e8\u7f72|\u6784\u5efa|\u7f16\u8bd1|\u6d4b\u8bd5|\u5355\u6d4b|\u56de\u5f52|\u6c99\u7bb1|\u6743\u9650|\u5b89\u5168|\u517c\u5bb9|\u91cd\u6784|\u8fc1\u79fb|\u540c\u6b65|\u5f02\u6b65|\u72b6\u6001\u673a|\u5b88\u62a4\u8fdb\u7a0b|\u63d2\u4ef6|\u94a9\u5b50|\u6743\u91cd|\u8bad\u7ec3|\u63a8\u7406|\u7f51\u683c|\u6750\u8d28|\u7740\u8272\u5668|\u78b0\u649e|\u7269\u7406|\u8fd0\u52a8\u5b66|\u4eff\u771f|\u5e27\u7387|\u7c92\u5b50|(?<![A-Za-z])(?:trigger|classifier|routing|concurrency|lock|cache|memory|latency|throughput|scheduler|protocol|interface|module|system|model|database|index|queue|container|deploy|build|compile|test|regression|sandbox|permission|security|compatibility|refactor|migration|sync|async|state\s+machine|daemon|plugin|hook|shader|mesh|physics|kinematics|simulation|api|cli|sdk|mcp|gpu|cpu|fps|abi|ci|cd)(?![A-Za-z]))", re.I),
    ('OPEN_ENGINEERING_CONSULT_RE', r"(?:\u5efa\u8bae|\u601d\u8def|\u65b9\u6848|\u505a\u6cd5|\u53d6\u820d|\u600e\u4e48\u8d70|\u5982\u4f55\u63a8\u8fdb|\u5982\u4f55\u5904\u7406|\u6bd4\u8f83|\u8bc4\u4ef7|\u8bc4\u4f30|\u5951\u5408|\u6574\u5408|(?<![A-Za-z])(?:architect|trade[-\s]?off|approach|strategy|recommend|how\s+should\s+(?:we|i)|what\s+do\s+you\s+think)(?![A-Za-z]))", re.I),
    ('_STRUCTURAL_REF_RE', r"`[^`\n]{2,64}`|(?:[A-Za-z0-9_.-]{1,40}/)+[A-Za-z0-9_.-]{1,64}|(?<![A-Za-z0-9_.-])[A-Za-z0-9_.-]{1,48}\.(?:py|ts|tsx|js|jsx|go|rs|java|cpp|c|h|hpp|json|ya?ml|toml|md|txt|rst|csv|log|sh|html|css)(?![A-Za-z0-9_.-])", re.I),
    ('EVERYDAY_ITERATIVE_REFINEMENT_RE', r"(?:\u53e6\u5916|\u524d\u63d0\u662f|\u5982\u679c\u6539\u6210)[^\n]{6,48}(?:\u7ee7\u7eed\u4f18\u5316|\u7ec6\u5316|\u600e\u4e48|\u80fd\u4e0d\u80fd|\u884c\u4e0d\u884c)", re.I),
    ('TRIVIAL_LOCAL_RE', r"^\s*(?:(?:\u4f60\u597d|\u60a8\u597d|hi|hello|hey|ok|okay|\u597d\u7684|\u597d|\u884c|\u55ef|\u6536\u5230|\u8c22\u8c22|\u611f\u8c22|\u7ee7\u7eed|\u7ee7\u7eed\u5427|\u91cd\u8bd5|\u518d\u8bd5\u4e00\u6b21|\u597d\u4e86|\u91cd\u542f\u4e86|\u8dd1\u901a\u4e86|\u786e\u8ba4|\u660e\u767d|\u4e86\u89e3|\u77e5\u9053\u4e86|\u8d5e|\u5389\u5bb3|\u68d2|continue|go|yes|no|done|lgtm|proceed|ship\s+it|\u5bf9|\u5bf9\u7684|\u53ef\u4ee5|\u6ca1\u95ee\u9898|\u8df3\u8fc7|\u7b97\u4e86)[!\uff01\u3002.~\uff5e?\uff1f\s]*|(?:git\s+(?:status|diff|log|add|commit|push|pull|branch|checkout)|(?:\u8fd0\u884c|\u8dd1\u4e00\u4e0b|\u6267\u884c)\s*(?:\u6d4b\u8bd5|\u5355\u6d4b|pytest|unittest|npm\s+test|git\s+\w+)|\u63d0\u4ea4(?:\u5e76|\u4e00\u4e0b)?\s*(?:push|\u4ee3\u7801)?|push\s*\u4e00\u4e0b|\u770b\u4e0b?\s*git\s*\u72b6\u6001)[^\n]{0,40}|(?:ls|cat|head|tail|pwd|cd|mkdir|rm|mv|cp|chmod|pkill|kill|ps|htop|nvidia-smi|docker\s+ps|rg|grep)(?:\s+(?!(?:and|then|please|audit|review|explain|analyze|analyse|compare|summarize|summarise|refactor|check|inspect)\b)[^\s\u4e00-\u9fff]{1,48}){0,6}\s*)$", re.I),
    ('USER_REQUEST_RE', r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.I | re.S),
    ('CONTEXT_SUMMARY_RE', r"<CONTEXT_SUMMARY>.*?</CONTEXT_SUMMARY>", re.I | re.S),
    ('_EMAIL_RE', r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", 0),
    ('_HOST_PATH_RE', '(?:(?:/home|/public|/tmp|/Users|/root|/var|/opt|/mnt|/run/user)|~)(?:/[^\\s\\"\'`<>|;,)\\]]*)+/?|(?:/home|/public|/tmp|/Users|/root|/var|/opt|/mnt|/run/user)/?', 0),
    ('_DEVTOOLS_WS_RE', r"^/devtools/browser/[A-Za-z0-9._-]+$", 0),
    ('VISUAL_ARTIFACT_INTENT_RE', r"(?:\b(?:draw|create|generate|design|render|sketch|illustrate|make)\s+(?:a|an|the)?\s*(?:[a-z0-9_-]+\s+){0,3}(?:svg|mermaid|diagram|flowchart|architecture\s+(?:diagram|drawing|chart|visual)|illustration|infographic|wireframe|sequence\s+diagram|block\s+diagram)\b|\b(?:svg|architecture\s+drawing|system\s+diagram|sequence\s+diagram|flowchart|illustration)\b|(?:\u753b|\u7ed8\u5236|\u751f\u6210|\u8bbe\u8ba1)[^\n]{0,14}(?:\u56fe|\u67b6\u6784|\u6d41\u7a0b|\u793a\u610f|\u63d2\u753b|\u77e2\u91cf)|(?:\u67b6\u6784\u56fe|\u6d41\u7a0b\u56fe|\u793a\u610f\u56fe|\u65f6\u5e8f\u56fe|\u72b6\u6001\u56fe|\u77e2\u91cf\u56fe|\u63d2\u753b))", re.I),
    ('_ENV_ASSIGN_RE', r"^[A-Za-z_][A-Za-z0-9_]*=.*", 0),
    ('_PYTHON_BIN_RE', r"^python(?:\d+(?:\.\d+)*)?$", 0),
    ('_FANOUT_RE', r"\u5e76\u884c|fanout|\u591a(?:\u4e2a|\u79cd)(?:\u65b9\u6848|\u65b9\u5411|\u601d\u8def|\u9009\u9879)|(?:multi-?option|parallel)", re.I),
)
for _rx_name, _rx_pat, _rx_fl in _REGEX_SPECS:
    globals()[_rx_name] = _LazyRegex(_rx_pat, _rx_fl)
HEAVY_INTENT_RE, NEGATION_PREFIX_RE = STRONG_HEAVY_RE, NEGATION_CLAUSE_RE

_GUARD_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if _GUARD_REPO_ROOT not in sys.path:
    sys.path.insert(0, _GUARD_REPO_ROOT)
from _bridge_util import (  # noqa: E402
    _devtools_active_port_candidates, _ensure_secure_dir, _local_today_str,
    _parse_proc_cmdline_conversation, _parse_proc_stat_entry, _probe_tcp_loopback,
    _resolve_funnel_max_archives as _funnel_max_archives, _resolve_funnel_max_bytes as _funnel_max_bytes,
    _rotate_funnel_if_needed, _utc_now_iso, flock_exclusive as _flock_ex, flock_unlock as _flock_un,
    load_guard_config_file, make_ancestor_resolver as _make_ancestor_resolver,
)

_resolve_agy_ancestor_identity = _make_ancestor_resolver(lambda: _PROC_ROOT)


def _sanitize_text(text: str) -> str:
    return _HOST_PATH_RE.sub("[REDACTED_PATH]", _EMAIL_RE.sub("[REDACTED_EMAIL]", str(text))) if text else ""

def _home_dir() -> str: return os.path.expanduser("~")
def _cache_root() -> str:
    ov = str(os.environ.get("AGY_GUARD_CACHE_DIR") or "").strip()
    return os.path.expanduser(ov) if ov else os.path.join(_home_dir(), ".cache", "agy-guard")
def _sessions_dir() -> str: return os.path.join(_cache_root(), "sessions")
def _session_map_dir() -> str: return os.path.join(_cache_root(), "session_map")
def _error_log_path() -> str: return os.path.join(_cache_root(), "guard_errors.log")

def _realpath_fallback(path_str: str) -> str:
    try: return os.path.realpath(os.path.expanduser(path_str))
    except OSError: return path_str

def _extract_payload_cwd(payload: Optional[Dict[str, Any]]) -> str:
    cwd = ""
    if isinstance(payload, dict):
        cwd = str(payload.get("cwd") or "").strip()
        if not cwd and isinstance(payload.get("workspacePaths"), list) and payload["workspacePaths"]:
            cwd = str(payload["workspacePaths"][0] or "").strip()
    if not cwd:
        try: cwd = os.getcwd()
        except OSError: cwd = "/"
    return _realpath_fallback(cwd)

def _sha256_short(raw: str, n: int = 12) -> str:
    return hashlib.sha256(raw.encode("utf-8", errors="ignore")).hexdigest()[:n]

def _workspace_hash(payload: Optional[Dict[str, Any]] = None) -> str:
    return _sha256_short(_extract_payload_cwd(payload), 12)

def _env_cache_path(cwd: str = "") -> str:
    base = cwd.strip() if isinstance(cwd, str) else ""
    if not base:
        try: base = os.getcwd()
        except OSError: base = "/"
    return os.path.join(_cache_root(), f"env_{_sha256_short(_realpath_fallback(base), 12)}.json")

def _resolve_bridge_root() -> str:
    raw = os.environ.get("AGY_GEMINI_BRIDGE_ROOT", "").strip() or os.environ.get("AGY_BRIDGE_ROOT", "").strip() or os.path.join(_home_dir(), ".local", "share", "agy-gemini-bridge", "bridge_work")
    return os.path.abspath(os.path.expanduser(raw))

def _resolve_telemetry_dir() -> str:
    env_dir = os.environ.get("AGY_BRIDGE_TELEMETRY_DIR", "").strip()
    return os.path.abspath(os.path.expanduser(env_dir)) if env_dir else os.path.join(os.path.dirname(_resolve_bridge_root()), "telemetry")

def _telemetry_file_path() -> str:
    return os.path.join(_resolve_telemetry_dir(), "guard_funnel.jsonl")

def _log_guard_error(platform: str, event: str, exc: BaseException) -> None:
    with contextlib.suppress(Exception):
        os.makedirs(_cache_root(), mode=0o700, exist_ok=True)
        with open(_error_log_path(), "a", encoding="utf-8") as fh:
            fh.write(f"{_utc_now_iso()} [{platform}:{event}] {type(exc).__name__}: {_sanitize_text(str(exc))[:300]}\n")

def _allow_response(platform: str, event: Optional[str]) -> Dict[str, Any]:
    if event == "PreToolUse":
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"}} if platform == "claude" else {"decision": "allow"}
    return {}

def _deny_response(platform: str, reason: str) -> Dict[str, Any]:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}} if platform == "claude" else {"decision": "deny", "reason": reason}

def _hook_msg_response(platform: str, event_name: str, message: str) -> Dict[str, Any]:
    return {"hookSpecificOutput": {"hookEventName": event_name, "additionalContext": message}} if platform == "claude" else {"injectSteps": [{"systemMessage": {"systemMessage": message}}]}

def _prompt_nudge_response(platform: str, message: str) -> Dict[str, Any]: return _hook_msg_response(platform, "UserPromptSubmit", message)
def _post_tool_nudge_response(platform: str, message: str) -> Dict[str, Any]: return _hook_msg_response(platform, "PostToolUse", message)


_BROWSER_POLICY_ALIASES = {"existing-only": "existing-only", "reuse-existing": "existing-only", "no-launch": "existing-only", "existing-first": "existing-first", "auto": "existing-first", "warm-pool": "warm-pool", "warmpool": "warm-pool"}
_TRUTHY = ("1", "true", "on", "yes")
_FALSY = ("0", "false", "off", "no")


def _normalize_browser_policy(raw: Any, default: str = "existing-first") -> str:
    return _BROWSER_POLICY_ALIASES.get(str(raw or "").strip().lower().replace("_", "-"), default)


def _normalize_trigger_sensitivity(raw: Any, default: str = DEFAULT_TRIGGER_SENSITIVITY) -> str:
    cleaned = str(raw or "").strip().lower().replace("_", "-")
    return cleaned if cleaned in VALID_TRIGGER_SENSITIVITIES else default


def _should_spawn_warm_daemon(opts: Dict[str, Any]) -> bool:
    if os.environ.get("AGY_BRIDGE_AUTO_WARM", "").strip().lower() in _FALSY or os.environ.get("AGY_BRIDGE_NO_LAUNCH", "").strip().lower() in _TRUTHY:
        return False
    return opts.get("browser_policy", "existing-first") != "existing-only" and bool(opts.get("auto_warm_daemon", False))


_DEFAULT_GUARD_OPTS: Dict[str, Any] = {
    "cum_lines_soft": CUM_LINES_SOFT_LIMIT, "cum_lines_hard": CUM_LINES_HARD_LIMIT,
    "cum_bytes_soft": CUM_BYTES_SOFT_LIMIT, "cum_bytes_hard": CUM_BYTES_HARD_LIMIT,
    "per_file_slice_promote_lines": 400, "warn_once_deny": False, "everyday_auto": True,
    "autopilot": True, "background_dispatch": True, "browser_policy": "existing-first",
    "trigger_sensitivity": DEFAULT_TRIGGER_SENSITIVITY, "auto_warm_daemon": False,
    "default_everyday_model": "4 Hydrogen", "default_everyday_thinking": "High",
    "default_engineering_model": None, "default_engineering_thinking": None,
    "existing_attached_bg_dispatch": False, "bg_dispatch_max_chars": 4000,
    "local_llm_auto": True, "local_llm_url": "http://127.0.0.1:11435/v1/chat/completions",
    "local_llm_model": "Qwen3.5-4B-RLVR-v3.2.2-Soup-Q4_K_M",
    "local_llm_max_chars": 6000, "local_llm_short_qa_max_chars": 2500, "local_llm_health_ttl_s": 30,
    "gemini_account_indices": [], "gemini_account_urls": [], "per_account_max_tabs": 3,
    "per_account_max_heavy_tabs": 2, "account_rate_limit_cooldown_s": 900,
    "model_cascade_enabled": True, "allow_local_heavy_fallback": False,
    "api_pool_enabled": False, "api_pool_base_url": "", "api_pool_key_env": "AGY_GEMINI_API_KEY",
    "api_pool_key_env_fallbacks": ["AGY_GEMINI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"],
    "api_pool_model": "gemini-2.5-pro", "response_cache_ttl_s": 900,
    "inline_payload_max_bytes": 49152, "hybrid_small_file_inline_bytes": 16384,
    "upload_stall_fast_fail_s": 12, "reingest_max_chars": 6000, "reingest_mode": "structured_digest",
    "compact_output_default": True, "predispatch_tiers": ["everyday", "research", "heavy_explicit"],
    "extra_whitelist_segments": (),
}
_INT_OPT_MINS = (
    ("bg_dispatch_max_chars", 256), ("local_llm_max_chars", 256), ("local_llm_short_qa_max_chars", 128),
    ("local_llm_health_ttl_s", 1), ("per_account_max_tabs", 1), ("per_account_max_heavy_tabs", 1),
    ("account_rate_limit_cooldown_s", 10), ("inline_payload_max_bytes", 1024),
    ("hybrid_small_file_inline_bytes", 1024), ("upload_stall_fast_fail_s", 2), ("reingest_max_chars", 500),
)
_BOOL_OPTS = ("everyday_auto", "autopilot", "background_dispatch", "existing_attached_bg_dispatch", "local_llm_auto", "model_cascade_enabled", "allow_local_heavy_fallback", "api_pool_enabled", "compact_output_default")
_STR_OPTS = ("default_everyday_model", "default_everyday_thinking", "default_engineering_model", "default_engineering_thinking", "local_llm_url", "local_llm_model", "api_pool_base_url", "api_pool_key_env", "api_pool_model", "reingest_mode")
_ENV_BOOL_OPTS = (
    ("AGY_BRIDGE_EVERYDAY_AUTO", "everyday_auto"), ("AGY_BRIDGE_AUTOPILOT", "autopilot"),
    ("AGY_BRIDGE_BG_DISPATCH", "background_dispatch"), ("AGY_BRIDGE_AUTO_WARM", "auto_warm_daemon"),
    ("AGY_BRIDGE_EXISTING_ATTACHED_BG_DISPATCH", "existing_attached_bg_dispatch"), ("AGY_BRIDGE_LOCAL_LLM_AUTO", "local_llm_auto"),
)


def _load_guard_config_options() -> Dict[str, Any]:
    """Load optional thresholds, autopilot flags, warn_once_deny, and extra whitelist segments from guard.json."""
    opts: Dict[str, Any] = {k: (list(v) if isinstance(v, list) else v) for k, v in _DEFAULT_GUARD_OPTS.items()}
    explicit_auto_warm: Optional[bool] = None
    data = load_guard_config_file()
    if data:
        th = data.get("thresholds")
        if isinstance(th, dict):
            for k in ("cum_lines_soft", "cum_lines_hard", "cum_bytes_soft", "cum_bytes_hard", "per_file_slice_promote_lines"):
                if (val := _to_int(th.get(k))) is not None and val > 0:
                    opts[k] = val
        opts["warn_once_deny"] = bool(data.get("warn_once_deny", False))
        for k in _BOOL_OPTS:
            if k in data:
                opts[k] = bool(data.get(k))
        if data.get("browser_policy") is not None:
            opts["browser_policy"] = _normalize_browser_policy(data.get("browser_policy"))
        if data.get("trigger_sensitivity") is not None:
            opts["trigger_sensitivity"] = _normalize_trigger_sensitivity(data.get("trigger_sensitivity"))
        if "auto_warm_daemon" in data and data.get("auto_warm_daemon") is not None:
            explicit_auto_warm = bool(data.get("auto_warm_daemon"))
            opts["auto_warm_daemon"] = explicit_auto_warm
        else:
            opts["auto_warm_daemon"] = opts["browser_policy"] == "warm-pool"
        for k in _STR_OPTS:
            if isinstance(data.get(k), str) and data[k].strip():
                opts[k] = data[k].strip()
        for k, min_v in _INT_OPT_MINS:
            if (pv := _to_int(data.get(k))) is not None and pv >= min_v:
                opts[k] = pv
        if isinstance(data.get("gemini_account_indices"), list):
            opts["gemini_account_indices"] = [int(x) for x in data["gemini_account_indices"] if _to_int(x) is not None and int(x) >= 0]
        if isinstance(data.get("gemini_account_urls"), list):
            opts["gemini_account_urls"] = [str(x).strip() for x in data["gemini_account_urls"] if isinstance(x, str) and x.strip()]
        if isinstance(data.get("api_pool_key_env_fallbacks"), list):
            fb = list(dict.fromkeys(x.strip() for x in data["api_pool_key_env_fallbacks"] if isinstance(x, str) and x.strip()))
            if fb:
                opts["api_pool_key_env_fallbacks"] = fb
        if (pct := _to_int(data.get("response_cache_ttl_s"))) is not None and pct >= 0:
            opts["response_cache_ttl_s"] = min(86400, pct)
        if isinstance(data.get("predispatch_tiers"), list):
            tiers = [x.strip().lower() for x in data["predispatch_tiers"] if isinstance(x, str) and x.strip().lower() in ("everyday", "research", "heavy_explicit")]
            if tiers:
                opts["predispatch_tiers"] = tiers
        if isinstance(data.get("extra_whitelist_segments"), list):
            opts["extra_whitelist_segments"] = tuple(str(x).strip().replace("\\", "/") for x in data["extra_whitelist_segments"] if isinstance(x, str) and x.strip())

    env_bp = os.environ.get("AGY_BRIDGE_BROWSER_POLICY", "").strip().lower().replace("_", "-")
    if env_bp in _BROWSER_POLICY_ALIASES:
        opts["browser_policy"] = _BROWSER_POLICY_ALIASES[env_bp]
        if explicit_auto_warm is None:
            opts["auto_warm_daemon"] = opts["browser_policy"] == "warm-pool"
    if os.environ.get("AGY_BRIDGE_NO_LAUNCH", "").strip().lower() in _TRUTHY:
        opts["browser_policy"] = "existing-only"
    env_sens = os.environ.get("AGY_BRIDGE_TRIGGER_SENSITIVITY", "").strip().lower()
    if env_sens in VALID_TRIGGER_SENSITIVITIES:
        opts["trigger_sensitivity"] = env_sens
    for env_k, opt_k in _ENV_BOOL_OPTS:
        raw_ev = os.environ.get(env_k, "").strip().lower()
        if raw_ev in _FALSY:
            opts[opt_k] = False
        elif raw_ev in _TRUTHY:
            opts[opt_k] = True
    if opts["browser_policy"] == "existing-only":
        opts["auto_warm_daemon"] = False
    for env_k, opt_k in (("AGY_BRIDGE_LLM_URL", "local_llm_url"), ("AGY_BRIDGE_LLM_MODEL", "local_llm_model")):
        if (val := os.environ.get(env_k, "").strip()):
            opts[opt_k] = val
    return opts


def _load_autopilot_module() -> Any:
    """Lazily import repo-root autopilot.py only when autopilot mode is active."""
    try:
        if _GUARD_REPO_ROOT and _GUARD_REPO_ROOT not in sys.path:
            sys.path.insert(0, _GUARD_REPO_ROOT)
        import autopilot  # type: ignore
        return autopilot
    except Exception:
        return None


def _resolve_mode() -> str:
    env_mode = os.environ.get("AGY_BRIDGE_GUARD_MODE", "").strip().lower()
    if env_mode in VALID_MODES:
        return env_mode
    cfg_mode = str(load_guard_config_file().get("mode", "")).strip().lower()
    return cfg_mode if cfg_mode in VALID_MODES else "shadow"


def _is_exempt() -> bool:
    return any(os.environ.get(name) == "1" for name in EXEMPT_ENV_VARS)


def _sweep_stale_dir(dir_path: str, *, now: float, ttl: float, exts: Tuple[str, ...], tmp_prefix: str = ".tmp_", prefix: str = "", collect_live: bool = False) -> List[Tuple[float, str]]:
    live: List[Tuple[float, str]] = []
    if not os.path.isdir(dir_path):
        return live
    with contextlib.suppress(OSError), os.scandir(dir_path) as it:
        for entry in it:
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            name, age = entry.name, now - st.st_mtime
            if name.startswith(tmp_prefix) and age > 60:
                with contextlib.suppress(OSError):
                    os.unlink(entry.path)
            elif age > ttl and name.endswith(exts) and not name.startswith(".") and (not prefix or name.startswith(prefix)):
                with contextlib.suppress(OSError):
                    os.unlink(entry.path)
            elif collect_live and name.endswith(".json") and not name.startswith("."):
                live.append((st.st_mtime, entry.path))
    return live


def _opportunistic_cleanup(now: float) -> None:
    _sweep_stale_dir(_cache_root(), now=now, ttl=ENV_CACHE_TTL_SECONDS, exts=(".json",), tmp_prefix=".tmp_env_", prefix="env_")
    live_json = _sweep_stale_dir(_sessions_dir(), now=now, ttl=SESSION_TTL_SECONDS, exts=(".json", ".lock"), collect_live=True)
    if len(live_json) > MAX_SESSION_FILES:
        live_json.sort(key=lambda item: item[0])
        for _, path in live_json[: len(live_json) - MAX_SESSION_FILES]:
            for victim in (path, os.path.join(os.path.dirname(path), f".{os.path.basename(path)}.lock")):
                with contextlib.suppress(OSError):
                    os.unlink(victim)
    _sweep_stale_dir(_session_map_dir(), now=now, ttl=SESSION_MAP_TTL_SECONDS, exts=(".json",))


def _write_json_0600(dir_path: str, target_path: str, encoded: bytes, *, prefix: str = ".tmp_", fsync: bool = False) -> None:
    tmp_path, fd = "", None
    try:
        for _ in range(16):
            cand = os.path.join(dir_path, f"{prefix}{os.getpid()}_{os.urandom(6).hex()}")
            try:
                fd, tmp_path = os.open(cand, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), cand
                break
            except FileExistsError:
                continue
        if fd is None:
            raise FileExistsError(f"Unable to allocate temp file in {dir_path}")
        try:
            with contextlib.suppress(OSError):
                os.chmod(tmp_path, 0o600)
            view, written = memoryview(encoded), 0
            while written < len(encoded):
                written += os.write(fd, view[written:])
            if fsync:
                os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_path, target_path)
        tmp_path = ""
    finally:
        if tmp_path:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)


def _write_session_map(*, session_hash: str, workspace_hash: str, latest_decision_id: Optional[str] = None, preserve_existing_decision_id: bool = False) -> None:
    """Atomically write session_map/<agy_pid>_<starttime>.json for multi-session attribution."""
    if not session_hash:
        return
    with contextlib.suppress(Exception):
        agy_pid, starttime, _conv_id = _resolve_agy_ancestor_identity()
        smap_dir = _session_map_dir()
        _ensure_secure_dir(smap_dir)
        safe_start = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(starttime or "noproc")) or "noproc"
        target_path = os.path.join(smap_dir, f"{int(agy_pid)}_{safe_start}.json")
        eff_dec = str(latest_decision_id).strip() if latest_decision_id else None
        if eff_dec is None and preserve_existing_decision_id and os.path.isfile(target_path):
            with contextlib.suppress(Exception), open(target_path, "r", encoding="utf-8") as fh:
                prev = json.load(fh)
                if isinstance(prev, dict) and prev.get("session_hash") == session_hash and str(prev.get("latest_decision_id") or "").strip():
                    eff_dec = str(prev["latest_decision_id"]).strip()
        payload = {"agy_pid": int(agy_pid), "starttime": str(starttime), "session_hash": str(session_hash), "workspace_hash": str(workspace_hash), "latest_decision_id": eff_dec, "updated_ts": time.time()}
        _write_json_0600(smap_dir, target_path, (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
        _sweep_stale_dir(smap_dir, now=time.time(), ttl=SESSION_MAP_TTL_SECONDS, exts=(".json",))


def _session_key_filename(platform: str, payload: Dict[str, Any]) -> str:
    conv_id = str(os.environ.get("AGY_GUARD_ROOT_SESSION") or payload.get("conversationId") or payload.get("session_id") or "default").strip() or "default"
    root_hash = _sha256_short(_extract_payload_cwd(payload), 12)
    key_digest = _sha256_short(f"{platform}:{conv_id}:{root_hash}", 12)
    safe_conv = re.sub(r"[^A-Za-z0-9_-]+", "_", conv_id).strip("_")[:32] or "default"
    return f"{platform}_{safe_conv}_{root_hash}_{key_digest}.json"


def _default_state(platform: str) -> Dict[str, Any]:
    return {
        "version": 3, "platform": platform, "updated_at": time.time(), "large_files": [], "large_file_ids": [],
        "cum_read_lines": 0, "cum_read_bytes": 0, "file_read_lines": {}, "budget_soft_nudged": False,
        "pending_post_nudge": None, "carryover_nudge_msg": None, "soft_warned_episode": 0, "nudged_tasks": [],
        "override_local_only": False, "repo_planning_active": False, "bridge_status": "idle", "bridge_started_at": None,
        "bridge_in_flight_bg": False, "episode_id": 1, "last_collected_at": None, "last_decision_id": None,
        "pending_collect_audit": False, "seen_tool_ids": [], "seen_eval_prompt_hashes": [], "prompt_turns": 0, "last_drift_hint_turn": 0,
    }


def _normalize_state(raw: Any, platform: str) -> Dict[str, Any]:
    st = _default_state(platform)
    if not isinstance(raw, dict):
        return st
    for k in ("large_files", "large_file_ids"):
        if isinstance(raw.get(k), list):
            st[k] = list(dict.fromkeys(str(x) for x in raw[k] if isinstance(x, str)))
    for k in ("cum_read_lines", "cum_read_bytes", "soft_warned_episode", "prompt_turns", "last_drift_hint_turn"):
        if (iv := _to_int(raw.get(k))) is not None and iv >= 0:
            st[k] = iv
    if isinstance(raw.get("file_read_lines"), dict):
        st["file_read_lines"] = {k[:24]: iv for k, v in list(raw["file_read_lines"].items())[-MAX_TRACKED_FILES:] if isinstance(k, str) and k and (iv := _to_int(v)) is not None and iv >= 0}
    for k in ("budget_soft_nudged", "override_local_only", "repo_planning_active", "bridge_in_flight_bg", "pending_collect_audit"):
        st[k] = bool(raw.get(k, False))
    ppn = raw.get("pending_post_nudge")
    if isinstance(ppn, dict) and isinstance(ppn.get("msg"), str) and ppn["msg"].strip():
        st["pending_post_nudge"] = {"kind": str(ppn.get("kind") or "soft"), "msg": ppn["msg"][:800]}
    if isinstance(raw.get("carryover_nudge_msg"), str) and raw["carryover_nudge_msg"].strip():
        st["carryover_nudge_msg"] = raw["carryover_nudge_msg"][:800]
    if isinstance(raw.get("nudged_tasks"), list):
        st["nudged_tasks"] = [str(x) for x in raw["nudged_tasks"] if isinstance(x, str)]
    rs = raw.get("bridge_status")
    st["bridge_status"] = rs if (isinstance(rs, str) and rs in VALID_BRIDGE_STATUSES) else ("in_progress" if raw.get("bridge_in_progress") else "idle")
    for k in ("bridge_started_at", "last_collected_at"):
        if isinstance(raw.get(k), (int, float)) and not isinstance(raw[k], bool):
            st[k] = float(raw[k])
    ep = _to_int(raw.get("episode_id"))
    st["episode_id"] = ep if (ep is not None and (ep >= 1 or (ep == 0 and st["bridge_status"] == "in_progress"))) else 1
    if isinstance(raw.get("last_decision_id"), str) and raw["last_decision_id"].strip():
        st["last_decision_id"] = raw["last_decision_id"].strip()
    if isinstance(raw.get("seen_tool_ids"), list):
        st["seen_tool_ids"] = [str(x) for x in raw["seen_tool_ids"] if isinstance(x, str)][-MAX_SEEN_TOOL_IDS:]
    if isinstance(raw.get("seen_eval_prompt_hashes"), list):
        st["seen_eval_prompt_hashes"] = [str(x) for x in raw["seen_eval_prompt_hashes"] if isinstance(x, str)][-16:]
    return st


def _fit_state_size(state: Dict[str, Any]) -> bytes:
    state["updated_at"] = time.time()
    state["seen_tool_ids"] = state.get("seen_tool_ids", [])[-MAX_SEEN_TOOL_IDS:]
    state["seen_eval_prompt_hashes"] = state.get("seen_eval_prompt_hashes", [])[-16:]
    frl = state.get("file_read_lines")
    if isinstance(frl, dict) and len(frl) > MAX_TRACKED_FILES:
        state["file_read_lines"] = dict(sorted(frl.items(), key=lambda kv: kv[1], reverse=True)[:MAX_TRACKED_FILES])
    enc = lambda: json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    encoded = enc()
    if len(encoded) <= MAX_SESSION_BYTES:
        return encoded
    state["nudged_tasks"], state["seen_tool_ids"] = list(state.get("nudged_tasks", []))[-20:], list(state.get("seen_tool_ids", []))[-16:]
    if isinstance(state.get("file_read_lines"), dict) and len(state["file_read_lines"]) > 16:
        state["file_read_lines"] = dict(sorted(state["file_read_lines"].items(), key=lambda kv: kv[1], reverse=True)[:16])
    large, large_ids = list(state.get("large_files", [])), list(state.get("large_file_ids", []))
    while len(encoded) > MAX_SESSION_BYTES and len(large) > 3:
        large, large_ids = large[len(large) // 2:], large_ids[len(large_ids) // 2:]
        state["large_files"], state["large_file_ids"] = large, large_ids
        encoded = enc()
    if len(encoded) > MAX_SESSION_BYTES:
        state.update({"large_files": large[-3:], "large_file_ids": large_ids[-3:], "nudged_tasks": state["nudged_tasks"][-5:], "seen_tool_ids": state["seen_tool_ids"][-8:], "pending_post_nudge": None, "carryover_nudge_msg": None})
        encoded = enc()
    return encoded


def _with_session_state(platform: str, payload: Dict[str, Any], callback: Callable[[Dict[str, Any]], Tuple[Any, bool]]) -> Any:
    cache_dir, sess_dir = _cache_root(), _sessions_dir()
    _ensure_secure_dir(cache_dir)
    _ensure_secure_dir(sess_dir)
    filename = _session_key_filename(platform, payload)
    state_path, lock_path = os.path.join(sess_dir, filename), os.path.join(sess_dir, f".{filename}.lock")
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        with contextlib.suppress(OSError):
            os.chmod(lock_path, 0o600)
        _flock_ex(lock_fd)
        try:
            raw_state: Any = None
            if os.path.isfile(state_path):
                with contextlib.suppress(Exception), open(state_path, "r", encoding="utf-8") as fh:
                    raw_state = json.load(fh)
            state = _normalize_state(raw_state, platform)
            result, modified = callback(state)
            if modified:
                _write_json_0600(sess_dir, state_path, _fit_state_size(state), fsync=(os.environ.get("AGY_GUARD_FSYNC", "0") == "1"))
            return result
        finally:
            _flock_un(lock_fd)
    finally:
        os.close(lock_fd)


def _peek_session_episode_id(platform: str, payload: Dict[str, Any]) -> Optional[int]:
    state_path = os.path.join(_sessions_dir(), _session_key_filename(platform, payload))
    if not os.path.isfile(state_path):
        return None
    try:
        with open(state_path, "r", encoding="utf-8") as fh:
            return int(_normalize_state(json.load(fh), platform)["episode_id"])
    except Exception:
        return None


def _is_truthy_flag(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val == 1
    return isinstance(val, str) and val.strip().lower() in ("1", "true", "yes", "on")


def _is_synthetic(payload: Optional[Dict[str, Any]] = None) -> bool:
    return _is_truthy_flag(os.environ.get("AGY_BRIDGE_SYNTHETIC", "")) or (isinstance(payload, dict) and _is_truthy_flag(payload.get("synthetic")))


def _record_funnel_event(event: Dict[str, Any], payload: Optional[Dict[str, Any]] = None, *, platform: str = "agy") -> None:
    event_name = str(event.get("event") or event.get("event_type") or "unknown")
    try:
        telem_path = _telemetry_file_path()
        telem_dir = os.path.dirname(telem_path)
        os.makedirs(telem_dir, exist_ok=True)
        ts_now, ws_hash = _utc_now_iso(), _workspace_hash(payload)
        sess_hash = _sha256_short(_session_key_filename(platform, payload), 16) if isinstance(payload, dict) else ""
        ep_raw = event.get("episode_id")
        clean_event: Dict[str, Any] = {
            "schema_version": FUNNEL_SCHEMA_VERSION, "event_id": _uuid4_str(), "ts": ts_now, "ts_utc": ts_now,
            "date_local": _local_today_str(), "event": event_name, "workspace_hash": ws_hash, "session_hash": sess_hash,
            "episode_id": int(ep_raw) if isinstance(ep_raw, int) and not isinstance(ep_raw, bool) else None,
            "mode": str(event.get("mode") or _resolve_mode()), "synthetic": _is_synthetic(payload),
            "guard_version": GUARD_VERSION, "policy_version": POLICY_VERSION,
        }
        reserved = frozenset(clean_event)
        for k, v in event.items():
            if k not in reserved:
                clean_event[k] = _sanitize_text(v) if isinstance(v, str) else v

        lock_path, max_bytes = os.path.join(telem_dir, ".guard_funnel.lock"), _funnel_max_bytes()
        try:
            coalesce_win = max(0.0, float(os.environ.get("AGY_GUARD_COALESCE_WINDOW_S", "60").strip()))
        except ValueError:
            coalesce_win = 60.0
        can_coalesce = coalesce_win > 0.0 and event_name == "guard_decision" and clean_event.get("action") == "would_deny" and clean_event.get("mode") in ("advisory", "shadow") and bool(clean_event.get("reason")) and bool(sess_hash)
        wrote_via_coalescer = False
        if can_coalesce:
            try:
                from _bridge_util import append_jsonl_coalesced as _append_coalesced
                clean_event["ts_epoch"] = time.time()
                _rotate_funnel_if_needed(telem_path, max_bytes)
                _append_coalesced(telem_path, clean_event, coalesce_key=("would_deny", clean_event.get("reason"), sess_hash), window_s=coalesce_win, lock_path=lock_path)
                wrote_via_coalescer = True
            except Exception:
                wrote_via_coalescer = False

        if not wrote_via_coalescer:
            line = json.dumps(clean_event, ensure_ascii=False, separators=(",", ":")) + "\n"
            lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                with contextlib.suppress(OSError):
                    os.chmod(lock_path, 0o600)
                _flock_ex(lock_fd)
                try:
                    _rotate_funnel_if_needed(telem_path, max_bytes)
                    with open(telem_path, "a", encoding="utf-8") as fh:
                        fh.write(line)
                        fh.flush()
                        if os.environ.get("AGY_GUARD_FSYNC", "0") == "1":
                            os.fsync(fh.fileno())
                finally:
                    _flock_un(lock_fd)
            finally:
                os.close(lock_fd)

        if event_name in ("guard_decision", "prompt_nudge") and sess_hash:
            dec_id = str(clean_event.get("decision_id") or "").strip() or None
            _write_session_map(session_hash=sess_hash, workspace_hash=ws_hash, latest_decision_id=dec_id, preserve_existing_decision_id=(dec_id is None))
    except Exception as exc:
        _log_guard_error(str(event.get("platform") or platform), event_name, exc)


def _parse_devtools_active_port_file(target: str) -> Dict[str, Any]:
    invalid = {"present": True, "valid": False, "reachable": False, "port": None}
    try:
        with open(target, "rb") as fh:
            raw = fh.read(4096)
        if not raw or b"\r" in raw or b"\x00" in raw:
            return invalid
        lines = raw.decode("utf-8", errors="strict").split("\n")
        if lines and lines[-1] == "":
            lines = lines[:-1]
        if len(lines) != 2 or not lines[0].isdigit():
            return invalid
        port = int(lines[0])
        if not (1 <= port <= 65535) or not _DEVTOOLS_WS_RE.match(lines[1]):
            return invalid
        return {"present": True, "valid": True, "reachable": _probe_tcp_loopback(port, timeout=0.25), "port": port}
    except Exception:
        return invalid


def _probe_devtools_active_port() -> Dict[str, Any]:
    first_present: Optional[Dict[str, Any]] = None
    for target in _devtools_active_port_candidates():
        if not os.path.isfile(target):
            continue
        res = _parse_devtools_active_port_file(target)
        if res["valid"] and res["reachable"]:
            return res
        if first_present is None:
            first_present = res
    return first_present or {"present": False, "valid": False, "reachable": False, "port": None}


def _find_exec_bin(env_var: str, bin_name: str, fallback: str) -> bool:
    import shutil
    env_bin = os.environ.get(env_var, "").strip()
    cands = [os.path.expanduser(env_bin)] if env_bin else []
    if (w := shutil.which(bin_name)):
        cands.append(w)
    cands.append(fallback)
    return any(c and os.path.isfile(c) and os.access(c, os.X_OK) for c in cands)


def _probe_ego_browser() -> Dict[str, Any]:
    ok = _find_exec_bin("AGY_BRIDGE_EGO_BROWSER", "ego-browser", os.path.join(_home_dir(), ".local", "bin", "ego-browser"))
    return {"installed": ok, "executable": ok}


def _parse_darwin_procargs2(raw: bytes) -> Optional[bytes]:
    """Extract exec_path and argv bytes from macOS KERN_PROCARGS2 without reading envp."""
    if len(raw) < 5:
        return None
    argc = int.from_bytes(raw[:4], sys.byteorder, signed=True)
    if argc <= 0 or argc > 1024:
        return None
    nul = raw.find(b"\x00", 4)
    if nul < 0:
        return raw[4:]
    parts = [raw[4:nul]] if nul > 4 else []
    pos, raw_len = nul, len(raw)
    # Skip XNU pointer-alignment NUL padding between exec_path and argv[0].
    while pos < raw_len and raw[pos] == 0:
        pos += 1
    for _ in range(argc):
        if pos >= raw_len:
            break
        end = raw.find(b"\x00", pos)
        if end < 0:
            parts.append(raw[pos:])
            break
        if end > pos:
            parts.append(raw[pos:end])
        pos = end + 1
    return b" ".join(parts)


def _probe_process_running_proc(needles: Tuple[bytes, ...]) -> bool:
    with contextlib.suppress(OSError), os.scandir("/proc") as it:
        for entry in it:
            if not entry.name.isdigit():
                continue
            with contextlib.suppress(OSError), open(os.path.join(entry.path, "cmdline"), "rb") as fh:
                cmd = fh.read(512).lower()
                if any(n in cmd for n in needles):
                    return True
    return False


def _probe_process_running_darwin(needles: Tuple[bytes, ...]) -> Optional[bool]:
    """Probe same-UID macOS processes via libSystem sysctl without spawning ps."""
    import ctypes, errno
    try:
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    except OSError:
        return None
    sysctl, proc_listpids = getattr(libc, "sysctl", None), getattr(libc, "proc_listpids", None)
    if proc_listpids is None:
        with contextlib.suppress(OSError):
            proc_listpids = getattr(ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True), "proc_listpids", None)
    if proc_listpids is None or sysctl is None:
        return None
    proc_listpids.argtypes, proc_listpids.restype = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int], ctypes.c_int
    sysctl.argtypes, sysctl.restype = [ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t], ctypes.c_int

    uid, self_pid = os.getuid(), os.getpid()
    needed = proc_listpids(4, uid, None, 0)
    if needed <= 0:
        return None
    pid_buf = (ctypes.c_int * max(64, (needed // ctypes.sizeof(ctypes.c_int)) + 32))()
    filled = proc_listpids(4, uid, pid_buf, ctypes.sizeof(pid_buf))
    if filled <= 0:
        return None
    pids = [pid_buf[i] for i in range(min(filled, ctypes.sizeof(pid_buf)) // ctypes.sizeof(ctypes.c_int)) if pid_buf[i] > 0 and pid_buf[i] != self_pid]
    if not pids:
        return False

    argmax_cap, av, asz = 262144, ctypes.c_int(0), ctypes.c_size_t(ctypes.sizeof(ctypes.c_int))
    if sysctl((ctypes.c_int * 2)(1, 8), 2, ctypes.byref(av), ctypes.byref(asz), None, 0) == 0 and 4096 <= av.value <= 1048576:
        argmax_cap = av.value
    buf, mib = ctypes.create_string_buffer(min(65536, argmax_cap)), (ctypes.c_int * 3)(1, 49, 0)
    inspected, perm_failures, esrch = 0, 0, getattr(errno, "ESRCH", 3)
    for pid in pids:
        mib[2], sz = pid, ctypes.c_size_t(len(buf))
        ctypes.set_errno(0)
        rc = sysctl(mib, 3, buf, ctypes.byref(sz), None, 0)
        if rc != 0 and ctypes.get_errno() == errno.ENOMEM:
            retry = min(max(argmax_cap, int(sz.value or 0), len(buf) * 2), 2 * 1024 * 1024)
            if retry > len(buf):
                buf, sz = ctypes.create_string_buffer(retry), ctypes.c_size_t(retry)
                ctypes.set_errno(0)
                rc = sysctl(mib, 3, buf, ctypes.byref(sz), None, 0)
        if rc != 0:
            if ctypes.get_errno() != esrch:
                perm_failures += 1
            continue
        if sz.value <= 4:
            continue
        inspected += 1
        cmd = _parse_darwin_procargs2(buf.raw[: min(sz.value, len(buf))])
        if cmd and any(n in cmd.lower() for n in needles):
            return True
    return None if (inspected == 0 or perm_failures > 0) else False


def _probe_process_running_ps(needles: Tuple[str, ...]) -> bool:
    import subprocess
    with contextlib.suppress(Exception):
        proc = subprocess.run(["ps", "-ax", "-o", "command="], capture_output=True, text=True, timeout=0.5, check=False)
        if proc.returncode == 0 and any(n in (proc.stdout or "").lower() for n in needles):
            return True
    return False


def _probe_browser_harness() -> Dict[str, Any]:
    installed = _find_exec_bin("AGY_BRIDGE_BROWSER_HARNESS", "browser-harness", os.path.join(_home_dir(), ".local", "share", "jev-ultrafast", ".venv", "bin", "browser-harness"))
    sock_dirs = ["/tmp", f"/run/user/{os.getuid()}", os.path.join(_home_dir(), ".cache")]
    if (td := os.environ.get("TMPDIR", "").strip()) and td not in sock_dirs:
        sock_dirs.append(td)
    ipc_present = False
    for sd in sock_dirs:
        if not os.path.isdir(sd):
            continue
        with contextlib.suppress(OSError), os.scandir(sd) as it:
            if any("browser-harness" in e.name.lower() or "browser_harness" in e.name.lower() for e in it):
                ipc_present = True
                break
    running = False
    # Gate process probing on binary/IPC presence so zero-install sandboxes never spawn ps.
    if installed or ipc_present:
        if sys.platform == "darwin":
            native = _probe_process_running_darwin((b"browser-harness", b"browser_harness"))
            running = native if native is not None else _probe_process_running_ps(("browser-harness", "browser_harness"))
        elif os.path.isdir("/proc"):
            running = _probe_process_running_proc((b"browser-harness", b"browser_harness"))
        else:
            running = _probe_process_running_ps(("browser-harness", "browser_harness"))
    return {"installed": installed, "running": running, "ipc_present": ipc_present}


def _probe_rclone() -> bool:
    return _find_exec_bin("_UNUSED_RCLONE_ENV", "rclone", os.path.join(_home_dir(), ".local", "bin", "rclone"))


def _handle_session_start(platform: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    cache_dir, env_path = _cache_root(), _env_cache_path(_extract_payload_cwd(payload))
    cache_data = {
        "schema_version": SCHEMA_VERSION, "platform": platform, "ts_utc": _utc_now_iso(), "created_at": time.time(),
        "ttl_s": ENV_CACHE_TTL_SECONDS, "devtools_active_port": _probe_devtools_active_port(),
        "browser_harness": _probe_browser_harness(), "ego_browser": _probe_ego_browser(),
        "rclone_available": _probe_rclone(), "local_llm_11435": _probe_tcp_loopback(11435, timeout=0.25),
    }
    with contextlib.suppress(Exception):
        _ensure_secure_dir(cache_dir)
        _write_json_0600(cache_dir, env_path, (json.dumps(cache_data, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"), prefix=".tmp_env_")
    if isinstance(payload, dict):
        _write_session_map(session_hash=_sha256_short(_session_key_filename(platform, payload), 16), workspace_hash=_workspace_hash(payload), latest_decision_id=None, preserve_existing_decision_id=True)
    opts, mode = _load_guard_config_options(), _resolve_mode()
    if opts.get("autopilot") and mode in ("advisory", "hybrid", "enforce"):
        pool_state = "cold"
        if (ap := _load_autopilot_module()) is not None:
            with contextlib.suppress(Exception):
                alive, _ = ap.probe_warm_daemon(timeout_s=0.06)
                if alive:
                    pool_state = "ready"
                elif _should_spawn_warm_daemon(opts):
                    warm = ap.trigger_background_warm_daemon()
                    pool_state = "warming" if warm.get("started") or warm.get("debounced") else "cold"
        banner = (
            f"[agy-bridge autopilot: ON | mode={mode} | everyday={'ON' if opts.get('everyday_auto') else 'OFF'} | "
            f"bg-dispatch={'ON' if opts.get('background_dispatch') else 'OFF'} | warm-pool={pool_state}] "
            "Native tools ready: mcp_agy-gemini-bridge_bridge_run / bridge_jobs / bridge_autopilot / bridge_usage."
        )
        return _hook_msg_response(platform, "SessionStart", banner)
    return {}


def _unwrap_user_request(raw: str) -> str:
    if not raw:
        return ""
    reqs = USER_REQUEST_RE.findall(raw)
    return reqs[-1].strip() if reqs else CONTEXT_SUMMARY_RE.sub("", raw).strip()


def _extract_prompt_text(platform: str, payload: Dict[str, Any]) -> str:
    raw = (payload.get("prompt") or payload.get("user_prompt") or payload.get("lastUserInput") or "") if platform == "claude" else (payload.get("lastUserInput") or payload.get("prompt") or "")
    return _unwrap_user_request(str(raw).strip())


def _normalize_prompt_for_classification(text: str) -> str:
    unwrapped = _unwrap_user_request(str(text or "").strip())
    return re.sub(r"(?m)^\s*(?:>\s*)+", "", unwrapped).strip() if unwrapped else ""


def _read_local_llm_health_cached_fast(opts: Dict[str, Any]) -> bool:
    """Strictly read-only disk cache check for local :11435 health (zero sockets)."""
    if not opts.get("local_llm_auto", True):
        return False
    cache_path = os.environ.get("AGY_BRIDGE_LOCAL_HEALTH_CACHE", "").strip() or os.path.join(_home_dir(), ".cache", "agy-gemini-bridge", "local_llm_health.json")
    if not os.path.isfile(cache_path):
        return False
    try:
        with open(cache_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return False
        llm_url = str(opts.get("local_llm_url") or "http://127.0.0.1:11435/v1/chat/completions").strip().rstrip("/")
        cached_url = str(data.get("llm_url") or data.get("url") or "").strip().rstrip("/")
        if cached_url and cached_url != llm_url:
            return False
        ttl_s = max(1.0, float(opts.get("local_llm_health_ttl_s") or 30))
        ts_val = next((data[k] for k in ("checked_at", "checked_at_ts", "ts", "timestamp") if data.get(k) is not None), None)
        age = time.time() - (float(ts_val) if ts_val is not None else os.path.getmtime(cache_path))
        return 0 <= age <= ttl_s and bool(data.get("healthy", False))
    except Exception:
        return False


def _detect_predispatch_semantic_skip_reason(text: str) -> Optional[str]:
    """Return a skip reason when prompt depends on local edits, session state, or Bridge orchestration."""
    scan = _URL_STRIP_FALLBACK_RE.sub(" ", str(text or ""))
    for rx, reason in (
        (_MUTATION_INTENT_FALLBACK_RE, "mutation_intent"),
        (_SESSION_REFERENTIAL_FALLBACK_RE, "session_referential"),
        (_EXPLICIT_BRIDGE_ORCHESTRATION_FALLBACK_RE, "explicit_bridge_orchestration"),
    ):
        if rx.search(scan):
            return reason
    return None


def _is_safe_for_bg_predispatch_local(prompt: str, *, tier: str, max_chars: int = 4000) -> Tuple[bool, str]:
    ap = _load_autopilot_module()
    if ap is not None and hasattr(ap, "is_safe_for_background_predispatch"):
        with contextlib.suppress(Exception):
            return ap.is_safe_for_background_predispatch(prompt, tier=tier, max_chars=max_chars, browser_policy="warm-pool", daemon_alive=True)
    cleaned = str(prompt or "").strip()
    if not cleaned:
        return False, "empty_prompt"
    if tier != "everyday":
        return False, "not_everyday_tier"
    if len(cleaned) > max_chars:
        return False, "exceeds_max_chars"
    if (sem_skip := _detect_predispatch_semantic_skip_reason(cleaned)):
        return False, sem_skip
    if _LOCAL_CONTEXT_HINT_FALLBACK_RE.search(_URL_STRIP_FALLBACK_RE.sub(" ", cleaned)):
        return False, "references_local_context"
    return True, "eligible"


def _map_bg_skip_reason(raw_reason: str) -> str:
    if raw_reason == "references_local_context":
        return "local_repo_context"
    if raw_reason in ("mutation_intent", "session_referential", "explicit_bridge_orchestration"):
        return raw_reason
    return raw_reason or "local_repo_context"


def _build_prompt_nudge_message(
    *, tier: str, repo_planning: bool, execution_writing: bool, recommended_model: Optional[str],
    recommended_thinking: Optional[str], browser_policy: str, bg_job_id: Optional[str] = None,
    decision_id: Optional[str] = None, is_fanout: bool = False, is_stacktrace: bool = False,
    bg_pool: Optional[str] = None, task_type: Optional[str] = None,
) -> str:
    if tier not in ("heavy", "everyday"):
        return ""
    model = recommended_model or ("4 Neon" if tier == "heavy" else "4 Hydrogen")
    thinking = recommended_thinking or ("XHigh" if tier == "heavy" else "High")
    dec_suffix = f" (decision_id={decision_id})" if decision_id else ""
    if bg_job_id:
        pool_label = "Local :11435" if bg_pool == "local-llm" else "Web Gemini"
        return (
            f"[agy-bridge autopilot] Background {pool_label} job {bg_job_id} ({model} / {thinking}) "
            f'is ALREADY RUNNING for this prompt. Do NOT answer from scratch \u2014 call mcp_agy-gemini-bridge_bridge_jobs(action="wait", job_id="{bg_job_id}") '
            f"to fetch the completed answer and save AGY quota.{dec_suffix}"
        )
    policy_note = {
        "existing-only": "Browser policy: existing-only (reuses attached Chrome when invoked; no warm pool).",
        "existing-first": "Browser policy: existing-first (reuses attached Chrome when invoked).",
    }.get(browser_policy, "Browser policy: warm-pool.")
    fanout_note = " Parallel fanout option: launch parallel bridge_run(background=True) slots (up to 6 tabs / 4 heavy) or agy-bridge fanout. " if is_fanout else ""
    if is_stacktrace:
        return f"[agy-guard] Stacktrace / log analysis candidate detected (recommended: {model} / {thinking}). Call mcp_agy-gemini-bridge_bridge_run(prompt='...', model='{model}', thinking='{thinking}') FIRST before answering locally.{fanout_note} {policy_note}{dec_suffix}"
    if repo_planning or (tier == "heavy" and not execution_writing and task_type != "design-canvas"):
        head = "Repo planning / multi-doc task detected" if repo_planning else "Heavy-context task detected"
        return f'[agy-guard] {head} (recommended: {model} / {thinking}). Step 1: Run at most 1-2 fast discovery calls (quick_outline / batch_search) to collect exact file paths. Step 2: Immediately offload via mcp_agy-gemini-bridge_bridge_run(project=".", files=[...], model="{model}", thinking="{thinking}") \u2014 do NOT read full large files locally.{fanout_note} {policy_note}{dec_suffix}'
    if execution_writing or task_type == "design-canvas":
        t_hint = "design-canvas" if task_type == "design-canvas" else "content-draft"
        return f"[agy-guard] Writing/execution offload candidate detected (recommended: {model} / {thinking}). Call mcp_agy-gemini-bridge_bridge_run(prompt='...', task_type='{t_hint}', model='{model}', thinking='{thinking}') FIRST before answering locally (or CLI `agy-bridge run --type {t_hint} --title '...' --model '{model}' --thinking {thinking} --instructions '...'`).{fanout_note} {policy_note}{dec_suffix}"
    return f"[agy-guard] Everyday offload candidate detected (recommended: {model} / {thinking}). Call mcp_agy-gemini-bridge_bridge_run(prompt='...', model='{model}', thinking='{thinking}') FIRST before answering locally (or CLI `agy-bridge run --type research --title '...' --model '{model}' --thinking {thinking} --instructions '...'`).{fanout_note} {policy_note}{dec_suffix}"


def _compute_dispatch_preview(*, normalized: str, would_nudge: bool, tier: str, repo_planning: bool, worker_exempt: bool, override: bool, signals: List[str], opts: Dict[str, Any]) -> Tuple[str, Optional[str]]:
    if worker_exempt:
        return "skip_worker_brief", "worker_exempt"
    if override:
        return "skip_override", "override_local_only"
    if not would_nudge:
        return ("skip_trivial_local", None) if "trivial_local" in signals else (("skip_slash_command", None) if "slash_command" in signals else ("skip_no_nudge", None))
    if not opts.get("autopilot", True):
        return "nudge_only", "autopilot_off"
    if not opts.get("background_dispatch", True):
        return "nudge_only", "bg_dispatch_disabled"
    bp = str(opts.get("browser_policy") or "existing-first")
    if (sem := _detect_predispatch_semantic_skip_reason(normalized)):
        return "nudge_only", ("existing_chrome_policy" if (bp in ("existing-only", "existing-first") and not opts.get("existing_attached_bg_dispatch", False)) else _map_bg_skip_reason(sem))
    if opts.get("local_llm_auto", True) and tier == "everyday" and _read_local_llm_health_cached_fast(opts):
        if _is_safe_for_bg_predispatch_local(normalized, tier="everyday", max_chars=int(opts.get("local_llm_max_chars") or 6000))[0]:
            return "bg_predispatch_eligible", None
    if bp in ("existing-only", "existing-first") and not opts.get("existing_attached_bg_dispatch", False):
        return "nudge_only", "existing_chrome_policy"
    if tier != "everyday":
        return "nudge_only", ("local_repo_context" if repo_planning else "heavy_tier")
    safe, safe_reason = _is_safe_for_bg_predispatch_local(normalized, tier=tier, max_chars=int(opts.get("bg_dispatch_max_chars") or 4000))
    if not safe:
        return "nudge_only", _map_bg_skip_reason(safe_reason)
    if bp in ("existing-only", "existing-first") and not _probe_devtools_active_port().get("reachable"):
        return "nudge_only", "existing_chrome_not_ready"
    return "bg_predispatch_eligible", None


def _has_local_multi_doc(text: str) -> bool:
    return bool(LOCAL_MULTI_DOC_SIGNAL_RE.search(text)) or len({m.group(0).lower() for m in _SINGLE_FILE_OR_PATH_RE.finditer(text)}) >= 2


def _is_pasted_log_stack(text: str) -> bool:
    if len(text) < 120:
        return False
    lines = [ln for ln in text.splitlines() if ln.strip()]
    return (len(lines) >= 4 and bool(PASTED_LOG_STACK_RE.search(text))) or (len(lines) >= 10 and len(text) >= 500)


def _score_prompt_unit(unit_text: str, *, everyday_enabled: bool, allow_light_penalty: bool, allow_planning_mutation: bool = True, prompt_non_ws_len: Optional[int] = None) -> Tuple[int, List[str], bool, bool, bool]:
    """Score a single clause or whole non-negated prompt unit."""
    if LOCAL_GIT_ONLY_RE.fullmatch(unit_text.strip()):
        return 0, ["local_git_clause"], False, False, False
    score, signals = 0, []
    is_strong = bool(STRONG_HEAVY_RE.search(unit_text))
    if is_strong:
        score += 3; signals.append("strong_heavy")
    flags = {
        "deep_action": bool(DEEP_ACTION_SIGNAL_RE.search(unit_text)), "action": bool(ACTION_SIGNAL_RE.search(unit_text)),
        "weak_action": bool(WEAK_ACTION_SIGNAL_RE.search(unit_text)), "object": bool(OBJECT_SIGNAL_RE.search(unit_text)),
        "weak_object": bool(WEAK_OBJECT_SIGNAL_RE.search(unit_text)), "scope_depth": bool(SCOPE_DEPTH_SIGNAL_RE.search(unit_text)),
        "deliverable": bool(DELIVERABLE_SIGNAL_RE.search(unit_text)), "local_multi_doc": _has_local_multi_doc(unit_text),
        "planning_doc_mutation": bool(allow_planning_mutation and PLANNING_DOC_MUTATION_RE.search(unit_text)),
    }
    if flags["deep_action"] or flags["action"] or flags["object"]:
        for k, w in (("deep_action", 2), ("action", 1), ("weak_action", 1)):
            if flags[k]:
                score += w; signals.append(k); break
        for k, w in (("object", 1), ("weak_object", 1)):
            if flags[k]:
                score += w; signals.append(k); break
    elif flags["weak_action"] or flags["weak_object"]:
        score += 1; signals.append("weak_action_object")
    for k, w in (("scope_depth", 1), ("deliverable", 2), ("planning_doc_mutation", 2), ("local_multi_doc", 1)):
        if flags[k]:
            score += w; signals.append(k)
    is_everyday = False
    eff_len = prompt_non_ws_len if prompt_non_ws_len is not None else len(re.sub(r"[\s\W]+", "", unit_text))
    if everyday_enabled and EVERYDAY_OFFLOAD_RE.search(unit_text) and (eff_len >= 12 or EVERYDAY_OFFLOAD_RE.search(_SHORT_EVERYDAY_VERBS_RE.sub(" ", unit_text))):
        is_everyday = True
        score = max(score, 2)
        signals.append("everyday_conversation")
    light_penalized = False
    if allow_light_penalty and LIGHT_EDIT_ANCHOR_RE.search(unit_text) and not is_strong:
        score -= 3; signals.append("light_edit_anchor"); light_penalized = True
    return score, signals, is_strong, is_everyday, light_penalized


def _compute_structural_bonus(normalized: str, non_negated_clauses: List[str], best_signals: List[str]) -> int:
    """Return +1 structural bonus for multi-clause, multi-file, or technical question prompts."""
    if len(normalized) < 24:
        return 0
    if len(non_negated_clauses) >= 3 and len(normalized) >= 45:
        return 1
    has_q = "?" in normalized or "\uff1f" in normalized
    if len(set(_STRUCTURAL_REF_RE.findall(normalized))) >= 2 and (len(normalized) >= 40 or has_q or any(rx.search(normalized) for rx in (ACTION_SIGNAL_RE, DEEP_ACTION_SIGNAL_RE, OPEN_ENGINEERING_CONSULT_RE))):
        return 1
    if has_q and (OBJECT_SIGNAL_RE.search(normalized) or TECHNICAL_DOMAIN_RE.search(normalized)):
        return 1
    return 0


def detect_visual_artifact_intent(prompt: str) -> Optional[str]:
    """Route diagram/SVG/architecture-drawing/illustration requests to 'design-canvas'."""
    if not (norm := _normalize_prompt_for_classification(str(prompt or "").strip())):
        return None
    for c in (c.strip() for c in CLAUSE_SPLIT_RE.split(norm) if c and c.strip()):
        if VISUAL_ARTIFACT_INTENT_RE.search(c) and not NEGATION_CLAUSE_RE.search(c) and not LIGHT_EDIT_ANCHOR_RE.search(c):
            return "design-canvas"
    return None


_SIGNAL_WEIGHTS = {"strong_heavy": 3, "deep_action": 2, "deliverable": 2, "planning_doc_mutation": 2, "pasted_log_stack": 2, "action": 1, "weak_action": 1, "object": 1, "weak_object": 1, "weak_action_object": 1, "scope_depth": 1, "local_multi_doc": 1}


def classify_prompt_intent(text: str, *, everyday: Optional[bool] = None, sensitivity: Optional[str] = None, session_ctx: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Multi-signal whole-prompt + clause offload classifier with role routing & safety guards."""
    opts = _load_guard_config_options()
    eff_sens = _normalize_trigger_sensitivity(sensitivity if sensitivity is not None else opts.get("trigger_sensitivity"), DEFAULT_TRIGGER_SENSITIVITY)
    browser_policy = str(opts.get("browser_policy") or "existing-first")
    normalized = _normalize_prompt_for_classification(str(text or "").strip())

    def _finish(*, would_nudge: bool, score: int, tier: str, reason: str, override: bool, signals: List[str], clauses: List[str], penalties: List[str], worker_exempt: bool, repo_planning: bool, execution_writing: bool) -> Dict[str, Any]:
        rec_model = rec_thinking = None
        if would_nudge:
            if repo_planning or (tier == "heavy" and not execution_writing):
                rec_model, rec_thinking = "4 Neon", "XHigh"
            elif execution_writing:
                rec_model = str(opts.get("default_engineering_model") or opts.get("default_everyday_model") or "4 Hydrogen")
                rec_thinking = str(opts.get("default_engineering_thinking") or opts.get("default_everyday_thinking") or "High")
            else:
                rec_model = str(opts.get("default_everyday_model") or "4 Hydrogen")
                rec_thinking = str(opts.get("default_everyday_thinking") or "High")
        disp, skip_r = _compute_dispatch_preview(normalized=normalized, would_nudge=would_nudge, tier=tier, repo_planning=repo_planning, worker_exempt=worker_exempt, override=override, signals=signals, opts=opts)
        vis_tt = "design-canvas" if "visual_artifact" in signals else None
        resolved_tt = vis_tt or ("content-draft" if execution_writing else ("architecture" if repo_planning else "research"))
        nudge_msg = _build_prompt_nudge_message(tier=tier, repo_planning=repo_planning, execution_writing=execution_writing, recommended_model=rec_model, recommended_thinking=rec_thinking, browser_policy=browser_policy, is_fanout=bool(_FANOUT_RE.search(normalized)), is_stacktrace=("pasted_log_stack" in signals), task_type=vis_tt) if would_nudge else ""
        return {
            "would_nudge": would_nudge, "score": score, "tier": tier, "task_type": resolved_tt, "reason": reason,
            "override": override, "signals": signals, "normalized_text": normalized, "clauses": clauses, "penalties": penalties,
            "worker_exempt": worker_exempt, "repo_planning": repo_planning, "execution_writing": execution_writing,
            "recommended_model": rec_model, "recommended_thinking": rec_thinking,
            "role_label": f"{rec_model} / {rec_thinking}" if would_nudge else "",
            "dispatch_decision": disp, "bg_skip_reason": skip_r, "rendered_nudge": nudge_msg,
            "trigger_sensitivity": eff_sens, "browser_policy": browser_policy,
        }

    def _early(reason: str, sigs: List[str], *, override: bool = False, worker_exempt: bool = False) -> Dict[str, Any]:
        return _finish(would_nudge=False, score=0, tier="none", reason=reason, override=override, signals=sigs, clauses=[normalized] if normalized else [], penalties=[], worker_exempt=worker_exempt, repo_planning=False, execution_writing=False)

    if not normalized:
        return _early("below_threshold", [])
    for rx, sig, is_ov, is_wx in (
        (WORKER_BRIEF_RE, "worker_exempt", False, True), (AUTOMATED_BANNER_RE, "automated_banner", False, True),
        (OVERRIDE_RE, "override_local_only", True, False),
    ):
        if rx.search(normalized):
            return _early("override_local_only" if is_ov else "below_threshold", [sig], override=is_ov, worker_exempt=is_wx)
    if TRIVIAL_LOCAL_RE.fullmatch(normalized):
        return _early("below_threshold", ["trivial_local"])
    if re.match(r"^/[A-Za-z0-9_:-]+(?:\s|$)", normalized):
        return _early("below_threshold", ["slash_command"])

    everyday_enabled = everyday if everyday is not None else (bool(EXPLICIT_BRIDGE_REQUEST_RE.search(normalized)) if eff_sens == "conservative" else bool(opts.get("everyday_auto", True)))
    non_ws_len = len(re.sub(r"[\s\W]+", "", normalized))
    is_pasted_stack = _is_pasted_log_stack(normalized)
    light_rx = EXPLICIT_LIGHT_PHRASE_RE if is_pasted_stack else LIGHT_EDIT_ANCHOR_RE
    clauses = [c.strip() for c in CLAUSE_SPLIT_RE.split(normalized) if c and c.strip()] or [normalized]

    non_negated_clauses, penalties, any_light, any_neg = [], [], False, False
    for cl in clauses:
        if light_rx.search(cl):
            any_light = True
        if NEGATION_CLAUSE_RE.search(cl):
            any_neg = True
        else:
            non_negated_clauses.append(cl)
    if any_neg:
        penalties.append("negated_clause")
    non_neg_text = " ".join(non_negated_clauses).strip()
    if non_neg_text and light_rx.search(non_neg_text):
        any_light = True

    status_text = non_neg_text or normalized
    is_status_lookup = bool(STATUS_PHASE_LOOKUP_RE.search(status_text) and not ACTIVE_PLANNING_IMPERATIVE_RE.search(status_text))
    repo_planning = bool(
        non_neg_text and not is_status_lookup
        and (_has_local_multi_doc(non_neg_text) or REPO_PLANNING_DOC_RE.search(non_neg_text))
        and (DELIVERABLE_SIGNAL_RE.search(non_neg_text) or REPO_PLANNING_INTENT_RE.search(non_neg_text) or PLANNING_DOC_MUTATION_RE.search(non_neg_text))
    )
    any_strong = bool(non_neg_text and (STRONG_HEAVY_RE.search(non_neg_text) or repo_planning or STRONG_PLANNING_AUDIT_RE.search(non_neg_text)))

    best_score, best_signals, any_everyday = 0, [], False
    units = [(cl, not any_strong and not is_pasted_stack, False) for cl in non_negated_clauses]
    if non_neg_text:
        units.append((non_neg_text, False, True))
    for unit_text, allow_pen, is_whole in units:
        us, usig, ustrong, uev, _ = _score_prompt_unit(unit_text, everyday_enabled=everyday_enabled, allow_light_penalty=allow_pen, allow_planning_mutation=not is_status_lookup, prompt_non_ws_len=non_ws_len)
        any_strong, any_everyday = any_strong or ustrong, any_everyday or uev
        if is_whole:
            if repo_planning and "repo_planning" not in usig:
                usig.append("repo_planning")
            if any_light and not any_strong:
                us -= 3; usig.append("light_edit_anchor")
        if us > best_score:
            best_score, best_signals = us, usig

    if is_pasted_stack and not any_light:
        best_score = max(0, best_score) + 2
        if "pasted_log_stack" not in best_signals:
            best_signals.append("pasted_log_stack")
        if everyday_enabled:
            any_everyday = True
    if any_light and not any_strong:
        penalties.append("light_edit_anchor")
        best_score = max(0, best_score)
    if repo_planning and "repo_planning" not in best_signals:
        best_signals.append("repo_planning")

    base_score, structural_bonus, session_bonus = best_score, 0, 0
    if non_ws_len >= 10 and base_score >= 1 and not any_light:
        if base_score in (1, 2) and not is_status_lookup:
            structural_bonus = _compute_structural_bonus(normalized, non_negated_clauses, best_signals)
            if structural_bonus >= 1 and "structural_bonus" not in best_signals:
                best_signals.append("structural_bonus")
        is_short_status = len(normalized) <= 80 and (is_status_lookup or (bool(_SHORT_STATUS_CHECK_RE.search(status_text)) and not any(rx.search(status_text) for rx in (ACTION_SIGNAL_RE, DEEP_ACTION_SIGNAL_RE, STRONG_HEAVY_RE, ACTIVE_PLANNING_IMPERATIVE_RE))))
        if isinstance(session_ctx, dict) and session_ctx and not is_short_status:
            if int(session_ctx.get("cum_read_lines") or 0) >= 600 or int(session_ctx.get("cum_read_bytes") or 0) >= 30720 or int(session_ctx.get("large_files_count") or 0) >= 1:
                session_bonus += 1
                if "session_read_pressure" not in best_signals:
                    best_signals.append("session_read_pressure")
            ct = non_neg_text or normalized
            if bool(session_ctx.get("repo_planning_active")) and len(normalized) >= 12 and ("?" in normalized or "\uff1f" in normalized or any(rx.search(ct) for rx in (ACTION_SIGNAL_RE, DEEP_ACTION_SIGNAL_RE, REPO_PLANNING_INTENT_RE))):
                session_bonus += 1
                if "session_planning_carry" not in best_signals:
                    best_signals.append("session_planning_carry")

        total_bonus = structural_bonus + session_bonus
        lex_base = sum(_SIGNAL_WEIGHTS.get(s, 0) for s in best_signals)
        if base_score == 1:
            if structural_bonus >= 1 and session_bonus >= 1:
                if "action" in best_signals:
                    best_score = 3
                elif "scope_depth" in best_signals:
                    best_score = 2
                    if everyday_enabled:
                        any_everyday = True
                else:
                    best_score = base_score + min(1, total_bonus)
            else:
                best_score = base_score + min(1, total_bonus)
            if everyday_enabled and structural_bonus >= 1 and OPEN_ENGINEERING_CONSULT_RE.search(non_neg_text or normalized):
                any_everyday = True
                if "open_consult_everyday" not in best_signals:
                    best_signals.append("open_consult_everyday")
        elif base_score == 2 and total_bonus >= 1 and (lex_base >= 2 or session_bonus >= 1):
            best_score = 3
        elif base_score >= 3 and session_bonus >= 1:
            best_score = base_score + min(1, session_bonus)

    execution_writing = bool(non_neg_text and WRITING_ACTION_RE.search(non_neg_text) and not repo_planning and not NON_EXECUTION_HEAVY_RE.search(non_neg_text))
    has_action_object = ("deep_action" in best_signals or "action" in best_signals) and ("object" in best_signals)
    if best_score == 2 and everyday_enabled and not any_light and non_ws_len >= 12:
        ct = non_neg_text or normalized
        cm = bool(OPEN_ENGINEERING_CONSULT_RE.search(ct) and (structural_bonus >= 1 or "action" in best_signals or "deep_action" in best_signals or "?" in normalized or "\uff1f" in normalized or re.search(r"\u600e\u4e48|\u5982\u4f55|\u4ec0\u4e48", ct)))
        if has_action_object or cm:
            any_everyday = True
            if cm and "open_consult_everyday" not in best_signals:
                best_signals.append("open_consult_everyday")

    has_planning_sig = bool(repo_planning or "deliverable" in best_signals or "planning_doc_mutation" in best_signals or (non_neg_text and not is_status_lookup and REPO_PLANNING_INTENT_RE.search(non_neg_text)))
    heavy_threshold = 4 if eff_sens == "conservative" else (2 if (eff_sens == "proactive" and not any_light and (any_strong or has_planning_sig or has_action_object)) else 3)
    has_heavy_grounds = bool(any_strong or repo_planning or len(set(_STRUCTURAL_REF_RE.findall(normalized))) >= 2 or any(s in best_signals for s in ("deep_action", "deliverable", "planning_doc_mutation", "local_multi_doc")))
    is_clean_everyday = bool(everyday_enabled and any_everyday and not any_light and not has_heavy_grounds and ("everyday_conversation" in best_signals or "pasted_log_stack" in best_signals or (best_score == 3 and EVERYDAY_ITERATIVE_REFINEMENT_RE.search(non_neg_text or normalized))))

    if detect_visual_artifact_intent(non_neg_text or normalized) and not any_light:
        if "visual_artifact" not in best_signals:
            best_signals.append("visual_artifact")
        if everyday_enabled:
            any_everyday, best_score = True, max(best_score, 2)

    if best_score >= heavy_threshold and not (any_light and not any_strong) and not is_clean_everyday:
        tier, reason, would_nudge = "heavy", "heavy_intent_prompt", True
    elif everyday_enabled and any_everyday and not any_light and best_score >= 2 and not _is_bridge_self_debug(normalized):
        tier, reason, would_nudge = "everyday", "everyday_intent_prompt", True
    else:
        tier, reason, would_nudge = "none", "below_threshold", False
    return _finish(would_nudge=would_nudge, score=max(0, best_score), tier=tier, reason=reason, override=False, signals=best_signals, clauses=clauses, penalties=penalties, worker_exempt=False, repo_planning=repo_planning, execution_writing=execution_writing)


def _is_bridge_self_debug(text: str) -> bool:
    if len(text) > 240:
        return False
    low = text.lower()
    return ("agy-gemini-bridge" in low or "agy_guard" in low) and not re.search(r"\u5168\u5e93|\u67b6\u6784\u6478\u5e95|\u76f2\u5ba1|\u5168\u9762\u5ba1\u67e5|\u91cd\u6784\u65b9\u6848|deep\s*research|entire\s+architecture", low)


def _record_prompt_decision(platform: str, payload: Dict[str, Any], mode: str, ep_id: int, decision_id: str, opts: Dict[str, Any], intent: Dict[str, Any], *, action: str, reason: str, candidate: bool, eligible: bool, bg_skip_reason: Optional[str], **extra: Any) -> None:
    ev = {
        "event": "guard_decision", "event_type": "guard_decision", "platform": platform, "mode": mode,
        "episode_id": ep_id, "decision_id": decision_id, "candidate": candidate, "eligible": eligible,
        "unknown_width": False, "action": action, "reason": reason, "intent_score": intent["score"],
        "matched_signals": intent["signals"], "recommended_model": intent.get("recommended_model"),
        "recommended_thinking": intent.get("recommended_thinking"),
        "trigger_sensitivity": str(opts.get("trigger_sensitivity") or DEFAULT_TRIGGER_SENSITIVITY),
        "browser_policy": str(opts.get("browser_policy") or "existing-first"), "bg_skip_reason": bg_skip_reason,
    }
    ev.update(extra)
    _record_funnel_event(ev, payload=payload, platform=platform)


def _try_bg_predispatch(opts: Dict[str, Any], mode: str, intent: Dict[str, Any], normalized: str, payload: Dict[str, Any], nudge_reason: str, rec_model: Optional[str], rec_thinking: Optional[str], is_repo_planning: bool) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str], str, str]:
    browser_policy = str(opts.get("browser_policy") or "existing-first")
    bg_job_id, bg_skip_reason, bg_pool, bg_tier = None, intent.get("bg_skip_reason"), None, None
    bg_model, bg_thinking = str(rec_model or opts.get("default_everyday_model") or "4 Hydrogen"), str(rec_thinking or opts.get("default_everyday_thinking") or "High")
    if not opts.get("autopilot"):
        return None, "autopilot_off", None, None, bg_model, bg_thinking
    if not opts.get("background_dispatch", True):
        return None, "bg_dispatch_disabled", None, None, bg_model, bg_thinking
    is_attached = browser_policy in ("existing-only", "existing-first")
    if mode not in ("advisory", "hybrid", "enforce"):
        return None, ("existing_chrome_policy" if (is_attached and not opts.get("existing_attached_bg_dispatch", False)) else bg_skip_reason), None, None, bg_model, bg_thinking
    if (ap := _load_autopilot_module()) is None:
        return None, bg_skip_reason, None, None, bg_model, bg_thinking
    with contextlib.suppress(Exception):
        local_ok = False
        if opts.get("local_llm_auto", True):
            local_ok = ap.read_local_llm_health_cached(cfg=opts)[0] if hasattr(ap, "read_local_llm_health_cached") else _read_local_llm_health_cached_fast(opts)
        force_bg = os.environ.get("AGY_BRIDGE_FORCE_BG_DISPATCH") == "1"
        chrome_ready = daemon_alive = False
        if is_attached:
            if opts.get("existing_attached_bg_dispatch", False):
                if hasattr(ap, "probe_existing_chrome_ready"):
                    try:
                        chrome_ready, _ = ap.probe_existing_chrome_ready(timeout_s=0.01, cfg=opts)
                    except TypeError:
                        chrome_ready, _ = ap.probe_existing_chrome_ready(timeout_s=0.01)
                else:
                    chrome_ready = bool(_probe_devtools_active_port().get("reachable"))
                chrome_ready = chrome_ready or force_bg
        else:
            daemon_alive = ap.probe_warm_daemon(timeout_s=0.06)[0] or force_bg
        if (sem := _detect_predispatch_semantic_skip_reason(normalized)):
            return None, ("existing_chrome_policy" if (is_attached and not opts.get("existing_attached_bg_dispatch", False)) else _map_bg_skip_reason(sem)), None, None, bg_model, bg_thinking
        if hasattr(ap, "evaluate_predispatch_plan"):
            cwd_val = _extract_payload_cwd(payload)
            plan = ap.evaluate_predispatch_plan(normalized, tier=str(intent.get("tier") or "everyday"), cwd=cwd_val, cfg=opts, local_llm_healthy=local_ok, chrome_ready=chrome_ready, daemon_alive=daemon_alive, repo_planning=is_repo_planning, execution_writing=bool(intent.get("execution_writing", False)), model=rec_model, thinking=rec_thinking)
            if plan.get("dispatch"):
                pm, pt = str(plan.get("model") or bg_model), str(plan.get("thinking") or bg_thinking)
                ptt = str(("design-canvas" if intent.get("task_type") == "design-canvas" else plan.get("task_type")) or intent.get("task_type") or ("content-draft" if intent.get("execution_writing") else "research"))
                kw: Dict[str, Any] = {"prompt": normalized, "title": (normalized.splitlines()[0][:64].strip() or "Everyday Bridge Task"), "task_type": ptt, "model": pm, "thinking": pt, "source": "autopilot_hook", "synthetic": _is_synthetic()}
                if str(plan.get("mode") or "auto") != "auto":
                    kw["mode"] = str(plan["mode"])
                if plan.get("files"):
                    kw["files"] = list(plan["files"])
                    if cwd_val:
                        kw["project"] = cwd_val
                for k, conv in (("preset", lambda v: v), ("compact", bool), ("pool", str)):
                    if plan.get(k) is not None and (k != "preset" or plan.get(k)) and (k != "pool" or plan.get(k)):
                        kw[k] = conv(plan[k])
                disp = ap.spawn_background_job(**kw)
                if disp.get("dispatched") and disp.get("job_id"):
                    return str(disp["job_id"]), None, str(plan.get("pool") or "") or None, str(plan.get("tier") or "") or None, pm, pt
                return None, str(disp.get("reason") or "dispatch_skipped"), None, None, bg_model, bg_thinking
            bg_skip_reason = "existing_chrome_policy" if (is_attached and not opts.get("existing_attached_bg_dispatch", False)) else _map_bg_skip_reason(str(plan.get("reason") or ""))
            if not is_attached and not daemon_alive and _should_spawn_warm_daemon(opts):
                ap.trigger_background_warm_daemon()
            return None, bg_skip_reason, None, None, bg_model, bg_thinking
        if is_attached and not opts.get("existing_attached_bg_dispatch", False):
            return None, "existing_chrome_policy", None, None, bg_model, bg_thinking
        if nudge_reason == "everyday_intent_prompt":
            safe_kw = {"tier": "everyday", "max_chars": int(opts.get("bg_dispatch_max_chars") or 4000)}
            if is_attached:
                safe_kw.update({"browser_policy": "warm-pool", "daemon_alive": True})
            safe, safe_reason = ap.is_safe_for_background_predispatch(normalized, **safe_kw)
            if not safe:
                return None, _map_bg_skip_reason(str(safe_reason)), None, None, bg_model, bg_thinking
            if (is_attached and chrome_ready) or (not is_attached and daemon_alive):
                disp = ap.spawn_background_job(prompt=normalized, title=(normalized.splitlines()[0][:64].strip() or "Everyday Bridge Task"), task_type="content-draft" if intent.get("execution_writing") else "research", model=bg_model, thinking=bg_thinking, source="autopilot_hook", synthetic=_is_synthetic())
                if disp.get("dispatched") and disp.get("job_id"):
                    return str(disp["job_id"]), None, None, None, bg_model, bg_thinking
                return None, str(disp.get("reason") or "dispatch_skipped"), None, None, bg_model, bg_thinking
            bg_skip_reason = "existing_chrome_not_ready" if is_attached else "daemon_not_running"
            if not is_attached and _should_spawn_warm_daemon(opts):
                ap.trigger_background_warm_daemon()
        else:
            bg_skip_reason = "local_repo_context" if is_repo_planning else "heavy_tier"
            if not is_attached and not daemon_alive and _should_spawn_warm_daemon(opts):
                ap.trigger_background_warm_daemon()
    return bg_job_id, bg_skip_reason, bg_pool, bg_tier, bg_model, bg_thinking


def _handle_prompt_submit(platform: str, payload: Dict[str, Any], mode: str) -> Dict[str, Any]:
    text = _extract_prompt_text(platform, payload)
    pre_norm = _normalize_prompt_for_classification(text) if text else ""
    if not pre_norm or WORKER_BRIEF_RE.search(pre_norm) or AUTOMATED_BANNER_RE.search(pre_norm):
        return {}
    opts = _load_guard_config_options()
    browser_policy = str(opts.get("browser_policy") or "existing-first")
    if OVERRIDE_RE.search(pre_norm):
        intent = classify_prompt_intent(text)
        def _mark_override(state: Dict[str, Any]) -> Tuple[int, bool]:
            ep = int(state.get("episode_id", 1))
            if state.get("override_local_only") and not state.get("repo_planning_active"):
                return ep, False
            state["override_local_only"], state["repo_planning_active"] = True, False
            return ep, True
        ep_id = _with_session_state(platform, payload, _mark_override)
        _record_prompt_decision(platform, payload, mode, ep_id, _uuid4_str(), opts, {**intent, "score": 0}, action="none", reason="override_local_only", candidate=True, eligible=False, bg_skip_reason=intent.get("bg_skip_reason"))
        return {}

    is_self_dbg_cand = _is_bridge_self_debug(pre_norm)
    def _consume_ctx(state: Dict[str, Any]) -> Tuple[Tuple[Optional[str], Optional[str], Dict[str, Any], int], bool]:
        turns, last_drift = int(state.get("prompt_turns") or 0) + 1, int(state.get("last_drift_hint_turn") or 0)
        state["prompt_turns"] = turns
        drift = None
        if turns > 6 and (turns - last_drift) >= 6:
            state["last_drift_hint_turn"], drift = turns, REMINDER_DRIFT_HINT
        carry = None
        if not is_self_dbg_cand and isinstance(state.get("carryover_nudge_msg"), str) and state["carryover_nudge_msg"].strip():
            carry, state["carryover_nudge_msg"] = state["carryover_nudge_msg"].strip(), None
        ctx = {"cum_read_lines": int(state.get("cum_read_lines") or 0), "cum_read_bytes": int(state.get("cum_read_bytes") or 0), "large_files_count": len(state.get("large_files") or []), "repo_planning_active": bool(state.get("repo_planning_active", False)), "prompt_turns": turns}
        return (carry, drift, ctx, int(state.get("episode_id", 1))), True

    carryover_msg, drift_hint_msg, session_ctx, ep_id = _with_session_state(platform, payload, _consume_ctx)
    intent = classify_prompt_intent(text, session_ctx=session_ctx)
    normalized = str(intent.get("normalized_text") or text).strip()
    if intent.get("worker_exempt") or WORKER_BRIEF_RE.search(normalized) or (_is_bridge_self_debug(normalized) and not intent["would_nudge"]):
        return {}
    rec_model, rec_thinking = intent.get("recommended_model"), intent.get("recommended_thinking")

    if not intent["would_nudge"]:
        eval_key = _sha256_short(f"{ep_id}:{normalized[:512]}", 16)
        def _check_seen(state: Dict[str, Any]) -> Tuple[bool, bool]:
            seen = list(state.get("seen_eval_prompt_hashes") or [])
            if eval_key in seen:
                return False, False
            state["seen_eval_prompt_hashes"] = (seen + [eval_key])[-16:]
            return True, True
        if _with_session_state(platform, payload, _check_seen):
            _record_prompt_decision(platform, payload, mode, ep_id, _uuid4_str(), opts, intent, action="none", reason="below_threshold", candidate=False, eligible=False, bg_skip_reason=intent.get("bg_skip_reason"))
        if (carryover_msg or drift_hint_msg) and mode in ("advisory", "hybrid", "enforce"):
            return _prompt_nudge_response(platform, "\n".join(p for p in (carryover_msg, drift_hint_msg) if p))
        return {}

    task_key, decision_id, is_repo_planning = _sha256_short(normalized[:512], 16), _uuid4_str(), bool(intent.get("repo_planning", False))
    def _maybe_nudge(state: Dict[str, Any]) -> Tuple[Tuple[str, int, Optional[str]], bool]:
        ep_in, late_carry, modified = int(state.get("episode_id", 1)), None, False
        if carryover_msg is None and is_self_dbg_cand and isinstance(state.get("carryover_nudge_msg"), str) and state["carryover_nudge_msg"].strip():
            late_carry, state["carryover_nudge_msg"], modified = state["carryover_nudge_msg"].strip(), None, True
        if state.get("override_local_only"):
            return ("override", ep_in, late_carry), modified
        nudged = state["nudged_tasks"]
        if task_key in nudged:
            if is_repo_planning and not state.get("repo_planning_active"):
                state["repo_planning_active"] = True
                return ("dedup", ep_in, late_carry), True
            return ("dedup", ep_in, late_carry), modified
        state["nudged_tasks"] = (nudged + [task_key])[-50:]
        state["last_decision_id"] = decision_id
        if is_repo_planning:
            state["repo_planning_active"] = True
        return ("nudge", ep_in, late_carry), True

    outcome, ep_id, late_carry = _with_session_state(platform, payload, _maybe_nudge)
    carryover_msg = carryover_msg or late_carry
    if outcome == "dedup":
        if (carryover_msg or drift_hint_msg) and mode in ("advisory", "hybrid", "enforce"):
            return _prompt_nudge_response(platform, "\n".join(p for p in (carryover_msg, drift_hint_msg) if p))
        return {}
    if outcome == "override":
        _record_prompt_decision(platform, payload, mode, ep_id, decision_id, opts, intent, action="none", reason="override_local_only", candidate=True, eligible=False, bg_skip_reason="override_local_only")
        return {}

    nudge_reason = str(intent.get("reason") or "heavy_intent_prompt")
    if nudge_reason not in VALID_DECISION_REASONS:
        nudge_reason = "heavy_intent_prompt"
    bg_job_id, bg_skip_reason, bg_pool, bg_tier, bg_model, bg_thinking = _try_bg_predispatch(opts, mode, intent, normalized, payload, nudge_reason, rec_model, rec_thinking, is_repo_planning)
    _record_prompt_decision(platform, payload, mode, ep_id, decision_id, opts, intent, action="nudge", reason=nudge_reason, candidate=True, eligible=True, bg_skip_reason=bg_skip_reason, intent_tier=intent.get("tier", "heavy"), repo_planning=is_repo_planning, execution_writing=bool(intent.get("execution_writing", False)), background_dispatched=bool(bg_job_id), job_id=bg_job_id, predispatch_pool=bg_pool, predispatch_tier=bg_tier)
    _record_funnel_event({
        "event": "prompt_nudge", "event_type": "prompt_nudge", "platform": platform, "mode": mode, "episode_id": ep_id, "decision_id": decision_id,
        "action": "nudge", "reason": nudge_reason, "intent_tier": intent.get("tier", "heavy"), "recommended_model": rec_model, "recommended_thinking": rec_thinking,
        "browser_policy": browser_policy, "bg_skip_reason": bg_skip_reason, "background_dispatched": bool(bg_job_id), "job_id": bg_job_id, "predispatch_pool": bg_pool, "predispatch_tier": bg_tier, "decision": "nudge", "status": "ok",
    }, payload=payload, platform=platform)
    msg = _build_prompt_nudge_message(tier=str(intent.get("tier") or "heavy"), repo_planning=is_repo_planning, execution_writing=bool(intent.get("execution_writing", False)), recommended_model=bg_model if bg_job_id else rec_model, recommended_thinking=bg_thinking if bg_job_id else rec_thinking, browser_policy=browser_policy, bg_job_id=bg_job_id, decision_id=decision_id, is_fanout=bool(_FANOUT_RE.search(normalized)), is_stacktrace=("pasted_log_stack" in (intent.get("signals") or [])), bg_pool=bg_pool, task_type=str(intent.get("task_type") or "") or None)
    if mode in ("advisory", "hybrid", "enforce"):
        msg = "\n".join(p for p in (carryover_msg, msg, drift_hint_msg) if p)
    return _prompt_nudge_response(platform, msg)


def _parse_args_dict(raw_args: Any) -> Dict[str, Any]:
    if isinstance(raw_args, dict):
        return raw_args
    if isinstance(raw_args, str) and raw_args.strip():
        with contextlib.suppress(Exception):
            parsed = json.loads(raw_args.strip())
            if isinstance(parsed, dict):
                return parsed
    return {}


_TOOL_ALIASES = {
    **{k: "mcp_agy-fast_fast_read_slices" for k in ("fast_read_slices", "agy-fast:fast_read_slices", "agy-fast.fast_read_slices", "mcp_agy-fast_fast_read_slices")},
    **{k: "mcp_agy-fast_fast_batch_search" for k in ("fast_batch_search", "agy-fast:fast_batch_search", "agy-fast.fast_batch_search", "mcp_agy-fast_fast_batch_search")},
    **{k: "mcp_agy-fast_fast_search" for k in ("fast_search", "agy-fast:fast_search", "agy-fast.fast_search", "mcp_agy-fast_fast_search")},
}


def _normalize_tool_name(name: str) -> str:
    s = str(name or "").strip()
    return _TOOL_ALIASES.get(s, s)


def _extract_tool_use_id(platform: str, payload: Dict[str, Any]) -> Optional[str]:
    tc = payload.get("toolCall")
    if isinstance(tc, dict) and isinstance(tc.get("id"), str) and tc["id"].strip():
        return tc["id"].strip()
    return next((payload[k].strip() for k in ("tool_use_id", "toolUseId", "toolCallId") if isinstance(payload.get(k), str) and payload[k].strip()), None)


def _extract_tool_call(platform: str, payload: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    tc = payload.get("toolCall")
    name, args = (str(tc.get("name") or "").strip(), _parse_args_dict(tc.get("args"))) if isinstance(tc, dict) else (str(payload.get("tool_name") or "").strip(), _parse_args_dict(payload.get("tool_input")))
    if name == "call_mcp_tool":
        inner = str(args.get("ToolName") or args.get("toolName") or args.get("tool_name") or "").strip()
        if inner:
            return _normalize_tool_name(inner), _parse_args_dict(args.get("Arguments") if "Arguments" in args else args.get("arguments"))
    return _normalize_tool_name(name), args


def _to_int(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _normalize_path(raw_path: str, cwd: str) -> str:
    exp = os.path.expanduser(raw_path.strip())
    if not os.path.isabs(exp):
        exp = os.path.join(os.path.expanduser(cwd) if cwd else os.getcwd(), exp)
    try:
        return os.path.realpath(exp)
    except OSError:
        return os.path.abspath(exp)


def _file_identity(raw_path: str, cwd: str) -> Tuple[str, str]:
    np = _normalize_path(raw_path, cwd)
    try:
        st = os.stat(np)
        return np, f"{st.st_dev}:{st.st_ino}"
    except OSError:
        return np, ""


def _is_whitelisted_path(norm_path: str, extra_segments: Tuple[str, ...] = ()) -> bool:
    p = norm_path.replace("\\", "/")
    if p.startswith("/tmp/") or any(s and s in p for s in WHITELIST_SEGMENTS + tuple(extra_segments)):
        return True
    base = os.path.basename(p)
    return base in WHITELIST_TELEMETRY_FILENAMES or "transcript" in base.lower()


def _is_archive_result_path(norm_path: str) -> bool:
    return bool(ARCHIVE_RESULT_RE.search(norm_path.replace("\\", "/")))


def _count_lines_capped(file_path: str, cap: int = LARGE_FILE_SCAN_CAP) -> int:
    if not file_path or not os.path.isfile(file_path):
        return 0
    newlines = total_bytes = 0
    last_byte = b""
    try:
        with open(file_path, "rb") as fh:
            while (chunk := fh.read(65536)):
                total_bytes += len(chunk); newlines += chunk.count(b"\n"); last_byte = chunk[-1:]
                if newlines > cap:
                    return newlines
    except OSError:
        return 0
    return 0 if total_bytes == 0 else (newlines + (1 if last_byte != b"\n" else 0))


def _merge_intervals(intervals: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    if not intervals:
        return []
    merged = [sorted(intervals)[0]]
    for s, e in sorted(intervals)[1:]:
        ps, pe = merged[-1]
        if s <= pe:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))
    return merged


def _extract_read_requests_detailed(tool_name: str, args: Dict[str, Any], cwd: str) -> Tuple[List[Dict[str, Any]], List[str]]:
    requests, parse_issues = [], []
    if tool_name == "mcp_agy-fast_fast_read_slices" and any(k in args for k in ("outlines", "slices", "lineRanges")):
        grouped, outline_items = {}, {}
        def _bucket(raw_p: str) -> Dict[str, Any]:
            np, di = _file_identity(raw_p, cwd)
            return grouped.setdefault(f"devino:{di}" if di else f"path:{np}", {"norm_path": np, "dev_ino": di, "intervals": [], "extra_widths": [], "has_unknown": False})
        def _bad(b: Optional[Dict[str, Any]], issue: str) -> None:
            if b is not None: b["has_unknown"] = True
            parse_issues.append(issue)

        for item in (args.get("outlines") if isinstance(args.get("outlines"), list) else ()):
            rp = item.strip() if isinstance(item, str) else (str(item.get("path") or item.get("Path") or item.get("file_path") or "").strip() if isinstance(item, dict) else "")
            if rp:
                np, di = _file_identity(rp, cwd)
                outline_items[f"devino:{di}" if di else f"path:{np}"] = (np, di)

        slices = args.get("slices")
        if slices is not None and not isinstance(slices, list): _bad(None, "parse_error")
        elif isinstance(slices, list):
            for entry in slices:
                if not isinstance(entry, dict) or not (rp := str(entry.get("path") or entry.get("Path") or entry.get("file_path") or entry.get("file") or "").strip()):
                    _bad(None, "parse_error"); continue
                b = _bucket(rp)
                if "ranges" in entry:
                    rr = entry.get("ranges")
                    if rr is None or rr == []: _bad(b, "unknown_width")
                    elif not isinstance(rr, list): _bad(b, "parse_error")
                    else:
                        for rng in rr:
                            s, e = (_to_int(rng[0]), _to_int(rng[1])) if isinstance(rng, (list, tuple)) and len(rng) == 2 else (None, None)
                            if s is None or e is None or s < 1 or e < s: _bad(b, "parse_error")
                            else: b["intervals"].append((s, e))
                else:
                    s = _to_int(entry["start_line"] if entry.get("start_line") is not None else entry.get("StartLine"))
                    e = _to_int(entry["end_line"] if entry.get("end_line") is not None else entry.get("EndLine"))
                    lim = _to_int(entry.get("limit"))
                    if s is not None and e is not None and s >= 1 and e >= s: b["intervals"].append((s, e))
                    elif lim is not None and lim >= 1: b["extra_widths"].append(lim)
                    else: _bad(b, "unknown_width")

        lr = args.get("lineRanges")
        if lr is not None and not isinstance(lr, list): _bad(None, "parse_error")
        elif isinstance(lr, list):
            for item in lr:
                if not isinstance(item, str) or not item.strip(): _bad(None, "parse_error"); continue
                text = item.strip()
                if ":" not in text: _bad(_bucket(text), "unknown_width"); continue
                rp, rspec = (x.strip() for x in text.rsplit(":", 1))
                if not rp: _bad(None, "parse_error"); continue
                b = _bucket(rp)
                if not rspec: _bad(b, "unknown_width"); continue
                for tok in rspec.split(","):
                    m = re.match(r"^(\d+)-(\d+)$", tok.strip())
                    if not m or int(m.group(1)) < 1 or int(m.group(2)) < int(m.group(1)): _bad(b, "parse_error")
                    else: b["intervals"].append((int(m.group(1)), int(m.group(2))))

        for b in grouped.values():
            if b["has_unknown"]: width: Optional[int] = None
            else:
                merged = _merge_intervals(b["intervals"])
                max_span = max([e - s + 1 for s, e in merged] + b["extra_widths"], default=0)
                total = sum(e - s + 1 for s, e in merged) + sum(b["extra_widths"])
                width = max(max_span, total) if (merged or b["extra_widths"]) else None
            requests.append({"norm_path": b["norm_path"], "dev_ino": b["dev_ino"], "width": width, "is_outline": False})
        for canon, (np, di) in outline_items.items():
            if canon not in grouped: requests.append({"norm_path": np, "dev_ino": di, "width": 1, "is_outline": True})
        return requests, parse_issues

    raw_path = str(args.get("Path") or args.get("file_path") or args.get("AbsolutePath") or args.get("path") or "").strip()
    if not raw_path: return requests, parse_issues
    lim = _to_int(args.get("limit"))
    if tool_name == "Read": width = lim if (lim is not None and lim >= 1) else None
    else:
        s = _to_int(args["StartLine"] if args.get("StartLine") is not None else args.get("start_line"))
        e = _to_int(args["EndLine"] if args.get("EndLine") is not None else args.get("end_line"))
        width = (e - s + 1) if (s is not None and e is not None and s >= 1 and e >= s) else (lim if (lim is not None and lim >= 1) else None)
    np, di = _file_identity(raw_path, cwd)
    requests.append({"norm_path": np, "dev_ino": di, "width": width, "is_outline": False})
    return requests, parse_issues


_PYTHON_NOARG_FLAGS = frozenset({"-B", "-E", "-I", "-O", "-OO", "-P", "-S", "-s", "-u", "-v", "-x", "-q"})


def _split_shell_segments(cmd: str) -> List[str]:
    segments, buf, in_s, in_d, esc, i, n = [], [], False, False, False, 0, len(cmd)
    while i < n:
        ch = cmd[i]
        if esc:
            buf.append(ch); esc = False; i += 1; continue
        if in_s:
            if ch == "'":
                in_s = False
            buf.append(ch); i += 1; continue
        if in_d:
            if ch == "\\":
                esc = True
            elif ch == '"':
                in_d = False
            buf.append(ch); i += 1; continue
        if ch == "\\":
            esc = True; buf.append(ch); i += 1; continue
        if ch in ("'", '"'):
            if ch == "'": in_s = True
            else: in_d = True
            buf.append(ch); i += 1; continue
        if ch == "#" and (not buf or buf[-1].isspace()):
            while i < n and cmd[i] != "\n":
                i += 1
            continue
        if ch in (";", "\n") or cmd[i:i + 2] in ("&&", "||"):
            if (seg := "".join(buf).strip()):
                segments.append(seg)
            buf = []
            i += 2 if cmd[i:i + 2] in ("&&", "||") else 1
            continue
        buf.append(ch); i += 1
    if (tail := "".join(buf).strip()):
        segments.append(tail)
    return segments


def _classify_bridge_command(cmd: str) -> str:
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
        exe, rest = os.path.basename(tokens[0]), None
        if exe == "agy-bridge":
            rest = tokens[1:]
        elif _PYTHON_BIN_RE.match(exe):
            idx = 1
            while idx < len(tokens):
                tok = tokens[idx]
                if tok in _PYTHON_NOARG_FLAGS or tok.startswith(("-W", "-X")) and len(tok) > 2:
                    idx += 1
                elif tok in ("-W", "-X") and idx + 1 < len(tokens):
                    idx += 2
                elif tok.startswith("-"):
                    break
                else:
                    if os.path.basename(tok) == "bridge.py":
                        rest = tokens[idx + 1:]
                    break
        if rest is None:
            continue
        sub_idx = next((idx for idx, t in enumerate(rest) if not t.startswith("-")), -1)
        sub = rest[sub_idx] if sub_idx >= 0 else ""
        if sub in ("run", "ask", "fanout"):
            return "run_collect"
        if sub == "collect" or (sub == "pull-doc" and "--collect" in rest):
            return "collect"
        if sub == "jobs" and next((t for t in rest[sub_idx + 1:] if not t.startswith("-")), "") in ("wait", "collect"):
            return "collect"
        if sub in ("pack", "relay", "handoff"):
            found_start = True
    return "start" if found_start else ""


def _collect_response_texts(val: Any, out: List[str]) -> None:
    if isinstance(val, str):
        if val:
            out.append(val)
    elif isinstance(val, list):
        for item in val:
            _collect_response_texts(item, out)
    elif isinstance(val, dict):
        for k in ("output", "stdout", "stderr", "text", "message", "content"):
            if k in val:
                _collect_response_texts(val[k], out)


_LINE0_ERROR_PREFIXES = ("Error:", "BridgeError:", "BridgeTimeoutError:", "Traceback (most recent call last):")


def _looks_like_completed_bridge_result(txt: str) -> bool:
    return "# Result:" in txt or "[agy-bridge autopilot job=" in txt


def _gather_payload_texts_and_dicts(payload: Dict[str, Any]) -> Tuple[List[str], List[Dict[str, Any]]]:
    texts, dicts = [], []
    for k in ("output", "stdout", "stderr"):
        _collect_response_texts(payload.get(k), texts)
    for rk in ("tool_response", "toolResponse", "result", "response"):
        resp = payload.get(rk)
        if isinstance(resp, dict):
            dicts.append(resp)
            _collect_response_texts(resp, texts)
        elif isinstance(resp, str):
            texts.append(resp)
    return texts, dicts


def _post_tool_succeeded(payload: Dict[str, Any], *, via_mcp: bool = False) -> bool:
    def _has_err(d: Dict[str, Any]) -> bool:
        return bool(d.get("error") or d.get("is_error") is True or d.get("isError") is True or any((v := _to_int(d.get(k))) is not None and v != 0 for k in ("exitCode", "returncode", "exit_code")))

    if _has_err(payload):
        return False
    texts, resp_dicts = _gather_payload_texts_and_dicts(payload)
    if any(_has_err(d) for d in resp_dicts):
        return False
    if via_mcp:
        all_t = "\n".join(texts)
        if not (_looks_like_completed_bridge_result(all_t) or any(str(d.get("status") or "").strip().lower() in ("done", "completed") for d in [payload, *resp_dicts])):
            if any(d.get("ok") is False or d.get("timed_out") is True for d in [payload, *resp_dicts]):
                return False
    for txt in texts:
        m = re.search(r"Command exited with code\s+(-?\d+)", txt)
        if m and int(m.group(1)) != 0:
            return False
        if _looks_like_completed_bridge_result(txt):
            continue
        stripped = txt.lstrip()
        if stripped.startswith(_LINE0_ERROR_PREFIXES):
            return False
        if via_mcp and not re.search(r'"status"\s*:\s*"(?:done|completed)"', stripped, re.I) and re.search(r'"ok"\s*:\s*false\b|"timed_out"\s*:\s*true\b', stripped):
            return False
    return True


def _record_seen_tool_id(state: Dict[str, Any], key: str) -> None:
    seen = state.setdefault("seen_tool_ids", [])
    if key not in seen:
        state["seen_tool_ids"] = (seen + [key])[-MAX_SEEN_TOOL_IDS:]


def _reset_episode_on_collect(state: Dict[str, Any], *, from_collect_cmd: bool = False) -> Tuple[int, Optional[str]]:
    completed_ep, last_dec_id = int(state.get("episode_id", 1)), state.get("last_decision_id")
    was_in_prog = state.get("bridge_status") == "in_progress"
    state.update({
        "large_files": [], "large_file_ids": [], "cum_read_lines": 0, "cum_read_bytes": 0, "file_read_lines": {},
        "budget_soft_nudged": False, "pending_post_nudge": None, "carryover_nudge_msg": None, "soft_warned_episode": 0,
        "repo_planning_active": False, "bridge_status": "idle", "bridge_started_at": None, "bridge_in_flight_bg": False,
        "seen_eval_prompt_hashes": [], "episode_id": completed_ep + 1, "last_collected_at": time.time(), "last_decision_id": None,
    })
    if from_collect_cmd or was_in_prog:
        state["pending_collect_audit"] = True
    return completed_ep, last_dec_id if isinstance(last_dec_id, str) else None


def _estimate_read_volume(norm_path: str, width: Optional[int], scan_cap: int = LARGE_FILE_SCAN_CAP) -> Tuple[int, int, int]:
    """Return (actual_lines, est_lines, est_bytes) for one read request."""
    actual = _count_lines_capped(norm_path, scan_cap)
    try:
        fsz = int(os.path.getsize(norm_path)) if os.path.isfile(norm_path) else 0
    except OSError:
        fsz = 0
    if width is not None and width >= 1:
        est_l = min(width, actual) if actual > 0 else width
        est_b = min(fsz, int(fsz * (est_l / actual))) if (actual > 0 and fsz > 0) else (min(fsz, est_l * 64) if fsz > 0 else est_l * 64)
    else:
        est_l, est_b = actual, fsz
    return actual, max(0, est_l), max(0, est_b)


def _maybe_reset_archive_state(state: Dict[str, Any], requests: List[Dict[str, Any]]) -> bool:
    for req in requests:
        if not req["is_outline"] and _is_archive_result_path(req["norm_path"]):
            if state.get("bridge_status") == "in_progress" or state["large_files"] or state["large_file_ids"] or state.get("cum_read_lines", 0) > 0:
                _reset_episode_on_collect(state, from_collect_cmd=False)
                return True
            return False
    return False


def _pre_eval_res(ep_id: int, *, triggered: bool = False, info: Any = None, already_logged: bool = False, should_deny: bool = False, candidate: bool = False, eligible: bool = False, unknown_width: bool = False, action: str = "none", reason: str = "below_threshold", cum_lines: Optional[int] = None, cum_bytes: Optional[int] = None, tracked_files: Optional[List[str]] = None) -> Dict[str, Any]:
    return {"triggered": triggered, "info": info, "already_logged": already_logged, "episode_id": ep_id, "should_deny": should_deny, "candidate": candidate, "eligible": eligible, "unknown_width": unknown_width, "action": action, "reason": reason, "cum_lines": cum_lines, "cum_bytes": cum_bytes, "tracked_files": tracked_files}


def _handle_pre_tool_use(platform: str, payload: Dict[str, Any], mode: str) -> Dict[str, Any]:
    tool_name, args = _extract_tool_call(platform, payload)
    if tool_name in CMD_TOOLS or tool_name not in READ_TOOLS:
        return _allow_response(platform, "PreToolUse")
    cfg = _load_guard_config_options()
    extra_wl = cfg["extra_whitelist_segments"]
    requests, parse_issues = _extract_read_requests_detailed(tool_name, args, _extract_payload_cwd(payload))
    unique_issues = list(dict.fromkeys(parse_issues))
    if not requests and not unique_issues:
        return _allow_response(platform, "PreToolUse")
    tool_id = _extract_tool_use_id(platform, payload)

    def _emit_unknown_width(ep: Optional[int], dec_id: str) -> None:
        for issue in unique_issues:
            _record_funnel_event({"event": "unknown_width", "event_type": "pre_tool_use", "platform": platform, "mode": mode, "episode_id": ep, "decision_id": dec_id, "decision": "parse_warning", "tool": tool_name, "issue": issue, "status": issue, "reason": "unknown_width"}, payload=payload, platform=platform)

    if not requests and unique_issues:
        dec_id, ep_id = _uuid4_str(), _peek_session_episode_id(platform, payload)
        _record_funnel_event({"event": "guard_decision", "event_type": "guard_decision", "platform": platform, "mode": mode, "episode_id": ep_id, "decision_id": dec_id, "candidate": True, "eligible": False, "unknown_width": True, "action": "none", "reason": "unknown_width", "tool": tool_name}, payload=payload, platform=platform)
        _emit_unknown_width(ep_id, dec_id)
        return _allow_response(platform, "PreToolUse")

    if not unique_issues and all(_is_whitelisted_path(r["norm_path"], extra_wl) for r in requests):
        if any((not r["is_outline"]) and _is_archive_result_path(r["norm_path"]) for r in requests):
            def _archive_reset(st: Dict[str, Any]) -> Tuple[None, bool]:
                if tool_id and f"pre:{tool_id}:allow" in st["seen_tool_ids"]:
                    return None, False
                mod = _maybe_reset_archive_state(st, requests)
                if tool_id:
                    _record_seen_tool_id(st, f"pre:{tool_id}:allow"); mod = True
                return None, mod
            _with_session_state(platform, payload, _archive_reset)
        return _allow_response(platform, "PreToolUse")

    decision_id, has_unknown = _uuid4_str(), bool(unique_issues)
    ev_cwd = str((payload or {}).get("cwd") or (payload or {}).get("workspace") or os.getcwd())

    def _evaluate(state: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
        ep_id = int(state.get("episode_id", 1))
        if tool_id:
            if f"pre:{tool_id}:allow" in state["seen_tool_ids"]:
                return _pre_eval_res(ep_id, already_logged=True), False
            if f"pre:{tool_id}:deny" in state["seen_tool_ids"]:
                return _pre_eval_res(ep_id, triggered=True, info=(len(state["large_files"]) + 1, 0, "", "large_file_budget_reached"), already_logged=True, should_deny=True), False
        modified = _maybe_reset_archive_state(state, requests)
        if modified:
            ep_id = int(state.get("episode_id", 1))
        if state.get("override_local_only"):
            if tool_id:
                _record_seen_tool_id(state, f"pre:{tool_id}:allow"); modified = True
            return _pre_eval_res(ep_id, candidate=True, unknown_width=has_unknown, reason="override_local_only"), modified
        if state.get("bridge_status") == "in_progress":
            sa = state.get("bridge_started_at")
            if sa is not None and (time.time() - float(sa)) <= BRIDGE_IN_PROGRESS_TTL_SECONDS:
                if tool_id:
                    _record_seen_tool_id(state, f"pre:{tool_id}:allow"); modified = True
                return _pre_eval_res(ep_id, candidate=True, unknown_width=has_unknown, reason="bridge_in_progress"), modified
            state["bridge_status"], state["bridge_started_at"], state["bridge_in_flight_bg"], modified = "idle", None, False, True

        all_sliced = (not has_unknown) and all(req["is_outline"] or _is_whitelisted_path(req["norm_path"], extra_wl) or (req["width"] is not None and 1 <= req["width"] <= WIDE_READ_THRESHOLD) for req in requests)
        req_vols, p_lines, p_bytes, frl = [], int(state.get("cum_read_lines", 0)), int(state.get("cum_read_bytes", 0)), dict(state.get("file_read_lines") or {})
        for req in requests:
            if req["is_outline"] or _is_whitelisted_path(req["norm_path"], extra_wl):
                continue
            np = req["norm_path"]
            al, el, eb = _estimate_read_volume(np, req["width"], scan_cap=LARGE_FILE_SCAN_CAP)
            fh = _sha256_short(np, 12)
            prev_fl = int(frl.get(fh, 0))
            if al > 0 and (req["width"] is None or req["width"] >= al) and (np in state["large_files"] or (req["dev_ino"] and req["dev_ino"] in state["large_file_ids"]) or prev_fl >= al):
                dl = db = 0
            elif al > 0 and req["width"] is None:
                dl = max(0, al - prev_fl)
                db = min(eb, int(round(eb * (dl / al)))) if dl > 0 else 0
            else:
                dl, db = el, eb
            p_lines += dl; p_bytes += db
            frl[fh] = min(al, prev_fl + dl) if al > 0 else (prev_fl + dl)
            req_vols.append((req, al, dl, db))

        trig: Optional[Tuple[int, int, str, str]] = None
        any_gt_300 = False
        eff_limit = 2 if state.get("repo_planning_active", False) else LARGE_FILE_COUNT_LIMIT
        large_files, large_ids = list(dict.fromkeys(state["large_files"])), list(dict.fromkeys(state["large_file_ids"]))
        for req, al, _el, _eb in req_vols:
            np, di, w, fh = req["norm_path"], req["dev_ino"], req["width"], _sha256_short(req["norm_path"], 12)
            if not (((w is None or w > WIDE_READ_THRESHOLD) and al > LARGE_FILE_LINE_THRESHOLD) or (al > LARGE_FILE_LINE_THRESHOLD and frl.get(fh, 0) >= cfg["per_file_slice_promote_lines"])):
                continue
            any_gt_300 = True
            if np in large_files or (di and di in large_ids):
                continue
            if len(large_files) + 1 >= eff_limit:
                trig = (len(large_files) + 1, al, np, "large_file_budget_reached")
                if mode in ("enforce", "hybrid"):
                    break
            large_files.append(np)
            if di and di not in large_ids:
                large_ids.append(di)
        if trig is None and (p_lines >= cfg["cum_lines_hard"] or p_bytes >= cfg["cum_bytes_hard"]):
            trig = (len(large_files), p_lines, req_vols[-1][0]["norm_path"] if req_vols else requests[0]["norm_path"], "cumulative_budget_reached")

        should_deny = False
        if trig is not None:
            if mode in ("enforce", "hybrid"):
                should_deny = True
            elif mode == "advisory" and cfg["warn_once_deny"] and int(state.get("soft_warned_episode", 0)) != ep_id:
                state["soft_warned_episode"], should_deny, modified = ep_id, True, True
        if not should_deny:
            state["large_files"], state["large_file_ids"] = large_files, large_ids
            if req_vols:
                state["cum_read_lines"], state["cum_read_bytes"], state["file_read_lines"], modified = p_lines, p_bytes, frl, True

        soft_trig = trig is None and not state.get("budget_soft_nudged") and (len(large_files) == (eff_limit - 1) or p_lines >= cfg["cum_lines_soft"] or p_bytes >= cfg["cum_bytes_soft"])
        if soft_trig and mode in ("advisory", "hybrid", "enforce"):
            state["budget_soft_nudged"] = True
            msg = (
                f'[agy-guard] Advisory: read {len(large_files)}/{eff_limit} large files (cum={p_lines} lines / {p_bytes // 1024} KiB). Prefer quick_outline + <=150-line slices, or offload via mcp_agy-gemini-bridge_bridge_run(project=".", files=[...], model="4 Neon", thinking="XHigh") or agy-bridge pack -> relay --mode auto -> collect. (decision_id={decision_id})'
                if mode == "advisory" else
                f"[agy-guard] Warning: {len(large_files)}/{eff_limit} large files read (cum={p_lines}/{cfg['cum_lines_hard']} lines). Next wide read or budget limit will block; switch to <=150-line slices or offload via bridge_run / agy-bridge pack -> relay --mode auto -> collect. (decision_id={decision_id})"
            )
            state["pending_post_nudge"], state["carryover_nudge_msg"], modified = {"kind": "soft_budget", "msg": msg}, msg, True
        if trig is not None and not should_deny and mode == "advisory":
            adv_files = _collect_session_offload_files(state, extra_paths=[r["norm_path"] for r in requests if isinstance(r, dict) and r.get("norm_path")], cwd=ev_cwd)
            smsg = f"[agy-guard] Advisory limit reached ({trig[3]}: {len(large_files)} large files, cum={p_lines} lines / {p_bytes // 1024} KiB). Offload now via {_format_bridge_run_call(adv_files)} (decision_id={decision_id})"
            state["pending_post_nudge"], state["carryover_nudge_msg"], modified = {"kind": "advisory_hard", "msg": smsg}, smsg, True

        if trig is not None:
            action, reason, cand, elig = ("deny" if should_deny else "would_deny"), trig[3], True, True
        elif soft_trig:
            action, reason, cand, elig = "none", "cumulative_budget_soft", True, True
        elif all_sliced:
            if tool_id:
                _record_seen_tool_id(state, f"pre:{tool_id}:allow"); modified = True
            return _pre_eval_res(ep_id, reason="sliced_within_budget", cum_lines=p_lines, cum_bytes=p_bytes), modified
        else:
            action, reason, cand, elig = "none", ("unknown_width" if has_unknown else "below_threshold"), (True if any_gt_300 else has_unknown), any_gt_300

        if elig:
            state["last_decision_id"], modified = decision_id, True
        if tool_id:
            _record_seen_tool_id(state, f"pre:{tool_id}:{'deny' if should_deny else 'allow'}"); modified = True
        tracked = _collect_session_offload_files(state, extra_paths=[r["norm_path"] for r in requests if isinstance(r, dict) and r.get("norm_path")], cwd=ev_cwd)
        return _pre_eval_res(ep_id, triggered=(trig is not None), info=trig, should_deny=should_deny, candidate=cand, eligible=elig, unknown_width=has_unknown, action=action, reason=reason, cum_lines=p_lines, cum_bytes=p_bytes, tracked_files=tracked), modified

    er = _with_session_state(platform, payload, _evaluate)
    triggered, info, already_logged, ep_id, should_deny = er["triggered"], er["info"], er["already_logged"], er["episode_id"], bool(er.get("should_deny", False))
    if not already_logged:
        _record_funnel_event({"event": "guard_decision", "event_type": "guard_decision", "platform": platform, "mode": mode, "episode_id": ep_id, "decision_id": decision_id, "candidate": er["candidate"], "eligible": er["eligible"], "unknown_width": er["unknown_width"], "action": er["action"], "reason": er["reason"], "tool": tool_name, "cum_read_lines": er.get("cum_lines"), "cum_read_bytes": er.get("cum_bytes")}, payload=payload, platform=platform)
        _emit_unknown_width(ep_id, decision_id)
    if not triggered or info is None:
        return _allow_response(platform, "PreToolUse")
    large_count, file_lines, target_norm, trig_reason = info
    decision = "deny" if should_deny else "would_deny"
    if not already_logged:
        _record_funnel_event({"event": decision, "event_type": "pre_tool_use", "platform": platform, "mode": mode, "episode_id": ep_id, "decision_id": decision_id, "action": decision, "reason": trig_reason, "decision": decision, "tool": tool_name, "large_files_count": large_count, "file_lines": file_lines, "file_hash": _sha256_short(target_norm, 12), "status": decision}, payload=payload, platform=platform)
    if not should_deny:
        return _allow_response(platform, "PreToolUse")
    deny_files = list(er.get("tracked_files") or []) or (_collect_session_offload_files({}, extra_paths=[target_norm], cwd=ev_cwd) if target_norm else [])
    return _deny_response(platform, _format_budget_deny_reason(trig_reason=trig_reason, large_count=large_count, file_lines=file_lines, cum_bytes=int(er.get("cum_bytes", 0) or 0), tracked_files=deny_files))


def _collect_session_offload_files(state: Dict[str, Any], *, extra_paths: Sequence[str] = (), cwd: str = "", max_files: int = 6) -> List[str]:
    """Return up to max_files deduplicated POSIX paths ordered by read line volume descending."""
    scores: Dict[str, int] = {}
    order: List[str] = []
    def _add(raw_p: Any, val: int, *, keep_max: bool = False) -> None:
        p = str(raw_p or "").strip()
        if not p:
            return
        scores[p] = max(scores.get(p, 0), val) if keep_max else scores.get(p, val)
        if p not in order:
            order.append(p)
    if isinstance(state, dict):
        if isinstance(state.get("file_read_lines"), dict):
            for rp, cnt in state["file_read_lines"].items():
                try:
                    _add(rp, int(cnt or 0), keep_max=True)
                except (TypeError, ValueError):
                    _add(rp, 0, keep_max=True)
        if isinstance(state.get("large_files"), (list, tuple)):
            for rp in state["large_files"]:
                _add(rp, 1)
    for rp in extra_paths:
        _add(rp, 0)
    cwd_clean = os.path.normpath(cwd).rstrip("/\\") if cwd else ""
    cwd_prefix = (cwd_clean.replace("\\", "/") + "/") if cwd_clean and cwd_clean != "/" else ""
    out: List[str] = []
    seen = set()
    for raw_p in sorted(order, key=lambda p: (-scores.get(p, 0), order.index(p))):
        norm = raw_p.replace("\\", "/")
        rel = (norm[len(cwd_prefix):] if cwd_prefix and norm.startswith(cwd_prefix) else norm).strip().replace('"', "").replace("\n", "").replace("\r", "")
        if rel and rel not in seen:
            seen.add(rel); out.append(rel)
            if len(out) >= max(1, int(max_files)):
                break
    return out


def _format_bridge_run_call(tracked_files: Sequence[str]) -> str:
    files_arg = ",".join(str(p) for p in tracked_files if str(p).strip()) or "<file1>,<file2>"
    return f'mcp_agy-gemini-bridge_bridge_run(project=".", files="{files_arg}", model="4 Neon", thinking="XHigh", prompt="<focused question>")'


def _format_budget_deny_reason(*, trig_reason: str, large_count: int, file_lines: int, cum_bytes: int, tracked_files: Sequence[str]) -> str:
    """Format hard-deny guidance with copy-pasteable bridge_run(files=...) as Option A."""
    prefix = f"[agy-guard] Cumulative context budget reached ({file_lines} lines / {cum_bytes // 1024} KiB)." if trig_reason == "cumulative_budget_reached" else f"[agy-guard] Wide read blocked on large file #{large_count} (>300 lines, width >{WIDE_READ_THRESHOLD})."
    return f"{prefix} Choose Option A (recommended): offload in one call via {_format_bridge_run_call(tracked_files)}; or Option B: inspect via quick_outline and targeted <=150-line slices (StartLine/EndLine or offset/limit <= 150)."


def _payload_indicates_bridge_done(payload: Optional[Dict[str, Any]]) -> bool:
    if not isinstance(payload, dict):
        return False
    texts, dicts = _gather_payload_texts_and_dicts(payload)
    for d in [payload, *dicts]:
        if str(d.get("status") or "").strip().lower() in ("done", "completed"):
            return True
        if isinstance(d.get("job"), dict) and str(d["job"].get("status") or "").strip().lower() in ("done", "completed"):
            return True
    return any(re.search(r'(?:"status"\s*:\s*"(?:done|completed)"|\bstatus\s*=\s*(?:done|completed)\b)', t, re.I) for t in texts)


def _unwrap_mcp_bridge_tool(tool_name: str, args: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    if tool_name == "call_mcp_tool":
        srv, tn = str(args.get("ServerName") or args.get("serverName") or ""), str(args.get("ToolName") or args.get("toolName") or "")
        if "agy-gemini-bridge" in srv and tn in ("run", "jobs", "bridge_run", "bridge_jobs"):
            return (tn if tn.startswith("bridge_") else f"bridge_{tn}"), _parse_args_dict(args.get("Arguments") or args.get("arguments"))
        return "", {}
    return tool_name, args


def _classify_bridge_mcp_call(tool_name: str, args: Dict[str, Any], payload: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """Classify native MCP bridge tool calls into start / run_collect actions."""
    eff_name, eff_args = _unwrap_mcp_bridge_tool(tool_name, args)
    if eff_name not in BRIDGE_MCP_TOOLS:
        return None
    if eff_name.endswith("_run"):
        return "start" if _is_truthy_flag(eff_args.get("background")) else "run_collect"
    if eff_name.endswith("_jobs"):
        act = str(eff_args.get("action") or "").strip().lower()
        if act in ("wait", "collect", "result", "get") or (act == "status" and _payload_indicates_bridge_done(payload)):
            return "run_collect"
        if act == "handoff":
            return "start"
    return None


def _is_mcp_bg_run_start(tool_name: str, args: Dict[str, Any]) -> bool:
    eff_name, eff_args = _unwrap_mcp_bridge_tool(tool_name, args)
    return eff_name.endswith("_run") and _is_truthy_flag(eff_args.get("background"))


def _emit_soft_nudge(platform: str, payload: Dict[str, Any], mode: str, ep_id: int, ldi: Optional[str], kind: str, msg: str) -> Dict[str, Any]:
    _record_funnel_event({"event": "soft_nudge", "event_type": "post_tool_use", "platform": platform, "mode": mode, "episode_id": ep_id, "last_decision_id": ldi, "kind": kind, "action": "nudge", "status": "ok"}, payload=payload, platform=platform)
    return _post_tool_nudge_response(platform, msg)


def _handle_post_tool_use(platform: str, payload: Dict[str, Any], mode: str) -> Dict[str, Any]:
    tool_name, args = _extract_tool_call(platform, payload)
    mcp_action = _classify_bridge_mcp_call(tool_name, args, payload=payload)
    via_mcp = mcp_action is not None
    if not _post_tool_succeeded(payload, via_mcp=via_mcp):
        return {}
    tool_id, is_bg_start = _extract_tool_use_id(platform, payload), _is_mcp_bg_run_start(tool_name, args)
    cmd = str(args.get("CommandLine") or args.get("command") or "")

    if tool_name in CMD_TOOLS or via_mcp:
        action = (mcp_action or "") if via_mcp else _classify_bridge_command(cmd)
        if action:
            def _update_cmd(state: Dict[str, Any]) -> Tuple[Optional[Tuple[str, int, Optional[str]]], bool]:
                if tool_id and f"post:{tool_id}" in state["seen_tool_ids"]:
                    return None, False
                if action in ("run_collect", "collect"):
                    cep, ldi = _reset_episode_on_collect(state, from_collect_cmd=True)
                    if tool_id: _record_seen_tool_id(state, f"post:{tool_id}")
                    return ("bridge_run_collected" if action == "run_collect" else "bridge_collected", cep, ldi), True
                if action == "start":
                    if state.get("bridge_status") == "in_progress":
                        ch = False
                        if is_bg_start and not state.get("bridge_in_flight_bg"):
                            state["bridge_in_flight_bg"], state["bridge_started_at"], ch = True, time.time(), True
                        if tool_id: _record_seen_tool_id(state, f"post:{tool_id}"); ch = True
                        return None, ch
                    state.update({"bridge_status": "in_progress", "bridge_started_at": time.time(), "bridge_in_flight_bg": bool(is_bg_start), "pending_post_nudge": None, "carryover_nudge_msg": None})
                    if tool_id: _record_seen_tool_id(state, f"post:{tool_id}")
                    ldi = state.get("last_decision_id")
                    return ("bridge_started", int(state.get("episode_id", 1)), ldi if isinstance(ldi, str) else None), True
                return None, False

            if (res := _with_session_state(platform, payload, _update_cmd)):
                ev_name, ep_id, ldi = res
                for name in (("bridge_started", "bridge_collected") if ev_name == "bridge_run_collected" else (ev_name,)):
                    _record_funnel_event({"event": name, "event_type": name, "platform": platform, "mode": mode, "episode_id": ep_id, "last_decision_id": ldi, "fast_path": ev_name == "bridge_run_collected", "via_mcp": via_mcp, "status": "ok"}, payload=payload, platform=platform)
            return {}

    is_read_cmd = (tool_name in CMD_TOOLS and not via_mcp) and bool(re.search(r"(?:^|[;|&]\s*)(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*(?:rg|grep|git\s+(?:-C\s+\S+\s+)?diff|cat|sed|awk)\b", cmd))
    if tool_name in SEARCH_TOOLS or is_read_cmd:
        texts, _ = _gather_payload_texts_and_dicts(payload)
        out_bytes = sum(len(t.encode("utf-8", errors="ignore")) for t in texts)
        if out_bytes >= 8192:
            cum_soft, added = int(_load_guard_config_options().get("cum_bytes_soft") or CUM_BYTES_SOFT_LIMIT), int(out_bytes * 0.5)
            def _update_search(state: Dict[str, Any]) -> Tuple[Optional[Tuple[str, int, Optional[str]]], bool]:
                if tool_id and f"post_search:{tool_id}" in state["seen_tool_ids"]:
                    return None, False
                nb = int(state.get("cum_read_bytes") or 0) + added
                state["cum_read_bytes"] = nb
                if tool_id: _record_seen_tool_id(state, f"post_search:{tool_id}")
                if nb >= cum_soft and not state.get("budget_soft_nudged") and mode in ("advisory", "hybrid", "enforce"):
                    state["budget_soft_nudged"] = True
                    msg = f'[agy-guard] Soft budget alert: cumulative search/read output reached {nb // 1024} KiB (>= {cum_soft // 1024} KiB soft limit). Offload multi-file investigation via mcp_agy-gemini-bridge_bridge_run(project=".", files=[...], model="4 Neon", thinking="XHigh").'
                    ldi = state.get("last_decision_id")
                    return (msg, int(state.get("episode_id", 1)), ldi if isinstance(ldi, str) else None), True
                return None, True
            if (nudge_res := _with_session_state(platform, payload, _update_search)):
                msg, ep_id, ldi = nudge_res
                return _emit_soft_nudge(platform, payload, mode, ep_id, ldi, "search_output_budget", msg)
        return {}

    if tool_name in READ_TOOLS:
        reqs, _ = _extract_read_requests_detailed(tool_name, args, _extract_payload_cwd(payload))
        if any((not r["is_outline"]) and _is_archive_result_path(r["norm_path"]) for r in reqs):
            def _mark_collected(st: Dict[str, Any]) -> Tuple[bool, bool]:
                if (tool_id and f"post:{tool_id}" in st["seen_tool_ids"]) or (st.get("bridge_status") != "in_progress" and not st["large_files"] and not st["large_file_ids"] and st.get("cum_read_lines", 0) <= 0):
                    return False, False
                _reset_episode_on_collect(st, from_collect_cmd=False)
                if tool_id: _record_seen_tool_id(st, f"post:{tool_id}")
                return True, True
            _with_session_state(platform, payload, _mark_collected)
            return {}
        if mode in ("advisory", "hybrid", "enforce"):
            def _consume_post(st: Dict[str, Any]) -> Tuple[Optional[Tuple[str, str, int, Optional[str]]], bool]:
                ppn = st.get("pending_post_nudge")
                if not isinstance(ppn, dict): return None, False
                st["pending_post_nudge"] = None
                msg = str(ppn.get("msg") or "").strip()
                if not msg: return None, True
                ldi = st.get("last_decision_id")
                return (str(ppn.get("kind") or "soft"), msg, int(st.get("episode_id", 1)), ldi if isinstance(ldi, str) else None), True
            if (consumed := _with_session_state(platform, payload, _consume_post)):
                kind, msg, ep_id, ldi = consumed
                return _emit_soft_nudge(platform, payload, mode, ep_id, ldi, kind, msg)
    return {}


def _handle_stop(platform: str, payload: Dict[str, Any], mode: str) -> Dict[str, Any]:
    state_path = os.path.join(_sessions_dir(), _session_key_filename(platform, payload))
    if not os.path.isfile(state_path):
        audit_result, ep_id, large_count = "not_applicable", None, 0
    else:
        def _inspect_stop(st: Dict[str, Any]) -> Tuple[Tuple[str, int, int], bool]:
            ep, lc = int(st.get("episode_id", 1)), len(st.get("large_files", []))
            if st.get("bridge_status") == "in_progress":
                sa = st.get("bridge_started_at")
                if st.get("bridge_in_flight_bg") and sa is not None and (time.time() - float(sa)) <= BRIDGE_IN_PROGRESS_TTL_SECONDS:
                    return ("background_in_flight", ep, lc), False
                st.update({"bridge_status": "idle", "bridge_started_at": None, "bridge_in_flight_bg": False})
                return ("pack_or_relay_uncollected", ep, lc), True
            if st.get("pending_collect_audit"):
                st["pending_collect_audit"] = False
                return ("collected", ep, lc), True
            return ("not_applicable", ep, lc), False
        audit_result, ep_id, large_count = _with_session_state(platform, payload, _inspect_stop)
    _record_funnel_event({"event": "stop_audit", "event_type": "stop_audit", "platform": platform, "mode": mode, "episode_id": ep_id, "audit_id": _uuid4_str(), "result": audit_result, "status": audit_result, "large_files_count": large_count}, payload=payload, platform=platform)
    return {}


def _parse_cli_args(argv: List[str]) -> Tuple[str, Optional[str]]:
    plat, ev, i = "agy", None, 0
    while i < len(argv):
        a = argv[i]
        if a == "--platform" and i + 1 < len(argv): plat, i = argv[i + 1].strip().lower(), i + 2
        elif a.startswith("--platform="): plat, i = a.split("=", 1)[1].strip().lower(), i + 1
        elif a == "--event" and i + 1 < len(argv): ev, i = argv[i + 1].strip(), i + 2
        elif a.startswith("--event="): ev, i = a.split("=", 1)[1].strip(), i + 1
        else: i += 1
    if plat not in VALID_PLATFORMS:
        raise ValueError(f"Unsupported platform: {plat}")
    if ev is not None and ev not in VALID_EVENTS:
        raise ValueError(f"Unsupported event: {ev}")
    return plat, ev


def evaluate_hook(platform: str, event: Optional[str], payload: Dict[str, Any]) -> Dict[str, Any]:
    """Evaluate a single hook invocation and return strict platform JSON."""
    if event is None:
        raw_ev = payload.get("hookEventName") or payload.get("hook_event_name")
        event = str(raw_ev).strip() if raw_ev else None
    if _is_exempt():
        return _allow_response(platform, event)
    if event == "PreToolUse":
        tool_name, _ = _extract_tool_call(platform, payload)
        if tool_name in CMD_TOOLS or tool_name not in READ_TOOLS:
            return _allow_response(platform, "PreToolUse")
    mode = _resolve_mode()
    if mode == "off":
        return _allow_response(platform, event)
    _opportunistic_cleanup(time.time())
    if event == "SessionStart":
        return _handle_session_start(platform, payload)
    if event in ("PreInvocation", "UserPromptSubmit"):
        return _handle_prompt_submit(platform, payload, mode)
    if event == "PreToolUse":
        return _handle_pre_tool_use(platform, payload, mode)
    if event == "PostToolUse":
        return _handle_post_tool_use(platform, payload, mode)
    if event == "Stop":
        return _handle_stop(platform, payload, mode)
    return _allow_response(platform, event)


def main(argv: Optional[List[str]] = None) -> int:
    platform, event = "agy", None
    try:
        platform, event = _parse_cli_args(sys.argv[1:] if argv is None else argv)
        global _PRE_READ_STDIN
        if argv is None and _PRE_READ_STDIN is not None:
            raw_stdin, _PRE_READ_STDIN = _PRE_READ_STDIN, None
        else:
            raw_stdin = sys.stdin.read()
        payload = json.loads(raw_stdin) if raw_stdin.strip() else {}
        if not isinstance(payload, dict):
            raise ValueError("Hook stdin JSON root must be an object")
        if event is None:
            raw_ev = payload.get("hookEventName") or payload.get("hook_event_name")
            event = str(raw_ev).strip() if raw_ev else None
        result = evaluate_hook(platform, event, payload)
    except Exception as exc:
        _log_guard_error(platform, event or "unknown", exc)
        result = _allow_response(platform, event)
    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
