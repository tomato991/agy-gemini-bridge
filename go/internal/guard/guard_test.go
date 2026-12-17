package guard

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

// A copy of this test binary stands in for python3. It echoes its arguments
// and the exact bytes it received, then exits with a sentinel policy status.
func TestMain(m *testing.M) {
	if os.Getenv("AGY_TEST_PYTHON_ECHO") == "1" {
		fmt.Fprintln(os.Stderr, strings.Join(os.Args[1:], "|"))
		if _, err := io.Copy(os.Stdout, os.Stdin); err != nil {
			os.Exit(1)
		}
		os.Exit(27)
	}
	os.Exit(m.Run())
}

func fakePython(t *testing.T) {
	t.Helper()
	dir := t.TempDir()
	name := "python3"
	if runtime.GOOS == "windows" {
		name += ".exe"
	}
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(exe)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, name), data, 0700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", dir)
	t.Setenv("AGY_TEST_PYTHON_ECHO", "1")
}

var exemptions = []string{"AGY_DISABLE_BRIDGE_GUARD_HOOK", "AGY_BRIDGE_INTERNAL_CALL", "AGY_CICD_WATCHDOG_ACTIVE"}

func resetEnv(t *testing.T) {
	t.Helper()
	for _, name := range exemptions {
		t.Setenv(name, "0")
	}
}

func invoke(platform, event, script, input string) (int, string, string) {
	var out, stderr bytes.Buffer
	rc := Run(platform, event, script, strings.NewReader(input), &out, &stderr)
	return rc, out.String(), stderr.String()
}

const agyAllow = "{\"decision\":\"allow\"}\n"
const claudeAllow = `{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"allow"}}` + "\n"

func TestFastAllow(t *testing.T) {
	resetEnv(t)
	fakePython(t)
	for _, c := range []struct{ platform, event, body, want string }{
		{"agy", "PreToolUse", "", agyAllow},
		{"claude", "PreToolUse", "  {}\n", claudeAllow},
		{"agy", "PreInvocation", "{}", "{}\n"},
		{"claude", "PostToolUse", "", "{}\n"},
		{"agy", "UserPromptSubmit", "", "{}\n"},
		{"agy", "PreToolUse", `{"toolCall":{"name":"list_dir"}}`, agyAllow},
		{"claude", "", `{"hook_event_name":"PreToolUse","tool_name":"Edit"}`, claudeAllow},
		{"agy", "", `{"hookEventName":"PreToolUse","toolCall":{"name":"custom"}}`, agyAllow},
	} {
		rc, out, stderr := invoke(c.platform, c.event, "guard.py", c.body)
		if rc != 0 || out != c.want || stderr != "" {
			t.Errorf("%+v: rc=%d out=%q stderr=%q", c, rc, out, stderr)
		}
	}
}

func TestExemptionsSkipFallback(t *testing.T) {
	resetEnv(t)
	fakePython(t)
	for _, name := range exemptions {
		t.Run(name, func(t *testing.T) {
			t.Setenv(name, "1")
			rc, out, stderr := invoke("agy", "PreToolUse", "guard.py", `{"toolCall":{"name":"read_file"}}`)
			if rc != 0 || out != agyAllow || stderr != "" {
				t.Errorf("rc=%d out=%q stderr=%q", rc, out, stderr)
			}
		})
	}
}

func TestWatchedSet(t *testing.T) {
	names := strings.Fields(`read_file Read view_file mcp_agy-fast_fast_read_slices fast_read_slices
        swarm invoke_subagent run_workflow search_web WebSearch Grep grep_search
        mcp_agy-fast_fast_batch_search fast_batch_search mcp_agy-gemini-bridge_bridge_run
        mcp_agy-gemini-bridge_bridge_jobs mcp_agy-gemini-bridge_run mcp_agy-gemini-bridge_jobs
        bridge_run bridge_jobs run jobs run_command call_mcp_tool`)
	for _, name := range names {
		if !watched(name) {
			t.Errorf("missing %s", name)
		}
	}
	if watched("unrelated") {
		t.Error("unwatched tool must not invoke the policy")
	}
}

