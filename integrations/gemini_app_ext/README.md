# gemini_app_ext

Standalone macOS Accessibility (AX) companion CLI for `com.google.GeminiMacOS`
(`/Applications/Gemini.app`) plus a minimal read-only stdio MCP server and the
120-entry capability registry (`capabilities.json`). It complements the vendored
`integrations/geminidock` helper without modifying any vendored file.

For the full threat model, five-layer matrix, live-verification ledger, and phased
plan, read [docs/GEMINI_APP_INTEGRATION_ROADMAP.md](../../docs/GEMINI_APP_INTEGRATION_ROADMAP.md).

## Design Boundaries

- Never calls `activate` on `Gemini.app`. (Bridge URL commands `open-view` and `open-conv` use `open -g` and still activate Gemini.app about 2s later, so they require `--allow-focus`.)
- Zero network calls, zero Cookie or Keychain access, and zero conversation body dumps in probe commands.
- Never automates `codeModeSwitcherButton`, `mic_button`, `stc_button`, or screen share controls.
- Fails closed on untrusted AX state, locked screen, unsafe prompt files (`O_NOFOLLOW`, regular file, single link, max 2 MiB), focus drift, or unverified send/output states with zero auto-retry.
- Refuses to overwrite an existing composer draft and refuses to fall back to regular Ask mode when temporary chat fails to activate.
- Companion actions and registry entries are promoted only on real live receipts; unit stubs and static metadata never count as live verification.

## Build

```bash
swiftc -O -warnings-as-errors -framework Cocoa -framework ApplicationServices \
  integrations/gemini_app_ext/gemini_app_controls.swift \
  -o "$HOME/.agy-bridge/gemini-app/bin/gemini-app-controls"
```

## Companion Subcommands (JSON on stdout)

- `mode-status`: reports AX trust, Gemini running state, `observed_mode` (`ask`, `assign`, `agent_home`, or `unknown`), model label, composer placeholder, temp/mini chat availability, frontmost app, and screen lock state. Active temporary chat is reported as `ask` (temp button help/placeholder detection). `agent_home` is detected read-only when neither Ask nor Assign toggle is active, no temp chat is active, and either `agent_gemini_takeover_cta` exists outside the sidebar or the content-pane composer help mentions `@` / connected apps.
- `sidebar-list`: returns sidebar nav buttons, notebooks, conversations (id, desc, pinned, ready), and the active task filter label.
- `sidebar-filter [status|all|needs-attention]` (default `status`): reads the `sidebar.taskFilterMenu` button label. `status` returns `filter_label` without opening the menu. `all` and `needs-attention` are no-ops (`changed: false`) if already selected; otherwise they open the filter menu, find the matching `AXMenuItem` (English or localized label/description), press it, and verify the label changed within 1s. On missing item or failed press it cancels the menu (`AXCancel`, or Esc only if Gemini.app is frontmost and the menu is still open) before failing. Python wrapper `filter_gemini_app_sidebar` runs `status` without the UI lease and mutating filters under `ax_ui.lock`.
- `sidebar-toggle`: presses the `sidebar_toggle` AX button and reports `sidebar_before`, `sidebar_after`, and `changed` (polls up to 0.8s for a visibility change). Python wrapper `toggle_gemini_app_sidebar` runs it under `ax_ui.lock`.
- `model-read`: returns the cleaned active model label from `tab_stop_model_selector`.
- `model-next`: advances the model via the AX menu bar (`Next Model`) with fallback to `tab_stop_model_selector`, then reports `before_label`, `after_label`, and `changed`.
- `model-prev`: steps to the previous model via the AX menu bar (`Previous Model` / menu command char `[`) with **no selector fallback**, reporting `before_label`, `after_label`, and `changed`. Python `get_or_cycle_gemini_app_model(prev_model=True)` exposes it as `models --prev`.
- `view-probe --view <library|images|videos|scheduled|custom|agent|new-chat> [--restore]`: switches to the requested view and returns up to 120 shallow structural controls (zero conversation prose), optionally restoring the prior selection.
- `chat-send --prompt-file <path> [--temp-chat] [--timeout <sec>]`:
  - Prompt file checks: `O_NOFOLLOW`, regular file, single link (`st_nlink == 1`), size `1..=2 MiB`.
  - Mode guard: requires observed `ask` mode (temp chat is recognized as `ask`; other non-`ask` modes such as `assign` or `agent_home` fail with `ask_mode_not_active` after attempting the Ask button, never falling back to `assign`).
  - Temp-chat guard: when `--temp-chat` is set and temp chat is not already active, presses `tempChat_button` and requires temp-chat evidence within 1.2s. If activation fails, restores regular mode and fails with `temp_chat_not_activated` -- never sends into regular chat. Also re-checks `isTempChatActive` immediately before send.
  - Draft guard (`checkComposerEmptyForSend`): reads `AXValue` before writing. Non-empty composer returns `failed` / `composer_has_draft`; unreadable value returns `composer_value_unreadable`. Existing user drafts are never overwritten. After setting `AXValue`, it verifies readback matches the prompt.
  - Focus guard: fails with `focus_changed` if the frontmost app changes before input, before send, or during reply observation (records `front_before` / `front_after`).
  - Temp restore: restores regular Ask mode (pressing `tempChat_button` again, with a new-chat fallback if still active) on pre-send aborts and after the post-send generation wait. On `maybe_sent` (`send_trigger_unconfirmed` or `send_not_confirmed`), it stops immediately with zero retry and leaves uncertain state untouched rather than toggling mode after a possible send.
  - `status` values: `ok`, `output_unverified`, `focus_changed`, `maybe_sent`, or `failed`.

