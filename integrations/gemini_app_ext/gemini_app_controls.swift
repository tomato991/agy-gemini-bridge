import ApplicationServices
import Cocoa
import Darwin
import Foundation

private let helperVersion = "0.1.0"
private let geminiBundleID = "com.google.GeminiMacOS"
private let maxPromptBytes = 2 * 1024 * 1024
private let maxProbeControls = 120
private let maxWalkNodes = 2500

private let forbiddenControlIDs: Set<String> = [
    "codeModeSwitcherButton",
    "mic_button",
    "stc_button",
]

private let forbiddenControlDescs: [String] = [
    "\u{5171}\u{4eab}\u{5c4f}\u{5e55}",
    "share screen",
]

private let navViewMap: [(key: String, descs: [String])] = [
    ("library", ["\u{5e93}", "Library"]),
    ("images", ["\u{56fe}\u{7247}", "Images"]),
    ("videos", ["\u{89c6}\u{9891}", "Videos"]),
    ("scheduled", ["\u{5df2}\u{6392}\u{5b9a}", "Scheduled"]),
    ("custom", ["\u{81ea}\u{5b9a}\u{4e49}", "Custom"]),
    ("agent", ["\u{667a}\u{80fd}\u{4f53}\u{ff0c}\u{65b0}", "\u{667a}\u{80fd}\u{4f53}", "Agent, new", "Agents"]),
    ("new-chat", ["\u{53d1}\u{8d77}\u{65b0}\u{5bf9}\u{8bdd}", "New chat"]),
]

private let structuralProbeRoles: Set<String> = [
    "AXButton",
    "AXPopUpButton",
    "AXRadioButton",
    "AXCheckBox",
    "AXHeading",
    "AXSearchField",
    "AXTextField",
    "AXTextArea",
    "AXMenuButton",
    "AXLink",
    "AXComboBox",
    "AXTabGroup",
    "AXSegmentedControl",
    "AXToolbar",
    "AXSlider",
    "AXSwitch",
]

private func emitJSON(_ object: [String: Any], exitCode: Int32 = 0) -> Never {
    let options: JSONSerialization.WritingOptions = [.sortedKeys]
    if let data = try? JSONSerialization.data(withJSONObject: object, options: options),
       let text = String(data: data, encoding: .utf8) {
        print(text)
    } else {
        print("{\"ok\":false,\"error\":\"json_serialization_failed\"}")
    }
    fflush(stdout)
    Darwin.exit(exitCode)
}

private func axCopy(_ element: AXUIElement, _ attribute: String) -> CFTypeRef? {
    var value: CFTypeRef?
    let status = AXUIElementCopyAttributeValue(element, attribute as CFString, &value)
    guard status == .success else { return nil }
    return value
}

private func axText(_ element: AXUIElement, _ attribute: String) -> String? {
    guard let value = axCopy(element, attribute) else { return nil }
    if let s = value as? String { return s }
    if let a = value as? NSAttributedString { return a.string }
    return nil
}

private func axString(_ element: AXUIElement, _ attribute: String) -> String {
    axText(element, attribute) ?? ""
}

private func axBool(_ element: AXUIElement, _ attribute: String) -> Bool? {
    guard let value = axCopy(element, attribute) else { return nil }
    if let flag = value as? Bool { return flag }
    if let num = value as? NSNumber { return num.boolValue }
    return nil
}

private func asAXElement(_ ref: CFTypeRef?) -> AXUIElement? {
    guard let ref, CFGetTypeID(ref) == AXUIElementGetTypeID() else { return nil }
    return unsafeBitCast(ref, to: AXUIElement.self)
}

private func axChildren(_ element: AXUIElement) -> [AXUIElement] {
    guard let children = axCopy(element, kAXChildrenAttribute) as? [AXUIElement] else {
        return []
    }
    return children
}

private func axActions(_ element: AXUIElement) -> [String] {
    var raw: CFArray?
    guard AXUIElementCopyActionNames(element, &raw) == .success else { return [] }
    return (raw as? [String]) ?? []
}

private func axRole(_ element: AXUIElement) -> String {
    axString(element, kAXRoleAttribute)
}

private func axID(_ element: AXUIElement) -> String {
    axString(element, "AXIdentifier")
}

private func axDesc(_ element: AXUIElement) -> String {
    axString(element, kAXDescriptionAttribute)
}

private func axHelp(_ element: AXUIElement) -> String {
    axString(element, kAXHelpAttribute)
}

private func axTitle(_ element: AXUIElement) -> String {
    axString(element, kAXTitleAttribute)
}

private func axPlaceholder(_ element: AXUIElement) -> String {
    let explicit = axString(element, "AXPlaceholderValue")
    if !explicit.isEmpty { return explicit }
    return axDesc(element)
}

private func axEnabled(_ element: AXUIElement) -> Bool {
    axBool(element, kAXEnabledAttribute) ?? true
}

private func axMultiStrings(_ element: AXUIElement, _ attributes: [String]) -> [String]? {
    var raw: CFArray?
    let rc = AXUIElementCopyMultipleAttributeValues(element, attributes as CFArray, [], &raw)
    guard rc == .success, let arr = raw as? [AnyObject], arr.count == attributes.count else {
        return nil
    }
    return arr.map { ($0 as? String) ?? "" }
}

private func isForbiddenControl(_ element: AXUIElement) -> Bool {
    let identifier = axID(element)
    if forbiddenControlIDs.contains(identifier) { return true }
    let loweredDesc = axDesc(element).lowercased()
    for needle in forbiddenControlDescs {
        if loweredDesc.contains(needle.lowercased()) { return true }
    }
    return false
}

private func safePress(_ element: AXUIElement) -> AXError {
    if isForbiddenControl(element) { return .actionUnsupported }
    return AXUIElementPerformAction(element, kAXPressAction as CFString)
}

private func frontmostAppInfo() -> (name: String, pid: Int32) {
    guard let app = NSWorkspace.shared.frontmostApplication else {
        return ("", -1)
    }
    return (app.localizedName ?? "", app.processIdentifier)
}

private func frontmostDict(_ info: (name: String, pid: Int32)) -> [String: Any] {
    ["name": info.name, "pid": Int(info.pid)]
}

private func isScreenLocked() -> Bool {
    guard let dict = CGSessionCopyCurrentDictionary() as? [String: Any] else {
        return false
    }
    if let locked = dict["CGSSessionScreenIsLocked"] as? Bool {
        return locked
    }
    if let lockedNum = dict["CGSSessionScreenIsLocked"] as? NSNumber {
        return lockedNum.boolValue
    }
    return false
}

private func findGeminiApp() -> NSRunningApplication? {
    NSRunningApplication.runningApplications(withBundleIdentifier: geminiBundleID).first
}

private enum WindowLookupResult {
    case ok(AXUIElement)
    case none
    case ambiguous(Int)
    case blockedByDialog(String)
}

private func windowLookupErrorCode(_ result: WindowLookupResult) -> String {
    switch result {
    case .ok:
        return "unknown"
    case .none:
        return "gemini_window_not_found"
    case .ambiguous:
        return "ambiguous_window"
    case .blockedByDialog:
        return "blocked_by_dialog"
    }
}

private func lookupPrimaryWindow(for app: NSRunningApplication) -> WindowLookupResult {
    let appElement = AXUIElementCreateApplication(app.processIdentifier)
    // Always inspect kAXWindowsAttribute fresh: sheets/dialogs and view teardowns
    // can replace the window list between any two AX operations.
    guard let windows = axCopy(appElement, kAXWindowsAttribute) as? [AXUIElement] else {
        return .none
    }

    let interactiveOrTextRoles: Set<String> = [
        "AXButton", "AXTextField", "AXTextArea", "AXStaticText",
    ]
    for window in windows {
        let role = axRole(window)
        if role == "AXSystemDialog" || axString(window, kAXSubroleAttribute) == "AXSystemDialog" {
            let title = axTitle(window).trimmingCharacters(in: .whitespacesAndNewlines)
            let hasControls = findFirst(in: window, maxDepth: 10, matching: { element in
                interactiveOrTextRoles.contains(axRole(element))
            }) != nil
            if !title.isEmpty || hasControls {
                return .blockedByDialog(title.isEmpty ? "AXSystemDialog" : title)
            }
        }
    }

    let stdWindows = windows.filter { window in
        axString(window, kAXSubroleAttribute) == "AXStandardWindow"
    }
    for stdWindow in stdWindows {
        if let sheet = findFirst(in: stdWindow, maxDepth: 8, matching: { axRole($0) == "AXSheet" }) {
            let title = axTitle(sheet).trimmingCharacters(in: .whitespacesAndNewlines)
            return .blockedByDialog(title.isEmpty ? "AXSheet" : title)
        }
    }

    if stdWindows.isEmpty {
        return .none
    }
    if stdWindows.count > 1 {
        return .ambiguous(stdWindows.count)
    }
    if let mainWindow = asAXElement(axCopy(appElement, kAXMainWindowAttribute)),
       axString(mainWindow, kAXSubroleAttribute) == "AXStandardWindow" {
        return .ok(mainWindow)
    }
    return .ok(stdWindows[0])
}

private func primaryWindow(for app: NSRunningApplication) -> AXUIElement? {
    if case .ok(let window) = lookupPrimaryWindow(for: app) {
        return window
    }
    return nil
}

private func walkElements(
    root: AXUIElement,
    maxDepth: Int = 18,
    maxNodes: Int = maxWalkNodes,
    skipSubtree: ((AXUIElement) -> Bool)? = nil,
    visit: (AXUIElement, Int) -> Bool
) {
    var stack: [(AXUIElement, Int)] = [(root, 0)]
    var seen = 0
    while !stack.isEmpty && seen < maxNodes {
        let (element, depth) = stack.removeLast()
        seen += 1
        if !visit(element, depth) { return }
        if depth >= maxDepth { continue }
        if let skipSubtree, skipSubtree(element) { continue }
        let children = axChildren(element)
        if !children.isEmpty {
            for child in children.reversed() {
                stack.append((child, depth + 1))
            }
        }
    }
}

private func findFirst(
    in root: AXUIElement,
    maxDepth: Int = 18,
    skipSubtree: ((AXUIElement) -> Bool)? = nil,
    matching predicate: (AXUIElement) -> Bool
) -> AXUIElement? {
    var found: AXUIElement?
    walkElements(root: root, maxDepth: maxDepth, skipSubtree: skipSubtree) { element, _ in
        if predicate(element) {
            found = element
            return false
        }
        return true
    }
    return found
}

private func isSidebarOutline(_ element: AXUIElement) -> Bool {
    guard axRole(element) == "AXOutline" else { return false }
    let desc = axDesc(element)
    return desc == "\u{8fb9}\u{680f}" || desc.lowercased().contains("sidebar")
}

private struct ControlError: Error {
    let reason: String
}

private func locatePanes(in window: AXUIElement) -> (sidebar: AXUIElement?, content: AXUIElement?) {
    guard let split = findFirst(in: window, maxDepth: 6, matching: { axRole($0) == "AXSplitGroup" }) else {
        return (nil, window)
    }
    let children = axChildren(split)
    var sidebar: AXUIElement?
    var content: AXUIElement?
    for child in children {
        let role = axRole(child)
        if role == "AXSplitter" { continue }
        if sidebar == nil && findFirst(in: child, maxDepth: 4, matching: isSidebarOutline) != nil {
            sidebar = child
        } else if content == nil && findFirst(in: child, maxDepth: 6, matching: {
            let cid = axID($0)
            return axRole($0) == "AXTextArea"
                || cid == "chat-input-mode-ask"
                || cid == "tab_stop_model_selector"
                || cid == "agent_gemini_takeover_cta"
        }) != nil {
            content = child
        }
    }
    if content == nil {
        content = children.last(where: { child in
            guard axRole(child) != "AXSplitter" else { return false }
            if let sidebar, CFEqual(child, sidebar) { return false }
            return true
        }) ?? window
    }
    return (sidebar, content)
}

private func cleanModelLabel(_ raw: String) -> String {
    var label = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    let suffixes = [
        "\u{ff0c}\u{9009}\u{62e9}\u{6a21}\u{578b}",
        ", select model",
        ", choose model",
        "\u{ff0c}\u{5207}\u{6362}\u{6a21}\u{578b}",
    ]
    for suffix in suffixes {
        if label.hasSuffix(suffix) {
            label = String(label.dropLast(suffix.count)).trimmingCharacters(in: .whitespacesAndNewlines)
        } else if let range = label.range(of: suffix, options: .caseInsensitive) {
            if range.upperBound == label.endIndex {
                label = String(label[..<range.lowerBound]).trimmingCharacters(in: .whitespacesAndNewlines)
            }
        }
    }
    return label
}

private func readModelLabel(in window: AXUIElement) -> String {
    guard let selector = findFirst(in: window, maxDepth: 16, skipSubtree: isSidebarOutline, matching: {
        axID($0) == "tab_stop_model_selector"
    }) else {
        return ""
    }
    let desc = axDesc(selector)
    if !desc.isEmpty { return cleanModelLabel(desc) }
    let title = axTitle(selector)
    if !title.isEmpty { return cleanModelLabel(title) }
    return cleanModelLabel(axString(selector, kAXValueAttribute))
}

private func isTempChatActive(in window: AXUIElement) -> Bool {
    if let tempButton = findFirst(in: window, maxDepth: 10, skipSubtree: isSidebarOutline, matching: {
        axID($0) == "tempChat_button"
    }) {
        let help = axHelp(tempButton).lowercased()
        if help.contains("\u{9000}\u{51fa}\u{4e34}\u{65f6}\u{5bf9}\u{8bdd}")
            || help.contains("exit temporary")
            || help.contains("leave temporary")
            || help.contains("exit temp") {
            return true
        }
    }
    if let (_, contentPane) = Optional(locatePanes(in: window)),
       let pane = contentPane,
       let composer = findComposer(in: pane) {
        let ph = axPlaceholder(composer).lowercased()
        if ph.contains("\u{901a}\u{8fc7}\u{4e34}\u{65f6}\u{5bf9}\u{8bdd}\u{63d0}\u{95ee}")
            || ph.contains("temporary chat")
            || ph.contains("temp chat") {
            return true
        }
    }
    return false
}

private func isAgentHome(in window: AXUIElement) -> Bool {
    if findFirst(in: window, maxDepth: 16, skipSubtree: isSidebarOutline, matching: {
        axID($0) == "agent_gemini_takeover_cta"
    }) != nil {
        return true
    }
    if let pane = locatePanes(in: window).content,
       let composer = findComposer(in: pane) {
        let help = axHelp(composer).lowercased()
        if help.contains("\u{5173}\u{8054}\u{5e94}\u{7528}")
            || help.contains("connected apps")
            || help.contains("\u{8f93}\u{5165} @ \u{53ef}\u{6307}\u{5b9a}") {
            return true
        }
    }
    return false
}

private func readObservedMode(in window: AXUIElement) -> String {
    let askButton = findFirst(in: window, maxDepth: 16, skipSubtree: isSidebarOutline) {
        axID($0) == "chat-input-mode-ask"
    }
    let assignButton = findFirst(in: window, maxDepth: 16, skipSubtree: isSidebarOutline) {
        axID($0) == "chat-input-mode-assign"
    }
    if let askButton, axBool(askButton, "AXSelected") == true {
        return "ask"
    }
    if let assignButton, axBool(assignButton, "AXSelected") == true {
        return "assign"
    }
    if let askButton, axBool(askButton, kAXValueAttribute) == true {
        return "ask"
    }
    if let assignButton, axBool(assignButton, kAXValueAttribute) == true {
        return "assign"
    }
    if askButton == nil && assignButton == nil {
        if isTempChatActive(in: window) {
            return "ask"
        }
        if isAgentHome(in: window) {
            return "agent_home"
        }
    }
    return "unknown"
}

private func findComposer(in contentPane: AXUIElement) -> AXUIElement? {
    findFirst(in: contentPane, maxDepth: 14, skipSubtree: isSidebarOutline) {
        axRole($0) == "AXTextArea"
    }
}

private func checkComposerEmptyForSend(_ composer: AXUIElement) -> String? {
    var raw: CFTypeRef?
    let status = AXUIElementCopyAttributeValue(composer, kAXValueAttribute as CFString, &raw)
    if status == .noValue {
        return nil
    }
    guard status == .success, let rawValue = raw else {
        return "composer_value_unreadable"
    }
    let text: String
    if let value = rawValue as? String {
        text = value
    } else if let attributed = rawValue as? NSAttributedString {
        text = attributed.string
    } else {
        return "composer_value_unreadable"
    }
    if !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
        return "composer_has_draft"
    }
    return nil
}

private func clearDraft(_ composer: AXUIElement, prompt: String, expectedPID: pid_t) {
    var pid: pid_t = 0
    guard AXUIElementGetPid(composer, &pid) == .success,
          pid == expectedPID,
          findGeminiApp()?.processIdentifier == expectedPID,
          let cur = axText(composer, kAXValueAttribute),
          cur == prompt else { return }
    _ = AXUIElementSetAttributeValue(composer, kAXValueAttribute as CFString, "" as CFTypeRef)
}

