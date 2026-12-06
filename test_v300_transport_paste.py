#!/usr/bin/env python3
"""Behavior-only tests for v3.0.0 transport hardening: network profile, synthetic paste, canary, and single-bundle upload."""

from __future__ import annotations

import io
import json
import sys
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import network_profile  # noqa: E402
import relay_daemon  # noqa: E402
import web_relay  # noqa: E402


def _isolate_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    fake_home = tmp_path / "fake_home"
    (fake_home / ".config" / "agy-gemini-bridge").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(fake_home / ".config"))
    monkeypatch.setenv("AGY_BRIDGE_TELEMETRY_DIR", str(tmp_path / "telemetry"))
    monkeypatch.setenv("AGY_BRIDGE_RELAY_SOCK", str(tmp_path / "relay.sock"))
    for key in (
        "AGY_BRIDGE_PROXY_PROFILE",
        "AGY_BRIDGE_GEMINI_PROXY",
        "AGY_BRIDGE_GITHUB_PROXY",
        "HTTPS_PROXY",
        "https_proxy",
        "HTTP_PROXY",
        "http_proxy",
        "ALL_PROXY",
        "all_proxy",
    ):
        monkeypatch.delenv(key, raising=False)
    return fake_home


class _FakeEditorPage:
    """Behavior-level Playwright Page double simulating .ql-editor paste and Input.insertText."""

    def __init__(
        self,
        *,
        paste_mode: str = "full",
        insert_mode: str = "full",
        paste_limit: int = 100000,
        insert_limit: int = 100000,
    ) -> None:
        self.paste_mode = paste_mode
        self.insert_mode = insert_mode
        self.paste_limit = paste_limit
        self.insert_limit = insert_limit
        self.editor_text = ""
        self.clipboard_calls = 0
        self.inserted_chunks: list[str] = []
        self.evaluated_scripts: list[str] = []
        self.keyboard = SimpleNamespace(insert_text=self._keyboard_insert_text)

    def _keyboard_insert_text(self, chunk: str) -> None:
        self.inserted_chunks.append(chunk)
        if self.insert_mode == "full":
            self.editor_text += chunk
        elif self.insert_mode == "truncate":
            combined = self.editor_text + chunk
            self.editor_text = combined[: self.insert_limit]
        elif self.insert_mode == "empty":
            self.editor_text = ""

    def evaluate(self, script: str, arg: object = None) -> object:
        self.evaluated_scripts.append(script)
        payload = arg if isinstance(arg, dict) else {}

        if "ClipboardEvent" in script and "DataTransfer" in script:
            text = str(payload.get("text") or "")
            if self.paste_mode == "full":
                self.editor_text = text
                return {
                    "ok": True,
                    "method": "synthetic_paste",
                    "length": len(self.editor_text),
                    "text": self.editor_text,
                }
            if self.paste_mode == "truncate":
                self.editor_text = text[: self.paste_limit]
                return {
                    "ok": bool(self.editor_text),
                    "method": "synthetic_paste",
                    "length": len(self.editor_text),
                    "text": self.editor_text,
                }
            self.editor_text = ""
            return {"ok": False, "reason": "paste_rejected", "text": ""}

        if "deleteContentBackward" in script:
            self.editor_text = ""
            return True

        if "found: false" in script and "innerText" in script:
            return {"found": True, "text": self.editor_text}

        return None


def test_network_profile_constants_and_proxy_routing() -> None:
    assert network_profile.INLINE_PASTE_MAX_UTF16_CHARS == 85000
    assert network_profile.INLINE_PASTE_MAX_UTF8_BYTES == 96 * 1024
    assert network_profile.SINGLE_BUNDLE_MAX_UTF8_BYTES == 350 * 1024
    assert network_profile.UPLOAD_READY_FALLBACK_SECONDS == 12.0

    direct = network_profile.resolve_proxy_routing(env={}, route="gemini")
    assert direct == {"http": "", "https": "", "all": "", "source": "direct", "route": "gemini"}

    std_env = {
        "HTTPS_PROXY": "http://127.0.0.1:7890",
        "http_proxy": "http://127.0.0.1:7891",
    }
    res_std = network_profile.resolve_proxy_routing(env=std_env, route="gemini")
    assert res_std["https"] == "http://127.0.0.1:7890"
    assert res_std["http"] == "http://127.0.0.1:7891"
    assert res_std["route"] == "gemini"

    override_env = {
        **std_env,
        "AGY_BRIDGE_PROXY_PROFILE": "http://127.0.0.1:8888",
        "AGY_BRIDGE_GEMINI_PROXY": "http://user:s3cr3t@127.0.0.1:9001",
        "AGY_BRIDGE_GITHUB_PROXY": "direct",
    }
    res_gemini = network_profile.resolve_proxy_routing(env=override_env, route="gemini")
    assert res_gemini["https"] == "http://user:s3cr3t@127.0.0.1:9001"
    assert res_gemini["source"] == "AGY_BRIDGE_GEMINI_PROXY"

    res_github = network_profile.resolve_proxy_routing(env=override_env, route="github")
    assert res_github == {
        "http": "",
        "https": "",
        "all": "",
        "source": "AGY_BRIDGE_GITHUB_PROXY:direct",
        "route": "github",
    }

    res_profile = network_profile.resolve_proxy_routing(
        env={"HTTPS_PROXY": "http://127.0.0.1:7890", "AGY_BRIDGE_PROXY_PROFILE": "none"},
        route="gemini",
    )
    assert res_profile["https"] == ""
    assert res_profile["source"] == "AGY_BRIDGE_PROXY_PROFILE:direct"


