package pool

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"
)

func TestRouterWaterfillAndHeavyCaps(t *testing.T) {
	r := NewRouter([]Account{{" a ", 2, 1}, {"b", 4, 2}, {"a", 80, 7}, {"", 1, 1}})
	var leases []*Lease
	for _, want := range []string{"a", "b", "b", "a"} {
		l, err := r.AcquireBest(false)
		if err != nil || l.AccountURL != want {
			t.Fatalf("want %s, got %v, %v", want, l, err)
		}
		leases = append(leases, l)
	}
	if _, err := r.Acquire("a", false); !errors.Is(err, ErrNoAvailableAccount) {
		t.Fatalf("capacity not enforced: %v", err)
	}
	for _, l := range leases {
		l.Release()
	}
	if l, err := r.Acquire("a", true); err == nil {
		defer l.Release()
	} else {
		t.Fatal(err)
	}
	if _, err := r.Acquire("a", true); !errors.Is(err, ErrNoAvailableAccount) {
		t.Fatalf("heavy cap not enforced: %v", err)
	}
	l, err := r.AcquireBest(true)
	if err != nil || l.AccountURL != "b" {
		t.Fatalf("heavy account not filtered: %v, %v", l, err)
	}
	defer l.Release()
	s := r.Snapshot()
	if len(s) != 2 || s[0].ActiveHeavyTabs != 1 || s[0].ActiveTabs != 1 {
		t.Fatalf("incorrect snapshot: %+v", s)
	}
	s[0].ActiveTabs = 99
	if r.Snapshot()[0].ActiveTabs != 1 {
		t.Fatal("snapshot aliases live state")
	}
	if _, err := r.Acquire("unknown", false); !errors.Is(err, ErrUnknownAccount) {
		t.Fatal(err)
	}
}

func TestRouterCooldowns(t *testing.T) {
	now := time.Unix(1000, 0)
	r := NewRouter([]Account{{"paid", 1, 1}, {"other", 1, 1}},
		WithRouterClock(func() time.Time { return now }), WithBillingCooldown(time.Hour))
	for i, sec := range []int{30, 60, 120, 240, 300, 300} {
		kind := FailureRateLimit
		if i%2 == 1 {
			kind = FailureAuth
		}
		r.RecordFailure("paid", kind)
		s := r.Snapshot()[0]
		until := now.Add(time.Duration(sec) * time.Second)
		if s.ConsecutiveErrors != i+1 || !s.CooldownUntil.Equal(until) {
			t.Fatalf("step %d: %+v", i, s)
		}
		if _, err := r.Acquire("paid", false); !errors.Is(err, ErrAccountCooldown) {
			t.Fatalf("cooldown not enforced: %v", err)
		}
		r.RecordFailure("paid", FailureValidation)
		if r.Snapshot()[0] != s {
			t.Fatal("validation altered cooldown state")
		}
		now = until
		l, err := r.Acquire("paid", false)
		if err != nil {
			t.Fatalf("cooldown must expire at deadline: %v", err)
		}
		l.Release()
	}
	r.RecordFailure("paid", FailureRateLimit)
	before := r.Snapshot()[0]
	r.RecordFailure("paid", FailureTransport)
	after := r.Snapshot()[0]
	if before.CooldownUntil != after.CooldownUntil || before.ConsecutiveErrors+1 != after.ConsecutiveErrors {
		t.Fatalf("transport shortened cooldown or not counted: %+v", after)
	}
	r.RecordFailure("paid", FailureBilling402)
	s := r.Snapshot()[0]
	if s.CooldownUntil != after.CooldownUntil || s.ConsecutiveErrors != after.ConsecutiveErrors ||
		!s.BillingCooldownUntil.Equal(now.Add(time.Hour)) {
		t.Fatalf("billing changed network cooldown: %+v", s)
	}
	r.RecordSuccess("paid")
	s = r.Snapshot()[0]
	if s.ConsecutiveErrors != 0 || !s.CooldownUntil.IsZero() || !s.BillingCooldownUntil.After(now) {
		t.Fatalf("success failed to clear network state in isolation: %+v", s)
	}
	l, err := r.AcquireBest(false)
	if err != nil || l.AccountURL != "other" {
		t.Fatalf("billing affected another account: %v, %v", l, err)
	}
	l.Release()
	now = s.BillingCooldownUntil
	r.RecordFailure("paid", FailureRateLimit)
	if r.Snapshot()[0].CooldownUntil != now.Add(30*time.Second) {
		t.Fatal("success did not reset backoff")
	}
	r.RecordFailure("unknown", FailureAuth)
	r.RecordSuccess("unknown")
}