private func findModelStepMenuItem(
    for app: NSRunningApplication,
    titles: [String],
    cmdChar targetCmdChar: String
) -> AXUIElement? {
    let appElement = AXUIElementCreateApplication(app.processIdentifier)
    guard let menuBar = asAXElement(axCopy(appElement, kAXMenuBarAttribute)) else { return nil }
    return findFirst(in: menuBar, maxDepth: 5) { element in
        guard axRole(element) == "AXMenuItem" else { return false }
        let title = axTitle(element)
        if titles.contains(title) { return true }
        let cmdChar = axString(element, "AXMenuItemCmdChar")
        return cmdChar == targetCmdChar && (title.contains("\u{6a21}\u{578b}") || title.lowercased().contains("model"))
    }
}

private func truncate(_ text: String, limit: Int = 80) -> String {
    let single = text.replacingOccurrences(of: "\n", with: " ")
        .replacingOccurrences(of: "\r", with: " ")
        .trimmingCharacters(in: .whitespacesAndNewlines)
    if single.count <= limit { return single }
    return String(single.prefix(limit))
}

private func safeReadPromptFile(path: String) -> Result<String, ControlError> {
    let fd = Darwin.open(path, O_RDONLY | O_NOFOLLOW)
    if fd < 0 {
        return .failure(ControlError(reason: "cannot_open_prompt_file"))
    }
    defer { Darwin.close(fd) }

    var st = stat()
    if Darwin.fstat(fd, &st) != 0 {
        return .failure(ControlError(reason: "cannot_stat_prompt_file"))
    }
    if (st.st_mode & S_IFMT) != S_IFREG {
        return .failure(ControlError(reason: "prompt_file_not_regular"))
    }
    if st.st_nlink != 1 {
        return .failure(ControlError(reason: "prompt_file_hardlinked"))
    }
    if st.st_size <= 0 {
        return .failure(ControlError(reason: "prompt_file_empty"))
    }
    if st.st_size > off_t(maxPromptBytes) {
        return .failure(ControlError(reason: "prompt_file_too_large"))
    }

    var buffer = Data(capacity: Int(st.st_size))
    var chunk = [UInt8](repeating: 0, count: 16384)
    while buffer.count <= maxPromptBytes {
        let count = Darwin.read(fd, &chunk, chunk.count)
        if count > 0 {
            buffer.append(contentsOf: chunk[0..<count])
        } else if count == 0 {
            break
        } else if errno == EINTR {
            continue
        } else {
            return .failure(ControlError(reason: "prompt_file_read_error"))
        }
    }
    if buffer.count > maxPromptBytes {
        return .failure(ControlError(reason: "prompt_file_too_large"))
    }
    guard let text = String(data: buffer, encoding: .utf8) else {
        return .failure(ControlError(reason: "prompt_file_invalid_utf8"))
    }
    let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
    if trimmed.isEmpty {
        return .failure(ControlError(reason: "prompt_file_empty"))
    }
    return .success(text)
}

private func parseFilterLabel(from rawDesc: String) -> String {
    let trimmed = rawDesc.trimmingCharacters(in: .whitespacesAndNewlines)
    if let open = trimmed.firstIndex(of: "\u{201c}"),
       let close = trimmed[trimmed.index(after: open)...].firstIndex(of: "\u{201d}") {
        return String(trimmed[trimmed.index(after: open)..<close])
    }
    if let open = trimmed.firstIndex(of: "\""),
       let close = trimmed[trimmed.index(after: open)...].firstIndex(of: "\"") {
        return String(trimmed[trimmed.index(after: open)..<close])
    }
    return trimmed
}

private func handleModeStatus() -> Never {
    let trusted = AXIsProcessTrusted()
    let front = frontmostAppInfo()
    let locked = isScreenLocked()
    guard let app = findGeminiApp() else {
        emitJSON([
            "ok": true,
            "version": helperVersion,
            "ax_trusted": trusted,
            "gemini_running": false,
            "observed_mode": "unknown",
            "model_label": "",
            "composer_placeholder": "",
            "temp_chat_available": false,
            "mini_chat_available": false,
            "frontmost_name": front.name,
            "frontmost_pid": Int(front.pid),
            "screen_locked": locked,
        ])
    }
    guard trusted, let window = primaryWindow(for: app) else {
        emitJSON([
            "ok": trusted,
            "version": helperVersion,
            "ax_trusted": trusted,
            "gemini_running": true,
            "observed_mode": "unknown",
            "model_label": "",
            "composer_placeholder": "",
            "temp_chat_available": false,
            "mini_chat_available": false,
            "frontmost_name": front.name,
            "frontmost_pid": Int(front.pid),
            "screen_locked": locked,
        ])
    }
    let (_, contentPane) = locatePanes(in: window)
    let mode = readObservedMode(in: window)
    let modelLabel = readModelLabel(in: window)
    let composerPlaceholder = contentPane.flatMap(findComposer).map(axPlaceholder) ?? ""
    let hasTempChat = findFirst(in: window, maxDepth: 10, skipSubtree: isSidebarOutline) {
        axID($0) == "tempChat_button"
    } != nil
    let hasMiniChat = findFirst(in: window, maxDepth: 10, skipSubtree: isSidebarOutline) {
        axID($0) == "collapse_button"
    } != nil
    emitJSON([
        "ok": true,
        "version": helperVersion,
        "ax_trusted": trusted,
        "gemini_running": true,
        "observed_mode": mode,
        "model_label": modelLabel,
        "composer_placeholder": composerPlaceholder,
        "temp_chat_available": hasTempChat,
        "mini_chat_available": hasMiniChat,
        "frontmost_name": front.name,
        "frontmost_pid": Int(front.pid),
        "screen_locked": locked,
    ])
}

private func requireRunningApp() -> NSRunningApplication {
    guard AXIsProcessTrusted() else {
        emitJSON(["ok": false, "error": "ax_not_trusted"], exitCode: 1)
    }
    guard let app = findGeminiApp() else {
        emitJSON(["ok": false, "error": "gemini_not_running"], exitCode: 1)
    }
    return app
}

private func requireLiveWindow() -> (NSRunningApplication, AXUIElement) {
    let app = requireRunningApp()
    guard let window = primaryWindow(for: app) else {
        emitJSON(["ok": false, "error": "gemini_window_not_found"], exitCode: 1)
    }
    return (app, window)
}

private func requireLiveWindowResult() -> (NSRunningApplication, AXUIElement) {
    guard AXIsProcessTrusted() else {
        emitJSON(["ok": false, "error": "ax_not_trusted"], exitCode: 1)
    }
    if isScreenLocked() {
        emitJSON(["ok": false, "error": "screen_locked"], exitCode: 1)
    }
    guard let app = findGeminiApp() else {
        emitJSON(["ok": false, "error": "gemini_not_running"], exitCode: 1)
    }
    switch lookupPrimaryWindow(for: app) {
    case .ok(let window):
        return (app, window)
    case .none:
        emitJSON(["ok": false, "error": "gemini_window_not_found"], exitCode: 1)
    case .ambiguous(let count):
        emitJSON(["ok": false, "error": "ambiguous_window", "window_count": count], exitCode: 1)
    case .blockedByDialog(let reason):
        emitJSON(["ok": false, "error": "blocked_by_dialog", "detail": reason], exitCode: 1)
    }
}

private func matchesViewSignature(_ view: String, in window: AXUIElement) -> Bool {
    let contentPane = locatePanes(in: window).content ?? window
    func hasTextAreaDesc(containing needles: [String]) -> Bool {
        findFirst(in: contentPane, maxDepth: 16, skipSubtree: isSidebarOutline, matching: { element in
            guard axRole(element) == "AXTextArea" else { return false }
            let desc = axDesc(element).lowercased()
            return needles.contains(where: { desc.contains($0.lowercased()) })
        }) != nil
    }
    func hasButtonDesc(_ target: String) -> Bool {
        findFirst(in: contentPane, maxDepth: 16, skipSubtree: isSidebarOutline, matching: { element in
            axRole(element) == "AXButton" && axDesc(element) == target
        }) != nil
    }
    func hasAnyButtonDesc(_ targets: [String]) -> Bool {
        findFirst(in: contentPane, maxDepth: 16, skipSubtree: isSidebarOutline, matching: { element in
            axRole(element) == "AXButton" && targets.contains(axDesc(element))
        }) != nil
    }

    switch view {
    case "images":
        return hasTextAreaDesc(containing: ["\u{521b}\u{4f5c}\u{7684}\u{56fe}\u{7247}", "Describe an image"])
    case "videos":
        if hasTextAreaDesc(containing: [
            "\u{63cf}\u{8ff0}\u{8981}\u{521b}\u{4f5c}\u{7684}\u{89c6}\u{9891}",
            "\u{521b}\u{4f5c}\u{7684}\u{89c6}\u{9891}",
            "\u{63cf}\u{8ff0}\u{8981}\u{751f}\u{6210}\u{7684} GIF",
            "\u{751f}\u{6210}\u{7684} GIF",
            "Describe a video",
            "Describe a GIF",
        ]) {
            return true
        }
        return hasAnyButtonDesc(["\u{89c6}\u{9891}\u{5bbd}\u{9ad8}\u{6bd4}", "Video aspect ratio", "Aspect ratio"])
            && hasAnyButtonDesc(["\u{89c6}\u{9891}\u{683c}\u{5f0f}", "Video format", "Format"])
    case "agent":
        if findFirst(in: contentPane, maxDepth: 16, skipSubtree: isSidebarOutline, matching: { element in
            let identifier = axID(element)
            return identifier == "your_gemini_current_task_pill_accessibility"
                || identifier == "your_gemini_presence_spark"
        }) != nil {
            return true
        }
        let taskComposer = findFirst(in: contentPane, maxDepth: 16, skipSubtree: isSidebarOutline, matching: { element in
            axRole(element) == "AXTextArea"
                && axDesc(element) == "\u{63a5}\u{4e0b}\u{6765}\u{505a}\u{4ec0}\u{4e48}\u{ff1f}"
        }) != nil
        return taskComposer || (hasButtonDesc("\u{5bf9}\u{8bdd}") && hasButtonDesc("\u{4efb}\u{52a1}"))
    default:
        return false
    }
}

private func findOpenMenus(in window: AXUIElement) -> [AXUIElement] {
    var menus: [AXUIElement] = []
    walkElements(root: window, maxDepth: 20) { element, _ in
        let role = axRole(element)
        if role == "AXMenu" || role == "AXPopover" {
            menus.append(element)
        }
        return true
    }
    return menus
}

private func ensureNoOpenMenus(
    for app: NSRunningApplication,
    allowFocus: Bool,
    timeoutSec: Double = 1.0
) -> Bool {
    let deadline = Date().addingTimeInterval(max(0.0, timeoutSec))
    while true {
        guard case .ok(let window) = lookupPrimaryWindow(for: app) else {
            return false
        }
        let openMenus = findOpenMenus(in: window)
        if openMenus.isEmpty {
            return true
        }
        for menu in openMenus {
            _ = AXUIElementPerformAction(menu, kAXCancelAction as CFString)
        }
        Thread.sleep(forTimeInterval: 0.08)
        if case .ok(let freshWindow) = lookupPrimaryWindow(for: app),
           findOpenMenus(in: freshWindow).isEmpty {
            return true
        }
        // Escape is a global key event to Gemini's PID: only permitted when the
        // caller explicitly allowed focus and Gemini is genuinely frontmost.
        if allowFocus, frontmostAppInfo().pid == app.processIdentifier {
            _ = postKeyToPID(app.processIdentifier, virtualKey: 53)
        }
        if Date() >= deadline {
            break
        }
        Thread.sleep(forTimeInterval: 0.08)
    }
    guard case .ok(let window) = lookupPrimaryWindow(for: app) else {
        return false
    }
    return findOpenMenus(in: window).isEmpty
}

private func isKnownNavButton(desc: String, id: String) -> Bool {
    if id == "sidebar_header_search" || id == "sidebar_toggle" { return true }
    for entry in navViewMap {
        if entry.descs.contains(desc) { return true }
    }
    return false
}

private func handleSidebarList() -> Never {
    let (_, window) = requireLiveWindow()
    let (sidebarPane, _) = locatePanes(in: window)
    guard let sidebar = sidebarPane else {
        emitJSON([
            "ok": false,
            "nav_items": [] as [[String: Any]],
            "notebooks": [] as [[String: Any]],
            "conversations": [] as [[String: Any]],
            "filter_label": "",
            "error": "sidebar_not_found",
        ], exitCode: 1)
    }

    var navItems: [[String: Any]] = []
    var notebooks: [[String: Any]] = []
    var conversations: [[String: Any]] = []
    var filterLabel = ""
    var seenNavKeys = Set<String>()

    let attrs = [kAXRoleAttribute, "AXIdentifier", kAXDescriptionAttribute, kAXHelpAttribute]
    walkElements(root: sidebar, maxDepth: 12) { element, _ in
        guard let values = axMultiStrings(element, attrs), values[0] == "AXButton" else {
            return true
        }
        let identifier = values[1]
        let desc = values[2]
        let help = values[3]

        if identifier == "sidebar.taskFilterMenu" {
            filterLabel = parseFilterLabel(from: desc)
            return true
        }
        if identifier == "newNotebookButton" || identifier.hasPrefix("notebooks/") {
            notebooks.append([
                "id": identifier,
                "desc": desc,
            ])
            return true
        }
        if identifier.hasPrefix("sidebar.conversation.c_") {
            let lowered = desc.lowercased()
            let pinned = desc.contains("\u{7f6e}\u{9876}") || desc.contains("\u{56fa}\u{5b9a}") || lowered.contains("pinned")
            let ready = desc.contains("\u{5c31}\u{7eea}") || lowered.contains("ready")
            conversations.append([
                "id": identifier,
                "desc": desc,
                "pinned": pinned,
                "ready": ready,
            ])
            return true
        }
        if isKnownNavButton(desc: desc, id: identifier) {
            let dedupKey = "\(identifier)|\(desc)"
            if !seenNavKeys.contains(dedupKey) {
                seenNavKeys.insert(dedupKey)
                navItems.append([
                    "id": identifier,
                    "desc": desc,
                    "help": help,
                ])
            }
        }
        return true
    }

    emitJSON([
        "ok": true,
        "nav_items": navItems,
        "notebooks": notebooks,
        "conversations": conversations,
        "filter_label": filterLabel,
    ])
}

private func handleModelRead() -> Never {
    let (_, window) = requireLiveWindow()
    let label = readModelLabel(in: window)
    emitJSON([
        "ok": !label.isEmpty,
        "model_label": label,
    ], exitCode: label.isEmpty ? 1 : 0)
}

private func handleModelStep(
    titles: [String],
    cmdChar: String,
    allowSelectorFallback: Bool,
    notFoundError: String
) -> Never {
    let (app, window) = requireLiveWindow()
    let beforeLabel = readModelLabel(in: window)

    guard let menuItem = findModelStepMenuItem(for: app, titles: titles, cmdChar: cmdChar),
          axBool(menuItem, kAXEnabledAttribute) == true else {
        emitJSON([
            "ok": false,
            "before_label": beforeLabel,
            "after_label": beforeLabel,
            "changed": false,
            "error": "menu_item_unavailable_or_disabled",
        ], exitCode: 1)
    }

    var triggered = (safePress(menuItem) == .success)
    if !triggered, allowSelectorFallback, let selector = findFirst(in: window, maxDepth: 16, skipSubtree: isSidebarOutline, matching: {
        axID($0) == "tab_stop_model_selector"
    }) {
        if safePress(selector) == .success {
            triggered = true
        }
    }

    guard triggered else {
        emitJSON([
            "ok": false,
            "before_label": beforeLabel,
            "after_label": beforeLabel,
            "changed": false,
            "error": notFoundError,
        ], exitCode: 1)
    }

    var afterLabel = beforeLabel
    let deadline = Date().addingTimeInterval(1.2)
    while Date() < deadline {
        Thread.sleep(forTimeInterval: 0.15)
        let candidate = readModelLabel(in: window)
        if !candidate.isEmpty {
            afterLabel = candidate
            if afterLabel != beforeLabel { break }
        }
    }
    let changed = !beforeLabel.isEmpty && !afterLabel.isEmpty && beforeLabel != afterLabel
    emitJSON([
        "ok": changed,
        "before_label": beforeLabel,
        "after_label": afterLabel,
        "changed": changed,
        "error": changed ? "" : "model_label_not_changed",
    ], exitCode: changed ? 0 : 1)
}

private func handleModelNext() -> Never {
    handleModelStep(
        titles: ["\u{4e0b}\u{4e00}\u{4e2a}\u{6a21}\u{578b}", "Next Model", "Next model"],
        cmdChar: "]",
        allowSelectorFallback: false,
        notFoundError: "menu_item_unavailable_or_disabled"
    )
}

private func handleModelPrev() -> Never {
    handleModelStep(
        titles: ["\u{4e0a}\u{4e00}\u{4e2a}\u{6a21}\u{578b}", "Previous Model", "Previous model"],
        cmdChar: "[",
        allowSelectorFallback: false,
        notFoundError: "menu_item_unavailable_or_disabled"
    )
}

