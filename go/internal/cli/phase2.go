package cli

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"os/signal"
	"path/filepath"
	"strings"
	"syscall"
	"time"

	"github.com/tomato991/agy-gemini-bridge/go/internal/cdp"
	"github.com/tomato991/agy-gemini-bridge/go/internal/daemon"
	"github.com/tomato991/agy-gemini-bridge/go/internal/pool"
)

type daemonRPC interface {
	Status(context.Context) (daemon.StatusResponse, error)
	Relay(context.Context, daemon.RelayRPCRequest) (daemon.RelayResponse, error)
	Reset(context.Context) error
	Stop(context.Context) error
}

// The constructor seam keeps CLI tests offline even where AF_UNIX is forbidden.
var connectDaemon = func(path string) daemonRPC { return daemon.Client{SocketPath: path} }
var probeBrowser = cdp.ProbeEndpoint
var startDaemon = func(ctx context.Context, c daemon.Config) error { return daemon.NewServer(c).Serve(ctx) }
var responseCache = pool.NewCache(0, 0)

func defaultSocket() string {
	return daemon.SafeSocketPath(filepath.Dir(epochPath()), "agy-go.sock")
}

func actionArgs(args []string, fallback string) (string, []string) {
	if len(args) > 0 && !strings.HasPrefix(args[0], "-") {
		return args[0], args[1:]
	}
	return fallback, args
}

func daemonCommand(args []string, out io.Writer) error {
	action, rest := actionArgs(args, "status")
	f := flag.NewFlagSet("daemon", flag.ContinueOnError)
	f.SetOutput(io.Discard)
	socket := f.String("socket", defaultSocket(), "")
	endpoint := f.String("cdp-url", "", "")
	size := f.Int("pool-size", 2, "")
	turns := f.Int("max-turns", 25, "")
	jsonMode := f.Bool("json", false, "")
	if err := f.Parse(rest); err != nil || f.NArg() != 0 || *socket == "" || *turns < 1 {
		return errors.New("invalid daemon flags")
	}
	if action == "start" {
		ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
		defer cancel()
		err := startDaemon(ctx, daemon.Config{SocketPath: *socket, CDPURL: *endpoint, PoolSize: *size, MaxTurns: *turns})
		if err == nil && *jsonMode {
			return output(out, map[string]any{"ok": true, "action": "stopped"})
		}
		return err
	}
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	client := connectDaemon(*socket)
	if action == "status" {
		status, err := client.Status(ctx)
		if err != nil {
			return err
		}
		if *jsonMode {
			return output(out, status)
		}
		_, err = fmt.Fprintf(out, "Warm pool: %d/%d active; %d free; %d foreground waiters\n",
			status.ActiveSlots, status.PoolSize, status.FreeSlots, status.FGWaiters)
		return err
	}
	var err error
	switch action {
	case "stop":
		err = client.Stop(ctx)
	case "reset":
		err = client.Reset(ctx)
	default:
		return errors.New("expected daemon start, status, stop, or reset")
	}
	if err != nil {
		return err
	}
	if *jsonMode {
		return output(out, map[string]any{"ok": true, "action": action})
	}
	_, err = fmt.Fprintln(out, "OK:", action)
	return err
}

type probe struct {
	Name      string   `json:"name"`
	Healthy   bool     `json:"healthy"`
	Models    []string `json:"models,omitempty"`
	LatencyMS float64  `json:"latency_ms,omitempty"`
}

func probeLocal(ctx context.Context, addr string) probe {
	r := probe{Name: "local " + safeEndpoint(addr)}
	c, err := pool.NewLocalClient(addr, envFirst("AGY_BRIDGE_LOCAL_LLM_API_KEY"))
	if err != nil {
		return r
	}
	defer c.CloseIdleConnections()
	h, err := c.Health(ctx)
	r.Healthy, r.Models, r.LatencyMS = err == nil && h.Healthy, h.Models, h.LatencyMS
	return r
}

func poolsCommand(args []string, out io.Writer) error {
	f := flag.NewFlagSet("pools", flag.ContinueOnError)
	f.SetOutput(io.Discard)
	jsonMode := f.Bool("json", false, "")
	local := f.String("local-url", "", "")
	browser := f.String("cdp-url", "", "")
	socket := f.String("socket", defaultSocket(), "")
	if err := f.Parse(args); err != nil || f.NArg() != 0 {
		return errors.New("invalid pools flags")
	}
	locals := []string{"http://127.0.0.1:9999", "http://127.0.0.1:11435"}
	if *local != "" {
		if _, err := pool.ValidateLoopbackURL(*local); err != nil {
			return err
		}
		locals = []string{*local}
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	checks := []func() probe{
		func() probe { return probe{Name: "chrome-cdp", Healthy: probeBrowser(ctx, *browser) == nil} },
		func() probe {
			s, e := connectDaemon(*socket).Status(ctx)
			return probe{Name: "warm-daemon", Healthy: e == nil && s.OK}
		},
	}
	for _, addr := range locals {
		checks = append(checks, func() probe { return probeLocal(ctx, addr) })
	}
	type answer struct {
		i int
		p probe
	}
	ch := make(chan answer, len(checks))
	rows := make([]probe, len(checks))
	for i, check := range checks {
		rows[i] = probe{Name: "timeout"}
		go func() { ch <- answer{i, check()} }()
	}
	for range checks {
		select {
		case a := <-ch:
			rows[a.i] = a.p
		case <-ctx.Done():
			// Buffered results prevent goroutine leaks even if cancellation races completion.
			cancel()
		}
	}
	if *jsonMode {
		return output(out, map[string]any{"probes": rows})
	}
	for _, p := range rows {
		if _, err := fmt.Fprintf(out, "%s healthy=%t\n", p.Name, p.Healthy); err != nil {
			return err
		}
	}
	return nil
}

func relayPhase2(ctx context.Context, o runOptions) (any, error) {
	if o.DaemonSocket != "" {
		r, err := connectDaemon(o.DaemonSocket).Relay(ctx, daemon.RelayRPCRequest{
			Prompt: o.Prompt, ToolMode: o.ToolMode, Skill: o.Skill, Priority: o.Priority,
			TimeoutS: o.Timeout, Cache: o.Cache,
		})
		if err != nil {
			return nil, err
		}
		if !r.OK {
			return nil, fmt.Errorf("%s: %s", r.ErrorCode, r.Error)
		}
		return r, nil
	}
	token := envFirst("AGY_BRIDGE_LOCAL_LLM_API_KEY")
	c, err := pool.NewLocalClient(o.LocalURL, token)
	if err != nil {
		return nil, err
	}
	defer c.CloseIdleConnections()
	key := pool.CacheKey(o.Prompt, o.Model, "local:"+o.LocalURL, token)
	if o.Cache {
		if cached, ok := responseCache.Get(key, "", ""); ok {
			return map[string]any{"text": cached, "cached": true}, nil
		}
	}
	r, err := c.Complete(ctx, o.Model, o.Prompt, 0)
	if err == nil && o.Cache {
		responseCache.Put(key, r.Text, "", "")
	}
	return r, err
}

func phase2(command string, args []string, out io.Writer) error {
	switch command {
	case "daemon":
		return daemonCommand(args, out)
	case "pools":
		return poolsCommand(args, out)
	case "usage":
		return usageCommand(args, out)
	case "autopilot":
		return autopilotCommand(args, out)
	}
	return errors.New("unknown phase 2 command")
}
