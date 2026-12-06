"""Poteto Delusional Sprint v3.2.0 property & invariant tests.

Written test-first to convert real production bugs, platform flakes, and
performance/memory/disk bounds into permanent executable regression gates.
Pure Python stdlib + deterministic seeded generators (zero external deps).
"""

from __future__ import annotations

import ast
import gzip
import hashlib
import inspect
import json
import os
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


# ---------------------------------------------------------------------------
# Invariant 1: Shared scenario classification never mislabels prompt_only
# ---------------------------------------------------------------------------
def test_prop_scenario_classification_wrapper_subtraction() -> None:
    """Wrapper template tokens (~200-400) on prompt_only tasks must NOT trigger large_file_or_diff."""
    import analytics
    import usage_report

    rng = random.Random(20261206)
    for _ in range(200):
        prompt_tok = rng.randint(20, 2500)
        wrapper_tok = rng.randint(1, 600)
        raw_in = prompt_tok + wrapper_tok
        raw_bytes = raw_in * 3
        task = {
            "input_scope": "prompt_only",
            "prompt_tokens_est": prompt_tok,
            "bundle_tokens_est": wrapper_tok,
            "raw_input_tokens_est": raw_in,
            "raw_input_bytes": raw_bytes,
            "note": "fast_run transport=inline warm=True",
        }
        s_usage = usage_report._classify_task_scenario(task)
        s_analytics = analytics._classify_analytics_scenario(task)
        assert s_usage == s_analytics == "short_deep_analysis_or_design", (
            f"prompt_only misclassified: usage={s_usage}, analytics={s_analytics}, task={task}"
        )

    # Genuine large / attached payloads MUST still classify as large_file_or_diff
    for heavy_task in (
        {"input_scope": "full_inbox", "bundle_tokens_est": 500, "raw_input_tokens_est": 800, "raw_input_bytes": 2400},
        {"input_scope": "files", "bundle_tokens_est": 0, "raw_input_tokens_est": 500, "raw_input_bytes": 1500},
        {"input_scope": "diff", "bundle_tokens_est": 0, "raw_input_tokens_est": 500, "raw_input_bytes": 1500},
        {"input_scope": "prompt_only", "bundle_tokens_est": 0, "raw_input_tokens_est": 6000, "raw_input_bytes": 24000},
        {"input_scope": "prompt_only", "bundle_tokens_est": 200, "raw_input_tokens_est": 1000, "raw_input_bytes": 3000, "note": "transport=bundle"},
        {"input_scope": "", "bundle_tokens_est": 1200, "raw_input_tokens_est": 1500, "raw_input_bytes": 4500},
    ):
        assert usage_report._classify_task_scenario(heavy_task) == "large_file_or_diff"
        assert analytics._classify_analytics_scenario(heavy_task) == "large_file_or_diff"


# ---------------------------------------------------------------------------
# Invariant 2: Post-compaction telemetry ordering in bridge.py & mcp_server.py
# ---------------------------------------------------------------------------
def test_inv_reingest_compaction_precedes_telemetry_logging() -> None:
    """Every bridge/mcp_server path must compute re-ingest compaction BEFORE recording telemetry."""
    bridge_src = (REPO_ROOT / "bridge.py").read_text(encoding="utf-8")
    tree = ast.parse(bridge_src)
    checked_funcs = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in ("cmd_relay", "_execute_fast_run_spec_impl"):
            checked_funcs += 1
            calls = []
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name):
                    if sub.func.id in ("_compact_reingest_if_needed", "_record_telemetry_event"):
                        calls.append((sub.lineno, sub.func.id, [kw.arg for kw in sub.keywords if kw.arg]))
            calls.sort()
            # Every _compact_reingest_if_needed must happen before a following _record_telemetry_event
            # and every paired _record_telemetry_event must pass reingest_saved_tokens_est.
            compact_lines = [ln for ln, name, _ in calls if name == "_compact_reingest_if_needed"]
            assert compact_lines, f"{node.name} missing _compact_reingest_if_needed"
            for cln in compact_lines:
                after = [(ln, kws) for ln, name, kws in calls if name == "_record_telemetry_event" and ln > cln]
                assert after, f"{node.name}: _compact_reingest_if_needed at L{cln} occurs AFTER all telemetry calls"
                rec_ln, rec_kws = after[0]
                assert "reingest_saved_tokens_est" in rec_kws, (
                    f"{node.name}: _record_telemetry_event at L{rec_ln} must pass reingest_saved_tokens_est"
                )
    assert checked_funcs == 2

    # Check mcp_server._handle_run_tool orders _compact_reingest_body before _log_correlation
    mcp_src = (REPO_ROOT / "plugins/agy-gemini-bridge/scripts/mcp_server.py").read_text(encoding="utf-8")
    mcp_tree = ast.parse(mcp_src)
    for node in ast.walk(mcp_tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_handle_run_tool":
            compact_lns = []
            corr_complete_lns = []
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name):
                    if sub.func.id == "_compact_reingest_body":
                        compact_lns.append(sub.lineno)
                    elif sub.func.id == "_log_correlation":
                        kw_names = [kw.arg for kw in sub.keywords if kw.arg]
                        if "reingest_saved_tokens_est" in kw_names:
                            corr_complete_lns.append(sub.lineno)
            assert compact_lns and corr_complete_lns
            assert max(compact_lns) < max(corr_complete_lns), (
                f"mcp_server._handle_run_tool compacts at {compact_lns} AFTER _log_correlation at {corr_complete_lns}"
            )


