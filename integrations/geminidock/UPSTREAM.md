# Upstream Vendor Record: `hejingzhouai/geminidock`

- **Repository**: https://github.com/hejingzhouai/geminidock
- **Pinned Commit**: `e329fefee5fed3c0fc23f3d3f932a5288227306f`
- **Release**: `v1.4.0` (MIT License)
- **Imported Date**: `2026-12-31`
- **Policy**: Vendored files below are kept **verbatim**. Any future local modifications MUST live as diff files inside `patches/` instead of editing vendored files in place.

## Vendored File SHA-256 Checksums

| File | SHA-256 | Role |
| --- | --- | --- |
| `ax_helper.swift` | `ca08844e5f74c33ceba7291bf5a81e96490bf8bfc892d952e584d6bd86ea9a40` | Zero-popup macOS `AXUIElement` helper (compiled locally in PR-2) |
| `gemini-app-run` | `ab82eca277e488dd482478bd45b0a66fc73bff2f5aa11c571f8f95f5ee9b0af1` | Subprocess dispatcher (fair-lock, slot pool, anti-cross-talk, `MAYBE_SENT`) |
| `run_status.py` | `e08f43582a501fa2ddf024f6aa5e531df0b5b94ed38d4a43ed7fe4ecd0cf7b9b` | Imported by `gemini-app-run:46` (`from run_status import read_json`) |
| `LICENSE` | `09df9a65ddd87c0ec57fd3997b7f07bc8615e1e9beefa07f8c61286fa3a2be44` | Upstream MIT license text |

## Deliberately Excluded Upstream Components

- `mcp_server.py`: avoid duplicate MCP server; patterns fold into `mcp_worker.py` in PR-3.
- `colab_mcp_bridge.py`, `setup-colab.sh`, `skills/colab-gpu`: conflicts with `colab-gpu-ops` ledger and out of scope.
- `setup-mcp.sh` (`desktop-commander` `:18765`): high-privilege loopback shell; Google Task Mode flag `user1_enableLocalMcpDirectTools` remains `false` server-side.
- `install.sh`, `uninstall.sh`, `setup-agent.sh`, `skills/gemini-app`: recursion hazard (never install into `~/.gemini/config/skills/`); checks live in `agy-bridge doctor` / `setup`.
