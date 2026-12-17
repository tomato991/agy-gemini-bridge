// Package guard implements the cheap hook paths without starting Python.
package guard

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path"
	"path/filepath"
	"strings"
)

// Run handles one hook. The CLI supplies flags; an omitted event is read from
// the payload. The Python policy owns complex cases if available.
func Run(platform, event, pyFallback string, in io.Reader, out, errOut io.Writer) int {
	platform = strings.ToLower(strings.TrimSpace(platform))
	if platform == "" {
		platform = "agy"
	}
	if platform != "agy" && platform != "claude" {
		fmt.Fprintln(errOut, "guard: expected --platform agy or claude")
		return 2
	}
	event = strings.TrimSpace(event)
	switch event {
	case "", "PreToolUse", "PostToolUse", "PreInvocation", "UserPromptSubmit", "SessionStart", "Stop":
	default:
		fmt.Fprintln(errOut, "guard: unsupported event")
		return 2
	}

	if os.Getenv("AGY_DISABLE_BRIDGE_GUARD_HOOK") == "1" ||
		os.Getenv("AGY_BRIDGE_INTERNAL_CALL") == "1" ||
		os.Getenv("AGY_CICD_WATCHDOG_ACTIVE") == "1" {
		return reply(out, platform, event, false)
	}

	const maxInput = 16 << 20
	raw, err := io.ReadAll(io.LimitReader(in, maxInput+1))
	if err != nil || len(raw) > maxInput {
		fmt.Fprintln(errOut, "guard: cannot read hook input")
		if event == "PreToolUse" {
			return reply(out, platform, event, true)
		}
		return 1
	}
	data := bytes.TrimSpace(raw)
	empty := len(data) == 0 || bytes.Equal(data, []byte("{}"))
	if empty && event != "SessionStart" && event != "Stop" {
		return reply(out, platform, event, false)
	}

	var payload map[string]any
	valid := !empty && json.Unmarshal(data, &payload) == nil && payload != nil
	effective := event
	if effective == "" {
		effective = field(payload, "hookEventName", "hook_event_name")
	}
	name, args := toolCall(payload)
	if valid && effective == "PreToolUse" && name != "" && !watched(name) {
		return reply(out, platform, effective, false)
	}
	if effective == "PreToolUse" && ((!valid && !empty) || name == "" || secretReadAt(name, args, field(payload, "cwd", "Cwd"))) {
		return reply(out, platform, effective, true)
	}
	if pyFallback != "" {
		argv := []string{pyFallback, "--platform", platform}
		if event != "" {
			argv = append(argv, "--event", event)
		}
		cmd := exec.Command("python3", argv...)
		protected := effective == "PreToolUse" && (secretCheckedTool(name) || name == "call_mcp_tool")
		var response bytes.Buffer
		cmd.Stdin, cmd.Stdout, cmd.Stderr = bytes.NewReader(raw), out, errOut
		if protected {
			cmd.Stdout = &response
		}
		err = cmd.Run()
		if err == nil {
			if protected {
				var result map[string]any
				if json.Unmarshal(response.Bytes(), &result) != nil || result == nil {
					return reply(out, platform, effective, true)
				}
				if _, err := out.Write(response.Bytes()); err != nil {
					return 1
				}
			}
			return 0
		}
		var exit *exec.ExitError
		if errors.As(err, &exit) {
			if effective == "PreToolUse" && (secretCheckedTool(name) || name == "call_mcp_tool") {
				return reply(out, platform, effective, true)
			}
			return exit.ExitCode()
		}
		// A missing interpreter is standalone mode. Never mask a broken
		// deployment or a Python policy failure with an allow response.
		if !errors.Is(err, exec.ErrNotFound) && !errors.Is(err, os.ErrNotExist) {
			if protected {
				return reply(out, platform, effective, true)
			}
			fmt.Fprintln(errOut, "guard: cannot start Python policy:", err)
			return 1
		}
	}
	if platform == "claude" && !valid && !empty {
		return reply(out, platform, "", false)
	}
	return reply(out, platform, effective, false)
}

func reply(out io.Writer, platform, event string, deny bool) int {
	s := "{}"
	if event == "PreToolUse" {
		switch {
		case platform == "claude" && deny:
			s = `{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"Sensitive file read blocked"}}`
		case platform == "claude":
			s = `{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"allow"}}`
		case deny:
			s = `{"decision":"deny","reason":"Sensitive file read blocked"}`
		default:
			s = `{"decision":"allow"}`
		}
	}
	if _, err := fmt.Fprintln(out, s); err != nil {
		return 1
	}
	return 0
}

func field(m map[string]any, names ...string) string {
	for _, k := range names {
		if s, ok := m[k].(string); ok && strings.TrimSpace(s) != "" {
			return strings.TrimSpace(s)
		}
	}
	return ""
}

func toolCall(p map[string]any) (string, any) {
	if call, ok := p["toolCall"].(map[string]any); ok {
		return field(call, "name"), call["args"]
	}
	return field(p, "tool_name"), p["tool_input"]
}

func readTool(name string) bool {
	switch name {
	case "read_file", "Read", "view_file", "mcp_agy-fast_fast_read_slices", "fast_read_slices":
		return true
	}
	return false
}

func watched(name string) bool {
	switch name {
	case "swarm", "invoke_subagent", "run_workflow", "search_web", "WebSearch",
		"Grep", "grep_search", "mcp_agy-fast_fast_batch_search", "fast_batch_search",
		"mcp_agy-gemini-bridge_bridge_run", "mcp_agy-gemini-bridge_bridge_jobs",
		"mcp_agy-gemini-bridge_run", "mcp_agy-gemini-bridge_jobs",
		"bridge_run", "bridge_jobs", "run", "jobs", "run_command", "call_mcp_tool":
		return true
	}
	return readTool(name)
}

