package cli

import (
	"bufio"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"math"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"time"
)

func defaultEventsFile() string {
	if p := envFirst("AGY_BRIDGE_EVENTS_FILE"); p != "" {
		return p
	}
	primary := filepath.Join(rootPath(), "telemetry", "offload_events.jsonl")
	if regular(primary) {
		return primary
	}
	legacy := filepath.Join(bridgeWorkRoot(), "telemetry", "offload_events.jsonl")
	if regular(legacy) {
		return legacy
	}
	return primary
}

func defaultGuardConfig() string {
	if p := envFirst("AGY_BRIDGE_GUARD_CONFIG"); p != "" {
		return p
	}
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".config", "agy-gemini-bridge", "guard.json")
}

type usageSummary struct {
	TotalRuns int            `json:"total_runs"`
	OKRuns    int            `json:"ok_runs"`
	ErrorRuns int            `json:"error_runs"`
	ByChannel map[string]int `json:"by_channel"`
	ByModel   map[string]int `json:"by_model"`
	Saved     int64          `json:"fresh_input_tokens_saved_est"`
	SavedRows int            `json:"fresh_input_tokens_est_rows"`
	Skipped   int            `json:"skipped_rows"`
}

func bridgeWorkRoot() string {
	if root := envFirst("AGY_GEMINI_BRIDGE_ROOT", "AGY_BRIDGE_ROOT"); root != "" {
		return root
	}
	return filepath.Join(rootPath(), "bridge_work")
}

func usageCommand(args []string, out io.Writer) error {
	f := flag.NewFlagSet("usage", flag.ContinueOnError)
	f.SetOutput(io.Discard)
	days := f.Int("days", 1, "")
	path := f.String("events-file", defaultEventsFile(), "")
	jsonMode := f.Bool("json", false, "")
	if err := f.Parse(args); err != nil || f.NArg() != 0 || *days < 1 || *days > 3650 {
		return errors.New("invalid usage flags; days must be in 1..3650")
	}
	file, err := os.Open(*path)
	if err != nil {
		return err
	}
	defer file.Close()
	now := time.Now()
	result, err := summarizeUsage(file, now.Add(-time.Duration(*days)*24*time.Hour), now)
	if err != nil {
		return err
	}
	if *jsonMode {
		return output(out, result)
	}
	_, err = fmt.Fprintf(out, "%d terminal runs: %d OK, %d errors; %d fresh input tokens saved (est); %d rows skipped\n",
		result.TotalRuns, result.OKRuns, result.ErrorRuns, result.Saved, result.Skipped)
	return err
}

func summarizeUsage(in io.Reader, cutoff, now time.Time) (usageSummary, error) {
	r := usageSummary{ByChannel: map[string]int{}, ByModel: map[string]int{}}
	s := bufio.NewScanner(in)
	s.Buffer(make([]byte, 8192), 1<<20)
	seen := map[string]bool{}
	for s.Scan() {
		var e struct {
			TS, Status, Channel, Model string
			TSUTC                      string `json:"ts_utc"`
			WebModel                   string `json:"web_model"`
			Saved                      *int64 `json:"fresh_input_tokens_saved_est"`
			NetSaved                   *int64 `json:"net_tokens_saved_est"`
			DirectSaved                *int64 `json:"direct_tokens_saved_est"`
			EventID                    string `json:"event_id"`
			OffloadID                  string `json:"offload_id"`
			Synthetic                  bool   `json:"synthetic"`
		}
		if err := json.Unmarshal(s.Bytes(), &e); err != nil {
			r.Skipped++
			continue
		}
		if e.TSUTC == "" {
			e.TSUTC = e.TS
		}
		if e.EventID == "" {
			e.EventID = e.OffloadID
		}
		ts, err := time.Parse(time.RFC3339Nano, e.TSUTC)
		if err != nil {
			r.Skipped++
			continue
		}
		if e.Synthetic || ts.Before(cutoff) || ts.After(now) || (e.EventID != "" && seen[e.EventID]) {
			continue
		}
		saved := e.Saved
		if saved == nil {
			saved = e.NetSaved
		}
		if saved == nil {
			saved = e.DirectSaved
		}
		switch strings.ToLower(strings.TrimSpace(e.Status)) {
		case "ok", "success", "completed", "done":
			r.OKRuns++
			if saved != nil && *saved >= 0 {
				if r.Saved > math.MaxInt64-*saved {
					return r, errors.New("usage counter overflow")
				}
				r.Saved += *saved
				r.SavedRows++
			}
		case "error", "failed", "timeout", "failed_timeout", "cancelled", "canceled":
			r.ErrorRuns++
		default:
			r.Skipped++
			continue
		}
		if e.Model == "" {
			e.Model = e.WebModel
		}
		r.TotalRuns++
		if e.EventID != "" {
			seen[e.EventID] = true
		}
		r.ByChannel[usageLabel(e.Channel)]++
		r.ByModel[usageLabel(e.Model)]++
	}
	return r, s.Err()
}

