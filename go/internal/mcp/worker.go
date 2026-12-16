package mcp

import (
	"context"
	"crypto/rand"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"
)

type worker struct {
	Sock string `json:"sock_path"`
}

func owned(fi os.FileInfo) bool {
	st, ok := fi.Sys().(*syscall.Stat_t)
	return ok && st.Uid == uint32(os.Getuid())
}

func loadWorker(path string) (worker, error) {
	var ep worker
	if path == "" {
		return ep, nil
	}
	info, err := os.Lstat(path)
	if os.IsNotExist(err) {
		return ep, nil
	}
	if err != nil || !info.Mode().IsRegular() || !owned(info) || info.Mode().Perm()&0022 != 0 || info.Size() > 65536 {
		return ep, errors.New("invalid active worker epoch file")
	}
	data, err := os.ReadFile(path)
	if err != nil || len(data) > 65536 || json.Unmarshal(data, &ep) != nil || !filepath.IsAbs(ep.Sock) {
		return ep, errors.New("invalid active worker epoch")
	}
	info, err = os.Lstat(ep.Sock)
	if err != nil || info.Mode()&os.ModeSocket == 0 || !owned(info) {
		return ep, errors.New("active worker socket unavailable")
	}
	return ep, nil
}

func exchange(ctx context.Context, ep worker, envelope map[string]any) (json.RawMessage, error) {
	conn, err := (&net.Dialer{Timeout: 2 * time.Second}).DialContext(ctx, "unix", ep.Sock)
	if err != nil {
		return nil, err
	}
	defer conn.Close()
	stop := context.AfterFunc(ctx, func() { _ = conn.Close() })
	defer stop()
	timeout := 300 * time.Second
	if seconds, err := strconv.ParseFloat(os.Getenv("AGY_MCP_UDS_TIMEOUT"), 64); err == nil && seconds > 0 && seconds <= 3600 {
		timeout = time.Duration(seconds * float64(time.Second))
	}
	_ = conn.SetDeadline(time.Now().Add(timeout))
	return workerWire(conn, envelope)
}

func workerWire(conn io.ReadWriter, envelope map[string]any) (json.RawMessage, error) {
	body, err := json.Marshal(envelope)
	if err != nil || len(body) > maxFrame {
		return nil, errors.New("worker envelope invalid")
	}
	var prefix [4]byte
	binary.BigEndian.PutUint32(prefix[:], uint32(len(body)))
	if err = writeAll(conn, prefix[:]); err != nil {
		return nil, err
	}
	if err = writeAll(conn, body); err != nil {
		return nil, err
	}
	if _, err = io.ReadFull(conn, prefix[:]); err != nil {
		return nil, err
	}
	n := binary.BigEndian.Uint32(prefix[:])
	if n == 0 || n > maxFrame {
		return nil, errors.New("invalid worker frame")
	}
	body = make([]byte, n)
	if _, err = io.ReadFull(conn, body); err != nil {
		return nil, err
	}
	if !json.Valid(body) {
		return nil, errors.New("invalid worker reply")
	}
	return body, nil
}

func callerContext() map[string]any {
	session := os.Getenv("ANTIGRAVITY_CONVERSATION_ID")
	if session == "" {
		var nonce [6]byte
		_, _ = rand.Read(nonce[:])
		session = hex.EncodeToString(nonce[:])
	}
	cwd, _ := os.Getwd()
	env := map[string]string{}
	for _, entry := range os.Environ() {
		key, val, _ := strings.Cut(entry, "=")
		for _, prefix := range []string{"AGY_", "XDG_", "HTTP_", "HTTPS_", "ALL_", "NO_", "http_", "https_", "all_", "no_"} {
			if strings.HasPrefix(key, prefix) {
				env[key] = val
				break
			}
		}
		if key == "HOME" || key == "ANTIGRAVITY_CONVERSATION_ID" || key == "ANTIGRAVITY_SOURCE_METADATA" {
			env[key] = val
		}
	}
	return map[string]any{"cwd": cwd, "session_id": session, "caller_agy_pid": os.Getppid(), "env": env}
}
