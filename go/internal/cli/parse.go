package cli

import (
	"flag"
	"fmt"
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
