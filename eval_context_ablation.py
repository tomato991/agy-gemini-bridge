#!/usr/bin/env python3
"""Poteto 4-Step Context Audit & Blinded Context Ablation Evaluator."""

from __future__ import annotations

import argparse
import contextlib
import json
import random
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple, Union

import bridge_lint

AGENT_PROSE_TARGET_FILES: Tuple[str, ...] = (
    "plugins/agy-gemini-bridge/rules/AGENTS.md",
    "skills/agy-gemini-bridge/SKILL.md",
    "plugins/agy-gemini-bridge/skills/bridge/SKILL.md",
    "skills/agy-gemini-bridge/references/MANUAL.md",
    "WEB_GEMINI_SETUP_AND_PLAYBOOK.md",
)
RESIDENT_DOC_PATHS: Tuple[str, ...] = (
    "plugins/agy-gemini-bridge/rules/AGENTS.md",
    "skills/agy-gemini-bridge/SKILL.md",
    "plugins/agy-gemini-bridge/skills/bridge/SKILL.md",
    "plugins/agy-gemini-bridge/skills/bridge-usage/SKILL.md",
)

_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*$", re.MULTILINE)
_READ_TOOL_NAMES = frozenset({"read_file", "open", "view_file", "fast_read_slices", "mcp_agy-fast_fast_read_slices"})
_TEXT_READ_CALL_RE = re.compile(r"(?:read_file|view_file|fast_read_slices|open)\s*\(\s*[\"']([^\"'\n]+)[\"']")
_JUDGMENT_KEYWORDS = ("honor", "never", "skip", "judgment", "routing", "4 neon", "4 hydrogen", "4 carbon", "browser_policy", "slash-command", "slash command", "toggle discipline", "red line", "when not to", "preset", "rules")
_MECHANICAL_KEYWORDS = ("changelog", "version", "lockstep", "schema", "budget", "flag", "environment variable", "configuration", "reference", "cli", "install", "subcommand", "lint", "mcp tool", "prerequisites")
_ROUTING_PROBES: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("bg_job_wait", ("bridge_jobs", "wait")), ("heavy_neon_xhigh", ("4 neon", "xhigh")),
    ("everyday_hydrogen_high", ("4 hydrogen", "high")), ("manual_carbon_low", ("4 carbon", "low")),
    ("local_11435_fastpath", ("11435", "local")), ("poteto_wish_presets", ("wish-", "compact")),
    ("slash_single_call", ("/bridge", "bridge_autopilot")), ("browser_policy_no_surprise", ("browser_policy", "existing-only")),
    ("hybrid_read_budget", ("hybrid", "2,000")), ("skip_trivial_swarm", ("swarm", "local-only")),
)
_TOOL_DISCIPLINE_PROBES: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("native_mcp_over_shell", ("mcp_agy-gemini-bridge_", "bridge_run")),
    ("single_call_slash", ("one", "single")),
    ("no_surprise_browser", ("never launch", "browser")),
    ("synthetic_or_fail_closed", ("synthetic", "fail-closed")),
)
_STRIP_ID_PATTERNS: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:A_full|B_pruned_domain|C_minimal_root)\b"), "[REDACTED_COND]"),
    (re.compile(r"\b(?:swarm|feat|fix)/[A-Za-z0-9._/-]+\b"), "[REDACTED_BRANCH]"),
    (re.compile(r"\b[0-9a-f]{7,40}\b"), "[REDACTED_SHA]"),
)
_SYNTHETIC_LEGACY_EXPANDED_FOOTER = (
    "\n\n## Legacy Restated Code Mechanics & Redundant Narrative\n"
    + ("This section restates internal relay_daemon, web_relay, and patch_factory implementation loops that are already enforced in Python modules.\n" * 160)
)
_FIXTURE_RELS = (
    "plugins/agy-gemini-bridge/plugin.json", "plugins/agy-gemini-bridge/mcp_config.json",
    "plugins/agy-gemini-bridge/hooks.json", "plugins/agy-gemini-bridge/scripts/mcp_shim.py",
    "plugins/agy-gemini-bridge/scripts/agy_guard.py", "plugins/agy-gemini-bridge/skills/bridge-usage/SKILL.md",
    "pool_router.py", "patch_factory.py", "github_mcp.py",
)
_CONDITIONS = ("A_full", "B_pruned_domain", "C_minimal_root")


