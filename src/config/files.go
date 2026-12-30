package config

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"time"
)

var ErrLocked = errors.New("lock busy")

// Redirected rejects indirect paths and hard-linked files. A missing target
// is safe to create. Callers handling untrusted trees also check ancestors.
func Redirected(path string) bool {
	info, err := os.Lstat(path)
	if err != nil {
		return !errors.Is(err, os.ErrNotExist)
	}
	return info.Mode()&os.ModeSymlink != 0 || redirected(path, info)
}

func WriteJSON(path string, value any) error {
	b, err := json.MarshalIndent(value, "", "  ")
	if err != nil {
		return err
	}
	return WriteFile(path, append(b, '\n'))
}

func WriteFile(path string, data []byte) error {
	dir := filepath.Dir(path)
	if Redirected(dir) || Redirected(path) {
		return errors.New("refusing redirected destination")
	}
	if err := os.MkdirAll(dir, 0700); err != nil {
		return err
	}
	f, err := os.CreateTemp(dir, ".factory-*.tmp")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	_, err = f.Write(data)
	if err == nil {
		err = f.Sync()
	}
	if closeErr := f.Close(); err == nil {
		err = closeErr
	}
	if err != nil {
		return err
	}
	return os.Rename(f.Name(), path)
}

// WithLock uses a stable sidecar, compatible with the original Python
// flock/byte locks. A negative wait blocks and zero tries exactly once.
func WithLock(path string, wait time.Duration, fn func() error) error {
	if Redirected(path) {
		return errors.New("refusing redirected lock")
	}
	if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
		return err
	}
	f, err := os.OpenFile(filepath.Clean(path), os.O_CREATE|os.O_RDWR, 0600)
	if err != nil {
		return err
	}
	defer f.Close()
	end := time.Now().Add(wait)
	for {
		err = lock(f, wait < 0)
		if err == nil {
			return fn()
		}
		if !errors.Is(err, ErrLocked) || wait <= 0 || !time.Now().Before(end) {
			return err
		}
		time.Sleep(min(100*time.Millisecond, time.Until(end)))
	}
}
