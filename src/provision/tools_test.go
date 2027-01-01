package provision

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"testing"
	"time"

	"software-factory/config"
)

func fakeVersion() {
	if os.Getenv("GH_PROJECTS_TOKEN") != "" || os.Getenv("CHECKPOINT_DISABLE") != "1" {
		os.Exit(1)
	}
	switch os.Args[0] {
	case "terraform":
		v, err := os.ReadFile("version")
		if err != nil {
			os.Exit(1)
		}
		fmt.Printf("Terraform v%s\non windows_amd64\n", v)
	case "sops":
		if len(os.Args) != 3 || os.Args[2] != "--disable-version-check" {
			os.Exit(1)
		}
		fmt.Println("sops 3.13.3")
	case "age":
		fmt.Println("v1.4.0")
	case "aws":
		fmt.Println("aws-cli/2.44.8 Python/3.14.10 Windows/11 exe/AMD64")
	}
}

func TestMinimumAndUpgrade(t *testing.T) {
	t.Chdir(t.TempDir())
	t.Setenv("GH_PROJECTS_TOKEN", "test-only")
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	bin := t.TempDir()
	t.Setenv("LOCALAPPDATA", t.TempDir())
	t.Setenv("PATH", bin)
	for name := range userTools {
		if runtime.GOOS == "windows" {
			name += ".exe"
		}
		if err := os.Link(exe, filepath.Join(bin, name)); err != nil {
			t.Fatal(err)
		}
	}
	write := func(v string) {
		t.Helper()
		if err := os.WriteFile("version", []byte(v), 0600); err != nil {
			t.Fatal(err)
		}
	}
	write("1.9.8")
	calls := 0
	if detected(exe, "terraform") != "" || detected(executable("aws"), "terraform") != "" {
		t.Fatal("accepted a different executable for the version check")
	}
	s := system{"windows", func(name string) string {
		if name == "winget" {
			return exe
		}
		return executable(name)
	}, func(manager string, args []string) error {
		calls++
		if manager != "winget" || args[0] != "upgrade" || !slices.Contains(args, "user") || !slices.Contains(args, "Hashicorp.Terraform") {
			t.Fatal(manager, args)
		}
		write("1.10.0")
		return nil
	}}
	src := map[string]any{"minimum": "1.10.0", "winget": "Hashicorp.Terraform"}
	if err := s.ensure("terraform", src, false); err == nil || !strings.Contains(err.Error(), "outdated terraform 1.9.8") || calls != 0 {
		t.Fatal(err, calls)
	}
	for range 2 {
		if err := s.ensure("terraform", src, true); err != nil {
			t.Fatal(err)
		}
	}
	if calls != 1 {
		t.Fatalf("expected one upgrade, got %d", calls)
	}
	for _, v := range []string{"1.10.0-dev", "untrusted output", "1.2"} {
		write(v)
		if err := s.ensure("terraform", src, false); err == nil || strings.Contains(err.Error(), v) {
			t.Fatalf("reported invalid version %q: %v", v, err)
		}
	}
	for name, min := range map[string]string{"sops": "3.9.0", "age": "1.0.0", "aws": "2.0.0"} {
		if err := s.ensure(name, map[string]any{"minimum": min}, false); err != nil {
			t.Fatal(err)
		}
	}
	if s.ensure("terraform", map[string]any{"minimum": "x"}, true) == nil || s.ensure("arbitrary", src, true) == nil || detected("relative", "aws") != "" || calls != 1 {
		t.Fatal("invalid checks permitted")
	}
}

func TestUpgradeRequests(t *testing.T) {
	for _, tt := range []struct{ platform, path, manager, action string }{
		{"windows", `C:\ProgramData\chocolatey\bin\terraform.exe`, "choco", "upgrade"},
		{"windows", `D:\USER\Scoop\shims\terraform.exe`, "scoop", "update"},
		{"windows", `C:\Programs\terraform.exe`, "winget", "upgrade"},
		{"linux", "/usr/bin/terraform", apt, "--only-upgrade"},
	} {
		if got := sourcesFor(tt.platform, tt.path); !slices.Equal(got, []string{tt.manager}) {
			t.Fatal(got)
		}
		if args := packageRequest(tt.manager, "terraform", "terraform", tt.path); args[0] != tt.action || !slices.Contains(args, "terraform") {
			t.Fatal(args)
		}
	}
	if packageRequest("winget", "untrusted/id", "terraform", "path") != nil {
		t.Fatal("unsafe package accepted")
	}
	for name, id := range userTools {
		got := packageRequest("winget", id, name, "")
		if got[0] != "install" || !slices.Contains(got, "user") {
			t.Fatal(got)
		}
	}
}

func TestWorkerPath(t *testing.T) {
	base := t.TempDir()
	t.Setenv("SystemRoot", base)
	t.Setenv("LOCALAPPDATA", base)
	t.Setenv("ProgramFiles", "")
	t.Setenv("PATH", "old")
	if WorkerPath(base) != "old" || userTool("relative", "age") != "" || userTool(base, "unknown") != "" {
		t.Fatal("unexpected fallback")
	}
	dirs := []string{
		filepath.Join(base, "Microsoft", "WinGet", "Packages", "Hashicorp.Terraform_Microsoft.Winget.Source_8wekyb3d8bbwe"),
		filepath.Join(base, "Microsoft", "WinGet", "Packages", "FiloSottile.age_Microsoft.Winget.Source_8wekyb3d8bbwe", "age"),
		filepath.Join(base, "Programs", "Amazon", "AWSCLIV2"),
	}
	for n, name := range []string{"terraform", "age", "aws"} {
		file := filepath.Join(dirs[n], name+".exe")
		if err := config.WriteFile(file, []byte("fixture")); err != nil || userTool(base, name) != file {
			t.Fatal(file, err)
		}
	}
	slices.Reverse(dirs)
	want := strings.Join(append(dirs, "old"), string(os.PathListSeparator))
	if got := workerPath("windows", base, "old"); got != want || workerPath("linux", base, "old") != "old" {
		t.Fatal(got, want)
	}
}

func TestProvisionFailureAndRecovery(t *testing.T) {
	root := t.TempDir()
	cfg := config.Config{State: root, Progress: filepath.Join(root, "events"), Installed: true, Raw: map[string]any{
		"host_packages": map[string]any{"age": map[string]any{"winget": "FiloSottile.age"}},
	}}
	installed := map[string]string{"winget": "manager"}
	calls := 0
	s := system{"windows", func(name string) string { return installed[name] }, func(string, []string) error {
		calls++
		if calls == 1 {
			return errors.New("private output")
		}
		installed["age"] = "installed"
		return nil
	}}
	for range 2 {
		if err := maintain(cfg, s, ""); err == nil || strings.Contains(err.Error(), "private") {
			t.Fatal(err)
		}
	}
	data, err := os.ReadFile(cfg.Progress)
	if err != nil || calls != 1 || strings.Count(string(data), `"kind":"provision"`) != 1 || strings.Contains(string(data), "private") {
		t.Fatal(err, calls, string(data))
	}
	past := time.Now().Add(-2 * time.Hour)
	if err := os.Chtimes(filepath.Join(root, "provision.failed"), past, past); err != nil {
		t.Fatal(err)
	}
	if err := maintain(cfg, s, ""); err != nil || calls != 2 {
		t.Fatal(err, calls)
	}
	if _, err := os.Stat(filepath.Join(root, "provision.failed")); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("cooldown remained after recovery")
	}
}
