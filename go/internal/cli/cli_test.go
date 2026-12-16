package cli

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func invoke(t *testing.T, args ...string) string {
	t.Helper()
	var out, errOut bytes.Buffer
	if rc := run(args, strings.NewReader(""), &out, &errOut); rc != 0 {
		t.Fatalf("status %d: %s", rc, errOut.String())
	}
	return out.String()
}

func TestVersion(t *testing.T) {
	if got := invoke(t, "version"); got != "4.0.0-alpha2 (go-phase2)\n" {
		t.Fatalf("version text: %q", got)
	}
	var row map[string]string
	if err := json.Unmarshal([]byte(invoke(t, "version", "--json")), &row); err != nil || row["version"] != version {
		t.Fatalf("version JSON: %v %v", row, err)
	}
}

func TestDoctorOffline(t *testing.T) {
	t.Setenv("AGY_BRIDGE_PYTHON_REPO", t.TempDir())
	text := invoke(t, "doctor", "--json", "--root", t.TempDir(), "--cdp-url", "https://example.invalid")
	var row map[string]any
	if err := json.Unmarshal([]byte(text), &row); err != nil || row["cdp_reachable"] != false ||
		row["python_fallback"] != false || row["human_summary"] == "" {
		t.Fatalf("doctor: %s (%v)", text, err)
	}
}

func TestSetupDryRunAndIdempotentApply(t *testing.T) {
	root := filepath.Join(t.TempDir(), "fresh")
	text := invoke(t, "setup", "--dry-run", "--root", root)
	if _, err := os.Stat(root); !os.IsNotExist(err) || !strings.Contains(text, "mcp-server") {
		t.Fatalf("dry-run touched disk: %v %s", err, text)
	}
	invoke(t, "setup", "--apply", "--root", root)
	invoke(t, "setup", "--apply", "--root", root)
	p := filepath.Join(root, "go-phase1.json")
	if err := os.WriteFile(p, []byte("operator config"), 0600); err != nil {
		t.Fatal(err)
	}
	if got := run([]string{"setup", "--apply", "--root", root}, strings.NewReader(""), &bytes.Buffer{}, &bytes.Buffer{}); got == 0 {
		t.Fatal("overwrote operator config")
	}
}

func TestPreviewRedactionAndDigest(t *testing.T) {
	text := invoke(t, "run", "diagnose sk-test123 Bearer abc.def", "--tool-mode", "deep_research", "--preview",
		"--skill", "agy-bridge-auditor", "--cdp-url", "ws://127.0.0.1:1/page?token=private")
	var row map[string]any
	if err := json.Unmarshal([]byte(text), &row); err != nil {
		t.Fatal(err)
	}
	if strings.Contains(text, "sk-test123") || strings.Contains(text, "abc.def") || strings.Contains(text, "private") ||
		row["dispatched"] != false || row["timeout"] != float64(600) || row["tool_mode"] != "deep_research" {
		t.Fatalf("bad preview: %s", text)
	}
	digest := row["preview_sha256"]
	for _, k := range []string{"preview_sha256", "dispatched", "status"} {
		delete(row, k)
	}
	b, _ := json.Marshal(row)
	want := sha256.Sum256(b)
	if digest != hex.EncodeToString(want[:]) {
		t.Fatalf("digest mismatch: %v", digest)
	}
	text = invoke(t, "ask", "--preview", "--timeout", "120", "hello")
	if !strings.Contains(text, `"timeout":120`) {
		t.Fatal(text)
	}
}

func TestPreviewRejectsTraversalAndUnknownOptions(t *testing.T) {
	for _, args := range [][]string{
		{"run", "fixture", "--preview", "--skill", "../bad"},
		{"run", "fixture", "--preview", "--diff"},
	} {
		if rc := run(args, strings.NewReader(""), &bytes.Buffer{}, &bytes.Buffer{}); rc == 0 {
			t.Fatalf("unexpected success: %v", args)
		}
	}
}

func TestSkillPrefixNormalizationAndStandaloneFallback(t *testing.T) {
	text := invoke(t, "run", "--preview", "--skill", "@agy-bridge-auditor", "hello")
	var row map[string]any
	if err := json.Unmarshal([]byte(text), &row); err != nil || row["skill"] != "agy-bridge-auditor" {
		t.Fatalf("expected stripped @ skill, got %s (%v)", text, err)
	}
	t.Setenv("AGY_BRIDGE_PYTHON_REPO", t.TempDir())
	var out, errOut bytes.Buffer
	if rc := run([]string{"analytics"}, strings.NewReader(""), &out, &errOut); rc != 2 {
		t.Fatalf("expected exit 2 without python fallback, got rc=%d err=%s", rc, errOut.String())
	}
	if !strings.Contains(errOut.String(), "AGY_BRIDGE_PYTHON_REPO") {
		t.Fatalf("expected actionable fallback error, got %q", errOut.String())
	}
}

func TestStandaloneMCPServerBridgeRunPreview(t *testing.T) {
	t.Setenv("AGY_MCP_ACTIVE_EPOCH_FILE", filepath.Join(t.TempDir(), "missing_epoch.json"))
	in := strings.Join([]string{
		`{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25"}}`,
		`{"jsonrpc":"2.0","id":2,"method":"tools/list"}`,
		`{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"bridge_run","arguments":{"instructions":"audit sk-secret999","preview":true,"skill":"@agy-bridge-auditor","tool_mode":"deep_research"}}}`,
		`{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"run","arguments":{"prompt":"audit sk-secret888","preview":true,"skill":"@agy-bridge-auditor","tool_mode":"canvas","model":"4 Hydrogen","timeout":120,"priority":"P0","cache":true}}}`,
	}, "\n") + "\n"
	var out, errOut bytes.Buffer
	if rc := run([]string{"mcp-server"}, strings.NewReader(in), &out, &errOut); rc != 0 {
		t.Fatalf("mcp-server failed rc=%d err=%s", rc, errOut.String())
	}
	s := out.String()
	if strings.Contains(s, "sk-secret999") || strings.Contains(s, "sk-secret888") || !strings.Contains(s, `"name":"run"`) || !strings.Contains(s, `PREVIEW`) {
		t.Fatalf("unexpected mcp-server output: %s", s)
	}
	for _, prop := range []string{`"instructions"`, `"skill"`, `"tool_mode"`, `"model"`, `"timeout"`, `"priority"`, `"cache"`} {
		if !strings.Contains(s, prop) {
			t.Fatalf("tools/list schema missing %s: %s", prop, s)
		}
	}
	if !strings.Contains(s, `"id":4`) || !strings.Contains(s, `\"tool_mode\":\"canvas\"`) {
		t.Fatalf("canonical run call did not succeed: %s", s)
	}
}
