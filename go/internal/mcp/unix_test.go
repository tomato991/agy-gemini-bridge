//go:build !windows

package mcp

import (
	"bytes"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"
)

func TestUnixWorkerMock(t *testing.T) {
	dir, err := os.MkdirTemp("/tmp", "ab-uds-")
	if err != nil {
		t.Fatal(err)
	}
	defer os.RemoveAll(dir)
	path := filepath.Join(dir, "m.sock")
	l, err := net.ListenUnix("unix", &net.UnixAddr{Name: path, Net: "unix"})
	if errors.Is(err, syscall.EPERM) || errors.Is(err, syscall.EAFNOSUPPORT) || errors.Is(err, syscall.EACCES) {
		t.Skipf("AF_UNIX unavailable; TestWorkerEnvelope covers the same frame wire: %v", err)
	}
	if err != nil {
		t.Fatal(err)
	}
	defer l.Close()
	_ = l.SetDeadline(time.Now().Add(3 * time.Second))
	ep := filepath.Join(dir, "epoch.json")
	cfg, _ := json.Marshal(worker{Sock: path})
	if err := os.WriteFile(ep, cfg, 0600); err != nil {
		t.Fatal(err)
	}
	exchangeResult := make(chan error, 1)
	go func() {
		exchangeResult <- func() error {
			conn, err := l.AcceptUnix()
			if err != nil {
				return err
			}
			defer conn.Close()
			_ = conn.SetDeadline(time.Now().Add(3 * time.Second))
			var n uint32
			if err := binary.Read(conn, binary.BigEndian, &n); err != nil || n > 65536 {
				return fmt.Errorf("invalid frame: %d: %v", n, err)
			}
			body := make([]byte, n)
			if _, err := io.ReadFull(conn, body); err != nil {
				return err
			}
			if !bytes.Contains(body, []byte(`"shim_proto":1`)) {
				return errors.New("missing worker protocol")
			}
			out := []byte(`{"jsonrpc":"2.0","id":3,"result":{"tools":[]}}`)
			if err := binary.Write(conn, binary.BigEndian, uint32(len(out))); err != nil {
				return err
			}
			_, err = conn.Write(out)
			return err
		}()
	}()
	t.Setenv("AGY_MCP_UDS_TIMEOUT", "3")
	var out bytes.Buffer
	err = Run(strings.NewReader(`{"jsonrpc":"2.0","id":3,"method":"tools/list"}`), &out, ep, nil)
	if workerErr := <-exchangeResult; workerErr != nil {
		t.Fatal(workerErr)
	}
	if err != nil || !strings.Contains(out.String(), `"tools":[]`) {
		t.Fatalf("output=%s, err=%v", &out, err)
	}
}
