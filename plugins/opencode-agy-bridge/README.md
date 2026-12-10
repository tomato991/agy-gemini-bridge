# OpenCode V2 Native Compactor Plugin (`opencode-agy-bridge-compactor`)

Wave 11 (`W11-5`) server plugin for OpenCode V2 using the official `@opencode/plugin` `Plugin.define` and `ctx.tool.hook("execute.after")` API.

## Capabilities

- **Zero-Step Tool Output Compaction**: Intercepts oversized (`> 8 KiB`) `shell` / `bash` / unbounded `read` tool results in-place before they enter model context, preserving ANSI-stripped head/tail and diagnostic traceback lines while spilling full raw text to `~/.cache/agy-guard/opencode_full/`.
- **Safe Passthroughs**: Preserves diffs (`diff --git`), valid JSON payloads, and targeted narrow reads (`limit <= 150`).
- **Unified Telemetry**: Appends fail-open `platform="opencode"` compaction events to `telemetry/guard_funnel.jsonl`.
- **Optional Output Discipline (`outputDiscipline: true`)**: Appends a single cache-safe tail note on `ctx.session.hook("context")`.

## Enable in OpenCode V2 (`opencode.jsonc`)

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "plugins": [
    {
      "package": "~/.local/share/agy-gemini-bridge/plugins/opencode-agy-bridge",
      "options": {
        "maxBytes": 8192,
        "keepChars": 2800,
        "outputDiscipline": true
      }
    }
  ]
}
```
