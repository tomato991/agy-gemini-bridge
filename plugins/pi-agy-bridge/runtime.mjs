import { execFile } from "node:child_process"
import { createHash } from "node:crypto"
import { appendFileSync, existsSync, mkdirSync, readFileSync, realpathSync, statSync, writeFileSync } from "node:fs"
import { homedir } from "node:os"
import { dirname, join, resolve } from "node:path"
import { fileURLToPath } from "node:url"

const ANSI_RE = /\x1b\[[0-9;]*[A-Za-z]/g
const DIAG_LINE_RE = /(?:FAILED|ERROR|Traceback|AssertionError|TypeError|ValueError|RuntimeError|panic:|fatal:|SyntaxError|Exception:)/i
const MAX_SIDECAR_FILE_BYTES = 4 * 1024 * 1024

function inferRepoRootFromModule() {
  try {
    const here = realpathSync(fileURLToPath(import.meta.url))
    const cand = resolve(dirname(here), "..", "..")
    if (existsSync(join(cand, "bridge.py"))) return cand
  } catch {
    // Fall back to standard install path.
  }
  return join(homedir(), ".local", "share", "agy-gemini-bridge")
}

export const OFFLOAD_SCHEMA = {
  type: "object",
  properties: {
    prompt: { type: "string", description: "Analysis, planning, blind-audit, or research prompt for Web Gemini / local :11435." },
    files: { type: "array", items: { type: "string" }, description: "Optional file paths to attach for digest/audit." },
    project: { type: "string", description: "Optional repository directory to attach context from." },
    type: {
      type: "string",
      enum: ["research", "architecture", "blind-audit", "data-analysis", "design-canvas", "content-draft", "scheduled-digest"],
      description: "Optional bridge task scenario type.",
    },
    preset: {
      type: "string",
      enum: ["wish-plan", "wish-audit", "wish-implement", "wish-debug", "wish-compress", "wish-patch"],
      description: "Optional structured prompt preset.",
    },
    model: { type: "string", description: "Optional Web Gemini model override." },
    diff: { type: "boolean", description: "Include current git diff as offload context." },
  },
  required: ["prompt"],
  additionalProperties: false,
}

export const STATUS_SCHEMA = {
  type: "object",
  properties: {
    offline: { type: "boolean", description: "Skip live network probe (default true)." },
  },
  additionalProperties: false,
}

function detectHostTag(explicitHost) {
  if (explicitHost) return String(explicitHost)
  const argv0 = String((process.argv && process.argv[1]) || (process.argv && process.argv[0]) || "").toLowerCase()
  const cfgDir = String(process.env.PI_CONFIG_DIR || process.env.OMP_CONFIG_DIR || "").toLowerCase()
  if (argv0.includes("omp") || cfgDir.includes("omp") || import.meta.url.toLowerCase().includes("/.omp/")) {
    return "omp"
  }
  return "pi"
}

export function resolvePiBridgePaths(opts = {}) {
  const host = detectHostTag(opts.host)
  const home = homedir()
  const repoRoot = String(
    opts.repoRoot || process.env.AGY_BRIDGE_REPO_ROOT || inferRepoRootFromModule(),
  )
  const bridgeRoot = String(
    opts.bridgeRoot || process.env.AGY_GEMINI_BRIDGE_ROOT || join(repoRoot, "bridge_work"),
  )
  const telemetryDir = String(process.env.AGY_BRIDGE_TELEMETRY_DIR || join(repoRoot, "telemetry"))
  const telemetryPath = String(opts.telemetryPath || join(telemetryDir, "guard_funnel.jsonl"))
  const guardPath = String(opts.guardPath || join(home, ".config", "agy-gemini-bridge", "guard.json"))
  const spillDir = String(opts.spillDir || join(home, ".cache", "agy-guard", `${host}_full`))
  return { host, repoRoot, bridgeRoot, telemetryPath, guardPath, spillDir }
}

function loadGuardConfig(guardPath) {
  const defaults = {
    mode: "hybrid",
    zero_step_read_guard: true,
    zero_step_ast_min_bytes: 16384,
    output_discipline_guard: false,
  }
  if (!guardPath || !existsSync(guardPath)) return defaults
  try {
    const raw = JSON.parse(readFileSync(guardPath, "utf8"))
    if (!raw || typeof raw !== "object") return defaults
    return {
      ...defaults,
      ...raw,
      mode: String(raw.mode || defaults.mode).toLowerCase(),
      zero_step_ast_min_bytes: Math.max(8192, Number(raw.zero_step_ast_min_bytes || defaults.zero_step_ast_min_bytes)),
      output_discipline_guard: raw.output_discipline_guard === true,
    }
  } catch {
    return defaults
  }
}

function recordTelemetry(telemetryPath, payload) {
  if (!telemetryPath) return
  try {
    mkdirSync(dirname(telemetryPath), { recursive: true })
    appendFileSync(telemetryPath, `${JSON.stringify(payload)}\n`, { encoding: "utf8", mode: 0o600 })
  } catch {
    // Fail-open: never break Pi/omp tool execution on telemetry write errors.
  }
}

function isStructuredPassthrough(text) {
  const trimmed = String(text || "").trim()
  if (!trimmed) return true
  if (trimmed.startsWith("diff --git ")) return true
  if ((trimmed.startsWith("{") && trimmed.endsWith("}")) || (trimmed.startsWith("[") && trimmed.endsWith("]"))) {
    try {
      JSON.parse(trimmed)
      return true
    } catch {
      return false
    }
  }
  return false
}

function stripFrontmatter(mdText) {
  const text = String(mdText || "").replace(/\r\n/g, "\n")
  if (!text.startsWith("---\n")) return text.trim()
  const end = text.indexOf("\n---\n", 4)
  if (end < 0) return text.trim()
  return text.slice(end + 5).trim()
}

function lookupSidecarDigest(filePath, bridgeRoot, maxChars = 2800) {
  const miss = { hit: false, text: "", rawBytes: 0, compactedBytes: 0, sha16: null, digestRelPath: null }
  if (!filePath || !bridgeRoot || !existsSync(filePath)) return miss
  try {
    const st = statSync(filePath)
    if (!st.isFile() || st.size <= 0 || st.size > MAX_SIDECAR_FILE_BYTES) return miss
    const buf = readFileSync(filePath)
    const fullSha = createHash("sha256").update(buf).digest("hex").toLowerCase()
    const sha16 = fullSha.slice(0, 16)
    const bReal = realpathSync(bridgeRoot)
    const ptrPath = join(bReal, "04_SNAPSHOTS", "digests", "by_sha", `${sha16}.json`)
    if (!existsSync(ptrPath)) return miss
    const ptr = JSON.parse(readFileSync(ptrPath, "utf8"))
    if (!ptr || typeof ptr !== "object") return miss
    if (String(ptr.file_sha256 || "").toLowerCase() !== fullSha) return miss
    const rel = String(ptr.digest_rel_path || "").replace(/\\/g, "/").replace(/^\/+/, "")
    if (!rel || rel.includes("..")) return miss
    const fullDigestPath = realpathSync(resolve(bReal, rel))
    if (!fullDigestPath.startsWith(bReal + (process.platform === "win32" ? "\\" : "/"))) return miss
    if (!existsSync(fullDigestPath)) return miss
    const summary = stripFrontmatter(readFileSync(fullDigestPath, "utf8")).slice(0, Math.max(800, maxChars))
    if (!summary) return miss
    const header = `[agy-bridge sidecar-digest hit: ${filePath} (sha=${sha16}, ${Math.round(buf.length / 1024)} KiB -> ${Math.max(1, Math.round(Buffer.byteLength(summary, "utf8") / 1024))} KiB; use targeted <=150L reads before editing)]`
    const out = `${header}\n${summary}`
    return { hit: true, text: out, rawBytes: buf.length, compactedBytes: Buffer.byteLength(out, "utf8"), sha16, digestRelPath: rel }
  } catch {
    return miss
  }
}

function compactText(rawText, { maxBytes = 8192, keepChars = 2800, spillDir = "", spillPrefix = "pi" } = {}) {
  const text = String(rawText || "")
  const rawBytes = Buffer.byteLength(text, "utf8")
  if (rawBytes <= maxBytes || isStructuredPassthrough(text)) {
    return { compacted: false, text, rawBytes, compactedBytes: rawBytes, spillPath: null, sha16: null }
  }
  const clean = text
    .replace(ANSI_RE, "")
    .split("\n")
    .map((ln) => {
      const idx = ln.lastIndexOf("\r")
      return idx >= 0 ? ln.slice(idx + 1) : ln
    })
    .join("\n")
  const lines = clean.split("\n")
  const diagLines = []
  for (let i = 0; i < lines.length; i += 1) {
    if (DIAG_LINE_RE.test(lines[i])) {
      const start = Math.max(0, i - 1)
      const end = Math.min(lines.length, i + 3)
      for (let j = start; j < end; j += 1) {
        if (diagLines.length < 40) diagLines.push(lines[j])
      }
    }
  }
  const head = lines.slice(0, 12).join("\n")
  const tail = lines.slice(-18).join("\n")
  const diagBlock = diagLines.length > 0 ? `\n--- Diagnostics ---\n${Array.from(new Set(diagLines)).join("\n")}\n` : "\n"
  const body = `${head}${diagBlock}--- Tail ---\n${tail}`.slice(0, Math.max(600, keepChars))
  const sha16 = createHash("sha256").update(text, "utf8").digest("hex").slice(0, 16)
  let spillPath = null
  if (spillDir) {
    try {
      mkdirSync(spillDir, { recursive: true })
      spillPath = join(spillDir, `${spillPrefix}_${sha16}.log`)
      writeFileSync(spillPath, text, { encoding: "utf8", mode: 0o600 })
    } catch {
      spillPath = null
    }
  }
  const spillNote = spillPath ? ` | full: ${spillPath}` : ""
  const header = `[agy-bridge compacted ${Math.round(rawBytes / 1024)} KiB -> ${Math.max(1, Math.round(Buffer.byteLength(body, "utf8") / 1024))} KiB${spillNote}]`
  const out = `${header}\n${body}`
  return { compacted: true, text: out, rawBytes, compactedBytes: Buffer.byteLength(out, "utf8"), spillPath, sha16 }
}

function runBridgeCli(subArgs, { repoRoot, cwd, signal, timeoutMs = 120000 } = {}) {
  const bridgePy = join(repoRoot, "bridge.py")
  let cmd = "agy-bridge"
  let prefixArgs = []
  if (existsSync(bridgePy)) {
    cmd = process.platform === "win32" ? "python" : "python3"
    prefixArgs = ["-B", bridgePy]
  } else if (existsSync(join(homedir(), ".local", "bin", "agy-bridge"))) {
    cmd = join(homedir(), ".local", "bin", "agy-bridge")
  }
  return new Promise((resolvePromise) => {
    execFile(
      cmd,
      [...prefixArgs, ...subArgs],
      { cwd: cwd || process.cwd(), timeout: Math.max(5000, timeoutMs), maxBuffer: 4 * 1024 * 1024, signal },
      (err, stdout, stderr) => {
        const out = String(stdout || "").trim()
        const errText = String(stderr || "").trim()
        if (err) {
          resolvePromise({ ok: false, exitCode: typeof err.code === "number" ? err.code : 1, text: out || errText || String(err.message || err) })
          return
        }
        resolvePromise({ ok: true, exitCode: 0, text: out || errText || "(empty bridge output)" })
      },
    )
  })
}

function extractEventPath(event, cwd) {
  const inp = (event && event.input && typeof event.input === "object") ? event.input : {}
  const det = (event && event.details && typeof event.details === "object") ? event.details : {}
  const raw = String(inp.path || inp.filePath || inp.file_path || det.filePath || det.path || "").trim()
  if (!raw) return ""
  return cwd ? resolve(cwd, raw) : resolve(raw)
}

export function registerPiBridgeExtension(pi, opts = {}) {
  const paths = resolvePiBridgePaths(opts)
  const shellMaxBytes = Number(opts.maxBytes || 8192)
  const keepChars = Number(opts.keepChars || 2800)

  if (pi && typeof pi.on === "function") {
    pi.on("before_agent_start", async (event) => {
      const guardCfg = loadGuardConfig(paths.guardPath)
      if (guardCfg.mode === "off") return undefined
      const hint = "agy-gemini-bridge active: offload >=3 large files (>300L), repo planning, or blind audits via agy_bridge_offload; keep routine tool-step replies terse."
      if (event && typeof event.systemPrompt === "string") {
        if (event.systemPrompt.includes("agy-gemini-bridge active:")) return undefined
        return { systemPrompt: `${event.systemPrompt}\n\n${hint}` }
      }
      return undefined
    })

    pi.on("tool_result", async (event, ctx) => {
      const guardCfg = loadGuardConfig(paths.guardPath)
      if (guardCfg.mode === "off") return undefined
      if (!event || typeof event !== "object") return undefined
      const toolName = String(event.toolName || event.tool || "").toLowerCase()
      if (toolName !== "read" && toolName !== "bash" && toolName !== "shell") return undefined

      const inp = (event.input && typeof event.input === "object") ? event.input : {}
      if (toolName === "read") {
        const lim = Number(inp.limit || 0)
        if (lim > 0 && lim <= 150) return undefined
      }

      const cwd = (ctx && typeof ctx.cwd === "string" && ctx.cwd) ? ctx.cwd : process.cwd()
      if (toolName === "read") {
        const targetPath = extractEventPath(event, cwd)
        if (targetPath) {
          const hit = lookupSidecarDigest(targetPath, paths.bridgeRoot, keepChars)
          if (hit.hit && hit.rawBytes > 8192) {
            recordTelemetry(paths.telemetryPath, {
              schema_version: 2,
              ts_utc: new Date().toISOString(),
              platform: paths.host,
              event: `${paths.host}_sidecar_digest_hit`,
              tool: toolName,
              raw_bytes: hit.rawBytes,
              compacted_bytes: hit.compactedBytes,
              sha16: hit.sha16,
              digest_rel_path: hit.digestRelPath,
              status: "ok",
            })
            return { content: [{ type: "text", text: hit.text }] }
          }
        }
      }

      const maxBytes = toolName === "read"
        ? Number(opts.readMaxBytes || guardCfg.zero_step_ast_min_bytes || 16384)
        : shellMaxBytes

      const content = event.content
      let didCompact = false
      let totalRaw = 0
      let totalComp = 0
      let lastSha = null
      let nextContent = null

      if (Array.isArray(content)) {
        nextContent = content.map((part) => {
          if (part && typeof part === "object" && part.type === "text" && typeof part.text === "string") {
            const comp = compactText(part.text, { maxBytes, keepChars, spillDir: paths.spillDir, spillPrefix: paths.host })
            if (comp.compacted) {
              didCompact = true
              totalRaw += comp.rawBytes
              totalComp += comp.compactedBytes
              lastSha = comp.sha16
              return { ...part, text: comp.text }
            }
          }
          return part
        })
      } else if (typeof content === "string") {
        const comp = compactText(content, { maxBytes, keepChars, spillDir: paths.spillDir, spillPrefix: paths.host })
        if (comp.compacted) {
          didCompact = true
          totalRaw = comp.rawBytes
          totalComp = comp.compactedBytes
          lastSha = comp.sha16
          nextContent = [{ type: "text", text: comp.text }]
        }
      }

      if (!didCompact) return undefined
      recordTelemetry(paths.telemetryPath, {
        schema_version: 2,
        ts_utc: new Date().toISOString(),
        platform: paths.host,
        event: `${paths.host}_tool_compacted`,
        tool: toolName,
        raw_bytes: totalRaw,
        compacted_bytes: totalComp,
        sha16: lastSha,
        status: "ok",
      })
      return { content: nextContent }
    })
  }

  if (pi && typeof pi.registerTool === "function") {
    pi.registerTool({
      name: "agy_bridge_offload",
      label: "AGY Bridge Offload",
      description: "Offload >=3 large files (>300 lines), repo planning, blind diff audits, or Deep Research to Web Gemini or local :11435 via agy-gemini-bridge.",
      promptSnippet: "Offload heavy multi-file reading, planning, or blind diff audits via agy-gemini-bridge",
      promptGuidelines: [
        "Use agy_bridge_offload before reading >=3 large files (>300 lines), doing repo-wide architecture planning, or running blind audits.",
      ],
      parameters: OFFLOAD_SCHEMA,
      async execute(_toolCallId, params, signal, _onUpdate, ctx) {
        const p = (params && typeof params === "object") ? params : {}
        const args = ["--no-sync", "run", "--compact", "--source", paths.host]
        if (typeof p.project === "string" && p.project.trim()) args.push("--project", p.project.trim())
        if (typeof p.type === "string" && p.type.trim()) args.push("--type", p.type.trim())
        if (typeof p.model === "string" && p.model.trim()) args.push("--model", p.model.trim())
        if (typeof p.preset === "string" && p.preset.trim()) args.push("--preset", p.preset.trim())
        if (p.diff === true) args.push("--diff")
        if (Array.isArray(p.files)) {
          const cleaned = p.files.map((f) => String(f || "").trim()).filter(Boolean)
          if (cleaned.length > 0) args.push("--files", ...cleaned)
        }
        args.push(String(p.prompt || "").trim())
        const cwd = (ctx && typeof ctx.cwd === "string" && ctx.cwd) ? ctx.cwd : process.cwd()
        const res = await runBridgeCli(args, { repoRoot: paths.repoRoot, cwd, signal })
        return {
          content: [{ type: "text", text: res.text }],
          details: { ok: res.ok, exitCode: res.exitCode, host: paths.host },
        }
      },
    })

    pi.registerTool({
      name: "agy_bridge_status",
      label: "AGY Bridge Status",
      description: "Check agy-gemini-bridge health, Sidecar status, and multi-host wiring.",
      promptSnippet: "Check agy-gemini-bridge health and Sidecar status",
      parameters: STATUS_SCHEMA,
      async execute(_toolCallId, params, signal, _onUpdate, ctx) {
        const args = ["--no-sync", "doctor"]
        if (!params || params.offline !== false) args.push("--offline")
        const cwd = (ctx && typeof ctx.cwd === "string" && ctx.cwd) ? ctx.cwd : process.cwd()
        const res = await runBridgeCli(args, { repoRoot: paths.repoRoot, cwd, signal, timeoutMs: 15000 })
        return {
          content: [{ type: "text", text: res.text }],
          details: { ok: res.ok, exitCode: res.exitCode, host: paths.host },
        }
      },
    })
  }
}
