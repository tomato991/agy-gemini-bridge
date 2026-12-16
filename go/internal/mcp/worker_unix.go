//go:build !windows

package mcp

import (
	"os"
	"syscall"
)

func owned(fi os.FileInfo) bool {
	st, ok := fi.Sys().(*syscall.Stat_t)
	return ok && st.Uid == uint32(os.Getuid())
}

func epochFilePermOK(fi os.FileInfo) bool {
	return fi.Mode().Perm()&0022 == 0
}

func isSocketMode(fi os.FileInfo) bool {
	return fi.Mode()&os.ModeSocket != 0
}
