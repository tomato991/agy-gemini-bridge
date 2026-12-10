"""Wave 11 W11-2 (structured handoff template + adaptive eviction cap) and W11-4 output audit tests."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import brain_handoff
import usage_report


def test_w11_2_structured_handoff_template_redacts_and_hashes_files(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "dev@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Dev"], check=True)
    f = repo / "app.py"
    f.write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
    f.write_text("x = 2\n", encoding="utf-8")

    pkt = brain_handoff.build_structured_handoff_template(
        goal="Ship Wave 11 structured handoff without leaking secret sk-1234567890abcdef1234567890abcdef",
        project_dir=repo,
        decisions=["Use deterministic <=16KiB state template"],
        verified_gates=["bridge_lint 11/11 PASS"],
        open_next_steps=["Observe 15% holdout CPT"],
        cached_digest_refs=["04_SNAPSHOTS/digests/abc123.md"],
    )
    md = pkt["handoff_md"]
    assert "## Structured Handoff State (Wave 11)" in md
    assert "`app.py` (`sha=" in md
    assert "### Verified Gates" in md
    assert "04_SNAPSHOTS/digests/abc123.md" in md
    assert "sk-1234567890abcdef1234567890abcdef" not in md
    assert pkt["bytes"] <= pkt["max_bytes"]
    assert pkt["modified_files_count"] == 1


def test_w11_2_adaptive_handoff_cap_and_w11_4_output_audit(tmp_path):
    rec_spike = usage_report.recommend_adaptive_handoff_cap({
        "0-50K": {"evict": 1, "tot": 300, "p_evict_pct": 0.33},
        "50-100K": {"evict": 1, "tot": 400, "p_evict_pct": 0.25},
        "100-150K": {"evict": 20, "tot": 800, "p_evict_pct": 2.5},
        "150-200K": {"evict": 4, "tot": 500, "p_evict_pct": 0.8},
    })
    assert rec_spike["recommended_cap_tokens"] == 150_000
    assert rec_spike["trigger_bucket"] == "100-150K"
    assert rec_spike["breakeven_steps"] > 0

    rec_calm = usage_report.recommend_adaptive_handoff_cap({
        "100-150K": {"evict": 2, "tot": 800, "p_evict_pct": 0.25},
        "150-200K": {"evict": 3, "tot": 600, "p_evict_pct": 0.50},
    })
    assert rec_calm["recommended_cap_tokens"] == 180_000
    assert rec_calm["trigger_bucket"] is None

    brain = tmp_path / "brain"
    sdir = brain / "s_od" / ".system_generated" / "logs"
    sdir.mkdir(parents=True)
    (sdir / "transcript.jsonl").write_text(
        "\n".join(
            json.dumps({
                "type": "PLANNER_RESPONSE",
                "created_at": f"2026-12-10T02:00:{i:02d}Z",
                "model": "gemini-4-neon-xhigh",
                "input_tokens": 3000,
                "cache_read_tokens": 60000,
                "output_tokens": 1800,
                "tool_calls": [],
            })
            for i in range(10, 14)
        ) + "\n",
        encoding="utf-8",
    )
    cpt = usage_report.compute_wave10_cpt_diagnostics(
        brain,
        since_ts=usage_report._parse_iso_epoch("2026-12-10T01:59:00Z"),
        until_ts=usage_report._parse_iso_epoch("2026-12-10T02:05:00Z"),
    )
    assert cpt is not None
    oa = cpt["output_discipline_audit"]
    assert oa["avg_o_per_step"] == 1800.0
    assert oa["high_o_steps_gt_1500"] == 4
    assert oa["output_bloat_warn"] is True
    assert "recommended_cap_tokens" in cpt["adaptive_handoff_recommendation"]
