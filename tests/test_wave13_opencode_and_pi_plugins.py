"""Wave 13 runtime & contract tests for OpenCode V2 and Pi/omp native extensions."""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
OPENCODE_DIR = REPO_ROOT / "plugins" / "opencode-agy-bridge"


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_w13_compactor_sidecar_digest_hit_and_traversal_defense(tmp_path):
    comp_path = OPENCODE_DIR / "compactor.mjs"
    b_root = tmp_path / "bridge_work"
    by_sha = b_root / "04_SNAPSHOTS" / "digests" / "by_sha"
    by_sha.mkdir(parents=True)

    target = tmp_path / "big_module.py"
    raw_content = "".join(f"def fn_{i}(x):\n    return x + {i}\n" for i in range(420))
    target.write_text(raw_content, encoding="utf-8")
    full_sha = hashlib.sha256(raw_content.encode("utf-8")).hexdigest()
    sha16 = full_sha[:16]

    digest_md = b_root / "04_SNAPSHOTS" / "digests" / f"{sha16}.md"
    digest_md.write_text(
        "---\nsource: sidecar\n---\n# Summary\nDefines fn_0..fn_419 arithmetic helpers.\n",
        encoding="utf-8",
    )
    (by_sha / f"{sha16}.json").write_text(
        json.dumps({"file_sha256": full_sha, "digest_rel_path": f"04_SNAPSHOTS/digests/{sha16}.md"}),
        encoding="utf-8",
    )

    # Second file with path-traversal pointer must be rejected safely
    evil_target = tmp_path / "evil.py"
    evil_content = "x = 1\n" * 2000
    evil_target.write_text(evil_content, encoding="utf-8")
    evil_sha = hashlib.sha256(evil_content.encode("utf-8")).hexdigest()
    secret = tmp_path / "outside_secret.txt"
    secret.write_text("TOP_SECRET", encoding="utf-8")
    (by_sha / f"{evil_sha[:16]}.json").write_text(
        json.dumps({"file_sha256": evil_sha, "digest_rel_path": "../../outside_secret.txt"}),
        encoding="utf-8",
    )

    guard_json = tmp_path / "guard.json"
    guard_json.write_text(
        json.dumps({"mode": "hybrid", "output_discipline_guard": True, "zero_step_ast_min_bytes": 16384}),
        encoding="utf-8",
    )

    js_test = f"""
import assert from "node:assert/strict"
import {{ buildOffloadArgs, loadGuardConfig, lookupSidecarDigest }} from {json.dumps(comp_path.as_uri())}

const hit = lookupSidecarDigest({json.dumps(str(target))}, {json.dumps(str(b_root))})
assert.equal(hit.hit, true)
assert.ok(hit.text.includes("sidecar-digest hit"))
assert.ok(hit.text.includes("Defines fn_0..fn_419"))
assert.ok(!hit.text.includes("source: sidecar"))
assert.ok(hit.compactedBytes < hit.rawBytes / 5)

const blocked = lookupSidecarDigest({json.dumps(str(evil_target))}, {json.dumps(str(b_root))})
assert.equal(blocked.hit, false)

const gcfg = loadGuardConfig({json.dumps(str(guard_json))})
assert.equal(gcfg.mode, "hybrid")
assert.equal(gcfg.output_discipline_guard, true)
assert.equal(gcfg.zero_step_ast_min_bytes, 16384)

const argv = buildOffloadArgs({{ prompt: "audit auth", files: ["a.py", "b.py"], project: ".", preset: "wish-audit", diff: true }}, "pi")
assert.ok(argv.includes("--source") && argv.includes("pi"))
assert.ok(argv.includes("--preset") && argv.includes("wish-audit"))
assert.ok(argv.includes("--diff"))
assert.ok(argv.includes("--files") && argv.includes("a.py") && argv.includes("b.py"))
assert.equal(argv[argv.length - 1], "audit auth")
console.log("W13_COMPACTOR_OK")
"""
    proc = subprocess.run(["node", "--input-type=module", "-e", js_test], capture_output=True, text=True, check=True)
    assert "W13_COMPACTOR_OK" in proc.stdout


