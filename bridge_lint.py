#!/usr/bin/env python3
"""Structural invariant linter replacing deleted agent-facing prose."""
from __future__ import annotations

import argparse, ast, json, os, re, subprocess, sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

EXPECTED_LOCKSTEP_VERSION, MCP_TOOL_CAP, _SSOT_EXTRACT_SYMBOL = "3.2.0", 8, "EXTRACT_RESPONSE_MARKDOWN_JS"
PROSE_BYTE_BUDGETS = (("plugins/agy-gemini-bridge/rules/AGENTS.md", 1800), ("skills/agy-gemini-bridge/SKILL.md", 3500), ("plugins/agy-gemini-bridge/skills/bridge/SKILL.md", 1800))
MCP_SHIM_REL, MCP_SHIM_MAX_LINES = "plugins/agy-gemini-bridge/scripts/mcp_shim.py", 120
MCP_SHIM_FORBIDDEN_IMPORTS = frozenset({"bridge", "autopilot", "web_relay", "playwright"})
FAST_IMPORT_TARGETS = ("pool_router.py", "plugins/agy-gemini-bridge/scripts/agy_guard.py")
FAST_IMPORT_FORBIDDEN = frozenset({"web_relay", "playwright", "urllib.request"})
HYGIENE_EXTENSIONS = frozenset({".py", ".md", ".json", ".toml", ".svg", ".sh"})
_SKIP_WALK_DIRS = frozenset({".git", "__pycache__", ".pytest_cache", "dist", "build", "node_modules"})
_SKIP_AST_DIRS = frozenset({".git", "__pycache__", "bridge_work", "telemetry", ".pytest_cache"})
# Bilingual UI selectors, classifier terms, and fixture files intentionally carry CJK tokens.
_CJK_EXEMPT_PY_FILES = frozenset({
    "analytics.py", "relay_daemon.py", "web_relay.py", "plugins/agy-gemini-bridge/scripts/agy_guard.py", "test_analytics.py",
    "test_autopilot_and_mcp.py", "test_bridge.py", "test_guard.py", "test_guard_ops.py", "test_usage_and_autotriggers.py", "test_v210_guard_trigger.py",
})
_SYNTHETIC_FIXTURE_USERS = frozenset({"alice", "bob", "user", "dev"})
_CANONICAL_HELPERS = frozenset({
    "_atomic_write_text", "_atomic_write_json", "_is_flock_held", "_pid_alive", "_parse_iso_epoch", "classify_task_scenario",
    "iter_jsonl", "_extract_account_index", "_probe_tcp_loopback", "_parse_proc_stat_entry", "_parse_proc_cmdline_conversation",
    "_resolve_agy_ancestor_identity", "_utc_now_iso", "_local_today_str", "_loopback_opener", "_playwright_available", "_rotate_funnel_if_needed", "_fmt_int",
})
_CANONICAL_DEF_RE = re.compile(r"\ndef (?:" + "|".join(sorted(_CANONICAL_HELPERS)) + r")\s*\(")
_FAST_FORBID_RE = re.compile(r"^[ \t]*(?:from\s+(?:web_relay|playwright|urllib)\b|import\s+[^\n]*(?:web_relay|playwright|urllib\.request))", re.M)
_SSOT_REF_RE = re.compile(r"(?<![.\w])" + _SSOT_EXTRACT_SYMBOL + r"\b")
_SSOT_TOP_RE = re.compile(r"^" + _SSOT_EXTRACT_SYMBOL + r"\s*(?::[^=\n]+)?=", re.M)
_TOOLS_BLOCK_RE = re.compile(r"^(?:TOOL_DEFINITIONS|MCP_TOOLS)(?:\s*:[^=\n]+)?\s*=\s*[\[\(].*?^[\]\)]", re.M | re.S)
_CJK_RE, _EMOJI_RE = re.compile(r"[\u4e00-\u9fff]"), re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]")
_CJK_OR_EMOJI_RE = re.compile(r"[\u4e00-\u9fff\U0001F300-\U0001FAFF\u2600-\u27BF]")
_HOST_PREFIXES = ("/ho" + "me/", "/Use" + "rs/", "/tm" + "p/wt-", "192.168.")
_HOST_PATH_RE = re.compile(r"(?:/ho" + r"me/([A-Za-z0-9._-]+)|/Use" + r"rs/([A-Za-z0-9._-]+)|/tm" + r"p/wt-|192\.168\.\d+\.\d+)")
_UNSCOPED_SEND_STOP_RE = re.compile(r'button\[aria-label\*="(?:Send|Stop|\u53d1\u9001|\u505c\u6b62)|button\[data-test-id="(?:send-button|stop-button)"\]|button\.send-button|\.stop-generating-button')
_BLOAT_RE = re.compile(r"\bdef\s+tool_lookup\b|[\"']tool_lookup[\"']")
_VERSION_SPECS: Tuple[Tuple[str, str, str], ...] = (
    ("BRIDGE_VERSION", "bridge.py", r'^BRIDGE_VERSION\s*=\s*["\']([^"\']+)["\']'), ("AUTOPILOT_VERSION", "autopilot.py", r'^AUTOPILOT_VERSION\s*=\s*["\']([^"\']+)["\']'),
    ("GUARD_OPS_VERSION", "guard_ops.py", r'^GUARD_OPS_VERSION\s*=\s*["\']([^"\']+)["\']'), ("DX_OPS_VERSION", "dx_ops.py", r'^DX_OPS_VERSION\s*=\s*["\']([^"\']+)["\']'),
    ("SERVER_VERSION", "plugins/agy-gemini-bridge/scripts/mcp_server.py", r'^SERVER_VERSION\s*=\s*["\']([^"\']+)["\']'),
    ("DAEMON_VERSION", "relay_daemon.py", r'^DAEMON_VERSION\s*=\s*["\']([^"\']+)["\']'),
    ("GUARD_VERSION", "plugins/agy-gemini-bridge/scripts/agy_guard.py", r'^GUARD_VERSION\s*=\s*["\']([^"\']+)["\']'),
    ("pyproject.toml", "pyproject.toml", r'^version\s*=\s*["\']([^"\']+)["\']'), ("README.md", "README.md", r"release-v(\d+\.\d+\.\d+)"),
    ("CHANGELOG.md", "CHANGELOG.md", r"^## \[(\d+\.\d+\.\d+)\]"), ("AGENTS.md", "plugins/agy-gemini-bridge/rules/AGENTS.md", r"\bv(\d+\.\d+\.\d+)\b"),
    ("SKILL.md", "skills/agy-gemini-bridge/SKILL.md", r"\bv(\d+\.\d+\.\d+)\b"),
)


