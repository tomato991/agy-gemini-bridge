"""Regression tests for per-endpoint local_llm_health.json isolation, single-flight probe, and macOS MCP keepwarm."""
import http.server
import json
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

import pool_router


ROOT = Path(__file__).resolve().parents[1]
GUARD_SCRIPTS = ROOT / "plugins" / "agy-gemini-bridge" / "scripts"
if str(GUARD_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(GUARD_SCRIPTS))
import agy_guard  # noqa: E402
import mcp_server  # noqa: E402


def test_failed_default_11435_never_clobbers_fresh_healthy_omlx_top_level(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_path = tmp_path / "local_llm_health.json"
    monkeypatch.setenv("AGY_BRIDGE_LOCAL_HEALTH_CACHE", str(cache_path))

    # 1) Write fresh healthy oMLX :9999 record
    omlx_rec = pool_router._hrec(pool_router.OMLX_CHAT_URL, True, "ok", 120.0, ["qwen4-oQ4e-mtp"])
    pool_router._write_health(str(cache_path), omlx_rec)

    # 2) Failed probe against default :11435 writes to by_url[:11435] but preserves healthy :9999 top-level
    def_rec = pool_router._hrec(pool_router.DEFAULT_LOCAL_LLM_URL, False, "probe_error:URLError", 180.0, [])
    pool_router._write_health(str(cache_path), def_rec)

    raw = json.loads(cache_path.read_text(encoding="utf-8"))
    assert raw["llm_url"] == pool_router.OMLX_CHAT_URL
    assert raw["healthy"] is True
    assert raw["models"] == ["qwen4-oQ4e-mtp"]
    assert raw["by_url"][pool_router.OMLX_CHAT_URL]["healthy"] is True
    assert raw["by_url"][pool_router.DEFAULT_LOCAL_LLM_URL]["healthy"] is False

    # 3) Both endpoints return their own cached statuses without live probes
    ok_9999, info_9999 = pool_router.probe_local_llm_cached(pool_router.OMLX_CHAT_URL, allow_live_probe=False)
    ok_11435, info_11435 = pool_router.probe_local_llm_cached(pool_router.DEFAULT_LOCAL_LLM_URL, allow_live_probe=False)
    assert ok_9999 is True and info_9999["cached"] is True
    assert ok_11435 is False and info_11435["cached"] is True

    # 4) agy_guard fast-path helpers read exact per-endpoint status from by_url
    assert agy_guard._read_local_llm_health_cached_fast({"local_llm_url": pool_router.OMLX_CHAT_URL}) is True
    assert agy_guard._local_llm_known_unhealthy_cached_fast({"local_llm_url": pool_router.OMLX_CHAT_URL}) is False
    assert agy_guard._read_local_llm_model_from_cache({"local_llm_url": pool_router.OMLX_CHAT_URL}) == "qwen4-oQ4e-mtp"
    assert agy_guard._read_local_llm_health_cached_fast({"local_llm_url": pool_router.DEFAULT_LOCAL_LLM_URL}) is False
    assert agy_guard._local_llm_known_unhealthy_cached_fast({"local_llm_url": pool_router.DEFAULT_LOCAL_LLM_URL}) is True

    # 5) When oMLX :9999 itself fails, BOTH top-level and by_url[:9999] transition to unhealthy
    omlx_fail = pool_router._hrec(pool_router.OMLX_CHAT_URL, False, "probe_error:URLError", 60.0, [])
    pool_router._write_health(str(cache_path), omlx_fail)
    raw2 = json.loads(cache_path.read_text(encoding="utf-8"))
    assert raw2["llm_url"] == pool_router.OMLX_CHAT_URL
    assert raw2["healthy"] is False
    assert raw2["by_url"][pool_router.OMLX_CHAT_URL]["healthy"] is False


def test_singleflight_and_concurrent_two_endpoint_writes_preserve_both_and_scrub_creds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_path = tmp_path / "local_llm_health.json"
    monkeypatch.setenv("AGY_BRIDGE_LOCAL_HEALTH_CACHE", str(cache_path))
    hit_count = [0]
    hit_lock = threading.Lock()

    class _SlowModelsHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            with hit_lock:
                hit_count[0] += 1
            time.sleep(0.08)
            body = json.dumps({"data": [{"id": "sf-model"}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: Any) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _SlowModelsHandler)
    port = server.server_address[1]
    t_srv = threading.Thread(target=server.serve_forever, daemon=True)
    t_srv.start()
    try:
        cred_url = f"http://127.0.0.1:{port}/v1/chat/completions?api_key=leakme"
        results: List[Any] = []

        def _worker() -> None:
            results.append(pool_router.probe_local_llm_cached(cred_url, ttl_s=60.0, allow_live_probe=True, probe_timeout_s=2.0))

        threads = [threading.Thread(target=_worker) for _ in range(4)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()

        assert len(results) == 4
        assert all(ok for ok, _ in results)
        # Single-flight lock ensures only 1 HTTP GET was sent across 4 concurrent callers
        assert hit_count[0] == 1

        # Interleaved default :11435 failure does not erase our healthy endpoint or leak credentials
        pool_router._write_health(str(cache_path), pool_router._hrec(pool_router.DEFAULT_LOCAL_LLM_URL, False, "unreachable", 60.0, []))
        raw_text = cache_path.read_text(encoding="utf-8")
        assert "leakme" not in raw_text
        raw = json.loads(raw_text)
        assert raw["healthy"] is True
        assert raw["models"] == ["sf-model"]
        assert pool_router.DEFAULT_LOCAL_LLM_URL in raw["by_url"]
        assert raw["by_url"][pool_router.DEFAULT_LOCAL_LLM_URL]["healthy"] is False
    finally:
        server.shutdown()
        server.server_close()


def test_mcp_keepwarm_target_resolves_darwin_omlx_and_respects_explicit_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    seen_calls: List[Dict[str, Any]] = []

    def _fake_detect(*, cfg: Any = None, write_cache: bool = False) -> Dict[str, Any]:
        seen_calls.append({"cfg": cfg, "write_cache": write_cache})
        return {"local_llm_url": pool_router.OMLX_CHAT_URL, "local_llm_source": "omlx"}

    monkeypatch.setattr(pool_router, "detect_host_capability_profile", _fake_detect)

    url, key_env = mcp_server._resolve_keepwarm_local_llm_target({"local_llm_api_key_env": "MY_KEY"}, pool_router, write_cache=True)
    assert url == pool_router.OMLX_CHAT_URL
    assert key_env == "MY_KEY"
    assert len(seen_calls) == 1 and seen_calls[0]["write_cache"] is True

    # Explicit local_llm_url bypasses darwin discovery
    exp_u = "http://127.0.0.1:18080/v1/chat/completions"
    url2, key_env2 = mcp_server._resolve_keepwarm_local_llm_target({"local_llm_url": exp_u}, pool_router, write_cache=True)
    assert url2 == exp_u and key_env2 is None
    assert len(seen_calls) == 1


def test_agy_guard_lookup_normalizes_credentials_and_by_url_only_never_false_unhealthy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_path = tmp_path / "local_llm_health.json"
    monkeypatch.setenv("AGY_BRIDGE_LOCAL_HEALTH_CACHE", str(cache_path))

    # 1) Credential-bearing URL written via pool_router is matched identically by agy_guard
    cred_u = "http://user:pw123@127.0.0.1:19001/v1/chat/completions?api_key=tok999"
    pool_router._write_health(str(cache_path), pool_router._hrec(cred_u, True, "ok", 120.0, ["cred-model"]))
    assert agy_guard._read_local_llm_health_cached_fast({"local_llm_url": cred_u}) is True
    assert agy_guard._local_llm_known_unhealthy_cached_fast({"local_llm_url": cred_u}) is False
    assert agy_guard._read_local_llm_model_from_cache({"local_llm_url": cred_u}) == "cred-model"

    # 2) by_url-only dict without top-level llm_url queried for an uncached URL must return None (NOT false-unhealthy)
    by_only = {"by_url": {pool_router.OMLX_CHAT_URL: pool_router._hrec(pool_router.OMLX_CHAT_URL, True, "ok", 120.0, ["m1"])}}
    cache_path.write_text(json.dumps(by_only), encoding="utf-8")
    assert agy_guard._lookup_health_cache_entry(by_only, pool_router.DEFAULT_LOCAL_LLM_URL) is None
    assert agy_guard._local_llm_known_unhealthy_cached_fast({"local_llm_url": pool_router.DEFAULT_LOCAL_LLM_URL}) is False
    assert agy_guard._read_local_llm_health_cached_fast({"local_llm_url": pool_router.OMLX_CHAT_URL}) is True


def test_agy_guard_fallback_write_preserves_sibling_by_url_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_path = tmp_path / "local_llm_health.json"
    monkeypatch.setenv("AGY_BRIDGE_LOCAL_HEALTH_CACHE", str(cache_path))
    pool_router._write_health(str(cache_path), pool_router._hrec(pool_router.OMLX_CHAT_URL, True, "ok", 180.0, ["qwen4-oQ4e-mtp"]))

    # Force pool_router import failure so _refresh_local_llm_health_if_stale takes the urllib fallback path
    real_import = __import__

    def _fail_pr(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "pool_router":
            raise ImportError("forced fallback")
        return real_import(name, *args, **kwargs)

    import builtins
    import urllib.request

    monkeypatch.setattr(builtins, "__import__", _fail_pr)
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(OSError("conn refused")))

    agy_guard._refresh_local_llm_health_if_stale({"local_llm_url": pool_router.DEFAULT_LOCAL_LLM_URL, "local_llm_auto": True})
    raw = json.loads(cache_path.read_text(encoding="utf-8"))
    assert raw["llm_url"] == pool_router.OMLX_CHAT_URL
    assert raw["healthy"] is True
    assert raw["by_url"][pool_router.OMLX_CHAT_URL]["healthy"] is True
    assert raw["by_url"][pool_router.DEFAULT_LOCAL_LLM_URL]["healthy"] is False