func TestPythonFallback(t *testing.T) {
	resetEnv(t)
	fakePython(t)
	for _, c := range []struct{ event, body string }{
		{"PreToolUse", "  {\"toolCall\": {\"name\":\"run_workflow\"}}\n\n"},
		{"", `{"hook_event_name":"PreToolUse","tool_name":"run_workflow"}`},
		{"PostToolUse", `{"tool_name":"Edit"}`},
		{"SessionStart", "{}"},
		{"Stop", ""},
		{"PreInvocation", "not JSON"},
	} {
		rc, out, stderr := invoke("agy", c.event, "path with spaces/guard.py", c.body)
		want := "path with spaces/guard.py|--platform|agy"
		if c.event != "" {
			want += "|--event|" + c.event
		}
		if rc != 27 || out != c.body || stderr != want+"\n" {
			t.Errorf("%+v: rc=%d out=%q stderr=%q", c, rc, out, stderr)
		}
	}
}

func TestStandalone(t *testing.T) {
	resetEnv(t)
	t.Setenv("PATH", t.TempDir()) // No interpreter, even if the policy is configured.
	for _, c := range []struct{ platform, body, want string }{
		{"agy", `{"toolCall":{"name":"read_file","args":{"Path":"cfg/.env"}}}`, "deny"},
		{"agy", `{"toolCall":{"name":"view_file","args":{"AbsolutePath":"cfg/.env.prod"}}}`, "deny"},
		{"agy", `{"toolCall":{"name":"fast_read_slices","args":{"slices":[{"path":"x.PEM"}]}}}`, "deny"},
		{"agy", `{"toolCall":{"name":"call_mcp_tool","args":{"ToolName":"read_file","Arguments":"{\"Path\":\"secret.key\"}"}}}`, "deny"},
		{"agy", `{"toolCall":{"name":"run","args":{"files":[".env"]}}}`, "deny"},
		{"agy", `{"toolCall":{"name":"mcp_agy-gemini-bridge_run","args":{"files":["cfg/.env.prod"]}}}`, "deny"},
		{"agy", `{"toolCall":{"name":"call_mcp_tool","args":{"ToolName":"run","Arguments":"{\"files\":[\"cert.pem\"]}"}}}`, "deny"},
		{"claude", `{"tool_name":"run","tool_input":{"files":["secret.key"]}}`, "deny"},
		{"claude", `{"tool_name":"mcp_agy-gemini-bridge_run","tool_input":{"files":[".env"]}}`, "deny"},
		{"claude", `{"tool_name":"Read","tool_input":{"file_path":"C:\\config\\login.KEY"}}`, "deny"},
		{"claude", `{"tool_name":"Read","tool_input":{"file_path":"ordinary.md"}}`, "allow"},
		{"agy", `{"toolCall":{"name":"read_file","args":{"Path":"cfg/.environment"}}}`, "allow"},
		{"agy", `{"toolCall":{"name":"run_command","args":{"CommandLine":"echo hello"}}}`, "allow"},
	} {
		for _, script := range []string{"", "guard.py"} {
			rc, out, stderr := invoke(c.platform, "PreToolUse", script, c.body)
			var reply struct {
				Decision           string
				HookSpecificOutput struct{ PermissionDecision string }
			}
			if rc != 0 || stderr != "" || json.Unmarshal([]byte(out), &reply) != nil {
				t.Fatalf("%+v: rc=%d out=%q stderr=%q", c, rc, out, stderr)
			}
			decision := reply.Decision
			if c.platform == "claude" {
				decision = reply.HookSpecificOutput.PermissionDecision
			}
			if c.want != decision || strings.Contains(out, "secret.key") {
				t.Errorf("%+v: got %s", c, out)
			}
		}
	}
}