private func findSidebarFilterButton(in sidebar: AXUIElement) -> AXUIElement? {
    findFirst(in: sidebar, maxDepth: 12) { element in
        axRole(element) == "AXButton" && axID(element) == "sidebar.taskFilterMenu"
    }
}

private func matchesFilterTarget(label: String, action: String) -> Bool {
    let normalized = label.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    switch action {
    case "all":
        return normalized == "\u{5168}\u{90e8}" || normalized == "all"
    case "needs-attention":
        return normalized == "\u{9700}\u{8981}\u{6ce8}\u{610f}" || normalized == "needs attention"
    case "ready":
        return normalized == "\u{51c6}\u{5907}\u{5c31}\u{7eea}" || normalized == "ready"
    case "in-progress":
        return normalized == "\u{8fdb}\u{884c}\u{4e2d}" || normalized == "in progress"
    default:
        return false
    }
}

private func findFilterMenuItem(
    for app: NSRunningApplication,
    window: AXUIElement,
    button: AXUIElement,
    action: String
) -> AXUIElement? {
    let isContainer: (AXUIElement) -> Bool = { element in
        let role = axRole(element)
        return role == "AXMenu" || role == "AXPopover"
    }
    let itemPredicate: (AXUIElement) -> Bool = { element in
        let role = axRole(element)
        guard role == "AXMenuItem" || role == "AXButton" else { return false }
        if matchesFilterTarget(label: axTitle(element), action: action) { return true }
        return matchesFilterTarget(label: axDesc(element), action: action)
    }
    func findItemInContainers(inside root: AXUIElement, maxDepth: Int) -> AXUIElement? {
        var containers: [AXUIElement] = []
        walkElements(root: root, maxDepth: maxDepth) { element, _ in
            if isContainer(element) { containers.append(element) }
            return true
        }
        for container in containers {
            if let item = findFirst(in: container, maxDepth: maxDepth, matching: itemPredicate) {
                return item
            }
        }
        return nil
    }
    for child in axChildren(button) where isContainer(child) {
        if let item = findFirst(in: child, maxDepth: 10, matching: itemPredicate) {
            return item
        }
    }
    if let item = findItemInContainers(inside: button, maxDepth: 8) {
        return item
    }
    if let menu = findOpenFilterMenu(for: app, window: window, button: button),
       let item = findFirst(in: menu, maxDepth: 10, matching: itemPredicate) {
        return item
    }
    let appElement = AXUIElementCreateApplication(app.processIdentifier)
    if let windows = axCopy(appElement, kAXWindowsAttribute) as? [AXUIElement] {
        for win in windows where !CFEqual(win, window) {
            if let item = findItemInContainers(inside: win, maxDepth: 16) {
                return item
            }
        }
    }
    for child in axChildren(appElement) where isContainer(child) {
        if let item = findFirst(in: child, maxDepth: 10, matching: itemPredicate) {
            return item
        }
    }
    return findItemInContainers(inside: window, maxDepth: 16)
}

private func findOpenFilterMenu(
    for app: NSRunningApplication,
    window: AXUIElement,
    button: AXUIElement
) -> AXUIElement? {
    let isMenuOrPopover: (AXUIElement) -> Bool = { element in
        let role = axRole(element)
        return role == "AXMenu" || role == "AXPopover"
    }
    for child in axChildren(button) where isMenuOrPopover(child) {
        return child
    }
    if let menu = findFirst(in: button, maxDepth: 16, matching: isMenuOrPopover) {
        return menu
    }
    let appElement = AXUIElementCreateApplication(app.processIdentifier)
    for child in axChildren(appElement) where isMenuOrPopover(child) {
        return child
    }
    if let sidebar = locatePanes(in: window).sidebar,
       let menu = findFirst(in: sidebar, maxDepth: 16, matching: isMenuOrPopover) {
        return menu
    }
    if let windows = axCopy(appElement, kAXWindowsAttribute) as? [AXUIElement] {
        for win in windows where !CFEqual(win, window) {
            if isMenuOrPopover(win) { return win }
            if let menu = findFirst(in: win, maxDepth: 16, matching: isMenuOrPopover) {
                return menu
            }
        }
    }
    return findFirst(in: window, maxDepth: 16, matching: isMenuOrPopover)
}

private func dismissOpenFilterMenu(
    for app: NSRunningApplication,
    window: AXUIElement,
    button: AXUIElement,
    item: AXUIElement? = nil
) {
    let activeWindow = primaryWindow(for: app) ?? window
    var candidateMenu: AXUIElement?
    if let item {
        var current: AXUIElement? = item
        for _ in 0..<8 {
            guard let node = current,
                  let parent = asAXElement(axCopy(node, kAXParentAttribute)) else { break }
            let role = axRole(parent)
            if role == "AXMenu" || role == "AXPopover" {
                candidateMenu = parent
                break
            }
            current = parent
        }
    }
    if candidateMenu == nil {
        candidateMenu = findOpenFilterMenu(for: app, window: activeWindow, button: button)
    }
    guard let menu = candidateMenu else { return }
    if axActions(menu).contains(kAXCancelAction as String),
       AXUIElementPerformAction(menu, kAXCancelAction as CFString) == .success {
        return
    }
    guard frontmostAppInfo().pid == app.processIdentifier else { return }
    let closeDeadline = Date().addingTimeInterval(0.4)
    while Date() < closeDeadline {
        if findOpenFilterMenu(for: app, window: activeWindow, button: button) == nil {
            return
        }
        Thread.sleep(forTimeInterval: 0.05)
    }
    guard findOpenFilterMenu(for: app, window: activeWindow, button: button) != nil else { return }
    guard frontmostAppInfo().pid == app.processIdentifier else { return }
    _ = postKeyToPID(app.processIdentifier, virtualKey: 53)
}

private func handleSidebarFilter(action: String) -> Never {
    let (app, window) = requireLiveWindow()
    guard let sidebar = locatePanes(in: window).sidebar else {
        emitJSON(["ok": false, "error": "sidebar_not_found"], exitCode: 1)
    }
    guard let filterButton = findSidebarFilterButton(in: sidebar) else {
        emitJSON(["ok": false, "error": "sidebar_filter_button_not_found"], exitCode: 1)
    }
    let previousLabel = parseFilterLabel(from: axDesc(filterButton))
    if action == "status" {
        emitJSON([
            "ok": true,
            "filter_label": previousLabel,
        ])
    }
    if matchesFilterTarget(label: previousLabel, action: action) {
        emitJSON([
            "ok": true,
            "filter_label": previousLabel,
            "previous_label": previousLabel,
            "changed": false,
        ])
    }
    let openStatus = safePress(filterButton)
    guard openStatus == .success || openStatus == .cannotComplete || openStatus == .attributeUnsupported else {
        emitJSON([
            "ok": false,
            "filter_label": previousLabel,
            "previous_label": previousLabel,
            "changed": false,
            "error": "filter_menu_press_failed_\(openStatus.rawValue)",
        ], exitCode: 1)
    }

    var menuItem: AXUIElement?
    let menuDeadline = Date().addingTimeInterval(1.0)
    while Date() < menuDeadline {
        Thread.sleep(forTimeInterval: 0.1)
        let activeWindow = primaryWindow(for: app) ?? window
        if let found = findFilterMenuItem(for: app, window: activeWindow, button: filterButton, action: action) {
            menuItem = found
            break
        }
    }
    guard let targetItem = menuItem else {
        dismissOpenFilterMenu(for: app, window: window, button: filterButton)
        emitJSON([
            "ok": false,
            "filter_label": previousLabel,
            "previous_label": previousLabel,
            "changed": false,
            "error": "filter_menu_item_not_found",
        ], exitCode: 1)
    }
    let pickStatus = safePress(targetItem)
    guard pickStatus == .success || pickStatus == .cannotComplete || pickStatus == .attributeUnsupported else {
        dismissOpenFilterMenu(for: app, window: window, button: filterButton, item: targetItem)
        emitJSON([
            "ok": false,
            "filter_label": previousLabel,
            "previous_label": previousLabel,
            "changed": false,
            "error": "filter_menu_item_press_failed_\(pickStatus.rawValue)",
        ], exitCode: 1)
    }

    var afterLabel = previousLabel
    let verifyDeadline = Date().addingTimeInterval(1.0)
    while Date() < verifyDeadline {
        Thread.sleep(forTimeInterval: 0.1)
        if let freshWindow = primaryWindow(for: app),
           let freshSidebar = locatePanes(in: freshWindow).sidebar,
           let freshButton = findSidebarFilterButton(in: freshSidebar) {
            let candidate = parseFilterLabel(from: axDesc(freshButton))
            afterLabel = candidate
            if matchesFilterTarget(label: candidate, action: action) {
                break
            }
        }
    }
    let verified = matchesFilterTarget(label: afterLabel, action: action)
    let changed = afterLabel != previousLabel
    if !verified {
        emitJSON([
            "ok": false,
            "filter_label": afterLabel,
            "previous_label": previousLabel,
            "changed": changed,
            "error": "filter_not_verified",
        ], exitCode: 1)
    }
    emitJSON([
        "ok": true,
        "filter_label": afterLabel,
        "previous_label": previousLabel,
        "changed": changed,
    ])
}

private func handleSidebarToggle() -> Never {
    let (app, window) = requireLiveWindow()
    let sidebarBefore = (locatePanes(in: window).sidebar != nil)
    guard let toggleButton = findFirst(in: window, maxDepth: 16, skipSubtree: isSidebarOutline, matching: {
        axRole($0) == "AXButton" && axID($0) == "sidebar_toggle"
    }) else {
        emitJSON([
            "ok": false,
            "sidebar_before": sidebarBefore,
            "sidebar_after": sidebarBefore,
            "changed": false,
            "error": "sidebar_toggle_not_found",
        ], exitCode: 1)
    }
    let status = safePress(toggleButton)
    guard status == .success else {
        emitJSON([
            "ok": false,
            "sidebar_before": sidebarBefore,
            "sidebar_after": sidebarBefore,
            "changed": false,
            "error": "sidebar_toggle_press_failed_\(status.rawValue)",
        ], exitCode: 1)
    }
    var sidebarAfter = sidebarBefore
    let deadline = Date().addingTimeInterval(0.8)
    while Date() < deadline {
        Thread.sleep(forTimeInterval: 0.1)
        let freshWindow = primaryWindow(for: app) ?? window
        sidebarAfter = (locatePanes(in: freshWindow).sidebar != nil)
        if sidebarAfter != sidebarBefore {
            break
        }
    }
    let changed = (sidebarAfter != sidebarBefore)
    emitJSON([
        "ok": changed,
        "sidebar_before": sidebarBefore,
        "sidebar_after": sidebarAfter,
        "changed": changed,
        "error": changed ? "" : "sidebar_toggle_not_verified",
    ], exitCode: changed ? 0 : 1)
}

private func findNavButton(forView view: String, in sidebar: AXUIElement) -> AXUIElement? {
    guard let entry = navViewMap.first(where: { $0.key == view }) else { return nil }
    return findFirst(in: sidebar, maxDepth: 12) { element in
        guard axRole(element) == "AXButton" else { return false }
        let desc = axDesc(element)
        return entry.descs.contains(desc)
    }
}

private func contentFingerprint(in window: AXUIElement) -> [String] {
    guard let contentPane = locatePanes(in: window).content else { return [] }
    let attrs = [kAXRoleAttribute, "AXIdentifier", kAXDescriptionAttribute]
    var items: [String] = []
    walkElements(root: contentPane, maxDepth: 8, maxNodes: 150, skipSubtree: isSidebarOutline) { element, _ in
        if items.count >= 12 { return false }
        guard let values = axMultiStrings(element, attrs) else { return true }
        let role = values[0]
        let identifier = values[1]
        let desc = truncate(values[2], limit: 32)
        if structuralProbeRoles.contains(role) && (!identifier.isEmpty || !desc.isEmpty) {
            items.append("\(role)|\(identifier)|\(desc)")
        }
        return true
    }
    return items
}

private func pressAXRowFallback(_ button: AXUIElement) {
    guard let cell = asAXElement(axCopy(button, kAXParentAttribute)) else { return }
    // Parent may be an intermediate group or the row itself.
    var current: AXUIElement? = cell
    for _ in 0..<4 {
        guard let node = current else { return }
        if axRole(node) == "AXRow" {
            if axActions(node).contains("AXShowDefaultUI") {
                _ = AXUIElementPerformAction(node, "AXShowDefaultUI" as CFString)
            }
            _ = AXUIElementSetAttributeValue(node, kAXSelectedAttribute as CFString, kCFBooleanTrue)
            return
        }
        current = asAXElement(axCopy(node, kAXParentAttribute))
    }
}

private func pressNavWithFallback(_ button: AXUIElement, in window: AXUIElement, before: [String]) -> AXError {
    let status = safePress(button)
    if status == .success { return .success }
    // SwiftUI AXOutline tears down rows synchronously during AXPress on some views,
    // returning -25205/-25200 even though navigation succeeded. Only accept a
    // changed content fingerprint, never the mere presence of sidebar buttons.
    if status == .attributeUnsupported || status == .failure || status == .actionUnsupported {
        Thread.sleep(forTimeInterval: 0.45)
        let after = contentFingerprint(in: window)
        if !after.isEmpty && after != before {
            return .success
        }
    }
    pressAXRowFallback(button)
    Thread.sleep(forTimeInterval: 0.35)
    let after = contentFingerprint(in: window)
    if !after.isEmpty && after != before {
        return .success
    }
    return status
}

private func navigateToView(
    _ view: String,
    for app: NSRunningApplication,
    timeoutSec: Double = 3.0
) -> (ok: Bool, error: String) {
    guard navViewMap.contains(where: { $0.key == view }) else {
        return (false, "invalid_view")
    }
    let initialLookup = lookupPrimaryWindow(for: app)
    guard case .ok(let initialWindow) = initialLookup else {
        return (false, windowLookupErrorCode(initialLookup))
    }
    if matchesViewSignature(view, in: initialWindow) {
        return (true, "")
    }
    guard let sidebar = locatePanes(in: initialWindow).sidebar else {
        return (false, "sidebar_not_found")
    }
    guard let button = findNavButton(forView: view, in: sidebar) else {
        return (false, "nav_button_not_found")
    }

    let deadline = Date().addingTimeInterval(max(0.2, timeoutSec))
    let firstStatus = safePress(button)
    let toleratedTeardownStatuses: Set<AXError> = [.attributeUnsupported, .failure]
    guard firstStatus == .success || firstStatus == .cannotComplete || toleratedTeardownStatuses.contains(firstStatus) else {
        return (false, "nav_press_failed_\(firstStatus.rawValue)")
    }

    if firstStatus == .cannotComplete {
        // One explicit retry on -25204, then rely solely on signature polling.
        Thread.sleep(forTimeInterval: 0.12)
        if case .ok(let freshWindow) = lookupPrimaryWindow(for: app),
           let freshSidebar = locatePanes(in: freshWindow).sidebar,
           let retryButton = findNavButton(forView: view, in: freshSidebar) {
            _ = safePress(retryButton)
        } else {
            _ = safePress(button)
        }
    }

    var didRowFallback = false
    let rowFallbackAt = Date().addingTimeInterval(min(0.7, max(0.1, timeoutSec * 0.25)))
    while true {
        // Fresh window lookup on every poll iteration; never reuse stale windows.
        if case .ok(let freshWindow) = lookupPrimaryWindow(for: app) {
            if matchesViewSignature(view, in: freshWindow) {
                return (true, "")
            }
            if !didRowFallback, Date() >= rowFallbackAt {
                didRowFallback = true
                if let freshSidebar = locatePanes(in: freshWindow).sidebar,
                   let freshButton = findNavButton(forView: view, in: freshSidebar) {
                    pressAXRowFallback(freshButton)
                } else {
                    pressAXRowFallback(button)
                }
            }
        }
        if Date() >= deadline {
            break
        }
        Thread.sleep(forTimeInterval: 0.1)
    }

    if case .ok(let finalWindow) = lookupPrimaryWindow(for: app),
       matchesViewSignature(view, in: finalWindow) {
        return (true, "")
    }
    // -25205/-25200 are tolerated above only because this signature poll passed;
    // reaching here means arrival was never verified.
    return (false, "view_navigation_unverified")
}

