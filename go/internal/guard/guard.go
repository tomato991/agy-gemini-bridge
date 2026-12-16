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
	if valid && effective == "PreToolUse" && !watched(name) {
		return reply(out, platform, effective, false)
	}
	if pyFallback != "" {
		argv := []string{pyFallback, "--platform", platform}
		if event != "" {
			argv = append(argv, "--event", event)
		}
		cmd := exec.Command("python3", argv...)
		cmd.Stdin, cmd.Stdout, cmd.Stderr = bytes.NewReader(raw), out, errOut
		err = cmd.Run()
		if err == nil {
			return 0
		}
		var exit *exec.ExitError
		if errors.As(err, &exit) {
			return exit.ExitCode()
		}
		// A missing interpreter is standalone mode. Never mask a broken
		// deployment or a Python policy failure with an allow response.
		if !errors.Is(err, exec.ErrNotFound) && !errors.Is(err, os.ErrNotExist) {
			fmt.Fprintln(errOut, "guard: cannot start Python policy:", err)
			return 1
		}
	}
	if platform == "claude" && !valid && !empty {
		return reply(out, platform, "", false)
	}
	deny := effective == "PreToolUse" && secretRead(name, args)
	return reply(out, platform, effective, deny)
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

func secretRead(name string, args any) bool {
	args = decodeArgs(args)
	if name == "call_mcp_tool" {
		m, _ := args.(map[string]any)
		name = field(m, "ToolName", "toolName", "tool_name")
		var ok bool
		if args, ok = m["Arguments"]; !ok {
			args = m["arguments"]
		}
		args = decodeArgs(args)
	}
	return secretCheckedTool(name) && sensitive(args)
}

// Inspect nested path arrays and slice descriptors; never open a requested
// file or echo its name. This is a filename guard, not a filesystem sandbox.
func sensitive(v any) bool {
	switch v := v.(type) {
	case string:
		file := path.Base(strings.ReplaceAll(strings.ToLower(strings.TrimSpace(v)), `\`, "/"))
		return file == ".env" || strings.HasPrefix(file, ".env.") ||
			strings.HasSuffix(file, ".pem") || strings.HasSuffix(file, ".key")
	case map[string]any:
		for _, item := range v {
			if sensitive(item) {
				return true
			}
		}
	case []any:
		for _, item := range v {
			if sensitive(item) {
				return true
			}
		}
	}
	return false
}
