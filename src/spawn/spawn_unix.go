//go:build !windows

package spawn

import (
	"os/exec"
	"syscall"
)

// NoConsole leaves ordinary Unix children unchanged.
func NoConsole(cmd *exec.Cmd) *exec.Cmd { return cmd }

// DetachedAttr starts a new session for a worker or manager.
func DetachedAttr() *syscall.SysProcAttr { return &syscall.SysProcAttr{Setsid: true} }
