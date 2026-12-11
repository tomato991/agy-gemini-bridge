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

export function stripAnsiAndProgress(text) {
  const noAnsi = String(text || "").replace(ANSI_RE, "")
  return noAnsi
    .split("\n")
    .map((ln) => {
      const idx = ln.lastIndexOf("\r")
      return idx >= 0 ? ln.slice(idx + 1) : ln
    })
    .join("\n")
}

export function isStructuredPassthrough(text) {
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

export function resolveBridgePaths(opts = {}) {
  const home = homedir()
  const repoRoot = String(
    opts.repoRoot || process.env.AGY_BRIDGE_REPO_ROOT || inferRepoRootFromModule(),
  )
  const bridgeRoot = String(
    opts.bridgeRoot || process.env.AGY_GEMINI_BRIDGE_ROOT || join(repoRoot, "bridge_work"),
  )
  const telemetryDir = String(
    process.env.AGY_BRIDGE_TELEMETRY_DIR || join(repoRoot, "telemetry"),
  )
  const telemetryPath = String(opts.telemetryPath || join(telemetryDir, "guard_funnel.jsonl"))
  const guardPath = String(
    opts.guardPath || join(home, ".config", "agy-gemini-bridge", "guard.json"),
  )
  const spillDir = String(
    opts.spillDir || join(home, ".cache", "agy-guard", `${opts.host || "opencode"}_full`),
  )
  return { repoRoot, bridgeRoot, telemetryPath, guardPath, spillDir }
}

export function loadGuardConfig(guardPath) {
  const defaults = {
    mode: "hybrid",
    zero_step_read_guard: true,
    zero_step_ast_min_bytes: 16384,
    output_discipline_guard: false,
    sync_max_wait_s: 45,
    default_everyday_model: "4 Hydrogen",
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

export function recordFunnelTelemetry(telemetryPath, payload) {
  if (!telemetryPath) return
  try {
    mkdirSync(dirname(telemetryPath), { recursive: true })
    appendFileSync(telemetryPath, `${JSON.stringify(payload)}\n`, { encoding: "utf8", mode: 0o600 })
  } catch {
    // Fail-open: never break host tool execution on telemetry write errors.
  }
}

function stripFrontmatter(mdText) {
  const text = String(mdText || "").replace(/\r\n/g, "\n")
  if (!text.startsWith("---\n")) return text.trim()
  const end = text.indexOf("\n---\n", 4)
  if (end < 0) return text.trim()
  return text.slice(end + 5).trim()
}

export function lookupSidecarDigest(filePath, bridgeRoot, options = {}) {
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
    const maxChars = Math.max(800, Number(options.maxChars || 2800))
    const summary = stripFrontmatter(readFileSync(fullDigestPath, "utf8")).slice(0, maxChars)
    if (!summary) return miss
    const header = `[agy-bridge sidecar-digest hit: ${filePath} (sha=${sha16}, ${Math.round(buf.length / 1024)} KiB -> ${Math.max(1, Math.round(Buffer.byteLength(summary, "utf8") / 1024))} KiB; use targeted <=150L reads before editing)]`
    const out = `${header}\n${summary}`
    return {
      hit: true,
      text: out,
      rawBytes: buf.length,
      compactedBytes: Buffer.byteLength(out, "utf8"),
      sha16,
      digestRelPath: rel,
    }
  } catch {
    return miss
  }
}

export function compactToolText(rawText, options = {}) {
  const maxBytes = Number(options.maxBytes || 8192)
  const keepChars = Number(options.keepChars || 2800)
  const spillDir = options.spillDir || ""
  const spillPrefix = String(options.spillPrefix || "opencode")
  const text = String(rawText || "")
  const rawBytes = Buffer.byteLength(text, "utf8")
  if (rawBytes <= maxBytes || isStructuredPassthrough(text)) {
    return { compacted: false, text, rawBytes, compactedBytes: rawBytes, spillPath: null, sha16: null }
  }
  const clean = stripAnsiAndProgress(text)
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
  return {
    compacted: true,
    text: out,
    rawBytes,
    compactedBytes: Buffer.byteLength(out, "utf8"),
    spillPath,
    sha16,
  }
}

export function resolveBridgeInvocation(repoRoot) {
  const bridgePy = join(repoRoot, "bridge.py")
  if (existsSync(bridgePy)) {
    const py = process.platform === "win32" ? "python" : "python3"
    return { cmd: py, prefixArgs: ["-B", bridgePy] }
  }
  const binPath = join(homedir(), ".local", "bin", "agy-bridge")
  if (existsSync(binPath)) {
    return { cmd: binPath, prefixArgs: [] }
  }
  return { cmd: "agy-bridge", prefixArgs: [] }
}

export function runBridgeCli(subArgs, options = {}) {
  const repoRoot = String(options.repoRoot || resolveBridgePaths().repoRoot)
  const { cmd, prefixArgs } = resolveBridgeInvocation(repoRoot)
  const argv = [...prefixArgs, ...subArgs]
  const timeoutMs = Math.max(5000, Number(options.timeoutMs || 120000))
  const env = { ...process.env, ...(options.env || {}) }
  return new Promise((resolvePromise) => {
    execFile(
      cmd,
      argv,
      {
        cwd: options.cwd || process.cwd(),
        timeout: timeoutMs,
        maxBuffer: 4 * 1024 * 1024,
        signal: options.signal,
        env,
      },
      (err, stdout, stderr) => {
        const out = String(stdout || "").trim()
        const errText = String(stderr || "").trim()
        if (err) {
          const code = typeof err.code === "number" ? err.code : 1
          resolvePromise({ ok: false, exitCode: code, text: out || errText || String(err.message || err) })
          return
        }
        resolvePromise({ ok: true, exitCode: 0, text: out || errText || "(empty bridge output)" })
      },
    )
  })
}

export function buildOffloadArgs(input = {}, host = "opencode") {
  const args = ["--no-sync", "run", "--compact", "--source", String(host || "opencode")]
  if (typeof input.project === "string" && input.project.trim()) {
    args.push("--project", input.project.trim())
  }
  if (typeof input.type === "string" && input.type.trim()) {
    args.push("--type", input.type.trim())
  }
  if (typeof input.model === "string" && input.model.trim()) {
    args.push("--model", input.model.trim())
  }
  if (typeof input.preset === "string" && input.preset.trim()) {
    args.push("--preset", input.preset.trim())
  }
  if (input.diff === true) {
    args.push("--diff")
  }
  if (Array.isArray(input.files)) {
    const cleaned = input.files.map((f) => String(f || "").trim()).filter(Boolean)
    if (cleaned.length > 0) {
      args.push("--files", ...cleaned)
    }
  }
  args.push(String(input.prompt || "").trim())
  return args
}