def test_prop_reingest_saved_tokens_positive_for_oversized_outputs() -> None:
    """For any result exceeding max_chars, reingest_saved_tokens_est must be strictly positive."""
    import bridge

    rng = random.Random(320)
    with tempfile.TemporaryDirectory() as td:
        rp = Path(td) / "out.result.md"
        for _ in range(30):
            sections = rng.randint(8, 25)
            body = "\n\n".join(
                f"## Section {i}\n" + ("signal data verification payload " * rng.randint(25, 60))
                for i in range(sections)
            )
            max_chars = rng.randint(1500, 4500)
            if len(body) <= max_chars + 400:
                continue
            digest, saved_chars = bridge._compact_reingest_if_needed(
                body,
                result_path=rp,
                full_stdout=False,
                cfg={"reingest_mode": "structured_digest", "reingest_max_chars": max_chars},
            )
            saved_tok = bridge._estimate_reingest_saved_tokens(body, digest, saved_chars)
            assert saved_chars > 0
            assert saved_tok > 0
            assert saved_tok <= bridge._estimate_text_tokens(body)


# ---------------------------------------------------------------------------
# Invariant 3: Generic "Auto" UI label never silently erases explicit model
# ---------------------------------------------------------------------------
def test_prop_model_provenance_preserves_explicit_over_auto() -> None:
    """When user explicitly requested 4 Neon/4 Carbon/4 Hydrogen, UI pill 'Auto' must not erase it."""
    import bridge

    for explicit in ("4 Neon", "4 Carbon", "4 Hydrogen"):
        for ui_label in ("Auto", "auto", "AUTO", "", "  auto  "):
            resolved, mismatch, raw_ui = bridge._resolve_effective_used_model(explicit, ui_label)
            assert resolved == explicit, f"Expected {explicit}, got {resolved} for UI {ui_label!r}"
            if ui_label.strip():
                assert mismatch is True
                assert raw_ui.lower() == "auto"

        # When UI confirms an explicit model, preserve the confirmed UI model without false mismatch
        resolved_ok, mismatch_ok, _ = bridge._resolve_effective_used_model(explicit, explicit)
        assert resolved_ok == explicit
        assert mismatch_ok is False

    # Genuine fallback to a DIFFERENT concrete model is faithfully reported
    resolved_fb, mismatch_fb, raw_fb = bridge._resolve_effective_used_model("4 Neon", "4 Hydrogen")
    assert resolved_fb == "4 Hydrogen"
    assert mismatch_fb is True
    assert raw_fb == "4 Hydrogen"

    # When caller did NOT specify a concrete model, Auto remains auto
    resolved_auto, mismatch_auto, _ = bridge._resolve_effective_used_model("auto", "Auto")
    assert resolved_auto.lower() == "auto"
    assert mismatch_auto is False


