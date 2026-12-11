# Contributing to `agy-gemini-bridge`

Contributions, bug reports, and new coding-agent host integrations are very welcome.

## Design Principles

1. **Zero Runtime Dependencies**: Keep core Python (`3.8+`) and Node.js plugin code 100% standard-library only so one-line installs stay instant and reliable everywhere.
2. **Evidence Over Guesswork**: Include a minimal reproduction or real benchmark before/after for performance or routing changes.
3. **Clean Multi-Host Hygiene**: Every host integration in `dx_ops.py` must be idempotent, create a `.bak.pre-agy-bridge` backup before modifying user configs, support `--dry-run`, fall back cleanly when Windows lacks symlink privileges, and uninstall cleanly without touching unrelated user settings.

## Local Development & Verification

```bash
# 1. Run all 11 structural & public-repo hygiene invariants (required)
python3 bridge_lint.py --repo .

# 2. Check installer shell portability
bash -n install.sh

# 3. Run targeted test suites (use AGY_BRIDGE_NO_LAUNCH=1 offline)
AGY_BRIDGE_NO_LAUNCH=1 pytest -q \
  test_dx_ops.py \
  test_guard_ops.py \
  tests/test_wave10_*.py \
  tests/test_wave11_*.py \
  tests/test_wave12_*.py \
  tests/test_wave13_*.py
```

## Public Repo Hygiene Rules (`bridge_lint.py`)

Before opening a PR, verify `python3 bridge_lint.py --repo .` passes `11/11` checks:
- No personal host paths or private LAN IPs in tracked files.
- No emojis in code or documentation; keep English files ASCII-clean (localized docs live in `README.zh-CN.md`).
- Keep `MCP_TOOL_CAP <= 8` and resident `plugins/agy-gemini-bridge/rules/AGENTS.md <= 1,500 B`.
- No Python statement-separator semicolons.

## Adding a New Coding-Agent Host

1. Add detection and idempotent wire/unwire logic in `dx_ops.py` (reuse `_sync_dir_link` and `_mcp_server_entry` where possible).
2. Register the host in `ALL_SUPPORTED_HOSTS`, `_check_multi_host_integrations`, and `_HOST_ACTIVATION_HINTS`.
3. Add isolated-`$HOME` install + idempotency + `--uninstall` tests under `tests/`.
