//go:build windows

package spawn

import (
	"os/exec"
	"syscall"

	"golang.org/x/sys/windows"
)

func hidden(attr *syscall.SysProcAttr) *syscall.SysProcAttr {
	if attr == nil {
		attr = new(syscall.SysProcAttr)
	}
	attr.HideWindow = true
	attr.CreationFlags |= windows.CREATE_NO_WINDOW
	return attr
}

// NoConsole prevents a console-less parent from opening a window for its child.
func NoConsole(cmd *exec.Cmd) *exec.Cmd {
	cmd.SysProcAttr = hidden(cmd.SysProcAttr)
	return cmd
}

// DetachedAttr isolates the child from the launcher's console and process group.
// Windows ignores CREATE_NO_WINDOW when DETACHED_PROCESS is set.
func DetachedAttr() *syscall.SysProcAttr {
	return hidden(&syscall.SysProcAttr{CreationFlags: windows.DETACHED_PROCESS | windows.CREATE_NEW_PROCESS_GROUP})
}