func decodeArgs(v any) any {
	if s, ok := v.(string); ok {
		var parsed any
		if json.Unmarshal([]byte(s), &parsed) == nil {
			return parsed
		}
	}
	return v
}

func secretCheckedTool(name string) bool {
	if readTool(name) {
		return true
	}
	switch name {
	case "mcp_agy-gemini-bridge_bridge_run", "mcp_agy-gemini-bridge_run", "bridge_run", "run":
		return true
	}
	return false
}

func secretReadAt(name string, args any, cwd string) bool {
	args = decodeArgs(args)
	if name == "call_mcp_tool" {
		m, ok := args.(map[string]any)
		if !ok {
			return true
		}
		name = field(m, "ToolName", "toolName", "tool_name")
		if name == "" {
			return true
		}
		if args, ok = m["Arguments"]; !ok {
			args = m["arguments"]
		}
		args = decodeArgs(args)
	}
	if !secretCheckedTool(name) {
		return false
	}
	m, ok := args.(map[string]any)
	if !ok {
		return true
	}
	if project := field(m, "project", "Project"); project != "" && !readTool(name) {
		if !filepath.IsAbs(project) {
			project = filepath.Join(cwd, project)
		}
		cwd = project
	}
	return sensitive(m, cwd, "")
}

func protectedName(p string) bool {
	p = strings.ReplaceAll(strings.ToLower(strings.TrimSpace(p)), `\`, "/")
	parts := strings.Split(p, "/")
	for _, component := range parts {
		if component == "" {
			continue
		}
		for _, pattern := range strings.Fields(".ssh .aws .gnupg .kube .env .env.*") {
			if ok, _ := path.Match(pattern, component); ok {
				return true
			}
		}
	}
	base := path.Base(strings.TrimRight(p, "/"))
	if base != "" && base != "." && base != "/" {
		for _, pattern := range strings.Fields("*.pem *.key *.p12 *.pfx *.jks .npmrc .pypirc .netrc *adc*.json *rclone.conf* *token* *.gguf *.safetensors *.pt *.bin id_rsa id_dsa id_ecdsa id_ed25519") {
			if ok, _ := path.Match(pattern, base); ok {
				return true
			}
		}
	}
	return false
}

// CheckAttachment rejects protected names and ambiguous symlink resolution.
// Only the executing reader may authorize and open a file; a hook is advisory.
func CheckAttachment(p, cwd string, requireExisting bool) error {
	denied := errors.New("sensitive or unsafe attachment blocked")
	if strings.TrimSpace(p) == "" || strings.ContainsRune(p, 0) {
		return denied
	}
	for _, part := range strings.Split(filepath.ToSlash(p), "/") {
		if part == ".." {
			return denied
		}
	}
	if protectedName(p) {
		return denied
	}
	if !filepath.IsAbs(p) {
		p = filepath.Join(cwd, p)
	}
	if protectedName(p) {
		return denied
	}
	resolved, err := filepath.EvalSymlinks(p)
	if err == nil {
		if protectedName(resolved) {
			return denied
		}
		if requireExisting {
			st, err := os.Stat(resolved)
			if err != nil || !st.Mode().IsRegular() {
				return denied
			}
		}
		return nil
	}
	if requireExisting || !os.IsNotExist(err) {
		return denied
	}
	// Resolve the deepest existing ancestor so benign system symlinks (e.g. macOS
	// /var -> /private/var or /tmp -> /private/tmp) work for missing paths while
	// dangling symlinks or symlinks targeting protected dirs are still denied.
	var tail []string
	cur := filepath.Clean(p)
	for {
		if st, e := os.Lstat(cur); e == nil {
			if st.Mode()&os.ModeSymlink != 0 {
				// Target or missing-tail component is a broken symlink -> fail closed.
				if _, se := os.Stat(cur); se != nil {
					return denied
				}
			}
			anc, ae := filepath.EvalSymlinks(cur)
			if ae != nil {
				return denied
			}
			full := anc
			for i := len(tail) - 1; i >= 0; i-- {
				full = filepath.Join(full, tail[i])
			}
			if protectedName(full) {
				return denied
			}
			return nil
		} else if !os.IsNotExist(e) {
			return denied
		}
		parent := filepath.Dir(cur)
		if parent == cur {
			break
		}
		tail = append(tail, filepath.Base(cur))
		cur = parent
	}
	return nil
}

func sensitive(v any, cwd, key string) bool {
	watchedPath := false
	switch key {
	case "path", "absolutepath", "filepath", "file_path", "filepaths", "file_paths",
		"file", "files", "outlines", "slices", "paths", "lineranges", "extra_context", "extra_attachments":
		watchedPath = true
	}
	switch v := v.(type) {
	case string:
		if !watchedPath {
			return false
		}
		items := []string{v}
		if key == "files" || key == "extra_attachments" {
			items = strings.Split(v, ",")
		}
		for _, p := range items {
			if key == "lineranges" {
				if i := strings.LastIndex(p, ":"); i >= 0 {
					p = p[:i]
				}
			}
			if strings.TrimSpace(p) != "" && CheckAttachment(p, cwd, false) != nil {
				return true
			}
		}
	case map[string]any:
		for k, item := range v {
			if sensitive(item, cwd, strings.ToLower(k)) {
				return true
			}
		}
	case []any:
		for _, item := range v {
			if sensitive(item, cwd, key) {
				return true
			}
		}
	default:
		return watchedPath && v != nil
	}
	return false
}
