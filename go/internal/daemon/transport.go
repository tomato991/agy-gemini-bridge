package daemon

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"path/filepath"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
)

const (
	controlTimeout  = 5 * time.Second
	maxRequestLine  = 8 << 20
	maxResponseLine = 32 << 20
)

type rpcRequest struct {
	Action string `json:"action"`
	RelayRPCRequest
}

type Server struct {
	path    string
	pool    *Pool
	ready   chan struct{}
	started atomic.Bool
}

func NewServer(cfg Config) *Server {
	return &Server{path: socketPath(cfg.SocketPath), pool: NewPool(cfg), ready: make(chan struct{})}
}

// Ready closes after the socket is bound with owner-only permissions.
func (s *Server) Ready() <-chan struct{} { return s.ready }

// Serve blocks until shutdown or context cancellation. It never unlinks an
// existing path to force a bind; another local daemon may own that socket.
func (s *Server) Serve(ctx context.Context) error {
	if !s.started.CompareAndSwap(false, true) {
		return errors.New("daemon server already started")
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	if err := ensureRuntimeDir(filepath.Dir(s.path)); err != nil {
		return err
	}
	l, err := net.ListenUnix("unix", &net.UnixAddr{Name: s.path, Net: "unix"})
	if err != nil {
		return err
	}
	l.SetUnlinkOnClose(false)
	defer l.Close()
	inode, err := os.Lstat(s.path)
	if err != nil {
		return err
	}
	if inode.Mode()&os.ModeSocket == 0 {
		return errors.New("daemon path is not a socket")
	}
	defer func() {
		if current, err := os.Lstat(s.path); err == nil && os.SameFile(inode, current) {
			_ = os.Remove(s.path)
		}
	}()
	if err := os.Chmod(s.path, 0o600); err != nil {
		return err
	}
	return s.serve(ctx, l)
}

func (s *Server) serve(ctx context.Context, l net.Listener) error {
	ctx, stop := context.WithCancel(ctx)
	stopListener := context.AfterFunc(ctx, func() { _ = l.Close() })
	var workers sync.WaitGroup
	defer func() {
		stop()
		stopListener()
		workers.Wait()
		s.pool.Close()
	}()
	close(s.ready)
	for {
		conn, err := l.Accept()
		if err != nil {
			if ctx.Err() != nil {
				return nil
			}
			return err
		}
		workers.Add(1)
		go func() {
			defer workers.Done()
			s.serveConn(ctx, conn, stop)
		}()
	}
}

// A private parent protects the bind-to-chmod interval without changing process umask.
func ensureRuntimeDir(dir string) error {
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	return verifyRuntimeDir(dir)
}

func verifyRuntimeDir(dir string) error {
	st, err := os.Lstat(dir)
	if err != nil {
		return err
	}
	if !st.IsDir() || st.Mode().Perm()&0o077 != 0 || !owned(st) {
		return errors.New("daemon socket directory must be owned by the current user and private (0700)")
	}
	return nil
}

func owned(st os.FileInfo) bool {
	owner, ok := st.Sys().(*syscall.Stat_t)
	return ok && owner.Uid == uint32(os.Getuid())
}

func checkSocket(path string) error {
	if err := verifyRuntimeDir(filepath.Dir(path)); err != nil {
		return err
	}
	st, err := os.Lstat(path)
	if err != nil {
		return err
	}
	if st.Mode()&os.ModeSocket == 0 || st.Mode().Perm() != 0o600 || !owned(st) {
		return errors.New("daemon socket must be owned by the current user and mode 0600")
	}
	return nil
}

// A read goroutine detects a dropped client and cancels its leased tab.
func (s *Server) serveConn(parent context.Context, conn net.Conn, stop func()) {
	ctx, cancel := context.WithCancel(parent)
	stopClose := context.AfterFunc(ctx, func() { _ = conn.Close() })
	reqs := make(chan rpcRequest)
	readDone := make(chan struct{})
	go func() {
		defer close(readDone)
		defer cancel()
		scan := scanner(conn, maxRequestLine)
		for scan.Scan() {
			var req rpcRequest
			if json.Unmarshal(scan.Bytes(), &req) != nil {
				req = rpcRequest{}
			}
			select {
			case reqs <- req:
			case <-ctx.Done():
				return
			}
		}
	}()
	defer func() {
		cancel()
		stopClose()
		_ = conn.Close()
		<-readDone
	}()
	enc := json.NewEncoder(conn)
	for {
		select {
		case <-ctx.Done():
			return
		case req := <-reqs:
			result := s.handle(ctx, req)
			_ = conn.SetWriteDeadline(time.Now().Add(controlTimeout))
			err := enc.Encode(result)
			if req.Action == "shutdown" {
				stop()
				return
			}
			if err != nil {
				return
			}
		}
	}
}

func (s *Server) handle(ctx context.Context, req rpcRequest) any {
	switch req.Action {
	case "status":
		return s.pool.Status()
	case "relay":
		return s.pool.Relay(ctx, req.RelayRPCRequest)
	case "reset":
		ctx, cancel := context.WithTimeout(ctx, controlTimeout)
		defer cancel()
		if err := s.pool.reset(ctx, false); err != nil {
			return problem("", "RESET_FAILED", err)
		}
		return RelayResponse{OK: true}
	case "shutdown":
		return RelayResponse{OK: true}
	default:
		return problem("", "INVALID_REQUEST", errors.New("invalid daemon action"))
	}
}

func scanner(r io.Reader, max int) *bufio.Scanner {
	s := bufio.NewScanner(r)
	s.Buffer(make([]byte, 4096), max)
	return s
}

type Client struct{ SocketPath string }

func (c Client) Status(ctx context.Context) (reply StatusResponse, err error) {
	err = c.call(ctx, rpcRequest{Action: "status"}, &reply)
	return
}

func (c Client) Relay(ctx context.Context, req RelayRPCRequest) (reply RelayResponse, err error) {
	err = c.call(ctx, rpcRequest{Action: "relay", RelayRPCRequest: req}, &reply)
	return
}

func (c Client) Reset(ctx context.Context) error { return c.control(ctx, "reset") }
func (c Client) Stop(ctx context.Context) error  { return c.control(ctx, "shutdown") }

func (c Client) control(ctx context.Context, action string) error {
	var reply RelayResponse
	if err := c.call(ctx, rpcRequest{Action: action}, &reply); err != nil {
		return err
	}
	if !reply.OK {
		return fmt.Errorf("%s: %s", reply.ErrorCode, reply.Error)
	}
	return nil
}

func (c Client) call(ctx context.Context, req rpcRequest, reply any) (err error) {
	budget := controlTimeout
	if req.Action == "relay" {
		if d, e := req.timeout(); e == nil {
			budget += d
		}
	}
	ctx, cancel := context.WithTimeout(ctx, budget)
	defer cancel()
	path := socketPath(c.SocketPath)
	if err := checkSocket(path); err != nil {
		return err
	}
	conn, err := (&net.Dialer{}).DialContext(ctx, "unix", path)
	if err != nil {
		return err
	}
	return exchange(ctx, conn, req, reply)
}

func exchange(ctx context.Context, conn net.Conn, req rpcRequest, reply any) (err error) {
	defer conn.Close()
	deadline, hasDeadline := ctx.Deadline()
	if hasDeadline {
		_ = conn.SetDeadline(deadline)
	}
	stop := context.AfterFunc(ctx, func() { _ = conn.Close() })
	defer stop()
	defer func() {
		if err != nil {
			if ctx.Err() != nil {
				err = ctx.Err()
			} else if hasDeadline && !time.Now().Before(deadline) {
				err = context.DeadlineExceeded
			}
		}
	}()
	if err := json.NewEncoder(conn).Encode(req); err != nil {
		return err
	}
	scan := scanner(conn, maxResponseLine)
	if !scan.Scan() {
		if err := scan.Err(); err != nil {
			return err
		}
		return io.ErrUnexpectedEOF
	}
	return json.Unmarshal(scan.Bytes(), reply)
}
