#!/usr/bin/env python3
"""Structural invariant linter replacing deleted agent-facing prose."""
from __future__ import annotations

import argparse, ast, contextlib, io, json, os, re, subprocess, sys, tokenize
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

EXPECTED_LOCKSTEP_VERSION, MCP_TOOL_CAP, _SSOT_SYM = "3.5.0", 8, "EXTRACT_RESPONSE_MARKDOWN_JS"
PROSE_BYTE_BUDGETS = (
    ("plugins/agy-gemini-bridge/rules/AGENTS.md", 1800),
    ("skills/agy-gemini-bridge/SKILL.md", 3500),
    ("plugins/agy-gemini-bridge/skills/bridge/SKILL.md", 1800),
)
MCP_SHIM_REL, MCP_SHIM_MAX_LINES = "plugins/agy-gemini-bridge/scripts/mcp_shim.py", 120
MCP_SHIM_FORBIDDEN = frozenset("bridge autopilot web_relay playwright".split())
FAST_TARGETS = ("pool_router.py", "plugins/agy-gemini-bridge/scripts/agy_guard.py")
FAST_FORBIDDEN = frozenset("web_relay playwright urllib.request".split())
HYGIENE_EXTS = frozenset(".py .md .json .toml .svg .sh".split())
_SKIP_DIRS = frozenset(".git __pycache__ .pytest_cache dist build node_modules bridge_work telemetry".split())
_CJK_EXEMPT = frozenset((
    "analytics.py relay_daemon.py web_relay.py plugins/agy-gemini-bridge/scripts/agy_guard.py "
    "test_analytics.py test_autopilot_and_mcp.py test_bridge.py test_guard.py test_guard_ops.py "
    "test_usage_and_autotriggers.py test_v210_guard_trigger.py"
).split())
_LOCALE_MD_EXEMPT = frozenset(("README.zh-CN.md",))
_SYNTH_USERS = frozenset("alice bob user dev".split())
_CANONICAL = frozenset((
    "_atomic_write_text _atomic_write_json _is_flock_held _pid_alive _parse_iso_epoch classify_task_scenario "
    "iter_jsonl _extract_account_index _probe_tcp_loopback _parse_proc_stat_entry _parse_proc_cmdline_conversation "
    "_resolve_agy_ancestor_identity _utc_now_iso _local_today_str _loopback_opener _playwright_available "
    "_rotate_funnel_if_needed _fmt_int"
).split())
_CANON_RE = re.compile(r"\ndef (?:" + "|".join(sorted(_CANONICAL)) + r")\s*\(")
_FAST_FORBID_RE = re.compile(
    r"^[ \t]*(?:from\s+(?:web_relay|playwright|urllib)\b|import\s+[^\n]*(?:web_relay|playwright|urllib\.request))", re.M
)
_SSOT_ASSIGN_RE = re.compile(r"\b" + _SSOT_SYM + r"\s*[:=]")
_SSOT_TOP_RE = re.compile(r"^" + _SSOT_SYM + r"\s*(?::[^=\n]+)?=", re.M)
_TOOLS_BLK_RE = re.compile(r"^(?:TOOL_DEFINITIONS|MCP_TOOLS)(?:\s*:[^=\n]+)?\s*=\s*[\[\(].*?^[\]\)]", re.M | re.S)
_CJK_RE, _EMOJI_RE = re.compile(r"[\u4e00-\u9fff]"), re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]")
_CJK_OR_EMOJI_RE = re.compile(r"[\u4e00-\u9fff\U0001F300-\U0001FAFF\u2600-\u27BF]")
_HOST_PFX = ("/ho" + "me/", "/Use" + "rs/", "/tm" + "p/wt-", "192.168.")
_HOST_RE = re.compile(r"(?:/ho" + r"me/([A-Za-z0-9._-]+)|/Use" + r"rs/([A-Za-z0-9._-]+)|/tm" + r"p/wt-|192\.168\.\d+\.\d+)")
_UNSCOPED_LITS = (
    'button[aria-label*="Send', 'button[aria-label*="Stop', 'button[aria-label*="\u53d1\u9001', 'button[aria-label*="\u505c\u6b62',
    'button[data-test-id="send-button"]', 'button[data-test-id="stop-button"]', 'button.send-button', '.stop-generating-button',
)
_UNSCOPED_SS_RE = re.compile(
    r'button\[aria-label\*="(?:Send|Stop|\u53d1\u9001|\u505c\u6b62)'
    r'|button\[data-test-id="(?:send-button|stop-button)"\]|button\.send-button|\.stop-generating-button'
)
_BLOAT_RE = re.compile(r"\bdef\s+tool_lookup\b|[\"']tool_lookup[\"']")
_PY_NONCODE_RE = re.compile(
    r'(?xs)"""(?:[^"\\]+|\\.|"(?!""))*"""'
    r"|\x27\x27\x27(?:[^\x27\\]+|\\.|\x27(?!\x27\x27))*\x27\x27\x27"
    r'|"(?:[^"\\\n]+|\\.)*"'
    r"|\x27(?:[^\x27\\\n]+|\\.)*\x27"
    r"|\#[^\n]*"
)
_TAG_RE, _JSON_VER = r"v(\d+\.\d+\.\d+)", r'"version"\s*:\s*"([^"]+)"'
_VERSION_SPECS = (
    ("BRIDGE_VERSION", "bridge.py", "code"), ("AUTOPILOT_VERSION", "autopilot.py", "code"),
    ("GUARD_OPS_VERSION", "guard_ops.py", "code"), ("DX_OPS_VERSION", "dx_ops.py", "code"),
    ("SERVER_VERSION", "plugins/agy-gemini-bridge/scripts/mcp_server.py", "code"),
    ("DAEMON_VERSION", "relay_daemon.py", "code"), ("GUARD_VERSION", "plugins/agy-gemini-bridge/scripts/agy_guard.py", "code"),
    ("mcp_shim.py", MCP_SHIM_REL, _JSON_VER), ("pyproject.toml", "pyproject.toml", r'^version\s*=\s*["\']([^"\']+)["\']'),
    ("README.md", "README.md", r"release-v(\d+\.\d+\.\d+)"), ("CHANGELOG.md", "CHANGELOG.md", r"^## \[(\d+\.\d+\.\d+)\]"),
    ("AGENTS.md", "plugins/agy-gemini-bridge/rules/AGENTS.md", r"\bv(\d+\.\d+\.\d+)\b"),
    ("SKILL.md", "skills/agy-gemini-bridge/SKILL.md", r"\bv(\d+\.\d+\.\d+)\b"),
    ("server.json", "server.json", _JSON_VER), ("plugin.json", "plugins/agy-gemini-bridge/plugin.json", _JSON_VER),
    ("assets/architecture.svg", "assets/architecture.svg", _TAG_RE),
    ("assets/parallel_streaming_flow.svg", "assets/parallel_streaming_flow.svg", _TAG_RE),
    ("assets/trigger_hybrid_guard.svg", "assets/trigger_hybrid_guard.svg", _TAG_RE),
)


