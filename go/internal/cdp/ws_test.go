package cdp

import (
	"bufio"
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func serverFrame(op byte, b []byte) []byte {
	h := []byte{op}
	switch {
	case len(b) <= 125:
		h = append(h, byte(len(b)))
	case len(b) <= 65535:
		h = binary.BigEndian.AppendUint16(append(h, 126), uint16(len(b)))
	default:
		h = binary.BigEndian.AppendUint64(append(h, 127), uint64(len(b)))
	}
	return append(h, b...)
}

func fromClient(r io.Reader) (byte, []byte, error) {
	var h [2]byte
	if _, err := io.ReadFull(r, h[:]); err != nil {
		return 0, nil, err
	}
	if h[0]&240 != 128 || h[1]&128 == 0 {
		return 0, nil, errors.New("missing FIN or mask")
	}
	n := uint64(h[1] & 127)
	if n == 126 {
		var size uint16
		if err := binary.Read(r, binary.BigEndian, &size); err != nil {
			return 0, nil, err
		}
		n = uint64(size)
	} else if n == 127 {
		if err := binary.Read(r, binary.BigEndian, &n); err != nil {
			return 0, nil, err
		}
	}
	if n > maxMessage {
		return 0, nil, errors.New("frame too large")
	}
	b := make([]byte, n+4)
	if _, err := io.ReadFull(r, b); err != nil {
		return 0, nil, err
	}
	for i := range b[4:] {
		b[i+4] ^= b[i&3]
	}
	return h[0] & 15, b[4:], nil
}

func pipe(t *testing.T) (*socket, net.Conn) {
	t.Helper()
	c, p := net.Pipe()
	t.Cleanup(func() { c.Close(); p.Close() })
	c.SetDeadline(time.Now().Add(5 * time.Second))
	return &socket{c, bufio.NewReader(c), make(chan struct{}, 1)}, p
}

func TestFraming(t *testing.T) {
	s, p := pipe(t)
	for _, size := range []int{0, 1, 125, 126, 65535, 65536, 100000} {
		b := bytes.Repeat([]byte("x"), size)
		done := make(chan error, 1)
		go func() { done <- s.write(context.Background(), 1, b) }()
		op, got, err := fromClient(p)
		if err != nil || op != 1 || !bytes.Equal(got, b) || <-done != nil {
			t.Fatalf("masked %d: %v", size, err)
		}
		go p.Write(serverFrame(129, b))
		if got, err = s.read(); err != nil || !bytes.Equal(got, b) {
			t.Fatalf("unmasked %d: %v", size, err)
		}
	}
}

func TestControlAndFragments(t *testing.T) {
	s, p := pipe(t)
	done := make(chan error, 1)
	go func() {
		p.Write([]byte{1, 2, 'a', 0xc2, 137, 1, 'p'})
		op, b, err := fromClient(p)
		if err != nil || op != 10 || string(b) != "p" {
			done <- errors.New("bad pong")
			p.Close()
			return
		}
		p.Write([]byte{138, 0, 128, 1, 0xa9, 136, 2, 3, 232})
		op, b, err = fromClient(p)
		if err != nil || op != 8 || !bytes.Equal(b, []byte{3, 232}) {
			done <- errors.New("bad close")
			return
		}
		done <- nil
	}()
	if b, err := s.read(); err != nil || string(b) != "a\xc2\xa9" {
		t.Fatal(string(b), err)
	}
	if _, err := s.read(); !errors.Is(err, io.EOF) {
		t.Fatal(err)
	}
	if err := <-done; err != nil {
		t.Fatal(err)
	}
}

func TestRejectMalformedFrames(t *testing.T) {
	for _, b := range [][]byte{
		{128, 0}, {129, 128}, {137, 126}, {9, 0}, {129, 126, 0, 1}, {193, 0},
		{129, 127, 0, 0, 0, 0, 2, 0, 0, 0}, {1, 0, 129, 0}, {129, 1, 255}, {136, 1, 1}, {136, 2, 3, 237},
	} {
		s := &socket{r: bufio.NewReader(bytes.NewReader(b))}
		if _, err := s.read(); !errors.Is(err, errFrame) {
			t.Fatalf("%x: %v", b, err)
		}
	}
}

type cmd struct {
	ID                int
	Method, SessionID string
	Params            struct{ Expression, URL string }
}

func reply(c net.Conn, id int, result any) {
	b, _ := json.Marshal(map[string]any{"id": id, "result": result})
	c.Write(serverFrame(129, b))
}

func mock(t *testing.T, path string, handle func(net.Conn, cmd)) string {
	t.Helper()
	if acceptKey("dGhlIHNhbXBsZSBub25jZQ==") != "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=" {
		t.Fatal("RFC key")
	}
	done := make(chan struct{})
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/json/version" {
			fmt.Fprintf(w, `{"webSocketDebuggerUrl":"ws://%s%s"}`, r.Host, path)
			return
		}
		defer close(done)
		if r.URL.Path != path || r.Header.Get("Sec-WebSocket-Version") != "13" {
			t.Error("bad handshake")
			return
		}
		c, rw, err := w.(http.Hijacker).Hijack()
		if err != nil {
			t.Error(err)
			return
		}
		defer c.Close()
		c.SetDeadline(time.Now().Add(10 * time.Second))
		key := acceptKey(r.Header.Get("Sec-WebSocket-Key"))
		fmt.Fprintf(c, "HTTP/1.1 101 Switching Protocols\r\nConnection: keep-alive, Upgrade\r\nUpgrade: websocket\r\nSec-WebSocket-Accept: %s\r\n\r\n", key)
		for {
			op, b, err := fromClient(rw.Reader)
			if err != nil || op == 8 {
				return
			}
			var q cmd
			if op != 1 || json.Unmarshal(b, &q) != nil {
				t.Error("bad client message")
				return
			}
			handle(c, q)
		}
	}))
	t.Cleanup(func() {
		srv.Close()
		select {
		case <-done:
		case <-time.After(2 * time.Second):
			t.Error("socket still open")
		}
	})
	return srv.URL
}

