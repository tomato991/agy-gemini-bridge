// Package cli is the stdlib entry point and Python compatibility router.
package cli

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"time"

	"github.com/tomato991/agy-gemini-bridge/go/internal/cdp"
	"github.com/tomato991/agy-gemini-bridge/go/internal/dom"
	"github.com/tomato991/agy-gemini-bridge/go/internal/guard"
	"github.com/tomato991/agy-gemini-bridge/go/internal/mcp"
	"github.com/tomato991/agy-gemini-bridge/go/internal/pool"
)

const version = "4.0.0-alpha2"

var secret = regexp.MustCompile(`(?i)\bbearer[ \t]+[a-z0-9._~+/=-]+|\b(?:sk-|gh[opusr]_|glpat-|AIza)[a-z0-9._-]+`)
var slug = regexp.MustCompile(`^[a-z0-9]+(?:-[a-z0-9]+)*$`)

type runOptions struct {
	Prompt       string `json:"prompt"`
	ToolMode     string `json:"tool_mode,omitempty"`
	Skill        string `json:"skill,omitempty"`
	Model        string `json:"model,omitempty"`
	Thinking     string `json:"thinking,omitempty"`
	Endpoint     string `json:"cdp_url,omitempty"`
	Timeout      int    `json:"timeout,omitempty"`
	Preview      bool   `json:"preview,omitempty"`
	Native       bool   `json:"native_cdp,omitempty"`
	LocalLLM     bool   `json:"local_llm,omitempty"`
	LocalURL     string `json:"local_url,omitempty"`
	DaemonSocket string `json:"daemon_socket,omitempty"`
	Priority     string `json:"priority,omitempty"`
	Cache        bool   `json:"cache,omitempty"`
}

func Main(args []string) int { return run(args, os.Stdin, os.Stdout, os.Stderr) }

func output(w io.Writer, v any) error { return json.NewEncoder(w).Encode(v) }

func rootPath() string {
	if value := envFirst("AGY_GEMINI_BRIDGE_ROOT", "AGY_BRIDGE_ROOT"); value != "" {
		return value
	}
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".local", "share", "agy-gemini-bridge")
}

func envFirst(keys ...string) string {
	for _, k := range keys {
		if value := os.Getenv(k); value != "" {
			return value
		}
	}
	return ""
}

func regular(path string) bool {
	st, err := os.Stat(path)
	return err == nil && st.Mode().IsRegular()
}

func pythonScript(name string) string {
	if _, err := exec.LookPath("python3"); err != nil {
		return ""
	}
	var paths []string
	if repo := envFirst("AGY_BRIDGE_PYTHON_REPO", "AGY_BRIDGE_REPO_ROOT"); repo != "" {
		paths = []string{repo}
	} else {
		paths = []string{rootPath()}
		cwd, _ := os.Getwd()
		exe, _ := os.Executable()
		for _, dir := range []string{cwd, filepath.Dir(exe)} {
			for i := 0; dir != "." && i < 3; i++ {
				paths = append(paths, dir)
				dir = filepath.Dir(dir)
			}
		}
	}
	for _, base := range paths {
		for _, dir := range []string{base, filepath.Join(base, "plugins", "agy-gemini-bridge", "scripts")} {
			if path := filepath.Join(dir, name); regular(path) {
				return path
			}
		}
	}
	return ""
}

func epochPath() string {
	if path := envFirst("AGY_MCP_ACTIVE_EPOCH_FILE"); path != "" {
		return path
	}
	if path := envFirst("AGY_BRIDGE_RUNTIME_DIR"); path != "" {
		return filepath.Join(path, "active_epoch.json")
	}
	base := envFirst("XDG_RUNTIME_DIR")
	if base == "" {
		base = "/tmp"
	}
	return filepath.Join(base, fmt.Sprintf("agy-bridge-%d", os.Getuid()), "active_epoch.json")
}

func forward(script string, args []string, in io.Reader, out, errOut io.Writer) int {
	if script == "" {
		fmt.Fprintln(errOut, "This command requires the Python bridge. Set AGY_BRIDGE_PYTHON_REPO to the checkout.")
		return 2
	}
	cmd := exec.Command("python3", append([]string{script}, args...)...)
	cmd.Stdin, cmd.Stdout, cmd.Stderr = in, out, errOut
	if err := cmd.Run(); err != nil {
		var exit *exec.ExitError
		if errors.As(err, &exit) && exit.ExitCode() >= 0 {
			return exit.ExitCode()
		}
		fmt.Fprintln(errOut, "Python fallback failed:", err)
		return 1
	}
	return 0
}

func safeEndpoint(addr string) string {
	if addr == "" {
		return ""
	}
	u, err := url.Parse(addr)
	if err != nil || u.Hostname() == "" {
		return "[REDACTED]"
	}
	return u.Scheme + "://" + u.Host
}

