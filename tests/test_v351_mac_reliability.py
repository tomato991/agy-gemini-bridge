#!/usr/bin/env python3
"""Regression tests for v3.5.1 MacBook reliability P0 fixes:
P0-1: Warm-pool P0 foreground seat reservation & admission control
P0-2: Split dom_ready_ms vs guard_overhead_ms + turn-watermark recycle & hang quarantine
P0-3: Mac Sidecar non-sticky oMLX :9999 probe, 1.0s timeout, and auth error clarity
"""
from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import agent_guard  # noqa: E402
import pool_router  # noqa: E402
import relay_daemon  # noqa: E402
import swarm_sidecar  # noqa: E402
import web_relay  # noqa: E402


# ---------------------------------------------------------------------------
# P0-1: Warm-pool seat reservation & P0 foreground priority
# ---------------------------------------------------------------------------

def test_sidecar_governor_reserves_p0_seat_on_2_tab_ego_warm_pool(tmp_path: Path) -> None:
    b_root = tmp_path / "bridge_work"
    b_root.mkdir(parents=True)
    cfg = {
        "mode": "advisory",
        "autopilot": True,
        "sidecar_enabled": True,
        "browser_policy": "existing-first",
        "local_llm_auto": False,
        "relay_pool_size": 2,
    }
    # Guard slot summary thinks 4 parallel tabs exist, while warm pool only has 2.
    slots_idle = {"max_slots": 4, "busy_slots": 0, "free_slots": 4, "legacy_lock_held": False}
    pool = {"healthy_accounts": 1, "accounts": [{"url": "https://gemini.google.com/app", "status": "healthy"}]}
    ego_ok = {"reachable": True, "state": "ego_browser_ready", "channel": "ego-browser"}
    chrome_off = {"reachable": False, "state": "unreachable"}

    gov_idle = swarm_sidecar.evaluate_governor(
        b_root, cfg, now=1700000000.0, state={},
        chrome_probe=chrome_off, ego_probe=ego_ok, slot_summary=slots_idle,
        account_pool=pool, local_health=(False, {"healthy": False, "reason": "disabled"}),
        active_jobs_list=[], web_breaker={"open": False}, proxy_audit={"split_brain": False},
    )
    assert gov_idle["web_allowed"] is True
    assert gov_idle["warm_pool_seats"] == 2
    assert gov_idle["max_slots"] == 2
    assert gov_idle["sidecar_cap"] == 1
    assert gov_idle["free_slots"] == 2

    # Once 1 sidecar job is active on a 2-tab pool, tab #2 MUST remain reserved for P0 foreground.
    one_sc_job = [{"status": "running", "source": "swarm_sidecar_audit", "mode": "ego-browser"}]
    gov_one_busy = swarm_sidecar.evaluate_governor(
        b_root, cfg, now=1700000000.0, state={},
        chrome_probe=chrome_off, ego_probe=ego_ok, slot_summary=slots_idle,
        account_pool=pool, local_health=(False, {"healthy": False, "reason": "disabled"}),
        active_jobs_list=one_sc_job, web_breaker={"open": False}, proxy_audit={"split_brain": False},
    )
    assert gov_one_busy["web_allowed"] is False
    assert gov_one_busy["free_slots"] == 1
    assert gov_one_busy["sidecar_cap"] == 1
    assert "insufficient_free_slots:1<2" in gov_one_busy["web_reason"]