class _LintCache:
    """Per-run text and AST cache so no file is read or parsed twice."""
    def __init__(self, root: Path) -> None:
        self.root, self.texts, self.asts = root, {}, {}

    def text(self, rel: str) -> Optional[str]:
        if rel not in self.texts and (p := self.root / rel).is_file():
            self.texts[rel] = p.read_text(encoding="utf-8", errors="replace")
        return self.texts.get(rel)

    def ast(self, rel: str) -> Tuple[Optional[ast.AST], Optional[SyntaxError]]:
        if rel not in self.asts and (src := self.text(rel)) is not None:
            try:
                self.asts[rel] = (ast.parse(src, filename=rel), None)
            except SyntaxError as exc:
                self.asts[rel] = (None, exc)
        return self.asts.get(rel, (None, None))


def _is_emoji(cp: int) -> bool: return (0x1F300 <= cp <= 0x1FAFF) or (0x2600 <= cp <= 0x27BF)
def _res(name: str, failures: List[str], **extra: Any) -> Dict[str, Any]: return {"name": name, "ok": not failures, **extra, "failures": failures}


def _list_repo_files(repo_root: Path) -> List[Path]:
    if (repo_root / ".git").exists():
        proc = subprocess.run(["git", "-C", str(repo_root), "ls-files"], capture_output=True, text=True, check=False)
        if proc.returncode == 0:
            return sorted(p for r in proc.stdout.splitlines() if r.strip() for p in (repo_root / r.strip(),) if p.is_file() and p.suffix in HYGIENE_EXTENSIONS)
    out: List[Path] = []
    for dp, dns, fns in os.walk(repo_root):
        dns[:] = [d for d in dns if d not in _SKIP_WALK_DIRS]
        out.extend(Path(dp, fn) for fn in fns if Path(fn).suffix in HYGIENE_EXTENSIONS)
    return sorted(out)