def test_build_chromium_launch_args_dedup_and_proxy() -> None:
    args = network_profile.build_chromium_launch_args(
        ["--no-first-run", "--disable-quic", "--headless=new", "--disable-quic"],
        env={},
    )
    assert args.count("--disable-quic") == 1
    assert args[0] == "--no-first-run"
    assert "--headless=new" in args

    args_proxy = network_profile.build_chromium_launch_args(
        ["--no-first-run"],
        env={"AGY_BRIDGE_GEMINI_PROXY": "http://127.0.0.1:7890"},
    )
    assert "--disable-quic" in args_proxy
    assert "--proxy-server=http://127.0.0.1:7890" in args_proxy

    args_direct = network_profile.build_chromium_launch_args(
        ["--no-first-run"],
        env={"AGY_BRIDGE_PROXY_PROFILE": "direct"},
    )
    assert "--disable-quic" in args_direct
    assert "--no-proxy-server" in args_direct


def test_probe_gemini_reachability_shared_routing_and_credential_redaction() -> None:
    class _OkResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    seen_handlers: list[dict[str, str]] = []

    def _fake_build_opener(*handlers):
        for h in handlers:
            if hasattr(h, "proxies"):
                seen_handlers.append(dict(h.proxies))
        opener = mock.MagicMock()
        opener.open.return_value = _OkResp()
        return opener

    env = {"AGY_BRIDGE_GEMINI_PROXY": "http://alice:topsecret@127.0.0.1:7890"}
    with mock.patch.object(network_profile.urllib.request, "build_opener", side_effect=_fake_build_opener):
        res_ok = network_profile.probe_gemini_reachability(timeout_seconds=2.5, env=env)

    assert res_ok["ok"] is True
    assert res_ok["status"] == "ok"
    assert res_ok["proxy_source"] == "AGY_BRIDGE_GEMINI_PROXY"
    assert seen_handlers == [{"http": "http://alice:topsecret@127.0.0.1:7890", "https": "http://alice:topsecret@127.0.0.1:7890"}]

    def _fake_opener_403(*_handlers):
        opener = mock.MagicMock()
        opener.open.side_effect = urllib.error.HTTPError(
            "https://gemini.google.com/app",
            403,
            "Forbidden via http://alice:topsecret@127.0.0.1:7890",
            {},
            io.BytesIO(b""),
        )
        return opener

    with mock.patch.object(network_profile.urllib.request, "build_opener", side_effect=_fake_opener_403):
        res_fail = network_profile.probe_gemini_reachability(timeout_seconds=2.5, env=env)

    assert res_fail["ok"] is False
    assert res_fail["status"] == "fail"
    assert res_fail["proxy_source"] == "AGY_BRIDGE_GEMINI_PROXY"
    assert "topsecret" not in res_fail["detail"]
    assert "alice" not in res_fail["detail"]
    assert "***@" in res_fail["detail"]


