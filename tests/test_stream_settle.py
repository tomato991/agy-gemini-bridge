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
from unittest import mock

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


def test_python_and_js_code_fence_stall_latch_and_recovery(tmp_path: Path) -> None:
    # 1) Python StreamSettleTracker: odd fence holds past 2s, recovers cleanly when closed
    tr_rec = web_relay.StreamSettleTracker(baseline_count=0, min_stable_hits=3, min_stable_span_s=2.0)
    odd_md = "Intro\n  ```python\nx = 1"
    s1 = tr_rec.update(text=odd_md, response_count=1, stop_visible=False, now=0.0)
    s2 = tr_rec.update(text=odd_md, response_count=1, stop_visible=False, now=3.0)
    s3 = tr_rec.update(text=odd_md, response_count=1, stop_visible=False, now=5.0)
    assert s3.settled is False, "Unclosed fence must not settle at 5s (<8s latch)"

    closed_md = odd_md + "\n  ```\nDone."
    s4 = tr_rec.update(text=closed_md, response_count=1, stop_visible=False, now=6.0)
    assert s4.stall_recovered == 1
    assert s4.possible_truncation is False
    s5 = tr_rec.update(text=closed_md, response_count=1, stop_visible=False, now=7.0)
    s6 = tr_rec.update(text=closed_md, response_count=1, stop_visible=False, now=8.0)
    assert s6.settled is True
    assert s6.stall_recovered == 1
    assert s6.possible_truncation is False

    # 2) Python StreamSettleTracker: still odd past 8.0s settles passively with possible_truncation=True
    tr_trunc = web_relay.StreamSettleTracker(baseline_count=0, min_stable_hits=3, min_stable_span_s=2.0)
    t0 = tr_trunc.update(text="x", response_count=1, stop_visible=False, now=10.0, sig_override="s1", unclosed_fence=True)
    t1 = tr_trunc.update(text="x", response_count=1, stop_visible=False, now=15.0, sig_override="s1", unclosed_fence=True)
    assert t1.settled is False
    t2 = tr_trunc.update(text="x", response_count=1, stop_visible=False, now=18.0, sig_override="s1", unclosed_fence=True)
    assert t2.settled is True
    assert t2.possible_truncation is True
    assert t2.stall_recovered == 0

    # 3) JS STREAM_SETTLE_TRACKER_JS parity via Node
    node_bin = shutil.which("node")
    assert node_bin, "node binary required"
    js_probe = tmp_path / "check_fence_latch.mjs"
    js_probe.write_text(
        f"""
const mod = ({web_relay.STREAM_SETTLE_TRACKER_JS.strip()})();
const trRec = mod.createStreamSettleTracker({{ baselineCount: 0, minStableHits: 3, minStableSpanMs: 2000 }});
const r1 = trRec.update({{ len: 20, sig: "odd1", unclosedFence: true, count: 1, stopActive: false, now: 1000 }});
const r2 = trRec.update({{ len: 20, sig: "odd1", unclosedFence: true, count: 1, stopActive: false, now: 6000 }});
if (r2.settled) throw new Error("JS odd fence settled early at 5s");
const r3 = trRec.update({{ len: 30, sig: "closed1", unclosedFence: false, count: 1, stopActive: false, now: 7000 }});
const r4 = trRec.update({{ len: 30, sig: "closed1", unclosedFence: false, count: 1, stopActive: false, now: 8000 }});
const r5 = trRec.update({{ len: 30, sig: "closed1", unclosedFence: false, count: 1, stopActive: false, now: 9000 }});
if (!r5.settled || r5.stallRecovered !== 1 || r5.possibleTruncation !== false) {{
  throw new Error("JS recovery mismatch: " + JSON.stringify(r5));
}}

const trTrunc = mod.createStreamSettleTracker({{ baselineCount: 0, minStableHits: 3, minStableSpanMs: 2000 }});
trTrunc.update({{ len: 20, sig: "odd2", unclosedFence: true, count: 1, stopActive: false, now: 1000 }});
const p2 = trTrunc.update({{ len: 20, sig: "odd2", unclosedFence: true, count: 1, stopActive: false, now: 6000 }});
if (p2.settled) throw new Error("JS trunc settled at 5s");
const p3 = trTrunc.update({{ len: 20, sig: "odd2", unclosedFence: true, count: 1, stopActive: false, now: 9000 }});
if (!p3.settled || p3.possibleTruncation !== true || p3.stallRecovered !== 0) {{
  throw new Error("JS passive truncation mismatch: " + JSON.stringify(p3));
}}
console.log(JSON.stringify({{ ok: true }}));
""",
        encoding="utf-8",
    )
    proc = subprocess.run([node_bin, str(js_probe)], capture_output=True, text=True, check=True, timeout=10)
    assert json.loads(proc.stdout.strip()) == {"ok": True}


