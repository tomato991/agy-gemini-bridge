import { createHash } from "node:crypto"
import { mkdirSync, writeFileSync } from "node:fs"
import { join } from "node:path"

const ANSI_RE = /\x1b\[[0-9;]*[A-Za-z]/g
const DIAG_LINE_RE = /(?:FAILED|ERROR|Traceback|AssertionError|TypeError|ValueError|RuntimeError|panic:|fatal:|SyntaxError|Exception:)/i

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

export function compactToolText(rawText, options = {}) {
  const maxBytes = Number(options.maxBytes || 8192)
  const keepChars = Number(options.keepChars || 2800)
  const spillDir = options.spillDir || ""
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
      spillPath = join(spillDir, `opencode_${sha16}.log`)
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
