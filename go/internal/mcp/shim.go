// Package mcp implements the Phase 1 stdio bridge and Python worker protocol.
package mcp

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"strconv"
	"strings"
	"sync"
)

const maxFrame = 16 * 1024 * 1024

type request struct {
	JSONRPC string          `json:"jsonrpc"`
	ID      json.RawMessage `json:"id"`
	Method  string          `json:"method"`
	Params  json.RawMessage `json:"params"`
}

type writer struct {
	mu sync.Mutex
	w  io.Writer
}

func (w *writer) send(body []byte, header bool) error {
	w.mu.Lock()
	defer w.mu.Unlock()
	if header {
		if _, err := fmt.Fprintf(w.w, "Content-Length: %d\r\n\r\n", len(body)); err != nil {
			return err
		}
		return writeAll(w.w, body)
	}
	return writeAll(w.w, append(body, '\n'))
}

func writeAll(w io.Writer, b []byte) error {
	n, err := w.Write(b)
	if err == nil && n != len(b) {
		return io.ErrShortWrite
	}
	return err
}

func readLine(r *bufio.Reader, limit int) ([]byte, error) {
	var line []byte
	for {
		part, err := r.ReadSlice('\n')
		if len(line)+len(part) > limit {
			return nil, errors.New("frame line too long")
		}
		line = append(line, part...)
		switch {
		case err == nil || errors.Is(err, io.EOF) && len(line) > 0:
			return bytes.TrimSpace(line), nil
		case !errors.Is(err, bufio.ErrBufferFull):
			return nil, err
		}
	}
}

func readFrame(r *bufio.Reader) ([]byte, bool, error) {
	var line []byte
	for len(line) == 0 {
		var err error
		if line, err = readLine(r, maxFrame); err != nil {
			return nil, false, err
		}
	}
	key, val, ok := strings.Cut(string(line), ":")
	if !ok || !strings.EqualFold(strings.TrimSpace(key), "Content-Length") {
		return line, false, nil
	}
	n, err := strconv.ParseUint(strings.TrimSpace(val), 10, 32)
	if err != nil || n > maxFrame || n == 0 {
		return nil, true, errors.New("invalid Content-Length")
	}
	for i := 0; i < 32; i++ {
		h, err := readLine(r, 8192)
		if err != nil {
			return nil, true, io.ErrUnexpectedEOF
		}
		if len(h) == 0 {
			b := make([]byte, int(n))
			_, err = io.ReadFull(r, b)
			if errors.Is(err, io.EOF) {
				err = io.ErrUnexpectedEOF
			}
			return b, true, err
		}
		k, _, found := strings.Cut(string(h), ":")
		if !found || strings.EqualFold(strings.TrimSpace(k), "Content-Length") {
			return nil, true, errors.New("invalid frame header")
		}
	}
	return nil, true, errors.New("too many frame headers")
}

func response(id json.RawMessage, result any, code int, message string) []byte {
	if len(id) == 0 {
		id = json.RawMessage("null")
	}
	out := map[string]any{"jsonrpc": "2.0", "id": id}
	if code != 0 {
		out["error"] = map[string]any{"code": code, "message": message}
	} else {
		out["result"] = result
	}
	b, err := json.Marshal(out)
	if err != nil {
		return response(id, nil, -32603, "Invalid tool result")
	}
	return b
}