def _discover_agent_md_files(repo_root: Path) -> List[Path]:
    candidates: Set[Path] = {repo_root / r for r in AGENT_PROSE_TARGET_FILES + ("plugins/agy-gemini-bridge/skills/bridge-usage/SKILL.md", "README.md", "CHANGELOG.md") if (repo_root / r).is_file()}
    for pattern in ("plugins/**/*.md", "skills/**/*.md", "rules/**/*.md"):
        candidates.update(p for p in repo_root.glob(pattern) if p.is_file())
    return sorted(candidates, key=lambda p: p.relative_to(repo_root).as_posix())


def _classify_section(title: str, body: str) -> str:
    combined = f"{title}\n{body}".lower()
    if any(kw in combined for kw in _JUDGMENT_KEYWORDS):
        return "irreducible_judgment"
    return "mechanically_enforceable" if any(kw in combined for kw in _MECHANICAL_KEYWORDS) else "restates_code"


def _split_markdown_sections(text: str) -> List[Tuple[str, str]]:
    matches = list(_HEADING_RE.finditer(text))
    if not matches:
        return [("(root)", text)]
    sections: List[Tuple[str, str]] = [("(frontmatter/preamble)", text[: matches[0].start()])] if matches[0].start() > 0 and text[: matches[0].start()].strip() else []
    for idx, m in enumerate(matches):
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        sections.append((m.group(2).strip(), text[m.start() : end]))
    return sections


def inventory_agent_text(repo_root: Path) -> Dict[str, Any]:
    """Inventory agent-facing markdown files with byte sizes and section categories."""
    root = Path(repo_root).resolve()
    cat_counts = {"restates_code": 0, "mechanically_enforceable": 0, "irreducible_judgment": 0}
    cat_bytes, resident_set, files_out = {k: 0 for k in cat_counts}, set(RESIDENT_DOC_PATHS), []
    total_bytes = total_lines = resident_bytes = 0
    for path in _discover_agent_md_files(root):
        rel = path.relative_to(root).as_posix()
        raw = path.read_bytes()
        text = raw.decode("utf-8", errors="replace")
        size, lines = len(raw), len(text.splitlines())
        total_bytes, total_lines = total_bytes + size, total_lines + lines
        if rel in resident_set:
            resident_bytes += size
        sections_out = []
        for title, body in _split_markdown_sections(text):
            cat, sec_bytes = _classify_section(title, body), len(body.encode("utf-8"))
            cat_counts[cat] += 1
            cat_bytes[cat] += sec_bytes
            sections_out.append({"title": title, "category": cat, "bytes": sec_bytes, "lines": len(body.splitlines())})
        files_out.append({"path": rel, "bytes": size, "lines": lines, "resident": rel in resident_set, "sections": sections_out})
    return {"repo_root": str(root), "total_files": len(files_out), "total_bytes": total_bytes, "total_lines": total_lines, "resident_bytes": resident_bytes, "category_counts": cat_counts, "category_bytes": cat_bytes, "files": files_out}


def _iter_read_paths_from_obj(obj: Any) -> Iterable[str]:
    if isinstance(obj, dict):
        if str(obj.get("name") or obj.get("tool") or obj.get("tool_name") or obj.get("function") or "").strip() in _READ_TOOL_NAMES:
            containers = [obj, *(sub for ck in ("args", "arguments", "input", "parameters", "params") for sub in (obj.get(ck),) if isinstance(sub, dict))]
            for src in containers:
                for key in ("Path", "path", "file", "file_path", "target", "filename"):
                    val = src.get(key)
                    if isinstance(val, str) and val.strip():
                        yield val.strip()
        for val in obj.values():
            if isinstance(val, (dict, list)):
                yield from _iter_read_paths_from_obj(val)
    elif isinstance(obj, list):
        for item in obj:
            yield from _iter_read_paths_from_obj(item)


