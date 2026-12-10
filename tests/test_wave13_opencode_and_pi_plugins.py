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
import {{ buildOffloadArgs, loadGuardConfig, lookupSidecarDigest }} from {json.dumps(str(comp_path))}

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
