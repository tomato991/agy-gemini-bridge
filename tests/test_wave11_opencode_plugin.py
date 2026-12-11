"""Wave 11 W11-5 OpenCode V2 native server plugin contract and Node runtime tests."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_DIR = REPO_ROOT / "plugins" / "opencode-agy-bridge"


def test_w11_5_opencode_v2_plugin_contract():
    pkg = json.loads((PLUGIN_DIR / "package.json").read_text(encoding="utf-8"))
    assert pkg["version"] == "3.2.0"
    assert pkg["type"] == "module"
    assert "@opencode/plugin" in pkg["peerDependencies"]

    idx_src = (PLUGIN_DIR / "index.ts").read_text(encoding="utf-8")
    assert "Plugin.define(" in idx_src
    assert 'ctx.tool.hook("execute.after"' in idx_src
    assert 'ctx.session.hook("context"' in idx_src
    assert "Array.isArray(content)" in idx_src
    assert "lim <= 150" in idx_src
    assert 'platform: "opencode"' in idx_src


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_w11_5_compactor_mjs_runtime_behavior(tmp_path):
    comp_path = PLUGIN_DIR / "compactor.mjs"
    spill_dir = tmp_path / "spill"
    js_test = f"""
import assert from "node:assert/strict"
import {{ existsSync, readFileSync }} from "node:fs"
import {{ compactToolText }} from {json.dumps(comp_path.as_uri())}

// 1. Small payload passes untouched
const rSmall = compactToolText("hello world", {{ maxBytes: 8192, spillDir: {json.dumps(str(spill_dir))} }})
assert.equal(rSmall.compacted, false)

// 2. Valid JSON passes untouched even when large
const bigJson = JSON.stringify({{ items: Array.from({{ length: 400 }}, (_, i) => ({{ id: i, val: "abcdefghij" }})) }})
const rJson = compactToolText(bigJson, {{ maxBytes: 1024, spillDir: {json.dumps(str(spill_dir))} }})
assert.equal(rJson.compacted, false)

// 3. Large noisy test log gets compacted, retains FAILED line, and spills raw text
const noisy = [
  "=== pytest ===",
  ...Array.from({{ length: 300 }}, (_, i) => `\\x1b[32mtest_mod_${{i}}.py ......\\x1b[0m`),
  "FAILED tests/test_core.py::test_ttl - AssertionError: 92 > 45",
  "=== 1 failed, 300 passed ===",
].join("\\n")
const rBig = compactToolText(noisy, {{ maxBytes: 1024, keepChars: 1200, spillDir: {json.dumps(str(spill_dir))} }})
assert.equal(rBig.compacted, true)
assert.ok(rBig.compactedBytes < rBig.rawBytes / 3)
assert.ok(rBig.text.includes("FAILED tests/test_core.py::test_ttl"))
assert.ok(rBig.spillPath && existsSync(rBig.spillPath))
assert.equal(readFileSync(rBig.spillPath, "utf8"), noisy)
console.log("OPENCODE_COMPACTOR_JS_OK")
"""
    proc = subprocess.run(["node", "--input-type=module", "-e", js_test], capture_output=True, text=True, check=True)
    assert "OPENCODE_COMPACTOR_JS_OK" in proc.stdout
