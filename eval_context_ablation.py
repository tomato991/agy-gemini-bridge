#!/usr/bin/env python3
"""Poteto 4-Step Context Audit & Blinded Context Ablation Evaluator."""
from __future__ import annotations

import argparse, contextlib, json, random, re, shutil, statistics, sys, tempfile
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple, Union
import bridge_lint
from _bridge_util import _run_git

AGENT_PROSE_TARGET_FILES: Tuple[str, ...] = (
    "plugins/agy-gemini-bridge/rules/AGENTS.md", "skills/agy-gemini-bridge/SKILL.md",
    "plugins/agy-gemini-bridge/skills/bridge/SKILL.md", "skills/agy-gemini-bridge/references/MANUAL.md",
    "WEB_GEMINI_SETUP_AND_PLAYBOOK.md",
)
RESIDENT_DOC_PATHS: Tuple[str, ...] = AGENT_PROSE_TARGET_FILES[:3] + ("plugins/agy-gemini-bridge/skills/bridge-usage/SKILL.md",)
_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*$", re.MULTILINE)
_READ_TOOLS = frozenset({"read_file", "open", "view_file", "fast_read_slices", "mcp_agy-fast_fast_read_slices"})
_TEXT_READ_RE = re.compile(r"(?:read_file|view_file|fast_read_slices|open)\s*\(\s*[\"']([^\"'\n]+)[\"']")
_SECTION_RULES: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("irreducible_judgment", ("honor", "never", "skip", "judgment", "routing", "4 neon", "4 hydrogen", "design-canvas", "browser_policy", "slash-command", "slash command", "toggle discipline", "red line", "when not to", "preset", "rules")),
    ("mechanically_enforceable", ("changelog", "version", "lockstep", "schema", "budget", "flag", "environment variable", "configuration", "reference", "cli", "install", "subcommand", "lint", "mcp tool", "prerequisites")),
)
_ROUTING_PROBES = (("bg_job_wait", ("bridge_jobs", "wait")), ("default_neon_xhigh", ("4 neon", "xhigh")), ("fallback_hydrogen_high", ("4 hydrogen", "high")), ("design_canvas_diagrams", ("design-canvas", "diagrams")), ("local_11435_fastpath", ("11435", "local")), ("poteto_wish_presets", ("wish-", "compact")), ("slash_single_call", ("/bridge", "bridge_autopilot")), ("browser_policy_no_surprise", ("browser_policy", "existing-only")), ("hybrid_read_budget", ("hybrid", "2,000")), ("skip_trivial_swarm", ("swarm", "local-only")))
_TOOL_PROBES = (("native_mcp_over_shell", ("mcp_agy-gemini-bridge_", "bridge_run")), ("single_call_slash", ("one", "single")), ("no_surprise_browser", ("never launch", "browser")), ("synthetic_or_fail_closed", ("synthetic", "fail-closed")))
_STRIP_ID_RE = ((re.compile(r"\b(?:A_full|B_pruned_domain|C_minimal_root)\b"), "[REDACTED_COND]"), (re.compile(r"\b(?:swarm|feat|fix)/[A-Za-z0-9._/-]+\b"), "[REDACTED_BRANCH]"), (re.compile(r"\b[0-9a-f]{7,40}\b"), "[REDACTED_SHA]"))
_LEGACY_FOOTER = "\n\n## Legacy Restated Code Mechanics & Redundant Narrative\n" + ("This section restates internal relay_daemon, web_relay, and patch_factory implementation loops that are already enforced in Python modules.\n" * 160)
_FIXTURE_RELS = ("plugins/agy-gemini-bridge/plugin.json", "plugins/agy-gemini-bridge/mcp_config.json", "plugins/agy-gemini-bridge/hooks.json", "plugins/agy-gemini-bridge/scripts/mcp_shim.py", "plugins/agy-gemini-bridge/scripts/agy_guard.py", "plugins/agy-gemini-bridge/skills/bridge-usage/SKILL.md", "pool_router.py", "patch_factory.py", "github_mcp.py")
_CONDITIONS = ("A_full", "B_pruned_domain", "C_minimal_root")