private func handleViewProbe(view: String, restore: Bool) -> Never {
    guard navViewMap.contains(where: { $0.key == view }) else {
        emitJSON([
            "ok": false,
            "view": view,
            "controls": [] as [[String: Any]],
            "error": "invalid_view",
        ], exitCode: 1)
    }
    let (app, window) = requireLiveWindow()
    let (sidebarPane, _) = locatePanes(in: window)
    guard let sidebar = sidebarPane else {
        emitJSON([
            "ok": false,
            "view": view,
            "controls": [] as [[String: Any]],
            "error": "sidebar_not_found",
        ], exitCode: 1)
    }
    let previousSelectedConvID: String? = findFirst(in: sidebar, maxDepth: 12) { element in
        axRole(element) == "AXButton"
            && axID(element).hasPrefix("sidebar.conversation.c_")
            && axBool(element, "AXSelected") == true
    }.map(axID)

    guard let targetButton = findNavButton(forView: view, in: sidebar) else {
        emitJSON([
            "ok": false,
            "view": view,
            "controls": [] as [[String: Any]],
            "error": "nav_button_not_found",
        ], exitCode: 1)
    }
    let beforeFingerprint = contentFingerprint(in: window)
    let pressStatus = pressNavWithFallback(targetButton, in: window, before: beforeFingerprint)
    guard pressStatus == .success else {
        emitJSON([
            "ok": false,
            "view": view,
            "controls": [] as [[String: Any]],
            "error": "nav_press_failed_\(pressStatus.rawValue)",
        ], exitCode: 1)
    }

    Thread.sleep(forTimeInterval: 0.45)

    let postWindow = primaryWindow(for: app) ?? window
    let (_, contentPane) = locatePanes(in: postWindow)
    var controls: [[String: Any]] = []
    if let contentPane {
        let probeAttrs = [kAXRoleAttribute, "AXIdentifier", kAXDescriptionAttribute, kAXHelpAttribute]
        walkElements(root: contentPane, maxDepth: 10, maxNodes: 600, skipSubtree: isSidebarOutline) { element, _ in
            if controls.count >= maxProbeControls { return false }
            guard let values = axMultiStrings(element, probeAttrs) else { return true }
            let role = values[0]
            guard structuralProbeRoles.contains(role) else { return true }
            let identifier = values[1]
            if identifier.hasPrefix("sidebar.conversation.") || identifier.hasPrefix("notebooks/") {
                return true
            }
            let desc = truncate(values[2], limit: 80)
            let help = truncate(values[3], limit: 80)
            if identifier.isEmpty && desc.isEmpty && help.isEmpty {
                return true
            }
            controls.append([
                "role": role,
                "id": identifier,
                "desc": desc,
                "help": help,
            ])
            return true
        }
    }

    if restore && view != "new-chat" {
        let restoreWindow = primaryWindow(for: app) ?? postWindow
        if let freshSidebar = locatePanes(in: restoreWindow).sidebar {
            if let prevID = previousSelectedConvID,
               let prevButton = findFirst(in: freshSidebar, maxDepth: 12, matching: { axID($0) == prevID }) {
                _ = safePress(prevButton)
                Thread.sleep(forTimeInterval: 0.25)
            } else if let newChatBtn = findNavButton(forView: "new-chat", in: freshSidebar) {
                _ = safePress(newChatBtn)
                Thread.sleep(forTimeInterval: 0.25)
            }
        }
    }

    emitJSON([
        "ok": true,
        "view": view,
        "controls": controls,
    ])
}

private func findStopButton(in contentPane: AXUIElement) -> AXUIElement? {
    let stopIDs: Set<String> = [
        "stop_button",
        "stop-button",
        "stopbutton",
        "chat-input-stop",
        "stop_generating_button",
        "stop-generating-button",
        "stop_response_button",
        "stop-response-button",
    ]
    let stopDescs: Set<String> = [
        "\u{505c}\u{6b62}",
        "\u{505c}\u{6b62}\u{751f}\u{6210}",
        "\u{505c}\u{6b62}\u{56de}\u{7b54}",
        "stop",
        "stop generating",
        "stop response",
    ]
    return findFirst(in: contentPane, maxDepth: 14, skipSubtree: isSidebarOutline) { element in
        guard axRole(element) == "AXButton" else { return false }
        if isForbiddenControl(element) { return false }
        let identifier = axID(element).lowercased()
        if identifier == "tab_stop_model_selector"
            || identifier.hasPrefix("tab_stop")
            || identifier == "tempchat_button"
            || identifier == "collapse_button"
            || identifier == "chat-input-mode-ask"
            || identifier == "chat-input-mode-assign" {
            return false
        }
        if stopIDs.contains(identifier) {
            return true
        }
        let desc = axDesc(element).trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        return stopDescs.contains(desc)
    }
}

private func findSendButton(in contentPane: AXUIElement) -> AXUIElement? {
    findFirst(in: contentPane, maxDepth: 14, skipSubtree: isSidebarOutline) { element in
        guard axRole(element) == "AXButton" && axEnabled(element) else { return false }
        if isForbiddenControl(element) { return false }
        let identifier = axID(element).lowercased()
        if identifier == "tempchat_button"
            || identifier == "collapse_button"
            || identifier == "chat-input-mode-ask"
            || identifier == "chat-input-mode-assign"
            || identifier == "tab_stop_model_selector"
            || identifier == "agent_gemini_takeover_cta" {
            return false
        }
        let desc = axDesc(element).lowercased()
        if identifier.contains("send") || identifier.contains("submit") {
            return true
        }
        return desc == "\u{53d1}\u{9001}"
            || desc == "\u{63d0}\u{4ea4}"
            || desc.contains("\u{53d1}\u{9001}\u{63d0}\u{793a}")
            || desc == "send"
            || desc.contains("send message")
            || desc.contains("send prompt")
    }
}

private func collectContentTexts(in contentPane: AXUIElement, composer: AXUIElement?) -> [String] {
    var texts: [String] = []
    let skip: (AXUIElement) -> Bool = { element in
        if isSidebarOutline(element) { return true }
        if let composer, CFEqual(element, composer) { return true }
        let role = axRole(element)
        return role == "AXButton" || role == "AXPopUpButton" || role == "AXMenuButton"
    }
    walkElements(root: contentPane, maxDepth: 22, maxNodes: 3000, skipSubtree: skip) { element, _ in
        if let composer, CFEqual(element, composer) { return true }
        let role = axRole(element)
        if role == "AXStaticText" || role == "AXTextArea" {
            let value = axString(element, kAXValueAttribute).trimmingCharacters(in: .whitespacesAndNewlines)
            if !value.isEmpty {
                texts.append(value)
            }
        }
        return true
    }
    return texts
}

private func collectNonComposerTexts(in contentPane: AXUIElement, composer: AXUIElement? = nil) -> [String] {
    var texts: [String] = []
    let skip: (AXUIElement) -> Bool = { element in
        if isSidebarOutline(element) { return true }
        if let composer, CFEqual(element, composer) { return true }
        let role = axRole(element)
        return role == "AXTextArea" || role == "AXTextField"
            || role == "AXButton" || role == "AXPopUpButton" || role == "AXMenuButton"
    }
    walkElements(root: contentPane, maxDepth: 22, maxNodes: 3000, skipSubtree: skip) { element, _ in
        if isSidebarOutline(element) { return true }
        if let composer, CFEqual(element, composer) { return true }
        let role = axRole(element)
        if role == "AXTextArea" || role == "AXTextField" { return true }
        if role == "AXStaticText" {
            let value = axString(element, kAXValueAttribute).trimmingCharacters(in: .whitespacesAndNewlines)
            if !value.isEmpty {
                texts.append(value)
            }
        }
        return true
    }
    return texts
}

private func countMediaElements(in contentPane: AXUIElement) -> Int {
    var count = 0
    walkElements(root: contentPane, maxDepth: 22, maxNodes: 3000, skipSubtree: isSidebarOutline) { element, _ in
        if isSidebarOutline(element) { return true }
        let role = axRole(element)
        if role == "AXImage" || role == "AXLink" || role == "AXVideo" {
            count += 1
            return true
        }
        if role == "AXButton" {
            let desc = axDesc(element).lowercased()
            let identifier = axID(element).lowercased()
            if desc.contains("download") || desc.contains("\u{4e0b}\u{8f7d}")
                || identifier.contains("download") {
                count += 1
            }
        }
        return true
    }
    return count
}

private func extractAssistantText(before: [String], after: [String], prompt: String) -> String {
    let trimmedPrompt = prompt.trimmingCharacters(in: .whitespacesAndNewlines)
    var remaining = [String: Int]()
    for item in before {
        remaining[item, default: 0] += 1
    }
    var added: [String] = []
    for item in after {
        if let count = remaining[item], count > 0 {
            remaining[item] = count - 1
            continue
        }
        if item == trimmedPrompt { continue }
        added.append(item)
    }
    if added.isEmpty { return "" }
    return added.joined(separator: "\n")
}

private func postKeyToPID(_ pid: pid_t, virtualKey: CGKeyCode) -> Bool {
    guard let source = CGEventSource(stateID: .hidSystemState),
          let keyDown = CGEvent(keyboardEventSource: source, virtualKey: virtualKey, keyDown: true),
          let keyUp = CGEvent(keyboardEventSource: source, virtualKey: virtualKey, keyDown: false) else {
        return false
    }
    keyDown.flags = []
    keyUp.flags = []
    keyDown.postToPid(pid)
    Thread.sleep(forTimeInterval: 0.05)
    keyUp.postToPid(pid)
    return true
}

private func postReturnToPID(_ pid: pid_t) -> Bool {
    postKeyToPID(pid, virtualKey: 36)
}

private func chatResponse(
    ok: Bool,
    status: String,
    observedMode: String,
    modelLabel: String,
    text: String,
    tempChat: Bool,
    frontBefore: (name: String, pid: Int32),
    frontAfter: (name: String, pid: Int32),
    error: String = "",
    exitCode: Int32 = 0
) -> Never {
    emitJSON([
        "ok": ok,
        "status": status,
        "requested_mode": "ask",
        "observed_mode": observedMode,
        "model_label": modelLabel,
        "text": text,
        "temp_chat": tempChat,
        "frontmost_before": frontmostDict(frontBefore),
        "frontmost_after": frontmostDict(frontAfter),
        "error": error,
    ], exitCode: exitCode)
}

private func handleChatSend(promptFile: String, tempChat: Bool, timeoutSec: Double) -> Never {
    let frontBefore = frontmostAppInfo()
    guard AXIsProcessTrusted() else {
        chatResponse(ok: false, status: "failed", observedMode: "unknown", modelLabel: "", text: "", tempChat: tempChat, frontBefore: frontBefore, frontAfter: frontmostAppInfo(), error: "ax_not_trusted", exitCode: 1)
    }
    if isScreenLocked() {
        chatResponse(ok: false, status: "failed", observedMode: "unknown", modelLabel: "", text: "", tempChat: tempChat, frontBefore: frontBefore, frontAfter: frontmostAppInfo(), error: "screen_locked", exitCode: 1)
    }
    guard let app = findGeminiApp() else {
        chatResponse(ok: false, status: "failed", observedMode: "unknown", modelLabel: "", text: "", tempChat: tempChat, frontBefore: frontBefore, frontAfter: frontmostAppInfo(), error: "gemini_not_running", exitCode: 1)
    }
    guard let window = primaryWindow(for: app) else {
        chatResponse(ok: false, status: "failed", observedMode: "unknown", modelLabel: "", text: "", tempChat: tempChat, frontBefore: frontBefore, frontAfter: frontmostAppInfo(), error: "gemini_window_not_found", exitCode: 1)
    }

    let prompt: String
    switch safeReadPromptFile(path: promptFile) {
    case .success(let value):
        prompt = value
    case .failure(let err):
        chatResponse(ok: false, status: "failed", observedMode: readObservedMode(in: window), modelLabel: readModelLabel(in: window), text: "", tempChat: tempChat, frontBefore: frontBefore, frontAfter: frontmostAppInfo(), error: err.reason, exitCode: 1)
    }

    let alreadyTempChat = isTempChatActive(in: window)
    var didEnterTempChat = false
    func restoreRegularModeIfEnteredTemp() {
        guard didEnterTempChat else { return }
        if isTempChatActive(in: window) {
            if let tempButton = findFirst(in: window, maxDepth: 10, skipSubtree: isSidebarOutline, matching: {
                axID($0) == "tempChat_button"
            }) {
                _ = safePress(tempButton)
                Thread.sleep(forTimeInterval: 0.35)
            }
            if isTempChatActive(in: window),
               let sidebar = locatePanes(in: window).sidebar,
               let newChatBtn = findNavButton(forView: "new-chat", in: sidebar) {
                let beforeFp = contentFingerprint(in: window)
                _ = pressNavWithFallback(newChatBtn, in: window, before: beforeFp)
                Thread.sleep(forTimeInterval: 0.35)
            }
        }
        didEnterTempChat = false
    }

    var observedMode = readObservedMode(in: window)
    if observedMode != "ask" && !alreadyTempChat {
        if let askButton = findFirst(in: window, maxDepth: 16, skipSubtree: isSidebarOutline, matching: {
            axID($0) == "chat-input-mode-ask"
        }) {
            _ = safePress(askButton)
            let deadline = Date().addingTimeInterval(1.0)
            while Date() < deadline {
                Thread.sleep(forTimeInterval: 0.15)
                observedMode = readObservedMode(in: window)
                if observedMode == "ask" { break }
            }
        }
    }
    let preToggleModelLabel = readModelLabel(in: window)
    guard observedMode == "ask" else {
        chatResponse(ok: false, status: "failed", observedMode: observedMode, modelLabel: preToggleModelLabel, text: "", tempChat: tempChat, frontBefore: frontBefore, frontAfter: frontmostAppInfo(), error: "ask_mode_not_active", exitCode: 1)
    }

    if tempChat && !alreadyTempChat {
        guard let tempButton = findFirst(in: window, maxDepth: 10, skipSubtree: isSidebarOutline, matching: {
            axID($0) == "tempChat_button"
        }) else {
            chatResponse(ok: false, status: "failed", observedMode: observedMode, modelLabel: preToggleModelLabel, text: "", tempChat: tempChat, frontBefore: frontBefore, frontAfter: frontmostAppInfo(), error: "temp_chat_button_not_found", exitCode: 1)
        }
        guard safePress(tempButton) == .success else {
            chatResponse(ok: false, status: "failed", observedMode: observedMode, modelLabel: preToggleModelLabel, text: "", tempChat: tempChat, frontBefore: frontBefore, frontAfter: frontmostAppInfo(), error: "temp_chat_press_failed", exitCode: 1)
        }
        didEnterTempChat = true
        var tempActivated = false
        let tempDeadline = Date().addingTimeInterval(1.2)
        while Date() < tempDeadline {
            Thread.sleep(forTimeInterval: 0.15)
            if isTempChatActive(in: window) {
                tempActivated = true
                break
            }
        }
        if !tempActivated {
            restoreRegularModeIfEnteredTemp()
            chatResponse(ok: false, status: "failed", observedMode: readObservedMode(in: window), modelLabel: readModelLabel(in: window), text: "", tempChat: tempChat, frontBefore: frontBefore, frontAfter: frontmostAppInfo(), error: "temp_chat_not_activated", exitCode: 1)
        }
        observedMode = readObservedMode(in: window)
    }
    let modelLabel = readModelLabel(in: window)
    guard observedMode == "ask" else {
        restoreRegularModeIfEnteredTemp()
        chatResponse(ok: false, status: "failed", observedMode: observedMode, modelLabel: modelLabel, text: "", tempChat: tempChat, frontBefore: frontBefore, frontAfter: frontmostAppInfo(), error: "ask_mode_not_active", exitCode: 1)
    }

    let (_, contentPaneOpt) = locatePanes(in: window)
    guard let contentPane = contentPaneOpt, let composer = findComposer(in: contentPane) else {
        restoreRegularModeIfEnteredTemp()
        chatResponse(ok: false, status: "failed", observedMode: observedMode, modelLabel: modelLabel, text: "", tempChat: tempChat, frontBefore: frontBefore, frontAfter: frontmostAppInfo(), error: "composer_not_found", exitCode: 1)
    }

    let midCheck = frontmostAppInfo()
    if frontBefore.pid > 0 && midCheck.pid > 0 && midCheck.pid != frontBefore.pid {
        restoreRegularModeIfEnteredTemp()
        chatResponse(ok: false, status: "focus_changed", observedMode: observedMode, modelLabel: modelLabel, text: "", tempChat: tempChat, frontBefore: frontBefore, frontAfter: midCheck, error: "frontmost_changed_before_input", exitCode: 1)
    }

    if let draftError = checkComposerEmptyForSend(composer) {
        restoreRegularModeIfEnteredTemp()
        chatResponse(ok: false, status: "failed", observedMode: observedMode, modelLabel: modelLabel, text: "", tempChat: tempChat, frontBefore: frontBefore, frontAfter: frontmostAppInfo(), error: draftError, exitCode: 1)
    }

    let baselineTexts = collectContentTexts(in: contentPane, composer: composer)
    let setStatus = AXUIElementSetAttributeValue(composer, kAXValueAttribute as CFString, prompt as CFTypeRef)
    guard setStatus == .success else {
        clearDraft(composer, prompt: prompt, expectedPID: app.processIdentifier)
        restoreRegularModeIfEnteredTemp()
        chatResponse(ok: false, status: "failed", observedMode: observedMode, modelLabel: modelLabel, text: "", tempChat: tempChat, frontBefore: frontBefore, frontAfter: frontmostAppInfo(), error: "composer_set_failed_\(setStatus.rawValue)", exitCode: 1)
    }
    Thread.sleep(forTimeInterval: 0.15)
    let readback = axString(composer, kAXValueAttribute)
    let expectedTrimmed = prompt.trimmingCharacters(in: .whitespacesAndNewlines)
    guard readback == prompt || readback.trimmingCharacters(in: .whitespacesAndNewlines) == expectedTrimmed else {
        clearDraft(composer, prompt: prompt, expectedPID: app.processIdentifier)
        restoreRegularModeIfEnteredTemp()
        chatResponse(ok: false, status: "failed", observedMode: observedMode, modelLabel: modelLabel, text: "", tempChat: tempChat, frontBefore: frontBefore, frontAfter: frontmostAppInfo(), error: "composer_readback_mismatch", exitCode: 1)
    }

    let preSendFront = frontmostAppInfo()
    if frontBefore.pid > 0 && preSendFront.pid > 0 && preSendFront.pid != frontBefore.pid {
        clearDraft(composer, prompt: prompt, expectedPID: app.processIdentifier)
        restoreRegularModeIfEnteredTemp()
        chatResponse(ok: false, status: "focus_changed", observedMode: observedMode, modelLabel: modelLabel, text: "", tempChat: tempChat, frontBefore: frontBefore, frontAfter: preSendFront, error: "frontmost_changed_before_send", exitCode: 1)
    }
    if tempChat && !isTempChatActive(in: window) {
        clearDraft(composer, prompt: prompt, expectedPID: app.processIdentifier)
        restoreRegularModeIfEnteredTemp()
        chatResponse(ok: false, status: "failed", observedMode: readObservedMode(in: window), modelLabel: modelLabel, text: "", tempChat: tempChat, frontBefore: frontBefore, frontAfter: frontmostAppInfo(), error: "temp_chat_not_activated", exitCode: 1)
    }

    var sendAttempted = false
    if let sendButton = findSendButton(in: contentPane) {
        sendAttempted = (safePress(sendButton) == .success)
    }
    if !sendAttempted && axActions(composer).contains(kAXConfirmAction as String) {
        sendAttempted = (AXUIElementPerformAction(composer, kAXConfirmAction as CFString) == .success)
    }
    if !sendAttempted {
        if axBool(composer, kAXFocusedAttribute) != true {
            _ = AXUIElementSetAttributeValue(composer, kAXFocusedAttribute as CFString, kCFBooleanTrue)
            Thread.sleep(forTimeInterval: 0.1)
        }
        let nowFront = frontmostAppInfo()
        if axBool(composer, kAXFocusedAttribute) == true,
           nowFront.pid == app.processIdentifier {
            sendAttempted = postReturnToPID(app.processIdentifier)
        }
    }
    guard sendAttempted else {
        chatResponse(ok: false, status: "maybe_sent", observedMode: observedMode, modelLabel: modelLabel, text: "", tempChat: tempChat, frontBefore: frontBefore, frontAfter: frontmostAppInfo(), error: "send_trigger_unconfirmed", exitCode: 1)
    }

    let confirmDeadline = Date().addingTimeInterval(min(3.0, max(1.0, timeoutSec)))
    var sendConfirmed = false
    var sawStop = false
    while Date() < confirmDeadline {
        Thread.sleep(forTimeInterval: 0.2)
        let activePane = locatePanes(in: window).content ?? contentPane
        if findStopButton(in: activePane) != nil {
            sawStop = true
            sendConfirmed = true
            break
        }
        let activeComposer = findComposer(in: activePane)
        if let activeComposer,
           let v = axText(activeComposer, kAXValueAttribute),
           v.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            sendConfirmed = true
            break
        }
        let nowTexts = collectContentTexts(in: activePane, composer: activeComposer)
        if !extractAssistantText(before: baselineTexts, after: nowTexts, prompt: prompt).isEmpty {
            sendConfirmed = true
            break
        }
    }
    guard sendConfirmed else {
        chatResponse(ok: false, status: "maybe_sent", observedMode: observedMode, modelLabel: modelLabel, text: "", tempChat: tempChat, frontBefore: frontBefore, frontAfter: frontmostAppInfo(), error: "send_not_confirmed", exitCode: 1)
    }

    let overallDeadline = Date().addingTimeInterval(max(1.0, timeoutSec))
    var lastExtracted = ""
    var lastChangeTime = Date()
    var stopClearedAt: Date?
    var generationFinished = false

    while Date() < overallDeadline {
        let activePane = locatePanes(in: window).content ?? contentPane
        let stopActive = findStopButton(in: activePane) != nil
        if stopActive {
            sawStop = true
            stopClearedAt = nil
        } else if sawStop && stopClearedAt == nil {
            stopClearedAt = Date()
        }
        let currentComposer = findComposer(in: activePane)
        let nowTexts = collectContentTexts(in: activePane, composer: currentComposer)
        let candidate = extractAssistantText(before: baselineTexts, after: nowTexts, prompt: prompt)
        if candidate != lastExtracted {
            lastExtracted = candidate
            lastChangeTime = Date()
        }
        if sawStop && !stopActive {
            if !lastExtracted.isEmpty && Date().timeIntervalSince(lastChangeTime) >= 1.0 {
                generationFinished = true
                break
            }
            if lastExtracted.isEmpty,
               let cleared = stopClearedAt,
               Date().timeIntervalSince(cleared) >= 10.0 {
                generationFinished = true
                break
            }
        } else if !sawStop && !lastExtracted.isEmpty && Date().timeIntervalSince(lastChangeTime) >= 1.2 {
            generationFinished = true
            break
        }
        Thread.sleep(forTimeInterval: 0.25)
    }

    let frontAfter = frontmostAppInfo()
    if generationFinished {
        restoreRegularModeIfEnteredTemp()
    }
    let focusChanged = frontBefore.pid > 0 && frontAfter.pid > 0 && frontAfter.pid != frontBefore.pid
    if focusChanged {
        chatResponse(ok: false, status: "focus_changed", observedMode: observedMode, modelLabel: modelLabel, text: lastExtracted, tempChat: tempChat, frontBefore: frontBefore, frontAfter: frontAfter, error: "frontmost_changed_during_chat", exitCode: 1)
    }
    if generationFinished && !lastExtracted.isEmpty {
        chatResponse(ok: true, status: "ok", observedMode: observedMode, modelLabel: modelLabel, text: lastExtracted, tempChat: tempChat, frontBefore: frontBefore, frontAfter: frontAfter)
    }
    chatResponse(ok: false, status: "output_unverified", observedMode: observedMode, modelLabel: modelLabel, text: lastExtracted, tempChat: tempChat, frontBefore: frontBefore, frontAfter: frontAfter, error: generationFinished ? "assistant_text_not_extracted" : "generation_timeout", exitCode: 1)
}