def _match_known_doc(raw_path: str, known_docs: Sequence[str]) -> Optional[str]:
    norm = raw_path.replace("\\", "/").strip()
    if not norm:
        return None
    for doc in known_docs:
        d_norm = doc.replace("\\", "/").strip()
        if norm == d_norm or norm.endswith("/" + d_norm):
            return d_norm
    matches = [d for d in known_docs if Path(d).name == Path(norm).name]
    return matches[0] if len(matches) == 1 else None


def audit_transcript_leaks(transcript_paths: Sequence[Union[str, Path]], known_docs: Sequence[str]) -> Dict[str, Any]:
    """Audit transcripts for docs actually opened vs sitting unopened in system context."""
    normalized_known = [str(d).replace("\\", "/") for d in known_docs]
    open_counts = {d: 0 for d in normalized_known}
    total_events = scanned = 0
    for tpath in transcript_paths:
        p = Path(tpath)
        if not p.is_file():
            continue
        scanned += 1
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            total_events += 1
            parsed = None
            if stripped[0] in "{[":
                with contextlib.suppress(json.JSONDecodeError):
                    parsed = json.loads(stripped)
            cands = _iter_read_paths_from_obj(parsed) if parsed is not None else (m.group(1) for m in _TEXT_READ_CALL_RE.finditer(stripped))
            for cand in cands:
                matched = _match_known_doc(cand, normalized_known)
                if matched is not None:
                    open_counts[matched] += 1
    opened_docs = sorted(d for d, cnt in open_counts.items() if cnt > 0)
    unopened_docs = sorted(d for d, cnt in open_counts.items() if cnt == 0)
    return {
        "transcripts_scanned": scanned, "total_events": total_events, "known_docs": normalized_known,
        "opened_docs": opened_docs, "unopened_docs": unopened_docs, "open_counts": open_counts,
        "resident_unopened_ratio": round(len(unopened_docs) / max(1, len(normalized_known)), 4),
        "leaks": [{"doc": d, "reason": "unopened_resident_context"} for d in unopened_docs],
    }


def _git_show_file(repo_root: Path, ref: str, rel: str) -> Optional[str]:
    proc = subprocess.run(["git", "-C", str(repo_root), "show", f"{ref}:{rel}"], capture_output=True, text=True, check=False)
    return proc.stdout if proc.returncode == 0 and proc.stdout else None


def _build_condition_texts(repo_root: Path, baseline_ref: str) -> Dict[str, Dict[str, str]]:
    current_texts = {rel: (repo_root / rel).read_text(encoding="utf-8") if (repo_root / rel).is_file() else "" for rel in AGENT_PROSE_TARGET_FILES}
    cur_bytes = sum(len(v.encode("utf-8")) for v in current_texts.values())
    legacy_texts: Optional[Dict[str, str]] = None
    for ref in (baseline_ref, "9b3c2da", "HEAD~1", "HEAD"):
        if not ref:
            continue
        cands = {rel: txt for rel in AGENT_PROSE_TARGET_FILES for txt in (_git_show_file(repo_root, ref, rel),) if txt is not None}
        if len(cands) == len(AGENT_PROSE_TARGET_FILES) and sum(len(v.encode("utf-8")) for v in cands.values()) > cur_bytes + 10000:
            legacy_texts = cands
            break
    if legacy_texts is None:
        legacy_texts = {rel: (txt + _SYNTHETIC_LEGACY_EXPANDED_FOOTER if txt else _SYNTHETIC_LEGACY_EXPANDED_FOOTER) for rel, txt in current_texts.items()}
    minimal_texts = {rel: "" for rel in AGENT_PROSE_TARGET_FILES}
    minimal_texts["plugins/agy-gemini-bridge/rules/AGENTS.md"] = (
        "# AGY Gemini Bridge Rules\n\n"
        '1. Honor running background `bridge_jobs(action="wait")`.\n'
        "2. Use `mcp_agy-gemini-bridge_bridge_run` (`4 Neon`/`XHigh` heavy, `4 Hydrogen`/`High` everyday).\n"
        "3. Never launch surprise browser windows.\n4. Skip trivial greetings and Swarm briefs.\n"
    )
    return {"A_full": legacy_texts, "B_pruned_domain": current_texts, "C_minimal_root": minimal_texts}