class _LintCache:
    """Per-run cache of repo texts, ASTs, and file list."""

    def __init__(self, root: Path) -> None:
        self.root, self._root_s, self.texts, self.asts, self._rels, self._files, self._prod = root, str(root), {}, {}, None, None, None

    def text(self, rel: str) -> Optional[str]:
        if rel not in self.texts:
            try:
                with open(os.path.join(self._root_s, rel), "rb") as fh:
                    self.texts[rel] = fh.read().decode("utf-8", errors="replace")
            except OSError:
                return None
        return self.texts.get(rel)

    def ast(self, rel: str):
        if rel not in self.asts and (src := self.text(rel)) is not None:
            try:
                self.asts[rel] = (ast.parse(src, filename=rel), None)
            except SyntaxError as exc:
                self.asts[rel] = (None, exc)
        return self.asts.get(rel, (None, None))

    def rels(self) -> List[str]:
        if self._rels is None:
            if os.path.exists(os.path.join(self._root_s, ".git")):
                p = subprocess.run(["git", "-C", self._root_s, "ls-files"], capture_output=True, text=True, check=False)
                if p.returncode == 0:
                    rs = self._root_s
                    self._rels = sorted(
                        r for ln in p.stdout.splitlines()
                        if (r := ln.strip()) and os.path.splitext(r)[1] in HYGIENE_EXTS and os.path.isfile(os.path.join(rs, r))
                    )
                    return self._rels
            rl = len(self._root_s.rstrip(os.sep)) + 1
            out = []
            for dp, dns, fns in os.walk(self._root_s):
                dns[:] = [d for d in dns if d not in _SKIP_DIRS]
                pre = dp[rl:] + "/" if len(dp) > rl else ""
                for fn in fns:
                    if os.path.splitext(fn)[1] in HYGIENE_EXTS:
                        out.append(pre + fn)
            self._rels = sorted(out)
        return self._rels

    def files(self) -> List[Path]:
        if self._files is None:
            self._files = [self.root / r for r in self.rels()]
        return self._files


