import { resolve } from "node:path"
import { Plugin } from "@opencode/plugin"
import {
  buildOffloadArgs,
  compactToolText,
  loadGuardConfig,
  lookupSidecarDigest,
  recordFunnelTelemetry,
  resolveBridgePaths,
  runBridgeCli,
} from "./compactor.mjs"

const OFFLOAD_SCHEMA = {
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
    model: { type: "string", description: "Optional Web Gemini model override (defaults to guard.json everyday model)." },
    diff: { type: "boolean", description: "Include current git diff as offload context." },
  },
  required: ["prompt"],
  additionalProperties: false,
}

const STATUS_SCHEMA = {
  type: "object",
  properties: {
    offline: { type: "boolean", description: "Skip live network probe (default true)." },
  },
  additionalProperties: false,
}

function extractReadPath(input, baseDir) {
  if (!input || typeof input !== "object") return ""
  const raw = String(input.path || input.filePath || input.file_path || input.Path || "").trim()
  if (!raw) return ""
  return baseDir ? resolve(baseDir, raw) : resolve(raw)
}

export default Plugin.define({
  id: "agy-gemini-bridge.compactor",
  async setup(ctx) {
    const opts = (ctx.options && typeof ctx.options === "object") ? ctx.options : {}
    const paths = resolveBridgePaths({ ...opts, host: "opencode" })
    const shellMaxBytes = Number(opts.maxBytes || 8192)
    const keepChars = Number(opts.keepChars || 2800)
    const baseDir = (ctx.location && typeof ctx.location.directory === "string") ? ctx.location.directory : process.cwd()

    const regTool = await ctx.tool.hook("execute.after", (event) => {
      if (event.status !== "completed") return
      const guardCfg = loadGuardConfig(paths.guardPath)
      if (guardCfg.mode === "off") return

      const toolName = String(event.tool || "")
      if (toolName !== "shell" && toolName !== "bash" && toolName !== "read") return

      const inp = (event.input && typeof event.input === "object") ? event.input : {}
      if (toolName === "read") {
        const lim = Number(inp.limit || 0)
        if (lim > 0 && lim <= 150) return
      }

      const res = event.result
      if (!res || typeof res !== "object") return

      // Fast path: reuse pre-warmed Sidecar Web Gemini digest on large read (>8 KiB).
      if (toolName === "read") {
        const targetPath = extractReadPath(inp, baseDir)
        if (targetPath) {
          const hit = lookupSidecarDigest(targetPath, paths.bridgeRoot, { maxChars: keepChars })
          if (hit.hit && hit.rawBytes > 8192) {
            if (typeof res.content === "string") {
              event.result = { ...res, content: hit.text }
            } else if (Array.isArray(res.content)) {
              event.result = { ...res, content: [{ type: "text", text: hit.text }] }
            } else if (typeof res.output === "string") {
              event.result = { ...res, output: hit.text }
            }
            recordFunnelTelemetry(paths.telemetryPath, {
              schema_version: 2,
              ts_utc: new Date().toISOString(),
              platform: "opencode",
              event: "opencode_sidecar_digest_hit",
              tool: toolName,
              raw_bytes: hit.rawBytes,
              compacted_bytes: hit.compactedBytes,
              sha16: hit.sha16,
              digest_rel_path: hit.digestRelPath,
              status: "ok",
            })
            return
          }
        }
      }

      const maxBytes = toolName === "read"
        ? Number(opts.readMaxBytes || guardCfg.zero_step_ast_min_bytes || 16384)
        : shellMaxBytes

      let didCompact = false
      let totalRaw = 0
      let totalComp = 0
      let lastSha = null
      const content = res.content
      if (typeof content === "string") {
        const comp = compactToolText(content, { maxBytes, keepChars, spillDir: paths.spillDir, spillPrefix: "opencode" })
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
            const comp = compactToolText(part.text, { maxBytes, keepChars, spillDir: paths.spillDir, spillPrefix: "opencode" })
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
        const comp = compactToolText(res.output, { maxBytes, keepChars, spillDir: paths.spillDir, spillPrefix: "opencode" })
        if (comp.compacted) {
          event.result = { ...res, output: comp.text }
          didCompact = true
          totalRaw = comp.rawBytes
          totalComp = comp.compactedBytes
          lastSha = comp.sha16
        }
      }

      if (didCompact) {
        recordFunnelTelemetry(paths.telemetryPath, {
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

    const regTools = (ctx.tool && typeof ctx.tool.transform === "function")
      ? await ctx.tool.transform((editor) => {
          if (typeof editor.namespace === "function") {
            editor.namespace({
              name: "agy_bridge",
              description: "Offload heavy repo reading, planning, blind audits, and Deep Research to Web Gemini or local :11435 via agy-gemini-bridge.",
            })
          }
          editor.add({
            name: "offload",
            description: "Offload >=3 large files (>300 lines), architecture planning, blind diff audits, or Deep Research to free Web Gemini / local :11435 via agy-gemini-bridge.",
            input: OFFLOAD_SCHEMA,
            options: { namespace: "agy_bridge", codemode: true },
            execute: async (input, context) => {
              const args = buildOffloadArgs(input || {}, "opencode")
              const res = await runBridgeCli(args, {
                repoRoot: paths.repoRoot,
                cwd: baseDir,
                signal: context && context.signal,
              })
              return { content: res.text }
            },
          })
          editor.add({
            name: "status",
            description: "Check agy-gemini-bridge health, Sidecar status, and multi-host wiring.",
            input: STATUS_SCHEMA,
            options: { namespace: "agy_bridge", codemode: true },
            execute: async (input, context) => {
              const args = ["--no-sync", "doctor"]
              if (!input || input.offline !== false) args.push("--offline")
              const res = await runBridgeCli(args, {
                repoRoot: paths.repoRoot,
                cwd: baseDir,
                signal: context && context.signal,
                timeoutMs: 15000,
              })
              return { content: res.text }
            },
          })
        })
      : null

    const regCtx = (ctx.session && typeof ctx.session.hook === "function")
      ? await ctx.session.hook("context", (event) => {
          const guardCfg = loadGuardConfig(paths.guardPath)
          if (guardCfg.mode === "off") return
          const wantDisc = opts.outputDiscipline === true || guardCfg.output_discipline_guard === true
          if (!wantDisc) return
          event.system.push({
            type: "text",
            text: "agy-gemini-bridge active: offload >=3 large files (>300L), repo planning, or blind audits via agy_bridge_offload; keep routine tool-step replies terse.",
          })
        })
      : null

    return async () => {
      await regTool.dispose()
      if (regTools) await regTools.dispose()
      if (regCtx) await regCtx.dispose()
    }
  },
})