private func handleMiniChatToggle() -> Never {
    let (app, window) = requireLiveWindow()
    guard let button = findFirst(in: window, maxDepth: 16, skipSubtree: isSidebarOutline, matching: {
        axRole($0) == "AXButton" && axID($0) == "collapse_button"
    }) else {
        emitJSON([
            "ok": false,
            "toggled": false,
            "error": "mini_chat_button_not_found",
        ], exitCode: 1)
    }
    let valueBefore = axString(button, kAXValueAttribute)
    let status = safePress(button)
    guard status == .success else {
        emitJSON([
            "ok": false,
            "toggled": false,
            "error": "mini_chat_press_failed_\(status.rawValue)",
        ], exitCode: 1)
    }
    var toggled = true
    if !valueBefore.isEmpty {
        Thread.sleep(forTimeInterval: 0.2)
        if let freshWindow = primaryWindow(for: app),
           let freshButton = findFirst(in: freshWindow, maxDepth: 16, skipSubtree: isSidebarOutline, matching: {
               axRole($0) == "AXButton" && axID($0) == "collapse_button"
           }) {
            let valueAfter = axString(freshButton, kAXValueAttribute)
            if !valueAfter.isEmpty {
                toggled = valueAfter != valueBefore
            }
        }
    }
    emitJSON([
        "ok": true,
        "toggled": toggled,
    ])
}

private func handleSearchOpen() -> Never {
    let (_, window) = requireLiveWindow()
    guard let button = findFirst(in: window, maxDepth: 16, matching: {
        axRole($0) == "AXButton" && axID($0) == "sidebar_header_search"
    }) else {
        emitJSON([
            "ok": false,
            "opened": false,
            "error": "search_button_not_found",
        ], exitCode: 1)
    }
    let status = safePress(button)
    guard status == .success else {
        emitJSON([
            "ok": false,
            "opened": false,
            "error": "search_press_failed_\(status.rawValue)",
        ], exitCode: 1)
    }
    emitJSON([
        "ok": true,
        "opened": true,
    ])
}

private func jsonNull() -> NSNull { NSNull() }

private func validateAtMentions(in text: String, allowedConnectors: Set<String>) -> String? {
    let normalized = text.precomposedStringWithCompatibilityMapping
    let chars = Array(normalized)
    func isTokenCharacter(_ ch: Character) -> Bool {
        guard ch.unicodeScalars.count == 1, let scalar = ch.unicodeScalars.first else { return false }
        let v = scalar.value
        return (v >= 65 && v <= 90) || (v >= 97 && v <= 122)
            || (v >= 48 && v <= 57) || v == 95 || v == 46 || v == 45
    }
    var index = 0
    while index < chars.count {
        let ch = chars[index]
        if ch == "@" || ch == "\u{FF20}" {
            var end = index + 1
            while end < chars.count && isTokenCharacter(chars[end]) {
                end += 1
            }
            let token = String(Array(chars[(index + 1)..<end])).lowercased()
            if allowedConnectors.isEmpty || token.isEmpty || !allowedConnectors.contains(token) {
                return "unauthorized_at_mention"
            }
            index = end
            continue
        }
        index += 1
    }
    return nil
}

private func findMediaSendButton(in contentPane: AXUIElement) -> AXUIElement? {
    if let exact = findFirst(in: contentPane, maxDepth: 14, skipSubtree: isSidebarOutline, matching: { element in
        guard axRole(element) == "AXButton" && axEnabled(element) else { return false }
        if isForbiddenControl(element) { return false }
        return axID(element) == "send_button" || axDesc(element) == "提交"
    }) {
        return exact
    }
    return findSendButton(in: contentPane)
}

private func clearDraftPreSubmitOnly(_ composer: AXUIElement, expectedPrompt: String, expectedPID: pid_t) {
    // Pre-submit only: never invoke after any send trigger has been attempted.
    var pid: pid_t = 0
    guard AXUIElementGetPid(composer, &pid) == .success,
          pid == expectedPID,
          let current = axText(composer, kAXValueAttribute),
          current == expectedPrompt
            || current.trimmingCharacters(in: .whitespacesAndNewlines)
                == expectedPrompt.trimmingCharacters(in: .whitespacesAndNewlines) else {
        return
    }
    _ = AXUIElementSetAttributeValue(composer, kAXValueAttribute as CFString, "" as CFTypeRef)
}

private func findButtonByExactDesc(in root: AXUIElement, descs: [String]) -> AXUIElement? {
    findFirst(in: root, maxDepth: 18, skipSubtree: isSidebarOutline, matching: { element in
        axRole(element) == "AXButton" && descs.contains(axDesc(element))
    })
}

private func selectVideoMenuOption(
    buttonDescs: [String],
    matchTitles: [String],
    expectedReadbackSubstrings: [String],
    requireStrictReadback: Bool,
    for app: NSRunningApplication,
    allowFocus: Bool
) -> (ok: Bool, before: String, after: String, error: String) {
    let initialLookup = lookupPrimaryWindow(for: app)
    guard case .ok = initialLookup else {
        return (false, "", "", windowLookupErrorCode(initialLookup))
    }
    guard ensureNoOpenMenus(for: app, allowFocus: allowFocus, timeoutSec: 1.0) else {
        return (false, "", "", "open_menu_blocking")
    }
    let resolved = lookupPrimaryWindow(for: app)
    guard case .ok(let liveWindow) = resolved else {
        return (false, "", "", windowLookupErrorCode(resolved))
    }
    guard let button = findButtonByExactDesc(in: liveWindow, descs: buttonDescs) else {
        return (false, "", "", "menu_button_not_found")
    }
    let before = axString(button, kAXValueAttribute)

    // Menu selection itself is pure AXPress; no keyboard/mouse events are posted.
    _ = safePress(button)
    var openedMenu: AXUIElement?
    var targetItem: AXUIElement?
    let menuDeadline = Date().addingTimeInterval(1.5)
    while Date() < menuDeadline {
        if case .ok(let freshWindow) = lookupPrimaryWindow(for: app),
           axString(freshWindow, kAXSubroleAttribute) == "AXStandardWindow",
           let menu = findFirst(in: freshWindow, maxDepth: 20, matching: { axRole($0) == "AXMenu" }) {
            openedMenu = menu
            if let item = findFirst(in: menu, maxDepth: 10, matching: { element in
                guard axRole(element) == "AXMenuItem", axID(element) == "didSelect" else { return false }
                return matchTitles.contains(where: { axTitle(element) == $0 })
            }) {
                targetItem = item
                break
            }
        }
        Thread.sleep(forTimeInterval: 0.08)
    }

    guard openedMenu != nil else {
        _ = ensureNoOpenMenus(for: app, allowFocus: allowFocus, timeoutSec: 0.3)
        return (false, before, before, "menu_open_timeout")
    }
    guard let item = targetItem else {
        _ = ensureNoOpenMenus(for: app, allowFocus: allowFocus, timeoutSec: 0.5)
        return (false, before, before, "menu_item_not_found")
    }

    _ = safePress(item)
    let closed = ensureNoOpenMenus(for: app, allowFocus: allowFocus, timeoutSec: 1.5)
    var after = before
    if case .ok(let freshWindow) = lookupPrimaryWindow(for: app),
       let freshButton = findButtonByExactDesc(in: freshWindow, descs: buttonDescs) {
        after = axString(freshButton, kAXValueAttribute)
    } else {
        after = axString(button, kAXValueAttribute)
    }
    guard closed else {
        return (false, before, after, "menu_did_not_close")
    }

    if requireStrictReadback {
        guard expectedReadbackSubstrings.contains(where: { after.contains($0) }) else {
            return (false, before, after, "menu_readback_mismatch")
        }
    } else {
        // Non-strict fallback (video format): tolerate the value staying on an
        // unchanged format placeholder, but never accept GIF or another mismatch.
        let trimmedAfter = after.trimmingCharacters(in: .whitespacesAndNewlines)
        let afterLower = trimmedAfter.lowercased()
        guard !afterLower.contains("gif") else {
            return (false, before, after, "menu_readback_mismatch")
        }
        let matchedExpected = expectedReadbackSubstrings.contains(where: { after.contains($0) })
        let stayedFormatPlaceholder = ["格式", "视频格式", "format", "video format"].contains(afterLower)
        guard matchedExpected || stayedFormatPlaceholder else {
            return (false, before, after, "menu_readback_mismatch")
        }
    }
    return (true, before, after, "")
}

private func findTextAreaByDesc(in contentPane: AXUIElement, needles: [String]) -> AXUIElement? {
    findFirst(in: contentPane, maxDepth: 16, skipSubtree: isSidebarOutline, matching: { element in
        guard axRole(element) == "AXTextArea" else { return false }
        let desc = axDesc(element).lowercased()
        return needles.contains(where: { desc.contains($0.lowercased()) })
    })
}

private func composerIsEmpty(_ composer: AXUIElement?) -> Bool {
    guard let composer, let value = axText(composer, kAXValueAttribute) else { return false }
    return value.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
}

private func guardedReturnEligible(
    composer: AXUIElement,
    app: NSRunningApplication,
    allowFocus: Bool,
    focusIfNeeded: Bool
) -> Bool {
    guard allowFocus else { return false }
    if focusIfNeeded, axBool(composer, kAXFocusedAttribute) != true {
        _ = AXUIElementSetAttributeValue(composer, kAXFocusedAttribute as CFString, kCFBooleanTrue)
        Thread.sleep(forTimeInterval: 0.1)
    }
    return axBool(composer, kAXFocusedAttribute) == true
        && frontmostAppInfo().pid == app.processIdentifier
}

private func livePostSendWindow(expectedPID: pid_t) -> AXUIElement? {
    guard AXIsProcessTrusted(), !isScreenLocked(),
          let liveApp = findGeminiApp(),
          liveApp.processIdentifier == expectedPID else {
        return nil
    }
    guard case .ok(let window) = lookupPrimaryWindow(for: liveApp) else {
        return nil
    }
    return window
}