def _is_emoji(cp: int) -> bool:
    return (0x1F300 <= cp <= 0x1FAFF) or (0x2600 <= cp <= 0x27BF)


def _res(name: str, failures: List[str], **extra: Any) -> Dict[str, Any]:
    return {"name": name, "ok": not failures, **extra, "failures": failures}


def _ast_or_err(ctx: _LintCache, rel: str, tag: str, out: List[str]):
    tree, err = ctx.ast(rel)
    if err is not None:
        out.append(f"{tag}: invalid AST in {rel}: {err}")
    elif tree is None:
        out.append(f"{tag}: missing {rel}")
    return tree


def _bad_imports(tree: ast.AST, forbidden: frozenset, top_only: bool = False) -> List[str]:
    nodes = _top_imports(getattr(tree, "body", ())) if top_only else ast.walk(tree)
    found = set()
    for n in nodes:
        names = [a.name for a in n.names] if isinstance(n, ast.Import) else ([n.module] if isinstance(n, ast.ImportFrom) and n.module else [])
        found.update(m for m in names if m in forbidden or m.split(".", 1)[0] in forbidden)
    return sorted(found)


def _assigned(tree: ast.AST, top: bool = False) -> set:
    if not top:
        return {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
    return {
        t.id for s in getattr(tree, "body", ())
        for t in (s.targets if isinstance(s, ast.Assign) else ([s.target] if isinstance(s, ast.AnnAssign) else ()))
        if isinstance(t, ast.Name)
    }


def _top_imports(stmts: Sequence[ast.stmt]) -> List[ast.stmt]:
    out: List[ast.stmt] = []
    for s in stmts:
        if isinstance(s, (ast.Import, ast.ImportFrom)):
            out.append(s)
        elif isinstance(s, (ast.If, ast.With, ast.Try)):
            for blk in (s.body, getattr(s, "orelse", ()), getattr(s, "finalbody", ()), *(h.body for h in getattr(s, "handlers", ()))):
                out.extend(_top_imports(blk))
    return out


def _has_top_forbid(txt: str) -> bool:
    for m in _FAST_FORBID_RE.finditer(txt):
        if not m.group(0)[0].isspace():
            return True
        pos = txt.rfind("\n", 0, m.start())
        while pos >= 0:
            prev = txt.rfind("\n", 0, pos)
            ln = txt[prev + 1 : pos]
            if ln.startswith(("def ", "async def ", "class ")):
                break
            if ln.startswith(("if ", "elif ", "else:", "try:", "except", "finally:", "with ")):
                return True
            pos = prev
        else:
            return True
    return False


def _prod_py(root: Path, ctx: _LintCache) -> List[str]:
    if ctx._prod is None:
        ctx._prod = [
            r for r in ctx.rels()
            if r.endswith(".py") and not r.startswith("tests/")
            and not (bn := r.rsplit("/", 1)[-1]).startswith("test_") and bn != "conftest.py"
        ]
    return ctx._prod


def _check_prose_byte_budgets(root: Path, _ctx: Optional[_LintCache] = None) -> Dict[str, Any]:
    out = [
        f"prose_byte_budgets: missing {r}" if not (p := root / r).is_file()
        else f"prose_byte_budgets: {r} is {p.stat().st_size} B (limit <= {mb} B)"
        for r, mb in PROSE_BYTE_BUDGETS if not (root / r).is_file() or (root / r).stat().st_size > mb
    ]
    return _res("prose_byte_budgets", out)


def _check_mcp_shim_cap(root: Path, ctx: Optional[_LintCache] = None) -> Dict[str, Any]:
    ctx, out = ctx or _LintCache(root), []
    if (text := ctx.text(MCP_SHIM_REL)) is None:
        return _res("mcp_shim_cap", [f"mcp_shim_cap: missing {MCP_SHIM_REL}"])
    if (lines := len(text.splitlines())) > MCP_SHIM_MAX_LINES:
        out.append(f"mcp_shim_cap: {MCP_SHIM_REL} has {lines} lines (limit <= {MCP_SHIM_MAX_LINES})")
    if (tree := _ast_or_err(ctx, MCP_SHIM_REL, "mcp_shim_cap", out)) is not None:
        if ("bridge" in text or "autopilot" in text or "web_relay" in text or "playwright" in text) and (bad := _bad_imports(tree, MCP_SHIM_FORBIDDEN)):
            out.append(f"mcp_shim_cap: forbidden imports in {MCP_SHIM_REL}: {bad}")
    return _res("mcp_shim_cap", out)


def _check_public_repo_hygiene(root: Path, ctx: Optional[_LintCache] = None) -> Dict[str, Any]:
    ctx = ctx or _LintCache(root)
    rels, cjk, emoji, host = ctx.rels(), [], [], []
    p0, p1, p2, p3 = _HOST_PFX
    for rel in rels:
        txt = ctx.text(rel) or ""
        is_py = rel.endswith(".py")
        if not txt.isascii():
            if (is_py and rel in _CJK_EXEMPT) or (rel in _LOCALE_MD_EXEMPT):
                if _EMOJI_RE.search(txt):
                    emoji.append(rel)
            elif (m := _CJK_OR_EMOJI_RE.search(txt)):
                pos = m.start()
                if _EMOJI_RE.search(txt, pos):
                    emoji.append(rel)
                if _CJK_RE.search(txt, pos):
                    cjk.append(rel)
        if p0 in txt or p1 in txt or p2 in txt or p3 in txt:
            is_t = is_py and rel.rsplit("/", 1)[-1].startswith("test_")
            seen_ln = set()
            for px in _HOST_PFX:
                pos = txt.find(px)
                while pos >= 0:
                    ls = txt.rfind("\n", 0, pos) + 1
                    if ls not in seen_ln:
                        seen_ln.add(ls)
                        le = txt.find("\n", pos)
                        line = txt[ls:] if le < 0 else txt[ls:le]
                        host.extend(f"{rel}:{m.group(0)}" for m in _HOST_RE.finditer(line) if not (is_t and (m.group(1) or m.group(2)) in _SYNTH_USERS))
                    pos = txt.find(px, pos + len(px))
    out = [f"public_repo_hygiene: {t}={len(h)} in {h[:5]}" for t, h in (("CJK_HITS", cjk), ("EMOJI_HITS", emoji), ("HOST_HITS", host)) if h]
    return _res("public_repo_hygiene", out, details={"scanned_files": len(rels), "cjk_hits": len(cjk), "emoji_hits": len(emoji), "host_hits": len(host)})


def _check_fast_import_hygiene(root: Path, ctx: Optional[_LintCache] = None) -> Dict[str, Any]:
    ctx, out = ctx or _LintCache(root), []
    for rel in FAST_TARGETS:
        if (txt := ctx.text(rel)) is None:
            out.append(f"fast_import_hygiene: missing {rel}")
        elif _has_top_forbid(txt) and (tree := _ast_or_err(ctx, rel, "fast_import_hygiene", out)) is not None:
            if bad := _bad_imports(tree, FAST_FORBIDDEN, top_only=True):
                out.append(f"fast_import_hygiene: eager top-level imports in {rel}: {bad}")
    if (root / "_bridge_util.py").is_file():
        for rel in _prod_py(root, ctx):
            if rel != "_bridge_util.py" and (txt := ctx.text(rel)) and (_CANON_RE.search(txt) or (txt.startswith("def ") and _CANON_RE.search("\n" + txt))) and (pt := ctx.ast(rel)[0]):
                out.extend(f"fast_import_hygiene: duplicate/misplaced helper {n.name} in {[rel]}" for n in pt.body if isinstance(n, ast.FunctionDef) and n.name in _CANONICAL)
    pp = ctx.text("pyproject.toml") or ""
    if (sec := pp.find("py-modules")) >= 0 and (lb := pp.find("[", sec)) >= 0 and (rb := pp.find("]", lb)) > lb:
        top = {e.name[:-3] for e in os.scandir(ctx._root_s) if e.name.endswith(".py") and not e.name.startswith("test_") and e.name not in ("conftest.py", "__init__.py")}
        if missing := sorted(top - set(re.findall(r'"([A-Za-z0-9_]+)"', pp[lb:rb]))):
            out.append(f"fast_import_hygiene: pyproject.toml py-modules missing {missing}")
    if (rg_txt := ctx.text("radar_gate.py")) is not None and (rg_tree := _ast_or_err(ctx, "radar_gate.py", "fast_import_hygiene", out)) is not None:
        if bad_rg := _bad_imports(rg_tree, frozenset(("web_relay", "playwright")), top_only=False):
            out.append(f"fast_import_hygiene: radar_gate.py cleanroom forbids imports {bad_rg}")
    for tmpl_rel in ("deploy/launchd/com.agy-bridge.radar.plist.tmpl", "deploy/agy-bridge-radar.service"):
        if (t_txt := ctx.text(tmpl_rel)) is not None:
            for ln in t_txt.splitlines():
                if ("ExecStart=" in ln or "<string>" in ln) and any(comb in ln for comb in ("&&", "||", ";", "|", "$(", "$")):
                    out.append(f"fast_import_hygiene: shell combinator in unattended timer {tmpl_rel}: {ln.strip()}")
    return _res("fast_import_hygiene", out)


def _check_plugin_schema_integrity(root: Path, ctx: Optional[_LintCache] = None) -> Dict[str, Any]:
    ctx, out, base, obj = ctx or _LintCache(root), [], "plugins/agy-gemini-bridge", {}
    for name in ("plugin.json", "mcp_config.json", "hooks.json"):
        if (raw := ctx.text(rel := f"{base}/{name}")) is None:
            out.append(f"plugin_schema_integrity: missing {rel}")
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            out.append(f"plugin_schema_integrity: invalid JSON in {rel}: {exc}")
            continue
        if not isinstance(data, dict):
            out.append(f"plugin_schema_integrity: {rel} root must be JSON object")
        else:
            obj[name] = data
    if p := obj.get("plugin.json"):
        out.extend(f"plugin_schema_integrity: {base}/plugin.json missing '{k}'" for k in "name displayName version description logo suggestedPrompts".split() if not p.get(k))
        if not isinstance(p.get("suggestedPrompts"), list):
            out.append(f"plugin_schema_integrity: {base}/plugin.json 'suggestedPrompts' must be list")
        out.extend(f"plugin_schema_integrity: {base}/plugin.json forbids '{k}'" for k in ("commands", "skills") if k in p)
    if (m := obj.get("mcp_config.json")) is not None:
        srvs = m.get("mcpServers")
        if not isinstance(srvs, dict) or not srvs:
            out.append(f"plugin_schema_integrity: {base}/mcp_config.json requires 'mcpServers'")
        else:
            out.extend(f"plugin_schema_integrity: {base}/mcp_config.json server '{k}' missing command/args" for k, c in srvs.items() if not isinstance(c, dict) or not c.get("command") or not isinstance(c.get("args"), list))
    if (h := obj.get("hooks.json")) is not None:
        g = h.get("agy-gemini-bridge-guard")
        if not isinstance(g, dict):
            out.append(f"plugin_schema_integrity: {base}/hooks.json missing 'agy-gemini-bridge-guard'")
        else:
            out.extend(f"plugin_schema_integrity: {base}/hooks.json missing hook '{ev}'" for ev in "SessionStart PreInvocation PreToolUse PostToolUse Stop".split() if not isinstance(g.get(ev), list) or not g[ev])
    if (root / "skills" / "web").is_dir():
        try:
            import agent_guard  # noqa: E402
            out.extend(agent_guard.verify_pinned_web_skills(root).get("failures") or ())
        except Exception as exc:
            out.append(f"pinned_web_skills: verification unavailable: {exc}")
    return _res("plugin_schema_integrity", out)


def _check_airgap_policy_contract(root: Path, ctx: Optional[_LintCache] = None) -> Dict[str, Any]:
    ctx, out = ctx or _LintCache(root), []
    for rel in ("patch_factory.py", "github_mcp.py"):
        if (txt := ctx.text(rel)) is None:
            out.append(f"airgap_policy_contract: missing {rel}")
        else:
            if ".agy-bridge-policy.toml" not in txt:
                out.append(f"airgap_policy_contract: {rel} does not reference .agy-bridge-policy.toml")
            if "airgap" not in txt or "load_repo_policy" not in txt:
                out.append(f"airgap_policy_contract: {rel} missing airgap policy enforcement")
    return _res("airgap_policy_contract", out)


def _check_version_lockstep(root: Path, ctx: Optional[_LintCache] = None) -> Dict[str, Any]:
    ctx, vers = ctx or _LintCache(root), {}
    for k, r, p in _VERSION_SPECS:
        t = ctx.text(r)
        if (k == "server.json" and t is None) or (k == "mcp_shim.py" and t is not None and "serverInfo" not in t and '"version"' not in t):
            continue
        pat = rf'^{k}\s*=\s*["\']([^"\']+)["\']' if p == "code" else p
        if t is None:
            vers[k] = None
        elif k.startswith("assets/"):
            hits = re.findall(pat, t)
            vers[k] = hits[-1] if hits else None
        else:
            m = re.search(pat, t, re.M)
            vers[k] = m.group(1) if m else None
    out = [f"version_lockstep: missing version in {miss}"] if (miss := [k for k, v in vers.items() if not v]) else []
    if len({v for v in vers.values() if v}) > 1 or any(v and v != EXPECTED_LOCKSTEP_VERSION for v in vers.values()):
        out.append(f"version_lockstep: expected {EXPECTED_LOCKSTEP_VERSION}, got {vers}")
    return _res("version_lockstep", out, details={"expected": EXPECTED_LOCKSTEP_VERSION, "versions": vers})


def _check_single_extract_js_ssot(root: Path, ctx: Optional[_LintCache] = None) -> Dict[str, Any]:
    ctx, out = ctx or _LintCache(root), []
    if (r_txt := ctx.text("relay_daemon.py")) is None:
        out.append("single_extract_js_ssot: missing relay_daemon.py")
    elif _SSOT_SYM in r_txt and _SSOT_ASSIGN_RE.search(r_txt) and (rt := _ast_or_err(ctx, "relay_daemon.py", "single_extract_js_ssot", out)) and _SSOT_SYM in _assigned(rt):
        out.append(f"single_extract_js_ssot: relay_daemon.py redefines {_SSOT_SYM}")
    if (w_txt := ctx.text("web_relay.py")) is not None:
        fast_ok = len(w_txt) > 50_000 and (m := _SSOT_TOP_RE.search(w_txt)) and w_txt[:m.start()].count('"""') % 2 == 0 and w_txt[:m.start()].count("'''") % 2 == 0
        if not fast_ok and (wt := _ast_or_err(ctx, "web_relay.py", "single_extract_js_ssot", out)) and _SSOT_SYM not in _assigned(wt, top=True):
            out.append(f"single_extract_js_ssot: web_relay.py missing canonical {_SSOT_SYM}")
    return _res("single_extract_js_ssot", out)


def _extract_tools(tree: ast.AST) -> List[str]:
    names: List[str] = []
    for n in getattr(tree, "body", ()):
        hit = (isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id in ("TOOL_DEFINITIONS", "MCP_TOOLS") for t in n.targets)) or (isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and n.target.id in ("TOOL_DEFINITIONS", "MCP_TOOLS"))
        if hit and isinstance(n.value, (ast.List, ast.Tuple)):
            names.extend(v.value for elt in n.value.elts if isinstance(elt, ast.Dict) for k, v in zip(elt.keys, elt.values) if isinstance(k, ast.Constant) and k.value == "name" and isinstance(v, ast.Constant) and isinstance(v.value, str))
    return names