def test_w13_opencode_v2_plugin_upgraded_contract():
    idx_src = (OPENCODE_DIR / "index.ts").read_text(encoding="utf-8")
    assert "lookupSidecarDigest(" in idx_src
    assert "opencode_sidecar_digest_hit" in idx_src
    assert "ctx.tool.transform(" in idx_src
    assert 'name: "agy_bridge"' in idx_src
    assert 'name: "offload"' in idx_src
    assert 'name: "status"' in idx_src
    assert 'guardCfg.mode === "off"' in idx_src


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_w13_pi_and_omp_extension_full_lifecycle_runtime(tmp_path):
    pi_dir = REPO_ROOT / "plugins" / "pi-agy-bridge"
    pkg = json.loads((pi_dir / "package.json").read_text(encoding="utf-8"))
    assert pkg["version"] == "3.2.0"
    assert pkg["pi"]["extensions"] == ["./index.ts"]
    assert pkg["omp"]["extensions"] == ["./index.ts"]
    assert "registerPiBridgeExtension" in (pi_dir / "index.ts").read_text(encoding="utf-8")

    b_root = tmp_path / "bridge_work"
    by_sha = b_root / "04_SNAPSHOTS" / "digests" / "by_sha"
    by_sha.mkdir(parents=True)
    target = tmp_path / "service.py"
    raw_src = "".join(f"def op_{i}(v):\n    return v * {i}\n" for i in range(420))
    target.write_text(raw_src, encoding="utf-8")
    full_sha = hashlib.sha256(raw_src.encode("utf-8")).hexdigest()
    sha16 = full_sha[:16]
    (b_root / "04_SNAPSHOTS" / "digests" / f"{sha16}.md").write_text(
        "---\nsource: sidecar\n---\nService module defining op_0..op_419.\n",
        encoding="utf-8",
    )
    (by_sha / f"{sha16}.json").write_text(
        json.dumps({"file_sha256": full_sha, "digest_rel_path": f"04_SNAPSHOTS/digests/{sha16}.md"}),
        encoding="utf-8",
    )

    guard_json = tmp_path / "guard.json"
    guard_json.write_text(json.dumps({"mode": "hybrid", "output_discipline_guard": True}), encoding="utf-8")
    tel_path = tmp_path / "telemetry" / "guard_funnel.jsonl"
    spill_dir = tmp_path / "spill"

    js_test = f"""
import assert from "node:assert/strict"
import {{ existsSync, readFileSync, writeFileSync }} from "node:fs"
import {{ registerPiBridgeExtension }} from {json.dumps((pi_dir / "runtime.mjs").as_uri())}

const handlers = new Map()
const tools = new Map()
const mockPi = {{
  on(ev, fn) {{ handlers.set(ev, fn) }},
  registerTool(def) {{ tools.set(def.name, def) }},
}}

registerPiBridgeExtension(mockPi, {{
  host: "pi",
  repoRoot: {json.dumps(str(REPO_ROOT))},
  bridgeRoot: {json.dumps(str(b_root))},
  guardPath: {json.dumps(str(guard_json))},
  telemetryPath: {json.dumps(str(tel_path))},
  spillDir: {json.dumps(str(spill_dir))},
}})

// 1. Registered tools use pure JSON Schema (no ~standard vendor keys)
assert.ok(tools.has("agy_bridge_offload"))
assert.ok(tools.has("agy_bridge_status"))
const offloadSchemaStr = JSON.stringify(tools.get("agy_bridge_offload").parameters)
assert.ok(!offloadSchemaStr.includes("~standard"))
assert.ok(offloadSchemaStr.includes('"prompt"'))

// 2. before_agent_start injects offload hint once
const beforeFn = handlers.get("before_agent_start")
const rBefore = await beforeFn({{ systemPrompt: "Base prompt." }}, {{}})
assert.ok(rBefore && rBefore.systemPrompt.includes("agy_bridge_offload"))
const rBefore2 = await beforeFn({{ systemPrompt: rBefore.systemPrompt }}, {{}})
assert.equal(rBefore2, undefined)

// 3. tool_result on large read hits Sidecar by_sha digest
const trFn = handlers.get("tool_result")
const rSidecar = await trFn({{
  toolName: "read",
  input: {{ path: {json.dumps(str(target))} }},
  content: [{{ type: "text", text: "raw" }}],
}}, {{ cwd: {json.dumps(str(tmp_path))} }})
assert.ok(rSidecar && rSidecar.content[0].text.includes("sidecar-digest hit"))
assert.ok(rSidecar.content[0].text.includes("Service module defining op_0..op_419"))

// 4. Narrow read (limit <= 150) passes untouched
const rNarrow = await trFn({{
  toolName: "read",
  input: {{ path: {json.dumps(str(target))}, limit: 120 }},
  content: [{{ type: "text", text: "x".repeat(20000) }}],
}}, {{ cwd: {json.dumps(str(tmp_path))} }})
assert.equal(rNarrow, undefined)

// 5. Large noisy bash output gets compacted with diagnostics retained
const noisy = ["start", ...Array.from({{ length: 300 }}, (_, i) => `line_${{i}}_abcdefghij1234567890`), "FAILED test_auth", "end"].join("\\n")
const rBash = await trFn({{
  toolName: "bash",
  input: {{ command: "pytest" }},
  content: [{{ type: "text", text: noisy }}],
}}, {{ cwd: {json.dumps(str(tmp_path))} }})
assert.ok(rBash && rBash.content[0].text.includes("agy-bridge compacted"))
assert.ok(rBash.content[0].text.includes("FAILED test_auth"))

// 6. Telemetry recorded both pi_sidecar_digest_hit and pi_tool_compacted
const telLines = readFileSync({json.dumps(str(tel_path))}, "utf8").trim().split("\\n").map((l) => JSON.parse(l))
assert.equal(telLines.length, 2)
assert.equal(telLines[0].event, "pi_sidecar_digest_hit")
assert.equal(telLines[0].platform, "pi")
assert.equal(telLines[1].event, "pi_tool_compacted")

// 7. mode=off disables hooks cleanly
writeFileSync({json.dumps(str(guard_json))}, JSON.stringify({{ mode: "off" }}))
assert.equal(await beforeFn({{ systemPrompt: "Base" }}, {{}}), undefined)
assert.equal(await trFn({{ toolName: "bash", content: [{{ type: "text", text: noisy }}] }}, {{}}), undefined)
console.log("W13_PI_EXTENSION_OK")
"""
    proc = subprocess.run(["node", "--input-type=module", "-e", js_test], capture_output=True, text=True, check=True)
    assert "W13_PI_EXTENSION_OK" in proc.stdout