private func confirmTriggeredSend(
    app: NSRunningApplication,
    baselineTexts: [String],
    prompt: String,
    initialComposer: AXUIElement,
    timeoutSec: Double,
    allowTextChange: Bool = true,
    extraCheck: ((AXUIElement) -> Bool)? = nil
) -> (confirmed: Bool, sawStop: Bool) {
    let expectedPID = app.processIdentifier
    let composerDesc = axDesc(initialComposer)
    let deadline = Date().addingTimeInterval(min(4.0, max(1.5, timeoutSec)))
    var sawStop = false
    while Date() < deadline {
        Thread.sleep(forTimeInterval: 0.2)
        // Post-send guard: abort to maybe_sent immediately if app exited, relaunched,
        // locked, or a dialog/ambiguous window appeared. Never reuse stale handles.
        guard let live = livePostSendWindow(expectedPID: expectedPID) else {
            return (false, sawStop)
        }
        let window = live
        let pane = locatePanes(in: window).content ?? window
        if findStopButton(in: pane) != nil {
            sawStop = true
            return (true, true)
        }
        let activeComposer = findFirst(in: pane, maxDepth: 14, skipSubtree: isSidebarOutline, matching: { element in
            axRole(element) == "AXTextArea" && axDesc(element) == composerDesc
        }) ?? findComposer(in: pane)
        if composerIsEmpty(activeComposer) {
            return (true, sawStop)
        }
        if allowTextChange {
            let nowTexts = collectContentTexts(in: pane, composer: activeComposer)
            if nowTexts != baselineTexts {
                return (true, sawStop)
            }
        }
        if let extraCheck, extraCheck(window) {
            return (true, sawStop)
        }
    }
    return (false, sawStop)
}

private func settledMediaStatus(
    app: NSRunningApplication,
    baselineTexts: [String],
    baselineMediaCount: Int,
    prompt: String,
    initialComposer: AXUIElement,
    sawStopInitial: Bool,
    timeoutSec: Double
) -> String {
    let expectedPID = app.processIdentifier
    var sawStop = sawStopInitial
    let deadline = Date().addingTimeInterval(max(1.0, min(timeoutSec, 90.0)))
    var candidateSince: Date? = nil
    while Date() < deadline {
        guard let live = livePostSendWindow(expectedPID: expectedPID) else {
            return "maybe_sent"
        }
        let window = live
        let pane = locatePanes(in: window).content ?? window
        if findStopButton(in: pane) != nil {
            sawStop = true
            candidateSince = nil
            Thread.sleep(forTimeInterval: 0.25)
            continue
        }
        if sawStop {
            let hasNewMedia = countMediaElements(in: pane) > baselineMediaCount
            if hasNewMedia {
                if candidateSince == nil {
                    candidateSince = Date()
                }
                // Debounce 0.5s after stop clears so partial streaming or transient UI does not trip early.
                if let since = candidateSince, Date().timeIntervalSince(since) >= 0.5 {
                    return "rendered"
                }
            } else {
                candidateSince = nil
            }
            Thread.sleep(forTimeInterval: 0.25)
            continue
        }
        // Confirmed without a stop button (e.g. composer cleared immediately).
        return "submitted"
    }
    return "submitted"
}

private func occurrenceCount(of needle: String, in texts: [String]) -> Int {
    guard !needle.isEmpty else { return 0 }
    var total = 0
    for text in texts where !text.isEmpty {
        total += text.components(separatedBy: needle).count - 1
    }
    return total
}

private func handleImageGen(
    promptFile: String,
    submit: Bool,
    allowFocus: Bool,
    timeoutSec: Double
) -> Never {
    let frontBefore = frontmostAppInfo()
    let (app, _) = requireLiveWindowResult()
    let prompt: String
    switch safeReadPromptFile(path: promptFile) {
    case .success(let value): prompt = value
    case .failure(let err):
        emitJSON([
            "ok": false, "status": "failed", "view": "images", "error": err.reason,
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
            "frontmost_before": frontmostDict(frontBefore), "frontmost_after": frontmostDict(frontmostAppInfo()),
        ], exitCode: 1)
    }

    let nav = navigateToView("images", for: app)
    guard nav.ok else {
        emitJSON([
            "ok": false, "status": "failed", "view": "images", "error": nav.error,
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
            "frontmost_before": frontmostDict(frontBefore), "frontmost_after": frontmostDict(frontmostAppInfo()),
        ], exitCode: 1)
    }

    let (_, liveWindow) = requireLiveWindowResult()
    let contentPane = locatePanes(in: liveWindow).content ?? liveWindow
    let imageDescs = ["创作的图片", "Describe an image"]
    guard let composer = findTextAreaByDesc(in: contentPane, needles: imageDescs) else {
        emitJSON([
            "ok": false, "status": "failed", "view": "images", "error": "composer_not_found",
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
        ], exitCode: 1)
    }
    if let draftError = checkComposerEmptyForSend(composer) {
        emitJSON([
            "ok": false, "status": "failed", "view": "images", "error": draftError,
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
        ], exitCode: 1)
    }
    guard ensureNoOpenMenus(for: app, allowFocus: allowFocus, timeoutSec: 1.0) else {
        emitJSON([
            "ok": false, "status": "failed", "view": "images", "error": "open_menu_blocking",
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
        ], exitCode: 1)
    }

    if !submit {
        emitJSON([
            "ok": true,
            "status": "dry_run",
            "view": "images",
            "composer_found": true,
            "send_button_found": findMediaSendButton(in: contentPane) != nil,
            "draft_empty": true,
            "open_menus": 0,
            "submitted": false,
            "local_artifact_path": jsonNull(),
            "artifact_sha256": jsonNull(),
            "frontmost_before": frontmostDict(frontBefore),
            "frontmost_after": frontmostDict(frontmostAppInfo()),
        ], exitCode: 0)
    }

    let baselineTexts = collectContentTexts(in: contentPane, composer: composer)
    let setStatus = AXUIElementSetAttributeValue(composer, kAXValueAttribute as CFString, prompt as CFTypeRef)
    guard setStatus == .success else {
        clearDraftPreSubmitOnly(composer, expectedPrompt: prompt, expectedPID: app.processIdentifier)
        emitJSON([
            "ok": false, "status": "failed", "view": "images",
            "error": "composer_set_failed_\(setStatus.rawValue)",
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
        ], exitCode: 1)
    }
    Thread.sleep(forTimeInterval: 0.15)
    let expectedTrimmed = prompt.trimmingCharacters(in: .whitespacesAndNewlines)
    let readback = axString(composer, kAXValueAttribute)
    guard readback.trimmingCharacters(in: .whitespacesAndNewlines) == expectedTrimmed else {
        clearDraftPreSubmitOnly(composer, expectedPrompt: prompt, expectedPID: app.processIdentifier)
        emitJSON([
            "ok": false, "status": "failed", "view": "images", "error": "composer_readback_mismatch",
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
        ], exitCode: 1)
    }

    if !allowFocus, frontBefore.pid == app.processIdentifier,
       frontmostAppInfo().pid != app.processIdentifier {
        clearDraftPreSubmitOnly(composer, expectedPrompt: prompt, expectedPID: app.processIdentifier)
        emitJSON([
            "ok": false, "status": "failed", "view": "images", "error": "frontmost_changed_before_send",
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
            "frontmost_before": frontmostDict(frontBefore), "frontmost_after": frontmostDict(frontmostAppInfo()),
        ], exitCode: 1)
    }
    guard ensureNoOpenMenus(for: app, allowFocus: allowFocus, timeoutSec: 1.0) else {
        clearDraftPreSubmitOnly(composer, expectedPrompt: prompt, expectedPID: app.processIdentifier)
        emitJSON([
            "ok": false, "status": "failed", "view": "images", "error": "open_menu_blocking",
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
        ], exitCode: 1)
    }

    let sendWindowLookup = lookupPrimaryWindow(for: app)
    guard case .ok(let liveWin) = sendWindowLookup else {
        clearDraftPreSubmitOnly(composer, expectedPrompt: prompt, expectedPID: app.processIdentifier)
        emitJSON([
            "ok": false, "status": "failed", "view": "images", "submitted": false,
            "error": windowLookupErrorCode(sendWindowLookup),
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
            "frontmost_before": frontmostDict(frontBefore), "frontmost_after": frontmostDict(frontmostAppInfo()),
        ], exitCode: 1)
    }
    guard matchesViewSignature("images", in: liveWin), findOpenMenus(in: liveWin).isEmpty else {
        clearDraftPreSubmitOnly(composer, expectedPrompt: prompt, expectedPID: app.processIdentifier)
        emitJSON([
            "ok": false, "status": "failed", "view": "images", "submitted": false,
            "error": "pre_send_window_verification_failed",
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
            "frontmost_before": frontmostDict(frontBefore), "frontmost_after": frontmostDict(frontmostAppInfo()),
        ], exitCode: 1)
    }
    let sendPane = locatePanes(in: liveWin).content ?? liveWin
    guard let sendComposer = findTextAreaByDesc(in: sendPane, needles: imageDescs) ?? findComposer(in: sendPane) else {
        clearDraftPreSubmitOnly(composer, expectedPrompt: prompt, expectedPID: app.processIdentifier)
        emitJSON([
            "ok": false, "status": "failed", "view": "images", "submitted": false,
            "error": "composer_not_found_in_live_window",
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
            "frontmost_before": frontmostDict(frontBefore), "frontmost_after": frontmostDict(frontmostAppInfo()),
        ], exitCode: 1)
    }
    guard axString(sendComposer, kAXValueAttribute).trimmingCharacters(in: .whitespacesAndNewlines) == expectedTrimmed else {
        clearDraftPreSubmitOnly(composer, expectedPrompt: prompt, expectedPID: app.processIdentifier)
        emitJSON([
            "ok": false, "status": "failed", "view": "images", "submitted": false,
            "error": "composer_readback_mismatch_before_send",
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
            "frontmost_before": frontmostDict(frontBefore), "frontmost_after": frontmostDict(frontmostAppInfo()),
        ], exitCode: 1)
    }
    let baselineMediaCount = countMediaElements(in: sendPane)
    var sendAttempted = false
    if let sendButton = findMediaSendButton(in: sendPane) {
        // Any safePress call on sendButton is indeterminate: treat as attempted,
        // never fall back to Return, and never report not_submittable.
        _ = safePress(sendButton)
        sendAttempted = true
    } else if guardedReturnEligible(composer: sendComposer, app: app, allowFocus: allowFocus, focusIfNeeded: false) {
        sendAttempted = postReturnToPID(app.processIdentifier)
    }

    guard sendAttempted else {
        clearDraftPreSubmitOnly(composer, expectedPrompt: prompt, expectedPID: app.processIdentifier)
        emitJSON([
            "ok": false, "status": "not_submittable", "view": "images",
            "submitted": false, "error": "send_trigger_not_successful",
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
            "frontmost_before": frontmostDict(frontBefore), "frontmost_after": frontmostDict(frontmostAppInfo()),
        ], exitCode: 1)
    }

    // sendAttempted is now true: never clear the draft or send Escape from here on.
    let confirmation = confirmTriggeredSend(
        app: app, baselineTexts: baselineTexts, prompt: prompt,
        initialComposer: sendComposer, timeoutSec: timeoutSec
    )
    guard confirmation.confirmed else {
        emitJSON([
            "ok": false, "status": "maybe_sent", "view": "images", "submitted": true,
            "error": "send_not_confirmed",
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
            "frontmost_before": frontmostDict(frontBefore), "frontmost_after": frontmostDict(frontmostAppInfo()),
        ], exitCode: 1)
    }
    let finalStatus = settledMediaStatus(
        app: app, baselineTexts: baselineTexts, baselineMediaCount: baselineMediaCount,
        prompt: prompt, initialComposer: sendComposer,
        sawStopInitial: confirmation.sawStop, timeoutSec: timeoutSec
    )
    guard finalStatus != "maybe_sent" else {
        emitJSON([
            "ok": false, "status": "maybe_sent", "view": "images", "submitted": true,
            "error": "post_send_poll_interrupted",
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
            "frontmost_before": frontmostDict(frontBefore), "frontmost_after": frontmostDict(frontmostAppInfo()),
        ], exitCode: 1)
    }
    emitJSON([
        "ok": true, "status": finalStatus, "view": "images", "submitted": true,
        "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
        "frontmost_before": frontmostDict(frontBefore), "frontmost_after": frontmostDict(frontmostAppInfo()),
    ], exitCode: 0)
}

