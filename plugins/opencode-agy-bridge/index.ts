import { appendFileSync, mkdirSync } from "node:fs"
import { homedir } from "node:os"
import { join } from "node:path"
import { Plugin } from "@opencode/plugin"
import { compactToolText } from "./compactor.mjs"

const DEFAULT_SPILL_DIR = join(homedir(), ".cache", "agy-guard", "opencode_full")
const DEFAULT_TELEMETRY_PATH = join(homedir(), ".local", "share", "agy-gemini-bridge", "telemetry", "guard_funnel.jsonl")

function recordTelemetry(telemetryPath, payload) {
  try {
    mkdirSync(join(telemetryPath, ".."), { recursive: true })
    appendFileSync(telemetryPath, `${JSON.stringify(payload)}\n`, { encoding: "utf8", mode: 0o600 })
  } catch {
    // Fail-open: never break tool execution on telemetry write errors.
  }
}

export default Plugin.define({
  id: "agy-gemini-bridge.compactor",
  async setup(ctx) {
    const opts = (ctx.options && typeof ctx.options === "object") ? ctx.options : {}
    const maxBytes = Number(opts.maxBytes || 8192)
    const keepChars = Number(opts.keepChars || 2800)
    const spillDir = typeof opts.spillDir === "string" && opts.spillDir ? opts.spillDir : DEFAULT_SPILL_DIR
    const telemetryPath = typeof opts.telemetryPath === "string" && opts.telemetryPath ? opts.telemetryPath : DEFAULT_TELEMETRY_PATH
    const outputDiscipline = opts.outputDiscipline === true

    const regTool = await ctx.tool.hook("execute.after", (event) => {
      if (event.status !== "completed") return
      const toolName = String(event.tool || "")
      if (toolName !== "shell" && toolName !== "bash" && toolName !== "read") return
      if (toolName === "read") {
        const inp = (event.input && typeof event.input === "object") ? event.input : {}
        const lim = Number(inp.limit || 0)
        if (lim > 0 && lim <= 150) return
      }
      const res = event.result
      if (!res || typeof res !== "object") return
      let didCompact = false
      let totalRaw = 0
      let totalComp = 0
      let lastSha = null
      const content = res.content
      if (typeof content === "string") {
        const comp = compactToolText(content, { maxBytes, keepChars, spillDir })
        if (comp.compacted) {
          event.result = { ...res, content: comp.text }
          didCompact = true
          totalRaw = comp.rawBytes
          totalComp = comp.compactedBytes
          lastSha = comp.sha16
        }
      } else if (Array.isArray(content)) {
        const nextParts = content.map((part) => {
          if (part && typeof part === "object" && part.type === "text" && typeof part.text === "string") {
            const comp = compactToolText(part.text, { maxBytes, keepChars, spillDir })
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
        if (didCompact) {
          event.result = { ...res, content: nextParts }
        }
      } else if (typeof res.output === "string") {
        const comp = compactToolText(res.output, { maxBytes, keepChars, spillDir })
        if (comp.compacted) {
          event.result = { ...res, output: comp.text }
          didCompact = true
          totalRaw = comp.rawBytes
          totalComp = comp.compactedBytes
          lastSha = comp.sha16
        }
      }
      if (didCompact) {
        recordTelemetry(telemetryPath, {
          schema_version: 2,
          ts_utc: new Date().toISOString(),
          platform: "opencode",
          event: "opencode_tool_compacted",
          tool: toolName,
          raw_bytes: totalRaw,
          compacted_bytes: totalComp,
          sha16: lastSha,
          status: "ok",
        })
      }
    })

    const regCtx = outputDiscipline
      ? await ctx.session.hook("context", (event) => {
          event.system.push({
            type: "text",
            text: "Keep routine tool-step replies terse; omit pre-tool narration and redundant recaps.",
          })
        })
      : null

    return async () => {
      await regTool.dispose()
      if (regCtx) await regCtx.dispose()
    }
  },
})
