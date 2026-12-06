#!/usr/bin/env python3
"""Structural invariant linter replacing deleted agent-facing prose."""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

EXPECTED_LOCKSTEP_VERSION = "3.2.0"
MCP_TOOL_CAP = 8
_SSOT_EXTRACT_SYMBOL = "EXTRACT_RESPONSE_MARKDOWN_JS"

PROSE_BYTE_BUDGETS: Tuple[Tuple[str, int], ...] = (
    ("plugins/agy-gemini-bridge/rules/AGENTS.md", 1800),
    ("skills/agy-gemini-bridge/SKILL.md", 3500),
    ("plugins/agy-gemini-bridge/skills/bridge/SKILL.md", 1800),
)

MCP_SHIM_REL = "plugins/agy-gemini-bridge/scripts/mcp_shim.py"
MCP_SHIM_MAX_LINES = 120
MCP_SHIM_FORBIDDEN_IMPORTS = frozenset({"bridge", "autopilot", "web_relay", "playwright"})

FAST_IMPORT_TARGETS = (
    "pool_router.py",
    "plugins/agy-gemini-bridge/scripts/agy_guard.py",
)
FAST_IMPORT_FORBIDDEN = frozenset({"web_relay", "playwright", "urllib.request"})

HYGIENE_EXTENSIONS = frozenset({".py", ".md", ".json", ".toml", ".svg", ".sh"})
_SKIP_WALK_DIRS = frozenset({".git", "__pycache__", ".pytest_cache", "dist", "build", "node_modules"})

# Bilingual UI selectors, classifier terms, and fixture files intentionally carry CJK tokens.
_CJK_EXEMPT_PY_FILES = frozenset({
    "analytics.py",
    "relay_daemon.py",
    "web_relay.py",
    "plugins/agy-gemini-bridge/scripts/agy_guard.py",
    "test_analytics.py",
    "test_autopilot_and_mcp.py",
    "test_bridge.py",
    "test_guard.py",
    "test_guard_ops.py",
    "test_usage_and_autotriggers.py",
    "test_v210_guard_trigger.py",
})
_SYNTHETIC_FIXTURE_USERS = frozenset({"alice", "bob", "user", "dev"})

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_HOST_PATH_RE = re.compile(
    r"(?:/ho"
    + r"me/([A-Za-z0-9._-]+)|/Use"
    + r"rs/([A-Za-z0-9._-]+)|/tm"
    + r"p/wt-|192\.168\.\d+\.\d+)"
)


def _is_emoji(cp: int) -> bool:
    return (0x1F300 <= cp <= 0x1FAFF) or (0x2600 <= cp <= 0x27BF)


def _list_repo_files(repo_root: Path) -> List[Path]:
    git_dir = repo_root / ".git"
    if git_dir.exists():
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "ls-files"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            files: List[Path] = []
            for rel in proc.stdout.splitlines():
                rel = rel.strip()
                if not rel:
                    continue
                p = repo_root / rel
                if p.is_file() and p.suffix in HYGIENE_EXTENSIONS:
                    files.append(p)
            return sorted(files)

    out: List[Path] = []
    for path in repo_root.rglob("*"):
        if not path.is_file() or path.suffix not in HYGIENE_EXTENSIONS:
            continue
        if any(part in _SKIP_WALK_DIRS for part in path.relative_to(repo_root).parts):
            continue
        out.append(path)
    return sorted(out)


def _check_prose_byte_budgets(repo_root: Path) -> Dict[str, Any]:
    details: List[Dict[str, Any]] = []
    failures: List[str] = []
    for rel, max_bytes in PROSE_BYTE_BUDGETS:
        target = repo_root / rel
        if not target.is_file():
            failures.append(f"prose_byte_budgets: missing {rel}")
            details.append({"path": rel, "exists": False, "bytes": None, "max_bytes": max_bytes, "ok": False})
            continue
        size = len(target.read_bytes())
        ok = size <= max_bytes
        if not ok:
            failures.append(f"prose_byte_budgets: {rel} is {size} B (limit <= {max_bytes} B)")
        details.append({"path": rel, "exists": True, "bytes": size, "max_bytes": max_bytes, "ok": ok})
    return {"name": "prose_byte_budgets", "ok": not failures, "details": details, "failures": failures}


