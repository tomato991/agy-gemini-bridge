# Pi & omp Native Extension (`pi-agy-bridge`)

Zero-dependency TypeScript/ESM extension for **Pi (`@mariozechner/pi-coding-agent`)** and **omp (`oh-my-pi`)** that integrates `agy-gemini-bridge` automatically with zero build step and zero `npm install`.

## What It Does Automatically

1. **Sidecar Pre-Warmed Digest Reuse (`tool_result`)**: On large `read` tool calls (`>8 KiB`, skipping targeted `<=150L` slices), hashes the file SHA-256 and checks `bridge_work/04_SNAPSHOTS/digests/by_sha/` in `<2ms`. On a hit, replaces raw file text in-place with the pre-warmed Web Gemini summary.
2. **In-Place Log & File Compaction (`tool_result`)**: Compacts noisy `bash`/`shell` outputs (`>8 KiB`) and uncached large `read` outputs (`>16 KiB`) while preserving diagnostics (`FAILED`, `Traceback`, `AssertionError`) and spilling full text to `~/.cache/agy-guard/{pi,omp}_full/`. Never mangles valid JSON or unified `diff --git` patches.
3. **Native Offload Tools (`pi.registerTool`)**: Registers `agy_bridge_offload` and `agy_bridge_status` using strict JSON Schema (zero `typebox` runtime dependency, zero `~standard` key leakage on strict Gemini routes).
4. **Live `guard.json` Sync (`before_agent_start`)**: Automatically honors `~/.config/agy-gemini-bridge/guard.json` (`mode: "off"` disables hooks immediately without restarting Pi/omp).

## Automatic Installation

Installed automatically by the one-click installer whenever Pi (`~/.pi`) or omp (`~/.omp`) is detected (or explicitly via `--hosts ultra` / `--hosts pi,omp`):

```bash
curl -fsSL https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.sh | bash
```

- Pi discovery path: `~/.pi/agent/extensions/agy-gemini-bridge/index.ts`
- omp discovery path: `~/.omp/extensions/agy-gemini-bridge/index.ts`
- Hot-reload inside Pi/omp: `/reload`
