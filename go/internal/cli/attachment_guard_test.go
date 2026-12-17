package cli

import (
	"bytes"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestGoRunBlocksUnsafeForwardedAttachment(t *testing.T) {
	project := t.TempDir()
	if err := os.WriteFile(filepath.Join(project, ".env"), nil, 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(".env", filepath.Join(project, "looks-safe.txt")); err != nil {
		t.Skip(err)
	}
	for _, args := range [][]string{
		{"run", "--files", "looks-safe.txt", "--project", project},
		{"ask", "-f=.env", "--project=" + project},
	} {
		var stderr bytes.Buffer
		if got := run(args, strings.NewReader(""), io.Discard, &stderr); got != 1 || !strings.Contains(stderr.String(), "sensitive or unsafe attachment blocked") {
			t.Errorf("unexpected run result: %d %s", got, stderr.String())
		}
	}
}
