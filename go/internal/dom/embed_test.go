package dom

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestEmbeddedDomV5AndOverrides(t *testing.T) {
	t.Setenv("AGY_BRIDGE_DOM_JS_PATH", "")
	embedded := GetDomJS("")
	for _, token := range []string{
		"__v: 5",
		"probeSurfaceGuard",
		"enableToolMode",
		"selectSkillSlash",
		"confirmResearchPlan",
		"extractCitedSources",
		"extractCanvasArtifact",
	} {
		if !strings.Contains(embedded, token) {
			t.Fatalf("embedded agy_dom.js missing required v5 helper %q", token)
		}
	}
	for i := 0; i < len(embedded); i++ {
		if embedded[i] >= 128 {
			t.Fatalf("embedded agy_dom.js contains non-ASCII byte 0x%x at %d", embedded[i], i)
		}
	}

	custom := filepath.Join(t.TempDir(), "custom_dom.js")
	if err := os.WriteFile(custom, []byte("()=>({__v:5,custom:true})"), 0600); err != nil {
		t.Fatal(err)
	}
	if got := GetDomJS(custom); got != "()=>({__v:5,custom:true})" {
		t.Fatalf("explicit override failed: %q", got)
	}
	t.Setenv("AGY_BRIDGE_DOM_JS_PATH", custom)
	if got := GetDomJS(""); got != "()=>({__v:5,custom:true})" {
		t.Fatalf("env override failed: %q", got)
	}
	t.Setenv("AGY_BRIDGE_DOM_JS_PATH", "")
	if got := GetDomJS(filepath.Join(t.TempDir(), "missing.js")); got != embedded {
		t.Fatalf("missing explicit path should fall back to embedded")
	}
}