func usageLabel(s string) string {
	s = strings.TrimSpace(secret.ReplaceAllString(s, "[REDACTED]"))
	if s == "" || len(s) > 100 || strings.ContainsAny(s, "\r\n") {
		return "unknown"
	}
	return s
}

func autopilotCommand(args []string, out io.Writer) error {
	action, rest := actionArgs(args, "status")
	f := flag.NewFlagSet("autopilot", flag.ContinueOnError)
	f.SetOutput(io.Discard)
	config := f.String("config", defaultGuardConfig(), "")
	jsonMode := f.Bool("json", false, "")
	if err := f.Parse(rest); err != nil || f.NArg() != 0 {
		return errors.New("invalid autopilot flags")
	}
	mode, err := guardMode(*config, action)
	if err != nil {
		return err
	}
	if *jsonMode {
		return output(out, map[string]string{"mode": mode})
	}
	_, err = fmt.Fprintln(out, "Autopilot:", mode)
	return err
}

func guardMode(path, action string) (string, error) {
	switch action {
	case "status", "off", "hybrid", "advisory":
	case "on":
		action = "enforce" // Python guard's active mode, not an unrecognized "on" value.
	default:
		return "", errors.New("invalid autopilot action")
	}
	if action != "status" {
		if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
			return "", err
		}
		// Lock a stable file; do not lock the inode that is replaced.
		fd, err := syscall.Open(path+".lock", syscall.O_CREAT|syscall.O_RDWR|syscall.O_NOFOLLOW, 0600)
		if err != nil {
			return "", err
		}
		defer syscall.Close(fd)
		if err = syscall.Flock(fd, syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
			return "", errors.New("guard config busy")
		}
	}
	data := map[string]json.RawMessage{}
	if info, err := os.Lstat(path); err == nil {
		if !info.Mode().IsRegular() || info.Size() > 1<<20 {
			return "", errors.New("guard config is not a bounded regular JSON file")
		}
		b, err := os.ReadFile(path)
		if err != nil || json.Unmarshal(b, &data) != nil || data == nil {
			return "", errors.New("invalid guard JSON; refusing to overwrite")
		}
	} else if !os.IsNotExist(err) {
		return "", err
	}
	mode := "off"
	if raw := data["mode"]; raw != nil {
		if json.Unmarshal(raw, &mode) != nil {
			return "", errors.New("invalid guard mode")
		}
	}
	if action == "status" {
		return mode, nil
	}
	data["mode"], _ = json.Marshal(action)
	if err := writeGuard(path, data); err != nil {
		return "", err
	}
	return action, nil
}

func writeGuard(path string, data map[string]json.RawMessage) error {
	tmp, err := os.CreateTemp(filepath.Dir(path), ".guard-")
	if err != nil {
		return err
	}
	defer os.Remove(tmp.Name())
	err = json.NewEncoder(tmp).Encode(data)
	if err == nil {
		err = tmp.Sync()
	}
	if err = errors.Join(err, tmp.Close()); err != nil {
		return err
	}
	return os.Rename(tmp.Name(), path)
}