def _collect_import_names(node: ast.AST) -> List[str]:
    return [a.name for a in node.names] if isinstance(node, ast.Import) else ([node.module] if isinstance(node, ast.ImportFrom) and node.module else [])


def _ast_assigned_names(tree: ast.AST, *, top_only: bool = False) -> Set[str]:
    if not top_only:
        return {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
    return {t.id for s in getattr(tree, "body", ()) if isinstance(s, ast.Assign) for t in s.targets if isinstance(t, ast.Name)} | {
        s.target.id for s in getattr(tree, "body", ()) if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name)
    }


def _check_prose_byte_budgets(repo_root: Path, _ctx: Optional[_LintCache] = None) -> Dict[str, Any]:
    details, failures = [], []
    for rel, max_b in PROSE_BYTE_BUDGETS:
        if not (p := repo_root / rel).is_file():
            failures.append(f"prose_byte_budgets: missing {rel}")
            details.append({"path": rel, "exists": False, "bytes": None, "max_bytes": max_b, "ok": False})
        else:
            sz = p.stat().st_size
            if sz > max_b:
                failures.append(f"prose_byte_budgets: {rel} is {sz} B (limit <= {max_b} B)")
            details.append({"path": rel, "exists": True, "bytes": sz, "max_bytes": max_b, "ok": sz <= max_b})
    return _res("prose_byte_budgets", failures, details=details)


def _check_mcp_shim_cap(repo_root: Path, ctx: Optional[_LintCache] = None) -> Dict[str, Any]:
    ctx = ctx or _LintCache(repo_root)
    if (text := ctx.text(MCP_SHIM_REL)) is None:
        return _res("mcp_shim_cap", [f"mcp_shim_cap: missing {MCP_SHIM_REL}"], details={"exists": False})
    failures, lines = [], len(text.splitlines())
    if lines > MCP_SHIM_MAX_LINES:
        failures.append(f"mcp_shim_cap: {MCP_SHIM_REL} has {lines} lines (limit <= {MCP_SHIM_MAX_LINES})")
    tree, err = ctx.ast(MCP_SHIM_REL)
    if err:
        failures.append(f"mcp_shim_cap: invalid AST in {MCP_SHIM_REL}: {err}")
    bad = sorted({m for n in (ast.walk(tree) if tree else ()) for m in _collect_import_names(n) if m in MCP_SHIM_FORBIDDEN_IMPORTS or m.split(".", 1)[0] in MCP_SHIM_FORBIDDEN_IMPORTS})
    if bad:
        failures.append(f"mcp_shim_cap: forbidden imports in {MCP_SHIM_REL}: {bad}")
    return _res("mcp_shim_cap", failures, details={"path": MCP_SHIM_REL, "lines": lines, "max_lines": MCP_SHIM_MAX_LINES, "ast_ok": tree is not None})