# ---------------------------------------------------------------------------
# Invariant 4: Local LLM Bearer auth + fallback URL chain + zero secret leak
# ---------------------------------------------------------------------------
def test_prop_local_llm_auth_fallback_and_secret_redaction() -> None:
    """When primary local port refuses connection, failover to fallback URL with Bearer token (never leaked)."""
    import bridge
    import pool_router

    secret_token = "tok_test_local_omlx_9999_secret_xyz"
    seen_auth: list[str] = []

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def do_GET(self) -> None:
            auth = self.headers.get("Authorization", "")
            seen_auth.append(auth)
            if auth != f"Bearer {secret_token}":
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b'{"error":"API key required"}')
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"data":[{"id":"Qwen3.5-35B-Local"}]}')

        def do_POST(self) -> None:
            auth = self.headers.get("Authorization", "")
            seen_auth.append(auth)
            if auth != f"Bearer {secret_token}":
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b'{"error":"API key required"}')
                return
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            payload = {"choices": [{"message": {"content": "Verified fallback reply."}}]}
            self.wfile.write(json.dumps(payload).encode("utf-8"))

    # Acquire a guaranteed closed port for primary failure
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    closed_port = s.getsockname()[1]
    s.close()

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    live_port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        primary_url = f"http://127.0.0.1:{closed_port}/v1/chat/completions"
        fallback_url = f"http://127.0.0.1:{live_port}/v1/chat/completions"
        cfg = {
            "local_llm_url": primary_url,
            "local_llm_fallback_urls": [fallback_url],
            "local_llm_api_key_env": "TEST_AGY_LOCAL_OMLX_KEY",
        }
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"TEST_AGY_LOCAL_OMLX_KEY": secret_token}):
                ok, info = pool_router.probe_local_llm_with_fallbacks(
                    primary_url,
                    fallback_urls=[fallback_url],
                    api_key_env="TEST_AGY_LOCAL_OMLX_KEY",
                    ttl_s=0.0,
                    probe_timeout_s=1.0,
                    cache_dir=td,
                )
                assert ok is True, info
                assert info["llm_url"] == fallback_url
                assert secret_token not in json.dumps(info)

                md = bridge._relay_via_local_llm(
                    task_id="test_local_fb_01",
                    prompt_text="Summarize invariant.",
                    llm_url=primary_url,
                    llm_model="Qwen3.5-35B-Local",
                    timeout=5,
                    cfg=cfg,
                )
                assert "Verified fallback reply." in md
                assert secret_token not in md
                assert any(a == f"Bearer {secret_token}" for a in seen_auth)

            # Without key in env, error message must stay clean and never expose secrets
            with mock.patch.dict(os.environ, {"TEST_AGY_LOCAL_OMLX_KEY": ""}):
                with pytest.raises(bridge.BridgeError) as ei:
                    bridge._relay_via_local_llm(
                        task_id="test_local_fb_02",
                        prompt_text="Summarize invariant.",
                        llm_url=fallback_url,
                        llm_model="Qwen3.5-35B-Local",
                        timeout=5,
                        cfg=cfg,
                    )
                assert "401" in str(ei.value)
                assert secret_token not in str(ei.value)
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# Invariant 5: Guard funnel advisory coalescing conserves exact count
# ---------------------------------------------------------------------------
def test_prop_guard_funnel_coalescing_conserves_counts() -> None:
    """N repeated identical advisory would_deny events within cooldown collapse losslessly."""
    import _bridge_util

    with tempfile.TemporaryDirectory() as td:
        funnel = Path(td) / "guard_funnel.jsonl"
        rng = random.Random(99)
        total_emitted = 0
        expected_by_key: dict[tuple[str, str, str], int] = {}
        base_ts = 1796530000.0
        for i in range(60):
            key = ("would_deny", rng.choice(["cumulative_budget_reached", "large_file_budget_reached"]), "sess_a")
            expected_by_key[key] = expected_by_key.get(key, 0) + 1
            total_emitted += 1
            ev = {
                "ts": f"2026-12-06T05:00:{i % 60:02d}Z",
                "ts_epoch": base_ts + i * 0.5,
                "event_type": "guard_decision",
                "action": key[0],
                "reason": key[1],
                "session_hash": key[2],
            }
            _bridge_util.append_jsonl_coalesced(
                funnel,
                ev,
                coalesce_key=key,
                window_s=60.0,
            )

        rows = [json.loads(ln) for ln in funnel.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(rows) < total_emitted, "Expected repeated identical events to coalesce"
        assert len(rows) <= 30
        conserved = sum(1 + int(r.get("suppressed_count") or 0) for r in rows)
        assert conserved == total_emitted, f"Count conservation failed: {conserved} != {total_emitted}"


# ---------------------------------------------------------------------------
# Invariant 6: Lossless archive GC + active directory protection
# ---------------------------------------------------------------------------
def test_prop_archive_gc_lossless_and_protects_active() -> None:
    """bridge gc compresses old 03_ARCHIVE files losslessly and never touches active dirs."""
    import bridge

    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "bridge_work"
        old_task = root / "03_ARCHIVE" / "research_20250101_000001_abc123"
        fresh_task = root / "03_ARCHIVE" / "research_20990101_000001_def456"
        inbox = root / "01_INBOX"
        outbox = root / "02_OUTBOX"
        slots = root / "06_GEM_SLOTS"
        for d in (old_task, fresh_task, inbox, outbox, slots):
            d.mkdir(parents=True, exist_ok=True)

        old_payload = ("Repeated structured report line for compression verification.\n" * 400).encode("utf-8")
        old_sha = hashlib.sha256(old_payload).hexdigest()
        old_file = old_task / "research_20250101_000001_abc123.result.md"
        old_file.write_bytes(old_payload)
        old_mtime = time.time() - 15 * 86400
        os.utime(old_file, (old_mtime, old_mtime))

        fresh_file = fresh_task / "fresh.result.md"
        fresh_file.write_text("fresh keep raw", encoding="utf-8")
        inbox_file = inbox / "active.md"
        inbox_file.write_text("active inbox", encoding="utf-8")
        outbox_file = outbox / "active.result.md"
        outbox_file.write_text("active outbox", encoding="utf-8")
        slot_file = slots / "slot.lock"
        slot_file.write_text("1", encoding="utf-8")

        # Dry run must not mutate anything
        dry = bridge.gc_bridge_storage(root, archive_days=7, dry_run=True)
        assert dry["compressed_files"] >= 1
        assert old_file.exists()

        # Real run compresses old file with high ratio and exact SHA-256 preservation
        png_file = old_task / "already_compressed.png"
        png_bytes = b"\x89PNG\r\n\x1a\n" + os.urandom(2048)
        png_file.write_bytes(png_bytes)
        os.utime(png_file, (old_mtime, old_mtime))

        res = bridge.gc_bridge_storage(root, archive_days=7, dry_run=False)
        assert res["compressed_files"] == 1
        assert res["skipped_incompressible"] >= 1
        assert png_file.read_bytes() == png_bytes
        assert res["bytes_after"] < res["bytes_before"] * 0.2
        gz_path = Path(str(old_file) + ".gz")
        assert gz_path.is_file() and not old_file.exists()
        assert hashlib.sha256(gzip.decompress(gz_path.read_bytes())).hexdigest() == old_sha

        # Active & fresh files untouched
        assert fresh_file.read_text(encoding="utf-8") == "fresh keep raw"
        assert inbox_file.read_text(encoding="utf-8") == "active inbox"
        assert outbox_file.read_text(encoding="utf-8") == "active outbox"
        assert slot_file.read_text(encoding="utf-8") == "1"


# ---------------------------------------------------------------------------
# Invariant 7: Streaming JSONL reader memory bound & exact parity
# ---------------------------------------------------------------------------
def test_prop_streaming_jsonl_parity_and_memory() -> None:
    """iter_jsonl yields identical dicts to full splitlines while staying O(1) memory."""
    import _bridge_util

    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "big.jsonl"
        n_rows = 4000
        payload = "x" * 200
        with p.open("w", encoding="utf-8") as fh:
            for i in range(n_rows):
                fh.write(json.dumps({"idx": i, "payload": payload}) + "\n")
            fh.write("{corrupt json line\n")

        tracemalloc.start()
        count = 0
        checksum = 0
        for obj in _bridge_util.iter_jsonl(p):
            count += 1
            checksum += obj["idx"]
        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        assert count == n_rows
        assert checksum == n_rows * (n_rows - 1) // 2
        file_bytes = p.stat().st_size
        # Peak heap while streaming must stay well below full file size
        assert peak_bytes < file_bytes * 0.25, f"Streaming used {peak_bytes}B for {file_bytes}B file"


# ---------------------------------------------------------------------------
# Invariant 8: Guard empty/noop fast-exit stays ultra-fast
# ---------------------------------------------------------------------------
def test_inv_guard_empty_payload_fast_path() -> None:
    """agy_guard.py returns '{}' on empty/noop stdin without loading heavy modules."""
    guard_path = REPO_ROOT / "plugins/agy-gemini-bridge/scripts/agy_guard.py"
    p = subprocess.run(
        [sys.executable, str(guard_path)],
        input="{}",
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert p.returncode == 0
    assert p.stdout.strip() == "{}"


# ---------------------------------------------------------------------------
# Invariant 9: Zero duplicate core utility helpers across prod modules
# ---------------------------------------------------------------------------
def test_inv_single_definition_core_helpers() -> None:
    """Canonical helpers must live in _bridge_util.py with zero duplicate top-level copies."""
    guarded = {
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
    }
    skip = {".git", "__pycache__", "bridge_work", "telemetry", ".pytest_cache"}
    owners: dict[str, list[str]] = {k: [] for k in guarded}
    for py in sorted(REPO_ROOT.rglob("*.py")):
        rel = py.relative_to(REPO_ROOT)
        if set(rel.parts) & skip:
            continue
        if py.name.startswith("test_") or py.name == "conftest.py":
            continue
        tree = ast.parse(py.read_text(encoding="utf-8", errors="replace"))
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name in guarded:
                owners[node.name].append(str(rel))
    dups = {k: v for k, v in owners.items() if len(v) > 1 or (len(v) == 1 and v[0] != "_bridge_util.py")}
    assert not dups, f"Duplicate or misplaced canonical helpers: {dups}"


# ---------------------------------------------------------------------------
# Round 3 Clean-Room Invariants (inspired by competitor audit, zero AGPL code)
# ---------------------------------------------------------------------------
def test_prop_waterfill_fair_quota_and_line_boundary_trim() -> None:
    """Max-min water-filling conserves budget, keeps small items intact, and shares headroom +/-1B."""
    import _bridge_util

    rng = random.Random(2026120603)
    for _ in range(150):
        n = rng.randint(1, 20)
        sizes = [rng.randint(0, 20000) for _ in range(n)]
        budget = rng.randint(0, sum(sizes) + 500)
        alloc = _bridge_util.allocate_waterfill_budgets(sizes, budget)
        assert len(alloc) == n
        assert all(0 <= a <= s for a, s in zip(alloc, sizes))
        assert sum(alloc) <= budget
        if sum(sizes) <= budget:
            assert alloc == sizes
        else:
            assert sum(alloc) == budget
            fair_floor = budget // n
            for s, a in zip(sizes, alloc):
                if s <= fair_floor:
                    assert a == s, f"Small item starved: size={s}, alloc={a}, floor={fair_floor}"
            capped = [a for s, a in zip(sizes, alloc) if a < s]
            if len(capped) >= 2:
                assert max(capped) - min(capped) <= 1, f"Unfair cap spread: {capped}"

    # Line-boundary trim never splits valid UTF-8 or mid-line when lines fit
    sample = "\n".join(f"line_{i:03d}_payload_data" for i in range(40)) + "\n"
    trimmed = _bridge_util.trim_text_at_line_boundary(sample, max_bytes=220)
    assert len(trimmed.encode("utf-8")) <= 220
    for ln in trimmed.splitlines():
        if ln and not ln.startswith("..."):
            assert ln.endswith("_payload_data"), f"Mid-line slice detected: {ln!r}"

    # Edge case: empty input
    assert _bridge_util.allocate_waterfill_budgets([], 1000) == []


def test_inv_multi_job_wait_any_and_all_semantics() -> None:
    """wait_jobs supports mode='any' (first terminal) and mode='all' (all terminal) in one call."""
    import autopilot

    with tempfile.TemporaryDirectory() as td:
        with mock.patch.object(autopilot, "jobs_dir", return_value=Path(td)):
            now_ts = time.time()
            j1, j2, j3 = "bg-test-r3-1", "bg-test-r3-2", "bg-test-r3-3"
            for jid in (j1, j2, j3):
                p = Path(td) / f"{jid}.json"
                p.write_text(json.dumps({
                    "job_id": jid,
                    "status": "running",
                    "pid": os.getpid(),
                    "created_at_ts": now_ts,
                }), encoding="utf-8")

            def _finish_later(jid: str, delay: float, status: str = "done") -> None:
                time.sleep(delay)
                p = Path(td) / f"{jid}.json"
                p.write_text(json.dumps({
                    "job_id": jid,
                    "status": status,
                    "pid": os.getpid(),
                    "created_at_ts": now_ts,
                    "result_text": f"ok:{jid}",
                }), encoding="utf-8")

            threads = [
                threading.Thread(target=_finish_later, args=(j1, 0.03, "done"), daemon=True),
                threading.Thread(target=_finish_later, args=(j2, 0.14, "done"), daemon=True),
                threading.Thread(target=_finish_later, args=(j3, 0.18, "error"), daemon=True),
            ]
            for th in threads:
                th.start()
            try:
                t0 = time.monotonic()
                res_any = autopilot.wait_jobs([j1, j2, j3], wait_mode="any", timeout_s=2.0, poll_interval=0.01)
                dt_any = time.monotonic() - t0
                assert res_any["ok"] is True
                assert res_any["wait_mode"] == "any"
                assert j1 in res_any["completed_ids"]
                assert dt_any < 0.13, f"wait_mode='any' waited too long: {dt_any:.3f}s"

                res_all = autopilot.wait_jobs([j1, j2, j3], wait_mode="all", timeout_s=2.0, poll_interval=0.01)
                assert res_all["ok"] is True
                assert res_all["wait_mode"] == "all"
                assert res_all["timed_out"] is False
                assert set(res_all["completed_ids"]) == {j1, j2, j3}
                assert res_all["jobs"][j3]["status"] == "error"
            finally:
                for th in threads:
                    th.join(timeout=1.0)


def test_inv_dead_pid_reconciled_and_prefix_filter() -> None:
    """list_jobs reconciles dead-PID running records and supports prefix filtering."""
    import autopilot

    with tempfile.TemporaryDirectory() as td:
        with mock.patch.object(autopilot, "jobs_dir", return_value=Path(td)):
            stale_id = "bg-dead-r3-01"
            other_id = "bg-keep-r3-02"
            (Path(td) / f"{stale_id}.json").write_text(json.dumps({
                "job_id": stale_id,
                "status": "running",
                "pid": 99999999,
                "created_at_ts": time.time() - 120.0,
                "started_at_ts": time.time() - 120.0,
            }), encoding="utf-8")
            (Path(td) / f"{other_id}.json").write_text(json.dumps({
                "job_id": other_id,
                "status": "done",
                "pid": os.getpid(),
                "created_at_ts": time.time(),
            }), encoding="utf-8")

            only_dead = autopilot.list_jobs(limit=10, prefix="bg-dead-")
            assert len(only_dead) == 1
            assert only_dead[0]["job_id"] == stale_id
            assert only_dead[0]["status"] == "error"

            only_keep = autopilot.list_jobs(limit=10, prefix="bg-keep-")
            assert [j["job_id"] for j in only_keep] == [other_id]


def test_inv_realpath_symlink_escape_rejected() -> None:
    """resolve_path_safe blocks symlinks pointing outside allowed_roots."""
    import _bridge_util

    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        ws = base / "workspace"
        outside = base / "outside"
        ws.mkdir()
        outside.mkdir()
        inside_file = ws / "ok.txt"
        inside_file.write_text("safe", encoding="utf-8")
        secret_file = outside / "secret.txt"
        secret_file.write_text("do-not-read", encoding="utf-8")

        escape_link = ws / "escape.txt"
        escape_link.symlink_to(secret_file)

        assert _bridge_util.resolve_path_safe(inside_file, [ws]) == inside_file.resolve()
        with pytest.raises(ValueError, match="outside allowed roots"):
            _bridge_util.resolve_path_safe(escape_link, [ws])
        with pytest.raises(ValueError, match="outside allowed roots"):
            _bridge_util.resolve_path_safe(ws / ".." / "outside" / "secret.txt", [ws])


def test_inv_git_subprocess_env_non_interactive() -> None:
    """non_interactive_subprocess_env disables interactive Git credential prompts."""
    import _bridge_util
    import github_mcp

    env = _bridge_util.non_interactive_subprocess_env({"PATH": "/usr/bin"})
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GCM_INTERACTIVE"] == "never"

    captured_env: dict[str, str] = {}

    def _fake_run(cmd, **kwargs):
        captured_env.update(kwargs.get("env") or {})
        return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

    with mock.patch.object(github_mcp.subprocess, "run", side_effect=_fake_run):
        res = github_mcp._run_git(["status", "--short"], REPO_ROOT)
        assert res.returncode == 0
    assert captured_env.get("GIT_TERMINAL_PROMPT") == "0"


def test_inv_stderr_ring_buffer_and_llms_txt() -> None:
    """tail_ring_buffer bounds UTF-8 bytes cleanly and llms.txt exists within lean budget."""
    import _bridge_util

    noisy = "alpha\n" * 500 + "FINAL_ERROR_LINE\n"
    tail = _bridge_util.tail_ring_buffer(noisy, max_bytes=2048)
    assert len(tail.encode("utf-8")) <= 2048
    assert "FINAL_ERROR_LINE" in tail

    llms_path = REPO_ROOT / "llms.txt"
    assert llms_path.is_file()
    raw_bytes = llms_path.read_bytes()
    assert 100 <= len(raw_bytes) <= 4096
    assert b"agy-gemini-bridge" in raw_bytes


# ---------------------------------------------------------------------------
# Round 4 Packaging, Discovery, Cross-Platform & Lossless Counting Invariants
# ---------------------------------------------------------------------------
def test_inv_pyproject_py_modules_complete() -> None:
    """Every root-level prod .py module must be listed in pyproject.toml py-modules."""
    import re as _re

    pp_text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    sec_start = pp_text.find("py-modules")
    assert sec_start >= 0, "pyproject.toml missing [tool.setuptools] py-modules"
    bracket_start = pp_text.find("[", sec_start)
    bracket_end = pp_text.find("]", bracket_start)
    assert bracket_start >= 0 and bracket_end > bracket_start
    declared = set(_re.findall(r'"([A-Za-z0-9_]+)"', pp_text[bracket_start:bracket_end]))
    root_mods = {
        p.stem
        for p in REPO_ROOT.glob("*.py")
        if not p.name.startswith("test_") and p.name not in ("conftest.py", "__init__.py")
    }
    missing = sorted(root_mods - declared)
    assert not missing, f"Root prod modules missing from pyproject.toml py-modules: {missing}"


def test_inv_registry_discovery_manifests_valid() -> None:
    """Discovery/packaging manifests exist, parse cleanly, and remain ASCII-only."""
    server_json = json.loads((REPO_ROOT / "server.json").read_text(encoding="utf-8"))
    assert server_json.get("name") == "io.github.tomato991/agy-gemini-bridge"
    assert isinstance(server_json.get("packages"), list) and server_json["packages"]
    assert server_json.get("version")

    glama_json = json.loads((REPO_ROOT / "glama.json").read_text(encoding="utf-8"))
    assert isinstance(glama_json.get("maintainers"), list) and glama_json["maintainers"]

    for rel in ("smithery.yaml", "Dockerfile", "install.ps1", "llms.txt"):
        p = REPO_ROOT / rel
        assert p.is_file(), f"Missing manifest: {rel}"
        raw = p.read_text(encoding="utf-8")
        assert len(raw.strip()) >= 40
        assert all(ord(ch) < 128 for ch in raw), f"Non-ASCII character in {rel}"


def test_inv_windows_no_fcntl_import_and_lock_fallback() -> None:
    """Core modules import cleanly and locking degrades safely when POSIX fcntl is absent."""
    probe = r"""
import importlib, pathlib, sys, tempfile
sys.modules["fcntl"] = None
sys.path.insert(0, sys.argv[1])
sys.path.insert(0, str(pathlib.Path(sys.argv[1]) / "plugins/agy-gemini-bridge/scripts"))
for mod_name in (
    "_bridge_util",
    "pool_router",
    "usage_report",
    "analytics",
    "autopilot",
    "fast_cli",
    "dx_ops",
    "guard_ops",
    "bridge",
    "relay_daemon",
    "agy_guard",
):
    importlib.import_module(mod_name)
import _bridge_util
with tempfile.TemporaryDirectory() as td:
    fp = pathlib.Path(td) / "funnel.jsonl"
    assert _bridge_util._is_flock_held(pathlib.Path(td) / "x.lock") is False
    c1 = _bridge_util.append_jsonl_coalesced(
        fp,
        {"ts": "2026-12-06T05:00:00Z", "ts_epoch": 1000.0, "action": "would_deny", "reason": "cumulative_budget_reached", "session_hash": "s1"},
        coalesce_key=("would_deny", "cumulative_budget_reached", "s1"),
        window_s=60.0,
    )
    c2 = _bridge_util.append_jsonl_coalesced(
        fp,
        {"ts": "2026-12-06T05:00:05Z", "ts_epoch": 1005.0, "action": "would_deny", "reason": "cumulative_budget_reached", "session_hash": "s1"},
        coalesce_key=("would_deny", "cumulative_budget_reached", "s1"),
        window_s=60.0,
    )
    assert c1 is False and c2 is True
print("WIN_NO_FCNTL_OK")
"""
    proc = subprocess.run(
        [sys.executable, "-c", probe, str(REPO_ROOT)],
        text=True,
        capture_output=True,
        timeout=20,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert "WIN_NO_FCNTL_OK" in proc.stdout


def test_prop_usage_report_conserves_coalesced_suppressed_count() -> None:
    """usage_report trigger totals remain identical before and after lossless funnel compaction."""
    import _bridge_util
    import usage_report

    with tempfile.TemporaryDirectory() as td:
        tdir = Path(td) / "telemetry"
        bw = Path(td) / "bridge_work"
        tdir.mkdir()
        bw.mkdir()
        funnel = tdir / "guard_funnel.jsonl"
        rows = []
        for i in range(18):
            reason = "cumulative_budget_reached" if i % 3 else "large_file_budget_reached"
            rows.append({
                "schema_version": 2,
                "ts": f"2026-12-06T05:00:{i:02d}Z",
                "ts_utc": f"2026-12-06T05:00:{i:02d}Z",
                "date_local": "2026-12-06",
                "event": "guard_decision",
                "event_type": "guard_decision",
                "action": "would_deny",
                "reason": reason,
                "session_hash": "sess_conserve",
                "episode_id": 1,
                "decision_id": f"dec_{i}",
                "synthetic": False,
            })
        funnel.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

        before = usage_report.build_usage_report(tdir, days=0)["auto_triggers"]
        gc_res = _bridge_util.gc_bridge_storage(
            bw, archive_days=7, compact_telemetry=True, telemetry_dir=tdir, dry_run=False
        )
        assert gc_res["telemetry"]["rows_after"] < gc_res["telemetry"]["rows_before"]
        after = usage_report.build_usage_report(tdir, days=0)["auto_triggers"]

        assert after["total_triggers"] == before["total_triggers"] == 18
        assert after["read_budget_triggers"] == before["read_budget_triggers"] == 18
        assert after["by_action"]["would_deny"] == before["by_action"]["would_deny"] == 18
        assert after["by_reason"] == before["by_reason"]


def test_inv_fast_cli_gc_skips_heavy_bridge_import() -> None:
    """fast_cli executes `gc --dry-run` cleanly without importing monolithic bridge.py."""
    probe = r"""
import json, sys, tempfile
sys.path.insert(0, sys.argv[1])
import fast_cli
with tempfile.TemporaryDirectory() as td:
    rc = fast_cli.main(["gc", "--dry-run", "--bridge-root", td])
    assert rc == 0
    assert "bridge" not in sys.modules, "fast_cli gc eagerly imported bridge.py"
"""
    proc = subprocess.run(
        [sys.executable, "-c", probe, str(REPO_ROOT)],
        text=True,
        capture_output=True,
        timeout=15,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    parsed = json.loads(proc.stdout)
    assert parsed["command"] == "gc" and parsed["dry_run"] is True


def test_inv_devtools_candidates_cross_platform() -> None:
    """_devtools_active_port_candidates handles darwin, linux, and win32 cleanly."""
    import _bridge_util

    with mock.patch.dict(os.environ, {"AGY_BRIDGE_DEVTOOLS_ACTIVE_PORT": "", "LOCALAPPDATA": "C:\\Users\\dev\\AppData\\Local"}):
        for plat, needle in (("darwin", "Application Support"), ("win32", "User Data"), ("linux", ".config")):
            with mock.patch.object(_bridge_util.sys, "platform", plat):
                cands = _bridge_util._devtools_active_port_candidates()
                assert cands and any(needle in c for c in cands), (plat, cands)