def _collect_import_names(node: ast.AST) -> List[str]:
    names: List[str] = []
    if isinstance(node, ast.Import):
        for alias in node.names:
            names.append(alias.name)
    elif isinstance(node, ast.ImportFrom) and node.module:
        names.append(node.module)
    return names


def _check_mcp_shim_cap(repo_root: Path) -> Dict[str, Any]:
    target = repo_root / MCP_SHIM_REL
    failures: List[str] = []
    if not target.is_file():
        failures.append(f"mcp_shim_cap: missing {MCP_SHIM_REL}")
        return {"name": "mcp_shim_cap", "ok": False, "details": {"exists": False}, "failures": failures}

    text = target.read_text(encoding="utf-8")
    lines = len(text.splitlines())
    if lines > MCP_SHIM_MAX_LINES:
        failures.append(f"mcp_shim_cap: {MCP_SHIM_REL} has {lines} lines (limit <= {MCP_SHIM_MAX_LINES})")

    bad_imports: List[str] = []
    ast_ok = True
    try:
        tree = ast.parse(text, filename=MCP_SHIM_REL)
    except SyntaxError as exc:
        ast_ok = False
        failures.append(f"mcp_shim_cap: invalid AST in {MCP_SHIM_REL}: {exc}")
        tree = None

    if tree is not None:
        for node in ast.walk(tree):
            for mod in _collect_import_names(node):
                root_mod = mod.split(".", 1)[0]
                if mod in MCP_SHIM_FORBIDDEN_IMPORTS or root_mod in MCP_SHIM_FORBIDDEN_IMPORTS:
                    bad_imports.append(mod)
    if bad_imports:
        failures.append(f"mcp_shim_cap: forbidden imports in {MCP_SHIM_REL}: {sorted(set(bad_imports))}")

    return {
        "name": "mcp_shim_cap",
        "ok": not failures,
        "details": {"path": MCP_SHIM_REL, "lines": lines, "max_lines": MCP_SHIM_MAX_LINES, "ast_ok": ast_ok},
        "failures": failures,
    }


def _check_public_repo_hygiene(repo_root: Path) -> Dict[str, Any]:
    files = _list_repo_files(repo_root)
    cjk_hits: List[str] = []
    emoji_hits: List[str] = []
    host_hits: List[str] = []

    for path in files:
        rel = path.relative_to(repo_root).as_posix()
        text = path.read_text(encoding="utf-8", errors="replace")

        if any(_is_emoji(ord(ch)) for ch in text):
            emoji_hits.append(rel)

        allow_cjk = path.suffix == ".py" and rel in _CJK_EXEMPT_PY_FILES
        if not allow_cjk and _CJK_RE.search(text):
            cjk_hits.append(rel)

        is_test_py = path.suffix == ".py" and Path(rel).name.startswith("test_")
        for m in _HOST_PATH_RE.finditer(text):
            user = m.group(1) or m.group(2)
            if is_test_py and user and user in _SYNTHETIC_FIXTURE_USERS:
                continue
            host_hits.append(f"{rel}:{m.group(0)}")

    failures: List[str] = []
    if cjk_hits:
        failures.append(f"public_repo_hygiene: CJK_HITS={len(cjk_hits)} in {cjk_hits[:5]}")
    if emoji_hits:
        failures.append(f"public_repo_hygiene: EMOJI_HITS={len(emoji_hits)} in {emoji_hits[:5]}")
    if host_hits:
        failures.append(f"public_repo_hygiene: HOST_HITS={len(host_hits)} in {host_hits[:5]}")

    return {
        "name": "public_repo_hygiene",
        "ok": not failures,
        "details": {
            "scanned_files": len(files),
            "cjk_hits": len(cjk_hits),
            "emoji_hits": len(emoji_hits),
            "host_hits": len(host_hits),
            "cjk_files": cjk_hits,
            "emoji_files": emoji_hits,
            "host_matches": host_hits,
        },
        "failures": failures,
    }


