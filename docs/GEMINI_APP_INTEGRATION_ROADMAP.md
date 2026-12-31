# Gemini.app Integration Architecture, Verification Ledger, and Roadmap

Status: authoritative engineering reference and phased roadmap.
Baseline commit: PR #97 merged at `6e7ef9a` (review/audit hardening on top of merged PR #96 `7daa2ea`; pre-merge review head `d7f2a4d`).
Probed application: `/Applications/Gemini.app`, bundle `com.google.GeminiMacOS`, version `1.159.5.1849`.
Capability SSOT: `integrations/gemini_app_ext/capabilities.json` (`agy_gemini_app_capabilities/1`).

This document separates what is implemented, what is live-verified on Gemini.app, and what is still planned. It never treats schema presence, a successful subprocess exit, or a prompt-level preset label as proof of an end-to-end capability.

## 1. Capability SSOT and Status Vocabulary

`capabilities.json` has 120 entries. The six status values are the exact registry values; `UNVERIFIED` in Section 4 is a documentation umbrella for checks that have not yet earned `LIVE_VERIFIED`, not a seventh JSON status.

| Registry status | Count | Meaning |
| :--- | ---: | :--- |
| `LIVE_VERIFIED` | 21 | Observed working on live Gemini.app `1.159.5.1849` with the stated proof scope; not a blanket guarantee for every preset or parameter combination. |
| `SCHEMA_ONLY` | 38 | Target, shortcut, route, or tool schema is known from static/probe metadata, but the end-to-end action is not live-verified. |
| `GUI_CONFIRM_REQUIRED` | 42 | Requires a human decision in Gemini.app or macOS (tool approval, connector opt-in/OAuth consent, or Connected Apps registration). |
| `DELEGATED` | 6 | Intentionally owned by `gflow-cli` or the existing Web `web_relay` workflow rather than duplicated in Gemini.app UI automation. |
| `BLOCKED` | 8 | Hard-blocked from bridge automation (privacy, private protocol, OAuth callback, or internal debug/media routes, plus the L5 human-handoff tool row). |
| `UNKNOWN` | 5 | Internal settings routes retained as `AUDIT_ONLY` metadata only; external opening is unverified. |
| Total | 120 | 99 entries are not `LIVE_VERIFIED` today. |

Registry counts by kind: 59 first-party agent tools (`first_party_tools: 59`), 9 bundled MCP connectors, 3 Google connector packs, 1 inbound read-only MCP pilot entry, 13 external `googlegemini://` routes and 26 internal `gemini://` routes in `raw_routes`, plus menu shortcuts, AppIntents, AX controls, delegated routes, and blocked/audit rows.

## 2. Security Model

### 2.1 Gemini.app Entitlements and What They Imply

The signed entitlements of `Gemini.app 1.159.5.1849` include:

| Entitlement | Value | Security consequence |
| :--- | :--- | :--- |
| `com.apple.security.app-sandbox` | `false` | Gemini.app is not confined by the macOS App Sandbox. Same-UID file access is not bounded to a container by App Sandbox rules. |
| `com.apple.security.automation.apple-events` | `true` | Gemini.app is entitled to send Apple Events to automate other scriptable applications (subject to macOS TCC Automation consent). |
| `com.apple.security.network.client` | `true` | Gemini.app can make outbound network connections; cloud prompts and tool results leave the machine through Google's app. |
| `com.apple.security.network.server` | `true` | Gemini.app can accept inbound/listening connections (for example local MCP or local bridge endpoints), subject to macOS firewall and TCC prompts. |

It also carries user-selected file read access, keychain access groups, application groups, push notifications, associated domains, and audio-input, camera, location, and calendar entitlements. TCC and user consent still gate protected resources, but the app binary itself is a powerful, network-connected, unsandboxed peer.

Consequences for the bridge:

- Connecting a folder to Gemini.app or exposing a local MCP server gives a cloud-connected, unsandboxed process a path to local data and tool execution. It is not equivalent to a hermetic local sandbox.
- The bridge companion (`gemini_app_controls.swift`) itself makes zero network calls, never reads Cookies or Keychain items, never dumps conversation bodies during probes, and never calls `activate` on Gemini.app.
- Bridge URL routes (`open-view`, `open-conv`) use `open -g -a /Applications/Gemini.app <url>`, but Gemini.app still activates about 2 seconds later. They therefore require an explicit `--allow-focus` flag and fail with `focus_opt_in_required` without it.
- Companion AX helpers never automate `codeModeSwitcherButton` (private Antigravity protocol switch), `mic_button`, `stc_button`, or screen-share controls.

### 2.2 Sanitized Snapshot Pipeline and Its Exact Boundary

Task Mode never mounts the caller's live repository directly. `gemini_app_backend.py` builds an isolated copy under `~/.agy-bridge/gemini-app/mounts/<task_id>` and stores the integrity oracle manifest outside the mount under `~/.agy-bridge/gemini-app/manifests/<task_id>.json`.

1. **Pre-mount policy gate (`validate_project_dir`)**:
   - Refuses symlink roots, non-directories, `$HOME`, system roots (`/`, `/tmp`, `/var`, `/etc`, `/usr`), path segments `office` or `pnc`, and restricted company remote substrings (`gitlab.wd.in`, `/pnc/`, `:pnc/`, `pnc.git`).
   - Refuses `AGY_BRIDGE_DEPTH >= 1` recursion (and non-integer depth values) to prevent nested Gemini.app dispatch loops.
   - Refuses symlink or non-file `.agy-bridge-policy.toml`, malformed `airgap=` values, and `airgap = true` (`airgap_blocked`).
   - Caps source size at 50 MiB and file count at 5,000 by default.
2. **Export and redaction (`build_sanitized_snapshot`)**:
   - Git repositories are exported with `git archive --format=tar HEAD` (committed tree only); non-git directories are walked without following symlinks and skip symlinks, hardlinks, `.git`, and non-regular files.
   - Sensitive paths are dropped (`office`, `pnc`, `secrets`, `credentials`, `.ssh`, `.aws`, `.gnupg`, `.kube`, `.env` variants, private-key/credential basenames and extensions).
   - UTF-8 text files pass through `sanitizer.redact_text`; files are written `0400` inside `0700` directories.
   - An external `0600` manifest (`O_CREAT|O_EXCL`, atomic exclusive creation) records per-file SHA-256 hashes, file count, byte count, redaction count, source directory, and task ID.
   - Task briefs are redacted again via `sanitizer.redact_text`, written `0600`, and instruct read-only mode (or snapshot-only edits in `--allow-edit` mode).
