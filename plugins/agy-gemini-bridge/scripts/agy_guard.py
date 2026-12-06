#!/usr/bin/env python3
"""Dual-platform (AGY / Claude Code) context offload guard hook.

Pure Python 3 stdlib, designed for <15ms normal execution and strict fail-open
safety. Separates AGY and Claude Code hook JSON schemas cleanly without mixing
fields, and tracks per-session offload progress in ~/.cache/agy-guard/sessions.
"""

from __future__ import annotations

import os
import sys

_PRE_READ_STDIN: str | None = None
if __name__ == "__main__" and len(sys.argv) == 1 and not any(
    os.environ.get(v) == "1" for v in ("AGY_GUARD_DISABLE_FAST_EXIT",)
):
    try:
        _raw0 = sys.stdin.read()
        _s0 = _raw0.strip()
        if not _s0 or _s0 == "{}":
            sys.stdout.write("{}\n")
            sys.stdout.flush()
            sys.exit(0)
        _PRE_READ_STDIN = _raw0
    except Exception:
        pass

try:
    import fcntl  # type: ignore[import-not-found]
except ImportError:
    fcntl = None  # type: ignore[assignment]
import hashlib
import json
import re
import shlex
import tempfile
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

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
    "heavy_intent_prompt",
    "everyday_intent_prompt",
    "below_threshold",
    "sliced_within_budget",
    "large_file_budget_reached",
    "cumulative_budget_soft",
    "cumulative_budget_reached",
    "unknown_width",
    "bridge_in_progress",
    "override_local_only",
    "whitelisted",
})
VALID_STOP_AUDIT_RESULTS = (
    "collected",
    "pack_or_relay_uncollected",
    "background_in_flight",
    "not_applicable",
)

VALID_PLATFORMS = ("agy", "claude")
VALID_EVENTS = (
    "SessionStart",
    "PreInvocation",
    "PreToolUse",
    "PostToolUse",
    "UserPromptSubmit",
    "Stop",
)
VALID_MODES = ("off", "shadow", "advisory", "hybrid", "enforce")
VALID_TRIGGER_SENSITIVITIES = ("conservative", "balanced", "proactive")
DEFAULT_TRIGGER_SENSITIVITY = "balanced"

EXEMPT_ENV_VARS = (
    "AGY_DISABLE_BRIDGE_GUARD_HOOK",
    "AGY_BRIDGE_INTERNAL_CALL",
    "AGY_CICD_WATCHDOG_ACTIVE",
)

READ_TOOLS = frozenset({
    "read_file",
    "Read",
    "mcp_agy-fast_fast_read_slices",
    "fast_read_slices",
    "view_file",
})
CMD_TOOLS = frozenset({"run_command", "Bash", "bash"})
SEARCH_TOOLS = frozenset({
    "Grep",
    "grep_search",
    "mcp_agy-fast_fast_batch_search",
    "fast_batch_search",
    "mcp_agy-fast_fast_search",
    "fast_search",
})
BRIDGE_MCP_TOOLS = frozenset({
    "mcp_agy-gemini-bridge_bridge_run",
    "mcp_agy-gemini-bridge_bridge_jobs",
    "bridge_run",
    "bridge_jobs",
})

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

WHITELIST_SEGMENTS = (
    "/.gemini/",
    "/skills/",
    "/artifacts/",
    "/brain/",
    "/03_ARCHIVE/",
    "/02_OUTBOX/",
)
WHITELIST_TELEMETRY_FILENAMES = frozenset({
    "guard_funnel.jsonl",
    "offload_events.jsonl",
    "latest_report.md",
    "latest_report.json",
    "x_publish_draft.md",
    "baseline_before_bridge.json",
})


class _LazyRegex:
    """Lazy-compiling regex proxy deferring re.compile until first use."""

    __slots__ = ("_pattern", "_flags", "_compiled")

    def __init__(self, pattern: str, flags: int = 0) -> None:
        self._pattern = pattern
        self._flags = flags
        self._compiled: Optional[Any] = None

    def _compile(self) -> Any:
        compiled = self._compiled
        if compiled is None:
            compiled = re.compile(self._pattern, self._flags)
            self._compiled = compiled
        return compiled

    @property
    def pattern(self) -> str:
        return self._pattern

    @property
    def flags(self) -> int:
        if self._compiled is not None:
            return int(self._compiled.flags)
        return self._flags | re.UNICODE

    @property
    def is_compiled(self) -> bool:
        return self._compiled is not None

    def search(self, *args: Any, **kwargs: Any) -> Any:
        return self._compile().search(*args, **kwargs)

    def match(self, *args: Any, **kwargs: Any) -> Any:
        return self._compile().match(*args, **kwargs)

    def fullmatch(self, *args: Any, **kwargs: Any) -> Any:
        return self._compile().fullmatch(*args, **kwargs)

    def findall(self, *args: Any, **kwargs: Any) -> Any:
        return self._compile().findall(*args, **kwargs)

    def finditer(self, *args: Any, **kwargs: Any) -> Any:
        return self._compile().finditer(*args, **kwargs)

    def sub(self, *args: Any, **kwargs: Any) -> Any:
        return self._compile().sub(*args, **kwargs)

    def subn(self, *args: Any, **kwargs: Any) -> Any:
        return self._compile().subn(*args, **kwargs)

    def split(self, *args: Any, **kwargs: Any) -> Any:
        return self._compile().split(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._compile(), name)
ARCHIVE_RESULT_RE = _LazyRegex(r"(?:^|/)(?:03_ARCHIVE|02_OUTBOX)/.*\.result\.md$")

WORKER_BRIEF_RE = _LazyRegex(
    r"(?:"
    r"^\s*你是[^\n]{0,160}(?:Swarm|swarm)"
    r"|^\s*\[(?:Stage|Worker|Subagent|Daemon)[^\]]{0,240}\]"
    r"|\bSwarm Worker\b"
    r"|^\s*You are this swarm's\b"
    r"|^\s*You are [^\n]{0,80}\b(?:worker|subagent)\b"
    r"|<!--\s*AGY_BRIDGE_META\b"
    r"|^\s*#\s*Task:\s*"
    r"|^\s*#{1,3}\s*(?:Subagent|Worker|Swarm|Stage)\b"
    r"|^\s*(?:【(?:子任务|子代理|Worker|Swarm)|请作为(?:子代理|子智能体|Swarm|Worker))"
    r"|<(?:\s*)?(?:subagent_task|worker_instructions)\b"
    r")",
    re.IGNORECASE | re.MULTILINE,
)
AUTOMATED_BANNER_RE = _LazyRegex(
    r"(?:^\s*\[agyd\b|^\s*【副手裁决】)",
    re.IGNORECASE,
)
OVERRIDE_RE = _LazyRegex(
    r"(?:local-only|(?:不走|不用|不要用|无需用|禁用|关闭|跳过)\s*bridge|"
    r"(?<![A-Za-z])(?:skip|no|disable|without)\s+bridge(?![A-Za-z]))",
    re.IGNORECASE,
)

# Multi-signal heavy-intent classifier (Layer 0..3)
CLAUSE_SPLIT_RE = _LazyRegex(
    r"[，,。;；!！?？\n]|\.(?=\s|$)|(?:\s+(?:but|however|instead)\s+)|(?:但是|但|不过|而是)",
    re.IGNORECASE,
)
NEGATION_CLAUSE_RE = _LazyRegex(
    r"(?:不要|无需|不用|不必|(?<![区特差识判鉴类级性告别离分])别(?![人的处离])|禁止|跳过|免于|不做|不进行|不跑|不需要|"
    r"(?<![A-Za-z])(?:no|not|without|skip|avoid|don't|do\s+not|never)(?![A-Za-z]))"
    r"\s*(?:再|去|做|跑|进行|执行|用|do|run|use)?",
    re.IGNORECASE,
)
EXPLICIT_LIGHT_PHRASE_RE = _LazyRegex(
    r"(?:"
    r"(?:把|将)?第?\s*\d+\s*行[^\n]{0,20}(?:改|换|删|加)|"
    r"改(?:一下|为|成)\s*[^\n]{0,18}(?:版本号|拼写|错别字|变量名)|"
    r"改这(?:一|个)函数|"
    r"只改(?:这|那)?(?:一|1)(?:处|行|个文件)|"
    r"小改一下|"
    r"(?<![A-Za-z])(?:"
    r"fix\s+(?:a\s+|the\s+)?typo|"
    r"(?:fix|edit|change|only)\s+(?:on\s+)?lines?\s+\d{1,7}(?:\s*[-–]\s*\d{1,7})?|"
    r"bump\s+version|rename\s+(?:this|the)\s+(?:var|function|symbol)|"
    r"single[-\s]{0,4}line\s+fix|one-?liner|quick\s+fix|hotfix\s+line"
    r")(?![A-Za-z])"
    r")",
    re.IGNORECASE,
)
LIGHT_EDIT_ANCHOR_RE = _LazyRegex(
    r"(?:"
    r"(?:把|将)?第?\s*\d+\s*行[^\n]{0,20}(?:改|换|删|加)|"
    r"第\s*\d+\s*行|"
    r"改(?:一下|为|成)\s*[^\n]{0,18}(?:版本号|拼写|错别字|变量名)|"
    r"改这(?:一|个)函数|"
    r"只改(?:这|那)?(?:一|1)(?:处|行|个文件)|"
    r"小改一下|"
    r"(?<![A-Za-z0-9_.-])[A-Za-z0-9_.-]{1,80}\.[A-Za-z]{1,6}:\d{1,7}(?:-\d{1,7})?|"
    r"(?<![A-Za-z])(?:"
    r"fix\s+(?:a\s+|the\s+)?typo|on\s+line\s+\d{1,7}|lines?\s+\d{1,7}(?:\s*[-–]\s*\d{1,7})?|"
    r"bump\s+version|rename\s+(?:this|the)\s+(?:var|function|symbol)|"
    r"single[-\s]{0,4}line\s+fix|one-?liner|quick\s+fix|hotfix\s+line"
    r")(?![A-Za-z])"
    r")",
    re.IGNORECASE,
)
LOCAL_GIT_ONLY_RE = _LazyRegex(
    r"^(?:(?:同意|确认|批准|直接|请|现在|先|帮我)[,，\s]*){0,3}"
    r"(?:直接)?(?:git\s+)?"
    r"(?:合并(?:进入|到)?(?:\s*(?!(?:and|then|after|before|audit|review|update|check|explain)\b)[A-Za-z0-9_./-]{1,64})?|"
    r"(?:merge|cherry-pick|rebase|push|checkout|pull)(?:\s+(?:-b\s+)?(?!(?:and|then|after|before|audit|review|update|check|explain)\b)[A-Za-z0-9_./-]{1,64}){0,2}"
    r"(?:\s+(?:into|to)\s+[A-Za-z0-9_./-]{1,64})?)"
    r"(?:\s*(?:分支|branch|main|master|origin)){0,2}[!！。.\s]*$",
    re.IGNORECASE,
)
STRONG_HEAVY_RE = _LazyRegex(
    r"(?:"
    r"全库梳理|全库|架构摸底|全仓|盲审|深度调研|大量日志|日志分析|长\s*rfc|rfc\s*起草|"
    r"读\s*3\s*个以上大文件|3\s*个以上[^\n]{0,12}大文件|>=\s*3[^\n]{0,12}大文件|读多个大文件|"
    r"(?:写|起草|撰写|输出|生成)[^\n]{0,24}(?:长文|深度(?:文章|分析|报告)|thread|推文(?:串)?|"
    r"技术方案|设计文档|架构文档|重构方案|prd|rfc)|"
    r"配(?:一张|上)?架构图|"
    r"(?:全面|深入|深度|系统|整体|完整|彻底)(?:审查|审阅|梳理|阅读|分析|评估|重构|更新|修订|复盘|思考|诊断)|"
    r"深入(?:底层|源码|代码|系统|架构|剖析|排查)|"
    r"(?:契合度|架构对齐|技术债务|可行性)(?:分析|评估|研究|调研)|"
    r"(?:深入|仔细|完整)(?:阅读|研读)[^\n]{0,16}(?:文档|代码|源码|报告|规范)|"
    r"调研(?:一下)?[^\n]{0,24}(?:项目|工具|框架|方案|竞品|github|cli|趋势|trending)|"
    r"(?<![A-Za-z])(?:"
    r"repo-wide|codebase\s+overview|blind\s*audit|blind\s*review|deep\s*research|"
    r"log\s+analysis|draft\s*rfc|canvas|multiple\s+large\s+files|read\s+3\+|"
    r"(?:draft|write)\s+(?:a\s+|an\s+)?(?:\d{3,4}[-\s]*word|long[-\s]*form|comprehensive|complete|full)\s+"
    r"(?:x\s+)?(?:article|thread|post|spec|proposal|design\s+doc|rfc|guide)|"
    r"(?:review|audit)\s+(?:the\s+)?(?:entire|whole|full)\s+(?:architecture|codebase|repo|project|design)|"
    r"(?:write|draft)\s+(?:a\s+|an\s+)?(?:refactor|architecture|migration)\s+(?:proposal|plan|doc)|"
    r"(?:inspect|audit|review)\s+(?:the\s+)?(?:3d\s+)?(?:rendered?\s+)?(?:visual\s+)?(?:plates?|renders?|screenshots?|scenes?|mesh(?:es)?|outputs?)"
    r")(?![A-Za-z])"
    r")",
    re.IGNORECASE,
)
DEEP_ACTION_SIGNAL_RE = _LazyRegex(
    r"(?:通读|研读|规划|制定|拆解|梳理|审查|审计|复盘|重构|整合|统筹|"
    r"(?<![A-Za-z])(?:audit|architect|decompose|plan|planning|refactor|reconcile|benchmark)(?![A-Za-z]))",
    re.IGNORECASE,
)
ACTION_SIGNAL_RE = _LazyRegex(
    r"(?:阅读|通读|研读|分析|评估|规划|制定|拆解|整理|梳理|审查|审阅|审计|调研|研究|总结|对比|起草|撰写|设计|排查|诊断|"
    r"修订|评价|自评|反思|优化|完善|思考|核对|验收|对齐|拎出来|拆出|并行启动|实现一套|补全|生成|补充|"
    r"(?<![A-Za-z])(?:read|review|analyze|analyse|evaluate|plan|planning|audit|architect|decompose|"
    r"investigate|research|compare|comparing|summarize|summarise|synthesize|diagnose|draft|write|"
    r"inspect|verify|examine|critique|optimize|reconcile|integrate|migrate|prioritize|generate|implement\s+tests)(?![A-Za-z]))",
    re.IGNORECASE,
)
WEAK_ACTION_SIGNAL_RE = _LazyRegex(
    r"(?:更新|同步|检查|看(?:一?下|看)|"
    r"(?<![A-Za-z])(?:update|sync|check)(?![A-Za-z]))",
    re.IGNORECASE,
)
OBJECT_SIGNAL_RE = _LazyRegex(
    r"(?:日志|遥测|文档|架构|设计|代码|项目|方案|长文|推文|thread|报告|指标|源码|规范|"
    r"roadmap|排期|矩阵|路线图|计划|执行规划|"
    r"规则|策略|流程|标准|守则|机制|底层|契合度|依赖|管线|渲染|截图|画面|视觉|"
    r"变更|改动|补丁|单测|单元测试|测试用例|脚本|"
    r"(?<![A-Za-z])(?:logs?|telemetry|docs?|documents?|architecture|codebase|repos?|"
    r"projects?|proposals?|articles?|threads?|specs?|metrics|traces?|csv|schedule|matrix|roadmap|"
    r"rules?|polic(?:y|ies)|guidelines?|workflows?|pipelines?|plates?|renders?|screenshots?|visuals?|meshes?|scenes?|artifacts?|benchmarks?|"
    r"diff|pr|pull\s+request|patch|unit\s+tests?|test\s+suite|scripts?|readme|changelog)(?![A-Za-z]))",
    re.IGNORECASE,
)
WEAK_OBJECT_SIGNAL_RE = _LazyRegex(
    r"(?:现状|进展|进度|模块|系统|产品|接口|"
    r"(?<![A-Za-z])(?:status|progress|modules?|interfaces?)(?![A-Za-z]))",
    re.IGNORECASE,
)
DELIVERABLE_SIGNAL_RE = _LazyRegex(
    r"(?:"
    r"(?:给出|制定|输出|提供|形成|拆出)[^\n]{0,16}(?:规划|计划|方案|路线图|排期|清单)"
    r"|(?<![A-Za-z])(?:execution\s+plan|implementation\s+plan|action\s+plan|next\s+steps|rollout\s+plan)(?![A-Za-z])"
    r")",
    re.IGNORECASE,
)
_DOC_NOUN_PATTERN = (
    r"(?:文档|roadmap|排期|矩阵|路线图|计划|设计|架构|规范|报告|文件|"
    r"现状|进展|规则|策略|模块|产品|"
    r"docs?|documents?|files?|specs?|matrix|schedule|codebase|repo)"
)
_SINGLE_FILE_OR_PATH_RE = _LazyRegex(
    r"(?<![A-Za-z0-9_.-])[A-Za-z0-9_.-]+\.(?:md|py|ts|tsx|js|jsx|go|rs|java|cpp|c|h|hpp|json|ya?ml|toml|txt|rst|csv|log)(?![A-Za-z0-9_.-])"
    r"|(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+",
    re.IGNORECASE,
)
LOCAL_MULTI_DOC_SIGNAL_RE = _LazyRegex(
    r"(?:"
    r"(?<![A-Za-z])(?:this\s+(?:project|repo|repository|codebase)|our\s+(?:project|repo|repository|codebase)|"
    r"repo|repository|codebase)(?![A-Za-z])"
    r"|(?:当前|这个|本)(?:仓库|项目|代码库)"
    rf"|{_DOC_NOUN_PATTERN}[^\n]{{0,24}}(?:以及|和|与|(?<![A-Za-z])and(?![A-Za-z]))[^\n]{{0,24}}{_DOC_NOUN_PATTERN}"
    r")",
    re.IGNORECASE,
)
PLANNING_DOC_MUTATION_RE = _LazyRegex(
    r"(?:(?:更新|修订|优化|完善|同步|维护|调整|拆分|整理)[^\n]{0,16}"
    r"(?:roadmap|路线图|排期|矩阵|推进计划|权威文档|架构文档|规则|策略)|"
    r"(?<![A-Za-z])(?:update|revise|sync|refine|split|reorganize)\s+(?:the\s+)?"
    r"(?:[A-Za-z0-9_-]+\s+){0,2}(?:roadmap|schedule|matrix|plan|rules|policy|guidelines)(?![A-Za-z]))",
    re.IGNORECASE,
)
STATUS_PHASE_LOOKUP_RE = _LazyRegex(
    r"(?:(?:更新|修订|改|调整)了[^\n]{0,16}(?:吗|没有)|在哪个(?:版本)?阶段)",
    re.IGNORECASE,
)
ACTIVE_PLANNING_IMPERATIVE_RE = _LazyRegex(
    r"(?:全面更新|制定|规划|输出|拆分|继续优化|深入|审核|审查|审计|重构|起草|撰写|"
    r"(?<![A-Za-z])(?:audit|architect|decompose|plan|planning|draft|write|refactor)(?![A-Za-z]))",
    re.IGNORECASE,
)
REPO_PLANNING_DOC_RE = _LazyRegex(
    r"(?:roadmap|排期|矩阵|路线图|文档|架构|代码库|仓库|"
    r"(?<![A-Za-z])(?:docs?|documents?|schedule|matrix|roadmap|architecture|codebase|repo)(?![A-Za-z]))",
    re.IGNORECASE,
)
REPO_PLANNING_INTENT_RE = _LazyRegex(
    r"(?:规划|制定|拆解|执行计划|执行规划|"
    r"(?:给出|制定|输出|提供|形成|拆出)[^\n]{0,16}(?:规划|计划|路线图|排期|清单)|"
    r"(?:更新|修订|优化|完善|同步|调整|推进)[^\n]{0,16}(?:roadmap|路线图|排期|矩阵|推进计划|计划|权威文档)|"
    r"(?:接下来|后续|下一步)(?:应该)?(?:怎么走|如何推进|做什么|怎么安排)|"
    r"批准(?:并行)?启动|"
    r"(?<![A-Za-z])(?:plan|planning|execution\s+plan|implementation\s+plan|action\s+plan|next\s+steps|rollout\s+plan)(?![A-Za-z]))",
    re.IGNORECASE,
)
STRONG_PLANNING_AUDIT_RE = _LazyRegex(
    r"(?:"
    r"(?:roadmap|排期|矩阵|路线图|架构|architecture|codebase)[^\n]{0,40}(?:审查|审计|规划|制定|设计|audit|review|plan|planning|architect)"
    r"|(?:审查|审计|规划|制定|设计|audit|review|plan|planning|architect)[^\n]{0,40}(?:roadmap|排期|矩阵|路线图|架构|architecture|codebase)"
    r")",
    re.IGNORECASE,
)
WRITING_ACTION_RE = _LazyRegex(
    r"(?:写|起草|润色|翻译|改写|撰写|实现一套|补全|生成|补充|"
    r"(?<![A-Za-z])(?:draft|write|polish|translate|rewrite|generate|implement\s+tests)(?![A-Za-z]))",
    re.IGNORECASE,
)
NON_EXECUTION_HEAVY_RE = _LazyRegex(
    r"(?:审查|审计|全库|全仓|盲审|架构摸底|技术方案|设计文档|架构文档|重构方案|roadmap|排期|矩阵|路线图|"
    r"(?<![A-Za-z])(?:audit|blind\s*audit|blind\s*review|architecture|refactor|migration\s+(?:proposal|plan|doc)|rfc|design\s+doc|codebase|repo-wide)(?![A-Za-z]))",
    re.IGNORECASE,
)
EXPLICIT_BRIDGE_REQUEST_RE = _LazyRegex(
    r"(?:用\s*bridge|走\s*bridge|(?<![A-Za-z])(?:use|via|with)\s+bridge(?![A-Za-z])|(?<![A-Za-z])offload(?![A-Za-z]))",
    re.IGNORECASE,
)
_URL_STRIP_FALLBACK_RE = _LazyRegex(r"https?://\S+", re.IGNORECASE)
_LOCAL_CONTEXT_HINT_FALLBACK_RE = _LazyRegex(
    r"(?:"
    r"(?:^|[\s\"'`(])(?:/(?:Users|home|tmp|var|opt|etc)/|\./|\.\./|~/)"
    r"|\b[A-Za-z0-9_./-]+\.(?:py|js|mjs|cjs|ts|tsx|jsx|go|rs|java|c|cc|cpp|h|hpp|rb|php|sh|json|ya?ml|toml|md|sql|csv|log|html|css|vue|svelte)\b"
    r"|\u5f53\u524d(?:\u4ed3\u5e93|\u9879\u76ee|\u76ee\u5f55|\u4ee3\u7801|\u5206\u652f|\u6587\u4ef6|\u62a5\u9519|\u65e5\u5fd7)"
    r"|\u8fd9\u4e2a(?:\u4ed3\u5e93|\u9879\u76ee|\u6587\u4ef6|\u51fd\u6570|\u7c7b|\u6a21\u5757|\u63a5\u53e3|\u811a\u672c|\u62a5\u9519|\u65e5\u5fd7)"
    r"|\u6211\u4eec(?:\u7684)?(?:\u4ed3\u5e93|\u9879\u76ee|\u4ee3\u7801|\u670d\u52a1|\u540e\u7aef|\u524d\u7aef)"
    r"|(?:\u5e2e\u6211|\u76f4\u63a5)?(?:\u6539|\u4fee\u6539|\u4fee\u590d|\u91cd\u6784|\u5220\u9664|\u65b0\u589e|\u63d0\u4ea4|commit|push)\s*(?:\u4ee3\u7801|\u6587\u4ef6|\u51fd\u6570|bug)"
    r"|(?<![A-Za-z])(?:this\s+(?:repo|project|codebase|file|function|module|branch|diff|error|log)|"
    r"our\s+(?:repo|codebase|project)|in\s+this\s+directory|git\s+(?:diff|status|log|branch))(?![A-Za-z])"
    r")",
    re.IGNORECASE,
)
_MUTATION_INTENT_FALLBACK_RE = _LazyRegex(
    r"(?:"
    r"(?<![A-Za-z])(?:edit|modify|fix|patch|refactor|delete|remove|rewrite|update|write\s+(?:to|into)|"
    r"apply\s+(?:fix|patch|changes?)|commit|push|merge|rebase)\s+(?:the\s+|this\s+)?(?:file|files|code|bug|line|lines|repo|branch|function|class|module)?(?![A-Za-z])"
    r"|(?:git\s+(?:commit|push|merge|rebase|checkout|reset))"
    r"|(?:修改|编辑|修复|重构|删除|新增|写入|覆盖|提交|合并|推送|改一下"
    r"|同意合入|批准.{0,30}合入|(?:^|[，。！\s])合入|暂不合入"
    r"|打\s*(?:Release\s*)?Tag"
    r"|优化一下.{0,20}(?:table|表格|排版|可视化|样式|布局|UI|页面)"
    r"|增加(?:上|新的)|做一个.{0,12}模板"
    r"|更新\s*(?:readme|文档|结果|矩阵)"
    r"|拉取到本地|部署激活|立即(?:推进)?执行|执行\s*/compact|拉起.{0,12}Swarm)"
    r")",
    re.IGNORECASE,
)
_SESSION_REFERENTIAL_FALLBACK_RE = _LazyRegex(
    r"(?:"
    r"所有任务都?(?:执行)?完成|指标达到|之前不是让你|同一个矩阵|这几个|上面(?:那个|这些)|"
    r"刚才|刚刚|效果不错|差距还是很大|验收全绿|继续推进|剩余\s*\d*\s*项|当前进度|"
    r"下一步行动方案|打包压缩|发到飞书|"
    r"(?<![A-Za-z])(?:all\s+tasks?\s+(?:done|completed?)|as\s+(?:we\s+)?discussed|"
    r"above\s+tables?|previous\s+round|same\s+matrix)(?![A-Za-z])"
    r")",
    re.IGNORECASE,
)
_EXPLICIT_BRIDGE_ORCHESTRATION_FALLBACK_RE = _LazyRegex(
    r"(?:"
    r"(?:和|与|联合|叫上|调用)\s*(?:agy\s*)?bridge(?:\s*(?:carbo+n|neon|hydrogen|pro))?|"
    r"(?:联合|交叉)(?:评审|核对)|红蓝对抗辩论|/compact"
    r")",
    re.IGNORECASE,
)
_SHORT_STATUS_CHECK_RE = _LazyRegex(
    r"(?:"
    r"(?:所有|全部|这些)?(?:任务|作业|工作|测试|构建|合并|执行|指标|目标|阶段|验收).{0,16}"
    r"(?:完成了?|达标了?|达到了?|通过了?|结束了?|搞定了?|全绿了?)(?:吗|没有)?|"
    r"(?<![A-Za-z])(?:all\s+tasks?|metrics?|tests?)\s+(?:done|completed?|passed|met)(?![A-Za-z])"
    r")",
    re.IGNORECASE,
)
SCOPE_DEPTH_SIGNAL_RE = _LazyRegex(
    r"(?:这几个|这些|多个|批量|所有|整个|全量|完整|深入|核心要点|为什么|根因|爆火|趋势|对比|架构图|\d{3,4}\s*(?:字|词)|"
    r"深度|全面|详细|彻底|后续|底层|权威|并行|全局|端到端|"
    r"(?<![A-Za-z])(?:these|multiple|several|entire|whole|full|deep|core\s+points?|"
    r"why|root\s+cause|spikes?|trending|comparing|\d{3,4}[-\s]*words?|"
    r"e2e|in-?depth|thorough|detailed|comprehensive|end-to-end|parallel|holistic)(?![A-Za-z]))",
    re.IGNORECASE,
)
# Everyday conversation offload signals (research/Q&A, comparison, drafting, summarizing, explaining, brainstorming)
_SHORT_EVERYDAY_VERBS_RE = _LazyRegex(
    r"(?:对比|比较(?!好|多|少|大|小|高|低|快|慢|长|短|稳|难|合|常|明|麻|贵|简|复)|评估|解释|总结|梳理|整理|复盘|调研|润色)(?:一下|下)?",
    re.IGNORECASE,
)
EVERYDAY_OFFLOAD_RE = _LazyRegex(
    r"(?:"
    r"(?:对比|比较(?!好|多|少|大|小|高|低|快|慢|长|短|稳|难|合|常|明|麻|贵|简|复)|评估|解释|总结|梳理|整理|复盘|调研|润色)(?:一下|下)?|"
    r"优缺点|技术选型|怎么选|选哪个|可行吗|靠谱吗|值不值得|"
    r"讲讲原理|原理是什么|有什么区别|区别是什么|为什么会|"
    r"(?<![检排核巡复审追])查一下|搜一下|归纳一下|"
    r"头脑风暴|脑暴|给个思路|出个方案|列个方案|设计一下|规划一下|"
    r"帮我(?:写|起草|润色|改写|扩写|缩写|翻译|总结|分析|看看这个(?:方案|思路|架构|设计|文档|报错|日志|问题))|"
    r"写(?:一段|一份|个|篇)[^\n]{0,16}(?:邮件|周报|日报|文案|帖子|简介|大纲|方案|总结|报告|提示词|prompt|介绍|回复)|"
    r"翻译成|改写成|"
    r"(?:我)?是不是[^\n]{0,16}(?:选错|用错|搞错|理解错|漏了|少了)|"
    r"应该选(?:哪个|什么|[A-Za-z0-9_ \t-]{2,24})|"
    r"换(?:成|用)[^\n]{0,16}(?:更好|行不行|合适吗)|"
    r"有没有(?:更多|其他|别的|什么)?(?:想法|建议|思路|方案|办法|优化空间)|"
    r"(?:你觉得|你怎么看|有什么建议|给点建议|怎么看这个|评价一下|自己评价)|"
    r"还有什么(?:没|没有|遗漏|漏掉|需要|可以){1,2}(?:做|完成|补|加|改)|"
    r"(?:做到|进行到|推进到)(?:哪里|哪一步|什么程度)了|"
    r"(?:那边|接下来|下一步)?(?:我)?该怎么(?:操作|做|走|推进|处理)|"
    r"(?:为什么|为啥|怎么会)[^\n]{2,80}(?:报错|失败|卡住|变慢|不行|没生效|不触发|丢了|不一致)|"
    r"(?:为什么能|如何才能)(?:实现|做到)|列(?:出|清楚)?[^\n]{0,8}清单|"
    r"(?:有没有|还有什么)(?:办法|方案|思路)|根因是什么|怎么定位|"
    r"(?:另外|前提是|如果改成)[^\n]{6,48}(?:继续优化|细化|怎么|能不能|行不行)|"
    r"(?<![A-Za-z])(?:"
    r"compare\s+\S+|pros\s+and\s+cons|trade[-\s]?offs?|what(?:'s|\s+is)\s+the\s+difference|"
    r"explain\s+(?:how|why|the\s+difference)|how\s+does\s+\S+[^\n]{0,40}\s+work|"
    r"brainstorm|summarize|summarise|evaluate\s+(?:whether|if|this|these)|recommend\s+(?:a|an|the|which)|"
    r"(?:draft|write|polish|rewrite|translate)\s+(?:a|an|this|the|my)\s+(?:[A-Za-z0-9_-]+\s+){0,2}(?:email|summary|outline|post|reply|proposal|report|doc|copy|prompt)|"
    r"did\s+i\s+(?:pick|choose)\s+the\s+wrong|should\s+i\s+(?:use|switch\s+to|choose)|"
    r"any\s+(?:other\s+)?(?:ideas?|suggestions?|thoughts?)|what\s+do\s+you\s+think|your\s+thoughts\s+on|"
    r"what(?:'s|\s+is)\s+(?:left|missing|remaining)|where\s+are\s+we\s+at|what\s+should\s+i\s+do\s+next"
    r")(?![A-Za-z])"
    r")",
    re.IGNORECASE,
)
PASTED_LOG_STACK_RE = _LazyRegex(
    r"(?:"
    r"Traceback\s*\(most\s+recent\s+call\s+last\):"
    r"|(?:^|\n)\s*File\s+\"[^\"]+\",\s+line\s+\d+"
    r"|(?:^|\n)\s*at\s+(?:[A-Za-z0-9_.$<>]+\s+)?\(?[^\n:()]+:\d+:\d+\)?"
    r"|(?:^|\n)[^\n]{1,120}\.(?:cpp|cc|c|hpp|h|ts|tsx|js|jsx|py|rs|go):\d+(?::\d+)?:\s*(?:fatal\s+)?(?:error|warning|note):"
    r"|Undefined\s+symbols(?:\s+for\s+architecture)?:"
    r"|AddressSanitizer|ThreadSanitizer|LeakSanitizer|Segmentation\s+fault"
    r"|(?:^|\n)\s*FAILED\s+[^\s]+::test_[^\n]+"
    r"|(?:^|\n)\s*(?:RuntimeError|TypeError|ValueError|AttributeError|KeyError|AssertionError|ImportError|ModuleNotFoundError|SyntaxError|OSError|CalledProcessError):"
    r")",
    re.MULTILINE,
)
TECHNICAL_DOMAIN_RE = _LazyRegex(
    r"(?:触发|分类器|路由|并发|锁|缓存|内存|性能|延迟|调度|协议|接口|模块|系统|模型|"
    r"数据库|索引|队列|容器|部署|构建|编译|测试|单测|回归|沙箱|权限|安全|兼容|"
    r"重构|迁移|同步|异步|状态机|守护进程|插件|钩子|权重|训练|推理|网格|材质|着色器|"
    r"碰撞|物理|运动学|仿真|帧率|粒子|"
    r"(?<![A-Za-z])(?:trigger|classifier|routing|concurrency|lock|cache|memory|latency|"
    r"throughput|scheduler|protocol|interface|module|system|model|database|index|queue|"
    r"container|deploy|build|compile|test|regression|sandbox|permission|security|"
    r"compatibility|refactor|migration|sync|async|state\s+machine|daemon|plugin|hook|"
    r"shader|mesh|physics|kinematics|simulation|api|cli|sdk|mcp|gpu|cpu|fps|abi|ci|cd)(?![A-Za-z]))",
    re.IGNORECASE,
)
OPEN_ENGINEERING_CONSULT_RE = _LazyRegex(
    r"(?:建议|思路|方案|做法|取舍|怎么走|如何推进|如何处理|比较|评价|评估|契合|整合|"
    r"(?<![A-Za-z])(?:architect|trade[-\s]?off|approach|strategy|recommend|"
    r"how\s+should\s+(?:we|i)|what\s+do\s+you\s+think)(?![A-Za-z]))",
    re.IGNORECASE,
)
_STRUCTURAL_REF_RE = _LazyRegex(
    r"`[^`\n]{2,64}`"
    r"|(?:[A-Za-z0-9_.-]{1,40}/)+[A-Za-z0-9_.-]{1,64}"
    r"|(?<![A-Za-z0-9_.-])[A-Za-z0-9_.-]{1,48}\.(?:py|ts|tsx|js|jsx|go|rs|java|cpp|c|h|hpp|json|ya?ml|toml|md|txt|rst|csv|log|sh|html|css)(?![A-Za-z0-9_.-])",
    re.IGNORECASE,
)
EVERYDAY_ITERATIVE_REFINEMENT_RE = _LazyRegex(
    r"(?:另外|前提是|如果改成)[^\n]{6,48}(?:继续优化|细化|怎么|能不能|行不行)",
    re.IGNORECASE,
)
TRIVIAL_LOCAL_RE = _LazyRegex(
    r"^\s*(?:"
    r"(?:你好|您好|hi|hello|hey|ok|okay|好的|好|行|嗯|收到|谢谢|感谢|继续|继续吧|重试|再试一次|"
    r"好了|重启了|跑通了|确认|明白|了解|知道了|赞|厉害|棒|"
    r"continue|go|yes|no|done|lgtm|proceed|ship\s+it|对|对的|可以|没问题|跳过|算了)[!！。.~～?？\s]*|"
    r"(?:git\s+(?:status|diff|log|add|commit|push|pull|branch|checkout)|"
    r"(?:运行|跑一下|执行)\s*(?:测试|单测|pytest|unittest|npm\s+test|git\s+\w+)|"
    r"提交(?:并|一下)?\s*(?:push|代码)?|push\s*一下|看下?\s*git\s*状态)[^\n]{0,40}|"
    r"(?:ls|cat|head|tail|pwd|cd|mkdir|rm|mv|cp|chmod|pkill|kill|ps|htop|nvidia-smi|docker\s+ps|rg|grep)"
    r"(?:\s+(?!(?:and|then|please|audit|review|explain|analyze|analyse|compare|summarize|summarise|refactor|check|inspect)\b)[^\s\u4e00-\u9fff]{1,48}){0,6}\s*"
    r")$",
    re.IGNORECASE,
)
HEAVY_INTENT_RE = STRONG_HEAVY_RE
NEGATION_PREFIX_RE = NEGATION_CLAUSE_RE
USER_REQUEST_RE = _LazyRegex(
    r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>",
    re.DOTALL | re.IGNORECASE,
)
CONTEXT_SUMMARY_RE = _LazyRegex(
    r"<CONTEXT_SUMMARY>.*?</CONTEXT_SUMMARY>",
    re.DOTALL | re.IGNORECASE,
)

