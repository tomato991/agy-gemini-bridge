package cli

import (
	"errors"
	"flag"
	"fmt"
	"github.com/tomato991/agy-gemini-bridge/go/internal/pool"
	"io"
	"strings"
)

func parseRun(args []string) (runOptions, bool, error) {
	var o runOptions
	f := flag.NewFlagSet("run", flag.ContinueOnError)
	f.SetOutput(io.Discard)
	f.StringVar(&o.Prompt, "prompt", "", "")
	f.StringVar(&o.ToolMode, "tool-mode", "", "")
	f.StringVar(&o.Skill, "skill", "", "")
	f.StringVar(&o.Model, "model", "", "")
	f.StringVar(&o.Thinking, "thinking", "", "")
	f.StringVar(&o.Endpoint, "cdp-url", "", "")
	f.IntVar(&o.Timeout, "timeout", 0, "")
	f.BoolVar(&o.Preview, "preview", false, "")
	f.BoolVar(&o.Native, "native-cdp", false, "")
	f.BoolVar(&o.Native, "native", false, "")
	f.BoolVar(&o.LocalLLM, "local-llm", false, "")
	f.StringVar(&o.LocalURL, "local-url", "", "")
	f.StringVar(&o.DaemonSocket, "daemon-socket", "", "")
	f.StringVar(&o.Priority, "priority", "", "")
	f.BoolVar(&o.Cache, "cache", false, "")
	var words []string
	heavy := false
	for i := 0; i < len(args); i++ {
		a := args[i]
		if a == "--" {
			words = append(words, args[i+1:]...)
			break
		}
		if !strings.HasPrefix(a, "-") || a == "-" {
			words = append(words, a)
			continue
		}
		key, value, set := strings.Cut(strings.TrimLeft(a, "-"), "=")
		fl := f.Lookup(key)
		if fl == nil {
			heavy = true
			continue
		}
		if !set {
			if b, ok := fl.Value.(interface{ IsBoolFlag() bool }); ok && b.IsBoolFlag() {
				value = "true"
			} else {
				i++
				if i == len(args) {
					return o, heavy, fmt.Errorf("missing value for --%s", key)
				}
				value = args[i]
			}
		}
		if err := f.Set(key, value); err != nil {
			return o, heavy, fmt.Errorf("invalid --%s", key)
		}
	}
	if o.Prompt == "" {
		o.Prompt = strings.Join(words, " ")
	}
	return o, heavy, nil
}

func checkOptions(o *runOptions) error {
	if o.LocalLLM && (o.Skill != "" || o.ToolMode != "") {
		return errors.New("local-llm does not support --skill or --tool-mode")
	}
	if o.LocalLLM && (o.DaemonSocket != "" || o.Native || o.Endpoint != "" || o.Thinking != "") {
		return errors.New("local-llm does not support daemon, CDP, or thinking options")
	}
	if !o.LocalLLM && o.LocalURL != "" {
		return errors.New("--local-url requires --local-llm")
	}
	if o.Priority != "" && o.Priority != "P0" && o.Priority != "P1" && o.Priority != "P2" {
		return errors.New("priority must be P0, P1, or P2")
	}
	if o.LocalLLM {
		if o.LocalURL == "" {
			o.LocalURL = envFirst("AGY_BRIDGE_LOCAL_LLM_URL")
			if o.LocalURL == "" {
				o.LocalURL = "http://127.0.0.1:11435"
			}
		}
		if _, err := pool.ValidateLoopbackURL(o.LocalURL); err != nil {
			return err
		}
		if o.Model == "" {
			o.Model = envFirst("AGY_BRIDGE_LOCAL_LLM_MODEL")
			if o.Model == "" {
				return errors.New("local-llm requires --model or AGY_BRIDGE_LOCAL_LLM_MODEL")
			}
		}
	}
	if o.DaemonSocket != "" && (o.Native || o.Endpoint != "" || o.Thinking != "" || o.Model != "") {
		return errors.New("daemon uses its configured browser and model")
	}
	if strings.TrimSpace(o.Prompt) == "" || len(o.Prompt) > 1<<20 {
		return errors.New("prompt must be nonempty and at most 1 MiB")
	}
	switch o.ToolMode {
	case "", "create_image", "deep_research", "canvas":
	default:
		return errors.New("unknown tool mode")
	}
	o.Skill = strings.TrimLeft(strings.TrimSpace(o.Skill), "@/")
	if o.Skill != "" && (len(o.Skill) > 80 || !slug.MatchString(o.Skill)) {
		return errors.New("invalid skill slug")
	}
	if o.Timeout == 0 {
		o.Timeout = 180
		if o.ToolMode == "deep_research" {
			o.Timeout = 600
		}
	}
	if o.Timeout < 1 || o.Timeout > 3600 {
		return errors.New("timeout must be in 1..3600 seconds")
	}
	return nil
}