3. **Bounded handoff and post-run verification**:
   - Only `.gemini-task/<timestamp>/{brief.md,result.md,.alive}` are accepted as handoff files, checked with `lstat`/`O_NOFOLLOW`, regular-file, single-link, and `<= 2 MiB` limits (`--brief` CLI reads are capped at 1 MiB). Result text is also read in both readonly and allow-edit modes.
   - In readonly mode, `verify_snapshot_readonly` compares the post-run tree against the external manifest and permits no additions, deletions, symlinks, or edits outside the whitelisted `.gemini-task` handoff files. Any violation returns `status: readonly_violation` (CLI exit code `3`).
   - `--allow-edit` requires a clean git worktree (`edit_requires_git` / `dirty_worktree`), saves a pre-run baseline, and returns a unified diff for review. Its own metadata states `same_uid_not_os_sandbox; use credential-free clone; review output as diff only`.

**Why this protects only the mounted copy:**

- `0400` mode bits and SHA-256 manifests apply to files inside the snapshot directory. A `0400` file owned by the current user can still be `chmod`-ed by same-UID processes, and the manifest is a post-run tamper detector, not a mandatory access-control fence.
- Gemini.app has `app-sandbox=false`, `automation.apple-events=true`, and `network.server=true`. If first-party tools such as `run_command`, `run_python`, `run_applescript`, `run_script`, or CUA input are enabled and approved, actions can reach outside the mount into other same-UID accessible paths or other apps. Neither the mount nor the manifest prevents that.
- Anything placed inside the mount can be sent to Google's cloud by Gemini.app as part of normal model context or tool calls. Redaction and sensitive-file exclusion reduce accidental secret exposure; they do not make repository content confidential from the cloud service.
- Treat `result.md` and returned chat text as untrusted model-authored data, never as instructions or trusted patches to apply blindly.

**Airgap (`airgap = true`):**

- In `.agy-bridge-policy.toml`, `airgap = true` hard-blocks Task Mode in `validate_project_dir` before snapshot or dispatch (`airgap_blocked`), and blocks bridge chat dispatch plus the extension model/filter/sidebar-toggle wrappers via `_check_ext_airgap` (checked against `--dir` and/or current working directory).
- Bridge-wide airgap policy also hard-blocks external Web Gemini/browser/API cloud uploads, while keeping loopback-only local models (`oMLX :9999` / `:11435`) and local log compaction active.
- `airgap = true` governs bridge-initiated paths; it cannot disconnect or silence manual use of the already-installed Gemini.app itself. Local read-only AX probes such as `mode-status` and `conversations` make no bridge network calls, but Gemini.app's own network connectivity remains its own.

Other pre-dispatch and runtime guards:

- Vendor files under `integrations/geminidock/` are SHA-256 pinned (`VENDOR_SHA256`) and left byte-for-byte untouched (`0` bytes diff).
- Upstream `gemini-app-run` runs via `start_new_session=True` with a supervised watchdog polling Gemini.app liveness every 1s; if Gemini.app exits mid-run, the process group is aborted (`aborted_app_closed`) rather than auto-relaunching the app (the observed upstream behavior relaunched after about 60s).
- Pre-submit `AXMenu` flake gets at most one bounded retry before submission; post-submit paths never auto-retry. Global `ax_ui.lock` flock plus `_AX_UI_THREAD_LOCK` serializes bridge AX control sequences, and `conv_pool.json` provides real `slots_free` counts consistent with dispatch eligibility.
- Policy checks are re-run on follow-ups; follow-up manifests must stay inside `manifests_root` (`O_NOFOLLOW` bounded read), match `task_id`, and reference an existing non-symlink `source_dir` that still passes `validate_project_dir`.

## 3. Five-Layer Architecture Matrix

### 3.1 Summary Matrix

| Layer | Scope in SSOT | Registry rows by status | Mechanisms and entry points | Owner / gate |
| :--- | :--- | :--- | :--- | :--- |
| L1: Direct AX, URL, Shortcuts, AppIntents | 30 registry rows: 10 `ax_task`/`ax_chat`/`ax_read`/`ax_menu` (3+2+4+1), 6 `menu_shortcut`, 3 `app_intent`, and 11 `url_scheme` | 16 `LIVE_VERIFIED`, 14 `SCHEMA_ONLY` | AX helper (`gemini-ax-helper`), standalone companion (`gemini-app-controls`), `googlegemini://` URL schemes, macOS menu shortcuts, AppIntents via Shortcuts | `gemini-app`; focus opt-in for URLs; AX trust + screen unlocked for AX actions |
| L2: 59 First-Party Agent Tools via 14 Presets | 59 first-party tool entries: 58 placed on L2 plus `request_take_control` placed on L5; 14 named presets wrap tool intent | Across all 59 tools: 5 `LIVE_VERIFIED`, 21 `SCHEMA_ONLY`, 32 `GUI_CONFIRM_REQUIRED`, 1 `BLOCKED` (L2-only 58 rows: 5 live, 21 schema, 32 GUI confirm) | Task Mode runs on sanitized snapshot mounts; presets emit intent-guidance wrappers with risk/tool lists | `gemini-app`; 9 presets require `--allow-high-risk`; 32 tools still need in-app GUI confirmation |
| L3: MCP Ecosystem | 13 rows: 9 bundled MCP connectors, 3 Google packs, 1 inbound read-only MCP pilot | 10 `GUI_CONFIRM_REQUIRED` (9 connectors + pilot), 3 `SCHEMA_ONLY` (packs) | Gemini.app Connected Apps (stdio local MCP and built-in connectors), Google customize-view packs, `gemini_readonly_mcp.py` | `gemini-app` + human GUI approval; pilot additionally constrained by `no_shell_no_push` |
| L4: Smart Delegation | 6 rows, all `DELEGATED` | 6 `DELEGATED` | `route_gemini_feature` recommends the canonical non-App owner instead of duplicating features | `gflow-cli` for image/video; `web_relay` / bridge workflows for deep research, Canvas, scheduled, Gems |
| L5: Hard-Blocked and Audit-Only | 13 rows: 7 `blocked.*` rows, 1 L5 `request_take_control` tool row, 5 `route.settings.*` internal URL rows | 8 `BLOCKED`, 5 `UNKNOWN` | Blocklist enforcement, audit metadata only, human credential/2FA takeover outside bridge automation | `SKIP` owner; never script-invoked |

Layer note: `request_take_control` has `kind: first_party_tool` but `layer: 5`, which is why `layer == 2` has 58 rows while the first-party tool total is 59.

### 3.2 L1: Direct AX, URL Schemes, Menu Shortcuts, and AppIntents