def test_warm_daemon_reserves_last_tab_for_foreground_and_prevents_inversion(tmp_path: Path) -> None:
    d = relay_daemon.WarmPoolDaemon(sock_path=tmp_path / "relay.sock", pool_size=2, prewarm_on_start=False)
    # Occupy p1
    s1 = d._acquire_tab(preferred_tab="p1", model="4 Hydrogen", thinking="High", gemini_url=web_relay.DEFAULT_GEMINI_URL, task_id="bg_1", wait_timeout=1.0)
    assert s1.tab_id == "p1"

    # Background caller MUST NOT grab the last remaining tab (p2) when pool_size=2
    with pytest.raises(relay_daemon.RelayDaemonError) as exc_info:
        d._acquire_tab(
            preferred_tab=None, model="4 Hydrogen", thinking="High",
            gemini_url=web_relay.DEFAULT_GEMINI_URL, task_id="bg_2",
            wait_timeout=1.0, is_background=True,
        )
    assert exc_info.value.error_code == "POOL_RESERVED_FOR_P0"

    # Foreground P0 caller IMMEDIATELY acquires p2
    s2 = d._acquire_tab(
        preferred_tab=None, model="4 Neon", thinking="XHigh",
        gemini_url=web_relay.DEFAULT_GEMINI_URL, task_id="fg_p0",
        wait_timeout=1.0, is_background=False,
    )
    assert s2.tab_id == "p2"

    # Priority check: when both tabs busy, a waiting foreground P0 beats a waiting background caller
    order = []

    def bg_waiter() -> None:
        try:
            slot = d._acquire_tab(
                preferred_tab=None, model="4 Hydrogen", thinking="High",
                gemini_url=web_relay.DEFAULT_GEMINI_URL, task_id="bg_wait",
                wait_timeout=2.5, is_background=True,
            )
            order.append(("bg", slot.tab_id))
            d._release_tab(slot)
        except relay_daemon.RelayDaemonError as e:
            order.append(("bg_err", e.error_code))

    def fg_waiter() -> None:
        slot = d._acquire_tab(
            preferred_tab=None, model="4 Neon", thinking="XHigh",
            gemini_url=web_relay.DEFAULT_GEMINI_URL, task_id="fg_wait",
            wait_timeout=2.5, is_background=False,
        )
        order.append(("fg", slot.tab_id))
        d._release_tab(slot)

    t_bg = threading.Thread(target=bg_waiter)
    t_fg = threading.Thread(target=fg_waiter)
    t_bg.start()
    time.sleep(0.05)
    t_fg.start()
    time.sleep(0.05)
    # Release only s1 first: fg_wait MUST get it, not bg_wait!
    d._release_tab(s1)
    t_fg.join(timeout=3.0)
    d._release_tab(s2)
    t_bg.join(timeout=3.0)
    assert order[0][0] == "fg"


def test_is_background_relay_request_classifier() -> None:
    assert relay_daemon._is_background_relay_request({"priority": "background"}) is True
    assert relay_daemon._is_background_relay_request({"priority": 1}) is True
    assert relay_daemon._is_background_relay_request({"caller_kind": "swarm_sidecar_audit"}) is True
    assert relay_daemon._is_background_relay_request({"source": "swarm_sidecar_digest"}) is True
    assert relay_daemon._is_background_relay_request({"priority": 0, "caller_kind": "coordinator"}) is False
    assert relay_daemon._is_background_relay_request({}) is False


# ---------------------------------------------------------------------------
# P0-2: Split dom_ready_ms vs guard_overhead_ms + turn-watermark recycle
# ---------------------------------------------------------------------------

def test_surface_guard_splits_dom_ready_from_guard_overhead_and_flags_stall(tmp_path: Path) -> None:
    # Verify generated worker script is syntactically valid and contains turn-watermark & hang quarantine
    worker_src = relay_daemon._build_warm_pool_worker_script(
        worker_sock_path=str(tmp_path / "w.sock"),
        task_space_name="test-space",
        pool_size=2,
        default_gemini_url=web_relay.DEFAULT_GEMINI_URL,
    )
    for marker in (
        "TAB_RECYCLE_TURNS = 25",
        "TAB_RECYCLE_COOLDOWN_MS = 30000",
        "turn_watermark_recycle",
        "hang_quarantine_recycle",
        "stalled_recycle",
        "isRendererHangError",
        "dom_ready_ms",
        "renderer_stalled",
    ):
        assert marker in worker_src

    # Execute ensureChatSurfaceGuard in Node with a simulated 80ms ensureAgyDom delay
    harness = r"""
    const AGY_DOM_JS_SRC = "() => ({ __v: 4, probeSurfaceGuard: () => ({ active_surface: 'chat', auth_error: '', human_checkpoint: false, has_chat_toggle: true, has_limit_banner: false, composer_disabled: false }) })";
    async function ensureAgyDom(page) {
      await new Promise((r) => setTimeout(r, 80));
      page._domInstalled = true;
      return true;
    }
    """ + web_relay._EGO_GEMINI_CORE_JS[
        web_relay._EGO_GEMINI_CORE_JS.index("async function ensureChatSurfaceGuard(page)"):
        web_relay._EGO_GEMINI_CORE_JS.index("async function insertAndSend(page, text)")
    ] + r"""
    const fakePage = {
      _domInstalled: false,
      async evaluate(fn) {
        const src = String(fn);
        if (src.includes("__v === 4")) return this._domInstalled;
        if (src.includes("probeSurfaceGuard")) return { active_surface: "chat", auth_error: "", human_checkpoint: false, has_chat_toggle: true, has_limit_banner: false, composer_disabled: false };
        return null;
      },
      async waitForTimeout(ms) { await new Promise((r) => setTimeout(r, ms)); }
    };
    ensureChatSurfaceGuard(fakePage).then((res) => console.log(JSON.stringify(res)));
    """
    proc = subprocess.run(["node", "-e", harness], capture_output=True, text=True, timeout=15, check=True)
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["ok"] is True
    assert out["dom_reinjected"] is True
    assert out["dom_ready_ms"] >= 70
    assert out["guard_overhead_ms"] < 50
    assert out["renderer_stalled"] is False

    # Verify agent_guard persists dom_ready_ms & renderer_stalled while keeping guard_overhead_ms clean
    b_root = tmp_path / "bw"
    ev = agent_guard.record_surface_guard_event(
        b_root,
        requested_surface="chat",
        initial_surface="chat",
        active_surface="chat",
        verdict={"ok": True, "action": "proceed", "error_code": ""},
        guard_overhead_ms=4.5,
        dom_ready_ms=15050.0,
        renderer_stalled=True,
        channel="ego-browser-warm",
    )
    assert ev["guard_overhead_ms"] == 4.5
    assert ev["dom_ready_ms"] == 15050.0
    assert ev["renderer_stalled"] is True


