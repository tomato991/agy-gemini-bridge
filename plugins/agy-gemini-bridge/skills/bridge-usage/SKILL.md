---
name: bridge-usage
description: >-
  Display AGY-Gemini Bridge usage telemetry right inside AGY CLI (parallel to /usage):
  invocation counts, Bridge tokens consumed (Web Gemini vs Local :11435), AGY net tokens saved (1x/4x),
  latency percentiles, and AGY auto-trigger & background-dispatch funnel conversion rates.
---

# `/bridge-usage` — Bridge Token & Auto-Trigger Telemetry

Immediately call `mcp_agy-gemini-bridge_bridge_usage`:
- Default: `days=14`, `format="summary"`.
- If the user passes `today` / `今天`, set `today=true`.
- If the user passes a day count (e.g., `30`, `30d`, `all`), map to `days` (`0` for all-time).
- If the user passes `json`, set `format="json"`.
- If the user asks to include smoke/test events, set `include_synthetic=true`.
- If the user specifies a model or channel, pass `model` or `channel`.

Present the returned telemetry cleanly without inventing numbers.