## Native Media and Agent Commands (`agy-bridge gemini-app`)

These commands drive `Gemini.app` natively through AX. They are separate from `gflow-cli` and never fall back to it implicitly.

| Command | Purpose |
| --- | --- |
| `agy-bridge gemini-app image --brief FILE [--submit] [--allow-focus]` | Native image generation from a brief file; inspect/dry-run by default, generate only with `--submit`. |
| `agy-bridge gemini-app video --brief FILE --format video\|gif --aspect 16:9\|9:16 [--submit] [--allow-focus]` | Native Videos flow with explicit format (`video` or `gif`) and aspect (`16:9` or `9:16`); dry-run unless `--submit`. |
| `agy-bridge gemini-app agent --brief FILE --project DIR --mode readonly [--connector NAME ...] [--submit] [--allow-focus]` | Native Agent task in `readonly` mode over `--project DIR`, optionally restricted to explicit `--connector` allowlist entries; dry-run unless `--submit`. |
| `agy-bridge gemini-app agent-status --task-id ID --json` | Read-only status lookup for an existing agent task ID as JSON. |

Safety, silent-operation, and honesty guarantees:

- **Dry-run by default:** `--submit` is required to generate or send anything. `--allow-focus` (OFF by default) is separately required for keyboard fallback when a button is absent or menu dismissal needs Escape.
- **Silent Background Mode (default `--allow-focus` OFF):** all navigation, status reads, dry-runs, and submits where `send_button` is exposed run strictly via `AXUIElement` without activating `Gemini.app` or posting `CGEvent` keys. Honest macOS limits:
  - `Videos` aspect/format `AXMenu` popovers may briefly appear over Gemini's own window. Put Gemini on a separate Space or behind your work window; do **not** minimize it to the Dock.
  - Keyboard Return/Escape fallbacks refuse loudly (`not_submittable` / `open_menu_blocking`) unless `--allow-focus` is explicitly passed.
  - For fully headless image/video generation, invoke `gflow-cli` explicitly (zero implicit fallback).