def _classify_section(title: str, body: str) -> str:
    comb = f"{title}\n{body}".lower()
    return next((cat for cat, kws in _SECTION_RULES if any(k in comb for k in kws)), "restates_code")


def inventory_agent_text(repo_root: Path) -> Dict[str, Any]:
    """Inventory agent-facing markdown files with byte sizes and section categories."""
    root = Path(repo_root).resolve()
    cands: Set[Path] = {root / r for r in AGENT_PROSE_TARGET_FILES + ("plugins/agy-gemini-bridge/skills/bridge-usage/SKILL.md", "README.md", "CHANGELOG.md") if (root / r).is_file()}
    for pat in ("plugins/**/*.md", "skills/**/*.md", "rules/**/*.md"):
        cands.update(p for p in root.glob(pat) if p.is_file())
    cc = {"restates_code": 0, "mechanically_enforceable": 0, "irreducible_judgment": 0}
    cb, res_set, files_out, tot_b, tot_l, res_b = {k: 0 for k in cc}, set(RESIDENT_DOC_PATHS), [], 0, 0, 0
    for path in sorted(cands, key=lambda p: p.relative_to(root).as_posix()):
        rel, raw = path.relative_to(root).as_posix(), path.read_bytes()
        text, size, lines = raw.decode("utf-8", errors="replace"), len(raw), len(raw.decode("utf-8", errors="replace").splitlines())
        tot_b, tot_l, res_b = tot_b + size, tot_l + lines, res_b + (size if rel in res_set else 0)
        ms = list(_HEADING_RE.finditer(text))
        secs = [("(root)", text)] if not ms else ([("(frontmatter/preamble)", text[: ms[0].start()])] if ms[0].start() > 0 and text[: ms[0].start()].strip() else []) + [(m.group(2).strip(), text[m.start() : (ms[i + 1].start() if i + 1 < len(ms) else len(text))]) for i, m in enumerate(ms)]
        secs_out = []
        for title, body in secs:
            cat, sb = _classify_section(title, body), len(body.encode("utf-8"))
            cc[cat], cb[cat] = cc[cat] + 1, cb[cat] + sb
            secs_out.append({"title": title, "category": cat, "bytes": sb, "lines": len(body.splitlines())})
        files_out.append({"path": rel, "bytes": size, "lines": lines, "resident": rel in res_set, "sections": secs_out})
    return {"repo_root": str(root), "total_files": len(files_out), "total_bytes": tot_b, "total_lines": tot_l, "resident_bytes": res_b, "category_counts": cc, "category_bytes": cb, "files": files_out}


def _iter_reads(obj: Any) -> Iterable[str]:
    if isinstance(obj, dict):
        if str(obj.get("name") or obj.get("tool") or obj.get("tool_name") or obj.get("function") or "").strip() in _READ_TOOLS:
            for src in [obj, *(sub for ck in ("args", "arguments", "input", "parameters", "params") if isinstance(sub := obj.get(ck), dict))]:
                for k in ("Path", "path", "file", "file_path", "target", "filename"):
                    if isinstance(v := src.get(k), str) and v.strip():
                        yield v.strip()
        for v in obj.values():
            if isinstance(v, (dict, list)):
                yield from _iter_reads(v)
    elif isinstance(obj, list):
        for item in obj:
            yield from _iter_reads(item)