def _check_mcp_tool_cap_yagni(root: Path, ctx: Optional[_LintCache] = None) -> Dict[str, Any]:
    ctx, out, tools, bloat = ctx or _LintCache(root), [], [], []
    for rel, req in (("plugins/agy-gemini-bridge/scripts/mcp_server.py", True), ("bridge.py", False)):
        if (txt := ctx.text(rel)) is None:
            if req:
                out.append(f"mcp_tool_cap_yagni: missing {rel}")
            continue
        if "tool_lookup" in txt and _BLOAT_RE.search(txt):
            bloat.append(rel)
        if "TOOL_DEFINITIONS" not in txt and "MCP_TOOLS" not in txt:
            continue
        parsed = None
        if len(txt) > 20_000 and (blk := _TOOLS_BLK_RE.search(txt)):
            with contextlib.suppress(SyntaxError):
                parsed = ast.parse(blk.group(0), filename=rel)
        tree = parsed or _ast_or_err(ctx, rel, "mcp_tool_cap_yagni", out)
        if tree is not None:
            tools.extend(_extract_tools(tree))
    if len(tools) > MCP_TOOL_CAP:
        out.append(f"mcp_tool_cap_yagni: {len(tools)} MCP tools exceed cap <= {MCP_TOOL_CAP}: {tools}")
    if "tool_lookup" in tools or bloat:
        out.append(f"mcp_tool_cap_yagni: forbidden tool_lookup bloat in {sorted(set(bloat)) or tools}")
    return _res("mcp_tool_cap_yagni", out, details={"tool_count": len(tools), "cap": MCP_TOOL_CAP, "tools": tools})


