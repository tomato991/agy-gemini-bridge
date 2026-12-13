"""Wave 15A: offline worker, cache isolation, demand, telemetry and attribution."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import pytest

import _bridge_util
import dx_ops
import fast_cli
import guard_ops
import pool_router
import swarm_sidecar
import usage_report


ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "plugins/agy-gemini-bridge/scripts/agy_guard.py"
REL = "src/unit.py"
SOURCE = b"def first():\n    return 'raw-only'\ndef last():\n    return 42\n"
SHA = hashlib.sha256(SOURCE).hexdigest()
LANE, SCOPE = "swarm-review", "project:research"


@pytest.fixture
def lane(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith(("AGY_", "ANTIGRAVITY_")):
            monkeypatch.delenv(key)
    # Guard intentionally ignores /tmp/pytest-* scratch reads. As in the
    # native read-contract suite, keep the disposable workspace outside it.
    tmp = tempfile.TemporaryDirectory(prefix=".w15a-", dir=ROOT)
    workspace, bridge = Path(tmp.name), tmp_path / "bus"
    cfg_path = tmp_path / ".config/agy-gemini-bridge/guard.json"
    cfg_path.parent.mkdir(parents=True)
    telemetry = tmp_path / "telemetry"
    for key, value in {"HOME": tmp_path, "USERPROFILE": tmp_path, "AGY_GEMINI_BRIDGE_ROOT": bridge,
                       "AGY_BRIDGE_TELEMETRY_DIR": telemetry, "ANTIGRAVITY_CONVERSATION_ID": "session-1"}.items():
        monkeypatch.setenv(key, str(value))
    (workspace / "src").mkdir(parents=True)
    (workspace / REL).write_bytes(SOURCE)
    bridge.mkdir()
    def configure(**extra):
        cfg_path.write_text(json.dumps({
            "mode": "hybrid", "worker_cli_canary_enabled": True,
            "worker_cli_canary_lane": LANE, "worker_cli_canary_permission_scope": SCOPE,
            "worker_cli_canary_workspace": str(workspace),
            "worker_cli_canary_allowed_paths": ["src/**"], **extra,
        }), encoding="utf-8")
        return _bridge_util.load_guard_config_normalized()

    def events():
        path = telemetry / "guard_funnel.jsonl"
        return [json.loads(row) for row in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    configure()
    try:
        with monkeypatch.context() as workdir:
            workdir.chdir(workspace)
            yield workspace, bridge, configure, events
    finally:
        tmp.cleanup()


def _call(path=REL, *, role="research", intent="explore", scope=SCOPE, lane=LANE, span="full"):
    return fast_cli.main(["worker-canary", path, "--lane", lane, "--role", role, "--intent", intent,
                          "--permission-scope", scope, "--range", span, "--task-id", "independent-1",
                          "--trace-id", "trace-1", "--attempt-id", "attempt-1"])


def _seed(workspace, bridge, *, rel=REL, scope=SCOPE, span="full"):
    key = pool_router.compute_digest_key({rel: SHA})
    meta = dict(file_sha256=SHA, permission_scope=scope, read_range=span, rel_path=rel,
                workspace_hash=pool_router.digest_workspace_hash(workspace))
    assert pool_router.write_file_digest(key, "scoped summary", meta=meta, root=bridge)


def _hook(workspace, tool, args, *, output=None):
    payload = {"conversationId": "session-1", "cwd": str(workspace),
               "toolCall": {"id": "invoke-1", "name": tool, "args": args}}
    if output is not None:
        payload["toolResponse"] = {"output": output}
    event = "PreToolUse" if output is None else "PostToolUse"
    run = subprocess.run([sys.executable, "-B", str(HOOK), "--platform", "agy", "--event", event],
                         input=json.dumps(payload), capture_output=True, check=True, text=True, timeout=10)
    assert not run.stderr
    return json.loads(run.stdout)


def test_explicit_hit_emits_only_after_output_and_links_native_evidence(lane, capsys, monkeypatch):
    ws, bridge, _, events = lane
    _seed(ws, bridge)
    with monkeypatch.context() as local:
        def broken_pipe(*args, **kwargs):
            raise BrokenPipeError
        local.setattr(fast_cli, "print", broken_pipe, raising=False)
        with pytest.raises(BrokenPipeError):
            _call()
    assert not events()
    assert _call() == 0
    assert json.loads(capsys.readouterr().out)["content"] == "scoped summary"
    served, consumed = events()
    assert [served["event"], consumed["event"]] == ["worker_cli_canary_served", "bridge_result_consumed"]
    for row in (served, consumed):
        assert row["via_worker_cli"] and row["read_range"] == "full"
        assert row["permission_scope"] == SCOPE and row["file_sha256"] == SHA
        assert row["artifact_content_sha256"] == hashlib.sha256(b"scoped summary").hexdigest()
        assert (row["task_id"], row["trace_id"], row["attempt_id"]) == ("independent-1", "trace-1", "attempt-1")
        assert str(ws) not in json.dumps(row) and "raw-only" not in json.dumps(row)
    assert consumed["consumed_by_agy"] is True and "raw_input_tokens_est" not in consumed
    args = {"Path": str(ws / REL)}
    for intent in ("edit", "unknown"):
        before = _hook(ws, "read_file", {**args, "intent": intent})
        assert before["decision"] == "allow" and "overwrite" not in before
    assert _hook(ws, "read_file", args, output=SOURCE.decode()) == {}
    native = next(row for row in events() if row["event"] == "read_observed")
    for key in ("agy_session_id", "file_hash", "file_sha256", "read_range"):
        assert native[key] == served[key]
    report = usage_report.build_usage_report(bridge, brain_dir=bridge / "brain")
    gate = report["wave15a_canary_gate"]
    assert gate["independent_exploration_tasks"] == gate["unplanned_same_version_wide_rereads"] == 1
    assert gate["status"] == "COLLECTING"


def test_miss_wakes_only_scoped_demand_no_raw_fallback(lane, capsys):
    ws, bridge, configure, events = lane
    _seed(ws, bridge)
    _seed(ws, bridge, rel="src/copy.py", span={"start_line": 1, "end_line": 2})
    for _ in range(2):
        assert _call(span="1:2") == 3
        assert json.loads(capsys.readouterr().out) == {"status": "queued", "task_id": "independent-1"}
    assert {e["event"] for e in events()} == {"worker_cli_canary_queued"}
    cfg = configure()
    assert swarm_sidecar._serve_canary_demand(bridge, cfg) == "ready"
    assert swarm_sidecar._serve_canary_demand(bridge, cfg) is None
    assert _call(span="1:2") == 0
    hit = json.loads(capsys.readouterr().out)
    assert hit["read_range"] == {"start_line": 1, "end_line": 2}
    assert "first:L1-L2" in hit["content"] and all(
        x not in hit["content"] for x in ("last", "raw-only", "scoped summary"))
    (ws / REL).write_bytes(SOURCE + b"\n")
    assert _call() == 3
    assert json.loads(capsys.readouterr().out)["status"] == "queued"
    assert swarm_sidecar._serve_canary_demand(bridge, configure(worker_cli_canary_allowed_paths=[])) == "rejected"


@pytest.mark.parametrize("opts", [
    {"scope": "another"}, {"role": "writer"}, {"intent": "edit"}, {"intent": "unknown"},
    {"lane": "other"}, {"path": "../repo/src/unit.py"}, {"path": "src2/unit.py"},
    {"span": "2:1"}, {"span": "0:3"}, {"span": "2:9999"},
])
def test_scope_violation_is_logged_before_any_consume_or_wake(lane, capsys, opts):
    ws, bridge, configure, events = lane
    _seed(ws, bridge)
    (ws / "src2").mkdir()
    (ws / "src2/unit.py").write_bytes(SOURCE)
    assert _call(**opts) == 2
    assert json.loads(capsys.readouterr().out) == {"status": "scope_violation"}
    assert [row["event"] for row in events()] == ["scope_violation"]
    assert swarm_sidecar._serve_canary_demand(bridge, configure()) is None


def test_workspace_config_not_caller_flags_controls_opt_in(lane, monkeypatch):
    ws, bridge, configure, events = lane
    _seed(ws, bridge)
    for enabled in (False, "false", 1):
        configure(worker_cli_canary_enabled=enabled)
        assert _call() != 0 and not events()
    configure(worker_cli_canary_allowed_paths=["src/other.py"])
    assert _call() != 0
    configure()
    with monkeypatch.context() as elsewhere:
        elsewhere.chdir(bridge)
        assert _call(path=str(ws / REL)) != 0
    assert [e["event"] for e in events()] == ["scope_violation", "scope_violation"]


def test_reject_symlink_and_path_swapped_before_open(lane, monkeypatch):
    ws, bridge, _, events = lane
    _seed(ws, bridge)
    outside = ws.parent / "other.py"
    outside.write_bytes(SOURCE)
    try:
        (ws / "src/link.py").symlink_to(outside)
    except OSError:
        if os.name != "nt":
            raise
    else:
        assert _call("src/link.py") == 2
    validate = fast_cli._canary_target

    def swapped(*args):
        result = validate(*args)
        os.replace(outside, ws / REL)
        return result

    monkeypatch.setattr(fast_cli, "_canary_target", swapped)
    assert _call() == 2
    assert {e["event"] for e in events()} == {"scope_violation"}


def test_only_explicit_readonly_swarm_lane_gets_a_nonblocking_hint(lane):
    ws, _, configure, _ = lane
    args = {"action": "add", "name": LANE, "brief": f"Read-only blind review of {REL}"}
    result = _hook(ws, "swarm", args)
    assert result["decision"] == "allow"
    brief = result["overwrite"]["brief"]
    assert brief.startswith(args["brief"]) and "[worker_cli]" in brief
    assert f"permission_scope={SCOPE}" in brief and "worker-canary" in brief
    assert "raw-only" not in brief and str(ws) not in brief
    for changed in ({"role": "writer"}, {"intent": "edit"}, {"name": "else"}, {"tasks": ["patch src/unit.py"]},
                    {"permission_scope": "another"}, {"brief": "Read-only blind review of other.py"},
                    {"brief": "Review src/unit.py"}, {"brief": "Read-only research and edit src/unit.py"}):
        assert "[worker_cli]" not in json.dumps(_hook(ws, "swarm", {**args, **changed}))
    configure(worker_cli_canary_enabled=False)
    assert "[worker_cli]" not in json.dumps(_hook(ws, "swarm", args))


# Scoped cache and demand-only prefetch.
CACHE_SHA = hashlib.sha256(b"source").hexdigest()
CACHE_KEY = pool_router.compute_digest_key({"src/a.py": CACHE_SHA})
CACHE_DOMAIN = dict(tenant_scope="org", workspace_hash="ws", permission_scope="role")


def _span(start, end):
    return {"start_line": start, "end_line": end}


def test_flags_default_off_and_must_be_real_booleans(tmp_path):
    cfg = tmp_path / "guard.json"
    for flag in ("sidecar_idle_prefetch", "worker_cli_canary_enabled"):
        assert flag in guard_ops._STATUS_KEYS
        assert dx_ops._WAVE11_GUARD_DEFAULTS[flag] is False
        for value in (None, "false", 1, False, True):
            cfg.write_text(json.dumps({flag: value}))
            assert _bridge_util.load_guard_config_normalized(cfg, env={})[flag] is (value is True)


def test_scoped_key_sha_and_index_are_not_legacy_aliases(tmp_path):
    domains = [CACHE_DOMAIN, *[{**CACHE_DOMAIN, field: "other"} for field in CACHE_DOMAIN]]
    paths = set()
    for n, domain in enumerate(domains):
        assert pool_router.read_file_digest_by_sha(CACHE_SHA, tmp_path, **domain) is None
        path = pool_router.write_file_digest(CACHE_KEY, str(n), root=tmp_path, file_sha256=CACHE_SHA, **domain)
        paths.add(path)
        index = pool_router.update_swarm_digest_index(
            "cid", "src/a.py", path.relative_to(tmp_path).as_posix(), root=tmp_path,
            file_hashes={"src/a.py": CACHE_SHA}, **domain)
        entry = json.loads(index.read_text())["files"]["src/a.py"]
        assert entry["file_sha256"] == CACHE_SHA and entry["read_range"] == "full"
        assert all(entry[k] == domain[k] for k in domain)
    assert len(paths) == 4
    assert pool_router.update_swarm_digest_index(
        "cid", "src/a.py", path.relative_to(tmp_path).as_posix(), root=tmp_path,
        file_hashes={"src/a.py": CACHE_SHA}, permission_scope="other-only") is None
    assert not list((tmp_path / "00_STATE/swarm_digests").glob("*.json"))
    assert pool_router.backfill_digest_sha_index(tmp_path) == 0
    assert pool_router.read_file_digest(CACHE_KEY, tmp_path) is None
    assert pool_router.read_file_digest_by_sha(CACHE_SHA, tmp_path) is None
    for n, domain in enumerate(domains):
        hit = pool_router.read_file_digest(CACHE_KEY, tmp_path, file_sha256=CACHE_SHA, **domain)
        assert hit["content"] == str(n)
        assert pool_router.read_file_digest_by_sha(CACHE_SHA, tmp_path, **domain)["content"] == str(n)
        other = CACHE_SHA[:32] + "0" * 32
        assert pool_router.read_file_digest_by_sha(other, tmp_path, **domain) is None
        assert pool_router.read_file_digest(CACHE_KEY, tmp_path, file_sha256=other, **domain) is None
        assert pool_router.read_file_digest(CACHE_KEY, tmp_path, **domain) is None
    assert pool_router.read_file_digest_by_sha(CACHE_SHA, tmp_path, permission_scope="role") is None
    # Neither a forged legacy pointer nor a mismatched payload is a valid hit.
    ptr = tmp_path / "04_SNAPSHOTS/digests/by_sha" / f"{CACHE_SHA[:16]}.json"
    ptr.parent.mkdir()
    ptr.write_text(json.dumps(dict(key=CACHE_KEY, file_sha256=CACHE_SHA, digest_rel_path=hit["rel_path"])))
    assert pool_router.read_file_digest_by_sha(CACHE_SHA, tmp_path) is None
    (tmp_path / hit["rel_path"]).write_text("not the artifact")
    assert pool_router.read_file_digest_by_sha(CACHE_SHA, tmp_path, **domain) is None


def test_range_containment_not_intersection_and_legacy_misses(tmp_path):
    pool_router.write_file_digest(CACHE_KEY, "legacy", root=tmp_path, file_sha256=CACHE_SHA)
    query = dict(root=tmp_path, permission_scope="reader")
    assert pool_router.read_file_digest_by_sha(CACHE_SHA, **query) is None
    assert pool_router.read_file_digest(CACHE_KEY, file_sha256=CACHE_SHA, **query) is None
    for bad in (None, "", {}, "1:50", _span(-1, 1), _span(3, 2), _span(True, 1)):
        assert pool_router.write_file_digest(CACHE_KEY, "bad", file_sha256=CACHE_SHA, read_range=bad, **query) is None
    assert pool_router.write_file_digest(CACHE_KEY, "bad", meta={"artifact_content_sha256": CACHE_SHA}, **query) is None
    assert pool_router.write_file_digest(CACHE_KEY, "bad", meta={"file_sha256": CACHE_SHA, "permission_scope": "different"}, **query) is None
    for n in (50, 20):
        pool_router.write_file_digest(CACHE_KEY, str(n), file_sha256=CACHE_SHA, read_range=_span(1, n), **query)
    assert pool_router.read_file_digest_by_sha(CACHE_SHA, tmp_path)["content"] == "legacy"
    for requested in ("full", _span(1, 51), _span(50, 51), _span(80, 90), _span(0, 1), "unknown"):
        assert pool_router.read_file_digest_by_sha(CACHE_SHA, read_range=requested, **query) is None
    for requested, expected in ((_span(1, 50), "50"), (_span(50, 50), "50"), (_span(3, 12), "20")):
        assert pool_router.read_file_digest_by_sha(CACHE_SHA, read_range=requested, **query)["content"] == expected
        assert pool_router.read_file_digest(CACHE_KEY, file_sha256=CACHE_SHA, read_range=requested, **query)["content"] == expected
    pool_router.write_file_digest(CACHE_KEY, "all", file_sha256=CACHE_SHA, read_range="full", **query)
    assert pool_router.read_file_digest_by_sha(CACHE_SHA, read_range=_span(4, 51), **query)["content"] == "all"


def test_no_idle_or_persisted_digests_and_wake_is_worktree_local(tmp_path, monkeypatch):
    root, wanted, other = tmp_path / "bus", str(tmp_path / "a"), str(tmp_path / "b")
    swarm_sidecar._save_state(root, {"queue": [{"kind": "digest", "priority": 2, "dedupe_key": "old"}]})
    monkeypatch.setattr(swarm_sidecar, "evaluate_governor", lambda *a, **kw: {})
    monkeypatch.setattr(swarm_sidecar, "_discover_active_worktrees", lambda *a, **kw: [wanted, other])
    audits, logs, work = [], [], []
    monkeypatch.setattr(swarm_sidecar, "_produce_worktree_audits", lambda *a, **kw: audits.append(True) or [])
    monkeypatch.setattr(swarm_sidecar, "_scan_transcripts", lambda *a, **kw: logs.append(True) or ([], {}))
    monkeypatch.setattr(swarm_sidecar, "_produce_dirty_file_digests", lambda *a, **kw: work.append(kw["worktrees"]) or [])
    monkeypatch.setattr(swarm_sidecar, "_produce_hot_digests", lambda *a, **kw: pytest.fail("blind P2"))
    monkeypatch.setattr(swarm_sidecar, "_dispatch_sidecar_job", lambda *a, **kw: pytest.fail("speculative dispatch"))
    assert not swarm_sidecar.run_once(root, {})["dispatched_items"]
    assert not swarm_sidecar._load_state(root)["queue"]
    swarm_sidecar.wake_sidecar(root)
    assert swarm_sidecar.run_once(root, {})["woke_from_signal"]
    assert not work
    swarm_sidecar.wake_sidecar(root, worktree=wanted)
    swarm_sidecar.run_once(root, {})
    assert work == [[wanted]] and len(audits) == len(logs) == 3


def test_targeted_wake_exact_snapshot_range_and_revalidation(tmp_path, monkeypatch):
    source = tmp_path / "a.py"
    source.write_bytes(b"def outside(): pass\ndef wanted(): pass\ndef after(): pass\n")
    sha = hashlib.sha256(source.read_bytes()).hexdigest()
    lane = "swarm-review"
    cfg = dict(worker_cli_canary_enabled=True, worker_cli_canary_lane=lane, worker_cli_canary_workspace=str(tmp_path),
               worker_cli_canary_allowed_paths=["a.py"], worker_cli_canary_permission_scope="role")
    root = tmp_path / "bus"
    req = dict(bridge_root=root, worktree=str(tmp_path), permission_scope="role", rel_path=source.name,
               lane=lane, role="research", task_id="t", trace_id="tr", attempt_id="a", file_sha256=sha)
    tags = dict(root=root, permission_scope="role", workspace_hash=pool_router.digest_workspace_hash(tmp_path))
    completed = []
    monkeypatch.setattr(fast_cli, "canary_event", lambda *a, **kw: completed.append((a, kw)))
    key = pool_router.compute_digest_key({source.name: sha})
    pool_router.write_file_digest(key, "too wide", meta={"rel_path": source.name}, file_sha256=sha, **tags)
    path = swarm_sidecar.wake_canary_digest(**req, read_range=_span(2, 2))
    assert swarm_sidecar.wake_canary_digest(**req, read_range=_span(2, 2)) == path
    assert swarm_sidecar._serve_canary_demand(root, cfg) == "ready"
    assert swarm_sidecar._serve_canary_demand(root, cfg) is None
    assert not (swarm_sidecar._state_dir(root) / "wake.json").exists()
    hit = pool_router.read_file_digest(key, file_sha256=sha, read_range=_span(2, 2), **tags)
    assert "wanted:L2-L2" in hit["content"]
    assert "outside" not in hit["content"] and "after" not in hit["content"]
    assert [call[0][1] for call in completed] == ["worker_cli_canary_started", "worker_cli_canary_completed"]
    assert completed[1][1]["artifact_content_sha256"] == hashlib.sha256(hit["content"].encode()).hexdigest()
    swarm_sidecar.wake_canary_digest(**req, read_range="full")
    assert swarm_sidecar._serve_canary_demand(root, {**cfg, "worker_cli_canary_allowed_paths": []}) == "rejected"
    swarm_sidecar.wake_canary_digest(**req, read_range="full")
    source.write_text("changed")
    assert swarm_sidecar._serve_canary_demand(root, cfg) == "stale"
    assert [kw["reason"] for (_, name), kw in completed if name == "worker_cli_canary_failed"] == ["rejected", "stale"]
    assert sum(name == "worker_cli_canary_completed" for (_, name), _ in completed) == 1


# Report replay and attribution.
def _served(i, **override):
    return {
        "event": "worker_cli_canary_served", "via_worker_cli": True,
        "task_id": f"task{i}", "trace_id": f"trace{i}", "attempt_id": "a",
        "agy_session_id": f"s{i}", "permission_scope": "ro", "file_hash": str(i),
        "file_sha256": "source", "artifact_content_sha256": "digest",
        "ts_utc": "2026-01-01T00:01:00Z", "read_range": "full",
        "raw_input_tokens_est": 5000, "condensed_result_tokens_est": 100, **override,
    }


def _native(i, **override):
    # Native posttool does not normally know the CLI task ID or permission scope.
    return {
        "event": "read_observed", "raw_bytes": 20000, "read_range": "full",
        "agy_session_id": f"s{i}", "file_hash": str(i), "artifact_content_sha256": "source",
        "ts_utc": "2026-01-01T00:01:15Z", "event_id": f"read{i}", **override,
    }


@pytest.mark.parametrize("n, bad, status", [
    (99, 0, "COLLECTING"), (100, 12, "PASS"), (100, 13, "ROLLBACK_REQUIRED"),
])
def test_wave15a_wilson_uses_independent_tasks_not_replays(n, bad, status):
    served = [_served(i) for i in range(n)]
    retry = [_served(i, attempt_id="retry") for i in range(n)]
    rereads = [_native(i) for i in range(bad)]
    events = rereads + served + retry + rereads + [_served(999, synthetic=True)]
    gate = usage_report.wave15a_canary_gate(events)
    assert gate == usage_report.wave15a_canary_gate(reversed(events))
    assert gate["independent_exploration_tasks"] == n and gate["status"] == status
    assert gate["unplanned_same_version_wide_rereads"] == bad
    assert gate["avg_read_input_per_task_before"] == 5000
    assert gate["avg_read_input_per_task_after"] == 100
    assert gate["read_input_source"] == "initial_delivery_estimate_only"
    assert gate["edit_acceptance_delta_pp"] is None
    if bad == 12:
        assert gate["wilson_95_upper_pct"] == pytest.approx(19.812099)
        extra = _native(0, event_id="read-again")
        # Still 12 affected tasks, but a 13th actual reread exceeds the absolute cap.
        assert usage_report.wave15a_canary_gate(events + [extra])["status"] == "ROLLBACK_REQUIRED"
    elif bad == 13:
        assert gate["wilson_95_upper_pct"] > 20


@pytest.mark.parametrize("incident", ["scope_violation", "false_truncation"])
def test_wave15a_real_incidents_override_collecting(incident):
    row = {"event": incident, "via_worker_cli": True, "event_id": "1"}
    gate = usage_report.wave15a_canary_gate([row, row])
    assert gate["status"] == "ROLLBACK_REQUIRED"
    assert gate[f"{incident}s"] == 1
    assert gate["wilson_95_upper_pct"] is None
    assert usage_report.wave15a_canary_gate([{**row, "synthetic": True}])["status"] == "COLLECTING"


def test_wave15a_version_guard_and_paired_observations():
    events = [_served(1), _native(1, artifact_content_sha256="digest"),
              _native(1, file_sha256="other"), _native(1, file_hash="different"),
              _native(1, permission_scope="other"), _native(1, planned=True),
              _native(1, trace_id="wrong"), _native(1, intent="edit"),
              _native(1, agy_session_id="other"), _native(1, raw_bytes=0),
              _native(1, ts_utc="2026-01-01T00:00:59Z"),
              _native(1, read_range={"start_line": 1, "end_line": 30}),
              _served(2, event="worker_cli_canary_queued"),
              _served(3, consumed_by_agy=False), _served(4, agy_session_id=""),
              _served(1, event="worker_cli_canary_evaluation", edit_accepted_before=True,
                      edit_accepted_after=False, read_input_tokens_before=1050, read_input_tokens_after=2000)]
    for i, ev in enumerate(events):
        ev["event_id"] = str(i)
    gate = usage_report.wave15a_canary_gate(events)
    assert gate["independent_exploration_tasks"] == 1 and gate["unlinked_deliveries"] == 1
    assert gate["unplanned_same_version_wide_rereads"] == 0
    assert gate["edit_acceptance_delta_pp"] == -100
    assert (gate["avg_read_input_per_task_before"], gate["avg_read_input_per_task_after"]) == (1050, 2000)


def _write_rows(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def test_wave15a_guard_projection_and_mid_zero_real_transcript(tmp_path, monkeypatch):
    tel, brain = tmp_path / "telemetry", tmp_path / "brain"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AGY_GEMINI_BRIDGE_ROOT", str(tmp_path))
    monkeypatch.setenv("AGY_BRIDGE_TELEMETRY_DIR", str(tel))
    monkeypatch.setenv("AGY_BRIDGE_NO_LAUNCH", "1")
    expected = {"human_idle": 1000, "queue_wait": 2000, "generation_incomplete": 3000,
                "completed_unconsumed": 4000, "expired_redo": 5000}
    for i, tokens in enumerate(expected.values()):
        base = {"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high", "cache_read_tokens": 0,
                "input_tokens": tokens, "output_tokens": 30, "tool_calls": []}
        _write_rows(brain / f"s{i}" / ".system_generated" / "logs" / "transcript.jsonl",
                    [{**base, "created_at": ts} for ts in ("2026-01-01T00:00:00Z", "2026-01-01T00:05:00Z")])

    # Six might-be related signals; s1 and s2 deliberately share task IDs.
    _write_rows(tel / "guard_funnel.jsonl", [
        _native(8), _served(8), _served(8, event="bridge_result_consumed"),
        _served(1, event="worker_cli_canary_queued", task_id="shared"),
        _served(3, event="worker_cli_canary_completed", ts_utc="2026-01-01T00:04:59Z"),
        _served(3, event="worker_cli_canary_queued"),
        _served(3, event="bridge_result_consumed", ts_utc="2026-01-01T00:05:01Z"),
        _served(4, event="digest_expired"), _served(4, event="worker_cli_canary_queued"),
        _served(5, event="scope_violation", synthetic=True),
    ])
    _write_rows(tel / "offload_events.jsonl", [
        {"event_type": "relay", "status": "timeout", "task_id": "shared",
         "ts_utc": "2026-01-01T00:03:00Z", "session_hash": hashlib.sha256(b"s2").hexdigest()[:16]}
    ])
    for args in (dict(since_iso="2026-01-01T00:00:00Z"), dict(days=0), dict(days=0)):
        report = usage_report.build_usage_report(tmp_path, brain_dir=brain, **args)
        gate = report["wave15a_canary_gate"]
        assert gate["independent_exploration_tasks"] == gate["unplanned_same_version_wide_rereads"] == 1
        assert gate["status"] == "COLLECTING"
        dg = report["wave8_metrics"]["diagnostics"]
        assert dg["nonbridge_ttl_mid_zero_steps"] == 5
        assert dg["nonbridge_ttl_mid_zero_tokens"] == 15000
        buckets = report["mid_zero_buckets"]
        assert dg["mid_zero_buckets"] == buckets
        assert {k: v["tokens"] for k, v in buckets.items()} == expected
        assert all(v["steps"] == 1 for v in buckets.values())
        assert sum(v["share_of_mid_zero_pct"] for v in buckets.values()) == pytest.approx(100)
        assert buckets["generation_incomplete"]["unresolved_steps"] == 0
        assert "wave15a_refs" not in report["auto_triggers"]
        assert "human_idle=1/1000/" in usage_report.render_usage_terminal(report)


def test_wave15a_missing_evidence_not_fabricated_as_human_idle():
    events = [{"event": "bridge_started", "ts_epoch": 10, "agy_session_id": "s", "task_id": "abandoned"}]
    windows = [("s", 2120, 2420, 20), ("s", 2420, 2719, 31), ("other", None, 111, 27)]
    buckets = usage_report._mid_zero_buckets(windows, events)
    assert buckets["human_idle"]["tokens"] == 20
    assert buckets["generation_incomplete"]["unresolved_tokens"] == 58
    assert buckets["generation_incomplete"]["unresolved_steps"] == 2
    snap = {"mid_zero_steps": 7, "mid_zero_input_tokens": 900}
    unmatched = usage_report._mid_zero_buckets(windows, events, snapshot=snap)
    assert sum(v["steps"] for v in unmatched.values()) == 7
    assert unmatched["generation_incomplete"]["unresolved_tokens"] == 900


def test_mid_zero_distinguishes_pending_retry_from_true_redo_and_late_consumption():
    events = [_served(1, event="worker_cli_canary_queued", ts_epoch=5),
              _served(1, event="worker_cli_canary_queued", ts_epoch=6),
              _served(1, ts_epoch=15),
              _served(1, event="worker_cli_canary_queued", ts_epoch=25),
              _served(1, event="worker_cli_canary_queued", ts_epoch=35, file_sha256="other"),
              {"event_type": "collect", "ts_epoch": 2, "task_id": "a", "agy_session_id": "s2",
               "consumed_by_agy": True, "consumed_ts_utc": "1970-01-01T00:00:15Z"}]
    windows = [("s1", 0, 10, 101), ("s1", 20, 30, 102), ("s1", 30, 40, 103), ("s2", 0, 10, 104)]
    result = usage_report._mid_zero_buckets(windows, reversed(events))
    assert result["expired_redo"]["tokens"] == 102
    assert result["queue_wait"]["tokens"] == 204
    assert result["completed_unconsumed"]["tokens"] == 104


@pytest.mark.parametrize("wait", [12, 0], ids=["A-normal-slot", "B-no-queue"])
def test_mid_zero_consumed_bridge_before_idle_tail(wait):
    same = {"agy_session_id": "s", "task_id": "job"}
    events = [
        dict(same, event="bridge_started", ts_epoch=1001.0),
        dict(same, event="bridge_run", ts_epoch=1015.0, status="ok",
             queue_wait_ms=wait, consumed_by_agy=True),
    ]
    buckets = usage_report._mid_zero_buckets([("s", 1000.0, 1615.0, 4231)], reversed(events))
    assert buckets["human_idle"]["tokens"] == 4231
    assert sum(v["steps"] for v in buckets.values()) == 1
    assert sum(v["tokens"] for v in buckets.values()) == 4231


def test_mid_zero_exact_consumption_queue_and_point_boundaries():
    job = {"agy_session_id": "s", "task_id": "job"}
    events = [dict(job, event="bridge_started", ts_epoch=1001),
              dict(job, event="bridge_run", ts_epoch=1015, status="ok",
                   latency_s=14, queue_wait_ms=5000, consumed_by_agy=True)]

    def classify(prev, end, rows):
        buckets = usage_report._mid_zero_buckets([("s", prev, end, 17)], rows)
        return next(k for k, v in buckets.items() if v["steps"])

    # Actual queue [996,1001), not [1010,1015); exact start and stop.
    assert classify(990, 996, events) == "queue_wait"
    assert classify(1001, 1015, events) == "generation_incomplete"
    assert classify(990, 1015, [events[0], dict(events[1], queue_wait_ms=4999)]) == "generation_incomplete"
    assert classify(990, 1315, events) == "human_idle"
    assert classify(990, 1314.999, events) == "generation_incomplete"
    expiry = dict(job, event="digest_expired", ts_epoch=1615, file_sha256="v")
    assert classify(1000, 1615, events + [expiry]) == "expired_redo"
    assert classify(1000, 1615, events + [dict(expiry, ts_epoch=1000)]) == "human_idle"
    failed = dict(job, event="bridge_run", ts_epoch=1020, status="timeout")
    assert classify(1000, 1615, events + [failed]) == "generation_incomplete"
    completed = dict(job, event="bridge_completed", ts_epoch=1614)
    taken = dict(job, event="bridge_result_consumed", ts_epoch=1615)
    assert classify(1000, 1614, [completed, taken]) == "completed_unconsumed"
    assert classify(1000, 1615, [completed, taken]) != "completed_unconsumed"
    # An untagged start is safe to close only with one possible attempt.
    unique = [events[0], dict(events[1], attempt_id="first")]
    assert classify(1000, 1615, unique) == "human_idle"
    assert classify(1000, 1615, [dict(events[0], attempt_id="first"), events[1]]) == "human_idle"
    waiting = dict(job, event="bridge_queued", ts_epoch=1001, attempt_id="other")
    assert classify(1000, 1615, [waiting, *unique]) == "queue_wait"
    ambiguous = [events[0], unique[1], dict(events[1], ts_epoch=1016, attempt_id="other")]
    assert classify(1000, 1615, ambiguous) == "generation_incomplete"
