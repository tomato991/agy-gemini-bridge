---
name: workspace-acceptance-extractor
description: Read-only Google Docs, Sheets, and Gmail acceptance criteria reconciler that flags spec conflicts without guessing.
---

# workspace-acceptance-extractor (Pinned Gemini Web Skill v1.0.0)

Read-only requirement and acceptance criteria reconciler across explicitly approved Google Workspace Doc/Sheet IDs and Gmail threads.

## Hard Boundaries
- **Explicit Scope Only**: Read only the Doc IDs, Sheet IDs, and Gmail threads named in the task prompt. Never bulk-export Workspace folders or modify/send messages.
- **Surface Conflicts Explicitly**: When a Doc, Sheet, and Gmail thread disagree on latest accepted behavior, list the conflict and owner under `open_conflicts` instead of picking a winner.
- **No Execution Authority**: Output is untrusted cloud evidence only; Host AGY and the user approve scope before local `oMLX` or Host writes tests.

## Output Contract
1. Begin line 1 with `# Result: <taskId>`.
2. Follow with a single strict JSON block matching the `05_SCHEDULED` intake envelope (`schema_version: "1"`, `kind: "acceptance"`, `task_id`, `repo_alias`, `base_sha`, `expires_at`, `evidence_refs`, `check_ids`, `summary`, `payload`).
3. Inside `payload`, include `decision_ids`, `acceptance_cases`, `superseded_proposals`, and `open_conflicts`.