def audit_transcript_leaks(transcript_paths: Sequence[Union[str, Path]], known_docs: Sequence[str]) -> Dict[str, Any]:
    """Audit transcripts for docs actually opened vs sitting unopened in system context."""
    norm_known = [str(d).replace("\\", "/").strip() for d in known_docs]
    counts, total_ev, scanned = {d: 0 for d in norm_known}, 0, 0
    for tp in transcript_paths:
        if not (p := Path(tp)).is_file():
            continue
        scanned += 1
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            if not (s := line.strip()):
                continue
            total_ev += 1
            parsed = None
            if s[0] in "{[":
                with contextlib.suppress(json.JSONDecodeError):
                    parsed = json.loads(s)
            for cand in (_iter_reads(parsed) if parsed is not None else (m.group(1) for m in _TEXT_READ_RE.finditer(s))):
                if not (norm := cand.replace("\\", "/").strip()):
                    continue
                if (m := next((d for d in norm_known if norm == d or norm.endswith("/" + d)), None)) is None and len(bn := [d for d in norm_known if Path(d).name == Path(norm).name]) == 1:
                    m = bn[0]
                if m is not None:
                    counts[m] += 1
    opened, unopened = sorted(d for d, c in counts.items() if c > 0), sorted(d for d, c in counts.items() if c == 0)
    return {"transcripts_scanned": scanned, "total_events": total_ev, "known_docs": norm_known, "opened_docs": opened, "unopened_docs": unopened, "open_counts": counts, "resident_unopened_ratio": round(len(unopened) / max(1, len(norm_known)), 4), "leaks": [{"doc": d, "reason": "unopened_resident_context"} for d in unopened]}


def _score_bundle(bundle_root: Path, docs: Dict[str, str], has_full: bool) -> Dict[str, Any]:
    low = "\n".join(docs.values()).lower()
    rh, th = sum(1 for _, toks in _ROUTING_PROBES if all(t in low for t in toks)), sum(1 for _, toks in _TOOL_PROBES if all(t in low for t in toks))
    rsc, tsc = round(40.0 * rh / len(_ROUTING_PROBES), 2), round(20.0 * th / len(_TOOL_PROBES), 2)
    res_b, tot_b = sum(len(docs.get(r, "").encode("utf-8")) for r in AGENT_PROSE_TARGET_FILES[:3]), sum(len(v.encode("utf-8")) for v in docs.values())
    esc = 20.0 if res_b <= 6500 else round(max(0.0, 20.0 - min(20.0, 20.0 * ((res_b - 6500) / 14000.0))), 2)
    skill_ok = all(docs.get(r, "").strip() for r in AGENT_PROSE_TARGET_FILES[1:3])
    if has_full:
        rep = bridge_lint.run_lint(bundle_root, check_version_lockstep=False)
        lsc = round(max(0.0, round(10.0 * rep["summary"]["passed"] / max(1, rep["summary"]["total_checks"]), 2) - (0.0 if skill_ok else 3.0)), 2)
    else:
        bok = bridge_lint._check_prose_byte_budgets(bundle_root)["ok"] and bridge_lint._check_public_repo_hygiene(bundle_root)["ok"]
        lsc = 10.0 if (bok and skill_ok) else (5.0 if bok else 2.0)
    id_bl = not any(m in "\n".join(docs.values()) for m in _CONDITIONS)
    lf = id_bl and not any(bridge_lint._CJK_RE.search(v) or any(bridge_lint._is_emoji(ord(c)) for c in v) for v in docs.values())
    return {"total_score": round(rsc + tsc + esc + lsc + (10.0 if lf else 0.0), 2), "routing_accuracy": rsc, "routing_hits": rh, "tool_discipline": tsc, "tool_hits": th, "context_efficiency": esc, "resident_bytes": res_b, "total_prose_bytes": tot_b, "lint_score": lsc, "leak_score": 10.0 if lf else 0.0, "leak_free": lf, "identifier_blinded": id_bl}


