//go:build !windows

package config

import (
	"errors"
	"os"
	"syscall"

	"golang.org/x/sys/unix"
)

func lock(f *os.File, wait bool) error {
	mode := unix.LOCK_EX
	if !wait {
		mode |= unix.LOCK_NB
	}
	err := unix.Flock(int(f.Fd()), mode)
	if errors.Is(err, unix.EWOULDBLOCK) {
		return ErrLocked
	}
	return err
}
func redirected(_ string, info os.FileInfo) bool {
	return !info.IsDir() && info.Sys().(*syscall.Stat_t).Nlink > 1
}