def _top_level_import_nodes(stmts: Sequence[ast.stmt]) -> List[ast.stmt]:
    """Collect module-level imports including top-level try/if guards, skipping defs/classes."""
    found: List[ast.stmt] = []
    for stmt in stmts:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            found.append(stmt)
        elif isinstance(stmt, (ast.If, ast.With)):
            found.extend(_top_level_import_nodes(stmt.body))
            found.extend(_top_level_import_nodes(getattr(stmt, "orelse", ())))
        elif isinstance(stmt, ast.Try):
            found.extend(_top_level_import_nodes(stmt.body))
            for handler in stmt.handlers:
                found.extend(_top_level_import_nodes(handler.body))
            found.extend(_top_level_import_nodes(stmt.orelse))
            found.extend(_top_level_import_nodes(stmt.finalbody))
    return found


def _check_fast_import_hygiene(repo_root: Path) -> Dict[str, Any]:
    failures: List[str] = []
    details: List[Dict[str, Any]] = []
    for rel in FAST_IMPORT_TARGETS:
        target = repo_root / rel
        if not target.is_file():
            failures.append(f"fast_import_hygiene: missing {rel}")
            details.append({"path": rel, "ok": False, "bad_imports": []})
            continue
        text = target.read_text(encoding="utf-8")
        try:
            tree = ast.parse(text, filename=rel)
        except SyntaxError as exc:
            failures.append(f"fast_import_hygiene: syntax error in {rel}: {exc}")
            details.append({"path": rel, "ok": False, "bad_imports": []})
            continue

        bad: List[str] = []
        for stmt in _top_level_import_nodes(tree.body):
            for mod in _collect_import_names(stmt):
                root_mod = mod.split(".", 1)[0]
                if mod in FAST_IMPORT_FORBIDDEN or root_mod in FAST_IMPORT_FORBIDDEN:
                    bad.append(mod)
        if bad:
            failures.append(f"fast_import_hygiene: eager top-level imports in {rel}: {sorted(set(bad))}")
        details.append({"path": rel, "ok": not bad, "bad_imports": sorted(set(bad))})

    # Enforce single-definition canonical helpers in _bridge_util.py when present
    if (repo_root / "_bridge_util.py").is_file():
        canonical_helpers = frozenset({
            "_atomic_write_text",
            "_atomic_write_json",
            "_is_flock_held",
            "_pid_alive",
            "_parse_iso_epoch",
            "classify_task_scenario",
            "iter_jsonl",
            "_extract_account_index",
            "_probe_tcp_loopback",
            "_parse_proc_stat_entry",
            "_parse_proc_cmdline_conversation",
            "_resolve_agy_ancestor_identity",
            "_utc_now_iso",
            "_local_today_str",
            "_loopback_opener",
            "_playwright_available",
            "_rotate_funnel_if_needed",
            "_fmt_int",
        })
        skip_parts = {".git", "__pycache__", "bridge_work", "telemetry", ".pytest_cache"}
        owners: Dict[str, List[str]] = {name: [] for name in canonical_helpers}
        for py_file in sorted(repo_root.rglob("*.py")):
            rel_p = py_file.relative_to(repo_root)
            if set(rel_p.parts) & skip_parts:
                continue
            if py_file.name.startswith("test_") or py_file.name == "conftest.py":
                continue
            try:
                py_tree = ast.parse(py_file.read_text(encoding="utf-8", errors="replace"), filename=str(rel_p))
            except SyntaxError:
                continue
            for node in py_tree.body:
                if isinstance(node, ast.FunctionDef) and node.name in canonical_helpers:
                    owners[node.name].append(str(rel_p))
        for fn_name, files in sorted(owners.items()):
            if len(files) > 1 or (len(files) == 1 and files[0] != "_bridge_util.py"):
                failures.append(f"fast_import_hygiene: duplicate/misplaced helper {fn_name} in {files}")

    # Enforce pyproject.toml py-modules lists every root-level prod .py module
    pp_path = repo_root / "pyproject.toml"
    if pp_path.is_file():
        pp_txt = pp_path.read_text(encoding="utf-8", errors="replace")
        sec = pp_txt.find("py-modules")
        if sec >= 0:
            lb = pp_txt.find("[", sec)
            rb = pp_txt.find("]", lb)
            if lb >= 0 and rb > lb:
                declared = set(re.findall(r'"([A-Za-z0-9_]+)"', pp_txt[lb:rb]))
                root_mods = {
                    p.stem
                    for p in repo_root.glob("*.py")
                    if not p.name.startswith("test_") and p.name not in ("conftest.py", "__init__.py")
                }
                missing_mods = sorted(root_mods - declared)
                if missing_mods:
                    failures.append(f"fast_import_hygiene: pyproject.toml py-modules missing {missing_mods}")

    return {"name": "fast_import_hygiene", "ok": not failures, "details": details, "failures": failures}