def test_canary_classification_bundle_and_warmup_split(tmp_path: Path) -> None:
    canary = network_profile.make_eof_canary("deadbeef")
    assert canary == "<!-- AGY_EOF_deadbeef -->"
    assert network_profile.verify_eof_canary(f"hello world\n{canary}\n", canary) is True
    assert network_profile.verify_eof_canary("hello world\n<!-- AGY_EOF_deadb", canary) is False
    assert network_profile.verify_eof_canary("", canary) is False

    tier1 = network_profile.classify_payload_transport("a" * 85000, has_binary_attachments=False)
    assert tier1["tier"] == "inline_paste"

    # 43000 astral code points = 86000 UTF-16 code units (> 85000) -> promoted to Tier 2
    astral = "\U0001f680" * 43000
    tier1_utf16_over = network_profile.classify_payload_transport(astral, has_binary_attachments=False)
    assert tier1_utf16_over["utf16_chars"] == 86000
    assert tier1_utf16_over["tier"] == "single_txt_bundle"

    tier2_bin = network_profile.classify_payload_transport("short prompt", has_binary_attachments=True)
    assert tier2_bin["tier"] == "single_txt_bundle"

    tier3 = network_profile.classify_payload_transport("x" * (360 * 1024), has_binary_attachments=False)
    assert tier3["tier"] == "two_turn_inline_warmup"

    src_dir = tmp_path / "srcs"
    src_dir.mkdir()
    files = []
    for idx in range(5):
        fp = src_dir / f"mod_{idx}.py"
        fp.write_text(f"def fn_{idx}():\n    return {idx}\n", encoding="utf-8")
        files.append(fp)

    bundle = network_profile.build_single_txt_bundle(files, tmp_path / "stg")
    assert bundle.name == "agy_context_bundle.txt"
    bundle_txt = bundle.read_text(encoding="utf-8")
    for idx in range(5):
        assert f"mod_{idx}.py" in bundle_txt
        assert f"def fn_{idx}():" in bundle_txt

    with pytest.raises(ValueError):
        network_profile.build_single_txt_bundle(files, tmp_path / "stg_small", max_bytes=32)

    long_text = "\n".join(f"line {i}: " + ("x" * 70) for i in range(2500))
    turns = network_profile.split_two_turn_warmup(long_text, max_turn_chars=80000)
    assert len(turns) >= 2
    assert "ACK_CTX" in turns[0]
    for turn in turns:
        assert len(turn) <= 80000


def test_inject_prompt_paste_synthetic_fallback_and_fail_closed() -> None:
    # 1) Primary synthetic paste on .ql-editor via DataTransfer + ClipboardEvent('paste')
    page_ok = _FakeEditorPage(paste_mode="full")
    res_ok = web_relay.inject_prompt_paste(page_ok, "Review this 85k payload", canary_nonce="c123")
    assert res_ok["ok"] is True
    assert res_ok["method"] == "synthetic_paste"
    assert res_ok["canary_verified"] is True
    assert page_ok.inserted_chunks == []
    assert "<!-- AGY_EOF_c123 -->" in page_ok.editor_text

    # 2) Truncated synthetic paste falls back to <=16KB chunked Input.insertText and verifies canary
    big_prompt = "Line of code for audit.\n" * 2000  # ~48 KB
    page_fb = _FakeEditorPage(paste_mode="truncate", paste_limit=512, insert_mode="full")
    res_fb = web_relay.inject_prompt_paste(page_fb, big_prompt, canary_nonce="fb99")
    assert res_fb["ok"] is True
    assert res_fb["method"] == "chunked_insert_text"
    assert res_fb["chunks"] >= 3
    assert all(len(c.encode("utf-8")) <= 16384 for c in page_fb.inserted_chunks)
    assert network_profile.verify_eof_canary(page_fb.editor_text, "<!-- AGY_EOF_fb99 -->")

    # 3) Truncated chunked fallback fails closed before Send
    page_bad = _FakeEditorPage(paste_mode="fail", insert_mode="truncate", insert_limit=200)
    with pytest.raises(web_relay.WebRelayError, match="canary"):
        web_relay.inject_prompt_paste(page_bad, "x" * 1000, canary_nonce="bad1")


def test_browser_start_includes_disable_quic_and_bundle_upload_wired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_env(tmp_path, monkeypatch)

    # 1) browser_start passes --disable-quic cleanly without duplicates
    prof = tmp_path / "chrome_prof"
    fake_proc = mock.MagicMock(pid=5151)
    fake_proc.poll.return_value = None
    probe_seq = iter([None, {"Browser": "Chrome/145.0"}])

    def fake_urlopen(req, timeout=1.0):
        val = next(probe_seq)
        if val is None:
            raise OSError("not ready yet")
        resp = mock.MagicMock()
        resp.status = 200
        resp.read.return_value = json.dumps(val).encode("utf-8")
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False
        return resp

    fake_opener = mock.MagicMock()
    fake_opener.open.side_effect = fake_urlopen

    chrome_bin = tmp_path / "fake-chrome"
    chrome_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    chrome_bin.chmod(0o755)
    monkeypatch.setattr(web_relay, "CHROME_BINARY_CANDIDATES", (str(chrome_bin),))
    monkeypatch.setenv("DISPLAY", ":1")
    monkeypatch.setenv("AGY_BRIDGE_GEMINI_PROXY", "http://127.0.0.1:7890")

    with mock.patch.object(web_relay.urllib.request, "build_opener", return_value=fake_opener), mock.patch.object(
        web_relay.subprocess, "Popen", return_value=fake_proc
    ) as spy_popen, mock.patch.object(web_relay.time, "sleep", return_value=None):
        st = web_relay.browser_start(port=9222, profile_dir=prof)

    assert st["action"] == "started"
    cmd = spy_popen.call_args[0][0]
    assert cmd.count("--disable-quic") == 1
    assert "--proxy-server=http://127.0.0.1:7890" in cmd

    # 2) Multi-file text attachments collapse to a single agy_context_bundle.txt in relay_via_browser_harness
    py_files = []
    for i in range(5):
        p = tmp_path / f"file_{i}.py"
        p.write_text(f"VAL_{i} = {i}\n", encoding="utf-8")
        py_files.append(p)

    fake_harness = tmp_path / "browser-harness"
    fake_harness.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_harness.chmod(0o755)
    monkeypatch.setenv("AGY_BRIDGE_BROWSER_HARNESS", str(fake_harness))

    captured_scripts: list[str] = []

    def fake_harness_run(cmd_arg, input=None, **_kw):
        captured_scripts.append(input or "")
        return SimpleNamespace(
            returncode=0,
            stdout='AGY_RELAY_RESULT_JSON:{"ok": true, "result_md": "# OK", "selected_model": "4 Neon", "fallback_used": false, "latency_s": 0.1}\n',
            stderr="",
        )

    with mock.patch.object(web_relay.subprocess, "run", side_effect=fake_harness_run):
        res_h = web_relay.relay_via_browser_harness(
            "t_bundle_5",
            "Inspect all 5 files",
            snapshot_path=py_files[0],
            extra_attachments=py_files[1:],
            bridge_root=tmp_path / "bridge_work",
        )

    assert res_h["result_md"] == "# OK"
    assert len(captured_scripts) == 1
    assert "agy_context_bundle.txt" in captured_scripts[0]
    assert "file_4.py" not in captured_scripts[0].split("ATTACHMENTS = ")[1].splitlines()[0]
    assert "ClipboardEvent" in captured_scripts[0]
    assert "AGY_EOF_" in captured_scripts[0]