def _check_no_unscoped_send_stop_selectors(root: Path, ctx: Optional[_LintCache] = None) -> Dict[str, Any]:
    ctx, out, hits = ctx or _LintCache(root), [], {}
    if (d_txt := ctx.text("gemini_dom_js.py")) is None:
        out.append("no_unscoped_send_stop_selectors: missing gemini_dom_js.py")
    elif not ("\nCOMPOSER_CONTROLS_JS =" in d_txt or d_txt.startswith("COMPOSER_CONTROLS_JS =")) and (dt := _ast_or_err(ctx, "gemini_dom_js.py", "no_unscoped_send_stop_selectors", out)) and "COMPOSER_CONTROLS_JS" not in _assigned(dt, top=True):
        out.append("no_unscoped_send_stop_selectors: gemini_dom_js.py missing COMPOSER_CONTROLS_JS")
    for rel in ("web_relay.py", "relay_daemon.py"):
        if (txt := ctx.text(rel)) is not None and any(lit in txt for lit in _UNSCOPED_LITS) and _UNSCOPED_SS_RE.search(txt):
            lines = [i for i, ln in enumerate(txt.splitlines(), 1) if _UNSCOPED_SS_RE.search(ln)]
            hits[rel] = lines
            out.append(f"no_unscoped_send_stop_selectors: {rel} contains unscoped Send/Stop selectors at lines {lines}")
    return _res("no_unscoped_send_stop_selectors", out, details={"hits": hits})


