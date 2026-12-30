//go:build !windows

package config

import (
	"fmt"
	"os"
	"syscall"
)

func FileID(info os.FileInfo, _ string) (string, error) {
	stat := info.Sys().(*syscall.Stat_t)
	return fmt.Sprintf("%d:%d", stat.Dev, stat.Ino), nil
}
