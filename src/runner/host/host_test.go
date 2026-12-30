package host

import (
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"testing"
)

func TestAllowedCommands(t *testing.T) {
	dir := t.TempDir()
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"gh", "docker"} {
		if runtime.GOOS == "windows" {
			err = os.WriteFile(filepath.Join(dir, name+".exe"), nil, 0600)
		} else {
			err = os.Link(exe, filepath.Join(dir, name))
		}
		if err != nil {
			t.Fatal(err)
		}
	}
	t.Setenv("PATH", dir)
	for _, args := range [][]string{{"gh", "api", "--method", "GET"}, {"gh", "repo", "list"}, {"gh", "run", "download"}, {"docker", "compose"}, {"docker", "info"}, {"docker", "image", "inspect"}, {"docker", "build"}, {"docker", "run"}} {
		cmd, err := Command(t.Context(), args...)
		if err != nil || !slices.Equal(cmd.Args, args) {
			t.Errorf("valid %q: %v", args, err)
		}
	}
	for _, args := range [][]string{{}, {"sh", "-c"}, {"gh", "auth"}, {"docker", "exec"}, {"docker", "image", "rm"}} {
		if _, err := Command(t.Context(), args...); err == nil {
			t.Errorf("accepted %q", args)
		}
	}
	t.Chdir(dir)
	if _, err := Command(t.Context(), "gh", "api"); err == nil {
		t.Fatal("accepted working directory executable")
	}
	t.Setenv("PATH", "")
	if _, err := Command(t.Context(), "docker", "info"); err == nil {
		t.Fatal("no trusted path")
	}
}