def _load_json_dict(path: Path, rel: str, failures: List[str]) -> Optional[Dict[str, Any]]:
    if not path.is_file():
        failures.append(f"plugin_schema_integrity: missing {rel}")
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        failures.append(f"plugin_schema_integrity: invalid JSON in {rel}: {exc}")
        return None
    if not isinstance(data, dict):
        failures.append(f"plugin_schema_integrity: {rel} root must be JSON object")
        return None
    return data


def _check_plugin_schema_integrity(repo_root: Path) -> Dict[str, Any]:
    failures: List[str] = []
    base = repo_root / "plugins" / "agy-gemini-bridge"

    plugin_rel = "plugins/agy-gemini-bridge/plugin.json"
    plugin_data = _load_json_dict(base / "plugin.json", plugin_rel, failures)
    if plugin_data is not None:
        req_keys = ("name", "displayName", "version", "description", "logo", "suggestedPrompts")
        for key in req_keys:
            if not plugin_data.get(key):
                failures.append(f"plugin_schema_integrity: {plugin_rel} missing non-empty '{key}'")
        if not isinstance(plugin_data.get("suggestedPrompts"), list):
            failures.append(f"plugin_schema_integrity: {plugin_rel} 'suggestedPrompts' must be list")
        for bad_key in ("commands", "skills"):
            if bad_key in plugin_data:
                failures.append(f"plugin_schema_integrity: {plugin_rel} forbids unsupported field '{bad_key}'")

    mcp_rel = "plugins/agy-gemini-bridge/mcp_config.json"
    mcp_data = _load_json_dict(base / "mcp_config.json", mcp_rel, failures)
    if mcp_data is not None:
        servers = mcp_data.get("mcpServers")
        if not isinstance(servers, dict) or not servers:
            failures.append(f"plugin_schema_integrity: {mcp_rel} requires non-empty 'mcpServers'")
        else:
            for srv_name, srv_cfg in servers.items():
                if not isinstance(srv_cfg, dict) or not srv_cfg.get("command") or not isinstance(srv_cfg.get("args"), list):
                    failures.append(f"plugin_schema_integrity: {mcp_rel} server '{srv_name}' missing command/args")

    hooks_rel = "plugins/agy-gemini-bridge/hooks.json"
    hooks_data = _load_json_dict(base / "hooks.json", hooks_rel, failures)
    if hooks_data is not None:
        guard_hooks = hooks_data.get("agy-gemini-bridge-guard")
        if not isinstance(guard_hooks, dict):
            failures.append(f"plugin_schema_integrity: {hooks_rel} missing 'agy-gemini-bridge-guard'")
        else:
            for ev in ("SessionStart", "PreInvocation", "PreToolUse", "PostToolUse", "Stop"):
                if not isinstance(guard_hooks.get(ev), list) or not guard_hooks[ev]:
                    failures.append(f"plugin_schema_integrity: {hooks_rel} missing hook list for '{ev}'")

    return {"name": "plugin_schema_integrity", "ok": not failures, "failures": failures}


