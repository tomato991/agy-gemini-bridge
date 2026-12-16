package mcp

import (
	"bufio"
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"
)

func TestMixedFraming(t *testing.T) {
	first := `{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25"}}`
	input := fmt.Sprintf("Content-Length: %d\r\n\r\n%s%s\n%s\n%s\n", len(first), first,
		`{"jsonrpc":"2.0","method":"notifications/initialized"}`,
		`{"jsonrpc":"2.0","id":"ping","method":"ping"}`,
		`{"jsonrpc":"2.0","id":3,"method":"tools/list"}`)
	var out bytes.Buffer
	if err := Run(strings.NewReader(input), &out, "", nil); err != nil {
		t.Fatal(err)
	}
	r := bufio.NewReader(&out)
	b, h, err := readFrame(r)
	if err != nil || !h || !bytes.Contains(b, []byte(`"protocolVersion":"2025-11-25"`)) ||
		!bytes.Contains(b, []byte(`"version":"4.0.0-alpha1"`)) {
		t.Fatalf("initialize: %s %v %v", b, h, err)
	}
	b, h, err = readFrame(r)
	if err != nil || h || string(b) != `{"id":"ping","jsonrpc":"2.0","result":{}}` {
		t.Fatalf("ping: %s %v %v", b, h, err)
	}
	b, _, err = readFrame(r)
	if err != nil {
		t.Fatal(err)
	}
	var got struct {
		Result struct {
			Tools []struct{ Name string }
		}
	}
	if err := json.Unmarshal(b, &got); err != nil {
		t.Fatal(err)
	}
	names := []string{}
	for _, tool := range got.Result.Tools {
		names = append(names, tool.Name)
	}
	if want := []string{"bridge_autopilot", "bridge_run", "bridge_jobs", "bridge_usage"}; !reflect.DeepEqual(names, want) {
		t.Fatalf("got %v, want %v", names, want)
	}
	if _, _, err := readFrame(r); err != io.EOF {
		t.Fatalf("extra response: %v", err)
	}
}

func TestStandaloneCall(t *testing.T) {
	in := `{"jsonrpc":"2.0","id":8,"method":"tools/call","params":{"name":"bridge_run","arguments":{"prompt":"test","preview":true}}}`
	var out bytes.Buffer
	called := 0
	if err := Run(strings.NewReader(in), &out, filepath.Join(t.TempDir(), "absent.json"),
		func(_ context.Context, b json.RawMessage) (any, error) {
			called++
			if !bytes.Contains(b, []byte(`"preview":true`)) {
				t.Errorf("callback: %s", b)
			}
			return map[string]bool{"preview": true}, nil
		}); err != nil {
		t.Fatal(err)
	}
	if called != 1 || !strings.Contains(out.String(), `"type":"text"`) {
		t.Fatalf("callback=%d output=%s", called, &out)
	}
}

func TestWorkerEnvelope(t *testing.T) {
	client, conn := net.Pipe() // Same frame wire as an AF_UNIX connection.
	defer client.Close()
	_ = client.SetDeadline(time.Now().Add(3 * time.Second))
	_ = conn.SetDeadline(time.Now().Add(3 * time.Second))
	input := `{"jsonrpc":"2.0","id":"worker-request","method":"tools/list"}`
	result := `{"jsonrpc":"2.0","id":"worker-request","result":{"tools":[]}}`
	server := make(chan error, 1)
	go func() {
		server <- func() error {
			defer conn.Close()
			var n uint32
			if err := binary.Read(conn, binary.BigEndian, &n); err != nil {
				return err
			}
			if n == 0 || n > 65536 {
				return fmt.Errorf("invalid envelope size: %d", n)
			}
			b := make([]byte, n)
			if _, err := io.ReadFull(conn, b); err != nil {
				return err
			}
			var envelope struct {
				Proto   int             `json:"shim_proto"`
				Ctx     map[string]any  `json:"context"`
				Request json.RawMessage `json:"rpc"`
			}
			if err := json.Unmarshal(b, &envelope); err != nil {
				return err
			}
			if envelope.Proto != 1 || envelope.Ctx["cwd"] == "" || envelope.Ctx["session_id"] == "" || string(envelope.Request) != input {
				return fmt.Errorf("unexpected worker context or request")
			}
			if err := binary.Write(conn, binary.BigEndian, uint32(len(result))); err != nil {
				return err
			}
			_, err := io.WriteString(conn, result)
			return err
		}()
	}()
	var out bytes.Buffer
	err := serve(strings.NewReader(input), &out, func() (worker, error) {
		return worker{Sock: "mock"}, nil
	}, func(_ context.Context, _ worker, envelope map[string]any) (json.RawMessage, error) {
		return workerWire(client, envelope)
	}, nil)
	if workerErr := <-server; workerErr != nil {
		t.Fatal(workerErr)
	}
	if err != nil || out.String() != result+"\n" {
		t.Fatalf("output=%q err=%v", &out, err)
	}
}

func TestMalformedRequestAndStaleWorker(t *testing.T) {
	t.Setenv("AGY_MCP_UDS_TIMEOUT", "1")
	var out bytes.Buffer
	if err := Run(strings.NewReader("bad\n"), &out, "", nil); err != nil || !strings.Contains(out.String(), "-32700") {
		t.Fatalf("parse error output=%s err=%v", &out, err)
	}
	dir := t.TempDir()
	ep := filepath.Join(dir, "active_epoch.json")
	if err := os.WriteFile(ep, []byte(fmt.Sprintf(`{"sock_path":%q}`, filepath.Join(dir, "missing"))), 0600); err != nil {
		t.Fatal(err)
	}
	out.Reset()
	const run = `{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"bridge_run","arguments":{}}}`
	if err := Run(strings.NewReader(run), &out, ep, func(context.Context, json.RawMessage) (any, error) {
		t.Error("stale worker must not silently dispatch native")
		return nil, nil
	}); err != nil || !strings.Contains(out.String(), "-32098") {
		t.Fatalf("stale worker output=%s err=%v", &out, err)
	}
}