def _check_public_repo_hygiene(repo_root: Path, ctx: Optional[_LintCache] = None) -> Dict[str, Any]:
    ctx, files = ctx or _LintCache(repo_root), _list_repo_files(repo_root)
    cjk_hits, emoji_hits, host_hits = [], [], []
    for path in files:
        rel, text = path.relative_to(repo_root).as_posix(), ctx.text(path.relative_to(repo_root).as_posix()) or ""
        if not text.isascii():
            if path.suffix == ".py" and rel in _CJK_EXEMPT_PY_FILES:
                if _EMOJI_RE.search(text): emoji_hits.append(rel)
            elif _CJK_OR_EMOJI_RE.search(text):
                if _EMOJI_RE.search(text): emoji_hits.append(rel)
                if _CJK_RE.search(text): cjk_hits.append(rel)
        if any(p in text for p in _HOST_PREFIXES):
            is_test = path.suffix == ".py" and path.name.startswith("test_")
            host_hits.extend(f"{rel}:{m.group(0)}" for m in _HOST_PATH_RE.finditer(text) if not (is_test and (m.group(1) or m.group(2)) in _SYNTHETIC_FIXTURE_USERS))
    failures = [f"public_repo_hygiene: {t}={len(h)} in {h[:5]}" for t, h in (("CJK_HITS", cjk_hits), ("EMOJI_HITS", emoji_hits), ("HOST_HITS", host_hits)) if h]
    return _res("public_repo_hygiene", failures, details={"scanned_files": len(files), "cjk_hits": len(cjk_hits), "emoji_hits": len(emoji_hits), "host_hits": len(host_hits), "cjk_files": cjk_hits, "emoji_files": emoji_hits, "host_matches": host_hits})


def _top_level_import_nodes(stmts: Sequence[ast.stmt]) -> List[ast.stmt]:
    """Collect module-level imports including top-level try/if guards, skipping defs/classes."""
    found: List[ast.stmt] = []
    for s in stmts:
        if isinstance(s, (ast.Import, ast.ImportFrom)):
            found.append(s)
        elif isinstance(s, (ast.If, ast.With)):
            found.extend(_top_level_import_nodes(s.body) + _top_level_import_nodes(getattr(s, "orelse", ())))
        elif isinstance(s, ast.Try):
            for blk in (s.body, *(h.body for h in s.handlers), s.orelse, s.finalbody):
                found.extend(_top_level_import_nodes(blk))
    return found


def _has_top_level_forbid_candidate(txt: str) -> bool:
    for m in _FAST_FORBID_RE.finditer(txt):
        if not m.group(0)[0].isspace(): return True
        pos = txt.rfind("\n", 0, m.start())
        while pos >= 0:
            prev = txt.rfind("\n", 0, pos)
            ln = txt[prev + 1 : pos]
            if ln.startswith(("def ", "async def ", "class ")): break
            if ln.startswith(("if ", "elif ", "else:", "try:", "except", "finally:", "with ")): return True
            pos = prev
        else:
            return True
    return False


