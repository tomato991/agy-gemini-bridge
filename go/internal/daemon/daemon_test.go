package daemon

import (
	"context"
	"errors"
	"fmt"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/tomato991/agy-gemini-bridge/go/internal/cdp"
)

type fakeTab struct {
	run    func(context.Context, cdp.RelayRequest) (cdp.RelayResult, error)
	closed *atomic.Int32
}

func (t fakeTab) Relay(ctx context.Context, req cdp.RelayRequest) (cdp.RelayResult, error) {
	if t.run == nil {
		return cdp.RelayResult{Text: req.Prompt}, nil
	}
	return t.run(ctx, req)
}

func (t fakeTab) Close() error {
	if t.closed != nil {
		t.closed.Add(1)
	}
	return nil
}

func deadline(t *testing.T) context.Context {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 4*time.Second)
	t.Cleanup(cancel)
	return ctx
}

func take[T any](t *testing.T, ctx context.Context, c <-chan T) T {
	t.Helper()
	select {
	case v := <-c:
		return v
	case <-ctx.Done():
		t.Fatal(ctx.Err())
		var zero T
		return zero
	}
}

func until(t *testing.T, ctx context.Context, check func() bool) {
	t.Helper()
	for !check() {
		select {
		case <-ctx.Done():
			t.Fatal(ctx.Err())
		case <-time.After(time.Millisecond):
		}
	}
}

func TestParallelAndReserved(t *testing.T) {
	ctx := deadline(t)
	entered := make(chan string, 3)
	release := make(chan struct{})
	p := NewPool(Config{Factory: func(_ context.Context, id, _ string) (Tab, error) {
		return fakeTab{run: func(ctx context.Context, req cdp.RelayRequest) (cdp.RelayResult, error) {
			entered <- id
			select {
			case <-ctx.Done():
				return cdp.RelayResult{}, ctx.Err()
			case <-release:
				return cdp.RelayResult{Text: req.Prompt}, nil
			}
		}}, nil
	}})
	defer p.Close()
	r := make(chan RelayResponse, 3)
	go func() { r <- p.Relay(ctx, RelayRPCRequest{Prompt: "first", Priority: "bg"}) }()
	first := take(t, ctx, entered)
	for _, priority := range []string{"P1", "P2"} {
		if v := p.Relay(ctx, RelayRPCRequest{Prompt: "reserved", Priority: priority}); v.ErrorCode != "POOL_RESERVED_FOR_P0" {
			t.Fatal(v)
		}
	}
	go func() { r <- p.Relay(ctx, RelayRPCRequest{Prompt: "second", Priority: "fg"}) }()
	if second := take(t, ctx, entered); second == first {
		t.Fatal("both in-flight relays used the same slot")
	}
	if s := p.Status(); s.ActiveSlots != 2 || s.FreeSlots != 0 {
		t.Fatal(s)
	}
	go func() { r <- p.Relay(ctx, RelayRPCRequest{Prompt: "third"}) }()
	until(t, ctx, func() bool { return p.Status().FGWaiters == 1 })
	if v := p.Relay(ctx, RelayRPCRequest{Prompt: "reserved", Priority: "P2"}); v.ErrorCode != "POOL_RESERVED_FOR_P0" {
		t.Fatal(v)
	}
	close(release)
	for i := 0; i < 3; i++ {
		if v := take(t, ctx, r); !v.OK {
			t.Fatal(v)
		}
	}
	if s := p.Status(); s.ActiveSlots != 0 || s.FreeSlots != 2 || s.FGWaiters != 0 {
		t.Fatal(s)
	}
}

func TestForegroundWaiterPrecedence(t *testing.T) {
	p := NewPool(Config{})
	p.fgWaiters = 1 // Simulate a signaled P0 waiter not yet scheduled.
	if _, err := p.acquire(deadline(t), false); !errors.Is(err, ErrPoolReservedForP0) {
		t.Fatal(err)
	}
}

func TestRecycleAndCache(t *testing.T) {
	var created, closed, calls atomic.Int32
	p := NewPool(Config{MaxTurns: 2, Factory: func(context.Context, string, string) (Tab, error) {
		created.Add(1)
		return fakeTab{closed: &closed, run: func(_ context.Context, r cdp.RelayRequest) (cdp.RelayResult, error) {
			calls.Add(1)
			return cdp.RelayResult{Text: r.Prompt}, nil
		}}, nil
	}})
	defer p.Close()
	ctx := deadline(t)
	r := RelayRPCRequest{Prompt: "same", Cache: true}
	if got := p.Relay(ctx, r); !got.OK || got.Cached {
		t.Fatal(got)
	}
	if got := p.Relay(ctx, r); !got.OK || !got.Cached || got.Result.Text != r.Prompt {
		t.Fatal(got)
	}
	withTool := r
	withTool.ToolMode = "canvas"
	if got := p.Relay(ctx, withTool); !got.OK || got.Cached {
		t.Fatal(got)
	}
	if created.Load() != 1 || closed.Load() != 0 || calls.Load() != 2 {
		t.Fatal("unexpected early recycle")
	}
	r.Cache = false
	if got := p.Relay(ctx, r); !got.OK || created.Load() != 2 || closed.Load() != 1 || calls.Load() != 3 {
		t.Fatal("turn 3 did not recycle", got)
	}
	p.Reset()
	r.Cache = true
	if got := p.Relay(ctx, r); !got.OK || got.Cached || created.Load() != 3 {
		t.Fatal("reset retained cache or tab", got)
	}
}