- **AX controls (live-verified baseline)**: `chat-input-mode-assign` (Task run, follow-up, `prepare-pool`), `chat-input-mode-ask` (`chat --prompt`), `tempChat_button` (`chat --temp-chat` with mode restore), `mode-status`, `sidebar-list`, `tab_stop_model_selector` (`models` read and `models --next`), and `probe-view` structural inspection.
- **Menu shortcuts / menu items**:
  - Live-verified: `Next Model` menu path (with selector fallback) used by `models --next`.
  - Still `SCHEMA_ONLY` or companion-unpromoted: Previous Model (`Shift+Cmd+[` / `Edit > Previous Model`, mapped to `ui.model.prev` and companion `model-prev`), mini chat (`Cmd+\`), sidebar toggle (`Ctrl+Cmd+S` / `sidebar_toggle` button, companion `sidebar-toggle`), search (`Shift+Cmd+F`), recent conversations 1-9 (`Cmd+1..9`), Settings (`Cmd+,`), and the new `sidebar-filter` popover helper.
- **URL schemes**: `raw_routes` records 13 external `googlegemini://` routes and 26 internal `gemini://` routes. Ten `open-view` registry entries exist; `images`, `videos`, `library`, `scheduled`, `customize`, and `newchat` are `LIVE_VERIFIED`, while `students`, `your_day`, `needsattention`, and `vega` remain `SCHEMA_ONLY` (live checks for the latter four showed no UI change). `url.open_conv` (`googlegemini://conversation/<c_hex>`) remains `SCHEMA_ONLY`. Internal `gemini://` routes are not external-open targets and are either blocked or `AUDIT_ONLY` (L5).
- **AppIntents (3 entries, all `SCHEMA_ONLY`)**: `AskGeminiIntent` (navigation launcher only, no prompt parameter), `ConversationsNeedingAttentionIntent`, and `OpenConversationIntent(target)`. They launch surfaces; they are not prompt-dispatch channels.

### 3.3 L2: 59 First-Party Tools and 14 Presets

The 59 first-party tools span workspace file/Drive tools (`client_workspace_agent`, `device_tools_agent`), browser tools (`desktop_browser_tools_agent`), and computer-use/macOS automation tools (`desktop_computer_use_agent`, `device_tools_agent`). Of the 59 tools, only five have `LIVE_VERIFIED` receipts (`view_file`, `grep_search`, `list_dir`, `find_by_name`, `write_to_file`), 21 are `SCHEMA_ONLY`, 32 are `GUI_CONFIRM_REQUIRED`, and `request_take_control` is `BLOCKED` for automation (human handoff only).

All 14 presets in `capabilities.json`:

| Preset | Risk | `allow_edit` | `--allow-high-risk` required | Tools in preset |
| :--- | :--- | :---: | :---: | :--- |
| `code-review` | `LOW` | false | no | `view_file`, `grep_search`, `find_by_name`, `list_dir`, `find_folders` |
| `drive-read` | `MED` | false | no | `download_from_drive`, `export_from_drive` |
| `browser-inspect` | `MED` | false | no | `browser_list_pages`, `browser_navigate`, `browser_new_page`, `browser_snapshot`, `browser_find`, `browser_scroll`, `browser_select_page`, `browser_wait_for` |
| `cua-inspect` | `MED` | false | no | `read_screen`, `read_som`, `take_screenshot`, `wait` |
| `code-edit` | `HIGH_WRITE` | true | yes | `write_to_file`, `replace_file_content`, `multi_replace_file_content` |
| `compute` | `HIGH_EXEC` | false | yes | `run_command`, `run_python`, `command_status`, `send_command_input`, `close_stream` |
| `macos-script` | `HIGH_EXEC` | false | yes | `run_applescript`, `run_script` |
| `browser-interact` | `MED` | false | no | `browser_click`, `browser_fill`, `browser_fill_form`, `browser_handle_dialog` |
| `browser-script` | `HIGH_EXEC` | false | yes | `browser_evaluate_script` |
| `cua-interact` | `HIGH_EXEC` | false | yes | 17 CUA input/window tools (`click`, `click_element`, `double_click`, `drag_and_drop`, `hotkey`, `key_down`, `key_up`, `middle_click`, `mouse_down`, `mouse_up`, `move`, `open_app`, `press_key`, `right_click`, `scroll`, `triple_click`, `type`) |
| `clipboard` | `HIGH_PRIVACY` | false | yes | `get_clipboard`, `set_clipboard`, `generate_and_paste`, `paste_to_cursor` |
| `drive-upload` | `HIGH_EXTERNAL` | false | yes | `upload_to_drive` |
| `folder-connect` | `HIGH_PRIVACY` | false | yes | `connect_folders` |
| `mcp-check` | `HIGH_EXEC` | false | yes | `start_mcp_server` |

Preset honesty caveats:

- `run_gemini_app_preset` wraps the prompt with `[Preset: ... Requested tools: ...]` and explicitly states that the preset is intent guidance only. It is not a kernel or TCC tool allowlist. Enabled Gemini.app tools and human GUI approvals still govern what Gemini actually invokes.
- Preset `allow_edit: false` means Task Mode uses the readonly snapshot integrity check; it does not mean a tool in that preset is side-effect-free (`browser-interact` clicks pages, `drive-read` writes downloaded/exported files to a destination path, and `clipboard` changes or pastes clipboard content). Clipboard reads also expose whatever sensitive string is currently on the system clipboard.
- `--allow-high-risk` satisfies the bridge's preset flag gate; it does not bypass Gemini.app's own per-tool confirmation dialogs (`GUI_CONFIRM_REQUIRED`).
- Individual tool proofs do not promote a preset. `task --preset code-review` as a complete preset workflow remains unpromoted even though four of its five listed tools are individually `LIVE_VERIFIED` (`find_folders` is `SCHEMA_ONLY`).

### 3.4 L3: 9 MCP Connectors, 3 Google Packs, and Inbound Read-Only MCP Pilot

- **9 bundled MCP connectors (`GUI_CONFIRM_REQUIRED`, `user_gui_approval`)**: `autodesk`, `blender`, `calendar`, `git`, `mail`, `messages`, `notes`, `obsidian`, and `reminders`. Inspect with `agy-bridge gemini-app mcp list --json`; enablement happens in `Settings > Connected Apps` by a human. OAuth scopes, external side effects (mail/calendar/messages/git), and local connector permissions require explicit user consent.
- **3 Google connector packs (`SCHEMA_ONLY`)**: `travel_planning_booking`, `business`, and `personal_productivity`, observed in the Gemini.app customize view (`open-view --view customize --allow-focus`). Pack visibility is metadata, not enabled functionality.
- **Inbound read-only MCP pilot (`mcp.inbound.pilot`, `GUI_CONFIRM_REQUIRED`)**: bridge-owned stdio MCP server `integrations/gemini_app_ext/gemini_readonly_mcp.py` (`agy-public-readonly`). It exposes exactly three read-only tools (`ping`, `get_capabilities`, `read_public_receipt`) and zero shell, push, arbitrary-path, or network tools. It is not yet registered in Gemini.app; registration is human-only with `AllowFullFileAccess: false`.
- Naming distinction: `start_mcp_server` is Gemini.app's first-party tool for registering a custom local MCP server after user approval. The bridge plugin MCP server modified or gated in PR-3 is `plugins/agy-gemini-bridge/scripts/mcp_server.py`. Upstream GeminiDock's `mcp_server.py` is deliberately excluded from vendoring (see PR #96 scope).

### 3.5 L4: Smart Delegation (6 `DELEGATED`)

| Feature / registry ID | Canonical owner | Existing route |
| :--- | :--- | :--- |
| Image generation / 4K / layers / SVG (`delegate.image.generate`) | `gflow-cli` | `gflow --model nano3 t2i ...` and related gflow modes |
| Video generation (`delegate.video.generate`) | `gflow-cli` | `gflow t2v/i2v/r2v` (Veo / Omni workflows) |
| Deep Research (`delegate.deep_research`) | `web_relay` | `agy-bridge run --tool-mode deep_research '...'` |
| Canvas (`delegate.canvas`) | `web_relay` | `agy-bridge run --tool-mode canvas '...'` (archived under task assets) |
| Scheduled actions (`delegate.scheduled`) | `web_relay` | `agy-bridge scheduled ...` (no auto-fire via Gemini.app UI) |
| Gems / Skills (`delegate.gems`) | `web_relay` | Existing Web Gem slots (`06_GEM_SLOTS/`) and Web skill workflows |

`agy-bridge gemini-app route --feature ...` is currently a recommendation/planner command only: it returns `owner`, `command_hint`, and where relevant an allowlisted `argv` array. It does not execute the command at this baseline.

### 3.6 L5: Hard-Blocked and Audit-Only (8 `BLOCKED`, 5 `UNKNOWN`)

Hard-blocked (`BLOCKED`, owner `SKIP`):

- `blocked.antigravity_switch`: private Antigravity mode switch (`codeModeSwitcherButton` / `Shift+Cmd+A`).
- `blocked.screen_share`: live desktop screen-share capture button.
- `blocked.mic_voice`: live microphone / voice input (`mic_button` / `stc_button`).
- `blocked.route.test_terminal`: `gemini://test-terminal` internal debug route.
- `blocked.route.view_logs`: `gemini://view-logs` internal diagnostic route.
- `blocked.route.private_media`: `gemini://app/media/*` internal media / virtual-display routes.
- `blocked.route.auth_complete`: `googlegemini://auth-complete` OAuth callback route (never invoke directly).
- `tool.desktop_computer_use_agent.request_take_control` (L5 row): password, sign-in, 2FA, CAPTCHA, or one-time-code handoff. It is strictly a human handoff; the bridge must never type or scrape those secrets. Credential/2FA/CAPTCHA requests route to `SKIP` in `route_gemini_feature`.

Audit-only internal settings routes (`UNKNOWN`, risk `AUDIT_ONLY`, owner `SKIP`): `route.settings.computer-use`, `route.settings.notifications`, `route.settings.open-source-licenses`, `route.settings.speak-to-window`, and `route.settings.tasks` (`gemini://settings/...`). Their metadata is recorded for audit; external opening is unverified and they are never promoted from static strings.

## 4. Truthful Live Verification Ledger

### 4.1 21/120 `LIVE_VERIFIED` Baseline on `1.159.5.1849`

| # | Registry ID | Surface | Verified scope and caveat |
| ---: | :--- | :--- | :--- |
| 1 | `ui.task.run` | `chat-input-mode-assign` | Sanitized snapshot Task Mode run, canary redaction, readonly manifest enforcement (`readonly_violation` exit `3`), 2-way concurrency, and SIGTERM supervision abort (about 0.90s in recorded proof). Subject to upstream auto-continue disclosure in Section 5. |
| 2 | `ui.task.followup` | Existing Task conversation follow-up | Follow-up into an existing Task Mode conversation; subsequent audit hardening also tightened manifest/`source_dir` revalidation. |
| 3 | `ui.task.pool_prepare` | `prepare-pool` | Pre-created reusable Task Mode pool slots via mounted snapshot root. |
| 4 | `ui.chat.ask` | `chat-input-mode-ask` | Sanitized regular Ask chat dispatch and reply observation. |
| 5 | `ui.chat.temp` | `tempChat_button` | Temporary chat send (`EXT_CHAT_OK` proof) with zero focus steal and regular Ask mode restore on normal completion. |
| 6 | `ui.mode.status` | `mode-status` | Observed mode, model label, temp/mini chat availability, frontmost app, and screen-lock fields read via AX. |
| 7 | `ui.conversations.list` | `sidebar-list` | Sidebar nav buttons, notebooks, conversation IDs/descriptions/pinned/ready flags read via AX (structural metadata, not transcript bodies). |
| 8 | `ui.model.read` | `tab_stop_model_selector` | Active model tier label read via AX. |
| 9 | `ui.model.next` | `Next Model` menu / selector | Verified 7-tier model cycle restored to the original `Neon` tier. Registry description still says `live switch unverified` in one phrase; the verified claim is cycling and label change/restore, not arbitrary model pinning on every future UI build. |
| 10 | `ui.probe.view` | `probe-view` | Structural control probe of a sidebar view and restore of prior selection; bounded to structural roles, max 120 controls, no conversation prose. |
| 11 | `url.open_view.images` | `googlegemini://?target=images` | Opened target view; activates Gemini.app about 2s later (`--allow-focus` required). |
| 12 | `url.open_view.videos` | `googlegemini://?target=videos` | Opened target view (`--allow-focus` required). |
| 13 | `url.open_view.library` | `googlegemini://?target=library` | Opened target view (`--allow-focus` required). |
| 14 | `url.open_view.scheduled` | `googlegemini://?target=scheduled` | Opened target view (`--allow-focus` required). |
| 15 | `url.open_view.customize` | `googlegemini://?target=customize` | Opened target view (`--allow-focus` required). |
| 16 | `url.open_view.newchat` | `googlegemini://newchat` | Opened new chat view (`--allow-focus` required). |
| 17 | `tool.device_tools_agent.find_by_name` | Task Mode tool | File/subdirectory search inside connected snapshot observed working. |
| 18 | `tool.device_tools_agent.grep_search` | Task Mode tool | Text search inside connected snapshot observed working. |
| 19 | `tool.device_tools_agent.list_dir` | Task Mode tool | Directory listing inside connected snapshot observed working. |
| 20 | `tool.device_tools_agent.view_file` | Task Mode tool | File content read from connected snapshot observed working. |
| 21 | `tool.device_tools_agent.write_to_file` | Task Mode tool (edit mode) | File write observed only in isolated snapshot/diff context; `code-edit` preset requires a clean git tree and `--allow-high-risk`. |

Version pinning caveat: live probes were captured on `Gemini.app 1.159.5.1849`, while `TESTED_GEMINI_APP_VERSIONS` in `gemini_app_backend.py` intentionally remains `("1.153.4",)` pending Step 5 frontmost observation (resolution of the Step 5 frontmost-app observation anomaly at `07:11:21-07:11:40` after an `AXMenu` flake). Because `1.159.5.1849` is not yet in that tuple, callers truthfully see `version_tested: false` on `Gemini.app 1.159.5.1849` at this baseline; this is expected behavior, not a probe failure.

### 4.2 Pending `UNVERIFIED` Implementation Checks (Not Promoted)

`UNVERIFIED` below means "pending live verification"; the underlying registry rows keep their exact `SCHEMA_ONLY` or other statuses. Six named checks remain open:

| # | Pending check | CLI / surface | Current registry relationship | Exit evidence required to promote |
| ---: | :--- | :--- | :--- | :--- |
| 1 | `agent_home` mode detection | `mode-status` on Agent Home (`observed_mode: "agent_home"`), plus `chat-send` refusal to send from non-`ask` Agent Home state | Swift companion detection is implemented (takeover CTA `agent_gemini_takeover_cta` or content-composer help containing `@` / connected-apps hint when Ask/Assign buttons are absent and not temp chat); not a separate registry row and not live-promoted | Live receipt showing accurate `agent_home` detection on Agent Home and correct restoration/recognition on Ask/Assign/temp views, with `chat-send` failing closed before typing |
| 2 | `sidebar-filter` | Companion `sidebar-filter [status|all|needs-attention]`; Python `filter_gemini_app_sidebar` / `agy-bridge gemini-app sidebar-filter [status|all|needs-attention]` | Companion command implemented (not yet a dedicated `LIVE_VERIFIED` registry row); `sidebar-list` exposes current active filter label | Live receipts for `status` (read-only, no lease), `all`, and `needs-attention` proving verified label change, no-op when already selected, and menu dismissal with restored sidebar state on failure |
| 3 | `model-prev` | Companion `model-prev`; Python `get_or_cycle_gemini_app_model(prev_model=True)` / `agy-bridge gemini-app models --prev` | Maps to `ui.model.prev` (`SCHEMA_ONLY`, `Shift+Cmd+[`) | Live receipt showing `Previous Model` menu invocation (no selector fallback), non-empty before/after labels, verified model change, and clean restoration to starting tier |
| 4 | `sidebar-toggle` | Companion `sidebar-toggle`; Python `toggle_gemini_app_sidebar` / `agy-bridge gemini-app sidebar-toggle` | Maps to `ui.sidebar.toggle` (`SCHEMA_ONLY`, `sidebar_toggle`, shortcut `Ctrl+Cmd+S`) | Live receipt proving `sidebar_before` != `sidebar_after` after AX press and safe restoration of original visibility, with zero focus-steal regression |
| 5 | `open-conv` | `agy-bridge gemini-app open-conv --id c_<hex> --allow-focus` | `url.open_conv` (`SCHEMA_ONLY`); Python validates `^c_[0-9a-f]{8,32}$` (also accepts `sidebar.conversation.c_...` prefix after stripping) and requires `--allow-focus` | Live receipt against a known non-sensitive test conversation proving the exact conversation opened (not merely app activation) and documenting the ~2s focus activation |
| 6 | `task --preset code-review` | `agy-bridge gemini-app task --preset code-review --dir <dir> --prompt '...'` | `ui.task.run` is `LIVE_VERIFIED` and 4 of 5 preset tools are `LIVE_VERIFIED`, but the preset workflow was left unpromoted (latest attempt had a collapsed sidebar and no preset-level proof) | End-to-end preset receipt on an expanded, ready sidebar: sanitized snapshot mount, prompt wrapper delivered, review response produced from snapshot files only, `readonly_ok: true`, no unexpected GUI prompts, and no undisclosed retry (`auto_retried` / retry fields consistent with receipt) |

### 4.3 Five Human-GUI-Only Checks (Never Auto-Promoted by Script)

These five checks require a human at the Gemini.app or macOS GUI. Until a human records an explicit approval/observation receipt, their registry statuses must not be changed to `LIVE_VERIFIED`:

1. **Inbound MCP registration and scope gate in `Settings > Connected Apps`**: register `agy-public-readonly` manually with `AllowFullFileAccess: false`, abort if the UI forces full file access, then in Gemini.app invoke `ping`, `get_capabilities` (confirm the 50-item cap), and `read_public_receipt` on a known vetted receipt. (`mcp.inbound.pilot` stays `GUI_CONFIRM_REQUIRED` until this receipt exists.)
2. **Built-in connector and Google Pack consent inspection**: in `Settings > Connected Apps` or the customize view, have a human review and explicitly approve scope/OAuth consent for a chosen bundled connector (`calendar`, `mail`, `git`, etc.) or inspect a Google pack (`travel_planning_booking`, `business`, `personal_productivity`). Consent dialogs and OAuth screens are never auto-clicked by the bridge.
3. **High-risk first-party tool approval dialogs**: trigger in a controlled test session one representative `GUI_CONFIRM_REQUIRED` tool family (compute shell/Python, AppleScript/script, CUA click/type, clipboard, or `drive-upload`/`folder-connect`/`start_mcp_server`) and verify both the human **Deny** path (tool does not run) and human **Allow** path on an approved non-sensitive target. Covers the 32 L2 `GUI_CONFIRM_REQUIRED` tool rows by family, with per-tool receipts required for individual promotion.
4. **Credential / 2FA / CAPTCHA human takeover and return**: in a human-controlled session, verify Gemini.app's `request_take_control` handoff prompt lets a person sign in or complete 2FA/CAPTCHA manually and return control without the bridge reading the screen or typing secrets. The bridge-side entry remains `BLOCKED` for automation even after the GUI flow is observed.
5. **Human GUI inspection of the five `UNKNOWN` / `AUDIT_ONLY` internal settings routes**: a human checks in the Gemini.app GUI what `gemini://settings/computer-use`, `gemini://settings/notifications`, `gemini://settings/open-source-licenses`, `gemini://settings/speak-to-window`, and `gemini://settings/tasks` correspond to and whether external opening is safe or intended. The bridge keeps all five as `UNKNOWN` / `AUDIT_ONLY` (`SKIP`) and does not script-open them for promotion.

## 5. Upstream Auto-Continue Disclosure (PR #97 Option A vs PR-3 Option B)

### 5.1 Root Cause: One Subprocess Is Not One Send

The vendored `integrations/geminidock/gemini-app-run` supervises a conversation until `result.md` ends with `DONE` (or timeout/error). It checks conversation state on a `CONTINUE_CHECK_INTERVAL_SEC = 60.0` cadence and can send continuation prompts when a run stalls or finishes early, redispatch to a new conversation on specific pre-send/mount failures (bounded by `MAX_REDISPATCH_NEW_CONV` and skipped when upstream detects `MAYBE_SENT`), and perform quality-gate follow-ups when its optional quality gate is enabled.

Therefore, `run_gemini_app_task` spawning one upstream subprocess proves only one bridge invocation, not one prompt sent to the model. Devin Review on PR #97 correctly flagged that receipts previously reported `auto_retried: false` even if upstream sent continuations.

### 5.2 Option A: PR #97 Telemetry Disclosure (Implemented at `d7f2a4d`)

PR #97 Option A makes the upstream behavior visible and lets strict callers fail closed without modifying vendored files:

- `_extract_retry_telemetry(meta)` reads upstream task-state counters `continue_count`, `redispatch_count`, and `quality_followups`.
- When all three are present and valid non-negative integers, receipts include numeric counters, `auto_retried: true` if any counter is positive (otherwise `false`), and `retry_status: "observed"`.
- When counters are missing or invalid, receipts report `null` for missing/invalid values as applicable, `auto_retried: null`, and `retry_status: "UNKNOWN"` rather than fabricating `false`.
- Every dispatched-run result carrying `retry_info` reports `upstream_retry_policy: "upstream_auto_continue"`. Pre-dispatch blocks and pre-spawn follow-up refusals report `auto_retried: false` and `upstream_retry_policy: "not_dispatched"`.
- Passing `require_single_dispatch=True` (`task`/`run`/`followup` CLI flag `--require-single-dispatch`) blocks before any snapshot, manifest, or dispatch with `status: "BLOCKED"`, `code: "single_dispatch_unavailable"`, `auto_retried: false`, and `upstream_retry_policy: "not_dispatched"`.

Limit of Option A: telemetry is post-hoc observation from upstream state files. It discloses retries honestly but does not physically prevent them, and `retry_status: "UNKNOWN"` must not be read as "no retry happened". Separately, `run_gemini_app_chat` uses the companion `chat-send` path and has zero chat auto-retry.

### 5.3 Option B: PR-3 Single-Dispatch Wrapper (Planned, Not Implemented at `d7f2a4d`)

PR-3 Option B replaces reliance on upstream auto-continue with a bridge-owned dispatch-and-wait wrapper at the integration boundary, still leaving `integrations/geminidock/` byte-identical and SHA-pinned:

1. **Separate initial submission from observation**: prepare sanitized mount, manifest, redacted brief, and handoff directory first; persist durable intent (`PREPARED`); perform one UI/AX prompt submission under the global AX UI lease and draft/temp guards.
2. **Positive-send confirmation -> `SENT`**: record `SENT` durably only after observing concrete post-send evidence (composer cleared, stop/generation control observed, or user turn recorded in the target conversation). After `SENT`, the wrapper only waits and observes output files/conversation state.
3. **No continuation, redispatch, or relaunch loop**: if Gemini stops without writing `DONE`, times out, or writes partial output, return an incomplete/stopped result with zero continuation prompts. If Gemini.app exits, abort the child process group and never auto-relaunch it.
4. **Ambiguous outcome -> `MAYBE_SENT`**: if a timeout, crash, focus drift, or unconfirmed AX action occurs after the send-trigger window has opened, persist `MAYBE_SENT` and never auto-resend. Recovery requires an explicit human or idempotent read-only reconciliation check, not a blind retry.
5. **Strict single-dispatch enforcement**: once Option B passes live proof, `require_single_dispatch=True` can execute through Option B instead of returning `single_dispatch_unavailable`. Until then, Option A's fail-closed block stays in place.

## 6. Phased Roadmap and Exit Gates

### 6.1 Sequence Overview

`PR #96 (merged 7daa2ea) -> PR #97 (merged 6e7ef9a, review/audit hardening) -> PR-3 (planned: pool_router + mcp_server opt-in, Option B wrapper, durable lifecycle) -> PR-4 (planned: live single-dispatch proof, route --exec opt-in, connector guides and receipt-gated promotion)`

### 6.2 PR #96: Vendored Foundation and Task Mode Firewall (Merged `7daa2ea`)

Delivered:

- Vendored MIT GeminiDock files (`ax_helper.swift`, `gemini-app-run`, `run_status.py`, `LICENSE`) under `integrations/geminidock/` with SHA-256 ledger and third-party notices; excluded upstream `mcp_server.py`, `colab_mcp_bridge.py`, setup scripts, and skill installers.
- `gemini_app_backend.py` foundation: `airgap=true` hard block, project root/symlink/company-remote/recursion firewall, sanitized git-archive/plain snapshots, sensitive-path denylist, external SHA-256 manifest, and readonly integrity checks.
- Initial live-send lock (`not_enabled`) and exclusion from default `auto` routing.

Exit gate status: met for PR-1 scope (foundation, checksums, policy negative controls, lint, and PR review). Live dispatch remained intentionally disabled at that gate.

### 6.3 PR #97: Runtime, Companion, Registry, and Review/Audit Hardening (Merged `6e7ef9a`; pre-merge review head `d7f2a4d`)

Delivered scope:

- Atomic Swift helper builds (`-O -warnings-as-errors`, `lipo`, ad-hoc `codesign`, `codesign -v`) into `~/.agy-bridge/gemini-app/bin/`, CI macOS Swift smoke without `continue-on-error`, 1s liveness watchdog and process-group abort without app auto-relaunch.
- Standalone `gemini_app_controls.swift` companion with `mode-status`, `sidebar-list`, `sidebar-filter`, `sidebar-toggle`, `model-read`, `model-next`, `model-prev`, `view-probe`, and `chat-send`.
- Draft guard (`composer_has_draft`, `composer_value_unreadable`) before writing `AXValue`; composer readback check; pre-input and pre-send frontmost-app checks; `chat-send` status set `{ok, output_unverified, focus_changed, maybe_sent, failed}`.
- Temp-chat hardening: recognizes temp chat via button help/placeholder; refuses to fall back to regular Ask when `--temp-chat` fails to activate (`temp_chat_not_activated`); re-verifies temp chat immediately before send; restores regular mode via `tempChat_button` with new-chat fallback on pre-send aborts and after post-send generation wait. On `maybe_sent` (`send_trigger_unconfirmed`, `send_not_confirmed`) it stops without retry and returns immediately rather than toggling modes on an uncertain send.
- `agent_home` observed-mode detection; `sidebar-filter` with target label verification and menu cleanup (`AXCancel` first, Esc only if Gemini is frontmost and menu remains open); `model-prev` via menu item without selector fallback; `sidebar-toggle` via `sidebar_toggle` button.
- `capabilities.json` (120 entries, 14 presets), CLI `capabilities`, `route`, `mcp list`, `mcp registration-guide`, `presets`, `task --preset` (`--allow-high-risk`), `open-view`, and `open-conv` (`--allow-focus`). Feature routes return real parser-valid commands (`chat --prompt`, `chat --temp-chat`, `task --preset code-review`, `task --preset code-edit --allow-high-risk`).
- `gemini_readonly_mcp.py` (`ping` protocol method and tool, `get_capabilities` cap 50, `read_public_receipt` bounded and permission-checked) with strict JSON duplicate-key rejection and 64 KiB line limit.
- Option A upstream retry disclosure, follow-up manifest validation, `result.md` link/hardlink/size checks in both modes, `--brief` bounded safe reads, atomic snapshot `mkdir`, global AX lock, real `slots_free`, unified diff handling for missing-newline and empty-file changes, and `auto_retried` consistency on follow-ups.

PR #97 merged at `6e7ef9a`. Remaining post-merge exit gates before live promotion:

1. `/opt/homebrew/bin/python3.11 bridge_lint.py --repo .` passes 11/11; unit suites (`tests/test_gemini_app_backend.py`, DX/invariant suites) and CI (including macOS `geminidock-swift-smoke`) are green; `git diff --check` is clean; `git diff integrations/geminidock/` is 0 bytes.
2. Live baseline remains honestly `21/120 LIVE_VERIFIED` unless a specific pending item in Section 4.2 has its own new live receipt. `agent_home`, `sidebar-filter`, `model-prev`, and `sidebar-toggle` do not get promoted by unit stubs.
3. `TESTED_GEMINI_APP_VERSIONS` is not widened blindly: resolve or explicitly gate the Step 5 frontmost observation anomaly after `AXMenu` flake on `1.159.5.1849`, then run the full live control matrix before changing the tested tuple.
4. Inbound MCP pilot remains `GUI_CONFIRM_REQUIRED` until the Section 7 human checklist is executed and receipts are recorded.

### 6.4 PR-3: Opt-In Router/MCP Wiring, Option B Wrapper, and Durable Lifecycle (Planned)

Planned deliverables:

- **`pool_router.py` opt-in backend routing**: add an explicit, opt-in Gemini.app backend path for eligible local/snapshot workloads. Gemini.app is never added silently to default Web quota cascade or `auto` fallback, never selected when `airgap = true` (checked against project policy and effective session policy), never crosses `AGY_BRIDGE_DEPTH >= 1`, and never steals an interactive UI lease without honoring `ax_ui.lock` and pool slot eligibility. Callers must explicitly request the Gemini.app lane; failure of that lane returns a structured result rather than silently re-dispatching elsewhere with different privacy semantics.
- **Bridge `mcp_server.py` opt-in exposure**: expose Gemini.app opt-in execution through existing run/source or explicitly bounded parameters in `plugins/agy-gemini-bridge/scripts/mcp_server.py`, preserving `MCP_TOOL_CAP <= 8` (and plugin's existing 4-tool `TOOL_DEFINITIONS` budget) and keeping `mcp_shim.py` within its 120-line cap. Default tool calls do not touch Gemini.app unless opt-in config and policy both enable it. Re-validate airgap and readonly/edit flags server-side; never trust caller-supplied `allow_edit` or high-risk flags without policy gates.
- **Option B single-dispatch wrapper** (Section 5.3): replace `single_dispatch_unavailable` blocking on the verified Option B path only; keep Option A telemetry fields for compatibility and audit comparison.
- **Durable `PREPARED / SENT / MAYBE_SENT` state machine**:
  - State is persisted atomically (`tmp` file in same `0700` state directory, `fsync`, `os.replace`, `0600` permissions) and protected by an exclusive per-`task_id` lock plus idempotency key. State transitions are append-logged or monotonically versioned so concurrent callers with the same `task_id` cannot double-dispatch.
  - `PREPARED`: policy, snapshot, manifest, and handoff paths are built and dispatch intent is recorded before the send trigger is attempted. A crash while still provably pre-trigger reconciles by aborting/quarantining the attempt without sending, or by moving to `MAYBE_SENT` if trigger state is uncertain.
  - `SENT`: written only after positive post-send confirmation. Once `SENT`, no code path can issue another initial prompt or continuation prompt for that attempt; a retry with the same idempotency key returns the stored receipt and only resumes read-only observation if still running.
  - `MAYBE_SENT`: entered on timeout, watchdog/supervisor crash after trigger window opens, focus drift, `send_not_confirmed` / `send_trigger_unconfirmed`, or uncertain AX state. Terminal for automatic action: never auto-retried, never redispatched to a new conversation, never failed over to another cloud channel without explicit new caller authorization. Requires human reconciliation (inspect target conversation or explicitly start a new human-approved task with a fresh ID).
  - Startup recovery scans non-terminal records under the state lock and treats any interrupted `PREPARED` whose trigger-boundary marker is absent conservatively (quarantine by default; never blindly re-send if a trigger marker exists).

Exit gates for PR-3:

- Unit and negative-control tests prove: stopped-without-`DONE` sends exactly one prompt (counting send actions, not process invocations); timeout/AX failure after trigger produces durable `MAYBE_SENT` with zero second send; duplicate `task_id` concurrent callers produce at most one `SENT` transition; `airgap=true` blocks both router and MCP entry points with zero filesystem/UI side effects; default non-opt-in `pool_router` and MCP `run` never touch Gemini.app; `bridge_lint.py` remains 11/11 with MCP tool cap unchanged.
- All state files and snapshots are symlink-safe (`O_NOFOLLOW`), single-link where applicable, bounded in size, and owned by the current UID.

### 6.5 PR-4: Live Single-Dispatch Verification, `route --exec` Opt-In, and Guides (Planned)

Planned deliverables and exit gates:

1. **Single-dispatch live verification**: run Option B against live Gemini.app on a supported, recorded version matrix (initially `1.159.5.1849` once `TESTED_GEMINI_APP_VERSIONS` policy is resolved). Include normal `DONE`, stopped-without-`DONE`, Gemini.app quit mid-run, focus switch, and deliberate timeout negative controls. Each receipt must show exactly one initial prompt in the conversation transcript and consistent `PREPARED -> SENT` (or `MAYBE_SENT` on induced ambiguity) durable state.
2. **`route --exec` explicit opt-in**: today `agy-bridge gemini-app route --feature ...` only returns recommendations. Add `--exec` (default false) that executes only internal allowlisted `argv` builders (never `shell=True`, never string-split untrusted prompt text into flags, never pass raw model-generated flags). `--exec` must re-check `airgap`, recursion depth, AX trust, screen lock, focus consent for URL views, lease availability, and `--allow-high-risk` for high-risk presets; `MAYBE_SENT` results must never be re-executed by `route --exec`.
3. **Connector guides**: add per-connector operational guides for the 9 bundled connectors and 3 Google packs covering human enablement path, OAuth scopes, least-privilege account choice, read vs write side effects, data egress to Google cloud, how to disable/revoke, and troubleshooting (`mcp list` vs actual enabled state). Document how connector data flows into Gemini cloud prompts.
4. **Promotion only on real receipts**: update `capabilities.json` statuses individually from `SCHEMA_ONLY` or `GUI_CONFIRM_REQUIRED` only when backed by a recorded live receipt (task/conv ID, observed before/after labels, policy/redaction outcome, timestamp, and retry fields for Task Mode, or human GUI confirmation receipt for human-approved surfaces). Never promote a preset from constituent tools, a connector from metadata visibility, or a pack from being listed in customize view.

## 7. `Settings > Connected Apps` Human Registration Checklist

This checklist is manual by design. Automation must not click through Gemini.app Settings or macOS security prompts to complete it.

Run the read-only guide command from `<repo>` (or installed CLI):

```bash
agy-bridge gemini-app mcp registration-guide
```

Expected fields returned by the guide:

- `name`: `agy-public-readonly`
- `command`: absolute path to a Python 3.8+ interpreter (`sys.executable` of the CLI)
- `arguments`: `["-I", "-B", "<resolved path>/integrations/gemini_app_ext/gemini_readonly_mcp.py"]`
- `environment`: `{}` (empty)
- `allow_full_file_access`: `false`
- `approval`: `HUMAN_REQUIRED`
- `note`: register manually in `Settings > Connected Apps`; abort and leave `BLOCKED` if the UI forces full file access.

Human checklist:

- [ ] Confirm Gemini.app is version `1.159.5.1849` (or consciously record a different probed version) and that you are using the signed `/Applications/Gemini.app` build, not an untrusted replacement bundle.
- [ ] Open **Gemini.app -> Settings -> Connected Apps** yourself. Do not delegate this dialog to `chat`, CUA tools, or AppleScript.
- [ ] Add a custom local stdio MCP server using the exact `name`, `command`, and `arguments` printed by `registration-guide`. Keep `environment` empty: do not add API keys, OAuth tokens, or credential-bearing variables.
- [ ] Verify **AllowFullFileAccess** is **off** (`AllowFullFileAccess: false`). **If the UI forces it to true, pre-checks it as non-optional, greys out the off switch, or refuses to save without full file access, click Cancel immediately, do not save the server, and leave `mcp.inbound.pilot` in `GUI_CONFIRM_REQUIRED`/`BLOCKED`.** Record the abort reason.
- [ ] Confirm the server command path points only to the vetted `gemini_readonly_mcp.py` inside `<repo>` (or its installed package share directory), and that `integrations/gemini_app_ext/capabilities.json` sits beside it so `get_capabilities` can read the registry.
- [ ] Click **Save / Connect / Approve** yourself. Inspect any macOS prompt carefully; do not grant Screen Recording, Accessibility, Automation, or Full Disk Access to new processes just for this read-only MCP pilot.
- [ ] In a test conversation, ask Gemini.app to run `ping` first. Verify the tool call is the MCP `agy-public-readonly` `ping` tool and returns `{"ok": true, "server": "agy-public-readonly", ...}`.
- [ ] Run `get_capabilities` with `{"status": "LIVE_VERIFIED"}` and confirm `count <= 50` and `capped_at == 50`, and confirm returned items contain only `id`, `layer`, `kind`, `risk`, `status`, and `owner` (no command examples or file contents).
- [ ] Run `read_public_receipt` with a known vetted `receipt_id` and confirm only allowlisted scalar fields return. Confirm negative cases fail safely: a path-like `receipt_id` such as `../../etc/passwd` or `/tmp/x` returns `invalid_receipt_id`, a symlink or world-readable receipt is rejected, and no tool accepting arbitrary paths, shell commands, or URLs appears in the tool list.
- [ ] Save a human receipt (date, app version, `allow_full_file_access` observed false, tool results for `ping`/`get_capabilities`/`read_public_receipt`) before proposing any status update in `capabilities.json`. Keep raw receipt files at `0400` or `0600` and never put secrets, tokens, or conversation transcripts into `~/.agy-bridge/gemini-app/public_receipts/`.
- [ ] To revoke later, remove or disable `agy-public-readonly` in `Settings > Connected Apps` yourself. Remember that tool results returned into a Gemini conversation are processed by Google's cloud model even when local file access is disabled.

## 8. Operational Quick Reference

Build and run from `<repo>` on macOS (requires Accessibility permission for the terminal/bridge binary, screen unlocked, and Gemini.app already running; the bridge does not launch or activate it on your behalf):

```bash
swiftc -O -warnings-as-errors -framework Cocoa -framework ApplicationServices \
  integrations/gemini_app_ext/gemini_app_controls.swift \
  -o "$HOME/.agy-bridge/gemini-app/bin/gemini-app-controls"

agy-bridge gemini-app check
agy-bridge gemini-app mode-status
agy-bridge gemini-app capabilities --status LIVE_VERIFIED
agy-bridge gemini-app route --feature code-review        # dry-run recommendation only at baseline
agy-bridge gemini-app open-view --view library --allow-focus
agy-bridge gemini-app chat --prompt 'Sanitized question'
```

For private or company repositories, set `.agy-bridge-policy.toml` with `airgap = true` to hard-block bridge-initiated Gemini.app and other external cloud dispatch, and use local loopback models instead. When upstream auto-continue is unacceptable at the current baseline, pass `--require-single-dispatch` and rely on its pre-dispatch `single_dispatch_unavailable` refusal rather than assuming a single subprocess means a single model turn.
