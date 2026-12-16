//go:build windows

package mcp

import "os"

func owned(os.FileInfo) bool { return true }

// On Windows, os.Lstat synthesizes 0666 permissions for non-read-only files.
func epochFilePermOK(os.FileInfo) bool { return true }

// Go on Windows maps AF_UNIX reparse points to ModeIrregular (or ModeSocket).
func isSocketMode(fi os.FileInfo) bool {
	return fi.Mode()&(os.ModeSocket|os.ModeIrregular) != 0
}