func TestRouterConcurrentLeaseAccounting(t *testing.T) {
	r := NewRouter([]Account{{"a", 5, 4}, {"b", 9, 0}, {"c", -1, 4}})
	var wg sync.WaitGroup
	leases := make(chan *Lease, 40)
	for i := 0; i < cap(leases); i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			l, err := r.AcquireBest(true)
			if err == nil {
				leases <- l
			} else if !errors.Is(err, ErrNoAvailableAccount) {
				t.Error(err)
			}
			r.Snapshot()
		}()
	}
	wg.Wait()
	if len(leases) != 4 {
		t.Fatalf("got %d heavy leases; want 4", len(leases))
	}
	close(leases)
	for l := range leases {
		copyOfLease := *l
		wg.Add(2)
		go func() { defer wg.Done(); l.Release() }()
		go func() { defer wg.Done(); copyOfLease.Release() }()
	}
	wg.Wait()
	for _, s := range r.Snapshot() {
		if s.ActiveTabs != 0 || s.ActiveHeavyTabs != 0 {
			t.Fatalf("release not idempotent: %+v", s)
		}
	}
	(*Lease)(nil).Release()
	var empty Lease
	empty.Release()
}

func TestCacheKeyAndBypass(t *testing.T) {
	key := CacheKey("a", "bc", "", "")
	if len(key) != 64 || key != CacheKey("a", "bc", "", "") || key == CacheKey("ab", "c", "", "") ||
		key == CacheKey("a", "bc", "low", "") || key == CacheKey("a", "bc", "", "files") {
		t.Fatal("cache key missing field binding")
	}
	c := NewCache(1, time.Minute)
	c.Put(key, "normal", "", "")
	for _, opts := range [][2]string{{"canvas", ""}, {"", "audit"}, {" deep_research ", "audit"}} {
		c.Put(key, "must not store", opts[0], opts[1])
		if v, ok := c.Get(key, opts[0], opts[1]); ok || v != "" {
			t.Fatalf("bypass returned %q, %t", v, ok)
		}
	}
	if v, ok := c.Get(key, " \t", "\n"); !ok || v != "normal" {
		t.Fatalf("bypassed write changed cache: %q, %t", v, ok)
	}
	if s := c.Stats(); s != (CacheStats{Hits: 1, Bypasses: 3, Size: 1}) {
		t.Fatalf("wrong bypass accounting: %+v", s)
	}
}

func TestCacheEvictionTTLAndDefaults(t *testing.T) {
	now := time.Unix(1100, 0)
	clock := func() time.Time { return now }
	c := NewCache(2, 10*time.Second, clock)
	c.Put("a", "a0", "", "")
	c.Put("b", "b0", "", "")
	if _, ok := c.Get("a", "", ""); !ok {
		t.Fatal("lost valid entry")
	}
	c.Put("c", "c0", "", "")
	if v, ok := c.Get("a", "", ""); ok || v != "" {
		t.Fatal("oldest write survived eviction")
	}
	now = now.Add(5 * time.Second)
	c.Put("b", "b1", "", "")
	now = now.Add(5 * time.Second)
	if _, ok := c.Get("c", "", ""); ok {
		t.Fatal("expired entry served at its deadline")
	}
	if v, ok := c.Get("b", "", ""); !ok || v != "b1" {
		t.Fatalf("write did not renew TTL: %q", v)
	}
	now = now.Add(5 * time.Second)
	if s := c.Stats(); s != (CacheStats{Hits: 2, Misses: 2}) {
		t.Fatalf("bad expired stats: %+v", s)
	}
	c = NewCache(0, 0, clock)
	for i := 0; i < 257; i++ {
		c.Put(strconv.Itoa(i), "", "", "")
	}
	if c.Stats().Size != 256 {
		t.Fatal("unexpected default cache capacity")
	}
	now = now.Add(15 * time.Minute)
	if c.Stats().Size != 0 {
		t.Fatal("unexpected default TTL")
	}
}

