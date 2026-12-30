package config

import (
	"errors"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func isolated(t *testing.T) string {
	t.Helper()
	for _, key := range []string{"FACTORY_REPO", "FACTORY_CONFIG", "FACTORY_STATE", "FACTORY_PROGRESS", "FACTORY_RUNS", "FACTORY_LEDGER", "LOCALAPPDATA", "HERMES_HOME"} {
		t.Setenv(key, "")
	}
	return t.TempDir()
}
func TestLocations(t *testing.T) {
	root := isolated(t)
	file := filepath.Join(root, "config.yaml")
	exe := filepath.Join(root, "bin", "factory")
	t.Setenv("LOCALAPPDATA", root)
	if _, err := Load(exe); err == nil {
		t.Fatal("missing config")
	}
	for _, invalid := range []string{"[", "model: other", "owners: {}\npaths: [no]", "gate_owner: x\nci_repositories: {a: 1}", "owners: {}\npaths: {runs: '{oops}'}"} {
		if err := WriteFile(file, []byte(invalid)); err != nil {
			t.Fatal(err)
		}
		if _, err := Load(exe); err == nil {
			t.Fatal(invalid)
		}
	}
	data, err := os.ReadFile("../../config.yaml")
	if err != nil {
		t.Fatal(err)
	}
	if err = WriteFile(file, data); err != nil {
		t.Fatal(err)
	}
	c, err := Load(exe)
	if err != nil || c.Root != root || c.State != filepath.Join(root, "state") || c.Installed || c.Progress != filepath.Join(root, "logs", "progress.jsonl") {
		t.Fatal(c, err)
	}
	if c.Paths["factory_runtime"] != filepath.Join(root, "hermes", "runtime", "software-factory") {
		t.Fatal(c.Paths)
	}
	if len(c.CIRepositories) == 0 {
		t.Fatal("missing pins")
	}
	installed := filepath.Join(c.Paths["factory_runtime"], "bin", "factory")
	marker := filepath.Join(c.Home, "scripts", "factory-config.yaml")
	if err = WriteFile(marker, []byte("gate_owner: owner\npaths:\n  repo_root: '"+filepath.ToSlash(root)+"'\n")); err != nil {
		t.Fatal(err)
	}
	t.Setenv("HERMES_HOME", c.Home)
	t.Setenv("LOCALAPPDATA", "")
	t.Setenv("FACTORY_STATE", filepath.Join(root, "private"))
	c, err = Load(installed)
	if err != nil || !c.Installed || c.File != marker || c.Root != root || c.State != filepath.Join(root, "private") {
		t.Fatal(c, err)
	}
	t.Setenv("FACTORY_REPO", root)
	if c, err = Load(exe); err != nil || c.File != file {
		t.Fatal(c.File, err)
	}
	t.Setenv("FACTORY_CONFIG", marker)
	if c, err = Load(exe); err != nil || c.File != marker {
		t.Fatal(c.File, err)
	}
	t.Setenv("FACTORY_CONFIG", file+".missing")
	if _, err = Load(exe); err == nil {
		t.Fatal("invalid override ignored")
	}
}
func TestLocksAndWrites(t *testing.T) {
	dir := t.TempDir()
	name := filepath.Join(dir, "test.lock")
	noop := func() error { return nil }
	if err := WithLock(name, -1, func() error {
		for _, wait := range []time.Duration{0, time.Millisecond} {
			if !errors.Is(WithLock(name, wait, noop), ErrLocked) {
				t.Fatal("lock stolen")
			}
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	if err := WithLock(name, 0, noop); err != nil {
		t.Fatal(err)
	}
	dst := filepath.Join(dir, "file")
	if err := WriteJSON(dst, "content"); err != nil {
		t.Fatal(err)
	}
	if err := WriteJSON(dst, make(chan int)); err == nil {
		t.Fatal("bad value")
	}
	if err := WriteFile(filepath.Join(dst, "child"), nil); err == nil {
		t.Fatal("non-dir")
	}
	if err := WithLock(filepath.Join(dst, "child"), 0, noop); err == nil {
		t.Fatal("non-dir")
	}
	alias := dst + "2"
	if err := os.Link(dst, alias); err != nil {
		t.Skip(err)
	}
	if !Redirected(dst) || WithLock(alias, 0, noop) == nil || WriteJSON(dst, true) == nil {
		t.Fatal("accepted hardlink")
	}
}
