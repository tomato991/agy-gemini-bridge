---
name: bridge-usage
description: >-
  Display AGY-Gemini Bridge usage telemetry inside AGY CLI (invocations,
  Bridge tokens, direct 1x input offloaded, official AGY analytics snapshot,
  latency percentiles, and guard funnel).
---

# `/bridge-usage` — Bridge Telemetry (v3.2.0)

Call `mcp_agy-gemini-bridge_bridge_usage`:
- Default: `days=14`, `format="summary"`.
- Map `today` -> `today=true`; day counts (`30`, `all`) -> `days` (`0` for all-time).
- Map `json` -> `format="json"`; smoke audit -> `include_synthetic=true`; optional `model`/`channel`.

Report returned telemetry verbatim without inventing numbers.
