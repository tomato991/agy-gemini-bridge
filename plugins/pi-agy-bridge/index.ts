import { registerPiBridgeExtension } from "./runtime.mjs"

export default function agyBridgePiExtension(pi: any) {
  return registerPiBridgeExtension(pi)
}