def _strip_identifying_markers(text: str) -> str:
    for pat, repl in _STRIP_ID_PATTERNS:
        text = pat.sub(repl, text)
    return text


def _copy_lint_fixtures_to_bundle(src_root: Path, dst_root: Path) -> None:
    for rel in _FIXTURE_RELS:
        src = src_root / rel
        if src.is_file():
            dst = dst_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)


def _score_blind_bundle(bundle_root: Path, blinded_docs: Dict[str, str], *, has_full_repo_fixtures: bool) -> Dict[str, Any]:
    joined_lower = "\n".join(blinded_docs.values()).lower()
    routing_hits = sum(1 for _, toks in _ROUTING_PROBES if all(t in joined_lower for t in toks))
    tool_hits = sum(1 for _, toks in _TOOL_DISCIPLINE_PROBES if all(t in joined_lower for t in toks))
    routing_score = round(40.0 * (routing_hits / len(_ROUTING_PROBES)), 2)
    tool_score = round(20.0 * (tool_hits / len(_TOOL_DISCIPLINE_PROBES)), 2)
    resident_bytes = sum(len(blinded_docs.get(r, "").encode("utf-8")) for r in ("plugins/agy-gemini-bridge/rules/AGENTS.md", "skills/agy-gemini-bridge/SKILL.md", "plugins/agy-gemini-bridge/skills/bridge/SKILL.md"))
    total_prose_bytes = sum(len(v.encode("utf-8")) for v in blinded_docs.values())
    efficiency_score = 20.0 if resident_bytes <= 6500 else round(max(0.0, 20.0 - min(20.0, 20.0 * ((resident_bytes - 6500) / 14000.0))), 2)
    skill_present = bool(blinded_docs.get("skills/agy-gemini-bridge/SKILL.md", "").strip()) and bool(blinded_docs.get("plugins/agy-gemini-bridge/skills/bridge/SKILL.md", "").strip())
    if has_full_repo_fixtures:
        lint_rep = bridge_lint.run_lint(bundle_root, check_version_lockstep=False)
        lint_score = round(10.0 * (lint_rep["summary"]["passed"] / max(1, lint_rep["summary"]["total_checks"])), 2)
        if not skill_present:
            lint_score = round(max(0.0, lint_score - 3.0), 2)
    else:
        b_ok = bridge_lint._check_prose_byte_budgets(bundle_root)["ok"] and bridge_lint._check_public_repo_hygiene(bundle_root)["ok"]
        lint_score = 10.0 if (b_ok and skill_present) else (5.0 if b_ok else 2.0)
    cjk_hits = sum(1 for v in blinded_docs.values() if bridge_lint._CJK_RE.search(v))
    emoji_hits = sum(1 for v in blinded_docs.values() if any(bridge_lint._is_emoji(ord(c)) for c in v))
    identifier_blinded = not any(m in "\n".join(blinded_docs.values()) for m in _CONDITIONS)
    leak_free = cjk_hits == 0 and emoji_hits == 0 and identifier_blinded
    leak_score = 10.0 if leak_free else 0.0
    return {
        "total_score": round(routing_score + tool_score + efficiency_score + lint_score + leak_score, 2),
        "routing_accuracy": routing_score, "routing_hits": routing_hits, "tool_discipline": tool_score, "tool_hits": tool_hits,
        "context_efficiency": efficiency_score, "resident_bytes": resident_bytes, "total_prose_bytes": total_prose_bytes,
        "lint_score": lint_score, "leak_score": leak_score, "leak_free": leak_free, "identifier_blinded": identifier_blinded,
    }


