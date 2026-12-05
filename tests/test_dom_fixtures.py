#!/usr/bin/env python3
"""Offline Playwright E2E DOM fixture tests for extraction, thinking flicker, and file chooser upload."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Iterator

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import web_relay  # noqa: E402


def _strict_mode() -> bool:
    return os.environ.get("AGY_CI_STRICT", "").strip() == "1"


@pytest.fixture(scope="module")
def pw_browser() -> Iterator[object]:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        if _strict_mode():
            pytest.fail(f"Playwright is required under AGY_CI_STRICT=1: {exc}")
        pytest.skip(f"Playwright unavailable: {exc}")
        return

    with sync_playwright() as pw:
        browser = None
        launch_err = None
        try:
            browser = pw.chromium.launch(headless=True)
        except Exception as exc:
            launch_err = exc
            chrome_bin = web_relay._find_chrome_binary()
            if chrome_bin:
                try:
                    browser = pw.chromium.launch(headless=True, executable_path=chrome_bin)
                    launch_err = None
                except Exception as exc_chrome:
                    launch_err = exc_chrome
        if browser is None:
            if _strict_mode():
                pytest.fail(f"Chromium failed to launch under AGY_CI_STRICT=1: {launch_err}")
            pytest.skip(f"Chromium unavailable: {launch_err}")
            return
        try:
            yield browser
        finally:
            browser.close()


def test_browser_harness_bin_resolution() -> None:
    resolved = web_relay._resolve_browser_harness_bin()
    if resolved is None and os.environ.get("PYTHONUSERBASE"):
        cand = Path(os.environ["PYTHONUSERBASE"]) / "share" / "jev-ultrafast" / ".venv" / "bin" / "browser-harness"
        if cand.is_file() and os.access(cand, os.X_OK):
            resolved = cand
    if _strict_mode():
        assert (
            (resolved is not None and resolved.is_file())
            or web_relay._find_chrome_binary() is not None
        ), "Neither browser-harness nor Chrome binary found under AGY_CI_STRICT=1"
    elif resolved is not None:
        assert resolved.is_file()


def test_dom_fixture_4tier_extraction_and_sentinel_retry(pw_browser: object) -> None:
    fixture_uri = (FIXTURES_DIR / "gemini_svg_card.html").resolve().as_uri()
    page = pw_browser.new_page()
    try:
        page.goto(fixture_uri, wait_until="domcontentloaded")
        md = page.evaluate(
            web_relay.EXTRACT_RESPONSE_MARKDOWN_JS,
            {"selectors": ["model-response .markdown", "model-response"], "minIndex": 0},
        )
        # Tier 1: code-block pre code
        assert "```python\ndef compute_checksum(val):" in md
        assert "Copy code" not in md
        # Tier 2: inline <svg viewBox> serialized via XMLSerializer, excluding button mat-icon svg
        assert "```svg\n<svg" in md
        assert 'viewBox="0 0 240 120"' in md
        assert 'viewBox="0 0 24 24"' not in md
        # Tier 3: design-canvas, immersive-entry-chip, content-draft cards
        assert "### System Topology" in md
        assert "### Protocol Spec" in md
        assert "Handshake requires ack before stream settle." in md
        assert "### Release Note Draft" in md
        assert "Unified settle tracker and 4-tier extraction." in md
        # Thinking container excluded
        assert "Internal chain of thought" not in md
        assert "Show thinking" not in md

        # Tier 4: bare "SVG" and "Code" sentinels must return "" to trigger retry
        for bare in ("SVG", "Code"):
            page.evaluate("(lbl) => window.__setSentinelState(lbl)", bare)
            sentinel_md = page.evaluate(
                web_relay.EXTRACT_RESPONSE_MARKDOWN_JS,
                {"selectors": ["model-response .markdown", "model-response"], "minIndex": 1},
            )
            assert sentinel_md == "", f"Bare sentinel {bare!r} must return empty string"

        # Once hydrated to real SVG card, extraction succeeds
        page.evaluate("() => window.__hydrateSentinelToSvg()")
        hydrated_md = page.evaluate(
            web_relay.EXTRACT_RESPONSE_MARKDOWN_JS,
            {"selectors": ["model-response .markdown", "model-response"], "minIndex": 1},
        )
        assert "### Hydrated Diagram" in hydrated_md
        assert "```svg\n<svg" in hydrated_md
        assert 'viewBox="0 0 120 60"' in hydrated_md
    finally:
        page.close()


def test_dom_fixture_thinking_flicker_settle_e2e(pw_browser: object) -> None:
    fixture_uri = (FIXTURES_DIR / "gemini_thinking_flicker.html").resolve().as_uri()
    page = pw_browser.new_page()
    try:
        page.goto(fixture_uri, wait_until="domcontentloaded")
        page.evaluate(
            f"""() => {{
              const mod = ({web_relay.STREAM_SETTLE_TRACKER_JS.strip()})();
              window.__testMod = mod;
              window.__testTracker = mod.createStreamSettleTracker({{
                baselineCount: 1,
                minStableHits: 3,
                minStableSpanMs: 2000,
              }});
            }}"""
        )

        def _sample_at(now_ms: int) -> dict:
            return page.evaluate(
                """(nowMs) => {
                  const nodes = document.querySelectorAll("model-response");
                  const latest = nodes.length > 1 ? nodes[nodes.length - 1] : null;
                  const stopBtn = document.getElementById("stop-btn");
                  const stopVis = Boolean(stopBtn && getComputedStyle(stopBtn).display !== "none");
                  const txt = latest ? window.__testMod.extractCleanResponseText(latest) : "";
                  return window.__testTracker.update({
                    text: txt,
                    count: nodes.length,
                    stopActive: stopVis,
                    hasSpinner: false,
                    now: nowMs,
                  });
                }""",
                now_ms,
            )

        # Before new turn: ack=False
        s0 = _sample_at(1000)
        assert s0["ack"] is False
        assert s0["settled"] is False

        # Turn appears with stop visible + thinking-only text
        page.evaluate("() => window.__spawnThinkingOnlyTurn(true)")
        s1 = _sample_at(1500)
        assert s1["ack"] is True
        assert s1["settled"] is False

        # Stop hides while ONLY "Show thinking" is present -> never settles prematurely
        page.evaluate("() => window.__spawnThinkingOnlyTurn(false)")
        for t_ms in (2000, 3200, 4500):
            s_think = _sample_at(t_ms)
            assert s_think["hasContent"] is False
            assert s_think["settled"] is False

        # Final answer appears; toggling thinking open/closed does not reset stability
        page.evaluate('() => window.__setFinalAnswer("Final verified DOM answer.")')
        s_a1 = _sample_at(5000)
        assert s_a1["stableHits"] == 1
        assert s_a1["settled"] is False

        page.evaluate("() => window.__toggleThinkingState(true)")
        s_a2 = _sample_at(6000)
        assert s_a2["stableHits"] == 2
        assert s_a2["settled"] is False

        page.evaluate("() => window.__toggleThinkingState(false)")
        s_a3 = _sample_at(7100)
        assert s_a3["stableHits"] == 3
        assert s_a3["stableSpanMs"] >= 2000
        assert s_a3["settled"] is True
        assert s_a3["normalizedText"] == "Final verified DOM answer."
    finally:
        page.close()


def test_dom_fixture_native_file_chooser_upload_and_chips(pw_browser: object, tmp_path: Path) -> None:
    fixture_uri = (FIXTURES_DIR / "gemini_upload_chips.html").resolve().as_uri()
    f1 = tmp_path / "context_alpha.txt"
    f2 = tmp_path / "context_beta.md"
    f1.write_text("alpha payload\n", encoding="utf-8")
    f2.write_text("# beta payload\n", encoding="utf-8")

    page = pw_browser.new_page()
    try:
        page.goto(fixture_uri, wait_until="domcontentloaded")
        specs = [
            {"upload_path": f1, "display_name": "context_alpha.txt"},
            {"upload_path": f2, "display_name": "context_beta.md"},
        ]
        web_relay._upload_playwright_attachments(page, specs, upload_timeout=10.0)

        probe = page.evaluate(
            web_relay.PROBE_UPLOAD_STATE_JS,
            {
                "previewSelectors": list(web_relay.UPLOAD_PREVIEW_SELECTORS),
                "errorSelectors": list(web_relay.UPLOAD_ERROR_SELECTORS),
                "expectedNames": ["context_alpha.txt", "context_beta.md"],
            },
        )
        assert probe["count"] == 2
        assert probe["matchedCount"] == 2
        assert probe["visSpins"] == 0
        assert probe["errorText"] == ""
    finally:
        page.close()