def _check_fast_import_hygiene(repo_root: Path, ctx: Optional[_LintCache] = None) -> Dict[str, Any]:
    ctx, failures, details = ctx or _LintCache(repo_root), [], []
    for rel in FAST_IMPORT_TARGETS:
        if (txt := ctx.text(rel)) is None:
            failures.append(f"fast_import_hygiene: missing {rel}")
            details.append({"path": rel, "ok": False, "bad_imports": []})
            continue
        bad: List[str] = []
        if _has_top_level_forbid_candidate(txt):
            tree, err = ctx.ast(rel)
            if err is not None:
                failures.append(f"fast_import_hygiene: syntax error in {rel}: {err}")
                details.append({"path": rel, "ok": False, "bad_imports": []})
                continue
            bad = sorted({m for st in _top_level_import_nodes(tree.body) for m in _collect_import_names(st) if m in FAST_IMPORT_FORBIDDEN or m.split(".", 1)[0] in FAST_IMPORT_FORBIDDEN})
            if bad: failures.append(f"fast_import_hygiene: eager top-level imports in {rel}: {bad}")
        details.append({"path": rel, "ok": not bad, "bad_imports": bad})

    if (repo_root / "_bridge_util.py").is_file():
        owners: Dict[str, List[str]] = {n: [] for n in _CANONICAL_HELPERS}
        for dp, dns, fns in os.walk(repo_root):
            dns[:] = sorted(d for d in dns if d not in _SKIP_AST_DIRS)
            for fn in sorted(fns):
                if fn.endswith(".py") and not fn.startswith("test_") and fn != "conftest.py":
                    rel_str = Path(dp, fn).relative_to(repo_root).as_posix()
                    if rel_str != "_bridge_util.py" and (txt := ctx.text(rel_str)) and (_CANONICAL_DEF_RE.search(txt) or (txt.startswith("def ") and _CANONICAL_DEF_RE.search("\n" + txt))):
                        py_tree, _ = ctx.ast(rel_str)
                        for n in (py_tree.body if py_tree else ()):
                            if isinstance(n, ast.FunctionDef) and n.name in _CANONICAL_HELPERS: owners[n.name].append(rel_str)
        failures.extend(f"fast_import_hygiene: duplicate/misplaced helper {fn} in {fs}" for fn, fs in sorted(owners.items()) if fs)

    pp_txt = ctx.text("pyproject.toml") or ""
    if (sec := pp_txt.find("py-modules")) >= 0 and (lb := pp_txt.find("[", sec)) >= 0 and (rb := pp_txt.find("]", lb)) > lb:
        missing = sorted({p.stem for p in repo_root.glob("*.py") if not p.name.startswith("test_") and p.name not in ("conftest.py", "__init__.py")} - set(re.findall(r'"([A-Za-z0-9_]+)"', pp_txt[lb:rb])))
        if missing: failures.append(f"fast_import_hygiene: pyproject.toml py-modules missing {missing}")
    return _res("fast_import_hygiene", failures, details=details)


def _check_plugin_schema_integrity(repo_root: Path, ctx: Optional[_LintCache] = None) -> Dict[str, Any]:
    ctx, failures, base, loaded = ctx or _LintCache(repo_root), [], "plugins/agy-gemini-bridge", {}
    for name in ("plugin.json", "mcp_config.json", "hooks.json"):
        rel = f"{base}/{name}"
        if (raw := ctx.text(rel)) is None: failures.append(f"plugin_schema_integrity: missing {rel}")
        else:
            try:
                data = json.loads(raw)
                if isinstance(data, dict): loaded[name] = data
                else: failures.append(f"plugin_schema_integrity: {rel} root must be JSON object")
            except json.JSONDecodeError as exc: failures.append(f"plugin_schema_integrity: invalid JSON in {rel}: {exc}")
    if (p := loaded.get("plugin.json")) is not None:
        rel = f"{base}/plugin.json"
        failures.extend(f"plugin_schema_integrity: {rel} missing non-empty '{k}'" for k in ("name", "displayName", "version", "description", "logo", "suggestedPrompts") if not p.get(k))
        if not isinstance(p.get("suggestedPrompts"), list): failures.append(f"plugin_schema_integrity: {rel} 'suggestedPrompts' must be list")
        failures.extend(f"plugin_schema_integrity: {rel} forbids unsupported field '{k}'" for k in ("commands", "skills") if k in p)
    if (m := loaded.get("mcp_config.json")) is not None:
        rel, srvs = f"{base}/mcp_config.json", m.get("mcpServers")
        if not isinstance(srvs, dict) or not srvs: failures.append(f"plugin_schema_integrity: {rel} requires non-empty 'mcpServers'")
        else: failures.extend(f"plugin_schema_integrity: {rel} server '{k}' missing command/args" for k, c in srvs.items() if not isinstance(c, dict) or not c.get("command") or not isinstance(c.get("args"), list))
    if (h := loaded.get("hooks.json")) is not None:
        rel, g = f"{base}/hooks.json", h.get("agy-gemini-bridge-guard")
        if not isinstance(g, dict): failures.append(f"plugin_schema_integrity: {rel} missing 'agy-gemini-bridge-guard'")
        else: failures.extend(f"plugin_schema_integrity: {rel} missing hook list for '{ev}'" for ev in ("SessionStart", "PreInvocation", "PreToolUse", "PostToolUse", "Stop") if not isinstance(g.get(ev), list) or not g[ev])
    return _res("plugin_schema_integrity", failures)


