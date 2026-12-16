package cli

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"github.com/tomato991/agy-gemini-bridge/go/internal/cdp"
	"io"
	"os"
	"path/filepath"
	"time"
)

func maintenance(command string, args []string, out io.Writer) error {
	f := flag.NewFlagSet(command, flag.ContinueOnError)
	f.SetOutput(io.Discard)
	root := f.String("root", rootPath(), "")
	endpoint := f.String("cdp-url", "", "")
	jsonOnly := f.Bool("json", false, "")
	apply := f.Bool("apply", false, "")
	dry := f.Bool("dry-run", false, "")
	if f.Parse(args) != nil || f.NArg() != 0 || *apply && *dry {
		return errors.New("invalid maintenance arguments")
	}
	config := filepath.Join(*root, "go-phase1.json")
	if command == "doctor" {
		ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		defer cancel()
		err := cdp.ProbeEndpoint(ctx, *endpoint)
		summary := "CDP reachable; AGY DOM v5 embedded and ready for native relay."
		if err != nil {
			summary = "CDP unavailable: start Chrome with an authorized loopback debugging port."
		}
		if !*jsonOnly {
			_, err := fmt.Fprintf(out, "%s\nPython fallback: %t | root: %s | config: %t\n",
				summary, pythonScript("bridge.py") != "", *root, regular(config))
			return err
		}
		return output(out, map[string]any{"cdp_reachable": err == nil, "python_fallback": pythonScript("bridge.py") != "",
			"root": *root, "config_present": regular(config), "human_summary": summary})
	}
	desired := []byte("{\"schema\":1,\"transport\":\"loopback-cdp\"}\n")
	if *apply {
		if err := os.MkdirAll(*root, 0700); err != nil {
			return err
		}
		if err := installConfig(config, desired); err != nil {
			return err
		}
	}
	return output(out, map[string]any{"applied": *apply, "config": config,
		"mcp":  map[string]any{"command": "agy-bridge", "args": []string{"mcp-server"}},
		"hook": "agy-bridge guard --platform agy --event PreToolUse"})
}

func installConfig(path string, data []byte) error {
	f, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
	if errors.Is(err, os.ErrExist) {
		fi, statErr := os.Lstat(path)
		if statErr != nil || !fi.Mode().IsRegular() || fi.Size() != int64(len(data)) {
			return errors.New("existing configuration differs; refusing to overwrite")
		}
		old, readErr := os.ReadFile(path)
		if readErr == nil && string(old) == string(data) {
			return nil
		}
		return errors.New("existing configuration differs; refusing to overwrite")
	}
	if err != nil {
		return err
	}
	_, err = f.Write(data)
	return errors.Join(err, f.Close())
}