_EMAIL_RE = _LazyRegex(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_HOST_PATH_PREFIXES = r"(?:/home|/public|/tmp|/Users|/root|/var|/opt|/mnt|/run/user)"
_HOST_PATH_RE = _LazyRegex(
    rf"(?:{_HOST_PATH_PREFIXES}|~)(?:/[^\s\"'`<>|;,)\]]*)+/?|{_HOST_PATH_PREFIXES}/?"
)
_DEVTOOLS_WS_RE = _LazyRegex(r"^/devtools/browser/[A-Za-z0-9._-]+$")
VISUAL_ARTIFACT_INTENT_RE = _LazyRegex(
    r"(?:\b(?:draw|create|generate|design|render|sketch|illustrate|make)\s+(?:a|an|the)?\s*(?:[a-z0-9_-]+\s+){0,3}(?:svg|mermaid|diagram|flowchart|architecture\s+(?:diagram|drawing|chart|visual)|illustration|infographic|wireframe|sequence\s+diagram|block\s+diagram)\b|\b(?:svg|architecture\s+drawing|system\s+diagram|sequence\s+diagram|flowchart|illustration)\b|(?:\u753b|\u7ed8\u5236|\u751f\u6210|\u8bbe\u8ba1)[^\n]{0,14}(?:\u56fe|\u67b6\u6784|\u6d41\u7a0b|\u793a\u610f|\u63d2\u753b|\u77e2\u91cf)|(?:\u67b6\u6784\u56fe|\u6d41\u7a0b\u56fe|\u793a\u610f\u56fe|\u65f6\u5e8f\u56fe|\u72b6\u6001\u56fe|\u77e2\u91cf\u56fe|\u63d2\u753b))",
    re.IGNORECASE,
)


_GUARD_ROOT_EARLY = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if _GUARD_ROOT_EARLY not in sys.path:
    sys.path.insert(0, _GUARD_ROOT_EARLY)
from _bridge_util import (  # noqa: E402
    _devtools_active_port_candidates,
    _ensure_secure_dir,
    _local_today_str,
    _resolve_funnel_max_archives as _funnel_max_archives,
    _resolve_funnel_max_bytes as _funnel_max_bytes,
    _rotate_funnel_if_needed,
    _utc_now_iso,
    flock_exclusive as _flock_ex,
    flock_unlock as _flock_un,
)


def _sanitize_text(text: str) -> str:
    if not text:
        return ""
    cleaned = _EMAIL_RE.sub("[REDACTED_EMAIL]", str(text))
    cleaned = _HOST_PATH_RE.sub("[REDACTED_PATH]", cleaned)
    return cleaned


def _home_dir() -> str:
    return os.path.expanduser("~")


def _cache_root() -> str:
    override = str(os.environ.get("AGY_GUARD_CACHE_DIR") or "").strip()
    if override:
        return os.path.expanduser(override)
    return os.path.join(_home_dir(), ".cache", "agy-guard")


def _sessions_dir() -> str:
    return os.path.join(_cache_root(), "sessions")


def _session_map_dir() -> str:
    return os.path.join(_cache_root(), "session_map")


def _error_log_path() -> str:
    return os.path.join(_cache_root(), "guard_errors.log")


def _extract_payload_cwd(payload: Optional[Dict[str, Any]]) -> str:
    cwd = ""
    if isinstance(payload, dict):
        cwd = str(payload.get("cwd") or "").strip()
        if not cwd:
            ws = payload.get("workspacePaths")
            if isinstance(ws, list) and ws:
                cwd = str(ws[0] or "").strip()
    if not cwd:
        try:
            cwd = os.getcwd()
        except OSError:
            cwd = "/"
    try:
        return os.path.realpath(os.path.expanduser(cwd))
    except OSError:
        return cwd


def _workspace_hash(payload: Optional[Dict[str, Any]] = None) -> str:
    real_cwd = _extract_payload_cwd(payload)
    return hashlib.sha256(
        real_cwd.encode("utf-8", errors="ignore")
    ).hexdigest()[:12]


def _env_cache_path(cwd: str = "") -> str:
    base = cwd.strip() if isinstance(cwd, str) else ""
    if not base:
        try:
            base = os.getcwd()
        except OSError:
            base = "/"
    try:
        real_cwd = os.path.realpath(os.path.expanduser(base))
    except OSError:
        real_cwd = base
    ws_hash = hashlib.sha256(
        real_cwd.encode("utf-8", errors="ignore")
    ).hexdigest()[:12]
    return os.path.join(_cache_root(), f"env_{ws_hash}.json")


def _resolve_bridge_root() -> str:
    canonical = os.environ.get("AGY_GEMINI_BRIDGE_ROOT", "").strip()
    alias = os.environ.get("AGY_BRIDGE_ROOT", "").strip()
    raw = (
        canonical
        or alias
        or os.path.join(
            _home_dir(), ".local", "share", "agy-gemini-bridge", "bridge_work"
        )
    )
    return os.path.abspath(os.path.expanduser(raw))


def _resolve_telemetry_dir() -> str:
    env_dir = os.environ.get("AGY_BRIDGE_TELEMETRY_DIR", "").strip()
    if env_dir:
        return os.path.abspath(os.path.expanduser(env_dir))
    return os.path.join(os.path.dirname(_resolve_bridge_root()), "telemetry")


def _telemetry_file_path() -> str:
    return os.path.join(_resolve_telemetry_dir(), "guard_funnel.jsonl")


def _log_guard_error(platform: str, event: str, exc: BaseException) -> None:
    try:
        cache_dir = _cache_root()
        os.makedirs(cache_dir, mode=0o700, exist_ok=True)
        line = (
            f"{_utc_now_iso()} [{platform}:{event}] "
            f"{type(exc).__name__}: {_sanitize_text(str(exc))[:300]}\n"
        )
        with open(_error_log_path(), "a", encoding="utf-8") as fh:
            fh.write(line)
    except Exception:
        pass


def _allow_response(platform: str, event: Optional[str]) -> Dict[str, Any]:
    if event == "PreToolUse":
        if platform == "claude":
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "allow",
                }
            }
        return {"decision": "allow"}
    return {}


def _deny_response(platform: str, reason: str) -> Dict[str, Any]:
    if platform == "claude":
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        }
    return {"decision": "deny", "reason": reason}


def _prompt_nudge_response(platform: str, message: str) -> Dict[str, Any]:
    if platform == "claude":
        return {
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": message,
            }
        }
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": message,
                }
            }
        ]
    }


_BROWSER_POLICY_ALIASES = {
    "existing-only": "existing-only",
    "reuse-existing": "existing-only",
    "no-launch": "existing-only",
    "existing-first": "existing-first",
    "auto": "existing-first",
    "warm-pool": "warm-pool",
    "warmpool": "warm-pool",
}


def _normalize_browser_policy(raw: Any, default: str = "existing-first") -> str:
    cleaned = str(raw or "").strip().lower().replace("_", "-")
    return _BROWSER_POLICY_ALIASES.get(cleaned, default)


def _normalize_trigger_sensitivity(
    raw: Any, default: str = DEFAULT_TRIGGER_SENSITIVITY
) -> str:
    cleaned = str(raw or "").strip().lower().replace("_", "-")
    if cleaned in VALID_TRIGGER_SENSITIVITIES:
        return cleaned
    return default


def _should_spawn_warm_daemon(opts: Dict[str, Any]) -> bool:
    if os.environ.get("AGY_BRIDGE_AUTO_WARM", "").strip().lower() in ("0", "false", "off", "no"):
        return False
    if os.environ.get("AGY_BRIDGE_NO_LAUNCH", "").strip().lower() in ("1", "true", "on", "yes"):
        return False
    if opts.get("browser_policy", "existing-first") == "existing-only":
        return False
    return bool(opts.get("auto_warm_daemon", False))