def _check_airgap_policy_contract(repo_root: Path, ctx: Optional[_LintCache] = None) -> Dict[str, Any]:
    ctx, failures, details = ctx or _LintCache(repo_root), [], {}
    for rel in ("patch_factory.py", "github_mcp.py"):
        if (txt := ctx.text(rel)) is None:
            failures.append(f"airgap_policy_contract: missing {rel}"); details[rel] = {"exists": False}; continue
        has_pol, has_air = ".agy-bridge-policy.toml" in txt, ("airgap" in txt and "load_repo_policy" in txt)
        details[rel] = {"exists": True, "policy_toml_ref": has_pol, "airgap_block": has_air}
        if not has_pol: failures.append(f"airgap_policy_contract: {rel} does not reference .agy-bridge-policy.toml")
        if not has_air: failures.append(f"airgap_policy_contract: {rel} missing airgap policy enforcement")
    return _res("airgap_policy_contract", failures, details=details)


def _check_version_lockstep(repo_root: Path, ctx: Optional[_LintCache] = None) -> Dict[str, Any]:
    ctx = ctx or _LintCache(repo_root)
    versions: Dict[str, Optional[str]] = {k: (m.group(1) if (t := ctx.text(r)) is not None and (m := re.search(p, t, re.M)) else None) for k, r, p in _VERSION_SPECS}
    if (repo_root / "server.json").is_file():
        sm = re.search(r'"version"\s*:\s*"([^"]+)"', ctx.text("server.json") or "")
        versions["server.json"] = sm.group(1) if sm else None
    try:
        ptxt = ctx.text("plugins/agy-gemini-bridge/plugin.json")
        versions["plugin.json"] = str(json.loads(ptxt).get("version") or "") if ptxt is not None else None
    except json.JSONDecodeError: versions["plugin.json"] = None
    for svg in ("architecture.svg", "parallel_streaming_flow.svg", "trigger_hybrid_guard.svg"):
        m_all = re.findall(r"v(\d+\.\d+\.\d+)", stxt) if (stxt := ctx.text(f"assets/{svg}")) is not None else []
        versions[f"assets/{svg}"] = m_all[-1] if m_all else None
    failures, missing = [], [k for k, v in versions.items() if not v]
    if missing: failures.append(f"version_lockstep: missing version in {missing}")
    present = {v for v in versions.values() if v}
    if len(present) > 1 or any(v and v != EXPECTED_LOCKSTEP_VERSION for v in versions.values()): failures.append(f"version_lockstep: expected {EXPECTED_LOCKSTEP_VERSION}, got {versions}")
    elif not present: failures.append("version_lockstep: no versions discovered")
    return _res("version_lockstep", failures, details={"expected": EXPECTED_LOCKSTEP_VERSION, "canonical": EXPECTED_LOCKSTEP_VERSION if present == {EXPECTED_LOCKSTEP_VERSION} and not missing else None, "versions": versions})