def _check_airgap_policy_contract(repo_root: Path) -> Dict[str, Any]:
    failures: List[str] = []
    details: Dict[str, Any] = {}
    for rel in ("patch_factory.py", "github_mcp.py"):
        target = repo_root / rel
        if not target.is_file():
            failures.append(f"airgap_policy_contract: missing {rel}")
            details[rel] = {"exists": False}
            continue
        text = target.read_text(encoding="utf-8")
        has_policy_file = ".agy-bridge-policy.toml" in text
        has_airgap_block = "airgap" in text and ("load_repo_policy" in text)
        details[rel] = {"exists": True, "policy_toml_ref": has_policy_file, "airgap_block": has_airgap_block}
        if not has_policy_file:
            failures.append(f"airgap_policy_contract: {rel} does not reference .agy-bridge-policy.toml")
        if not has_airgap_block:
            failures.append(f"airgap_policy_contract: {rel} missing airgap policy enforcement")
    return {"name": "airgap_policy_contract", "ok": not failures, "details": details, "failures": failures}


def _extract_regex_version(path: Path, pattern: str) -> Optional[str]:
    if not path.is_file():
        return None
    m = re.search(pattern, path.read_text(encoding="utf-8"), re.MULTILINE)
    return m.group(1) if m else None


def _check_version_lockstep(repo_root: Path) -> Dict[str, Any]:
    versions: Dict[str, Optional[str]] = {
        "BRIDGE_VERSION": _extract_regex_version(repo_root / "bridge.py", r'^BRIDGE_VERSION\s*=\s*["\']([^"\']+)["\']'),
        "AUTOPILOT_VERSION": _extract_regex_version(repo_root / "autopilot.py", r'^AUTOPILOT_VERSION\s*=\s*["\']([^"\']+)["\']'),
        "GUARD_OPS_VERSION": _extract_regex_version(repo_root / "guard_ops.py", r'^GUARD_OPS_VERSION\s*=\s*["\']([^"\']+)["\']'),
        "DX_OPS_VERSION": _extract_regex_version(repo_root / "dx_ops.py", r'^DX_OPS_VERSION\s*=\s*["\']([^"\']+)["\']'),
        "SERVER_VERSION": _extract_regex_version(
            repo_root / "plugins/agy-gemini-bridge/scripts/mcp_server.py",
            r'^SERVER_VERSION\s*=\s*["\']([^"\']+)["\']',
        ),
        "DAEMON_VERSION": _extract_regex_version(repo_root / "relay_daemon.py", r'^DAEMON_VERSION\s*=\s*["\']([^"\']+)["\']'),
        "GUARD_VERSION": _extract_regex_version(
            repo_root / "plugins/agy-gemini-bridge/scripts/agy_guard.py",
            r'^GUARD_VERSION\s*=\s*["\']([^"\']+)["\']',
        ),
        "pyproject.toml": _extract_regex_version(repo_root / "pyproject.toml", r'^version\s*=\s*["\']([^"\']+)["\']'),
        **(
            {"server.json": _extract_regex_version(repo_root / "server.json", r'"version"\s*:\s*"([^"]+)"')}
            if (repo_root / "server.json").is_file()
            else {}
        ),
        "README.md": _extract_regex_version(repo_root / "README.md", r"release-v(\d+\.\d+\.\d+)"),
        "CHANGELOG.md": _extract_regex_version(repo_root / "CHANGELOG.md", r"^## \[(\d+\.\d+\.\d+)\]"),
        "AGENTS.md": _extract_regex_version(
            repo_root / "plugins/agy-gemini-bridge/rules/AGENTS.md",
            r"\bv(\d+\.\d+\.\d+)\b",
        ),
        "SKILL.md": _extract_regex_version(
            repo_root / "skills/agy-gemini-bridge/SKILL.md",
            r"\bv(\d+\.\d+\.\d+)\b",
        ),
    }

    plugin_path = repo_root / "plugins/agy-gemini-bridge/plugin.json"
    if plugin_path.is_file():
        try:
            versions["plugin.json"] = str(json.loads(plugin_path.read_text(encoding="utf-8")).get("version") or "")
        except json.JSONDecodeError:
            versions["plugin.json"] = None
    else:
        versions["plugin.json"] = None

    svg_dir = repo_root / "assets"
    versioned_svgs = ("architecture.svg", "parallel_streaming_flow.svg", "trigger_hybrid_guard.svg")
    for svg_name in versioned_svgs:
        svg_path = svg_dir / svg_name
        if svg_path.is_file():
            m_all = re.findall(r"v(\d+\.\d+\.\d+)", svg_path.read_text(encoding="utf-8"))
            versions[f"assets/{svg_name}"] = m_all[-1] if m_all else None
        else:
            versions[f"assets/{svg_name}"] = None

    failures: List[str] = []
    missing = [k for k, v in versions.items() if not v]
    if missing:
        failures.append(f"version_lockstep: missing version in {missing}")
    present_vals: Set[str] = {v for v in versions.values() if v}
    mismatched = {k: v for k, v in versions.items() if v and v != EXPECTED_LOCKSTEP_VERSION}
    if len(present_vals) > 1 or mismatched:
        failures.append(
            f"version_lockstep: expected {EXPECTED_LOCKSTEP_VERSION}, got {versions}"
        )
    elif not present_vals:
        failures.append("version_lockstep: no versions discovered")

    canonical = (
        EXPECTED_LOCKSTEP_VERSION
        if present_vals == {EXPECTED_LOCKSTEP_VERSION} and not missing
        else None
    )
    return {
        "name": "version_lockstep",
        "ok": not failures,
        "details": {"expected": EXPECTED_LOCKSTEP_VERSION, "canonical": canonical, "versions": versions},
        "failures": failures,
    }