func relay(ctx context.Context, o runOptions) (any, error) {
	if err := checkOptions(&o); err != nil {
		return nil, err
	}
	if o.Preview {
		payload := secret.ReplaceAllString(o.Prompt, "[REDACTED]")
		row := map[string]any{"prompt": payload, "tool_mode": o.ToolMode,
			"skill": o.Skill, "model": secret.ReplaceAllString(o.Model, "[REDACTED]"),
			"thinking": secret.ReplaceAllString(o.Thinking, "[REDACTED]"),
			"cdp_url":  safeEndpoint(o.Endpoint), "timeout": o.Timeout}
		if o.LocalLLM || o.DaemonSocket != "" || o.Priority != "" || o.Cache {
			row["local_llm"], row["local_url"] = o.LocalLLM, safeEndpoint(o.LocalURL)
			row["daemon_socket"], row["priority"], row["cache"] = secret.ReplaceAllString(o.DaemonSocket, "[REDACTED]"), o.Priority, o.Cache
		}
		b, _ := json.Marshal(row)
		sum := sha256.Sum256(b)
		row["preview_sha256"], row["status"], row["dispatched"] = hex.EncodeToString(sum[:]), "PREVIEW", false
		return row, nil
	}
	ctx, cancel := context.WithTimeout(ctx, time.Duration(o.Timeout)*time.Second)
	defer cancel()
	if o.LocalLLM || o.DaemonSocket != "" {
		return relayPhase2(ctx, o)
	}
	if o.Model != "" || o.Thinking != "" {
		return nil, errors.New("native CDP uses the current browser model; model/thinking selection requires Python")
	}
	var key string
	if o.Cache && o.Endpoint != "" && !pool.Bypass(o.ToolMode, o.Skill) {
		key = pool.CacheKey(o.Prompt, "current-browser-model", "cdp", o.Endpoint)
		if text, ok := responseCache.Get(key, "", ""); ok {
			return map[string]any{"text": text, "cached": true}, nil
		}
	}
	client, err := cdp.Dial(ctx, o.Endpoint)
	if err != nil {
		return nil, err
	}
	defer client.Close()
	result, err := client.RelayGemini(ctx, cdp.RelayRequest{
		Prompt: o.Prompt, ToolMode: o.ToolMode, Skill: o.Skill, DomJS: dom.GetDomJS(""),
	})
	if err == nil && key != "" && result.Text != "" && len(result.CitedSources) == 0 && len(result.CanvasArtifact) == 0 {
		responseCache.Put(key, result.Text, "", "")
	}
	return result, err
}

func run(args []string, in io.Reader, out, errOut io.Writer) int {
	fail := func(err error) int {
		fmt.Fprintln(errOut, secret.ReplaceAllString(err.Error(), "[REDACTED]"))
		return 1
	}
	if len(args) == 0 {
		fmt.Fprintln(out, "agy-bridge: version, guard, mcp-server, doctor, setup, run, daemon, pools, usage, autopilot")
		return 0
	}
	command, rest := args[0], args[1:]
	switch command {
	case "version", "--version":
		if len(rest) == 1 && rest[0] == "--json" {
			_ = output(out, map[string]string{"version": version, "implementation": "go-phase2"})
		} else {
			fmt.Fprintln(out, version+" (go-phase2)")
		}
	case "statusline":
		return statusline(rest, in, out)
	case "guard":
		f := flag.NewFlagSet(command, flag.ContinueOnError)
		f.SetOutput(errOut)
		platform := f.String("platform", "agy", "")
		event := f.String("event", "PreToolUse", "")
		if f.Parse(rest) != nil || f.NArg() != 0 {
			return 2
		}
		return guard.Run(*platform, *event, pythonScript("agy_guard.py"), in, out, errOut)
	case "mcp-server", "mcp-shim":
		if len(rest) != 0 {
			return forward(pythonScript("bridge.py"), args, in, out, errOut)
		}
		err := mcp.Run(in, out, epochPath(), func(ctx context.Context, raw json.RawMessage) (any, error) {
			var o struct {
				runOptions
				Instructions string `json:"instructions"`
			}
			decoder := json.NewDecoder(strings.NewReader(string(raw)))
			decoder.DisallowUnknownFields()
			if err := decoder.Decode(&o); err != nil {
				return nil, errors.New("invalid or unsupported native bridge_run arguments")
			}
			if o.Instructions != "" {
				o.Prompt = o.Instructions
			}
			return relay(ctx, o.runOptions)
		})
		if err != nil {
			return fail(err)
		}
	case "daemon", "pools", "usage", "autopilot":
		if err := phase2(command, rest, out); err != nil {
			return fail(err)
		}
	case "doctor", "setup":
		if err := maintenance(command, rest, out); err != nil {
			return fail(err)
		}
	case "run", "ask":
		o, heavy, err := parseRun(rest)
		if err != nil {
			return fail(err)
		}
		py := pythonScript("bridge.py")
		native := o.Native || o.LocalLLM || o.DaemonSocket != "" || o.Priority != "" || o.Cache
		if heavy && (native || o.Preview) {
			return fail(errors.New("unsupported native/preview option; no request dispatched"))
		}
		if heavy || (!native && !o.Preview && py != "") {
			if err := checkForwardAttachments(rest); err != nil {
				return fail(err)
			}
			return forward(py, args, in, out, errOut)
		}
		value, err := relay(context.Background(), o)
		if err != nil {
			return fail(err)
		}
		if err := output(out, value); err != nil {
			return fail(err)
		}
	default:
		return forward(pythonScript("bridge.py"), args, in, out, errOut)
	}
	return 0
}
