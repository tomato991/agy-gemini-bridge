package daemon

import (
	"context"
	"errors"
	"net/url"
	"strings"
	"time"

	"github.com/tomato991/agy-gemini-bridge/go/internal/cdp"
	"github.com/tomato991/agy-gemini-bridge/go/internal/pool"
)

// Phase 1 uses a fresh page only for browser-level CDP sockets.
func findBrowser(ctx context.Context, explicitURL string) (string, error) {
	type result struct {
		addr string
		err  error
	}
	found := make(chan result, 1)
	go func() {
		addr, err := cdp.DiscoverEndpoint(explicitURL)
		found <- result{addr, err}
	}()
	select {
	case <-ctx.Done():
		return "", ctx.Err()
	case r := <-found:
		if r.err != nil {
			return "", r.err
		}
		u, err := url.Parse(r.addr)
		if err != nil || !strings.HasPrefix(u.Path, "/devtools/browser/") {
			return "", errors.New("warm pool requires a browser-level CDP endpoint")
		}
		return r.addr, nil
	}
}

func problem(slotID, code string, err error) RelayResponse {
	switch {
	case errors.Is(err, ErrPoolReservedForP0):
		code = "POOL_RESERVED_FOR_P0"
	case errors.Is(err, context.DeadlineExceeded):
		code = "DEADLINE_EXCEEDED"
	case errors.Is(err, context.Canceled):
		code = "CANCELED"
	case errors.Is(err, errPoolClosed):
		code = "POOL_CLOSED"
	case errors.Is(err, errPriority):
		code = "INVALID_PRIORITY"
	}
	return RelayResponse{SlotID: slotID, ErrorCode: code, Error: err.Error()}
}

func (r RelayRPCRequest) timeout() (time.Duration, error) {
	switch {
	case r.TimeoutS < 0 || r.TimeoutS > 3600:
		return 0, errors.New("timeout_s must be between 1 and 3600 seconds")
	case r.TimeoutS != 0:
		return time.Duration(r.TimeoutS) * time.Second, nil
	case r.ToolMode == "deep_research":
		return 10 * time.Minute, nil
	default:
		return 3 * time.Minute, nil
	}
}

func (p *Pool) Relay(ctx context.Context, req RelayRPCRequest) RelayResponse {
	fg, err := foreground(req.Priority)
	if err != nil {
		return problem("", "", err)
	}
	if strings.TrimSpace(req.Prompt) == "" || len(req.Prompt) > 1<<20 {
		return problem("", "INVALID_REQUEST", errors.New("prompt must be nonempty and at most 1 MiB"))
	}
	budget, err := req.timeout()
	if err != nil {
		return problem("", "INVALID_REQUEST", err)
	}
	ctx, cancel := context.WithTimeout(ctx, budget)
	defer cancel()
	var cache *pool.Cache
	var key string
	if req.Cache && !pool.Bypass(req.ToolMode, req.Skill) && ctx.Err() == nil {
		key = pool.CacheKey(req.Prompt, "", "", p.cfg.CDPURL)
		p.mu.Lock()
		if !p.closed && p.resetDone == nil {
			cache = p.cache
			if text, ok := cache.Get(key, "", ""); ok {
				p.mu.Unlock()
				return RelayResponse{OK: true, Cached: true, Result: cdp.RelayResult{Text: text}}
			}
		}
		p.mu.Unlock()
	}
	l, err := p.acquire(ctx, fg)
	if err != nil {
		return problem("", "", err)
	}
	tab := l.tab
	if l.recycle {
		err = tab.Close()
		tab = nil
	}
	if tab == nil && err == nil {
		tab, err = p.cfg.Factory(l.ctx, l.id, p.cfg.CDPURL)
		if tab == nil && err == nil {
			err = errors.New("factory returned no tab")
		}
	}
	if err != nil {
		p.finish(l, tab, false, err)
		return problem(l.id, "TAB_CREATE_FAILED", err)
	}
	out, err := tab.Relay(l.ctx, cdp.RelayRequest{Prompt: req.Prompt, ToolMode: req.ToolMode, Skill: req.Skill})
	if err == nil {
		err = l.ctx.Err()
	}
	invalidated := p.finish(l, tab, true, err)
	if err != nil {
		return problem(l.id, "RELAY_FAILED", err)
	}
	if invalidated {
		return problem(l.id, "POOL_RESET", errors.New("pool invalidated during relay; do not resend"))
	}
	if cache != nil && out.Text != "" && len(out.Text) <= 64<<10 && len(out.CitedSources) == 0 && len(out.CanvasArtifact) == 0 {
		p.mu.Lock()
		if cache == p.cache && !p.closed && p.resetDone == nil {
			cache.Put(key, out.Text, "", "")
		}
		p.mu.Unlock()
	}
	return RelayResponse{OK: true, SlotID: l.id, Result: out}
}

func (p *Pool) finish(l lease, tab Tab, ran bool, err error) bool {
	p.mu.Lock()
	s := &p.slots[l.i]
	if l.recycle {
		s.turns = 0
	}
	if ran {
		s.turns++
	}
	if err == nil {
		s.consecutiveErrors = 0
		s.until = time.Time{}
	} else {
		s.consecutiveErrors++
		if s.consecutiveErrors >= p.cfg.QuarantineLimit {
			s.until = p.now().Add(p.cfg.QuarantineCooldown)
			s.turns = 0
		}
	}
	invalidated := p.resetDone != nil
	if tab != nil && (invalidated || p.now().Before(s.until) || (err != nil && !ran)) {
		s.tab = nil
		p.mu.Unlock()
		_ = tab.Close()
		tab = nil
		p.mu.Lock()
		invalidated = p.resetDone != nil
	}
	s.tab = tab
	s.cancel()
	s.cancel = nil
	p.wakeLocked()
	p.mu.Unlock()
	return invalidated
}

func (p *Pool) Reset() { _ = p.reset(context.Background(), false) }
func (p *Pool) Close() { _ = p.reset(context.Background(), true) }

func (p *Pool) reset(ctx context.Context, closed bool) error {
	p.mu.Lock()
	p.closed = p.closed || closed
	if p.resetDone == nil {
		p.resetDone = make(chan struct{})
		p.cache = pool.NewCache(0, 0)
		p.wakeLocked()
		for _, s := range p.slots {
			if s.cancel != nil {
				s.cancel()
			}
		}
		go p.drain()
	}
	done := p.resetDone
	p.mu.Unlock()
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-done:
		return nil
	}
}

func (p *Pool) drain() {
	p.mu.Lock()
	for {
		active := false
		for _, s := range p.slots {
			active = active || s.cancel != nil
		}
		if !active {
			break
		}
		changed := p.changed
		p.mu.Unlock()
		<-changed
		p.mu.Lock()
	}
	tabs := make([]Tab, 0, len(p.slots))
	for i, s := range p.slots {
		if s.tab != nil {
			tabs = append(tabs, s.tab)
		}
		p.slots[i] = slot{id: s.id}
	}
	p.mu.Unlock()
	for _, t := range tabs {
		_ = t.Close()
	}
	p.mu.Lock()
	close(p.resetDone)
	p.resetDone = nil
	p.wakeLocked()
	p.mu.Unlock()
}
