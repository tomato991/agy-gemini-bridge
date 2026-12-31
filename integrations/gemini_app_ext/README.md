# gemini_app_ext

Standalone macOS Accessibility (AX) companion CLI for `com.google.GeminiMacOS`
(`/Applications/Gemini.app`). It complements the vendored `integrations/geminidock`
helper without modifying any vendored file.

## Design Boundaries

- Never calls `activate` on `Gemini.app`.
- Zero network calls, zero Cookie or Keychain access, and zero conversation body dumps in probe commands.
- Never automates `codeModeSwitcherButton`, `mic_button`, `stc_button`, or screen share controls.
- Fails closed on untrusted AX state, locked screen, unsafe prompt files (`O_NOFOLLOW`, regular file, max 2 MB), focus drift, or unverified send/output states with zero auto-retry.

## Build

```bash
swiftc -O -warnings-as-errors -framework Cocoa -framework ApplicationServices \
  integrations/gemini_app_ext/gemini_app_controls.swift \
  -o "$HOME/.agy-bridge/gemini-app/bin/gemini-app-controls"
```

## Subcommands (JSON on stdout)

- `mode-status`: reports AX trust, Gemini running state, observed mode (`ask`, `assign`, or `unknown`), model label, composer placeholder, temp/mini chat availability, frontmost app, and screen lock state.
- `sidebar-list`: returns sidebar nav buttons, notebooks, conversations (id, desc, pinned, ready), and the active task filter label.
- `model-read`: returns the cleaned active model label from `tab_stop_model_selector`.
- `model-next`: advances the model via the AX menu bar (`Next Model`) with fallback to `tab_stop_model_selector`, then reports `before_label`, `after_label`, and `changed`.
- `view-probe --view <library|images|videos|scheduled|custom|agent|new-chat> [--restore]`: switches to the requested view and returns up to 120 shallow structural controls (zero conversation prose), optionally restoring the prior selection.
- `chat-send --prompt-file <path> [--temp-chat] [--timeout <sec>]`: validates `ask` mode before toggling `--temp-chat` (recognizes temp-chat placeholder/help as `ask` and restores regular `ask` mode on pre-send abort or completion), sets and reads back composer `AXValue`, triggers send inside the content pane, and returns `status` in `ok`, `output_unverified`, `focus_changed`, `maybe_sent`, or `failed`.
