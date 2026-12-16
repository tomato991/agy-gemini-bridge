package cdp

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"sync"
	"time"

	"github.com/tomato991/agy-gemini-bridge/go/internal/dom"
)

// DiscoverEndpoint never substitutes another browser for an explicit endpoint.
func DiscoverEndpoint(explicitURL string) (string, error) {
	return discover(context.Background(), explicitURL)
}

type response struct {
	ID     uint64
	Result json.RawMessage
	Error  *struct {
		Code    int
		Message string
	}
}

type Client struct {
	ws              *socket
	mu              sync.Mutex
	next            uint64
	wait            map[uint64]chan response
	closed          error
	session, target string
	once            sync.Once
	relay           sync.Mutex
}

func (c *Client) read() {
	defer c.ws.Close()
	for {
		buf, err := c.ws.read()
		var r response
		if err == nil {
			err = json.Unmarshal(buf, &r)
		}
		c.mu.Lock()
		if err != nil {
			c.closed = err
			for _, ch := range c.wait {
				close(ch)
			}
			c.mu.Unlock()
			return
		}
		if ch := c.wait[r.ID]; ch != nil {
			delete(c.wait, r.ID)
			ch <- r
		}
		c.mu.Unlock()
	}
}

func (c *Client) Call(ctx context.Context, method string, params any) (json.RawMessage, error) {
	c.mu.Lock()
	if c.closed != nil {
		c.mu.Unlock()
		return nil, c.closed
	}
	c.next++
	id, ch := c.next, make(chan response, 1)
	c.wait[id] = ch
	c.mu.Unlock()
	defer func() { c.mu.Lock(); delete(c.wait, id); c.mu.Unlock() }()
	msg := map[string]any{"id": id, "method": method}
	if params != nil {
		msg["params"] = params
	}
	if c.session != "" && !strings.HasPrefix(method, "Target.") {
		msg["sessionId"] = c.session
	}
	b, err := json.Marshal(msg)
	if err != nil {
		return nil, err
	}
	if err = c.ws.write(ctx, 1, b); err != nil {
		return nil, err
	}
	select {
	case <-ctx.Done():
		return nil, ctx.Err()
	case r, ok := <-ch:
		if !ok {
			return nil, c.closed
		}
		if r.Error != nil {
			return nil, fmt.Errorf("%s (%d): %s", method, r.Error.Code, r.Error.Message)
		}
		return r.Result, nil
	}
}

func (c *Client) Evaluate(ctx context.Context, expr string) (json.RawMessage, error) {
	b, err := c.Call(ctx, "Runtime.evaluate", map[string]any{
		"expression": expr, "awaitPromise": true, "returnByValue": true,
	})
	if err != nil {
		return nil, err
	}
	var r struct {
		Result           struct{ Value json.RawMessage }
		ExceptionDetails *struct{ Text string }
	}
	if err = json.Unmarshal(b, &r); err != nil {
		return nil, err
	}
	if r.ExceptionDetails != nil {
		return nil, fmt.Errorf("JavaScript exception: %s", r.ExceptionDetails.Text)
	}
	if r.Result.Value == nil {
		return nil, errors.New("expression returned no serializable value")
	}
	return r.Result.Value, nil
}

func (c *Client) Navigate(ctx context.Context, addr string) error {
	b, err := c.Call(ctx, "Page.navigate", map[string]string{"url": addr})
	if err != nil {
		return err
	}
	var r struct{ ErrorText string }
	if err = json.Unmarshal(b, &r); err != nil {
		return err
	}
	if r.ErrorText != "" {
		return errors.New(r.ErrorText)
	}
	return nil
}

type RelayRequest struct{ Prompt, ToolMode, Skill, DomJS string }
type RelayResult struct {
	Text           string          `json:"text"`
	CitedSources   json.RawMessage `json:"cited_sources,omitempty"`
	CanvasArtifact json.RawMessage `json:"canvas_artifact,omitempty"`
}

func pause(ctx context.Context) error {
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-time.After(400 * time.Millisecond):
		return nil
	}
}

// Pin every call to the target origin, including calls after asynchronous navigation.
func (c *Client) eval(ctx context.Context, expr string) (json.RawMessage, error) {
	return c.Evaluate(ctx, `(async()=>{if(location.origin!=="https://gemini.google.com")
        throw Error("not a Gemini tab");const d=window.__agyDom;return `+expr+`})()`)
}

func (c *Client) ready(ctx context.Context, source string) error {
	if c.target != "" {
		if err := c.Navigate(ctx, "https://gemini.google.com/app"); err != nil {
			return err
		}
		for i := 0; ; i++ {
			v, err := c.Evaluate(ctx, `location.origin==="https://gemini.google.com" &&
                !!document.querySelector("rich-textarea .ql-editor,textarea,[contenteditable=true]")`)
			if err == nil && string(v) == "true" {
				break
			}
			if i >= 40 || pause(ctx) != nil {
				return errors.New("Gemini editor unavailable; check browser sign-in")
			}
		}
	}
	// AGY_DOM_JS is an installer expression, not a preinstalled page global.
	if strings.TrimSpace(source) == "" {
		source = dom.GetDomJS("")
	}
	v, err := c.eval(ctx, `(()=>{const install=(`+strings.TrimSuffix(strings.TrimSpace(source), ";")+`);
        if(typeof install==="function")install(null); return window.__agyDom?.__v===5})()`)
	if err != nil {
		return err
	}
	if string(v) != "true" {
		return errors.New("AGY DOM v5 unavailable; set AGY_BRIDGE_DOM_JS_PATH")
	}
	return nil
}

