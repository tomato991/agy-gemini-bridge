//go:build !windows

package daemon

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"net"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"syscall"
	"testing"
	"time"

	"github.com/tomato991/agy-gemini-bridge/go/internal/cdp"
)

func testServer(t *testing.T, ctx context.Context, factory TabFactory) (*Server, Client, <-chan error) {
	t.Helper()
	dir, err := os.MkdirTemp("/tmp", "agy-uds-")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.RemoveAll(dir) })
	path := SafeSocketPath(dir, "test.sock")
	s := NewServer(Config{SocketPath: path, Factory: factory})
	finished := make(chan error, 1)
	ctx, cancel := context.WithCancel(ctx)
	t.Cleanup(cancel)
	go func() { finished <- s.Serve(ctx) }()
	select {
	case <-s.Ready():
	case err := <-finished:
		if errors.Is(err, syscall.EPERM) || errors.Is(err, syscall.EAFNOSUPPORT) {
			t.Skipf("AF_UNIX unavailable: %v", err)
		}
		t.Fatal(err)
	case <-ctx.Done():
		t.Fatal(ctx.Err())
	}
	return s, Client{SocketPath: path}, finished
}

func TestUnixRoundTrip(t *testing.T) {
	ctx := deadline(t)
	var closed atomic.Int32
	s, c, done := testServer(t, ctx, func(context.Context, string, string) (Tab, error) {
		return fakeTab{closed: &closed}, nil
	})
	if info, err := os.Lstat(c.SocketPath); err != nil || info.Mode()&os.ModeSocket == 0 || info.Mode().Perm() != 0o600 {
		t.Fatal(info, err)
	}
	if err := s.Serve(ctx); err == nil {
		t.Fatal("starting same server twice succeeded")
	}
	if err := NewServer(Config{SocketPath: c.SocketPath}).Serve(ctx); err == nil {
		t.Fatal("socket replaced by a second listener")
	}
	if v, err := c.Status(ctx); err != nil || !v.OK || v.FreeSlots != 2 {
		t.Fatal(v, err)
	}
	if v, err := c.Relay(ctx, RelayRPCRequest{Prompt: "round trip"}); err != nil || !v.OK || v.Result.Text != "round trip" {
		t.Fatal(v, err)
	}
	if err := c.Reset(ctx); err != nil || closed.Load() != 1 {
		t.Fatal("warm tab not closed", err, closed.Load())
	}
	if v, err := c.Status(ctx); err != nil || !v.OK || v.Slots[0].Warm || v.Slots[0].Turns != 0 {
		t.Fatal(v, err)
	}
	if err := c.control(ctx, "unknown"); err == nil || !strings.Contains(err.Error(), "INVALID_REQUEST") {
		t.Fatal(err)
	}
	if err := c.Stop(ctx); err != nil {
		t.Fatal(err)
	}
	if err := take(t, ctx, done); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Lstat(c.SocketPath); !os.IsNotExist(err) {
		t.Fatal("socket not removed", err)
	}
	if _, err := c.Status(ctx); err == nil {
		t.Fatal("status succeeded after shutdown")
	}
}

func TestUnixDeadlinesAndBadJSON(t *testing.T) {
	ctx := deadline(t)
	entered := make(chan struct{})
	ended := make(chan struct{})
	_, c, done := testServer(t, ctx, func(context.Context, string, string) (Tab, error) {
		return fakeTab{run: func(ctx context.Context, _ cdp.RelayRequest) (cdp.RelayResult, error) {
			close(entered)
			<-ctx.Done()
			close(ended)
			return cdp.RelayResult{}, ctx.Err()
		}}, nil
	})
	conn, err := net.Dial("unix", c.SocketPath)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	if _, err := conn.Write([]byte("not JSON\n")); err != nil {
		t.Fatal(err)
	}
	line, err := bufio.NewReader(conn).ReadBytes('\n')
	var v RelayResponse
	if err != nil || json.Unmarshal(line, &v) != nil || v.ErrorCode != "INVALID_REQUEST" {
		t.Fatal(string(line), err)
	}
	wait, cancel := context.WithTimeout(ctx, time.Second)
	defer cancel()
	reply := make(chan error, 1)
	go func() { _, err := c.Relay(wait, RelayRPCRequest{Prompt: "deadline"}); reply <- err }()
	take(t, ctx, entered)
	if err := take(t, ctx, reply); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatal(err)
	}
	take(t, ctx, ended)
	if err := c.Stop(ctx); err != nil {
		t.Fatal(err)
	}
	if err := take(t, ctx, done); err != nil {
		t.Fatal(err)
	}
}