def test_c6_c7_c11_generated_script_contracts_and_harness_truncation_exec() -> None:
    harness_py = web_relay._build_browser_harness_relay_script(
        task_id="t_c6_c11",
        task_text="Ping",
        candidates=["4 Carbon"],
        timeout=30,
    )
    compile(harness_py, "<harness_c6>", "exec")
    probe_ret_block = harness_py.split("probe_expr = (", 1)[1].split("return {count:", 1)[1].split("})()", 1)[0]
    assert "normText" not in probe_ret_block
    assert "unclosedFence" in probe_ret_block
    assert "FIND_ACTIVE_TURN_JS_FN" in harness_py
    assert "TAG_BASELINE_TURNS_JS_FN" in harness_py

    ego_js = web_relay._build_ego_browser_relay_script(
        task_id="t_ego_c6",
        task_text="Ping",
        attachments=[],
        assets_out_dir="",
        gemini_url="https://gemini.google.com/app",
        candidates=["4 Carbon"],
        thinking="High",
        timeout=30,
    )
    daemon_js = relay_daemon._build_warm_pool_worker_script(
        worker_sock_path="/tmp/t_c6.sock",
        task_space_name="test-c6",
        pool_size=1,
        default_gemini_url="https://gemini.google.com/app",
        prewarm_on_start=False,
    )
    for script in (ego_js, daemon_js):
        assert "return { count: effCount, activeIdx, stopActive, err, len, imgCnt, svgCnt, sig, unclosedFence, hasHeader, hasSpinner, hasActions };" in script
        assert '.conversation-container, infinite-scroller, main' in script
        assert "attributes: false" in script
        assert "obsRoot.isConnected" in script

    # End-to-end fake-CDP browser-harness execution proving unclosedFence=True propagates possible_truncation=True
    clock = {"t": 100.0}

    def fake_js(expr: str):
        if "authSel" in expr and "accounts.google.com" in expr and "return state" not in expr:
            return ""
        if "bard-mode-menu-button" in expr and "getBoundingClientRect" in expr:
            return True
        if "cur_label" in expr or "btn.innerText" in expr:
            return "4 Carbon"
        if "execCommand" in expr:
            return True
        if expr.strip() == "document.querySelectorAll('model-response').length":
            return 0
        if "Send message" in expr:
            return True
        if "model-response" in expr and "empty ||" in expr:
            return True
        if "stopActive" in expr and "imgCnt" in expr:
            return {
                "count": 1,
                "activeIdx": 0,
                "stopActive": False,
                "hasSpinner": False,
                "err": False,
                "len": 24,
                "imgCnt": 0,
                "svgCnt": 0,
                "sig": "24:0:0:```python\nx=1",
                "unclosedFence": True,
                "href": "https://gemini.google.com/app/c_trunc",
            }
        if "window.__agyResp =" in expr:
            return 24
        if "window.__agyResp.slice(" in expr:
            return "# Result: t_c6_c11\n```python"
        if expr.strip() == "location.href":
            return "https://gemini.google.com/app/c_trunc"
        return ""

    def fake_cdp(method: str, **params):
        if method == "Target.createTarget":
            return {"targetId": "tab_c6"}
        if method == "Target.attachToTarget":
            return {"sessionId": "sess_c6"}
        if method == "Runtime.evaluate":
            return {"result": {"value": fake_js(params.get("expression", ""))}}
        return {}

    import io
    captured = io.StringIO()
    ns = {
        "current_tab": lambda: {"targetId": "t0", "url": "https://gemini.google.com/app"},
        "cdp": fake_cdp,
        "wait": lambda s: clock.__setitem__("t", clock["t"] + float(s)),
        "goto_url": lambda *a, **kw: None,
        "dispatch_key": lambda *a, **kw: None,
        "upload_file": lambda *a, **kw: None,
        "print": lambda *a, **kw: captured.write(" ".join(str(x) for x in a) + "\n"),
    }
    with mock.patch("time.monotonic", side_effect=lambda: clock["t"]), mock.patch(
        "time.sleep", side_effect=lambda s: clock.__setitem__("t", clock["t"] + float(s))
    ):
        exec(compile(harness_py, "<harness_trunc_exec>", "exec"), ns)
    res = web_relay._parse_harness_result_stdout(captured.getvalue())
    assert res is not None and res["ok"] is True
    assert res["possible_truncation"] is True
    assert res["stall_recovered"] == 0
    assert (clock["t"] - 100.0) >= 8.0


