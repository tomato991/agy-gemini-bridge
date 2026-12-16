package pool

import (
	"container/list"
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"strings"
	"sync"
	"time"
)

const (
	defaultMaxEntries = 256
	defaultCacheTTL   = 15 * time.Minute
)

type CacheStats struct {
	Hits     uint64 `json:"hits"`
	Misses   uint64 `json:"misses"`
	Bypasses uint64 `json:"bypasses"`
	Size     int    `json:"size"`
}

// Cache is an in-memory, bounded cache. The oldest write is evicted first,
// and reads do not extend its TTL. Its zero value uses the default settings.
type Cache struct {
	mu sync.Mutex

	entries map[string]*list.Element
	order   list.List
	stats   CacheStats

	maxEntries int
	ttl        time.Duration
	clock      func() time.Time
}

type cacheEntry struct {
	key, value string
	expires    time.Time
}

// NewCache uses defaults for nonpositive capacity or TTL. An optional clock
// enables deterministic tests; it is read while holding the cache lock.
func NewCache(maxEntries int, ttl time.Duration, now ...func() time.Time) *Cache {
	c := &Cache{maxEntries: maxEntries, ttl: ttl}
	if len(now) > 0 {
		c.clock = now[0]
	}
	return c
}

// CacheKey hashes the exact bytes, with lengths to separate the four fields.
func CacheKey(prompt, model, thinking, filesHash string) string {
	h := sha256.New()
	var size [8]byte
	for _, s := range [...]string{prompt, model, thinking, filesHash} {
		binary.BigEndian.PutUint64(size[:], uint64(len(s)))
		h.Write(size[:])
		h.Write([]byte(s))
	}
	return hex.EncodeToString(h.Sum(nil))
}

func Bypass(toolMode, skill string) bool {
	return strings.TrimSpace(toolMode) != "" || strings.TrimSpace(skill) != ""
}

func (c *Cache) Get(key, toolMode, skill string) (string, bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if Bypass(toolMode, skill) {
		c.stats.Bypasses++
		return "", false
	}
	if e := c.entries[key]; e != nil {
		entry := e.Value.(cacheEntry)
		if entry.expires.After(nowAt(c.clock)) {
			c.stats.Hits++
			return entry.value, true
		}
		c.remove(e)
	}
	c.stats.Misses++
	return "", false
}

func (c *Cache) Put(key, value, toolMode, skill string) {
	if Bypass(toolMode, skill) {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.entries == nil {
		c.entries = make(map[string]*list.Element)
		if c.maxEntries <= 0 {
			c.maxEntries = defaultMaxEntries
		}
		if c.ttl <= 0 {
			c.ttl = defaultCacheTTL
		}
	}
	now := nowAt(c.clock)
	entry := cacheEntry{key: key, value: value, expires: now.Add(c.ttl)}
	if old := c.entries[key]; old != nil {
		old.Value = entry
		c.order.MoveToBack(old)
		return
	}
	if len(c.entries) >= c.maxEntries {
		c.removeExpired(now)
		if len(c.entries) >= c.maxEntries {
			c.remove(c.order.Front())
		}
	}
	c.entries[key] = c.order.PushBack(entry)
}

// Stats counts lookups by outcome. Writes (including bypassed writes) do not
// change the counters. Size is the number of currently unexpired entries.
func (c *Cache) Stats() CacheStats {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.removeExpired(nowAt(c.clock))
	s := c.stats
	s.Size = len(c.entries)
	return s
}

func (c *Cache) removeExpired(now time.Time) {
	for e := c.order.Front(); e != nil; {
		next := e.Next()
		if !e.Value.(cacheEntry).expires.After(now) {
			c.remove(e)
		}
		e = next
	}
}

func (c *Cache) remove(e *list.Element) {
	delete(c.entries, e.Value.(cacheEntry).key)
	c.order.Remove(e)
}