def _check_single_extract_js_ssot(repo_root: Path, ctx: Optional[_LintCache] = None) -> Dict[str, Any]:
    """Assert relay_daemon.py does NOT redefine EXTRACT_RESPONSE_MARKDOWN_JS."""
    ctx, failures, redefined, web_defined = ctx or _LintCache(repo_root), [], False, None
    if (r_txt := ctx.text("relay_daemon.py")) is None: failures.append("single_extract_js_ssot: missing relay_daemon.py")
    elif _SSOT_REF_RE.search(r_txt):
        r_tree, r_err = ctx.ast("relay_daemon.py")
        if r_err: failures.append(f"single_extract_js_ssot: invalid AST in relay_daemon.py: {r_err}")
        elif r_tree is not None and _SSOT_EXTRACT_SYMBOL in _ast_assigned_names(r_tree):
            redefined = True; failures.append(f"single_extract_js_ssot: relay_daemon.py redefines {_SSOT_EXTRACT_SYMBOL}")
    if (w_txt := ctx.text("web_relay.py")) is not None:
        if len(w_txt) > 50_000 and (m := _SSOT_TOP_RE.search(w_txt)) and w_txt[:m.start()].count('"""') % 2 == 0 and w_txt[:m.start()].count("'''") % 2 == 0:
            web_defined = True
        else:
            w_tree, w_err = ctx.ast("web_relay.py")
            if w_err: failures.append(f"single_extract_js_ssot: invalid AST in web_relay.py: {w_err}")
            elif w_tree is not None and not (web_defined := _SSOT_EXTRACT_SYMBOL in _ast_assigned_names(w_tree, top_only=True)):
                failures.append(f"single_extract_js_ssot: web_relay.py missing canonical {_SSOT_EXTRACT_SYMBOL}")
    return _res("single_extract_js_ssot", failures, details={"redefined_in_relay_daemon": redefined, "defined_in_web_relay": web_defined})


def _extract_tool_names_from_ast(tree: ast.AST) -> List[str]:
    names: List[str] = []
    for n in getattr(tree, "body", ()):
        val = n.value if (isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id in ("TOOL_DEFINITIONS", "MCP_TOOLS") for t in n.targets)) or (isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and n.target.id in ("TOOL_DEFINITIONS", "MCP_TOOLS")) else None
        if isinstance(val, (ast.List, ast.Tuple)):
            for elt in val.elts:
                if isinstance(elt, ast.Dict):
                    names.extend(v.value for k, v in zip(elt.keys, elt.values) if isinstance(k, ast.Constant) and k.value == "name" and isinstance(v, ast.Constant) and isinstance(v.value, str))
    return names


def _check_mcp_tool_cap_yagni(repo_root: Path, ctx: Optional[_LintCache] = None) -> Dict[str, Any]:
    """Assert mcp_server.py / bridge.py exposes <= 8 MCP tools with zero tool_lookup bloat."""
    ctx, failures, tool_names, bloat_hits = ctx or _LintCache(repo_root), [], [], []
    for rel, required in (("plugins/agy-gemini-bridge/scripts/mcp_server.py", True), ("bridge.py", False)):
        if (txt := ctx.text(rel)) is None:
            if required: failures.append(f"mcp_tool_cap_yagni: missing {rel}")
            continue
        if "tool_lookup" in txt and _BLOAT_RE.search(txt): bloat_hits.append(rel)
        if "TOOL_DEFINITIONS" in txt or "MCP_TOOLS" in txt:
            if len(txt) > 20_000 and (blk := _TOOLS_BLOCK_RE.search(txt)):
                try:
                    tool_names.extend(_extract_tool_names_from_ast(ast.parse(blk.group(0), filename=rel))); continue
                except SyntaxError: pass
            tree, err = ctx.ast(rel)
            if err: failures.append(f"mcp_tool_cap_yagni: invalid AST in {rel}: {err}")
            elif tree is not None: tool_names.extend(_extract_tool_names_from_ast(tree))
    if len(tool_names) > MCP_TOOL_CAP: failures.append(f"mcp_tool_cap_yagni: {len(tool_names)} MCP tools exceed cap <= {MCP_TOOL_CAP}: {tool_names}")
    if "tool_lookup" in tool_names or bloat_hits: failures.append(f"mcp_tool_cap_yagni: forbidden tool_lookup meta-tool bloat in {sorted(set(bloat_hits)) or tool_names}")
    return _res("mcp_tool_cap_yagni", failures, details={"tool_count": len(tool_names), "cap": MCP_TOOL_CAP, "tools": tool_names, "bloat_hits": bloat_hits})