private func handleVideoGen(
    promptFile: String,
    format: String,
    aspect: String,
    submit: Bool,
    allowFocus: Bool,
    timeoutSec: Double
) -> Never {
    let frontBefore = frontmostAppInfo()
    let (app, _) = requireLiveWindowResult()
    let prompt: String
    switch safeReadPromptFile(path: promptFile) {
    case .success(let value): prompt = value
    case .failure(let err):
        emitJSON([
            "ok": false, "status": "failed", "view": "videos", "error": err.reason,
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
            "frontmost_before": frontmostDict(frontBefore), "frontmost_after": frontmostDict(frontmostAppInfo()),
        ], exitCode: 1)
    }

    let nav = navigateToView("videos", for: app)
    guard nav.ok else {
        emitJSON([
            "ok": false, "status": "failed", "view": "videos", "error": nav.error,
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
            "frontmost_before": frontmostDict(frontBefore), "frontmost_after": frontmostDict(frontmostAppInfo()),
        ], exitCode: 1)
    }

    let (_, liveWindow) = requireLiveWindowResult()
    let contentPane = locatePanes(in: liveWindow).content ?? liveWindow
    let videoDescs = [
        "描述要创作的视频", "创作的视频",
        "描述要生成的 GIF", "生成的 GIF",
        "Describe a video", "Describe a GIF",
    ]
    guard let composer = findTextAreaByDesc(in: contentPane, needles: videoDescs) else {
        emitJSON([
            "ok": false, "status": "failed", "view": "videos", "error": "composer_not_found",
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
        ], exitCode: 1)
    }
    let aspectButtonDescs = ["视频宽高比", "Video aspect ratio", "Aspect ratio"]
    let formatButtonDescs = ["视频格式", "Video format", "Format"]
    let aspectButton = findButtonByExactDesc(in: contentPane, descs: aspectButtonDescs)
    let formatButton = findButtonByExactDesc(in: contentPane, descs: formatButtonDescs)
    if let draftError = checkComposerEmptyForSend(composer) {
        emitJSON([
            "ok": false, "status": "failed", "view": "videos", "error": draftError,
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
        ], exitCode: 1)
    }
    guard ensureNoOpenMenus(for: app, allowFocus: allowFocus, timeoutSec: 1.0) else {
        emitJSON([
            "ok": false, "status": "failed", "view": "videos", "error": "open_menu_blocking",
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
        ], exitCode: 1)
    }

    if !submit {
        emitJSON([
            "ok": true,
            "status": "dry_run",
            "view": "videos",
            "composer_found": true,
            "aspect_button_found": aspectButton != nil,
            "format_button_found": formatButton != nil,
            "aspect_value": aspectButton.map { axString($0, kAXValueAttribute) } ?? "",
            "format_value": formatButton.map { axString($0, kAXValueAttribute) } ?? "",
            "send_button_found": findMediaSendButton(in: contentPane) != nil,
            "draft_empty": true,
            "open_menus": 0,
            "submitted": false,
            "local_artifact_path": jsonNull(),
            "artifact_sha256": jsonNull(),
            "frontmost_before": frontmostDict(frontBefore),
            "frontmost_after": frontmostDict(frontmostAppInfo()),
        ], exitCode: 0)
    }

    let aspectTitles: [String]
    let aspectExpected: [String]
    if aspect == "16:9" {
        aspectTitles = ["横向 (16:9)", "Landscape (16:9)", "16:9"]
        aspectExpected = ["横向", "Landscape", "16:9"]
    } else {
        aspectTitles = ["纵向 (9:16)", "Portrait (9:16)", "9:16"]
        aspectExpected = ["纵向", "Portrait", "9:16"]
    }
    let aspectResult = selectVideoMenuOption(
        buttonDescs: aspectButtonDescs,
        matchTitles: aspectTitles,
        expectedReadbackSubstrings: aspectExpected,
        requireStrictReadback: true,
        for: app,
        allowFocus: allowFocus
    )
    guard aspectResult.ok else {
        emitJSON([
            "ok": false, "status": "failed", "view": "videos", "error": aspectResult.error,
            "aspect_value_before": aspectResult.before, "aspect_value_after": aspectResult.after,
            "format_value_before": "", "format_value_after": "",
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
        ], exitCode: 1)
    }

    let formatTitles: [String] = format == "gif" ? ["GIF", "gif"] : ["视频", "Video"]
    let formatExpected: [String] = format == "gif" ? ["GIF", "gif"] : ["视频", "Video"]
    let formatResult = selectVideoMenuOption(
        buttonDescs: formatButtonDescs,
        matchTitles: formatTitles,
        expectedReadbackSubstrings: formatExpected,
        requireStrictReadback: format == "gif",
        for: app,
        allowFocus: allowFocus
    )
    guard formatResult.ok else {
        emitJSON([
            "ok": false, "status": "failed", "view": "videos", "error": formatResult.error,
            "aspect_value_before": aspectResult.before, "aspect_value_after": aspectResult.after,
            "format_value_before": formatResult.before, "format_value_after": formatResult.after,
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
        ], exitCode: 1)
    }

    // Re-resolve after menu changes; view controls may have been recreated.
    let freshWindowLookup = lookupPrimaryWindow(for: app)
    guard case .ok(let freshWindow) = freshWindowLookup else {
        emitJSON([
            "ok": false, "status": "failed", "view": "videos", "error": windowLookupErrorCode(freshWindowLookup),
            "aspect_value_before": aspectResult.before, "aspect_value_after": aspectResult.after,
            "format_value_before": formatResult.before, "format_value_after": formatResult.after,
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
        ], exitCode: 1)
    }
    let freshPane = locatePanes(in: freshWindow).content ?? freshWindow
    guard let freshComposer = findTextAreaByDesc(in: freshPane, needles: videoDescs) else {
        emitJSON([
            "ok": false, "status": "failed", "view": "videos", "error": "composer_not_found",
            "aspect_value_before": aspectResult.before, "aspect_value_after": aspectResult.after,
            "format_value_before": formatResult.before, "format_value_after": formatResult.after,
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
        ], exitCode: 1)
    }
    if let draftError = checkComposerEmptyForSend(freshComposer) {
        emitJSON([
            "ok": false, "status": "failed", "view": "videos", "error": draftError,
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
        ], exitCode: 1)
    }

    let baselineTexts = collectContentTexts(in: freshPane, composer: freshComposer)
    let setStatus = AXUIElementSetAttributeValue(freshComposer, kAXValueAttribute as CFString, prompt as CFTypeRef)
    guard setStatus == .success else {
        clearDraftPreSubmitOnly(freshComposer, expectedPrompt: prompt, expectedPID: app.processIdentifier)
        emitJSON([
            "ok": false, "status": "failed", "view": "videos",
            "error": "composer_set_failed_\(setStatus.rawValue)",
            "aspect_value_before": aspectResult.before, "aspect_value_after": aspectResult.after,
            "format_value_before": formatResult.before, "format_value_after": formatResult.after,
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
        ], exitCode: 1)
    }
    Thread.sleep(forTimeInterval: 0.2)
    let expectedTrimmed = prompt.trimmingCharacters(in: .whitespacesAndNewlines)
    guard axString(freshComposer, kAXValueAttribute).trimmingCharacters(in: .whitespacesAndNewlines) == expectedTrimmed else {
        clearDraftPreSubmitOnly(freshComposer, expectedPrompt: prompt, expectedPID: app.processIdentifier)
        emitJSON([
            "ok": false, "status": "failed", "view": "videos", "error": "composer_readback_mismatch",
            "aspect_value_before": aspectResult.before, "aspect_value_after": aspectResult.after,
            "format_value_before": formatResult.before, "format_value_after": formatResult.after,
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
        ], exitCode: 1)
    }

    guard ensureNoOpenMenus(for: app, allowFocus: allowFocus, timeoutSec: 1.0) else {
        clearDraftPreSubmitOnly(freshComposer, expectedPrompt: prompt, expectedPID: app.processIdentifier)
        emitJSON([
            "ok": false, "status": "failed", "view": "videos", "error": "open_menu_blocking",
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
        ], exitCode: 1)
    }

    let sendWindowLookup = lookupPrimaryWindow(for: app)
    guard case .ok(let liveWin) = sendWindowLookup else {
        clearDraftPreSubmitOnly(freshComposer, expectedPrompt: prompt, expectedPID: app.processIdentifier)
        emitJSON([
            "ok": false, "status": "failed", "view": "videos", "submitted": false,
            "error": windowLookupErrorCode(sendWindowLookup),
            "aspect_value_before": aspectResult.before, "aspect_value_after": aspectResult.after,
            "format_value_before": formatResult.before, "format_value_after": formatResult.after,
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
        ], exitCode: 1)
    }
    guard matchesViewSignature("videos", in: liveWin), findOpenMenus(in: liveWin).isEmpty else {
        clearDraftPreSubmitOnly(freshComposer, expectedPrompt: prompt, expectedPID: app.processIdentifier)
        emitJSON([
            "ok": false, "status": "failed", "view": "videos", "submitted": false,
            "error": "pre_send_window_verification_failed",
            "aspect_value_before": aspectResult.before, "aspect_value_after": aspectResult.after,
            "format_value_before": formatResult.before, "format_value_after": formatResult.after,
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
        ], exitCode: 1)
    }
    let sendPane = locatePanes(in: liveWin).content ?? liveWin
    guard let sendComposer = findTextAreaByDesc(in: sendPane, needles: videoDescs) ?? findComposer(in: sendPane) else {
        clearDraftPreSubmitOnly(freshComposer, expectedPrompt: prompt, expectedPID: app.processIdentifier)
        emitJSON([
            "ok": false, "status": "failed", "view": "videos", "submitted": false,
            "error": "composer_not_found_in_live_window",
            "aspect_value_before": aspectResult.before, "aspect_value_after": aspectResult.after,
            "format_value_before": formatResult.before, "format_value_after": formatResult.after,
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
        ], exitCode: 1)
    }
    guard axString(sendComposer, kAXValueAttribute).trimmingCharacters(in: .whitespacesAndNewlines) == expectedTrimmed else {
        clearDraftPreSubmitOnly(freshComposer, expectedPrompt: prompt, expectedPID: app.processIdentifier)
        emitJSON([
            "ok": false, "status": "failed", "view": "videos", "submitted": false,
            "error": "composer_readback_mismatch_before_send",
            "aspect_value_before": aspectResult.before, "aspect_value_after": aspectResult.after,
            "format_value_before": formatResult.before, "format_value_after": formatResult.after,
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
        ], exitCode: 1)
    }
    let baselineMediaCount = countMediaElements(in: sendPane)
    var sendAttempted = false
    if let sendButton = findMediaSendButton(in: sendPane) {
        // Any safePress call on sendButton is indeterminate: treat as attempted,
        // never fall back to Return, and never report not_submittable.
        _ = safePress(sendButton)
        sendAttempted = true
    } else if guardedReturnEligible(composer: sendComposer, app: app, allowFocus: allowFocus, focusIfNeeded: true) {
        sendAttempted = postReturnToPID(app.processIdentifier)
    }

    guard sendAttempted else {
        clearDraftPreSubmitOnly(freshComposer, expectedPrompt: prompt, expectedPID: app.processIdentifier)
        emitJSON([
            "ok": false, "status": "not_submittable", "view": "videos", "submitted": false,
            "error": "send_trigger_not_successful",
            "aspect_value_before": aspectResult.before, "aspect_value_after": aspectResult.after,
            "format_value_before": formatResult.before, "format_value_after": formatResult.after,
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
        ], exitCode: 1)
    }

    // Never clear or retry once sendAttempted is true (including maybe_sent).
    let confirmation = confirmTriggeredSend(
        app: app, baselineTexts: baselineTexts, prompt: prompt,
        initialComposer: sendComposer, timeoutSec: timeoutSec
    )
    guard confirmation.confirmed else {
        emitJSON([
            "ok": false, "status": "maybe_sent", "view": "videos", "submitted": true,
            "error": "send_not_confirmed",
            "aspect_value_before": aspectResult.before, "aspect_value_after": aspectResult.after,
            "format_value_before": formatResult.before, "format_value_after": formatResult.after,
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
            "frontmost_before": frontmostDict(frontBefore), "frontmost_after": frontmostDict(frontmostAppInfo()),
        ], exitCode: 1)
    }
    let finalStatus = settledMediaStatus(
        app: app, baselineTexts: baselineTexts, baselineMediaCount: baselineMediaCount,
        prompt: prompt, initialComposer: sendComposer,
        sawStopInitial: confirmation.sawStop, timeoutSec: timeoutSec
    )
    guard finalStatus != "maybe_sent" else {
        emitJSON([
            "ok": false, "status": "maybe_sent", "view": "videos", "submitted": true,
            "error": "post_send_poll_interrupted",
            "aspect_value_before": aspectResult.before, "aspect_value_after": aspectResult.after,
            "format_value_before": formatResult.before, "format_value_after": formatResult.after,
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
            "frontmost_before": frontmostDict(frontBefore), "frontmost_after": frontmostDict(frontmostAppInfo()),
        ], exitCode: 1)
    }
    emitJSON([
        "ok": true, "status": finalStatus, "view": "videos", "submitted": true,
        "aspect_value_before": aspectResult.before, "aspect_value_after": aspectResult.after,
        "format_value_before": formatResult.before, "format_value_after": formatResult.after,
        "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
        "frontmost_before": frontmostDict(frontBefore), "frontmost_after": frontmostDict(frontmostAppInfo()),
    ], exitCode: 0)
}

private func findAgentComposer(in contentPane: AXUIElement) -> (element: AXUIElement, kind: String)? {
    if let task = findFirst(in: contentPane, maxDepth: 16, skipSubtree: isSidebarOutline, matching: { element in
        axRole(element) == "AXTextArea" && axDesc(element) == "接下来做什么？"
    }) {
        return (task, "task")
    }
    if let hub = findFirst(in: contentPane, maxDepth: 16, skipSubtree: isSidebarOutline, matching: { element in
        axRole(element) == "AXTextArea" && axDesc(element) == "问问 Gemini"
    }) {
        return (hub, "hub")
    }
    return nil
}

private func findElementByID(_ identifier: String, in root: AXUIElement) -> AXUIElement? {
    findFirst(in: root, maxDepth: 18, matching: { axID($0) == identifier })
}

private func readPresence(in window: AXUIElement) -> String {
    guard let spark = findElementByID("your_gemini_presence_spark", in: window) else { return "" }
    return axString(spark, kAXValueAttribute)
}

private func emitAgentMaybeSent(
    error: String,
    presenceAfter: String,
    composerKind: String,
    nonceFound: Bool,
    preFingerprint: String,
    frontBefore: (name: String, pid: Int32)
) -> Never {
    emitJSON([
        "ok": false, "status": "maybe_sent", "view": "agent", "submitted": true,
        "error": error,
        "presence_after": presenceAfter,
        "composer_kind": composerKind, "nonce_found": nonceFound,
        "pre_fingerprint": preFingerprint,
        "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
        "frontmost_before": frontmostDict(frontBefore),
        "frontmost_after": frontmostDict(frontmostAppInfo()),
    ], exitCode: 1)
}

private func handleAgentSend(
    promptFile: String,
    nonce: String,
    connectors: [String],
    submit: Bool,
    allowFocus: Bool,
    timeoutSec: Double
) -> Never {
    let allowedConnectors = Set(connectors.map { $0.lowercased() })
    // Validate mentions before any window lookup/navigation/UI mutation.
    let prompt: String
    switch safeReadPromptFile(path: promptFile) {
    case .success(let value): prompt = value
    case .failure(let err):
        emitJSON(["ok": false, "status": "failed", "view": "agent", "error": err.reason], exitCode: 1)
    }
    if let mentionError = validateAtMentions(in: prompt, allowedConnectors: allowedConnectors) {
        emitJSON(["ok": false, "status": "failed", "view": "agent", "error": mentionError], exitCode: 1)
    }

    let frontBefore = frontmostAppInfo()
    let (app, _) = requireLiveWindowResult()
    let nav = navigateToView("agent", for: app)
    guard nav.ok else {
        emitJSON([
            "ok": false, "status": "failed", "view": "agent", "error": nav.error,
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
        ], exitCode: 1)
    }

    let (_, liveWindow) = requireLiveWindowResult()
    let contentPane = locatePanes(in: liveWindow).content ?? liveWindow
    let presenceBefore = readPresence(in: liveWindow)
    let taskPillFound = findElementByID("your_gemini_current_task_pill_accessibility", in: liveWindow) != nil
    guard let composerMatch = findAgentComposer(in: contentPane) else {
        emitJSON([
            "ok": false, "status": "failed", "view": "agent", "error": "composer_not_found",
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
        ], exitCode: 1)
    }
    let composer = composerMatch.element
    let composerKind = composerMatch.kind
    if let draftError = checkComposerEmptyForSend(composer) {
        emitJSON([
            "ok": false, "status": "failed", "view": "agent", "error": draftError,
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
        ], exitCode: 1)
    }
    guard ensureNoOpenMenus(for: app, allowFocus: allowFocus, timeoutSec: 1.0) else {
        emitJSON([
            "ok": false, "status": "failed", "view": "agent", "error": "open_menu_blocking",
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
        ], exitCode: 1)
    }

    if !submit {
        emitJSON([
            "ok": true,
            "status": "dry_run",
            "view": "agent",
            "composer_found": true,
            "composer_kind": composerKind,
            "presence": presenceBefore,
            "task_pill_found": taskPillFound,
            "send_button_found": findMediaSendButton(in: contentPane) != nil,
            "draft_empty": true,
            "open_menus": 0,
            "submitted": false,
            "local_artifact_path": jsonNull(),
            "artifact_sha256": jsonNull(),
            "frontmost_before": frontmostDict(frontBefore),
            "frontmost_after": frontmostDict(frontmostAppInfo()),
        ], exitCode: 0)
    }

    let baselineTexts = collectContentTexts(in: contentPane, composer: composer)
    let preFingerprint = "\(presenceBefore)|\(composerKind)|\(baselineTexts.count)"
    let setStatus = AXUIElementSetAttributeValue(composer, kAXValueAttribute as CFString, prompt as CFTypeRef)
    guard setStatus == .success else {
        clearDraftPreSubmitOnly(composer, expectedPrompt: prompt, expectedPID: app.processIdentifier)
        emitJSON([
            "ok": false, "status": "failed", "view": "agent",
            "error": "composer_set_failed_\(setStatus.rawValue)",
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
        ], exitCode: 1)
    }
    Thread.sleep(forTimeInterval: 0.25)
    let expectedTrimmed = prompt.trimmingCharacters(in: .whitespacesAndNewlines)
    guard axString(composer, kAXValueAttribute).trimmingCharacters(in: .whitespacesAndNewlines) == expectedTrimmed else {
        clearDraftPreSubmitOnly(composer, expectedPrompt: prompt, expectedPID: app.processIdentifier)
        emitJSON([
            "ok": false, "status": "failed", "view": "agent", "error": "composer_readback_mismatch",
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
        ], exitCode: 1)
    }

    // Check immediately after text entry for an unexpected @ mention popup.
    if let windowAfterText = primaryWindow(for: app), !findOpenMenus(in: windowAfterText).isEmpty,
       connectors.isEmpty {
        _ = ensureNoOpenMenus(for: app, allowFocus: allowFocus, timeoutSec: 0.4)
        clearDraftPreSubmitOnly(composer, expectedPrompt: prompt, expectedPID: app.processIdentifier)
        emitJSON([
            "ok": false, "status": "failed", "view": "agent", "error": "unexpected_mention_popup",
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
        ], exitCode: 1)
    }

    guard ensureNoOpenMenus(for: app, allowFocus: allowFocus, timeoutSec: 1.0) else {
        clearDraftPreSubmitOnly(composer, expectedPrompt: prompt, expectedPID: app.processIdentifier)
        emitJSON([
            "ok": false, "status": "failed", "view": "agent", "submitted": false,
            "error": "open_menu_blocking",
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
            "frontmost_before": frontmostDict(frontBefore), "frontmost_after": frontmostDict(frontmostAppInfo()),
        ], exitCode: 1)
    }

    let sendWindowLookup = lookupPrimaryWindow(for: app)
    guard case .ok(let liveWin) = sendWindowLookup else {
        clearDraftPreSubmitOnly(composer, expectedPrompt: prompt, expectedPID: app.processIdentifier)
        emitJSON([
            "ok": false, "status": "failed", "view": "agent", "submitted": false,
            "error": windowLookupErrorCode(sendWindowLookup),
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
            "frontmost_before": frontmostDict(frontBefore), "frontmost_after": frontmostDict(frontmostAppInfo()),
        ], exitCode: 1)
    }
    guard matchesViewSignature("agent", in: liveWin), findOpenMenus(in: liveWin).isEmpty else {
        clearDraftPreSubmitOnly(composer, expectedPrompt: prompt, expectedPID: app.processIdentifier)
        emitJSON([
            "ok": false, "status": "failed", "view": "agent", "submitted": false,
            "error": "pre_send_window_verification_failed",
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
            "frontmost_before": frontmostDict(frontBefore), "frontmost_after": frontmostDict(frontmostAppInfo()),
        ], exitCode: 1)
    }
    let sendPane = locatePanes(in: liveWin).content ?? liveWin
    guard let sendComposer = findAgentComposer(in: sendPane)?.element ?? findComposer(in: sendPane) else {
        clearDraftPreSubmitOnly(composer, expectedPrompt: prompt, expectedPID: app.processIdentifier)
        emitJSON([
            "ok": false, "status": "failed", "view": "agent", "submitted": false,
            "error": "composer_not_found_in_live_window",
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
            "frontmost_before": frontmostDict(frontBefore), "frontmost_after": frontmostDict(frontmostAppInfo()),
        ], exitCode: 1)
    }
    guard axString(sendComposer, kAXValueAttribute).trimmingCharacters(in: .whitespacesAndNewlines) == expectedTrimmed else {
        clearDraftPreSubmitOnly(composer, expectedPrompt: prompt, expectedPID: app.processIdentifier)
        emitJSON([
            "ok": false, "status": "failed", "view": "agent", "submitted": false,
            "error": "composer_readback_mismatch_before_send",
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
            "frontmost_before": frontmostDict(frontBefore), "frontmost_after": frontmostDict(frontmostAppInfo()),
        ], exitCode: 1)
    }
    var sendAttempted = false
    if let sendButton = findMediaSendButton(in: sendPane) {
        // Any safePress call on sendButton is indeterminate: treat as attempted,
        // never fall back to Return, and never report not_submittable.
        _ = safePress(sendButton)
        sendAttempted = true
    } else if guardedReturnEligible(composer: sendComposer, app: app, allowFocus: allowFocus, focusIfNeeded: false) {
        sendAttempted = postReturnToPID(app.processIdentifier)
    }

    guard sendAttempted else {
        // Pre-trigger failure only: no action succeeded or Return was posted.
        clearDraftPreSubmitOnly(composer, expectedPrompt: prompt, expectedPID: app.processIdentifier)
        emitJSON([
            "ok": false, "status": "not_submittable", "view": "agent", "submitted": false,
            "error": "send_trigger_not_successful",
            "composer_kind": composerKind, "nonce_found": false,
            "pre_fingerprint": preFingerprint,
            "local_artifact_path": jsonNull(), "artifact_sha256": jsonNull(),
            "frontmost_before": frontmostDict(frontBefore), "frontmost_after": frontmostDict(frontmostAppInfo()),
        ], exitCode: 1)
    }

    // Post-trigger: preserve the scene on maybe_sent; never clear or Escape.
    let expectedPID = app.processIdentifier
    var nonceSeen = false
    var lastPresence = presenceBefore
    let extraConfirm: (AXUIElement) -> Bool = { window in
        let pane = locatePanes(in: window).content ?? window
        if !nonce.isEmpty {
            let texts = collectNonComposerTexts(in: pane, composer: nil)
            if occurrenceCount(of: nonce, in: texts) > 0 {
                nonceSeen = true
                return true
            }
        }
        let currentPresence = readPresence(in: window)
        return !currentPresence.isEmpty && currentPresence != "空闲"
    }
    let confirmation = confirmTriggeredSend(
        app: app, baselineTexts: baselineTexts, prompt: prompt,
        initialComposer: sendComposer, timeoutSec: timeoutSec,
        allowTextChange: false, extraCheck: extraConfirm
    )
    guard confirmation.confirmed else {
        let currentPresence = livePostSendWindow(expectedPID: expectedPID)
            .map { readPresence(in: $0) } ?? lastPresence
        emitAgentMaybeSent(
            error: "send_not_confirmed", presenceAfter: currentPresence,
            composerKind: composerKind, nonceFound: nonceSeen,
            preFingerprint: preFingerprint, frontBefore: frontBefore
        )
    }

    var sawStop = confirmation.sawStop
    var lastReply = ""
    var lastReplyChange = Date()
    var replySettled = false
    let settleDeadline = Date().addingTimeInterval(min(timeoutSec, confirmation.sawStop ? 30.0 : 5.0))
    while Date() < settleDeadline {
        Thread.sleep(forTimeInterval: 0.25)
        guard let live = livePostSendWindow(expectedPID: expectedPID) else {
            emitAgentMaybeSent(
                error: "post_send_poll_interrupted", presenceAfter: lastPresence,
                composerKind: composerKind, nonceFound: nonceSeen,
                preFingerprint: preFingerprint, frontBefore: frontBefore
            )
        }
        let window = live
        let pane = locatePanes(in: window).content ?? window
        let stopActive = findStopButton(in: pane) != nil
        if stopActive {
            sawStop = true
        }
        lastPresence = readPresence(in: window)
        let texts = collectNonComposerTexts(in: pane, composer: nil)
        if !nonce.isEmpty, occurrenceCount(of: nonce, in: texts) > 0 {
            nonceSeen = true
        }
        let reply = extractAssistantText(before: baselineTexts, after: texts, prompt: prompt)
        if reply != lastReply {
            lastReply = reply
            lastReplyChange = Date()
        }
        if !stopActive, !reply.isEmpty, Date().timeIntervalSince(lastReplyChange) >= 0.8 {
            replySettled = true
            break
        }
    }

    guard let finalLive = livePostSendWindow(expectedPID: expectedPID) else {
        emitAgentMaybeSent(
            error: "post_send_poll_interrupted", presenceAfter: lastPresence,
            composerKind: composerKind, nonceFound: nonceSeen,
            preFingerprint: preFingerprint, frontBefore: frontBefore
        )
    }
    let finalWindow = finalLive
    let finalPane = locatePanes(in: finalWindow).content ?? finalWindow
    let finalTexts = collectNonComposerTexts(in: finalPane, composer: nil)
    if !nonce.isEmpty, occurrenceCount(of: nonce, in: finalTexts) > 0 {
        nonceSeen = true
    }
    let finalStopActive = findStopButton(in: finalPane) != nil
    let changedContent = !extractAssistantText(before: baselineTexts, after: finalTexts, prompt: prompt).isEmpty
    let stopClearedWithChangedContent = sawStop && !finalStopActive && changedContent && replySettled
    let nonceWithSettledText = nonceSeen && replySettled && !finalStopActive
    let finalStatus = (stopClearedWithChangedContent || nonceWithSettledText) ? "rendered" : "submitted"
    emitJSON([
        "ok": true, "status": finalStatus, "view": "agent", "submitted": true,
        "presence_after": readPresence(in: finalWindow),
        "composer_kind": composerKind,
        "nonce_found": nonceSeen,
        "pre_fingerprint": preFingerprint,
        "local_artifact_path": jsonNull(),
        "artifact_sha256": jsonNull(),
        "frontmost_before": frontmostDict(frontBefore),
        "frontmost_after": frontmostDict(frontmostAppInfo()),
    ], exitCode: 0)
}