func TestQuarantineAndRecovery(t *testing.T) {
	var created, closed, failA atomic.Int32
	failA.Store(2)
	base := time.Now()
	var clock atomic.Int64
	p := NewPool(Config{QuarantineLimit: 2, QuarantineCooldown: time.Second, Factory: func(_ context.Context, id, _ string) (Tab, error) {
		created.Add(1)
		return fakeTab{closed: &closed, run: func(_ context.Context, _ cdp.RelayRequest) (cdp.RelayResult, error) {
			if id == "slot-1" && failA.Add(-1) >= 0 {
				return cdp.RelayResult{}, errors.New("fake hung renderer")
			}
			return cdp.RelayResult{Text: "ok"}, nil
		}}, nil
	}})
	p.now = func() time.Time { return base.Add(time.Duration(clock.Load())) }
	defer p.Close()
	ctx := deadline(t)
	r := RelayRPCRequest{Prompt: "test"}
	for i := 0; i < 2; i++ {
		if got := p.Relay(ctx, r); got.ErrorCode != "RELAY_FAILED" || got.SlotID != "slot-1" {
			t.Fatal(got)
		}
	}
	s := p.Status()
	if s.FreeSlots != 1 || s.Slots[0].ConsecutiveErrors != 2 || s.Slots[0].Warm || s.Slots[0].QuarantineUntil == nil || closed.Load() != 1 {
		t.Fatal(s)
	}
	if got := p.Relay(ctx, r); !got.OK || got.SlotID != "slot-2" {
		t.Fatal(got)
	}
	clock.Store(int64(time.Second))
	if got := p.Relay(ctx, r); !got.OK || got.SlotID != "slot-1" || created.Load() != 3 {
		t.Fatal(got)
	}
	if s := p.Status().Slots[0]; s.QuarantineUntil != nil || s.ConsecutiveErrors != 0 || !s.Warm {
		t.Fatal(s)
	}
}

func TestValidationAndDefaultFactory(t *testing.T) {
	p := NewPool(Config{PoolSize: -1, CDPURL: "ws://invalid.example/test"})
	defer p.Close()
	ctx := deadline(t)
	if s := p.Status(); s.PoolSize != 1 || !s.OK {
		t.Fatal(s)
	}
	if s := NewPool(Config{PoolSize: 100}).Status(); s.PoolSize != 8 {
		t.Fatal(s)
	}
	for _, tc := range []struct {
		req  RelayRPCRequest
		code string
	}{
		{RelayRPCRequest{}, "INVALID_REQUEST"},
		{RelayRPCRequest{Prompt: "a", Priority: "never"}, "INVALID_PRIORITY"},
		{RelayRPCRequest{Prompt: "a", TimeoutS: -1}, "INVALID_REQUEST"},
		{RelayRPCRequest{Prompt: "a", TimeoutS: 1}, "TAB_CREATE_FAILED"},
		{RelayRPCRequest{Prompt: "a", ToolMode: "deep_research"}, "TAB_CREATE_FAILED"},
	} {
		if v := p.Relay(ctx, tc.req); v.ErrorCode != tc.code {
			t.Fatal(v)
		}
	}
	p.Close()
	if v := p.Relay(ctx, RelayRPCRequest{Prompt: "after stop"}); v.ErrorCode != "POOL_CLOSED" {
		t.Fatal(v)
	}
}

func TestResetInterruptsInFlight(t *testing.T) {
	ctx := deadline(t)
	entered := make(chan struct{})
	var closed atomic.Int32
	p := NewPool(Config{PoolSize: 1, Factory: func(context.Context, string, string) (Tab, error) {
		return fakeTab{closed: &closed, run: func(ctx context.Context, _ cdp.RelayRequest) (cdp.RelayResult, error) {
			close(entered)
			<-ctx.Done()
			return cdp.RelayResult{}, ctx.Err()
		}}, nil
	}})
	defer p.Close()
	replies := make(chan RelayResponse, 1)
	go func() { replies <- p.Relay(ctx, RelayRPCRequest{Prompt: "test"}) }()
	take(t, ctx, entered)
	wait, cancel := context.WithTimeout(ctx, 20*time.Millisecond)
	defer cancel()
	if v := p.Relay(wait, RelayRPCRequest{Prompt: "waiting", Priority: "bg"}); v.ErrorCode != "DEADLINE_EXCEEDED" {
		t.Fatal(v)
	}
	p.Reset()
	if v := take(t, ctx, replies); v.ErrorCode != "CANCELED" || closed.Load() != 1 {
		t.Fatal(v)
	}
	if s := p.Status(); s.FreeSlots != 1 || s.Slots[0].Warm {
		t.Fatal(s)
	}
}

func TestSafeSocketPath(t *testing.T) {
	for _, longTmp := range []bool{false, true} {
		if longTmp {
			t.Setenv("TMPDIR", "/tmp/"+strings.Repeat("x", 110))
		}
		a := SafeSocketPath(filepath.Join("/tmp", strings.Repeat("long", 60)), "daemon.sock")
		b := SafeSocketPath(filepath.Join("/tmp", strings.Repeat("long", 60)), "daemon.sock")
		c := SafeSocketPath(filepath.Join("/tmp", strings.Repeat("other", 60)), "daemon.sock")
		if len(a) > 103 || a != b || b == c || !filepath.IsAbs(a) {
			t.Fatal(fmt.Sprintf("%q, %q, %q", a, b, c))
		}
	}
	if actual, want := SafeSocketPath("/tmp", "../daemon.sock"), filepath.Join("/tmp", "daemon.sock"); actual != want {
		t.Fatalf("got %q want %q", actual, want)
	}
}
