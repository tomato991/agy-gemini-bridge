#!/usr/bin/env python3
"""Contract tests for unified StreamSettleTracker, SSOT extract JS, and thinking normalization."""

from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import relay_daemon  # noqa: E402
import web_relay  # noqa: E402


def test_stream_settle_ack_and_threshold_contract() -> None:
    tracker = web_relay.StreamSettleTracker(baseline_count=1, min_stable_hits=3, min_stable_span_s=2.0)

    # Before response_count > baseline_count and without stop_visible, ack must be False.
    s0 = tracker.update(text="Old previous response", response_count=1, stop_visible=False, now=10.0)
    assert s0.ack is False
    assert s0.settled is False

    # Stop button visible acknowledges even before response element mounts.
    s1 = tracker.update(text="", response_count=1, stop_visible=True, now=10.5)
    assert s1.ack is True
    assert s1.settled is False

    # New response element mounted while stop still visible -> not settled.
    s2 = tracker.update(text="Drafting answer", response_count=2, stop_visible=True, now=11.0)
    assert s2.ack is True
    assert s2.settled is False

    # Stop disappears; 3 hits within 1.5s (< 2.0s span) must NOT settle.
    s3 = tracker.update(text="Final answer.", response_count=2, stop_visible=False, now=12.0)
    assert s3.stable_hits == 1
    assert s3.stable_span_s == 0.0
    assert s3.settled is False

    s4 = tracker.update(text="Final answer.", response_count=2, stop_visible=False, now=12.8)
    assert s4.stable_hits == 2
    assert s4.settled is False

    s5 = tracker.update(text="Final answer.", response_count=2, stop_visible=False, now=13.5)
    assert s5.stable_hits == 3
    assert s5.stable_span_s == pytest.approx(1.5)
    assert s5.settled is False

    # Once stable_span_s >= 2.0 and stable_hits >= 3, tracker settles.
    s6 = tracker.update(text="Final answer.", response_count=2, stop_visible=False, now=14.0)
    assert s6.stable_hits == 4
    assert s6.stable_span_s == pytest.approx(2.0)
    assert s6.settled is True


def test_thinking_flicker_neither_resets_nor_settles_prematurely() -> None:
    tracker = web_relay.StreamSettleTracker(baseline_count=0, min_stable_hits=3, min_stable_span_s=2.0)

    # Thinking-only text must never settle prematurely even over > 2.0s.
    for t in (0.0, 1.0, 2.5, 4.0):
        snap = tracker.update(
            text="Show thinking\n" if int(t) % 2 == 0 else "Hide thinking",
            response_count=1,
            stop_visible=False,
            now=t,
        )
        assert snap.ack is True
        assert snap.has_content is False
        assert snap.settled is False

    # Once real answer arrives, toggling "Show thinking" / "Hide thinking" must NOT reset stability.
    a1 = tracker.update(text="Show thinking\n\nResult payload ok.", response_count=1, stop_visible=False, now=5.0)
    assert a1.stable_hits == 1
    assert a1.settled is False

    a2 = tracker.update(text="Hide thinking\n\nResult payload ok.", response_count=1, stop_visible=False, now=6.0)
    assert a2.stable_hits == 2
    assert a2.stable_span_s == pytest.approx(1.0)
    assert a2.settled is False

    a3 = tracker.update(text="Result payload ok.", response_count=1, stop_visible=False, now=7.0)
    assert a3.stable_hits == 3
    assert a3.stable_span_s == pytest.approx(2.0)
    assert a3.settled is True
    assert a3.normalized_text == "Result payload ok."


def test_bare_sentinels_never_settle_prematurely() -> None:
    for label in ("SVG", "Code", "Show thinking", "Hide thinking", "Thinking", "Loading"):
        tracker = web_relay.StreamSettleTracker(baseline_count=0, min_stable_hits=3, min_stable_span_s=2.0)
        for t in (0.0, 1.0, 2.5):
            snap = tracker.update(text=label, response_count=1, stop_visible=False, now=t)
            assert snap.has_content is False
            assert snap.settled is False


