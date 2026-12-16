package pool

import (
	"errors"
	"strings"
	"sync"
	"time"
)

type Account struct {
	URL          string `json:"url"`
	MaxTabs      int    `json:"max_tabs"`
	MaxHeavyTabs int    `json:"max_heavy_tabs"`
}

type AccountStatus struct {
	Account
	ActiveTabs           int       `json:"active_tabs"`
	ActiveHeavyTabs      int       `json:"active_heavy_tabs"`
	ConsecutiveErrors    int       `json:"consecutive_errors"`
	CooldownUntil        time.Time `json:"cooldown_until"`
	BillingCooldownUntil time.Time `json:"billing_cooldown_until"`
}

type FailureKind string

const (
	FailureRateLimit  FailureKind = "rate_limit"
	FailureAuth       FailureKind = "auth"
	FailureBilling402 FailureKind = "billing_402"
	FailureValidation FailureKind = "validation"
	FailureTransport  FailureKind = "transport"

	defaultBillingCooldown = 6 * time.Hour
	firstCooldown          = 30 * time.Second
	maxCooldown            = 300 * time.Second
)

var (
	ErrUnknownAccount     = errors.New("unknown pool account")
	ErrNoAvailableAccount = errors.New("no pool account available")
	ErrAccountCooldown    = errors.New("pool account is in cooldown")
)

type Router struct {
	mu sync.Mutex

	accounts        map[string]*AccountStatus
	order           []*AccountStatus
	clock           func() time.Time
	billingCooldown time.Duration
}

type RouterOption func(*Router)

// WithRouterClock injects a clock for deterministic tests.
func WithRouterClock(now func() time.Time) RouterOption {
	return func(r *Router) { r.clock = now }
}

// WithBillingCooldown changes the 402 cooldown for positive durations.
func WithBillingCooldown(d time.Duration) RouterOption {
	return func(r *Router) {
		if d > 0 {
			r.billingCooldown = d
		}
	}
}

// NewRouter keeps the first configuration of each nonempty URL. A zero or
// negative cap disables that capacity; heavy calls consume both kinds of slots.
// The router never retries requests or creates additional account identities.
func NewRouter(accounts []Account, opts ...RouterOption) *Router {
	r := &Router{accounts: make(map[string]*AccountStatus, len(accounts)), billingCooldown: defaultBillingCooldown}
	for _, a := range accounts {
		a.URL = strings.TrimSpace(a.URL)
		if a.URL == "" || r.accounts[a.URL] != nil {
			continue
		}
		a.MaxTabs = max(0, a.MaxTabs)
		a.MaxHeavyTabs = max(0, min(a.MaxHeavyTabs, a.MaxTabs))
		s := &AccountStatus{Account: a}
		r.accounts[a.URL] = s
		r.order = append(r.order, s)
	}
	for _, opt := range opts {
		if opt != nil {
			opt(r)
		}
	}
	return r
}

type Lease struct {
	AccountURL string
	state      *leaseState
}

type leaseState struct {
	once    sync.Once
	router  *Router
	account *AccountStatus
	heavy   bool
}

// Release returns the reservations once, even if the handle was copied.
func (l *Lease) Release() {
	if l == nil || l.state == nil {
		return
	}
	s := l.state
	s.once.Do(func() {
		s.router.mu.Lock()
		defer s.router.mu.Unlock()
		s.account.ActiveTabs--
		if s.heavy {
			s.account.ActiveHeavyTabs--
		}
	})
}

func (r *Router) Acquire(accountURL string, heavy bool) (*Lease, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	a := r.accounts[strings.TrimSpace(accountURL)]
	switch {
	case a == nil:
		return nil, ErrUnknownAccount
	case a.inCooldown(nowAt(r.clock)):
		return nil, ErrAccountCooldown
	case !a.hasCapacity(heavy):
		return nil, ErrNoAvailableAccount
	default:
		return r.reserve(a, heavy), nil
	}
}

// AcquireBest chooses the lowest occupied fraction of eligible accounts. For
// heavy work the tighter of the two capacities governs. Ties preserve input
// order after comparing regular load. This performs no provider-side fallback.
func (r *Router) AcquireBest(heavy bool) (*Lease, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	now := nowAt(r.clock)
	var best *AccountStatus
	var bestLoad, bestTabs float64
	for _, a := range r.order {
		if a.inCooldown(now) || !a.hasCapacity(heavy) {
			continue
		}
		tabs := float64(a.ActiveTabs) / float64(a.MaxTabs)
		load := tabs
		if heavy {
			load = max(load, float64(a.ActiveHeavyTabs)/float64(a.MaxHeavyTabs))
		}
		if best == nil || load < bestLoad || (load == bestLoad && tabs < bestTabs) {
			best, bestLoad, bestTabs = a, load, tabs
		}
	}
	if best == nil {
		return nil, ErrNoAvailableAccount
	}
	return r.reserve(best, heavy), nil
}

func (a *AccountStatus) inCooldown(now time.Time) bool {
	return a.CooldownUntil.After(now) || a.BillingCooldownUntil.After(now)
}

func (a *AccountStatus) hasCapacity(heavy bool) bool {
	return a.ActiveTabs < a.MaxTabs && (!heavy || a.ActiveHeavyTabs < a.MaxHeavyTabs)
}

func (r *Router) reserve(a *AccountStatus, heavy bool) *Lease {
	a.ActiveTabs++
	if heavy {
		a.ActiveHeavyTabs++
	}
	return &Lease{AccountURL: a.URL, state: &leaseState{router: r, account: a, heavy: heavy}}
}

func (r *Router) RecordSuccess(accountURL string) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if a := r.accounts[strings.TrimSpace(accountURL)]; a != nil {
		a.ConsecutiveErrors = 0
		a.CooldownUntil = time.Time{}
		// Completion of an in-flight call is not a billing resolution.
	}
}

func (r *Router) RecordFailure(accountURL string, kind FailureKind) {
	r.mu.Lock()
	defer r.mu.Unlock()
	a := r.accounts[strings.TrimSpace(accountURL)]
	if a == nil || kind == FailureValidation {
		return
	}
	now := nowAt(r.clock)
	switch kind {
	case FailureBilling402:
		a.BillingCooldownUntil = later(a.BillingCooldownUntil, now.Add(r.billingCooldown))
	case FailureRateLimit, FailureAuth, FailureTransport:
		a.ConsecutiveErrors++
		d := firstCooldown
		if kind != FailureTransport {
			for n := 1; n < a.ConsecutiveErrors && d < maxCooldown; n++ {
				d = min(2*d, maxCooldown)
			}
		}
		a.CooldownUntil = later(a.CooldownUntil, now.Add(d))
	}
}

func (r *Router) Snapshot() []AccountStatus {
	r.mu.Lock()
	defer r.mu.Unlock()
	out := make([]AccountStatus, 0, len(r.order))
	for _, a := range r.order {
		out = append(out, *a)
	}
	return out
}

func nowAt(clock func() time.Time) time.Time {
	if clock != nil {
		return clock()
	}
	return time.Now()
}

func later(a, b time.Time) time.Time {
	if a.After(b) {
		return a
	}
	return b
}