func TestCacheConcurrentUse(t *testing.T) {
	var c Cache
	var wg sync.WaitGroup
	for i := 0; i < 64; i++ {
		key := strconv.Itoa(i)
		wg.Add(1)
		go func() {
			defer wg.Done()
			c.Put(key, key, "", "")
			if v, ok := c.Get(key, "", ""); !ok || v != key {
				t.Errorf("round trip for %s: %q, %t", key, v, ok)
			}
			c.Stats()
		}()
	}
	wg.Wait()
	if c.Stats() != (CacheStats{Hits: 64, Size: 64}) {
		t.Fatalf("bad concurrent stats: %+v", c.Stats())
	}
}

type localHTTPFunc func(*http.Request) (*http.Response, error)

func (f localHTTPFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func localReply(r *http.Request, status int, data string) *http.Response {
	return &http.Response{StatusCode: status, Header: make(http.Header),
		Body: io.NopCloser(strings.NewReader(data)), Request: r}
}

func TestValidateLoopbackURL(t *testing.T) {
	for _, good := range []string{"http://127.0.0.1", "http://localhost:9999/v1/",
		"http://[::1]:11434/v1", "http://127.0.0.1:1/"} {
		if u, e := ValidateLoopbackURL(good); e != nil || u.String() != good {
			t.Errorf("reject %q: %v", good, e)
		}
	}
	for _, bad := range []string{"https://localhost", "http://localhost:0", "http://localhost:",
		"http://localhost:65536", "http://localhost:no", "http://[::1]:65536",
		"http://127.0.0.1.example.com", "http://user@127.0.0.1", "http://127.0.0.1:9/v2",
		"http://127.0.0.1:9/%76%31", "http://127.0.0.1//v1", "http://127.0.0.1?",
		"http://127.0.0.2/", "http://[::ffff:127.0.0.1]", "http://localhost./",
		"http://127.0.0.1/#", "http://LOCALHOST", "http://127.000.0.1", "http://2130706433",
		"http://127.0.0.1\\evil", "http:///v1", "http://%6cocalhost", "http://169.254.169.254"} {
		if _, e := ValidateLoopbackURL(bad); !errors.Is(e, ErrNonLoopback) {
			t.Errorf("accepted endpoint %q: %v", bad, e)
		}
	}
	if _, e := NewLocalClient("http://localhost", "x\r\ny"); e == nil {
		t.Fatal("invalid credential accepted")
	}
}

func TestLocalModelsCompleteHealth(t *testing.T) {
	c, err := NewLocalClient("http://localhost:9999/v1", "test-token")
	if err != nil {
		t.Fatal(err)
	}
	if c.http.Transport.(*http.Transport).Proxy != nil {
		t.Fatal("proxy transport configured")
	}
	ctx := context.Background()
	var seen int
	c.http.Transport = localHTTPFunc(func(r *http.Request) (*http.Response, error) {
		seen++
		if r.Host != "localhost:9999" || r.Header.Get("Authorization") != "Bearer test-token" {
			t.Errorf("invalid host or authorization: %s", r.Host)
		}
		switch r.URL.Path + " " + r.Method {
		case "/v1/models GET":
			return localReply(r, 200, `{"data":[{"id":"fixture-model"}]}`), nil
		case "/v1/chat/completions POST":
			var req struct {
				Max      int                 `json:"max_tokens"`
				Model    string              `json:"model"`
				Messages []map[string]string `json:"messages"`
				Stream   bool                `json:"stream"`
			}
			if err := json.NewDecoder(r.Body).Decode(&req); err != nil || req.Max != 12 ||
				req.Model != "fixture-model" || req.Stream || len(req.Messages) != 1 ||
				req.Messages[0]["role"] != "user" || req.Messages[0]["content"] != "fixture prompt" {
				t.Errorf("invalid request: %#v %v", req, err)
			}
			return localReply(r, 200, `{"choices":[{"message":{"content":"answer"}}]}`), nil
		default:
			t.Errorf("unexpected request: %s %s", r.Method, r.URL)
			return localReply(r, 404, ""), nil
		}
	})
	h, err := c.Health(ctx)
	if err != nil || !h.Healthy || len(h.Models) != 1 || h.Models[0] != "fixture-model" || h.LatencyMS < 0 {
		t.Fatalf("health=%+v error=%v", h, err)
	}
	got, err := c.Complete(ctx, "fixture-model", "fixture prompt", 12)
	if err != nil || got.Text != "answer" || got.Model != "fixture-model" || seen != 2 {
		t.Fatalf("result=%+v error=%v seen=%d", got, err, seen)
	}
}

func TestLocalNoRedirectAndOverflow(t *testing.T) {
	c, _ := NewLocalClient("http://127.0.0.1:9999", "")
	ctx := context.Background()
	seen := 0
	c.http.Transport = localHTTPFunc(func(r *http.Request) (*http.Response, error) {
		seen++
		res := localReply(r, 303, "fixture")
		res.Header.Set("Location", "http://example.invalid/dont-follow")
		return res, nil
	})
	if _, err := c.Models(ctx); err == nil || seen != 1 {
		t.Fatalf("redirect followed or accepted: %+v %d", err, seen)
	}
	for _, row := range []struct {
		code     int
		body     string
		overflow bool
	}{
		{400, `{"error":{"code":"context_length_exceeded"}}`, true},
		{413, `{"error":{"message":"Maximum context length is 4096"}}`, true},
		{400, `{"error":"context window exceeded"}`, true},
		{413, "context overflow", true},
		{413, `{"message":"Request too large"}`, false},
		{500, `{"error":{"code":"context_length_exceeded"}}`, false},
		{400, `{"error":"test-sensitive-body"}`, false},
	} {
		c.http.Transport = localHTTPFunc(func(r *http.Request) (*http.Response, error) {
			return localReply(r, row.code, row.body), nil
		})
		_, err := c.Complete(ctx, "model", "prompt", 16)
		if err == nil || errors.Is(err, ErrContextOverflow) != row.overflow || strings.Contains(err.Error(), "test-sensitive-body") {
			t.Errorf("status=%d overflow=%v got err=%v", row.code, row.overflow, err)
		}
	}
}

func TestLocalResponseAndTransportErrors(t *testing.T) {
	c, _ := NewLocalClient("http://[::1]", "")
	ctx := context.Background()
	for _, data := range []string{`{}`, `{"data":[{}]}`, "not JSON", strings.Repeat("x", maxLocalResponse+1)} {
		c.http.Transport = localHTTPFunc(func(r *http.Request) (*http.Response, error) {
			return localReply(r, 200, data), nil
		})
		if _, err := c.Models(ctx); err == nil {
			t.Fatal("invalid model list accepted")
		}
	}
	c.http.Transport = localHTTPFunc(func(r *http.Request) (*http.Response, error) {
		return localReply(r, 200, `{"choices":[{"message":{"content":null}}]}`), nil
	})
	if _, err := c.Complete(ctx, "model", "prompt", 1); err == nil {
		t.Fatal("invalid completion accepted")
	}
	if _, err := c.Complete(ctx, "model", "prompt", -1); err == nil {
		t.Fatal("invalid max_tokens accepted")
	}
	c.http.Transport = localHTTPFunc(func(r *http.Request) (*http.Response, error) {
		return nil, errors.New("some secret in transport error")
	})
	if _, err := c.Models(ctx); err == nil || strings.Contains(err.Error(), "secret") {
		t.Fatalf("transport error not filtered: %v", err)
	}
	cancelled, cancel := context.WithCancel(ctx)
	cancel()
	if _, err := c.Models(cancelled); !errors.Is(err, context.Canceled) {
		t.Fatalf("not cancelled: %v", err)
	}
}

func TestLocalLoopbackHTTP(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasPrefix(r.RemoteAddr, "127.0.0.1:") {
			t.Errorf("unexpected remote address: %q", r.RemoteAddr)
		}
		w.Header().Set("Content-Type", "application/json")
		switch r.Method + " " + r.URL.Path {
		case "GET /v1/models":
			io.WriteString(w, `{"data":[{"id":"mock"}]}`)
		case "POST /v1/chat/completions":
			io.WriteString(w, `{"model":"mock","choices":[{"message":{"content":"loopback"}}]}`)
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()

	c, err := NewLocalClient(strings.Replace(srv.URL, "127.0.0.1", "localhost", 1)+"/v1", "")
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	h, err := c.Health(ctx)
	if err != nil || !h.Healthy || len(h.Models) != 1 || h.Models[0] != "mock" {
		t.Fatalf("health: %+v %v", h, err)
	}
	got, err := c.Complete(ctx, "mock", "fixture", 8)
	if err != nil || got.Text != "loopback" || got.Model != "mock" {
		t.Fatalf("completion: %+v %v", got, err)
	}
}
