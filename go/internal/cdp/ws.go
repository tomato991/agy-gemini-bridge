// Package cdp connects only to a local, explicitly enabled DevTools endpoint.
package cdp

import (
	"bufio"
	"context"
	"crypto/rand"
	"crypto/sha1"
	"encoding/base64"
	"encoding/binary"
	"errors"
	"io"
	"net"
	"net/http"
	"strings"
	"time"
	"unicode/utf8"
)

const maxMessage = 16 << 20
const wsGUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

type socket struct {
	net.Conn
	r      *bufio.Reader
	writer chan struct{}
}

func acceptKey(key string) string {
	sum := sha1.Sum([]byte(key + wsGUID))
	return base64.StdEncoding.EncodeToString(sum[:])
}

func hasToken(h http.Header, field, want string) bool {
	for _, s := range h.Values(field) {
		for _, tok := range strings.Split(s, ",") {
			if strings.EqualFold(strings.TrimSpace(tok), want) {
				return true
			}
		}
	}
	return false
}

func dialWS(ctx context.Context, endpoint string) (*socket, error) {
	u, err := localURL(endpoint)
	if err != nil || u.Scheme != "ws" {
		return nil, errors.New("expected loopback ws:// endpoint")
	}
	var nonce [16]byte
	if _, err = rand.Read(nonce[:]); err != nil {
		return nil, err
	}
	key := base64.StdEncoding.EncodeToString(nonce[:])
	req := http.Request{Method: http.MethodGet, URL: u, Host: u.Host, Header: http.Header{
		"Connection": {"Upgrade"}, "Upgrade": {"websocket"},
		"Sec-Websocket-Key": {key}, "Sec-Websocket-Version": {"13"},
	}}
	ctx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	conn, err := new(net.Dialer).DialContext(ctx, "tcp", u.Host)
	if err != nil {
		return nil, err
	}
	stop := context.AfterFunc(ctx, func() { conn.Close() })
	defer stop()
	r := bufio.NewReader(conn)
	if err = req.Write(conn); err != nil {
		conn.Close()
		return nil, err
	}
	resp, err := http.ReadResponse(r, &req)
	if err != nil {
		conn.Close()
		return nil, err
	}
	if resp.StatusCode != 101 || !hasToken(resp.Header, "Upgrade", "websocket") ||
		!hasToken(resp.Header, "Connection", "upgrade") ||
		resp.Header.Get("Sec-WebSocket-Accept") != acceptKey(key) ||
		resp.Header.Get("Sec-WebSocket-Extensions") != "" || resp.Header.Get("Sec-WebSocket-Protocol") != "" {
		conn.Close()
		return nil, errors.New("invalid WebSocket upgrade response")
	}
	return &socket{conn, r, make(chan struct{}, 1)}, nil
}

// Serialize whole frames, including control replies from the reader.
func (s *socket) write(ctx context.Context, op byte, data []byte) error {
	n := len(data)
	if n > maxMessage || (op >= 8 && n > 125) {
		return errors.New("frame too large")
	}
	ctx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	select {
	case s.writer <- struct{}{}:
	case <-ctx.Done():
		return ctx.Err()
	}
	defer func() { <-s.writer }()
	if ctx.Err() != nil {
		return ctx.Err()
	}
	b := make([]byte, 1, n+14)
	b[0] = 0x80 | op
	switch {
	case n < 126:
		b = append(b, 0x80|byte(n))
	case n <= 65535:
		b = binary.BigEndian.AppendUint16(append(b, 0xfe), uint16(n))
	default:
		b = binary.BigEndian.AppendUint64(append(b, 0xff), uint64(n))
	}
	var key [4]byte
	if _, err := rand.Read(key[:]); err != nil {
		return err
	}
	b = append(b, key[:]...)
	for i, c := range data {
		b = append(b, c^key[i&3])
	}
	// A partially written frame cannot be retried safely.
	stop := context.AfterFunc(ctx, func() { s.Conn.Close() })
	defer stop()
	if _, err := s.Conn.Write(b); err != nil {
		s.Conn.Close()
		return err
	}
	return nil
}

var errFrame = errors.New("invalid WebSocket frame")

func (s *socket) header() (bool, byte, int, error) {
	var h [8]byte
	if _, err := io.ReadFull(s.r, h[:2]); err != nil {
		return false, 0, 0, err
	}
	fin, op, size := h[0]&128 != 0, h[0]&15, uint64(h[1])
	if h[0]&112 != 0 || size > 127 || (op >= 8 && (!fin || size > 125)) {
		return false, 0, 0, errFrame
	}
	switch size {
	case 126:
		if _, err := io.ReadFull(s.r, h[:2]); err != nil {
			return false, 0, 0, err
		}
		size = uint64(binary.BigEndian.Uint16(h[:]))
		if size < 126 {
			return false, 0, 0, errFrame
		}
	case 127:
		if _, err := io.ReadFull(s.r, h[:]); err != nil {
			return false, 0, 0, err
		}
		size = binary.BigEndian.Uint64(h[:])
		if size <= 65535 {
			return false, 0, 0, errFrame
		}
	}
	if size > maxMessage {
		return false, 0, 0, errFrame
	}
	return fin, op, int(size), nil
}

func (s *socket) read() ([]byte, error) {
	var msg []byte
	fragmented := false
	for {
		fin, op, n, err := s.header()
		if err != nil {
			return nil, err
		}
		if op >= 8 {
			p := make([]byte, n)
			if _, err = io.ReadFull(s.r, p); err != nil {
				return nil, err
			}
			switch op {
			case 8:
				if n == 1 || (n >= 2 && !utf8.Valid(p[2:])) {
					return nil, errFrame
				}
				if n >= 2 {
					code := binary.BigEndian.Uint16(p)
					if code < 1000 || code == 1004 || code == 1005 || code == 1006 ||
						(code > 1014 && code < 3000) || code >= 5000 {
						return nil, errFrame
					}
				}
				_ = s.write(context.Background(), 8, p)
				return nil, io.EOF
			case 9:
				if err = s.write(context.Background(), 10, p); err != nil {
					return nil, err
				}
			case 10:
			default:
				return nil, errFrame
			}
			continue
		}
		if op > 1 || (op == 0) != fragmented || len(msg)+n > maxMessage {
			return nil, errFrame
		}
		start := len(msg)
		msg = append(msg, make([]byte, n)...)
		if _, err = io.ReadFull(s.r, msg[start:]); err != nil {
			return nil, err
		}
		if fin {
			if !utf8.Valid(msg) {
				return nil, errFrame
			}
			return msg, nil
		}
		fragmented = true
	}
}