def _ast_assigned_names(tree: ast.AST) -> Set[str]:
    names: Set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.add(node.id)
    return names


def _check_single_extract_js_ssot(repo_root: Path) -> Dict[str, Any]:
    """Assert relay_daemon.py does NOT redefine EXTRACT_RESPONSE_MARKDOWN_JS."""
    failures: List[str] = []
    relay_path = repo_root / "relay_daemon.py"
    web_path = repo_root / "web_relay.py"
    redefined_in_daemon = False
    web_defined: Optional[bool] = None

    if not relay_path.is_file():
        failures.append("single_extract_js_ssot: missing relay_daemon.py")
    else:
        try:
            tree = ast.parse(relay_path.read_text(encoding="utf-8"), filename="relay_daemon.py")
            redefined_in_daemon = _SSOT_EXTRACT_SYMBOL in _ast_assigned_names(tree)
            if redefined_in_daemon:
                failures.append(
                    f"single_extract_js_ssot: relay_daemon.py redefines {_SSOT_EXTRACT_SYMBOL}"
                )
        except SyntaxError as exc:
            failures.append(f"single_extract_js_ssot: invalid AST in relay_daemon.py: {exc}")

    if web_path.is_file():
        try:
            w_tree = ast.parse(web_path.read_text(encoding="utf-8"), filename="web_relay.py")
            web_defined = _SSOT_EXTRACT_SYMBOL in _ast_assigned_names(w_tree)
            if not web_defined:
                failures.append(
                    f"single_extract_js_ssot: web_relay.py missing canonical {_SSOT_EXTRACT_SYMBOL}"
                )
        except SyntaxError as exc:
            failures.append(f"single_extract_js_ssot: invalid AST in web_relay.py: {exc}")

    return {
        "name": "single_extract_js_ssot",
        "ok": not failures,
        "details": {"redefined_in_relay_daemon": redefined_in_daemon, "defined_in_web_relay": web_defined},
        "failures": failures,
    }