def _check_no_python_semicolons(root: Path, ctx: Optional[_LintCache] = None) -> Dict[str, Any]:
    """Count Python statement semicolons (`tokenize.OP == ';'`) across tracked prod `.py` files."""
    ctx, enforced, by_file = ctx or _LintCache(root), os.environ.get("AGY_LINT_NO_SEMICOLONS") != "0", {}
    for rel in _prod_py(root, ctx):
        if (txt := ctx.text(rel)) and ";" in txt and ";" in _PY_NONCODE_RE.sub("", txt):
            with contextlib.suppress(tokenize.TokenError):
                if cnt := sum(1 for t in tokenize.generate_tokens(io.StringIO(txt).readline) if t.type == tokenize.OP and t.string == ";"):
                    by_file[rel] = cnt
    total = sum(by_file.values())
    return _res("no_python_semicolons", [f"no_python_semicolons: {total} Python semicolons across {by_file}"] if (enforced and total > 0) else [], details={"total_semicolons": total, "by_file": by_file, "enforced": enforced})


def ast_loc_summary(repo_root: Path, ctx: Optional[_LintCache] = None) -> Dict[str, Any]:
    """Return LOC, byte size, and AST node counts across tracked prod `.py` files."""
    root = Path(repo_root).resolve()
    ctx, files = ctx or _LintCache(root), {}
    for rel in _prod_py(root, ctx):
        if (txt := ctx.text(rel)) is not None:
            tree, _ = ctx.ast(rel)
            files[rel] = {"loc": len(txt.splitlines()), "bytes": len(txt.encode("utf-8")), "ast_nodes": sum(1 for _ in ast.walk(tree)) if tree else 0}
    return {"files": files, "total_files": len(files), "total_loc": sum(v["loc"] for v in files.values()), "total_bytes": sum(v["bytes"] for v in files.values()), "total_ast_nodes": sum(v["ast_nodes"] for v in files.values())}


