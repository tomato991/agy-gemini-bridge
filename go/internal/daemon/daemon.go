// Package daemon provides a bounded local CDP relay pool and its Unix RPC API.
package daemon

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"github.com/tomato991/agy-gemini-bridge/go/internal/cdp"
	"github.com/tomato991/agy-gemini-bridge/go/internal/dom"
	"github.com/tomato991/agy-gemini-bridge/go/internal/pool"
)

const unixPathLimit = 103

// SafeSocketPath allows for the terminating NUL in a Darwin sockaddr_un.
func SafeSocketPath(dir, name string) string {
	if dir == "" {
		dir = os.TempDir()
	}
	name = filepath.Base(name)
	if name == "." || name == ".." || name == string(filepath.Separator) {
		name = "agy-bridge.sock"
	}
	path := filepath.Join(dir, name)
	if len(path) <= unixPathLimit && !strings.ContainsRune(path, 0) {
		return path
	}
	sum := sha256.Sum256([]byte(path))
	name = hex.EncodeToString(sum[:8]) + ".sock"
	privateDir := fmt.Sprintf("agy-go-%d", os.Getuid())
	path = filepath.Join(os.TempDir(), privateDir, name)
	if len(path) > unixPathLimit || strings.ContainsRune(path, 0) {
		path = filepath.Join("/tmp", privateDir, name)
	}
	return path
}

func socketPath(path string) string {
	if path == "" {
		dir, err := os.UserCacheDir()
		if err != nil {
			dir = os.TempDir()
		}
		return SafeSocketPath(filepath.Join(dir, "agy-gemini-bridge"), "daemon.sock")
	}
	dir, name := filepath.Split(path)
	if dir == "" {
		dir = "."
	}
	return SafeSocketPath(dir, name)
}

// Tab methods have a single caller at a time. Relay must honor cancellation.
type Tab interface {
	Relay(ctx context.Context, req cdp.RelayRequest) (cdp.RelayResult, error)
	Close() error
}

type TabFactory func(ctx context.Context, slotID string, cdpURL string) (Tab, error)

type chromeTab struct{ *cdp.Client }

func (t chromeTab) Relay(ctx context.Context, req cdp.RelayRequest) (cdp.RelayResult, error) {
	req.DomJS = dom.GetDomJS("")
	return t.RelayGemini(ctx, req)
}

func chromeFactory(ctx context.Context, _ string, explicitURL string) (Tab, error) {
	addr, err := findBrowser(ctx, explicitURL)
	if err != nil {
		return nil, err
	}
	client, err := cdp.Dial(ctx, addr)
	if err != nil {
		return nil, err
	}
	return chromeTab{client}, nil
}

type Config struct {
	SocketPath, CDPURL string
	PoolSize, MaxTurns int
	QuarantineLimit    int
	QuarantineCooldown time.Duration
	Factory            TabFactory
}

type RelayRPCRequest struct {
	Prompt   string `json:"prompt"`
	ToolMode string `json:"tool_mode,omitempty"`
	Skill    string `json:"skill,omitempty"`
	Priority string `json:"priority,omitempty"`
	TimeoutS int    `json:"timeout_s,omitempty"`
	Cache    bool   `json:"cache,omitempty"`
}

type RelayResponse struct {
	OK        bool            `json:"ok"`
	SlotID    string          `json:"slot_id,omitempty"`
	ErrorCode string          `json:"error_code,omitempty"`
	Error     string          `json:"error,omitempty"`
	Result    cdp.RelayResult `json:"result"`
	Cached    bool            `json:"cached,omitempty"`
}

type SlotStatus struct {
	SlotID            string     `json:"slot_id"`
	Busy              bool       `json:"busy"`
	Warm              bool       `json:"warm"`
	Turns             int        `json:"turns"`
	ConsecutiveErrors int        `json:"consecutive_errors"`
	QuarantineUntil   *time.Time `json:"quarantine_until,omitempty"`
}

type StatusResponse struct {
	OK          bool         `json:"ok"`
	PoolSize    int          `json:"pool_size"`
	ActiveSlots int          `json:"active_slots"`
	FreeSlots   int          `json:"free_slots"`
	FGWaiters   int          `json:"fg_waiters"`
	Slots       []SlotStatus `json:"slots"`
}

type slot struct {
	id                string
	tab               Tab
	cancel            context.CancelFunc // non-nil means busy
	turns             int
	consecutiveErrors int
	until             time.Time
}