func native(ctx context.Context, req request, run func(context.Context, json.RawMessage) (any, error)) []byte {
	if req.Method == "tools/list" {
		tools := []map[string]any{}
		for _, name := range []string{"autopilot", "run", "jobs", "usage"} {
			p := map[string]any{}
			if name == "run" {
				p = map[string]any{
					"prompt":        map[string]string{"type": "string"},
					"instructions":  map[string]string{"type": "string"},
					"tool_mode":     map[string]string{"type": "string"},
					"skill":         map[string]string{"type": "string"},
					"model":         map[string]string{"type": "string"},
					"thinking":      map[string]string{"type": "string"},
					"cdp_url":       map[string]string{"type": "string"},
					"timeout":       map[string]string{"type": "integer"},
					"preview":       map[string]string{"type": "boolean"},
					"native_cdp":    map[string]string{"type": "boolean"},
					"local_llm":     map[string]string{"type": "boolean"},
					"local_url":     map[string]string{"type": "string"},
					"daemon_socket": map[string]string{"type": "string"},
					"priority":      map[string]string{"type": "string"},
					"cache":         map[string]string{"type": "boolean"},
				}
			}
			tools = append(tools, map[string]any{"name": name, "inputSchema": map[string]any{"type": "object", "properties": p}})
		}
		return response(req.ID, map[string]any{"tools": tools}, 0, "")
	}
	if req.Method != "tools/call" {
		return response(req.ID, nil, -32601, "Method not found")
	}
	var p struct {
		Name string          `json:"name"`
		Args json.RawMessage `json:"arguments"`
	}
	if json.Unmarshal(req.Params, &p) != nil || p.Name == "" {
		return response(req.ID, nil, -32602, "Invalid tool call")
	}
	if (p.Name != "run" && p.Name != "bridge_run") || run == nil {
		return response(req.ID, nil, -32000, "Tool requires a configured worker")
	}
	result, err := run(ctx, p.Args)
	if err != nil {
		return response(req.ID, nil, -32000, "bridge_run failed")
	}
	b, err := json.Marshal(result)
	if err != nil {
		return response(req.ID, nil, -32603, "Invalid tool result")
	}
	return response(req.ID, map[string]any{"content": []map[string]string{{"type": "text", "text": string(b)}}}, 0, "")
}

// Run serves both stdio encodings and never resubmits an ambiguous worker call.
func Run(in io.Reader, out io.Writer, epochPath string, run func(context.Context, json.RawMessage) (any, error)) error {
	return serve(in, out, func() (worker, error) { return loadWorker(epochPath) }, exchange, run)
}

func serve(in io.Reader, out io.Writer, resolve func() (worker, error),
	call func(context.Context, worker, map[string]any) (json.RawMessage, error),
	run func(context.Context, json.RawMessage) (any, error)) error {
	r, w := bufio.NewReader(in), &writer{w: out}
	caller := callerContext()
	for {
		body, header, err := readFrame(r)
		if errors.Is(err, io.EOF) {
			return nil
		}
		if err != nil {
			_ = w.send(response(nil, nil, -32700, "Parse error"), header)
			return err
		}
		var req request
		var reply []byte
		switch {
		case !json.Valid(body):
			reply = response(nil, nil, -32700, "Parse error")
		case json.Unmarshal(body, &req) != nil || req.JSONRPC != "2.0" || req.Method == "":
			reply = response(nil, nil, -32600, "Invalid request")
		case req.Method == "initialize" && len(req.ID) != 0:
			var p struct {
				Version string `json:"protocolVersion"`
			}
			_ = json.Unmarshal(req.Params, &p)
			switch p.Version {
			case "2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25":
			default:
				p.Version = "2024-11-05"
			}
			reply = response(req.ID, map[string]any{"protocolVersion": p.Version, "capabilities": map[string]any{"tools": map[string]any{}},
				"serverInfo": map[string]string{"name": "agy-gemini-bridge", "version": "4.0.0-alpha2"}}, 0, "")
		case req.Method == "ping" && len(req.ID) != 0:
			reply = response(req.ID, map[string]any{}, 0, "")
		case len(req.ID) == 0:
			continue
		default:
			ctx := context.Background()
			ep, err := resolve()
			switch {
			case err != nil:
				reply = response(req.ID, nil, -32098, "Active worker unavailable; check bridge_jobs before retry")
			case ep.Sock == "":
				reply = native(ctx, req, run)
			default:
				reply, err = call(ctx, ep, map[string]any{"shim_proto": 1, "context": caller, "rpc": json.RawMessage(body)})
				if err != nil {
					reply = response(req.ID, nil, -32098, "MCP_WORKER_EOF: check bridge_jobs before retry")
				}
			}
		}
		if err := w.send(reply, header); err != nil {
			return err
		}
	}
}
