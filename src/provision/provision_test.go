package provision

import (
	"errors"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"testing"

	"software-factory/config"
)

// The temporary WinGet executable points to this test binary. It accepts
// only the exact expected requests and never starts a package manager.
func TestMain(m *testing.M) {
	if len(os.Args) > 1 && os.Args[1] == "--version" {
		fakeVersion()
		return
	}
	if len(os.Args) > 1 && os.Args[1] == "install" {
		const want = "install --id Vendor.Future --exact --source winget --silent --disable-interactivity"
		if os.Getenv("GH_PROJECTS_TOKEN") != "" {
			os.Exit(1)
		}
		switch strings.Join(os.Args[1:], " ") {
		case want:
			os.Exit(0)
		case want + " --accept-source-agreements --accept-package-agreements":
			if os.WriteFile("accepted", nil, 0600) != nil {
				os.Exit(1)
			}
		default:
			os.Exit(1)
		}
		os.Exit(0)
	}
	os.Exit(m.Run())
}

func TestWinGetAgreementsOnlyForSyncedJobs(t *testing.T) {
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	dir := t.TempDir()
	name := "winget"
	if runtime.GOOS == "windows" {
		name += ".exe"
	}
	if err := os.Link(exe, filepath.Join(dir, name)); err != nil {
		t.Fatal(err)
	}
	t.Chdir(t.TempDir())
	t.Setenv("PATH", dir)
	t.Setenv("GH_PROJECTS_TOKEN", "test-only")
	for _, installed := range []bool{false, true} {
		s := host(config.Config{Installed: installed})
		s.platform = "windows"
		// The fake records the call without actually adding the tool.
		err := s.ensure("future", map[string]any{"winget": "Vendor.Future"}, true)
		if err == nil || !strings.Contains(err.Error(), "refresh") {
			t.Fatal(err)
		}
		_, err = os.Stat("accepted")
		if (err == nil) != installed {
			t.Fatal("agreement flags did not match the installation context")
		}
	}
}

func TestApprovedManagers(t *testing.T) {
	for _, platform := range []string{"windows", "linux"} {
		for _, manager := range managers(platform) {
			tools := map[string]string{manager: "path"}
			count := 0
			host := system{platform, func(name string) string { return tools[name] }, func(m string, args []string) error {
				if m != manager || !slices.Contains(args, "GitHub.cli") {
					t.Fatal(m, args)
				}
				count++
				tools["gh"] = "installed"
				return nil
			}}
			ids := map[string]any{manager: "GitHub.cli"}
			if host.ensure("gh", ids, false) == nil {
				t.Fatal("check installed software")
			}
			for _, bad := range []string{"--force", "evil;cmd", "https://invalid", "file/path", "two packages", ""} {
				if host.ensure("gh", map[string]any{manager: bad}, true) == nil {
					t.Fatal(bad)
				}
			}
			for range 2 {
				if err := host.ensure("gh", ids, true); err != nil {
					t.Fatal(err)
				}
			}
			if count != 1 {
				t.Fatal(count)
			}
		}
	}
	if request("other", "github") != nil || managers("other") != nil {
		t.Fatal("unknown manager")
	}
}
func TestGuards(t *testing.T) {
	cfg := config.Config{Raw: map[string]any{"host_packages": map[string]any{"git": map[string]any{}}}}
	if err := Run(cfg, []string{"--check"}); err != nil {
		t.Fatal(err)
	}
	if Run(cfg, nil) == nil || Run(cfg, []string{"unknown"}) == nil || !errors.Is(ForJob(cfg, "factory-scan.sh"), errDenied) {
		t.Fatal()
	}
	t.Setenv("FACTORY_STAGE_WORKER", "1")
	if !errors.Is(Run(cfg, []string{"--install"}), errDenied) {
		t.Fatal()
	}
	host := system{"linux", func(name string) string {
		if name == "apt-get" {
			return name
		}
		return ""
	}, func(string, []string) error { return nil }}
	if host.ensure("gh", map[string]any{"apt-get": "gh"}, true) == nil {
		t.Fatal("missing tool after successful install")
	}
	if host.ensure("../outside", nil, true) == nil || host.check(config.Config{}, true) == nil || install("unknown-manager-for-test", nil) == nil {
		t.Fatal("invalid manager")
	}
	if host.check(cfg, false) == nil {
		t.Fatal("missing git")
	}
}

