# Third-Party Notices

This repository (`agy-gemini-bridge`) is licensed under the MIT License (see [LICENSE](LICENSE)).
The following components incorporate or adapt code from MIT-licensed third-party projects. Their upstream copyright notices and license texts are preserved below in full.

---

## 1. GemBridge (`mingzi206-gh/GemBridge`)

- **Upstream Repository**: https://github.com/mingzi206-gh/GemBridge
- **Upstream Version**: `v0.8.0`
- **Upstream License**: MIT License
- **Affected Files in `agy-gemini-bridge`**:
  - `log_compactor.py` (deterministic framework-aware log compactor adapted from `GemBridge` v0.8.0)
  - `collab_sessions.py` (pure-stdlib SQLite WAL worktree session board `ACTIVE_SESSIONS.md` and `.worktrees/<task>` manager decomposed and adapted from `GemBridge` v0.8.0 `session_sync.py` and `wt.py`)

```text
MIT License

Copyright (c) 2026 GemBridge contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

---

## 2. GeminiDock-Win (`zj895168-SHEEP/geminidock-win`)

- **Upstream Repository**: https://github.com/zj895168-SHEEP/geminidock-win
- **Upstream Commit**: `de497b7290ec9b16a88e24546809a3f2e0d5ee80` (`server.mjs`)
- **Upstream License**: MIT License
- **Affected Files in `agy-gemini-bridge`**:
  - `gemini_dom_js.py` (composer-scoped stop icon fallback selector `mat-icon[fonticon="stop"]` and `.thinking-block` chrome class marker)
  - `web_relay.py` (localized new-chat fallback aria-label selector and `.thinking-block` chrome class marker)

```text
MIT License

Copyright (c) 2026 GeminiDock-Win Contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

---

## 3. GeminiDock (`hejingzhouai/geminidock`)

- **Upstream Repository**: https://github.com/hejingzhouai/geminidock
- **Upstream Version / Commit**: `v1.4.0` (`e329fefee5fed3c0fc23f3d3f932a5288227306f`)
- **Upstream License**: MIT License
- **Affected Files in `agy-gemini-bridge`**:
  - `integrations/geminidock/ax_helper.swift` (verbatim copy)
  - `integrations/geminidock/gemini-app-run` (verbatim copy)
  - `integrations/geminidock/run_status.py` (verbatim copy)
  - `integrations/geminidock/LICENSE` (verbatim copy)

```text
MIT License

Copyright (c) 2026 GeminiDock contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
