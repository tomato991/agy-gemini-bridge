"""Round 5 Poteto Engineering property and invariant tests.

Locks every telemetry finding from the 2026-12-06 v3.1.0/v3.2.0 field audit:
  1. HTTP 402 billing circuit breaker + key-rotation reset + cascade failover
  2. Monotonic suggested_retry_timeout (never suggests smaller --timeout)
  3. Fast CDP connect timeout cap (<= 10s unless Allow popup pending)
  4. browser-harness Runtime.evaluate resilience + zero-reflow polling probe
  5. agy_guard hard-deny & advisory messages with real tracked file paths
  6. autopilot _LOCAL_CONTEXT_HINT_RE true positives & conceptual true negatives
  7. Three hidden telemetry bugs: CJK Auto pill, newline/pipe table sanitization,
     and INSUFFICIENT_SAMPLE readiness rendering (preserving passed=False safety)
  8. Swarm worker CLI guidance within AGENTS.md byte budget & server.json lockstep
"""

from __future__ import annotations

import ast
import io
import json
import os
import random
import socket
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "plugins" / "agy-gemini-bridge" / "scripts"
for _p in (str(REPO_ROOT), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import analytics  # noqa: E402
import autopilot  # noqa: E402
import bridge  # noqa: E402
import bridge_lint  # noqa: E402
import pool_router  # noqa: E402
import web_relay  # noqa: E402
import agy_guard  # noqa: E402


class TestHttp402BillingCircuitBreaker(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agy_r5_402_")
        self._state_file = Path(self._tmp.name) / "http_api_billing.json"
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "AGY_BRIDGE_HTTP_API_STATE": str(self._state_file),
                "AGY_GEMINI_API_KEY": "sk-test-key-alpha-1234567890",
            },
            clear=False,
        )
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_billing_error_classifier_property(self) -> None:
        self.assertTrue(pool_router.is_http_api_billing_error(402, ""))
        self.assertTrue(
            pool_router.is_http_api_billing_error(
                402,
                '{"error":{"code":402,"message":"Your prepayment credits are depleted.","status":"RESOURCE_EXHAUSTED"}}',
            )
        )
        self.assertTrue(
            pool_router.is_http_api_billing_error(
                403,
                "RESOURCE_EXHAUSTED: prepayment credits are depleted for billing account",
            )
        )
        for code in (400, 401, 404, 429, 500, 502, 503):
            self.assertFalse(
                pool_router.is_http_api_billing_error(code, "transient rate limit or server error"),
                f"status {code} with transient detail must not trip billing breaker",
            )

    def test_402_trips_cooldown_skips_fast_and_resets_on_key_rotation(self) -> None:
        cfg = {"api_pool_enabled": True, "api_pool_billing_cooldown_seconds": 3600}
        avail0, info0 = pool_router.check_http_api_available(cfg)
        self.assertTrue(avail0)
        self.assertEqual(info0["reason"], "ready")

        body = json.dumps(
            {
                "error": {
                    "code": 402,
                    "message": "Your prepayment credits are depleted.",
                    "status": "RESOURCE_EXHAUSTED",
                }
            }
        ).encode("utf-8")
        http_402 = urllib.error.HTTPError(
            url="https://example.invalid/v1beta/models/gemini-2.5-pro:generateContent",
            code=402,
            msg="Payment Required",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(body),
        )
        with mock.patch("urllib.request.urlopen", side_effect=http_402):
            with self.assertRaises(pool_router.HttpApiBillingError) as ctx:
                pool_router.relay_via_http_api(
                    "hello",
                    base_url="https://example.invalid/v1beta",
                    api_key="sk-test-key-alpha-1234567890",
                    model="gemini-2.5-pro",
                    timeout_s=5.0,
                    cfg=cfg,
                )
        self.assertIsInstance(ctx.exception, RuntimeError)
        self.assertTrue(self._state_file.exists())
        raw_state = self._state_file.read_text(encoding="utf-8")
        self.assertNotIn("sk-test-key-alpha-1234567890", raw_state)

        t0 = time.monotonic()
        avail1, info1 = pool_router.check_http_api_available(cfg)
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        self.assertFalse(avail1)
        self.assertTrue(str(info1.get("reason", "")).startswith("billing_cooldown_402"))
        self.assertGreater(float(info1.get("billing_cooldown_remaining_s", 0.0)), 3000.0)
        self.assertLess(elapsed_ms, 50.0)

        with mock.patch.dict(os.environ, {"AGY_GEMINI_API_KEY": "sk-test-key-beta-9999999999"}):
            avail2, info2 = pool_router.check_http_api_available(cfg)
        self.assertTrue(avail2)
        self.assertEqual(info2["reason"], "ready")

    def test_bridge_failover_advances_past_http_402_and_passes_cfg_to_local_llm(self) -> None:
        src = (REPO_ROOT / "bridge.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        local_calls = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_relay_via_local_llm":
                kw_names = {kw.arg for kw in node.keywords if kw.arg}
                local_calls.append((node.lineno, kw_names))
        self.assertGreaterEqual(len(local_calls), 2)
        for lineno, kw_names in local_calls:
            self.assertIn("cfg", kw_names, f"_relay_via_local_llm at bridge.py:{lineno} must pass cfg=cfg")

        with tempfile.TemporaryDirectory(prefix="agy_r5_root_") as td:
            root = Path(td)
            (root / "01_INBOX").mkdir()
            (root / "02_OUTBOX").mkdir()
            fake_cascade = [("http-api", "gemini-2.5-pro", "High"), ("local-llm", "qwen-local", "Low")]
            with mock.patch.object(pool_router, "build_model_cascade", return_value=fake_cascade), \
                 mock.patch.object(bridge, "_relay_via_http_api_channel", side_effect=pool_router.HttpApiBillingError("HTTP API error 402: prepayment credits are depleted")), \
                 mock.patch.object(bridge, "_relay_via_local_llm", return_value="# Result: t_402\n\nfallback ok\n") as m_loc:
                md, meta, used_m, used_mode, _ = bridge._execute_web_relay_with_failover(
                    root=root,
                    task_id="t_402",
                    selected_mode="browser-harness",
                    task_text="short prompt",
                    snapshot_path=None,
                    extra_attachments=[],
                    target_model="4 Neon",
                    target_thinking="XHigh",
                    timeout=60,
                    explicit_gem_url=None,
                    task_type="research",
                    cfg={"api_pool_enabled": True, "local_llm_url": "http://127.0.0.1:11435"},
                    cdp_url="http://127.0.0.1:9222",
                    llm_url="http://127.0.0.1:11435",
                    llm_model="qwen-local",
                    wait_allow_seconds=5.0,
                    upload_timeout=10.0,
                    debug_upload=False,
                    active_port_file=None,
                    tool_mode=None,
                    assets_out_dir=None,
                    use_warm=False,
                    cold=True,
                    strict_warm=False,
                    pool_size=1,
                    inline_fallback=False,
                    prompt_chars=12,
                    has_files_or_diff=False,
                    allow_cross_pool_fallback=True,
                    model_explicit=False,
                )
            self.assertEqual(used_mode, "local-llm")
            self.assertIn("fallback ok", md)
            self.assertEqual(meta.get("cascade_hops"), 1)
            self.assertIn("cfg", m_loc.call_args.kwargs)


class TestRetryTimeoutAndCdpResilience(unittest.TestCase):
    def test_suggested_retry_timeout_monotonic_property(self) -> None:
        rng = random.Random(20261206)
        samples = [0, 1, 15, 30, 45, 180, 240, 299, 300, 360, 480, 600, 780, 899, 900, 1200]
        samples.extend(rng.randint(1, 1200) for _ in range(100))
        for cur in samples:
            sug = web_relay.suggested_retry_timeout(cur)
            self.assertGreaterEqual(sug, 300, f"cur={cur} -> sug={sug}")
            if cur < 900:
                self.assertGreater(sug, cur, f"must never suggest <= current timeout: cur={cur} -> sug={sug}")
                self.assertLessEqual(sug, 900)
            else:
                self.assertGreaterEqual(sug, cur)

    def test_timeout_messages_never_suggest_smaller_timeout(self) -> None:
        msg_360 = web_relay._format_timeout_recovery_hint(
            base_msg="Runtime.evaluate timed out", task_id="tid_360", timeout_s=360
        )
        self.assertNotIn("--timeout 300", msg_360)
        self.assertIn("--timeout 480 (current 360s)", msg_360)

        msg_600 = web_relay._format_timeout_recovery_hint(
            base_msg="Timed out", task_id="tid_600", timeout_s=600
        )
        self.assertIn("--timeout 720 (current 600s)", msg_600)

        msg_180 = web_relay._format_timeout_recovery_hint(
            base_msg="Timed out", task_id="tid_180", timeout_s=180
        )
        self.assertIn("--timeout 300 (current 180s)", msg_180)

        hs_360 = web_relay._build_browser_harness_relay_script(
            task_id="tid_h", task_text="hi", timeout=360
        )
        self.assertIn("--timeout 480", hs_360)
        self.assertNotIn("--timeout 300", hs_360)

        ego_360 = web_relay._build_ego_browser_relay_script(
            task_id="tid_e",
            task_text="hi",
            attachments=(),
            assets_out_dir="",
            gemini_url="https://gemini.google.com/app",
            candidates=["4 Neon"],
            thinking="XHigh",
            timeout=360,
        )
        self.assertIn("--timeout 480", ego_360)
        self.assertNotIn("--timeout 300", ego_360)

    def test_cdp_connect_timeout_cap_property(self) -> None:
        for w in (1.0, 5.0, 10.0, 30.0, 60.0, 120.0):
            capped = web_relay.resolve_cdp_connect_timeout_ms(w, allow_pending=False)
            self.assertLessEqual(capped, int(web_relay.DEFAULT_CDP_CONNECT_TIMEOUT_SECONDS * 1000))
            self.assertGreaterEqual(capped, 1000)

            full = web_relay.resolve_cdp_connect_timeout_ms(w, allow_pending=True)
            self.assertEqual(full, max(1000, int(w * 1000)))

    def test_closed_loopback_ws_preprobe_fails_fast(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            unused_port = s.getsockname()[1]
        t0 = time.monotonic()
        ok, reason = web_relay._probe_cdp_target_tcp(f"ws://127.0.0.1:{unused_port}/devtools/browser/abc", timeout=0.5)
        elapsed = time.monotonic() - t0
        self.assertFalse(ok)
        self.assertIn(str(unused_port), reason)
        self.assertLess(elapsed, 1.0)

    def test_harness_script_eval_timeout_resilience_and_textcontent_fastpath(self) -> None:
        hs = web_relay._build_browser_harness_relay_script(
            task_id="tid_res", task_text="hi", timeout=360
        )
        self.assertIn("_response_timeout=EXTRACT_EVAL_TIMEOUT_S", hs)
        self.assertIn("consecutive_eval_timeouts", hs)
        self.assertIn("latest.textContent", hs)
        self.assertNotIn("const rawT = (latest.innerText || latest.textContent || '').trim();", hs)


class TestGuardAndAutopilotFilters(unittest.TestCase):
    def test_collect_session_offload_files_property(self) -> None:
        cwd = "/work/demo"
        state = {
            "large_files": ["/work/demo/b.py", "/work/demo/a.py"],
            "file_read_lines": {
                "/work/demo/c.py": 900,
                "/work/demo/a.py": 500,
                "/work/demo/b.py": 120,
                "/work/demo/d.py": 80,
                "/work/demo/e.py": 70,
                "/work/demo/f.py": 60,
                "/work/demo/g.py": 50,
            },
        }
        files = agy_guard._collect_session_offload_files(state, extra_paths=["/work/demo/b.py"], cwd=cwd, max_files=6)
        self.assertEqual(len(files), 6)
        self.assertEqual(len(set(files)), 6)
        self.assertEqual(files[0], "c.py")
        self.assertIn("a.py", files)
        self.assertIn("b.py", files)
        for p in files:
            self.assertFalse(p.startswith("/work/demo/"))

    def test_deny_message_puts_bridge_run_with_real_files_first(self) -> None:
        msg = agy_guard._format_budget_deny_reason(
            trig_reason="cumulative_budget_reached",
            large_count=2,
            file_lines=2400,
            cum_bytes=131072,
            tracked_files=["src/core.py", "src/router.py"],
        )
        self.assertIn('mcp_agy-gemini-bridge_bridge_run(project=".", files="src/core.py,src/router.py"', msg)
        idx_opt_a = msg.index("Option A")
        idx_bridge = msg.index("mcp_agy-gemini-bridge_bridge_run")
        idx_opt_b = msg.index("Option B")
        idx_slice = msg.index("<=150-line slices")
        self.assertLess(idx_opt_a, idx_bridge)
        self.assertLess(idx_bridge, idx_opt_b)
        self.assertLess(idx_opt_b, idx_slice)

        msg_large = agy_guard._format_budget_deny_reason(
            trig_reason="large_file_budget_reached",
            large_count=3,
            file_lines=650,
            cum_bytes=65536,
            tracked_files=["web_relay.py"],
        )
        self.assertIn('files="web_relay.py"', msg_large)
        self.assertLess(msg_large.index("bridge_run"), msg_large.index("<=150-line slices"))

    def test_autopilot_local_context_hint_tp_and_tn(self) -> None:
        true_positives = [
            # Friend's exact cancelled autopilot pre-dispatch prompt (unicode-escaped)
            "\u4ece\u6628\u5929\u4e0b\u5348\u5b8c\u6210agy bridge 3.1.0\u5347\u7ea7\u540e\u5230\u73b0\u5728\u7684\u6570\u636e\u8bf7\u4f60\u8c03\u53d6\u5e76\u6574\u7406\u5e76\u5206\u6790\u4e00\u4e0b",
            "\u67e5\u4e00\u4e0b\u672c\u673a\u9065\u6d4b\u548c\u8fdb\u7a0b\u72b6\u6001",
            "\u5e2e\u6211\u7edf\u8ba1\u672c\u5730\u7528\u91cf\u6570\u636e\u548c\u62a5\u9519\u65e5\u5fd7",
            "\u68c0\u67e5\u5bbf\u4e3b\u673a\u7aef\u53e3\u5360\u7528\u60c5\u51b5",
            "Please check local telemetry and recent upgrade metrics on this machine",
            "Inspect running processes and port usage for agy-bridge",
        ]
        for prompt in true_positives:
            self.assertIsNotNone(
                autopilot._LOCAL_CONTEXT_HINT_RE.search(prompt),
                f"Expected local-context match for TP prompt: {prompt!r}",
            )

        true_negatives = [
            "Explain how OpenTelemetry works in distributed systems",
            "Compare React vs Vue for a small dashboard",
            "What are general database schema upgrade best practices?",
            "\u4ec0\u4e48\u662f\u8fdb\u7a0b\u548c\u7ebf\u7a0b\u7684\u533a\u522b",
            "\u6570\u636e\u5e93\u7248\u672c\u8fc1\u79fb\u7684\u901a\u7528\u6700\u4f73\u5b9e\u8df5\u662f\u4ec0\u4e48",
            "Summarize the trade-offs between REST and gRPC",
        ]
        for prompt in true_negatives:
            self.assertIsNone(
                autopilot._LOCAL_CONTEXT_HINT_RE.search(prompt),
                f"Unexpected local-context false positive for TN prompt: {prompt!r}",
            )


class TestHiddenTelemetryBugsAndSwarmGuidance(unittest.TestCase):
    def test_hidden_bug_a_cjk_auto_pill_preserves_requested_model(self) -> None:
        for pill in ("", "Auto", "auto", "default", "\u81ea\u52a8", "\u81ea\u52d5"):
            eff, mismatched, _raw = bridge._resolve_effective_used_model("4 Neon", pill)
            self.assertEqual(eff, "4 Neon", f"pill={pill!r} overwrote explicit model")
            if pill:
                self.assertTrue(mismatched)

    def test_hidden_bug_b_markdown_table_newline_and_pipe_fuzz(self) -> None:
        rng = random.Random(20261206)
        alphabet = list("abcXYZ0123 \t\n\r|`-_") + ["\u9ad8", "\u81ea\u52a8", "\u6a21\u578b"]
        by_model = {
            "Neon\n\u9ad8": {
                "tasks": 3,
                "raw_input_tokens_est": 223000,
                "condensed_result_tokens_est": 6600,
                "direct_tokens_saved_est": 216400,
                "weighted_compression_ratio": 34.25,
                "avg_latency_s": 65.61,
            }
        }
        for i in range(100):
            s = "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 24))) + f"_{i}"
            canon, _ = analytics.canonicalize_web_model(s)
            self.assertNotIn("\n", canon)
            self.assertNotIn("\r", canon)
            by_model[s] = {
                "tasks": 1,
                "raw_input_tokens_est": 200,
                "condensed_result_tokens_est": 100,
                "direct_tokens_saved_est": 100,
                "weighted_compression_ratio": 2.0,
                "avg_latency_s": 10.0,
            }
        fake_report = {
            "generated_at_utc": "2026-12-06T00:00:00Z",
            "baseline_date": "2026-12-02",
            "baseline_frozen": True,
            "window": {"start": "2026-12-01", "end": "2026-12-06", "days": 6},
            "status": "comparable",
            "status_note": "ok",
            "baseline": {},
            "comparison": {},
            "offload_summary": {
                "completed_tasks": len(by_model),
                "by_channel": {"browser\n|harness": {"tasks": 1, "raw_input_tokens_est": 10, "condensed_result_tokens_est": 5, "direct_tokens_saved_est": 5, "weighted_compression_ratio": 2.0}},
                "by_task_type": {},
                "by_web_model": by_model,
            },
            "guard_funnel": {},
        }
        md = analytics.render_markdown(fake_report)
        self.assertNotIn("4.0x Compounded", md)
        self.assertNotIn("compounded_tokens_saved_est", md)
        table_rows = [ln for ln in md.splitlines() if ln.startswith("| web_model |")]
        self.assertEqual(len(table_rows), len(by_model))
        for row in table_rows:
            self.assertTrue(row.endswith(" |"), f"broken markdown row: {row!r}")
            unescaped_pipes = row.replace(r"\|", "").count("|")
            self.assertEqual(unescaped_pipes, 8, f"pipe corruption in row: {row!r}")

    def test_hidden_bug_c_readiness_insufficient_sample_display(self) -> None:
        chk = analytics._build_rate_readiness_check(
            sample_n=16,
            min_sample=30,
            rate=1.0,
            threshold=0.98,
            op=">=",
        )
        rd = {
            "status": "INSUFFICIENT_DATA",
            "policy_version": "3.2.0-autopilot",
            "human_review_required": True,
            "auto_enforce_allowed": False,
            "checks": {
                "matured_started_episodes": {"passed": False, "actual": 16, "required": ">= 30"},
                "bridge_collection_rate": chk,
                "stop_audit_uncollected_rate": analytics._build_rate_readiness_check(
                    sample_n=13, min_sample=30, rate=0.076923, threshold=0.02, op="<="
                ),
            },
        }
        self.assertFalse(chk["passed"], "safety gate must stay passed=False below min sample")
        self.assertEqual(chk.get("status"), "INSUFFICIENT_SAMPLE")
        self.assertEqual(rd["checks"]["stop_audit_uncollected_rate"].get("status"), "FAIL")
        md = analytics.render_markdown(
            {
                "generated_at_utc": "2026-12-06T00:00:00Z",
                "baseline_date": "2026-12-02",
                "baseline_frozen": True,
                "window": {},
                "status": "insufficient",
                "baseline": {},
                "comparison": {},
                "offload_summary": {},
                "guard_funnel": {"readiness": rd},
            }
        )
        self.assertIn("`bridge_collection_rate` | INSUFFICIENT_SAMPLE (n=16/30) | 1.0 | >= 0.98", md)
        self.assertNotIn("`bridge_collection_rate` | FAIL | 1.0 | >= 0.98", md)

    def test_swarm_worker_cli_guidance_and_lint_lockstep(self) -> None:
        agents_md = (REPO_ROOT / "plugins" / "agy-gemini-bridge" / "rules" / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("agy-bridge run", agents_md)
        self.assertIn("Swarm", agents_md)
        res = bridge_lint.run_lint(REPO_ROOT)
        self.assertTrue(res["ok"], f"bridge_lint failed: {res}")
        lockstep = next(c for c in res["checks"] if c["name"] == "version_lockstep")
        self.assertIn("server.json", str(lockstep))


if __name__ == "__main__":
    unittest.main()