def _extract_tool_names_from_ast(tree: ast.AST) -> List[str]:
    names: List[str] = []
    for node in getattr(tree, "body", ()):
        target_id: Optional[str] = None
        value_node: Optional[ast.AST] = None
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id in ("TOOL_DEFINITIONS", "MCP_TOOLS"):
                    target_id = t.id
                    value_node = node.value
                    break
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.target.id in ("TOOL_DEFINITIONS", "MCP_TOOLS"):
                target_id = node.target.id
                value_node = node.value
        if target_id and isinstance(value_node, (ast.List, ast.Tuple)):
            for elt in value_node.elts:
                if isinstance(elt, ast.Dict):
                    for k_node, v_node in zip(elt.keys, elt.values):
                        if (
                            isinstance(k_node, ast.Constant)
                            and k_node.value == "name"
                            and isinstance(v_node, ast.Constant)
                            and isinstance(v_node.value, str)
                        ):
                            names.append(v_node.value)
    return names


def _check_mcp_tool_cap_yagni(repo_root: Path) -> Dict[str, Any]:
    """Assert mcp_server.py / bridge.py exposes <= 8 MCP tools with zero tool_lookup bloat."""
    failures: List[str] = []
    mcp_rel = "plugins/agy-gemini-bridge/scripts/mcp_server.py"
    mcp_path = repo_root / mcp_rel
    bridge_path = repo_root / "bridge.py"
    tool_names: List[str] = []
    bloat_hits: List[str] = []
    bloat_re = re.compile(r"\bdef\s+tool_lookup\b|[\"']tool_lookup[\"']")

    if not mcp_path.is_file():
        failures.append(f"mcp_tool_cap_yagni: missing {mcp_rel}")
    else:
        mcp_text = mcp_path.read_text(encoding="utf-8")
        if bloat_re.search(mcp_text):
            bloat_hits.append(mcp_rel)
        try:
            tree = ast.parse(mcp_text, filename=mcp_rel)
            tool_names = _extract_tool_names_from_ast(tree)
        except SyntaxError as exc:
            failures.append(f"mcp_tool_cap_yagni: invalid AST in {mcp_rel}: {exc}")

    if bridge_path.is_file():
        b_text = bridge_path.read_text(encoding="utf-8")
        if bloat_re.search(b_text):
            bloat_hits.append("bridge.py")
        try:
            b_tree = ast.parse(b_text, filename="bridge.py")
            b_tools = _extract_tool_names_from_ast(b_tree)
            if b_tools:
                tool_names.extend(b_tools)
        except SyntaxError as exc:
            failures.append(f"mcp_tool_cap_yagni: invalid AST in bridge.py: {exc}")

    if len(tool_names) > MCP_TOOL_CAP:
        failures.append(
            f"mcp_tool_cap_yagni: {len(tool_names)} MCP tools exceed cap <= {MCP_TOOL_CAP}: {tool_names}"
        )
    if "tool_lookup" in tool_names or bloat_hits:
        failures.append(
            f"mcp_tool_cap_yagni: forbidden tool_lookup meta-tool bloat in {sorted(set(bloat_hits)) or tool_names}"
        )

    return {
        "name": "mcp_tool_cap_yagni",
        "ok": not failures,
        "details": {"tool_count": len(tool_names), "cap": MCP_TOOL_CAP, "tools": tool_names, "bloat_hits": bloat_hits},
        "failures": failures,
    }


_UNSCOPED_SEND_STOP_RE = re.compile(
    r'button\[aria-label\*="(?:Send|Stop|\u53d1\u9001|\u505c\u6b62)'
    r'|button\[data-test-id="(?:send-button|stop-button)"\]'
    r'|button\.send-button'
    r'|\.stop-generating-button'
)


