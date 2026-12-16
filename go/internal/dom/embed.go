package dom

import (
	_ "embed"
	"io"
	"os"
)

//go:embed agy_dom.js
var embedded string

// GetDomJS reads only explicit operator configuration; otherwise uses the embedded source.
func GetDomJS(overridePath string) string {
	for _, path := range []string{overridePath, os.Getenv("AGY_BRIDGE_DOM_JS_PATH")} {
		if path == "" {
			continue
		}
		if info, err := os.Stat(path); err == nil && info.Mode().IsRegular() {
			if f, err := os.Open(path); err == nil {
				b, err := io.ReadAll(io.LimitReader(f, (2<<20)+1))
				f.Close()
				if err == nil && len(b) > 0 && len(b) <= 2<<20 {
					return string(b)
				}
			}
		}
	}
	return embedded
}
