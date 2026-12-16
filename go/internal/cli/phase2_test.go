package cli

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/tomato991/agy-gemini-bridge/go/internal/cdp"
	"github.com/tomato991/agy-gemini-bridge/go/internal/daemon"
)

type mockDaemon struct {
	relay func(context.Context, daemon.RelayRPCRequest) (daemon.RelayResponse, error)
}

func (m mockDaemon) Status(context.Context) (daemon.StatusResponse, error) {
	return daemon.StatusResponse{OK: true, PoolSize: 2, ActiveSlots: 1, FreeSlots: 1}, nil
}
func (m mockDaemon) Reset(context.Context) error { return nil }
func (m mockDaemon) Stop(context.Context) error  { return nil }
func (m mockDaemon) Relay(ctx context.Context, r daemon.RelayRPCRequest) (daemon.RelayResponse, error) {
	return m.relay(ctx, r)
}

func fakeDaemon(t *testing.T, mock mockDaemon) {
	t.Helper()
	prior := connectDaemon
	connectDaemon = func(path string) daemonRPC {
		if path == "" {
			t.Error("unexpected empty daemon path")
		}
		return mock
	}
	t.Cleanup(func() { connectDaemon = prior })
}

func TestDaemonCLI(t *testing.T) {
	fakeDaemon(t, mockDaemon{})
	old := startDaemon
	t.Cleanup(func() { startDaemon = old })
	startDaemon = func(_ context.Context, c daemon.Config) error {
		if c.PoolSize != 3 || c.MaxTurns != 5 || c.SocketPath != "fixture.sock" || c.CDPURL != "ws://127.0.0.1:1234" {
			t.Errorf("start config: %+v", c)
		}
		return nil
	}
	result := invoke(t, "daemon", "start", "--pool-size", "3", "--max-turns", "5", "--cdp-url", "ws://127.0.0.1:1234", "--socket", "fixture.sock", "--json")
	if !strings.Contains(result, `"ok":true`) {
		t.Fatal(result)
	}
	for _, op := range []string{"status", "reset", "stop"} {
		if s := invoke(t, "daemon", op, "--socket", "fixture.sock", "--json"); !strings.Contains(s, `"ok":true`) {
			t.Fatal(s)
		}
	}
	if s := invoke(t, "daemon", "--socket", "fixture.sock"); !strings.Contains(s, "1/2 active") {
		t.Fatal(s)
	}
	if s := invoke(t, "daemon", "reset", "--socket", "fixture.sock"); !strings.Contains(s, "OK: reset") {
		t.Fatal(s)
	}
}

func TestDaemonRunAndPreview(t *testing.T) {
	var calls int
	fakeDaemon(t, mockDaemon{relay: func(ctx context.Context, r daemon.RelayRPCRequest) (daemon.RelayResponse, error) {
		calls++
		if _, ok := ctx.Deadline(); !ok || r.Prompt != "hello" || r.ToolMode != "canvas" ||
			r.Priority != "P1" || r.Skill != "fixture" || r.TimeoutS != 23 || !r.Cache {
			t.Errorf("unexpected daemon request: %+v", r)
		}
		return daemon.RelayResponse{OK: true, Result: cdp.RelayResult{Text: "daemon result"}}, nil
	}})
	flags := []string{"run", "hello", "--daemon-socket", "fixture.sock", "--tool-mode", "canvas", "--priority", "P1", "--skill", "fixture", "--cache", "--timeout", "23"}
	if got := invoke(t, append(append([]string(nil), flags...), "--preview")...); !strings.Contains(got, `"dispatched":false`) || calls != 0 {
		t.Fatal(got, calls)
	}
	if got := invoke(t, flags...); !strings.Contains(got, "daemon result") || calls != 1 {
		t.Fatal(got, calls)
	}
}

func localFixture(t *testing.T, completions *atomic.Int32) *httptest.Server {
	t.Helper()
	s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/v1/models":
			_, _ = w.Write([]byte(`{"data":[{"id":"fixture"}]}`))
		case "/v1/chat/completions":
			completions.Add(1)
			_, _ = w.Write([]byte(`{"model":"fixture","choices":[{"message":{"content":"local result"}}]}`))
		default:
			http.NotFound(w, r)
		}
	}))
	t.Cleanup(s.Close)
	return s
}

func TestPoolsCLI(t *testing.T) {
	fakeDaemon(t, mockDaemon{})
	old := probeBrowser
	probeBrowser = func(ctx context.Context, url string) error {
		if _, ok := ctx.Deadline(); !ok || url != "ws://127.0.0.1:1234" {
			t.Errorf("browser probe: %s", url)
		}
		return nil
	}
	t.Cleanup(func() { probeBrowser = old })
	s := localFixture(t, &atomic.Int32{})
	opts := []string{"pools", "--local-url", s.URL, "--cdp-url", "ws://127.0.0.1:1234", "--socket", "fixture.sock"}
	got := invoke(t, append(append([]string(nil), opts...), "--json")...)
	var value struct{ Probes []probe }
	if err := json.Unmarshal([]byte(got), &value); err != nil || len(value.Probes) != 3 {
		t.Fatal(got, err)
	}
	for _, p := range value.Probes {
		if !p.Healthy {
			t.Fatal(got)
		}
	}
	if txt := invoke(t, opts...); !strings.Contains(txt, "warm-daemon healthy=true") {
		t.Fatal(txt)
	}
}

