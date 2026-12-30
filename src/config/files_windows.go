package config

import (
	"errors"
	"os"
	"path/filepath"
	"syscall"

	"golang.org/x/sys/windows"
)

func lock(f *os.File, wait bool) error {
	mode := uint32(windows.LOCKFILE_EXCLUSIVE_LOCK)
	if !wait {
		mode |= windows.LOCKFILE_FAIL_IMMEDIATELY
	}
	err := windows.LockFileEx(windows.Handle(f.Fd()), mode, 0, 1, 0, &windows.Overlapped{})
	if errors.Is(err, windows.ERROR_LOCK_VIOLATION) {
		return ErrLocked
	}
	return err
}

func redirected(path string, info os.FileInfo) bool {
	if info.Sys().(*syscall.Win32FileAttributeData).FileAttributes&windows.FILE_ATTRIBUTE_REPARSE_POINT != 0 {
		return true
	}
	if info.IsDir() {
		return false
	}
	f, err := os.Open(filepath.Clean(path))
	if err != nil {
		return true
	}
	defer f.Close()
	var attrs windows.ByHandleFileInformation
	return windows.GetFileInformationByHandle(windows.Handle(f.Fd()), &attrs) != nil || attrs.NumberOfLinks > 1
}