func TestNoUnlinkReplacementOrLooseDirectory(t *testing.T) {
	ctx := deadline(t)
	_, c, done := testServer(t, ctx, nil)
	conn, err := net.Dial("unix", c.SocketPath)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	// A replacement path belongs to the caller, not to the bound listener.
	if err := os.Remove(c.SocketPath); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(c.SocketPath, []byte("keep"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := conn.Write([]byte("{\"action\":\"shutdown\"}\n")); err != nil {
		t.Fatal(err)
	}
	line, err := bufio.NewReader(conn).ReadBytes('\n')
	var v RelayResponse
	if err != nil || json.Unmarshal(line, &v) != nil || !v.OK {
		t.Fatal(string(line), err)
	}
	if err := take(t, ctx, done); err != nil {
		t.Fatal(err)
	}
	if text, err := os.ReadFile(c.SocketPath); err != nil || string(text) != "keep" {
		t.Fatal(string(text), err)
	}
	loose := filepath.Dir(c.SocketPath)
	if err := os.Chmod(loose, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := NewServer(Config{SocketPath: filepath.Join(loose, "new.sock")}).Serve(ctx); err == nil || !strings.Contains(err.Error(), "private") {
		t.Fatal(err)
	}
}

// The transport protocol also runs in memory when a sandbox disallows AF_UNIX.
func TestPipeProtocol(t *testing.T) {
	ctx := deadline(t)
	p := NewServer(Config{Factory: func(context.Context, string, string) (Tab, error) {
		return fakeTab{}, nil
	}})
	defer p.pool.Close()
	stop := make(chan struct{})
	for _, action := range []string{"status", "relay", "reset", "invalid", "shutdown"} {
		client, server := net.Pipe()
		done := make(chan struct{})
		go func() {
			defer close(done)
			p.serveConn(ctx, server, func() { close(stop) })
		}()
		var row struct {
			OK        bool
			PoolSize  int    `json:"pool_size"`
			ErrorCode string `json:"error_code"`
			Result    cdp.RelayResult
		}
		err := exchange(ctx, client, rpcRequest{Action: action, RelayRPCRequest: RelayRPCRequest{Prompt: "request"}}, &row)
		if err != nil || row.OK != (action != "invalid") {
			t.Fatal(action, row, err)
		}
		switch action {
		case "status":
			if row.PoolSize != 2 {
				t.Fatal(row)
			}
		case "relay":
			if row.Result.Text != "request" {
				t.Fatal(row)
			}
		case "invalid":
			if row.ErrorCode != "INVALID_REQUEST" {
				t.Fatal(row)
			}
		case "shutdown":
			take(t, ctx, stop)
		}
		take(t, ctx, done)
	}
}

func TestLoopbackServe(t *testing.T) {
	ctx := deadline(t)
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer l.Close()
	s := NewServer(Config{})
	done := make(chan error, 1)
	go func() { done <- s.serve(ctx, l) }()
	take(t, ctx, s.Ready())
	c, err := (&net.Dialer{}).DialContext(ctx, "tcp", l.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	var row RelayResponse
	if err := exchange(ctx, c, rpcRequest{Action: "shutdown"}, &row); err != nil || !row.OK {
		t.Fatal(row, err)
	}
	if err := take(t, ctx, done); err != nil {
		t.Fatal(err)
	}
}

func TestBrowserEndpointGuard(t *testing.T) {
	ctx := deadline(t)
	for _, wrong := range []string{"ws://127.0.0.1:1/devtools/page/1", "ws://invalid.example"} {
		if _, err := findBrowser(ctx, wrong); err == nil {
			t.Fatal(wrong)
		}
	}
	if addr, err := findBrowser(ctx, "ws://localhost:9222/devtools/browser/1"); err != nil || addr != "ws://127.0.0.1:9222/devtools/browser/1" {
		t.Fatal(addr, err)
	}
}

func TestUnixShortenedPath(t *testing.T) {
	ctx := deadline(t)
	dir, err := os.MkdirTemp("/tmp", "agy-short-")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.RemoveAll(dir) })
	t.Setenv("TMPDIR", dir)
	path := filepath.Join(dir, strings.Repeat("g", 120), "test.sock")
	s := NewServer(Config{SocketPath: path})
	client := Client{SocketPath: path}
	if len(s.path) > 103 || s.path == path || !strings.HasPrefix(s.path, dir) {
		t.Fatal(s.path)
	}
	done := make(chan error, 1)
	go func() { done <- s.Serve(ctx) }()
	select {
	case <-s.Ready():
	case err := <-done:
		if errors.Is(err, syscall.EPERM) || errors.Is(err, syscall.EAFNOSUPPORT) {
			t.Skipf("AF_UNIX unavailable: %v", err)
		}
		t.Fatal(err)
	case <-ctx.Done():
		t.Fatal(ctx.Err())
	}
	if r, err := client.Status(ctx); err != nil || !r.OK {
		t.Fatal(r, err)
	}
	if err := client.Stop(ctx); err != nil {
		t.Fatal(err)
	}
	if err := take(t, ctx, done); err != nil {
		t.Fatal(err)
	}
}

func TestClientRejectsLookalike(t *testing.T) {
	ctx := deadline(t)
	dir := t.TempDir()
	if err := os.Chmod(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(dir, "not.sock")
	if err := os.WriteFile(path, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	if err := checkSocket(path); err == nil {
		t.Fatal("accepted a regular file")
	}
	c := Client{SocketPath: path}
	if _, err := c.Status(ctx); err == nil {
		t.Fatal("status accepted a regular file")
	}
	if err := c.Reset(ctx); err == nil {
		t.Fatal("reset accepted a regular file")
	}
}