func TestConcurrentEvaluate(t *testing.T) {
	var first *cmd
	addr := mock(t, "/devtools/page/1", func(c net.Conn, q cmd) {
		if q.Params.Expression == "ignore" {
			return
		}
		if first == nil {
			first = &q
			return
		}
		c.Write(serverFrame(129, []byte(`{"method":"Page.loadEventFired"}`)))
		for _, v := range []cmd{q, *first} {
			reply(c, v.ID, map[string]any{"result": map[string]string{"value": v.Params.Expression}})
		}
		first = nil
	})
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	c, err := Dial(ctx, addr)
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	short, stop := context.WithTimeout(ctx, 20*time.Millisecond)
	defer stop()
	if _, err := c.Evaluate(short, "ignore"); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatal(err)
	}
	var wg sync.WaitGroup
	for i := 0; i < 20; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			s := fmt.Sprint(i)
			b, err := c.Evaluate(ctx, s)
			if string(b) != fmt.Sprintf("%q", s) || err != nil {
				t.Error(s, string(b), err)
			}
		}()
	}
	wg.Wait()
}

func TestRelayGemini(t *testing.T) {
	for _, mode := range []string{"task", "unknown", "deep_research", "canvas", "none_skill"} {
		t.Run(mode, func(t *testing.T) {
			blocked := mode == "task" || mode == "unknown"
			var sent, polls, drConfirms, skillCalls atomic.Int32
			addr := mock(t, "/devtools/browser/111", func(c net.Conn, q cmd) {
				switch q.Method {
				case "Target.createTarget":
					reply(c, q.ID, map[string]string{"targetId": "test"})
					return
				case "Target.attachToTarget":
					reply(c, q.ID, map[string]string{"sessionId": "session"})
					return
				case "Target.closeTarget":
					reply(c, q.ID, map[string]bool{"success": true})
					return
				}
				if q.SessionID != "session" {
					t.Error("missing sessionId")
				}
				if q.Method == "Page.navigate" && q.Params.URL == "https://gemini.google.com/app" {
					reply(c, q.ID, struct{}{})
					return
				}
				expr := q.Params.Expression
				var v any = true
				switch {
				case strings.Contains(expr, "return d.probeSurfaceGuard()"):
					surf := "chat"
					if blocked {
						surf = mode
					} else if mode == "none_skill" {
						surf = "none"
					}
					v = map[string]string{"active_surface": surf}
				case blocked && strings.Contains(expr, "d."):
					t.Error("unsafe action")
				case strings.Contains(expr, "d.selectSkillSlash"):
					if mode == "none_skill" {
						if !strings.Contains(expr, `"append":true`) || !strings.Contains(expr, `skillName:arg.skill`) {
							t.Errorf("expected append:true and skillName in expr: %s", expr)
						}
						skillCalls.Add(1)
					}
					v = true
				case strings.Contains(expr, "d.send()"):
					sent.Add(1)
					v = 2
				case strings.Contains(expr, "d.confirmResearchPlan"):
					v = drConfirms.Add(1) == 1
				case strings.Contains(expr, "d.settleCheck("):
					polls.Add(1)
					v = map[string]any{"sig": "ready", "count": 3, "stopActive": polls.Load() == 1}
				case strings.Contains(expr, "d.extractMarkdown"):
					v = "answer"
				case strings.Contains(expr, "d.extractCitedSources"):
					v = []string{"source"}
				case strings.Contains(expr, "d.extractCanvasArtifact"):
					v = map[string]string{"body": "artifact"}
				}
				reply(c, q.ID, map[string]any{"result": map[string]any{"value": v}})
			})
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			c, err := Dial(ctx, addr)
			if err != nil {
				t.Fatal(err)
			}
			defer c.Close()
			req := RelayRequest{Prompt: "a\n\"b", ToolMode: mode, DomJS: "()=>({__v:5})"}
			if mode == "none_skill" {
				req.ToolMode = ""
				req.Skill = "agy-bridge-auditor"
			}
			out, err := c.RelayGemini(ctx, req)
			if blocked {
				if err == nil || !strings.Contains(err.Error(), "Task") {
					t.Fatal("expected refusal", err)
				}
				return
			}
			if err != nil || out.Text != "answer" || sent.Load() != 1 || polls.Load() < 3 {
				t.Fatal(out, err)
			}
			if mode == "none_skill" && skillCalls.Load() != 1 {
				t.Fatalf("expected 1 skill call, got %d", skillCalls.Load())
			}
			if mode == "canvas" && string(out.CanvasArtifact) != `{"body":"artifact"}` {
				t.Fatal("canvas")
			}
			if mode == "deep_research" && (string(out.CitedSources) != `["source"]` || drConfirms.Load() < 1) {
				t.Fatal("sources", string(out.CitedSources), drConfirms.Load())
			}
		})
	}
}