def _load_guard_config_options() -> Dict[str, Any]:
    """Load optional thresholds, autopilot flags, warn_once_deny, and extra whitelist segments from guard.json."""
    opts: Dict[str, Any] = {
        "cum_lines_soft": CUM_LINES_SOFT_LIMIT,
        "cum_lines_hard": CUM_LINES_HARD_LIMIT,
        "cum_bytes_soft": CUM_BYTES_SOFT_LIMIT,
        "cum_bytes_hard": CUM_BYTES_HARD_LIMIT,
        "per_file_slice_promote_lines": 400,
        "warn_once_deny": False,
        "everyday_auto": True,
        "autopilot": True,
        "background_dispatch": True,
        "browser_policy": "existing-first",
        "trigger_sensitivity": DEFAULT_TRIGGER_SENSITIVITY,
        "auto_warm_daemon": False,
        "default_everyday_model": "4 Hydrogen",
        "default_everyday_thinking": "High",
        "default_engineering_model": None,
        "default_engineering_thinking": None,
        "existing_attached_bg_dispatch": False,
        "bg_dispatch_max_chars": 4000,
        "local_llm_auto": True,
        "local_llm_url": "http://127.0.0.1:11435/v1/chat/completions",
        "local_llm_model": "Qwen3.5-4B-RLVR-v3.2.2-Soup-Q4_K_M",
        "local_llm_max_chars": 6000,
        "local_llm_short_qa_max_chars": 2500,
        "local_llm_health_ttl_s": 30,
        "gemini_account_indices": [],
        "gemini_account_urls": [],
        "per_account_max_tabs": 3,
        "per_account_max_heavy_tabs": 2,
        "account_rate_limit_cooldown_s": 900,
        "model_cascade_enabled": True,
        "allow_local_heavy_fallback": False,
        "api_pool_enabled": False,
        "api_pool_base_url": "",
        "api_pool_key_env": "AGY_GEMINI_API_KEY",
        "api_pool_key_env_fallbacks": ["AGY_GEMINI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"],
        "api_pool_model": "gemini-2.5-pro",
        "response_cache_ttl_s": 900,
        "inline_payload_max_bytes": 49152,
        "hybrid_small_file_inline_bytes": 16384,
        "upload_stall_fast_fail_s": 12,
        "reingest_max_chars": 6000,
        "reingest_mode": "structured_digest",
        "compact_output_default": True,
        "predispatch_tiers": ["everyday", "research", "heavy_explicit"],
        "extra_whitelist_segments": (),
    }
    explicit_auto_warm: Optional[bool] = None
    cfg_path = os.path.join(
        _home_dir(), ".config", "agy-gemini-bridge", "guard.json"
    )
    try:
        if os.path.isfile(cfg_path):
            with open(cfg_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                th = data.get("thresholds")
                if isinstance(th, dict):
                    for key in (
                        "cum_lines_soft",
                        "cum_lines_hard",
                        "cum_bytes_soft",
                        "cum_bytes_hard",
                        "per_file_slice_promote_lines",
                    ):
                        val = _to_int(th.get(key))
                        if val is not None and val > 0:
                            opts[key] = val
                opts["warn_once_deny"] = bool(data.get("warn_once_deny", False))
                if "everyday_auto" in data:
                    opts["everyday_auto"] = bool(data.get("everyday_auto"))
                if "autopilot" in data:
                    opts["autopilot"] = bool(data.get("autopilot"))
                if "background_dispatch" in data:
                    opts["background_dispatch"] = bool(data.get("background_dispatch"))
                if "browser_policy" in data and data.get("browser_policy") is not None:
                    opts["browser_policy"] = _normalize_browser_policy(data.get("browser_policy"))
                if "trigger_sensitivity" in data and data.get("trigger_sensitivity") is not None:
                    opts["trigger_sensitivity"] = _normalize_trigger_sensitivity(
                        data.get("trigger_sensitivity")
                    )
                if "auto_warm_daemon" in data and data.get("auto_warm_daemon") is not None:
                    explicit_auto_warm = bool(data.get("auto_warm_daemon"))
                    opts["auto_warm_daemon"] = explicit_auto_warm
                else:
                    opts["auto_warm_daemon"] = opts["browser_policy"] == "warm-pool"
                if isinstance(data.get("default_everyday_model"), str) and data["default_everyday_model"].strip():
                    opts["default_everyday_model"] = data["default_everyday_model"].strip()
                if isinstance(data.get("default_everyday_thinking"), str) and data["default_everyday_thinking"].strip():
                    opts["default_everyday_thinking"] = data["default_everyday_thinking"].strip()
                if isinstance(data.get("default_engineering_model"), str) and data["default_engineering_model"].strip():
                    opts["default_engineering_model"] = data["default_engineering_model"].strip()
                if isinstance(data.get("default_engineering_thinking"), str) and data["default_engineering_thinking"].strip():
                    opts["default_engineering_thinking"] = data["default_engineering_thinking"].strip()
                if "existing_attached_bg_dispatch" in data:
                    opts["existing_attached_bg_dispatch"] = bool(data.get("existing_attached_bg_dispatch"))
                bg_max = _to_int(data.get("bg_dispatch_max_chars"))
                if bg_max is not None and bg_max >= 256:
                    opts["bg_dispatch_max_chars"] = bg_max
                if "local_llm_auto" in data:
                    opts["local_llm_auto"] = bool(data.get("local_llm_auto"))
                if isinstance(data.get("local_llm_url"), str) and data["local_llm_url"].strip():
                    opts["local_llm_url"] = data["local_llm_url"].strip()
                if isinstance(data.get("local_llm_model"), str) and data["local_llm_model"].strip():
                    opts["local_llm_model"] = data["local_llm_model"].strip()
                for int_key, min_v in (
                    ("local_llm_max_chars", 256),
                    ("local_llm_short_qa_max_chars", 128),
                    ("local_llm_health_ttl_s", 1),
                    ("per_account_max_tabs", 1),
                    ("per_account_max_heavy_tabs", 1),
                    ("account_rate_limit_cooldown_s", 10),
                    ("inline_payload_max_bytes", 1024),
                    ("hybrid_small_file_inline_bytes", 1024),
                    ("upload_stall_fast_fail_s", 2),
                    ("reingest_max_chars", 500),
                ):
                    parsed_int = _to_int(data.get(int_key))
                    if parsed_int is not None and parsed_int >= min_v:
                        opts[int_key] = parsed_int
                if isinstance(data.get("gemini_account_indices"), list):
                    opts["gemini_account_indices"] = [
                        int(x) for x in data["gemini_account_indices"] if _to_int(x) is not None and int(x) >= 0
                    ]
                if isinstance(data.get("gemini_account_urls"), list):
                    opts["gemini_account_urls"] = [
                        str(x).strip() for x in data["gemini_account_urls"] if isinstance(x, str) and x.strip()
                    ]
                for bool_key in ("model_cascade_enabled", "allow_local_heavy_fallback", "api_pool_enabled", "compact_output_default"):
                    if bool_key in data:
                        opts[bool_key] = bool(data.get(bool_key))
                for str_key in ("api_pool_base_url", "api_pool_key_env", "api_pool_model", "reingest_mode"):
                    if isinstance(data.get(str_key), str) and data[str_key].strip():
                        opts[str_key] = data[str_key].strip()
                if isinstance(data.get("api_pool_key_env_fallbacks"), list):
                    fb_envs = []
                    for item in data["api_pool_key_env_fallbacks"]:
                        if isinstance(item, str) and item.strip() and item.strip() not in fb_envs:
                            fb_envs.append(item.strip())
                    if fb_envs:
                        opts["api_pool_key_env_fallbacks"] = fb_envs
                parsed_cache_ttl = _to_int(data.get("response_cache_ttl_s"))
                if parsed_cache_ttl is not None and parsed_cache_ttl >= 0:
                    opts["response_cache_ttl_s"] = min(86400, parsed_cache_ttl)
                if isinstance(data.get("predispatch_tiers"), list):
                    tiers = [
                        str(x).strip().lower()
                        for x in data["predispatch_tiers"]
                        if isinstance(x, str) and str(x).strip().lower() in ("everyday", "research", "heavy_explicit")
                    ]
                    if tiers:
                        opts["predispatch_tiers"] = tiers
                extra_wl = data.get("extra_whitelist_segments")
                if isinstance(extra_wl, list):
                    opts["extra_whitelist_segments"] = tuple(
                        str(x).strip().replace("\\", "/")
                        for x in extra_wl
                        if isinstance(x, str) and x.strip()
                    )
    except Exception:
        pass
    env_bp = os.environ.get("AGY_BRIDGE_BROWSER_POLICY", "").strip().lower().replace("_", "-")
    if env_bp in _BROWSER_POLICY_ALIASES:
        opts["browser_policy"] = _BROWSER_POLICY_ALIASES[env_bp]
        if explicit_auto_warm is None:
            opts["auto_warm_daemon"] = opts["browser_policy"] == "warm-pool"
    if os.environ.get("AGY_BRIDGE_NO_LAUNCH", "").strip().lower() in ("1", "true", "on", "yes"):
        opts["browser_policy"] = "existing-only"
    env_sens = os.environ.get("AGY_BRIDGE_TRIGGER_SENSITIVITY", "").strip().lower()
    if env_sens in VALID_TRIGGER_SENSITIVITIES:
        opts["trigger_sensitivity"] = env_sens
    env_everyday = os.environ.get("AGY_BRIDGE_EVERYDAY_AUTO", "").strip().lower()
    if env_everyday in ("0", "false", "off", "no"):
        opts["everyday_auto"] = False
    elif env_everyday in ("1", "true", "on", "yes"):
        opts["everyday_auto"] = True
    env_ap = os.environ.get("AGY_BRIDGE_AUTOPILOT", "").strip().lower()
    if env_ap in ("0", "false", "off", "no"):
        opts["autopilot"] = False
    elif env_ap in ("1", "true", "on", "yes"):
        opts["autopilot"] = True
    env_bg = os.environ.get("AGY_BRIDGE_BG_DISPATCH", "").strip().lower()
    if env_bg in ("0", "false", "off", "no"):
        opts["background_dispatch"] = False
    elif env_bg in ("1", "true", "on", "yes"):
        opts["background_dispatch"] = True
    env_warm = os.environ.get("AGY_BRIDGE_AUTO_WARM", "").strip().lower()
    if env_warm in ("0", "false", "off", "no"):
        opts["auto_warm_daemon"] = False
    elif env_warm in ("1", "true", "on", "yes"):
        opts["auto_warm_daemon"] = True
    if opts["browser_policy"] == "existing-only":
        opts["auto_warm_daemon"] = False
    env_ex_bg = os.environ.get("AGY_BRIDGE_EXISTING_ATTACHED_BG_DISPATCH", "").strip().lower()
    if env_ex_bg in ("0", "false", "off", "no"):
        opts["existing_attached_bg_dispatch"] = False
    elif env_ex_bg in ("1", "true", "on", "yes"):
        opts["existing_attached_bg_dispatch"] = True
    env_local_auto = os.environ.get("AGY_BRIDGE_LOCAL_LLM_AUTO", "").strip().lower()
    if env_local_auto in ("0", "false", "off", "no"):
        opts["local_llm_auto"] = False
    elif env_local_auto in ("1", "true", "on", "yes"):
        opts["local_llm_auto"] = True
    env_llm_url = os.environ.get("AGY_BRIDGE_LLM_URL", "").strip()
    if env_llm_url:
        opts["local_llm_url"] = env_llm_url
    env_llm_model = os.environ.get("AGY_BRIDGE_LLM_MODEL", "").strip()
    if env_llm_model:
        opts["local_llm_model"] = env_llm_model
    return opts


def _load_autopilot_module() -> Any:
    """Lazily import repo-root autopilot.py only when autopilot mode is active."""
    try:
        repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))))
        if repo_root and repo_root not in sys.path:
            sys.path.insert(0, repo_root)
        import autopilot  # type: ignore

        return autopilot
    except Exception:
        return None


def _resolve_mode() -> str:
    env_mode = os.environ.get("AGY_BRIDGE_GUARD_MODE", "").strip().lower()
    if env_mode in VALID_MODES:
        return env_mode
    cfg_path = os.path.join(
        _home_dir(), ".config", "agy-gemini-bridge", "guard.json"
    )
    try:
        if os.path.isfile(cfg_path):
            with open(cfg_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                cfg_mode = str(data.get("mode", "")).strip().lower()
                if cfg_mode in VALID_MODES:
                    return cfg_mode
    except Exception:
        pass
    return "shadow"


def _is_exempt() -> bool:
    for name in EXEMPT_ENV_VARS:
        if os.environ.get(name) == "1":
            return True
    return False




def _opportunistic_cleanup(now: float) -> None:
    cache_dir = _cache_root()
    if os.path.isdir(cache_dir):
        try:
            with os.scandir(cache_dir) as it:
                for entry in it:
                    name = entry.name
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if name.startswith(".tmp_env_") and now - st.st_mtime > 60:
                        try:
                            os.unlink(entry.path)
                        except OSError:
                            pass
                        continue
                    if (
                        name.startswith("env_")
                        and name.endswith(".json")
                        and now - st.st_mtime > ENV_CACHE_TTL_SECONDS
                    ):
                        try:
                            os.unlink(entry.path)
                        except OSError:
                            pass
        except OSError:
            pass

    sess_dir = _sessions_dir()
    if not os.path.isdir(sess_dir):
        return

    live_json: List[Tuple[float, str]] = []
    try:
        with os.scandir(sess_dir) as it:
            for entry in it:
                name = entry.name
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if name.startswith(".tmp_") and now - st.st_mtime > 60:
                    try:
                        os.unlink(entry.path)
                    except OSError:
                        pass
                    continue
                if now - st.st_mtime > SESSION_TTL_SECONDS:
                    if name.endswith(".json") or name.endswith(".lock"):
                        try:
                            os.unlink(entry.path)
                        except OSError:
                            pass
                    continue
                if name.endswith(".json") and not name.startswith("."):
                    live_json.append((st.st_mtime, entry.path))
    except OSError:
        return

    if len(live_json) > MAX_SESSION_FILES:
        live_json.sort(key=lambda item: item[0])
        excess = len(live_json) - MAX_SESSION_FILES
        for _, path in live_json[:excess]:
            try:
                os.unlink(path)
            except OSError:
                pass
            lock_path = os.path.join(
                os.path.dirname(path), f".{os.path.basename(path)}.lock"
            )
            try:
                os.unlink(lock_path)
            except OSError:
                pass

    smap_dir = _session_map_dir()
    if os.path.isdir(smap_dir):
        try:
            with os.scandir(smap_dir) as it:
                for entry in it:
                    name = entry.name
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if name.startswith(".tmp_") and now - st.st_mtime > 60:
                        try:
                            os.unlink(entry.path)
                        except OSError:
                            pass
                    elif (
                        name.endswith(".json")
                        and not name.startswith(".")
                        and now - st.st_mtime > SESSION_MAP_TTL_SECONDS
                    ):
                        try:
                            os.unlink(entry.path)
                        except OSError:
                            pass
        except OSError:
            pass


_GUARD_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if _GUARD_REPO_ROOT not in sys.path:
    sys.path.insert(0, _GUARD_REPO_ROOT)
from _bridge_util import (  # noqa: E402
    _parse_proc_cmdline_conversation,
    _parse_proc_stat_entry,
    _probe_tcp_loopback,
    make_ancestor_resolver as _make_ancestor_resolver,
)

_resolve_agy_ancestor_identity = _make_ancestor_resolver(lambda: _PROC_ROOT)


def _write_session_map(
    *,
    session_hash: str,
    workspace_hash: str,
    latest_decision_id: Optional[str] = None,
    preserve_existing_decision_id: bool = False,
) -> None:
    """Atomically write session_map/<agy_pid>_<starttime>.json for multi-session attribution."""
    if not session_hash:
        return
    tmp_path = ""
    try:
        agy_pid, starttime, _conv_id = _resolve_agy_ancestor_identity()
        smap_dir = _session_map_dir()
        _ensure_secure_dir(smap_dir)
        safe_start = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(starttime or "noproc")) or "noproc"
        target_path = os.path.join(smap_dir, f"{int(agy_pid)}_{safe_start}.json")

        eff_decision_id = str(latest_decision_id).strip() if latest_decision_id else None
        if eff_decision_id is None and preserve_existing_decision_id and os.path.isfile(target_path):
            try:
                with open(target_path, "r", encoding="utf-8") as fh:
                    prev = json.load(fh)
                if isinstance(prev, dict) and prev.get("session_hash") == session_hash:
                    prev_dec = str(prev.get("latest_decision_id") or "").strip()
                    if prev_dec:
                        eff_decision_id = prev_dec
            except Exception:
                pass

        map_payload = {
            "agy_pid": int(agy_pid),
            "starttime": str(starttime),
            "session_hash": str(session_hash),
            "workspace_hash": str(workspace_hash),
            "latest_decision_id": eff_decision_id,
            "updated_ts": time.time(),
        }
        encoded = (
            json.dumps(map_payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", dir=smap_dir)
        try:
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            view = memoryview(encoded)
            written = 0
            while written < len(encoded):
                written += os.write(fd, view[written:])
        finally:
            os.close(fd)
        os.replace(tmp_path, target_path)
        tmp_path = ""

        now = time.time()
        try:
            with os.scandir(smap_dir) as it:
                for entry in it:
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if entry.name.startswith(".tmp_") and now - st.st_mtime > 60:
                        try:
                            os.unlink(entry.path)
                        except OSError:
                            pass
                    elif (
                        entry.name.endswith(".json")
                        and not entry.name.startswith(".")
                        and now - st.st_mtime > SESSION_MAP_TTL_SECONDS
                    ):
                        try:
                            os.unlink(entry.path)
                        except OSError:
                            pass
        except OSError:
            pass
    except Exception:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _session_key_filename(platform: str, payload: Dict[str, Any]) -> str:
    conv_id = str(
        os.environ.get("AGY_GUARD_ROOT_SESSION")
        or payload.get("conversationId")
        or payload.get("session_id")
        or "default"
    ).strip()
    if not conv_id:
        conv_id = "default"

    real_cwd = _extract_payload_cwd(payload)
    root_hash = hashlib.sha256(
        real_cwd.encode("utf-8", errors="ignore")
    ).hexdigest()[:12]
    raw_key = f"{platform}:{conv_id}:{root_hash}"
    key_digest = hashlib.sha256(
        raw_key.encode("utf-8", errors="ignore")
    ).hexdigest()[:12]
    safe_conv = re.sub(r"[^A-Za-z0-9_-]+", "_", conv_id).strip("_")[:32] or "default"
    return f"{platform}_{safe_conv}_{root_hash}_{key_digest}.json"


def _post_tool_nudge_response(platform: str, message: str) -> Dict[str, Any]:
    if platform == "claude":
        return {
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "additionalContext": message,
            }
        }
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": message,
                }
            }
        ]
    }


def _default_state(platform: str) -> Dict[str, Any]:
    return {
        "version": 3,
        "platform": platform,
        "updated_at": time.time(),
        "large_files": [],
        "large_file_ids": [],
        "cum_read_lines": 0,
        "cum_read_bytes": 0,
        "file_read_lines": {},
        "budget_soft_nudged": False,
        "pending_post_nudge": None,
        "carryover_nudge_msg": None,
        "soft_warned_episode": 0,
        "nudged_tasks": [],
        "override_local_only": False,
        "repo_planning_active": False,
        "bridge_status": "idle",
        "bridge_started_at": None,
        "bridge_in_flight_bg": False,
        "episode_id": 1,
        "last_collected_at": None,
        "last_decision_id": None,
        "pending_collect_audit": False,
        "seen_tool_ids": [],
        "seen_eval_prompt_hashes": [],
        "prompt_turns": 0,
        "last_drift_hint_turn": 0,
    }


def _normalize_state(raw: Any, platform: str) -> Dict[str, Any]:
    state = _default_state(platform)
    if not isinstance(raw, dict):
        return state
    if isinstance(raw.get("large_files"), list):
        state["large_files"] = list(
            dict.fromkeys(str(x) for x in raw["large_files"] if isinstance(x, str))
        )
    if isinstance(raw.get("large_file_ids"), list):
        state["large_file_ids"] = list(
            dict.fromkeys(str(x) for x in raw["large_file_ids"] if isinstance(x, str))
        )

    crl = _to_int(raw.get("cum_read_lines"))
    state["cum_read_lines"] = crl if (crl is not None and crl >= 0) else 0
    crb = _to_int(raw.get("cum_read_bytes"))
    state["cum_read_bytes"] = crb if (crb is not None and crb >= 0) else 0

    raw_frl = raw.get("file_read_lines")
    if isinstance(raw_frl, dict):
        clean_frl: Dict[str, int] = {}
        for k, v in list(raw_frl.items())[-MAX_TRACKED_FILES:]:
            iv = _to_int(v)
            if isinstance(k, str) and k and iv is not None and iv >= 0:
                clean_frl[k[:24]] = iv
        state["file_read_lines"] = clean_frl

    state["budget_soft_nudged"] = bool(raw.get("budget_soft_nudged", False))
    ppn = raw.get("pending_post_nudge")
    if isinstance(ppn, dict) and isinstance(ppn.get("msg"), str) and ppn["msg"].strip():
        state["pending_post_nudge"] = {
            "kind": str(ppn.get("kind") or "soft"),
            "msg": ppn["msg"][:800],
        }
    cnm = raw.get("carryover_nudge_msg")
    if isinstance(cnm, str) and cnm.strip():
        state["carryover_nudge_msg"] = cnm[:800]
    swe = _to_int(raw.get("soft_warned_episode"))
    state["soft_warned_episode"] = swe if (swe is not None and swe >= 0) else 0

    if isinstance(raw.get("nudged_tasks"), list):
        state["nudged_tasks"] = [str(x) for x in raw["nudged_tasks"] if isinstance(x, str)]
    state["override_local_only"] = bool(raw.get("override_local_only", False))
    state["repo_planning_active"] = bool(raw.get("repo_planning_active", False))

    raw_status = raw.get("bridge_status")
    if isinstance(raw_status, str) and raw_status in VALID_BRIDGE_STATUSES:
        state["bridge_status"] = raw_status
    elif raw.get("bridge_in_progress"):
        state["bridge_status"] = "in_progress"
    else:
        state["bridge_status"] = "idle"

    bsa = raw.get("bridge_started_at")
    if isinstance(bsa, (int, float)) and not isinstance(bsa, bool):
        state["bridge_started_at"] = float(bsa)
    state["bridge_in_flight_bg"] = bool(raw.get("bridge_in_flight_bg", False))

    ep = _to_int(raw.get("episode_id"))
    if ep is not None and ep >= 1:
        state["episode_id"] = ep
    elif ep == 0 and state["bridge_status"] == "in_progress":
        state["episode_id"] = 0
    else:
        state["episode_id"] = 1

    lca = raw.get("last_collected_at")
    if isinstance(lca, (int, float)) and not isinstance(lca, bool):
        state["last_collected_at"] = float(lca)

    ldi = raw.get("last_decision_id")
    if isinstance(ldi, str) and ldi.strip():
        state["last_decision_id"] = ldi.strip()

    state["pending_collect_audit"] = bool(raw.get("pending_collect_audit", False))

    if isinstance(raw.get("seen_tool_ids"), list):
        state["seen_tool_ids"] = [
            str(x) for x in raw["seen_tool_ids"] if isinstance(x, str)
        ][-MAX_SEEN_TOOL_IDS:]
    if isinstance(raw.get("seen_eval_prompt_hashes"), list):
        state["seen_eval_prompt_hashes"] = [
            str(x) for x in raw["seen_eval_prompt_hashes"] if isinstance(x, str)
        ][-16:]
    pt, ldt = _to_int(raw.get("prompt_turns")), _to_int(raw.get("last_drift_hint_turn"))
    state["prompt_turns"] = pt if (pt is not None and pt >= 0) else 0
    state["last_drift_hint_turn"] = ldt if (ldt is not None and ldt >= 0) else 0
    return state