def test_b28_gemini_said_sentinel_and_cdk_visually_hidden_stripped(tmp_path: Path) -> None:
    # 1) Python sentinel & StreamSettleTracker reject "Gemini said"
    assert web_relay.is_bare_extraction_sentinel("Gemini said") is True
    assert web_relay.is_bare_extraction_sentinel("gemini said.") is True
    tr = web_relay.StreamSettleTracker(baseline_count=0, min_stable_hits=3, min_stable_span_s=2.0)
    for t in (0.0, 1.0, 2.5):
        snap = tr.update(text="Gemini said", response_count=1, stop_visible=False, now=t)
        assert snap.has_content is False
        assert snap.settled is False
    assert tr.max_len == 0
    assert tr.last_growth_at is None

    # 2) Node DOM verification: clone strips .cdk-visually-hidden before innerText fallback in EXTRACT_RESPONSE_MARKDOWN_JS & STREAM_SETTLE_TRACKER_JS
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node binary unavailable")
    probe_js = tmp_path / "check_b28.mjs"
    probe_js.write_text(
        f"""
const extractFn = ({web_relay.EXTRACT_RESPONSE_MARKDOWN_JS.strip()});
const settleMod = ({web_relay.STREAM_SETTLE_TRACKER_JS.strip()})();
const hiddenSpan = {{
  nodeType: 1, tagName: "SPAN", innerText: "Gemini said", textContent: "Gemini said",
  classList: {{ contains: (c) => c === "cdk-visually-hidden" }},
  matches: (s) => String(s).includes("cdk-visually-hidden"),
  getAttribute: () => null, hasAttribute: () => false, childNodes: [], children: [],
  parentNode: null,
  remove: function() {{ if (this.parentNode) this.parentNode._children = this.parentNode._children.filter((x) => x !== this); }}
}};
function makeRoot(withAnswer) {{
  const root = {{
    nodeType: 1, tagName: "MODEL-RESPONSE",
    _children: [hiddenSpan],
    classList: {{ contains: () => false }},
    matches: () => false, getAttribute: () => null, hasAttribute: () => false,
    get childNodes() {{ return this._children; }},
    get children() {{ return this._children; }},
    get innerText() {{ return this._children.map((c) => c.innerText || "").join("\\n").trim(); }},
    get textContent() {{ return this.innerText; }},
    querySelector: (sel) => String(sel).includes("cdk-visually-hidden") ? root._children.find((c) => c.matches(sel)) || null : null,
    querySelectorAll: (sel) => String(sel).includes("cdk-visually-hidden") ? root._children.filter((c) => c.matches(sel)) : [],
    cloneNode: () => {{
      const cl = makeRoot(withAnswer);
      cl._children = cl._children.map((c) => Object.assign({{}}, c, {{ parentNode: cl }}));
      return cl;
    }},
  }};
  if (withAnswer) {{
    root._children.push({{
      nodeType: 1, tagName: "P", innerText: "Real answer", textContent: "Real answer",
      classList: {{ contains: () => false }}, matches: () => false, getAttribute: () => null, hasAttribute: () => false,
      childNodes: [{{ nodeType: 3, nodeValue: "Real answer" }}], children: []
    }});
  }}
  hiddenSpan.parentNode = root;
  return root;
}}
const emptyRoot = makeRoot(false);
const fullRoot = makeRoot(true);
global.document = {{ querySelectorAll: () => [emptyRoot] }};
const exEmpty = extractFn({{ selectors: ["model-response"], minIndex: 0 }});
const stEmpty = settleMod.extractCleanResponseText(emptyRoot);
global.document = {{ querySelectorAll: () => [fullRoot] }};
const exFull = extractFn({{ selectors: ["model-response"], minIndex: 0 }});
const stFull = settleMod.extractCleanResponseText(fullRoot);
console.log(JSON.stringify({{ exEmpty, stEmpty, exFull, stFull }}));
""",
        encoding="utf-8",
    )
    proc = subprocess.run([node_bin, str(probe_js)], capture_output=True, text=True, check=True, timeout=10)
    out = json.loads(proc.stdout.strip())
    assert out["exEmpty"] == ""
    assert out["stEmpty"] == ""
    assert out["exFull"] == "Real answer"
    assert out["stFull"] == "Real answer"


