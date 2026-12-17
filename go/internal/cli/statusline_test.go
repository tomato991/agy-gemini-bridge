package cli

import (
	"bytes"
	"encoding/json"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestStatuslineEntry(t *testing.T) {
	dir := t.TempDir()
	guard := filepath.Join(dir, "guard.json")
	cache := filepath.Join(dir, "usage.json")
	for path, data := range map[string]string{guard: `{"mode":"hybrid"}`, cache: `{"fresh_input_tokens_saved_est":1234}`} {
		if err := os.WriteFile(path, []byte(data), 0644); err != nil {
			t.Fatal(err)
		}
	}
	t.Setenv("AGY_BRIDGE_GUARD_CONFIG", guard)
	t.Setenv("AGY_BRIDGE_GUARD_MODE", "")
	t.Setenv("AGY_BRIDGE_STATUSLINE_USAGE_CACHE", cache)
	call := func(input string, args ...string) string {
		t.Helper()
		var out, stderr bytes.Buffer
		if rc := run(append([]string{"statusline"}, args...), strings.NewReader(input), &out, &stderr); rc != 0 || stderr.Len() != 0 {
			t.Fatalf("statusline rc=%d stderr=%s", rc, &stderr)
		}
		return out.String()
	}
	if got := call(`{"context_window":{"used_percentage":65}}`); !strings.Contains(got, "Bridge hybrid") || !strings.Contains(got, "[offload]") || !strings.Contains(got, "saved(est) 1234") {
		t.Fatal(got)
	}
	t.Setenv("AGY_BRIDGE_GUARD_MODE", "enforce")
	if got := call("{}"); !strings.Contains(got, "Bridge enforce") {
		t.Fatal(got)
	}
	t.Setenv("AGY_BRIDGE_GUARD_MODE", "")

	got := call(`{"context_window":{"used_percentage":40,"exceeds_200k_tokens":true},"quota":{"b":{"remaining_fraction":0.9},"a":{"remaining_fraction":0.25,"reset_in_seconds":18}},"agent_state":"working","task_count":2}`, "--json")
	var row statusView
	if err := json.Unmarshal([]byte(got), &row); err != nil || !row.Hint || row.Quota == nil || row.Quota.Reset == nil || *row.Quota.Reset != 18 || row.Large == nil || !*row.Large || row.Tasks == nil || *row.Tasks != 2 {
		t.Fatal(got)
	}
	for _, raw := range []string{`{`, `{} {}`, strings.Repeat(" ", maxStatuslineJSON+1), `{}`} {
		if got := call(raw); !strings.Contains(got, "ctx ?") || !strings.Contains(got, "quota ?") || strings.Contains(got, "[offload]") {
			t.Fatal(got)
		}
	}
}

func BenchmarkStatuslineHandler(b *testing.B) {
	for i := 0; i < b.N; i++ {
		statusline(nil, strings.NewReader(`{"context_window":{"used_percentage":65},"quota":{"a":{"remaining_fraction":0.25}}}`), io.Discard)
	}
}