- **Zero cross-backend fallback:** native `Gemini.app` media commands never fall back to `gflow-cli` (the separate 4K/layers/Veo path), and `gflow-cli` paths never silently switch to native `Gemini.app`.
- **Receipt states and no auto-retry:** receipts report `DRY_RUN`, `SUBMITTED`, `RENDERED`, `EXPORTED`, `MAYBE_SENT`, `FAILED`, `BLOCKED`, or `UNKNOWN`, always with `auto_retried: false`. `local_artifact_path` stays `null` until a downloaded file has actually been read and its SHA-256 verified; uncertain sends are never blindly retried.
- **Window and menu hardening:** only `AXStandardWindow` windows are accepted, blocking modal dialogs fail closed, and menu actions require an `openMenus == 0` gate. Navigation uses composer-based signatures and tolerates SwiftUI `-25205`/`-25200` AX errors only after verifying arrival at the target view.
- **Agent mention and mount guards:** prompts containing `@` or full-width `＠` (checked after NFKC normalization) are rejected unless covered by an explicit `--connector` allowlist. The fail-closed `@` guard currently also rejects email-like strings (e.g. `user@domain.com`) when no `--connector` allowlist is passed (PR #101 follow-up). Project context is placed in a `0700`/`0400` read-only sanitized snapshot inside the connected `mounts/` directory, which is **not** an OS sandbox: `Gemini.app` retains access to folders granted in Settings. `agent` execution requires explicit `--submit` opt-in with `airgap` fail-closed (enabled `airgap` blocks execution). Receipts are locked (`0600`), written atomically, and correlated by nonce.
- **Agent helper prerequisites:** `agent --submit` requires both `build-ext-helper` and `build-helper` (the latter verifies `mounts_folder_mode` before submitting).
- **Verification honesty:** there is no global version promotion: `TESTED_GEMINI_APP_VERSIONS` remains `("1.153.4",)` and `capabilities.json` stays unchanged. Per-feature live evidence on `Gemini.app` `1.159.5.1849`:
  - `image --submit`: reached `SUBMITTED` (not `RENDERED` or `EXPORTED`).
  - `video --format gif --aspect 16:9 --submit`: reached `RENDERED` (`local_artifact_path: null`).
  - `video --format video --submit`: experimental / dry-run verified only (not yet live-submitted).
  - `agent --submit`: reached `SUBMITTED` (`nonce_found: false`; unverified `rendered` is downgraded to `SUBMITTED` with `code: unverified_task_identity`).
  - `before/after` `frontmost` samples do **not** prove zero transient focus changes.
  - `capabilities.json` entries are promoted only after live verification with receipts. Nothing here claims unverified live results or "unlimited" quotas.

## Read-Only Stdio MCP Server (`gemini_readonly_mcp.py`)

Pure Python 3.8+ stdlib, newline-delimited JSON-RPC 2.0 (MCP `2024-11-05`). Run it isolated with `python3 -I -B integrations/gemini_app_ext/gemini_readonly_mcp.py`.

Protocol behavior:

- `initialize` returns protocol `2024-11-05` and `serverInfo` (`agy-public-readonly`, `0.1.0`); `notifications/initialized` is accepted as a notification; `ping` JSON-RPC method returns `{}` (works before or after initialization); `tools/list` and `tools/call` require prior `initialize` (`-32002` otherwise).
- Strict JSON parsing rejects duplicate object keys and `NaN`/`Infinity`; non-object or invalid requests get JSON-RPC errors; notifications never produce responses.
- Hard bounds: `MAX_LINE_BYTES = 65536` (oversized stdin lines emit one `-32600` error and exit `2`), `capabilities.json` read capped at 512 KiB, and no socket, subprocess/shell, or outbound network code.

Exactly 3 read-only tools:

1. `ping`: liveness tool (no arguments) returning `{"ok": true, "server": "agy-public-readonly", "version": "0.1.0"}`. Distinct from the JSON-RPC `ping` method above; both are supported.
2. `get_capabilities`: bounded filter over sibling `capabilities.json` (read with `O_NOFOLLOW`/`O_NONBLOCK`, regular-file and single-link checks, max 512 KiB). Accepts optional `layer` (integer 1..5), `status` (one of the 6 registry statuses), and `query` (string, max 64 chars). Returns at most **50** items (`capped_at: 50`) with only `id`, `layer`, `kind`, `risk`, `status`, and `owner`.
3. `read_public_receipt`: reads `<receipt_id>.json` only from `~/.agy-bridge/gemini-app/public_receipts/` (no arbitrary paths). `receipt_id` must match `^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$`. Directory must be owned by the current UID and opened with `O_DIRECTORY | O_NOFOLLOW`; file is opened with `O_NOFOLLOW` (`dir_fd` where supported) and must be a regular file, single-link, owned by current UID, mode `0400` or `0600`, and `<= 32 KiB` (32,768 bytes). Returns only allowlisted scalar fields (`receipt_id`, `status`, `metric`, `value`, `count`, `elapsed_sec`, `timestamp`, `sha256`, `model_label`); strings over 128 chars or containing `://` or a leading `/` are dropped.

### Manual Registration (Human Only)

Generate the exact command and arguments from Python:

```bash
agy-bridge gemini-app mcp registration-guide
```

The guide returns `allow_full_file_access: false` and `approval: "HUMAN_REQUIRED"`. Register manually in **Gemini.app -> Settings -> Connected Apps** with `AllowFullFileAccess: false` and an empty environment. **Abort and leave the server unregistered (pilot `BLOCKED` / `GUI_CONFIRM_REQUIRED`) if Gemini.app's UI forces `AllowFullFileAccess` to `true`.** Even with full file access disabled, tool outputs returned into a conversation are processed by Google's cloud model.

## Honesty Caveats and Verification Status

- `capabilities.json` has **120** entries with exact status counts: **21 `LIVE_VERIFIED`**, **38 `SCHEMA_ONLY`**, **42 `GUI_CONFIRM_REQUIRED`**, **6 `DELEGATED`**, **8 `BLOCKED`**, and **5 `UNKNOWN`**. Only 21 are live-verified today; the other 99 are not.
- `mode-status` `agent_home` detection, `sidebar-filter`, `model-prev`, and `sidebar-toggle` are implemented in Swift and wired through Python with stub-based unit coverage, but their live UI receipts are still pending. They must not be claimed as live-verified until promoted with receipts.
- Also still unpromoted live: `url.open_conv` / `open-conv` (`SCHEMA_ONLY`) and end-to-end `task --preset code-review` (even though `ui.task.run` and four individual read tools are `LIVE_VERIFIED`). Four other URL views (`students`, `your_day`, `needsattention`, `vega`) remain `SCHEMA_ONLY` after showing no UI change.
- Live probes were captured on `Gemini.app 1.159.5.1849`, while `TESTED_GEMINI_APP_VERSIONS` in `gemini_app_backend.py` intentionally remains `("1.153.4",)` pending Step 5 frontmost observation (resolution of the Step 5 frontmost-app observation anomaly after an `AXMenu` flake). Callers therefore see `version_tested: false` truthfully on `Gemini.app 1.159.5.1849` at this baseline; this is intentional version gating, not a probe failure.
- Presets are prompt-level intent guidance (`[Preset: ... Requested tools: ...]`), not hard tool sandboxes. `GUI_CONFIRM_REQUIRED` tools still prompt for human confirmation inside Gemini.app.
- `gemini_readonly_mcp.py` has passed local stdio and unit tests but has **not** been registered in `Settings > Connected Apps` yet; `mcp.inbound.pilot` remains `GUI_CONFIRM_REQUIRED`.
- Task Mode relies on vendored `gemini-app-run`, which can send upstream auto-continue prompts and redispatches. PR #97 Option A discloses retry counters (`continue_count`, `redispatch_count`, `quality_followups`, `auto_retried`, `retry_status`, `upstream_retry_policy`) and `--require-single-dispatch` fails closed with `single_dispatch_unavailable`; PR-3 Option B (single-dispatch wrapper) is planned, not implemented at `d7f2a4d`.