func (c *Client) check(ctx context.Context) error {
	v, err := c.eval(ctx, `d.probeSurfaceGuard()`)
	if err != nil {
		return err
	}
	var g struct {
		Surface  string `json:"active_surface"`
		Auth     string `json:"auth_error"`
		Disabled bool   `json:"composer_disabled"`
		Limit    bool   `json:"has_limit_banner"`
		Human    bool   `json:"human_checkpoint"`
	}
	if json.Unmarshal(v, &g) != nil || (g.Surface != "chat" && g.Surface != "none") || g.Auth != "" || g.Disabled || g.Limit || g.Human {
		return errors.New("Gemini chat unavailable: Task, unknown surface or checkpoint")
	}
	return nil
}

func (c *Client) dispatch(ctx context.Context, r RelayRequest) (int, error) {
	if err := c.check(ctx); err != nil {
		return 0, err
	}
	if r.ToolMode != "" {
		mode, _ := json.Marshal(r.ToolMode)
		v, err := c.eval(ctx, `(async()=>{const mode=`+string(mode)+`;
            if(d.openUploadMenu){d.openUploadMenu({});await new Promise(r=>setTimeout(r,500))}
            return d.enableToolMode({mode,pattern:mode==="deep_research"?"deep[ _-]research":mode})})()`)
		if err != nil || string(v) != "true" {
			return 0, errors.New("tool mode unavailable")
		}
		if err = c.check(ctx); err != nil {
			return 0, err
		}
	}
	arg, _ := json.Marshal(map[string]any{"text": r.Prompt, "skill": r.Skill, "fallback": true, "append": r.Skill != ""})
	v, err := c.eval(ctx, `(async()=>{const arg=`+string(arg)+`;
        if(arg.skill){const m=await d.selectSkillSlash?.({skillName:arg.skill,name:arg.skill});
            if(m!==true&&m?.ok!==true)return false}
        const p=await d.pasteText(arg);
        return p===true || (p?.ok===true && (p.text==null || (arg.skill ? p.text.includes(arg.text.trim()) : p.text.trim()===arg.text.trim())))})()`)
	if err != nil || string(v) != "true" {
		return 0, errors.New("skill or paste not confirmed")
	}
	if err = c.check(ctx); err != nil {
		return 0, err
	}
	// Capture the old turn count and submit once, in the same JS task. Never retry a send.
	v, err = c.eval(ctx, `(()=>{const n=document.querySelectorAll("model-response").length;
        const g=d.probeSurfaceGuard();
        if((g.active_surface!=="chat"&&g.active_surface!=="none")||g.human_checkpoint||g.auth_error||g.has_limit_banner||g.composer_disabled)return -1;
        d.tagBaselineTurns?.({selectors:["model-response"]});return d.send()===true?n:-1})()`)
	var n int
	if err != nil {
		return 0, fmt.Errorf("send unknown; do not resend: %w", err)
	}
	if string(v) == "null" || json.Unmarshal(v, &n) != nil || n < 0 {
		return 0, errors.New("send not confirmed")
	}
	return n, nil
}

func (c *Client) settled(ctx context.Context, arg string, baseline int, toolMode string) error {
	var last string
	for {
		if toolMode == "deep_research" {
			if dr, err := c.eval(ctx, `Boolean(d.confirmResearchPlan?.()?.clicked)`); err == nil && string(dr) == "true" {
				last = ""
				if err = pause(ctx); err != nil {
					return err
				}
				continue
			}
		}
		v, err := c.eval(ctx, "d.settleCheck("+arg+")")
		if err != nil {
			return err
		}
		var s struct {
			Err, StopActive, HasSpinner, UnclosedFence bool
			Sig, Text                                  string
			Count                                      int
		}
		if json.Unmarshal(v, &s) != nil || s.Err {
			return errors.New("invalid or failed Gemini turn")
		}
		s.Sig += s.Text
		if s.Count <= baseline || s.StopActive || s.HasSpinner || s.UnclosedFence {
			s.Sig = ""
		}
		if s.Sig != "" && s.Sig == last {
			return nil
		}
		last = s.Sig
		if err = pause(ctx); err != nil {
			return err
		}
	}
}

// RelayGemini serializes turns on this client; Call remains concurrent.
func (c *Client) RelayGemini(ctx context.Context, r RelayRequest) (out RelayResult, err error) {
	if !c.relay.TryLock() {
		return out, errors.New("Gemini tab already in use")
	}
	defer c.relay.Unlock()
	if strings.TrimSpace(r.Prompt) == "" {
		return out, errors.New("empty prompt")
	}
	ctx, cancel := context.WithTimeout(ctx, time.Hour)
	defer cancel()
	if err = c.ready(ctx, r.DomJS); err != nil {
		return out, err
	}
	n, err := c.dispatch(ctx, r)
	if err != nil {
		return out, err
	}
	arg := fmt.Sprintf("{minIndex:%d}", n)
	if err = c.settled(ctx, arg, n, r.ToolMode); err != nil {
		return out, fmt.Errorf("sent; do not resend: %w", err)
	}
	v, err := c.eval(ctx, "d.extractMarkdown("+arg+")")
	if err != nil || json.Unmarshal(v, &out.Text) != nil || strings.TrimSpace(out.Text) == "" {
		return out, errors.New("sent; empty response")
	}
	switch r.ToolMode {
	case "deep_research":
		out.CitedSources, err = c.eval(ctx, "d.extractCitedSources("+arg+")")
	case "canvas":
		out.CanvasArtifact, err = c.eval(ctx, "d.extractCanvasArtifact("+arg+")")
	}
	return out, err
}