# ---------------------------------------------------------------------------
# P0-3: Mac Sidecar non-sticky oMLX :9999 probe & 1.0s timeout
# ---------------------------------------------------------------------------

def test_mac_sidecar_transient_omlx_failure_does_not_poison_eff_cfg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b_root = tmp_path / "bridge_work"
    b_root.mkdir(parents=True)
    monkeypatch.setattr(sys, "platform", "darwin")

    calls = {"detect": 0, "probe_timeouts": []}
    fail_first = {"omlx_up": False}

    def fake_detect(*, cfg=None, write_cache=True, **kw):
        calls["detect"] += 1
        assert cfg is not None
        if fail_first["omlx_up"]:
            return {
                "local_llm_url": pool_router.OMLX_CHAT_URL,
                "local_llm_model": "qwen4-oQ4e-mtp",
                "local_llm_source": "omlx",
                "local_llm_api_key_env": "",
            }
        return {
            "local_llm_url": pool_router.DEFAULT_LOCAL_LLM_URL,
            "local_llm_model": "Qwen3.5-4B-RLVR-v3.2.2-Soup-Q4_K_M",
            "local_llm_source": "default",
            "local_llm_api_key_env": "",
        }

    def fake_probe(llm_url=pool_router.DEFAULT_LOCAL_LLM_URL, **kw):
        calls["probe_timeouts"].append(kw.get("probe_timeout_s"))
        if llm_url == pool_router.OMLX_CHAT_URL and fail_first["omlx_up"]:
            return True, {"healthy": True, "reason": "ok", "models": ["qwen4-oQ4e-mtp"]}
        return False, {"healthy": False, "reason": "http_401"}

    monkeypatch.setattr(pool_router, "detect_host_capability_profile", fake_detect)
    monkeypatch.setattr(pool_router, "probe_local_llm_cached", fake_probe)

    eff_cfg: Dict[str, Any] = {
        "mode": "advisory",
        "autopilot": True,
        "sidecar_enabled": True,
        "local_llm_auto": True,
        "local_llm_url": pool_router.OMLX_CHAT_URL,
        "local_llm_model": "qwen4-oQ4e-mtp",
    }
    slots = {"max_slots": 4, "busy_slots": 0, "free_slots": 4, "legacy_lock_held": False}
    pool = {"healthy_accounts": 1}

    # Tick 1: transient oMLX failure -> auth_rejected:http_401, eff_cfg MUST NOT be poisoned to :11435!
    gov1 = swarm_sidecar.evaluate_governor(
        b_root, eff_cfg, now=1700000000.0, state={},
        chrome_probe={"reachable": False, "state": "unreachable"},
        ego_probe={"reachable": True, "state": "ok", "channel": "ego-browser"},
        slot_summary=slots, account_pool=pool, local_health=None,
        active_jobs_list=[], web_breaker={"open": False}, proxy_audit={"split_brain": False},
    )
    assert gov1["local_allowed"] is False
    assert gov1["local_reason"] == "auth_rejected:http_401"
    assert eff_cfg["local_llm_url"] == pool_router.OMLX_CHAT_URL
    assert eff_cfg["local_llm_model"] == "qwen4-oQ4e-mtp"
    assert calls["probe_timeouts"][0] == 1.0

    # Tick 2: oMLX recovers -> Sidecar immediately sees local_allowed=True on qwen4-oQ4e-mtp!
    fail_first["omlx_up"] = True
    gov2 = swarm_sidecar.evaluate_governor(
        b_root, eff_cfg, now=1700000060.0, state={},
        chrome_probe={"reachable": False, "state": "unreachable"},
        ego_probe={"reachable": True, "state": "ok", "channel": "ego-browser"},
        slot_summary=slots, account_pool=pool, local_health=None,
        active_jobs_list=[], web_breaker={"open": False}, proxy_audit={"split_brain": False},
    )
    assert gov2["local_allowed"] is True
    assert gov2["local_reason"] == "ok"
    assert gov2["local_llm_model"] == "qwen4-oQ4e-mtp"