def _fit_state_size(state: Dict[str, Any]) -> bytes:
    state["updated_at"] = time.time()
    if len(state.get("seen_tool_ids", [])) > MAX_SEEN_TOOL_IDS:
        state["seen_tool_ids"] = state["seen_tool_ids"][-MAX_SEEN_TOOL_IDS:]
    if len(state.get("seen_eval_prompt_hashes", [])) > 16:
        state["seen_eval_prompt_hashes"] = state["seen_eval_prompt_hashes"][-16:]
    frl = state.get("file_read_lines")
    if isinstance(frl, dict) and len(frl) > MAX_TRACKED_FILES:
        top_items = sorted(frl.items(), key=lambda kv: kv[1], reverse=True)[:MAX_TRACKED_FILES]
        state["file_read_lines"] = dict(top_items)
    encoded = json.dumps(
        state, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    if len(encoded) <= MAX_SESSION_BYTES:
        return encoded

    state["nudged_tasks"] = list(state.get("nudged_tasks", []))[-20:]
    state["seen_tool_ids"] = list(state.get("seen_tool_ids", []))[-16:]
    if isinstance(state.get("file_read_lines"), dict) and len(state["file_read_lines"]) > 16:
        top_items = sorted(
            state["file_read_lines"].items(), key=lambda kv: kv[1], reverse=True
        )[:16]
        state["file_read_lines"] = dict(top_items)
    large = list(state.get("large_files", []))
    large_ids = list(state.get("large_file_ids", []))
    while len(encoded) > MAX_SESSION_BYTES and len(large) > 3:
        large = large[len(large) // 2 :]
        large_ids = large_ids[len(large_ids) // 2 :]
        state["large_files"] = large
        state["large_file_ids"] = large_ids
        encoded = json.dumps(
            state, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
    if len(encoded) > MAX_SESSION_BYTES:
        state["large_files"] = large[-3:]
        state["large_file_ids"] = large_ids[-3:]
        state["nudged_tasks"] = state["nudged_tasks"][-5:]
        state["seen_tool_ids"] = state["seen_tool_ids"][-8:]
        state["pending_post_nudge"] = None
        state["carryover_nudge_msg"] = None
        encoded = json.dumps(
            state, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
    return encoded


def _with_session_state(
    platform: str,
    payload: Dict[str, Any],
    callback: Callable[[Dict[str, Any]], Tuple[Any, bool]],
) -> Any:
    cache_dir = _cache_root()
    sess_dir = _sessions_dir()
    _ensure_secure_dir(cache_dir)
    _ensure_secure_dir(sess_dir)

    filename = _session_key_filename(platform, payload)
    state_path = os.path.join(sess_dir, filename)
    lock_path = os.path.join(sess_dir, f".{filename}.lock")

    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            os.chmod(lock_path, 0o600)
        except OSError:
            pass
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        try:
            raw_state: Any = None
            if os.path.isfile(state_path):
                try:
                    with open(state_path, "r", encoding="utf-8") as fh:
                        raw_state = json.load(fh)
                except Exception:
                    raw_state = None

            state = _normalize_state(raw_state, platform)
            result, modified = callback(state)

            if modified:
                encoded = _fit_state_size(state)
                tmp_path = os.path.join(
                    sess_dir, f".tmp_{os.getpid()}_{os.urandom(6).hex()}"
                )
                tmp_fd = os.open(
                    tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
                )
                try:
                    try:
                        os.chmod(tmp_path, 0o600)
                    except OSError:
                        pass
                    view = memoryview(encoded)
                    written = 0
                    while written < len(encoded):
                        written += os.write(tmp_fd, view[written:])
                    os.fsync(tmp_fd)
                finally:
                    os.close(tmp_fd)
                os.replace(tmp_path, state_path)
            return result
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        os.close(lock_fd)


def _peek_session_episode_id(
    platform: str, payload: Dict[str, Any]
) -> Optional[int]:
    sess_dir = _sessions_dir()
    state_path = os.path.join(sess_dir, _session_key_filename(platform, payload))
    if not os.path.isfile(state_path):
        return None
    try:
        with open(state_path, "r", encoding="utf-8") as fh:
            raw_state = json.load(fh)
        state = _normalize_state(raw_state, platform)
        return int(state["episode_id"])
    except Exception:
        return None


def _is_truthy_flag(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return val == 1
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on")
    return False


def _is_synthetic(payload: Optional[Dict[str, Any]] = None) -> bool:
    if _is_truthy_flag(os.environ.get("AGY_BRIDGE_SYNTHETIC", "")):
        return True
    if isinstance(payload, dict) and _is_truthy_flag(payload.get("synthetic")):
        return True
    return False




def _record_funnel_event(
    event: Dict[str, Any],
    payload: Optional[Dict[str, Any]] = None,
    *,
    platform: str = "agy",
) -> None:
    event_name = str(event.get("event") or event.get("event_type") or "unknown")
    try:
        telem_path = _telemetry_file_path()
        telem_dir = os.path.dirname(telem_path)
        os.makedirs(telem_dir, exist_ok=True)
        ts_now = _utc_now_iso()
        ws_hash = _workspace_hash(payload)
        sess_hash = (
            hashlib.sha256(_session_key_filename(platform, payload).encode("utf-8", errors="ignore")).hexdigest()[:16]
            if isinstance(payload, dict)
            else ""
        )
        ep_raw = event.get("episode_id")
        ep_val = int(ep_raw) if isinstance(ep_raw, int) and not isinstance(ep_raw, bool) else None
        clean_event: Dict[str, Any] = {
            "schema_version": FUNNEL_SCHEMA_VERSION,
            "event_id": str(uuid.uuid4()),
            "ts": ts_now,
            "ts_utc": ts_now,
            "date_local": _local_today_str(),
            "event": event_name,
            "workspace_hash": ws_hash,
            "session_hash": sess_hash,
            "episode_id": ep_val,
            "mode": str(event.get("mode") or _resolve_mode()),
            "synthetic": _is_synthetic(payload),
            "guard_version": GUARD_VERSION,
            "policy_version": POLICY_VERSION,
        }
        reserved = frozenset(clean_event.keys())
        for key, val in event.items():
            if key in reserved:
                continue
            if isinstance(val, str):
                clean_event[key] = _sanitize_text(val)
            else:
                clean_event[key] = val

        lock_path = os.path.join(telem_dir, ".guard_funnel.lock")
        max_bytes = _funnel_max_bytes()

        coalesce_win_raw = os.environ.get("AGY_GUARD_COALESCE_WINDOW_S", "60").strip()
        try:
            coalesce_win = max(0.0, float(coalesce_win_raw))
        except ValueError:
            coalesce_win = 60.0
        can_coalesce = (
            coalesce_win > 0.0
            and event_name == "guard_decision"
            and clean_event.get("action") == "would_deny"
            and clean_event.get("mode") in ("advisory", "shadow")
            and bool(clean_event.get("reason"))
            and bool(sess_hash)
        )
        wrote_via_coalescer = False
        if can_coalesce:
            try:
                _repo_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
                if _repo_dir not in sys.path:
                    sys.path.insert(0, _repo_dir)
                from _bridge_util import append_jsonl_coalesced as _append_coalesced

                clean_event["ts_epoch"] = time.time()
                _rotate_funnel_if_needed(telem_path, max_bytes)
                _append_coalesced(
                    telem_path,
                    clean_event,
                    coalesce_key=("would_deny", clean_event.get("reason"), sess_hash),
                    window_s=coalesce_win,
                    lock_path=lock_path,
                )
                wrote_via_coalescer = True
            except Exception:
                wrote_via_coalescer = False

        if not wrote_via_coalescer:
            line = json.dumps(clean_event, ensure_ascii=False, separators=(",", ":")) + "\n"
            lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                try:
                    os.chmod(lock_path, 0o600)
                except OSError:
                    pass
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
                try:
                    _rotate_funnel_if_needed(telem_path, max_bytes)
                    with open(telem_path, "a", encoding="utf-8") as fh:
                        fh.write(line)
                        fh.flush()
                        if os.environ.get("AGY_GUARD_FSYNC", "0") == "1":
                            os.fsync(fh.fileno())
                finally:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)
        if event_name in ("guard_decision", "prompt_nudge") and sess_hash:
            dec_id = str(clean_event.get("decision_id") or "").strip() or None
            _write_session_map(
                session_hash=sess_hash,
                workspace_hash=ws_hash,
                latest_decision_id=dec_id,
                preserve_existing_decision_id=(dec_id is None),
            )
    except Exception as exc:
        _log_guard_error(str(event.get("platform") or platform), event_name, exc)






def _parse_devtools_active_port_file(target: str) -> Dict[str, Any]:
    try:
        with open(target, "rb") as fh:
            raw = fh.read(4096)
        if not raw or b"\r" in raw or b"\x00" in raw:
            return {"present": True, "valid": False, "reachable": False, "port": None}
        lines = raw.decode("utf-8", errors="strict").split("\n")
        if lines and lines[-1] == "":
            lines = lines[:-1]
        if len(lines) != 2:
            return {"present": True, "valid": False, "reachable": False, "port": None}
        port_s, ws_path = lines[0], lines[1]
        if not port_s.isdigit():
            return {"present": True, "valid": False, "reachable": False, "port": None}
        port = int(port_s)
        if not (1 <= port <= 65535) or not _DEVTOOLS_WS_RE.match(ws_path):
            return {"present": True, "valid": False, "reachable": False, "port": None}
        reachable = _probe_tcp_loopback(port, timeout=0.25)
        return {"present": True, "valid": True, "reachable": reachable, "port": port}
    except Exception:
        return {"present": True, "valid": False, "reachable": False, "port": None}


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


def _probe_ego_browser() -> Dict[str, Any]:
    import shutil

    env_bin = os.environ.get("AGY_BRIDGE_EGO_BROWSER", "").strip()
    candidates = []
    if env_bin:
        candidates.append(os.path.expanduser(env_bin))
    which_bin = shutil.which("ego-browser")
    if which_bin:
        candidates.append(which_bin)
    candidates.append(os.path.join(_home_dir(), ".local", "bin", "ego-browser"))
    for cand in candidates:
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return {"installed": True, "executable": True}
    return {"installed": False, "executable": False}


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
    parts: List[bytes] = []
    if nul > 4:
        parts.append(raw[4:nul])
    pos = nul
    raw_len = len(raw)
    # Skip XNU pointer-alignment NUL padding between exec_path and argv[0].
    while pos < raw_len and raw[pos] == 0:
        pos += 1
    for _ in range(argc):
        if pos >= raw_len:
            break
        end = raw.find(b"\x00", pos)
        if end < 0:
            if raw_len > pos:
                parts.append(raw[pos:])
            break
        if end > pos:
            parts.append(raw[pos:end])
        pos = end + 1
    return b" ".join(parts)


def _probe_process_running_proc(needles: Tuple[bytes, ...]) -> bool:
    try:
        with os.scandir("/proc") as it:
            for entry in it:
                if not entry.name.isdigit():
                    continue
                try:
                    with open(os.path.join(entry.path, "cmdline"), "rb") as fh:
                        cmd = fh.read(512).lower()
                    if any(needle in cmd for needle in needles):
                        return True
                except OSError:
                    continue
    except OSError:
        pass
    return False


def _probe_process_running_darwin(needles: Tuple[bytes, ...]) -> Optional[bool]:
    """Probe same-UID macOS processes via libSystem sysctl without spawning ps."""
    import ctypes
    import errno

    try:
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    except OSError:
        return None

    sysctl = getattr(libc, "sysctl", None)
    proc_listpids = getattr(libc, "proc_listpids", None)
    if proc_listpids is None:
        try:
            libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
            proc_listpids = getattr(libproc, "proc_listpids", None)
        except OSError:
            proc_listpids = None
    if proc_listpids is None or sysctl is None:
        return None

    proc_listpids.argtypes = [
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_int,
    ]
    proc_listpids.restype = ctypes.c_int
    sysctl.argtypes = [
        ctypes.POINTER(ctypes.c_int),
        ctypes.c_uint,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_size_t),
        ctypes.c_void_p,
        ctypes.c_size_t,
    ]
    sysctl.restype = ctypes.c_int

    PROC_UID_ONLY = 4
    CTL_KERN = 1
    KERN_ARGMAX = 8
    KERN_PROCARGS2 = 49
    uid = os.getuid()
    self_pid = os.getpid()

    needed_bytes = proc_listpids(PROC_UID_ONLY, uid, None, 0)
    if needed_bytes <= 0:
        return None
    pid_cap = max(64, (needed_bytes // ctypes.sizeof(ctypes.c_int)) + 32)
    pid_buf = (ctypes.c_int * pid_cap)()
    filled_bytes = proc_listpids(PROC_UID_ONLY, uid, pid_buf, ctypes.sizeof(pid_buf))
    if filled_bytes <= 0:
        return None

    safe_bytes = min(filled_bytes, ctypes.sizeof(pid_buf))
    pids = [
        pid_buf[i]
        for i in range(safe_bytes // ctypes.sizeof(ctypes.c_int))
        if pid_buf[i] > 0 and pid_buf[i] != self_pid
    ]
    if not pids:
        return False

    argmax_cap = 262144
    mib_argmax = (ctypes.c_int * 2)(CTL_KERN, KERN_ARGMAX)
    argmax_val = ctypes.c_int(0)
    argmax_sz = ctypes.c_size_t(ctypes.sizeof(argmax_val))
    if sysctl(mib_argmax, 2, ctypes.byref(argmax_val), ctypes.byref(argmax_sz), None, 0) == 0:
        if 4096 <= argmax_val.value <= 1048576:
            argmax_cap = argmax_val.value

    buf = ctypes.create_string_buffer(min(65536, argmax_cap))
    mib = (ctypes.c_int * 3)(CTL_KERN, KERN_PROCARGS2, 0)
    inspected = 0
    perm_failures = 0
    esrch = getattr(errno, "ESRCH", 3)
    for pid in pids:
        mib[2] = pid
        sz = ctypes.c_size_t(len(buf))
        ctypes.set_errno(0)
        rc = sysctl(mib, 3, buf, ctypes.byref(sz), None, 0)
        if rc != 0 and ctypes.get_errno() == errno.ENOMEM:
            retry_cap = min(
                max(argmax_cap, int(sz.value or 0), len(buf) * 2),
                2 * 1024 * 1024,
            )
            if retry_cap > len(buf):
                buf = ctypes.create_string_buffer(retry_cap)
                sz = ctypes.c_size_t(len(buf))
                ctypes.set_errno(0)
                rc = sysctl(mib, 3, buf, ctypes.byref(sz), None, 0)
        if rc != 0:
            err = ctypes.get_errno()
            if err != esrch:
                perm_failures += 1
            continue
        if sz.value <= 4:
            continue
        inspected += 1
        cmd = _parse_darwin_procargs2(buf.raw[: min(sz.value, len(buf))])
        if not cmd:
            continue
        low = cmd.lower()
        if any(needle in low for needle in needles):
            return True

    if inspected == 0 or perm_failures > 0:
        return None
    return False


def _probe_process_running_ps(needles: Tuple[str, ...]) -> bool:
    import subprocess

    try:
        proc = subprocess.run(
            ["ps", "-ax", "-o", "command="],
            capture_output=True,
            text=True,
            timeout=0.5,
            check=False,
        )
        if proc.returncode == 0:
            low = (proc.stdout or "").lower()
            if any(needle in low for needle in needles):
                return True
    except Exception:
        pass
    return False


def _probe_browser_harness() -> Dict[str, Any]:
    import shutil

    env_bin = os.environ.get("AGY_BRIDGE_BROWSER_HARNESS", "").strip()
    candidates = []
    if env_bin:
        candidates.append(os.path.expanduser(env_bin))
    which_bin = shutil.which("browser-harness")
    if which_bin:
        candidates.append(which_bin)
    candidates.append(
        os.path.join(
            _home_dir(), ".local", "share", "jev-ultrafast", ".venv", "bin", "browser-harness"
        )
    )
    installed = any(os.path.isfile(c) and os.access(c, os.X_OK) for c in candidates)

    ipc_present = False
    uid = os.getuid()
    tmpdir = os.environ.get("TMPDIR", "").strip()
    sock_dirs = ["/tmp", f"/run/user/{uid}", os.path.join(_home_dir(), ".cache")]
    if tmpdir and tmpdir not in sock_dirs:
        sock_dirs.append(tmpdir)
    for sock_dir in sock_dirs:
        if not os.path.isdir(sock_dir):
            continue
        try:
            with os.scandir(sock_dir) as it:
                for entry in it:
                    lname = entry.name.lower()
                    if "browser-harness" in lname or "browser_harness" in lname:
                        ipc_present = True
                        break
            if ipc_present:
                break
        except OSError:
            continue

    running = False
    # Gate process probing on binary/IPC presence so zero-install sandboxes never spawn ps.
    if installed or ipc_present:
        if sys.platform == "darwin":
            native_res = _probe_process_running_darwin(
                (b"browser-harness", b"browser_harness")
            )
            running = (
                native_res
                if native_res is not None
                else _probe_process_running_ps(("browser-harness", "browser_harness"))
            )
        elif os.path.isdir("/proc"):
            running = _probe_process_running_proc((b"browser-harness", b"browser_harness"))
        else:
            running = _probe_process_running_ps(("browser-harness", "browser_harness"))

    return {
        "installed": installed,
        "running": running,
        "ipc_present": ipc_present,
    }


def _probe_rclone() -> bool:
    import shutil

    if shutil.which("rclone"):
        return True
    fallback = os.path.join(_home_dir(), ".local", "bin", "rclone")
    return os.path.isfile(fallback) and os.access(fallback, os.X_OK)


def _handle_session_start(
    platform: str, payload: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    now = time.time()
    cache_data = {
        "schema_version": SCHEMA_VERSION,
        "platform": platform,
        "ts_utc": _utc_now_iso(),
        "created_at": now,
        "ttl_s": ENV_CACHE_TTL_SECONDS,
        "devtools_active_port": _probe_devtools_active_port(),
        "browser_harness": _probe_browser_harness(),
        "ego_browser": _probe_ego_browser(),
        "rclone_available": _probe_rclone(),
        "local_llm_11435": _probe_tcp_loopback(11435, timeout=0.25),
    }
    cache_dir = _cache_root()
    env_path = _env_cache_path(_extract_payload_cwd(payload))
    tmp_path = ""
    try:
        _ensure_secure_dir(cache_dir)
        encoded = (
            json.dumps(cache_data, ensure_ascii=False, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        fd, tmp_path = tempfile.mkstemp(prefix=".tmp_env_", dir=cache_dir)
        try:
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            view = memoryview(encoded)
            written = 0
            while written < len(encoded):
                written += os.write(fd, view[written:])
        finally:
            os.close(fd)
        os.replace(tmp_path, env_path)
    except Exception:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    if isinstance(payload, dict):
        sess_hash = hashlib.sha256(
            _session_key_filename(platform, payload).encode("utf-8", errors="ignore")
        ).hexdigest()[:16]
        _write_session_map(
            session_hash=sess_hash,
            workspace_hash=_workspace_hash(payload),
            latest_decision_id=None,
            preserve_existing_decision_id=True,
        )

    opts = _load_guard_config_options()
    mode = _resolve_mode()
    if opts.get("autopilot") and mode in ("advisory", "hybrid", "enforce"):
        pool_state = "cold"
        ap = _load_autopilot_module()
        if ap is not None:
            try:
                alive, _info = ap.probe_warm_daemon(timeout_s=0.06)
                if alive:
                    pool_state = "ready"
                elif _should_spawn_warm_daemon(opts):
                    warm = ap.trigger_background_warm_daemon()
                    pool_state = "warming" if warm.get("started") or warm.get("debounced") else "cold"
            except Exception:
                pool_state = "cold"
        banner = (
            f"[agy-bridge autopilot: ON | mode={mode} | everyday={'ON' if opts.get('everyday_auto') else 'OFF'} | "
            f"bg-dispatch={'ON' if opts.get('background_dispatch') else 'OFF'} | warm-pool={pool_state}] "
            "Native tools ready: mcp_agy-gemini-bridge_bridge_run / bridge_jobs / bridge_autopilot / bridge_usage."
        )
        if platform == "claude":
            return {
                "hookSpecificOutput": {
                    "hookEventName": "SessionStart",
                    "additionalContext": banner,
                }
            }
        return {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": banner,
                    }
                }
            ]
        }
    return {}


def _extract_prompt_text(platform: str, payload: Dict[str, Any]) -> str:
    if platform == "claude":
        raw = (
            payload.get("prompt")
            or payload.get("user_prompt")
            or payload.get("lastUserInput")
            or ""
        )
    else:
        raw = payload.get("lastUserInput") or payload.get("prompt") or ""
    text = str(raw).strip()
    if not text:
        return ""
    user_reqs = USER_REQUEST_RE.findall(text)
    if user_reqs:
        return user_reqs[-1].strip()
    return CONTEXT_SUMMARY_RE.sub("", text).strip()


def _normalize_prompt_for_classification(text: str) -> str:
    raw = str(text or "").strip()
    if not raw:
        return ""
    user_reqs = USER_REQUEST_RE.findall(raw)
    if user_reqs:
        unwrapped = user_reqs[-1].strip()
    else:
        unwrapped = CONTEXT_SUMMARY_RE.sub("", raw).strip()
    return re.sub(r"(?m)^\s*(?:>\s*)+", "", unwrapped).strip()


def _read_local_llm_health_cached_fast(opts: Dict[str, Any]) -> bool:
    """Strictly read-only disk cache check for local :11435 health (zero sockets)."""
    if not opts.get("local_llm_auto", True):
        return False
    raw_cache = os.environ.get("AGY_BRIDGE_LOCAL_HEALTH_CACHE", "").strip()
    cache_path = (
        raw_cache
        if raw_cache
        else os.path.join(_home_dir(), ".cache", "agy-gemini-bridge", "local_llm_health.json")
    )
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
        ts_val = data.get("checked_at")
        if ts_val is None:
            ts_val = data.get("checked_at_ts")
        if ts_val is None:
            ts_val = data.get("ts")
        if ts_val is None:
            ts_val = data.get("timestamp")
        age = (time.time() - float(ts_val)) if ts_val is not None else (time.time() - os.path.getmtime(cache_path))
        if age < 0 or age > ttl_s:
            return False
        return bool(data.get("healthy", False))
    except Exception:
        return False


def _detect_predispatch_semantic_skip_reason(text: str) -> Optional[str]:
    """Return a skip reason when prompt depends on local edits, session state, or Bridge orchestration."""
    scan_text = _URL_STRIP_FALLBACK_RE.sub(" ", str(text or ""))
    if _MUTATION_INTENT_FALLBACK_RE.search(scan_text):
        return "mutation_intent"
    if _SESSION_REFERENTIAL_FALLBACK_RE.search(scan_text):
        return "session_referential"
    if _EXPLICIT_BRIDGE_ORCHESTRATION_FALLBACK_RE.search(scan_text):
        return "explicit_bridge_orchestration"
    return None


def _is_safe_for_bg_predispatch_local(
    prompt: str,
    *,
    tier: str,
    max_chars: int = 4000,
) -> Tuple[bool, str]:
    ap = _load_autopilot_module()
    if ap is not None and hasattr(ap, "is_safe_for_background_predispatch"):
        try:
            return ap.is_safe_for_background_predispatch(
                prompt,
                tier=tier,
                max_chars=max_chars,
                browser_policy="warm-pool",
                daemon_alive=True,
            )
        except Exception:
            pass
    cleaned = str(prompt or "").strip()
    if not cleaned:
        return False, "empty_prompt"
    if tier != "everyday":
        return False, "not_everyday_tier"
    if len(cleaned) > max_chars:
        return False, "exceeds_max_chars"
    sem_skip = _detect_predispatch_semantic_skip_reason(cleaned)
    if sem_skip:
        return False, sem_skip
    scan_text = _URL_STRIP_FALLBACK_RE.sub(" ", cleaned)
    if _LOCAL_CONTEXT_HINT_FALLBACK_RE.search(scan_text):
        return False, "references_local_context"
    return True, "eligible"


def _map_bg_skip_reason(raw_reason: str) -> str:
    if raw_reason == "references_local_context":
        return "local_repo_context"
    if raw_reason in ("mutation_intent", "session_referential", "explicit_bridge_orchestration"):
        return raw_reason
    return raw_reason or "local_repo_context"


def _build_prompt_nudge_message(
    *,
    tier: str,
    repo_planning: bool,
    execution_writing: bool,
    recommended_model: Optional[str],
    recommended_thinking: Optional[str],
    browser_policy: str,
    bg_job_id: Optional[str] = None,
    decision_id: Optional[str] = None,
    is_fanout: bool = False,
    is_stacktrace: bool = False,
    bg_pool: Optional[str] = None,
    task_type: Optional[str] = None,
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
            "is ALREADY RUNNING for this prompt. Do NOT answer from scratch — call "
            f'mcp_agy-gemini-bridge_bridge_jobs(action="wait", job_id="{bg_job_id}") '
            f"to fetch the completed answer and save AGY quota.{dec_suffix}"
        )
    if browser_policy == "existing-only":
        policy_note = "Browser policy: existing-only (reuses attached Chrome when invoked; no warm pool)."
    elif browser_policy == "existing-first":
        policy_note = "Browser policy: existing-first (reuses attached Chrome when invoked)."
    else:
        policy_note = "Browser policy: warm-pool."

    fanout_note = (
        " Parallel fanout option: launch parallel bridge_run(background=True) slots "
        "(up to 6 tabs / 4 heavy) or agy-bridge fanout. "
        if is_fanout
        else ""
    )

    if is_stacktrace:
        return (
            f"[agy-guard] Stacktrace / log analysis candidate detected (recommended: {model} / {thinking}). "
            f"Call mcp_agy-gemini-bridge_bridge_run(prompt='...', model='{model}', thinking='{thinking}') "
            f"FIRST before answering locally.{fanout_note} {policy_note}{dec_suffix}"
        )
    if repo_planning:
        return (
            f"[agy-guard] Repo planning / multi-doc task detected (recommended: {model} / {thinking}). "
            "Step 1: Run at most 1-2 fast discovery calls (quick_outline / batch_search) to collect exact file paths. "
            f'Step 2: Immediately offload via mcp_agy-gemini-bridge_bridge_run(project=".", files=[...], model="{model}", thinking="{thinking}") '
            f"— do NOT read full large files locally.{fanout_note} {policy_note}{dec_suffix}"
        )
    if execution_writing or task_type == "design-canvas":
        t_hint = "design-canvas" if task_type == "design-canvas" else "content-draft"
        return (
            f"[agy-guard] Writing/execution offload candidate detected (recommended: {model} / {thinking}). "
            f"Call mcp_agy-gemini-bridge_bridge_run(prompt='...', task_type='{t_hint}', model='{model}', thinking='{thinking}') "
            f"FIRST before answering locally (or CLI `agy-bridge run --type {t_hint} --title '...' --model '{model}' --thinking {thinking} --instructions '...'`)."
            f"{fanout_note} {policy_note}{dec_suffix}"
        )
    if tier == "heavy":
        return (
            f"[agy-guard] Heavy-context task detected (recommended: {model} / {thinking}). "
            "Step 1: Run at most 1-2 fast discovery calls (quick_outline / batch_search) to collect exact file paths. "
            f'Step 2: Immediately offload via mcp_agy-gemini-bridge_bridge_run(project=".", files=[...], model="{model}", thinking="{thinking}") '
            f"— do NOT read full large files locally.{fanout_note} {policy_note}{dec_suffix}"
        )
    return (
        f"[agy-guard] Everyday offload candidate detected (recommended: {model} / {thinking}). "
        f"Call mcp_agy-gemini-bridge_bridge_run(prompt='...', model='{model}', thinking='{thinking}') "
        f"FIRST before answering locally (or CLI `agy-bridge run --type research --title '...' --model '{model}' --thinking {thinking} --instructions '...'`)."
        f"{fanout_note} {policy_note}{dec_suffix}"
    )


def _compute_dispatch_preview(
    *,
    normalized: str,
    would_nudge: bool,
    tier: str,
    repo_planning: bool,
    worker_exempt: bool,
    override: bool,
    signals: List[str],
    opts: Dict[str, Any],
) -> Tuple[str, Optional[str]]:
    if worker_exempt:
        return "skip_worker_brief", "worker_exempt"
    if override:
        return "skip_override", "override_local_only"
    if not would_nudge:
        if "trivial_local" in signals:
            return "skip_trivial_local", None
        if "slash_command" in signals:
            return "skip_slash_command", None
        return "skip_no_nudge", None

    if not opts.get("autopilot", True):
        return "nudge_only", "autopilot_off"
    if not opts.get("background_dispatch", True):
        return "nudge_only", "bg_dispatch_disabled"

    browser_policy = str(opts.get("browser_policy") or "existing-first")
    sem_skip = _detect_predispatch_semantic_skip_reason(normalized)
    if sem_skip:
        if browser_policy in ("existing-only", "existing-first") and not opts.get("existing_attached_bg_dispatch", False):
            return "nudge_only", "existing_chrome_policy"
        return "nudge_only", _map_bg_skip_reason(sem_skip)

    if opts.get("local_llm_auto", True) and tier == "everyday" and _read_local_llm_health_cached_fast(opts):
        safe_loc, _ = _is_safe_for_bg_predispatch_local(
            normalized,
            tier="everyday",
            max_chars=int(opts.get("local_llm_max_chars") or 6000),
        )
        if safe_loc:
            return "bg_predispatch_eligible", None

    if browser_policy in ("existing-only", "existing-first"):
        if not opts.get("existing_attached_bg_dispatch", False):
            return "nudge_only", "existing_chrome_policy"
        if tier != "everyday":
            return "nudge_only", ("local_repo_context" if repo_planning else "heavy_tier")
        safe, safe_reason = _is_safe_for_bg_predispatch_local(
            normalized,
            tier=tier,
            max_chars=int(opts.get("bg_dispatch_max_chars") or 4000),
        )
        if not safe:
            return "nudge_only", _map_bg_skip_reason(safe_reason)
        if not _probe_devtools_active_port().get("reachable"):
            return "nudge_only", "existing_chrome_not_ready"
        return "bg_predispatch_eligible", None
    if tier != "everyday":
        return "nudge_only", ("local_repo_context" if repo_planning else "heavy_tier")
    safe, safe_reason = _is_safe_for_bg_predispatch_local(
        normalized,
        tier=tier,
        max_chars=int(opts.get("bg_dispatch_max_chars") or 4000),
    )
    if not safe:
        return "nudge_only", _map_bg_skip_reason(safe_reason)
    return "bg_predispatch_eligible", None


def _has_local_multi_doc(text: str) -> bool:
    if LOCAL_MULTI_DOC_SIGNAL_RE.search(text):
        return True
    file_refs = {m.group(0).lower() for m in _SINGLE_FILE_OR_PATH_RE.finditer(text)}
    return len(file_refs) >= 2


def _is_pasted_log_stack(text: str) -> bool:
    if len(text) < 120:
        return False
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if len(lines) >= 4 and PASTED_LOG_STACK_RE.search(text):
        return True
    if len(lines) >= 10 and len(text) >= 500:
        return True
    return False


def _score_prompt_unit(
    unit_text: str,
    *,
    everyday_enabled: bool,
    allow_light_penalty: bool,
    allow_planning_mutation: bool = True,
    prompt_non_ws_len: Optional[int] = None,
) -> Tuple[int, List[str], bool, bool, bool]:
    """Score a single clause or whole non-negated prompt unit."""
    if LOCAL_GIT_ONLY_RE.fullmatch(unit_text.strip()):
        return 0, ["local_git_clause"], False, False, False

    score = 0
    signals: List[str] = []
    is_strong = bool(STRONG_HEAVY_RE.search(unit_text))
    if is_strong:
        score += 3
        signals.append("strong_heavy")

    has_deep_action = bool(DEEP_ACTION_SIGNAL_RE.search(unit_text))
    has_action = bool(ACTION_SIGNAL_RE.search(unit_text))
    has_weak_action = bool(WEAK_ACTION_SIGNAL_RE.search(unit_text))
    has_object = bool(OBJECT_SIGNAL_RE.search(unit_text))
    has_weak_object = bool(WEAK_OBJECT_SIGNAL_RE.search(unit_text))
    has_scope = bool(SCOPE_DEPTH_SIGNAL_RE.search(unit_text))
    has_deliverable = bool(DELIVERABLE_SIGNAL_RE.search(unit_text))
    has_local_multi = _has_local_multi_doc(unit_text)
    has_planning_doc_mutation = bool(
        allow_planning_mutation and PLANNING_DOC_MUTATION_RE.search(unit_text)
    )

    if has_deep_action or has_action or has_object:
        if has_deep_action:
            score += 2
            signals.append("deep_action")
        elif has_action:
            score += 1
            signals.append("action")
        elif has_weak_action:
            score += 1
            signals.append("weak_action")

        if has_object:
            score += 1
            signals.append("object")
        elif has_weak_object:
            score += 1
            signals.append("weak_object")
    elif has_weak_action or has_weak_object:
        score += 1
        signals.append("weak_action_object")

    if has_scope:
        score += 1
        signals.append("scope_depth")
    if has_deliverable:
        score += 2
        signals.append("deliverable")
    if has_planning_doc_mutation:
        score += 2
        signals.append("planning_doc_mutation")
    if has_local_multi:
        score += 1
        signals.append("local_multi_doc")

    is_everyday = False
    eff_non_ws_len = (
        prompt_non_ws_len
        if prompt_non_ws_len is not None
        else len(re.sub(r"[\s\W]+", "", unit_text))
    )
    if everyday_enabled and EVERYDAY_OFFLOAD_RE.search(unit_text):
        everyday_ok = eff_non_ws_len >= 12 or bool(
            EVERYDAY_OFFLOAD_RE.search(_SHORT_EVERYDAY_VERBS_RE.sub(" ", unit_text))
        )
        if everyday_ok:
            is_everyday = True
            if score < 2:
                score = 2
            signals.append("everyday_conversation")

    light_penalized = False
    if allow_light_penalty and LIGHT_EDIT_ANCHOR_RE.search(unit_text) and not is_strong:
        score -= 3
        signals.append("light_edit_anchor")
        light_penalized = True

    return score, signals, is_strong, is_everyday, light_penalized


def _compute_structural_bonus(
    normalized: str,
    non_negated_clauses: List[str],
    best_signals: List[str],
) -> int:
    """Return +1 structural bonus for multi-clause, multi-file, or technical question prompts."""
    if len(normalized) < 24:
        return 0
    if len(non_negated_clauses) >= 3 and len(normalized) >= 45:
        return 1
    distinct_refs = set(_STRUCTURAL_REF_RE.findall(normalized))
    if len(distinct_refs) >= 2 and (
        len(normalized) >= 40
        or ACTION_SIGNAL_RE.search(normalized)
        or DEEP_ACTION_SIGNAL_RE.search(normalized)
        or OPEN_ENGINEERING_CONSULT_RE.search(normalized)
        or "?" in normalized
        or "？" in normalized
    ):
        return 1
    if "?" in normalized or "？" in normalized:
        if OBJECT_SIGNAL_RE.search(normalized) or TECHNICAL_DOMAIN_RE.search(normalized):
            return 1
    return 0


def detect_visual_artifact_intent(prompt: str) -> Optional[str]:
    """Route diagram/SVG/architecture-drawing/illustration requests to 'design-canvas'."""
    norm = _normalize_prompt_for_classification(str(prompt or "").strip())
    if not norm:
        return None
    for clause in (c.strip() for c in CLAUSE_SPLIT_RE.split(norm) if c and c.strip()):
        if VISUAL_ARTIFACT_INTENT_RE.search(clause) and not NEGATION_CLAUSE_RE.search(clause) and not LIGHT_EDIT_ANCHOR_RE.search(clause):
            return "design-canvas"
    return None


def classify_prompt_intent(
    text: str,
    *,
    everyday: Optional[bool] = None,
    sensitivity: Optional[str] = None,
    session_ctx: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Multi-signal whole-prompt + clause offload classifier with role routing & safety guards."""
    opts = _load_guard_config_options()
    eff_sensitivity = _normalize_trigger_sensitivity(
        sensitivity if sensitivity is not None else opts.get("trigger_sensitivity"),
        DEFAULT_TRIGGER_SENSITIVITY,
    )
    browser_policy = str(opts.get("browser_policy") or "existing-first")
    raw = str(text or "").strip()
    normalized = _normalize_prompt_for_classification(raw)

    def _finish(
        *,
        would_nudge: bool,
        score: int,
        tier: str,
        reason: str,
        override: bool,
        signals: List[str],
        clauses: List[str],
        penalties: List[str],
        worker_exempt: bool,
        repo_planning: bool,
        execution_writing: bool,
    ) -> Dict[str, Any]:
        rec_model: Optional[str] = None
        rec_thinking: Optional[str] = None
        role_label = ""
        if would_nudge:
            if repo_planning or (tier == "heavy" and not execution_writing):
                rec_model = "4 Neon"
                rec_thinking = "XHigh"
            elif execution_writing:
                rec_model = str(
                    opts.get("default_engineering_model")
                    or opts.get("default_everyday_model")
                    or "4 Hydrogen"
                )
                rec_thinking = str(
                    opts.get("default_engineering_thinking")
                    or opts.get("default_everyday_thinking")
                    or "High"
                )
            else:
                rec_model = str(opts.get("default_everyday_model") or "4 Hydrogen")
                rec_thinking = str(opts.get("default_everyday_thinking") or "High")
            role_label = f"{rec_model} / {rec_thinking}"

        dispatch_decision, bg_skip_reason = _compute_dispatch_preview(
            normalized=normalized,
            would_nudge=would_nudge,
            tier=tier,
            repo_planning=repo_planning,
            worker_exempt=worker_exempt,
            override=override,
            signals=signals,
            opts=opts,
        )
        is_fanout = bool(
            re.search(
                r"并行|fanout|多(?:个|种)(?:方案|方向|思路|选项)|(?:multi-?option|parallel)",
                normalized,
                re.IGNORECASE,
            )
        )
        is_stacktrace = "pasted_log_stack" in signals
        visual_tt = "design-canvas" if "visual_artifact" in signals else None
        resolved_tt = visual_tt or ("content-draft" if execution_writing else ("architecture" if repo_planning else "research"))
        rendered_nudge = (
            _build_prompt_nudge_message(
                tier=tier,
                repo_planning=repo_planning,
                execution_writing=execution_writing,
                recommended_model=rec_model,
                recommended_thinking=rec_thinking,
                browser_policy=browser_policy,
                is_fanout=is_fanout,
                is_stacktrace=is_stacktrace,
                task_type=visual_tt,
            )
            if would_nudge
            else ""
        )
        return {
            "would_nudge": would_nudge,
            "score": score,
            "tier": tier,
            "task_type": resolved_tt,
            "reason": reason,
            "override": override,
            "signals": signals,
            "normalized_text": normalized,
            "clauses": clauses,
            "penalties": penalties,
            "worker_exempt": worker_exempt,
            "repo_planning": repo_planning,
            "execution_writing": execution_writing,
            "recommended_model": rec_model,
            "recommended_thinking": rec_thinking,
            "role_label": role_label,
            "dispatch_decision": dispatch_decision,
            "bg_skip_reason": bg_skip_reason,
            "rendered_nudge": rendered_nudge,
            "trigger_sensitivity": eff_sensitivity,
            "browser_policy": browser_policy,
        }

    if not normalized:
        return _finish(
            would_nudge=False,
            score=0,
            tier="none",
            reason="below_threshold",
            override=False,
            signals=[],
            clauses=[],
            penalties=[],
            worker_exempt=False,
            repo_planning=False,
            execution_writing=False,
        )

    if WORKER_BRIEF_RE.search(normalized):
        return _finish(
            would_nudge=False,
            score=0,
            tier="none",
            reason="below_threshold",
            override=False,
            signals=["worker_exempt"],
            clauses=[normalized],
            penalties=[],
            worker_exempt=True,
            repo_planning=False,
            execution_writing=False,
        )

    if AUTOMATED_BANNER_RE.search(normalized):
        return _finish(
            would_nudge=False,
            score=0,
            tier="none",
            reason="below_threshold",
            override=False,
            signals=["automated_banner"],
            clauses=[normalized],
            penalties=[],
            worker_exempt=True,
            repo_planning=False,
            execution_writing=False,
        )

    if OVERRIDE_RE.search(normalized):
        return _finish(
            would_nudge=False,
            score=0,
            tier="none",
            reason="override_local_only",
            override=True,
            signals=["override_local_only"],
            clauses=[normalized],
            penalties=[],
            worker_exempt=False,
            repo_planning=False,
            execution_writing=False,
        )

    if TRIVIAL_LOCAL_RE.fullmatch(normalized):
        return _finish(
            would_nudge=False,
            score=0,
            tier="none",
            reason="below_threshold",
            override=False,
            signals=["trivial_local"],
            clauses=[normalized],
            penalties=[],
            worker_exempt=False,
            repo_planning=False,
            execution_writing=False,
        )

    if re.match(r"^/[A-Za-z0-9_:-]+(?:\s|$)", normalized):
        return _finish(
            would_nudge=False,
            score=0,
            tier="none",
            reason="below_threshold",
            override=False,
            signals=["slash_command"],
            clauses=[normalized],
            penalties=[],
            worker_exempt=False,
            repo_planning=False,
            execution_writing=False,
        )

    if everyday is True:
        everyday_enabled = True
    elif everyday is False:
        everyday_enabled = False
    elif eff_sensitivity == "conservative":
        everyday_enabled = bool(EXPLICIT_BRIDGE_REQUEST_RE.search(normalized))
    else:
        everyday_enabled = bool(opts.get("everyday_auto", True))

    non_ws_punct_len = len(re.sub(r"[\s\W]+", "", normalized))
    is_pasted_stack = _is_pasted_log_stack(normalized)
    light_anchor_re = EXPLICIT_LIGHT_PHRASE_RE if is_pasted_stack else LIGHT_EDIT_ANCHOR_RE

    clauses = [c.strip() for c in CLAUSE_SPLIT_RE.split(normalized) if c and c.strip()]
    if not clauses:
        clauses = [normalized]

    non_negated_clauses: List[str] = []
    penalties: List[str] = []
    any_light_anchor = False
    any_negated = False
    for clause in clauses:
        if light_anchor_re.search(clause):
            any_light_anchor = True
        if NEGATION_CLAUSE_RE.search(clause):
            any_negated = True
            continue
        non_negated_clauses.append(clause)
    if any_negated:
        penalties.append("negated_clause")

    non_negated_text = " ".join(non_negated_clauses).strip()
    if non_negated_text and light_anchor_re.search(non_negated_text):
        any_light_anchor = True

    status_check_text = non_negated_text or normalized
    is_status_phase_lookup = bool(
        STATUS_PHASE_LOOKUP_RE.search(status_check_text)
        and not ACTIVE_PLANNING_IMPERATIVE_RE.search(status_check_text)
    )

    repo_planning = False
    if non_negated_text and not is_status_phase_lookup:
        has_doc_or_repo = bool(
            _has_local_multi_doc(non_negated_text)
            or REPO_PLANNING_DOC_RE.search(non_negated_text)
        )
        has_planning_intent = bool(
            DELIVERABLE_SIGNAL_RE.search(non_negated_text)
            or REPO_PLANNING_INTENT_RE.search(non_negated_text)
            or PLANNING_DOC_MUTATION_RE.search(non_negated_text)
        )
        if has_doc_or_repo and has_planning_intent:
            repo_planning = True

    any_strong = bool(
        non_negated_text
        and (
            STRONG_HEAVY_RE.search(non_negated_text)
            or repo_planning
            or STRONG_PLANNING_AUDIT_RE.search(non_negated_text)
        )
    )

    best_score = 0
    best_signals: List[str] = []
    any_everyday = False

    for clause in non_negated_clauses:
        c_score, c_signals, c_strong, c_everyday, _ = _score_prompt_unit(
            clause,
            everyday_enabled=everyday_enabled,
            allow_light_penalty=(not any_strong and not is_pasted_stack),
            allow_planning_mutation=not is_status_phase_lookup,
            prompt_non_ws_len=non_ws_punct_len,
        )
        if c_strong:
            any_strong = True
        if c_everyday:
            any_everyday = True
        if c_score > best_score:
            best_score = c_score
            best_signals = c_signals

    if non_negated_text:
        g_score, g_signals, g_strong, g_everyday, _ = _score_prompt_unit(
            non_negated_text,
            everyday_enabled=everyday_enabled,
            allow_light_penalty=False,
            allow_planning_mutation=not is_status_phase_lookup,
            prompt_non_ws_len=non_ws_punct_len,
        )
        if g_strong:
            any_strong = True
        if g_everyday:
            any_everyday = True
        if repo_planning and "repo_planning" not in g_signals:
            g_signals.append("repo_planning")
        if any_light_anchor and not any_strong:
            g_score -= 3
            g_signals.append("light_edit_anchor")
        if g_score > best_score:
            best_score = g_score
            best_signals = g_signals

    if is_pasted_stack and not any_light_anchor:
        best_score = max(0, best_score) + 2
        if "pasted_log_stack" not in best_signals:
            best_signals.append("pasted_log_stack")
        if everyday_enabled:
            any_everyday = True

    if any_light_anchor and not any_strong:
        penalties.append("light_edit_anchor")
        if best_score < 0:
            best_score = 0

    if repo_planning and "repo_planning" not in best_signals:
        best_signals.append("repo_planning")

    base_score = best_score
    structural_bonus = 0
    session_pressure_bonus = 0

    if non_ws_punct_len >= 10 and base_score >= 1 and not any_light_anchor:
        if base_score in (1, 2) and not is_status_phase_lookup:
            structural_bonus = _compute_structural_bonus(
                normalized, non_negated_clauses, best_signals
            )
            if structural_bonus >= 1 and "structural_bonus" not in best_signals:
                best_signals.append("structural_bonus")

        is_short_status_question = bool(
            len(normalized) <= 80
            and (
                is_status_phase_lookup
                or (
                    _SHORT_STATUS_CHECK_RE.search(status_check_text)
                    and not ACTION_SIGNAL_RE.search(status_check_text)
                    and not DEEP_ACTION_SIGNAL_RE.search(status_check_text)
                    and not STRONG_HEAVY_RE.search(status_check_text)
                    and not ACTIVE_PLANNING_IMPERATIVE_RE.search(status_check_text)
                )
            )
        )

        if isinstance(session_ctx, dict) and session_ctx and not is_short_status_question:
            cum_lines = int(session_ctx.get("cum_read_lines") or 0)
            cum_bytes = int(session_ctx.get("cum_read_bytes") or 0)
            large_files_count = int(session_ctx.get("large_files_count") or 0)
            if cum_lines >= 600 or cum_bytes >= 30720 or large_files_count >= 1:
                session_pressure_bonus += 1
                if "session_read_pressure" not in best_signals:
                    best_signals.append("session_read_pressure")

            check_text = non_negated_text or normalized
            if (
                bool(session_ctx.get("repo_planning_active"))
                and len(normalized) >= 12
                and (
                    ACTION_SIGNAL_RE.search(check_text)
                    or DEEP_ACTION_SIGNAL_RE.search(check_text)
                    or REPO_PLANNING_INTENT_RE.search(check_text)
                    or "?" in normalized
                    or "？" in normalized
                )
            ):
                session_pressure_bonus += 1
                if "session_planning_carry" not in best_signals:
                    best_signals.append("session_planning_carry")

        total_bonus = structural_bonus + session_pressure_bonus
        _signal_weights = {
            "strong_heavy": 3,
            "deep_action": 2,
            "deliverable": 2,
            "planning_doc_mutation": 2,
            "pasted_log_stack": 2,
            "action": 1,
            "weak_action": 1,
            "object": 1,
            "weak_object": 1,
            "weak_action_object": 1,
            "scope_depth": 1,
            "local_multi_doc": 1,
        }
        lexical_base_score = sum(_signal_weights.get(s, 0) for s in best_signals)
        if base_score == 1:
            if structural_bonus >= 1 and session_pressure_bonus >= 1:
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
            if (
                everyday_enabled
                and not any_light_anchor
                and structural_bonus >= 1
                and OPEN_ENGINEERING_CONSULT_RE.search(non_negated_text or normalized)
            ):
                any_everyday = True
                if "open_consult_everyday" not in best_signals:
                    best_signals.append("open_consult_everyday")
        elif base_score == 2 and total_bonus >= 1:
            if lexical_base_score >= 2 or session_pressure_bonus >= 1:
                best_score = 3
        elif base_score >= 3 and session_pressure_bonus >= 1:
            best_score = base_score + min(1, session_pressure_bonus)

    execution_writing = bool(
        non_negated_text
        and WRITING_ACTION_RE.search(non_negated_text)
        and not repo_planning
        and not NON_EXECUTION_HEAVY_RE.search(non_negated_text)
    )

    has_action_object = ("deep_action" in best_signals or "action" in best_signals) and (
        "object" in best_signals
    )
    if (
        best_score == 2
        and everyday_enabled
        and not any_light_anchor
        and non_ws_punct_len >= 12
    ):
        consult_text = non_negated_text or normalized
        consult_match = bool(
            OPEN_ENGINEERING_CONSULT_RE.search(consult_text)
            and (
                structural_bonus >= 1
                or "action" in best_signals
                or "deep_action" in best_signals
                or "?" in normalized
                or "？" in normalized
                or re.search(r"怎么|如何|什么", consult_text)
            )
        )
        if has_action_object or consult_match:
            any_everyday = True
            if consult_match and "open_consult_everyday" not in best_signals:
                best_signals.append("open_consult_everyday")

    has_planning_sig = bool(
        repo_planning
        or "deliverable" in best_signals
        or "planning_doc_mutation" in best_signals
        or (
            non_negated_text
            and not is_status_phase_lookup
            and REPO_PLANNING_INTENT_RE.search(non_negated_text)
        )
    )

    if eff_sensitivity == "conservative":
        heavy_threshold = 4
    elif eff_sensitivity == "proactive" and not any_light_anchor and (
        any_strong or has_planning_sig or has_action_object
    ):
        heavy_threshold = 2
    else:
        heavy_threshold = 3

    distinct_structural_refs = set(_STRUCTURAL_REF_RE.findall(normalized))
    has_heavy_lexical_grounds = bool(
        any_strong
        or repo_planning
        or len(distinct_structural_refs) >= 2
        or any(
            s in best_signals
            for s in ("deep_action", "deliverable", "planning_doc_mutation", "local_multi_doc")
        )
    )
    is_clean_everyday = bool(
        everyday_enabled
        and any_everyday
        and not any_light_anchor
        and not has_heavy_lexical_grounds
        and (
            "everyday_conversation" in best_signals
            or "pasted_log_stack" in best_signals
            or (
                best_score == 3
                and EVERYDAY_ITERATIVE_REFINEMENT_RE.search(non_negated_text or normalized)
            )
        )
    )

    if detect_visual_artifact_intent(non_negated_text or normalized) and not any_light_anchor:
        if "visual_artifact" not in best_signals:
            best_signals.append("visual_artifact")
        if everyday_enabled:
            any_everyday = True
            if best_score < 2:
                best_score = 2

    if (
        best_score >= heavy_threshold
        and not (any_light_anchor and not any_strong)
        and not is_clean_everyday
    ):
        tier = "heavy"
        reason = "heavy_intent_prompt"
        would_nudge = True
    elif (
        everyday_enabled
        and any_everyday
        and not any_light_anchor
        and best_score >= 2
        and not _is_bridge_self_debug(normalized)
    ):
        tier = "everyday"
        reason = "everyday_intent_prompt"
        would_nudge = True
    else:
        tier = "none"
        reason = "below_threshold"
        would_nudge = False

    return _finish(
        would_nudge=would_nudge,
        score=max(0, best_score),
        tier=tier,
        reason=reason,
        override=False,
        signals=best_signals,
        clauses=clauses,
        penalties=penalties,
        worker_exempt=False,
        repo_planning=repo_planning,
        execution_writing=execution_writing,
    )




def _is_bridge_self_debug(text: str) -> bool:
    if len(text) > 240:
        return False
    lower = text.lower()
    if "agy-gemini-bridge" not in lower and "agy_guard" not in lower:
        return False
    if re.search(r"全库|架构摸底|盲审|全面审查|重构方案|deep\s*research|entire\s+architecture", lower):
        return False
    return True


def _handle_prompt_submit(
    platform: str, payload: Dict[str, Any], mode: str
) -> Dict[str, Any]:
    text = _extract_prompt_text(platform, payload)
    if not text:
        return {}

    pre_norm = _normalize_prompt_for_classification(text)
    if not pre_norm or WORKER_BRIEF_RE.search(pre_norm) or AUTOMATED_BANNER_RE.search(pre_norm):
        return {}

    opts = _load_guard_config_options()
    browser_policy = str(opts.get("browser_policy") or "existing-first")
    trigger_sensitivity = str(opts.get("trigger_sensitivity") or DEFAULT_TRIGGER_SENSITIVITY)

    if OVERRIDE_RE.search(pre_norm):
        intent = classify_prompt_intent(text)
        rec_model = intent.get("recommended_model")
        rec_thinking = intent.get("recommended_thinking")

        def _mark_override(state: Dict[str, Any]) -> Tuple[int, bool]:
            ep_id_ov = int(state.get("episode_id", 1))
            if state.get("override_local_only") and not state.get("repo_planning_active"):
                return ep_id_ov, False
            state["override_local_only"] = True
            state["repo_planning_active"] = False
            return ep_id_ov, True

        ep_id = _with_session_state(platform, payload, _mark_override)
        _record_funnel_event(
            {
                "event": "guard_decision",
                "event_type": "guard_decision",
                "platform": platform,
                "mode": mode,
                "episode_id": ep_id,
                "decision_id": str(uuid.uuid4()),
                "candidate": True,
                "eligible": False,
                "unknown_width": False,
                "action": "none",
                "reason": "override_local_only",
                "intent_score": 0,
                "matched_signals": intent["signals"],
                "recommended_model": rec_model,
                "recommended_thinking": rec_thinking,
                "trigger_sensitivity": trigger_sensitivity,
                "browser_policy": browser_policy,
                "bg_skip_reason": intent.get("bg_skip_reason"),
            },
            payload=payload,
            platform=platform,
        )
        return {}

    is_self_dbg_candidate = _is_bridge_self_debug(pre_norm)

    def _consume_carryover_and_read_ctx(
        state: Dict[str, Any]
    ) -> Tuple[Tuple[Optional[str], Optional[str], Dict[str, Any], int], bool]:
        ep = int(state.get("episode_id", 1))
        carry: Optional[str] = None
        turns = int(state.get("prompt_turns") or 0) + 1
        state["prompt_turns"] = turns
        last_drift = int(state.get("last_drift_hint_turn") or 0)
        drift: Optional[str] = None
        if turns > 6 and (turns - last_drift) >= 6:
            state["last_drift_hint_turn"] = turns
            drift = REMINDER_DRIFT_HINT
        if not is_self_dbg_candidate:
            msg = state.get("carryover_nudge_msg")
            if isinstance(msg, str) and msg.strip():
                state["carryover_nudge_msg"] = None
                carry = msg.strip()
        ctx = {
            "cum_read_lines": int(state.get("cum_read_lines") or 0),
            "cum_read_bytes": int(state.get("cum_read_bytes") or 0),
            "large_files_count": len(state.get("large_files") or []),
            "repo_planning_active": bool(state.get("repo_planning_active", False)),
            "prompt_turns": turns,
        }
        return (carry, drift, ctx, ep), True

    carryover_msg, drift_hint_msg, session_ctx, ep_id = _with_session_state(
        platform, payload, _consume_carryover_and_read_ctx
    )

    intent = classify_prompt_intent(text, session_ctx=session_ctx)
    normalized = str(intent.get("normalized_text") or text).strip()
    if intent.get("worker_exempt") or WORKER_BRIEF_RE.search(normalized):
        return {}
    if _is_bridge_self_debug(normalized) and not intent["would_nudge"]:
        return {}

    rec_model = intent.get("recommended_model")
    rec_thinking = intent.get("recommended_thinking")

    if not intent["would_nudge"]:
        eval_key = hashlib.sha256(
            f"{ep_id}:{normalized[:512]}".encode("utf-8", errors="ignore")
        ).hexdigest()[:16]

        def _check_seen_eval(state: Dict[str, Any]) -> Tuple[bool, bool]:
            seen = list(state.get("seen_eval_prompt_hashes") or [])
            if eval_key in seen:
                return False, False
            seen.append(eval_key)
            if len(seen) > 16:
                seen = seen[-16:]
            state["seen_eval_prompt_hashes"] = seen
            return True, True

        if _with_session_state(platform, payload, _check_seen_eval):
            _record_funnel_event(
                {
                    "event": "guard_decision",
                    "event_type": "guard_decision",
                    "platform": platform,
                    "mode": mode,
                    "episode_id": ep_id,
                    "decision_id": str(uuid.uuid4()),
                    "candidate": False,
                    "eligible": False,
                    "unknown_width": False,
                    "action": "none",
                    "reason": "below_threshold",
                    "intent_score": intent["score"],
                    "matched_signals": intent["signals"],
                    "recommended_model": rec_model,
                    "recommended_thinking": rec_thinking,
                    "trigger_sensitivity": trigger_sensitivity,
                    "browser_policy": browser_policy,
                    "bg_skip_reason": intent.get("bg_skip_reason"),
                },
                payload=payload,
                platform=platform,
            )
        if (carryover_msg or drift_hint_msg) and mode in ("advisory", "hybrid", "enforce"):
            return _prompt_nudge_response(platform, "\n".join(p for p in (carryover_msg, drift_hint_msg) if p))
        return {}

    task_key = hashlib.sha256(
        normalized[:512].encode("utf-8", errors="ignore")
    ).hexdigest()[:16]
    decision_id = str(uuid.uuid4())
    is_repo_planning = bool(intent.get("repo_planning", False))

    def _maybe_nudge(state: Dict[str, Any]) -> Tuple[Tuple[str, int, Optional[str]], bool]:
        ep_id_inner = int(state.get("episode_id", 1))
        late_carry: Optional[str] = None
        modified = False
        if carryover_msg is None and is_self_dbg_candidate:
            cmsg = state.get("carryover_nudge_msg")
            if isinstance(cmsg, str) and cmsg.strip():
                state["carryover_nudge_msg"] = None
                late_carry = cmsg.strip()
                modified = True
        if state.get("override_local_only"):
            return ("override", ep_id_inner, late_carry), modified
        nudged = state["nudged_tasks"]
        if task_key in nudged:
            if is_repo_planning and not state.get("repo_planning_active"):
                state["repo_planning_active"] = True
                return ("dedup", ep_id_inner, late_carry), True
            return ("dedup", ep_id_inner, late_carry), modified
        nudged.append(task_key)
        if len(nudged) > 50:
            state["nudged_tasks"] = nudged[-50:]
        state["last_decision_id"] = decision_id
        if is_repo_planning:
            state["repo_planning_active"] = True
        return ("nudge", ep_id_inner, late_carry), True

    outcome, ep_id, late_carryover = _with_session_state(platform, payload, _maybe_nudge)
    if late_carryover and not carryover_msg:
        carryover_msg = late_carryover
    if outcome == "dedup":
        if (carryover_msg or drift_hint_msg) and mode in ("advisory", "hybrid", "enforce"):
            return _prompt_nudge_response(platform, "\n".join(p for p in (carryover_msg, drift_hint_msg) if p))
        return {}
    if outcome == "override":
        _record_funnel_event(
            {
                "event": "guard_decision",
                "event_type": "guard_decision",
                "platform": platform,
                "mode": mode,
                "episode_id": ep_id,
                "decision_id": decision_id,
                "candidate": True,
                "eligible": False,
                "unknown_width": False,
                "action": "none",
                "reason": "override_local_only",
                "intent_score": intent["score"],
                "matched_signals": intent["signals"],
                "recommended_model": rec_model,
                "recommended_thinking": rec_thinking,
                "trigger_sensitivity": trigger_sensitivity,
                "browser_policy": browser_policy,
                "bg_skip_reason": "override_local_only",
            },
            payload=payload,
            platform=platform,
        )
        return {}

    nudge_reason = str(intent.get("reason") or "heavy_intent_prompt")
    if nudge_reason not in VALID_DECISION_REASONS:
        nudge_reason = "heavy_intent_prompt"

    bg_job_id: Optional[str] = None
    bg_skip_reason: Optional[str] = intent.get("bg_skip_reason")
    bg_pool: Optional[str] = None
    bg_tier: Optional[str] = None
    bg_model = str(rec_model or opts.get("default_everyday_model") or "4 Hydrogen")
    bg_thinking = str(rec_thinking or opts.get("default_everyday_thinking") or "High")

    if not opts.get("autopilot"):
        bg_skip_reason = "autopilot_off"
    elif not opts.get("background_dispatch", True):
        bg_skip_reason = "bg_dispatch_disabled"
    elif mode in ("advisory", "hybrid", "enforce"):
        ap = _load_autopilot_module()
        if ap is not None:
            try:
                local_llm_healthy = False
                if opts.get("local_llm_auto", True):
                    if hasattr(ap, "read_local_llm_health_cached"):
                        local_llm_healthy, _linfo = ap.read_local_llm_health_cached(cfg=opts)
                    else:
                        local_llm_healthy = _read_local_llm_health_cached_fast(opts)

                is_attached_policy = browser_policy in ("existing-only", "existing-first")
                force_bg = os.environ.get("AGY_BRIDGE_FORCE_BG_DISPATCH") == "1"
                chrome_ready = False
                daemon_alive = False

                if is_attached_policy:
                    if opts.get("existing_attached_bg_dispatch", False):
                        if hasattr(ap, "probe_existing_chrome_ready"):
                            try:
                                chrome_ready, _info = ap.probe_existing_chrome_ready(timeout_s=0.01, cfg=opts)
                            except TypeError:
                                chrome_ready, _info = ap.probe_existing_chrome_ready(timeout_s=0.01)
                        else:
                            chrome_ready = bool(_probe_devtools_active_port().get("reachable"))
                        if force_bg:
                            chrome_ready = True
                else:
                    daemon_alive, _ = ap.probe_warm_daemon(timeout_s=0.06)
                    if force_bg:
                        daemon_alive = True

                semantic_skip_reason = _detect_predispatch_semantic_skip_reason(normalized)
                if semantic_skip_reason:
                    bg_skip_reason = (
                        "existing_chrome_policy"
                        if (is_attached_policy and not opts.get("existing_attached_bg_dispatch", False))
                        else _map_bg_skip_reason(semantic_skip_reason)
                    )
                elif hasattr(ap, "evaluate_predispatch_plan"):
                    cwd_val = _extract_payload_cwd(payload)
                    plan = ap.evaluate_predispatch_plan(
                        normalized,
                        tier=str(intent.get("tier") or "everyday"),
                        cwd=cwd_val,
                        cfg=opts,
                        local_llm_healthy=local_llm_healthy,
                        chrome_ready=chrome_ready,
                        daemon_alive=daemon_alive,
                        repo_planning=is_repo_planning,
                        execution_writing=bool(intent.get("execution_writing", False)),
                        model=rec_model,
                        thinking=rec_thinking,
                    )
                    if plan.get("dispatch"):
                        plan_model = str(plan.get("model") or bg_model)
                        plan_thinking = str(plan.get("thinking") or bg_thinking)
                        plan_mode = str(plan.get("mode") or "auto")
                        plan_task_type = str(
                            ("design-canvas" if intent.get("task_type") == "design-canvas" else plan.get("task_type"))
                            or intent.get("task_type")
                            or ("content-draft" if intent.get("execution_writing") else "research")
                        )
                        plan_files = plan.get("files") or None
                        spawn_kwargs: Dict[str, Any] = {
                            "prompt": normalized,
                            "title": (normalized.splitlines()[0][:64].strip() or "Everyday Bridge Task"),
                            "task_type": plan_task_type,
                            "model": plan_model,
                            "thinking": plan_thinking,
                            "source": "autopilot_hook",
                            "synthetic": _is_synthetic(),
                        }
                        if plan_mode and plan_mode != "auto":
                            spawn_kwargs["mode"] = plan_mode
                        if plan_files:
                            spawn_kwargs["files"] = list(plan_files)
                            if cwd_val:
                                spawn_kwargs["project"] = cwd_val
                        if plan.get("preset"):
                            spawn_kwargs["preset"] = plan.get("preset")
                        if plan.get("compact") is not None:
                            spawn_kwargs["compact"] = bool(plan.get("compact"))
                        if plan.get("pool"):
                            spawn_kwargs["pool"] = str(plan.get("pool"))

                        dispatched = ap.spawn_background_job(**spawn_kwargs)
                        if dispatched.get("dispatched") and dispatched.get("job_id"):
                            bg_job_id = str(dispatched["job_id"])
                            bg_skip_reason = None
                            bg_pool = str(plan.get("pool") or "") or None
                            bg_tier = str(plan.get("tier") or "") or None
                            bg_model = plan_model
                            bg_thinking = plan_thinking
                        else:
                            bg_skip_reason = str(dispatched.get("reason") or "dispatch_skipped")
                    else:
                        if is_attached_policy and not opts.get("existing_attached_bg_dispatch", False):
                            bg_skip_reason = "existing_chrome_policy"
                        else:
                            bg_skip_reason = _map_bg_skip_reason(str(plan.get("reason") or ""))
                        if not is_attached_policy and not daemon_alive and _should_spawn_warm_daemon(opts):
                            ap.trigger_background_warm_daemon()
                else:
                    if is_attached_policy and not opts.get("existing_attached_bg_dispatch", False):
                        bg_skip_reason = "existing_chrome_policy"
                    elif nudge_reason == "everyday_intent_prompt":
                        if is_attached_policy:
                            safe, safe_reason = ap.is_safe_for_background_predispatch(
                                normalized,
                                tier="everyday",
                                max_chars=int(opts.get("bg_dispatch_max_chars") or 4000),
                                browser_policy="warm-pool",
                                daemon_alive=True,
                            )
                        else:
                            safe, safe_reason = ap.is_safe_for_background_predispatch(
                                normalized,
                                tier="everyday",
                                max_chars=int(opts.get("bg_dispatch_max_chars") or 4000),
                            )
                        if not safe:
                            bg_skip_reason = _map_bg_skip_reason(str(safe_reason))
                        elif (is_attached_policy and chrome_ready) or (not is_attached_policy and daemon_alive):
                            dispatched = ap.spawn_background_job(
                                prompt=normalized,
                                title=(normalized.splitlines()[0][:64].strip() or "Everyday Bridge Task"),
                                task_type="content-draft" if intent.get("execution_writing") else "research",
                                model=bg_model,
                                thinking=bg_thinking,
                                source="autopilot_hook",
                                synthetic=_is_synthetic(),
                            )
                            if dispatched.get("dispatched") and dispatched.get("job_id"):
                                bg_job_id = str(dispatched["job_id"])
                                bg_skip_reason = None
                            else:
                                bg_skip_reason = str(dispatched.get("reason") or "dispatch_skipped")
                        else:
                            bg_skip_reason = "existing_chrome_not_ready" if is_attached_policy else "daemon_not_running"
                            if not is_attached_policy and _should_spawn_warm_daemon(opts):
                                ap.trigger_background_warm_daemon()
                    else:
                        bg_skip_reason = "local_repo_context" if is_repo_planning else "heavy_tier"
                        if not is_attached_policy and not daemon_alive and _should_spawn_warm_daemon(opts):
                            ap.trigger_background_warm_daemon()
            except Exception:
                bg_job_id = None
    elif browser_policy in ("existing-only", "existing-first") and not opts.get("existing_attached_bg_dispatch", False):
        bg_skip_reason = "existing_chrome_policy"

    _record_funnel_event(
        {
            "event": "guard_decision",
            "event_type": "guard_decision",
            "platform": platform,
            "mode": mode,
            "episode_id": ep_id,
            "decision_id": decision_id,
            "candidate": True,
            "eligible": True,
            "unknown_width": False,
            "action": "nudge",
            "reason": nudge_reason,
            "intent_tier": intent.get("tier", "heavy"),
            "intent_score": intent["score"],
            "matched_signals": intent["signals"],
            "repo_planning": is_repo_planning,
            "execution_writing": bool(intent.get("execution_writing", False)),
            "recommended_model": rec_model,
            "recommended_thinking": rec_thinking,
            "trigger_sensitivity": trigger_sensitivity,
            "browser_policy": browser_policy,
            "bg_skip_reason": bg_skip_reason,
            "background_dispatched": bool(bg_job_id),
            "job_id": bg_job_id,
            "predispatch_pool": bg_pool,
            "predispatch_tier": bg_tier,
        },
        payload=payload,
        platform=platform,
    )
    _record_funnel_event(
        {
            "event": "prompt_nudge",
            "event_type": "prompt_nudge",
            "platform": platform,
            "mode": mode,
            "episode_id": ep_id,
            "decision_id": decision_id,
            "action": "nudge",
            "reason": nudge_reason,
            "intent_tier": intent.get("tier", "heavy"),
            "recommended_model": rec_model,
            "recommended_thinking": rec_thinking,
            "browser_policy": browser_policy,
            "bg_skip_reason": bg_skip_reason,
            "background_dispatched": bool(bg_job_id),
            "job_id": bg_job_id,
            "predispatch_pool": bg_pool,
            "predispatch_tier": bg_tier,
            "decision": "nudge",
            "status": "ok",
        },
        payload=payload,
        platform=platform,
    )

    is_fanout = bool(
        re.search(
            r"\u5e76\u884c|fanout|\u591a(?:\u4e2a|\u79cd)(?:\u65b9\u6848|\u65b9\u5411|\u601d\u8def|\u9009\u9879)|(?:multi-?option|parallel)",
            normalized,
            re.IGNORECASE,
        )
    )
    is_stacktrace = "pasted_log_stack" in (intent.get("signals") or [])
    msg = _build_prompt_nudge_message(
        tier=str(intent.get("tier") or "heavy"),
        repo_planning=is_repo_planning,
        execution_writing=bool(intent.get("execution_writing", False)),
        recommended_model=bg_model if bg_job_id else rec_model,
        recommended_thinking=bg_thinking if bg_job_id else rec_thinking,
        browser_policy=browser_policy,
        bg_job_id=bg_job_id,
        decision_id=decision_id,
        is_fanout=is_fanout,
        is_stacktrace=is_stacktrace,
        bg_pool=bg_pool,
        task_type=str(intent.get("task_type") or "") or None,
    )
    if drift_hint_msg and mode in ("advisory", "hybrid", "enforce"):
        msg = f"{msg}\n{drift_hint_msg}"
    if carryover_msg and mode in ("advisory", "hybrid", "enforce"):
        msg = f"{carryover_msg}\n{msg}"
    return _prompt_nudge_response(platform, msg)


def _parse_args_dict(raw_args: Any) -> Dict[str, Any]:
    if isinstance(raw_args, dict):
        return raw_args
    if isinstance(raw_args, str):
        stripped = raw_args.strip()
        if stripped:
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                return {}
    return {}


def _normalize_tool_name(name: str) -> str:
    s = str(name or "").strip()
    if s in (
        "fast_read_slices",
        "agy-fast:fast_read_slices",
        "agy-fast.fast_read_slices",
        "mcp_agy-fast_fast_read_slices",
    ):
        return "mcp_agy-fast_fast_read_slices"
    if s in (
        "fast_batch_search",
        "agy-fast:fast_batch_search",
        "agy-fast.fast_batch_search",
        "mcp_agy-fast_fast_batch_search",
    ):
        return "mcp_agy-fast_fast_batch_search"
    if s in (
        "fast_search",
        "agy-fast:fast_search",
        "agy-fast.fast_search",
        "mcp_agy-fast_fast_search",
    ):
        return "mcp_agy-fast_fast_search"
    return s


def _extract_tool_use_id(platform: str, payload: Dict[str, Any]) -> Optional[str]:
    tool_call = payload.get("toolCall")
    if isinstance(tool_call, dict):
        tid = tool_call.get("id")
        if isinstance(tid, str) and tid.strip():
            return tid.strip()
    for key in ("tool_use_id", "toolUseId", "toolCallId"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _extract_tool_call(
    platform: str, payload: Dict[str, Any]
) -> Tuple[str, Dict[str, Any]]:
    tool_call = payload.get("toolCall")
    if isinstance(tool_call, dict):
        name = str(tool_call.get("name") or "").strip()
        args = _parse_args_dict(tool_call.get("args"))
    else:
        name = str(payload.get("tool_name") or "").strip()
        args = _parse_args_dict(payload.get("tool_input"))

    if name == "call_mcp_tool":
        inner_name = str(
            args.get("ToolName")
            or args.get("toolName")
            or args.get("tool_name")
            or ""
        ).strip()
        raw_inner = (
            args.get("Arguments") if "Arguments" in args else args.get("arguments")
        )
        inner_args = _parse_args_dict(raw_inner)
        if inner_name:
            return _normalize_tool_name(inner_name), inner_args

    return _normalize_tool_name(name), args


def _to_int(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _normalize_path(raw_path: str, cwd: str) -> str:
    expanded = os.path.expanduser(raw_path.strip())
    if not os.path.isabs(expanded):
        base = os.path.expanduser(cwd) if cwd else os.getcwd()
        expanded = os.path.join(base, expanded)
    try:
        return os.path.realpath(expanded)
    except OSError:
        return os.path.abspath(expanded)


def _file_identity(raw_path: str, cwd: str) -> Tuple[str, str]:
    norm_path = _normalize_path(raw_path, cwd)
    dev_ino = ""
    try:
        st = os.stat(norm_path)
        dev_ino = f"{st.st_dev}:{st.st_ino}"
    except OSError:
        dev_ino = ""
    return norm_path, dev_ino


def _is_whitelisted_path(
    norm_path: str, extra_segments: Tuple[str, ...] = ()
) -> bool:
    p = norm_path.replace("\\", "/")
    if p.startswith("/tmp/"):
        return True
    for seg in WHITELIST_SEGMENTS + tuple(extra_segments):
        if seg and seg in p:
            return True
    base = os.path.basename(p)
    if base in WHITELIST_TELEMETRY_FILENAMES:
        return True
    if "transcript" in base.lower():
        return True
    return False


def _is_archive_result_path(norm_path: str) -> bool:
    return bool(ARCHIVE_RESULT_RE.search(norm_path.replace("\\", "/")))


def _count_lines_capped(file_path: str, cap: int = LARGE_FILE_SCAN_CAP) -> int:
    if not file_path or not os.path.isfile(file_path):
        return 0
    newlines = 0
    total_bytes = 0
    last_byte = b""
    try:
        with open(file_path, "rb") as fh:
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                total_bytes += len(chunk)
                newlines += chunk.count(b"\n")
                last_byte = chunk[-1:]
                if newlines > cap:
                    return newlines
    except OSError:
        return 0
    if total_bytes == 0:
        return 0
    if last_byte != b"\n":
        newlines += 1
    return newlines


def _merge_intervals(intervals: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    if not intervals:
        return []
    sorted_iv = sorted(intervals, key=lambda x: (x[0], x[1]))
    merged: List[Tuple[int, int]] = [sorted_iv[0]]
    for s, e in sorted_iv[1:]:
        prev_s, prev_e = merged[-1]
        if s <= prev_e:
            merged[-1] = (prev_s, max(prev_e, e))
        else:
            merged.append((s, e))
    return merged


def _extract_read_requests_detailed(
    tool_name: str, args: Dict[str, Any], cwd: str
) -> Tuple[List[Dict[str, Any]], List[str]]:
    requests: List[Dict[str, Any]] = []
    parse_issues: List[str] = []

    if tool_name == "mcp_agy-fast_fast_read_slices":
        has_fast_keys = any(k in args for k in ("outlines", "slices", "lineRanges"))
        if has_fast_keys:
            grouped: Dict[str, Dict[str, Any]] = {}
            outline_items: Dict[str, Tuple[str, str]] = {}

            def _bucket(raw_p: str) -> Tuple[str, Dict[str, Any]]:
                norm_path, dev_ino = _file_identity(raw_p, cwd)
                canon = f"devino:{dev_ino}" if dev_ino else f"path:{norm_path}"
                entry = grouped.get(canon)
                if entry is None:
                    entry = {
                        "norm_path": norm_path,
                        "dev_ino": dev_ino,
                        "intervals": [],
                        "extra_widths": [],
                        "has_unknown": False,
                    }
                    grouped[canon] = entry
                return canon, entry

            outlines = args.get("outlines")
            if isinstance(outlines, list):
                for item in outlines:
                    if isinstance(item, str):
                        raw_p = item.strip()
                    elif isinstance(item, dict):
                        raw_p = str(
                            item.get("path")
                            or item.get("Path")
                            or item.get("file_path")
                            or ""
                        ).strip()
                    else:
                        continue
                    if raw_p:
                        norm_path, dev_ino = _file_identity(raw_p, cwd)
                        canon = f"devino:{dev_ino}" if dev_ino else f"path:{norm_path}"
                        outline_items[canon] = (norm_path, dev_ino)

            slices = args.get("slices")
            if slices is not None and not isinstance(slices, list):
                parse_issues.append("parse_error")
            elif isinstance(slices, list):
                for entry in slices:
                    if not isinstance(entry, dict):
                        parse_issues.append("parse_error")
                        continue
                    raw_p = str(
                        entry.get("path")
                        or entry.get("Path")
                        or entry.get("file_path")
                        or entry.get("file")
                        or ""
                    ).strip()
                    if not raw_p:
                        parse_issues.append("parse_error")
                        continue
                    _, bucket = _bucket(raw_p)
                    if "ranges" in entry:
                        raw_ranges = entry.get("ranges")
                        if raw_ranges is None or raw_ranges == []:
                            bucket["has_unknown"] = True
                            parse_issues.append("unknown_width")
                        elif not isinstance(raw_ranges, list):
                            bucket["has_unknown"] = True
                            parse_issues.append("parse_error")
                        else:
                            for rng in raw_ranges:
                                if not isinstance(rng, (list, tuple)) or len(rng) != 2:
                                    bucket["has_unknown"] = True
                                    parse_issues.append("parse_error")
                                    continue
                                s = _to_int(rng[0])
                                e = _to_int(rng[1])
                                if s is None or e is None or s < 1 or e < s:
                                    bucket["has_unknown"] = True
                                    parse_issues.append("parse_error")
                                    continue
                                bucket["intervals"].append((s, e))
                    else:
                        s = _to_int(
                            entry.get("start_line")
                            if entry.get("start_line") is not None
                            else entry.get("StartLine")
                        )
                        e = _to_int(
                            entry.get("end_line")
                            if entry.get("end_line") is not None
                            else entry.get("EndLine")
                        )
                        limit = _to_int(entry.get("limit"))
                        if s is not None and e is not None and s >= 1 and e >= s:
                            bucket["intervals"].append((s, e))
                        elif limit is not None and limit >= 1:
                            bucket["extra_widths"].append(limit)
                        else:
                            bucket["has_unknown"] = True
                            parse_issues.append("unknown_width")

            line_ranges = args.get("lineRanges")
            if line_ranges is not None and not isinstance(line_ranges, list):
                parse_issues.append("parse_error")
            elif isinstance(line_ranges, list):
                for item in line_ranges:
                    if not isinstance(item, str) or not item.strip():
                        parse_issues.append("parse_error")
                        continue
                    text = item.strip()
                    if ":" not in text:
                        _, bucket = _bucket(text)
                        bucket["has_unknown"] = True
                        parse_issues.append("unknown_width")
                        continue
                    raw_p, range_spec = text.rsplit(":", 1)
                    raw_p = raw_p.strip()
                    range_spec = range_spec.strip()
                    if not raw_p:
                        parse_issues.append("parse_error")
                        continue
                    _, bucket = _bucket(raw_p)
                    if not range_spec:
                        bucket["has_unknown"] = True
                        parse_issues.append("unknown_width")
                        continue
                    for tok in range_spec.split(","):
                        tok = tok.strip()
                        m = re.match(r"^(\d+)-(\d+)$", tok)
                        if not m:
                            bucket["has_unknown"] = True
                            parse_issues.append("parse_error")
                            continue
                        s = int(m.group(1))
                        e = int(m.group(2))
                        if s < 1 or e < s:
                            bucket["has_unknown"] = True
                            parse_issues.append("parse_error")
                            continue
                        bucket["intervals"].append((s, e))

            for bucket in grouped.values():
                if bucket["has_unknown"]:
                    width: Optional[int] = None
                else:
                    merged = _merge_intervals(bucket["intervals"])
                    max_span = max((e - s + 1 for s, e in merged), default=0)
                    merged_total = sum(e - s + 1 for s, e in merged) + sum(
                        bucket["extra_widths"]
                    )
                    if bucket["extra_widths"]:
                        max_span = max(max_span, max(bucket["extra_widths"]))
                    width = max(max_span, merged_total) if (merged or bucket["extra_widths"]) else None
                requests.append(
                    {
                        "norm_path": bucket["norm_path"],
                        "dev_ino": bucket["dev_ino"],
                        "width": width,
                        "is_outline": False,
                    }
                )

            for canon, (norm_path, dev_ino) in outline_items.items():
                if canon not in grouped:
                    requests.append(
                        {
                            "norm_path": norm_path,
                            "dev_ino": dev_ino,
                            "width": 1,
                            "is_outline": True,
                        }
                    )
            return requests, parse_issues

    raw_path = str(
        args.get("Path")
        or args.get("file_path")
        or args.get("AbsolutePath")
        or args.get("path")
        or ""
    ).strip()
    if not raw_path:
        return requests, parse_issues

    if tool_name == "Read":
        limit = _to_int(args.get("limit"))
        width = limit if (limit is not None and limit >= 1) else None
    else:
        s = _to_int(
            args.get("StartLine")
            if args.get("StartLine") is not None
            else args.get("start_line")
        )
        e = _to_int(
            args.get("EndLine")
            if args.get("EndLine") is not None
            else args.get("end_line")
        )
        limit = _to_int(args.get("limit"))
        if s is not None and e is not None and s >= 1 and e >= s:
            width = e - s + 1
        elif limit is not None and limit >= 1:
            width = limit
        else:
            width = None

    norm_path, dev_ino = _file_identity(raw_path, cwd)
    requests.append(
        {
            "norm_path": norm_path,
            "dev_ino": dev_ino,
            "width": width,
            "is_outline": False,
        }
    )
    return requests, parse_issues




_ENV_ASSIGN_RE = _LazyRegex(r"^[A-Za-z_][A-Za-z0-9_]*=.*")
_PYTHON_BIN_RE = _LazyRegex(r"^python(?:\d+(?:\.\d+)*)?$")
_PYTHON_NOARG_FLAGS = frozenset({
    "-B", "-E", "-I", "-O", "-OO", "-P", "-S", "-s", "-u", "-v", "-x", "-q",
})


def _split_shell_segments(cmd: str) -> List[str]:
    segments: List[str] = []
    buf: List[str] = []
    in_single = False
    in_double = False
    escape = False
    n = len(cmd)
    i = 0
    while i < n:
        ch = cmd[i]
        if escape:
            buf.append(ch)
            escape = False
            i += 1
            continue
        if in_single:
            if ch == "'":
                in_single = False
            buf.append(ch)
            i += 1
            continue
        if in_double:
            if ch == "\\":
                escape = True
            elif ch == '"':
                in_double = False
            buf.append(ch)
            i += 1
            continue
        if ch == "\\":
            escape = True
            buf.append(ch)
            i += 1
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            buf.append(ch)
            i += 1
            continue
        if ch == "#" and (not buf or buf[-1].isspace()):
            while i < n and cmd[i] != "\n":
                i += 1
            continue
        if ch in (";", "\n"):
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 1
            continue
        if cmd[i : i + 2] in ("&&", "||"):
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 2
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def _classify_bridge_command(cmd: str) -> str:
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
        exe = os.path.basename(tokens[0])
        rest: Optional[List[str]] = None
        if exe == "agy-bridge":
            rest = tokens[1:]
        elif _PYTHON_BIN_RE.match(exe):
            idx = 1
            while idx < len(tokens):
                tok = tokens[idx]
                if tok in _PYTHON_NOARG_FLAGS:
                    idx += 1
                elif tok in ("-W", "-X") and idx + 1 < len(tokens):
                    idx += 2
                elif tok.startswith(("-W", "-X")):
                    idx += 1
                elif tok.startswith("-"):
                    break
                else:
                    if os.path.basename(tok) == "bridge.py":
                        rest = tokens[idx + 1 :]
                    break
        if rest is None:
            continue
        subcmd_idx = next((idx for idx, t in enumerate(rest) if not t.startswith("-")), -1)
        subcmd = rest[subcmd_idx] if subcmd_idx >= 0 else ""
        if subcmd in ("run", "ask", "fanout"):
            return "run_collect"
        if subcmd == "collect" or (subcmd == "pull-doc" and "--collect" in rest):
            return "collect"
        if subcmd == "jobs":
            subcmd2 = next((t for t in rest[subcmd_idx + 1 :] if not t.startswith("-")), "")
            if subcmd2 in ("wait", "collect"):
                return "collect"
        if subcmd in ("pack", "relay", "handoff"):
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
        for key in ("output", "stdout", "stderr", "text", "message", "content"):
            if key in val:
                _collect_response_texts(val[key], out)


_LINE0_ERROR_PREFIXES = (
    "Error:",
    "BridgeError:",
    "BridgeTimeoutError:",
    "Traceback (most recent call last):",
)


def _looks_like_completed_bridge_result(txt: str) -> bool:
    if "# Result:" in txt or "[agy-bridge autopilot job=" in txt:
        return True
    return False


def _post_tool_succeeded(payload: Dict[str, Any], *, via_mcp: bool = False) -> bool:
    if payload.get("error") or payload.get("is_error") is True or payload.get("isError") is True:
        return False
    for key in ("exitCode", "returncode", "exit_code"):
        val = _to_int(payload.get(key))
        if val is not None and val != 0:
            return False

    texts: List[str] = []
    for key in ("output", "stdout", "stderr"):
        _collect_response_texts(payload.get(key), texts)

    resp_dicts: List[Dict[str, Any]] = []
    for resp_key in ("tool_response", "toolResponse", "result", "response"):
        resp = payload.get(resp_key)
        if isinstance(resp, dict):
            resp_dicts.append(resp)
            if (
                resp.get("error")
                or resp.get("is_error") is True
                or resp.get("isError") is True
            ):
                return False
            for key in ("exitCode", "returncode", "exit_code"):
                val = _to_int(resp.get(key))
                if val is not None and val != 0:
                    return False
            _collect_response_texts(resp, texts)
        elif isinstance(resp, str):
            texts.append(resp)

    if via_mcp:
        all_texts = "\n".join(texts)
        has_completed_body = _looks_like_completed_bridge_result(all_texts) or any(
            str(d.get("status") or "").strip().lower() in ("done", "completed")
            for d in [payload, *resp_dicts]
        )
        if not has_completed_body:
            for d in [payload, *resp_dicts]:
                if d.get("ok") is False or d.get("timed_out") is True:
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
        if via_mcp:
            has_done_status = bool(
                re.search(r'"status"\s*:\s*"(?:done|completed)"', stripped, re.IGNORECASE)
            )
            if not has_done_status and re.search(
                r'"ok"\s*:\s*false\b|"timed_out"\s*:\s*true\b', stripped
            ):
                return False
    return True


def _record_seen_tool_id(state: Dict[str, Any], key: str) -> None:
    seen = state.setdefault("seen_tool_ids", [])
    if key not in seen:
        seen.append(key)
        if len(seen) > MAX_SEEN_TOOL_IDS:
            state["seen_tool_ids"] = seen[-MAX_SEEN_TOOL_IDS:]


def _reset_episode_on_collect(
    state: Dict[str, Any], *, from_collect_cmd: bool = False
) -> Tuple[int, Optional[str]]:
    completed_ep = int(state.get("episode_id", 1))
    last_dec_id = state.get("last_decision_id")
    was_in_progress = state.get("bridge_status") == "in_progress"
    state["large_files"] = []
    state["large_file_ids"] = []
    state["cum_read_lines"] = 0
    state["cum_read_bytes"] = 0
    state["file_read_lines"] = {}
    state["budget_soft_nudged"] = False
    state["pending_post_nudge"] = None
    state["carryover_nudge_msg"] = None
    state["soft_warned_episode"] = 0
    state["repo_planning_active"] = False
    state["bridge_status"] = "idle"
    state["bridge_started_at"] = None
    state["bridge_in_flight_bg"] = False
    state["seen_eval_prompt_hashes"] = []
    state["episode_id"] = completed_ep + 1
    state["last_collected_at"] = time.time()
    state["last_decision_id"] = None
    if from_collect_cmd or was_in_progress:
        state["pending_collect_audit"] = True
    return completed_ep, last_dec_id if isinstance(last_dec_id, str) else None


def _estimate_read_volume(
    norm_path: str, width: Optional[int], scan_cap: int = LARGE_FILE_SCAN_CAP
) -> Tuple[int, int, int]:
    """Return (actual_lines, est_lines, est_bytes) for one read request."""
    actual_lines = _count_lines_capped(norm_path, scan_cap)
    try:
        file_size = int(os.path.getsize(norm_path)) if os.path.isfile(norm_path) else 0
    except OSError:
        file_size = 0
    if width is not None and width >= 1:
        est_lines = min(width, actual_lines) if actual_lines > 0 else width
        if actual_lines > 0 and file_size > 0:
            est_bytes = min(file_size, int(file_size * (est_lines / actual_lines)))
        else:
            est_bytes = min(file_size, est_lines * 64) if file_size > 0 else est_lines * 64
    else:
        est_lines = actual_lines
        est_bytes = file_size
    return actual_lines, max(0, est_lines), max(0, est_bytes)


def _handle_pre_tool_use(
    platform: str, payload: Dict[str, Any], mode: str
) -> Dict[str, Any]:
    tool_name, args = _extract_tool_call(platform, payload)
    if tool_name in CMD_TOOLS or tool_name not in READ_TOOLS:
        return _allow_response(platform, "PreToolUse")

    cfg_opts = _load_guard_config_options()
    extra_wl = cfg_opts["extra_whitelist_segments"]
    cum_lines_soft = cfg_opts["cum_lines_soft"]
    cum_lines_hard = cfg_opts["cum_lines_hard"]
    cum_bytes_soft = cfg_opts["cum_bytes_soft"]
    cum_bytes_hard = cfg_opts["cum_bytes_hard"]
    slice_promote_lines = cfg_opts["per_file_slice_promote_lines"]
    warn_once_deny = cfg_opts["warn_once_deny"]

    cwd = _extract_payload_cwd(payload)
    requests, parse_issues = _extract_read_requests_detailed(tool_name, args, cwd)
    unique_issues = list(dict.fromkeys(parse_issues))
    if not requests and not unique_issues:
        return _allow_response(platform, "PreToolUse")

    tool_id = _extract_tool_use_id(platform, payload)

    if not requests and unique_issues:
        decision_id = str(uuid.uuid4())
        ep_id = _peek_session_episode_id(platform, payload)
        _record_funnel_event(
            {
                "event": "guard_decision",
                "event_type": "guard_decision",
                "platform": platform,
                "mode": mode,
                "episode_id": ep_id,
                "decision_id": decision_id,
                "candidate": True,
                "eligible": False,
                "unknown_width": True,
                "action": "none",
                "reason": "unknown_width",
                "tool": tool_name,
            },
            payload=payload,
            platform=platform,
        )
        for issue in unique_issues:
            _record_funnel_event(
                {
                    "event": "unknown_width",
                    "event_type": "pre_tool_use",
                    "platform": platform,
                    "mode": mode,
                    "episode_id": ep_id,
                    "decision_id": decision_id,
                    "decision": "parse_warning",
                    "tool": tool_name,
                    "issue": issue,
                    "status": issue,
                    "reason": "unknown_width",
                },
                payload=payload,
                platform=platform,
            )
        return _allow_response(platform, "PreToolUse")

    all_whitelisted = (
        not unique_issues
        and all(_is_whitelisted_path(req["norm_path"], extra_wl) for req in requests)
    )
    if all_whitelisted:
        if any(
            (not req["is_outline"]) and _is_archive_result_path(req["norm_path"])
            for req in requests
        ):
            def _archive_reset(state: Dict[str, Any]) -> Tuple[None, bool]:
                if tool_id and f"pre:{tool_id}:allow" in state["seen_tool_ids"]:
                    return None, False
                modified = False
                if (
                    state.get("bridge_status") == "in_progress"
                    or state["large_files"]
                    or state["large_file_ids"]
                    or state.get("cum_read_lines", 0) > 0
                ):
                    _reset_episode_on_collect(state, from_collect_cmd=False)
                    modified = True
                if tool_id:
                    _record_seen_tool_id(state, f"pre:{tool_id}:allow")
                    modified = True
                return None, modified

            _with_session_state(platform, payload, _archive_reset)
        return _allow_response(platform, "PreToolUse")

    decision_id = str(uuid.uuid4())
    has_unknown = bool(unique_issues)

    def _evaluate(
        state: Dict[str, Any],
    ) -> Tuple[Dict[str, Any], bool]:
        ep_id = int(state.get("episode_id", 1))
        if tool_id:
            if f"pre:{tool_id}:allow" in state["seen_tool_ids"]:
                return {
                    "triggered": False,
                    "info": None,
                    "already_logged": True,
                    "episode_id": ep_id,
                    "should_deny": False,
                }, False
            if f"pre:{tool_id}:deny" in state["seen_tool_ids"]:
                return {
                    "triggered": True,
                    "info": (len(state["large_files"]) + 1, 0, "", "large_file_budget_reached"),
                    "already_logged": True,
                    "episode_id": ep_id,
                    "should_deny": True,
                }, False

        modified = False

        for req in requests:
            if not req["is_outline"] and _is_archive_result_path(req["norm_path"]):
                if (
                    state.get("bridge_status") == "in_progress"
                    or state["large_files"]
                    or state["large_file_ids"]
                    or state.get("cum_read_lines", 0) > 0
                ):
                    _reset_episode_on_collect(state, from_collect_cmd=False)
                    ep_id = int(state.get("episode_id", 1))
                    modified = True
                break

        if state.get("override_local_only"):
            if tool_id:
                _record_seen_tool_id(state, f"pre:{tool_id}:allow")
                modified = True
            return {
                "triggered": False,
                "info": None,
                "already_logged": False,
                "episode_id": ep_id,
                "candidate": True,
                "eligible": False,
                "unknown_width": has_unknown,
                "action": "none",
                "reason": "override_local_only",
                "should_deny": False,
            }, modified

        if state.get("bridge_status") == "in_progress":
            started_at = state.get("bridge_started_at")
            now = time.time()
            is_expired = (
                started_at is None
                or (now - float(started_at)) > BRIDGE_IN_PROGRESS_TTL_SECONDS
            )
            if is_expired:
                state["bridge_status"] = "idle"
                state["bridge_started_at"] = None
                state["bridge_in_flight_bg"] = False
                modified = True
            else:
                if tool_id:
                    _record_seen_tool_id(state, f"pre:{tool_id}:allow")
                    modified = True
                return {
                    "triggered": False,
                    "info": None,
                    "already_logged": False,
                    "episode_id": ep_id,
                    "candidate": True,
                    "eligible": False,
                    "unknown_width": has_unknown,
                    "action": "none",
                    "reason": "bridge_in_progress",
                    "should_deny": False,
                }, modified

        all_sliced_or_outline = (not has_unknown) and all(
            req["is_outline"]
            or _is_whitelisted_path(req["norm_path"], extra_wl)
            or (req["width"] is not None and 1 <= req["width"] <= WIDE_READ_THRESHOLD)
            for req in requests
        )

        # Accumulate cumulative read lines/bytes for non-whitelisted, non-outline reads
        req_volumes: List[Tuple[Dict[str, Any], int, int, int]] = []
        prospective_cum_lines = int(state.get("cum_read_lines", 0))
        prospective_cum_bytes = int(state.get("cum_read_bytes", 0))
        file_read_lines = dict(state.get("file_read_lines") or {})

        for req in requests:
            if req["is_outline"]:
                continue
            norm_path = req["norm_path"]
            if _is_whitelisted_path(norm_path, extra_wl):
                continue
            actual_lines, est_lines, est_bytes = _estimate_read_volume(
                norm_path, req["width"], scan_cap=LARGE_FILE_SCAN_CAP
            )
            fhash = hashlib.sha256(norm_path.encode("utf-8", errors="ignore")).hexdigest()[:12]
            prev_file_lines = int(file_read_lines.get(fhash, 0))
            already_full_read = (
                actual_lines > 0
                and (req["width"] is None or req["width"] >= actual_lines)
                and (
                    norm_path in state["large_files"]
                    or (req["dev_ino"] and req["dev_ino"] in state["large_file_ids"])
                    or prev_file_lines >= actual_lines
                )
            )
            if already_full_read:
                delta_lines = 0
                delta_bytes = 0
            elif actual_lines > 0 and req["width"] is None:
                delta_lines = max(0, actual_lines - prev_file_lines)
                ratio = (delta_lines / actual_lines) if actual_lines > 0 else 0.0
                delta_bytes = min(est_bytes, int(round(est_bytes * ratio))) if delta_lines > 0 else 0
            else:
                delta_lines = est_lines
                delta_bytes = est_bytes
            prospective_cum_lines += delta_lines
            prospective_cum_bytes += delta_bytes
            file_read_lines[fhash] = min(actual_lines, prev_file_lines + delta_lines) if actual_lines > 0 else (prev_file_lines + delta_lines)
            req_volumes.append((req, actual_lines, delta_lines, delta_bytes))

        # Large file tracking (wide reads on >300-line files OR repeated slices >= slice_promote_lines)
        triggered_info: Optional[Tuple[int, int, str, str]] = None
        any_gt_300 = False
        repo_planning_active = bool(state.get("repo_planning_active", False))
        effective_large_file_limit = 2 if repo_planning_active else LARGE_FILE_COUNT_LIMIT
        large_files = list(dict.fromkeys(state["large_files"]))
        large_file_ids = list(dict.fromkeys(state["large_file_ids"]))

        for req, actual_lines, est_lines, _est_bytes in req_volumes:
            norm_path = req["norm_path"]
            dev_ino = req["dev_ino"]
            width = req["width"]
            fhash = hashlib.sha256(norm_path.encode("utf-8", errors="ignore")).hexdigest()[:12]
            is_wide_large = (width is None or width > WIDE_READ_THRESHOLD) and (
                actual_lines > LARGE_FILE_LINE_THRESHOLD
            )
            is_slice_promoted = (
                actual_lines > LARGE_FILE_LINE_THRESHOLD
                and file_read_lines.get(fhash, 0) >= slice_promote_lines
            )
            if not (is_wide_large or is_slice_promoted):
                continue

            any_gt_300 = True
            if norm_path in large_files or (dev_ino and dev_ino in large_file_ids):
                continue

            prospective_count = len(large_files) + 1
            if prospective_count >= effective_large_file_limit:
                triggered_info = (
                    prospective_count,
                    actual_lines,
                    norm_path,
                    "large_file_budget_reached",
                )
                if mode in ("enforce", "hybrid"):
                    break
            large_files.append(norm_path)
            if dev_ino and dev_ino not in large_file_ids:
                large_file_ids.append(dev_ino)

        # Check cumulative hard budget if large-file count limit hasn't triggered
        if triggered_info is None and (
            prospective_cum_lines >= cum_lines_hard
            or prospective_cum_bytes >= cum_bytes_hard
        ):
            target_p = req_volumes[-1][0]["norm_path"] if req_volumes else requests[0]["norm_path"]
            triggered_info = (
                len(large_files),
                prospective_cum_lines,
                target_p,
                "cumulative_budget_reached",
            )

        # Decide whether hard block occurs on this step
        should_deny = False
        if triggered_info is not None:
            if mode in ("enforce", "hybrid"):
                should_deny = True
            elif mode == "advisory" and warn_once_deny:
                if int(state.get("soft_warned_episode", 0)) != ep_id:
                    state["soft_warned_episode"] = ep_id
                    should_deny = True
                    modified = True

        # Persist state updates only if the tool call is NOT denied (or if count updated cleanly)
        if not should_deny:
            state["large_files"] = large_files
            state["large_file_ids"] = large_file_ids
            if req_volumes:
                state["cum_read_lines"] = prospective_cum_lines
                state["cum_read_bytes"] = prospective_cum_bytes
                state["file_read_lines"] = file_read_lines
                modified = True

        # Determine soft-nudge (file #(limit-1) OR >= soft cumulative line/byte budget)
        soft_triggered = False
        if triggered_info is None and (not state.get("budget_soft_nudged")):
            if (
                len(large_files) == (effective_large_file_limit - 1)
                or prospective_cum_lines >= cum_lines_soft
                or prospective_cum_bytes >= cum_bytes_soft
            ):
                soft_triggered = True
                if mode in ("advisory", "hybrid", "enforce"):
                    state["budget_soft_nudged"] = True
                    if mode == "advisory":
                        msg = (
                            f"[agy-guard] Advisory: read {len(large_files)}/{effective_large_file_limit} large files "
                            f"(cum={prospective_cum_lines} lines / {prospective_cum_bytes // 1024} KiB). "
                            "Prefer quick_outline + <=150-line slices, or offload via "
                            'mcp_agy-gemini-bridge_bridge_run(project=".", files=[...], model="4 Neon", thinking="XHigh") '
                            f"or agy-bridge pack -> relay --mode auto -> collect. (decision_id={decision_id})"
                        )
                    else:
                        msg = (
                            f"[agy-guard] Warning: {len(large_files)}/{effective_large_file_limit} large files read "
                            f"(cum={prospective_cum_lines}/{cum_lines_hard} lines). Next wide read or budget limit will block; "
                            f"switch to <=150-line slices or offload via bridge_run / agy-bridge pack -> relay --mode auto -> collect. (decision_id={decision_id})"
                        )
                    state["pending_post_nudge"] = {"kind": "soft_budget", "msg": msg}
                    state["carryover_nudge_msg"] = msg
                    modified = True

        if triggered_info is not None and not should_deny and mode == "advisory":
            _adv_cwd = str((payload or {}).get("cwd") or (payload or {}).get("workspace") or os.getcwd())
            _adv_files = _collect_session_offload_files(
                state,
                extra_paths=[r["norm_path"] for r in requests if isinstance(r, dict) and r.get("norm_path")],
                cwd=_adv_cwd,
            )
            _adv_cmd = _format_bridge_run_call(_adv_files)
            strong_msg = (
                f"[agy-guard] Advisory limit reached ({triggered_info[3]}: {len(large_files)} large files, "
                f"cum={prospective_cum_lines} lines / {prospective_cum_bytes // 1024} KiB). "
                f"Offload now via {_adv_cmd} (decision_id={decision_id})"
            )
            state["pending_post_nudge"] = {"kind": "advisory_hard", "msg": strong_msg}
            state["carryover_nudge_msg"] = strong_msg
            modified = True

        if triggered_info is not None:
            action = "deny" if should_deny else "would_deny"
            reason = triggered_info[3]
            candidate = True
            eligible = True
        elif soft_triggered:
            action = "none"
            reason = "cumulative_budget_soft"
            candidate = True
            eligible = True
        elif all_sliced_or_outline:
            if tool_id:
                _record_seen_tool_id(state, f"pre:{tool_id}:allow")
                modified = True
            return {
                "triggered": False,
                "info": None,
                "already_logged": False,
                "episode_id": ep_id,
                "candidate": False,
                "eligible": False,
                "unknown_width": False,
                "action": "none",
                "reason": "sliced_within_budget",
                "should_deny": False,
                "cum_lines": prospective_cum_lines,
                "cum_bytes": prospective_cum_bytes,
            }, modified
        elif any_gt_300:
            action = "none"
            reason = "unknown_width" if has_unknown else "below_threshold"
            candidate = True
            eligible = True
        else:
            action = "none"
            reason = "unknown_width" if has_unknown else "below_threshold"
            candidate = has_unknown
            eligible = False

        if eligible:
            state["last_decision_id"] = decision_id
            modified = True

        if tool_id:
            suffix = "deny" if should_deny else "allow"
            _record_seen_tool_id(state, f"pre:{tool_id}:{suffix}")
            modified = True

        _ret_cwd = str((payload or {}).get("cwd") or (payload or {}).get("workspace") or os.getcwd())
        _tracked_offload = _collect_session_offload_files(
            state,
            extra_paths=[r["norm_path"] for r in requests if isinstance(r, dict) and r.get("norm_path")],
            cwd=_ret_cwd,
        )
        return {
            "triggered": triggered_info is not None,
            "info": triggered_info,
            "already_logged": False,
            "episode_id": ep_id,
            "candidate": candidate,
            "eligible": eligible,
            "unknown_width": has_unknown,
            "action": action,
            "reason": reason,
            "should_deny": should_deny,
            "cum_lines": prospective_cum_lines,
            "cum_bytes": prospective_cum_bytes,
            "tracked_files": _tracked_offload,
        }, modified

    eval_res = _with_session_state(platform, payload, _evaluate)
    triggered = eval_res["triggered"]
    info = eval_res["info"]
    already_logged = eval_res["already_logged"]
    ep_id = eval_res["episode_id"]
    should_deny = bool(eval_res.get("should_deny", False))

    if not already_logged:
        _record_funnel_event(
            {
                "event": "guard_decision",
                "event_type": "guard_decision",
                "platform": platform,
                "mode": mode,
                "episode_id": ep_id,
                "decision_id": decision_id,
                "candidate": eval_res["candidate"],
                "eligible": eval_res["eligible"],
                "unknown_width": eval_res["unknown_width"],
                "action": eval_res["action"],
                "reason": eval_res["reason"],
                "tool": tool_name,
                "cum_read_lines": eval_res.get("cum_lines"),
                "cum_read_bytes": eval_res.get("cum_bytes"),
            },
            payload=payload,
            platform=platform,
        )
        for issue in unique_issues:
            _record_funnel_event(
                {
                    "event": "unknown_width",
                    "event_type": "pre_tool_use",
                    "platform": platform,
                    "mode": mode,
                    "episode_id": ep_id,
                    "decision_id": decision_id,
                    "decision": "parse_warning",
                    "tool": tool_name,
                    "issue": issue,
                    "status": issue,
                    "reason": "unknown_width",
                },
                payload=payload,
                platform=platform,
            )

    if not triggered or info is None:
        return _allow_response(platform, "PreToolUse")

    large_count, file_lines, target_norm, trig_reason = info
    decision = "deny" if should_deny else "would_deny"

    if not already_logged:
        _record_funnel_event(
            {
                "event": decision,
                "event_type": "pre_tool_use",
                "platform": platform,
                "mode": mode,
                "episode_id": ep_id,
                "decision_id": decision_id,
                "action": decision,
                "reason": trig_reason,
                "decision": decision,
                "tool": tool_name,
                "large_files_count": large_count,
                "file_lines": file_lines,
                "file_hash": hashlib.sha256(
                    target_norm.encode("utf-8", errors="ignore")
                ).hexdigest()[:12],
                "status": decision,
            },
            payload=payload,
            platform=platform,
        )

    if not should_deny:
        return _allow_response(platform, "PreToolUse")

    _deny_cwd = str((payload or {}).get("cwd") or (payload or {}).get("workspace") or os.getcwd())
    _deny_files = list(eval_res.get("tracked_files") or [])
    if not _deny_files and target_norm:
        _deny_files = _collect_session_offload_files({}, extra_paths=[target_norm], cwd=_deny_cwd)
    reason = _format_budget_deny_reason(
        trig_reason=trig_reason,
        large_count=large_count,
        file_lines=file_lines,
        cum_bytes=int(eval_res.get("cum_bytes", 0) or 0),
        tracked_files=_deny_files,
    )
    return _deny_response(platform, reason)


def _collect_session_offload_files(
    state: Dict[str, Any],
    *,
    extra_paths: Sequence[str] = (),
    cwd: str = "",
    max_files: int = 6,
) -> List[str]:
    """Return up to max_files deduplicated POSIX paths ordered by read line volume descending."""
    scores: Dict[str, int] = {}
    order: List[str] = []
    file_lines = state.get("file_read_lines") if isinstance(state, dict) else None
    if isinstance(file_lines, dict):
        for raw_p, cnt in file_lines.items():
            p = str(raw_p or "").strip()
            if not p:
                continue
            try:
                val = int(cnt or 0)
            except (TypeError, ValueError):
                val = 0
            scores[p] = max(scores.get(p, 0), val)
            if p not in order:
                order.append(p)
    large_list = state.get("large_files") if isinstance(state, dict) else None
    if isinstance(large_list, (list, tuple)):
        for raw_p in large_list:
            p = str(raw_p or "").strip()
            if p:
                scores.setdefault(p, 1)
                if p not in order:
                    order.append(p)
    for raw_p in extra_paths:
        p = str(raw_p or "").strip()
        if p:
            scores.setdefault(p, 0)
            if p not in order:
                order.append(p)

    ranked = sorted(order, key=lambda p: (-scores.get(p, 0), order.index(p)))
    cwd_clean = os.path.normpath(cwd).rstrip("/\\") if cwd else ""
    cwd_prefix = (cwd_clean.replace("\\", "/") + "/") if cwd_clean and cwd_clean != "/" else ""
    out: List[str] = []
    seen: set = set()
    for raw_p in ranked:
        norm = raw_p.replace("\\", "/")
        if cwd_prefix and norm.startswith(cwd_prefix):
            rel = norm[len(cwd_prefix):]
        else:
            rel = norm
        rel = rel.strip().replace('"', "").replace("\n", "").replace("\r", "")
        if not rel or rel in seen:
            continue
        seen.add(rel)
        out.append(rel)
        if len(out) >= max(1, int(max_files)):
            break
    return out


def _format_bridge_run_call(tracked_files: Sequence[str]) -> str:
    files_arg = ",".join(str(p) for p in tracked_files if str(p).strip()) or "<file1>,<file2>"
    return (
        f'mcp_agy-gemini-bridge_bridge_run(project=".", files="{files_arg}", '
        'model="4 Neon", thinking="XHigh", prompt="<focused question>")'
    )


def _format_budget_deny_reason(
    *,
    trig_reason: str,
    large_count: int,
    file_lines: int,
    cum_bytes: int,
    tracked_files: Sequence[str],
) -> str:
    """Format hard-deny guidance with copy-pasteable bridge_run(files=...) as Option A."""
    bridge_cmd = _format_bridge_run_call(tracked_files)
    if trig_reason == "cumulative_budget_reached":
        prefix = (
            f"[agy-guard] Cumulative context budget reached ({file_lines} lines / "
            f"{cum_bytes // 1024} KiB)."
        )
    else:
        prefix = (
            f"[agy-guard] Wide read blocked on large file #{large_count} "
            f"(>300 lines, width >{WIDE_READ_THRESHOLD})."
        )
    return (
        f"{prefix} Choose Option A (recommended): offload in one call via {bridge_cmd}; "
        "or Option B: inspect via quick_outline and targeted <=150-line slices "
        "(StartLine/EndLine or offset/limit <= 150)."
    )


def _payload_indicates_bridge_done(payload: Optional[Dict[str, Any]]) -> bool:
    if not isinstance(payload, dict):
        return False
    dicts_to_check: List[Dict[str, Any]] = [payload]
    texts: List[str] = []
    for key in ("output", "stdout", "stderr", "text", "message", "content"):
        if key in payload:
            _collect_response_texts(payload.get(key), texts)
    for resp_key in ("tool_response", "toolResponse", "result", "response"):
        resp = payload.get(resp_key)
        if isinstance(resp, dict):
            dicts_to_check.append(resp)
            _collect_response_texts(resp, texts)
        elif isinstance(resp, str):
            texts.append(resp)
    for d in dicts_to_check:
        st = str(d.get("status") or "").strip().lower()
        if st in ("done", "completed"):
            return True
        job = d.get("job")
        if isinstance(job, dict) and str(job.get("status") or "").strip().lower() in ("done", "completed"):
            return True
    for txt in texts:
        if re.search(
            r'(?:"status"\s*:\s*"(?:done|completed)"|\bstatus\s*=\s*(?:done|completed)\b)',
            txt,
            re.IGNORECASE,
        ):
            return True
    return False


def _classify_bridge_mcp_call(
    tool_name: str,
    args: Dict[str, Any],
    payload: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """Classify native MCP bridge tool calls into start / run_collect actions."""
    eff_name = tool_name
    eff_args = args
    if tool_name == "call_mcp_tool":
        srv = str(args.get("ServerName") or args.get("serverName") or "")
        tname = str(args.get("ToolName") or args.get("toolName") or "")
        if "agy-gemini-bridge" in srv and tname in ("run", "jobs", "bridge_run", "bridge_jobs"):
            eff_name = tname if tname.startswith("bridge_") else f"bridge_{tname}"
            eff_args = _parse_args_dict(args.get("Arguments") or args.get("arguments"))
        else:
            return None
    if eff_name not in BRIDGE_MCP_TOOLS:
        return None
    if eff_name.endswith("_run"):
        if _is_truthy_flag(eff_args.get("background")):
            return "start"
        return "run_collect"
    if eff_name.endswith("_jobs"):
        act = str(eff_args.get("action") or "").strip().lower()
        if act in ("wait", "collect", "result", "get"):
            return "run_collect"
        if act == "status" and _payload_indicates_bridge_done(payload):
            return "run_collect"
        if act == "handoff":
            return "start"
    return None


def _is_mcp_bg_run_start(tool_name: str, args: Dict[str, Any]) -> bool:
    eff_name = tool_name
    eff_args = args
    if tool_name == "call_mcp_tool":
        srv = str(args.get("ServerName") or args.get("serverName") or "")
        tname = str(args.get("ToolName") or args.get("toolName") or "")
        if "agy-gemini-bridge" in srv and tname in ("run", "bridge_run"):
            eff_name = tname if tname.startswith("bridge_") else f"bridge_{tname}"
            eff_args = _parse_args_dict(args.get("Arguments") or args.get("arguments"))
        else:
            return False
    return eff_name.endswith("_run") and _is_truthy_flag(eff_args.get("background"))


def _handle_post_tool_use(
    platform: str, payload: Dict[str, Any], mode: str
) -> Dict[str, Any]:
    tool_name, args = _extract_tool_call(platform, payload)
    mcp_action = _classify_bridge_mcp_call(tool_name, args, payload=payload)
    via_mcp = mcp_action is not None
    if not _post_tool_succeeded(payload, via_mcp=via_mcp):
        return {}

    tool_id = _extract_tool_use_id(platform, payload)
    is_bg_start = _is_mcp_bg_run_start(tool_name, args)

    if tool_name in CMD_TOOLS or via_mcp:
        if via_mcp:
            action = mcp_action or ""
        else:
            cmd = str(args.get("CommandLine") or args.get("command") or "")
            action = _classify_bridge_command(cmd)
        if action:
            def _update_cmd(
                state: Dict[str, Any],
            ) -> Tuple[Optional[Tuple[str, int, Optional[str]]], bool]:
                if tool_id and f"post:{tool_id}" in state["seen_tool_ids"]:
                    return None, False
                if action == "run_collect":
                    completed_ep, last_dec_id = _reset_episode_on_collect(
                        state, from_collect_cmd=True
                    )
                    if tool_id:
                        _record_seen_tool_id(state, f"post:{tool_id}")
                    return ("bridge_run_collected", completed_ep, last_dec_id), True
                if action == "collect":
                    completed_ep, last_dec_id = _reset_episode_on_collect(
                        state, from_collect_cmd=True
                    )
                    if tool_id:
                        _record_seen_tool_id(state, f"post:{tool_id}")
                    return ("bridge_collected", completed_ep, last_dec_id), True
                if action == "start":
                    if state.get("bridge_status") == "in_progress":
                        changed = False
                        if is_bg_start and not state.get("bridge_in_flight_bg"):
                            state["bridge_in_flight_bg"] = True
                            state["bridge_started_at"] = time.time()
                            changed = True
                        if tool_id:
                            _record_seen_tool_id(state, f"post:{tool_id}")
                            changed = True
                        return None, changed
                    state["bridge_status"] = "in_progress"
                    state["bridge_started_at"] = time.time()
                    state["bridge_in_flight_bg"] = bool(is_bg_start)
                    state["pending_post_nudge"] = None
                    state["carryover_nudge_msg"] = None
                    if tool_id:
                        _record_seen_tool_id(state, f"post:{tool_id}")
                    last_dec_id = state.get("last_decision_id")
                    return (
                        "bridge_started",
                        int(state.get("episode_id", 1)),
                        last_dec_id if isinstance(last_dec_id, str) else None,
                    ), True
                return None, False

            res = _with_session_state(platform, payload, _update_cmd)
            if res:
                ev_name, ep_id, last_dec_id = res
                emit_names = ("bridge_started", "bridge_collected") if ev_name == "bridge_run_collected" else (ev_name,)
                for name in emit_names:
                    _record_funnel_event(
                        {
                            "event": name,
                            "event_type": name,
                            "platform": platform,
                            "mode": mode,
                            "episode_id": ep_id,
                            "last_decision_id": last_dec_id,
                            "fast_path": ev_name == "bridge_run_collected",
                            "via_mcp": via_mcp,
                            "status": "ok",
                        },
                        payload=payload,
                        platform=platform,
                    )
            return {}

    is_search_tool = tool_name in SEARCH_TOOLS
    is_read_cmd = False
    if tool_name in CMD_TOOLS and not via_mcp:
        cmd = str(args.get("CommandLine") or args.get("command") or "")
        is_read_cmd = bool(
            re.search(
                r"(?:^|[;|&]\s*)(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*(?:rg|grep|git\s+(?:-C\s+\S+\s+)?diff|cat|sed|awk)\b",
                cmd,
            )
        )
    if is_search_tool or is_read_cmd:
        texts: List[str] = []
        for key in ("output", "stdout", "stderr"):
            _collect_response_texts(payload.get(key), texts)
        for resp_key in ("tool_response", "toolResponse", "result", "response"):
            resp = payload.get(resp_key)
            if isinstance(resp, dict):
                _collect_response_texts(resp, texts)
            elif isinstance(resp, str):
                texts.append(resp)
        output_bytes = sum(len(t.encode("utf-8", errors="ignore")) for t in texts)
        if output_bytes >= 8192:
            cfg_opts = _load_guard_config_options()
            cum_bytes_soft = int(cfg_opts.get("cum_bytes_soft") or CUM_BYTES_SOFT_LIMIT)
            added_bytes = int(output_bytes * 0.5)

            def _update_search_budget(
                state: Dict[str, Any],
            ) -> Tuple[Optional[Tuple[str, int, Optional[str]]], bool]:
                if tool_id and f"post_search:{tool_id}" in state["seen_tool_ids"]:
                    return None, False
                new_bytes = int(state.get("cum_read_bytes") or 0) + added_bytes
                state["cum_read_bytes"] = new_bytes
                if tool_id:
                    _record_seen_tool_id(state, f"post_search:{tool_id}")
                if new_bytes >= cum_bytes_soft and not state.get("budget_soft_nudged"):
                    if mode in ("advisory", "hybrid", "enforce"):
                        state["budget_soft_nudged"] = True
                        ep_id_inner = int(state.get("episode_id", 1))
                        last_dec = state.get("last_decision_id")
                        msg = (
                            f"[agy-guard] Soft budget alert: cumulative search/read output reached "
                            f"{new_bytes // 1024} KiB (>= {cum_bytes_soft // 1024} KiB soft limit). "
                            'Offload multi-file investigation via mcp_agy-gemini-bridge_bridge_run(project=".", files=[...], model="4 Neon", thinking="XHigh").'
                        )
                        return (
                            msg,
                            ep_id_inner,
                            last_dec if isinstance(last_dec, str) else None,
                        ), True
                return None, True

            nudge_res = _with_session_state(platform, payload, _update_search_budget)
            if nudge_res:
                msg, ep_id, last_dec_id = nudge_res
                _record_funnel_event(
                    {
                        "event": "soft_nudge",
                        "event_type": "post_tool_use",
                        "platform": platform,
                        "mode": mode,
                        "episode_id": ep_id,
                        "last_decision_id": last_dec_id,
                        "kind": "search_output_budget",
                        "action": "nudge",
                        "status": "ok",
                    },
                    payload=payload,
                    platform=platform,
                )
                return _post_tool_nudge_response(platform, msg)
        return {}

    if tool_name in READ_TOOLS:
        cwd = _extract_payload_cwd(payload)
        requests, _ = _extract_read_requests_detailed(tool_name, args, cwd)
        if any(
            (not req["is_outline"]) and _is_archive_result_path(req["norm_path"])
            for req in requests
        ):
            def _mark_collected(state: Dict[str, Any]) -> Tuple[bool, bool]:
                if tool_id and f"post:{tool_id}" in state["seen_tool_ids"]:
                    return False, False
                if (
                    state.get("bridge_status") != "in_progress"
                    and not state["large_files"]
                    and not state["large_file_ids"]
                    and state.get("cum_read_lines", 0) <= 0
                ):
                    return False, False
                _reset_episode_on_collect(state, from_collect_cmd=False)
                if tool_id:
                    _record_seen_tool_id(state, f"post:{tool_id}")
                return True, True

            _with_session_state(platform, payload, _mark_collected)
            return {}

        if mode in ("advisory", "hybrid", "enforce"):
            def _consume_post_nudge(
                state: Dict[str, Any],
            ) -> Tuple[Optional[Tuple[str, str, int, Optional[str]]], bool]:
                ppn = state.get("pending_post_nudge")
                if not isinstance(ppn, dict):
                    return None, False
                msg = str(ppn.get("msg") or "").strip()
                kind = str(ppn.get("kind") or "soft")
                state["pending_post_nudge"] = None
                if not msg:
                    return None, True
                last_dec_id = state.get("last_decision_id")
                return (
                    kind,
                    msg,
                    int(state.get("episode_id", 1)),
                    last_dec_id if isinstance(last_dec_id, str) else None,
                ), True

            consumed = _with_session_state(platform, payload, _consume_post_nudge)
            if consumed:
                kind, msg, ep_id, last_dec_id = consumed
                _record_funnel_event(
                    {
                        "event": "soft_nudge",
                        "event_type": "post_tool_use",
                        "platform": platform,
                        "mode": mode,
                        "episode_id": ep_id,
                        "last_decision_id": last_dec_id,
                        "kind": kind,
                        "action": "nudge",
                        "status": "ok",
                    },
                    payload=payload,
                    platform=platform,
                )
                return _post_tool_nudge_response(platform, msg)

    return {}


def _handle_stop(
    platform: str, payload: Dict[str, Any], mode: str
) -> Dict[str, Any]:
    sess_dir = _sessions_dir()
    state_path = os.path.join(sess_dir, _session_key_filename(platform, payload))
    if not os.path.isfile(state_path):
        _record_funnel_event(
            {
                "event": "stop_audit",
                "event_type": "stop_audit",
                "platform": platform,
                "mode": mode,
                "episode_id": None,
                "audit_id": str(uuid.uuid4()),
                "result": "not_applicable",
                "status": "not_applicable",
                "large_files_count": 0,
            },
            payload=payload,
            platform=platform,
        )
        return {}

    def _inspect_stop(state: Dict[str, Any]) -> Tuple[Tuple[str, int, int], bool]:
        ep_id = int(state.get("episode_id", 1))
        large_count = len(state.get("large_files", []))
        if state.get("bridge_status") == "in_progress":
            started_at = state.get("bridge_started_at")
            in_flight_bg = bool(state.get("bridge_in_flight_bg"))
            if (
                in_flight_bg
                and started_at is not None
                and (time.time() - float(started_at)) <= BRIDGE_IN_PROGRESS_TTL_SECONDS
            ):
                return ("background_in_flight", ep_id, large_count), False
            state["bridge_status"] = "idle"
            state["bridge_started_at"] = None
            state["bridge_in_flight_bg"] = False
            return ("pack_or_relay_uncollected", ep_id, large_count), True
        if state.get("pending_collect_audit"):
            state["pending_collect_audit"] = False
            return ("collected", ep_id, large_count), True
        return ("not_applicable", ep_id, large_count), False

    audit_result, ep_id, large_count = _with_session_state(
        platform, payload, _inspect_stop
    )
    _record_funnel_event(
        {
            "event": "stop_audit",
            "event_type": "stop_audit",
            "platform": platform,
            "mode": mode,
            "episode_id": ep_id,
            "audit_id": str(uuid.uuid4()),
            "result": audit_result,
            "status": audit_result,
            "large_files_count": large_count,
        },
        payload=payload,
        platform=platform,
    )
    return {}


def _parse_cli_args(argv: List[str]) -> Tuple[str, Optional[str]]:
    platform = "agy"
    event: Optional[str] = None
    idx = 0
    while idx < len(argv):
        arg = argv[idx]
        if arg == "--platform" and idx + 1 < len(argv):
            platform = argv[idx + 1].strip().lower()
            idx += 2
            continue
        if arg.startswith("--platform="):
            platform = arg.split("=", 1)[1].strip().lower()
            idx += 1
            continue
        if arg == "--event" and idx + 1 < len(argv):
            event = argv[idx + 1].strip()
            idx += 2
            continue
        if arg.startswith("--event="):
            event = arg.split("=", 1)[1].strip()
            idx += 1
            continue
        idx += 1
    if platform not in VALID_PLATFORMS:
        raise ValueError(f"Unsupported platform: {platform}")
    if event is not None and event not in VALID_EVENTS:
        raise ValueError(f"Unsupported event: {event}")
    return platform, event


def evaluate_hook(
    platform: str,
    event: Optional[str],
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    """Evaluate a single hook invocation and return strict platform JSON."""
    if event is None:
        raw_ev = payload.get("hookEventName") or payload.get("hook_event_name")
        event = str(raw_ev).strip() if raw_ev else None

    if _is_exempt():
        return _allow_response(platform, event)

    if event == "PreToolUse":
        tool_name, _args = _extract_tool_call(platform, payload)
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
    platform = "agy"
    event: Optional[str] = None
    try:
        platform, event = _parse_cli_args(sys.argv[1:] if argv is None else argv)
        global _PRE_READ_STDIN
        if argv is None and _PRE_READ_STDIN is not None:
            raw_stdin = _PRE_READ_STDIN
            _PRE_READ_STDIN = None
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