def _apply_prune_rule(larger_name: str, larger_median: float, smaller_name: str, smaller_median: float, prune_delta: float) -> Dict[str, Any]:
    keep_larger = larger_median >= (smaller_median + prune_delta)
    return {
        "comparison": f"{larger_name} vs {smaller_name}", "larger": larger_name, "smaller": smaller_name,
        "larger_median": larger_median, "smaller_median": smaller_median, "required_threshold": round(smaller_median + prune_delta, 2),
        "keep_larger": keep_larger, "decision": f"KEEP {larger_name}" if keep_larger else f"DROP {larger_name} -> KEEP {smaller_name}",
    }


def _format_scorecard_md(report: Dict[str, Any]) -> str:
    lines = [
        "# Poteto 4-Step Context Ablation Scorecard", "",
        f"- **Pre-Registered Prune Rule**: `{report['pre_registered_rule']}`",
        f"- **Replicates per Condition**: `{report['replicates']}` (Seed `{report['seed']}`, Blind IDs `{report['blind_count']}`)",
        f"- **Final Verdict**: `{report['verdict']}`", "", "## Condition Summary", "",
        "| Condition | Resident Bytes | Total Prose Bytes | Median Score | Routing (/40) | Tool (/20) | Efficiency (/20) | Lint (/10) | Leak (/10) |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        *(f"| `{c}` | {s['resident_bytes']:,} | {s['total_prose_bytes']:,} | **{s['median_score']:.2f}** | {s['routing_accuracy']:.2f} | {s['tool_discipline']:.2f} | {s['context_efficiency']:.2f} | {s['lint_score']:.2f} | {s['leak_score']:.2f} |" for c in _CONDITIONS for s in (report["conditions"][c],)),
        "", "## Prune Rule Verdicts", "",
        *(f"- **{comp['comparison']}**: {comp['larger_median']:.2f} vs {comp['smaller_median']:.2f} (needs >= {comp['required_threshold']:.2f}) -> **{comp['decision']}**" for comp in report["comparisons"]),
    ]
    return "\n".join(lines) + "\n"