def _check_no_unscoped_send_stop_selectors(repo_root: Path) -> Dict[str, Any]:
    """Assert web_relay.py & relay_daemon.py delegate Send/Stop controls to gemini_dom_js.py."""
    failures: List[str] = []
    dom_path = repo_root / "gemini_dom_js.py"
    if not dom_path.is_file():
        failures.append("no_unscoped_send_stop_selectors: missing gemini_dom_js.py")
    else:
        try:
            d_tree = ast.parse(dom_path.read_text(encoding="utf-8"), filename="gemini_dom_js.py")
            if "COMPOSER_CONTROLS_JS" not in _ast_assigned_names(d_tree):
                failures.append("no_unscoped_send_stop_selectors: gemini_dom_js.py missing COMPOSER_CONTROLS_JS")
        except SyntaxError as exc:
            failures.append(f"no_unscoped_send_stop_selectors: invalid AST in gemini_dom_js.py: {exc}")

    hits: Dict[str, List[int]] = {}
    for rel in ("web_relay.py", "relay_daemon.py"):
        fpath = repo_root / rel
        if not fpath.is_file():
            continue
        matched_lines: List[int] = []
        for lineno, line in enumerate(fpath.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
            if _UNSCOPED_SEND_STOP_RE.search(line):
                matched_lines.append(lineno)
        if matched_lines:
            hits[rel] = matched_lines
            failures.append(
                f"no_unscoped_send_stop_selectors: {rel} contains unscoped Send/Stop selectors at lines {matched_lines}"
            )

    return {
        "name": "no_unscoped_send_stop_selectors",
        "ok": not failures,
        "details": {"hits": hits, "has_ssot": dom_path.is_file()},
        "failures": failures,
    }


check_no_unscoped_send_stop_selectors = _check_no_unscoped_send_stop_selectors


def run_lint(repo_root: Path, *, check_version_lockstep: bool = True) -> Dict[str, Any]:
    """Run all structural invariant checks on repo_root."""
    root = Path(repo_root).resolve()
    checks = [
        _check_prose_byte_budgets(root),
        _check_mcp_shim_cap(root),
        _check_public_repo_hygiene(root),
        _check_fast_import_hygiene(root),
        _check_plugin_schema_integrity(root),
        _check_airgap_policy_contract(root),
        _check_single_extract_js_ssot(root),
        _check_mcp_tool_cap_yagni(root),
        _check_no_unscoped_send_stop_selectors(root),
    ]
    if check_version_lockstep:
        checks.append(_check_version_lockstep(root))

    failures: List[str] = []
    for chk in checks:
        failures.extend(chk.get("failures") or [])

    passed = sum(1 for c in checks if c["ok"])
    return {
        "ok": len(failures) == 0,
        "repo_root": str(root),
        "checks": checks,
        "failures": failures,
        "summary": {
            "total_checks": len(checks),
            "passed": passed,
            "failed": len(checks) - passed,
            "version_lockstep_checked": check_version_lockstep,
        },
    }


def cmd_lint(args: argparse.Namespace) -> int:
    """CLI handler for `agy-bridge lint`."""
    repo_raw = getattr(args, "repo", None) or str(Path(__file__).resolve().parent)
    skip_lockstep = bool(getattr(args, "skip_version_lockstep", False))
    as_json = bool(getattr(args, "json", False))

    report = run_lint(Path(repo_raw), check_version_lockstep=not skip_lockstep)
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        status = "PASS" if report["ok"] else "FAIL"
        s = report["summary"]
        lines = [f"bridge_lint: {status} ({s['passed']}/{s['total_checks']} checks)"]
        for chk in report["checks"]:
            mark = "PASS" if chk["ok"] else "FAIL"
            lines.append(f"  [{mark}] {chk['name']}")
        for fail in report["failures"]:
            lines.append(f"  - {fail}")
        print("\n".join(lines))
    return 0 if report["ok"] else 2


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Structural invariant linter for agy-gemini-bridge")
    p.add_argument("--repo", default=str(Path(__file__).resolve().parent), help="Repository root path")
    p.add_argument("--json", action="store_true", default=False, help="Emit structured JSON report")
    p.add_argument("--skip-version-lockstep", action="store_true", default=False, help="Skip cross-module version lockstep check")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    return cmd_lint(args)


if __name__ == "__main__":
    sys.exit(main())
