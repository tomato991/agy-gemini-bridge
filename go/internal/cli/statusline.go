package cli

import (
	"encoding/json"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"time"
)

const maxStatuslineJSON = 65536

type statusQuota struct {
	Remaining *float64 `json:"remaining_fraction"`
	Disabled  bool     `json:"disabled,omitempty"`
	Reset     *int64   `json:"reset_in_seconds"`
}
type statusInput struct {
	Context struct {
		Used  *float64 `json:"used_percentage"`
		Large *bool    `json:"exceeds_200k_tokens"`
	} `json:"context_window"`
	Large *bool                  `json:"exceeds_200k_tokens"`
	Quota map[string]statusQuota `json:"quota"`
	State string                 `json:"agent_state"`
	Tasks *int                   `json:"task_count"`
}
type statusView struct {
	Used  *float64     `json:"used_percentage"`
	Large *bool        `json:"exceeds_200k_tokens"`
	Quota *statusQuota `json:"lowest_quota"`
	State string       `json:"agent_state"`
	Tasks *int         `json:"task_count"`
	Mode  string       `json:"mode"`
	Warm  *int         `json:"warm_cached_tabs"`
	Saved *int64       `json:"fresh_input_tokens_saved_est"`
	Hint  bool         `json:"offload_hint"`
}

func boundedStatusJSON(in io.Reader, dst any) bool {
	b, err := io.ReadAll(io.LimitReader(in, maxStatuslineJSON+1))
	return err == nil && len(b) <= maxStatuslineJSON && json.Unmarshal(b, dst) == nil
}

func readStatusCache(path string, dst any) bool {
	dir, err := os.Lstat(filepath.Dir(path))
	if err != nil || !dir.IsDir() || (runtime.GOOS != "windows" && dir.Mode().Perm()&0022 != 0) {
		return false
	}
	st, err := os.Lstat(path)
	if err != nil || !st.Mode().IsRegular() || st.Size() > maxStatuslineJSON || (runtime.GOOS != "windows" && st.Mode().Perm()&0022 != 0) {
		return false
	}
	f, err := os.Open(path)
	if err != nil {
		return false
	}
	defer f.Close()
	opened, err := f.Stat()
	return err == nil && os.SameFile(st, opened) && boundedStatusJSON(f, dst)
}

func statusline(args []string, in io.Reader, out io.Writer) int {
	view := statusView{Mode: "off", State: "?"}
	var data statusInput
	if boundedStatusJSON(in, &data) {
		view.Used = data.Context.Used
		if view.Used != nil && (*view.Used < 0 || *view.Used > 100) {
			view.Used = nil
		}
		view.Large = data.Context.Large
		if view.Large == nil {
			view.Large = data.Large
		}
		switch data.State {
		case "idle", "running", "working", "waiting", "thinking", "responding", "tool_confirmation_pending", "tool_use", "reviewing", "authenticating", "initializing", "error":
			view.State = data.State
		}
		if data.Tasks != nil && *data.Tasks >= 0 {
			view.Tasks = data.Tasks
		}
		bucket := ""
		for key, q := range data.Quota {
			if q.Disabled || q.Remaining == nil || *q.Remaining < 0 || *q.Remaining > 1 {
				continue
			}
			if q.Reset != nil && *q.Reset < 0 {
				q.Reset = nil
			}
			if view.Quota == nil || *q.Remaining < *view.Quota.Remaining || (*q.Remaining == *view.Quota.Remaining && key < bucket) {
				best := q
				view.Quota = &best
				bucket = key
			}
		}
	}
	view.Hint = (view.Used != nil && *view.Used >= 65) || (view.Quota != nil && *view.Quota.Remaining <= .25)
	var guard struct {
		Mode string `json:"mode"`
	}
	mode := strings.ToLower(strings.TrimSpace(os.Getenv("AGY_BRIDGE_GUARD_MODE")))
	switch mode {
	case "off", "shadow", "advisory", "hybrid", "enforce":
	default:
		readStatusCache(defaultGuardConfig(), &guard)
		mode = strings.ToLower(strings.TrimSpace(guard.Mode))
	}
	switch mode {
	case "off", "shadow", "advisory", "hybrid", "enforce":
		view.Mode = mode
	}
	var warm struct {
		Version int `json:"version"`
		Tabs    []struct {
			Owned bool    `json:"owned_by_bridge"`
			Last  float64 `json:"last_used_at"`
		} `json:"tabs"`
	}
	uid := os.Getuid()
	ipcName := "agy-bridge"
	if uid >= 0 {
		ipcName = fmt.Sprintf("agy-bridge-%d", uid)
	}
	var rtDirs []string
	if envRt := envFirst("AGY_BRIDGE_RUNTIME_DIR"); envRt != "" {
		rtDirs = append(rtDirs, envRt)
	}
	if xdg := envFirst("XDG_RUNTIME_DIR"); xdg != "" {
		rtDirs = append(rtDirs, filepath.Join(xdg, ipcName))
	}
	rtDirs = append(rtDirs,
		filepath.Join("/run/user", fmt.Sprint(uid), "agy-bridge"),
		filepath.Join("/tmp", ipcName),
		filepath.Join(os.TempDir(), ipcName),
	)
	for _, dir := range rtDirs {
		if readStatusCache(filepath.Join(dir, "warm_tabs.json"), &warm) && warm.Version == 1 {
			n := 0
			now := float64(time.Now().Unix())
			for _, tab := range warm.Tabs {
				if tab.Owned && tab.Last > 0 && tab.Last <= now+60 && now-tab.Last <= 1800 {
					n++
				}
			}
			view.Warm = &n
			break
		}
	}
	cache := envFirst("AGY_BRIDGE_STATUSLINE_USAGE_CACHE")
	if cache == "" {
		cache = filepath.Join(rootPath(), "telemetry", "usage_summary.json")
	}
	var usage struct {
		Saved *int64 `json:"fresh_input_tokens_saved_est"`
	}
	if readStatusCache(cache, &usage) && usage.Saved != nil && *usage.Saved >= 0 {
		view.Saved = usage.Saved
	}
	if len(args) == 1 && args[0] == "--json" {
		_ = output(out, view)
		return 0
	}
	context, quota, reset, tasks, pool, saved, large := "?", "?", "?", "?", "?", "?", "?"
	if view.Used != nil {
		context = fmt.Sprintf("%.0f%%", *view.Used)
	}
	if view.Quota != nil {
		quota = fmt.Sprintf("%.0f%%", *view.Quota.Remaining*100)
		if view.Quota.Reset != nil {
			reset = fmt.Sprintf("%ds", *view.Quota.Reset)
		}
	}
	if view.Tasks != nil {
		tasks = fmt.Sprint(*view.Tasks)
	}
	if view.Warm != nil {
		pool = fmt.Sprint(*view.Warm)
	}
	if view.Saved != nil {
		saved = fmt.Sprint(*view.Saved)
	}
	if view.Large != nil {
		large = fmt.Sprint(*view.Large)
	}
	cols := []string{"Bridge " + view.Mode, "ctx " + context, ">200k " + large, "quota " + quota + " reset " + reset, view.State + " tasks " + tasks, "warm(cache) " + pool, "saved(est) " + saved}
	if view.Hint {
		cols = append(cols, "[offload]")
	}
	fmt.Fprintln(out, strings.Join(cols, " | "))
	return 0
}