def test_relay_daemon_v300_worker_env_canary_and_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_env(tmp_path, monkeypatch)
    assert relay_daemon.DAEMON_VERSION == "3.2.0"

    worker_js = relay_daemon._build_warm_pool_worker_script(
        worker_sock_path=str(tmp_path / "worker.sock"),
        task_space_name="test-space",
        pool_size=1,
        default_gemini_url="https://gemini.google.com/app",
        prewarm_on_start=False,
    )
    assert "AGY_EOF_" in worker_js
    assert "16384" in worker_js
    assert "insertText" in worker_js
    assert "ClipboardEvent" in web_relay.INSERT_TEXT_JS

    # Verify relay_via_warm_pool aggregates 5 text files into one agy_context_bundle.txt
    py_files = []
    for i in range(5):
        p = tmp_path / f"warm_{i}.py"
        p.write_text(f"def warm_{i}():\n    return {i}\n", encoding="utf-8")
        py_files.append(p)

    sock_file = tmp_path / "relay.sock"
    sock_file.write_text("", encoding="utf-8")
    sent_payloads: list[dict] = []

    class _FakeUnixSock:
        def __init__(self, *_a, **_kw):
            self._buf = b""

        def settimeout(self, _t):
            return None

        def connect(self, _addr):
            return None

        def sendall(self, data: bytes):
            req = json.loads(data.decode("utf-8").strip())
            sent_payloads.append(req)
            resp = {
                "ok": True,
                "result_md": "# Warm bundle ok",
                "selected_model": "4 Neon",
                "latency_s": 0.1,
                "tab_id": "p1",
            }
            self._buf = (json.dumps(resp) + "\n").encode("utf-8")

        def recv(self, n: int) -> bytes:
            chunk, self._buf = self._buf[:n], self._buf[n:]
            return chunk

        def close(self):
            return None

    with mock.patch.object(relay_daemon.socket, "socket", side_effect=lambda *a, **kw: _FakeUnixSock()):
        warm_res = relay_daemon.relay_via_warm_pool(
            "t_warm_bundle",
            "Review bundle",
            snapshot_path=py_files[0],
            extra_attachments=py_files[1:],
            sock_path=sock_file,
            auto_start=False,
        )

    assert warm_res["result_md"] == "# Warm bundle ok"
    assert len(sent_payloads) == 1
    atts = sent_payloads[0]["params"]["attachments"]
    assert len(atts) == 1
    assert atts[0].endswith("agy_context_bundle.txt")
    assert sent_payloads[0]["params"]["upload_stall_fast_fail_s"] == network_profile.UPLOAD_READY_FALLBACK_SECONDS

    # Verify build_worker_subprocess_env enforces --disable-quic and proxy routing
    monkeypatch.setenv("AGY_BRIDGE_GEMINI_PROXY", "http://127.0.0.1:7890")
    w_env, w_args = network_profile.build_worker_subprocess_env()
    assert "--disable-quic" in w_args
    assert "--disable-quic" in w_env["AGY_BRIDGE_CHROMIUM_ARGS"]
    assert w_env["EGO_CHROME_PROXY"] == "http://127.0.0.1:7890"