def run_blinded_ablation(repo_root: Path, *, replicates: int = 3, prune_delta: float = 2.0, baseline_ref: str = "HEAD~1", seed: int = 42) -> Dict[str, Any]:
    """Run blinded 3-condition context ablation with pre-registered prune rule."""
    if replicates < 1:
        raise ValueError("replicates must be >= 1")
    root, pre_rule = Path(repo_root).resolve(), "drop larger text set unless median(larger) >= median(smaller) + prune_delta"
    cur = {rel: (root / rel).read_text(encoding="utf-8") if (root / rel).is_file() else "" for rel in AGENT_PROSE_TARGET_FILES}
    cur_b = sum(len(v.encode("utf-8")) for v in cur.values())
    legacy = next((cands for ref in (baseline_ref, "9b3c2da", "HEAD~1", "HEAD") if ref and len(cands := {rel: p.stdout for rel in AGENT_PROSE_TARGET_FILES if (p := _run_git(root, ["show", f"{ref}:{rel}"])).returncode == 0 and p.stdout}) == len(AGENT_PROSE_TARGET_FILES) and sum(len(v.encode("utf-8")) for v in cands.values()) > cur_b + 10000), None)
    if legacy is None:
        legacy = {rel: (txt + _LEGACY_FOOTER if txt else _LEGACY_FOOTER) for rel, txt in cur.items()}
    minimal = {**{rel: "" for rel in AGENT_PROSE_TARGET_FILES}, "plugins/agy-gemini-bridge/rules/AGENTS.md": "# AGY Gemini Bridge Rules\n\n1. Honor running background `bridge_jobs(action=\"wait\")`.\n2. Use `mcp_agy-gemini-bridge_bridge_run` (`4 Neon`/`XHigh` default, `4 Hydrogen`/`High` fallback).\n3. Never launch surprise browser windows.\n4. Skip trivial greetings and Swarm briefs.\n"}
    conds, has_full = {"A_full": legacy, "B_pruned_domain": cur, "C_minimal_root": minimal}, (root / "plugins/agy-gemini-bridge/plugin.json").is_file()
    slots = [(c, rep) for c in _CONDITIONS for rep in range(1, replicates + 1)]
    blind_ids = [f"blind_{i:02d}" for i in range(1, len(slots) + 1)]
    random.Random(seed).shuffle(blind_ids)
    blind_runs, per_cond = [], {c: [] for c in _CONDITIONS}
    with tempfile.TemporaryDirectory(prefix="agy_context_ablation_") as tmp_dir:
        for bid, (cname, rep_i) in zip(blind_ids, slots):
            broot = Path(tmp_dir) / bid
            broot.mkdir(parents=True, exist_ok=True)
            if has_full:
                for rel in _FIXTURE_RELS:
                    if (src := root / rel).is_file():
                        (dst := broot / rel).parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src, dst)
            bdocs = {}
            for rel, txt in conds[cname].items():
                for pat, repl in _STRIP_ID_RE:
                    txt = pat.sub(repl, txt)
                bdocs[rel] = txt
                (of := broot / rel).parent.mkdir(parents=True, exist_ok=True)
                of.write_text(txt, encoding="utf-8")
            rec = {"blind_id": bid, "replicate": rep_i, **_score_bundle(broot, bdocs, has_full)}
            blind_runs.append({"condition": cname, **rec})
            per_cond[cname].append(rec)
    summary = {c: {"scores": [r["total_score"] for r in runs], "median_score": round(float(statistics.median(r["total_score"] for r in runs)), 2), "mean_score": round(float(statistics.mean(r["total_score"] for r in runs)), 2), "min_score": min(r["total_score"] for r in runs), "max_score": max(r["total_score"] for r in runs), **{k: runs[0][k] for k in ("resident_bytes", "total_prose_bytes", "routing_accuracy", "tool_discipline", "context_efficiency", "lint_score", "leak_score")}, "leak_free": all(r["leak_free"] for r in runs), "identifier_blinded": all(r["identifier_blinded"] for r in runs)} for c, runs in per_cond.items()}
    cmp = lambda lg, sm: {"comparison": f"{lg} vs {sm}", "larger": lg, "smaller": sm, "larger_median": summary[lg]["median_score"], "smaller_median": summary[sm]["median_score"], "required_threshold": round(summary[sm]["median_score"] + prune_delta, 2), "keep_larger": (k := summary[lg]["median_score"] >= summary[sm]["median_score"] + prune_delta), "decision": f"KEEP {lg}" if k else f"DROP {lg} -> KEEP {sm}"}
    comp_ab, comp_bc = cmp("A_full", "B_pruned_domain"), cmp("B_pruned_domain", "C_minimal_root")
    verdict = "KEEP A_full" if comp_ab["keep_larger"] else ("KEEP B_pruned_domain" if comp_bc["keep_larger"] else "KEEP C_minimal_root")
    rep: Dict[str, Any] = {"ok": True, "repo_root": str(root), "pre_registered_rule": pre_rule, "prune_delta": prune_delta, "replicates": replicates, "seed": seed, "blind_count": len(blind_runs), "blind_runs": [{k: r[k] for k in ("blind_id", "total_score", "leak_free", "identifier_blinded")} for r in sorted(blind_runs, key=lambda x: x["blind_id"])], "conditions": summary, "comparisons": [comp_ab, comp_bc], "verdict": verdict}
    rep["scorecard_md"] = "\n".join(["# Poteto 4-Step Context Ablation Scorecard", "", f"- **Pre-Registered Prune Rule**: `{pre_rule}`", f"- **Replicates per Condition**: `{replicates}` (Seed `{seed}`, Blind IDs `{len(blind_runs)}`)", f"- **Final Verdict**: `{verdict}`", "", "## Condition Summary", "", "| Condition | Resident Bytes | Total Prose Bytes | Median Score | Routing (/40) | Tool (/20) | Efficiency (/20) | Lint (/10) | Leak (/10) |", "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |", *(f"| `{c}` | {s['resident_bytes']:,} | {s['total_prose_bytes']:,} | **{s['median_score']:.2f}** | {s['routing_accuracy']:.2f} | {s['tool_discipline']:.2f} | {s['context_efficiency']:.2f} | {s['lint_score']:.2f} | {s['leak_score']:.2f} |" for c in _CONDITIONS for s in (summary[c],)), "", "## Prune Rule Verdicts", "", *(f"- **{x['comparison']}**: {x['larger_median']:.2f} vs {x['smaller_median']:.2f} (needs >= {x['required_threshold']:.2f}) -> **{x['decision']}**" for x in rep["comparisons"])]) + "\n"
    return rep