type Pool struct {
	cfg       Config
	mu        sync.Mutex
	changed   chan struct{}
	slots     []slot
	fgWaiters int
	closed    bool
	resetDone chan struct{}
	cache     *pool.Cache
	now       func() time.Time
}

func NewPool(cfg Config) *Pool {
	if cfg.PoolSize == 0 {
		cfg.PoolSize = 2
	}
	cfg.PoolSize = min(max(cfg.PoolSize, 1), 8)
	if cfg.MaxTurns <= 0 {
		cfg.MaxTurns = 25
	}
	if cfg.QuarantineLimit <= 0 {
		cfg.QuarantineLimit = 2
	}
	if cfg.QuarantineCooldown <= 0 {
		cfg.QuarantineCooldown = 30 * time.Second
	}
	if cfg.Factory == nil {
		cfg.Factory = chromeFactory
	}
	p := &Pool{cfg: cfg, changed: make(chan struct{}), slots: make([]slot, cfg.PoolSize), now: time.Now, cache: pool.NewCache(0, 0)}
	for i := range p.slots {
		p.slots[i].id = fmt.Sprintf("slot-%d", i+1)
	}
	return p
}

func (p *Pool) wakeLocked() {
	close(p.changed)
	p.changed = make(chan struct{})
}

// Status distinguishes in-flight relays from idle and quarantined slots.
func (p *Pool) Status() StatusResponse {
	p.mu.Lock()
	defer p.mu.Unlock()
	out := StatusResponse{OK: !p.closed, PoolSize: len(p.slots), FGWaiters: p.fgWaiters}
	now := p.now()
	for _, s := range p.slots {
		v := SlotStatus{SlotID: s.id, Busy: s.cancel != nil, Warm: s.tab != nil,
			Turns: s.turns, ConsecutiveErrors: s.consecutiveErrors}
		if !s.until.IsZero() {
			v.QuarantineUntil = &s.until
		}
		out.Slots = append(out.Slots, v)
		switch {
		case v.Busy:
			out.ActiveSlots++
		case !p.closed && p.resetDone == nil && !now.Before(s.until):
			out.FreeSlots++
		}
	}
	return out
}

var (
	ErrPoolReservedForP0 = errors.New("pool reserved for P0")
	errPoolClosed        = errors.New("pool is closed")
	errPriority          = errors.New("priority must be P0, P1, P2, fg or bg")
)

func foreground(priority string) (bool, error) {
	switch strings.ToUpper(strings.TrimSpace(priority)) {
	case "", "P0", "FG":
		return true, nil
	case "P1", "P2", "BG":
		return false, nil
	default:
		return false, errPriority
	}
}

func waitChange(ctx context.Context, changed <-chan struct{}, delay time.Duration) error {
	var expired <-chan time.Time
	if delay > 0 {
		timer := time.NewTimer(delay)
		defer timer.Stop()
		expired = timer.C
	}
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-changed:
		return nil
	case <-expired:
		return nil
	}
}

type lease struct {
	i       int
	id      string
	ctx     context.Context
	tab     Tab
	recycle bool
}

func (p *Pool) acquire(ctx context.Context, fg bool) (l lease, err error) {
	p.mu.Lock()
	waiter := false
	defer func() {
		if waiter {
			p.fgWaiters--
			p.wakeLocked()
		}
		p.mu.Unlock()
	}()
	for {
		if ctx.Err() != nil {
			return l, ctx.Err()
		}
		if p.closed {
			return l, errPoolClosed
		}
		index, free, delay := -1, 0, time.Duration(0)
		if p.resetDone == nil {
			now := p.now()
			for i, s := range p.slots {
				if s.cancel != nil {
					continue
				}
				if d := s.until.Sub(now); d > 0 {
					if delay == 0 || d < delay {
						delay = d
					}
					continue
				}
				if free == 0 {
					index = i
				}
				free++
			}
		}
		if !fg && len(p.slots) >= 2 && (p.fgWaiters > 0 || free <= 1) {
			return l, ErrPoolReservedForP0
		}
		if index >= 0 && (fg || p.fgWaiters == 0) {
			s := &p.slots[index]
			work, cancel := context.WithCancel(ctx)
			s.cancel = cancel
			return lease{index, s.id, work, s.tab, s.turns >= p.cfg.MaxTurns}, nil
		}
		if fg && !waiter {
			p.fgWaiters++
			waiter = true
		}
		changed := p.changed
		p.mu.Unlock()
		err = waitChange(ctx, changed, delay)
		p.mu.Lock()
		if err != nil {
			return l, err
		}
	}
}
