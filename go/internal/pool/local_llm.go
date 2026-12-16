package pool

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"
)

var ErrContextOverflow = errors.New("local llm context overflow")
var ErrNonLoopback = errors.New("local llm endpoint must be loopback")

// ContextOverflow is the sentinel used by the route planner for a smaller prompt.
var ContextOverflow = ErrContextOverflow

const maxLocalResponse = 8 << 20

// LocalClient is an OpenAI-compatible HTTP client pinned to a literal loopback
// address. localhost maps to IPv4 first, then IPv6 without a resolver.
type LocalClient struct {
	base  string
	token string
	http  *http.Client
}

func localEndpoint(endpoint string) (u *url.URL, address string, port string, err error) {
	bad := ErrNonLoopback
	if !strings.HasPrefix(endpoint, "http://") || strings.ContainsAny(endpoint, "?#\\") {
		return nil, "", "", bad
	}
	u, err = url.Parse(endpoint)
	if err != nil || u.Opaque != "" || u.User != nil || u.RawPath != "" || u.Host == "" {
		return nil, "", "", bad
	}
	if u.Path != "" && u.Path != "/" && u.Path != "/v1" && u.Path != "/v1/" {
		return nil, "", "", bad
	}
	host, port := u.Hostname(), u.Port()
	switch host {
	case "localhost", "127.0.0.1":
		address = host
	case "::1":
		address = host
		host = "[::1]"
	default:
		return nil, "", "", bad
	}
	if port == "" {
		if u.Host != host {
			return nil, "", "", bad
		}
		port = "80"
	} else if n, e := strconv.ParseUint(port, 10, 16); e != nil || n == 0 || u.Host != host+":"+port {
		return nil, "", "", bad
	}
	return u, address, port, nil
}

// ValidateLoopbackURL accepts only fixed loopback HTTP host syntax.
func ValidateLoopbackURL(raw string) (*url.URL, error) {
	u, _, _, err := localEndpoint(raw)
	return u, err
}

func NewLocalClient(endpoint, token string) (*LocalClient, error) {
	u, address, port, err := localEndpoint(endpoint)
	if err != nil {
		return nil, err
	}
	if strings.IndexFunc(token, func(r rune) bool { return r < 33 || r > 126 }) >= 0 {
		return nil, errors.New("invalid local model credential format")
	}
	dialer := &net.Dialer{Timeout: 3 * time.Second}
	transport := &http.Transport{
		MaxIdleConns: 2, MaxIdleConnsPerHost: 2, IdleConnTimeout: 30 * time.Second,
		MaxResponseHeaderBytes: 32 << 10,
		DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			if address == "localhost" {
				conn, err := dialer.DialContext(ctx, "tcp4", net.JoinHostPort("127.0.0.1", port))
				if err == nil {
					return conn, nil
				}
				return dialer.DialContext(ctx, "tcp6", net.JoinHostPort("::1", port))
			}
			if address == "::1" {
				return dialer.DialContext(ctx, "tcp6", net.JoinHostPort(address, port))
			}
			return dialer.DialContext(ctx, "tcp4", net.JoinHostPort(address, port))
		},
	}
	return &LocalClient{
		base: "http://" + u.Host + "/v1", token: token,
		http: &http.Client{
			Transport: transport, Timeout: 3 * time.Minute,
			CheckRedirect: func(_ *http.Request, _ []*http.Request) error { return http.ErrUseLastResponse },
		},
	}, nil
}

// CloseIdleConnections releases this client's unused loopback transport sockets.
func (c *LocalClient) CloseIdleConnections() { c.http.CloseIdleConnections() }