func TestLocalModeAndCache(t *testing.T) {
	var calls atomic.Int32
	s := localFixture(t, &calls)
	args := []string{"run", "fixture prompt", "--local-llm", "--local-url", s.URL, "--model", "fixture", "--cache"}
	for i := 0; i < 2; i++ {
		if got := invoke(t, args...); !strings.Contains(got, "local result") {
			t.Fatal(got)
		}
	}
	if calls.Load() != 1 {
		t.Fatal(calls.Load())
	}
	for _, flag := range []string{"--tool-mode", "--skill"} {
		var stderr bytes.Buffer
		if rc := run(append(append([]string(nil), args...), flag, "canvas", "--preview"), strings.NewReader(""), &bytes.Buffer{}, &stderr); rc == 0 ||
			!strings.Contains(stderr.String(), "local-llm does not support --skill or --tool-mode") {
			t.Fatal(rc, stderr.String())
		}
	}
	if calls.Load() != 1 {
		t.Fatal("guard issued a request")
	}
}

func TestUsageCLI(t *testing.T) {
	p := filepath.Join(t.TempDir(), "events.jsonl")
	now := time.Now().UTC()
	record := func(at time.Time, status string, n int64, synthetic bool) string {
		b, _ := json.Marshal(map[string]any{"ts_utc": at.Format(time.RFC3339Nano), "status": status, "web_model": "4 Neon", "channel": "warm", "fresh_input_tokens_saved_est": n, "synthetic": synthetic})
		return string(b) + "\n"
	}
	body := record(now.Add(-time.Minute), "ok", 320, false) + record(now, "failed", 40, false) +
		record(now.Add(-48*time.Hour), "ok", 999, false) + record(now, "ok", 999, true) + record(now, "start", 0, false) + "invalid\n" +
		`{"ts_utc":"` + now.Add(-30*time.Second).Format(time.RFC3339Nano) + `","status":"ok","web_model":"4 Hydrogen","channel":"ego-browser","net_tokens_saved_est":100,"offload_id":"oid-1","synthetic":false}` + "\n" +
		`{"ts_utc":"` + now.Add(-20*time.Second).Format(time.RFC3339Nano) + `","status":"ok","web_model":"4 Hydrogen","channel":"ego-browser","net_tokens_saved_est":100,"offload_id":"oid-1","synthetic":false}` + "\n"
	if err := os.WriteFile(p, []byte(body), 0600); err != nil {
		t.Fatal(err)
	}
	var r usageSummary
	got := invoke(t, "usage", "--days", "1", "--events-file", p, "--json")
	if json.Unmarshal([]byte(got), &r) != nil || r.TotalRuns != 3 || r.OKRuns != 2 || r.ErrorRuns != 1 || r.Saved != 420 ||
		r.ByChannel["warm"] != 2 || r.ByChannel["ego-browser"] != 1 || r.ByModel["4 Neon"] != 2 || r.Skipped != 2 {
		t.Fatal(got)
	}
	if text := invoke(t, "usage", "--events-file", p); !strings.Contains(text, "3 terminal runs") {
		t.Fatal(text)
	}
}

func TestAutopilotCLI(t *testing.T) {
	p := filepath.Join(t.TempDir(), "guard.json")
	if v := invoke(t, "autopilot", "status", "--config", p); !strings.Contains(v, "off") {
		t.Fatal(v)
	}
	if _, err := os.Stat(p); !errors.Is(err, os.ErrNotExist) {
		t.Fatal(err)
	}
	if err := os.WriteFile(p, []byte(`{"other":{"keep":true},"mode":"off"}`), 0600); err != nil {
		t.Fatal(err)
	}
	for i, act := range []string{"on", "hybrid", "advisory", "off"} {
		want := []string{"enforce", "hybrid", "advisory", "off"}[i]
		if got := invoke(t, "autopilot", act, "--config", p, "--json"); !strings.Contains(got, want) {
			t.Fatal(got)
		}
	}
	info, err := os.Stat(p)
	if err != nil || (runtime.GOOS != "windows" && info.Mode().Perm() != 0600) {
		t.Fatal(info, err)
	}
	b, _ := os.ReadFile(p)
	if !bytes.Contains(b, []byte(`"keep":true`)) {
		t.Fatal(string(b))
	}
	if runtime.GOOS != "windows" {
		link := p + ".link"
		if err := os.Symlink(p, link); err != nil {
			t.Fatal(err)
		}
		if _, err := guardMode(link, "hybrid"); err == nil {
			t.Fatal("symlink accepted")
		}
	}
	if err := os.WriteFile(p, []byte("bad"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := guardMode(p, "off"); err == nil {
		t.Fatal("invalid JSON overwritten")
	}
}

func TestPhase2InvalidArguments(t *testing.T) {
	for _, args := range [][]string{
		{"daemon", "bogus"}, {"daemon", "start", "--max-turns", "0"}, {"usage", "--days", "0"},
		{"pools", "--local-url", "http://192.0.2.1"}, {"autopilot", "bogus"},
		{"run", "hello", "--daemon-socket", "x", "--cdp-url", "ws://127.0.0.1:1"},
		{"run", "hello", "--priority", "invalid"}, {"run", "hello", "--local-url", "http://127.0.0.1"},
		{"run", "hello", "--local-llm", "--local-url", "http://192.0.2.1"},
	} {
		if run(args, strings.NewReader(""), &bytes.Buffer{}, &bytes.Buffer{}) == 0 {
			t.Fatal(args)
		}
	}
}
