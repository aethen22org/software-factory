package scan

import (
	"errors"
	"os/exec"
	"syscall"

	"golang.org/x/sys/windows"
)

func probePID(pid int) string {
	if pid <= 0 || pid > 0x7fffffff {
		return unknown
	}
	h, err := windows.OpenProcess(windows.SYNCHRONIZE, false, uint32(pid))
	if errors.Is(err, windows.ERROR_INVALID_PARAMETER) {
		return dead
	}
	if err != nil {
		return unknown
	}
	defer windows.CloseHandle(h)
	// A process may exit with 259, the same value as STILL_ACTIVE.
	// Poll the signal on its handle without imposing a worker deadline.
	state, err := windows.WaitForSingleObject(h, 0)
	if err != nil {
		return unknown
	}
	switch state {
	case uint32(windows.WAIT_TIMEOUT):
		return alive
	case windows.WAIT_OBJECT_0:
		return dead
	default:
		return unknown
	}
}
func detach(cmd *exec.Cmd) {
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true, CreationFlags: windows.CREATE_NEW_PROCESS_GROUP | windows.CREATE_NO_WINDOW}
}