private func handleAgentStatus(nonce: String) -> Never {
    // Strictly read-only: no navigation, no presses, no focus, no posted events.
    guard AXIsProcessTrusted() else {
        emitJSON(["ok": false, "status": "unknown", "error": "ax_not_trusted"], exitCode: 1)
    }
    guard let app = findGeminiApp() else {
        emitJSON(["ok": false, "status": "unknown", "error": "gemini_not_running"], exitCode: 1)
    }
    let lookup = lookupPrimaryWindow(for: app)
    guard case .ok(let window) = lookup else {
        emitJSON([
            "ok": false, "status": "unknown", "error": windowLookupErrorCode(lookup),
        ], exitCode: 1)
    }
    let contentPane = locatePanes(in: window).content ?? window
    let spark = findElementByID("your_gemini_presence_spark", in: window)
    let taskPill = findElementByID("your_gemini_current_task_pill_accessibility", in: window)
    let composer = findAgentComposer(in: contentPane)?.element ?? findComposer(in: contentPane)
    let texts = collectNonComposerTexts(in: contentPane, composer: composer)
    let nonceMatches = occurrenceCount(of: nonce, in: texts)
    let nonceState: String
    if nonce.isEmpty {
        nonceState = "not_requested"
    } else if nonceMatches == 1 {
        nonceState = "matched"
    } else if nonceMatches > 1 {
        nonceState = "ambiguous"
    } else {
        nonceState = "not_found"
    }

    emitJSON([
        "ok": true,
        "status": "ok",
        "presence": spark.map { axString($0, kAXValueAttribute) } ?? "",
        "task_pill_found": taskPill != nil,
        "task_pill_desc": taskPill.map(axDesc) ?? "",
        "task_pill_help": taskPill.map(axHelp) ?? "",
        "window_title": axTitle(window),
        "composer_desc": composer.map(axDesc) ?? "",
        "is_running": findStopButton(in: contentPane) != nil,
        "nonce_matches": nonceMatches,
        "nonce_match_state": nonceState,
        "frontmost": frontmostDict(frontmostAppInfo()),
    ], exitCode: 0)
}

private func findSettingsMenuItem(for app: NSRunningApplication) -> AXUIElement? {
    let appElement = AXUIElementCreateApplication(app.processIdentifier)
    guard let menuBar = asAXElement(axCopy(appElement, kAXMenuBarAttribute)) else { return nil }
    let titles: Set<String> = [
        "\u{8bbe}\u{7f6e}",
        "\u{8bbe}\u{7f6e}\u{2026}",
        "\u{8bbe}\u{7f6e}...",
        "Settings",
        "Settings...",
        "Settings\u{2026}",
        "Preferences",
        "Preferences...",
        "Preferences\u{2026}",
    ]
    return findFirst(in: menuBar, maxDepth: 5) { element in
        guard axRole(element) == "AXMenuItem" else { return false }
        let title = axTitle(element)
        if titles.contains(title) { return true }
        let cmdChar = axString(element, "AXMenuItemCmdChar")
        let modifiers = axString(element, "AXMenuItemCmdModifiers")
        return cmdChar == "," && (modifiers.isEmpty || modifiers == "0")
    }
}

private func handleSettingsOpen() -> Never {
    let app = requireRunningApp()
    guard let item = findSettingsMenuItem(for: app) else {
        emitJSON([
            "ok": false,
            "opened": false,
            "error": "settings_menu_item_not_found",
        ], exitCode: 1)
    }
    let status = safePress(item)
    guard status == .success else {
        emitJSON([
            "ok": false,
            "opened": false,
            "error": "settings_press_failed_\(status.rawValue)",
        ], exitCode: 1)
    }
    emitJSON([
        "ok": true,
        "opened": true,
    ])
}

private func run() {
    let args = Array(CommandLine.arguments.dropFirst())
    guard let subcommand = args.first else {
        emitJSON(["ok": false, "error": "missing_subcommand"], exitCode: 1)
    }
    let rest = Array(args.dropFirst())

    switch subcommand {
    case "mode-status":
        handleModeStatus()
    case "sidebar-list":
        handleSidebarList()
    case "sidebar-filter":
        let action = rest.first ?? "status"
        guard action == "status" || action == "all" || action == "needs-attention"
                || action == "ready" || action == "in-progress" else {
            emitJSON(["ok": false, "error": "invalid_filter_action"], exitCode: 1)
        }
        guard rest.count <= 1 else {
            emitJSON(["ok": false, "error": "unexpected_args"], exitCode: 1)
        }
        handleSidebarFilter(action: action)
    case "sidebar-toggle":
        handleSidebarToggle()
    case "mini-chat-toggle":
        handleMiniChatToggle()
    case "search-open":
        handleSearchOpen()
    case "settings-open":
        handleSettingsOpen()
    case "model-read":
        handleModelRead()
    case "model-next":
        handleModelNext()
    case "model-prev":
        handleModelPrev()
    case "view-probe":
        var view = ""
        var restore = false
        var idx = 0
        while idx < rest.count {
            let arg = rest[idx]
            if arg == "--view", idx + 1 < rest.count {
                view = rest[idx + 1]
                idx += 2
            } else if arg == "--restore" {
                restore = true
                idx += 1
            } else {
                emitJSON(["ok": false, "error": "unknown_arg_\(arg)"], exitCode: 1)
            }
        }
        guard !view.isEmpty else {
            emitJSON(["ok": false, "error": "missing_view"], exitCode: 1)
        }
        handleViewProbe(view: view, restore: restore)
    case "chat-send":
        var promptFile = ""
        var tempChat = false
        var timeoutSec = 120.0
        var idx = 0
        while idx < rest.count {
            let arg = rest[idx]
            if arg == "--prompt-file", idx + 1 < rest.count {
                promptFile = rest[idx + 1]
                idx += 2
            } else if arg == "--temp-chat" {
                tempChat = true
                idx += 1
            } else if arg == "--timeout", idx + 1 < rest.count {
                guard let parsed = Double(rest[idx + 1]), parsed > 0, parsed <= 3600 else {
                    emitJSON(["ok": false, "error": "invalid_timeout"], exitCode: 1)
                }
                timeoutSec = parsed
                idx += 2
            } else {
                emitJSON(["ok": false, "error": "unknown_arg_\(arg)"], exitCode: 1)
            }
        }
        guard !promptFile.isEmpty else {
            emitJSON(["ok": false, "error": "missing_prompt_file"], exitCode: 1)
        }
        handleChatSend(promptFile: promptFile, tempChat: tempChat, timeoutSec: timeoutSec)
    case "image-gen":
        var promptFile = ""
        var submit = false
        var allowFocus = false
        var timeoutSec = 90.0
        var idx = 0
        while idx < rest.count {
            let arg = rest[idx]
            if arg == "--prompt-file", idx + 1 < rest.count {
                promptFile = rest[idx + 1]
                idx += 2
            } else if arg == "--submit" {
                submit = true
                idx += 1
            } else if arg == "--allow-focus" {
                allowFocus = true
                idx += 1
            } else if arg == "--timeout", idx + 1 < rest.count {
                guard let parsed = Double(rest[idx + 1]), parsed > 0, parsed <= 3600 else {
                    emitJSON(["ok": false, "error": "invalid_timeout"], exitCode: 1)
                }
                timeoutSec = parsed
                idx += 2
            } else {
                emitJSON(["ok": false, "error": "unknown_arg_\(arg)"], exitCode: 1)
            }
        }
        guard !promptFile.isEmpty else {
            emitJSON(["ok": false, "error": "missing_prompt_file"], exitCode: 1)
        }
        handleImageGen(promptFile: promptFile, submit: submit, allowFocus: allowFocus, timeoutSec: timeoutSec)
    case "video-gen":
        var promptFile = ""
        var format = ""
        var aspect = ""
        var submit = false
        var allowFocus = false
        var timeoutSec = 90.0
        var idx = 0
        while idx < rest.count {
            let arg = rest[idx]
            if arg == "--prompt-file", idx + 1 < rest.count {
                promptFile = rest[idx + 1]
                idx += 2
            } else if arg == "--format", idx + 1 < rest.count {
                format = rest[idx + 1]
                idx += 2
            } else if arg == "--aspect", idx + 1 < rest.count {
                aspect = rest[idx + 1]
                idx += 2
            } else if arg == "--submit" {
                submit = true
                idx += 1
            } else if arg == "--allow-focus" {
                allowFocus = true
                idx += 1
            } else if arg == "--timeout", idx + 1 < rest.count {
                guard let parsed = Double(rest[idx + 1]), parsed > 0, parsed <= 3600 else {
                    emitJSON(["ok": false, "error": "invalid_timeout"], exitCode: 1)
                }
                timeoutSec = parsed
                idx += 2
            } else {
                emitJSON(["ok": false, "error": "unknown_arg_\(arg)"], exitCode: 1)
            }
        }
        guard !promptFile.isEmpty else {
            emitJSON(["ok": false, "error": "missing_prompt_file"], exitCode: 1)
        }
        guard format == "video" || format == "gif" else {
            emitJSON(["ok": false, "error": "invalid_format"], exitCode: 1)
        }
        guard aspect == "16:9" || aspect == "9:16" else {
            emitJSON(["ok": false, "error": "invalid_aspect"], exitCode: 1)
        }
        handleVideoGen(
            promptFile: promptFile, format: format, aspect: aspect,
            submit: submit, allowFocus: allowFocus, timeoutSec: timeoutSec
        )
    case "agent-send":
        var promptFile = ""
        var nonce = ""
        var connectors: [String] = []
        var submit = false
        var allowFocus = false
        var timeoutSec = 120.0
        var idx = 0
        while idx < rest.count {
            let arg = rest[idx]
            if arg == "--prompt-file", idx + 1 < rest.count {
                promptFile = rest[idx + 1]
                idx += 2
            } else if arg == "--nonce", idx + 1 < rest.count {
                nonce = rest[idx + 1]
                idx += 2
            } else if arg == "--connector", idx + 1 < rest.count {
                connectors.append(rest[idx + 1])
                idx += 2
            } else if arg == "--submit" {
                submit = true
                idx += 1
            } else if arg == "--allow-focus" {
                allowFocus = true
                idx += 1
            } else if arg == "--timeout", idx + 1 < rest.count {
                guard let parsed = Double(rest[idx + 1]), parsed > 0, parsed <= 3600 else {
                    emitJSON(["ok": false, "error": "invalid_timeout"], exitCode: 1)
                }
                timeoutSec = parsed
                idx += 2
            } else {
                emitJSON(["ok": false, "error": "unknown_arg_\(arg)"], exitCode: 1)
            }
        }
        guard !promptFile.isEmpty else {
            emitJSON(["ok": false, "error": "missing_prompt_file"], exitCode: 1)
        }
        handleAgentSend(
            promptFile: promptFile, nonce: nonce, connectors: connectors,
            submit: submit, allowFocus: allowFocus, timeoutSec: timeoutSec
        )
    case "agent-status":
        var nonce = ""
        var idx = 0
        while idx < rest.count {
            let arg = rest[idx]
            if arg == "--nonce", idx + 1 < rest.count {
                nonce = rest[idx + 1]
                idx += 2
            } else {
                emitJSON(["ok": false, "error": "unknown_arg_\(arg)"], exitCode: 1)
            }
        }
        handleAgentStatus(nonce: nonce)
    default:
        emitJSON(["ok": false, "error": "unknown_subcommand_\(subcommand)"], exitCode: 1)
    }
}

run()
