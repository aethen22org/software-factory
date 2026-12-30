//go:build !windows

package scan

import (
	"errors"
	"syscall"
)

func probePID(pid int) string {
	if pid <= 0 || pid > 0x7fffffff {
		return unknown
	}
	err := syscall.Kill(pid, 0)
	if errors.Is(err, syscall.ESRCH) {
		return dead
	}
	if err != nil {
		return unknown
	}
	return alive
}