def test_b28_dead_empty_spinner_fast_fails_but_growing_thoughts_survive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGY_BRIDGE_LEGACY_SINGLE_TAB", "0")
    import io

    def _run_sim(*, growing_thoughts: bool) -> Dict[str, Any]:
        script = web_relay._build_browser_harness_relay_script(
            task_id="t_b28_th",
            task_text="Analyze",
            gemini_url="https://gemini.google.com/u/1/app",
            candidates=["4 Neon"],
            thinking="XHigh",
            timeout=300,
        )
        clock = {"t": 0.0}
        answer_md = "# Result: t_b28_th\n\nAnswer after deep thoughts."

        def fake_js(expr: str) -> Any:
            if "authSel" in expr and "accounts.google.com" in expr and "return state" not in expr:
                return ""
            if "signinVis" in expr:
                return {"signinVis": False, "url": "https://gemini.google.com/u/1/app", "readyState": "complete", "hasBox": True, "hasModeBtn": True}
            if "boxVis" in expr and "modeVis" in expr:
                return {"boxVis": True, "modeVis": True, "readyState": "complete", "textLen": 10}
            if "bard-mode-menu-button" in expr and "getBoundingClientRect" in expr:
                return True
            if "cur_label" in expr or "btn.innerText" in expr:
                return "4 Neon"
            if ")().clickSendButton()" in expr or "execCommand" in expr or 'rich-textarea div[role="textbox"]' in expr:
                return True
            if expr.strip() == "document.querySelectorAll('model-response').length":
                return 0
            if "stopActive" in expr and "thoughtsLen" in expr:
                if growing_thoughts and clock["t"] >= 140.0:
                    return {"count": 1, "activeIdx": 0, "stopActive": False, "hasSpinner": False, "err": False, "len": len(answer_md), "thoughtsLen": 200, "imgCnt": 0, "svgCnt": 0, "sig": f"{len(answer_md)}:0:0:{answer_md}", "unclosedFence": False, "href": "https://gemini.google.com/u/1/app/c1"}
                return {
                    "count": 1,
                    "activeIdx": 0,
                    "stopActive": True,
                    "hasSpinner": True,
                    "err": False,
                    "len": 0,
                    "thoughtsLen": int(clock["t"]) + 10 if growing_thoughts else 0,
                    "imgCnt": 0,
                    "svgCnt": 0,
                    "sig": "0:0:0:",
                    "unclosedFence": False,
                    "href": "https://gemini.google.com/u/1/app/c1",
                }
            if "window.__agyResp =" in expr:
                return len(answer_md)
            if "window.__agyResp.slice(" in expr:
                return {"total": len(answer_md), "text": answer_md, "next": len(answer_md)}
            if expr.strip() == "location.href":
                return "https://gemini.google.com/u/1/app/c1"
            return ""

        def fake_cdp(method: str, **params: Any) -> Any:
            if method == "Target.createTarget":
                return {"targetId": "tab-b28"}
            if method == "Target.attachToTarget":
                return {"sessionId": "sess-b28"}
            if method == "Runtime.evaluate":
                return {"result": {"value": fake_js(params.get("expression", ""))}}
            return {}

        out = io.StringIO()
        ns = {"list_tabs": lambda include_chrome=False: [], "current_tab": lambda: {}, "cdp": fake_cdp, "wait": lambda s: clock.__setitem__("t", clock["t"] + float(s))}
        with mock.patch("sys.stdout", out), mock.patch("time.monotonic", side_effect=lambda: clock["t"]), mock.patch("time.sleep", return_value=None):
            exec(compile(script, "<b28_thoughts>", "exec"), ns, ns)
        parsed = web_relay._parse_harness_result_stdout(out.getvalue())
        assert parsed is not None
        return parsed

    dead_res = _run_sim(growing_thoughts=False)
    assert dead_res["ok"] is False
    assert "dead_empty_spinner" in dead_res["error"]

    live_res = _run_sim(growing_thoughts=True)
    assert live_res["ok"] is True
    assert "Answer after deep thoughts." in live_res["result_md"]
