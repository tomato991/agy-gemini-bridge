//go:build windows

package daemon

import (
	"errors"
	"os"
	"path/filepath"
)

func verifyRuntimeDir(dir string) error {
	st, err := os.Lstat(dir)
	if err != nil {
		return err
	}
	if !st.IsDir() {
		return errors.New("daemon socket directory must be a directory")
	}
	return nil
}

func checkSocket(path string) error {
	if err := verifyRuntimeDir(filepath.Dir(path)); err != nil {
		return err
	}
	st, err := os.Lstat(path)
	if err != nil {
		return err
	}
	if st.Mode()&os.ModeSocket == 0 {
		return errors.New("daemon path is not a socket")
	}
	return nil
}