def _check_no_unscoped_send_stop_selectors(repo_root: Path, ctx: Optional[_LintCache] = None) -> Dict[str, Any]:
    """Assert web_relay.py & relay_daemon.py delegate Send/Stop controls to gemini_dom_js.py."""
    ctx, failures, hits = ctx or _LintCache(repo_root), [], {}
    d_tree, d_err = ctx.ast("gemini_dom_js.py")
    if d_tree is None and d_err is None: failures.append("no_unscoped_send_stop_selectors: missing gemini_dom_js.py")
    elif d_err: failures.append(f"no_unscoped_send_stop_selectors: invalid AST in gemini_dom_js.py: {d_err}")
    elif "COMPOSER_CONTROLS_JS" not in _ast_assigned_names(d_tree, top_only=True): failures.append("no_unscoped_send_stop_selectors: gemini_dom_js.py missing COMPOSER_CONTROLS_JS")
    for rel in ("web_relay.py", "relay_daemon.py"):
        if (txt := ctx.text(rel)) is not None and _UNSCOPED_SEND_STOP_RE.search(txt):
            matched = [i for i, line in enumerate(txt.splitlines(), 1) if _UNSCOPED_SEND_STOP_RE.search(line)]
            hits[rel] = matched; failures.append(f"no_unscoped_send_stop_selectors: {rel} contains unscoped Send/Stop selectors at lines {matched}")
    return _res("no_unscoped_send_stop_selectors", failures, details={"hits": hits, "has_ssot": (repo_root / "gemini_dom_js.py").is_file()})


check_no_unscoped_send_stop_selectors = _check_no_unscoped_send_stop_selectors
_CHECK_FUNCS: Tuple[Callable[[Path, Optional[_LintCache]], Dict[str, Any]], ...] = (
    _check_prose_byte_budgets, _check_mcp_shim_cap, _check_public_repo_hygiene, _check_fast_import_hygiene,
    _check_plugin_schema_integrity, _check_airgap_policy_contract, _check_single_extract_js_ssot,
    _check_mcp_tool_cap_yagni, _check_no_unscoped_send_stop_selectors,
)


def run_lint(repo_root: Path, *, check_version_lockstep: bool = True) -> Dict[str, Any]:
    """Run all structural invariant checks on repo_root."""
    root = Path(repo_root).resolve()
    ctx = _LintCache(root)
    checks = [fn(root, ctx) for fn in _CHECK_FUNCS] + ([_check_version_lockstep(root, ctx)] if check_version_lockstep else [])
    failures = [f for chk in checks for f in (chk.get("failures") or ())]
    passed = sum(1 for c in checks if c["ok"])
    return {"ok": not failures, "repo_root": str(root), "checks": checks, "failures": failures, "summary": {"total_checks": len(checks), "passed": passed, "failed": len(checks) - passed, "version_lockstep_checked": check_version_lockstep}}


def cmd_lint(args: argparse.Namespace) -> int:
    """CLI handler for `agy-bridge lint`."""
    report = run_lint(Path(getattr(args, "repo", None) or str(Path(__file__).resolve().parent)), check_version_lockstep=not bool(getattr(args, "skip_version_lockstep", False)))
    if getattr(args, "json", False): print(json.dumps(report, indent=2))
    else:
        s = report["summary"]
        print("\n".join([f"bridge_lint: {'PASS' if report['ok'] else 'FAIL'} ({s['passed']}/{s['total_checks']} checks)", *(f"  [{'PASS' if c['ok'] else 'FAIL'}] {c['name']}" for c in report["checks"]), *(f"  - {f}" for f in report["failures"])]))
    return 0 if report["ok"] else 2


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Structural invariant linter for agy-gemini-bridge")
    p.add_argument("--repo", default=str(Path(__file__).resolve().parent), help="Repository root path")
    p.add_argument("--json", action="store_true", default=False, help="Emit structured JSON report")
    p.add_argument("--skip-version-lockstep", action="store_true", default=False, help="Skip cross-module version lockstep check")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int: return cmd_lint(build_parser().parse_args(argv))
if __name__ == "__main__": sys.exit(main())