func TestInvalidFlags(t *testing.T) {
	for _, args := range [][2]string{{"bad", "PreToolUse"}, {"agy", "Other"}} {
		rc, out, stderr := invoke(args[0], args[1], "", "{}")
		if rc != 2 || out != "" || stderr == "" {
			t.Errorf("%v: rc=%d out=%q stderr=%q", args, rc, out, stderr)
		}
	}
}

func BenchmarkFastAllow(b *testing.B) {
	const body = `{"toolCall":{"name":"list_dir","args":{"Path":"."}}}`
	for i := 0; i < b.N; i++ {
		if Run("agy", "PreToolUse", "", strings.NewReader(body), io.Discard, io.Discard) != 0 {
			b.Fatal("hook failed")
		}
	}
}

func TestUnsafeAttachment(t *testing.T) {
	resetEnv(t)
	root := t.TempDir()
	folder := filepath.Join(root, "real")
	if err := os.Mkdir(folder, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(folder, ".env"), nil, 0600); err != nil {
		t.Fatal(err)
	}
	for name, target := range map[string]string{"ancestor": folder, "alias": "real/.env", "dangling": "missing", "loop": "loop"} {
		if err := os.Symlink(target, filepath.Join(root, name)); err != nil {
			t.Skip(err)
		}
	}
	for _, file := range []string{"alias", "ancestor/.env", "dangling", "loop"} {
		body, _ := json.Marshal(map[string]any{"cwd": root, "toolCall": map[string]any{"name": "read_file", "args": map[string]any{"Path": file}}})
		rc, out, _ := invoke("agy", "PreToolUse", "", string(body))
		if rc != 0 || !strings.Contains(out, `"decision":"deny"`) || CheckAttachment(file, root, true) == nil {
			t.Fatalf("not blocked: %q %d %s", file, rc, out)
		}
	}
	for _, body := range []string{`{"toolCall":{"name":"read_file","args":"not JSON"}}`, `{"toolCall":{"name":"call_mcp_tool","args":{"ToolName":"run","Arguments":[]}}}`} {
		rc, out, _ := invoke("agy", "PreToolUse", "", body)
		if rc != 0 || !strings.Contains(out, `"decision":"deny"`) {
			t.Fatalf("invalid args allowed: %d %s", rc, out)
		}
	}
	fakePython(t)
	rc, out, _ := invoke("agy", "PreToolUse", "guard.py", `{"toolCall":{"name":"read_file","args":{"Path":"ordinary.md"}}}`)
	if rc != 0 || !strings.Contains(out, `"decision":"deny"`) {
		t.Fatalf("policy failure allowed: %d %s", rc, out)
	}
}

func TestSafeAttachment(t *testing.T) {
	root := t.TempDir()
	if err := os.WriteFile(filepath.Join(root, "plain.md"), nil, 0600); err != nil {
		t.Fatal(err)
	}
	if err := CheckAttachment("plain.md", root, true); err != nil {
		t.Fatal(err)
	}
	// Benign ancestor directory names (e.g. token-service) must NOT false-deny.
	tokDir := filepath.Join(root, "token-service")
	if err := os.Mkdir(tokDir, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(tokDir, "main.py"), nil, 0600); err != nil {
		t.Fatal(err)
	}
	if err := CheckAttachment("token-service/main.py", root, true); err != nil {
		t.Fatalf("benign token-service dir denied: %v", err)
	}
	// Nonexistent path under a benign symlinked ancestor (like macOS /var -> /private/var) is allowed when !requireExisting.
	realSub := filepath.Join(root, "real_sub")
	if err := os.Mkdir(realSub, 0700); err != nil {
		t.Fatal(err)
	}
	symSub := filepath.Join(root, "sym_sub")
	if err := os.Symlink(realSub, symSub); err == nil {
		if err := CheckAttachment("sym_sub/future.py", root, false); err != nil {
			t.Fatalf("missing file under benign symlinked parent denied: %v", err)
		}
	}
}
