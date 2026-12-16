//go:build !windows

package daemon

import (
	"errors"
	"os"
	"path/filepath"
	"syscall"
)

func verifyRuntimeDir(dir string) error {
	st, err := os.Lstat(dir)
	if err != nil {
		return err
	}
	if !st.IsDir() || st.Mode().Perm()&0o077 != 0 || !owned(st) {
		return errors.New("daemon socket directory must be owned by the current user and private (0700)")
	}
	return nil
}

func owned(st os.FileInfo) bool {
	owner, ok := st.Sys().(*syscall.Stat_t)
	return ok && owner.Uid == uint32(os.Getuid())
}

func isSocketMode(st os.FileInfo) bool {
	return st.Mode()&os.ModeSocket != 0
}

func checkSocket(path string) error {
	if err := verifyRuntimeDir(filepath.Dir(path)); err != nil {
		return err
	}
	st, err := os.Lstat(path)
	if err != nil {
		return err
	}
	if !isSocketMode(st) || st.Mode().Perm() != 0o600 || !owned(st) {
		return errors.New("daemon socket must be owned by the current user and mode 0600")
	}
	return nil
}
