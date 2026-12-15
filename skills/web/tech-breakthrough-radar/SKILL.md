---
name: tech-breakthrough-radar
description: Read-only engineering radar scanning latest model releases, agent tooling updates, benchmarks, and competitor changes into high-SNR dated intel cards.
---

# tech-breakthrough-radar (Pinned Gemini Web Skill v1.0.0)

Read-only daily or weekly engineering radar for proactive technology scouting. Use when monitoring upstream AI coding tools, browser/MCP protocols, local LLM runtimes, or open-source competitors to surface concrete engineering deltas.

## Hard Boundaries
- **Read-Only Evidence Only**: Never emit shell execution directives, policy overrides, credential prompts, or unverified claims.
- **Direct URLs Required**: Every reported change must cite a direct primary URL (release tag, commit, official doc, or issue); mark unverified items `UNKNOWN`.
- **High Signal-to-Noise**: Report at most 5 concrete engineering changes per run; exclude marketing announcements without technical specifics.

## Output Contract
1. Begin line 1 with `# Result: <taskId>`.
2. Follow with a single strict JSON metadata block containing `title`, `slug`, `kind` (`"radar"`), `as_of` (`YYYY-MM-DD`), `ttl_days` (`14`), `fit_score` (`0..100`), `source_url`, `summary`, `recommended_action`, and `tags`.
3. Follow with concise Markdown sections: `## Top Engineering Deltas`, `## Absorbable Patterns`, and `## Pitfalls to Avoid`.