func (c *LocalClient) call(ctx context.Context, method, path string, data []byte) ([]byte, error) {
	req, err := http.NewRequestWithContext(ctx, method, c.base+path, bytes.NewReader(data))
	if err != nil {
		return nil, errors.New("invalid local model request")
	}
	req.Header.Set("Accept", "application/json")
	if method == http.MethodPost {
		req.Header.Set("Content-Type", "application/json")
	}
	if c.token != "" {
		req.Header.Set("Authorization", "Bearer "+c.token)
	}
	resp, err := c.http.Do(req)
	if err != nil {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return nil, errors.New("local model HTTP request failed")
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(io.LimitReader(resp.Body, maxLocalResponse+1))
	if err != nil {
		return nil, errors.New("local model response read failed")
	}
	if len(body) > maxLocalResponse {
		return nil, errors.New("local model response too large")
	}
	if resp.StatusCode == 400 || resp.StatusCode == 413 {
		if overflowMarker(body) {
			return nil, ErrContextOverflow
		}
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return nil, fmt.Errorf("local model HTTP status %d", resp.StatusCode)
	}
	return body, nil
}

func overflowMarker(body []byte) bool {
	type marker struct{ Code, Type, Message string }
	var obj struct {
		marker
		Error json.RawMessage
	}
	var fields string
	if err := json.Unmarshal(body, &obj); err != nil {
		fields = string(body)
	} else {
		fields = obj.Code + " " + obj.Type + " " + obj.Message
		var nested marker
		var msg string
		if json.Unmarshal(obj.Error, &nested) == nil {
			fields += " " + nested.Code + " " + nested.Type + " " + nested.Message
		} else if json.Unmarshal(obj.Error, &msg) == nil {
			fields += " " + msg
		}
	}
	fields = strings.ToLower(fields)
	for _, token := range []string{"exceed_context_size", "context_length_exceeded", "maximum context", "too many tokens", "context size", "n_ctx",
		"context window exceeded", "exceeds the context", "context overflow",
		"context size exceeded", "exceeds context length", "exceed the available context",
		"exceeds the model context", "input is longer than the model's context"} {
		if strings.Contains(fields, token) {
			return true
		}
	}
	return false
}

func (c *LocalClient) Models(ctx context.Context) ([]string, error) {
	body, err := c.call(ctx, http.MethodGet, "/models", nil)
	if err != nil {
		return nil, err
	}
	var reply struct {
		Data []struct{ ID string }
	}
	if json.Unmarshal(body, &reply) != nil || reply.Data == nil {
		return nil, errors.New("invalid local model listing")
	}
	ids := make([]string, 0, len(reply.Data))
	for _, item := range reply.Data {
		if strings.TrimSpace(item.ID) == "" {
			return nil, errors.New("invalid local model ID")
		}
		ids = append(ids, item.ID)
	}
	return ids, nil
}

type LocalHealth struct {
	Healthy   bool     `json:"healthy"`
	Models    []string `json:"models"`
	LatencyMS float64  `json:"latency_ms"`
}

func (c *LocalClient) Health(ctx context.Context) (LocalHealth, error) {
	start := time.Now()
	models, err := c.Models(ctx)
	return LocalHealth{Healthy: err == nil && len(models) > 0, Models: models, LatencyMS: float64(time.Since(start)) / float64(time.Millisecond)}, err
}

type LocalResponse struct {
	Text      string  `json:"text"`
	Model     string  `json:"model"`
	LatencyMS float64 `json:"latency_ms"`
}

func (c *LocalClient) Complete(ctx context.Context, model, prompt string, maxTokens int) (LocalResponse, error) {
	start := time.Now()
	if strings.TrimSpace(model) == "" || strings.TrimSpace(prompt) == "" || maxTokens < 0 {
		return LocalResponse{}, errors.New("local completion requires a model, prompt and nonnegative token budget")
	}
	req := struct {
		Model     string              `json:"model"`
		Messages  []map[string]string `json:"messages"`
		Stream    bool                `json:"stream"`
		MaxTokens int                 `json:"max_tokens,omitempty"`
	}{Model: model, Messages: []map[string]string{{"role": "user", "content": prompt}}, MaxTokens: maxTokens}
	data, err := json.Marshal(req)
	if err != nil {
		return LocalResponse{}, errors.New("invalid local completion request")
	}
	body, err := c.call(ctx, http.MethodPost, "/chat/completions", data)
	if err != nil {
		return LocalResponse{}, err
	}
	var reply struct {
		Model   string
		Choices []struct{ Message struct{ Content *string } }
	}
	if json.Unmarshal(body, &reply) != nil || len(reply.Choices) == 0 || reply.Choices[0].Message.Content == nil {
		return LocalResponse{}, errors.New("invalid local completion result")
	}
	if reply.Model == "" {
		reply.Model = model
	}
	return LocalResponse{Text: *reply.Choices[0].Message.Content, Model: reply.Model, LatencyMS: float64(time.Since(start)) / float64(time.Millisecond)}, nil
}
