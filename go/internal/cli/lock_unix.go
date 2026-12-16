//go:build !windows

package cli

import (
	"errors"
	"syscall"
)

func lockGuardFile(path string) (func(), error) {
	// Lock a stable file; do not lock the inode that is replaced.
	fd, err := syscall.Open(path+".lock", syscall.O_CREAT|syscall.O_RDWR|syscall.O_NOFOLLOW, 0600)
	if err != nil {
		return nil, err
	}
	if err = syscall.Flock(fd, syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		_ = syscall.Close(fd)
		return nil, errors.New("guard config busy")
	}
	return func() { _ = syscall.Close(fd) }, nil
}