func TestGoAndCompose(t *testing.T) {
	root := t.TempDir()
	sdk := executable("go")
	if sdk == "" || goSDK(root, sdk) != sdk || goSDK(root, "") != "" {
		t.Fatal("expected current Go in PATH and no local SDK")
	}
	local := filepath.Join(root, "state", "tools", "go", "bin", filepath.Base(sdk))
	data, err := os.ReadFile(filepath.Clean(sdk))
	if err != nil {
		t.Fatal(err)
	}
	if err := config.WriteFile(local, data); err != nil {
		t.Fatal(err)
	}
	if goSDK(root, filepath.Join(root, "missing")) != local {
		t.Fatal("ignored checkout-local Go")
	}
	if err := config.WriteFile(local, []byte("not an SDK")); err != nil {
		t.Fatal(err)
	}
	if goSDK(root, "") != "" {
		t.Fatal("invalid SDK accepted")
	}
	for _, v := range []string{"v2.29.2-desktop.2\r\n", "2.20.0", "5.0.1"} {
		if !supportedCompose(v) {
			t.Fatal(v)
		}
	}
	for _, v := range []string{"1.29.0", "x.0", "2", ""} {
		if supportedCompose(v) {
			t.Fatal(v)
		}
	}
	if compose("") != "" || compose("unexpected-docker") != "" {
		t.Fatal("untrusted docker")
	}
}

func TestFuturePackageAndManagerIsolation(t *testing.T) {
	t.Setenv("GH_PROJECTS_TOKEN", "test-only")
	t.Setenv("HERMES_SESSION_ID", "test-only")
	t.Setenv("UNRELATED_ENV", "test-only")
	env := packageEnv()
	if !slices.Contains(env, "DEBIAN_FRONTEND=noninteractive") || strings.Contains(strings.Join(env, "\n"), "test-only") {
		t.Fatal("unexpected package environment")
	}
	for _, invalid := range []string{"git-", "tool+"} {
		if request("apt-get", invalid) != nil {
			t.Fatal("apt action suffix accepted")
		}
	}
	if !slices.Contains(request("apt-get", "git"), "--no-remove") {
		t.Fatal("dependency removal not blocked")
	}
	installed := map[string]string{"winget": "available", "choco": "available"}
	var calls []string
	s := system{"windows", func(k string) string { return installed[k] }, func(manager string, args []string) error {
		calls = append(calls, manager)
		if manager == "winget" {
			if !slices.Contains(args, "Vendor.Future") || !slices.Contains(args, "--exact") {
				t.Fatal(args)
			}
			return errors.New("unavailable source")
		}
		if !slices.Equal(args, []string{"install", "future-cli", "--yes", "--no-progress"}) {
			t.Fatal(args)
		}
		installed["future"] = "ok"
		return nil
	}}
	cfg := config.Config{Raw: map[string]any{"host_packages": map[string]any{
		"future": map[string]any{"winget": "Vendor.Future", "choco": "future-cli"},
	}}}
	if s.check(cfg, false) == nil || len(calls) != 0 {
		t.Fatal("check made changes")
	}
	for range 2 {
		if err := s.check(cfg, true); err != nil {
			t.Fatal(err)
		}
	}
	if !slices.Equal(calls, []string{"winget", "choco"}) {
		t.Fatal(calls)
	}
	if s.ensure("hermes", nil, true) == nil {
		t.Fatal("missing prerequisite ignored")
	}
}

func TestDirectInstallRefusesCron(t *testing.T) {
	root := t.TempDir()
	t.Chdir(root)
	t.Setenv("HERMES_CRON_SESSION", "1")
	if err := os.Mkdir(filepath.Join(root, ".git"), 0700); err != nil {
		t.Fatal(err)
	}
	cfg := config.Config{Root: root, State: root, File: filepath.Join(root, "config.yaml")}
	if !errors.Is(Run(cfg, []string{"--install"}), errDenied) {
		t.Fatal("cron used operator install")
	}
	if host(cfg).platform != runtime.GOOS || host(cfg).find("go") == "" {
		t.Fatal("host detection")
	}
}