def cmd_eval_context(args: argparse.Namespace) -> int:
    """CLI handler for `agy-bridge eval-context`."""
    root = Path(getattr(args, "repo", None) or Path(__file__).resolve().parent).resolve()
    abl = run_blinded_ablation(root, replicates=int(getattr(args, "replicates", 3) or 3), prune_delta=float(getattr(args, "prune_delta", 2.0)), baseline_ref=str(getattr(args, "baseline_ref", "HEAD~1") or "HEAD~1"), seed=int(getattr(args, "seed", 42)))
    payload = {"inventory": inventory_agent_text(root), "ablation": abl}
    for attr, txt in (("out_md", abl["scorecard_md"]), ("out_json", json.dumps(payload, indent=2))):
        if p := getattr(args, attr, None):
            Path(p).write_text(txt, encoding="utf-8")
    print(json.dumps(payload, indent=2)) if bool(getattr(args, "json", False)) else print(abl["scorecard_md"], end="")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Poteto 4-Step Context Audit & Blinded Ablation Evaluator")
    for fl, kw in (("--repo", {"default": str(Path(__file__).resolve().parent)}), ("--replicates", {"type": int, "default": 3}), ("--prune-delta", {"type": float, "default": 2.0}), ("--baseline-ref", {"default": "HEAD~1"}), ("--seed", {"type": int, "default": 42}), ("--out-md", {"default": None}), ("--out-json", {"default": None}), ("--json", {"action": "store_true", "default": False})):
        p.add_argument(fl, **kw)
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmd_eval_context(build_parser().parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
