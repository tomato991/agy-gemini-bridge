package cdp

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

func localURL(s string) (*url.URL, error) {
	u, err := url.Parse(s)
	if err != nil || (u.Scheme != "ws" && u.Scheme != "http") || u.User != nil || u.Fragment != "" {
		return nil, errors.New("invalid CDP URL: expected ws:// or http:// on loopback")
	}
	host, port := u.Hostname(), u.Port()
	if strings.EqualFold(host, "localhost") {
		host = "127.0.0.1"
	}
	if !net.ParseIP(host).IsLoopback() {
		return nil, errors.New("CDP requires loopback")
	}
	if port == "" {
		port = "80"
	}
	n, err := strconv.ParseUint(port, 10, 16)
	if err != nil || n == 0 {
		return nil, errors.New("invalid CDP port")
	}
	u.Host = net.JoinHostPort(host, port)
	return u, nil
}

func resolve(ctx context.Context, addr string) (string, error) {
	u, err := localURL(addr)
	if err != nil {
		return "", err
	}
	if u.Scheme == "ws" {
		return u.String(), nil
	}
	u.Path, u.RawPath, u.RawQuery = "/json/version", "", ""
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, u.String(), nil)
	if err != nil {
		return "", err
	}
	hc := http.Client{
		Timeout:       2 * time.Second,
		Transport:     &http.Transport{DisableKeepAlives: true},
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
	res, err := hc.Do(req)
	if err != nil {
		return "", err
	}
	defer res.Body.Close()
	var v struct{ WebSocketDebuggerURL string }
	if res.StatusCode != 200 || json.NewDecoder(io.LimitReader(res.Body, 1<<20)).Decode(&v) != nil {
		return "", fmt.Errorf("invalid CDP version response: HTTP %d", res.StatusCode)
	}
	ws, err := localURL(v.WebSocketDebuggerURL)
	if err != nil || ws.Scheme != "ws" {
		return "", errors.New("invalid webSocketDebuggerUrl")
	}
	return ws.String(), nil
}

func discover(ctx context.Context, addr string) (string, error) {
	if addr != "" {
		return resolve(ctx, addr)
	}
	if s, err := resolve(ctx, "http://127.0.0.1:9222"); err == nil {
		return s, nil
	}
	cfg, _ := os.UserConfigDir()
	home, _ := os.UserHomeDir()
	roots := []string{cfg, filepath.Join(home, "Library", "Application Support"), filepath.Join(home, ".config")}
	for _, root := range roots {
		if !filepath.IsAbs(root) {
			continue
		}
		for _, profile := range []string{"google-chrome", "chromium", "Google/Chrome", "Chromium"} {
			b, err := os.ReadFile(filepath.Join(root, profile, "DevToolsActivePort"))
			if err != nil {
				continue
			}
			port, _, _ := strings.Cut(string(b), "\n")
			n, err := strconv.ParseUint(strings.TrimSpace(port), 10, 16)
			if err != nil || n == 0 {
				continue
			}
			if ctx.Err() != nil {
				return "", ctx.Err()
			}
			if s, err := resolve(ctx, fmt.Sprintf("http://127.0.0.1:%d", n)); err == nil {
				return s, nil
			}
		}
	}
	if ctx.Err() != nil {
		return "", ctx.Err()
	}
	return "", errors.New("no local Chrome CDP endpoint; specify --cdp-url")
}

// Browser sockets require a flattened page session. Never adopt an arbitrary tab.
func Dial(ctx context.Context, endpoint string) (*Client, error) {
	addr, err := discover(ctx, endpoint)
	if err != nil {
		return nil, err
	}
	ws, err := dialWS(ctx, addr)
	if err != nil {
		return nil, err
	}
	c := &Client{ws: ws, wait: make(map[uint64]chan response)}
	go c.read()
	u, _ := url.Parse(addr)
	if strings.HasPrefix(u.Path, "/devtools/browser/") {
		if err = c.attach(ctx); err != nil {
			c.Close()
			return nil, err
		}
	}
	return c, nil
}

// ProbeEndpoint checks the WebSocket handshake without opening a page or sending a CDP command.
func ProbeEndpoint(ctx context.Context, endpoint string) error {
	addr, err := discover(ctx, endpoint)
	if err != nil {
		return err
	}
	ws, err := dialWS(ctx, addr)
	if err != nil {
		return err
	}
	defer ws.Close()
	return ws.write(ctx, 8, []byte{3, 232})
}

func (c *Client) attach(ctx context.Context) error {
	b, err := c.Call(ctx, "Target.createTarget", map[string]string{"url": "about:blank"})
	if err != nil {
		return err
	}
	var p struct{ TargetID, SessionID string }
	if json.Unmarshal(b, &p) != nil || p.TargetID == "" {
		return errors.New("missing target ID")
	}
	c.target = p.TargetID
	b, err = c.Call(ctx, "Target.attachToTarget", map[string]any{"targetId": c.target, "flatten": true})
	if err != nil {
		return err
	}
	if json.Unmarshal(b, &p) != nil || p.SessionID == "" {
		return errors.New("missing session ID")
	}
	c.session = p.SessionID
	return nil
}

func (c *Client) Close() error {
	c.once.Do(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 500*time.Millisecond)
		defer cancel()
		if c.target != "" {
			_, _ = c.Call(ctx, "Target.closeTarget", map[string]string{"targetId": c.target})
		}
		_ = c.ws.write(ctx, 8, []byte{3, 232})
		c.ws.Close()
	})
	return nil
}