check_no_unscoped_send_stop_selectors = _check_no_unscoped_send_stop_selectors
check_no_python_semicolons = _check_no_python_semicolons
_CHECKS = (
    _check_prose_byte_budgets, _check_mcp_shim_cap, _check_public_repo_hygiene,
    _check_fast_import_hygiene, _check_plugin_schema_integrity, _check_airgap_policy_contract,
    _check_single_extract_js_ssot, _check_mcp_tool_cap_yagni, _check_no_unscoped_send_stop_selectors,
)


def run_lint(repo_root: Path, *, check_version_lockstep: bool = True, check_semicolons: Optional[bool] = None) -> Dict[str, Any]:
    """Run structural invariants against repo_root and return JSON-ready report."""
    root = Path(repo_root).resolve()
    ctx = _LintCache(root)
    checks = [fn(root, ctx) for fn in _CHECKS]
    if check_version_lockstep:
        checks.append(_check_version_lockstep(root, ctx))
    env_semi = os.environ.get("AGY_LINT_NO_SEMICOLONS")
    enforce_semi = bool(check_semicolons) if check_semicolons is not None else ((env_semi == "1") if env_semi in ("0", "1") else bool(check_version_lockstep))
    if enforce_semi:
        checks.append(_check_no_python_semicolons(root, ctx))
    failures = [f for c in checks for f in (c.get("failures") or ())]
    passed = sum(1 for c in checks if c["ok"])
    return {
        "ok": not failures, "repo_root": str(root), "checks": checks, "failures": failures,
        "summary": {"total_checks": len(checks), "passed": passed, "failed": len(checks) - passed, "version_lockstep_checked": check_version_lockstep, "semicolons_enforced": enforce_semi},
    }


def cmd_lint(args: argparse.Namespace) -> int:
    report = run_lint(Path(getattr(args, "repo", None) or str(Path(__file__).resolve().parent)), check_version_lockstep=not bool(getattr(args, "skip_version_lockstep", False)))
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2))
    else:
        s = report["summary"]
        lines = [f"bridge_lint: {'PASS' if report['ok'] else 'FAIL'} ({s['passed']}/{s['total_checks']} checks)", *(f"  [{'PASS' if c['ok'] else 'FAIL'}] {c['name']}" for c in report["checks"]), *(f"  - {f}" for f in report["failures"])]
        if not s.get("semicolons_enforced"):
            lines.append("  [INFO] no_python_semicolons (transition mode; set AGY_LINT_NO_SEMICOLONS=1 to enforce)")
        print("\n".join(lines))
    return 0 if report["ok"] else 2


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Structural invariant linter for agy-gemini-bridge")
    p.add_argument("--repo", default=str(Path(__file__).resolve().parent), help="Repository root path")
    p.add_argument("--json", action="store_true", default=False, help="Emit structured JSON report")
    p.add_argument("--skip-version-lockstep", action="store_true", default=False, help="Skip cross-module version lockstep check")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmd_lint(build_parser().parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