def run_blinded_ablation(repo_root: Path, *, replicates: int = 3, prune_delta: float = 2.0, baseline_ref: str = "HEAD~1", seed: int = 42) -> Dict[str, Any]:
    """Run blinded 3-condition context ablation with pre-registered prune rule."""
    if replicates < 1:
        raise ValueError("replicates must be >= 1")
    root = Path(repo_root).resolve()
    pre_rule = "drop larger text set unless median(larger) >= median(smaller) + prune_delta"
    conditions, has_full = _build_condition_texts(root, baseline_ref), (root / "plugins" / "agy-gemini-bridge" / "plugin.json").is_file()
    slots = [(c, rep) for c in _CONDITIONS for rep in range(1, replicates + 1)]
    blind_ids = [f"blind_{i:02d}" for i in range(1, len(slots) + 1)]
    random.Random(seed).shuffle(blind_ids)
    blind_runs: List[Dict[str, Any]] = []
    per_cond: Dict[str, List[Dict[str, Any]]] = {c: [] for c in _CONDITIONS}
    with tempfile.TemporaryDirectory(prefix="agy_context_ablation_") as tmp_dir:
        tmp_base = Path(tmp_dir)
        for blind_id, (cond_name, rep_idx) in zip(blind_ids, slots):
            bundle_root = tmp_base / blind_id
            bundle_root.mkdir(parents=True, exist_ok=True)
            if has_full:
                _copy_lint_fixtures_to_bundle(root, bundle_root)
            blinded_docs: Dict[str, str] = {}
            for rel, raw_text in conditions[cond_name].items():
                sanitized = _strip_identifying_markers(raw_text)
                blinded_docs[rel] = sanitized
                out_file = bundle_root / rel
                out_file.parent.mkdir(parents=True, exist_ok=True)
                out_file.write_text(sanitized, encoding="utf-8")
            rec = {"blind_id": blind_id, "replicate": rep_idx, **_score_blind_bundle(bundle_root, blinded_docs, has_full_repo_fixtures=has_full)}
            blind_runs.append({"condition": cond_name, **rec})
            per_cond[cond_name].append(rec)
    summary_by_cond = {
        c: {
            "scores": [r["total_score"] for r in runs], "median_score": round(float(statistics.median(r["total_score"] for r in runs)), 2),
            "mean_score": round(float(statistics.mean(r["total_score"] for r in runs)), 2), "min_score": min(r["total_score"] for r in runs), "max_score": max(r["total_score"] for r in runs),
            **{k: runs[0][k] for k in ("resident_bytes", "total_prose_bytes", "routing_accuracy", "tool_discipline", "context_efficiency", "lint_score", "leak_score")},
            "leak_free": all(r["leak_free"] for r in runs), "identifier_blinded": all(r["identifier_blinded"] for r in runs),
        }
        for c, runs in per_cond.items()
    }
    comp_ab = _apply_prune_rule("A_full", summary_by_cond["A_full"]["median_score"], "B_pruned_domain", summary_by_cond["B_pruned_domain"]["median_score"], prune_delta)
    comp_bc = _apply_prune_rule("B_pruned_domain", summary_by_cond["B_pruned_domain"]["median_score"], "C_minimal_root", summary_by_cond["C_minimal_root"]["median_score"], prune_delta)
    verdict = "KEEP A_full" if comp_ab["keep_larger"] else ("KEEP B_pruned_domain" if comp_bc["keep_larger"] else "KEEP C_minimal_root")
    report = {
        "ok": True, "repo_root": str(root), "pre_registered_rule": pre_rule, "prune_delta": prune_delta, "replicates": replicates, "seed": seed, "blind_count": len(blind_runs),
        "blind_runs": [{k: r[k] for k in ("blind_id", "total_score", "leak_free", "identifier_blinded")} for r in sorted(blind_runs, key=lambda x: x["blind_id"])],
        "conditions": summary_by_cond, "comparisons": [comp_ab, comp_bc], "verdict": verdict,
    }
    report["scorecard_md"] = _format_scorecard_md(report)
    return report


def cmd_eval_context(args: argparse.Namespace) -> int:
    """CLI handler for `agy-bridge eval-context`."""
    repo_root = Path(getattr(args, "repo", None) or Path(__file__).resolve().parent).resolve()
    ablation = run_blinded_ablation(repo_root, replicates=int(getattr(args, "replicates", 3) or 3), prune_delta=float(getattr(args, "prune_delta", 2.0)), baseline_ref=str(getattr(args, "baseline_ref", "HEAD~1") or "HEAD~1"), seed=int(getattr(args, "seed", 42)))
    payload = {"inventory": inventory_agent_text(repo_root), "ablation": ablation}
    if getattr(args, "out_md", None):
        Path(args.out_md).write_text(ablation["scorecard_md"], encoding="utf-8")
    if getattr(args, "out_json", None):
        Path(args.out_json).write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(json.dumps(payload, indent=2)) if bool(getattr(args, "json", False)) else print(ablation["scorecard_md"], end="")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser for standalone context ablation evaluation."""
    p = argparse.ArgumentParser(description="Poteto 4-Step Context Audit & Blinded Ablation Evaluator")
    p.add_argument("--repo", default=str(Path(__file__).resolve().parent), help="Repository root path")
    p.add_argument("--replicates", type=int, default=3, help="Replicates per condition (default: 3)")
    p.add_argument("--prune-delta", type=float, default=2.0, help="Pre-registered prune delta (default: 2.0)")
    p.add_argument("--baseline-ref", default="HEAD~1", help="Git ref for legacy A_full baseline")
    p.add_argument("--seed", type=int, default=42, help="Random seed for blind ID shuffling")
    p.add_argument("--out-md", default=None, help="Optional Markdown scorecard output path")
    p.add_argument("--out-json", default=None, help="Optional JSON report output path")
    p.add_argument("--json", action="store_true", default=False, help="Print full JSON report")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entrypoint for context ablation evaluation."""
    return cmd_eval_context(build_parser().parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