def test_ssot_extract_js_and_daemon_version_contract() -> None:
    assert relay_daemon.DAEMON_VERSION == "3.2.0"
    assert relay_daemon.StreamSettleTracker is web_relay.StreamSettleTracker
    assert relay_daemon.STREAM_SETTLE_TRACKER_JS == web_relay.STREAM_SETTLE_TRACKER_JS

    daemon_src = (REPO_ROOT / "relay_daemon.py").read_text(encoding="utf-8")
    tree = ast.parse(daemon_src, filename="relay_daemon.py")
    redefined = [
        node.targets[0].id
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id == "EXTRACT_RESPONSE_MARKDOWN_JS"
    ]
    assert redefined == [], "relay_daemon.py must reuse web_relay.EXTRACT_RESPONSE_MARKDOWN_JS (SSOT)"

    harness_py = web_relay._build_browser_harness_relay_script(
        task_id="t_contract",
        task_text="Ping",
        candidates=["4 Carbon"],
        timeout=30,
    )
    compile(harness_py, "<harness_contract>", "exec")
    assert "class StreamSettleTracker:" in harness_py
    assert "min_stable_span_s=2.0" in harness_py

    daemon_js = relay_daemon._build_warm_pool_worker_script(
        worker_sock_path="/tmp/test_contract.sock",
        task_space_name="test-contract",
        pool_size=1,
        default_gemini_url="https://gemini.google.com/app",
        prewarm_on_start=False,
    )
    assert "STREAM_SETTLE_JS_SRC" in daemon_js
    assert "minStableSpanMs" in web_relay.STREAM_SETTLE_TRACKER_JS
    assert "minStableSpanMs: 2000" in daemon_js


def test_js_stream_settle_tracker_behavior_via_node(tmp_path: Path) -> None:
    node_bin = shutil.which("node")
    if not node_bin:
        if os.environ.get("AGY_CI_STRICT") == "1":
            pytest.fail("node binary is required under AGY_CI_STRICT=1")
        pytest.skip("node binary unavailable")

    js_probe = tmp_path / "check_settle.mjs"
    js_probe.write_text(
        f"""
const modFactory = ({web_relay.STREAM_SETTLE_TRACKER_JS.strip()});
const mod = modFactory();
const tr = mod.createStreamSettleTracker({{ baselineCount: 1, minStableHits: 3, minStableSpanMs: 2000 }});

const s0 = tr.update({{ text: "Old", count: 1, stopActive: false, now: 1000 }});
if (s0.ack || s0.settled) throw new Error("Unexpected ack before new turn");

const sBare = tr.update({{ text: "SVG", count: 2, stopActive: false, now: 2000 }});
if (!sBare.ack || sBare.hasContent || sBare.settled) throw new Error("Bare SVG sentinel settled");

const s1 = tr.update({{ text: "Show thinking\\n\\nVerified", count: 2, stopActive: false, now: 3000 }});
const s2 = tr.update({{ text: "Hide thinking\\n\\nVerified", count: 2, stopActive: false, now: 4000 }});
if (s2.stableHits !== 2 || s2.settled) throw new Error("Unexpected early settle at 1s");
const s3 = tr.update({{ text: "Verified", count: 2, stopActive: false, now: 5000 }});
if (!s3.settled || s3.stableHits !== 3 || s3.stableSpanMs !== 2000) {{
  throw new Error("Expected settle after thinking toggle at 2s: " + JSON.stringify(s3));
}}
console.log(JSON.stringify({{ ok: true, s3 }}));
""",
        encoding="utf-8",
    )
    proc = subprocess.run([node_bin, str(js_probe)], capture_output=True, text=True, timeout=10, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    out = json.loads(proc.stdout.strip())
    assert out["ok"] is True
